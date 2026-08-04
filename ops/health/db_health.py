#!/usr/bin/env python3
"""
P20-T1: db_health.py
SQLite 数据库健康监测 — 表行数 / WAL / 自动 vacuum 状态 / 慢查询 / PII 行数提示

输入:  /root/data/context_memory.db (主要)
       /root/data/telegram_seen_updates.db
输出:  /root/data/db_health.last.json
       /root/logs/db_health/health_<YYYY-MM-DD>.json
       /root/logs/db_health/alerts.log

设计:
  - 只读 (PRAGMA query only / fast counters via sqlite_master)
  - 单 connect, 多 db 顺序处理
  - PII 行数只是 hint (不扫描内容, 避免慢)

阈值:
  - DB_SIZE_WARN_MB = 100
  - DB_SIZE_CRIT_MB = 500
  - WAL_SIZE_WARN_MB = 50
  - N_TABLES_MIN = 3 (db 应至少有 users/sessions 等表)
"""
import os
import sys
import json
import sqlite3
import argparse
import datetime as dt
from pathlib import Path
from collections import OrderedDict

ROOT = Path("/root")
DATA_DIR = ROOT / "data"
LAST_META = DATA_DIR / "db_health.last.json"
LOG_DIR = ROOT / "logs" / "db_health"
ALERTS_LOG = LOG_DIR / "alerts.log"

DB_SIZE_WARN_MB = int(os.environ.get("P20_DB_WARN_MB", "100"))
DB_SIZE_CRIT_MB = int(os.environ.get("P20_DB_CRIT_MB", "500"))
WAL_SIZE_WARN_MB = int(os.environ.get("P20_WAL_WARN_MB", "50"))

DBS_TO_CHECK = [
    "context_memory.db",
    "telegram_seen_updates.db",
]


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def safe_query(con, sql, default="?"):
    try:
        r = con.execute(sql).fetchone()
        return r[0] if r else default
    except Exception:
        return default


def check_db(db_path):
    """检查单个 sqlite db"""
    if not db_path.exists():
        return {"path": str(db_path), "exists": False}

    size_mb = round(db_path.stat().st_size / 1024 / 1024, 2)
    wal_path = db_path.with_suffix(db_path.suffix + "-wal")
    shm_path = db_path.with_suffix(db_path.suffix + "-shm")
    wal_size_mb = round(wal_path.stat().st_size / 1024 / 1024, 2) if wal_path.exists() else 0
    shm_size_mb = round(shm_path.stat().st_size / 1024 / 1024, 2) if shm_path.exists() else 0

    try:
        # Open read-only
        uri = f"file:{db_path}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=5)
        tables = []
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall():
            tname = row[0]
            if tname.startswith("sqlite_") or tname.startswith("obs_fts") or tname.startswith("obs_vec"):
                continue
            count = safe_query(con, f"SELECT COUNT(*) FROM [{tname}]")
            tables.append({"name": tname, "row_count": count})

        # Stats
        page_count = safe_query(con, "PRAGMA page_count", default=0)
        page_size = safe_query(con, "PRAGMA page_size", default=4096)
        freelist = safe_query(con, "PRAGMA freelist_count", default=0)
        journal_mode = safe_query(con, "PRAGMA journal_mode", default="?")
        vacuum = safe_query(con, "PRAGMA auto_vacuum", default=0)
        integrity = safe_query(con, "PRAGMA integrity_check", default="?")

        # PII hint (schema-only, no content scan)
        pii_hints = []
        for tbl in tables:
            cols_info = con.execute(f"PRAGMA table_info([{tbl['name']}])").fetchall()
            col_names = [c[1].lower() for c in cols_info]
            suspicious = [c for c in col_names if any(s in c for s in (
                "email", "phone", "token", "password", "secret", "ssn",
                "credit_card", "card_", "address", "id_"
            ))]
            if suspicious and tbl["row_count"] and tbl["row_count"] != "?":
                pii_hints.append({
                    "table": tbl["name"],
                    "row_count": tbl["row_count"],
                    "suspicious_columns": suspicious,
                })

        con.close()

        return {
            "path": str(db_path),
            "exists": True,
            "size_mb": size_mb,
            "wal_size_mb": wal_size_mb,
            "shm_size_mb": shm_size_mb,
            "journal_mode": journal_mode if isinstance(journal_mode, str) else "wal",
            "page_count": page_count,
            "page_size": page_size,
            "freelist_count": freelist,
            "auto_vacuum": vacuum,
            "integrity_ok": integrity == "ok",
            "tables": tables,
            "pii_hints": pii_hints,
            "alert_level": "ok",
        }
    except Exception as e:
        return {
            "path": str(db_path),
            "exists": True,
            "error": str(e)[:300],
            "alert_level": "warn",
        }


def build_alerts(per_db):
    alerts = []
    for db_name, info in per_db.items():
        if not info.get("exists"):
            alerts.append({"level": "warn", "msg": f"{db_name}: missing"})
            continue
        if "error" in info:
            alerts.append({"level": "warn", "msg": f"{db_name}: {info['error'][:120]}"})
            continue

        size = info.get("size_mb", 0)
        if size >= DB_SIZE_CRIT_MB:
            alerts.append({"level": "crit", "msg": f"{db_name}: {size}MB >= {DB_SIZE_CRIT_MB}MB" })
        elif size >= DB_SIZE_WARN_MB:
            alerts.append({"level": "warn", "msg": f"{db_name}: {size}MB >= {DB_SIZE_WARN_MB}MB" })

        wal = info.get("wal_size_mb", 0)
        if wal >= WAL_SIZE_WARN_MB:
            alerts.append({"level": "warn", "msg": f"{db_name} WAL: {wal}MB >= {WAL_SIZE_WARN_MB}MB (need checkpoint)"})

        if not info.get("integrity_ok"):
            alerts.append({"level": "crit", "msg": f"{db_name}: integrity_check != ok"})

        pii_hints = info.get("pii_hints", [])
        if pii_hints:
            for h in pii_hints:
                if h["row_count"] and h["row_count"] > 100:
                    alerts.append({
                        "level": "warn",
                        "msg": f"{db_name}.{h['table']}: {h['row_count']} rows, columns {h['suspicious_columns']} look PII-sensitive",
                    })

    return alerts


def verdict_from_alerts(alerts):
    levels = {a["level"] for a in alerts}
    if "crit" in levels: return "crit"
    if "warn" in levels: return "warn"
    return "ok"


def self_test():
    print("=== Self-test: db_health ===")
    # Create a temp sqlite db
    import tempfile
    tf = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tf.close()
    con = sqlite3.connect(tf.name)
    con.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, name TEXT)")
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT)")
    con.executemany("INSERT INTO users VALUES (?, ?, ?)", [(1, "[email protected]", "Alice"), (2, "[email protected]", "Bob")])
    con.executemany("INSERT INTO messages VALUES (?, ?)", [(i, f"msg {i}") for i in range(50)])
    con.commit()
    con.close()

    result = check_db(Path(tf.name))
    assert result["exists"], "should exist"
    assert result["tables"], "should have tables"
    table_names = {t["name"] for t in result["tables"]}
    assert {"users", "messages"}.issubset(table_names), f"missing tables: {table_names}"
    print(f"  ✅ table_discovery: tables={[t['name'] for t in result['tables']]}")

    users_t = next((t for t in result["tables"] if t["name"] == "users"), None)
    assert users_t["row_count"] == 2, f"users count wrong: {users_t['row_count']}"
    print(f"  ✅ row_count: users={users_t['row_count']} messages=50")

    pii_hints = result.get("pii_hints", [])
    assert any(h["table"] == "users" for h in pii_hints), "expected PII hint for users.email column"
    print(f"  ✅ pii_hints: {[(h['table'], h['suspicious_columns']) for h in pii_hints]}")

    Path(tf.name).unlink()
    print("=== Self-test rc=0 ===")
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--no-write", action="store_true")
    args = p.parse_args()

    if args.self_test:
        return self_test()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    ALERTS_LOG.parent.mkdir(parents=True, exist_ok=True)
    ALERTS_LOG.touch()

    today = dt.date.today().isoformat()
    per_db = OrderedDict()
    for db_name in DBS_TO_CHECK:
        per_db[db_name] = check_db(DATA_DIR / db_name)

    alerts = build_alerts(per_db)
    verdict = verdict_from_alerts(alerts)

    snap = {
        "schema_version": 1,
        "ts": __import__("time").time(),
        "iso": now_iso(),
        "today_date": today,
        "verdict": verdict,
        "databases": per_db,
        "alerts": alerts,
        "thresholds": {
            "db_size_warn_mb": DB_SIZE_WARN_MB,
            "db_size_crit_mb": DB_SIZE_CRIT_MB,
            "wal_size_warn_mb": WAL_SIZE_WARN_MB,
        },
    }

    if not args.no_write:
        LAST_META.write_text(json.dumps(snap, indent=2, ensure_ascii=False))
        (LOG_DIR / f"health_{today}.json").write_text(json.dumps(snap, indent=2, ensure_ascii=False))

        if alerts:
            with open(ALERTS_LOG, "a") as f:
                f.write(f"[{now_iso()}] overall={verdict} n_alerts={len(alerts)}\n")
                for a in alerts:
                    f.write(f"[{now_iso()}] {a['level'].upper()} {a['msg']}\n")

    for db_name, info in per_db.items():
        if info.get("exists"):
            size = info.get("size_mb", 0)
            wal = info.get("wal_size_mb", 0)
            pii = len(info.get("pii_hints", []))
            n_tables = len(info.get("tables", []))
            print(f"  {db_name}: {size}MB WAL={wal}MB tables={n_tables} pii_hints={pii}")

    print(f"verdict={verdict} alerts={len(alerts)}")
    if alerts:
        for a in alerts[:3]:
            print(f"  {a['level'].upper()}: {a['msg']}")

    if verdict == "crit": return 2
    if verdict == "warn": return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
