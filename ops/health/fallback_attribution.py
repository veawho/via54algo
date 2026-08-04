#!/usr/bin/env python3
"""
P19: fallback_attribution.py
Provider 失败归因 + Fallback 链路报表

把 provider_health.jsonl 的失败事件跟 algorithm_traces.jsonl 的 fallback 事件按时间 join,
输出"为什么这些 trace 走了 fallback" 的归因报表。

输入:  /root/data/provider_health.jsonl
       /root/data/algorithm_traces.jsonl
输出:  /root/data/fallback_attribution.last.json
       /root/logs/fallback_attribution/attribution_<YYYY-MM-DD>.json
       /root/logs/fallback_attribution/attribution_<YYYY-MM-DD>.md
       /root/logs/fallback_attribution/alerts.log

归因分类:
  - provider_timeout: 在 ±JOIN_WINDOW_S 内有 provider failure/timeout
  - rule_bypass: reasoning 含 "bypassed" (rule 已直接命中)
  - route_decision: reasoning 含 "ACTIVATED" 但无 provider 失败 → 配置层决策
  - unknown: 其他

阈值:
  - JOIN_WINDOW_S = 30 (provider 失败跟 fallback trace 时间窗)
  - FALLBACK_RATE_WARN = 50% (24h fallback 占比)
  - FALLBACK_RATE_CRIT = 80% (alarm)
  - PROVIDER_TIMEOUT_BURST_WARN = 5 (1h 内 provider timeout 数)
"""
import os
import re
import sys
import json
import time
import argparse
import datetime as dt
from pathlib import Path
from collections import Counter, defaultdict

ROOT = Path("/root")
PROV_JSONL = ROOT / "data" / "provider_health.jsonl"
TRACE_JSONL = ROOT / "data" / "algorithm_traces.jsonl"
LAST_META = ROOT / "data" / "fallback_attribution.last.json"
LOG_DIR = ROOT / "logs" / "fallback_attribution"
ALERTS_LOG = LOG_DIR / "alerts.log"

JOIN_WINDOW_S = int(os.environ.get("P19_JOIN_WINDOW_S", "30"))
FALLBACK_RATE_WARN = float(os.environ.get("P19_FB_RATE_WARN", "50.0"))
FALLBACK_RATE_CRIT = float(os.environ.get("P19_FB_RATE_CRIT", "80.0"))
PROVIDER_TIMEOUT_BURST_WARN = int(os.environ.get("P19_PROV_BURST_WARN", "5"))
PROVIDER_TIMEOUT_BURST_CRIT = int(os.environ.get("P19_PROV_BURST_CRIT", "15"))
# 8-04: 89 timeouts 24h 仍属"持续性"问题, CRIT 阈值从 100 调至 80
PROVIDER_TIMEOUT_TOTAL_CRIT = int(os.environ.get("P19_PROV_TOTAL_CRIT", "80"))
PROVIDER_TIMEOUT_TOTAL_WARN = int(os.environ.get("P19_PROV_TOTAL_WARN", "30"))

WINDOW_24H_S = 86400


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def parse_jsonl(path):
    ok = []
    if not path.exists():
        return ok
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line: continue
            try:
                ok.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return ok


def classify_trace(trace, provider_failures_by_ts):
    """根据 reasoning + 时间窗内 provider 失败, 给出归因分类

    优先级:
      1. reasoning 含 'bypass' → rule_bypass
      2. reasoning 含 'provider=X timeout' → provider_timeout (无论 jsonl 是否记录)
      3. reasoning 含 'activat' 而无具体 provider → route_decision
      4. 其他 → unknown
    """
    reasoning = (trace.get("reasoning") or "")
    reasoning_l = reasoning.lower()
    pipeline = trace.get("pipeline", "")

    if pipeline != "fallback_to_pi":
        return None

    # Extract provider name from "provider=X" pattern
    import re as _re
    prov_match = _re.search(r'provider=([\w\-_.]+)', reasoning)
    extracted_provider = prov_match.group(1) if prov_match else None

    # 1. Rule bypass (highest priority — typically action match)
    if "bypass" in reasoning_l or ("hit:" in reasoning_l and "fallback_to_pi bypassed" in reasoning_l):
        return {
            "category": "rule_bypass",
            "provider": "n/a (rule_match)",
            "reasoning_excerpt": reasoning[:200],
        }

    # 2. Explicit provider timeout / failure (reasoning-based)
    if ("timeout" in reasoning_l or "error" in reasoning_l) and extracted_provider:
        # Try to confirm with provider_health.jsonl join window
        ts = trace.get("ts", 0)
        nearest_diff = None
        nearest_kind = "reasoning_only"
        for pf in provider_failures_by_ts:
            diff = abs(pf["ts"] - ts)
            if diff <= JOIN_WINDOW_S:
                if nearest_diff is None or diff < nearest_diff:
                    nearest_diff = diff
                    nearest_kind = pf.get("kind", "reasoning_only")
        return {
            "category": "provider_timeout",
            "provider": extracted_provider,
            "provider_kind": nearest_kind,
            "ts_diff_s": nearest_diff,
            "reasoning_excerpt": reasoning[:200],
        }

    # 3. ACTIVATED fallback 但 reasoning 模糊
    if "activat" in reasoning_l:
        return {
            "category": "route_decision",
            "provider": extracted_provider or "unknown",
            "reasoning_excerpt": reasoning[:200],
        }

    # 4. Hit but no explicit ACTIVATED (rare)
    if "hit" in reasoning_l:
        return {
            "category": "rule_bypass",
            "provider": "n/a (rule_match)",
            "reasoning_excerpt": reasoning[:200],
        }

    return {
        "category": "unknown",
        "provider": extracted_provider,
        "reasoning_excerpt": reasoning[:200],
    }


def build_alerts(snap):
    alerts = []
    fb_24h = snap["summary"]["fallback_24h"]
    total_24h = snap["summary"]["total_traces_24h"]
    if total_24h > 0:
        fb_rate = fb_24h / total_24h * 100
        if fb_rate >= FALLBACK_RATE_CRIT:
            alerts.append({"level": "crit", "msg": f"fallback rate {fb_rate:.1f}% >= {FALLBACK_RATE_CRIT}% (24h)"})
        elif fb_rate >= FALLBACK_RATE_WARN:
            alerts.append({"level": "warn", "msg": f"fallback rate {fb_rate:.1f}% >= {FALLBACK_RATE_WARN}% (24h)"})

    # Provider timeout — 用 reasoning-based 数 (包括 jsonl 缺失 那些)
    provider_timeout_cat = snap["attribution_categories"].get("provider_timeout", {}).get("count", 0)
    if provider_timeout_cat >= PROVIDER_TIMEOUT_TOTAL_CRIT:
        alerts.append({"level": "crit", "msg": f"provider_timeout 归因 {provider_timeout_cat} in 24h (≥{PROVIDER_TIMEOUT_TOTAL_CRIT}, persistent)"})
    elif provider_timeout_cat >= PROVIDER_TIMEOUT_TOTAL_WARN:
        alerts.append({"level": "warn", "msg": f"provider_timeout 归因 {provider_timeout_cat} in 24h"})

    # Provider timeout burst (reasoning-based) 1h
    now_ts = snap["ts"]
    cutoff_1h = now_ts - 3600
    burst_1h = snap["summary"].get("burst_1h_reasoning", 0)
    if burst_1h >= PROVIDER_TIMEOUT_BURST_CRIT:
        alerts.append({"level": "crit", "msg": f"provider timeout burst {burst_1h} >= {PROVIDER_TIMEOUT_BURST_CRIT} in 1h (reasoning)"})
    elif burst_1h >= PROVIDER_TIMEOUT_BURST_WARN:
        alerts.append({"level": "warn", "msg": f"provider timeout burst {burst_1h} >= {PROVIDER_TIMEOUT_BURST_WARN} in 1h (reasoning)"})

    # Top offending provider (by reasoning-based 24h count)
    top_provider = snap["summary"].get("top_offending_provider_reasoning")
    if top_provider:
        tpo = top_provider["provider"]
        tpo_n = top_provider["timeout_count"]
        if tpo_n >= PROVIDER_TIMEOUT_TOTAL_CRIT:
            alerts.append({
                "level": "crit",
                "msg": f"{tpo} has {tpo_n} timeouts in 24h (reasoning-based) — persistent issue",
            })
        elif tpo_n >= PROVIDER_TIMEOUT_TOTAL_WARN:
            alerts.append({
                "level": "warn",
                "msg": f"{tpo} has {tpo_n} timeouts in 24h (reasoning-based)",
            })

    return alerts


def verdict_from_alerts(alerts):
    levels = {a["level"] for a in alerts}
    if "crit" in levels: return "crit"
    if "warn" in levels: return "warn"
    return "ok"


def render_markdown(snap):
    lines = []
    lines.append(f"# Fallback Attribution Report — {snap['today_date']}")
    lines.append("")
    lines.append(f"**状态**: {snap['verdict'].upper()}")
    lines.append(f"**生成时间**: {snap['iso']}")
    lines.append("")

    s = snap["summary"]
    lines.append("## 24h 总览")
    lines.append("")
    fb_rate = s["fallback_24h"] / s["total_traces_24h"] * 100 if s["total_traces_24h"] > 0 else 0
    lines.append(f"- 总 traces: {s['total_traces_24h']}")
    lines.append(f"- Fallback traces: {s['fallback_24h']} ({fb_rate:.1f}%)")
    lines.append(f"- Provider failures (24h): {s['provider_failures_24h']}")
    lines.append(f"- Provider timeout burst (1h): {s['provider_timeout_burst_1h']}")
    lines.append(f"- Top offending provider: {s.get('top_offending_provider', {}).get('provider', 'n/a')} ({s.get('top_offending_provider', {}).get('timeout_count', 0)} timeouts)")
    lines.append("")

    lines.append("## Fallback 归因分类")
    lines.append("")
    lines.append("| 类别 | 数量 | 占比 |")
    lines.append("|---|---|---|")
    total_fb = sum(v["count"] for v in snap["attribution_categories"].values())
    for cat, info in sorted(snap["attribution_categories"].items(), key=lambda x: -x[1]["count"]):
        pct = info["count"] / total_fb * 100 if total_fb > 0 else 0
        lines.append(f"| {cat} | {info['count']} | {pct:.1f}% |")
    lines.append("")

    if s.get("top_offending_provider"):
        lines.append("## Provider 失败分布 (24h)")
        lines.append("")
        lines.append("| Provider | Kind | 24h 计数 |")
        lines.append("|---|---|---|")
        for pf in s.get("provider_kind_breakdown", [])[:10]:
            lines.append(f"| {pf['provider']} | {pf['kind']} | {pf['count']} |")
        lines.append("")

    if snap.get("alerts"):
        lines.append("## 告警")
        lines.append("")
        for a in snap["alerts"]:
            emoji = "🔴" if a["level"] == "crit" else "🟡"
            lines.append(f"- {emoji} **{a['level'].upper()}**: {a['msg']}")
        lines.append("")

    lines.append("---")
    lines.append(f"Generated by fallback_attribution.py · trace→provider join window: {JOIN_WINDOW_S}s")
    return "\n".join(lines)


def self_test():
    print("=== Self-test: fallback_attribution ===")
    import time as _t
    now = _t.time()
    trace = {
        "ts": now, "pipeline": "fallback_to_pi",
        "intent": "x", "reasoning": "fallback_to_pi ACTIVATED -> provider=minimax-cn timeout=900s",
    }
    provider_failures = [{"ts": now - 5, "provider": "minimax-cn", "kind": "timeout"}]
    cat = classify_trace(trace, provider_failures)
    assert cat is not None
    assert cat["category"] == "provider_timeout", f"got {cat['category']}"
    print(f"  ✅ classify_provider_timeout: provider={cat['provider']} diff={cat['ts_diff_s']}s")

    # Rule bypass case
    trace2 = {
        "ts": now, "pipeline": "fallback_to_pi",
        "intent": "x", "reasoning": "L=rule hit: foo -> bar; fallback_to_pi bypassed",
    }
    cat2 = classify_trace(trace2, [])
    assert cat2["category"] == "rule_bypass", f"got {cat2['category']}"
    print(f"  ✅ classify_rule_bypass: category={cat2['category']}")
    print("=== Self-test rc=0 ===")
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--no-write", action="store_true")
    args = p.parse_args()

    if args.self_test:
        return self_test()

    LOG_DIR.mkdir(parents=True, exist_ok=True)

    today = dt.date.today().isoformat()
    traces = parse_jsonl(TRACE_JSONL)
    providers = parse_jsonl(PROV_JSONL)

    now_ts = time.time()
    traces_24h = [t for t in traces if now_ts - t.get("ts", 0) <= WINDOW_24H_S]
    providers_24h = [p for p in providers if now_ts - p.get("ts", 0) <= WINDOW_24H_S]
    providers_1h = [p for p in providers if now_ts - p.get("ts", 0) <= 3600]
    provider_failures_24h = [p for p in providers_24h if p.get("kind") in ("failure", "timeout", "error")]
    provider_failures_1h = [p for p in providers_1h if p.get("kind") in ("failure", "timeout", "error")]

    # 归因分类: 对每个 fallback trace, 找时间窗内最近的 provider failure
    fallbacks_24h = [t for t in traces_24h if t.get("pipeline") == "fallback_to_pi"]
    providers_by_ts = sorted(provider_failures_24h, key=lambda p: p["ts"])

    attribution_categories = defaultdict(lambda: {"count": 0, "examples": []})
    for t in fallbacks_24h:
        cat = classify_trace(t, providers_by_ts)
        if cat is None:
            continue
        cat_type = cat["category"]
        attribution_categories[cat_type]["count"] += 1
        if len(attribution_categories[cat_type]["examples"]) < 3:
            attribution_categories[cat_type]["examples"].append({
                "reasoning": cat.get("reasoning_excerpt", "")[:120],
                "provider": cat.get("provider"),
            })

    # Provider kind 24h 分布
    pf_kinds = Counter()
    for p in provider_failures_24h:
        pf_kinds[(p.get("provider", "?"), p.get("kind", "?"))] += 1
    provider_kind_breakdown = [
        {"provider": k[0], "kind": k[1], "count": v}
        for k, v in pf_kinds.most_common()
    ]

    # Top offending provider — 两个维度
    top_op_jsonl = {}
    if provider_failures_24h:
        pprov = Counter(p.get("provider") for p in provider_failures_24h)
        top = pprov.most_common(1)[0]
        top_op_jsonl = {
            "provider": top[0],
            "timeout_count": top[1],
            "all_failure_count": sum(pprov.values()),
        }

    # Top offending provider by reasoning (是上游 jsonl 实际记录到)
    reasoning_provider_counts = Counter()
    reasoning_burst_1h = 0
    for t in fallbacks_24h:
        cat_attr = attribution_categories
        # Use cat from per-trace, not bucket aggregation
        pass  # we'll do it below
    # Rebuild per-trace provider count for top_offending_provider_reasoning
    top_op_reasoning = {}
    provider_reasoning_counts = Counter()
    for t in fallbacks_24h:
        cat = classify_trace(t, providers_by_ts)
        if cat and cat["category"] == "provider_timeout":
            provider = cat["provider"]
            if provider != "unknown":
                provider_reasoning_counts[provider] += 1
                if now_ts - t.get("ts", 0) <= 3600:
                    reasoning_burst_1h += 1
    if provider_reasoning_counts:
        top = provider_reasoning_counts.most_common(1)[0]
        top_op_reasoning = {
            "provider": top[0],
            "timeout_count": top[1],
            "all_provider_total": sum(provider_reasoning_counts.values()),
        }

    snap = {
        "schema_version": 1,
        "ts": now_ts,
        "iso": now_iso(),
        "today_date": today,
        "verdict": "ok",  # placeholder
        "summary": {
            "total_traces_24h": len(traces_24h),
            "fallback_24h": len(fallbacks_24h),
            "provider_failures_24h": len(provider_failures_24h),
            "provider_failures_1h": len(provider_failures_1h),
            "provider_timeout_burst_1h": sum(1 for p in providers_1h if p.get("kind") == "timeout"),
            "burst_1h_reasoning": reasoning_burst_1h,
            "top_offending_provider": top_op_jsonl,
            "top_offending_provider_reasoning": top_op_reasoning,
        },
        "attribution_categories": dict(attribution_categories),
        "provider_kind_breakdown": provider_kind_breakdown,
        "join_window_s": JOIN_WINDOW_S,
    }

    snap["alerts"] = build_alerts(snap)
    snap["verdict"] = verdict_from_alerts(snap["alerts"])

    if not args.no_write:
        LAST_META.write_text(json.dumps(snap, indent=2, ensure_ascii=False))
        (LOG_DIR / f"attribution_{today}.json").write_text(json.dumps(snap, indent=2, ensure_ascii=False))
        (LOG_DIR / f"attribution_{today}.md").write_text(render_markdown(snap))
        if snap["alerts"]:
            with open(ALERTS_LOG, "a") as f:
                f.write(f"[{now_iso()}] overall={snap['verdict']} n_alerts={len(snap['alerts'])}\n")
                for a in snap["alerts"]:
                    f.write(f"[{now_iso()}] {a['level'].upper()} {a['msg']}\n")

    s = snap["summary"]
    fb_rate = s["fallback_24h"] / s["total_traces_24h"] * 100 if s["total_traces_24h"] > 0 else 0
    print(f"verdict={snap['verdict']} 24h_traces={s['total_traces_24h']} "
          f"fallback={s['fallback_24h']} ({fb_rate:.1f}%) "
          f"provider_fail={s['provider_failures_24h']} "
          f"burst_1h={s['provider_timeout_burst_1h']}")
    for cat, info in sorted(snap["attribution_categories"].items(), key=lambda x: -x[1]["count"]):
        print(f"  {cat}: {info['count']}")
    if snap.get("alerts"):
        for a in snap["alerts"][:3]:
            print(f"  {a['level'].upper()}: {a['msg']}")

    if snap["verdict"] == "crit": return 2
    if snap["verdict"] == "warn": return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
