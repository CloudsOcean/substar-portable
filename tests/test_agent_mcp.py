from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys

from substar_core.agent.mcp_server import dispatch, serve
from substar_core.agent.tools import ToolContext, ToolError


def test_stdio_subprocess_initializes_and_lists_tools_without_context_credentials():
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    completed = subprocess.run([sys.executable, "-m", "substar_core.agent.mcp_server"],
        cwd=Path(__file__).resolve().parents[1], input="\n".join(json.dumps(message) for message in messages) + "\n",
        capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert completed.returncode == 0
    assert completed.stderr == ""
    responses = [json.loads(line) for line in completed.stdout.splitlines()]
    assert [item["id"] for item in responses] == [1, 2]
    assert responses[0]["result"]["protocolVersion"] == "2024-11-05"
    names = {item["name"] for item in responses[1]["result"]["tools"]}
    assert {"apply_operations", "emit_review_report", "start_program_task"} <= names


def test_context_file_reloads_each_call_and_keeps_callback_secret_out_of_output(tmp_path, monkeypatch):
    path = tmp_path / "context.json"
    monkeypatch.setenv("SUBSTAR_AGENT_CONTEXT_FILE", str(path))
    observed = []

    class Bridge:
        def __init__(self, context):
            observed.append(context)

        def call(self, *_):
            return {"read": True}

        def close(self):
            pass

    for turn in ("turn-a", "turn-b"):
        path.write_text(json.dumps({"origin": "http://localhost:8769", "project_id": "demo",
            "session_id": "session", "turn_id": turn, "callback_token": "secret-" + turn}), encoding="utf-8")
        response = dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": "read_project", "arguments": {}}}, bridge_factory=Bridge)
        assert response["result"]["isError"] is False
        assert "secret-" not in json.dumps(response)
    assert [context.turn_id for context in observed] == ["turn-a", "turn-b"]
    assert [context.callback_token for context in observed] == ["secret-turn-a", "secret-turn-b"]


def test_tool_errors_are_structured_results_and_resources_close():
    closed = []

    class Bridge:
        def __init__(self, context):
            pass

        def call(self, *_):
            raise ToolError("revision_conflict", "Read the current revision", status=409)

        def close(self):
            closed.append(True)

    response = dispatch({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "apply_operations"}},
        context_loader=lambda: ToolContext("http://localhost", "demo", "session", "turn"), bridge_factory=Bridge)
    assert response["id"] == 9
    assert response["result"]["isError"] is True
    assert response["result"]["structuredContent"]["error"]["status"] == 409
    assert closed == [True]


def test_stdio_recovers_after_parse_error_and_ignores_notifications():
    source = io.StringIO('not json\n{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                         '{"jsonrpc":"2.0","id":3,"method":"ping"}\n')
    output = io.StringIO()
    serve(source, output)
    responses = [json.loads(line) for line in output.getvalue().splitlines()]
    assert responses[0]["error"]["code"] == -32700
    assert responses[1] == {"jsonrpc": "2.0", "id": 3, "result": {}}


def test_invalid_context_errors_do_not_disclose_context_contents(tmp_path, monkeypatch):
    path = tmp_path / "context.json"
    path.write_text('{"callback_token":"secret-partial-write"', encoding="utf-8")
    monkeypatch.setenv("SUBSTAR_AGENT_CONTEXT_FILE", str(path))
    response = dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_project"}})
    assert response["result"]["isError"] is True
    assert response["result"]["structuredContent"]["error"]["code"] == "context_unavailable"
    assert "secret-partial-write" not in json.dumps(response)
