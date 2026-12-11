#!/bin/bash
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
cd "$DIR"

echo "======================================================================"
echo "🌟 啟動 AutoTrade 雲端守護系統 (V9.13 Production & V17 Shadow)"
echo "======================================================================"

# 確保虛擬環境就緒 (相容 venv 或 .venv)
if [ -d "venv" ]; then
    source venv/bin/activate
elif [ -d ".venv" ]; then
    source .venv/bin/activate
fi

PYTHON_BIN="$(which python3)"

# V13-only: 全帳戶只行 V13 策略（MES），MNQ/V11/V12.1 已停用
 export STRATEGY_VERSION=v13

# 確保 IB Gateway Docker 容器運行中 (若尚未啟動或開機延遲則自動喚醒)
if command -v docker &> /dev/null; then
    if [ "$(docker inspect -f '{{.State.Running}}' ibgateway 2>/dev/null)" != "true" ]; then
        echo "🐳 正在啟動 IB Gateway Docker 容器..."
        docker start ibgateway 2>/dev/null || true
    fi
fi

# API 代理：Gateway 只信任本機連線，引擎須經容器內 socat (4004) 轉發。
# 主機 socat 監聽 4004，轉發至 Gateway 容器內 socat (4004 -> 本機 4002)。
pkill -f "socat TCP-LISTEN:4004,fork TCP:172" 2>/dev/null || true
GW_IP="$(docker inspect -f {{.NetworkSettings.IPAddress}} ibgateway 2>/dev/null)"
if [ -n "$GW_IP" ]; then
    nohup socat TCP-LISTEN:4004,fork TCP:"$GW_IP":4004 > logs/api_proxy.log 2>&1 &
    echo "API 代理已啟動：本機 4004 -> Gateway $GW_IP:4004"
fi

# 終止舊 session (如有) 並清理殘留進程
tmux kill-session -t autotrade 2>/dev/null || true
pkill -9 -f "server.py 8080" 2>/dev/null || true
pkill -9 -f "tunnel_manager.py" 2>/dev/null || true
pkill -9 -f "cloudflared tunnel" 2>/dev/null || true
pkill -9 -f "v9_13_hub_live.py" 2>/dev/null || true
pkill -9 -f "v17_shadow_hub_realtime.py" 2>/dev/null || true
pkill -9 -f "websockify" 2>/dev/null || true

# 啟動 Tmux 背景守護（使用 send-keys 確保終端會話持久存活）
tmux new-session -d -s autotrade -n "Server"
tmux send-keys -t autotrade:Server "cd $DIR && $PYTHON_BIN server.py 8080" C-m

tmux new-window -t autotrade -n "Tunnel"
tmux send-keys -t autotrade:Tunnel "cd $DIR && $PYTHON_BIN tunnel_manager.py" C-m

tmux new-window -t autotrade -n "Engine"
tmux send-keys -t autotrade:Engine "cd /home/larrywong69/v14_autotrade && while true; do echo '🚀 [Supervisor] 啟動 V9.13 Production Hub...'; ./venv/bin/python3 v9_13_hub_live.py --config v9_13_hub_config.json --deploy-config v9_13_hub_config.deploy.json; EXIT_CODE=\$?; if [ \$EXIT_CODE -eq 42 ]; then echo '🚨 [FATAL] 帳號不符安全退出，暫停重啟'; break; fi; echo \"⚠️ [Supervisor] V9.13 Hub 異常退出 (code=\$EXIT_CODE)，5 秒後自動重啟...\"; sleep 5; done" C-m

if command -v websockify &> /dev/null; then
    tmux new-window -t autotrade -n "noVNC"
    tmux send-keys -t autotrade:noVNC "websockify --web=/usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900" C-m
fi

tmux new-window -t autotrade -n "Shadow"
tmux send-keys -t autotrade:Shadow "cd /home/larrywong69/v14_autotrade && while true; do echo '🚀 [Supervisor] 啟動 V17 Real-Time Shadow Hub...'; ./venv/bin/python3 v17_shadow_hub_realtime.py v17_shadow_config.json; EXIT_CODE=\$?; echo \"⚠️ [Supervisor] V17 Shadow 異常退出 (code=\$EXIT_CODE)，5 秒後自動重啟...\"; sleep 5; done" C-m

echo "✅ 系統已在 Tmux 背景守護中運行 (V9.13 Production & V17 Shadow)！"
echo "👉 查看運行日誌指令: tmux attach -t autotrade"
echo "👉 儀表板與安全隧道將在 5 秒內生成並推播至 Telegram..."
