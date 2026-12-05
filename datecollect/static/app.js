"use strict";

(() => {
  const ui = Object.fromEntries([...document.querySelectorAll("[id]")].map(el => [el.id, el]));
  const OUTCOMES = { success: "成功", failure: "失败", uncertain: "不确定" };
  const USAGES = { review: "待审阅", keep: "动作学习", analysis: "仅结果分析", exclude: "排除" };
  const QUALITIES = { review: "待审核", valid: "有效", invalid: "无效" };
  const ROLES = { normal: "常规", recovery: "调整恢复" };
  const ARMS = { left: "左臂", right: "右臂", both: "双臂" };
  const IDLE = "idle";
  const PALETTE = ["#2f9e77", "#7a5bd6", "#3b82c4", "#d9822b", "#c2456b", "#4aa3a8", "#b8a21d", "#9c6b3f", "#5c6f84", "#e05d5d"];
  const DEFAULTS_KEY = "datecollect.interval-defaults";
  const storedDefaults = (() => { try { return JSON.parse(localStorage.getItem(DEFAULTS_KEY)) || {}; } catch { return {}; } })();
  const state = {
    lane: "left", history: [], editPushed: false, drag: null, perturbStart: null,
    defaults: { outcome: "success", quality: "valid", usage: "keep", ...storedDefaults },
    projects: [], project: null, projectContext: 0, projectBusy: false, projectLoading: false,
    projectEditor: null, projectFormBaseline: "", projectsLoading: false, bindRows: [], bindContext: null,
    report: null, reportVersion: 0, taskGroups: new Map(), labelDefault: "",
    recordings: [], selected: new Set(), recording: null, dataset: null, doc: null,
    baseline: "", formBaseline: "", editingId: null, unit: "frame", uncertainSave: false,
    loading: false, saving: false, registering: false, listLoading: false,
    context: 0, contextAbort: null, previewAbort: null, previewBusy: false,
    previewCache: new Map(), tasks: { import: null, export: null, clean: null }, exportSnapshot: [], exportOwner: null,
    videos: [], tiles: [], mediaAbort: null, seekAbort: null, sampleAbort: null,
    frame: 0, targetFrame: 0, aligned: false, playing: false, starting: false,
    buffering: false, mediaFailed: false, jpegMode: false, seeking: false,
    playToken: 0, clockId: null, clockVideo: null, clockType: "", lastClockUI: 0,
    zoom: null, zoomFocus: null, inertElements: [],
  };
  const keyOf = r => JSON.stringify([String(r.dataset_id), r.episode_index]);
  const basePath = (r = state.recording) => `/api/datasets/${encodeURIComponent(r.dataset_id)}`;
  const episodePath = (r = state.recording) => `${basePath(r)}/episodes/${r.episode_index}`;
  const projectPath = (project = state.project) => `/api/projects/${encodeURIComponent(project.id)}`;
  const annotationPath = (r = state.recording, project = state.project) => `${projectPath(project)}/datasets/${encodeURIComponent(r.dataset_id)}/episodes/${r.episode_index}/annotations`;
  const selectionKey = rows => JSON.stringify(rows.map(keyOf).sort());
  const refs = rows => rows.map(({ dataset_id, episode_index }) => ({ dataset_id, episode_index }));
  const fps = () => state.recording?.fps || 1;
  const lastFrame = () => Math.max(0, (state.recording?.length || 1) - 1);
  const clampFrame = v => Math.min(lastFrame(), Math.max(0, Math.round(v)));
  const abortError = () => new DOMException("操作已取消", "AbortError");
  const checkAbort = signal => { if (signal?.aborted) throw abortError(); };
  function node(tag, text, className) {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = String(text);
    if (className) el.className = className;
    return el;
  }
  function detailText(detail) {
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) return detail.map(detailText).join("；");
    if (detail && typeof detail === "object") {
      if (detail.msg) return `${Array.isArray(detail.loc) ? detail.loc.join(" / ") + "：" : ""}${detailText(detail.msg)}`;
      return JSON.stringify(detail);
    }
    return detail == null ? "未知错误" : String(detail);
  }
  function notify(text, type = "info") {
    ui.notice.textContent = text;
    ui.notice.className = `notice ${type}`;
    ui.notice.setAttribute("role", type === "error" ? "alert" : "status");
  }
  function sameOrigin(raw) {
    if (typeof raw !== "string" || !raw.trim()) throw new Error("服务未提供有效链接。");
    const url = new URL(raw, location.href);
    if (!["http:", "https:"].includes(url.protocol) || url.origin !== location.origin || url.username || url.password) throw new Error("已阻止非同源链接，视频与下载必须由当前服务提供。");
    return url.href;
  }
  async function api(path, { method = "GET", body, signal } = {}) {
    checkAbort(signal);
    const controller = new AbortController();
    const abort = () => controller.abort();
    signal?.addEventListener("abort", abort, { once: true });
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; abort(); }, 60000);
    try {
      const response = await fetch(sameOrigin(path), {
        method, signal: controller.signal, cache: "no-store", credentials: "same-origin",
        headers: { Accept: "application/json", ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
        ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      });
      const text = await response.text();
      let data;
      try { data = text ? JSON.parse(text) : null; }
      catch { throw new Error(`服务返回非 JSON 响应（HTTP ${response.status}）。`); }
      if (!response.ok) {
        const error = new Error(`HTTP ${response.status}：${detailText(data?.detail ?? data?.error ?? response.statusText)}`);
        error.status = response.status;
        throw error;
      }
      return data;
    } catch (error) {
      if (timedOut) throw new Error("请求超时。写入可能已经完成，请先核对服务端，不要重复提交。");
      throw error;
    } finally { clearTimeout(timer); signal?.removeEventListener("abort", abort); }
  }
  function delay(ms, signal) {
    return new Promise((resolve, reject) => {
      checkAbort(signal);
      const done = () => { signal?.removeEventListener("abort", cancel); resolve(); };
      const timer = setTimeout(done, ms);
      const cancel = () => { clearTimeout(timer); signal?.removeEventListener("abort", cancel); reject(abortError()); };
      signal?.addEventListener("abort", cancel, { once: true });
    });
  }
  // Explicit task PUT whitelist; keep server identity/revision guards, never echo arbitrary fields.
  function payload(doc) {
    return { prompt_override: doc.prompt_override, split: doc.split, outcome: doc.outcome, reviewed: doc.reviewed,
      intervals: doc.intervals.map(({ id, start, end, label, outcome, usage, note, subtask_id, arm, attempt, role, quality, allow_failure_learning, perturbation }) =>
        // Sent only when set, so annotations saved before the field existed keep their canonical form.
        ({ id, start, end, label, outcome, usage, note, subtask_id, arm, attempt, role, quality, allow_failure_learning, ...(perturbation ? { perturbation } : {}) })) };
  }
  function canonical(doc) {
    const value = payload(doc);
    value.intervals.sort((a, b) => a.id.localeCompare(b.id));
    return JSON.stringify(value);
  }
  function normalizeDocument(raw, recording = state.recording) {
    if (!raw || raw.project_id !== state.project?.id || String(raw.dataset_id) !== String(recording.dataset_id) || raw.episode_index !== recording.episode_index || !Number.isSafeInteger(raw.revision) || raw.revision < 0 || !Number.isSafeInteger(raw.task_revision) || !Array.isArray(raw.intervals)) throw new Error("任务标注标识或 revision 无效；已阻止载入，避免覆盖标注。");
    if (raw.intervals.some(item => item.perturbation !== undefined && typeof item.perturbation !== "boolean")) throw new Error("分段扰动字段无效，不会自动改写。");
    const doc = { ...raw, prompt_override: raw.prompt_override ?? "", intervals: raw.intervals.map(item => ({ ...item, note: item.note ?? "", arm: item.arm ?? "both", perturbation: item.perturbation ?? false })) };
    if (doc.intervals.some(item => !Object.hasOwn(ARMS, item.arm))) throw new Error("分段手臂字段无效，不会自动改写。");
    if (typeof doc.prompt_override !== "string" || !["review", "train", "validation", "test"].includes(doc.split)) throw new Error("旧标注任务文本或 split 无效，不会自动替换。");
    const ids = new Set();
    if (!Object.hasOwn(OUTCOMES, doc.outcome) || typeof doc.reviewed !== "boolean") throw new Error("总任务结果或人工审核字段无效。");
    for (const item of doc.intervals) {
      if (!state.project.subtasks.some(s => s.id === item.subtask_id) || !Number.isSafeInteger(item.attempt) || item.attempt < 1 || !Object.hasOwn(ROLES, item.role) || !Object.hasOwn(QUALITIES, item.quality) || typeof item.allow_failure_learning !== "boolean") throw new Error("子任务、尝试次数、质量或失败学习字段无效，不会丢弃或自动改写。");
      if (typeof item.id !== "string" || !item.id || ids.has(item.id) || !Number.isSafeInteger(item.start) || !Number.isSafeInteger(item.end) || item.start < 0 || item.end < item.start || item.end >= recording.length || typeof item.label !== "string" || !item.label.trim() || typeof item.note !== "string" || !Object.hasOwn(OUTCOMES, item.outcome) || !Object.hasOwn(USAGES, item.usage)) throw new Error("旧标注含重复 ID、越界区间或未知字段值；不会静默清空或覆盖。");
      ids.add(item.id);
    }
    return doc;
  }
  function boundaryFrame(id) {
    const value = ui[id].value === "" ? NaN : ui[id].valueAsNumber;
    return state.unit === "time" ? Math.round(value * fps()) : value;
  }
  function formValue() {
    return { start: boundaryFrame("interval-start"), end: boundaryFrame("interval-end"), label: ui["interval-label"].value, outcome: ui["interval-outcome"].value, usage: ui["interval-usage"].value, note: ui["interval-note"].value,
      subtask_id: ui["interval-subtask"].value, arm: ui["interval-arm"].value, attempt: ui["interval-attempt"].valueAsNumber, role: ui["interval-role"].value,
      quality: ui["interval-quality"].value, allow_failure_learning: ui["interval-failure-learning"].checked, perturbation: ui["interval-perturbation"].checked };
  }
  const perturbationInvalid = value => value.perturbation && (!["exclude", "analysis"].includes(value.usage) || value.allow_failure_learning);
  const formDirty = () => Boolean(state.doc && JSON.stringify(formValue()) !== state.formBaseline);
  const docDirty = () => Boolean(state.doc && canonical(state.doc) !== state.baseline);
  const isDirty = () => docDirty() || formDirty() || state.uncertainSave;
  const canEdit = () => Boolean(state.doc && !state.loading && !state.saving && !state.uncertainSave);
  const selectedRecordings = () => state.recordings.filter(r => state.selected.has(keyOf(r)));
  const currentClockFrame = () => clampFrame((state.videos[0]?.currentTime ?? state.frame / fps()) * fps());
  function renderPassport(dirty) {
    if (!ui.passport.open) return;
    const doc = state.doc, rec = state.recording;
    const loaded = doc && rec && !state.loading && doc.project_id === state.project?.id &&
      String(doc.dataset_id) === String(rec.dataset_id) && doc.episode_index === rec.episode_index;
    ui["pass-project"].textContent = state.project?.id ?? "—";
    ui["pass-source"].textContent = loaded ? `${rec.dataset_id} / ${rec.episode_index}` : "—";
    ui["pass-version"].textContent = loaded ? `r${doc.revision} / ${doc.split}${dirty ? "（草稿）" : ""}` : "—";
    ui["pass-review"].textContent = !loaded ? "尚未载入" : state.uncertainSave ? "保存结果待核对" : state.saving ? "正在核验" : dirty ? "有未保存修改" : doc.reviewed ? "已人工审核" : "未人工审核";
  }
  ui.passport.addEventListener("toggle", () => renderPassport(isDirty()));
  function controls() {
    const ready = canEdit(), dirty = isDirty();
    renderPassport(dirty);
    const media = Boolean(state.recording?.length && (state.videos.length || state.jpegMode));
    ui["episode-fields"].disabled = !ready;
    ui["interval-fields"].disabled = !ready || !state.recording?.length;
    ui["save-button"].disabled = !ready || !dirty;
    ui["save-button"].textContent = state.saving ? "保存核验中…" : docDirty() ? "保存标注 · 未保存" : "保存标注";
    ui["reload-button"].disabled = !state.recording || state.loading || state.saving;
    ui["dirty-status"].textContent = state.saving ? "核验中" : state.uncertainSave ? "需重新载入" : dirty ? "未保存" : state.doc ? "已保存" : "未载入";
    ui["dirty-status"].className = `badge ${dirty ? "dirty" : state.doc ? "saved" : ""}`;
    ui["save-hint"].textContent = state.uncertainSave ? "冲突或写入结果不确定。本地草稿保留，请重新载入核对。" : formDirty() ? "表单尚未应用：请先添加 / 更新分段，再保存。" : docDirty() ? "分段已在草稿中，点击保存后才能导出。" : "添加、编辑、删除后需保存。";
    ui["revision-badge"].textContent = `revision ${state.doc?.revision ?? "—"}`;
    ui["transport-fields"].disabled = !media || state.loading;
    ui["play-button"].disabled = state.jpegMode || state.mediaFailed || state.seeking || state.buffering || !state.videos.length;
    ui["play-button"].textContent = state.playing || state.starting ? "暂停" : state.buffering ? "缓冲中…" : "播放 / 继续";
    ui["play-button"].setAttribute("aria-pressed", String(state.playing || state.starting));
    ui["prev-button"].disabled = !media || state.targetFrame <= 0;
    ui["next-button"].disabled = !media || state.targetFrame >= lastFrame();
    const markable = ready && state.aligned && !state.seeking && !state.buffering && !state.starting;
    ui["mark-start"].disabled = ui["mark-end"].disabled = !markable;
    ui["load-sample"].disabled = !markable || state.playing;
    ui["retry-preview"].disabled = !state.recording?.length || !state.dataset || state.loading || state.previewBusy;
    ui["jpeg-fallback"].disabled = !state.dataset?.cameras?.length || state.loading || state.playing || state.starting;
    ui["interval-list"].querySelectorAll("button").forEach(button => { button.disabled = !ready; });
    ui["selection-count"].textContent = `已选 ${state.selected.size} 条录像`;
    ui["open-export"].disabled = !state.project || state.saving || state.loading || state.projectBusy || state.projectLoading;
    ui["open-clean"].disabled = !state.project || state.saving || state.loading || state.projectBusy || state.projectLoading;
    ui["export-gate"].textContent = dirty ? "当前草稿未保存，暂不能清理 / 导出。" : "完整归档允许零标签；审核训练须先清理。";
    ui["select-all"].checked = state.recordings.length > 0 && state.selected.size === state.recordings.length;
    ui["select-all"].indeterminate = state.selected.size > 0 && state.selected.size < state.recordings.length;
    ui["select-all"].disabled = !state.recordings.length;
    ui["refresh-recordings"].disabled = !state.project || state.listLoading || state.projectLoading;
    ui["import-fields"].disabled = !state.project || Boolean(state.tasks.import?.active);
    ui["register-fields"].disabled = state.registering;
    ui["export-fields"].disabled = Boolean(state.tasks.export?.active) || (!state.exportOwner && Boolean(state.tasks.export));
    ui["show-export-task"].hidden = !state.tasks.export;
    ui["project-select"].disabled = state.projectBusy || state.saving || state.projectLoading;
    ui["create-project"].disabled = state.projectBusy || state.saving || state.projectLoading;
    ui["refresh-projects"].disabled = state.projectsLoading || state.projectBusy || state.projectLoading || state.saving;
    ui["edit-project"].disabled = !state.project || state.projectBusy || state.saving || state.loading || state.projectLoading;
    ui["open-import"].disabled = ui["open-bind"].disabled = ui["open-autolabel"].disabled = !state.project || state.projectBusy || state.saving || state.projectLoading;
    ui["project-fields"].disabled = ui["bind-fields"].disabled = state.projectBusy;
    ui["clean-fields"].disabled = !state.project || dirty || !state.selected.size || Boolean(state.tasks.clean?.active) || state.loading;
    ui["clean-status"].textContent = state.report ? `保留 ${state.report.eligible_frames} / ${state.report.total_frames} 帧 · ${state.report.can_export ? "可训练导出" : "不可训练导出"}` : "尚无有效清理报告 · 更改后须重新清理";
    ui["camera-grid"].classList.toggle("aligning", state.seeking);
    renderChecklist();
  }
  function setBoundary(id, frame) { ui[id].value = state.unit === "frame" ? String(frame) : (frame / fps()).toFixed(8); }
  function boundaryLimits() {
    for (const id of ["interval-start", "interval-end"]) {
      ui[id].step = state.unit === "frame" ? "1" : "any";
      ui[id].max = state.unit === "frame" ? String(lastFrame()) : String(lastFrame() / fps() + 1e-8);
    }
  }
  function rangeSummary() {
    const start = boundaryFrame("interval-start"), end = boundaryFrame("interval-end");
    const valid = Number.isSafeInteger(start) && Number.isSafeInteger(end) && start >= 0 && end >= start && end <= lastFrame();
    ui["range-summary"].textContent = valid ? `帧 ${start} — ${end} · ${end - start + 1} 帧（含两端）${state.unit === "time" ? " · 秒数取最近帧" : ""}` : "请输入有效起止位置，终点不能小于起点。";
  }
  function resetForm() {
    state.editingId = null;
    setBoundary("interval-start", state.frame); setBoundary("interval-end", state.frame);
    ui["interval-note"].value = "";
    ui["interval-subtask"].value = state.project?.subtasks[0]?.id || "";
    state.labelDefault = state.project?.subtasks[0]?.label || "";
    ui["interval-label"].value = state.labelDefault;
    ui["interval-attempt"].value = "1"; ui["interval-role"].value = "normal";
    ui["interval-failure-learning"].checked = false;
    ui["interval-perturbation"].checked = false;
    ui["interval-arm"].value = state.lane;
    showCriterion();
    ui["interval-outcome"].value = state.defaults.outcome;
    ui["interval-quality"].value = state.defaults.quality;
    ui["interval-usage"].value = state.defaults.usage;
    state.formBaseline = JSON.stringify(formValue());
    ui["interval-heading"].textContent = "分段标注";
    ui["apply-interval-button"].textContent = "按起止帧添加分段";
    ui["cancel-edit-button"].textContent = "清空";
    rangeSummary();
  }
  const laneItems = lane => (state.doc?.intervals || []).filter(item => item.arm === lane || item.arm === "both");
  // Perturbation gaps overlay the phase lanes; cutting and edge dragging only consider phases.
  const phaseItems = lane => laneItems(lane).filter(item => !item.perturbation);
  const subtaskOf = id => state.project?.subtasks.find(s => s.id === id);
  const subtaskColor = id => {
    const index = state.project?.subtasks.findIndex(s => s.id === id) ?? -1;
    return id === IDLE ? "#a7b2bd" : PALETTE[Math.max(0, index) % PALETTE.length];
  };
  const trainable = item => item.usage === "keep" && item.quality === "valid" && (item.outcome === "success" ||
    (item.outcome === "failure" && item.allow_failure_learning && item.role === "recovery" && Boolean(item.note.trim())));
  function pushHistory() {
    if (!state.doc) return;
    const snapshot = JSON.stringify(state.doc.intervals);
    if (state.history.at(-1) !== snapshot) state.history.push(snapshot);
    if (state.history.length > 80) state.history.shift();
  }
  function changed(message, type = "warning") {
    clearApproval(); invalidateReport(); renderIntervals();
    if (message) notify(message, type);
  }
  function undo() {
    if (!canEdit() || !state.history.length) { notify("没有可撤销的修改。", "info"); return; }
    state.doc.intervals = JSON.parse(state.history.pop());
    resetForm(); changed("已撤销上一步，请检查后保存。");
  }
  function setLane(lane) {
    if (!Object.hasOwn(ARMS, lane) || lane === "both") return;
    state.lane = lane;
    if (!state.editingId) { ui["interval-arm"].value = lane; state.formBaseline = JSON.stringify(formValue()); }
    renderTimeline();
  }
  function splitBoth(item) {
    // A shared segment stays shared until one arm is cut differently.
    const index = state.doc.intervals.indexOf(item);
    const left = { ...item, arm: "left" }, right = { ...item, id: crypto.randomUUID(), arm: "right" };
    state.doc.intervals.splice(index, 1, left, right);
    return { left, right };
  }
  function cutAt(lane, subtask, frame) {
    if (!canEdit() || !state.recording?.length || !subtask) return;
    pushHistory();
    const items = phaseItems(lane).filter(item => item.start <= frame && frame <= item.end).sort((a, b) => b.start - a.start);
    let cover = items[0];
    if (cover?.arm === "both") cover = splitBoth(cover)[lane];
    let target;
    if (cover && cover.start === frame) {
      Object.assign(cover, { subtask_id: subtask.id, label: subtask.label, role: subtask.id === "recovery" ? "recovery" : cover.role });
      target = cover;
    } else {
      const later = phaseItems(lane).filter(item => item.start > frame).sort((a, b) => a.start - b.start)[0];
      const end = cover ? cover.end : later ? later.start - 1 : lastFrame();
      target = { id: crypto.randomUUID(), start: frame, end, label: subtask.label, subtask_id: subtask.id, arm: lane,
        outcome: state.defaults.outcome, quality: state.defaults.quality, usage: state.defaults.usage, note: "",
        attempt: cover?.attempt ?? 1, role: subtask.id === "recovery" ? "recovery" : "normal", allow_failure_learning: false, perturbation: false };
      if (cover) cover.end = frame - 1;
      state.doc.intervals.push(target);
    }
    changed(`${ARMS[lane]}：从帧 ${frame} 开始「${subtask.label}」。可继续播放并按下一个数字键。`, "success");
    selectInterval(target.id, false);
  }
  function markPerturbation(frame) {
    if (!canEdit() || !state.recording?.length) return;
    if (state.perturbStart === null) {
      state.perturbStart = frame;
      notify(`扰动空档起点：帧 ${frame}（目标开始被移动）。播放到操作员开始改道时再按 P；Esc 取消。`, "info");
      renderTimeline();
      return;
    }
    const start = Math.min(state.perturbStart, frame), end = Math.max(state.perturbStart, frame);
    state.perturbStart = null;
    pushHistory();
    const cover = phaseItems(state.lane).find(item => item.start <= start && start <= item.end);
    const subtask = subtaskOf(cover?.subtask_id) || state.project.subtasks.find(s => s.id !== IDLE) || state.project.subtasks[0];
    const gap = { id: crypto.randomUUID(), start, end, label: "扰动空档", subtask_id: subtask.id, arm: "both",
      outcome: "success", quality: "valid", usage: "exclude", note: "扰动：目标被移动，操作员尚未改道",
      attempt: cover?.attempt ?? 1, role: "normal", allow_failure_learning: false, perturbation: true };
    state.doc.intervals.push(gap);
    changed(`已标扰动空档：帧 ${start}–${end}。这段不进训练，导出时从这里切开；改道后的阶段继续沿用原子任务。`, "success");
    selectInterval(gap.id, false);
  }
  function cancelPerturbation() {
    state.perturbStart = null;
    notify("已取消扰动空档标记。", "info");
    renderTimeline();
  }
  function deleteSelected() {
    if (!canEdit() || !state.editingId) return;
    pushHistory();
    state.doc.intervals = state.doc.intervals.filter(item => item.id !== state.editingId);
    resetForm(); changed("已删除选中分段，该时段视为空闲。可按 Ctrl+Z 撤销。");
  }
  function renderRecordings() {
    ui["recording-count"].textContent = state.recordings.length;
    ui["recording-list"].replaceChildren();
    if (!state.recordings.length) ui["recording-list"].append(node("p", state.project ? "任务暂无录像。导入 MCAP 或显式加入已注册录像。" : "先创建或选择训练任务。", "empty"));
    for (const recording of state.recordings) {
      const key = keyOf(recording), active = state.recording && keyOf(state.recording) === key;
      const row = node("div", undefined, `recording-row${active ? " active" : ""}`);
      const checkbox = node("input"); checkbox.type = "checkbox"; checkbox.checked = state.selected.has(key);
      checkbox.setAttribute("aria-label", `参与清理和导出：${recording.name}，录像 ${recording.episode_index}`);
      checkbox.addEventListener("change", () => { checkbox.checked ? state.selected.add(key) : state.selected.delete(key); invalidateReport(); controls(); });
      const button = node("button", undefined, "recording-select"); button.type = "button";
      button.setAttribute("aria-current", active ? "true" : "false");
      button.append(node("strong", recording.name), node("small", `录像 ${recording.episode_index} · ${recording.length} 帧 · ${recording.annotation_count} 段`), node("small", `${OUTCOMES[recording.outcome] || "不确定"} · ${recording.reviewed ? "已人工审核" : "未审核"} · ${recording.split || "review"}`));
      button.addEventListener("click", () => { void selectRecording(recording); });
      row.append(checkbox, button); ui["recording-list"].append(row);
    }
    controls();
  }
  async function refreshRecordings() {
    if (state.listLoading || !state.project) return;
    const project = state.project, scope = state.projectContext;
    state.listLoading = true; controls();
    try {
      const rows = await api(`${projectPath(project)}/recordings`);
      if (scope !== state.projectContext) return;
      if (!Array.isArray(rows)) throw new Error("录像列表格式不正确。");
      const unique = new Map();
      for (const r of rows) {
        if (r.dataset_id == null || !Number.isSafeInteger(r.episode_index) || r.episode_index < 0 || !Number.isSafeInteger(r.length) || r.length < 0 || !Number.isFinite(r.fps) || r.fps <= 0 || !Number.isSafeInteger(r.annotation_count) || r.annotation_count < 0) throw new Error("录像列表含无效索引、帧率或标注计数。");
        unique.set(keyOf(r), { ...r, dataset_id: String(r.dataset_id) });
      }
      if (JSON.stringify(state.recordings) !== JSON.stringify([...unique.values()])) invalidateReport();
      state.recordings = [...unique.values()];
      state.selected = new Set([...state.selected].filter(key => unique.has(key)));
      renderRecordings();
    } catch (error) {
      if (scope !== state.projectContext) return;
      notify(`读取录像库失败：${error.message} 请点击刷新重试。`, "error");
      if (!state.recordings.length) ui["recording-list"].replaceChildren(node("p", "录像库读取失败，请刷新重试。", "empty"));
    } finally { if (scope === state.projectContext) { state.listLoading = false; controls(); } }
  }
  function renderIntervals() {
    ui["interval-list"].replaceChildren();
    const intervals = state.doc?.intervals || [];
    ui["interval-count"].textContent = intervals.length;
    if (!intervals.length) ui["interval-list"].append(node("p", "暂无分段。播放视频，在每个阶段开始时按对应数字键。", "empty"));
    for (const item of [...intervals].sort((a, b) => a.start - b.start || a.arm.localeCompare(b.arm))) {
      const row = node("div", undefined, `interval-row${item.id === state.editingId ? " editing" : ""}${trainable(item) ? "" : " blocked"}`);
      const subtask = subtaskOf(item.subtask_id);
      row.style.setProperty("--seg", subtaskColor(item.subtask_id));
      const title = node("button", undefined, "interval-title"); title.type = "button";
      title.append(node("span", ARMS[item.arm], `arm-tag arm-${item.arm}`), node("strong", item.label), node("small", subtask?.label_en || ""));
      title.addEventListener("click", () => { selectInterval(item.id); void seekFrame(item.start); });
      row.append(title, node("p", `${item.start} — ${item.end} 帧 · ${item.perturbation ? "扰动空档 · " : ""}${OUTCOMES[item.outcome]} · ${QUALITIES[item.quality]} · ${USAGES[item.usage]}${item.attempt > 1 ? ` · 第 ${item.attempt} 次尝试` : ""}${item.role === "recovery" ? " · 调整恢复" : ""}`));
      if (item.note) row.append(node("p", item.note));
      const remove = node("button", "删除", "text-button danger"); remove.type = "button";
      remove.addEventListener("click", () => deleteInterval(item.id));
      row.append(remove); ui["interval-list"].append(row);
    }
    renderTimeline();
    controls();
  }
  function selectInterval(id, followLane = true) {
    if (!canEdit()) return;
    const item = state.doc.intervals.find(entry => entry.id === id);
    if (!item) return;
    state.editingId = id; state.editPushed = false;
    if (followLane && item.arm !== "both") state.lane = item.arm;
    setBoundary("interval-start", item.start); setBoundary("interval-end", item.end);
    for (const field of ["label", "outcome", "usage", "note", "arm"]) ui[`interval-${field}`].value = item[field];
    for (const field of ["attempt", "role", "quality"]) ui[`interval-${field}`].value = item[field];
    ui["interval-subtask"].value = item.subtask_id;
    ui["interval-failure-learning"].checked = item.allow_failure_learning;
    ui["interval-perturbation"].checked = Boolean(item.perturbation);
    // Follow subtask renames only while the label is still the subtask's own name.
    state.labelDefault = item.label === subtaskOf(item.subtask_id)?.label ? item.label : null;
    ui["interval-more"].open = item.role === "recovery" || item.outcome === "failure" || Boolean(item.note) || item.attempt > 1 || Boolean(item.perturbation);
    showCriterion();
    state.formBaseline = JSON.stringify(formValue());
    ui["interval-heading"].textContent = `编辑分段 · ${ARMS[item.arm]}`;
    ui["apply-interval-button"].textContent = "完成（Esc）";
    ui["cancel-edit-button"].textContent = "删除此段";
    rangeSummary(); renderIntervals();
  }
  const editInterval = selectInterval;
  function liveApply() {
    if (!state.editingId || !canEdit()) return;
    const value = formValue(); value.label = value.label.trim();
    const index = state.doc.intervals.findIndex(item => item.id === state.editingId);
    if (index < 0) return;
    const invalid = !value.label || !state.project.subtasks.some(s => s.id === value.subtask_id) || !Number.isSafeInteger(value.attempt) || value.attempt < 1
      || !Number.isSafeInteger(value.start) || !Number.isSafeInteger(value.end) || value.start < 0 || value.end < value.start || value.end > lastFrame()
      || (value.allow_failure_learning && (value.role !== "recovery" || !value.note.trim())) || perturbationInvalid(value);
    if (invalid) { ui["save-hint"].textContent = "当前输入无效（起止帧、标签、失败授权，或扰动空档未设为排除 / 仅分析），修正后自动生效。"; return; }
    const before = JSON.stringify(state.doc.intervals[index]), next = { ...state.doc.intervals[index], ...value };
    if (JSON.stringify(next) === before) return;
    if (!state.editPushed) { pushHistory(); state.editPushed = true; }
    state.doc.intervals[index] = next;
    state.formBaseline = JSON.stringify(formValue());
    ui["interval-heading"].textContent = `编辑分段 · ${ARMS[next.arm]}`;
    changed();
  }
  function deleteInterval(id) {
    if (!canEdit()) return;
    pushHistory();
    state.doc.intervals = state.doc.intervals.filter(entry => entry.id !== id);
    if (state.editingId === id) resetForm();
    changed("已删除分段，该时段视为空闲。可按 Ctrl+Z 撤销。");
  }
  function applyInterval(event) {
    event.preventDefault();
    if (state.editingId) { resetForm(); renderIntervals(); return; }
    if (!canEdit() || !ui["interval-form"].reportValidity()) return;
    const value = formValue(); value.label = value.label.trim();
    if (!state.project.subtasks.some(s => s.id === value.subtask_id) || !Number.isSafeInteger(value.attempt) || value.attempt < 1) { notify("请选择当前任务的子任务，并填写正整数尝试次数。", "warning"); return; }
    if (value.allow_failure_learning && (value.role !== "recovery" || !value.note.trim())) { notify("失败学习授权必须指定调整恢复 recovery，并填写非空说明。", "warning"); return; }
    if (perturbationInvalid(value)) { notify("扰动空档只能标为排除或仅分析，不能参与动作学习。", "warning"); return; }
    if (!value.label || !Number.isSafeInteger(value.start) || !Number.isSafeInteger(value.end) || value.start < 0 || value.end < value.start || value.end > lastFrame()) { notify("请填写阶段文本和有效闭区间；时间按最近帧取整。", "warning"); return; }
    pushHistory();
    state.doc.intervals.push({ id: crypto.randomUUID(), ...value });
    const overlap = !value.perturbation && phaseItems(value.arm).some(item => item.start <= value.end && value.start <= item.end && item !== state.doc.intervals.at(-1));
    resetForm();
    changed(overlap ? "已添加，但与同一手臂已有分段重叠：重叠帧的子任务会记为无效，请拖动边缘调整。" : "分段已添加到草稿，请核对后保存。");
  }
  function renderTimeline() {
    const length = state.recording?.length || 0;
    for (const button of document.querySelectorAll(".lane-button")) button.classList.toggle("active", button.dataset.lane === state.lane);
    ui["timeline-lane"].textContent = `当前：${ARMS[state.lane]} · 数字键作用于该手臂`;
    for (const lane of ["left", "right"]) {
      const track = ui[`lane-${lane}`]; track.replaceChildren();
      track.classList.toggle("active", lane === state.lane);
      if (!length) continue;
      for (const item of [...phaseItems(lane), ...laneItems(lane).filter(entry => entry.perturbation)]) {
        const block = node("div", undefined, `segment${item.id === state.editingId ? " selected" : ""}${trainable(item) ? "" : " blocked"}${item.subtask_id === IDLE ? " idle" : ""}${item.arm === "both" ? " shared" : ""}${item.perturbation ? " perturbation" : ""}`);
        block.style.left = `${(item.start / length) * 100}%`;
        block.style.width = `${((item.end - item.start + 1) / length) * 100}%`;
        block.style.setProperty("--seg", subtaskColor(item.subtask_id));
        block.title = `${ARMS[item.arm]} · ${item.label} · ${item.start}–${item.end} 帧 · ${OUTCOMES[item.outcome]} / ${QUALITIES[item.quality]} / ${USAGES[item.usage]}`;
        block.dataset.id = item.id;
        block.append(node("span", item.label, "segment-label"));
        for (const edge of ["start", "end"]) {
          const handle = node("span", undefined, `segment-handle handle-${edge}`); handle.dataset.edge = edge; block.append(handle);
        }
        track.append(block);
      }
      if (state.perturbStart !== null) {
        const marker = node("div", undefined, "perturb-marker");
        marker.style.left = `${((state.perturbStart + 0.5) / length) * 100}%`;
        marker.title = `扰动空档起点：帧 ${state.perturbStart}`;
        track.append(marker);
      }
    }
    const ruler = ui["timeline-ruler"]; ruler.replaceChildren();
    if (length) {
      const seconds = length / fps(), step = [1, 2, 5, 10, 15, 30, 60].find(s => seconds / s <= 8) || 120;
      for (let t = 0; t <= seconds; t += step) {
        const tick = node("span", t < 60 ? `${t}s` : `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`);
        tick.style.left = `${(t * fps() / length) * 100}%`; ruler.append(tick);
      }
    }
    updatePlayhead();
  }
  function updatePlayhead() {
    const length = state.recording?.length || 0;
    ui.playhead.hidden = !length;
    if (length) ui.playhead.style.left = `${((state.frame + 0.5) / length) * 100}%`;
  }
  function frameAt(event) {
    const rect = ui["timeline-tracks"].getBoundingClientRect();
    return clampFrame(Math.floor(((event.clientX - rect.left) / rect.width) * (state.recording?.length || 1)));
  }
  function startDrag(event) {
    const handle = event.target.closest(".segment-handle"), block = event.target.closest(".segment");
    const track = event.target.closest(".lane-track");
    if (!track || !state.recording?.length) return;
    event.preventDefault();
    const frame = frameAt(event), lane = track.dataset.lane;
    if (!handle) {
      setLane(lane);
      if (block) selectInterval(block.dataset.id);
      void seekFrame(frame);
      return;
    }
    if (!canEdit()) return;
    const item = state.doc.intervals.find(entry => entry.id === block.dataset.id);
    if (!item) return;
    pushHistory();
    const edge = handle.dataset.edge, others = item.perturbation ? [] : phaseItems(lane).filter(entry => entry !== item);
    const neighbor = others.find(entry => edge === "start" ? entry.end === item.start - 1 : entry.start === item.end + 1);
    let min, max;
    if (edge === "start") {
      const before = others.filter(entry => entry.end < item.start).sort((a, b) => b.end - a.end)[0];
      min = neighbor ? neighbor.start + 1 : before ? before.end + 1 : 0; max = item.end;
    } else {
      const after = others.filter(entry => entry.start > item.end).sort((a, b) => a.start - b.start)[0];
      min = item.start; max = neighbor ? neighbor.end - 1 : after ? after.start - 1 : lastFrame();
    }
    state.drag = { item, edge, neighbor, min, max, frame: edge === "start" ? item.start : item.end };
    selectInterval(item.id);
    try { ui["timeline-tracks"].setPointerCapture(event.pointerId); } catch { /* Synthetic or lost pointer: moves still arrive on the track. */ }
  }
  function moveDrag(event) {
    const drag = state.drag; if (!drag) return;
    const frame = Math.min(drag.max, Math.max(drag.min, frameAt(event)));
    if (frame === drag.frame) return;
    drag.frame = frame;
    if (drag.edge === "start") { drag.item.start = frame; if (drag.neighbor) drag.neighbor.end = frame - 1; }
    else { drag.item.end = frame; if (drag.neighbor) drag.neighbor.start = frame + 1; }
    setBoundary("interval-start", drag.item.start); setBoundary("interval-end", drag.item.end); rangeSummary();
    state.frame = frame; renderTimeline();
  }
  function endDrag() {
    const drag = state.drag; if (!drag) return;
    state.drag = null;
    state.formBaseline = JSON.stringify(formValue());
    changed(`边界移到帧 ${drag.frame}${drag.neighbor ? "，相邻分段同步调整" : ""}。`);
    void seekFrame(drag.frame);
  }
  function renderHotkeys() {
    const subtasks = state.project?.subtasks || [];
    ui["hotkey-bar"].replaceChildren(...subtasks.slice(0, 9).map((subtask, index) => {
      const button = node("button", undefined, "hotkey"); button.type = "button";
      button.style.setProperty("--seg", subtaskColor(subtask.id));
      button.title = subtask.criterion || "";
      button.append(node("kbd", index + 1), node("span", subtask.label), node("small", subtask.label_en || ""));
      button.addEventListener("click", () => cutAt(state.lane, subtask, state.playing ? currentClockFrame() : state.frame));
      return button;
    }));
  }
  function renderChecklist() {
    const doc = state.doc;
    const items = doc ? [
      [doc.intervals.some(item => item.subtask_id !== IDLE && trainable(item)), "至少一段有效的动作分段（有效 + 动作学习 + 成功）"],
      [doc.outcome !== "uncertain", "整条录像结果已选择（成功 / 失败）"],
      [["train", "validation", "test"].includes(doc.split), "数据划分已选择（训练 / 验证 / 测试）"],
      [doc.reviewed, "已勾选人工确认"],
      [!docDirty(), "已保存"],
    ] : [];
    ui["train-checklist"].replaceChildren(...items.map(([ok, text]) => node("li", text, ok ? "ok" : "")));
  }
  async function saveAnnotations() {
    if (!canEdit() || !isDirty()) return;
    if (formDirty()) { notify("请先添加 / 更新分段，或取消表单修改，再保存。", "warning"); return; }
    if (!docDirty()) return;
    const recording = state.recording, project = state.project, revision = state.doc.revision, snapshot = payload(state.doc), context = state.context;
    const guards = Object.fromEntries(["project_id", "dataset_id", "episode_index", "dataset_signature", "task_revision", "updated_at"].filter(key => Object.hasOwn(state.doc, key)).map(key => [key, state.doc[key]]));
    invalidateReport();
    let returned = false;
    state.saving = state.uncertainSave = true; controls();
    try {
      const saved = normalizeDocument(await api(annotationPath(recording, project), { method: "PUT", body: { revision, ...guards, ...snapshot } }), recording);
      returned = true;
      const verified = normalizeDocument(await api(annotationPath(recording, project)), recording);
      if (context !== state.context) return;
      if (saved.revision <= revision || saved.revision !== verified.revision || canonical(saved) !== canonical(snapshot) || canonical(verified) !== canonical(snapshot)) throw new Error("保存后的版本或内容与草稿不一致，可能有其他客户端修改。");
      state.doc = verified; state.baseline = canonical(verified); state.uncertainSave = false;
      const entry = state.recordings.find(r => keyOf(r) === keyOf(recording));
      if (entry) { entry.annotation_count = verified.intervals.length; entry.revision = verified.revision; entry.outcome = verified.outcome; entry.reviewed = verified.reviewed; entry.split = verified.split; entry.prompt = verified.prompt_override || state.project.prompt; }
      renderRecordings(); notify(`标注已保存并核验 · ${verified.intervals.length} 个分段。`, "success");
    } catch (error) {
      if (!returned && error.status >= 400 && error.status < 500 && ![408, 409, 412].includes(error.status)) state.uncertainSave = false;
      notify(`保存失败：${error.message} 本地草稿保留。${state.uncertainSave ? "请点击「重新载入」核对；不会自动覆盖或重试。" : "请修正后再保存。"}`, "error");
    } finally { state.saving = false; controls(); }
  }
  function stopTaskWatcher(kind) {
    const task = state.tasks[kind]; task?.controller?.abort();
    if (task) task.controller = null;
    if (task?.active && task.id) ui[`resume-${kind}`].hidden = false;
  }
  async function selectRecording(recording, force = false) {
    if (!state.project || state.projectLoading || state.projectBusy || state.saving || (!force && state.recording && keyOf(recording) === keyOf(state.recording))) return;
    if (isDirty() && !confirm("有未保存草稿、未应用表单或未核验写入。继续会丢弃本地修改并载入服务端标注，是否继续？")) return;
    if (force) invalidateReport();
    state.contextAbort?.abort(); state.previewAbort?.abort(); disposeMedia();
    const context = ++state.context, controller = new AbortController();
    state.contextAbort = controller; state.recording = { ...recording }; state.dataset = state.doc = null; state.perturbStart = null;
    ui.workspace.classList.add("has-recording");
    state.uncertainSave = false; state.frame = state.targetFrame = 0; state.loading = true; state.previewBusy = false; state.history = [];
    ui["preview-progress"].hidden = true;
    ui["recording-title"].textContent = recording.name;
    ui["recording-profile"].textContent = "录像审阅";
    ui["recording-meta"].textContent = `${recording.length} 帧 · ${recording.fps} fps · 录像 ${recording.episode_index}`;
    ui["task-text"].textContent = recording.prompt || "未提供全任务文本，可在高级设置中补充。";
    ui["prompt-override"].value = ""; ui["episode-split"].value = "review";
    ui["episode-outcome"].value = "uncertain"; ui["episode-reviewed"].checked = false;
    ui["sample-content"].textContent = "按需读取，不影响播放。"; ui["dataset-detail"].textContent = "正在读取…";
    ui["frame-badge"].textContent = "帧 —"; ui["frame-status"].textContent = "正在载入录像与旧标注…";
    ui["frame-range"].textContent = "— 帧"; ui["time-label"].textContent = "00:00.000 / 00:00.000";
    for (const id of ["frame-slider", "frame-number"]) { ui[id].max = String(lastFrame()); ui[id].value = "0"; }
    boundaryLimits(); resetForm(); renderIntervals(); renderRecordings(); emptyCameras();
    try {
      const [dataset, raw] = await Promise.all([api(basePath(recording), { signal: controller.signal }), api(annotationPath(recording), { signal: controller.signal })]);
      if (context !== state.context) return;
      if (!dataset || !Array.isArray(dataset.cameras) || !dataset.cameras.every(camera => typeof camera === "string") || !Array.isArray(dataset.episodes)) throw new Error("数据集 summary 格式无效。");
      state.dataset = dataset; state.doc = normalizeDocument(raw, recording); state.baseline = canonical(state.doc);
      if (recording.revision !== state.doc.revision) invalidateReport();
      ui["recording-profile"].textContent = `${dataset.cameras.length} 路相机 · 状态 ${dataset.state_dim}D / 动作 ${dataset.action_dim}D`;
      ui["prompt-override"].value = state.doc.prompt_override; ui["episode-split"].value = state.doc.split;
      ui["episode-outcome"].value = state.doc.outcome; ui["episode-reviewed"].checked = state.doc.reviewed;
      ui["task-text"].textContent = state.doc.prompt_override || recording.prompt || "未提供全任务文本，可在高级设置中补充。";
      ui["dataset-detail"].textContent = JSON.stringify({ root: dataset.root, fps: dataset.fps, cameras: dataset.cameras, state_dim: dataset.state_dim, action_dim: dataset.action_dim, signature: dataset.signature }, null, 2);
      resetForm(); renderIntervals(); notify(`已载入 ${state.doc.intervals.length} 个已有分段；原用途和数据划分保持不变。`, "success");
    } catch (error) {
      if (context === state.context && error.name !== "AbortError") notify(`载入失败：${error.message} 可点击「重新载入」重试。`, "error");
    } finally {
      if (context === state.context) { state.loading = false; controls(); if (state.dataset && state.doc && recording.length) void preparePreview(); }
    }
  }
  function jobProgress(kind, progress, message, failed = false) {
    ui[`${kind}-progress`].hidden = false; ui[`${kind}-progress`].className = `job-progress${failed ? " failed" : ""}`;
    ui[`${kind}-bar`].value = Number.isFinite(progress) ? Math.max(0, Math.min(100, progress)) : 0;
    ui[`${kind}-message`].textContent = message;
  }
  async function pollJob(id, signal, update) {
    let progress = 0;
    for (;;) {
      checkAbort(signal);
      let job;
      try { job = await api(`/api/jobs/${encodeURIComponent(id)}`, { signal }); }
      catch (error) {
        checkAbort(signal);
        update(progress, `任务状态读取失败：${error.message}\n继续重试查询，不会重复提交任务。`, true);
        await delay(2500, signal); continue;
      }
      checkAbort(signal);
      if (!job || !["queued", "running", "completed", "failed"].includes(job.status)) throw new Error("任务状态格式不正确，请重新查询任务。");
      progress = job.progress;
      update(progress, `${Math.round(Number(progress) || 0)}% · ${job.message || ({ queued: "排队中", running: "处理中", completed: "已完成", failed: "任务失败" })[job.status]}`, job.status === "failed");
      if (job.status === "failed") { const error = new Error(detailText(job.error ?? job.message ?? "任务失败")); error.jobFailed = true; throw error; }
      if (job.status === "completed") return job.result;
      await delay(1000, signal);
    }
  }
  async function preparePreview() {
    if (!state.recording?.length || state.previewBusy) return;
    state.previewAbort?.abort(); disposeMedia(); emptyCameras("准备视频预览…");
    const controller = new AbortController(), context = state.context, recording = state.recording, key = `${keyOf(recording)}:${state.dataset.signature}`;
    state.previewAbort = controller; state.previewBusy = true;
    jobProgress("preview", 0, "准备三路同步 MP4；首次转换可能需要一些时间，缓存后直接打开。"); controls();
    let entry = state.previewCache.get(key);
    try {
      if (!entry) {
        // Retain an in-flight POST across selection changes; only polling is cancelled.
        entry = { creation: api(`${episodePath(recording)}/preview`, { method: "POST", body: {} }), result: null, id: null, failed: false };
        state.previewCache.set(key, entry);
      }
      if (!entry.result) {
        const job = await entry.creation;
        if (!job?.id) throw new Error("预览任务未返回 ID。");
        entry.id = job.id; checkAbort(controller.signal);
        entry.result = await pollJob(job.id, controller.signal, (progress, message, failed) => jobProgress("preview", progress, message, failed));
      }
      checkAbort(controller.signal); if (context !== state.context) return;
      await mountPreview(entry.result, controller.signal); checkAbort(controller.signal);
      ui["preview-progress"].hidden = true; ui["frame-status"].textContent = "三路视频已就绪 · 点击播放；暂停后可精确逐帧。";
    } catch (error) {
      if (error.name === "AbortError" || controller.signal.aborted || context !== state.context) return;
      if (entry && !entry.result) entry.failed = Boolean(error.jobFailed || (error.status >= 400 && error.status < 500 && error.status !== 408));
      state.mediaFailed = true;
      jobProgress("preview", 0, `预览失败：${error.message}${entry && !entry.id && !entry.failed ? " 提交状态不确定；请核对服务端，不会重复提交。" : ""}`, true);
      ui["frame-status"].textContent = "预览不可用。可重试，或切换单帧图像备用模式（不能连续播放）。";
    } finally { if (context === state.context && state.previewAbort === controller) { state.previewBusy = false; controls(); } }
  }
  function emptyCameras(message = "等待选择录像") {
    ui["camera-grid"].replaceChildren();
    for (let index = 0; index < 3; index++) {
      const tile = node("figure", undefined, "camera-tile"), surface = node("div", undefined, "camera-surface");
      tile.append(node("figcaption", `视角 ${index + 1}`, "camera-heading")); surface.append(node("span", message, "camera-placeholder")); tile.append(surface); ui["camera-grid"].append(tile);
    }
  }
  function cancelClock() {
    if (state.clockId !== null) {
      if (state.clockType === "video") state.clockVideo?.cancelVideoFrameCallback(state.clockId);
      else cancelAnimationFrame(state.clockId);
    }
    state.clockId = null; state.clockVideo = null;
  }
  function haltPlayback() {
    ++state.playToken; state.playing = state.starting = false; cancelClock(); state.videos.forEach(video => video.pause());
  }
  function disposeMedia() {
    closeZoom(); haltPlayback(); state.seekAbort?.abort(); state.sampleAbort?.abort(); state.mediaAbort?.abort();
    for (const video of state.videos) { video.removeAttribute("src"); video.load(); }
    for (const tile of state.tiles) tile.image?.removeAttribute("src");
    state.videos = []; state.tiles = [];
    state.aligned = state.seeking = state.buffering = state.jpegMode = state.mediaFailed = false;
  }
  function mediaWait(video, eventName, ready, signal, action) {
    return new Promise((resolve, reject) => {
      checkAbort(signal);
      let timer;
      const clean = () => { clearTimeout(timer); video.removeEventListener(eventName, done); video.removeEventListener("error", fail); signal?.removeEventListener("abort", cancel); };
      const done = () => { if (ready()) { clean(); resolve(); } };
      const fail = () => { clean(); reject(new Error(`视频载入 / 定位失败（媒体错误 ${video.error?.code ?? "未知"}）。`)); };
      const cancel = () => { clean(); reject(abortError()); };
      video.addEventListener(eventName, done); video.addEventListener("error", fail); signal?.addEventListener("abort", cancel, { once: true });
      timer = setTimeout(() => { clean(); reject(new Error("视频载入 / 定位超时，请检查预览请求或使用单帧备用。")); }, 30000);
      try { action?.(); if (ready()) done(); } catch (error) { clean(); reject(error); }
    });
  }
  function buildTiles(cameras, withVideo) {
    ui["camera-grid"].replaceChildren();
    state.tiles = cameras.map((camera, index) => {
      const tile = node("figure", undefined, "camera-tile"), heading = node("figcaption", undefined, "camera-heading");
      const names = { cam_high: "头部", cam_left_wrist: "左腕", cam_right_wrist: "右腕" };
      heading.title = camera.key;
      heading.append(node("span", names[camera.key.split(".").at(-1)] || `视角 ${index + 1}`));
      const close = node("button", "关闭 · Esc", "zoom-close"); close.type = "button"; close.addEventListener("click", closeZoom); heading.append(close);
      const surface = node("button", undefined, "camera-surface"); surface.type = "button"; surface.setAttribute("aria-label", `放大 ${camera.key}`);
      surface.addEventListener("click", () => state.zoom === tile ? closeZoom() : openZoom(tile, surface, camera.key));
      const image = node("img"); image.alt = `${camera.key} 精确帧`; image.hidden = true;
      let video = null;
      if (withVideo) {
        video = node("video"); video.muted = video.defaultMuted = video.playsInline = true; video.preload = "auto";
        video.disablePictureInPicture = video.disableRemotePlayback = true; video.playbackRate = Number(ui["playback-rate"].value); surface.append(video);
      }
      surface.append(image); tile.append(heading, surface); ui["camera-grid"].append(tile);
      return { tile, surface, video, image, key: camera.key };
    });
    state.videos = state.tiles.map(tile => tile.video).filter(Boolean);
  }
  async function mountPreview(result, signal) {
    if (!result || result.length !== state.recording.length || !Number.isFinite(result.fps) || Math.abs(result.fps - fps()) > 1e-6 || !Number.isFinite(result.duration) || result.duration <= 0 || !Array.isArray(result.cameras) || result.cameras.length !== 3 || new Set(result.cameras.map(camera => camera.key)).size !== 3) throw new Error("预览的三路相机、帧数或帧率与当前 TRON2 录像不一致。");
    const cameras = result.cameras.map(camera => ({ key: camera.key, url: sameOrigin(camera.url) }));
    state.mediaAbort = new AbortController(); const mediaSignal = state.mediaAbort.signal;
    buildTiles(cameras, true); state.mediaFailed = state.jpegMode = false;
    await Promise.all(state.videos.map((video, index) => {
      video.addEventListener("waiting", bufferGroup, { signal: mediaSignal });
      video.addEventListener("canplay", bufferReady, { signal: mediaSignal });
      video.addEventListener("error", () => {
        if (state.jpegMode) return;
        haltPlayback(); state.mediaFailed = true; state.aligned = false;
        ui["frame-status"].textContent = `视角 ${index + 1} 视频失败（错误 ${video.error?.code ?? "未知"}），请重试预览或使用单帧备用。`; controls();
      }, { signal: mediaSignal });
      video.addEventListener("ended", () => { if (state.playing || state.starting) void seekFrame(lastFrame()); }, { signal: mediaSignal });
      return mediaWait(video, "loadedmetadata", () => video.readyState >= 1, signal, () => { video.src = cameras[index].url; });
    }));
    checkAbort(signal); await seekFrame(state.targetFrame, true);
  }
  function paintFrame(frame) {
    state.frame = state.targetFrame = frame; ui["frame-badge"].textContent = `帧 ${frame}`; ui["frame-slider"].value = String(frame);
    if (document.activeElement !== ui["frame-number"]) ui["frame-number"].value = String(frame);
    ui["frame-range"].textContent = `${frame} / ${lastFrame()} · 共 ${state.recording.length} 帧`;
    ui["time-label"].textContent = `${timeText(frame / fps())} / ${timeText(state.recording.length / fps())}`;
    updatePlayhead();
  }
  function timeText(seconds) {
    const ms = Math.round(seconds * 1000);
    return `${String(Math.floor(ms / 60000)).padStart(2, "0")}:${String(Math.floor(ms / 1000) % 60).padStart(2, "0")}.${String(ms % 1000).padStart(3, "0")}`;
  }
  async function seekFrame(rawFrame, propagate = false) {
    if (!state.recording?.length || !Number.isFinite(rawFrame)) return;
    const frame = clampFrame(rawFrame);
    haltPlayback(); state.seekAbort?.abort(); state.sampleAbort?.abort();
    const controller = new AbortController(), context = state.context;
    state.seekAbort = controller; state.targetFrame = frame; state.aligned = false; state.seeking = true; state.buffering = false;
    ui["frame-status"].textContent = `正在精确定位到帧 ${frame}…`; controls();
    try {
      if (state.jpegMode) await loadJpegFrame(frame, controller.signal);
      else {
        if (state.mediaFailed || state.videos.length !== 3) throw new Error("视频尚不可用，请等待预览或使用单帧备用。");
        const target = (frame + 0.02) / fps(); // Positive epsilon < 0.1 frame.
        await Promise.all(state.videos.map(video => mediaWait(video, "seeked",
          () => !video.seeking && video.readyState >= 2 && Math.abs(video.currentTime - target) < 0.08 / fps(), controller.signal,
          () => { if (video.seeking || video.readyState < 2 || Math.abs(video.currentTime - target) >= 0.001 / fps()) video.currentTime = target; })));
      }
      checkAbort(controller.signal); if (context !== state.context) return;
      paintFrame(frame); state.aligned = true;
      ui["frame-status"].textContent = state.jpegMode ? "单帧备用 · 三路同帧已加载；该模式不支持连续播放。" : "三路已精确对齐 · 可用 I / O 取当前帧。";
    } catch (error) {
      if (error.name === "AbortError" || context !== state.context) return;
      controller.abort();
      ui["frame-status"].textContent = `定位失败：${error.message} 当前帧未确认，I / O 已禁用。`;
      if (propagate) throw error;
    } finally { if (state.seekAbort === controller) { state.seeking = false; controls(); } }
  }
  function bufferGroup() {
    if ((!state.playing && !state.starting) || state.seeking) return;
    const frame = currentClockFrame(); haltPlayback(); state.targetFrame = frame; state.buffering = true; state.aligned = false;
    ui["frame-status"].textContent = "一路视频正在缓冲，三路已暂停。缓冲完成后点击「播放 / 继续」。";
    controls(); bufferReady();
  }
  function bufferReady() {
    if (!state.buffering || state.seeking || state.mediaFailed || state.videos.some(video => video.readyState < 3 || video.seeking)) return;
    state.buffering = false; void seekFrame(state.targetFrame);
  }
  function scheduleClock(token) {
    const master = state.videos[0]; if (!master || !state.playing || token !== state.playToken) return;
    const tick = now => {
      state.clockId = null; if (!state.playing || token !== state.playToken) return;
      const time = master.currentTime;
      for (const video of state.videos.slice(1)) if (!video.seeking && Math.abs(video.currentTime - time) > 1 / fps()) video.currentTime = time;
      state.aligned = state.videos.every(video => !video.seeking && video.readyState >= 2 && Math.abs(video.currentTime - time) <= 1 / fps());
      const frame = clampFrame(time * fps()); if (frame !== state.frame) paintFrame(frame);
      if (now - state.lastClockUI > 100) { state.lastClockUI = now; controls(); }
      scheduleClock(token);
    };
    state.clockVideo = master;
    if (typeof master.requestVideoFrameCallback === "function") { state.clockType = "video"; state.clockId = master.requestVideoFrameCallback(tick); }
    else { state.clockType = "animation"; state.clockId = requestAnimationFrame(tick); }
  }
  async function togglePlayback() {
    if (state.playing || state.starting) { await seekFrame(currentClockFrame()); return; }
    if (state.jpegMode || state.mediaFailed || state.seeking || state.buffering || state.videos.length !== 3 || !state.aligned) return;
    if (state.frame >= lastFrame()) { await seekFrame(0); if (!state.aligned) return; }
    const token = ++state.playToken; state.starting = true; state.aligned = false; controls();
    let timer;
    try {
      await Promise.race([
        Promise.all(state.videos.map(async video => { await video.play(); if (token !== state.playToken) video.pause(); })),
        new Promise((_, reject) => { timer = setTimeout(() => reject(new Error("视频播放启动超时")), 15000); }),
      ]);
      if (token !== state.playToken) return;
      state.starting = false; state.playing = true; state.aligned = true;
      ui["frame-status"].textContent = "三路同步播放中 · 暂停可精确定位。"; scheduleClock(token);
    } catch (error) {
      if (token !== state.playToken) return;
      haltPlayback(); state.aligned = false; notify(`播放未启动：${error.message} 请点击播放重试。`, "error"); await seekFrame(currentClockFrame());
    } finally { clearTimeout(timer); controls(); }
  }
  async function markBoundary(id) {
    if (!canEdit() || !state.aligned || state.seeking || state.buffering || state.starting) { notify("请等待三路画面精确对齐后取起止帧。", "warning"); return; }
    const context = state.context;
    if (state.playing) await seekFrame(currentClockFrame());
    if (context !== state.context || !state.aligned || state.seeking || !canEdit()) return;
    setBoundary(id, state.frame); invalidateReport(); rangeSummary(); liveApply(); controls();
  }
  async function loadJpegFrame(frame, signal) {
    // Explicit paused/step fallback only. The playback clock never calls this.
    const images = await Promise.all(state.tiles.map(tile => new Promise((resolve, reject) => {
      checkAbort(signal); const image = new Image(); let timer;
      const clean = () => { clearTimeout(timer); image.onload = image.onerror = null; signal.removeEventListener("abort", cancel); };
      const cancel = () => { clean(); image.removeAttribute("src"); reject(abortError()); };
      image.onload = () => { clean(); resolve(image); };
      image.onerror = () => { clean(); reject(new Error(`相机 ${tile.key} 单帧请求失败。`)); };
      signal.addEventListener("abort", cancel, { once: true });
      timer = setTimeout(() => { clean(); image.removeAttribute("src"); reject(new Error(`相机 ${tile.key} 单帧请求超时。`)); }, 30000);
      image.src = sameOrigin(`${episodePath()}/frame?frame=${frame}&camera=${encodeURIComponent(tile.key)}`);
    })));
    checkAbort(signal);
    state.tiles.forEach((tile, index) => { const image = images[index]; image.alt = `${tile.key} · 帧 ${frame}`; tile.image.replaceWith(image); tile.image = image; });
  }
  async function enableJpeg() {
    if (!state.dataset?.cameras?.length || state.playing || state.starting) return;
    state.previewAbort?.abort(); state.previewBusy = false;
    const cameras = state.dataset.cameras;
    if (cameras.length !== 3) { notify("当前录像不是三路 TRON2 相机，不能启用此预览。", "error"); return; }
    disposeMedia(); buildTiles(cameras.map(key => ({ key })), false); state.jpegMode = true;
    ui["preview-progress"].hidden = true; await seekFrame(state.targetFrame);
  }
  function openZoom(tile, trigger, name) {
    closeZoom(); state.zoom = tile; state.zoomFocus = trigger;
    tile.classList.add("expanded"); tile.setAttribute("role", "dialog"); tile.setAttribute("aria-modal", "true"); tile.setAttribute("aria-label", `放大视频 ${name}`);
    // CSS expansion: no cloning or reparenting, no extra media requests.
    state.inertElements = [ui.topbar, ui.sidebar, ui.notice, ui["project-overview"], document.querySelector("nav.steps"), ui["annotation-panel"], ...[...ui["camera-grid"].children].filter(el => el !== tile), ...[...tile.parentElement.parentElement.children].filter(el => el !== ui["camera-grid"])];
    state.inertElements.forEach(el => { el.inert = true; }); ui["zoom-backdrop"].hidden = false; document.body.classList.add("zoomed"); tile.querySelector(".zoom-close").focus();
  }
  function closeZoom() {
    if (!state.zoom) return;
    state.zoom.classList.remove("expanded"); state.zoom.removeAttribute("role"); state.zoom.removeAttribute("aria-modal"); state.zoom.removeAttribute("aria-label");
    state.inertElements.forEach(el => { el.inert = false; }); state.inertElements = [];
    ui["zoom-backdrop"].hidden = true; document.body.classList.remove("zoomed"); state.zoom = null; state.zoomFocus?.focus(); state.zoomFocus = null;
  }
  async function loadSample() {
    if (!state.aligned || state.playing || state.seeking) return;
    state.sampleAbort?.abort(); const controller = new AbortController(), context = state.context, frame = state.frame; state.sampleAbort = controller;
    ui["sample-content"].textContent = "正在读取…";
    try {
      const sample = await api(`${episodePath()}/sample?frame=${frame}`, { signal: controller.signal });
      if (context === state.context && state.frame === frame) ui["sample-content"].textContent = JSON.stringify(sample, null, 2);
    } catch (error) { if (error.name !== "AbortError" && context === state.context) ui["sample-content"].textContent = `读取失败：${error.message}`; }
  }
  function invalidateReport() {
    state.report = null; ++state.reportVersion;
    ui["clean-result"].replaceChildren(node("p", "尚无有效报告，或任务 / 标注 / 选集已变化。请保存后重新清理。", "empty"));
    ui["export-report-summary"].textContent = "无有效清理报告；仅可完整归档。审核训练需要重新清理。";
  }
  function clearApproval() {
    if (state.doc) state.doc.reviewed = false;
    ui["episode-reviewed"].checked = false;
  }
  function validReport() {
    const report = state.report;
    return Boolean(report && !isDirty() && report.project_id === state.project?.id && report.project_revision === state.project.revision && selectionKey(report.selection) === selectionKey(selectedRecordings()));
  }
  function showCriterion() {
    const item = state.project?.subtasks.find(s => s.id === ui["interval-subtask"].value);
    ui["subtask-criterion"].textContent = item ? `判定标准：${item.criterion || "未设置，请结合实际录像人工判断"}` : "先选择训练任务。";
  }
  function renderProject() {
    const project = state.project;
    if (!state.recording) ui["task-text"].textContent = project?.prompt || "请先创建或选择任务。";
    ui["project-heading"].textContent = project?.name || "创建训练任务，开始整理荔枝采摘数据";
    ui["project-prompt"].textContent = project?.prompt || "先定义总任务指令，再导入录像并进行人工标注。";
    ui["project-subtasks"].replaceChildren(...(project?.subtasks || []).map(s => {
      const chip = node("span", s.label_en ? `${s.label} · ${s.label_en}` : s.label, "subtask-chip"); chip.title = s.criterion || "尚未设置判定标准"; return chip;
    }));
    ui["interval-subtask"].replaceChildren(...(project?.subtasks || []).map((s, i) => { const option = node("option", `${i < 9 ? `${i + 1} · ` : ""}${s.label}${s.label_en ? ` · ${s.label_en}` : ""}`); option.value = s.id; return option; }));
    renderHotkeys();
    ui["project-select"].replaceChildren(node("option", "请选择任务")); ui["project-select"].firstChild.value = "";
    for (const p of state.projects) { const option = node("option", p.name); option.value = p.id; ui["project-select"].append(option); }
    ui["project-select"].value = project?.id || "";
    showCriterion();
  }
  function validateProject(project) {
    if (!project || !/^[a-f0-9]{32}$/.test(project.id) || !Number.isSafeInteger(project.revision) || project.revision < 1 || project.fruit !== "荔枝" || typeof project.name !== "string" || typeof project.prompt !== "string" || !Array.isArray(project.subtasks) || !project.subtasks.length || project.subtasks.some(s => typeof s.id !== "string" || typeof s.label !== "string" || typeof s.criterion !== "string" || (s.label_en !== undefined && typeof s.label_en !== "string")) || new Set(project.subtasks.map(s => s.id)).size !== project.subtasks.length) throw new Error("任务数据格式不正确，无法安全编辑。");
    return project;
  }
  async function refreshProjects() {
    if (state.projectsLoading) return;
    state.projectsLoading = true; controls();
    try {
      const rows = await api("/api/projects");
      if (!Array.isArray(rows)) throw new Error("任务列表格式不正确。");
      state.projects = rows.map(validateProject);
      const latest = state.projects.find(p => p.id === state.project?.id);
      if (latest && latest.revision !== state.project.revision) {
        invalidateReport();
        await switchProject(latest.id); // Reuse the same explicit draft-conflict confirmation.
      }
      // Updating a list must not reset the active annotation's subtask selection.
      const subtask = ui["interval-subtask"].value;
      renderProject(); ui["interval-subtask"].value = subtask; showCriterion();
    } catch (error) { notify(`读取任务失败：${error.message} 如为 HTTP 404，请重启本地服务以加载新版本。`, "error"); }
    finally { state.projectsLoading = false; controls(); }
  }
  function clearRecordingContext() {
    state.contextAbort?.abort(); state.previewAbort?.abort(); disposeMedia(); ++state.context;
    state.recording = state.dataset = state.doc = null; state.perturbStart = null;
    ui.workspace.classList.remove("has-recording");
    state.baseline = state.formBaseline = ""; state.editingId = null; state.uncertainSave = false; state.history = [];
    state.loading = state.previewBusy = false; state.frame = state.targetFrame = 0;
    ui["recording-title"].textContent = "选择一段录像"; ui["recording-meta"].textContent = "三视角同步播放 · 帧号从 0 开始";
    ui["recording-profile"].textContent = "录像审阅"; ui["task-text"].textContent = state.project?.prompt || "请先创建或选择任务。";
    ui["prompt-override"].value = ""; ui["episode-split"].value = "review"; ui["episode-outcome"].value = "uncertain"; ui["episode-reviewed"].checked = false;
    ui["preview-progress"].hidden = true; ui["dataset-detail"].textContent = "尚未选择录像"; ui["sample-content"].textContent = "按需读取，不影响播放。";
    ui["frame-badge"].textContent = "帧 —"; ui["frame-status"].textContent = "选择录像后准备 H264 预览。";
    ui["frame-range"].textContent = "— 帧"; ui["time-label"].textContent = "00:00.000 / 00:00.000";
    for (const id of ["frame-slider", "frame-number"]) { ui[id].max = "0"; ui[id].value = "0"; }
    emptyCameras(); boundaryLimits(); resetForm(); renderIntervals();
  }
  async function switchProject(id, confirmed = false) {
    if (state.projectBusy || state.saving || state.projectLoading) return;
    if (!confirmed && isDirty() && !confirm("当前任务有未保存草稿、未应用表单或冲突写入。切换会丢弃本地草稿，停止播放并清空选集与清理报告。继续？")) { ui["project-select"].value = state.project?.id || ""; return; }
    const active = Object.values(state.tasks).filter(t => t?.active);
    if (active.length && !confirmed && !confirm(`当前任务还有后台任务（${active.map(t => t.id || "提交中").join("、")}）。切换仅停止进度显示，不取消后台执行；返回原任务可继续查询。继续？`)) { ui["project-select"].value = state.project?.id || ""; return; }
    for (const kind of ["import", "export", "clean"]) stopTaskWatcher(kind);
    const scope = ++state.projectContext;
    state.project = null; state.projectLoading = true; state.listLoading = false;
    state.tasks = { import: null, export: null, clean: null }; state.selected.clear(); state.recordings = []; state.exportSnapshot = []; state.exportOwner = null;
    state.bindRows = []; state.bindContext = null; invalidateReport(); clearRecordingContext(); renderProject(); renderRecordings();
    for (const kind of ["import", "export", "clean"]) { ui[`${kind}-progress`].hidden = true; if (ui[`${kind}-dialog`].open) ui[`${kind}-dialog`].close(); }
    ui["export-result"].replaceChildren(); ui["export-result"].hidden = true; ui["import-form"].reset();
    ui["export-form"].reset(); ui["export-selection"].textContent = ""; ui["export-recordings"].replaceChildren();
    ui["clean-selection"].textContent = ""; ui["clean-horizon"].value = "50"; ui["register-status"].textContent = "";
    try {
      if (!id) return;
      const project = validateProject(await api(`/api/projects/${encodeURIComponent(id)}`));
      if (scope !== state.projectContext) return;
      state.project = project;
      state.projects = [...state.projects.filter(p => p.id !== project.id), project];
      if (!state.taskGroups.has(id)) state.taskGroups.set(id, { import: null, export: null, clean: null });
      state.tasks = state.taskGroups.get(id);
      renderProject(); resetForm(); await refreshRecordings();
      notify(`当前任务：${project.name}。录像默认不勾选；旧 v0.2 标签独立存储。`, "info");
    } catch (error) { if (scope === state.projectContext) notify(`任务载入失败：${error.message} 请刷新任务后重试。`, "error"); }
    finally { if (scope === state.projectContext) { state.projectLoading = false; controls(); } }
  }
  function projectFormValue() {
    return { name: ui["project-name"].value.trim(), fruit: "荔枝", prompt: ui["project-instruction"].value.trim(),
      subtasks: [...ui["subtask-editor"].children].map(row => ({ id: row.dataset.subtaskId, label: row.querySelector("[data-field=label]").value.trim(), label_en: row.querySelector("[data-field=en]").value.trim(), criterion: row.querySelector("textarea").value })) };
  }
  const projectFormDirty = () => ui["project-dialog"].open && JSON.stringify(projectFormValue()) !== state.projectFormBaseline;
  function addSubtaskEditor(subtask = { id: crypto.randomUUID(), label: "", label_en: "", criterion: "" }) {
    const row = node("div", undefined, "subtask-editor-row"); row.dataset.subtaskId = subtask.id;
    const label = node("label", "子任务名称"), input = node("input"), criterion = node("label", "判定标准"), textarea = node("textarea");
    const english = node("label", "英文（训练时的语言指令）"), englishInput = node("input");
    englishInput.dataset.field = "en"; englishInput.value = subtask.label_en || ""; englishInput.maxLength = 200; englishInput.placeholder = "例如 hold the branch steady";
    english.append(englishInput);
    input.dataset.field = "label"; input.value = subtask.label; input.required = true; input.maxLength = 200;
    textarea.value = subtask.criterion; textarea.maxLength = 4000; textarea.rows = 2;
    label.append(input); criterion.append(textarea);
    row.append(label, english, criterion, node("small", `稳定 ID：${subtask.id}`, "hint"));
    // Existing IDs cannot be removed here: saved and historical annotations may reference them.
    if (!state.projectEditor?.subtasks.some(s => s.id === subtask.id)) {
      const remove = node("button", "移除此新增模板", "text-button danger"); remove.type = "button"; remove.addEventListener("click", () => row.remove()); row.append(remove);
    }
    ui["subtask-editor"].append(row);
  }
  function openProjectEditor(edit) {
    if (state.projectBusy || state.saving || (edit && !state.project)) return;
    if (isDirty()) { notify("请先保存或重新载入以处理当前标注草稿，再创建 / 编辑任务。", "warning"); return; }
    closeZoom(); if (state.playing || state.starting) void seekFrame(currentClockFrame());
    state.projectEditor = edit ? structuredClone(state.project) : null;
    ui["project-dialog-title"].textContent = edit ? "编辑训练任务" : "创建训练任务";
    ui["project-name"].value = state.projectEditor?.name || ""; ui["project-instruction"].value = state.projectEditor?.prompt || "";
    ui["subtask-editor"].replaceChildren(); (state.projectEditor?.subtasks || []).forEach(addSubtaskEditor);
    ui["template-hint"].hidden = edit; ui["project-form-status"].textContent = "";
    state.projectFormBaseline = JSON.stringify(projectFormValue()); ui["project-dialog"].showModal();
  }
  async function saveProject(event) {
    event.preventDefault(); if (state.projectBusy || !ui["project-form"].reportValidity()) return;
    const value = projectFormValue(), old = state.projectEditor, scope = state.projectContext;
    if (!value.name || !value.prompt || value.subtasks.some(s => !s.label)) { ui["project-form-status"].textContent = "任务名称、prompt 和子任务名称不能为空。"; return; }
    if (!value.subtasks.length) { if (old) return; delete value.subtasks; }
    state.projectBusy = true; controls();
    try {
      const project = validateProject(await api(old ? projectPath(old) : "/api/projects", { method: old ? "PUT" : "POST", body: { ...value, ...(old ? { revision: old.revision } : {}) } }));
      if (scope !== state.projectContext) return;
      state.projects = [...state.projects.filter(p => p.id !== project.id), project];
      state.projectFormBaseline = JSON.stringify(projectFormValue()); ui["project-dialog"].close();
      state.projectBusy = false; await switchProject(project.id, true);
    } catch (error) { if (scope === state.projectContext) ui["project-form-status"].textContent = `保存失败：${error.message} 输入已保留。冲突请关闭后刷新任务；写入不确定请先核对列表，勿重复创建。`; }
    finally { if (scope === state.projectContext) { state.projectBusy = false; controls(); } }
  }
  async function openBind() {
    if (!state.project || state.projectBusy) return;
    if (isDirty()) { notify("请先处理当前标注草稿，再加入录像。", "warning"); return; }
    closeZoom(); if (state.playing || state.starting) void seekFrame(currentClockFrame());
    const scope = state.projectContext, project = state.project;
    const context = { scope, project }; state.bindContext = context; state.bindRows = [];
    ui["bind-owner"].textContent = `加入任务：${project.name}`; ui["bind-recordings"].replaceChildren(); ui["bind-status"].textContent = "正在读取全部已注册录像…";
    ui["bind-dialog"].showModal();
    try {
      const rows = await api("/api/recordings");
      if (scope !== state.projectContext || !ui["bind-dialog"].open || state.bindContext !== context) return;
      if (!Array.isArray(rows)) throw new Error("全局录像列表格式不正确。");
      const bound = new Set(project.recordings.map(keyOf)); state.bindRows = rows.filter(r => !bound.has(keyOf(r)));
      ui["bind-recordings"].replaceChildren(...state.bindRows.map((r, index) => {
        const label = node("label", undefined, "bind-row"), box = node("input"); box.type = "checkbox"; box.value = String(index); box.checked = false;
        label.append(box, node("span", `${r.name} · 录像 ${r.episode_index} · ${r.length} 帧 · 旧 v0.2 标签 ${r.annotation_count} 段（不复制）`)); return label;
      }));
      ui["bind-status"].textContent = state.bindRows.length ? "请显式勾选要加入的录像。已绑定录像不重复展示。" : "没有可加入的未绑定录像。可导入 MCAP 或在导入窗口高级入口注册目录。";
    } catch (error) { if (scope === state.projectContext) ui["bind-status"].textContent = `读取失败：${error.message} 关闭并重新打开可重试。`; }
  }
  async function bindRecordings(event) {
    event.preventDefault(); const context = state.bindContext;
    if (state.projectBusy || !context || context.scope !== state.projectContext || isDirty()) return;
    const recordings = [...ui["bind-recordings"].querySelectorAll("input:checked")].map(box => state.bindRows[Number(box.value)]);
    if (!recordings.length) { ui["bind-status"].textContent = "请至少勾选一条录像。"; return; }
    state.projectBusy = true; controls(); invalidateReport();
    try {
      const project = validateProject(await api(`${projectPath(context.project)}/recordings`, { method: "POST", body: { revision: context.project.revision, recordings: refs(recordings) } }));
      if (context.scope !== state.projectContext) return;
      state.project = project; state.projects = state.projects.map(p => p.id === project.id ? project : p);
      // This version increment only added bindings; retain the loaded annotation's independent revision.
      if (state.doc) state.doc.task_revision = project.revision;
      const subtask = ui["interval-subtask"].value; renderProject(); ui["interval-subtask"].value = subtask; showCriterion();
      ui["bind-dialog"].close(); await refreshRecordings(); notify(`已加入 ${recordings.length} 条录像，未复制或修改旧标签。`, "success");
    } catch (error) { if (context.scope === state.projectContext) ui["bind-status"].textContent = `加入失败：${error.message} 请核对任务版本后再操作，不会自动重试。`; }
    finally { if (context.scope === state.projectContext) { state.projectBusy = false; controls(); } }
  }
  function renderCleanReport(report) {
    if (!report || report.project_id !== state.project?.id || !Array.isArray(report.selection) || !Array.isArray(report.recordings) || !report.by_split || !Array.isArray(report.warnings) || typeof report.can_export !== "boolean" || ![report.total_frames, report.eligible_frames, report.excluded_frames, report.segment_count, report.horizon].every(Number.isSafeInteger)) throw new Error("清理报告格式无效，不能训练导出。");
    if (report.project_revision !== state.project.revision || selectionKey(report.selection) !== selectionKey(selectedRecordings()) || isDirty()) throw new Error("报告所属版本 / 选集已变化，请重新清理。");
    state.report = report;
    const stats = node("div", undefined, "report-stats");
    for (const [title, value] of [["总帧数", report.total_frames], ["保留帧", report.eligible_frames], ["剔除帧", report.excluded_frames], ["连续段", report.segment_count], ["扰动空档", report.perturbation_count ?? 0]]) {
      const card = node("div"); card.append(node("span", title), node("strong", value)); stats.append(card);
    }
    const contents = [node("h3", report.can_export ? "清理完成 · 可审核训练导出" : "清理完成 · 暂不可训练导出"), stats,
      node("p", `训练 ${report.by_split.train ?? 0} 帧 / 验证 ${report.by_split.validation ?? 0} 帧 / 测试 ${report.by_split.test ?? 0} 帧`, "selection-summary"),
      node("p", `报告 ${report.id} · 任务 revision ${report.project_revision} · horizon ${report.horizon}`, "path-text")];
    for (const row of report.recordings) {
      const recording = state.recordings.find(r => keyOf(r) === keyOf(row)), detail = node("details", undefined, "report-recording");
      detail.open = Boolean(row.errors?.length || row.excluded_frames || !row.eligible_frames);
      detail.append(node("summary", `${recording?.name || row.dataset_id} · 录像 ${row.episode_index} · ${row.split} · 保留 ${row.eligible_frames} / ${row.length} · 剔除 ${row.excluded_frames}`));
      const reasons = node("ul"); for (const reason of row.reasons || []) reasons.append(node("li", reason)); detail.append(reasons);
      if (row.errors?.length) detail.append(node("p", `错误：${row.errors.join("；")}`, "danger"));
      detail.append(node("p", `连续片段：${(row.segments || []).map(s => `[${s.start}, ${s.end}] 第 ${s.attempt} 次尝试`).join("；") || "无"}`, "path-text")); contents.push(detail);
    }
    const warnings = node("ul", undefined, "report-warnings"); for (const warning of report.warnings) warnings.append(node("li", warning)); contents.push(warnings);
    ui["clean-result"].replaceChildren(...contents); updateExportSummary(); controls();
  }
  function openClean() {
    if (!state.project) return;
    ui["clean-selection"].textContent = `${state.project.name} · 已勾选 ${state.selected.size} 条录像`;
    showTaskDialog("clean"); controls();
  }
  function updateExportSummary() {
    const training = ui["export-mode"].value === "training", valid = validReport();
    ui["export-report-summary"].textContent = valid ? `报告 ${state.report.id} · horizon=${state.report.horizon} · 任务 revision=${state.report.project_revision} · 保留 ${state.report.eligible_frames} 帧 · ${state.report.can_export ? "可训练导出" : "不可训练导出"}${training ? "" : "。当前为完整归档，不应用筛帧。"}` : "无当前任务和选集的有效清理报告。完整归档不筛帧；审核训练须先清理。";
    ui["export-submit"].disabled = training && (!valid || !state.report.can_export);
  }
  const currentTask = (kind, task) => state.tasks[kind] === task && state.project?.id === task.projectId;
  async function watchTask(kind, task) {
    if (!currentTask(kind, task) || !task.id || !task.active || task.controller) return;
    const controller = new AbortController(); task.controller = controller; ui[`resume-${kind}`].hidden = true;
    try {
      const result = await pollJob(task.id, controller.signal, (progress, message, failed) => { if (currentTask(kind, task)) jobProgress(kind, progress, message, failed); });
      checkAbort(controller.signal); task.result = result; task.active = false;
      if (!currentTask(kind, task)) return;
      jobProgress(kind, 100, kind === "import" ? "导入完成，已加入该任务；尚无任务标注。" : kind === "clean" ? "清理完成。" : "LeRobot 数据集生成完成。");
      if (kind === "import") {
        if (!result || result.project_id !== task.projectId || result.dataset_id == null || !Number.isSafeInteger(result.episode_index)) throw new Error("导入结果缺少任务 / 录像标识。");
        const project = validateProject(await api(`/api/projects/${encodeURIComponent(task.projectId)}`, { signal: controller.signal }));
        checkAbort(controller.signal); if (!currentTask(kind, task)) return;
        invalidateReport(); state.project = project; state.projects = state.projects.map(p => p.id === project.id ? project : p);
        const subtask = ui["interval-subtask"].value; renderProject(); ui["interval-subtask"].value = subtask; showCriterion();
        // A background import may overlap editing or external project changes. Do not lift stale guards.
        if (state.doc && state.doc.task_revision !== project.revision) { state.uncertainSave = true; notify("导入已完成，任务版本已更新。当前标注草稿保留，请重新载入核对后再保存。", "warning"); }
        ui["import-form"].reset(); await refreshRecordings();
      } else if (kind === "clean") {
        if (task.reportVersion !== state.reportVersion) throw new Error("清理期间任务、标注或选集发生变化，此报告已失效，请重新清理。");
        renderCleanReport(result);
      } else renderExportResult(result);
    } catch (error) {
      if (error.name === "AbortError") return;
      if (error.jobFailed) task.active = false;
      if (!currentTask(kind, task)) return;
      if (error.jobFailed && kind === "export" && task.request.mode === "training") invalidateReport();
      jobProgress(kind, 0, `任务异常：${error.message}`, true);
      ui[`resume-${kind}`].hidden = !task.active;
    } finally { if (task.controller === controller) task.controller = null; if (currentTask(kind, task)) controls(); }
  }
  async function startTask(kind, path, body) {
    if (!state.project || state.tasks[kind]?.active) return;
    const task = { active: true, id: null, result: null, controller: null, projectId: state.project.id, reportVersion: state.reportVersion,
      request: structuredClone(body), projectName: state.project.name, prompt: state.project.prompt,
      recordingNames: selectedRecordings().map(r => `${r.name} · 录像 ${r.episode_index} · ${r.length} 帧`) }; state.tasks[kind] = task;
    ui[`resume-${kind}`].hidden = true; jobProgress(kind, 0, "正在提交任务…"); controls();
    try {
      const job = await api(path, { method: "POST", body });
      if (!job?.id) throw new Error("服务未返回任务 ID。请先核对服务端，不要重复提交。");
      task.id = job.id;
      if (!currentTask(kind, task)) return;
      jobProgress(kind, 0, `任务已提交 · ${task.id}`);
      if (ui[`${kind}-dialog`].open) void watchTask(kind, task); else ui[`resume-${kind}`].hidden = false;
    } catch (error) {
      const rejected = error.status >= 400 && error.status < 500 && error.status !== 408;
      task.active = !rejected;
      if (!currentTask(kind, task)) return;
      if (kind === "export" && body.mode === "training") invalidateReport();
      jobProgress(kind, 0, `提交失败：${error.message}${rejected ? "" : "\n提交结果不确定，已阻止重复提交。请核对服务端任务后刷新页面。"}`, true);
    } finally { if (currentTask(kind, task)) controls(); }
  }
  function renderExportResult(result) {
    if (!result || result.format !== "LeRobot v2.1" || !Number.isSafeInteger(result.episodes) || !Number.isSafeInteger(result.frames) || typeof result.directory !== "string") throw new Error("导出结果格式不正确。");
    const link = node("a", "下载 LeRobot ZIP", "download-link"); link.href = sameOrigin(result.download_url); link.download = "";
    ui["export-result"].replaceChildren(node("strong", "数据集已生成"), node("p", `${result.format} · ${result.episodes} 个${result.mode === "training" ? "连续片段" : "完整录像"} episode · ${result.frames} 帧`), node("p", `完整目录：${result.directory}`), link); ui["export-result"].hidden = false;
    if (result.mode === "training") {
      ui["export-result"].append(node("p", "请分别加载 split 子目录，不要将下载包根目录作为单个 LeRobot 数据集。"));
      for (const [split, directory] of Object.entries(result.split_directories || {})) ui["export-result"].append(node("p", `${split}：${directory}`));
      if (result.split_directories?.train) {
        const next = node("button", "下一步：训练交接", "secondary"); next.type = "button";
        next.addEventListener("click", () => { ui["export-dialog"].close(); ui["open-training"].click(); });
        ui["export-result"].append(next);
      }
    } else ui["export-result"].append(node("p", "完整归档，不代表这些帧已获动作训练许可。"));
  }
  function exportBlocked(recordings = selectedRecordings()) {
    if (!state.project || state.projectBusy || state.projectLoading) return "请先选择任务并等待任务操作完成。";
    if (isDirty() || state.saving || state.loading) return "当前草稿尚未保存 / 核验，请先保存标注后再导出。";
    if (!recordings.length) return "请先在左侧勾选要合并导出的录像。";
    return "";
  }
  function openExport() {
    if (state.tasks.export?.active) { showTaskDialog("export"); return; }
    const recordings = selectedRecordings(), blocked = exportBlocked(recordings);
    if (blocked) { notify(blocked, "warning"); return; }
    state.exportSnapshot = recordings.map(r => ({ ...r }));
    state.tasks.export = null; // A new confirmation must not display an earlier export as its result.
    state.exportOwner = { projectId: state.project.id, revision: state.project.revision, selection: selectionKey(recordings) };
    const date = new Date();
    ui["export-name"].value = `采集批次_${date.getFullYear()}${String(date.getMonth() + 1).padStart(2, "0")}${String(date.getDate()).padStart(2, "0")}_${String(date.getHours()).padStart(2, "0")}${String(date.getMinutes()).padStart(2, "0")}`;
    ui["export-selection"].textContent = `任务：${state.project.name} · 已选 ${recordings.length} 条录像 · prompt：${state.project.prompt}`;
    ui["export-mode"].value = "archive"; updateExportSummary();
    ui["export-recordings"].replaceChildren(...recordings.map(r => node("li", `${r.name} · 录像 ${r.episode_index} · ${r.length} 帧`)));
    ui["export-progress"].hidden = ui["export-result"].hidden = true; showTaskDialog("export");
  }
  function showTaskDialog(kind) {
    if (!state.project) { notify("请先创建或选择训练任务。", "warning"); return; }
    closeZoom(); if (state.playing || state.starting) void seekFrame(currentClockFrame());
    if (kind === "import") {
      ui["import-owner"].textContent = `导入到任务：${state.project.name}`;
      if (!state.tasks.import?.active && !ui["import-prompt"].value) ui["import-prompt"].value = state.project.prompt;
    }
    if (!ui[`${kind}-dialog`].open) ui[`${kind}-dialog`].showModal();
    const task = state.tasks[kind];
    if (task && kind === "export") {
      ui["export-name"].value = task.request.name; ui["export-mode"].value = task.request.mode;
      ui["export-selection"].textContent = `后台导出所属任务：${task.projectName} · prompt：${task.prompt}`;
      ui["export-recordings"].replaceChildren(...task.recordingNames.map(name => node("li", name)));
      ui["export-report-summary"].textContent = task.request.mode === "training" ? `提交时报告：${task.request.report_id}。后台会再次校验快照。` : "提交模式：完整归档，不筛帧。";
    }
    if (task?.active && kind === "import") {
      ui["import-source"].value = task.request.source; ui["import-name"].value = task.request.name; ui["import-prompt"].value = task.request.prompt;
    }
    if (task?.id && task.active) void watchTask(kind, task);
    else if (task?.active) jobProgress(kind, 0, "提交中或提交结果不确定，勿重复提交。请核对服务端任务。", true);
    else if (kind === "export" && task?.result) { try { renderExportResult(task.result); } catch (error) { jobProgress(kind, 0, error.message, true); } }
    controls();
  }
  ui["project-select"].addEventListener("change", () => { void switchProject(ui["project-select"].value); });
  ui["refresh-projects"].addEventListener("click", () => { void refreshProjects(); });
  ui["create-project"].addEventListener("click", () => openProjectEditor(false));
  ui["edit-project"].addEventListener("click", () => openProjectEditor(true));
  ui["add-subtask"].addEventListener("click", () => { if (ui["subtask-editor"].children.length < 200) addSubtaskEditor(); });
  ui["project-form"].addEventListener("submit", saveProject);
  const closeProjectEditor = event => {
    if (state.projectBusy || (projectFormDirty() && !confirm("放弃未保存的任务定义修改？"))) { event?.preventDefault(); return; }
    ui["project-dialog"].close();
  };
  ui["close-project"].addEventListener("click", closeProjectEditor);
  ui["project-dialog"].addEventListener("cancel", closeProjectEditor);
  ui["open-bind"].addEventListener("click", () => { void openBind(); });
  ui["bind-form"].addEventListener("submit", bindRecordings);
  ui["close-bind"].addEventListener("click", () => { if (!state.projectBusy) ui["bind-dialog"].close(); });
  ui["bind-dialog"].addEventListener("cancel", event => { if (state.projectBusy) event.preventDefault(); });
  ui["bind-dialog"].addEventListener("close", () => { state.bindContext = null; });
  ui["open-clean"].addEventListener("click", openClean);
  ui["clean-form"].addEventListener("submit", event => {
    event.preventDefault(); if (!ui["clean-form"].reportValidity() || state.tasks.clean?.active) return;
    const blocked = exportBlocked(), horizon = ui["clean-horizon"].valueAsNumber;
    if (blocked || !Number.isSafeInteger(horizon) || horizon < 1 || horizon > 10000) { jobProgress("clean", 0, blocked || "horizon 必须为 1–10000 的整数。", true); return; }
    invalidateReport(); void startTask("clean", `${projectPath()}/clean`, { recordings: refs(selectedRecordings()), horizon });
  });
  ui["clean-horizon"].addEventListener("input", () => { invalidateReport(); controls(); });
  ui["export-mode"].addEventListener("change", updateExportSummary);
  ui["interval-subtask"].addEventListener("change", () => {
    const subtask = state.project?.subtasks.find(s => s.id === ui["interval-subtask"].value);
    if (!subtask) return;
    if (!ui["interval-label"].value.trim() || (state.labelDefault !== null && ui["interval-label"].value === state.labelDefault)) {
      ui["interval-label"].value = subtask.label; state.labelDefault = subtask.label;
    } else state.labelDefault = null;
    showCriterion(); invalidateReport(); liveApply(); controls();
  });
  ui["interval-label"].addEventListener("input", () => { state.labelDefault = null; });
  // Runs before the fieldset's live apply, so a checked gap is never briefly trainable.
  ui["interval-perturbation"].addEventListener("input", () => {
    if (!ui["interval-perturbation"].checked) return;
    ui["interval-usage"].value = "exclude";
    ui["interval-failure-learning"].checked = false;
    if (!ui["interval-label"].value.trim() || ui["interval-label"].value === state.labelDefault) { ui["interval-label"].value = "扰动空档"; state.labelDefault = null; }
  });
  ui["refresh-recordings"].addEventListener("click", () => { void refreshRecordings(); });
  ui["select-all"].addEventListener("change", () => { state.selected = ui["select-all"].checked ? new Set(state.recordings.map(keyOf)) : new Set(); invalidateReport(); renderRecordings(); });
  ui["reload-button"].addEventListener("click", () => { if (state.recording) void selectRecording(state.recording, true); });
  ui["save-button"].addEventListener("click", () => { void saveAnnotations(); });
  ui["interval-form"].addEventListener("submit", applyInterval);
  ui["interval-fields"].addEventListener("input", () => { invalidateReport(); rangeSummary(); liveApply(); controls(); });
  ui["cancel-edit-button"].addEventListener("click", () => {
    if (state.editingId) { deleteSelected(); return; }
    if (formDirty() && !confirm("放弃尚未应用的表单修改？")) return;
    resetForm(); renderIntervals();
  });
  for (const field of ["outcome", "quality", "usage"]) {
    ui[`default-${field}`].value = state.defaults[field];
    ui[`default-${field}`].addEventListener("change", () => {
      state.defaults[field] = ui[`default-${field}`].value;
      try { localStorage.setItem(DEFAULTS_KEY, JSON.stringify(state.defaults)); } catch { /* Private mode: keep in memory. */ }
      if (!state.editingId) resetForm();
    });
  }
  document.querySelectorAll(".lane-button").forEach(button => button.addEventListener("click", () => setLane(button.dataset.lane)));
  ui["timeline-tracks"].addEventListener("pointerdown", startDrag);
  ui["timeline-tracks"].addEventListener("pointermove", moveDrag);
  ui["timeline-tracks"].addEventListener("pointerup", endDrag);
  ui["timeline-tracks"].addEventListener("pointercancel", endDrag);
  ui["boundary-unit"].addEventListener("change", () => {
    const start = boundaryFrame("interval-start"), end = boundaryFrame("interval-end"); state.unit = ui["boundary-unit"].value;
    boundaryLimits(); setBoundary("interval-start", start); setBoundary("interval-end", end); rangeSummary(); controls();
  });
  ui["episode-fields"].addEventListener("input", event => {
    if (!canEdit()) return;
    if (event.target !== ui["episode-reviewed"]) clearApproval();
    state.doc.prompt_override = ui["prompt-override"].value; state.doc.split = ui["episode-split"].value;
    state.doc.outcome = ui["episode-outcome"].value; state.doc.reviewed = ui["episode-reviewed"].checked;
    invalidateReport(); ui["task-text"].textContent = state.doc.prompt_override || state.project.prompt; controls();
  });
  ui["mark-start"].addEventListener("click", () => { void markBoundary("interval-start"); });
  ui["mark-end"].addEventListener("click", () => { void markBoundary("interval-end"); });
  ui["play-button"].addEventListener("click", () => { void togglePlayback(); });
  ui["prev-button"].addEventListener("click", () => { void seekFrame(state.targetFrame - 1); });
  ui["next-button"].addEventListener("click", () => { void seekFrame(state.targetFrame + 1); });
  ui["frame-slider"].addEventListener("input", () => { haltPlayback(); state.seekAbort?.abort(); state.aligned = false; ui["frame-status"].textContent = `松开后定位到帧 ${ui["frame-slider"].value}…`; controls(); });
  ui["frame-slider"].addEventListener("change", () => { void seekFrame(ui["frame-slider"].valueAsNumber); });
  const jump = () => {
    const frame = ui["frame-number"].valueAsNumber;
    if (!Number.isSafeInteger(frame) || frame < 0 || frame > lastFrame()) { notify(`帧号应为 0 到 ${lastFrame()} 的整数。`, "warning"); return; }
    void seekFrame(frame);
  };
  ui["jump-button"].addEventListener("click", jump);
  ui["frame-number"].addEventListener("keydown", event => { if (event.key === "Enter") { event.preventDefault(); jump(); } });
  ui["playback-rate"].addEventListener("change", () => state.videos.forEach(video => { video.playbackRate = Number(ui["playback-rate"].value); }));
  ui["retry-preview"].addEventListener("click", () => {
    if (!state.recording) return;
    const key = `${keyOf(state.recording)}:${state.dataset.signature}`; if (state.previewCache.get(key)?.failed) state.previewCache.delete(key);
    void preparePreview();
  });
  ui["jpeg-fallback"].addEventListener("click", () => { void enableJpeg(); });
  ui["load-sample"].addEventListener("click", () => { void loadSample(); });
  ui["zoom-backdrop"].addEventListener("click", closeZoom);
  ui["open-import"].addEventListener("click", () => showTaskDialog("import"));
  ui["open-export"].addEventListener("click", openExport);
  ui["show-export-task"].addEventListener("click", () => showTaskDialog("export"));
  for (const kind of ["import", "export", "clean"]) {
    ui[`close-${kind}`].addEventListener("click", () => ui[`${kind}-dialog`].close());
    ui[`${kind}-dialog`].addEventListener("close", () => { stopTaskWatcher(kind); if (state.tasks[kind]?.active) notify("已停止显示任务进度，服务端任务可能仍在执行。重新打开窗口可继续查询，不会重复提交。"); });
    ui[`resume-${kind}`].addEventListener("click", () => { const task = state.tasks[kind]; if (task) void watchTask(kind, task); });
  }
  ui["import-form"].addEventListener("submit", event => {
    event.preventDefault(); if (!state.project || !ui["import-form"].reportValidity()) return;
    const source = ui["import-source"].value.trim(), name = ui["import-name"].value.trim(), prompt = ui["import-prompt"].value.trim();
    if (!source || !name || !prompt) { jobProgress("import", 0, "请填写来源、名称和完整任务文本。", true); return; }
    if (!source.startsWith("/") && !/^https:\/\//i.test(source)) { jobProgress("import", 0, "仅支持服务端本地绝对路径或公开 HTTPS 链接。", true); return; }
    invalidateReport(); void startTask("import", `${projectPath()}/imports`, { source, name, prompt });
  });
  ui["register-form"].addEventListener("submit", async event => {
    event.preventDefault(); if (state.registering || !ui["register-form"].reportValidity()) return;
    const path = ui["register-path"].value.trim(), name = ui["register-name"].value.trim(); if (!path || !name) return;
    const scope = state.projectContext;
    state.registering = true; controls();
    try { await api("/api/datasets", { method: "POST", body: { path, name } }); if (scope !== state.projectContext) return; ui["register-status"].textContent = "已全局注册，但未绑定任何任务。请关闭窗口，点击「从已注册录像中勾选加入」。"; ui["register-form"].reset(); }
    catch (error) { if (scope === state.projectContext) ui["register-status"].textContent = `注册失败：${error.message}`; }
    finally { state.registering = false; controls(); }
  });
  ui["export-form"].addEventListener("submit", event => {
    event.preventDefault(); if (!ui["export-form"].reportValidity() || state.tasks.export?.active) return;
    const blocked = exportBlocked(state.exportSnapshot), name = ui["export-name"].value.trim();
    if (blocked || !name) { jobProgress("export", 0, blocked || "请填写数据集名称。", true); return; }
    if (!state.exportOwner || state.exportOwner.projectId !== state.project.id || state.exportOwner.revision !== state.project.revision || state.exportOwner.selection !== selectionKey(selectedRecordings())) { jobProgress("export", 0, "任务或选集已变化，请关闭窗口后重新确认。", true); return; }
    const mode = ui["export-mode"].value;
    if (mode === "training" && (!validReport() || !state.report.can_export)) { jobProgress("export", 0, "审核训练需要当前任务、选集且 can_export=true 的有效报告。请重新清理。", true); return; }
    const recordings = refs(state.exportSnapshot);
    ui["export-result"].hidden = true; void startTask("export", `${projectPath()}/exports`, { name, mode, recordings, ...(mode === "training" ? { report_id: state.report.id } : {}) });
  });
  const TRAIN_IMAGE = "crpi-7jrjbol4njy0bha6.cn-wulanchabu.personal.cr.aliyuncs.com/scau-lab402/tron2_openpi_train:pi05-v6";
  function trainingCommand() {
    const number = (id, fallback) => { const value = ui[id].valueAsNumber; return Number.isFinite(value) ? value : fallback; };
    const exp = /^[A-Za-z0-9_-]+$/.test(ui["train-exp"].value.trim()) ? ui["train-exp"].value.trim() : "lychee_exp";
    const args = ["--data-dir /data --repo-id input --weight /models/openpi-assets/checkpoints/pi_base/params --output-dir /data/output",
      `--exp ${exp} --physical-dim 18 --prompt-from-task`];
    if (ui["train-subtask"].checked) args.push(`--subtask-dropout ${number("train-subtask-p", 0.5)}`);
    if (ui["train-use-noise"].checked) args.push(`--state-noise ${number("train-noise", 0.1)}`);
    if (ui["train-trim"].checked) args.push("--trim-cut-tails");
    if (ui["train-fsdp"].checked) args.push("--fsdp-devices 4 --mem-fraction 0.75");
    args.push(`--steps ${number("train-steps", 30000)} --save-interval ${number("train-save", 5000)} --batch-size ${number("train-batch", 32)} --action-horizon 50`);
    if (ui["train-rtc"].checked) args.push("--rtc-delay 10");
    args.push("--overwrite");
    return args.join(" ");
  }
  function renderTraining() {
    ui["training-image"].textContent = TRAIN_IMAGE;
    ui["train-subtask-p"].disabled = !ui["train-subtask"].checked;
    ui["train-noise"].disabled = !ui["train-use-noise"].checked;
    ui["training-command"].value = trainingCommand();
  }
  function handoff() {
    const task = state.tasks.export, result = task?.result;
    if (!task || !currentTask("export", task) || task.active || !task.id || !task.request.report_id || task.request.mode !== "training" || result?.mode !== "training" || !result.id || !result.split_directories?.train) return null;
    return { format: "scau402-training-handoff-v1", status: "not_submitted", project_id: task.projectId, project_name: task.projectName,
      report_id: task.request.report_id, export_id: result.id, export_job: task.id, recordings: task.request.recordings,
      train_directory: result.split_directories.train, image: TRAIN_IMAGE, entrypoint: ui["training-entrypoint"].textContent, arguments: trainingCommand() };
  }
  ui["open-training"].addEventListener("click", () => {
    renderTraining(); const data = handoff();
    ui["handoff-status"].textContent = data ? `${data.project_name} · 已审核导出 ${data.export_id}\n上传训练分区：${data.train_directory}\n尚未提交 GPU 作业。` : "当前会话尚无此任务可交接的训练分区。可先查看指南；要生成清单，请完成 04 清理、05 审核训练导出，并包含 train 划分。完整归档不用于交接。";
    ui["handoff-download"].hidden = !data; ui["training-dialog"].showModal();
  });
  ui["handoff-download"].addEventListener("click", () => {
    const data = handoff(); if (!data || !ui["training-form"].reportValidity()) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], {type:"application/json"}));
    const link = node("a"); link.href = url; link.download = `训练交接_${data.export_id}.json`; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  ui.workflow.addEventListener("click", event => {
    const button = event.target.closest("button[data-step]"); if (!button) return;
    const step = Number(button.dataset.step);
    const hint = message => { notify(message, "warning"); ui.notice.scrollIntoView({block:"center"}); };
    if (step >= 2 && step <= 5 && !state.project) { hint("请先在左侧选择任务，或点 01 定义任务。"); return; }
    if (step === 3 && (!state.doc || state.loading)) { hint("请先点击左侧一条录像并等待载入；没有录像时，点 02 导入。"); return; }
    if (step === 5 && !state.tasks.export?.active && exportBlocked()) { hint(exportBlocked()); return; }
    const target = ui[["", "create-project", "open-import", "annotation-panel", "open-clean", "open-export", "open-training"][step]];
    if (target.disabled) { hint("当前操作尚在进行，请等待完成后再打开这一步。"); return; }
    ui.workflow.querySelector("[aria-current]")?.removeAttribute("aria-current"); button.setAttribute("aria-current", "step");
    if (step === 3) { target.scrollIntoView({block:"start"}); ui["interval-subtask"].focus({preventScroll:true}); }
    else target.click();
  });
  ui["close-training"].addEventListener("click", () => ui["training-dialog"].close());
  ui["training-form"].addEventListener("input", renderTraining);
  ui["training-form"].addEventListener("submit", event => event.preventDefault());
  ui["training-dialog"].querySelectorAll("[data-copy]").forEach(button => button.addEventListener("click", async () => {
    const source = ui[button.dataset.copy], label = button.textContent;
    try { await navigator.clipboard.writeText(source.value ?? source.textContent); button.textContent = "已复制"; }
    catch { source.select?.(); button.textContent = "请手动复制"; }
    setTimeout(() => { button.textContent = label; }, 1500);
  }));
  // AI labelling. The server enforces every gate (exam, no overwrite, human accept); the dialog mirrors them.
  const DRAFT_STATUS = { pending: "待确认", edited: "人工改过 · 待确认", edited_reviewed: "人工改过 · 已审核", accepted: "已接受", rejected: "已驳回" };
  const auto = { status: null, demos: [], dirty: false, busy: false, controller: null };
  const autoPath = () => `${projectPath()}/autolabel`;
  function autoMessage(text, type = "info") { ui["autolabel-status"].textContent = text; ui["autolabel-status"].dataset.type = type; }
  function autoControls() {
    const ready = Boolean(auto.status?.ready);
    ui["autolabel-fields"].disabled = auto.busy;
    ui["autolabel-exam"].disabled = auto.busy || auto.dirty || !auto.status?.rule.script || !auto.status?.rule.demos.length;
    ui["autolabel-run"].disabled = auto.busy || auto.dirty || !ready || !state.selected.size;
    ui["autolabel-add-demo"].disabled = auto.busy || !state.recording;
    ui["autolabel-run-gate"].textContent = auto.dirty ? "规则有未保存的修改：先保存，再考试和生成草稿。"
      : ready ? `已通过考试。左侧已勾选 ${state.selected.size} 条录像；已有人工标注或已审核的会自动跳过。` : `暂不能生成草稿：${auto.status?.reason || "请先完成规则、示范和考试"}`;
  }
  function renderDemos() {
    ui["autolabel-demos"].replaceChildren();
    if (!auto.demos.length) ui["autolabel-demos"].append(node("li", "还没有示范。先在编辑器里亲手标好一条录像、勾选「已人工确认」并保存，再把它设为示范。建议 3 条以上，覆盖不同情况。", "empty"));
    for (const demo of auto.demos) {
      const info = auto.status?.demos.find(d => keyOf(d) === keyOf(demo));
      const li = node("li"), remove = node("button", "移除", "text-button"); remove.type = "button";
      remove.addEventListener("click", () => { auto.demos = auto.demos.filter(d => keyOf(d) !== keyOf(demo)); auto.dirty = true; renderDemos(); autoControls(); });
      const label = !info ? "未保存" : info.problem ? `不可用：${info.problem}` : `${info.intervals} 段 · ${OUTCOMES[info.outcome]} · 已审核`;
      li.append(node("strong", demo.name), node("span", label, info?.problem ? "warn" : "hint"), remove);
      ui["autolabel-demos"].append(li);
    }
  }
  function renderExam(exam) {
    ui["autolabel-exam-result"].replaceChildren();
    if (!exam) { ui["autolabel-exam-result"].append(node("p", "还没有考试记录。", "empty")); return; }
    const rule = auto.status?.rule;
    const stale = rule && (exam.rule_revision !== rule.revision || exam.script !== rule.script);
    ui["autolabel-exam-result"].append(node("p", `${exam.passed ? "通过" : "没有通过"} · 规则 r${exam.rule_revision} · ${exam.script} · ${new Date(exam.created_at).toLocaleString()}${stale ? "（规则已改，需要重新考试）" : ""}`, exam.passed && !stale ? "pass" : "warn"));
    const table = node("table"), head = node("tr");
    for (const title of ["示范", "阶段一致", "用途一致", "边界偏差（平均 / 最大，帧）", "整体结果", "结论"]) head.append(node("th", title));
    table.append(head);
    for (const row of exam.demos) {
      const tr = node("tr"), pct = v => v === undefined ? "—" : `${(v * 100).toFixed(1)}%`;
      tr.append(node("td", row.name), node("td", pct(row.frame_agreement)), node("td", pct(row.usage_agreement)),
        node("td", row.boundary_mean === undefined ? "—" : `${row.boundary_mean} / ${row.boundary_max}`),
        node("td", row.outcome_draft ? `示范 ${OUTCOMES[row.outcome_gold]} · 脚本 ${OUTCOMES[row.outcome_draft]}` : "—"),
        node("td", row.passed ? "通过" : row.failures.join("；"), row.passed ? "pass" : "warn"));
      table.append(tr);
    }
    ui["autolabel-exam-result"].append(table);
  }
  function renderRun(result) {
    ui["autolabel-run-result"].replaceChildren();
    if (!result) return;
    ui["autolabel-run-result"].append(node("p", `写入草稿 ${result.written.length} 条 · 跳过 ${result.skipped.length} 条 · 出错 ${result.errors.length} 条`, result.errors.length ? "warn" : "pass"));
    const list = node("ul");
    for (const row of [...result.errors, ...result.skipped].slice(0, 30)) list.append(node("li", `${row.name}：${row.why}`));
    if (list.childElementCount) ui["autolabel-run-result"].append(list);
  }
  function renderDrafts() {
    const drafts = auto.status?.drafts || [], filter = ui["autolabel-filter"].value;
    const counts = auto.status?.counts || {};
    ui["autolabel-counts"].textContent = Object.keys(counts).length ? Object.entries(counts).map(([k, v]) => `${DRAFT_STATUS[k]} ${v}`).join(" · ") : "还没有草稿。";
    const shown = drafts.filter(d => filter === "all" || (filter === "open" ? ["pending", "edited"].includes(d.status) : d.status === filter));
    ui["autolabel-drafts"].replaceChildren();
    if (!shown.length) ui["autolabel-drafts"].append(node("p", "没有符合条件的草稿。", "empty"));
    for (const draft of shown.slice(0, 200)) {
      const box = node("details", undefined, "autolabel-draft"), summary = node("summary");
      summary.append(node("strong", draft.name), node("span", DRAFT_STATUS[draft.status], `badge ${draft.status}`), node("small", draft.summary));
      box.append(summary);
      box.addEventListener("toggle", () => {
        if (!box.open || box.querySelector(".draft-body")) return;
        const body = node("div", undefined, "draft-body");
        body.append(node("p", `${draft.intervals} 段 · 整体 ${OUTCOMES[draft.outcome]} · 划分 ${draft.split} · 规则 r${draft.rule_revision} · revision ${draft.revision}`, "hint"));
        if (draft.sheet) { const img = node("img"); img.alt = `${draft.name} 核对图`; img.src = sameOrigin(draft.sheet); body.append(img); }
        else body.append(node("p", "没有核对图，请在编辑器里看视频确认。", "warn"));
        const actions = node("div", undefined, "button-group");
        const open = node("button", "在编辑器打开"); open.type = "button";
        open.addEventListener("click", () => {
          const recording = state.recordings.find(r => keyOf(r) === keyOf(draft));
          if (!recording) { autoMessage("这条录像不在当前任务列表里，请刷新录像。", "error"); return; }
          ui["autolabel-dialog"].close(); void selectRecording(recording);
        });
        actions.append(open);
        if (["pending", "edited", "edited_reviewed"].includes(draft.status)) {
          const accept = node("button", "接受", "primary"), reject = node("button", "驳回"); accept.type = reject.type = "button";
          accept.addEventListener("click", () => void decideDraft(draft, "accept"));
          reject.addEventListener("click", () => { if (confirm(`驳回会清空「${draft.name}」的 AI 草稿，确定吗？`)) void decideDraft(draft, "reject"); });
          actions.prepend(accept, reject);
        }
        body.append(actions); box.append(body);
      });
      ui["autolabel-drafts"].append(box);
    }
    if (shown.length > 200) ui["autolabel-drafts"].append(node("p", `只显示前 200 条，共 ${shown.length} 条。`, "hint"));
  }
  function renderAutolabel(full) {
    const { rule, scripts, exam } = auto.status;
    if (full) {
      ui["autolabel-text"].value = rule.text;
      const none = node("option", "请选择脚本"); none.value = "";
      ui["autolabel-script"].replaceChildren(none, ...scripts.map(s => { const o = node("option", `${s.kind === "bundled" ? "平台自带" : "本机"} · ${s.name}`); o.value = s.id; return o; }));
      ui["autolabel-script"].value = rule.script;
      ui["autolabel-params"].value = Object.keys(rule.params).length ? JSON.stringify(rule.params, null, 2) : "";
      ui["autolabel-frame"].value = rule.thresholds.frame_agreement; ui["autolabel-usage"].value = rule.thresholds.usage_agreement;
      ui["autolabel-boundary"].value = rule.thresholds.boundary_frames; ui["autolabel-outcome"].checked = rule.thresholds.outcome_match;
      ui["autolabel-every"].value = rule.validation_every;
      auto.demos = rule.demos.map(d => ({ ...d, name: auto.status.demos.find(x => keyOf(x) === keyOf(d))?.name || d.dataset_id }));
      auto.dirty = false;
    }
    ui["autolabel-script-doc"].textContent = scripts.find(s => s.id === ui["autolabel-script"].value)?.description || "";
    renderDemos(); renderExam(exam); renderDrafts(); autoControls();
  }
  async function loadAutolabel(full) {
    const project = state.project;
    if (!project) return;
    try {
      const data = await api(autoPath());
      if (project !== state.project) return;
      auto.status = data; renderAutolabel(full || !auto.dirty);
    } catch (error) { autoMessage(`读取 AI 标注设置失败：${error.message}`, "error"); }
  }
  async function autoJob(kind, path, body, done) {
    auto.busy = true; auto.controller = new AbortController(); autoControls();
    try {
      const job = await api(path, { method: "POST", body, signal: auto.controller.signal });
      const result = await pollJob(job.id, auto.controller.signal, (p, m, failed) => jobProgress(kind, p, m, failed));
      jobProgress(kind, 100, "已完成"); await done(result);
    } catch (error) {
      if (error.name !== "AbortError") { jobProgress(kind, 0, `失败：${error.message}`, true); autoMessage(error.message, "error"); }
    } finally { auto.busy = false; auto.controller = null; await loadAutolabel(false); }
  }
  async function reloadIfShown(rows) {
    await refreshRecordings();
    const current = state.recording && rows.some(r => keyOf(r) === keyOf(state.recording));
    if (!current) return;
    const fresh = state.recordings.find(r => keyOf(r) === keyOf(state.recording));
    if (isDirty()) notify("当前打开的录像有 AI 草稿或确认结果更新，但你有未保存的修改；保存前请先重新载入核对。", "warning");
    else if (fresh) await selectRecording(fresh, true);
  }
  async function decideDraft(draft, decision) {
    auto.busy = true; autoControls();
    try {
      await api(`${autoPath()}/decisions`, { method: "POST", body: { dataset_id: draft.dataset_id, episode_index: draft.episode_index, decision, revision: draft.revision } });
      autoMessage(`${draft.name}：${decision === "accept" ? "已接受，标为人工审核" : "已驳回，草稿已清空"}`, "success");
      await reloadIfShown([draft]);
    } catch (error) { autoMessage(`${draft.name}：${error.message}`, "error"); }
    finally { auto.busy = false; await loadAutolabel(false); }
  }
  ui["open-autolabel"].addEventListener("click", () => {
    if (!state.project) return;
    autoMessage(""); ui["autolabel-exam-progress"].hidden = ui["autolabel-run-progress"].hidden = true; renderRun(null);
    ui["autolabel-dialog"].showModal(); void loadAutolabel(true);
  });
  ui["close-autolabel"].addEventListener("click", () => {
    if (auto.dirty && !confirm("规则有未保存的修改，关闭后会丢失，确定吗？")) return;
    ui["autolabel-dialog"].close();
  });
  ui["autolabel-dialog"].addEventListener("cancel", event => { if (auto.dirty && !confirm("规则有未保存的修改，关闭后会丢失，确定吗？")) event.preventDefault(); });
  ui["autolabel-dialog"].addEventListener("close", () => { auto.dirty = false; });
  ui["autolabel-form"].addEventListener("input", () => { auto.dirty = true; ui["autolabel-script-doc"].textContent = auto.status?.scripts.find(s => s.id === ui["autolabel-script"].value)?.description || ""; autoControls(); });
  ui["autolabel-add-demo"].addEventListener("click", () => {
    const r = state.recording;
    if (!r) return;
    if (!auto.demos.some(d => keyOf(d) === keyOf(r))) auto.demos.push({ dataset_id: r.dataset_id, episode_index: r.episode_index, name: r.name });
    if (!state.doc?.reviewed || isDirty()) autoMessage("提醒：这条录像需要人工标好、勾选「已人工确认」并保存后，才能当示范。", "warning");
    auto.dirty = true; renderDemos(); autoControls();
  });
  ui["autolabel-form"].addEventListener("submit", async event => {
    event.preventDefault();
    let params;
    try { params = ui["autolabel-params"].value.trim() ? JSON.parse(ui["autolabel-params"].value) : {}; }
    catch { autoMessage("脚本参数不是合法的 JSON。", "error"); return; }
    if (!params || typeof params !== "object" || Array.isArray(params)) { autoMessage("脚本参数必须是 JSON 对象，例如 {\"a\": 1}。", "error"); return; }
    const rule = auto.status.rule;
    const body = { revision: rule.revision, text: ui["autolabel-text"].value, script: ui["autolabel-script"].value, params,
      thresholds: { frame_agreement: ui["autolabel-frame"].valueAsNumber, usage_agreement: ui["autolabel-usage"].valueAsNumber,
        boundary_frames: ui["autolabel-boundary"].valueAsNumber, outcome_match: ui["autolabel-outcome"].checked },
      validation_every: ui["autolabel-every"].valueAsNumber, demos: refs(auto.demos) };
    auto.busy = true; autoControls();
    try {
      await api(autoPath(), { method: "PUT", body }); auto.dirty = false;
      autoMessage(`已保存规则 r${rule.revision + 1}。改过规则后需要重新考试。`, "success");
    } catch (error) { autoMessage(`保存失败：${error.message}`, "error"); }
    finally { auto.busy = false; await loadAutolabel(!auto.dirty); }
  });
  ui["autolabel-exam"].addEventListener("click", () => void autoJob("autolabel-exam", `${autoPath()}/exam`, undefined,
    async exam => autoMessage(exam.passed ? "考试通过，可以批量生成草稿。" : "考试没有通过：看下表哪里不一致，改脚本、参数或示范后再考。", exam.passed ? "success" : "warning")));
  ui["autolabel-run"].addEventListener("click", () => {
    const rows = refs(selectedRecordings());
    if (!rows.length || !confirm(`对 ${rows.length} 条勾选录像生成 AI 草稿？已有人工标注、已审核的录像和示范会自动跳过。`)) return;
    void autoJob("autolabel-run", `${autoPath()}/run`, { recordings: rows }, async result => {
      renderRun(result); autoMessage(`写入 ${result.written.length} 条草稿，请在下方逐条确认。`, "success");
      await reloadIfShown(result.written);
    });
  });
  ui["autolabel-filter"].addEventListener("change", renderDrafts);
  document.addEventListener("keydown", event => {
    if (state.zoom && event.key === "Escape") { event.preventDefault(); closeZoom(); return; }
    if (state.zoom && event.key === "Tab") {
      const buttons = [...state.zoom.querySelectorAll("button")], index = buttons.indexOf(document.activeElement); event.preventDefault();
      buttons[(index + (event.shiftKey ? -1 : 1) + buttons.length) % buttons.length].focus(); return;
    }
    const typing = event.target.closest("input, textarea, select, [contenteditable]:not([contenteditable='false'])");
    if ((event.ctrlKey || event.metaKey) && !event.altKey && event.key.toLowerCase() === "z" && !typing && !document.querySelector("dialog[open]")) { event.preventDefault(); undo(); return; }
    if (event.ctrlKey || event.metaKey || event.altKey || event.isComposing || typing || document.querySelector("dialog[open]")) return;
    if (event.code === "Space" && event.target.closest("button, a, summary")) return;
    if (!state.recording?.length || state.loading) return;
    if (event.code === "Space") { event.preventDefault(); if (!event.repeat) void togglePlayback(); }
    else if (event.key === "ArrowLeft" || event.key === "ArrowRight") { event.preventDefault(); if (!event.repeat) void seekFrame(state.targetFrame + (event.key === "ArrowLeft" ? -1 : 1)); }
    else if (["i", "o"].includes(event.key.toLowerCase())) { event.preventDefault(); if (!event.repeat) void markBoundary(event.key.toLowerCase() === "i" ? "interval-start" : "interval-end"); }
    else if (/^(Digit|Numpad)[1-9]$/.test(event.code)) {
      event.preventDefault(); if (event.repeat) return;
      const subtask = state.project?.subtasks[Number(event.code.at(-1)) - 1];
      const lane = event.shiftKey ? (state.lane === "left" ? "right" : "left") : state.lane;
      cutAt(lane, subtask, state.playing ? currentClockFrame() : state.frame);
    }
    else if (["a", "d"].includes(event.key.toLowerCase())) { event.preventDefault(); setLane(event.key.toLowerCase() === "a" ? "left" : "right"); }
    else if (event.key.toLowerCase() === "p") { event.preventDefault(); if (!event.repeat) markPerturbation(state.playing ? currentClockFrame() : state.frame); }
    else if (event.key === "Delete" || event.key === "Backspace") { if (state.editingId) { event.preventDefault(); deleteSelected(); } }
    else if (event.key === "Escape" && state.perturbStart !== null) { event.preventDefault(); cancelPerturbation(); }
    else if (event.key === "Escape" && state.editingId) { event.preventDefault(); resetForm(); renderIntervals(); }
  });
  window.addEventListener("beforeunload", event => { if (isDirty() || projectFormDirty() || state.projectBusy) { event.preventDefault(); event.returnValue = ""; } });
  document.addEventListener("visibilitychange", () => { if (document.hidden && (state.playing || state.starting)) void seekFrame(currentClockFrame()); });
  window.addEventListener("pagehide", () => { state.contextAbort?.abort(); state.previewAbort?.abort(); auto.controller?.abort(); for (const kind of ["import", "export", "clean"]) stopTaskWatcher(kind); disposeMedia(); });
  async function initialize() {
    emptyCameras(); resetForm(); renderIntervals(); controls();
    // Startup is read-only; import, annotation writes and exports require user action.
    renderProject(); renderRecordings();
    await Promise.allSettled([refreshProjects(), (async () => {
      try {
        const health = await api("/api/health"); if (health?.status !== "ok") throw new Error("服务状态异常");
        ui["health-status"].textContent = `本地服务在线 · ${health.version ?? ""}`; ui["storage-path"].textContent = health.storage || "";
      } catch (error) { ui["health-status"].textContent = "本地服务连接失败"; ui["storage-path"].textContent = error.message; }
    })()]);
  }
  void initialize();
})();