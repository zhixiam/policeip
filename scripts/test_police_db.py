#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一次測 BCC / ISC / CGNAT 的連線；會印 OK/ERROR 與耗時。
用法：
  python -m scripts.test_police_db
或
  python scripts/test_police_db.py --group all
"""

from __future__ import annotations
import sys, time, argparse
from pathlib import Path
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from concurrent.futures import ThreadPoolExecutor, as_completed

# 讓腳本能 import 到 app 專案
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# 先載入 .env
load_dotenv(ROOT / ".env")

# 從「police_ip 底下的 db.py」匯入
from app.blueprints.police_ip.db import (  # noqa: E402
    db_init, get_bcc_engines, get_isc_engines, get_cgnat_engine, db_shutdown
)

def ping_one(name: str, engine):
    t0 = time.perf_counter()
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return name, True, "OK", int((time.perf_counter() - t0) * 1000)
    except (SQLAlchemyError, Exception) as e:
        return name, False, f"{type(e).__name__}: {e}", int((time.perf_counter() - t0) * 1000)

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", choices=["all", "bcc", "isc", "cgnat"], default="all")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    db_init()  # 冪等

    targets = {}
    if args.group in ("all", "bcc"):
        targets.update({f"bcc:{k}": e for k, e in get_bcc_engines().items()})
    if args.group in ("all", "isc"):
        targets.update({f"isc:{k}": e for k, e in get_isc_engines().items()})
    if args.group in ("all", "cgnat"):
        targets["cgnat:core"] = get_cgnat_engine()

    if not targets:
        print("沒有任何目標可測。")
        return 2

    print("=== 全庫健康檢查 ===")
    max_workers = min(args.workers, max(1, len(targets)))
    results = []
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        futs = {ex.submit(ping_one, n, e): n for n, e in targets.items()}
        for f in as_completed(futs):
            results.append(f.result())

    results.sort(key=lambda r: r[0])
    fails = 0
    for name, ok, msg, ms in results:
        if ok: print(f"{name:<12} -> OK ({ms}ms)")
        else:
            print(f"{name:<12} -> ERROR ({ms}ms): {msg}")
            fails += 1

    print(f"\n共 {len(results)} 台，成功 {len(results)-fails}，失敗 {fails}")
    db_shutdown() 
    return 0 if fails == 0 else 1

if __name__ == "__main__":
    raise SystemExit(main())
