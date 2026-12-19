# -*- coding: utf-8 -*-
'''流式字幕（partial + 可改写当前行 + VAD 定稿）的回归测试。

2026-12-15 晚新增的链路：
  - 说话过程中每 STREAM_PARTIAL 秒把当前缓冲区（到 vad.voice_end 为止）
    快照成一个 ("partial", pcm, t, "") 队列项，由 worker 串行解码并推
    self.meeting.partial（设备端替换「当前行」，不改已定稿的行）。
  - VAD 停顿（或硬切上限）才走原来的 _process_chunk 定稿，推 self.meeting.text。
  - 旧固件没有 self.meeting.partial：连续两次推失败就退回老链路
    （meeting_stream=False，硬切上限回到 STREAM_MAX_UTT=2.3）。
'''
import asyncio
import os
import sys
import types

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
        self.meeting_idle_limit = session.IDLE_FLUSH_SAMPLES
        self.meeting_voice_end = 0
        self.meeting_last_status = 0.0
        self.meeting_speaker = None
        self.meeting_stream = True
        self.meeting_max_utt = session.STREAM_MAX_UTT_STREAM
        self.meeting_last_partial = 0.0
        self.meeting_partial_text = ''
        self.meeting_partial_pending = 0
        self.meeting_partial_fail = 0
        self.logger = _FakeLogger()


class _Vad:
    '''恒为语音（不切句），voice_end 跟着采样点推进。'''

    THRESHOLD = 0.5
    THRESHOLD_LOW = 0.2

    def __init__(self, prob=0.9):
        self.prob = prob
        self.voice = True
        self.total = 0
        self.voice_end = 0
        self.silent = 0
        self.pause = 0
        self.reported = False

    def feed(self, x):
        n = len(x)
        self.total += n
        self.voice_end = self.total
        return 0


def _frame(seconds=0.1, sr=16000):
    return np.full(int(seconds * sr), 800, dtype=np.int16).tobytes()


def _patch(monkeypatch, vad, transcribe, calls, call_return='default'):
    monkeypatch.setattr(segment, 'StreamVad', lambda: vad)

    async def _call(tool, args):
        calls.append((tool, args))
        if call_return == 'default':
            return {'success': True}
        return call_return

    async def _tr(chunk):
        return transcribe(chunk) if callable(transcribe) else transcribe

    monkeypatch.setattr(session, '_call_tool', _call)
    monkeypatch.setattr(session, '_transcribe', _tr)


# ---------- 1. 说话中周期性入队 partial ----------
def test_partial_tick_enqueued_while_speaking(monkeypatch):
    conn = _FakeConn()
    conn.meeting_queue = asyncio.Queue()
    vad = _Vad()
    calls = []
    _patch(monkeypatch, vad, '半句', calls)

    clock = [1000.0]

    class _T:
        @staticmethod
        def time():
            return clock[0]

    monkeypatch.setattr(session, 'time', _T)

    async def run():
        # 语音 0.2 秒：还没到 0.25 秒的最小长度 -> 不入队
        for _ in range(2):
            clock[0] += 0.1
            await session.handle_audio(conn, _frame())
        assert conn.meeting_queue.qsize() == 0, '语音不足 0.25 秒不该发 partial'
        # 第 3 帧后语音 0.3 秒 -> 入队一个 partial
        clock[0] += 0.1
        await session.handle_audio(conn, _frame())
        assert conn.meeting_queue.qsize() == 1
        item = conn.meeting_queue.get_nowait()
        assert item[0] == 'partial' and item[2] == 0.0
        assert isinstance(item[1], bytes) and len(item[1]) > 0
        # pending 标记还在（worker 还没处理）：下一拍不能重复入队
        for _ in range(3):
            clock[0] += 0.1
            await session.handle_audio(conn, _frame())
        assert conn.meeting_queue.qsize() == 0, '有未处理的 partial 时不该继续堆'
        # worker 处理完（清 pending），0.4 秒后可以再入队
        conn.meeting_partial_pending = 0
        clock[0] += 0.4
        await session.handle_audio(conn, _frame())
        assert conn.meeting_queue.qsize() == 1

    asyncio.run(run())


def test_no_partial_when_stream_off(monkeypatch):
    conn = _FakeConn()
    conn.meeting_stream = False
    conn.meeting_queue = asyncio.Queue()
    vad = _Vad()
    calls = []
    _patch(monkeypatch, vad, '半句', calls)

    clock = [1000.0]

    class _T:
        @staticmethod
        def time():
            return clock[0]

    monkeypatch.setattr(session, 'time', _T)

    async def run():
        for _ in range(10):
            clock[0] += 0.1
            await session.handle_audio(conn, _frame())
        assert conn.meeting_queue.qsize() == 0

    asyncio.run(run())


# ---------- 2. partial 推送：替换当前行 + 去重 + 定稿清暂存 ----------
def test_process_partial_pushes_and_dedupes(monkeypatch):
    conn = _FakeConn()
    calls = []
    texts = iter(['你好世界', '你好世界', '你好世界啊'])
    _patch(monkeypatch, _Vad(), lambda c: next(texts), calls)

    async def run():
        await session._process_partial(conn, _frame(0.5), 1.0)
        assert calls == [('self.meeting.partial', {'text': '你好世界'})]
        assert conn.meeting_partial_text == '你好世界'
        # 文本没变：不重复推（省一次 HTTP 往返）
        await session._process_partial(conn, _frame(0.5), 1.5)
        assert len(calls) == 1
        # 文本变了：推新版本，允许改写当前行
        await session._process_partial(conn, _frame(0.5), 2.0)
        assert calls[-1] == ('self.meeting.partial', {'text': '你好世界啊'})

    asyncio.run(run())


def test_commit_clears_partial_text(monkeypatch):
    conn = _FakeConn()
    calls = []
    _patch(monkeypatch, _Vad(), '定稿的一整句。', calls)

    async def run():
        conn.meeting_partial_text = '半句'
        await session._process_chunk(conn, _frame(1.0), 0.0, 'cut')
        assert ('self.meeting.text', {'text': '定稿的一整句。'}) in calls
        assert conn.meeting_lines
        assert conn.meeting_partial_text == '', '定稿后应清掉当前行文本'

    asyncio.run(run())


# ---------- 3. 旧固件没有 self.meeting.partial -> 自动退回老链路 ----------
def test_partial_fallback_after_two_failures(monkeypatch):
    conn = _FakeConn()
    calls = []
    _patch(monkeypatch, _Vad(), '半句', calls, call_return=None)

    async def run():
        await session._process_partial(conn, _frame(0.5), 1.0)
        assert conn.meeting_stream is True, '一次失败不该立刻关掉'
        await session._process_partial(conn, _frame(0.5), 1.5)
        assert conn.meeting_stream is False
        assert conn.meeting_max_utt == session.STREAM_MAX_UTT
        n = len(calls)
        await session._process_partial(conn, _frame(0.5), 2.0)
        assert len(calls) == n, '退回老链路后不该再推 partial'

    asyncio.run(run())


# ---------- 4. worker 顺序：partial 项和定稿块共存 ----------
def test_worker_handles_partial_and_commit_in_order(monkeypatch):
    conn = _FakeConn()
    conn.meeting_queue = asyncio.Queue()
    calls = []
    texts = iter(['半句', '定稿整句。'])
    _patch(monkeypatch, _Vad(), lambda c: next(texts), calls)

    async def run():
        worker = asyncio.create_task(session._meeting_worker(conn))
        conn.meeting_queue.put_nowait(('partial', _frame(0.5), 0.0, ''))
        conn.meeting_queue.put_nowait((_frame(1.0), 1.0, 'cut'))
        conn.meeting_queue.put_nowait(None)
        await asyncio.wait_for(worker, timeout=5)
        tools = [t for t, _ in calls if t in ('self.meeting.partial', 'self.meeting.text')]
        assert tools == ['self.meeting.partial', 'self.meeting.text'], tools

    asyncio.run(run())

