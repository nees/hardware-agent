# -*- coding: utf-8 -*-
"""实时切句兜底：FallbackVad / make_stream_vad 的测试。"""
import numpy as np
import pytest

from core.meeting import runtime_settings as rs
from core.meeting import segment as seg


class FakeVad:
    """可控的假 VAD：喂够 cut 个采样点之后，每次都返回同一个切点。"""

    def __init__(self, cut=0):
        self.cut = cut
        self.voice_end = 0
        self.prob = 0.0
        self.fed = 0

    def feed(self, x):
        self.fed += len(x)
        return self.cut if (self.cut and self.fed >= self.cut) else 0


@pytest.fixture
def tmp_settings(tmp_path, monkeypatch):
    p = str(tmp_path / "rt.json")
    monkeypatch.setenv("MEETING_SETTINGS_PATH", p)
    rs._cache["mtime"] = None
    rs._cache["data"] = None
    yield p
    rs._cache["mtime"] = None
    rs._cache["data"] = None


def test_make_stream_vad_default_is_streamvad(tmp_settings):
    v = seg.make_stream_vad()
    assert isinstance(v, seg.StreamVad)


def test_make_stream_vad_fallback_mode(tmp_settings):
    rs.save({"energy_vad": "fallback"})
    v = seg.make_stream_vad()
    assert isinstance(v, seg.FallbackVad)
    v.silero.session = None      # 省掉 onnx 会话的析构
    v.energy = None


def test_make_stream_vad_ignores_unrelated_modes(tmp_settings):
    for mode in ("off", "assist", "primary"):
        rs.save({"energy_vad": mode})
        assert isinstance(seg.make_stream_vad(), seg.StreamVad)


def test_fallback_prefers_silero_cut():
    v = seg.FallbackVad(idle_sec=1.0)
    v.silero = FakeVad(1600)
    v.energy = FakeVad(800)
    assert v.feed(np.zeros(1600, dtype=np.float32)) == 1600
    assert v.energy_cuts == 0


def test_fallback_takes_energy_when_silero_silent():
    v = seg.FallbackVad(idle_sec=1.0)
    v.silero = FakeVad(0)           # 永远不切
    v.energy = FakeVad(1600)
    # 还没到 idle_sec：energy 的切点不能用
    v.feed(np.zeros(1600, dtype=np.float32))
    assert v.energy_cuts == 0
    # 再喂 1 秒（累计 >= idle_sec）-> 让能量接管
    cut = v.feed(np.zeros(16000, dtype=np.float32))
    assert cut == 1600
    assert v.energy_cuts == 1


def test_fallback_resets_idle_after_cut():
    v = seg.FallbackVad(idle_sec=1.0)
    v.silero = FakeVad(0)
    v.energy = FakeVad(1600)
    v.feed(np.zeros(1600, dtype=np.float32))
    assert v.energy_cuts == 0
    v.feed(np.zeros(16000, dtype=np.float32))
    assert v.energy_cuts == 1
    # 刚切过 -> 又进入 idle 计时，不会立刻再切
    v.energy = FakeVad(1600)
    v.feed(np.zeros(1600, dtype=np.float32))
    assert v.energy_cuts == 1


def test_default_segment_fn_off_is_silero(tmp_settings):
    fn = seg.default_segment_fn()
    assert fn is seg._silero_segments


def test_default_segment_fn_assist_and_primary_differ(tmp_settings):
    rs.save({"energy_vad": "assist"})
    a = seg.default_segment_fn()
    rs.save({"energy_vad": "primary"})
    p = seg.default_segment_fn()
    rs.save({"energy_vad": "fallback"})
    f = seg.default_segment_fn()
    assert a is not seg._silero_segments
    assert p is not seg._silero_segments
    assert f is not seg._silero_segments


def test_silero_failed_criterion():
    assert seg._silero_failed([], 60.0) is True
    assert seg._silero_failed([(0, 10)], 153.0) is True       # 难例：1 段
    assert seg._silero_failed([(i, i + 3) for i in range(0, 33, 3)], 60.0) is False
