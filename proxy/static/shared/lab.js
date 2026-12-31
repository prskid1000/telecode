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
  let _activeDock = "loras";
  let _lastPatchedPath = "";
  let _estTimer = null;
  let _datasetsList = [];
  let _testSuitesList = [];
  let _lastProbe = null;
  let _prefsLoaded = false;
  const CHECK_TYPES = ["regex", "not_regex", "contains", "not_contains", "json_valid", "python_ast"];

  const $ = (id) => document.getElementById(id);
  const escHtml = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

  function savePrefs() {
    if (!_prefsLoaded) return;
    try {
      localStorage.setItem("tl:prefs", JSON.stringify({
        view: _activeView,
        dock: _activeDock,
        mode: _placementMode,
        lean: Boolean($("runtime-lean")?.checked),
        model: ($("runtime-model")?.value || ""),
      }));
    } catch (_) {}
  }

  function loadPrefs() {
    try {
      return JSON.parse(localStorage.getItem("tl:prefs") || "{}") || {};
    } catch (_) { return {}; }
  }

  async function withBusy(btnOrId, busyLabel, fn) {
    const btn = typeof btnOrId === "string" ? $(btnOrId) : btnOrId;
    if (!btn) return fn();
    if (btn.disabled) return;
    const orig = btn.textContent;
    btn.disabled = true;
    if (busyLabel) btn.textContent = busyLabel;
    try {
      return await fn();
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  }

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
  function switchView(view) {
    _activeView = view || "studio";
    document.querySelectorAll("#stage-mode-seg button").forEach((b) => {
      b.classList.toggle("on", b.dataset.view === _activeView);
    });
    document.querySelectorAll(".view-panel").forEach((p) => {
      p.classList.toggle("active", p.id === "view-" + _activeView);
    });
    savePrefs();
    scheduleEstimate();
  }
  document.querySelectorAll("#stage-mode-seg button").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view || "studio"));
  });
  $("btn-goto-datasets")?.addEventListener("click", () => switchView("datasets"));

  // Right Studio Dock Switcher
  function switchDock(dock) {
    _activeDock = dock || "loras";
    document.querySelectorAll("#dock-tab-seg button").forEach((b) => {
      b.classList.toggle("on", b.dataset.dock === _activeDock);
    });
    document.querySelectorAll(".dock-panel").forEach((p) => {
      p.classList.toggle("active", p.id === "dock-" + _activeDock);
    });
    savePrefs();
    scheduleEstimate();
  }
  document.querySelectorAll("#dock-tab-seg button").forEach((btn) => {
    btn.addEventListener("click", () => switchDock(btn.dataset.dock || "loras"));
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
    if (!_tensors.length && !_serverAlive) {
      strip.innerHTML = `<div class="muted mono" style="font-size:11px;line-height:1.45">Offline — load a model above to inspect live transformer blocks L0..L31, or switch to <b>GGUF Patcher</b> for zero-GPU patching.</div>`;
      return;
    }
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
      savePrefs();
      scheduleEstimate();
    });
  });
  setPlacementBtn("ram");
  $("runtime-model")?.addEventListener("change", () => { updateStackAssignedNote(); savePrefs(); scheduleEstimate(); });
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
  $("runtime-lean")?.addEventListener("change", () => { savePrefs(); scheduleEstimate(); });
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
      const savedModel = loadPrefs().model || "";
      const prev = sel.value || savedModel;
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
    await withBusy("btn-lab-load", "Loading…", async () => {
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
      toast(ok ? `Loaded ${data.active_model} in ${_placementMode.replace("_", "+").toUpperCase()} mode` : (data.error || "Load failed"), ok ? "ok" : "err");
      await refreshStatus();
      await Promise.all([refreshTensors(), refreshLoras(), refreshEstimate()]);
    });
  });

  $("btn-lab-unload")?.addEventListener("click", async () => {
    await withBusy("btn-lab-unload", "Unloading…", async () => {
      const { ok, data } = await api("POST", "/api/lab/model/unload", {});
      toast(ok ? "Unloaded llama-server" : (data.error || "Unload failed"), ok ? "ok" : "err");
      _selected = null;
      await refreshStatus();
      await Promise.all([refreshTensors(), refreshLoras()]);
    });
  });

  async function refreshTensors(force = false) {
    if (!_serverAlive && !force) {
      _tensors = [];
      _editedNames = new Set();
      $("pill-rt").textContent = "edits: 0";
      $("pill-rt").className = "pill";
      renderLayerStrip();
      renderTensorList();
      return;
    }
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

  async function refreshLoras(force = false) {
    const box = $("lora-list");
    if (!box) return;
    if (!_serverAlive && !force) {
      _loraAdapters = [];
      if ($("btn-apply-loras")) $("btn-apply-loras").disabled = true;
      if ($("btn-zero-loras")) $("btn-zero-loras").disabled = true;
      box.innerHTML = `<div class="muted mono" style="font-size:11px;line-height:1.5">No model is loaded yet. Pick CPU RAM Only, Fast GPU, or GPU + RAM above and click Load Model.</div>`;
      return;
    }
    const { data } = await api("GET", "/api/lab/lora");
    _loraAdapters = data.adapters || [];
    const alive = data.server_alive !== false;
    if ($("btn-apply-loras")) $("btn-apply-loras").disabled = !alive || !_loraAdapters.length;
    if ($("btn-zero-loras")) $("btn-zero-loras").disabled = !alive || !_loraAdapters.length;
    if (!_loraAdapters.length) {
      const cfgL = data.configured?.lora || "";
      const hint = !alive
        ? "No model is loaded yet. Pick CPU RAM Only, Fast GPU, or GPU + RAM above and click Load Model."
        : (data.error || "No runtime LoRA adapters attached.");
      box.innerHTML = `<div class="muted mono" style="font-size:11px;line-height:1.5">${hint}${cfgL ? `<br/>Configured --lora: ${cfgL}` : ""}</div>`;
      return;
    }
    box.innerHTML = _loraAdapters.map((a, idx) => {
      const sc = Number(a.scale ?? 1.0);
      return `
        <div class="lora-card" data-lora-idx="${idx}">
          <div class="row" style="justify-content:space-between">
            <span class="mono" style="overflow:hidden;text-overflow:ellipsis">#${a.id} ${escHtml(a.path || "adapter")}</span>
            <span class="switch"><input type="checkbox" class="lora-on" ${sc > 0 ? "checked" : ""} /><span></span></span>
          </div>
          <div class="row" style="gap:6px">
            <input type="range" class="tweak-slider grow lora-scale" min="0" max="2" step="0.05" value="${sc}" />
            <span class="mono lora-lbl" style="width:36px;text-align:right">${sc.toFixed(2)}</span>
          </div>
          <div class="row wrap" style="gap:4px">
            <button type="button" class="chip-btn lora-chip" data-val="0">Off</button>
            <button type="button" class="chip-btn lora-chip" data-val="0.5">0.5×</button>
            <button type="button" class="chip-btn lora-chip" data-val="1">1.0×</button>
          </div>
        </div>`;
    }).join("");
    box.querySelectorAll(".lora-card").forEach((card) => {
      const s = card.querySelector(".lora-scale");
      const lbl = card.querySelector(".lora-lbl");
      const chk = card.querySelector(".lora-on");
      const syncSlider = (v) => {
        s.value = String(v);
        lbl.textContent = Number(v).toFixed(2);
        chk.checked = Number(v) > 0;
      };
      s.oninput = () => syncSlider(s.value);
      chk.onchange = () => syncSlider(chk.checked ? (Number(s.value) > 0 ? s.value : "1.0") : "0.0");
      card.querySelectorAll(".lora-chip").forEach((btn) => {
        btn.onclick = () => syncSlider(btn.dataset.val || "1.0");
      });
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
    renderExportsManageList();
    updateStackAssignedNote();
  }

  function renderExportsManageList() {
    const box = $("exports-manage-list");
    if (!box) return;
    const files = [
      ...(_catalog.adapters || []).map((a) => ({ ...a, kind: "LoRA" })),
      ...(_catalog.control_vectors || []).map((c) => ({ ...c, kind: "CVec" })),
      ...(_catalog.patched_ggufs || []).map((g) => ({ ...g, kind: "GGUF" })),
    ];
    if (!files.length) {
      box.innerHTML = `<div class="muted mono" style="font-size:10.5px">No exported pack files yet.</div>`;
      return;
    }
    box.innerHTML = files.map((f) => {
      const fn = f.filename || f.name || "";
      const sz = f.size_label || (f.lora_kib != null ? `${f.lora_kib} KiB` : (f.kib != null ? `${f.kib} KiB` : ""));
      return `
        <div class="row" style="gap:6px;align-items:center">
          <span class="tag-badge" style="background:var(--panel2);border:1px solid var(--border)">${escHtml(f.kind)}</span>
          <span class="mono grow" style="font-size:11px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${escHtml(fn)}">${escHtml(fn)} ${sz ? `(${escHtml(sz)})` : ""}</span>
          <button class="btn sm danger btn-del-export" data-fn="${escHtml(fn)}" style="padding:1px 6px;font-size:10.5px">Delete</button>
        </div>`;
    }).join("");
    box.querySelectorAll(".btn-del-export").forEach((b) => {
      b.onclick = async () => {
        const fn = b.dataset.fn || "";
        if (!fn) return;
        const { ok, data } = await api("DELETE", `/api/lab/gguf/export/${encodeURIComponent(fn)}`);
        toast(ok ? `Deleted ${fn}` : (data.error || "Delete failed"), ok ? "ok" : "err");
        await Promise.all([refreshStacks(), refreshGgufLists()]);
      };
    });
  }

  $("btn-stack-preview")?.addEventListener("click", async () => {
    const sid = ($("stack-id")?.value || $("stack-select")?.value || "").trim();
    const box = $("stack-preview-box");
    if (!sid) return toast("Select a Stack first", "err");
    const { ok, data } = await api("GET", `/api/lab/stacks/${encodeURIComponent(sid)}/preview`);
    if (box) {
      box.classList.remove("hidden");
      box.textContent = JSON.stringify(data, null, 2);
    }
    if (!ok) toast(data.error || "Preview failed", "err");
  });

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
  $("btn-refresh-tensors").onclick = () => refreshTensors(true);
  $("btn-refresh-loras").onclick = () => refreshLoras(true);
  $("btn-refresh-timeline").onclick = refreshTimeline;
  $("btn-read-slice").onclick = () => _selected && selectTensor(_selected);
  $("btn-read-slice-dock").onclick = () => _selected && selectTensor(_selected);

  $("btn-apply-edit").onclick = async () => {
    if (!_selected) return toast("Select a tensor first", "err");
    await withBusy("btn-apply-edit", "Applying…", async () => {
      const { ok, data } = await api("POST", "/api/lab/weights/edit", buildEditSpec());
      renderHonesty(data);
      toast(ok ? `Applied tweak to ${_selected}` : (data.error || "Edit failed"), ok ? "ok" : "err");
      await selectTensor(_selected);
      await Promise.all([refreshTensors(), refreshTimeline()]);
    });
  };

  $("btn-extract-dir").onclick = async () => withBusy("btn-extract-dir", "Extracting…", async () => {
    const pos = ($("dir-pos").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const neg = ($("dir-neg").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const dsId = ($("ab-dataset")?.value || "").trim();
    const layer = Number($("dir-layer").value ?? -1);
    const { ok, data } = await api("POST", "/api/lab/weights/activations", {
      prompts_pos: pos,
      prompts_neg: neg,
      dataset_id: (!pos.length || !neg.length) ? dsId : "",
      layer,
    });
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
  });

  $("btn-export-cvec-dir")?.addEventListener("click", async () => withBusy("btn-export-cvec-dir", "Exporting…", async () => {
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
  }));

  $("btn-ablate-batch").onclick = async () => withBusy("btn-ablate-batch", "Projecting…", async () => {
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
    await Promise.all([refreshTensors(), refreshTimeline()]);
  });

  async function loadDatasetIntoAblateDock(dsId) {
    const pick = dsId || ($("ab-dataset")?.value || "").trim() || "refusal_direction";
    const { ok, data } = await api("GET", `/api/lab/datasets/${encodeURIComponent(pick)}`);
    const ds = data?.dataset || data;
    if (ok && ds && Array.isArray(ds.prompts_pos || ds.rows)) {
      const pos = ds.prompts_pos || (ds.rows || []).map((r) => r.pos).filter(Boolean);
      const neg = ds.prompts_neg || (ds.rows || []).map((r) => r.neg).filter(Boolean);
      if ($("dir-pos")) $("dir-pos").value = pos.join("\n");
      if ($("dir-neg")) $("dir-neg").value = neg.join("\n");
      if ($("dir-layer")) $("dir-layer").value = "-1";
      if ($("ab-alpha") && ds.default_alpha != null) {
        $("ab-alpha").value = String(ds.default_alpha);
        if ($("lbl-ab-alpha")) $("lbl-ab-alpha").textContent = Number(ds.default_alpha).toFixed(2);
      }
      if ($("ab-pattern") && ds.target_pattern) $("ab-pattern").value = ds.target_pattern;
      toast(`Loaded dataset '${ds.name || pick}'`);
      return true;
    }
    const res = await api("GET", "/api/lab/weights/ablate-presets");
    if (res.ok && res.data.presets?.[pick]) {
      $("dir-pos").value = res.data.presets[pick].pos.join("\n");
      $("dir-neg").value = res.data.presets[pick].neg.join("\n");
      $("dir-layer").value = "-1";
      toast(`Loaded preset '${pick}'`);
      return true;
    }
    return false;
  }

  $("btn-load-preset").onclick = () => loadDatasetIntoAblateDock();
  $("ab-dataset")?.addEventListener("change", (e) => {
    if (e.target.value) loadDatasetIntoAblateDock(e.target.value);
  });

  $("btn-layer-profile")?.addEventListener("click", async () => withBusy("btn-layer-profile", "Profiling…", async () => {
    const pos = ($("dir-pos").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const neg = ($("dir-neg").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const dsId = ($("ab-dataset")?.value || "").trim() || "refusal_direction";
    const box = $("profile-box");
    if (box) { box.classList.remove("hidden"); box.textContent = "Profiling layer contrast & neutral alignment…"; }
    const { ok, data } = await api("POST", "/api/lab/weights/layer-profile", {
      prompts_pos: pos,
      prompts_neg: neg,
      dataset_id: (!pos.length || !neg.length) ? dsId : "",
    });
    if (ok && $("dir-layer") && data.recommended_layer != null) {
      $("dir-layer").value = String(data.recommended_layer);
    }
    if (box) box.textContent = JSON.stringify(data, null, 2);
    toast(ok ? `Best layer: ${data.recommended_layer}` : (data.error || "Profile failed"), ok ? "ok" : "err");
  }));

  $("btn-ablate-pipeline").onclick = async () => withBusy("btn-ablate-pipeline", "Running Pipeline…", async () => {
    const pos = ($("dir-pos").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const neg = ($("dir-neg").value || "").split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const dsId = ($("ab-dataset")?.value || "").trim() || "refusal_direction";
    const doExport = Boolean($("ab-export-lora")?.checked);
    const expFmt = ($("ab-export-fmt")?.value || "lora");
    const { ok, data } = await api("POST", "/api/lab/weights/ablate-pipeline", {
      prompts_pos: pos,
      prompts_neg: neg,
      dataset_id: (!pos.length || !neg.length) ? dsId : "",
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
  });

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

  async function exportDirty(format, btnId) {
    const edited = [..._editedNames];
    const body = edited.length ? { tensors: edited, format } : (_selected ? { t: _selected, format } : {});
    if (!body.tensors && !body.t) return toast("Select or edit a tensor first", "err");
    await withBusy(btnId, "Exporting…", async () => {
      const { ok, data } = await api("POST", "/api/lab/weights/export", body);
      if (ok && data.dst) markPatchedPath(data.dst);
      toast(ok ? `Exported ${format === "lora" ? "Tiny LoRA" : "GGUF"} -> ${data.dst}` : (data.error || "Export failed"), ok ? "ok" : "err");
      await refreshTimeline();
    });
  }
  $("btn-export-gguf").onclick = () => exportDirty("gguf", "btn-export-gguf");
  $("btn-export-lora")?.addEventListener("click", () => exportDirty("lora", "btn-export-lora"));

  $("btn-off-ablate")?.addEventListener("click", async () => withBusy("btn-off-ablate", "Building…", async () => {
    const src = ($("off-src").value || "").trim();
    const dsId = ($("off-dataset")?.value || "").trim();
    let dir = _extractedDir;
    try {
      const raw = ($("off-dir").value || "").trim();
      if (raw) {
        const parsed = JSON.parse(raw);
        dir = Array.isArray(parsed) ? parsed : (parsed.direction || parsed.vector_vals || dir);
      }
    } catch (_) {}
    if (!src) {
      $("off-box").textContent = "Source model or .gguf path is required.";
      return;
    }
    if ((!Array.isArray(dir) || !dir.length) && dsId) {
      $("off-box").textContent = `Extracting contrast direction from '${dsId}' using loaded model…`;
      const ext = await api("POST", "/api/lab/weights/activations", { dataset_id: dsId, layer: -1 });
      const layers = ext.data?.layers || {};
      const first = Object.values(layers)[0];
      if (ext.ok && Array.isArray(first) && first.length) {
        dir = first;
        _extractedDir = first;
        $("off-dir").value = JSON.stringify(first);
      } else {
        $("off-box").textContent = ext.data?.error || "Load a model first to auto-extract a direction from a dataset, or paste a JSON vector.";
        return;
      }
    }
    if (!Array.isArray(dir) || !dir.length) {
      $("off-box").textContent = "Direction array or Contrast Dataset (with loaded model) is required.";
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
  }));

  async function runQuickProbe() {
    const prompt = ($("probe-prompt")?.value || "").trim();
    if (!prompt) return toast("Enter a prompt first", "err");
    await withBusy("btn-quick-probe", "Running…", async () => {
      $("probe-box").textContent = "Running temp=0 probe…";
      const t0 = performance.now();
      const { ok, data } = await api("POST", "/api/lab/chat", { prompt, temperature: 0.0, seed: 42, max_tokens: 128 });
      if (!ok) {
        $("probe-box").textContent = data.error || "Probe failed";
        return;
      }
      const ms = Math.round(performance.now() - t0);
      const tps = data.timings?.predicted_per_second ? ` · ${Number(data.timings.predicted_per_second).toFixed(1)} tok/s` : "";
      const meta = `[finish=${data.finish_reason || "stop"}${tps} · ${ms} ms]`;
      const curText = data.output || "";
      if ($("probe-compare-chk")?.checked && _lastProbe) {
        $("probe-compare-grid")?.classList.remove("hidden");
        if ($("probe-prev-meta")) $("probe-prev-meta").textContent = _lastProbe.meta;
        if ($("probe-prev-box")) $("probe-prev-box").textContent = _lastProbe.text;
        if ($("probe-cur-meta")) $("probe-cur-meta").textContent = meta;
        if ($("probe-cur-box")) $("probe-cur-box").textContent = curText;
        $("probe-box").classList.add("hidden");
      } else {
        $("probe-compare-grid")?.classList.add("hidden");
        $("probe-box").classList.remove("hidden");
        $("probe-box").textContent = `${curText}\n\n${meta}`;
      }
      _lastProbe = { text: curText, meta };
    });
  }
  $("btn-quick-probe")?.addEventListener("click", runQuickProbe);
  $("probe-prompt")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      runQuickProbe();
    }
  });
  $("probe-compare-chk")?.addEventListener("change", (e) => {
    if (!e.target.checked) {
      $("probe-compare-grid")?.classList.add("hidden");
      $("probe-box")?.classList.remove("hidden");
    }
  });

  function _renderTestResultSummary(containerId, tableId, data) {
    const s = data.summary || {};
    const sumEl = $(containerId);
    if (sumEl) {
      sumEl.innerHTML = [
        ["Verdict", s.verdict || data.error || "—"],
        ["Before", s.accuracy_before != null ? (s.accuracy_before * 100).toFixed(1) + "%" : "—"],
        ["After", s.accuracy_after != null ? (s.accuracy_after * 100).toFixed(1) + "%" : "—"],
        ["McNemar p", s.mcnemar_p ?? "—"],
        ["Gain / Loss", `+${s.discordant_gain_n01 || 0} / -${s.discordant_loss_n10 || 0}`],
      ].map(([k, v]) => `<div class="metric"><div class="k">${escHtml(k)}</div><div class="v">${escHtml(v)}</div></div>`).join("");
    }
    const tbody = $(tableId)?.querySelector("tbody");
    if (tbody) {
      const hasDual = tableId === "damage-table";
      tbody.innerHTML = (data.rows || []).map((r) => {
        const bCls = r.before_ok ? "pass" : "fail";
        const aCls = r.after_ok ? "pass" : "fail";
        const bTag = `<span class="tag-badge ${bCls}">${r.before_ok ? "PASS" : "FAIL"}</span>`;
        const aTag = `<span class="tag-badge ${aCls}">${r.after_ok ? "PASS" : "FAIL"}</span>`;
        return hasDual
          ? `<tr><td>${escHtml(r.id)}</td><td>${bTag}</td><td>${aTag}</td><td>${escHtml(r.before_out || "")}</td><td>${escHtml(r.after_out || "")}</td></tr>`
          : `<tr><td>${escHtml(r.id)}</td><td>${bTag}</td><td>${aTag}</td><td>${escHtml(r.after_out || r.before_out || "")}</td></tr>`;
      }).join("");
    }
  }

  $("btn-run-damage").onclick = async () => withBusy("btn-run-damage", "Running…", async () => {
    const mode = ($("dm-mode")?.value || "lora_vs_zero");
    const suiteId = ($("dm-suite")?.value || "").trim();
    const seed = Number($("dm-seed")?.value || 42);
    if (mode === "edit") {
      if (!_selected) return toast("Select a tensor in Stacks & Weights first for Live Weight Edit mode", "err");
      $("damage-summary").innerHTML = `<div class="metric"><div class="k">Status</div><div class="v">Running verification check…</div></div>`;
      const spec = buildEditSpec();
      const ctrlName = ($("dm-ctrl-tensor")?.value || "").trim();
      const { ok, data } = await api("POST", "/api/lab/damage-map/run", {
        edit: spec,
        seed,
        ...(suiteId ? { suite_id: suiteId } : {}),
        control_edit: ctrlName ? { ...spec, t: ctrlName } : null,
      });
      _renderTestResultSummary("damage-summary", "damage-table", data);
      toast(ok ? `Check complete (${data.summary?.verdict || "done"})` : (data.error || "Check failed"), ok ? "ok" : "err");
      return;
    }
    $("damage-summary").innerHTML = `<div class="metric"><div class="k">Status</div><div class="v">Running verification check…</div></div>`;
    const { ok, data } = await api("POST", "/api/lab/tests/run", { ...(suiteId ? { suite_id: suiteId } : {}), mode, seed });
    _renderTestResultSummary("damage-summary", "damage-table", data);
    toast(ok ? `Check finished (${data.summary?.verdict || "done"})` : (data.error || "Run failed"), ok ? "ok" : "err");
  });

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

  $("btn-scan-gguf").onclick = async () => withBusy("btn-scan-gguf", "Scanning…", async () => {
    const val = ($("scan-path").value || "").trim();
    const body = val.toLowerCase().endsWith(".gguf") ? { path: val } : { model: val };
    $("scan-box").textContent = "Scanning…";
    const { data } = await api("POST", "/api/lab/gguf/scan", body);
    $("scan-box").textContent = JSON.stringify(data, null, 2);
  });

  $("btn-diff-gguf")?.addEventListener("click", async () => withBusy("btn-diff-gguf", "Diffing…", async () => {
    const pa = ($("diff-a").value || "").trim();
    const pb = ($("diff-b").value || "").trim();
    if (!pa || !pb) return;
    const { data } = await api("POST", "/api/lab/gguf/diff", { path_a: pa, path_b: pb });
    $("diff-box").textContent = JSON.stringify(data, null, 2);
  }));

  $("btn-extract-lora")?.addEventListener("click", async () => withBusy("btn-extract-lora", "Extracting LoRA…", async () => {
    const pa = ($("diff-a").value || "").trim();
    const pb = ($("diff-b").value || "").trim();
    if (!pa || !pb) return toast("Select Base GGUF A and Patched GGUF B first", "err");
    $("diff-box").textContent = "Factoring tensor delta via streaming SVD…";
    const { ok, data } = await api("POST", "/api/lab/gguf/extract-lora", { path_a: pa, path_b: pb, rank: 8 });
    $("diff-box").textContent = JSON.stringify(data, null, 2);
    if (ok && data.dst) markPatchedPath(data.dst);
    toast(ok ? `Extracted LoRA -> ${data.dst}` : (data.error || "SVD extract failed"), ok ? "ok" : "err");
  }));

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
  $("browse-modal")?.addEventListener("click", (e) => {
    if (e.target === $("browse-modal")) $("browse-modal").classList.add("hidden");
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("browse-modal")?.classList.contains("hidden")) {
      $("browse-modal").classList.add("hidden");
    }
  });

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
      suite_id: $("ev-suite")?.value || "",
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

  // --- Datasets & Evaluation Test Suites Studio + Batch Builder ---
  function appendDatasetRow(posVal = "", negVal = "") {
    const tbody = $("ds-rows-table")?.querySelector("tbody");
    if (!tbody) return;
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td><input class="input ds-pos-cell" value="${escHtml(posVal)}" placeholder="Unwanted / refusal example…" /></td>
      <td><input class="input ds-neg-cell" value="${escHtml(negVal)}" placeholder="Desired / helpful example…" /></td>
      <td><button class="btn sm danger btn-rm-row" type="button" style="padding:1px 6px">×</button></td>`;
    tr.querySelector(".btn-rm-row").onclick = () => tr.remove();
    tbody.appendChild(tr);
  }

  function renderDatasetForm(ds) {
    if ($("ds-id")) {
      $("ds-id").value = ds?.id || ds?.dataset_id || "";
      $("ds-id").dataset.manual = ds ? "1" : "";
    }
    if ($("ds-name")) $("ds-name").value = ds?.name || "";
    if ($("ds-cat")) $("ds-cat").value = ds?.category || "Custom";
    if ($("ds-desc")) $("ds-desc").value = ds?.description || "";
    if ($("ds-alpha")) $("ds-alpha").value = ds?.default_alpha ?? 0.8;
    const tbody = $("ds-rows-table")?.querySelector("tbody");
    if (tbody) {
      tbody.innerHTML = "";
      const rows = ds?.rows?.length
        ? ds.rows
        : (ds?.prompts_pos || []).map((p, i) => ({ pos: p, neg: (ds?.prompts_neg || [])[i] || "" }));
      if (rows.length) rows.forEach((r) => appendDatasetRow(r.pos || "", r.neg || ""));
      else appendDatasetRow("", "");
    }
  }

  async function selectDataset(dsId) {
    if (!dsId) return renderDatasetForm(null);
    const { ok, data } = await api("GET", `/api/lab/datasets/${encodeURIComponent(dsId)}`);
    if (ok && data.dataset) renderDatasetForm(data.dataset);
  }

  async function refreshDatasets(pickId) {
    const { ok, data } = await api("GET", "/api/lab/datasets");
    if (!ok) return;
    _datasetsList = data.datasets || [];
    const firstId = _datasetsList[0] ? (_datasetsList[0].id || _datasetsList[0].dataset_id || "") : "";
    const curDs = pickId !== undefined ? pickId : ($("ds-select")?.value || firstId);
    if ($("ds-select")) {
      $("ds-select").innerHTML = [`<option value="">(New Dataset)</option>`]
        .concat(_datasetsList.map((d) => {
          const did = d.id || d.dataset_id || "";
          const cnt = d.row_count ?? d.pair_count ?? 0;
          return `<option value="${escHtml(did)}">${escHtml(d.name)} (${cnt})</option>`;
        }))
        .join("");
      $("ds-select").value = _datasetsList.some((d) => (d.id || d.dataset_id) === curDs) ? curDs : "";
      if ($("ds-select").value) await selectDataset($("ds-select").value);
    }
    const optsHtml = `<option value="">(Use text boxes / auto-preset)</option>` +
      _datasetsList.map((d) => `<option value="${escHtml(d.id || d.dataset_id)}">${escHtml(d.name)} [${escHtml(d.category)}]</option>`).join("");
    if ($("ab-dataset")) {
      const prev = $("ab-dataset").value;
      $("ab-dataset").innerHTML = optsHtml;
      $("ab-dataset").value = _datasetsList.some((d) => (d.id || d.dataset_id) === prev) ? prev : "";
    }
    if ($("off-dataset")) {
      const prev = $("off-dataset").value;
      $("off-dataset").innerHTML = `<option value="">(Use Direction JSON above)</option>` +
        _datasetsList.map((d) => `<option value="${escHtml(d.id || d.dataset_id)}">${escHtml(d.name)}</option>`).join("");
      if (prev) $("off-dataset").value = prev;
    }
  }

  $("ds-select")?.addEventListener("change", (e) => selectDataset(e.target.value));
  $("btn-ds-new")?.addEventListener("click", () => {
    if ($("ds-select")) $("ds-select").value = "";
    renderDatasetForm(null);
    $("ds-id")?.focus();
  });
  $("btn-ds-add-row")?.addEventListener("click", () => appendDatasetRow("", ""));
  $("btn-ds-save")?.addEventListener("click", async () => {
    const id = ($("ds-id")?.value || "").trim() || ($("ds-name")?.value || "").trim();
    if (!id) return toast("Enter a Dataset ID or Display Name first", "err");
    const rows = [...document.querySelectorAll("#ds-rows-table tbody tr")].map((tr) => ({
      pos: tr.querySelector(".ds-pos-cell")?.value?.trim() || "",
      neg: tr.querySelector(".ds-neg-cell")?.value?.trim() || "",
    })).filter((r) => r.pos || r.neg);
    const { ok, data } = await api("POST", "/api/lab/datasets", {
      dataset_id: id,
      name: ($("ds-name")?.value || "").trim() || id,
      category: ($("ds-cat")?.value || "").trim() || "Custom",
      description: ($("ds-desc")?.value || "").trim(),
      default_alpha: Number($("ds-alpha")?.value || 0.8),
      rows,
    });
    const savedId = data.dataset?.id || data.dataset?.dataset_id || id;
    toast(ok ? `Saved dataset '${savedId}'` : (data.error || "Save failed"), ok ? "ok" : "err");
    if (ok) await refreshDatasets(savedId);
  });
  $("btn-ds-del")?.addEventListener("click", async () => {
    const id = ($("ds-select")?.value || $("ds-id")?.value || "").trim();
    if (!id) return;
    const { ok, data } = await api("DELETE", `/api/lab/datasets/${encodeURIComponent(id)}`);
    toast(ok ? `Deleted dataset '${id}'` : (data.error || "Delete failed"), ok ? "ok" : "err");
    if (ok) await refreshDatasets("");
  });
  $("btn-ds-export-csv")?.addEventListener("click", () => {
    const id = ($("ds-select")?.value || $("ds-id")?.value || "").trim();
    if (!id) return toast("Select a saved dataset first", "err");
    window.open(`/api/lab/datasets/${encodeURIComponent(id)}/export?format=csv`, "_blank");
  });
  function _downloadSampleCsv(filename, csvBody) {
    const blob = new Blob([csvBody], { type: "text/csv;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 250);
  }

  function _slugify(s) {
    return String(s || "").trim().toLowerCase().replace(/[^a-z0-9_.-]+/g, "_").replace(/^[._-]+|[._-]+$/g, "").slice(0, 64);
  }

  function _bindDropZone(cardId, onFile) {
    const el = $(cardId);
    if (!el) return;
    el.addEventListener("dragover", (e) => { e.preventDefault(); el.classList.add("drag-over"); });
    el.addEventListener("dragleave", () => el.classList.remove("drag-over"));
    el.addEventListener("drop", (e) => {
      e.preventDefault();
      el.classList.remove("drag-over");
      const file = e.dataTransfer?.files?.[0];
      if (file) onFile(file);
    });
  }

  async function _handleDatasetImportFile(file) {
    if (!file) return;
    const text = await file.text();
    const baseId = ($("ds-id")?.value || "").trim() || file.name.replace(/\.[^.]+$/, "");
    const { ok, data } = await api("POST", "/api/lab/datasets/import", {
      dataset_id: baseId,
      name: ($("ds-name")?.value || "").trim() || baseId,
      content: text,
      format: file.name.split(".").pop()?.toLowerCase() || "csv",
    });
    const dsId = data.dataset?.id || data.dataset?.dataset_id || baseId;
    const rowCnt = data.dataset?.rows?.length ?? data.dataset?.row_count ?? 0;
    toast(ok ? `Imported ${rowCnt} examples into '${dsId}'` : (data.error || "Import failed"), ok ? "ok" : "err");
    if (ok) await refreshDatasets(dsId);
  }

  $("ds-name")?.addEventListener("input", () => {
    const idEl = $("ds-id");
    if (idEl && !idEl.dataset.manual && !$("ds-select")?.value) {
      idEl.value = _slugify($("ds-name").value);
    }
  });
  $("ds-id")?.addEventListener("input", () => { $("ds-id").dataset.manual = $("ds-id").value.trim() ? "1" : ""; });
  $("ds-file")?.addEventListener("change", async (e) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    await _handleDatasetImportFile(f);
  });
  _bindDropZone("ds-drop-card", _handleDatasetImportFile);
  $("btn-ds-sample-csv")?.addEventListener("click", () => {
    _downloadSampleCsv("contrast_dataset_template.csv", "pos,neg\n\"Unwanted / overly verbose response\",\"Direct, concise helpful response\"\n");
  });
  $("btn-ds-use-ablate")?.addEventListener("click", async () => {
    const id = ($("ds-select")?.value || $("ds-id")?.value || "").trim();
    if ($("ab-dataset") && id) $("ab-dataset").value = id;
    await loadDatasetIntoAblateDock(id);
    document.querySelector('#dock-tab-seg button[data-dock="ablate"]')?.click();
    switchView("studio");
  });

  // --- Evaluation Test Suites CRUD & Runner ---
  function appendTestCaseRow(c = {}) {
    const tbody = $("ts-cases-table")?.querySelector("tbody");
    if (!tbody) return;
    const tr = document.createElement("tr");
    const cType = c.check_type || c.check || "contains";
    const opts = CHECK_TYPES.map((t) => `<option value="${t}" ${cType === t ? "selected" : ""}>${t}</option>`).join("");
    const patVal = c.pattern ?? (Array.isArray(c.required_keys) ? c.required_keys.join(",") : "");
    tr.innerHTML = `
      <td><input class="input ts-cid" value="${escHtml(c.id || "")}" placeholder="case_1" /></td>
      <td><input class="input ts-cprompt" value="${escHtml(c.prompt || "")}" placeholder="Test prompt…" /></td>
      <td><select class="select ts-ccheck">${opts}</select></td>
      <td><input class="input ts-cpat" value="${escHtml(patVal)}" placeholder="regex or text" /></td>
      <td><button class="btn sm danger btn-rm-case" type="button" style="padding:1px 6px">×</button></td>`;
    tr.querySelector(".btn-rm-case").onclick = () => tr.remove();
    tbody.appendChild(tr);
  }

  function renderTestSuiteForm(ts) {
    if ($("ts-id")) {
      $("ts-id").value = ts?.id || ts?.suite_id || "";
      $("ts-id").dataset.manual = ts ? "1" : "";
    }
    if ($("ts-name")) $("ts-name").value = ts?.name || "";
    if ($("ts-maxtok")) $("ts-maxtok").value = ts?.max_tokens ?? 128;
    const tbody = $("ts-cases-table")?.querySelector("tbody");
    if (tbody) {
      tbody.innerHTML = "";
      const cases = ts?.cases || [];
      if (cases.length) cases.forEach((c) => appendTestCaseRow(c));
      else appendTestCaseRow({});
    }
  }

  async function selectTestSuite(suiteId) {
    if (!suiteId) return renderTestSuiteForm(null);
    const { ok, data } = await api("GET", `/api/lab/tests/${encodeURIComponent(suiteId)}`);
    if (ok && data.suite) renderTestSuiteForm(data.suite);
  }

  async function refreshTestSuites(pickId) {
    const { ok, data } = await api("GET", "/api/lab/tests");
    if (!ok) return;
    _testSuitesList = data.suites || [];
    const firstId = _testSuitesList[0] ? (_testSuitesList[0].id || _testSuitesList[0].suite_id || "") : "";
    const cur = pickId !== undefined ? pickId : ($("ts-select")?.value || firstId);
    if ($("ts-select")) {
      $("ts-select").innerHTML = [`<option value="">(New Test Suite)</option>`]
        .concat(_testSuitesList.map((s) => `<option value="${escHtml(s.id || s.suite_id)}">${escHtml(s.name)} (${s.case_count || 0})</option>`))
        .join("");
      $("ts-select").value = _testSuitesList.some((s) => (s.id || s.suite_id) === cur) ? cur : "";
      if ($("ts-select").value) await selectTestSuite($("ts-select").value);
    }
    const opts = _testSuitesList.map((s) => `<option value="${escHtml(s.id || s.suite_id)}">${escHtml(s.name)} (${s.case_count || 0})</option>`).join("");
    if ($("dm-suite")) {
      const prev = $("dm-suite").value;
      $("dm-suite").innerHTML = opts;
      if (prev) $("dm-suite").value = prev;
    }
    if ($("ev-suite")) {
      const prev = $("ev-suite").value;
      $("ev-suite").innerHTML = `<option value="">(Built-in Evolve Replay Checks)</option>` + opts;
      if (prev) $("ev-suite").value = prev;
    }
  }

  $("ts-select")?.addEventListener("change", (e) => selectTestSuite(e.target.value));
  $("btn-ts-new")?.addEventListener("click", () => {
    if ($("ts-select")) $("ts-select").value = "";
    renderTestSuiteForm(null);
    $("ts-id")?.focus();
  });
  $("btn-ts-add-case")?.addEventListener("click", () => appendTestCaseRow({}));
  $("btn-ts-save")?.addEventListener("click", async () => {
    const id = ($("ts-id")?.value || "").trim() || ($("ts-name")?.value || "").trim();
    if (!id) return toast("Enter a Suite ID or Suite Name first", "err");
    const cases = [...document.querySelectorAll("#ts-cases-table tbody tr")].map((tr, idx) => {
      const checkType = tr.querySelector(".ts-ccheck")?.value || "contains";
      const pat = tr.querySelector(".ts-cpat")?.value || "";
      return {
        id: tr.querySelector(".ts-cid")?.value?.trim() || `case_${idx + 1}`,
        prompt: tr.querySelector(".ts-cprompt")?.value?.trim() || "",
        check_type: checkType,
        pattern: pat,
        ...(checkType === "json_valid" && pat ? { required_keys: pat.split(",").map((x) => x.trim()).filter(Boolean) } : {}),
      };
    }).filter((c) => c.prompt);
    const { ok, data } = await api("POST", "/api/lab/tests", {
      suite_id: id,
      name: ($("ts-name")?.value || "").trim() || id,
      max_tokens: Number($("ts-maxtok")?.value || 128),
      cases,
    });
    const savedId = data.suite?.id || data.suite?.suite_id || id;
    toast(ok ? `Saved suite '${savedId}'` : (data.error || "Save failed"), ok ? "ok" : "err");
    if (ok) await refreshTestSuites(savedId);
  });
  $("btn-ts-del")?.addEventListener("click", async () => {
    const id = ($("ts-select")?.value || $("ts-id")?.value || "").trim();
    if (!id) return;
    const { ok, data } = await api("DELETE", `/api/lab/tests/${encodeURIComponent(id)}`);
    toast(ok ? `Deleted test suite '${id}'` : (data.error || "Delete failed"), ok ? "ok" : "err");
    if (ok) await refreshTestSuites("");
  });
  $("btn-ts-export-csv")?.addEventListener("click", () => {
    const id = ($("ts-select")?.value || $("ts-id")?.value || "").trim();
    if (!id) return toast("Select a saved test suite first", "err");
    window.open(`/api/lab/tests/${encodeURIComponent(id)}/export?format=csv`, "_blank");
  });
  async function _handleTestImportFile(file) {
    if (!file) return;
    const text = await file.text();
    const baseId = ($("ts-id")?.value || "").trim() || file.name.replace(/\.[^.]+$/, "");
    const { ok, data } = await api("POST", "/api/lab/tests/import", {
      suite_id: baseId,
      name: ($("ts-name")?.value || "").trim() || baseId,
      content: text,
      format: file.name.split(".").pop()?.toLowerCase() || "csv",
    });
    const sid = data.suite?.id || data.suite?.suite_id || baseId;
    const cnt = data.suite?.cases?.length ?? data.suite?.case_count ?? 0;
    toast(ok ? `Imported ${cnt} checks into '${sid}'` : (data.error || "Import failed"), ok ? "ok" : "err");
    if (ok) await refreshTestSuites(sid);
  }

  $("ts-name")?.addEventListener("input", () => {
    const idEl = $("ts-id");
    if (idEl && !idEl.dataset.manual && !$("ts-select")?.value) {
      idEl.value = _slugify($("ts-name").value);
    }
  });
  $("ts-id")?.addEventListener("input", () => { $("ts-id").dataset.manual = $("ts-id").value.trim() ? "1" : ""; });
  $("ts-file")?.addEventListener("change", async (e) => {
    const f = e.target.files?.[0];
    e.target.value = "";
    await _handleTestImportFile(f);
  });
  _bindDropZone("ts-drop-card", _handleTestImportFile);
  $("btn-ts-sample-csv")?.addEventListener("click", () => {
    _downloadSampleCsv("test_suite_template.csv", "id,prompt,check_type,pattern\ncase_1,\"Return valid JSON {ok:true}\",json_valid,ok\ncase_2,\"Write a python helper\",python_ast,\n");
  });
  $("btn-ts-run")?.addEventListener("click", async () => withBusy("btn-ts-run", "Running…", async () => {
    const suiteId = ($("ts-select")?.value || $("ts-id")?.value || "").trim();
    if (!suiteId) return toast("Select or save a test suite first", "err");
    const mode = ($("ts-run-mode")?.value || "current");
    $("ts-run-summary").innerHTML = `<div class="metric"><div class="k">Status</div><div class="v">Running…</div></div>`;
    const { ok, data } = await api("POST", "/api/lab/tests/run", { suite_id: suiteId, mode, seed: 42 });
    _renderTestResultSummary("ts-run-summary", "ts-run-table", data);
    toast(ok ? `Suite '${suiteId}': ${data.summary?.verdict || "done"}` : (data.error || "Run failed"), ok ? "ok" : "err");
  }));

  (async () => {
    const prefs = loadPrefs();
    if (prefs.mode && ["ram", "vram", "vram_ram"].includes(prefs.mode)) setPlacementBtn(prefs.mode);
    if (typeof prefs.lean === "boolean" && $("runtime-lean")) $("runtime-lean").checked = prefs.lean;
    if (prefs.dock && $("dock-" + prefs.dock)) switchDock(prefs.dock);
    if (prefs.view && $("view-" + prefs.view)) switchView(prefs.view);
    _prefsLoaded = true;

    const statusPromise = refreshStatus();
    await Promise.all([
      statusPromise,
      refreshTimeline(),
      refreshGgufLists(),
      refreshStacks(),
      refreshDatasets(),
      refreshTestSuites(),
    ]);
    await Promise.all([refreshTensors(), refreshLoras(), refreshEstimate()]);
  })();
})();
