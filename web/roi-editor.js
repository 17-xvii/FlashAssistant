/* 零依赖 4 区手动框定编辑器（Pointer Events 触控/鼠标通用，全部使用 CSS 变量） */
window.RoiEditor = (function () {
  const META = [
    { key: "bg", label: "背景", colorVar: "var(--roi-bg)" },
    { key: "key", label: "亮颊", colorVar: "var(--roi-key)" },
    { key: "shadow", label: "暗颊", colorVar: "var(--roi-shadow)" },
    { key: "rim", label: "轮廓", colorVar: "var(--roi-rim)" },
  ];

  const SIZE_PRESETS = {
    bg: [0.06, 0.10, 0.16],
    key: [0.03, 0.05, 0.08],
    shadow: [0.03, 0.05, 0.08],
    rim: [0.035, 0.055, 0.09],
  };

  let modal = null;
  let stage = null;
  let imgEl = null;
  let overlayEl = null;
  let chipsEl = null;
  let sizeEl = null;

  let rois = {};
  let initialRois = {};
  let activeKey = "key";
  let dragState = null;
  let onConfirmCb = null;

  function clone(obj) {
    return JSON.parse(JSON.stringify(obj || {}));
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function normalizeRois(src) {
    const def = {
      bg: { x: 0.50, y: 0.14, r: 0.10 },
      key: { x: 0.43, y: 0.35, r: 0.05 },
      shadow: { x: 0.57, y: 0.35, r: 0.05 },
      rim: { x: 0.70, y: 0.30, r: 0.055 },
    };
    const out = {};
    for (const m of META) {
      const s = (src && src[m.key]) || def[m.key];
      out[m.key] = {
        x: clamp(Number(s.x) || def[m.key].x, 0.03, 0.97),
        y: clamp(Number(s.y) || def[m.key].y, 0.03, 0.97),
        r: clamp(Number(s.r) || def[m.key].r, 0.025, 0.22),
      };
    }
    return out;
  }

  function ensureDom() {
    if (modal) return;
    modal = document.createElement("div");
    modal.id = "roi-modal";
    modal.className = "roi-modal hidden";
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    modal.setAttribute("aria-label", "手动框定 4 个采样区域");
    modal.innerHTML = `
      <div class="roi-modal-head">
        <div>
          <div class="roi-modal-title">手动框定采样区域</div>
          <div class="roi-modal-sub">拖动圆圈对准大致范围 · 选底部标签可调大小</div>
        </div>
        <button id="roi-btn-close" class="icon-btn" type="button" aria-label="关闭"></button>
      </div>
      <div class="roi-stage-wrap">
        <div id="roi-stage" class="roi-stage">
          <img id="roi-bg-img" class="roi-bg-img" alt="纯净预览底图" draggable="false">
          <div id="roi-overlay" class="roi-overlay"></div>
        </div>
      </div>
      <div class="roi-controls">
        <div id="roi-chips" class="roi-chip-row"></div>
        <div class="roi-size-row">
          <span class="roi-size-label">当前框大小</span>
          <div id="roi-size-btns" class="roi-size-btns"></div>
        </div>
        <div class="roi-foot-btns">
          <button id="roi-btn-cancel" class="btn" type="button">取消</button>
          <button id="roi-btn-reset" class="btn" type="button">恢复自动</button>
          <button id="roi-btn-apply" class="btn btn-primary" type="button">确认重算</button>
        </div>
      </div>
    `;
    document.body.appendChild(modal);

    stage = modal.querySelector("#roi-stage");
    imgEl = modal.querySelector("#roi-bg-img");
    overlayEl = modal.querySelector("#roi-overlay");
    chipsEl = modal.querySelector("#roi-chips");
    sizeEl = modal.querySelector("#roi-size-btns");

    modal.querySelector("#roi-btn-close").innerHTML = window.Icons ? window.Icons.close() : "×";
    modal.querySelector("#roi-btn-close").addEventListener("click", close);
    modal.querySelector("#roi-btn-cancel").addEventListener("click", close);
    modal.querySelector("#roi-btn-reset").addEventListener("click", () => {
      rois = clone(initialRois);
      renderHandles();
      renderControls();
    });
    modal.querySelector("#roi-btn-apply").addEventListener("click", () => {
      const copy = clone(rois);
      const cb = onConfirmCb;
      close();
      if (cb) cb(copy);
    });

    imgEl.addEventListener("load", renderHandles);
    window.addEventListener("resize", () => {
      if (modal && !modal.classList.contains("hidden")) renderHandles();
    });
  }

  function renderControls() {
    chipsEl.innerHTML = "";
    for (const m of META) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "roi-chip" + (activeKey === m.key ? " active" : "");
      b.innerHTML = `<span class="roi-dot" style="background:${m.colorVar}"></span><span>${m.label}</span>`;
      b.addEventListener("click", () => {
        activeKey = m.key;
        renderControls();
        renderHandles();
      });
      chipsEl.appendChild(b);
    }

    sizeEl.innerHTML = "";
    const curR = rois[activeKey].r;
    const opts = SIZE_PRESETS[activeKey] || [0.04, 0.06, 0.10];
    const names = ["小", "中", "大"];
    let bestIdx = 0;
    opts.forEach((v, i) => {
      if (Math.abs(v - curR) < Math.abs(opts[bestIdx] - curR)) bestIdx = i;
    });
    opts.forEach((val, idx) => {
      const sb = document.createElement("button");
      sb.type = "button";
      sb.className = "roi-size-btn" + (idx === bestIdx ? " active" : "");
      sb.textContent = names[idx];
      sb.addEventListener("click", () => {
        rois[activeKey].r = val;
        renderControls();
        renderHandles();
      });
      sizeEl.appendChild(sb);
    });
  }

  function renderHandles() {
    const rect = imgEl.getBoundingClientRect();
    if (rect.width < 10 || rect.height < 10) return;
    const minDim = Math.min(rect.width, rect.height);
    overlayEl.style.width = `${rect.width}px`;
    overlayEl.style.height = `${rect.height}px`;
    overlayEl.innerHTML = "";

    for (const m of META) {
      const item = rois[m.key];
      const radPx = item.r * minDim;
      const el = document.createElement("div");
      el.className = "roi-handle" + (activeKey === m.key ? " is-active" : "");
      el.dataset.key = m.key;
      el.style.width = `${radPx * 2}px`;
      el.style.height = `${radPx * 2}px`;
      el.style.left = `${item.x * rect.width}px`;
      el.style.top = `${item.y * rect.height}px`;
      el.style.borderColor = m.colorVar;
      el.style.color = m.colorVar;
      el.innerHTML = `<span class="roi-handle-tag">${m.label}</span><span class="roi-cross"></span>`;

      el.addEventListener("pointerdown", (ev) => {
        ev.preventDefault();
        activeKey = m.key;
        el.setPointerCapture(ev.pointerId);
        const r = imgEl.getBoundingClientRect();
        dragState = {
          key: m.key,
          pointerId: ev.pointerId,
          rectW: r.width,
          rectH: r.height,
          startX: ev.clientX,
          startY: ev.clientY,
          origX: rois[m.key].x,
          origY: rois[m.key].y,
        };
        renderControls();
        overlayEl.querySelectorAll(".roi-handle").forEach((node) => {
          node.classList.toggle("is-active", node.dataset.key === m.key);
        });
      });

      el.addEventListener("pointermove", (ev) => {
        if (!dragState || dragState.pointerId !== ev.pointerId || dragState.key !== m.key) return;
        const dx = (ev.clientX - dragState.startX) / Math.max(dragState.rectW, 1);
        const dy = (ev.clientY - dragState.startY) / Math.max(dragState.rectH, 1);
        const nx = clamp(dragState.origX + dx, 0.03, 0.97);
        const ny = clamp(dragState.origY + dy, 0.03, 0.97);
        rois[m.key].x = Math.round(nx * 10000) / 10000;
        rois[m.key].y = Math.round(ny * 10000) / 10000;
        el.style.left = `${rois[m.key].x * dragState.rectW}px`;
        el.style.top = `${rois[m.key].y * dragState.rectH}px`;
      });

      const endDrag = (ev) => {
        if (dragState && dragState.pointerId === ev.pointerId) {
          dragState = null;
        }
      };
      el.addEventListener("pointerup", endDrag);
      el.addEventListener("pointercancel", endDrag);

      overlayEl.appendChild(el);
    }
  }

  function open({ imageUrl, rois: startRois, onConfirm }) {
    ensureDom();
    initialRois = normalizeRois(startRois);
    rois = clone(initialRois);
    activeKey = "key";
    onConfirmCb = onConfirm;
    imgEl.src = imageUrl || "";
    modal.classList.remove("hidden");
    renderControls();
    requestAnimationFrame(() => renderHandles());
  }

  function close() {
    if (modal) modal.classList.add("hidden");
    dragState = null;
  }

  return { open, close };
})();
