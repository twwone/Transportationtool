#!/bin/bash
# 高鐵優惠監控每分鐘查一輪；Host 帶對外網址，Telegram 訊息裡的連結才會正確。金鑰走 stdin 不出現在 ps
set -euo pipefail
host=${PUBLIC_BASE_URL#https://}
printf 'url = "http://127.0.0.1:8080/api/thsr/tick?key=%s"\nheader = "Host: %s"\n' "$THSR_TICK_KEY" "$host" \
  | curl -sS -f -m 55 -o /dev/null -K -
