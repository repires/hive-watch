/* Hive Watch client — safe DOM rendering (no innerHTML with untrusted data) */
(() => {
  "use strict";

  const state = {
    snapshot: null,
    paused: false,
    tab: "overview",
    window: "24h",
    usageWin: "today",
    relayFilter: "all",
    relaySearch: "",
    prFilter: "all",
    taskView: "table",
    taskFilter: "all",
    taskSearch: "",
    lastDigestMd: "",
    lastCmd: "",
    etag: null,
    seenTaskKeys: null,
    newTaskKeys: new Set(),
    timerId: null,
  };

  // Port of the former server-side classify_prs(); order matters:
  // merged > closed > draft > needs-attention (label match) > active.
  function classifyPrs(items) {
    const groups = { open_needs_attention: [], open_draft: [], open_active: [], merged: [], closed: [] };
    for (const pr of items || []) {
      const prState = String(pr.state || "").toLowerCase();
      const isDraft = Boolean(pr.draft) || prState === "draft";
      const labels = (pr.labels || []).map((l) => String(l).toLowerCase());
      if (prState === "merged") groups.merged.push(pr);
      else if (prState === "closed") groups.closed.push(pr);
      else if (isDraft) groups.open_draft.push(pr);
      else if (labels.some((lbl) => ["changes-requested", "needs-decision", "blocked", "action-needed"].some((k) => lbl.includes(k)))) groups.open_needs_attention.push(pr);
      else groups.open_active.push(pr);
    }
    return groups;
  }

  function taskKey(t) {
    return `${t.relay || ""}|${t.ended_at || ""}|${t.ref || ""}`;
  }

  let announceTimer = null;
  function announce(msg, delay = 60) {
    const node = $("sr-status");
    if (!node) return;
    clearTimeout(announceTimer);
    announceTimer = setTimeout(() => { node.textContent = msg; }, delay);
  }

  const sectionMemo = new Map();
  function memo(key, deps, fn) {
    let sig;
    try { sig = JSON.stringify(deps); } catch { sig = null; }
    if (sig !== null && sectionMemo.get(key) === sig) return;
    sectionMemo.set(key, sig);
    fn();
  }

  function formatDuration(sec) {
    if (sec === null || sec === undefined) return "—";
    if (sec < 60) return `${sec}s`;
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    if (m < 60) return `${m}m ${String(s).padStart(2, "0")}s`;
    const h = Math.floor(m / 60);
    return `${h}h ${String(m % 60).padStart(2, "0")}m`;
  }

  const WINDOW_MS = {
    "24h": 24 * 3600 * 1000,
    "7d": 7 * 24 * 3600 * 1000,
    "30d": 30 * 24 * 3600 * 1000,
    "all": null,
  };

  function formatCompact(n) {
    if (n === null || n === undefined) return "—";
    if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
    if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
    if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
    return String(n);
  }

  function inSelectedWindow(iso) {
    const ms = WINDOW_MS[state.window];
    if (!ms) return true;
    if (!iso) return false;
    const t = Date.parse(iso);
    return !Number.isNaN(t) && (Date.now() - t) <= ms;
  }

  const $ = (id) => document.getElementById(id);

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = String(v);
      else if (k.startsWith("on") && typeof v === "function") {
        node.addEventListener(k.slice(2), v);
      } else {
        node.setAttribute(k, String(v));
      }
    }
    for (const ch of children) {
      if (ch === null || ch === undefined || ch === false) continue;
      node.appendChild(typeof ch === "string" ? document.createTextNode(ch) : ch);
    }
    return node;
  }

  function formatAgo(iso) {
    if (!iso) return "—";
    const t = Date.parse(iso);
    if (Number.isNaN(t)) return "—";
    const sec = Math.max(0, Math.floor((Date.now() - t) / 1000));
    if (sec < 60) return `${sec}s ago`;
    const min = Math.floor(sec / 60);
    if (min < 60) return `${min}m ago`;
    const hr = Math.floor(min / 60);
    if (hr < 48) return `${hr}h ${min % 60}m ago`;
    return `${Math.floor(hr / 24)}d ago`;
  }

  function setPill(node, text, tone) {
    node.textContent = text;
    node.className = `pill pill-${tone}`;
  }

  function renderKPIs(snap) {
    const s = snap.summary;
    const nr = snap.ninerouter;

    $("dashboard-title").textContent = snap.title || "Hive Watch";
    document.title = `${snap.title || "Hive Watch"} — ${s.working}/${s.relays_total} working`;
    $("collect-meta").textContent = `poll ${snap.poll_interval_seconds}s`;

    const gen = new Date(snap.generated_at);
    const ageSec = Math.max(0, Math.floor((Date.now() - gen.getTime()) / 1000));
    const staleThreshold = Math.max(90, (snap.poll_interval_seconds || 15) * 4);
    const isStale = ageSec > staleThreshold;
    $("updated-at").textContent = isStale
      ? `Stale · last update ${formatAgo(snap.generated_at)}`
      : `Updated ${gen.toLocaleTimeString([], { hour12: false })}`;

    const dot = $("global-dot");
    dot.className = "brand-dot" + (isStale ? " down" : (!nr.healthy || s.error > 0 ? " degraded" : ""));

    $("kpi-relays").textContent = String(s.relays_total);
    setPill($("kpi-working"), `${s.working} working`, s.working > 0 ? "green" : "muted");
    const subParts = [`${s.waiting} waiting`];
    if (s.idle) subParts.push(`${s.idle} idle`);
    if (s.error) subParts.push(`${s.error} error`);
    if (s.subagents) subParts.push(`${s.subagents} subagents`);
    $("kpi-relays-sub").textContent = subParts.join(" · ");

    $("kpi-9r-status").textContent = nr.healthy ? `Healthy` : "Unreachable";
    const todayWin = (nr.llm_windows || {}).today || null;
    if (todayWin) {
      setPill($("kpi-9r-rate"), `${formatCompact(todayWin.requests)} today`, "sky");
      $("kpi-9r-sub").textContent = `${nr.combo_name} (${nr.combo_model_count || 0} models) · ${Number(todayWin.requests || 0).toLocaleString("en-US")} req today · ~$${Number(todayWin.est_cost || 0).toFixed(2)}`;
    } else {
      setPill($("kpi-9r-rate"), nr.latency_ms !== null ? `${nr.latency_ms}ms` : nr.status, nr.healthy ? "sky" : "red");
      $("kpi-9r-sub").textContent = `${nr.combo_name} (${nr.combo_model_count || 0} models)`;
    }

    $("kpi-hives").textContent = String(s.hives_total);
    setPill(
      $("kpi-hives-health"),
      `${s.hives_healthy}/${s.hives_total} full`,
      s.hives_total && s.hives_healthy === s.hives_total ? "green" : "amber"
    );
    $("kpi-hives-sub").textContent = s.hives_healthy === s.hives_total
      ? "All hives fully connected"
      : `${s.hives_total - s.hives_healthy} hive(s) with partial link`;

    const wd = (snap.work_done && snap.work_done[state.window]) || null;
    const winLabel = state.window === "all" ? "All Time" : state.window;
    $("kpi-prs-label").textContent = `Work Done (${winLabel})`;
    if (wd) {
      $("kpi-prs").textContent = `${wd.tasks_ok} tasks · ${wd.prs_total} PRs`;
      setPill(
        $("kpi-tasks-ratio"),
        wd.task_rate !== null ? `${wd.task_rate}% ok` : `${wd.tasks_ok} ok`,
        wd.task_rate === null ? "muted" : wd.task_rate >= 70 ? "green" : "amber"
      );
      $("kpi-prs-sub").textContent = `${wd.prs_open} open · ${wd.prs_merged} merged · ${formatCompact(wd.llm_requests)} LLM reqs`;
    } else {
      $("kpi-prs").textContent = `${s.prs_open} open`;
      const allTasks = (snap.tasks && snap.tasks.all) || [];
      const okCount = allTasks.filter((t) => t.outcome === "success").length;
      const failCount = allTasks.filter((t) => t.outcome === "failure").length;
      setPill($("kpi-tasks-ratio"), `${okCount} ok · ${failCount} fail`, failCount > okCount ? "amber" : "green");
      $("kpi-prs-sub").textContent = snap.prs.author
        ? `${s.prs_total} Hive PRs tracked (@${snap.prs.author})`
        : "Set GITHUB_AUTHOR to track PRs";
    }
  }

  function renderUsageStrip(snap) {
    const wins = (snap.ninerouter && snap.ninerouter.llm_windows) || {};
    const u = wins[state.usageWin] || wins["24h"] || null;
    if (!u) return;
    const fmtInt = (v) => Number(v || 0).toLocaleString("en-US");
    $("u-requests").textContent = fmtInt(u.requests);
    $("u-input").textContent = fmtInt(u.input_tokens ?? u.tokens ?? 0);
    $("u-cached").textContent = fmtInt(u.cached_tokens ?? 0);
    $("u-output").textContent = fmtInt(u.output_tokens ?? 0);
    $("u-cost").textContent = `~$${Number(u.est_cost || 0).toFixed(2)}`;
  }

  function renderWorkDone(snap) {
    const tbody = $("work-done-body");
    tbody.replaceChildren();
    const wd = snap.work_done;
    if (!wd) {
      tbody.appendChild(el("tr", {}, el("td", { colspan: 7, class: "empty-cell" }, "No rollup data")));
      return;
    }
    const order = [
      { key: "24h", label: "Last 24h" },
      { key: "7d", label: "Last 7d" },
      { key: "30d", label: "Last 30d" },
      { key: "all", label: "All Time" },
    ];
    for (const item of order) {
      const m = wd[item.key];
      if (!m) continue;
      const selected = state.window === item.key;
      const rateTone = m.task_rate === null ? "muted" : m.task_rate >= 75 ? "green" : m.task_rate >= 50 ? "amber" : "red";
      const tr = el("tr", {
        class: `clickable${selected ? " row-selected" : ""}`,
        onclick: () => setWindow(item.key),
      },
        el("td", {}, el("button", { type: "button", class: `pill pill-${selected ? "sky" : "muted"} pill-btn`, "aria-pressed": String(selected), "data-fkey": `window:${item.key}`, onclick: () => setWindow(item.key) }, item.label)),
        el("td", { class: "mono" },
          el("span", { style: "color:var(--green);font-weight:600" }, String(m.tasks_ok)),
          " / ",
          el("span", { style: m.tasks_fail ? "color:var(--red)" : "color:var(--text-muted)" }, String(m.tasks_fail))
        ),
        el("td", {}, el("span", { class: `pill pill-${rateTone} mono` }, m.task_rate !== null ? `${m.task_rate}%` : "—")),
        el("td", { class: "mono", style: "font-weight:600" }, String(m.prs_total)),
        el("td", { class: "col-optional" },
          el("div", { style: "display:flex;gap:5px;flex-wrap:wrap" },
            el("span", { class: "pill pill-green" }, `${m.prs_open} open`),
            el("span", { class: "pill pill-violet" }, `${m.prs_merged} merged`),
            el("span", { class: "pill pill-muted" }, `${m.prs_closed} closed`)
          )
        ),
        el("td", { class: "num mono col-optional" }, formatCompact(m.llm_requests)),
        el("td", { class: "num mono" }, formatCompact(m.llm_tokens))
      );
      tbody.appendChild(tr);
    }
  }

  function shortModelName(id) {
    if (!id) return "—";
    const parts = id.split("/");
    return parts.length > 1 ? parts[parts.length - 1] : id;
  }

  function formatModelBadge(primary, models, attribution) {
    if (!primary) return el("span", { class: "meta-text" }, "—");
    const list = (models && models.length) ? models : [{ id: primary, calls: 0 }];
    const sourceNote = attribution === "exact"
      ? "exact relay key"
      : attribution === "window"
        ? "shared 9Router pool calls during this window (not relay-exclusive)"
        : "";
    const wrap = el("span", {
      style: "display:inline-flex;align-items:center;gap:4px;flex-wrap:wrap",
      title: sourceNote ? `Source: ${sourceNote}` : primary,
    });
    for (const m of list) {
      const tone = m.id.startsWith("nvidia/") ? "green" : m.id.startsWith("openrouter/") ? "sky" : "muted";
      const label = m.calls ? `${attribution === "window" ? "~" : ""}${shortModelName(m.id)} (${formatCompact(m.calls)})` : shortModelName(m.id);
      wrap.appendChild(
        el("span", {
          class: `pill pill-${tone} mono`,
          style: "font-size:11px",
          title: `${m.id}${m.calls ? ` · ${m.calls} calls` : ""}${sourceNote ? ` · ${sourceNote}` : ""}`,
        }, label)
      );
    }
    if (attribution === "window") {
      wrap.appendChild(el("span", { class: "pill pill-amber mono", style: "font-size:10px", title: sourceNote }, "pool"));
    }
    return wrap;
  }

  function render9Router(snap) {
    const nr = snap.ninerouter;
    const tel = nr.telemetry || {};

    $("nr-combo-pill").textContent = `${nr.combo_name || "combo"} (${nr.combo_model_count || 0})`;
    $("nr-window-meta").textContent = `Window: ${nr.log_window || "1h"}`;

    const metaRow = $("nr-meta-row");
    metaRow.replaceChildren();
    metaRow.appendChild(
      el("span", { class: `pill pill-${nr.healthy ? "green" : "red"}` },
        nr.healthy ? `Gateway OK (${nr.latency_ms}ms)` : `Gateway ${nr.status}`)
    );
    if (nr.combo_strategy) {
      metaRow.appendChild(el("span", { class: "pill pill-muted mono" }, `strategy: ${nr.combo_strategy}`));
    }
    if (tel.avg_latency_ms !== null && tel.avg_latency_ms !== undefined) {
      metaRow.appendChild(el("span", { class: "pill pill-sky mono" }, `avg ${(tel.avg_latency_ms / 1000).toFixed(1)}s`));
    }

    const ts = nr.token_saver;
    if (ts) {
      const rtk = ts.rtk || {};
      metaRow.appendChild(
        el("span", {
          class: `pill pill-${rtk.enabled ? "green" : "muted"} mono`,
          title: "RTK: Compress tool output (git/grep/ls/logs)",
        }, `⚡ RTK: ${rtk.enabled ? (rtk.hits ? `on (${rtk.hits})` : "on") : "off"}`)
      );

      const hr = ts.headroom || {};
      const hrTone = !hr.enabled ? "muted" : hr.healthy ? "green" : "red";
      const hrText = !hr.enabled
        ? "Headroom: off"
        : hr.healthy
          ? `Headroom: on${hr.version ? ` v${hr.version}` : ""}${hr.tokens_saved ? ` (-${formatCompact(hr.tokens_saved)} tok)` : ""}`
          : `Headroom: down${hr.errors ? ` (${hr.errors} err)` : ""}`;
      metaRow.appendChild(
        el("span", {
          class: `pill pill-${hrTone} mono`,
          title: `Headroom: Compress prompts via /v1/compress (${hr.calls || 0} calls in window)`,
        }, hrText)
      );

      const cav = ts.caveman || {};
      metaRow.appendChild(
        el("span", {
          class: `pill pill-${cav.enabled ? "green" : "muted"} mono`,
          title: "Caveman: Terse output system prompt (~65% fewer output tokens)",
        }, `Caveman: ${cav.enabled ? (cav.level || "on") : "off"}`)
      );

      const pony = ts.ponytail || {};
      metaRow.appendChild(
        el("span", {
          class: `pill pill-${pony.enabled ? "green" : "muted"} mono`,
          title: "Ponytail: Minimal code bias (YAGNI, stdlib first)",
        }, `Ponytail: ${pony.enabled ? (pony.level || "on") : "off"}`)
      );
    }

    const tbody = $("nr-models-body");
    tbody.replaceChildren();
    const usage = nr.model_usage || [];
    const tally = new Map((tel.models || []).map((m) => [m.id, m]));
    // Primary source: 9Router usageHistory (24h). Fallback: log-window counts
    // when no DB is mounted (labelled via the window meta below).
    const rows = usage.length
      ? usage.map((u) => ({ id: u.id, provider: u.provider, req24: u.requests_24h, req1h: u.requests_1h, tokens: u.tokens_24h, cost: u.est_cost_24h }))
      : (tel.models || []).map((m) => ({ id: m.id, provider: m.provider, req24: m.succeeded, req1h: m.succeeded, tokens: null, cost: null }));
    $("nr-window-meta").textContent = usage.length ? "Logged requests, last 24h" : `Log window: ${nr.log_window || "1h"} (no DB usage)`;
    if (!rows.length) {
      tbody.appendChild(el("tr", {}, el("td", { colspan: 8, class: "empty-cell" }, "No model usage yet")));
      return;
    }

    for (const m of rows) {
      const shortName = m.id.includes("/") ? m.id.slice(m.id.indexOf("/") + 1) : m.id;
      const t = tally.get(m.id) || {};
      const provTone = m.provider === "nvidia" ? "green" : m.provider === "openrouter" ? "sky" : "muted";
      const tOk = t.tasks_ok || 0;
      const tFail = t.tasks_fail || 0;
      const activeN = t.active_relays || 0;
      const tasksCell = (tOk || tFail || activeN)
        ? el("div", { style: "display:flex;align-items:center;gap:5px;flex-wrap:wrap" },
            el("span", { class: "mono", style: "font-size:12px" },
              el("span", { style: "color:var(--green);font-weight:600" }, String(tOk)),
              "/",
              el("span", { style: tFail ? "color:var(--red)" : "color:var(--text-muted)" }, String(tFail))
            ),
            activeN ? el("span", { class: "pill pill-green", style: "font-size:10px" }, `${activeN} live`) : null
          )
        : el("span", { class: "meta-text" }, "—");

      tbody.appendChild(
        el("tr", {},
          el("td", { class: "mono", style: "font-size:12px", title: m.id }, shortName),
          el("td", { class: "col-optional" }, el("span", { class: `pill pill-${provTone}` }, m.provider)),
          el("td", { class: "num mono" }, formatCompact(m.req24)),
          el("td", { class: "num mono col-optional" }, formatCompact(m.req1h)),
          el("td", { class: "num mono col-optional" }, m.tokens === null ? "—" : formatCompact(m.tokens)),
          el("td", { class: "num mono col-optional" }, m.cost === null ? "—" : `$${Number(m.cost).toFixed(2)}`),
          el("td", {}, tasksCell),
          el("td", { class: "num mono" }, t.prs_total ? String(t.prs_total) : "—")
        )
      );
    }
  }

  function openRelayDialog(relay) {
    state.dialogOpenerFkey = `relay:${relay.name}`;
    const dlg = $("relay-dialog");
    $("dialog-title").textContent = relay.name;
    const body = $("dialog-body");
    body.replaceChildren();

    const dl = el("dl", { class: "kv-list" },
      el("dt", {}, "Backend"), el("dd", {}, `${relay.backend} · ${relay.provider || "—"}`),
      el("dt", {}, "Model"), el("dd", { class: "mono" }, relay.model || "—"),
      el("dt", {}, "State"), el("dd", {}, relay.state_label),
      el("dt", {}, "Hives Ready"), el("dd", { class: "mono" }, `${relay.hives_ready}/${relay.hives_total}`),
      el("dt", {}, "Subagents"), el("dd", { class: "mono" }, String(relay.subagents))
    );
    if (relay.task && relay.task.started_at) {
      const elapsed = Math.floor((Date.now() - Date.parse(relay.task.started_at)) / 1000);
      if (!Number.isNaN(elapsed) && elapsed >= 0) {
        dl.appendChild(el("dt", {}, "Working for"));
        dl.appendChild(el("dd", { class: "mono" }, formatDuration(elapsed)));
      }
    }
    if (relay.task && relay.task.url) {
      dl.appendChild(el("dt", {}, "Active Issue"));
      dl.appendChild(el("dd", {}, el("a", { href: relay.task.url, target: "_blank", rel: "noopener noreferrer" }, `${relay.task.repo}#${relay.task.issue}`)));
    }
    if (relay.task && relay.task.primary_model) {
      const modeTag = relay.task.model_attribution === "exact" ? "exact relay key" : "shared pool window";
      dl.appendChild(el("dt", {}, "Task Model(s)"));
      const mList = (relay.task.models || []).length
        ? relay.task.models.map((m) => `${m.id} (${m.calls})`).join(", ")
        : relay.task.primary_model;
      dl.appendChild(el("dd", { class: "mono", style: "font-size:12px" }, `${mList} [${modeTag}]`));
    }
    body.appendChild(dl);

    const cmd = relay.has_tmux
      ? `docker exec -it ${relay.name} tmux attach -t contributor`
      : `docker logs --tail 80 -f ${relay.name}`;
    body.appendChild(el("span", { class: "meta-text" }, "Watch live command:"));
    body.appendChild(el("pre", { class: "code-box" }, cmd));
    state.lastCmd = cmd;
    body.appendChild(el("div", { class: "modal-actions" },
      el("button", {
        type: "button",
        class: "btn btn-secondary",
        onclick: async (e) => {
          try {
            await navigator.clipboard.writeText(state.lastCmd);
            e.currentTarget.textContent = "Copied!";
            announce("Watch command copied");
          } catch {
            e.currentTarget.textContent = "Copy failed";
            announce("Copy failed");
          }
          setTimeout(() => { e.currentTarget.textContent = "Copy command"; }, 1800);
        },
      }, "Copy command")));

    if (typeof dlg.showModal === "function") dlg.showModal();
  }

  function renderRelays(snap) {
    const q = state.relaySearch.trim().toLowerCase();
    const list = (snap.relays || []).filter((r) => {
      if (state.relayFilter !== "all" && r.state !== state.relayFilter) return false;
      if (q) {
        const hay = `${r.name} ${r.state_label} ${r.backend} ${r.model}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    $("relay-count-badge").textContent = `${list.length}/${snap.relays.length}`;
    const tbody = $("relays-body");
    tbody.replaceChildren();
    if (!list.length) {
      tbody.appendChild(el("tr", {}, el("td", { colspan: 4, class: "empty-cell" }, "No matching relays")));
      return;
    }

    for (const r of list) {
      const stateTone = r.state === "working" ? "green" : r.state === "error" ? "red" : r.state === "idle" ? "amber" : "muted";
      const hiveTone = r.hives_total && r.hives_ready === r.hives_total ? "green" : r.hives_ready === 0 ? "red" : "amber";
      const statusCell = r.task && r.task.url
        ? el("div", { style: "display:flex;align-items:center;gap:6px;flex-wrap:wrap" },
            el("span", { class: "pill pill-green" }, "working"),
            el("a", { href: r.task.url, target: "_blank", rel: "noopener noreferrer", class: "mono", style: "font-size:12px", onclick: (e) => e.stopPropagation() },
              `${r.task.repo}#${r.task.issue}`),
            r.task.primary_model ? formatModelBadge(r.task.primary_model, r.task.models, r.task.model_attribution) : null
          )
        : el("span", { class: `pill pill-${stateTone}` }, r.state_label);

      const tr = el("tr", { class: "clickable", onclick: () => openRelayDialog(r) },
        el("td", { class: "mono" }, el("button", { type: "button", class: "relay-name-btn mono", "data-fkey": `relay:${r.name}`, "aria-label": `Relay details for ${r.name}`, onclick: (e) => { e.stopPropagation(); openRelayDialog(r); } }, r.name)),
        el("td", {}, el("span", { class: `pill pill-${hiveTone} mono` }, `${r.hives_ready}/${r.hives_total}`)),
        el("td", {}, statusCell),
        el("td", { class: "num mono col-optional" }, r.subagents ? String(r.subagents) : "—")
      );
      tbody.appendChild(tr);
    }
  }

  function renderPRs(snap) {
    const prs = snap.prs || {};
    const container = $("prs-container");
    container.replaceChildren();
    $("pr-count-badge").textContent = String((prs.items || []).length);

    if (prs.error) {
      container.appendChild(el("div", { class: "alert alert-danger" }, prs.error));
    }

    const groups = classifyPrs(prs.items || []);
    const sections = [
      { key: "open_needs_attention", label: "Needs Attention", tone: "amber", states: ["all", "open"] },
      { key: "open_draft", label: "Draft PRs", tone: "amber", states: ["all", "open", "draft"] },
      { key: "open_active", label: "Open PRs", tone: "green", states: ["all", "open"] },
      { key: "merged", label: "Merged", tone: "violet", states: ["all", "merged"] },
      { key: "closed", label: "Closed", tone: "red", states: ["all", "closed"] },
    ];

    let shown = 0;
    for (const sec of sections) {
      if (!sec.states.includes(state.prFilter)) continue;
      const items = (groups[sec.key] || []).filter((pr) => inSelectedWindow(pr.created_at));
      if (!items.length && state.prFilter === "all" && (sec.key === "open_needs_attention" || sec.key === "open_draft")) continue;
      shown += items.length;

      const ul = el("ul", { class: "pr-list" });
      if (!items.length) {
        ul.appendChild(el("li", { class: "meta-text", style: "padding:4px 2px" }, "None"));
      } else {
        for (const pr of items) {
          const meta = el("div", { class: "pr-meta" },
            el("span", { class: `pill pill-${sec.tone}` }, pr.state),
            pr.primary_model ? formatModelBadge(pr.primary_model, pr.models, pr.model_attribution) : null,
            pr.relay ? el("span", { class: "pill pill-muted mono", style: "font-size:11px" }, pr.relay) : null,
            el("span", {}, `updated ${formatAgo(pr.updated_at)}`)
          );
          for (const lbl of (pr.labels || []).slice(0, 4)) {
            meta.appendChild(el("span", { class: "label-tag" }, lbl));
          }
          ul.appendChild(
            el("li", { class: "pr-item" },
              el("div", { class: "pr-item-top" },
                el("a", { class: "pr-link", "data-fkey": `pr:${pr.url}`, href: pr.url, target: "_blank", rel: "noopener noreferrer" },
                  `${pr.ref} — ${pr.title}`)
              ),
              meta
            )
          );
        }
      }

      container.appendChild(
        el("div", {},
          el("div", { class: "pr-group-header" },
            el("h3", { class: "pr-group-title" }, sec.label),
            el("span", { class: `pill pill-${sec.tone}` }, String(items.length))
          ),
          ul
        )
      );
    }

    if (!shown && !prs.error) {
      const msg = prs.author
        ? "No matching Hive PRs found."
        : "Set GITHUB_AUTHOR in the container environment to display Hive PRs.";
      container.appendChild(el("p", { class: "empty-cell" }, msg));
    }
  }

  function renderHives(snap) {
    const tbody = $("hives-body");
    tbody.replaceChildren();
    const hives = snap.hives || [];
    if (!hives.length) {
      tbody.appendChild(el("tr", {}, el("td", { colspan: 4, class: "empty-cell" }, "No live hive subscriptions")));
      return;
    }
    for (const h of hives) {
      const linkWrap = el("div", { style: "display:flex;gap:4px;flex-wrap:wrap" },
        el("span", { class: `pill pill-${h.healthy ? "green" : "amber"} mono` }, `${h.connected}/${h.total}`)
      );
      for (const [k, v] of Object.entries(h.issues || {})) {
        linkWrap.appendChild(el("span", { class: "pill pill-red" }, `${k}×${v}`));
      }
      const qWrap = el("div", { style: "display:flex;gap:4px;flex-wrap:wrap" });
      for (const q of (h.queues || []).slice(0, 3)) {
        const tone = q.state === "working" ? "green" : q.state.startsWith("filtered:") ? "amber" : "muted";
        qWrap.appendChild(el("span", { class: `pill pill-${tone}` }, `${q.state}×${q.count}`));
      }
      tbody.appendChild(
        el("tr", {},
          el("td", { class: "mono meta-text" }, String(h.rank)),
          el("td", { style: "font-weight:500" }, h.name),
          el("td", {}, linkWrap),
          el("td", {}, qWrap)
        )
      );
    }
  }

  function renderAttention(snap) {
    const items = [];
    const s = snap.summary || {};
    const nr = snap.ninerouter || {};
    const errs = (snap.relays || []).filter((r) => r.state === "error");
    if (errs.length) {
      const names = errs.slice(0, 3).map((r) => r.name).join(", ");
      items.push({ tone: "red", text: `${errs.length} relay(s) in error: ${names}${errs.length > 3 ? ` +${errs.length - 3} more` : ""}`, action: () => { setTab("fleet"); setRelayFilter("error"); } });
    }
    const badHives = (snap.hives || []).filter((h) => !h.healthy);
    if (badHives.length) {
      items.push({ tone: "amber", text: `${badHives.length} hive(s) not fully connected`, action: () => setTab("fleet") });
    }
    if (!nr.healthy) {
      items.push({ tone: "red", text: `9Router gateway unreachable (${nr.status || "unknown"})`, action: () => setTab("models") });
    }
    const hr = ((nr.token_saver || {}).headroom) || {};
    if (hr.enabled && !hr.healthy) {
      items.push({ tone: "amber", text: "Headroom compression service down", action: () => setTab("models") });
    }
    if (snap.prs && snap.prs.error) {
      items.push({ tone: "red", text: `GitHub PR fetch failed: ${snap.prs.error}`, action: () => setTab("prs") });
    }
    const needs = classifyPrs((snap.prs || {}).items).open_needs_attention.length;
    if (needs) {
      items.push({ tone: "amber", text: `${needs} PR(s) need attention (labelled)`, action: () => setTab("prs") });
    }
    const wd24 = (snap.work_done || {})["24h"];
    if (wd24 && wd24.tasks_total >= 20 && wd24.task_rate !== null && wd24.task_rate < 75) {
      items.push({ tone: "amber", text: `24h task success ${wd24.task_rate}% — ${wd24.tasks_fail} failures`, action: () => { setTab("work"); setTaskFilter("failure"); } });
    }
    const gen = Date.parse(snap.generated_at || "");
    const staleThreshold = Math.max(90, (snap.poll_interval_seconds || 15) * 4);
    if (!Number.isNaN(gen) && (Date.now() - gen) / 1000 > staleThreshold) {
      items.push({ tone: "red", text: `Snapshot stale — last collector update ${formatAgo(snap.generated_at)}`, action: null });
    }

    const list = $("attention-list");
    list.replaceChildren();
    $("attention-badge").textContent = String(items.length);
    if (!items.length) {
      $("attention-summary").textContent = "Nothing needs review";
      list.appendChild(el("div", { class: "attention-item tone-green" },
        el("span", { class: "pill pill-green" }, "All clear"),
        `${s.working}/${s.relays_total} relays working · ${s.hives_healthy}/${s.hives_total} hives full · gateway ${nr.healthy ? "healthy" : "down"}`));
      return;
    }
    $("attention-summary").textContent = items.length === 1 ? "1 item needs review" : `${items.length} items need review`;
    for (const item of items) {
      const pill = el("span", { class: `pill pill-${item.tone === "red" ? "red" : "amber"}` }, item.tone === "red" ? "Error" : "Check");
      list.appendChild(item.action
        ? el("button", { type: "button", class: `attention-item tone-${item.tone}`, "data-fkey": `attention:${item.text}`, onclick: item.action }, pill, el("span", {}, item.text))
        : el("div", { class: `attention-item tone-${item.tone}` }, pill, el("span", {}, item.text)));
    }
  }

  function svgEl(tag, attrs, text) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, String(v));
    if (text) node.textContent = text;
    return node;
  }

  function renderSpark(snap) {
    const wrap = $("spark-wrap");
    wrap.replaceChildren();
    const all = ((snap.tasks || {}).all || []).filter((t) => t.ended_at && inSelectedWindow(t.ended_at));
    const hourly = state.window === "24h";
    const bucketMs = hourly ? 3600e3 : 86400e3;
    const nBuckets = hourly ? 24 : state.window === "7d" ? 7 : 30;
    const now = Date.now();
    const start = now - nBuckets * bucketMs;
    const ok = new Array(nBuckets).fill(0);
    const fail = new Array(nBuckets).fill(0);
    let totOk = 0;
    let totFail = 0;
    for (const t of all) {
      const ts = Date.parse(t.ended_at);
      if (Number.isNaN(ts)) continue;
      const idx = Math.floor((ts - start) / bucketMs);
      if (idx < 0 || idx >= nBuckets) continue;
      if (t.outcome === "success") { ok[idx]++; totOk++; }
      else if (t.outcome === "failure") { fail[idx]++; totFail++; }
    }
    const winLabel = state.window === "all" ? "last 30 days of retained history" : state.window;
    $("spark-summary").textContent = all.length ? `${totOk} ok · ${totFail} fail · ${winLabel}` : "";
    if (!all.length) {
      wrap.appendChild(el("p", { class: "empty-cell" }, "No tasks in selected window"));
      wrap.setAttribute("aria-label", "Task throughput: no tasks in selected window");
      return;
    }
    const W = 640;
    const H = 110;
    const base = 96;
    const maxV = Math.max(1, ...ok.map((v, i) => v + fail[i]));
    const barW = W / nBuckets;
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none" });
    svg.appendChild(svgEl("line", { x1: 0, y1: base, x2: W, y2: base, stroke: "#334563", "stroke-width": 1 }));
    for (let i = 0; i < nBuckets; i++) {
      const okH = (ok[i] / maxV) * 84;
      const failH = (fail[i] / maxV) * 84;
      const x = (i * barW + 1).toFixed(1);
      const w = Math.max(1, barW - 2).toFixed(1);
      const label = `${new Date(start + i * bucketMs).toISOString().slice(0, hourly ? 13 : 10)}: ${ok[i]} ok, ${fail[i]} fail`;
      const rect = (attrs) => { const r = svgEl("rect", attrs); r.appendChild(svgEl("title", {}, label)); return r; };
      if (ok[i]) svg.appendChild(rect({ x, y: (base - okH).toFixed(1), width: w, height: okH.toFixed(1), fill: "#3fb950" }));
      if (fail[i]) svg.appendChild(rect({ x, y: (base - okH - failH).toFixed(1), width: w, height: failH.toFixed(1), fill: "#f85149" }));
    }
    const summary = `Task throughput (${winLabel}): ${totOk} successes, ${totFail} failures in ${nBuckets} buckets`;
    const svgWrap = el("div", { role: "img", "aria-label": summary, "aria-describedby": "spark-data" });
    svgWrap.appendChild(svg);
    wrap.appendChild(svgWrap);
    const srTable = el("table", { id: "spark-data", class: "visually-hidden" },
      el("caption", {}, summary),
      el("thead", {}, el("tr", {}, el("th", { scope: "col" }, "Bucket"), el("th", { scope: "col" }, "OK"), el("th", { scope: "col" }, "Fail"))),
      el("tbody", {}, ...Array.from({ length: nBuckets }, (_, i) =>
        el("tr", {},
          el("td", {}, new Date(start + i * bucketMs).toISOString().slice(0, hourly ? 13 : 10)),
          el("td", {}, String(ok[i])),
          el("td", {}, String(fail[i]))))));
    wrap.appendChild(srTable);
    wrap.appendChild(el("div", { class: "meta-text", "aria-hidden": "true" },
      el("span", { style: "color:var(--green)" }, "● ok"),
      "  ",
      el("span", { style: "color:var(--red)" }, "● fail"),
      hourly ? " — per hour" : " — per day"));
  }

  function renderRecentList(snap, outcome) {
    const isFail = outcome === "failure";
    const box = $(isFail ? "recent-failures-list" : "recent-successes-list");
    box.replaceChildren();
    const list = ((snap.tasks || {}).all || [])
      .filter((t) => t.outcome === outcome && inSelectedWindow(t.ended_at))
      .slice(0, 6);
    if (!list.length) {
      box.appendChild(el("p", { class: "empty-cell" }, isFail ? "No failures in selected window" : "No successes in selected window"));
      return;
    }
    for (const t of list) {
      const refNode = t.url
        ? el("a", { href: t.url, "data-fkey": `task:${t.url}`, target: "_blank", rel: "noopener noreferrer", class: "mono", style: "font-size:12px" }, t.ref)
        : el("span", { class: "mono", style: "font-size:12px" }, t.ref || "—");
      box.appendChild(el("div", { class: "simple-item" },
        el("span", { class: isFail ? "pill pill-red" : "pill pill-green" }, outcome),
        refNode,
        el("span", { class: "meta-text mono" }, t.relay || ""),
        el("span", { class: "meta-text" }, formatAgo(t.ended_at)),
        state.newTaskKeys.has(taskKey(t)) ? el("span", { class: "pill pill-sky pill-new" }, "new") : null));
    }
  }

  function renderRecentFailures(snap) { renderRecentList(snap, "failure"); }
  function renderRecentSuccesses(snap) { renderRecentList(snap, "success"); }

  function syncUrl() {
    const params = new URLSearchParams({ tab: state.tab, window: state.window });
    history.replaceState(null, "", `#${params.toString()}`);
  }

  function setTab(tab, focusTab = false) {
    if (!["overview", "fleet", "work", "prs", "models"].includes(tab)) tab = "overview";
    state.tab = tab;
    document.querySelectorAll("[data-tab]").forEach((b) => {
      const on = b.dataset.tab === tab;
      b.classList.toggle("active", on);
      b.setAttribute("aria-selected", String(on));
      b.tabIndex = on ? 0 : -1;
      if (on && focusTab) b.focus();
    });
    // If focus sits in a panel being hidden (e.g. an attention button that
    // switches views), move it to the selected tab instead of dropping to body.
    const activePanel = document.activeElement && document.activeElement.closest ? document.activeElement.closest("[data-panel]") : null;
    document.querySelectorAll("[data-panel]").forEach((p) => { p.hidden = p.dataset.panel !== tab; });
    if (activePanel && activePanel.dataset.panel !== tab) {
      const btn = document.querySelector(`[data-tab="${tab}"]`);
      if (btn) btn.focus();
    }
    syncUrl();
  }

  function setRelayFilter(value) {
    state.relayFilter = value;
    document.querySelectorAll("[data-relay-filter]").forEach((b) => {
      const active = b.dataset.relayFilter === value;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
    });
    renderAll();
  }

  function setTaskFilter(value) {
    state.taskFilter = value;
    document.querySelectorAll("[data-task-filter]").forEach((b) => {
      const active = b.dataset.taskFilter === value;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
    });
    renderAll();
  }

  function setWindow(win) {
    state.window = win;
    document.querySelectorAll("[data-window]").forEach((b) => {
      const active = b.dataset.window === win;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
    });
    syncUrl();
    renderAll();
  }

  function ghStatusTone(code) {
    switch (code) {
      case "pr_open": return "green";
      case "pr_draft": return "amber";
      case "pr_merged": return "violet";
      case "pr_closed": return "red";
      case "pr_updated": return "sky";
      case "comment":
      case "review": return "sky";
      case "failure": return "red";
      case "cancelled": return "muted";
      default: return "muted";
    }
  }

  function buildRepoDigest(snap) {
    const byRepo = new Map();
    const ensure = (repo) => {
      if (!byRepo.has(repo)) {
        byRepo.set(repo, { prs: [], prComments: [], issueComments: [], updates: [] });
      }
      return byRepo.get(repo);
    };

    const q = state.taskSearch.trim().toLowerCase();
    const matchQ = (str) => !q || str.toLowerCase().includes(q);

    for (const pr of (snap.prs && snap.prs.items) || []) {
      if (!inSelectedWindow(pr.created_at)) continue;
      if (!matchQ(`${pr.repo} #${pr.number} ${pr.title} ${pr.state}`)) continue;
      ensure(pr.repo).prs.push(pr);
    }

    const seenCommentKeys = new Set();
    for (const c of snap.github_comments || []) {
      if (!inSelectedWindow(c.created_at)) continue;
      if (!matchQ(`${c.repo} #${c.number} ${c.title} ${c.kind}`)) continue;
      const k = `${c.kind}|${c.repo}|${c.url}`;
      if (seenCommentKeys.has(k)) continue;
      seenCommentKeys.add(k);
      if (c.kind === "pr_comment") ensure(c.repo).prComments.push(c);
      else ensure(c.repo).issueComments.push(c);
    }

    // Also include completed tasks without matching public events (e.g. PR updates & issue comments)
    for (const t of (snap.tasks && snap.tasks.all) || []) {
      if (!inSelectedWindow(t.ended_at)) continue;
      if (t.outcome !== "success") continue;
      if (!matchQ(`${t.repo} #${t.number} ${t.gh_label || ""} ${t.relay || ""}`)) continue;
      if (t.gh_status === "pr_updated") {
        const g = ensure(t.repo);
        if (!g.updates.some((x) => x.number === t.number)) g.updates.push(t);
      } else if (t.gh_status === "comment") {
        const g = ensure(t.repo);
        if (!g.issueComments.some((x) => x.number === t.number)) {
          g.issueComments.push({
            kind: "issue_comment",
            repo: t.repo,
            number: t.number,
            title: "",
            url: t.url,
          });
        }
      }
    }

    return Array.from(byRepo.entries()).sort((a, b) => a[0].localeCompare(b[0]));
  }

  function renderByRepoDigest(snap) {
    const box = $("detailed-tasks-by-repo");
    box.replaceChildren();
    const groups = buildRepoDigest(snap);
    const mdLines = [];

    if (!groups.length) {
      box.appendChild(el("p", { class: "empty-cell" }, "No repo activity in selected window"));
      state.lastDigestMd = "";
      return;
    }

    for (const [repo, g] of groups) {
      const card = el("div", { class: "repo-group" }, el("h3", {}, repo));
      mdLines.push(`**${repo}**`);

      if (g.prs.length) {
        const line = el("div", { class: "repo-line" }, el("span", { class: "repo-line-label" }, "New PRs:"));
        const mdParts = [];
        g.prs.forEach((pr, idx) => {
          if (idx > 0) line.appendChild(document.createTextNode("·"));
          const shortTitle = (pr.title || "").slice(0, 36);
          const tone = pr.state === "merged" ? "violet" : pr.state === "draft" ? "amber" : pr.state === "closed" ? "red" : "green";
          line.appendChild(
            el("a", { href: pr.url, target: "_blank", rel: "noopener noreferrer", class: `pill pill-${tone} mono`, style: "font-size:11px" },
              `#${pr.number} ${shortTitle}`)
          );
          mdParts.push(`[#${pr.number} ${shortTitle}](${pr.url})`);
        });
        card.appendChild(line);
        mdLines.push(`- New PRs: ${mdParts.join(" · ")}`);
      }

      if (g.updates.length) {
        const line = el("div", { class: "repo-line" }, el("span", { class: "repo-line-label" }, "PR fixes pushed:"));
        const mdParts = [];
        g.updates.forEach((u, idx) => {
          if (idx > 0) line.appendChild(document.createTextNode("·"));
          line.appendChild(
            el("a", { href: u.url, target: "_blank", rel: "noopener noreferrer", class: "mono" }, `#${u.number}`)
          );
          mdParts.push(`[#${u.number}](${u.url})`);
        });
        card.appendChild(line);
        mdLines.push(`- PR fixes pushed: ${mdParts.join(" · ")}`);
      }

      if (g.prComments.length) {
        const line = el("div", { class: "repo-line" }, el("span", { class: "repo-line-label" }, "PR comments:"));
        const mdParts = [];
        g.prComments.forEach((c, idx) => {
          if (idx > 0) line.appendChild(document.createTextNode("·"));
          line.appendChild(
            el("a", { href: c.url, target: "_blank", rel: "noopener noreferrer", class: "mono" }, `#${c.number}`)
          );
          mdParts.push(`[#${c.number}](${c.url})`);
        });
        card.appendChild(line);
        mdLines.push(`- PR comments: ${mdParts.join(" · ")}`);
      }

      if (g.issueComments.length) {
        const line = el("div", { class: "repo-line" }, el("span", { class: "repo-line-label" }, "Issue comments:"));
        const mdParts = [];
        g.issueComments.forEach((c, idx) => {
          if (idx > 0) line.appendChild(document.createTextNode("·"));
          line.appendChild(
            el("a", { href: c.url, target: "_blank", rel: "noopener noreferrer", class: "mono" }, `#${c.number}`)
          );
          mdParts.push(`[#${c.number}](${c.url})`);
        });
        card.appendChild(line);
        mdLines.push(`- Issue comments: ${mdParts.join(" · ")}`);
      }

      mdLines.push("");
      box.appendChild(card);
    }
    state.lastDigestMd = mdLines.join("\n").trim();
  }

  function renderDetailedTasks(snap) {
    const isByRepo = state.taskView === "by_repo";
    $("detailed-tasks-table-wrap").hidden = isByRepo;
    $("detailed-tasks-by-repo").hidden = !isByRepo;
    $("copy-digest-btn").hidden = !isByRepo;
    if (isByRepo) {
      renderByRepoDigest(snap);
    }
    const tbody = $("detailed-tasks-body");
    tbody.replaceChildren();
    const raw = (snap.tasks && snap.tasks.all) || [];
    const q = state.taskSearch.trim().toLowerCase();
    const list = raw.filter((t) => {
      if (!inSelectedWindow(t.ended_at)) return false;
      const gh = t.gh_status || t.outcome || "";
      if (state.taskFilter !== "all") {
        if (state.taskFilter === "comment") {
          if (gh !== "comment" && gh !== "review" && gh !== "pr_updated") return false;
        } else if (gh !== state.taskFilter) {
          return false;
        }
      }
      if (q) {
        const hay = `${t.ref || ""} ${t.pr_ref || ""} ${t.relay || ""} ${t.primary_model || ""} ${t.kind || ""} ${t.hub || ""} ${t.gh_label || ""} ${t.outcome || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    $("detailed-tasks-badge").textContent = `${list.length}/${raw.length}`;
    if (!list.length) {
      tbody.appendChild(el("tr", {}, el("td", { colspan: 9, class: "empty-cell" }, "No matching tasks in selected window")));
      return;
    }

    for (const t of list) {
      const ghCode = t.gh_status || t.outcome || "";
      const ghTone = ghStatusTone(ghCode);
      const ghLabel = t.gh_label || t.outcome || "—";
      const kindTone = t.kind === "fix-pr" ? "violet" : "muted";
      const provider = t.primary_model && t.primary_model.includes("/")
        ? t.primary_model.split("/", 1)[0]
        : "—";
      const provTone = provider === "nvidia" ? "green" : provider === "openrouter" ? "sky" : "muted";
      const links = el("div", { style: "display:flex;align-items:center;gap:6px;flex-wrap:wrap" });
      if (t.url) {
        links.appendChild(el("a", { href: t.url, "data-fkey": `task:${t.url}`, target: "_blank", rel: "noopener noreferrer", class: "mono", style: "font-size:12px" }, t.ref));
      } else {
        links.appendChild(el("span", { class: "mono", style: "font-size:12px" }, t.ref || "—"));
      }
      if (t.pr_url && t.pr_ref) {
        links.appendChild(
          el("a", {
            href: t.pr_url,
            "data-fkey": `pr:${t.pr_url}`,
            target: "_blank",
            rel: "noopener noreferrer",
            class: `pill pill-${ghTone} mono`,
            style: "font-size:11px",
          }, `→ ${t.pr_ref}`)
        );
      }
      if (state.newTaskKeys.has(taskKey(t))) {
        links.appendChild(el("span", { class: "pill pill-sky pill-new" }, "new"));
      }
      tbody.appendChild(
        el("tr", {},
          el("td", { class: "meta-text mono", style: "white-space:nowrap", title: t.ended_at || "" }, formatAgo(t.ended_at)),
          el("td", { class: "mono col-optional", style: "white-space:nowrap;font-size:12px;color:var(--text-secondary)" }, formatDuration(t.duration_sec)),
          el("td", {}, el("span", { class: `pill pill-${ghTone}` }, ghLabel)),
          el("td", { class: "col-optional" }, el("span", { class: `pill pill-${kindTone} mono`, style: "font-size:11px" }, t.kind || "issue")),
          el("td", { class: "mono", style: "font-size:12px;color:var(--sky);white-space:nowrap" }, t.relay || "—"),
          el("td", { class: "col-optional" }, el("span", { class: `pill pill-${provTone} mono`, style: "font-size:11px" }, provider)),
          el("td", {}, formatModelBadge(t.primary_model, t.models, t.model_attribution)),
          el("td", { class: "num mono col-optional", style: "font-size:12px", title: t.model_attribution === "window" ? "Shared-pool calls during this task window (not relay-exclusive)" : "" }, t.llm_calls ? (t.model_attribution === "window" ? `~${formatCompact(t.llm_calls)}` : String(t.llm_calls)) : "—"),
          el("td", {}, links)
        )
      );
    }
  }

  function renderAll() {
    const snap = state.snapshot;
    if (!snap) return;
    const activeKey = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.fkey : null;
    memo("kpis", [snap.summary, snap.ninerouter, snap.work_done, snap.prs, snap.tasks, snap.generated_at, state.window], () => renderKPIs(snap));
    memo("attention", [snap.summary, snap.relays, snap.hives, snap.prs, snap.ninerouter, snap.work_done, snap.generated_at], () => renderAttention(snap));
    memo("spark", [snap.tasks, state.window], () => renderSpark(snap));
    memo("recentFailures", [snap.tasks, state.window, [...state.newTaskKeys].sort().join(",")], () => renderRecentFailures(snap));
    memo("recentSuccesses", [snap.tasks, state.window, [...state.newTaskKeys].sort().join(",")], () => renderRecentSuccesses(snap));
    memo("usage", [snap.ninerouter && snap.ninerouter.llm_windows, state.usageWin], () => renderUsageStrip(snap));
    memo("workdone", [snap.work_done, state.window], () => renderWorkDone(snap));
    memo("models", [snap.ninerouter], () => render9Router(snap));
    memo("relays", [snap.relays, state.relayFilter, state.relaySearch], () => renderRelays(snap));
    memo("prs", [snap.prs, state.prFilter, state.window], () => renderPRs(snap));
    memo("hives", [snap.hives], () => renderHives(snap));
    memo("detailed", [snap.tasks, snap.prs, snap.github_comments, state.window, state.taskFilter, state.taskSearch, state.taskView, [...state.newTaskKeys].sort().join(",")], () => renderDetailedTasks(snap));
    if (activeKey && document.activeElement === document.body) {
      const restored = document.querySelector(`[data-fkey="${CSS.escape(activeKey)}"]`);
      if (restored) restored.focus();
    }
  }

  async function fetchSnapshot(force = false) {
    const errBanner = $("error-banner");
    try {
      const headers = {};
      if (state.etag && !force) headers["If-None-Match"] = state.etag;
      const res = await fetch(force ? "/api/snapshot?refresh=1" : "/api/snapshot", { cache: "no-store", headers });
      if (res.status === 304) {
        state.newTaskKeys = new Set();
        errBanner.hidden = true;
        // KPIs update persistent nodes via textContent only — safe to refresh
        // the clock/stale state without rebuilding focusable subtrees.
        if (state.snapshot) renderKPIs(state.snapshot);
        return;
      }
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      state.etag = res.headers.get("ETag") || null;
      const prevGen = state.snapshot && state.snapshot.generated_at;
      state.snapshot = await res.json();
      errBanner.hidden = true;
      if (state.snapshot.generated_at === prevGen) {
        state.newTaskKeys = new Set();
        return;
      }
      const current = ((state.snapshot.tasks || {}).all || []).map(taskKey);
      if (state.seenTaskKeys === null) {
        state.seenTaskKeys = new Set(current);
        state.newTaskKeys = new Set();
      } else {
        state.newTaskKeys = new Set(current.filter((k) => !state.seenTaskKeys.has(k)));
        for (const k of current) state.seenTaskKeys.add(k);
      }
      renderAll();
    } catch (err) {
      errBanner.textContent = `Unable to refresh dashboard (${err.message}). Retrying automatically…`;
      errBanner.hidden = false;
    }
  }

  function schedulePoll() {
    if (state.timerId) clearInterval(state.timerId);
    const ms = Math.max(5, (state.snapshot && state.snapshot.poll_interval_seconds) || 15) * 1000;
    state.timerId = setInterval(() => {
      if (!state.paused && !document.hidden) fetchSnapshot(false);
    }, ms);
  }

  // Wire controls
  $("refresh-btn").addEventListener("click", () => fetchSnapshot(true));
  $("pause-btn").addEventListener("click", (e) => {
    state.paused = !state.paused;
    e.currentTarget.setAttribute("aria-pressed", String(state.paused));
    e.currentTarget.textContent = state.paused ? "Resume" : "Pause";
  });
  $("relay-search").addEventListener("input", (e) => {
    state.relaySearch = e.target.value;
    renderAll();
    announce(`${$("relay-count-badge").textContent} relays shown`, 300);
  });
  $("dialog-close").addEventListener("click", () => $("relay-dialog").close());
  $("relay-dialog").addEventListener("close", () => {
    if (state.dialogOpenerFkey) {
      const opener = document.querySelector(`[data-fkey="${CSS.escape(state.dialogOpenerFkey)}"]`);
      if (opener) opener.focus();
      state.dialogOpenerFkey = null;
    }
  });
  $("relay-dialog").addEventListener("click", (e) => {
    if (e.target === e.currentTarget) e.currentTarget.close();
  });

  document.querySelectorAll("[data-task-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.taskView = btn.dataset.taskView;
      document.querySelectorAll("[data-task-view]").forEach((b) => {
        const active = b === btn;
        b.classList.toggle("active", active);
        b.setAttribute("aria-pressed", String(active));
      });
      renderAll();
    });
  });

  $("copy-digest-btn").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    if (!state.lastDigestMd) return;
    try {
      await navigator.clipboard.writeText(state.lastDigestMd);
      btn.textContent = "Copied!";
      setTimeout(() => { btn.textContent = "Copy Markdown"; }, 1800);
    } catch {
      btn.textContent = "Copy failed";
      setTimeout(() => { btn.textContent = "Copy Markdown"; }, 1800);
    }
  });

  $("task-search").addEventListener("input", (e) => {
    state.taskSearch = e.target.value;
    renderAll();
    announce(`${$("detailed-tasks-badge").textContent} tasks shown`, 300);
  });

  document.querySelectorAll("[data-task-filter]").forEach((btn) => {
    btn.addEventListener("click", () => setTaskFilter(btn.dataset.taskFilter));
  });

  document.querySelectorAll("[data-usage-win]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.usageWin = btn.dataset.usageWin;
      document.querySelectorAll("[data-usage-win]").forEach((b) => {
        const active = b === btn;
        b.classList.toggle("active", active);
        b.setAttribute("aria-pressed", String(active));
      });
      renderAll();
    });
  });

  document.querySelectorAll("[data-window]").forEach((btn) => {
    btn.addEventListener("click", () => setWindow(btn.dataset.window));
  });

  document.querySelectorAll("[data-relay-filter]").forEach((btn) => {
    btn.addEventListener("click", () => setRelayFilter(btn.dataset.relayFilter));
  });

  document.querySelectorAll("[data-pr-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.prFilter = btn.dataset.prFilter;
      document.querySelectorAll("[data-pr-filter]").forEach((b) => {
        const active = b === btn;
        b.classList.toggle("active", active);
        b.setAttribute("aria-pressed", String(active));
      });
      renderAll();
    });
  });

  document.querySelectorAll("[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => setTab(btn.dataset.tab));
  });
  document.querySelector(".tablist").addEventListener("keydown", (e) => {
    const tabs = [...document.querySelectorAll("[data-tab]")];
    const i = tabs.indexOf(document.activeElement);
    if (i < 0) return;
    let next = null;
    if (e.key === "ArrowRight") next = tabs[(i + 1) % tabs.length];
    else if (e.key === "ArrowLeft") next = tabs[(i - 1 + tabs.length) % tabs.length];
    else if (e.key === "Home") next = tabs[0];
    else if (e.key === "End") next = tabs[tabs.length - 1];
    if (next) {
      e.preventDefault();
      setTab(next.dataset.tab, true);
    }
  });
  $("view-failures-btn").addEventListener("click", () => {
    setTab("work");
    setTaskFilter("failure");
  });
  $("view-successes-btn").addEventListener("click", () => {
    setTab("work");
    setTaskFilter("all");
  });

  const hashParams = new URLSearchParams(location.hash.slice(1));
  if (hashParams.get("window") && hashParams.get("window") in WINDOW_MS) setWindow(hashParams.get("window"));
  setTab(hashParams.get("tab") || "overview");

  fetchSnapshot(false).then(schedulePoll);
})();
