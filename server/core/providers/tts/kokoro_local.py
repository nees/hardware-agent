# -*- coding: utf-8 -*-
"""本地 Kokoro 多语种 TTS（sherpa-onnx OfflineTts）。

2026-12-16 实测（M4 / 16GB / CPU 4 线程，见 /tmp/ab/tts_kokoro_3b.json）：
  - 模型加载 ~0.40s（进程内只加载一次，多连接共享同一个 OfflineTts）
  - RTF 0.21~0.30（比实时快 3~5 倍）
  - 「你好。」0.20s 出声；「今天天气怎么样？」0.41s；21 字句子 ~1.0s

注意：sherpa-onnx 1.13.8 的 `generate(..., callback=...)` 有坑 —— 带 callback 时
文本按逗号切开后只合成并返回**第一段**（「你好，我是小智，很高兴为你服务。」只出
「你好。」）。所以这里**不带 callback**，整句一次性合成。

模型目录 models/kokoro-multi-lang-v1_1：
  model.onnx / voices.bin / tokens.txt / espeak-ng-data / dict /
  lexicon-zh.txt / date-zh.fst / number-zh.fst / phone-zh.fst
"""
import io
import os
import threading
import time
import wave

import numpy as np
import sherpa_onnx

from config.logger import setup_logging
from core.providers.tts.base import TTSProviderBase

TAG = __name__
logger = setup_logging()


def _repo_root():
    # core/providers/tts/kokoro_local.py -> repo root
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))


def _resolve_model_dir(model_dir):
    if not os.path.isabs(model_dir):
        cand = os.path.join(_repo_root(), model_dir)
        if os.path.isdir(cand):
            return cand
    return os.path.abspath(model_dir)


_MODEL_LOCK = threading.Lock()
_GEN_LOCK = threading.Lock()   # sherpa OfflineTts 不保证线程安全，生成时串行
_MODEL_CACHE = {}


def _load_model(model_dir, num_threads):
    t0 = time.perf_counter()
    cfg = sherpa_onnx.OfflineTtsConfig(
        model=sherpa_onnx.OfflineTtsModelConfig(
            kokoro=sherpa_onnx.OfflineTtsKokoroModelConfig(
                model=os.path.join(model_dir, "model.onnx"),
                voices=os.path.join(model_dir, "voices.bin"),
                tokens=os.path.join(model_dir, "tokens.txt"),
                data_dir=os.path.join(model_dir, "espeak-ng-data"),
                dict_dir=os.path.join(model_dir, "dict"),
                lexicon=os.path.join(model_dir, "lexicon-zh.txt"),
            ),
            provider="cpu",
            num_threads=int(num_threads),
            debug=False,
        ),
        rule_fsts=",".join(
            os.path.join(model_dir, f)
            for f in ("date-zh.fst", "number-zh.fst", "phone-zh.fst")
        ),
        max_num_sentences=1,
    )
    tts = sherpa_onnx.OfflineTts(cfg)
    logger.bind(tag=TAG).info(
        f"Kokoro 本地 TTS 加载完成: {model_dir} "
        f"({round((time.perf_counter() - t0) * 1000)}ms, threads={num_threads})"
    )
    return tts


def _get_model(model_dir, num_threads):
    key = (model_dir, int(num_threads))
    with _MODEL_LOCK:
        tts = _MODEL_CACHE.get(key)
        if tts is None:
            tts = _load_model(model_dir, num_threads)
            _MODEL_CACHE[key] = tts
        return tts


class TTSProvider(TTSProviderBase):
    # 语速：设备端 ttsRate(-100~100) -> speed 0.5~2.0，基准 1.0
    TTS_PARAM_CONFIG = [
        ("ttsRate", "speed", 0.5, 2.0, 1.0, float),
    ]

    def __init__(self, config, delete_audio_file):
        super().__init__(config, delete_audio_file)
        self.audio_file_type = "wav"

        model_dir = str(config.get("model_dir") or "models/kokoro-multi-lang-v1_1")
        self.model_dir = _resolve_model_dir(model_dir)
        onnx_path = os.path.join(self.model_dir, "model.onnx")
        if not os.path.isfile(onnx_path):
            raise FileNotFoundError(
                f"Kokoro 本地 TTS 模型不存在: {onnx_path}（model_dir={model_dir}）"
            )

        self.sid = int(config.get("sid", 3))
        self.speed = float(config.get("speed", 1.0))
        self.num_threads = int(config.get("num_threads", 4))
        self._apply_percentage_params(config)

        self._tts = _get_model(self.model_dir, self.num_threads)

    def _synth_wav(self, text):
        """文本 -> WAV 字节（24kHz / 16bit / 单声道）。"""
        with _GEN_LOCK:
            audio = self._tts.generate(text, sid=self.sid, speed=self.speed)
        samples = np.asarray(audio.samples, dtype=np.float32)
        if samples.size == 0:
            return b""
        samples = np.clip(samples, -1.0, 1.0)
        pcm = (samples * 32767.0).astype(np.int16).tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(int(audio.sample_rate))
            w.writeframes(pcm)
        return buf.getvalue()

    async def text_to_speak(self, text, output_file):
        wav_bytes = self._synth_wav(text)
        if output_file:
            os.makedirs(os.path.dirname(output_file), exist_ok=True)
            with open(output_file, "wb") as f:
                f.write(wav_bytes)
            return None
        return wav_bytes
