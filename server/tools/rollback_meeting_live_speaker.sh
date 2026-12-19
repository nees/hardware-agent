#!/bin/sh
# 回滚「实时说话人标注」改动（2026-12-14 接入实时链路）。
#
# 用法：
#   sh tools/rollback_meeting_live_speaker.sh            # 只还原 session.py（功能回到接入前）
#   sh tools/rollback_meeting_live_speaker.sh --purge    # 顺带移走新模块/新测试，并还原 roster.py
#
# 另有更快的临时回退：不停服务，改环境变量 MEETING_LIVE_SPEAKER=0 再重启，
# 实时链路立刻退回「不显示发言人」，不动任何文件。
set -e
cd "$(dirname "$0")/.."

BAK="core/meeting/session.py.bak.20261214204233"
ORIG_SHA="3e72cded02c9d4fa40bf5d17bce3e45c7b5086c1d428757d08b8dfa9077a3fd8"
ROSTER_BAK="core/meeting/roster.py.bak.20261214205103"
ROSTER_SHA="181cbaf9bb2dc48b80163f0e97b1166ffe8af457c2696abb18e3492a889dbc87"

if [ ! -f "$BAK" ]; then
  echo "找不到备份：$BAK"
  exit 1
fi

cp -p "$BAK" core/meeting/session.py
echo "已还原 core/meeting/session.py"

if [ "$1" = "--purge" ]; then
  if [ -f core/meeting/live_speaker.py ]; then
    mv core/meeting/live_speaker.py core/meeting/live_speaker.py.removed
    echo "已移走 core/meeting/live_speaker.py -> .removed"
  fi
  if [ -f tests/core/test_meeting_live_speaker.py ]; then
    mv tests/core/test_meeting_live_speaker.py tests/core/test_meeting_live_speaker.py.removed
    echo "已移走 tests/core/test_meeting_live_speaker.py -> .removed"
  fi
  if [ -f "$ROSTER_BAK" ]; then
    cp -p "$ROSTER_BAK" core/meeting/roster.py
    echo "已还原 core/meeting/roster.py（去掉 extract_self_names）"
  fi
fi

NEW_SHA=$(shasum -a 256 core/meeting/session.py | awk '{print $1}')
if [ "$NEW_SHA" = "$ORIG_SHA" ]; then
  echo "校验通过：session.py sha256 与改动前一致（$ORIG_SHA）"
else
  echo "警告：session.py sha256 不一致！当前 $NEW_SHA，期望 $ORIG_SHA"
  exit 1
fi

if [ "$1" = "--purge" ] && [ -f "$ROSTER_BAK" ]; then
  R_SHA=$(shasum -a 256 core/meeting/roster.py | awk '{print $1}')
  if [ "$R_SHA" = "$ROSTER_SHA" ]; then
    echo "校验通过：roster.py sha256 与改动前一致"
  else
    echo "警告：roster.py sha256 不一致！当前 $R_SHA，期望 $ROSTER_SHA"
    exit 1
  fi
fi

python3 -c "import ast; ast.parse(open('core/meeting/session.py', encoding='utf-8').read()); print('session.py 语法检查通过')"
if [ -f core/meeting/roster.py ]; then
  python3 -c "import ast; ast.parse(open('core/meeting/roster.py', encoding='utf-8').read()); print('roster.py 语法检查通过')"
fi