(function(root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root) root.SubstarAgentWindow = api;
})(globalThis, function() {
  "use strict";
  const STORAGE_KEY = "substar.agent.window.v1";
  const finite = (value, fallback) => Number.isFinite(Number(value)) ? Number(value) : fallback;
  function clampRect(rect, viewport, {minimized = false} = {}) {
    const left = finite(viewport.left, 0), top = finite(viewport.top, 0);
    const availableWidth = Math.max(1, finite(viewport.width, 1024) - 16);
    const availableHeight = Math.max(1, finite(viewport.height, 768) - 16);
    const width = Math.min(availableWidth, Math.max(Math.min(340, availableWidth), finite(rect.width, 470)));
    const height = minimized ? Math.min(58, availableHeight)
      : Math.min(availableHeight, Math.max(Math.min(320, availableHeight), finite(rect.height, 620)));
    return {width, height,
      x:Math.max(left + 8, Math.min(left + 8 + availableWidth - width, finite(rect.x, left + availableWidth - width))),
      y:Math.max(top + 8, Math.min(top + 8 + availableHeight - height, finite(rect.y, top + 72)))};
  }

  function mount(hooks) {
    const doc = hooks.document || document, win = doc.defaultView || window;
    const launcher = doc.getElementById("openAgentWindow");
    if (!launcher || !win.SubstarAgentClient || !win.SubstarAgentCards) return null;
    const el = (tag, className, text) => {
      const node = doc.createElement(tag);
      if (className) node.className = className;
      if (text != null) node.textContent = String(text);
      return node;
    };
    const button = (text, label, className = "") => {
      const node = el("button", className, text); node.type = "button";
      if (label) { node.setAttribute("aria-label", label); node.title = label; }
      return node;
    };
    const viewport = () => ({width:win.visualViewport?.width || win.innerWidth,
      height:win.visualViewport?.height || win.innerHeight,
      left:win.visualViewport?.offsetLeft || 0, top:win.visualViewport?.offsetTop || 0});
    let saved = {};
    try { saved = JSON.parse(win.localStorage.getItem(STORAGE_KEY) || "{}") || {}; } catch (_) {}
    let pendingStorage;
    try { pendingStorage = win.sessionStorage; } catch (_) {}
    let opened = saved.open === true, minimized = saved.minimized === true;
    let rect = clampRect(saved.rect || {x:viewport().width - 486, y:80, width:470, height:620}, viewport());
    let maximized = false, restoreRect = null, gesture = null, localError = "", syncPending = false;
    let contextKey = "", lastProject = "", lastSession = "", lastSnapshot = null;
    const drafts = new Map(), messageNodes = new Map(), cardNodes = new Map();
    const panel = el("section", "agent-window"); panel.id = "substarAgentWindow";
    panel.setAttribute("role", "dialog"); panel.setAttribute("aria-modal", "false");
    panel.setAttribute("aria-labelledby", "agentWindowTitle"); panel.tabIndex = -1;
    const header = el("header", "agent-window-header");
    const handle = button("", "移动 Agent 窗口；方向键移动，Shift 加速", "agent-window-drag");
    handle.setAttribute("aria-describedby", "agentWindowKeyboardHelp");
    const name = el("strong", "", "Substar Agent"); name.id = "agentWindowTitle";
    const projectName = el("span", "agent-project-name", "尚未打开工程");
    handle.append(name, projectName);
    const headerActions = el("div", "agent-window-controls");
    const minimizeButton = button("−", "最小化，后台任务继续运行");
    minimizeButton.setAttribute("aria-controls", "agentWindowBody");
    const maximizeButton = button("□", "扩大窗口");
    const closeButton = button("×", "隐藏窗口，后台任务继续运行");
    headerActions.append(minimizeButton, maximizeButton, closeButton); header.append(handle, headerActions);
    const content = el("div", "agent-window-body"); content.id = "agentWindowBody";
    const statusPanel = el("div", "agent-status-panel");
    const statusRow = el("div", "agent-status-row");
    const status = el("p", "agent-status", "正在检查 Agent…"); status.setAttribute("role", "status"); status.setAttribute("aria-live", "polite");
    const model = el("span", "agent-model"); statusRow.append(status, model);
    const scope = el("p", "agent-scope");
    const access = el("span", "agent-access", "完整权限");
    access.title = "Agent 可按指令修改工程和本机文件。每次请求绑定当前工程。";
    const settings = el("a", "agent-settings-link", "模型设置"); settings.href = "/settings#api";
    settings.target = "_blank"; settings.rel = "noopener"; settings.title = "在新标签页中打开模型设置";
    const meta = el("div", "agent-status-meta"); meta.append(access, scope, settings);
    const error = el("p", "agent-window-error"); error.setAttribute("role", "alert"); error.hidden = true;
    const submissionNote = el("p", "agent-submission-note"); submissionNote.hidden = true;
    const toolbar = el("div", "agent-session-toolbar");
    const newSession = button("新对话", "开始新的对话，已有会话仍保留");
    const refresh = button("刷新状态", "重新读取配置与会话");
    const sync = button("同步字幕", "保存本地输入后同步 Agent 的修改"); sync.hidden = true;
    const retryPending = button("重试原请求", "复用上次未确认请求的原指令、版本和字幕范围"); retryPending.hidden = true;
    toolbar.append(newSession, refresh, sync, retryPending); statusPanel.append(statusRow, meta, toolbar, error, submissionNote);
    const feed = el("div", "agent-conversation"); feed.tabIndex = 0;
    feed.setAttribute("aria-label", "Agent 对话和结果");
    const welcome = el("div", "agent-welcome");
    welcome.append(el("h3", "", "在工程里完成工作"),
      el("p", "", "审阅字幕、调整译文、检查时间轴，或直接描述你的目标。审阅结果中的编号可定位字幕与播放器。"));
    const messages = el("div", "agent-messages"); messages.setAttribute("role", "log");
    messages.setAttribute("aria-label", "对话消息"); messages.setAttribute("aria-live", "polite"); messages.setAttribute("aria-relevant", "additions text");
    const cards = el("div", "agent-cards"); cards.setAttribute("aria-label", "任务结果卡片");
    feed.append(welcome, messages, cards);
    const presets = el("div", "agent-presets"); presets.setAttribute("role", "group"); presets.setAttribute("aria-label", "常用任务");
    const review = button("审阅字幕", "审阅当前选中字幕；未选择时审阅全部字幕");
    const timing = button("检查时间", "填入时间轴检查请求");
    const polish = button("润色译文", "填入译文润色请求");
    presets.append(review, timing, polish);
    const form = el("form", "agent-composer");
    const fieldLabel = el("label", "agent-visually-hidden", "给 Agent 的指令"); fieldLabel.htmlFor = "agentMessageInput";
    const input = el("textarea"); input.id = "agentMessageInput"; input.rows = 3; input.maxLength = 16000;
    input.placeholder = "描述要完成的工作…"; input.setAttribute("aria-describedby", "agentSendHint");
    const composerActions = el("div", "agent-composer-actions");
    const hint = el("span", "agent-send-hint", "Ctrl / ⌘ + Enter 发送"); hint.id = "agentSendHint";
    const stop = button("停止", "请求停止当前后台任务", "agent-stop"); stop.hidden = true;
    const send = button("发送", "保存当前字幕输入并发送", "agent-send"); send.type = "submit";
    composerActions.append(hint, stop, send); form.append(fieldLabel, input, composerActions);
    const keyboardHelp = el("p", "agent-visually-hidden", "窗口不锁定页面焦点。标题栏使用方向键移动；右下角缩放按钮使用方向键调整大小；Escape 最小化且不停止任务。");
    keyboardHelp.id = "agentWindowKeyboardHelp";
    content.append(statusPanel, feed, presets, form);
    const resizeHandle = button("◢", "调整窗口大小；方向键调整，Shift 加速", "agent-window-resize");
    panel.append(header, content, resizeHandle, keyboardHelp); doc.body.append(panel);
    launcher.setAttribute("aria-controls", panel.id); launcher.setAttribute("aria-haspopup", "dialog");

    function persist() {
      try { win.localStorage.setItem(STORAGE_KEY, JSON.stringify({open:opened, minimized, rect})); } catch (_) {}
    }
    function geometry() {
      const shown = clampRect(rect, viewport(), {minimized});
      Object.assign(rect, {x:shown.x, y:shown.y, width:shown.width});
      if (!minimized) rect.height = shown.height;
      Object.assign(panel.style, {left:`${shown.x}px`, top:`${shown.y}px`, width:`${shown.width}px`, height:`${shown.height}px`});
      panel.dataset.minimized = String(minimized);
      panel.hidden = !opened; content.hidden = minimized; resizeHandle.hidden = minimized;
      minimizeButton.textContent = minimized ? "+" : "−";
      minimizeButton.setAttribute("aria-label", minimized ? "还原 Agent 窗口" : "最小化，后台任务继续运行");
      minimizeButton.title = minimizeButton.getAttribute("aria-label");
      minimizeButton.setAttribute("aria-expanded", String(!minimized));
      launcher.setAttribute("aria-expanded", String(opened));
      maximizeButton.hidden = minimized;
    }
    function open() {
      opened = true; minimized = false; geometry(); persist(); client.setVisible(true);
      void client.refresh(); input.focus({preventScroll:true});
    }
    function hide() {
      opened = false; geometry(); persist(); client.setVisible(false); launcher.focus({preventScroll:true});
    }
    function minimize() {
      minimized = !minimized; geometry(); persist();
      // Visibility changes only affect idle polling. An active task keeps running.
      client.setVisible(opened && !minimized);
      if (minimized) handle.focus({preventScroll:true}); else input.focus({preventScroll:true});
    }
    function showError(message) { localError = String(message || ""); if (lastSnapshot) render(lastSnapshot); }
    function place(container, node, index) {
      const sibling = container.children[index];
      if (sibling !== node) container.insertBefore(node, sibling || null);
    }
    function patchMessages(items) {
      const keep = new Set(); let position = 0;
      (Array.isArray(items) ? items : []).forEach((message, index) => {
        if (!["user", "assistant"].includes(message?.role) || typeof message.content !== "string") return;
        const id = String(message.id || `message-${index}`); keep.add(id);
        let node = messageNodes.get(id);
        if (!node) {
          node = el("article", "agent-message"); node.dataset.messageId = id;
          node.append(el("strong", "agent-message-role"), el("p", "agent-message-text"));
          messageNodes.set(id, node);
        }
        node.dataset.role = message.role;
        const author = message.role === "user" ? "你" : "Agent";
        if (node.firstChild.textContent !== author) node.firstChild.textContent = author;
        if (node.lastChild.textContent !== message.content) node.lastChild.textContent = message.content;
        place(messages, node, position++);
      });
      for (const [id, node] of messageNodes) if (!keep.has(id)) { node.remove(); messageNodes.delete(id); }
    }
    function patchCards(items, context) {
      const keep = new Set(); let position = 0;
      for (const [index, card] of (Array.isArray(items) ? items : []).entries()) {
        if (!card || typeof card !== "object") continue;
        const id = String(card.id || `card-${index}`); keep.add(id);
        const signature = JSON.stringify([card, context.revisionId,
          (Array.isArray(card.rows) ? card.rows : []).map(row => hooks.getCue?.(row?.cue_id)?.state || "missing")]);
        let entry = cardNodes.get(id);
        let focusedCue = null;
        if (!entry || entry.signature !== signature) {
          if (entry?.node.contains(doc.activeElement)) focusedCue = doc.activeElement.dataset.agentCueId || null;
          const node = win.SubstarAgentCards.render(card, {
            document:doc, getContext:hooks.getContext, getCue:hooks.getCue,
            navigateCue:hooks.navigateCue, onError:showError, baseUrl:win.location.href
          });
          entry?.node.remove(); cardNodes.delete(id);
          if (!node) continue;
          entry = {node, signature}; cardNodes.set(id, entry);
        }
        place(cards, entry.node, position++);
        if (focusedCue) [...entry.node.querySelectorAll("[data-agent-cue-id]")]
          .find(button => button.dataset.agentCueId === focusedCue && !button.disabled)?.focus({preventScroll:true});
      }
      for (const [id, entry] of cardNodes) if (!keep.has(id)) { entry.node.remove(); cardNodes.delete(id); }
    }
    function render(snapshot) {
      lastSnapshot = snapshot;
      const context = snapshot.context, key = win.SubstarAgentClient.identity(context);
      if (key !== contextKey) {
        if (lastProject) drafts.set(lastProject, {message:input.value, intent:input.dataset.intent});
        contextKey = key; lastProject = context.projectId || "";
        const draft = drafts.get(lastProject);
        const composer = draft?.message ? draft : snapshot.pendingSubmission;
        input.value = composer?.message || "";
        input.dataset.intent = composer?.intent || "chat";
        localError = ""; lastSession = "";
        messageNodes.clear(); cardNodes.clear(); messages.replaceChildren(); cards.replaceChildren();
      }
      const atBottom = feed.scrollHeight - feed.clientHeight - feed.scrollTop < 70;
      const available = snapshot.availability;
      const working = snapshot.active, busy = snapshot.sending || snapshot.creating;
      projectName.textContent = context.title || context.projectId || "尚未打开工程";
      projectName.title = projectName.textContent;
      const stateLabel = {queued:"任务排队中", starting:"正在准备", running:"正在处理", waiting:"等待任务结果",
        cancelling:"正在停止", succeeded:"任务已完成", completed:"任务已完成", failed:"任务未完成", cancelled:"任务已停止"};
      const statusText = !context.projectId ? "请先打开字幕工程"
        : !context.revisionId ? "正在载入工程…"
        : snapshot.sending ? "保存输入并发送…"
        : snapshot.creating ? "正在开始新对话…"
        : !snapshot.loaded ? snapshot.loading ? "正在检查 Agent…" : "Agent 尚未连接"
        : !available?.ready ? available?.message || "Agent 尚未配置完成"
        : snapshot.run ? snapshot.run.message || stateLabel[snapshot.run.state] || "等待下一条指令"
        : "就绪，可以开始工作";
      if (status.textContent !== statusText) status.textContent = statusText;
      status.dataset.state = working ? "running" : !available?.ready ? "unavailable" : snapshot.run?.state || "ready";
      model.textContent = available?.model ? `DeepSeek · ${available.model}` : "DeepSeek";
      model.title = model.textContent;
      const count = context.selectedCueIds?.length || 0;
      scope.textContent = count ? `当前选择 ${count} 条字幕` : "当前工程";
      access.hidden = available?.full_access !== true;
      settings.textContent = available?.ready ? "模型设置" : "前往设置";
      const taskError = typeof snapshot.run?.error === "string" ? snapshot.run.error : snapshot.run?.error?.message;
      const reason = localError || snapshot.error || taskError || "";
      error.textContent = reason; error.hidden = !reason;
      const pending = snapshot.pendingSubmission;
      if (pending && !snapshot.sending && !input.value.trim()) {
        input.value = pending.message; input.dataset.intent = pending.intent;
      }
      const samePending = pending && pending.message === input.value.trim() && pending.intent === (input.dataset.intent || "chat");
      submissionNote.hidden = !pending || snapshot.sending;
      submissionNote.textContent = samePending
        ? "上次发送结果尚未确认。重试将沿用原指令、原版本和原字幕范围。"
        : "上次请求结果仍未确认。发送已修改的指令会开始新请求；可先刷新状态。";
      const canSend = Boolean(context.revisionId && available?.ready && snapshot.connected && !working && !busy && !snapshot.cancelling);
      send.disabled = !canSend || !input.value.trim();
      send.textContent = snapshot.sending ? "发送中…" : samePending ? "重试发送" : "发送";
      review.disabled = !canSend || Boolean(pending); timing.disabled = polish.disabled = busy;
      retryPending.hidden = !pending;
      retryPending.disabled = !canSend;
      review.textContent = count ? `审阅选中 ${count} 条` : "审阅字幕";
      newSession.disabled = !canSend || !snapshot.session?.session_id || Boolean(pending);
      refresh.disabled = snapshot.loading || busy || snapshot.cancelling;
      stop.hidden = !working; stop.disabled = snapshot.cancelling || snapshot.run?.state === "cancelling";
      stop.textContent = stop.disabled ? "停止中…" : "停止";
      const result = snapshot.run?.result_revision_id;
      sync.hidden = !result || result === context.revisionId || working;
      sync.disabled = syncPending || busy;
      sync.textContent = syncPending ? "同步中…" : "同步字幕";
      panel.dataset.running = String(working);
      launcher.dataset.running = String(working);
      launcher.title = working ? "Agent 正在后台运行" : "打开 Substar Agent";
      const sessionId = snapshot.session?.session_id || "";
      if (sessionId !== lastSession) {
        messageNodes.clear(); cardNodes.clear(); messages.replaceChildren(); cards.replaceChildren(); lastSession = sessionId;
      }
      patchMessages(snapshot.session?.messages);
      patchCards(snapshot.session?.cards, context);
      welcome.hidden = messageNodes.size > 0 || cardNodes.size > 0;
      if (atBottom) feed.scrollTop = feed.scrollHeight;
    }
    const client = win.SubstarAgentClient.create({api:hooks.api, getContext:hooks.getContext, pendingStorage,
      withSavedDocument:hooks.withSavedDocument, onChange:render, onRevision:hooks.syncLatest,
      onAccepted({projectId, message}) {
        if (drafts.get(projectId)?.message.trim() === message) drafts.delete(projectId);
        if (hooks.getContext().projectId !== projectId) return;
        if (input.value.trim() === message) { input.value = ""; input.dataset.intent = "chat"; }
        localError = "";
      }});
    async function submit(message, intent = "chat", fromComposer = false) {
      localError = "";
      const original = input.value, key = win.SubstarAgentClient.identity(hooks.getContext());
      try {
        const accepted = await client.send(message, {intent});
        if (accepted && fromComposer && key === win.SubstarAgentClient.identity(hooks.getContext()) && input.value === original) {
          input.value = ""; input.dataset.intent = "chat"; drafts.delete(hooks.getContext().projectId);
        }
      } catch (error) { if (key === win.SubstarAgentClient.identity(hooks.getContext())) localError = error.message; }
      render(client.getState());
    }
    launcher.addEventListener("click", open);
    closeButton.addEventListener("click", hide);
    minimizeButton.addEventListener("click", minimize);
    maximizeButton.addEventListener("click", () => {
      if (maximized) { rect = restoreRect || rect; maximized = false; }
      else {
        restoreRect = {...rect}; const size = viewport();
        rect = {x:size.left + 8, y:size.top + 8, width:size.width - 16, height:size.height - 16}; maximized = true;
      }
      maximizeButton.textContent = maximized ? "▣" : "□";
      maximizeButton.setAttribute("aria-label", maximized ? "还原窗口大小" : "扩大窗口");
      geometry(); persist();
    });
    refresh.addEventListener("click", () => { localError = ""; void client.refresh(); });
    newSession.addEventListener("click", async () => {
      localError = "";
      try { await client.newSession(); } catch (error) { showError(error.message); }
    });
    retryPending.addEventListener("click", () => {
      const pending = client.getState().pendingSubmission;
      if (pending) void submit(pending.message, pending.intent);
    });
    stop.addEventListener("click", async () => {
      localError = "";
      try { await client.cancel(); } catch (error) { showError(error.message); }
    });
    sync.addEventListener("click", async () => {
      syncPending = true; localError = ""; render(client.getState());
      const key = win.SubstarAgentClient.identity(hooks.getContext());
      try { await hooks.syncLatest?.(null, hooks.getContext(), {saveFirst:true}); }
      catch (error) { if (key === win.SubstarAgentClient.identity(hooks.getContext())) localError = error.message; }
      finally { syncPending = false; render(client.getState()); }
    });
    review.addEventListener("click", () => void submit("请审阅当前选择的字幕；没有选择时审阅整个工程。检查原文、译文、时序和可读性，保留现有字幕，以可定位的审阅表格列出问题与建议。", "review"));
    timing.addEventListener("click", () => { input.value = "请检查当前选择的字幕（没有选择时检查整个工程）的时间范围、重叠、阅读速度和停顿，先用审阅表格列出问题与建议。"; input.dataset.intent = "review"; input.focus(); render(client.getState()); });
    polish.addEventListener("click", () => { input.value = "请润色当前选择的字幕译文（没有选择时处理整个工程），保留原意、术语和时间安排，并说明实际修改的内容。"; input.dataset.intent = "chat"; input.focus(); render(client.getState()); });
    input.addEventListener("input", () => { if (!input.value.trim()) input.dataset.intent = "chat"; render(client.getState()); });
    form.addEventListener("submit", event => { event.preventDefault(); if (!send.disabled) void submit(input.value, input.dataset.intent || "chat", true); });
    input.addEventListener("keydown", event => {
      if (event.key === "Enter" && (event.ctrlKey || event.metaKey) && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault(); if (!send.disabled) form.requestSubmit();
      }
    });
    function startGesture(event, mode, target) {
      if (event.button !== 0 || (mode === "resize" && minimized)) return;
      event.preventDefault(); gesture = {mode, pointerId:event.pointerId, x:event.clientX, y:event.clientY, start:{...rect}, target};
      target.setPointerCapture?.(event.pointerId); target.focus({preventScroll:true});
    }
    function moveGesture(event) {
      if (!gesture || gesture.pointerId !== event.pointerId) return;
      const dx = event.clientX - gesture.x, dy = event.clientY - gesture.y;
      rect = gesture.mode === "move" ? {...gesture.start, x:gesture.start.x + dx, y:gesture.start.y + dy}
        : {...gesture.start, width:gesture.start.width + dx, height:gesture.start.height + dy};
      maximized = false; geometry();
    }
    function endGesture(cancel = false) {
      if (!gesture) return;
      if (cancel) rect = gesture.start;
      try { gesture.target.releasePointerCapture?.(gesture.pointerId); } catch (_) {}
      gesture = null; geometry(); persist();
    }
    for (const [target, mode] of [[handle, "move"], [resizeHandle, "resize"]]) {
      target.addEventListener("pointerdown", event => startGesture(event, mode, target));
      target.addEventListener("pointermove", moveGesture);
      target.addEventListener("pointerup", () => endGesture());
      target.addEventListener("pointercancel", () => endGesture(true));
      target.addEventListener("keydown", event => {
        if (!["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
        event.preventDefault(); event.stopPropagation();
        const delta = event.shiftKey ? 40 : 10;
        const horizontal = ["ArrowLeft", "ArrowRight"].includes(event.key);
        const property = mode === "move" ? horizontal ? "x" : "y" : horizontal ? "width" : "height";
        rect[property] += ["ArrowLeft", "ArrowUp"].includes(event.key) ? -delta : delta;
        maximized = false; geometry(); persist();
      });
    }
    panel.addEventListener("keydown", event => {
      event.stopPropagation();
      if (event.key === "Escape" && !event.isComposing) {
        event.preventDefault();
        if (gesture) endGesture(true); else if (!minimized) minimize(); else hide();
      }
    });
    const resize = () => { geometry(); persist(); };
    win.addEventListener("resize", resize); win.visualViewport?.addEventListener("resize", resize);
    win.visualViewport?.addEventListener("scroll", resize);
    const focus = () => { if (opened || client.getState().active) void client.refresh(); };
    win.addEventListener("focus", focus);
    win.addEventListener("pagehide", () => { persist(); client.suspend(); });
    win.addEventListener("pageshow", event => { if (event.persisted) void client.resume(); });
    geometry(); client.setVisible(opened && !minimized); void client.contextChanged();
    return {open, contextChanged:() => client.contextChanged(), getState:client.getState};
  }
  return {mount, clampRect, STORAGE_KEY};
});
