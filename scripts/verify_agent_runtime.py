"""Keyless installed-runtime smoke for release builds and local verification.

Run with the Python interpreter shipped in the portable application. This uses
the installed SDK's supported runtime resolver and sdk-minimal profile, an
isolated temporary Harness home, and the application's real MCP module. It
never submits a prompt, reads a real project, or contacts a model endpoint.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


INSTALL_ROOT = Path(__file__).resolve().parents[1]
if str(INSTALL_ROOT) not in sys.path:
    sys.path.insert(0, str(INSTALL_ROOT))

from substar_core.agent.harness import (  # noqa: E402
    HarnessAdapter, HarnessSessionConfig, runtime_availability,
)
from substar_core.agent.tools import tool_definitions  # noqa: E402


def discover_mcp_tools(timeout_seconds: float) -> list[str]:
    """Negotiate MCP and enumerate its real advertised tools over stdio."""
    frames = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "substar-runtime-smoke", "version": "1.0.0"},
        }},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    process = subprocess.run(
        [sys.executable, "-m", "substar_core.agent.mcp_server"],
        cwd=INSTALL_ROOT,
        env={**os.environ, "PYTHONPATH": str(INSTALL_ROOT), "PYTHONUTF8": "1"},
        input="".join(json.dumps(frame) + "\n" for frame in frames),
        capture_output=True, text=True, encoding="utf-8", timeout=timeout_seconds,
    )
    if process.returncode:
        raise RuntimeError("Substar MCP process failed to start")
    replies = [json.loads(line) for line in process.stdout.splitlines() if line.strip()]
    initialized = next((reply.get("result") for reply in replies if reply.get("id") == 1), None)
    listed = next((reply.get("result") for reply in replies if reply.get("id") == 2), None)
    if not initialized or initialized.get("serverInfo", {}).get("name") != "substar-project-tools":
        raise RuntimeError("Substar MCP initialization did not identify the project tool server")
    if not isinstance(listed, dict) or not isinstance(listed.get("tools"), list):
        raise RuntimeError("Substar MCP did not return its tool catalog")
    tools = listed["tools"]
    names = sorted(tool["name"] for tool in tools)
    expected = sorted(tool["name"] for tool in tool_definitions())
    if names != expected:
        raise RuntimeError("Substar MCP tool catalog does not match this application version")
    if not all(isinstance(tool.get("inputSchema"), dict) for tool in tools):
        raise RuntimeError("Substar MCP tool catalog contains an invalid input schema")
    return names


def verify_runtime(timeout_seconds: float = 30.0) -> dict[str, Any]:
    available = runtime_availability()
    if not available["ready"]:
        return {"ok": False, **available, "model_calls": 0}
    tool_names = discover_mcp_tools(timeout_seconds)
    with tempfile.TemporaryDirectory(prefix="substar-agent-smoke-") as temporary:
        root = Path(temporary)
        workspace = root / "工程 空格"
        workspace.mkdir()
        config = HarnessSessionConfig(
            session_id="substar-keyless-smoke", project_id="smoke-project",
            origin="http://127.0.0.1:1", dsh_home=root / "home", workspace=workspace,
            model="deepseek-v4-flash", base_url="http://127.0.0.1:1", api_key="",
            system_prompt="Substar installed-runtime startup verification.",
            mcp_context={"turn_id": "smoke-turn", "callback_token": "keyless-smoke-only"},
            installation_root=INSTALL_ROOT,
            initialize_timeout_seconds=timeout_seconds,
            request_timeout_seconds=timeout_seconds,
        )
        with HarnessAdapter(config) as adapter:
            working_directory = adapter.start()
            if Path(working_directory).resolve() != workspace.resolve():
                raise RuntimeError("SDK did not preserve the session's Unicode/spaced working directory")
    return {
        "ok": True, **available, "profile": "sdk-minimal", "model_calls": 0,
        "initialized": True, "session_created": True, "shutdown_completed": True,
        "mcp_tools": tool_names, "mcp_tool_count": len(tool_names),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=30.0, help="Startup/RPC timeout in seconds")
    arguments = parser.parse_args()
    if arguments.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        result = verify_runtime(arguments.timeout)
    except Exception as exc:
        result = {"ok": False, "code": "smoke_failed", "message": str(exc), "model_calls": 0}
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
