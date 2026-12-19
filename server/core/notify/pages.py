#!/usr/bin/env python3
"""设备分页位图渲染器（400x215 1bpp，行优先 MSB 在前，stride=50）。

页序必须与固件 kPageKeys 一致（8 页，2026-12-17 第二轮改版）：
    overview / weather / calendar / stocks / minutes / email / news / system

每页右上角自带页码角标（"2/8"），固件不需要知道页名。
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime

from PIL import Image, ImageDraw

from . import dashboard_render as dr
from . import page_config

W, H = 400, 215
PAD = 10
RIGHT = W - PAD

PAGES = [
    ("overview", "总览"),
    ("weather", "天气"),
    ("calendar", "日程与播报"),
    ("stocks", "股市行情"),
    ("minutes", "会议纪要"),
    ("email", "重要邮件"),
    ("news", "今日要闻"),
    ("system", "系统"),
]
PAGE_KEYS = [k for k, _ in PAGES]

F_TINY = None          # 11px，懒加载（dashboard_render 里没有）
F_ROW = None           # 13px

# 天气页专用字号（2026-12-17 第三轮改版）：
#   1bpp 下 12px 中文小字发糊，右侧三项（温度范围/体感/湿度）和未来三天区块
#   统一放大一档，宁大勿小。
F_WX_STAT = dr.load_font(17)    # 今日温度范围
F_WX_STAT2 = dr.load_font(15)   # 体感 / 湿度
F_DAY_LABEL = dr.load_font(15)  # 未来三天：星期 + 日期
F_DAY_DESC = dr.load_font(16)   # 未来三天：天气描述
F_DAY_TEMP = dr.load_font(16)   # 未来三天：温度区间
F_HOUR = dr.load_font(13)       # 逐小时第二行：温度 + 天气描述


def _tiny():
    global F_TINY, F_ROW
    if F_TINY is None:
        F_TINY = dr.load_font(11)
        F_ROW = dr.load_font(13)
    return F_TINY


def _row():
    _tiny()
    return F_ROW


def to_1bpp(img: Image.Image) -> bytes:
    return dr.to_1bpp(img)


# ---------------- 公共小工具 ----------------

def _fit(d, s: str, font, max_w: float) -> str:
    s = (s or "").strip()
    if d.textlength(s, font=font) <= max_w:
        return s
    while s and d.textlength(s + "…", font=font) > max_w:
        s = s[:-1]
    return s + "…"


def _frame(d):
    d.line([(0, 1), (W - 1, 1)], fill=0)
    d.line([(0, H - 1), (W - 1, H - 1)], fill=0)


def _badge(d, idx: int):
    s = f"{idx + 1}/{len(PAGES)}"
    dr.text(d, (RIGHT - d.textlength(s, font=dr.F_SMALL), 5), s, dr.F_SMALL)


def _header(d, key: str):
    idx = PAGE_KEYS.index(key)
    dr.text(d, (PAD, 4), PAGES[idx][1], dr.F_TITLE)
    _badge(d, idx)


def _blank():
    img = Image.new("L", (W, H), 255)
    d = ImageDraw.Draw(img)
    _frame(d)
    return img, d


# ---------------- 1 总览（现有仪表盘，仅加页码角标） ----------------

def overview_data(service) -> dict:
    data = service.main_data
    if data is None:
        try:
            from . import main_feed
            data, errs = main_feed.build()
            if errs:
                service.logger.bind(tag="pages").warning(f"main feed partial: {errs}")
        except Exception as e:
            service.logger.bind(tag="pages").error(f"main feed failed: {e}")
            data = dr.DEFAULT_DATA
    if getattr(service, "indoor", None):
        data = dict(data)
        data["indoor"] = dict(service.indoor)
    return data


def render_overview(service) -> Image.Image:
    img = dr.render(overview_data(service))
    _badge(ImageDraw.Draw(img), 0)
    return img


# ---------------- 2 新闻 ----------------

def render_news(service) -> Image.Image:
    from . import news_feed
    try:
        items = news_feed.fetch_items(limit=6)
    except Exception as e:
        service.logger.bind(tag="pages").warning(f"news page fetch failed: {e}")
        items = []
    img, d = _blank()
    _header(d, "news")
    if not items:
        dr.text(d, (PAD, 80), "暂无新闻", dr.F_MAIN)
        return img
    y = 26
    for it in items[:6]:
        clock = (it.get("clock") or "").strip()
        if clock:
            dr.text(d, (PAD, y + 2), clock, dr.F_SMALL)
        tx = PAD + 34
        title = _fit(d, it.get("title", ""), dr.F_MAIN, W - PAD - tx)
        dr.text(d, (tx, y), title, dr.F_MAIN)
        y += 30
    return img


# ---------------- 3 天气 ----------------

_WX = {"ts": 0.0, "data": None, "err": None}
_WX_TTL = 300.0
_WX_LOCK = threading.Lock()
_WX_BUSY = {"on": False}
_WX_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "weather_cache.json")


def _wx_load_disk():
    try:
        with open(_WX_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("data"):
            _WX.update(ts=float(d.get("ts") or 0), data=d["data"], err=None)
    except Exception:
        pass


def _wx_worker():
    from . import main_feed
    data, err = {}, None
    try:
        data, err = main_feed.fetch_weather_detail()
    except Exception as e:
        err = str(e)[:120]
    with _WX_LOCK:
        _WX_BUSY["on"] = False
        if data:
            _WX.update(ts=time.time(), data=data, err=None)
            try:
                tmp = _WX_FILE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"ts": _WX["ts"], "data": data}, f,
                              ensure_ascii=False)
                os.replace(tmp, _WX_FILE)
            except Exception:
                pass
        else:
            _WX["err"] = err


def weather_detail() -> dict:
    """返回缓存的天气数据；过期时后台刷新，不阻塞页面请求。

    之前同步 fetch：Open-Meteo 偶发 SSL 超时 + 重试会把页面拉到 12s+，
    超过固件 10s 的 HTTP 超时。现在页面永远直接返回缓存（磁盘也有）。
    """
    if _WX["data"] is None:
        _wx_load_disk()
    now = time.time()
    fresh = (_WX["data"] is not None
             and now - _WX["ts"] < page_config.get_float("weather_ttl"))
    if not fresh:
        with _WX_LOCK:
            if not _WX_BUSY["on"]:
                _WX_BUSY["on"] = True
                threading.Thread(target=_wx_worker, daemon=True).start()
    return _WX["data"] or {}


def _lunar_text(dt: datetime | None = None) -> str:
    """今天的农历，写成"农历冬月初九"这种样子。

    cnlunar 是项目已钉住的依赖（requirements.txt: cnlunar==0.2.5），
    纯本地换算、不发网络请求；换算失败就返回空串，页面照常画。
    """
    dt = dt or datetime.now()
    try:
        from cnlunar import Lunar
        lunar = Lunar(dt)
        # lunarMonthCn 形如 "冬月大" / "闰六月小"：末尾的大小表示当月天数
        month = lunar.lunarMonthCn.rstrip("大小")
        return f"农历{month}{lunar.lunarDayCn}"
    except Exception:
        return ""


def render_weather(service) -> Image.Image:
    wx = weather_detail()
    img, d = _blank()
    _header(d, "weather")
    city = str(page_config.get("weather_city") or "").strip()
    if city:
        dr.text(d, (PAD + 46, 7), city, dr.F_SMALL)
    today = datetime.now()
    wd = "一二三四五六日"[today.weekday()]
    if not wx:
        dr.text(d, (PAD, 80), "天气加载中…", dr.F_MAIN)
        return img

    # ---------- 今日：左=日期（含星期）；右=图标 + 温度/描述 + 区间/体感/湿度 ----------
    LX = 10
    datestr = f"{today.month}月{today.day}日"
    dr.text(d, (LX, 20), datestr, dr.F_WX_BIG)                         # 26px
    dr.text(d, (LX, 53), f"周{wd}", dr.F_WX_DESC)                      # 20px
    # 2026-12-17：用户要求左下角再给农历（原来只有日期 + 星期几）
    lun = _lunar_text(today)
    if lun:
        dr.text(d, (LX, 78), lun, F_WX_STAT2)                          # 15px

    desc = wx.get("desc", "--")
    ISZ = 64
    # 2026-12-17 第三轮：右侧三项（温度范围/体感/湿度）字号放大一档，
    # 同时整体左移，右边多留 10px 空隙，别贴着边框。
    STAT_R = RIGHT - 10
    stats = [
        (f"今天 {wx.get('tmin', '--')}~{wx.get('tmax', '--')}", F_WX_STAT),
        (f"体感 {wx.get('feels', '--')}", F_WX_STAT2),
        (f"湿度 {wx.get('humi', '--')}", F_WX_STAT2),
    ]
    # 2026-12-17 第二轮：图标+温度+描述这一块在「日期」与右侧数据之间的空白里水平居中，
    # 不再紧贴日期；宽度按实际字体量出来算，避免不同天气描述下偏左/偏右。
    dx1 = LX + d.textlength(datestr, font=dr.F_WX_BIG)
    sx = STAT_R - max(d.textlength(s, font=f) for s, f in stats)
    tw = max(d.textlength(wx.get("temp", "--"), font=dr.F_WX_BIG),
             d.textlength(desc, font=dr.F_WX_DESC))
    bx = int(round((dx1 + sx) / 2 - (ISZ + 8 + tw) / 2))
    dr.draw_icon(img, dr.icon_name_for(desc), bx, 26, ISZ)   # 上下居中于今日区
    dr.text(d, (bx + ISZ + 8, 26), wx.get("temp", "--"), dr.F_WX_BIG)
    dr.text(d, (bx + ISZ + 8, 58), desc, dr.F_WX_DESC)
    dr.text(d, (STAT_R, 20), stats[0][0], stats[0][1], anchor="ra")
    dr.text(d, (STAT_R, 45), stats[1][0], stats[1][1], anchor="ra")
    dr.text(d, (STAT_R, 66), stats[2][0], stats[2][1], anchor="ra")

    # ---------- 逐小时（未来 6 小时，两行） ----------
    # 2026-12-19：区域只有 104–148 共 44px，原来三行（时间/温度/降水）
    # 第三行底 151 越过 y=148 分隔线，只完整显示两行。用户决定去掉
    # 降水概率，第二行改为「温度 + 天气描述」。
    d.line([(PAD, 104), (RIGHT, 104)], fill=0)
    hours = wx.get("hours") or []
    hcw = (RIGHT - PAD) / 6
    for i, h in enumerate(hours[:6]):
        cx = PAD + (i + 0.5) * hcw
        dr.text(d, (cx, 108), h.get("time", ""), dr.F_SMALL, anchor="ma")
        desc_h = str(h.get("desc") or "").strip()
        line2 = f"{h.get('temp', '--')} {desc_h}".strip() if desc_h else h.get("temp", "--")
        line2 = _fit(d, line2, F_HOUR, hcw - 6)
        dr.text(d, (cx, 124), line2, F_HOUR, anchor="ma")

    # ---------- 未来三天：三列，用竖线分隔（不再画框） ----------
    d.line([(PAD, 148), (RIGHT, 148)], fill=0)
    # 三列等宽，每列内容各自水平居中
    cw = (RIGHT - PAD) / 3
    _days = wx.get("days") or []
    # 2026-12-19：数据源只有 3 天时 [1:4] 只剩 2 项（过去底部只显示 2 天）。
    # 正常取 7 日源的第 2–4 天（未来三天=明天/后天/大后天）；
    # 不足 4 天时退化为今天/明天/后天，保证三列不空缺。
    future = _days[1:4] if len(_days) >= 4 else _days[:3]
    for i, day in enumerate(future):
        x0 = PAD + i * cw
        cx = x0 + cw / 2
        if i:
            d.line([(round(x0), 150), (round(x0), 212)], fill=0)
        # 2026-12-17 第三轮：去掉"降水 X%"那一行（用户反馈意义不大），
        # 腾出来的高度把星期/日期、天气描述、温度区间三行都放大一档。
        dr.text(d, (cx, 150), f"{day.get('label', '')} {day.get('date', '')}",
                F_DAY_LABEL, anchor="ma")
        ddesc = _fit(d, day.get("desc", ""), F_DAY_DESC, cw - 40)
        dw = d.textlength(ddesc, font=F_DAY_DESC)
        gx = cx - (26 + 4 + dw) / 2
        dr.draw_icon(img, dr.icon_name_for(ddesc), int(round(gx)), 169, 26)
        dr.text(d, (gx + 30, 169), ddesc, F_DAY_DESC)
        dr.text(d, (cx, 192),
                f"{day.get('tmin', '--')}~{day.get('tmax', '--')}", F_DAY_TEMP,
                anchor="ma")
    return img


# ---------------- 4 今日日程 ----------------

_CAL = {"ts": 0.0, "events": None}
_CAL_TTL = 120.0


def calendar_events(limit: int = 10) -> list[dict]:
    now = time.time()
    if (_CAL["events"] is not None
            and now - _CAL["ts"] < page_config.get_float("calendar_ttl")):
        return _CAL["events"][:limit]
    from . import main_feed
    try:
        ev, _ = main_feed.fetch_calendar(limit=limit)
    except Exception:
        ev = []
    _CAL.update(ts=now, events=ev)
    return ev[:limit]


def render_calendar(service) -> Image.Image:
    events = calendar_events(10)
    img, d = _blank()
    _header(d, "calendar")
    today = datetime.now()
    wd = "一二三四五六日"[today.weekday()]
    dr.text(d, (100, 6), f"{today.month:02d}-{today.day:02d} 周{wd}", dr.F_SMALL)

    # 左右布局：左=今日日程，右=主动播报（标题前带图标）
    MIDX = 201
    LX, RX = 10, 210
    d.line([(MIDX, 26), (MIDX, 208)], fill=0)
    dr.draw_icon(img, "calendar", LX, 22, 18)
    dr.text(d, (LX + 24, 24), "今日日程", dr.F_TITLE)
    dr.draw_icon(img, "bell", RX, 22, 18)
    dr.text(d, (RX + 24, 24), "主动播报", dr.F_TITLE)

    # 左：今日日程
    if not events or (len(events) == 1 and events[0].get("title") == "今天没有日程"):
        dr.text(d, (LX, 48), "今天没有日程", dr.F_MAIN)
    else:
        y = 46
        for ev in events[:8]:
            # 2026-12-17：每条前面加圆点、整体右移，跟右栏「主动播报」的列表样式一致
            dr.text(d, (LX, y), "●", dr.F_MAIN)
            dr.text(d, (LX + 14, y), ev.get("time", ""), dr.F_MAIN)
            right = ev.get("right", "")
            room = (MIDX - 10) - (LX + 54) - (44 if right else 4)
            title = _fit(d, ev.get("title", ""), dr.F_MAIN, room)
            dr.text(d, (LX + 54, y), title, dr.F_MAIN)
            if right:
                dr.text(d, (MIDX - 12, y + 1), right, dr.F_SMALL, anchor="ra")
            y += 19

    # 右：主动播报 —— data/reminders.json 里到点由设备念出来的条目
    from . import reminders_feed
    try:
        items = reminders_feed.today(4)
    except Exception:
        items = []
    if not items:
        dr.text(d, (RX, 48), "今天没有主动播报", dr.F_SMALL)
    else:
        y = 46
        for it in items[:4]:
            dr.text(d, (RX, y), "●", dr.F_MAIN)          # 列表符号
            dr.text(d, (RX + 14, y + 1), it.get("time", ""), dr.F_SMALL)
            status = "已播" if it.get("fired") else "待播"
            dr.text(d, (RIGHT, y), status, dr.F_SMALL, anchor="ra")
            txt = _fit(d, it.get("text", ""), dr.F_MAIN, RIGHT - RX - 16)
            dr.text(d, (RX + 14, y + 14), txt, dr.F_MAIN)
            y += 34
    return img


# ---------------- 4 股市行情 ----------------

def _fmt(v) -> str:
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return "--"


# ---------------- 股市行情 ----------------

_TREND = {"ts": 0.0, "data": {}, "err": None}
_TREND_TTL = 120.0
_TREND_LOCK = threading.Lock()
_TREND_BUSY = {"on": False}
# 腾讯接口一次只能查一个代码，所以后台线程逐个抓，再合并进同一份缓存
_TREND_SYMBOLS = ("sh000001", "sz399001", "sz399006")
_TREND_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "trend_cache.json")


def _trend_load_disk():
    try:
        with open(_TREND_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("data"):
            _TREND.update(ts=float(d.get("ts") or 0), data=d["data"], err=None)
    except Exception:
        pass


def _trend_worker(symbols):
    from . import main_feed
    got, err = {}, None
    for sym in symbols:
        data, e = {}, None
        try:
            data, e = main_feed.fetch_index_trend(sym)
        except Exception as ex:
            e = str(ex)[:120]
        if data and data.get("points"):
            got[sym] = data
        elif e:
            err = e
    with _TREND_LOCK:
        _TREND_BUSY["on"] = False
        if got:
            merged = dict(_TREND["data"] or {})
            merged.update(got)
            _TREND.update(ts=time.time(), data=merged, err=None)
            try:
                tmp = _TREND_FILE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({"ts": _TREND["ts"], "data": merged}, f, ensure_ascii=False)
                os.replace(tmp, _TREND_FILE)
            except Exception:
                pass
        else:
            _TREND["err"] = err


def index_trend(symbol: str = "sh000001") -> dict:
    """指数分时（腾讯分钟数据）。

    过期时后台刷新，绝不在 HTTP 请求路径里同步抓 —— 腾讯接口偶发 4s+ 超时，
    同步抓会把页面拉到固件 10s 超时之外（同 weather_detail 的教训）。
    """
    if not _TREND["data"]:
        _trend_load_disk()
    now = time.time()
    fresh = (bool(_TREND["data"])
             and now - _TREND["ts"] < page_config.get_float("trend_ttl"))
    if not fresh:
        with _TREND_LOCK:
            if not _TREND_BUSY["on"]:
                _TREND_BUSY["on"] = True
                threading.Thread(target=_trend_worker, args=(_TREND_SYMBOLS,),
                                 daemon=True).start()
    return (_TREND["data"] or {}).get(symbol) or {}


def _sess_min(hhmm: str) -> float:
    """把 '0930' 映射到交易时段分钟轴：09:30 -> 0，11:30 -> 120，13:00 -> 120，15:00 -> 240。"""
    try:
        h, m = int(str(hhmm)[:2]), int(str(hhmm)[2:4])
    except (TypeError, ValueError):
        return 0.0
    t = h * 60 + m
    if t <= 11 * 60 + 30:
        return max(0.0, t - (9 * 60 + 30))
    if t >= 13 * 60:
        return 120.0 + min(120.0, t - 13 * 60)
    return 120.0


def _draw_trend(d, x0: int, y0: int, x1: int, y1: int, points, prev_close,
                axes: bool = True):
    """画分时折线。points: [(hhmm, price)]。返回 (最低价, 最高价) 或 None。

    axes=False 时只画昨收虚线和曲线（迷你图用，省地方）。
    """
    if not points:
        return None
    vals = [p[1] for p in points]
    if prev_close:
        vals.append(float(prev_close))
    lo, hi = min(vals), max(vals)
    if hi - lo < 1e-9:
        hi = lo + 1.0
    pad = (hi - lo) * 0.08
    lo, hi = lo - pad, hi + pad
    w = float(x1 - x0)
    h = float(y1 - y0)

    def xof(hhmm):
        return x0 + _sess_min(hhmm) / 240.0 * w

    def yof(v):
        return y1 - (v - lo) / (hi - lo) * h

    # 昨收虚线
    if prev_close:
        yb = int(round(yof(float(prev_close))))
        xx = x0
        while xx < x1:
            d.line([(xx, yb), (min(xx + 3, x1), yb)], fill=0)
            xx += 7

    seq = [(xof(t), yof(v)) for t, v in points]
    if len(seq) > 1:
        d.line(seq, fill=0, width=1)
    # 最新点实心小方块
    lx, ly = seq[-1]
    d.rectangle([lx - 2, ly - 2, lx + 2, ly + 2], fill=0)
    # 坐标轴
    if axes:
        d.line([(x0, y0), (x0, y1)], fill=0)
        d.line([(x0, y1), (x1, y1)], fill=0)
    return min(vals), max(vals)


def render_stocks(service) -> Image.Image:
    data = service.main_data or {}
    indices = data.get("indices") or []
    stocks = data.get("stocks") or []
    if not indices and not stocks:
        try:
            from . import main_feed
            q, _ = main_feed.fetch_quotes()
            indices, stocks = q.get("indices", []), q.get("stocks", [])
        except Exception as e:
            service.logger.bind(tag="pages").warning(f"stocks page fetch failed: {e}")

    img, d = _blank()
    _header(d, "stocks")
    tiny = _tiny()
    row = _row()

    MIDX = 197
    # ---------------- 左：三个指数各一条分时曲线 ----------------
    # （标题行 + 迷你曲线，标题行在曲线正上方，互不重叠）
    blocks = [(20, 36, 80), (84, 100, 144), (148, 164, 208)]
    for it, (ly, cy0, cy1) in zip(indices[:3], blocks):
        sym = it.get("symbol") or ""
        head = f"{it.get('name', '')}  {it.get('value', '--')}  {it.get('chg', '--')}"
        dr.text(d, (12, ly), _fit(d, head, dr.F_SMALL, 176), dr.F_SMALL)
        tr = index_trend(sym) if sym else {}
        pts = tr.get("points") or []
        if pts:
            _draw_trend(d, 12, cy0, 188, cy1, pts, tr.get("prev_close"), axes=False)
        else:
            dr.text(d, (12, cy0 + 12), "分时加载中…", dr.F_SMALL)

    d.line([(MIDX, 20), (MIDX, 208)], fill=0)

    # ---------------- 右：个股行情 ----------------
    dr.text(d, (208, 22), "自选股", dr.F_MAIN)
    y = 46
    for stk in stocks[:5]:
        dr.text(d, (208, y), _fit(d, stk.get("name", ""), dr.F_MAIN, 64), dr.F_MAIN)
        dr.text(d, (330, y - 1), stk.get("price", "--"), dr.F_NUM, anchor="ra")
        dr.text(d, (390, y + 1), stk.get("chg", "--"), dr.F_SMALL, anchor="ra")
        op, hi, lo = stk.get("open"), stk.get("high"), stk.get("low")
        if op or hi or lo:
            dr.text(d, (208, y + 15),
                    _fit(d, f"开 {op or '--'}  高 {hi or '--'}  低 {lo or '--'}", tiny, 180), tiny)
        y += 34
    return img


# ---------------- 5 会议纪要列表 ----------------

def _guide(d, x: int, y: int, h: int):
    """条目左侧的竖线引导符，让相邻条目区分度更高。"""
    d.rectangle([x, y, x + 2, y + h], fill=0)


def render_minutes(service) -> Image.Image:
    from . import minutes_feed
    try:
        items = minutes_feed.recent(5)
    except Exception as e:
        service.logger.bind(tag="pages").warning(f"minutes page failed: {e}")
        items = []
    img, d = _blank()
    _header(d, "minutes")
    if not items:
        dr.text(d, (PAD, 80), "暂无会议纪要", dr.F_MAIN)
        return img
    y = 24
    for it in items[:5]:
        _guide(d, PAD, y + 1, 30)
        dr.text(d, (PAD + 10, y), f"{it['time']} · {it['nlines']}句", dr.F_SMALL)
        summary = it.get("summary") or "（无摘要）"
        dr.text(d, (PAD + 10, y + 14), _fit(d, summary, dr.F_MAIN, W - 2 * PAD - 12), dr.F_MAIN)
        y += 37
    return img


# ---------------- 7 重要邮件 ----------------

_MAIL = {"ts": 0.0, "items": None, "err": None}
_MAIL_TTL = 300.0


def mail_items():
    now = time.time()
    if (_MAIL["items"] is not None
            and now - _MAIL["ts"] < page_config.get_float("mail_ttl")):
        return _MAIL["items"], _MAIL["err"]
    from . import mail_feed
    try:
        items, err = mail_feed.fetch_important(limit=5)
    except Exception as e:
        items, err = [], str(e)[:120]
    _MAIL.update(ts=now, items=items, err=err)
    return items, err


def render_email(service) -> Image.Image:
    items, err = mail_items()
    img, d = _blank()
    _header(d, "email")
    if not items:
        if err and err != "mail cache missing":
            dr.text(d, (PAD, 78), "邮件加载失败", dr.F_MAIN)
            dr.text(d, (PAD, 100), _fit(d, err, dr.F_SMALL, W - 2 * PAD), dr.F_SMALL)
        elif err:
            dr.text(d, (PAD, 78), "重要邮件加载中…", dr.F_MAIN)
        else:
            dr.text(d, (PAD, 78), "重要邮箱暂无邮件", dr.F_MAIN)
        return img
    y = 24
    for it in items[:5]:
        _guide(d, PAD, y + 1, 28)
        sender = ("● " if it.get("unread") else "") + it.get("from", "")
        dr.text(d, (PAD + 10, y), _fit(d, sender, dr.F_MAIN, 260), dr.F_MAIN)
        dr.text(d, (RIGHT, y + 1), it.get("time", ""), dr.F_SMALL, anchor="ra")
        subj = _fit(d, it.get("subject", ""), dr.F_SMALL, W - 2 * PAD - 12)
        dr.text(d, (PAD + 10, y + 16), subj, dr.F_SMALL)
        y += 35
    return img


# ---------------- 入口 ----------------

# ---------------- 8 系统 ----------------

def _fmt_uptime(seconds: float) -> str:
    s = int(max(0, seconds))
    h, m = s // 3600, (s % 3600) // 60
    if h:
        return f"{h} 小时 {m} 分"
    return f"{m} 分"


_MEM = {"ts": 0.0, "free": None, "min": None}
_MEM_TTL = 20.0
_RLCD_LOG = os.environ.get("XIAOZHI_RLCD_LOG",
                           "/Users/evan/.openclaw/workspace/rlcd/monitor.log")


def device_mem() -> dict:
    """设备 SRAM 余量。

    服务端没有别的来源：设备每 10s 打一行
    `SystemInfo: free sram: 157431 minimal sram: 42116`，
    只有串口监控日志里有。读日志尾部 200KB 找最后一次，缓存 20s。
    """
    now = time.time()
    if now - _MEM["ts"] < page_config.get_float("mem_ttl"):
        return _MEM
    free = mn = None
    try:
        import re
        with open(_RLCD_LOG, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 200_000))
            tail = f.read().decode("utf-8", "ignore")
        ms = re.findall(r"free sram:\s*(\d+)\s+minimal sram:\s*(\d+)", tail)
        if ms:
            free, mn = int(ms[-1][0]), int(ms[-1][1])
    except Exception:
        pass
    _MEM.update(ts=now, free=free, min=mn)
    return _MEM


def _cfg_facts(service) -> list[tuple[str, str]]:
    """系统页右栏：几条最关键的配置（大模型 / 音色 / 识别 / 意图 / 唤醒词）。"""
    cfg = getattr(service, "config", None) or {}
    sm = cfg.get("selected_module", {}) or {}
    out: list[tuple[str, str]] = []

    llm_all = cfg.get("LLM", {}) or {}
    llm_sel = sm.get("LLM", "")
    llm = llm_all.get(llm_sel, {}) or {}
    model = ""
    if llm.get("type") == "fallback":
        prim = llm.get("primary", "")
        model = (llm_all.get(prim, {}) or {}).get("model_name", "") or prim
    else:
        model = llm.get("model_name", "")
    if model:
        out.append(("大模型", str(model)))

    tts_all = cfg.get("TTS", {}) or {}
    tts = tts_all.get(sm.get("TTS", ""), {}) or {}
    if tts.get("voice"):
        out.append(("音色", str(tts["voice"])))

    asr_all = cfg.get("ASR", {}) or {}
    asr = asr_all.get(sm.get("ASR", ""), {}) or {}
    md = str(asr.get("model_dir", "") or "").rstrip("/")
    if md:
        out.append(("识别", os.path.basename(md)))

    if sm.get("Intent"):
        out.append(("意图", str(sm["Intent"])))

    ww = cfg.get("wakeup_words") or []
    if ww:
        out.append(("唤醒", str(ww[0])))

    return out


def _host_ip(base: str) -> str:
    """http://192.168.1.4:8004 -> 192.168.1.4"""
    host = (base or "").replace("http://", "").replace("https://", "").split("/")[0]
    return host.split(":")[0]


def _service_facts(service) -> list[tuple[str, str]]:
    """系统页左栏的「服务」列表：对话(WS) / 通知 / OTA / Web 配置(设置页) / MQTT 网关。

    主机地址在「服务」标题旁统一显示一次，这里只列端口和路径（左栏只有 160px 宽，
    每行都写 192.168.1.4:port/path 会超宽被截断）。

    2026-12-20: 设备改走公网 WebSocket 直连后，MQTT 网关默认不再使用，
    只有 server.mqtt_gateway 非空时才列「网关」；「对话」看 registry 里有没有 WS 连接。
    """
    cfg = getattr(service, "config", None) or {}
    server_cfg = cfg.get("server") or {}
    http_port = int(server_cfg.get("http_port", 8003) or 8003)
    port = getattr(service, "port", None)
    if not port:
        base = (getattr(service, "base_url", "") or "").replace("http://", "").replace("https://", "")
        tail = base.split("/")[0].split(":")
        port = tail[1] if len(tail) > 1 else 8004
    # 对话链路：WS 直连（2026-12-20 起）还是老的 MQTT 网关。
    # 不显示「已连接/未连接」——WS 只在唤醒对话时建立，空闲即断开，会误导。
    ws_direct = not str(server_cfg.get("mqtt_gateway") or "").strip()
    out: list[tuple[str, str]] = [
        ("对话", "WS 直连" if ws_direct else "MQTT 网关"),
        ("通知", f":{port}"),
    ]
    out.append(("OTA", f":{http_port}/xiaozhi/ota/"))
    # 公网 443 不暴露 /settings，只有本机/局域网能开
    out.append(("Web配置", f":{http_port}/settings 本机"))
    gw = ((cfg.get("notify") or {}).get("gateway") or {}).get("url", "") or ""
    if gw and str(server_cfg.get("mqtt_gateway") or "").strip():
        gw_host = gw.replace("http://", "").replace("https://", "").rstrip("/").split("/")[0]
        gw_port = gw_host.split(":")[1] if ":" in gw_host else "8007"
        out.append(("网关", f":{gw_port}"))
    return out


def render_system(service) -> Image.Image:
    """系统信息页：设备（含内存）+ 服务（通知/OTA/Web配置/网关）+ 关键配置。"""
    from core.notify import device_info

    img, d = _blank()
    _header(d, "system")

    # ---------- 左：设备 + 服务 ----------
    LX = 10
    # 设备信息来自 device_info 登记簿（OTA 记 MAC/固件/IP + 设备拉页记活跃）。
    # 2026-12-20 起设备改走 WebSocket 直连（registry 里能看到连接，见 _service_facts 的「对话」行）；
    # 这里的 IP / 在线仍沿用 HTTP last_seen 登记。
    dev = device_info.best_device() or {}
    mac = dev.get("device_id") or ""
    ip = dev.get("ip") or ""
    fw = dev.get("version") or ""
    online = bool(dev.get("online"))

    dr.draw_icon(img, "gear", LX, 20, 18)
    dr.text(d, (LX + 24, 22), "设备", dr.F_TITLE)
    if mac:
        dr.text(d, (LX + 24, 40), _fit(d, f"MAC {mac}", dr.F_MAIN, 160), dr.F_MAIN)
        dr.text(d, (LX + 24, 57), f"固件 {fw or '--'}", dr.F_SMALL)
        dot = "●" if online else "○"
        dr.text(d, (LX + 24, 72),
                f"IP {ip or '--'} {dot} {'在线' if online else '离线'}",
                dr.F_SMALL)
        mem = device_mem()
        if mem.get("free") is not None:
            dr.text(d, (LX + 24, 87),
                    f"内存 空闲 {int(mem['free']) // 1024}K 最低 {int(mem['min']) // 1024}K",
                    dr.F_SMALL)
    else:
        dr.text(d, (LX + 24, 40), "设备未连接", dr.F_MAIN)

    dr.draw_icon(img, "home", LX, 102, 18)
    dr.text(d, (LX + 24, 104), "服务", dr.F_TITLE)
    host = _host_ip(getattr(service, "base_url", "") or "")
    if host:
        # 主机 IP 只写一次，下面各行是「同主机:端口/路径」
        dr.text(d, (LX + 24 + 34, 106), host, dr.F_SMALL)
    y = 122
    for label, addr in _service_facts(service):
        dr.text(d, (LX + 24, y), f"{label} {addr}", dr.F_SMALL)
        y += 15
    started = getattr(service, "started_at", None)
    up = _fmt_uptime(time.time() - started) if started else "--"
    dr.text(d, (LX + 24, y), f"运行 {up}", dr.F_SMALL)

    # ---------- 右：关键配置 ----------
    RX = 205
    d.line([(201, 26), (201, 208)], fill=0)
    dr.draw_icon(img, "sliders", RX, 22, 18)
    dr.text(d, (RX + 24, 24), "配置", dr.F_TITLE)
    y = 46
    for label, val in _cfg_facts(service):
        # 配置项缩进到与标题文字对齐（与左栏「设备」「服务」两块结构一致）
        dr.text(d, (RX + 24, y), label, dr.F_SMALL)
        dr.text(d, (RX + 24 + 42, y),
                _fit(d, val, dr.F_SMALL, RIGHT - (RX + 24 + 42)), dr.F_SMALL)
        y += 22
    return img


def render_page(key: str, service) -> Image.Image:
    if key == "overview":
        return render_overview(service)
    if key == "news":
        return render_news(service)
    if key == "weather":
        return render_weather(service)
    if key == "calendar":
        return render_calendar(service)
    if key == "stocks":
        return render_stocks(service)
    if key == "minutes":
        return render_minutes(service)
    if key == "email":
        return render_email(service)
    if key == "system":
        return render_system(service)
    raise KeyError(key)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("page", nargs="?", default="overview")
    ap.add_argument("--out", default="/tmp/page.png")
    a = ap.parse_args()

    import time as _t

    class _FakeService:
        main_data = None
        indoor = {"temp": "19.9°", "humi": "40%"}
        base_url = "http://192.168.1.4:8004"
        started_at = _t.time() - 9130
        logger = type("L", (), {"bind": staticmethod(lambda **kw: type("X", (), {"warning": staticmethod(print), "error": staticmethod(print)})())})()

    img = render_page(a.page, _FakeService())
    img.save(a.out)
    print(f"png={a.out} size={img.size}")
