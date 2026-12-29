/* 统一平台桥接层：桌面走本地 FastAPI，安卓 APK 走 window.AndroidNative 原生 LibRaw + MediaPipe */
window.AppBridge = (function () {
  const isAndroid = () => typeof window.AndroidNative !== "undefined" && window.AndroidNative !== null;
  let seq = 1;
  const pending = new Map();

  window.__onNativeResult = function (reqId, jsonStr) {
    const entry = pending.get(reqId);
    if (!entry) return;
    pending.delete(reqId);
    try {
      const parsed = JSON.parse(jsonStr);
      if (parsed && parsed.__error) entry.reject(new Error(parsed.__error));
      else entry.resolve(parsed);
    } catch (e) {
      entry.reject(e);
    }
  };

  function callNative(method, payloadObj) {
    return new Promise((resolve, reject) => {
      const reqId = `req_${seq++}`;
      pending.set(reqId, { resolve, reject });
      try {
        window.AndroidNative.dispatch(reqId, method, JSON.stringify(payloadObj || {}));
      } catch (e) {
        pending.delete(reqId);
        reject(e);
      }
    });
  }

  async function apiJson(url, opts) {
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `请求失败 (${res.status})`);
    return data;
  }

  return {
    isAndroid,

    setKeepScreenOn(on) {
      if (isAndroid()) {
        try {
          window.AndroidNative.setKeepScreenOn(Boolean(on));
        } catch (_) {}
      }
    },

    getServerInfo() {
      if (isAndroid()) return callNative("getServerInfo", {});
      return apiJson("/api/server-info");
    },

    listPresets() {
      if (isAndroid()) return callNative("listPresets", {});
      return apiJson("/api/presets");
    },

    getPreset(name) {
      if (isAndroid()) return callNative("getPreset", { name });
      return apiJson(`/api/presets/${encodeURIComponent(name)}`);
    },

    savePreset(name, preset) {
      if (isAndroid()) return callNative("savePreset", { name, preset });
      return apiJson(`/api/presets/${encodeURIComponent(name)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ preset }),
      });
    },

    createPreset(presetName, preset) {
      if (isAndroid()) return callNative("createPreset", { preset_name: presetName, preset });
      return apiJson("/api/presets", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ preset_name: presetName, preset }),
      });
    },

    importPreset(preset) {
      if (isAndroid()) return callNative("importPreset", { preset });
      return apiJson("/api/presets/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ preset }),
      });
    },

    exportPreset(name) {
      if (isAndroid()) return callNative("exportPreset", { name });
      window.location.href = `/api/presets/${encodeURIComponent(name)}/export`;
      return Promise.resolve({ ok: true });
    },

    resetPresets() {
      if (isAndroid()) return callNative("resetPresets", {});
      return apiJson("/api/presets/reset", { method: "POST" });
    },

    listSandbox() {
      if (isAndroid()) return callNative("listSandbox", {});
      return apiJson("/api/sandbox");
    },

    runSandbox(scenarioId, body) {
      if (isAndroid()) return callNative("runSandbox", { scenario_id: scenarioId, ...(body || {}) });
      return apiJson(`/api/sandbox/${encodeURIComponent(scenarioId)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body || {}),
      });
    },

    pickImagesNative() {
      return callNative("pickImages", {});
    },

    analyzeSelectedNative(presetName, swap, ignoreRim, presetOverride) {
      return callNative("analyzeSelected", {
        preset_name: presetName,
        swap: Boolean(swap),
        ignore_rim: Boolean(ignoreRim),
        ...(presetOverride ? { preset_override: presetOverride } : {}),
      });
    },

    analyzePairWeb(file1, file2, presetName, swap, ignoreRim) {
      const fd = new FormData();
      fd.append("file1", file1);
      fd.append("file2", file2);
      fd.append("preset_name", presetName);
      fd.append("swap", String(Boolean(swap)));
      fd.append("ignore_rim", String(Boolean(ignoreRim)));
      return apiJson("/api/analyze", { method: "POST", body: fd });
    },

    analyzeSingleWeb(file, presetName) {
      const fd = new FormData();
      fd.append("file", file);
      fd.append("preset_name", presetName);
      return apiJson("/api/analyze-single", { method: "POST", body: fd });
    },

    recalculate(payload) {
      if (isAndroid()) return callNative("recalculate", payload);
      return apiJson("/api/recalculate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
    },

    recalculateManualRoi(payload) {
      if (isAndroid()) return callNative("recalculateManualRoi", payload);
      return apiJson("/api/recalculate-manual-roi", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
    },

    calibrateNative() {
      return callNative("pickCalibrateGray", {});
    },

    calibrateWeb(file, modelName) {
      const fd = new FormData();
      fd.append("file", file);
      fd.append("model_name", modelName || "");
      return apiJson("/api/calibrate", { method: "POST", body: fd });
    },
  };
})();
