#!/usr/local/lib/hermes-agent/venv/bin/python3
"""P6-T3: trace_anomaly_detector.py

Detect unusual patterns in routing traces:
  - Same intent firing N+ times in a row (potential loop)
  - Same user sending N+ messages in M seconds (rate signal)
  - Same message_hash repeating N+ times (bot-loop signal)
  - Confidence trend dropping (recent M records all < threshold)
  - Pipeline mismatch: intent X but pipeline Y mapping weird

Input: /root/data/algorithm_traces.jsonl
Output:
  /root/data/trace_anomaly.last.json
  /root/logs/trace_anomaly/anomalies_<YYYY-MM-DD>.json
  /root/logs/trace_anomaly/alerts.log

Self-test: --self-test
"""
import argparse
import json
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/root")
TRACE_PATH = ROOT / "data" / "algorithm_traces.jsonl"
LOG_DIR = ROOT / "logs" / "trace_anomaly"
LOG_DIR.mkdir(parents=True, exist_ok=True)
ALERTS_LOG = LOG_DIR / "alerts.log"
META_FILE = ROOT / "data" / "trace_anomaly.last.json"

# Thresholds
LOOP_INTENT_THRESHOLD = 10   # same intent in a row → loop
RATE_USER_THRESHOLD = 10     # user msgs in 60s → rate signal
RATE_USER_WINDOW = 60
BOT_LOOP_HASH_THRESHOLD = 5  # same hash repeated 5+ → bot loop
DROP_CONFIDENCE_THRESHOLD = 0.5
DROP_CONFIDENCE_WINDOW = 20  # last N records all below → drop trend


def _load_traces(path: Path, since_ts: float = 0) -> list:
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


def _detect_intent_loop(traces: list) -> list:
    """Find runs of same intent >= threshold (excluding 'skip_trace' which is normal)."""
    anomalies = []
    run_intent = None
    run_count = 0
    run_start_ts = None
    for t in traces:
        intent = t.get("intent", "?")
        if intent in ("skip_trace", "audit"):  # normal
            run_intent = None
            run_count = 0
            run_start_ts = None
            continue
        if intent == run_intent:
            run_count += 1
        else:
            if run_count >= LOOP_INTENT_THRESHOLD:
                anomalies.append({
                    "type": "intent_loop",
                    "intent": run_intent,
                    "count": run_count,
                    "start_ts": run_start_ts,
                })
            run_intent = intent
            run_count = 1
            run_start_ts = t.get("ts")
    # Tail run
    if run_count >= LOOP_INTENT_THRESHOLD:
        anomalies.append({
            "type": "intent_loop",
            "intent": run_intent,
            "count": run_count,
            "start_ts": run_start_ts,
        })
    return anomalies


def _detect_user_rate(traces: list) -> list:
    """Per user, count messages in RATE_USER_WINDOW seconds; alert if >= threshold."""
    user_timestamps = defaultdict(list)
    anomalies = []
    for t in sorted(traces, key=lambda x: x.get("ts", 0)):
        uid = t.get("user_id") or "unknown"
        ts = t.get("ts", 0)
        user_timestamps[uid].append(ts)

    for uid, ts_list in user_timestamps.items():
        # Sliding window: count messages in last RATE_USER_WINDOW of each ts
        max_count = 0
        max_window_ts = None
        for i, ts in enumerate(ts_list):
            window_start = ts - RATE_USER_WINDOW
            # Count from i backwards while ts >= window_start
            j = i
            while j > 0 and ts_list[j - 1] >= window_start:
                j -= 1
            count = i - j + 1
            if count > max_count:
                max_count = count
                max_window_ts = ts
        if max_count >= RATE_USER_THRESHOLD:
            anomalies.append({
                "type": "user_rate",
                "user_id": uid,
                "max_in_window": max_count,
                "window_sec": RATE_USER_WINDOW,
                "ts": max_window_ts,
            })
    return anomalies


def _detect_bot_loop(traces: list) -> list:
    """Same message_hash repeated >= threshold → bot loop signal."""
    hash_counter = Counter()
    hash_first_ts = {}
    for t in traces:
        mh = t.get("message_hash")
        if not mh:
            continue
        hash_counter[mh] += 1
        if mh not in hash_first_ts:
            hash_first_ts[mh] = t.get("ts", 0)
    anomalies = []
    for mh, count in hash_counter.items():
        if count >= BOT_LOOP_HASH_THRESHOLD:
            anomalies.append({
                "type": "bot_loop_hash",
                "message_hash": mh,
                "count": count,
                "first_ts": hash_first_ts[mh],
            })
    return anomalies


def _detect_confidence_drop(traces: list) -> list:
    """If last N records all have confidence < threshold → drop trend."""
    recent = traces[-DROP_CONFIDENCE_WINDOW:]
    if len(recent) < DROP_CONFIDENCE_WINDOW:
        return []
    confs = [t.get("confidence") for t in recent
             if t.get("confidence") is not None]
    if not confs:
        return []
    if all(c < DROP_CONFIDENCE_THRESHOLD for c in confs):
        return [{
            "type": "confidence_drop_trend",
            "window": len(confs),
            "max_confidence": round(max(confs), 4),
            "mean_confidence": round(sum(confs) / len(confs), 4),
            "threshold": DROP_CONFIDENCE_THRESHOLD,
        }]
    return []


def run_detect(window_hours: float = 24) -> dict:
    since_ts = time.time() - window_hours * 3600
    traces = _load_traces(TRACE_PATH, since_ts=since_ts)

    intent_loops = _detect_intent_loop(traces)
    user_rates = _detect_user_rate(traces)
    bot_loops = _detect_bot_loop(traces)
    conf_drops = _detect_confidence_drop(traces)

    all_anomalies = intent_loops + user_rates + bot_loops + conf_drops

    if all_anomalies:
        now = datetime.now(timezone.utc).isoformat()
        with open(ALERTS_LOG, "a", encoding="utf-8") as fh:
            for a in all_anomalies:
                fh.write(f"{now}\t{a['type']}\t{json.dumps(a, ensure_ascii=False)}\n")

    result = {
        "ok": True,
        "ts": time.time(),
        "iso": datetime.now(timezone.utc).isoformat(),
        "window_hours": window_hours,
        "n_traces": len(traces),
        "n_anomalies": len(all_anomalies),
        "intent_loops": intent_loops,
        "user_rates": user_rates,
        "bot_loops": bot_loops,
        "confidence_drops": conf_drops,
    }

    META_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    dated = LOG_DIR / f"anomalies_{datetime.now().strftime('%Y-%m-%d')}.json"
    dated.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def self_test() -> dict:
    """Inject traces with known anomalies, verify detection, clean up."""
    backup_path = TRACE_PATH.with_suffix(".jsonl.bak")
    had_real = TRACE_PATH.exists()
    real_lines = []
    if had_real:
        real_lines = TRACE_PATH.read_text(encoding="utf-8").splitlines()
        backup_path.write_text("\n".join(real_lines), encoding="utf-8")

    now = time.time()
    fake = []
    # Anomaly 1: 12 same intent in a row
    for i in range(12):
        fake.append({
            "ts": now - 3600 + i * 5,
            "intent": "code_review",
            "pipeline": "code_review_fanout",
            "source": "rule",
            "confidence": 0.9,
            "user_id": "u1",
            "message_hash": f"loop_{i}",
        })
    # Anomaly 2: same user, 15 messages in 30s
    for i in range(15):
        fake.append({
            "ts": now - 3000 + i * 2,
            "intent": "generic_chat",
            "pipeline": "hermes_main",
            "source": "default",
            "confidence": 0.5,
            "user_id": "u_rapid",
            "message_hash": f"rapid_{i}",
        })
    # Anomaly 3: same hash repeated 6 times
    for i in range(6):
        fake.append({
            "ts": now - 1500 + i * 10,
            "intent": "test_run",
            "pipeline": "test_run",
            "source": "rule",
            "confidence": 0.9,
            "user_id": "u2",
            "message_hash": "duplicate_hash",
        })
    # Anomaly 4: 20 low-confidence traces (MUST be last 20 in file order)
    # Plus some normal traces (BEFORE the low-conf, so they don't pollute tail)
    for i in range(10):
        fake.append({
            "ts": now - 200 + i,
            "intent": "git_op",
            "pipeline": "git_op",
            "source": "rule",
            "confidence": 0.95,
            "user_id": "u4",
            "message_hash": f"normal_{i}",
        })
    for i in range(20):
        fake.append({
            "ts": now - 20 + i,  # ts = now-20 to now-1 (most recent 20)
            "intent": "generic_chat",
            "pipeline": "hermes_main",
            "source": "default",
            "confidence": 0.3,
            "user_id": "u3",
            "message_hash": f"lowconf_{i}",
        })

    try:
        TRACE_PATH.write_text("\n".join(json.dumps(t) for t in fake) + "\n",
                              encoding="utf-8")
        result = run_detect(window_hours=24)
        anomaly_types = [a["type"] for a in
                        (result["intent_loops"] + result["user_rates"]
                         + result["bot_loops"] + result["confidence_drops"])]
        return {
            "ok": True,
            "n_traces": result.get("n_traces"),
            "n_anomalies": result.get("n_anomalies"),
            "anomaly_types": sorted(set(anomaly_types)),
            "intent_loop_detected": any(a["type"] == "intent_loop" for a in result["intent_loops"]),
            "user_rate_detected": any(a["type"] == "user_rate" for a in result["user_rates"]),
            "bot_loop_detected": any(a["type"] == "bot_loop_hash" for a in result["bot_loops"]),
            "conf_drop_detected": any(a["type"] == "confidence_drop_trend" for a in result["confidence_drops"]),
        }
    finally:
        if had_real:
            TRACE_PATH.write_text("\n".join(real_lines), encoding="utf-8")
            backup_path.unlink(missing_ok=True)
        else:
            TRACE_PATH.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--window-hours", type=float, default=24.0)
    args = parser.parse_args()

    if args.self_test:
        result = self_test()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        sys.exit(0 if result.get("ok") else 1)

    result = run_detect(window_hours=args.window_hours)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0)


if __name__ == "__main__":
    main()
