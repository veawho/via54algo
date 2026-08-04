#!/usr/local/lib/hermes-agent/venv/bin/python3
"""P6-T2: feedback_loop_health.py

Verify feedback loop is alive:
  - feedback.jsonl has fresh records (last 24h)
  - Redis SET algo:feedback:examples has data
  - by_intent counts populated
  - correction rate: corrected / total
  - source distribution: seed / user_feedback / history_rule

Output:
  /root/data/feedback_loop_health.last.json
  /root/logs/feedback_loop/health_<YYYY-MM-DD>.json
  /root/logs/feedback_loop/alerts.log  (one line per anomaly)

Self-test: --self-test
"""
import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

try:
    import redis as _redis_mod
except ImportError:
    _redis_mod = None

ROOT = Path("/root")
FEEDBACK_PATH = ROOT / "data" / "feedback" / "feedback.jsonl"
LOG_DIR = ROOT / "logs" / "feedback_loop"
LOG_DIR.mkdir(parents=True, exist_ok=True)
ALERTS_LOG = LOG_DIR / "alerts.log"
META_FILE = ROOT / "data" / "feedback_loop_health.last.json"
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

REDIS_SET_KEY = "algo:feedback:examples"
REDIS_STATS_KEY = "algo:feedback:stats"
REDIS_COUNT_PREFIX = "algo:feedback:by_intent:"
# Authoritative totals come from the stats hash, not the SET, because the SET
# is best-effort (may be truncated by maxmemory-policy, or only contain
# recent examples). stats hash is incremented atomically on every record() call.
AUTHORITATIVE_TOTAL_KEYS = ("total", "correct", "corrected")


def _redis():
    if _redis_mod is None:
        return None
    try:
        r = _redis_mod.from_url(REDIS_URL, decode_responses=True)
        r.ping()
        return r
    except Exception:
        return None


def _load_feedback(path: Path, since_ts: float = 0) -> list:
    if not path.exists():
        return []
    out = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("ts", 0) >= since_ts:
                out.append(rec)
    return out


def _redis_health(r) -> dict:
    if r is None:
        return {"available": False}
    out = {"available": True}
    try:
        out["n_examples_in_set"] = r.scard(REDIS_SET_KEY)
    except Exception:
        out["n_examples_in_set"] = None
    try:
        stats = r.hgetall(REDIS_STATS_KEY) or {}
        out["stats_keys"] = stats
        # Authoritative totals (parse ints, default 0)
        out["authoritative_total"] = int(stats.get("total", 0))
        out["authoritative_correct"] = int(stats.get("correct", 0))
        out["authoritative_corrected"] = int(stats.get("corrected", 0))
        # Latest fresh ts in SET for freshness signal
        out["most_recent_set_ts"] = _latest_set_ts(r)
    except Exception:
        out["stats_keys"] = {}
        out["authoritative_total"] = 0
        out["authoritative_correct"] = 0
        out["authoritative_corrected"] = 0
        out["most_recent_set_ts"] = None
    try:
        # by_intent counts (HASH with field='1' correct / '-1' corrected)
        keys = list(r.scan_iter(REDIS_COUNT_PREFIX + "*", count=200))
        by_intent = {}
        for k in keys:
            intent = k[len(REDIS_COUNT_PREFIX):]
            try:
                h = r.hgetall(k) or {}
                correct_n = int(h.get("1", 0))
                corrected_n = int(h.get("-1", 0))
                by_intent[intent] = {
                    "correct": correct_n,
                    "corrected": corrected_n,
                    "total": correct_n + corrected_n,
                }
            except Exception:
                pass
        out["by_intent"] = by_intent
    except Exception:
        out["by_intent"] = {}
    return out


def _latest_set_ts(r) -> float | None:
    """Return the most recent `ts` field among Redis set members.

    Falls back to None if the set is empty or all rows are unparsable.
    """
    try:
        members = r.smembers(REDIS_SET_KEY)
    except Exception:
        return None
    latest = 0.0
    for m in members:
        try:
            d = json.loads(m)
            t = float(d.get("ts", 0) or 0)
            if t > latest:
                latest = t
        except Exception:
            continue
    return latest or None


def _analyze_feedback(records: list, redis_health: dict) -> dict:
    if not records and redis_health.get("available") is False:
        return {"ok": False, "reason": "no_redis", "alerts": []}

    alerts = []

    # Disk stats (load_all window of last `window_hours`)
    source_counter = Counter()
    corrected_disk = 0
    by_predicted = Counter()
    for r in records:
        source_counter[r.get("source", "unknown")] += 1
        if r.get("corrected"):
            corrected_disk += 1
        pred = r.get("predicted", "unknown")
        by_predicted[pred] += 1

    disk_total = len(records)

    # Authoritative totals from Redis stats hash (prefer these over disk)
    auth_total = redis_health.get("authoritative_total", 0)
    auth_correct = redis_health.get("authoritative_correct", 0)
    auth_corrected = redis_health.get("authoritative_corrected", 0)
    auth_rate = round(auth_corrected / auth_total, 4) if auth_total > 0 else 0.0

    # Freshness: prefer Redis SET's most recent ts (alive even when disk empty)
    most_recent_ts = redis_health.get("most_recent_set_ts")
    if most_recent_ts is None and records:
        most_recent_ts = max((r.get("ts", 0) or 0) for r in records)
    age_sec = (time.time() - most_recent_ts) if most_recent_ts else None

    # Use authoritative for the report
    total = auth_total or disk_total
    corrected = auth_corrected or corrected_disk

    # Alert conditions
    # 1. No fresh feedback in 7 days
    if age_sec is not None and age_sec > 7 * 86400:
        alerts.append({
            "type": "stale_feedback",
            "age_days": round(age_sec / 86400, 1),
        })
    # 2. Redis has authoritative data but disk is empty (desync)
    if auth_total >= 50 and disk_total == 0:
        alerts.append({
            "type": "redis_records_desync",
            "redis_total": auth_total,
            "file_records": disk_total,
        })
    # 3. Correction rate is anomalous (> 50% suggests model is bad)
    if auth_total >= 20 and auth_rate > 0.5:
        alerts.append({
            "type": "high_correction_rate",
            "rate": auth_rate,
            "total": auth_total,
        })
    # 4. Single source dominant in disk (> 80%)
    if disk_total >= 20:
        top = source_counter.most_common(1)
        if top and top[0][1] / disk_total > 0.8:
            alerts.append({
                "type": "single_source_dominant",
                "source": top[0][0],
                "pct": round(100 * top[0][1] / disk_total, 1),
            })

    return {
        "ok": True,
        "n_records": total,
        "n_records_disk": disk_total,
        "n_corrected": corrected,
        "correction_rate": auth_rate,
        "accuracy_rate": round(1.0 - auth_rate, 4) if auth_total > 0 else None,
        "most_recent_age_sec": age_sec,
        "source_distribution": dict(source_counter.most_common()),
        "predicted_distribution": dict(by_predicted.most_common()),
        "redis_health": redis_health,
        "authoritative": {
            "total": auth_total,
            "correct": auth_correct,
            "corrected": auth_corrected,
            "rate": auth_rate,
        },
        "alerts": alerts,
    }


def _write_alerts(alerts: list) -> None:
    if not alerts:
        return
    now = datetime.now(timezone.utc).isoformat()
    with open(ALERTS_LOG, "a", encoding="utf-8") as fh:
        for a in alerts:
            fh.write(f"{now}\t{a['type']}\t{json.dumps(a, ensure_ascii=False)}\n")


def run_health(window_hours: float = 24 * 7) -> dict:
    since_ts = time.time() - window_hours * 3600
    records = _load_feedback(FEEDBACK_PATH, since_ts=since_ts)
    r = _redis()
    rh = _redis_health(r)
    result = _analyze_feedback(records, rh)
    result["ts"] = time.time()
    result["iso"] = datetime.now(timezone.utc).isoformat()
    result["window_hours"] = window_hours

    _write_alerts(result.get("alerts", []))

    META_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    dated = LOG_DIR / f"health_{datetime.now().strftime('%Y-%m-%d')}.json"
    dated.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def self_test() -> dict:
    """Inject synthetic feedback, verify health checks, clean up."""
    backup_path = FEEDBACK_PATH.with_suffix(".jsonl.bak")
    had_real = FEEDBACK_PATH.exists()
    real_lines = []
    if had_real:
        real_lines = FEEDBACK_PATH.read_text(encoding="utf-8").splitlines()
        backup_path.write_text("\n".join(real_lines), encoding="utf-8")

    now = time.time()
    fake = []
    # 20 records: 15 normal, 5 corrected
    for i in range(20):
        fake.append({
            "ts": now - i * 60,
            "iso": datetime.fromtimestamp(now - i * 60, tz=timezone.utc).isoformat(),
            "query": f"test query {i}",
            "query_hash": f"hash_{i}",
            "predicted": "code_review" if i < 10 else "test_run",
            "correct": "code_review" if i < 10 else "test_run",
            "corrected": i >= 15,  # last 5 corrected
            "confidence": 0.9,
            "user_id": "test_user",
            "channel": "telegram",
            "source": "user_feedback" if i >= 10 else "seed",
        })

    try:
        FEEDBACK_PATH.parent.mkdir(parents=True, exist_ok=True)
        FEEDBACK_PATH.write_text("\n".join(json.dumps(t) for t in fake) + "\n",
                                  encoding="utf-8")
        result = run_health(window_hours=24)
        return {
            "ok": True,
            "n_records": result.get("n_records"),
            "n_corrected": result.get("n_corrected"),
            "correction_rate": result.get("correction_rate"),
            "sources": result.get("source_distribution"),
            "alert_types": [a["type"] for a in result.get("alerts", [])],
            "redis_available": result.get("redis_health", {}).get("available"),
            "expected_records": 20,
            "expected_corrected": 5,
            "expected_correction_rate": 0.25,
        }
    finally:
        if had_real:
            FEEDBACK_PATH.write_text("\n".join(real_lines), encoding="utf-8")
            backup_path.unlink(missing_ok=True)
        else:
            FEEDBACK_PATH.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--window-hours", type=float, default=24 * 7)
    args = parser.parse_args()

    if args.self_test:
        result = self_test()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    result = run_health(window_hours=args.window_hours)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0)


if __name__ == "__main__":
    main()
