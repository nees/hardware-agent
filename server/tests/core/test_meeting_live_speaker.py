# -*- coding: utf-8 -*-
'''实时说话人标注测试。

核心断言：
1. 同一段音频 -> 同一个标签（稳定）
2. 不同声纹 -> 不同标签（区分）
3. 自我介绍 -> 标签升级成真名
4. 任何异常/太短的块 -> 返回空标签，**静默降级不影响转写**
5. 会议进行中推给设备的文本带「发言人N：」前缀（生产链路集成）
'''

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import numpy as np

from core.meeting.live_speaker import LiveSpeaker


class _FakeModel:
    '''假声纹模型：按调用顺序返回预设向量。'''

    def __init__(self, vecs):
        self.vecs = list(vecs)
        self.i = 0

    def generate(self, input=None):  # noqa: A002 - 和 funasr 签名一致
        v = self.vecs[min(self.i, len(self.vecs) - 1)]
        self.i += 1
        return [{'spk_embedding': np.asarray(v, dtype=np.float32)}]


class _BoomModel:
    def generate(self, input=None):  # noqa: A002
        raise RuntimeError('模型炸了')


def _pcm(seconds=2.0, sr=16000):
    return (np.random.RandomState(0).randn(int(seconds * sr)) * 3000).astype(np.int16).tobytes()


def _ls_with(model):
    ls = LiveSpeaker()
    ls._model = model
    return ls


# ---------- 基本行为 ----------
def test_same_audio_gets_same_label():
    v = [1.0, 0.0, 0.0, 0.0]
    ls = _ls_with(_FakeModel([v, v, v]))
    a = ls.label_for_pcm(_pcm(), '你好')
    b = ls.label_for_pcm(_pcm(), '继续')
    assert a == b and a.startswith('发言人'), (a, b)


def test_different_voice_gets_different_label():
    ls = _ls_with(_FakeModel([[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]]))
    a = ls.label_for_pcm(_pcm(), '你好')
    b = ls.label_for_pcm(_pcm(), '我是顾新峰')
    assert a != b, (a, b)


def test_embed_uses_recent_window_not_single_chunk():
    '''声纹要用最近几块拼起来的窗口抽，不能只看当前这一块。

    2026-12-15 现场：硬切 1.5 秒后每块单独抽，3 个人被拆成 18 个发言人；
    改成滚动窗口（默认 3 秒）后同场录音回到 3 个真人簇。
    '''
    calls = []

    class _M:
        def generate(self, input=None):  # noqa: A002
            calls.append(len(input))
            return [{'spk_embedding': np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)}]

    ls = _ls_with(_M())
    ls.track(_pcm(1.0))
    ls.track(_pcm(1.0))
    assert calls[0] == 16000, calls
    assert calls[1] == 32000, calls
    ls.track(_pcm(1.0))
    assert calls[2] == 48000, calls  # 3 秒封顶
    ls.track(_pcm(1.0))
    assert calls[3] == 48000, calls


# ---------- 自我介绍升级成真名 ----------
def test_self_intro_upgrades_to_real_name():
    v = [1.0, 0.0, 0.0, 0.0]
    ls = _ls_with(_FakeModel([v, v]))
    ls.label_for_pcm(_pcm(), '我是摩尔线程董鹏飞')
    out = ls.label_for_pcm(_pcm(), '我们先聊技术')
    assert out == '董鹏飞', out


def test_self_intro_of_others_does_not_upgrade():
    '''「他叫董鹏飞」不是说话人自己 —— 不能把标签改成董鹏飞。'''
    v = [1.0, 0.0, 0.0, 0.0]
    ls = _ls_with(_FakeModel([v, v]))
    out = ls.label_for_pcm(_pcm(), '他叫董鹏飞')
    assert out.startswith('发言人'), out


# ---------- 降级 ----------
def test_model_failure_returns_empty():
    ls = _ls_with(_BoomModel())
    assert ls.label_for_pcm(_pcm(), '你好') == ''


def test_too_short_audio_returns_empty():
    ls = _ls_with(_FakeModel([[1.0, 0.0, 0.0, 0.0]]))
    assert ls.label_for_pcm(_pcm(0.1), '你好') == ''
    assert ls.label_for_pcm(b'', '你好') == ''


def test_empty_pcm_no_crash():
    ls = _ls_with(_FakeModel([[1.0, 0.0, 0.0, 0.0]]))
    assert ls.label_for_pcm(None, '') == ''


# ---------- 生产链路集成 ----------
def test_session_pushes_speaker_prefix(monkeypatch):
    '''session.handle_audio 推给设备的文本要带「发言人N：」。'''
    import asyncio
    from core.meeting import session

    monkeypatch.setattr(session, 'LIVE_SPEAKER_ON', True)   # 默认已关，专测开启时

    class _Conn:
        pass

    class _LS:
        '''假说话人跟踪器：当前生产链路用 track + display_for（声纹与转写并行）。'''

        def track(self, pcm):
            return '发言人1'

        def display_for(self, label, text=''):
            return label

    conn = _Conn()
    conn.meeting_speaker = _LS()
    out = asyncio.run(
        session._live_speaker_label(conn, b'\x00\x01', '你好'))
    assert out == '发言人1', out


def test_session_label_degrades_when_speaker_missing(monkeypatch):
    import asyncio
    from core.meeting import session

    monkeypatch.setattr(session, 'LIVE_SPEAKER_ON', True)

    class _Conn:
        meeting_speaker = None

    out = asyncio.run(
        session._live_speaker_label(_Conn(), b'\x00\x01', '你好'))
    assert out == '', out
async def _async_text(s):
    return s


def test_handle_audio_pushes_speaker_prefix(monkeypatch):
    '''走真实 handle_audio：VAD 切句 -> 转写 -> 标说话人 -> 推给设备。'''
    import asyncio
    from core.meeting import session
    from core.meeting import segment

    monkeypatch.setattr(session, 'LIVE_SPEAKER_ON', True)   # 默认已关，专测开启时

    class _Logger:
        def bind(self, **kw):
            return self

        def info(self, *a, **kw):
            pass

        def error(self, *a, **kw):
            pass

        def warning(self, *a, **kw):
            pass

    class _FakeVad:
        '''假装立刻检测到静音：把已收到的采样点当切点返回。'''

        def __init__(self):
            self.n = 0

        def feed(self, x):
            self.n += len(x)
            return self.n

    class _LS:
        '''假说话人跟踪器：当前生产链路用 track + display_for（声纹与转写并行）。'''

        def track(self, pcm):
            return '发言人1'

        def display_for(self, label, text=''):
            return label

    class _Conn:
        meeting_mode = True
        meeting_busy = False
        meeting_buf = bytearray()
        meeting_buf_start = 0
        meeting_audio_bytes = 0
        meeting_wav = None
        meeting_start_ts = 0
        meeting_lines = []
        logger = _Logger()

    pushed = []
    orig_vad = segment.StreamVad
    orig_call = session._call_tool
    orig_tr = session._transcribe

    async def _call(tool, args):
        pushed.append((tool, args))
        return None

    try:
        segment.StreamVad = _FakeVad
        session._transcribe = lambda chunk: _async_text('大家好')
        session._call_tool = _call
        conn = _Conn()
        conn.meeting_speaker = _LS()
        asyncio.run(
            session.handle_audio(conn, b'\x10\x27' * 1600))
    finally:
        segment.StreamVad = orig_vad
        session._call_tool = orig_call
        session._transcribe = orig_tr

    texts = [a['text'] for t_, a in pushed if t_ == 'self.meeting.text']
    assert texts and texts[0].startswith('发言人1：'), texts
    assert conn.meeting_lines and conn.meeting_lines[0].get('spk') == '1', conn.meeting_lines

# ---------- 实时字幕延迟（2026-12-14 现场实测后的修复） ----------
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
        self.meeting_start_ts = 0
        self.meeting_lines = []
        self.meeting_idle = 0.0
        self.meeting_speaker = None
        self.logger = _FakeLogger()


def test_stream_max_utt_default_is_five():
    '''硬切上限必须压到 5 秒左右。

    20 秒时连续讲话要等满 20 秒才出字（现场实测首字滞后 20.7 秒，
    用户反馈「转写太慢」）。会议结束会离线重切，实时字幕碎一点不影响纪要。
    '''
    from core.meeting import session
    assert session.STREAM_MAX_UTT <= 6.0, session.STREAM_MAX_UTT


def test_has_content_filters_punctuation_only():
    from core.meeting.session import _has_content
    assert not _has_content('')
    assert not _has_content('。')
    assert not _has_content('， 。 ！')
    assert _has_content('你好')
    assert _has_content('嗯')
    assert _has_content('al')


def test_handle_audio_skips_punctuation_only_text():
    '''只有标点的识别结果不上屏，也不进逐字稿（别刷「。」这种垃圾行）。'''
    import asyncio
    from core.meeting import session, segment

    class _FakeVad:
        voice = True

        def __init__(self):
            self.n = 0

        def feed(self, x):
            self.n += len(x)
            return self.n

    pushed = []
    orig_vad = segment.StreamVad
    orig_call = session._call_tool
    orig_tr = session._transcribe

    async def _call(tool, args):
        pushed.append((tool, args))

    try:
        segment.StreamVad = _FakeVad
        session._transcribe = lambda chunk: _async_text('。')
        session._call_tool = _call
        conn = _FakeConn()
        asyncio.run(session.handle_audio(conn, b'\x01\x00' * 1600))
    finally:
        segment.StreamVad = orig_vad
        session._call_tool = orig_call
        session._transcribe = orig_tr

    texts = [a['text'] for t_, a in pushed if t_ == 'self.meeting.text']
    assert texts == [], texts
    assert conn.meeting_lines == [], conn.meeting_lines


def test_handle_audio_drops_long_silence():
    '''连续 10 秒没有语音（背景音乐/空调）-> 缓冲丢掉，别攒成硬切垃圾行。'''
    import asyncio
    from core.meeting import session, segment

    class _SilentVad:
        '''连续静音：pause 一直涨，模拟「一直没声音」。'''

        voice = False
        voice_end = 0
        prob = 0.0

        def __init__(self):
            self.pause = 0
            self.total = 0

        def feed(self, x):
            self.pause += len(x)
            self.total += len(x)
            return 0

    pushed = []
    orig_vad = segment.StreamVad
    orig_call = session._call_tool
    orig_tr = session._transcribe

    async def _call(tool, args):
        pushed.append((tool, args))

    async def _empty(chunk):
        # 真的 ASR 遇到纯静音返回空串
        return ''

    try:
        segment.StreamVad = _SilentVad
        session._transcribe = _empty
        session._call_tool = _call
        conn = _FakeConn()
        frame = b'\x01\x00' * 1600      # 100ms
        for _ in range(150):             # 15 秒
            asyncio.run(session.handle_audio(conn, frame))
    finally:
        segment.StreamVad = orig_vad
        session._call_tool = orig_call
        session._transcribe = orig_tr

    # 静音段必须被冲刷掉，缓冲区不能无限涨
    assert conn.meeting_buf_start > 0, '静音频段没有被丢掉'
    assert len(conn.meeting_buf) < 150 * 3200
    # ASR 返回空 -> 不上屏
    texts = [a['text'] for t_, a in pushed if t_ == 'self.meeting.text']
    assert texts == [], texts
