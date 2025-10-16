# db.py
from __future__ import annotations
import os
from typing import Dict, List, Any
from urllib.parse import quote_plus
from concurrent.futures import ThreadPoolExecutor, as_completed
from sqlalchemy import create_engine, text

# 只從 .env 拿密碼（.env 由 app/__init__.py 先 load）
BCC_PWD   = os.getenv("BCC_PASSWORD", "")
ISC_PWD   = os.getenv("ISC_PASSWORD", "")
CGNAT_PWD = os.getenv("CGNAT_PASSWORD", "")

# 連線組態（密碼從環境變數來）
CFG = {
    "bcc": {
        "nty":  {"host":"10.10.96.45",  "database":"BCC2", "user":"bccop", "pwd": BCC_PWD},
        "best": {"host":"10.10.100.38","database":"BCC3", "user":"bccop", "pwd": BCC_PWD},
        "sh":   {"host":"192.168.9.45","database":"BCC",  "user":"bccop", "pwd": BCC_PWD},
        "cy":   {"host":"192.168.19.45","database":"BCC", "user":"bccop", "pwd": BCC_PWD},
        "cctv": {"host":"172.29.3.63","database":"BCC3", "user":"bccop", "pwd": BCC_PWD},
    },
    "isc": {
        "nty":  {"host":"192.168.81.43","database":"Syslog","user":"heop", "pwd": ISC_PWD},
        "best": {"host":"192.168.82.109","database":"Syslog","user":"heop", "pwd": ISC_PWD},
        "sh":   {"host":"192.168.83.109","database":"Syslog","user":"heop", "pwd": ISC_PWD},
        "cy":   {"host":"192.168.84.109","database":"Syslog","user":"heop", "pwd": ISC_PWD},
        "cctv": {"host":"172.26.193.1","database":"Syslog","user":"heop", "pwd": ISC_PWD},
    },
    "cgnat": {
        "core": {"host":"10.10.6.67","database":"CGNAT","user":"heop","pwd": CGNAT_PWD}
    },
    # cgnat_current_* 表名
    "cgnat_current_tables": [
        "cgnat_current_best",
        "cgnat_current_cctv",
        "cgnat_current_nty",
    ],
}

_INITIALIZED = False
_ENGINES_BCC: Dict[str, Any] = {}
_ENGINES_ISC: Dict[str, Any] = {}
_ENGINE_CGNAT: Any = None

def _mk_engine(host: str, database: str, user: str, pwd: str):
    # 密碼要做 URL encode，避免 @ / : 等特殊字元破壞連線字串
    pwd_q = quote_plus(pwd or "")
    url = f"mysql+pymysql://{user}:{pwd_q}@{host}:3306/{database}?charset=utf8"
    return create_engine(
        url,
        pool_size=5,
        max_overflow=5,
        pool_pre_ping=True,
        pool_recycle=1800,
    )

def db_init(_app=None) -> None:
    """初始化全域連線池（可重複呼叫；與 Flask 無強耦合）。"""
    global _INITIALIZED, _ENGINES_BCC, _ENGINES_ISC, _ENGINE_CGNAT
    if _INITIALIZED:
        return
    _ENGINES_BCC = {k: _mk_engine(**v) for k, v in CFG["bcc"].items()}
    _ENGINES_ISC = {k: _mk_engine(**v) for k, v in CFG["isc"].items()}
    _ENGINE_CGNAT = _mk_engine(**CFG["cgnat"]["core"])
    _INITIALIZED = True

def get_bcc_engines() -> Dict[str, Any]:
    return _ENGINES_BCC

def get_isc_engines() -> Dict[str, Any]:
    return _ENGINES_ISC

def get_cgnat_engine():
    return _ENGINE_CGNAT

def get_cgnat_current_tables() -> List[str]:
    return CFG["cgnat_current_tables"]

def parallel_query(engines: Dict[str, Any], sql: str, params: Dict[str, Any], src_prefix: str) -> List[Dict[str, Any]]:
    """用多線程同時打多個庫，回傳統一結構。"""
    results: List[Dict[str, Any]] = []

    def _work(name: str, engine):
        with engine.begin() as conn:
            rows = conn.execute(text(sql), params).mappings().all()
            return name, [dict(r) for r in rows]

    if not engines:
        return results

    with ThreadPoolExecutor(max_workers=min(8, len(engines))) as ex:
        futs = {ex.submit(_work, n, e): n for n, e in engines.items()}
        for fut in as_completed(futs):
            name, rows = fut.result()
            for r in rows:
                r["source"] = src_prefix.upper()
                r["db"] = f"{src_prefix}:{name}"
            results.extend(rows)
    return results

def db_shutdown() -> None:
    try:
        for e in _ENGINES_BCC.values():
            e.dispose()
        for e in _ENGINES_ISC.values():
            e.dispose()
        if _ENGINE_CGNAT:
            _ENGINE_CGNAT.dispose()
    except Exception:
        pass