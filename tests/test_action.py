"""End-to-end tests for the reusable GitHub Action (`action.yml` + `scripts/run_action.py`)."""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from atlas_test_support import ROOT, SAMPLE, main_for, temp_repo  # noqa: E402

SCRIPT_DIR = os.path.join(ROOT, "scripts")
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
import run_action  # noqa: E402

from codebase_atlas.analysis.drift import make_snapshot  # noqa: E402
from codebase_atlas.atlas import build_atlas  # noqa: E402

ACTION_SCRIPT = os.path.join(ROOT, "scripts", "run_action.py")


def _parse_github_output(path):
    """Parse key=value and multiline key<<DELIM ... DELIM entries from GITHUB_OUTPUT."""
    outputs = {}
    with open(path, encoding="utf-8") as handle:
        lines = handle.read().splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
            key, delim = line.split("<<", 1)
            i += 1
            buf = []
            while i < len(lines) and lines[i] != delim:
                buf.append(lines[i])
                i += 1
            outputs[key] = "\n".join(buf)
        elif "=" in line:
            key, val = line.split("=", 1)
            outputs[key] = val
        i += 1
    return outputs


def test_parse_list_handles_commas_newlines_and_normalization():
    raw = "./inventory/store.py, web\\src\\types.ts\n\n inventory/store.py \r\n main.py"
    assert run_action.parse_list(raw) == [
        "inventory/store.py",
        "web/src/types.ts",
        "main.py",
    ]


def test_action_explicit_files_summary_and_outputs():
    with tempfile.TemporaryDirectory() as tmp:
        summary_file = os.path.join(tmp, "summary.md")
        output_file = os.path.join(tmp, "output.txt")
        env = dict(os.environ)
        env.update({
            "INPUT_REPO": SAMPLE,
            "INPUT_FILES": "inventory/store.py, web/src/types.ts\nREADME.md",
            "GITHUB_STEP_SUMMARY": summary_file,
            "GITHUB_OUTPUT": output_file,
        })
        proc = subprocess.run(
            [sys.executable, ACTION_SCRIPT],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

        with open(summary_file, encoding="utf-8") as handle:
            summary = handle.read()
        assert "<!-- codebase-atlas-report -->" in summary
        assert "## Codebase Atlas: Change-Impact Report" in summary
        assert "`inventory/store.py`" in summary
        assert "`web/src/types.ts`" in summary
        assert "`inventory/report.py`" in summary
        assert "`main.py`" in summary
        assert "Skipped non-module or deleted paths (1):_ `README.md`" in summary
        assert "\u2014" not in summary

        outputs = _parse_github_output(output_file)
        assert outputs["overall-risk"] == "high"
        assert outputs["analyzed-count"] == "2"
        assert int(outputs["direct-dependents-count"]) >= 3
        assert int(outputs["transitive-dependents-count"]) >= 1
        assert outputs["has-drift"] == "false"
        assert "## Codebase Atlas: Change-Impact Report" in outputs["report-markdown"]


def test_action_git_diff_detection_end_to_end():
    with temp_repo(copy_sample=True) as repo, tempfile.TemporaryDirectory() as tmp:
        git_env = dict(os.environ)
        git_env.update({
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        })
        for cmd in (
            ["git", "init", "-b", "main"],
            ["git", "add", "."],
            ["git", "commit", "-m", "initial"],
        ):
            res = subprocess.run(cmd, cwd=repo, env=git_env, capture_output=True, text=True, check=False)
            assert res.returncode == 0, res.stderr

        with open(os.path.join(repo, "inventory/models.py"), "a", encoding="utf-8") as handle:
            handle.write("\n# changed in PR\n")

        for cmd in (
            ["git", "add", "inventory/models.py"],
            ["git", "commit", "-m", "touch models"],
        ):
            res = subprocess.run(cmd, cwd=repo, env=git_env, capture_output=True, text=True, check=False)
            assert res.returncode == 0, res.stderr

        summary_file = os.path.join(tmp, "summary.md")
        output_file = os.path.join(tmp, "output.txt")
        proc = subprocess.run(
            [
                sys.executable,
                ACTION_SCRIPT,
                "--repo", repo,
                "--base-ref", "HEAD~1",
                "--summary-file", summary_file,
                "--output-file", output_file,
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        outputs = _parse_github_output(output_file)
        assert outputs["analyzed-count"] == "1"
        assert outputs["overall-risk"] == "medium"
        with open(summary_file, encoding="utf-8") as handle:
            summary = handle.read()
        assert "`inventory/models.py`" in summary
        assert "`inventory/store.py`" in summary
        assert "`tests/test_store.py`" in summary


def test_action_drift_detection_and_fail_on_drift():
    with temp_repo(copy_sample=True) as repo, tempfile.TemporaryDirectory() as tmp:
        snap_path = os.path.join(tmp, "atlas-snapshot.json")
        with open(snap_path, "w", encoding="utf-8") as handle:
            json.dump(make_snapshot(build_atlas(repo)), handle)

        # Clean tree with --fail-on-drift exits 0
        out_clean = os.path.join(tmp, "out_clean.txt")
        proc = subprocess.run(
            [
                sys.executable, ACTION_SCRIPT,
                "--repo", repo,
                "--files", "main.py",
                "--snapshot", snap_path,
                "--fail-on-drift",
                "--output-file", out_clean,
            ],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert _parse_github_output(out_clean)["has-drift"] == "false"
        assert "No structural drift detected" in proc.stdout

        # Introduce drift: add a function to inventory/store.py
        with open(os.path.join(repo, "inventory/store.py"), "a", encoding="utf-8") as handle:
            handle.write("\n\ndef count_total(items):\n    return len(items)\n")

        out_dirty = os.path.join(tmp, "out_dirty.txt")
        summary_dirty = os.path.join(tmp, "summary_dirty.md")
        proc = subprocess.run(
            [
                sys.executable, ACTION_SCRIPT,
                "--repo", repo,
                "--files", "inventory/store.py",
                "--snapshot", snap_path,
                "--fail-on-drift",
                "--summary-file", summary_dirty,
                "--output-file", out_dirty,
            ],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 1
        assert _parse_github_output(out_dirty)["has-drift"] == "true"
        with open(summary_dirty, encoding="utf-8") as handle:
            summary = handle.read()
        assert "Architecture Drift" in summary
        assert "function count_total" in summary


def test_action_fail_on_high_risk():
    proc_high = subprocess.run(
        [sys.executable, ACTION_SCRIPT, "--repo", SAMPLE, "--files", "web/src/types.ts", "--fail-on-high-risk"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc_high.returncode == 1

    proc_med = subprocess.run(
        [sys.executable, ACTION_SCRIPT, "--repo", SAMPLE, "--files", "inventory/store.py", "--fail-on-high-risk"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc_med.returncode == 0

    proc_low = subprocess.run(
        [sys.executable, ACTION_SCRIPT, "--repo", SAMPLE, "--files", "main.py", "--fail-on-high-risk"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc_low.returncode == 0


def test_action_pr_comment_create_and_update():
    comments = []
    requests_log = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _send_json(self, status, payload):
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            requests_log.append(("GET", self.path))
            self._send_json(200, comments)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            requests_log.append(("POST", self.path))
            item = {"id": 101 + len(comments), "body": body["body"]}
            comments.append(item)
            self._send_json(201, item)

        def do_PATCH(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            requests_log.append(("PATCH", self.path))
            cid = int(self.path.rsplit("/", 1)[-1])
            for item in comments:
                if item["id"] == cid:
                    item["body"] = body["body"]
                    self._send_json(200, item)
                    return
            self._send_json(404, {"message": "not found"})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            event_path = os.path.join(tmp, "event.json")
            with open(event_path, "w", encoding="utf-8") as handle:
                json.dump({"pull_request": {"number": 42}}, handle)

            env = dict(os.environ)
            env.update({
                "INPUT_REPO": SAMPLE,
                "INPUT_FILES": "inventory/store.py",
                "INPUT_POST_COMMENT": "true",
                "INPUT_GITHUB_TOKEN": "test-token",
                "GITHUB_REPOSITORY": "acme/demo",
                "GITHUB_EVENT_PATH": event_path,
                "GITHUB_API_URL": f"http://127.0.0.1:{port}",
            })

            # First run creates comment
            proc1 = subprocess.run([sys.executable, ACTION_SCRIPT], cwd=ROOT, env=env,
                                   capture_output=True, text=True, check=False)
            assert proc1.returncode == 0, proc1.stderr
            assert len(comments) == 1
            assert ("POST", "/repos/acme/demo/issues/42/comments") in requests_log

            # Second run updates existing comment in place
            env["INPUT_FILES"] = "web/src/types.ts"
            proc2 = subprocess.run([sys.executable, ACTION_SCRIPT], cwd=ROOT, env=env,
                                   capture_output=True, text=True, check=False)
            assert proc2.returncode == 0, proc2.stderr
            assert len(comments) == 1
            assert ("PATCH", "/repos/acme/demo/issues/comments/101") in requests_log
            assert "`web/src/types.ts`" in comments[0]["body"]
    finally:
        server.shutdown()
        server.server_close()


def test_action_invalid_repo_and_snapshot_exit_2():
    proc_repo = subprocess.run(
        [sys.executable, ACTION_SCRIPT, "--repo", os.path.join(SAMPLE, "missing")],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc_repo.returncode == 2 and "not a directory" in proc_repo.stderr

    proc_snap = subprocess.run(
        [sys.executable, ACTION_SCRIPT, "--repo", SAMPLE, "--files", "main.py", "--snapshot", "missing.json"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc_snap.returncode == 2 and "cannot read snapshot" in proc_snap.stderr


def test_action_yml_defines_expected_inputs_and_outputs():
    with open(os.path.join(ROOT, "action.yml"), encoding="utf-8") as handle:
        content = handle.read()
    for token in (
        "using: composite",
        "scripts/run_action.py",
        "INPUT_REPO",
        "INPUT_FILES",
        "INPUT_SNAPSHOT",
        "INPUT_POST_COMMENT",
        "overall-risk:",
        "has-drift:",
        "report-markdown:",
    ):
        assert token in content, f"missing {token!r} in action.yml"


if __name__ == "__main__":
    main_for(globals())
