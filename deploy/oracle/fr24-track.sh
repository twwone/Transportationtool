#!/bin/bash
# 每 2 分鐘追蹤飛往 TPE 的亞航；密碼走 stdin 不出現在 ps
set -euo pipefail
printf 'url = "http://127.0.0.1:8080/api/fr24/track?token=%s"\n' "$PUSH_CRON_TOKEN" | curl -sS -f -m 90 -K -
