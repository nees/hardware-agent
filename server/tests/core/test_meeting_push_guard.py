# -*- coding: utf-8 -*-
'''会议推屏守卫的回归测试。

场景：设备开一场会议后被强关机，服务端旧会议的收尾任务（出纪要）还在跑；
设备重连开了新会议。推屏走网关（按 client_id 找当前连接），旧任务一推就会
打到新设备上，屏幕上出现「新会议在转写 + 上一次在生成纪要」叠在一起的画面。

所以每台设备带一个「会议世代号」：
  - 连接断开 -> 这一场不再推屏（推给谁都不对）
  - 同设备开始新会议 -> 世代号 +1，旧会话的推屏资格作废
纪要文件、逐字稿、企微推送不受影响（内容不丢）。
'''
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core.meeting import session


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
    def __init__(self, device_id):
        self.device_id = device_id
        self.meeting_mode = True
        self.meeting_busy = False
        self.meeting_buf = bytearray()
        self.meeting_buf_start = 0
        self.meeting_audio_path = None
        self.meeting_audio_bytes = 0
        self.meeting_wav = None
        self.meeting_start_ts = 0.0
        self.meeting_end_ts = 0.0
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


def _started(device_id):
    """模拟 start(conn)：分配世代号 + 允许推屏。"""
    conn = _FakeConn(device_id)
    conn.meeting_gen = session._bump_session_gen(conn)
    conn.meeting_pushable = True
    return conn


def test_connection_closed_disables_push():
    conn = _started('dev-close-1')
    assert session._push_allowed(conn) is True
    session.on_connection_closed(conn)
    assert conn.meeting_pushable is False
    assert session._push_allowed(conn) is False


def test_new_meeting_invalidates_old_session():
    old = _started('dev-new-1')
    new = _started('dev-new-1')
    assert old.meeting_gen != new.meeting_gen
    assert session._push_allowed(old) is False
    assert session._push_allowed(new) is True


def test_other_device_not_affected():
    a = _started('dev-a')
    b = _started('dev-b')
    assert session._push_allowed(a) is True
    assert session._push_allowed(b) is True


def _stub_finish(monkeypatch):
    calls = []

    async def fake_call_tool(tool, args):
        calls.append((tool, args))
        return {}

    async def fake_summarize(lines):
        return ('/tmp/minutes-test.md', '## 摘要')

    async def fake_polish(lines, audio_path):
        return lines, False

    monkeypatch.setattr(session, '_call_tool', fake_call_tool)
    monkeypatch.setattr(session, '_summarize', fake_summarize)
    monkeypatch.setattr(session, '_polish_transcript', fake_polish)
    monkeypatch.setattr(session, '_register_meeting', lambda name: 'abc123')
    monkeypatch.setattr(session, '_qr_payload', lambda url: (None, 0))
    monkeypatch.setattr(session, '_meeting_result_info', lambda conn, lines, merged: '')
    return calls


def test_finish_of_stale_session_does_not_push(monkeypatch):
    calls = _stub_finish(monkeypatch)
    conn = _started('dev-stale-1')
    # 模拟：旧会议被强关机（连接断了）后设备又开了新会议
    session.on_connection_closed(conn)
    asyncio.run(session.finish(conn, [{'t': 0, 'text': '你好'}]))
    assert calls == [], '过期会议不该再往设备推屏'


def test_finish_of_superseded_session_does_not_push(monkeypatch):
    """最贴近现场的组合：旧会议连接没被标记断开（服务端还没察觉），
    设备重连开了新会议 -> 旧会议的收尾任务出纪要时不能再往设备推屏。"""
    calls = _stub_finish(monkeypatch)
    old = _started('dev-superseded-1')
    new = _started('dev-superseded-1')      # 同设备的新会议 -> 世代号 +1
    assert session._push_allowed(old) is False
    asyncio.run(session.finish(old, [{'t': 0, 'text': '旧会议'}]))
    assert calls == [], '被新会议顶掉的旧会议不该再往设备推屏'
    # 新会议自己的纪要还是要正常推
    asyncio.run(session.finish(new, [{'t': 0, 'text': '新会议'}]))
    assert any('生成纪要中' in str(c[1]) for c in calls), '当前会议的纪要状态必须照常推'


def test_finish_of_current_session_pushes(monkeypatch):
    calls = _stub_finish(monkeypatch)
    conn = _started('dev-live-1')
    asyncio.run(session.finish(conn, [{'t': 0, 'text': '你好'}]))
    tools = [c[0] for c in calls]
    assert 'self.meeting.status' in tools
    assert any('生成纪要中' in str(c[1]) for c in calls)
