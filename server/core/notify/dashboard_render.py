#!/usr/bin/env python3
"""主区仪表盘位图渲染器：400x215 单色 1bpp（行优先，MSB 在前，stride=50）。

左半 200px：今日日程 4 行 + 天气/室内 2 行
右半 200px：3 指数 + 3 股票

输出可直接被固件 RLCD_DrawBitmap(y=38, h=215, w=400) 消费。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from PIL import Image, ImageDraw, ImageFont

W, H = 400, 215
STRIDE = (W + 7) // 8
MID_X = 200

# 苹方简（PingFang SC）优先。ttc 里 index 3=Regular, 7=Medium, 11=Semibold
PINGFANG = ("/System/Library/AssetsV2/com_apple_MobileAsset_Font8/"
            "86ba2c91f017a3749571a82f2c6d890ac7ffb2fb.asset/AssetData/PingFang.ttc")

FONT_CANDIDATES = [
    (PINGFANG, 7),                                              # PingFang SC Medium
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


# 字号：1bpp 下小字容易糊，宁大勿小
F_TITLE = load_font(13)
F_MAIN = load_font(14)
F_SMALL = load_font(12)
F_NUM = load_font(15)
F_WX_BIG = load_font(26)    # 主区天气温度
F_WX_DESC = load_font(20)   # 主区天气描述

# Apple Symbols 提供天气图标；1bpp 下这些轮廓简单的符号比彩色 emoji 更适合
SYMBOL_PATH = "/System/Library/Fonts/Apple Symbols.ttf"


def load_symbol(size: int):
    try:
        return ImageFont.truetype(SYMBOL_PATH, size)
    except Exception:
        return None


F_ICON_BIG = load_symbol(22)   # 仅作兜底，实际用像素图标
F_ICON = load_symbol(16)
ICON_SIZE = 26                 # 像素图标边长
F_ICON_S = load_symbol(12)

# 天气描述 -> 符号。键做包含匹配，未命中用默认圆点
WEATHER_ICONS = [
    (("雷", "thunder"), "\u2602"),     # ☂
    (("雪", "snow"), "\u2603"),        # ☃
    (("雨", "rain", "drizzle"), "\u2614"),   # ☔
    (("晴", "clear", "sun"), "\u2600"),      # ☀
    (("云", "阴", "cloud", "overcast", "fog", "霾"), "\u2601"),  # ☁
]


def weather_icon(desc: str) -> str:
    d = (desc or "").lower()
    for keys, sym in WEATHER_ICONS:
        if any(k in d for k in keys):
            return sym
    return "\u25CF"      # ●


def hline(d, x0, x1, y, dash=4, gap=3):
    x = x0
    while x < x1:
        d.line([(x, y), (min(x + dash - 1, x1), y)], fill=0)
        x += dash + gap


def text(d, xy, s, font, anchor="la"):
    d.text(xy, s, font=font, fill=0, anchor=anchor)


DEFAULT_DATA = {
    "events": [
        {"time": "09:30", "title": "开会", "right": "2h后"},
        {"time": "20:00", "title": "盘后播报"},
        {"time": "22:00", "title": "洗澡"},
        {"time": "23:00", "title": "睡觉提醒"},
    ],
    "weather": {"desc": "晴", "temp": "8~15°", "humi": "45%", "feels": "6°"},
    "indoor": {"temp": "21.3°", "humi": "45%"},
    "indices": [
        {"name": "上证", "value": "3600.62", "chg": "-0.50%"},
        {"name": "深成", "value": "11245.3", "chg": "-0.95%"},
        {"name": "创业板", "value": "2318.44", "chg": "-2.25%"},
    ],
    "stocks": [
        {"name": "寒武纪", "price": "1005.00", "chg": "-0.59%"},
        {"name": "茅台", "price": "1532.88", "chg": "+1.31%"},
        {"name": "比亚迪", "price": "73.63", "chg": "+1.98%"},
    ],
}

def render(data: dict) -> Image.Image:
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)

    PAD = 10
    RIGHT = W - PAD

    # 主区上下边界线：主区位图贴在 y=38..252，上面是顶栏、下面是字幕条。
    # 原来三块内容靠留白分隔，边界不明显；画两道通栏实线把主区框出来。
    # y=0 与 y=H-1 是位图自身的首末行，能保证 1bpp 下一定渲染出来。
    # 上边线压在 y=1：y=0 留给像素对齐余量，避免线贴边被削掉。
    d.line([(0, 1), (W - 1, 1)], fill=0)
    d.line([(0, H - 1), (W - 1, H - 1)], fill=0)

    # ---------- 左半 ----------
    x0 = PAD

    # ---------- 左半上部：天气（大图标，最显眼） ----------
    # 室内温湿度已挪到顶栏，体感也去掉 —— 左半只留天气 + 待办
    wx = data.get("weather", {})
    WX_ICON = 96            # 大图标边长（左半主视觉）
    # 顶部留白从 14 收到 8：上面那道通栏横线已经画出边界，
    # 再留 14px 会显得空，视觉上像「内容被压下去」。
    wx_icon_y = 8
    draw_icon(img, icon_name_for(wx.get("desc", "")), x0, wx_icon_y, WX_ICON)

    tx = x0 + WX_ICON + 8
    text(d, (tx, 16), wx.get("temp", "--"), F_WX_BIG)     # 8~15°
    text(d, (tx, 52), wx.get("desc", "--"), F_WX_DESC)    # 晴
    humi = wx.get("humi", "")
    if humi:
        text(d, (tx, 78), f"湿度 {humi}", F_SMALL)

    # 天气区与今日日程之间的虚线已去掉（用户不要）。

    # ---------- 左半下部：今日待办 ----------
    text(d, (x0, 112), "今日日程", F_TITLE)
    # 标题下划线已去掉（用户不要）：原 hline(x0, x0+20, 127) 只覆盖 20px，
    # 4 个字的标题下只划出第一段，看着像只在「今日」下面有条线。

    # 左区 y=132 起、行高 19、可用到 ~208，最多放 4 条。
    # 原实现写死 [:3]，第 4 条（如 21:00 做眼保健操）被静默丢弃。
    y = 132
    for item in data.get("events", [])[:4]:
        text(d, (x0, y), item.get("time", ""), F_MAIN)
        text(d, (x0 + 52, y), item.get("title", ""), F_MAIN)
        right = item.get("right", "")
        if right:
            text(d, (MID_X - 12, y), right, F_SMALL, anchor="ra")
        y += 19

    # ---------- 中线 ----------
    d.line([(MID_X, 8), (MID_X, H - 10)], fill=0)

    # ---------- 右半：指数 + 股票 ----------
    rx = MID_X + PAD + 2
    text(d, (rx, 4), "实时行情", F_TITLE)
    # 同上：下划线去掉。

    # 数值列右对齐布局。
    # 实测字宽：名字「中芯国际A」=65px，「长江电力」=56px；价格「127.28」=45px。
    # 右半区可用宽度 rx..RIGHT = 212..390 共 178px，塞三列必须精打细算：
    #   名字列 NAME_W，价格列右对齐到 RIGHT-CHG_W-GAP，涨跌幅贴 RIGHT。
    CHG_W = 46          # 涨跌幅「-1.52%」约 40px
    GAP = 6             # 价格与涨跌幅之间的呼吸
    PRICE_RIGHT = RIGHT - CHG_W - GAP
    NAME_W = 74         # 名字最大宽度（65px + 余量）
    NAME_MAX = NAME_W
    PRICE_MAX_W = 56    # 价格列最大宽度（10599.24 需要 64px，指数行单独放宽）

    def fit(name: str, font, max_w: float) -> str:
        if d.textlength(name, font=font) <= max_w:
            return name
        while name and d.textlength(name + "…", font=font) > max_w:
            name = name[:-1]
        return name + "…"

    # 指数行：10599.24 这类 8 字符数字需要 ~64px，价格列起点相应左移
    y = 22
    for idx in data.get("indices", [])[:3]:
        nm = fit(idx.get("name", ""), F_MAIN, NAME_W)
        text(d, (rx, y - 1), nm, F_MAIN)
        val = idx.get("value", "--")
        # 指数值较长，右对齐到 PRICE_RIGHT，最左最多伸到 rx+NAME_W+4
        text(d, (PRICE_RIGHT, y - 2), val, F_NUM, anchor="ra")
        text(d, (RIGHT, y), idx.get("chg", "--"), F_SMALL, anchor="ra")
        y += 24

    hline(d, rx, RIGHT, 94)

    y = 100
    for stk in data.get("stocks", [])[:5]:
        nm = fit(stk.get("name", ""), F_MAIN, NAME_W)
        text(d, (rx, y - 1), nm, F_MAIN)
        text(d, (PRICE_RIGHT, y - 2), stk.get("price", "--"), F_NUM, anchor="ra")
        text(d, (RIGHT, y), stk.get("chg", "--"), F_SMALL, anchor="ra")
        y += 23

    return img


# ---------------- 图标：Remix Icon (Apache-2.0) 位图缓存 ----------------
# 图标 SVG 预渲染成 1bpp 位图后嵌入，运行时不依赖 rsvg-convert
ICON_SIZE = 30
ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")

_icon_cache = {}


def load_icon(name: str, size: int):
    """读 icons/<name>.png（1bpp 已二值化），按需缩放到 size 并缓存"""
    key = (name, size)
    if key in _icon_cache:
        return _icon_cache[key]
    path = os.path.join(ICON_DIR, name + ".png")
    try:
        im = Image.open(path).convert("L")
    except Exception:
        _icon_cache[key] = None
        return None
    # 统一二值化，避免灰边在 1bpp 下变成噪点
    im = im.point(lambda v: 0 if v < 128 else 255, mode="1")
    if im.size != (size, size):
        im = im.resize((size, size), Image.LANCZOS).point(lambda v: 0 if v < 128 else 255, mode="1")
    _icon_cache[key] = im
    return im


ICON_NAMES = {
    "sun": "sun",
    "cloud": "cloud",
    "rain": "rain",
    "snow": "snow",
    "thunder": "thunder",
    "mist": "mist",
    "feel": "user",
    "indoor": "home",
    "temp": "temp",
    "humidity": "drop",
}


def draw_icon(img: Image.Image, name: str, x: int, y: int, size: int = ICON_SIZE) -> None:
    ic = load_icon(ICON_NAMES.get(name, name), size)
    if ic is None:
        return
    # 位图是"黑=0"，直接粘贴（mode "1" 的 paste 不做蒙版，整块覆盖）
    img.paste(ic, (x, y))


WEATHER_ICON_NAME = [
    (("雷", "thunder"), "thunder"),
    (("雪", "snow"), "snow"),
    (("雨", "rain", "drizzle"), "rain"),
    (("晴", "clear", "sun"), "sun"),
    (("雾", "霾", "fog", "haze", "mist"), "mist"),
    (("云", "阴", "cloud", "overcast"), "cloud"),
]


def icon_name_for(desc: str) -> str:
    d = (desc or "").lower()
    for keys, name in WEATHER_ICON_NAME:
        if any(k in d for k in keys):
            return name
    return "sun"


# 8x8 Bayer 矩阵（归一化到 0..63）
_BAYER8 = [
    [0, 32, 8, 40, 2, 34, 10, 42],
    [48, 16, 56, 24, 50, 18, 58, 26],
    [12, 44, 4, 36, 14, 46, 6, 38],
    [60, 28, 52, 20, 62, 30, 54, 22],
    [3, 35, 11, 43, 1, 33, 9, 41],
    [51, 19, 59, 27, 49, 17, 57, 25],
    [15, 47, 7, 39, 13, 45, 5, 37],
    [63, 31, 55, 23, 61, 29, 53, 21],
]

# 单一阈值二值化。
# 实测对比（A 阈值128 / B 混合抖动 / C 全局Bayer / D 阈值100 / E 阈值145）：
# 墨水屏 400x300 上 E(145) 最锐、笔画最连贯，混合抖动反而把中文小字
# 边缘打散成麻点，观感不如一刀切。抖动只适合连续调照片，不适合点阵小字。
THRESHOLD = 145


def to_1bpp(img: Image.Image) -> bytes:
    """阈值二值化后打包成行优先 1bpp，MSB 在前。
    固件约定：bit=1 表示黑色，bit=0 表示白色。

    阈值 145 略高于中点（128），更多处于灰色过渡区的像素会被判为黑色，
    有助于保留中文小字的细横细点、减少笔画断裂；实际对比几种阈值后选定。
    """
    if img.mode != "L":
        img = img.convert("L")
    bw = img.point(lambda v: 0 if v < THRESHOLD else 255, mode="1")
    px = bw.load()
    out = bytearray(STRIDE * H)
    for y in range(H):
        base = y * STRIDE
        for x in range(W):
            if px[x, y] == 0:  # 黑
                out[base + (x >> 3)] |= 0x80 >> (x & 7)
    return bytes(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", help="JSON 数据文件；缺省用内置示例")
    ap.add_argument("--out", default="/tmp/dash.bin")
    ap.add_argument("--png", default="/tmp/dash.png")
    args = ap.parse_args()

    if args.data:
        with open(args.data, encoding="utf-8") as f:
            data = json.load(f)
    else:
        data = DEFAULT_DATA

    img = render(data)
    img.save(args.png)
    blob = to_1bpp(img)
    with open(args.out, "wb") as f:
        f.write(blob)
    print(f"png={args.png} bin={args.out} bytes={len(blob)} expect={STRIDE * H}")


if __name__ == "__main__":
    sys.exit(main())
