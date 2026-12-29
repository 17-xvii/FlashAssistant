"""全离线语义 ROI 提取（MediaPipe FaceLandmarker + RMBG-1.4 ONNX）：
- 侧躺旋转自检（0° / 90° / 270°）与坐标逆映射
- 双图微晃平移对齐（人脸位移优先 + 相位相关兜底）
- 脸颊抗刘海/鬓角假发/鼻翼油光纯皮肤净化（YCrCb 色度过滤 + 双端截尾）
- 轮廓光向内安全缩进防背景冲光渗边 + 增量优先采样 + 支持 same_as_key
- 全身景别上亮下暗均匀度诊断
- 手动 4 区归一化圆形 ROI 毫秒级重采样
"""

from __future__ import annotations

import base64
import math
from dataclasses import dataclass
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

# 采样区固定配色（BGR）
COL_BG = (255, 200, 0)
COL_KEY = (132, 220, 61)
COL_SHADOW = (61, 138, 255)
COL_RIM = (255, 77, 255)

# 两侧脸颊核心纯皮肤关键点索引
CHEEK_A_IDX = [50, 117, 118, 101, 205, 187, 123]
CHEEK_B_IDX = [280, 346, 347, 330, 425, 411, 352]
FACE_OVAL_IDX = [
    10, 338, 297, 332, 284, 251, 389, 356, 454, 323, 361, 288,
    397, 365, 379, 378, 400, 377, 152, 148, 176, 149, 150, 136,
    172, 58, 132, 93, 234, 127, 162, 21, 54, 103, 67, 109,
]

_FACE_TASK_PATH = PROJECT_ROOT / "models" / "face_landmarker.task"
_LOCAL_RMBG_PATH = PROJECT_ROOT / "models" / "rmbg-1.4.onnx"
_FACE_TASK_URL = "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task"

_face_landmarker: Optional[mp_vision.FaceLandmarker] = None
_rmbg_session: Optional[ort.InferenceSession] = None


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


def _map_pts_from_rotated(pts: np.ndarray, rot_deg: int, orig_w: int, orig_h: int) -> np.ndarray:
    """将顺时针旋转 rot_deg (90/270) 后图像中的坐标逆映射回原图坐标系。"""
    if rot_deg == 0:
        return pts
    out = np.empty_like(pts, dtype=np.int32)
    if rot_deg == 90:
        # 顺时针 90°: (x_orig, y_orig) -> (orig_h - 1 - y_orig, x_orig)
        # 逆映射: x_orig = y_rot, y_orig = orig_h - 1 - x_rot
        out[:, 0] = np.clip(pts[:, 1], 0, orig_w - 1)
        out[:, 1] = np.clip(orig_h - 1 - pts[:, 0], 0, orig_h - 1)
    elif rot_deg == 270:
        # 顺时针 270° (逆时针 90°): (x_orig, y_orig) -> (y_orig, orig_w - 1 - x_orig)
        # 逆映射: x_orig = orig_w - 1 - y_rot, y_orig = x_rot
        out[:, 0] = np.clip(orig_w - 1 - pts[:, 1], 0, orig_w - 1)
        out[:, 1] = np.clip(pts[:, 0], 0, orig_h - 1)
    else:
        out = pts.copy()
    return out


def _detect_face_upright(
    bgr_img: np.ndarray,
    fg_alpha: Optional[np.ndarray] = None,
) -> Optional[FaceROIs]:
    """正向两段式人脸检测（全图 -> 头肩放大）。"""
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

    # 第二段：基于前景掩膜裁切头肩上半身并放大检测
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
    boxes.append((int(w * 0.20), int(h * 0.10), int(w * 0.85), int(h * 0.50)))

    for cx1, cy1, cx2, cy2 in boxes:
        if cx2 - cx1 < 80 or cy2 - cy1 < 80:
            continue
        crop = bgr_img[cy1:cy2, cx1:cx2]
        cw0, ch0 = crop.shape[1], crop.shape[0]
        scale = max(1.0, 800.0 / max(cw0, ch0))
        if scale > 1.05:
            up = cv2.resize(crop, (int(round(cw0 * scale)), int(round(ch0 * scale))), interpolation=cv2.INTER_CUBIC)
            hit = run_on_crop(up, cx1, cy1, cw0 / up.shape[1], ch0 / up.shape[0])
        else:
            hit = run_on_crop(crop, cx1, cy1, 1.0, 1.0)
        if hit is not None:
            return hit
    return None


def _detect_face_rois(
    bgr_img: np.ndarray,
    fg_alpha: Optional[np.ndarray] = None,
    try_rotations: bool = True,
) -> Optional[FaceROIs]:
    """检测最大人脸；若未命中且允许旋转试探，自动尝试顺时针 90°/270°（兼容缺失 EXIF 方向位的横竖侧躺图）。"""
    hit = _detect_face_upright(bgr_img, fg_alpha=fg_alpha)
    if hit is not None or not try_rotations:
        return hit

    h, w = bgr_img.shape[:2]
    for rot_deg, rot_code in ((90, cv2.ROTATE_90_CLOCKWISE), (270, cv2.ROTATE_90_COUNTERCLOCKWISE)):
        r_img = cv2.rotate(bgr_img, rot_code)
        r_fg = cv2.rotate(fg_alpha, rot_code) if fg_alpha is not None else None
        r_hit = _detect_face_upright(r_img, fg_alpha=r_fg)
        if r_hit is not None:
            lp = _map_pts_from_rotated(r_hit.left_poly, rot_deg, w, h)
            rp = _map_pts_from_rotated(r_hit.right_poly, rot_deg, w, h)
            # 重新按原图 x 坐标区分左右脸颊
            if lp[:, 0].mean() > rp[:, 0].mean():
                lp, rp = rp, lp
            x1r, y1r, x2r, y2r = r_hit.bbox
            corners = np.array([[x1r, y1r], [x2r, y1r], [x2r, y2r], [x1r, y2r]], dtype=np.int32)
            mapped_c = _map_pts_from_rotated(corners, rot_deg, w, h)
            bx1 = max(0, int(mapped_c[:, 0].min()))
            by1 = max(0, int(mapped_c[:, 1].min()))
            bx2 = min(w, int(mapped_c[:, 0].max()))
            by2 = min(h, int(mapped_c[:, 1].max()))
            ctr_arr = _map_pts_from_rotated(
                np.array([[int(round(r_hit.center[0])), int(round(r_hit.center[1]))]], dtype=np.int32),
                rot_deg, w, h,
            )
            center = (float(ctr_arr[0, 0]), float(ctr_arr[0, 1]))
            return FaceROIs(left_poly=lp, right_poly=rp, center=center, bbox=(bx1, by1, bx2, by2), detected=True)
    return None


def _fallback_face_rois(h: int, w: int) -> FaceROIs:
    """极端未检出脸时的中上部兜底区域。"""
    cx, cy = int(w * 0.5), int(h * 0.30)
    dx, dy = int(w * 0.04), int(h * 0.03)
    left_poly = np.array([[cx - dx * 2, cy - dy], [cx - int(dx * 0.4), cy - dy], [cx - int(dx * 0.4), cy + dy], [cx - dx * 2, cy + dy]], dtype=np.int32)
    right_poly = np.array([[cx + int(dx * 0.4), cy - dy], [cx + dx * 2, cy - dy], [cx + dx * 2, cy + dy], [cx + int(dx * 0.4), cy + dy]], dtype=np.int32)
    return FaceROIs(left_poly=left_poly, right_poly=right_poly, center=(float(cx), float(cy)), bbox=(cx - dx * 3, cy - dy * 3, cx + dx * 3, cy + dy * 3), detected=False)


def _make_visual_lifted_copy(bgr: np.ndarray) -> np.ndarray:
    """仅用于暗图视觉检测与预览显示的临时提亮副本，绝对不用于测光。"""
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


def _circle_mask(h: int, w: int, roi: dict[str, float]) -> np.ndarray:
    cx = int(round(np.clip(float(roi.get("x", 0.5)), 0.0, 1.0) * (w - 1)))
    cy = int(round(np.clip(float(roi.get("y", 0.5)), 0.0, 1.0) * (h - 1)))
    rad = max(4, int(round(np.clip(float(roi.get("r", 0.05)), 0.01, 0.45) * min(h, w))))
    m = np.zeros((h, w), dtype=np.uint8)
    cv2.circle(m, (cx, cy), rad, 1, -1)
    return m.astype(bool)


def _shift_mask(mask: np.ndarray, dx: int, dy: int) -> np.ndarray:
    """将 bool 掩膜按 (dx, dy) 像素平移，越界填 False。"""
    if dx == 0 and dy == 0:
        return mask
    h, w = mask.shape[:2]
    m = np.float32([[1, 0, dx], [0, 1, dy]])
    shifted = cv2.warpAffine(mask.astype(np.uint8), m, (w, h), flags=cv2.INTER_NEAREST, borderValue=0)
    return shifted.astype(bool)


def _estimate_shift_phase(ref_bgr: np.ndarray, target_bgr: np.ndarray) -> tuple[int, int]:
    """当暗图人脸未命中时，用降采样灰度相位相关估计手持微小平移 (dx, dy)（映射到 target 尺寸）。"""
    th, tw = target_bgr.shape[:2]
    rh, rw = ref_bgr.shape[:2]
    sw = 192
    sh = max(64, int(round(sw * th / max(tw, 1))))
    g_ref = cv2.resize(cv2.cvtColor(ref_bgr, cv2.COLOR_BGR2GRAY), (sw, sh)).astype(np.float32)
    g_tgt = cv2.resize(cv2.cvtColor(target_bgr, cv2.COLOR_BGR2GRAY), (sw, sh)).astype(np.float32)
    # 轻量高斯去噪避免高 ISO 噪点干扰相关峰
    g_ref = cv2.GaussianBlur(g_ref, (5, 5), 0)
    g_tgt = cv2.GaussianBlur(g_tgt, (5, 5), 0)
    try:
        (sdx, sdy), resp = cv2.phaseCorrelate(g_ref, g_tgt)
    except Exception:
        return 0, 0
    if resp < 0.08:
        return 0, 0
    dx = int(round(sdx * (tw / sw)))
    dy = int(round(sdy * (th / sh)))
    max_dx = int(tw * 0.06)
    max_dy = int(th * 0.06)
    if abs(dx) > max_dx or abs(dy) > max_dy:
        return 0, 0
    return dx, dy


def _sample_clean_skin(Y_arr: np.ndarray, bgr_arr: np.ndarray, mask: np.ndarray) -> float:
    """纯皮肤抗刘海/鬓角假发/鼻翼油光净化采样：
    1. 在 YCrCb 色度空间过滤明显偏离脸颊中位色度的非肤色像素（黑发/彩发/饰品边）；
    2. 对线性亮度做双端截尾（去最低 15% 暗影/发丝与最高 10% 鼻翼油光）后取中位数。
    """
    y_vals = Y_arr[mask]
    if y_vals.size == 0:
        return 0.1
    if y_vals.size < 25:
        return float(np.median(y_vals))

    bgr_vals = bgr_arr[mask].reshape(-1, 1, 3)
    ycrcb = cv2.cvtColor(bgr_vals, cv2.COLOR_BGR2YCrCb).reshape(-1, 3).astype(np.float32)
    cr = ycrcb[:, 1]
    cb = ycrcb[:, 2]
    luma8 = ycrcb[:, 0]

    # 先按中等亮度像素取核心色度参考，防止极黑刘海带偏中位色度
    bright_keep = luma8 >= np.percentile(luma8, 25.0)
    cr_ref = float(np.median(cr[bright_keep])) if bright_keep.sum() >= 10 else float(np.median(cr))
    cb_ref = float(np.median(cb[bright_keep])) if bright_keep.sum() >= 10 else float(np.median(cb))

    chroma_dist = np.hypot(cr - cr_ref, cb - cb_ref)
    skin_keep = (chroma_dist <= 16.0) & (luma8 >= 12.0)

    filtered = y_vals[skin_keep] if skin_keep.sum() >= 20 else y_vals

    # 双端截尾：剔除底部 15%（发丝/阴影）与顶部 10%（油光高光点）
    if filtered.size >= 20:
        lo = float(np.percentile(filtered, 15.0))
        hi = float(np.percentile(filtered, 90.0))
        trimmed = filtered[(filtered >= lo) & (filtered <= hi)]
        if trimmed.size >= 10:
            return float(np.median(trimmed))
    return float(np.median(filtered))


def _resolve_rim_target_side(key_side: str, shadow_side: str, rim_side: str) -> str:
    if rim_side == "same_as_key":
        return key_side
    if rim_side in ("left", "right"):
        return rim_side
    return shadow_side


def _build_rim_mask(
    fg_alpha: np.ndarray,
    face_bbox: tuple[int, int, int, int],
    key_side: str,
    shadow_side: str,
    rim_side: str = "auto_opposite",
) -> np.ndarray:
    """构建向内安全缩进的单边上半身边缘轮廓环带，避开抠图外缘沾到的背景冲光。"""
    h, w = fg_alpha.shape
    fg_bin = (fg_alpha > 0.55).astype(np.uint8)
    min_dim = min(h, w)

    # 第一步：内缩 2~4px 避开外缘背景冲光渗边
    inset_k = max(3, int(round(min_dim * 0.004)) | 1)
    eroded_inset = cv2.erode(fg_bin, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (inset_k, inset_k)))
    # 第二步：继续腐蚀出安全轮廓环带
    band_k = max(7, int(round(min_dim * 0.013)) | 1)
    eroded_inner = cv2.erode(eroded_inset, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (band_k, band_k)))
    ring = (eroded_inset == 1) & (eroded_inner == 0)

    # 回退：若极端细小前景内缩后无像素，则退回单层腐蚀
    if ring.sum() < 80:
        ek = max(5, int(round(min_dim * 0.012)) | 1)
        eroded = cv2.erode(fg_bin, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ek, ek)))
        ring = (fg_bin == 1) & (eroded == 0)

    x1, y1, x2, y2 = face_bbox
    fcx = 0.5 * (x1 + x2)
    fh = max(60, y2 - y1)
    y_top = max(0, int(y1 - fh * 0.8))
    y_bot = min(h, int(y2 + fh * 1.6))

    target_side = _resolve_rim_target_side(key_side, shadow_side, rim_side)
    spatial = np.zeros((h, w), dtype=bool)
    if target_side == "right":
        spatial[y_top:y_bot, int(fcx):] = True
    else:
        spatial[y_top:y_bot, :int(fcx)] = True

    out = ring & spatial
    if out.sum() < 60:
        spatial_all = np.zeros((h, w), dtype=bool)
        spatial_all[y_top:y_bot, :] = True
        out = ring & spatial_all
    return out


def _sample_rim_pair_robust(
    y1: np.ndarray,
    clip1: np.ndarray,
    mask1: np.ndarray,
    y2: np.ndarray,
    mask2: np.ndarray,
    fallback_amb: float,
    fallback_tot: float,
) -> tuple[float, float]:
    """双图轮廓增量优先采样：过滤关闪时已爆亮/无增量的背景冲光渗边像素。"""
    # 若两图掩膜尺寸不一致，统一对齐到 y2 坐标后再成对取值
    if mask1.shape != mask2.shape:
        m_amb = y1[mask1]
        m_tot = y2[mask2]
        if m_amb.size < 20 or m_tot.size < 20:
            return fallback_amb, fallback_tot
        return float(np.percentile(m_amb, 85.0)), float(np.percentile(m_tot, 85.0))

    vals2 = y2[mask2]
    vals1 = y1[mask1]
    if vals2.size < 20 or vals1.size != vals2.size:
        return fallback_amb, fallback_tot

    c1 = clip1[mask1]
    thr_hi1 = float(np.percentile(vals1, 92.0))
    delta = vals2 - vals1
    # 剔除关闪已饱和，或关闪就极亮且开闪几乎没变亮（背景冲光渗边）的像素
    flare_bad = c1 | ((vals1 > thr_hi1) & (delta < 0.05 * np.maximum(vals1, 1e-4)))
    valid = ~flare_bad
    if valid.sum() < 15:
        valid = np.ones_like(vals2, dtype=bool)

    v1_ok = vals1[valid]
    v2_ok = vals2[valid]
    d_ok = v2_ok - v1_ok
    # 取受轮廓闪光增量最显著的前 30% 像素中位数（同步取同位置环境值）
    top_thr = float(np.percentile(d_ok, 70.0))
    top_sel = d_ok >= top_thr
    if top_sel.sum() >= 8 and float(np.median(d_ok[top_sel])) > 0.02 * max(float(np.median(v1_ok[top_sel])), 1e-4):
        return float(np.median(v1_ok[top_sel])), float(np.median(v2_ok[top_sel]))
    # 无显著增量时回退 P85，让求解器正常触发漏闪提醒
    return float(np.percentile(v1_ok, 85.0)), float(np.percentile(v2_ok, 85.0))


def _sample_bg_median(Y_arr: np.ndarray, bg_mask: np.ndarray) -> float:
    """保留全部背景（含黑棚顶），仅剔除最高 5% 极亮射灯灯珠后取中位数。"""
    vals = Y_arr[bg_mask]
    if vals.size < 50:
        vals = Y_arr.ravel()
    thr = np.percentile(vals, 95.0)
    trimmed = vals[vals <= thr]
    return float(np.median(trimmed)) if trimmed.size > 0 else float(np.median(vals))


def _check_top_to_bottom_falloff(
    fg_alpha: np.ndarray,
    y_arr: np.ndarray,
    key_tot: float,
) -> Optional[dict[str, str]]:
    """仅当全身/七分身时诊断是否灯怼太近导致严重上亮下暗。"""
    ys, _ = np.where(fg_alpha > 0.5)
    if ys.size < 1000:
        return None
    h = fg_alpha.shape[0]
    fy1, fy2 = int(ys.min()), int(ys.max())
    fh = fy2 - fy1
    if fh / max(h, 1) < 0.50:
        return None
    low_y1 = int(fy1 + fh * 0.55)
    low_y2 = int(fy1 + fh * 0.82)
    low_mask = np.zeros_like(fg_alpha, dtype=bool)
    low_mask[low_y1:low_y2, :] = fg_alpha[low_y1:low_y2, :] > 0.5
    if low_mask.sum() < 400:
        return None
    low_p75 = float(np.percentile(y_arr[low_mask], 75.0))
    low_ev = math.log2(max(low_p75, 1e-6))
    key_ev = math.log2(max(key_tot, 1e-6))
    # 排掉纯黑裙子底噪（低于 -3.5 EV 视为本身吸光材质）
    if low_ev > -3.5 and (key_ev - low_ev) > 1.8:
        return {
            "code": "UNEVEN_TOP_TO_BOTTOM",
            "level": "info",
            "title": "上下受光落差偏大",
            "message": (
                f"检测到上半身亮颊明显亮于下半身（差 {key_ev - low_ev:.1f} EV）。"
                "拍全身建议主光退远半步（约 1.4×）并加功率，同时将灯头瞄胸口羽化照脸。"
            ),
        }
    return None


def _mask_to_norm_roi(mask: np.ndarray, default_x: float, default_y: float, default_r: float) -> dict[str, float]:
    ys, xs = np.where(mask)
    if xs.size == 0:
        return {"x": round(default_x, 4), "y": round(default_y, 4), "r": round(default_r, 4)}
    h, w = mask.shape[:2]
    cx = float(np.mean(xs)) / max(w - 1, 1)
    cy = float(np.mean(ys)) / max(h - 1, 1)
    eq_r = math.sqrt(float(xs.size) / math.pi) / max(min(h, w), 1)
    return {
        "x": round(float(np.clip(cx, 0.03, 0.97)), 4),
        "y": round(float(np.clip(cy, 0.03, 0.97)), 4),
        "r": round(float(np.clip(eq_r, 0.025, 0.16)), 4),
    }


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

    bg_layer = vis.copy()
    bg_layer[bg_mask] = (
        vis[bg_mask].astype(np.float32) * 0.80 + np.array(COL_BG, dtype=np.float32) * 0.20
    ).astype(np.uint8)
    vis = bg_layer

    vis[rim_mask] = (
        vis[rim_mask].astype(np.float32) * 0.35 + np.array(COL_RIM, dtype=np.float32) * 0.65
    ).astype(np.uint8)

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


def _draw_circle_overlays(
    base_bgr: np.ndarray,
    rois: dict[str, dict[str, float]],
    labels: dict[str, str],
) -> tuple[str, str]:
    """根据用户手动框定的 4 个归一化圆圈绘制校验叠加图与面部特写。"""
    vis = base_bgr.copy()
    h, w = vis.shape[:2]
    min_dim = min(h, w)

    mapping = [
        ("bg", COL_BG),
        ("rim", COL_RIM),
        ("key", COL_KEY),
        ("shadow", COL_SHADOW),
    ]
    pts_face = []
    for k, col in mapping:
        r_obj = rois.get(k) or {"x": 0.5, "y": 0.5, "r": 0.06}
        cx = int(round(np.clip(float(r_obj["x"]), 0.0, 1.0) * (w - 1)))
        cy = int(round(np.clip(float(r_obj["y"]), 0.0, 1.0) * (h - 1)))
        rad = max(6, int(round(np.clip(float(r_obj["r"]), 0.01, 0.45) * min_dim)))
        sub = vis.copy()
        cv2.circle(sub, (cx, cy), rad, col, -1)
        cv2.addWeighted(sub, 0.28, vis, 0.72, 0, vis)
        cv2.circle(vis, (cx, cy), rad, col, max(2, int(min_dim * 0.003)), cv2.LINE_AA)
        if k in ("key", "shadow"):
            pts_face.append((cx - rad, cy - rad, cx + rad, cy + rad))

    if pts_face:
        x1 = min(p[0] for p in pts_face)
        y1 = min(p[1] for p in pts_face)
        x2 = max(p[2] for p in pts_face)
        y2 = max(p[3] for p in pts_face)
        pad = max(48, int((x2 - x1) * 0.6))
        zoom = vis[max(0, y1 - pad):min(h, y2 + pad), max(0, x1 - pad):min(w, x2 + pad)].copy()
    else:
        zoom = vis.copy()

    font = cv2.FONT_HERSHEY_SIMPLEX
    fs = max(0.55, min_dim / 1700.0)
    thk = max(1, int(round(fs * 2.5)))
    for k, col in mapping:
        r_obj = rois.get(k) or {"x": 0.5, "y": 0.5, "r": 0.06}
        cx = int(round(np.clip(float(r_obj["x"]), 0.0, 1.0) * (w - 1)))
        cy = int(round(np.clip(float(r_obj["y"]), 0.0, 1.0) * (h - 1)))
        rad = max(6, int(round(np.clip(float(r_obj["r"]), 0.01, 0.45) * min_dim)))
        text = labels.get(k, k.upper())
        (tw, th), _ = cv2.getTextSize(text, font, fs, thk)
        tx = max(8, min(w - tw - 14, cx - tw // 2))
        ty = max(th + 10, min(h - 10, cy - rad - 10 if cy > rad + th + 20 else cy + rad + th + 12))
        cv2.rectangle(vis, (tx - 6, ty - th - 6), (tx + tw + 6, ty + 6), (15, 17, 21), -1)
        cv2.rectangle(vis, (tx - 6, ty - th - 6), (tx + tw + 6, ty + 6), col, 1)
        cv2.putText(vis, text, (tx, ty), font, fs, col, thk, cv2.LINE_AA)

    return _encode_jpg_data_url(vis, 1280, 88), _encode_jpg_data_url(zoom, 960, 90)


def extract_pair_measurement(
    shot1: DecodedImage,
    shot2: DecodedImage,
    rim_side: str = "auto_opposite",
) -> tuple[MeasurementInput, str, str, dict[str, Any]]:
    """双图语义采样与解耦前标量提取。
    返回 (MeasurementInput, overlay_url, zoom_url, extra_meta)，
    extra_meta 包含 clean_preview_image / rois / shift_px。
    """
    h, w = shot2.Y_lin_norm.shape
    h1, w1 = shot1.Y_lin_norm.shape
    warnings: list[dict[str, str]] = []

    vis_s2 = _make_visual_lifted_copy(shot2.preview_bgr)
    fg_alpha = _segment_foreground(vis_s2)
    face2 = _detect_face_rois(shot2.preview_bgr, fg_alpha=fg_alpha, try_rotations=True)
    if face2 is None:
        face2 = _detect_face_rois(vis_s2, fg_alpha=fg_alpha, try_rotations=True)
    if face2 is None:
        face2 = _fallback_face_rois(h, w)
        warnings.append({
            "code": "FACE_FALLBACK_BOX",
            "level": "warn",
            "title": "未检测到清晰正脸",
            "message": "自动人脸识别未命中（可能为特殊头饰/面具），已使用画面中上部兜底采样，建议点「手动框定」微调。",
        })

    # Shot 1 临时提亮独立检测 + 计算像素平移 (dx, dy)
    s1_lifted = _make_visual_lifted_copy(shot1.preview_bgr)
    fg_for_s1 = cv2.resize(fg_alpha, (w1, h1), interpolation=cv2.INTER_LINEAR) if (h1, w1) != (h, w) else fg_alpha
    face1 = _detect_face_rois(s1_lifted, fg_alpha=fg_for_s1, try_rotations=True)

    motion_shift_ratio = 0.0
    if face1 is not None and face2.detected:
        f2x_in_s1 = face2.center[0] * (w1 / w)
        f2y_in_s1 = face2.center[1] * (h1 / h)
        dx = int(round(face1.center[0] - f2x_in_s1))
        dy = int(round(face1.center[1] - f2y_in_s1))
        motion_shift_ratio = float(math.hypot(dx / max(w1, 1), dy / max(h1, 1)))
    else:
        dx, dy = _estimate_shift_phase(vis_s2, s1_lifted)
        motion_shift_ratio = float(math.hypot(dx / max(w1, 1), dy / max(h1, 1)))
        face1 = None

    # 2. 背景掩膜（保留棚顶，按位移对齐 Shot 1）
    bg_mask2 = fg_alpha < 0.08
    bg_base1 = cv2.resize(bg_mask2.astype(np.uint8), (w1, h1), interpolation=cv2.INTER_NEAREST).astype(bool) if (h1, w1) != (h, w) else bg_mask2
    bg_mask1 = _shift_mask(bg_base1, dx, dy)

    # 3. 纯皮肤脸颊采样（YCrCb 去刘海/鬓角 + 双端截尾）
    l_mask2 = _poly_mask(h, w, face2.left_poly)
    r_mask2 = _poly_mask(h, w, face2.right_poly)
    if face1 is not None:
        l_mask1 = _poly_mask(h1, w1, face1.left_poly)
        r_mask1 = _poly_mask(h1, w1, face1.right_poly)
    else:
        l_base1 = cv2.resize(l_mask2.astype(np.uint8), (w1, h1), interpolation=cv2.INTER_NEAREST).astype(bool) if (h1, w1) != (h, w) else l_mask2
        r_base1 = cv2.resize(r_mask2.astype(np.uint8), (w1, h1), interpolation=cv2.INTER_NEAREST).astype(bool) if (h1, w1) != (h, w) else r_mask2
        l_mask1 = _shift_mask(l_base1, dx, dy)
        r_mask1 = _shift_mask(r_base1, dx, dy)

    l_amb = _sample_clean_skin(shot1.Y_lin_norm, s1_lifted, l_mask1)
    r_amb = _sample_clean_skin(shot1.Y_lin_norm, s1_lifted, r_mask1)
    l_tot = _sample_clean_skin(shot2.Y_lin_norm, vis_s2, l_mask2)
    r_tot = _sample_clean_skin(shot2.Y_lin_norm, vis_s2, r_mask2)

    if (l_tot - l_amb) >= (r_tot - r_amb):
        key_side, shadow_side = "left", "right"
        key_amb, key_tot, key_poly, key_mask2 = l_amb, l_tot, face2.left_poly, l_mask2
        shd_amb, shd_tot, shd_poly, shd_mask2 = r_amb, r_tot, face2.right_poly, r_mask2
    else:
        key_side, shadow_side = "right", "left"
        key_amb, key_tot, key_poly, key_mask2 = r_amb, r_tot, face2.right_poly, r_mask2
        shd_amb, shd_tot, shd_poly, shd_mask2 = l_amb, l_tot, face2.left_poly, l_mask2

    key_clipped_pct = float(np.mean(shot2.clip_mask[key_mask2]) * 100.0)
    bg_clipped_pct = float(np.mean(shot2.clip_mask[bg_mask2]) * 100.0)

    # 4. 背景与向内缩进防冲光的单边轮廓环带（平移对齐 Shot 1）
    bg_amb = _sample_bg_median(shot1.Y_lin_norm, bg_mask1)
    bg_tot = _sample_bg_median(shot2.Y_lin_norm, bg_mask2)

    rim_mask2 = _build_rim_mask(fg_alpha, face2.bbox, key_side, shadow_side, rim_side=rim_side)
    rim_base1 = cv2.resize(rim_mask2.astype(np.uint8), (w1, h1), interpolation=cv2.INTER_NEAREST).astype(bool) if (h1, w1) != (h, w) else rim_mask2
    rim_mask1 = _shift_mask(rim_base1, dx, dy)
    rim_amb, rim_tot = _sample_rim_pair_robust(
        shot1.Y_lin_norm, shot1.clip_mask, rim_mask1,
        shot2.Y_lin_norm, rim_mask2,
        fallback_amb=bg_amb, fallback_tot=bg_tot,
    )

    # 5. 全身景别上亮下暗均匀度诊断
    falloff_warn = _check_top_to_bottom_falloff(fg_alpha, shot2.Y_lin_norm, key_tot)
    if falloff_warn is not None:
        warnings.append(falloff_warn)

    ev_str = lambda v: f"{math.log2(max(v, 1e-6)):+.2f}EV"
    labels = {
        "bg": f"BG {ev_str(bg_amb)}",
        "key": f"KEY {ev_str(key_tot)}",
        "shadow": f"SHD {ev_str(shd_tot)}",
        "rim": f"RIM {ev_str(rim_tot)}",
    }
    overlay_url, zoom_url = _draw_overlays(
        vis_s2, bg_mask2, key_poly, shd_poly, rim_mask2, face2.bbox, labels
    )
    clean_url = _encode_jpg_data_url(vis_s2, 1280, 86)

    # 计算初始归一化 4 个圆形 ROI，供手动框定弹窗直接对齐当前自动结果
    bg_roi = {"x": 0.50, "y": 0.14, "r": 0.10}
    ys_bg, xs_bg = np.where(bg_mask2[:max(1, int(h * 0.35)), :])
    if xs_bg.size > 100:
        bg_roi = {
            "x": round(float(np.clip(np.mean(xs_bg) / max(w - 1, 1), 0.08, 0.92)), 4),
            "y": round(float(np.clip(np.mean(ys_bg) / max(h - 1, 1), 0.08, 0.35)), 4),
            "r": 0.10,
        }
    rois = {
        "bg": bg_roi,
        "key": _mask_to_norm_roi(key_mask2, 0.42, 0.30, 0.05),
        "shadow": _mask_to_norm_roi(shd_mask2, 0.58, 0.30, 0.05),
        "rim": _mask_to_norm_roi(rim_mask2, 0.65 if key_side == "left" else 0.35, 0.25, 0.055),
    }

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
    extra = {
        "clean_preview_image": clean_url,
        "rois": rois,
        "shift_px": [dx, dy],
    }
    return meas, overlay_url, zoom_url, extra


def resample_pair_manual(
    shot1: DecodedImage,
    shot2: DecodedImage,
    rois: dict[str, dict[str, float]],
    shift_px: tuple[int, int] = (0, 0),
    key_side: str = "left",
    motion_shift_ratio: float = 0.0,
) -> tuple[MeasurementInput, str, str]:
    """按用户手动框定的 4 个归一化圆形 ROI 从内存线性 RAW 毫秒级重采样。"""
    h, w = shot2.Y_lin_norm.shape
    h1, w1 = shot1.Y_lin_norm.shape
    dx, dy = int(shift_px[0]), int(shift_px[1])

    def build_pair_masks(name: str):
        r = rois.get(name) or {"x": 0.5, "y": 0.5, "r": 0.06}
        m2 = _circle_mask(h, w, r)
        m1_base = _circle_mask(h1, w1, r)
        m1 = _shift_mask(m1_base, dx, dy)
        if m1.sum() < 10:
            m1 = m1_base
        return m1, m2

    bg_m1, bg_m2 = build_pair_masks("bg")
    key_m1, key_m2 = build_pair_masks("key")
    shd_m1, shd_m2 = build_pair_masks("shadow")
    rim_m1, rim_m2 = build_pair_masks("rim")

    vis_s2 = _make_visual_lifted_copy(shot2.preview_bgr)
    s1_lifted = _make_visual_lifted_copy(shot1.preview_bgr)

    bg_amb = _sample_bg_median(shot1.Y_lin_norm, bg_m1)
    bg_tot = _sample_bg_median(shot2.Y_lin_norm, bg_m2)
    key_amb = _sample_clean_skin(shot1.Y_lin_norm, s1_lifted, key_m1)
    key_tot = _sample_clean_skin(shot2.Y_lin_norm, vis_s2, key_m2)
    shd_amb = _sample_clean_skin(shot1.Y_lin_norm, s1_lifted, shd_m1)
    shd_tot = _sample_clean_skin(shot2.Y_lin_norm, vis_s2, shd_m2)
    rim_amb = float(np.percentile(shot1.Y_lin_norm[rim_m1], 85.0)) if rim_m1.sum() >= 10 else bg_amb
    rim_tot = float(np.percentile(shot2.Y_lin_norm[rim_m2], 85.0)) if rim_m2.sum() >= 10 else bg_tot

    key_clipped_pct = float(np.mean(shot2.clip_mask[key_m2]) * 100.0) if key_m2.sum() > 0 else 0.0
    bg_clipped_pct = float(np.mean(shot2.clip_mask[bg_m2]) * 100.0) if bg_m2.sum() > 0 else 0.0

    ev_str = lambda v: f"{math.log2(max(v, 1e-6)):+.2f}EV"
    labels = {
        "bg": f"BG {ev_str(bg_amb)}",
        "key": f"KEY {ev_str(key_tot)}",
        "shadow": f"SHD {ev_str(shd_tot)}",
        "rim": f"RIM {ev_str(rim_tot)}",
    }
    ov_url, zoom_url = _draw_circle_overlays(vis_s2, rois, labels)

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
        extra_warnings=[{
            "code": "MANUAL_ROI_APPLIED",
            "level": "info",
            "title": "已按手动框定重算",
            "message": "当前结果基于你手动调整的 4 个采样区域从原始线性像素精确重算。",
        }],
    )
    return meas, ov_url, zoom_url


def extract_single_measurement(
    img: DecodedImage,
    rim_side: str = "auto_opposite",
) -> tuple[dict[str, Any], str, str, dict[str, Any]]:
    """单图诊断模式（返回 extra_meta 含 clean_preview_image / rois）。"""
    h, w = img.Y_lin_norm.shape
    lifted = _make_visual_lifted_copy(img.preview_bgr)
    fg_alpha = _segment_foreground(lifted)
    face = _detect_face_rois(img.preview_bgr, fg_alpha=fg_alpha, try_rotations=True) or _detect_face_rois(lifted, fg_alpha=fg_alpha, try_rotations=True)
    warnings: list[dict[str, str]] = []
    if face is None:
        face = _fallback_face_rois(h, w)
        warnings.append({
            "code": "FACE_FALLBACK_BOX",
            "level": "warn",
            "title": "未检测到清晰正脸",
            "message": "自动人脸识别未命中，已使用画面中上部兜底采样，建议点「手动框定」微调。",
        })

    bg_mask = fg_alpha < 0.08
    l_mask = _poly_mask(h, w, face.left_poly)
    r_mask = _poly_mask(h, w, face.right_poly)

    l_val = _sample_clean_skin(img.Y_lin_norm, lifted, l_mask)
    r_val = _sample_clean_skin(img.Y_lin_norm, lifted, r_mask)
    if l_val >= r_val:
        key_side, shadow_side = "left", "right"
        key_val, shd_val, key_poly, shd_poly, key_mask, shd_mask = l_val, r_val, face.left_poly, face.right_poly, l_mask, r_mask
    else:
        key_side, shadow_side = "right", "left"
        key_val, shd_val, key_poly, shd_poly, key_mask, shd_mask = r_val, l_val, face.right_poly, face.left_poly, r_mask, l_mask

    bg_val = _sample_bg_median(img.Y_lin_norm, bg_mask)
    rim_mask = _build_rim_mask(fg_alpha, face.bbox, key_side, shadow_side, rim_side=rim_side)
    rim_val = float(np.percentile(img.Y_lin_norm[rim_mask], 88.0)) if rim_mask.sum() > 0 else bg_val
    key_clip = float(np.mean(img.clip_mask[key_mask]) * 100.0)

    falloff_warn = _check_top_to_bottom_falloff(fg_alpha, img.Y_lin_norm, key_val)
    if falloff_warn is not None:
        warnings.append(falloff_warn)

    ev_of = lambda v: round(math.log2(max(v, 1e-6)), 2)
    labels = {
        "bg": f"BG {ev_of(bg_val):+.2f}EV",
        "key": f"KEY {ev_of(key_val):+.2f}EV",
        "shadow": f"SHD {ev_of(shd_val):+.2f}EV",
        "rim": f"RIM {ev_of(rim_val):+.2f}EV",
    }
    overlay_url, zoom_url = _draw_overlays(lifted, bg_mask, key_poly, shd_poly, rim_mask, face.bbox, labels)
    clean_url = _encode_jpg_data_url(lifted, 1280, 86)

    bg_roi = {"x": 0.50, "y": 0.14, "r": 0.10}
    ys_bg, xs_bg = np.where(bg_mask[:max(1, int(h * 0.35)), :])
    if xs_bg.size > 100:
        bg_roi = {
            "x": round(float(np.clip(np.mean(xs_bg) / max(w - 1, 1), 0.08, 0.92)), 4),
            "y": round(float(np.clip(np.mean(ys_bg) / max(h - 1, 1), 0.08, 0.35)), 4),
            "r": 0.10,
        }
    rois = {
        "bg": bg_roi,
        "key": _mask_to_norm_roi(key_mask, 0.42, 0.30, 0.05),
        "shadow": _mask_to_norm_roi(shd_mask, 0.58, 0.30, 0.05),
        "rim": _mask_to_norm_roi(rim_mask, 0.65 if key_side == "left" else 0.35, 0.25, 0.055),
    }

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
        "raw_vals": {"bg": bg_val, "shadow": shd_val, "key": key_val, "rim": rim_val},
    }
    extra = {"clean_preview_image": clean_url, "rois": rois, "shift_px": [0, 0]}
    return data, overlay_url, zoom_url, extra


def resample_single_manual(
    img: DecodedImage,
    rois: dict[str, dict[str, float]],
    key_side: str = "left",
) -> tuple[dict[str, Any], str, str]:
    """按用户手动框定的 4 个归一化圆形 ROI 重采样单图。"""
    h, w = img.Y_lin_norm.shape
    lifted = _make_visual_lifted_copy(img.preview_bgr)
    bg_m = _circle_mask(h, w, rois.get("bg") or {"x": 0.5, "y": 0.14, "r": 0.10})
    key_m = _circle_mask(h, w, rois.get("key") or {"x": 0.42, "y": 0.30, "r": 0.05})
    shd_m = _circle_mask(h, w, rois.get("shadow") or {"x": 0.58, "y": 0.30, "r": 0.05})
    rim_m = _circle_mask(h, w, rois.get("rim") or {"x": 0.65, "y": 0.25, "r": 0.055})

    bg_val = _sample_bg_median(img.Y_lin_norm, bg_m)
    key_val = _sample_clean_skin(img.Y_lin_norm, lifted, key_m)
    shd_val = _sample_clean_skin(img.Y_lin_norm, lifted, shd_m)
    rim_val = float(np.percentile(img.Y_lin_norm[rim_m], 85.0)) if rim_m.sum() >= 10 else bg_val
    key_clip = float(np.mean(img.clip_mask[key_m]) * 100.0) if key_m.sum() > 0 else 0.0

    ev_of = lambda v: round(math.log2(max(v, 1e-6)), 2)
    labels = {
        "bg": f"BG {ev_of(bg_val):+.2f}EV",
        "key": f"KEY {ev_of(key_val):+.2f}EV",
        "shadow": f"SHD {ev_of(shd_val):+.2f}EV",
        "rim": f"RIM {ev_of(rim_val):+.2f}EV",
    }
    ov_url, zoom_url = _draw_circle_overlays(lifted, rois, labels)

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
        "warnings": [{
            "code": "MANUAL_ROI_APPLIED",
            "level": "info",
            "title": "已按手动框定重算",
            "message": "当前结果基于你手动调整的 4 个采样区域精确重算。",
        }],
        "exif": {
            "model": img.exif.model,
            "iso": int(round(img.exif.iso)),
            "shutter": img.exif.shutter,
            "aperture": round(img.exif.aperture, 1),
            "focal_length": round(img.exif.focal_length, 0),
        },
        "raw_vals": {"bg": bg_val, "shadow": shd_val, "key": key_val, "rim": rim_val},
    }
    return data, ov_url, zoom_url
