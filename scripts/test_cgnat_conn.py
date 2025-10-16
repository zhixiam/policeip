#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LAB BCC 測試：自動進 ipcli -> MODIFY CLIENTCLASS CGNAT_BYPASS -> LIST CLIENTCLASSENTRY
.env 變數（放專案根目錄）：
  BCC_LAB_HOST=10.10.0.40   # 可省略，預設 10.10.0.40
  BCC_LAB_USER=...
  BCC_LAB_PASSWORD=...
  CLI_LAB_USER=...
  CLI_LAB_PWD=...
用法：
  python -m scripts.test_cgnat_conn
  或
  python -m scripts.test_cgnat_conn --host 10.10.0.40
"""
import os
import re
import sys
import time
import argparse
from pathlib import Path

import paramiko
from dotenv import load_dotenv

# ---------- 輔助 ----------

PROMPT_IPCLI = b'>'
PROMPT_CLASS = b'ClientClass:CGNAT_BYPASS'

ROOT = Path(__file__).resolve().parents[1]  # 專案根（含 .env）
load_dotenv(ROOT / ".env")

def clean_ansi(s: str) -> str:
    return re.sub(r"\x1B\[[0-?]*[ -/]*[@-~]", "", s)

def parse_entries(output: str):
    """
    解析 'LIST CLIENTCLASSENTRY' 的輸出，取出 DATA / DESCRIPTION
    範例片段：
      DATA: F8:34:5A:A5:2E:70
      DESCRIPTION: 1751787
      LOOKUPKEY: 311595017
      PARENTLOOKUPKEY: 289598489
    """
    entries = []
    current = {}
    for line in output.splitlines():
        line = line.strip()
        if not line:
            # 遇到空行，若有一筆完整就入列
            if "DATA" in current and "DESCRIPTION" in current:
                entries.append({"DATA": current["DATA"], "DESCRIPTION": current["DESCRIPTION"]})
            current = {}
            continue
        if line.startswith("DATA:"):
            current["DATA"] = line.split("DATA:", 1)[1].strip()
        elif line.startswith("DESCRIPTION:"):
            current["DESCRIPTION"] = line.split("DESCRIPTION:", 1)[1].strip()

    # 收尾
    if "DATA" in current and "DESCRIPTION" in current:
        entries.append({"DATA": current["DATA"], "DESCRIPTION": current["DESCRIPTION"]})
    return entries

# ---------- SSH 互動 ----------

class Shell:
    def __init__(self, host: str, user: str, password: str, timeout: float = 60):
        self.host = host
        self.user = user
        self.password = password
        self.timeout = timeout
        self.client = None
        self.chan = None

    def __enter__(self):
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.client.connect(
            self.host, port=22, username=self.user, password=self.password,
            look_for_keys=False, allow_agent=False, timeout=self.timeout
        )
        self.chan = self.client.invoke_shell(width=200, height=1000)
        self.chan.settimeout(self.timeout)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.chan:
                self.chan.close()
        finally:
            if self.client:
                self.client.close()

    def sendline(self, cmd: str):
        if not cmd.endswith("\n"):
            cmd += "\n"
        self.chan.send(cmd.encode("utf-8"))

    def read_until(self, marker: bytes, timeout: float = None) -> str:
        buf = b""
        start = time.time()
        limit = timeout or self.timeout
        while True:
            if self.chan.recv_ready():
                buf += self.chan.recv(65536)
                if marker in buf:
                    time.sleep(0.2)  # 等尾包
                    while self.chan.recv_ready():
                        buf += self.chan.recv(65536)
                    return clean_ansi(buf.decode("utf-8", errors="ignore"))
            if time.time() - start > limit:
                tail = buf[-200:].decode("utf-8", errors="ignore")
                raise TimeoutError(f"Timeout waiting for {marker!r}. Tail: {tail!r}")
            time.sleep(0.05)

def run(host: str):
    ssh_user = os.getenv("BCC_LAB_USER")
    ssh_pass = os.getenv("BCC_LAB_PASSWORD")
    cli_user = os.getenv("CLI_LAB_USER")
    cli_pass = os.getenv("CLI_LAB_PWD")

    if not all([ssh_user, ssh_pass, cli_user, cli_pass]):
        print("❌ 請在專案根目錄 .env 設定 BCC_LAB_USER / BCC_LAB_PASSWORD / CLI_LAB_USER / CLI_LAB_PWD")
        sys.exit(1)

    print(f"→ SSH 連線 {host} ...")
    with Shell(host, ssh_user, ssh_pass, timeout=90) as sh:
        # 1) 進 ipcli
        ipcli_cmd = f"/usr/local/bin/ipcli -S {host} -N {cli_user} -P {cli_pass}"
        print(f"→ 執行: {ipcli_cmd}")
        sh.sendline(ipcli_cmd)
        sh.read_until(PROMPT_IPCLI, timeout=30)
        print("✅ 進入 ipcli")

        # 2) 進入 CGNAT_BYPASS 編輯模式
        print("→ MODIFY CLIENTCLASS CGNAT_BYPASS")
        sh.sendline("MODIFY CLIENTCLASS CGNAT_BYPASS")
        sh.read_until(PROMPT_CLASS, timeout=20)
        print("✅ 已在 ClientClass:CGNAT_BYPASS")

        # 3) 列出成員
        print("→ LIST CLIENTCLASSENTRY")
        sh.sendline("LIST CLIENTCLASSENTRY")
        out = sh.read_until(PROMPT_CLASS, timeout=60)

        # 4) 解析輸出
        entries = parse_entries(out)
        print(f"✅ 取得成員 {len(entries)} 筆")
        for i, e in enumerate(entries[:20], 1):
            print(f"{i:>3}. DATA={e['DATA']}  DESCRIPTION={e['DESCRIPTION']}")
        if len(entries) > 20:
            print(f"...（其餘 {len(entries)-20} 筆略）")

        # -------------------------
        # 5) 主動退出 ClientClass 模式並離開 ipcli
        # -------------------------
        # 先送 EXIT 回到 ipcli root
        try:
            print("→ 送 EXIT 回到 ipcli root...")
            sh.sendline("EXIT")
            # 等待回到 ipcli root prompt（'>'）
            sh.read_until(PROMPT_IPCLI, timeout=10)
            print("✅ 已回到 ipcli root")
        except Exception:
            # 若沒有收到 '>'，仍嘗試繼續下 quit
            print("⚠️ 回 ipcli root 時等待超時，繼續嘗試 QUIT")

        # 再送 QUIT 結束 ipcli (有些版本需要 QUIT 後才回到 shell)
        try:
            print("→ 送 QUIT 結束 ipcli...")
            sh.sendline("QUIT")
            # 等少許時間，讓 server 回應並把 channel 清空
            time.sleep(0.5)
            # 有些系統會把 QUIT 回傳字串，這裡不強求等待 prompt
            print("✅ 已送 QUIT")
        except Exception:
            print("⚠️ 送 QUIT 失敗或超時（可忽略）")

        # 程式離開 with block 時會自動關閉 channel & client
        print("→ 關閉 SSH 連線，測試結束")

if __name__ == "__main__":
    default_host = os.getenv("BCC_LAB_HOST", "10.10.0.40")
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=default_host, help="LAB BCC 主機（預設 10.10.0.40）")
    args = ap.parse_args()
    run(args.host)
