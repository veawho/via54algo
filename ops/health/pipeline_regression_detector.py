#!/usr/local/lib/hermes-agent/venv/bin/python3
"""P5-T2: pipeline_regression_detector.py

Compare last 24h pipeline stats vs prior 7d baseline.
Alert on:
  - error rate ↑ 2x compared to baseline
  - p95 latency ↑ 1.5x compared to baseline
  - total hits drop > 50% compared to baseline (silence)

Input: Redis ZSET metrics:pipeline_snapshots
Output:
  /root/logs/pipeline_regression/regression_<YYYY-MM-DD>.json
  /root/data/pipeline_regression.last.json  (latest summary)
  /root/logs/pipeline_regression/alerts.log  (one line per alert)

Self-test: --self-test  (injects 2 windows, verifies detection)
"""
import argparse
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

try:
    import redis as _redis_mod
except ImportError:
    print("ERROR: redis package not available", file=sys.stderr)
    sys.exit(2)

ROOT = Path("/root")
LOG_DIR = ROOT / "logs" / "pipeline_regression"
LOG_DIR.mkdir(parents=True, exist_ok=True)
ALERTS_LOG = LOG_DIR / "alerts.log"
META_FILE = ROOT / "data" / "pipeline_regression.last.json"
SNAPSHOT_KEY = "metrics:pipeline_snapshots"
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

# Thresholds
ERROR_RATE_MULT = 2.0      # error rate x baseline → alert
P95_LATENCY_MULT = 1.5     # p95 latency x baseline → alert
HITS_DROP_PCT = 50.0       # hits drop > 50% → alert
MIN_BASELINE_HITS = 5      # need at least 5 hits in baseline to alert on drops


def _redis():
    try:
        r = _redis_mod.from_url(REDIS_URL, decode_responses=True)
        r.ping()
        return r
    except Exception as e:
        print(f"ERROR: cannot connect to Redis: {e}", file=sys.stderr)
        return None


def _read_snapshots(r) -> list:
    try:
        raw = r.zrange(SNAPSHOT_KEY, 0, -1, withscores=True)
    except Exception as e:
        print(f"ERROR: zrange failed: {e}", file=sys.stderr)
        return []
    out = []
    for member, _score in raw:
        try:
            out.append(json.loads(member))
        except Exception:
            continue
    return out


def _diff_window(snaps, current_snap=None) -> dict:
    """Take first/last snapshot and diff counters per pipeline.
    Filters out empty-pipeline snapshots to avoid masking real diffs."""
    if not snaps and not current_snap:
        return {}
    all_snaps = list(snaps)
    if current_snap:
        all_snaps.append(current_snap)
    nonempty = [s for s in all_snaps if s.get("pipelines")]
    if not nonempty:
        return {}
    if len(nonempty) == 1:
        return nonempty[0].get("pipelines", {})
    first, last = nonempty[0], nonempty[-1]
    fp, lp = first.get("pipelines", {}), last.get("pipelines", {})
    out = {}
    for pname, lp_data in lp.items():
        fp_data = fp.get(pname, {})
        out[pname] = {
            "hits": max(0, lp_data.get("hits", 0) - fp_data.get("hits", 0)),
            "errors": max(0, lp_data.get("errors", 0) - fp_data.get("errors", 0)),
            "ok_count": max(0, lp_data.get("ok_count", 0) - fp_data.get("ok_count", 0)),
            "err_count": max(0, lp_data.get("err_count", 0) - fp_data.get("err_count", 0)),
            "p50_latency_sec": lp_data.get("p50_latency_sec"),
            "p95_latency_sec": lp_data.get("p95_latency_sec"),
        }
    return out


def _split_windows(snaps, now_ts: float) -> tuple:
    """Split snapshots into (last_24h, prior_7d) windows."""
    last_24h_cutoff = now_ts - 86400
    prior_7d_cutoff = now_ts - 8 * 86400
    recent = [s for s in snaps if s.get("ts", 0) >= last_24h_cutoff]
    prior = [s for s in snaps
             if prior_7d_cutoff <= s.get("ts", 0) < last_24h_cutoff]
    return recent, prior


def _analyze(recent_stats, prior_stats) -> list:
    """Compare recent vs prior. Return list of alerts."""
    alerts = []
    for pname, recent in recent_stats.items():
        prior = prior_stats.get(pname, {})
        recent_hits = recent.get("hits", 0)
        prior_hits = prior.get("hits", 0)
        recent_err = recent.get("errors", 0)
        prior_err = prior.get("errors", 0)

        # Error rate
        if recent_hits > 0:
            recent_err_rate = recent_err / max(1, recent_hits)
            prior_err_rate = prior_err / max(1, prior_hits) if prior_hits > 0 else 0
            if prior_err_rate > 0 and recent_err_rate > prior_err_rate * ERROR_RATE_MULT:
                alerts.append({
                    "type": "error_rate_spike",
                    "pipeline": pname,
                    "recent_err_rate": round(recent_err_rate, 4),
                    "prior_err_rate": round(prior_err_rate, 4),
                    "multiplier": round(recent_err_rate / max(prior_err_rate, 0.0001), 2),
                })
            elif prior_err_rate == 0 and recent_err > 0 and recent_hits > 0:
                # New error pattern (no errors in baseline)
                if recent_err_rate > 0.1:  # > 10% new error rate
                    alerts.append({
                        "type": "new_error_pattern",
                        "pipeline": pname,
                        "recent_err_rate": round(recent_err_rate, 4),
                        "prior_err_rate": 0.0,
                    })

        # Latency
        recent_p95 = recent.get("p95_latency_sec")
        prior_p95 = prior.get("p95_latency_sec")
        if recent_p95 and prior_p95 and prior_p95 > 0:
            if recent_p95 > prior_p95 * P95_LATENCY_MULT:
                alerts.append({
                    "type": "p95_latency_spike",
                    "pipeline": pname,
                    "recent_p95": round(recent_p95, 3),
                    "prior_p95": round(prior_p95, 3),
                    "multiplier": round(recent_p95 / prior_p95, 2),
                })

        # Hits drop
        if prior_hits >= MIN_BASELINE_HITS and recent_hits < prior_hits * (1 - HITS_DROP_PCT / 100):
            alerts.append({
                "type": "hits_silence",
                "pipeline": pname,
                "recent_hits": recent_hits,
                "prior_hits": prior_hits,
                "drop_pct": round(100 * (1 - recent_hits / max(1, prior_hits)), 1),
            })

    return alerts


def _write_alerts(alerts: list) -> None:
    if not alerts:
        return
    now = datetime.now(timezone.utc).isoformat()
    with open(ALERTS_LOG, "a", encoding="utf-8") as fh:
        for a in alerts:
            fh.write(f"{now}\t{a['type']}\t{a['pipeline']}\t{json.dumps(a, ensure_ascii=False)}\n")


def run_check() -> dict:
    r = _redis()
    if r is None:
        return {"ok": False, "error": "no_redis", "alerts": []}

    snaps = _read_snapshots(r)
    if len(snaps) < 2:
        return {"ok": True, "n_snapshots": len(snaps),
                "alerts": [], "note": "insufficient_data"}

    now_ts = time.time()
    recent_snaps, prior_snaps = _split_windows(snaps, now_ts)
    if not recent_snaps or not prior_snaps:
        return {"ok": True, "n_recent": len(recent_snaps), "n_prior": len(prior_snaps),
                "alerts": [], "note": "one_window_empty"}

    # Build a "current" snapshot from latest recent snap
    current_snap = recent_snaps[-1]
    recent_stats = _diff_window(recent_snaps, current_snap=current_snap)
    prior_stats = _diff_window(prior_snaps)
    alerts = _analyze(recent_stats, prior_stats)
    _write_alerts(alerts)

    result = {
        "ok": True,
        "ts": now_ts,
        "n_snapshots_total": len(snaps),
        "n_recent": len(recent_snaps),
        "n_prior": len(prior_snaps),
        "alerts": alerts,
        "recent_pipelines": list(recent_stats.keys()),
        "prior_pipelines": list(prior_stats.keys()),
    }
    META_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2))

    # Also write dated file
    dated = LOG_DIR / f"regression_{datetime.now().strftime('%Y-%m-%d')}.json"
    dated.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def self_test() -> dict:
    """Inject 2 windows of synthetic data: prior (stable baseline) + recent (regressed).

    Cumulative counters are constructed to mirror real Prometheus semantics:
      snap[i].hits = previous + delta_hits  (delta is per-snap)

    Baseline: 14 snaps over 7d, 100 hits/snap, 0 errors, p95=1.0s
    Recent:   4 snaps over 24h, 30 hits/snap (70% drop), 6 errors/snap (new err),
              p95=2.5s (2.5x)
    """
    r = _redis()
    if r is None:
        return {"ok": False, "error": "no_redis"}

    # Isolate from live scraper data
    saved = r.zrange(SNAPSHOT_KEY, 0, -1, withscores=True)
    if saved:
        r.delete(SNAPSHOT_KEY)
    injected = []
    now_ts = time.time()
    base_ts = now_ts - 9 * 86400  # 9d ago

    # Construct cumulative counters explicitly
    cum_hits, cum_errors = 0, 0
    cum_hits_recent, cum_errors_recent = 0, 0
    snapshots = []

    # Prior baseline: 14 snaps, 1 every 12h, going back 7d
    # CRITICAL: ts must increase as cum_hits increases (real Prometheus semantics)
    for i in range(14):
        ts = base_ts + (1.5 * 86400) + i * 12 * 3600  # oldest=now-7.5d, newest=now-1d
        cum_hits += 100
        snapshots.append({
            "ts": ts,
            "pipelines": {
                "test_pipe": {
                    "hits": cum_hits,
                    "errors": cum_errors,
                    "ok_count": cum_hits,
                    "err_count": 0,
                    "p50_latency_sec": 0.5,
                    "p95_latency_sec": 1.0,
                },
            },
            "totals": {"hits": cum_hits, "fallbacks": 0, "errors": cum_errors},
        })

    # Recent (last 24h): 4 snaps, 6h apart
    for i in range(4):
        ts = now_ts - 18 * 3600 + i * 6 * 3600  # 18h, 12h, 6h, 0h ago
        cum_hits_recent += 30   # 30 hits/snap (vs 100 in baseline → 70% drop)
        cum_errors_recent += 6  # 6 errors/snap (vs 0 in baseline → new err)
        snapshots.append({
            "ts": ts,
            "pipelines": {
                "test_pipe": {
                    "hits": 1400 + cum_hits_recent,  # offset by baseline cum
                    "errors": cum_errors_recent,
                    "ok_count": 1400 + cum_hits_recent - cum_errors_recent,
                    "err_count": cum_errors_recent,
                    "p50_latency_sec": 0.7,
                    "p95_latency_sec": 2.5,  # 2.5x baseline 1.0
                },
            },
            "totals": {
                "hits": 1400 + cum_hits_recent,
                "fallbacks": 0,
                "errors": cum_errors_recent,
            },
        })

    for s in snapshots:
        member = json.dumps(s, ensure_ascii=False)
        r.zadd(SNAPSHOT_KEY, {member: s["ts"]})
        injected.append(member)

    try:
        result = run_check()
        alert_types = [a["type"] for a in result.get("alerts", [])]
        return {
            "ok": True,
            "n_alerts": len(result.get("alerts", [])),
            "alert_types": alert_types,
            "has_error_spike": "error_rate_spike" in alert_types
                              or "new_error_pattern" in alert_types,
            "has_p95_spike": "p95_latency_spike" in alert_types,
            "has_hits_drop": "hits_silence" in alert_types,
            "n_recent": result.get("n_recent"),
            "n_prior": result.get("n_prior"),
            "alerts_detail": result.get("alerts", []),
        }
    finally:
        for k in injected:
            try:
                r.zrem(SNAPSHOT_KEY, k)
            except Exception:
                pass
        # Restore live data
        for m, score in saved:
            try:
                r.zadd(SNAPSHOT_KEY, {m: score})
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        result = self_test()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    result = run_check()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result.get("ok") else 1)


if __name__ == "__main__":
    main()
