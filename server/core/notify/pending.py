# -*- coding: utf-8 -*-
"""离线期间挂起的播报（定时提醒/任务型技能）——设备上线后补播。

为什么要有它：设备的 WebSocket 断开（例如服务重启）后不会立刻重连，
定时任务到点时 broadcast 拿不到在线连接，播报就丢了。把文本存进
data/pending_notify.json，等设备下次 hello 连上来时按顺序补播。

只存文本（TTS 会在补播时重新合成），24 小时过期，最多 20 条。
"""
import json
import os
import threading
import time
import uuid

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
PATH = os.path.join(REPO_ROOT, "data", "pending_notify.json")
TTL = 24 * 3600
MAX = 20
_LOCK = threading.Lock()


def _load():
    if not os.path.isfile(PATH):
        return []
    try:
        with open(PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save(items):
    os.makedirs(os.path.dirname(PATH), exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PATH)


def _fresh(items):
    now = time.time()
    return [it for it in items if isinstance(it, dict)
            and now - float(it.get("ts") or 0) < TTL
            and str(it.get("text") or "").strip()]


def add(text, source=""):
    text = str(text or "").strip()
    if not text:
        return False
    with _LOCK:
        items = _fresh(_load())
        items.append({
            "id": uuid.uuid4().hex[:12],
            "ts": time.time(),
            "text": text[:500],
            "source": str(source or "")[:80],
        })
        items = items[-MAX:]
        _save(items)
    return True


def pop_all():
    """取出并清空所有未过期的挂起播报。"""
    with _LOCK:
        items = _fresh(_load())
        if items:
            _save([])
        return items


def count():
    with _LOCK:
        return len(_fresh(_load()))
