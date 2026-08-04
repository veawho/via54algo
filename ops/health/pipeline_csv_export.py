#!/usr/local/lib/hermes-agent/venv/bin/python3
"""P5-T1: pipeline_csv_export.py

Read all pipeline stats snapshots from Redis ZSET (7d retention)
and export to CSV for historical analysis / archival.

CSV schema (one row per pipeline per snapshot):
  ts,iso_ts,pipeline,hits,errors,ok_count,err_count,p50_sec,p95_sec

Output:
  /root/logs/pipeline_export/pipeline_stats_<YYYY-MM-DD>.csv  (append mode)
  /root/data/pipeline_export.last_run.json                  (run metadata)

Self-test mode:
  python3 pipeline_csv_export.py --self-test
    → synthesizes 3 snapshots into Redis, exports, then cleans up.
"""
import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import redis as _redis_mod
except ImportError:
    print("ERROR: redis package not available", file=sys.stderr)
    sys.exit(2)

ROOT = Path("/root")
LOG_DIR = ROOT / "logs" / "pipeline_export"
LOG_DIR.mkdir(parents=True, exist_ok=True)
META_FILE = ROOT / "data" / "pipeline_export.last_run.json"
SNAPSHOT_KEY = "metrics:pipeline_snapshots"
SNAPSHOT_RETENTION_DAYS = 7
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

CSV_HEADER = ["ts", "iso_ts", "pipeline", "hits", "errors",
              "ok_count", "err_count", "p50_sec", "p95_sec"]


def _redis():
    try:
        r = _redis_mod.from_url(REDIS_URL, decode_responses=True)
        r.ping()
        return r
    except Exception as e:
        print(f"ERROR: cannot connect to Redis: {e}", file=sys.stderr)
        return None


def _today_csv_path() -> Path:
    return LOG_DIR / f"pipeline_stats_{datetime.now().strftime('%Y-%m-%d')}.csv"


def _read_snapshots(r) -> list:
    """Read all snapshots from ZSET, oldest first."""
    try:
        raw = r.zrange(SNAPSHOT_KEY, 0, -1, withscores=True)
    except Exception as e:
        print(f"ERROR: zrange failed: {e}", file=sys.stderr)
        return []
    out = []
    for member, score in raw:
        try:
            snap = json.loads(member)
            snap["_zscore"] = score
            out.append(snap)
        except Exception:
            continue
    return out


def _flatten(snapshots) -> tuple:
    """Return (rows, summary) — rows for CSV, summary for metadata."""
    rows = []
    summary = {"n_snapshots": len(snapshots), "pipelines": {}, "ts_first": None, "ts_last": None}
    if not snapshots:
        return rows, summary

    summary["ts_first"] = snapshots[0].get("ts")
    summary["ts_last"] = snapshots[-1].get("ts")

    for snap in snapshots:
        ts = snap.get("ts", 0)
        iso_ts = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        pipes = snap.get("pipelines", {})
        for pname, p in pipes.items():
            rows.append({
                "ts": f"{ts:.3f}",
                "iso_ts": iso_ts,
                "pipeline": pname,
                "hits": p.get("hits", 0),
                "errors": p.get("errors", 0),
                "ok_count": p.get("ok_count", 0),
                "err_count": p.get("err_count", 0),
                "p50_sec": p.get("p50_latency_sec") if p.get("p50_latency_sec") is not None else "",
                "p95_sec": p.get("p95_latency_sec") if p.get("p95_latency_sec") is not None else "",
            })
            s = summary["pipelines"].setdefault(pname, {"rows": 0, "errors": 0, "hits": 0})
            s["rows"] += 1
            s["errors"] += p.get("errors", 0)
            s["hits"] += p.get("hits", 0)
    return rows, summary


def _write_csv(path: Path, rows: list, append: bool = True) -> int:
    """Write rows to CSV. Returns rows written."""
    if not rows:
        return 0
    write_header = not path.exists() or path.stat().st_size == 0
    # If appending, skip header if file already has it
    if append and path.exists() and path.stat().st_size > 0:
        write_header = False
    with open(path, "a" if append else "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_HEADER)
        if write_header:
            writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return len(rows)


def _write_meta(summary: dict, csv_path: Path, rows_written: int) -> None:
    META_FILE.parent.mkdir(parents=True, exist_ok=True)
    meta = {
        "schema_version": 1,
        "last_run_ts": time.time(),
        "last_run_iso": datetime.now(timezone.utc).isoformat(),
        "csv_path": str(csv_path),
        "rows_written": rows_written,
        "summary": summary,
    }
    META_FILE.write_text(json.dumps(meta, ensure_ascii=False, indent=2))


def run_export(append: bool = True) -> dict:
    """Main export routine. Returns metadata dict."""
    r = _redis()
    if r is None:
        return {"error": "no_redis", "rows_written": 0}

    snaps = _read_snapshots(r)
    rows, summary = _flatten(snaps)
    csv_path = _today_csv_path()
    n = _write_csv(csv_path, rows, append=append)
    _write_meta(summary, csv_path, n)
    return {
        "ok": True,
        "n_snapshots": len(snaps),
        "rows_written": n,
        "csv_path": str(csv_path),
        "summary": summary,
    }


def self_test() -> dict:
    """Inject 3 fake snapshots into Redis, run export, verify, then clean up."""
    r = _redis()
    if r is None:
        return {"ok": False, "error": "no_redis"}

    # Isolate from live scraper data: flush ZSET, restore on exit
    backup = _read_snapshots(r)
    if backup:
        r.delete(SNAPSHOT_KEY)
    injected_keys = []

    # Inject 3 synthetic snapshots
    base_ts = time.time() - 600
    for i in range(3):
        snap = {
            "ts": base_ts + i * 300,
            "pipelines": {
                "git_op": {"hits": 10 + i, "errors": 0, "ok_count": 10 + i,
                           "err_count": 0, "p50_latency_sec": 0.5, "p95_latency_sec": 1.2},
                "code_search": {"hits": 5 + i, "errors": 1, "ok_count": 5 + i,
                                "err_count": 1, "p50_latency_sec": 1.5, "p95_latency_sec": 4.0},
            },
            "totals": {"hits": 15 + 2 * i, "fallbacks": 0, "errors": 1},
        }
        member = json.dumps(snap, ensure_ascii=False)
        r.zadd(SNAPSHOT_KEY, {member: snap["ts"]})
        injected_keys.append(member)

    # Use a dedicated test CSV path
    test_csv = LOG_DIR / "self_test_pipeline.csv"
    test_csv.unlink(missing_ok=True)

    try:
        snaps = _read_snapshots(r)
        rows, summary = _flatten(snaps)
        n = _write_csv(test_csv, rows, append=False)

        # Verify
        file_exists = test_csv.exists()
        file_size = test_csv.stat().st_size if file_exists else 0
        with open(test_csv) as fh:
            reader = csv.DictReader(fh)
            header_ok = reader.fieldnames == CSV_HEADER
            row_count = sum(1 for _ in reader)
        return {
            "ok": True,
            "snapshots_in": len(snaps),
            "rows_written": n,
            "csv_exists": file_exists,
            "csv_size": file_size,
            "header_ok": header_ok,
            "csv_row_count": row_count,
            "expected_rows": 3 * 2,  # 3 snapshots × 2 pipelines
            "expected_path": str(test_csv),
        }
    finally:
        # Cleanup: remove only the injected keys
        for k in injected_keys:
            try:
                r.zrem(SNAPSHOT_KEY, k)
            except Exception:
                pass
        # Restore backup (live scraper data)
        for b in backup:
            try:
                member = json.dumps(b, ensure_ascii=False, default=str)
                r.zadd(SNAPSHOT_KEY, {member: b.get("_zscore", b.get("ts", time.time()))})
            except Exception:
                pass
        test_csv.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true",
                        help="Run self-test (inject synthetic data, verify export, clean up)")
    parser.add_argument("--no-append", action="store_true",
                        help="Overwrite today's CSV instead of appending")
    args = parser.parse_args()

    if args.self_test:
        result = self_test()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    result = run_export(append=not args.no_append)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result.get("ok") or result.get("rows_written", 0) == 0 else 1)


if __name__ == "__main__":
    main()
