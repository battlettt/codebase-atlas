#!/usr/bin/env python3
"""GitHub Action runner for Codebase Atlas change-impact and drift checks.

Stdlib-only. Reads inputs from CLI flags or GitHub Actions `INPUT_*`
environment variables, runs change-impact analysis over changed files plus an
optional snapshot drift check, writes a Markdown report to
`$GITHUB_STEP_SUMMARY` and `$GITHUB_OUTPUT`, and optionally creates or updates
a pull request comment.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
import uuid

ACTION_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ACTION_ROOT not in sys.path:
    sys.path.insert(0, ACTION_ROOT)

from codebase_atlas.analysis.drift import compare_snapshots, make_snapshot, validate_snapshot  # noqa: E402
from codebase_atlas.analysis.impact import analyze_impact_batch  # noqa: E402
from codebase_atlas.atlas import build_atlas  # noqa: E402

DEFAULT_MARKER = "<!-- codebase-atlas-report -->"
PR_REF_RE = re.compile(r"^refs/pull/(\d+)/")


def parse_bool(value):
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def parse_list(raw):
    """Split a newline- or comma-separated list into normalized unique strings."""
    if not raw:
        return []
    seen = set()
    items = []
    for chunk in re.split(r"[\r\n,]+", raw):
        cleaned = chunk.strip().replace("\\", "/")
        if cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
    return items


def read_event_payload(env):
    event_path = env.get("GITHUB_EVENT_PATH", "").strip()
    if not event_path or not os.path.isfile(event_path):
        return {}
    try:
        with open(event_path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def detect_pr_number(env, explicit_pr=None):
    if explicit_pr is not None:
        return int(explicit_pr)
    payload = read_event_payload(env)
    for key in ("pull_request", "issue"):
        section = payload.get(key)
        if isinstance(section, dict) and isinstance(section.get("number"), int):
            return section["number"]
    ref = env.get("GITHUB_REF", "")
    match = PR_REF_RE.match(ref)
    if match:
        return int(match.group(1))
    return None


def _git_ref_exists(repo, ref):
    proc = subprocess.run(
        ["git", "-C", repo, "rev-parse", "--verify", "--quiet", ref],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def resolve_base_ref(repo, explicit_base, env):
    if explicit_base:
        return explicit_base
    gh_base = env.get("GITHUB_BASE_REF", "").strip()
    if gh_base:
        for candidate in (f"origin/{gh_base}", gh_base):
            if _git_ref_exists(repo, candidate):
                return candidate
        return gh_base
    payload = read_event_payload(env)
    pr_base = payload.get("pull_request", {}).get("base", {}).get("sha")
    if isinstance(pr_base, str) and pr_base.strip():
        return pr_base.strip()
    return "HEAD~1"


def git_changed_files(repo, base_ref, head_ref="HEAD"):
    """Return changed file paths between base_ref and head_ref via git diff."""
    commands = [
        ["git", "-C", repo, "diff", "--name-only", "--diff-filter=ACMRT", f"{base_ref}...{head_ref}"],
        ["git", "-C", repo, "diff", "--name-only", "--diff-filter=ACMRT", base_ref, head_ref],
    ]
    for cmd in commands:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return parse_list(proc.stdout)
    return []


def render_markdown_report(atlas_name, batch, drift=None, snapshot_label="", marker=DEFAULT_MARKER):
    """Render a clean Markdown blast-radius and optional drift report."""
    summary = batch["summary"]
    overall = batch["overall_risk"].upper()
    lines = []
    if marker:
        lines.append(marker)
    lines.append(f"## Codebase Atlas: Change-Impact Report ({atlas_name})")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|---|---|")
    lines.append(f"| Overall risk | **{overall}** |")
    lines.append(f"| Changed files analyzed | {summary['analyzed_count']} |")
    lines.append(f"| Unique direct dependents | {len(summary['direct_dependents'])} |")
    lines.append(f"| Unique transitive dependents | {len(summary['transitive_dependents'])} |")
    lines.append(f"| Covering tests | {len(summary['covering_tests'])} |")
    if drift is not None:
        drift_status = "No drift" if drift.is_empty else "Drift detected"
        lines.append(f"| Architecture drift | {drift_status} |")
    lines.append("")

    if batch["results"]:
        lines.append("### Blast Radius by File")
        lines.append("")
        lines.append("| Target | Risk | Direct | Transitive | Covering Tests |")
        lines.append("|---|---|---:|---:|---|")
        for item in batch["results"]:
            tests_cell = ", ".join(f"`{t}`" for t in item["tests"]) if item["tests"] else "none"
            lines.append(
                f"| `{item['target']}` | **{item['risk'].upper()}** "
                f"| {item['direct_count']} | {item['transitive_count']} | {tests_cell} |"
            )
        lines.append("")

        detailed = [r for r in batch["results"] if r["affected"]]
        if detailed:
            lines.append("### Affected Dependents")
            lines.append("")
            for item in detailed:
                lines.append(f"#### `{item['target']}` ({item['risk'].upper()})")
                lines.append(f"- {item['risk_reason']}")
                direct = [a for a in item["affected"] if a["depth"] == 1]
                transitive = [a for a in item["affected"] if a["depth"] > 1]
                if direct:
                    lines.append("- Direct dependents:")
                    for dep in direct:
                        tag = " [possible]" if dep["confidence"] == "possible" else ""
                        reason_text = "; ".join(dep["reasons"][:3])
                        lines.append(f"  - `{dep['path']}`{tag}: {reason_text}")
                if transitive:
                    lines.append("- Transitive dependents:")
                    for dep in transitive:
                        chain = " -> ".join(dep["via"])
                        lines.append(f"  - `{dep['path']}` (via `{chain}`)")
                lines.append("")
    else:
        lines.append("No tracked source modules matched the changed file list.")
        lines.append("")

    if batch["unresolved"]:
        shown = ", ".join(f"`{p}`" for p in batch["unresolved"][:20])
        more = f" (+{len(batch['unresolved']) - 20} more)" if len(batch["unresolved"]) > 20 else ""
        lines.append(f"_Skipped non-module or deleted paths ({len(batch['unresolved'])}):_ {shown}{more}")
        lines.append("")

    if drift is not None:
        lines.append("### Architecture Drift")
        lines.append("")
        if drift.is_empty:
            label = f" against `{snapshot_label}`" if snapshot_label else ""
            lines.append(f"No structural drift detected{label}.")
        else:
            if drift.added_modules:
                lines.append(f"- Added modules ({len(drift.added_modules)}): " +
                             ", ".join(f"`{p}`" for p in drift.added_modules))
            if drift.removed_modules:
                lines.append(f"- Removed modules ({len(drift.removed_modules)}): " +
                             ", ".join(f"`{p}`" for p in drift.removed_modules))
            if drift.changed_modules:
                lines.append(f"- Changed modules ({len(drift.changed_modules)}):")
                for change in drift.changed_modules:
                    role_note = ""
                    if change["role_before"] != change["role_after"]:
                        role_note = f" (role: {change['role_before']} -> {change['role_after']})"
                    lines.append(
                        f"  - `{change['path']}`: {change['lines_before']} -> "
                        f"{change['lines_after']} lines{role_note}"
                    )
            if drift.added_edges:
                lines.append(f"- Added dependencies ({len(drift.added_edges)}):")
                for src, dst, reasons in drift.added_edges:
                    lines.append(f"  - `{src}` -> `{dst}` ({', '.join(reasons)})")
            if drift.removed_edges:
                lines.append(f"- Removed dependencies ({len(drift.removed_edges)}):")
                for src, dst, reasons in drift.removed_edges:
                    lines.append(f"  - `{src}` -> `{dst}` ({', '.join(reasons)})")
            if drift.changed_edges:
                lines.append(f"- Changed dependencies ({len(drift.changed_edges)}):")
                for src, dst, old_r, new_r in drift.changed_edges:
                    lines.append(f"  - `{src}` -> `{dst}`: {', '.join(old_r)} => {', '.join(new_r)}")
            if drift.added_symbols:
                lines.append(f"- Added symbols ({len(drift.added_symbols)}):")
                for path, key in drift.added_symbols[:25]:
                    lines.append(f"  - `{path}`: `{key}`")
            if drift.removed_symbols:
                lines.append(f"- Removed symbols ({len(drift.removed_symbols)}):")
                for path, key in drift.removed_symbols[:25]:
                    lines.append(f"  - `{path}`: `{key}`")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def write_step_summary(summary_path, markdown):
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as handle:
        handle.write(markdown)
        if not markdown.endswith("\n"):
            handle.write("\n")


def write_github_outputs(output_path, outputs):
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as handle:
        for key, value in outputs.items():
            text_val = str(value)
            if "\n" in text_val or "\r" in text_val:
                delimiter = f"ATLAS_EOF_{uuid.uuid4().hex}"
                handle.write(f"{key}<<{delimiter}\n{text_val}\n{delimiter}\n")
            else:
                handle.write(f"{key}={text_val}\n")


def _github_request(url, token, method="GET", body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "codebase-atlas-action",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}


def post_or_update_pr_comment(api_url, repository, pr_number, token, body, marker=DEFAULT_MARKER):
    """Create a new PR comment or update an existing one containing `marker`."""
    base = api_url.rstrip("/")
    list_url = f"{base}/repos/{repository}/issues/{pr_number}/comments?per_page=100"
    existing = _github_request(list_url, token, method="GET")
    comment_id = None
    if isinstance(existing, list):
        for comment in existing:
            if isinstance(comment, dict) and marker and marker in str(comment.get("body", "")):
                comment_id = comment.get("id")
                break
    if comment_id is not None:
        patch_url = f"{base}/repos/{repository}/issues/comments/{comment_id}"
        result = _github_request(patch_url, token, method="PATCH", body={"body": body})
        return "updated", result.get("id", comment_id)
    post_url = f"{base}/repos/{repository}/issues/{pr_number}/comments"
    result = _github_request(post_url, token, method="POST", body={"body": body})
    return "created", result.get("id")


def build_parser(env):
    parser = argparse.ArgumentParser(
        prog="run_action.py",
        description="Run Codebase Atlas change-impact and drift analysis for CI/GitHub Actions.",
    )
    parser.add_argument("--repo", default=env.get("INPUT_REPO") or ".")
    parser.add_argument("--files", default=env.get("INPUT_FILES") or "")
    parser.add_argument("--base-ref", default=env.get("INPUT_BASE_REF") or "")
    parser.add_argument("--head-ref", default=env.get("INPUT_HEAD_REF") or "HEAD")
    parser.add_argument("--snapshot", default=env.get("INPUT_SNAPSHOT") or "")
    parser.add_argument("--exclude", default=env.get("INPUT_EXCLUDE") or "")
    parser.add_argument("--fail-on-drift", action="store_true",
                        default=parse_bool(env.get("INPUT_FAIL_ON_DRIFT")))
    parser.add_argument("--fail-on-high-risk", action="store_true",
                        default=parse_bool(env.get("INPUT_FAIL_ON_HIGH_RISK")))
    parser.add_argument("--post-comment", action="store_true",
                        default=parse_bool(env.get("INPUT_POST_COMMENT")))
    parser.add_argument("--github-token", default=env.get("INPUT_GITHUB_TOKEN") or env.get("GITHUB_TOKEN") or "")
    parser.add_argument("--comment-marker", default=env.get("INPUT_COMMENT_MARKER") or DEFAULT_MARKER)
    parser.add_argument("--summary-file", default=env.get("GITHUB_STEP_SUMMARY") or "")
    parser.add_argument("--output-file", default=env.get("GITHUB_OUTPUT") or "")
    parser.add_argument("--pr-number", type=int, default=None)
    parser.add_argument("--api-url", default=env.get("GITHUB_API_URL") or "https://api.github.com")
    parser.add_argument("--repository", default=env.get("GITHUB_REPOSITORY") or "")
    return parser


def main(argv=None, env=None, out=None, err=None):
    env = dict(os.environ if env is None else env)
    out = out or sys.stdout
    err = err or sys.stderr
    args = build_parser(env).parse_args(argv)

    repo = os.path.abspath(args.repo)
    if not os.path.isdir(repo):
        err.write(f"codebase-atlas action: {args.repo!r} is not a directory\n")
        return 2

    excludes = tuple(parse_list(args.exclude))
    atlas = build_atlas(repo, exclude=excludes)

    changed_files = parse_list(args.files)
    if not changed_files:
        base_ref = resolve_base_ref(repo, args.base_ref, env)
        changed_files = git_changed_files(repo, base_ref, args.head_ref)

    batch = analyze_impact_batch(atlas, changed_files)

    drift = None
    has_drift = False
    if args.snapshot:
        snapshot_path = args.snapshot.strip()
        if not os.path.isabs(snapshot_path) and not os.path.exists(snapshot_path):
            candidate = os.path.join(repo, snapshot_path)
            if os.path.exists(candidate):
                snapshot_path = candidate
        try:
            with open(snapshot_path, encoding="utf-8") as handle:
                old_snapshot = validate_snapshot(json.load(handle))
        except (OSError, ValueError) as error:
            err.write(f"codebase-atlas action: cannot read snapshot {args.snapshot!r}: {error}\n")
            return 2
        drift = compare_snapshots(old_snapshot, make_snapshot(atlas))
        has_drift = not drift.is_empty

    markdown = render_markdown_report(
        atlas.name,
        batch,
        drift=drift,
        snapshot_label=args.snapshot,
        marker=args.comment_marker,
    )

    write_step_summary(args.summary_file, markdown)
    write_github_outputs(args.output_file, {
        "overall-risk": batch["overall_risk"],
        "analyzed-count": batch["summary"]["analyzed_count"],
        "direct-dependents-count": len(batch["summary"]["direct_dependents"]),
        "transitive-dependents-count": len(batch["summary"]["transitive_dependents"]),
        "has-drift": "true" if has_drift else "false",
        "report-markdown": markdown.rstrip("\n"),
    })
    out.write(markdown)

    if args.post_comment:
        pr_number = detect_pr_number(env, args.pr_number)
        if not args.github_token or not args.repository or pr_number is None:
            err.write("codebase-atlas action: skipping PR comment (missing token, repository, or PR number)\n")
        else:
            try:
                action, comment_id = post_or_update_pr_comment(
                    args.api_url,
                    args.repository,
                    pr_number,
                    args.github_token,
                    markdown,
                    marker=args.comment_marker,
                )
                err.write(f"codebase-atlas action: {action} PR comment {comment_id}\n")
            except (urllib.error.URLError, OSError, ValueError) as error:
                err.write(f"codebase-atlas action: failed to post PR comment: {error}\n")

    if args.fail_on_drift and has_drift:
        return 1
    if args.fail_on_high_risk and batch["overall_risk"] == "high":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
