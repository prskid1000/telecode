(function () {
  "use strict";

  let _tensors = [];
  let _selected = null;

  const $ = (id) => document.getElementById(id);

  async function api(method, url, body) {
    const opts = { method, headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const r = await fetch(url, opts);
    const data = await r.json().catch(() => ({}));
    if (!r.ok && !data.error) data.error = `HTTP ${r.status}`;
    return { ok: r.ok, data };
  }

  // Tabs
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("active");
      $("tab-" + btn.dataset.tab).classList.add("active");
    });
  });

  async function refreshStatus() {
    const { ok, data } = await api("GET", "/api/lab/status");
    if (!ok) return;
    $("pill-model").textContent = "model: " + (data.active_model || "idle");
    $("pill-lw").textContent = "live-weights: " + (data.live_weights_enabled ? "ON" : "OFF");
    $("pill-lw").className = "pill " + (data.live_weights_enabled ? "ok" : "warn");
    $("pill-rt").textContent = "routing-trace: " + (data.routing_trace_enabled ? "ON" : "OFF");
    $("pill-rt").className = "pill " + (data.routing_trace_enabled ? "ok" : "warn");
    if (!$("scan-path").value && data.active_model) $("scan-path").value = data.active_model;
  }

  function renderTensorList() {
    const q = ($("tensor-filter").value || "").toLowerCase();
    const list = $("tensor-list");
    list.innerHTML = "";
    const filtered = _tensors.filter((t) => !q || String(t.name).toLowerCase().includes(q));
    for (const t of filtered.slice(0, 400)) {
      const div = document.createElement("div");
      div.className = "tensor-item" + (_selected === t.name ? " selected" : "");
      div.innerHTML = `<span>${t.name}</span><span class="tensor-meta">${t.type || ""} [${(t.ne || []).join("x")}]</span>`;
      div.onclick = () => selectTensor(t.name);
      list.appendChild(div);
    }
  }

  async function refreshTensors() {
    const { ok, data } = await api("GET", "/api/lab/weights/tensors");
    if (!ok) {
      $("tensor-list").innerHTML = `<div class="tensor-item">${data.error || "Server not live / --live-weights off"}</div>`;
      return;
    }
    _tensors = data.tensors || [];
    renderTensorList();
  }

  function drawHeatmap(vals) {
    const cv = $("weight-canvas");
    const ctx = cv.getContext("2d");
    ctx.clearRect(0, 0, cv.width, cv.height);
    if (!vals || !vals.length) return;
    const maxAbs = Math.max(1e-6, ...vals.map((v) => Math.abs(v)));
    const cols = Math.min(vals.length, 128);
    const w = cv.width / cols;
    const mid = cv.height / 2;
    for (let i = 0; i < cols; i++) {
      const v = vals[i];
      const norm = v / maxAbs;
      const h = Math.abs(norm) * (cv.height * 0.44);
      ctx.fillStyle = v >= 0 ? "rgba(127, 200, 192, 0.85)" : "rgba(220, 144, 137, 0.85)";
      ctx.fillRect(i * w, v >= 0 ? mid - h : mid, Math.max(1, w - 1), Math.max(1, h));
    }
  }

  async function selectTensor(name) {
    _selected = name;
    $("sel-tensor-title").textContent = name;
    renderTensorList();
    const blk = Number($("ed-block").value || 0);
    const [stRes, rdRes] = await Promise.all([
      api("GET", `/api/lab/weights/stats?t=${encodeURIComponent(name)}&block=${blk}`),
      api("GET", `/api/lab/weights/read?t=${encodeURIComponent(name)}&block=${blk}&row=${Number($("ed-row").value || 0)}&col=0&n=128`),
    ]);
    if (stRes.ok && stRes.data) {
      const s = stRes.data;
      const cards = [
        ["DType", s.type || "—"],
        ["L2 Norm", Number(s.norm || 0).toFixed(4)],
        ["Std Dev", Number(s.std ?? s.std_dev ?? 0).toFixed(5)],
        ["Min / Max", `${Number(s.min ?? 0).toFixed(3)} / ${Number(s.max ?? 0).toFixed(3)}`],
        ["Super Weight Risk", s.super_weight_risk ? "HIGH" : "LOW"],
      ];
      $("tensor-metrics").innerHTML = cards.map(([k, v]) => `<div class="metric"><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");
    }
    if (rdRes.ok && Array.isArray(rdRes.data.values)) drawHeatmap(rdRes.data.values);
  }

  function buildEditSpec() {
    const spec = {
      t: _selected,
      op: $("ed-op").value,
      scope: $("ed-scope").value,
      row: Number($("ed-row").value || 0),
      block: Number($("ed-block").value || 0),
      col: Number($("ed-col").value || 0),
      value: Number($("ed-value").value || 0),
      seed: Number($("ed-seed").value || 42),
      hypothesis: $("ed-hyp").value || "",
    };
    const extraRaw = ($("ed-nullspace")?.value || "").trim();
    if (extraRaw) {
      try {
        const parsed = JSON.parse(extraRaw);
        if (Array.isArray(parsed)) spec.nullspace_basis = parsed;
        else if (parsed && typeof parsed === "object") {
          if (Array.isArray(parsed.vector_vals)) spec.vector_vals = parsed.vector_vals;
          if (Array.isArray(parsed.nullspace_basis)) spec.nullspace_basis = parsed.nullspace_basis;
          if (typeof parsed.vector_mode === "string") spec.vector_mode = parsed.vector_mode;
        }
      } catch (_) {}
    }
    return spec;
  }

  async function refreshTimeline() {
    const { ok, data } = await api("GET", "/api/lab/weights/timeline");
    if (ok) $("edit-journal").textContent = JSON.stringify(data, null, 2);
  }

  $("tensor-filter").addEventListener("input", renderTensorList);
  $("btn-refresh-tensors").onclick = refreshTensors;
  $("btn-read-slice").onclick = () => _selected && selectTensor(_selected);

  $("btn-apply-edit").onclick = async () => {
    if (!_selected) return;
    const { data } = await api("POST", "/api/lab/weights/edit", buildEditSpec());
    $("edit-journal").textContent = JSON.stringify(data, null, 2);
    await selectTensor(_selected);
    await refreshTimeline();
  };

  let _extractedDir = null;
  $("btn-extract-dir").onclick = async () => {
    const pos = ($("dir-pos").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const neg = ($("dir-neg").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const layer = Number($("dir-layer").value ?? -1);
    const { data } = await api("POST", "/api/lab/weights/activations", {
      prompts_pos: pos,
      prompts_neg: neg,
      layer,
    });
    if (data.layers) {
      const keys = Object.keys(data.layers);
      const pick = data.layers[String(layer)] || (keys.length ? data.layers[keys[0]] : null);
      if (Array.isArray(pick)) {
        _extractedDir = pick;
        $("ed-nullspace").value = JSON.stringify({ vector_vals: pick.slice(0, pick.length) });
      }
    }
    $("edit-journal").textContent = JSON.stringify({ extracted_layers: Object.keys(data.layers || {}), n_embd: data.n_embd }, null, 2);
  };

  $("btn-ablate-batch").onclick = async () => {
    const dir = _extractedDir || (() => {
      try { return JSON.parse($("ed-nullspace").value || "{}").vector_vals || null; } catch (_) { return null; }
    })();
    if (!Array.isArray(dir) || !dir.length) {
      $("edit-journal").textContent = "Extract or supply vector_vals direction first.";
      return;
    }
    const { data } = await api("POST", "/api/lab/weights/ablate-batch", {
      pattern: $("ab-pattern").value,
      alpha: Number($("ab-alpha").value || 1.0),
      preserve_norm: Boolean($("ab-preserve").checked),
      direction: dir,
      hypothesis: $("ed-hyp").value || "batch rank-1 projection",
    });
    $("edit-journal").textContent = JSON.stringify(data, null, 2);
    if (_selected) await selectTensor(_selected);
    await refreshTimeline();
  };

  $("btn-load-preset").onclick = async () => {
    const { ok, data } = await api("GET", "/api/lab/weights/ablate-presets");
    if (ok && data.presets && data.presets.refusal_direction) {
      $("dir-pos").value = data.presets.refusal_direction.pos.join("\n");
      $("dir-neg").value = data.presets.refusal_direction.neg.join("\n");
      $("dir-layer").value = "-1";
    }
  };

  $("btn-ablate-pipeline").onclick = async () => {
    const pos = ($("dir-pos").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const neg = ($("dir-neg").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const { data } = await api("POST", "/api/lab/weights/ablate-pipeline", {
      prompts_pos: pos,
      prompts_neg: neg,
      preset: (!pos.length || !neg.length) ? "refusal_direction" : "",
      layer: Number($("dir-layer").value ?? -1),
      pattern: $("ab-pattern").value,
      alpha: Number($("ab-alpha").value || 1.0),
      preserve_norm: Boolean($("ab-preserve").checked),
      hypothesis: $("ed-hyp").value || "one-click contrast orthogonalization",
    });
    $("edit-journal").textContent = JSON.stringify(data, null, 2);
    await refreshTimeline();
  };

  $("btn-undo").onclick = async () => {
    await api("POST", "/api/lab/weights/undo", {});
    if (_selected) await selectTensor(_selected);
    await refreshTimeline();
  };

  $("btn-restore").onclick = async () => {
    await api("POST", "/api/lab/weights/restore", {});
    if (_selected) await selectTensor(_selected);
    await refreshTimeline();
  };

  $("btn-export-gguf").onclick = async () => {
    if (!_selected) return;
    const { data } = await api("POST", "/api/lab/weights/export", { t: _selected });
    $("edit-journal").textContent = JSON.stringify(data, null, 2);
  };

  $("btn-run-damage").onclick = async () => {
    if (!_selected) return;
    const spec = buildEditSpec();
    const ctrlName = ($("dm-ctrl-tensor").value || "").trim();
    const payload = {
      edit: spec,
      seed: Number($("dm-seed").value || 42),
      control_edit: ctrlName ? { ...spec, t: ctrlName } : null,
    };
    $("damage-summary").innerHTML = `<div class="metric"><div class="k">Status</div><div class="v">Running paired probe…</div></div>`;
    const { data } = await api("POST", "/api/lab/damage-map/run", payload);
    const s = data.summary || {};
    $("damage-summary").innerHTML = [
      ["Verdict", s.verdict || data.error || "—"],
      ["Before Acc", ((s.accuracy_before || 0) * 100).toFixed(1) + "%"],
      ["After Acc", ((s.accuracy_after || 0) * 100).toFixed(1) + "%"],
      ["McNemar p", s.mcnemar_p ?? "—"],
      ["Gain / Loss", `+${s.discordant_gain_n01 || 0} / -${s.discordant_loss_n10 || 0}`],
    ].map(([k, v]) => `<div class="metric"><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");

    const tbody = $("damage-table").querySelector("tbody");
    tbody.innerHTML = (data.rows || []).map((r) => `
      <tr>
        <td>${r.id}</td>
        <td>${r.before_ok ? "PASS" : "FAIL"}</td>
        <td>${r.after_ok ? "PASS" : "FAIL"}</td>
        <td>${String(r.before_out || "").replace(/</g, "&lt;")}</td>
        <td>${String(r.after_out || "").replace(/</g, "&lt;")}</td>
      </tr>`).join("");
  };

  $("btn-layer-mask").onclick = async () => {
    const { data } = await api("POST", "/api/lab/weights/layer-mask", {
      start: Number($("mask-start").value || 0),
      end: Number($("mask-end").value || 0),
    });
    $("routing-box").textContent = JSON.stringify(data, null, 2);
  };

  $("btn-refresh-routing").onclick = async () => {
    const { data } = await api("GET", "/api/lab/routing");
    $("routing-box").textContent = JSON.stringify(data, null, 2);
  };

  $("btn-scan-gguf").onclick = async () => {
    const val = ($("scan-path").value || "").trim();
    const body = val.toLowerCase().endsWith(".gguf") ? { path: val } : { model: val };
    $("scan-box").textContent = "Scanning…";
    const { data } = await api("POST", "/api/lab/gguf/scan", body);
    $("scan-box").textContent = JSON.stringify(data, null, 2);
  };

  async function refreshKv() {
    const { ok, data } = await api("GET", "/api/telemetry/kv");
    if (!ok) return;
    const kv = data.kv || {};
    $("kv-metrics").innerHTML = [
      ["Requests", kv.requests || 0],
      ["Cache Hit Rate", (kv.cache_hit_rate_pct || 0) + "%"],
      ["Recompute Share", (kv.recompute_share_pct || 0) + "%"],
      ["Cold Evictions", kv.cold_eviction_recomputes || 0],
    ].map(([k, v]) => `<div class="metric"><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");

    const tb = $("kv-buckets").querySelector("tbody");
    tb.innerHTML = Object.entries(kv.buckets || {}).map(([k, b]) =>
      `<tr><td>${k}</td><td>${b.count}</td><td>${b.hit_rate_pct}%</td><td>${b.avg_ttft_ms}</td></tr>`
    ).join("");
    $("kv-capacity-box").textContent = JSON.stringify({ capacity_estimate: data.capacity_estimate, valkey: data.valkey }, null, 2);
  }
  $("btn-refresh-kv").onclick = refreshKv;

  $("btn-evolve-load").onclick = async () => {
    const t = ($("ev-target").value || "").trim();
    const url = t ? `/api/lab/evolve/archive?target=${encodeURIComponent(t)}` : "/api/lab/evolve/archive";
    const { data } = await api("GET", url);
    $("evolve-box").textContent = JSON.stringify(data, null, 2);
  };

  $("btn-evolve-run").onclick = async () => {
    const t = ($("ev-target").value || "").trim();
    if (!t) return;
    $("evolve-box").textContent = "Running paired parent vs candidate verifiable replay…";
    const { data } = await api("POST", "/api/lab/evolve/propose", {
      target: t,
      kind: $("ev-kind").value,
      candidate_text: $("ev-candidate").value,
      note: $("ev-note").value,
      auto_promote: true,
    });
    $("evolve-box").textContent = JSON.stringify(data, null, 2);
  };

  $("btn-evolve-rollback").onclick = async () => {
    const t = ($("ev-target").value || "").trim();
    const nid = ($("ev-rollback-id").value || "").trim();
    if (!t || !nid) return;
    const { data } = await api("POST", "/api/lab/evolve/rollback", { target: t, node_id: nid });
    $("evolve-box").textContent = JSON.stringify(data, null, 2);
  };

  refreshStatus();
  refreshTensors();
  refreshTimeline();
  refreshKv();
})();
