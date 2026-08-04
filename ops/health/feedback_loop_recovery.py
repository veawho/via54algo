#!/usr/local/lib/hermes-agent/venv/bin/python3
"""P14-T2: feedback_loop_recovery.py

Reconcile the FeedbackStore on-disk JSONL with the Redis SET.

Why needed:
  - service process sometimes loses local JSONL writes (disk full, exception
    during _persist caught silently, or service restarted during boot before
    dir was mounted).
  - Redis SET is the authoritative *recent* record list (since it gets every
    record via atomic sadd, even when disk writes fail).
  - Redis stats hash tracks lifetime totals but doesn't keep per-record data.

This script:
  1. Reads Redis SET algo:feedback:examples members as JSON records.
  2. Computes missing records (in stats hash but not in disk JSONL) by query_hash.
  3. Backfills disk JSONL with the Redis SET members that are not yet on disk.
  4. Reports recovery: n_in_redis_set, n_in_disk, n_recovered, n_remain_unrecoverable.

Output:
  - Appends only NEW records to /root/data/feedback/feedback.jsonl (idempotent by query_hash+ts)
  - Writes /root/data/feedback_recovery.last.json report
  - Logs /root/logs/feedback_loop/recovery_<YYYY-MM-DD>.json
  - Alerts to /root/logs/feedback_loop/alerts.log when recovery was performed

Self-test: --self-test
"""
from __future__ import annotations
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import redis as _redis_mod
except ImportError:
    _redis_mod = None

ROOT = Path("/root")
FEEDBACK_DIR = ROOT / "data" / "feedback"
FEEDBACK_PATH = FEEDBACK_DIR / "feedback.jsonl"
LOG_DIR = ROOT / "logs" / "feedback_loop"
LOG_DIR.mkdir(parents=True, exist_ok=True)
ALERTS_LOG = LOG_DIR / "alerts.log"
META_FILE = ROOT / "data" / "feedback_recovery.last.json"

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
REDIS_SET_KEY = "algo:feedback:examples"
REDIS_STATS_KEY = "algo:feedback:stats"


def _redis():
    if _redis_mod is None:
        return None
    try:
        r = _redis_mod.from_url(REDIS_URL, decode_responses=True)
        r.ping()
        return r
    except Exception:
        return None


def _load_disk_hashes(path: Path) -> set:
    """Set of (query_hash, ts) tuples present on disk."""
    if not path.exists():
        return set()
    out = set()
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                qh = d.get("query_hash")
                ts = d.get("ts", 0)
                if qh:
                    out.add((qh, ts))
            except json.JSONDecodeError:
                continue
    return out


def _load_redis_records(r) -> list:
    """Parse every member of Redis SET into a dict; skip unparsable."""
    if r is None:
        return []
    out = []
    try:
        members = list(r.smembers(REDIS_SET_KEY))
    except Exception:
        return []
    for m in members:
        try:
            d = json.loads(m)
            out.append(d)
        except json.JSONDecodeError:
            continue
    return out


def _append_to_disk(records: list, path: Path) -> int:
    """Append records to disk JSONL. Returns count written."""
    if not records:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with path.open("a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            n += 1
    return n


def run_recovery(dry_run: bool = False) -> dict:
    r = _redis()
    redis_available = r is not None

    # Authoritative stats (lifetime counters)
    stats = {}
    if r:
        try:
            stats = r.hgetall(REDIS_STATS_KEY) or {}
        except Exception:
            stats = {}
    auth_total = int(stats.get("total", 0))
    auth_correct = int(stats.get("correct", 0))
    auth_corrected = int(stats.get("corrected", 0))

    # Disk baseline
    disk_hashes = _load_disk_hashes(FEEDBACK_PATH)
    disk_count = len(disk_hashes)

    # Redis SET records
    redis_records = _load_redis_records(r)
    redis_n = len(redis_records)

    # What to recover: Redis records whose (query_hash, ts) not on disk
    to_recover = []
    for rec in redis_records:
        key = (rec.get("query_hash"), rec.get("ts", 0))
        if key not in disk_hashes:
            to_recover.append(rec)
    n_recover = len(to_recover)

    # Recovery action
    if not dry_run and n_recover > 0:
        _append_to_disk(to_recover, FEEDBACK_PATH)
        # Re-read disk to reflect post-recovery state
        disk_hashes = _load_disk_hashes(FEEDBACK_PATH)
        disk_count = len(disk_hashes)
    disk_size = FEEDBACK_PATH.stat().st_size if FEEDBACK_PATH.exists() else 0

    # Records that exist in stats but were never in SET (unrecoverable per-query)
    unrecoverable = max(auth_total - redis_n, 0)

    report = {
        "ok": True,
        "redis_available": redis_available,
        "ts": time.time(),
        "iso": datetime.now(timezone.utc).isoformat(),
        "dry_run": dry_run,
        "stats": {
            "authoritative_total": auth_total,
            "authoritative_correct": auth_correct,
            "authoritative_corrected": auth_corrected,
        },
        "disk": {
            "path": str(FEEDBACK_PATH),
            "records": disk_count,
            "size_bytes": disk_size,
        },
        "redis": {
            "set_key": REDIS_SET_KEY,
            "set_size": redis_n,
        },
        "recovery": {
            "candidate_count": n_recover,
            "recovered_count": 0 if dry_run else n_recover,
            "unrecoverable_count": unrecoverable,
        },
        "alerts": [],
    }

    if redis_available is False:
        report["ok"] = False
        report["reason"] = "redis_unavailable"
        return report

    # Alert conditions
    if redis_n > 50 and disk_count == 0:
        report["alerts"].append({
            "type": "disk_empty_but_redis_has_data",
            "redis_n": redis_n,
            "disk_n": disk_count,
        })
    if n_recover > 0:
        report["alerts"].append({
            "type": "recovered_records",
            "count": n_recover,
            "dry_run": dry_run,
        })
    if unrecoverable > 0:
        report["alerts"].append({
            "type": "records_unrecoverable",
            "count": unrecoverable,
            "reason": "present_in_stats_hash_but_not_in_examples_set",
        })

    # Write meta
    META_FILE.write_text(json.dumps(report, ensure_ascii=False, indent=2))

    # Daily log
    day_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    log_path = LOG_DIR / f"recovery_{day_tag}.json"
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(report, ensure_ascii=False) + "\n")

    # Alerts
    if report["alerts"]:
        with ALERTS_LOG.open("a", encoding="utf-8") as fh:
            for a in report["alerts"]:
                fh.write(f"{report['iso']}\t{a['type']}\t{json.dumps(a, ensure_ascii=False)}\n")

    return report


def _self_test() -> int:
    """In-process self-test. Returns exit code (0 = pass)."""
    print("[self-test] starting feedback_loop_recovery.py")
    print(f"[self-test] feedback file: {FEEDBACK_PATH}")
    print(f"[self-test] meta file:     {META_FILE}")

    # 1. dry run
    r1 = run_recovery(dry_run=True)
    assert "ok" in r1, "report missing 'ok' key"
    print(f"[self-test] T1 dry_run ok={r1['ok']}, redis_n={r1['redis']['set_size']}, disk={r1['disk']['records']}")

    # 2. real run
    r2 = run_recovery(dry_run=False)
    assert r2["redis_available"], "redis not available in self-test"
    # candidate_count should be >= 0
    assert r2["recovery"]["candidate_count"] >= 0
    print(f"[self-test] T2 real ok={r2['ok']}, recovered={r2['recovery']['recovered_count']}")

    # 3. idempotent: second run should recover 0 new
    r3 = run_recovery(dry_run=False)
    assert r3["recovery"]["candidate_count"] == 0, f"idempotent check failed: {r3['recovery']}"
    print(f"[self-test] T3 idempotent: candidate=0 ✅")

    # 4. disk file should have grown if recovery happened
    if r2["recovery"]["recovered_count"] > 0:
        sz_after = FEEDBACK_PATH.stat().st_size
        assert sz_after > 0, "disk file empty after recovery"
        print(f"[self-test] T4 disk file size after recovery: {sz_after} bytes ✅")

    print("[self-test] ALL PASS")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--self-test", action="store_true", help="Run self-test")
    ap.add_argument("--dry-run", action="store_true", help="Don't write disk")
    ap.add_argument("--json", action="store_true", help="Output JSON only")
    args = ap.parse_args()

    if args.self_test:
        return _self_test()

    report = run_recovery(dry_run=args.dry_run)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"redis_available: {report['redis_available']}")
        if report["redis_available"]:
            print(f"  redis SET:        {report['redis']['set_size']} records")
            print(f"  disk JSONL:       {report['disk']['records']} records ({report['disk']['size_bytes']} bytes)")
            print(f"  authoritative:    total={report['stats']['authoritative_total']}  "
                  f"correct={report['stats']['authoritative_correct']}  "
                  f"corrected={report['stats']['authoritative_corrected']}")
            rec = report["recovery"]
            print(f"  recovery:         candidate={rec['candidate_count']}  "
                  f"recovered={rec['recovered_count']}  "
                  f"unrecoverable={rec['unrecoverable_count']}")
            if report["alerts"]:
                print(f"  alerts:           {[a['type'] for a in report['alerts']]}")
        else:
            print("  (no redis)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
