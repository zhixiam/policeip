# app/blueprints/cgnat_bypass/cgnat_api.py
from flask import Blueprint, request, jsonify, current_app
import os
import re
import time
import paramiko

cgnat_bp = Blueprint("cgnat_bypass", __name__)

PROMPT_IPCLI = b'>'
PROMPT_CLASS = b'ClientClass:CGNAT_BYPASS'
CLASS_NAME = "CGNAT_BYPASS"

def clean_ansi(s: str) -> str:
    return re.sub(r"\x1B\[[0-?]*[ -/]*[@-~]", "", s)

def parse_entries(output: str):
    entries = []
    current = {}
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            if "DATA" in current and "DESCRIPTION" in current:
                entries.append({"DATA": current["DATA"], "DESCRIPTION": current["DESCRIPTION"]})
            current = {}
            continue
        if line.startswith("DATA:"):
            current["DATA"] = line.split("DATA:", 1)[1].strip()
        elif line.startswith("DESCRIPTION:"):
            current["DESCRIPTION"] = line.split("DESCRIPTION:", 1)[1].strip()
    if "DATA" in current and "DESCRIPTION" in current:
        entries.append({"DATA": current["DATA"], "DESCRIPTION": current["DESCRIPTION"]})
    return entries

def get_site_creds(site: str):
    key = site.upper()
    host = os.getenv(f"BCC_{key}_HOST") or (os.getenv("BCC_LAB_HOST") if site == "lab" else "")
    ssh_user = os.getenv(f"BCC_{key}_USER")
    ssh_pwd  = os.getenv(f"BCC_{key}_PASSWORD")
    cli_user = os.getenv(f"CLI_{key}_USER")
    cli_pwd  = os.getenv(f"CLI_{key}_PWD")
    missing = [k for k, v in {
        f"BCC_{key}_HOST": host, f"BCC_{key}_USER": ssh_user, f"BCC_{key}_PASSWORD": ssh_pwd,
        f"CLI_{key}_USER": cli_user, f"CLI_{key}_PWD": cli_pwd
    }.items() if not v]
    if missing:
        raise RuntimeError(f"Missing .env: {', '.join(missing)}")
    return host, ssh_user, ssh_pwd, cli_user, cli_pwd

class Shell:
    def __init__(self, host, user, password, timeout=60):
        self.host = host; self.user = user; self.password = password; self.timeout = timeout
        self.client = None; self.chan = None

    def __enter__(self):
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        self.client.connect(self.host, port=22, username=self.user, password=self.password,
                            look_for_keys=False, allow_agent=False, timeout=self.timeout)
        self.chan = self.client.invoke_shell(width=200, height=1000)
        self.chan.settimeout(self.timeout)
        return self

    def __exit__(self):
        try:
            if self.chan: self.chan.close()
        finally:
            if self.client: self.client.close()

    def sendline(self, cmd: str):
        if not cmd.endswith("\n"): cmd += "\n"
        self.chan.send(cmd.encode("utf-8"))

    def read_until(self, marker: bytes, timeout: float = None) -> str:
        buf = b""; import time; start = time.time(); limit = timeout or self.timeout
        while True:
            if self.chan.recv_ready():
                buf += self.chan.recv(65536)
                if marker in buf:
                    time.sleep(0.2)
                    while self.chan.recv_ready():
                        buf += self.chan.recv(65536)
                    return clean_ansi(buf.decode("utf-8", errors="ignore"))
            if time.time() - start > limit:
                tail = buf[-400:].decode("utf-8", errors="ignore")
                raise TimeoutError(f"Timeout waiting for {marker!r}. Tail: {tail!r}")
            time.sleep(0.05)

@cgnat_bp.route("/list", methods=["GET"])
def api_list():
    site = request.args.get("site", os.getenv("DEFAULT_SITE", "lab"))
    try:
        host, ssh_user, ssh_pwd, cli_user, cli_pwd = get_site_creds(site)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    try:
        with Shell(host, ssh_user, ssh_pwd, timeout=60) as sh:
            sh.sendline(f"/usr/local/bin/ipcli -S {host} -N {cli_user} -P {cli_pwd}")
            sh.read_until(PROMPT_IPCLI, timeout=30)
            sh.sendline(f"MODIFY CLIENTCLASS {CLASS_NAME}")
            sh.read_until(PROMPT_CLASS, timeout=20)
            sh.sendline("LIST CLIENTCLASSENTRY")
            out = sh.read_until(PROMPT_CLASS, timeout=60)
            entries = parse_entries(out)
            return jsonify({"ok": True, "count": len(entries), "entries": entries})
    except Exception as e:
        current_app.logger.exception("cgnat_list_error")
        return jsonify({"ok": False, "error": str(e)}), 500

@cgnat_bp.route("/add", methods=["POST"])
def api_add():
    body = request.get_json(force=True)
    site = body.get("site", os.getenv("DEFAULT_SITE", "lab"))
    data = body.get("data")
    description = body.get("description")
    dry = bool(body.get("dry", False))
    if not data or not description:
        return jsonify({"ok": False, "error": "data and description required"}), 400
    try:
        host, ssh_user, ssh_pwd, cli_user, cli_pwd = get_site_creds(site)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    try:
        if dry:
            # 回傳要執行的指令（不實際執行）
            cmds = [
                f"MODIFY CLIENTCLASS {CLASS_NAME}",
                "ADD CLIENTCLASSENTRY",
                f"DATA: {data}",
                f"DESCRIPTION: {description}",
                "EXIT"
            ]
            return jsonify({"ok": True, "dry": True, "cmds": cmds})
        with Shell(host, ssh_user, ssh_pwd, timeout=90) as sh:
            sh.sendline(f"/usr/local/bin/ipcli -S {host} -N {cli_user} -P {cli_pwd}")
            sh.read_until(PROMPT_IPCLI, timeout=30)
            sh.sendline(f"MODIFY CLIENTCLASS {CLASS_NAME}")
            sh.read_until(PROMPT_CLASS, timeout=20)
            # 逐行送入新增資料（某些 ipcli 可能接受一次 block，這裡以逐行保險）
            sh.sendline("ADD CLIENTCLASSENTRY")
            time.sleep(0.05)
            sh.sendline(f"DATA: {data}")
            time.sleep(0.05)
            sh.sendline(f"DESCRIPTION: {description}")
            time.sleep(0.05)
            sh.sendline("EXIT")
            out = sh.read_until(PROMPT_IPCLI, timeout=20)  # 回到 ipcli root 或 '>' prompt
            return jsonify({"ok": True, "result_tail": out[-800:]})
    except Exception as e:
        current_app.logger.exception("cgnat_add_error")
        return jsonify({"ok": False, "error": str(e)}), 500

@cgnat_bp.route("/delete", methods=["POST"])
def api_delete():
    body = request.get_json(force=True)
    site = body.get("site", os.getenv("DEFAULT_SITE", "lab"))
    data = body.get("data")
    dry = bool(body.get("dry", False))
    if not data:
        return jsonify({"ok": False, "error": "data required"}), 400
    try:
        host, ssh_user, ssh_pwd, cli_user, cli_pwd = get_site_creds(site)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    try:
        if dry:
            cmds = [
                f"MODIFY CLIENTCLASS {CLASS_NAME}",
                f"DELETE CLIENTCLASSENTRY DATA: {data}",
                "EXIT"
            ]
            return jsonify({"ok": True, "dry": True, "cmds": cmds})
        with Shell(host, ssh_user, ssh_pwd, timeout=90) as sh:
            sh.sendline(f"/usr/local/bin/ipcli -S {host} -N {cli_user} -P {cli_pwd}")
            sh.read_until(PROMPT_IPCLI, timeout=30)
            sh.sendline(f"MODIFY CLIENTCLASS {CLASS_NAME}")
            sh.read_until(PROMPT_CLASS, timeout=20)
            sh.sendline(f"DELETE CLIENTCLASSENTRY DATA: {data}")
            time.sleep(0.05)
            sh.sendline("EXIT")
            out = sh.read_until(PROMPT_IPCLI, timeout=20)
            return jsonify({"ok": True, "result_tail": out[-800:]})
    except Exception as e:
        current_app.logger.exception("cgnat_delete_error")
        return jsonify({"ok": False, "error": str(e)}), 500
