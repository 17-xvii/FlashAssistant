/* 单页状态机（import → analyzing → result）与离线 API 交互 */
(function () {
  const I = window.Icons;
  const el = (id) => document.getElementById(id);

  const state = {
    view: "import",
    presets: [],
    currentPresetName: "",
    currentPreset: null,
    currentSchema: null,
    dirty: false,
    files: [],
    singleFile: null,
    swapPair: false,
    lastResult: null,
    measurementId: null,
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
    t._timer = setTimeout(() => t.classList.add("hidden"), 2600);
  }

  function setView(next) {
    state.view = next;
    el("view-import").classList.toggle("hidden", next !== "import");
    el("view-analyzing").classList.toggle("hidden", next !== "analyzing");
    el("view-result").classList.toggle("hidden", next !== "result");
    el("bar-import").classList.toggle("hidden", next !== "import");
    el("bar-result").classList.toggle("hidden", next !== "result");
    if (next === "result") requestWakeLock();
    else releaseWakeLock();
  }

  async function requestWakeLock() {
    try {
      if ("wakeLock" in navigator && !state.wakeLock) {
        state.wakeLock = await navigator.wakeLock.request("screen");
        state.wakeLock.addEventListener("release", () => { state.wakeLock = null; });
      }
    } catch (_) {}
  }

  function releaseWakeLock() {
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
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  // ==================== 预设管理 ====================
  function updateDirtyUI() {
    el("dirty-dot").classList.toggle("hidden", !state.dirty);
    el("drawer-dirty").textContent = state.dirty ? "未保存更改" : "已同步";
  }

  async function loadPresetList(selectName) {
    const res = await fetch("/api/presets");
    const data = await res.json();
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
    const res = await fetch(`/api/presets/${encodeURIComponent(name)}`);
    if (!res.ok) {
      showToast("加载预设失败");
      return;
    }
    const data = await res.json();
    state.currentPresetName = name;
    state.currentPreset = data.preset;
    state.currentSchema = data.schema;
    state.dirty = false;
    el("preset-select").value = name;
    el("drawer-preset-name").textContent = data.preset.display_name || name;
    el("camera-badge").textContent = (data.preset.camera_profile && data.preset.camera_profile.model) || "Sony A7C";
    updateDirtyUI();
    renderDrawerForm();
    if (triggerRecalc && state.measurementId) {
      await recalculateNow();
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
    const res = await fetch(`/api/presets/${encodeURIComponent(state.currentPresetName)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ preset: state.currentPreset }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.detail || "保存失败");
      return;
    }
    const data = await res.json();
    state.currentPreset = data.preset;
    state.currentSchema = data.schema;
    state.dirty = false;
    updateDirtyUI();
    showToast("预设已覆盖保存");
  }

  async function saveAsNew() {
    const rawName = prompt("请输入新预设英文 ID（仅字母/数字/下划线/短横线）:", `${state.currentPresetName}_custom`);
    if (!rawName) return;
    const disp = prompt("请输入显示名称:", state.currentPreset.display_name || rawName) || rawName;
    const clone = JSON.parse(JSON.stringify(state.currentPreset));
    clone.preset_name = rawName.trim();
    clone.display_name = disp.trim();
    const res = await fetch("/api/presets", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ preset_name: clone.preset_name, preset: clone }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      showToast(err.detail || "另存失败");
      return;
    }
    await loadPresetList(clone.preset_name);
    showToast("已另存为新预设");
  }

  function exportPreset() {
    window.location.href = `/api/presets/${encodeURIComponent(state.currentPresetName)}/export`;
  }

  async function importPresetFile(file) {
    try {
      const txt = await file.text();
      const obj = JSON.parse(txt);
      const res = await fetch("/api/presets/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ preset: obj }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        showToast(err.detail || "导入失败");
        return;
      }
      const data = await res.json();
      await loadPresetList(data.preset.preset_name);
      showToast("预设导入成功");
    } catch (_) {
      showToast("JSON 格式无效");
    }
  }

  async function resetPresets() {
    if (!confirm("确认将内置预设恢复出厂默认值？自定义预设会保留。")) return;
    const res = await fetch("/api/presets/reset", { method: "POST" });
    if (res.ok) {
      await loadPresetList(state.currentPresetName);
      showToast("已恢复出厂默认预设");
    }
  }

  // ==================== 沙盒 ====================
  async function loadSandboxList() {
    const res = await fetch("/api/sandbox");
    const data = await res.json();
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

  async function runSandboxScenario(scenarioId) {
    setView("analyzing");
    const steps = ["读取沙盒参数", "四路线性解耦", "离散机身优化", "实际倍率回代", "生成诊断清单"];
    renderSteps(steps, 0);
    await tickSteps(steps.length, 90);
    const body = state.dirty
      ? { preset_override: state.currentPreset }
      : { preset_name: state.currentPresetName };
    const res = await fetch(`/api/sandbox/${encodeURIComponent(scenarioId)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      markStepFail(steps, 2, "沙盒求解失败");
      return;
    }
    const data = await res.json();
    renderResult(data);
  }

  // ==================== 导入与分析 ====================
  function updateImportPreview() {
    const wrap = el("pair-preview");
    const btn = el("btn-start");
    if (state.files.length >= 2) {
      const [a, b] = state.swapPair ? [state.files[1], state.files[0]] : [state.files[0], state.files[1]];
      el("pair-name-1").textContent = a.name;
      el("pair-size-1").textContent = fileSizeStr(a.size);
      el("pair-name-2").textContent = b.name;
      el("pair-size-2").textContent = fileSizeStr(b.size);
      wrap.classList.remove("hidden");
      btn.disabled = false;
      btn.textContent = "开始测光";
    } else if (state.files.length === 1) {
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
    if (state.files.length === 0) return;
    if (state.files.length === 1) {
      await runSingleAnalyze(state.files[0]);
      return;
    }
    const steps = ["校验 EXIF 一致性", "16-bit 线性解码", "识别人脸与人像", "解算离散机身参数", "反算三盏灯调档"];
    setView("analyzing");
    renderSteps(steps, 0);
    const fd = new FormData();
    fd.append("file1", state.files[0]);
    fd.append("file2", state.files[1]);
    fd.append("preset_name", state.currentPresetName);
    fd.append("swap", String(state.swapPair));

    try {
      const fetchPromise = fetch("/api/analyze", { method: "POST", body: fd });
      await tickSteps(2, 160);
      const res = await fetchPromise;
      const data = await res.json();
      if (!res.ok) {
        markStepFail(steps, 1, data.detail || "分析失败");
        return;
      }
      await tickSteps(steps.length, 60);
      renderResult(data);
    } catch (e) {
      markStepFail(steps, 1, String(e.message || e));
    }
  }

  async function runSingleAnalyze(file) {
    const steps = ["读取 RAW / EXIF", "16-bit 线性解码", "识别人脸与人像", "对比当前预设", "生成采样校验图"];
    setView("analyzing");
    renderSteps(steps, 0);
    const fd = new FormData();
    fd.append("file", file);
    fd.append("preset_name", state.currentPresetName);
    try {
      const fetchPromise = fetch("/api/analyze-single", { method: "POST", body: fd });
      await tickSteps(2, 180);
      const res = await fetchPromise;
      const data = await res.json();
      if (!res.ok) {
        markStepFail(steps, 1, data.detail || "单图分析失败");
        return;
      }
      await tickSteps(steps.length, 60);
      renderResult(data);
    } catch (e) {
      markStepFail(steps, 1, String(e.message || e));
    }
  }

  async function recalculateNow(useOverride = false) {
    if (!state.measurementId) return;
    const payload = { measurement_id: state.measurementId };
    if (useOverride || state.dirty) payload.preset_override = state.currentPreset;
    else payload.preset_name = state.currentPresetName;
    const res = await fetch("/api/recalculate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) return;
    const data = await res.json();
    renderResult(data, true);
  }

  // ==================== 渲染结果页 ====================
  function renderResult(res, preserveChecked = false) {
    state.lastResult = res;
    state.measurementId = res.measurement_id || state.measurementId;
    if (!preserveChecked) state.checkedActions.clear();
    state.showFaceZoom = false;

    if (res.camera_model) {
      el("camera-badge").textContent = res.camera_model;
    }

    // 状态总灯（颜色 + 图标 + 文字三重编码）
    const banner = el("status-banner");
    banner.className = "status-banner " + (res.status === "ok" ? "is-ok" : res.status === "bad" || res.blocked ? "is-bad" : "is-warn");
    el("status-icon").innerHTML = res.status === "ok" ? I.checkCircle() : res.status === "bad" || res.blocked ? I.error() : I.warn();
    el("status-title").textContent = res.summary || "";
    el("status-sub").textContent = res.subtitle || "";

    // 风险警告条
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

    // 若被 EXIF_MISMATCH 阻断，隐藏仪表盘
    const m = res.measured || {};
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
        cell.className = "meter-cell";
        cell.innerHTML = `
          <div class="meter-head"><span class="roi-swatch ${it.cls}"></span>${it.name}</div>
          <div class="meter-val mono">${fmtEV(it.val)}</div>
          <div class="meter-diff mono ${sevClass(it.diff)}">目标 ${fmtEV(it.target)} · 偏差 ${fmtEV(it.diff)}</div>
        `;
        grid.appendChild(cell);
      }

      // 横向光比刻度尺（-3 ~ +3 EV）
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

    // 执行清单（可勾选划线）
    const actBox = el("actions-list");
    actBox.innerHTML = "";
    for (const act of res.actions || []) {
      const card = document.createElement("button");
      card.type = "button";
      const isChecked = state.checkedActions.has(act.id);
      card.className = "action-card" + (act.is_keep ? " is-keep" : "") + (isChecked ? " is-checked" : "");
      const valCls = act.severity === "urgent" ? "sev-urgent" : act.severity === "recommend" ? "sev-recommend" : act.severity === "minor" ? "sev-minor" : "";
      card.innerHTML = `
        <span class="action-num mono">${isChecked ? I.check() : act.order}</span>
        <div class="action-body">
          <div class="action-who">${act.label}</div>
          <div class="action-big mono ${act.kind === "light" && !act.is_keep ? valCls : ""}">${act.display}</div>
          ${act.sub || act.power_hint ? `<div class="action-sub mono">${[act.sub, act.power_hint].filter(Boolean).join(" · ")}</div>` : ""}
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

    // 预期落点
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

    // 采样校验图
    const imgEl = el("overlay-img");
    if (res.overlay_image) {
      imgEl.src = res.overlay_image;
      el("overlay-section").classList.remove("hidden");
    } else {
      el("overlay-section").classList.add("hidden");
    }

    // EXIF 条
    if (res.exif_current) {
      const c = res.exif_current;
      el("exif-strip").textContent = `实拍参数：${c.shutter} · f/${Number(c.aperture).toFixed(1)} · ISO ${c.iso} · ${c.focal_length}mm · ${res.source_format || ""}`;
      el("exif-strip").classList.remove("hidden");
    } else {
      el("exif-strip").classList.add("hidden");
    }

    setView("result");
  }

  // ==================== 事件绑定 ====================
  function bindEvents() {
    // 图标注入
    el("btn-settings").innerHTML = I.settings();
    el("drop-icon").innerHTML = I.upload();
    el("btn-swap").innerHTML = I.swap();
    el("drawer-close").innerHTML = I.close();

    // 顶栏预设下拉
    el("preset-select").addEventListener("change", (e) => {
      loadPresetDetail(e.target.value, true);
    });
    el("btn-settings").addEventListener("click", openDrawer);
    el("drawer-close").addEventListener("click", closeDrawer);
    el("drawer-backdrop").addEventListener("click", (e) => {
      if (e.target === el("drawer-backdrop")) closeDrawer();
    });

    // 抽屉底部操作
    el("btn-preset-save").addEventListener("click", saveOverwrite);
    el("btn-preset-saveas").addEventListener("click", saveAsNew);
    el("btn-preset-export").addEventListener("click", exportPreset);
    el("btn-preset-reset").addEventListener("click", resetPresets);
    el("btn-preset-import").addEventListener("click", () => el("import-json-input").click());
    el("import-json-input").addEventListener("change", (e) => {
      if (e.target.files && e.target.files[0]) importPresetFile(e.target.files[0]);
      e.target.value = "";
    });

    // 红光夜视开关
    el("night-vision-toggle").addEventListener("change", (e) => {
      document.documentElement.classList.toggle("night-vision", e.target.checked);
    });

    // 文件选择与拖放
    const dz = el("dropzone");
    const fi = el("file-input");
    dz.addEventListener("click", () => fi.click());
    fi.addEventListener("change", (e) => handleFiles(e.target.files));
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("drag-over"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("drag-over"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("drag-over");
      handleFiles(e.dataTransfer.files);
    });

    el("btn-swap").addEventListener("click", () => {
      state.swapPair = !state.swapPair;
      updateImportPreview();
    });

    // 沙盒折叠
    el("sandbox-toggle").addEventListener("click", () => {
      const body = el("sandbox-body");
      const open = body.classList.toggle("hidden") === false;
      el("sandbox-chevron").innerHTML = open ? I.chevronUp() : I.chevronDown();
    });
    el("sandbox-chevron").innerHTML = I.chevronDown();

    // 主按钮
    el("btn-start").addEventListener("click", startAnalyze);
    el("btn-remeter").addEventListener("click", () => {
      setView("import");
    });
    el("btn-verify").addEventListener("click", () => {
      state.files = [];
      el("file-input").value = "";
      updateImportPreview();
      setView("import");
      el("file-input").click();
    });

    // 校验图点击切换面部放大
    const toggleZoom = () => {
      if (!state.lastResult || !state.lastResult.face_zoom_image) return;
      state.showFaceZoom = !state.showFaceZoom;
      el("overlay-img").src = state.showFaceZoom ? state.lastResult.face_zoom_image : state.lastResult.overlay_image;
      el("overlay-toggle-zoom").textContent = state.showFaceZoom ? "看全图" : "放大看面部";
    };
    el("overlay-img").addEventListener("click", toggleZoom);
    el("overlay-toggle-zoom").addEventListener("click", toggleZoom);
    el("btn-manual-roi").addEventListener("click", () => {
      showToast("手动拖拽 4 个采样圆点已列为 v2 规划");
    });
  }

  async function loadServerInfo() {
    try {
      const res = await fetch("/api/server-info");
      if (!res.ok) return;
      const info = await res.json();
      const verText = `v${info.version}`;
      document.title = `${info.app_name} ${verText}`;
      el("app-name").textContent = info.app_name;
      el("app-version").textContent = verText;
      el("drawer-app-version").textContent = `${info.app_name} ${verText}`;
      el("stage-label").textContent = info.stage_label || "";
      el("drawer-stage-label").textContent = info.stage_label || "";
      el("stage-notice-text").textContent = info.stage_notice || "";
      el("stage-notice-bar").classList.toggle("hidden", Boolean(info.usable));
      el("drawer-lan-url").textContent = info.lan_url || "—";
    } catch (_) {}
  }

  async function init() {
    bindEvents();
    setView("import");
    await Promise.all([loadServerInfo(), loadPresetList(), loadSandboxList()]);
    const params = new URLSearchParams(window.location.search);
    const sbx = params.get("sandbox");
    if (sbx) await runSandboxScenario(sbx);
    if (params.get("drawer") === "1") openDrawer();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
