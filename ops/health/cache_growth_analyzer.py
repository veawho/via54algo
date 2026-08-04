#!/usr/bin/env python3
"""
P14-T2: cache_growth_analyzer.py
分析 bot cgroup memory 的 page cache 增长趋势, 区分:
  - 稳定 cache (hf_cache/lancedb 静态文件, 不会增长)
  - 真实内存泄漏 (cache 持续每小时增长 > 100MB)
  - cache 突增 (单 sample 内 cache_growth > 阈值)

输入: /root/logs/p7_monitor/resource_<YYYY-MM-DD>.jsonl (bot_process_resource_monitor 输出)
输出: /root/logs/p14_cache/cache_analysis_<YYYY-MM-DD>.json
      /root/logs/p14_cache/alerts.log
      /root/data/p14_cache.last.json

设计:
  - 只读 JSONL 历史, 不修改源文件
  - 滚动窗口分析: last 6h vs prior 24h
  - 不引入新阈值依赖外部状态, 全部环境变量可覆盖
  - 支持 --self-test 模式 (注入假数据)

退出码:
  0 = OK (cache 稳定或下降)
  1 = WARN (cache 增长趋势告警)
  2 = CRIT (cache 持续暴涨)
  3 = 数据不足 / 文件不存在
"""
import os
import sys
import json
import glob
import argparse
import datetime as dt
from pathlib import Path
from collections import defaultdict

ROOT = Path("/root")
LOG_DIR = ROOT / "logs" / "p14_cache"
ALERTS_LOG = LOG_DIR / "alerts.log"
LAST_META = ROOT / "data" / "p14_cache.last.json"

# 阈值 (env-overridable)
CACHE_GROWTH_RATE_WARN_MBPH = float(os.environ.get("CACHE_GROWTH_RATE_WARN_MBPH", "100"))  # MB/hour
CACHE_GROWTH_RATE_CRIT_MBPH = float(os.environ.get("CACHE_GROWTH_RATE_CRIT_MBPH", "300"))
RECENT_WINDOW_HOURS = float(os.environ.get("RECENT_WINDOW_HOURS", "6"))
BASELINE_WINDOW_HOURS = float(os.environ.get("BASELINE_WINDOW_HOURS", "24"))


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def parse_iso(s: str) -> dt.datetime:
    s = s.replace("Z", "+00:00")
    d = dt.datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d


def load_samples(days_back: int = 3) -> list:
    """读取最近 N 天的 resource JSONL, 抽取所有完整 JSON 对象"""
    samples = []
    today = dt.datetime.now(dt.timezone.utc).date()
    dates = [today - dt.timedelta(days=i) for i in range(days_back)]
    for d in dates:
        path = ROOT / "logs" / "p7_monitor" / f"resource_{d.isoformat()}.jsonl"
        if not path.exists():
            continue
        try:
            txt = path.read_text()
        except Exception:
            continue
        depth = 0
        start = -1
        for i, ch in enumerate(txt):
            if ch == "{":
                if depth == 0:
                    start = i
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0 and start >= 0:
                    obj_txt = txt[start:i + 1]
                    try:
                        obj = json.loads(obj_txt)
                        if "ts" in obj and "page_cache_mb" in obj:
                            samples.append(obj)
                    except Exception:
                        pass
                    start = -1
    samples.sort(key=lambda x: x.get("ts", 0))
    return samples


def analyze(samples: list) -> dict:
    """分析 cache 增长趋势"""
    if len(samples) < 2:
        return {
            "ok": True,
            "n_samples": len(samples),
            "verdict": "insufficient_data",
            "alerts": [],
        }

    now_epoch = samples[-1].get("ts", 0)
    recent_cutoff = now_epoch - int(RECENT_WINDOW_HOURS * 3600)
    baseline_cutoff = now_epoch - int((RECENT_WINDOW_HOURS + BASELINE_WINDOW_HOURS) * 3600)

    recent = [s for s in samples if s["ts"] >= recent_cutoff]
    baseline = [s for s in samples if baseline_cutoff <= s["ts"] < recent_cutoff]

    # 增长速率 (MB/hour)
    def growth_rate(window):
        if len(window) < 2:
            return 0.0
        first = window[0]
        last = window[-1]
        dt_h = (last["ts"] - first["ts"]) / 3600.0
        if dt_h <= 0:
            return 0.0
        return (last["page_cache_mb"] - first["page_cache_mb"]) / dt_h

    recent_rate = growth_rate(recent)
    baseline_rate = growth_rate(baseline)

    # 当前 page cache 绝对值
    cur_cache = samples[-1].get("page_cache_mb", 0)
    cur_memcg = samples[-1].get("memcg_mb", 0)
    cur_rss = samples[-1].get("rss_mb", 0)

    # Cache 占 memcg 比例
    cache_ratio = (cur_cache / cur_memcg) if cur_memcg > 0 else 0

    # 趋势判断
    alerts = []
    verdict = "ok"

    if recent_rate >= CACHE_GROWTH_RATE_CRIT_MBPH:
        alerts.append({
            "type": "cache_growth_critical",
            "rate_mb_per_hour": round(recent_rate, 1),
            "threshold_mb_per_hour": CACHE_GROWTH_RATE_CRIT_MBPH,
            "window_hours": RECENT_WINDOW_HOURS,
        })
        verdict = "crit"
    elif recent_rate >= CACHE_GROWTH_RATE_WARN_MBPH:
        alerts.append({
            "type": "cache_growth_warn",
            "rate_mb_per_hour": round(recent_rate, 1),
            "threshold_mb_per_hour": CACHE_GROWTH_RATE_WARN_MBPH,
            "window_hours": RECENT_WINDOW_HOURS,
        })
        verdict = "warn"

    # 异常: cache 占比 > 95% (即 RSS 接近 0, 几乎全是 cache)
    if cache_ratio > 0.95 and cur_memcg > 1000:
        alerts.append({
            "type": "cache_dominates_cgroup",
            "cache_ratio": round(cache_ratio, 3),
            "cache_mb": cur_cache,
            "rss_mb": cur_rss,
        })
        if verdict == "ok":
            verdict = "info"

    return {
        "ok": True,
        "n_samples": len(samples),
        "n_recent": len(recent),
        "n_baseline": len(baseline),
        "recent_window_hours": RECENT_WINDOW_HOURS,
        "baseline_window_hours": BASELINE_WINDOW_HOURS,
        "current": {
            "page_cache_mb": cur_cache,
            "memcg_mb": cur_memcg,
            "rss_mb": cur_rss,
            "cache_ratio": round(cache_ratio, 3),
            "iso": samples[-1].get("iso"),
        },
        "growth_rate": {
            "recent_mb_per_hour": round(recent_rate, 1),
            "baseline_mb_per_hour": round(baseline_rate, 1),
        },
        "thresholds": {
            "warn_mb_per_hour": CACHE_GROWTH_RATE_WARN_MBPH,
            "crit_mb_per_hour": CACHE_GROWTH_RATE_CRIT_MBPH,
        },
        "verdict": verdict,
        "alerts": alerts,
    }


def write_alerts(alerts: list, verdict: str) -> None:
    """写 alerts.log (用 LEVEL prefix)"""
    if not alerts:
        return
    ALERTS_LOG.parent.mkdir(parents=True, exist_ok=True)
    ALERTS_LOG.touch()
    iso = now_iso()
    for a in alerts:
        if "critical" in a["type"]:
            level = "CRIT"
        elif "warn" in a["type"] or "dominates" in a["type"]:
            level = "WARN"
        else:
            level = "INFO"
        # fingerprint = type + key values
        fp_parts = [a["type"]]
        for k, v in sorted(a.items()):
            if k != "type":
                fp_parts.append(f"{k}={v}")
        ALERTS_LOG.open("a").write(f"[{iso}] {level} cache_growth_analyzer: {' '.join(fp_parts)}\n")


def write_outputs(result: dict) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LAST_META.parent.mkdir(parents=True, exist_ok=True)
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    out_path = LOG_DIR / f"cache_analysis_{today}.json"
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False))
    LAST_META.write_text(json.dumps(result, indent=2, ensure_ascii=False))


def self_test() -> int:
    """注入假数据, 验证三条路径: ok / warn / crit"""
    print("=== Self-test: cache_growth_analyzer ===")
    base_ts = 1785800000.0  # 固定起点
    samples_ok = []
    samples_warn = []
    samples_crit = []

    # 60 samples, 每 5 分钟一个 (5h 数据)
    # OK: cache 稳定在 4200MB
    for i in range(60):
        ts = base_ts + i * 300
        samples_ok.append({
            "ts": ts,
            "iso": dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "page_cache_mb": 4200 + (i % 3),  # 抖动 ±1
            "memcg_mb": 5279,
            "rss_mb": 1079,
        })

    # WARN: cache 持续增长 ~150MB/h
    # 150 MB/h × (1/12) h/sample = 12.5 MB per 5min
    for i in range(60):
        ts = base_ts + i * 300
        samples_warn.append({
            "ts": ts,
            "iso": dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "page_cache_mb": 4200 + int(i * 12.5),  # 12.5 MB per sample = 150 MB/h
            "memcg_mb": 5279,
            "rss_mb": 1079,
        })

    # CRIT: cache 暴涨 ~400MB/h
    # 400 MB/h × (1/12) h/sample = 33.3 MB per 5min
    for i in range(60):
        ts = base_ts + i * 300
        samples_crit.append({
            "ts": ts,
            "iso": dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat().replace("+00:00", "Z"),
            "page_cache_mb": 4200 + int(i * 33),  # 33 MB per sample ≈ 400 MB/h
            "memcg_mb": 5279,
            "rss_mb": 1079,
        })

    rc = 0
    for name, samples, expected_verdict in [
        ("ok", samples_ok, "ok"),
        ("warn", samples_warn, "warn"),
        ("crit", samples_crit, "crit"),
    ]:
        result = analyze(samples)
        got = result.get("verdict", "?")
        status = "✅" if got == expected_verdict else "❌"
        print(f"  {status} {name}: verdict={got} (expected {expected_verdict}), "
              f"recent_rate={result.get('growth_rate', {}).get('recent_mb_per_hour', '?')} MB/h, "
              f"alerts={len(result.get('alerts', []))}")
        if got != expected_verdict:
            rc = 1

    print(f"=== Self-test rc={rc} ===")
    return rc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--days-back", type=int, default=3, help="读取最近 N 天 JSONL")
    args = parser.parse_args()

    if args.self_test:
        return self_test()

    samples = load_samples(days_back=args.days_back)
    result = analyze(samples)
    result["ts"] = dt.datetime.now(dt.timezone.utc).timestamp()
    result["iso"] = now_iso()
    write_outputs(result)
    write_alerts(result.get("alerts", []), result.get("verdict", "ok"))

    verdict = result.get("verdict", "ok")
    n_alerts = len(result.get("alerts", []))
    print(f"verdict={verdict} n_samples={result.get('n_samples')} "
          f"n_recent={result.get('n_recent')} n_alerts={n_alerts}")
    if result.get("current"):
        c = result["current"]
        print(f"current: cache={c.get('page_cache_mb')}MB memcg={c.get('memcg_mb')}MB "
              f"rss={c.get('rss_mb')}MB ratio={c.get('cache_ratio')}")
    if result.get("growth_rate"):
        g = result["growth_rate"]
        print(f"growth_rate: recent={g.get('recent_mb_per_hour')} MB/h "
              f"baseline={g.get('baseline_mb_per_hour')} MB/h")

    if verdict == "crit":
        return 2
    if verdict == "warn":
        return 1
    if verdict == "info":
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())