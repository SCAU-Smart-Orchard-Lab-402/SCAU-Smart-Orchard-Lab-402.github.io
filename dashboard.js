(() => {
  const root = document.querySelector("[data-dashboard]");
  if (!root) return;

  const SNAPSHOT_URL = "data/lab-stats.json";
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const $ = (selector) => document.querySelector(selector);

  const STATUS_LABEL = { success: "成功", stopped: "手动停止", failed: "失败" };
  const PHASE_COLOR = {
    approach: "#5ccfc4", hold_branch: "#b39bff", grasp: "#8ab4ff", observe: "#f3b85a",
    place: "#b5e86b", recovery: "#ff8f6b", reset: "#8d9bb3", idle: "rgba(131, 243, 170, 0.22)", failure: "#e2475b",
  };
  const phaseGradient = (segments) => {
    let at = 0;
    const stops = segments.map((seg) => {
      const color = PHASE_COLOR[seg.subtask] || PHASE_COLOR.idle;
      const stop = `${color} ${(at * 100).toFixed(2)}% ${((at + seg.frac) * 100).toFixed(2)}%`;
      at += seg.frac;
      return stop;
    });
    return `linear-gradient(to top, ${stops.join(", ")})`;
  };

  const formatTime = (iso, withDate = false) => {
    const date = new Date(iso);
    const time = date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });
    if (!withDate) return time;
    return `${date.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" })} ${time}`;
  };

  const formatMinutes = (minutes) => {
    if (minutes >= 60) {
      const h = Math.floor(minutes / 60);
      const m = Math.round(minutes % 60);
      return m ? `${h} 时 ${m} 分` : `${h} 时`;
    }
    return `${Math.round(minutes)} 分`;
  };

  const element = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  const countUp = (node) => {
    const target = Number(node.dataset.target);
    const decimals = Number(node.dataset.decimals || 0);
    if (reduceMotion || !Number.isFinite(target)) {
      node.textContent = target.toFixed(decimals);
      return;
    }
    const start = performance.now();
    const duration = 1200;
    const tick = (now) => {
      const t = Math.min(1, (now - start) / duration);
      const eased = 1 - Math.pow(1 - t, 3);
      node.textContent = (target * eased).toFixed(decimals);
      if (t < 1) requestAnimationFrame(tick);
    };
    requestAnimationFrame(tick);
  };

  const renderKpis = (stats) => {
    const { totals } = stats;
    const reviewedPct = totals.recordings ? (100 * totals.reviewed) / totals.recordings : 0;
    const cards = [
      { label: "示范录像", en: "RECORDINGS", value: totals.recordings, unit: "条",
        note: `完整性校验通过 ${totals.verified} 条` },
      { label: "有效时长", en: "DURATION", value: totals.duration_s / 60, decimals: 1, unit: "分钟",
        note: `单条 ${Math.round(totals.duration_min_s)}–${Math.round(totals.duration_max_s)} 秒` },
      { label: "原始数据", en: "RAW MCAP", value: totals.size_gb, decimals: 1, unit: "GB",
        note: `${totals.cameras} 路相机 · 30 fps` },
      { label: "标注审核", en: "REVIEWED", value: reviewedPct, decimals: 0, unit: "%",
        note: `${totals.reviewed} / ${totals.recordings} 条 · 可训练 ${totals.trainable} 条`, ring: reviewedPct },
    ];

    const grid = $("[data-kpis]");
    grid.replaceChildren(
      ...cards.map((card) => {
        const node = element("article", "kpi-card");
        const head = element("div", "kpi-head");
        head.append(element("span", "", card.en), element("strong", "", card.label));
        const value = element("div", "kpi-value");
        const number = element("span", "kpi-number", "0");
        number.dataset.target = String(card.value);
        number.dataset.decimals = String(card.decimals || 0);
        value.append(number, element("small", "", card.unit));
        node.append(head, value, element("p", "kpi-note", card.note));
        if (card.ring !== undefined) {
          node.classList.add("has-ring");
          node.style.setProperty("--ring", `${Math.max(card.ring, 0.0001)}`);
        }
        return node;
      }),
    );
  };

  const renderFlow = (stats) => {
    const stages = stats.pipeline;
    const frontier = stages.findIndex((stage) => stage.value === 0);
    const list = $("[data-flow]");

    list.replaceChildren(
      ...stages.map((stage, index) => {
        const state = frontier === -1 || index < frontier ? "done" : index === frontier ? "active" : "todo";
        const item = element("li", `flow-node is-${state}`);
        item.append(
          element("span", "flow-index", String(index + 1).padStart(2, "0")),
          element("small", "flow-en", stage.en),
          element("strong", "flow-label", stage.label),
        );
        const value = element("span", "flow-value");
        value.append(
          element("b", "", state === "todo" ? "—" : String(stage.value)),
          element("i", "", state === "done" ? "条" : state === "active" ? "进行中" : "待开始"),
        );
        item.append(value);
        if (index < stages.length - 1) {
          const link = element("span", `flow-link is-${index + 1 <= frontier || frontier === -1 ? "live" : "idle"}`);
          link.setAttribute("aria-hidden", "true");
          for (let i = 0; i < 3; i += 1) link.append(element("span", "flow-particle"));
          item.append(link);
        }
        return item;
      }),
    );

    $("[data-flow-frontier]").textContent =
      frontier === -1 ? "全部阶段已完成" : `当前阶段 · ${stages[frontier].label}`;
  };

  const renderRibbon = (stats) => {
    const episodes = stats.episodes.filter((ep) => ep.recorded_at && ep.duration_s);
    const ribbon = $("[data-ribbon]");
    const axis = $("[data-ribbon-axis]");
    const tooltip = $("[data-ribbon-tooltip]");
    if (!episodes.length) {
      ribbon.replaceChildren(element("p", "ribbon-empty", "暂无录像"));
      return;
    }

    const times = episodes.map((ep) => new Date(ep.recorded_at).getTime());
    const pad = 8 * 60 * 1000;
    const t0 = Math.min(...times) - pad;
    const t1 = Math.max(...times) + pad;
    const maxDuration = Math.max(...episodes.map((ep) => ep.duration_s));
    const position = (t) => ((t - t0) / (t1 - t0)) * 100;

    ribbon.replaceChildren(
      ...episodes.map((ep, index) => {
        const broken = !ep.verified || ep.imported === false;
        const bar = element("button", `ribbon-bar${ep.outcome === "failure" ? " is-failure" : ""}${broken ? " is-broken" : ""}`);
        if (ep.segments && ep.segments.length) bar.style.background = phaseGradient(ep.segments);
        bar.type = "button";
        bar.style.left = `${position(times[index])}%`;
        bar.style.height = `${28 + 72 * (ep.duration_s / maxDuration)}%`;
        bar.style.setProperty("--delay", `${index * 12}ms`);
        bar.setAttribute("aria-label", `${ep.name}，时长 ${ep.duration_s.toFixed(1)} 秒`);
        const show = () => {
          const status = ep.imported === false ? "关节数据断档，未导入" : ep.outcome ? (ep.outcome === "success" ? "成功" : "失败（不进入训练）") : "待标注";
          const labels = Object.fromEntries(stats.subtasks.map((task) => [task.id, task.label]));
          const phases = (ep.segments || []).map((seg) => labels[seg.subtask]).filter((label, i, all) => label && label !== all[i - 1]);
          const cams = Object.values(ep.camera_hz || {}).map((hz) => Math.round(hz)).join(" / ");
          tooltip.replaceChildren(
            element("strong", "", formatTime(ep.recorded_at, true)),
            element("span", "", `时长 ${ep.duration_s.toFixed(1)} 秒 · ${ep.size_mb} MB`),
            element("span", "", `三路相机 ${cams} Hz`),
            ...(phases.length ? [element("span", "", `左臂：${phases.join(" → ")}`)] : []),
            element("em", "", ep.verified ? status : "文件校验未通过"),
          );
          tooltip.hidden = false;
          tooltip.style.left = `${Math.min(Math.max(position(times[index]), 8), 92)}%`;
        };
        bar.addEventListener("mouseenter", show);
        bar.addEventListener("focus", show);
        bar.addEventListener("mouseleave", () => { tooltip.hidden = true; });
        bar.addEventListener("blur", () => { tooltip.hidden = true; });
        return bar;
      }),
    );

    const ticks = [];
    const firstHour = new Date(t0);
    firstHour.setMinutes(0, 0, 0);
    for (let t = firstHour.getTime() + 3600e3; t < t1; t += 3600e3) {
      const tick = element("span", "", formatTime(new Date(t).toISOString()));
      tick.style.left = `${position(t)}%`;
      ticks.push(tick);
    }
    axis.replaceChildren(...ticks);

    $("[data-ribbon-range]").textContent =
      `${formatTime(episodes[0].recorded_at, true)} – ${formatTime(episodes.at(-1).recorded_at)} · ${episodes.length} 条`;

    const legend = $("[data-legend]");
    const swatch = (label, color, title) => {
      const item = element("li", "", label);
      item.style.setProperty("--swatch", color);
      if (title) item.title = title;
      return item;
    };
    legend.replaceChildren(
      ...stats.subtasks.map((task) => swatch(task.label, PHASE_COLOR[task.id] || PHASE_COLOR.idle, "左臂（采摘臂）该阶段在录像中的时长占比")),
      swatch("空闲", PHASE_COLOR.idle),
      swatch("失败 · 排除", PHASE_COLOR.failure, "空抓或未完成，不进入训练"),
    );
    if (stats.annotation && stats.annotation.method) {
      $("[data-ribbon-range]").textContent += ` · 柱内颜色为左臂各阶段占比`;
    }
  };

  const renderRuns = (stats) => {
    const { runs, summary, note } = stats.training;
    const maxMinutes = Math.max(...runs.map((run) => run.minutes), 1);
    $("[data-runs]").replaceChildren(
      ...runs.map((run) => {
        const item = element("li", `run is-${run.status}`);
        const title = element("div", "run-title");
        title.append(element("span", "run-dot"), element("strong", "", run.label), element("span", "run-model", run.model));
        const bar = element("div", "run-bar");
        const fill = element("span", "");
        fill.style.width = `${8 + 92 * (Math.log1p(run.minutes) / Math.log1p(maxMinutes))}%`;
        bar.append(fill);
        const meta = element("div", "run-meta");
        meta.append(element("span", "", STATUS_LABEL[run.status] || run.status), element("span", "", formatMinutes(run.minutes)));
        item.append(title, bar, meta);
        return item;
      }),
    );
    $("[data-runs-summary]").textContent =
      `${summary.total} 次 · 成功 ${summary.success || 0} · 停止 ${summary.stopped || 0} · 失败 ${summary.failed || 0}`;
    $("[data-runs-note]").textContent = note || "";
  };

  const renderEval = (stats) => {
    const box = $("[data-eval]");
    if (stats.evaluation.length) {
      const best = Math.min(...stats.evaluation.map((row) => row.arm_deg));
      const list = element("ul", "eval-list");
      list.append(...stats.evaluation.map((row) => {
        const item = element("li", row.arm_deg === best ? "is-best" : "");
        item.append(
          element("strong", "", row.checkpoint),
          element("span", "", `手臂误差 ${row.arm_deg.toFixed(2)}°`),
          element("span", "", `首帧 ${row.first_step_deg.toFixed(2)}°`),
          element("span", "", `夹爪 ${row.gripper_pct}%`),
        );
        return item;
      }));
      const note = stats.evaluation_note || {};
      box.replaceChildren(
        element("p", "eval-caption", note.source || "离线验证"),
        list,
        element("p", "eval-pending", note.real_robot || "真机成功率尚未测试。"),
      );
      return;
    }
    if (!stats.evaluation.length) {
      const empty = element("div", "eval-empty");
      empty.append(
        element("span", "eval-ring"),
        element("strong", "", "尚无真机评测"),
        element("p", "", "完成标注、训练后，将在这里发布成功、空抓、滑落与恢复的分项结果。"),
      );
      box.replaceChildren(empty);
    }
  };

  const render = (stats) => {
    renderKpis(stats);
    renderFlow(stats);
    renderRibbon(stats);
    renderRuns(stats);
    renderEval(stats);

    const updated = formatTime(stats.generated_at, true);
    $("[data-stat-task]").textContent = `${stats.task.robot} · ${stats.task.name}`;
    $("[data-stat-updated]").textContent = `更新于 ${updated}`;
    $("[data-stat-meta]").textContent = `快照更新于 ${updated} · 只展示汇总统计，不公开原始录像与机器人信息。`;
    $("[data-stat-foot]").textContent = `数据来源：实验室数据平台公开快照（${stats.schema}）`;

    const animate = () => {
      root.classList.add("is-live");
      root.querySelectorAll(".kpi-number").forEach(countUp);
    };
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        animate();
        observer.disconnect();
      }
    }, { threshold: 0.2 });
    observer.observe(root);
  };

  fetch(SNAPSHOT_URL, { cache: "no-store" })
    .then((response) => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.json();
    })
    .then(render)
    .catch(() => {
      root.classList.add("is-error");
      $("[data-stat-meta]").textContent = "数据快照暂时无法读取。本地预览请在仓库目录运行 python3 -m http.server。";
    });
})();
