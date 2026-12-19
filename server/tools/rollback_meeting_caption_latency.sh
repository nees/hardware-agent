#!/bin/sh
# 回滚「实时字幕延迟 v2」改动（2026-12-15 19:40 修复现场实测反馈）。
#
# 改动内容：
#   1. core/meeting/segment.py —— StreamVad 改用原始概率判停顿（原来用迟滞，
#      导致整场会一次切句都没触发，字幕全靠 5 秒硬切）
#   2. core/meeting/session.py —— 停顿切句 / 静音冲刷而不是丢弃 / 硬切 3 秒 /
#      状态行限流 / 后台 worker（收音频不阻塞）
#
# 用法：
#   sh tools/rollback_meeting_caption_latency.sh          # 还原两个文件
#   sh tools/rollback_meeting_caption_latency.sh --purge  # 顺带移走新测试
#
# 更快的临时回退（不动文件）：给服务加环境变量
#   MEETING_MAX_UTT=20 MEETING_IDLE_FLUSH=30
# 然后 launchctl kickstart -k gui/$(id -u)/ai.xiaozhi.server
set -e
cd "$(dirname "$0")/.."

SES_BAK="core/meeting/session.py.bak.20261215193534"
SES_SHA="faf0b6823d08f83d5f623fd5cce256e48153df66275e54b95609417b2193a05c"
SEG_BAK="core/meeting/segment.py.bak.20261215190500"
SEG_SHA="cff85215d4acd56644cec1021a301cc65acead5d88beba5605d8b3daacb0bcf8"

for f in "$SES_BAK" "$SEG_BAK"; do
  if [ ! -f "$f" ]; then
    echo "找不到备份：$f"
    exit 1
  fi
done

cp -p "$SES_BAK" core/meeting/session.py
cp -p "$SEG_BAK" core/meeting/segment.py
echo "已还原 core/meeting/session.py 与 core/meeting/segment.py"

if [ "$1" = "--purge" ] && [ -f tests/core/test_meeting_stream_latency.py ]; then
  mv tests/core/test_meeting_stream_latency.py tests/core/test_meeting_stream_latency.py.removed
  echo "已移走 tests/core/test_meeting_stream_latency.py -> .removed"
fi

NEW_SES=$(shasum -a 256 core/meeting/session.py | awk '{print $1}')
NEW_SEG=$(shasum -a 256 core/meeting/segment.py | awk '{print $1}')
if [ "$NEW_SES" = "$SES_SHA" ]; then
  echo "校验通过：session.py sha256 一致"
else
  echo "警告：session.py sha256 不一致！当前 $NEW_SES"
  exit 1
fi
if [ "$NEW_SEG" = "$SEG_SHA" ]; then
  echo "校验通过：segment.py sha256 一致"
else
  echo "警告：segment.py sha256 不一致！当前 $NEW_SEG"
  exit 1
fi

python3 -c "import ast; ast.parse(open('core/meeting/session.py', encoding='utf-8').read()); ast.parse(open('core/meeting/segment.py', encoding='utf-8').read()); print('语法检查通过')"
echo "记得重启服务：launchctl kickstart -k gui/$(id -u)/ai.xiaozhi.server"
