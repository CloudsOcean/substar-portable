"""Project-bound MCP tools using Substar's existing HTTP transaction boundary.

This module deliberately does not open a ProjectStore or the runtime database.
The editor remains the owner of revisions, idempotency receipts and task locks.
The injected transport has the ``requests.Session.request`` interface, which also
makes the bridge usable against an in-process test server without a model key.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import requests
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class ToolError(Exception):
    def __init__(self, code: str, message: str, *, status: int | None = None,
                 details: Any = None, retryable: bool = False):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
        self.details, self.retryable = details, retryable

    def to_dict(self) -> dict[str, Any]:
        result = {"code": self.code, "message": self.message, "retryable": self.retryable}
        if self.status is not None:
            result["status"] = self.status
        if self.details is not None:
            result["details"] = self.details
        return {"error": result}


def _segment(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", value) or value in {".", ".."}:
        raise ToolError("invalid_identifier", "Invalid project, session or task identifier.")
    return quote(value, safe="")


@dataclass(frozen=True)
class ToolContext:
    origin: str
    project_id: str
    session_id: str
    turn_id: str
    actor: str = "Substar Agent"
    model: str = ""
    callback_token: str = field(default="", repr=False)

    def __post_init__(self):
        parsed = urlsplit(self.origin)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}):
            raise ToolError("invalid_context", "Agent origin must be an HTTP service origin without credentials or a path.")
        object.__setattr__(self, "origin", self.origin.rstrip("/"))
        for value in (self.project_id, self.session_id, self.turn_id):
            _segment(value)
        if not self.actor or len(self.actor) > 100 or len(self.model) > 160:
            raise ToolError("invalid_context", "Invalid agent actor or model.")

    @classmethod
    def from_environment(cls) -> "ToolContext":
        """Read on every tools/call: a persistent SDK process spans many turns."""
        context_file = os.environ.get("SUBSTAR_AGENT_CONTEXT_FILE")
        if context_file:
            try:
                data = json.loads(Path(context_file).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise ToolError("context_unavailable", "The current agent context is unavailable.") from exc
        else:
            data = {key: os.environ.get("SUBSTAR_AGENT_" + key.upper(), "")
                    for key in ("origin", "project_id", "session_id", "turn_id", "callback_token")}
            data.update(actor=os.environ.get("SUBSTAR_AGENT_ACTOR", "Substar Agent"),
                        model=os.environ.get("SUBSTAR_AGENT_MODEL", ""))
        if not isinstance(data, dict):
            raise ToolError("invalid_context", "Agent context must be an object.")
        fields = ("origin", "project_id", "session_id", "turn_id", "actor", "model", "callback_token")
        try:
            values = {key: data[key] for key in fields if key in data}
            if not all(isinstance(value, str) for value in values.values()):
                raise TypeError("Context fields must be strings")
            return cls(**values)
        except (TypeError, ValueError) as exc:
            raise ToolError("invalid_context", "Agent context is missing required string fields.") from exc


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)


class ReadProject(Arguments):
    scope: Literal["kept", "all"] = "kept"
    revision_id: str | None = Field(default=None, min_length=1, max_length=160)
    cue_id: str | None = Field(default=None, min_length=1, max_length=200)
    cue: int | None = Field(default=None, ge=1)
    before: int = Field(default=5, ge=0, le=50)
    after: int = Field(default=5, ge=0, le=50)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=1000)
    include_tokens: bool = False


class ReadDetails(Arguments):
    section: Literal["head", "document", "task_info", "llm_options", "media_info", "revisions", "review_notes", "ai_task"]


class SearchCues(Arguments):
    query: str = Field(min_length=1, max_length=2000)
    track: Literal["source", "target", "both"] = "both"
    scope: Literal["kept", "all"] = "kept"
    revision_id: str | None = Field(default=None, min_length=1, max_length=160)
    case_sensitive: bool = False
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=500)


class ReadUnits(Arguments):
    cue_ids: list[str] = Field(default_factory=list, max_length=2000)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=200, ge=1, le=2000)


class ReadGlossary(Arguments):
    query: str = Field(default="", max_length=2000)
    glossary_ids: list[str] = Field(default_factory=list, max_length=200)
    enabled_only: bool = False
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=200, ge=1, le=2000)


ProgramKind = Literal["translation", "calibration", "organize", "punctuation", "cut", "review"]


class OperationReference(Arguments):
    operation: str | None = Field(default=None, min_length=1, max_length=80)
    program_task: ProgramKind | None = None


class Operation(Arguments):
    type: str = Field(min_length=1, max_length=80)
    payload: dict[str, Any]


class WriteBase(Arguments):
    request_id: str = Field(min_length=1, max_length=120,
                            description="Unique ID for this write; reuse it only to retry exactly the same write.")
    expected_revision_id: str = Field(min_length=1, max_length=160)
    dry_run: bool = False


class ApplyOperations(WriteBase):
    operations: list[Operation] = Field(min_length=1, max_length=200)
    reason: str = Field(default="", max_length=4000)


class WriteUnits(WriteBase):
    replace_cue_ids: list[str] = Field(min_length=1, max_length=2000)
    units: list[dict[str, Any]] = Field(max_length=2000)
    reason: str = Field(default="", max_length=4000)


class CutAction(Arguments):
    action: Literal["remove", "restore"]
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    reason: str = Field(default="", max_length=4000)


class WriteCut(WriteBase):
    name: str = Field(min_length=1, max_length=200)
    plan_id: str | None = Field(default=None, max_length=160)
    actions: list[CutAction] = Field(max_length=1000)
    summary: str = Field(default="", max_length=4000)


class StartProgramTask(Arguments):
    kind: ProgramKind
    expected_revision_id: str = Field(min_length=1, max_length=160)
    options: dict[str, Any] = Field(default_factory=dict,
        description="Existing route options. Read get_operation_reference(program_task=kind) for the live schema. Do not put revision/project IDs here.")


class ListTasks(Arguments):
    task_type: str | None = Field(default=None, max_length=80)
    states: list[Literal["queued", "running", "succeeded", "succeeded_with_issues", "failed", "cancelling", "cancelled", "interrupted"]] = Field(default_factory=list)
    limit: int = Field(default=50, ge=1, le=500)


class TaskIdentifier(Arguments):
    task_id: str = Field(min_length=1, max_length=200)
    kind: Literal["runtime", "review"] = "runtime"


class Navigate(Arguments):
    cue_id: str = Field(min_length=1, max_length=200)
    expected_revision_id: str | None = Field(default=None, min_length=1, max_length=160)


class ReviewRow(Arguments):
    cue_id: str = Field(min_length=1, max_length=160)
    category: str = Field(default="review", min_length=1, max_length=80)
    severity: Literal["high", "medium", "low", "info"] = "medium"
    issue: str = Field(min_length=1, max_length=4000)
    suggestion: str = Field(default="", max_length=4000)


class ReviewReport(Arguments):
    revision_id: str = Field(min_length=1, max_length=160)
    scope: Literal["kept", "all"] = Field(default="kept", description="Match the scope actually reviewed with read_project. kept excludes removed media ranges.")
    title: str = Field(default="字幕审阅", min_length=1, max_length=200)
    summary: str = Field(default="", max_length=10000)
    rows: list[ReviewRow] = Field(max_length=500)


_PROGRAM_ROUTES = {
    "translation": ("translation", "expected_revision_id", {"regroup", "translation_layout", "glossary_ids", "workers", "source_language", "target_language", "mapping_mode"}),
    "calibration": ("ai-calibrate", "expected_revision_id", {"track", "instruction"}),
    "organize": ("ai-organize", "expected_revision_id", {"optimize_boundaries"}),
    "punctuation": ("ai-punctuation", "expected_revision_id", set()),
    "cut": ("cut-ai", "revision_id", {"goal", "base_plan_id"}),
    "review": ("review-requests", "revision_id", {"material"}),
}


_TOOLS: dict[str, tuple[type[Arguments], str, bool]] = {
    "read_project": (ReadProject, "Read subtitle cues from the current project, defaulting to kept content. Pin revision_id while paging. Enable include_tokens before token edits; all times are original-media seconds.", True),
    "read_project_details": (ReadDetails, "Read current project metadata, full document/timeline, revisions, existing review notes or AI task state. document can be large; use read_project for ordinary subtitle reading.", True),
    "search_cues": (SearchCues, "Search source/target text literally in a consistent current revision; return matching stable cue IDs, current display numbers and timing.", True),
    "read_translation_units": (ReadUnits, "Read independent translation units with IDs, timing and source cue associations. These may span multiple cues; do not assume one-to-one translation.", True),
    "get_glossary": (ReadGlossary, "Read/filter Substar glossary collections and terms for terminology checks.", True),
    "get_operation_reference": (OperationReference, "Read live editing operation examples, or the exact request schema for a configured program AI task. Prefer caller reasoning for editorial work unless choosing to run a program task.", True),
    "apply_operations": (ApplyOperations, "Apply a versioned, idempotent batch through the existing editor API. Read actual cue/token IDs and operation reference first. A 409 conflict requires rereading, not silently rebasing. dry_run previews without changing the document.", False),
    "write_translation_units": (WriteUnits, "Replace translation units for specified cue IDs through the existing revisioned API; preserve all required unit/source bindings. Empty units intentionally clears the selected cues' translation.", False),
    "write_cut_plan": (WriteCut, "Save an incremental cut plan using explicit remove/restore original-media time ranges and existing CAS. actions are changes to the base plan, not a complete replacement.", False),
    "start_program_task": (StartProgramTask, "Invoke the project's existing configured AI: translation/calibration/organize/punctuation, cut proposal, or review. May consume configured model quota. Read its live schema first. cut returns a proposal and does not save it; other background jobs return a task ID for polling.", False),
    "list_tasks": (ListTasks, "List runtime tasks only for the current project, including progress and terminal state.", True),
    "get_task": (TaskIdentifier, "Read a runtime task or temporary configured-model review response. Runtime task ownership is verified against the current project.", True),
    "cancel_task": (TaskIdentifier, "Request cancellation of a current-project runtime task or discard a temporary review request. Cancellation is asynchronous; check its state before reporting completion.", False),
    "navigate_to_cue": (Navigate, "Request the open editor to locate a stable cue ID using its existing navigation channel. This does not change subtitle text.", False),
    "emit_review_report": (ReviewReport, "Publish a structured review card in this chat. Supply stable cue IDs and findings only; the bridge verifies the current revision and fills true display numbers, timing, source and target text. Supports an empty rows list for a clean review. This does not apply suggested changes.", False),
}


def tool_definitions() -> list[dict[str, Any]]:
    return [{"name": name, "description": description, "inputSchema": arguments.model_json_schema(),
             "annotations": {"readOnlyHint": read_only, "openWorldHint": name == "start_program_task"}}
            for name, (arguments, description, read_only) in _TOOLS.items()]


class ProjectToolBridge:
    def __init__(self, context: ToolContext, *, transport: Any = None):
        self.context = context
        self._owns_transport = transport is None
        self.transport = transport or requests.Session()
        if self._owns_transport:
            # A local service call should not be sent through a machine proxy.
            self.transport.trust_env = False
        self.agent_root = "/api/agent/projects/" + _segment(context.project_id)
        self.editor_root = "/api/projects/" + _segment(context.project_id)

    def close(self):
        if self._owns_transport:
            self.transport.close()

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        definition = _TOOLS.get(name)
        if definition is None:
            raise ToolError("unknown_tool", "Unknown Substar tool: " + str(name))
        try:
            parsed = definition[0].model_validate({} if arguments is None else arguments)
        except ValidationError as exc:
            raise ToolError("invalid_arguments", "Tool arguments do not match the declared schema.",
                            details=exc.errors(include_url=False, include_input=False)) from exc
        return getattr(self, "_" + name)(**parsed.model_dump())

    def _request(self, method: str, path: str, *, params: Any = None, body: Any = None,
                 headers: dict[str, str] | None = None, timeout: float = 60) -> Any:
        try:
            response = self.transport.request(method, self.context.origin + path,
                params=params, json=body, headers={"Accept": "application/json", **(headers or {})},
                timeout=timeout, allow_redirects=False)
        except requests.RequestException as exc:
            # A lost response is not proof that a write failed. Its receipt owns retries.
            raise ToolError("service_unavailable", "Substar did not confirm this request. Retry an editor write with the same request_id and identical arguments; inspect task state before restarting a model job.", retryable=True) from exc
        if response.status_code == 204:
            return {}
        try:
            value = response.json()
        except (ValueError, TypeError):
            value = {"message": str(response.text)[:2000]}
        if not 200 <= response.status_code < 300:
            detail = value.get("detail", value) if isinstance(value, dict) else value
            code = detail.get("code", "http_error") if isinstance(detail, dict) else "http_error"
            message = detail.get("message", str(detail)) if isinstance(detail, dict) else str(detail)
            raise ToolError(str(code), message, status=response.status_code, details=detail,
                            retryable=bool(isinstance(detail, dict) and detail.get("retryable")))
        return value

    def _check_revision(self, expected: str | None = None) -> str:
        current = self._request("GET", self.agent_root + "/head")["revision_id"]
        if expected is not None and current != expected:
            raise ToolError("revision_conflict", "The project changed. Read its current revision before continuing.",
                            status=409, details={"expected_revision_id": expected, "revision_id": current})
        return current

    @staticmethod
    def _without_tokens(row):
        return {key: value for key, value in row.items() if key != "tokens"}

    def _read_project(self, **arguments):
        include_tokens = arguments.pop("include_tokens")
        result = self._request("GET", self.agent_root + "/context",
                               params={key: value for key, value in arguments.items() if value is not None})
        if not include_tokens:
            result["rows"] = [self._without_tokens(row) for row in result["rows"]]
        # The API returns all target units on every page. Keep only units bound
        # to this page; read_translation_units provides the complete unit list.
        ids = {row["cue_id"] for row in result["rows"]}
        result["target_units"] = [unit for unit in result.get("target_units", [])
                                  if ids.intersection(unit.get("source_cue_ids", []))]
        return result

    def _read_project_details(self, section):
        paths = {"head": self.agent_root + "/head", "document": self.editor_root,
                 **{name: self.editor_root + "/" + name.replace("_", "-")
                    for name in ("task_info", "llm_options", "media_info", "revisions", "review_notes", "ai_task")}}
        return self._request("GET", paths[section])

    def _rows(self, revision_id: str, scope: str = "all"):
        offset = 0
        while True:
            page = self._request("GET", self.agent_root + "/context",
                params={"revision_id": revision_id, "scope": scope, "offset": offset, "limit": 1000})
            yield from page["rows"]
            following = page.get("next_offset")
            if following is None:
                break
            if not isinstance(following, int) or following <= offset:
                raise ToolError("invalid_response", "Substar returned a non-advancing page cursor.")
            offset = following

    def _search_cues(self, query, track, scope, revision_id, case_sensitive, offset, limit):
        revision_id = self._check_revision(revision_id)
        needle = query if case_sensitive else query.casefold()
        fields = ("source", "target") if track == "both" else (track,)
        matches = []
        total = 0
        for row in self._rows(revision_id, scope):
            if any(needle in (str(row.get(key) or "") if case_sensitive else str(row.get(key) or "").casefold()) for key in fields):
                if offset <= total < offset + limit:
                    matches.append(self._without_tokens(row))
                total += 1
        return {"project_id": self.context.project_id, "revision_id": revision_id, "scope": scope,
                "query": query, "total": total, "offset": offset,
                "next_offset": offset + len(matches) if offset + len(matches) < total else None, "rows": matches}

    def _read_translation_units(self, cue_ids, offset, limit):
        result = self._request("GET", self.agent_root + "/translation-units")
        selected = set(cue_ids)
        units = [unit for unit in result["units"] if not selected or selected.intersection(unit.get("source_cue_ids", []))]
        return {"revision_id": result["revision_id"], "units": units[offset:offset + limit],
                "total": len(units), "offset": offset,
                "next_offset": offset + limit if offset + limit < len(units) else None}

    def _get_glossary(self, query, glossary_ids, enabled_only, offset, limit):
        result = self._request("GET", "/api/glossary")
        selected, needle = set(glossary_ids), query.casefold()
        entries = [entry for entry in result.get("entries", [])
                   if (not selected or entry.get("glossary_id") in selected)
                   and (not enabled_only or entry.get("enabled", True))
                   and (not needle or any(needle in str(entry.get(key) or "").casefold() for key in ("source", "target", "note")))]
        return {"schema_version": result.get("schema_version"),
                "collections": [item for item in result.get("collections", []) if not selected or item.get("id") in selected],
                "entries": entries[offset:offset + limit], "total": len(entries), "offset": offset,
                "next_offset": offset + limit if offset + limit < len(entries) else None}

    def _get_operation_reference(self, operation, program_task):
        if program_task is not None:
            specification = self._request("GET", "/api/agent/openapi.json")
            path = "/api/projects/{project_id}/" + _PROGRAM_ROUTES[program_task][0]
            operation_schema = specification["paths"][path]["post"]
            schemas, pending = {}, [operation_schema.get("requestBody", {})]
            while pending:
                value = pending.pop()
                if isinstance(value, dict):
                    ref = value.get("$ref", "")
                    prefix = "#/components/schemas/"
                    if ref.startswith(prefix) and ref[len(prefix):] not in schemas:
                        name = ref[len(prefix):]
                        schemas[name] = specification.get("components", {}).get("schemas", {}).get(name, {})
                        pending.append(schemas[name])
                    pending.extend(value.values())
                elif isinstance(value, list):
                    pending.extend(value)
            return {"kind": program_task, "method": "POST", "path": path,
                    "requestBody": operation_schema.get("requestBody", {}), "components": {"schemas": schemas},
                    "options_fields": sorted(_PROGRAM_ROUTES[program_task][2])}
        result = self._request("GET", "/api/agent/operations")
        if operation is not None:
            result["operations"] = [item for item in result.get("operations", []) if item.get("type") == operation]
        return result

    def _write(self, suffix, method, arguments):
        arguments = dict(arguments)
        raw_request = arguments["request_id"]
        key = hashlib.sha256((self.context.session_id + "\0" + raw_request).encode()).hexdigest()
        # Namespace receipt IDs by session, while keeping retries stable across
        # turns and process restarts. Never transparently change a CAS revision.
        arguments["request_id"] = "harness:" + key
        run = self._request("POST", self.agent_root + "/runs", body={
            "request_id": "harness-run:" + key, "expected_revision_id": arguments["expected_revision_id"],
            "feature": "review", "instruction": "In-editor agent edit: " + raw_request,
            "actor": self.context.actor, "model": self.context.model,
        })
        arguments["run_id"] = run["run_id"]
        result = self._request(method, self.agent_root + suffix, body=arguments)
        result["agent_run_id"] = run["run_id"]
        if result.get("applied") and run["state"] not in {"succeeded", "failed", "cancelled"}:
            try:
                self._request("PATCH", self.agent_root + "/runs/" + _segment(run["run_id"]), body={
                    "expected_version": run["version"], "state": "succeeded", "progress": 1,
                    "message": "Applied through the in-editor agent.",
                })
            except ToolError as exc:
                # A bookkeeping conflict must not make a committed edit look failed.
                result["run_status_warning"] = exc.to_dict()["error"]
        return result

    def _apply_operations(self, **arguments):
        return self._write("/apply", "POST", arguments)

    def _write_translation_units(self, **arguments):
        return self._write("/translation-units", "PUT", arguments)

    def _write_cut_plan(self, **arguments):
        return self._write("/cut-plan", "PUT", arguments)

    def _start_program_task(self, kind, expected_revision_id, options):
        suffix, revision_field, allowed = _PROGRAM_ROUTES[kind]
        unexpected = sorted(set(options) - allowed)
        if unexpected:
            raise ToolError("invalid_arguments", "Unsupported program task options.", details={"fields": unexpected, "allowed": sorted(allowed)})
        self._check_revision(expected_revision_id)
        result = self._request("POST", self.editor_root + "/" + suffix,
                               body={**options, revision_field: expected_revision_id}, timeout=650 if kind == "cut" else 60)
        return {"kind": kind, "project_id": self.context.project_id, "result": result,
                **({"proposal_only": True} if kind == "cut" else {})}

    def _list_tasks(self, task_type, states, limit):
        params = [("project_id", self.context.project_id), ("limit", limit)]
        if task_type:
            params.append(("task_type", task_type))
        params.extend(("state", state) for state in states)
        return self._request("GET", "/api/tasks", params=params)

    def _runtime_task(self, task_id):
        path = "/api/tasks/" + _segment(task_id)
        task = self._request("GET", path)
        if task.get("project_id") != self.context.project_id:
            raise ToolError("task_project_mismatch", "This task does not belong to the current project.", status=403)
        return path, task

    def _get_task(self, task_id, kind):
        if kind == "review":
            return self._request("GET", self.editor_root + "/review-requests/" + _segment(task_id))
        return self._runtime_task(task_id)[1]

    def _cancel_task(self, task_id, kind):
        if kind == "review":
            return self._request("DELETE", self.editor_root + "/review-requests/" + _segment(task_id))
        path, _ = self._runtime_task(task_id)
        return self._request("POST", path + "/cancel")

    def _navigate_to_cue(self, cue_id, expected_revision_id):
        params = {"cue_id": cue_id}
        if expected_revision_id:
            params["revision_id"] = expected_revision_id
        resolved = self._request("GET", self.agent_root + "/cues/resolve", params=params)
        self._request("GET", self.agent_root + "/navigate", params={"cue_id": cue_id})
        return {"navigation_requested": True, **resolved}

    def _emit_review_report(self, revision_id, scope, title, summary, rows):
        if not self.context.callback_token:
            raise ToolError("callback_unavailable", "This session cannot publish chat cards.")
        self._check_revision(revision_id)
        required = {item["cue_id"] for item in rows}
        found = {}
        if required:
            for row in self._rows(revision_id, scope):
                if row["cue_id"] in required:
                    found[row["cue_id"]] = row
                    if len(found) == len(required):
                        break
        missing = sorted(required - set(found))
        if missing:
            raise ToolError("cue_not_found", "Review rows reference cues outside the requested content scope in this revision.",
                            status=422, details={"cue_ids": missing})
        hydrated = []
        for item in rows:
            cue = found[item["cue_id"]]
            hydrated.append({**item, "display_number": cue["cue"], "start": cue["start"], "end": cue["end"],
                             "source": cue.get("source", ""), "target": cue.get("target", "")})
        self._check_revision(revision_id)
        card = {"type": "review", "schema_version": 1, "title": title, "revision_id": revision_id, "scope": scope,
                "summary": summary, "rows": hydrated}
        response = self._request("POST", self.agent_root + "/harness/sessions/" + _segment(self.context.session_id) + "/events",
            body={"run_id": self.context.turn_id, "event": {"type": "card", "card": card}},
            headers={"X-Substar-Agent-Token": self.context.callback_token})
        # The callback persists the full card for the UI. Returning it again
        # would duplicate hundreds of subtitle rows in the model's context.
        stored = response.get("card", {}) if isinstance(response, dict) else {}
        return {"emitted": True, "revision_id": revision_id, "scope": scope, "row_count": len(hydrated),
                "card_id": stored.get("id")}
