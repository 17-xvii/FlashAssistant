"""FastAPI 本地离线后端：预设热管理、双图求解、即时重算、单图诊断与物理沙盒。"""

from __future__ import annotations

import os
import socket
import uuid
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.config import (
    DEFAULT_PRESET_NAME,
    PROJECT_ROOT,
    PresetConfig,
    PresetManager,
    load_calibrations,
)
from src.radiometry import auto_order_pair, calibrate_from_gray_card, decode_bytes
from src.sandbox import list_scenarios, run_sandbox
from src.solver import ExifInfo, MeasurementInput, format_shutter, severity_of, solve
from src.version import APP_NAME, IS_USABLE, STAGE_LABEL, STAGE_NOTICE, __version__
from src.vision import (
    extract_pair_measurement,
    extract_single_measurement,
    resample_pair_manual,
    resample_single_manual,
)

app = FastAPI(title=APP_NAME, version=__version__)
preset_mgr = PresetManager()


def _detect_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

# 内存缓存最近的标量测光结果与少量解码图（供切预设即时重算 & 手动 4 区框定毫秒重采样）
_MEASUREMENT_CACHE: dict[str, dict[str, Any]] = {}
_CACHE_MAX = 20
_DECODED_MAX = 3


def _cache_put(mid: str, payload: dict[str, Any]) -> None:
    if len(_MEASUREMENT_CACHE) >= _CACHE_MAX:
        oldest = next(iter(_MEASUREMENT_CACHE))
        del _MEASUREMENT_CACHE[oldest]
    _MEASUREMENT_CACHE[mid] = payload
    # 只保留最近 _DECODED_MAX 组大图像对象，避免内存堆积
    decoded_keys = [k for k, v in _MEASUREMENT_CACHE.items() if "decoded_shot2" in v or "decoded_single" in v]
    while len(decoded_keys) > _DECODED_MAX:
        old_k = decoded_keys.pop(0)
        _MEASUREMENT_CACHE[old_k].pop("decoded_shot1", None)
        _MEASUREMENT_CACHE[old_k].pop("decoded_shot2", None)
        _MEASUREMENT_CACHE[old_k].pop("decoded_single", None)


def _meas_to_dict(meas: MeasurementInput) -> dict[str, Any]:
    return {
        "bg_amb": meas.bg_amb,
        "shadow_amb": meas.shadow_amb,
        "key_amb": meas.key_amb,
        "rim_amb": meas.rim_amb,
        "bg_tot": meas.bg_tot,
        "shadow_tot": meas.shadow_tot,
        "key_tot": meas.key_tot,
        "rim_tot": meas.rim_tot,
        "key_clipped_pct": meas.key_clipped_pct,
        "bg_clipped_pct": meas.bg_clipped_pct,
        "motion_shift_ratio": meas.motion_shift_ratio,
        "source_format": meas.source_format,
        "key_side": meas.key_side,
        "extra_warnings": meas.extra_warnings,
        "exif": {
            "iso": meas.exif.iso,
            "shutter": meas.exif.shutter,
            "aperture": meas.exif.aperture,
            "focal_length": meas.exif.focal_length,
            "model": meas.exif.model,
        },
        "exif_shot1": {
            "iso": meas.exif_shot1.iso,
            "shutter": meas.exif_shot1.shutter,
            "aperture": meas.exif_shot1.aperture,
            "focal_length": meas.exif_shot1.focal_length,
            "model": meas.exif_shot1.model,
        } if meas.exif_shot1 else None,
        "exif_shot2": {
            "iso": meas.exif_shot2.iso,
            "shutter": meas.exif_shot2.shutter,
            "aperture": meas.exif_shot2.aperture,
            "focal_length": meas.exif_shot2.focal_length,
            "model": meas.exif_shot2.model,
        } if meas.exif_shot2 else None,
    }


def _resolve_preset(preset_name: Optional[str], override: Optional[dict[str, Any]] = None) -> PresetConfig:
    if override is not None:
        return PresetConfig.model_validate(override)
    name = preset_name or DEFAULT_PRESET_NAME
    try:
        return preset_mgr.load_config(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ==================== 健康与标定 ====================
@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "offline": True,
        "app_name": APP_NAME,
        "version": __version__,
        "stage_label": STAGE_LABEL,
        "usable": IS_USABLE,
        "default_preset": DEFAULT_PRESET_NAME,
    }


@app.get("/api/server-info")
def server_info() -> dict[str, Any]:
    port = int(os.environ.get("FLASH_ASSISTANT_PORT", "8765"))
    lan_ip = _detect_lan_ip()
    return {
        "app_name": APP_NAME,
        "version": __version__,
        "stage_label": STAGE_LABEL,
        "stage_notice": STAGE_NOTICE,
        "usable": IS_USABLE,
        "port": port,
        "lan_url": f"http://{lan_ip}:{port}/",
    }


@app.get("/api/calibrations")
def get_calibrations() -> dict[str, Any]:
    return load_calibrations()


@app.post("/api/calibrate")
async def calibrate(file: UploadFile = File(...), model_name: str = Form("")) -> dict[str, Any]:
    data = await file.read()
    try:
        res = calibrate_from_gray_card(data, file.filename or "card.ARW", model_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "calibration": res}


# ==================== 外置热换预设 CRUD ====================
@app.get("/api/presets")
def api_list_presets() -> dict[str, Any]:
    return {"default": DEFAULT_PRESET_NAME, "presets": preset_mgr.list_presets()}


@app.get("/api/presets/{name}")
def api_get_preset(name: str) -> dict[str, Any]:
    try:
        return preset_mgr.load_with_schema(name)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class PresetSaveBody(BaseModel):
    preset: dict[str, Any]


@app.put("/api/presets/{name}")
def api_update_preset(name: str, body: PresetSaveBody) -> dict[str, Any]:
    try:
        return preset_mgr.save_preset(name, body.preset)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


class PresetCreateBody(BaseModel):
    preset_name: str
    preset: dict[str, Any]


@app.post("/api/presets")
def api_create_preset(body: PresetCreateBody) -> dict[str, Any]:
    try:
        return preset_mgr.save_preset(body.preset_name, body.preset)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/presets/{name}")
def api_delete_preset(name: str) -> dict[str, Any]:
    try:
        preset_mgr.delete_preset(name)
        return {"ok": True}
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/presets/reset")
def api_reset_presets() -> dict[str, Any]:
    return {"ok": True, "presets": preset_mgr.reset_defaults()}


@app.post("/api/presets/import")
def api_import_preset(body: PresetSaveBody) -> dict[str, Any]:
    raw = body.preset
    name = raw.get("preset_name", "")
    if not name:
        raise HTTPException(status_code=400, detail="导入 JSON 缺少 preset_name 字段")
    try:
        return preset_mgr.save_preset(name, raw)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/presets/{name}/export")
def api_export_preset(name: str) -> JSONResponse:
    try:
        raw = preset_mgr.load_raw(name)
        return JSONResponse(
            content=raw,
            headers={"Content-Disposition": f'attachment; filename="{name}.json"'},
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))


# ==================== 物理沙盒 ====================
@app.get("/api/sandbox")
def api_list_sandbox() -> dict[str, Any]:
    return {"scenarios": list_scenarios()}


class SandboxRunBody(BaseModel):
    preset_name: Optional[str] = None
    preset_override: Optional[dict[str, Any]] = None
    ignore_rim: bool = False


@app.post("/api/sandbox/{scenario_id}")
def api_run_sandbox(scenario_id: str, body: Optional[SandboxRunBody] = None) -> dict[str, Any]:
    preset = _resolve_preset(
        body.preset_name if body else None,
        body.preset_override if body else None,
    )
    ignore_rim = bool(body.ignore_rim) if body else False
    try:
        res = run_sandbox(scenario_id, preset, ignore_rim=ignore_rim)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=str(e))
    mid = f"sbx_{uuid.uuid4().hex[:10]}"
    _cache_put(mid, {
        "kind": "pair",
        "is_sandbox": True,
        "measurement": res["measurement"],
        "overlay_image": res["overlay_image"],
        "face_zoom_image": res["face_zoom_image"],
        "clean_preview_image": res.get("clean_preview_image", res["overlay_image"]),
        "rois": res.get("rois"),
        "shift_px": [0, 0],
    })
    res["measurement_id"] = mid
    res["mode"] = "sandbox"
    return res


# ==================== 双图测光解耦与即时重算 ====================
@app.post("/api/analyze")
async def api_analyze(
    file1: UploadFile = File(...),
    file2: UploadFile = File(...),
    preset_name: str = Form(DEFAULT_PRESET_NAME),
    swap: bool = Form(False),
    ignore_rim: bool = Form(False),
) -> dict[str, Any]:
    preset = _resolve_preset(preset_name)
    d1_bytes = await file1.read()
    d2_bytes = await file2.read()
    try:
        img_a = decode_bytes(d1_bytes, file1.filename or "shot1.ARW")
        img_b = decode_bytes(d2_bytes, file2.filename or "shot2.ARW")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"图像解码失败：{e}")

    shot1, shot2 = auto_order_pair(img_a, img_b, swap=swap)
    meas, overlay_url, zoom_url, extra = extract_pair_measurement(shot1, shot2, rim_side=preset.targets_ev.rim_side)
    res = solve(meas, preset, ignore_rim=ignore_rim)

    mid = f"pair_{uuid.uuid4().hex[:10]}"
    _cache_put(mid, {
        "kind": "pair",
        "is_sandbox": False,
        "measurement": _meas_to_dict(meas),
        "decoded_shot1": shot1,
        "decoded_shot2": shot2,
        "shift_px": extra["shift_px"],
        "overlay_image": overlay_url,
        "face_zoom_image": zoom_url,
        "clean_preview_image": extra["clean_preview_image"],
        "rois": extra["rois"],
    })

    res["measurement_id"] = mid
    res["mode"] = "pair"
    res["ambient_filename"] = shot1.filename
    res["flash_filename"] = shot2.filename
    res["overlay_image"] = overlay_url
    res["face_zoom_image"] = zoom_url
    res["clean_preview_image"] = extra["clean_preview_image"]
    res["rois"] = extra["rois"]
    return res


def _build_single_response(single_data: dict[str, Any], preset: PresetConfig) -> dict[str, Any]:
    """将单图诊断数据对比当前预设，生成统一的仪表盘结果格式（注明需双图解耦三灯）。"""
    tgt = preset.targets_ev
    bg_ev = single_data["bg_ev"]
    shd_ev = single_data["shadow_ev"]
    key_ev = single_data["key_ev"]
    rim_ev = single_data["rim_ev"]
    fc = single_data["face_contrast"]

    warnings = list(single_data.get("warnings", []))
    warnings.append({
        "code": "SINGLE_IMAGE_DIAGNOSTIC",
        "level": "info",
        "title": "单图诊断模式",
        "message": "仅输入 1 张原图，无法物理剥离环境光与三盏灯占比。以下展示实测 EV 与预设偏差；要精确算出各灯调档请使用原地两连拍。",
    })
    if single_data["key_clipped_pct"] > 5.0:
        warnings.append({
            "code": "KEY_CLIPPED_OVEREXPOSED",
            "level": "bad",
            "title": "亮脸高光截断",
            "message": f"亮脸颊 {single_data['key_clipped_pct']:.1f}% 像素触及饱和，请降低主光 1.0 档。",
        })
    if bg_ev < tgt.background_target - 2.67:
        warnings.append({
            "code": "VENUE_TOO_DARK_REDLINE_HIT",
            "level": "bad",
            "title": "场馆背景过暗",
            "message": f"背景实测 {bg_ev:+.2f} EV（距离目标 {tgt.background_target:+.1f} EV 差 {tgt.background_target - bg_ev:.1f} EV），超出红线调节范围，建议换更亮背景或别仰拍黑顶。",
        })

    # 粗略参考动作卡片（偏差从大到小）
    def make_ref(lid: str, label: str, diff: float) -> dict[str, Any]:
        # diff = target - measured
        sev, sev_lbl = severity_of(diff)
        is_keep = abs(diff) < 0.15
        return {
            "id": lid,
            "kind": "hint",
            "label": label,
            "display": "接近目标" if is_keep else f"{diff:+.1f} EV",
            "sub": "仅基于单图偏差，精确调灯需两连拍" if not is_keep else "",
            "delta_ev": 0.0 if is_keep else round(diff, 2),
            "sort_weight": 0.0 if is_keep else abs(diff),
            "severity": sev,
            "severity_label": sev_lbl,
            "power_hint": "",
            "is_keep": is_keep,
        }

    actions = [
        make_ref("bg", "背景亮度差", tgt.background_target - bg_ev),
        make_ref("key", "亮颊亮度差", tgt.face_key_target - key_ev),
        make_ref("shadow", "暗颊亮度差", tgt.face_shadow_target - shd_ev),
    ]
    actions.sort(key=lambda a: a["sort_weight"], reverse=True)
    for idx, a in enumerate(actions, start=1):
        a["order"] = idx

    ex = single_data["exif"]
    has_bad = any(w["level"] == "bad" for w in warnings)
    return {
        "status": "bad" if has_bad else "warn",
        "blocked": False,
        "error_code": None,
        "summary": "单图测光完成",
        "subtitle": f"实测光比 {fc:.2f} EV（预设目标 {tgt.face_contrast_ratio:.1f} EV）",
        "warnings": warnings,
        "preset_name": preset.preset_name,
        "preset_display_name": preset.display_name or preset.preset_name,
        "camera_model": ex["model"],
        "source_format": single_data["source_format"],
        "exif_current": {
            "iso": ex["iso"],
            "shutter": format_shutter(ex["shutter"]),
            "aperture": ex["aperture"],
            "focal_length": ex["focal_length"],
        },
        "exif_target": None,
        "measured": {
            "bg_ev": bg_ev,
            "bg_target": round(tgt.background_target, 2),
            "bg_diff": round(bg_ev - tgt.background_target, 2),
            "shadow_ev": shd_ev,
            "shadow_target": round(tgt.face_shadow_target, 2),
            "shadow_diff": round(shd_ev - tgt.face_shadow_target, 2),
            "key_ev": key_ev,
            "key_target": round(tgt.face_key_target, 2),
            "key_diff": round(key_ev - tgt.face_key_target, 2),
            "rim_ev": rim_ev,
            "rim_lift_ev": round(rim_ev - bg_ev, 2),
            "rim_mode": "absolute_ev",
            "rim_target": round(tgt.rim_target_abs, 2),
            "rim_diff": round(rim_ev - tgt.rim_target_abs, 2),
            "face_contrast": fc,
            "target_contrast": round(tgt.face_contrast_ratio, 2),
            "bg_spill_ev": 0.0,
            "key_side": single_data["key_side"],
        },
        "actions": actions,
        "expected": {
            "bg_ev": bg_ev,
            "shadow_ev": shd_ev,
            "key_ev": key_ev,
            "face_contrast": fc,
            "rim_ev": rim_ev,
            "all_good": False,
        },
        "mode": "single",
    }


@app.post("/api/analyze-single")
async def api_analyze_single(
    file: UploadFile = File(...),
    preset_name: str = Form(DEFAULT_PRESET_NAME),
) -> dict[str, Any]:
    preset = _resolve_preset(preset_name)
    data = await file.read()
    try:
        img = decode_bytes(data, file.filename or "single.ARW")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"图像解码失败：{e}")
    single_data, overlay_url, zoom_url, extra = extract_single_measurement(img, rim_side=preset.targets_ev.rim_side)
    res = _build_single_response(single_data, preset)
    mid = f"sgl_{uuid.uuid4().hex[:10]}"
    _cache_put(mid, {
        "kind": "single",
        "is_sandbox": False,
        "single_data": single_data,
        "decoded_single": img,
        "overlay_image": overlay_url,
        "face_zoom_image": zoom_url,
        "clean_preview_image": extra["clean_preview_image"],
        "rois": extra["rois"],
    })
    res["measurement_id"] = mid
    res["filename"] = img.filename
    res["overlay_image"] = overlay_url
    res["face_zoom_image"] = zoom_url
    res["clean_preview_image"] = extra["clean_preview_image"]
    res["rois"] = extra["rois"]
    return res


class RecalculateBody(BaseModel):
    measurement_id: str
    preset_name: Optional[str] = None
    preset_override: Optional[dict[str, Any]] = None
    ignore_rim: bool = False


def _measurement_from_dict(m: dict[str, Any]) -> MeasurementInput:
    return MeasurementInput(
        bg_amb=m["bg_amb"],
        shadow_amb=m["shadow_amb"],
        key_amb=m["key_amb"],
        rim_amb=m["rim_amb"],
        bg_tot=m["bg_tot"],
        shadow_tot=m["shadow_tot"],
        key_tot=m["key_tot"],
        rim_tot=m["rim_tot"],
        exif=ExifInfo(**m["exif"]),
        exif_shot1=ExifInfo(**m["exif_shot1"]) if m.get("exif_shot1") else None,
        exif_shot2=ExifInfo(**m["exif_shot2"]) if m.get("exif_shot2") else None,
        key_clipped_pct=m.get("key_clipped_pct", 0.0),
        bg_clipped_pct=m.get("bg_clipped_pct", 0.0),
        motion_shift_ratio=m.get("motion_shift_ratio", 0.0),
        source_format=m.get("source_format", "RAW"),
        key_side=m.get("key_side", "left"),
        extra_warnings=m.get("extra_warnings", []),
    )


@app.post("/api/recalculate")
def api_recalculate(body: RecalculateBody) -> dict[str, Any]:
    """切换预设、修改滑杆或开关暂忽略轮廓光后，毫秒级重跑求解器。"""
    cached = _MEASUREMENT_CACHE.get(body.measurement_id)
    if not cached:
        raise HTTPException(status_code=404, detail="测光缓存已失效，请重新导入照片")
    preset = _resolve_preset(body.preset_name, body.preset_override)
    if cached["kind"] == "single":
        res = _build_single_response(cached["single_data"], preset)
    else:
        meas = _measurement_from_dict(cached["measurement"])
        res = solve(meas, preset, ignore_rim=body.ignore_rim)
        res["mode"] = "sandbox" if cached.get("is_sandbox") else "pair"
    res["measurement_id"] = body.measurement_id
    res["overlay_image"] = cached["overlay_image"]
    res["face_zoom_image"] = cached["face_zoom_image"]
    res["clean_preview_image"] = cached.get("clean_preview_image", cached["overlay_image"])
    res["rois"] = cached.get("rois")
    return res


class ManualRoiBody(BaseModel):
    measurement_id: str
    rois: dict[str, dict[str, float]]
    preset_name: Optional[str] = None
    preset_override: Optional[dict[str, Any]] = None
    ignore_rim: bool = False


@app.post("/api/recalculate-manual-roi")
def api_recalculate_manual_roi(body: ManualRoiBody) -> dict[str, Any]:
    """按用户手动框定的 4 个归一化圆形 ROI 从内存缓存线性图像毫秒重采样并重算。"""
    cached = _MEASUREMENT_CACHE.get(body.measurement_id)
    if not cached:
        raise HTTPException(status_code=404, detail="测光缓存已失效，请重新导入照片")
    preset = _resolve_preset(body.preset_name, body.preset_override)

    if cached.get("is_sandbox"):
        meas = _measurement_from_dict(cached["measurement"])
        res = solve(meas, preset, ignore_rim=body.ignore_rim)
        res["warnings"].append({
            "code": "MANUAL_ROI_SANDBOX_DEMO",
            "level": "info",
            "title": "沙盒演示模式",
            "message": "已记录你的手动框定位置；导入真实 RAW 照片时将按 16-bit 线性像素精确重采样。",
        })
        cached["rois"] = body.rois
        res["mode"] = "sandbox"
    elif cached["kind"] == "single":
        img = cached.get("decoded_single")
        if img is None:
            raise HTTPException(status_code=400, detail="原始解码缓存已回收，请重新选图")
        s_data, ov_url, zoom_url = resample_single_manual(img, body.rois, key_side=cached["single_data"].get("key_side", "left"))
        cached["single_data"] = s_data
        cached["overlay_image"] = ov_url
        cached["face_zoom_image"] = zoom_url
        cached["rois"] = body.rois
        res = _build_single_response(s_data, preset)
    else:
        s1 = cached.get("decoded_shot1")
        s2 = cached.get("decoded_shot2")
        if s1 is None or s2 is None:
            raise HTTPException(status_code=400, detail="原始解码缓存已回收，请重新导入两连拍")
        old_m = cached["measurement"]
        meas, ov_url, zoom_url = resample_pair_manual(
            s1, s2, body.rois,
            shift_px=tuple(cached.get("shift_px", [0, 0])),
            key_side=old_m.get("key_side", "left"),
            motion_shift_ratio=old_m.get("motion_shift_ratio", 0.0),
        )
        cached["measurement"] = _meas_to_dict(meas)
        cached["overlay_image"] = ov_url
        cached["face_zoom_image"] = zoom_url
        cached["rois"] = body.rois
        res = solve(meas, preset, ignore_rim=body.ignore_rim)
        res["mode"] = "pair"

    res["measurement_id"] = body.measurement_id
    res["overlay_image"] = cached["overlay_image"]
    res["face_zoom_image"] = cached["face_zoom_image"]
    res["clean_preview_image"] = cached.get("clean_preview_image", cached["overlay_image"])
    res["rois"] = cached.get("rois")
    return res


# ==================== 静态前端挂载 ====================
WEB_DIR = PROJECT_ROOT / "web"
if WEB_DIR.exists():
    app.mount("/", StaticFiles(directory=str(WEB_DIR), html=True), name="web")
