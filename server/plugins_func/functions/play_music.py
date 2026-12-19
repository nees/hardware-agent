import os
import re
import json
import time
import uuid
import random
import asyncio
import difflib
import traceback
from pathlib import Path
from core.providers.tts.dto.dto import TTSMessageDTO, SentenceType, ContentType
from plugins_func.register import register_function, ToolType, ActionResponse, Action
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler

TAG = __name__

MUSIC_CACHE = {}

play_music_function_desc = {
    "type": "function",
    "function": {
        "name": "play_music",
        "description": "当用户要求播放音乐、歌曲时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "song_name": {
                    "type": "string",
                    "description": "歌曲名称，如果用户没有指定具体歌名则为'random', 明确指定的时返回音乐的名字 示例: ```用户:播放两只老虎\n参数：两只老虎``` ```用户:播放音乐 \n参数：random ```",
                }
            },
            "required": ["song_name"],
        },
    },
}


@register_function("play_music", play_music_function_desc, ToolType.SYSTEM_CTL)
async def play_music(conn: "ConnectionHandler", song_name: str):
    try:
        music_intent = (
            f"播放音乐 {song_name}" if song_name != "random" else "随机播放音乐"
        )
        await handle_music_command(conn, music_intent)
        return ActionResponse(
            action=Action.RECORD, result="指令已接收", response="正在为您播放音乐"
        )
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"处理音乐意图错误: {e}")
        return ActionResponse(
            action=Action.RESPONSE, result=str(e), response="播放音乐时出错了"
        )


def _extract_song_name(text):
    """从用户输入中提取歌名"""
    for keyword in ["播放音乐"]:
        if keyword in text:
            parts = text.split(keyword)
            if len(parts) > 1:
                return parts[1].strip()
    return None


def _find_best_match(potential_song, music_files):
    """查找最匹配的歌曲"""
    best_match = None
    highest_ratio = 0

    for music_file in music_files:
        song_name = os.path.splitext(music_file)[0]
        ratio = difflib.SequenceMatcher(None, potential_song, song_name).ratio()
        if ratio > highest_ratio and ratio > 0.4:
            highest_ratio = ratio
            best_match = music_file
    return best_match


def get_music_files(music_dir, music_ext):
    music_dir = Path(music_dir)
    music_files = []
    music_file_names = []
    for file in music_dir.rglob("*"):
        # 判断是否是文件
        if file.is_file():
            # 获取文件扩展名
            ext = file.suffix.lower()
            # 判断扩展名是否在列表中
            if ext in music_ext:
                # 添加相对路径
                music_files.append(str(file.relative_to(music_dir)))
                music_file_names.append(
                    os.path.splitext(str(file.relative_to(music_dir)))[0]
                )
    return music_files, music_file_names


def initialize_music_handler(conn: "ConnectionHandler"):
    global MUSIC_CACHE
    if MUSIC_CACHE == {}:
        plugins_config = conn.config.get("plugins", {})
        if "play_music" in plugins_config:
            MUSIC_CACHE["music_config"] = plugins_config["play_music"]
            MUSIC_CACHE["music_dir"] = os.path.abspath(
                MUSIC_CACHE["music_config"].get("music_dir", "./music")  # 默认路径修改
            )
            MUSIC_CACHE["music_ext"] = MUSIC_CACHE["music_config"].get(
                "music_ext", (".mp3", ".wav", ".p3")
            )
            MUSIC_CACHE["refresh_time"] = MUSIC_CACHE["music_config"].get(
                "refresh_time", 60
            )
        else:
            MUSIC_CACHE["music_dir"] = os.path.abspath("./music")
            MUSIC_CACHE["music_ext"] = (".mp3", ".wav", ".p3")
            MUSIC_CACHE["refresh_time"] = 60
        # 获取音乐文件列表
        MUSIC_CACHE["music_files"], MUSIC_CACHE["music_file_names"] = get_music_files(
            MUSIC_CACHE["music_dir"], MUSIC_CACHE["music_ext"]
        )
        MUSIC_CACHE["scan_time"] = time.time()
    return MUSIC_CACHE


async def handle_music_command(conn: "ConnectionHandler", text):
    initialize_music_handler(conn)
    global MUSIC_CACHE

    """处理音乐播放指令"""
    clean_text = re.sub(r"[^\w\s]", "", text).strip()
    conn.logger.bind(tag=TAG).debug(f"检查是否是音乐命令: {clean_text}")

    potential_song = None
    # 尝试匹配具体歌名
    if os.path.exists(MUSIC_CACHE["music_dir"]):
        if time.time() - MUSIC_CACHE["scan_time"] > MUSIC_CACHE["refresh_time"]:
            # 刷新音乐文件列表
            MUSIC_CACHE["music_files"], MUSIC_CACHE["music_file_names"] = (
                get_music_files(MUSIC_CACHE["music_dir"], MUSIC_CACHE["music_ext"])
            )
            MUSIC_CACHE["scan_time"] = time.time()

        potential_song = _extract_song_name(clean_text)
        if potential_song:
            best_match = _find_best_match(potential_song, MUSIC_CACHE["music_files"])
            if best_match:
                conn.logger.bind(tag=TAG).info(f"找到最匹配的歌曲: {best_match}")
                await play_local_music(conn, specific_file=best_match)
                return True

    # 本地曲库没匹配到：在线搜歌（网易云公开接口，缓存 7 天）
    if potential_song:
        try:
            from core import online_music
            if online_music.load_settings().get("enabled"):
                conn.logger.bind(tag=TAG).info(
                    f"本地未匹配，尝试在线搜歌: {potential_song}")
                info, err = await asyncio.to_thread(
                    online_music.find_online, potential_song)
                if info:
                    conn.logger.bind(tag=TAG).info(
                        "在线搜歌命中: %s - %s (%s)" % (
                            info.get("title"), info.get("artist"),
                            info.get("path")))
                    _title = info.get("title") or potential_song
                    _artist = info.get("artist") or ""
                    _items = [{"path": info["path"], "name": _title,
                               "artist": _artist}]
                    await _enqueue_play(conn, info["path"], _title,
                                        artist=_artist, items=_items, index=0)
                    return True
                conn.logger.bind(tag=TAG).info(f"在线搜歌未命中: {err}")
        except Exception as e:
            conn.logger.bind(tag=TAG).warning(f"在线搜歌失败: {e}")

    # 检查是否是通用播放音乐命令
    await play_local_music(conn)
    return True


def _get_random_play_prompt(song_name):
    """生成随机播放引导语"""
    # 移除文件扩展名
    clean_name = os.path.splitext(song_name)[0]
    prompts = [
        f"正在为您播放，《{clean_name}》",
        f"请欣赏歌曲，《{clean_name}》",
        f"即将为您播放，《{clean_name}》",
        f"现在为您带来，《{clean_name}》",
        f"让我们一起聆听，《{clean_name}》",
        f"接下来请欣赏，《{clean_name}》",
        f"此刻为您献上，《{clean_name}》",
    ]
    # 直接使用random.choice，不设置seed
    return random.choice(prompts)


async def play_local_music(conn: "ConnectionHandler", specific_file=None):
    global MUSIC_CACHE
    """播放本地音乐文件"""
    try:
        if not os.path.exists(MUSIC_CACHE["music_dir"]):
            conn.logger.bind(tag=TAG).error(
                f"音乐目录不存在: " + MUSIC_CACHE["music_dir"]
            )
            return

        files = list(MUSIC_CACHE.get("music_files") or [])
        if not files:
            conn.logger.bind(tag=TAG).error("未找到MP3音乐文件")
            return
        if specific_file and specific_file in files:
            i = files.index(specific_file)
            ordered = files[i:] + files[:i]
        else:
            ordered = files[:]
            random.shuffle(ordered)
        items = []
        for f in ordered:
            items.append({"path": os.path.join(MUSIC_CACHE["music_dir"], f),
                          "name": os.path.splitext(f)[0], "artist": ""})
        music_path = items[0]["path"]
        if not os.path.exists(music_path):
            conn.logger.bind(tag=TAG).error(f"选定的音乐文件不存在: {music_path}")
            return
        await _enqueue_play(conn, music_path, items[0]["name"],
                            items=items, index=0)
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"播放音乐失败: {str(e)}")
        conn.logger.bind(tag=TAG).error(f"详细错误: {traceback.format_exc()}")


def _ffprobe_duration(path):
    try:
        import subprocess
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", path],
            capture_output=True, text=True, timeout=8)
        return float((p.stdout or "").strip() or 0)
    except Exception:
        return 0.0


def _fmt_dur(sec):
    sec = int(max(0.0, float(sec or 0)))
    return "%d:%02d" % (sec // 60, sec % 60)


async def _stop_current(conn):
    """打断当前播放并让设备回到可继续播放/说话的状态。"""
    try:
        from core.handle.abortHandle import handleAbortMessage
        from core.handle.sendAudioHandle import send_tts_message
        conn.sentence_id = uuid.uuid4().hex
        await handleAbortMessage(conn)
        conn.client_abort = False
        conn.close_after_chat = False
        try:
            await send_tts_message(conn, "start")
            conn.client_is_speaking = True
        except Exception:
            pass
    except Exception:
        pass


async def _music_progress_loop(conn, token, sid, title, artist,
                               duration, started):
    """底部字幕显示「♪ 歌名 - 歌手 · 已播 / 总长」，每 5 秒刷新一次。"""
    try:
        from core.handle.sendAudioHandle import send_tts_message
        await asyncio.sleep(0.3)
        while True:
            if getattr(conn, "music_token", None) != token:
                return
            ctx = getattr(conn, "music_ctx", None) or {}
            if not ctx.get("playing", True):
                return
            if sid and getattr(conn, "sentence_id", None) != sid:
                return
            el = time.time() - started
            if duration and duration > 0:
                el = min(el, duration)
                text = "正在播放：%s%s · %s / %s" % (
                    title, (" - " + artist) if artist else "",
                    _fmt_dur(el), _fmt_dur(duration))
            else:
                text = "正在播放：%s%s" % (title, (" - " + artist) if artist else "")
            try:
                await send_tts_message(conn, "sentence_start", text)
            except Exception:
                return
            if duration and duration > 0 and el >= duration:
                ctx["playing"] = False
                try:
                    await asyncio.sleep(2.0)
                    if getattr(conn, "music_token", None) == token:
                        await send_tts_message(conn, "sentence_start", "")
                except Exception:
                    pass
                return
            await asyncio.sleep(5)
    except asyncio.CancelledError:
        raise
    except Exception:
        pass


async def _enqueue_play(conn: "ConnectionHandler", music_path: str,
                        display_name: str, artist: str = "", items=None,
                        index: int = 0, duration=None):
    """把「播报引导语 + 音频文件」塞进 TTS 队列，并记录播放列表/进度。"""
    try:
        if not os.path.exists(music_path):
            conn.logger.bind(tag=TAG).error(f"音乐文件不存在: {music_path}")
            return
        title = os.path.splitext(str(display_name or ""))[0] or os.path.basename(music_path)
        if not items:
            items = [{"path": music_path, "name": title,
                      "artist": artist or ""}]
            index = 0
        if duration is None:
            duration = await asyncio.to_thread(_ffprobe_duration, music_path)
        old = getattr(conn, "music_task", None)
        if old is not None and not old.done():
            old.cancel()
        token = uuid.uuid4().hex
        now = time.time()
        conn.music_token = token
        conn.music_ctx = {
            "items": items, "index": int(index or 0), "playing": True,
            "token": token, "title": title, "artist": artist or "",
            "duration": float(duration or 0), "started": now,
        }
        text = _get_random_play_prompt(title)
        conn.tts.store_tts_text(conn.sentence_id, text)
        # conn.dialogue.put(Message(role="assistant", content=text))

        # 无论哪种 intent 都先发 FIRST：切歌会换 sentence_id，
        # TTS 线程只有收到 FIRST 才会把 current_sentence_id 换到新值；
        # 否则后续 MIDDLE 音频帧还带旧 sentence_id，被 sendAudioMessage 丢弃。
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=conn.sentence_id,
                sentence_type=SentenceType.FIRST,
                content_type=ContentType.ACTION,
            )
        )
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=conn.sentence_id,
                sentence_type=SentenceType.MIDDLE,
                content_type=ContentType.TEXT,
                content_detail=text,
            )
        )
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=conn.sentence_id,
                sentence_type=SentenceType.MIDDLE,
                content_type=ContentType.FILE,
                content_file=music_path,
            )
        )
        conn.tts.tts_text_queue.put(
            TTSMessageDTO(
                sentence_id=conn.sentence_id,
                sentence_type=SentenceType.LAST,
                content_type=ContentType.ACTION,
            )
        )
        conn.music_task = asyncio.create_task(
            _music_progress_loop(conn, token, conn.sentence_id, title,
                                 artist or "", float(duration or 0), now))
    except Exception as e:
        conn.logger.bind(tag=TAG).error(f"播放音乐失败: {str(e)}")
        conn.logger.bind(tag=TAG).error(f"详细错误: {traceback.format_exc()}")


async def _switch_track(conn, step):
    ctx = getattr(conn, "music_ctx", None) or {}
    items = ctx.get("items") or []
    if not items:
        return None
    if len(items) <= 1:
        return ""
    idx = (int(ctx.get("index") or 0) + int(step)) % len(items)
    ctx["playing"] = False
    old = getattr(conn, "music_task", None)
    if old is not None and not old.done():
        old.cancel()
    conn.music_token = None
    await _stop_current(conn)
    it = items[idx]
    if not os.path.exists(it.get("path") or ""):
        return ""
    await _enqueue_play(conn, it["path"], it.get("name") or "",
                        artist=it.get("artist") or "", items=items, index=idx)
    return it.get("name") or ""


async def _mcp_call(conn, tool, args):
    mcp = getattr(conn, "mcp_client", None)
    if mcp is None or not await mcp.is_ready():
        return None
    from core.providers.tools.device_mcp.mcp_handler import send_mcp_message
    loop = asyncio.get_running_loop()
    tid = await mcp.get_next_id()
    fut = loop.create_future()
    await mcp.register_call_result_future(tid, fut)
    await send_mcp_message(conn, {
        "jsonrpc": "2.0", "id": tid, "method": "tools/call",
        "params": {"name": tool, "arguments": args or {}},
    })
    try:
        raw = await asyncio.wait_for(fut, timeout=6)
    except Exception:
        return None
    content = raw.get("content") if isinstance(raw, dict) else None
    if isinstance(content, list) and content and isinstance(content[0], dict):
        return content[0].get("text")
    return raw


async def _volume_adjust(conn, delta):
    txt = await _mcp_call(conn, "self.get_device_status", {})
    vol = 60
    if isinstance(txt, str):
        try:
            j = json.loads(txt)
            vol = int(((j or {}).get("audio_speaker") or {}).get("volume", vol))
        except Exception:
            pass
    new = max(0, min(100, int(vol) + int(delta)))
    res = await _mcp_call(conn, "self.audio_speaker.set_volume", {"volume": new})
    if res is None:
        return None
    return new


music_control_function_desc = {
    "type": "function",
    "function": {
        "name": "music_control",
        "description": (
            "控制正在播放的音乐。用户说「下一首 / 切歌 / 换一首」→ action=next；"
            "「上一首」→ prev；「停止播放 / 别放了 / 停」→ stop；"
            "「大声点 / 音量调大」→ volume_up；「小声点 / 音量调小」→ volume_down；"
            "「现在放的什么歌」→ now。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["next", "prev", "stop", "volume_up",
                             "volume_down", "now"],
                    "description": "控制动作",
                },
            },
            "required": ["action"],
        },
    },
}


@register_function("music_control", music_control_function_desc,
                   ToolType.SYSTEM_CTL)
async def music_control(conn, action: str = ""):
    a = str(action or "").strip().lower()
    if a in ("next", "next_song", "下一首", "切歌", "换一首"):
        name = await _switch_track(conn, 1)
        if name is None:
            return ActionResponse(Action.RESPONSE, "没有播放",
                                  "现在没有正在播放的歌曲。")
        if not name:
            return ActionResponse(Action.RESPONSE, "只有一首",
                                  "列表里没有别的歌了。")
        return ActionResponse(Action.RECORD, "已切到下一首：%s" % name, None)
    if a in ("prev", "previous", "previous_song", "上一首"):
        name = await _switch_track(conn, -1)
        if name is None:
            return ActionResponse(Action.RESPONSE, "没有播放",
                                  "现在没有正在播放的歌曲。")
        if not name:
            return ActionResponse(Action.RESPONSE, "只有一首",
                                  "列表里没有别的歌了。")
        return ActionResponse(Action.RECORD, "已切到上一首：%s" % name, None)
    if a in ("stop", "stop_music", "停止", "停止播放", "别放了", "停", "pause"):
        ctx = getattr(conn, "music_ctx", None) or {}
        if not ctx.get("items"):
            return ActionResponse(Action.RESPONSE, "没在播放",
                                  "现在没有在播放音乐。")
        ctx["playing"] = False
        old = getattr(conn, "music_task", None)
        if old is not None and not old.done():
            old.cancel()
        conn.music_token = None
        await _stop_current(conn)
        return ActionResponse(Action.RESPONSE, "已停止", "好的，停止播放。")
    if a in ("volume_up", "louder", "大声点", "大点声", "增大音量", "音量加"):
        n = await _volume_adjust(conn, 10)
        if n is None:
            return ActionResponse(Action.RESPONSE, "音量失败",
                                  "调不了音量，设备可能不在线。")
        return ActionResponse(Action.RESPONSE, "音量 %d" % n,
                              "音量调到百分之%d了。" % n)
    if a in ("volume_down", "softer", "小声点", "小点声", "减小音量", "音量减"):
        n = await _volume_adjust(conn, -10)
        if n is None:
            return ActionResponse(Action.RESPONSE, "音量失败",
                                  "调不了音量，设备可能不在线。")
        return ActionResponse(Action.RESPONSE, "音量 %d" % n,
                              "音量调到百分之%d了。" % n)
    if a in ("now", "current", "当前歌曲", "什么歌", "正在播放"):
        ctx = getattr(conn, "music_ctx", None) or {}
        if ctx.get("title") and ctx.get("playing", True):
            art = ("，" + ctx.get("artist")) if ctx.get("artist") else ""
            return ActionResponse(Action.RESPONSE, "当前歌曲",
                                  "正在播放《%s》%s。" % (ctx.get("title"), art))
        return ActionResponse(Action.RESPONSE, "没在播放",
                              "现在没有在播放音乐。")
    return ActionResponse(Action.RESPONSE, "指令不明",
                          "是要下一首、上一首、停止，还是调音量？")
