# -*- coding: utf-8 -*-
"""长期记忆：结构化事实/偏好，存 data/memories.json。

写入：
  · 语音显式：remember_fact / forget_fact 工具（plugins_func/functions/memory_fact.py）
  · 自动提炼：连接结束时 save_memory() 调 LLM 从对话提炼稳定事实
读取：
  · LocalMemory provider 的 query_memory(query) -> 按相关度取若干条拼成 <memory>
"""
import json
import os
import re
import threading
import time
import uuid
from difflib import SequenceMatcher

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(REPO_ROOT, "data")
PATH = os.path.join(DATA_DIR, "memories.json")
SETTINGS_PATH = os.path.join(DATA_DIR, "memory_settings.json")
DEFAULT_SETTINGS = {"auto_extract": True, "max_items": 200}
_LOCK = threading.RLock()

_TAG = __name__


def _log():
    try:
        from loguru import logger
        return logger.bind(tag=_TAG)
    except Exception:
        return None


def _load_raw():
    if not os.path.isfile(PATH):
        return []
    try:
        with open(PATH, encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("items") if isinstance(d, dict) else d
        return items if isinstance(items, list) else []
    except Exception:
        return []


def _save(items):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "items": items}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, PATH)


def load_settings() -> dict:
    d = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            if "auto_extract" in raw:
                d["auto_extract"] = bool(raw.get("auto_extract"))
            try:
                n = int(raw.get("max_items") or 0)
                if n > 0:
                    d["max_items"] = max(10, min(1000, n))
            except (TypeError, ValueError):
                pass
    except Exception:
        pass
    return d


def save_settings(auto_extract=None, max_items=None) -> dict:
    s = load_settings()
    if auto_extract is not None:
        s["auto_extract"] = bool(auto_extract)
    if max_items is not None:
        try:
            n = int(max_items)
            if n > 0:
                s["max_items"] = max(10, min(1000, n))
        except (TypeError, ValueError):
            pass
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTINGS_PATH)
    return s


def list_items():
    with _LOCK:
        items = _load_raw()
    return sorted(items, key=lambda x: -(float(x.get("updated") or x.get("created") or 0)))


def _norm(s):
    s = str(s or "").lower()
    s = re.sub(r"""[\s\-—_·,.，。!！?？'"“”()（）\[\]【】:：;；]""", "", s)
    return s


def _similar(a, b):
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if na in nb or nb in na:
        return True
    return SequenceMatcher(None, na, nb).ratio() >= 0.82


def add(text, source="manual", tags=None, dedupe=True):
    text = re.sub(r"\s+", " ", str(text or "")).strip()[:300]
    if not text:
        return None
    now = time.time()
    with _LOCK:
        items = _load_raw()
        if dedupe:
            for it in items:
                if _similar(it.get("text", ""), text):
                    it["updated"] = now
                    _save(items)
                    return it
        item = {
            "id": uuid.uuid4().hex[:12],
            "text": text,
            "tags": [str(t).strip() for t in (tags or []) if str(t).strip()][:8],
            "source": str(source or "manual")[:40],
            "created": now,
            "updated": now,
        }
        items.append(item)
        max_n = int(load_settings().get("max_items") or 200)
        if len(items) > max_n:
            items.sort(key=lambda x: float(x.get("updated") or x.get("created") or 0))
            items = items[-max_n:]
        _save(items)
    return item


def delete(mid):
    mid = str(mid or "").strip()
    if not mid:
        return False
    with _LOCK:
        items = _load_raw()
        new = [it for it in items if str(it.get("id")) != mid]
        if len(new) == len(items):
            return False
        _save(new)
    return True


def update(mid, text=None, tags=None):
    mid = str(mid or "").strip()
    with _LOCK:
        items = _load_raw()
        for it in items:
            if str(it.get("id")) == mid:
                if text is not None:
                    t = re.sub(r"\s+", " ", str(text)).strip()[:300]
                    if t:
                        it["text"] = t
                if tags is not None:
                    it["tags"] = [str(t).strip() for t in tags if str(t).strip()][:8]
                it["updated"] = time.time()
                _save(items)
                return it
    return None


def forget(keyword):
    kw = str(keyword or "").strip()
    if len(kw) < 2:
        return 0
    nkw = _norm(kw)
    with _LOCK:
        items = _load_raw()
        keep, removed = [], 0
        for it in items:
            if nkw and nkw in _norm(it.get("text", "")):
                removed += 1
            else:
                keep.append(it)
        if removed:
            _save(keep)
    return removed


def _tokens(text):
    try:
        import jieba
        toks = jieba.lcut_for_search(str(text or ""))
    except Exception:
        toks = list(str(text or ""))
    return [t.strip().lower() for t in toks if t.strip()]


def search_items(query, limit=10):
    q = str(query or "").strip()
    items = list_items()
    if not q:
        return [{"item": it, "score": 0.0} for it in items[:limit]]
    qt = set(_tokens(q))
    nq = _norm(q)
    out = []
    now = time.time()
    for it in items:
        text = str(it.get("text") or "")
        nt = set(_tokens(text))
        overlap = len(qt & nt) if qt else 0
        score = overlap * 1.0
        if nq and (nq in _norm(text) or _norm(text) in nq):
            score += 3.0
        age_days = max(0.0, (now - float(it.get("updated") or it.get("created") or 0)) / 86400.0)
        score += max(0.0, 0.5 - age_days * 0.01)  # 轻微新鲜度加权
        if score > 0:
            out.append({"item": it, "score": score})
    out.sort(key=lambda x: -x["score"])
    return out[:limit]


def build_prompt(query, limit=8, max_chars=1200):
    res = search_items(query, limit=limit)
    if not res:
        return ""
    lines = []
    for r in res:
        t = str((r["item"] or {}).get("text") or "").strip()
        if t:
            lines.append("- " + t)
    if not lines:
        return ""
    s = "\n".join(lines)
    if len(s) > max_chars:
        s = s[:max_chars].rsplit("\n", 1)[0]
    return s


def _dialogue_text(msgs, max_lines=30, max_chars=6000):
    lines = []
    for m in (msgs or []):
        try:
            role = getattr(m, "role", None) or (m.get("role") if isinstance(m, dict) else "")
            content = getattr(m, "content", None)
            if content is None and isinstance(m, dict):
                content = m.get("content")
        except Exception:
            continue
        if role not in ("user", "assistant"):
            continue
        text = str(content or "").strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                j = json.loads(text)
                if isinstance(j, dict):
                    text = str(j.get("content") or j.get("text") or text)
            except Exception:
                pass
        if not text:
            continue
        lines.append(("用户：" if role == "user" else "小智：") + text[:600])
    text = "\n".join(lines[-max_lines:])
    return text[-max_chars:]


_EXTRACT_PROMPT = """你是一个长期记忆提取器。下面是一段用户和小智的对话。
请提取值得长期记住的关于用户的事实与偏好，例如：身份/称呼、家人、工作或正在做的项目、长期习惯、明确偏好（饮食/作息/音乐等）、重要日期、常去地点。
不要提取：天气、新闻、股价、音乐播放、当前时间、寒暄、一次性任务、小智自己说的话、密码/证件号/银行卡等敏感信息。
只输出一个 JSON 字符串数组，每条是一句不超过 40 字、以「用户」开头的中文陈述；没有值得记的就输出 []。不要输出解释或 markdown。

对话：
"""


def extract_facts(msgs):
    text = _dialogue_text(msgs)
    if not text or len(text) < 20:
        return []
    try:
        import yaml
        from core import skill_runner
        with open(os.path.join(DATA_DIR, ".config.yaml"), encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        out = skill_runner._call_llm_text(
            cfg,
            [{"role": "user", "content": _EXTRACT_PROMPT + text}],
            max_tokens=600,
        )
    except Exception as e:
        lg = _log()
        if lg:
            lg.warning("memory extract failed: %s" % e)
        return []
    s = str(out or "").strip()
    i, j = s.find("["), s.rfind("]")
    if i < 0 or j <= i:
        return []
    try:
        arr = json.loads(s[i:j + 1])
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    facts = []
    for x in arr:
        t = re.sub(r"\s+", " ", str(x or "")).strip()
        if 4 <= len(t) <= 120 and not any(w in t for w in ("密码", "身份证", "银行卡", "验证码")):
            facts.append(t[:120])
    return facts[:5]


def auto_save_from_dialogue(msgs, session_id=None):
    if not load_settings().get("auto_extract", True):
        return []
    facts = extract_facts(msgs)
    saved = []
    for f in facts:
        it = add(f, source=("auto:" + str(session_id or ""))[:40], dedupe=True)
        if it and it.get("text") == f:
            saved.append(it)
    if saved:
        lg = _log()
        if lg:
            lg.info("memory auto-saved %d facts" % len(saved))
    return saved
