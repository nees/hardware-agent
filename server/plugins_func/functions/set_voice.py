# -*- coding: utf-8 -*-
"""语音切换音色（MOSS 内置 + 克隆）。

用户说「换成北京话」「用 Eric 说话」「现在是什么音色」时由 LLM 调用。
写的是 data/meeting_runtime.json（tts_engine / tts_moss_voice / tts_moss_clone）；
如果当前连接的 TTS 就是 MossNanoTTS，还直接改它的 voice / prompt_audio_path，
所以本次对话后续回复就会用新音色。其它引擎时回退为「下次连接生效」。
"""
import re

from config.logger import setup_logging
from plugins_func.register import (
    register_function, ToolType, ActionResponse, Action,
)
from core.meeting import runtime_settings as rs

TAG = __name__
logger = setup_logging()

set_voice_function_desc = {
    "type": "function",
    "function": {
        "name": "set_voice",
        "description": (
            "切换小智说话的音色，或查询当前音色。用户说「换个音色」「换成北京话」"
            "「用 Eric 说话」「现在是什么音色」时调用。可选：MOSS 内置音色 "
            "Yuewen / Xiaoyu / Junhao / Zhiming / Weiguo / Lingyu；"
            "音色库里的克隆音色（如 Dylan 北京话、Eric 四川话等）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "voice": {
                    "type": "string",
                    "description": "要切换的音色名称或 id；留空或填「当前」表示查询当前音色",
                },
            },
        },
    },
}


def _strip_prefix(q):
    return re.sub(
        r"^(换成|换为|改用|用|使用|切换到|切换成|切换|换)\s*", "", q.strip()
    ).strip()


def _match_voice(q):
    """返回 ((kind, value), error)。kind: builtin | clone。"""
    q = (q or "").strip()
    if not q:
        return None, ""
    lq = q.lower()
    for v in rs.MOSS_TTS_VOICES:
        if lq == str(v).lower():
            return ("builtin", str(v)), ""
    try:
        from core import voice_store
        clones = voice_store.load()
    except Exception:
        clones = []
    for c in clones:
        if str(c.get("id") or "").lower() == lq:
            return ("clone", c), ""
    for c in clones:
        if str(c.get("name") or "").lower() == lq:
            return ("clone", c), ""
    hits = [c for c in clones
            if q in str(c.get("name") or "")
            or lq in str(c.get("name") or "").lower()]
    if len(hits) == 1:
        return ("clone", hits[0]), ""
    if len(hits) > 1:
        names = "、".join(str(c.get("name") or c.get("id")) for c in hits[:6])
        return None, "匹配到多个音色：%s，请说得更具体。" % names
    return None, ""


def _describes(conn):
    raw = str(rs.get("tts_engine") or "config")
    cfg = getattr(conn, "config", {}) or {}
    sel = (cfg.get("selected_module") or {}).get("TTS") or ""
    if raw == "edge" or (raw == "config" and sel == "EdgeTTS"):
        try:
            v = str((((cfg.get("TTS") or {}).get("EdgeTTS") or {})
                     .get("voice")) or "")
        except Exception:
            v = ""
        return "Edge 音色（%s）" % (v or "未配置"), "edge"
    if raw == "kokoro" or (raw == "config" and sel == "KokoroLocalTTS"):
        try:
            return "Kokoro 音色（sid %s）" % rs.get_int("tts_kokoro_sid"), "kokoro"
        except Exception:
            return "Kokoro 音色", "kokoro"
    cid = str(rs.get("tts_moss_clone") or "").strip()
    if cid:
        try:
            from core import voice_store
            c = voice_store.get(cid) or {}
            nm = c.get("name") or cid
        except Exception:
            nm = cid
        return "克隆音色「%s」" % nm, "moss"
    try:
        v = str(rs.get("tts_moss_voice") or "Yuewen")
    except Exception:
        v = "Yuewen"
    return "MOSS 内置音色 %s" % v, "moss"


@register_function("set_voice", set_voice_function_desc, ToolType.SYSTEM_CTL)
def set_voice(conn, voice=None):
    q = str(voice or "").strip()
    if not q or q in ("当前", "现在的音色", "现在是什么音色", "什么音色", "查询", "现在"):
        desc, _ = _describes(conn)
        return ActionResponse(Action.RESPONSE, "当前音色",
                              "当前音色是%s。" % desc)
    q = _strip_prefix(q)
    hit, err = _match_voice(q)
    if err:
        return ActionResponse(Action.RESPONSE, "匹配到多个音色", err)
    if not hit:
        names = list(rs.MOSS_TTS_VOICES)
        try:
            from core import voice_store
            names += [str(c.get("name") or c.get("id")) for c in voice_store.load()]
        except Exception:
            pass
        return ActionResponse(
            Action.RESPONSE, "没有这个音色",
            "没有找到音色「%s」。可选：%s。" % (q, "、".join(names)))
    kind, val = hit
    if kind == "builtin":
        changes = {"tts_engine": "moss", "tts_moss_voice": val,
                   "tts_moss_clone": ""}
        label = "MOSS 内置音色 %s" % val
        prompt_path = None
    else:
        cid = str(val.get("id") or "")
        try:
            from core import voice_store
            prompt_path = voice_store.path_of(cid)
        except Exception:
            prompt_path = None
        if not prompt_path:
            return ActionResponse(Action.RESPONSE, "克隆音色缺失",
                                  "这个克隆音色的音频文件找不到了，请到后台音色库重新克隆。")
        changes = {"tts_engine": "moss", "tts_moss_clone": cid}
        label = "克隆音色「%s」" % (val.get("name") or cid)
    res = rs.save(changes)
    if not res.get("ok"):
        return ActionResponse(Action.RESPONSE, "保存失败",
                              "切换失败：%s" % "；".join(res.get("errors") or []))
    applied = False
    tts = getattr(conn, "tts", None)
    if (tts is not None and hasattr(tts, "voices")
            and hasattr(tts, "voice") and hasattr(tts, "prompt_audio_path")):
        try:
            if kind == "builtin":
                tts.voice = val
                tts.prompt_audio_path = None
            else:
                tts.prompt_audio_path = prompt_path
            applied = True
        except Exception as e:
            logger.bind(tag=TAG).warning("set_voice live apply failed: %s" % e)
    try:
        rs.audit("voice", "语音切换音色 %s" % label)
    except Exception:
        pass
    logger.bind(tag=TAG).info(
        "set_voice: %s applied=%s" % (label, applied))
    tail = "接下来就会用这个音色。" if applied else "设备下次连接后生效。"
    return ActionResponse(Action.RESPONSE, "已切换音色",
                          "好，已切换到%s。%s" % (label, tail))

