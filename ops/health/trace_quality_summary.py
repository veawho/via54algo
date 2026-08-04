#!/usr/local/lib/hermes-agent/venv/bin/python3
"""P12-T1: trace_quality_summary.py

Consolidated daily report combining trace routing/anomaly/feedback/coverage
into a single JSON snapshot. Powers cross-domain observability without
requiring separate queries per domain.

Reads:
  /root/data/trace_intent_distribution.last.json
  /root/data/trace_anomaly.last.json
  /root/data/feedback_loop_health.last.json
  /root/data/test_coverage.last.json
  /root/logs/trace_intent/intent_<DATE>.json (optional enrichment)

Writes:
  /root/data/trace_quality_summary.last.json
  /root/logs/trace_quality/summary_<YYYY-MM-DD>.json

Self-test: --self-test (injects stubs).
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path("/root")
DATA = ROOT / "data"
LOGS = ROOT / "logs" / "trace_quality"
LOGS.mkdir(parents=True, exist_ok=True)

INPUTS = {
    "intent": DATA / "trace_intent_distribution.last.json",
    "anomaly": DATA / "trace_anomaly.last.json",
    "feedback": DATA / "feedback_loop_health.last.json",
    "coverage": DATA / "test_coverage.last.json",
}


def _read_input(p: Path) -> dict | None:
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _status_v(field: dict | None, ok_key: str = "ok", present_keys: list | None = None) -> str:
    """Return 'ok' | 'stale' | 'missing' based on whether input has data and is recent."""
    if field is None:
        return "missing"
    if not field.get(ok_key):
        return "err"
    if present_keys:
        if all(field.get(k) is None for k in present_keys):
            return "empty"
    return "ok"


def build_summary() -> dict:
    """Read all 4 inputs, produce consolidated summary."""
    inputs = {name: _read_input(p) for name, p in INPUTS.items()}
    statuses = {
        "intent": _status_v(inputs["intent"], "ok", ["n_traces"]),
        "anomaly": _status_v(inputs["anomaly"], "ok", ["n_anomalies"]),
        "feedback": _status_v(inputs["feedback"], "ok", ["n_records"]),
        "coverage": _status_v(inputs["coverage"], "ok", ["n_sources"]),
    }

    # Extract key metrics (None if missing)
    intent = inputs["intent"] or {}
    anomaly = inputs["anomaly"] or {}
    feedback = inputs["feedback"] or {}
    coverage = inputs["coverage"] or {}

    top_intent = intent.get("top_intent")
    top_anomaly = None
    if anomaly.get("intent_loops"):
        top_anomaly = max(anomaly["intent_loops"], key=lambda x: x.get("count", 0))
    elif anomaly.get("confidence_drops"):
        top_anomaly = max(anomaly["confidence_drops"], key=lambda x: x.get("count", 0))

    summary = {
        "ok": True,
        "ts": time.time(),
        "iso": datetime.now(timezone.utc).isoformat(),
        "inputs_status": statuses,
        "all_inputs_ok": all(s == "ok" for s in statuses.values()),
        # Routing
        "n_traces": intent.get("n_traces"),
        "n_unique_queries": intent.get("n_unique_queries"),
        "layer0_fired_pct": intent.get("layer0_fired_pct"),
        "top_intent": top_intent,
        # Anomalies
        "n_anomalies": anomaly.get("n_anomalies"),
        "intent_loops_count": sum(1 for _ in (anomaly.get("intent_loops") or [])),
        "user_rates_count": sum(1 for _ in (anomaly.get("user_rates") or [])),
        "bot_loops_count": sum(1 for _ in (anomaly.get("bot_loops") or [])),
        "top_anomaly": top_anomaly,
        # Feedback
        "feedback_n_records": feedback.get("n_records"),
        "feedback_correction_rate": feedback.get("correction_rate"),
        # Coverage
        "test_coverage_pct": coverage.get("coverage_pct"),
        "n_untested": coverage.get("n_untested"),
    }

    # Derived health score: simple weighted
    score_parts = []
    if summary["n_traces"]:
        # Higher n_traces = better utilization (sigmoid threshold 30)
        score_parts.append(min(summary["n_traces"] / 30.0, 1.0) * 0.25)
    if summary["n_anomalies"] is not None:
        # Fewer anomalies = better
        score_parts.append(max(0, 1.0 - summary["n_anomalies"] / 20.0) * 0.35)
    if summary["feedback_correction_rate"] is not None:
        # Lower correction_rate = better
        score_parts.append(max(0, 1.0 - summary["feedback_correction_rate"]) * 0.20)
    if summary["test_coverage_pct"] is not None:
        score_parts.append(summary["test_coverage_pct"] / 100.0 * 0.20)
    summary["health_score"] = round(sum(score_parts), 3) if score_parts else None
    summary["health_grade"] = (
        "A" if summary["health_score"] and summary["health_score"] >= 0.85
        else "B" if summary["health_score"] and summary["health_score"] >= 0.70
        else "C" if summary["health_score"] and summary["health_score"] >= 0.50
        else "D" if summary["health_score"] is not None
        else "F"
    )

    return summary


def persist(summary: dict) -> dict:
    (DATA / "trace_quality_summary.last.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    dated = LOGS / f"summary_{datetime.now().strftime('%Y-%m-%d')}.json"
    dated.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"ok": True, "last_path": str(DATA / "trace_quality_summary.last.json"),
            "dated_path": str(dated)}


def self_test() -> dict:
    """Inject 4 stub inputs, build summary, verify fields."""
    stubs = {
        INPUTS["intent"]: {
            "ok": True, "n_traces": 50, "n_unique_queries": 15,
            "intent_distribution": {"code_review": 20, "test_run": 10},
            "source_distribution": {"ml": 30, "rule": 20},
            "layer0_fired_pct": 0.6, "blocked_pct": 0.05,
            "top_intent": {"name": "code_review", "count": 20},
        },
        INPUTS["anomaly"]: {
            "ok": True, "n_anomalies": 5,
            "intent_loops": [{"name": "code_review", "count": 3}],
            "user_rates": [],
            "bot_loops": [{"name": "test_run", "count": 2}],
            "confidence_drops": [],
        },
        INPUTS["feedback"]: {
            "ok": True, "n_records": 100,
            "n_corrected": 10, "correction_rate": 0.10,
        },
        INPUTS["coverage"]: {
            "ok": True, "n_sources": 80, "n_tests": 60,
            "coverage_pct": 0.75, "n_untested": 20,
        },
    }
    backup = {}
    try:
        for path, stub in stubs.items():
            if path.exists():
                backup[path] = path.read_text(encoding="utf-8")
            path.write_text(json.dumps(stub, ensure_ascii=False), encoding="utf-8")

        summary = build_summary()
        ok = (
            summary.get("all_inputs_ok") is True
            and summary.get("n_traces") == 50
            and summary.get("n_anomalies") == 5
            and summary.get("feedback_correction_rate") == 0.10
            and summary.get("test_coverage_pct") == 0.75
            and summary.get("health_grade") in {"A", "B", "C", "D"}
        )
        return {
            "ok": ok,
            "all_inputs_ok": summary.get("all_inputs_ok"),
            "n_traces": summary.get("n_traces"),
            "n_anomalies": summary.get("n_anomalies"),
            "feedback_correction_rate": summary.get("feedback_correction_rate"),
            "test_coverage_pct": summary.get("test_coverage_pct"),
            "health_score": summary.get("health_score"),
            "health_grade": summary.get("health_grade"),
            "intent_loops_count": summary.get("intent_loops_count"),
            "bot_loops_count": summary.get("bot_loops_count"),
        }
    finally:
        for path, original in backup.items():
            path.write_text(original, encoding="utf-8")
        for path in stubs:
            if path not in backup and path.exists():
                try:
                    path.unlink()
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

    summary = build_summary()
    persist(summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    sys.exit(0 if summary.get("ok") else 1)


if __name__ == "__main__":
    main()
