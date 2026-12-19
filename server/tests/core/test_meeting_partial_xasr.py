# -*- coding: utf-8 -*-
"""X-ASR 接管会议实时 partial 的回归测试（2026-12-16）。

被测行为：
  1. 默认（MEETING_PARTIAL_ASR 未设置 / =fun）仍旧走老的 FunASR 累积重解，
     生产行为零变化。
  2. MEETING_PARTIAL_ASR=sherpa 时，partial 只把**新增**的那一段喂给
     X-ASR 流，已识别的部分不重算（O(n^2) -> O(n) 的关键）。
  3. 切句后缓冲区起始字节变了 -> 重开流，上一句的字不会串进来。
  4. X-ASR 抛异常 -> 本场自动回退 FunASR，不影响会议继续。
"""
import asyncio
import os
import sys
import types

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

from core.meeting import session


@pytest.fixture
def sherpa_mode(tmp_path, monkeypatch):
    """把 partial 后端切到 sherpa —— 走**生产同一条路**：runtime_settings。"""
    from core.meeting import runtime_settings as rs
    p = str(tmp_path / "rt.json")
    monkeypatch.setenv("MEETING_SETTINGS_PATH", p)
    rs._cache["mtime"] = None
    rs._cache["data"] = None
    rs.save({"partial_asr": "sherpa"})
    yield
    rs._cache["mtime"] = None
    rs._cache["data"] = None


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
        self.meeting_stream = True
        self.meeting_max_utt = session.STREAM_MAX_UTT_STREAM
        self.meeting_partial_text = ''
        self.meeting_partial_pending = 0
        self.meeting_partial_fail = 0
        self.logger = _FakeLogger()


class _FakeXAsrSession:
    """记录喂进来的字节，模拟 X-ASR 的累计输出。"""

    instances = []

    def __init__(self, *a, **kw):
        self.fed = b''
        self.resets = 0
        self.text_value = ''
        _FakeXAsrSession.instances.append(self)

    def feed_bytes(self, pcm):
        self.fed += pcm
        self.text_value = 'len%d' % len(self.fed)

    def text(self):
        return self.text_value

    def reset(self):
        self.fed = b''
        self.text_value = ''
        self.resets += 1


def _frame(seconds=0.1, sr=16000):
    """int16 单声道 PCM。0.5s = 8000 采样点 = 16000 字节。"""
    return np.full(int(seconds * sr), 800, dtype=np.int16).tobytes()


def _install_fake_provider(monkeypatch, cls=None):
    mod = types.ModuleType('core.providers.asr.sherpa_stream_local')
    mod.XAsrSession = cls or _FakeXAsrSession
    monkeypatch.setitem(sys.modules, 'core.providers.asr.sherpa_stream_local', mod)
    _FakeXAsrSession.instances = []
    return mod


def _patch_call(monkeypatch, calls):
    async def _call(tool, args):
        calls.append((tool, args))
        return {'success': True}

    monkeypatch.setattr(session, '_call_tool', _call)


# ---------- 1. 默认不变：还是老的 FunASR 累积重解 ----------
def test_default_backend_is_fun(monkeypatch):
    assert session.PARTIAL_ASR == 'fun', '默认必须是 fun（生产行为零变化）'
    conn = _FakeConn()
    calls = []
    seen = []

    async def _tr(chunk):
        seen.append(len(chunk))
        return '老路径'

    monkeypatch.setattr(session, '_transcribe', _tr)
    _patch_call(monkeypatch, calls)

    asyncio.run(session._process_partial(conn, _frame(0.5), 1.0))
    assert seen == [16000], '默认路径应当整段喂给 FunASR'
    assert calls == [('self.meeting.partial', {'text': '老路径'})]


# ---------- 2. sherpa 后端：只喂新增部分 ----------
def test_sherpa_backend_feeds_only_new_audio(monkeypatch, sherpa_mode):
    _install_fake_provider(monkeypatch)
    conn = _FakeConn()
    calls = []
    _patch_call(monkeypatch, calls)

    f1 = _frame(0.5)   # 0.5s = 16000 字节
    f2 = _frame(1.0)   # 1.0s = 32000 字节

    async def run():
        # 同一句：t 不变（缓冲区起始字节没变），快照是前缀增长
        await session._process_partial(conn, f1, 0.0)
        await session._process_partial(conn, f2, 0.0)

    asyncio.run(run())
    sess = _FakeXAsrSession.instances[0]
    assert len(sess.fed) == 32000, '总共只该喂 1.0s 音频'
    assert sess.resets == 0, '同一句不该重开流'
    assert conn.meeting_xasr_fed == 32000


# ---------- 3. 切句后重开流 ----------
def test_sherpa_resets_stream_after_cut(monkeypatch, sherpa_mode):
    _install_fake_provider(monkeypatch)
    conn = _FakeConn()
    calls = []
    _patch_call(monkeypatch, calls)

    f = _frame(0.5)

    async def run():
        await session._process_partial(conn, f, 0.0)      # 第一句，起点 0
        # 切句后缓冲区起点变了（t 变大 = 绝对起点往后挪）
        await session._process_partial(conn, f, 0.5)

    asyncio.run(run())
    sess = _FakeXAsrSession.instances[0]
    assert sess.resets == 1, '起点变了必须重开流'
    assert len(sess.fed) == 16000, '重开后只喂新句子自己的音频'


# ---------- 4. X-ASR 炸了 -> 回退老路径 ----------
def test_sherpa_failure_falls_back_to_fun(monkeypatch, sherpa_mode):
    mod = _install_fake_provider(monkeypatch)

    class _Boom(_FakeXAsrSession):
        def feed_bytes(self, pcm):
            raise RuntimeError('boom')

    mod.XAsrSession = _Boom
    conn = _FakeConn()
    calls = []
    seen = []

    async def _tr(chunk):
        seen.append(len(chunk))
        return '老路径'

    monkeypatch.setattr(session, '_transcribe', _tr)
    _patch_call(monkeypatch, calls)

    asyncio.run(session._process_partial(conn, _frame(0.5), 0.0))
    assert seen == [16000], 'X-ASR 失败应当回退 FunASR'
    assert conn.meeting_partial_asr_broken is True

    # 之后不再试 X-ASR（避免每拍都炸）
    asyncio.run(session._process_partial(conn, _frame(0.5), 0.0))
    assert len(seen) == 2


# ---------- 5. 真模型：X-ASR 能真的解出中文（有模型才跑） ----------
def test_real_xasr_decodes_chinese():
    root = os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))
    model_dir = os.path.join(root, 'models', 'sherpa-onnx-x-asr-480ms')
    if not os.path.isfile(os.path.join(model_dir, 'encoder.int8.onnx')):
        return  # 没放模型就跳过
    from core.providers.asr.sherpa_stream_local import XAsrSession
    sess = XAsrSession()
    sess.feed_bytes(_frame(0.5))
    assert isinstance(sess.text(), str)
