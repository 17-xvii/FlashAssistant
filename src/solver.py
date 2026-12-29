"""确定性物理测光解耦与离散机身优化求解器（零图像 IO 依赖）。"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Optional

from src.config import PresetConfig

# 标准 1/3 档全光圈序列（兼容 f/1.4 ~ f/8.0）
STANDARD_APERTURES_1_3 = [1.4, 1.6, 1.8, 2.0, 2.2, 2.5, 2.8, 3.2, 3.5, 4.0, 4.5, 5.0, 5.6, 6.3, 7.1, 8.0]

# 标准闪光灯整档功率分母（1/1 .. 1/256）
FLASH_DENOMS = [1, 2, 4, 8, 16, 32, 64, 128, 256]


def to_ev(intensity: float) -> float:
    return math.log2(max(intensity, 1e-8))


def to_intensity(ev: float) -> float:
    return float(2.0 ** ev)


def parse_shutter(val: float | str) -> float:
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().lower().rstrip("s")
    if "/" in s:
        a, b = s.split("/", 1)
        return float(a) / float(b)
    return float(s)


def format_shutter(sec: float) -> str:
    if sec <= 0:
        return "—"
    if sec >= 0.5:
        return f"{sec:.1f}s"
    denom = round(1.0 / sec)
    # 贴合常见相机快门显示值
    common = [4000, 3200, 2500, 2000, 1600, 1250, 1000, 800, 640, 500, 400, 320, 250, 200, 160, 125, 100, 80, 60, 50, 40, 30]
    nearest = min(common, key=lambda c: abs(math.log2(c * sec)))
    if abs(math.log2(nearest * sec)) < 0.08:
        return f"1/{nearest}"
    return f"1/{denom}"


def round_step(delta_ev: float, step: float) -> float:
    if step <= 0:
        return round(delta_ev, 2)
    # 兼容 1/3 档输入 0.33 或 0.333
    eff_step = (1.0 / 3.0) if abs(step - 0.33) < 0.02 else step
    return round(round(delta_ev / eff_step) * eff_step, 2)


def severity_of(delta_ev: float, forced_level: Optional[str] = None) -> tuple[str, str]:
    if forced_level == "urgent":
        return "urgent", "紧急"
    if forced_level == "recommend":
        return "recommend", "建议"
    if forced_level == "keep":
        return "keep", "达标"
    ad = abs(delta_ev)
    if ad >= 0.7:
        return "urgent", "紧急"
    if ad >= 0.3:
        return "recommend", "建议"
    if ad >= 0.15:
        return "minor", "轻微"
    return "keep", "达标"


def format_power_hint(current_power: str, delta_ev: float) -> str:
    """将当前分母功率（如 '1/16'）按 delta_ev 换算为目标挡位提示。"""
    s = (current_power or "").strip()
    if not s or not s.startswith("1/"):
        return ""
    try:
        cur_denom = float(s.split("/", 1)[1])
        if cur_denom <= 0:
            return ""
    except ValueError:
        return ""
    cur_log2 = -math.log2(cur_denom)
    new_log2 = cur_log2 + delta_ev
    if new_log2 > 0.05:
        return f"{s} → 已超全光 1/1（还差 +{new_log2:.1f} 档）"
    if new_log2 < -8.5:
        return f"{s} → 低于 1/256（建议拉远灯或加 ND）"
    # 找到最接近的标准整档
    nearest_d = min(FLASH_DENOMS, key=lambda d: abs(-math.log2(d) - new_log2))
    rem = new_log2 - (-math.log2(nearest_d))
    rem = round(rem, 1)
    if abs(rem) < 0.05:
        return f"{s} → 1/{nearest_d}"
    return f"{s} → 1/{nearest_d} {rem:+.1f}"


def format_distance_hint(delta_ev: float) -> str:
    """按平方反比定律将功率调档换算为等价灯距倍率提示（越近越柔，越远全身越均匀）。"""
    if abs(delta_ev) < 0.3:
        return ""
    ratio = 2.0 ** (-delta_ev / 2.0)
    if delta_ev > 0:
        return f"或拉近至约 {ratio:.2f}× 距离（更柔，半身适用）"
    return f"或退远至约 {ratio:.2f}× 距离（全身更均匀）"


@dataclass
class ExifInfo:
    iso: float = 100.0
    shutter: float = 0.00625  # 1/160
    aperture: float = 1.8
    focal_length: float = 35.0
    model: str = "Sony A7C"


@dataclass
class MeasurementInput:
    """四路线性相对光强输入（18% 中灰 = 1.0 = 0 EV）。"""
    bg_amb: float
    shadow_amb: float
    key_amb: float
    rim_amb: float
    bg_tot: float
    shadow_tot: float
    key_tot: float
    rim_tot: float
    exif: ExifInfo
    exif_shot1: Optional[ExifInfo] = None
    exif_shot2: Optional[ExifInfo] = None
    key_clipped_pct: float = 0.0
    bg_clipped_pct: float = 0.0
    motion_shift_ratio: float = 0.0
    source_format: str = "RAW"
    key_side: str = "left"  # left / right（观者视角）
    extra_warnings: list[dict[str, str]] = field(default_factory=list)


def check_exif_mismatch(s1: Optional[ExifInfo], s2: Optional[ExifInfo]) -> Optional[str]:
    if s1 is None or s2 is None:
        return None
    diffs = []
    if abs(s1.iso - s2.iso) > 1:
        diffs.append(f"ISO {int(s1.iso)} vs {int(s2.iso)}")
    if abs(math.log2(max(s1.shutter, 1e-6) / max(s2.shutter, 1e-6))) > 0.05:
        diffs.append(f"快门 {format_shutter(s1.shutter)} vs {format_shutter(s2.shutter)}")
    if abs(s1.aperture - s2.aperture) > 0.05:
        diffs.append(f"光圈 f/{s1.aperture:.1f} vs f/{s2.aperture:.1f}")
    if abs(s1.focal_length - s2.focal_length) > 1.0:
        diffs.append(f"焦距 {s1.focal_length:.0f}mm vs {s2.focal_length:.0f}mm")
    if diffs:
        return "两张照片拍摄参数不一致（" + "，".join(diffs) + "），请在 M 档下保持参数不变重新连拍"
    return None


def _pick_aperture_grid(cur_ap: float, fallback_list: list[float]) -> list[float]:
    """构建允许微收的光圈列表（从当前光圈往小最多 3 个 1/3 档）。"""
    # 合并标准序列与配置列表
    merged = sorted(set(round(a, 1) for a in (STANDARD_APERTURES_1_3 + list(fallback_list))))
    # 找到最接近当前光圈的位置
    idx = min(range(len(merged)), key=lambda i: abs(merged[i] - cur_ap))
    cands = merged[idx : min(len(merged), idx + 4)]  # 当前 + 最多收小 3 档(1 EV)
    return cands


def solve(meas: MeasurementInput, preset: PresetConfig, ignore_rim: bool = False) -> dict[str, Any]:
    """执行完整确定性双图解耦与离散求解，返回前端直接消费的结构化 JSON。"""
    warnings: list[dict[str, str]] = list(meas.extra_warnings)
    cam = preset.camera_profile
    tgt = preset.targets_ev
    step = float(preset.flash_step_rounding or 0.1)

    # 1. 前置校验：EXIF 一致性阻断
    mismatch = check_exif_mismatch(meas.exif_shot1, meas.exif_shot2)
    if mismatch:
        return {
            "status": "error",
            "blocked": True,
            "error_code": "EXIF_MISMATCH",
            "summary": "两张照片参数不一致，已中止测算",
            "subtitle": mismatch,
            "warnings": [{"code": "EXIF_MISMATCH", "level": "bad", "title": "参数不一致", "message": mismatch}],
            "preset_name": preset.preset_name,
            "camera_model": meas.exif.model,
            "actions": [],
            "measured": {},
            "expected": {},
        }

    # JPG 提示
    if meas.source_format.upper() in ("JPG", "JPEG", "PNG"):
        warnings.append({
            "code": "JPG_ESTIMATION_MODE",
            "level": "warn",
            "title": "JPG 估算模式",
            "message": "当前为 JPG 逆伽马近似测光（易受机内 DRO/风格曲线影响），建议优先导入 .ARW RAW 原图。",
        })

    # 位移过Warn
    if meas.motion_shift_ratio > 0.04:
        warnings.append({
            "code": "EXCESSIVE_MOTION_SHIFT",
            "level": "warn",
            "title": "人物位移过大",
            "message": f"两连拍期间人脸偏移达画面宽度的 {meas.motion_shift_ratio * 100:.1f}%，测光可能失准，建议原地站定重拍。",
        })

    # 2. 四路线性光强解耦
    i_bg_amb = max(meas.bg_amb, 1e-6)
    i_shd_amb = max(meas.shadow_amb, 1e-6)
    i_key_amb = max(meas.key_amb, 1e-6)
    i_rim_amb = max(meas.rim_amb, 1e-6)

    i_bg_tot = max(meas.bg_tot, 1e-6)
    i_shd_tot = max(meas.shadow_tot, 1e-6)
    i_key_tot = max(meas.key_tot, 1e-6)
    i_rim_tot = max(meas.rim_tot, 1e-6)

    i_fill = i_shd_tot - i_shd_amb
    i_key = i_key_tot - i_key_amb - max(0.0, i_fill)
    i_rim = i_rim_tot - i_rim_amb

    # 背景溢光检测
    bg_spill_ev = math.log2(i_bg_tot / i_bg_amb)
    if bg_spill_ev > 0.25:
        warnings.append({
            "code": "FLASH_SPILL_ON_BACKGROUND",
            "level": "warn",
            "title": "背景检测到闪光溢出",
            "message": f"闪光灯把背景意外提亮了 +{bg_spill_ev:.2f} EV（可能扫到了近处墙面/展板），背景目标解算仅供参考。",
        })

    ev_bg_amb = to_ev(i_bg_amb)
    ev_shd_tot = to_ev(i_shd_tot)
    ev_key_tot = to_ev(i_key_tot)
    ev_rim_tot = to_ev(i_rim_tot)
    ev_rim_lift_now = math.log2(i_rim_tot / i_rim_amb)
    face_contrast_now = ev_key_tot - ev_shd_tot

    # 3. 机身 1/3 档离散优化器
    cur_iso = meas.exif.iso
    cur_shutter = meas.exif.shutter
    cur_ap = meas.exif.aperture if cam.aperture_mode == "lock_current" else float(cam.default_aperture)

    allowed_isos = sorted(int(x) for x in cam.allowed_isos if not (cam.forbid_extended_iso and x < 100))
    if not allowed_isos:
        allowed_isos = [100, 125, 160, 200, 250, 320, 400]
    allowed_shutters = sorted(float(x) for x in cam.allowed_shutters)
    if not allowed_shutters:
        allowed_shutters = [0.00625, 0.008, 0.01]

    delta_ev_bg = tgt.background_target - ev_bg_amb
    deadband = float(tgt.background_deadband)

    best_iso = int(round(cur_iso))
    best_shutter = cur_shutter
    best_ap = cur_ap
    camera_changed = False

    def eval_combo_score(iso_c: int, sh_c: float, ap_c: float) -> tuple[float, float, int, int, float]:
        d_iso = math.log2(iso_c / max(cur_iso, 1.0))
        d_sh = math.log2(sh_c / max(cur_shutter, 1e-6))
        d_ap = 2.0 * math.log2(max(cur_ap, 0.5) / max(ap_c, 0.5))
        d_cand = d_iso + d_sh + d_ap
        err = abs(d_cand - delta_ev_bg)
        # 宁暗勿亮：同误差偏好 <= 目标
        bright_pen = 1 if d_cand > delta_ev_bg + 0.01 else 0
        # 低噪优先：ISO <= 200 优于更高 ISO
        iso_pen = 0 if iso_c <= 200 else 1
        # 快门越快越稳（取负值便于最小化）
        return (err, bright_pen, iso_pen, iso_c, -sh_c)

    if abs(delta_ev_bg) <= deadband and meas.bg_clipped_pct < 2.0:
        # 死区免调：维持当前机身
        pass
    else:
        # 先在锁定当前光圈下枚举 ISO × 快门
        candidates = [(iso_c, sh_c, cur_ap) for iso_c in allowed_isos for sh_c in allowed_shutters]
        # 按误差接近分组破局（< 0.05 EV 视作同档误差）
        scored = []
        for iso_c, sh_c, ap_c in candidates:
            err, bright_pen, iso_pen, iso_val, neg_sh = eval_combo_score(iso_c, sh_c, ap_c)
            scored.append((err, bright_pen, iso_pen, iso_val, neg_sh, iso_c, sh_c, ap_c))
        min_err = min(s[0] for s in scored)
        near_best = [s for s in scored if s[0] <= min_err + 0.05]
        # 优先：宁暗勿亮 -> 低 ISO (<=200) -> 较快快门(1/160, 1/125 > 1/100) -> 更低 ISO 值
        near_best.sort(key=lambda s: (s[1], s[2], s[4], s[3]))
        best = near_best[0]
        best_iso, best_shutter, best_ap = best[5], best[6], best[7]

        # 计算该组合带来的背景变化
        d_iso_b = math.log2(best_iso / max(cur_iso, 1.0))
        d_sh_b = math.log2(best_shutter / max(cur_shutter, 1e-6))
        bg_after_b = ev_bg_amb + d_iso_b + d_sh_b
        residual_bg = tgt.background_target - bg_after_b

        # 极暗触顶检查
        if residual_bg > 0.30:
            best_iso = max(allowed_isos)
            best_shutter = max(allowed_shutters)
            best_ap = cur_ap
            d_iso_b = math.log2(best_iso / max(cur_iso, 1.0))
            d_sh_b = math.log2(best_shutter / max(cur_shutter, 1e-6))
            bg_final_est = ev_bg_amb + d_iso_b + d_sh_b
            gap = tgt.background_target - bg_final_est
            warnings.append({
                "code": "VENUE_TOO_DARK_REDLINE_HIT",
                "level": "bad",
                "title": "画质红线",
                "message": (
                    f"背景已拉满 ISO {best_iso} + {format_shutter(best_shutter)}，仍偏暗 {gap:.1f} EV。"
                    "已锁死红线保护画质，建议换至更亮灯箱/展台前或接受背景稍暗。"
                ),
            })

        # 极亮触底检查（允许在当前光圈基础上微收最多 3 个 1/3 档，严禁 ISO 50）
        elif residual_bg < -0.30:
            min_iso = min(allowed_isos)
            min_shutter = min(allowed_shutters)
            ap_grid = _pick_aperture_grid(cur_ap, cam.bright_fallback_apertures)
            ap_best = cur_ap
            best_ap_err = abs(residual_bg)
            for ap_c in ap_grid:
                d_ap_c = 2.0 * math.log2(max(cur_ap, 0.5) / max(ap_c, 0.5))
                bg_c = ev_bg_amb + math.log2(min_iso / max(cur_iso, 1.0)) + math.log2(min_shutter / max(cur_shutter, 1e-6)) + d_ap_c
                e_c = abs(tgt.background_target - bg_c)
                if e_c < best_ap_err:
                    best_ap_err = e_c
                    ap_best = ap_c
            best_iso = min_iso
            best_shutter = min_shutter
            best_ap = ap_best
            d_ap_b = 2.0 * math.log2(max(cur_ap, 0.5) / max(best_ap, 0.5))
            bg_final_est = ev_bg_amb + math.log2(best_iso / max(cur_iso, 1.0)) + math.log2(best_shutter / max(cur_shutter, 1e-6)) + d_ap_b
            over = bg_final_est - tgt.background_target
            if over > 0.30:
                nd_tip = "ND4" if over > 1.3 else "ND2"
                warnings.append({
                    "code": "VENUE_TOO_BRIGHT_REDLINE_HIT",
                    "level": "bad",
                    "title": "场馆过亮触底",
                    "message": (
                        f"已降至 ISO {best_iso} + {format_shutter(best_shutter)} + f/{best_ap:.1f}，背景仍偏亮 +{over:.1f} EV。"
                        f"严禁使用扩展 ISO 50，建议加装 {nd_tip} 减光镜或换至较暗背景。"
                    ),
                })
            elif abs(best_ap - cur_ap) > 0.05:
                warnings.append({
                    "code": "APERTURE_FALLBACK_APPLIED",
                    "level": "warn",
                    "title": "高亮微收光圈",
                    "message": f"场馆偏亮且已触及 ISO {best_iso} + {format_shutter(best_shutter)}，已微收光圈 f/{cur_ap:.1f} → f/{best_ap:.1f} 压住背景并联动重算三灯。",
                })

        camera_changed = (
            abs(best_iso - cur_iso) > 1
            or abs(math.log2(best_shutter / max(cur_shutter, 1e-6))) > 0.05
            or abs(best_ap - cur_ap) > 0.05
        )

    # 4. 实际离散倍率回代（取整残差只留给背景）
    d_ev_iso = math.log2(best_iso / max(cur_iso, 1.0))
    d_ev_shutter = math.log2(best_shutter / max(cur_shutter, 1e-6))
    d_ev_ap = 2.0 * math.log2(max(cur_ap, 0.5) / max(best_ap, 0.5))

    k_amb = to_intensity(d_ev_shutter + d_ev_iso + d_ev_ap)
    k_flash = to_intensity(d_ev_iso + d_ev_ap)

    # 5. 按顺序反算三灯：填充 → 主光（扣除实际填充） → 轮廓
    i_shadow_target = to_intensity(tgt.face_shadow_target)
    i_key_target = to_intensity(tgt.face_key_target)

    # 5.1 填充光
    fill_status = "ok"
    fill_delta_raw = 0.0
    fill_delta_cmd = 0.0
    fill_note = ""
    i_fill_req = i_shadow_target - i_shd_amb * k_amb
    if i_fill_req <= 0.0:
        fill_status = "overfill"
        i_fill_act = 0.0
        fill_note = "关闭填充光（环境光已过亮）"
        warnings.append({
            "code": "AMBIENT_OVERFILLS_SHADOW",
            "level": "warn",
            "title": "环境光过强（暗面）",
            "message": "请关闭填充光；当前环境光已把暗面照得比目标更亮，建议暗面加黑旗负补光或调整站位朝向。",
        })
    else:
        i_fill_act = i_fill_req
        if i_fill < max(0.1 * i_shd_amb, 1e-5):
            fill_status = "weak"
            fill_note = "未检测到有效闪光增量"
            warnings.append({
                "code": "FLASH_SIGNAL_TOO_WEAK",
                "level": "bad",
                "title": "填充光信号过弱",
                "message": "未检测到有效填充光增量，请检查该灯是否正常引闪，并先调至 1/16 功率重测。",
            })
        else:
            fill_delta_raw = math.log2(i_fill_req / (i_fill * k_flash))
            fill_delta_cmd = round_step(fill_delta_raw, step)

    # 5.2 主光
    key_status = "ok"
    key_delta_raw = 0.0
    key_delta_cmd = 0.0
    key_note = ""
    i_key_req = i_key_target - (i_key_amb * k_amb + i_fill_act)
    if meas.key_clipped_pct > 5.0:
        key_status = "clipped"
        key_note = "降 1.0 档重拍"
        warnings.append({
            "code": "KEY_CLIPPED_OVEREXPOSED",
            "level": "bad",
            "title": "主光过曝撞顶",
            "message": f"亮脸颊有 {meas.key_clipped_pct:.1f}% 像素触及高光截断，无法精确测算。请先将主光降低 1.0 档后重新两连拍。",
        })
    elif i_key_req <= 0.0:
        key_status = "overfill"
        key_note = "关闭主光（环境+填充已超目标）"
        warnings.append({
            "code": "AMBIENT_OVERFILLS_KEY",
            "level": "warn",
            "title": "环境光过强（亮面）",
            "message": "当前环境光与填充光叠加已超过主光目标亮度，请关闭主光或压暗环境光/换位置。",
        })
    elif i_key < max(0.1 * i_key_amb, 1e-5):
        key_status = "weak"
        key_note = "未检测到有效闪光增量"
        warnings.append({
            "code": "FLASH_SIGNAL_TOO_WEAK",
            "level": "bad",
            "title": "主光信号过弱",
            "message": "未检测到有效主光增量，请检查主灯是否正常引闪，并先调至 1/16 功率重测。",
        })
    else:
        key_delta_raw = math.log2(i_key_req / (i_key * k_flash))
        key_delta_cmd = round_step(key_delta_raw, step)

    # 5.3 轮廓光（支持 relative_lift 同区提亮比 + absolute_ev 双模式）
    rim_status = "ok"
    rim_delta_raw = 0.0
    rim_delta_cmd = 0.0
    rim_note = ""
    i_rim_amb_new = i_rim_amb * k_amb
    if ignore_rim:
        rim_status = "ignored"
        rim_note = "已暂忽略轮廓光"
    else:
        if tgt.rim_mode == "relative_lift":
            i_rim_ideal = i_rim_amb_new * to_intensity(tgt.rim_lift_target_ev)
            i_rim_cap = to_intensity(tgt.rim_ceiling_ev)
            if i_rim_ideal > i_rim_cap:
                i_rim_target = i_rim_cap
                warnings.append({
                    "code": "RIM_CEILING_CLAMPED",
                    "level": "info",
                    "title": "轮廓防过曝保护",
                    "message": f"按提亮比计算会超过防过曝天花板 {tgt.rim_ceiling_ev:+.1f} EV（常见于白/浅发），已自动钳位至天花板。",
                })
            else:
                i_rim_target = i_rim_ideal
        else:
            i_rim_target = to_intensity(tgt.rim_target_abs)

        i_rim_req = i_rim_target - i_rim_amb_new
        if i_rim_req <= 0.0:
            rim_status = "overfill"
            rim_note = "关闭轮廓光（边缘环境已达标）"
            warnings.append({
                "code": "AMBIENT_OVERFILLS_RIM",
                "level": "info",
                "title": "轮廓区环境已够亮",
                "message": "边缘环境光已达到目标亮度，建议关闭轮廓光避免发丝/肩部过曝。",
            })
        elif i_rim < max(0.1 * i_rim_amb, 1e-5):
            rim_status = "weak"
            rim_note = "未检测到有效闪光增量"
            warnings.append({
                "code": "FLASH_SIGNAL_TOO_WEAK",
                "level": "bad",
                "title": "轮廓光信号过弱",
                "message": "未检测到有效轮廓光增量，请检查轮廓灯是否正常引闪，或点右上「暂忽略轮廓光」。",
            })
        else:
            rim_delta_raw = math.log2(i_rim_req / (i_rim * k_flash))
            rim_delta_cmd = round_step(rim_delta_raw, step)

    # 6. 组装执行清单（机身永远第 1，三灯按 |ΔEV| 降序）
    actions: list[dict[str, Any]] = []
    if camera_changed:
        parts = []
        primary = f"ISO {int(round(cur_iso))} → {best_iso}" if abs(best_iso - cur_iso) > 1 else ""
        if abs(math.log2(best_shutter / max(cur_shutter, 1e-6))) > 0.05:
            s_txt = f"快门 {format_shutter(cur_shutter)} → {format_shutter(best_shutter)}"
            if not primary:
                primary = s_txt
            else:
                parts.append(s_txt)
        if abs(best_ap - cur_ap) > 0.05:
            a_txt = f"光圈 f/{cur_ap:.1f} → f/{best_ap:.1f}"
            if not primary:
                primary = a_txt
            else:
                parts.append(a_txt)
        total_cam_delta = abs(d_ev_iso + d_ev_shutter + d_ev_ap)
        sev, sev_lbl = severity_of(total_cam_delta)
        actions.append({
            "id": "camera",
            "kind": "camera",
            "label": "机身参数",
            "display": primary,
            "sub": " · ".join(parts) if parts else f"预期背景 {to_ev(i_bg_amb * k_amb):+.2f} EV",
            "delta_ev": round(d_ev_iso + d_ev_shutter + d_ev_ap, 2),
            "sort_weight": 999.0,  # 永远第 1
            "severity": sev,
            "severity_label": sev_lbl,
            "power_hint": "",
            "is_keep": False,
        })

    powers = preset.flash_current_powers or {}
    topo = preset.lighting_topology or {}

    def light_pos_label(light_key: str) -> str:
        pos = topo.get(f"{light_key}_light", {}).get("position", "")
        mapping = {
            "far_left": "左侧",
            "far_right": "右侧",
            "front_on_axis": "正面",
            "back_side": "侧后",
            "side_90_high": "侧向高位",
            "camera_right_45_eye": "右前 45°",
            "back_same_side_far": "同侧后方",
        }
        return mapping.get(pos, "")

    def build_light_action(
        lid: str,
        title: str,
        status: str,
        delta_cmd: float,
        note: str,
    ) -> dict[str, Any]:
        pos_txt = light_pos_label(lid)
        full_label = f"{title}（{pos_txt}）" if pos_txt else title
        if status == "clipped":
            return {
                "id": lid,
                "kind": "light",
                "label": full_label,
                "display": note,
                "sub": "严禁盲算过曝主光，压低后重拍两连拍",
                "delta_ev": -1.0,
                "sort_weight": 100.0,
                "severity": "urgent",
                "severity_label": "紧急",
                "power_hint": format_power_hint(powers.get(lid, ""), -1.0),
                "is_keep": False,
            }
        if status == "weak":
            return {
                "id": lid,
                "kind": "light",
                "label": full_label,
                "display": "检查引闪",
                "sub": "先调至 1/16 功率重测",
                "delta_ev": None,
                "sort_weight": 95.0,
                "severity": "urgent",
                "severity_label": "紧急",
                "power_hint": "",
                "is_keep": False,
            }
        if status == "overfill":
            return {
                "id": lid,
                "kind": "light",
                "label": full_label,
                "display": "关闭此灯",
                "sub": note,
                "delta_ev": None,
                "sort_weight": 85.0,
                "severity": "recommend",
                "severity_label": "建议",
                "power_hint": "",
                "is_keep": False,
            }
        sev, sev_lbl = severity_of(delta_cmd)
        is_keep = abs(delta_cmd) < 0.15
        return {
            "id": lid,
            "kind": "light",
            "label": full_label,
            "display": "保持不变" if is_keep else f"{delta_cmd:+.1f} 档",
            "sub": "" if is_keep else ("加大功率" if delta_cmd > 0 else "减小功率"),
            "delta_ev": 0.0 if is_keep else delta_cmd,
            "sort_weight": 0.0 if is_keep else abs(delta_cmd),
            "severity": sev,
            "severity_label": sev_lbl,
            "power_hint": "" if is_keep else format_power_hint(powers.get(lid, ""), delta_cmd),
            "distance_hint": "" if is_keep else format_distance_hint(delta_cmd),
            "is_keep": is_keep,
        }

    light_actions = [
        build_light_action("key", "主光", key_status, key_delta_cmd, key_note),
        build_light_action("fill", "填充光", fill_status, fill_delta_cmd, fill_note),
    ]
    if not ignore_rim:
        light_actions.append(build_light_action("rim", "轮廓光", rim_status, rim_delta_cmd, rim_note))
    light_actions.sort(key=lambda a: a["sort_weight"], reverse=True)
    actions.extend(light_actions)
    for idx, act in enumerate(actions, start=1):
        act["order"] = idx

    # 7. 回代计算调完后的理论预期落点（基于最终推荐的离散参数与取整档位）
    exp_bg_i = i_bg_amb * k_amb
    if fill_status == "overfill":
        exp_fill_i = 0.0
    elif fill_status == "weak":
        exp_fill_i = max(0.0, i_fill) * k_flash
    else:
        exp_fill_i = max(0.0, i_fill) * k_flash * to_intensity(0.0 if abs(fill_delta_cmd) < 0.15 else fill_delta_cmd)
    exp_shd_i = i_shd_amb * k_amb + exp_fill_i

    if key_status == "overfill":
        exp_key_l_i = 0.0
    elif key_status in ("clipped", "weak"):
        exp_key_l_i = max(0.0, i_key) * k_flash
    else:
        exp_key_l_i = max(0.0, i_key) * k_flash * to_intensity(0.0 if abs(key_delta_cmd) < 0.15 else key_delta_cmd)
    exp_key_i = i_key_amb * k_amb + exp_fill_i + exp_key_l_i

    if rim_status in ("overfill", "ignored"):
        exp_rim_l_i = 0.0
    elif rim_status == "weak":
        exp_rim_l_i = max(0.0, i_rim) * k_flash
    else:
        exp_rim_l_i = max(0.0, i_rim) * k_flash * to_intensity(0.0 if abs(rim_delta_cmd) < 0.15 else rim_delta_cmd)
    exp_rim_i = i_rim_amb * k_amb + exp_rim_l_i
    exp_rim_lift = math.log2(exp_rim_i / max(i_rim_amb * k_amb, 1e-6))

    # 汇总状态灯
    need_count = sum(1 for a in actions if not a["is_keep"])
    has_bad = any(w["level"] == "bad" for w in warnings) or any(a["severity"] == "urgent" for a in actions)
    if need_count == 0 and not any(w["level"] == "bad" for w in warnings):
        overall_status = "ok"
        summary = "参数全部达标，可直接开拍"
        subtitle = "当前机身与三灯均在甜区范围内"
    elif has_bad:
        overall_status = "bad" if any(w["code"] in ("KEY_CLIPPED_OVEREXPOSED", "FLASH_SIGNAL_TOO_WEAK") for w in warnings) else "warn"
        summary = f"需调整 {need_count} 项"
        subtitle = "请优先处理红线警告并按顺序拧拨轮" if any(w["level"] == "bad" for w in warnings) else "按顺序拧完，预计 1 次到位"
    else:
        overall_status = "warn"
        summary = f"需调整 {need_count} 项"
        subtitle = "按顺序拧完，预计 1 次到位"

    rim_target_display = tgt.rim_lift_target_ev if tgt.rim_mode == "relative_lift" else tgt.rim_target_abs

    return {
        "status": overall_status,
        "blocked": False,
        "error_code": None,
        "summary": summary,
        "subtitle": subtitle,
        "warnings": warnings,
        "preset_name": preset.preset_name,
        "preset_display_name": preset.display_name or preset.preset_name,
        "camera_model": meas.exif.model,
        "source_format": meas.source_format,
        "exif_current": {
            "iso": int(round(cur_iso)),
            "shutter": format_shutter(cur_shutter),
            "aperture": round(cur_ap, 1),
            "focal_length": round(meas.exif.focal_length, 0),
        },
        "exif_target": {
            "iso": best_iso,
            "shutter": format_shutter(best_shutter),
            "aperture": round(best_ap, 1),
        },
        "measured": {
            "bg_ev": round(ev_bg_amb, 2),
            "bg_target": round(tgt.background_target, 2),
            "bg_diff": round(ev_bg_amb - tgt.background_target, 2),
            "shadow_ev": round(ev_shd_tot, 2),
            "shadow_target": round(tgt.face_shadow_target, 2),
            "shadow_diff": round(ev_shd_tot - tgt.face_shadow_target, 2),
            "key_ev": round(ev_key_tot, 2),
            "key_target": round(tgt.face_key_target, 2),
            "key_diff": round(ev_key_tot - tgt.face_key_target, 2),
            "rim_ev": round(ev_rim_tot, 2),
            "rim_lift_ev": round(ev_rim_lift_now, 2),
            "rim_mode": tgt.rim_mode,
            "rim_ignored": bool(ignore_rim),
            "rim_target": round(rim_target_display, 2),
            "rim_diff": round((ev_rim_lift_now if tgt.rim_mode == "relative_lift" else ev_rim_tot) - rim_target_display, 2),
            "face_contrast": round(face_contrast_now, 2),
            "target_contrast": round(tgt.face_contrast_ratio, 2),
            "bg_spill_ev": round(bg_spill_ev, 2),
            "key_side": meas.key_side,
        },
        "decoupled_flash": {
            "i_fill": round(i_fill, 4),
            "i_key": round(i_key, 4),
            "i_rim": round(i_rim, 4),
            "k_amb": round(k_amb, 4),
            "k_flash": round(k_flash, 4),
        },
        "actions": actions,
        "expected": {
            "bg_ev": round(to_ev(exp_bg_i), 2),
            "shadow_ev": round(to_ev(exp_shd_i), 2),
            "key_ev": round(to_ev(exp_key_i), 2),
            "face_contrast": round(to_ev(exp_key_i) - to_ev(exp_shd_i), 2),
            "rim_ev": round(to_ev(exp_rim_i), 2),
            "rim_lift_ev": round(exp_rim_lift, 2),
            "all_good": (
                abs(to_ev(exp_shd_i) - tgt.face_shadow_target) <= 0.15
                and abs(to_ev(exp_key_i) - tgt.face_key_target) <= 0.15
                and abs(to_ev(exp_bg_i) - tgt.background_target) <= 0.35
                and key_status == "ok"
                and fill_status == "ok"
            ),
        },
    }
