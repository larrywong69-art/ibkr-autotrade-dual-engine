# 自動交易系統新策略更新標準作業程序 (Strategy Update SOP)
> **文件版本**：1.0.0  
> **適用範圍**：IBKR CME 期貨（MES / ES）實盤與影子策略自動化部署、監控台適配、Telegram 推播連動與版本控管  
> **核心準則**：全自動化、Schema-Driven、零停機風險、歷史戰績保護、敏感憑證嚴格隔離  

---

## 流程總覽圖 (Workflow Architecture)

```mermaid
flowchart TD
    A["步驟 1：取得最新策略<br/>(Google Drive 拉取 & 規範審核)"] --> B["步驟 2：套用連接 VM 的設置<br/>(Gateway 代理 / 狀態遷移 / Service 啟動)"]
    B --> C["步驟 3：讀取監控台範本更新監控台<br/>(Schema 驅動 / 6大區塊適配 / API 驗證)"]
    C --> D["步驟 4：更新 Telegram 最新版本內容<br/>(開倉 / 保本 / 分批平倉 / 結算推播)"]
    D --> E["步驟 5：更新 GitHub 儲存庫<br/>(測試通過 / 敏感資料防漏 / 語意化提交)"]
    E --> F["部署完成驗證<br/>(即時監控 & 健全性巡檢)"]
```

---

## 步驟 1：取得最新策略 (Retrieve Latest Strategy)

### 1.1 來源與存放路徑規範
- **雲端來源**：Google Drive 專屬目錄 `AutoTrade_IBKR_每日交易結算報告/新策略/`。
- **拉取工具**：遠端 VM 內建之 `rclone` 工具（使用已授權的 `gdrive:` remote）。
- **暫存工作區**：VM 端 `~/new_strategy_staging/` 與本地端 `./new_strategy_staging/`。

### 1.2 檔案拉取指令
```bash
# 1. 檢視 Google Drive 新策略目錄清單
ssh -i .ssh_keys/ibkr_vm_ed25519 larrywong69@ib-autotrade-69.taila3a5ef.ts.net \
  "rclone lsf 'gdrive:AutoTrade_IBKR_每日交易結算報告/新策略' --contimeout 10s --timeout 20s"

# 2. 將新策略檔案拉取至 VM 暫存區
ssh -i .ssh_keys/ibkr_vm_ed25519 larrywong69@ib-autotrade-69.taila3a5ef.ts.net \
  "mkdir -p ~/new_strategy_staging && rclone copy 'gdrive:AutoTrade_IBKR_每日交易結算報告/新策略' ~/new_strategy_staging/ -v"

# 3. 同步至本地開發目錄進行審查
scp -i .ssh_keys/ibkr_vm_ed25519 -r larrywong69@ib-autotrade-69.taila3a5ef.ts.net:~/new_strategy_staging ./
```

### 1.3 策略交付檔案必檢清單
每套新策略必須具備以下核心檔案，缺失任一項不可直接上線：
1. **策略主程式**：如 `vXX_dual_live.py` 或 `vXX_hub_live_and_shadow.py`。
2. **參數配置檔**：如 `vXX_dual_config.json` 或 `vXX_hub_config.json`。
3. **監控台需求規範**：如 `監控台範本要求.md` 或 `docs/MONITOR_TEMPLATE_SPEC.md`。
4. **回測與歷史驗證報告**：載明 CAGR、Sharpe/Calmar、月度勝率、最大回撤點數與驗證樣本時段。

### 1.4 策略參數語意檢核標準
上線前必須逐項核對配置檔與程式碼中之核心風控參數：
- **交易標的與合約規格**：主合約（如 `MES`）、避險拆單（如 `ES`）、最小跳動價（`0.25 pt`）、手續費模型。
- **時間週期與指標視窗**：訊號 K 線週期（1M / 5M / 1H）、ATR 週期、均線視窗（EMA20/50/200）。
- **交易時段 (ET Active Hours)**：如亞太夜盤 `18:00–01:00 ET`、歐陸倫敦盤 `02:00–08:59 ET`、美股時段等。
- **部位管理與風控階梯**：
  - 單筆風險比例（如 `2.0%` 或 `2.5%`）。
  - 最大持倉口數上限（如 `max_lots: 60 MES`）。
  - 帳戶回撤保護檔位（如正常 `1.0x`、回撤 8% 降檔 `0.5x`、回撤 12% 降檔 `0.25x`）。
  - 連虧冷卻保護（如連續虧損 2 筆暫停 4 小時）。
- **出場階梯規劃**：
  - 最小止損距離（如 `min_sl_pts: 4.5 pt`）。
  - 保本觸發門檻（如 `be_trigger_r: +0.70R` 或 `+1.00R`）與保本偏移（如 `+0.25 pt`）。
  - 分批停利階梯（如 `tp_r_levels: [1.2, 2.2, 3.2]` 或 `[1.8, 3.2, 5.5]`）。
  - 時間止損（如 `time_stop_hours: 6.0H` 或 `48.0H`）。

### 1.5 本地單元測試防呆
在 `tests/test_vXX_hub.py` 中建立新版本測試案例，驗證：
- 策略實例化與 Config 解析正確。
- Indicator 歷史 Bar 預熱與計算正常。
- 模擬進場訊號產生與出場價位計算符合規格。
- 執行指令：`python3 -m unittest discover -s tests`，確保全數通過。

---

## 步驟 2：套用連接 VM 的設置 (Apply VM Connection & Deployment Settings)

### 2.1 安全邊界與遠端連線通道
- **通訊管道**：使用專屬 Tailscale VPN 內網 IP / 網域名稱 (`larrywong69@ib-autotrade-69.taila3a5ef.ts.net`)，禁止開放公網 SSH 埠。
- **身分鑑權**：強制使用本地專用 SSH 私鑰 `.ssh_keys/ibkr_vm_ed25519`。
- **安全隔離原則**：
  - 僅限於使用者專案目錄（`~/v14_autotrade/` 與 `~/ibkr_paper_trading/`）內操作。
  - 嚴格禁止修改 Mac 宿主機或 VM 其他私人系統設定。
  - API 金鑰與敏感 Token 僅存於 `.env`，嚴禁外洩。

### 2.2 IBKR Gateway 網路通訊管道
IB Gateway 運行於 Docker 容器內部，主機透過 `socat` 代理雙向通訊：
- **容器內部埠**：`172.17.0.2:4002`（IB Gateway API 預設埠）。
- **主機對外代理埠**：`0.0.0.0:4004`。
- **代理進程檢查與修復**：
```bash
# 檢查宿主機 socat 代理是否存在
ssh -i .ssh_keys/ibkr_vm_ed25519 larrywong69@ib-autotrade-69.taila3a5ef.ts.net \
  "pgrep -af socat"

# 若缺失，啟動背景守護代理
ssh -i .ssh_keys/ibkr_vm_ed25519 larrywong69@ib-autotrade-69.taila3a5ef.ts.net \
  "nohup socat TCP-LISTEN:4004,fork TCP:172.17.0.2:4004 > /dev/null 2>&1 &"
```
- **Client ID 隔離規範**：
  - 實盤引擎使用固定獨立 Client ID（如 `150` 或 `160`）。
  - 避免其他腳本或多重登入衝突引發 IBKR `Error 420` 或 `Error 1100`。

### 2.3 策略狀態遷移與歷史戰績保護（零重設原則）
> [!IMPORTANT]
> 影子策略累積的歷史淨值與交易記錄是極為寶貴的真實前向測試數據，嚴禁在升級時直接覆蓋或清空 `shadow_state.json`！

#### 標準遷移四部曲：
1. **建立時間戳記備份**：
   ```bash
   ssh -i .ssh_keys/ibkr_vm_ed25519 larrywong69@ib-autotrade-69.taila3a5ef.ts.net \
     "cp ~/v14_autotrade/shadow_state.json ~/v14_autotrade/shadow_state.json.bak_\$(date +%Y%m%d_%H%M%S)"
   ```
2. **剔除退役策略**：
   從 `shadow_state.json` 與 config 中移除被取代或退役之策略 ID（如舊版退役之 `V12.1`、`STOCK_V1` 等）。
3. **保留優質歷史影子策略**：
   原樣保留持續追蹤的影子策略（如 `V14.1_T`、`V13.0_OFFICIAL`、`V9.3_CLASSIC`）之 `eq`、`peak_eq`、`trades_count`、`win_count` 等歷史累積欄位。
4. **初始化新策略條目**：
   若新版本包含新的影子策略（如 `V16.0_SHADOW`），在 `shadow_state.json` 中以初始資本（如 `$30,000` 或 `$100,000`）新增條目。

### 2.4 Systemd 守護服務更新與部署
1. **部署新策略主檔至 VM 目錄**：
   ```bash
   scp -i .ssh_keys/ibkr_vm_ed25519 v14_autotrade/vXX_hub_live_and_shadow.py \
     larrywong69@ib-autotrade-69.taila3a5ef.ts.net:~/v14_autotrade/
   scp -i .ssh_keys/ibkr_vm_ed25519 v14_autotrade/vXX_hub_config.json \
     larrywong69@ib-autotrade-69.taila3a5ef.ts.net:~/v14_autotrade/
   ```
2. **更新服務配置檔**（`/etc/systemd/system/v14-hub.service`）：
   ```ini
   [Unit]
   Description=V16.0 Dual-Engine Live + Persistent Shadow Hub
   After=network.target

   [Service]
   Type=simple
   User=larrywong69
   WorkingDirectory=/home/larrywong69/v14_autotrade
   Environment="PYTHONPATH=/home/larrywong69/v14_autotrade"
   ExecStart=/home/larrywong69/v14_autotrade/venv/bin/python3 /home/larrywong69/v14_autotrade/vXX_hub_live_and_shadow.py /home/larrywong69/v14_autotrade/vXX_hub_config.json
   Restart=always
   RestartSec=5

   [Install]
   WantedBy=multi-user.target
   ```
3. **重載並重啟服務**：
   ```bash
   ssh -i .ssh_keys/ibkr_vm_ed25519 larrywong69@ib-autotrade-69.taila3a5ef.ts.net \
     "sudo systemctl daemon-reload && sudo systemctl restart v14-hub"
   ```
4. **服務健全性檢驗標準**：
   - 執行 `sudo systemctl status v14-hub --no-pager`：狀態必須為 `active (running)`。
   - 執行 `journalctl -u v14-hub -n 30 --no-pager`：
     - 確認輸出 `Connected! MES=... | ES=...`
     - 確認輸出 `Warmup complete (5M=..., 1H=...)`
     - 確認輸出 `Connection watchdog started (auto-reconnect enabled)`

---

## 步驟 3：讀取監控台範本去更新監控台 (Update Dashboard via Template)

### 3.1 範本依據與 Schema-Driven 架構
- **規範依據**：完整參照 `docs/MONITOR_TEMPLATE_SPEC.md`（由《監控台範本要求.md.docx》轉錄之規範）。
- **前端架構**：深色護眼高對比（`#0B1120` 背景、`#111827` 卡片）、寬鬆排版（`max-width: 1440px`、卡片 `p-6`、文字拒絕擁擠）。
- **動態自適應**：前端讀取後端 `/api/dashboard` 與 `/api/widget_status` 提供的 JSON Schema，動態生成多引擎卡片，未來升級無須推翻版面。

### 3.2 六大區塊實作標準

| 區塊編號與名稱 | 排版形式 | 核心內容與欄位規範 |
| :--- | :--- | :--- |
| **區塊 1：連線與帳戶狀態區** | 頂部 4 欄寬鬆狀態卡 (桌面 4 欄 / 手機 1 欄) | 1. IBKR 連線燈號 (綠/紅圓點 + 20px 加粗)<br/>2. 主力合約與行情延遲警告 (延遲 >10s 琥珀色高亮)<br/>3. 帳戶即時淨值 (32px 大字體) + 今日損益 + 60口上限狀態<br/>4. 回撤保護檔位 (1.0x / 0.5x / 0.25x 膠囊標籤) |
| **區塊 2：動態決策顯示區** | 雙欄並排卡片 (50% / 50%)，每條件獨立成列 | **左卡 (Engine A: 5M S3)**：ATR、ADX、Bar/ATR、AC(250)、EMA20偏離度、大趨勢過濾、下一支觸發價。<br/>**右卡 (Engine B: 1H R1)**：樞軸高低點、浪幅比例、動能比、61.8% 限價掛單價 (22px 琥珀大字)、預估止損價、120分倒數條。 |
| **區塊 3：持倉區域與階梯價位** | 寬版全幅卡片組 (無持倉顯示單行簡潔大字) | **頂部**：引擎徽章、方向 (LONG/SHORT)、口數 (ES+MES 拆單)、浮動盈虧 (32px + R倍數)。<br/>**重點價位標籤 (18px 等寬)**：Entry、SL、BE、TP1、TP2、TP3。<br/>**視覺進度條**：現價在價位階梯中的軌道位置 + Time-Stop 剩餘倒數。 |
| **區塊 4：影子策略天梯榜** | 精簡橫向對比表 (最多 5 欄，每列可展開近5筆) | 策略名稱與狀態 (實盤/影子)、虛擬淨值 ($30,000起)、滾動勝率/PF、最大回撤 (MDD)、今日/本月盈虧。 |
| **區塊 5：成交紀錄明細區** | 頂部多維篩選列 + 8 欄寬鬆表格 (分頁 15 筆) | 進場時間 (ET)、引擎與規則 (膠囊標籤)、方向、口數、進出場價、止損距離 (R)、出場原因 (TP3/TP1_SL/BE_SL/SL/TSTOP)、淨盈虧 ($) / R 倍數。 |
| **區塊 6：盈虧統計與三維歸因** | 上層 4 個 32px 大數字 + 圖表，下層 3 欄歸因 | **4 大 KPI**：累計淨利、CAGR、月度勝率 (目標 >80%)、盈虧比與 AvgR。<br/>**圖表**：累計淨值曲線 + 水下回撤圖 (8%/12% 降檔警戒線) + 月度盈虧長條圖。<br/>**三維歸因**：按引擎 (A vs B)、按時段 (夜盤 vs 歐陸)、按年度 (逐年貢獻)。 |

### 3.3 後端配接器 (`server.py`) 更新規範
1. **多版本檔案自動相容解析**：
   ```python
   def _resolve_first_existing(filenames: list[str]) -> str:
       for fname in filenames:
           p = _resolve_v14_file(fname)
           if os.path.exists(p):
               return p
       return _resolve_v14_file(filenames[0])

   tele_path = _resolve_first_existing(["v16_0_dual_telemetry.json", "v15_25_telemetry.json", "v14_telemetry.json"])
   live_state_path = _resolve_first_existing(["v16_0_dual_state.json", "v15_25_state.json", "v14_0_o_state.json"])
   ```
2. **雙向 API 端點驗證**：
   - `/api/widget_status`：iOS Scriptable 小組件專用，提供極簡最新狀態與決策資訊。
   - `/api/dashboard`：依照 Schema 輸出完整雙引擎狀態、持倉軌道與報表。
3. **VM 看板平滑重啟與驗證**：
   - 登入 VM 的 Tmux Session `autotrade:Server` 重啟：
     ```bash
     ssh -i .ssh_keys/ibkr_vm_ed25519 larrywong69@ib-autotrade-69.taila3a5ef.ts.net \
       "tmux send-keys -t autotrade:0.0 C-c; sleep 1; tmux send-keys -t autotrade:0.0 './venv/bin/python3 server.py 8080' C-m"
     ```
   - 驗證端點：`curl -s http://127.0.0.1:8080/api/widget_status`，確認 HTTP 200 且 strategies 清單齊全。

---

## 步驟 4：更新 Telegram 最新版本內容 (Update Telegram Alerts)

### 4.1 通訊模組與安全性原則
- 透過 `v14_telegram.py` 或策略內建 Telegram 模組推播。
- Token 與 Chat ID 一律由專案根目錄 `.env` 讀取 (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`)，嚴禁 Hardcode 或推送到 Git。

### 4.2 訊息推播規格標準

#### 1. 開倉通知 (Trade Opened)
```text
🔔【實盤開倉】{engine_name} ({sub_strategy})
━━━━━━━━━━━━━━━━━━
方向：{side_emoji} {side} ({order_type})
合約：{symbol} x {qty}口 (拆單: {es_qty} ES + {mes_qty} MES)
進場價：{entry_price:.2f}
初始止損：{sl_price:.2f} ({sl_pts:.2f} pt / {sl_usd:.2f} USD)
階梯目標：
  🎯 TP1 ({tp1_r}R): {tp1_price:.2f} (平倉 1/3，SL移至保本微利)
  🎯 TP2 ({tp2_r}R): {tp2_price:.2f} (平倉 1/3)
  🎯 TP3 ({tp3_r}R): {tp3_price:.2f} (出清)
風控資訊：單筆風險 {risk_pct}% | PE檔位: {pe_tier} ({pe_mult}x)
時間：{timestamp_et} ET ({timestamp_hkt} HKT)
```

#### 2. 保本鎖利通知 (Break-Even Triggered)
```text
🛡️【保本鎖利】{engine_name}
━━━━━━━━━━━━━━━━━━
浮盈已達 +{be_trigger_r}R ({curr_price:.2f})！
止損自動移至保本價：{be_price:.2f} (+{offset_pts} pt)
本筆交易已完全消除本金虧損風險。
```

#### 3. 分批平倉與離場通知 (Scale-Out & Closed)
```text
🏁【交易平倉】{engine_name} - {exit_reason}
━━━━━━━━━━━━━━━━━━
方向：{side} | 數量：{qty}口
進場價：{entry_price:.2f} ➔ 出場價：{exit_price:.2f}
持倉時長：{duration_str}
淨實現損益：{pnl_emoji} {pnl_usd:+.2f} USD ({pnl_r:+.2f}R)
累計帳戶淨值：${current_equity:,.2f} (當日損益: {day_pnl:+.2f} USD)
時間：{timestamp_et} ET
```

#### 4. 每日美東 17:00 收盤結算通知 (Daily Summary)
```text
📊【每日收盤結算報告】{trade_date}
━━━━━━━━━━━━━━━━━━
實盤 ({live_strategy})：
  今日損益：{live_day_pnl:+.2f} USD | 淨值：${live_equity:,.2f}
  今日交易：{live_trade_count} 筆 (勝: {live_wins} / 負: {live_losses})
影子策略天梯榜：
  1. {shadow_1_name}: ${shadow_1_eq:,.2f} ({shadow_1_pnl:+.2f})
  2. {shadow_2_name}: ${shadow_2_eq:,.2f} ({shadow_2_pnl:+.2f})
  3. {shadow_3_name}: ${shadow_3_eq:,.2f} ({shadow_3_pnl:+.2f})
雲端報表：Google Drive 結算專區已同步匯出
```

#### 5. 異常與回撤降檔警報 (Circuit Breaker Alert)
```text
⚠️【重大風控警報】{alert_type}
━━━━━━━━━━━━━━━━━━
觸發條件：當前回撤 {dd_pct:.2f}% 超過警戒門檻！
執行動作：部位管理自動降檔至 {new_tier} ({new_mult}x)
連虧冷卻：連續虧損 {consec_losses} 筆，暫停開倉 {cooldown_hours} 小時
請登入監控台檢查系統運行狀態。
```

---

## 步驟 5：更新 GitHub (Update GitHub)

### 5.1 提交前驗證與清潔
1. **單元測試全數通過**：
   ```bash
   ./.venv/bin/python3 -m unittest discover -s tests
   ```
2. **語法與編譯無錯誤**：
   ```bash
   python3 -m py_compile server.py v14_autotrade/*.py
   ```
3. **敏感資訊與大型資料隔離審查**：
   - 檢查 `git status`，確認無 `.env`、私鑰檔、憑證檔。
   - 確認大型 1M K 線快取（如 `data/ibkr_cache/*1m*.csv`）已納入 `.gitignore`，嚴禁推送到遠端儲存庫。
   - 清理所有臨時輔助生成腳本（如 `create_*.py`、`complete_*.py`）。

### 5.2 語意化提交規範 (Conventional Commits)
採用結構化 Commit 格式，明確記錄策略版本更迭：
- 新策略上線：`feat(strategy): deploy vXX official with dual-engine hub and schema dashboard`
- 風控或參數調優：`fix(risk): adjust pe tier sizing and sl offset for vXX`
- 監控台或推播更新：`feat(monitor): adapt schema-driven dashboard and telegram alerts for vXX`

### 5.3 推送至遠端儲存庫
```bash
git add -A
git commit -m "feat(strategy): deploy vXX official with dual-engine hub and schema dashboard"
git push origin main
```

---

## 策略更新檢查與驗收表 (Checklist)

| 步驟 | 檢驗項目 | 預期標準 | 驗收狀態 |
| :---: | :--- | :--- | :---: |
| **1** | 最新策略與設定檔拉取 | 檔案齊全，語法與單元測試 PASS | [ ] |
| **1** | 風控核心參數核對 | Risk %, PE, Max lots, TP/SL/BE 階梯明確 | [ ] |
| **2** | VM 通訊管道 (socat/IB) | 4004 代理正常，無 Session 420 衝突 | [ ] |
| **2** | 歷史影子戰績保護 | `shadow_state.json` 已備份，舊策略清除，歷史權益完整保留 | [ ] |
| **2** | Systemd 服務啟動 | `v14-hub.service` active (running)，Warmup 完成 | [ ] |
| **3** | 監控台 6 大區塊適配 | 符合深色護眼高對比、寬鬆排版，無折行擁擠 | [ ] |
| **3** | 後端 API 健全性 | `/api/widget_status` 與 `/api/dashboard` 返回 200 OK | [ ] |
| **4** | Telegram 通知格式 | 開倉、保本、分批停利、每日結算格式皆對應新版 | [ ] |
| **5** | GitHub 安全同步 | 敏感資訊隔離，無超大快取，代碼成功 push 至 main | [ ] |
