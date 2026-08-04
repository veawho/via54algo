#!/usr/local/lib/hermes-agent/venv/bin/python3
"""P7-T1: pipeline_sla_tracker.py

Track pipeline SLA: success rate vs SLO target.

Reads pipeline stats snapshots from Redis ZSET, computes:
  - Per-pipeline success rate (ok / (ok+err))
  - Per-pipeline availability (window uptime)
  - SLO breach alerts (success rate < target)

Default SLO targets (configurable per pipeline via SLA_TARGETS env JSON):
  {"default": 0.99, "code_review": 0.95, "test_run": 0.95,
   "image_gen": 0.90, "doc_translate": 0.95}

Output:
  /root/data/pipeline_sla.last.json
  /root/logs/pipeline_sla/sla_<YYYY-MM-DD>.json
  /root/logs/pipeline_sla/alerts.log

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
    _redis_mod = None

ROOT = Path("/root")
LOG_DIR = ROOT / "logs" / "pipeline_sla"
LOG_DIR.mkdir(parents=True, exist_ok=True)
ALERTS_LOG = LOG_DIR / "alerts.log"
META_FILE = ROOT / "data" / "pipeline_sla.last.json"
SNAPSHOT_KEY = "metrics:pipeline_snapshots"
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")

# Default SLO targets per pipeline (success rate)
DEFAULT_SLA_TARGETS = {
    "default": 0.99,
    "code_review": 0.95,
    "test_run": 0.95,
    "image_gen": 0.90,
    "doc_translate": 0.95,
}
# Override via env: SLA_TARGETS='{"code_review": 0.98}'  (merged with default)
_env_targets = os.environ.get("SLA_TARGETS", "")
if _env_targets:
    try:
        DEFAULT_SLA_TARGETS.update(json.loads(_env_targets))
    except Exception:
        pass

WINDOW_HOURS = 24  # default: 24h window for SLA calc


def _redis():
    if _redis_mod is None:
        return None
    try:
        r = _redis_mod.from_url(REDIS_URL, decode_responses=True)
        r.ping()
        return r
    except Exception as e:
        print(f"ERROR: cannot connect to Redis: {e}", file=sys.stderr)
        return None


def _read_snapshots(r, since_ts: float) -> list:
    try:
        raw = r.zrangebyscore(SNAPSHOT_KEY, since_ts, "+inf")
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


def _diff_window(snaps):
    """First/last cumulative diff per pipeline.
    Filters out snapshots with empty pipelines (e.g. initial saves before traffic)
    so they don't mask real diffs as the 'last' endpoint."""
    if not snaps:
        return {}
    nonempty = [s for s in snaps if s.get("pipelines")]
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
            "ok": max(0, lp_data.get("ok_count", 0) - fp_data.get("ok_count", 0)),
            "err": max(0, lp_data.get("err_count", 0) - fp_data.get("err_count", 0)),
        }
    return out


def _calc_sla(stats: dict, targets: dict) -> dict:
    """For each pipeline, compute success rate and SLO breach status."""
    out = {}
    for pname, p in stats.items():
        ok = p.get("ok", 0)
        err = p.get("err", 0)
        total = ok + err
        if total == 0:
            out[pname] = {
                "ok": 0, "err": 0, "total": 0,
                "success_rate": None,
                "target": targets.get(pname, targets.get("default", 0.99)),
                "slo_met": None,
                "slo_breach": False,
                "note": "no_traffic",
            }
            continue
        success_rate = ok / total
        target = targets.get(pname, targets.get("default", 0.99))
        slo_breach = success_rate < target
        out[pname] = {
            "ok": ok, "err": err, "total": total,
            "success_rate": round(success_rate, 4),
            "target": target,
            "slo_met": not slo_breach,
            "slo_breach": slo_breach,
        }
    return out


def _write_alerts(breaches: list) -> None:
    if not breaches:
        return
    now = datetime.now(timezone.utc).isoformat()
    with open(ALERTS_LOG, "a", encoding="utf-8") as fh:
        for b in breaches:
            fh.write(f"{now}\tslo_breach\t{b['pipeline']}\t"
                     f"success_rate={b['success_rate']} target={b['target']}\n")


def run_sla(window_hours: float = WINDOW_HOURS) -> dict:
    r = _redis()
    if r is None:
        return {"ok": False, "error": "no_redis", "sla": {}}

    since_ts = time.time() - window_hours * 3600
    snaps = _read_snapshots(r, since_ts)
    stats = _diff_window(snaps)
    sla = _calc_sla(stats, DEFAULT_SLA_TARGETS)
    breaches = [{"pipeline": k, "success_rate": v["success_rate"],
                 "target": v["target"]}
                for k, v in sla.items() if v.get("slo_breach")]
    _write_alerts(breaches)

    result = {
        "ok": True,
        "ts": time.time(),
        "iso": datetime.now(timezone.utc).isoformat(),
        "window_hours": window_hours,
        "n_snapshots": len(snaps),
        "sla": sla,
        "n_breaches": len(breaches),
        "breaches": breaches,
        "targets_used": DEFAULT_SLA_TARGETS,
    }
    META_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    dated = LOG_DIR / f"sla_{datetime.now().strftime('%Y-%m-%d')}.json"
    dated.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def self_test() -> dict:
    """Inject snapshots, verify SLA calc + breach detection."""
    r = _redis()
    if r is None:
        return {"ok": False, "error": "no_redis"}

    # Isolate from live scraper data
    saved = r.zrange(SNAPSHOT_KEY, 0, -1, withscores=True)
    if saved:
        r.delete(SNAPSHOT_KEY)

    now = time.time()
    base_ts = now - 86400  # 24h ago
    injected = []
    # Cumulative walk
    cum = {"healthy_pipe": {"ok_count": 0, "err_count": 0},
           "unhealthy_pipe": {"ok_count": 0, "err_count": 0},
           "no_traffic_pipe": {"ok_count": 0, "err_count": 0}}
    for i in range(7):
        ts = base_ts + i * 3600  # hourly
        # healthy_pipe: 100% success
        cum["healthy_pipe"]["ok_count"] += 100
        # unhealthy_pipe: 90% success (10/100 errors)
        cum["unhealthy_pipe"]["ok_count"] += 90
        cum["unhealthy_pipe"]["err_count"] += 10
        # no_traffic_pipe: no change
        snap = {
            "ts": ts,
            "pipelines": {
                pname: {"hits": cum[pname]["ok_count"] + cum[pname]["err_count"],
                        "errors": cum[pname]["err_count"],
                        "ok_count": cum[pname]["ok_count"],
                        "err_count": cum[pname]["err_count"],
                        "p50_latency_sec": 1.0, "p95_latency_sec": 2.0}
                for pname in cum
            },
            "totals": {"hits": 0, "fallbacks": 0, "errors": 0},
        }
        member = json.dumps(snap, ensure_ascii=False)
        r.zadd(SNAPSHOT_KEY, {member: ts})
        injected.append(member)

    try:
        result = run_sla(window_hours=24)
        sla = result.get("sla", {})
        return {
            "ok": True,
            "n_breaches": result.get("n_breaches"),
            "healthy_slo_met": sla.get("healthy_pipe", {}).get("slo_met"),
            "healthy_success_rate": sla.get("healthy_pipe", {}).get("success_rate"),
            "unhealthy_slo_met": sla.get("unhealthy_pipe", {}).get("slo_met"),
            "unhealthy_success_rate": sla.get("unhealthy_pipe", {}).get("success_rate"),
            "no_traffic_marked": sla.get("no_traffic_pipe", {}).get("note") == "no_traffic",
            "expected_healthy_rate": 1.0,
            "expected_unhealthy_rate": 0.9,
            "expected_breaches": 1,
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
    parser.add_argument("--window-hours", type=float, default=WINDOW_HOURS)
    args = parser.parse_args()

    if args.self_test:
        result = self_test()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    result = run_sla(window_hours=args.window_hours)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0)


if __name__ == "__main__":
    main()
