"""Local-only real ProjectStore/API/card persistence for the runtime smoke."""
from __future__ import annotations

import argparse
import json
import secrets
import socket
import sys
from pathlib import Path

INSTALL_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(INSTALL_ROOT))

from fastapi import FastAPI
import uvicorn

from substar_core.agent import http_api as chat_http
from substar_core.agent.service import AgentManager, Execution
from substar_core.domain import ChangeProvenance, DisplayCue, EditorDocument
from substar_core.editor import agent_api, http_api
from substar_core.storage import ProjectStore


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    directory = parser.parse_args().directory.resolve()
    roots = directory / "projects"
    project_id = "smoke"
    store = ProjectStore.create(roots / project_id / "project", project_id=project_id)
    document = EditorDocument("smoke-document", (), (), (
        DisplayCue("smoke-cue", 0, (), 0, 2, source_text="Hello world."),
    ))
    revision = store.save(document, provenance=ChangeProvenance("import", "runtime-smoke"))
    http_api._projects_root = lambda: roots
    manager = AgentManager(
        route_loader=lambda: {"provider": "deepseek", "model": "substar-smoke", "base_url": "http://127.0.0.1:1",
                              "api_key": "fixture-placeholder", "reasoning_effort": "high", "max_tokens": 1000},
        runtime_status=lambda: {"ready": True, "code": "ready", "message": "local fixture"},
        runtime_root=directory / "runtime",
    )
    chat_http.manager = manager
    # This fixture receives the external SDK's callback in a real manager. It
    # owns the single in-flight Execution; it never starts a second model worker.
    with manager._lock:
        state = manager._load(project_id)
        session_id = state["active_session_id"]
        execution = Execution(project_id, session_id, "turn_smoke", secrets.token_urlsafe(32))
        manager._executions[execution.run_id] = execution
        state["sessions"][session_id]["run"] = {
            "run_id": execution.run_id, "state": "running", "phase": "tool", "message": "MCP smoke",
            "basis_revision_id": revision.revision_id, "intent": "review",
        }
        manager._save(project_id, state)
    application = FastAPI()
    application.include_router(agent_api.router, prefix="/api")
    application.include_router(chat_http.router)

    @application.get("/__fixture__/state")
    def fixture_state():
        result = manager.snapshot(project_id)
        result.pop("access_token", None)
        return result

    server = uvicorn.Server(uvicorn.Config(application, host="127.0.0.1", port=0, log_level="warning"))

    @application.post("/__fixture__/shutdown")
    def fixture_shutdown():
        server.should_exit = True
        return {"stopping": True}

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(32)
        context = {
            "origin": f"http://127.0.0.1:{listener.getsockname()[1]}", "project_id": project_id,
            "session_id": session_id, "turn_id": execution.run_id, "actor": "Substar Agent",
            "model": "substar-smoke", "callback_token": execution.callback_token,
        }
        directory.mkdir(parents=True, exist_ok=True)
        context_file = directory / "context.json"
        context_file.write_text(json.dumps(context), encoding="utf-8")
        context_file.chmod(0o600)
        print(json.dumps({"ready": True, "origin": context["origin"], "context_file": str(context_file)}), flush=True)
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
