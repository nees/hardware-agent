import json
import os
import time
import asyncio
import opuslib_next
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.connection import ConnectionHandler
from core.utils import textUtils
from core.utils.util import audio_to_data
from core.providers.tts.dto.dto import SentenceType
from core.utils.audioRateController import AudioRateController

TAG = __name__
AUDIO_FRAME_DURATION = 60  # 音频帧时长（毫秒），与 Opus 编码 60ms/帧对齐
PRE_BUFFER_COUNT = 2  # 首段发送时不入队的帧数，避免流控延迟拉高首帧到达时间


async def sendAudioMessage(conn: "ConnectionHandler", sentenceType, audios, text, sentence_id=None):
    # 跳过旧句子残留音频
    if sentence_id is not None and sentence_id != conn.sentence_id:
        return

    if conn.tts.tts_audio_first_sentence:
        conn.logger.bind(tag=TAG).info(f"发送第一段语音: {text}")
        conn.tts.tts_audio_first_sentence = False

    if sentenceType == SentenceType.FIRST:
        # 字幕立即下发，不进音频流控队列：
        # 入队会让 sentence_start 被前面所有音频包堵住，字幕远晚于声音，
        # 而固件是"新句子覆盖旧气泡"，晚到就等于看不到完整句。
        await send_tts_message(conn, "sentence_start", text)

    await sendAudio(conn, audios)
    # 发送句子开始消息
    if sentenceType is not SentenceType.MIDDLE:
        conn.logger.bind(tag=TAG).info(f"发送音频消息: {sentenceType}, {text}")

    # 发送结束消息（如果是最后一个文本）
    # 通话需要维持speaking状态
    if not conn.calling and sentenceType == SentenceType.LAST:
        await send_tts_message(conn, "stop", None)
        if conn.close_after_chat:
            # 2026-12-20 长连接：idle_after_silence_seconds>0 时说完最后一句不 close，
            # 改发 system/idle 让设备回待机（WS 连接留着，空闲也能收主动播报）。
            if int(conn.config.get("idle_after_silence_seconds", 0) or 0) > 0:
                try:
                    await conn.websocket.send(
                        json.dumps({"type": "system", "command": "idle"}))
                    # 清掉残留 ASR 音频：设备收到 system/idle 后会回一条 listen stop，
                    # 那时 asr_audio 里若还有上一句的声音，会被再识别一次（实测出现
                    # “在。”）并触发新一轮对话。
                    try:
                        conn.reset_audio_states()
                    except Exception:
                        pass
                    conn.logger.bind(tag=TAG).info(
                        "对话结束：发送 system/idle 回待机（连接保留）")
                    conn.close_after_chat = False
                    # idle_sent 保持 True：设备空闲时不会来语音帧；唤醒瞬间的音频帧
                    # 先于 listen detect 到达，若把 idle_sent 清了会立刻又触发一轮
                    # “静默 120s 道别”（表现为唤醒后小智自动退出）。
                    # 在 listen detect（唤醒）里再清。
                    conn.last_activity_time = time.time() * 1000
                except Exception as e:
                    conn.logger.bind(tag=TAG).warning(f"发送 system/idle 失败: {e}")
                    await conn.close()
            else:
                await conn.close()


async def _wait_for_audio_completion(conn: "ConnectionHandler"):
    """
    等待音频队列清空并等待预缓冲包播放完成

    Args:
        conn: 连接对象
    """
    if hasattr(conn, "audio_rate_controller") and conn.audio_rate_controller:
        rate_controller = conn.audio_rate_controller
        send_delay_ms = conn.config.get("tts_audio_send_delay", 0)
        conn.logger.bind(tag=TAG).debug(
            f"等待音频发送完成，队列中还有 {len(rate_controller.queue)} 个包"
        )
        await rate_controller.queue_empty_event.wait()

        if send_delay_ms > 0:
            # 自定义节奏：等待最后帧在客户端播放完成
            playback_time = 2 * rate_controller.interval_ms / 1000.0
        else:
            # 默认节奏：前 N 帧预缓冲已直接发出，需要等待它们播放完成
            playback_time = (PRE_BUFFER_COUNT + 2) * rate_controller.interval_ms / 1000.0
        await asyncio.sleep(playback_time)

        conn.logger.bind(tag=TAG).debug("音频发送完成")


async def _send_to_mqtt_gateway(
    conn: "ConnectionHandler", opus_packet, timestamp, sequence
):
    """
    发送带16字节头部的opus数据包给mqtt_gateway，同时缓存音频用于AEC处理
    Args:
        conn: 连接对象
        opus_packet: opus数据包
        timestamp: 时间戳
        sequence: 序列号
    """
    # 如果启用了服务端AEC，缓存PCM数据用于后续AEC处理
    if conn.client_aec and timestamp > 0:
        if not hasattr(conn, "aec_audio_cache"):
            conn.aec_audio_cache = {}
            conn.aec_audio_cache_time = {}
            conn._send_opus_decoder = opuslib_next.Decoder(16000, 1)
        # 解码opus为PCM后缓存
        pcm_data = conn._send_opus_decoder.decode(bytes(opus_packet), 960)
        conn.aec_audio_cache[timestamp] = bytes(pcm_data)
        conn.aec_audio_cache_time[timestamp] = time.time()

    # 为opus数据包添加16字节头部
    header = bytearray(16)
    header[0] = 1  # type
    header[2:4] = len(opus_packet).to_bytes(2, "big")  # payload length
    header[4:8] = sequence.to_bytes(4, "big")  # sequence
    header[8:12] = timestamp.to_bytes(4, "big")  # 时间戳
    header[12:16] = len(opus_packet).to_bytes(4, "big")  # opus长度

    # 发送包含头部的完整数据包
    complete_packet = bytes(header) + opus_packet
    await conn.websocket.send(complete_packet)


async def sendAudio(
    conn: "ConnectionHandler", audios, frame_duration=AUDIO_FRAME_DURATION
):
    """
    发送音频包，使用 AudioRateController 进行精确的流量控制

    Args:
        conn: 连接对象
        audios: 单个opus包(bytes) 或 opus包列表
        frame_duration: 帧时长（毫秒），默认使用全局常量AUDIO_FRAME_DURATION
    """
    if audios is None or len(audios) == 0:
        return

    send_delay_ms = conn.config.get("tts_audio_send_delay", 0)
    is_single_packet = isinstance(audios, bytes)

    # 初始化或获取 RateController
    rate_controller, flow_control = _get_or_create_rate_controller(
        conn, frame_duration, is_single_packet, send_delay_ms
    )

    # 统一转换为列表处理
    audio_list = [audios] if is_single_packet else audios

    # 发送音频包
    await _send_audio_with_rate_control(
        conn, audio_list, rate_controller, flow_control, send_delay_ms
    )


def _get_or_create_rate_controller(
    conn: "ConnectionHandler", frame_duration, is_single_packet, send_delay_ms=0
):
    """
    获取或创建 RateController 和 flow_control

    Args:
        conn: 连接对象
        frame_duration: 帧时长
        is_single_packet: 是否单包模式（True: TTS流式单包, False: 批量包）
        send_delay_ms: 自定义发送间隔（毫秒）。

    Returns:
        (rate_controller, flow_control)
    """
    # 检查是否需要重置控制器
    need_reset = False

    if not hasattr(conn, "audio_rate_controller"):
        # 控制器不存在，需要创建
        need_reset = True
    else:
        rate_controller = conn.audio_rate_controller

        # 后台发送任务已停止, 则需要重置
        if (
            not rate_controller.pending_send_task
            or rate_controller.pending_send_task.done()
        ):
            need_reset = True
        # 当sentence_id 变化，需要重置
        elif (
            getattr(conn, "audio_flow_control", {}).get("sentence_id")
            != conn.sentence_id
        ):
            need_reset = True

    if need_reset:
        # 创建或获取 rate_controller
        if not hasattr(conn, "audio_rate_controller"):
            conn.audio_rate_controller = AudioRateController(
                frame_duration, send_delay=send_delay_ms
            )
        else:
            conn.audio_rate_controller.reset()

        # 初始化 flow_control
        conn.audio_flow_control = {
            "packet_count": 0,
            "sequence": 0,
            "sentence_id": conn.sentence_id,
        }

        # 启动后台发送循环
        _start_background_sender(
            conn, conn.audio_rate_controller, conn.audio_flow_control
        )

    return conn.audio_rate_controller, conn.audio_flow_control


def _start_background_sender(conn: "ConnectionHandler", rate_controller, flow_control):
    """
    启动后台发送循环任务

    Args:
        conn: 连接对象
        rate_controller: 速率控制器
        flow_control: 流控状态
    """

    async def send_callback(packet):
        # 检查是否应该中止
        if conn.client_abort:
            raise asyncio.CancelledError("客户端已中止")

        conn.last_activity_time = time.time() * 1000
        await _do_send_audio(conn, packet, flow_control)

    # 使用 start_sending 启动后台循环
    rate_controller.start_sending(send_callback)


async def _send_audio_with_rate_control(
    conn: "ConnectionHandler", audio_list, rate_controller, flow_control, send_delay_ms
):
    """
    使用 rate_controller 发送音频包

    Args:
        conn: 连接对象
        audio_list: 音频包列表
        rate_controller: 速率控制器
        flow_control: 流控状态
        send_delay_ms: 自定义发送间隔（毫秒）。
    """
    for packet in audio_list:
        if conn.client_abort:
            return

        conn.last_activity_time = time.time() * 1000

        if send_delay_ms > 0:
            # 自定义节奏模式：所有包入队按 send_delay 发（关闭预缓冲）
            rate_controller.add_audio(packet)
        else:
            # 默认节奏模式（60ms/包）：前 N 包预缓冲直接发，后续入队由后台任务按 interval_ms 节奏发
            if flow_control["packet_count"] < PRE_BUFFER_COUNT:
                await _do_send_audio(conn, packet, flow_control)
            else:
                rate_controller.add_audio(packet)


async def _do_send_audio(conn: "ConnectionHandler", opus_packet, flow_control):
    """
    执行实际的音频发送
    """
    packet_index = flow_control.get("packet_count", 0)
    sequence = flow_control.get("sequence", 0)

    if conn.conn_from_mqtt_gateway:
        # 计算时间戳（基于播放位置）
        start_time = time.time()
        timestamp = int(start_time * 1000) % (2**32)
        await _send_to_mqtt_gateway(conn, opus_packet, timestamp, sequence)
    else:
        # 直接发送opus数据包
        await conn.websocket.send(opus_packet)

    # 更新流控状态
    flow_control["packet_count"] = packet_index + 1
    flow_control["sequence"] = sequence + 1


_glyph_provider = None
_glyph_provider_lock = __import__("threading").Lock()
GLYPH_MANIFEST = "data/glyph/manifest.json"


def _get_glyph_provider():
    """加载官方 full bundle（Noto 完整字库 CBIN），失败返回 None。"""
    global _glyph_provider
    if _glyph_provider is not None:
        return _glyph_provider or None
    with _glyph_provider_lock:
        if _glyph_provider is not None:
            return _glyph_provider or None
        try:
            import os
            from pathlib import Path

            from core.utils.official_glyph_provider import FullGlyphProvider

            manifest = Path(os.environ.get("XZ_GLYPH_MANIFEST", GLYPH_MANIFEST))
            if not manifest.exists():
                _glyph_provider = False
                return None
            _glyph_provider = FullGlyphProvider(manifest)
            return _glyph_provider
        except Exception as e:
            import logging

            logging.getLogger(__name__).warning(f"加载 glyph bundle 失败: {e}")
            _glyph_provider = False
            return None


def _build_glyph_payload(conn: "ConnectionHandler", text: str):
    """按官方实现从 full-bundle CBIN 提取缺失字形，生成 glyph_push 负载。

    官方规范（docs/glyph-push.md）：字形位图和度量必须直接取自与设备同源的
    Noto full-bundle CBIN profile，不要在请求时用其它字体现渲染。
    """
    font_cap = getattr(conn, "text_font", None)
    features = getattr(conn, "features", None) or {}
    if not font_cap or not features.get("glyph_push"):
        return None

    try:
        bundle = font_cap.get("bundle")
        charset = font_cap.get("charset") or "basic"
        size = font_cap.get("size")
        bpp = font_cap.get("bpp")
        if not bundle or not size or not bpp:
            return None

        provider = _get_glyph_provider()
        if provider is None:
            return None
        if not provider.supports(bundle, charset, size, bpp):
            conn.logger.bind(tag=TAG).debug(
                f"glyph bundle 不匹配: {bundle}/{charset}/{size}/{bpp}"
            )
            return None

        # 设备固件字库换成 20 号后，hello 的 size 仍是 30（协议名义值），
        # 必须把它映射到 bundle 里真正存在、且与固件字库同号的 profile，
        # 否则字形尺寸/基线会和屏幕上的内置字对不上。
        size = int(size)
        profile_size = int(os.environ.get("XZ_GLYPH_PROFILE_SIZE", "20"))
        available = {s for (s, _b) in getattr(provider, "profiles", set())}
        if profile_size not in available:
            profile_size = size
        payload = provider.payload_for_text(text, profile_size, int(bpp), charset)
        if not payload:
            return None

        count = len(payload.get("glyphs", []))
        conn.logger.bind(tag=TAG).info(f"推送缺失字形 {count} 个（官方 bundle）")
        return {"glyph_push": payload}
    except Exception as e:
        conn.logger.bind(tag=TAG).warning(f"glyph 推送失败: {e}")
        return None


async def send_tts_message(conn: "ConnectionHandler", state, text=None):
    """发送 TTS 状态消息"""
    if text is None and state == "sentence_start":
        return
    message = {"type": "tts", "state": state, "session_id": conn.session_id}
    if text is not None:
        message["text"] = textUtils.check_emoji(text)

    # 字幕缺字补救：把设备字库没有的字形随本条 tts 消息一起推下去（glyph_push v1）
    if state == "sentence_start" and text:
        glyph_payload = _build_glyph_payload(conn, text)
        if glyph_payload:
            message.update(glyph_payload)

    # TTS播放结束
    if state == "stop":
        # 保存当前的 sentence_id，用于后续判断是否是当前轮次
        current_sentence_id = conn.sentence_id
        # 播放提示音
        tts_notify = conn.config.get("enable_stop_tts_notify", False)
        if tts_notify:
            stop_tts_notify_voice = conn.config.get(
                "stop_tts_notify_voice", "config/assets/tts_notify.mp3"
            )
            audios = await audio_to_data(stop_tts_notify_voice, is_opus=True)
            await sendAudio(conn, audios)
        # 等待所有音频包发送完成
        await _wait_for_audio_completion(conn)

        # 检查是否是当前轮次
        if current_sentence_id != conn.sentence_id:
            return

        # 停止音频发送循环（仅在流控器已初始化时调用）
        if hasattr(conn, "audio_rate_controller") and conn.audio_rate_controller:
            conn.audio_rate_controller.stop_sending()
        conn.clearSpeakStatus()

    # 发送消息到客户端
    await conn.websocket.send(json.dumps(message))


async def send_stt_message(conn: "ConnectionHandler", text):
    """发送 STT 状态消息"""
    end_prompt_str = conn.config.get("end_prompt", {}).get("prompt")
    if end_prompt_str and end_prompt_str == text:
        await send_tts_message(conn, "start")
        return

    # 解析JSON格式，提取实际的用户说话内容
    display_text = text
    try:
        # 尝试解析JSON格式
        if text.strip().startswith("{") and text.strip().endswith("}"):
            parsed_data = json.loads(text)
            if isinstance(parsed_data, dict) and "content" in parsed_data:
                # 如果是包含说话人信息的JSON格式，只显示content部分
                display_text = parsed_data["content"]
                # 保存说话人信息到conn对象
                if "speaker" in parsed_data:
                    conn.current_speaker = parsed_data["speaker"]
    except (json.JSONDecodeError, TypeError):
        # 如果不是JSON格式，直接使用原始文本
        display_text = text
    stt_text = textUtils.get_string_no_punctuation_or_emoji(display_text)
    await conn.websocket.send(
        json.dumps({"type": "stt", "text": stt_text, "session_id": conn.session_id})
    )
    await send_tts_message(conn, "start")
    # 发送start消息后客户端状态会处于说话中状态，同步服务端状态
    conn.client_is_speaking = True


async def send_display_message(conn: "ConnectionHandler", text):
    """发送纯显示消息"""
    message = {
        "type": "stt",
        "text": text,
        "session_id": conn.session_id
    }
    await conn.websocket.send(json.dumps(message))
