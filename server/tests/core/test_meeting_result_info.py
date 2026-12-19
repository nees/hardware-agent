# -*- coding: utf-8 -*-
'''结果页二维码下方那两行字（_meeting_result_info）的回归测试。

2026-12-16 需求：二维码下面原来放的是「一句话摘要」全文（屏幕放不下、
被截断成半句话），改成确定性的会议信息：时间/时长/人数 一行 + 一句话题。
'''
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core.meeting import session


class _Conn:
    def __init__(self, start, end):
        self.meeting_start_ts = start
        self.meeting_end_ts = end


def _ts(h, m, sec=0):
    return time.mktime((2026, 12, 16, h, m, sec, 0, 0, -1))


def test_fmt_duration():
    assert session._fmt_duration(52) == "52秒"
    assert session._fmt_duration(18 * 60) == "18分钟"
    assert session._fmt_duration(65 * 60) == "1小时5分"
    assert session._fmt_duration(3600) == "1小时"


def test_clip_topic():
    assert session._clip_topic("") == ""
    assert session._clip_topic("简短主题") == "简短主题"
    out = session._clip_topic("本次会议讨论了AI代理在社会中的角色定位与人机对齐问题")
    assert out.endswith("…")
    assert len(out) <= 18


def test_result_info_with_speakers():
    lines = [
        {"spk": "A", "text": "x"},
        {"spk": "B", "text": "y"},
        {"spk": "A", "text": "z"},
    ]
    merged = "## 一句话摘要\nAI 代理的角色定位\n"
    info = session._meeting_result_info(_Conn(_ts(19, 21), _ts(19, 39)), lines, merged)
    rows = info.split("\n")
    assert rows[0] == "19:21-19:39 · 18分钟 · 2人"
    assert rows[1] == "主题：AI 代理的角色定位"


def test_result_info_without_speakers_or_topic():
    info = session._meeting_result_info(_Conn(_ts(9, 0), _ts(9, 5)), ["hello"], "")
    assert info == "09:00-09:05 · 5分钟"


def test_result_info_no_start():
    assert session._meeting_result_info(_Conn(0, 0), [], "") == ""

