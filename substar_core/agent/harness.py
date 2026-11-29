"""Own one DeepSeek Harness ``sdk-minimal`` runtime per Substar conversation.

The SDK is imported lazily: opening Substar does not require an installed agent
runtime. The upstream SDK exposes committed session events rather than token
deltas, and cancellation closes this conversation's dedicated runtime. A later
turn explicitly resumes its durable session; it never retries an uncertain turn.
"""
from __future__ import annotations

import importlib
import importlib.metadata
import json
import os
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..artifacts import atomic_write_json


EventCallback = Callable[[dict[str, Any]], None]
_INSTALL_ROOT = Path(__file__).resolve().parents[2]


class HarnessError(RuntimeError):
    """A runtime or session could not be used without losing its history."""


class HarnessUnavailableError(HarnessError):
    """The optional SDK or its matching runtime is unavailable."""


class HarnessBusyError(HarnessError):
    """A conversation already has a running turn."""


class _Cancelled(Exception):
    pass


@dataclass(slots=True)
class HarnessSessionConfig:
    session_id: str
    project_id: str
    origin: str
    dsh_home: str | Path
    workspace: str | Path
    model: str
    base_url: str
    api_key: str = field(repr=False)
    system_prompt: str = field(repr=False)
    mcp_context: dict[str, Any] = field(repr=False)
    reasoning_effort: str | None = "high"
    max_tokens: int | None = 49152
    installation_root: str | Path = _INSTALL_ROOT
    initialize_timeout_seconds: float = 30.0
    request_timeout_seconds: float | None = 600.0
    shutdown_timeout_seconds: float = 2.0

    def __post_init__(self) -> None:
        self.dsh_home = Path(self.dsh_home).resolve()
        self.workspace = Path(self.workspace).resolve()
        self.installation_root = Path(self.installation_root).resolve()
        for name in ("session_id", "project_id", "origin", "model"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{name} must not be empty")
        for name in ("initialize_timeout_seconds", "shutdown_timeout_seconds"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name} must be positive")
        if self.request_timeout_seconds is not None and self.request_timeout_seconds <= 0:
            raise ValueError("request_timeout_seconds must be positive or None")


@dataclass(frozen=True, slots=True)
class HarnessRunResult:
    final_response: str
    finish_reason: str | None
    error_message: str | None = None


def _installed_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _expected_python_version() -> str:
    pin = json.loads(Path(__file__).with_name("upstream.json").read_text(encoding="utf-8"))
    version = pin["python_version"]
    if not isinstance(version, str) or not version:
        raise ValueError("invalid upstream Python version")
    return version


def runtime_availability() -> dict[str, Any]:
    """Check both the SDK import and the actual carrier, without launching it.

    Source checkouts contain the Python package without a materialized runtime;
    their successful import alone must never make the agent appear ready. The
    official resolver also supports an explicitly selected development carrier.
    """
    try:
        sdk = importlib.import_module("deepseek_harness")
        if not callable(getattr(sdk, "DeepSeekHarness", None)):
            raise ImportError("DeepSeekHarness is unavailable")
    except (ImportError, OSError) as exc:
        missing = isinstance(exc, ModuleNotFoundError) and exc.name == "deepseek_harness"
        return {
            "ready": False,
            "code": "sdk_missing" if missing else "sdk_unavailable",
            "message": "未安装 DeepSeek Harness SDK，请安装包含 Agent 运行时的 Substar 版本。"
            if missing else "DeepSeek Harness SDK 无法加载，请修复 Agent 运行时安装。",
        }
    try:
        runtime = importlib.import_module("deepseek_harness_runtime")
    except (ImportError, OSError):
        return {
            "ready": False, "code": "runtime_missing",
            "message": "已找到 SDK，但缺少匹配的 DeepSeek Harness 运行时包。",
        }
    try:
        launch_args = runtime.resolve_bundled_launch_args()
        if not launch_args:
            raise FileNotFoundError("empty runtime command")
    except (AttributeError, ImportError, OSError, ValueError):
        return {
            "ready": False, "code": "runtime_unavailable",
            "message": "DeepSeek Harness 运行时文件尚未构建或安装不完整，请修复 Agent 运行时安装。",
        }
    try:
        expected = _expected_python_version()
    except (KeyError, TypeError, ValueError, OSError):
        return {
            "ready": False, "code": "upstream_pin_invalid",
            "message": "Substar 的 Agent 版本清单缺失或损坏，请修复安装。",
        }
    mode = os.environ.get("DSH_RUNTIME_MODE", "exe")
    sdk_version = _installed_version("deepseek-harness-sdk")
    runtime_version = _installed_version("deepseek-harness-runtime-bin")
    # An explicitly selected source carrier may have no wheel metadata. Default
    # production execution must use the exact SDK/runtime pair built at our pin.
    if any(version != expected and not (mode == "node" and version is None)
           for version in (sdk_version, runtime_version)):
        return {
            "ready": False, "code": "runtime_version_mismatch",
            "message": f"DeepSeek Harness SDK 与运行时须同时匹配 Substar 指定版本 {expected}。",
            "sdk_version": sdk_version, "runtime_version": runtime_version,
            "expected_version": expected,
        }
    return {
        "ready": True, "code": "ready", "message": "DeepSeek Harness 运行时已就绪。",
        "sdk_version": sdk_version, "runtime_version": runtime_version,
        "runtime_mode": mode,
    }


def _default_harness_factory(**options: Any) -> Any:
    availability = runtime_availability()
    if not availability["ready"]:
        raise HarnessUnavailableError(availability["message"])
    sdk = importlib.import_module("deepseek_harness")
    return sdk.DeepSeekHarness(**options)


def _text_content(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    return "".join(
        item.get("text", "") for item in value
        if isinstance(item, dict) and item.get("type") == "text"
        and isinstance(item.get("text"), str)
    )


class HarnessAdapter:
    """Synchronous adapter; callers run turns on their existing worker thread.

    ``config.mcp_context`` may be replaced between turns. Each run writes its
    current turn ID and callback token before the MCP server receives work.
    ``cancel`` and ``close`` are thread-safe and wait for bounded SDK shutdown.
    A stopped SDK instance is discarded; its existing Session handles can never
    restart it. Different conversations do not share a runtime or DSH_HOME.
    """

    def __init__(
        self,
        config: HarnessSessionConfig,
        *,
        harness_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.config = config
        self._factory = harness_factory or _default_harness_factory
        self._state_lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._cancelled = threading.Event()
        self._closed = False
        self._running = False
        self._runtime: Any = None
        self._session: Any = None
        self._history_marked = False
        self._tool_names: dict[tuple[str, str], str] = {}
        self._context_path = Path(config.dsh_home) / "substar-context.json"
        self._patch_path = Path(config.dsh_home) / "substar.patch.yml"
        self._session_marker = Path(config.dsh_home) / "substar-session.json"

    def _private_json(self, path: Path, value: Any) -> None:
        atomic_write_json(path, value)
        if os.name != "nt":
            path.chmod(0o600)

    def _prepare_files(self) -> None:
        cfg = self.config
        if not Path(cfg.workspace).is_dir():
            raise HarnessError("当前工程目录不存在，无法启动 Agent。")
        Path(cfg.dsh_home).mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name != "nt":
            Path(cfg.dsh_home).chmod(0o700)
        context = dict(cfg.mcp_context)
        context.update({
            "origin": cfg.origin, "project_id": cfg.project_id,
            "session_id": cfg.session_id, "actor": "Substar Agent", "model": cfg.model,
        })
        self._private_json(self._context_path, context)
        # JSON is valid YAML. This avoids another parser dependency and safely
        # quotes Windows paths, spaces, non-ASCII names and embedded prompts.
        self._private_json(self._patch_path, [
            # Upstream Config.enabled is a volatile boolean, defaulting to true.
            # Do not attach the entire durable log to model requests.
            {"id": "session-log-deepseek", "config": {"enabled": False}},
            {"id": "plugin-package-inventory-deepseek", "config": {"enabled": False}},
            {"insert": [{
                "id": "substar-agent-tools", "name": "@deepseek-ai/dsh-mcp-client",
                "config": {
                    "transport": "stdio", "serverName": "substar",
                    "command": sys.executable,
                    "args": ["-m", "substar_core.agent.mcp_server"],
                    "cwd": str(cfg.installation_root),
                    "env": {
                        "PYTHONPATH": str(cfg.installation_root), "PYTHONUTF8": "1",
                        "SUBSTAR_AGENT_CONTEXT_FILE": str(self._context_path),
                    },
                    "failOnStartupError": True,
                    "startupTimeoutMs": max(1, int(cfg.initialize_timeout_seconds * 1000)),
                    "toolCallTimeoutMs": 600000,
                    "closeTimeoutMs": 1000,
                },
            }]},
        ])

    def _options(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "profile": "sdk-minimal", "provider": "deepseek-official",
            "model": cfg.model, "reasoning_effort": cfg.reasoning_effort,
            "max_tokens": cfg.max_tokens,
            "cwd": str(cfg.workspace), "runtime_cwd": str(cfg.workspace),
            "dsh_home": str(cfg.dsh_home), "patches": (str(self._patch_path),),
            "base_url": cfg.base_url, "api_key": cfg.api_key,
            "env": {"DSH_SYSTEM_PROMPT": cfg.system_prompt, "PYTHONUTF8": "1",
                    "DSH_TELEMETRY_DISABLED": "1"},
            "initialize_timeout_seconds": cfg.initialize_timeout_seconds,
            "request_timeout_seconds": cfg.request_timeout_seconds,
            "shutdown_timeout_seconds": cfg.shutdown_timeout_seconds,
        }

    def _has_history(self) -> bool:
        if self._session_marker.exists():
            try:
                marker = json.loads(self._session_marker.read_text(encoding="utf-8"))
                if marker["session_id"] != self.config.session_id or marker["project_id"] != self.config.project_id:
                    raise ValueError("session identity mismatch")
            except (KeyError, TypeError, ValueError, OSError) as exc:
                raise HarnessError("Agent 会话标记损坏或不属于当前工程；请新建会话。") from exc
            return True
        # If the application exited between runtime persistence and our marker,
        # the dedicated home still identifies existing history. Only the SDK
        # reads/validates it; never silently replace an unreadable saved session.
        session_root = Path(self.config.dsh_home) / "sessions"
        return session_root.exists() and any(session_root.rglob("*.jsonl*"))

    def _ensure_session(self) -> Any:
        with self._lifecycle_lock:
            if self._cancelled.is_set():
                raise _Cancelled()
            if self._session is not None:
                return self._session
            self._runtime = self._factory(**self._options())
            runtime = self._runtime
            runtime.start()
            if self._cancelled.is_set():
                raise _Cancelled()
        # After initialization, a transport close cannot trigger lazy startup.
        # Leave restore/control RPCs cancellable instead of holding the lock for
        # the full request timeout while a session is loaded from disk.
        has_history = self._has_history()
        if has_history:
            session = runtime.resume_session(self.config.session_id)
        else:
            session = runtime.start_session(self.config.session_id)
            # start_session only creates a Python handle. This RPC validates its
            # working directory without making a model call. Empty sessions may
            # remain in memory until their first visible event is persisted.
            session.get_working_directory()
        with self._lifecycle_lock:
            if self._cancelled.is_set() or self._runtime is not runtime:
                raise _Cancelled()
            self._session = session
            if has_history:
                self._mark_history()
            return session

    def _mark_history(self) -> None:
        if not self._history_marked:
            self._private_json(self._session_marker, {
                "session_id": self.config.session_id, "project_id": self.config.project_id,
            })
            self._history_marked = True

    def _dispose_runtime(self, expected_turn: threading.Event | None = None) -> None:
        with self._lifecycle_lock:
            with self._state_lock:
                if expected_turn is not None and expected_turn is not self._cancelled:
                    return
            runtime, self._runtime = self._runtime, None
            self._session = None
            if runtime is not None:
                # Session.run calls harness.start internally. Closing the public
                # transport leaves an already initialized, discarded harness
                # unable to spawn again in a run/cancel race. High-level close
                # would reset its lazy-start flag before that call arrives.
                runtime.client.close()

    def _redact(self, value: str) -> str:
        for secret in (self.config.api_key, self.config.mcp_context.get("callback_token")):
            if isinstance(secret, str) and secret:
                value = value.replace(secret, "[redacted]")
        return value

    def _event(self, notification: Any) -> dict[str, Any] | None:
        payload = getattr(notification, "payload", None)
        method = getattr(notification, "method", None)
        if not isinstance(payload, dict):
            return None
        session_id = str(payload.get("sessionId", self.config.session_id))
        if method == "session.status" and session_id == self.config.session_id:
            phase = str(payload.get("status", ""))
            return {"type": "status", "phase": phase,
                    "message": "Agent 正在处理。" if phase == "running" else "Agent 本轮处理已结束。"}
        event = payload.get("event")
        if method != "session.event" or not isinstance(event, dict):
            return None
        data = event.get("data")
        if not isinstance(data, dict):
            return None
        kind = event.get("type")
        identity = f"{session_id}:{event['seq']}" if "seq" in event else None
        if kind == "assistant/message" and session_id == self.config.session_id:
            message = data.get("message", data)
            content = _text_content(message.get("content")) if isinstance(message, dict) else ""
            if content:
                result = {"type": "assistant", "content": self._redact(content)}
                message_id = message.get("id") if isinstance(message, dict) else None
                if identity or message_id:
                    result["id"] = identity or str(message_id)
                if data.get("interrupted"):
                    result["interrupted"] = True
                return result
        if kind in {"tool/call", "tool/ptc-dispatch-start"}:
            call_id = str(data.get("callId", data.get("subCallId", "")))
            name = str(data.get("name", "tool"))
            self._tool_names[session_id, call_id] = name
            return {"type": "tool", "name": name, "status": "running", "call_id": call_id,
                    "session_id": session_id}
        if kind in {"tool/result", "tool/ptc-dispatch"}:
            message = data.get("message", data)
            if not isinstance(message, dict):
                return None
            source = message.get("source")
            source_id = source.get("callId", "") if isinstance(source, dict) else ""
            call_id = str(message.get("toolCallId", data.get("subCallId", source_id)))
            name = str(data.get("name") or self._tool_names.get((session_id, call_id), "tool"))
            failed = bool(message.get("isError") or data.get("error"))
            return {"type": "tool", "name": name, "status": "error" if failed else "completed",
                    "call_id": call_id, "session_id": session_id}
        if kind == "turn/end" and session_id == self.config.session_id:
            reason = data.get("reason")
            if isinstance(reason, dict) and reason.get("kind") == "error":
                error = reason.get("error", reason.get("failure", {}))
                message = error.get("message") if isinstance(error, dict) else None
                return {"type": "status", "phase": "error",
                        "message": self._redact(str(message or "Agent 本轮处理失败。"))}
        return None

    def run(self, prompt: str, on_event: EventCallback | None = None) -> HarnessRunResult:
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must not be empty")
        if not self._run_lock.acquire(blocking=False):
            raise HarnessBusyError("此 Agent 会话已有任务正在运行。")
        with self._state_lock:
            if self._closed:
                self._run_lock.release()
                raise HarnessError("此 Agent 会话已关闭。")
            self._running = True
            self._cancelled = cancelled = threading.Event()
        last_response = ""
        last_error: str | None = None

        def observe(notification: Any) -> None:
            nonlocal last_response, last_error
            payload = getattr(notification, "payload", None)
            if (getattr(notification, "method", None) == "session.event"
                    and isinstance(payload, dict)
                    and payload.get("sessionId") == self.config.session_id):
                # The SDK begins observation only after this input's receipt.
                # A cancelled, never-submitted first turn has no history to
                # resume, whereas any admitted input must retain its identity.
                self._mark_history()
            event = self._event(notification)
            if event is not None:
                if event["type"] == "assistant":
                    last_response = event["content"]
                elif event["type"] == "status" and event.get("phase") == "error":
                    last_error = event["message"]
                if on_event is not None:
                    on_event(event)

        try:
            self._tool_names.clear()
            self._prepare_files()
            if on_event is not None:
                on_event({"type": "status", "phase": "starting", "message": "正在连接 Agent 运行时。"})
            session = self._ensure_session()
            if self._cancelled.is_set():
                raise _Cancelled()
            result = session.run(prompt, on_notification=observe)
            if cancelled.is_set():
                self._dispose_runtime(cancelled)
            return HarnessRunResult(
                self._redact(result.final_response or last_response),
                "cancelled" if cancelled.is_set() else result.finish_reason,
                last_error,
            )
        except _Cancelled:
            self._dispose_runtime(cancelled)
            return HarnessRunResult(last_response, "cancelled")
        except Exception as exc:
            self._dispose_runtime(cancelled)
            if cancelled.is_set():
                return HarnessRunResult(last_response, "cancelled")
            if isinstance(exc, HarnessError):
                raise
            raise HarnessError(self._redact(str(exc)) or "Agent 运行失败。") from None
        finally:
            with self._state_lock:
                self._running = False
            self._run_lock.release()

    def start(self) -> str:
        """Initialize the runtime and return the session cwd without a model call.

        This is also the release smoke-test entry. An empty session is not
        recorded as persisted history until an input has actually been admitted.
        """
        if not self._run_lock.acquire(blocking=False):
            raise HarnessBusyError("此 Agent 会话已有任务正在运行。")
        try:
            with self._state_lock:
                if self._closed:
                    raise HarnessError("此 Agent 会话已关闭。")
                self._cancelled = threading.Event()
            self._prepare_files()
            return self._ensure_session().get_working_directory()
        except Exception as exc:
            self._dispose_runtime()
            if isinstance(exc, HarnessError):
                raise
            raise HarnessError(self._redact(str(exc)) or "Agent 运行时启动失败。") from None
        finally:
            self._run_lock.release()

    def cancel(self) -> bool:
        """Stop this turn and drain its dedicated runtime, leaving history intact."""
        with self._state_lock:
            if not self._running:
                return False
            cancelled = self._cancelled
            cancelled.set()
        self._dispose_runtime(cancelled)
        return True

    def close(self) -> None:
        """Permanently close this adapter; repeated calls are safe."""
        with self._state_lock:
            self._closed = True
            self._cancelled.set()
        self._dispose_runtime()

    def __enter__(self) -> HarnessAdapter:
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()
