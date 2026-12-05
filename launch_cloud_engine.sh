#!/bin/bash
set -e

echo "======================================================================"
echo "🚀 正在啟動 LARRYAUTOTRADE 雲端 IB Gateway 與雙策略引擎"
echo "======================================================================"

# 1. 互動式輸入 IBKR 模擬帳號資訊 (密碼隱藏輸入，絕不外洩)
if [ -z "$IBKR_USER" ]; then
    read -p "請輸入 IBKR 帳號 (例如 your_username): " IBKR_USER
fi

if [ -z "$IBKR_PASSWORD" ]; then
    read -s -p "請輸入 IBKR 密碼 (輸入時畫面不會顯示，請放心輸入): " IBKR_PASSWORD
    echo ""
fi

# 2. 啟動 Docker 版 IB Gateway (IBC 守護容器)
echo "📦 正在檢查並拉取 IB Gateway 容器..."
sudo docker stop ibgateway 2>/dev/null || true
sudo docker rm ibgateway 2>/dev/null || true

sudo docker run -d \
  --name ibgateway \
  --restart always \
  -p 127.0.0.1:4002:4002 \
  -p 127.0.0.1:4004:4004 \
  -e TWS_USERID="$IBKR_USER" \
  -e TWS_PASSWORD="$IBKR_PASSWORD" \
  -e TRADING_MODE=paper \
  -e TWS_PORT=4002 \
  -e READ_ONLY_API=no \
  ghcr.io/gnzsnz/ib-gateway:latest

echo "✅ IB Gateway 容器已啟動！正在進行登入..."
echo "💡 若手機彈出 IBKR 雙重認證 (2FA) 推播，請在手機上按「確認 / Approve」。"

# 3. 啟動 Python 雙策略引擎 (live_ibkr_dual_engine.py)
echo "🚀 正在背景啟動 LARRYAUTOTRADE 雙策略引擎 (MES + MNQ)..."
pkill -f "live_ibkr_dual_engine.py" 2>/dev/null || true
nohup ./venv/bin/python3 live_ibkr_dual_engine.py > logs/engine.log 2>&1 &

echo "======================================================================"
echo "🎉 全部啟動完成！"
echo "👉 即時查看引擎連線日誌指令: tail -f logs/engine.log"
echo "======================================================================"
