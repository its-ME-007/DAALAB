// CAPS parallel scheduling dashboard: worker table, job submission, live chunk Gantt.
(() => {
  const $ = (id) => document.getElementById(id);
  const COLORS = { equal: "#9ca3af", capacity_aware: "#3b82f6", dynamic: "#ef4444", dynamic_gss: "#f59e0b" };
  const LABELS = { equal: "Equal", capacity_aware: "Capacity-aware", dynamic: "Dynamic", dynamic_gss: "Classic GSS" };
  let workers = [];
  let selected = null;          // null = all healthy
  let currentJob = null;
  let pollTimer = null;
  let busy = false;

  const fmt = (x, d = 3) => (x === null || x === undefined || Number.isNaN(x)) ? "–" : Number(x).toPrecision(d);
  const fmtT = (s) => s === null || s === undefined ? "–" : (s < 1 ? (s * 1000).toFixed(1) + " ms" : s.toFixed(3) + " s");
  const fmtRate = (x) => {
    if (!x) return "–";
    const u = [["G", 1e9], ["M", 1e6], ["k", 1e3]].find(([, v]) => x >= v);
    return u ? (x / u[1]).toFixed(2) + u[0] + "/s" : x.toFixed(0) + "/s";
  };
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

  async function api(path, opts = {}) {
    const r = await fetch(path, { headers: { "content-type": "application/json" }, ...opts });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.detail ? JSON.stringify(body.detail) : r.statusText);
    return body;
  }

  // ---------------------------------------------------------------- workers
  async function loadWorkers() {
    try {
      workers = await api("/api/parallel/workers");
      $("conn").textContent = `${workers.filter((w) => w.is_healthy).length}/${workers.length} workers reachable`;
      renderWorkers();
    } catch (e) {
      $("conn").textContent = "scheduler unreachable";
    }
  }

  function renderWorkers() {
    const wl = $("workload").value;
    $("workers").innerHTML = workers.map((w) => {
      if (!w.worker_id) {
        return `<tr><td colspan="6"><span class="tag down">unreachable</span> ${esc(w.url)}</td></tr>`;
      }
      const model = (w.model || {})[wl] || {};
      const cal = (w.capacities || {})[wl];
      const chunkCapable = w.kernel_threads !== null && w.kernel_threads !== undefined;
      return `<tr>
        <td><b>${esc(w.worker_id)}</b><div class="note">${esc(w.url)}</div>
            ${w.throttle ? `<div class="throttle">⚠ ${esc(w.throttle)}</div>` : ""}</td>
        <td><span class="tag ${w.device}">${esc(w.device)}</span><div class="note">${esc(w.device_name || "")}</div>
            <div class="note">${chunkCapable ? w.kernel_threads + " kernel thread(s)" : "no chunk support"}${w.version ? " · " + esc(w.version) : ""}</div></td>
        <td class="num">${fmtRate(cal)}</td>
        <td class="num">${fmtRate(model.capacity)}<div class="note">${model.samples ? model.samples + " chunks" : "not yet used"}</div>
            ${model.bandwidth ? `<div class="note">${(model.bandwidth / 1e6).toFixed(0)} MB/s link</div>` : ""}</td>
        <td class="num">${model.latency !== undefined ? (model.latency * 1000).toFixed(1) + " ms" : "–"}</td>
        <td class="faults">
          <button data-w="${esc(w.worker_id)}" data-f='{"slowdown":4}'>slow ×4</button>
          <button data-w="${esc(w.worker_id)}" data-f='{"latency_ms":50}'>+50 ms</button>
          <button data-w="${esc(w.worker_id)}" data-f='{"down_for_s":15}'>down 15 s</button>
          <button data-w="${esc(w.worker_id)}" data-f='{"reset":true}'>reset</button>
        </td></tr>`;
    }).join("");
    document.querySelectorAll(".faults button").forEach((b) => b.onclick = async () => {
      try {
        await api(`/api/parallel/workers/${encodeURIComponent(b.dataset.w)}/fault`, { method: "POST", body: b.dataset.f });
        loadWorkers();
      } catch (e) { $("err").textContent = "Fault injection failed: " + e.message; }
    });

    const ids = workers.filter((w) => w.worker_id && w.kernel_threads !== null && w.kernel_threads !== undefined);
    if (selected === null) selected = new Set(ids.map((w) => w.worker_id));
    $("workerChecks").innerHTML = ids.map((w) => `<label class="chk"><input type="checkbox" value="${esc(w.worker_id)}"
        ${selected.has(w.worker_id) ? "checked" : ""}> ${esc(w.worker_id)} <span class="tag ${w.device}">${w.device}</span></label>`).join("")
      || '<span class="note">No chunk-capable workers. Start some with <code>python scripts/local_cluster.py up</code>.</span>';
    document.querySelectorAll("#workerChecks input").forEach((c) => c.onchange = () => {
      c.checked ? selected.add(c.value) : selected.delete(c.value);
    });
  }

  // ------------------------------------------------------------------ jobs
  function request(strategy) {
    const wl = $("workload").value;
    const n = Math.round(Number($("n").value));
    if (!Number.isFinite(n) || n <= 0) throw new Error("Size must be a positive number (e.g. 2e9 or 2048)");
    return { workload: wl, params: { n }, strategy, worker_ids: selected && selected.size ? [...selected] : null };
  }

  async function runJob(strategy) {
    const { job_id } = await api("/api/parallel-jobs", { method: "POST", body: JSON.stringify(request(strategy)) });
    return await follow(job_id);
  }

  let followSeq = 0;  // only the most recent follow() may render or stop polling

  function follow(jobId) {
    clearInterval(pollTimer);
    const mine = ++followSeq;
    return new Promise((resolve) => {
      let timer = null;
      const stop = (value) => { clearInterval(timer); resolve(value); };
      const tick = async () => {
        if (mine !== followSeq) return stop(null);  // superseded: never touch the newer job's timer
        try {
          const job = await api(`/api/parallel-jobs/${jobId}`);
          if (mine !== followSeq) return stop(null);  // a newer follow() started while we waited
          currentJob = job;
          renderJob(job);
          if (job.status !== "running" && job.status !== "pending") {
            stop(job);
            loadHistory();
            loadWorkers();
          }
        } catch (e) {
          if (mine === followSeq) {
            $("err").textContent = `Stopped following job ${jobId.slice(0, 8)}: ${e.message}`;
            console.error(e);
          }
          stop(null);
        }
      };
      timer = pollTimer = setInterval(tick, 150);
      tick();
    });
  }

  async function guarded(fn) {
    if (busy) return;
    busy = true; $("run").disabled = $("compare").disabled = true; $("err").textContent = "";
    try { await fn(); } catch (e) { $("err").textContent = e.message; }
    busy = false; $("run").disabled = $("compare").disabled = false;
  }

  // ----------------------------------------------------------------- gantt
  function renderJob(job) {
    const color = COLORS[job.strategy] || "#3b82f6";
    const sizeLabel = job.workload === "matmul" ? `n=${job.params.n}` : `N=${Number(job.params.n).toExponential(1)}`;
    $("jobTitle").textContent = `Chunk timeline: ${LABELS[job.strategy] || job.strategy}, ${job.workload} ${sizeLabel}: ${job.status}`;
    $("legend").innerHTML = `<span><i style="background:${color}"></i>chunk done</span>
      <span><i style="background:${color};opacity:.45"></i>running</span><span><i style="background:#4b5563"></i>failed</span>
      <span><i style="background:#fff;opacity:.85"></i>retry/requeue</span>`;

    const svg = $("gantt");
    const W = svg.clientWidth || 800;
    const ids = job.workers.map((w) => w.worker_id);
    const rowH = 30, left = 90, top = 8, axisH = 24;
    const H = top + ids.length * rowH + axisH;
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.setAttribute("height", H);
    const now = job.elapsed_s || 0;
    const tMax = Math.max(now, ...job.events.map((e) => e.t_done || e.t_dispatch || 0), 1e-3) * 1.04;
    const x = (t) => left + (t / tMax) * (W - left - 10);
    let out = "";
    ids.forEach((id, i) => {
      const w = job.workers[i];
      out += `<text x="4" y="${top + i * rowH + 19}" fill="#e4e4e7" font-size="12">${esc(id)}</text>`;
      out += `<line x1="${left}" x2="${W - 10}" y1="${top + i * rowH + rowH - 2}" y2="${top + i * rowH + rowH - 2}" stroke="rgba(255,255,255,.06)"/>`;
      if (w.failed) out += `<text x="${W - 60}" y="${top + i * rowH + 19}" fill="#ef4444" font-size="11">failed</text>`;
    });
    for (const e of job.events) {
      const i = ids.indexOf(e.worker_id);
      if (i < 0) continue;
      const t1 = e.t_done ?? now;
      const x0 = x(e.t_dispatch), x1 = Math.max(x(t1), x0 + 1.5);
      const fill = e.status === "failed" ? "#4b5563" : color;
      const op = e.status === "running" ? 0.45 : 1;
      const title = `chunk ${e.chunk_id}: ${e.units} units @ ${e.start_unit}\n${e.status}` +
        (e.rtt_ms ? `\nRTT ${e.rtt_ms.toFixed(1)} ms, compute ${(e.compute_ms || 0).toFixed(1)} ms, comm ${(e.comm_ms || 0).toFixed(1)} ms` : "") +
        (e.reason ? `\n${e.reason}` : "") + (e.error ? `\n${e.error}` : "");
      out += `<rect x="${x0}" y="${top + i * rowH + 4}" width="${x1 - x0}" height="${rowH - 10}" rx="3" fill="${fill}"
               fill-opacity="${op}" stroke="${e.attempt > 1 ? "#fff" : "rgba(0,0,0,.5)"}" stroke-width="${e.attempt > 1 ? 1.5 : 0.6}">
               <title>${esc(title)}</title></rect>`;
      if (x1 - x0 > 34) out += `<text x="${x0 + 4}" y="${top + i * rowH + 19}" font-size="10" fill="#fff" pointer-events="none">${e.units}</text>`;
    }
    const ticks = 6;
    for (let k = 0; k <= ticks; k++) {
      const t = (tMax * k) / ticks;
      const xx = x(t);
      out += `<line x1="${xx}" x2="${xx}" y1="${top}" y2="${H - axisH + 4}" stroke="rgba(255,255,255,.08)"/>`;
      out += `<text x="${xx}" y="${H - 6}" fill="#9ca3af" font-size="10" text-anchor="middle">${fmtT(t)}</text>`;
    }
    if (job.status === "running") out += `<line x1="${x(now)}" x2="${x(now)}" y1="${top}" y2="${H - axisH}" stroke="#8b5cf6" stroke-width="1.5"/>`;
    svg.innerHTML = out;

    const p = job.plan || {};
    const parts = [];
    if (p.sizes) parts.push("Static plan (units): " + Object.entries(p.sizes).map(([k, v]) => `${k}=${v}`).join(", "));
    if (p.t_star_s !== undefined) parts.push(`T* = ${fmtT(p.t_star_s)}`);
    if (p.predicted_makespan_s !== undefined) parts.push(`predicted makespan ${fmtT(p.predicted_makespan_s)}`);
    if (p.uplink_bound_s) parts.push(`shared-uplink bound ${fmtT(p.uplink_bound_s)} (${p.uplink_mb_s.toFixed(0)} MB/s)`);
    if (p.dropped && p.dropped.length) parts.push(`dropped by water-filling: ${p.dropped.join(", ")}`);
    if (p.weighted !== undefined) parts.push(`dynamic, ${p.weighted ? "capacity-weighted" : "classic"} share, min chunk = C·${p.min_chunk_factor}·L`);
    parts.push(`${job.units_done}/${job.total_units} units done`);
    $("planNote").textContent = parts.join(" · ");
    renderMetrics(job);
  }

  function renderMetrics(job) {
    const m = job.metrics || {}, r = job.result || {};
    const cells = [];
    if (job.error) cells.push(["Error", `<span class="bad">${esc(job.error)}</span>`]);
    if (job.workload === "monte_carlo" && r.pi_estimate !== undefined) {
      cells.push(["π estimate", r.pi_estimate.toFixed(8)], ["|error| / σ", fmt(r.z_score, 3)]);
    }
    if (job.workload === "matmul" && r.freivalds_rel_error !== undefined) {
      cells.push(["Freivalds rel. error", fmt(r.freivalds_rel_error, 3)], ["Rows covered", `${r.rows_covered}/${r.n}`]);
    }
    if (r.correct !== undefined) cells.push(["Correct", r.correct ? '<span class="ok">yes</span>' : '<span class="bad">no</span>']);
    if (m.t_par_s !== undefined) {
      const err = m.prediction_error;
      cells.push(["Total time", fmtT(m.t_par_s)],
        ["Predicted (model)", m.predicted_s !== undefined && m.predicted_s !== null ? `${fmtT(m.predicted_s)} <span class="note">vs ${fmtT(m.exec_s)} run</span>` : "–"],
        ["Prediction error", err === null || err === undefined ? "–" :
          `<span class="${Math.abs(err) <= 0.25 ? "ok" : "bad"}">${(err * 100).toFixed(1)}%</span>`],
        ["Throughput", fmtRate(m.throughput_ops_s)],
        ["Load imbalance λ", fmt(m.load_imbalance, 3)], ["Utilisation", (100 * m.utilisation).toFixed(1) + "%"],
        ["Capacity-norm. eff. E_h", (100 * m.heterogeneous_efficiency).toFixed(1) + "%"],
        ["Chunks (failed/retried)", `${m.chunks} (${m.failed_chunks}/${m.retried_chunks})`],
        ["Workers used", `${m.workers_used}/${m.workers_available}`],
        ["Scheduling overhead", fmtT(m.scheduling_overhead_s)], ["Comm. overhead (Σ)", fmtT(m.communication_overhead_s)]);
    }
    $("metrics").innerHTML = cells.map(([k, v]) => `<div class="metric"><div class="k">${k}</div><div class="v">${v}</div></div>`).join("")
      || '<div class="note">running…</div>';
  }

  // --------------------------------------------------------------- history
  async function loadHistory() {
    try {
      const jobs = await api("/api/parallel-jobs");
      $("history").innerHTML = jobs.slice(0, 25).map((j) => `<tr data-id="${j.job_id}">
        <td><i style="display:inline-block;width:9px;height:9px;border-radius:2px;background:${COLORS[j.strategy]}"></i> ${LABELS[j.strategy] || j.strategy}</td>
        <td>${j.workload === "matmul" ? "mm " + j.params.n : Number(j.params.n).toExponential(0)}</td>
        <td class="num">${fmtT(j.metrics && j.metrics.t_par_s)}</td>
        <td>${j.status === "completed" ? '<span class="ok">✓</span>' : `<span class="bad">${esc(j.status)}</span>`}</td></tr>`).join("");
      document.querySelectorAll("#history tr").forEach((tr) => tr.onclick = () => follow(tr.dataset.id));
      if (!currentJob && jobs.length) follow(jobs[0].job_id);  // show the latest job on first load
    } catch (e) { /* scheduler offline */ }
  }

  // ----------------------------------------------------------------- wiring
  $("run").onclick = () => guarded(() => runJob($("strategy").value));
  $("compare").onclick = () => guarded(async () => {
    for (const s of ["equal", "capacity_aware", "dynamic"]) await runJob(s);
  });
  $("workload").onchange = () => {
    $("n").value = $("workload").value === "matmul" ? "2048" : "2e9";
    renderWorkers();
  };
  $("register").onclick = () => guarded(async () => {
    const r = await api("/api/workers/register", { method: "POST", body: JSON.stringify({ url: $("regUrl").value.trim() }) });
    if (!r.reachable) $("err").textContent = `Registered ${r.registered}, but it is not reachable yet.`;
    selected = null;
    await loadWorkers();
  });
  $("resetModels").onclick = () => guarded(async () => { await api("/api/parallel/models/reset", { method: "POST" }); await loadWorkers(); });
  window.addEventListener("resize", () => currentJob && renderJob(currentJob));

  loadWorkers();
  loadHistory();
  setInterval(() => { if (!busy) loadWorkers(); }, 5000);
})();
