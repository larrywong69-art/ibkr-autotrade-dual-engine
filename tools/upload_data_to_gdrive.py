#!/usr/bin/env python3
"""
tools/upload_data_to_gdrive.py
以指數退避與速率限制保護，將最新真實歷史數據庫安全上傳至 Google Drive
"""
import os
import sys
import time
import subprocess

TARGET_PARENT = "1jf7YbIK-fbcz3oJPtkB2DNMguvab9TFJ"

FILES_TO_UPLOAD = [
    "data/ibkr_cache/README_真實歷史數據庫說明與審計報告.md",
    "reports/backtests/1m_vs_8y_cross_validation.json",
    "data/ibkr_cache/ES_1d.csv",
    "data/ibkr_cache/ES_4h.csv",
    "data/ibkr_cache/ES_1h.csv",
    "data/ibkr_cache/ES_15m.csv",
    "data/ibkr_cache/ES_5m.csv",
    "data/ibkr_cache/ES_1m.csv",
    "data/ibkr_cache/NQ_1d.csv",
    "data/ibkr_cache/NQ_4h.csv",
    "data/ibkr_cache/NQ_1h.csv",
]

def upload_file(fpath: str, max_retries: int = 5):
    fname = os.path.basename(fpath)
    if not os.path.exists(fpath):
        print(f"[SKIP] 檔案不存在: {fpath}")
        return False

    size_mb = os.path.getsize(fpath) / (1024 * 1024)
    print(f"\n[UPLOAD] 開始上傳 {fname} ({size_mb:.2f} MB)...")

    cmd = ["gdrive", "mutate", "upload", fpath, "--parent", TARGET_PARENT]

    for attempt in range(1, max_retries + 1):
        # 呼叫前基礎等待 3 秒防止速率超限
        time.sleep(3)
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            print(f"[SUCCESS] {fname} 上傳成功！輸出: {res.stdout.strip()}")
            return True
        
        err_msg = res.stderr.strip() or res.stdout.strip()
        if "403" in err_msg or "RATE_LIMIT_EXCEEDED" in err_msg or "Quota exceeded" in err_msg:
            wait_sec = attempt * 8
            print(f"[RATE_LIMIT] 遭遇 Google Drive API 速率限制，退避等待 {wait_sec} 秒 (重試 {attempt}/{max_retries})...")
            time.sleep(wait_sec)
        else:
            print(f"[ERROR] 上傳失敗: {err_msg}")
            if attempt < max_retries:
                time.sleep(attempt * 4)

    print(f"[FAILED] {fname} 上傳失敗，超過最大重試次數！")
    return False

def main():
    print(f"=== 開始將 {len(FILES_TO_UPLOAD)} 個最新數據庫檔案上傳至 Google Drive 目錄 ({TARGET_PARENT}) ===")
    success_count = 0
    for f in FILES_TO_UPLOAD:
        if upload_file(f):
            success_count += 1
    print(f"\n=== 全部上傳完成！成功: {success_count}/{len(FILES_TO_UPLOAD)} ===")

if __name__ == "__main__":
    main()
