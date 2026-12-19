# -*- coding: utf-8 -*-
"""X-ASR 流式识别（会议 partial 层）。

跟其它 ASR provider 不同，这个是**流式**的：每条连接一个 stream，
只喂新增音频，不重解已识别的部分。

为什么需要它
------------
生产 partial 路径（core/meeting/session.py::_process_partial）每 0.4 秒
把**累积缓冲区整段**重新喂给离线模型解码一次 —— 音频越长，解码越慢，
是 O(n^2)。换成 X-ASR 增量解码后，每拍只喂新增的那一小段。

实测（2026-12-16，真实会议录音 205.3s，13 个生产话轮）：

    累积重解 (FunASR SenseVoiceSmall)   每拍 p50 0.39s / p90 0.69s / max 0.77s
    增量解码 (X-ASR 480ms greedy)        每拍 p50 0.013s / p90 0.014s / max 0.038s

质量：逐句 CER 0.1362（X-ASR）vs 0.0042（SenseVoice）。
**这个 provider 只负责实时 partial，最终定稿仍走 FunASR SenseVoiceSmall。**

坑（都是实测踩出来的）
----------------------
1. `modeling_unit='bpe'` 单独传会**段错误**（exit 139，整个进程死，
   不是 Python 异常）。sherpa-onnx 1.13.8 上必须同时传 `bpe_vocab`。
2. `bpe_vocab` 文件格式是**每行 "token score"**（不能只写 token）。
3. 配好上面两个之后，`hotwords_file` 可以直接写**普通中文**，
   由 BPE 编码器自动切分，不用手写 "▁杨 ▁帆" 这种 token 序列。
4. `hotwords_file` **不能有注释行**：sherpa-onnx 解析器对行首 token 做
   `stof`，遇到 `#` 直接抛 ValueError，模型整个加载不了。
5. `sherpa_onnx.OnlineStream` 本身**没有** `reset()`；重开流要用
   `recognizer.reset(stream)`（两个版本都有）。
6. endpoint detection 是 `recognizer.is_endpoint(stream)`，同样不在 stream 上。
   **但 1.13.8 上它不可用于切句** —— 它的「静音」= decoder 连续吐 blank 的
   帧数，不是声学静音，中文 BPE transducer 正常说话时也频繁吐 blank。
   实测误切率 16–100%，全面劣于现有 VAD。详见 core/meeting/pause_detect.py。
7. `get_result_all()` 返回的对象**没有** `num_trailing_blanks`（1.13.8 Python 层
   没暴露），但**有** `timestamps` —— 逐 token 的时间戳，这是「模型停顿」
   检测的输入。
"""

import os
import threading

import numpy as np

from config.logger import setup_logging

TAG = __name__
logger = setup_logging()

SR = 16000

# recognizer 是进程内共享的。sherpa-onnx 没承诺 OnlineRecognizer 在多线程下
# 并发调用是安全的（不同 stream 也一样），这里用一把锁把「喂音频 + 解码 +
# 取结果」串起来。单人会议场景下每次只有一条连接在跑，锁基本不产生竞争。
_DECODE_LOCK = threading.Lock()

# core/providers/asr/ -> core/providers -> core -> 仓库根
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

# 模型目录：默认放在仓库 models/ 下，.gitignore 已忽略 models/sherpa-onnx*
DEFAULT_MODEL_DIR = os.path.join(_REPO_ROOT, "models", "sherpa-onnx-x-asr-480ms")

# 热词文件：普通中文，一行一个词，不要注释行
DEFAULT_HOTWORDS = os.path.join(_REPO_ROOT, "models", "x-asr-hotwords.txt")

# bpe_vocab 文件：由 tokens.txt 生成，格式 "token score"
DEFAULT_BPE_VOCAB = os.path.join(_REPO_ROOT, "models", "x-asr-bpe-vocab.txt")


class XAsrStreamer:
    """进程内共享的 X-ASR recognizer。

    模型只加载一次。recognizer 本身不是线程安全的，但
    `decode_stream` 每次配一个独立的 stream 是安全的 ——
    调用方不要共用同一个 stream。
    """

    _instance = None
    _lock = threading.Lock()

    @classmethod
    def get(cls, model_dir=None, hotwords=None, bpe_vocab=None,
            num_threads=2, decoding_method=None, enable_endpoint=False,
            rule1=0.8, rule2=0.4, rule3=10.0):
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls._build(
                    model_dir or DEFAULT_MODEL_DIR,
                    hotwords if hotwords is not None else DEFAULT_HOTWORDS,
                    bpe_vocab if bpe_vocab is not None else DEFAULT_BPE_VOCAB,
                    num_threads, decoding_method,
                    enable_endpoint, rule1, rule2, rule3)
            return cls._instance

    @classmethod
    def reset(cls):
        with cls._lock:
            cls._instance = None

    @classmethod
    def _build(cls, model_dir, hotwords, bpe_vocab, num_threads,
               decoding_method, enable_endpoint, rule1, rule2, rule3):
        import sherpa_onnx

        needed = ["encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx",
                  "tokens.txt"]
        for name in needed:
            path = os.path.join(model_dir, name)
            if not os.path.isfile(path):
                raise FileNotFoundError(
                    "X-ASR 模型文件缺失: %s（目录 %s）" % (path, model_dir))

        kw = {}
        hotwords_file = hotwords
        if hotwords_file and os.path.isfile(hotwords_file):
            # 普通中文热词 + BPE 编码器自动切分。
            # 下面两个必须成对出现：只传 modeling_unit 在 1.13.8 上会 segfault。
            vocab_file = bpe_vocab
            if vocab_file and os.path.isfile(vocab_file):
                kw["hotwords_file"] = hotwords_file
                kw["hotwords_score"] = 2.0
                kw["bpe_vocab"] = vocab_file
                kw["modeling_unit"] = "bpe"
            else:
                # 没有词表就退回「手写 token 序列」的热词文件。
                logger.bind(tag=TAG).warning(
                    "bpe_vocab 不存在 (%s)，热词按 token 序列解析: %s" % (
                        vocab_file, hotwords_file))
                kw["hotwords_file"] = hotwords_file
                kw["hotwords_score"] = 2.0
            decoding_method = decoding_method or "modified_beam_search"
        else:
            decoding_method = decoding_method or "greedy_search"

        if enable_endpoint:
            # 注意：1.13.8 的 Python API 只认这三个参数，没有
            # rule*_min_utterance_length。留着是因为万一以后要用 endpoint
            # 做实验，但生产切句不用它（见 pause_detect.py 的说明）。
            kw["enable_endpoint_detection"] = True
            kw["rule1_min_trailing_silence"] = rule1
            kw["rule2_min_trailing_silence"] = rule2
            kw["rule3_min_utterance_length"] = rule3

        rec = sherpa_onnx.OnlineRecognizer.from_transducer(
            encoder=os.path.join(model_dir, "encoder.int8.onnx"),
            decoder=os.path.join(model_dir, "decoder.onnx"),
            joiner=os.path.join(model_dir, "joiner.int8.onnx"),
            tokens=os.path.join(model_dir, "tokens.txt"),
            num_threads=num_threads,
            provider="cpu",
            decoding_method=decoding_method,
            debug=False,
            **kw)
        logger.bind(tag=TAG).info(
            "X-ASR recognizer 已加载: %s (decoding=%s, hotwords=%s)" % (
                model_dir, decoding_method, bool(kw.get("hotwords_file"))))
        return rec


class XAsrSession:
    """单条连接的流式识别会话。

    用法::

        sess = XAsrSession()
        sess.feed_bytes(pcm)   # 只喂新增音频
        text = sess.text()     # 当前累计识别结果
        sess.reset()           # 一句说完，重新开流
    """

    def __init__(self, model_dir=None, hotwords=None, bpe_vocab=None,
                 num_threads=2, decoding_method=None,
                 enable_endpoint=False):
        self.rec = XAsrStreamer.get(
            model_dir=model_dir, hotwords=hotwords, bpe_vocab=bpe_vocab,
            num_threads=num_threads, decoding_method=decoding_method,
            enable_endpoint=enable_endpoint)
        self.stream = self.rec.create_stream()
        self._fed = 0        # 已经喂进去的采样点数
        self._last = ""
        self._ts = []        # 逐 token 的时间戳（相对本流起点，秒）

    # ---- 音频 ----
    def feed_bytes(self, pcm: bytes):
        """喂一段新的 int16 PCM（单声道 16k）。"""
        if not pcm:
            return
        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        self.feed_array(x)

    def feed_array(self, x):
        if x is None or len(x) == 0:
            return
        buf = np.ascontiguousarray(x, dtype=np.float32)
        with _DECODE_LOCK:
            self.stream.accept_waveform(SR, buf)
            while self.rec.is_ready(self.stream):
                self.rec.decode_stream(self.stream)
        self._fed += len(x)

    # ---- 输出 ----
    def text(self) -> str:
        """当前累计结果（partial 用来上屏的就是它）。"""
        try:
            with _DECODE_LOCK:
                t = self.rec.get_result(self.stream)
        except Exception as e:
            logger.bind(tag=TAG).error("X-ASR get_result 失败: %s" % e)
            return self._last
        if t:
            self._last = t
        return self._last

    def timestamps(self):
        """当前所有 token 的时间戳（秒，相对本流起点）。

        这是「模型停顿」检测的输入：两个 token 之间的时间差 = 模型认为
        「这里没有可发的字」。1.13.8 的 Python 层没暴露 num_trailing_blanks，
        但 timestamps 是有的（见 pause_detect.py）。
        """
        try:
            with _DECODE_LOCK:
                r = self.rec.get_result_all(self.stream)
                return [float(x) for x in r.timestamps]
        except Exception as e:
            logger.bind(tag=TAG).warning(
                "X-ASR get_result_all 失败: %s" % e)
            return list(self._ts)

    def is_endpoint(self) -> bool:
        """是否检测到一句话结束（需要建 recognizer 时开 enable_endpoint）。

        **生产切句不用这个** —— 见 pause_detect.py：1.13.8 上它的误切率
        16–100%，劣于现有 VAD。这里留着只是为了能做对比实验。
        """
        try:
            with _DECODE_LOCK:
                return bool(self.rec.is_endpoint(self.stream))
        except Exception:
            return False

    # ---- 生命周期 ----
    def reset(self):
        """一句说完：重置流。

        注意 reset 挂在 recognizer 上（`rec.reset(stream)`），
        `OnlineStream` 本身没有 reset 方法。
        """
        try:
            with _DECODE_LOCK:
                self.rec.reset(self.stream)
        except Exception as e:
            logger.bind(tag=TAG).warning("X-ASR reset 失败，改用新建流: %s" % e)
            self.stream = self.rec.create_stream()
        self._fed = 0
        self._last = ""
        self._ts = []

    @property
    def fed_samples(self) -> int:
        return self._fed
