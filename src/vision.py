"""全离线语义 ROI 提取（MediaPipe FaceLandmarker + RMBG-1.4 ONNX）与校验叠加图渲染。"""

from __future__ import annotations

import base64
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import cv2
import mediapipe as mp
import numpy as np
import onnxruntime as ort
from huggingface_hub import hf_hub_download
from mediapipe.tasks import python as mp_python
from mediapipe.tasks.python import vision as mp_vision

from src.config import PROJECT_ROOT
from src.radiometry import DecodedImage
from src.solver import MeasurementInput

# 对齐 docs/UI_DESIGN_OUTLINE.md 采样区固定配色（BGR）
COL_BG = (255, 200, 0)      # #00C8FF
COL_KEY = (132, 220, 61)    # #3DDC84
COL_SHADOW = (61, 138, 255) # #FF8A3D
COL_RIM = (255, 77, 255)    # #FF4DFF

# 两侧脸颊核心纯皮肤关键点索引（主动避开眼周卧蚕、眉毛、鼻翼阴影、嘴唇与外侧刘海）
CHEEK_A_IDX = [50, 117, 118, 101, 205, 187, 123]
CHEEK_B_IDX = [280, 346, 347, 330, 425, 411, 352]
FACE_OVAL_IDX = [10, 338, 297, 332, 284, 251, 389, 356, 454, 323, 361, 288, 397, 365, 379, 378, 400, 377, 152, 148, 176, 149, 150, 136, 172, 58, 132, 93, 234, 127, 162, 21, 54, 103, 67, 109]

_FACE_TASK_PATH = PROJECT_ROOT / "models" / "face_landmarker.task"
_LOCAL_RMBG_PATH = PROJECT_ROOT / "models" / "rmbg-1.4.onnx"

_face_landmarker: Optional[mp_vision.FaceLandmarker] = None
_rmbg_session: Optional[ort.InferenceSession] = None


_FACE_TASK_URL = "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task"


def _get_face_landmarker() -> mp_vision.FaceLandmarker:
    global _face_landmarker
    if _face_landmarker is None:
        if not _FACE_TASK_PATH.exists():
            import urllib.request
            _FACE_TASK_PATH.parent.mkdir(parents=True, exist_ok=True)
            try:
                urllib.request.urlretrieve(_FACE_TASK_URL, str(_FACE_TASK_PATH))
            except Exception as e:
                raise FileNotFoundError(
                    f"缺少离线人脸模型 {_FACE_TASK_PATH}，且自动下载失败: {e}"
                ) from e
        base_opts = mp_python.BaseOptions(model_asset_path=str(_FACE_TASK_PATH))
        opts = mp_vision.FaceLandmarkerOptions(
            base_options=base_opts,
            output_face_blendshapes=False,
            output_facial_transformation_matrixes=False,
            num_faces=3,
            min_face_detection_confidence=0.20,
            min_face_presence_confidence=0.20,
        )
        _face_landmarker = mp_vision.FaceLandmarker.create_from_options(opts)
    return _face_landmarker


def _get_rmbg_session() -> ort.InferenceSession:
    global _rmbg_session
    if _rmbg_session is None:
        if _LOCAL_RMBG_PATH.exists():
            model_path = str(_LOCAL_RMBG_PATH)
        else:
            try:
                model_path = hf_hub_download(
                    repo_id="briaai/RMBG-1.4",
                    filename="onnx/model.onnx",
                    local_files_only=True,
                )
            except Exception:
                model_path = hf_hub_download(
                    repo_id="briaai/RMBG-1.4",
                    filename="onnx/model.onnx",
                )
        _rmbg_session = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
    return _rmbg_session


@dataclass
class FaceROIs:
    left_poly: np.ndarray    # (N, 2) int32
    right_poly: np.ndarray   # (N, 2) int32
    center: tuple[float, float]
    bbox: tuple[int, int, int, int]  # x1, y1, x2, y2
    detected: bool


def _shrink_poly(pts: np.ndarray, factor: float = 0.80) -> np.ndarray:
    hull = cv2.convexHull(pts).reshape(-1, 2).astype(np.float32)
    c = np.mean(hull, axis=0, keepdims=True)
    return np.round(c + (hull - c) * factor).astype(np.int32)


def _detect_face_rois(
    bgr_img: np.ndarray,
    fg_alpha: Optional[np.ndarray] = None,
) -> Optional[FaceROIs]:
    """检测最大人脸并提取对称纯皮肤左右脸颊核心多边形；若全图小脸未命中，自动裁切人物上半身放大二次检测。"""
    h, w = bgr_img.shape[:2]

    def run_on_crop(crop_bgr: np.ndarray, ox: int, oy: int, sx: float, sy: float) -> Optional[FaceROIs]:
        ch, cw = crop_bgr.shape[:2]
        rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB)
        mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
        res = _get_face_landmarker().detect(mp_img)
        if not res.face_landmarks:
            return None

        def score_face(lms):
            xs = [lm.x * cw for lm in lms]
            ys = [lm.y * ch for lm in lms]
            area = (max(xs) - min(xs)) * (max(ys) - min(ys))
            cx = 0.5 * (max(xs) + min(xs)) / cw
            cy = 0.5 * (max(ys) + min(ys)) / ch
            center_bonus = 1.0 - 0.4 * math.hypot(cx - 0.5, cy - 0.45)
            return area * max(0.3, center_bonus)

        lms = max(res.face_landmarks, key=score_face)

        def pts_from_idx(idxs):
            return np.array(
                [[int(round(ox + lms[i].x * cw * sx)), int(round(oy + lms[i].y * ch * sy))] for i in idxs],
                dtype=np.int32,
            )

        poly_a = _shrink_poly(pts_from_idx(CHEEK_A_IDX), factor=0.80)
        poly_b = _shrink_poly(pts_from_idx(CHEEK_B_IDX), factor=0.80)
        if poly_a[:, 0].mean() <= poly_b[:, 0].mean():
            left_poly, right_poly = poly_a, poly_b
        else:
            left_poly, right_poly = poly_b, poly_a

        oval = pts_from_idx(FACE_OVAL_IDX)
        x1, y1 = max(0, int(oval[:, 0].min())), max(0, int(oval[:, 1].min()))
        x2, y2 = min(w, int(oval[:, 0].max())), min(h, int(oval[:, 1].max()))
        center = (float(oval[:, 0].mean()), float(oval[:, 1].mean()))
        return FaceROIs(left_poly=left_poly, right_poly=right_poly, center=center, bbox=(x1, y1, x2, y2), detected=True)

    # 第一段：全图检测
    hit = run_on_crop(bgr_img, 0, 0, 1.0, 1.0)
    if hit is not None:
        return hit

    # 第二段：基于前景掩膜裁切头肩上半身并放大检测（专治漫展全身广角小脸）
    boxes: list[tuple[int, int, int, int]] = []
    if fg_alpha is not None:
        ys, xs = np.where(fg_alpha > 0.35)
        if ys.size > 500:
            fx1, fx2 = int(xs.min()), int(xs.max())
            fy1, fy2 = int(ys.min()), int(ys.max())
            fw, fh = max(100, fx2 - fx1), max(100, fy2 - fy1)
            pad_x = int(fw * 0.10)
            pad_y = int(fh * 0.08)
            cx1, cx2 = max(0, fx1 - pad_x), min(w, fx2 + pad_x)
            cy1, cy2 = max(0, fy1 - pad_y), min(h, int(fy1 + fh * 0.45))
            boxes.append((cx1, cy1, cx2, cy2))
    # 备选：中上部窗口
    boxes.append((int(w * 0.20), int(h * 0.10), int(w * 0.85), int(h * 0.50)))

    for cx1, cy1, cx2, cy2 in boxes:
        if cx2 - cx1 < 80 or cy2 - cy1 < 80:
            continue
        crop = bgr_img[cy1:cy2, cx1:cx2]
        cw0, ch0 = crop.shape[1], crop.shape[0]
        target = 800.0
        scale = max(1.0, target / max(cw0, ch0))
        if scale > 1.05:
            up = cv2.resize(crop, (int(round(cw0 * scale)), int(round(ch0 * scale))), interpolation=cv2.INTER_CUBIC)
            hit = run_on_crop(up, cx1, cy1, cw0 / up.shape[1], ch0 / up.shape[0])
        else:
            hit = run_on_crop(crop, cx1, cy1, 1.0, 1.0)
        if hit is not None:
            return hit
    return None


def _fallback_face_rois(h: int, w: int) -> FaceROIs:
    """万一遇到全覆式面具/兽装等极端未检出脸时，提供画面中上部安全兜底区域。"""
    cx, cy = int(w * 0.5), int(h * 0.30)
    dx, dy = int(w * 0.04), int(h * 0.03)
    left_poly = np.array([[cx - dx * 2, cy - dy], [cx - int(dx * 0.4), cy - dy], [cx - int(dx * 0.4), cy + dy], [cx - dx * 2, cy + dy]], dtype=np.int32)
    right_poly = np.array([[cx + int(dx * 0.4), cy - dy], [cx + dx * 2, cy - dy], [cx + dx * 2, cy + dy], [cx + int(dx * 0.4), cy + dy]], dtype=np.int32)
    return FaceROIs(left_poly=left_poly, right_poly=right_poly, center=(float(cx), float(cy)), bbox=(cx - dx * 3, cy - dy * 3, cx + dx * 3, cy + dy * 3), detected=False)


def _make_visual_lifted_copy(bgr: np.ndarray) -> np.ndarray:
    """仅用于暗图人脸定位的临时提亮副本，绝对不用于测光！"""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    med = float(np.median(gray))
    if med >= 85.0:
        return bgr
    gamma = float(np.clip(math.log(0.45) / math.log(max(med / 255.0, 0.02)), 0.32, 0.85))
    lut = np.array([min(255, int(round(((i / 255.0) ** gamma) * 255.0))) for i in range(256)], dtype=np.uint8)
    return cv2.LUT(bgr, lut)


def _segment_foreground(bgr: np.ndarray) -> np.ndarray:
    """使用 RMBG-1.4 ONNX 提取人像软 Alpha（float32, 0..1）。"""
    h, w = bgr.shape[:2]
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    inp = cv2.resize(rgb, (1024, 1024), interpolation=cv2.INTER_LINEAR).astype(np.float32) / 255.0
    inp = np.transpose(inp - 0.5, (2, 0, 1))[np.newaxis, ...].astype(np.float32)
    sess = _get_rmbg_session()
    in_name = sess.get_inputs()[0].name
    pred = sess.run(None, {in_name: inp})[0].squeeze().astype(np.float32)
    mi, ma = float(pred.min()), float(pred.max())
    alpha_s = (pred - mi) / max(ma - mi, 1e-6)
    alpha = cv2.resize(alpha_s, (w, h), interpolation=cv2.INTER_CUBIC)
    return np.clip(alpha, 0.0, 1.0)


def _poly_mask(h: int, w: int, poly: np.ndarray) -> np.ndarray:
    m = np.zeros((h, w), dtype=np.uint8)
    cv2.fillPoly(m, [poly], 1)
    return m.astype(bool)


def _build_rim_mask(
    fg_alpha: np.ndarray,
    face_bbox: tuple[int, int, int, int],
    shadow_side: str,
    rim_side: str = "auto_opposite",
) -> np.ndarray:
    """构建人物单边（默认背光侧，也可强制左/右）上半身边缘轮廓环带。"""
    h, w = fg_alpha.shape
    fg_bin = (fg_alpha > 0.5).astype(np.uint8)
    k = max(5, int(round(min(h, w) * 0.012)) | 1)
    kern = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))
    eroded = cv2.erode(fg_bin, kern)
    ring = (fg_bin == 1) & (eroded == 0)

    # 限定在头肩/上半身范围内，严格取单边
    x1, y1, x2, y2 = face_bbox
    fcx = 0.5 * (x1 + x2)
    fh = max(60, y2 - y1)
    y_top = max(0, int(y1 - fh * 0.8))
    y_bot = min(h, int(y2 + fh * 1.6))

    target_side = shadow_side if rim_side == "auto_opposite" else rim_side
    spatial = np.zeros((h, w), dtype=bool)
    if target_side == "right":
        spatial[y_top:y_bot, int(fcx):] = True
    else:
        spatial[y_top:y_bot, :int(fcx)] = True

    out = ring & spatial
    if out.sum() < 80:
        spatial_all = np.zeros((h, w), dtype=bool)
        spatial_all[y_top:y_bot, :] = True
        out = ring & spatial_all
    return out


def _encode_jpg_data_url(bgr: np.ndarray, max_side: int = 1280, quality: int = 88) -> str:
    h, w = bgr.shape[:2]
    scale = min(1.0, max_side / max(w, h))
    img = cv2.resize(bgr, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA) if scale < 1.0 else bgr
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")


def _draw_overlays(
    base_bgr: np.ndarray,
    bg_mask: np.ndarray,
    key_poly: np.ndarray,
    shadow_poly: np.ndarray,
    rim_mask: np.ndarray,
    face_bbox: tuple[int, int, int, int],
    labels: dict[str, str],
) -> tuple[str, str]:
    vis = base_bgr.copy()
    h, w = vis.shape[:2]

    # 背景微 tint（#00C8FF）
    bg_layer = vis.copy()
    bg_layer[bg_mask] = (
        vis[bg_mask].astype(np.float32) * 0.80 + np.array(COL_BG, dtype=np.float32) * 0.20
    ).astype(np.uint8)
    vis = bg_layer

    # 轮廓环带（#FF4DFF）
    vis[rim_mask] = (
        vis[rim_mask].astype(np.float32) * 0.35 + np.array(COL_RIM, dtype=np.float32) * 0.65
    ).astype(np.uint8)

    # 亮/暗颊半透明填充与描边（先保存纯净无文字版本供 face_zoom 裁切）
    for poly, col in ((key_poly, COL_KEY), (shadow_poly, COL_SHADOW)):
        sub = vis.copy()
        cv2.fillPoly(sub, [poly], col)
        cv2.addWeighted(sub, 0.42, vis, 0.58, 0, vis)
        cv2.polylines(vis, [poly], True, col, max(2, int(min(h, w) * 0.0025)), cv2.LINE_AA)

    x1, y1, x2, y2 = face_bbox
    pad_x = int(max(40, (x2 - x1) * 0.70))
    pad_y = int(max(40, (y2 - y1) * 0.55))
    cx1, cx2 = max(0, x1 - pad_x), min(w, x2 + pad_x)
    cy1, cy2 = max(0, y1 - pad_y), min(h, y2 + pad_y)
    face_zoom = vis[cy1:cy2, cx1:cx2].copy()

    def put_badge(text: str, pos: tuple[int, int], col: tuple[int, int, int]):
        font = cv2.FONT_HERSHEY_SIMPLEX
        fs = max(0.55, min(h, w) / 1700.0)
        thk = max(1, int(round(fs * 2.5)))
        (tw, th), _ = cv2.getTextSize(text, font, fs, thk)
        x = max(8, min(w - tw - 16, pos[0]))
        y = max(th + 12, min(h - 10, pos[1]))
        cv2.rectangle(vis, (x - 6, y - th - 8), (x + tw + 8, y + 8), (15, 17, 21), -1)
        cv2.rectangle(vis, (x - 6, y - th - 8), (x + tw + 8, y + 8), col, 1)
        cv2.putText(vis, text, (x, y), font, fs, col, thk, cv2.LINE_AA)

    fw = max(40, x2 - x1)
    put_badge(labels.get("bg", "BG"), (20, 44), COL_BG)
    put_badge(labels.get("key", "KEY"), (max(12, x1 - int(fw * 1.15)), int((y1 + y2) * 0.58)), COL_KEY)
    put_badge(labels.get("shadow", "SHD"), (min(w - 170, x2 + int(fw * 0.25)), int((y1 + y2) * 0.58)), COL_SHADOW)
    put_badge(labels.get("rim", "RIM"), (min(w - 170, x2 + int(fw * 0.25)), max(40, y1 - int(fw * 0.12))), COL_RIM)

    return _encode_jpg_data_url(vis, 1280, 88), _encode_jpg_data_url(face_zoom, 960, 90)


def _sample_bg_median(Y_arr: np.ndarray, bg_mask: np.ndarray) -> float:
    vals = Y_arr[bg_mask]
    if vals.size < 50:
        vals = Y_arr.ravel()
    # 剔除最高 5% 极亮射灯/窗光灯珠后取中位数
    thr = np.percentile(vals, 95.0)
    trimmed = vals[vals <= thr]
    return float(np.median(trimmed)) if trimmed.size > 0 else float(np.median(vals))


def extract_pair_measurement(
    shot1: DecodedImage,
    shot2: DecodedImage,
    rim_side: str = "auto_opposite",
) -> tuple[MeasurementInput, str, str]:
    """双图语义采样与解耦前标量统计量提取。"""
    h, w = shot2.Y_lin_norm.shape
    warnings: list[dict[str, str]] = []

    # 1. 先提取人物软 Alpha（使用 Shot 2 清晰图），再辅助两段式人脸检测（全图 -> 头肩放大）
    fg_alpha = _segment_foreground(shot2.preview_bgr)
    face2 = _detect_face_rois(shot2.preview_bgr, fg_alpha=fg_alpha)
    if face2 is None:
        face2 = _detect_face_rois(_make_visual_lifted_copy(shot2.preview_bgr), fg_alpha=fg_alpha)
    if face2 is None:
        face2 = _fallback_face_rois(h, w)
        warnings.append({
            "code": "FACE_FALLBACK_BOX",
            "level": "warn",
            "title": "未检测到清晰正脸",
            "message": "自动人脸识别未命中（可能为特殊头饰/面具），已使用画面中上部兜底采样，请核对采样校验图。",
        })

    # Shot 1 临时提亮独立检测（仅用于定位坐标与评估位移，测光仍回原始线性 Y）
    s1_lifted = _make_visual_lifted_copy(shot1.preview_bgr)
    face1 = _detect_face_rois(s1_lifted, fg_alpha=fg_alpha)
    motion_shift_ratio = 0.0
    if face1 is not None and face2.detected:
        # 若尺寸不同先按比例换算
        h1, w1 = shot1.Y_lin_norm.shape
        dx = face1.center[0] / w1 - face2.center[0] / w
        dy = face1.center[1] / h1 - face2.center[1] / h
        motion_shift_ratio = float(math.hypot(dx, dy))
    else:
        face1 = face2  # 极暗回退至 Shot 2 掩膜

    # 2. 背景掩膜
    bg_mask2 = fg_alpha < 0.08
    if shot1.Y_lin_norm.shape != (h, w):
        bg_mask1 = cv2.resize(bg_mask2.astype(np.uint8), (shot1.Y_lin_norm.shape[1], shot1.Y_lin_norm.shape[0]), interpolation=cv2.INTER_NEAREST).astype(bool)
    else:
        bg_mask1 = bg_mask2

    # 3. 采样左右脸颊纯皮肤（对称 P50 中位数，避免分位数不对称虚高光比）
    l_mask2 = _poly_mask(h, w, face2.left_poly)
    r_mask2 = _poly_mask(h, w, face2.right_poly)
    h1, w1 = shot1.Y_lin_norm.shape
    l_poly1 = np.round(face1.left_poly.astype(np.float32) * np.array([w1 / w, h1 / h])).astype(np.int32) if face1 is face2 and (h1, w1) != (h, w) else face1.left_poly
    r_poly1 = np.round(face1.right_poly.astype(np.float32) * np.array([w1 / w, h1 / h])).astype(np.int32) if face1 is face2 and (h1, w1) != (h, w) else face1.right_poly
    l_mask1 = _poly_mask(h1, w1, l_poly1)
    r_mask1 = _poly_mask(h1, w1, r_poly1)

    l_amb = float(np.median(shot1.Y_lin_norm[l_mask1]))
    r_amb = float(np.median(shot1.Y_lin_norm[r_mask1]))
    l_tot = float(np.median(shot2.Y_lin_norm[l_mask2]))
    r_tot = float(np.median(shot2.Y_lin_norm[r_mask2]))

    # 自动判定受光侧（比较 Shot 2 - Shot 1 闪光增量）
    if (l_tot - l_amb) >= (r_tot - r_amb):
        key_side = "left"
        key_amb, key_tot, key_poly, key_mask2 = l_amb, l_tot, face2.left_poly, l_mask2
        shd_amb, shd_tot, shd_poly = r_amb, r_tot, face2.right_poly
        shadow_side = "right"
    else:
        key_side = "right"
        key_amb, key_tot, key_poly, key_mask2 = r_amb, r_tot, face2.right_poly, r_mask2
        shd_amb, shd_tot, shd_poly = l_amb, l_tot, face2.left_poly
        shadow_side = "left"

    key_clipped_pct = float(np.mean(shot2.clip_mask[key_mask2]) * 100.0)
    bg_clipped_pct = float(np.mean(shot2.clip_mask[bg_mask2]) * 100.0)

    # 4. 背景与轮廓环带
    bg_amb = _sample_bg_median(shot1.Y_lin_norm, bg_mask1)
    bg_tot = _sample_bg_median(shot2.Y_lin_norm, bg_mask2)

    rim_mask2 = _build_rim_mask(fg_alpha, face2.bbox, shadow_side, rim_side=rim_side)
    rim_mask1 = (
        cv2.resize(rim_mask2.astype(np.uint8), (w1, h1), interpolation=cv2.INTER_NEAREST).astype(bool)
        if (h1, w1) != (h, w)
        else rim_mask2
    )
    rim_amb = float(np.percentile(shot1.Y_lin_norm[rim_mask1], 90.0)) if rim_mask1.sum() > 0 else bg_amb
    rim_tot = float(np.percentile(shot2.Y_lin_norm[rim_mask2], 90.0)) if rim_mask2.sum() > 0 else bg_tot

    ev_str = lambda v: f"{math.log2(max(v, 1e-6)):+.2f}EV"
    labels = {
        "bg": f"BG {ev_str(bg_amb)}",
        "key": f"KEY {ev_str(key_tot)}",
        "shadow": f"SHD {ev_str(shd_tot)}",
        "rim": f"RIM {ev_str(rim_tot)}",
    }
    overlay_url, zoom_url = _draw_overlays(
        shot2.preview_bgr, bg_mask2, key_poly, shd_poly, rim_mask2, face2.bbox, labels
    )

    meas = MeasurementInput(
        bg_amb=bg_amb,
        shadow_amb=shd_amb,
        key_amb=key_amb,
        rim_amb=rim_amb,
        bg_tot=bg_tot,
        shadow_tot=shd_tot,
        key_tot=key_tot,
        rim_tot=rim_tot,
        exif=shot2.exif,
        exif_shot1=shot1.exif,
        exif_shot2=shot2.exif,
        key_clipped_pct=key_clipped_pct,
        bg_clipped_pct=bg_clipped_pct,
        motion_shift_ratio=motion_shift_ratio,
        source_format=shot2.source_format,
        key_side=key_side,
        extra_warnings=warnings,
    )
    return meas, overlay_url, zoom_url


def extract_single_measurement(
    img: DecodedImage,
    rim_side: str = "auto_opposite",
) -> tuple[dict[str, Any], str, str]:
    """单图诊断模式（用户仅有单张 A7C 原图时测出 4 区 EV、光比与叠加图）。"""
    h, w = img.Y_lin_norm.shape
    lifted = _make_visual_lifted_copy(img.preview_bgr)
    fg_alpha = _segment_foreground(lifted)
    face = _detect_face_rois(img.preview_bgr, fg_alpha=fg_alpha) or _detect_face_rois(lifted, fg_alpha=fg_alpha)
    warnings: list[dict[str, str]] = []
    if face is None:
        face = _fallback_face_rois(h, w)
        warnings.append({
            "code": "FACE_FALLBACK_BOX",
            "level": "warn",
            "title": "未检测到清晰正脸",
            "message": "自动人脸识别未命中，已使用画面中上部兜底采样。",
        })

    bg_mask = fg_alpha < 0.08
    l_mask = _poly_mask(h, w, face.left_poly)
    r_mask = _poly_mask(h, w, face.right_poly)

    l_val = float(np.median(img.Y_lin_norm[l_mask]))
    r_val = float(np.median(img.Y_lin_norm[r_mask]))
    if l_val >= r_val:
        key_side, shadow_side = "left", "right"
        key_val, shd_val, key_poly, shd_poly, key_mask = l_val, r_val, face.left_poly, face.right_poly, l_mask
    else:
        key_side, shadow_side = "right", "left"
        key_val, shd_val, key_poly, shd_poly, key_mask = r_val, l_val, face.right_poly, face.left_poly, r_mask

    bg_val = _sample_bg_median(img.Y_lin_norm, bg_mask)
    rim_mask = _build_rim_mask(fg_alpha, face.bbox, shadow_side, rim_side=rim_side)
    rim_val = float(np.percentile(img.Y_lin_norm[rim_mask], 90.0)) if rim_mask.sum() > 0 else bg_val
    key_clip = float(np.mean(img.clip_mask[key_mask]) * 100.0)

    ev_of = lambda v: round(math.log2(max(v, 1e-6)), 2)
    labels = {
        "bg": f"BG {ev_of(bg_val):+.2f}EV",
        "key": f"KEY {ev_of(key_val):+.2f}EV",
        "shadow": f"SHD {ev_of(shd_val):+.2f}EV",
        "rim": f"RIM {ev_of(rim_val):+.2f}EV",
    }
    # 若原图极暗，可视化底图使用适度提亮副本以便看清采样位置（测光值来自原始线性 RAW）
    overlay_url, zoom_url = _draw_overlays(
        lifted, bg_mask, key_poly, shd_poly, rim_mask, face.bbox, labels
    )

    data = {
        "bg_ev": ev_of(bg_val),
        "shadow_ev": ev_of(shd_val),
        "key_ev": ev_of(key_val),
        "rim_ev": ev_of(rim_val),
        "face_contrast": round(ev_of(key_val) - ev_of(shd_val), 2),
        "key_clipped_pct": round(key_clip, 2),
        "key_side": key_side,
        "source_format": img.source_format,
        "anchor_cwl": round(img.anchor_cwl, 5),
        "warnings": warnings,
        "exif": {
            "model": img.exif.model,
            "iso": int(round(img.exif.iso)),
            "shutter": img.exif.shutter,
            "aperture": round(img.exif.aperture, 1),
            "focal_length": round(img.exif.focal_length, 0),
        },
        "raw_vals": {
            "bg": bg_val,
            "shadow": shd_val,
            "key": key_val,
            "rim": rim_val,
        },
    }
    return data, overlay_url, zoom_url
