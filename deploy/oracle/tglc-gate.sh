#!/bin/bash
# 照片下載器網頁入口開關（只動 tailnet 的 443，不碰交通助理的 8443，也不停下載）
# 由 tglc.socket 觸發：讀一行 on／off／status，回一行目前狀態 on／off
set -euo pipefail
is_on() { tailscale serve status --json | python3 -Ic '
import json,sys
w=(json.load(sys.stdin) or {}).get("Web") or {}
sys.exit(0 if any(k.endswith(":443") for k in w) else 1)'; }
read -r -t 5 act
case "$act" in
  on)  is_on || tailscale serve --bg --https=443 http://127.0.0.1:3000 >/dev/null 2>&1 ;;
  off) ! is_on || tailscale serve --https=443 off >/dev/null 2>&1 ;;
  status) ;;
  *) echo error; exit 0 ;;
esac
is_on && echo on || echo off
