"""外置热换预设配置、Pydantic 数据契约与动态表单 Schema 生成。"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PRESETS_DIR = PROJECT_ROOT / "presets"
DEFAULTS_DIR = PRESETS_DIR / "_defaults"
CALIBRATIONS_PATH = PRESETS_DIR / "camera_calibrations.json"
DEFAULT_PRESET_NAME = "vision_log_input_v1"

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def validate_preset_name(name: str) -> str:
    clean = (name or "").strip()
    if not _SAFE_NAME_RE.match(clean):
        raise ValueError("预设名称仅支持英文字母、数字、下划线与短横线（1-64位）")
    return clean


class CameraProfile(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = "Sony A7C"
    max_sync_shutter: str = "1/160"
    min_shutter: str = "1/100"
    allowed_shutters: list[float] = Field(default_factory=lambda: [0.00625, 0.008, 0.01])
    allowed_isos: list[int] = Field(default_factory=lambda: [100, 125, 160, 200, 250, 320, 400])
    default_aperture: float = 1.8
    aperture_mode: Literal["lock_current", "fixed_default"] = "lock_current"
    bright_fallback_apertures: list[float] = Field(
        default_factory=lambda: [2.0, 2.2, 2.5, 2.8, 3.2, 3.5, 4.0]
    )
    forbid_extended_iso: bool = True


class TargetsEV(BaseModel):
    model_config = ConfigDict(extra="allow")

    background_target: float = -0.8
    background_deadband: float = 0.25
    face_shadow_target: float = 0.0
    face_key_target: float = 1.4
    face_contrast_ratio: float = 1.4
    rim_mode: Literal["relative_lift", "absolute_ev"] = "relative_lift"
    rim_side: Literal["same_as_key", "auto_opposite", "left", "right"] = "auto_opposite"
    rim_lift_target_ev: float = 1.1
    rim_ceiling_ev: float = 1.2
    rim_target_abs: float = 0.5


class PresetConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    preset_name: str = DEFAULT_PRESET_NAME
    display_name: str = ""
    description: str = ""
    camera_profile: CameraProfile = Field(default_factory=CameraProfile)
    lighting_topology: dict[str, dict[str, Any]] = Field(
        default_factory=lambda: {
            "key_light": {"position": "far_left", "role": "sculpt_face_highlight"},
            "fill_light": {"position": "front_on_axis", "role": "lift_face_shadow_even"},
            "rim_light": {"position": "back_side", "role": "edge_separation"},
        }
    )
    targets_ev: TargetsEV = Field(default_factory=TargetsEV)
    flash_step_rounding: float = 0.1
    flash_current_powers: dict[str, str] = Field(
        default_factory=lambda: {"key": "", "fill": "", "rim": ""}
    )


# 已知字段的中文展示元数据；任何未列出的新增 JSON 字段会被动态推导出表单项
_KNOWN_FIELD_META: dict[str, dict[str, Any]] = {
    "targets_ev.background_target": {"label": "背景目标", "type": "range", "min": -3.0, "max": 2.0, "step": 0.1, "unit": "EV"},
    "targets_ev.face_shadow_target": {"label": "暗颊目标", "type": "range", "min": -2.0, "max": 2.0, "step": 0.1, "unit": "EV"},
    "targets_ev.face_key_target": {"label": "亮颊目标", "type": "range", "min": -1.0, "max": 3.0, "step": 0.1, "unit": "EV"},
    "targets_ev.face_contrast_ratio": {"label": "目标光比", "type": "number", "min": 0.2, "max": 3.5, "step": 0.1, "unit": "EV"},
    "targets_ev.background_deadband": {"label": "背景免调死区", "type": "number", "min": 0.0, "max": 0.6, "step": 0.05, "unit": "EV"},
    "targets_ev.rim_mode": {
        "label": "轮廓光模式",
        "type": "segmented",
        "options": [
            {"value": "absolute_ev", "label": "绝对亮度"},
            {"value": "relative_lift", "label": "同区提亮比"},
        ],
    },
    "targets_ev.rim_side": {
        "label": "轮廓光单边方向",
        "type": "segmented",
        "options": [
            {"value": "same_as_key", "label": "与主光同侧"},
            {"value": "auto_opposite", "label": "背光侧"},
            {"value": "left", "label": "左侧"},
            {"value": "right", "label": "右侧"},
        ],
    },
    "targets_ev.rim_lift_target_ev": {
        "label": "提亮比目标",
        "type": "range",
        "min": 0.2,
        "max": 2.5,
        "step": 0.1,
        "unit": "EV",
        "show_if": {"path": "targets_ev.rim_mode", "equals": "relative_lift"},
    },
    "targets_ev.rim_ceiling_ev": {
        "label": "防过曝天花板",
        "type": "range",
        "min": 0.0,
        "max": 2.5,
        "step": 0.1,
        "unit": "EV",
        "show_if": {"path": "targets_ev.rim_mode", "equals": "relative_lift"},
    },
    "targets_ev.rim_target_abs": {
        "label": "轮廓绝对目标",
        "type": "range",
        "min": -1.5,
        "max": 2.0,
        "step": 0.1,
        "unit": "EV",
        "show_if": {"path": "targets_ev.rim_mode", "equals": "absolute_ev"},
    },
    "camera_profile.model": {"label": "基准机型", "type": "text"},
    "camera_profile.min_shutter": {"label": "最慢快门", "type": "select", "options": [{"value": "1/160", "label": "1/160"}, {"value": "1/125", "label": "1/125"}, {"value": "1/100", "label": "1/100"}]},
    "camera_profile.max_sync_shutter": {"label": "最高同步快门", "type": "select", "options": [{"value": "1/160", "label": "1/160"}, {"value": "1/200", "label": "1/200"}, {"value": "1/250", "label": "1/250"}]},
    "camera_profile.default_aperture": {"label": "默认基准光圈", "type": "select_num", "options": [1.4, 1.8, 2.0, 2.2, 2.5, 2.8, 3.2, 3.5, 4.0]},
    "camera_profile.aperture_mode": {
        "label": "光圈策略",
        "type": "segmented",
        "options": [
            {"value": "lock_current", "label": "锁定当前"},
            {"value": "fixed_default", "label": "固定默认"},
        ],
    },
    "camera_profile.allowed_isos": {"label": "允许 ISO 列表", "type": "number_list"},
    "camera_profile.allowed_shutters": {"label": "允许快门(秒)", "type": "number_list"},
    "camera_profile.forbid_extended_iso": {"label": "禁用扩展 ISO 50", "type": "boolean"},
    "flash_step_rounding": {
        "label": "闪灯步进精度",
        "type": "segmented",
        "options": [
            {"value": 0.1, "label": "0.1 档"},
            {"value": 0.33, "label": "1/3 档"},
        ],
    },
    "flash_current_powers.key": {"label": "当前主光功率(可选)", "type": "power_select"},
    "flash_current_powers.fill": {"label": "当前填充功率(可选)", "type": "power_select"},
    "flash_current_powers.rim": {"label": "当前轮廓功率(可选)", "type": "power_select"},
}

_GROUP_LABELS = {
    "targets_ev": "目标 EV",
    "rim": "轮廓光模式",
    "camera_profile": "机身红线与光圈",
    "flash": "步进与当前灯功率",
    "extra": "扩展自定义字段",
}


def _infer_field(path: str, key: str, value: Any) -> dict[str, Any]:
    if path in _KNOWN_FIELD_META:
        return {"path": path, **_KNOWN_FIELD_META[path]}
    # 动态推断任意未知新增字段的类型
    label = key.replace("_", " ")
    if isinstance(value, bool):
        return {"path": path, "label": label, "type": "boolean"}
    if isinstance(value, (int, float)):
        return {"path": path, "label": label, "type": "number", "min": -10.0, "max": 1000.0, "step": 0.1 if isinstance(value, float) else 1, "unit": ""}
    if isinstance(value, str):
        return {"path": path, "label": label, "type": "text"}
    if isinstance(value, list) and all(isinstance(x, (int, float)) for x in value):
        return {"path": path, "label": label, "type": "number_list"}
    return {"path": path, "label": label, "type": "json"}


def build_preset_schema(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """根据预设 JSON 实际内容动态生成分组表单结构（含任何新增未知字段）。"""
    groups: dict[str, list[dict[str, Any]]] = {k: [] for k in _GROUP_LABELS}

    targets = raw.get("targets_ev", {})
    for k, v in targets.items():
        path = f"targets_ev.{k}"
        if k.startswith("rim_"):
            groups["rim"].append(_infer_field(path, k, v))
        else:
            groups["targets_ev"].append(_infer_field(path, k, v))

    cam = raw.get("camera_profile", {})
    for k, v in cam.items():
        if k == "bright_fallback_apertures":
            continue
        path = f"camera_profile.{k}"
        groups["camera_profile"].append(_infer_field(path, k, v))

    if "flash_step_rounding" in raw:
        groups["flash"].append(_infer_field("flash_step_rounding", "flash_step_rounding", raw["flash_step_rounding"]))
    powers = raw.get("flash_current_powers", {})
    if isinstance(powers, dict):
        for k, v in powers.items():
            groups["flash"].append(_infer_field(f"flash_current_powers.{k}", k, v))

    # 扫描顶层未知扩展字段（排除元信息字段）
    reserved_top = {
        "preset_name", "display_name", "description", "camera_profile",
        "lighting_topology", "targets_ev", "flash_step_rounding", "flash_current_powers",
    }
    for k, v in raw.items():
        if k in reserved_top:
            continue
        if isinstance(v, dict):
            for sk, sv in v.items():
                groups["extra"].append(_infer_field(f"{k}.{sk}", f"{k}.{sk}", sv))
        else:
            groups["extra"].append(_infer_field(k, k, v))

    return [
        {"id": gid, "title": _GROUP_LABELS[gid], "fields": fields}
        for gid, fields in groups.items()
        if fields
    ]


class PresetManager:
    """管理 presets/ 目录下的外置 JSON 预设文件。"""

    def __init__(self, presets_dir: Path = PRESETS_DIR, defaults_dir: Path = DEFAULTS_DIR):
        self.presets_dir = Path(presets_dir)
        self.defaults_dir = Path(defaults_dir)
        self.presets_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_defaults()

    def _ensure_defaults(self) -> None:
        if not self.defaults_dir.exists():
            return
        for src in self.defaults_dir.glob("*.json"):
            dst = self.presets_dir / src.name
            if not dst.exists():
                shutil.copy2(src, dst)

    def _path_for(self, name: str) -> Path:
        clean = validate_preset_name(name)
        return self.presets_dir / f"{clean}.json"

    def _read_raw(self, name: str) -> dict[str, Any]:
        p = self._path_for(name)
        if not p.exists():
            raise FileNotFoundError(f"未找到预设: {name}")
        with p.open("r", encoding="utf-8") as f:
            return json.load(f)

    def list_presets(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        default_names = {p.stem for p in self.defaults_dir.glob("*.json")} if self.defaults_dir.exists() else set()
        for p in sorted(self.presets_dir.glob("*.json")):
            if p.name == "camera_calibrations.json":
                continue
            try:
                with p.open("r", encoding="utf-8") as f:
                    raw = json.load(f)
                items.append({
                    "preset_name": raw.get("preset_name", p.stem),
                    "display_name": raw.get("display_name") or p.stem,
                    "description": raw.get("description", ""),
                    "is_default": p.stem == DEFAULT_PRESET_NAME,
                    "is_builtin": p.stem in default_names,
                })
            except Exception:
                continue
        # 将默认预设排在首位
        items.sort(key=lambda x: (0 if x["is_default"] else 1, x["preset_name"]))
        return items

    def load_raw(self, name: str) -> dict[str, Any]:
        return self._read_raw(name)

    def load_config(self, name: str) -> PresetConfig:
        raw = self._read_raw(name)
        return PresetConfig.model_validate(raw)

    def load_with_schema(self, name: str) -> dict[str, Any]:
        raw = self._read_raw(name)
        return {
            "preset": raw,
            "schema": build_preset_schema(raw),
        }

    def save_preset(self, name: str, raw: dict[str, Any]) -> dict[str, Any]:
        clean = validate_preset_name(name)
        payload = dict(raw)
        payload["preset_name"] = clean
        # 使用 Pydantic 校验核心结构（保留全部 extra 未知字段）
        validated = PresetConfig.model_validate(payload)
        merged = validated.model_dump()
        # 防止 Pydantic dump 丢失嵌套 dict 中未声明字段：以 validated 为准（extra="allow" 会完整保留）
        out_path = self._path_for(clean)
        with out_path.open("w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2)
        return {"preset": merged, "schema": build_preset_schema(merged)}

    def delete_preset(self, name: str) -> None:
        clean = validate_preset_name(name)
        if clean == DEFAULT_PRESET_NAME:
            raise ValueError("不能删除默认主预设")
        p = self._path_for(clean)
        if not p.exists():
            raise FileNotFoundError(f"未找到预设: {clean}")
        p.unlink()

    def reset_defaults(self) -> list[dict[str, Any]]:
        if not self.defaults_dir.exists():
            raise FileNotFoundError("未找到出厂默认备份目录 _defaults")
        for src in self.defaults_dir.glob("*.json"):
            shutil.copy2(src, self.presets_dir / src.name)
        return self.list_presets()


def load_calibrations() -> dict[str, dict[str, Any]]:
    if not CALIBRATIONS_PATH.exists():
        return {"default": {"anchor_cwl": 0.16, "headroom_ev": 2.64}}
    with CALIBRATIONS_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_calibration(model_name: str, anchor_cwl: float, source: str) -> dict[str, Any]:
    import math

    data = load_calibrations()
    entry = {
        "anchor_cwl": round(float(anchor_cwl), 5),
        "headroom_ev": round(float(-math.log2(max(anchor_cwl, 1e-6))), 2),
        "source": source,
    }
    data[model_name.strip() or "default"] = entry
    with CALIBRATIONS_PATH.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return entry
