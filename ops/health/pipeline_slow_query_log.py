#!/usr/local/lib/hermes-agent/venv/bin/python3
"""P5-T3: pipeline_slow_query_log.py

Periodic check: scan recent pipeline snapshots, log any pipeline
with p95 latency > SLOW_THRESHOLD_SEC to slow.log.

Used as `*/30 * * * *` cron to detect stuck/slow pipelines.

Output:
  /root/logs/pipeline_slow/slow_<YYYY-MM-DD>.log   (one line per slow event)
  /root/logs/pipeline_slow/alerts.log               (concise alert lines)
  /root/data/pipeline_slow.last.json                (latest state)

Self-test: --self-test
"""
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
    print("ERROR: redis package not available", file=sys.stderr)
    sys.exit(2)

ROOT = Path("/root")
LOG_DIR = ROOT / "logs" / "pipeline_slow"
LOG_DIR.mkdir(parents=True, exist_ok=True)
SLOW_LOG = LOG_DIR / "slow_log.jsonl"
ALERTS_LOG = LOG_DIR / "alerts.log"
META_FILE = ROOT / "data" / "pipeline_slow.last.json"
SNAPSHOT_KEY = "metrics:pipeline_snapshots"
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

# Threshold: p95 > 30s is considered slow (most pipelines < 10s)
# Configurable via env: SLOW_P95_THRESHOLD_SEC
SLOW_P95_THRESHOLD_SEC = float(os.environ.get("SLOW_P95_THRESHOLD_SEC", "30.0"))
LOOKBACK_SEC = 30 * 60  # only check last 30min
# Dedup window: same pipeline+threshold-breach only alert once per N sec
DEDUP_SEC = int(os.environ.get("SLOW_DEDUP_SEC", "1800"))  # 30min


def _redis():
    try:
        r = _redis_mod.from_url(REDIS_URL, decode_responses=True)
        r.ping()
        return r
    except Exception as e:
        print(f"ERROR: cannot connect to Redis: {e}", file=sys.stderr)
        return None


def _read_recent_snapshots(r, lookback_sec: float) -> list:
    try:
        cutoff = time.time() - lookback_sec
        raw = r.zrangebyscore(SNAPSHOT_KEY, cutoff, "+inf")
    except Exception as e:
        print(f"ERROR: zrangebyscore failed: {e}", file=sys.stderr)
        return []
    out = []
    for m in raw:
        try:
            out.append(json.loads(m))
        except Exception:
            continue
    return out


def _dedup_state_path() -> Path:
    return ROOT / "data" / "pipeline_slow.dedup.json"


def _load_dedup_state() -> dict:
    p = _dedup_state_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def _save_dedup_state(state: dict) -> None:
    p = _dedup_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, ensure_ascii=False))


def _check_slow(snaps: list) -> list:
    """For each pipeline, take the latest snapshot's p95 and compare to threshold.
    Return list of dicts: {pipeline, p95, threshold, ts}.

    Robust: walks snaps in reverse to find latest snapshot that has actual
    pipeline data (an empty `pipelines={}` snapshot should not mask a slow one)."""
    if not snaps:
        return []
    latest = None
    for s in reversed(snaps):
        if s.get("pipelines"):
            latest = s
            break
    if latest is None:
        return []
    pipes = latest.get("pipelines", {})
    out = []
    for pname, p in pipes.items():
        p95 = p.get("p95_latency_sec")
        if p95 is None:
            continue
        if p95 > SLOW_P95_THRESHOLD_SEC:
            out.append({
                "pipeline": pname,
                "p95_sec": round(p95, 3),
                "threshold_sec": SLOW_P95_THRESHOLD_SEC,
                "ts": latest.get("ts", time.time()),
                "iso_ts": datetime.fromtimestamp(
                    latest.get("ts", time.time()), tz=timezone.utc
                ).isoformat(),
            })
    return out


def _write_slow_log(events: list) -> None:
    if not events:
        return
    with open(SLOW_LOG, "a", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")


def _write_alerts(new_events: list) -> None:
    if not new_events:
        return
    now = datetime.now(timezone.utc).isoformat()
    with open(ALERTS_LOG, "a", encoding="utf-8") as fh:
        for e in new_events:
            fh.write(f"{now}\tslow_p95\t{e['pipeline']}\tp95={e['p95_sec']}s > "
                     f"{e['threshold_sec']}s\n")


def run_check(force: bool = False) -> dict:
    r = _redis()
    if r is None:
        return {"ok": False, "error": "no_redis", "events": []}

    snaps = _read_recent_snapshots(r, LOOKBACK_SEC)
    events = _check_slow(snaps)

    # Dedup: skip if same pipeline alerted within DEDUP_SEC
    state = _load_dedup_state()
    now = time.time()
    new_events = []
    for e in events:
        key = e["pipeline"]
        last_alert = state.get(key, 0)
        if force or (now - last_alert) > DEDUP_SEC:
            new_events.append(e)
            state[key] = now
    _save_dedup_state(state)

    _write_slow_log(events)
    _write_alerts(new_events)

    result = {
        "ok": True,
        "ts": now,
        "n_snapshots_scanned": len(snaps),
        "n_slow_events": len(events),
        "n_alerts_new": len(new_events),
        "threshold_sec": SLOW_P95_THRESHOLD_SEC,
        "events": events,
        "new_alerts": new_events,
    }
    META_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def self_test() -> dict:
    r = _redis()
    if r is None:
        return {"ok": False, "error": "no_redis"}

    # Isolate from live scraper data: save + flush + restore ZSET
    saved_snapshots = r.zrange(SNAPSHOT_KEY, 0, -1, withscores=True)
    if saved_snapshots:
        r.delete(SNAPSHOT_KEY)

    injected = []
    now = time.time()
    # 3 snapshots in last 30min, one with slow p95
    snaps_to_inject = [
        {"ts": now - 1500, "pipelines": {"fast_pipe": {"hits": 10, "errors": 0, "ok_count": 10, "err_count": 0, "p50_latency_sec": 0.5, "p95_latency_sec": 1.0}}},
        {"ts": now - 900,  "pipelines": {"fast_pipe": {"hits": 20, "errors": 0, "ok_count": 20, "err_count": 0, "p50_latency_sec": 0.5, "p95_latency_sec": 1.2}, "slow_pipe": {"hits": 5, "errors": 0, "ok_count": 5, "err_count": 0, "p50_latency_sec": 20.0, "p95_latency_sec": 45.0}}},
        {"ts": now - 300,  "pipelines": {"fast_pipe": {"hits": 30, "errors": 0, "ok_count": 30, "err_count": 0, "p50_latency_sec": 0.5, "p95_latency_sec": 0.9}, "slow_pipe": {"hits": 10, "errors": 0, "ok_count": 10, "err_count": 0, "p50_latency_sec": 25.0, "p95_latency_sec": 50.0}}},
    ]
    for s in snaps_to_inject:
        m = json.dumps(s, ensure_ascii=False)
        r.zadd(SNAPSHOT_KEY, {m: s["ts"]})
        injected.append(m)

    # Force=to ensure dedup state is fresh
    dedup_path = _dedup_state_path()
    had_dedup = dedup_path.exists()
    if had_dedup:
        backup = dedup_path.read_text()
        dedup_path.unlink()

    try:
        result = run_check(force=True)
        n_events = len(result.get("events", []))
        n_alerts = len(result.get("new_alerts", []))
        pipelines_alerted = [e["pipeline"] for e in result.get("events", [])]
        # Re-run to test dedup
        result2 = run_check(force=False)
        n_alerts_dedup = len(result2.get("new_alerts", []))

        return {
            "ok": True,
            "n_slow_events": n_events,
            "n_alerts_first": n_alerts,
            "n_alerts_dedup": n_alerts_dedup,
            "pipelines_alerted": pipelines_alerted,
            "threshold_sec": result.get("threshold_sec"),
            "slow_pipe_p95": next((e["p95_sec"] for e in result.get("events", [])
                                  if e["pipeline"] == "slow_pipe"), None),
            "fast_pipe_alerted": "fast_pipe" in pipelines_alerted,
        }
    finally:
        for k in injected:
            try:
                r.zrem(SNAPSHOT_KEY, k)
            except Exception:
                pass
        # Restore saved ZSET state (live scraper data)
        if saved_snapshots:
            for m, score in saved_snapshots:
                try:
                    r.zadd(SNAPSHOT_KEY, {m: score})
                except Exception:
                    pass
        if had_dedup:
            dedup_path.write_text(backup)
        else:
            dedup_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--force", action="store_true",
                        help="Bypass dedup (for testing/manual runs)")
    args = parser.parse_args()

    if args.self_test:
        result = self_test()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    result = run_check(force=args.force)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result.get("ok") else 1)


if __name__ == "__main__":
    main()
