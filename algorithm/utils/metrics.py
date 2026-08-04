#!/usr/bin/env python3
"""Prometheus metrics for Algorithm-Driven Multi-Agent System.

Exposes metrics on port 9090 (configurable) for Prometheus scraping.
Tracks:
  - Router decisions (count by intent, source, confidence)
  - Pipeline execution (duration, success/failure)
  - Pi worker pool (active, total spawned, cache hits)
  - Channel adapters (messages received, sent)
  - Hermes fallback (count, duration)
"""
import os
import time
import logging
import threading
from typing import Optional

from prometheus_client import (
    Counter,
    Histogram,
    Gauge,
    start_http_server,
    REGISTRY,
    CollectorRegistry,
)

# === 失忆根因修复 (2026-08-02): 跨进程 Prometheus 计数器 ===
# 现象: bot 进程调 CTXMEM_HOTCACHE_HITS.inc() 只增 bot 进程内存; daemon 的
#       /metrics 端点看不见 (永远是 0), "hot cache 命中率" 始终误导为 0%。
# 修复: 热缓存计数器走 Redis INCR (跨进程原子), /metrics 端 scrape 时
#       通过自定义 Collector 从 Redis 读 — bot 和 daemon 共享同一计数。
import redis as _redis_mod
_REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
_redis_xproc = None
try:
    _redis_xproc = _redis_mod.from_url(_REDIS_URL, decode_responses=True)
    _redis_xproc.ping()
except Exception:
    _redis_xproc = None

_XPROC_KEYS = {
    # track_ctxmem_hotcache 传 prometheus metric 名, 这里查同一 key (无 _xproc_total 后缀)
    # _xproc_inc(name): base_key = _XPROC_KEYS.get(name)
    # Collector 端 scan_iter 用 base_key (metrics:ctxmem:hotcache_hits*)
    "ctxmem_hotcache_hits_total":   "metrics:ctxmem:hotcache_hits",
    "ctxmem_hotcache_misses_total": "metrics:ctxmem:hotcache_misses",
    # === 2026-08-02: inject / llm_summaries 也跨进程 (同 hotcache 模式),
    # 否则 bot/CLI 进程的 inject 计数 daemon 的 :9464 永远看不到 ===
    "ctxmem_inject_total":          "metrics:ctxmem:inject",
    "ctxmem_inject_tokens_total":   "metrics:ctxmem:inject_tokens",
    "ctxmem_llm_summaries_total":   "metrics:ctxmem:llm_summaries",
    "ctxmem_llm_failures_total":    "metrics:ctxmem:llm_failures",
}


def _xproc_inc(name: str, by: int = 1, labels: Optional[dict] = None) -> None:
    """跨进程原子自增, 失败 fail-open 不抛.
    name: prometheus metric 名 (如 'ctxmem_hotcache_hits_total'), lookup _XPROC_KEYS."""
    if _redis_xproc is None:
        return
    # name 是 prometheus metric 名, _XPROC_KEYS 用同名 (如 ctxmem_hotcache_hits_total)
    base_key = _XPROC_KEYS.get(name)
    if not base_key:
        return
    full_key = base_key
    if labels:
        lbl = ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
        full_key = f"{base_key}|{lbl}"
    try:
        _redis_xproc.incrby(full_key, by)
        _redis_xproc.expire(full_key, 86400 * 7)  # 7d 保留, 防泄漏
    except Exception:
        pass


class _XProcCollector:
    """Prometheus Collector: /metrics scrape 时从 Redis 读跨进程计数器."""

    def collect(self):
        from prometheus_client.core import CounterMetricFamily
        if _redis_xproc is None:
            return
        for metric_name, base_key in _XPROC_KEYS.items():
            try:
                # 先 scan 所有候选 key, 按 '|' 前的 base 精确过滤
                # (scan 前缀匹配会误收 inject_tokens 到 inject 等前缀重叠的 family)
                samples = []  # (labels_dict, value)
                for key in _redis_xproc.scan_iter(f"{base_key}*"):
                    base = key.split("|", 1)[0]
                    if base != base_key:
                        continue
                    val = _redis_xproc.get(key)
                    if not val:
                        continue
                    labels = {}
                    if "|" in key:
                        lbl_str = key.split("|", 1)[1]
                        for pair in lbl_str.split(","):
                            if "=" in pair:
                                k, v = pair.split("=", 1)
                                labels[k] = v
                    samples.append((labels, float(val)))
                if not samples:
                    continue
                # 统一 label 名顺序 (sorted), 保证同 metric 各样本 label 结构一致
                label_names = []
                for lbl, _ in samples:
                    for k in lbl:
                        if k not in label_names:
                            label_names.append(k)
                label_names.sort()
                family = CounterMetricFamily(
                    metric_name, "Cross-process counter via Redis", labels=label_names)
                for lbl, val in samples:
                    family.add_metric([lbl.get(k, "") for k in label_names], val)
                yield family
            except Exception:
                continue


# 注册自定义 collector (任何 metrics 模块被 import 时生效)
try:
    REGISTRY.register(_XProcCollector())
except ValueError:
    pass  # 已注册过

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger("metrics")


# === Router metrics ===

ROUTER_DECISIONS = Counter(
    "router_decisions_total",
    "Total routing decisions",
    ["intent", "source", "pipeline"],
)

ROUTER_CONFIDENCE = Histogram(
    "router_confidence",
    "Router confidence histogram",
    ["intent"],
    buckets=[0.1, 0.3, 0.5, 0.7, 0.8, 0.9, 0.95, 0.99, 1.0],
)

ROUTER_LATENCY = Histogram(
    "router_latency_seconds",
    "Router classify latency",
    buckets=[0.001, 0.005, 0.01, 0.05, 0.1, 0.5, 1.0],
)

ROUTER_FALLBACK = Counter(
    "router_fallback_total",
    "Falls back to hermes when confidence low",
    ["reason"],
)


# === Pipeline metrics ===

PIPELINE_DURATION = Histogram(
    "pipeline_duration_seconds",
    "Pipeline execution duration",
    ["pipeline", "status"],
    buckets=[0.1, 1, 5, 10, 30, 60, 120, 300],
)

PIPELINE_ERRORS = Counter(
    "pipeline_errors_total",
    "Pipeline errors",
    ["pipeline", "error_type"],
)


# === Pi worker metrics ===

PI_WORKERS_ACTIVE = Gauge(
    "pi_workers_active",
    "Currently active Pi workers",
)

PI_WORKERS_SPAWNED = Counter(
    "pi_workers_spawned_total",
    "Total Pi workers spawned",
    ["model"],
)

PI_CACHE_HITS = Counter(
    "pi_cache_hits_total",
    "Pi cache hits",
    ["pipeline"],
)

PI_CACHE_MISSES = Counter(
    "pi_cache_misses_total",
    "Pi cache misses",
    ["pipeline"],
)


# === Channel metrics ===

CHANNEL_MESSAGES = Counter(
    "channel_messages_total",
    "Messages received from channels",
    ["channel", "intent"],
)

CHANNEL_RESPONSES = Counter(
    "channel_responses_total",
    "Responses sent to channels",
    ["channel", "status", "mode"],
)


# === Hermes fallback metrics ===

HERMES_FALLBACK_LATENCY = Histogram(
    "hermes_fallback_latency_seconds",
    "Hermes fallback latency",
    buckets=[1, 5, 10, 30, 60, 120, 300],
)

HERMES_FALLBACK_TOKENS = Counter(
    "hermes_fallback_tokens_total",
    "Hermes fallback tokens used",
    ["direction"],  # input/output
)


# === Context-Memory engine metrics (P3) ===

CTXMEM_OBSERVATIONS = Gauge(
    "ctxmem_observations_total",
    "Observations stored in memory engine",
    ["kind"],
)

CTXMEM_CAPTURE = Counter(
    "ctxmem_capture_total",
    "New observations captured by source",
    ["source"],  # pi_sessions / memories / logs / live / experience / llm_summary
)

# === 2026-08-02: inject / llm_summaries / hotcache 统一走 Redis 跨进程 ===
# 本地 Counter 全部删除 (避免与 _XProcCollector yield 同名 metric 撞 "Duplicated timeseries",
# 且 bot/CLI 进程的计数 daemon :9464 看不到). 唯一真实源 = Redis.
# 原代码:
#   CTXMEM_INJECT = Counter("ctxmem_inject_total", ...)
#   CTXMEM_INJECT_TOKENS = Counter("ctxmem_inject_tokens_total", ...)
#   CTXMEM_HOTCACHE_HITS = Counter(...)  /  CTXMEM_HOTCACHE_MISSES = Counter(...)
#   CTXMEM_LLM_SUMMARIES = Counter(...)  /  CTXMEM_LLM_FAILURES = Counter(...)
# 现在只保留 None 占位 (兼容 import 方引用), 计数全走 _xproc_inc.
CTXMEM_INJECT = None
CTXMEM_INJECT_TOKENS = None
CTXMEM_HOTCACHE_HITS = None
CTXMEM_HOTCACHE_MISSES = None
CTXMEM_LLM_SUMMARIES = None
CTXMEM_LLM_FAILURES = None


def track_ctxmem_hotcache(hit: bool) -> None:
    """跨进程热缓存计数 (bot + daemon 共享).
    唯一真实源 = Redis (via _xproc_inc), /metrics 端点由 _XProcCollector 读 Redis."""
    name = "ctxmem_hotcache_hits_total" if hit else "ctxmem_hotcache_misses_total"
    _xproc_inc(name, by=1)

CTXMEM_LAST_SCAN = Gauge(
    "ctxmem_last_scan_timestamp_seconds",
    "Unix time of last successful scan",
)


# === HTTP server ===

_server_started = False
_server_lock = threading.Lock()


def start_metrics_server(port: int = 9090, addr: str = "0.0.0.0"):
    """Start Prometheus metrics HTTP server (once)."""
    global _server_started
    with _server_lock:
        if _server_started:
            return
        try:
            start_http_server(port, addr=addr, registry=REGISTRY)
            _server_started = True
            log.info(f"Prometheus metrics server started on http://{addr}:{port}/metrics")
        except Exception as e:
            log.warning(f"Failed to start metrics server: {e}")


# === Convenience wrappers ===

def track_route(intent: str, source: str, pipeline: str, confidence: float, latency_ms: float):
    """Track a router decision."""
    ROUTER_DECISIONS.labels(intent=intent, source=source, pipeline=pipeline).inc()
    ROUTER_CONFIDENCE.labels(intent=intent).observe(confidence)
    ROUTER_LATENCY.observe(latency_ms / 1000.0)


def track_pipeline(pipeline: str, duration_sec: float, status: str = "ok", error: Optional[str] = None):
    """Track pipeline execution."""
    PIPELINE_DURATION.labels(pipeline=pipeline, status=status).observe(duration_sec)
    if error:
        PIPELINE_ERRORS.labels(pipeline=pipeline, error_type=type(error).__name__).inc()


def track_pi_worker(model: str, active_delta: int = 1):
    """Track Pi worker spawn/lifecycle."""
    if active_delta > 0:
        PI_WORKERS_SPAWNED.labels(model=model).inc(active_delta)
    PI_WORKERS_ACTIVE.inc(active_delta)


def track_cache(pipeline: str, hit: bool):
    """Track cache hit/miss."""
    if hit:
        PI_CACHE_HITS.labels(pipeline=pipeline).inc()
    else:
        PI_CACHE_MISSES.labels(pipeline=pipeline).inc()


def track_message(channel: str, intent: str):
    """Track incoming channel message."""
    CHANNEL_MESSAGES.labels(channel=channel, intent=intent).inc()


def track_response(channel: str, status: str, mode: str = ""):
    """Track outgoing channel response.

    mode: "text" | "file" | "photo" | "sticker" | ""  (free-form, default empty)
    """
    CHANNEL_RESPONSES.labels(channel=channel, status=status, mode=mode or "").inc()


def track_fallback(reason: str, latency_sec: float, input_tokens: int = 0, output_tokens: int = 0):
    """Track hermes fallback."""
    ROUTER_FALLBACK.labels(reason=reason).inc()
    HERMES_FALLBACK_LATENCY.observe(latency_sec)
    if input_tokens:
        HERMES_FALLBACK_TOKENS.labels(direction="input").inc(input_tokens)
    if output_tokens:
        HERMES_FALLBACK_TOKENS.labels(direction="output").inc(output_tokens)


# === Context-memory convenience wrappers ===

def track_ctxmem_observations(by_kind: dict):
    """Refresh per-kind observation gauges."""
    for kind in ("user_pref", "env_fact", "decision", "pitfall", "command", "error"):
        CTXMEM_OBSERVATIONS.labels(kind=kind).set(by_kind.get(kind, 0))


def track_ctxmem_capture(source: str, n: int):
    """Track captured observations by source."""
    if n:
        CTXMEM_CAPTURE.labels(source=source).inc(n)


def track_ctxmem_inject(intent: str, mode: str, tokens: int):
    """Track an injection (mode: cached/keyword/semantic). 跨进程走 Redis."""
    _xproc_inc("ctxmem_inject_total", by=1, labels={"intent": intent, "mode": mode})
    if tokens:
        _xproc_inc("ctxmem_inject_tokens_total", by=tokens,
                   labels={"intent": intent})


def track_ctxmem_llm_summary():
    """LLM 摘要成功 +1 (跨进程)."""
    _xproc_inc("ctxmem_llm_summaries_total", by=1)


def track_ctxmem_llm_failure():
    """LLM 摘要失败轮 +1 (跨进程)."""
    _xproc_inc("ctxmem_llm_failures_total", by=1)


# === CLI ===

if __name__ == "__main__":
    import sys
    port = int(os.environ.get("METRICS_PORT", "9090"))
    addr = os.environ.get("METRICS_ADDR", "0.0.0.0")
    start_metrics_server(port, addr)
    print(f"Prometheus metrics on http://{addr}:{port}/metrics")
    print("Press Ctrl+C to stop")
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        print("Stopped")