#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# AutoTrade 一鍵補下載 1 分鐘 (1M) 精準微結構回測數據腳本
# 說明：自動透過雲端 24/7 主機 (IBKR Gateway Port 4004) 分段拉取 ES 1 分鐘 K 線，
#       完成巴拿馬換月對齊後自動同步回本機 data/ibkr_cache/ES_1m.csv。
# 注意：請於 CME 開市時段執行（美東週日 18:00 ~ 週五 17:00，避開 IBKR 週末維護）。
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
SSH_KEY="$PROJECT_DIR/.ssh_keys/ibkr_vm_ed25519"
VM_HOST="larrywong69@ib-autotrade-69.taila3a5ef.ts.net"
START_DATE="${1:-2025-01-01}"
END_DATE="${2:-$(date +%Y-%m-%d)}"

echo "🚀 準備補下載 ES 1 分鐘 (1M) 真實微結構歷史數據 ($START_DATE ~ $END_DATE)..."

if [ -f "$SSH_KEY" ]; then
  echo "📡 使用雲端主機 IBKR Gateway (Port 4004) 執行分段下載..."
  scp -i "$SSH_KEY" -o ConnectTimeout=8 "$PROJECT_DIR/backtest/ibkr_history_downloader.py" \
    "$VM_HOST:/home/larrywong69/ibkr_paper_trading/backtest/ibkr_history_downloader.py"

  ssh -i "$SSH_KEY" -o ConnectTimeout=8 "$VM_HOST" \
    "cd /home/larrywong69/ibkr_paper_trading && ./venv/bin/python3 -u backtest/ibkr_history_downloader.py --symbol ES --timeframe 1m --start $START_DATE --end $END_DATE --port 4004"

  echo "📥 正在將 ES_1m.csv 同步回本機 data/ibkr_cache/..."
  scp -i "$SSH_KEY" -o ConnectTimeout=8 \
    "$VM_HOST:/home/larrywong69/ibkr_paper_trading/data/ibkr_cache/ES_1m.csv" \
    "$PROJECT_DIR/data/ibkr_cache/ES_1m.csv"
  echo "✅ 1 分鐘數據補下載完成！回測引擎將自動優先啟用 1M 逐分鐘精準撮合。"
else
  echo "🖥️ 未偵測到雲端密鑰，改用本機 IBKR Gateway / TWS 執行下載..."
  cd "$PROJECT_DIR"
  ./.venv/bin/python -u backtest/ibkr_history_downloader.py --symbol ES --timeframe 1m --start "$START_DATE" --end "$END_DATE"
fi
