# -*- coding: utf-8 -*-
"""定时与提醒表（data/cron.json）—— 原来 cron.json 与 reminders.json 合并成一套。

每条 = 何时 + 做什么：
  何时：expr（5 段 cron，周期） 或 once（"YYYY-MM-DD HH:MM"，一次性）
  做什么：say（固定文本，直接播报，不过 LLM） 或 skill（task 型技能 id）
  [{"id": "daily_news", "name": "每日语音新闻播报", "expr": "0 7 * * *",
    "skill": "daily_news", "enabled": true, "last_run": "2026-12-18 07:00",
    "last_result": "…"}]
  [{"id": "rem_…", "name": "喝水", "once": "2026-12-18 21:00",
    "say": "时间到了，该喝水了。", "enabled": true, "done": false}]

notify_server 里统一的 _schedule_loop 每 20 秒扫一次：到点 → say 直接播 / skill 跑技能；
once 任务执行后 done=true 不再触发。
"""
import json
import os
from datetime import datetime

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PATH = os.path.join(_ROOT, "data", "cron.json")

_cache = {"mtime": None, "data": None}


def path():
    return _PATH


def load():
    try:
        mt = os.path.getmtime(_PATH)
    except OSError:
        return []
    if _cache["mtime"] == mt and _cache["data"] is not None:
        return _cache["data"]
    try:
        with open(_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            data = []
    except Exception:
        data = []
    _cache.update(mtime=mt, data=data)
    return data


def parse_once(value):
    """解析一次性时间（YYYY-MM-DD HH:MM / YYYY-MM-DDTHH:MM），失败返回 None。"""
    s = str(value or "").strip().replace("T", " ").replace("/", "-")
    if not s:
        return None
    for fmt, n in (("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d %H:%M:%S", 19)):
        try:
            return datetime.strptime(s[:n], fmt)
        except ValueError:
            continue
    return None


def normalize_once(value):
    dt = parse_once(value)
    return dt.strftime("%Y-%m-%d %H:%M") if dt else ""


def save(jobs):
    tmp = _PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(jobs, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _PATH)
    _cache.update(mtime=None, data=None)


# ---------------- cron 表达式匹配（5 段：分 时 日 月 周） ----------------

def _field_match(field, value, lo, hi):
    for part in str(field or "").split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        base = part
        if "/" in part:
            base, _, st = part.partition("/")
            try:
                step = max(1, int(st))
            except ValueError:
                step = 1
        try:
            if base in ("*", "?"):
                start, end = lo, hi
            elif "-" in base:
                a, _, b = base.partition("-")
                start, end = int(a), int(b)
            else:
                start = end = int(base)
        except ValueError:
            continue
        if start < lo:
            start = lo
        if end > hi:
            end = hi
        for v in range(start, end + 1):
            if v == value and (v - start) % step == 0:
                return True
    return False


def todays(now=None):
    """今天排期的条目：[{time:"HH:MM", text:name, fired}]（给屏幕/页面用）。"""
    now = now or datetime.now()
    day = now.strftime("%Y-%m-%d")
    out = []
    for job in load():
        if not job.get("enabled", True):
            continue
        if job.get("once") or (not job.get("expr") and not job.get("skill")
                               and job.get("say")):
            dt = parse_once(job.get("once"))
            if not dt or dt.strftime("%Y-%m-%d") != day:
                continue
            out.append({
                "time": dt.strftime("%H:%M"),
                "text": str(job.get("name") or job.get("say") or ""),
                "fired": bool(job.get("done")
                              or str(job.get("last_run") or "").startswith(day)),
            })
            continue
        times = []
        for h in range(24):
            for m in range(60):
                if cron_match(job.get("expr") or "",
                              now.replace(hour=h, minute=m, second=0, microsecond=0)):
                    times.append("%02d:%02d" % (h, m))
        if not times:
            continue
        fired = str(job.get("last_run") or "").startswith(day)
        for t in times:
            out.append({"time": t,
                        "text": str(job.get("name") or job.get("skill") or ""),
                        "fired": fired})
    out.sort(key=lambda x: x["time"])
    return out


def cron_match(expr, now=None):
    """当前这一分钟是否命中 cron 表达式（5 段：分 时 日 月 周）。"""
    parts = str(expr or "").split()
    if len(parts) != 5:
        return False
    now = now or datetime.now()
    minute, hour, dom, mon, dow = parts
    if not _field_match(minute, now.minute, 0, 59):
        return False
    if not _field_match(hour, now.hour, 0, 23):
        return False
    if not _field_match(mon, now.month, 1, 12):
        return False
    cron_dow = (now.weekday() + 1) % 7   # cron: 0=周日
    dom_star = dom in ("*", "?")
    dow_star = dow in ("*", "?")
    dom_ok = dom_star or _field_match(dom, now.day, 1, 31)
    dow_ok = dow_star or _field_match(dow, cron_dow, 0, 6)
    if dom_star and dow_star:
        return True
    if dom_star:
        return dow_ok
    if dow_star:
        return dom_ok
    return dom_ok or dow_ok
