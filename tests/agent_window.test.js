"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const {create} = require("../web/agent_client.js");
const {render, revisionState, safeArtifactUrl} = require("../web/agent_cards.js");
const {clampRect} = require("../web/agent_window.js");
const deferred = () => { let resolve, reject; const promise = new Promise((yes, no) => { resolve = yes; reject = no; }); return {promise, resolve, reject}; };
const tick = () => new Promise(resolve => setImmediate(resolve));
const snapshot = (project = "A", values = {}) => ({access_token:`token-${project}`,
  availability:{ready:true, full_access:true, provider:"deepseek", model:"deepseek-chat"},
  session:{session_id:`session-${project}`, project_id:project, messages:[], cards:[]}, run:null, ...values});
function setup(overrides = {}) {
  let context = {projectId:"A", epoch:1, revisionId:"r1", selectedCueIds:["stable-cue"]};
  let timerId = 0, requestId = 0;
  const timers = new Map(), calls = [], changes = [];
  const f = {calls, changes, timers, setContext:value => { context = {...context, ...value}; }};
  const client = create({getContext:() => context,
    api:async (path, options = {}) => { calls.push({path, options}); return overrides.api ? overrides.api(path, options, f) : snapshot(context.projectId); },
    withSavedDocument:overrides.withSavedDocument || (async write => write()),
    onChange:state => changes.push(state), makeRequestId:() => `request-${++requestId}`,
    pendingStorage:overrides.pendingStorage, onAccepted:overrides.onAccepted,
    setTimeout:(fn, delay) => { const id = ++timerId; timers.set(id, {fn, delay}); return id; },
    clearTimeout:id => timers.delete(id), onRevision:overrides.onRevision});
  f.client = client;
  return f;
}

test("send flushes edits before reading revision and preserves the intended stable selection", async () => {
  let f;
  f = setup({withSavedDocument:async write => {
    f.setContext({revisionId:"r2-saved", selectedCueIds:[]}); return write();
  }});
  await f.client.contextChanged(); await f.client.send("审阅", {intent:"review"});
  const post = f.calls.find(call => call.options.method === "POST");
  const body = JSON.parse(post.options.body);
  assert.equal(post.path, "/api/agent/projects/A/harness/messages");
  assert.equal(post.options.headers["X-Substar-Agent-Token"], "token-A");
  assert.equal(body.expected_revision_id, "r2-saved");
  assert.deepEqual(body.selected_cue_ids, ["stable-cue"]);
  assert.equal(body.intent, "review"); f.client.dispose();
});

test("switching project while the initial status is loading never submits to the new project", async () => {
  const wait = deferred();
  const f = setup({api:path => path.includes("/A/") ? wait.promise : snapshot("B")});
  const sending = f.client.send("操作 A"); await tick();
  f.setContext({projectId:"B", epoch:2, revisionId:"b1"}); await f.client.contextChanged();
  wait.resolve(snapshot("A")); assert.equal(await sending, false);
  assert.equal(f.calls.some(call => call.options.method === "POST"), false);
  assert.equal(f.client.getState().session.project_id, "B"); f.client.dispose();
});

test("same project with a new editor epoch discards the old response", async () => {
  const first = deferred(); let reads = 0;
  const f = setup({api:() => ++reads === 1 ? first.promise : snapshot("A", {session:{session_id:"new-session", project_id:"A"}})});
  const old = f.client.contextChanged();
  f.setContext({epoch:2}); await f.client.contextChanged();
  first.resolve(snapshot("A")); await old;
  assert.equal(f.client.getState().session.session_id, "new-session"); f.client.dispose();
});

test("project switch during input save prevents the pending mutation", async () => {
  const saving = deferred();
  const f = setup({withSavedDocument:async write => { await saving.promise; return write(); }});
  await f.client.contextChanged(); const pending = f.client.send("编辑 A"); await tick();
  f.setContext({projectId:"B", epoch:2, revisionId:"b1"}); await f.client.contextChanged();
  saving.resolve(); assert.equal(await pending, false);
  assert.equal(f.calls.filter(call => call.options.method === "POST").length, 0); f.client.dispose();
});

test("an older poll cannot replace a newer submitted run", async () => {
  const polling = deferred(); let gets = 0;
  const f = setup({api:(_path, options) => options.method === "POST"
    ? snapshot("A", {run:{run_id:"new-run", state:"running"}})
    : ++gets === 1 ? snapshot() : polling.promise});
  await f.client.contextChanged(); const old = f.client.refresh();
  await f.client.send("开始"); polling.resolve(snapshot()); await old;
  assert.equal(f.client.getState().run.run_id, "new-run");
  assert.equal(f.client.getState().loading, false); f.client.dispose();
});

test("minimized or hidden windows keep polling an active run and never cancel it", async () => {
  const f = setup({api:() => snapshot("A", {run:{run_id:"active", state:"running"}})});
  f.client.setVisible(true); await f.client.contextChanged(); f.client.setVisible(false);
  assert.ok([...f.timers.values()].some(timer => timer.delay === 1000));
  assert.equal(f.calls.some(call => call.options.method === "POST"), false);
  f.client.dispose(); assert.equal(f.timers.size, 0);
});

test("a refreshed client recovers server messages and the running session", async () => {
  const data = snapshot("A", {session:{session_id:"persisted", project_id:"A", messages:[{id:"m", role:"user", content:"继续"}], cards:[]},
    run:{run_id:"resumed", state:"running"}});
  const f = setup({api:() => data}); await f.client.contextChanged();
  assert.equal(f.client.getState().session.messages[0].content, "继续");
  assert.equal(f.client.getState().active, true); f.client.dispose();
});

test("missing runtime remains unavailable and never fabricates or submits a reply", async () => {
  const f = setup({api:() => snapshot("A", {availability:{ready:false, code:"missing_runtime", message:"Agent 运行环境尚未安装"}})});
  await f.client.contextChanged(); await assert.rejects(f.client.send("你好"), /尚未安装/);
  assert.deepEqual(f.client.getState().session.messages, []);
  assert.equal(f.calls.some(call => call.options.method === "POST"), false); f.client.dispose();
});

test("duplicate initial clicks share status discovery and only start one mutation", async () => {
  const initial = deferred(), sending = deferred();
  const f = setup({api:(_path, options) => options.method === "POST" ? sending.promise : initial.promise});
  const a = f.client.send("first"), b = f.client.send("second");
  initial.resolve(snapshot()); await tick();
  assert.equal(f.calls.filter(call => call.options.method === "POST").length, 1);
  sending.resolve(snapshot("A", {run:{run_id:"one", state:"running"}}));
  const results = await Promise.all([a, b]); assert.equal(results.filter(Boolean).length, 1); f.client.dispose();
});

test("BFCache suspension does not stop the server and resumes by recovering its state", async () => {
  const f = setup({api:() => snapshot("A", {run:{run_id:"still-running", state:"running"}})});
  await f.client.contextChanged(); f.client.suspend(); assert.equal(f.timers.size, 0);
  await f.client.resume(); assert.equal(f.client.getState().run.run_id, "still-running");
  assert.equal(f.calls.some(call => call.options.method === "POST"), false); f.client.dispose();
});

function memoryStorage() {
  const values = new Map();
  return {getItem:key => values.get(key) || null, setItem:(key, value) => values.set(key, value),
    removeItem:key => values.delete(key), values};
}

test("a lost POST response is acknowledged by snapshot request ID without resubmitting", async () => {
  let submitted = null; const accepted = [];
  const f = setup({onAccepted:value => accepted.push(value), api:(_path, options) => {
    if (options.method === "POST") { submitted = JSON.parse(options.body); throw Error("connection lost"); }
    return submitted ? snapshot("A", {session:{session_id:"session-A", project_id:"A", cards:[], messages:[
      {role:"user", content:submitted.message, client_request_id:submitted.client_request_id}]}, run:{run_id:"done", state:"succeeded"}}) : snapshot();
  }});
  await f.client.contextChanged(); assert.equal(await f.client.send("apply once"), true);
  assert.equal(f.calls.filter(call => call.options.method === "POST").length, 1);
  assert.equal(f.client.getState().pendingSubmission, null);
  assert.equal(accepted[0].message, "apply once"); f.client.dispose();
});

test("unknown submissions retry the entire original payload after revision and selection change", async () => {
  const storage = memoryStorage(); let posts = 0;
  const f = setup({pendingStorage:storage, api:(_path, options) => {
    if (options.method === "POST" && ++posts === 1) throw Error("response unknown");
    return snapshot();
  }});
  await f.client.contextChanged(); await assert.rejects(f.client.send("same instruction"), /unknown/);
  const original = JSON.parse(f.calls.find(call => call.options.method === "POST").options.body);
  f.setContext({revisionId:"r9", selectedCueIds:["a-different-cue"]});
  await f.client.send("same instruction");
  const writes = f.calls.filter(call => call.options.method === "POST");
  assert.deepEqual(JSON.parse(writes[1].options.body), original);
  assert.equal(storage.values.size, 0); f.client.dispose();
});

test("an uncertain submission survives refresh without persisting the capability token", async () => {
  const storage = memoryStorage();
  const first = setup({pendingStorage:storage, api:(_path, options) => {
    if (options.method === "POST") throw Error("offline"); return snapshot();
  }});
  await first.client.contextChanged(); await assert.rejects(first.client.send("recover after refresh"));
  const original = JSON.parse(first.calls.find(call => call.options.method === "POST").options.body);
  assert.equal([...storage.values.values()].some(value => value.includes("token-A")), false);
  first.client.dispose();
  const second = setup({pendingStorage:storage}); second.setContext({epoch:20, revisionId:"r20", selectedCueIds:[]});
  await second.client.contextChanged();
  assert.equal(second.client.getState().pendingSubmission.message, "recover after refresh");
  await second.client.send("recover after refresh");
  assert.deepEqual(JSON.parse(second.calls.find(call => call.options.method === "POST").options.body), original);
  second.client.dispose();
});

test("editing an uncertain instruction starts a distinct request using the latest revision", async () => {
  let posts = 0;
  const f = setup({api:(_path, options) => { if (options.method === "POST" && ++posts === 1) throw Error("lost"); return snapshot(); }});
  await f.client.contextChanged(); await assert.rejects(f.client.send("first version"));
  assert.ok(f.client.getState().pendingSubmission);
  f.setContext({revisionId:"changed"}); await f.client.send("explicitly changed instruction");
  const writes = f.calls.filter(call => call.options.method === "POST").map(call => JSON.parse(call.options.body));
  assert.notEqual(writes[0].client_request_id, writes[1].client_request_id);
  assert.equal(writes[1].expected_revision_id, "changed"); f.client.dispose();
});

test("pending submissions are isolated by project and survive switching away and back", async () => {
  const storage = memoryStorage(); let firstA = true;
  const f = setup({pendingStorage:storage, api:(path, options) => {
    const pid = path.includes("/B/") ? "B" : "A";
    if (pid === "A" && options.method === "POST" && firstA) { firstA = false; throw Error("unknown A"); }
    return snapshot(pid);
  }});
  await f.client.contextChanged(); await assert.rejects(f.client.send("only A"));
  const originalA = f.calls.find(call => call.options.method === "POST").options.body;
  f.setContext({projectId:"B", epoch:2, revisionId:"b1"}); await f.client.contextChanged();
  assert.equal(f.client.getState().pendingSubmission, null);
  await f.client.send("only B");
  assert.ok(storage.getItem("substar.agent.pending:A"));
  assert.equal(storage.getItem("substar.agent.pending:B"), null);
  f.setContext({projectId:"A", epoch:3, revisionId:"a9"}); await f.client.contextChanged();
  assert.equal(f.client.getState().pendingSubmission.message, "only A");
  await f.client.send("only A");
  assert.equal(f.calls.filter(call => call.options.method === "POST").at(-1).options.body, originalA);
  f.client.dispose();
});

class Element {
  constructor(tag) { this.tagName = tag; this.children = []; this.dataset = {}; this.attributes = {}; this.events = {}; this._text = ""; }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent).join(""); }
  set innerHTML(_) { throw Error("HTML is not permitted"); }
  append(...nodes) { this.children.push(...nodes); }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(type, handler) { this.events[type] = handler; }
}
const descendants = node => [node, ...node.children.flatMap(descendants)];
test("review cards render untrusted content as text and navigate stable IDs despite stale numbers", async () => {
  const context = {projectId:"A", revisionId:"new"}, navigations = [];
  const node = render({id:"card", type:"review", project_id:"A", revision_id:"old", title:"<img onerror=alert(1)>",
    rows:[{cue_id:"stable-id", display_number:7, source:"<script>boom()</script>", issue:"<b>Issue</b>", suggestion:"Keep", severity:"high"}]}, {
    document:{createElement:tag => new Element(tag)}, getContext:() => context,
    getCue:() => ({cue_id:"stable-id", index:52, state:"active"}), navigateCue:(...args) => navigations.push(args)
  });
  assert.equal(node.dataset.revisionState, "stale");
  assert.match(node.textContent, /<script>boom\(\)<\/script>/);
  assert.equal(descendants(node).some(item => ["script", "img"].includes(item.tagName)), false);
  const link = descendants(node).find(item => item.className === "agent-cue-link");
  assert.equal(link.textContent, "#7"); link.events.click(); await tick();
  assert.equal(navigations[0][0], "stable-id");
  context.projectId = "B"; link.events.click(); assert.equal(navigations.length, 1);
});

test("removed cues are disabled and cards from another project are not rendered", () => {
  const hooks = {document:{createElement:tag => new Element(tag)}, getContext:() => ({projectId:"A", revisionId:"r"}), getCue:() => null};
  const node = render({type:"review", revision_id:"r", rows:[{cue_id:"deleted", display_number:3}]}, hooks);
  assert.equal(descendants(node).find(item => item.className === "agent-cue-link").disabled, true);
  assert.equal(render({type:"review", project_id:"B"}, hooks), null);
  assert.equal(revisionState({revision_id:"r"}, hooks.getContext()), "current");
});

test("artifact URLs are restricted to this origin and this project", () => {
  const context = {projectId:"A"}, base = "http://127.0.0.1:8769/editor?project=A";
  assert.equal(safeArtifactUrl("/api/projects/A/output/file", context, base), "http://127.0.0.1:8769/api/projects/A/output/file");
  for (const raw of ["javascript:alert(1)", "https://evil.invalid/api/projects/A/file", "/api/projects/B/file", "/api/projects/A/../../settings", "file:///etc/passwd"]) {
    assert.equal(safeArtifactUrl(raw, context, base), null);
  }
});

test("window geometry remains inside narrow, short, and shifted visual viewports", () => {
  for (const viewport of [{width:320, height:480}, {width:240, height:180}, {width:800, height:500, left:30, top:100}]) {
    for (const minimized of [false, true]) {
      const rect = clampRect({x:9999, y:-100, width:5000, height:5000}, viewport, {minimized});
      assert.ok(rect.x >= (viewport.left || 0)); assert.ok(rect.y >= (viewport.top || 0));
      assert.ok(rect.x + rect.width <= (viewport.left || 0) + viewport.width);
      assert.ok(rect.y + rect.height <= (viewport.top || 0) + viewport.height);
    }
  }
});
