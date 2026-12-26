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
    assert h["version"] == __version__ == "1.1.1"
    assert h["usable"] is IS_USABLE is False

    info = client.get("/api/server-info").json()
    assert info["app_name"] == "FlashAssistant"
    assert info["version"] == "1.1.1"
    assert info["usable"] is False
    assert "lan_url" in info and info["lan_url"].startswith("http://")
