"""Loopback-only HTTP projection for the editor's embedded full-access Agent."""
from __future__ import annotations

import ipaddress
import secrets
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .service import AgentServiceError, MAX_MESSAGE_LENGTH, manager

router = APIRouter(prefix="/api/agent/projects/{project_id}/harness", tags=["embedded-agent"])


def _local_hostname(hostname: str | None) -> bool:
    if hostname == "localhost":
        return True
    try:
        return bool(hostname and ipaddress.ip_address(hostname).is_loopback)
    except ValueError:
        return False


def require_local_request(request: Request) -> None:
    if not request.client or not _local_hostname(request.client.host):
        raise HTTPException(403, detail={"code": "loopback_required", "message": "Agent 仅允许本机编辑页访问"})
    host = urlsplit(str(request.base_url))
    if not _local_hostname(host.hostname):
        raise HTTPException(403, detail={"code": "loopback_required", "message": "Agent 仅允许本机编辑页访问"})
    if request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, detail={"code": "cross_origin_agent", "message": "Agent 请求来源无效"})
    origin = request.headers.get("origin")
    if origin:
        try:
            source = urlsplit(origin)
            same_origin = (source.scheme, source.hostname, source.port or (443 if source.scheme == "https" else 80)) == (
                host.scheme, host.hostname, host.port or (443 if host.scheme == "https" else 80)
            )
        except ValueError:
            same_origin = False
        if not same_origin:
            raise HTTPException(403, detail={"code": "cross_origin_agent", "message": "Agent 请求必须来自当前编辑页"})


def require_browser_token(request: Request) -> None:
    require_local_request(request)
    supplied = request.headers.get("x-substar-agent-token", "")
    if not secrets.compare_digest(supplied, manager.access_token):
        raise HTTPException(403, detail={"code": "agent_token_invalid", "message": "Agent 连接已变化，请刷新页面"})


class MessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_LENGTH)
    expected_revision_id: str = Field(min_length=1, max_length=160)
    client_request_id: str = Field(min_length=1, max_length=160)
    selected_cue_ids: list[str] = Field(default_factory=list, max_length=2000)
    intent: Literal["chat", "review"] = "chat"

    @field_validator("message")
    @classmethod
    def nonempty(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("请输入 Agent 指令")
        return value.strip()

    @field_validator("selected_cue_ids")
    @classmethod
    def valid_selection(cls, value: list[str]) -> list[str]:
        if any(not item or len(item) > 160 for item in value):
            raise ValueError("字幕标识无效")
        return list(dict.fromkeys(value))


class SessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_id: str = Field(min_length=1, max_length=160)
    client_request_id: str = Field(min_length=1, max_length=160)


class CancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(min_length=1, max_length=160)


class ReviewRow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cue_id: str = Field(min_length=1, max_length=160)
    display_number: int | None = None
    start: float | None = None
    end: float | None = None
    source: str = Field(default="", max_length=24000)
    target: str = Field(default="", max_length=24000)
    category: str = Field(default="review", max_length=120)
    severity: Literal["high", "medium", "low", "info"] = "medium"
    issue: str = Field(min_length=1, max_length=12000)
    suggestion: str = Field(default="", max_length=24000)


class ReviewCard(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["review"]
    schema_version: Literal[1] = 1
    scope: Literal["kept", "all"] = "kept"
    title: str = Field(default="字幕审阅报告", min_length=1, max_length=300)
    revision_id: str = Field(min_length=1, max_length=160)
    summary: str = Field(default="", max_length=24000)
    rows: list[ReviewRow] = Field(default_factory=list, max_length=500)


class CardEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["card"]
    card: ReviewCard


class RuntimeEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(min_length=1, max_length=160)
    event: CardEvent


def call(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except AgentServiceError as exc:
        raise HTTPException(exc.status, detail={"code": exc.code, "message": str(exc)}) from exc


@router.get("", dependencies=[Depends(require_local_request)])
def get_harness(project_id: str):
    return call(manager.snapshot, project_id)


@router.post("/messages", status_code=202, dependencies=[Depends(require_browser_token)])
def send_message(project_id: str, payload: MessageRequest, request: Request):
    return call(manager.start, project_id, payload.model_dump(), origin=str(request.base_url).rstrip("/"))


@router.post("/sessions", dependencies=[Depends(require_browser_token)])
def new_session(project_id: str, payload: SessionRequest):
    return call(manager.new_session, project_id, payload.model_dump())


@router.post("/cancel", dependencies=[Depends(require_browser_token)])
def cancel_run(project_id: str, payload: CancelRequest):
    return call(manager.cancel, project_id, payload.run_id)


@router.post("/sessions/{session_id}/events", dependencies=[Depends(require_local_request)])
def runtime_event(project_id: str, session_id: str, payload: RuntimeEventRequest, request: Request):
    return call(manager.receive_card, project_id, session_id, payload.run_id,
                request.headers.get("x-substar-agent-token", ""), payload.event.card.model_dump())
