(function(root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  if (root) root.SubstarAgentCards = api;
})(globalThis, function() {
  "use strict";
  const text = value => value == null ? "" : typeof value === "string" ? value : String(value);
  function revisionState(card, context) {
    if (card.project_id && card.project_id !== context.projectId) return "other-project";
    if (!context.revisionId) return "loading";
    if (!card.revision_id) return "unversioned";
    return card.revision_id === context.revisionId ? "current" : "stale";
  }
  function safeArtifactUrl(raw, context, base) {
    try {
      const origin = new URL(base), url = new URL(raw, origin);
      const pid = encodeURIComponent(context.projectId || "");
      if (!pid || !["http:", "https:"].includes(url.protocol) || url.origin !== origin.origin) return null;
      if (![`/api/projects/${pid}/`, `/api/agent/projects/${pid}/`].some(prefix => url.pathname.startsWith(prefix))) return null;
      return url.href;
    } catch (_) { return null; }
  }
  function time(value) {
    const seconds = Number(value);
    if (value == null || !Number.isFinite(seconds) || seconds < 0) return "—";
    const minutes = Math.floor(seconds / 60), remainder = seconds % 60;
    return `${String(minutes).padStart(2, "0")}:${remainder.toFixed(2).padStart(5, "0")}`;
  }
  function render(card, hooks) {
    const doc = hooks.document || document;
    const context = hooks.getContext();
    const state = revisionState(card, context);
    if (state === "other-project") return null;
    const el = (tag, className, value) => {
      const node = doc.createElement(tag);
      if (className) node.className = className;
      if (value != null) node.textContent = text(value);
      return node;
    };
    const node = el("article", "agent-result-card");
    node.dataset.cardId = text(card.id);
    node.dataset.revisionState = state;
    const heading = el("div", "agent-card-heading");
    heading.append(el("h3", "", card.title || ({review:"字幕审阅", changes:"修改记录", artifact:"生成文件", error:"任务问题"}[card.type] || "任务结果")));
    const badge = el("span", "agent-revision-badge", {
      current:"当前版本", stale:"旧版本结果", loading:"工程载入中", unversioned:"未标注版本"
    }[state]);
    if (card.revision_id) badge.title = text(card.revision_id);
    const labels = el("div", "agent-card-labels");
    if (["kept", "all"].includes(card.scope)) labels.append(el("span", "agent-revision-badge", card.scope === "kept" ? "保留内容" : "全部字幕"));
    labels.append(badge); heading.append(labels); node.append(heading);
    if (card.summary || card.body || card.message) node.append(el("p", "agent-card-summary", card.summary || card.body || card.message));
    if (state === "stale") {
      node.append(el("p", "agent-card-stale", "字幕已更新。这是当时的审阅快照；编号按旧版本显示，点击会按字幕 ID 定位当前字幕。"));
    }
    if (Array.isArray(card.rows) && ["review", "changes"].includes(card.type)) {
      if (!card.rows.length) node.append(el("p", "agent-muted", "此结果没有需要列出的字幕。"));
      else {
        const wrap = el("div", "agent-table-scroll");
        wrap.tabIndex = 0; wrap.setAttribute("role", "region"); wrap.setAttribute("aria-label", "字幕审阅表，可横向滚动");
        const table = el("table", "agent-review-table");
        const caption = el("caption", "agent-visually-hidden", `${card.title || "字幕审阅"}，${card.rows.length} 条结果`);
        const header = el("thead"), headerRow = el("tr");
        for (const value of ["编号 / 时间", "原文", "译文", "问题与建议"]) {
          const cell = el("th", "", value); cell.scope = "col"; headerRow.append(cell);
        }
        header.append(headerRow);
        const body = el("tbody");
        for (const row of card.rows) {
          if (!row || typeof row !== "object") continue;
          const tr = el("tr"), anchor = el("td", "agent-cue-anchor");
          const number = row.display_number == null ? "定位字幕" : `#${text(row.display_number)}`;
          const button = el("button", "agent-cue-link", number); button.type = "button";
          button.dataset.agentCueId = text(row.cue_id);
          const cue = row.cue_id && hooks.getCue?.(text(row.cue_id));
          button.disabled = !row.cue_id || state === "loading" || (hooks.getCue && !cue);
          button.title = !row.cue_id ? "结果未提供字幕 ID" : state === "loading" ? "等待工程载入"
            : !cue && hooks.getCue ? "此字幕已移除，请重新审阅" : "在字幕列表与播放器中定位";
          const projectId = context.projectId, cueId = text(row.cue_id);
          button.addEventListener("click", () => {
            if (hooks.getContext().projectId !== projectId) return;
            Promise.resolve(hooks.navigateCue(cueId, {projectId, revisionId:card.revision_id}))
              .catch(error => hooks.onError?.(error.message));
          });
          anchor.append(button, el("span", "agent-cue-time", `${time(row.start)} – ${time(row.end)}`));
          if (row.cue_id && hooks.getCue && !cue && state !== "loading") anchor.append(el("span", "agent-muted", "已移除"));
          if (cue?.state === "deleted") anchor.append(el("span", "agent-muted", "当前已隐藏"));
          tr.append(anchor, el("td", "agent-cell-text", row.source), el("td", "agent-cell-text", row.target));
          const detail = el("td", "agent-review-detail");
          const tags = el("div", "agent-review-tags");
          if (row.category) tags.append(el("span", "agent-category", row.category));
          const severities = {info:"提示", low:"轻微", medium:"需检查", high:"重点", warning:"需检查", error:"问题"};
          if (Object.hasOwn(severities, row.severity)) {
            const severity = el("span", "agent-severity", severities[row.severity]);
            severity.dataset.severity = row.severity; tags.append(severity);
          }
          detail.append(tags);
          if (row.issue) detail.append(el("p", "", row.issue));
          if (row.suggestion) detail.append(el("p", "agent-suggestion", `建议：${text(row.suggestion)}`));
          tr.append(detail); body.append(tr);
        }
        table.append(caption, header, body); wrap.append(table); node.append(wrap);
      }
    }
    if (card.type === "artifact") {
      const href = safeArtifactUrl(card.download_url || card.url, context, hooks.baseUrl || globalThis.location?.href);
      if (href) {
        const link = el("a", "agent-artifact-link", card.filename || "下载文件");
        link.href = href; link.download = ""; node.append(link);
      } else node.append(el("p", "agent-muted", "附件暂不可下载。"));
    }
    return node;
  }
  return {render, revisionState, safeArtifactUrl, time};
});
