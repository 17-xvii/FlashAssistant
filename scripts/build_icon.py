"""生成 FlashAssistant 高对比度测光表 + 闪电应用图标（多分辨率 .ico 与 256px .png）。"""

from __future__ import annotations

import math
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS_DIR = ROOT / "assets"
WEB_DIR = ROOT / "web"


def draw_icon(size: int = 1024) -> Image.Image:
    # 超采样绘制保证边缘抗锯齿极其锐利
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # 色彩令牌一致：深黑底 #0B0C0E，面板描边 #2A2E35，品牌橙黄 #F5B400，浅灰刻度 #8A9099
    bg = (11, 12, 14, 255)
    ring_bg = (21, 23, 27, 255)
    border = (42, 46, 53, 255)
    accent = (245, 180, 0, 255)
    tick_dim = (138, 144, 153, 255)
    text_light = (232, 234, 237, 255)

    pad = int(size * 0.04)
    rad = int(size * 0.22)
    d.rounded_rectangle([pad, pad, size - pad, size - pad], radius=rad, fill=bg, outline=border, width=max(4, size // 64))

    cx, cy = size * 0.5, size * 0.5
    # 内仪表盘暗圈
    r_inner = size * 0.36
    d.ellipse([cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner], fill=ring_bg, outline=border, width=max(3, size // 96))

    # 测光表外弧（210° ~ 330° 上方仪表弧 + 左侧刻度）
    r_arc = size * 0.36
    arc_box = [cx - r_arc, cy - r_arc, cx + r_arc, cy + r_arc]
    d.arc(arc_box, start=145, end=395, fill=tick_dim, width=max(6, size // 56))
    d.arc(arc_box, start=145, end=305, fill=accent, width=max(10, size // 36))

    # 放射刻度线（像专业测光表表盘）
    for deg in range(150, 391, 20):
        ang = math.radians(deg)
        is_major = (deg - 150) % 60 == 0
        r0 = size * (0.285 if is_major else 0.312)
        r1 = size * 0.352
        x0, y0 = cx + math.cos(ang) * r0, cy + math.sin(ang) * r0
        x1, y1 = cx + math.cos(ang) * r1, cy + math.sin(ang) * r1
        col = accent if deg <= 305 and is_major else (text_light if is_major else tick_dim)
        d.line([(x0, y0), (x1, y1)], fill=col, width=max(4, size // (52 if is_major else 84)))

    # 中心几何闪电（代表离机闪光灯）
    bolt = [
        (cx + size * 0.045, cy - size * 0.215),
        (cx - size * 0.115, cy + size * 0.015),
        (cx - size * 0.010, cy + size * 0.015),
        (cx - size * 0.055, cy + size * 0.220),
        (cx + size * 0.120, cy - size * 0.025),
        (cx + size * 0.012, cy - size * 0.025),
    ]
    d.polygon(bolt, fill=accent)

    # 底部小圆点（对应测光表锁定指示灯）
    r_dot = size * 0.026
    dy = cy + size * 0.29
    d.ellipse([cx - r_dot, dy - r_dot, cx + r_dot, dy + r_dot], fill=(61, 220, 132, 255))

    return img


def main() -> None:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    WEB_DIR.mkdir(parents=True, exist_ok=True)

    hi = draw_icon(1024)
    p256 = ASSETS_DIR / "icon_256.png"
    hi.resize((256, 256), Image.Resampling.LANCZOS).save(p256, format="PNG")

    ico_sizes = [(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    p_ico = ASSETS_DIR / "icon.ico"
    hi.save(p_ico, format="ICO", sizes=ico_sizes)

    # 同步一份二进制 favicon.ico 至 web/（严守 web/ 文本文件除 tokens.css 外零 # 色值）
    p_fav = WEB_DIR / "favicon.ico"
    hi.save(p_fav, format="ICO", sizes=[(16, 16), (32, 32), (48, 48)])

    print(f"已生成图标: {p256}, {p_ico}, {p_fav}")


if __name__ == "__main__":
    main()
