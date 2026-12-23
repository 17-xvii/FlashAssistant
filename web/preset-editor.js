/* 数据驱动的预设动态表单编辑器（禁止硬编码任何预设数值） */
window.PresetEditor = (function () {
  const POWER_OPTIONS = ["", "1/1", "1/2", "1/4", "1/8", "1/16", "1/32", "1/64", "1/128", "1/256"];

  function getByPath(obj, path) {
    return path.split(".").reduce((acc, k) => (acc && acc[k] !== undefined ? acc[k] : undefined), obj);
  }

  function setByPath(obj, path, value) {
    const keys = path.split(".");
    let cur = obj;
    for (let i = 0; i < keys.length - 1; i++) {
      if (typeof cur[keys[i]] !== "object" || cur[keys[i]] === null) cur[keys[i]] = {};
      cur = cur[keys[i]];
    }
    cur[keys[keys.length - 1]] = value;
  }

  function fmtVal(val, unit) {
    if (typeof val === "number") {
      const s = Number.isInteger(val) ? String(val) : (val > 0 ? `+${val.toFixed(1)}` : val.toFixed(1));
      if (unit === "EV" && val === 0) return "0.0 EV";
      if (unit === "EV") return `${val > 0 ? "+" : ""}${val.toFixed(1)} EV`;
      return unit ? `${val} ${unit}` : String(val);
    }
    return String(val ?? "");
  }

  function checkShowIf(field, presetObj) {
    if (!field.show_if) return true;
    return getByPath(presetObj, field.show_if.path) === field.show_if.equals;
  }

  function renderField(field, presetObj, onChange) {
    if (!checkShowIf(field, presetObj)) return null;
    const card = document.createElement("div");
    card.className = "field-card";
    const val = getByPath(presetObj, field.path);

    if (field.type === "range") {
      const head = document.createElement("div");
      head.className = "field-row";
      const lbl = document.createElement("span");
      lbl.textContent = field.label;
      const vSpan = document.createElement("b");
      vSpan.className = "field-val mono";
      vSpan.textContent = fmtVal(Number(val ?? 0), field.unit);
      head.append(lbl, vSpan);

      const range = document.createElement("input");
      range.type = "range";
      range.className = "field-range";
      range.min = field.min ?? -3;
      range.max = field.max ?? 3;
      range.step = field.step ?? 0.1;
      range.value = Number(val ?? 0);
      range.addEventListener("input", () => {
        const nv = parseFloat(range.value);
        vSpan.textContent = fmtVal(nv, field.unit);
        setByPath(presetObj, field.path, nv);
        onChange(field.path, nv, false);
      });
      card.append(head, range);
      return card;
    }

    if (field.type === "segmented") {
      const head = document.createElement("div");
      head.className = "field-row";
      head.textContent = field.label;
      const seg = document.createElement("div");
      seg.className = "seg-group";
      for (const opt of field.options || []) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "seg-btn" + (String(val) === String(opt.value) ? " active" : "");
        btn.textContent = opt.label;
        btn.addEventListener("click", () => {
          setByPath(presetObj, field.path, opt.value);
          onChange(field.path, opt.value, true);
        });
        seg.appendChild(btn);
      }
      card.append(head, seg);
      return card;
    }

    if (field.type === "boolean") {
      const row = document.createElement("label");
      row.className = "toggle-row";
      const lbl = document.createElement("span");
      lbl.textContent = field.label;
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = Boolean(val);
      cb.addEventListener("change", () => {
        setByPath(presetObj, field.path, cb.checked);
        onChange(field.path, cb.checked, false);
      });
      row.append(lbl, cb);
      card.appendChild(row);
      return card;
    }

    if (field.type === "number") {
      const head = document.createElement("div");
      head.className = "field-row";
      const lbl = document.createElement("span");
      lbl.textContent = field.label + (field.unit ? ` (${field.unit})` : "");
      head.appendChild(lbl);
      const inp = document.createElement("input");
      inp.type = "number";
      inp.className = "field-input mono";
      inp.step = field.step ?? 0.1;
      if (field.min !== undefined) inp.min = field.min;
      if (field.max !== undefined) inp.max = field.max;
      inp.value = val ?? "";
      inp.addEventListener("change", () => {
        const nv = parseFloat(inp.value);
        if (!Number.isNaN(nv)) {
          setByPath(presetObj, field.path, nv);
          onChange(field.path, nv, false);
        }
      });
      card.append(head, inp);
      return card;
    }

    if (field.type === "select" || field.type === "select_num" || field.type === "power_select") {
      const head = document.createElement("div");
      head.className = "field-row";
      head.textContent = field.label;
      const sel = document.createElement("select");
      sel.className = "field-select mono";
      let opts = field.options || [];
      if (field.type === "power_select") {
        opts = POWER_OPTIONS.map((p) => ({ value: p, label: p || "未填（仅显示 +/- 档）" }));
      } else if (field.type === "select_num") {
        opts = opts.map((n) => ({ value: n, label: `f/${Number(n).toFixed(1)}` }));
      }
      for (const opt of opts) {
        const o = document.createElement("option");
        o.value = opt.value;
        o.textContent = opt.label;
        if (String(val ?? "") === String(opt.value)) o.selected = true;
        sel.appendChild(o);
      }
      sel.addEventListener("change", () => {
        const nv = field.type === "select_num" ? parseFloat(sel.value) : sel.value;
        setByPath(presetObj, field.path, nv);
        onChange(field.path, nv, false);
      });
      card.append(head, sel);
      return card;
    }

    if (field.type === "number_list") {
      const head = document.createElement("div");
      head.className = "field-row";
      head.textContent = field.label + "（逗号分隔）";
      const inp = document.createElement("input");
      inp.type = "text";
      inp.className = "field-input mono";
      inp.value = Array.isArray(val) ? val.join(", ") : "";
      inp.addEventListener("change", () => {
        const arr = inp.value
          .split(",")
          .map((s) => parseFloat(s.trim()))
          .filter((n) => !Number.isNaN(n));
        if (arr.length > 0) {
          setByPath(presetObj, field.path, arr);
          onChange(field.path, arr, false);
        }
      });
      card.append(head, inp);
      return card;
    }

    // text 或未知 json 字段兜底
    const head = document.createElement("div");
    head.className = "field-row";
    head.textContent = field.label;
    const inp = document.createElement("input");
    inp.type = "text";
    inp.className = "field-input mono";
    inp.value = field.type === "json" ? JSON.stringify(val ?? "") : String(val ?? "");
    inp.addEventListener("change", () => {
      try {
        const nv = field.type === "json" ? JSON.parse(inp.value) : inp.value;
        setByPath(presetObj, field.path, nv);
        onChange(field.path, nv, false);
      } catch (e) {
        // 忽略非法 JSON 输入
      }
    });
    card.append(head, inp);
    return card;
  }

  function renderForm(container, schema, presetObj, onChange) {
    container.innerHTML = "";
    for (const group of schema || []) {
      const sec = document.createElement("div");
      const title = document.createElement("div");
      title.className = "section-label";
      title.textContent = group.title;
      sec.appendChild(title);
      let hasAny = false;
      for (const field of group.fields || []) {
        const el = renderField(field, presetObj, onChange);
        if (el) {
          sec.appendChild(el);
          hasAny = true;
        }
      }
      if (hasAny) container.appendChild(sec);
    }
  }

  return { renderForm };
})();
