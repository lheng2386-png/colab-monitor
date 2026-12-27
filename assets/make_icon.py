#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 colab-monitor 的桌面图标。

画的是：圆角蓝色卡片 + 四行账号状态（4 个 Colab 账号）
+ 右下角一个绿色"就绪"角标 + 卡片里的闪电（抢 GPU）。

用法（用系统 python3，带 Pillow 11）：
    /usr/bin/python3 assets/make_icon.py

产出：
    assets/icon.svg                 矢量源文件（1000 画布）
    assets/AppIcon.icns             macOS 图标（可直接拖进"图标与预览"/给 .app 用）
    assets/icon_1024.png / icon_512.png / icon_256.png / icon_128.png / icon_64.png
    assets/icon.iconset/            iconutil 的中间产物

设计在 1024 网格上绘制，向下取整到各倍率；不依赖字体，全部为几何图形。
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# ---- 配色（与 gui.py 一致） ------------------------------------------------
NAVY_TOP = (22, 40, 84)      # 顶
BLUE_TOP = (59, 130, 246)    # 背景渐变上
BLUE_BOT = (29, 78, 216)     # 背景渐变下
ACCENT = (37, 99, 235)
WHITE = (255, 255, 255)
GREEN = (21, 128, 61)
GREEN_LIGHT = (34, 197, 94)
GREEN_DARK = (21, 128, 61)
AMBER = (245, 158, 11)
AMBER_DARK = (217, 119, 6)
GREY = (148, 163, 184)
GREY_LIGHT = (203, 213, 225)
CARD = (255, 255, 255)
CARD_LINE = (226, 232, 240)

S = 1024  # 画布尺寸

# 卡片几何（1024 网格）
CARD_X0, CARD_Y0 = 176, 236
CARD_X1, CARD_Y1 = 848, 756
CARD_R = 64
ROW_YS = [318, 416, 514, 612]   # 四行中心
ROW_R = 22                      # 行内圆点半径
ROW_LINE_X0, ROW_LINE_X1 = 366, 700
ROW_LINE_H = 30                 # 两段文本条的厚度


def lerp(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def vgrad(size, top, bottom):
    """竖直线性渐变 RGBA 图。"""
    from PIL import Image
    w, h = size
    img = Image.new("RGBA", (w, h))
    px = img.load()
    for y in range(h):
        c = lerp(top, bottom, y / max(1, h - 1)) + (255,)
        for x in range(w):
            px[x, y] = c
    return img


def rounded_mask(size, box, radius):
    from PIL import Image, ImageDraw
    w, h = size
    m = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(m)
    d.rounded_rectangle(box, radius=radius, fill=255)
    return m


def make_master():
    """在 1024x1024 上画母版（返回 RGBA 图，带透明外边距）。"""
    from PIL import Image, ImageDraw, ImageFilter

    canvas = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # ---- 1. 圆角方形底板：macOS 风格留白（大图标四周留 ~10% 透明） ------
    pad = 84
    plate_box = (pad, pad, S - pad, S - pad)
    plate_r = 196

    # 阴影（向下偏移，模糊）
    shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle(
        (plate_box[0], plate_box[1] + 18, plate_box[2], plate_box[3] + 18),
        radius=plate_r,
        fill=(8, 20, 48, 120),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(26))
    canvas.alpha_composite(shadow)

    # 渐变的圆角底板
    grad = vgrad((S, S), BLUE_TOP, BLUE_BOT)
    # 顶部偏亮一点的斜向高光
    hi = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    hd = ImageDraw.Draw(hi)
    hd.ellipse((-260, -560, 900, 420), fill=(125, 211, 252, 70))
    hi = hi.filter(ImageFilter.GaussianBlur(120))
    grad.alpha_composite(hi)
    plate_mask = rounded_mask((S, S), plate_box, plate_r)
    canvas.paste(grad, (0, 0), plate_mask)

    # 底板内描边（内侧细高光）
    ring = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring)
    rd.rounded_rectangle(
        (plate_box[0] + 3, plate_box[1] + 3, plate_box[2] - 3, plate_box[3] - 3),
        radius=plate_r - 3,
        outline=(255, 255, 255, 46),
        width=5,
    )
    ring.putalpha(Image.composite(ring.getchannel("A"), Image.new("L", (S, S), 0), plate_mask))
    canvas.alpha_composite(ring)

    # ---- 2. 卡片投影 + 白色圆角卡片 -------------------------------------
    cshadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    cd = ImageDraw.Draw(cshadow)
    cd.rounded_rectangle(
        (CARD_X0, CARD_Y0 + 20, CARD_X1, CARD_Y1 + 20),
        radius=CARD_R,
        fill=(8, 20, 48, 95),
    )
    cshadow = cshadow.filter(ImageFilter.GaussianBlur(22))
    canvas.alpha_composite(cshadow)

    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle((CARD_X0, CARD_Y0, CARD_X1, CARD_Y1), radius=CARD_R, fill=CARD + (255,))

    # 卡片内：顶部标题条（一条短横 + 一条长横，模拟表头）
    d.rounded_rectangle((238, 266, 362, 284), radius=9, fill=(51, 65, 85, 255))
    d.rounded_rectangle((238, 270, 330, 284), radius=7, fill=(51, 65, 85, 255))

    # ---- 3. 四行账号状态 -------------------------------------------------
    for i, cy in enumerate(ROW_YS):
        # 行分隔线（除第一行）
        if i > 0:
            d.line(
                (CARD_X0 + 56, cy - 49, CARD_X1 - 56, cy - 49),
                fill=CARD_LINE + (255,),
                width=3,
            )
        # 状态圆点：前 3 个绿（正常），第 4 个琥珀（限额/待抢）
        dot_c = GREEN_LIGHT if i < 3 else AMBER
        d.ellipse(
            (238 - ROW_R, cy - ROW_R, 238 + ROW_R, cy + ROW_R),
            fill=dot_c + (255,),
        )
        # 圆点内的小对勾/感叹号，增强可读性
        if i < 3:
            d.line(
                [(228, cy + 1), (235, cy + 9), (249, cy - 8)],
                fill=WHITE + (255,),
                width=7,
                joint="curve",
            )
            d.ellipse((247, cy - 10, 253, cy - 4), fill=WHITE + (255,))
        else:
            d.rounded_rectangle((232, cy - 12, 244, cy + 2), radius=5, fill=WHITE + (255,))
            d.ellipse((232, cy + 6, 244, cy + 18), fill=WHITE + (255,))

        # 邮箱条（长条）与 GPU 标签（短条），用灰色文本条表示
        bar_end = ROW_LINE_X1 - (0 if i != 1 else 60)
        if i == 3:
            bar_end = 640  # 第 4 行右端让位给角标
        d.rounded_rectangle(
            (ROW_LINE_X0, cy - ROW_LINE_H // 2, bar_end, cy + ROW_LINE_H // 2),
            radius=ROW_LINE_H // 2,
            fill=(100, 116, 139, 255),
        )
        # 尾部小色块：绿色代表有 GPU 资格（第 4 行是琥珀色受限账号，角标位置会挡住，故不放）
        if i < 3:
            chip_c = (34, 197, 94) if i == 0 else (148, 163, 184)
            d.rounded_rectangle(
                (716, cy - 17, 786, cy + 17), radius=17, fill=chip_c + (255,)
            )

    # ---- 4. 右下角"抢卡"角标：绿色圆 + 白色闪电 ---------------------------
    bx, by, br = 800, 700, 118
    # 角标白边
    d.ellipse((bx - br - 14, by - br - 14, bx + br + 14, by + br + 14), fill=WHITE + (255,))
    d.ellipse((bx - br, by - br, bx + br, by + br), fill=GREEN + (255,))
    # 上半个圆加亮
    light = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ld = ImageDraw.Draw(light)
    ld.ellipse((bx - br, by - br, bx + br, by - br + 110), fill=(255, 255, 255, 38))
    light = light.filter(ImageFilter.GaussianBlur(10))
    lm = Image.new("L", (S, S), 0)
    ImageDraw.Draw(lm).ellipse((bx - br, by - br, bx + br, by + br), fill=255)
    light.putalpha(Image.composite(light.getchannel("A"), Image.new("L", (S, S), 0), lm))
    canvas.alpha_composite(light)

    # 闪电（相对角标中心缩放）
    sc = br / 100.0
    pts = [
        (58, -8), (-16, 10), (-2, 46), (-62, 30),  # 上左
        (14, 84), (4, 44), (62, 22),               # 下右 ... 用多边形
    ]
    # 更稳妥的标准闪电多边形（以 (0,0) 为中心，尺寸 100）
    bolt = [
        (10, -72), (-46, 6), (-6, 6), (-22, 72), (48, -14), (6, -14),
    ]
    bolt = [(bx + x * sc * 1.08, by + y * sc * 1.08) for x, y in bolt]
    d.polygon(bolt, fill=WHITE + (255,))
    d.line(bolt + [bolt[0]], fill=WHITE + (255,), width=10, joint="curve")

    # ---- 5. 细微扫光：左上到右下的半透明斜带，让底板更有层次 -----------
    sheen = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    shd = ImageDraw.Draw(sheen)
    shd.polygon(
        [(0, 0), (600, 0), (300, 900), (0, 900)], fill=(255, 255, 255, 26)
    )
    sheen = sheen.filter(ImageFilter.GaussianBlur(40))
    sheen.putalpha(Image.composite(sheen.getchannel("A"), Image.new("L", (S, S), 0), plate_mask))
    canvas.alpha_composite(sheen)

    return canvas


def make_svg() -> str:
    """SVG 源文件（与 1024 母版同构，供后续改图用）。"""
    rows = []
    for i, cy in enumerate(ROW_YS):
        dot = "#22c55e" if i < 3 else "#f59e0b"
        chip_svg = (
            '<rect x="716" y="{0}" width="70" height="34" rx="17" fill="{1}"/>'.format(
                cy - 17, "#22c55e" if i == 0 else "#94a3b8"
            )
            if i < 3
            else ""
        )
        bar_w = (700 - 366) if i != 1 else (700 - 366 - 60)
        if i == 3:
            bar_w = 640 - 366
        mark = (
            '<path d="M228,{0} l7,8 l14,-17" fill="none" stroke="#fff" stroke-width="7" '
            'stroke-linecap="round" stroke-linejoin="round"/>'.format(cy)
            if i < 3
            else '<rect x="232" y="{0}" width="12" height="14" rx="5" fill="#fff"/>'
            '<circle cx="238" cy="{1}" r="6" fill="#fff"/>'.format(cy - 12, cy + 12)
        )
        sep = (
            '<line x1="232" y1="{0}" x2="792" y2="{0}" stroke="#e2e8f0" stroke-width="3"/>'.format(
                cy - 49
            )
            if i > 0
            else ""
        )
        rows.append(
            sep
            + '<circle cx="238" cy="{0}" r="22" fill="{1}"/>{2}'
            '<rect x="366" y="{3}" width="{4}" height="30" rx="15" fill="#64748b"/>{5}'.format(
                cy, dot, mark, cy - 15, bar_w, chip_svg
            )
        )
    bolt = [(10, -72), (-46, 6), (-6, 6), (-22, 72), (48, -14), (6, -14)]
    sc = 118 / 100.0 * 1.08
    bolt_pts = " ".join("{0:.1f},{1:.1f}".format(800 + x * sc, 700 + y * sc) for x, y in bolt)
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1024" viewBox="0 0 1024 1024">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#3b82f6"/>
      <stop offset="1" stop-color="#1d4ed8"/>
    </linearGradient>
    <radialGradient id="hi" cx="0.25" cy="0.05" r="0.9">
      <stop offset="0" stop-color="#7dd3fc" stop-opacity="0.45"/>
      <stop offset="1" stop-color="#7dd3fc" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="green" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#22c55e"/>
      <stop offset="1" stop-color="#15803d"/>
    </linearGradient>
    <filter id="sh" x="-20%" y="-20%" width="140%" height="140%">
      <feDropShadow dx="0" dy="20" stdDeviation="22" flood-color="#081430" flood-opacity="0.38"/>
    </filter>
    <clipPath id="plate"><rect x="84" y="84" width="856" height="856" rx="196"/></clipPath>
  </defs>
  <g clip-path="url(#plate)">
    <rect x="84" y="84" width="856" height="856" fill="url(#bg)"/>
    <rect x="84" y="84" width="856" height="856" fill="url(#hi)"/>
  </g>
  <rect x="87" y="87" width="850" height="850" rx="193" fill="none" stroke="#fff" stroke-opacity="0.18" stroke-width="5"/>
  <g filter="url(#sh)">
    <rect x="176" y="236" width="672" height="520" rx="64" fill="#fff"/>
  </g>
  <rect x="238" y="266" width="124" height="18" rx="9" fill="#334155"/>
  <g>{"".join(rows)}</g>
  <circle cx="800" cy="700" r="128" fill="#fff"/>
  <circle cx="800" cy="700" r="118" fill="url(#green)"/>
  <circle cx="800" cy="640" r="80" fill="#fff" fill-opacity="0.14"/>
  <polygon points="{bolt_pts}" fill="#fff" stroke="#fff" stroke-width="10" stroke-linejoin="round"/>
</svg>
'''


def main() -> int:
    from PIL import Image

    master = make_master()

    # 矢量源
    with open(os.path.join(HERE, "icon.svg"), "w", encoding="utf-8") as f:
        f.write(make_svg())

    # 各尺寸 PNG（Lanczos 缩小，alpha 正确）
    for size in (1024, 512, 256, 128, 64):
        img = master.resize((size, size), Image.LANCZOS)
        img.save(os.path.join(HERE, f"icon_{size}.png"))

    # iconset（macOS .icns 规范所需倍率）
    iconset = os.path.join(HERE, "icon.iconset")
    if os.path.isdir(iconset):
        shutil.rmtree(iconset)
    os.makedirs(iconset)
    spec = {
        "icon_16x16.png": 16, "icon_16x16@2x.png": 32,
        "icon_32x32.png": 32, "icon_32x32@2x.png": 64,
        "icon_128x128.png": 128, "icon_128x128@2x.png": 256,
        "icon_256x256.png": 256, "icon_256x256@2x.png": 512,
        "icon_512x512.png": 512, "icon_512x512@2x.png": 1024,
    }
    for name, size in spec.items():
        master.resize((size, size), Image.LANCZOS).save(os.path.join(iconset, name))

    icns = os.path.join(HERE, "AppIcon.icns")
    r = subprocess.run(["iconutil", "-c", "icns", iconset, "-o", icns],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print("iconutil failed:", r.stderr, file=sys.stderr)
        return 1
    print("wrote:", ", ".join(sorted(
        f for f in os.listdir(HERE) if f.startswith("icon_") or f in ("AppIcon.icns", "icon.svg")
    )))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
