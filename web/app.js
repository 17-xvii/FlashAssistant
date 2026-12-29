/* 单页状态机（import → analyzing → result）与双端统一桥接调用 */
(function () {
  const I = window.Icons;
  const B = window.AppBridge;
  const el = (id) => document.getElementById(id);

  const state = {
    view: "import",
    presets: [],
    currentPresetName: "",
    currentPreset: null,
    currentSchema: null,
    dirty: false,
    files: [],          // Web File 对象列表
    nativeItems: [],    // 安卓选图返回的 {name, size, thumb_url} 列表
    swapPair: false,
    lastResult: null,
    prevMeasured: null, // 上一轮实测值，用于验收收敛对比
    expectVerify: false,
    measurementId: null,
    ignoreRim: false,
    checkedActions: new Set(),
    showFaceZoom: false,
    wakeLock: null,
    recalcTimer: null,
  };

  function showToast(msg) {
    const t = el("toast");
    t.textContent = msg;
    t.classList.remove("hidden");
    clearTimeout(t._timer);
    t._timer = setTimeout(() => t.classList.add("hidden"), 2800);
  }

  function setView(next) {
    state.view = next;
    el("view-wizard").classList.toggle("hidden", next !== "wizard");
    el("view-import").classList.toggle("hidden", next !== "import");
    el("view-analyzing").classList.toggle("hidden", next !== "analyzing");
    el("view-result").classList.toggle("hidden", next !== "result");
    el("bar-wizard").classList.toggle("hidden", next !== "wizard");
    el("bar-import").classList.toggle("hidden", next !== "import");
    el("bar-result").classList.toggle("hidden", next !== "result");
    if (next === "wizard" && window.ShootingWizard) {
      window.ShootingWizard.render();
    }
    if (next === "import") {
      updateWizardSummaryStrip();
    }
    if (next === "result") requestWakeLock();
    else releaseWakeLock();
    window.scrollTo(0, 0);
  }

  function updateWizardSummaryStrip() {
    const strip = el("wizard-summary-strip");
    if (!strip || !window.ShootingWizard) return;
    const sum = window.ShootingWizard.getSummary();
    if (sum && sum.text) {
      strip.textContent = sum.text;
      strip.classList.remove("hidden");
    } else {
      strip.classList.add("hidden");
    }
  }

  async function requestWakeLock() {
    B.setKeepScreenOn(true);
    try {
      if (!B.isAndroid() && "wakeLock" in navigator && !state.wakeLock) {
        state.wakeLock = await navigator.wakeLock.request("screen");
        state.wakeLock.addEventListener("release", () => { state.wakeLock = null; });
      }
    } catch (_) {}
  }

  function releaseWakeLock() {
    B.setKeepScreenOn(false);
    try {
      if (state.wakeLock) {
        state.wakeLock.release();
        state.wakeLock = null;
      }
    } catch (_) {}
  }

  function fmtEV(v, showPlus = true) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    const n = Number(v);
    if (Math.abs(n) < 0.005) return "0.0";
    return (showPlus && n > 0 ? "+" : "") + n.toFixed(1);
  }

  function sevClass(diffAbs) {
    const ad = Math.abs(diffAbs);
    if (ad >= 0.7) return "sev-urgent";
    if (ad >= 0.3) return "sev-recommend";
    if (ad >= 0.15) return "sev-minor";
    return "sev-ok";
  }

  function fileSizeStr(bytes) {
    if (!bytes || bytes <= 0) return "";
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function hasPreviewableImage(name) {
    return /\.(jpe?g|png|webp)$/i.test(name || "");
  }

  // ==================== 预设管理 ====================
  function updateDirtyUI() {
    el("dirty-dot").classList.toggle("hidden", !state.dirty);
    el("drawer-dirty").textContent = state.dirty ? "未保存更改" : "已同步";
  }

  async function loadPresetList(selectName) {
    const data = await B.listPresets();
    state.presets = data.presets || [];
    const sel = el("preset-select");
    sel.innerHTML = "";
    for (const p of state.presets) {
      const opt = document.createElement("option");
      opt.value = p.preset_name;
      opt.textContent = p.display_name || p.preset_name;
      sel.appendChild(opt);
    }
    const target = selectName || state.currentPresetName || data.default || (state.presets[0] && state.presets[0].preset_name);
    if (target) {
      sel.value = target;
      await loadPresetDetail(target, false);
    }
  }

  async function loadPresetDetail(name, triggerRecalc = true) {
    try {
      const data = await B.getPreset(name);
      state.currentPresetName = name;
      state.currentPreset = data.preset;
      state.currentSchema = data.schema;
      state.dirty = false;
      el("preset-select").value = name;
      el("drawer-preset-name").textContent = data.preset.display_name || name;
      el("camera-badge").textContent = (data.preset.camera_profile && data.preset.camera_profile.model) || "Sony A7C";
      updateDirtyUI();
      renderDrawerForm();
      if (window.ShootingWizard) window.ShootingWizard.render();
      if (triggerRecalc && state.measurementId) {
        await recalculateNow();
      }
    } catch (e) {
      showToast(e.message || "加载预设失败");
    }
  }

  function renderDrawerForm() {
    window.PresetEditor.renderForm(
      el("drawer-form"),
      state.currentSchema,
      state.currentPreset,
      (_path, _val, needsRerender) => {
        state.dirty = true;
        updateDirtyUI();
        if (needsRerender) renderDrawerForm();
        if (window.ShootingWizard) window.ShootingWizard.render();
        if (state.measurementId) {
          clearTimeout(state.recalcTimer);
          state.recalcTimer = setTimeout(() => recalculateNow(true), 180);
        }
      }
    );
  }

  function openDrawer() {
    renderDrawerForm();
    el("drawer-backdrop").classList.remove("hidden");
  }

  function closeDrawer() {
    el("drawer-backdrop").classList.add("hidden");
  }

  async function saveOverwrite() {
    try {
      const data = await B.savePreset(state.currentPresetName, state.currentPreset);
      state.currentPreset = data.preset;
      state.currentSchema = data.schema;
      state.dirty = false;
      updateDirtyUI();
      showToast("预设已覆盖保存");
    } catch (e) {
      showToast(e.message || "保存失败");
    }
  }

  async function saveAsNew() {
    const rawName = prompt("请输入新预设英文 ID（仅字母/数字/下划线/短横线）:", `${state.currentPresetName}_custom`);
    if (!rawName) return;
    const disp = prompt("请输入显示名称:", state.currentPreset.display_name || rawName) || rawName;
    const clone = JSON.parse(JSON.stringify(state.currentPreset));
    clone.preset_name = rawName.trim();
    clone.display_name = disp.trim();
    try {
      await B.createPreset(clone.preset_name, clone);
      await loadPresetList(clone.preset_name);
      showToast("已另存为新预设");
    } catch (e) {
      showToast(e.message || "另存失败");
    }
  }

  async function exportPreset() {
    try {
      const res = await B.exportPreset(state.currentPresetName);
      if (B.isAndroid() && res && res.message) showToast(res.message);
    } catch (e) {
      showToast(e.message || "导出失败");
    }
  }

  async function importPresetFile(file) {
    try {
      const txt = await file.text();
      const obj = JSON.parse(txt);
      const data = await B.importPreset(obj);
      await loadPresetList(data.preset.preset_name);
      showToast("预设导入成功");
    } catch (e) {
      showToast(e.message || "JSON 格式无效");
    }
  }

  async function resetPresets() {
    if (!confirm("确认将内置预设恢复出厂默认值？自定义预设会保留。")) return;
    try {
      await B.resetPresets();
      await loadPresetList(state.currentPresetName);
      showToast("已恢复出厂默认预设");
    } catch (e) {
      showToast(e.message || "恢复失败");
    }
  }

  // ==================== 沙盒 ====================
  async function loadSandboxList() {
    const data = await B.listSandbox();
    const list = el("sandbox-list");
    list.innerHTML = "";
    for (const sc of data.scenarios || []) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sandbox-item";
      const t = document.createElement("div");
      t.className = "sandbox-item-title";
      t.textContent = sc.title;
      const d = document.createElement("div");
      d.className = "sandbox-item-desc";
      d.textContent = sc.desc;
      btn.append(t, d);
      btn.addEventListener("click", () => runSandboxScenario(sc.id));
      list.appendChild(btn);
    }
  }

  function effectivePresetForSolve() {
    if (!state.currentPreset) return null;
    const clone = JSON.parse(JSON.stringify(state.currentPreset));
    // 向导粗调记录的三灯功率自动补齐本次会话换算（不标 dirty、不污染磁盘 JSON）
    if (window.ShootingWizard && typeof window.ShootingWizard.getPowers === "function") {
      const wp = window.ShootingWizard.getPowers();
      clone.flash_current_powers = clone.flash_current_powers || {};
      if (!clone.flash_current_powers.key && wp.key) clone.flash_current_powers.key = wp.key;
      if (!clone.flash_current_powers.fill && wp.fill) clone.flash_current_powers.fill = wp.fill;
      if (!clone.flash_current_powers.rim && wp.rim) clone.flash_current_powers.rim = wp.rim;
      return clone;
    }
    return state.currentPreset;
  }

  function buildSolvePayload(extra = {}) {
    const p = effectivePresetForSolve();
    const body = { ignore_rim: Boolean(state.ignoreRim), ...(extra || {}) };
    if (state.dirty || (window.ShootingWizard && window.ShootingWizard.hasPowers && window.ShootingWizard.hasPowers())) {
      body.preset_override = p;
    } else {
      body.preset_name = state.currentPresetName;
    }
    return body;
  }

  async function runSandboxScenario(scenarioId) {
    setView("analyzing");
    const steps = ["读取沙盒参数", "四路线性解耦", "离散机身优化", "实际倍率回代", "生成诊断清单"];
    renderSteps(steps, 0);
    await tickSteps(steps.length, 80);
    const body = buildSolvePayload();
    try {
      const data = await B.runSandbox(scenarioId, body);
      renderResult(data);
    } catch (e) {
      markStepFail(steps, 2, e.message || "沙盒求解失败");
    }
  }

  // ==================== 导入与分析 ====================
  function setSlotPreview(slot, name, size, thumbUrl, webFile) {
    el(`pair-name-${slot}`).textContent = name || "";
    el(`pair-size-${slot}`).textContent = fileSizeStr(size);
    const imgEl = el(`pair-thumb-${slot}`);
    const emptyEl = el(`pair-empty-${slot}`);
    if (thumbUrl) {
      imgEl.src = thumbUrl;
      imgEl.classList.remove("hidden");
      emptyEl.classList.add("hidden");
    } else if (webFile && hasPreviewableImage(name)) {
      imgEl.src = URL.createObjectURL(webFile);
      imgEl.classList.remove("hidden");
      emptyEl.classList.add("hidden");
    } else {
      imgEl.removeAttribute("src");
      imgEl.classList.add("hidden");
      emptyEl.classList.remove("hidden");
    }
  }

  function updateImportPreview() {
    const wrap = el("pair-preview");
    const btn = el("btn-start");
    const items = B.isAndroid() ? state.nativeItems : state.files;

    if (items.length >= 2) {
      const [a, b] = state.swapPair ? [items[1], items[0]] : [items[0], items[1]];
      if (B.isAndroid()) {
        setSlotPreview(1, a.name, a.size, a.thumb_url, null);
        setSlotPreview(2, b.name, b.size, b.thumb_url, null);
      } else {
        setSlotPreview(1, a.name, a.size, "", a);
        setSlotPreview(2, b.name, b.size, "", b);
      }
      wrap.classList.remove("hidden");
      btn.disabled = false;
      btn.textContent = "开始测光";
    } else if (items.length === 1) {
      wrap.classList.add("hidden");
      btn.disabled = false;
      btn.textContent = "单图快速测光（仅诊断）";
    } else {
      wrap.classList.add("hidden");
      btn.disabled = true;
      btn.textContent = "开始测光";
    }
  }

  function handleFiles(fileList) {
    const arr = Array.from(fileList || []).slice(0, 2);
    if (!arr.length) return;
    state.files = arr;
    state.swapPair = false;
    updateImportPreview();
  }

  async function pickImages() {
    if (B.isAndroid()) {
      try {
        const res = await B.pickImagesNative();
        if (res && Array.isArray(res.items) && res.items.length > 0) {
          state.nativeItems = res.items.slice(0, 2);
          state.swapPair = false;
          updateImportPreview();
        }
      } catch (e) {
        showToast(e.message || "选图失败");
      }
    } else {
      el("file-input").click();
    }
  }

  function renderSteps(names, activeIdx) {
    const box = el("step-list");
    box.innerHTML = "";
    names.forEach((n, i) => {
      const row = document.createElement("div");
      row.className = "step-row" + (i < activeIdx ? " done" : i === activeIdx ? " active" : "");
      const dot = document.createElement("span");
      dot.className = "step-dot";
      dot.innerHTML = i < activeIdx ? I.check() : String(i + 1);
      const txt = document.createElement("span");
      txt.textContent = n;
      row.append(dot, txt);
      box.appendChild(row);
    });
  }

  function markStepFail(names, failIdx, msg) {
    const box = el("step-list");
    box.innerHTML = "";
    names.forEach((n, i) => {
      const row = document.createElement("div");
      row.className = "step-row" + (i < failIdx ? " done" : i === failIdx ? " fail" : "");
      const dot = document.createElement("span");
      dot.className = "step-dot";
      dot.innerHTML = i < failIdx ? I.check() : i === failIdx ? I.close() : String(i + 1);
      const txt = document.createElement("span");
      txt.textContent = i === failIdx ? `${n}：${msg}` : n;
      row.append(dot, txt);
      box.appendChild(row);
    });
  }

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  async function tickSteps(count, delay) {
    const rows = el("step-list").querySelectorAll(".step-row");
    for (let i = 0; i < count; i++) {
      await sleep(delay);
      if (rows[i]) {
        rows[i].classList.remove("active");
        rows[i].classList.add("done");
        rows[i].querySelector(".step-dot").innerHTML = I.check();
      }
      if (rows[i + 1]) rows[i + 1].classList.add("active");
    }
  }

  async function startAnalyze() {
    const isAnd = B.isAndroid();
    const count = isAnd ? state.nativeItems.length : state.files.length;
    if (count === 0) return;

    const steps = count === 1
      ? ["读取 RAW / EXIF", "16-bit 线性解码", "识别人脸与人像", "对比当前预设", "生成采样校验图"]
      : ["校验 EXIF 一致性", "16-bit 线性解码", "识别人脸与人像", "解算离散机身参数", "反算三盏灯调档"];

    setView("analyzing");
    renderSteps(steps, 0);

    try {
      const req = isAnd
        ? B.analyzeSelectedNative(state.currentPresetName, state.swapPair, state.ignoreRim, effectivePresetForSolve())
        : (count === 1
            ? B.analyzeSingleWeb(state.files[0], state.currentPresetName)
            : B.analyzePairWeb(state.files[0], state.files[1], state.currentPresetName, state.swapPair, state.ignoreRim));
      await tickSteps(2, 160);
      const data = await req;
      await tickSteps(steps.length, 60);
      renderResult(data);
    } catch (e) {
      markStepFail(steps, 1, e.message || "分析失败");
    }
  }

  async function recalculateNow(useOverride = false) {
    if (!state.measurementId) return;
    const payload = {
      measurement_id: state.measurementId,
      ignore_rim: Boolean(state.ignoreRim),
    };
    const hasWizPow = window.ShootingWizard && window.ShootingWizard.hasPowers && window.ShootingWizard.hasPowers();
    if (useOverride || state.dirty || hasWizPow) payload.preset_override = effectivePresetForSolve();
    else payload.preset_name = state.currentPresetName;
    try {
      const data = await B.recalculate(payload);
      renderResult(data, true);
    } catch (_) {}
  }

  function syncIgnoreRimBtn() {
    const btn = el("btn-toggle-ignore-rim");
    if (!btn) return;
    btn.classList.toggle("active", Boolean(state.ignoreRim));
    btn.setAttribute("aria-pressed", state.ignoreRim ? "true" : "false");
    btn.textContent = state.ignoreRim ? "已暂忽略轮廓光" : "暂忽略轮廓光";
  }

  // ==================== 渲染结果页 ====================
  function renderResult(res, preserveChecked = false) {
    // 仅在点击「再拍一组验收」后的新一轮测光展示收敛对比
    const showCompare = !preserveChecked && state.expectVerify && state.prevMeasured && res.measured && Object.keys(res.measured).length > 0;
    if (!preserveChecked && !state.expectVerify) {
      state.prevMeasured = null;
    }

    state.lastResult = res;
    state.measurementId = res.measurement_id || state.measurementId;
    if (res.measured && typeof res.measured.rim_ignored === "boolean") {
      state.ignoreRim = res.measured.rim_ignored;
    }
    syncIgnoreRimBtn();
    if (!preserveChecked) state.checkedActions.clear();
    state.showFaceZoom = false;

    if (res.camera_model) {
      el("camera-badge").textContent = res.camera_model;
    }

    const banner = el("status-banner");
    banner.className = "status-banner " + (res.status === "ok" ? "is-ok" : res.status === "bad" || res.blocked ? "is-bad" : "is-warn");
    el("status-icon").innerHTML = res.status === "ok" ? I.checkCircle() : res.status === "bad" || res.blocked ? I.error() : I.warn();
    el("status-title").textContent = res.summary || "";
    el("status-sub").textContent = res.subtitle || "";

    const warnBox = el("warnings-stack");
    warnBox.innerHTML = "";
    for (const w of res.warnings || []) {
      const bar = document.createElement("div");
      bar.className = `alert-bar level-${w.level || "bad"}`;
      const t = document.createElement("span");
      t.className = "alert-title";
      t.textContent = w.title || w.code;
      const m = document.createElement("span");
      m.textContent = w.message || "";
      bar.append(t, m);
      warnBox.appendChild(bar);
    }

    const m = res.measured || {};
    const compareSec = el("compare-section");
    if (showCompare) {
      const pm = state.prevMeasured;
      el("compare-grid").innerHTML = `
        <div><div class="compare-prev mono">${fmtEV(pm.bg_ev)} →</div><div class="compare-now mono">${fmtEV(m.bg_ev)}</div><div class="expect-label">背景</div></div>
        <div><div class="compare-prev mono">${fmtEV(pm.shadow_ev)} →</div><div class="compare-now mono">${fmtEV(m.shadow_ev)}</div><div class="expect-label">暗颊</div></div>
        <div><div class="compare-prev mono">${fmtEV(pm.key_ev)} →</div><div class="compare-now mono">${fmtEV(m.key_ev)}</div><div class="expect-label">亮颊</div></div>
        <div><div class="compare-prev mono">${Number(pm.face_contrast ?? 0).toFixed(1)} →</div><div class="compare-now mono">${Number(m.face_contrast ?? 0).toFixed(1)}</div><div class="expect-label">光比</div></div>
      `;
      compareSec.classList.remove("hidden");
      state.expectVerify = false;
    } else if (!preserveChecked) {
      compareSec.classList.add("hidden");
    }

    const hasMeter = Object.keys(m).length > 0;
    el("meter-section").classList.toggle("hidden", !hasMeter);
    el("actions-section").classList.toggle("hidden", !res.actions || res.actions.length === 0);
    el("expect-section").classList.toggle("hidden", !res.expected || Object.keys(res.expected).length === 0);

    if (hasMeter) {
      const grid = el("meter-grid");
      grid.innerHTML = "";
      const rimLabel = m.rim_mode === "relative_lift" ? "轮廓提亮比" : "轮廓";
      const rimVal = m.rim_mode === "relative_lift" ? m.rim_lift_ev : m.rim_ev;
      const items = [
        { cls: "sw-bg", name: "背景", val: m.bg_ev, target: m.bg_target, diff: m.bg_diff },
        { cls: "sw-shadow", name: "暗颊", val: m.shadow_ev, target: m.shadow_target, diff: m.shadow_diff },
        { cls: "sw-key", name: "亮颊", val: m.key_ev, target: m.key_target, diff: m.key_diff },
        { cls: "sw-rim", name: rimLabel, val: rimVal, target: m.rim_target, diff: m.rim_diff },
      ];
      for (const it of items) {
        const cell = document.createElement("div");
        const rimIgnored = it.cls === "sw-rim" && m.rim_ignored;
        cell.className = "meter-cell" + (rimIgnored ? " is-ignored" : "");
        cell.innerHTML = `
          <div class="meter-head"><span class="roi-swatch ${it.cls}"></span>${it.name}</div>
          <div class="meter-val mono">${rimIgnored ? "忽略" : fmtEV(it.val)}</div>
          <div class="meter-diff mono ${rimIgnored ? "" : sevClass(it.diff)}">${rimIgnored ? "本轮暂不参与测算" : `目标 ${fmtEV(it.target)} · 偏差 ${fmtEV(it.diff)}`}</div>
        `;
        grid.appendChild(cell);
      }

      el("ratio-now").textContent = Number(m.face_contrast ?? 0).toFixed(1);
      el("ratio-now").className = "mono " + sevClass((m.face_contrast ?? 0) - (m.target_contrast ?? 0));
      el("ratio-target").textContent = `${Number(m.target_contrast ?? 0).toFixed(1)} EV`;
      const toPct = (ev) => Math.max(0, Math.min(100, ((ev + 3) / 6) * 100));
      el("mk-shadow").style.left = `${toPct(m.shadow_ev ?? 0)}%`;
      el("mk-key").style.left = `${toPct(m.key_ev ?? 0)}%`;
      const bandLeft = toPct(m.shadow_target ?? 0);
      const bandRight = toPct(m.key_target ?? 1.4);
      el("ratio-band").style.left = `${Math.min(bandLeft, bandRight)}%`;
      el("ratio-band").style.width = `${Math.max(4, Math.abs(bandRight - bandLeft))}%`;
    }

    const actBox = el("actions-list");
    actBox.innerHTML = "";
    for (const act of res.actions || []) {
      const card = document.createElement("button");
      card.type = "button";
      const isChecked = state.checkedActions.has(act.id);
      card.className = "action-card" + (act.is_keep ? " is-keep" : "") + (isChecked ? " is-checked" : "");
      const valCls = act.severity === "urgent" ? "sev-urgent" : act.severity === "recommend" ? "sev-recommend" : act.severity === "minor" ? "sev-minor" : "";
      const subLine = [act.sub, act.power_hint].filter(Boolean).join(" · ");
      card.innerHTML = `
        <span class="action-num mono">${isChecked ? I.check() : act.order}</span>
        <div class="action-body">
          <div class="action-who">${act.label}</div>
          <div class="action-big mono ${act.kind === "light" && !act.is_keep ? valCls : ""}">${act.display}</div>
          ${subLine ? `<div class="action-sub mono">${subLine}</div>` : ""}
          ${act.distance_hint ? `<div class="action-dist">${act.distance_hint}</div>` : ""}
        </div>
        <span class="sev-tag tag-${act.severity}">${act.severity_label}</span>
      `;
      card.addEventListener("click", () => {
        if (state.checkedActions.has(act.id)) state.checkedActions.delete(act.id);
        else state.checkedActions.add(act.id);
        renderResult(state.lastResult, true);
      });
      actBox.appendChild(card);
    }

    const ex = res.expected || {};
    if (Object.keys(ex).length > 0) {
      el("expect-grid").innerHTML = `
        <div><span class="expect-label">背景</span><b class="expect-val mono">${fmtEV(ex.bg_ev)}</b></div>
        <div><span class="expect-label">暗颊</span><b class="expect-val mono">${fmtEV(ex.shadow_ev)}</b></div>
        <div><span class="expect-label">亮颊</span><b class="expect-val mono">${fmtEV(ex.key_ev)}</b></div>
        <div><span class="expect-label">光比</span><b class="expect-val mono">${Number(ex.face_contrast ?? 0).toFixed(1)}</b></div>
      `;
      el("expect-status").textContent = ex.all_good ? "照做即可达标" : "按红线最优收敛";
    }

    const imgEl = el("overlay-img");
    if (res.overlay_image) {
      imgEl.src = res.overlay_image;
      el("overlay-section").classList.remove("hidden");
    } else {
      el("overlay-section").classList.add("hidden");
    }

    if (res.exif_current) {
      const c = res.exif_current;
      el("exif-strip").textContent = `实拍参数：${c.shutter} · f/${Number(c.aperture).toFixed(1)} · ISO ${c.iso} · ${c.focal_length}mm · ${res.source_format || ""}`;
      el("exif-strip").classList.remove("hidden");
    } else {
      el("exif-strip").classList.add("hidden");
    }

    setView("result");
  }

  // ==================== 折叠块持久化 ====================
  function bindDisclosure(toggleId, bodyId, chevId, storageKey, defaultOpen) {
    const body = el(bodyId);
    const chev = el(chevId);
    let open = defaultOpen;
    if (storageKey) {
      const saved = localStorage.getItem(storageKey);
      if (saved === "0") open = false;
      else if (saved === "1") open = true;
    }
    const apply = () => {
      body.classList.toggle("hidden", !open);
      chev.innerHTML = open ? I.chevronUp() : I.chevronDown();
    };
    apply();
    el(toggleId).addEventListener("click", () => {
      open = !open;
      apply();
      if (storageKey) localStorage.setItem(storageKey, open ? "1" : "0");
    });
  }

  // ==================== 事件绑定 ====================
  function bindEvents() {
    el("btn-settings").innerHTML = I.settings();
    el("drop-icon").innerHTML = I.upload();
    el("btn-swap").innerHTML = I.swap();
    el("drawer-close").innerHTML = I.close();

    el("preset-select").addEventListener("change", (e) => loadPresetDetail(e.target.value, true));
    el("btn-settings").addEventListener("click", openDrawer);
    el("drawer-close").addEventListener("click", closeDrawer);
    el("drawer-backdrop").addEventListener("click", (e) => {
      if (e.target === el("drawer-backdrop")) closeDrawer();
    });

    el("btn-preset-save").addEventListener("click", saveOverwrite);
    el("btn-preset-saveas").addEventListener("click", saveAsNew);
    el("btn-preset-export").addEventListener("click", exportPreset);
    el("btn-preset-reset").addEventListener("click", resetPresets);
    el("btn-preset-import").addEventListener("click", () => el("import-json-input").click());
    el("import-json-input").addEventListener("change", (e) => {
      if (e.target.files && e.target.files[0]) importPresetFile(e.target.files[0]);
      e.target.value = "";
    });

    // 可选 0.0 EV 灰墙标定
    el("btn-calibrate").addEventListener("click", async () => {
      if (B.isAndroid()) {
        try {
          const res = await B.calibrateNative();
          if (res && res.ok) showToast(`已标定 ${res.calibration.model} 零点: ${res.calibration.anchor_cwl}`);
        } catch (e) {
          showToast(e.message || "标定失败");
        }
      } else {
        el("cal-file-input").click();
      }
    });
    el("cal-file-input").addEventListener("change", async (e) => {
      const f = e.target.files && e.target.files[0];
      if (!f) return;
      try {
        const res = await B.calibrateWeb(f, "");
        if (res && res.ok) showToast(`已标定 ${res.calibration.model} 零点: ${res.calibration.anchor_cwl}`);
      } catch (err) {
        showToast(err.message || "标定失败");
      }
      e.target.value = "";
    });

    el("night-vision-toggle").addEventListener("change", (e) => {
      document.documentElement.classList.toggle("night-vision", e.target.checked);
    });

    const dz = el("dropzone");
    const fi = el("file-input");
    dz.addEventListener("click", pickImages);
    fi.addEventListener("change", (e) => handleFiles(e.target.files));
    if (!B.isAndroid()) {
      dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("drag-over"); });
      dz.addEventListener("dragleave", () => dz.classList.remove("drag-over"));
      dz.addEventListener("drop", (e) => {
        e.preventDefault();
        dz.classList.remove("drag-over");
        handleFiles(e.dataTransfer.files);
      });
    }

    el("btn-swap").addEventListener("click", () => {
      state.swapPair = !state.swapPair;
      updateImportPreview();
    });

    bindDisclosure("guide-toggle", "guide-body", "guide-chevron", "cfa_guide_open_v111", false);
    bindDisclosure("sandbox-toggle", "sandbox-body", "sandbox-chevron", null, false);
    bindDisclosure("cal-toggle", "cal-body", "cal-chevron", null, false);

    el("btn-open-wizard").addEventListener("click", () => setView("wizard"));
    el("btn-start").addEventListener("click", startAnalyze);
    el("btn-remeter").addEventListener("click", () => {
      state.expectVerify = false;
      setView("import");
    });
    el("btn-verify").addEventListener("click", () => {
      state.prevMeasured = state.lastResult ? state.lastResult.measured : null;
      state.expectVerify = Boolean(state.prevMeasured);
      state.files = [];
      state.nativeItems = [];
      el("file-input").value = "";
      updateImportPreview();
      setView("import");
      pickImages();
    });

    const toggleZoom = () => {
      if (!state.lastResult || !state.lastResult.face_zoom_image) return;
      state.showFaceZoom = !state.showFaceZoom;
      el("overlay-img").src = state.showFaceZoom ? state.lastResult.face_zoom_image : state.lastResult.overlay_image;
      el("overlay-toggle-zoom").textContent = state.showFaceZoom ? "看全图" : "放大看面部";
    };
    el("overlay-img").addEventListener("click", toggleZoom);
    el("overlay-toggle-zoom").addEventListener("click", toggleZoom);
    el("btn-toggle-ignore-rim").addEventListener("click", async () => {
      state.ignoreRim = !state.ignoreRim;
      syncIgnoreRimBtn();
      await recalculateNow(false);
    });

    el("btn-manual-roi").addEventListener("click", () => {
      if (!state.lastResult || !state.measurementId || !window.RoiEditor) {
        showToast("当前没有可编辑的图像结果");
        return;
      }
      const imgUrl = state.lastResult.clean_preview_image || state.lastResult.overlay_image;
      if (!imgUrl) {
        showToast("缺少可供框定的底图");
        return;
      }
      window.RoiEditor.open({
        imageUrl: imgUrl,
        rois: state.lastResult.rois,
        onConfirm: async (newRois) => {
          try {
            const payload = buildSolvePayload({
              measurement_id: state.measurementId,
              rois: newRois,
            });
            const data = await B.recalculateManualRoi(payload);
            renderResult(data, false);
            showToast("已按手动框定区域重新测算");
          } catch (e) {
            showToast(e.message || "手动重算失败");
          }
        },
      });
    });
  }

  async function loadServerInfo() {
    try {
      const info = await B.getServerInfo();
      const verText = `v${info.version}`;
      document.title = `${info.app_name} ${verText}`;
      el("app-name").textContent = info.app_name;
      el("app-version").textContent = verText;
      el("drawer-app-version").textContent = `${info.app_name} ${verText}`;
      el("stage-label").textContent = info.stage_label || "";
      el("drawer-stage-label").textContent = info.stage_label || "";
      el("stage-notice-text").textContent = info.stage_notice || "";
      el("stage-notice-bar").classList.toggle("hidden", Boolean(info.usable));
      if (B.isAndroid()) {
        el("drawer-lan-row").textContent = "运行模式：纯离线安卓原生引擎（LibRaw + MediaPipe）";
      } else {
        el("drawer-lan-url").textContent = info.lan_url || "—";
      }
    } catch (_) {}
  }

  async function init() {
    bindEvents();
    await Promise.all([loadServerInfo(), loadPresetList(), loadSandboxList()]);
    if (window.ShootingWizard) {
      window.ShootingWizard.init({
        container: el("view-wizard"),
        bottomBar: el("bar-wizard"),
        getPreset: () => state.currentPreset,
        onGoImport: (fromFinish, meta) => {
          if (meta && typeof meta.ignoreRim === "boolean") {
            state.ignoreRim = meta.ignoreRim;
            syncIgnoreRimBtn();
          }
          setView("import");
          if (fromFinish) showToast("粗调参数与功率已带入，请选入两连拍原图精调");
        },
        onToast: showToast,
      });
    }
    const params = new URLSearchParams(window.location.search);
    const sbx = params.get("sandbox");
    const wantView = params.get("view");
    if (sbx) {
      await runSandboxScenario(sbx);
    } else if (wantView === "import") {
      setView("import");
    } else {
      setView("wizard");
    }
    if (params.get("drawer") === "1") openDrawer();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
