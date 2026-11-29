"""Minimal MCP stdio server for the SDK harness's project business tools.

Run with ``python -m substar_core.agent.mcp_server``. The parent writes
SUBSTAR_AGENT_CONTEXT_FILE atomically before each turn. Context and callback
credentials never appear in tools/list or model-facing tool descriptions.
"""
from __future__ import annotations

import json
import sys
from typing import Any, Callable, TextIO

from .tools import ProjectToolBridge, ToolContext, ToolError, tool_definitions


PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_MESSAGE_BYTES = 8 * 1024 * 1024


def _result(value: dict[str, Any], *, error=False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False, allow_nan=False)}],
            "structuredContent": value, "isError": error}


def dispatch(message: Any, *, context_loader: Callable[[], ToolContext] = ToolContext.from_environment,
             bridge_factory: Callable[..., ProjectToolBridge] = ProjectToolBridge) -> dict[str, Any] | None:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in message:
        return None
    reply = {"jsonrpc": "2.0", "id": message["id"]}
    method, params = message["method"], message.get("params", {})
    if not isinstance(params, dict):
        return {**reply, "error": {"code": -32602, "message": "Invalid params"}}
    if method == "initialize":
        proposed = params.get("protocolVersion")
        return {**reply, "result": {"protocolVersion": proposed if proposed in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "substar-project-tools", "version": "1.0.0"},
                "instructions": "Tools are bound to the editor's current project. Read kept content and use stable cue IDs; all times are original-media seconds. Preserve CAS revisions and reuse request IDs only for exact retries."}}
    if method == "ping":
        return {**reply, "result": {}}
    if method == "tools/list":
        return {**reply, "result": {"tools": tool_definitions()}}
    if method == "tools/call":
        bridge = None
        try:
            if not isinstance(params.get("name"), str):
                raise ToolError("invalid_arguments", "tools/call requires a tool name.")
            bridge = bridge_factory(context_loader())
            value = bridge.call(params["name"], params.get("arguments", {}))
            return {**reply, "result": _result(value)}
        except ToolError as exc:
            return {**reply, "result": _result(exc.to_dict(), error=True)}
        except Exception:
            # Do not leak local paths, HTTP headers or callback credentials to
            # model context when an unexpected implementation error occurs.
            print("substar-project-tools: tool execution failed", file=sys.stderr, flush=True)
            return {**reply, "result": _result({"error": {"code": "tool_failed", "message": "The Substar tool could not complete this request.", "retryable": False}}, error=True)}
        finally:
            if bridge is not None:
                bridge.close()
    return {**reply, "error": {"code": -32601, "message": "Method not found"}}


def serve(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout, *, handler=dispatch):
    while True:
        line = stdin.readline(MAX_MESSAGE_BYTES + 1)
        if not line:
            return
        if not line.strip():
            continue
        try:
            if len(line) > MAX_MESSAGE_BYTES:
                while line and not line.endswith("\n"):
                    line = stdin.readline(MAX_MESSAGE_BYTES + 1)
                raise ValueError("MCP message too large")
            message = json.loads(line, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except (ValueError, TypeError):
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            response = handler(message)
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False, allow_nan=False) + "\n")
            stdout.flush()


def main():
    # Windows pipes otherwise follow the console code page and corrupt CJK cues.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    serve()


if __name__ == "__main__":
    main()
