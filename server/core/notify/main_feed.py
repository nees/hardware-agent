"""主区数据聚合：Mac 日历/提醒 + 股票行情 + 天气 -> dashboard_render 的 data dict。

设计原则：
- 每个数据源独立失败，某一路挂了用空值占位，绝不让整块主区空白。
- 股票直接复用 stock-watch skill 的 quote.py / market.py，不硬编码代码。
- 天气用 Open-Meteo（免 key），上海坐标。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import gzip
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta

STOCK_SKILL = os.path.expanduser("~/.openclaw/workspace/main/skills/stock-watch")

# 天气坐标在 data/page_config.json 里配（后台「数据源与频率」页可改）；
# 这里保留旧常量名做兜底，缺配置时行为与以前一致。
LAT, LON = 31.23, 121.47


def _latlon():
    try:
        from . import page_config
        return (page_config.get_float("weather_lat"),
                page_config.get_float("weather_lon"))
    except Exception:
        return LAT, LON

INDEX_SHORT = {
    "上证指数": "上证",
    "深证成指": "深成",
    "创业板指": "创业板",
    "科创50": "科创50",
    "沪深300": "沪深300",
}

WMO_DESC = {
    0: "晴", 1: "晴", 2: "多云", 3: "阴",
    45: "雾", 48: "雾",
    51: "小雨", 53: "小雨", 55: "小雨",
    56: "冻雨", 57: "冻雨",
    61: "雨", 63: "雨", 65: "大雨",
    66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "雪", 75: "大雪", 77: "雪",
    80: "阵雨", 81: "阵雨", 82: "暴雨",
    85: "阵雪", 86: "阵雪",
    95: "雷雨", 96: "雷雨", 99: "雷雨",
}


def _run_json(argv: list[str], timeout: int = 20):
    try:
        out = subprocess.run(argv, capture_output=True, text=True,
                             timeout=timeout, cwd=STOCK_SKILL)
        if out.returncode != 0:
            return None, (out.stderr or "")[:200]
        return json.loads(out.stdout), None
    except Exception as e:
        return None, str(e)[:200]


def _http_json(url: str, timeout: int = 8, tries: int = 2, headers: dict | None = None):
    """带重试的 JSON GET。Open-Meteo 偶发 SSL handshake 超时，重试一次基本能过。"""
    last = None
    for i in range(max(1, tries)):
        try:
            req = urllib.request.Request(url, headers=headers or {})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                enc = (r.headers.get("Content-Encoding") or "").lower()
                if "gzip" in enc or raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                elif "deflate" in enc:
                    raw = zlib.decompress(raw)
                return json.loads(raw.decode()), None
        except Exception as e:
            last = e
            if i + 1 < tries:
                time.sleep(0.6 * (i + 1))
    return None, str(last)[:200]


CONFIG_YAML = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", ".config.yaml")


# ---------------- 和风天气（QWeather） ----------------
# 2026-12-17：用户要求屏幕天气页也切和风。复用 get_weather 插件那套
# plugins.get_weather.api_host / api_key（data/.config.yaml），城市名取后台
# 「数据源与频率」页的 weather_city，取不到再用插件的 default_location。
# 和风挂了自动回落 Open-Meteo，页面不会空。

_QW_LOC = {"ts": 0.0, "city": "", "id": ""}


def _qweather_conf():
    """返回 (api_host, api_key, city)。"""
    host = key = city = ""
    try:
        import yaml
        with open(CONFIG_YAML, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        gw = (cfg.get("plugins") or {}).get("get_weather") or {}
        host = str(gw.get("api_host") or "").strip()
        key = str(gw.get("api_key") or "").strip()
        city = str(gw.get("default_location") or "").strip()
    except Exception:
        pass
    try:
        from . import page_config
        city = str(page_config.get("weather_city") or "").strip() or city
    except Exception:
        pass
    return host, key, city or "上海"


def _weather_source() -> str:
    try:
        from . import page_config
        return str(page_config.get("weather_source") or "open-meteo")
    except Exception:
        return "open-meteo"


def _qweather_location_id(host, key, city):
    """城市名 → location id（缓存 6 小时，省接口次数）。"""
    now = time.time()
    if (_QW_LOC["id"] and _QW_LOC["city"] == city
            and now - _QW_LOC["ts"] < 21600):
        return _QW_LOC["id"], None
    qs = urllib.parse.urlencode(
        {"location": city, "key": key, "lang": "zh", "number": 1})
    j, err = _http_json(
        "https://%s/geo/v2/city/lookup?%s" % (host, qs), timeout=6, tries=2)
    if not j:
        return "", err or "和风城市查询失败"
    if str(j.get("code")) != "200":
        return "", "和风城市查询 code=%s" % j.get("code")
    loc = (j.get("location") or [{}])[0]
    lid = str(loc.get("id") or "")
    if not lid:
        return "", "和风没有返回城市 id"
    _QW_LOC.update(ts=now, city=city, id=lid)
    return lid, None


def _qweather_get(host, key, path, loc_id):
    qs = urllib.parse.urlencode({"location": loc_id, "key": key, "lang": "zh"})
    j, err = _http_json(
        "https://%s%s?%s" % (host, path, qs), timeout=6, tries=2)
    if not j:
        return None, err or "和风请求失败"
    if str(j.get("code")) != "200":
        return None, "和风返回 code=%s" % j.get("code")
    return j, None


def _qw_temp(v) -> str:
    try:
        return "%d°" % round(float(v))
    except (TypeError, ValueError):
        return "--"


def _qw_humi(v) -> str:
    if v in (None, ""):
        return "--"
    return "%s%%" % v


def fetch_weather_qweather() -> tuple[dict, str | None]:
    """总览区要的那四个值：desc/temp/humi/feels。"""
    host, key, city = _qweather_conf()
    if not host or not key:
        return {}, "和风缺少 api_host/api_key"
    loc, err = _qweather_location_id(host, key, city)
    if not loc:
        return {}, err
    now_j, err = _qweather_get(host, key, "/v7/weather/now", loc)
    if not now_j:
        return {}, err
    now = now_j.get("now") or {}
    day_j, _ = _qweather_get(host, key, "/v7/weather/3d", loc)
    d0 = ((day_j or {}).get("daily") or [{}])[0]
    tmin, tmax = d0.get("tempMin"), d0.get("tempMax")
    if tmin is not None and tmax is not None:
        temp = "%s~%s°" % (tmin, tmax)
    else:
        temp = _qw_temp(now.get("temp"))
    return {
        "desc": str(now.get("text") or "多云"),
        "temp": temp,
        "humi": _qw_humi(now.get("humidity")),
        "feels": _qw_temp(now.get("feelsLike")),
    }, None


def fetch_weather_detail_qweather() -> tuple[dict, str | None]:
    """天气页要的详细数据：当前 + 未来 6 小时 + 今天起 4 天。

    2026-12-19：页面底部要显示真正的「未来三天」（明天/后天/大后天），
    所以 3d 接口不够，这里改取 7d 并只取前 4 条（今天 + 未来三天）。
    """
    host, key, city = _qweather_conf()
    if not host or not key:
        return {}, "和风缺少 api_host/api_key"
    loc, err = _qweather_location_id(host, key, city)
    if not loc:
        return {}, err
    now_j, err = _qweather_get(host, key, "/v7/weather/now", loc)
    if not now_j:
        return {}, err
    h_j, _ = _qweather_get(host, key, "/v7/weather/24h", loc)
    d_j, _ = _qweather_get(host, key, "/v7/weather/7d", loc)
    now = now_j.get("now") or {}

    hours = []
    for i, h in enumerate((h_j or {}).get("hourly") or []):
        if i >= 6:
            break
        fx = str(h.get("fxTime") or "")
        hm = fx[11:16] if len(fx) >= 16 else ""
        pop = h.get("pop")
        hours.append({
            "time": "现在" if i == 0 else hm,
            "temp": _qw_temp(h.get("temp")),
            "desc": str(h.get("text") or ""),
            "precip": ("%s%%" % pop) if pop not in (None, "") else "",
        })

    days = []
    labels = ("今天", "明天", "后天")
    for i, d in enumerate(((d_j or {}).get("daily") or [])[:4]):
        fx = str(d.get("fxDate") or "")
        mmdd = ""
        if len(fx) >= 10:
            mmdd = "%d/%d" % (int(fx[5:7]), int(fx[8:10]))
        if i < 3:
            label = labels[i]
        else:
            try:
                label = WEEKDAY_CN[datetime.strptime(fx, "%Y-%m-%d").weekday()]
            except ValueError:
                label = ""
        days.append({
            "label": label,
            "date": mmdd,
            "desc": str(d.get("textDay") or "多云"),
            "tmin": _qw_temp(d.get("tempMin")),
            "tmax": _qw_temp(d.get("tempMax")),
            "precip": "",
        })

    today = days[0] if days else {}
    ws = str(now.get("windScale") or "")
    return {
        "desc": str(now.get("text") or "多云"),
        "temp": _qw_temp(now.get("temp")),
        "feels": _qw_temp(now.get("feelsLike")),
        "humi": _qw_humi(now.get("humidity")),
        "wind": (ws + "级") if ws else "--",
        "tmin": today.get("tmin", "--"),
        "tmax": today.get("tmax", "--"),
        "hours": hours,
        "days": days,
    }, None


def fetch_weather() -> tuple[dict, str | None]:
    if _weather_source() == "qweather":
        d, e = fetch_weather_qweather()
        if d:
            return d, None
        # 和风失败 → 回落 Open-Meteo
    lat, lon = _latlon()
    url = ("https://api.open-meteo.com/v1/forecast"
           f"?latitude={lat}&longitude={lon}"
           "&current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code"
           "&daily=temperature_2m_max,temperature_2m_min"
           "&timezone=Asia%2FShanghai&forecast_days=1")
    j, e = _http_json(url, timeout=6, tries=2)
    if j is None:
        return {"desc": "--", "temp": "--", "humi": "--", "feels": "--"}, e
    try:
        cur = j["current"]
        daily = j.get("daily", {})
        tmax = daily.get("temperature_2m_max", [None])[0]
        tmin = daily.get("temperature_2m_min", [None])[0]
        code = int(cur.get("weather_code", 0))
        temp = f"{tmin:.0f}~{tmax:.0f}°" if tmin is not None and tmax is not None \
            else f"{cur['temperature_2m']:.0f}°"
        return {
            "desc": WMO_DESC.get(code, "多云"),
            "temp": temp,
            "humi": f"{cur.get('relative_humidity_2m', 0):.0f}%",
            "feels": f"{cur.get('apparent_temperature', 0):.0f}°",
        }, None
    except Exception as e:
        return {"desc": "--", "temp": "--", "humi": "--", "feels": "--"}, str(e)[:200]


def _fmt_temp(v) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "--"
    if abs(x) < 0.5:
        x = 0.0
    return f"{x:.0f}°"


def _wind_level(kmh) -> str:
    """km/h -> 蒲福风级（屏幕上只给整数级）。"""
    try:
        v = float(kmh)
    except (TypeError, ValueError):
        return "--"
    bounds = [1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118]
    for i, b in enumerate(bounds):
        if v < b:
            return f"{i}级"
    return "12级"


WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def fetch_weather_detail() -> tuple[dict, str | None]:
    """天气页用的详细数据：当前 + 未来 6 小时 + 4 天。"""
    if _weather_source() == "qweather":
        d, e = fetch_weather_detail_qweather()
        if d:
            return d, None
        # 和风失败 → 回落 Open-Meteo
    lat, lon = _latlon()
    url = ("https://api.open-meteo.com/v1/forecast"
           f"?latitude={lat}&longitude={lon}"
           "&current=temperature_2m,relative_humidity_2m,apparent_temperature,"
           "weather_code,wind_speed_10m"
           "&hourly=temperature_2m,weather_code,precipitation_probability"
           "&daily=weather_code,temperature_2m_max,temperature_2m_min,"
           "precipitation_probability_max"
           "&timezone=Asia%2FShanghai&forecast_days=4")
    j, e = _http_json(url, timeout=6, tries=2)
    if j is None:
        return {}, e
    try:
        cur = j.get("current") or {}
        code = int(cur.get("weather_code") or 0)
        hourly = j.get("hourly") or {}
        htimes = hourly.get("time") or []
        htemp = hourly.get("temperature_2m") or []
        hcode = hourly.get("weather_code") or []
        hprob = hourly.get("precipitation_probability") or []
        now_hour = datetime.now().strftime("%Y-%m-%dT%H:00")
        try:
            idx = htimes.index(now_hour)
        except ValueError:
            idx = 0
        hours = []
        for k in range(idx, min(idx + 6, len(htimes))):
            c = hcode[k] if k < len(hcode) and hcode[k] is not None else 0
            p = hprob[k] if k < len(hprob) and hprob[k] is not None else None
            t = htemp[k] if k < len(htemp) and htemp[k] is not None else None
            hours.append({
                "time": "现在" if k == idx else htimes[k][11:16],
                "temp": f"{t:.0f}°" if t is not None else "--",
                "desc": WMO_DESC.get(int(c), ""),
                "precip": f"{p:.0f}%" if p is not None else "",
            })
        daily = j.get("daily") or {}
        dtimes = daily.get("time") or []
        dmax = daily.get("temperature_2m_max") or []
        dmin = daily.get("temperature_2m_min") or []
        dcode = daily.get("weather_code") or []
        dprob = daily.get("precipitation_probability_max") or []
        days = []
        for i, ds in enumerate(dtimes[:4]):
            try:
                dt = datetime.strptime(ds, "%Y-%m-%d")
            except ValueError:
                continue
            label = ("今天", "明天", "后天")[i] if i < 3 else WEEKDAY_CN[dt.weekday()]
            c = dcode[i] if i < len(dcode) and dcode[i] is not None else 0
            p = dprob[i] if i < len(dprob) and dprob[i] is not None else None
            days.append({
                "label": label,
                "date": f"{dt.month}/{dt.day}",
                "desc": WMO_DESC.get(int(c), "多云"),
                "tmin": _fmt_temp(dmin[i]) if i < len(dmin) else "--",
                "tmax": _fmt_temp(dmax[i]) if i < len(dmax) else "--",
                "precip": f"{p:.0f}%" if p is not None else "",
            })
        today = days[0] if days else {}
        return {
            "desc": WMO_DESC.get(code, "多云"),
            "temp": _fmt_temp(cur.get("temperature_2m")),
            "feels": _fmt_temp(cur.get("apparent_temperature")),
            "humi": f"{cur.get('relative_humidity_2m', 0):.0f}%",
            "wind": _wind_level(cur.get("wind_speed_10m")),
            "tmin": today.get("tmin", "--"),
            "tmax": today.get("tmax", "--"),
            "hours": hours,
            "days": days,
        }, None
    except Exception as e:
        return {}, str(e)[:200]


# 腾讯分时（当日逐分钟收盘价）。一次只能查一个代码，多代码用逗号会被拒：
# {"code": -1, "msg": "code param error"}
TREND_URL = "https://web.ifzq.gtimg.cn/appstock/app/minute/query?code="


def fetch_index_trend(code: str, timeout: int = 4) -> tuple[dict, str | None]:
    """单个指数的分时数据。

    返回 {'points': [(hhmm, price), ...], 'prev_close': float, 'last': float}
    """
    j, e = _http_json(TREND_URL + code, timeout=timeout, tries=1,
                       headers={"User-Agent": "Mozilla/5.0"})
    if j is None:
        return {}, e
    try:
        node = (j.get("data") or {}).get(code) or {}
        series = ((node.get("data") or {}).get("data")) or []
        pts = []
        for line in series:
            f = str(line).split()
            if len(f) < 2:
                continue
            try:
                pts.append((f[0], float(f[1])))
            except ValueError:
                continue
        prev = None
        qt = ((node.get("qt") or {}).get(code)) or []
        if len(qt) > 4:
            try:
                prev = float(qt[4])
            except (TypeError, ValueError):
                prev = None
        date = ((node.get("data") or {}).get("date")) or ""
        return {"points": pts, "prev_close": prev, "date": date}, None
    except Exception as ex:
        return {}, str(ex)[:200]


def _fmt2(v) -> str:
    try:
        return f"{float(v):.2f}"
    except (TypeError, ValueError):
        return "--"


def fetch_quotes() -> tuple[dict, str | None]:
    """返回 {'indices': [...], 'stocks': [...]}

    指数取全部（watchlist 5 条）：总览页只渲染前 3 条，股市页用全部 + 开高低。
    """
    idx = {"indices": [], "stocks": []}
    errs = []

    ov, e = _run_json(["python3", "scripts/market.py", "overview"])
    if ov and ov.get("ok"):
        for it in ov.get("indices", []):
            full = it.get("display_name") or it.get("name", "")
            # 只用固定简称映射，避免"上证指数".replace("证","") 得到"上"这种事故
            name = INDEX_SHORT.get(full, full.replace("指数", ""))
            idx["indices"].append({
                "name": name,
                "symbol": it.get("symbol", ""),
                "value": f"{it.get('price', 0):.2f}",
                "chg": f"{it.get('change_pct', 0):+.2f}%",
                "open": _fmt2(it.get("open")),
                "high": _fmt2(it.get("high")),
                "low": _fmt2(it.get("low")),
            })
    else:
        errs.append(f"market: {e or 'ok=false'}")

    q, e = _run_json(["python3", "scripts/quote.py"])
    if q and q.get("ok"):
        # 按 watchlist 顺序取前 5
        for it in q.get("quotes", []):
            if len(idx["stocks"]) >= 5:
                break
            name = it.get("display_name") or it.get("name", "")
            # 中芯国际 A/H 同名，不做区分屏幕上会有两行一样的名字
            mkt = it.get("market", "")
            if mkt in ("A", "HK") and (name == "中芯国际"):
                name = name + ("A" if mkt == "A" else "H")
            if len(name) > 5:
                name = name[:4] + "…"
            idx["stocks"].append({
                "name": name,
                "price": f"{it.get('price', 0):.2f}",
                "chg": f"{it.get('change_pct', 0):+.2f}%",
                "open": _fmt2(it.get("open")),
                "high": _fmt2(it.get("high")),
                "low": _fmt2(it.get("low")),
            })
    else:
        errs.append(f"quote: {e or 'ok=false'}")

    return idx, ("; ".join(errs) if errs else None)


def _fetch_with_icalbuddy(limit: int = 4):
    """用 icalBuddy 抓今日事件（含循环事件），不可用时返回 None。

    AppleScript 的 every event ... whose start date >= todayStart 只匹配事件主
    记录的开始日期；循环事件的主记录是最初创建那天，永远不等于今天，于是
    每天循环的日程（如 21:00 做眼保健操）全部漏掉。icalBuddy 读 Calendar
    数据库并自行展开 recurrence，结果正确。

    前置条件：给 /opt/homebrew/bin/icalBuddy 授予完全磁盘访问，否则它只报
    error: No calendars. —— 那时本函数返回 None，调用方回退到 AppleScript。
    """
    exe = '/opt/homebrew/bin/icalBuddy'
    if not os.path.exists(exe):
        return None
    try:
        out = subprocess.run(
            [exe, '-nc', '-npn', '-b', '', '-tf', '%H:%M',
             '-eep', 'notes,url,location,attendees',
             'eventsToday'],
            capture_output=True, text=True, timeout=20)
    except Exception:
        return None
    err = (out.stderr or '')
    if 'No calendars' in err or out.returncode != 0:
        return None
    events = []
    for line in (out.stdout or '').splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(
            r'^[^0-9]*(\d{1,2}:\d{2})(?:\s*[-~]\s*\d{1,2}:\d{2})?\s+(.+)$',
            line)
        if m:
            tstr, title = m.group(1), m.group(2).strip()
        else:
            tstr, title = '--:--', line.strip()
        if not title:
            continue
        events.append({'time': tstr, 'title': title, 'right': ''})
        if len(events) >= limit:
            break
    return events


REMINDERS_JXA = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "tools", "reminders.jxa")


def _fetch_reminders_today():
    """读 Apple 提醒事项（EventKit），返回今天该显示的条目。

    规则：今天到期 -> 显示；已逾期但有循环规则且今天轮到 -> 显示。
    逾期且没有循环规则的不显示（那是一次性欠账，不是今天的日程）。
    """
    if not os.path.exists(REMINDERS_JXA):
        return []
    try:
        out = subprocess.run(["osascript", "-l", "JavaScript", REMINDERS_JXA],
                             capture_output=True, text=True, timeout=20)
        items = json.loads((out.stdout or "[]").strip() or "[]")
    except Exception:
        return []
    today = datetime.now().date()
    res = []
    for it in items:
        try:
            h = int(it.get("h", 0))
            mi = int(it.get("mi", 0))
            if h < 0 or h > 23 or mi < 0 or mi > 59:
                h, mi = None, None
            due = datetime(int(it["y"]), int(it["m"]), int(it["d"]),
                           h or 0, mi or 0)
        except Exception:
            continue
        freq = str(it.get("freq", "none"))
        try:
            interval = max(1, int(it.get("interval", 1) or 1))
        except Exception:
            interval = 1
        hit = due.date() == today
        if not hit and due.date() < today:
            days = (today - due.date()).days
            if freq == "0":
                hit = days % interval == 0
            elif freq == "1":
                hit = days % (7 * interval) == 0
        if not hit:
            continue
        tstr = ("%02d:%02d" % (h, mi)) if h is not None else "--:--"
        res.append({"time": tstr, "title": it.get("title", ""), "right": ""})
    return res


def _merge_reminders(events, limit: int = 4):
    seen = {e.get("title") for e in events}
    for r in _fetch_reminders_today():
        t = r.get("title")
        if t and t not in seen:
            events.append(r)
            seen.add(t)
        if len(events) >= limit * 2:
            break
    return events


def fetch_calendar(limit: int = 4) -> tuple[list[dict], str | None]:
    """Mac 日历今日事件（icalBuddy）。无权限/无日历时退化为提醒事项。"""
    events = []
    msg = None

    # 0) 优先 icalBuddy（能展开循环事件）；不可用时再走 AppleScript
    _ib = _fetch_with_icalbuddy(limit)
    if _ib is not None:
        _evs = _merge_reminders(list(_ib), limit)
        if _evs:
            return _evs[:limit], None
        return [{"time": "--:--", "title": "今天没有日程", "right": ""}], None

    # 1) 优先问 Calendar.app（osascript Apple Events）
    #    不用 icalBuddy：它需要终端拿到"完全磁盘访问权"，实测一直报
    #    "error: No calendars."，但 Calendar.app 里明明有 12 个日历。
    try:
        script = (
            'tell application "Calendar"\n'
            '  set todayStart to current date\n'
            '  set hours of todayStart to 0\n'
            '  set minutes of todayStart to 0\n'
            '  set seconds of todayStart to 0\n'
            '  set todayEnd to todayStart + 1 * days\n'
            '  set out to ""\n'
            '  repeat with c in calendars\n'
            '    repeat with e in (every event of c whose start date \u2265 todayStart and start date < todayEnd)\n'
            '      set out to out & (summary of e) & "|" & (start date of e as string) & linefeed\n'
            '    end repeat\n'
            '  end repeat\n'
            '  return out\n'
            'end tell'
        )
        out = subprocess.run(["osascript", "-e", script],
                             capture_output=True, text=True, timeout=25)
        # -600 = "应用程序没有运行"。Calendar.app 不常驻，被系统休眠回收后
        # osascript 一问就报这个，以前会直接放弃并按「无日程」渲染。
        # 这里拉起一次（不抢焦点）再重试，成功与否都只影响这一次抓取。
        if "-600" in (out.stderr or ""):
            subprocess.run(["open", "-g", "-a", "Calendar"],
                           capture_output=True, timeout=12)
            for _ in range(12):
                time.sleep(1)
                retry = subprocess.run(["osascript", "-e", script],
                                       capture_output=True, text=True, timeout=25)
                if "-600" not in (retry.stderr or ""):
                    out = retry
                    break
        txt = (out.stdout or "").strip()
        if txt:
            for line in txt.splitlines():
                line = line.strip()
                if not line or "|" not in line:
                    continue
                title, _, datestr = line.partition("|")
                title = title.strip()
                if not title:
                    continue
                events.append({"time": _extract_time(datestr), "title": title, "right": ""})
        elif (out.stderr or "").strip():
            msg = f"calendar: {out.stderr.strip()[:80]}"
    except Exception as e:
        msg = f"calendar: {str(e)[:80]}"

    # 2) 没有日历数据就用提醒事项兜底（有到期时间的未完成项）
    if not events:
        try:
            out = subprocess.run(["remindctl", "show"], capture_output=True,
                                 text=True, timeout=15)
            for line in (out.stdout or "").splitlines():
                if "[ ]" not in line:
                    continue
                # "[6] [ ] 间隔性休息 [Reminders] — 2025年9月25日 11:00"
                body = line.split("[ ]", 1)[1].strip()
                title = body.split("[", 1)[0].strip()
                t = _extract_time(body)
                events.append({"time": t, "title": title, "right": ""})
                if len(events) >= limit:
                    break
        except Exception as e:
            msg = (msg + "; " if msg else "") + f"remindctl: {str(e)[:80]}"

    # 2.5) 合并提醒事项（今天到期 / 循环轮到今天的）
    events = _merge_reminders(events, limit)

    # 3) 都空 -> 占位
    if not events:
        events = [{"time": "--:--", "title": "今天没有日程", "right": ""}]

    # 按时间升序排。全天事件（"全天"）没有具体时刻，排在当日最前，
    # 这与日历 App 里的默认顺序一致；"--:--" 占位项排最后。
    def _sort_key(e: dict):
        t = e.get("time", "") or ""
        if t == "全天":
            return (0, 0, 0)
        if ":" in t:
            hh, _, mm = t.partition(":")
            try:
                return (1, int(hh), int(mm))
            except ValueError:
                pass
        return (2, 0, 0)

    events.sort(key=_sort_key)
    return events[:limit], msg


def _extract_time(s: str) -> str:
    import re
    m = re.search(r"(\d{1,2}):(\d{2})", s or "")
    if m:
        return f"{int(m.group(1)):02d}:{m.group(2)}"
    m = re.search(r"(\d{1,2})点", s or "")
    if m:
        return f"{int(m.group(1)):02d}:00"
    return "全天"


def build() -> tuple[dict, list[str]]:
    errs = []
    wx, e = fetch_weather()
    if e:
        errs.append(f"weather: {e}")
    quotes, e = fetch_quotes()
    if e:
        errs.append(e)
    events, e = fetch_calendar()
    if e:
        errs.append(f"calendar: {e}")

    data = {
        "events": events,
        "weather": wx,
        "indoor": {"temp": "--", "humi": "--"},
        "indices": quotes["indices"],
        "stocks": quotes["stocks"],
    }
    return data, errs


if __name__ == "__main__":
    data, errs = build()
    print(json.dumps({"ok": not errs, "errors": errs, "data": data},
                     ensure_ascii=False, indent=2))
