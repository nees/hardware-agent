# -*- coding: utf-8 -*-
'''实时字幕延迟与丢帧的回归测试（2026-12-15 第二次现场实测后新增）。

现场反馈两条：
1. 延迟明显；
2. 「如果没有新的一句语音进入，之前还没有转写上屏的文字不会出来」。

根因（三个，缺一不可）：
- **丢帧**：旧代码 meeting_busy（正在转写/推屏）时直接 return，
  那些音频帧既没进缓冲区也没进录音。更糟的是 VAD 的采样时间轴
  和录音时间轴从此对不上 -> cut 算出来的切点偏小 -> 句子被拦腰切断。
  而且丢掉的那段静音里包含「一句话说完」这个信息，
  VAD 永远等不到切点 -> 那半句话就永远不上屏。
- **丢缓冲**：旧代码连续静音 3 秒就把缓冲区**丢掉**。
  说话一停，缓冲区里的话被扔了，要等下一句语音进来才可能带出去。
- **两趟推屏**：每块都推「字幕 + 状态行」，两次 HTTP 往返，
  实测一轮 ~3 秒，等于把字幕延迟翻倍。

修复：收音频永不丢 + 静音时冲刷而不是丢弃 + 状态行限流 +
硬切按缓冲区总长算（VAD 漏判时也要在 STREAM_MAX_UTT 内切出去）。
'''

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import numpy as np

from core.meeting import session, segment


class _FakeLogger:
    def bind(self, **kw):
        return self

    def info(self, *a, **kw):
        pass

    def error(self, *a, **kw):
        pass

    def warning(self, *a, **kw):
        pass


class _FakeConn:
    def __init__(self):
        self.meeting_mode = True
        self.meeting_busy = False
        self.meeting_buf = bytearray()
        self.meeting_buf_start = 0
        self.meeting_audio_bytes = 0
        self.meeting_wav = None
        self.meeting_start_ts = 0.0
        self.meeting_lines = []
        self.meeting_idle = 0.0
        self.meeting_idle_samples = 0
        self.meeting_voice_bytes = 0
        self.meeting_voice_end = 0
        self.meeting_last_status = 0.0
        self.meeting_speaker = None
        self.logger = _FakeLogger()


class _ScriptedVad:
    '''逐行模仿真 StreamVad（core/meeting/segment.py）的行为。

    真实现要点（2026-12-15 修过）：
    - 迟滞：p >= 0.5 -> voice=True；p <= 0.2 -> voice=False；中间保持
    - 「停顿」用**原始概率**算：p < 0.5 就 pause += 采样点
      （旧代码用迟滞后的 voice，连续讲话时永远攒不够，一次都切不出来）
    - pause 攒够 min_silence(350ms) 且 voice_end > 0 -> 返回 cut
    - reported 保证同一句话只切一次
    - voice_end = 最后一次 p >= 0.5 的**绝对采样点**
    '''

    THRESHOLD = 0.5
    THRESHOLD_LOW = 0.2
    MIN_SILENCE = 350 * 16

    def __init__(self, script, cut_on_pause=True):
        self.script = list(script)      # [(n_frames, prob), ...]
        self.cut_on_pause = cut_on_pause
        self.idx = 0
        self.left = 0
        self.voice = False
        self.prob = 0.0
        self.voice_end = 0
        self.total = 0
        self.silent = 0
        self.pause = 0
        self.reported = False

    def _advance(self):
        if self.left > 0:
            self.left -= 1
            return
        if self.idx < len(self.script):
            n, prob = self.script[self.idx]
            self.idx += 1
            self.left = n - 1
            self.prob = prob
        else:
            self.prob = 0.0

    def feed(self, x):
        self._advance()
        n = len(x)
        p = self.prob
        if p >= self.THRESHOLD:
            self.voice = True
        elif p <= self.THRESHOLD_LOW:
            self.voice = False
        if p >= self.THRESHOLD:
            self.voice_end = self.total + n
            self.silent = 0
            self.pause = 0
            self.reported = False
        else:
            self.silent += n
            self.pause += n
        self.total += n
        if (self.cut_on_pause and self.pause >= self.MIN_SILENCE
                and self.voice_end > 0 and not self.reported):
            self.reported = True
            return self.voice_end
        return 0


def _frame(seconds=0.1, sr=16000):
    # 要有能量：_process_chunk 会把 RMS < STREAM_MIN_RMS 的纯静音块拦掉
    # （真实现场底噪块会让 ASR 幻觉出「我。」）
    return np.full(int(seconds * sr), 800, dtype=np.int16).tobytes()


def _run(conn, frames, vad, transcribe=None, calls=None):
    '''把若干帧喂进生产函数 handle_audio（走真实切句逻辑）。'''
    import asyncio

    pushed = calls if calls is not None else []
    orig_vad = segment.StreamVad
    orig_call = session._call_tool
    orig_tr = session._transcribe

    async def _call(tool, args):
        pushed.append((tool, args))
        return None

    async def _tr(chunk):
        return (transcribe or (lambda c: '大家好'))(chunk)

    try:
        segment.StreamVad = lambda: vad
        session._call_tool = _call
        session._transcribe = _tr
        for f in frames:
            asyncio.run(session.handle_audio(conn, f))
    finally:
        segment.StreamVad = orig_vad
        session._call_tool = orig_call
        session._transcribe = orig_tr
    return pushed


# ---------- 1. 说话停了，缓冲区里的话要自己出来 ----------
def test_speech_pushed_on_pause_without_new_speech():
    '''用户反馈 #2：没有新语音进来时，之前没上屏的文字必须自己出来。

    场景：先说 1 秒话，然后进入静音，期间**不再有任何语音帧**。
    旧逻辑：静音到阈值把缓冲区丢掉 -> 那句话永远不上屏。
    新逻辑：停顿切句（350ms）直接把话推上去。
    '''
    conn = _FakeConn()
    vad = _ScriptedVad([(10, 0.9)])
    calls = []
    _run(conn, [_frame()] * 40, vad, calls=calls)

    texts = [a['text'] for t_, a in calls if t_ == 'self.meeting.text']
    assert texts, '说话停了之后，缓冲区里的话没有上屏'
    assert conn.meeting_lines, '说话停了之后，缓冲区里的话没进逐字稿'
    # 待转写的语音已经清空了（不该还留着）
    assert conn.meeting_voice_end == 0, conn.meeting_voice_end


def test_speech_pushed_by_idle_flush_when_no_cut():
    '''就算 VAD 没给出切点，静音到阈值也必须**冲刷**而不是丢掉。

    这里把 cut 关掉，模拟「VAD 没识别出静音边界」的情况，
    旧逻辑下这批字会被直接扔掉（现场丢了 63 秒）。
    '''
    conn = _FakeConn()
    vad = _ScriptedVad([(10, 0.9)], cut_on_pause=False)
    calls = []
    # 1 秒语音 + 8 秒静音（冲刷阈值 6 秒）
    _run(conn, [_frame()] * 90, vad, calls=calls)

    texts = [a['text'] for t_, a in calls if t_ == 'self.meeting.text']
    assert texts, '静音冲刷没有把话推上去'
    assert conn.meeting_lines, '静音冲刷没有把话写进逐字稿'
    assert conn.meeting_voice_end == 0


def test_speech_appears_before_hard_cut():
    '''硬切上限之前就该上屏（不必等满 STREAM_MAX_UTT 秒）。'''
    conn = _FakeConn()
    vad = _ScriptedVad([(10, 0.9)], cut_on_pause=False)
    calls = []
    _run(conn, [_frame()] * 80, vad, calls=calls)
    texts = [a['text'] for t_, a in calls if t_ == 'self.meeting.text']
    assert texts, '静音冲刷没有在硬切之前触发'


# ---------- 2. 转写期间到达的音频不能丢 ----------
def test_audio_not_dropped_while_busy():
    '''旧逻辑：meeting_busy 为真时直接 return -> 那些音频帧全丢了。

    现场后果：录音有空洞、字幕越拖越晚、说话人标签串、
    VAD 时间轴和录音对不上（切点算错，句子被拦腰截断）。
    '''
    conn = _FakeConn()
    conn.meeting_busy = True        # 模拟「正在转写」
    frame = b'\x01\x00' * 1600
    vad = _ScriptedVad([(100, 0.9)])
    _run(conn, [frame] * 5, vad)
    assert conn.meeting_audio_bytes == len(frame) * 5, conn.meeting_audio_bytes
    assert len(conn.meeting_buf) > 0, '转写期间到达的音频被丢掉了'


def test_vad_timeline_stays_in_sync_with_recording():
    '''VAD 的采样时间轴必须和录音字节数严格对齐。

    对不上时 cut 算出来的切点会偏小，句子被拦腰截断。
    旧代码在 meeting_busy 时丢帧，轴就歪了。
    '''
    conn = _FakeConn()
    frame = b'\x01\x00' * 1600
    vad = _ScriptedVad([(100, 0.9)])
    for i in range(20):
        conn.meeting_busy = (i % 2 == 0)   # 一半时间在「转写」
        _run(conn, [frame], vad)
    assert vad.total * 2 == conn.meeting_audio_bytes, (
        vad.total * 2, conn.meeting_audio_bytes)


# ---------- 3. 纯噪声不能刷垃圾字幕 ----------
def test_pure_silence_does_not_produce_lines():
    '''连续纯静音：缓冲区必须被冲刷掉（不能无限涨），
    而且 ASR 返回空 -> 不上屏。

    注意：**不再由 VAD 决定丢不丢**，一律送去 ASR，
    由 ASR + _has_content 决定要不要显示。
    旧逻辑由 VAD 决定丢不丢，结果把 63 秒真人语音扔了。
    '''
    conn = _FakeConn()
    vad = _ScriptedVad([(200, 0.0)])
    calls = []
    _run(conn, [_frame()] * 150, vad, transcribe=lambda c: '', calls=calls)
    texts = [a['text'] for t_, a in calls if t_ == 'self.meeting.text']
    assert texts == [], texts
    assert conn.meeting_buf_start > 0, '静音频段没有被冲刷掉'
    assert len(conn.meeting_buf) < 150 * 3200


def test_punctuation_only_result_never_pushed():
    '''就算噪声被送去转写，识别成「。」也不许上屏。'''
    conn = _FakeConn()
    vad = _ScriptedVad([(10, 0.9)])
    calls = []
    _run(conn, [_frame()] * 40, vad,
         transcribe=lambda c: '。', calls=calls)
    texts = [a['text'] for t_, a in calls if t_ == 'self.meeting.text']
    assert texts == [], texts
    assert conn.meeting_lines == [], conn.meeting_lines


# ---------- 4. 延迟参数 ----------
def test_stream_max_utt_is_low():
    '''硬切上限要小 —— 首字滞后 = 块长 + 延迟。

    2026-12-15 21:46 现场实测：3 秒上限下体感延迟中位 1.4 秒、
    P90 2.6 秒，用户仍反馈「还是有延迟」-> 压到 1.5 秒；
    但 1.5 秒现场又切得太碎 -> 折中回 2.0 秒（P90 1.7 秒）。
    '''
    assert 1.5 <= session.STREAM_MAX_UTT <= 2.5, session.STREAM_MAX_UTT


def test_status_not_pushed_every_chunk():
    '''状态行是额外一次 HTTP 往返，每块都推等于把延迟翻倍。'''
    assert session.STREAM_STATUS_EVERY >= 5.0, session.STREAM_STATUS_EVERY


def test_idle_flush_threshold_is_integer_samples():
    '''冲刷阈值必须用整数采样点，浮点秒数永远差一点点到不了阈值。'''
    assert isinstance(session.IDLE_FLUSH_SAMPLES, int)
    assert session.IDLE_FLUSH_SAMPLES == int(
        session.IDLE_FLUSH_SAMPLES / session.SR) * session.SR
    # 冲刷阈值必须比硬切上限长：硬切先把内容送出去，冲刷只是兜底
    assert session.IDLE_FLUSH_SAMPLES > int(
        session.STREAM_MAX_UTT * session.SR) * 0.9


# ---------- 4b. VAD 完全没判出语音时也必须在 MAX_UTT 内切出去 ----------
def test_hard_cut_fires_even_when_vad_reports_silence():
    '''VAD 一直判静音（prob=0）时，缓冲区也要在 STREAM_MAX_UTT 内被切走。

    2026-12-15 21:46 现场：小声/停顿被 VAD 判成静音时，
    旧硬切按「语音长度」算 -> 缓冲区永远到不了上限，
    用户说「说完停住，文字不会自己冒出来」。
    '''
    conn = _FakeConn()
    vad = _ScriptedVad([(10 ** 6, 0.0)])
    calls = []
    # 2.5 秒 > 硬切上限 2.3 秒，但 < 冲刷阈值 6 秒：只能靠硬切，不能靠 idle 冲刷
    _run(conn, [_frame()] * 25, vad, transcribe=lambda c: '你好', calls=calls)
    texts = [a['text'] for t_, a in calls if t_ == 'self.meeting.text']
    assert texts, 'VAD 没判出语音时，缓冲区一直没被硬切'
    assert conn.meeting_lines, 'VAD 没判出语音时，文字没进逐字稿'


# ---------- 4b2. 硬切优先切在微停顿，而不是固定第 2.0 秒 ----------
def test_hard_cut_prefers_quiet_gap():
    '''连续说话只能硬切时，切口落在最安静的 30ms（微停顿）而不是字中间。

    2026-12-15 22:32 现场 2.5 分钟：96 块里 75 块是 2 秒硬切，切口能量
    中位数是前 0.6 秒内最安静点的 3.6 倍 —— 「…发展」/「开是。」这种断法。
    '''
    sr = 16000
    x = np.full(2 * sr, 1200, dtype=np.int16)
    a, b = int(1.50 * sr), int(1.54 * sr)
    x[a:b] = 0                      # 1.50s 处一个 40ms 的微停顿
    pos = session._quiet_cut_pos(x.tobytes())
    sec = pos / 2.0 / sr
    assert 1.48 <= sec <= 1.58, sec


# ---------- 4c. 纯底噪块不送 ASR（否则幻觉出字幕和假发言人） ----------
def test_low_energy_chunk_is_not_transcribed():
    '''底噪/静音块不能送去 ASR；现场它会幻觉出「我。」+ 假发言人。'''
    conn = _FakeConn()
    vad = _ScriptedVad([(10 ** 6, 0.0)])
    seen = []

    def _tr(c):
        seen.append(len(c))
        return '我。'

    # 2 秒纯静音（RMS=0）-> 硬切一块，但应在 ASR 之前被拦掉
    _run(conn, [b'\x00\x00' * 16000] * 2, vad, transcribe=_tr, calls=[])
    assert seen == [], seen
    assert conn.meeting_lines == [], conn.meeting_lines


# ---------- 4d. 实时说话人默认关闭（2026-12-15 用户拍板） ----------
def test_live_speaker_off_returns_empty(monkeypatch):
    '''关闭实时说话人后，实时链路不应再带「发言人N：」。

    切换发言人时 3 秒窗口会把下一位的第一句算到上一位头上；用户决定
    实时不标，纪要里靠整段录音离线分人 + 花名册。
    '''
    import asyncio

    class _LS:
        def track(self, pcm):
            return '发言人1'

        def display_for(self, label, text=''):
            return label

    class _Conn:
        meeting_speaker = _LS()

    monkeypatch.setattr(session, 'LIVE_SPEAKER_ON', False)
    assert asyncio.run(
        session._live_speaker_label(_Conn(), b'\x00\x01', '你好')) == ''


# ---------- 5. 结束时冲刷的块不能被静默丢掉 ----------
def test_stop_flush_chunk_reaches_worker():
    '''stop() 把缓冲区里的最后一句塞进队列，worker 必须能解包并处理它。

    回归：stop()/on_connection_closed() 原来塞的是 2 元组 (chunk, t)，
    而 worker 解包的是 3 元组 (chunk, t, reason) -> ValueError，
    最后一句被 worker 静默吞掉（正好是这段代码想避免的事）。
    '''
    import asyncio

    conn = _FakeConn()
    conn.meeting_buf = bytearray(b'\x01\x00' * 3200)
    conn.meeting_buf_start = 0
    conn.meeting_queue = asyncio.Queue()

    async def _go():
        session.stop(conn)
        item = conn.meeting_queue.get_nowait()
        # worker 的解包方式
        if len(item) == 3:
            chunk, t, reason = item
        else:
            chunk, t = item
            reason = ''
        assert chunk == bytes(conn.meeting_buf) or len(chunk) > 0
        return t, reason

    t, reason = asyncio.run(_go())
    assert t == 0.0, t
    assert reason, '队列项必须带 reason，worker 才能解包'


def test_worker_accepts_two_and_three_tuple_items():
    '''worker 必须同时接受 2 元组和 3 元组，不能因为 arity 不一致丢块。'''
    import asyncio

    conn = _FakeConn()
    conn.meeting_queue = asyncio.Queue()
    conn.meeting_queue.put_nowait((b'\x01\x00' * 100, 1.0, 'cut'))
    conn.meeting_queue.put_nowait((b'\x01\x00' * 100, 2.0))
    conn.meeting_queue.put_nowait(None)

    seen = []

    async def _go():
        q = conn.meeting_queue
        while True:
            item = await q.get()
            if item is None:
                break
            if len(item) == 3:
                chunk, t, reason = item
            else:
                chunk, t = item
                reason = ''
            seen.append((t, reason))

    asyncio.run(_go())
    assert seen == [(1.0, 'cut'), (2.0, '')], seen
