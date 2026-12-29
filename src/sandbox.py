"""内置 6 个物理沙盒体验场景：无实拍图也能验证求解器与 UI 警告条。"""

from __future__ import annotations

import base64
from typing import Any

import cv2
import numpy as np

from src.config import PresetConfig
from src.solver import ExifInfo, MeasurementInput, solve, to_intensity

SANDBOX_SCENARIOS: dict[str, dict[str, Any]] = {
    "dark_venue": {
        "id": "dark_venue",
        "title": "暗馆黑顶（触及红线）",
        "desc": "模拟 DSC03484 暗馆场景：背景极暗，拉满 ISO 400 + 1/100s 仍不足。",
        "meas": {
            "bg_amb": to_intensity(-4.5),
            "shadow_amb": to_intensity(-3.8),
            "key_amb": to_intensity(-3.6),
            "rim_amb": to_intensity(-3.7),
            "bg_tot": to_intensity(-4.45),
            "shadow_tot": to_intensity(-2.2),
            "key_tot": to_intensity(-1.6),
            "rim_tot": to_intensity(-1.6),
            "exif": {"iso": 100, "shutter": 0.00625, "aperture": 1.8, "focal_length": 35, "model": "Sony ILCE-7C"},
            "key_clipped_pct": 0.0,
            "motion_shift_ratio": 0.006,
        },
    },
    "normal_corridor": {
        "id": "normal_corridor",
        "title": "常规亮通道（一步到位）",
        "desc": "中度亮度场馆，机身升 ISO 200 + 1/125s 即可追平背景并精确反算三灯。",
        "meas": {
            "bg_amb": to_intensity(-2.0),
            "shadow_amb": to_intensity(-2.2),
            "key_amb": to_intensity(-2.0),
            "rim_amb": to_intensity(-2.1),
            "bg_tot": to_intensity(-1.95),
            "shadow_tot": to_intensity(-1.0),
            "key_tot": to_intensity(0.1),
            "rim_tot": to_intensity(-1.1),
            "exif": {"iso": 100, "shutter": 0.00625, "aperture": 1.8, "focal_length": 50, "model": "Sony ILCE-7C"},
            "key_clipped_pct": 0.0,
            "motion_shift_ratio": 0.004,
        },
    },
    "bright_atrium": {
        "id": "bright_atrium",
        "title": "高亮玻璃中庭（禁 ISO 50）",
        "desc": "ISO 100 + 1/160s 仍过亮，触发微收光圈与 ND 减光镜建议。",
        "meas": {
            "bg_amb": to_intensity(1.2),
            "shadow_amb": to_intensity(0.3),
            "key_amb": to_intensity(0.4),
            "rim_amb": to_intensity(0.5),
            "bg_tot": to_intensity(1.25),
            "shadow_tot": to_intensity(0.6),
            "key_tot": to_intensity(1.3),
            "rim_tot": to_intensity(1.1),
            "exif": {"iso": 100, "shutter": 0.00625, "aperture": 1.8, "focal_length": 35, "model": "Sony ILCE-7C"},
            "key_clipped_pct": 0.5,
            "motion_shift_ratio": 0.003,
        },
    },
    "key_overexposed": {
        "id": "key_overexposed",
        "title": "主光过曝撞顶",
        "desc": "亮脸颊 > 5% 像素截断，禁止输出主光精确档位，提示降 1 档重拍。",
        "meas": {
            "bg_amb": to_intensity(-1.2),
            "shadow_amb": to_intensity(-1.8),
            "key_amb": to_intensity(-1.5),
            "rim_amb": to_intensity(-1.6),
            "bg_tot": to_intensity(-1.15),
            "shadow_tot": to_intensity(-0.2),
            "key_tot": to_intensity(2.6),
            "rim_tot": to_intensity(-0.6),
            "exif": {"iso": 160, "shutter": 0.00625, "aperture": 1.8, "focal_length": 35, "model": "Sony ILCE-7C"},
            "key_clipped_pct": 14.2,
            "motion_shift_ratio": 0.005,
        },
    },
    "ambient_overfill": {
        "id": "ambient_overfill",
        "title": "强环境过填暗面",
        "desc": "场馆顶灯太亮已把暗面填满，提示关闭填充光并加黑旗负补光。",
        "meas": {
            "bg_amb": to_intensity(-0.9),
            "shadow_amb": to_intensity(0.45),
            "key_amb": to_intensity(0.5),
            "rim_amb": to_intensity(0.3),
            "bg_tot": to_intensity(-0.85),
            "shadow_tot": to_intensity(0.8),
            "key_tot": to_intensity(1.5),
            "rim_tot": to_intensity(1.0),
            "exif": {"iso": 100, "shutter": 0.00625, "aperture": 1.8, "focal_length": 50, "model": "Sony ILCE-7C"},
            "key_clipped_pct": 0.0,
            "motion_shift_ratio": 0.004,
        },
    },
    "weak_flash_and_shift": {
        "id": "weak_flash_and_shift",
        "title": "漏闪信号弱 + 人物位移",
        "desc": "轮廓灯疑似漏闪且两连拍位移过大，拦截除零盲算并报警。",
        "meas": {
            "bg_amb": to_intensity(-1.3),
            "shadow_amb": to_intensity(-1.5),
            "key_amb": to_intensity(-1.4),
            "rim_amb": to_intensity(-1.4),
            "bg_tot": to_intensity(-0.9),  # 顺带触发背景溢光
            "shadow_tot": to_intensity(-0.4),
            "key_tot": to_intensity(0.9),
            "rim_tot": to_intensity(-1.38),  # 几乎无增量 -> 漏闪
            "exif": {"iso": 200, "shutter": 0.00625, "aperture": 2.0, "focal_length": 35, "model": "Sony ILCE-7C"},
            "key_clipped_pct": 0.0,
            "motion_shift_ratio": 0.068,
        },
    },
}


def list_scenarios() -> list[dict[str, str]]:
    return [
        {"id": v["id"], "title": v["title"], "desc": v["desc"]}
        for v in SANDBOX_SCENARIOS.values()
    ]


def build_measurement(scenario_id: str) -> MeasurementInput:
    if scenario_id not in SANDBOX_SCENARIOS:
        raise KeyError(f"未知沙盒场景: {scenario_id}")
    m = SANDBOX_SCENARIOS[scenario_id]["meas"]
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
        key_clipped_pct=m["key_clipped_pct"],
        motion_shift_ratio=m["motion_shift_ratio"],
        source_format="SANDBOX",
        key_side="left",
    )


def _ev_to_gray(ev: float) -> int:
    lin = float(np.clip(0.18 * (2.0 ** ev), 0.0, 1.0))
    s = 12.92 * lin if lin <= 0.0031308 else 1.055 * (lin ** (1.0 / 2.4)) - 0.055
    return int(round(np.clip(s, 0.0, 1.0) * 255))


def default_sandbox_rois() -> dict[str, dict[str, float]]:
    return {
        "bg": {"x": 0.50, "y": 0.11, "r": 0.10},
        "key": {"x": 0.43, "y": 0.37, "r": 0.05},
        "shadow": {"x": 0.57, "y": 0.37, "r": 0.05},
        "rim": {"x": 0.72, "y": 0.30, "r": 0.055},
    }


def render_sandbox_clean(scenario_id: str) -> str:
    """生成无叠加框的沙盒示意底图供手动框定演示。"""
    m = SANDBOX_SCENARIOS[scenario_id]["meas"]
    w, h = 640, 820
    bg_g = _ev_to_gray(np.log2(max(m["bg_amb"], 1e-6)))
    img = np.full((h, w, 3), (bg_g, bg_g, bg_g), dtype=np.uint8)
    grid_col = (min(255, bg_g + 16), min(255, bg_g + 16), min(255, bg_g + 16))
    for y in range(60, h, 80):
        cv2.line(img, (0, y), (w, y), grid_col, 1)
    rim_g = _ev_to_gray(np.log2(max(m["rim_tot"], 1e-6)))
    body_g = _ev_to_gray(np.log2(max(m["shadow_tot"], 1e-6)))
    key_g = _ev_to_gray(np.log2(max(m["key_tot"], 1e-6)))
    cv2.ellipse(img, (320, 440), (165, 290), 0, 0, 360, (rim_g, rim_g, rim_g), -1)
    cv2.ellipse(img, (320, 560), (130, 190), 0, 0, 360, (max(0, body_g - 20), max(0, body_g - 20), max(0, body_g - 20)), -1)
    cv2.ellipse(img, (320, 300), (96, 122), 0, 90, 270, (key_g, key_g, key_g), -1)
    cv2.ellipse(img, (320, 300), (96, 122), 0, -90, 90, (body_g, body_g, body_g), -1)
    cv2.putText(img, "SANDBOX SCHEMATIC", (24, h - 22), cv2.FONT_HERSHEY_SIMPLEX, 0.56, (160, 165, 175), 1, cv2.LINE_AA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii") if ok else ""


def render_sandbox_preview(scenario_id: str) -> str:
    """生成轻量清晰的 4 区域示意叠加图（Data URL），对齐 UI 设计令牌配色。"""
    m = SANDBOX_SCENARIOS[scenario_id]["meas"]
    w, h = 640, 820
    bg_g = _ev_to_gray(np.log2(max(m["bg_amb"], 1e-6)))
    img = np.full((h, w, 3), (bg_g, bg_g, bg_g), dtype=np.uint8)

    # 简单网格线模拟场馆空间感
    grid_col = (min(255, bg_g + 16), min(255, bg_g + 16), min(255, bg_g + 16))
    for y in range(60, h, 80):
        cv2.line(img, (0, y), (w, y), grid_col, 1)

    # 身体暗面与头（仅右侧单边画品红轮廓弧线，与实际单边轮廓算法一致）
    rim_g = _ev_to_gray(np.log2(max(m["rim_tot"], 1e-6)))
    body_g = _ev_to_gray(np.log2(max(m["shadow_tot"], 1e-6)))
    cv2.ellipse(img, (320, 440), (165, 290), 0, 0, 360, (rim_g, rim_g, rim_g), -1)
    cv2.ellipse(img, (320, 560), (130, 190), 0, 0, 360, (max(0, body_g - 20), max(0, body_g - 20), max(0, body_g - 20)), -1)

    # 脸：左亮右暗
    key_g = _ev_to_gray(np.log2(max(m["key_tot"], 1e-6)))
    cv2.ellipse(img, (320, 300), (96, 122), 0, 90, 270, (key_g, key_g, key_g), -1)
    cv2.ellipse(img, (320, 300), (96, 122), 0, -90, 90, (body_g, body_g, body_g), -1)
    # 单边轮廓弧（仅背光右侧头肩缘：-82° ~ 10°）
    cv2.ellipse(img, (320, 440), (165, 290), 0, -82, 10, (255, 77, 255), 5)

    # 叠加 4 区标识（BG #00C8FF, Key #3DDC84, Shadow #FF8A3D, Rim #FF4DFF）
    cv2.rectangle(img, (24, 24), (w - 24, 130), (255, 200, 0), 2)
    cv2.putText(img, f"BG {np.log2(m['bg_amb']):+.2f} EV", (38, 66), cv2.FONT_HERSHEY_SIMPLEX, 0.72, (255, 200, 0), 2, cv2.LINE_AA)

    cv2.rectangle(img, (245, 265), (305, 345), (132, 220, 61), 2)
    cv2.putText(img, f"KEY {np.log2(m['key_tot']):+.2f}", (24, 310), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (132, 220, 61), 2, cv2.LINE_AA)

    cv2.rectangle(img, (335, 265), (395, 345), (61, 138, 255), 2)
    cv2.putText(img, f"SHD {np.log2(m['shadow_tot']):+.2f}", (492, 310), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (61, 138, 255), 2, cv2.LINE_AA)

    cv2.putText(img, f"RIM {np.log2(m['rim_tot']):+.2f} EV", (442, 205), cv2.FONT_HERSHEY_SIMPLEX, 0.60, (255, 77, 255), 2, cv2.LINE_AA)
    cv2.putText(img, "SANDBOX SCHEMATIC PREVIEW", (24, h - 22), cv2.FONT_HERSHEY_SIMPLEX, 0.56, (160, 165, 175), 1, cv2.LINE_AA)

    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii") if ok else ""


def run_sandbox(scenario_id: str, preset: PresetConfig, ignore_rim: bool = False) -> dict[str, Any]:
    meas = build_measurement(scenario_id)
    res = solve(meas, preset, ignore_rim=ignore_rim)
    preview = render_sandbox_preview(scenario_id)
    clean_prev = render_sandbox_clean(scenario_id)
    rois = default_sandbox_rois()
    res["scenario_id"] = scenario_id
    res["scenario_title"] = SANDBOX_SCENARIOS[scenario_id]["title"]
    res["overlay_image"] = preview
    res["face_zoom_image"] = preview
    res["clean_preview_image"] = clean_prev
    res["rois"] = rois
    res["measurement"] = {
        "bg_amb": meas.bg_amb,
        "shadow_amb": meas.shadow_amb,
        "key_amb": meas.key_amb,
        "rim_amb": meas.rim_amb,
        "bg_tot": meas.bg_tot,
        "shadow_tot": meas.shadow_tot,
        "key_tot": meas.key_tot,
        "rim_tot": meas.rim_tot,
        "key_clipped_pct": meas.key_clipped_pct,
        "motion_shift_ratio": meas.motion_shift_ratio,
        "source_format": meas.source_format,
        "key_side": meas.key_side,
        "exif": {
            "iso": meas.exif.iso,
            "shutter": meas.exif.shutter,
            "aperture": meas.exif.aperture,
            "focal_length": meas.exif.focal_length,
            "model": meas.exif.model,
        },
    }
    return res
