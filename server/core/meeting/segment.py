"""把会议音频切成「一个人、一段完整话」。

为什么要单独切：会议模式的 ASR 是固定 2.5 秒一窗（session.py 的
CHUNK_SECONDS），既不看静音边界也不管说话人变化。实测 52 分钟访谈
里 95.8% 的固定切点落在连续语音中间，于是句子被拦腰截断、
一段里混进两个人。

这里的做法：
  1. silero-vad 找静音边界 -> 语音段
  2. 每个语音段内切 2 秒小窗，ERes2Net v2 抽声纹 -> 全局聚类
  3. 段内标签一变就切一刀 -> 话轮（utterance）
  4. 同一说话人相邻话轮在短间隔内合并

产出的每个话轮都是「一个人、一段连续的话」，逐字稿按它写就完整。
"""

import os

import numpy as np

from core.meeting.speaker import embed_segments, cluster, read_wav

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
VAD_MODEL_PATH = os.path.join(REPO_ROOT, "models", "snakers4_silero-vad",
                              "src", "silero_vad", "data", "silero_vad.onnx")

STREAM_SILENCE_MS = 350   # 实时切句：静音多久算一句话说完
STREAM_MAX_UTT = 30.0     # 实时切句：单句最长秒数，防止一直说不完卡住

SILENCE_MS = 350      # 静音超过这么久算一句话结束
PAD_MS = 150          # 语音段前后各补这么多毫秒
MAX_UTT = 30.0        # 单个话轮最长秒数（超了就在同一说话人内部再切）
MERGE_GAP = 0.8       # 同一说话人相邻话轮间隔小于这么久就合并
MIN_PIECE = 1.5       # 比这还短的片段算边界残片，并进前一段
WIN = 2.0             # 段内细分窗口长度
HOP = 0.75            # 段内细分窗口步长

_VAD_MODEL = None
_STREAM_VAD = None


def _load_vad():
    """加载 silero-vad，进程内缓存。"""
    global _VAD_MODEL
    if _VAD_MODEL is None:
        from silero_vad import load_silero_vad
        _VAD_MODEL = load_silero_vad(onnx=True)
    return _VAD_MODEL


def speech_segments(audio, sr):
    """VAD 语音段 -> [(起, 止), ...]（秒）。"""
    from silero_vad import get_speech_timestamps
    model = _load_vad()
    ts = get_speech_timestamps(
        audio, model, sampling_rate=sr,
        min_silence_duration_ms=SILENCE_MS,
        speech_pad_ms=PAD_MS, return_seconds=True)
    segs = []
    for it in ts:
        if isinstance(it, dict):
            segs.append((float(it["start"]), float(it["end"])))
        else:
            segs.append((float(it[0]), float(it[1])))
    return segs


def _sub_windows(segs):
    """语音段 -> 细分窗口 [(起, 止, 父段), ...]。"""
    out = []
    for a, b in segs:
        dur = b - a
        if dur <= WIN + 0.1:
            out.append((a, b, None))
            continue
        t = a
        while t + WIN <= b + 1e-6:
            out.append((t, t + WIN, (a, b)))
            t += HOP
        # 尾巴补一个贴着段尾的窗口，不然段尾那几个字会被漏掉
        if out[-1][1] < b - 0.05:
            out.append((max(a, b - WIN), b, (a, b)))
    return out


def _pieces(sub, labs):
    """细分窗口 + 标签 -> 话轮片段 [(起, 止, 簇号), ...]。

    关键：同一个语音段内，标签一变就切一刀。段首尾的片段
    延伸到语音段边界，别把字切掉。
    """
    pieces = []
    i = 0
    while i < len(sub):
        par = sub[i][2]
        j = i
        while j < len(sub) and sub[j][2] == par:
            j += 1
        if par is None:
            pieces.append((sub[i][0], sub[j - 1][1], labs[i]))
        else:
            k = i
            run_start = i
            while k < j:
                lab = labs[k]
                m = k
                while m < j and labs[m] == lab:
                    m += 1
                a0 = sub[run_start][0]
                b0 = sub[m - 1][1]
                if k == i:
                    a0 = par[0]
                if m == j:
                    b0 = par[1]
                else:
                    # 下一段从下一个窗口的起点开始，两段才不重叠
                    # （细分窗口本身是交叠的，直接用窗口尾会重叠一秒多）
                    b0 = sub[m][0]
                pieces.append((a0, b0, lab))
                run_start = m
                k = m
        i = j
    return pieces


def _cap(pieces, max_utt):
    """过长的片段在内部再切（只在同一说话人内部切）。"""
    out = []
    for a, b, lab in pieces:
        dur = b - a
        if dur <= max_utt:
            out.append((a, b, lab))
            continue
        n = int(np.ceil(dur / max_utt))
        step = dur / n
        for q in range(n):
            out.append((a + q * step, a + (q + 1) * step, lab))
    return out


def _absorb_short(pieces, min_len):
    """把边界残片并进前一段。

    说话人切换点上的那个窗口常常横跨两个人（前半句是 A 的、
    后半句是 B 的），标签只能二选一，于是会留下一小段几秒的碎片。
    这种碎片并进前一段即可，它本身也没有独立语义。
    """
    out = []
    for p in pieces:
        if out and (p[1] - p[0]) < min_len and p[2] >= 0:
            out[-1] = (out[-1][0], p[1], out[-1][2])
        else:
            out.append(p)
    return out


# 能量通道的默认参数（跟 energy_vad 模块里的同名常量保持一致）
DEFAULT_ENERGY_FACTOR = 4.0
DEFAULT_ENERGY_SILENCE_MS = 350


def _silero_segments(audio, sr):
    return speech_segments(audio, sr)


def default_segment_fn():
    """按运行配置返回「离线分段函数」。

    返回值是一个 `(audio, sr) -> [(起秒, 止秒), ...]` 的函数，
    喂给 `segment_utterances(seg_fn=...)`。

    策略由 runtime_settings.energy_vad 决定（Web /settings 页面可改，
    改了立刻生效，不用重启服务）：

        off      只用 silero（现状）
        assist   silero 为主；silero 的超长段用能量边界再切
        fallback silero 明显失效时整段改用能量分段
        primary  纯能量分段

    为什么需要能量兜底（2026-12-16 实测）：
    silero 在带噪录音上把底噪当成语音，难例 `2026-12-12-172603.wav`
    只切出 2 刀 / 153 秒，silero 段覆盖 100%，把 62 秒的静音也当成语音 ——
    声纹窗口落在噪声上，说话人标签乱跳。
    详见 core/meeting/energy_vad.py 的模块说明。
    """
    try:
        from core.meeting import runtime_settings as rs
        mode = (rs.get("energy_vad") or "off")
    except Exception:
        mode = "off"

    if mode == "off":
        return _silero_segments

    try:
        from core.meeting import energy_vad as ev
    except Exception:
        return _silero_segments

    factor = rs.get_float("energy_factor")
    silence_ms = rs.get_int("energy_silence_ms")
    split_max = rs.get_float("energy_split_max")
    min_piece = rs.get_float("energy_min_piece")

    if mode == "primary":
        def fn(audio, sr):
            segs = ev.energy_speech_segments(audio, sr, silence_ms=silence_ms,
                                              factor=factor)
            return ev.merge_short_segments(segs, min_piece)
        return fn

    if mode == "assist":
        def fn(audio, sr):
            segs = speech_segments(audio, sr)
            out = ev.split_long_segments(segs, split_max, audio, sr,
                                         silence_ms=silence_ms, factor=factor,
                                         min_piece=min_piece)
            return ev.merge_short_segments(out, min_piece)
        return fn

    if mode == "fallback":
        def fn(audio, sr):
            segs = speech_segments(audio, sr)
            if _silero_failed(segs, len(audio) / float(sr)):
                out = ev.energy_speech_segments(audio, sr,
                                                silence_ms=silence_ms,
                                                factor=factor)
                return ev.merge_short_segments(out, min_piece)
            return segs
        return fn

    return _silero_segments


def _silero_failed(segs, duration):
    """判断 silero 的分段是不是明显失效。

    判据：**段数相对音频时长明显偏少**。
    真实会议里一分钟至少有两三个话轮；silero 失效时长段会把整段录音
    当成一段（难例 153 秒只出 2 刀），段数会低一个数量级。

    只用「段数」，不用「覆盖率」：覆盖率高的录音（整段连续讲话）
    恰恰是能量通道切不准的那种，此时不该切换。
    """
    if not segs:
        return True
    minutes = max(1.0, duration / 60.0)
    need = max(2, int(minutes * 2))
    return len(segs) < need


def segment_utterances(audio_path, max_speakers=4, seg_fn=None):
    """音频 -> 话轮列表 [(起秒, 止秒, 簇号), ...]。

    seg_fn: 可选的语音段提取函数，默认按 runtime_settings 决定
    （default_segment_fn()）。传别的实现可以换掉第一步（静音边界）来源，
    后面的声纹/聚类/话轮合并逻辑完全不变。

    失败时返回空列表，调用方照常用原来的逐字稿。
    """
    if not audio_path or not os.path.isfile(audio_path):
        return []
    try:
        audio, sr = read_wav(audio_path)
        segs = (seg_fn or default_segment_fn())(audio, sr)
        if not segs:
            return []
        sub = _sub_windows(segs)
        embs, kept = embed_segments(audio, sr, [(a, b) for a, b, _ in sub])
        if len(embs) < 4:
            return []
        labels = cluster(embs, max_speakers=max_speakers)
        kept_set = set(kept)
        labs = []
        li = 0
        for a, b, _ in sub:
            if (a, b) in kept_set:
                labs.append(int(labels[li]))
                li += 1
            else:
                labs.append(-1)
        pieces = _pieces(sub, labs)
        pieces = _absorb_short(pieces, MIN_PIECE)
        pieces = _cap(pieces, MAX_UTT)
        # 同一说话人、相邻、间隔短 -> 合并成一个话轮
        utts = []
        for a, b, lab in pieces:
            if lab < 0:
                continue
            if (utts and utts[-1][2] == lab
                    and a - utts[-1][1] <= MERGE_GAP
                    and b - utts[-1][0] <= MAX_UTT):
                utts[-1] = (utts[-1][0], b, lab)
            else:
                utts.append((a, b, lab))
        return utts
    except Exception:
        return []


class StreamVad:
    """流式静音检测：判断一句话是不是说完了。

    实时字幕之前是固定 2.5 秒切一段（session.py 的 CHUNK_SECONDS），
    句子被拦腰截断。改成「一直攒着，检测到静音才算一句」，
    屏幕上出来的才是整句。
    """

    FRAME = 512

    def __init__(self, threshold=0.5, threshold_low=0.2,
                 silence_ms=STREAM_SILENCE_MS):
        import onnxruntime
        opts = onnxruntime.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        self.session = onnxruntime.InferenceSession(
            VAD_MODEL_PATH, providers=["CPUExecutionProvider"],
            sess_options=opts)
        self.threshold = threshold
        self.threshold_low = threshold_low
        self.min_silence = int(silence_ms * 16)   # 采样点
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.context = np.zeros((1, 64), dtype=np.float32)
        self.tail = np.zeros(0, dtype=np.float32)
        self.total = 0       # 累计喂进来的采样点数
        self.voice_end = 0   # 最后一次判定为语音的采样点位置
        self.silent = 0      # 连续静音（p <= threshold_low）的采样点数
        self.pause = 0       # 连续「概率低于 threshold」的采样点数（用来判停顿）
        self.voice = False
        self.reported = False
        self.prob = 0.0          # 最近一帧的语音概率（判断缓冲区里有没有人说话）

    def feed(self, x):
        """喂一段 float32 音频。返回可切开的采样点位置（绝对位置），0 = 还没说完。"""
        x = np.asarray(x, dtype=np.float32).reshape(-1)
        tail_prev = len(self.tail)
        buf = np.concatenate([self.tail, x]) if tail_prev else x
        base = self.total - tail_prev
        i = 0
        cut = 0
        while i + self.FRAME <= len(buf):
            chunk = buf[i:i + self.FRAME]
            i += self.FRAME
            ai = np.concatenate([self.context, chunk.reshape(1, -1)],
                                axis=1).astype(np.float32)
            out, state = self.session.run(None, {
                "input": ai, "state": self.state,
                "sr": np.array(16000, dtype=np.int64)})
            self.state = state
            self.context = ai[:, -64:]
            p = float(out.item())
            self.prob = p
            if p >= self.threshold:
                self.voice = True
            elif p <= self.threshold_low:
                self.voice = False
            # 「这一段有没有人在说话」用**原始概率**判断，不用迟滞后的 voice。
            #
            # 迟滞（0.5 升 / 0.2 降）在连续讲话时会把 voice 一直挂在 True：
            # 现场 24 分钟会议实测，prob 中位 0.99、只有 12% 的帧低于 0.2，
            # 于是 voice_end 一直在推进、silent 永远攒不够 350ms
            # -> **一次切句都没触发**，332 块字幕全是 5 秒硬切出来的，
            # 屏幕永远落后说话人 5 秒。
            if p >= self.threshold:
                self.voice_end = base + i
                self.silent = 0
                self.pause = 0
                self.reported = False
            else:
                self.silent += self.FRAME
                self.pause += self.FRAME
                if (self.pause >= self.min_silence and self.voice_end > 0
                        and not self.reported):
                    cut = self.voice_end
                    self.reported = True
        self.tail = buf[i:]
        self.total += len(x)
        return cut


class FallbackVad:
    """实时切句：silero 为主，**能量通道兜底**。

    为什么需要它（2026-12-16 实测，6 段真实会议录音，忠实复刻生产分块逻辑）
    ----------------------------------------------------------------------
    silero 在带噪录音上**切不出句子**：难例 `2026-12-12-172603.wav`（153 秒）
    的 15 个块里 **12 个是 12 秒硬切**（80%），字幕每 12 秒才蹦一次。
    原因：silero 把底噪当成语音（语音概率中位 0.978），
    「连续 350ms 静音」永远攒不够。

    但也不能直接换成能量：正常录音上它会切得太碎
    （中位块长 3-4 秒 -> 1-2 秒）。所以只在 **silero 连续 idle_sec 秒
    没给出切点** 时才让能量接管 —— silero 正常时一帧都用不到能量。

    对外接口跟 StreamVad 一致：feed(x) -> 切点采样位置，外加 voice_end / prob。
    """

    def __init__(self, idle_sec=4.0, silence_ms=None,
                 energy_silence_ms=None, factor=None):
        from core.meeting.energy_vad import EnergyVad
        self.silero = StreamVad(
            silence_ms=STREAM_SILENCE_MS if silence_ms is None else silence_ms)
        self.energy = EnergyVad(
            silence_ms=(DEFAULT_ENERGY_SILENCE_MS if energy_silence_ms is None
                        else energy_silence_ms),
            factor=(DEFAULT_ENERGY_FACTOR if factor is None else factor))
        self.idle_sec = float(idle_sec)
        self.voice_end = 0
        self.prob = 0.0
        self._since_cut = 0
        self.energy_cuts = 0      # 诊断用：能量通道接管了几次

    def feed(self, x):
        cs = self.silero.feed(x)
        ce = self.energy.feed(x)
        self.voice_end = max(int(getattr(self.silero, "voice_end", 0) or 0),
                             int(getattr(self.energy, "voice_end", 0) or 0))
        self.prob = max(float(getattr(self.silero, "prob", 0.0) or 0.0),
                        float(getattr(self.energy, "prob", 0.0) or 0.0))
        self._since_cut += len(x)
        cut = 0
        if cs:
            cut = cs
        elif ce and self._since_cut >= self.idle_sec * 16000:
            cut = ce
            self.energy_cuts += 1
        if cut:
            self._since_cut = 0
        return cut

    def reset(self):
        self.silero = StreamVad()
        self.energy_cuts = 0
        self._since_cut = 0


def make_stream_vad():
    """按运行配置建流式 VAD（real-time 切句用）。

    配置项 runtime_settings.energy_vad：
        off / assist / primary -> 用原来的 StreamVad（silero）
        fallback               -> FallbackVad（silero 为主 + 能量兜底）

    注意：离线分段用的是另一个函数（default_segment_fn），两者互不影响。
    """
    try:
        from core.meeting import runtime_settings as rs
        silence_ms = rs.get_int("silence_ms")
        if (rs.get("energy_vad") or "off") == "fallback":
            return FallbackVad(
                idle_sec=rs.get_float("energy_fallback_sec"),
                silence_ms=silence_ms,
                energy_silence_ms=rs.get_int("energy_silence_ms"),
                factor=rs.get_float("energy_factor"))
        return StreamVad(silence_ms=silence_ms)
    except Exception:
        pass
    return StreamVad()


def get_stream_vad():
    """全局复用的流式 VAD（onnx 会话创建不便宜，别每句建一个）。"""
    global _STREAM_VAD
    if _STREAM_VAD is None:
        _STREAM_VAD = StreamVad()
    return _STREAM_VAD
