"""MCP server tests: live stdio child-process round trips (NDJSON + Content-Length) and error handling."""
import io
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from atlas_test_support import ROOT, SAMPLE, main_for, run_cli, temp_repo  # noqa: E402

from codebase_atlas.analysis.drift import make_snapshot  # noqa: E402
from codebase_atlas.atlas import build_atlas  # noqa: E402
from codebase_atlas.mcp import MCPServer, read_message, write_message  # noqa: E402
from codebase_atlas.retrieval import NOT_SUPPORTED  # noqa: E402

EXPECTED_TOOLS = {
    "atlas_map",
    "atlas_reading_order",
    "atlas_impact",
    "atlas_ask",
    "atlas_drift",
    "atlas_good_first_issues",
}


def _send_and_recv(proc, msg, framing="ndjson"):
    write_message(proc.stdin, msg, framing=framing)
    response, resp_framing = read_message(proc.stdout)
    assert resp_framing == framing, f"expected {framing}, got {resp_framing}"
    return response


def _call_tool(proc, req_id, name, arguments, framing="ndjson"):
    return _send_and_recv(
        proc,
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        framing=framing,
    )


def test_live_child_process_ndjson_round_trip_all_tools():
    with temp_repo(copy_sample=True) as drift_repo:
        snap_path = os.path.join(os.path.dirname(drift_repo), "baseline.json")
        with open(snap_path, "w", encoding="utf-8") as handle:
            json.dump(make_snapshot(build_atlas(drift_repo)), handle)

        proc = subprocess.Popen(
            [sys.executable, "-m", "codebase_atlas", "mcp"],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            init = _send_and_recv(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "test-client", "version": "0.1"},
                    },
                },
                framing="ndjson",
            )
            assert init["id"] == 1
            assert init["result"]["protocolVersion"] == "2025-03-26"
            assert init["result"]["serverInfo"]["name"] == "codebase-atlas"
            assert "tools" in init["result"]["capabilities"]

            # Notification must not emit any response
            write_message(
                proc.stdin,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                framing="ndjson",
            )

            pong = _send_and_recv(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping"}, framing="ndjson")
            assert pong == {"jsonrpc": "2.0", "id": 2, "result": {}}

            listed = _send_and_recv(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, framing="ndjson")
            tools = listed["result"]["tools"]
            assert {t["name"] for t in tools} == EXPECTED_TOOLS
            for tool in tools:
                assert tool["annotations"]["readOnlyHint"] is True
                assert "repo" in tool["inputSchema"]["properties"]

            # 1. atlas_map (full + single module)
            res = _call_tool(proc, 4, "atlas_map", {"repo": SAMPLE})
            assert res["result"]["isError"] is False
            data = json.loads(res["result"]["content"][0]["text"])
            assert data == res["result"]["structuredContent"]
            assert data["summary"]["module_count"] == 14
            assert any(e["path"] == "main.py" for e in data["entry_points"])
            assert any(e["src"] == "inventory/report.py" and e["dst"] == "inventory/store.py" for e in data["edges"])

            res_mod = _call_tool(proc, 5, "atlas_map", {"repo": SAMPLE, "module": "inventory/store.py"})
            assert res_mod["result"]["isError"] is False
            mod_data = json.loads(res_mod["result"]["content"][0]["text"])
            assert mod_data["module"]["path"] == "inventory/store.py"
            assert any(s["name"] == "load_items" for s in mod_data["module"]["symbols"])

            # 2. atlas_reading_order
            res_order = _call_tool(proc, 6, "atlas_reading_order", {"repo": SAMPLE, "limit": 4})
            assert res_order["result"]["isError"] is False
            order_data = json.loads(res_order["result"]["content"][0]["text"])
            assert order_data["total_steps"] == 15
            assert len(order_data["steps"]) == 4
            assert order_data["steps"][0]["target"] == "README.md"
            assert order_data["steps"][0]["order"] == 1

            # 3. atlas_impact (multiple modified files)
            res_impact = _call_tool(
                proc,
                7,
                "atlas_impact",
                {"repo": SAMPLE, "targets": ["inventory/models.py", "web/src/types.ts"]},
            )
            assert res_impact["result"]["isError"] is False
            impact_data = json.loads(res_impact["result"]["content"][0]["text"])
            assert impact_data["overall_risk"] == "high"
            assert impact_data["summary"]["analyzed_count"] == 2
            assert "inventory/store.py" in impact_data["summary"]["direct_dependents"]
            assert "web/src/cart.ts" in impact_data["summary"]["direct_dependents"]
            assert "main.py" in impact_data["summary"]["transitive_dependents"]

            # 4. atlas_ask (supported + honest refusal)
            res_ask = _call_tool(
                proc,
                8,
                "atlas_ask",
                {"repo": SAMPLE, "question": "Where is load_items used?", "limit": 3},
            )
            assert res_ask["result"]["isError"] is False
            ask_data = json.loads(res_ask["result"]["content"][0]["text"])
            assert ask_data["supported"] is True
            assert len(ask_data["evidence"]) >= 1
            assert any(ev["citation"] == "inventory/store.py:8" for ev in ask_data["evidence"])

            res_refuse = _call_tool(
                proc,
                9,
                "atlas_ask",
                {"repo": SAMPLE, "question": "How does the payment gateway process refunds?"},
            )
            assert res_refuse["result"]["isError"] is False
            refuse_data = json.loads(res_refuse["result"]["content"][0]["text"])
            assert refuse_data["supported"] is False
            assert refuse_data["message"].startswith(NOT_SUPPORTED)
            assert refuse_data["evidence"] == []

            # 5. atlas_drift (clean then drifted)
            res_drift_clean = _call_tool(
                proc,
                10,
                "atlas_drift",
                {"repo": drift_repo, "snapshot_path": snap_path},
            )
            assert res_drift_clean["result"]["isError"] is False
            drift_clean = json.loads(res_drift_clean["result"]["content"][0]["text"])
            assert drift_clean["has_drift"] is False

            with open(os.path.join(drift_repo, "inventory/store.py"), "a", encoding="utf-8") as handle:
                handle.write("\n\ndef restock_all(items):\n    return items\n")

            res_drift_dirty = _call_tool(
                proc,
                11,
                "atlas_drift",
                {"repo": drift_repo, "snapshot_path": snap_path},
            )
            assert res_drift_dirty["result"]["isError"] is False
            drift_dirty = json.loads(res_drift_dirty["result"]["content"][0]["text"])
            assert drift_dirty["has_drift"] is True
            assert {"path": "inventory/store.py", "symbol": "function restock_all"} in drift_dirty["drift"]["added_symbols"]

            # 6. atlas_good_first_issues
            res_issues = _call_tool(proc, 12, "atlas_good_first_issues", {"repo": SAMPLE, "limit": 3})
            assert res_issues["result"]["isError"] is False
            issues_data = json.loads(res_issues["result"]["content"][0]["text"])
            assert issues_data["count"] == 3
            assert issues_data["issues"][0]["rank"] == 1
            assert ":" in issues_data["issues"][0]["citation"]
            assert "TODO" in issues_data["issues"][0]["title"]
        finally:
            proc.stdin.close()
            stderr_out = proc.stderr.read().decode("utf-8", errors="replace")
            rc = proc.wait(timeout=10)
            assert rc == 0, f"server exited {rc}: {stderr_out}"


def test_live_child_process_content_length_framing():
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "bin", "atlas-mcp")],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        init = _send_and_recv(
            proc,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            framing="content-length",
        )
        assert init["result"]["protocolVersion"] == "2024-11-05"

        write_message(
            proc.stdin,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            framing="content-length",
        )

        # Include an extra Content-Type header to verify multi-header parsing
        payload = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode("utf-8")
        proc.stdin.write(
            f"Content-Length: {len(payload)}\r\nContent-Type: application/vscode-jsonrpc; charset=utf-8\r\n\r\n".encode("ascii")
            + payload
        )
        proc.stdin.flush()
        pong, framing = read_message(proc.stdout)
        assert framing == "content-length" and pong == {"jsonrpc": "2.0", "id": 2, "result": {}}

        res = _call_tool(
            proc,
            3,
            "atlas_impact",
            {"repo": SAMPLE, "target": "load_items"},
            framing="content-length",
        )
        assert res["result"]["isError"] is False
        data = json.loads(res["result"]["content"][0]["text"])
        assert data["overall_risk"] == "high"
        assert data["results"][0]["kind"] == "symbol"
    finally:
        proc.stdin.close()
        stderr_out = proc.stderr.read().decode("utf-8", errors="replace")
        rc = proc.wait(timeout=10)
        assert rc == 0, f"server exited {rc}: {stderr_out}"


def test_mcp_default_repo_option():
    proc = subprocess.Popen(
        [sys.executable, "-m", "codebase_atlas", "mcp", "--repo", SAMPLE],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        listed = _send_and_recv(proc, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        for tool in listed["result"]["tools"]:
            assert "repo" not in tool["inputSchema"]["required"]

        res = _call_tool(proc, 2, "atlas_reading_order", {"limit": 2})
        assert res["result"]["isError"] is False
        data = json.loads(res["result"]["content"][0]["text"])
        assert data["steps"][0]["target"] == "README.md"
    finally:
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0


def test_mcp_error_handling_for_invalid_paths_tools_methods_and_json():
    in_buf = io.BytesIO()
    out_buf = io.BytesIO()

    # 1. Malformed JSON line
    in_buf.write(b"{not-valid-json\n")
    # 2. Unknown method
    write_message(in_buf, {"jsonrpc": "2.0", "id": 1, "method": "does/not/exist"})
    # 3. Unknown tool
    write_message(in_buf, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                           "params": {"name": "atlas_nonexistent", "arguments": {}}})
    # 4. Invalid repo path
    write_message(in_buf, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                           "params": {"name": "atlas_map", "arguments": {"repo": "/no/such/repo/path"}}})
    # 5. Missing impact targets
    write_message(in_buf, {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                           "params": {"name": "atlas_impact", "arguments": {"repo": SAMPLE}}})
    # 6. Invalid snapshot path
    write_message(in_buf, {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                           "params": {"name": "atlas_drift", "arguments": {"repo": SAMPLE, "snapshot_path": "nope.json"}}})
    # 7. Unknown module in atlas_map
    write_message(in_buf, {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                           "params": {"name": "atlas_map", "arguments": {"repo": SAMPLE, "module": "missing.py"}}})
    # 8. Recovery check: valid ping after all errors
    write_message(in_buf, {"jsonrpc": "2.0", "id": 7, "method": "ping"})

    in_buf.seek(0)
    MCPServer().serve(in_buf, out_buf)
    out_buf.seek(0)

    responses = []
    while True:
        msg, _ = read_message(out_buf)
        if msg is None:
            break
        responses.append(msg)

    assert len(responses) == 8
    assert responses[0]["error"]["code"] == -32700
    assert responses[1]["id"] == 1 and responses[1]["error"]["code"] == -32601
    assert responses[2]["id"] == 2 and responses[2]["error"]["code"] == -32602 and "Unknown tool" in responses[2]["error"]["message"]
    assert responses[3]["id"] == 3 and responses[3]["result"]["isError"] is True and "not a directory" in responses[3]["result"]["content"][0]["text"]
    assert responses[4]["id"] == 4 and responses[4]["result"]["isError"] is True and "targets" in responses[4]["result"]["content"][0]["text"]
    assert responses[5]["id"] == 5 and responses[5]["result"]["isError"] is True and "Cannot read snapshot" in responses[5]["result"]["content"][0]["text"]
    assert responses[6]["id"] == 6 and responses[6]["result"]["isError"] is True and "No module" in responses[6]["result"]["content"][0]["text"]
    assert responses[7] == {"jsonrpc": "2.0", "id": 7, "result": {}}


def test_mcp_cli_invalid_default_repo_exits_2():
    code, _, err = run_cli("mcp", "--repo", os.path.join(SAMPLE, "does-not-exist"))
    assert code == 2 and "not a directory" in err


def test_mcp_content_length_parse_errors_and_exclude():
    in_buf = io.BytesIO()
    out_buf = io.BytesIO()

    # Invalid JSON payload inside Content-Length frame
    bad_body = b"{broken"
    in_buf.write(f"Content-Length: {len(bad_body)}\r\n\r\n".encode("ascii") + bad_body)
    # Valid Content-Length call with exclude
    write_message(
        in_buf,
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "atlas_map", "arguments": {"repo": SAMPLE, "exclude": ["go"]}},
        },
        framing="content-length",
    )
    in_buf.seek(0)
    MCPServer().serve(in_buf, out_buf)
    out_buf.seek(0)

    err_msg, framing1 = read_message(out_buf)
    assert framing1 == "content-length" and err_msg["error"]["code"] == -32700

    ok_msg, framing2 = read_message(out_buf)
    assert framing2 == "content-length" and ok_msg["id"] == 9
    data = json.loads(ok_msg["result"]["content"][0]["text"])
    assert "go" not in data["summary"]["languages"]
    assert data["summary"]["module_count"] == 10

    proc = subprocess.run(
        [sys.executable, "-m", "codebase_atlas.mcp", "--version"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0 and "codebase-atlas" in proc.stdout


if __name__ == "__main__":
    main_for(globals())
