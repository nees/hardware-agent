# -*- coding: utf-8 -*-
"""core/meeting/energy_vad.py 的单元测试。

覆盖：
  - 自适应门限：噪声底抬高时门限跟着抬（底噪不被当成语音）
  - 语音段提取：静音 >= 阈值才算一句话说完，短停顿不算
  - 碎片并回
  - 长段再切
  - 流式 EnergyVad：喂完静音后给出切点
  - default_segment_fn：按 runtime_settings 选策略
"""
import numpy as np
import pytest

from core.meeting import energy_vad as ev

SR = 16000


def _tone(sec, freq=220.0, amp=0.3):
    t = np.arange(int(sec * SR)) / float(SR)
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _noise(sec, amp=0.002, seed=0):
    rng = np.random.default_rng(seed)
    return (rng.standard_normal(int(sec * SR)) * amp).astype(np.float32)


def test_silence_only_yields_no_segments():
    data = _noise(3.0, amp=0.0001)
    assert ev.energy_speech_segments(data, SR) == []


def test_speech_then_long_silence():
    data = np.concatenate([_tone(2.0), _noise(1.0)])
    segs = ev.energy_speech_segments(data, SR)
    assert len(segs) == 1
    a, b = segs[0]
    assert a <= 0.3
    assert 1.7 <= b <= 2.4          # 语音结束附近，不是拖到文件尾


def test_short_pause_does_not_split():
    """300ms 的停顿小于 350ms 阈值，不该切成两段。"""
    data = np.concatenate([_tone(1.0), _noise(0.30), _tone(1.0)])
    segs = ev.energy_speech_segments(data, SR)
    assert len(segs) == 1


def test_long_pause_splits():
    data = np.concatenate([_tone(1.0), _noise(0.8), _tone(1.0)])
    segs = ev.energy_speech_segments(data, SR)
    assert len(segs) == 2


def test_threshold_is_adaptive_to_noise_floor():
    """同样的语音，底噪抬高时门限必须跟着抬。"""
    rms = ev.frame_rms(_noise(1.0, amp=0.01))
    thr = ev.noise_threshold(rms, factor=4.0)
    assert thr >= 0.01 * 4.0 * 0.8      # 跟着噪声底抬
    # 绝对下限兜底：全静音录音的门限不能为 0
    assert ev.noise_threshold(np.zeros(100, dtype=np.float32)) >= ev.ABS_FLOOR


def test_loud_noise_floor_is_not_treated_as_speech():
    """全是噪声（没有能量反差）时，能量通道直接放弃，不瞎切。"""
    noise = _noise(3.0, amp=0.02)
    assert ev.has_contrast(ev.frame_rms(noise)) is False
    assert ev.energy_speech_segments(noise, SR) == []


def test_contrast_guard_rejects_uniform_signal():
    """没有动态范围的信号（恒定噪声 / 一直在说话）不该出段。"""
    assert ev.has_contrast(ev.frame_rms(_noise(5.0, amp=0.01))) is False
    assert ev.has_contrast(ev.frame_rms(_tone(5.0))) is False
    # 有说话有停顿 -> 有反差
    mixed = np.concatenate([_tone(2.0), _noise(2.0)])
    assert ev.has_contrast(ev.frame_rms(mixed)) is True


def test_merge_short_segments():
    segs = [(0.0, 0.3), (0.4, 5.0), (5.1, 5.3)]
    out = ev.merge_short_segments(segs, min_len=1.5)
    assert len(out) == 1
    assert out[0][0] == 0.0
    assert out[0][1] == 5.3


def test_merge_short_keeps_long_ones():
    segs = [(0.0, 3.0), (3.1, 6.0)]
    out = ev.merge_short_segments(segs, min_len=1.5)
    assert len(out) == 2


def test_split_long_segments_uses_silence_inside():
    data = np.concatenate([_tone(10.0), _noise(3.0), _tone(10.0)])
    segs = [(0.0, 23.0)]
    out = ev.split_long_segments(segs, 15.0, data, SR, min_piece=1.0)
    assert len(out) == 2
    assert out[0][1] <= 12.0
    assert out[1][0] >= 10.0


def test_split_long_keeps_short_segment():
    data = _tone(3.0)
    out = ev.split_long_segments([(0.0, 3.0)], 15.0, data, SR)
    assert out == [(0.0, 3.0)]


def test_stream_energy_vad_reports_cut():
    v = ev.EnergyVad(silence_ms=350)
    cut = 0
    for i in range(0, int(2.0 * SR), 1600):
        v.feed(_tone(0.1)[:1600])
    for i in range(0, int(1.0 * SR), 1600):
        c = v.feed(_noise(0.1)[:1600])
        if c:
            cut = c
    assert cut > 0
    # 切点落在语音结束附近（门限要等噪声占比够了才降下来，会多拖 0.2 秒左右），
    # 绝不能是文件尾
    assert 1.8 * SR <= cut <= 2.5 * SR


def test_stream_energy_vad_reset():
    v = ev.EnergyVad()
    v.feed(_tone(1.0))
    v.reset()
    assert v.total == 0
    assert v.voice_end == 0
