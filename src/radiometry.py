"""RAW / JPG 线性光度解码、EXIF 提取、自动判别 Shot 1/2 与灰卡标定。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

import cv2
import exifread
import numpy as np
import rawpy
from PIL import Image, ImageOps

from src.config import load_calibrations, save_calibration
from src.solver import ExifInfo, parse_shutter

RAW_EXTENSIONS = {".arw", ".cr2", ".cr3", ".nef", ".dng", ".raf", ".rw2", ".orf", ".pef"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


@dataclass
class DecodedImage:
    filename: str
    is_raw: bool
    source_format: str
    rgb_lin_norm: np.ndarray   # 线性相对光强 RGB（0 EV = 1.0，允许高光 > 1.0）
    Y_lin_norm: np.ndarray     # 线性亮度 Y（0 EV = 1.0）
    clip_mask: np.ndarray      # 高光截断 bool 掩膜
    preview_bgr: np.ndarray    # 8-bit BGR 可视化与视觉模型检测用图（对齐方向）
    exif: ExifInfo
    anchor_cwl: float
    cwl_scale: float


def _srgb_to_linear(arr: np.ndarray) -> np.ndarray:
    x = np.clip(arr.astype(np.float32) / 255.0, 0.0, 1.0)
    return np.where(x <= 0.04045, x / 12.92, np.power((x + 0.055) / 1.055, 2.4)).astype(np.float32)


def _linear_to_srgb_u8(rgb_lin: np.ndarray) -> np.ndarray:
    x = np.clip(rgb_lin, 0.0, 1.0)
    s = np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(np.maximum(x, 1e-10), 1.0 / 2.4) - 0.055)
    return np.round(np.clip(s, 0.0, 1.0) * 255.0).astype(np.uint8)


def luma(rgb: np.ndarray) -> np.ndarray:
    return (0.2126 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.0722 * rgb[..., 2]).astype(np.float32)


def _parse_ratio(tag_val: Any) -> Optional[float]:
    if tag_val is None:
        return None
    try:
        vals = getattr(tag_val, "values", None)
        if vals and len(vals) > 0:
            v = vals[0]
            if hasattr(v, "num") and hasattr(v, "den") and v.den != 0:
                return float(v.num) / float(v.den)
            return float(v)
        s = str(tag_val).strip()
        if "/" in s:
            a, b = s.split("/", 1)
            return float(a) / float(b)
        return float(s)
    except Exception:
        return None


def read_exif_bytes(data: bytes, fallback_model: str = "Sony A7C") -> ExifInfo:
    info = ExifInfo(model=fallback_model)
    try:
        tags = exifread.process_file(BytesIO(data), details=False)
        model = str(tags.get("Image Model", "")).strip()
        make = str(tags.get("Image Make", "")).strip()
        if model:
            info.model = f"{make} {model}".strip() if make and make.lower() not in model.lower() else model
        iso = _parse_ratio(tags.get("EXIF ISOSpeedRatings") or tags.get("EXIF PhotographicSensitivity"))
        if iso and iso > 0:
            info.iso = float(iso)
        et = _parse_ratio(tags.get("EXIF ExposureTime"))
        if et and et > 0:
            info.shutter = float(et)
        fn = _parse_ratio(tags.get("EXIF FNumber"))
        if fn and fn > 0:
            info.aperture = float(fn)
        fl = _parse_ratio(tags.get("EXIF FocalLength"))
        if fl and fl > 0:
            info.focal_length = float(fl)
    except Exception:
        pass
    return info


def lookup_anchor(model: str) -> float:
    cals = load_calibrations()
    if model in cals:
        return float(cals[model]["anchor_cwl"])
    ml = model.lower()
    for k, v in cals.items():
        if k == "default":
            continue
        if k.lower() in ml or ml in k.lower():
            return float(v["anchor_cwl"])
    return float(cals.get("default", {}).get("anchor_cwl", 0.16))


def _resize_max(img: np.ndarray, max_side: int = 1600) -> np.ndarray:
    h, w = img.shape[:2]
    scale = max_side / max(w, h)
    if scale >= 1.0:
        return img
    return cv2.resize(img, (int(round(w * scale)), int(round(h * scale))), interpolation=cv2.INTER_AREA)


def decode_bytes(data: bytes, filename: str, max_work_side: int = 2400) -> DecodedImage:
    """解码单张 RAW 或 JPG 字节流为标准化线性光强图（0 EV = 1.0）。"""
    ext = Path(filename).suffix.lower()
    exif = read_exif_bytes(data)

    if ext in RAW_EXTENSIONS:
        with rawpy.imread(BytesIO(data)) as raw:
            cwl_arr = raw.camera_white_level_per_channel
            cwl = float(cwl_arr[0]) if cwl_arr is not None and len(cwl_arr) > 0 else float(raw.white_level)
            wl = float(raw.white_level)
            bl = float(np.mean(raw.black_level_per_channel))
            # 使用白电平比例计算无裁切线性倍率（避免 user_sat 人为裁掉亮部高光）
            cwl_scale = max(1.0, (wl - bl) / max(cwl - bl, 1.0)) if cwl < wl else 1.0

            rgb_def16 = raw.postprocess(
                gamma=(1, 1),
                no_auto_bright=True,
                output_bps=16,
                use_camera_wb=True,
                output_color=rawpy.ColorSpace.sRGB,
                highlight_mode=rawpy.HighlightMode.Clip,
            )
            # 试图提取内嵌预览作高质量视觉检测底图（仅用于定位/显示，不用于测光！）
            preview_rgb: Optional[np.ndarray] = None
            try:
                thumb = raw.extract_thumb()
                if thumb.format == rawpy.ThumbFormat.JPEG:
                    im_emb = ImageOps.exif_transpose(Image.open(BytesIO(thumb.data))).convert("RGB")
                    rh, rw = rgb_def16.shape[:2]
                    if (im_emb.size[0] > im_emb.size[1]) != (rw > rh):
                        im_emb = im_emb.rotate(90, expand=True)
                    preview_rgb = np.asarray(im_emb, dtype=np.uint8)
            except Exception:
                preview_rgb = None

        # 下采样至工作尺寸加速视觉与线性计算（保留极高空间精度）
        rgb_def = rgb_def16.astype(np.float32) / 65535.0
        # 全分辨率高光截断掩膜：满阱 >= 0.985 视作传感器真实饱和
        clip_full = np.any(rgb_def >= 0.985, axis=-1)

        h0, w0 = rgb_def.shape[:2]
        scale = min(1.0, max_work_side / max(w0, h0))
        if scale < 1.0:
            nw, nh = int(round(w0 * scale)), int(round(h0 * scale))
            rgb_work = cv2.resize(rgb_def, (nw, nh), interpolation=cv2.INTER_AREA)
            clip_work = cv2.resize(clip_full.astype(np.float32), (nw, nh), interpolation=cv2.INTER_AREA) > 0.25
        else:
            nw, nh = w0, h0
            rgb_work = rgb_def
            clip_work = clip_full

        anchor = lookup_anchor(exif.model)
        rgb_cwl_lin = rgb_work * cwl_scale
        rgb_norm = rgb_cwl_lin / anchor
        Y_norm = luma(rgb_norm)

        if preview_rgb is not None:
            prev_resized = cv2.resize(preview_rgb, (nw, nh), interpolation=cv2.INTER_AREA)
            preview_bgr = cv2.cvtColor(prev_resized, cv2.COLOR_RGB2BGR)
        else:
            preview_bgr = cv2.cvtColor(_linear_to_srgb_u8(rgb_cwl_lin), cv2.COLOR_RGB2BGR)

        return DecodedImage(
            filename=filename,
            is_raw=True,
            source_format="RAW",
            rgb_lin_norm=rgb_norm,
            Y_lin_norm=Y_norm,
            clip_mask=clip_work,
            preview_bgr=preview_bgr,
            exif=exif,
            anchor_cwl=anchor,
            cwl_scale=cwl_scale,
        )

    # JPG / PNG 逆 sRGB 近似线性化
    im = ImageOps.exif_transpose(Image.open(BytesIO(data))).convert("RGB")
    arr = np.asarray(im, dtype=np.uint8)
    h0, w0 = arr.shape[:2]
    scale = min(1.0, max_work_side / max(w0, h0))
    if scale < 1.0:
        arr = cv2.resize(arr, (int(round(w0 * scale)), int(round(h0 * scale))), interpolation=cv2.INTER_AREA)

    clip_mask = np.any(arr >= 250, axis=-1)
    rgb_lin = _srgb_to_linear(arr)
    anchor = 0.18
    rgb_norm = rgb_lin / anchor
    Y_norm = luma(rgb_norm)
    preview_bgr = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)

    return DecodedImage(
        filename=filename,
        is_raw=False,
        source_format=ext.lstrip(".").upper() or "JPG",
        rgb_lin_norm=rgb_norm,
        Y_lin_norm=Y_norm,
        clip_mask=clip_mask,
        preview_bgr=preview_bgr,
        exif=exif,
        anchor_cwl=anchor,
        cwl_scale=1.0,
    )


def auto_order_pair(img_a: DecodedImage, img_b: DecodedImage, swap: bool = False) -> tuple[DecodedImage, DecodedImage]:
    """自动依据画面中亮区均值判别哪张是纯环境（Shot 1），哪张是全灯（Shot 2）。"""
    def center_score(d: DecodedImage) -> float:
        h, w = d.Y_lin_norm.shape
        patch = d.Y_lin_norm[int(h * 0.2):int(h * 0.8), int(w * 0.2):int(w * 0.8)]
        return float(np.percentile(patch, 75))

    s1, s2 = (img_a, img_b) if center_score(img_a) <= center_score(img_b) else (img_b, img_a)
    if swap:
        return s2, s1
    return s1, s2


def calibrate_from_gray_card(data: bytes, filename: str, model_override: str = "") -> dict[str, Any]:
    """读取用户对着均匀灰/白墙按机内 0.0 EV 拍的 RAW，计算精准 anchor_cwl 并写入标定文件。"""
    ext = Path(filename).suffix.lower()
    if ext not in RAW_EXTENSIONS:
        raise ValueError("标定仅支持 RAW 原图（如 .ARW / .CR2 / .DNG）")
    exif = read_exif_bytes(data)
    with rawpy.imread(BytesIO(data)) as raw:
        cwl = float(raw.camera_white_level_per_channel[0])
        wl = float(raw.white_level)
        bl = float(np.mean(raw.black_level_per_channel))
        cwl_scale = max(1.0, (wl - bl) / max(cwl - bl, 1.0)) if cwl < wl else 1.0
        rgb16 = raw.postprocess(
            gamma=(1, 1),
            no_auto_bright=True,
            output_bps=16,
            use_camera_wb=True,
            output_color=rawpy.ColorSpace.sRGB,
        )
    rgb = rgb16.astype(np.float32) / 65535.0
    h, w = rgb.shape[:2]
    cy1, cy2 = int(h * 0.4), int(h * 0.6)
    cx1, cx2 = int(w * 0.4), int(w * 0.6)
    center = rgb[cy1:cy2, cx1:cx2] * cwl_scale
    mean_y = float(np.median(luma(center)))
    if not (0.04 <= mean_y <= 0.45):
        raise ValueError(f"中心区域线性亮度异常（{mean_y:.4f}），请确认是对着均匀灰/白面按 0.0 EV 拍摄")
    model_name = model_override.strip() or exif.model
    saved = save_calibration(model_name, mean_y, f"user_calibrated:{filename}")
    return {"model": model_name, **saved}
