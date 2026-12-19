# 模型下载与放置清单

本仓库**不包含**大模型文件（体积大）。ASR / VAD 是基本对话必需；TTS 模型按你选择的引擎二选一即可。

所有路径相对于 `server/` 目录。

## 一键下载脚本（推荐）

在 `server/` 目录下运行：

```bash
./scripts/download_models.sh            # 必需：SenseVoiceSmall（Silero VAD 首次启动自动下载）
./scripts/download_models.sh --moss     # 另下 MOSS-TTS-Nano + Audio Tokenizer
./scripts/download_models.sh --kokoro   # 另下 Kokoro 多语种 TTS
./scripts/download_models.sh --all      # 全部下载
```

国内网络可加镜像：`HF_ENDPOINT=https://hf-mirror.com ./scripts/download_models.sh --moss`。
下面的表格和命令是手动方式，脚本只是把它们串起来。

| 模型 | 用途 | 放置目录 | 大小 | 来源 |
|------|------|----------|------|------|
| SenseVoiceSmall | 语音识别（ASR，FunASR） | `models/SenseVoiceSmall/` | ~894MB | [FunAudioLLM/SenseVoiceSmall](https://huggingface.co/FunAudioLLM/SenseVoiceSmall) / ModelScope `iic/SenseVoiceSmall` |
| Silero VAD | 语音活动检测（判断说没说完） | `models/snakers4_silero-vad/` | ~7MB | [snakers4/silero-vad](https://github.com/snakers4/silero-vad)；FunASR 首次启动也会自动下载 |
| MOSS-TTS-Nano ONNX | 本地 TTS 主模型（可选） | `models/MOSS-TTS-Nano-100M-ONNX/` | ~642MB | [OpenMOSS-Team/MOSS-TTS-Nano-100M-ONNX](https://huggingface.co/OpenMOSS-Team/MOSS-TTS-Nano-100M-ONNX)（Apache-2.0） |
| MOSS Audio Tokenizer ONNX | MOSS-TTS 配套编码器（可选） | `models/MOSS-Audio-Tokenizer-Nano-ONNX/` | ~86MB | [OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX](https://huggingface.co/OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX) |
| Kokoro 多语种 ONNX | 本地 TTS 备选（可选） | `models/kokoro-multi-lang-v1_1/` | ~408MB | [k2-fsa/sherpa-onnx tts-models](https://github.com/k2-fsa/sherpa-onnx/releases/tag/tts-models)（`kokoro-multi-lang-v1_1.tar.bz2`） / 原模型 [hexgrad/Kokoro-82M-v1.1-zh](https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh) |

> 只用云端 TTS（EdgeTTS 免 key）时**不需要**下载 MOSS / Kokoro；首次对话会使用 EdgeTTS。
> 使用 MOSS 时，`server/config.example.yaml` 里 `selected_module.TTS: MossNanoTTS`，并打开 `TTS.MossNanoTTS` 块。

## 手动下载命令示例

### 1. ASR：SenseVoiceSmall

```bash
cd server
# 方式 A：FunASR 首次启动自动下载到 models/SenseVoiceSmall（需要网络）
# 方式 B：ModelScope 手动下载
pip install -U modelscope
modelscope download --model iic/SenseVoiceSmall --local_dir models/SenseVoiceSmall
```

### 2. VAD：Silero

一般由 FunASR 首次运行自动拉取到 `models/snakers4_silero-vad`；也可以提前从 [snakers4/silero-vad](https://github.com/snakers4/silero-vad) 获取并放到该目录。目录内有 `silero_vad.onnx` / `silero_vad.jit` 即可。

### 3. 本地 TTS：MOSS-TTS-Nano（可选）

```bash
cd server
pip install -U huggingface_hub
huggingface-cli download OpenMOSS-Team/MOSS-TTS-Nano-100M-ONNX --local-dir models/MOSS-TTS-Nano-100M-ONNX
huggingface-cli download OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX --local-dir models/MOSS-Audio-Tokenizer-Nano-ONNX
```

国内网络可加 `HF_ENDPOINT=https://hf-mirror.com`。

### 4. 本地 TTS：Kokoro（可选）

```bash
cd server
wget https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/kokoro-multi-lang-v1_1.tar.bz2
tar xjf kokoro-multi-lang-v1_1.tar.bz2 -C models/
```

## 模型许可证

- SenseVoiceSmall / FunASR：按其模型与代码许可
- Silero VAD：MIT
- MOSS-TTS-Nano / MOSS-Audio-Tokenizer：Apache-2.0
- Kokoro / sherpa-onnx：Apache-2.0

模型文件不提交到 Git；`server/.gitignore` 已忽略 `models/`。
