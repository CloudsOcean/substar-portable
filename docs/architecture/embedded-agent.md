# Embedded Substar Agent

Implementation baseline: Substar `7baa11493c8cb46b1cffac4b3e3a4975fd1dab89` (2.4.1) and DeepSeek Harness `841f76d3c51966375ebed9b25512ebce4ac02079` (`sdk-minimal`).

## Affected modules and contracts

- `composition_root`: mount the project-scoped Agent HTTP router and close owned Harness processes on application shutdown; account for running Agent work during updates.
- `editor_ui`: add a non-modal draggable/resizable window, project-bound requests and deterministic review cards; flush editor changes before submission and use stable Cue IDs for navigation.
- New `embedded_agent_service`: durable project conversations, idempotent message submission, one running turn per project, cancellation and recovery after process interruption.
- New `embedded_agent_runtime`: the upstream Python SDK, a standalone full-access `sdk-minimal` process per active conversation, explicit home directory, MCP tool composition and normalized notifications.
- New `embedded_agent_tools`: current-project tool bindings to existing versioned HTTP operations, model tasks and structured report callbacks; no parallel document database writer.
- `packaging` and notices: pinned upstream source/runtime acquisition, packaged module discovery and the upstream MIT notice.
- New HTTP and persistent contract `substar.embedded-agent.v1`: producer is the Agent service; durable artifact is project `agent_chat/state.json`; consumer is the floating editor window. The service validates card identities and persists results before reporting success. Recovery marks abandoned turns interrupted and requires an explicit new message; no automatic retry of uncertain model or tool work.

## Product behavior

The editor's Agent window keeps Substar theme tokens, supports dragging, resizing and minimization, and remains non-modal. Minimizing does not cancel a turn. A conversation keeps its original project when the editor switches projects. Requests and navigation callbacks verify the current project and editor epoch.

The runtime uses full process access, including the native shell. Subtitle changes use existing Substar versioned APIs to retain revision checks and history. The application adds no per-tool approval prompts. Model content and tool text render as text, never executable HTML. Browser requests must originate from the same loopback application and mutations carry a per-process capability token.

Review is a structured workflow: the `review` intent requires a validated review card before the turn can report completion. Cards carry project, inspected revision and stable Cue IDs. Numbering and times are derived from the document, and stale cards remain visibly associated with their original revision.

The SDK's optional DeepSeek session-log upload and plugin-package inventory are disabled; model requests still include the context required for the selected task. Credentials are resolved from Substar's existing DeepSeek provider configuration and never included in browser snapshots or conversation state. SDK events are committed message/tool/status events, not token deltas.

The profile has native Shell/file/network access, plus 15 project tools: project/details/search, translation units/glossary, operation reference, operation/translation/cut writes, existing program AI tasks, task list/status/cancel, Cue navigation and review-report emission. These project tools retain existing CAS/idempotency contracts. Full native access is not a filesystem sandbox; the project binding belongs to the dedicated Substar tools.

Stopping closes the Agent's owned runtime. It does not undo committed edits or automatically cancel independently accepted Substar program AI tasks; those retain their existing task controls. New conversation retains prior records on disk; this first UI exposes the active conversation, without a historical-session picker.

## HTTP interface

- `GET /api/agent/projects/{project_id}/harness`: availability, active session, cards, turn state and browser capability token.
- `POST .../messages`: `message`, `expected_revision_id`, `client_request_id`, `selected_cue_ids`, `intent` (`chat` or `review`). Returns immediately after a durable queued turn is recorded.
- `POST .../cancel`: `run_id`. Cancels the exact owned runtime without starting another turn.
- `POST .../sessions`: `expected_revision_id`, `client_request_id`. Starts a new conversation only while idle; retained conversations remain on disk.
- `POST .../sessions/{session_id}/events`: authenticated runtime callback carrying `run_id` and a typed card event.

Review cards use `type=review`, `schema_version=1`, `scope=kept|all` (default `kept`), `revision_id`, `title`, `summary` and up to 500 rows with `cue_id`, `category`, `severity=high|medium|low|info`, `issue`, `suggestion`. The server fills the current number, original-media time, effective source and target. Unknown/out-of-scope Cue IDs and stale callback revisions fail. Later edits mark previously persisted cards stale while navigation resolves stable Cue IDs against the current editor document.

User messages retain `client_request_id`. The browser retains the complete unacknowledged submission in session storage, without the capability token. After response loss it checks the snapshot for that receipt; an unconfirmed retry keeps the original revision, selection, message and ID. A changed instruction is a separate request.

## Build and run

The single source pin is `substar_core/agent/upstream.json`: official Harness commit `841f76d3c51966375ebed9b25512ebce4ac02079`, upstream `0.2.3-alpha.3`, Python SDK/runtime `0.2.3a3`, Node `24.22.3`, pnpm `11.28.5`, uv `0.11.23`. Production availability requires this exact installed SDK/runtime pair and a materialized native carrier. Installing the Python source package alone does not make the UI ready. No published registry fallback is used.

For the Windows x64 portable build, install Python 3.11, the pinned Node/pnpm/uv tools, Git and the native C++ build tools required by upstream. The Windows build needs symlink support. Then, from the Substar repository root:

```powershell
python -m pip install -r requirements-release.txt
python -m pip install uv==0.11.23
git clone https://github.com/deepseek-ai/deepseek-harness.git build/deepseek-harness
git -C build/deepseek-harness checkout 841f76d3c51966375ebed9b25512ebce4ac02079
python scripts/install_agent_runtime.py --source build/deepseek-harness
python scripts/verify_agent_runtime.py
python app.py
```

The installer checks the source commit/clean tracked inputs and exact build tools, uses upstream `pnpm install --frozen-lockfile` and the supported executable `--build-artifacts` path, builds both release-shaped wheels with upstream's wheel builder, verifies metadata/licenses, installs them into the invoking Python, and runs the keyless smoke. It records wheel hashes and upstream provenance under `build/agent-wheels/`. `--skip-build` explicitly reuses an already-built executable in that checkout; it still rebuilds/verifies the wheels and runs the smoke.

Configure the existing **DeepSeek** provider in Substar settings, including Base URL, model and Bearer key. Open an editable project and select **Agent**. The “审阅字幕” preset sets the required-report intent; ordinary messages also carry a prompt requiring review reports when doing review work. The supported programmatic guarantee applies to explicit `intent=review`; arbitrary chat classification is not a deterministic intent parser.

Both Windows preview and release workflows call `.github/actions/build-agent-runtime` **before** copying embedded Python. Build-only uv remains in a separate environment. The portable build runs the installed-runtime smoke again with the copied Python and refuses to archive a missing or mismatched runtime. No model key is needed for these gates. The normal Substar source application can still launch without Harness installed; its Agent panel reports the missing component.

Linux/macOS developers should follow the pinned upstream `python/development.md` to build the native executable/wheels or the development Node carrier. `DSH_RUNTIME_MODE=node` is an explicit source-development path, requires a built carrier and compatible Node, and is never silently selected in the Windows product. This repository's installer intentionally targets Windows x64 instead of claiming unverified cross-platform release support.

## Verification

Behavior tests cover project/revision binding, idempotency, cancellation, restart recovery, required review cards, safe rendering/navigation, current-project tool calls and SDK lifecycle. Packaging must run a keyless `sdk-minimal` initialization smoke against a real built runtime. Model output quality and billed cloud calls require a separately configured credential; simulated tests do not establish that quality.

```powershell
python -m pytest tests/test_embedded_agent_service.py tests/test_agent_harness.py tests/test_agent_tools.py tests/test_agent_mcp.py tests/test_agent_distribution.py -q
node --test tests/agent_window.test.js
python scripts/system_map.py --check
python scripts/verify_agent_runtime.py
```

The initial source integration check exercises the real pinned Harness, native process setup, the actual MCP bridge and a temporary ProjectStore/AgentManager with a local mock model: read project, emit and persist a review card, close, explicitly resume in a new process, and read again. This is stronger than a fake SDK test but does not establish live cloud model quality or a completed Windows package build.

### Initial validation record (2026-11-28)

- Agent-specific Python suite: 52 passed, with the pinned source SDK available for its real protocol test.
- Complete Node suite: 347 passed.
- Complete Python suite on Linux/Python 3.12: 1,023 passed, 7 skipped; one existing Windows-specific assertion expects `ffmpeg.exe` while this host resolves `ffmpeg` (`tests/test_qwen_cloud_transcription.py`). No product code was changed to suppress that platform mismatch.
- Real pinned source runtime integration: passed; all 15 MCP tools plus native Bash advertised, project read and report callback committed, session resumed in a new process, all owned runtime processes reaped, zero external model calls.
- DOM interaction checks: passed in an isolated JSDOM environment, including project switch, lost response recovery, IME, keyboard geometry, focus preservation and Cue navigation hooks. Chromium rendering and real media playback have not been visually verified in this environment.
- Windows wheel/portable executable builds and live provider quality are not yet validated. The checked-in Windows pipeline enforces the installed-runtime smoke before creating an archive; adding the pipeline does not establish that it has run.

### Push validation record (2026-11-29)

The development files were recovered from retained implementation patches onto the same Substar baseline, then revalidated before pushing. This is a new commit, not a reconstruction of the earlier local Git commit object.

- Agent Python tests: 52 passed; complete Node tests: 347 passed.
- The complete Python run reported 1,023 passed, 6 skipped and two failures while the architecture inventory was still being regenerated. The system-map failure was resolved and its entire test module passed on rerun. The remaining failure is the unchanged Linux/Windows FFmpeg executable-name assertion described above.
- The real pinned source runtime integration passed again with 15 MCP tools, native Bash, persisted structured review delivery, explicit session resume and process cleanup; no external model calls were made.
- Installed Windows runtime and portable archive results must be read from the Windows CI run for the pushed commit. These Linux checks do not establish that the Windows build has passed.
