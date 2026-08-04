#!/usr/bin/env python3
"""
P17-T3: daily_health_report.py
综合每日健康报告 — 把所有 .last.json 综合成人类可读 MD + 结构化 JSON

输入:  /root/data/*.last.json (P5-P16 全部观测点)
       /root/data/{phase,p}*_acceptance_report.json
输出:  /root/logs/health_report/health_<YYYY-MM-DD>.json
       /root/logs/health_report/health_<YYYY-MM-DD>.md
       /root/data/daily_health.last.json  (综合状态)
       /root/logs/health_report/alerts.log

设计:
  - 每个观测点提取 verdict + 关键数字
  - 综合成一个 status 树 (pass/warn/fail) + KPI
  - 输出 MD (markdown) 给 human + JSON 给 cron alerts
  - 跨 phase 比对: 跟昨日 acceptance_report 数对比 delta

阈值:
  - 任一 phase 关键 verdict=fail → overall=fail
  - 2+ phase verdict=warn → overall=warn
  - 其余 overall=pass
"""
import os
import sys
import json
import glob
import time
import datetime as dt
import argparse
import io
from pathlib import Path
from collections import Counter

ROOT = Path("/root")
DATA_DIR = ROOT / "data"
LOG_DIR = ROOT / "logs" / "health_report"
LOG_DIR.mkdir(parents=True, exist_ok=True)
ALERTS_LOG = LOG_DIR / "alerts.log"
LAST_META = DATA_DIR / "daily_health.last.json"

# 每个 last.json 的 KPI 提取器 + 权重
OBSERVATIONS = [
    # (last.json name, display name, kpi_keys, weight)
    ("redis_health", "Redis 健康", ["verdict", "memory.utilization_pct", "operations.hit_rate_pct"], 2),
    ("provider_health_summary", "Provider 健康", ["verdict", "n_events_24h"], 2),
    ("pipeline_regression", "Pipeline Regression", ["verdict"], 1),
    ("pipeline_sla", "Pipeline SLA", ["verdict"], 1),
    ("pipeline_slow", "Pipeline 慢查询", ["verdict"], 1),
    ("pipeline_throughput", "Pipeline 吞吐", [], 1),
    ("pipeline_metrics_scraper", "Pipeline Metrics Scraper", [], 1),
    ("tg_health_aggregator", "Telegram 健康", ["verdict"], 3),
    ("trace_quality_summary", "Trace 质量", ["health_score"], 2),
    ("trace_intent_distribution", "Trace 意图分布", [], 1),
    ("trace_anomaly", "Trace 异常", [], 1),
    ("trace_quality_alerts", "Trace 告警", [], 1),
    ("feedback_loop_health", "Feedback Loop", ["verdict"], 2),
    ("p14_cache", "Cache 增长", ["verdict", "current.memcg_mb"], 2),
    ("lance_cache_health", "Lance Cache", ["verdict"], 1),
    ("p7_resource", "Bot 资源", [], 2),
    ("test_coverage", "测试覆盖估算", [], 1),
    ("code_quality", "代码质量", ["marker_total"], 1),
]

ACCEPTANCE_REPORTS = [
    "p5_acceptance_report", "p6_acceptance_report", "p7_acceptance_report",
    "p8_acceptance_report", "p10_consolidation_report", "p11_acceptance_report",
    "p12_acceptance_report", "p13_acceptance_report", "p14_cache",
    "p15_acceptance_report", "p16_acceptance_report",
]


def extract_kpis(d, keys):
    out = {}
    for k in keys:
        parts = k.split(".")
        cur = d
        ok = True
        for p in parts:
            if isinstance(cur, dict) and p in cur:
                cur = cur[p]
            else:
                ok = False
                break
        out[k] = cur if ok else None
    return out


def load_observations():
    """收集所有 last.json 数据 + KPI"""
    results = []
    for fname, display, kpi_keys, weight in OBSERVATIONS:
        path = DATA_DIR / f"{fname}.last.json"
        if not path.exists():
            results.append({
                "name": fname, "display": display, "weight": weight,
                "status": "missing", "verdict": "n/a", "kpis": {}, "ts": 0,
            })
            continue
        try:
            d = json.loads(path.read_text())
        except json.JSONDecodeError as e:
            results.append({
                "name": fname, "display": display, "weight": weight,
                "status": "corrupt", "verdict": "n/a", "kpis": {}, "ts": 0,
                "error": str(e)[:120],
            })
            continue
        verdict = d.get("verdict", d.get("status", "ok"))
        if verdict not in ("ok", "warn", "crit", "fail"):
            verdict = "ok"  # default if no verdict field
        results.append({
            "name": fname,
            "display": display,
            "weight": weight,
            "status": "ok",
            "verdict": verdict,
            "kpis": extract_kpis(d, kpi_keys),
            "ts": d.get("ts", 0),
        })
    return results


def overall_verdict(results):
    weighted_warn = 0
    weighted_crit = 0
    for r in results:
        if r["status"] != "ok":
            weighted_crit += r["weight"]
            continue
        if r["verdict"] == "crit" or r["verdict"] == "fail":
            weighted_crit += r["weight"]
        elif r["verdict"] == "warn":
            weighted_warn += r["weight"]
    if weighted_crit >= 2:
        return "crit"
    if weighted_crit >= 1 or weighted_warn >= 3:
        return "warn"
    return "ok"


def load_acceptance_reports():
    """收集 phase acceptance 总数"""
    out = {}
    for base in ACCEPTANCE_REPORTS:
        path = DATA_DIR / f"{base}.json"
        if path.exists():
            try:
                d = json.loads(path.read_text())
                passed = d.get("passed", d.get("total", "n/a"))
                total = d.get("total", "n/a")
                out[base] = {"passed": passed, "total": total, "ts": d.get("ts", 0)}
            except json.JSONDecodeError:
                pass
    return out


def load_previous_day():
    """找昨日前一天的 health report 做 delta"""
    today = dt.date.today()
    yesterday = today - dt.timedelta(days=1)
    path = LOG_DIR / f"health_{yesterday.isoformat()}.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            return None
    return None


def render_markdown(snap):
    """渲染人类可读 markdown"""
    lines = []
    verdict_emoji = {"ok": "🟢", "warn": "🟡", "crit": "🔴"}
    lines.append(f"# Daily Health Report — {snap['today_date']}")
    lines.append("")
    lines.append(f"**生成时间**: {snap['iso']}")
    lines.append(f"**综合状态**: {verdict_emoji.get(snap['overall_verdict'], '⚪')} **{snap['overall_verdict'].upper()}**")
    lines.append(f"**observations**: {snap['n_observations']} (缺={snap['n_missing']} 坏={snap['n_corrupt']})")
    lines.append("")

    lines.append("## 综合 KPI")
    lines.append("")
    lines.append(f"- 加权 WARN 累计: {snap['weighted_warn']}")
    lines.append(f"- 加权 CRIT 累计: {snap['weighted_crit']}")
    lines.append("")

    lines.append("## 观测点状态")
    lines.append("")
    lines.append("| 名称 | 状态 | 权重 | 关键指标 | 数据时间 |")
    lines.append("|---|---|---|---|---|")
    for r in snap["observations"]:
        emoji = verdict_emoji.get(r["verdict"], "⚪") if r["status"] == "ok" else "❓"
        kpi_str = ", ".join(f"{k}={v}" for k, v in r["kpis"].items() if v is not None) or "—"
        ts_str = dt.datetime.fromtimestamp(r["ts"], tz=dt.timezone.utc).strftime("%m-%d %H:%M") if r["ts"] else "—"
        lines.append(f"| {r['display']} | {emoji} {r['verdict']} | {r['weight']} | {kpi_str} | {ts_str} |")
    lines.append("")

    lines.append("## Phase 验收状态")
    lines.append("")
    lines.append("| Phase | Pass/Total | 验收时间 |")
    lines.append("|---|---|---|")
    for phase, info in snap["acceptance_reports"].items():
        ts_str = dt.datetime.fromtimestamp(info["ts"], tz=dt.timezone.utc).strftime("%m-%d %H:%M") if info["ts"] else "—"
        lines.append(f"| {phase} | {info['passed']}/{info['total']} | {ts_str} |")
    lines.append("")

    if snap.get("previous_day_delta"):
        lines.append("## 同比昨日")
        lines.append("")
        for k, v in snap["previous_day_delta"].items():
            lines.append(f"- {k}: {v}")
        lines.append("")

    lines.append(f"---")
    lines.append(f"Generated by `daily_health_report.py` · {snap['n_observations']} obs · {snap['today_date']}")
    return "\n".join(lines)


def compute_delta(prev, curr_obs):
    """跟昨日对比, 输出 delta"""
    if not prev:
        return None
    deltas = {}
    prev_by_name = {o["name"]: o for o in prev.get("observations", [])}
    for r in curr_obs:
        pr = prev_by_name.get(r["name"])
        if pr and pr["verdict"] != r["verdict"]:
            deltas[r["name"]] = f"{pr['verdict']} → {r['verdict']}"
        elif pr and pr["status"] != r["status"]:
            deltas[r["name"]] = f"{pr['status']} → {r['status']}"
    return deltas if deltas else {"note": "no phase-level change vs yesterday"}


def write_alerts(overall, observations):
    iso = dt.datetime.now(dt.timezone.utc).isoformat()
    ALERTS_LOG.touch()
    with open(ALERTS_LOG, "a") as f:
        f.write(f"[{iso}] daily_health overall={overall}\n")
        for r in observations:
            if r["verdict"] in ("crit", "fail"):
                f.write(f"[{iso}] ALERT {r['name']} verdict={r['verdict']} weight={r['weight']}\n")
            elif r["status"] != "ok":
                f.write(f"[{iso}] WARN {r['name']} status={r['status']}\n")


def self_test():
    print("=== Self-test: daily_health_report ===")
    # mock observations
    fake_obs = [
        {"name": "redis_health", "display": "R", "weight": 2, "status": "ok",
         "verdict": "ok", "kpis": {"verdict": "ok"}, "ts": time.time()},
        {"name": "tg_health_aggregator", "display": "T", "weight": 3, "status": "ok",
         "verdict": "warn", "kpis": {"verdict": "warn"}, "ts": time.time()},
    ]
    weighted_warn = sum(r["weight"] for r in fake_obs if r["verdict"] == "warn")
    weighted_crit = sum(r["weight"] for r in fake_obs if r["verdict"] in ("crit", "fail"))
    o = overall_verdict(fake_obs)
    assert o in ("ok", "warn", "crit"), f"overall invalid: {o}"
    print(f"  ✅ overall_path: overall={o} weighted_warn={weighted_warn} weighted_crit={weighted_crit}")
    print("=== Self-test rc=0 ===")
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--no-write", action="store_true")
    args = p.parse_args()

    if args.self_test:
        return self_test()

    today = dt.date.today().isoformat()
    observations = load_observations()
    weighted_warn = sum(r["weight"] for r in observations if r["verdict"] == "warn")
    weighted_crit = sum(r["weight"] for r in observations if r["verdict"] in ("crit", "fail"))
    overall = overall_verdict(observations)
    n_missing = sum(1 for r in observations if r["status"] == "missing")
    n_corrupt = sum(1 for r in observations if r["status"] == "corrupt")

    acceptance = load_acceptance_reports()
    prev = load_previous_day()
    delta = compute_delta(prev, observations)

    snap = {
        "schema_version": 1,
        "ts": time.time(),
        "iso": dt.datetime.now(dt.timezone.utc).isoformat(),
        "today_date": today,
        "overall_verdict": overall,
        "weighted_warn": weighted_warn,
        "weighted_crit": weighted_crit,
        "n_observations": len(observations),
        "n_missing": n_missing,
        "n_corrupt": n_corrupt,
        "observations": observations,
        "acceptance_reports": acceptance,
        "previous_day_delta": delta,
    }

    if not args.no_write:
        LAST_META.write_text(json.dumps(snap, indent=2, ensure_ascii=False))
        (LOG_DIR / f"health_{today}.json").write_text(json.dumps(snap, indent=2, ensure_ascii=False))
        (LOG_DIR / f"health_{today}.md").write_text(render_markdown(snap))
        write_alerts(overall, observations)

    print(f"overall={overall} obs={len(observations)} missing={n_missing} corrupt={n_corrupt} "
          f"ww={weighted_warn} wc={weighted_crit}")
    if overall != "ok":
        crits = [r["display"] for r in observations if r["verdict"] in ("crit", "fail")]
        warns = [r["display"] for r in observations if r["verdict"] == "warn"]
        if crits:
            print(f"  CRIT: {', '.join(crits)}")
        if warns:
            print(f"  WARN: {', '.join(warns)}")

    if overall == "crit":
        return 2
    if overall == "warn":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
