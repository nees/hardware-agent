"""字形渲染：TTF/OTT -> 4bpp 位图 -> base64，用于向设备推送缺失字形（glyph_push v1）。

固件约束（见 xiaozhi-esp32 main/protocols/text_glyph_payload.cc）：
  - 单批最多 64 个字形，总位图 <= 64KB
  - box_w / box_h 各 <= 64
  - bitmap 长度必须精确等于 ceil(box_w * box_h * bpp / 8)
  - 位图按行存放，每行连续，不做 4 字节对齐
"""

import base64
import os
from dataclasses import dataclass

FONT_CANDIDATES = [
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    "/System/Library/Fonts/PingFang.ttc",
]

MAX_BOX = 64
MAX_GLYPHS_PER_BATCH = 64
MAX_BITMAP_BYTES = 64 * 1024


@dataclass
class Glyph:
    codepoint: int
    adv_w: int
    box_w: int
    box_h: int
    ofs_x: int
    ofs_y: int
    bitmap: bytes

    def to_wire(self) -> dict:
        return {
            "codepoint": self.codepoint,
            "adv_w": self.adv_w,
            "box_w": self.box_w,
            "box_h": self.box_h,
            "ofs_x": self.ofs_x,
            "ofs_y": self.ofs_y,
            "bitmap": base64.b64encode(self.bitmap).decode("ascii"),
        }


def _pick_font_path():
    override = os.environ.get("XZ_GLYPH_FONT")
    if override and os.path.exists(override):
        return override
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


class GlyphRenderer:
    """按需渲染单字。内部缓存已渲染结果，避免重复栅格化。"""

    def __init__(self, size: int, bpp: int = 4, font_path: str | None = None):
        import freetype  # 延迟导入，未用到 glyph_push 时不增加启动开销

        self._freetype = freetype
        # 固件 hello 报的是 size=30（内置字体 font_noto_sans_basic_30_4 的名义字号），
        # 但协议里 size 只做一致性校验，实际像素高度由我们自己决定。
        # Hiragino 在 30px 下汉字高 26~30，比 Noto 内置字体（中位 25px）明显大一号，
        # 实测用户反馈"偏大"，因此按 0.9 缩放栅格化。
        self.size = int(round(int(size) * float(os.environ.get("XZ_GLYPH_SCALE", 0.9))))
        self.bpp = int(bpp)
        if self.bpp not in (1, 4):
            raise ValueError(f"不支持的 bpp: {self.bpp}")

        path = font_path or _pick_font_path()
        if not path:
            raise FileNotFoundError("找不到可用中文字体，请设置 XZ_GLYPH_FONT")
        self.font_path = path
        self._face = freetype.Face(path)
        self._face.set_pixel_sizes(0, self.size)
        # 必须与固件内置字体同源：内置 font_noto_sans_basic_30_4 是 line_height=43 / base_line=13。
        # 这两个值决定 ofs_y 的换算，用错会让字形整体上移、顶部笔画被裁掉。
        self.line_height = int(os.environ.get("XZ_GLYPH_LINE_HEIGHT", 43))
        self.base_line = int(os.environ.get("XZ_GLYPH_BASE_LINE", 13))
        self._cache: dict[int, Glyph | None] = {}

    def has_char(self, codepoint: int) -> bool:
        return self._face.get_char_index(codepoint) != 0

    def render(self, codepoint: int) -> Glyph | None:
        if codepoint in self._cache:
            return self._cache[codepoint]

        glyph = None
        try:
            if self.has_char(codepoint):
                glyph = self._rasterize(codepoint)
        except Exception:
            glyph = None
        self._cache[codepoint] = glyph
        return glyph

    def _rasterize(self, codepoint: int) -> Glyph | None:
        ft = self._freetype
        self._face.load_char(codepoint, ft.FT_LOAD_RENDER)
        slot = self._face.glyph
        bm = slot.bitmap
        box_w, box_h = bm.width, bm.rows
        if box_w > MAX_BOX or box_h > MAX_BOX:
            return None

        adv_w = min(int(round(slot.advance.x / 64.0 * 16)), 0xFFFFFF)
        if box_w == 0 or box_h == 0:
            return Glyph(codepoint, adv_w, 0, 0, 0, 0, b"")

        gray = bm.buffer
        pitch = bm.pitch
        # num_grays == 2 表示 FreeType 返回的是单色位图（1bit/像素打包），需先展开成灰度
        bw = (box_w + 7) // 8 if bm.num_grays == 2 else box_w
        # 固件按 ceil(box_w*box_h*bpp/8) 校验，即整块紧密排列、不做行对齐。
        # 逐行单独打包会因奇数宽度每行多出半字节，必须先把整块拼成连续灰度流再整体压缩。
        if bm.num_grays == 2:
            flat = b"".join(
                _expand_mono(gray[y * pitch : y * pitch + bw], box_w)
                for y in range(box_h)
            )
        else:
            flat = b"".join(
                bytes(gray[y * pitch : y * pitch + box_w]) for y in range(box_h)
            )
        bitmap = _pack_bitmap(flat, self.bpp)

        return Glyph(
            codepoint=codepoint,
            adv_w=adv_w,
            box_w=box_w,
            box_h=box_h,
            ofs_x=int(slot.bitmap_left),
            # 固件把 DynamicGlyphCache 的 ofs_y 原样交给 lv_font_fmt_txt_glyph_dsc_t，
            # LVGL 定位公式（lv_draw_label.c:626）：
            #   顶边 y1 = (line_height - base_line) - box_h - ofs_y
            # 只要 ofs_y 取 0，y1 就等于 (line_height - base_line - box_h) >= 0，
            # 字形一定落在行内、不会被顶部裁掉；竖直方向由 FreeType 渲染的原点保证一致。
            # 曾用 box_h - bitmap_top，等价于 ofs_y 反号，导致整体上移 8px 顶掉笔画。
            ofs_y=0,
            bitmap=bitmap,
        )


def _expand_mono(packed: bytes, width: int) -> bytes:
    """把 FreeType 单色位图的一行（1bit 打包）展开成 0/255 灰度。"""
    out = bytearray(width)
    for x in range(width):
        byte = packed[x >> 3]
        bit = (byte >> (7 - (x & 7))) & 1
        out[x] = 255 if bit else 0
    return bytes(out)


def _pack_bitmap(pixels: bytes, bpp: int) -> bytes:
    """把整块 8bit 灰度像素流紧密打包成 bpp 位图，总字节 = ceil(len(pixels)*bpp/8)。

    注意不能逐行打包：固件按 ceil(box_w*box_h*bpp/8) 校验长度，逐行会多出半字节。
    """
    if bpp == 8:
        return bytes(pixels)
    out = bytearray()
    if bpp == 4:
        acc = 0
        n = 0
        for v in pixels:
            acc = (acc << 4) | (v >> 4)
            n += 4
            if n == 8:
                out.append(acc)
                acc = 0
                n = 0
        if n:
            out.append(acc << (8 - n))
        return bytes(out)
    if bpp == 1:
        acc = 0
        n = 0
        for v in pixels:
            acc = (acc << 1) | (1 if v >= 128 else 0)
            n += 1
            if n == 8:
                out.append(acc)
                acc = 0
                n = 0
        if n:
            out.append(acc << (8 - n))
        return bytes(out)
    raise ValueError(f"不支持的 bpp: {bpp}")


def _downsample_row(row: bytes, bpp: int) -> bytes:
    """把一行的 8bit 灰度降到 bpp 位深，紧密打包，不做行对齐。"""
    if bpp == 8:
        return bytes(row)
    if bpp == 4:
        out = bytearray()
        for i in range(0, len(row) - 1, 2):
            hi = row[i] >> 4
            lo = row[i + 1] >> 4
            out.append((hi << 4) | lo)
        # 奇数宽度时最后一个像素只占高 4 位，低 4 位补 0，保证字节数 = ceil(w/2)
        if len(row) % 2:
            out.append((row[-1] >> 4) << 4)
        return bytes(out)
    if bpp == 1:
        out = bytearray()
        acc = 0
        n = 0
        for v in row:
            acc = (acc << 1) | (1 if v >= 128 else 0)
            n += 1
            if n == 8:
                out.append(acc)
                acc = 0
                n = 0
        if n:
            out.append(acc << (8 - n))
        return bytes(out)
    raise ValueError(f"不支持的 bpp: {bpp}")


class GlyphCache:
    """记录已推给设备的字形，避免重复发送。容量与固件上限对齐。"""

    def __init__(self, max_glyphs: int = 256, max_bytes: int = MAX_BITMAP_BYTES):
        self.max_glyphs = max_glyphs
        self.max_bytes = max_bytes
        self.pushed: dict[int, int] = {}  # codepoint -> bitmap 字节数
        self._order: list[int] = []

    def missing(self, text: str) -> list[int]:
        """返回文本里尚未推送过的码点（按首次出现顺序去重）。"""
        seen = set()
        out = []
        for ch in text:
            cp = ord(ch)
            if cp < 32:
                continue
            if cp in self.pushed or cp in seen:
                continue
            seen.add(cp)
            out.append(cp)
        return out

    def mark_pushed(self, glyph: Glyph):
        if glyph.codepoint in self.pushed:
            return
        self.pushed[glyph.codepoint] = len(glyph.bitmap)
        self._order.append(glyph.codepoint)
        self._evict()

    def _evict(self):
        total = sum(self.pushed.values())
        while self._order and (
            len(self.pushed) > self.max_glyphs or total > self.max_bytes
        ):
            oldest = self._order.pop(0)
            total -= self.pushed.pop(oldest, 0)


def build_batches(glyphs: list[Glyph]) -> list[list[Glyph]]:
    """按固件单批限制切分：<=64 字形，位图总量 <=64KB。"""
    batches: list[list[Glyph]] = []
    cur: list[Glyph] = []
    cur_bytes = 0
    for g in glyphs:
        size = len(g.bitmap)
        if cur and (
            len(cur) >= MAX_GLYPHS_PER_BATCH or cur_bytes + size > MAX_BITMAP_BYTES
        ):
            batches.append(cur)
            cur, cur_bytes = [], 0
        cur.append(g)
        cur_bytes += size
    if cur:
        batches.append(cur)
    return batches


def make_payload(bundle: str, size: int, bpp: int, glyphs: list[Glyph]) -> dict:
    return {
        "glyph_push": {
            "v": 1,
            "bundle": bundle,
            "size": size,
            "bpp": bpp,
            "glyphs": [g.to_wire() for g in glyphs],
        }
    }
