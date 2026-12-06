"""Zero-dependency JSON-RPC 2.0 stdio MCP server for Codebase Atlas.

Supports both NDJSON and Content-Length framed stdio messages so Claude Code,
Cursor, and other MCP hosts can query architecture maps, reading orders,
change-impact blast radius, grounded file:line Q&A, drift detection, and
good-first-issues offline with no external dependencies.
"""
import argparse
import json
import os
import sys
from dataclasses import asdict

from . import __version__
from .analysis.dataflow import data_flow
from .analysis.drift import compare_snapshots, make_snapshot, validate_snapshot
from .analysis.impact import analyze_impact_batch
from .analysis.issues import find_issues
from .analysis.reading_order import reading_order
from .analysis.summaries import module_details
from .atlas import build_atlas
from .report import text
from .retrieval import NOT_SUPPORTED, ask

SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

SERVER_INSTRUCTIONS = (
    "Deterministic static codebase analysis (Python, TypeScript/JavaScript, Go). "
    "All tools are read-only, offline, and grounded in parsed source code with exact file:line citations."
)


class ParseError(Exception):
    """Raised when an incoming stdio frame cannot be parsed as JSON-RPC."""

    def __init__(self, message, framing="ndjson"):
        super().__init__(message)
        self.framing = framing


class ToolError(Exception):
    """Raised for recoverable tool input or runtime errors."""


def _read_exact(stream, length):
    chunks = []
    remaining = length
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_message(stream):
    """Read one JSON-RPC message from a binary stream.

    Returns `(message, framing)` where `framing` is `'ndjson'` or
    `'content-length'`, or `(None, None)` on clean EOF.
    """
    while True:
        line = stream.readline()
        if not line:
            return None, None
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith((b"{", b"[")):
            try:
                return json.loads(stripped.decode("utf-8")), "ndjson"
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise ParseError(f"Invalid JSON message: {error}", framing="ndjson") from error

        headers = {}
        current = line
        while True:
            if b":" not in current:
                raise ParseError(f"Malformed header line: {current!r}", framing="content-length")
            key, value = current.split(b":", 1)
            headers[key.strip().lower().decode("ascii", errors="replace")] = (
                value.strip().decode("ascii", errors="replace")
            )
            nxt = stream.readline()
            if not nxt:
                raise ParseError("Unexpected EOF while reading headers", framing="content-length")
            if nxt in (b"\r\n", b"\n"):
                break
            current = nxt

        raw_length = headers.get("content-length")
        if raw_length is None:
            raise ParseError("Missing Content-Length header", framing="content-length")
        try:
            length = int(raw_length)
        except ValueError as error:
            raise ParseError(f"Invalid Content-Length: {raw_length!r}", framing="content-length") from error
        if length < 0:
            raise ParseError(f"Negative Content-Length: {length}", framing="content-length")

        body = _read_exact(stream, length)
        if len(body) < length:
            raise ParseError("Unexpected EOF before Content-Length bytes received", framing="content-length")
        try:
            return json.loads(body.decode("utf-8")), "content-length"
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ParseError(f"Invalid JSON payload: {error}", framing="content-length") from error


def write_message(stream, payload, framing="ndjson"):
    """Write one JSON-RPC message using the requested framing and flush."""
    body = json.dumps(payload, separators=(",", ":"), default=list).encode("utf-8")
    if framing == "content-length":
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        stream.write(header + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def _jsonrpc_result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _jsonrpc_error(msg_id, code, message, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": error}


def _tool_result(data):
    return {
        "content": [{"type": "text", "text": json.dumps(data, indent=2, default=list)}],
        "structuredContent": data,
        "isError": False,
    }


def _tool_error(message):
    return {
        "content": [{"type": "text", "text": message}],
        "isError": True,
    }


class MCPServer:
    """Stateless-per-call read-only MCP server backed by Codebase Atlas."""

    def __init__(self, default_repo=None):
        self.default_repo = os.path.abspath(default_repo) if default_repo else None
        self.initialized = False
        self._handlers = {
            "atlas_map": self._tool_map,
            "atlas_reading_order": self._tool_reading_order,
            "atlas_impact": self._tool_impact,
            "atlas_ask": self._tool_ask,
            "atlas_drift": self._tool_drift,
            "atlas_good_first_issues": self._tool_good_first_issues,
        }

    def tool_schemas(self):
        repo_required = [] if self.default_repo else ["repo"]
        repo_prop = {
            "type": "string",
            "description": (
                "Absolute or relative path to the repository root directory."
                + (f" Defaults to {self.default_repo} when omitted." if self.default_repo else "")
            ),
        }
        exclude_prop = {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional directory names to skip in addition to defaults.",
        }
        return [
            {
                "name": "atlas_map",
                "description": (
                    "Build a deterministic architecture map for a repository: modules with roles and "
                    "summaries, entry points, dependency graph with line-level reasons, and data flow. "
                    "Pass `module` to inspect one file in detail."
                ),
                "annotations": READ_ONLY_ANNOTATIONS,
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repo": repo_prop,
                        "module": {
                            "type": "string",
                            "description": "Optional relative path of a single module to inspect in detail.",
                        },
                        "exclude": exclude_prop,
                    },
                    "required": list(repo_required),
                    "additionalProperties": False,
                },
            },
            {
                "name": "atlas_reading_order",
                "description": (
                    "Return a prioritized start-here reading order for onboarding onto a repository: "
                    "README first, then entry points, then dependencies before dependents, with tests last."
                ),
                "annotations": READ_ONLY_ANNOTATIONS,
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repo": repo_prop,
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Optional maximum number of reading steps to return.",
                        },
                        "exclude": exclude_prop,
                    },
                    "required": list(repo_required),
                    "additionalProperties": False,
                },
            },
            {
                "name": "atlas_impact",
                "description": (
                    "Run change-impact and blast-radius analysis for one or more modified file paths, "
                    "module names, or symbol names. Returns direct dependents with line-level reasons, "
                    "transitive dependents, covering tests, and risk levels."
                ),
                "annotations": READ_ONLY_ANNOTATIONS,
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repo": repo_prop,
                        "targets": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "One or more file paths, module names, or symbol names to analyze.",
                        },
                        "target": {
                            "type": "string",
                            "description": "Single file path, module name, or symbol name (shorthand for `targets`).",
                        },
                        "exclude": exclude_prop,
                    },
                    "required": list(repo_required),
                    "additionalProperties": False,
                },
            },
            {
                "name": "atlas_ask",
                "description": (
                    "Grounded retrieval Q&A over a repository with exact file:line citations. "
                    "Works offline with zero LLM keys and refuses honestly when unsupported by the code."
                ),
                "annotations": READ_ONLY_ANNOTATIONS,
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repo": repo_prop,
                        "question": {
                            "type": "string",
                            "description": "Natural-language or symbol question about the codebase.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "default": 8,
                            "description": "Maximum number of cited evidence locations to return.",
                        },
                        "exclude": exclude_prop,
                    },
                    "required": [*repo_required, "question"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "atlas_drift",
                "description": (
                    "Compare a saved Codebase Atlas snapshot JSON against the current repository state "
                    "and flag structural drift (added, removed, or changed modules, edges, and symbols)."
                ),
                "annotations": READ_ONLY_ANNOTATIONS,
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repo": repo_prop,
                        "snapshot_path": {
                            "type": "string",
                            "description": "Path to a snapshot JSON file created by `atlas snapshot`.",
                        },
                        "exclude": exclude_prop,
                    },
                    "required": [*repo_required, "snapshot_path"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "atlas_good_first_issues",
                "description": (
                    "Surface bounded, ranked starter areas in a repository (TODO/FIXME comments, "
                    "undocumented public symbols, and small untested functions) with score breakdowns."
                ),
                "annotations": READ_ONLY_ANNOTATIONS,
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "repo": repo_prop,
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "default": 15,
                            "description": "Maximum number of issues to return.",
                        },
                        "exclude": exclude_prop,
                    },
                    "required": list(repo_required),
                    "additionalProperties": False,
                },
            },
        ]

    def handle_message(self, msg):
        """Process one decoded JSON-RPC message and return a response dict or None."""
        if not isinstance(msg, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object")

        has_id = "id" in msg
        msg_id = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(msg_id, -32600, "Invalid Request: missing method") if has_id else None

        params = msg.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            return _jsonrpc_error(msg_id, -32602, "Invalid params: expected JSON object") if has_id else None

        if method == "notifications/initialized":
            self.initialized = True
            return None
        if method.startswith("notifications/") or not has_id:
            return None

        if method == "initialize":
            client_version = params.get("protocolVersion")
            version = (
                client_version
                if isinstance(client_version, str) and client_version in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return _jsonrpc_result(msg_id, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "codebase-atlas", "version": __version__},
                "instructions": SERVER_INSTRUCTIONS,
            })

        if method == "ping":
            return _jsonrpc_result(msg_id, {})

        if method == "tools/list":
            return _jsonrpc_result(msg_id, {"tools": self.tool_schemas()})

        if method == "tools/call":
            return self._handle_tool_call(msg_id, params)

        return _jsonrpc_error(msg_id, -32601, f"Method not found: {method}")

    def _handle_tool_call(self, msg_id, params):
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _jsonrpc_error(msg_id, -32602, "Invalid params: missing tool name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(msg_id, -32602, "Invalid params: arguments must be an object")

        handler = self._handlers.get(name)
        if handler is None:
            return _jsonrpc_error(msg_id, -32602, f"Unknown tool: {name}")

        try:
            data = handler(arguments)
        except ToolError as error:
            return _jsonrpc_result(msg_id, _tool_error(str(error)))
        return _jsonrpc_result(msg_id, _tool_result(data))

    def _resolve_repo(self, arguments):
        repo = arguments.get("repo")
        if repo is None:
            repo = self.default_repo
        if not isinstance(repo, str) or not repo.strip():
            raise ToolError("Missing required 'repo' directory path.")
        resolved = os.path.abspath(os.path.expanduser(repo.strip()))
        if not os.path.isdir(resolved):
            raise ToolError(f"Repository path is not a directory: {repo!r}")
        return resolved

    def _resolve_exclude(self, arguments):
        raw = arguments.get("exclude")
        if raw is None:
            return ()
        if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
            raise ToolError("'exclude' must be a list of directory name strings.")
        return tuple(x.strip() for x in raw if x.strip())

    def _resolve_limit(self, arguments, default, allow_none=False):
        raw = arguments.get("limit", default)
        if raw is None and allow_none:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise ToolError("'limit' must be a positive integer.")
        return raw

    def _build(self, arguments):
        repo = self._resolve_repo(arguments)
        exclude = self._resolve_exclude(arguments)
        return build_atlas(repo, exclude=exclude)

    def _tool_map(self, arguments):
        atlas = self._build(arguments)
        module_arg = arguments.get("module")
        if module_arg is not None:
            if not isinstance(module_arg, str) or not module_arg.strip():
                raise ToolError("'module' must be a non-empty relative path string.")
            path = module_arg.strip().lstrip("./").replace("\\", "/")
            if path not in atlas.modules:
                raise ToolError(f"No module {module_arg!r} in repository {atlas.name!r}.")
            return {
                "repo": atlas.name,
                "module": module_details(atlas, path),
            }

        flow = data_flow(atlas)
        entries = [
            {"path": p, "reason": atlas.modules[p].entry_reason}
            for p in atlas.entry_points()
        ]
        return {
            "repo": atlas.name,
            "root": atlas.root,
            "summary": {
                "module_count": len(atlas.modules),
                "languages": atlas.language_counts(),
                "total_lines": sum(m.lines for m in atlas.modules.values()),
                "edge_count": len(atlas.graph.edges),
                "entry_point_count": len(entries),
                "warning_count": len(atlas.warnings),
            },
            "entry_points": entries,
            "modules": [module_details(atlas, p) for p in sorted(atlas.modules)],
            "edges": [
                {
                    "src": e.src,
                    "dst": e.dst,
                    "reasons": e.reason_list(),
                    "import_lines": e.import_lines,
                    "uses": [asdict(u) for u in e.uses],
                }
                for e in atlas.graph.sorted_edges()
            ],
            "data_flow": asdict(flow),
            "warnings": atlas.warnings,
        }

    def _tool_reading_order(self, arguments):
        atlas = self._build(arguments)
        limit = self._resolve_limit(arguments, default=None, allow_none=True)
        all_steps = reading_order(atlas)
        selected = all_steps[:limit] if limit is not None else all_steps
        return {
            "repo": atlas.name,
            "total_steps": len(all_steps),
            "steps": [
                {"order": index, **asdict(step)}
                for index, step in enumerate(selected, 1)
            ],
        }

    def _tool_impact(self, arguments):
        atlas = self._build(arguments)
        raw_targets = []
        single = arguments.get("target")
        if single is not None:
            if not isinstance(single, str) or not single.strip():
                raise ToolError("'target' must be a non-empty string.")
            raw_targets.append(single)
        many = arguments.get("targets")
        if many is not None:
            if not isinstance(many, list) or not all(isinstance(x, str) for x in many):
                raise ToolError("'targets' must be a list of strings.")
            raw_targets.extend(many)
        if not [t for t in raw_targets if t.strip()]:
            raise ToolError("Provide at least one file, module, or symbol via 'targets' or 'target'.")
        batch = analyze_impact_batch(atlas, raw_targets)
        return {"repo": atlas.name, **batch}

    def _tool_ask(self, arguments):
        atlas = self._build(arguments)
        question = arguments.get("question")
        if not isinstance(question, str) or not question.strip():
            raise ToolError("Missing required non-empty 'question' string.")
        limit = self._resolve_limit(arguments, default=8)
        answer = ask(atlas, question.strip(), limit=limit)
        if not answer.supported:
            detail = f" ({answer.reason})" if answer.reason else ""
            message = f"{NOT_SUPPORTED}{detail}"
        else:
            message = (
                f"Grounded answer from {len(answer.evidence)} cited location(s) "
                f"(offline retrieval, no language model)."
            )
        return {
            "repo": atlas.name,
            "question": answer.question,
            "supported": answer.supported,
            "message": message,
            "terms": answer.terms,
            "matched_terms": answer.matched_terms,
            "facts": [
                {"text": fact_text, "citations": citations}
                for fact_text, citations in answer.facts
            ],
            "evidence": [
                {
                    "path": item.path,
                    "line": item.line,
                    "citation": f"{item.path}:{item.line}",
                    "snippet": item.snippet,
                    "score": item.score,
                    "matched": item.matched,
                    "kind": item.kind,
                }
                for item in answer.evidence
            ],
            "reason": answer.reason,
        }

    def _tool_drift(self, arguments):
        atlas = self._build(arguments)
        snapshot_arg = arguments.get("snapshot_path")
        if not isinstance(snapshot_arg, str) or not snapshot_arg.strip():
            raise ToolError("Missing required 'snapshot_path' string.")
        candidate = os.path.expanduser(snapshot_arg.strip())
        if not os.path.isabs(candidate) and not os.path.exists(candidate):
            rel_candidate = os.path.join(atlas.root, candidate)
            if os.path.exists(rel_candidate):
                candidate = rel_candidate
        try:
            with open(candidate, encoding="utf-8") as handle:
                old = validate_snapshot(json.load(handle))
        except (OSError, ValueError) as error:
            raise ToolError(f"Cannot read snapshot {snapshot_arg!r}: {error}") from error

        drift = compare_snapshots(old, make_snapshot(atlas))
        return {
            "repo": atlas.name,
            "snapshot_path": snapshot_arg,
            "has_drift": not drift.is_empty,
            "summary": text.format_drift(drift),
            "drift": {
                "added_modules": drift.added_modules,
                "removed_modules": drift.removed_modules,
                "changed_modules": drift.changed_modules,
                "added_edges": [{"src": s, "dst": d, "reasons": r} for s, d, r in drift.added_edges],
                "removed_edges": [{"src": s, "dst": d, "reasons": r} for s, d, r in drift.removed_edges],
                "changed_edges": [
                    {"src": s, "dst": d, "before": o, "after": n}
                    for s, d, o, n in drift.changed_edges
                ],
                "added_symbols": [{"path": p, "symbol": k} for p, k in drift.added_symbols],
                "removed_symbols": [{"path": p, "symbol": k} for p, k in drift.removed_symbols],
            },
        }

    def _tool_good_first_issues(self, arguments):
        atlas = self._build(arguments)
        limit = self._resolve_limit(arguments, default=15)
        issues = find_issues(atlas, limit=limit)
        return {
            "repo": atlas.name,
            "count": len(issues),
            "issues": [
                {
                    "rank": index,
                    "citation": f"{issue.path}:{issue.line}",
                    **asdict(issue),
                }
                for index, issue in enumerate(issues, 1)
            ],
        }

    def serve(self, in_stream, out_stream):
        """Serve JSON-RPC 2.0 MCP requests on binary streams until EOF."""
        while True:
            try:
                message, framing = read_message(in_stream)
            except ParseError as error:
                write_message(out_stream, _jsonrpc_error(None, -32700, str(error)), error.framing)
                continue
            if message is None:
                break
            response = self.handle_message(message)
            if response is not None:
                write_message(out_stream, response, framing)


def run_stdio_server(default_repo=None, in_stream=None, out_stream=None):
    """Run the MCP server over stdio binary streams."""
    server = MCPServer(default_repo=default_repo)
    server.serve(in_stream or sys.stdin.buffer, out_stream or sys.stdout.buffer)
    return 0


def build_mcp_parser():
    parser = argparse.ArgumentParser(
        prog="atlas-mcp",
        description="Run the Codebase Atlas JSON-RPC 2.0 stdio MCP server.",
    )
    parser.add_argument("--version", action="version", version=f"codebase-atlas {__version__}")
    parser.add_argument(
        "--repo",
        default=os.environ.get("ATLAS_DEFAULT_REPO"),
        help="optional default repository path when tool calls omit `repo`",
    )
    return parser


def main(argv=None, in_stream=None, out_stream=None, err=None):
    err = err or sys.stderr
    args = build_mcp_parser().parse_args(argv)
    if args.repo and not os.path.isdir(args.repo):
        err.write(f"atlas-mcp: {args.repo} is not a directory\n")
        return 2
    return run_stdio_server(default_repo=args.repo, in_stream=in_stream, out_stream=out_stream)


if __name__ == "__main__":
    sys.exit(main())
