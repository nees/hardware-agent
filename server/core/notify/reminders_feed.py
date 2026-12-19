#!/usr/bin/env python3
"""主动播报条目：data/reminders.json 里到点由设备念出来的定时提醒。

语音里说「21 点提醒我做眼保健操」→ set_reminder 工具写这份文件 →
notify_server._reminder_loop 到点广播。日程页下半块列的就是它。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime

STORE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data", "reminders.json")

# OpenClaw 定时任务库（同一台机器上的 gateway）。
# 「主动播报」右栏除了 reminders.json 里语音临时设的提醒，也要列每天固定念的那些
# （早间新闻 7:00、晚间股票 20:00、洗澡/睡觉提醒…）：它们挂在 OpenClaw 的
# automations 里，payload 带 xz-notify.sh / voice-news-xiaozhi.sh 的就是让设备念的那类。
AUTOMATIONS_DB = os.path.expanduser("~/.openclaw/state/openclaw.sqlite")


def _cron_field_match(field: str, value: int) -> bool:
    """极简 cron 字段匹配：支持 *、5、1-5、*/10、1,3,5 这几种写法。"""
    for part in (field or "").split(","):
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
                continue
        if base in ("*", ""):
            if value % step == 0:
                return True
            continue
        try:
            if "-" in base:
                a, _, b = base.partition("-")
                lo, hi = int(a), int(b)
            else:
                lo = hi = int(base)
        except ValueError:
            continue
        if lo <= value <= hi and (value - lo) % step == 0:
            return True
    return False


def _cron_today(expr: str, now: datetime):
    """今天是否排期；是则返回 (hour, minute)，否则 None。"""
    parts = (expr or "").split()
    if len(parts) != 5:
        return None
    minute, hour, dom, mon, dow = parts
    if not _cron_field_match(mon, now.month):
        return None
    # cron 的 dow：0=周日，1=周一 … 6=周六
    cron_dow = (now.weekday() + 1) % 7
    dom_ok = dom == "*" or _cron_field_match(dom, now.day)
    dow_ok = dow == "*" or _cron_field_match(dow, cron_dow)
    if dom != "*" and dow != "*":
        day_ok = dom_ok or dow_ok
    else:
        day_ok = dom_ok and dow_ok
    if not day_ok:
        return None
    hours = [h for h in range(24) if _cron_field_match(hour, h)]
    mins = [m for m in range(60) if _cron_field_match(minute, m)]
    if not hours or not mins:
        return None
    return hours[0], mins[0]


def _extract_detail(payload: dict) -> str:
    """从 OpenClaw cron job 的 payload 里抠出真正要念的文本（抠不到返回空）。

    常见写法：bash ~/.openclaw/workspace/scripts/xz-notify.sh "晚上好，十点了，该洗澡了。"
    """
    msg = str((payload or {}).get("message") or "")
    if not msg:
        return ""
    for pat in (r'xz-notify\.sh\s+"([^"]+)"', r"xz-notify\.sh\s+'([^']+)'"):
        m = re.search(pat, msg)
        if m:
            return m.group(1).strip()
    return ""


def scheduled_today(limit: int = 3) -> list[dict]:
    """今天排期的「固定主动播报」：OpenClaw automations 里让设备念的那些。

    只读打开 sqlite（mode=ro），读不到就返回空 —— 页面照常画 reminders.json 的条目。
    已播/待播看 state_json.lastRunAtMs 是否已过今天排期时刻。
    """
    now = datetime.now()
    out = []
    try:
        import sqlite3
        con = sqlite3.connect("file:%s?mode=ro" % AUTOMATIONS_DB,
                              uri=True, timeout=1)
        rows = con.execute(
            "select name, job_json, state_json from cron_jobs where enabled = 1"
        ).fetchall()
        con.close()
    except Exception:
        return out
    for name, job_json, state_json in rows:
        try:
            job = json.loads(job_json or "{}")
            state = json.loads(state_json or "{}")
        except Exception:
            continue
        payload = json.dumps(job.get("payload") or {}, ensure_ascii=False)
        if "xz-notify.sh" not in payload and "voice-news-xiaozhi" not in payload:
            continue
        sched = job.get("schedule") or {}
        if sched.get("kind") != "cron":
            continue
        hm = _cron_today(sched.get("expr", ""), now)
        if hm is None:
            continue
        hh, mm = hm
        due = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        last = state.get("lastRunAtMs")
        fired = bool(last) and last / 1000.0 >= due.timestamp()
        out.append({"time": "%02d:%02d" % (hh, mm),
                    "text": str(job.get("name") or name).strip(),
                    "detail": _extract_detail(job.get("payload") or {}),
                    "fired": fired, "kind": "auto"})
    out.sort(key=lambda x: (x["time"], x["text"]))
    return out[:limit]


def today(limit: int = 3) -> list[dict]:
    """今天到点的提醒/定时播报，按时间升序：[{time, text, fired}]。

    统一读 data/cron.json（周期 cron + 一次性提醒都在这一份表里）。
    """
    try:
        from core import cron_store
        return cron_store.todays()[:limit]
    except Exception:
        return []
