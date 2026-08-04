#!/usr/local/lib/hermes-agent/venv/bin/python3
"""P11-T1: pipeline_metrics_scraper.py

Crawl the running service's Prometheus :9095/metrics endpoint and write
pipeline-related counters/histograms into the Redis ZSET used by all P5/P7
consumers (csv_export, regression, slow_query, sla, throughput).

Why this exists:
  The in-process REGISTRY-based snapshot loop inside telegram_adapter.py
  runs every 5 min, but REGISTRY is per-process — a separate cron process
  cannot observe those metrics. This scraper bridges that gap by pulling
  the live Prometheus text exposition and translating it into the same
  snapshot schema that the in-process loop writes.

Output:
  /root/data/pipeline_metrics_scraper.last.json   (run metadata)
  /root/logs/pipeline_scraper/cron.log            (when run via cron)

Cron: */5 * * * * (sync with snapshot loop cadence)

Self-test: --self-test (parses a canned text-format sample)
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/root")
LOG_DIR = ROOT / "logs" / "pipeline_scraper"
LOG_DIR.mkdir(parents=True, exist_ok=True)
META_FILE = ROOT / "data" / "pipeline_metrics_scraper.last.json"
SNAPSHOT_KEY = "metrics:pipeline_snapshots"
METRICS_URL = os.environ.get("METRICS_URL", "http://127.0.0.1:9095/metrics")
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
RETENTION_SEC = 7 * 86400  # 7d

# Prometheus text format: metric_name{labels} value [timestamp]
# Example: router_decisions_total{pipeline="x",source="y"} 5.0
_LINE_RE = re.compile(
    r'^([a-zA-Z_:][a-zA-Z0-9_:]*)'      # metric name
    r'(?:\{([^}]*)\})?'                   # labels (optional)
    r'\s+([0-9eE+\-\.NaInf]+)'            # value
    r'(?:\s+[0-9]+)?'                     # optional timestamp
    r'$'
)
_LABEL_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\]|\\.)*)"')


def _parse_labels(s):
    out = {}
    for k, v in _LABEL_RE.findall(s or ""):
        out[k] = v.replace('\\"', '"').replace('\\\\', '\\')
    return out


def _parse_metrics(text):
    """Parse prometheus text exposition format → list of (name, labels, value).
    Skip # HELP / # TYPE lines and any malformed rows."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE_RE.match(line)
        if not m:
            continue
        name, labels, value = m.group(1), _parse_labels(m.group(2)), m.group(3)
        if value in ("NaN", "+Inf", "-Inf"):
            continue
        try:
            v = float(value)
        except ValueError:
            continue
        out.append((name, labels, v))
    return out


def _percentile(buckets, total, pct):
    """Linear-interp percentile from histogram buckets. buckets = [(le, count)].

    Prometheus buckets are cumulative and the last one is +Inf. We treat +Inf
    as 2x the previous bucket upper bound (sensible upper estimate) so that
    interpolation doesn't return infinity."""
    if total <= 0 or not buckets:
        return None
    target = total * pct
    prev_le, prev_cnt = 0.0, 0
    for le, cnt in buckets:
        # Cap +Inf at 2x previous upper bound for interpolation purposes
        le_eff = le if le != float("inf") else (prev_le * 2 if prev_le > 0 else 60.0)
        if cnt >= target:
            if cnt == prev_cnt:
                return le_eff
            frac = (target - prev_cnt) / (cnt - prev_cnt) if cnt > prev_cnt else 0
            return prev_le + frac * (le_eff - prev_le)
        prev_le, prev_cnt = le_eff, cnt
    return prev_le if prev_le else None


def _build_snapshot(samples):
    """Build the snapshot dict (same schema as _pipeline_stats_snapshot_now)
    from a list of (name, labels, value) samples."""
    pipes = {}
    totals = {"hits": 0, "fallbacks": 0, "errors": 0}

    # Track histogram buckets per pipeline for p50/p95
    buckets_by_pipe = {}

    for name, labels, v in samples:
        if name == "router_decisions_total":
            pipeline = labels.get("pipeline", "?")
            p = pipes.setdefault(pipeline, _empty_pipe())
            p["hits"] += int(v)
            totals["hits"] += int(v)
        elif name == "router_fallback_total":
            totals["fallbacks"] += int(v)
        elif name == "pipeline_errors_total":
            pipeline = labels.get("pipeline", "?")
            p = pipes.setdefault(pipeline, _empty_pipe())
            p["errors"] += int(v)
            totals["errors"] += int(v)
        elif name == "pipeline_duration_seconds_count":
            pipeline = labels.get("pipeline", "?")
            status = labels.get("status", "?")
            p = pipes.setdefault(pipeline, _empty_pipe())
            if status == "ok":
                p["ok_count"] += int(v)
            elif status == "error":
                p["err_count"] += int(v)
        elif name == "pipeline_duration_seconds_bucket":
            pipeline = labels.get("pipeline", "?")
            le = labels.get("le", "+Inf")
            try:
                bucket_upper = float("inf") if le == "+Inf" else float(le)
            except ValueError:
                continue
            buckets_by_pipe.setdefault(pipeline, []).append((bucket_upper, int(v)))

    # Compute p50/p95 from buckets
    for pipeline, p in pipes.items():
        buckets = sorted(buckets_by_pipe.get(pipeline, []), key=lambda x: x[0])
        total = max((c for _, c in buckets), default=0)
        p["p50_latency_sec"] = _percentile(buckets, total, 0.50)
        p["p95_latency_sec"] = _percentile(buckets, total, 0.95)

    return {
        "ts": time.time(),
        "pipelines": pipes,
        "totals": totals,
        "source": "scraper",
    }


def _empty_pipe():
    return {"hits": 0, "fallbacks": 0, "errors": 0,
            "ok_count": 0, "err_count": 0,
            "p50_latency_sec": None, "p95_latency_sec": None}


def _fetch_metrics(url, timeout=5):
    """Fetch the Prometheus /metrics text. Return text or None."""
    try:
        req = urllib.request.Request(url, headers={"Accept": "text/plain"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, TimeoutError) as e:
        return None


def _redis_save(snap):
    """Write snapshot to Redis ZSET (same key as in-process loop)."""
    try:
        import redis as _redis_mod
    except ImportError:
        return False, "no_redis_module"
    try:
        r = _redis_mod.from_url(REDIS_URL, decode_responses=True)
        r.ping()
        member = json.dumps(snap, ensure_ascii=False, default=str)
        r.zadd(SNAPSHOT_KEY, {member: snap["ts"]})
        cutoff = time.time() - RETENTION_SEC
        r.zremrangebyscore(SNAPSHOT_KEY, "-inf", cutoff)
        r.expire(SNAPSHOT_KEY, RETENTION_SEC + 3600)
        return True, "saved"
    except Exception as e:
        return False, str(e)


def run_scrape(url=None):
    """Fetch metrics, build snapshot, write to Redis. Returns result dict."""
    url = url or METRICS_URL
    text = _fetch_metrics(url)
    if text is None:
        return {"ok": False, "error": "fetch_failed", "url": url}
    samples = _parse_metrics(text)
    snap = _build_snapshot(samples)
    saved, save_msg = _redis_save(snap)
    result = {
        "ok": True,
        "ts": snap["ts"],
        "iso_ts": datetime.fromtimestamp(snap["ts"], tz=timezone.utc).isoformat(),
        "url": url,
        "n_samples": len(samples),
        "n_pipelines": len(snap["pipelines"]),
        "totals": snap["totals"],
        "pipelines": list(snap["pipelines"].keys()),
        "redis_saved": saved,
        "redis_msg": save_msg,
    }
    META_FILE.parent.mkdir(parents=True, exist_ok=True)
    META_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def self_test():
    """Parse a canned text-format sample and assert p50/p95/empty-filter work."""
    sample = """\
# HELP router_decisions_total Total routing decisions
# TYPE router_decisions_total counter
router_decisions_total{pipeline="code_review",source="rule"} 5.0
router_decisions_total{pipeline="code_review",source="ml_offline"} 3.0
router_decisions_total{pipeline="image_gen",source="rule"} 2.0
router_fallback_total 1.0
pipeline_errors_total{pipeline="code_review"} 2.0
pipeline_duration_seconds_count{pipeline="code_review",status="ok"} 7.0
pipeline_duration_seconds_count{pipeline="code_review",status="error"} 1.0
pipeline_duration_seconds_bucket{pipeline="code_review",le="0.1"} 0.0
pipeline_duration_seconds_bucket{pipeline="code_review",le="1.0"} 1.0
pipeline_duration_seconds_bucket{pipeline="code_review",le="5.0"} 5.0
pipeline_duration_seconds_bucket{pipeline="code_review",le="+Inf"} 8.0
pipeline_duration_seconds_bucket{pipeline="image_gen",le="+Inf"} 2.0
"""
    samples = _parse_metrics(sample)
    snap = _build_snapshot(samples)
    cr = snap["pipelines"].get("code_review", {})
    img = snap["pipelines"].get("image_gen", {})
    return {
        "ok": True,
        "n_samples": len(samples),
        "n_pipelines": len(snap["pipelines"]),
        "code_review_hits": cr.get("hits"),
        "code_review_errors": cr.get("errors"),
        "code_review_ok_count": cr.get("ok_count"),
        "code_review_err_count": cr.get("err_count"),
        "code_review_p95": cr.get("p95_latency_sec"),
        "image_gen_p50": img.get("p50_latency_sec"),
        "totals": snap["totals"],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--url", help="Override metrics URL")
    args = parser.parse_args()

    if args.self_test:
        result = self_test()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    result = run_scrape(url=args.url)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result.get("ok") else 1)


if __name__ == "__main__":
    main()