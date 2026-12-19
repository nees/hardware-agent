# -*- coding: utf-8 -*-
"""本地 MOSS-TTS-Nano（ONNX CPU）TTS provider。

2026-12-16 实测（M4 / 16GB / CPU 4 线程，ONNX CPU 版）：
  - 模型加载 ~0.8s（进程内只加载一次，多连接共享）
  - 流式解码首音 ~0.44s；整句 RTF 0.26~0.38（短句略高）
  - 内置音色：Junhao / Zhiming / Weiguo / Xiaoyu / Yuewen / Lingyu
  - 支持参考音克隆（prompt_audio_path），暂未在本 provider 暴露

注意：
  - 同一随机种子下偶发提前结束（90 字文本只出 10.4s）；这里加了
    「时长 / 汉字数」合理性检查，疑似截断时换种子重试一次。
  - sherpa 无关；运行时来自 OpenMOSS/MOSS-TTS-Nano 的 ONNX 版（Apache-2.0），
    拷入 core/providers/tts/moss_nano/，只保留内置音色+流式解码路径。
  - 原始 48kHz 双声道，这里混成单声道写 WAV；base 的 ffmpeg 链路会再
    重采样到 conn.sample_rate。
"""
import io
import os
import threading
import time
import wave

import numpy as np

from config.logger import setup_logging
from core.providers.tts.base import TTSProviderBase
from core.providers.tts.moss_nano.onnx_tts_runtime import OnnxTtsRuntime
from core.meeting.runtime_settings import MOSS_TTS_VOICES

TAG = __name__
logger = setup_logging()

DEFAULT_VOICE = "Yuewen"
# 内置中文音色（与 /settings 选项同一来源）
DEFAULT_VOICES = MOSS_TTS_VOICES

_MODEL_LOCK = threading.Lock()
_GEN_LOCK = threading.Lock()   # OnnxTtsRuntime / codec session 非线程安全，生成时串行
_RUNTIME_CACHE = {}


def _repo_root():
    # core/providers/tts/moss_nano_local.py -> repo root
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))


def _resolve_model_dir(model_dir):
    if not os.path.isabs(model_dir):
        cand = os.path.join(_repo_root(), model_dir)
        if os.path.isdir(cand):
            return cand
    return os.path.abspath(model_dir)


def _get_runtime(model_dir, num_threads):
    key = (model_dir, int(num_threads))
    with _MODEL_LOCK:
        rt = _RUNTIME_CACHE.get(key)
        if rt is None:
            t0 = time.perf_counter()
            rt = OnnxTtsRuntime(model_dir=model_dir, thread_count=int(num_threads))
            _RUNTIME_CACHE[key] = rt
            logger.bind(tag=TAG).info(
                f"MOSS-TTS-Nano 加载完成: {model_dir} "
                f"({(time.perf_counter() - t0) * 1000:.0f}ms, threads={int(num_threads)})"
            )
        return rt


def _cjk_count(text):
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


class TTSProvider(TTSProviderBase):
    # MOSS Nano 的 runtime 不支持语速参数，这里不做 ttsRate 映射
    TTS_PARAM_CONFIG = []

    def __init__(self, config, delete_audio_file):
        super().__init__(config, delete_audio_file)
        self.audio_file_type = "wav"

        model_dir = str(config.get("model_dir") or "models/MOSS-TTS-Nano-100M-ONNX")
        self.model_dir = _resolve_model_dir(model_dir)
        manifest = os.path.join(self.model_dir, "browser_poc_manifest.json")
        if not os.path.isfile(manifest):
            raise FileNotFoundError(
                "MOSS-TTS-Nano 模型不存在: %s（缺 browser_poc_manifest.json）" % manifest
            )

        voices = config.get("voices") or DEFAULT_VOICES
        self.voices = tuple(str(v) for v in voices)
        voice = str(config.get("voice") or DEFAULT_VOICE)
        if voice not in self.voices:
            logger.bind(tag=TAG).warning(
                f"voice={voice!r} 不在 voices={self.voices!r} 中，退回 {DEFAULT_VOICE}"
            )
            voice = DEFAULT_VOICE
        self.voice = voice
        self.num_threads = int(config.get("num_threads", 4))
        seed = config.get("seed")
        self.seed = None if seed in (None, "") else int(seed)
        # 音色克隆：参考音路径（runtime 里 prompt_audio_path 优先于内置 voice）
        p = str(config.get("prompt_audio_path") or "").strip()
        self.prompt_audio_path = p if p and os.path.isfile(p) else None
        self._runtime = _get_runtime(self.model_dir, self.num_threads)

    def _synthesize(self, text):
        """生成 (waveform float32 [n, ch], sample_rate)。疑似截断时重试一次。"""
        cjk = _cjk_count(text)
        attempts = 2
        best = None
        best_dur = -1.0
        for i in range(attempts):
            seed = None if self.seed is None else self.seed + i
            t0 = time.perf_counter()
            with _GEN_LOCK:
                res = self._runtime.synthesize(
                    text=text,
                    voice=self.voice,
                    prompt_audio_path=self.prompt_audio_path,
                    streaming=True,
                    enable_wetext=False,
                    enable_normalize_tts_text=True,
                    do_sample=True,
                    sample_mode="fixed",
                    seed=seed,
                )
            waveform = np.asarray(res["waveform"], dtype=np.float32)
            sr = int(res["sample_rate"])
            dur = len(waveform) / float(sr) if sr else 0.0
            if dur > best_dur:
                best, best_dur = (waveform, sr, res), dur
            elapsed = time.perf_counter() - t0
            logger.bind(tag=TAG).info(
                f"MOSS-TTS-Nano 合成: {len(text)}字(汉字{cjk}) {dur:.2f}s音频 "
                f"耗时{elapsed:.2f}s RTF={(elapsed / dur if dur else 0.0):.2f} "
                f"voice={self.voice} seed={seed} chunks={len(res.get('text_chunks', []))}"
            )
            # 仅对中文为主的长句做截断检查；正常语速约 0.18~0.25s/汉字
            if cjk < 10 or dur >= cjk * 0.15:
                return waveform, sr
            logger.bind(tag=TAG).warning(
                f"MOSS-TTS-Nano 疑似截断（{cjk} 汉字只有 {dur:.2f}s），换种子重试"
            )
        return best[0], best[1]

    @staticmethod
    def _wav_bytes(waveform, sample_rate):
        """float32 [n, ch] -> 单声道 16bit WAV 字节。"""
        if waveform.ndim > 1:
            waveform = waveform.mean(axis=1)
        samples = np.clip(waveform, -1.0, 1.0)
        pcm = (samples * 32767.0).astype(np.int16).tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(int(sample_rate))
            w.writeframes(pcm)
        return buf.getvalue()

    async def text_to_speak(self, text, output_file):
        waveform, sr = self._synthesize(text)
        data = self._wav_bytes(waveform, sr)
        if output_file:
            os.makedirs(os.path.dirname(output_file), exist_ok=True)
            with open(output_file, "wb") as f:
                f.write(data)
            return None
        return data
