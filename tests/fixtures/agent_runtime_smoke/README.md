# Real Harness / Substar integration smoke

`scripts/smoke_agent_integration.py` runs the actual upstream `sdk-minimal`
agent loop with a deterministic local provider. It discovers the application's
MCP tools, reads a real temporary `ProjectStore`, publishes a review card through
the real HTTP callback and `AgentManager`, closes the runtime, explicitly resumes
the same persisted session in a new process, and reads the project again.
The fixture also checks that the model receives the native Bash/PowerShell tool.

The HTTP service binds a dynamic loopback port. Project files, callback tokens,
Harness homes and session logs live in one temporary directory and are removed
on exit. Output contains no API key, callback token or project access token.
The fixture's provider never makes a model HTTP request. It does not invoke a
configured Substar AI task or access any existing user project.

## Source verification

Prepare the checkout at the commit in `substar_core/agent/upstream.json`:

```sh
pnpm install --frozen-lockfile
node --import tsx/esm native/system/scripts/build.ts --host-addon-only
```

The native build needs a Node installation containing its matching development
headers. Source smoke does not build or modify upstream code automatically.
From the Substar repository, using Python with Substar dependencies installed:

```sh
python scripts/smoke_agent_integration.py \
  --harness-source /absolute/path/to/deepseek-harness \
  --output /temporary/path/agent-smoke-result.json
```

This uses the official `node --import tsx/esm apps/cli/src/bin.ts` source entry
and the SDK's test-only launch injection. It requires the exact pinned commit,
adds the checkout's Python SDK to the test process import path, and passes all
profile/patch/home arguments explicitly. The fixture is pure ESM (`.mjs`), with
the source adapter module resolved to the same source file as the runtime.

## Installed carrier

Without `--harness-source`, the script checks the installed pinned SDK/runtime
pair and uses its public executable carrier. The fixture imports the adapter
through the installed runtime's plugin resolver. This full mock-provider mode
has been validated against the source carrier; installed Windows/macOS/Linux
carriers require their own platform validation before this becomes a release
gate. No private SDK launch override is used in installed mode.

The smaller release gate `python scripts/verify_agent_runtime.py` uses only the
installed runtime and real MCP discovery, initializes a session and closes it
without submitting a prompt or loading this mock-provider fixture.
