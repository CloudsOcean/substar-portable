from __future__ import annotations

import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from substar_core.agent import http_api as chat_http
from substar_core.agent.service import AgentManager
from substar_core.domain import ChangeProvenance, DisplayCue, DisplayToken, EditorDocument, SourceToken
from substar_core.editor import http_api as editor_http
from substar_core.storage import ProjectStore

SECRET = "fixture-only-credential"


class ControlledAdapter:
    def __init__(self, config, *, reports=False):
        self.config = config
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls = 0
        self.closed = False
        self.reports = reports

    def run(self, prompt, on_event):
        self.calls += 1
        self.entered.set()
        self.release.wait(3)
        on_event({"type": "assistant", "id": str(self.calls), "content": "已读取当前字幕。"})
        return SimpleNamespace(final_response="处理完成。", finish_reason="stop")

    def cancel(self):
        self.release.set()
        return True

    def close(self):
        self.closed = True
        self.release.set()


@pytest.fixture
def project(tmp_path, monkeypatch):
    roots = tmp_path / "projects"
    source = SourceToken.create(index=0, text="Hello", start=0, end=1)
    token = DisplayToken.create(position=0, text=source.text, source_token_ids=[source.token_id],
                                provenance=ChangeProvenance("source", "fixture"))
    cue = DisplayCue.create(index=0, display_token_ids=[token.token_id], start=0, end=1)
    document = EditorDocument.create(document_key="agent-test", source_tokens=[source], display_tokens=[token], cues=[cue])
    for project_id in ["one", "two"]:
        store = ProjectStore.create(roots / project_id / "project", project_id=project_id)
        store.save(document, provenance=ChangeProvenance("source", "fixture"))
    monkeypatch.setattr(editor_http, "_projects_root", lambda: roots)
    revision = editor_http.open_project_store("one").load_latest()
    return roots, revision, cue


@pytest.fixture
def application(project, tmp_path, monkeypatch):
    adapters = []
    def factory(config):
        adapter = ControlledAdapter(config)
        adapters.append(adapter)
        return adapter
    route = lambda: {"provider":"deepseek", "model":"fixture", "base_url":"https://model.invalid",
                     "api_key":SECRET, "reasoning_effort":"high", "max_tokens":1000}
    manager = AgentManager(route_loader=route, runtime_status=lambda: {"ready":True,"code":"ready","message":"ready"},
                           adapter_factory=factory, runtime_root=tmp_path/"runtime")
    monkeypatch.setattr(chat_http, "manager", manager)
    app = FastAPI()
    app.include_router(chat_http.router)
    with TestClient(app, base_url="http://127.0.0.1:8769", client=("127.0.0.1", 50000)) as client:
        yield client, manager, adapters
    manager.shutdown()


def payload(revision, request_id="request-one", **changes):
    return {"message":"检查字幕", "expected_revision_id":revision.revision_id,
            "client_request_id":request_id, "selected_cue_ids":[], "intent":"chat", **changes}


def headers(manager):
    return {"X-Substar-Agent-Token": manager.access_token}


def wait_adapter(adapters):
    deadline = time.monotonic() + 2
    while not adapters and time.monotonic() < deadline:
        time.sleep(.005)
    assert adapters and adapters[0].entered.wait(2)
    return adapters[0]


def wait_for(client, state):
    deadline=time.monotonic()+4
    while time.monotonic()<deadline:
        value=client.get("/api/agent/projects/one/harness").json()
        if value["run"] and value["run"]["state"] in state:
            return value
        time.sleep(.01)
    raise AssertionError(value)


def test_message_idempotency_and_saved_conversation(application, project):
    client,manager,adapters=application
    _,revision,_=project
    body=payload(revision)
    one=client.post("/api/agent/projects/one/harness/messages",json=body,headers=headers(manager))
    assert one.status_code==202
    run=one.json()["run"]["run_id"]
    two=client.post("/api/agent/projects/one/harness/messages",json=body,headers=headers(manager))
    assert two.status_code==202 and two.json()["run"]["run_id"]==run
    changed=client.post("/api/agent/projects/one/harness/messages",json={**body,"message":"不同指令"},headers=headers(manager))
    assert changed.status_code==409
    wait_adapter(adapters)
    adapters[0].release.set()
    result=wait_for(client,{"succeeded"})
    assert adapters[0].calls==1
    assert len([m for m in result["session"]["messages"] if m["role"]=="user"])==1
    assert SECRET not in json.dumps(result)
    assert "callback_token" not in json.dumps(result)
    persisted=json.loads((project[0]/"one/agent_chat/state.json").read_text())
    assert SECRET not in json.dumps(persisted)
    assert persisted["sessions"][result["session"]["session_id"]]["run"]["state"]=="succeeded"


def test_revision_and_selection_guard_before_model(application, project):
    client,manager,adapters=application
    _,revision,_=project
    for body in [
        payload(revision, expected_revision_id="old-revision"),
        payload(revision, selected_cue_ids=["cue-not-in-project"]),
    ]:
        response=client.post("/api/agent/projects/one/harness/messages",json=body,headers=headers(manager))
        assert response.status_code==409
    assert adapters==[]


def test_full_access_endpoint_rejects_cross_origin_and_missing_token(application, project):
    client,manager,adapters=application
    _,revision,_=project
    path="/api/agent/projects/one/harness/messages"
    assert client.post(path,json=payload(revision)).status_code==403
    assert client.post(path,json=payload(revision),headers={**headers(manager),"Origin":"https://foreign.invalid"}).status_code==403
    assert client.get("/api/agent/projects/one/harness",headers={"Host":"rebind.invalid:8769"}).status_code==403
    assert client.get("/api/agent/projects/one/harness",headers={"Sec-Fetch-Site":"cross-site"}).status_code==403
    assert adapters==[]


def test_review_card_uses_real_cue_and_is_required(application, project):
    client,manager,adapters=application
    _,revision,cue=project
    response=client.post("/api/agent/projects/one/harness/messages",
        json=payload(revision,intent="review"),headers=headers(manager))
    data=response.json()
    wait_adapter(adapters)
    context=adapters[0].config.mcp_context
    url=f'/api/agent/projects/one/harness/sessions/{data["session"]["session_id"]}/events'
    event={"run_id":data["run"]["run_id"],"event":{"type":"card","card":{
        "type":"review","revision_id":revision.revision_id,"title":"审阅结果","summary":"检查 1 条",
        "rows":[{"cue_id":cue.cue_id,"display_number":999,"source":"伪造来源","start":900,
                 "category":"punctuation","severity":"low","issue":"检查句末标点","suggestion":"Hello."}]}}}
    denied=client.post(url,json=event,headers=headers(manager))
    assert denied.status_code==403
    actual=client.post(url,json=event,headers={"X-Substar-Agent-Token":context["callback_token"]})
    assert actual.status_code==200
    row=actual.json()["card"]["rows"][0]
    assert row["display_number"]==1 and row["source"]=="Hello" and row["start"]==0
    adapters[0].release.set()
    result=wait_for(client,{"succeeded"})
    assert len(result["session"]["cards"])==1
    assert adapters[0].calls==1
    assert client.post(url,json=event,headers={"X-Substar-Agent-Token":context["callback_token"]}).status_code==403


def test_missing_review_card_does_not_fabricate_success(application, project):
    client,manager,adapters=application
    client.post("/api/agent/projects/one/harness/messages",
                json=payload(project[1],intent="review"),headers=headers(manager))
    wait_adapter(adapters)
    adapters[0].release.set()
    result=wait_for(client,{"failed"})
    assert result["run"]["error"]["code"]=="review_report_missing"
    assert result["session"]["cards"]==[]
    assert adapters[0].calls==2


def test_cancel_exact_project_and_keep_previous_messages(application, project):
    client,manager,adapters=application
    data=client.post("/api/agent/projects/one/harness/messages",json=payload(project[1]),
                     headers=headers(manager)).json()
    wait_adapter(adapters)
    run_id=data["run"]["run_id"]
    wrong=client.post("/api/agent/projects/two/harness/cancel",json={"run_id":run_id},headers=headers(manager))
    assert wrong.status_code==409
    result=client.post("/api/agent/projects/one/harness/cancel",json={"run_id":run_id},headers=headers(manager))
    assert result.status_code==200
    result=wait_for(client,{"cancelled"})
    assert result["session"]["messages"][0]["role"]=="user"
    assert adapters[0].closed


def test_new_session_preserves_history_and_is_idempotent(application, project):
    client,manager,adapters=application
    initial=client.get("/api/agent/projects/one/harness").json()
    request={"expected_revision_id":project[1].revision_id,"client_request_id":"new-session"}
    first=client.post("/api/agent/projects/one/harness/sessions",json=request,headers=headers(manager)).json()
    second=client.post("/api/agent/projects/one/harness/sessions",json=request,headers=headers(manager)).json()
    assert first["session"]["session_id"]==second["session"]["session_id"]
    assert first["session"]["session_id"]!=initial["session"]["session_id"]
    saved=json.loads((project[0]/"one/agent_chat/state.json").read_text())
    assert len(saved["sessions"])==2


def test_restart_marks_abandoned_turn_interrupted_without_reexecution(application, project):
    client,manager,adapters=application
    initial=client.get("/api/agent/projects/one/harness").json()
    path=project[0]/"one/agent_chat/state.json"
    state=json.loads(path.read_text())
    session=state["sessions"][initial["session"]["session_id"]]
    session["run"]={"run_id":"abandoned","state":"running","phase":"tool","message":"pending"}
    path.write_text(json.dumps(state))
    result=client.get("/api/agent/projects/one/harness").json()
    assert result["run"]["state"]=="interrupted"
    assert adapters==[]


def test_update_reservation_prevents_new_work(application, project):
    client,manager,adapters=application
    with manager.reserve_update():
        response=client.post("/api/agent/projects/one/harness/messages",json=payload(project[1]),headers=headers(manager))
    assert response.status_code==409
    assert response.json()["detail"]["code"]=="runtime_stopping"
    assert adapters==[]


def _pause_worker_phase(manager, monkeypatch, phase):
    reached, release = threading.Event(), threading.Event()
    original_update = manager._update

    def update(execution, mutate):
        original_update(execution, mutate)
        if threading.current_thread() is not execution.thread or reached.is_set():
            return
        with manager._lock:
            state = manager._load(execution.project_id)
            current = state["sessions"][execution.session_id]["run"]
            selected = current["phase"] == phase
        if selected:
            reached.set()
            assert release.wait(3), "test did not release the paused worker"

    monkeypatch.setattr(manager, "_update", update)
    return reached, release


def test_cancel_after_running_state_before_adapter_start_fences_model(application, project, monkeypatch):
    client, manager, adapters = application
    reached, release = _pause_worker_phase(manager, monkeypatch, "working")
    original_run = ControlledAdapter.run

    def fenced_run(adapter, prompt, on_event):
        # Match the real HarnessAdapter: close permanently fences future runs,
        # while cancel on an idle adapter alone does not provide that fence.
        if adapter.closed:
            raise RuntimeError("adapter closed before run")
        return original_run(adapter, prompt, on_event)

    monkeypatch.setattr(ControlledAdapter, "run", fenced_run)
    response = client.post("/api/agent/projects/one/harness/messages",
        json=payload(project[1]), headers=headers(manager)).json()
    assert reached.wait(2)
    execution = manager._executions[response["run"]["run_id"]]
    try:
        cancelled = client.post("/api/agent/projects/one/harness/cancel",
            json={"run_id": execution.run_id}, headers=headers(manager))
        assert cancelled.status_code == 200
        assert adapters[0].closed
    finally:
        release.set()
    execution.thread.join(timeout=2)
    assert not execution.thread.is_alive()
    assert adapters[0].calls == 0
    assert not manager.busy()
    assert manager.snapshot("one")["run"]["state"] == "cancelled"


def test_cancel_between_review_turn_and_report_turn_starts_no_second_model_call(application, project, monkeypatch):
    client, manager, adapters = application
    reached, release = _pause_worker_phase(manager, monkeypatch, "report")
    response = client.post("/api/agent/projects/one/harness/messages",
        json=payload(project[1], intent="review"), headers=headers(manager)).json()
    adapter = wait_adapter(adapters)
    adapter.release.set()
    assert reached.wait(2)
    execution = manager._executions[response["run"]["run_id"]]
    try:
        cancelled = client.post("/api/agent/projects/one/harness/cancel",
            json={"run_id": execution.run_id}, headers=headers(manager))
        assert cancelled.status_code == 200
    finally:
        release.set()
    execution.thread.join(timeout=2)
    assert adapter.calls == 1
    assert not manager.busy()
    assert manager.snapshot("one")["run"]["state"] == "cancelled"


def test_cancel_cleanup_error_still_releases_project_execution(application, project, monkeypatch):
    client, manager, adapters = application
    response = client.post("/api/agent/projects/one/harness/messages",
        json=payload(project[1]), headers=headers(manager)).json()
    adapter = wait_adapter(adapters)
    execution = manager._executions[response["run"]["run_id"]]
    original_close = adapter.close

    def failing_close():
        original_close()
        raise OSError("simulated runtime cleanup error")

    monkeypatch.setattr(adapter, "close", failing_close)
    cancelled = client.post("/api/agent/projects/one/harness/cancel",
        json={"run_id": execution.run_id}, headers=headers(manager))
    assert cancelled.status_code == 200
    execution.thread.join(timeout=2)
    assert not manager.busy()
    assert "one" not in manager._runtimes
    assert manager.snapshot("one")["run"]["state"] == "cancelled"


def test_cancelled_state_save_failure_cannot_skip_runtime_cleanup(application, project, monkeypatch):
    from substar_core.agent.service import Execution
    _, manager, adapters = application
    state = manager._load("one")
    session_id = state["active_session_id"]
    execution = Execution("one", session_id, "turn-save-failure", "fixture-callback")
    state["sessions"][session_id]["run"] = {"run_id": execution.run_id, "state": "queued", "phase": "queued"}
    manager._save("one", state)
    manager._executions[execution.run_id] = execution
    execution.cancelled.set()
    original_save = manager._save

    def fail_terminal_save(project_id, value):
        if value["sessions"][session_id]["run"]["state"] == "cancelled":
            raise OSError("simulated full disk")
        original_save(project_id, value)

    monkeypatch.setattr(manager, "_save", fail_terminal_save)
    with pytest.raises(OSError, match="simulated full disk"):
        manager._run(execution, payload(project[1]), "http://127.0.0.1:8769", project[0] / "one", manager._route_loader())
    assert adapters and adapters[0].closed
    assert not manager.busy()
    assert "one" not in manager._runtimes
    assert manager.snapshot("one")["run"]["state"] == "interrupted"


def test_cancel_request_save_failure_still_stops_running_adapter(application, project, monkeypatch):
    client, manager, adapters = application
    response = client.post("/api/agent/projects/one/harness/messages",
        json=payload(project[1]), headers=headers(manager)).json()
    adapter = wait_adapter(adapters)
    execution = manager._executions[response["run"]["run_id"]]
    original_save = manager._save

    def fail_cancelling_save(project_id, value):
        if value["sessions"][execution.session_id]["run"]["state"] == "cancelling":
            raise OSError("simulated cancellation persistence failure")
        original_save(project_id, value)

    monkeypatch.setattr(manager, "_save", fail_cancelling_save)
    try:
        with pytest.raises(OSError, match="cancellation persistence failure"):
            manager.cancel("one", execution.run_id)
        assert adapter.closed
    finally:
        adapter.release.set()
        execution.thread.join(timeout=2)
    assert not manager.busy()


def test_failed_review_turn_does_not_start_report_repair_model_call(application, project, monkeypatch):
    client, manager, adapters = application

    def failed_run(adapter, prompt, on_event):
        adapter.calls += 1
        adapter.entered.set()
        return SimpleNamespace(final_response="", finish_reason="error")

    monkeypatch.setattr(ControlledAdapter, "run", failed_run)
    response = client.post("/api/agent/projects/one/harness/messages",
        json=payload(project[1], intent="review"), headers=headers(manager))
    assert response.status_code == 202
    result = wait_for(client, {"failed"})
    assert adapters[0].calls == 1
    assert result["run"]["error"]["code"] == "agent_turn_failed"
