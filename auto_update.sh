#!/bin/bash
# GitHub 브랜치에 새 코드가 올라오면 서버에 자동 반영하고 봇을 재시작한다.
#   설치(한 번만):  sudo bash auto_update.sh install
#   해제:          sudo bash auto_update.sh uninstall
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="hjt070516-create/binance-alert"
BRANCH="${AUTO_UPDATE_BRANCH:-claude/loss-fix-3coins}"
FILES="autotrade.py binance_alert.py trend_bot.py"
LOG="$DIR/auto_update.log"

if [ "${1:-}" = "install" ]; then
  echo "*/5 * * * * root AUTO_UPDATE_BRANCH=$BRANCH bash $DIR/auto_update.sh >/dev/null 2>&1" > /etc/cron.d/autotrade-update
  chmod 644 /etc/cron.d/autotrade-update
  echo "✅ 자동 반영 설치 완료: 5분마다 '$BRANCH' 브랜치를 확인합니다. 기록: $LOG"
  exit 0
fi
if [ "${1:-}" = "uninstall" ]; then
  rm -f /etc/cron.d/autotrade-update
  echo "자동 반영을 껐습니다."
  exit 0
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
changed=""
for f in $FILES; do
  curl -fsSL --max-time 30 "https://raw.githubusercontent.com/$REPO/$BRANCH/$f?t=$(date +%s)" -o "$TMP/$f" || exit 0
  if ! cmp -s "$TMP/$f" "$DIR/$f"; then changed="$changed $f"; fi
done
[ -z "$changed" ] && exit 0

# 새 코드가 문법 오류 없이 불러와지는지 먼저 확인 (실패하면 반영하지 않음)
if ! (cd "$TMP" && python3 -c "import binance_alert, autotrade, trend_bot" 2>>"$LOG"); then
  echo "[$(date '+%F %T')] ❌ 새 코드 검사 실패 → 반영 안 함:$changed" >> "$LOG"
  exit 0
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
for f in $changed; do
  if [ -f "$DIR/$f" ]; then cp "$DIR/$f" "$DIR/$f.bak-$STAMP"; fi
  install -m 644 -o "$(stat -c %U "$DIR")" "$TMP/$f" "$DIR/$f"
done
systemctl restart autotrade
echo "[$(date '+%F %T')] ✅ 반영 + 재시작:$changed (백업 *.bak-$STAMP)" >> "$LOG"
