# -*- coding: utf-8 -*-
"""会议运行时配置。

为什么需要它
------------
core/meeting/session.py 里的 PARTIAL_ASR 之类开关是**导入时**读环境变量
的（os.environ.get 在模块顶层）。这意味着：光改 plist 不重启就完全不生效，
而 Web 页面如果只能改 plist，就必须重启整个服务才能生效 —— 会议开到一半重启，
录音会断。

这个模块提供一条**运行时**通道：一份 JSON 配置文件，进程内随时可读，
每次用的时候读（有 mtime 缓存，改了立刻能看见）。

取值优先级（从高到低）
--------------------
1. 配置文件里显式写了的键（Web 页面改的就是这里）
2. 环境变量（plist 里写的那个，作用是「启动默认值」）
3. 代码内置默认值

所以 Web 页面可以把某个键「清回默认」（删掉文件里那一项），此时回到 plist 的值。
页面会把「当前生效值 + 来源」都显示出来，不搞黑盒。

配置项
--------
partial_asr        "fun" | "sherpa"   —— partial 用哪个 ASR 后端
partial_interval   float  —— partial 刷新间隔（秒）
max_utt_stream     float  —— 流式单句最长秒数
silence_ms         int    —— 判「一句话说完」的静音毫秒数
energy_vad         "off" | "assist" | "fallback" | "primary"
                  —— 自适应能量通道参与**离线分段**的方式（2026-12-16 加）
                     off      只用 silero（现状）
                     assist   silero 为主；silero 的超长段用能量边界再切
                     fallback **实时切句**用：silero 连续 N 秒切不出句子时
                              让能量通道接管（离线分段不用这个模式）
                     primary  纯能量分段
energy_factor      float  —— 噪声门限系数（门限 = 噪声底 10 分位 × 系数）
energy_silence_ms  int    —— 能量通道判静音的毫秒数
energy_split_max   float  —— silero 段超过这么久就用能量边界再切（秒）
energy_min_piece   float  —— 能量切出来的碎片小于这么久就并回相邻段（秒）
energy_fallback_sec float —— 实时切句：silero 连续这么多秒没切点就让能量接管
tts_engine         "config" | "moss" | "kokoro" | "edge"
                  —— TTS 引擎（2026-12-16 加，Web 页面可切）
                     config  跟随 data/.config.yaml 的 selected_module.TTS（默认）
                     moss    强制 MOSS-TTS-Nano 本地 TTS（ONNX CPU，不联网）
                     kokoro  强制 Kokoro 本地 TTS（sherpa-onnx，不联网）
                     edge    强制 EdgeTTS（云端）
                     新建连接时生效（TTS 实例在连接初始化时创建）
tts_kokoro_sid     int 0~102 —— Kokoro 音色编号（3/47 女声，58/91 男声）
tts_moss_voice     str —— MOSS-TTS-Nano 内置音色（Junhao/Zhiming/Weiguo/Xiaoyu/Yuewen/Lingyu）

为什么是能量而不是 sherpa endpoint
----------------------------------
2026-12-16 实测：sherpa 的 `is_endpoint()` 判的「静音」来自 decoder 连续吐
blank 的帧数，不是声学静音；`rule3_min_utterance_length` 还会造出近似等间距
的伪切点。6 段真实录音上误切率 16–100%，全面劣于现有 silero，已放弃。
自适应能量门限在同一批录音上 recall/precision 都是 1.00（离线口径）。

写配置是**原子**的（临时文件 + os.replace），并且每次写之前自动备份；
读失败一律回落到默认值，不会因为配置写坏就让会议起不来。
"""
import json
import os
import shutil
import threading
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

DEFAULT_PATH = os.path.join(REPO_ROOT, "data", "meeting_runtime.json")
AUDIT_PATH = os.path.join(REPO_ROOT, "data", "meeting_settings_audit.log")

# MOSS-TTS-Nano 内置中文音色（provider 的 voices 列表与此保持一致）
MOSS_TTS_VOICES = ("Junhao", "Zhiming", "Weiguo", "Xiaoyu", "Yuewen", "Lingyu")

DEFAULTS = {
    "partial_asr": "fun",
    "tts_engine": "config",
    "tts_kokoro_sid": 3,
    "tts_moss_voice": "Yuewen",
    "tts_moss_clone": "",
    "partial_interval": 0.4,
    "max_utt_stream": 12.0,
    "silence_ms": 350,
    "energy_vad": "off",
    "energy_factor": 4.0,
    "energy_silence_ms": 350,
    "energy_split_max": 40.0,
    "energy_min_piece": 1.5,
    "energy_fallback_sec": 4.0,
}

# 环境变量名 -> 配置键
ENV_MAP = {
    "MEETING_PARTIAL_ASR": "partial_asr",
    "MEETING_PARTIAL": "partial_interval",
    "MEETING_MAX_UTT_STREAM": "max_utt_stream",
    "MEETING_SILENCE_MS": "silence_ms",
    "MEETING_ENERGY_VAD": "energy_vad",
    "MEETING_ENERGY_FACTOR": "energy_factor",
    "MEETING_ENERGY_SILENCE_MS": "energy_silence_ms",
    "MEETING_ENERGY_SPLIT_MAX": "energy_split_max",
    "MEETING_ENERGY_MIN_PIECE": "energy_min_piece",
    "MEETING_ENERGY_FALLBACK_SEC": "energy_fallback_sec",
}


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# 校验：每一项的取值范围。写进来的值必须过这一关。
VALIDATORS = {
    "partial_asr": lambda v: v in ("fun", "sherpa"),
    "tts_engine": lambda v: v in ("config", "moss", "kokoro", "edge"),
    "tts_kokoro_sid": lambda v: isinstance(v, int)
    and not isinstance(v, bool) and 0 <= v <= 102,
    "tts_moss_voice": lambda v: isinstance(v, str) and v in MOSS_TTS_VOICES,
    "tts_moss_clone": lambda v: isinstance(v, str) and len(v) <= 64,
    "partial_interval": lambda v: _num(v) and 0.1 <= v <= 5,
    "max_utt_stream": lambda v: _num(v) and 1 <= v <= 120,
    "silence_ms": lambda v: isinstance(v, int) and not isinstance(v, bool)
    and 100 <= v <= 5000,
    "energy_vad": lambda v: v in ("off", "assist", "fallback", "primary"),
    "energy_factor": lambda v: _num(v) and 1.0 <= v <= 20.0,
    "energy_silence_ms": lambda v: isinstance(v, int) and not isinstance(v, bool)
    and 100 <= v <= 5000,
    "energy_split_max": lambda v: _num(v) and 5 <= v <= 300,
    "energy_min_piece": lambda v: _num(v) and 0.2 <= v <= 30,
    "energy_fallback_sec": lambda v: _num(v) and 1.0 <= v <= 60.0,
}

NUMERIC_KEYS = ("partial_interval", "max_utt_stream", "energy_factor",
                "energy_split_max", "energy_min_piece", "energy_fallback_sec")

_lock = threading.Lock()
_cache = {"mtime": None, "data": None}


def settings_path():
    return os.environ.get("MEETING_SETTINGS_PATH") or DEFAULT_PATH


def _read_file(path):
    """读配置文件。返回 (data, mtime)。文件不存在/坏了都返回 ({}, None)。"""
    try:
        if not os.path.isfile(path):
            return {}, None
        mtime = os.path.getmtime(path)
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}, mtime
        return data, mtime
    except Exception:
        return {}, None


def _file_values():
    """带 mtime 缓存地读配置（进程内频繁调用，不能每次都 stat+parse）。"""
    path = settings_path()
    try:
        mtime = os.path.getmtime(path) if os.path.isfile(path) else None
    except Exception:
        mtime = None
    with _lock:
        if _cache["mtime"] == mtime and _cache["data"] is not None:
            return dict(_cache["data"])
    data, _ = _read_file(path)
    with _lock:
        _cache["mtime"] = mtime
        _cache["data"] = data
    return dict(data)


def _env_values():
    out = {}
    for env_name, key in ENV_MAP.items():
        raw = os.environ.get(env_name)
        if raw is None or raw == "":
            continue
        raw = raw.strip()
        try:
            if key in NUMERIC_KEYS:
                out[key] = float(raw)
            elif key in ("silence_ms", "energy_silence_ms"):
                out[key] = int(raw)
            else:
                out[key] = raw
        except (TypeError, ValueError):
            continue
    return out


def _valid(key, value):
    try:
        return bool(VALIDATORS[key](value))
    except Exception:
        return False


def get(key, default=None):
    """取一个配置项的生效值。"""
    if key not in DEFAULTS:
        return default
    vals = _file_values()
    if key in vals and _valid(key, vals[key]):
        return vals[key]
    envs = _env_values()
    if key in envs and _valid(key, envs[key]):
        return envs[key]
    return DEFAULTS.get(key, default)


def get_float(key):
    try:
        return float(get(key))
    except (TypeError, ValueError):
        return float(DEFAULTS.get(key, 0.0))


def get_int(key):
    try:
        return int(get(key))
    except (TypeError, ValueError):
        return int(DEFAULTS.get(key, 0))


def source_of(key):
    """这个键当前的值来自哪：file / env / default。给页面显示用。"""
    vals = _file_values()
    if key in vals and _valid(key, vals[key]):
        return "file"
    if key in _env_values():
        return "env"
    return "default"


def snapshot():
    """全部配置项的生效值 + 来源。给 Web 页面用。"""
    out = {}
    for key in DEFAULTS:
        out[key] = {"value": get(key), "source": source_of(key),
                    "default": DEFAULTS[key]}
    return out


def audit(action, detail, ok=True):
    """写审计日志（JSONL）。审计失败不影响主流程。"""
    try:
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"),
               "action": action, "ok": bool(ok), "detail": detail}
        d = os.path.dirname(AUDIT_PATH)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        with open(AUDIT_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _backup(path):
    if not os.path.isfile(path):
        return None
    stamp = time.strftime("%Y%m%d%H%M%S")
    dst = "%s.bak.%s" % (path, stamp)
    n = 0
    while os.path.exists(dst):
        n += 1
        dst = "%s.bak.%s.%d" % (path, stamp, n)
    try:
        shutil.copy2(path, dst)
        return dst
    except Exception:
        return None


def save(changes, reset_to_default=None):
    """写配置。**先校验再落盘**，任一项不合法就整体拒绝、不写文件。

    changes: {key: value}  要设置的项
    reset_to_default: [key, ...]  要「清回默认」（从文件里删掉这一项）的键

    返回 dict: {ok, path, values, backup, errors}
    """
    path = settings_path()
    errors = []
    current, _ = _read_file(path)
    new = dict(current)

    for key in (reset_to_default or []):
        if key not in DEFAULTS:
            errors.append("未知配置项: %s" % key)
        new.pop(key, None)

    for key, value in (changes or {}).items():
        if key not in DEFAULTS:
            errors.append("未知配置项: %s" % key)
            continue
        if key in NUMERIC_KEYS:
            try:
                value = float(value)
            except (TypeError, ValueError):
                errors.append("%s 必须是数字，收到 %r" % (key, value))
                continue
        if key in ("silence_ms", "tts_kokoro_sid"):
            try:
                value = int(value)
            except (TypeError, ValueError):
                errors.append("%s 必须是整数，收到 %r" % (key, value))
                continue
        if not _valid(key, value):
            errors.append("%s 的取值 %r 不合法" % (key, value))
            continue
        new[key] = value

    if errors:
        audit("settings.save", {"changes": changes,
                                "reset": reset_to_default}, ok=False)
        return {"ok": False, "path": path, "values": {}, "backup": None,
                "errors": errors}

    bak = _backup(path)
    try:
        d = os.path.dirname(path)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except Exception as e:
        try:
            if os.path.isfile(path + ".tmp"):
                os.remove(path + ".tmp")
        except Exception:
            pass
        audit("settings.save", {"changes": changes, "error": str(e)}, ok=False)
        return {"ok": False, "path": path, "values": {}, "backup": bak,
                "errors": ["写入失败: %s" % e]}

    with _lock:
        _cache["mtime"] = None
        _cache["data"] = None
    audit("settings.save", {"changes": changes, "reset": reset_to_default,
                            "backup": bak})
    return {"ok": True, "path": path, "values": new, "backup": bak,
            "errors": []}


def read_audit(limit=50):
    """读最近 n 条审计记录（新的在前）。"""
    try:
        if not os.path.isfile(AUDIT_PATH):
            return []
        with open(AUDIT_PATH, encoding="utf-8") as f:
            lines = [x for x in f.read().splitlines() if x.strip()]
        out = []
        for line in lines[-limit:]:
            try:
                out.append(json.loads(line))
            except Exception:
                continue
        out.reverse()
        return out
    except Exception:
        return []
