from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from substar_core.agent import harness as harness_module
from substar_core.agent.harness import (
    HarnessAdapter,
    HarnessBusyError,
    HarnessError,
    HarnessSessionConfig,
    runtime_availability,
)


class FakeRuntime:
    def __init__(self, **options):
        self.options = options
        self.client = SimpleNamespace(close=self.close_transport)
        self.closed = threading.Event()
        self.query_started = threading.Event()
        self.before_run = None
        self.run_release = None
        self.resume_error = None
        self.start_count = 0
        self.close_count = 0
        self.fresh_sessions = []
        self.resumed_sessions = []
        self.prompts = []
        self.initialized = False

    def start(self):
        if not self.initialized:
            self.start_count += 1
            self.initialized = True

    def start_session(self, session_id):
        self.start()
        self.fresh_sessions.append(session_id)
        return FakeSession(self, session_id)

    def resume_session(self, session_id):
        self.start()
        self.resumed_sessions.append(session_id)
        if self.resume_error:
            raise RuntimeError(self.resume_error)
        return FakeSession(self, session_id)

    def close_transport(self):
        self.close_count += 1
        self.closed.set()

    def close(self):
        raise AssertionError("High-level close can restart a racing Session.run")


class FakeSession:
    def __init__(self, runtime, session_id):
        self.runtime = runtime
        self.id = session_id

    def get_working_directory(self):
        return self.runtime.options["cwd"]

    def run(self, prompt, *, on_notification):
        runtime = self.runtime
        if runtime.before_run:
            runtime.before_run.set()
            if not runtime.run_release.wait(5):
                raise TimeoutError("test did not release session entry")
        # Match the real SDK's lazy start at the beginning of Session.run.
        runtime.start()
        if runtime.closed.is_set():
            raise RuntimeError("transport closed")
        history = Path(runtime.options["dsh_home"]) / "sessions" / self.id / "v1.jsonl"
        history.parent.mkdir(parents=True, exist_ok=True)
        history.write_text("{}\n", encoding="utf-8")
        runtime.prompts.append(prompt)
        on_notification(SimpleNamespace(method="session.event", payload={
            "sessionId": self.id,
            "event": {"type": "agent/inbox/spliced", "data": {"inserted": [{"id": "input-1"}]}},
        }))
        runtime.query_started.set()
        if prompt == "hold":
            if not runtime.closed.wait(5):
                raise TimeoutError("test did not cancel the turn")
            raise RuntimeError("transport closed")

        def event(kind, data, seq):
            on_notification(SimpleNamespace(method="session.event", payload={
                "sessionId": self.id, "event": {"type": kind, "data": data, "seq": seq},
            }))

        event("tool/call", {"callId": "call-1", "name": "substar.get_document", "arguments": "{}"}, 1)
        event("tool/result", {"message": {"toolCallId": "call-1", "role": "tool", "content": [], "isError": False}}, 2)
        event("assistant/message", {"message": {"id": "reply-1", "content": [
            {"type": "reasoning", "text": "internal reasoning"},
            {"type": "text", "text": "审阅完成"},
        ]}}, 3)
        return SimpleNamespace(final_response="审阅完成", finish_reason="completed")


class HarnessAdapterTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.workspace = self.root / "字幕工程 有空格"
        self.workspace.mkdir()
        self.config = HarnessSessionConfig(
            session_id="session-one", project_id="project-one", origin="http://127.0.0.1:8769",
            dsh_home=self.root / "runtime", workspace=self.workspace,
            model="deepseek-v4-flash", base_url="https://api.deepseek.com",
            api_key="test-key-not-a-credential", system_prompt="Substar 内置 Agent。",
            mcp_context={"turn_id": "turn-one", "callback_token": "callback-one"},
            installation_root=self.root / "软件 目录",
        )
        self.instances = []

    def factory(self, **options):
        instance = FakeRuntime(**options)
        self.instances.append(instance)
        return instance

    def adapter(self, **kwargs):
        adapter = HarnessAdapter(self.config, harness_factory=kwargs.get("factory", self.factory))
        self.addCleanup(adapter.close)
        return adapter

    def test_profile_full_access_context_rotation_and_committed_events(self):
        adapter = self.adapter()
        events = []
        result = adapter.run(prompt="检查字幕", on_event=events.append)
        self.assertEqual((result.final_response, result.finish_reason), ("审阅完成", "completed"))
        options = self.instances[0].options
        self.assertEqual(options["profile"], "sdk-minimal")
        self.assertNotIn("approval_requests", options)
        # Windows temporary roots may use an 8.3 alias (for example RUNNER~1).
        # The configuration deliberately passes the resolved absolute path.
        self.assertEqual(options["cwd"], str(self.workspace.resolve()))
        self.assertEqual(options["runtime_cwd"], str(self.workspace.resolve()))
        self.assertEqual(options["env"]["DSH_SYSTEM_PROMPT"], "Substar 内置 Agent。")
        patch_path = Path(options["patches"][0])
        patch_data = json.loads(patch_path.read_text(encoding="utf-8"))
        self.assertEqual(options["base_url"], "https://api.deepseek.com/anthropic")
        self.assertEqual(patch_data[0], {"id": "plugin-package-inventory-deepseek", "config": {"enabled": False}})
        mcp = patch_data[1]["insert"][0]["config"]
        self.assertEqual(mcp["args"], ["-m", "substar_core.agent.mcp_server"])
        self.assertEqual(mcp["command"], sys.executable)
        self.assertTrue(mcp["failOnStartupError"])
        self.assertEqual(mcp["cwd"], str(self.config.installation_root))
        context_file = Path(mcp["env"]["SUBSTAR_AGENT_CONTEXT_FILE"])
        context = json.loads(context_file.read_text(encoding="utf-8"))
        self.assertEqual(context["actor"], "Substar Agent")
        self.assertEqual(context["turn_id"], "turn-one")
        self.assertNotIn(self.config.api_key, patch_path.read_text(encoding="utf-8"))
        self.assertNotIn(self.config.api_key, context_file.read_text(encoding="utf-8"))
        self.assertNotIn(self.config.api_key, repr(self.config))
        if os.name != "nt":
            self.assertEqual(context_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual([event["status"] for event in events if event["type"] == "tool"], ["running", "completed"])
        self.assertEqual([event["name"] for event in events if event["type"] == "tool"], ["substar.get_document"] * 2)
        self.assertEqual([event for event in events if event["type"] == "assistant"], [
            {"type": "assistant", "content": "审阅完成", "id": "session-one:3"},
        ])
        self.config.mcp_context = {"turn_id": "turn-two", "callback_token": "callback-two"}
        adapter.run("再检查一次")
        self.assertEqual(json.loads(context_file.read_text(encoding="utf-8"))["turn_id"], "turn-two")
        self.assertEqual(len(self.instances), 1)
        self.assertEqual(self.instances[0].fresh_sessions, ["session-one"])
        self.assertFalse(adapter.cancel())

    def test_cancel_reaps_own_runtime_and_next_turn_resumes(self):
        adapter = self.adapter()
        with ThreadPoolExecutor() as pool:
            future = pool.submit(adapter.run, "hold")
            self.assertTrue(self._wait_for_instance().query_started.wait(3))
            with self.assertRaises(HarnessBusyError):
                adapter.run("overlap")
            self.assertTrue(adapter.cancel())
            self.assertEqual(future.result(timeout=3).finish_reason, "cancelled")
        self.assertEqual(self.instances[0].close_count, 1)
        self.assertEqual(adapter.run("continue").finish_reason, "completed")
        self.assertEqual(self.instances[1].resumed_sessions, ["session-one"])
        self.assertEqual(self.instances[1].fresh_sessions, [])
        adapter.close()
        adapter.close()
        self.assertEqual(self.instances[1].close_count, 1)
        with self.assertRaisesRegex(HarnessError, "已关闭"):
            adapter.run("after close")

    def _wait_for_instance(self):
        # A factory notification avoids timing assumptions while a worker is
        # creating its first runtime.
        for _ in range(300):
            if self.instances:
                return self.instances[0]
            threading.Event().wait(0.01)
        self.fail("adapter did not initialize a runtime")

    def test_cancel_between_session_selection_and_run_never_restarts(self):
        entered, release = threading.Event(), threading.Event()

        def factory(**options):
            instance = self.factory(**options)
            instance.before_run, instance.run_release = entered, release
            return instance

        adapter = self.adapter(factory=factory)
        with ThreadPoolExecutor() as pool:
            future = pool.submit(adapter.run, "race")
            self.assertTrue(entered.wait(3))
            self.assertTrue(adapter.cancel())
            release.set()
            self.assertEqual(future.result(timeout=3).finish_reason, "cancelled")
        self.assertEqual(self.instances[0].start_count, 1)
        self.assertEqual(self.instances[0].close_count, 1)
        self.assertEqual(self.instances[0].prompts, [])
        self.assertFalse((Path(self.config.dsh_home) / "substar-session.json").exists())
        adapter.run("first accepted input")
        self.assertEqual(self.instances[1].fresh_sessions, ["session-one"])
        self.assertEqual(self.instances[1].resumed_sessions, [])

    def test_corrupt_resume_is_reported_without_fresh_fallback(self):
        adapter = self.adapter()
        adapter.run("first")
        adapter.close()

        def factory(**options):
            instance = self.factory(**options)
            instance.resume_error = "history is corrupted"
            return instance

        resumed = self.adapter(factory=factory)
        with self.assertRaisesRegex(HarnessError, "history is corrupted"):
            resumed.run("second")
        self.assertEqual(self.instances[1].resumed_sessions, ["session-one"])
        self.assertEqual(self.instances[1].fresh_sessions, [])
        self.assertEqual(self.instances[1].prompts, [])
        self.assertEqual(self.instances[1].close_count, 1)

    def test_saved_history_is_detected_after_marker_write_interruption(self):
        history = Path(self.config.dsh_home) / "sessions" / "project" / "session-one" / "v1.jsonl"
        history.parent.mkdir(parents=True)
        history.write_text("{}\n", encoding="utf-8")
        self.adapter().run("resume")
        self.assertEqual(self.instances[0].resumed_sessions, ["session-one"])

    def test_observer_failure_stops_runtime_and_does_not_repeat_input(self):
        def observer(event):
            if event["type"] == "assistant":
                raise ValueError("observer failed " + self.config.api_key)

        with self.assertRaisesRegex(HarnessError, "observer failed \\[redacted\\]"):
            self.adapter().run("only once", observer)
        self.assertEqual(self.instances[0].prompts, ["only once"])
        self.assertEqual(self.instances[0].close_count, 1)

    def test_source_sdk_without_materialized_carrier_is_not_ready(self):
        sdk = SimpleNamespace(DeepSeekHarness=lambda **_kwargs: None)

        def missing_runtime():
            raise FileNotFoundError("runtime executable missing")

        modules = {"deepseek_harness": sdk,
                   "deepseek_harness_runtime": SimpleNamespace(resolve_bundled_launch_args=missing_runtime)}
        with patch("substar_core.agent.harness.importlib.import_module", side_effect=modules.__getitem__):
            result = runtime_availability()
        self.assertFalse(result["ready"])
        self.assertEqual(result["code"], "runtime_unavailable")

    def test_missing_sdk_and_missing_runtime_have_distinct_diagnostics(self):
        def sdk_missing(name):
            raise ModuleNotFoundError("missing", name=name)

        with patch("substar_core.agent.harness.importlib.import_module", side_effect=sdk_missing):
            self.assertEqual(runtime_availability()["code"], "sdk_missing")

        def runtime_missing(name):
            if name == "deepseek_harness":
                return SimpleNamespace(DeepSeekHarness=lambda **_kwargs: None)
            raise ModuleNotFoundError("missing", name=name)

        with patch("substar_core.agent.harness.importlib.import_module", side_effect=runtime_missing):
            self.assertEqual(runtime_availability()["code"], "runtime_missing")

    def test_production_versions_must_match_pin_and_source_carrier_is_explicit(self):
        modules = {
            "deepseek_harness": SimpleNamespace(DeepSeekHarness=lambda **_kwargs: None),
            "deepseek_harness_runtime": SimpleNamespace(resolve_bundled_launch_args=lambda: ("/runtime",)),
        }
        with patch("substar_core.agent.harness.importlib.import_module", side_effect=modules.__getitem__), \
                patch.object(harness_module, "_expected_python_version", return_value="0.2.3a3"), \
                patch.object(harness_module, "_installed_version", return_value=None), \
                patch.dict(os.environ, {"DSH_RUNTIME_MODE": "exe"}):
            self.assertEqual(runtime_availability()["code"], "runtime_version_mismatch")
            with patch.dict(os.environ, {"DSH_RUNTIME_MODE": "node"}):
                self.assertTrue(runtime_availability()["ready"])
            with patch.object(harness_module, "_installed_version", side_effect=["0.2.3a3", "0.2.2rc5"]):
                self.assertEqual(runtime_availability()["code"], "runtime_version_mismatch")
            with patch.object(harness_module, "_installed_version", return_value="0.2.3a3"):
                self.assertTrue(runtime_availability()["ready"])

    def test_keyless_start_does_not_create_a_false_resume_marker(self):
        adapter = self.adapter()
        self.assertEqual(adapter.start(), str(self.workspace.resolve()))
        self.assertFalse((Path(self.config.dsh_home) / "substar-session.json").exists())
        self.assertEqual(self.instances[0].prompts, [])
        adapter.run("first prompt")
        self.assertEqual(len(self.instances), 1)

    def test_runtime_turn_failure_reports_its_diagnostic_with_secrets_redacted(self):
        adapter = self.adapter()
        event = adapter._event(SimpleNamespace(method="session.event", payload={
            "sessionId": "session-one", "event": {"type": "turn/end", "data": {
                "reason": {"kind": "error", "error": {"message": "Provider failed " + self.config.api_key}},
            }},
        }))
        self.assertEqual(event, {"type": "status", "phase": "error", "message": "Provider failed [redacted]"})


_WIRE_PEER = r'''import json
import os
import sys

def send(frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)

def event(session, kind, data, seq):
    send({"method": "session.event", "params": {"sessionId": session,
        "event": {"type": kind, "data": data, "seq": seq}}})

with open(os.environ["SUBSTAR_TEST_ARGS"], "w", encoding="utf-8") as output:
    json.dump(sys.argv[1:], output)
for line in sys.stdin:
    request = json.loads(line)
    with open(os.environ["SUBSTAR_TEST_WIRE"], "a", encoding="utf-8") as output:
        output.write(line)
    method = request["method"]
    params = request.get("params") or {}
    if method == "initialize":
        send({"id": request["id"], "result": {"serverInfo": {"name": "substar-keyless-peer"}}})
    elif method == "session/working-directory/get":
        send({"id": request["id"], "result": {"cwd": os.getcwd()}})
    elif method == "session/resume":
        send({"id": request["id"], "result": {}})
    elif method == "session/query":
        session = params["sessionId"]
        send({"id": request["id"], "result": {"kind": "prompt", "messageId": "input-one"}})
        event(session, "agent/inbox/spliced", {"inserted": [{"id": "input-one"}]}, 1)
        send({"method": "session.status", "params": {"sessionId": session, "status": "running"}})
        if params["contentBlocks"][0]["text"] == "hold":
            continue
        event(session, "tool/call", {"callId": "tool-one", "name": "substar.get_document", "arguments": "{}"}, 2)
        event(session, "tool/result", {"message": {"role": "tool", "toolCallId": "tool-one", "content": [], "isError": False}}, 3)
        event(session, "assistant/message", {"message": {"content": [{"type": "text", "text": "无密钥契约验证完成"}]}}, 4)
        event(session, "turn/end", {"reason": {"kind": "completed"}}, 5)
        send({"method": "session.status", "params": {"sessionId": session, "status": "idle"}})
    elif method == "shutdown":
        send({"id": request["id"], "result": {}})
        break
    else:
        send({"id": request["id"], "error": {"code": -32601, "message": method}})
'''


class HarnessSdkWireTest(unittest.TestCase):
    """Run the real optional SDK against a local stdio peer; no API call/key.

    In source development, add the pinned upstream python/sdk/src to PYTHONPATH.
    Release environments run this test against their installed SDK instead.
    This verifies the Python SDK contract, not the native runtime composition.
    """

    def test_real_sdk_initialization_notifications_cancel_and_resume(self):
        try:
            sdk = importlib.import_module("deepseek_harness")
        except ImportError:
            self.skipTest("optional DeepSeek Harness SDK is not installed")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace = root / "工程 空格"
            workspace.mkdir()
            peer = root / "local-peer"
            peer.write_text(f"#!{sys.executable}\n" + _WIRE_PEER, encoding="utf-8")
            peer.chmod(0o755)
            wire, args_path = root / "wire.jsonl", root / "argv.json"
            runtimes = []

            def factory(**options):
                options["env"].update({"SUBSTAR_TEST_WIRE": str(wire), "SUBSTAR_TEST_ARGS": str(args_path)})
                if os.name == "nt":
                    options["_launch_args"] = (sys.executable, str(peer))
                else:
                    options["dsh_bin"] = str(peer)
                runtime = sdk.DeepSeekHarness(**options)
                runtimes.append(runtime)
                return runtime

            config = HarnessSessionConfig(
                session_id="wire-session", project_id="wire-project", origin="http://127.0.0.1:1",
                dsh_home=root / "home", workspace=workspace, model="deepseek-v4-flash",
                base_url="http://127.0.0.1:1", api_key="", system_prompt="keyless test",
                mcp_context={"turn_id": "wire-turn", "callback_token": "test-token"},
                request_timeout_seconds=3, shutdown_timeout_seconds=0.5,
            )
            with HarnessAdapter(config, harness_factory=factory) as adapter:
                events = []
                result = adapter.run("inspect", events.append)
                self.assertEqual(result.final_response, "无密钥契约验证完成")
                self.assertEqual(result.finish_reason, "completed")
                self.assertEqual([e["status"] for e in events if e["type"] == "tool"], ["running", "completed"])
                started = threading.Event()
                with ThreadPoolExecutor() as pool:
                    future = pool.submit(adapter.run, "hold", lambda event: started.set() if event.get("phase") == "running" else None)
                    self.assertTrue(started.wait(3))
                    self.assertTrue(adapter.cancel())
                    self.assertEqual(future.result(timeout=3).finish_reason, "cancelled")
                self.assertIsNone(runtimes[0].client._proc)
                history = config.dsh_home / "sessions" / config.session_id / "v1.jsonl"
                history.parent.mkdir(parents=True)
                history.write_text("{}\n", encoding="utf-8")
                adapter.run("resume")
            records = [json.loads(line) for line in wire.read_text(encoding="utf-8").splitlines()]
            initialize = next(item["params"] for item in records if item["method"] == "initialize")
            self.assertEqual(initialize["cwd"], str(workspace.resolve()))
            self.assertEqual(initialize["maxTokens"], 49152)
            self.assertEqual(initialize["reasoningEffort"], "high")
            self.assertNotIn("approvalRequests", initialize)
            self.assertEqual(sum(item["method"] == "session/resume" for item in records), 1)
            self.assertEqual(sum(item["method"] == "initialize" for item in records), 2)
            self.assertTrue(all(runtime.client._proc is None for runtime in runtimes))
            if os.name != "nt":
                args = json.loads(args_path.read_text(encoding="utf-8"))
                self.assertEqual(args[:2], ["--profile", "sdk-minimal"])
                self.assertEqual(args[2], "--patch")


if __name__ == "__main__":
    unittest.main()
