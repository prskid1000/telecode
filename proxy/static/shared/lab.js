(function () {
  "use strict";

  let _tensors = [];
  let _editedNames = new Set();
  let _selected = null;
  let _catFilter = "all";
  let _layerFilter = null;
  let _maskSpan = { start: 0, end: 0 };
  let _lastValues = [];
  let _extractedDir = null;
  let _loraAdapters = [];
  let _catalog = { adapters: [], control_vectors: [], patched_ggufs: [], stacks: {}, models: {} };
  let _placementMode = "ram";
  let _serverAlive = false;
  let _activeView = "studio";
  let _activeDock = "tweaks";
  let _lastPatchedPath = "";
  let _estTimer = null;

  const $ = (id) => document.getElementById(id);

  function toast(msg, kind = "ok") {
    const box = $("studio-toasts");
    if (!box) return;
    const d = document.createElement("div");
    d.className = "toast " + kind;
    d.textContent = msg;
    box.appendChild(d);
    setTimeout(() => d.remove(), 3400);
  }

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

  // Theme toggle synchronized with TeleDesign ("td:theme")
  function syncThemeBtn() {
    const cur = document.documentElement.dataset.theme || "dark";
    if ($("btn-theme")) $("btn-theme").textContent = cur === "dark" ? "Light" : "Dark";
  }
  $("btn-theme")?.addEventListener("click", () => {
    const next = (document.documentElement.dataset.theme || "dark") === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem("td:theme", JSON.stringify(next)); } catch (_) {}
    syncThemeBtn();
    drawHeatmap(_lastValues);
  });
  syncThemeBtn();

  // Studio Stage Switcher
  document.querySelectorAll("#stage-mode-seg button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#stage-mode-seg button").forEach((b) => b.classList.remove("on"));
      document.querySelectorAll(".view-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("on");
      _activeView = btn.dataset.view || "studio";
      $("view-" + _activeView)?.classList.add("active");
      scheduleEstimate();
    });
  });

  // Right Studio Dock Switcher
  document.querySelectorAll("#dock-tab-seg button").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#dock-tab-seg button").forEach((b) => b.classList.remove("on"));
      document.querySelectorAll(".dock-panel").forEach((p) => p.classList.remove("active"));
      btn.classList.add("on");
      _activeDock = btn.dataset.dock || "tweaks";
      $("dock-" + _activeDock)?.classList.add("active");
      scheduleEstimate();
    });
  });

  // Category Chips
  document.querySelectorAll("#cat-chips .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      document.querySelectorAll("#cat-chips .chip").forEach((c) => c.classList.remove("on"));
      chip.classList.add("on");
      _catFilter = chip.dataset.cat || "all";
      renderTensorList();
    });
  });

  // Bidirectional Slider <-> Numeric Input binding for Tweaks
  const edVal = $("ed-value");
  const edSlider = $("ed-slider");
  edSlider?.addEventListener("input", () => {
    edVal.value = edSlider.value;
    $("lbl-val").textContent = Number(edSlider.value).toFixed(2);
  });
  edVal?.addEventListener("input", () => {
    const v = Number(edVal.value);
    if (!Number.isNaN(v)) {
      edSlider.value = String(Math.max(-2, Math.min(2, v)));
      $("lbl-val").textContent = v.toFixed(2);
    }
  });
  $("ab-alpha")?.addEventListener("input", (e) => {
    $("lbl-ab-alpha").textContent = Number(e.target.value).toFixed(2);
  });
  $("off-alpha")?.addEventListener("input", (e) => {
    $("off-alpha-val").textContent = Number(e.target.value).toFixed(2);
  });

  function extractLayerId(name) {
    const m = /blk\.(\d+)\./.exec(String(name || ""));
    return m ? Number(m[1]) : -1;
  }

  function renderLayerStrip() {
    const strip = $("layer-strip");
    if (!strip) return;
    let maxL = 31;
    const editedLayers = new Set();
    for (const t of _tensors) {
      const lid = extractLayerId(t.name);
      if (lid > maxL) maxL = lid;
      if (_editedNames.has(t.name) && lid >= 0) editedLayers.add(lid);
    }
    const items = [];
    for (let i = 0; i <= maxL; i++) {
      const masked = _maskSpan.end > _maskSpan.start && i >= _maskSpan.start && i < _maskSpan.end;
      const cls = [
        "layer-node",
        _layerFilter === i ? "active" : "",
        editedLayers.has(i) ? "edited" : "",
        masked ? "masked" : "",
      ].filter(Boolean).join(" ");
      items.push(`<button class="${cls}" data-layer="${i}">L${i}</button>`);
    }
    strip.innerHTML = items.join("");
    strip.querySelectorAll(".layer-node").forEach((b) => {
      b.onclick = () => {
        const lid = Number(b.dataset.layer);
        _layerFilter = _layerFilter === lid ? null : lid;
        renderLayerStrip();
        renderTensorList();
      };
    });
  }

  function matchesCategory(name) {
    if (_catFilter === "all") return true;
    const s = String(name).toLowerCase();
    if (_catFilter === "attn") return s.includes("attn") || s.includes("q_proj") || s.includes("k_proj") || s.includes("v_proj");
    if (_catFilter === "ffn") return s.includes("ffn") || s.includes("exps") || s.includes("mlp");
    if (_catFilter === "ssm") return s.includes("ssm");
    if (_catFilter === "edited") return _editedNames.has(name);
    return true;
  }

  function renderTensorList() {
    const q = ($("tensor-filter").value || "").toLowerCase();
    const list = $("tensor-list");
    list.innerHTML = "";
    const filtered = _tensors.filter((t) => {
      if (q && !String(t.name).toLowerCase().includes(q)) return false;
      if (!matchesCategory(t.name)) return false;
      if (_layerFilter !== null && extractLayerId(t.name) !== _layerFilter) return false;
      return true;
    });
    if (!filtered.length) {
      const msg = !_serverAlive
        ? "No model loaded yet.<br/>Pick <b>RAM (CPU)</b>, <b>VRAM (GPU)</b>, or <b>VRAM + RAM</b> above and click <b>Load for TeleLab</b>, or use GGUF Patcher."
        : "No matching tensors loaded.<br/>Check --live-weights or switch to GGUF Patcher for zero-GPU edits.";
      list.innerHTML = `<div class="muted mono" style="padding:14px;text-align:center;line-height:1.5">${msg}</div>`;
      return;
    }
    for (const t of filtered.slice(0, 450)) {
      const div = document.createElement("div");
      const edited = _editedNames.has(t.name) || Boolean(t.edited);
      div.className = "tensor-item" + (_selected === t.name ? " selected" : "");
      div.innerHTML = `
        <div class="tensor-top">
          <span class="tensor-name">${t.name}</span>
          ${edited ? '<span class="dot-edited" title="Modified live"></span>' : ""}
        </div>
        <div class="tensor-meta">
          <span>${t.type || "—"}</span>
          <span>[${(t.ne || []).join("×")}]</span>
        </div>`;
      div.onclick = () => selectTensor(t.name);
      list.appendChild(div);
    }
  }

  $("btn-clear-layer").onclick = () => {
    _layerFilter = null;
    renderLayerStrip();
    renderTensorList();
  };

  function setPlacementBtn(mode) {
    _placementMode = mode || "ram";
    document.querySelectorAll("#placement-seg button").forEach((b) => {
      b.classList.toggle("on", b.dataset.mode === _placementMode);
    });
    $("runtime-vram-budget")?.classList.toggle("hidden", _placementMode !== "vram_ram");
    if ($("runtime-hint")) {
      const hints = {
        ram: "RAM runs strictly in system memory (--device none, -ngl 0, --no-kv-offload: 0 MiB VRAM).",
        vram: "VRAM offloads all model layers and KV cache to the GPU (-ngl 999).",
        vram_ram: "VRAM + RAM splits layers between GPU VRAM and system RAM (--fit on or custom MiB cap).",
      };
      $("runtime-hint").textContent = hints[_placementMode] || "";
    }
  }

  function currentEstimateOp() {
    if (_activeView === "patcher") {
      const f = $("off-format")?.value;
      return f === "lora" ? "offline_lora" : (f === "cvec" ? "offline_cvec" : "offline_ablate");
    }
    if (_activeView === "damage") return "damage";
    if (_activeView === "studio") {
      if (_activeDock === "ablate") {
        if (!$("ab-export-lora")?.checked) return "ablate";
        const f = $("ab-export-fmt")?.value || "lora";
        return f === "cvec" ? "export_cvec" : (f === "lora" ? "export_lora" : "export");
      }
      if (_activeDock === "restore") return "export";
      if (_activeDock === "tweaks") return "tweak";
    }
    return "load";
  }

  function fmtMib(mib) {
    const n = Number(mib || 0);
    if (n >= 1024) return (n / 1024).toFixed(1) + " GiB";
    return Math.round(n) + " MiB";
  }

  function scheduleEstimate() {
    clearTimeout(_estTimer);
    _estTimer = setTimeout(refreshEstimate, 120);
  }

  async function refreshEstimate() {
    const model = ($("runtime-model")?.value || "").trim();
    const stackId = ($("runtime-stack")?.value || "").trim();
    const customPath = ($("runtime-custom-gguf")?.value || "").trim();
    const loraPath = ($("runtime-lora-path")?.value || "").trim();
    const budget = ($("runtime-vram-budget")?.value || "").trim();
    const lean = Boolean($("runtime-lean")?.checked);
    if (!model && !customPath) return;
    const op = currentEstimateOp();
    const qs = new URLSearchParams({
      mode: _placementMode,
      op,
      lean: lean ? "1" : "0",
      ...(model ? { model } : {}),
      ...(stackId ? { telelab_stack: stackId } : {}),
      ...(customPath ? { path: customPath } : {}),
      lora: loraPath,
      ...(budget && _placementMode === "vram_ram" ? { vram_budget_mib: budget } : {}),
    });
    const { ok, data } = await api("GET", "/api/lab/estimate?" + qs.toString());
    if (!ok || !data.success) {
      if ($("mem-pill-ram")) $("mem-pill-ram").textContent = "RAM est: " + (data.error || "n/a");
      return;
    }
    const freeRam = data.free_ram_mib != null ? ` / Free ${fmtMib(data.free_ram_mib)}` : "";
    const freeVram = data.free_vram_mib != null ? ` / Free ${fmtMib(data.free_vram_mib)}` : "";
    if ($("mem-pill-ram")) {
      $("mem-pill-ram").textContent = `RAM: ${fmtMib(data.ram_mib)}${freeRam}`;
      $("mem-pill-ram").className = "pill " + (data.fits_ram ? "ok" : "err");
    }
    if ($("mem-pill-vram")) {
      $("mem-pill-vram").textContent = `VRAM: ${fmtMib(data.vram_mib)}${data.vram_mib ? freeVram : " (GPU untouched)"}`;
      $("mem-pill-vram").className = "pill " + (data.fits_vram ? (data.vram_mib === 0 ? "accent" : "ok") : "err");
    }
    if ($("mem-pill-op")) {
      const shards = data.shards > 1 ? ` · ${data.shards} shards` : "";
      const sState = data.recurrent_s_mib ? ` (incl ${fmtMib(data.recurrent_s_mib)} S-state)` : "";
      $("mem-pill-op").textContent = `Op (${op}): +${fmtMib(data.op_extra_ram_mib)} · KV ${fmtMib(data.kv_mib)}${sState}${shards}`;
    }
    if ($("mem-pill-disk")) {
      $("mem-pill-disk").textContent = data.disk_mib ? `Disk write: ${fmtMib(data.disk_mib)}` : "Disk: 0 MiB";
    }
  }

  async function refreshGgufLists() {
    const { ok, data } = await api("GET", "/api/lab/gguf/files");
    if (!ok) return;
    const edl = $("gguf-exports-datalist");
    if (edl) {
      edl.innerHTML = (data.exports || []).map((f) => `<option value="${f.path.replace(/"/g, "&quot;")}">${f.name} (${f.mib} MiB)</option>`).join("");
    }
    const ldl = $("gguf-loras-datalist");
    if (ldl) {
      ldl.innerHTML = (data.loras || []).map((f) => `<option value="${f.path.replace(/"/g, "&quot;")}">${f.name} (${f.mib} MiB)</option>`).join("");
    }
  }

  document.querySelectorAll("#placement-seg button").forEach((btn) => {
    btn.addEventListener("click", () => {
      setPlacementBtn(btn.dataset.mode || "ram");
      scheduleEstimate();
    });
  });
  setPlacementBtn("ram");
  $("runtime-model")?.addEventListener("change", () => { updateStackAssignedNote(); scheduleEstimate(); });
  $("runtime-stack")?.addEventListener("change", () => {
    if ($("runtime-stack")?.value) {
      if ($("runtime-custom-gguf")) $("runtime-custom-gguf").value = "";
      if ($("runtime-lora-path")) $("runtime-lora-path").value = "";
    }
    scheduleEstimate();
  });
  $("runtime-custom-gguf")?.addEventListener("input", () => {
    if ($("runtime-custom-gguf")?.value && $("runtime-stack")) $("runtime-stack").value = "";
    scheduleEstimate();
  });
  $("runtime-lora-path")?.addEventListener("input", () => {
    if ($("runtime-lora-path")?.value && $("runtime-stack")) $("runtime-stack").value = "";
    scheduleEstimate();
  });
  $("runtime-vram-budget")?.addEventListener("input", scheduleEstimate);
  $("runtime-lean")?.addEventListener("change", scheduleEstimate);
  $("off-format")?.addEventListener("change", scheduleEstimate);
  $("ab-export-lora")?.addEventListener("change", scheduleEstimate);
  $("ab-export-fmt")?.addEventListener("change", scheduleEstimate);

  async function refreshStatus() {
    const { ok, data } = await api("GET", "/api/lab/status");
    if (!ok) return;
    _serverAlive = Boolean(data.server_alive);
    $("pill-model").textContent = "model: " + (data.active_model || "idle");
    if ($("pill-mode")) {
      const mLabel = data.placement_mode ? data.placement_mode.replace("_", "+").toUpperCase() : (_serverAlive ? "default" : "idle");
      $("pill-mode").textContent = "mode: " + mLabel;
      $("pill-mode").className = "pill " + (_serverAlive ? "accent" : "");
    }
    $("pill-lw").textContent = "live-weights: " + (data.live_weights_enabled ? "ON" : "OFF");
    $("pill-lw").className = "pill " + (data.live_weights_enabled ? "ok" : "warn");
    if (data.placement_mode) setPlacementBtn(data.placement_mode);
    if ($("btn-lab-unload")) $("btn-lab-unload").disabled = !_serverAlive;

    const sel = $("runtime-model");
    const modelNames = Object.keys(data.models || {});
    if (sel) {
      const prev = sel.value;
      sel.innerHTML = modelNames.length
        ? modelNames.map((n) => `<option value="${n.replace(/"/g, "&quot;")}">${n}</option>`).join("")
        : `<option value="">(no models configured)</option>`;
      if (data.active_model && modelNames.includes(data.active_model)) sel.value = data.active_model;
      else if (prev && modelNames.includes(prev)) sel.value = prev;
      else if (data.default_model && modelNames.includes(data.default_model)) sel.value = data.default_model;
    }

    const firstModel = data.active_model || modelNames[0] || "";
    if (!$("scan-path").value && firstModel) $("scan-path").value = firstModel;
    if (!$("off-src").value && firstModel) $("off-src").value = firstModel;
  }

  $("btn-lab-load")?.addEventListener("click", async () => {
    const model = ($("runtime-model")?.value || "").trim();
    const stackId = ($("runtime-stack")?.value || "").trim();
    const customPath = ($("runtime-custom-gguf")?.value || "").trim();
    const loraPath = ($("runtime-lora-path")?.value || "").trim();
    const loraScale = ($("runtime-lora-scale")?.value || "").trim();
    if (!model && !customPath) return toast("Select a model or provide a custom .gguf path", "err");
    const btn = $("btn-lab-load");
    btn.disabled = true;
    btn.textContent = "Loading…";
    const budgetRaw = ($("runtime-vram-budget")?.value || "").trim();
    const payload = {
      ...(model ? { model } : {}),
      ...(!loraPath && !customPath ? { telelab_stack: stackId } : {}),
      ...(customPath ? { model_path: customPath } : {}),
      lean: Boolean($("runtime-lean")?.checked),
      ...(loraPath ? { lora: loraPath } : {}),
      ...(loraPath && loraScale ? (loraScale.includes(",") ? { lora_scales: loraScale.split(",").map((x) => Number(x.trim())).filter((n) => !Number.isNaN(n)) } : { lora_scale: Number(loraScale) }) : {}),
      mode: _placementMode,
      ...(budgetRaw && _placementMode === "vram_ram" ? { vram_budget_mib: Number(budgetRaw) } : {}),
    };
    const { ok, data } = await api("POST", "/api/lab/model/load", payload);
    btn.disabled = false;
    btn.textContent = "Load for TeleLab";
    toast(ok ? `Loaded ${data.active_model} in ${_placementMode.replace("_", "+").toUpperCase()} mode` : (data.error || "Load failed"), ok ? "ok" : "err");
    await refreshStatus();
    await Promise.all([refreshTensors(), refreshLoras(), refreshEstimate()]);
  });

  $("btn-lab-unload")?.addEventListener("click", async () => {
    const btn = $("btn-lab-unload");
    btn.disabled = true;
    const { ok, data } = await api("POST", "/api/lab/model/unload", {});
    toast(ok ? "Unloaded llama-server" : (data.error || "Unload failed"), ok ? "ok" : "err");
    _selected = null;
    await refreshStatus();
    await refreshTensors();
    await refreshLoras();
  });

  async function refreshTensors() {
    const { ok, data } = await api("GET", "/api/lab/weights/tensors");
    if (!ok) {
      _tensors = [];
      renderLayerStrip();
      renderTensorList();
      return;
    }
    _tensors = data.tensors || [];
    _editedNames = new Set(data.edited_tensors || []);
    $("pill-rt").textContent = "edits: " + _editedNames.size;
    $("pill-rt").className = "pill " + (_editedNames.size ? "warn" : "");
    renderLayerStrip();
    renderTensorList();
  }

  function drawHeatmap(vals) {
    _lastValues = vals || [];
    const cv = $("weight-canvas");
    const ctx = cv.getContext("2d");
    const w = cv.width, h = cv.height;
    ctx.clearRect(0, 0, w, h);
    const isLight = (document.documentElement.dataset.theme || "dark") === "light";
    const mid = h / 2;
    ctx.strokeStyle = isLight ? "rgba(0,0,0,0.12)" : "rgba(255,255,255,0.12)";
    ctx.beginPath();
    ctx.moveTo(0, mid);
    ctx.lineTo(w, mid);
    ctx.stroke();

    if (!_lastValues.length) return;
    const maxAbs = Math.max(1e-6, ..._lastValues.map((v) => Math.abs(v)));
    const minV = Math.min(..._lastValues);
    const maxV = Math.max(..._lastValues);
    $("canvas-range").textContent = `Range: [${minV.toFixed(4)}, ${maxV.toFixed(4)}] · n=${_lastValues.length}`;
    const cols = Math.min(_lastValues.length, 256);
    const cw = w / cols;
    for (let i = 0; i < cols; i++) {
      const v = _lastValues[i];
      const bh = Math.abs(v / maxAbs) * (h * 0.44);
      ctx.fillStyle = v >= 0
        ? (isLight ? "rgba(78, 110, 78, 0.85)" : "rgba(143, 191, 127, 0.88)")
        : "rgba(220, 144, 137, 0.88)";
      ctx.fillRect(i * cw, v >= 0 ? mid - bh : mid, Math.max(1, cw - 1), Math.max(1, bh));
    }
  }

  $("weight-canvas")?.addEventListener("mousemove", (ev) => {
    if (!_lastValues.length) return;
    const rect = ev.target.getBoundingClientRect();
    const cols = Math.min(_lastValues.length, 256);
    const idx = Math.max(0, Math.min(cols - 1, Math.floor(((ev.clientX - rect.left) / rect.width) * cols)));
    $("canvas-cursor").textContent = `col[${idx}] = ${_lastValues[idx].toFixed(6)}`;
  });

  async function selectTensor(name) {
    _selected = name;
    $("sel-tensor-title").textContent = name;
    renderTensorList();
    const blk = Number($("ed-block").value || 0);
    const row = Number($("ed-row").value || 0);
    const [stRes, rdRes] = await Promise.all([
      api("GET", `/api/lab/weights/stats?t=${encodeURIComponent(name)}&block=${blk}`),
      api("GET", `/api/lab/weights/read?t=${encodeURIComponent(name)}&block=${blk}&row=${row}&col=0&n=256`),
    ]);
    if (stRes.ok && stRes.data) {
      const s = stRes.data;
      $("sel-tensor-sub").textContent = `block=${blk} · row=${row} · type=${s.type || "—"}`;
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

  function renderHonesty(res) {
    const el = $("honesty-metrics");
    if (!el || !res) return;
    const rows = [
      ["Elements Changed", res.elements_changed ?? res.tensors_edited ?? "—"],
      ["Requested RMS", res.requested_rms != null ? Number(res.requested_rms).toFixed(5) : "—"],
      ["Actual Quant RMS", res.actual_rms != null ? Number(res.actual_rms).toFixed(5) : "—"],
      ["Quant MAE", res.quant_error_mae != null ? Number(res.quant_error_mae).toFixed(6) : "—"],
      ["Quant Max Err", res.quant_error_max != null ? Number(res.quant_error_max).toFixed(5) : "—"],
      ["Elapsed", res.elapsed_ms != null ? Number(res.elapsed_ms).toFixed(2) + " ms" : "—"],
    ];
    el.innerHTML = rows.map(([k, v]) => `<div class="metric"><div class="k">${k}</div><div class="v">${v}</div></div>`).join("");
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
    if (!ok) return;
    $("edit-journal").textContent = JSON.stringify(data, null, 2);
    const cards = $("timeline-cards");
    if (!cards) return;
    const entries = [...(data.journal || [])].reverse().slice(0, 20);
    if (!entries.length) {
      cards.innerHTML = `<div class="muted mono" style="font-size:11px">No edits recorded yet. Weights match pristine baseline.</div>`;
      return;
    }
    cards.innerHTML = entries.map((e) => {
      const ts = new Date((e.ts || 0) * 1000).toLocaleTimeString();
      const mae = e.result?.quant_error_mae != null ? ` · MAE=${Number(e.result.quant_error_mae).toFixed(5)}` : "";
      return `
        <div class="timeline-card">
          <div class="row" style="justify-content:space-between">
            <span class="pill accent">${e.action}</span>
            <span class="faint mono">${ts}</span>
          </div>
          <div class="mono" style="word-break:break-all">${e.tensor || e.pattern || e.dst || "batch"}</div>
          ${e.hypothesis ? `<div class="muted" style="font-size:11.5px">${String(e.hypothesis).replace(/</g, "&lt;")}${mae}</div>` : ""}
        </div>`;
    }).join("");
  }

  async function refreshLoras() {
    const { data } = await api("GET", "/api/lab/lora");
    const box = $("lora-list");
    if (!box) return;
    _loraAdapters = data.adapters || [];
    const alive = data.server_alive !== false;
    if ($("btn-apply-loras")) $("btn-apply-loras").disabled = !alive || !_loraAdapters.length;
    if ($("btn-zero-loras")) $("btn-zero-loras").disabled = !alive || !_loraAdapters.length;
    if (!_loraAdapters.length) {
      const cfgL = data.configured?.lora || "";
      const hint = !alive
        ? "No model is loaded yet. Pick RAM (CPU), VRAM (GPU), or VRAM + RAM above and click Load for TeleLab."
        : (data.error || "No runtime LoRA adapters attached.");
      box.innerHTML = `<div class="muted mono" style="font-size:11px;line-height:1.5">${hint}${cfgL ? `<br/>Configured --lora: ${cfgL}` : ""}</div>`;
      return;
    }
    box.innerHTML = _loraAdapters.map((a, idx) => {
      const sc = Number(a.scale ?? 1.0);
      return `
        <div class="lora-card" data-lora-idx="${idx}">
          <div class="row" style="justify-content:space-between">
            <span class="mono" style="overflow:hidden;text-overflow:ellipsis">#${a.id} ${a.path || "adapter"}</span>
            <span class="switch"><input type="checkbox" class="lora-on" ${sc > 0 ? "checked" : ""} /><span></span></span>
          </div>
          <div class="row">
            <input type="range" class="tweak-slider grow lora-scale" min="0" max="2" step="0.05" value="${sc}" />
            <span class="mono lora-lbl" style="width:38px;text-align:right">${sc.toFixed(2)}</span>
          </div>
        </div>`;
    }).join("");
    box.querySelectorAll(".lora-card").forEach((card) => {
      const s = card.querySelector(".lora-scale");
      const lbl = card.querySelector(".lora-lbl");
      const chk = card.querySelector(".lora-on");
      s.oninput = () => {
        lbl.textContent = Number(s.value).toFixed(2);
        chk.checked = Number(s.value) > 0;
      };
      chk.onchange = () => {
        s.value = chk.checked ? (Number(s.value) > 0 ? s.value : "1.0") : "0.0";
        lbl.textContent = Number(s.value).toFixed(2);
      };
    });
  }

  function updateStackAssignedNote() {
    const note = $("stack-assigned-note");
    const m = ($("runtime-model")?.value || "").trim();
    if (!note) return;
    const assigned = (_catalog.models && _catalog.models[m] && _catalog.models[m].telelab_stack) || "";
    note.textContent = m
      ? `Telecode setting (${m}.telelab_stack): ${assigned || "(Base Model Only)"}`
      : "Telecode setting: select a model above";
  }

  function _renderScaledPicker(containerId, items, existingPairs, sizeKey, fallbackUnit) {
    const box = $(containerId);
    if (!box) return;
    const map = new Map((existingPairs || []).map((x) => [String(x[0]), Number(x[1])]));
    if (!items.length) {
      box.innerHTML = `<div class="muted mono" style="font-size:10.5px">No files exported yet in data/live_weights/exports/</div>`;
      return;
    }
    box.innerHTML = items.map((it) => {
      const fn = it.filename || it.name || it.path;
      const checked = map.has(fn) || map.has(it.path);
      const sc = checked ? (map.get(fn) ?? map.get(it.path) ?? 1.0) : 1.0;
      const sz = it[sizeKey] != null ? `${it[sizeKey]} ${fallbackUnit}` : "";
      return `
        <div class="row stack-item-row" data-ref="${String(fn).replace(/"/g, "&quot;")}" style="gap:6px;align-items:center">
          <input type="checkbox" class="stk-chk" ${checked ? "checked" : ""} />
          <span class="mono grow" style="font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${String(it.description || fn).replace(/"/g, "&quot;")}">${fn}${sz ? ` (${sz})` : ""}</span>
          <input type="number" class="input mono stk-scale" step="0.05" min="-4" max="4" value="${sc}" style="width:64px;padding:2px 5px" />
        </div>`;
    }).join("");
  }

  function renderStackEditor(pickId) {
    const sel = $("stack-select");
    const stacks = _catalog.stacks || {};
    const sid = pickId !== undefined ? pickId : (sel?.value || "");
    const s = stacks[sid] || null;
    if ($("stack-id")) $("stack-id").value = sid || "";
    if ($("stack-desc")) $("stack-desc").value = s ? (s.description || "") : "";
    if ($("stack-cv-range")) $("stack-cv-range").value = s ? (s.control_vector_layer_range || "") : "";
    if ($("stack-layer-drop")) $("stack-layer-drop").value = s ? (s.layer_drop_range || "") : "";
    if ($("stack-init-unapplied")) $("stack-init-unapplied").checked = Boolean(s && s.lora_init_without_apply);

    const ggufSel = $("stack-gguf");
    if (ggufSel) {
      const opts = [`<option value="">(Base Model GGUF — None)</option>`];
      for (const g of (_catalog.patched_ggufs || [])) {
        opts.push(`<option value="${String(g.filename).replace(/"/g, "&quot;")}">${g.filename} (${g.size_label})</option>`);
      }
      ggufSel.innerHTML = opts.join("");
      ggufSel.value = s ? (s.path_override || "") : "";
    }
    _renderScaledPicker("stack-adapters", _catalog.adapters || [], s ? s.adapters : [], "lora_kib", "KiB");
    _renderScaledPicker("stack-cvecs", _catalog.control_vectors || [], s ? s.control_vectors : [], "kib", "KiB");
  }

  async function refreshStacks(selectId) {
    const { ok, data } = await api("GET", "/api/lab/stacks");
    if (!ok) return;
    _catalog = data;
    const stacks = data.stacks || {};
    const stackIds = Object.keys(stacks).sort();
    const sel = $("stack-select");
    const rtSel = $("runtime-stack");
    const curSel = selectId !== undefined ? selectId : (sel?.value || stackIds[0] || "");
    if (sel) {
      sel.innerHTML = [`<option value="">(New / Custom Stack)</option>`]
        .concat(stackIds.map((id) => `<option value="${id.replace(/"/g, "&quot;")}">Stack: ${id}</option>`))
        .join("");
      sel.value = stackIds.includes(curSel) ? curSel : "";
    }
    if (rtSel) {
      const prevRt = rtSel.value;
      const rtOpts = [`<option value="">(Stack: Base Only)</option>`];
      for (const id of stackIds) rtOpts.push(`<option value="${id.replace(/"/g, "&quot;")}">Stack: ${id}</option>`);
      for (const g of (data.patched_ggufs || [])) rtOpts.push(`<option value="export:${g.filename.replace(/"/g, "&quot;")}">GGUF: ${g.filename}</option>`);
      for (const a of (data.adapters || [])) rtOpts.push(`<option value="export:${a.filename.replace(/"/g, "&quot;")}">LoRA: ${a.filename}</option>`);
      for (const c of (data.control_vectors || [])) rtOpts.push(`<option value="export:${c.filename.replace(/"/g, "&quot;")}">CVec: ${c.filename}</option>`);
      rtSel.innerHTML = rtOpts.join("");
      if (prevRt) rtSel.value = prevRt;
    }
    renderStackEditor(sel?.value || "");
    updateStackAssignedNote();
  }

  function _collectStackDraft() {
    const collect = (id) => [...document.querySelectorAll(`#${id} .stack-item-row`)]
      .filter((r) => r.querySelector(".stk-chk")?.checked)
      .map((r) => [r.dataset.ref, Number(r.querySelector(".stk-scale")?.value || 1.0)]);
    return {
      stack_id: ($("stack-id")?.value || "").trim(),
      description: ($("stack-desc")?.value || "").trim(),
      path_override: ($("stack-gguf")?.value || "").trim(),
      adapters: collect("stack-adapters"),
      control_vectors: collect("stack-cvecs"),
      control_vector_layer_range: ($("stack-cv-range")?.value || "").trim(),
      layer_drop_range: ($("stack-layer-drop")?.value || "").trim(),
      lora_init_without_apply: Boolean($("stack-init-unapplied")?.checked),
      model: ($("runtime-model")?.value || "").trim(),
    };
  }

  $("stack-select")?.addEventListener("change", (e) => renderStackEditor(e.target.value));
  $("btn-refresh-stacks")?.addEventListener("click", () => refreshStacks());
  $("btn-stack-new")?.addEventListener("click", () => {
    if ($("stack-select")) $("stack-select").value = "";
    renderStackEditor("");
    $("stack-id")?.focus();
  });

  $("btn-stack-save")?.addEventListener("click", async () => {
    const body = _collectStackDraft();
    if (!body.stack_id) return toast("Enter a Stack ID first (e.g. stack_a)", "err");
    const { ok, data } = await api("POST", "/api/lab/stacks", body);
    toast(ok ? `Saved stack '${body.stack_id}'` : (data.error || "Save stack failed"), ok ? "ok" : "err");
    if (ok) await refreshStacks(body.stack_id);
  });

  $("btn-stack-load")?.addEventListener("click", async () => {
    const sid = ($("stack-id")?.value || $("stack-select")?.value || "").trim();
    if (!sid) return toast("Save or select a Stack first", "err");
    if ($("runtime-stack")) {
      $("runtime-stack").value = sid;
      $("runtime-stack").dispatchEvent(new Event("change"));
    }
    $("btn-lab-load")?.click();
  });

  $("btn-stack-enable")?.addEventListener("click", async () => {
    const sid = ($("stack-id")?.value || $("stack-select")?.value || "").trim();
    const model = ($("runtime-model")?.value || "").trim();
    if (!model) return toast("Select target model above first", "err");
    const { ok, data } = await api("POST", "/api/lab/stacks/assign", { model, telelab_stack: sid });
    toast(ok ? `Enabled '${sid || "Base"}' on ${model}` : (data.error || "Assign failed"), ok ? "ok" : "err");
    if (ok) await refreshStacks(sid);
  });

  $("btn-stack-delete")?.addEventListener("click", async () => {
    const sid = ($("stack-select")?.value || $("stack-id")?.value || "").trim();
    if (!sid) return;
    const { ok, data } = await api("DELETE", `/api/lab/stacks/${encodeURIComponent(sid)}`);
    toast(ok ? `Deleted stack '${sid}'` : (data.error || "Delete failed"), ok ? "ok" : "err");
    if (ok) await refreshStacks("");
  });

  $("btn-apply-loras")?.addEventListener("click", async () => {
    const cards = [...document.querySelectorAll("#lora-list .lora-card")];
    if (!cards.length) return toast("No LoRA adapters loaded", "err");
    const payload = cards.map((card, i) => ({
      id: _loraAdapters[i].id,
      scale: Number(card.querySelector(".lora-scale").value || 0),
    }));
    const { ok, data } = await api("POST", "/api/lab/lora", payload);
    toast(ok ? "LoRA scales updated live" : (data.error || "LoRA update failed"), ok ? "ok" : "err");
    await refreshTimeline();
  });

  $("btn-zero-loras")?.addEventListener("click", async () => {
    if (!_loraAdapters.length) return;
    const payload = _loraAdapters.map((a) => ({ id: a.id, scale: 0.0 }));
    const { ok } = await api("POST", "/api/lab/lora", payload);
    toast(ok ? "All LoRAs disabled (scale 0.0)" : "Failed to zero LoRAs", ok ? "ok" : "err");
    await refreshLoras();
  });

  $("tensor-filter").addEventListener("input", renderTensorList);
  $("btn-refresh-tensors").onclick = refreshTensors;
  $("btn-refresh-loras").onclick = refreshLoras;
  $("btn-refresh-timeline").onclick = refreshTimeline;
  $("btn-read-slice").onclick = () => _selected && selectTensor(_selected);
  $("btn-read-slice-dock").onclick = () => _selected && selectTensor(_selected);

  $("btn-apply-edit").onclick = async () => {
    if (!_selected) return toast("Select a tensor first", "err");
    const { ok, data } = await api("POST", "/api/lab/weights/edit", buildEditSpec());
    renderHonesty(data);
    toast(ok ? `Applied tweak to ${_selected}` : (data.error || "Edit failed"), ok ? "ok" : "err");
    await selectTensor(_selected);
    await refreshTensors();
    await refreshTimeline();
  };

  $("btn-extract-dir").onclick = async () => {
    const pos = ($("dir-pos").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const neg = ($("dir-neg").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const layer = Number($("dir-layer").value ?? -1);
    const { ok, data } = await api("POST", "/api/lab/weights/activations", { prompts_pos: pos, prompts_neg: neg, layer });
    if (data.layers) {
      const keys = Object.keys(data.layers);
      const pick = data.layers[String(layer)] || (keys.length ? data.layers[keys[0]] : null);
      if (Array.isArray(pick)) {
        _extractedDir = pick;
        $("ed-nullspace").value = JSON.stringify({ vector_vals: pick });
        $("off-dir").value = JSON.stringify(pick);
      }
    }
    toast(ok ? `Extracted contrast vector (n_embd=${data.n_embd})` : (data.error || "Extract failed"), ok ? "ok" : "err");
    await refreshTimeline();
  };

  $("btn-export-cvec-dir")?.addEventListener("click", async () => {
    const dir = _extractedDir || (() => {
      try { return JSON.parse($("ed-nullspace")?.value || "{}").vector_vals || null; } catch (_) { return null; }
    })();
    if (!Array.isArray(dir) || !dir.length) return toast("Extract or paste direction vector first", "err");
    const model = ($("runtime-model")?.value || "").trim();
    const { ok, data } = await api("POST", "/api/lab/gguf/export-cvec", {
      ...(model ? { model } : {}),
      direction: dir,
      alpha: Number($("ab-alpha")?.value || 1.0),
    });
    if (ok && data.dst) markPatchedPath(data.dst);
    toast(ok ? `Exported Control Vector -> ${data.dst}` : (data.error || "Control vector export failed"), ok ? "ok" : "err");
    await Promise.all([refreshStacks(), refreshGgufLists()]);
  });

  $("btn-ablate-batch").onclick = async () => {
    const dir = _extractedDir || (() => {
      try { return JSON.parse($("ed-nullspace").value || "{}").vector_vals || null; } catch (_) { return null; }
    })();
    if (!Array.isArray(dir) || !dir.length) return toast("Extract or paste vector_vals first", "err");
    const { ok, data } = await api("POST", "/api/lab/weights/ablate-batch", {
      pattern: $("ab-pattern").value,
      alpha: Number($("ab-alpha").value || 1.0),
      preserve_norm: Boolean($("ab-preserve").checked),
      direction: dir,
      hypothesis: $("ed-hyp").value || "batch rank-1 orthogonalization",
    });
    renderHonesty(data);
    toast(ok ? `Projected across ${data.tensors_edited || 0} tensors` : (data.error || "Batch ablation failed"), ok ? "ok" : "err");
    await refreshTensors();
    await refreshTimeline();
  };

  $("btn-load-preset").onclick = async () => {
    const { ok, data } = await api("GET", "/api/lab/weights/ablate-presets");
    if (ok && data.presets?.refusal_direction) {
      $("dir-pos").value = data.presets.refusal_direction.pos.join("\n");
      $("dir-neg").value = data.presets.refusal_direction.neg.join("\n");
      $("dir-layer").value = "-1";
      toast("Loaded refusal contrast preset");
    }
  };

  $("btn-layer-profile")?.addEventListener("click", async () => {
    const pos = ($("dir-pos").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const neg = ($("dir-neg").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const box = $("profile-box");
    if (box) { box.classList.remove("hidden"); box.textContent = "Profiling layer contrast & neutral alignment…"; }
    const { ok, data } = await api("POST", "/api/lab/weights/layer-profile", {
      prompts_pos: pos,
      prompts_neg: neg,
      preset: (!pos.length || !neg.length) ? "refusal_direction" : "",
    });
    if (ok && $("dir-layer") && data.recommended_layer != null) {
      $("dir-layer").value = String(data.recommended_layer);
    }
    if (box) box.textContent = JSON.stringify(data, null, 2);
    toast(ok ? `Best layer: ${data.recommended_layer}` : (data.error || "Profile failed"), ok ? "ok" : "err");
  });

  $("btn-ablate-pipeline").onclick = async () => {
    const pos = ($("dir-pos").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const neg = ($("dir-neg").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const doExport = Boolean($("ab-export-lora")?.checked);
    const expFmt = ($("ab-export-fmt")?.value || "lora");
    const { ok, data } = await api("POST", "/api/lab/weights/ablate-pipeline", {
      prompts_pos: pos,
      prompts_neg: neg,
      preset: (!pos.length || !neg.length) ? "refusal_direction" : "",
      layer: Number($("dir-layer").value ?? -1),
      pattern: $("ab-pattern").value,
      alpha: Number($("ab-alpha").value || 1.0),
      preserve_norm: Boolean($("ab-preserve").checked),
      projected: Boolean($("ab-projected")?.checked),
      export: doExport,
      ...(doExport ? { format: expFmt } : {}),
      hypothesis: $("ed-hyp").value || "one-click contrast orthogonalization",
    });
    if (data.ablation) renderHonesty(data.ablation);
    if (ok && data.export?.dst) markPatchedPath(data.export.dst);
    toast(ok ? `Pipeline completed (layer=${data.chosen_layer ?? "?"}${data.export?.dst ? `, exported ${expFmt}` : ""})` : (data.error || "Pipeline failed"), ok ? "ok" : "err");
    await Promise.all([refreshTensors(), refreshTimeline(), refreshStacks(), refreshGgufLists()]);
  };

  async function doRestore(tensorName) {
    const body = tensorName ? { t: tensorName } : {};
    const { ok, data } = await api("POST", "/api/lab/weights/restore", body);
    toast(ok ? (tensorName ? `Restored ${tensorName}` : "Restored all weights to baseline") : (data.error || "Restore failed"), ok ? "ok" : "err");
    if (_selected) await selectTensor(_selected);
    await refreshTensors();
    await refreshTimeline();
  }

  $("btn-undo").onclick = async () => {
    const { ok, data } = await api("POST", "/api/lab/weights/undo", {});
    toast(ok ? `Undid edit on ${data.tensor || "last op"}` : (data.error || "Undo stack empty"), ok ? "ok" : "err");
    if (_selected) await selectTensor(_selected);
    await refreshTensors();
    await refreshTimeline();
  };
  $("btn-restore").onclick = () => doRestore("");
  $("btn-restore-dock").onclick = () => doRestore("");
  $("btn-restore-one").onclick = () => _selected && doRestore(_selected);

  function markPatchedPath(dst) {
    if (!dst) return;
    _lastPatchedPath = dst;
    $("btn-load-last-patched")?.classList.remove("hidden");
    refreshGgufLists();
    refreshStacks();
  }

  $("btn-load-last-patched")?.addEventListener("click", async () => {
    if (!_lastPatchedPath) return;
    const low = _lastPatchedPath.toLowerCase();
    if (low.endsWith(".lora.gguf")) {
      if ($("runtime-stack")) $("runtime-stack").value = "";
      if ($("runtime-lora-path")) $("runtime-lora-path").value = _lastPatchedPath;
      scheduleEstimate();
      toast("Selected LoRA in Runtime Loader — click Load for TeleLab");
    } else if (low.includes(".cvec.") || low.includes("cvec")) {
      await refreshStacks();
      const baseName = _lastPatchedPath.split(/[\\/]/).pop();
      if ($("runtime-stack")) {
        $("runtime-stack").value = "export:" + baseName;
        if ($("runtime-custom-gguf")) $("runtime-custom-gguf").value = "";
        if ($("runtime-lora-path")) $("runtime-lora-path").value = "";
      }
      scheduleEstimate();
      toast("Selected Control Vector in TeleLab Stack — click Load for TeleLab");
    } else if ($("runtime-custom-gguf")) {
      if ($("runtime-stack")) $("runtime-stack").value = "";
      $("runtime-custom-gguf").value = _lastPatchedPath;
      scheduleEstimate();
      toast("Selected patched GGUF in Runtime Override — click Load for TeleLab");
    }
  });

  async function exportDirty(format) {
    const edited = [..._editedNames];
    const body = edited.length ? { tensors: edited, format } : (_selected ? { t: _selected, format } : {});
    if (!body.tensors && !body.t) return toast("Select or edit a tensor first", "err");
    const { ok, data } = await api("POST", "/api/lab/weights/export", body);
    if (ok && data.dst) markPatchedPath(data.dst);
    toast(ok ? `Exported ${format === "lora" ? "Tiny LoRA" : "GGUF"} -> ${data.dst}` : (data.error || "Export failed"), ok ? "ok" : "err");
    await refreshTimeline();
  }
  $("btn-export-gguf").onclick = () => exportDirty("gguf");
  $("btn-export-lora")?.addEventListener("click", () => exportDirty("lora"));

  $("btn-off-ablate")?.addEventListener("click", async () => {
    const src = ($("off-src").value || "").trim();
    let dir = _extractedDir;
    try {
      const raw = ($("off-dir").value || "").trim();
      if (raw) {
        const parsed = JSON.parse(raw);
        dir = Array.isArray(parsed) ? parsed : (parsed.direction || parsed.vector_vals || dir);
      }
    } catch (_) {}
    if (!src || !Array.isArray(dir) || !dir.length) {
      $("off-box").textContent = "Source model/GGUF and non-empty direction array are required.";
      return;
    }
    const fmt = ($("off-format")?.value || "lora");
    const payload = {
      ...(src.toLowerCase().endsWith(".gguf") ? { path: src } : { model: src }),
      dst: ($("off-dst").value || "").trim(),
      pattern: ($("off-pat").value || "").trim(),
      alpha: Number($("off-alpha").value || 1.0),
      preserve_norm: Boolean($("off-norm").checked),
      precision: ($("off-precision")?.value || "fast"),
      layer_range: ($("off-layer-range")?.value || "").trim(),
      format: fmt,
      direction: dir,
    };
    $("off-box").textContent = fmt === "lora"
      ? "Exporting rank-1 .lora.gguf in streaming CPU chunks…"
      : (fmt === "cvec" ? "Writing .cvec.gguf Control Vector (zero GPU VRAM)…" : "Streaming offline GGUF orthogonalization on CPU (zero GPU VRAM)…");
    const { ok, data } = await api("POST", "/api/lab/gguf/offline-ablate", payload);
    $("off-box").textContent = JSON.stringify(data, null, 2);
    if (ok && data.dst) markPatchedPath(data.dst);
    toast(ok ? `${fmt.toUpperCase()} written to ${data.dst}` : (data.error || "Offline patch failed"), ok ? "ok" : "err");
    await Promise.all([refreshTimeline(), refreshStacks(), refreshGgufLists()]);
  });

  $("btn-quick-probe")?.addEventListener("click", async () => {
    const prompt = ($("probe-prompt")?.value || "").trim();
    if (!prompt) return toast("Enter a prompt first", "err");
    $("probe-box").textContent = "Running temp=0 probe…";
    const { ok, data } = await api("POST", "/api/lab/chat", { prompt, temperature: 0.0, seed: 42, max_tokens: 128 });
    if (!ok) {
      $("probe-box").textContent = data.error || "Probe failed";
      return;
    }
    const tps = data.timings?.predicted_per_second ? ` · ${Number(data.timings.predicted_per_second).toFixed(1)} tok/s` : "";
    $("probe-box").textContent = `${data.output}\n\n[finish=${data.finish_reason || "stop"}${tps}]`;
  });

  $("btn-run-damage").onclick = async () => {
    if (!_selected) return toast("Select a tensor first in Studio view", "err");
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

    $("damage-table").querySelector("tbody").innerHTML = (data.rows || []).map((r) => `
      <tr>
        <td>${r.id}</td>
        <td>${r.before_ok ? "PASS" : "FAIL"}</td>
        <td>${r.after_ok ? "PASS" : "FAIL"}</td>
        <td>${String(r.before_out || "").replace(/</g, "&lt;")}</td>
        <td>${String(r.after_out || "").replace(/</g, "&lt;")}</td>
      </tr>`).join("");
  };

  $("btn-layer-mask").onclick = async () => {
    const start = Number($("mask-start").value || 0);
    const end = Number($("mask-end").value || 0);
    const { ok, data } = await api("POST", "/api/lab/weights/layer-mask", { start, end });
    if (ok) {
      _maskSpan = { start: data.prune_layer_start ?? start, end: data.prune_layer_end ?? end };
      renderLayerStrip();
    }
    $("routing-box").textContent = JSON.stringify(data, null, 2);
    toast(ok ? `Applied layer mask [${start}, ${end})` : (data.error || "Layer mask failed"), ok ? "ok" : "err");
  };

  $("btn-mask-to-stack")?.addEventListener("click", () => {
    const start = Number($("mask-start")?.value || 0);
    const end = Number($("mask-end")?.value || 0);
    if (end <= start) return toast("Set Skip End > Skip Start first", "err");
    const rng = `${start}-${end - 1}`;
    if ($("stack-layer-drop")) $("stack-layer-drop").value = rng;
    toast(`Copied skip layers '${rng}' to Stack Builder (Stacks dock -> Save Stack)`);
  });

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

  $("btn-diff-gguf")?.addEventListener("click", async () => {
    const pa = ($("diff-a").value || "").trim();
    const pb = ($("diff-b").value || "").trim();
    if (!pa || !pb) return;
    const { data } = await api("POST", "/api/lab/gguf/diff", { path_a: pa, path_b: pb });
    $("diff-box").textContent = JSON.stringify(data, null, 2);
  });

  $("btn-extract-lora")?.addEventListener("click", async () => {
    const pa = ($("diff-a").value || "").trim();
    const pb = ($("diff-b").value || "").trim();
    if (!pa || !pb) return toast("Select Base GGUF A and Patched GGUF B first", "err");
    $("diff-box").textContent = "Factoring tensor delta via streaming SVD…";
    const { ok, data } = await api("POST", "/api/lab/gguf/extract-lora", { path_a: pa, path_b: pb, rank: 8 });
    $("diff-box").textContent = JSON.stringify(data, null, 2);
    if (ok && data.dst) markPatchedPath(data.dst);
    toast(ok ? `Extracted LoRA -> ${data.dst}` : (data.error || "SVD extract failed"), ok ? "ok" : "err");
  });

  // Safe remote/local GGUF file browser modal
  let _browseTargetId = "";
  let _browseAppend = false;
  let _browseParent = "";

  async function loadBrowseDir(dirPath) {
    const qs = dirPath ? `?path=${encodeURIComponent(dirPath)}` : "";
    const { ok, data } = await api("GET", "/api/lab/fs/browse" + qs);
    if (!ok) return toast(data.error || "Browse failed", "err");
    _browseParent = data.parent || "";
    $("browse-cur-path").textContent = data.path || "";
    $("btn-browse-up").disabled = !_browseParent;
    $("browse-roots").innerHTML = (data.roots || []).map((r) =>
      `<button class="btn sm" type="button" data-root="${r.path.replace(/"/g, "&quot;")}">${r.label}</button>`
    ).join("");
    $("browse-roots").querySelectorAll("button").forEach((b) => {
      b.onclick = () => loadBrowseDir(b.dataset.root || "");
    });
    const rows = [
      ...(data.dirs || []).map((d) => `<button class="browse-item" type="button" data-dir="${d.path.replace(/"/g, "&quot;")}"><span>[DIR] ${d.name}</span><span class="faint">open</span></button>`),
      ...(data.files || []).map((f) => `<button class="browse-item" type="button" data-file="${f.path.replace(/"/g, "&quot;")}"><span>${f.name}</span><span class="pill accent">${f.mib} MiB</span></button>`),
    ];
    $("browse-list").innerHTML = rows.length ? rows.join("") : `<div class="muted mono" style="padding:16px">No subdirectories or .gguf files here.</div>`;
    $("browse-list").querySelectorAll("[data-dir]").forEach((el) => {
      el.onclick = () => loadBrowseDir(el.dataset.dir || "");
    });
    $("browse-list").querySelectorAll("[data-file]").forEach((el) => {
      el.onclick = () => {
        const inp = $(_browseTargetId);
        const picked = el.dataset.file || "";
        if (inp && picked) {
          if (_browseAppend && inp.value.trim()) {
            const parts = inp.value.split(",").map((s) => s.trim()).filter(Boolean);
            if (!parts.includes(picked)) parts.push(picked);
            inp.value = parts.join(", ");
          } else {
            inp.value = picked;
          }
          inp.dispatchEvent(new Event("input"));
        }
        $("browse-modal")?.classList.add("hidden");
      };
    });
  }

  document.querySelectorAll("[data-browse-for]").forEach((btn) => {
    btn.addEventListener("click", () => {
      _browseTargetId = btn.dataset.browseFor || "";
      _browseAppend = btn.dataset.browseAppend === "1";
      $("browse-modal")?.classList.remove("hidden");
      const cur = ($(_browseTargetId)?.value || "").split(",")[0].trim();
      loadBrowseDir(cur && cur.includes("/") || cur.includes("\\") ? cur : "");
    });
  });
  $("btn-browse-up")?.addEventListener("click", () => _browseParent && loadBrowseDir(_browseParent));
  $("btn-browse-close")?.addEventListener("click", () => $("browse-modal")?.classList.add("hidden"));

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

  (async () => {
    await refreshStatus();
    await Promise.all([refreshTensors(), refreshLoras(), refreshTimeline(), refreshGgufLists(), refreshStacks(), refreshEstimate()]);
  })();
})();
