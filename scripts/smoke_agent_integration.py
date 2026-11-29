"""Run the real sdk-minimal loop/MCP/project API with a local deterministic model.

Default: use the installed pinned SDK and its public executable carrier.
--harness-source: use the pinned checkout's Python SDK and official source dsh
entry (Node --import tsx/esm), through the SDK's test-only launch injection.
No real API key, external model endpoint, or existing project is used.
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

INSTALL_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = INSTALL_ROOT / "tests" / "fixtures" / "agent_runtime_smoke"
sys.path.insert(0, str(INSTALL_ROOT))

from substar_core.agent.harness import HarnessAdapter, HarnessSessionConfig, runtime_availability
from substar_core.agent.tools import tool_definitions


def _source_sdk(source: Path, pin: dict[str, Any]) -> None:
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    if actual != pin["commit"]:
        raise RuntimeError("Harness source HEAD does not match substar_core/agent/upstream.json")
    if not (source / "apps/cli/src/bin.ts").is_file():
        raise RuntimeError("The official Harness source CLI is missing")
    for relative in ("python/sdk-runtime/src", "python/sdk/src"):
        sys.path.insert(0, str(source / relative))


def _read_ready(process: subprocess.Popen, timeout: float) -> dict[str, Any]:
    result: queue.Queue[str] = queue.Queue()
    threading.Thread(target=lambda: result.put(process.stdout.readline()), daemon=True).start()
    try:
        line = result.get(timeout=timeout)
    except queue.Empty:
        raise RuntimeError("Local project fixture did not start within the timeout") from None
    if not line:
        raise RuntimeError("Local project fixture exited before startup")
    return json.loads(line)


def run_smoke(source: Path | None, timeout: float) -> dict[str, Any]:
    pin = json.loads((INSTALL_ROOT / "substar_core/agent/upstream.json").read_text(encoding="utf-8"))
    if source is not None:
        _source_sdk(source, pin)
    else:
        status = runtime_availability()
        if not status["ready"]:
            raise RuntimeError(status["message"])
    sdk = importlib.import_module("deepseek_harness")
    import requests

    http = requests.Session()
    http.trust_env = False
    with tempfile.TemporaryDirectory(prefix="substar-integration-smoke-") as temporary:
        root = Path(temporary)
        with (root / "fixture.log").open("w", encoding="utf-8") as fixture_log:
            process = subprocess.Popen(
                [sys.executable, str(FIXTURES / "http_fixture.py"), "--directory", str(root / "fixture")],
                cwd=INSTALL_ROOT, stdout=subprocess.PIPE, stderr=fixture_log,
                text=True, encoding="utf-8",
                env={**os.environ, "PYTHONPATH": str(INSTALL_ROOT), "PYTHONUTF8": "1",
                     "SUBSTAR_DATA_ROOT": str(root / "substar-data")},
            )
            ready: dict[str, Any] = {}
            try:
                ready = _read_ready(process, timeout)
                context = json.loads(Path(ready["context_file"]).read_text(encoding="utf-8"))
                workspace = root / "工程 空格"
                workspace.mkdir()
                extra_patch = root / "mock.patch.yml"
                extra_patch.write_text(json.dumps([
                    {"id": "llm-deepseek", "disabled": True},
                    {"insert": [{"id": "substar-smoke-model", "name": str(FIXTURES / "mock_provider.mjs")}]},
                ]), encoding="utf-8")
                schema_log = root / "model-tools.jsonl"
                runtimes = []

                def factory(**options):
                    options["provider"] = "substar-smoke"
                    options["patches"] = (*options["patches"], str(extra_patch))
                    options["env"]["SUBSTAR_SMOKE_SCHEMA_LOG"] = str(schema_log)
                    if source is not None:
                        node = shutil.which("node")
                        if node is None:
                            raise RuntimeError("The source smoke requires Node on PATH")
                        options["runtime_cwd"] = str(source)
                        options["env"]["DSH_HOME"] = options["dsh_home"]
                        options["env"]["SUBSTAR_SMOKE_LLM_MODULE"] = (source / "packages/llm/llm/src/index.ts").as_uri()
                        # Deliberately test-only, as in the upstream SDK's own
                        # source tests. The normal installed path never sets it.
                        options["_launch_args"] = (
                            node, "--import", "tsx/esm", str(source / "apps/cli/src/bin.ts"),
                            "--profile", options["profile"],
                            *(argument for patch in options["patches"] for argument in ("--patch", patch)),
                        )
                    runtime = sdk.DeepSeekHarness(**options)
                    runtimes.append(runtime)
                    return runtime

                config = HarnessSessionConfig(
                    session_id=context["session_id"], project_id=context["project_id"], origin=context["origin"],
                    dsh_home=root / "harness-home", workspace=workspace, model="substar-smoke",
                    base_url="http://127.0.0.1:1", api_key="", system_prompt="Deterministic keyless integration test.",
                    mcp_context=context, initialize_timeout_seconds=timeout, request_timeout_seconds=timeout,
                )
                events = []
                with HarnessAdapter(config, harness_factory=factory) as adapter:
                    first = adapter.run("review", events.append)
                    if first.finish_reason != "completed":
                        raise RuntimeError(first.error_message or "The initial model/tool turn did not complete")
                with HarnessAdapter(config, harness_factory=factory) as adapter:
                    resumed = adapter.run("resume and read project", events.append)
                    if resumed.finish_reason != "completed":
                        raise RuntimeError(resumed.error_message or "The resumed model/tool turn did not complete")
                response = http.get(context["origin"] + "/__fixture__/state", timeout=timeout)
                response.raise_for_status()
                cards = response.json()["session"]["cards"]
                if len(cards) != 1 or cards[0]["rows"][0]["cue_id"] != "smoke-cue":
                    raise RuntimeError("The real project manager did not persist the expected review card")
                row = cards[0]["rows"][0]
                if (row["display_number"], row["source"], row["start"], row["end"]) != (1, "Hello world.", 0, 2):
                    raise RuntimeError("The review card lost the project's actual cue identity or content")
                if "tools=2;" not in first.final_response or "tools=3;" not in resumed.final_response:
                    raise RuntimeError("The resumed runtime did not retain the first turn's model/tool history")
                names = sorted({name for line in schema_log.read_text().splitlines() for name in json.loads(line)["tools"]})
                expected = {"mcp__substar__" + tool["name"] for tool in tool_definitions()}
                if not expected.issubset(names) or ("pwsh" if os.name == "nt" else "bash") not in names:
                    raise RuntimeError("The model did not receive Substar tools and the native full-access shell")
                history_count = len(list((Path(config.dsh_home) / "sessions").rglob("*.jsonl")))
                if not history_count:
                    raise RuntimeError("The runtime produced no durable session log")
                return {
                    "ok": True, "mode": "source" if source else "installed",
                    "upstream_commit": pin["commit"], "profile": "sdk-minimal", "external_model_calls": 0,
                    "first_response": first.final_response, "resumed_response": resumed.final_response,
                    "mcp_tool_count": len(expected), "model_tools": names,
                    "completed_tools": [event["name"] for event in events if event["type"] == "tool" and event["status"] == "completed"],
                    "card": cards[0], "persisted_session_logs": history_count,
                    "all_runtime_processes_reaped": all(runtime.client._proc is None for runtime in runtimes),
                }
            finally:
                if process.poll() is None:
                    try:
                        if ready.get("origin"):
                            http.post(ready["origin"] + "/__fixture__/shutdown", timeout=3)
                        process.wait(timeout=5)
                    except (requests.RequestException, subprocess.TimeoutExpired):
                        process.terminate()
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=3)
                http.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness-source", type=Path, help="Pinned upstream checkout with dependencies/native host addon prepared")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--output", type=Path, help="Write a credential-free JSON evidence file")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        result = run_smoke(args.harness_source.resolve() if args.harness_source else None, args.timeout)
    except Exception as exc:
        result = {"ok": False, "message": str(exc), "external_model_calls": 0}
    text = json.dumps(result, ensure_ascii=True, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
