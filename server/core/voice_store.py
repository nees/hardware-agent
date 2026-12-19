# -*- coding: utf-8 -*-
"""克隆音色登记：data/voices/index.json + data/voices/<id>.wav。

一条：{"id": "a1b2c3d4", "name": "老李", "file": "a1b2c3d4.wav",
       "created": 1797..., "duration": 12.3}

克隆音色只给 MOSS-TTS-Nano 用（它 runtime 支持 prompt_audio_path 参考音）。
"""
import json
import os
import subprocess
import time
import uuid

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIR = os.path.join(_ROOT, "data", "voices")
INDEX = os.path.join(DIR, "index.json")


def load():
    try:
        with open(INDEX, encoding="utf-8") as f:
            items = json.load(f)
        return items if isinstance(items, list) else []
    except Exception:
        return []


def save(items):
    os.makedirs(DIR, exist_ok=True)
    tmp = INDEX + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
    os.replace(tmp, INDEX)


def get(vid):
    for it in load():
        if str(it.get("id")) == str(vid):
            return it
    return None


def path_of(vid):
    it = get(vid)
    if not it:
        return ""
    p = os.path.join(DIR, str(it.get("file") or ""))
    return p if os.path.isfile(p) else ""


def _probe_duration(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=20)
        return round(float((out.stdout or "").strip() or 0), 1)
    except Exception:
        return 0.0


def add(name, src_path):
    """把上传/录音的参考音频规整成 24k 单声道 wav，登记并返回记录。"""
    os.makedirs(DIR, exist_ok=True)
    vid = uuid.uuid4().hex[:8]
    dest = os.path.join(DIR, vid + ".wav")
    r = subprocess.run(
        ["ffmpeg", "-y", "-nostdin", "-i", src_path,
         "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le", dest],
        capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not os.path.isfile(dest):
        raise RuntimeError("音频转换失败：%s" % ((r.stderr or "")[-200:]))
    dur = _probe_duration(dest)
    items = load()
    rec = {"id": vid, "name": name, "file": vid + ".wav",
           "created": time.time(), "duration": dur}
    items.append(rec)
    save(items)
    return rec


def delete(vid):
    items = load()
    keep = [it for it in items if str(it.get("id")) != str(vid)]
    if len(keep) == len(items):
        return False
    save(keep)
    for it in items:
        if str(it.get("id")) == str(vid):
            p = os.path.join(DIR, str(it.get("file") or ""))
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except Exception:
                pass
    return True
