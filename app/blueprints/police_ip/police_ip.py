# app/blueprints/police_ip/police_ip.py
from __future__ import annotations
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List, Tuple

from flask import Blueprint, request, jsonify
from sqlalchemy import text

from .db import (
    db_init,
    get_cgnat_engine, get_cgnat_current_tables,
    get_isc_engines, get_bcc_engines,
)

# ==== 計時 / 併發工具 =========================================================
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError

def _ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)

def parallel_query_diag_local(
    engines: Dict[str, Any],
    sql: str,
    params: Dict[str, Any],
    src_prefix: str,
    overall_timeout: float = 6.0,
    stop_on_first_hit: bool = False,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """
    並行查詢並回傳診斷：
      - diag['per_db']: 每分站的 elapsed_ms / count / error (None|timeout|cancelled|repr(e))
      - diag['total_ms']: 本批次實際花費毫秒
    """
    results: List[Dict[str, Any]] = []
    details: List[Dict[str, Any]] = []
    if not engines:
        return results, {"per_db": [], "total_ms": 0}

    t_all = time.perf_counter()

    def _work(name: str, engine):
        t0 = time.perf_counter()
        try:
            with engine.begin() as conn:
                rows = conn.execute(text(sql), params).mappings().all()
                rows = [dict(r) for r in rows]
            return name, rows, _ms(t0), None
        except Exception as e:
            return name, [], _ms(t0), repr(e)

    ex = ThreadPoolExecutor(max_workers=min(8, len(engines)))
    futs = {ex.submit(_work, n, e): n for n, e in engines.items()}

    early_return = False
    early_results: List[Dict[str, Any]] | None = None
    early_details: List[Dict[str, Any]] | None = None
    early_total_ms: int | None = None

    try:
        for fut in as_completed(futs, timeout=overall_timeout):
            name = futs[fut]
            n, rows, elapsed, err = fut.result()
            for r in rows:
                r["source"] = src_prefix.upper()
                r["db"] = f"{src_prefix}:{name}"
            results.extend(rows)
            details.append({
                "db": f"{src_prefix}:{name}",
                "elapsed_ms": elapsed,
                "count": len(rows),
                "error": err,
            })
            if stop_on_first_hit and rows and not early_return:
                for f2, n2 in futs.items():
                    if f2 is fut:
                        continue
                    if not f2.done():
                        details.append({
                            "db": f"{src_prefix}:{n2}",
                            "elapsed_ms": None,
                            "count": 0,
                            "error": "cancelled",
                        })
                        f2.cancel()
                early_return = True
                early_results = list(results)
                early_details = list(details)
                early_total_ms = _ms(t_all)
                break

    except TimeoutError:
        for f2, n2 in futs.items():
            if not f2.done():
                details.append({
                    "db": f"{src_prefix}:{n2}",
                    "elapsed_ms": None,
                    "count": 0,
                    "error": "timeout",
                })
                f2.cancel()
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    if early_return and early_results is not None and early_details is not None and early_total_ms is not None:
        return early_results, {"per_db": early_details, "total_ms": early_total_ms}

    return results, {"per_db": details, "total_ms": _ms(t_all)}

# ==== Flask blueprint =========================================================
police_bp = Blueprint("police_ip", __name__)

# ---- helpers ----
def parse_time(s: str) -> datetime:
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")

WINDOW_HOURS = 12  # 以使用者提供的時間 t0 為中心，前後各 12 小時

def build_window_isc(t0: datetime) -> Tuple[datetime, datetime]:
    """回傳 (t0-12h, t0+12h)"""
    return (t0 - timedelta(hours=WINDOW_HOURS), t0 + timedelta(hours=WINDOW_HOURS))

def build_window_bcc_epoch(t0: datetime) -> Tuple[int, int]:
    """回傳 (t0-12h, t0+12h) 的 epoch 秒"""
    ts_start = int((t0 - timedelta(hours=WINDOW_HOURS)).timestamp())
    ts_end   = int((t0 + timedelta(hours=WINDOW_HOURS)).timestamp())
    return (ts_start, ts_end)

def region_from_cgnat_tbl(tbl: str) -> Optional[str]:
    """
    依 CGNAT current 表名推測對應 ISC 區域：best/nty/sh/cy/cctv
    例如：cgnat_current_best -> 'best'
    """
    if not tbl:
        return None
    for key in ("best", "nty", "sh", "cy", "cctv"):
        if tbl.lower().endswith(key):
            return key
    return None

def _dedup_cgnat_candidates(cands: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    out: List[Dict[str, Any]] = []
    for c in cands:
        key = (c.get("tbl"), c.get("private_addr"), c.get("s_port"), c.get("e_port"))
        if key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out

def normalize_port(v) -> Optional[int]:
    """把輸入轉成 1..65535 的 int；無效或空字串則回 None。"""
    if v is None:
        return None
    if isinstance(v, int):
        return v if 1 <= v <= 65535 else None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            p = int(s)
        except ValueError:
            return None
        return p if 1 <= p <= 65535 else None
    try:
        p = int(v)
        return p if 1 <= p <= 65535 else None
    except Exception:
        return None

# ---- 統一欄位/時間/去重 ------------------------------------------------------
def _fmt_dt(v) -> str:
    """把 datetime 或 epoch(int/float) 轉成 'YYYY-MM-DD HH:MM:SS' 字串。"""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M:%S")
    return str(v)

def _normalize_isc_row(r: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "source": "ISC",
        "db": r.get("db"),
        "ip": r.get("ip"),
        "mac": r.get("mac"),
        "remote_id": r.get("remote_id"),
        "circuit_id": r.get("circuit_id"),
        "startTime": _fmt_dt(r.get("startTime")),
        "endTime": _fmt_dt(r.get("endTime")),
        **({"cgnat": r.get("cgnat")} if r.get("cgnat") else {}),
    }

def _normalize_bcc_row(r: Dict[str, Any]) -> Dict[str, Any]:
    start_epoch = r.get("start_epoch") if "start_epoch" in r else r.get("STARTTIME")
    end_epoch   = r.get("end_epoch")   if "end_epoch"   in r else r.get("STOPTIME")
    return {
        "source": "BCC",
        "db": r.get("db"),
        "ip": r.get("ip"),
        "mac": r.get("mac"),
        "remote_id": r.get("remote_id"),
        "circuit_id": r.get("circuit_id"),
        "startTime": _fmt_dt(start_epoch),
        "endTime": _fmt_dt(end_epoch),
    }

def _merge_and_dedup(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    out: List[Dict[str, Any]] = []
    for r in rows:
        key = (
            r.get("db"), r.get("source"), r.get("ip"), r.get("mac"),
            r.get("remote_id"), r.get("circuit_id"),
            r.get("startTime"), r.get("endTime")
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out

# ---- CGNAT ----
def query_cgnat(public_ip: str, port: Optional[int]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    eng = get_cgnat_engine()
    tables = get_cgnat_current_tables()
    cond_port = " AND :port BETWEEN s_port AND e_port " if port is not None else ""
    rows: List[Dict[str, Any]] = []
    prof_per_table: List[Dict[str, Any]] = []
    t_all = time.perf_counter()

    with eng.begin() as conn:
        for t in tables:
            t_one = time.perf_counter()
            sql = f"""
            SELECT :tbl AS tbl, host, nat_addr, private_addr, s_port, e_port
            FROM {t}
            WHERE nat_addr = :public_ip {cond_port}
            """
            res = conn.execute(
                text(sql), {"tbl": t, "public_ip": public_ip, "port": port}
            ).mappings().all()
            res_list = [dict(r) for r in res]
            rows.extend(res_list)
            prof_per_table.append({
                "table": t,
                "elapsed_ms": _ms(t_one),
                "count": len(res_list),
            })
            # 有指定 port：第一個命中的表就停止
            if port is not None and res_list:
                break

    diag = {
        "total_ms": _ms(t_all),
        "per_table": prof_per_table,
        "count": len(rows),
        "with_port": port is not None,
    }
    return rows, diag

# ---- ISC（條件：start BETWEEN t0±12h 且 end >= t0-12h；可限制只查哪些區域） ----
def query_isc(
    private_ip: str,
    t0: datetime,
    preferred_region: Optional[str] = None,
    only_regions: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    ts_start, ts_end = build_window_isc(t0)
    sql = """
    SELECT ip, mac, remote_id, circuit_id, startTime, endTime
    FROM leasesLog_history
    WHERE ip = :ip
      AND startTime BETWEEN :ts_start AND :ts_end   
      AND endTime   >= :ts_start                    
    ORDER BY endTime DESC
    LIMIT 200
    """
    params = {"ip": private_ip, "ts_start": ts_start, "ts_end": ts_end}

    engines = get_isc_engines()

    # 只查指定區域（完全不觸碰其他站）
    if only_regions:
        only = set(only_regions)
        engines = {k: v for k, v in engines.items() if k in only}

    # 若仍保留多站，就把 preferred_region 排到最前
    if preferred_region and preferred_region in engines:
        ordered = {preferred_region: engines[preferred_region]}
        for k, v in engines.items():
            if k != preferred_region:
                ordered[k] = v
        engines = ordered

    rows, pqdiag = parallel_query_diag_local(
        engines, sql, params, src_prefix="isc",
        overall_timeout=30.0,
        stop_on_first_hit=bool(preferred_region and not only_regions),
    )

    diag = {
        "private_ip": private_ip,
        "total_ms": pqdiag.get("total_ms"),
        "count": len(rows),
        "window": {
            "start": ts_start.strftime("%Y-%m-%d %H:%M:%S"),
            "end": ts_end.strftime("%Y-%m-%d %H:%M:%S"),
            "t0": t0.strftime("%Y-%m-%d %H:%M:%S"),
        },
        "per_db": pqdiag.get("per_db", []),
    }
    return rows, diag

# ---- BCC（條件：STARTTIME BETWEEN t0±12h 且 STOPTIME >= t0-12h） ----
def query_bcc(public_ip: str, t0: datetime) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    ts_start, ts_end = build_window_bcc_epoch(t0)
    sql = """
    SELECT
      IPADDRESS AS ip,
      MACADDRESS AS mac,
      REMOTEID  AS remote_id,
      STARTTIME AS start_epoch,
      STOPTIME  AS end_epoch
    FROM LeaseAudit
    WHERE IPADDRESS = :ip
      AND STARTTIME BETWEEN :ts_start AND :ts_end   
      AND STOPTIME  >= :ts_start                    
    ORDER BY STOPTIME DESC
    LIMIT 200
    """
    params = {"ip": public_ip, "ts_start": ts_start, "ts_end": ts_end}

    rows, pqdiag = parallel_query_diag_local(
        get_bcc_engines(), sql, params, src_prefix="bcc",
        overall_timeout=6.0, stop_on_first_hit=False
    )

    diag = {
        "public_ip": public_ip,
        "total_ms": pqdiag.get("total_ms"),
        "count": len(rows),
        "window_epoch": {"start": ts_start, "end": ts_end},
        "per_db": pqdiag.get("per_db", []),
    }
    return rows, diag

# ---- 路由 --------------------------------------------------------------------
@police_bp.route("/police", methods=["POST"])
def police_lookup():
    db_init()
    t_req = time.perf_counter()

    payload = request.get_json(force=True)
    public_ip = payload.get("public_ip")
    time_str  = payload.get("time")
    raw_port  = payload.get("port")          # 可能是 "" / None / 整數 / 字串
    port_int  = normalize_port(raw_port)     # 正規化為 int 或 None

    if not public_ip or not time_str:
        return jsonify({"error": "public_ip 與 time 為必填"}), 400

    try:
        t0 = parse_time(time_str)
    except Exception:
        return jsonify({"error": "time 需為 'YYYY-MM-DD HH:MM:SS'"}), 400

    # 1) 先判 CGNAT（用正規化後的 port_int）
    cands, diag_cgnat = query_cgnat(public_ip, port_int)

    # === 情況 A：有 CGNAT 候選（只查對應區域的 ISC） ===
    if cands:
        cands_dedup = _dedup_cgnat_candidates(cands)
        targets = cands_dedup if port_int is None else cands_dedup[:1]

        all_hits: List[Dict[str, Any]] = []
        isc_diags: List[Dict[str, Any]] = []

        def _run_one(c: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
            pref = region_from_cgnat_tbl(c["tbl"])
            hits, d = query_isc(
                c["private_addr"], t0,
                preferred_region=pref,
                only_regions=[pref] if pref else None
            )
            for h in hits:
                h.update({"cgnat": {
                    "table": c["tbl"], "host": c.get("host"),
                    "nat_addr": c["nat_addr"], "private_addr": c["private_addr"],
                    "s_port": c["s_port"], "e_port": c["e_port"],
                }})
            d = {
                **d,
                "cgnat": {
                    "table": c["tbl"], "host": c.get("host"),
                    "nat_addr": c["nat_addr"], "private_addr": c["private_addr"],
                    "s_port": c["s_port"], "e_port": c["e_port"],
                }
            }
            return hits, d

        t_iscs = time.perf_counter()
        if port_int is None and len(targets) > 1:
            with ThreadPoolExecutor(max_workers=min(4, len(targets))) as ex:
                futs = [ex.submit(_run_one, c) for c in targets]
                for fut in as_completed(futs):
                    hits, d = fut.result()
                    all_hits.extend(hits)
                    isc_diags.append(d)
        else:
            hits, d = _run_one(targets[0])
            all_hits.extend(hits)
            isc_diags.append(d)
        isc_batch_ms = _ms(t_iscs)

        results_norm = _merge_and_dedup([_normalize_isc_row(r) for r in all_hits])

        return jsonify({
            "input": {"public_ip": public_ip, "time": time_str, "port": raw_port},
            "path": "CGNAT->ISC(pref only, start∈±12h & end≥t0-12h)",
            "cgnat_candidates": cands_dedup,
            "results": results_norm,
            "timings": {
                "request_ms": _ms(t_req),
                "cgnat": diag_cgnat,
                "isc_calls": isc_diags,
                "isc_batch_ms": isc_batch_ms,
            }
        })

    # === 情況 B：無 CGNAT（只查 BCC + ISC[CY, SH]；不觸碰 cctv/best/nty）===
    def _q_bcc():
        return query_bcc(public_ip, t0)

    def _q_isc(pref_region: str):
        rows, d = query_isc(
            public_ip, t0,
            preferred_region=pref_region,
            only_regions=[pref_region]
        )
        return pref_region, rows, d

    bcc_rows, diag_bcc = [], {}
    isc_rows_all, isc_diag_all = [], []

    with ThreadPoolExecutor(max_workers=3) as ex:
        fut_bcc = ex.submit(_q_bcc)
        fut_cy  = ex.submit(_q_isc, "cy")
        fut_sh  = ex.submit(_q_isc, "sh")

        try:
            bcc_rows, diag_bcc = fut_bcc.result()
        except Exception as e:
            diag_bcc = {"error": repr(e)}

        for fut in (fut_cy, fut_sh):
            try:
                pref, rows, d = fut.result()
                isc_rows_all.extend(rows)
                isc_diag_all.append({"preferred_region": pref, **d})
            except Exception as e:
                isc_diag_all.append({"preferred_region": "unknown", "error": repr(e)})

    merged_results = []
    merged_results.extend([_normalize_bcc_row(r) for r in bcc_rows])
    merged_results.extend([_normalize_isc_row(r) for r in isc_rows_all])
    merged_results = _merge_and_dedup(merged_results)

    return jsonify({
        "input": {"public_ip": public_ip, "time": time_str, "port": raw_port},
        "path": "DIRECT->(BCC + ISC[cy, sh] only, start∈±12h & end≥t0-12h)",
        "results": merged_results,      # 前端只看這個即可
        "timings": {
            "request_ms": _ms(t_req),
            "cgnat": diag_cgnat,
            "bcc": diag_bcc,
            "isc_multi": isc_diag_all,  # 只會看到 isc:cy / isc:sh 兩站
        }
    })
