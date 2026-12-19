# -*- coding: utf-8 -*-
"""在线搜歌（网易云公开接口）+ 本地缓存。

本地曲库匹配不到时，语音「播放 XXX」会来这里：
  1. 搜索：music.163.com/api/search/get/web?s=...
  2. 选最像的一首（歌名相似度、时长、免费优先）
  3. 下载：music.163.com/song/media/outer/url?id=<id>.mp3
  4. 缓存到 music_cache/<id>.mp3（默认 7 天过期），再交给现有播放链路

设置存 data/music_online.json：{"enabled": true, "cache_ttl_days": 7}
（非官方接口，可能限流或变化；失败时调用方回退本地曲库。）
"""
import difflib
import json
import os
import re
import shutil
import struct
import threading
import time
import urllib.parse
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(REPO_ROOT, "data")
SETTING_PATH = os.path.join(DATA_DIR, "music_online.json")
CACHE_DIR = os.path.join(REPO_ROOT, "music_cache")
META_PATH = os.path.join(CACHE_DIR, "index.json")
DEFAULT = {"enabled": True, "cache_ttl_days": 7}
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36")
_LOCK = threading.Lock()


def _load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d
    except Exception:
        return default


def load_settings() -> dict:
    d = dict(DEFAULT)
    raw = _load_json(SETTING_PATH, {})
    if isinstance(raw, dict):
        if "enabled" in raw:
            d["enabled"] = bool(raw.get("enabled"))
        try:
            ttl = int(raw.get("cache_ttl_days") or 0)
            if ttl > 0:
                d["cache_ttl_days"] = ttl
        except (TypeError, ValueError):
            pass
    return d


def save_settings(enabled=None, cache_ttl_days=None) -> dict:
    s = load_settings()
    if enabled is not None:
        s["enabled"] = bool(enabled)
    if cache_ttl_days is not None:
        ttl = int(cache_ttl_days)
        s["cache_ttl_days"] = max(1, min(365, ttl))
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = SETTING_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SETTING_PATH)
    return s


def _meta():
    d = _load_json(META_PATH, {})
    return d if isinstance(d, dict) else {}


def _save_meta(d):
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = META_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, META_PATH)


def _cleanup_locked():
    s = load_settings()
    ttl = int(s.get("cache_ttl_days") or 7) * 86400
    now = time.time()
    meta = _meta()
    keep = {}
    changed = False
    for sid, info in meta.items():
        p = os.path.join(CACHE_DIR, "%s.mp3" % sid)
        ts = float((info or {}).get("ts") or 0)
        if (not os.path.isfile(p)) or now - ts > ttl:
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
            changed = True
        else:
            keep[sid] = info
    # 删掉没有登记的多余文件
    try:
        for fn in os.listdir(CACHE_DIR):
            if fn.endswith(".mp3") and fn[:-4] not in keep:
                os.remove(os.path.join(CACHE_DIR, fn))
                changed = True
    except OSError:
        pass
    if changed:
        _save_meta(keep)
    return keep


def cleanup():
    with _LOCK:
        return _cleanup_locked()


def cache_stats() -> dict:
    with _LOCK:
        meta = _cleanup_locked()
    total = 0
    for sid in meta:
        p = os.path.join(CACHE_DIR, "%s.mp3" % sid)
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return {"count": len(meta), "bytes": total}


def cache_list() -> list:
    with _LOCK:
        meta = _cleanup_locked()
    out = []
    for sid, info in meta.items():
        p = os.path.join(CACHE_DIR, "%s.mp3" % sid)
        try:
            size = os.path.getsize(p)
        except OSError:
            continue
        out.append({"id": sid, "title": info.get("title") or sid,
                    "artist": info.get("artist") or "",
                    "size": size, "ts": info.get("ts") or 0,
                    "file": "%s.mp3" % sid})
    out.sort(key=lambda x: -float(x.get("ts") or 0))
    return out


def clear_cache() -> int:
    n = 0
    with _LOCK:
        try:
            for fn in os.listdir(CACHE_DIR):
                p = os.path.join(CACHE_DIR, fn)
                if os.path.isfile(p):
                    os.remove(p)
                    if fn.endswith(".mp3"):
                        n += 1
            _save_meta({})
        except OSError:
            pass
    return n


def remove_cache(sid: str) -> bool:
    sid = re.sub(r"[^0-9A-Za-z_-]", "", str(sid or ""))
    if not sid:
        return False
    with _LOCK:
        meta = _meta()
        p = os.path.join(CACHE_DIR, "%s.mp3" % sid)
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass
        meta.pop(sid, None)
        _save_meta(meta)
    return True


def _http_json(url: str, timeout: int = 8):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Referer": "https://music.163.com/",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def search(query: str, limit: int = 5) -> list:
    q = str(query or "").strip()
    if not q:
        return []
    url = ("https://music.163.com/api/search/get/web?type=1&limit=%d&s=%s"
           % (max(1, min(10, int(limit))), urllib.parse.quote(q)))
    j = _http_json(url)
    songs = ((j or {}).get("result") or {}).get("songs") or []
    out = []
    for s in songs:
        arts = [str(a.get("name") or "") for a in (s.get("artists") or [])]
        out.append({
            "id": str(s.get("id") or ""),
            "title": str(s.get("name") or ""),
            "artist": " / ".join([a for a in arts if a]),
            "album": str(((s.get("album") or {}).get("name") or "")),
            "duration": int(s.get("duration") or 0),
            "fee": int(s.get("fee") or 0),
        })
    return out


def _norm(s: str) -> str:
    s = str(s or "").lower()
    s = re.sub(r'''[\s\-—_·,.，。!！?？'"“”()（）\[\]【】]''', "", s)
    return s


def pick(query: str, songs: list):
    q = _norm(query)
    best = None
    best_score = -1.0
    for s in songs or []:
        title = _norm(s.get("title"))
        if not title:
            continue
        score = difflib.SequenceMatcher(None, q, title).ratio()
        if q and (q in title or title in q):
            score = max(score, 0.9)
        if s.get("fee") == 1:      # VIP 歌曲容易下载失败
            score -= 0.05
        dur = int(s.get("duration") or 0)
        if dur and (dur < 30000 or dur > 600000):
            score -= 0.15
        if score > best_score:
            best_score = score
            best = s
    return best


def _looks_audio(data: bytes, ctype: str) -> bool:
    if ctype and ("audio" in ctype or "octet-stream" in ctype):
        return True
    if not data:
        return False
    if data[:3] == b"ID3":
        return True
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return True
    if data[:4] == b"fLaC" or data[:4] == b"OggS":
        return True
    return False


def download(song: dict) -> str:
    sid = str(song.get("id") or "")
    if not sid or not sid.isdigit():
        raise RuntimeError("歌曲 id 无效")
    os.makedirs(CACHE_DIR, exist_ok=True)
    dest = os.path.join(CACHE_DIR, "%s.mp3" % sid)
    with _LOCK:
        meta = _meta()
        info = meta.get(sid)
        if (info and os.path.isfile(dest)
                and os.path.getsize(dest) > 30000):
            return dest
    url = "https://music.163.com/song/media/outer/url?id=%s.mp3" % sid
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Referer": "https://music.163.com/",
    })
    with urllib.request.urlopen(req, timeout=20) as r:
        ctype = (r.headers.get("Content-Type") or "").lower()
        chunks = []
        total = 0
        while True:
            b = r.read(256 * 1024)
            if not b:
                break
            total += len(b)
            if total > 30 * 1024 * 1024:
                raise RuntimeError("音频文件超过 30MB")
            chunks.append(b)
    data = b"".join(chunks)
    if len(data) < 30000 or not _looks_audio(data, ctype):
        raise RuntimeError("音源返回的不是有效音频（可能受版权/VIP 限制）")
    tmp = dest + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, dest)
    with _LOCK:
        meta = _meta()
        meta[sid] = {
            "title": song.get("title") or sid,
            "artist": song.get("artist") or "",
            "duration": int(song.get("duration") or 0),
            "size": len(data),
            "ts": time.time(),
        }
        _save_meta(meta)
    return dest


def find_online(query: str):
    """搜索并下载一首，返回 ({path,title,artist,id}, None) 或 (None, 错误)。"""
    s = load_settings()
    if not s.get("enabled"):
        return None, "在线搜歌未开启"
    cleanup()
    songs = search(query, limit=5)
    if not songs:
        return None, "没有搜到相关歌曲"
    song = pick(query, songs)
    if not song:
        return None, "没有匹配的歌曲"
    try:
        path = download(song)
    except Exception as e:
        return None, "下载失败：%s" % str(e)[:120]
    return {"path": path, "id": song["id"], "title": song["title"],
            "artist": song.get("artist") or ""}, None


def promote(sid: str, music_dir: str, exts=(".mp3", ".wav", ".p3")):
    """把缓存的一首复制进本地曲库，返回新文件名。"""
    sid = re.sub(r"[^0-9A-Za-z_-]", "", str(sid or ""))
    with _LOCK:
        meta = _meta()
    info = meta.get(sid) or {}
    src = os.path.join(CACHE_DIR, "%s.mp3" % sid)
    if not sid or not os.path.isfile(src):
        raise RuntimeError("缓存里没有这首歌")
    title = re.sub(r'[\\/:*?"<>|\r\n]+', " ", str(info.get("title") or sid)).strip()
    artist = re.sub(r'[\\/:*?"<>|\r\n]+', " ", str(info.get("artist") or "")).strip()
    name = (title + (" - " + artist if artist else ""))[:80] or sid
    os.makedirs(music_dir, exist_ok=True)
    dest = os.path.join(music_dir, name + ".mp3")
    k = 1
    while os.path.exists(dest):
        dest = os.path.join(music_dir, "%s (%d).mp3" % (name, k))
        k += 1
    shutil.copyfile(src, dest)
    return os.path.basename(dest)
