# -*- coding: utf-8 -*-
"""会议模式：分块实时转写 + 回推设备屏幕 + 结束自动出纪要。"""
import asyncio
import base64
import hashlib
import io
import json
import os
import re
import threading
import time
import urllib.request
import wave
from datetime import datetime
from loguru import logger

TAG = __name__
NL = chr(10)

SR = 16000
CHUNK_SECONDS = 2.5
CHUNK_BYTES = int(SR * 2 * CHUNK_SECONDS)
# 实时切句：单句最长秒数。说话一直没停时兜底硬切，
# 否则设备屏幕上永远不更新。
#
# 2026-12-14 现场实测（21:04 三分钟会议，21 个实时块）：
#   **句末->上屏**的延迟中位只有 0.65 秒，模型不慢；
#   慢的是**出字时机** —— 字幕是「整句说完才上屏」，所以
#   **首字滞后 = 块长 + 延迟**，连续讲话时块长可达 20 秒 -> 首字滞后 20.7 秒。
#   2026-12-15 第二次现场实测（24 分钟会议，332 块）：64% 的块是 5 秒硬切，
#   屏幕一直落后说话人 5 秒；同一场会还发现推屏一轮要 ~3 秒，
#   旧代码在转写期间直接丢掉音频帧 -> 录音有空洞、字幕越拖越晚。
#   硬切上限压到 1.5 秒（2026-12-15 21:46 现场实测：3 秒上限下
#   206 块里 169 块是 3 秒硬切，体感延迟中位 1.4 秒、P90 2.6 秒，
#   用户仍反馈「还是有延迟」）；说话停顿时由「静音切句」直接剪一刀上屏。
#   2026-12-15 22:10 现场实测：1.5 秒又切得太碎（8 分 46 秒出 360 行），
#   折中回 2.0 秒：块数 386 -> 297（少 23%），体感延迟中位 0.86 秒、
#   P90 1.70 秒（1.5 秒版是 0.67/1.31，3 秒版是 1.22/2.49）。
#   会议结束会用整段录音离线重切（_polish_transcript），
#   实时字幕被切碎不影响最终纪要。
#   2026-12-15 22:32 现场（2.5 分钟 96 块）：75 块是硬切，因为连续说话时
#   VAD 很少等到 350ms 的停顿。硬切改成在末尾 0.5 秒里找能量最低的微停顿下刀
#   （切点能量从 3.6 倍最安静点降到 1.3 倍）；上限放到 2.3 秒，块数 297 -> 289，
#   体感延迟中位 0.90 秒、P90 1.76 秒（仍快于 3 秒版的 1.22/2.49）。
STREAM_MAX_UTT = float(os.environ.get("MEETING_MAX_UTT", "2.3"))

# ── 流式字幕（2026-12-15 晚）──
# 旧链路：攒到 2.3 秒硬切或 VAD 停顿才整块转写、整句上屏。
# 新链路：说话过程中每 STREAM_PARTIAL 秒对当前缓冲重解一次，作为「当前行」推到
# 屏幕（下一次结果可改写它）；VAD 停顿才定稿成正式的一行。文字已经实时上屏，
# 不再需要为了出字而 2.3 秒硬切，上限放宽到 STREAM_MAX_UTT_STREAM。
# 离线回放 22:32 场（170 秒）：2.3 秒 92 块（硬切 69）；12 秒 29 块（硬切 5），
# 首字延迟中位 0.09 秒、P99 0.58 秒（逻辑时间 + 解码耗时）。
STREAM_ON = os.environ.get("MEETING_STREAM", "1") != "0"
STREAM_PARTIAL = float(os.environ.get("MEETING_PARTIAL", "0.4"))
STREAM_MAX_UTT_STREAM = float(os.environ.get("MEETING_MAX_UTT_STREAM", "12.0"))

# partial 用哪个 ASR 后端（2026-12-16 加，默认不变）。
#   "fun"    —— 老路径：每 STREAM_PARTIAL 秒把**累积缓冲区整段**重解一次。
#               音频越长越慢，是 O(n^2)；实测每拍 p50 0.39s / p90 0.69s / max 0.77s。
#   "sherpa" —— 新路径：X-ASR 流式增量解码，只喂新增的那一小段。
#               实测每拍 p50 0.013s / p90 0.014s / max 0.038s，CPU/音频秒 0.0265。
# 两种后端都只负责**实时 partial**；最终定稿/逐字稿仍然走 FunASR SenseVoiceSmall。
PARTIAL_ASR = os.environ.get("MEETING_PARTIAL_ASR", "fun").strip().lower()

# ── 每台设备「当前会议」的世代号 ────────────────────────────────────────────
# 推屏（self.meeting.*）走网关：按 client_id 找**当前**连接再投过去，
# 它不认识具体是哪一次会议。设备被强关机时，服务端这边旧会议的收尾任务
# （出纪要）还会继续跑；设备重连开了新会议后，旧任务一推就会打到新设备上，
# 屏幕上就出现「新会议在转写 + 上一次在生成纪要」叠在一起的画面。
#
# 所以每场会议带一个世代号：同一台设备开始新会议就 +1，
# 旧会话（含连接已断的）世代号对不上，就不再往设备推屏；
# 逐字稿、纪要文件、企微推送照旧，不丢内容。
_SESSION_GEN = {}
_SESSION_GEN_LOCK = threading.Lock()


def _device_key(conn) -> str:
    """一台设备的稳定标识：优先 client_id，其次 device_id/uuid。"""
    for attr in ("client_id", "device_id", "uuid"):
        v = getattr(conn, attr, None)
        if v:
            return str(v)
    return "conn:%d" % id(conn)


def _bump_session_gen(conn) -> int:
    key = _device_key(conn)
    with _SESSION_GEN_LOCK:
        gen = _SESSION_GEN.get(key, 0) + 1
        _SESSION_GEN[key] = gen
        return gen


def _push_allowed(conn) -> bool:
    """这次会话还能不能往设备推屏。

    两个条件都要满足：
      1. 连接还活着（连接断了就别推了，网关会投给重连后的设备）
      2. 还是这台设备「当前」的会议（新一代会议开始后旧会话作废）
    """
    if not getattr(conn, "meeting_pushable", True):
        return False
    gen = getattr(conn, "meeting_gen", None)
    if gen is None:
        return True
    key = _device_key(conn)
    with _SESSION_GEN_LOCK:
        return _SESSION_GEN.get(key, 0) == gen


def _rt(key, default=None):
    """读运行时配置（Web /settings 改的就是这个；file > env > default）。

    为什么要在**用的时候**读、而不是导入时读一次环境变量：
    Web 设置页写的是 data/meeting_runtime.json。如果代码只在 import 时
    读 os.environ，页面上改了也不生效 —— 那就成了个假开关。
    读文件有 mtime 缓存，每次调用只多一次 stat。
    """
    try:
        from core.meeting import runtime_settings as _rs
        return _rs.get(key, default)
    except Exception:
        return default

# 硬切时别切在字中间：在缓冲区末尾这么长的时间里找能量最低点（微停顿）下刀。
HARD_CUT_LOOKBACK = float(os.environ.get("MEETING_CUT_LOOKBACK", "0.5"))
HARD_CUT_MIN_KEEP = float(os.environ.get("MEETING_CUT_MIN_KEEP", "1.5"))

# 状态行（「● 记录中 mm:ss  N 句」）别每块都推：
# 那是一次额外的 HTTP 往返，实测每轮推屏 ~1.5 秒，
# 每块都推等于把字幕延迟直接翻倍。改成最多每 10 秒推一次。
STREAM_STATUS_EVERY = float(os.environ.get("MEETING_STATUS_EVERY", "10"))

# 连续「没有语音」超过这么久，就把这段时间的缓冲区丢掉。
# 背景音乐/空调噪声段 VAD 概率一直低于 0.2，等不到「静音切句」，
# 只能一路攒到硬切上限，然后刷出一行没内容的垃圾字幕
# （2026-12-14 实测：12~62 秒是 50 秒无人说话的背景音，硬切出两行「。」）。
# 必须小于硬切上限，否则垃圾块会先被硬切推上屏。
STREAM_IDLE_DROP = min(
    float(os.environ.get("MEETING_IDLE_DROP", "3")),
    STREAM_MAX_UTT)
# 长时间没声音时的「冲刷」阈值（采样点）。
# 必须比硬切上限长：硬切先把内容送出去，冲刷只是兜底。
IDLE_FLUSH_SAMPLES = int(float(os.environ.get("MEETING_IDLE_FLUSH", "6")) * SR)
# 纯噪声时逐步拉长冲刷间隔的上限
IDLE_FLUSH_MAX = int(float(os.environ.get("MEETING_IDLE_FLUSH_MAX", "30")) * SR)

# 只有标点、没有正文的识别结果（噪声/音乐/笑声）不上屏。
_NOISE_ONLY_CHARS = "。，、；：？！…,.?!;: ~·《》「」『』（）()【】“”\"'’‘-—_\u3000"


def _has_content(text: str) -> bool:
    """文本里除了标点还有没有真正的字。"""
    if not text:
        return False
    return any(ch not in _NOISE_ONLY_CHARS for ch in text)


# 块级能量下限（RMS，float 采样幅度）。低于它的块是底噪/静音，不送 ASR。
# 2026-12-15 22:10 现场：片尾 35 秒没人说话（RMS≈0.0006），SenseVoice
# 却反复吐「我。」，还在实时说话人里凭空多出一个「发言人4」。
# 正常说话块 RMS≈0.005 以上，0.0009 只拦底噪（该场 386 块里 35 块）。
STREAM_MIN_RMS = float(os.environ.get("MEETING_MIN_RMS", "0.0009"))


def _quiet_cut_pos(buf) -> int:
    """在缓冲区末尾找一个最安静的 30ms 当硬切口（返回字节偏移）。

    硬切躲不开时（连续说话没有 350ms 停顿），挑微停顿下刀比固定切在第 2.0 秒
    自然：切口落在字与字之间，而不是字中间。找不到就切在末尾。
    """
    try:
        import numpy as np
        total = len(buf)
        total_samples = total // 2
        min_keep = int(HARD_CUT_MIN_KEEP * SR)
        if total_samples <= min_keep:
            return total
        win = max(1, int(0.03 * SR))
        step = max(1, int(0.01 * SR))
        lo = max(min_keep, total_samples - int(HARD_CUT_LOOKBACK * SR))
        hi = total_samples - win
        if hi <= lo:
            return total
        x = np.frombuffer(bytes(buf), dtype=np.int16).astype(np.float32)
        best, best_rms = lo, None
        for off in range(lo, hi, step):
            seg = x[off:off + win]
            r = float(np.mean(seg * seg))
            if best_rms is None or r < best_rms:
                best_rms = r
                best = off
        pos = (best + win // 2) * 2
        return max(min_keep * 2, min(total, pos))
    except Exception:
        return len(buf)


def _chunk_rms(chunk: bytes) -> float:
    try:
        import numpy as np
        x = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
        if not len(x):
            return 0.0
        return float(np.sqrt((x * x).mean()))
    except Exception:
        return 1.0     # 算不出来就不拦，别影响正常转写

# 实时说话人标注：会议进行中就显示「发言人N」。
# 2026-12-15 用户拍板：实时做不到又快又准（切换发言人时第一句会算到上一位），
# 默认**关闭**实时标注；纪要仍用整段录音离线重切 + 声纹聚类分人。
# 想再试：MEETING_LIVE_SPEAKER=1。彻底回滚：sh tools/rollback_meeting_live_speaker.sh
LIVE_SPEAKER_ON = os.environ.get("MEETING_LIVE_SPEAKER", "0").strip().lower() not in (
    "0", "false", "off", "no")

_MODEL = None
_MODEL_LOCK = asyncio.Lock()
_MODEL_THREAD_LOCK = threading.Lock()
TAG_RE = re.compile(r"<\|[^|]*\|>")

GLOSSARY = {
    "阳山": "洋山",
    "前开港": "钱凯港",
    "前海港": "钱凯港",
    "海伐港": "海法港",
    "按桥": "岸桥",
    "堆厂": "堆场",
    "挤身": "跻身",
    "极卡": "集卡",
    # 通用 ASR 误听（2026-12 物理AI 访谈里统计出来的）
    "页冷": "液冷",
    "深城式": "生成式",
    "深城市的这个AI": "生成式的这个AI",
    "深城市AI": "生成式AI",
    "矩阵智能": "具身智能",
    "驱神智能": "具身智能",
    "巨神智能": "具身智能",
    "詹三煌": "黄仁勋",   # Jensen Huang 的音译
    # 摩尔线程那场访谈专有名词
    "模尔现场": "摩尔线程",
    "摩尔线城": "摩尔线程",
    "摩尔县城": "摩尔线程",
    "摩尔线车": "摩尔线程",
    "董龙飞": "董鹏飞",
    "马兆远": "马兆元",
    # 自我介绍：「我是首义」被听成「我是手艺」（只在自称语境替换）
    "我是手艺": "我是首义",
}

OLLAMA = "http://127.0.0.1:11434/api/generate"
# 2026-12-15：原来写的 qwen3.5-9b:guictx65536 本机已不存在，API 返回 404，
# minimax 一限流就整份纪要变空。本机实际装的是 gemma4:e4b（实测可用）。
LLM_MODEL = "gemma4:e4b"
OUT_DIR = os.path.expanduser("~/Documents/mynotebook/会议纪要")

# 逐字稿长度超过这个字符数就并行分块提炼，没超过就一次性丢给模型。
# 一次性调用少 7 次网络往返，是纪要生成耗时的大头。
# 实测：5.8 万字输入（2 小时会议的逐字稿量级）单次调用 77 秒跑通，
# 51K input_tokens + 12K output_tokens，API 侧不报上下文超限。
# 所以阈值放到 120000 字（约 3 小时会议），2 小时的会议仍然走单次调用。
ONESHOT_MAX_CHARS = 120000
# 并行提炼时的并发上限，避免把 MiniMax 打爆
PARALLEL_LIMIT = 6
# 分块大小（字符）。太小会让碎片化、要点丢失，太大则单块可能吃满上下文。
CHUNK_CHARS = 6000
# MiniMax 的 max_tokens。强制 thinking 模型里思考和正文共用这一个预算，
# 给不够就会 stop_reason=max_tokens 且正文为空（历史 bug 的根因）。
# 实测 API 接受到 262144 都不过期报错，但没必要给那么高：
# 2 小时会议实测 thinking 约 9.2K + 正文约 3K，65536 有十倍余量。
MINIMAX_MAX_TOKENS = 65536


def _fmt_ts(seconds: float) -> str:
    seconds = max(0, int(seconds))
    return "%02d:%02d:%02d" % (seconds // 3600, seconds % 3600 // 60,
                              seconds % 60)


def _line_text(line) -> str:
    """兼容旧格式（纯字符串）和新格式（带时间戳的 dict）。"""
    if isinstance(line, dict):
        return line.get("text", "")
    return line or ""


def _lines_to_text(lines) -> str:
    """逐字稿 -> 带时间戳的纯文本，喂给模型和落盘都用这个。

    有说话人标签时写成「[时间戳] 发言人A：内容」，
    这样摘要模型能区分谁说的，待办事项才能写对人。
    """
    out = []
    for line in lines:
        if isinstance(line, dict):
            spk = line.get("spk")
            prefix = _spk_prefix(spk)
            out.append("[%s] %s%s" % (_fmt_ts(line.get("t", 0)),
                                     prefix, line.get("text", "")))
        else:
            out.append(line or "")
    return NL.join(out)


def _spk_prefix(spk) -> str:
    """说话人标签 -> 逐字稿前缀。

    字母标签（A/B/C…）写成「发言人A：」；
    已升级成真名（如「首义」）就直接写「首义：」。
    """
    if not spk:
        return ""
    spk = str(spk).strip()
    if len(spk) == 1 and spk.isalpha():
        return "发言人%s：" % spk
    return "%s：" % spk


def _load_roster():
    """读 data/meeting_roster.json；失败返回 None（不影响纪要）。"""
    try:
        from core.meeting.roster import Roster
        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
        path = os.path.join(root, "data", "meeting_roster.json")
        return Roster.load(path) if os.path.isfile(path) else None
    except Exception:
        return None


def _apply_self_names(lines):
    """把「我是XXX」这类自我介绍升级成真名。

    只升级说这句话的那个 spk（强锚点）——别人介绍的、提到的名字
    不能算到说话人头上。返回同一个 list（原地改）。
    """
    try:
        from core.meeting.roster import extract_self_names
    except Exception:
        return lines
    roster = _load_roster()
    names = {}
    for ln in lines:
        if not isinstance(ln, dict):
            continue
        spk = ln.get("spk")
        if not spk:
            continue
        found = extract_self_names(ln.get("text", ""), roster=roster)
        if found:
            names.setdefault(spk, found[0])
    if not names:
        return lines
    for ln in lines:
        if isinstance(ln, dict) and ln.get("spk") in names:
            ln["spk"] = names[ln["spk"]]
    logger.bind(tag=TAG).info("speaker names: %s" % names)
    return lines


def fix_terms(text: str) -> str:
    for wrong, right in GLOSSARY.items():
        text = text.replace(wrong, right)
    return text


def _load_model():
    from funasr import AutoModel
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return AutoModel(model=os.path.join(root, "models", "SenseVoiceSmall"),
                     device="cpu", disable_update=True)


def _load_model_safe():
    '''加载 ASR 模型，进程内只加载一次。

    会议开始时后台预热（首句就不用等 4 秒模型加载），
    第一次真正转写时也能直接命中。
    '''
    global _MODEL
    with _MODEL_THREAD_LOCK:
        if _MODEL is None:
            _MODEL = _load_model()
        return _MODEL


async def _transcribe(pcm: bytes) -> str:
    import numpy as np
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    return await _transcribe_array(audio, SR, "/tmp/_meeting_chunk.wav")


async def _transcribe_array(audio, sr, tmp="/tmp/_meeting_seg.wav") -> str:
    """float32 音频 -> 文本。整理逐字稿时按话轮逐段调用。"""
    global _MODEL
    async with _MODEL_LOCK:
        if _MODEL is None:
            _MODEL = await asyncio.to_thread(_load_model_safe)
    import numpy as np
    import soundfile as sf

    sf.write(tmp, audio, sr)

    def run():
        r = _MODEL.generate(input=tmp, language="zh", use_itn=True)
        return TAG_RE.sub("", r[0]["text"]).strip()

    return await asyncio.to_thread(run)


def _gateway():
    path = os.path.expanduser(
        "~/Documents/esp32/xiaozhi-server/main/xiaozhi-server/data/.config.yaml")
    try:
        import yaml
        with io.open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        return (cfg.get("notify") or {}).get("gateway") or {}
    except Exception:
        return {}


def _local_base_url():
    """本机对局域网可见的地址，纪要短链要用它，手机才扫得开。"""
    path = os.path.expanduser(
        "~/Documents/esp32/xiaozhi-server/main/xiaozhi-server/data/.config.yaml")
    try:
        import yaml
        with io.open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        notify = cfg.get("notify") or {}
        base = (notify.get("base_url") or "").strip().rstrip("/")
        if base:
            # 2026-12-20: base_url 是 https 公网入口时直接用（443，不要再拼 8003）；
            # 否则还是局域网 http://IP:8003
            if base.startswith("https://"):
                return base
            host = base.split("//")[-1].split(":")[0]
            port = int((cfg.get("server") or {}).get("http_port", 8003))
            return "http://%s:%d" % (host, port)
    except Exception:
        pass
    try:
        from core.utils.util import get_local_ip
        return "http://%s:8003" % get_local_ip()
    except Exception:
        pass
    try:
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.1.1", 80))
        ip = s.getsockname()[0]
        s.close()
        return "http://%s:8003" % ip
    except Exception:
        return "http://127.0.0.1:8003"


INDEX_PATH = os.path.join(OUT_DIR, ".index.json")


def _register_meeting(filename: str) -> str:
    """给纪要文件登记一个短 id，返回 id。"""
    mid = hashlib.sha1(filename.encode("utf-8")).hexdigest()[:8]
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        index = {}
        if os.path.isfile(INDEX_PATH):
            with io.open(INDEX_PATH, encoding="utf-8") as f:
                index = json.load(f)
        index[mid] = filename
        with io.open(INDEX_PATH, "w", encoding="utf-8") as f:
            json.dump(index, f, ensure_ascii=False, indent=1)
    except Exception:
        pass
    return mid


def _qr_payload(url: str):
    """生成二维码位图，返回 (base64 数据, 模块数)。"""
    try:
        import qrcode
        qr = qrcode.QRCode(box_size=1, border=2,
                           error_correction=qrcode.constants.ERROR_CORRECT_M)
        qr.add_data(url)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        raw = bytearray()
        for row in matrix:
            raw.append(0)  # 行分隔
            for cell in row:
                raw.append(1 if cell else 0)
        return base64.b64encode(bytes(raw)).decode("ascii"), len(matrix)
    except Exception:
        return None, 0


def _first_summary(merged: str) -> str:
    """从纪要正文里挑出「一句话摘要」那一段，给设备屏幕显示。"""
    try:
        for line in merged.split(NL):
            s = line.strip()
            if s.startswith("#"):
                continue
            if s:
                return s
    except Exception:
        pass
    return ""


def _fmt_duration(seconds) -> str:
    """秒数 -> 「18分钟」「1小时5分」「52秒」。"""
    try:
        s = int(round(max(0.0, float(seconds))))
    except Exception:
        return ""
    if s < 60:
        return "%d秒" % s
    m = s // 60
    if m < 60:
        return "%d分钟" % m
    h, m = divmod(m, 60)
    return ("%d小时%d分" % (h, m)) if m else ("%d小时" % h)


def _clip_topic(text: str, width: float = 16.0) -> str:
    """按屏幕「全角字宽」截断一句话主题：汉字 1.0，ASCII 0.55，超出加省略号。"""
    text = " ".join((text or "").split())
    if not text:
        return ""
    w = 0.0
    out = []
    for ch in text:
        cw = 0.55 if ord(ch) < 0x80 else 1.0
        if w + cw > width:
            return "".join(out).rstrip("，、；：,;: .") + "…"
        out.append(ch)
        w += cw
    return text


def _meeting_result_info(conn, lines, merged) -> str:
    """结果页二维码下面那两行：时间/时长/人数 + 一句话题。

    以前屏上放的是「一句话摘要」全文，一行放不下也传不完，用户看到的
    只是半句话。这里改成确定性的会议信息，保证整行完整、有信息量。
    """
    try:
        start = float(getattr(conn, "meeting_start_ts", 0) or 0)
        end = float(getattr(conn, "meeting_end_ts", 0) or 0) or time.time()
        parts = []
        if start > 0:
            parts.append("%s-%s" % (
                datetime.fromtimestamp(start).strftime("%H:%M"),
                datetime.fromtimestamp(end).strftime("%H:%M")))
            parts.append(_fmt_duration(end - start))
        spks = set()
        for line in lines or []:
            if isinstance(line, dict) and line.get("spk"):
                spks.add(str(line.get("spk")))
        if spks:
            parts.append("%d人" % len(spks))
        info = " · ".join(parts)
        topic = _clip_topic(_first_summary(merged))
        if topic:
            info = (info + NL + "主题：" + topic) if info else ("主题：" + topic)
        return info
    except Exception:
        return ""


def _signature_key():
    env = os.path.expanduser("~/Documents/esp32/xiaozhi-mqtt-gateway/.env")
    try:
        with io.open(env, encoding="utf-8") as f:
            for line in f:
                if line.startswith("MQTT_SIGNATURE_KEY="):
                    return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


async def _call_tool(conn, tool: str, args: dict):
    """经设备当前的 WebSocket 连接下发一次 MCP 工具调用（WS 直连，不走网关）。

    2026-12-20: 之前走 MQTT 网关 /api/commands；切 WS 直连后网关没有设备连接，
    所有 meeting 推屏（text / partial / status / qr / summary）都返回 None。
    """
    mcp_client = getattr(conn, "mcp_client", None)
    if mcp_client is None:
        return None
    try:
        if not await mcp_client.is_ready():
            return None
        from core.providers.tools.device_mcp.mcp_handler import send_mcp_message
        tool_call_id = await mcp_client.get_next_id()
        fut = asyncio.get_running_loop().create_future()
        await mcp_client.register_call_result_future(tool_call_id, fut)
        await send_mcp_message(conn, {
            "jsonrpc": "2.0", "id": tool_call_id, "method": "tools/call",
            "params": {"name": tool, "arguments": args or {}},
        })
        raw = await asyncio.wait_for(fut, timeout=15)
        if isinstance(raw, dict) and raw.get("isError") is True:
            return None
        return raw if raw is not None else {}
    except Exception:
        return None


def start(conn):
    conn.meeting_mode = True
    # 新一场会议：世代号 +1。之前那场（哪怕连接已断、收尾任务还在跑出纪要）
    # 世代号对不上，就不会再往设备推屏，避免和新会议画面叠在一起。
    conn.meeting_gen = _bump_session_gen(conn)
    conn.meeting_pushable = True
    conn.meeting_buf = bytearray()
    conn.meeting_buf_start = 0      # 待转写缓冲区在整段录音里的起始字节
    conn.meeting_vad = None          # 流式静音检测器（按静音切整句）
    conn.meeting_speaker = None      # 实时说话人跟踪器（后台线程加载）
    conn.meeting_idle = 0.0          # 连续「没有语音」的秒数
    conn.meeting_idle_samples = 0    # 连续「没有语音」的采样点数（整数计时）
    conn.meeting_idle_limit = IDLE_FLUSH_SAMPLES  # 冲刷阈值（噪声多时自动放宽）
    conn.meeting_last_status = 0.0   # 上次推状态行的时间
    conn.meeting_lines = []
    # 流式字幕：设备要支持 self.meeting.partial（新固件）。旧固件第一次推
    # partial 会失败两次，自动退回老链路（2.3 秒硬切，不推 partial）。
    conn.meeting_stream = STREAM_ON
    conn.meeting_max_utt = (float(_rt("max_utt_stream", STREAM_MAX_UTT_STREAM))
                            if STREAM_ON else STREAM_MAX_UTT)
    conn.meeting_last_partial = 0.0
    conn.meeting_partial_text = ""
    conn.meeting_partial_pending = 0
    conn.meeting_partial_fail = 0
    conn.meeting_start_ts = time.time()
    conn.meeting_end_ts = 0.0
    conn.meeting_busy = False
    # 转写+推屏交给后台 worker：收音频不能等它
    # 上一场会议的 worker 先收掉，不然会一直挂在旧队列上（泄漏一个 task）
    old_worker = getattr(conn, "meeting_worker", None)
    if old_worker is not None:
        try:
            old_worker.cancel()
        except Exception:
            pass
    conn.meeting_queue = asyncio.Queue()
    conn.meeting_worker = asyncio.create_task(_meeting_worker(conn))
    # X-ASR 后端：提前把模型加载掉，别让第一拍 partial 背 1.1 秒的加载成本。
    # 放后台线程，不阻塞 start()。
    if _rt("partial_asr", PARTIAL_ASR) == "sherpa":
        _warmup_xasr()
    # 已上传音频总字节数，用来精确推算每一句在录音流里的时间位置
    conn.meeting_audio_bytes = 0
    conn.meeting_audio_path = None
    conn.meeting_wav = None
    conn.meeting_stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    _open_audio(conn)

    if LIVE_SPEAKER_ON:
        _start_live_speaker(conn)


def _open_audio(conn):
    """开始落盘会议音频（wav，单声道 16k）。"""
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        path = os.path.join(OUT_DIR, "%s.wav" % conn.meeting_stamp)
        w = wave.open(path, "wb")
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        conn.meeting_wav = w
        conn.meeting_audio_path = path
    except Exception:
        conn.meeting_wav = None
        conn.meeting_audio_path = None


def _close_audio(conn):
    """关闭音频文件，返回落盘路径（失败返回 None）。"""
    w = getattr(conn, "meeting_wav", None)
    path = getattr(conn, "meeting_audio_path", None)
    if w is not None:
        try:
            w.close()
        except Exception:
            pass
    conn.meeting_wav = None
    return path


def stop(conn):
    conn.meeting_mode = False
    conn.meeting_reason = "stop"
    conn.meeting_end_ts = time.time()
    # 缓冲区里可能还有没切出来的语音（说到一半被按停键结束）。
    # 先进队列再关，别把这最后一句丢掉。
    buf = getattr(conn, "meeting_buf", None)
    if buf:
        t = getattr(conn, "meeting_buf_start", 0) / float(SR * 2)
        q = getattr(conn, "meeting_queue", None)
        if q is not None:
            try:
                q.put_nowait((bytes(buf), t, "stop"))
            except Exception:
                pass
        conn.meeting_buf = bytearray()
    _close_audio(conn)
    asyncio.create_task(_finish_meeting(conn))


async def _finish_meeting(conn):
    """等后台把队列里剩下的块处理完，再出纪要。

    旧逻辑是 stop() 里直接读 conn.meeting_lines，
    但队列里可能还有没转写的块 -> 最后几句话会丢在纪要外。
    """
    q = getattr(conn, "meeting_queue", None)
    if q is not None:
        try:
            await asyncio.wait_for(q.join(), timeout=120)
        except Exception as e:
            logger.bind(tag=TAG).warning("meeting drain timeout: %s" % e)
        try:
            await q.put(None)
        except Exception:
            pass
        worker = getattr(conn, "meeting_worker", None)
        if worker is not None:
            try:
                await asyncio.wait_for(worker, timeout=10)
            except Exception:
                worker.cancel()
    lines = list(getattr(conn, "meeting_lines", []) or [])
    if lines:
        # 队列排空之后再落盘：连接被掐断时也要保住最后几句话
        if getattr(conn, "meeting_reason", None):
            try:
                path = save_transcript(lines, conn.meeting_reason)
                conn.logger.bind(tag=TAG).info(
                    "meeting transcript saved: %s" % path)
            except Exception:
                pass
        await finish(conn, lines)


def on_connection_closed(conn):
    """连接被关闭时（服务端超时、掉网、客户端断开）保住已转写的会议内容。

    会议模式下逐字稿只存在 conn 上，连接一断就全丢了，
    所以这里在连接关闭时立刻落盘并生成纪要。
    """
    if not getattr(conn, "meeting_mode", False):
        return
    conn.meeting_mode = False
    conn.meeting_reason = "disconnect"
    # 连接已经断了：这时再推屏，网关会投给重连后的设备（可能正在开新会议），
    # 所以这一场不再推屏；逐字稿和纪要照旧落盘。
    conn.meeting_pushable = False
    conn.meeting_end_ts = time.time()
    # 缓冲区里可能还有没转写的语音，先冲进队列
    buf = getattr(conn, "meeting_buf", None)
    if buf:
        t = getattr(conn, "meeting_buf_start", 0) / float(SR * 2)
        q = getattr(conn, "meeting_queue", None)
        if q is not None:
            try:
                q.put_nowait((bytes(buf), t, "close"))
            except Exception:
                pass
        conn.meeting_buf = bytearray()
    _close_audio(conn)
    # 队列里可能还有块没转写完 —— 等它们处理完再落盘 + 出纪要，
    # 否则最后几句话会缺在逐字稿和纪要外面。
    #
    # 注意：先确认有 running loop 再创建 coroutine。
    # asyncio.create_task() 在没有 loop 时会抛 RuntimeError，但协程对象
    # 已经被创建了，没人 await 它 -> "coroutine was never awaited" 警告，
    # 而且这段收尾逻辑在同步上下文里其实是**根本没跑**的。
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None:
        try:
            loop.create_task(_finish_meeting(conn))
        except Exception:
            pass


def save_transcript(lines, reason="unknown"):
    """把逐字稿落盘。用于连接被异常掐断时保住已转写内容。"""
    if not lines:
        return None
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
        path = os.path.join(OUT_DIR, "transcript-%s-%s.txt" % (stamp, reason))
        with io.open(path, "w", encoding="utf-8") as f:
            f.write(_lines_to_text(lines) + NL)
        return path
    except Exception:
        return None


def _start_live_speaker(conn):
    '''后台预加载模型，别让会议第一句话卡住。

    声纹模型（ERes2Net v2）约 4 秒、ASR 模型（SenseVoice）约 4 秒，
    都放后台线程预热：2026-12-14 实测，不预热的话第一句要多等 4 秒。
    加载失败也不影响会议，只是没有发言人标签。
    '''

    def _warm_spk():
        try:
            from core.meeting.live_speaker import LiveSpeaker
            ls = LiveSpeaker()
            if ls.warmup():
                conn.meeting_speaker = ls
        except Exception as e:
            logger.bind(tag=TAG).error("live speaker warmup failed: %s" % e)

    def _warm_asr():
        try:
            _load_model_safe()
        except Exception as e:
            logger.bind(tag=TAG).error("asr warmup failed: %s" % e)

    threading.Thread(target=_warm_spk, daemon=True).start()
    threading.Thread(target=_warm_asr, daemon=True).start()


async def _live_speaker_track(conn, chunk, stat=None):
    '''声纹跟踪 —— **和转写并行**，不占关键路径。

    2026-12-14 实测：20 秒一块的声纹要 335ms。串行跑会直接加到字幕延迟上，
    并行后墙钟耗时变成 max(ASR, 声纹)。出错返回空串（静默降级）。
    '''
    if not LIVE_SPEAKER_ON:
        return ""
    ls = getattr(conn, "meeting_speaker", None)
    if ls is None:
        return ""
    try:
        import time as _t
        t0 = _t.time()
        r = await asyncio.to_thread(ls.track, chunk) or ""
        if stat is not None:
            stat["ms"] = int((_t.time() - t0) * 1000)
        return r
    except Exception as e:
        logger.bind(tag=TAG).warning("live speaker failed: %s" % e)
        return ""


async def _live_speaker_label(conn, chunk, text):
    '''一步拿到显示名（离线/测试用；实时链路走 _live_speaker_track + display_for）。'''
    label = await _live_speaker_track(conn, chunk)
    if not label:
        return ""
    ls = getattr(conn, "meeting_speaker", None)
    try:
        return ls.display_for(label, text) or ""
    except Exception:
        return label


async def handle_audio(conn, pcm_frame):
    if not getattr(conn, "meeting_mode", False):
        return
    # 这里**不能**因为「正在转写」就把音频丢掉。
    # 转写+推屏一轮要 1~3 秒（ASR 0.2s + MCP 推屏），
    # 旧代码 meeting_busy 时直接 return，那些帧既没进缓冲区也没进录音。
    # 现在改成：收音频永远不丢，转写+推屏丢给后台 worker。
    conn.meeting_buf.extend(pcm_frame)
    conn.meeting_audio_bytes = getattr(conn, "meeting_audio_bytes", 0) + len(pcm_frame)
    if getattr(conn, "meeting_buf_start", None) is None:
        conn.meeting_buf_start = conn.meeting_audio_bytes - len(pcm_frame)
    # 这一段在整段录音里的起始字节，取的时候别被后面的推进改掉
    start_byte = conn.meeting_buf_start

    # 录音文件要存完整音频（含中间的静音），结束时整段重切才找得到静音边界
    wav = getattr(conn, "meeting_wav", None)
    if wav is not None:
        try:
            wav.writeframes(pcm_frame)
        except Exception:
            pass

    chunk = b""
    reason = ""
    try:
        # 实时切句的 VAD：按运行配置建（energy_vad=fallback 时是
        # FallbackVad —— silero 为主 + 能量兜底；否则还是原来的 StreamVad）。
        # 配置改了立刻生效：只在会话第一次建 VAD 时读一次。
        from core.meeting.segment import make_stream_vad
        if getattr(conn, "meeting_vad", None) is None:
            conn.meeting_vad = make_stream_vad()
        import numpy as np
        x = np.frombuffer(pcm_frame, dtype=np.int16).astype(np.float32) / 32768.0
        cut = conn.meeting_vad.feed(x)

        # VAD 的 voice_end（绝对采样点）只用来判断「这一段有没有人说话」。
        frame_start_sample = conn.meeting_buf_start // 2
        vad_voice_end = int(getattr(conn.meeting_vad, "voice_end", 0) or 0)

        # ① 停顿切句：VAD 判出一句说完（默认 350ms 的低音量）就剪一刀，
        #    说完立刻上屏，不用等下一句，也不用等硬切上限。
        if cut:
            pos = cut * 2 - conn.meeting_buf_start
            if 0 < pos <= len(conn.meeting_buf):
                chunk = bytes(conn.meeting_buf[:pos])
                conn.meeting_buf = conn.meeting_buf[pos:]
                conn.meeting_buf_start += pos
                conn.meeting_voice_end = 0
                reason = "cut"

        # ② 长时间没声音：把缓冲区里**说过的话**冲刷出去。
        #    旧逻辑在这里是「丢掉」—— 说话一停，那半句话就永远不上屏，
        #    直到下一句语音进来才可能带出去。用户实测反馈就是这个现象。
        #    现场 24 分钟会议实测：旧逻辑丢掉了 63 秒音频，
        #    其中 19:22 那一段连续丢了 9 次 = 27 秒，屏幕直接黑掉。
        #
        #    静音计时自己维护（用整数采样点）：说话就清零、冲刷完也清零。
        #    别直接用 VAD 的 pause 计数 —— 那个计数只增不减，
        #    冲刷之后每一帧都会再冲刷一次（每 100ms 一次 ASR）。
        idle_samples = getattr(conn, "meeting_idle_samples", 0)
        idle_seconds = idle_samples / float(SR)
        if vad_voice_end > frame_start_sample:
            idle_samples = 0        # 有人在说话
        else:
            idle_samples += len(x)
        conn.meeting_idle_samples = idle_samples
        if (not chunk and idle_samples >= getattr(
                conn, "meeting_idle_limit", IDLE_FLUSH_SAMPLES)
                and conn.meeting_buf):
            chunk = bytes(conn.meeting_buf)
            total = len(conn.meeting_buf)
            conn.meeting_buf = bytearray()
            conn.meeting_buf_start += total
            conn.meeting_voice_end = 0
            reason = "idle"
            logger.bind(tag=TAG).info(
                "meeting idle %.1fs: flush %d bytes" % (
                    idle_seconds, len(chunk)))
            idle_samples = 0
            conn.meeting_idle_samples = 0
    except Exception as e:
        logger.bind(tag=TAG).error("meeting vad failed: %s" % e)

    # ③ 兜底硬切：缓冲区攒够 STREAM_MAX_UTT 就切，不管 VAD 有没有判出声。
    #    旧规则按「语音长度」算：VAD 漏判（小声/停顿判成静音）时
    #    缓冲区永远到不了上限 —— 现场实测「说完停住，文字不出来」。
    max_utt = getattr(conn, "meeting_max_utt", STREAM_MAX_UTT)
    if not chunk and len(conn.meeting_buf) >= int(max_utt * SR * 2):
        pos = _quiet_cut_pos(conn.meeting_buf)
        chunk = bytes(conn.meeting_buf[:pos])
        del conn.meeting_buf[:pos]
        conn.meeting_buf_start += pos
        conn.meeting_voice_end = 0
        reason = "hard"

    # ④ 流式 partial：说话过程中把「当前这句还没说完的部分」先推上屏。
    #    只入队、不在这里解码（解码+推屏在 worker 串行做，保证不会和定稿乱序）。
    #    有未处理的 partial 就跳过这一拍，别把队列堆起来。
    if (not chunk and getattr(conn, "meeting_stream", False)
            and getattr(conn, "meeting_partial_fail", 0) < 2):
        now = time.time()
        q = getattr(conn, "meeting_queue", None)
        if (q is not None and not getattr(conn, "meeting_partial_pending", 0)
                and now - getattr(conn, "meeting_last_partial", 0.0)
                >= float(_rt("partial_interval", STREAM_PARTIAL))):
            vad = getattr(conn, "meeting_vad", None)
            ve = int(getattr(vad, "voice_end", 0) or 0) if vad is not None else 0
            # meeting_buf_start 是字节，vad.voice_end 是采样点：都换成字节再比
            end = ve * 2 - conn.meeting_buf_start
            if end >= int(0.25 * SR * 2):
                end = min(end, len(conn.meeting_buf))
                snap = bytes(conn.meeting_buf[:end])
                conn.meeting_last_partial = now
                conn.meeting_partial_pending = 1
                q.put_nowait(("partial", snap,
                              conn.meeting_buf_start / float(SR * 2), ""))
                return

    if not chunk:
        return

    # 这一块在整段录音里的起始位置（秒），由缓冲区起始字节反推，
    # 与识别耗时无关，所以时间戳是准的。
    t = start_byte / float(SR * 2)

    # 有 worker 就排队给后台串行处理（不阻塞收音频），
    # 没有就当场处理（单元测试路径）。
    q = getattr(conn, "meeting_queue", None)
    if q is not None:
        q.put_nowait((chunk, t, reason))
        return
    await _process_chunk(conn, chunk, t, reason)


async def _process_chunk(conn, chunk, t, reason=""):
    """转写 + 标说话人 + 推给设备。

    单独拎出来是为了让「收音频」和「转写推屏」彻底解耦：
    推屏是一次 HTTP 往返（_call_tool），慢的时候不能挡住音频接收。
    """
    conn.meeting_busy = True
    t0 = time.time()
    produced = False
    try:
        if _chunk_rms(chunk) < STREAM_MIN_RMS:
            # 纯底噪/静音：别送 ASR（会幻觉出「我。」），也别拿去标说话人
            return
        text = await _transcribe(chunk)
        if not text:
            return
        text = fix_terms(text)
        if not _has_content(text):
            # 只有标点：这段音频里没有能识别的话（噪声/音乐/笑声）。
            # 不上屏、不进逐字稿，屏幕上就别刷「。」这种垃圾行。
            return
        produced = True
        t1 = time.time()
        # 实时说话人：识别完文本、推给设备之前算一次。识别不了就静默跳过。
        spk = await _live_speaker_label(conn, chunk, text)
        line = {"t": round(t, 1), "text": text}
        if spk:
            # 逐字稿里的写法是「发言人%s：」，存的时候不要重复前缀
            line["spk"] = spk[3:] if spk.startswith("发言人") else spk
        conn.meeting_lines.append(line)
        if _push_allowed(conn):
            await _call_tool(conn, "self.meeting.text", {
                "text": ("%s：%s" % (spk, text)) if spk else text})
        # 这一行定稿上屏后，设备端的「当前行」被钉成正式行；清掉暂存文本
        conn.meeting_partial_text = ""
        t2 = time.time()
        # 状态行别每块都推：那是一次额外的 HTTP 往返，
        # 每轮推屏 ~1.5 秒，每块都推等于把延迟直接翻倍。
        if t2 - getattr(conn, "meeting_last_status", 0.0) >= STREAM_STATUS_EVERY:
            conn.meeting_last_status = t2
            elapsed = int(t2 - conn.meeting_start_ts)
            # 状态行右边要给设备端的「第N页」留位置，别写太宽
            status = "● %02d:%02d:%02d  %d句" % (
                elapsed // 3600, elapsed % 3600 // 60, elapsed % 60,
                len(conn.meeting_lines))
            if _push_allowed(conn):
                await _call_tool(conn, "self.meeting.status", {"text": status})
        q = getattr(conn, "meeting_queue", None)
        depth = q.qsize() if q is not None else 0
        conn.logger.bind(tag=TAG).info(
            "meeting chunk [%s] %s (%s asr %.2fs push %.2fs q%d)" % (
                _fmt_ts(t), text, reason, t1 - t0, t2 - t1, depth))
    except Exception as e:
        conn.logger.bind(tag=TAG).error("meeting chunk failed: %s" % e)
    finally:
        conn.meeting_busy = False
        # 冲刷出来却什么都没识别出来 -> 这一段多半是环境噪声。
        # 把下次冲刷的等待时间拉长，别一直往 ASR 里灌垃圾。
        if reason == "idle":
            if produced:
                conn.meeting_idle_limit = IDLE_FLUSH_SAMPLES
            else:
                conn.meeting_idle_limit = min(
                    getattr(conn, "meeting_idle_limit", IDLE_FLUSH_SAMPLES) * 2,
                    IDLE_FLUSH_MAX)


def _xasr_partial(conn, chunk, t):
    """X-ASR 增量解码（同步，跑在线程里）。

    partial 队列项的第 3 个字段 t 就是「快照起始字节 / (SR*2)」，
    也就是快照在整段录音里的绝对起点。拿它来对齐流：

    * 同一个句子里，缓冲区起始字节不变，partial 快照是它的**前缀增长**，
      所以只喂新增的那一段，已识别的部分不重算。
    * 一旦切句/冲刷把缓冲区前缀削掉了，起点字节会变 —— 这时是新句子，
      重开一条流（``recognizer.reset(stream)``），否则上一句的字会串进来。

    返回当前这句的累计识别结果（可能是空串）。
    """
    from core.providers.asr.sherpa_stream_local import XAsrSession

    sess = getattr(conn, "meeting_xasr", None)
    if sess is None:
        sess = XAsrSession()
        conn.meeting_xasr = sess
        conn.meeting_xasr_base = None
        conn.meeting_xasr_fed = 0

    # 快照在整段录音里的起始字节（t 可能带浮点误差，取整）
    base = int(round(float(t) * SR * 2))

    if getattr(conn, "meeting_xasr_base", None) != base:
        if getattr(conn, "meeting_xasr_base", None) is not None:
            # 缓冲被切过 -> 新句子，重开流（新建的流本来就是空的，不用重置）
            sess.reset()
        conn.meeting_xasr_base = base
        conn.meeting_xasr_fed = 0

    fed = int(getattr(conn, "meeting_xasr_fed", 0) or 0)
    if len(chunk) < fed:
        # 快照比上次还短，不可能（partial 快照只增不减）；按重开处理
        sess.reset()
        conn.meeting_xasr_fed = 0
        fed = 0

    if len(chunk) > fed:
        sess.feed_bytes(bytes(chunk[fed:]))
        conn.meeting_xasr_fed = len(chunk)

    return sess.text()


_XASR_WARMED = False


def _warmup_xasr():
    """后台把 X-ASR recognizer 加载掉。

    模型加载实测 1.1 秒。如果不预热，这一秒会落在**第一拍 partial** 上
    （e2e 实测 max 1858ms 就是它），第一行字会明显迟到。
    recognizer 是进程内单例，重复调用是 no-op。
    """
    global _XASR_WARMED
    if _XASR_WARMED:
        return
    _XASR_WARMED = True

    def _run():
        try:
            from core.providers.asr.sherpa_stream_local import XAsrStreamer
            XAsrStreamer.get()
        except Exception as e:
            logger.bind(tag=TAG).warning("X-ASR 预热失败（不影响会议）: %s" % e)

    try:
        t = threading.Thread(target=_run, name="xasr-warmup", daemon=True)
        t.start()
    except Exception as e:
        logger.bind(tag=TAG).warning("X-ASR 预热线程启动失败: %s" % e)


async def _partial_text(conn, chunk, t):
    """partial 文本：按 PARTIAL_ASR 选后端，X-ASR 挂了自动回退老路径。"""
    if (_rt("partial_asr", PARTIAL_ASR) == "sherpa"
            and not getattr(conn, "meeting_partial_asr_broken", False)):
        try:
            return await asyncio.to_thread(_xasr_partial, conn, chunk, t)
        except Exception as e:
            conn.logger.bind(tag=TAG).error(
                "X-ASR partial 失败，本场回退 FunASR 重解: %s" % e)
            conn.meeting_partial_asr_broken = True
    return await _transcribe(chunk)


async def _process_partial(conn, chunk, t):
    """流式 partial：把「当前这句还没说完的部分」推给设备当前行。

    结果可以（也应该）被下一次 partial 或最终定稿改写；设备端
    self.meeting.partial 替换的只是当前行，不动已定稿的行。
    推不上去（旧固件没有这个工具 / 网关断）连续两次就退回老链路。
    """
    if not getattr(conn, "meeting_stream", False):
        return
    try:
        if _chunk_rms(chunk) < STREAM_MIN_RMS:
            return
        text = await _partial_text(conn, chunk, t)
        if not text:
            return
        text = fix_terms(text)
        if not _has_content(text):
            return
        if text == getattr(conn, "meeting_partial_text", ""):
            return
        if not _push_allowed(conn):
            return
        res = await _call_tool(conn, "self.meeting.partial", {"text": text})
        if res is None:
            fails = getattr(conn, "meeting_partial_fail", 0) + 1
            conn.meeting_partial_fail = fails
            if fails >= 2 and getattr(conn, "meeting_stream", False):
                conn.meeting_stream = False
                conn.meeting_max_utt = STREAM_MAX_UTT
                conn.logger.bind(tag=TAG).warning(
                    "meeting partial unsupported (%d fails), fallback to %.1fs cuts" % (
                        fails, STREAM_MAX_UTT))
            return
        conn.meeting_partial_fail = 0
        conn.meeting_partial_text = text
        conn.logger.bind(tag=TAG).info(
            "meeting partial [%s] %s" % (_fmt_ts(t), text))
    except Exception as e:
        conn.logger.bind(tag=TAG).error("meeting partial failed: %s" % e)


async def _meeting_worker(conn):
    """后台把切好的块按顺序转写并推屏。

    队列保证顺序（字幕不能乱序），worker 让收音频不用等转写。
    """
    q = getattr(conn, "meeting_queue", None)
    if q is None:
        return
    while True:
        item = await q.get()
        try:
            if item is None:
                break
            # 流式 partial：(\"partial\", pcm, t, \"\")
            if len(item) == 4 and item[0] == "partial":
                conn.meeting_partial_pending = 0
                await _process_partial(conn, item[1], item[2])
                continue
            # 队列里是 (chunk, t, reason) 三元组；
            # 兼容两元组，别因为少一个字段就把最后几句弄丢了。
            if len(item) == 3:
                chunk, t, reason = item
            else:
                chunk, t = item
                reason = ""
            await _process_chunk(conn, chunk, t, reason)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.bind(tag=TAG).error("meeting worker failed: %s" % e)
        finally:
            q.task_done()


def _minimax_cfg():
    try:
        cfg = json.load(io.open(os.path.expanduser("~/.openclaw/openclaw.json"), encoding="utf-8"))
        return cfg["models"]["providers"]["minimax"]
    except Exception:
        return {}


def _minimax_sync(prompt: str, timeout: int) -> str:
    mm = _minimax_cfg()
    if not mm:
        raise RuntimeError("minimax provider not configured")
    body = json.dumps({
        "model": "MiniMax-M3.1-Flash",
        # MiniMax M3.1 是强制 thinking 的模型：思考 token 和正文共用 max_tokens。
        # 8192 时长逐字稿的思考会吃满全部预算（thinking_tokens 8190、正文 0），
        # 结果就是只返回 thinking 块、没有正文，纪要变成空的。
        "max_tokens": MINIMAX_MAX_TOKENS,
        "temperature": 0.2,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        mm["baseUrl"].rstrip("/") + "/v1/messages", data=body,
        headers={"Content-Type": "application/json",
                 "x-api-key": mm["apiKey"],
                 "anthropic-version": "2023-06-01"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode())
    parts = [c.get("text", "") for c in d.get("content", [])
             if c.get("type") == "text"]
    text = ("" .join(parts)).strip()
    if not text:
        # 正文为空说明 token 全被 thinking 吃掉了，交给上层走兜底
        stop = d.get("stop_reason")
        usage = d.get("usage", {})
        think = (usage.get("output_tokens_details") or {}).get("thinking_tokens")
        raise RuntimeError(
            "minimax returned no text (stop_reason=%s, output_tokens=%s, "
            "thinking_tokens=%s)" % (stop, usage.get("output_tokens"), think))
    return text


def _ollama_sync(prompt: str, timeout: int) -> str:
    body = json.dumps({"model": LLM_MODEL, "prompt": prompt, "stream": False,
                       "options": {"temperature": 0.2}}).encode()
    req = urllib.request.Request(OLLAMA, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())["response"].strip()


async def _ask(prompt: str, timeout: int = 300) -> str:
    try:
        return await asyncio.to_thread(_minimax_sync, prompt, timeout)
    except Exception as e:
        logger.bind(tag=TAG).warning(
            "minimax failed (%s), fallback to ollama" % e)
    try:
        text = await asyncio.to_thread(_ollama_sync, prompt, 600)
        if not (text or "").strip():
            raise RuntimeError("ollama returned empty text")
        return text
    except Exception as e:
        logger.bind(tag=TAG).error("summary failed entirely: %s" % e)
        return ""


def _split_chunks(text: str, size: int):
    """按段落边界把长逐字稿切成不超过 size 字符的块。

    逐字稿是「[时间戳] 一句话」一行行拼起来的，按行切能保证
    每块都是完整的一句话集合，不会出现半句话被劈开的情况。
    """
    if len(text) <= size:
        return [text]
    chunks = []
    cur = []
    cur_len = 0
    for line in text.split(NL):
        if not line.strip():
            continue
        # 单行就超了（极少见），也让它单独成块
        if cur_len + len(line) + 1 > size and cur:
            chunks.append(NL.join(cur))
            cur = []
            cur_len = 0
        cur.append(line)
        cur_len += len(line) + 1
    if cur:
        chunks.append(NL.join(cur))
    return chunks


async def _summarize(lines, title="会议"):
    text = _lines_to_text(lines)
    if len(text) <= ONESHOT_MAX_CHARS:
        # 常规会议：整份逐字稿一次性丢给模型，省掉多次往返
        merged = await _ask(
            "下面是一场会议的完整逐字稿（每行前的方括号是时间戳）。"
            "如果行内有「发言人X：」，那是声纹识别出的发言人标签，"
            "表示这句话由谁说出。\n"
            "提取待办事项时，请区分任务提出者与任务执行者："
            "只有明确指派或明确承诺的任务，才填写负责人；"
            "无法确定负责人或截止时间时，填写「未明确」，"
            "不得自行推断姓名、职责和截止时间；"
            "没有形成决议或待办事项时，明确写「无」。"
            "每条待办附上对应的原文时间戳，便于会后核对。\n"
            "请整理成会议纪要，结构为："
            "## 一句话摘要（1-2句）\n"
            "## 讨论要点（分条，保留关键数字和人名）\n"
            "## 结论与决议\n"
            "## 待办事项（表格：负责人/事项/时限；信息不明确就写“未明确”）\n"
            "## 待确认问题"
            "只输出纪要正文，不要复述原文。" + NL + NL + text)
    else:
        # 超长会议：分块并行提炼，再合并
        # 按段落边界切，别把一句话劈成两半
        chunks = _split_chunks(text, CHUNK_CHARS)
        sem = asyncio.Semaphore(PARALLEL_LIMIT)

        async def one(i, c):
            prompt = ("下面是一段会议发言的逐字稿（行内可能有「发言人X：」标签，"
                      "指明是谁说的）。请提取：1) 讨论要点 2) 明确结论 "
                      "3) 待办事项(谁/做什么/何时)。只输出要点，不要复述原文。"
                      + NL + NL + c)
            async with sem:
                return "### 片段 %d" % i + NL + await _ask(prompt)

        parts = await asyncio.gather(
            *[one(i, c) for i, c in enumerate(chunks, 1)])
        merged = await _ask(
            "下面是同一场会议各片段的要点。请合并成一份会议纪要，结构为："
            "## 一句话摘要（1-2句）、## 讨论要点、## 结论与决议、"
            "## 待办事项(表格)、## 待确认问题。"
            "去掉重复，保留关键数字和人名。" + NL + NL + (NL + NL).join(parts))

    os.makedirs(OUT_DIR, exist_ok=True)
    if not (merged or "").strip():
        logger.bind(tag=TAG).error(
            "meeting summary empty, transcript kept without minutes")
        merged = "（摘要生成失败：模型未返回正文，仅保留逐字稿）"
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    path = os.path.join(OUT_DIR, "%s-%s.md" % (stamp, title))
    with io.open(path, "w", encoding="utf-8") as f:
        f.write("# %s" % title + NL + NL)
        f.write("- 时间：%s" % datetime.now().strftime("%Y-%m-%d %H:%M") + NL)
        f.write("- 句数：%d" % len(lines) + NL + NL)
        f.write(merged + NL + NL)
        f.write("---" + NL + NL + "## 附：逐字稿" + NL + NL)
        for line in lines:
            if isinstance(line, dict):
                spk = line.get("spk")
                prefix = _spk_prefix(spk)
                f.write("- [%s] %s%s" % (_fmt_ts(line.get("t", 0)),
                                        prefix, line.get("text", "")) + NL)
            else:
                f.write("- " + (line or "") + NL)
    return path, merged


async def _polish_transcript(lines, audio_path):
    """按静音 + 说话人变化重切录音，重出一份完整逐字稿。

    实时转写是固定 2.5 秒一窗（CHUNK_SECONDS），不看静音边界也不管
    说话人变化，句子会被拦腰截断、一段话里还会混进两个人。结束时
    拿整段录音重切一遍：silero-vad 找静音边界 -> 段内按声纹找说话人
    变化 -> 每个话轮单独识别。

    返回 (新的 lines, 是否成功)。失败时调用方退回老路径。
    """
    try:
        from core.meeting.segment import segment_utterances
        from core.meeting.speaker import read_wav, NAMES
        utts = await asyncio.to_thread(segment_utterances, audio_path)
        if not utts or len(utts) < 4:
            return lines, False
        audio, sr = await asyncio.to_thread(read_wav, audio_path)
        out = []
        for a, b, lab in utts:
            chunk = audio[int(a * sr):int(b * sr)]
            if len(chunk) < int(0.2 * sr):
                continue
            text = fix_terms(await _transcribe_array(chunk, sr))
            if not text or not text.strip():
                continue
            out.append({"t": round(a, 1), "spk": NAMES[int(lab)],
                        "text": text.strip()})
        if len(out) < 4:
            return lines, False
        out = _apply_self_names(out)
        logger.bind(tag=TAG).info(
            "transcript polished: %d chunks -> %d utterances"
            % (len(lines), len(out)))
        return out, True
    except Exception as e:
        logger.bind(tag=TAG).error("transcript polish failed: %s" % e)
        return lines, False


async def finish(conn, lines):
    # 只有「还是这台设备当前会议」且连接没断的会话才能推屏。
    # 设备被强关机后旧会议会在这里出纪要，如果照推，
    # 屏幕上会出现「新会议转写 + 旧会议生成纪要」叠在一起的画面。
    push = _push_allowed(conn)
    if push:
        await _call_tool(conn, "self.meeting.status", {"text": "生成纪要中…"})
    try:
        # 先做说话人区分（有录音才做），再摘要，这样摘要里能带上发言人
        audio_path = getattr(conn, "meeting_audio_path", None)
        if audio_path and lines:
            # 先把逐字稿整理成完整话轮，再摘要，摘要拿到的就是完整句子
            polished, ok = await _polish_transcript(lines, audio_path)
            if ok:
                lines = polished
            else:
                # 兜底：整理不了就退回老办法，只补说话人标签
                try:
                    from core.meeting.speaker import label_lines
                    lines = await asyncio.to_thread(label_lines, lines, audio_path)
                    lines = _apply_self_names(lines)
                except Exception as e:
                    logger.bind(tag=TAG).error("speaker labeling failed: %s" % e)
        path, merged = await _summarize(lines)
        try:
            from core.meeting import kb
            await asyncio.to_thread(kb.index_file, path)
        except Exception:
            pass
        name = os.path.basename(path)
        # 纪要短链 + 二维码：手机扫码就能看
        mid = _register_meeting(name)
        from core.meeting import share_link
        url = share_link.signed_url(_local_base_url(), mid)
        data, size = _qr_payload(url)
        if data and push:
            await _call_tool(conn, "self.meeting.qr",
                             {"data": data, "size": size, "url": url})
        info = _meeting_result_info(conn, lines, merged)
        if info and push:
            await _call_tool(conn, "self.meeting.summary", {"text": info})
        if push:
            await _call_tool(conn, "self.meeting.status", {"text": "纪要已生成 " + name})
        conn.logger.bind(tag=TAG).info("meeting minutes saved: " + path)
        conn.logger.bind(tag=TAG).info("meeting minutes url: " + url)
        # 配置了企微机器人 webhook 的话，顺手把整份纪要推进群（文本 + 文件）
        try:
            from core.meeting.push import push_minutes
            pushed = await asyncio.to_thread(
                push_minutes, name, merged, _first_summary(merged))
            if pushed:
                conn.logger.bind(tag=TAG).info("meeting minutes push: " + pushed)
        except Exception as e:
            conn.logger.bind(tag=TAG).error(
                "meeting minutes push failed: %s" % e)
    except Exception as e:
        conn.logger.bind(tag=TAG).error("meeting minutes failed: %s" % e)
