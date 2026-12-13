#!/usr/bin/env bash
# macOS / Linux 啟動
cd "$(dirname "$0")"
if [ ! -f .installed ]; then
  echo "第一次執行，安裝套件中…"
  python3 -m pip install -r requirements.txt && python3 -m playwright install chromium && touch .installed || exit 1
fi
python3 app.py
