/* 交互式 5 阶段前期调光任务引导（全预设驱动 + 回退历史栈 + 物理量化计算） */
window.ShootingWizard = (function () {
  const I = window.Icons;

  const STD_APERTURES = [1.8, 2.0, 2.2, 2.5, 2.8, 3.2, 3.5, 4.0];
  const KEY_POWER_PRESETS = [-5, -4, -3, -2, -1]; // 1/32 .. 1/2
  const MIN_POWER = -7.0; // 1/128
  const MAX_POWER = 0.0;  // 1/1

  let ctx = {
    container: null,
    bottomBar: null,
    getPreset: () => null,
    onGoImport: () => {},
    onToast: () => {},
  };

  let state = makeInitialState();
  let history = [];
  let changedKey = ""; // 用于触发变更动画的标识（"shutter" | "iso" | "aperture" | "key" | "fill" | "rim"）
  let changeNote = ""; // 刚发生的变动提示
  let completedOnce = false;

  function makeInitialState() {
    return {
      step: 1,                  // 1 背景 | 2 主光 | 3 填充光 | 4 轮廓光 | 5 拍双图上传
      shootingMode: "standing", // "standing" | "moving"
      baseAperture: 2.0,        // 用户起手工作光圈（默认 f/2.0，兼顾进光与景深）
      apertureBumpIdx: 0,       // 亮馆微收步数（最多 +3 个 1/3 档）
      ladderIdx: 0,             // 提亮阶梯索引
      bgStatus: "ok",           // "ok" | "dark_redline" | "bright_redline"
      keyPowerStops: -4.0,      // 默认 1/16 起手
      fillDistBonus: 0.0,       // 同距 0.0 / 填充远半步 +1.0
      fillAdjustStops: 0.0,     // 阶段 3 用户点按微调偏移
      fillDisabledByUser: false,
      fillForceOn: false,       // 环境光偏强时若用户手动重开填充光
      rimHairBonus: 0.0,        // 深色 +0.5 / 常规 0.0 / 白发浅衣 -0.5
      rimAdjustStops: 0.0,      // 阶段 4 用户点按微调偏移
    };
  }

  function cloneState(s) {
    return JSON.parse(JSON.stringify(s));
  }

  function pushHistory() {
    history.push({
      state: cloneState(state),
      changeNote,
    });
    if (history.length > 40) history.shift();
  }

  function goBack() {
    if (!history.length) return;
    const prev = history.pop();
    state = prev.state;
    changeNote = prev.changeNote || "已回退至上一操作";
    changedKey = "";
    render();
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function roundTo(v, step) {
    const st = step > 0 ? step : 0.1;
    return Math.round(v / st) * st;
  }

  function fmtEV(v, showPlus = true) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    const n = Number(v);
    if (Math.abs(n) < 0.005) return "0.0";
    return (showPlus && n > 0 ? "+" : "") + n.toFixed(1);
  }

  function formatShutter(sec) {
    const s = Number(sec);
    if (!s || s <= 0) return "1/160";
    if (s >= 0.4) return `${s.toFixed(1)}s`;
    return `1/${Math.round(1 / s)}`;
  }

  function formatFlashPower(stops) {
    const c = clamp(stops, MIN_POWER, MAX_POWER);
    const nearestInt = Math.round(c);
    const denom = Math.round(Math.pow(2, -nearestInt));
    const rem = Math.round((c - nearestInt) * 10) / 10;
    if (Math.abs(rem) < 0.05) return `1/${denom}`;
    return `1/${denom} ${rem > 0 ? "+" : ""}${rem.toFixed(1)}`;
  }

  function formatDeltaStops(d) {
    const r = Math.round(d * 10) / 10;
    if (Math.abs(r) < 0.05) return "持平";
    return `${r > 0 ? "+" : ""}${r.toFixed(1)} 档`;
  }

  function describeEvBrightness(ev) {
    const meterPct = clamp(((ev + 3) / 6) * 100, 4, 96);
    if (ev <= -1.2) {
      return {
        levelText: "偏暗压底",
        cameraHint: "机内测光表低于 -1.3，直方图主峰靠左 1/4，背景明显沉暗、不抢人。",
        meterPct,
      };
    }
    if (ev <= -0.5) {
      return {
        levelText: "微暗通透",
        cameraHint: "机内测光表约 -0.7 ~ -1.0，直方图主峰在左侧偏中（约 35%），暗部细节清澈不死黑。",
        meterPct,
      };
    }
    if (ev <= 0.3) {
      return {
        levelText: "中灰干净",
        cameraHint: "机内测光表接近 0.0，直方图居中（约 50%），画面明亮不灰不黑。",
        meterPct,
      };
    }
    if (ev <= 1.1) {
      return {
        levelText: "明亮通透",
        cameraHint: "直方图靠右约 70%，皮肤/亮区清透饱满、无斑马纹闪烁。",
        meterPct,
      };
    }
    return {
      levelText: "高调透亮甜区",
      cameraHint: "直方图靠右 75–82%，受光脸颊亮透且斑马纹零闪烁（距死白留有余量）。",
      meterPct,
    };
  }

  function getSafeCameraLists(preset) {
    const cam = (preset && preset.camera_profile) || {};
    const forbidExt = cam.forbid_extended_iso !== false;
    const isos = (cam.allowed_isos || [100, 125, 160, 200, 250, 320, 400])
      .map((x) => Math.round(Number(x)))
      .filter((x) => !Number.isNaN(x) && (!forbidExt || x >= 100))
      .sort((a, b) => a - b);
    const shutters = (cam.allowed_shutters || [0.00625, 0.008, 0.01])
      .map((x) => Number(x))
      .filter((x) => x > 0)
      .sort((a, b) => a - b); // 从快到慢
    const fallbackAps = Array.isArray(cam.bright_fallback_apertures) ? cam.bright_fallback_apertures : [2.0, 2.2, 2.5];
    const apPool = Array.from(
      new Set(STD_APERTURES.concat(fallbackAps.map((x) => Number(x))).map((x) => Math.round(x * 10) / 10))
    )
      .filter((x) => x > 0)
      .sort((a, b) => a - b);
    return {
      isos: isos.length ? isos : [100, 200, 400],
      shutters: shutters.length ? shutters : [0.00625, 0.008, 0.01],
      apPool,
      model: cam.model || "Sony A7C",
    };
  }

  function pickIsoMilestones(isos) {
    const minIso = isos[0];
    const maxIso = isos[isos.length - 1];
    // 精选清晰阶梯：避开过碎的 1/3 档连点，但每步严格来自预设 allowed_isos
    const preferred = [160, 200, 320, 400];
    const picked = preferred.filter((v) => v > minIso && v < maxIso && isos.includes(v));
    if (picked.length === 0) {
      return isos.filter((v) => v > minIso);
    }
    if (!picked.includes(maxIso)) picked.push(maxIso);
    return picked;
  }

  // 动态构建阶段 1 的背景提亮渐进路径（严格遵守预设红线）
  function buildBrightenLadder(preset, shootingMode) {
    const { isos, shutters } = getSafeCameraLists(preset);
    const minIso = isos[0];
    const maxIso = isos[isos.length - 1];
    const fastest = shutters[0];
    const slowest = shutters[shutters.length - 1];
    const midShutter = shutters.length >= 3 ? shutters[1] : fastest;
    const milestones = pickIsoMilestones(isos);

    const ladder = [
      { iso: minIso, shutter: fastest, changed: "", note: "起手基准：最干净 ISO + 最快同步快门" },
    ];

    if (shootingMode === "standing") {
      // 站定摆拍：先降 1 格快门吃免费亮度，再升 ISO，最后才降到快门下限
      if (midShutter > fastest + 1e-5) {
        const gain = Math.log2(midShutter / fastest);
        ladder.push({
          iso: minIso,
          shutter: midShutter,
          changed: "shutter",
          note: `快门降 1 格至 ${formatShutter(midShutter)}（+${gain.toFixed(1)} EV），保持 ISO ${minIso} 最干净`,
        });
      }
      const cruiseShutter = midShutter > fastest + 1e-5 ? midShutter : fastest;
      for (const nextIso of milestones) {
        const prev = ladder[ladder.length - 1];
        const gain = Math.log2(nextIso / prev.iso);
        ladder.push({
          iso: nextIso,
          shutter: cruiseShutter,
          changed: "iso",
          note: `ISO 升至 ${nextIso}（+${gain.toFixed(1)} EV）${nextIso === maxIso ? "，已达 ISO 红线上限" : ""}`,
        });
      }
      if (slowest > cruiseShutter + 1e-5) {
        const gain = Math.log2(slowest / cruiseShutter);
        ladder.push({
          iso: maxIso,
          shutter: slowest,
          changed: "shutter",
          note: `站定极限：快门降至 ${formatShutter(slowest)}（+${gain.toFixed(1)} EV），已锁死画质红线`,
        });
      }
    } else {
      // 走动抓拍：始终锁死最快同步快门，仅沿 ISO 提亮
      for (const nextIso of milestones) {
        const prev = ladder[ladder.length - 1];
        const gain = Math.log2(nextIso / prev.iso);
        ladder.push({
          iso: nextIso,
          shutter: fastest,
          changed: "iso",
          note: `抓拍锁快门 ${formatShutter(fastest)}，ISO 升至 ${nextIso}（+${gain.toFixed(1)} EV）`,
        });
      }
    }

    return ladder;
  }

  function getCurrentCamera(preset) {
    const { apPool, model } = getSafeCameraLists(preset);
    const ladder = buildBrightenLadder(preset, state.shootingMode);
    const safeIdx = clamp(state.ladderIdx, 0, ladder.length - 1);
    const cur = ladder[safeIdx];

    const baseIdx = apPool.reduce(
      (bestI, v, i) => (Math.abs(v - state.baseAperture) < Math.abs(apPool[bestI] - state.baseAperture) ? i : bestI),
      0
    );
    const maxBump = Math.min(3, apPool.length - 1 - baseIdx);
    const safeBump = clamp(state.apertureBumpIdx, 0, Math.max(0, maxBump));
    const curAperture = apPool[baseIdx + safeBump];

    return {
      model,
      ladder,
      ladderIdx: safeIdx,
      iso: cur.iso,
      shutter: cur.shutter,
      aperture: curAperture,
      canBrighten: safeIdx < ladder.length - 1,
      canStopDownAperture: safeIdx === 0 && safeBump < maxBump,
      maxBump,
      safeBump,
      atDarkRedline: safeIdx >= ladder.length - 1,
      atBrightRedline: safeIdx === 0 && safeBump >= maxBump && state.bgStatus === "bright_redline",
    };
  }

  // 核心物理量化计算器：根据预设目标 EV 直接推导主光预留余量、填充光相对档位、单边轮廓光相对档位
  function computeLightingQuant(preset) {
    const tgt = (preset && preset.targets_ev) || {};
    const stepRound = Number((preset && preset.flash_step_rounding) || 0.1);
    const evBg = tgt.background_target !== undefined ? Number(tgt.background_target) : -0.8;
    const evShd = tgt.face_shadow_target !== undefined ? Number(tgt.face_shadow_target) : 0.0;
    const evKey = tgt.face_key_target !== undefined ? Number(tgt.face_key_target) : 1.4;
    const contrast = tgt.face_contrast_ratio !== undefined ? Number(tgt.face_contrast_ratio) : evKey - evShd;
    const rimMode = tgt.rim_mode || "relative_lift";
    const rimSide = tgt.rim_side || "auto_opposite";
    const rimLift = tgt.rim_lift_target_ev !== undefined ? Number(tgt.rim_lift_target_ev) : 1.1;
    const rimAbs = tgt.rim_target_abs !== undefined ? Number(tgt.rim_target_abs) : 0.5;
    const rimCeil = tgt.rim_ceiling_ev !== undefined ? Number(tgt.rim_ceiling_ev) : 1.2;

    // 暗馆触红线时背景实际比目标偏暗，估算填充光需补的量相应更大
    const evBgEst = state.bgStatus === "dark_redline" ? evBg - 0.8 : evBg;
    const iAmb = Math.pow(2, evBgEst);
    const iShd = Math.pow(2, evShd);
    const iKeyTot = Math.pow(2, evKey);

    const iFillNeed = Math.max(0, iShd - iAmb);
    const iKeyOnly = Math.max(0.05, iKeyTot - iShd);
    const evKeySolo = Math.log2(Math.max(0.05, iKeyTot - iFillNeed));
    const fillReserveEv = evKey - evKeySolo;

    const fillRecommendOff = iFillNeed <= 0.08 * iAmb;
    const relFillStops = fillRecommendOff ? -4.0 : Math.log2(Math.max(0.02, iFillNeed) / iKeyOnly);
    const recFillStops = clamp(
      roundTo(state.keyPowerStops + relFillStops + state.fillDistBonus, stepRound),
      MIN_POWER,
      MAX_POWER
    );
    const fillPowerStops = clamp(roundTo(recFillStops + state.fillAdjustStops, stepRound), MIN_POWER, MAX_POWER);

    const iRimReq = rimMode === "relative_lift"
      ? iAmb * (Math.pow(2, rimLift) - 1)
      : Math.max(0.05, Math.pow(2, rimAbs) - iAmb);
    const relRimStops = Math.log2(Math.max(0.02, iRimReq) / iKeyOnly);
    const recRimStops = clamp(
      roundTo(state.keyPowerStops + relRimStops + state.rimHairBonus, stepRound),
      MIN_POWER,
      MAX_POWER
    );
    const rimPowerStops = clamp(roundTo(recRimStops + state.rimAdjustStops, stepRound), MIN_POWER, MAX_POWER);

    const sideText = rimSide === "left" ? "左侧单边" : rimSide === "right" ? "右侧单边" : "背光侧单边";
    const contrastMultiple = Math.pow(2, contrast);

    return {
      stepRound,
      evBg,
      evBgEst,
      evShd,
      evKey,
      evKeySolo,
      fillReserveEv,
      contrast,
      contrastMultiple,
      fillRecommendOff,
      relFillStops,
      recFillStops,
      fillPowerStops,
      rimMode,
      rimSideText: sideText,
      rimLift,
      rimAbs,
      rimCeil,
      relRimStops,
      recRimStops,
      rimPowerStops,
    };
  }

  function flashBannerHtml(isOn, label, lamps) {
    const cls = isOn ? "wiz-flash-banner is-on" : "wiz-flash-banner is-off";
    const icon = isOn ? I.flashOn() : I.flashOff();
    const pills = [
      { k: "主", on: lamps.key },
      { k: "填", on: lamps.fill },
      { k: "廓", on: lamps.rim },
    ]
      .map((p) => `<span class="lamp-pill${p.on ? " lit" : ""}">${p.k}</span>`)
      .join("");
    return `<div class="${cls}"><span class="wiz-flash-left">${icon}<span>${label}</span></span><span class="wiz-lamps">${pills}</span></div>`;
  }

  function lockedStripHtml(cam) {
    return `<div class="wiz-locked-strip"><span>已锁机身参数</span><span class="wiz-locked-val mono">ISO ${cam.iso} · ${formatShutter(cam.shutter)} · f/${cam.aperture.toFixed(1)}</span></div>`;
  }

  function goalCardHtml(targetLabel, targetEv, evInfo, purposeText, quantHtml) {
    return `
      <div class="wiz-goal-card">
        <div class="wiz-goal-head">
          <span class="wiz-goal-title">${targetLabel} · ${evInfo.levelText}</span>
          <span class="wiz-goal-ev mono">${fmtEV(targetEv)} EV</span>
        </div>
        <div>
          <div class="wiz-meter-bar"><div class="wiz-meter-pin" style="left:${evInfo.meterPct.toFixed(1)}%"></div></div>
          <div class="wiz-meter-ticks mono"><span>-3</span><span>-1.5</span><span>0</span><span>+1.5</span><span>+3</span></div>
        </div>
        <div class="wiz-goal-row"><span class="wiz-goal-k">多亮</span><span>${evInfo.cameraHint}</span></div>
        <div class="wiz-goal-row"><span class="wiz-goal-k">目的</span><span>${purposeText}</span></div>
        ${quantHtml ? `<div class="wiz-quant-box">${quantHtml}</div>` : ""}
      </div>
    `;
  }

  function choiceBtnHtml(id, title, sub, cls = "", disabled = false) {
    return `
      <button id="${id}" type="button" class="wiz-choice-btn ${cls}" ${disabled ? "disabled" : ""}>
        <div>
          <div class="wiz-choice-title">${title}</div>
          ${sub ? `<div class="wiz-choice-sub">${sub}</div>` : ""}
        </div>
        ${cls.includes("is-primary") ? I.arrowRight() : ""}
      </button>
    `;
  }

  // ==================== 5 个阶段渲染 ====================
  function renderStep1(preset, cam, q) {
    const bgInfo = describeEvBrightness(q.evBg);
    const nextEntry = cam.canBrighten ? cam.ladder[cam.ladderIdx + 1] : null;
    const isMoving = state.shootingMode === "moving";
    const { apPool } = getSafeCameraLists(preset);
    const apChoices = apPool.filter((v) => [1.8, 2.0, 2.2, 2.8].includes(v));
    const apChips = (apChoices.length ? apChoices : [1.8, 2.0, 2.8])
      .map(
        (v) =>
          `<button type="button" class="wiz-chip mono${Math.abs(state.baseAperture - v) < 0.05 ? " active" : ""}" data-ap="${v}">f/${v.toFixed(1)}</button>`
      )
      .join("");

    const badgeCls = cam.atDarkRedline
      ? "wiz-delta-badge is-bad"
      : cam.atBrightRedline
        ? "wiz-delta-badge is-bad"
        : changeNote
          ? "wiz-delta-badge"
          : "wiz-delta-badge is-ok";

    const badgeText = cam.atDarkRedline
      ? "已达画质红线"
      : cam.atBrightRedline
        ? "建议换暗景或加 ND"
        : changeNote || "起手参数已就绪";

    const darkSub = nextEntry
      ? `按红线顺序调至 ISO ${nextEntry.iso} · ${formatShutter(nextEntry.shutter)}`
      : `已到 ISO ${cam.iso} + ${formatShutter(cam.shutter)} 红线极限，请换更亮灯箱背景或直接进下一步`;

    const brightSub = cam.canStopDownAperture
      ? "严禁开扩展 ISO 50，微收 1/3 档光圈压亮"
      : state.ladderIdx > 0
        ? "退回上一档更暗的 ISO / 更快快门"
        : "已达光圈微收上限，建议换较暗背景或加装 ND 镜";

    return `
      ${flashBannerHtml(false, "关闭引闪器（纯测场馆环境）", { key: false, fill: false, rim: false })}
      <div class="wiz-hero-card">
        <div class="wiz-hero-top">
          <span class="wiz-hero-label">当前机身参数 · M 档 · RAW（JPG 关 DRO）</span>
          <span class="${badgeCls}">${badgeText}</span>
        </div>
        <div class="wiz-param-grid">
          <div class="wiz-param-cell${changedKey === "iso" ? " wiz-changed" : ""}">
            <span class="wiz-param-k">ISO</span>
            <span class="wiz-param-val mono">${cam.iso}</span>
          </div>
          <div class="wiz-param-cell${changedKey === "shutter" ? " wiz-changed" : ""}">
            <span class="wiz-param-k">快门</span>
            <span class="wiz-param-val mono">${formatShutter(cam.shutter)}</span>
          </div>
          <div class="wiz-param-cell${changedKey === "aperture" ? " wiz-changed" : ""}">
            <span class="wiz-param-k">光圈</span>
            <span class="wiz-param-val mono">f/${cam.aperture.toFixed(1)}</span>
          </div>
        </div>
        <div class="wiz-chip-group">
          <span class="wiz-chip-label">拍摄状态（决定快门能否放慢）</span>
          <div class="wiz-chips">
            <button type="button" class="wiz-chip${!isMoving ? " active" : ""}" data-mode="standing">站定摆拍（允许 1/125–1/100）</button>
            <button type="button" class="wiz-chip${isMoving ? " active" : ""}" data-mode="moving">走动抓拍（锁死 ${formatShutter(cam.ladder[0].shutter)}）</button>
          </div>
        </div>
        <div class="wiz-chip-group">
          <span class="wiz-chip-label">起手工作光圈（f/2.0–2.8 景深更稳，f/1.8 进光最多）</span>
          <div class="wiz-chips">${apChips}</div>
        </div>
      </div>
      ${goalCardHtml(
        "场馆背景目标",
        q.evBg,
        bgInfo,
        "无 HSS 小闪灯打不亮大场馆，只能靠机身参数定背景；定好后整组锁死不动，避免后面调灯耦合跑偏。",
        `<strong>选景避坑：</strong>优先面向亮展位、灯箱或亮通道；避开仰拍纯黑钢架顶。`
      )}
      <div class="wiz-choices">
        ${choiceBtnHtml("wiz-bg-dark", "太暗了，提亮一档", darkSub, cam.canBrighten ? "is-adjust" : "is-warn", !cam.canBrighten)}
        ${choiceBtnHtml("wiz-bg-ok", "差不多了，锁死机身 → 下一步", "背景接近目标，进入阶段 2「只开主光」", "is-primary")}
        ${choiceBtnHtml("wiz-bg-bright", "太亮了，压暗一档", brightSub, state.ladderIdx > 0 || cam.canStopDownAperture ? "" : "is-warn", !(state.ladderIdx > 0 || cam.canStopDownAperture))}
      </div>
    `;
  }

  function renderStep2(preset, cam, q) {
    const keyInfo = describeEvBrightness(q.evKeySolo);
    const chips = KEY_POWER_PRESETS.map(
      (p) =>
        `<button type="button" class="wiz-chip mono${Math.abs(state.keyPowerStops - p) < 0.05 ? " active" : ""}" data-key-preset="${p}">${formatFlashPower(p)}</button>`
    ).join("");
    const quantNote = q.fillReserveEv > 0.05
      ? `<strong>量化预留：</strong>预设最终亮颊目标是 <b class="mono">${fmtEV(q.evKey)} EV</b>，因为下一阶段还要加正面填充光（叠加约 <b class="mono">+${q.fillReserveEv.toFixed(2)} EV</b>），所以只开主光时先打到 <b class="mono">${fmtEV(q.evKeySolo)} EV</b> 最精准。`
      : `<strong>量化提示：</strong>环境光已够亮，下一阶段预计不用填充，主光直接打到 <b class="mono">${fmtEV(q.evKey)} EV</b>。`;

    return `
      ${flashBannerHtml(true, "仅开左侧主光（填充、轮廓先关 · M 档）", { key: true, fill: false, rim: false })}
      ${lockedStripHtml(cam)}
      <div class="wiz-hero-card">
        <div class="wiz-hero-top">
          <span class="wiz-hero-label">记录你当前主光功率（方便软件量化后续两灯）</span>
          <span class="wiz-delta-badge${changeNote ? "" : " is-ok"}">${changeNote || "M 档手动功率"}</span>
        </div>
        <div class="wiz-power-hero${changedKey === "key" ? " wiz-changed" : ""}">
          <span class="wiz-param-k">主光（左侧 · 建议距人 1.0–1.5m）</span>
          <div class="wiz-power-big mono">${formatFlashPower(state.keyPowerStops)}</div>
          <div class="wiz-power-sub">灯越近光越柔、越省功率；尽量只照亮受光侧半张脸</div>
        </div>
        <div class="wiz-chip-group">
          <span class="wiz-chip-label">快捷设主光起手功率</span>
          <div class="wiz-chips">${chips}</div>
        </div>
      </div>
      ${goalCardHtml(
        "只开主光亮颊目标",
        q.evKeySolo,
        keyInfo,
        "先单独钉死高光天花板：让受光侧脸颊透亮但绝不死白，并把最终要加的正面填充光提前留好余量。",
        quantNote
      )}
      <div class="wiz-choices">
        ${choiceBtnHtml("wiz-key-dark", "主光偏暗，加大 +0.5 档", `功率升至 ${formatFlashPower(state.keyPowerStops + 0.5)}`, "is-adjust", state.keyPowerStops >= MAX_POWER - 0.01)}
        ${choiceBtnHtml("wiz-key-ok", "亮透且斑马纹零闪烁 → 下一步", "记录当前主光功率，进入阶段 3「正面填充光」", "is-primary")}
        ${choiceBtnHtml("wiz-key-bright", "高光爆了/斑马纹闪烁，降 -0.5 档", `功率降至 ${formatFlashPower(state.keyPowerStops - 0.5)}`, "is-warn", state.keyPowerStops <= MIN_POWER + 0.01)}
      </div>
    `;
  }

  function renderStep3(preset, cam, q) {
    const shdInfo = describeEvBrightness(q.evShd);
    const fillOn = (!q.fillRecommendOff && !state.fillDisabledByUser) || state.fillForceOn;
    const diffFromKey = fillOn ? q.fillPowerStops - state.keyPowerStops : null;
    const bannerLabel = fillOn
      ? "主光保持 + 开正面填充光（轮廓先关 · M 档）"
      : "建议关闭填充光（仅主光 + 环境已够亮）";

    const quantHtml = q.fillRecommendOff
      ? `<strong>量化结论：</strong>场馆环境光（估算 <b class="mono">${fmtEV(q.evBgEst)} EV</b>）已接近或高于暗颊目标 <b class="mono">${fmtEV(q.evShd)} EV</b>。再开填充光会把脸打平，建议关掉填充光或加黑旗负补光。`
      : `<strong>物理量化公式：</strong>基于你记录的主光 <b class="mono">${formatFlashPower(state.keyPowerStops)}</b>，要卡进暗颊 <b class="mono">${fmtEV(q.evShd)} EV</b>、亮颊 <b class="mono">${fmtEV(q.evKey)} EV</b>（完美光比 <b class="mono">${q.contrast.toFixed(1)} EV ≈ 亮面为暗面 ${q.contrastMultiple.toFixed(1)} 倍亮度</b>），填充光只需比主光低 <b class="mono">${Math.abs(q.relFillStops).toFixed(1)} 档</b>${state.fillDistBonus > 0 ? "（已加远距 +1.0 档补偿）" : ""}。`;

    return `
      ${flashBannerHtml(fillOn, bannerLabel, { key: true, fill: fillOn, rim: false })}
      ${lockedStripHtml(cam)}
      <div class="wiz-hero-card">
        <div class="wiz-hero-top">
          <span class="wiz-hero-label">正面填充光（轴上补暗面 · 柔和均匀）</span>
          <span class="wiz-delta-badge${changeNote ? "" : " is-ok"}">${changeNote || (fillOn ? `比主光 ${formatDeltaStops(diffFromKey)}` : "已关闭")}</span>
        </div>
        <div class="wiz-power-hero${changedKey === "fill" ? " wiz-changed" : ""}">
          <span class="wiz-param-k">推荐起手功率（相对主光 ${formatFlashPower(state.keyPowerStops)} 自动计算）</span>
          <div class="wiz-power-big mono">${fillOn ? formatFlashPower(q.fillPowerStops) : "关闭 OFF"}</div>
          <div class="wiz-power-sub">${fillOn ? `自动算得起手 ${formatFlashPower(q.recFillStops)}${Math.abs(state.fillAdjustStops) >= 0.05 ? ` · 已微调 ${formatDeltaStops(state.fillAdjustStops)}` : ""}` : "仅保留主光 + 场馆环境光自然填充暗面"}</div>
        </div>
        <div class="wiz-chip-group">
          <span class="wiz-chip-label">填充灯距补偿（平方反比定律：远半步多补 1 档）</span>
          <div class="wiz-chips">
            <button type="button" class="wiz-chip${state.fillDistBonus < 0.1 ? " active" : ""}" data-fill-dist="0">与主光差不多远（+0.0）</button>
            <button type="button" class="wiz-chip${state.fillDistBonus > 0.1 ? " active" : ""}" data-fill-dist="1">在相机后方更远（+1.0 档）</button>
          </div>
        </div>
      </div>
      ${goalCardHtml(
        "暗侧脸颊目标",
        q.evShd,
        shdInfo,
        "把背光半边脸托干净不死黑，同时保住明显明暗转折与打光痕迹——绝不打平，让后期有立体层次。",
        quantHtml
      )}
      <div class="wiz-choices">
        ${choiceBtnHtml("wiz-fill-dark", "暗面太黑/脏，加大填充 +0.3 档", fillOn ? `调至 ${formatFlashPower(q.fillPowerStops + 0.3)}` : "重新打开填充光", "is-adjust", fillOn && q.fillPowerStops >= MAX_POWER - 0.01)}
        ${choiceBtnHtml("wiz-fill-ok", "暗面干净且有立体层次 → 下一步", "进入阶段 4「单边轮廓光」", "is-primary")}
        ${choiceBtnHtml("wiz-fill-flat", "脸太平/没打光痕迹，压暗 -0.3 档", fillOn ? `调至 ${formatFlashPower(q.fillPowerStops - 0.3)}` : "已关闭填充光，可点「下一步」", "", !fillOn || q.fillPowerStops <= MIN_POWER + 0.01)}
      </div>
    `;
  }

  function renderStep4(preset, cam, q) {
    const targetDisplayEv = q.rimMode === "relative_lift" ? q.evBgEst + q.rimLift : q.rimAbs;
    const rimInfo = describeEvBrightness(targetDisplayEv);
    const rimModeText = q.rimMode === "relative_lift"
      ? `同区提亮比 +${q.rimLift.toFixed(1)} EV（上限 ${fmtEV(q.rimCeil)} EV）`
      : `绝对目标 ${fmtEV(q.rimAbs)} EV`;
    const quantHtml = `<strong>单边轮廓量化（${q.rimSideText}）：</strong>当前预设采用「${rimModeText}」，基于主光 <b class="mono">${formatFlashPower(state.keyPowerStops)}</b> 算得起手比主光 <b class="mono">${formatDeltaStops(q.relRimStops)}</b>（已叠加发色补偿 <b class="mono">${formatDeltaStops(state.rimHairBonus)}</b>）。只勾一侧肩颈发丝边缘，不打两边全轮廓。`;

    return `
      ${flashBannerHtml(true, `三灯全开 · 加${q.rimSideText}轮廓光（M 档）`, { key: true, fill: (!q.fillRecommendOff && !state.fillDisabledByUser) || state.fillForceOn, rim: true })}
      ${lockedStripHtml(cam)}
      <div class="wiz-hero-card">
        <div class="wiz-hero-top">
          <span class="wiz-hero-label">轮廓光（${q.rimSideText} · 柔和分离发丝肩线）</span>
          <span class="wiz-delta-badge${changeNote ? "" : " is-ok"}">${changeNote || `比主光 ${formatDeltaStops(q.rimPowerStops - state.keyPowerStops)}`}</span>
        </div>
        <div class="wiz-power-hero${changedKey === "rim" ? " wiz-changed" : ""}">
          <span class="wiz-param-k">推荐起手功率（自动关联主光与预设）</span>
          <div class="wiz-power-big mono">${formatFlashPower(q.rimPowerStops)}</div>
          <div class="wiz-power-sub">自动算得起手 ${formatFlashPower(q.recRimStops)}${Math.abs(state.rimAdjustStops) >= 0.05 ? ` · 已微调 ${formatDeltaStops(state.rimAdjustStops)}` : ""}</div>
        </div>
        <div class="wiz-chip-group">
          <span class="wiz-chip-label">角色发色 / 外套反照率补偿</span>
          <div class="wiz-chips">
            <button type="button" class="wiz-chip${state.rimHairBonus > 0.1 ? " active" : ""}" data-rim-hair="0.5">深黑发/黑衣（+0.5 档）</button>
            <button type="button" class="wiz-chip${Math.abs(state.rimHairBonus) < 0.1 ? " active" : ""}" data-rim-hair="0">常规发色（+0.0）</button>
            <button type="button" class="wiz-chip${state.rimHairBonus < -0.1 ? " active" : ""}" data-rim-hair="-0.5">白发/浅衣防爆（-0.5 档）</button>
          </div>
        </div>
      </div>
      ${goalCardHtml(
        "单边轮廓光目标",
        targetDisplayEv,
        rimInfo,
        "把 Coser 发丝与深色服饰从背景剥离出呼吸感；力度温和略低于主光，避免抢脸或白发炸成死白。",
        quantHtml
      )}
      <div class="wiz-choices">
        ${choiceBtnHtml("wiz-rim-dark", "边太弱/和背景糊在一起，+0.5 档", `调至 ${formatFlashPower(q.rimPowerStops + 0.5)}`, "is-adjust", q.rimPowerStops >= MAX_POWER - 0.01)}
        ${choiceBtnHtml("wiz-rim-ok", "相机里整体大差不差 → 去拍双图精调", "进入阶段 5「同机位两连拍上传」", "is-primary")}
        ${choiceBtnHtml("wiz-rim-bright", "发丝边缘发白过爆，-0.5 档", `调至 ${formatFlashPower(q.rimPowerStops - 0.5)}`, "is-warn", q.rimPowerStops <= MIN_POWER + 0.01)}
      </div>
    `;
  }

  function renderStep5(preset, cam, q) {
    const fillOn = (!q.fillRecommendOff && !state.fillDisabledByUser) || state.fillForceOn;
    const fillStr = fillOn ? formatFlashPower(q.fillPowerStops) : "关闭 OFF";
    return `
      ${flashBannerHtml(true, "粗调完成！参数与灯位原地锁死不动", { key: true, fill: fillOn, rim: true })}
      <div class="wiz-hero-card">
        <div class="wiz-hero-top">
          <span class="wiz-hero-label">本轮粗调参数记录（可带入导入页核对）</span>
          <span class="wiz-delta-badge is-ok">准备精调</span>
        </div>
        <div class="wiz-summary-grid">
          <div class="wiz-sum-cell"><div class="wiz-sum-k">机身参数（M 档）</div><div class="wiz-sum-v mono">ISO ${cam.iso} · ${formatShutter(cam.shutter)} · f/${cam.aperture.toFixed(1)}</div></div>
          <div class="wiz-sum-cell"><div class="wiz-sum-k">目标光比 / 亮颊</div><div class="wiz-sum-v mono">${q.contrast.toFixed(1)} EV · ${fmtEV(q.evKey)} EV</div></div>
          <div class="wiz-sum-cell"><div class="wiz-sum-k">主光（左侧）</div><div class="wiz-sum-v mono">${formatFlashPower(state.keyPowerStops)}</div></div>
          <div class="wiz-sum-cell"><div class="wiz-sum-k">填充光（正面）</div><div class="wiz-sum-v mono">${fillStr}</div></div>
          <div class="wiz-sum-cell"><div class="wiz-sum-k">轮廓光（${q.rimSideText}）</div><div class="wiz-sum-v mono">${formatFlashPower(q.rimPowerStops)}</div></div>
          <div class="wiz-sum-cell"><div class="wiz-sum-k">场馆背景目标</div><div class="wiz-sum-v mono">${fmtEV(q.evBg)} EV</div></div>
        </div>
      </div>
      <div class="wiz-goal-card">
        <div class="wiz-goal-head">
          <span class="wiz-goal-title">最后一步：原地拍同机位两连拍</span>
          <span class="wiz-goal-ev mono">2 张原图</span>
        </div>
        <div class="guide-steps" style="margin-top:4px">
          <div class="guide-step">
            <span class="guide-num mono">1</span>
            <div><b>关引闪器</b>拍第 1 张（纯环境基准）<div class="guide-sub">Coser 原地站定、机身参数和三盏灯位置完全不动</div></div>
          </div>
          <div class="guide-step">
            <span class="guide-num mono">2</span>
            <div><b>开引闪器</b>原地再拍第 2 张（三灯全开）<div class="guide-sub">安卓手机用 Type-C OTG 读卡器直选两张 .ARW 原图</div></div>
          </div>
        </div>
        <div class="wiz-quant-box">
          <strong>接下来交给软件：</strong>确定性线性物理求解器会把肉眼抓不准的 0.1–0.5 档偏差和多灯叠加耦合精确算出来，1 次微调直接卡死目标光比。
        </div>
      </div>
    `;
  }

  function bindStepEvents(preset, cam, q) {
    const c = ctx.container;
    const skipBtn = c.querySelector("#wiz-skip");
    if (skipBtn) skipBtn.addEventListener("click", () => ctx.onGoImport(false));

    // Step 1
    c.querySelectorAll("[data-mode]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const mode = btn.getAttribute("data-mode");
        if (mode === state.shootingMode) return;
        pushHistory();
        state.shootingMode = mode;
        state.ladderIdx = 0;
        state.bgStatus = "ok";
        changedKey = "shutter";
        changeNote = mode === "moving" ? "抓拍模式：已锁死最快同步快门" : "站定模式：允许按顺序微降快门";
        render();
      });
    });

    c.querySelectorAll("[data-ap]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ap = Number(btn.getAttribute("data-ap"));
        if (Math.abs(ap - state.baseAperture) < 0.05) return;
        pushHistory();
        state.baseAperture = ap;
        state.apertureBumpIdx = 0;
        state.bgStatus = "ok";
        changedKey = "aperture";
        changeNote = `工作光圈已设为 f/${ap.toFixed(1)}`;
        render();
      });
    });

    const bgDark = c.querySelector("#wiz-bg-dark");
    if (bgDark) {
      bgDark.addEventListener("click", () => {
        if (!cam.canBrighten) return;
        pushHistory();
        state.ladderIdx = Math.min(cam.ladder.length - 1, state.ladderIdx + 1);
        const nxt = cam.ladder[state.ladderIdx];
        changedKey = nxt.changed || "iso";
        changeNote = nxt.note;
        state.bgStatus = state.ladderIdx >= cam.ladder.length - 1 ? "dark_redline" : "ok";
        render();
      });
    }

    const bgBright = c.querySelector("#wiz-bg-bright");
    if (bgBright) {
      bgBright.addEventListener("click", () => {
        if (state.ladderIdx > 0) {
          pushHistory();
          const prevEntry = cam.ladder[state.ladderIdx];
          state.ladderIdx -= 1;
          const curEntry = cam.ladder[state.ladderIdx];
          changedKey = curEntry.iso !== prevEntry.iso ? "iso" : "shutter";
          changeNote = `已压暗 1 步至 ISO ${curEntry.iso} · ${formatShutter(curEntry.shutter)}`;
          state.bgStatus = "ok";
          render();
        } else if (cam.canStopDownAperture) {
          pushHistory();
          state.apertureBumpIdx += 1;
          changedKey = "aperture";
          const nextAp = getCurrentCamera(preset).aperture;
          changeNote = `亮馆禁 ISO 50，微收光圈至 f/${nextAp.toFixed(1)}`;
          state.bgStatus = state.apertureBumpIdx >= cam.maxBump ? "bright_redline" : "ok";
          render();
        }
      });
    }

    const bgOk = c.querySelector("#wiz-bg-ok");
    if (bgOk) {
      bgOk.addEventListener("click", () => {
        pushHistory();
        state.step = 2;
        changedKey = "key";
        changeNote = "机身已锁死，开始调主光";
        render();
      });
    }

    // Step 2
    c.querySelectorAll("[data-key-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const val = Number(btn.getAttribute("data-key-preset"));
        if (Math.abs(val - state.keyPowerStops) < 0.05) return;
        pushHistory();
        state.keyPowerStops = val;
        changedKey = "key";
        changeNote = `主光已设为 ${formatFlashPower(val)}`;
        render();
      });
    });

    const keyDark = c.querySelector("#wiz-key-dark");
    if (keyDark) {
      keyDark.addEventListener("click", () => {
        if (state.keyPowerStops >= MAX_POWER - 0.01) return;
        pushHistory();
        state.keyPowerStops = clamp(Math.round((state.keyPowerStops + 0.5) * 10) / 10, MIN_POWER, MAX_POWER);
        changedKey = "key";
        changeNote = `主光加大 +0.5 档 → ${formatFlashPower(state.keyPowerStops)}`;
        render();
      });
    }

    const keyBright = c.querySelector("#wiz-key-bright");
    if (keyBright) {
      keyBright.addEventListener("click", () => {
        if (state.keyPowerStops <= MIN_POWER + 0.01) return;
        pushHistory();
        state.keyPowerStops = clamp(Math.round((state.keyPowerStops - 0.5) * 10) / 10, MIN_POWER, MAX_POWER);
        changedKey = "key";
        changeNote = `主光降 -0.5 档防死白 → ${formatFlashPower(state.keyPowerStops)}`;
        render();
      });
    }

    const keyOk = c.querySelector("#wiz-key-ok");
    if (keyOk) {
      keyOk.addEventListener("click", () => {
        pushHistory();
        state.step = 3;
        changedKey = "fill";
        changeNote = "已按主光量化计算填充起手";
        render();
      });
    }

    // Step 3
    c.querySelectorAll("[data-fill-dist]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const bonus = Number(btn.getAttribute("data-fill-dist"));
        if (Math.abs(bonus - state.fillDistBonus) < 0.05) return;
        pushHistory();
        state.fillDistBonus = bonus;
        state.fillAdjustStops = 0.0;
        changedKey = "fill";
        changeNote = bonus > 0 ? "已叠加远距补偿 +1.0 档" : "已按同距基准重新量化";
        render();
      });
    });

    const fillDark = c.querySelector("#wiz-fill-dark");
    if (fillDark) {
      fillDark.addEventListener("click", () => {
        pushHistory();
        if (state.fillDisabledByUser || q.fillRecommendOff) {
          state.fillDisabledByUser = false;
          state.fillForceOn = true;
        }
        state.fillAdjustStops = Math.round((state.fillAdjustStops + 0.3) * 10) / 10;
        changedKey = "fill";
        changeNote = "填充光加大 +0.3 档";
        render();
      });
    }

    const fillFlat = c.querySelector("#wiz-fill-flat");
    if (fillFlat) {
      fillFlat.addEventListener("click", () => {
        pushHistory();
        state.fillAdjustStops = Math.round((state.fillAdjustStops - 0.3) * 10) / 10;
        changedKey = "fill";
        changeNote = "填充光压暗 -0.3 档以保立体";
        render();
      });
    }

    const fillOk = c.querySelector("#wiz-fill-ok");
    if (fillOk) {
      fillOk.addEventListener("click", () => {
        pushHistory();
        state.step = 4;
        changedKey = "rim";
        changeNote = "已按主光量化计算单边轮廓起手";
        render();
      });
    }

    // Step 4
    c.querySelectorAll("[data-rim-hair]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const bonus = Number(btn.getAttribute("data-rim-hair"));
        if (Math.abs(bonus - state.rimHairBonus) < 0.05) return;
        pushHistory();
        state.rimHairBonus = bonus;
        state.rimAdjustStops = 0.0;
        changedKey = "rim";
        changeNote = bonus > 0 ? "深色发衣已加 +0.5 档" : bonus < 0 ? "白发浅衣已减 -0.5 档" : "已恢复常规发色基准";
        render();
      });
    });

    const rimDark = c.querySelector("#wiz-rim-dark");
    if (rimDark) {
      rimDark.addEventListener("click", () => {
        if (q.rimPowerStops >= MAX_POWER - 0.01) return;
        pushHistory();
        state.rimAdjustStops = Math.round((state.rimAdjustStops + 0.5) * 10) / 10;
        changedKey = "rim";
        changeNote = "轮廓光加大 +0.5 档";
        render();
      });
    }

    const rimBright = c.querySelector("#wiz-rim-bright");
    if (rimBright) {
      rimBright.addEventListener("click", () => {
        if (q.rimPowerStops <= MIN_POWER + 0.01) return;
        pushHistory();
        state.rimAdjustStops = Math.round((state.rimAdjustStops - 0.5) * 10) / 10;
        changedKey = "rim";
        changeNote = "轮廓光降 -0.5 档防发丝死白";
        render();
      });
    }

    const rimOk = c.querySelector("#wiz-rim-ok");
    if (rimOk) {
      rimOk.addEventListener("click", () => {
        pushHistory();
        completedOnce = true;
        state.step = 5;
        changedKey = "";
        changeNote = "";
        render();
      });
    }
  }

  function renderBottomBar() {
    if (!ctx.bottomBar) return;
    const isLast = state.step === 5;
    const backBtn = `<button id="wiz-btn-back" class="btn" type="button" ${history.length === 0 ? "disabled" : ""}>${I.arrowLeft()}<span>回退上一步</span></button>`;
    const rightBtn = isLast
      ? `<button id="wiz-btn-upload" class="btn btn-primary" type="button"><span>已拍好，去上传样片精调</span>${I.arrowRight()}</button>`
      : `<button id="wiz-btn-reset" class="btn" type="button" ${history.length === 0 ? "disabled" : ""}>重置本轮</button>`;

    ctx.bottomBar.innerHTML = `<div class="bottom-bar-inner">${backBtn}${rightBtn}</div>`;

    const backEl = ctx.bottomBar.querySelector("#wiz-btn-back");
    if (backEl) backEl.addEventListener("click", goBack);

    const resetEl = ctx.bottomBar.querySelector("#wiz-btn-reset");
    if (resetEl) {
      resetEl.addEventListener("click", () => {
        reset();
        ctx.onToast("已重置回阶段 1 起手参数");
      });
    }

    const uploadEl = ctx.bottomBar.querySelector("#wiz-btn-upload");
    if (uploadEl) {
      uploadEl.addEventListener("click", () => {
        completedOnce = true;
        ctx.onGoImport(true);
      });
    }
  }

  function render() {
    if (!ctx.container) return;
    const preset = ctx.getPreset();
    if (!preset) return;
    const cam = getCurrentCamera(preset);
    const q = computeLightingQuant(preset);

    const titles = {
      1: "关闪定背景（按红线渐进调档）",
      2: "只开左侧主光（钉高光并留余量）",
      3: "开正面填充光（量化完美光比）",
      4: `加${q.rimSideText}轮廓光（温和分离）`,
      5: "粗调完成 · 原地拍两连拍上传",
    };

    let bodyHtml = "";
    if (state.step === 1) bodyHtml = renderStep1(preset, cam, q);
    else if (state.step === 2) bodyHtml = renderStep2(preset, cam, q);
    else if (state.step === 3) bodyHtml = renderStep3(preset, cam, q);
    else if (state.step === 4) bodyHtml = renderStep4(preset, cam, q);
    else bodyHtml = renderStep5(preset, cam, q);

    const pct = (state.step / 5) * 100;
    const presetName = preset.display_name || preset.preset_name || "当前预设";

    ctx.container.innerHTML = `
      <div class="wizard-wrap">
        <div class="wiz-head-row">
          <span class="wiz-step-tag">${I.compass()}<span class="mono">阶段 ${state.step} / 5</span><span>· ${presetName}</span></span>
          <button id="wiz-skip" class="link-btn" type="button">跳过，直接传图</button>
        </div>
        <div class="wiz-progress-track"><div class="wiz-progress-fill" style="width:${pct}%"></div></div>
        <div class="wiz-step-title">${titles[state.step]}</div>
        <div class="wiz-stage-enter">${bodyHtml}</div>
      </div>
    `;

    bindStepEvents(preset, cam, q);
    renderBottomBar();
  }

  function reset() {
    state = makeInitialState();
    history = [];
    changedKey = "";
    changeNote = "";
    render();
  }

  function getSummary() {
    if (!completedOnce && history.length === 0) return null;
    const preset = ctx.getPreset();
    if (!preset) return null;
    const cam = getCurrentCamera(preset);
    const q = computeLightingQuant(preset);
    const fillOn = (!q.fillRecommendOff && !state.fillDisabledByUser) || state.fillForceOn;
    return {
      completed: completedOnce,
      text: `本轮粗调参考：ISO ${cam.iso} · ${formatShutter(cam.shutter)} · f/${cam.aperture.toFixed(1)} ｜ 主 ${formatFlashPower(state.keyPowerStops)} · 填 ${fillOn ? formatFlashPower(q.fillPowerStops) : "关"} · 廓 ${formatFlashPower(q.rimPowerStops)}`,
    };
  }

  function init(options) {
    ctx = Object.assign({}, ctx, options || {});
    render();
  }

  return { init, render, reset, getSummary };
})();
