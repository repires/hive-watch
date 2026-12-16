/* Hive Watch client — safe DOM rendering (no innerHTML with untrusted data) */
(() => {
  "use strict";

  const state = {
    snapshot: null,
    paused: false,
    tab: "overview",
    window: "24h",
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
    chartMetric: "requests",
    chartGran: "hourly",
    modelSearch: "",
    modelSort: { key: "req24", dir: -1 },
    paletteQuery: "",
    paletteIndex: 0,
    lastFetchAt: 0,
    pollIntervalMs: 15000,
    pollProgressTimer: null,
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
    "today": null,
    "24h": 24 * 3600 * 1000,
    "7d": 7 * 24 * 3600 * 1000,
    "30d": 30 * 24 * 3600 * 1000,
    "60d": 60 * 24 * 3600 * 1000,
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
    if (!iso) return state.window === "all";
    const t = Date.parse(iso);
    if (Number.isNaN(t)) return false;
    if (state.window === "today") {
      const d = new Date();
      return t >= Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
    }
    const ms = WINDOW_MS[state.window];
    if (!ms) return true;
    return (Date.now() - t) <= ms;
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

  // Single threshold/tone definitions shared by KPIs, tables, and attention.
  const RATE_GREEN = 75;
  const RATE_AMBER = 50;
  function taskRateTone(rate) {
    if (rate === null || rate === undefined) return "muted";
    return rate >= RATE_GREEN ? "green" : rate >= RATE_AMBER ? "amber" : "red";
  }
  function hiveTone(ready, total) {
    if (total && ready === total) return "green";
    if (!ready) return "red";
    return "amber";
  }
  function staleThresholdSec(snap) {
    return Math.max(90, (snap.poll_interval_seconds || 15) * 4);
  }
  function fmtBucket(t, hourly) {
    const d = new Date(t);
    if (Number.isNaN(d.getTime())) return String(t);
    return hourly
      ? d.toLocaleString([], { day: "numeric", hour: "2-digit", minute: "2-digit" })
      : d.toLocaleDateString([], { month: "short", day: "numeric" });
  }

  function renderPrKpi(snap) {
    const panel = document.querySelector('[data-panel="overview"]');
    if (!panel) return;
    let card = document.getElementById("pr-kpi-card");
    if (!card) {
      card = el("section", { class: "card", id: "pr-kpi-card", "aria-labelledby": "h-pr-kpi" },
        el("div", { class: "card-header" },
          el("div", { class: "card-title-group" },
            el("h2", { id: "h-pr-kpi" }, "Verified PRs per issue attempted"),
            el("span", { class: "meta-text" }, "primary metric · hub run records only · restart abandonments excluded"))),
        el("div", { id: "pr-kpi-body" }));
      panel.insertBefore(card, panel.querySelector(".kpi-grid"));
    }
    const body = document.getElementById("pr-kpi-body");
    body.replaceChildren();
    const kpi = snap.pr_kpi || null;
    if (!kpi) {
      body.appendChild(el("p", { class: "meta-text" }, "No hub run data yet."));
      return;
    }
    for (const win of ["24h", "7d"]) {
      const w = kpi[win] || {};
      const t = w.totals || {};
      const rate = (t.runs || 0) >= 50 && t.issues ? ((t.verified_issues ?? t.verified_prs) * 100 / t.issues).toFixed(1) + "% of issues got a verified PR" : `insufficient data, ${t.runs ?? 0} runs`;
      body.appendChild(el("div", { style: "display:flex;gap:8px;flex-wrap:wrap;align-items:baseline" },
        el("span", { class: "pill pill-muted mono" }, win),
        el("strong", {}, `${t.verified_prs ?? 0} verified PRs / ${t.issues ?? 0} distinct issues (${rate})`),
        el("span", { class: "meta-text" }, `${t.runs ?? 0} eligible runs · ${w.churn_count ?? 0} restart abandonments excluded`)));
      if (w.truncated) {
        body.appendChild(el("p", { class: "meta-text" }, `Undercount: ${(w.truncated_hubs || []).map((h) => `${h.name} (hub returns at most 500 runs; data from ${String(h.coverage_from).slice(0, 16).replace("T", " ")}Z)`).join(", ")}`));
      }
      if ((w.churn_issues || []).length) {
        const shown = w.churn_issues.slice(0, 8).join(", ");
        body.appendChild(el("p", { class: "meta-text" }, `Churn-held issues (${w.churn_issues.length}): ${shown}${w.churn_issues.length > 8 ? " +" + (w.churn_issues.length - 8) + " more" : ""}`));
      }
    }
    body.appendChild(el("p", { class: "meta-text" }, "Detail per model and per hub: Effectiveness tab. Rates need 20+ eligible runs; restart abandonments inside roll windows never count against a model."));
  }

  function renderKPIs(snap) {
    const s = snap.summary;
    const nr = snap.ninerouter;

    $("dashboard-title").textContent = snap.title || "Hive Watch";
    document.title = `${snap.title || "Hive Watch"} — ${s.working}/${s.relays_total} working`;
    $("collect-meta").textContent = `poll ${snap.poll_interval_seconds}s`;

    const gen = new Date(snap.generated_at);
    const ageSec = Math.max(0, Math.floor((Date.now() - gen.getTime()) / 1000));
    const isStale = ageSec > staleThresholdSec(snap);
    $("updated-at").textContent = isStale
      ? `Stale · last update ${formatAgo(snap.generated_at)}`
      : `Updated ${gen.toLocaleTimeString([], { hour12: false })}`;

    const dot = $("global-dot");
    const degraded = !nr.healthy || s.error > 0;
    dot.className = "brand-dot" + (isStale ? " down" : (degraded ? " degraded" : ""));
    const gs = $("global-status");
    if (gs) {
      if (isStale) setPill(gs, "Stale", "red");
      else if (degraded) setPill(gs, "Degraded", "amber");
      else setPill(gs, "Operational", "green");
      gs.title = isStale ? "Collector snapshot is stale — see Needs Attention" : degraded ? "Gateway down or relays in error — see Needs Attention" : "All sources reporting healthy";
    }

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
      let deltaTxt = "";
      const hourly = ((nr.timeseries || {}).hourly || []);
      if (hourly.length >= 48) {
        const prev = hourly.slice(0, 24).reduce((a, b) => a + (b.requests || 0), 0);
        const curr = hourly.slice(24).reduce((a, b) => a + (b.requests || 0), 0);
        if (prev > 0) deltaTxt = ` · ${curr >= prev ? "+" : ""}${Math.round(((curr - prev) / prev) * 100)}% vs prev 24h`;
      }
      $("kpi-9r-sub").textContent = `${nr.combo_name} (${nr.combo_model_count || 0} models) · ${Number(todayWin.requests || 0).toLocaleString("en-US")} req today · ~$${Number(todayWin.est_cost || 0).toFixed(2)}${deltaTxt}`;
    } else {
      setPill($("kpi-9r-rate"), nr.latency_ms !== null ? `${nr.latency_ms}ms` : nr.status, nr.healthy ? "sky" : "red");
      $("kpi-9r-sub").textContent = `${nr.combo_name} (${nr.combo_model_count || 0} models)`;
    }

    $("kpi-hives").textContent = String(s.hives_total);
    setPill(
      $("kpi-hives-health"),
      `${s.hives_healthy}/${s.hives_total} full`,
      hiveTone(s.hives_healthy, s.hives_total)
    );
    $("kpi-hives-sub").textContent = s.hives_healthy === s.hives_total
      ? "All hives fully connected"
      : `${s.hives_total - s.hives_healthy} hive(s) with partial link`;

    const wd = (snap.work_done && snap.work_done[state.window]) || null;
    const winLabel = state.window === "all" ? "All Time" : state.window === "today" ? "Today" : state.window;
    const prsLabel = $("kpi-prs-label");
    if (prsLabel.firstChild) prsLabel.firstChild.nodeValue = `Work Done (${winLabel}) `;
    else prsLabel.textContent = `Work Done (${winLabel})`;
    if (wd) {
      $("kpi-prs").textContent = `${wd.tasks_ok} tasks · ${wd.prs_total} PRs`;
      setPill(
        $("kpi-tasks-ratio"),
        `${wd.tasks_ok} ok · ${wd.tasks_fail} fail`,
        wd.tasks_fail ? "amber" : "green"
      );
      $("kpi-tasks-ratio").title = `${wd.tasks_total} tasks in window (local relay logs only; hub run records are the primary metric — see Verified PRs per issue)`;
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
    const winKey = state.window;
    const u = wins[winKey] || wins["24h"] || null;
    if (!u) return;
    const fmtInt = (v) => Number(v || 0).toLocaleString("en-US");
    $("u-requests").textContent = fmtInt(u.requests);
    $("u-input").textContent = fmtInt(u.input_tokens ?? u.tokens ?? 0);
    $("u-cached").textContent = fmtInt(u.cached_tokens ?? 0);
    $("u-output").textContent = fmtInt(u.output_tokens ?? 0);
    $("u-cost").textContent = `~$${Number(u.est_cost || 0).toFixed(2)}`;
    const WIN_MINS = { "24h": 1440, "7d": 10080, "30d": 43200, "60d": 86400 };
    let mins = WIN_MINS[winKey] || null;
    if (winKey === "today") {
      const now = new Date();
      mins = Math.max(1, (now - Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate())) / 60000);
    }
    const winName = winKey === "today" ? "elapsed today" : winKey;
    $("u-req-note").textContent = mins ? `${formatCompact(Math.round((u.requests || 0) / mins))} rpm avg over ${winName}` : "";
    $("u-in-note").textContent = mins ? `${formatCompact(Math.round((u.input_tokens ?? u.tokens ?? 0) / mins))} tpm avg (input) over ${winName}` : "";
    const bar = $("token-mix-bar");
    bar.replaceChildren();
    const inp = Number(u.input_tokens ?? u.tokens ?? 0);
    const cached = Math.min(inp, Number(u.cached_tokens ?? 0));
    const outp = Number(u.output_tokens ?? 0);
    const total = inp + outp;
    const legend = $("token-mix-legend");
    if (total > 0) {
      bar.setAttribute("role", "img");
      bar.setAttribute("aria-label", `Token mix (${winKey}): input ${fmtInt(inp)} tokens (cached ${fmtInt(cached)}, ${((cached / Math.max(1, inp)) * 100).toFixed(0)}% of input), output ${fmtInt(outp)}; total ${fmtInt(total)}.`);
      const segs = [
        { v: cached, c: "var(--sky)", label: "Cached" },
        { v: inp - cached, c: "var(--violet)", label: "Input (uncached)" },
        { v: outp, c: "var(--green)", label: "Output" },
      ].filter((s) => s.v > 0);
      for (const s of segs) {
        bar.appendChild(el("div", { style: `width:${((s.v / total) * 100).toFixed(1)}%;background:${s.c}`, title: `${s.label}: ${fmtInt(s.v)} (${((s.v / total) * 100).toFixed(1)}% of input+output)` }));
      }
      legend.replaceChildren();
      segs.forEach((s, i) => {
        if (i > 0) legend.appendChild(document.createTextNode(" · "));
        legend.appendChild(el("span", { class: "swatch", style: `background:${s.c}`, "aria-hidden": "true" }));
        legend.appendChild(document.createTextNode(`${s.label} ${fmtInt(s.v)} (${((s.v / total) * 100).toFixed(0)}% of input+output)`));
      });
    } else {
      bar.removeAttribute("role");
      bar.removeAttribute("aria-label");
      legend.textContent = "No token data in selected window.";
    }
  }

  function renderSources(snap) {
    const row = $("sources-row");
    if (!row || !snap.sources) return;
    row.replaceChildren();
    const labels = { docker_relays: "Relays (Docker)", hive_registry: "Hive registry", github_prs: "GitHub PRs", ninerouter_db: "9Router DB", ninerouter_gateway: "Gateway", hub_auth: "Hub auth" };
    for (const [key, label] of Object.entries(labels)) {
      const st = (snap.sources || {})[key] || "unknown";
      const tone = st === "ok" ? "green" : st === "skipped" ? "muted" : st === "error" || st === "down" ? "red" : "amber";
      row.appendChild(el("span", { class: `pill pill-${tone} mono`, title: `${label}: ${st}` }, `${label}: ${st}`));
    }
  }

  function renderUsageChart(snap) {
    const wrap = $("usage-chart");
    wrap.replaceChildren();
    const tiEl0 = $("token-intensity");
    if (tiEl0) tiEl0.textContent = "";
    const ts = (snap.ninerouter || {}).timeseries || {};
    const buckets = state.chartGran === "hourly" ? (ts.hourly || []) : (ts.daily || []);
    const metric = state.chartMetric;
    const labelOf = metric === "requests" ? "Requests" : metric === "tokens" ? "Tokens" : "Est. cost";
    const fmt = metric === "est_cost" ? (v) => `$${Number(v || 0).toFixed(2)}` : (v) => formatCompact(Math.round(v || 0));
    if (!buckets.length) {
      $("chart-headline").textContent = "";
      setPill($("chart-delta"), "no data", "muted");
      wrap.appendChild(el("p", { class: "empty-cell" }, "No usage time-series (9Router DB unavailable)"));
      return;
    }
    const half = Math.floor(buckets.length / 2);
    const prevSum = buckets.slice(0, half).reduce((a, b) => a + (Number(b[metric]) || 0), 0);
    const currSum = buckets.slice(half).reduce((a, b) => a + (Number(b[metric]) || 0), 0);
    const total = prevSum + currSum;
    const hourlyG = state.chartGran === "hourly";
    const fmtExact = metric === "est_cost" ? (v) => `$${Number(v || 0).toFixed(2)}` : (v) => Math.round(v || 0).toLocaleString("en-US");
    $("chart-headline").textContent = `${labelOf} total ${fmt(total)} · ${hourlyG ? "last 48h" : "last 60d"}`;
    const tiEl = $("token-intensity");
    if (tiEl) {
      const hrs = ts.hourly || [];
      if (hrs.length >= 24) {
        const recent = hrs.slice(-3).reduce((a, b) => a + (Number(b.tokens) || 0), 0) / 3;
        const trailing = hrs.slice(-24, -3).reduce((a, b) => a + (Number(b.tokens) || 0), 0) / 21;
        const ratio = trailing > 0 ? (recent / trailing).toFixed(2) : "—";
        tiEl.textContent = "Token burn intensity: last 3h at " + ratio + "x trailing 21h rate (" + formatCompact(Math.round(recent)) + "/h vs " + formatCompact(Math.round(trailing)) + "/h tokens).";
      }
    }
    if (prevSum > 0) {
      const pct = Math.round(((currSum - prevSum) / prevSum) * 100);
      const arrow = pct > 0 ? "▲" : pct < 0 ? "▼" : "●";
      const word = pct > 0 ? "up" : pct < 0 ? "down" : "flat";
      const tone = pct === 0 ? "muted" : metric === "est_cost" ? (pct > 0 ? "amber" : "green") : "sky";
      setPill($("chart-delta"), `${arrow} ${pct > 0 ? "+" : ""}${pct}% ${word} vs prev ${hourlyG ? "24h" : "30d"}`, tone);
    } else {
      setPill($("chart-delta"), "no prev period", "muted");
    }
    if (total === 0) {
      wrap.appendChild(el("p", { class: "empty-cell" }, "No logged usage in this period."));
      return;
    }
    const W = 880;
    const H = 180;
    const base = 158;
    const maxV = Math.max(1, ...buckets.map((b) => Number(b[metric]) || 0));
    const peakIdx = buckets.reduce((bi, b, i) => (Number(b[metric]) || 0) > (Number(buckets[bi][metric]) || 0) ? i : bi, 0);
    const barW = W / buckets.length;
    const colorVar = metric === "requests" ? "var(--sky)" : metric === "tokens" ? "var(--violet)" : "var(--amber)";
    const summary = `${labelOf} chart (${fmtBucket(buckets[0].t, hourlyG)} to ${fmtBucket(buckets[buckets.length - 1].t, hourlyG)} local, ${hourlyG ? "hourly" : "daily"} buckets): total ${fmt(total)}, peak ${fmt(maxV)} at ${fmtBucket(buckets[peakIdx].t, hourlyG)}.`;
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", class: "usage-chart-svg" });
    svg.appendChild(svgEl("line", { x1: 0, y1: base, x2: W, y2: base, style: "stroke:var(--border-strong)", "stroke-width": 1 }));
    buckets.forEach((b, i) => {
      const v = Number(b[metric]) || 0;
      if (!v) return;
      const h = (v / maxV) * 140;
      const r = svgEl("rect", { x: (i * barW + 1).toFixed(1), y: (base - h).toFixed(1), width: Math.max(1, barW - 2).toFixed(1), height: h.toFixed(1), style: `fill:${colorVar}` });
      r.appendChild(svgEl("title", {}, `${fmtBucket(b.t, hourlyG)}: ${fmtExact(v)} ${labelOf}`));
      svg.appendChild(r);
    });
    const svgWrap = el("div", { role: "img", "aria-label": summary, "aria-describedby": "chart-data" });
    svgWrap.appendChild(svg);
    wrap.appendChild(svgWrap);
    wrap.appendChild(el("div", { class: "chart-axis", "aria-hidden": "true" },
      el("span", {}, fmtBucket(buckets[0].t, hourlyG)),
      el("span", {}, `peak ${fmt(maxV)}`),
      el("span", {}, fmtBucket(buckets[buckets.length - 1].t, hourlyG))));
    wrap.appendChild(el("details", { class: "chart-data", id: "chart-data" },
      el("summary", {}, "Data table (exact values)"),
      el("table", {},
        el("thead", {}, el("tr", {}, el("th", { scope: "col" }, "Bucket"), el("th", { scope: "col" }, labelOf))),
        el("tbody", {}, ...buckets.map((b) => el("tr", {}, el("td", {}, fmtBucket(b.t, hourlyG)), el("td", {}, fmtExact(b[metric] || 0))))))));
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
      { key: "today", label: "Today" },
      { key: "24h", label: "Last 24h" },
      { key: "7d", label: "Last 7d" },
      { key: "30d", label: "Last 30d" },
      { key: "60d", label: "Last 60d" },
      { key: "all", label: "All Time" },
    ];
    for (const item of order) {
      const m = wd[item.key];
      if (!m) continue;
      const selected = state.window === item.key;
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
        el("td", {}, el("span", { class: "pill pill-muted mono", title: "Local relay-log rate only — hub records are the primary metric (Verified PRs per issue)" }, "local only")),
        el("td", { class: "mono", style: "font-weight:600" }, String(m.prs_total)),
        el("td", { class: "col-optional" },
          el("div", { style: "display:flex;gap:5px;flex-wrap:wrap" },
            el("span", { class: "pill pill-green" }, `${m.prs_open} open`),
            el("span", { class: "pill pill-violet" }, `${m.prs_merged} merged`),
            el("span", { class: "pill pill-red" }, `${m.prs_closed} closed`)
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

  function formatModelBadge(primary, models, attribution, scope) {
    if (!primary) return el("span", { class: "meta-text" }, "—");
    let list = (models && models.length) ? [...models] : [{ id: primary, calls: 0 }];
    if (attribution === "window" && primary && !list.some((m) => m.id === primary)) {
      list = [{ id: primary, calls: 0 }, ...list];
    }
    const windowish = attribution === "window" || scope === "window";
    const sourceNote = attribution === "exact"
      ? "pinned (requested): gateway calls under this relay's pinned key — the requested model, not proof of which model answered"
      : attribution === "resolved"
        ? (windowish ? "resolved model reported by relay/hub (pinned (requested)); call counts are shared-pool window totals" : "resolved model reported by relay/hub (pinned (requested))")
        : attribution === "window"
          ? "declared combo first; shared 9Router pool calls during this window (not relay-exclusive)"
          : "";
    const wrap = el("span", {
      style: "display:inline-flex;align-items:center;gap:4px;flex-wrap:wrap",
      title: sourceNote ? `Source: ${sourceNote}` : primary,
    });
    for (const m of list) {
      const tone = "muted";
      const label = m.calls ? `${windowish && !(attribution === "resolved" && m.id === primary) ? "~" : ""}${shortModelName(m.id)} (${formatCompact(m.calls)})` : shortModelName(m.id);
      wrap.appendChild(
        el("span", {
          class: `pill pill-${tone} mono`,
          style: "font-size:11px",
          title: `${m.id}${m.calls ? ` · ${m.calls} calls` : ""}${sourceNote ? ` · ${sourceNote}` : ""}`,
        }, label)
      );
    }
    if (windowish) {
      wrap.appendChild(el("span", { class: "pill pill-amber mono", style: "font-size:10px", title: sourceNote }, "shared pool"));
    }
    return wrap;
  }

  function subagentPill(count, running) {
    if (!count) return null;
    const label = `${count} subagent${count === 1 ? "" : "s"}`;
    const title = running === undefined
      ? "Subagents spawned during this task"
      : `${count} spawned during this task · ${running} running now`;
    return el("span", { class: "pill pill-sky mono", style: "font-size:11px", title }, label);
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
    // Primary source: 9Router usageHistory for the selected topbar window.
    // Fallback: log-window counts when no DB is mounted (labelled below).
    const winKey = state.window;
    let rows = usage.length
      ? usage.map((u) => ({ id: u.id, provider: u.provider, req: u.requests?.[winKey] ?? u.requests_24h ?? 0, req1h: u.requests_1h, tokens: u.tokens?.[winKey] ?? u.tokens_24h ?? 0, cost: u.cost?.[winKey] ?? u.est_cost_24h ?? 0 }))
      : (tel.models || []).map((m) => ({ id: m.id, provider: m.provider, req: m.succeeded, req1h: m.succeeded, tokens: null, cost: null }));
    $("nr-window-meta").textContent = usage.length
      ? `Logged requests, ${winKey === "today" ? "today (UTC)" : winKey === "all" ? "all time" : `last ${winKey}`}`
      : `Log window: ${nr.log_window || "1h"} (no DB usage)`;
    document.querySelectorAll("[data-sort]").forEach((b) => {
      const base = { req24: `Req ${winKey}`, tokens: `Tokens ${winKey}`, cost: `Cost ${winKey}` }[b.dataset.sort];
      const on = b.dataset.sort === state.modelSort.key;
      b.textContent = `${base}${on ? (state.modelSort.dir > 0 ? " ↑" : " ↓") : ""}`;
    });
    const totalReqWin = rows.reduce((a, m) => a + (Number(m.req) || 0), 0);
    const mq = state.modelSearch.trim().toLowerCase();
    if (mq) rows = rows.filter((m) => `${m.id} ${m.provider}`.toLowerCase().includes(mq));
    const sk = state.modelSort.key;
    rows.sort((a, b) => {
      const av = sk === "tokens" ? (a.tokens || 0) : sk === "cost" ? (a.cost || 0) : (a.req || 0);
      const bv = sk === "tokens" ? (b.tokens || 0) : sk === "cost" ? (b.cost || 0) : (b.req || 0);
      return state.modelSort.dir * (av - bv) || String(a.id).localeCompare(String(b.id));
    });
    const renderModelHealth = () => {
      const panel = document.querySelector('[data-panel="models"]');
      if (!panel) return;
      const prior = document.getElementById("h-model-health");
      if (prior) prior.closest("section.card")?.remove();
      const telById = new Map((tel.models || []).map((m) => [m.id, m]));
      let data = usage.length
        ? usage.map((u) => {
            const t = telById.get(u.id) || {};
            return {
              id: u.id,
              provider: u.provider,
              ok: u.requests_1h || 0,
              failed: u.failed_attempts_1h ?? t.failed_attempts ?? 0,
              final: u.final_failures_1h ?? t.final_failures ?? 0,
              rate: u.success_rate_1h === undefined || u.success_rate_1h === null ? null : u.success_rate_1h,
              codes: u.error_codes_1h ?? t.error_codes ?? {},
            };
          })
        : (tel.models || []).map((m) => ({
            id: m.id,
            provider: m.provider,
            ok: m.succeeded || 0,
            failed: m.failed_attempts || 0,
            final: m.final_failures || 0,
            rate: null,
            codes: m.error_codes || {},
          }));
      if (mq) data = data.filter((d) => `${d.id} ${d.provider}`.toLowerCase().includes(mq));
      data.sort((a, b) => (b.failed - a.failed) || ((a.rate ?? 101) - (b.rate ?? 101)) || a.id.localeCompare(b.id));
      const healthRows = data.map((d) => {
        const codes = Object.entries(d.codes || {}).sort((x, y) => y[1] - x[1]).slice(0, 2).map(([c, n]) => `${c}x${n}`).join(", ") || "-";
        const band = d.rate === null ? null : d.rate >= 75 ? "good" : d.rate >= 50 ? "warn" : "bad";
        const shortName = d.id.includes("/") ? d.id.slice(d.id.indexOf("/") + 1) : d.id;
        return el("tr", {},
          el("td", { class: "mono", style: "font-size:12px", title: d.id }, shortName),
          el("td", { class: "num mono" }, formatCompact(d.ok)),
          el("td", { class: "num mono", style: d.failed ? "color:var(--red);font-weight:600" : "" }, formatCompact(d.failed)),
          el("td", { class: "num mono" }, formatCompact(d.final)),
          el("td", {},
            el("div", { style: "display:flex;align-items:center;gap:6px" },
              band ? el("div", { class: "share-bar", "aria-hidden": "true" }, el("div", { class: `health-fill health-fill-${band}`, style: `width:${d.rate}%` })) : null,
              el("span", { class: "mono" }, d.rate === null ? "-" : `${d.rate}%`))),
          el("td", { class: "mono", style: "font-size:12px" }, codes));
      });
      if (!healthRows.length) {
        healthRows.push(el("tr", {}, el("td", { colspan: 6, class: "empty-cell" }, "No model health data yet")));
      }
      const card = el("section", { class: "card", "aria-labelledby": "h-model-health" },
        el("div", { class: "card-header" },
          el("div", { class: "card-title-group" },
            el("h2", { id: "h-model-health" }, "Model success / failure"),
            el("span", { class: "meta-text" }, `Last hour (${nr.log_window || "1h"} log window; OK from usage DB)`))),
        el("p", { class: "meta-text" }, "Failed attempts = upstream errors in 9Router logs (the combo then fails over to the next account/model). Final failures = requests that still failed after all failover. Attempt success = OK / (OK + failed attempts). Green 75%+ - Amber 50-74% - Red under 50%."),
        el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-labelledby": "h-model-health" },
          el("table", { class: "data-table" },
            el("caption", { class: "visually-hidden" }, "Per-model success and failure over the last hour, from the 9Router usage database and logs"),
            el("thead", {}, el("tr", {},
              el("th", { scope: "col" }, "Model"),
              el("th", { scope: "col", class: "num" }, "OK 1h"),
              el("th", { scope: "col", class: "num" }, "Failed attempts"),
              el("th", { scope: "col", class: "num" }, "Final failures"),
              el("th", { scope: "col" }, "Attempt success"),
              el("th", { scope: "col" }, "Top errors"))),
            el("tbody", {}, ...healthRows))));
      panel.appendChild(card);
    };
    renderModelHealth();
    const renderComboPins = () => {
      const panel = document.querySelector('[data-panel="models"]');
      if (!panel) return;
      const prior = document.getElementById("h-combo-pins");
      if (prior) prior.closest("section.card")?.remove();
      const combo = nr.combo_models || (tel.models || []).filter((m) => m.in_combo).map((m) => m.id);
      const norm = (s) => { const p = String(s || "").split("/"); return p.length > 2 && p[0] === p[1] ? p.slice(1).join("/") : String(s || ""); };
      const pinCounts = {};
      for (const r of snap.relays || []) {
        const key = norm(String(r.model || "").replace(/^9router\//, ""));
        if (key && !key.startsWith("rotation (")) pinCounts[key] = (pinCounts[key] || 0) + 1;
        for (const rot of r.model_rotation || []) {
          const rk = norm(String(rot).replace(/^9router\//, ""));
          if (rk) pinCounts[rk] = (pinCounts[rk] || 0) + 1;
        }
      }
      const comboSet = new Set(combo.map(norm));
      const chips = combo.map((cid) => {
        const n = pinCounts[norm(cid)] || 0;
        return el("span", { class: `pill ${n ? "pill-sky" : "pill-muted"} mono`, title: cid },
          norm(cid) + (n ? ` · pinned on ${n} relay${n === 1 ? "" : "s"}` : " · combo only"));
      });
      const outside = Object.keys(pinCounts).filter((m) => !comboSet.has(m));
      const card = el("section", { class: "card", "aria-labelledby": "h-combo-pins" },
        el("div", { class: "card-header" },
          el("div", { class: "card-title-group" },
            el("h2", { id: "h-combo-pins" }, `Pinned in router combo (${nr.combo_name || "combo"})`),
            el("span", { class: "meta-text" }, `strategy: ${nr.combo_strategy || "?"} · ${combo.length} models configured in 9Router`))),
        el("p", { class: "meta-text" }, "Models configured in the 9Router combo. “Pinned on N relays” = relays whose declared AGENT_MODEL is that model via the router; combo-only models serve shared-pool rotation and no relay is pinned to them."),
        el("div", { style: "display:flex;gap:6px;flex-wrap:wrap" }, ...(chips.length ? chips : [el("span", { class: "meta-text" }, "No combo models reported by the gateway yet")])),
        outside.length ? el("p", { class: "meta-text" }, "Pinned on relays but not in the router combo: " + outside.join(", ")) : null);
      panel.appendChild(card);
    };
    renderComboPins();
    if (!rows.length) {
      tbody.appendChild(el("tr", {}, el("td", { colspan: 9, class: "empty-cell" }, mq ? "No models match search" : "No model usage yet")));
      return;
    }

    for (const m of rows) {
      const shortName = m.id.includes("/") ? m.id.slice(m.id.indexOf("/") + 1) : m.id;
      const t = tally.get(m.id) || {};
      const provTone = "muted";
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
          el("td", { class: "num mono" }, formatCompact(m.req)),
          el("td", { class: "num mono col-optional" }, formatCompact(m.req1h)),
          el("td", { class: "num mono col-optional" }, m.tokens === null ? "—" : formatCompact(m.tokens)),
          el("td", { class: "num mono col-optional" }, m.cost === null ? "—" : `$${Number(m.cost).toFixed(2)}`),
          el("td", { class: "num mono col-optional" },
            el("div", { style: "display:flex;align-items:center;gap:6px;justify-content:flex-end" },
              el("div", { class: "share-bar", "aria-hidden": "true" },
                el("div", { class: "share-fill", style: `width:${totalReqWin > 0 ? (((m.req || 0) / totalReqWin) * 100).toFixed(1) : 0}%` })),
              el("span", {}, totalReqWin > 0 ? `${(((m.req || 0) / totalReqWin) * 100).toFixed(1)}%` : "—"))),
          el("td", {}, tasksCell),
          el("td", { class: "num mono" }, t.prs_total ? String(t.prs_total) : "—")
        )
      );
    }
    renderModelHealth();
  }

  function openRelayDialog(relay, openerFkey = `relay:${relay.name}`, hiveNames = null) {
    state.dialogOpenerFkey = openerFkey;
    const dlg = $("relay-dialog");
    $("dialog-title").textContent = relay.name;
    const body = $("dialog-body");
    body.replaceChildren();

    const dl = el("dl", { class: "kv-list" },
      el("dt", {}, "Backend"), el("dd", {}, `${relay.backend} · ${relay.provider || "—"}`),
      el("dt", {}, "Pinned model (requested)"), el("dd", { class: "mono" }, relay.model || "—"),
      el("dt", {}, "State"), el("dd", {}, relay.state_label),
      el("dt", {}, "Hives Ready"), el("dd", { class: "mono" }, `${relay.hives_ready}/${relay.hives_total}`),
      el("dt", {}, "Subagents running"), el("dd", { class: "mono" }, String(relay.subagents))
    );
    if ((relay.hubs_blocked || []).length) {
      dl.appendChild(el("dt", {}, "Hubs this pin cannot join"));
      dl.appendChild(el("dd", { class: "mono" }, relay.hubs_blocked.map((h) => (hiveNames && hiveNames[h]) || h).join(", ")));
      dl.appendChild(el("dt", {}, "Hub connection"));
      dl.appendChild(el("dd", {}, "Disabled on blocked hubs by sync_hub_model_policy.py; hub also rejects this model at connect"));
    }
    if (relay.started_at) {
      dl.appendChild(el("dt", {}, "Relay since"));
      dl.appendChild(el("dd", { class: "mono" }, el("time", { datetime: relay.started_at, title: relay.started_at }, formatAgo(relay.started_at))));
    }
    if (relay.idle_reason) {
      dl.appendChild(el("dt", {}, "Idle reason"));
      dl.appendChild(el("dd", {}, relay.idle_reason));
    }
    if (relay.task && relay.task.started_at) {
      const elapsed = Math.floor((Date.now() - Date.parse(relay.task.started_at)) / 1000);
      if (!Number.isNaN(elapsed) && elapsed >= 0) {
        dl.appendChild(el("dt", {}, "Working for"));
        dl.appendChild(el("dd", { class: "mono" }, formatDuration(elapsed)));
      }
    }
    if (relay.task) {
      dl.appendChild(el("dt", {}, "Subagents spawned (task)"));
      dl.appendChild(el("dd", { class: "mono" }, String(relay.task.subagents ?? relay.subagents)));
    }
    if (relay.task && relay.task.url) {
      dl.appendChild(el("dt", {}, "Active Issue"));
      dl.appendChild(el("dd", {}, el("a", { href: relay.task.url, target: "_blank", rel: "noopener noreferrer" }, `${relay.task.repo}#${relay.task.issue}`)));
    }
    if (relay.task && relay.task.primary_model) {
      const modeTag = relay.task.model_attribution === "resolved"
        ? (relay.task.model_scope === "window" ? "resolved model (pool-wide window counts)" : "resolved model")
        : relay.task.model_attribution === "exact" ? "pinned (requested)" : "shared pool window";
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

    const runs = (((state.snapshot || {}).tasks || {}).all || []).filter((t) => t.relay === relay.name).slice(0, 8);
    body.appendChild(el("h3", { class: "meta-text", style: "margin:14px 0 6px" }, "Recent runs"));
    const runsBox = el("div", { class: "simple-list" });
    if (!runs.length) {
      runsBox.appendChild(el("p", { class: "empty-cell" }, "No completed runs in snapshot."));
    } else {
      for (const t of runs) {
        const tone = t.outcome === "success" ? "green" : t.outcome === "failure" ? "red" : "muted";
        const refNode = t.url
          ? el("a", { href: t.url, "data-fkey": `dialog-task:${t.url}`, target: "_blank", rel: "noopener noreferrer", class: "mono", style: "font-size:12px" }, t.ref || "—", el("span", { class: "visually-hidden" }, "(opens in new tab)"))
          : el("span", { class: "mono", style: "font-size:12px" }, t.ref || "—");
        runsBox.appendChild(el("div", { class: "simple-item" },
          el("span", { class: `pill pill-${tone}` }, t.outcome || "—"),
          refNode,
          el("span", { class: "meta-text" }, t.gh_label || t.kind || ""),
          el("span", { class: "meta-text mono" }, formatDuration(t.duration_sec || 0)),
          el("span", { class: "meta-text" }, formatAgo(t.ended_at))));
      }
    }
    body.appendChild(runsBox);

    if (typeof dlg.showModal === "function") dlg.showModal();
    $("dialog-close").focus();
  }

  function renderRelays(snap) {
    const hiveNames = Object.fromEntries((snap.hives || []).map((h) => [h.host, h.name]));
    const q = state.relaySearch.trim().toLowerCase();
    const list = (snap.relays || []).filter((r) => {
      if (state.relayFilter !== "all" && r.state !== state.relayFilter) return false;
      if (q) {
        const hay = `${r.name} ${r.state_label} ${r.backend} ${r.model}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    $("relay-count-badge").textContent = `${list.length} of ${snap.relays.length}`;
    const allRelays = snap.relays || [];
    const counts = {
      all: allRelays.length,
      working: allRelays.filter((r) => r.state === "working").length,
      waiting: allRelays.filter((r) => r.state === "waiting").length,
      error: allRelays.filter((r) => r.state === "error").length,
    };
    const pillLabels = { all: "All", working: "Working", waiting: "Waiting", error: "Error" };
    document.querySelectorAll("[data-relay-filter]").forEach((b) => {
      b.textContent = `${pillLabels[b.dataset.relayFilter]} (${counts[b.dataset.relayFilter] ?? 0})`;
    });
    const pinCounts = {};
    for (const r of allRelays) {
      const key = r.model || "unknown";
      pinCounts[key] = (pinCounts[key] || 0) + 1;
    }
    const pinsEl = $("relay-pins-summary");
    if (pinsEl) {
      const blockedRelays = allRelays.filter((r) => (r.hubs_blocked || []).length);
      const blockedHosts = new Set(blockedRelays.flatMap((r) => r.hubs_blocked || []));
      pinsEl.textContent = "Pinned models: " + Object.entries(pinCounts).sort((a, b) => b[1] - a[1]).map(([m, n]) => m.replace(/^9router\//, "") + " ×" + n).join(" · ")
        + (blockedRelays.length ? ` · ⚠ ${blockedRelays.length} relay(s) pinned to models blocked on ${blockedHosts.size} strict hub(s) — must not connect there` : "");
    }
    const tbody = $("relays-body");
    tbody.replaceChildren();
    if (!list.length) {
      tbody.appendChild(el("tr", {}, el("td", { colspan: 5, class: "empty-cell" }, (snap.relays || []).length ? `No relays match — ${(snap.relays || []).length} total. Clear search or pick another state.` : "No relays reporting yet — collector may be starting or Docker is unreachable.")));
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
            r.task.primary_model ? formatModelBadge(r.task.primary_model, r.task.models, r.task.model_attribution, r.task.model_scope) : null
          )
        : el("span", { class: `pill pill-${stateTone}` }, r.state_label);

      const tr = el("tr", { class: "clickable", onclick: () => openRelayDialog(r, undefined, hiveNames) },
        el("td", { class: "mono" }, el("button", { type: "button", class: "relay-name-btn mono", "data-fkey": `relay:${r.name}`, "aria-label": `Relay details for ${r.name}`, onclick: (e) => { e.stopPropagation(); openRelayDialog(r, undefined, hiveNames); } }, r.name)),
        el("td", {}, el("span", { class: `pill pill-${hiveTone} mono` }, `${r.hives_ready}/${r.hives_total}`)),
        el("td", {}, statusCell),
        el("td", { class: "num mono col-optional" }, r.subagents ? String(r.subagents) : "—"),
        el("td", { class: "mono col-optional", title: (r.model || "") + ((r.hubs_blocked || []).length ? " — blocked on: " + r.hubs_blocked.join(", ") : "") },
          r.model ? r.model.replace(/^9router\//, "") : "—",
          (r.hubs_blocked || []).length ? el("span", { class: "pill pill-red", style: "margin-left:6px" }, `blocked on ${r.hubs_blocked.length} hub(s)`) : null)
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
      { key: "open_needs_attention", label: "Needs Attention", pill: "Needs attention", tone: "amber", states: ["all", "open"] },
      { key: "open_draft", label: "Draft PRs", pill: "Draft", tone: "sky", states: ["all", "open", "draft"] },
      { key: "open_active", label: "Open PRs", pill: "Open", tone: "green", states: ["all", "open"] },
      { key: "merged", label: "Merged", pill: "Merged", tone: "violet", states: ["all", "merged"] },
      { key: "closed", label: "Closed", pill: "Closed", tone: "red", states: ["all", "closed"] },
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
            el("span", { class: `pill pill-${sec.tone}` }, sec.pill),
            pr.primary_model ? formatModelBadge(pr.primary_model, pr.models, pr.model_attribution, pr.model_scope) : null,
            pr.relay ? el("span", { class: "pill pill-muted mono", style: "font-size:11px" }, pr.relay) : null,
            el("span", { title: pr.updated_at || pr.created_at || "" }, `${sec.key.startsWith("open") ? "waiting" : "updated"} ${formatAgo(pr.updated_at || pr.created_at)}`)
          );
          for (const lbl of (pr.labels || []).slice(0, 4)) {
            meta.appendChild(el("span", { class: "label-tag" }, lbl));
          }
          ul.appendChild(
            el("li", { class: "pr-item" },
              el("div", { class: "pr-item-top" },
                el("a", { class: "pr-link", "data-fkey": `pr:${pr.url}`, href: pr.url, target: "_blank", rel: "noopener noreferrer" },
                  `${pr.ref} — ${pr.title}`, el("span", { class: "visually-hidden" }, "(opens in new tab)"))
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
    const revokedHosts = new Set((((snap.hub_auth || {}).revoked) || []).map((r) => r.host));
    const queueTotals = {};
    for (const h of snap.hives || []) {
      for (const q of h.queues || []) queueTotals[q.state] = (queueTotals[q.state] || 0) + q.count;
    }
    const qs = Object.entries(queueTotals).sort((x, y) => (x[0] === "working" ? -1 : y[0] === "working" ? 1 : y[1] - x[1]));
    $("hives-queue-summary").textContent = qs.length
      ? `Queue fleet-wide: ${qs.slice(0, 4).map(([s, n]) => `${n} ${s}`).join(" · ")}${qs.length > 4 ? ` · +${qs.length - 4} more states` : ""}`
      : "";
    const tbody = $("hives-body");
    tbody.replaceChildren();
    const hives = snap.hives || [];
    if (!hives.length) {
      tbody.appendChild(el("tr", {}, el("td", { colspan: 4, class: "empty-cell" }, "No live hive subscriptions")));
      return;
    }
    for (const h of hives) {
      const linkWrap = el("div", { style: "display:flex;gap:4px;flex-wrap:wrap" },
        el("span", { class: `pill pill-${hiveTone(h.connected, h.total)} mono`, title: `${h.connected} of ${h.total} relays connected` }, `${h.connected}/${h.total}`)
      );
      for (const [k, v] of Object.entries(h.issues || {})) {
        linkWrap.appendChild(el("span", { class: "pill pill-red" }, `${k}×${v}`));
      }
      if (revokedHosts.has(h.host)) {
        linkWrap.appendChild(el("span", { class: "pill pill-amber", title: "Registration token rejected by this hub (known revoked pending model decision; see relay logs)" }, "token rejected"));
      }
      if (h.policy_strict) {
        linkWrap.appendChild(el("span", { class: "pill pill-red", title: "Strict model allowlist: " + (h.allow_models || []).join(", ") + " — " + (h.eligible_relays ?? "?") + "/" + h.total + " relays eligible, " + (h.blocked_relays ?? 0) + " blocked" }, "strict allowlist"));
        linkWrap.appendChild(el("span", { class: "pill pill-sky", title: "Relays whose pinned model this hub allows" }, `${h.eligible_relays ?? "?"}/${h.total} eligible`));
      } else if (!h.policy_available) {
        linkWrap.appendChild(el("span", { class: "pill pill-muted", title: "Hub does not publish its model policy (older version) — eligibility unknown" }, "policy unknown"));
      }
      if (h.blocked_connected) {
        linkWrap.appendChild(el("span", { class: "pill pill-red", title: "Relay(s) with a blocked pinned model are still connected here — run sync_hub_model_policy.py --apply" }, `blocked×${h.blocked_connected} connected`));
      }
      const qWrap = el("div", { style: "display:flex;gap:4px;flex-wrap:wrap" });
        for (const q of (h.queues || []).slice(0, 3)) {
          const tone = q.state === "working" ? "green" : q.state.startsWith("filtered:") ? "amber" : "muted";
          qWrap.appendChild(el("span", { class: `pill pill-${tone}` }, `${q.state}×${q.count}`));
        }
        if (h.actionable_items > 0) {
          qWrap.appendChild(el("span", { class: "pill pill-sky", title: "Actionable items waiting in this hive" }, `${h.actionable_items} actionable`));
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
    const revokedAuth = ((snap.hub_auth || {}).revoked) || [];
    if (revokedAuth.length) {
      const names = revokedAuth.slice(0, 3).map((r) => r.name || r.host).join(", ");
      items.push({ tone: "amber", text: "Registration token rejected by " + revokedAuth.length + " hub(s): " + names + (revokedAuth.length > 3 ? " +" + (revokedAuth.length - 3) + " more" : "") + " — known revoked pending model decision; relays degraded there (see Fleet)", action: () => setTab("fleet") });
    }
    const omittedAuth = (((snap.hub_auth || {}).omitted) || []);
    if (omittedAuth.length) {
      const names = omittedAuth.slice(0, 3).map((r) => r.name || r.host).join(", ");
      items.push({ tone: "amber", text: "Revoked hub(s) omitted from all relays by sync script: " + names + (omittedAuth.length > 3 ? " +" + (omittedAuth.length - 3) + " more" : "") + " — not connecting there; re-add only if the token is reissued", action: () => setTab("fleet") });
    }
    if (!nr.healthy) {
      items.push({ tone: "red", text: `9Router gateway unreachable (${nr.status || "unknown"})`, action: () => setTab("models") });
    }
    const hr = ((nr.token_saver || {}).headroom) || {};
    if (hr.enabled && !hr.healthy) {
      items.push({ tone: "red", text: "Headroom compression service down", action: () => setTab("models") });
    }
    if (snap.prs && snap.prs.error) {
      items.push({ tone: "red", text: `GitHub PR fetch failed: ${snap.prs.error}`, action: () => setTab("prs") });
    }
    const needs = classifyPrs((snap.prs || {}).items).open_needs_attention.length;
    if (needs) {
      items.push({ tone: "amber", text: `${needs} PR(s) need attention (labelled)`, action: () => setTab("prs") });
    }
    const wd24 = (snap.work_done || {})["24h"];
    const hub24w = ((snap.pr_kpi || {})["24h"] || {});
    const hub24 = ((hub24w.totals || {}).runs || 0) + (hub24w.churn_count || 0);
    const local24 = wd24 ? (wd24.tasks_total || 0) : 0;
    if (wd24 && hub24 > 0 && local24 > 0 && (local24 > 2 * hub24 || hub24 > 2 * local24)) {
      items.push({ tone: "amber", text: `Local and hub 24h run counts diverge (${local24} local vs ${hub24} hub) — local relay history may be incomplete after recreates; hub records are primary`, action: () => setTab("effectiveness") });
    }
    const q24 = (((snap.quality || {}).windows || {})["24h"]) || null;
    if (q24 && q24.runs >= 10 && q24.inconclusive_rate >= 30) {
      items.push({ tone: "amber", text: q24.inconclusive + " of " + q24.runs + " runs in 24h exited without a conclusion (" + q24.inconclusive_rate + "%)", action: () => setTab("effectiveness") });
    }
    const mf = snap.model_floor || null;
    if (mf && (mf.hubs || []).length) {
      const hostStatus = {};
      mf.hubs.forEach((r) => {
        const s = hostStatus[r.host] || (hostStatus[r.host] = new Set());
        s.add(r.status);
      });
      const badHosts = Object.keys(hostStatus).filter((host) => {
        const s = hostStatus[host];
        return !s.has("ranked") && !s.has("unavailable");
      });
      if (badHosts.length) {
        items.push({ tone: "amber", text: "Model floor risk: no declared model is ranked/accepted on " + badHosts.length + " of " + mf.hubs_total + " hubs — relays may fail to start there when the floor lands (see Effectiveness tab, Model floor watch)", action: () => setTab("effectiveness") });
      }
    }
    const blockedConnected = (snap.hives || []).reduce((acc, h) => acc + (h.blocked_connected || 0), 0);
    if (blockedConnected) {
      items.push({ tone: "amber", text: blockedConnected + " relay connection(s) to strict hub(s) their pinned model cannot join — run sync_hub_model_policy.py --apply on Matrix (see Effectiveness tab)", action: () => setTab("fleet") });
    }
    const gen = Date.parse(snap.generated_at || "");
    if (!Number.isNaN(gen) && (Date.now() - gen) / 1000 > staleThresholdSec(snap)) {
      items.push({ tone: "red", text: `Snapshot stale — last collector update ${formatAgo(snap.generated_at)}`, action: null });
    }

    const list = $("attention-list");
    list.replaceChildren();
    $("attention-badge").textContent = String(items.length);
    $("attention-badge").className = items.length ? "count-badge badge-alert" : "count-badge";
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

  function renderQuality(snap) {
    const metricsBox = $("quality-metrics");
    const windowsWrap = $("quality-windows-wrap");
    const breakdown = $("quality-breakdown");
    const badge = $("quality-badge");
    const summaryEl = $("quality-summary");
    const noteEl = $("quality-note");
    if (!metricsBox || !windowsWrap || !breakdown) return;
    metricsBox.replaceChildren();
    windowsWrap.replaceChildren();
    breakdown.replaceChildren();
    const q = snap.quality || null;
    const win = q && q.windows ? (q.windows[state.window] || q.windows.all) : null;
    const winLabel = state.window === "all" ? "all retained history" : state.window === "today" ? "today" : state.window;
    if (!q || !win) {
      badge.textContent = "—";
      summaryEl.textContent = "";
      noteEl.textContent = "Waiting for collector quality data…";
      metricsBox.appendChild(el("p", { class: "empty-cell" }, "No run-quality data in this snapshot (collector not updated yet)."));
      return;
    }
    const tile = (label, value, sub) => el("div", { class: "conc-tile" },
      el("span", { class: "conc-tile-label" }, label),
      el("span", { class: "conc-tile-value" }, value),
      sub ? el("span", { class: "conc-tile-sub" }, sub) : null);
    metricsBox.appendChild(tile("Runs", String(win.runs), win.hub_matched + " hub-matched"));
    metricsBox.appendChild(tile("Concluded", win.concluded_rate + "%", win.concluded + " runs"));
    metricsBox.appendChild(tile("Inconclusive", win.inconclusive_rate + "%", win.inconclusive + " exited without conclusion"));
    metricsBox.appendChild(tile("Verified artifact", win.artifact_rate + "%", win.verified_pr + " PR · " + win.verified_comment + " comment"));
    metricsBox.appendChild(tile("Fast-exit (<120s)", win.fast_exit_rate + "%", win.fast_exit + " runs"));
    metricsBox.appendChild(tile("Median duration", win.median_duration_sec != null ? formatDuration(Math.round(win.median_duration_sec)) : "—", win.stash_exit + " stash exits"));
    badge.textContent = win.concluded_rate + "% concluded";
    summaryEl.textContent = winLabel + " · hub " + q.hubs_ok + "/" + q.hubs_total + " · matched " + q.matched_local + "/" + q.local_runs + " local";
    const winKeys = ["today", "24h", "7d", "30d", "60d", "all"];
    const winLabels = { today: "Today", "24h": "24h", "7d": "7d", "30d": "30d", "60d": "60d", all: "All" };
    windowsWrap.appendChild(el("table", { class: "data-table" },
      el("caption", { class: "visually-hidden" }, "Run conclusion quality by time window: concluded, inconclusive (exited without a conclusion), verified PR and comment artifacts, failures, abandoned, and fast exits"),
      el("thead", {}, el("tr", {},
        el("th", { scope: "col" }, "Window"),
        el("th", { scope: "col", class: "num" }, "Runs"),
        el("th", { scope: "col", class: "num" }, "Concluded %"),
        el("th", { scope: "col", class: "num" }, "Inconclusive"),
        el("th", { scope: "col", class: "num" }, "Verified PR"),
        el("th", { scope: "col", class: "num" }, "Verified comment"),
        el("th", { scope: "col", class: "num" }, "Failed"),
        el("th", { scope: "col", class: "num" }, "Abandoned"),
        el("th", { scope: "col", class: "num" }, "Fast-exit"))),
      el("tbody", {}, ...winKeys.map((key) => {
        const w = q.windows[key] || {};
        const label = winLabels[key] + (w.truncated ? " †" : "");
        return el("tr", {},
          el("td", {}, state.window === key ? el("strong", {}, label) : label),
          el("td", { class: "num mono" }, String(w.runs != null ? w.runs : "—")),
          el("td", { class: "num mono" }, w.concluded_rate != null ? w.concluded_rate + "%" : "—"),
          el("td", { class: "num mono" }, String(w.inconclusive != null ? w.inconclusive : "—")),
          el("td", { class: "num mono" }, String(w.verified_pr != null ? w.verified_pr : "—")),
          el("td", { class: "num mono" }, String(w.verified_comment != null ? w.verified_comment : "—")),
          el("td", { class: "num mono" }, String(w.failed != null ? w.failed : "—")),
          el("td", { class: "num mono" }, String(w.abandoned != null ? w.abandoned : "—")),
          el("td", { class: "num mono" }, String(w.fast_exit != null ? w.fast_exit : "—")));
      }))));
    const hubRows = (q.hubs || []).map((h2) => el("tr", {},
      el("td", {}, h2.name || h2.host || "—"),
      el("td", { class: "num mono" }, String(h2.runs)),
      el("td", { class: "num mono" }, String(h2.inconclusive)),
      el("td", { class: "num mono" }, String(h2.concluded)),
      el("td", { class: "num mono" }, String(h2.failed)),
      el("td", { class: "num mono" }, String(h2.abandoned))));
    const busySpark = (busy) => {
      const vals = Array.isArray(busy) ? busy : [];
      if (!vals.length) return "—";
      const pts = vals.map((v, i) => (i * 3).toFixed(1) + "," + (16 - Math.min(1, Number(v) || 0) * 14).toFixed(1)).join(" ");
      const svg = svgEl("svg", { viewBox: "0 0 72 18", width: "72", height: "18", "aria-hidden": "true" });
      svg.appendChild(svgEl("polyline", { points: pts, fill: "none", style: "stroke:var(--sky)", "stroke-width": 1.5 }));
      return svg;
    };
    const relayRows = (q.relays || []).map((r) => el("tr", {},
      el("td", { class: "mono" }, r.name),
      el("td", { class: "num mono" }, String(r.runs)),
      el("td", { class: "num mono" }, String(r.verified_artifact)),
      el("td", { class: "num mono" }, String(r.inconclusive)),
      el("td", { class: "num mono" }, String(r.fast_exit)),
      el("td", { class: "num mono" }, r.median_duration_sec != null ? formatDuration(Math.round(r.median_duration_sec)) : "—"),
      el("td", {}, busySpark(r.busy_24h))));
    const breakdownTable = (title, heads, rows, emptyText) => el("div", {},
      el("h3", {}, title),
      el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": title },
        el("table", { class: "data-table" },
          el("thead", {}, el("tr", {}, ...heads.map((h3) => el("th", { scope: "col", class: h3 === "" ? "" : "num" }, h3)))),
          el("tbody", {}, ...(rows.length ? rows : [el("tr", {}, el("td", { colspan: String(heads.length), class: "empty-cell" }, emptyText))])))));
    breakdown.appendChild(breakdownTable("By hub (worst inconclusive first)", ["", "Runs", "Inconclusive", "Concluded", "Failed", "Abandoned"], hubRows, "No hub run data yet"));
    breakdown.appendChild(breakdownTable("By relay (retained local runs)", ["", "Runs", "Verified artifact", "Inconclusive", "Fast-exit", "Median duration", "Busy 24h"], relayRows, "No local runs yet"));
    const cul = (q.culprits && (q.culprits[state.window] || q.culprits.all)) || null;
    if (cul) {
      const culBlock = el("div", {},
        el("h3", {}, "Possible culprits — non-concluded analysis (" + winLabel + ", " + cul.bad_runs + " non-concluded runs)"));
      if ((cul.hints || []).length) {
        culBlock.appendChild(el("ul", {}, ...cul.hints.map((h4) => el("li", {}, h4))));
      } else {
        culBlock.appendChild(el("p", { class: "meta-text" }, "No dominant pattern passes the alert thresholds in this window — see the breakdowns below."));
      }
      const culTable = (title, heads, rows, emptyText) => el("div", {},
        el("h3", {}, title),
        el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": title },
          el("table", { class: "data-table" },
            el("thead", {}, el("tr", {}, ...heads.map((h4, idx) => el("th", { scope: "col", class: idx === 0 ? "" : "num" }, h4)))),
            el("tbody", {}, ...(rows.length ? rows : [el("tr", {}, el("td", { colspan: String(heads.length), class: "empty-cell" }, emptyText))])))));
      const cohortRows = (rows) => (rows || []).map((e) => el("tr", {},
        el("td", {}, e.key),
        el("td", { class: "num mono" }, String(e.runs)),
        el("td", { class: "num mono" }, e.concluded_rate + "%"),
        el("td", { class: "num mono" }, String(e.inconclusive)),
        el("td", { class: "num mono" }, String(e.failed)),
        el("td", { class: "num mono" }, String(e.abandoned))));
      const cohortHeads = ["Cohort", "Runs", "Concluded %", "Inconclusive", "Failed", "Abandoned"];
      culBlock.appendChild(culTable("Failure reasons", ["Group", "Runs", "% of non-concluded"],
        (cul.reasons || []).map((r) => el("tr", {},
          el("td", { class: "mono" }, r.group),
          el("td", { class: "num mono" }, String(r.count)),
          el("td", { class: "num mono" }, r.pct_of_non_concluded + "%"))),
        "No non-concluded runs"));
      culBlock.appendChild(culTable("Top failure texts (hub-reported)", ["Reason", "Runs"],
        (cul.top_reasons || []).map((r) => el("tr", {},
          el("td", {}, r.text),
          el("td", { class: "num mono" }, String(r.count)))),
        "No failure texts"));
      culBlock.appendChild(culTable("By effort cohort", cohortHeads, cohortRows(cul.by_effort), "No effort data"));
      culBlock.appendChild(culTable("By duration bucket", cohortHeads, cohortRows(cul.by_duration), "No duration data"));
      culBlock.appendChild(culTable("By repeat offers", cohortHeads, cohortRows(cul.by_repeat), "No repeat-offer data"));
      culBlock.appendChild(culTable("By fleet concurrency at run start", cohortHeads, cohortRows(cul.by_concurrency), "No concurrency coverage"));
      culBlock.appendChild(culTable("Token burn by outcome class", ["Class", "Runs with token data", "Median input tokens"],
        [
          ...Object.entries(cul.tokens_by_class || {}).map(([cls, v]) => el("tr", {},
            el("td", {}, cls),
            el("td", { class: "num mono" }, String(v.n)),
            el("td", { class: "num mono" }, v.median_input_tokens != null ? formatCompact(Math.round(v.median_input_tokens)) : "—"))),
          ...(cul.tokens_per_verified_pr != null ? [el("tr", {},
            el("td", {}, "per verified PR (all runs tokens / verified PRs)"),
            el("td", { class: "num mono" }, String(cul.verified_pr_count != null ? cul.verified_pr_count : "—")),
            el("td", { class: "num mono" }, formatCompact(Math.round(cul.tokens_per_verified_pr)) + " avg"))] : []),
        ],
        "No token data"));
      culBlock.appendChild(culTable("Top repos by non-concluded runs", cohortHeads, cohortRows(cul.top_repos), "No repo data"));
      breakdown.appendChild(culBlock);
    }
    const prKpi = snap.pr_kpi || null;
    if (prKpi) {
      const rateCell = (r) => r.insufficient ? el("span", { class: "pill pill-muted mono" }, `insufficient data (${r.runs} runs)`) : el("span", { class: `pill mono ${r.rate === 0 ? "pill-red" : "pill-green"}` }, `${r.rate}%`);
      const kpiTable = (title, rows, firstHead, firstVal) => {
        if (!rows.length) return null;
        return el("div", {},
          el("h3", {}, title),
          el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": title },
            el("table", { class: "data-table" },
              el("thead", {}, el("tr", {},
                el("th", { scope: "col" }, firstHead),
                el("th", { scope: "col", class: "num" }, "Eligible runs"),
                el("th", { scope: "col", class: "num" }, "Distinct issues"),
                el("th", { scope: "col", class: "num" }, "Verified PRs"),
                el("th", { scope: "col" }, "Issues with verified PR"))),
              el("tbody", {}, ...rows.map((r) => el("tr", {},
                el("td", { class: "mono" }, firstVal(r)),
                el("td", { class: "num mono" }, String(r.runs)),
                el("td", { class: "num mono" }, String(r.issues)),
                el("td", { class: "num mono" }, String(r.verified_prs)),
                el("td", {}, rateCell(r))))))));
      };
      for (const win of ["24h", "7d"]) {
        const w = prKpi[win] || {};
        breakdown.appendChild(el("div", {},
          el("h3", {}, `Verified PRs per issue — ${win} (hub records only)`),
          el("p", { class: "meta-text" }, `${w.totals?.verified_prs ?? 0} verified PRs / ${w.totals?.issues ?? 0} distinct issues · ${w.totals?.runs ?? 0} eligible runs · ${w.churn_count ?? 0} restart abandonments excluded as self-inflicted churn${(w.churn_issues || []).length ? " (held: " + w.churn_issues.slice(0, 10).join(", ") + (w.churn_issues.length > 10 ? " +" + (w.churn_issues.length - 10) + " more" : "") + ")" : ""}${w.truncated ? ` · undercount: ${(w.truncated_hubs || []).map((h) => h.name).join(", ")} returned the 500-run maximum, so runs before ${String((w.truncated_hubs || [])[0]?.coverage_from || "").slice(0, 10)} are missing` : ""}`)));
        const mt = kpiTable(`By model (${win})`, w.models || [], "Pinned model (requested)", (r) => String(r.model || "").replace(/^9router\//, ""));
        if (mt) breakdown.appendChild(mt);
        const ht = kpiTable(`By hub (${win})`, w.hubs || [], "Hive", (r) => (r.name || r.host) + (r.truncated ? " (undercount: 500-run cap)" : ""));
        if (ht) breakdown.appendChild(ht);
      }
    }
    const mf2 = snap.model_floor || null;
    if (mf2 && (mf2.hubs || []).length) {
      const byModel = {};
      mf2.hubs.forEach((r) => {
        const e = byModel[r.model] || (byModel[r.model] = { model: r.model, ranked: 0, insufficient: 0, absent: 0, unavailable: 0, blocked: 0, accepted: "" });
        e[r.status] = (e[r.status] || 0) + 1;
        if (r.eligible === false) e.blocked += 1;
        if (!e.accepted && (r.accepted_top || []).length) e.accepted = r.accepted_top.join(", ");
      });
      const mfRows = Object.values(byModel).map((e) => el("tr", {},
        el("td", { class: "mono" }, e.model),
        el("td", { class: "num mono" }, String(e.ranked)),
        el("td", { class: "num mono" }, String(e.insufficient)),
        el("td", { class: "num mono" }, String(e.absent)),
        el("td", { class: "num mono" }, String(e.unavailable || 0)),
        el("td", { class: "num mono" }, e.blocked ? String(e.blocked) : "—"),
        el("td", {}, e.accepted || "—")));
      const mfHeads = ["Declared model", "Ranked hubs", "Insufficient", "Absent", "Unavailable", "Strict-blocked hubs", "Accepted examples"];
      breakdown.appendChild(el("div", {},
        el("h3", {}, "Model floor watch — declared model vs hub ranked list (hubs " + mf2.hubs_ok + "/" + mf2.hubs_total + ")"),
        el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": "Model floor watch" },
          el("table", { class: "data-table" },
            el("thead", {}, el("tr", {}, ...mfHeads.map((h4, idx) => el("th", { scope: "col", class: idx === 0 ? "" : "num" }, h4)))),
            el("tbody", {}, ...mfRows)))));
      const apiVersions = [...new Set(mf2.hubs.map((r) => r.api_version).filter(Boolean))];
      const servedShas = [...new Set(mf2.hubs.map((r) => r.served_sha).filter(Boolean))];
      breakdown.appendChild(el("p", { class: "meta-text" }, "Hub API versions seen: " + (apiVersions.length ? apiVersions.join(", ") : "unknown") + " (served SHAs: " + (servedShas.length ? servedShas.slice(0, 6).join(", ") + (servedShas.length > 6 ? " +" + (servedShas.length - 6) + " more" : "") : "unknown") + "). Hubs without effective-models (older versions) show unavailable and are excluded from the floor-risk count; resolved_model/model_source fields are additive — older hubs ignore them."));
      const pinsByHub = {};
      mf2.hubs.forEach((r) => {
        const e = pinsByHub[r.host] || (pinsByHub[r.host] = { host: r.host, excludedReason: r.hub_excluded_reason || null, name: r.name || r.host, accepted: r.accepted_top || [], allowModels: r.allow_models || [], policyStrict: !!r.policy_strict, policyAvailable: !!r.policy_available, rejectUnknown: !!r.reject_unknown_models, minEffort: r.min_reasoning_effort || null, pins: [] });
        e.pins.push(r);
      });
      const pinChip = (r) => {
        const short = String(r.model || "").replace(/^9router\//, "");
        const blocked = r.eligible === false;
        const cls = blocked ? "pill pill-red" : r.status === "ranked" ? "pill pill-green" : r.status === "insufficient" ? "pill pill-amber" : r.status === "absent" ? "pill pill-red" : "pill pill-muted";
        const sym = r.status === "ranked" ? "✓ ranked" : r.status === "insufficient" ? "insufficient" : r.status === "absent" ? "absent" : "unavailable";
        const elig = blocked ? " · blocked here" : r.eligible === true && r.policy_strict ? " · allowed here" : "";
        const off = r.pin_state === "disabled";
        const relays = r.pin_pinned ? (off ? ` · 0/${r.pin_pinned} relays` : ` · ${(r.pin_active || []).length}/${r.pin_pinned} relays, ${r.pin_connected || 0} connected`) : "";
        const relayTitle = (r.pin_active || []).length ? "; active: " + r.pin_active.join(", ") : "";
        const offTitle = (r.pin_disabled || []).length ? "; disabled: " + r.pin_disabled.join(", ") : "";
        return el("span", { class: off ? "pill pill-muted" : cls, style: off ? "text-decoration:line-through;opacity:.75" : "", title: r.model + " — " + (off ? "DISABLED on this hub (" + (r.pin_reason || "no relay pinned to it subscribes here") + ")" : "active on this hub") + "; rank: " + r.status + (blocked ? "; hub allowlist rejects this model when strict (relay must not connect here)" : "") + relayTitle + offTitle }, short + " " + sym + elig + relays);
      };
      const pinGroups = (pins) => {
        const on = pins.filter((r) => r.pin_state !== "disabled");
        const off = pins.filter((r) => r.pin_state === "disabled");
        return [
          el("div", {}, el("strong", { class: "meta-text" }, `Active (${on.length}): `), ...(on.length ? on.map(pinChip) : [el("span", { class: "meta-text" }, "none")])),
          el("div", { style: "margin-top:4px" }, el("strong", { class: "meta-text" }, `Disabled (${off.length}): `), ...(off.length ? off.map(pinChip) : [el("span", { class: "meta-text" }, "none")])),
        ];
      };
      const policyCell = (h2) => {
        if (!h2.policyAvailable) return el("span", { class: "pill pill-muted", title: "This hub does not publish its admission policy (older version) — eligibility unknown, never assumed blocked" }, "policy unknown");
        if (h2.policyStrict) return el("span", { class: "mono", style: "font-size:12px" },
          el("span", { class: "pill pill-red" }, "strict allowlist"),
          " " + (h2.allowModels || []).join(", ") + (h2.minEffort ? " · min effort: " + h2.minEffort : ""));
        if ((h2.allowModels || []).length) return el("span", { class: "mono", style: "font-size:12px" },
          el("span", { class: "pill pill-amber", title: "Allowlist set but hub does not reject unknown models — non-matching models still connect" }, "allowlist (non-rejecting)"),
          " " + h2.allowModels.join(", "));
        return el("span", { class: "pill pill-green", title: "No model restriction configured on this hub" }, "any model");
      };
      const pinsRows = Object.values(pinsByHub).sort((a, b) => String(a.name).localeCompare(String(b.name))).map((h2) => el("tr", {},
        el("td", {}, h2.name),
        el("td", {}, h2.excludedReason ? el("div", {}, el("span", { class: "pill pill-red", title: "On the exclusion list, but some relays still connect: the sync roll has not reached them yet (relays holding a task are skipped until idle)" }, "excluded — roll pending"), el("div", { class: "meta-text", style: "font-size:11px" }, h2.excludedReason + "; " + h2.pins.reduce((n, p) => n + (p.pin_active || []).length, 0) + " relay(s) still connected")) : null, policyCell(h2), (h2.accepted || []).length ? el("div", { class: "meta-text", style: "font-size:11px" }, "ranked here: " + h2.accepted.join(", ")) : null),
        el("td", {}, ...pinGroups(h2.pins))));
      for (const xh of (mf2.excluded_hubs || [])) {
        const chips = (xh.pins || []).map((p) => el("span", { class: "pill pill-muted", style: "text-decoration:line-through;opacity:.75", title: p.model + " — DISABLED on this hub (" + xh.reason + ")" }, String(p.model || "").replace(/^9router\//, "") + ` · 0/${p.pinned} relays`));
        pinsRows.push(el("tr", {},
          el("td", {}, xh.name || xh.host),
          el("td", {}, el("span", { class: "pill pill-red" }, "not connected"), el("div", { class: "meta-text", style: "font-size:11px" }, xh.reason)),
          el("td", {},
            el("div", {}, el("strong", { class: "meta-text" }, "Active (0): "), el("span", { class: "meta-text" }, "none")),
            el("div", { style: "margin-top:4px" }, el("strong", { class: "meta-text" }, `Disabled (${chips.length}): `), ...chips))));
      }
      breakdown.appendChild(el("div", {},
        el("h3", {}, "Our pinned models vs what each connected hive ranks/accepts"),
        el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": "Pinned models versus hub accepted models" },
          el("table", { class: "data-table" },
            el("thead", {}, el("tr", {},
              el("th", { scope: "col" }, "Hive"),
              el("th", { scope: "col" }, "Hub model policy (settings)"),
              el("th", { scope: "col" }, "Our pins on this hub"))),
            el("tbody", {}, ...pinsRows)))));
      const omittedHubs = ((snap.hub_auth || {}).omitted) || [];
      if (omittedHubs.length && !(mf2.excluded_hubs || []).length) breakdown.appendChild(el("p", { class: "meta-text" }, "Every pin disabled (hub dropped from all relays by the sync script): " + omittedHubs.map((h) => h.name || h.host).join(", ") + "."));
      breakdown.appendChild(el("p", { class: "meta-text" }, "Active = at least one relay pinned to the model subscribes to this hub (counts: active/pinned relays, connected now); Disabled = no relay pinned to it subscribes here (the sync script dropped the hub for that model, or readiness is disabled). Hub policy comes from each hive’s settings (GET /api/contribute/fleet policy: allow_models + reject_unknown_models). Strict = the hub rejects non-matching declared models at connect, so relays pinned to a blocked model must not connect there (sync script disables those hubs per relay). Ranked/insufficient/absent is the separate effectiveness ranking. Hubs without a published policy show “policy unknown” and are never treated as blocked."));
    }
    const covStart = q.coverage_start ? fmtBucket(q.coverage_start, true) : "—";
    noteEl.textContent = "Deterministic measures only — hub terminal records, GitHub artifacts, and gateway logs; no AI evaluates agent output. Concluded = hub verdict/headless completion OR a verified GitHub artifact (matched PR, pr_opened event, or comment event). Inconclusive = hub idle exit (chrome_idle, exited without a conclusion) with no verified artifact. Relay-reported successes without a verified artifact are not counted as concluded. Fast-exit = under 120s. Comment verification uses the recent GitHub events feed (partial coverage: " + q.comment_events + " events). † window reaches before retained history (starts " + covStart + "). Coverage: " + q.hubs_ok + "/" + q.hubs_total + " hubs (" + q.hub_runs + " hub runs), " + q.local_runs + " local runs.";
  }

  function renderCurrentWorking(snap) {
    const box = $("current-working-list");
    box.replaceChildren();
    const working = (snap.relays || []).filter((r) => r.state === "working" && r.task);
    working.sort((a, b) => {
      const ta = Date.parse(a.task.started_at || "") || Number.MAX_SAFE_INTEGER;
      const tb = Date.parse(b.task.started_at || "") || Number.MAX_SAFE_INTEGER;
      return ta - tb || a.name.localeCompare(b.name);
    });
    $("current-count-badge").textContent = String(working.length);
    if (!working.length) {
      box.appendChild(el("p", { class: "empty-cell" }, "No relays are working right now — all are waiting or idle."));
      return;
    }
    for (const r of working) {
      const t = r.task;
      const refText = `${t.repo || "task"}${t.issue ? `#${t.issue}` : ""}`;
      const refNode = t.url
        ? el("a", { href: t.url, "data-fkey": `current-task:${t.url}`, target: "_blank", rel: "noopener noreferrer", class: "mono", style: "font-size:12px" }, refText, el("span", { class: "visually-hidden" }, "(opens in new tab)"))
        : el("span", { class: "mono", style: "font-size:12px" }, refText);
      const elapsed = t.started_at && !Number.isNaN(Date.parse(t.started_at))
        ? el("span", { class: "meta-text" }, "for ", el("time", { datetime: t.started_at, title: t.started_at }, formatDuration(Math.max(0, Math.floor((Date.now() - Date.parse(t.started_at)) / 1000)))))
        : null;
      box.appendChild(el("div", { class: "simple-item" },
        el("span", { class: "pill pill-green" }, "working"),
        refNode,
        t.hub ? el("span", { class: "pill pill-sky", title: "Hive hub" }, t.hub) : null,
        t.primary_model ? formatModelBadge(t.primary_model, t.models, t.model_attribution, t.model_scope) : null,
        el("button", { type: "button", class: "relay-name-btn mono", "data-fkey": `current-relay:${r.name}`, "aria-label": `Relay details for ${r.name}`, onclick: (e) => { e.stopPropagation(); openRelayDialog(r, `current-relay:${r.name}`, Object.fromEntries((snap.hives || []).map((h) => [h.host, h.name]))); } }, r.name),
        el("span", { class: "meta-text mono", title: "Hives connected" }, `${r.hives_ready}/${r.hives_total} hives`),
        subagentPill(t.subagents || r.subagents, r.subagents),
        elapsed));
    }
  }

  function renderActivity(snap) {
    const box = $("activity-list");
    box.replaceChildren();
    const events = [];
    for (const r of snap.relays || []) {
      if (r.state === "working" && r.task && r.task.started_at) {
        const ts = Date.parse(r.task.started_at);
        if (!Number.isNaN(ts)) {
          events.push({ ts, icon: "▷", verb: "grabbed", ref: `${r.task.repo || "task"}${r.task.issue ? `#${r.task.issue}` : ""}`, url: r.task.url, relay: r.name, primary: r.task.primary_model, models: r.task.models, attribution: r.task.model_attribution, scope: r.task.model_scope, hub: r.task.hub || null });
        }
      }
    }
    for (const t of ((snap.tasks || {}).all || [])) {
      if (!inSelectedWindow(t.ended_at)) continue;
      const end = Date.parse(t.ended_at);
      if (Number.isNaN(end)) continue;
      const durMs = (t.duration_sec || 0) * 1000;
      if (durMs > 0) {
        events.push({ ts: end - durMs, icon: "▷", verb: "grabbed", ref: t.ref, url: t.url, relay: t.relay, primary: t.primary_model, models: null, attribution: t.model_attribution, scope: t.model_scope, hub: t.hub || null });
      }
      const isComment = t.kind === "comment";
      const icon = isComment ? "✎" : t.outcome === "success" && t.kind !== "fix-pr" ? "✓" : t.outcome === "cancelled" ? "○" : "⚡";
      const verb = isComment ? "commented on" : t.outcome === "cancelled" ? "cancelled" : t.kind === "fix-pr" ? "finished fix attempt" : t.outcome === "success" ? "completed" : "failed";
        events.push({ ts: end, icon, verb, ref: t.ref, url: t.url, relay: t.relay, primary: t.primary_model, models: t.models, attribution: t.model_attribution, scope: t.model_scope, hub: t.hub || null, subagents: t.subagents });
    }
    events.sort((a, b) => b.ts - a.ts);
    $("activity-count-badge").textContent = String(events.length);
    if (!events.length) {
      box.appendChild(el("p", { class: "empty-cell" }, "No activity in selected window."));
      return;
    }
    for (const ev of events.slice(0, 20)) {
      const refNode = ev.url
        ? el("a", { href: ev.url, "data-fkey": `activity:${ev.url}`, target: "_blank", rel: "noopener noreferrer", class: "mono", style: "font-size:12px" }, ev.ref || "—", el("span", { class: "visually-hidden" }, "(opens in new tab)"))
        : el("span", { class: "mono", style: "font-size:12px" }, ev.ref || "—");
      box.appendChild(el("div", { class: "simple-item" },
        el("span", { class: "activity-icon", "aria-hidden": "true" }, ev.icon),
        el("span", {}, `${ev.relay || ""} ${ev.verb}`),
        refNode,
        ev.hub ? el("span", { class: "pill pill-sky", title: "Hive hub" }, ev.hub) : null,
        ev.primary ? formatModelBadge(ev.primary, ev.models?.length ? ev.models : [{ id: ev.primary, calls: 0 }], ev.attribution, ev.scope) : null,
        ev.subagents ? subagentPill(ev.subagents) : null,
        el("span", { class: "meta-text" }, formatAgo(new Date(ev.ts).toISOString()))));
    }
  }

  function renderConcurrency(snap) {
    const chart = $("concurrency-chart");
    const metricsBox = $("concurrency-metrics");
    const badge = $("concurrency-badge");
    const summaryEl = $("concurrency-summary");
    const noteEl = $("concurrency-note");
    if (!chart || !metricsBox) return;
    chart.replaceChildren();
    metricsBox.replaceChildren();
    const conc = snap.concurrency || null;
    const win = conc && conc.windows ? (conc.windows[state.window] || conc.windows.all) : null;
    const cur = (conc && conc.current) || {};
    const relaysTotal = Number(cur.relays_total || (snap.summary || {}).relays_total || 0);
    const winLabel = state.window === "all" ? "all retained history" : state.window === "today" ? "today" : state.window;
    if (!conc || !win) {
      badge.textContent = "—";
      summaryEl.textContent = "";
      noteEl.textContent = "Waiting for collector concurrency data…";
      chart.appendChild(el("p", { class: "empty-cell" }, "No concurrency data in this snapshot (collector not updated yet)."));
      return;
    }
    const tile = (label, value, sub) => el("div", { class: "conc-tile" },
      el("span", { class: "conc-tile-label" }, label),
      el("span", { class: "conc-tile-value" }, value),
      sub ? el("span", { class: "conc-tile-sub" }, sub) : null);
    metricsBox.appendChild(tile("Peak concurrent", String(win.peak), win.peak_at ? "at " + fmtBucket(win.peak_at, true) : null));
    metricsBox.appendChild(tile("p95 concurrent", String(win.p95), "exceeded 5% of the time"));
    metricsBox.appendChild(tile("Average", Number(win.mean || 0).toFixed(1), win.busy_pct != null ? win.busy_pct + "% of time busy" : null));
    metricsBox.appendChild(tile("Hives worked at once", String(win.peak_hives || 0), "avg " + Number(win.mean_hives || 0).toFixed(1)));
    metricsBox.appendChild(tile("Spare at peak", String(win.spare_at_peak), "of " + relaysTotal + " relays"));
    metricsBox.appendChild(tile("Fleet to cover peak", String(win.peak), "now " + relaysTotal + " · spare " + cur.open + " open"));
    const as = snap.autoscale || null;
    if (as && as.decision) {
      const d = as.decision;
      const pct = as.live ? Math.round((as.working || 0) * 100 / as.live) : 0;
      metricsBox.appendChild(tile("Autoscaler", `${as.live ?? "?"} live · cap ${as.cap ?? "?"}`,
        `${as.working ?? 0} working (${pct}%) · ${(as.parked || []).length} parked · next: ${d.action}${d.count ? " " + d.count : ""}${as.config && as.config.apply === false ? " (report only)" : ""}`));
    }
    badge.textContent = win.peak + " peak";
    const covStart = conc.coverage_start ? fmtBucket(conc.coverage_start, true) : null;
    summaryEl.textContent = win.tasks ? (winLabel + " · " + win.tasks + " tasks" + (win.truncated && covStart ? " · history starts " + covStart : "")) : winLabel;
    noteEl.textContent = "Fleet sizing: keep at least " + win.peak + " relays available to cover every moment in this window (" + win.p95 + " covered 95% of the time). " + (win.saturated_pct > 0 ? "The fleet was fully busy " + win.saturated_pct + "% of this window, so true demand may exceed the observed peak. " : "") + "Bars = peak concurrent in bucket, line = average, dashed red = current fleet (" + relaysTotal + "). Derived from task start/end times; older windows are limited to retained relay activity." + (as && as.decision ? " Autoscaler (production relays, testbed excluded): adds relays when 90%+ are working on 2 consecutive 5-min samples (max 50 containers in total), parks idle relays when the 2-hour peak is at most half of live (floor " + ((as.config || {}).min_live ?? "?") + "). Last decision: " + as.decision.reason + (as.updated_at ? " (" + fmtBucket(as.updated_at, true) + ")" : "") + "." + ((as.actions || []).length ? " Last action: " + as.actions[as.actions.length - 1].done.join(", ") + "." : "") : "");
    const genMs = Date.parse(snap.generated_at) || Date.now();
    let wstart = null;
    if (state.window === "today") {
      const d = new Date(genMs);
      wstart = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
    } else if (WINDOW_MS[state.window]) {
      wstart = genMs - WINDOW_MS[state.window];
    }
    const bucketMs = (Number(conc.bucket_seconds) || 900) * 1000;
    const buckets = (conc.series || []).filter((b) => {
      const bt = Date.parse(b.t);
      if (Number.isNaN(bt)) return false;
      return !wstart || bt + bucketMs > wstart;
    });
    if (!buckets.length) {
      chart.appendChild(el("p", { class: "empty-cell" }, "No concurrency history in this window yet."));
      return;
    }
    const hourlyFmt = bucketMs < 86400e3;
    const W = 640;
    const H = 140;
    const base = 112;
    const plotH = 92;
    const maxV = Math.max(1, relaysTotal, ...buckets.map((b) => Number(b.peak) || 0));
    const y = (v) => base - (v / maxV) * plotH;
    const barW = W / buckets.length;
    const svg = svgEl("svg", { viewBox: "0 0 " + W + " " + H, preserveAspectRatio: "none" });
    svg.appendChild(svgEl("line", { x1: 0, y1: base, x2: W, y2: base, style: "stroke:var(--border-strong)", "stroke-width": 1 }));
    if (relaysTotal > 0) {
      const fy = y(relaysTotal).toFixed(1);
      svg.appendChild(svgEl("line", { x1: 0, y1: fy, x2: W, y2: fy, style: "stroke:var(--red)", "stroke-width": 1.5, "stroke-dasharray": "5 4" }));
      svg.appendChild(svgEl("text", { x: W - 4, y: Math.max(10, y(relaysTotal) - 4).toFixed(1), "text-anchor": "end", style: "fill:var(--red);font-size:11px" }, "fleet " + relaysTotal));
    }
    buckets.forEach((b, i) => {
      const peak = Number(b.peak) || 0;
      if (!peak) return;
      const r = svgEl("rect", { x: (i * barW + 1).toFixed(1), y: y(peak).toFixed(1), width: Math.max(1, barW - 2).toFixed(1), height: (base - y(peak)).toFixed(1), style: "fill:var(--sky)", "fill-opacity": "0.55" });
      r.appendChild(svgEl("title", {}, fmtBucket(b.t, hourlyFmt) + ": peak " + peak + ", avg " + (b.avg != null ? b.avg : "—")));
      svg.appendChild(r);
    });
    const points = buckets.map((b, i) => ((i + 0.5) * barW).toFixed(1) + "," + y(Number(b.avg) || 0).toFixed(1)).join(" ");
    svg.appendChild(svgEl("polyline", { points: points, fill: "none", style: "stroke:var(--amber)", "stroke-width": 2 }));
    buckets.forEach((b, i) => {
      const c = svgEl("circle", { cx: ((i + 0.5) * barW).toFixed(1), cy: y(Number(b.avg) || 0).toFixed(1), r: 2.5, style: "fill:var(--amber)" });
      c.appendChild(svgEl("title", {}, fmtBucket(b.t, hourlyFmt) + ": avg " + (b.avg != null ? b.avg : "—")));
      svg.appendChild(c);
    });
    const first = fmtBucket(buckets[0].t, hourlyFmt);
    const last = fmtBucket(buckets[buckets.length - 1].t, hourlyFmt);
    const chartPeak = Math.max(...buckets.map((b) => Number(b.peak) || 0));
    const summary = "Concurrent working relays (" + winLabel + ", " + first + " to " + last + " local): peak " + win.peak + " (p95 " + win.p95 + ", average " + Number(win.mean || 0).toFixed(1) + ") against a fleet of " + relaysTotal + ". " + (win.peak_hives || 0) + " distinct hives were worked at the same moment at peak.";
    const svgWrap = el("div", { role: "img", "aria-label": summary, "aria-describedby": "concurrency-data concurrency-legend" });
    svgWrap.appendChild(svg);
    chart.appendChild(svgWrap);
    chart.appendChild(el("div", { class: "chart-axis", "aria-hidden": "true" },
      el("span", {}, first),
      el("span", {}, "peak " + chartPeak + " · fleet " + relaysTotal),
      el("span", {}, last)));
    chart.appendChild(el("details", { class: "chart-data", id: "concurrency-data" },
      el("summary", {}, "Data table (exact bucket values)"),
      el("table", {},
        el("thead", {}, el("tr", {}, el("th", { scope: "col" }, "Bucket"), el("th", { scope: "col" }, "Peak concurrent"), el("th", { scope: "col" }, "Avg concurrent"))),
        el("tbody", {}, ...buckets.map((b) => el("tr", {},
          el("td", {}, fmtBucket(b.t, hourlyFmt)),
          el("td", {}, String(b.peak != null ? b.peak : "—")),
          el("td", {}, String(b.avg != null ? b.avg : "—"))))))));
    chart.appendChild(el("div", { class: "meta-text", id: "concurrency-legend" },
      el("span", { style: "color:var(--sky)" }, "■ peak in bucket"),
      " · ",
      el("span", { style: "color:var(--amber)" }, "— average"),
      " · ",
      el("span", { style: "color:var(--red)" }, "- - current fleet")));
  }

  function renderSpark(snap) {
    const wrap = $("spark-wrap");
    wrap.replaceChildren();
    const all = ((snap.tasks || {}).all || []).filter((t) => t.ended_at && inSelectedWindow(t.ended_at));
    const hourly = state.window === "24h" || state.window === "today";
    const bucketMs = hourly ? 3600e3 : 86400e3;
    const nBuckets = hourly ? 24 : state.window === "7d" ? 7 : state.window === "60d" ? 60 : 30;
    const now = Date.now();
    const start = state.window === "today"
      ? Date.UTC(new Date(now).getUTCFullYear(), new Date(now).getUTCMonth(), new Date(now).getUTCDate())
      : now - nBuckets * bucketMs;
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
    wrap.removeAttribute("aria-label");
    if (!all.length || totOk + totFail === 0) {
      wrap.appendChild(el("p", { class: "empty-cell" }, all.length ? "No tasks in the retained buckets for this window." : "No tasks in selected window."));
      return;
    }
    const W = 640;
    const H = 110;
    const base = 96;
    const maxV = Math.max(1, ...ok.map((v, i) => v + fail[i]));
    const peakIdx = ok.reduce((bi, _v, i) => (ok[i] + fail[i] > ok[bi] + fail[bi] ? i : bi), 0);
    const barW = W / nBuckets;
    const bucketLabel = (i) => fmtBucket(new Date(start + i * bucketMs).toISOString(), hourly);
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none" });
    const defs = svgEl("defs");
    const pat = svgEl("pattern", { id: "hatchFail", width: 6, height: 6, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" });
    pat.appendChild(svgEl("rect", { width: 6, height: 6, style: "fill:var(--red)" }));
    pat.appendChild(svgEl("line", { x1: 0, y1: 0, x2: 0, y2: 6, style: "stroke:var(--bg-canvas)", "stroke-width": 2 }));
    defs.appendChild(pat);
    svg.appendChild(defs);
    svg.appendChild(svgEl("line", { x1: 0, y1: base, x2: W, y2: base, style: "stroke:var(--border-strong)", "stroke-width": 1 }));
    for (let i = 0; i < nBuckets; i++) {
      const okH = (ok[i] / maxV) * 84;
      const failH = (fail[i] / maxV) * 84;
      const x = (i * barW + 1).toFixed(1);
      const w = Math.max(1, barW - 2).toFixed(1);
      if (ok[i]) {
        const r = svgEl("rect", { x, y: (base - okH).toFixed(1), width: w, height: okH.toFixed(1), style: "fill:var(--green)" });
        r.appendChild(svgEl("title", {}, `${bucketLabel(i)}: ${ok[i]} ok`));
        svg.appendChild(r);
      }
      if (fail[i]) {
        const r = svgEl("rect", { x, y: (base - okH - failH).toFixed(1), width: w, height: failH.toFixed(1), fill: "url(#hatchFail)" });
        r.appendChild(svgEl("title", {}, `${bucketLabel(i)}: ${fail[i]} fail (hatched)`));
        svg.appendChild(r);
      }
    }
    const rate = totOk + totFail > 0 ? Math.round((totOk / (totOk + totFail)) * 100) : null;
    const halfN = Math.floor(nBuckets / 2);
    const firstHalf = ok.slice(0, halfN).reduce((a, v, i) => a + v + fail[i], 0);
    const secondHalf = ok.slice(halfN).reduce((a, v, i) => a + v + fail[halfN + i], 0);
    const trend = firstHalf === 0 ? "steady" : secondHalf > firstHalf * 1.1 ? "rising" : secondHalf < firstHalf * 0.9 ? "falling" : "steady";
    const summary = `Task throughput (${winLabel}, ${bucketLabel(0)} to ${bucketLabel(nBuckets - 1)} local): ${totOk} ok, ${totFail} fail${rate !== null ? ` (${rate}% success)` : ""}. Peak ${ok[peakIdx] + fail[peakIdx]} at ${bucketLabel(peakIdx)}. Trend ${trend} vs first half.`;
    const svgWrap = el("div", { role: "img", "aria-label": summary, "aria-describedby": "spark-data spark-legend" });
    svgWrap.appendChild(svg);
    wrap.appendChild(svgWrap);
    wrap.appendChild(el("div", { class: "chart-axis", "aria-hidden": "true" },
      el("span", {}, bucketLabel(0)),
      el("span", {}, `peak ${ok[peakIdx] + fail[peakIdx]} per ${hourly ? "hour" : "day"}`),
      el("span", {}, bucketLabel(nBuckets - 1))));
    wrap.appendChild(el("details", { class: "chart-data", id: "spark-data" },
      el("summary", {}, "Data table (exact counts)"),
      el("table", {},
        el("thead", {}, el("tr", {}, el("th", { scope: "col" }, "Bucket"), el("th", { scope: "col" }, "OK"), el("th", { scope: "col" }, "Fail"))),
        el("tbody", {}, ...Array.from({ length: nBuckets }, (_, i) =>
          el("tr", {},
            el("td", {}, bucketLabel(i)),
            el("td", {}, String(ok[i])),
            el("td", {}, String(fail[i]))))))));
    wrap.appendChild(el("div", { class: "meta-text", id: "spark-legend" },
      el("span", { style: "color:var(--green)" }, "■ successes (bottom)"),
      " · ",
      el("span", { style: "color:var(--red)" }, "▨ failures, hatched (top)"),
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
        ? el("a", { href: t.url, "data-fkey": `recent-task:${t.url}`, target: "_blank", rel: "noopener noreferrer", class: "mono", style: "font-size:12px" }, t.ref, el("span", { class: "visually-hidden" }, "(opens in new tab)"))
        : el("span", { class: "mono", style: "font-size:12px" }, t.ref || "—");
      box.appendChild(el("div", { class: "simple-item" },
        el("span", { class: isFail ? "pill pill-red" : "pill pill-green" }, outcome),
        refNode,
        formatModelBadge(t.primary_model, t.models, t.model_attribution, t.model_scope),
        t.subagents ? subagentPill(t.subagents) : null,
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
    if (!["overview", "fleet", "work", "effectiveness", "ranking", "prs", "models"].includes(tab)) tab = "overview";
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
      case "pr_draft": return "sky";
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
            el("a", { href: pr.url, "data-fkey": `byrepo-pr:${pr.url}`, target: "_blank", rel: "noopener noreferrer", class: `pill pill-${tone} mono`, style: "font-size:11px" },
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
            el("a", { href: u.url, "data-fkey": `byrepo-task:${u.url}`, target: "_blank", rel: "noopener noreferrer", class: "mono" }, `#${u.number}`)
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
            el("a", { href: c.url, "data-fkey": `byrepo-task:${c.url}`, target: "_blank", rel: "noopener noreferrer", class: "mono" }, `#${c.number}`)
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
            el("a", { href: c.url, "data-fkey": `byrepo-task:${c.url}`, target: "_blank", rel: "noopener noreferrer", class: "mono" }, `#${c.number}`)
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

    $("detailed-tasks-badge").textContent = `${list.length} of ${raw.length}`;
    if (!list.length) {
      tbody.appendChild(el("tr", {}, el("td", { colspan: 9, class: "empty-cell" }, raw.length ? ((q || state.taskFilter !== "all") ? "No tasks match search/filters in this window." : "No tasks in this window.") : "No completed tasks recorded yet.")));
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
      const provTone = "muted";
      const links = el("div", { style: "display:flex;align-items:center;gap:6px;flex-wrap:wrap" });
      if (t.url) {
        links.appendChild(el("a", { href: t.url, "data-fkey": `detailed-task:${t.url}`, target: "_blank", rel: "noopener noreferrer", class: "mono", style: "font-size:12px" }, t.ref, el("span", { class: "visually-hidden" }, "(opens in new tab)")));
      } else {
        links.appendChild(el("span", { class: "mono", style: "font-size:12px" }, t.ref || "—"));
      }
      if (t.pr_url && t.pr_ref) {
        links.appendChild(
          el("a", {
            href: t.pr_url,
            "data-fkey": `detailed-pr:${t.pr_url}`,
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
          el("td", { class: "meta-text mono", style: "white-space:nowrap" }, el("time", { datetime: t.ended_at || "", title: t.ended_at || "" }, formatAgo(t.ended_at))),
          el("td", { class: "mono col-optional", style: "white-space:nowrap;font-size:12px;color:var(--text-secondary)" }, formatDuration(t.duration_sec)),
          el("td", {}, el("span", { class: `pill pill-${ghTone}` }, ghLabel)),
          el("td", { class: "col-optional" }, el("span", { class: `pill pill-${kindTone} mono`, style: "font-size:11px" }, t.kind || "issue")),
          el("td", { class: "mono", style: "font-size:12px;color:var(--sky);white-space:nowrap" }, t.relay || "—"),
          el("td", { class: "col-optional" }, el("span", { class: `pill pill-${provTone} mono`, style: "font-size:11px" }, provider)),
          el("td", {}, formatModelBadge(t.primary_model, t.models, t.model_attribution, t.model_scope), t.subagents ? subagentPill(t.subagents) : null),
          el("td", { class: "num mono col-optional", style: "font-size:12px", title: (t.model_attribution === "window" || t.model_scope === "window") ? "Shared-pool calls during this task window (not relay-exclusive)" : "" }, t.llm_calls ? ((t.model_attribution === "window" || t.model_scope === "window") ? `~${formatCompact(t.llm_calls)}` : String(t.llm_calls)) : "—"),
          el("td", {}, links)
        )
      );
    }
  }

  function renderTestbed(snap) {
    const panel = document.querySelector('[data-panel="effectiveness"]');
    if (!panel) return;
    let card = document.getElementById("testbed-card");
    if (!card) {
      card = el("section", { class: "card", id: "testbed-card", "aria-labelledby": "h-testbed" },
        el("div", { class: "card-header" },
          el("div", { class: "card-title-group" },
            el("h2", { id: "h-testbed" }, "Testbed — models on a test copy of Hive"),
            el("span", { class: "meta-text" }, "verified PRs / issues attempted per model · 50+ runs · Wilson 95% interval"))),
        el("div", { id: "testbed-body" }));
      panel.appendChild(card);
    }
    const body = document.getElementById("testbed-body");
    body.replaceChildren();
    const tb = snap.testbed || null;
    if (!tb) { body.appendChild(el("p", { class: "meta-text" }, "No testbed data yet.")); return; }
    const ci = (c) => (c ? `${c[0]}–${c[1]}%` : "—");
    const rateCell = (rate, insufficient, n) => insufficient ? el("span", { class: "pill pill-muted mono" }, `insufficient data (${n} runs)`) : el("span", { class: `pill mono ${rate === 0 ? "pill-red" : "pill-green"}` }, `${rate}%`);
    const table = (label, heads, rows) => el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": label },
      el("table", { class: "data-table" },
        el("thead", {}, el("tr", {}, ...heads.map((h, i) => el("th", { scope: "col", class: i === 0 || i >= heads.length - 2 ? "" : "num" }, h)))),
        el("tbody", {}, ...rows)));
    const w = ((tb.kpi || {})["7d"]) || {};
    body.appendChild(el("h3", {}, `Instrument 1 — live test hive (hub + relay path, issues in ${(tb.repos || []).join(", ") || "—"}) — 7d`));
    const t = w.totals || {};
    body.appendChild(el("p", { class: "meta-text" }, `${t.verified_prs ?? 0} verified PRs / ${t.issues ?? 0} distinct issues · ${t.runs ?? 0} eligible runs · ${w.churn_count ?? 0} restart abandonments excluded`));
    if ((w.models || []).length) {
      const gateText = (g) => Object.entries(g || {}).map(([k, v]) => `${k}: ${v}`).join(", ") || "no verified PRs";
      body.appendChild(table("Testbed hive by model", ["Pinned model", "Eligible runs", "Distinct issues", "Verified PRs", "Passed quality gate", "Issues with verified PR", "Issues passing the gate", "95% interval (gate)"],
        w.models.map((r) => el("tr", {},
          el("td", { class: "mono" }, String(r.model || "").replace(/^9router\//, "")),
          el("td", { class: "num mono" }, String(r.runs)),
          el("td", { class: "num mono" }, String(r.issues)),
          el("td", { class: "num mono" }, String(r.verified_prs)),
          el("td", { class: "num mono", title: gateText(r.gate) }, r.ci_green_issues === undefined ? "—" : String(r.ci_green_issues)),
          el("td", {}, rateCell(r.rate, r.insufficient, r.runs)),
          el("td", {}, r.ci_green_issues === undefined ? el("span", { class: "meta-text" }, "—") : rateCell(r.ci_green_rate, r.insufficient, r.runs)),
          el("td", { class: "mono" }, ci(r.ci_green_ci95 || r.ci95))))));
      body.appendChild(el("p", { class: "meta-text" }, `A hub "verified" PR only proves the PR exists, is ours and targets the assigned repo. The ${tb.gate_context || "testbed/quality-gate"} workflow checks what the PR changed (syntax, gofmt, go build/vet/test of touched packages); "Issues passing the gate" is the quality-adjusted rate. Hover a gate count for success/failure/pending.`));
    } else {
      body.appendChild(el("p", { class: "meta-text" }, "No runs on the test hive yet."));
    }
    const off = tb.offline;
    body.appendChild(el("h3", {}, "Instrument 2 — offline benchmark (omp driven directly, no relay) — fail-to-pass on merged Hive v6 fixes"));
    if (off && (off.models || []).length) {
      body.appendChild(el("p", { class: "meta-text" }, `${off.suite || "suite"} · ${off.tasks ?? "?"} validated tasks · hidden tests from the merged PR decide · rate-limit and gateway errors are excluded, not scored · generated ${String(off.generated_at || "").replace("T", " ").slice(0, 16)}Z`));
      body.appendChild(table("Offline benchmark by model", ["Model", "Attempts", "Resolved", "Tasks", "Excluded (infra)", "Resolve rate", "95% interval"],
        off.models.map((r) => el("tr", {},
          el("td", { class: "mono" }, String(r.model || "").replace(/^9router\//, "")),
          el("td", { class: "num mono" }, String(r.attempts ?? 0)),
          el("td", { class: "num mono" }, String(r.resolved ?? 0)),
          el("td", { class: "num mono" }, String(r.tasks ?? 0)),
          el("td", { class: "num mono", title: Object.entries(r.excluded_infra || {}).map(([k, v]) => k + ": " + v).join(", ") || "none" }, String(Object.values(r.excluded_infra || {}).reduce((a, b) => a + b, 0))),
          el("td", {}, rateCell(r.rate, r.insufficient, r.attempts ?? 0)),
          el("td", { class: "mono" }, ci(r.ci95))))));
    } else {
      body.appendChild(el("p", { class: "meta-text" }, "No offline benchmark results yet."));
    }
    body.appendChild(el("p", { class: "meta-text" }, "The two instruments measure different things (live hub/relay path vs a bare agent on hidden tests); compare models within one instrument, never across. Rates exclude infrastructure failures, so a model that loses many runs to rate limits is measured on fewer attempts (see Excluded). Testbed runs are excluded from the production KPI. The test hive runs on a separate copy of the Hive code (not a hivecommons repo), so nothing here reaches the maintainers."));
  }


  function canonModel(name) {
    let x = String(name || "").trim().toLowerCase().replace(/:(free|batch|tee|beta|extended|nitro|floor|thinking)$/, "");
    x = x.split("/").pop().replace(/_/g, "-").replace(/-{2,}/g, "-");
    return x.replace(/^-+|-+$/g, "");
  }

  function ourModels(snap) {
    const mf = snap.model_floor || {};
    return new Set((mf.models || []).map(canonModel));
  }

  const rlabel = (m) => m.label || m.model;

  // ---- ranking filters (hive hub, repository) ----------------------------
  function wilsonCi(k, n) {
    if (!n) return null;
    const z = 1.96, p = k / n, d = 1 + (z * z) / n;
    const c = p + (z * z) / (2 * n), h = z * Math.sqrt((p * (1 - p) + (z * z) / (4 * n)) / n);
    return [Math.max(0, (c - h) / d), Math.min(1, (c + h) / d)];
  }
  const TIER_CUTS = [["A", 0.45], ["B", 0.30], ["C", 0.15]];
  // Rows for the current hub/repo filter. Without a filter: the collector's
  // ranking as-is. With one: runs and verified PRs come from the filtered
  // slice; the merge rate is the slice's own only for a hub that reports
  // closed PRs, otherwise the combination's; cost and Pareto are not
  // recomputed (cost needs the full sample).
  function rankingRows(snap) {
    const mr = snap.model_ranking || {};
    const all = mr.models || [];
    const hub = rankingView.hub || "", repo = rankingView.repo || "";
    if (!hub && !repo) return all;
    const hubs = ((mr.filters || {}).hubs || []).map((h) => h.host);
    const hubIx = hub ? hubs.indexOf(hub) : -1;
    const out = [];
    for (const m of all) {
      if (m.unattributed) continue;
      let runs = 0, ver = 0, merged = null, closed = null, ownMerge = false, hubsSeen = new Set();
      let tHours = 0, tVer = 0, tRuns = 0;
      for (const [r, hi, , , tn, hrs, vt] of m.repo_counts || []) {
        if ((repo && r !== repo) || (hub && hi !== hubIx)) continue;
        tRuns += tn || 0; tHours += hrs || 0; tVer += vt || 0;
      }
      if (repo) {
        for (const [r, hi, n, v] of m.repo_counts || []) {
          if (r !== repo || (hub && hi !== hubIx)) continue;
          runs += n; ver += v; hubsSeen.add(hi);
        }
      } else {
        const h = (m.hub_ranks || []).find((x) => x.host === hub);
        if (!h) continue;
        runs = h.runs || 0; ver = h.verified || 0;
        if (h.closed_reported && (h.merged_prs || 0) + (h.closed || 0) > 0) { merged = h.merged_prs; closed = h.closed; ownMerge = true; }
      }
      if (!runs) continue;
      const yCi = wilsonCi(ver, runs);
      let mrate, mCi;
      if (ownMerge) { mrate = merged / (merged + closed); mCi = wilsonCi(merged, merged + closed); }
      else { mrate = m.merge_rate != null ? m.merge_rate / 100 : null; mCi = m.merge_ci95 ? [m.merge_ci95[0] / 100, m.merge_ci95[1] / 100] : (mrate != null ? [mrate, mrate] : null); }
      const y = ver / runs;
      const succ = y === 0 ? 0 : mrate != null ? y * mrate : null;
      const ci = yCi && mCi ? [yCi[0] * mCi[0], yCi[1] * mCi[1]] : null;
      const decided = ownMerge ? merged + closed : (m.merged_prs || 0) + (m.closed_unmerged || 0);
      const high = runs >= 50 && succ != null && (decided >= 10 || (ci && ci[1] < 0.15));
      const tier = !high || succ == null ? null : (TIER_CUTS.find(([, c]) => succ >= c) || ["D"])[0];
      const pc = (v) => (v == null ? null : Math.round(v * 1000) / 10);
      out.push({ ...m, runs, verified_prs: ver, yield_rate: pc(y), yield_ci95: yCi ? yCi.map(pc) : null,
        merge_rate: pc(mrate), merge_ci95: mCi ? mCi.map(pc) : null, merge_rate_source: ownMerge ? "row" : (m.merge_rate_source === "model" ? "model" : "combination"),
        merged_prs: ownMerge ? merged : m.merged_prs, closed_unmerged: ownMerge ? closed : m.closed_unmerged,
        success_rate: pc(succ), ci95: ci ? ci.map(pc) : null, score: ci ? ci[0] : null, confidence: high ? "high" : "low", insufficient: !high, tier,
        pareto: false, merge_rank: null, filtered: true, hubs: hub ? 1 : hubsSeen.size,
        speed: m.speed ? { ...m.speed, timed_runs: tRuns, agent_hours: Math.round(tHours * 100) / 100, verified_prs_per_agent_hour: tHours > 0 ? Math.round((tVer / tHours) * 1000) / 1000 : null, minutes_per_verified_pr: tVer ? Math.round((60 * tHours / tVer) * 10) / 10 : null } : null,
        speed_pareto: false });
    }
    const ranked = out.filter((m) => m.score != null).sort((a, b) => b.score - a.score || (b.success_rate || 0) - (a.success_rate || 0) || b.runs - a.runs);
    let prev = null;
    ranked.forEach((m, i) => { m.rank = i + 1; m.tie_with_above = !!(prev && prev.ci95 && m.ci95 && m.ci95[1] >= prev.ci95[0]); prev = m; });
    const rest = out.filter((m) => m.score == null).map((m) => ({ ...m, rank: null }));
    return [...ranked, ...rest];
  }

  function renderRankingFilters(snap) {
    const box = document.getElementById("ranking-filters");
    if (!box) return;
    const f = (snap.model_ranking || {}).filters || {};
    const allHubs = f.hubs || [];
    // Offer only hubs with model runs (an empty hub slot would give an empty ranking), busiest first.
    const hubRuns = {};
    for (const m of (snap.model_ranking || {}).models || []) for (const h of m.hub_ranks || []) hubRuns[h.host] = (hubRuns[h.host] || 0) + (h.runs || 0);
    const hubs = allHubs.filter((h) => hubRuns[h.host] > 0).sort((a, b) => hubRuns[b.host] - hubRuns[a.host]);
    const hubIx = rankingView.hub ? allHubs.findIndex((h) => h.host === rankingView.hub) : -1;
    if (rankingView.hub && !hubRuns[rankingView.hub]) rankingView.hub = "";
    const repos = (f.repos || []).filter((r) => !rankingView.hub || (r.hubs || []).includes(hubIx));
    if (rankingView.repo && !repos.some((r) => r.repo === rankingView.repo)) rankingView.repo = "";
    const mk = (id, label, opts, val, onChange) => {
      const sel = el("select", { id, class: "search-input", style: "min-width:260px;max-width:100%" },
        ...opts.map(([v, t]) => { const o = el("option", { value: v }, t); if (v === val) o.selected = true; return o; }));
      sel.addEventListener("change", () => onChange(sel.value));
      return el("label", { for: id, class: "meta-text", style: "display:flex;flex-direction:column;gap:4px" }, label, sel);
    };
    const rerender = () => { renderModelRanking(state.snapshot); };
    box.replaceChildren(
      mk("rank-filter-hub", "Hive hub", [["", `All hubs with runs (${hubs.length} of ${allHubs.length})`], ...hubs.map((h) => [h.host, `${h.name && h.name !== h.host ? h.name : h.host} · ${hubRuns[h.host].toLocaleString()} runs`])], rankingView.hub || "", (v) => { rankingView.hub = v; rerender(); }),
      mk("rank-filter-repo", "Repository", [["", `All repositories (${repos.length})`], ...repos.map((r) => [r.repo, `${r.repo} · ${r.runs} runs`])], rankingView.repo || "", (v) => { rankingView.repo = v; rerender(); }),
      ...(rankingView.hub || rankingView.repo ? [(() => { const b = el("button", { type: "button", class: "pill pill-muted pill-btn" }, "Clear filters"); b.addEventListener("click", () => { rankingView.hub = ""; rankingView.repo = ""; rerender(); }); return b; })()] : []),
      el("p", { class: "meta-text", style: "flex-basis:100%;margin:0" },
        rankingView.repo
          ? `Repository view: runs and verified PRs per run from the hubs' run history (${(f.repo_runs || 0).toLocaleString()} runs since ${String(f.repo_since || "—").slice(0, 10)}, growing as the collector keeps every run it sees). The run feed has no merge outcome, so the merge rate is the combination's own across all repos; cost and the Pareto frontier are not recomputed.`
          : rankingView.hub
            ? "Hub view: runs, verified PRs and (where the hub counts closed PRs) the merge rate are that hub's full history; otherwise the merge rate is the combination's across hubs. Cost and the Pareto frontier are not recomputed."
            : ""));
  }
  // One tier colour scheme for the ranking table pills and the chart.
  const TIER_PILL = { A: "pill-green", B: "pill-sky", C: "pill-amber", D: "pill-red" };
  const TIER_VARS = { A: ["var(--green-bg)", "var(--green)"], B: ["var(--sky-bg)", "var(--sky)"], C: ["var(--amber-bg)", "var(--amber)"], D: ["var(--red-bg)", "var(--red-pill-text)"] };
  // Maintainer bar for a new model: 50 runs, ideally one contributor's, before calling it.
  const evalTitle = (m) => {
    const e = m.evaluation || {};
    const who = e.contributors != null ? `${e.contributors} contributor${e.contributors === 1 ? "" : "s"} across the ${e.history_runs} runs we hold run-level records for; most by one contributor: ${e.top_contributor_runs}${e.contributors_scope === "model" ? " (model over all efforts)" : ""}` : "contributors not known yet (no run-level records)";
    return `${m.runs || 0} of 50 runs needed before this combination counts as known · ${who}`;
  };
  const tierPillStyle = (m) => {
    if (m.unattributed) return { text: "unattributed", bg: "var(--bg-surface)", fg: "var(--text-secondary)" };
    if (m.confidence !== "high" || !TIER_VARS[m.tier]) return { text: "low data", bg: "var(--bg-surface)", fg: "var(--text-secondary)" };
    return { text: m.tier, bg: TIER_VARS[m.tier][0], fg: TIER_VARS[m.tier][1] };
  };

  function renderRankingExtras(snap) {
    const mr = snap.model_ranking || null;
    const tiles = document.getElementById("ranking-tiles");
    const chart = document.getElementById("ranking-chart");
    const hubsEl = document.getElementById("ranking-hubs");
    const methodEl = document.getElementById("ranking-method");
    if (!tiles) return;
    [tiles, chart, hubsEl, methodEl].forEach((n) => n.replaceChildren());
    if (!mr) {
      $("ranking-badge").textContent = "—";
      tiles.appendChild(el("p", { class: "meta-text" }, "Ranking not collected yet (first refresh runs in the background, every 15 min)."));
      return;
    }
    renderRankingFilters(snap);
    const models = rankingRows(snap);
    const ranked = models.filter((m) => m.rank);
    const ours = ourModels(snap);
    $("ranking-badge").textContent = `${ranked.length} ranked / ${models.length} model + effort combinations`;
    $("ranking-summary-meta").textContent = `${mr.hubs_ok}/${mr.hubs_total} hubs answered · refreshed ${String(mr.generated_at || "").replace("T", " ").slice(0, 16)}Z`;
    const usd = (v) => (v === null || v === undefined ? "—" : v >= 1 ? `$${v.toFixed(2)}` : `$${v.toFixed(3)}`);
    const tile = (label, value, sub) => el("div", { class: "conc-tile" },
      el("span", { class: "conc-tile-label" }, label),
      el("span", { class: "conc-tile-value", style: "font-size:1rem;word-break:break-word" }, value),
      sub ? el("span", { class: "conc-tile-sub" }, sub) : null);
    const leader = ranked.find((m) => m.confidence === "high");
    const cheapest = ranked.filter((m) => m.confidence === "high" && m.cost_sufficient && m.cost_per_merged_usd !== null && m.cost_per_merged_usd !== undefined).sort((a, b) => a.cost_per_merged_usd - b.cost_per_merged_usd)[0];
    const oursRanked = models.filter((m) => ours.has(m.model));
    const bestOurs = oursRanked.filter((m) => m.rank).sort((a, b) => a.rank - b.rank)[0];
    const runsTotal = models.reduce((a, m) => a + (m.runs || 0), 0);
    tiles.append(
      tile("Most effective", leader ? rlabel(leader) : "—", leader ? `${leader.success_rate}% merged PR / run · tier ${leader.tier} (high confidence)` : ""),
      tile("Cheapest per merged PR", cheapest ? rlabel(cheapest) : "—", cheapest ? `${usd(cheapest.cost_per_merged_usd)} (list price, upper bound)` : "no ranked model reports usage"),
      tile("Our best combination", bestOurs ? `#${bestOurs.rank} ${rlabel(bestOurs)}` : "none ranked", `${new Set(oursRanked.map((m) => m.model)).size} of our declared models appear on hubs (${oursRanked.length} combinations)`),
      tile("Runs counted", runsTotal.toLocaleString(), `${mr.hubs_ok} hubs · ${models.filter((m) => m.unattributed).length} unattributed buckets`),
    );

    // Forest plot: point = success, bar = 95% interval, one row per ranked model.
    if (ranked.length) {
      const rowH = 22, padL = 330, padR = 130, W = 970, H = ranked.length * rowH + 34;
      const x = (v) => padL + (Math.max(0, Math.min(100, v)) / 100) * (W - padL - padR);
      const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, width: String(W), height: String(H), class: "ranking-forest", "aria-hidden": "true" });
      for (const g of [0, 15, 30, 45, 60, 80, 100]) {
        svg.appendChild(svgEl("line", { x1: x(g), x2: x(g), y1: 6, y2: H - 22, stroke: "var(--border)", "stroke-dasharray": [15, 30, 45].includes(g) ? "4 3" : "" }));
        svg.appendChild(svgEl("text", { x: x(g), y: H - 6, "text-anchor": "middle", fill: "var(--text-secondary)", "font-size": "11" }, `${g}%`));
      }
      ranked.forEach((m, i) => {
        const y = 14 + i * rowH;
        const color = m.confidence !== "high" ? "var(--text-secondary)" : m.tier === "A" ? "var(--green)" : m.tier === "B" ? "var(--sky)" : m.tier === "C" ? "var(--amber)" : "var(--red)";
        svg.appendChild(svgEl("text", { x: padL - 8, y: y + 4, "text-anchor": "end", fill: ours.has(m.model) ? "var(--sky)" : "currentColor", "font-size": "12", "font-weight": ours.has(m.model) ? "700" : "400" }, (() => { const max = ours.has(m.model) ? 38 : 44; const t = rlabel(m); return `${m.tie_with_above ? "≈" : ""}${m.rank}. ${t.length > max ? t.slice(0, max - 1) + "…" : t}`; })()));
        if (m.ci95) svg.appendChild(svgEl("line", { x1: x(m.ci95[0]), x2: x(m.ci95[1]), y1: y, y2: y, stroke: color, "stroke-width": "4", "stroke-linecap": "round", opacity: "0.45" }));
        svg.appendChild(svgEl("circle", { cx: x(m.success_rate || 0), cy: y, r: "5", fill: color }));
        // Score + tier pill, coloured like the table's Tier column.
        const tp = tierPillStyle(m);
        const sx = W - padR + 8;
        svg.appendChild(svgEl("text", { x: sx, y: y + 4, fill: "currentColor", "font-size": "12", "font-weight": "600", "font-family": "var(--font-mono, monospace)" }, `${m.success_rate ?? "—"}%`));
        const pw = tp.text.length * 6.6 + 12, px = sx + 50;
        svg.appendChild(svgEl("rect", { x: px, y: y - 8, width: pw, height: 16, rx: 8, fill: tp.bg }));
        svg.appendChild(svgEl("text", { x: px + pw / 2, y: y + 4, "text-anchor": "middle", fill: tp.fg, "font-size": "11", "font-weight": "600" }, tp.text));
      });
      const summary = `Ranked models by merged PR per run: ` + ranked.map((m) => `${m.rank} ${rlabel(m)} ${m.success_rate ?? "—"}% (interval ${m.ci95 ? m.ci95.join("–") : "?"}%), ${m.tier ? "tier " + m.tier : "low confidence"}`).join("; ");
      chart.appendChild(el("div", { class: "ranking-forest-wrap", tabindex: "0", role: "region", "aria-label": "Ranking chart (scrolls sideways on small screens)" },
        el("div", { role: "img", "aria-label": summary }, svg)));
      chart.appendChild(el("p", { class: "meta-text" }, "Dashed lines mark the tier cutoffs (C 15%, B 30%, A 45%). Colour = tier (A green, B blue, C amber, D red, as in the table); grey = low confidence (fewer than 20 runs or 10 decided PRs); bold blue names are models our relays declare. Each row is one model + reasoning effort."));
    } else {
      chart.appendChild(el("p", { class: "meta-text" }, "No model has enough runs to rank yet."));
    }

    const hubs = (mr.hubs || []).slice().sort((a, b) => (b.ok - a.ok) || (b.runs - a.runs));
    $("ranking-hubs-badge").textContent = `${mr.hubs_ok}/${mr.hubs_total}`;
    hubsEl.appendChild(el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": "Hub coverage" },
      el("table", { class: "data-table" },
        el("thead", {}, el("tr", {}, ...["Hub", "Status", "Models", "Runs", "Runs since"].map((h, i) => el("th", { scope: "col", class: i === 2 || i === 3 ? "num" : "" }, h)))),
        el("tbody", {}, ...hubs.map((h) => el("tr", {},
          el("td", { title: h.host }, h.name || h.host),
          el("td", {}, (h.stale ? el("span", { class: "pill pill-amber", title: `Failed this refresh (${h.error || "error"}); showing its last good data` }, `stale, data from ${String(h.data_as_of || "").slice(0, 16).replace("T", " ")} UTC`) : el("span", { class: `pill ${h.ok ? "pill-green" : "pill-red"}` }, h.ok ? "answered" : `unreachable (${h.error || "error"})`))),
          el("td", { class: "num mono" }, String(h.models ?? 0)),
          el("td", { class: "num mono" }, String(h.runs ?? 0)),
          el("td", { class: "mono" }, String(h.runs_since || "—").slice(0, 10))))))));

    const method = mr.method || {};
    const labels = { yield: "Verified PR / run", merge_rate: "Merge rate", success: "Merged PR / run", rank: "Rank", tiers: "Tiers", sufficient: "Enough data", cost: "Cost per run", cost_per_merged: "Cost per merged PR", pareto: "Frontier", unattributed: "Unattributed", source: "Source", window: "Window", inspiration: "Inspiration" };
    methodEl.appendChild(el("dl", { class: "method-list" }, ...Object.entries(labels).filter(([k]) => method[k]).flatMap(([k, label]) => [el("dt", {}, label), el("dd", { class: "meta-text" }, String(method[k]))])));
    methodEl.appendChild(el("p", { class: "meta-text" }, `Input share ${method.input_share} (${method.input_share_source || "default"}); ${method.prices_known || 0} list prices from ${method.price_list || "—"}. Testbed and offline-benchmark results for our own models are on the Effectiveness tab (different instruments, not comparable with this table).`));
  }

  const rankingView = { sort: "rank", highOnly: false };


  const rkPct = (v) => (v === null || v === undefined ? "—" : `${v}%`);
  const rkCi = (c) => (c ? `${c[0]}–${c[1]}%` : "—");
  const rkUsd = (v) => (v === null || v === undefined ? "—" : v >= 1 ? `$${v.toFixed(2)}` : v >= 0.01 ? `$${v.toFixed(3)}` : `$${v.toFixed(4)}`);

  function renderRankingSpeed(snap) {
    const box = document.getElementById("ranking-speed");
    if (!box) return;
    box.replaceChildren();
    const rows = rankingRows(snap).filter((m) => m.confidence === "high" && m.success_rate != null && (m.speed || {}).minutes_per_verified_pr != null && (m.speed.timed_runs || 0) >= 10);
    if (!rows.length) { box.appendChild(el("p", { class: "meta-text" }, "No high-confidence combination has 10+ timed runs and a verified PR in the run history yet (it grows every 15 min).")); return; }
    const front = new Set(rankingRows(snap).filter((m) => m.speed_pareto).map((m) => m.key || m.model));
    const W = 900, H = 470, pl = 56, pr = 24, pt = 16, pb = 44;
    const mins = rows.map((m) => Math.max(1, m.speed.minutes_per_verified_pr));
    const lo = Math.max(1, Math.floor(Math.min(...mins) / 2)), hi = Math.max(lo * 4, Math.ceil(Math.max(...mins) * 1.3));
    const lx = (v) => pl + (Math.log(Math.max(lo, v)) - Math.log(lo)) / (Math.log(hi) - Math.log(lo)) * (W - pl - pr);
    const ly = (v) => pt + (1 - v / 100) * (H - pt - pb);
    const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, width: String(W), height: String(H), class: "ranking-forest", "aria-hidden": "true" });
    for (const g of [0, 15, 30, 45, 60, 80, 100]) {
      svg.appendChild(svgEl("line", { x1: pl, x2: W - pr, y1: ly(g), y2: ly(g), stroke: "var(--border)", "stroke-dasharray": [15, 30, 45].includes(g) ? "4 3" : "" }));
      svg.appendChild(svgEl("text", { x: pl - 6, y: ly(g) + 4, "text-anchor": "end", fill: "var(--text-secondary)", "font-size": "11" }, `${g}%`));
    }
    for (const t of [1, 2, 5, 10, 20, 30, 60, 120, 240, 480].filter((t) => t >= lo && t <= hi)) {
      svg.appendChild(svgEl("line", { x1: lx(t), x2: lx(t), y1: pt, y2: H - pb, stroke: "var(--border)" }));
      svg.appendChild(svgEl("text", { x: lx(t), y: H - pb + 16, "text-anchor": "middle", fill: "var(--text-secondary)", "font-size": "11" }, `${t}m`));
    }
    svg.appendChild(svgEl("text", { x: (W + pl) / 2, y: H - 6, "text-anchor": "middle", fill: "var(--text-secondary)", "font-size": "11" }, "agent-minutes per verified PR, failed runs included (log scale) — faster to the left"));
    const fpts = rows.filter((m) => front.has(m.key || m.model)).sort((a, b) => a.speed.minutes_per_verified_pr - b.speed.minutes_per_verified_pr);
    if (fpts.length > 1) svg.appendChild(svgEl("polyline", { points: fpts.map((m) => `${lx(m.speed.minutes_per_verified_pr)},${ly(m.success_rate)}`).join(" "), fill: "none", stroke: "var(--sky)", "stroke-width": "2", "stroke-dasharray": "5 3" }));
    const ours = ourModels(snap);
    // Number every point by accuracy (1 = most merged PRs per run); the table below lists them all.
    const pts = [...rows].sort((p, q) => q.success_rate - p.success_rate || p.speed.minutes_per_verified_pr - q.speed.minutes_per_verified_pr);
    const placed = [], pills = [];
    const fits = (bx) => bx.x0 >= pl && bx.x1 <= W - pr && bx.y0 >= pt - 2 && bx.y1 <= H - pb && !placed.some((o) => bx.x0 < o.x1 && bx.x1 > o.x0 && bx.y0 < o.y1 && bx.y1 > o.y0);
    pts.forEach((m, i) => {
      const tp = tierPillStyle(m), x = lx(m.speed.minutes_per_verified_pr), y = ly(m.success_rate), onF = front.has(m.key || m.model);
      const r = onF ? 10 : 8.5;
      placed.push({ x0: x - r, x1: x + r, y0: y - r, y1: y + r });
      const c = svgEl("circle", { cx: x, cy: y, r: String(r), fill: tp.fg, stroke: ours.has(m.model) ? "var(--sky)" : onF ? "currentColor" : "none", "stroke-width": "2" });
      c.appendChild(svgEl("title", {}, `${i + 1}. ${rlabel(m)}: ${m.success_rate}% merged PR per run, ${Math.round(m.speed.minutes_per_verified_pr)} agent-min per verified PR`));
      svg.appendChild(c);
      svg.appendChild(svgEl("text", { x, y: y + 4, "text-anchor": "middle", fill: "#fff", stroke: "rgba(0,0,0,0.85)", "stroke-width": "2.5", "paint-order": "stroke", "font-size": "10", "font-weight": "700", "pointer-events": "none" }, String(i + 1)));
    });
    pts.forEach((m, i) => {
      const x = lx(m.speed.minutes_per_verified_pr), y = ly(m.success_rate), onF = front.has(m.key || m.model);
      const name = rlabel(m).length > 30 ? rlabel(m).slice(0, 29) + "…" : rlabel(m);
      // Label = number + name, then the score and a tier pill coloured like the ranking table.
      const tp = tierPillStyle(m), score = `${m.success_rate}%`;
      const w = 18 + (name.length + 1) * (onF ? 7.2 : 6.6) + score.length * 7.4 + tp.text.length * 6.6 + 22, gap = (onF ? 10 : 8.5) + 4;
      for (const [dx, dy] of [[gap, 4], [-gap - w, 4], [gap, -10], [gap, 18], [-gap - w, -10], [-gap - w, 18], [gap, -24], [gap, 32], [-gap - w, -24], [-gap - w, 32], [-w / 2, -16], [-w / 2, 26], [gap, -38], [gap, 46], [-gap - w, -38], [-gap - w, 46], [-w / 2, -32], [-w / 2, 42], [gap + 20, -52], [-gap - w - 20, -52], [gap + 20, 60], [-gap - w - 20, 60]]) {
        const bx = { x0: x + dx, x1: x + dx + w, y0: y + dy - 11, y1: y + dy + 4 };
        if (!fits(bx)) continue;
        placed.push(bx);
        // A label away from its point gets a hollow ring with the number (a point is a filled dot)
        // and a thin line back to its point, so it never reads as a second point.
        const adjacent = dy === 4 && dx > 0, bcx = x + dx + 7, bcy = y + dy - 4;
        if (!adjacent) {
          // Line from the point to the nearest edge of its label box.
          const ex = Math.min(Math.max(x, bx.x0), bx.x1), ey = Math.min(Math.max(y, bx.y0), bx.y1);
          const d = Math.hypot(ex - x, ey - y), rr = onF ? 10 : 8.5;
          if (d > rr + 3) svg.insertBefore(svgEl("line", { x1: x + (ex - x) / d * rr, y1: y + (ey - y) / d * rr, x2: ex, y2: ey,
            stroke: tp.fg, "stroke-width": "1", opacity: "0.7" }), svg.firstChild.nextSibling);
          svg.appendChild(svgEl("circle", { cx: bcx, cy: bcy, r: "7", fill: "none", stroke: tp.fg, "stroke-width": "1.5" }));
          svg.appendChild(svgEl("text", { x: bcx, y: bcy + 3.5, "text-anchor": "middle", fill: tp.fg, "font-size": "9.5", "font-weight": "700", "pointer-events": "none" }, String(i + 1)));
        }
        const t = svgEl("text", { x: x + dx + (adjacent ? 0 : 18), y: y + dy, fill: "currentColor", "font-size": "11", "font-weight": onF ? "600" : "400" }, name);
        t.appendChild(svgEl("tspan", { dx: "6", "font-weight": "700", "font-family": "var(--font-mono, monospace)" }, score));
        svg.appendChild(t);
        pills.push([t, tp]);
        break;
      }
    });
    const summary = "Speed versus accuracy. Frontier: " + fpts.map((m) => `${rlabel(m)} ${m.success_rate}% at ${Math.round(m.speed.minutes_per_verified_pr)} agent-minutes per verified PR`).join("; ");
    box.appendChild(el("div", { class: "ranking-forest-wrap", tabindex: "0", role: "region", "aria-label": "Speed and accuracy chart (scrolls sideways on small screens)" }, el("div", { role: "img", "aria-label": summary }, svg)));
    const placePills = () => {
      for (const [t, tp] of pills) {
        let bb; try { bb = t.getBBox(); } catch { bb = null; }
        if (!bb || !bb.width) return false;
        const pw = tp.text.length * 6.6 + 10, px = bb.x + bb.width + 5, py = Number(t.getAttribute("y"));
        svg.appendChild(svgEl("rect", { x: px, y: py - 10, width: pw, height: 14, rx: 7, fill: tp.bg }));
        svg.appendChild(svgEl("text", { x: px + pw / 2, y: py + 1, "text-anchor": "middle", fill: tp.fg, "font-size": "10", "font-weight": "700" }, tp.text));
      }
      return true;
    };
    // The ranking panel may be hidden (other tab); measure once it is visible.
    if (!placePills()) {
      const ro = new ResizeObserver(() => { if (!svg.isConnected || (svg.getBoundingClientRect().width && placePills())) ro.disconnect(); });
      ro.observe(svg);
    }
    box.appendChild(el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": "Speed and accuracy points" },
      el("table", { class: "data-table" },
        el("thead", {}, el("tr", {}, ...["#", "Combination", "Score: merged PR / run", "Tier", "Agent-min / verified PR", "Median min / run", "Verified PR / agent-h", "Timed runs", "Frontier"].map((h, i) => el("th", { scope: "col", class: i > 1 ? "num" : "" }, h)))),
        el("tbody", {}, ...pts.map((m, i) => el("tr", {},
          el("td", { class: "mono" }, el("span", { class: `pill mono ${TIER_PILL[m.tier] || ""}` }, String(i + 1))),
          el("td", { class: "mono" }, rlabel(m)), el("td", { class: "num mono", title: m.ci95 ? `95% interval ${m.ci95.join("–")}%` : "" }, el("strong", {}, `${m.success_rate}%`)),
          el("td", { class: "num" }, el("span", { class: `pill mono ${TIER_PILL[m.tier] || ""}` }, m.tier || "—")),
          el("td", { class: "num mono" }, String(Math.round(m.speed.minutes_per_verified_pr))),
          el("td", { class: "num mono" }, String(Math.round(m.speed.median_minutes_per_run))),
          el("td", { class: "num mono" }, m.speed.verified_prs_per_agent_hour != null ? m.speed.verified_prs_per_agent_hour.toFixed(2) : "—"),
          el("td", { class: "num mono" }, String(m.speed.timed_runs)),
          el("td", { class: "num" }, front.has(m.key || m.model) ? el("span", { class: "pill pill-sky" }, "frontier") : "")))))));
    box.appendChild(el("p", { class: "meta-text" }, `Accuracy and speed are separate knobs, so neither is folded into the other. Speed = every timed agent-minute, failed runs included, divided by verified PRs, so a model that fails fast does not look fast. Each point is a high-confidence combination with 10+ timed runs and at least one verified PR; colour = tier; each label shows the score (merged PR per run) and tier pill as in the ranking table; number = row in the table below (1 = highest score), repeated in a hollow ring, with a thin line to its point, on labels set away from it; hover a point for its values; ringed in blue = a model our relays declare; dashed line = frontier (no other point is both at least as accurate and at least as fast). Durations come from the hubs' run feed (all contributors) kept in the collector's run history${rankingView.hub || rankingView.repo ? "; with a filter, accuracy is the slice's and speed the slice's" : ""}. For an operator's choice, not an automatic switch.`));
  }

  function renderRankingCompare(snap) {
    const box = document.getElementById("ranking-compare");
    if (!box) return;
    const mr = snap.model_ranking || {};
    const rows = rankingRows(snap).filter((m) => !m.unattributed && m.runs > 0);
    box.replaceChildren();
    if (rows.length < 2) { box.appendChild(el("p", { class: "meta-text" }, "Needs at least two ranked combinations.")); return; }
    const byKey = new Map(rows.map((m) => [m.key || m.model, m]));
    const ours = ourModels(snap);
    if (!byKey.has(rankingView.cmpA)) rankingView.cmpA = (rows[0].key || rows[0].model);
    if (!byKey.has(rankingView.cmpB) || rankingView.cmpB === rankingView.cmpA) {
      const o = rows.find((m) => ours.has(m.model) && (m.key || m.model) !== rankingView.cmpA) || rows[1];
      rankingView.cmpB = o.key || o.model;
    }
    const pick = (id, label, which) => {
      const sel = el("select", { id, class: "search-input", style: "min-width:300px;max-width:100%" }, ...rows.map((m) => {
        const o = el("option", { value: m.key || m.model }, `#${m.rank ?? "—"} ${rlabel(m)}${ours.has(m.model) ? " (ours)" : ""}`);
        if ((m.key || m.model) === rankingView[which]) o.selected = true;
        return o;
      }));
      sel.addEventListener("change", () => { rankingView[which] = sel.value; renderRankingCompare(state.snapshot); });
      return el("label", { for: id, class: "meta-text", style: "display:flex;flex-direction:column;gap:4px" }, label, sel);
    };
    box.appendChild(el("div", { style: "display:flex;gap:16px;flex-wrap:wrap;margin-bottom:12px" }, pick("cmp-a", "Combination A", "cmpA"), pick("cmp-b", "Combination B", "cmpB")));
    const A = byKey.get(rankingView.cmpA), B = byKey.get(rankingView.cmpB);
    const verdict = (() => {
      if (!A.ci95 || !B.ci95) return "Not enough data to compare.";
      if (A.ci95[0] > B.ci95[1]) return `${rlabel(A)} is ahead: its whole interval (${rkCi(A.ci95)}) is above ${rlabel(B)}'s (${rkCi(B.ci95)}).`;
      if (B.ci95[0] > A.ci95[1]) return `${rlabel(B)} is ahead: its whole interval (${rkCi(B.ci95)}) is above ${rlabel(A)}'s (${rkCi(A.ci95)}).`;
      return `Tie within noise: the merged-PR-per-run intervals overlap (${rkCi(A.ci95)} vs ${rkCi(B.ci95)}). More runs are needed to separate them.`;
    })();
    const b = (m, f) => (m.benchmark ? f(m.benchmark) : "—");
    const metrics = [
      ["Rank", (m) => (m.rank ? `${m.tie_with_above ? "≈" : ""}${m.rank}` : "—")],
      ["Tier / confidence", (m) => (m.confidence === "high" ? `tier ${m.tier}` : m.confidence)],
      ["Runs", (m) => String(m.runs)],
      ["Verified PR / run", (m) => `${rkPct(m.yield_rate)} (${rkCi(m.yield_ci95)})`],
      ["Merge rate", (m) => `${rkPct(m.merge_rate)}${m.merge_rate_source === "model" ? " (model-wide)" : ""}`],
      ["Merged PR / run", (m) => `${rkPct(m.success_rate)} (${rkCi(m.ci95)})`],
      ["CI green on first push", (m) => (m.ci_green_first_push_n ? `${rkPct(m.ci_green_first_push)} of ${m.ci_green_first_push_n}` : "—")],
      ["Reverted within 14 days", (m) => (m.revert_eligible_14d ? `${rkPct(m.revert_rate_14d)} of ${m.revert_eligible_14d}` : "—")],
      ["Maintainer edited", (m) => rkPct(m.maintainer_edit_rate)],
      ["Median claim → PR", (m) => (m.median_claim_to_pr_minutes != null ? `${m.median_claim_to_pr_minutes} min` : "—")],
      ["Median PR → merge", (m) => (m.median_pr_to_merge_minutes != null ? `${Math.round(m.median_pr_to_merge_minutes)} min` : "—")],
      ["Agent-minutes / verified PR", (m) => ((m.speed || {}).minutes_per_verified_pr != null ? String(Math.round(m.speed.minutes_per_verified_pr)) : "—")],
      ["Evaluation (50 runs to know)", (m) => { const e = m.evaluation || {}; return `${e.status === "known" ? "known" : "evaluating"}: ${m.runs || 0}/50 runs${e.contributors != null ? ` · ${e.contributors} contributor(s), top ${e.top_contributor_runs} of ${e.history_runs} recorded` : ""}`; }],
      ["Median minutes / run", (m) => ((m.speed || {}).median_minutes_per_run != null ? `${Math.round(m.speed.median_minutes_per_run)} (${m.speed.timed_runs} timed)` : "—")],
      ["Verified PR / agent-hour", (m) => ((m.speed || {}).verified_prs_per_agent_hour != null ? m.speed.verified_prs_per_agent_hour.toFixed(2) : "—")],
      ["Tokens / run", (m) => (m.tokens_per_run != null ? m.tokens_per_run.toLocaleString() : "—")],
      ["$ / merged PR", (m) => (m.cost_per_merged_usd != null ? `${rkUsd(m.cost_per_merged_usd)} (${m.cost_source})` : "—")],
      ["Harnesses", (m) => (m.harnesses || []).map((h) => `${h.harness} ${h.n}`).join(", ") || "—"],
      ["Benchmarks: per-PR merge rate", (m) => b(m, (x) => `${rkPct(x.merge_rate.rate)} of ${x.merge_rate.n} (${rkCi(x.merge_rate.ci95)})`)],
      ["Benchmarks: CI green first try", (m) => b(m, (x) => (x.ci_green_first_try.n ? `${rkPct(x.ci_green_first_try.rate)} of ${x.ci_green_first_try.n}` : "—"))],
      ["Benchmarks: $ / merged PR", (m) => b(m, (x) => (x.cost_sufficient ? rkUsd(x.cost_per_merged_usd) : "insufficient"))],
    ];
    box.appendChild(el("p", { role: "status" }, verdict));
    box.appendChild(el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": "Comparison of two combinations" },
      el("table", { class: "data-table" },
        el("thead", {}, el("tr", {}, el("th", { scope: "col" }, "Metric"), el("th", { scope: "col" }, rlabel(A)), el("th", { scope: "col" }, rlabel(B)))),
        el("tbody", {}, ...metrics.map(([name, f]) => el("tr", {}, el("th", { scope: "row" }, name), el("td", { class: "mono" }, f(A)), el("td", { class: "mono" }, f(B))))))));
    box.appendChild(el("p", { class: "meta-text" }, "Benchmark rows cover every effort of the model (the benchmarks index does not split effort). Models are not assigned to tasks at random, so treat differences as observational."));
  }

  function renderBenchmarks(snap) {
    const box = document.getElementById("ranking-bench");
    if (!box) return;
    const bs = (snap.model_ranking || {}).benchmarks;
    const badge = document.getElementById("ranking-bench-badge");
    const meta = document.getElementById("ranking-bench-meta");
    box.replaceChildren();
    if (!bs || !bs.ok) {
      badge.textContent = "—"; meta.textContent = "";
      box.appendChild(el("p", { class: "meta-text" }, bs ? `Benchmarks index not available (${bs.error || "error"}).` : "Benchmarks index not collected yet."));
      return;
    }
    const role = rankingView.benchRole || "author";
    const R = (bs.roles || {})[role] || { models: [], harnesses: [] };
    badge.textContent = `${(bs.records || 0).toLocaleString()} PR records · ${bs.hives} hives`;
    meta.textContent = `index ${String(bs.generated_at || "").replace("T", " ").slice(0, 16)}Z · prices as of ${bs.price_table_as_of || "—"} · CC-BY-4.0`;
    const roleBtn = (key, label) => {
      const on = role === key;
      const btn = el("button", { type: "button", class: `pill pill-${on ? "sky" : "muted"} pill-btn`, "aria-pressed": String(on) }, label);
      btn.addEventListener("click", () => { rankingView.benchRole = key; renderBenchmarks(state.snapshot); });
      return btn;
    };
    box.appendChild(el("div", { role: "group", "aria-label": "Benchmark work type", style: "display:flex;gap:8px;margin-bottom:8px" },
      roleBtn("author", `Agent-authored PRs (${((bs.roles.author || {}).records || 0).toLocaleString()})`),
      roleBtn("reviewer", `Agent reviews (${((bs.roles.reviewer || {}).records || 0).toLocaleString()})`)));
    const best = new Map();
    for (const m of (snap.model_ranking || {}).models || []) {
      if (!m.benchmark || !m.rank) continue;
      const cur = best.get(m.benchmark.key);
      if (!cur || m.rank < cur.rank) best.set(m.benchmark.key, m);
    }
    const ours = ourModels(snap);
    const rateCell = (r) => el("td", { class: `num mono${r && r.sufficient ? "" : " meta-text"}`, title: r ? `n=${r.n} · ${rkCi(r.ci95)}` : "" }, !r || !r.n ? "—" : r.sufficient ? rkPct(r.rate) : "n<10");
    const table = (label, id, rows, keyHead, withOurs) => el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": label },
      el("table", { class: "data-table" },
        el("thead", {}, el("tr", {}, ...[keyHead, "Records", "Merged", "Merge rate", "95% interval", "CI green first try", "Revert 14d", "$ / merged PR", "Cost coverage", "Median h to merge", "Hives", ...(withOurs ? ["Harnesses", "Our ranking (best effort)"] : [])]
          .map((h, i) => el("th", { scope: "col", class: i >= 1 && i <= 10 && i !== 4 ? "num" : "" }, h)))),
        el("tbody", {}, ...rows.map((g) => {
          const ok = g.merge_rate && g.merge_rate.sufficient;
          const mine = withOurs ? best.get(g.key) : null;
          return el("tr", { class: ok ? "" : "row-low-confidence" },
            el("td", { class: "mono", style: "white-space:nowrap", title: (g.raw_ids || []).join(", ") }, g.key, withOurs && [...ours].some((o) => o && g.key === o) ? el("span", { class: "pill pill-sky", style: "margin-left:6px" }, "ours") : ""),
            el("td", { class: "num mono" }, g.records.toLocaleString()),
            el("td", { class: "num mono" }, g.merged.toLocaleString()),
            rateCell(g.merge_rate),
            el("td", { class: "mono" }, ok ? rkCi(g.merge_rate.ci95) : "insufficient data"),
            rateCell(g.ci_green_first_try),
            rateCell(g.revert_rate_14d),
            el("td", { class: `num mono${g.cost_sufficient ? "" : " meta-text"}`, title: `${g.cost_merged_n} merged PRs with a cost; ${rkPct(g.cost_attributed_share)} PR-attributed, rest fleet-median imputed` }, g.cost_sufficient ? rkUsd(g.cost_per_merged_usd) : "insufficient"),
            el("td", { class: "num mono" }, rkPct(g.cost_coverage)),
            el("td", { class: "num mono" }, g.median_hours_to_merge == null ? "—" : g.median_hours_to_merge < 10 ? g.median_hours_to_merge.toFixed(1) : g.median_hours_to_merge.toFixed(0)),
            el("td", { class: "num mono" }, String(g.hives)),
            ...(withOurs ? [
              el("td", { class: "meta-text" }, (g.harnesses || []).slice(0, 3).map((h) => `${h.harness} ${h.records}`).join(", ")),
              el("td", { class: "mono" }, mine ? `#${mine.rank} ${rlabel(mine)}` : el("span", { class: "meta-text" }, "not on hubs")),
            ] : []));
        }))));
    box.appendChild(el("h3", { id: "h-bench-models" }, "By model"));
    box.appendChild(table("Benchmarks by model", "bench-models", R.models || [], "Model", true));
    box.appendChild(el("h3", { id: "h-bench-harness", style: "margin-top:16px" }, "By agent harness"));
    box.appendChild(table("Benchmarks by harness", "bench-harness", R.harnesses || [], "Harness", false));
    box.appendChild(el("p", { class: "meta-text" }, `Source: hivecommons.dev/benchmarks (per-PR records from each hive's signed evidence bundle). Unit = one PR, not one run: merge rate = merged ÷ PRs opened, so it says how often a PR that exists gets merged, while the ranking above says how often a run ends in a merged PR. Rates need n ≥ ${bs.min_n_rate}; cost per merged PR needs ${bs.min_n_cost} merged PRs with a cost, and most costs are fleet-median imputations (see coverage). Effort is not split in this index. Models are not assigned at random, so differences are observational.`));
  }

  function renderModelRanking(snap) {
    const slot = document.getElementById("ranking-table-slot");
    if (!slot) return;
    renderRankingExtras(snap);
    let card = document.getElementById("ranking-card");
    if (!card) {
      const sortBtn = (key, label) => {
        const b = el("button", { type: "button", class: "pill pill-muted pill-btn", "data-rank-sort": key, "aria-pressed": String(rankingView.sort === key) }, label);
        b.addEventListener("click", () => { rankingView.sort = key; renderModelRanking(state.snapshot); });
        return b;
      };
      const allBox = el("input", { type: "checkbox", id: "ranking-all" });
      allBox.addEventListener("change", () => { rankingView.highOnly = allBox.checked; renderModelRanking(state.snapshot); });
      card = el("section", { class: "card", id: "ranking-card", "aria-labelledby": "h-ranking" },
        el("div", { class: "card-header" },
          el("div", { class: "card-title-group" },
            el("h2", { id: "h-ranking" }, "Ranking table"),
            el("span", { class: "meta-text", id: "ranking-meta" }, "")),
          el("div", { class: "card-actions", role: "group", "aria-label": "Sort ranking", style: "display:flex;gap:8px;flex-wrap:wrap;align-items:center" },
            sortBtn("rank", "Most effective"), sortBtn("merge", "Best PR quality"), sortBtn("cost", "Most cost-effective"), sortBtn("fast", "Fastest"), sortBtn("perhour", "Most PRs / hour"),
            el("label", { for: "ranking-all", class: "meta-text" }, allBox, " high confidence only"))),
        el("div", { id: "ranking-body" }));
      slot.appendChild(card);
    }
    card.querySelectorAll("button[data-rank-sort]").forEach((b) => {
      const on = b.dataset.rankSort === rankingView.sort;
      b.setAttribute("aria-pressed", String(on));
      b.className = `pill pill-${on ? "sky" : "muted"} pill-btn`;
    });
    const body = document.getElementById("ranking-body");
    body.replaceChildren();
    const mr = snap.model_ranking || null;
    const meta = document.getElementById("ranking-meta");
    if (!mr) { meta.textContent = ""; body.appendChild(el("p", { class: "meta-text" }, "Ranking not collected yet (first refresh runs in the background, every 15 min).")); return; }
    meta.textContent = `${mr.hubs_ok}/${mr.hubs_total} hubs answered · refreshed ${String(mr.generated_at || "").replace("T", " ").slice(0, 16)}Z · prices: ${(mr.method || {}).prices_known || 0} list prices`;
    const usd = (v) => (v === null || v === undefined ? "—" : v >= 1 ? `$${v.toFixed(2)}` : v >= 0.01 ? `$${v.toFixed(3)}` : `$${v.toFixed(4)}`);
    const pct = (v) => (v === null || v === undefined ? "—" : `${v}%`);
    const ci = (c) => (c ? `${c[0]}–${c[1]}%` : "—");
    const kfmt = (n) => (n === null || n === undefined ? "—" : n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(n));
    let rows = rankingRows(snap).slice();
    if (rankingView.highOnly) rows = rows.filter((m) => m.confidence === "high");
    const nil = (v) => v === null || v === undefined;
    if (rankingView.sort === "cost") {
      rows.sort((a, b) => (a.cost_per_merged_usd ?? Infinity) - (b.cost_per_merged_usd ?? Infinity) || (a.rank ?? 1e9) - (b.rank ?? 1e9));
    } else if (rankingView.sort === "fast") {
      rows.sort((a, b) => ((a.speed || {}).minutes_per_verified_pr ?? Infinity) - ((b.speed || {}).minutes_per_verified_pr ?? Infinity) || (a.rank ?? 1e9) - (b.rank ?? 1e9));
    } else if (rankingView.sort === "perhour") {
      rows.sort((a, b) => ((b.speed || {}).verified_prs_per_agent_hour ?? -1) - ((a.speed || {}).verified_prs_per_agent_hour ?? -1) || (a.rank ?? 1e9) - (b.rank ?? 1e9));
    } else if (rankingView.sort === "merge") {
      rows.sort((a, b) => (a.merge_rank ?? 1e9) - (b.merge_rank ?? 1e9) || (a.rank ?? 1e9) - (b.rank ?? 1e9));
    }
    const counts = rankingRows(snap).reduce((acc, m) => { acc[m.confidence || "low"] = (acc[m.confidence || "low"] || 0) + 1; return acc; }, {});
    body.appendChild(el("p", { class: "meta-text" }, `${rankingRows(snap).length} model + effort combinations${rankingView.hub || rankingView.repo ? " (filtered)" : ""}: ${counts.high || 0} high confidence, ${counts.low || 0} low, ${counts.unattributed || 0} unattributed buckets${counts.none ? `, ${counts.none} without data` : ""}. Every model with runs gets a rank; thin samples sink because the rank uses the interval's lower bound.`));
    if (!rows.length) { body.appendChild(el("p", { class: "meta-text" }, "No model has enough runs yet.")); return; }
    const tierPill = (m) => m.unattributed ? el("span", { class: "pill pill-muted" }, "unattributed")
      : m.confidence !== "high" ? ((m.runs || 0) < 50
        ? el("span", { class: "pill pill-muted mono", title: evalTitle(m) }, `evaluating ${m.runs || 0}/50`)
        : el("span", { class: "pill pill-muted", title: "50+ runs but fewer than 10 decided PRs" }, "low data"))
      : el("span", { class: `pill mono ${TIER_PILL[m.tier] || ""}`, title: evalTitle(m).replace("of 50 runs needed before this combination counts as known", "runs (50 needed to count as known)") }, m.tier);
    const priceTitle = (m) => m.price_source ? `${m.price_source}${m.price_in_per_mtok !== null ? ` · in $${m.price_in_per_mtok}/Mtok, out $${m.price_out_per_mtok}/Mtok` : ""}${m.free_route ? " · a :free route exists" : ""}` : "no list price found";
    const speedCells = (m) => {
      const sp = m.speed || {};
      const few = (sp.timed_runs || 0) < 10;
      const t = sp.timed_runs ? `${sp.timed_runs} timed runs, ${sp.agent_hours} agent-hours (hub run history), median ${sp.median_minutes_per_run} min per run${sp.median_minutes_to_verified_pr != null ? ` · ${sp.median_minutes_to_verified_pr} min median for runs with a verified PR` : ""}${m.filtered ? " · median is the combination's; PRs / hour is this slice's" : ""}` : "no timed runs in the hub run history";
      return [
        el("td", { class: `num mono${few ? " meta-text" : ""}`, title: t }, sp.minutes_per_verified_pr != null ? String(Math.round(sp.minutes_per_verified_pr)) : "—", m.speed_pareto ? el("span", { class: "pill pill-sky", style: "margin-left:4px", title: "on the speed × accuracy frontier" }, "fast") : ""),
        el("td", { class: `num mono${few ? " meta-text" : ""}`, title: t }, sp.verified_prs_per_agent_hour != null ? sp.verified_prs_per_agent_hour.toFixed(2) : "—"),
      ];
    };
    const benchCell = (m) => {
      const b = m.benchmark;
      if (!b) return el("td", { class: "num meta-text", title: "model not in the Hive Commons benchmarks index" }, "—");
      const mr2 = b.merge_rate || {};
      return el("td", { class: `num mono${mr2.sufficient ? "" : " meta-text"}`, title: `Hive Commons benchmarks, all efforts of ${b.key}: ${b.merged} of ${mr2.n} PRs merged (${ci(mr2.ci95)}), ${b.hives} hives${mr2.sufficient ? "" : " · n < 10, insufficient"}` },
        mr2.sufficient ? pct(mr2.rate) : "n<10", el("span", { class: "meta-text" }, ` (${mr2.n})`));
    };
    const effortCell = (m) => el("td", { class: "mono", title: m.merge_rate_source === "model" ? "merge rate is the model's over all efforts (the hub split has no closed-PR count)" : "" },
      !m.effort ? "—" : m.effort === "unknown" ? el("span", { class: "meta-text" }, "not reported") : m.effort);
    const heads = ["#", "Tier", "Model", "Effort", "Hubs", "Runs", "Merged PRs", "Verified PR / run", "Merge rate", "PR quality #", "Merged PR / run", "95% interval", "Agent-min / verified PR", "Verified PR / agent-h", "Tokens / run", "$ / merged PR", "Pareto", "CI green 1st push", "Revert 14d", "Per-PR merge rate (benchmarks)"];
    body.appendChild(el("div", { class: "table-wrapper", tabindex: "0", role: "region", "aria-label": "Model ranking across hubs" },
      el("table", { class: "data-table" },
        el("thead", {}, el("tr", {}, ...heads.map((h, i) => el("th", { scope: "col", class: (i >= 4 && i <= 15 && i !== 11) || i >= 17 ? "num" : "" }, h)))),
        el("tbody", {}, ...rows.map((m) => el("tr", { class: m.confidence === "high" ? "" : "row-low-confidence" },
          el("td", { class: "mono" }, m.rank ? `${m.tie_with_above ? "≈" : ""}${m.rank}` : "—"),
          el("td", {}, tierPill(m)),
          el("td", { class: "mono", style: "white-space:nowrap", title: (m.aliases || []).join(", ") }, m.model, ourModels(snap).has(m.model) ? el("span", { class: "pill pill-sky", style: "margin-left:6px", title: "a model our relays declare" }, "ours") : ""),
          effortCell(m),
          el("td", { class: "num mono", title: (m.hub_ranks || []).map((h) => `${h.host}: ${h.rank ? "#" + h.rank : h.bucket}`).join("\n") }, String(m.hubs)),
          el("td", { class: "num mono" }, String(m.runs)),
          el("td", { class: "num mono" }, String(m.merged_prs)),
          el("td", { class: "num mono", title: ci(m.yield_ci95) }, pct(m.yield_rate)),
          el("td", { class: "num mono", title: ci(m.merge_ci95) + (m.merge_rate_source === "model" ? " · model-wide (all efforts)" : m.merge_rate_source === "combination" ? " · the combination's across all hubs and repos (not this filter)" : "") }, pct(m.merge_rate), m.merge_rate_source === "model" || m.merge_rate_source === "combination" ? el("span", { class: "meta-text", "aria-label": "not from this slice" }, "*") : ""),
          el("td", { class: "num mono", title: "rank by the lower bound of merge rate; covers models with PRs but no contributor runs" }, nil(m.merge_rank) ? "—" : String(m.merge_rank)),
          el("td", { class: "num mono" }, pct(m.success_rate)),
          el("td", { class: "mono" }, ci(m.ci95)),
          speedCells(m)[0], speedCells(m)[1],
          el("td", { class: "num mono", title: m.tokens_source ? `${m.usage_known_runs} runs reported usage (${m.tokens_source})` : "no run of this model reported tokens (only omp runs do)" }, kfmt(m.tokens_per_run), m.tokens_source === "our runs" ? el("span", { class: "meta-text" }, " ours") : ""),
          el("td", { class: "num mono", title: (m.cost_source === "hub" ? "hub-reported (the hub prices its token buckets, cache reads included)" : priceTitle(m) + " · list price, no cache discount (upper bound)") + (m.list_cost_per_merged_usd !== null && m.list_cost_per_merged_usd !== undefined && m.cost_source === "hub" ? ` · list-price estimate ${usd(m.list_cost_per_merged_usd)}` : "") },
            m.price_source === "local" && m.cost_source !== "hub" ? "local" : m.cost_per_merged_usd == null ? "—" : m.cost_sufficient ? usd(m.cost_per_merged_usd) : el("span", { class: "meta-text", title: `${m.cost_merged_n} merged PRs with a cost (30 needed)` }, `${usd(m.cost_per_merged_usd)} n<30`),
            m.cost_source === "list price" ? el("span", { class: "meta-text" }, " list") : "", m.cost_coverage != null ? el("span", { class: "meta-text", title: "runs that reported token usage" }, ` · ${m.cost_coverage}% cov.`) : ""),
          el("td", {}, m.pareto ? el("span", { class: "pill pill-green" }, "frontier") : ""),
          el("td", { class: `num mono${m.ci_green_first_push_sufficient ? "" : " meta-text"}`, title: m.ci_green_first_push_n ? `${m.ci_green_first_push_n} PRs with a first-push CI result · ${ci(m.ci_green_first_push_ci95)}` : "no first-push CI result reported" }, !m.ci_green_first_push_n ? "—" : m.ci_green_first_push_sufficient ? pct(m.ci_green_first_push) : "n<10"),
          el("td", { class: `num mono${m.revert_sufficient ? "" : " meta-text"}`, title: m.revert_eligible_14d ? `${m.revert_eligible_14d} merged PRs old enough to check` : "no merged PR 14+ days old" }, !m.revert_eligible_14d ? "—" : m.revert_sufficient ? pct(m.revert_rate_14d) : "n<10"),
          benchCell(m)))))));
    body.appendChild(el("p", { class: "meta-text" }, "Merged PR / run = (runs with a verified PR ÷ runs) × (merged ÷ merged + closed unmerged), summed over every hub's public effective-models ranking (all contributors, each hub's full history). Every model with runs is ranked by the lower bound of its 95% interval, so thin samples sink on their own; tiers and the frontier use high-confidence rows only (50+ runs, 10+ decided PRs). PR quality # ranks every model with decided PRs by merge rate, including a hive's own agents that have no contributor runs; ≈ marks a rank whose interval overlaps the row above (a tie within noise). Tiers: A ≥ 45%, B ≥ 30%, C ≥ 15%, D below. $ / merged PR = the hub's own figure where it reports one (it prices the token buckets, cache reads included); otherwise, marked “list”, tokens per run × list price (input share measured from our runs, no cache discount, so an upper bound) ÷ merged PR per run. Hover for the source. Agent-min / verified PR = every timed agent-minute (failed runs included) ÷ verified PRs, so failing fast does not count as fast, and Verified PR / agent-h is its inverse per hour (hover for the median run), both from the hubs' run feed as kept in the collector's run history (all contributors; grey below 10 timed runs); “fast” marks the speed × accuracy frontier. CI green 1st push and Revert 14d come from the hubs; the last column is the Hive Commons benchmarks' per-PR merge rate for the model across all efforts (merged ÷ PRs opened, a different unit; see below). Frontier = no other model is both at least as effective and at least as cheap. Quality, cost and speed stay separate columns, as in akitaonrails.com's LLM benchmarks v4/v5. Each row is one model + reasoning effort, from each hub's model × effort split (" + (mr.effort_hubs ?? 0) + "/" + (mr.hubs_ok ?? 0) + " hubs; a hub without it counts as effort not reported); an effort suffix in the model id (gemini-4-neon-medium) counts as the effort. * = the hubs' split has no closed-PR count, so that merge rate is the model's over all efforts; verified PR / run, runs, tokens and cost are the combination's own."));
      renderRankingSpeed(snap);
    renderRankingCompare(snap);
    renderBenchmarks(snap);
  }

  function renderAll() {
    const snap = state.snapshot;
    if (!snap) return;
    const activeKey = document.activeElement && document.activeElement.dataset ? document.activeElement.dataset.fkey : null;
    memo("kpis", [snap.summary, snap.ninerouter, snap.work_done, snap.prs, snap.tasks, snap.generated_at, state.window], () => renderKPIs(snap));
    memo("prkpi", [snap.pr_kpi], () => renderPrKpi(snap));
    memo("attention", [snap.summary, snap.relays, snap.hives, snap.prs, snap.ninerouter, snap.work_done, snap.quality, snap.model_floor, snap.hub_auth, snap.generated_at], () => renderAttention(snap));
    memo("spark", [snap.tasks, state.window], () => renderSpark(snap));
    memo("concurrency", [snap.concurrency, snap.autoscale, state.window], () => renderConcurrency(snap));
    memo("recentFailures", [snap.tasks, state.window, [...state.newTaskKeys].sort().join(",")], () => renderRecentFailures(snap));
    memo("recentSuccesses", [snap.tasks, state.window, [...state.newTaskKeys].sort().join(",")], () => renderRecentSuccesses(snap));
    memo("currentWorking", [snap.relays, snap.generated_at], () => renderCurrentWorking(snap));
    memo("activity", [snap.tasks, snap.relays, state.window, snap.generated_at], () => renderActivity(snap));
    memo("usage", [snap.ninerouter && snap.ninerouter.llm_windows, state.window], () => renderUsageStrip(snap));
    memo("sources", [snap.sources], () => renderSources(snap));
    memo("usageChart", [snap.ninerouter && snap.ninerouter.timeseries, state.chartMetric, state.chartGran], () => renderUsageChart(snap));
    memo("workdone", [snap.work_done, state.window], () => renderWorkDone(snap));
    memo("quality", [snap.quality, snap.model_floor, snap.hub_auth, snap.pr_kpi, state.window], () => renderQuality(snap));
    memo("testbed", [snap.testbed], () => renderTestbed(snap));
    memo("ranking", [snap.model_ranking, snap.model_floor], () => renderModelRanking(snap));
    memo("models", [snap.ninerouter, state.modelSearch, state.modelSort, state.window], () => render9Router(snap));
    memo("relays", [snap.relays, state.relayFilter, state.relaySearch], () => renderRelays(snap));
    memo("prs", [snap.prs, state.prFilter, state.window], () => renderPRs(snap));
    memo("hives", [snap.hives, snap.hub_auth], () => renderHives(snap));
    memo("detailed", [snap.tasks, snap.prs, snap.github_comments, state.window, state.taskFilter, state.taskSearch, state.taskView, [...state.newTaskKeys].sort().join(",")], () => renderDetailedTasks(snap));
    if (activeKey && document.activeElement === document.body) {
      for (const cand of document.querySelectorAll(`[data-fkey="${CSS.escape(activeKey)}"]`)) {
        if (cand.getClientRects().length) { cand.focus(); break; }
      }
    }
  }

  function paletteItems() {
    const snap = state.snapshot;
    const items = [];
    const tabs = [["overview", "Overview"], ["fleet", "Fleet — relays & hives"], ["work", "Work — tasks & rollups"], ["effectiveness", "Effectiveness — run quality & model floor"], ["ranking", "Model Ranking — all hubs, effectiveness & cost"], ["prs", "PRs Progress"], ["models", "Models & Cost — 9Router usage"]];
    for (const [id, label] of tabs) items.push({ label, hint: "View", run: () => setTab(id) });
    items.push({ label: state.paused ? "Resume auto-refresh" : "Pause auto-refresh", hint: "Action", run: () => $("pause-btn").click() });
    items.push({ label: "Refresh now", hint: "Action", run: () => fetchSnapshot(true) });
    if (snap) {
      for (const r of snap.relays || []) items.push({ label: r.name, hint: `Relay · ${r.state_label}`, run: () => { setTab("fleet"); state.relaySearch = r.name; $("relay-search").value = r.name; renderAll(); } });
      for (const m of ((snap.ninerouter || {}).model_usage || [])) items.push({ label: m.id, hint: `Model · ${formatCompact(m.requests?.["24h"] ?? m.requests_24h ?? 0)} req 24h`, run: () => { setTab("models"); state.modelSearch = m.id; $("model-search").value = m.id; renderAll(); } });
      for (const pr of (((snap.prs || {}).items) || []).slice(0, 40)) items.push({ label: `${pr.ref} — ${pr.title}`, hint: `PR · ${pr.state}`, run: () => { setTab("prs"); if (pr.url) window.open(pr.url, "_blank", "noopener"); } });
    }
    const q = state.paletteQuery.trim().toLowerCase();
    return (q ? items.filter((i) => `${i.label} ${i.hint}`.toLowerCase().includes(q)) : items).slice(0, 14);
  }

  function renderPalette() {
    const list = $("palette-list");
    list.replaceChildren();
    const items = paletteItems();
    state.paletteItems = items;
    if (state.paletteIndex >= items.length) state.paletteIndex = Math.max(0, items.length - 1);
    $("palette-empty").hidden = items.length > 0;
    $("palette-input").setAttribute("aria-activedescendant", items.length ? `palette-opt-${state.paletteIndex}` : "");
    items.forEach((item, i) => {
      list.appendChild(el("div", {
        class: "palette-item", role: "option", id: `palette-opt-${i}`,
        "aria-selected": String(i === state.paletteIndex),
        onclick: () => runPaletteItem(i),
      },
        el("span", { class: "mono", style: "font-size:12px" }, item.label),
        el("span", { class: "meta-text" }, item.hint)));
    });
  }

  function runPaletteItem(i) {
    const item = (state.paletteItems || [])[i];
    const dlg = $("palette-dialog");
    if (dlg.open) dlg.close();
    if (item) item.run();
  }

  function openPalette() {
    state.paletteQuery = "";
    state.paletteIndex = 0;
    $("palette-input").value = "";
    renderPalette();
    const dlg = $("palette-dialog");
    if (typeof dlg.showModal === "function" && !dlg.open) dlg.showModal();
    $("palette-input").focus();
  }

  function startPollProgress() {
    clearInterval(state.pollProgressTimer);
    state.pollProgressTimer = setInterval(() => {
      const bar = $("poll-progress-bar");
      if (!bar) return;
      if (state.paused) { bar.style.width = "100%"; bar.style.opacity = "0.35"; return; }
      if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) { bar.style.width = state.lastFetchAt ? "100%" : "0%"; bar.style.opacity = "0.5"; return; }
      bar.style.opacity = "1";
      if (!state.lastFetchAt) { bar.style.width = "0%"; return; }
      const pct = Math.max(0, Math.min(100, 100 - ((Date.now() - state.lastFetchAt) / state.pollIntervalMs) * 100));
      bar.style.width = `${pct}%`;
    }, 250);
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
        state.lastFetchAt = Date.now();
        if (state.snapshot) renderKPIs(state.snapshot);
        return;
      }
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      state.etag = res.headers.get("ETag") || null;
      const prevGen = state.snapshot && state.snapshot.generated_at;
      state.snapshot = await res.json();
      state.lastFetchAt = Date.now();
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
        if (state.newTaskKeys.size) announce(`${state.newTaskKeys.size} new task${state.newTaskKeys.size === 1 ? "" : "s"} arrived`);
      }
      renderAll();
    } catch (err) {
      const msg = `Unable to refresh dashboard (${err.message}). Retrying automatically…`;
      if (errBanner.textContent !== msg) errBanner.textContent = msg;
      errBanner.hidden = false;
    }
  }

  function schedulePoll() {
    clearInterval(state.timerId);
    const ms = Math.max(5, (state.snapshot && state.snapshot.poll_interval_seconds) || 15) * 1000;
    state.pollIntervalMs = ms;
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
      announce("Repo digest copied as Markdown");
      setTimeout(() => { btn.textContent = "Copy Markdown"; }, 1800);
    } catch {
      btn.textContent = "Copy failed";
      announce("Copy failed");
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
  $("view-fleet-btn").addEventListener("click", () => setTab("fleet"));

  $("palette-btn").addEventListener("click", openPalette);
  $("palette-close").addEventListener("click", () => $("palette-dialog").close());
  $("palette-dialog").addEventListener("click", (e) => {
    if (e.target === e.currentTarget) e.currentTarget.close();
  });
  $("palette-input").addEventListener("input", (e) => {
    state.paletteQuery = e.target.value;
    state.paletteIndex = 0;
    renderPalette();
  });
  $("palette-input").addEventListener("keydown", (e) => {
    const n = (state.paletteItems || []).length;
    if (!n) return;
    if (e.key === "ArrowDown") { e.preventDefault(); state.paletteIndex = (state.paletteIndex + 1) % n; renderPalette(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); state.paletteIndex = (state.paletteIndex - 1 + n) % n; renderPalette(); }
    else if (e.key === "Enter") { e.preventDefault(); runPaletteItem(state.paletteIndex); }
  });
  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      openPalette();
    } else if (e.key === "/" && !/INPUT|TEXTAREA|SELECT|BUTTON/.test(document.activeElement.tagName) && !document.activeElement.isContentEditable) {
      const map = { fleet: "relay-search", work: "task-search", models: "model-search" };
      const target = map[state.tab] ? $(map[state.tab]) : null;
      e.preventDefault();
      if (target) target.focus(); else openPalette();
    }
  });
  $("model-search").addEventListener("input", (e) => {
    state.modelSearch = e.target.value;
    renderAll();
    const rows = $("nr-models-body").querySelectorAll("tr");
    const n = rows.length && rows[0].querySelector(".empty-cell") ? 0 : rows.length;
    announce(`${n} model${n === 1 ? "" : "s"} shown`, 300);
  });
  for (const attr of ["chart-metric", "chart-gran"]) {
    document.querySelectorAll(`[data-${attr}]`).forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(`[data-${attr}]`).forEach((b) => {
          const on = b === btn;
          b.classList.toggle("active", on);
          b.setAttribute("aria-pressed", String(on));
        });
        if (attr === "chart-metric") state.chartMetric = btn.dataset.chartMetric;
        else state.chartGran = btn.dataset.chartGran;
        renderAll();
      });
    });
  }
  const sortLabel = (key) => ({ req24: `Req ${state.window}`, tokens: `Tokens ${state.window}`, cost: `Cost ${state.window}` })[key];
  document.querySelectorAll("[data-sort]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const key = btn.dataset.sort;
      if (state.modelSort.key === key) state.modelSort.dir *= -1;
      else state.modelSort = { key, dir: -1 };
      document.querySelectorAll("[data-sort]").forEach((b) => {
        const on = b.dataset.sort === state.modelSort.key;
        b.textContent = `${sortLabel(b.dataset.sort)}${on ? (state.modelSort.dir > 0 ? " ↑" : " ↓") : ""}`;
        const th = b.closest("th");
        if (th) {
          if (on) th.setAttribute("aria-sort", state.modelSort.dir > 0 ? "ascending" : "descending");
          else th.removeAttribute("aria-sort");
        }
      });
      renderAll();
    });
  });
  startPollProgress();

  // Theme: auto (system) -> dark -> light, persisted. CSS handles pre-JS via
  // the prefers-color-scheme block; data-theme makes the choice explicit.
  const THEME_KEY = "hive-watch-theme";
  let themePref = "auto";
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (["auto", "dark", "light"].includes(saved)) themePref = saved;
  } catch { /* storage unavailable */ }
  function applyTheme(pref) {
    const root = document.documentElement;
    const resolved = pref === "auto"
      ? (window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark")
      : pref;
    root.dataset.theme = resolved;
    root.style.colorScheme = resolved;
    const btn = $("theme-btn");
    const label = { auto: "Theme: Auto", dark: "Theme: Dark", light: "Theme: Light" }[pref];
    btn.textContent = label;
    btn.setAttribute("aria-label", `${label}. Click to switch theme.`);
  }
  applyTheme(themePref);
  $("theme-btn").addEventListener("click", () => {
    themePref = themePref === "auto" ? "dark" : themePref === "dark" ? "light" : "auto";
    try { localStorage.setItem(THEME_KEY, themePref); } catch { /* storage unavailable */ }
    applyTheme(themePref);
  });
  window.matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => {
    if (themePref === "auto") applyTheme("auto");
  });

  const hashParams = new URLSearchParams(location.hash.slice(1));
  if (hashParams.get("window") && hashParams.get("window") in WINDOW_MS) setWindow(hashParams.get("window"));
  setTab(hashParams.get("tab") || "overview");

  fetchSnapshot(false).then(schedulePoll);
})();
