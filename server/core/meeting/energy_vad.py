# -*- coding: utf-8 -*-
"""自适应能量分段（EnergyVad）：给 silero-vad 兜底。

为什么需要它
------------
silero-vad 在**带噪录音**上会把底噪当成语音，语音概率一直很高，
于是「连续静音 350ms」永远攒不够。

2026-12-16 在真实会议录音 `2026-12-12-172603.wav`（153.7 秒）上实测：
    silero 语音概率：**中位 0.978**，只有 **2.4%** 的帧低于 0.5
    -> silero 眼里整段就没有静音
    -> `speech_segments()` 只返回 **1 段**（整段 153.6 秒）

后果比「实时字幕切不出来」严重得多：
    最终逐字稿走 session.py::_polish_transcript
      -> segment.py::segment_utterances
        -> speech_segments()   # **silero**
    也就是说 **silero 分段坏了 -> 最终纪要就是坏的**，
    而且没有任何补救路径（整段被当成一句话，说话人分离也一起失效）。

反过来，**纯能量也不能替代 silero**：能量边界比 silero 粗，会把话切碎。
2026-12-16 实测（正常录音 `2026-12-15-234135.wav`）：
    silero 段 -> 最终逐字稿 1336 字 / 13 话轮
    纯能量段 -> 最终逐字稿 1291 字 / 10 话轮   <- 反而更少

所以正确形态是 **silero 为主、能量兜底**，由 runtime_settings.energy_vad 控制：
    off      只用 silero（现状，默认）
    assist   silero 为主；silero 的超长段用能量边界再切
    fallback silero 明显失效时整段改用能量分段
    primary  纯能量分段

实测参数（6 段真实会议录音）
----------------------------
    系数 ×4 全对；×2 召回不足（难例 recall 只有 0.10）；×6 误切率飙升（16–39%）
    帧长 20ms；静音判定 >=350ms（与生产 STREAM_SILENCE_MS 一致）
    短于 1.5 秒的碎片并回相邻段（否则会出现「其实。靠兼职A。」这种碎片）
"""
import numpy as np

SR = 16000

# 帧长（秒）
FRAME_SEC = 0.02

# 噪声门限系数：门限 = 噪声底(10分位) * 系数
NOISE_FACTOR = 4.0

# 绝对能量下限：低于这个一定是安静（防止全静音录音把门限降到 0）
ABS_FLOOR = 3e-4

# 判定「一句话说完」需要的连续静音（毫秒）
DEFAULT_SILENCE_MS = 350

# 语音段前后各补多少毫秒（跟 segment.PAD_MS 一致）
PAD_MS = 150

# 短于这个间隔的静音不算停顿（两段合并）
MERGE_GAP = 0.3

# 碎片并回阈值（秒）
DEFAULT_MIN_PIECE = 1.5


def frame_rms(data):
    """-> 逐 20ms 帧的 RMS（float32 数组）。"""
    step = int(FRAME_SEC * SR)
    n = len(data) // step
    if n <= 0:
        return np.zeros(0, dtype=np.float32)
    fr = data[:n * step].reshape(n, step)
    return np.sqrt((fr.astype(np.float64) ** 2).mean(axis=1) + 1e-12).astype(
        np.float32)


def noise_threshold(rms, factor=NOISE_FACTOR):
    """自适应噪声门限：噪声底(10分位) * 系数，且不低于绝对下限。"""
    if len(rms) == 0:
        return ABS_FLOOR
    noise = float(np.percentile(rms, 10))
    return max(noise * factor, ABS_FLOOR)


def has_contrast(rms, min_ratio=1.5):
    """这段录音有没有「说话 / 不说话」的能量反差。

    没有反差（一屋子恒定噪声、或从头到尾不停嘴）时，10 分位会落在
    语音电平上 -> 门限高过语音 -> **一段都切不出来**（甚至把整段当成静音）。
    这种情况干脆别用能量通道。

    判据：p90 / p10 的比值。真实会议录音这个比值都在 10 以上。
    """
    if len(rms) == 0:
        return False
    p10 = float(np.percentile(rms, 10))
    p90 = float(np.percentile(rms, 90))
    if p10 <= 0:
        return p90 > 0
    return (p90 / p10) >= min_ratio


def silence_mask(data, factor=NOISE_FACTOR):
    """-> (逐帧是否静音, 门限)。"""
    rms = frame_rms(data)
    thr = noise_threshold(rms, factor)
    return rms <= thr, thr


def energy_speech_segments(audio, sr=SR, silence_ms=DEFAULT_SILENCE_MS,
                            factor=NOISE_FACTOR, pad_ms=PAD_MS):
    """用自适应能量提取语音段 -> [(起秒, 止秒), ...]。

    与 segment.speech_segments() 同签名同语义，可以直接换着调。
    """
    if audio is None or len(audio) == 0:
        return []
    data = np.asarray(audio, dtype=np.float32).reshape(-1)
    total = len(data) / float(sr)
    rms = frame_rms(data)
    if not has_contrast(rms):
        return []
    mask, _ = silence_mask(data, factor)
    n = len(mask)
    if n == 0:
        return []

    min_sil = max(1, int(round((silence_ms / 1000.0) / FRAME_SEC)))

    segs = []
    i = 0
    while i < n:
        if mask[i]:
            i += 1
            continue
        # j 从语音末尾往后找：遇到静音就看这段静音够不够长
        j = i
        while j < n:
            if mask[j]:
                k = j
                while k < n and mask[k]:
                    k += 1
                # 静音够长（或一直到文件尾）-> 语音结束于 j
                if (k - j) >= min_sil or k >= n:
                    break
                # 短停顿 -> 继续
                j = k
            else:
                j += 1
        segs.append([i * FRAME_SEC, min(j, n) * FRAME_SEC])
        i = max(j, i + 1)

    # 前后补 pad + 合并重叠
    pad = pad_ms / 1000.0
    out = []
    for a, b in segs:
        a = max(0.0, a - pad)
        b = min(total, b + pad)
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def merge_short_segments(segs, min_len=DEFAULT_MIN_PIECE):
    """把短于 min_len 的段并进更长的邻居（消除碎片）。

    纯能量分段会切出 0.2 秒级的碎片，FunASR 对这种碎片只能吐出
    「其实。」「靠兼职A。」这种乱码碎片，会拉低最终逐字稿的可读性。
    """
    if not segs:
        return []
    segs = [list(s) for s in segs]
    changed = True
    while changed and len(segs) > 1:
        changed = False
        for i, s in enumerate(segs):
            if (s[1] - s[0]) >= min_len:
                continue
            left = segs[i - 1] if i > 0 else None
            right = segs[i + 1] if i + 1 < len(segs) else None
            if left is None and right is None:
                break
            if right is None or (left is not None
                                 and (left[1] - left[0]) >= (right[1] - right[0])):
                left[1] = max(left[1], s[1])
                del segs[i]
            else:
                right[0] = min(right[0], s[0])
                del segs[i]
            changed = True
            break
    return [(a, b) for a, b in segs]


def split_long_segments(segs, max_len, audio, sr, silence_ms=DEFAULT_SILENCE_MS,
                        factor=NOISE_FACTOR, min_piece=DEFAULT_MIN_PIECE):
    """把超过 max_len 的段，用能量静音边界在段内再切。

    silero 失效时长段里往往藏着真静音；用能量边界把它切开，
    声纹窗口就不会落在噪声上，FunASR 也不会在噪声上出幻觉。
    """
    if not segs:
        return []
    data = np.asarray(audio, dtype=np.float32).reshape(-1)
    mask, _ = silence_mask(data, factor)
    n = len(mask)
    if n == 0:
        return list(segs)
    min_sil = max(1, int(round((silence_ms / 1000.0) / FRAME_SEC)))

    out = []
    for a, b in segs:
        if (b - a) <= max_len:
            out.append([a, b])
            continue
        i0 = int(a / FRAME_SEC)
        i1 = min(n, int(b / FRAME_SEC))
        cuts = []
        k = i0
        while k < i1:
            if mask[k]:
                e = k
                while e < i1 and mask[e]:
                    e += 1
                if (e - k) >= min_sil and e < i1:
                    cuts.append((k * FRAME_SEC, e * FRAME_SEC))
                k = e
            else:
                k += 1
        pts = [a]
        for (s, e) in cuts:
            m = (s + e) / 2.0
            if m - pts[-1] >= min_piece and b - m >= min_piece:
                pts.append(m)
        pts.append(b)
        for q in range(len(pts) - 1):
            out.append([pts[q], pts[q + 1]])
    return [(a, b) for a, b in out]


class EnergyVad:
    """流式自适应能量静音检测（给**实时**切句兜底用）。

    用法跟 `segment.StreamVad` 一样：喂音频，返回可切开的采样点位置
    （绝对位置），0 = 还没说完。

    跟 silero 的关键区别：**门限是自适应的**。噪声底用最近一段音频的
    10 分位估计，环境底噪抬高时门限跟着抬，不会把底噪当成语音。

    2026-12-16 实测：流式版（噪声窗口 30s、系数 ×4）的边界质量略逊于离线版
    （误切 32 vs 0），但召回补足了 silero 在带噪环境下的失效
    （难例 recall 0.01 -> 0.82）。作为**兜底**通道有价值，作为**主**通道不够好。
    """

    FRAME = int(FRAME_SEC * SR)

    def __init__(self, silence_ms=DEFAULT_SILENCE_MS, factor=NOISE_FACTOR,
                 window_sec=30.0):
        self.min_silence = int(silence_ms * 16)   # 采样点
        self.factor = factor
        self.window_samples = int(window_sec * SR)
        self._hist = np.zeros(0, dtype=np.float32)
        self.total = 0
        self.voice_end = 0
        self.silent = 0
        self.reported = False
        self.prob = 0.0
        self._tail = np.zeros(0, dtype=np.float32)

    def _noise_floor(self):
        if len(self._hist) == 0:
            return 0.0
        max_frames = max(1, int(self.window_samples / self.FRAME))
        h = self._hist[-max_frames:]
        if len(h) == 0:
            return 0.0
        return float(np.percentile(h, 10))

    def _threshold(self):
        """自适应门限 = 噪声底 × 系数；看不出反差时退回绝对下限。

        为什么要有「反差」这一关（2026-12-16 实测踩到的坑）：
        会议一开始就讲话时历史里全是语音帧，p10 = 语音电平 ->
        门限被抬到语音之上 -> 之后每一帧都判成静音 ->
        **切句一次都不触发**（这正是 silero 在带噪录音上的同款故障）。

        所以：历史里还没有「声 / 静」反差（p90/p10 < 1.5）时，
        退回 ABS_FLOOR —— 宁可当它一直在说话，也不要把整段判成静音。

        不要用「门限不超过最近峰值的三分之一」来兜这个底：
        难例 172603 上 p10×4 = 0.00897 而 max/3 = 0.00691，
        门限被压低后底噪全被判成语音，切句从 99 刀掉到 8 刀。
        """
        if not has_contrast(self._hist[-int(self.window_samples / self.FRAME):]
                            if len(self._hist) else self._hist):
            return ABS_FLOOR
        return max(self._noise_floor() * self.factor, ABS_FLOOR)

    def feed(self, x):
        """喂一段 float32 音频。

        返回可切开的采样点位置（绝对位置，采样点），0 = 还没说完。
        """
        x = np.asarray(x, dtype=np.float32).reshape(-1)
        if len(x) == 0:
            return 0
        tail_prev = len(self._tail)
        buf = np.concatenate([self._tail, x]) if tail_prev else x
        base = self.total - tail_prev

        cut = 0
        i = 0
        while i + self.FRAME <= len(buf):
            chunk = buf[i:i + self.FRAME]
            i += self.FRAME
            rms = float(np.sqrt(np.mean(chunk.astype(np.float64) ** 2) + 1e-12))
            self._hist = np.append(self._hist, rms)
            if len(self._hist) > 4096:
                self._hist = self._hist[-4096:]

            if rms > self._threshold():
                self.prob = 1.0
                self.voice_end = base + i
                self.silent = 0
                self.reported = False
            else:
                self.prob = 0.0
                self.silent += self.FRAME
                if (self.silent >= self.min_silence and self.voice_end > 0
                        and not self.reported):
                    cut = self.voice_end
                    self.reported = True

        self._tail = buf[i:]
        self.total += len(x)
        return cut

    def reset(self):
        self._hist = np.zeros(0, dtype=np.float32)
        self._tail = np.zeros(0, dtype=np.float32)
        self.total = 0
        self.voice_end = 0
        self.silent = 0
        self.reported = False
        self.prob = 0.0
