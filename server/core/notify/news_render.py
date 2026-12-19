#!/usr/bin/env python3
"""字幕条新闻副区渲染器：400x47 单色 1bpp（stride=50，bytes=2350）。

用于设备空闲（无字幕）时在 y=253..299 显示一条 AI 热点。
每条一行：左侧实心方块 + 标题，右侧可带时间。

单独运行可出 PNG 预览：
  ./.venv/bin/python news_render.py --text "标题" --out /tmp/news.png
"""
from __future__ import annotations

import argparse
import os
import sys

from PIL import Image, ImageDraw, ImageFont

W, H = 400, 47
STRIDE = (W + 7) // 8

PINGFANG = ("/System/Library/AssetsV2/com_apple_MobileAsset_Font8/"
            "86ba2c91f017a3749571a82f2c6d890ac7ffb2fb.asset/AssetData/PingFang.ttc")

FONT_CANDIDATES = [
    (PINGFANG, 7),                                # PingFang SC Medium
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0),
    ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
    ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", 0),
]


def load_font(size: int):
    for path, index in FONT_CANDIDATES:
        if not os.path.isfile(path):
            continue
        try:
            return ImageFont.truetype(path, size, index=index)
        except Exception:
            continue
    raise RuntimeError("no usable CJK font found")


F_MAIN = load_font(15)
F_TIME = load_font(11)

PAD_X = 10


def _fit(d, s: str, font, max_w: int) -> str:
    """按像素宽度裁字，超出加省略号"""
    if d.textlength(s, font=font) <= max_w:
        return s
    ell = "…"
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if d.textlength(s[:mid] + ell, font=font) <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return s[:lo] + ell


def render(title: str, source: str = "", clock: str = "") -> Image.Image:
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)

    # 左侧标识块（实心小方块，代替图标，1bpp 下最稳）
    bx, by, bs = PAD_X, H // 2 - 5, 10
    d.rectangle([bx, by, bx + bs, by + bs], fill=0)

    x_text = bx + bs + 12   # 与方块留出 12px 呼吸

    # 右侧时间（可选）：先占位，正文避让
    x_limit = W - PAD_X
    if clock:
        cw = d.textlength(clock, font=F_TIME)
        d.text((x_limit - cw, H // 2 - 6), clock, font=F_TIME, fill=0)
        x_limit -= int(cw) + 16   # 时间与正文之间多留白

    # 正文垂直居中：15px 字基线微调
    text = _fit(d, title, F_MAIN, x_limit - x_text)
    d.text((x_text, H // 2 - 10), text, font=F_MAIN, fill=0)   # 上移 1px 让上下留白均

    if source:
        # 来源用极小字贴在时间下方，空间不够就省略
        sw = d.textlength(source, font=F_TIME)
        if x_limit - sw - 8 > x_text + 20:
            d.text((x_limit - sw, H // 2 + 2), source, font=F_TIME, fill=0)

    return img


def to_1bpp(img: Image.Image) -> bytes:
    """转 1bpp MSB-first，1=白 0=黑"""
    bw = img.convert("1")
    out = bytearray()
    for y in range(img.height):
        acc = 0
        bits = 0
        for x in range(img.width):
            acc = (acc << 1) | (0 if bw.getpixel((x, y)) else 1)
            bits += 1
            if bits == 8:
                out.append((acc << (8 - bits)) & 0xFF)
                acc = bits = 0
        if bits:
            out.append((acc << (8 - bits)) & 0xFF)
    return bytes(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", default="OpenRouter 实测对比 DeepSeek V4.1 Flash 与 Claude 5.5")
    ap.add_argument("--source", default="")
    ap.add_argument("--clock", default="08:00")
    ap.add_argument("--out", default="/tmp/news.bin")
    ap.add_argument("--png", default="/tmp/news.png")
    a = ap.parse_args()

    img = render(a.title, a.source, a.clock)
    img.save(a.png)
    blob = to_1bpp(img)
    with open(a.out, "wb") as f:
        f.write(blob)
    print(f"png={a.png} bin={a.out} bytes={len(blob)} expect={STRIDE * H}")


if __name__ == "__main__":
    sys.exit(main())
