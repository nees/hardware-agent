#!/usr/bin/env python3
"""会议纪要列表数据源：扫最近几场会议纪要（md）。

纪要文件由 core/meeting/session.py 写在 ~/Documents/mynotebook/会议纪要/，
格式固定：

    # 会议

    - 时间：2026-12-16 21:44
    - 句数：7

    ## 一句话摘要
    ...

只读文件、不改内容。目录不存在或解析失败时返回空列表，不抛异常。
"""
from __future__ import annotations

import os
import time

MINUTES_DIR = os.path.expanduser("~/Documents/mynotebook/会议纪要")

_CACHE = {"ts": 0.0, "items": []}
_CACHE_TTL = 30.0


def _parse(path: str):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read(8000)
    except OSError:
        return None

    when = ""
    nlines = ""
    summary = ""
    lines = text.splitlines()
    for i, raw in enumerate(lines):
        s = raw.strip()
        if s.startswith("- 时间"):
            when = s.split("：", 1)[-1].strip() if "：" in s else s.split(":", 1)[-1].strip()
        elif s.startswith("- 句数"):
            nlines = s.split("：", 1)[-1].strip() if "：" in s else s.split(":", 1)[-1].strip()
        elif s.startswith("## 一句话摘要"):
            buf = []
            for nxt in lines[i + 1:]:
                t = nxt.strip()
                if t.startswith("## "):
                    break
                if t:
                    buf.append(t)
                elif buf:
                    break
            summary = " ".join(buf)
            break

    if not when:
        return None
    return {
        "time": when,
        "nlines": nlines or "?",
        "summary": summary,
        "file": os.path.basename(path),
    }


def recent(limit: int = 5) -> list[dict]:
    """最近 limit 场会议纪要（按文件 mtime 倒序）。"""
    now = time.time()
    if _CACHE["items"] and now - _CACHE["ts"] < _CACHE_TTL:
        return _CACHE["items"][:limit]

    try:
        names = [n for n in os.listdir(MINUTES_DIR) if n.endswith(".md")]
    except OSError:
        return []

    def mtime(n: str) -> float:
        try:
            return os.path.getmtime(os.path.join(MINUTES_DIR, n))
        except OSError:
            return 0.0

    names.sort(key=mtime, reverse=True)
    items = []
    for n in names[: max(limit * 2, limit)]:
        it = _parse(os.path.join(MINUTES_DIR, n))
        if it:
            items.append(it)
        if len(items) >= limit:
            break
    _CACHE.update(ts=now, items=items)
    return items[:limit]


if __name__ == "__main__":
    for it in recent(8):
        print(f"{it['time']}  {it['nlines']}句  {it['summary'][:40]}")
