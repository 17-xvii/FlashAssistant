"""物理求解器闭环精度、7 类异常矩阵、轮廓双模式与 FastAPI 预设热管理测试。"""

from __future__ import annotations

import math

import pytest
from fastapi.testclient import TestClient

from src.app import app
from src.config import PresetConfig, PresetManager, build_preset_schema
from src.sandbox import SANDBOX_SCENARIOS, run_sandbox
from src.solver import (
    ExifInfo,
    MeasurementInput,
    format_power_hint,
    solve,
    to_ev,
    to_intensity,
)


def _make_preset(**overrides) -> PresetConfig:
    pm = PresetManager()
    raw = pm.load_raw("vision_log_input_v1")
    for k, v in overrides.items():
        if k == "targets_ev":
            raw["targets_ev"].update(v)
        elif k == "camera_profile":
            raw["camera_profile"].update(v)
        else:
            raw[k] = v
    return PresetConfig.model_validate(raw)


def test_closed_loop_compound_iso_shutter_and_ratio():
    """复合场景：原背景偏暗需升 ISO + 慢快门，原光比不准，回代误差必须 <= 0.05 EV。"""
    preset = _make_preset(
        targets_ev={
            "background_target": -0.8,
            "face_shadow_target": 0.0,
            "face_key_target": 1.4,
            "face_contrast_ratio": 1.4,
            "rim_mode": "relative_lift",
            "rim_lift_target_ev": 1.1,
            "rim_ceiling_ev": 1.2,
        },
        flash_step_rounding=0.01,  # 精确检验物理数学闭环
    )
    # 初始：ISO 100, 1/160, f/1.8；背景 -2.1 EV（需 +1.3 EV -> ISO 200 + 1/125 = +1.35 EV）
    bg_amb = to_intensity(-2.1)
    shd_amb = to_intensity(-2.3)
    key_amb = to_intensity(-2.2)
    rim_amb = to_intensity(-2.2)
    i_fill = to_intensity(-0.7)
    i_key = to_intensity(0.2)
    i_rim = to_intensity(-1.3)

    meas = MeasurementInput(
        bg_amb=bg_amb,
        shadow_amb=shd_amb,
        key_amb=key_amb,
        rim_amb=rim_amb,
        bg_tot=bg_amb,
        shadow_tot=shd_amb + i_fill,
        key_tot=key_amb + i_fill + i_key,
        rim_tot=rim_amb + i_rim,
        exif=ExifInfo(iso=100, shutter=1 / 160, aperture=1.8, focal_length=35),
    )
    res = solve(meas, preset)
    assert not res["blocked"]
    exp = res["expected"]
    assert abs(exp["shadow_ev"] - 0.0) <= 0.05
    assert abs(exp["key_ev"] - 1.4) <= 0.05
    assert abs(exp["face_contrast"] - 1.4) <= 0.05
    # 机身绝对未突破红线
    assert res["exif_target"]["iso"] <= 400
    assert res["exif_target"]["iso"] >= 100
    # 机身必须排第 1
    assert res["actions"][0]["id"] == "camera"
    assert res["actions"][0]["order"] == 1


def test_aperture_lock_current_respects_f28():
    """光圈 lock_current 策略：实拍 f/2.8 时保持 f/2.8 不强行切回 f/1.8。"""
    preset = _make_preset()
    meas = MeasurementInput(
        bg_amb=to_intensity(-1.5),
        shadow_amb=to_intensity(-1.8),
        key_amb=to_intensity(-1.7),
        rim_amb=to_intensity(-1.8),
        bg_tot=to_intensity(-1.5),
        shadow_tot=to_intensity(-0.5),
        key_tot=to_intensity(0.6),
        rim_tot=to_intensity(-0.8),
        exif=ExifInfo(iso=100, shutter=1 / 160, aperture=2.8, focal_length=50),
    )
    res = solve(meas, preset)
    assert res["exif_target"]["aperture"] == 2.8


def test_rim_relative_lift_albedo_invariance_and_ceiling():
    """轮廓光 relative_lift：黑发与浅发得到相同提亮档位，白发触及天花板被钳位。"""
    preset = _make_preset(
        targets_ev={
            "background_target": -0.8,
            "rim_mode": "relative_lift",
            "rim_lift_target_ev": 1.1,
            "rim_ceiling_ev": 1.2,
        },
        flash_step_rounding=0.01,
    )
    # 相同光源配比，仅材质反照率差 2 EV（黑发 -3.0 vs 中棕 -1.0）
    def make_rim_case(albedo_ev: float):
        rim_a = to_intensity(albedo_ev)
        rim_f = rim_a * 1.0  # 当前轮廓灯仅提亮 1 档（2x），距目标 +1.1 EV 还差一点
        return MeasurementInput(
            bg_amb=to_intensity(-0.8),
            shadow_amb=to_intensity(-1.0),
            key_amb=to_intensity(-1.0),
            rim_amb=rim_a,
            bg_tot=to_intensity(-0.8),
            shadow_tot=to_intensity(0.0),
            key_tot=to_intensity(1.4),
            rim_tot=rim_a + rim_f,
            exif=ExifInfo(iso=200, shutter=1 / 160, aperture=1.8, focal_length=35),
        )

    r_black = solve(make_rim_case(-3.0), preset)
    r_brown = solve(make_rim_case(-1.0), preset)
    d_black = next(a for a in r_black["actions"] if a["id"] == "rim")["delta_ev"]
    d_brown = next(a for a in r_brown["actions"] if a["id"] == "rim")["delta_ev"]
    assert abs(d_black - d_brown) <= 0.02

    # 极浅白发（环境已 +0.6 EV，+1.1 = +1.7 > 天花板 +1.2）必须触发钳位保护
    r_white = solve(make_rim_case(0.6), preset)
    codes = {w["code"] for w in r_white["warnings"]}
    assert "RIM_CEILING_CLAMPED" in codes
    assert r_white["expected"]["rim_ev"] <= 1.25


def test_all_seven_edge_exceptions():
    preset = _make_preset()
    base_exif = ExifInfo(iso=100, shutter=1 / 160, aperture=1.8, focal_length=35)

    # 1. EXIF_MISMATCH
    m1 = MeasurementInput(
        bg_amb=0.5, shadow_amb=0.4, key_amb=0.4, rim_amb=0.4,
        bg_tot=0.5, shadow_tot=1.0, key_tot=2.0, rim_tot=0.9,
        exif=base_exif,
        exif_shot1=base_exif,
        exif_shot2=ExifInfo(iso=200, shutter=1 / 160, aperture=1.8, focal_length=35),
    )
    r1 = solve(m1, preset)
    assert r1["blocked"] is True
    assert r1["error_code"] == "EXIF_MISMATCH"

    # 2. KEY_CLIPPED_OVEREXPOSED
    r2 = run_sandbox("key_overexposed", preset)
    assert "KEY_CLIPPED_OVEREXPOSED" in {w["code"] for w in r2["warnings"]}
    key_act = next(a for a in r2["actions"] if a["id"] == "key")
    assert "降" in key_act["display"]

    # 3. AMBIENT_OVERFILLS_SHADOW
    r3 = run_sandbox("ambient_overfill", preset)
    assert "AMBIENT_OVERFILLS_SHADOW" in {w["code"] for w in r3["warnings"]}
    fill_act = next(a for a in r3["actions"] if a["id"] == "fill")
    assert "关闭" in fill_act["display"]

    # 4. FLASH_SIGNAL_TOO_WEAK + EXCESSIVE_MOTION_SHIFT + FLASH_SPILL_ON_BACKGROUND
    r4 = run_sandbox("weak_flash_and_shift", preset)
    codes4 = {w["code"] for w in r4["warnings"]}
    assert "FLASH_SIGNAL_TOO_WEAK" in codes4
    assert "EXCESSIVE_MOTION_SHIFT" in codes4
    assert "FLASH_SPILL_ON_BACKGROUND" in codes4

    # 5. VENUE_TOO_DARK_REDLINE_HIT
    r5 = run_sandbox("dark_venue", preset)
    assert "VENUE_TOO_DARK_REDLINE_HIT" in {w["code"] for w in r5["warnings"]}
    assert r5["exif_target"]["iso"] == 400
    assert r5["exif_target"]["shutter"] == "1/100"

    # 6. VENUE_TOO_BRIGHT_REDLINE_HIT (禁 ISO 50)
    r6 = run_sandbox("bright_atrium", preset)
    assert "VENUE_TOO_BRIGHT_REDLINE_HIT" in {w["code"] for w in r6["warnings"]}
    assert r6["exif_target"]["iso"] >= 100


def test_power_hint_formatting():
    assert format_power_hint("1/16", 1.0) == "1/16 → 1/8"
    assert format_power_hint("1/16", 0.7) == "1/16 → 1/8 -0.3"
    assert format_power_hint("", 0.7) == ""


def test_dynamic_preset_schema_and_api_recalculate():
    # JSON 中新增未知字段后，schema 必须自动出现
    pm = PresetManager()
    raw = pm.load_raw("vision_log_input_v1")
    raw["targets_ev"]["custom_hair_bonus"] = 0.35
    schema = build_preset_schema(raw)
    all_paths = {f["path"] for g in schema for f in g["fields"]}
    assert "targets_ev.custom_hair_bonus" in all_paths

    client = TestClient(app)
    assert client.get("/api/health").status_code == 200
    plist = client.get("/api/presets").json()["presets"]
    assert any(p["preset_name"] == "vision_log_input_v1" for p in plist)

    # 所有 6 个沙盒场景必须正常返回
    for sid in SANDBOX_SCENARIOS:
        sr = client.post(f"/api/sandbox/{sid}", json={"preset_name": "vision_log_input_v1"})
        assert sr.status_code == 200
        body = sr.json()
        assert "measurement_id" in body

    # 切换预设后毫秒级重算，目标值立刻变化
    r_vl = client.post("/api/sandbox/normal_corridor", json={"preset_name": "vision_log_input_v1"}).json()
    mid = r_vl["measurement_id"]
    r_ba = client.post("/api/recalculate", json={"measurement_id": mid, "preset_name": "bright_airy_3light_v1"}).json()
    assert r_vl["measured"]["bg_target"] == -0.8
    assert r_ba["measured"]["bg_target"] == -0.3
    assert r_ba["measured"]["rim_mode"] == "absolute_ev"

    # 测试自定义预设新建 -> 读取 -> 删除
    temp_name = "pytest_temp_preset"
    create_res = client.post("/api/presets", json={"preset_name": temp_name, "preset": raw})
    assert create_res.status_code == 200
    got = client.get(f"/api/presets/{temp_name}").json()
    assert got["preset"]["targets_ev"]["custom_hair_bonus"] == 0.35
    assert client.delete(f"/api/presets/{temp_name}").status_code == 200


def test_version_and_server_info():
    """校验版本号单一真源与 /api/health、/api/server-info 一致性。"""
    from src.version import APP_NAME, IS_USABLE, __version__

    client = TestClient(app)
    h = client.get("/api/health").json()
    assert h["app_name"] == APP_NAME == "FlashAssistant"
    assert h["version"] == __version__ == "1.2.0"
    assert h["usable"] is IS_USABLE is False

    info = client.get("/api/server-info").json()
    assert info["app_name"] == "FlashAssistant"
    assert info["version"] == "1.2.0"
    assert info["usable"] is False
    assert "lan_url" in info and info["lan_url"].startswith("http://")


def test_same_as_key_rim_side_and_ignore_rim():
    """验证 same_as_key 轮廓方向解析、ignore_rim 隐藏轮廓报警与清单、等价距离提示生成。"""
    from src.solver import format_distance_hint
    from src.vision import _resolve_rim_target_side

    assert _resolve_rim_target_side("left", "right", "same_as_key") == "left"
    assert _resolve_rim_target_side("right", "left", "same_as_key") == "right"
    assert _resolve_rim_target_side("left", "right", "auto_opposite") == "right"

    hint_up = format_distance_hint(1.0)
    hint_dn = format_distance_hint(-1.0)
    assert "0.71" in hint_up and "拉近" in hint_up
    assert "1.41" in hint_dn and "退远" in hint_dn
    assert format_distance_hint(0.1) == ""

    # 轮廓漏闪场景在 ignore_rim=True 时不得报 FLASH_SIGNAL_TOO_WEAK 且清单不含 rim
    mgr = PresetManager()
    preset = mgr.load_config("low_key_long_scale_v1")
    meas = MeasurementInput(
        bg_amb=to_intensity(-1.6),
        shadow_amb=to_intensity(-1.6),
        key_amb=to_intensity(-1.6),
        rim_amb=to_intensity(-1.6),
        bg_tot=to_intensity(-1.58),
        shadow_tot=to_intensity(-0.2),
        key_tot=to_intensity(1.2),
        rim_tot=to_intensity(-1.59),  # 几乎无轮廓光增量
        exif=ExifInfo(iso=100, shutter=0.00625, aperture=2.0, focal_length=35),
    )
    res_with_rim = solve(meas, preset, ignore_rim=False)
    assert any(w["code"] == "FLASH_SIGNAL_TOO_WEAK" for w in res_with_rim["warnings"])
    assert any(a["id"] == "rim" for a in res_with_rim["actions"])

    res_ignored = solve(meas, preset, ignore_rim=True)
    assert not any(w["code"] == "FLASH_SIGNAL_TOO_WEAK" for w in res_ignored["warnings"])
    assert not any(a["id"] == "rim" for a in res_ignored["actions"])
    assert res_ignored["measured"]["rim_ignored"] is True
    assert res_ignored["status"] == "ok"


def test_pair_motion_shift_alignment():
    """合成含 2.5% 水平平移（25px）与 1% 细轮廓环带的双图，验证位移对齐不掉进黑背景。"""
    import numpy as np
    from src.vision import _shift_mask

    h, w = 800, 1000
    dx, dy = 25, 0  # 2.5% 手持横晃
    # 在 Shot 2 构造宽仅 10px（1%）的竖直细轮廓条 x=600..610
    rim_mask2 = np.zeros((h, w), dtype=bool)
    rim_mask2[200:500, 600:610] = True
    # Shot 1 人物实际向右平移了 +25px，细轮廓真实位置在 x=625..635，原背景为极暗 0.05，发丝为 0.60
    y1 = np.full((h, w), 0.05, dtype=np.float32)
    y1[200:500, 625:635] = 0.60

    unaligned_med = float(np.median(y1[rim_mask2]))
    aligned_mask1 = _shift_mask(rim_mask2, dx, dy)
    aligned_med = float(np.median(y1[aligned_mask1]))

    import math
    assert abs(math.log2(unaligned_med / 0.60)) > 3.0  # 不对齐会严重掉进黑背景！
    assert abs(math.log2(aligned_med / 0.60)) < 0.05  # 平移对齐后误差 < 0.05 EV


def test_cheek_hair_and_specular_rejection():
    """合成脸颊内混入 35% 纯黑假发刘海与 8% 极亮鼻翼油光，验证纯皮肤净化误差 <= 0.12 EV。"""
    import math
    import numpy as np
    from src.vision import _sample_clean_skin

    h, w = 100, 100
    true_skin_y = 1.0  # 0.0 EV
    # 温暖肤色 BGR=(150, 175, 220)
    bgr = np.full((h, w, 3), (150, 175, 220), dtype=np.uint8)
    y_arr = np.full((h, w), true_skin_y, dtype=np.float32)
    mask = np.ones((h, w), dtype=bool)

    # 35% 黑色假发刘海
    bgr[:35, :, :] = (12, 12, 14)
    y_arr[:35, :] = 0.04
    # 8% 极亮油光点
    bgr[92:, :, :] = (252, 252, 252)
    y_arr[92:, :] = 6.5

    raw_med = float(np.median(y_arr[mask]))
    clean_y = _sample_clean_skin(y_arr, bgr, mask)
    err_ev = abs(math.log2(clean_y / true_skin_y))
    assert err_ev < 0.12, f"clean skin err too large: {err_ev:.3f} EV (raw={raw_med:.3f}, clean={clean_y:.3f})"


def test_rim_inset_blocks_background_flare():
    """合成轮廓外缘紧贴 10× 强背景冲光灯珠的图像，验证两步内缩 + 增量采样不被冲光带飞。"""
    import math
    import numpy as np
    from src.vision import _build_rim_mask, _sample_rim_pair_robust

    h, w = 400, 400
    fg = np.zeros((h, w), dtype=np.float32)
    # 人物在 x=120..280, y=60..360
    fg[60:360, 120:280] = 1.0
    face_bbox = (160, 90, 240, 170)

    # 若不内缩，外缘 x=278..280 沾到极亮背景冲光 8.0
    y1 = np.full((h, w), 0.30, dtype=np.float32)
    y2 = np.full((h, w), 0.30, dtype=np.float32)
    clip1 = np.zeros((h, w), dtype=np.uint8).astype(bool)
    # 背景冲光渗入外缘 1px（且两图一样亮，delta=0）
    y1[60:360, 279:281] = 8.0
    y2[60:360, 279:281] = 8.0
    clip1[60:360, 279:281] = True
    # 真正轮廓光打在身体内侧边 x=270..278：从 0.30 提亮到 0.90
    y2[100:260, 270:278] = 0.90

    rim_mask = _build_rim_mask(fg, face_bbox, key_side="left", shadow_side="right", rim_side="auto_opposite")
    # 内缩必须避开 x=279..280 最外缘冲光像素
    assert rim_mask[:, 279].sum() == 0
    rim_amb, rim_tot = _sample_rim_pair_robust(y1, clip1, rim_mask, y2, rim_mask, fallback_amb=0.3, fallback_tot=0.3)
    assert abs(math.log2(rim_amb / 0.30)) < 0.15
    assert abs(math.log2(rim_tot / 0.90)) < 0.15


def test_manual_roi_recalculation_api():
    """验证 /api/analyze 输出 rois/clean_preview_image 及 /api/recalculate-manual-roi 毫秒级按新区域重算。"""
    import io
    import numpy as np
    from PIL import Image

    def make_png(bg_v: int, key_v: int, shd_v: int, rim_v: int) -> bytes:
        arr = np.full((320, 240, 3), bg_v, dtype=np.uint8)
        # 亮块（左上脸）与暗块（右上脸）与高光参考块（右下）
        arr[80:160, 40:110] = key_v
        arr[80:160, 130:200] = shd_v
        arr[200:280, 150:220] = rim_v
        buf = io.BytesIO()
        Image.fromarray(arr, mode="RGB").save(buf, format="PNG")
        return buf.getvalue()

    p1 = make_png(bg_v=60, key_v=60, shd_v=60, rim_v=60)
    p2 = make_png(bg_v=60, key_v=180, shd_v=110, rim_v=160)

    client = TestClient(app)
    r = client.post(
        "/api/analyze",
        files={"file1": ("a.png", p1, "image/png"), "file2": ("b.png", p2, "image/png")},
        data={"preset_name": "low_key_long_scale_v1", "swap": "false", "ignore_rim": "false"},
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert "measurement_id" in d and "rois" in d and d["clean_preview_image"].startswith("data:image/jpeg;base64,")

    # 手动把 key 圆挪到右下较暗区 vs 左上极亮区，验证实测 EV 明显变化
    custom_rois = {
        "bg": {"x": 0.50, "y": 0.10, "r": 0.06},
        "key": {"x": 0.31, "y": 0.37, "r": 0.06},    # 180
        "shadow": {"x": 0.69, "y": 0.37, "r": 0.06}, # 110
        "rim": {"x": 0.77, "y": 0.75, "r": 0.06},    # 160
    }
    r2 = client.post(
        "/api/recalculate-manual-roi",
        json={
            "measurement_id": d["measurement_id"],
            "rois": custom_rois,
            "preset_name": "low_key_long_scale_v1",
            "ignore_rim": True,
        },
    )
    assert r2.status_code == 200, r2.text
    d2 = r2.json()
    assert d2["measured"]["rim_ignored"] is True
    assert d2["measured"]["key_ev"] > d2["measured"]["shadow_ev"] + 0.5
    assert d2["measured"]["face_contrast"] > 0.5
    assert any(w["code"] == "MANUAL_ROI_APPLIED" for w in d2["warnings"])


def test_low_key_long_scale_preset_and_real_arw_rotation():
    """验证 low_key_long_scale_v1 外置预设加载与 schema 含 same_as_key，以及本机真图横竖旋转同源回归。"""
    import os
    from pathlib import Path
    import cv2

    mgr = PresetManager()
    res = mgr.load_with_schema("low_key_long_scale_v1")
    p = res["preset"]
    assert p["targets_ev"]["background_target"] == -1.6
    assert p["targets_ev"]["rim_side"] == "same_as_key"
    rim_fields = [f for g in res["schema"] for f in g["fields"] if f["path"] == "targets_ev.rim_side"]
    assert rim_fields and any(o["value"] == "same_as_key" for o in rim_fields[0]["options"])

    # 本机真图只读旋转回归（缺失原图时自动跳过，兼容 CI）
    arw = Path(r"d:\图\1\raw\DSC03484.ARW")
    if arw.exists() and os.environ.get("SKIP_REAL_ARW") != "1":
        from src.radiometry import decode_bytes
        from src.vision import _detect_face_rois, _make_visual_lifted_copy, _segment_foreground, extract_single_measurement

        decoded = decode_bytes(arw.read_bytes(), arw.name)
        s_data, _, _, extra = extract_single_measurement(decoded, rim_side="same_as_key")
        assert 0.45 <= s_data["face_contrast"] <= 0.78, f"unexpected DSC03484 contrast: {s_data}"
        assert extra["clean_preview_image"].startswith("data:image/jpeg;base64,")
        assert set(extra["rois"].keys()) == {"bg", "key", "shadow", "rim"}

        # 强制将检测底图侧躺 90° 与 270°，验证自动旋转自检均能命中人脸
        lifted = _make_visual_lifted_copy(decoded.preview_bgr)
        fg = _segment_foreground(lifted)
        for rot_code in (cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE):
            r_img = cv2.rotate(lifted, rot_code)
            r_fg = cv2.rotate(fg, rot_code)
            hit = _detect_face_rois(r_img, fg_alpha=r_fg, try_rotations=True)
            assert hit is not None and hit.detected is True, f"rotation fallback failed for code {rot_code}"
