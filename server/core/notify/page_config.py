# -*- coding: utf-8 -*-
"""屏幕页面的刷新频率与数据源配置（运行时生效，不用重启）。

原来这些值写死在代码里：
  - 天气缓存 300s、行情 120s、日程 120s、邮件 300s、内存 20s
  - 新闻抓取缓存 600s、新闻轮播 10s 一片
  - 主区刷新循环 20s、日程刷新 300s
  - 天气坐标（上海 31.23/121.47）
  - 新闻源 URL（AIHOT / HN）
  - 主区天气/行情刷新周期（30s 交易时段 / 900s 天气 / 300s 日程）

现在统一放这里，存 data/page_config.json，修改立即生效。
默认值 == 原来的硬编码常量，所以**没有这个文件时行为与之前完全一致**。
"""
import json
import os
import threading
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PATH = os.path.join(_ROOT, "data", "page_config.json")

DEFAULTS = {
    # ---- 各页数据缓存 TTL（秒）----
    "weather_ttl": 300.0,
    "trend_ttl": 120.0,
    "calendar_ttl": 120.0,
    "mail_ttl": 300.0,
    "mem_ttl": 20.0,
    "news_ttl": 600.0,
    # ---- 新闻轮播节奏（毫秒，固件按 epoch 算 slot）----
    "news_interval_ms": 10000,
    # ---- 服务端后台刷新循环 ----
    "main_loop_sec": 20,
    "calendar_refresh_sec": 300,
    # ---- 主区（总览）刷新周期（秒）----
    "quotes_trading_sec": 30,
    "quotes_off_sec": 300,
    "weather_main_sec": 900,
    # ---- 天气源 ----
    "weather_source": "qweather",
    "weather_lat": 31.23,
    "weather_lon": 121.47,
    "weather_city": "上海",
    # ---- 新闻源 ----
    "news_sources": ["aihot", "hn"],
    "aihot_url": "https://aihot.news/api/v1/agent/latest",
    "hn_url": "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=8",
}

# (最小值, 最大值) —— 越界直接拒绝，避免把刷新周期设成 0 把外网打成筛子
RANGES = {
    "weather_ttl": (30, 7200),
    "trend_ttl": (10, 3600),
    "calendar_ttl": (10, 3600),
    "mail_ttl": (30, 7200),
    "mem_ttl": (2, 600),
    "news_ttl": (30, 7200),
    "news_interval_ms": (2000, 60000),
    "main_loop_sec": (5, 300),
    "calendar_refresh_sec": (30, 3600),
    "quotes_trading_sec": (10, 600),
    "quotes_off_sec": (30, 3600),
    "weather_main_sec": (60, 7200),
    "weather_lat": (-90.0, 90.0),
    "weather_lon": (-180.0, 180.0),
}

KNOWN_NEWS_SOURCES = ("aihot", "hn")

_lock = threading.Lock()
_cache = {"ts": 0.0, "data": None}
_CACHE_TTL = 2.0  # 2 秒内的重复 get 不再读盘，避免每页渲染多次 open


def path() -> str:
    return _PATH


def _read_file():
    try:
        with open(_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _merged() -> dict:
    now = time.time()
    if _cache["data"] is not None and now - _cache["ts"] < _CACHE_TTL:
        return _cache["data"]
    data = dict(DEFAULTS)
    raw = _read_file()
    for k, v in raw.items():
        if k in DEFAULTS:
            data[k] = v
    _cache.update(ts=now, data=data)
    return data


def get(key, default=None):
    d = _merged()
    if key in d:
        return d[key]
    return DEFAULTS.get(key, default)


def get_float(key):
    try:
        return float(get(key))
    except (TypeError, ValueError):
        return float(DEFAULTS[key])


def get_int(key):
    try:
        return int(get(key))
    except (TypeError, ValueError):
        return int(DEFAULTS[key])


def snapshot() -> dict:
    """全部配置项 + 是否被文件覆盖 + 默认值。给 Web 页面用。"""
    raw = _read_file()
    d = _merged()
    out = {}
    for k, dv in DEFAULTS.items():
        out[k] = {
            "value": d.get(k, dv),
            "default": dv,
            "source": "file" if k in raw else "default",
        }
    return out


def _validate(key, value):
    """返回 (ok, coerced_value_or_error)。"""
    if key not in DEFAULTS:
        return False, "未知配置项: %s" % key
    dv = DEFAULTS[key]
    if key in RANGES:
        try:
            num = float(value)
        except (TypeError, ValueError):
            return False, "%s 必须是数字" % key
        lo, hi = RANGES[key]
        if not (lo <= num <= hi):
            return False, "%s 超出范围 %s~%s（收到 %s）" % (key, lo, hi, value)
        if isinstance(dv, int) and not isinstance(dv, bool):
            return True, int(round(num))
        return True, num
    if key == "news_sources":
        if isinstance(value, str):
            value = [x.strip() for x in value.replace("，", ",").split(",") if x.strip()]
        if not isinstance(value, list):
            return False, "news_sources 必须是数组或逗号分隔字符串"
        cleaned = []
        for v in value:
            v = str(v).strip().lower()
            if v not in KNOWN_NEWS_SOURCES:
                return False, "未知新闻源: %s（可用：%s）" % (
                    v, "、".join(KNOWN_NEWS_SOURCES))
            if v not in cleaned:
                cleaned.append(v)
        if not cleaned:
            return False, "至少保留一个新闻源"
        return True, cleaned
    if key in ("aihot_url", "hn_url"):
        s = str(value or "").strip()
        if not (s.startswith("http://") or s.startswith("https://")):
            return False, "%s 必须是 http(s) 地址" % key
        if len(s) > 500:
            return False, "%s 太长" % key
        return True, s
    if key == "weather_source":
        s = str(value or "").strip()
        if s not in ("qweather", "open-meteo"):
            return False, "支持 qweather（和风）/ open-meteo"
        return True, s
    if key == "weather_city":
        s = str(value or "").strip()
        if len(s) > 20:
            return False, "城市名太长"
        return True, s
    return False, "不支持修改 %s" % key


def save(changes: dict) -> dict:
    """校验 → 合并 → 原子写。任一项不合法整体拒绝。"""
    errors = []
    new = dict(_read_file())
    for k, v in (changes or {}).items():
        ok, res = _validate(k, v)
        if not ok:
            errors.append(res)
            continue
        new[k] = res
    if errors:
        return {"ok": False, "errors": errors}
    try:
        os.makedirs(os.path.dirname(_PATH), exist_ok=True)
        if os.path.isfile(_PATH):
            stamp = time.strftime("%Y%m%d%H%M%S")
            try:
                with open(_PATH, "rb") as src, open(_PATH + ".bak." + stamp, "wb") as dst:
                    dst.write(src.read())
            except Exception:
                pass
        tmp = _PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _PATH)
    except Exception as e:
        return {"ok": False, "errors": ["写盘失败: %s" % e]}
    _cache["ts"] = 0.0  # 让下一次 get 立即读到新值
    _cache["data"] = None
    return {"ok": True, "errors": [], "values": _merged(), "path": _PATH}
