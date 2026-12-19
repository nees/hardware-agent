#!/usr/bin/env bash
# 下载 hardware-agent 需要的模型文件（默认只下载必需的 ASR 模型）。
# 用法（在 server/ 目录下）：
#   ./scripts/download_models.sh            # ASR：SenseVoiceSmall
#   ./scripts/download_models.sh --moss     # 另下 MOSS-TTS-Nano + Audio Tokenizer
#   ./scripts/download_models.sh --kokoro   # 另下 Kokoro 多语种 TTS
#   ./scripts/download_models.sh --all      # 全部下载
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVER_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$SERVER_DIR"

if [ -x ".venv/bin/python" ]; then
  PY="$SERVER_DIR/.venv/bin/python"
  BIN="$SERVER_DIR/.venv/bin"
else
  PY="${PYTHON:-python3}"
  BIN="$(dirname "$("$PY" -c 'import sys; print(sys.executable)')")"
fi

DO_ASR=1
DO_MOSS=0
DO_KOKORO=0
for arg in "$@"; do
  case "$arg" in
    --moss) DO_MOSS=1 ;;
    --kokoro) DO_KOKORO=1 ;;
    --all) DO_MOSS=1; DO_KOKORO=1 ;;
    -h|--help)
      sed -n '2,7p' "$0"
      exit 0
      ;;
    *)
      echo "未知参数: $arg（可用 --moss / --kokoro / --all）" >&2
      exit 2
      ;;
  esac
done

mkdir -p models
say() { printf '\n==> %s\n' "$*"; }

if [ "$DO_ASR" = 1 ]; then
  if [ -f "models/SenseVoiceSmall/model.pt" ]; then
    say "SenseVoiceSmall 已存在，跳过"
  else
    say "下载 ASR 模型 SenseVoiceSmall（~894MB）"
    "$PY" -m pip install -q -U modelscope
    if [ -x "$BIN/modelscope" ]; then
      "$BIN/modelscope" download --model iic/SenseVoiceSmall --local_dir models/SenseVoiceSmall
    else
      "$PY" -m modelscope download --model iic/SenseVoiceSmall --local_dir models/SenseVoiceSmall
    fi
  fi
  say "Silero VAD 说明"
  echo "Silero VAD（~7MB）通常由 FunASR 首次启动自动下载到 models/snakers4_silero-vad/；"
  echo "如自动下载失败，请按 docs/MODELS.md 手动放置 silero_vad.onnx / silero_vad.jit。"
fi

if [ "$DO_MOSS" = 1 ]; then
  say "下载 MOSS-TTS-Nano ONNX（~642MB）"
  "$PY" -m pip install -q -U huggingface_hub
  if [ -x "$BIN/hf" ]; then
    HFCLI="$BIN/hf"
  else
    HFCLI="$BIN/huggingface-cli"
  fi
  "$HFCLI" download OpenMOSS-Team/MOSS-TTS-Nano-100M-ONNX --local-dir models/MOSS-TTS-Nano-100M-ONNX
  say "下载 MOSS Audio Tokenizer（~86MB）"
  "$HFCLI" download OpenMOSS-Team/MOSS-Audio-Tokenizer-Nano-ONNX --local-dir models/MOSS-Audio-Tokenizer-Nano-ONNX
fi

if [ "$DO_KOKORO" = 1 ]; then
  if [ -d "models/kokoro-multi-lang-v1_1" ]; then
    say "Kokoro 已存在，跳过"
  else
    say "下载 Kokoro 多语种 TTS（~408MB）"
    URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/kokoro-multi-lang-v1_1.tar.bz2"
    if command -v curl >/dev/null 2>&1; then
      curl -L --fail --retry 2 -o models/kokoro-multi-lang-v1_1.tar.bz2 "$URL"
    else
      wget -O models/kokoro-multi-lang-v1_1.tar.bz2 "$URL"
    fi
    tar xjf models/kokoro-multi-lang-v1_1.tar.bz2 -C models/
    rm -f models/kokoro-multi-lang-v1_1.tar.bz2
  fi
fi

say "完成，模型目录："
du -sh models/* 2>/dev/null || true
