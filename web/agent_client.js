(function(root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root) root.SubstarAgentClient = api;
})(globalThis, function() {
  "use strict";
  const ACTIVE_STATES = new Set(["queued", "starting", "running", "waiting", "cancelling"]);
  const active = run => ACTIVE_STATES.has(run?.state);
  const identity = context => JSON.stringify([context?.projectId || "", context?.epoch ?? 0]);

  function create(options) {
    const later = options.setTimeout || setTimeout;
    const cancelTimer = options.clearTimeout || clearTimeout;
    let generation = 0, sequence = 0, bound = "", token = "", timer = null;
    let disposed = false, suspended = false, visible = false, pendingRead = null, failures = 0, lastResult = "";
    const requests = new Set();
    const submissions = new Map(), acknowledged = new Set();
    let state = empty();
    function empty() {
      return {availability:null, session:null, run:null, loaded:false, loading:false,
        sending:false, cancelling:false, creating:false, error:"", connected:false};
    }
    function context() { return options.getContext() || {}; }
    const submissionKey = pid => `substar.agent.pending:${pid}`;
    function pendingSubmission(pid) {
      if (!pid) return null;
      if (!submissions.has(pid)) {
        let pending = null;
        try {
          const raw = JSON.parse(options.pendingStorage?.getItem(submissionKey(pid)) || "null");
          const body = raw?.body;
          if (raw?.projectId === pid && typeof body?.message === "string" && typeof body.client_request_id === "string"
            && typeof body.expected_revision_id === "string" && Array.isArray(body.selected_cue_ids)
            && ["chat", "review"].includes(body.intent)) pending = raw;
        } catch (_) {}
        submissions.set(pid, pending);
      }
      return submissions.get(pid);
    }
    function rememberSubmission(pid, body) {
      const value = {projectId:pid, body:JSON.parse(JSON.stringify(body))};
      submissions.set(pid, value);
      try { options.pendingStorage?.setItem(submissionKey(pid), JSON.stringify(value)); } catch (_) {}
      return value;
    }
    function clearSubmission(pid, requestId, accepted = false) {
      const pending = pendingSubmission(pid);
      if (!pending || pending.body.client_request_id !== requestId) return;
      submissions.set(pid, null);
      try { options.pendingStorage?.removeItem(submissionKey(pid)); } catch (_) {}
      if (accepted) {
        acknowledged.add(requestId);
        if (acknowledged.size > 100) acknowledged.delete(acknowledged.values().next().value);
        options.onAccepted?.({projectId:pid, message:pending.body.message, intent:pending.body.intent, requestId});
      }
    }
    function getState() {
      const current = context(), pending = pendingSubmission(current.projectId);
      return {...state, context:current, active:active(state.run), pendingSubmission:pending
        ? {message:pending.body.message, intent:pending.body.intent, requestId:pending.body.client_request_id,
          revisionId:pending.body.expected_revision_id, selectedCueIds:[...pending.body.selected_cue_ids]} : null};
    }
    function emit() { options.onChange?.(getState()); }
    function ticket() { return {generation, identity:identity(context())}; }
    function current(value) {
      return !disposed && !suspended && value.generation === generation && value.identity === bound
        && value.identity === identity(context());
    }
    function endpoint(pid, suffix = "") {
      return `/api/agent/projects/${encodeURIComponent(pid)}/harness${suffix}`;
    }
    function stopTimer() { if (timer !== null) cancelTimer(timer); timer = null; }
    function schedule() {
      stopTimer();
      if (disposed || suspended || !context().projectId || !context().revisionId || (!visible && !active(state.run))) return;
      const delay = failures ? Math.min(10000, 1500 * (2 ** Math.min(failures, 3)))
        : active(state.run) ? 1000 : 6000;
      timer = later(() => { timer = null; void refresh(); }, delay);
    }
    async function request(path, init = {}) {
      const controller = new AbortController();
      requests.add(controller);
      let timedOut = false;
      const deadline = later(() => { timedOut = true; controller.abort(); }, 20000);
      try { return await options.api(path, {...init, signal:controller.signal}); }
      catch (error) {
        if (timedOut) throw new Error("Agent 响应超时；后台任务可能仍在运行，请刷新状态。");
        throw error;
      } finally { cancelTimer(deadline); requests.delete(controller); }
    }
    function apply(value, mark, order) {
      if (!current(mark) || order !== sequence) return false;
      if (!value || typeof value !== "object" || !value.availability) {
        throw new Error("Agent 返回的数据不完整，请刷新状态。");
      }
      if (value.session?.project_id && value.session.project_id !== context().projectId) {
        throw new Error("Agent 会话与当前工程不一致，已忽略响应。");
      }
      if (typeof value.access_token === "string" && value.access_token) token = value.access_token;
      state = {...state, availability:value.availability, session:value.session || null,
        run:value.run || null, loaded:true, connected:true, error:""};
      const pending = pendingSubmission(context().projectId);
      if (pending && (state.session?.messages || []).some(message => message.role === "user"
        && message.client_request_id === pending.body.client_request_id)) {
        clearSubmission(context().projectId, pending.body.client_request_id, true);
      }
      failures = 0;
      const result = state.run?.result_revision_id;
      const key = result ? `${state.run.run_id}:${result}` : "";
      if (key && key !== lastResult && !active(state.run)) {
        lastResult = key;
        Promise.resolve(options.onRevision?.(result, context())).catch(() => {});
      }
      emit();
      return true;
    }
    async function refresh() {
      if (disposed || suspended) return false;
      if (identity(context()) !== bound) return contextChanged();
      if (!context().projectId || !context().revisionId) { emit(); return false; }
      if (pendingRead) return pendingRead;
      if (state.sending || state.cancelling || state.creating) return false;
      stopTimer();
      const mark = ticket(), order = ++sequence, pid = context().projectId;
      state.loading = true; emit();
      const read = (async () => {
        try { return apply(await request(endpoint(pid)), mark, order); }
        catch (error) {
          if (!current(mark) || order !== sequence) return false;
          failures += 1;
          state.connected = false;
          state.error = error.status === 404
            ? "当前后端尚未提供 Agent，请更新并重启 Substar。" : error.message || "无法读取 Agent 状态。";
          return false;
        } finally {
          if (current(mark) && order === sequence) { state.loading = false; emit(); }
          if (pendingRead === read) pendingRead = null;
          if (current(mark)) schedule();
        }
      })();
      pendingRead = read;
      return read;
    }
    function contextChanged() {
      if (disposed || suspended) return Promise.resolve(false);
      const next = identity(context());
      if (next !== bound) {
        generation += 1; sequence += 1; bound = next; token = ""; failures = 0; lastResult = "";
        stopTimer(); requests.forEach(controller => controller.abort());
        pendingRead = null; state = empty(); emit();
      } else emit();
      if (!state.loaded && !state.loading && !state.error && context().projectId && context().revisionId) return refresh();
      return Promise.resolve(false);
    }
    async function mutate(kind, values = {}) {
      const preparation = contextChanged();
      const original = {...context(), selectedCueIds:[...(context().selectedCueIds || [])]};
      const mark = ticket();
      await preparation;
      if (!current(mark)) return false;
      if (!original.projectId || !original.revisionId) throw new Error("请先打开字幕工程。");
      if (state.sending || state.cancelling || state.creating) return false;
      if (kind !== "cancel" && active(state.run)) throw new Error("当前 Agent 仍在运行，请完成或停止后继续。");
      if (!token) {
        await refresh();
        if (!current(mark)) return false;
      }
      // A first connection may have completed while another click started a run.
      if (state.sending || state.cancelling || state.creating) return false;
      if (kind !== "cancel" && active(state.run)) throw new Error("当前 Agent 仍在运行，请完成或停止后继续。");
      if (!token) throw new Error(state.error || "Agent 尚未连接，请先刷新状态。");
      if (kind !== "cancel" && !state.availability?.ready) {
        throw new Error(state.availability?.message || "Agent 尚未配置完成。");
      }
      const prior = pendingSubmission(original.projectId);
      if (kind === "sessions" && prior) throw new Error("上次发送结果尚未确认，请先刷新状态或重试原请求。");
      const retryBody = kind === "messages" && prior?.body.message === values.message && prior.body.intent === values.intent
        ? prior.body : null;
      const flag = {messages:"sending", cancel:"cancelling", sessions:"creating"}[kind];
      const order = ++sequence;
      requests.forEach(controller => controller.abort()); pendingRead = null;
      stopTimer(); state.loading = false; state[flag] = true; state.error = ""; emit();
      let sentBody = null, failure = null, applied = false, reconcile = false;
      try {
        const write = async () => {
          if (!current(mark)) return false;
          const saved = context();
          const body = retryBody || (kind === "cancel" ? {run_id:values.run_id}
            : {...values, expected_revision_id:saved.revisionId,
              client_request_id:values.client_request_id || options.makeRequestId?.() || globalThis.crypto.randomUUID(),
              ...(kind === "messages" ? {selected_cue_ids:original.selectedCueIds} : {})});
          if (kind === "messages") rememberSubmission(original.projectId, body);
          sentBody = body;
          const response = await request(endpoint(original.projectId, `/${kind}`), {
            method:"POST", headers:{"Content-Type":"application/json", "X-Substar-Agent-Token":token},
            body:JSON.stringify(body)
          });
          if (kind === "messages" && response?.session?.project_id === original.projectId && response.availability) {
            clearSubmission(original.projectId, body.client_request_id, true);
          }
          return apply(response, mark, order);
        };
        applied = kind === "cancel" ? await write() : await options.withSavedDocument(write);
      } catch (error) {
        if (kind === "messages" && sentBody && error.status >= 400 && error.status < 500 && error.status !== 408) {
          clearSubmission(original.projectId, sentBody.client_request_id);
        }
        if (!current(mark)) return false;
        state.error = error.message || "Agent 请求未完成。";
        if (!error.status || error.status >= 500 || error.status === 408) { state.connected = false; failures += 1; }
        reconcile = kind === "messages" && Boolean(sentBody && pendingSubmission(original.projectId));
        failure = error;
      } finally {
        if (current(mark)) { state[flag] = false; emit(); schedule(); }
      }
      if (failure && reconcile && current(mark)) {
        // A server-side receipt can acknowledge an accepted POST whose response was lost.
        await refresh();
        if (!current(mark)) return false;
        if (acknowledged.has(sentBody.client_request_id)) return true;
        state.error = "上次发送结果尚未确认。保持原指令重试会复用原版本、范围和请求编号；修改指令后发送将开始新请求。";
        emit();
      }
      if (failure) throw failure;
      return applied;
    }
    return {
      getState, refresh, contextChanged,
      send(message, {intent = "chat", client_request_id} = {}) {
        const text = String(message || "").trim();
        if (!text) return Promise.resolve(false);
        return mutate("messages", {message:text, intent, client_request_id});
      },
      cancel() {
        if (!active(state.run) || !state.run?.run_id) return Promise.resolve(false);
        return mutate("cancel", {run_id:state.run.run_id});
      },
      newSession() { return mutate("sessions"); },
      setVisible(value) { visible = Boolean(value); schedule(); },
      suspend() {
        suspended = true; generation += 1; sequence += 1; stopTimer();
        requests.forEach(controller => controller.abort()); pendingRead = null;
        state = {...state, loading:false, sending:false, cancelling:false, creating:false, connected:false};
      },
      resume() { suspended = false; return refresh(); },
      dispose() {
        disposed = true; generation += 1; stopTimer();
        requests.forEach(controller => controller.abort()); requests.clear();
      }
    };
  }
  return {create, active, identity};
});
