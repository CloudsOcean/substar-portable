from __future__ import annotations

import copy
from dataclasses import replace

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from substar_core.agent.tools import ProjectToolBridge, ToolContext, ToolError, tool_definitions
from substar_core.domain import ChangeProvenance, DisplayCue, DisplayToken, EditorDocument, SourceToken
from substar_core.editor import agent_api, http_api
from substar_core.storage import ProjectStore


class TestTransport:
    __test__ = False

    def __init__(self, client):
        self.client, self.calls = client, []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, copy.deepcopy(kwargs)))
        kwargs.pop("timeout", None)
        kwargs["follow_redirects"] = kwargs.pop("allow_redirects", False)
        return self.client.request(method, url, **kwargs)


@pytest.fixture
def project(tmp_path, monkeypatch):
    job = tmp_path / "demo"
    store = ProjectStore.create(job / "project", project_id="demo")
    document = EditorDocument("document", (), (), (
        DisplayCue("cue-a", 0, (), 0, 2, source_text="Hello world."),
        DisplayCue("cue-b", 1, (), 2, 5, source_text="世界，你好。"),
    ))
    initial = store.save(document, provenance=ChangeProvenance(kind="import", operation="test"))

    def open_store(project_id):
        assert project_id == "demo"
        return store

    def media_unavailable(_):
        raise HTTPException(404, "No media in this temporary fixture")

    monkeypatch.setattr(http_api, "open_project_store", open_store)
    monkeypatch.setattr(http_api, "project_job_path", lambda _: job)
    monkeypatch.setattr(http_api, "_project_media_source", media_unavailable)
    application = FastAPI()
    application.include_router(agent_api.router, prefix="/api")
    callbacks = []

    @application.post("/api/agent/projects/demo/harness/sessions/session/events")
    async def callback(request: Request):
        from substar_core.agent.http_api import RuntimeEventRequest
        assert request.headers["x-substar-agent-token"] == "private-callback"
        value = await request.json()
        RuntimeEventRequest.model_validate(value)
        callbacks.append(value)
        return {"card": {"id": "card-1", **value["event"]["card"]}}

    context = ToolContext("http://testserver", "demo", "session", "turn-1", callback_token="private-callback")
    with TestClient(application) as client:
        transport = TestTransport(client)
        bridge = ProjectToolBridge(context, transport=transport)
        yield bridge, store, initial, callbacks, transport
    ProjectStore.clear_memory_cache(store.root)


def edit(revision_id, request_id="first-edit", text="Hello, world!"):
    return {"request_id": request_id, "expected_revision_id": revision_id,
            "operations": [{"type": "set_source_text", "payload": {
                "cue_id": "cue-a", "text": text, "expected_source_text": "Hello world."}}],
            "reason": "Punctuation correction"}


def test_reads_real_project_and_searches_stable_ids(project):
    bridge, _, initial, _, _ = project
    page = bridge.call("read_project", {"limit": 1})
    assert page["revision_id"] == initial.revision_id
    assert page["scope"] == "kept"
    assert page["next_offset"] == 1
    assert page["rows"][0]["cue_id"] == "cue-a"
    assert "tokens" not in page["rows"][0]
    assert "tokens" in bridge.call("read_project", {"cue_id": "cue-a", "include_tokens": True})["rows"][0]
    search = bridge.call("search_cues", {"query": "HELLO"})
    assert search["total"] == 1
    assert search["rows"][0]["cue"] == 1
    assert bridge.call("search_cues", {"query": "你好"})["rows"][0]["cue_id"] == "cue-b"


def test_edit_reuses_real_transaction_receipt_across_bridge_restart(project):
    bridge, store, initial, _, transport = project
    arguments = edit(initial.revision_id)
    result = bridge.call("apply_operations", arguments)
    assert result["applied"] is True
    assert store.load_latest().document.cues[0].source_text == "Hello, world!"
    revision_count = len(store.list_revision_metadata())
    restarted = ProjectToolBridge(replace(bridge.context, turn_id="turn-2"), transport=transport)
    replay = restarted.call("apply_operations", arguments)
    assert replay["replayed"] is True
    assert replay["revision_id"] == result["revision_id"]
    assert len(store.list_revision_metadata()) == revision_count == 2
    assert agent_api.read_runs("demo")["runs"][0]["state"] == "succeeded"


def test_dry_run_then_commit_and_conflicting_reused_id(project):
    bridge, store, initial, _, _ = project
    arguments = edit(initial.revision_id)
    preview = bridge.call("apply_operations", {**arguments, "dry_run": True})
    assert preview["applied"] is False
    assert store.load_latest().revision_id == initial.revision_id
    committed = bridge.call("apply_operations", arguments)
    assert committed["applied"] is True
    with pytest.raises(ToolError) as caught:
        bridge.call("apply_operations", edit(initial.revision_id, text="Different text"))
    assert caught.value.code == "request_reused"
    assert len(store.list_revision_metadata()) == 2


def test_stale_revision_does_not_rebase_or_commit(project):
    bridge, store, initial, _, _ = project
    bridge.call("apply_operations", edit(initial.revision_id))
    with pytest.raises(ToolError) as caught:
        bridge.call("apply_operations", edit(initial.revision_id, request_id="second-edit"))
    assert caught.value.status == 409
    assert caught.value.code == "revision_conflict"
    assert len(store.list_revision_metadata()) == 2


def test_translation_write_uses_existing_independent_unit_contract(project):
    bridge, store, initial, _, _ = project
    result = bridge.call("write_translation_units", {
        "request_id": "translation-1", "expected_revision_id": initial.revision_id,
        "replace_cue_ids": ["cue-a", "cue-b"],
        "units": [{"unit_id": "unit-1", "source_cue_ids": ["cue-a", "cue-b"],
                   "start": 0, "end": 5, "text": "您好，世界。", "language": "zh-CN"}],
    })
    assert result["applied"] is True
    units = bridge.call("read_translation_units", {"cue_ids": ["cue-b"]})
    assert units["units"][0]["unit_id"] == "unit-1"
    assert units["units"][0]["source_cue_ids"] == ["cue-a", "cue-b"]
    assert units["revision_id"] == store.load_latest().revision_id


def test_cut_plan_uses_existing_transaction_and_source_clock(project):
    bridge, store, initial, _, _ = project
    result = bridge.call("write_cut_plan", {
        "request_id": "cut-1", "expected_revision_id": initial.revision_id, "name": "Keep second cue",
        "actions": [{"action": "remove", "start": 0, "end": 2, "reason": "Remove the first cue"}],
    })
    assert result["applied"] is True
    assert [row["cue_id"] for row in bridge.call("read_project")["rows"]] == ["cue-b"]
    assert len(bridge.call("read_project", {"scope": "all"})["rows"]) == 2
    assert len(store.list_revision_metadata()) == 2


def test_review_card_hydrates_real_cue_data_and_keeps_token_out_of_model_result(project):
    bridge, _, initial, callbacks, transport = project
    result = bridge.call("emit_review_report", {
        "revision_id": initial.revision_id, "title": "Terminology review", "summary": "One suggestion",
        "rows": [{"cue_id": "cue-b", "category": "wording", "severity": "info",
                  "issue": "Consider a formal greeting", "suggestion": "世界，您好。"}],
    })
    assert result["emitted"] is True
    assert result["card_id"] == "card-1"
    assert "rows" not in result
    card = callbacks[0]["event"]["card"]
    assert callbacks[0]["run_id"] == "turn-1"
    assert card["rows"][0] == {
        "cue_id": "cue-b", "display_number": 2, "start": 2, "end": 5,
        "source": "世界，你好。", "target": "", "category": "wording", "severity": "info",
        "issue": "Consider a formal greeting", "suggestion": "世界，您好。",
    }
    assert "private-callback" not in repr(result)
    assert "private-callback" not in repr(bridge.context)
    assert all("X-Substar-Agent-Token" not in call[2]["headers"]
               for call in transport.calls if not call[1].endswith("/events"))


def test_card_rejects_missing_cues_and_stale_revision_before_callback(project):
    bridge, _, initial, callbacks, _ = project
    with pytest.raises(ToolError) as unknown:
        bridge.call("emit_review_report", {"revision_id": initial.revision_id,
                    "rows": [{"cue_id": "invented", "issue": "A claim"}]})
    assert unknown.value.code == "cue_not_found"
    bridge.call("apply_operations", edit(initial.revision_id))
    with pytest.raises(ToolError) as stale:
        bridge.call("emit_review_report", {"revision_id": initial.revision_id, "rows": []})
    assert stale.value.code == "revision_conflict"
    assert callbacks == []


def test_card_does_not_accept_model_authored_display_numbers_or_source(project):
    bridge, _, initial, callbacks, transport = project
    with pytest.raises(ToolError) as error:
        bridge.call("emit_review_report", {"revision_id": initial.revision_id,
                    "rows": [{"cue_id": "cue-a", "issue": "A claim", "display_number": 999, "source": "invented"}]})
    assert error.value.code == "invalid_arguments"
    assert callbacks == [] and transport.calls == []


def test_review_card_default_severity_matches_http_contract(project):
    bridge, _, initial, callbacks, _ = project
    bridge.call("emit_review_report", {"revision_id": initial.revision_id,
                "rows": [{"cue_id": "cue-a", "issue": "Check this wording"}]})
    assert callbacks[0]["event"]["card"]["rows"][0]["severity"] == "medium"


def test_review_card_kept_scope_matches_partially_cut_cue_text(project):
    bridge, store, initial, callbacks, _ = project
    sources = [SourceToken.create(index=index, text=text, start=index, end=index + 1)
               for index, text in enumerate(("Discard", "Keep"))]
    provenance = ChangeProvenance("source", "fixture")
    tokens = [DisplayToken.create(position=index, text=source.text,
              source_token_ids=[source.token_id], provenance=provenance)
              for index, source in enumerate(sources)]
    cue = DisplayCue("cue-partial", 0, tuple(token.token_id for token in tokens), 0, 2)
    document = EditorDocument("document", tuple(sources), tuple(tokens), (cue,))
    with_words = store.save(document, provenance=provenance, expected_revision_id=initial.revision_id)
    cut = bridge.call("write_cut_plan", {"request_id": "partial-cut", "expected_revision_id": with_words.revision_id,
        "name": "Remove the first word", "actions": [{"action": "remove", "start": 0, "end": 1}]})
    kept = bridge.call("read_project")
    assert kept["rows"][0]["source"] == "Keep"
    assert kept["rows"][0]["partial"] is True
    report = {"revision_id": cut["revision_id"], "rows": [{"cue_id": cue.cue_id, "issue": "Check the kept word"}]}
    bridge.call("emit_review_report", report)
    bridge.call("emit_review_report", {**report, "scope": "all"})
    kept_card, all_card = [callback["event"]["card"] for callback in callbacks]
    assert kept_card["scope"] == "kept" and kept_card["rows"][0]["source"] == "Keep"
    assert all_card["scope"] == "all" and all_card["rows"][0]["source"] == "Discard Keep"


def test_review_card_kept_scope_rejects_fully_cut_cue(project):
    bridge, _, initial, callbacks, _ = project
    result = bridge.call("write_cut_plan", {"request_id": "remove-cue", "expected_revision_id": initial.revision_id,
        "name": "Remove first cue", "actions": [{"action": "remove", "start": 0, "end": 2}]})
    with pytest.raises(ToolError) as error:
        bridge.call("emit_review_report", {"revision_id": result["revision_id"],
                    "rows": [{"cue_id": "cue-a", "issue": "Should not review removed text"}]})
    assert error.value.code == "cue_not_found"
    assert callbacks == []


def test_project_override_and_path_traversal_are_not_tool_inputs(project):
    bridge, _, _, _, transport = project
    with pytest.raises(ToolError):
        bridge.call("read_project", {"project_id": "other-project"})
    assert transport.calls == []
    for project_id in ("../other", "other/project", "..", "https://example.com"):
        with pytest.raises(ToolError):
            ToolContext("http://localhost:8769", project_id, "session", "turn")


class FakeResponse:
    def __init__(self, value, status=200):
        self.value, self.status_code, self.text = value, status, ""

    def json(self):
        return copy.deepcopy(self.value)


class RecordingTransport:
    def __init__(self, responder):
        self.responder, self.calls = responder, []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.responder(method, url, kwargs)


def fake_bridge(responder):
    transport = RecordingTransport(responder)
    return ProjectToolBridge(ToolContext("http://localhost:8769", "demo", "session", "turn"), transport=transport), transport


def test_task_cancellation_checks_current_project_before_mutation():
    bridge, transport = fake_bridge(lambda *_: FakeResponse({"task_id": "task", "project_id": "another-project"}))
    with pytest.raises(ToolError) as failure:
        bridge.call("cancel_task", {"task_id": "task"})
    assert failure.value.code == "task_project_mismatch"
    assert len(transport.calls) == 1
    assert transport.calls[0][0] == "GET"


def test_program_task_uses_fixed_route_with_top_level_cas():
    def respond(method, url, kwargs):
        return FakeResponse({"revision_id": "rev-1"} if method == "GET" else {"task_id": "task", "project_id": "demo"})
    bridge, transport = fake_bridge(respond)
    result = bridge.call("start_program_task", {"kind": "calibration", "expected_revision_id": "rev-1",
                         "options": {"track": "target", "instruction": "Check terminology"}})
    assert result["result"]["task_id"] == "task"
    assert transport.calls[-1][1].endswith("/api/projects/demo/ai-calibrate")
    assert transport.calls[-1][2]["json"] == {"expected_revision_id": "rev-1", "track": "target", "instruction": "Check terminology"}
    count = len(transport.calls)
    with pytest.raises(ToolError):
        bridge.call("start_program_task", {"kind": "calibration", "expected_revision_id": "rev-1",
                     "options": {"project_id": "other", "expected_revision_id": "rev-2"}})
    assert len(transport.calls) == count
    with pytest.raises(ToolError) as stale:
        bridge.call("start_program_task", {"kind": "calibration", "expected_revision_id": "rev-old"})
    assert stale.value.code == "revision_conflict"
    assert transport.calls[-1][0] == "GET"


def test_post_commit_run_warning_does_not_hide_success(project):
    bridge, store, initial, _, transport = project
    original = transport.request

    def request(method, url, **kwargs):
        if method == "PATCH":
            return FakeResponse({"detail": {"code": "run_conflict", "message": "Changed"}}, 409)
        return original(method, url, **kwargs)

    transport.request = request
    result = bridge.call("apply_operations", edit(initial.revision_id))
    assert result["applied"] is True
    assert result["run_status_warning"]["code"] == "run_conflict"
    assert store.load_latest().document.cues[0].source_text == "Hello, world!"


def test_schemas_do_not_expose_callback_credentials_or_unbound_project_parameter():
    definitions = tool_definitions()
    assert len({item["name"] for item in definitions}) == len(definitions)
    for item in definitions:
        properties = item["inputSchema"]["properties"]
        assert "callback_token" not in properties
        assert "project_id" not in properties
        assert item["inputSchema"]["additionalProperties"] is False
