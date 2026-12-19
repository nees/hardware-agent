#!/bin/sh
# 回滚「X-ASR 接管会议实时 partial」改动（2026-12-16）。
#
# 改动内容：
#   1. core/meeting/session.py —— 新增 MEETING_PARTIAL_ASR 开关 + _xasr_partial()
#      + _partial_text() + _warmup_xasr()，partial 改成可选走 X-ASR 增量解码。
#   2. core/providers/asr/sherpa_stream_local.py —— 新增 X-ASR 流式 provider。
#   3. .gitignore —— 忽略 models/x-asr-bpe-vocab.txt。
#
# 注意：本次**只**新增默认关闭的分支（MEETING_PARTIAL_ASR 默认 fun），
# 所以最省事的回退根本不用跑这个脚本：把 MEETING_PARTIAL_ASR 设回 fun
# 或直接删掉这个环境变量就行。
#
# 用法：
#   sh tools/rollback_meeting_partial_xasr.sh          # 还原 session.py
#   sh tools/rollback_meeting_partial_xasr.sh --purge  # 顺带移走新加的文件
#
# 还原后记得重启服务：
#   launchctl kickstart -k gui/$(id -u)/ai.xiaozhi.server
set -e
cd "$(dirname "$0")/.."

SES_BAK="core/meeting/session.py.bak.20261216082000"
SES_SHA="fe5104548a3b7e2948471a0c7f14ea9adec493ddee7118c9f857f5332a7c1142"

if [ ! -f "$SES_BAK" ]; then
  echo "找不到备份：$SES_BAK"
  exit 1
fi

cp -p "$SES_BAK" core/meeting/session.py
echo "已还原 core/meeting/session.py"

if [ "$1" = "--purge" ]; then
  for f in core/providers/asr/sherpa_stream_local.py \
           tests/core/test_meeting_partial_xasr.py; do
    if [ -f "$f" ]; then
      mv "$f" "$f.removed"
      echo "已移走 $f -> .removed"
    fi
  done
fi

NEW_SES=$(shasum -a 256 core/meeting/session.py | awk '{print $1}')
if [ "$NEW_SES" = "$SES_SHA" ]; then
  echo "校验通过：session.py sha256 一致"
else
  echo "警告：session.py sha256 不一致！当前 $NEW_SES"
  exit 1
fi

python3 -c "import ast; ast.parse(open('core/meeting/session.py', encoding='utf-8').read()); print('语法检查通过')"
echo "记得重启服务：launchctl kickstart -k gui/$(id -u)/ai.xiaozhi.server"
