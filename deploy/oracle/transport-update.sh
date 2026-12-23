#!/bin/bash
# GitHub main 有新 commit 才更新；語法檢查沒過就退回原版，不重啟
set -euo pipefail
cd /opt/transport/app
git fetch -q origin main
old=$(git rev-parse HEAD); new=$(git rev-parse origin/main)
[ "$old" = "$new" ] && exit 0
git reset -q --hard "$new"
if ! /opt/transport/venv/bin/python -c 'import ast; ast.parse(open("app.py").read())'; then
  git reset -q --hard "$old"; echo "語法錯誤，保留 $old"; exit 1
fi
git diff --quiet "$old" "$new" -- requirements.txt || /opt/transport/venv/bin/pip -q install -r requirements.txt
systemctl restart transport
echo "已更新 ${old:0:7} -> ${new:0:7}"
