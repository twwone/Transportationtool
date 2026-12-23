#!/bin/bash
# 補填 API 金鑰：輸入不會顯示，直接按 Enter 跳過（保留原值）。用法：sudo transport-keys
set -euo pipefail
F=/etc/transport/env; umask 077
items=(
  "BARK_KEY|Bark 推播 key"
  "TELEGRAM_BOT_TOKEN|Telegram 機器人 token"
  "TELEGRAM_CHAT_ID|Telegram 聊天室 ID"
  "TDX_CLIENT_ID|TDX Client ID（捷運、TIAS）"
  "TDX_CLIENT_SECRET|TDX Client Secret"
  "CWA_API_KEY|中央氣象署 key（天氣）"
  "GEMINI_API_KEY|Gemini key（翻譯、圖片解析）"
  "IMAGEKIT_PRIVATE_KEY|ImageKit private key（分享上傳）"
  "ADMIN_PIN|管理員 PIN"
  "V_PIN|收藏庫 PIN"
)
for it in "${items[@]}"; do
  k=${it%%|*}; now="未設定"; grep -q "^$k=." "$F" && now="已設定"
  read -rsp "${it#*|}（$now）：" v || true; echo
  v=$(printf %s "$v" | tr -d '[:space:]"')
  [ -z "$v" ] && continue
  t=$(mktemp /etc/transport/env.XXXXXX)
  grep -v "^$k=" "$F" > "$t" || true
  printf '%s=%s\n' "$k" "$v" >> "$t"; mv "$t" "$F"
done
systemctl restart transport; sleep 4
set -a; . "$F"; set +a
if [ -n "${TELEGRAM_BOT_TOKEN:-}" ]; then
  echo "設定 Telegram 按鈕回呼："
  printf 'url = "http://127.0.0.1:8080/api/thsr/tg-setup?force=1&key=%s"\nheader = "Host: %s"\n' "$THSR_TICK_KEY" "${PUBLIC_BASE_URL#https://}" \
    | curl -sS -m 30 -K - | grep -o '"ok":[a-z]*' || true
fi
echo "目前狀態："; for it in "${items[@]}"; do k=${it%%|*}; grep -q "^$k=." "$F" && echo "  已設定  ${it#*|}" || echo "  未設定  ${it#*|}"; done
