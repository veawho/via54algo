#!/usr/bin/env python3
"""Telegram Channel Adapter for Algorithm-Driven Pipelines.

Receives Telegram messages, routes via algorithm_router, dispatches to Pi pipelines.
NO hermes-agent dependency.  Just python-telegram-bot + pi_pool.

Progress feedback model:
  - On every incoming message we send a "🔍 ..." status message and continuously
    edit it in place via sendMessage + editMessageText while the pipeline runs.
  - Pipelines (pi_pool) accept an on_progress callback that emits start /
    worker_done / worker_fail / done events. We translate them to friendly
    status lines.
  - The final pipeline output is sent as a *separate* message so the user
    always sees a clean artefact plus the timeline.
"""
import os
import sys
import json
from datetime import datetime
import asyncio
import logging
import signal
import time
from pathlib import Path

# Add our repo to path
sys.path.insert(0, "/root")

from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

import algorithm_router
# G6 — AgentLoop production wiring (lazy import; only loaded when
# AGENT_LOOP_ENABLED=1 or AGENT_LOOP_USERS is non-empty). Factory lives in
# agent_loop_factory.py and is fail-open (any error ⇒ legacy path).
try:
    import agent_loop_factory  # noqa: F401  (intentional side-effect import)
except Exception as _e:  # pragma: no cover  (defensive)
    log.warning("[g6] failed to import agent_loop_factory: %s", _e)
    agent_loop_factory = None
from pi_pool import (
    pipeline_code_review, pipeline_bulk_lint, pipeline_git_op,
    pipeline_test_run, pipeline_web_fetch,
)
from hermes_fallback import smart_route

# --- Model selection (SenseNova + MiniMax) ---
import sn_imagegen

# === 共享长文本→md文件 fallback (2026-08-02 用户要求) ===
# 超过 LONG_TEXT_THRESHOLD 字符的回复统一存为 /tmp/algorithm-replies/*.md
# 并通过 reply_document 发送, 避免超过 Telegram 单条消息上限导致截断。
from algo_long_reply import (
    LONG_TEXT_THRESHOLD as _LONG_TEXT_THRESHOLD,
    save_reply_md,
    build_caption,
)

# Last classification per user, for the /correct feedback command.
# {user_id: {"query": str, "predicted": str, "confidence": float, "ts": float}}
LAST_CLASSIFICATION: dict = {}

# === Phase 0 (2026-08-04) — 闭环跑通 ===
# 现状: feedback store 156 条 (103 correct 全是 bootstrap seeds, 真实流量 0 条)。
# 目标: 让 record_feedback 在每条成功消息上自动回流, 让 learning loop 真的在学。
# 三种自动信号:
#   (a) implicit_positive    — 高置信度成功路由 → (q, pred, pred)          [主回路]
#   (b) implicit_correction  — 用户 90s 内换 intent → (last_q, last_pred, new_pred)
#   (c) explicit_correct     — /correct <intent> 命令                       [已存在]
IMPLICIT_POS_THRESHOLD       = 0.55   # [Phase 3 V1] 0.70→0.55, 与 router CONFIDENCE_THRESHOLD 对齐, 让中段信号 (0.55-0.70) 也能回流
IMPLICIT_POS_COOLDOWN_SEC    = 60     # 同 user 60s 内最多记 1 条 (避免洪水)
IMPLICIT_CORRECTION_WINDOW   = 90     # 距上次分类 < 90s 视为延续, 才算"implicit correction"
IMPLICIT_CORRECTION_COOLDOWN = 90     # 同 user 90s 内最多触发 1 次 (防抖)
# [Phase 3 V1] test 来源 user_id 黑名单 — implicit_positive 跳过测试流量, 防污染生产模型
IMPLICIT_POS_TEST_USERIDS    = frozenset({
    "anon", "patch-test", "smoke-correct", "smoke-correct2", "dbg", "e2e",
})
# [Phase 3 V3] generic_chat intent 跳过 implicit_positive (除非极高置信)
# generic_chat 是 default fallback, conf=0.55-0.70 区间的大多数是 fallback 不是真 chat 任务
IMPLICIT_POS_GENERIC_CHAT_FLOOR = 0.85  # generic_chat 必须 >= 此值才记正例
# [Phase 3 V1] 每日触发计数 — 观测 implicit_positive 通道活跃度
_IMPLICIT_POS_DAILY_COUNT: dict = {}  # {YYYY-MM-DD: count}


def _sum_daily_counts() -> int:
    """[Phase 3 V1] 累计 implicit_positive 触发条数 (所有日期求和), 用于 /router_stats 报告。"""
    try:
        return sum(int(v) for v in _IMPLICIT_POS_DAILY_COUNT.values())
    except Exception:
        return 0
REMOTE_FEEDBACK_PULL_SEC     = 30     # 多 worker 跨进程学习 — 拉 Redis 反馈周期
# === Phase 1 — implicit_positive 信号净化 ===
# continuation intent: 对话确认/状态报告 ("已执行X"/"OK"/"继续...") 不是真意图表达,
# 强行打正例会污染 classifier。Hermes/smista 共识: continuation 走 ctxmem,不进正例桶。
IMPLICIT_POS_EXCLUDE_INTENTS = frozenset({"continuation"})
# 确认话术: 整段 query (去标点后) 命中即不记 (避免 "已执行重庆" 这种噪声正例)
IMPLICIT_POS_CONFIRM_PHRASES = frozenset({
    "ok", "好的", "收到", "确认", "明白", "了解", "是的", "对的",
    "继续", "继续吧", "好的继续", "好的接着",
    "已执行", "已重启", "已发送", "已确认", "已部署", "已修复", "已更新",
    "搞定", "完事", "完成了", "做完了", "可以了",
    "yes", "y", "yeah", "yep", "no", "n", "nope",
})
# query 字符阈值 (CJK 字符): < 4 个字基本是对话碎片, 不记正例
IMPLICIT_POS_MIN_QUERY_CHARS = 4
# Throttle maps: user_id -> last_ts (float)
_IMPLICIT_POS_LAST: dict      = {}
_IMPLICIT_CORRECTION_LAST: dict = {}

# === Phase 4 — A. Pipeline 自查报表 + D. Fallback reason 日志 ===
# 目标:
#   A. /router_stats 加 "8 pipeline × hit/fallback/error/latency" 分桶,
#      支持 1h / 24h / 7d 三档窗口 (按 Redis snapshot diff 推算)
#   D. 走 hermes_main fallback 时记录"为什么" (classify 出了什么意图,
#      分数多少, source/reasoning, 用户原句) — 让 fallback 有迹可循
#
# 实现要点:
#   - Prometheus Counter/Histogram 是 cumulative, 不天然带时间窗。
#   - 后台协程每 5 分钟从 REGISTRY 读一次 → 写 Redis sorted set
#     (score=unix_ts, value=json snapshot), 7d TTL 自动清理。
#   - /router_stats 查 1h/24h/7d 时, 取窗口内最早/最新 snapshot 做 diff。
#   - Fallback reason 走 Redis LIST (LTRIM 保留最近 100 条, 7d TTL),
#     同时本地 deque(maxlen=20) 加速读, 跨进程/重启都可见。
PIPELINE_SNAPSHOT_INTERVAL_SEC = 300  # 5 分钟一次 snapshot
PIPELINE_SNAPSHOT_RETENTION_SEC = 7 * 86400  # Redis 保留 7d
PIPELINE_SNAPSHOT_KEY = "metrics:pipeline_snapshots"  # Redis sorted set
FALLBACK_REASON_KEY = "metrics:fallback_reasons"  # Redis list
FALLBACK_REASON_MAX = 100  # Redis LTRIM 上限
_FALLBACK_RECENT: "collections.deque" = None  # 本地 ring buffer (maxlen=20)
# 模块加载时初始化 deque
try:
    from collections import deque as _deque
    _FALLBACK_RECENT = _deque(maxlen=20)
except ImportError:
    pass

def _redis_for_metrics():
    """复用 _CTXMEM_REDIS (Redis URL = localhost:6379/0) — A+D snapshot 都用它。
    与 _ctxmem_publish 共用同一连接池, 避免重复建连。"""
    global _CTXMEM_REDIS
    try:
        if _CTXMEM_REDIS is None:
            import redis as _redis
            _CTXMEM_REDIS = _redis.from_url("redis://localhost:6379/0", decode_responses=True)
            _CTXMEM_REDIS.ping()
        # 探活一次, 防止 long-lived 连接被中间件踢
        _CTXMEM_REDIS.ping()
        return _CTXMEM_REDIS
    except Exception:
        return None



# ============================================================
# A. Pipeline 自查报表 — snapshot 采集 / 读取 / diff
# ============================================================

def _pipeline_stats_snapshot_now() -> dict:
    """读 Prometheus REGISTRY 一次, 返回 8 pipeline 累计指标 dict.

    返回结构:
      {
        "ts": float (采集时间, unix_ts),
        "pipelines": {
          "<pipeline_name>": {
            "hits": int,        # router_decisions 走该 pipeline 的次数
            "fallbacks": int,   # router_fallback 走该 pipeline 的次数 (此处始终 0)
            "errors": int,      # pipeline_errors 次数
            "ok_count": int,    # pipeline_duration status=ok 计数
            "err_count": int,   # pipeline_duration status=error 计数
            "p50_latency_sec": float | None,
            "p95_latency_sec": float | None,
          },
          ...
        },
        "totals": {"hits": int, "fallbacks": int, "errors": int},
      }
    """
    try:
        from prometheus_client import REGISTRY as _REG
    except Exception:
        return {"ts": time.time(), "pipelines": {}, "totals": {"hits": 0, "fallbacks": 0, "errors": 0}, "error": "no REGISTRY"}

    out = {"ts": time.time(), "pipelines": {}, "totals": {"hits": 0, "fallbacks": 0, "errors": 0}}

    try:
        all_metrics = list(_REG.collect())
    except Exception as e:
        out["error"] = f"REGISTRY.collect failed: {e}"
        return out

    def _empty_pipe():
        return {"hits": 0, "fallbacks": 0, "errors": 0,
                "ok_count": 0, "err_count": 0, "_dur_samples": []}

    for metric in all_metrics:
        name = metric.name
        if name == "router_decisions_total":
            for sample in metric.samples:
                if sample.name != "router_decisions_total":
                    continue
                pipeline = sample.labels.get("pipeline", "?")
                p = out["pipelines"].setdefault(pipeline, _empty_pipe())
                p["hits"] += int(sample.value)
                out["totals"]["hits"] += int(sample.value)
        elif name == "router_fallback_total":
            # fallbacks 不带 pipeline 维度, 统一加到 totals
            for sample in metric.samples:
                if sample.name != "router_fallback_total":
                    continue
                out["totals"]["fallbacks"] += int(sample.value)
        elif name == "pipeline_errors_total":
            for sample in metric.samples:
                if sample.name != "pipeline_errors_total":
                    continue
                pipeline = sample.labels.get("pipeline", "?")
                p = out["pipelines"].setdefault(pipeline, _empty_pipe())
                p["errors"] += int(sample.value)
                out["totals"]["errors"] += int(sample.value)
        elif name == "pipeline_duration_seconds_count":
            for sample in metric.samples:
                pipeline = sample.labels.get("pipeline", "?")
                status = sample.labels.get("status", "?")
                p = out["pipelines"].setdefault(pipeline, _empty_pipe())
                if status == "ok":
                    p["ok_count"] += int(sample.value)
                elif status == "error":
                    p["err_count"] += int(sample.value)
        elif name == "pipeline_duration_seconds_bucket":
            for sample in metric.samples:
                pipeline = sample.labels.get("pipeline", "?")
                le = sample.labels.get("le", "+Inf")
                try:
                    bucket_upper = float("inf") if le == "+Inf" else float(le)
                except Exception:
                    continue
                p = out["pipelines"].setdefault(pipeline, _empty_pipe())
                p["_dur_samples"].append((bucket_upper, int(sample.value)))

    # 从 histogram buckets 反推近似 p50/p95 (线性插值)
    for pipeline, p in list(out["pipelines"].items()):
        buckets = sorted(p.pop("_dur_samples", []), key=lambda x: x[0])
        if not buckets:
            p["p50_latency_sec"] = None
            p["p95_latency_sec"] = None
            continue
        total = max((c for _, c in buckets), default=0)
        if total <= 0:
            p["p50_latency_sec"] = None
            p["p95_latency_sec"] = None
            continue

        def _percentile(buckets, total, pct):
            target = total * pct
            prev_le, prev_cnt = 0.0, 0
            for le, cnt in buckets:
                if cnt >= target:
                    if cnt == prev_cnt:
                        return le
                    frac = (target - prev_cnt) / (cnt - prev_cnt) if cnt > prev_cnt else 0
                    return prev_le + frac * (le - prev_le)
                prev_le, prev_cnt = le, cnt
            return buckets[-1][0] if buckets else None

        p["p50_latency_sec"] = _percentile(buckets, total, 0.50)
        p["p95_latency_sec"] = _percentile(buckets, total, 0.95)

    return out


def _save_pipeline_snapshot(snap: dict) -> bool:
    """把 snapshot 写入 Redis sorted set (score=ts, value=json). TTL 7d."""
    try:
        r = _redis_for_metrics()
        if r is None:
            return False
        member = json.dumps(snap, ensure_ascii=False, default=str)
        r.zadd(PIPELINE_SNAPSHOT_KEY, {member: snap["ts"]})
        cutoff = time.time() - PIPELINE_SNAPSHOT_RETENTION_SEC
        r.zremrangebyscore(PIPELINE_SNAPSHOT_KEY, "-inf", cutoff)
        r.expire(PIPELINE_SNAPSHOT_KEY, PIPELINE_SNAPSHOT_RETENTION_SEC + 3600)
        return True
    except Exception as e:
        log.debug("[pipeline_snapshot] save failed: %s", e)
        return False


def _load_pipeline_snapshots_in_window(window_sec: int) -> list:
    """从 Redis 读最近 window_sec 秒的所有 snapshot (按 ts 升序)."""
    try:
        r = _redis_for_metrics()
        if r is None:
            return []
        cutoff = time.time() - window_sec
        raw = r.zrangebyscore(PIPELINE_SNAPSHOT_KEY, cutoff, "+inf")
        out = []
        for m in raw:
            try:
                out.append(json.loads(m))
            except Exception:
                continue
        return out
    except Exception as e:
        log.debug("[pipeline_snapshot] load failed: %s", e)
        return []


def _aggregate_pipeline_stats(snaps, current_snap=None):
    """把一组 snapshot (按 ts 升序) 聚合成 {pipeline: {hits, fallbacks, errors, p50/p95}}.

    算法: 取每个 pipeline 的 (最早 snapshot 值, 最新 snapshot 值) 做 diff,
    这就是该窗口内的累计增量。空窗口 → 全 0.

    注意: snapshot 只采累计 Counter, 不会减, 所以最早 ≤ 最新, 直接相减。
    """
    if not snaps and not current_snap:
        return {}
    all_snaps = list(snaps)
    if current_snap:
        all_snaps.append(current_snap)
    if not all_snaps:
        return {}
    if len(all_snaps) == 1:
        return all_snaps[0].get("pipelines", {})

    first, last = all_snaps[0], all_snaps[-1]
    first_pipes = first.get("pipelines", {})
    last_pipes = last.get("pipelines", {})
    out = {}
    for pname, last_p in last_pipes.items():
        first_p = first_pipes.get(pname, {})
        out[pname] = {
            "hits": max(0, last_p.get("hits", 0) - first_p.get("hits", 0)),
            "fallbacks": max(0, last_p.get("fallbacks", 0) - first_p.get("fallbacks", 0)),
            "errors": max(0, last_p.get("errors", 0) - first_p.get("errors", 0)),
            "ok_count": max(0, last_p.get("ok_count", 0) - first_p.get("ok_count", 0)),
            "err_count": max(0, last_p.get("err_count", 0) - first_p.get("err_count", 0)),
            "p50_latency_sec": last_p.get("p50_latency_sec"),
            "p95_latency_sec": last_p.get("p95_latency_sec"),
        }
    return out


async def _pipeline_stats_snapshot_loop():
    """[Phase 4 / A] 后台协程: 每 5 分钟采一次 pipeline stats → 写 Redis.
    异常 fail-open, 不阻塞其他 loop。"""
    # 启动后立刻采一次 (避免空 5min 等待)
    try:
        snap = _pipeline_stats_snapshot_now()
        _save_pipeline_snapshot(snap)
        log.info("[pipeline_snapshot] initial snapshot saved, pipelines=%d",
                 len(snap.get("pipelines", {})))
    except Exception as e:
        log.warning("[pipeline_snapshot] initial failed: %s", e)

    while not _STOPPING:
        try:
            await asyncio.sleep(PIPELINE_SNAPSHOT_INTERVAL_SEC)
            if _STOPPING:
                break
            snap = _pipeline_stats_snapshot_now()
            ok = _save_pipeline_snapshot(snap)
            if ok:
                log.debug("[pipeline_snapshot] saved ts=%d pipelines=%d hits=%d errors=%d",
                          int(snap["ts"]), len(snap.get("pipelines", {})),
                          snap.get("totals", {}).get("hits", 0),
                          snap.get("totals", {}).get("errors", 0))
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("[pipeline_snapshot] loop error: %s", e)
            await asyncio.sleep(10)


# ============================================================
# D. Fallback reason 日志 — 记录为什么走 hermes_main
# ============================================================

def _record_fallback_reason(user_id, msg, decision, via, latency_sec):
    """Fallback 触发时调用, 捕获 classify 出来的原始意图 + 分数 + 用户原句.
    双写: 本地 deque(快读) + Redis LIST(跨进程/重启)."""
    try:
        if decision is not None and hasattr(decision, "intent"):
            cls_intent = str(getattr(decision, "intent", "?"))
            cls_conf_raw = getattr(decision, "confidence", None)
            cls_conf = float(cls_conf_raw) if cls_conf_raw is not None else None
            cls_source = str(getattr(decision, "source", "?"))
            cls_reasoning = str(getattr(decision, "reasoning", ""))[:120]
        else:
            cls_intent, cls_conf, cls_source, cls_reasoning = (
                "?", None, "no_decision", "classify() raised or returned None"
            )

        entry = {
            "ts": time.time(),
            "user_id": str(user_id)[:20],
            "msg": (msg or "")[:200],
            "classified_intent": cls_intent,
            "classified_confidence": cls_conf,
            "classified_source": cls_source,
            "classified_reasoning": cls_reasoning,
            "fallback_via": via,
            "latency_sec": round(float(latency_sec), 3),
        }
        # 1) 本地 deque
        if _FALLBACK_RECENT is not None:
            _FALLBACK_RECENT.append(entry)
        # 2) Redis LIST (跨进程/重启)
        try:
            r = _redis_for_metrics()
            if r is not None:
                r.lpush(FALLBACK_REASON_KEY, json.dumps(entry, ensure_ascii=False))
                r.ltrim(FALLBACK_REASON_KEY, 0, FALLBACK_REASON_MAX - 1)
                r.expire(FALLBACK_REASON_KEY, 7 * 86400)
        except Exception as e:
            log.debug("[fallback_reason] redis write failed: %s", e)
    except Exception as e:
        log.debug("[fallback_reason] record failed: %s", e)


def _load_fallback_recent(limit=5):
    """读最近 limit 条 fallback reason. 优先本地 deque, 不足时回退 Redis.
    返回按 ts 降序 (最新在前)."""
    out = []
    try:
        if _FALLBACK_RECENT is not None:
            out = list(_FALLBACK_RECENT)[-limit:][::-1]
        if len(out) < limit:
            try:
                r = _redis_for_metrics()
                if r is not None:
                    raw = r.lrange(FALLBACK_REASON_KEY, 0, limit * 2)
                    for m in raw:
                        try:
                            e = json.loads(m)
                            sig = (e.get("ts"), e.get("msg", "")[:50])
                            if not any(
                                (x.get("ts") == sig[0] and x.get("msg", "")[:50] == sig[1])
                                for x in out
                            ):
                                out.append(e)
                                if len(out) >= limit:
                                    break
                        except Exception:
                            continue
            except Exception:
                pass
    except Exception:
        pass
    return out[:limit]

# === 优雅关闭标记 (2026-08-02) ===
# SIGTERM 到达后置 True: 新消息不再派发 (快速失败回复), 在途 Pi 任务由
# pi_pool.terminate_all_workers() 终止, PTB stop() 数秒内完成, 不再被 SIGKILL。
_STOPPING: bool = False

# === Fix #1: 接 chat history 到 prompt (治本失忆/中断)
# 维护每用户最近 10 条 (user+assistant) 原始对话, 让 pi fallback 不再'空记忆'
# {user_id: deque([{"role": "user"|"assistant", "text": str, "ts": float}, ...])}
try:
    from collections import deque
    CHAT_HISTORY: dict = {}  # user_id -> deque(maxlen=10)
except ImportError:
    CHAT_HISTORY = {}

def _push_chat(user_id: str, role: str, text: str) -> None:
    """追记一轮对话到 chat_history (deque maxlen=10, 自动淘汰)."""
    if not text or not text.strip():
        return
    dq = CHAT_HISTORY.get(user_id)
    if dq is None:
        dq = deque(maxlen=10)
        CHAT_HISTORY[user_id] = dq
    dq.append({"role": role, "text": text[:2000], "ts": time.time()})
    # === Fix A: mark state dirty so debounce loop flushes to disk ===
    _mark_state_dirty()

def _recent_turns(user_id: str, max_n: int = 6) -> list:
    """返回最近 N 轮 (旧→新), 给 hermes_fallback 拼 prompt 用."""
    dq = CHAT_HISTORY.get(user_id)
    if not dq:
        return []
    return list(dq)[-max_n:]

MODEL_PREFS_FILE = "/root/data/model_prefs.json"
MODEL_PREFS_BACKUP_DIR = "/root/data/model_prefs_backups"

# Prefs atomic-write guard: 写入前自动备份当前文件, 写失败不破坏原文件.
# 历史备份保留 30 份, 超过按 mtime 淘汰.
_MAX_PREFS_BACKUPS = 30

# === Prefs schema (P0 加固 2026-08-02 18:13) ===
# 校验规则: 顶层是 {user_id: {"provider": str, "model": str}}
# - provider 必须在 _AVAILABLE_MODELS 的 key 里
# - model 必须在 _AVAILABLE_MODELS[provider] 里
# - 顶层 value 必须是 dict, 键只能是 provider/model
_VALID_PREF_KEYS = {"provider", "model"}


def _atomic_write_json(path: str, obj: dict) -> bool:
    """Atomically write JSON. Returns True on success.

    Strategy: write to <path>.tmp.<random> in same dir, fsync, rename(2).
    On failure: leave original file untouched, return False.
    """
    import os as _os
    import tempfile as _tempfile
    try:
        _dir = _os.path.dirname(path) or "."
        _os.makedirs(_dir, exist_ok=True)
        payload = json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True)
        fd, tmp = _tempfile.mkstemp(prefix=".prefs_", dir=_dir)
        try:
            with _os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                try:
                    _os.fsync(f.fileno())
                except OSError:
                    pass  # 某些 FS 不支持 fsync
        finally:
            pass
        _os.replace(tmp, path)  # atomic rename
        return True
    except Exception as e:
        log.warning("atomic write failed for %s: %s", path, e)
        try:
            if _os.path.exists(tmp):
                _os.unlink(tmp)
        except OSError:
            pass
        return False


def _backup_prefs_file() -> None:
    """Snapshot current prefs file to MODEL_PREFS_BACKUP_DIR before next save.

    Keeps last _MAX_PREFS_BACKUPS snapshots; evicts older ones.
    """
    import os as _os
    import glob as _glob
    try:
        if not _os.path.exists(MODEL_PREFS_FILE):
            return
        _os.makedirs(MODEL_PREFS_BACKUP_DIR, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = _os.path.join(MODEL_PREFS_BACKUP_DIR, f"prefs_{ts}.json")
        import shutil as _shutil
        _shutil.copy2(MODEL_PREFS_FILE, dst)
        # Evict oldest beyond cap
        snaps = sorted(_glob.glob(_os.path.join(MODEL_PREFS_BACKUP_DIR, "prefs_*.json")))
        while len(snaps) > _MAX_PREFS_BACKUPS:
            try:
                _os.unlink(snaps.pop(0))
            except OSError:
                break
    except Exception as e:
        log.warning("prefs backup failed: %s", e)


def _validate_user_pref(raw: dict) -> dict | None:
    """Validate one user's pref dict. Return sanitized dict or None if invalid.

    Strict rules:
      - Must be dict with exactly provider+model keys (no extras)
      - provider must exist in _AVAILABLE_MODELS
      - model must exist in _AVAILABLE_MODELS[provider]
    """
    if not isinstance(raw, dict):
        return None
    extras = set(raw.keys()) - _VALID_PREF_KEYS
    if extras:
        log.warning("prefs: unknown keys %r (skipping entry)", sorted(extras))
        return None
    provider = raw.get("provider")
    model = raw.get("model")
    if not isinstance(provider, str) or not isinstance(model, str):
        return None
    if provider not in _AVAILABLE_MODELS:
        log.warning("prefs: unknown provider %r (skipping entry)", provider)
        return None
    if model not in _AVAILABLE_MODELS[provider]:
        log.warning("prefs: model %r not in provider %r whitelist (skipping entry)", model, provider)
        return None
    return {"provider": provider, "model": model}


def _validate_prefs_blob(prefs: dict) -> dict:
    """Filter top-level prefs dict, drop invalid user entries silently with warning."""
    if not isinstance(prefs, dict):
        return {}
    out = {}
    for uid, raw in prefs.items():
        sanitized = _validate_user_pref(raw)
        if sanitized is not None:
            out[uid] = sanitized
    return out


# === Update-id dedup (restart-safe) ===
# Telegram polling will re-deliver any update whose ACK was lost when our process
# died. Without a persistent seen-set, restart produces duplicate dispatches and
# double-fan-outs into the Pi worker pool. We keep the seen-set in a small
# SQLite WAL file (synchronous inserts are fine at our dispatch rate) and
# expire entries after 7 days via a 60s background prune.
_SEEN_UPDATES_DB = "/root/data/telegram_seen_updates.db"
_SEEN_UPDATES_TTL_SEC = 7 * 86400
_SEEN_UPDATES_CON = None  # type: ignore[assignment]
# When disk init fails, the previous behaviour was to silently disable dedup
# for the rest of the run, leaving us vulnerable to duplicate dispatch after
# the next restart. We now expose a single-shot reconnect path:
#   * _is_duplicate_update() triggers an in-process reconnect (throttled to
#     once per 30s, on the slow path so we never block dispatch)
#   * _prune_seen_updates_loop() also retries once per minute while not
#     connected, so /root recovery is detected even on idle channels.
_SEEN_UPDATES_RECONNECT_COOLDOWN_S = 30.0
_seen_updates_last_reconnect_mono: float = 0.0


def _open_seen_updates_connection():
    """Open + initialise the SQLite store. Returns a live connection or None.

    Pure I/O — no logging, no sleep. Split out so both _init_seen_updates()
    and the runtime reconnect path can share it.
    """
    import sqlite3 as _sqlite3
    con = _sqlite3.connect(_SEEN_UPDATES_DB, isolation_level=None, check_same_thread=False, timeout=5.0)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    # === Fix P1 (2026-08-03): bound WAL growth proactively ===
    # Default autocheckpoint is 1000 pages (~4MB on default 4KB pages) which
    # silently accumulates WAL until idle/lazy checkpoint. Observed: WAL 16KB
    # + shm 32KB stuck across restarts. Force a tighter autocheckpoint + an
    # absolute journal_size_limit so SQLite self-truncates the WAL when it
    # grows past the cap, and let idle moments flush instead of carrying the
    # WAL forward forever.
    con.execute("PRAGMA wal_autocheckpoint=200")
    con.execute("PRAGMA journal_size_limit=8388608")  # 8 MiB cap
    con.execute(
        "CREATE TABLE IF NOT EXISTS seen_updates ("
        "  update_id INTEGER PRIMARY KEY,"
        "  ts REAL NOT NULL"
        ")"
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_seen_ts ON seen_updates(ts)")
    cutoff = time.time() - _SEEN_UPDATES_TTL_SEC
    con.execute("DELETE FROM seen_updates WHERE ts < ?", (cutoff,))
    return con


def _wait_for_proxy(max_wait_s: float = 120.0) -> bool:
    """Block until TELEGRAM_PROXY is reachable, then let PTB start polling.

    Why this exists (2026-08-03 root-cause fix):
      PTB's `Application.run_polling()` enters a "Network Retry Loop" on the
      first bootstrap connect. If the local proxy (127.0.0.1:7890, clash /
      mihomo — port comes from $TELEGRAM_PROXY, NOT this comment) is briefly unreachable — e.g. mid-restart after a config
      reload, or during clash's own retry on api.telegram.org — the loop
      exhausts its retries and the process aborts. With `Restart=always`
      that triggers another restart, and the cycle produces the 1987+
      restart count we observed.

      Waiting here (synchronously, before PTB starts polling) absorbs the
      proxy's own restart window without bouncing the bot. Worst case
      (proxy dead for >max_wait_s) we log loudly and proceed; PTB will
      still surface its own error rather than a silent hang.

    Returns True when proxy became reachable (or no proxy configured),
    False when the wait timed out (caller may still proceed).
    """
    proxy = os.environ.get("TELEGRAM_PROXY")
    if not proxy:
        return True
    try:
        import urllib.parse as _urlparse
        parsed = _urlparse.urlparse(proxy)
        host = parsed.hostname
        port = parsed.port
        if not host or not port:
            log.warning("TELEGRAM_PROXY malformed (%r); skipping pre-flight probe", proxy)
            return True
    except Exception as exc:
        log.warning("TELEGRAM_PROXY parse failed (%r): %s; skipping probe", proxy, exc)
        return True
    import socket as _socket
    deadline = time.monotonic() + max_wait_s
    attempt = 0
    while True:
        attempt += 1
        try:
            with _socket.create_connection((host, port), timeout=2.0):
                log.info("TELEGRAM_PROXY reachable: %s (attempt %d)", proxy, attempt)
                return True
        except OSError as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.error(
                    "TELEGRAM_PROXY %s unreachable after %.0fs (last err: %s); "
                    "proceeding anyway — PTB may fail to bootstrap. Check clash/mihomo.",
                    proxy, max_wait_s, exc,
                )
                return False
            sleep_s = min(2.0, max(0.2, remaining / 30.0))
            log.warning(
                "TELEGRAM_PROXY %s unreachable (attempt %d, err: %s); "
                "retry in %.1fs (%.0fs budget left)",
                proxy, attempt, exc, sleep_s, remaining,
            )
            time.sleep(sleep_s)


def _is_root_writable() -> bool:
    """Cheap writability probe for /root. Used by reconnect paths."""
    try:
        probe = os.path.join(os.path.dirname(_SEEN_UPDATES_DB), ".rw_probe")
        with open(probe, "w") as fp:
            fp.write("ok")
        os.unlink(probe)
        return True
    except OSError:
        return False


def _init_seen_updates():
    """Open / create the seen-update SQLite store. Returns the connection.

    Survives startup races:
      1. The bot sometimes starts while /root is briefly being remounted ro
         by some other process (root-rw-guard's periodic bind dance), which
         makes sqlite3 connect fail with "unable to open database file".
      2. Better to wait actively for /root to be writable (up to 30s) before
         opening sqlite, then retry sqlite itself up to 5 times for any
         remaining transient I/O errors.
      3. If 5 retries still fail, leave _SEEN_UPDATES_CON = None; the runtime
         reconnect path in _is_duplicate_update() / _prune_seen_updates_loop()
         will re-attempt to open the store once /root becomes writable again.
    """
    global _SEEN_UPDATES_CON

    # Phase 1: wait for /root to be writable. The bot may start during a
    # remount window; root-rw-guard runs every 30s but we don't want to
    # block startup for the full 30s when /root is already rw.
    rw_wait_deadline = time.time() + 30.0
    while time.time() < rw_wait_deadline:
        if _is_root_writable():
            break
        log.warning("seen-updates: /root not writable yet; waiting for root-rw-guard")
        time.sleep(1.0)
    else:
        log.warning("seen-updates: /root still ro after 30s; will retry in background")

    last_exc = None
    for attempt in range(1, 6):
        try:
            _SEEN_UPDATES_CON = _open_seen_updates_connection()
            log.info(
                "seen-updates store ready at %s (TTL=%ds, attempt=%d)",
                _SEEN_UPDATES_DB, _SEEN_UPDATES_TTL_SEC, attempt,
            )
            return
        except Exception as exc:
            last_exc = exc
            _SEEN_UPDATES_CON = None
            sleep_s = 0.5 * attempt  # 0.5, 1.0, 1.5, 2.0, 2.5
            log.warning("seen-updates init attempt %d/5 failed (%s); retrying in %.1fs", attempt, exc, sleep_s)
            time.sleep(sleep_s)
    log.warning(
        "could not init seen-updates store after 5 attempts (%s); dedup will retry in background",
        last_exc,
    )
    _SEEN_UPDATES_CON = None


def _maybe_reconnect_seen_updates(force: bool = False) -> bool:
    """Attempt to (re)open the seen-updates store if currently disconnected.

    Throttled to once per _SEEN_UPDATES_RECONNECT_COOLDOWN_S seconds unless
    ``force=True``. Cheap when called on the hot path because it does an
    O(1) writability probe first and bails out if /root is still ro.

    Returns True if a live connection is available after the call (either
    because we already had one, or because we successfully re-opened).
    """
    global _SEEN_UPDATES_CON, _seen_updates_last_reconnect_mono
    if _SEEN_UPDATES_CON is not None:
        return True
    now_mono = time.monotonic()
    if not force and (now_mono - _seen_updates_last_reconnect_mono) < _SEEN_UPDATES_RECONNECT_COOLDOWN_S:
        return False
    _seen_updates_last_reconnect_mono = now_mono
    if not _is_root_writable():
        return False
    try:
        _SEEN_UPDATES_CON = _open_seen_updates_connection()
        log.info("seen-updates store reconnected after transient outage")
        return True
    except Exception as exc:
        log.warning("seen-updates reconnect failed (%s); will retry later", exc)
        _SEEN_UPDATES_CON = None
        return False

def _is_duplicate_update(update_id: int) -> bool:
    """Return True if this update_id was already seen.

    Side-effect: marks the id as seen. With INSERT OR IGNORE on a UNIQUE column,
    a duplicate yields Cursor.rowcount==0; a fresh insert yields rowcount==1.

    If the store is currently disconnected, attempt a throttled reconnect
    first. If the reconnect still fails we treat the update as new — losing
    one update is preferable to a silent dedup outage lasting the whole run.
    """
    global _SEEN_UPDATES_CON
    if update_id is None:
        return False
    if _SEEN_UPDATES_CON is None:
        _maybe_reconnect_seen_updates()
    if _SEEN_UPDATES_CON is None:
        return False
    try:
        cur = _SEEN_UPDATES_CON.execute(
            "INSERT OR IGNORE INTO seen_updates(update_id, ts) VALUES (?, ?)",
            (int(update_id), time.time()),
        )
        return cur.rowcount == 0
    except Exception as exc:
        log.warning("seen-updates check failed (%s); treating as new", exc)
        # Force a reconnect on the next call; the connection is probably dead.
        try:
            _SEEN_UPDATES_CON.close()
        except Exception:
            pass
        _SEEN_UPDATES_CON = None
        return False

async def _prune_seen_updates_loop():
    """Background task: expire seen-updates older than TTL.

    Also opportunistically retries the SQLite connection if it dropped —
    the prune tick is a natural 60s cadence for the reconnect probe so we
    don't need a second timer.
    """
    _checkpoint_counter = 0  # P1: every 10th prune tick → active TRUNCATE checkpoint
    while True:
        try:
            await asyncio.sleep(60.0)
        except asyncio.CancelledError:
            break
        try:
            if _SEEN_UPDATES_CON is None:
                # Connection dropped (init failure or runtime error). Probe
                # /root again — if it's writable now, reopen the store. If
                # the reconnect probe itself is throttled (≤30s), this is
                # still cheap (one open() syscall).
                _maybe_reconnect_seen_updates(force=False)
                continue
            cutoff = time.time() - _SEEN_UPDATES_TTL_SEC
            _SEEN_UPDATES_CON.execute("DELETE FROM seen_updates WHERE ts < ?", (cutoff,))
            # === Fix P1: explicitly checkpoint WAL back to main DB every 10 minutes ===
            # Autocheckpoint runs at 200 pages but only on connection-level
            # activity and only as PASSIVE; an explicit TRUNCATE here
            # reclaims disk and keeps `ls -la telegram_seen_updates.db-wal`
            # from creeping past the 8 MiB cap on idle channels.
            _checkpoint_counter += 1
            if _checkpoint_counter >= 10:
                _checkpoint_counter = 0
                try:
                    _SEEN_UPDATES_CON.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception:
                    pass
        except Exception:
            pass


# === Fix P0 (2026-08-03): in-process memory leak early detector ===
# 目的: 在 RSS 涨到触发 OOM-killer 之前, 提前 30-60 分钟预警 (timeline log + Telegram 告警).
# 历史动机: 13:28:59 启动, 28 分钟时 RSS 已 2.84G; peak 历史 5.6G.
# 如果 24h 内存泄漏 (每小时 +0.13G), 在 24h 内会撞 6G 高水位. 早期信号价值高.
#
# 设计:
#   - 每 5 分钟采样 /proc/self/status:VmRSS (单位 kB)
#   - 维护 12 样本窗口 (~1 小时数据)
#   - 三级预警:
#       * WARNING  (VmRSS > 4G 或 1h 趋势 +0.5G/小时):
#                log.warning + 触发一次性 Telegram 通知 (不刷屏, 只在阈值跨越时发一次)
#       * CRITICAL (VmRSS > 5G 或 1h 趋势 +1G/小时):
#                log.critical + Telegram 通知 + 建议人工 systemctl restart
#       * EMERGENCY (VmRSS > 6G = MemoryHigh):
#                log.error + Telegram 通知 (process 可能下一秒被 OOM-kill, 通知是最后机会)
#
#   - Telegram 通知走同一个 bot (process 没死还能 send_message, EMERGENCY 时因为自身即将被杀,
#     通知可能失败, 但 WARNING/CRITICAL 时一定成功).
async def _mem_leak_watch_loop():
    """Background task: monitor process RSS every 5 min, warn on leak trend.

    Notifications are level-crossing (rising edge only) — no alert spam.
    """
    samples: list[tuple[float, int]] = []  # (timestamp_mono, rss_kb)
    next_warning_at = 0.0    # throttled send boundaries
    next_critical_at = 0.0
    next_emergency_at = 0.0

    def _rss_kb() -> int | None:
        try:
            with open("/proc/self/status", "r") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1])
        except Exception:
            return None
        return None

    async def _notify(level: str, rss_mb: float, growth_mb_per_hr: float):
        """Notify admin via this bot's own send_message. Best effort."""
        try:
            admin_ids = [int(x) for x in os.environ.get("TELEGRAM_ALLOWED_USERS", "").split(",") if x.strip().isdigit()]
            if not admin_ids:
                return
            text = (
                f"⚠️ mem_leak_watch [{level}] rss={rss_mb:.0f}MB "
                f"trend={growth_mb_per_hr:+.1f}MB/h\n"
                f"thresholds: warn>4G/crit>5G/emerg>6G\n"
                f"action: {'consider manual restart now (OOM imminent)' if level=='CRITICAL' else 'monitor — will escalate'}"
            )
            from telegram import Bot
            bot = Bot(token=os.environ["TELEGRAM_BOT_TOKEN"])
            await bot.send_message(chat_id=admin_ids[0], text=text)
        except Exception as exc:
            log.warning("mem_watch notify failed: %s", exc)

    while True:
        try:
            await asyncio.sleep(300.0)  # 5 min cadence
        except asyncio.CancelledError:
            break
        try:
            rss = _rss_kb()
            if rss is None:
                continue
            now = time.monotonic()
            samples.append((now, rss))
            cutoff = now - 3600.0  # 1h window
            samples = [(t, r) for (t, r) in samples if t >= cutoff]
            growth_mb_hr = 0.0
            if len(samples) >= 2:
                oldest_t, oldest_r = samples[0]
                newest_t, newest_r = samples[-1]
                dt_hr = (newest_t - oldest_t) / 3600.0
                if dt_hr > 0.05:  # need >=3 min span
                    growth_mb_hr = (newest_r - oldest_r) / 1024.0 / dt_hr
            rss_mb = rss / 1024.0

            # baseline samples: just record and log quietly
            if len(samples) < 3:
                log.info("mem_watch baseline: rss=%.0fMB samples=%d", rss_mb, len(samples))
                continue

            # EMERGENCY (above MemoryHigh=6G; system may OOM-kill any moment)
            if rss_mb > 6 * 1024 and now > next_emergency_at:
                log.error("mem_watch EMERGENCY: rss=%.0fMB trend=%+.1fMB/h", rss_mb, growth_mb_hr)
                await _notify("EMERGENCY", rss_mb, growth_mb_hr)
                next_emergency_at = now + 1800.0  # re-arm in 30 min

            # CRITICAL (fast leak or >5G)
            elif (rss_mb > 5 * 1024 or growth_mb_hr > 1024) and now > next_critical_at:
                log.critical("mem_watch CRITICAL: rss=%.0fMB trend=%+.1fMB/h", rss_mb, growth_mb_hr)
                await _notify("CRITICAL", rss_mb, growth_mb_hr)
                next_critical_at = now + 3600.0  # re-arm in 1h

            # WARNING (mild leak or >4G)
            elif (rss_mb > 4 * 1024 or growth_mb_hr > 512) and now > next_warning_at:
                log.warning("mem_watch WARNING: rss=%.0fMB trend=%+.1fMB/h", rss_mb, growth_mb_hr)
                await _notify("WARNING", rss_mb, growth_mb_hr)
                next_warning_at = now + 7200.0  # re-arm in 2h

            # healthy: log every ~30 min for trend visibility
            elif int(now) % 1800 < 300:
                log.info("mem_watch OK: rss=%.0fMB trend=%+.1fMB/h samples=%d", rss_mb, growth_mb_hr, len(samples))
        except asyncio.CancelledError:
            break
        except Exception as exc:
            log.warning("mem_watch error: %s", exc)


# === Fix A: 重启后自动接续指令上下文 (chat history + last classification) ===
# 问题: CHAT_HISTORY 与 LAST_CLASSIFICATION 仅存于内存, 进程重启即清零,
# 多步骤指令 ("先做 X 然后 Y") 在重启后用户必须从头重发。
# 修法: atomic write 到 /root/data/telegram_state.json (tmp + os.replace),
# 启动时 _load_state() 灌回, 每次变更后 _save_state() 持久化 (2s 节流)。
# 重启/SIGTERM 兜底: _save_state 在优雅关闭与 stop 信号处理里都触发。
_STATE_FILE = "/root/data/telegram_state.json"
_STATE_SAVE_THROTTLE_S = 2.0  # 连续变更合并写盘节流
_STATE_SAVE_DEBOUNCE_S = 0.5  # 短间隔 debounce (合并 0.5s 内的变更)
_state_dirty: bool = False
_state_last_save_mono: float = 0.0
_state_last_change_mono: float = 0.0


def _state_snapshot() -> dict:
    """Return a JSON-safe snapshot of the in-memory state we want to persist.

    Notes:
      - CHAT_HISTORY values are deque[dict]; convert via list() + iso ts.
      - LAST_CLASSIFICATION dict has float 'ts' and 'confidence' → already JSON-safe.
    """
    chat_out = {}
    for uid, dq in CHAT_HISTORY.items():
        chat_out[str(uid)] = [
            {"role": it["role"], "text": it["text"], "ts": float(it["ts"])}
            for it in dq
        ]
    lc_out = {}
    for uid, info in LAST_CLASSIFICATION.items():
        lc_out[str(uid)] = {
            "query": info.get("query", ""),
            "predicted": info.get("predicted", ""),
            "confidence": float(info.get("confidence", 0.0)),
            "ts": float(info.get("ts", 0.0)),
        }
    return {
        "schema_version": 1,
        "saved_at": time.time(),
        "chat_history": chat_out,
        "last_classification": lc_out,
    }


def _atomic_write_state(payload: dict) -> None:
    """Atomic JSON write: tmp file + os.replace. Mirrors learnable_router._atomic_write_json.

    Avoids partial writes that would otherwise wipe the entire state file
    if the process is SIGKILLed in the middle of a write().
    """
    import os as _os
    import tempfile as _tempfile
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp: str | None = None
    try:
        Path(_STATE_FILE).parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = _tempfile.mkstemp(prefix="telegram_state.", dir=str(Path(_STATE_FILE).parent))
        with _os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            try:
                _os.fsync(f.fileno())
            except OSError:
                pass
        _os.replace(tmp, _STATE_FILE)
    except BaseException:
        if tmp is not None:
            try:
                _os.unlink(tmp)
            except OSError:
                pass
        raise


def _save_state(force: bool = False) -> None:
    """Persist CHAT_HISTORY + LAST_CLASSIFICATION to disk (throttled).

    - force=True: write immediately (used at shutdown / SIGTERM).
    - throttle: skip if we just wrote within _STATE_SAVE_THROTTLE_S.
    - dirty-flag: only write if state actually changed since last save.
    - fails are logged via cooldown (5min) to avoid log-spam on read-only FS.
    """
    global _state_dirty, _state_last_save_mono
    now = time.monotonic()
    if not force:
        if not _state_dirty:
            return
        if now - _state_last_save_mono < _STATE_SAVE_THROTTLE_S:
            # too soon — wait for the debounced writer to flush
            return
    try:
        _atomic_write_state(_state_snapshot())
        _state_dirty = False
        _state_last_save_mono = now
        if force:
            log.info("telegram_state saved (forced, chat_users=%d)", len(CHAT_HISTORY))
    except OSError as exc:
        # Cooldown-aware log to avoid spam on read-only FS or quota-full
        cooldown_key = "_state_write_cooldown_until"
        cooldown_until = globals().get(cooldown_key, 0.0)
        if now < cooldown_until:
            log.debug(f"telegram_state write suppressed (cooldown): {exc}")
            return
        log.warning(f"telegram_state write failed ({exc}); in-memory state retained")
        globals()[cooldown_key] = now + 300.0


def _mark_state_dirty() -> None:
    """Mark state as changed; coalesce flushes via a debounce task."""
    global _state_dirty, _state_last_change_mono
    _state_dirty = True
    _state_last_change_mono = time.monotonic()


async def _state_debounce_loop():
    """Background task: after a quiet period, flush dirty state to disk.

    Goal: bursts of chat pushes don't trigger N writes; one write per
    conversation turn suffices. Runs forever, cancelled in _shutdown_state.
    """
    while True:
        try:
            await asyncio.sleep(_STATE_SAVE_DEBOUNCE_S)
        except asyncio.CancelledError:
            break
        try:
            if _state_dirty and (time.monotonic() - _state_last_change_mono) >= _STATE_SAVE_DEBOUNCE_S:
                _save_state(force=False)
        except Exception:
            pass


def _load_state() -> None:
    """Read telegram_state.json at startup; populate CHAT_HISTORY + LAST_CLASSIFICATION.

    Fails are logged but never block startup — in-memory state remains empty
    (which is the pre-fix behavior, just without persistence).
    """
    global _state_dirty
    try:
        with open(_STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        log.info("telegram_state: no prior state file (cold start)")
        return
    except Exception as exc:
        log.warning("telegram_state load failed (%s); starting fresh", exc)
        return
    try:
        from collections import deque as _deque
        chat_in = data.get("chat_history") or {}
        loaded_users = 0
        for uid, items in chat_in.items():
            if not isinstance(items, list):
                continue
            dq = _deque(maxlen=10)
            for it in items[-10:]:
                if not isinstance(it, dict):
                    continue
                dq.append({
                    "role": str(it.get("role", "user")),
                    "text": str(it.get("text", ""))[:2000],
                    "ts": float(it.get("ts", time.time())),
                })
            if dq:
                CHAT_HISTORY[str(uid)] = dq
                loaded_users += 1
        lc_in = data.get("last_classification") or {}
        for uid, info in lc_in.items():
            if not isinstance(info, dict):
                continue
            LAST_CLASSIFICATION[str(uid)] = {
                "query": str(info.get("query", "")),
                "predicted": str(info.get("predicted", "")),
                "confidence": float(info.get("confidence", 0.0)),
                "ts": float(info.get("ts", time.time())),
            }
        log.info(
            "telegram_state loaded: chat_users=%d, last_classifications=%d",
            loaded_users, len(LAST_CLASSIFICATION),
        )
        _state_dirty = False  # we just loaded, no need to immediately rewrite
    except Exception as exc:
        log.warning("telegram_state parse failed (%s); starting fresh", exc)


# === Fix B: 重启后自动接续未完成任务 (in-flight task tracking) ===
# 问题: 长 Pi 任务 (60-300s) 被 SIGKILL / OOM / 崩溃 中断时, 用户的 query 永久丢失,
# 必须重发整段指令。修法: 启动时持久化在途任务到 /root/data/pending_tasks.json,
# 完成/失败时摘除; 进程崩溃 (status='running' 残留) 时, 启动后扫描 → 自动重派或通知用户。
_PENDING_TASKS_FILE = "/root/data/pending_tasks.json"
_PENDING_TASKS_TTL_S = 24 * 3600  # orphaned 任务超过 24h 自动过期


def _pending_tasks_snapshot() -> dict:
    """Return current in-flight tasks map (task_id -> task dict).

    Exports both 'running' (still in-flight) and 'interrupted' (notified on
    startup, awaiting /resume) — completed/failed entries are dropped on the
    fly so the file stays small.
    """
    out = {}
    for tid, t in list(_INFLIGHT_TASKS.items()):
        if t.get("status") in ("running", "interrupted"):
            out[str(tid)] = t
    return {"schema_version": 1, "saved_at": time.time(), "tasks": out}


def _atomic_write_pending_tasks(payload: dict) -> None:
    """Atomic JSON write for the pending-tasks file (same pattern as state)."""
    import os as _os
    import tempfile as _tempfile
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp: str | None = None
    try:
        Path(_PENDING_TASKS_FILE).parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = _tempfile.mkstemp(prefix="pending_tasks.", dir=str(Path(_PENDING_TASKS_FILE).parent))
        with _os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            try:
                _os.fsync(f.fileno())
            except OSError:
                pass
        _os.replace(tmp, _PENDING_TASKS_FILE)
    except BaseException:
        if tmp is not None:
            try:
                _os.unlink(tmp)
            except OSError:
                pass
        raise


def _save_pending_tasks() -> None:
    """Persist in-flight task map. Best-effort, fail-open."""
    try:
        _atomic_write_pending_tasks(_pending_tasks_snapshot())
    except OSError as exc:
        log.debug(f"pending_tasks write failed: {exc}")


def _load_pending_tasks() -> list:
    """Read pending_tasks.json and return list of orphaned tasks.

    'Orphaned' = status='running' with started_ts within _PENDING_TASKS_TTL_S.
    Older entries are treated as dead and dropped.
    """
    try:
        with open(_PENDING_TASKS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as exc:
        log.warning("pending_tasks load failed (%s); ignoring", exc)
        return []
    tasks_in = (data or {}).get("tasks") or {}
    if not isinstance(tasks_in, dict):
        return []
    now = time.time()
    orphaned = []
    for tid, t in tasks_in.items():
        if not isinstance(t, dict):
            continue
        if t.get("status") != "running":
            continue
        started = float(t.get("started_ts", 0.0))
        if started <= 0 or (now - started) > _PENDING_TASKS_TTL_S:
            continue
        orphaned.append(t)
    return orphaned


def _register_inflight(task_id: str, chat_id: int, user_id: str, intent: str,
                      query: str, reply_to: int | None) -> None:
    """Track that a task is now running. Persist immediately so SIGKILL is covered."""
    _INFLIGHT_TASKS[task_id] = {
        "task_id": task_id,
        "chat_id": int(chat_id),
        "user_id": str(user_id),
        "intent": str(intent),
        "query": str(query)[:4000],
        "reply_to": int(reply_to) if reply_to else None,
        "status": "running",
        "started_ts": time.time(),
    }
    _save_pending_tasks()


def _finish_inflight(task_id: str, status: str) -> None:
    """Mark task done/failed; remove from in-flight map and persist."""
    if task_id in _INFLIGHT_TASKS:
        _INFLIGHT_TASKS.pop(task_id, None)
    try:
        _save_pending_tasks()
    except Exception:
        pass
    log.info("inflight task %s → %s", task_id, status)


def _remove_orphan(task_id: str) -> None:
    """Surgically remove one entry from the persisted pending-tasks file.

    Used by /resume after re-dispatching an orphaned task, so the same task
    isn't resumed twice on the next /resume call.
    """
    try:
        with open(_PENDING_TASKS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return
    except Exception as exc:
        log.debug("orphan remove load failed: %s", exc)
        return
    if not isinstance(data, dict):
        return
    tasks = data.get("tasks") or {}
    if task_id not in tasks:
        return
    tasks.pop(task_id, None)
    data["tasks"] = tasks
    try:
        _atomic_write_pending_tasks(data)
    except Exception as exc:
        log.debug("orphan remove write failed: %s", exc)


def _load_resumable_tasks(chat_id: int | None = None) -> list:
    """Load orphans that /resume can re-dispatch.

    Includes both 'running' (just-orphaned, never notified) and 'interrupted'
    (notified on previous startup, awaiting /resume). Filters by chat_id and
    TTL so we never surface stale entries.
    """
    try:
        with open(_PENDING_TASKS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    except Exception as exc:
        log.debug("resumable load failed: %s", exc)
        return []
    tasks_in = (data or {}).get("tasks") or {}
    if not isinstance(tasks_in, dict):
        return []
    now = time.time()
    out: list = []
    for tid, t in tasks_in.items():
        if not isinstance(t, dict):
            continue
        if t.get("status") not in ("running", "interrupted"):
            continue
        started = float(t.get("started_ts", 0.0))
        if started <= 0 or (now - started) > _PENDING_TASKS_TTL_S:
            continue
        if chat_id is not None and int(t.get("chat_id", 0)) != int(chat_id):
            continue
        out.append(t)
    return out


# In-memory map of currently-running tasks. Populated by _register_inflight().
_INFLIGHT_TASKS: dict = {}


# --- Context-memory engine live capture (best-effort, fail-open) ---
# 入站消息/出站结果 → ctxmem:inbound (实时观测直采)
# 用户 /correct → ctxmem:correct (检索权重热更新)
_CTXMEM_REDIS: object = None

def _ctxmem_publish(channel: str, payload: dict) -> None:
    """Publish event to the context-memory engine via Redis. Any failure → no-op."""
    global _CTXMEM_REDIS
    try:
        if _CTXMEM_REDIS is None:
            import redis as _redis
            _CTXMEM_REDIS = _redis.from_url("redis://localhost:6379/0", decode_responses=True)
            _CTXMEM_REDIS.ping()
        _CTXMEM_REDIS.publish(channel, json.dumps(payload, ensure_ascii=False))
    except Exception:
        pass

# alias -> (provider, model)
# 2026-08-01 18:52 全量配置: 从各 provider /v1/models 实拉模型清单,
# 补齐 MiniMax 全部 8 个 + SenseNova 全部 4 个。
MODEL_ALIASES = {
    "sn-flash": ("sensenova", "sensenova-6.7-flash-lite"),
    "sn-u1": ("sensenova", "sensenova-u1-fast"),
    "sn-ds": ("sensenova", "deepseek-v4-flash"),
    "sn-glm": ("sensenova", "glm-5.2"),
    "mm3": ("minimax-cn", "MiniMax-M3"),
    "mm2.7": ("minimax-cn", "MiniMax-M2.7"),
    "mm-fast": ("minimax-cn", "MiniMax-M2.7-highspeed"),
    "mm2.5": ("minimax-cn", "MiniMax-M2.5"),
    "mm2.5-fast": ("minimax-cn", "MiniMax-M2.5-highspeed"),
    "mm2.1": ("minimax-cn", "MiniMax-M2.1"),
    "mm2.1-fast": ("minimax-cn", "MiniMax-M2.1-highspeed"),
    "mm2": ("minimax-cn", "MiniMax-M2"),
    "ds": ("deepseek", "deepseek-v4-flash"),
}
DEFAULT_MODEL = "MiniMax-M3"
DEFAULT_PROVIDER = "minimax-cn"

# 对话 LLM 统一降级链(2026-08-01):main minimax-cn/MiniMax-M3 →
# fallback1 sensenova/deepseek-v4-flash → fallback2 deepseek(官方)/deepseek-v4-flash。
# 顺序敏感:_resolve_model_spec 按此遍历,裸 "deepseek-v4-flash" 解析到 sensenova(fb1 优先)。
# 全量模型清单(2026-08-01 18:52 实拉验证):
#   minimax-cn /v1/models → M3, M2.7, M2.7-highspeed, M2.5, M2.5-highspeed,
#                            M2.1, M2.1-highspeed, M2  (8 个)
#   sensenova /v1/models  → sensenova-6.7-flash-lite, deepseek-v4-flash,
#                            glm-5.2, sensenova-u1-fast  (4 个)
_AVAILABLE_MODELS = {
    "minimax-cn": [
        "MiniMax-M3", "MiniMax-M2.7", "MiniMax-M2.7-highspeed",
        "MiniMax-M2.5", "MiniMax-M2.5-highspeed",
        "MiniMax-M2.1", "MiniMax-M2.1-highspeed", "MiniMax-M2",
    ],
    "sensenova": ["sensenova-6.7-flash-lite", "sensenova-u1-fast", "deepseek-v4-flash", "glm-5.2"],
    "deepseek": ["deepseek-v4-flash", "deepseek-v4-pro"],
}

_IMG_SIZES = {
    "1:1": "2048x2048", "16:9": "2752x1536", "9:16": "1536x2752",
    "3:2": "2496x1664", "2:3": "1664x2496", "3:4": "2368x1760",
    "4:3": "1760x2368", "4:5": "2272x1824", "5:4": "1824x2272",
    "21:9": "3072x1376", "9:21": "1344x3136",
}


def _load_model_prefs():
    """Load prefs with schema validation. Invalid entries are dropped, not fatal."""
    try:
        with open(MODEL_PREFS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        log.warning("prefs load failed, returning empty: %s", e)
        return {}
    return _validate_prefs_blob(raw)


def _save_model_prefs(prefs):
    """Save prefs atomically with auto-backup.

    Order: backup current → validate new → atomic write → on failure rollback.
    """
    sanitized = _validate_prefs_blob(prefs)
    if not sanitized and prefs:
        log.warning("save_model_prefs: all entries invalid, refusing to wipe prefs file")
        return
    _backup_prefs_file()
    if not _atomic_write_json(MODEL_PREFS_FILE, sanitized):
        log.error("save_model_prefs: atomic write failed, prefs NOT updated")


def _resolve_model_spec(spec):
    """Return (provider, model) for an alias / provider/model / bare model id."""
    s = spec.strip().lower()
    if s in MODEL_ALIASES:
        return MODEL_ALIASES[s]
    if "/" in s:
        p, m = s.split("/", 1)
        return p.strip(), m.strip()
    for provider, models in _AVAILABLE_MODELS.items():
        if s in [x.lower() for x in models]:
            return provider, models[[x.lower() for x in models].index(s)]
    return None

# Prometheus metrics (optional; safe if module missing in older deploys)
try:
    import metrics
    METRICS_ENABLED = True
except Exception:
    metrics = None
    METRICS_ENABLED = False


def _build_log_handlers():
    """Build logging handlers: stderr always + optional log file.

    Set TELEGRAM_LOG_FILE=/var/log/algorithm-bot/telegram.log to capture
    progress events (helpful when verifying the user actually sees them).
    """
    import logging as _logging
    handlers = [_logging.StreamHandler()]
    log_file = os.environ.get("TELEGRAM_LOG_FILE")
    if log_file:
        try:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            handlers.append(_logging.FileHandler(log_file))
        except Exception as e:
            print(f"warn: cannot open log file {log_file}: {e}", file=sys.stderr)
    return handlers


logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s [%(name)s] %(message)s',
    handlers=_build_log_handlers(),
)
log = logging.getLogger("telegram-adapter")

# Throttle: don't edit the status message more than once every N ms; Telegram
# rate-limits message edits and very chatty edits can get dropped (429).
_EDIT_MIN_INTERVAL_S = 1.0

# Telegram chat-action (typing) status lasts ~5s and is cleared when the bot
# sends any message. Long-running Pi tasks (thinking models can take 60-300s)
# therefore need a periodic keepalive so the user sees the bot is alive.
_TYPING_KEEPALIVE_S = 4.0
# Heartbeat: even with no pipeline events, refresh the status message every N s
# with an elapsed-time line so the message keeps changing (visible liveness).
_HEARTBEAT_S = 10.0


def _allowed_user_ids():
    """Return the configured Telegram allowlist as string IDs."""
    raw = os.environ.get("TELEGRAM_ALLOWED_USERS", "")
    return {item.strip() for item in raw.replace(";", ",").split(",") if item.strip()}


async def _authorize(update: Update) -> bool:
    """Reject Telegram users not explicitly present in TELEGRAM_ALLOWED_USERS."""
    allowed = _allowed_user_ids()
    user_id = str(update.effective_user.id) if update.effective_user else ""
    if not allowed or user_id not in allowed:
        log.warning("Rejected unauthorized Telegram user_id=%s", user_id or "unknown")
        if update.effective_message:
            await update.effective_message.reply_text("⛔ Unauthorized")
        return False
    return True


class ProgressReporter:
    """Edits a single Telegram status message as a pipeline runs.

    Callbacks from pi_pool happen on worker threads; we marshal them onto the
    asyncio loop via loop.call_soon_threadsafe so that bot.edit_message_text
    is always awaited from the right thread.

    Throttle model (fixed):
      - A scheduled edit carries a `target_body` captured at schedule time.
      - When that edit actually fires, it edits with the *current* rendered
        body (not the stale target_body), so a push() that landed in between
        is reflected. push() no longer silently drops new lines while a
        deferred edit is pending.
    """

    def __init__(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int,
                 thread_id: int = None, reply_to: int = None) -> None:
        self.context = context
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.reply_to = reply_to
        self.message_id: int | None = None
        self.lines: list[str] = []
        self.last_edit_ts: float = 0.0
        self.last_body: str = ""
        self._edit_pending: bool = False
        self._pending_handle: asyncio.TimerHandle | None = None
        self._tasks: list[asyncio.Task] = []
        self._started_mono: float = 0.0
        self._finished: bool = False

    async def start(self) -> None:
        body = "🔍 Routing…"
        self.lines = [body]
        self.last_body = body
        sent = await self.context.bot.send_message(
            chat_id=self.chat_id,
            text=body,
            reply_to_message_id=self.reply_to,
            message_thread_id=self.thread_id,
        )
        self.message_id = sent.message_id
        self._started_mono = time.monotonic()
        # Typing keepalive: re-arm the "typing" chat action every 4s so the
        # indicator never decays during a long task. Cancelled on finish/fail.
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._typing_keepalive()),
            loop.create_task(self._heartbeat()),
        ]
        log.info("progress.start chat=%s msg=%s", self.chat_id, self.message_id)

    async def _typing_keepalive(self) -> None:
        """Re-send the typing chat action until the reporter finishes."""
        try:
            while not self._finished:
                try:
                    await self.context.bot.send_chat_action(
                        chat_id=self.chat_id, action="typing"
                    )
                except Exception as e:
                    log.debug("typing keepalive failed: %s", e)
                await asyncio.sleep(_TYPING_KEEPALIVE_S)
        except asyncio.CancelledError:
            pass

    async def _heartbeat(self) -> None:
        """Periodically append an elapsed-time line so the status message
        visibly changes even when the pipeline is silent (e.g. a thinking
        model). The heartbeat line is replaced in place, not accumulated."""
        try:
            while not self._finished:
                await asyncio.sleep(_HEARTBEAT_S)
                if self._finished:
                    break
                elapsed = time.monotonic() - self._started_mono
                # Replace any previous heartbeat line so the message stays tidy.
                self.lines = [ln for ln in self.lines if not ln.startswith("⏳ 已运行")]
                self.lines.append(f"⏳ 已运行 {elapsed:.0f}s · 执行中…")
                self._schedule_edit()
        except asyncio.CancelledError:
            pass

    def _cancel_tasks(self) -> None:
        self._finished = True
        for task in self._tasks:
            if not task.done():
                task.cancel()
        self._tasks = []

    def push(self, line: str) -> None:
        """Append a line; schedule a (debounced) edit with the latest body."""
        self.lines.append(line)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.call_soon_threadsafe(self._schedule_edit)

    def _schedule_edit(self) -> None:
        """On the event loop: edit now if throttle window passed, else re-arm.

        Crucially, we re-render `self.lines` at *fire* time, so any push() that
        landed between schedule and fire is reflected in the next edit.
        """
        if self._edit_pending:
            return
        now = time.monotonic()
        elapsed = now - self.last_edit_ts
        if elapsed >= _EDIT_MIN_INTERVAL_S:
            asyncio.ensure_future(self._do_edit(self._render()))
            return
        delay = _EDIT_MIN_INTERVAL_S - elapsed
        self._edit_pending = True

        def _fire() -> None:
            self._edit_pending = False
            self._pending_handle = None
            asyncio.ensure_future(self._do_edit(self._render()))

        # === Fix #1: 保存真正的 TimerHandle, 不是 loop (finish/fail 才能正确 .cancel())
        # Bug 复现: 原代码 `self._pending_handle = loop = asyncio.get_running_loop()`
        # 然后 `loop.call_later(delay, _fire)` ── 真正的 handle 被丢弃,
        # _pending_handle 类型是 loop, finish()/fail() 里 cancel() 会抛
        # AttributeError: '_UnixSelectorEventLoop' object has no attribute 'cancel',
        # 再被裸 except pass 吞掉, 导致 debounce 后的 edit 永远 fire 不了 (race)。
        loop = asyncio.get_running_loop()
        self._pending_handle = loop.call_later(delay, _fire)

    async def _do_edit(self, body: str) -> None:
        if not self.message_id:
            return
        if body == self.last_body:
            return
        try:
            await self.context.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=self.message_id,
                text=body,
            )
            self.last_body = body
            self.last_edit_ts = time.monotonic()
            log.debug("progress.edit chat=%s bytes=%d", self.chat_id, len(body))
        except Exception as e:  # "message is not modified" etc.
            if "not modified" not in str(e).lower():
                log.warning("edit_message_text failed: %s", e)

    def _render(self) -> str:
        # Cap to last 18 lines so we don't overflow the 4096-char limit
        tail = self.lines[-18:]
        return "\n".join(tail)

    async def finish(self, final_line: str) -> None:
        self._cancel_tasks()
        # Drop the heartbeat line so the final message is clean.
        self.lines = [ln for ln in self.lines if not ln.startswith("⏳ 已运行")]
        self.lines.append(final_line)
        # Cancel any pending deferred edit so we don't double-fire
        if self._pending_handle is not None:
            try:
                self._pending_handle.cancel()
            except Exception:
                pass
            self._pending_handle = None
            self._edit_pending = False
        # Final edit, ignore throttle
        await self._do_edit(self._render())
        log.info("progress.finish chat=%s total_lines=%d", self.chat_id, len(self.lines))

    async def fail(self, err: str) -> None:
        self._cancel_tasks()
        self.lines = [ln for ln in self.lines if not ln.startswith("⏳ 已运行")]
        self.lines.append(f"❌ {err}")
        if self._pending_handle is not None:
            try:
                self._pending_handle.cancel()
            except Exception:
                pass
            self._pending_handle = None
            self._edit_pending = False
        await self._do_edit(self._render())
        log.warning("progress.fail chat=%s err=%s", self.chat_id, err[:120])


def _make_on_progress(reporter: ProgressReporter, intent: str):
    """Build a thread-safe on_progress callback for the given intent."""
    def cb(event: str, info: dict) -> None:
        if event == "start":
            if "prompt_preview" in info:
                # Single Pi worker (fallback path)
                preview = info.get("prompt_preview", "")
                to = info.get("timeout", 0)
                reporter.push(f"⚙️ Pi worker starting · timeout {to}s")
                if preview:
                    reporter.push(f"  💬 _{preview}_")
            else:
                total = info.get("total", "?")
                nw = info.get("n_workers", "?")
                cache = info.get("cache", False)
                cache_tag = " · cache" if cache else ""
                reporter.push(f"⚙️ Running `{intent}` — {total} tasks, {nw} workers{cache_tag}")
        elif event == "heartbeat":
            elapsed = info.get("elapsed", 0.0)
            events = info.get("events", 0)
            bytes_n = info.get("bytes", 0)
            reporter.push(f"  ⏳ {elapsed:.1f}s · {events} events · {bytes_n} chars")
        elif event == "delta":
            # Stream small deltas; throttle by length so we don't spam edits
            elapsed = info.get("elapsed", 0.0)
            total_text = info.get("total_text", 0)
            if total_text % 40 < len(info.get("delta", "")) or total_text < 60:
                reporter.push(f"  ✍️ {elapsed:.1f}s · {total_text} chars")
        elif event == "retry":
            attempt = info.get("attempt", "?")
            total = info.get("max_attempts", "?")
            err = (info.get("error") or "temporary provider/network failure")[:80]
            reporter.push(f"  🔄 Retrying Pi worker {attempt}/{total} · {err}")
        elif event == "worker_done":
            total = info.get("total", "?")
            done = info.get("completed", "?")
            label = info.get("label")
            elapsed = info.get("elapsed", 0.0)
            tag = f" `{label}`" if label else ""
            reporter.push(f"  ✅ {done}/{total}{tag}  _{elapsed:.1f}s_")
        elif event == "worker_fail":
            total = info.get("total", "?")
            done = info.get("completed", "?")
            label = info.get("label")
            err = (info.get("error") or "")[:80]
            tag = f" `{label}`" if label else ""
            reporter.push(f"  ⚠️ {done}/{total}{tag}  {err}")
        elif event == "done":
            if "ok" in info and "events" in info and "completed" not in info:
                # Single Pi worker done
                elapsed = info.get("elapsed", 0.0)
                events = info.get("events", 0)
                ok = info.get("ok", False)
                mark = "✅" if ok else "⚠️"
                reporter.push(f"  {mark} Pi worker done · {elapsed:.1f}s · {events} events")
            else:
                done = info.get("completed", "?")
                total = info.get("total", "?")
                elapsed = info.get("elapsed", 0.0)
                reporter.push(f"  🏁 Workers finished: {done}/{total} in {elapsed:.1f}s")
    return cb


# === Pipeline dispatcher ===

PIPELINE_DISPATCH = {
    "code_review_fanout": lambda msg, ctx, on_progress: pipeline_code_review(
        files=extract_files(msg),
        cwd=ctx.get("cwd", "/root"),
        on_progress=on_progress,
    ),
    "claude_security_review": lambda msg, ctx, on_progress: _claude_security_review(msg, ctx),
    "bulk_lint_fanout": lambda msg, ctx, on_progress: pipeline_bulk_lint(
        cwd=ctx.get("cwd", "/root"),
        on_progress=on_progress,
    ),
    "git_op": lambda msg, ctx, on_progress: pipeline_git_op(
        msg, cwd=ctx.get("cwd", "/root"), on_progress=on_progress,
    ),
    "test_run": lambda msg, ctx, on_progress: pipeline_test_run(
        cwd=ctx.get("cwd", "/root"), on_progress=on_progress,
    ),
    "web_fetch": lambda msg, ctx, on_progress: pipeline_web_fetch(
        extract_url(msg), cwd=ctx.get("cwd", "/root"), on_progress=on_progress,
    ),
    "doc_translate_fanout": lambda msg, ctx, on_progress: _pi_prompt_handler(
        f"Translate the requested document(s) exactly as instructed. Request: {msg}", ctx
    ),
    "multi_file_edit": lambda msg, ctx, on_progress: _pi_prompt_handler(
        f"Perform the requested multi-file edit in the current working directory. Request: {msg}", ctx
    ),
    "image_gen": lambda msg, ctx, on_progress: _pipeline_image_gen(msg, ctx, on_progress),
    "cron_report": lambda msg, ctx, on_progress: f"Cron: {msg}",
    "log_analyze": lambda msg, ctx, on_progress: _pipeline_log_analyze(msg, ctx, on_progress),
    "db_query": lambda msg, ctx, on_progress: _pipeline_db_query(msg, ctx, on_progress),
    "service_health": lambda msg, ctx, on_progress: _pipeline_service_health(msg, ctx, on_progress),
    "code_search": lambda msg, ctx, on_progress: _pipeline_code_search(msg, ctx, on_progress),
    "hermes_main": lambda msg, ctx, on_progress: _hermes_main_handler(msg, ctx),
    "continuation": lambda msg, ctx, on_progress: _hermes_main_handler(msg, ctx),   # === Fix #3: 延续上一轮用同一 handler, chat_history 已拼到 prompt head
    "pi_prompt": lambda msg, ctx, on_progress: _pi_prompt_handler(msg, ctx),
}



# === Long-text file fallback: 已迁移到 algo_long_reply.py ===
# 旧版本 _send_as_md_file 函数被替换, 改在调用处直接 await send_long_reply(...)


async def _send_long_reply(
    result_text: str,
    update: Update,
    elapsed: float,
    threshold: int = _LONG_TEXT_THRESHOLD,
) -> bool:
    """Save reply to /tmp/algorithm-replies/*.md and send via reply_document.

    Returns True on successful file delivery, False if we fell back to text.
    Caller can use the bool to track metrics (file vs text path).
    """
    if len(result_text) <= threshold:
        await update.message.reply_text(result_text)
        return False

    user_id = str(update.effective_user.id) if update.effective_user else "unknown"
    try:
        fpath, fname = save_reply_md(result_text, user_id=user_id)
    except Exception as e:
        log.warning("cannot write md file: %s; falling back to text", e)
        await update.message.reply_text(
            result_text[:3990] + "\n\n... (truncated, file-write failed)"
        )
        return False

    caption = build_caption(fname, elapsed, len(result_text), threshold=threshold)
    try:
        with open(fpath, "rb") as fh:
            await update.message.reply_document(
                document=fh,
                filename=fname,
                caption=caption,
            )
        log.info(
            "long-reply → file: %s (%d chars, %.1fs, user=%s)",
            fname, len(result_text), elapsed, user_id,
        )
        return True
    except Exception as e:
        log.warning("sendDocument failed: %s; falling back to text", e)
        try:
            await update.message.reply_text(
                result_text[:3990] + "\n\n... (truncated, sendDocument failed)"
            )
        except Exception:
            pass
        return False


def _pipeline_image_gen(msg, ctx, on_progress=None):
    """Real image generation via SenseNova u1-fast (replaces prompt-only placeholder)."""
    prompt = msg
    size = sn_imagegen.DEFAULT_SIZE
    if msg.startswith("/img"):
        prompt = msg[4:].strip()
    parts = prompt.rsplit(" ", 1)
    if len(parts) == 2 and parts[1].startswith("size="):
        spec = parts[1][5:].lower()
        size = _IMG_SIZES.get(spec, spec if "x" in spec else None)
        if size is None:
            raise RuntimeError(f"unknown size spec {spec!r}; try size=16:9 or size=2048x2048")
        prompt = parts[0]
    if not prompt:
        raise RuntimeError("empty image prompt — usage: /img <描述> [size=16:9]")
    # === P1-B 加固 (2026-08-02): image_gen 冷却 gate.
    # SenseNova 图片接口和文本接口共享同一个 API key, 文本侧 cooldown 时图片也必然 429.
    # 在调用前检查 provider_health, 避免无效 request 加重 provider 负担 + 避免连续失败
    # 拉高 image_gen 失败率. 用户显式指定 provider (ctx['provider']) 不会被 gate.
    try:
        import provider_health as _ph
        _provider = (ctx or {}).get("provider") or "sensenova"
        if _provider == "sensenova" and _ph.is_provider_cooling_down("sensenova"):
            _rem = _ph.cooldown_remaining_sec("sensenova")
            raise RuntimeError(
                f"sensenova 图片生成冷却中 (还剩 {_rem}s), 请稍后重试. "
                f"历史图像请求出现连续 429, 已自动避让."
            )
    except RuntimeError:
        raise
    except Exception as _e:
        # provider_health 不可用 → fail-open, 继续调
        pass
    try:
        r = sn_imagegen.generate_image(prompt, size, "/root/data/img")
    except sn_imagegen.ImageGenError as e:
        # === 同步记账到 provider_health (与 hermes_fallback 对齐, 2026-08-02) ===
        try:
            import provider_health as _ph
            _err = str(e)
            if "429" in _err or "rate" in _err.lower() or "capacity" in _err.lower():
                _triggered = _ph.record_failure("sensenova", _err)
                if _triggered:
                    log.warning("provider_health: sensenova entered cool-down (image gen path)")
        except Exception:
            pass
        raise RuntimeError(str(e))
    # 成功 → 清除 sensenova 失败计数
    try:
        import provider_health as _ph
        _ph.record_success("sensenova")
    except Exception:
        pass
    return "IMG:" + r["path"]

def _claude_security_review(msg, ctx):
    """Placeholder: would use Claude Code CLI for security review."""
    from workers import ClaudeCodeWorker
    worker = ClaudeCodeWorker()
    if not worker.is_available():
        return "⚠️ Claude Code not installed. Install: npm i -g @anthropic-ai/claude-code"
    return worker.run(msg, cwd=ctx.get("cwd", "/root")).text


def _hermes_main_handler(msg, ctx):
    """Compatibility route: standalone B mode uses Pi, never Hermes gateway."""
    from hermes_fallback import fallback_to_pi
    result = fallback_to_pi(msg, ctx)
    if result.get("status") != "ok":
        raise RuntimeError(result.get("error", "Pi fallback failed"))
    return result.get("result", "")


def _pi_prompt_handler(msg, ctx):
    """Direct Pi prompt (slash command)."""
    from pi_pool import run_pi_rpc
    # strip /pi prefix
    prompt = msg[3:].strip() if msg.startswith("/pi") else msg
    # Use the same long-timeout default as hermes_fallback so multi-file
    # edits / architectural rewrites don't get cut off at 120s.
    result = run_pi_rpc(
        prompt, cwd=ctx.get("cwd", "/root"),
        model=ctx.get("model") or DEFAULT_MODEL,
        provider=ctx.get("provider") or DEFAULT_PROVIDER,
        user_id=str(ctx.get("user_id") or "").strip() or None,
    )
    if result.error:
        # Annotate the error so the user sees how far the worker got
        # before it gave up. result.elapsed / events_count are set by
        # run_pi_rpc even when it returns an error.
        raise RuntimeError(
            f"Pi worker failed: {result.error} "
            f"(elapsed={result.elapsed:.1f}s events={result.events_count})"
        )
    if not result.text.strip():
        raise RuntimeError(
            f"Pi worker returned an empty response "
            f"(elapsed={result.elapsed:.1f}s events={result.events_count})"
        )
    return result.text


# === v2 expansion: 4 new pipeline handlers (8-pipeline target) ===

def _pipeline_log_analyze(msg, ctx, on_progress=None):
    """Log analyze: grep relevant lines + LLM summary.
    Auto-detects .log/.out/.json files in message or falls back to recent
    journal entries. Read-only — does not modify log files."""
    import re as _re
    import subprocess as _sp
    # === [Phase 4 / C-2] Path whitelist — 防绝对路径遍历 / 敏感系统文件
    # 漏洞: 原实现对绝对路径无校验, /etc/passwd.log /root/.ssh/id_rsa 之类
    # 都会被 isfile 检查通过 → 直接 readlines → 信息泄露面。
    # 现: 路径必须落在 LOG_PATH_ALLOWLIST 内, 否则走 journalctl fallback。
    LOG_PATH_ALLOWLIST = (
        "/root/.hermes/logs/", "/var/log/",
        "/tmp/", "/root/",
    )
    LOG_PATH_DENYLIST = (
        "/root/.ssh/", "/root/.gnupg/", "/etc/shadow",
        "/etc/passwd", "/proc/", "/sys/",
    )
    # Detect path
    file_match = _re.search(r'([/\w.-]+\.(?:log|out|json))', msg)
    path = ""
    if file_match:
        candidate = file_match.group(1)
        if not candidate.startswith('/'):
            candidate = f"/root/.hermes/logs/{candidate}"
        # 白名单 + 黑名单双重校验
        in_allow = any(candidate.startswith(p) for p in LOG_PATH_ALLOWLIST)
        in_deny = any(d in candidate for d in LOG_PATH_DENYLIST)
        if in_allow and not in_deny:
            path = candidate
        # else: path 留空 → 走 journalctl fallback (graceful)
    lines = []
    if path and __import__('os').path.isfile(path):
        try:
            with open(path, 'r', errors='replace') as fh:
                all_lines = fh.readlines()[-200:]
            relevant = [
                l.rstrip() for l in all_lines
                if _re.search(r'error|fail|warn|exception|traceback|panic|429|500|503', l, _re.I)
            ]
            lines.append(f"== {path} (last 200, relevant {len(relevant)}) ==")
            lines.extend(relevant[:80])
        except Exception as e:
            lines.append(f"read-fail: {e}")
    else:
        # Fall back to recent journal
        try:
            out = _sp.run(
                ['journalctl', '--since', '15 minutes ago', '--no-pager', '-n', '40'],
                capture_output=True, text=True, timeout=8,
            )
            tail = [l for l in out.stdout.splitlines()
                    if _re.search(r'error|fail|warn|exception|traceback|panic|429|500|503', l, _re.I)]
            lines.append("== journalctl last 15min (error/warn only) ==")
            lines.extend(tail[:60])
        except Exception as e:
            lines.append(f"journal-fail: {e}")
    return "\n".join(lines) if lines else "no log file detected and no recent journal errors"


def _pipeline_db_query(msg, ctx, on_progress=None):
    """Read-only sqlite query against hermes databases.
    Rejects any write SQL (INSERT/UPDATE/DELETE/DROP/ALTER/REPLACE/CREATE/TRUNCATE/ATTACH).
    Auto-detects DB name in message (state/kanban/verification_evidence.db)."""
    import re as _re
    import subprocess as _sp
    db_match = _re.search(r'(state|kanban|verification_evidence)\.db', msg)
    db = db_match.group(0) if db_match else 'state.db'
    sql_match = _re.search(r'(SELECT\s+[^;]+)', msg, _re.I)
    sql = sql_match.group(1).strip() if sql_match else 'SELECT name FROM sqlite_master WHERE type="table" LIMIT 50'
    # === [Phase 4 / C] Safety: reject write SQL — BEFORE falling back to default SELECT.
    # Bug fix: 原代码只在 SELECT 提取后的 sql 上检测, INSERT/UPDATE/DELETE 无 SELECT
    # 时会被默认 SELECT * 替换, 安全门被绕过。现两项都查: 原始 msg + 提取后 sql。
    DESTRUCTIVE_KW = r'\b(INSERT|UPDATE|DELETE|DROP|ALTER|REPLACE|CREATE|TRUNCATE|ATTACH|VACUUM|REINDEX)\b'
    if _re.search(DESTRUCTIVE_KW, msg, _re.I) or _re.search(DESTRUCTIVE_KW, sql, _re.I):
        return "⛔ BLOCKED: read-only mode rejects write SQL (refused: INSERT/UPDATE/DELETE/DROP/ALTER/REPLACE/CREATE/TRUNCATE/ATTACH/VACUUM/REINDEX)"
    try:
        out = _sp.run(
            ['sqlite3', '-header', '-column', f'/root/.hermes/{db}', sql],
            capture_output=True, text=True, timeout=10,
        )
        body = out.stdout.strip() or "(empty result)"
        if out.stderr:
            body += f"\n[stderr] {out.stderr.strip()[:200]}"
        return f"DB: {db}\nSQL: {sql}\n\n{body[:3500]}"
    except _sp.TimeoutExpired:
        return f"⏱ sqlite3 timeout (10s) — query too expensive. DB: {db}, SQL: {sql}"
    except Exception as e:
        return f"❌ sqlite3 error: {e}"


def _pipeline_service_health(msg, ctx, on_progress=None):
    """Systemd service status check (read-only diagnostic).
    Lists running services + targeted status for any service mentioned in the message."""
    import re as _re
    import subprocess as _sp
    out_lines = []
    # Targeted services
    svc_match = _re.search(r'([a-z][a-z0-9_-]*\.service)', msg)
    if svc_match:
        # === SAFETY: never target our own host service
        target = svc_match.group(1)
        if target in ('algorithm-telegram-bot.service',):
            out_lines.append(f"⚠️  refused to probe host service: {target}")
            out_lines.append("   (per safety constraint — read-only diagnostics only on external services)")
        else:
            try:
                r = _sp.run(
                    ['systemctl', 'status', target, '--no-pager', '-n', '5'],
                    capture_output=True, text=True, timeout=8,
                )
                out_lines.append(f"=== {target} ===\n{r.stdout[:1500]}")
            except Exception as e:
                out_lines.append(f"status-fail {target}: {e}")
    # Broad scan
    try:
        r = _sp.run(
            ['systemctl', 'list-units', '--type=service', '--state=running',
             '--no-pager', '--no-legend'],
            capture_output=True, text=True, timeout=8,
        )
        running = [l.split()[0] for l in r.stdout.splitlines() if l.strip()]
        out_lines.append(f"\n=== {len(running)} running services ===")
        out_lines.extend(running[:30])
    except Exception as e:
        out_lines.append(f"list-fail: {e}")
    return "\n".join(out_lines) if out_lines else "no service info"


def _pipeline_code_search(msg, ctx, on_progress=None):
    """ripgrep-based code search over /root/.
    Extracts the most likely identifier from the message and rg's it.

    [Phase 4 / C] Hardened 2026-08-04:
      - sensitive_path_blacklist: rg --glob 排除 .ssh/.env/secrets/auth.json,
        防止 code_search 被用作凭证探测面。
      - 结果数限制仍是 max-count=30 + 截 50 行 (防 dump)。"""
    import re as _re
    import subprocess as _sp
    # Strip slash-command prefix and stop words
    q = _re.sub(r'^(/search\s+|find\s+|search\s+|grep\s+|rg\s+|ripgrep\s+)', '', msg, flags=_re.I)
    q = _re.sub(r'\b(find|search|grep|look|where|code|the|for|this|that|with|from|into|using|please|show|all|files|file|lines|line|function|class|method|def)\b', '', q, flags=_re.I)
    # Find first plausible identifier (3+ chars, alphanumeric+underscore)
    id_match = _re.search(r'\b([a-zA-Z_][a-zA-Z0-9_]{2,})\b', q)
    pattern = id_match.group(1) if id_match else ''
    if not pattern:
        return "❌ no clear identifier to search for. Try: /search <SymbolName>"
    # === [Phase 4 / C] Sensitive path blacklist ===
    # rg --glob '!PATH' 把这些目录排除, 不让用户在 /root 下凭 pattern 抽到凭证。
    # 黑名单: 用户家目录下的 .ssh / .env / .gnupg / .hermes/auth.*,以及 /etc/shadow。
    SENSITIVE_GLOBS = [
        '!.ssh/**', '!.env', '!.envrc', '!.gnupg/**',
        '!.aws/**', '!.kube/**',
        '!.hermes/auth.json', '!.hermes/auth.lock',
        '!secrets/**', '!*.pem', '!*.key', '!*.p12',
        '!id_rsa', '!id_ed25519',
        '!/etc/shadow', '!/etc/sudoers',
    ]
    try:
        cmd = [
            'rg', '-n', '--max-count', '30', '--no-heading',
            '--glob', SENSITIVE_GLOBS[0],
        ]
        for g in SENSITIVE_GLOBS[1:]:
            cmd.extend(['--glob', g])
        cmd.extend([pattern, '/root'])
        r = _sp.run(cmd, capture_output=True, text=True, timeout=15)
        hits = r.stdout.splitlines()[:50]
        if not hits:
            return f"🔍 no matches for `{pattern}` in /root (try broader pattern)"
        return f"🔍 `{pattern}` → {len(hits)} hits (敏感路径已 mask):\n" + "\n".join(hits)
    except _sp.TimeoutExpired:
        return f"⏱ ripgrep timeout (15s) — pattern `{pattern}` too broad"
    except FileNotFoundError:
        return "❌ ripgrep not installed (apt install ripgrep)"
    except Exception as e:
        return f"❌ rg error: {e}"


def extract_files(message: str):
    """Extract file references from a message without escaping the requested cwd."""
    import re
    return re.findall(r'(?<![\w/])((?:[\w.-]+/)*[\w.-]+\.(?:py|js|ts|go|rs|java|cpp|c|h|md))\b', message)


def extract_url(message: str):
    """Extract URL from message."""
    import re
    urls = re.findall(r'https?://\S+', message)
    return urls[0] if urls else ""


# === Phase 0 — 闭环跑通辅助函数 ===

def _is_trivial_implicit_query(query: str, intent: str) -> bool:
    """[Phase 1] 信号净化: 判断 query 是否为真意图表达 (vs 对话碎片/确认话术)。

    4 道闸门, 任一命中即返回 True (调用方应跳过 implicit_positive 记录):
      (1) intent 在 EXCLUDE 名单 (continuation 这种对话延续)
      (2) query 去标点后命中 CONFIRM_PHRASES (整段是 "已执行"/"OK" 等)
      (3) query 去标点 + 小写后 字符数 < IMPLICIT_POS_MIN_QUERY_CHARS
      (4) query 去标点后看起来像单字回应 ("嗯"/"啊"/"行")
    """
    q = (query or "").strip()
    if not q:
        return True
    # (1) 排除 continuation 这类对话延续 intent
    if intent in IMPLICIT_POS_EXCLUDE_INTENTS:
        return True
    # 去掉常见标点 + 空白, 转小写做匹配
    import re as _re
    q_clean = _re.sub(r"[\s\u3000\u3002\uff01\uff0c\uff1f\uff1b\uff1a\u201c\u201d\u2018\u2019\.\!\?\,\;\:\'\"\u3001\u300a\u300b]+", "", q).lower()
    if not q_clean:
        return True
    # (2) 整段是确认话术
    if q_clean in IMPLICIT_POS_CONFIRM_PHRASES:
        return True
    # (3) 字符数过短 (CJK 阈值 4)
    if len(q_clean) < IMPLICIT_POS_MIN_QUERY_CHARS:
        return True
    # (4) 单字回应 ("嗯"/"啊"/"行"/"哦")
    if len(q_clean) == 1 and q_clean not in {"?", "？", "!", "！"}:
        return True
    return False


def _record_implicit_positive(user_id: str, query: str, intent: str, confidence: float) -> None:
    """[Phase 0/a + Phase 1 净化 + Phase 3 V1/V3] 高置信度成功路由 → (q, pred, pred) 自动回流。

    调用条件 (caller 必须先判断):
      - confidence >= IMPLICIT_POS_THRESHOLD
      - 距上次同 user 记录 > IMPLICIT_POS_COOLDOWN_SEC
      - [Phase 1] query 不是对话碎片/确认话术 (见 _is_trivial_implicit_query)
      - [Phase 1] intent 不在 EXCLUDE 名单 (continuation 等)
      - [Phase 3 V1] user_id 不在测试黑名单 (防测试污染生产模型)
      - [Phase 3 V3] generic_chat 必须 >= IMPLICIT_POS_GENERIC_CHAT_FLOOR 才记
        (防 fallback 黑洞噪声淹没明确任务信号)

    Fail-open: 任何异常只记 warning, 不让反馈链污染消息主路径。
    """
    now = time.time()
    last = _IMPLICIT_POS_LAST.get(user_id, 0.0)
    if now - last < IMPLICIT_POS_COOLDOWN_SEC:
        return
    # [Phase 1] 信号净化: 先过 4 道闸门
    if _is_trivial_implicit_query(query, intent):
        log.debug("[implicit_positive] skipped (trivial signal): user=%s intent=%s q='%s'",
                  user_id, intent, query[:40])
        return
    # [Phase 3 V1] 测试流量黑名单 — anon/smoke-*/dbg/e2e/patch-test 不污染生产模型
    if user_id in IMPLICIT_POS_TEST_USERIDS:
        log.debug("[implicit_positive] skipped (test user): user=%s intent=%s", user_id, intent)
        return
    # [Phase 3 V3] generic_chat (default fallback) 需要更高置信才进正例
    # conf=0.55-0.70 区间大多数是 fallback 黑洞, 不是真 chat 任务
    if intent == "generic_chat" and confidence < IMPLICIT_POS_GENERIC_CHAT_FLOOR:
        log.debug("[implicit_positive] skipped (generic_chat below floor %.2f): user=%s conf=%.2f",
                  IMPLICIT_POS_GENERIC_CHAT_FLOOR, user_id, confidence)
        return
    _IMPLICIT_POS_LAST[user_id] = now
    # [Phase 3 V1] 每日触发计数 — 观测通道活跃度, /router_stats 会读这个 dict
    _day = time.strftime("%Y-%m-%d")
    _IMPLICIT_POS_DAILY_COUNT[_day] = _IMPLICIT_POS_DAILY_COUNT.get(_day, 0) + 1
    try:
        result = algorithm_router.record_feedback(
            query=query,
            predicted=intent,
            correct=intent,            # 正例: 预测 == 正确
            user_id=user_id,
            channel="telegram",
            confidence=confidence,
            # [Phase 1] 显式标记 source, 便于统计分桶
            source="implicit_positive",
        )
        log.info(
            "[implicit_positive] user=%s intent=%s conf=%.2f online_updated=%s",
            user_id, intent, confidence, result.get("online", {}).get("updated"),
        )
    except Exception as e:
        log.warning("[implicit_positive] record_feedback failed: %s", e)


def _detect_and_record_implicit_correction(user_id: str, new_intent: str) -> None:
    """[Phase 0/b] 用户在 IMPLICIT_CORRECTION_WINDOW 内换 intent → 隐式纠正信号。

    例: 用户 30s 前发 "review src/auth.py" → 路由到 code_review;
        现在发 "actually run the tests" → 路由到 test_run;
        推断: 用户在隐式纠正 — 上一条其实应该是 test_run (或新增 test_run 正例)。
    """
    now = time.time()
    last_ts = _IMPLICIT_CORRECTION_LAST.get(user_id, 0.0)
    if now - last_ts < IMPLICIT_CORRECTION_COOLDOWN:
        return
    last = LAST_CLASSIFICATION.get(user_id)
    if not last:
        return
    if (now - float(last.get("ts", 0))) > IMPLICIT_CORRECTION_WINDOW:
        return
    predicted = str(last.get("predicted", ""))
    if predicted == new_intent:
        return  # 没换 intent, 不算隐式纠正
    query = str(last.get("query", "")).strip()
    if not query:
        return
    _IMPLICIT_CORRECTION_LAST[user_id] = now
    try:
        result = algorithm_router.record_feedback(
            query=query,
            predicted=predicted,
            correct=new_intent,        # 隐式纠正信号
            user_id=user_id,
            channel="telegram",
            confidence=float(last.get("confidence", 0.0)),
            # [Phase 1] source 分桶: implicit_correction 独立, 便于统计
            source="implicit_correction",
        )
        log.info(
            "[implicit_correction] user=%s last='%s' pred=%s → correct=%s online_updated=%s",
            user_id, query[:60], predicted, new_intent,
            result.get("online", {}).get("updated"),
        )
    except Exception as e:
        log.warning("[implicit_correction] record_feedback failed: %s", e)


def format_router_stats_for_telegram(stats: dict) -> str:
    """Format algorithm_router.get_router_stats() into a Telegram-readable block.

    5 sections: (1) feedback store health, (2) ML model status, (3) intent distribution,
                (4) Phase 1 signal source breakdown + 真实准确率,
                (5) [Phase 2 U3] Confusion Matrix,
                (6) [Phase 3 V1/V2] implicit_positive 通道 + real-user KPI,
                (7) [Phase 3 V2] real-user confusion (去测试噪声)
    Truncated to ~3500 chars (Telegram 4096 limit, leave headroom for headers).
    """
    if not stats.get("learn_router_loaded"):
        return (
            "📊 *Algorithm Router Stats*\n\n"
            "⚠️ LearnableRouter 未加载 (LEARNABLE_ROUTER=off 或启动失败)\n\n"
            f"已配置 intents: `{', '.join(stats.get('intents_configured', []))}`"
        )

    fb = stats.get("feedback", {})
    total = fb.get("total", 0)
    accuracy = fb.get("accuracy", 0.0)
    accuracy_user_only = fb.get("accuracy_user_only", 0.0)
    n_user_only = fb.get("n_user_only", 0)
    by_intent = fb.get("by_intent", {})
    by_source = fb.get("by_source", {})
    # [Phase 3 V2] 真实生产用户 KPI
    accuracy_real_user = fb.get("accuracy_real_user", 0.0)
    n_real_user = fb.get("n_real_user", 0)

    out = []
    out.append("📊 *Algorithm Router Stats* — Phase 1 净化+加速, Phase 2 confusion + time-trigger\n")

    # 1. feedback store health
    out.append("━━━━━━━━━━━━━━━━━━━━")
    out.append(f"1️⃣ *Feedback Store* (`{stats.get('learnable_enabled') and 'enabled' or 'disabled'}`)")
    out.append(f"   • 总样本: *{total}*")
    out.append(f"   • 预测正确: {fb.get('correct', 0)}")
    out.append(f"   • 预测纠正: {fb.get('corrected', 0)}")
    out.append(f"   • 历史准确率: `{accuracy:.1%}`  (含 seed)")
    out.append(f"   • 真实准确率: `{accuracy_user_only:.1%}`  (n={n_user_only}, 剔 seed/history_rule)")
    # [Phase 3 V2] 真实生产用户准确率 — 再剔测试 user_id
    if n_real_user > 0:
        out.append(f"   • 🎯 生产用户准确率: `{accuracy_real_user:.1%}`  (n={n_real_user}, 再剔 smoke/dbg/e2e/anon)")
    else:
        out.append(f"   • 🎯 生产用户准确率: `—`  (暂无真实用户 /correct)")
    if total < 30:
        out.append("   ⚠️ 样本 < 30, ML 仍处冷启动, 走规则路由")
    elif total < 100:
        out.append("   🌱 样本 30-100, ML 开始学习")
    else:
        out.append("   🌳 样本 > 100, ML 已进入工作区")

    # 2. ML model status
    out.append("")
    out.append("━━━━━━━━━━━━━━━━━━━━")
    out.append("2️⃣ *ML Models*")
    out.append(f"   • Online (SGD + partial_fit):  {'✅ loaded' if stats.get('online_loaded') else '❌ not loaded'}")
    out.append(f"   • Offline (MLP 256→64):         {'✅ loaded' if stats.get('offline_loaded') else '❌ not loaded'}")
    out.append(f"   • Embedding: `{stats.get('embedding_model', '?')}` ({stats.get('embedding_dim', '?')}d)")
    out.append(f"   • Confidence threshold: `{stats.get('confidence_threshold', '?')}`")
    out.append(f"   • Min training examples: `{stats.get('min_training_examples', '?')}`")
    out.append(f"   • Seen remote keys (跨进程): `{stats.get('seen_remote_keys', 0)}`")

    # 3. intent distribution (top-8)
    out.append("")
    out.append("━━━━━━━━━━━━━━━━━━━━")
    out.append("3️⃣ *Distribution by Intent*")
    if by_intent:
        items = sorted(by_intent.items(), key=lambda kv: -kv[1])[:8]
        max_count = max(c for _, c in items) or 1
        for intent, count in items:
            bar_len = int(round(10 * count / max_count))
            bar = "█" * bar_len + "░" * (10 - bar_len)
            out.append(f"   `{intent:18s}` {bar} {count}")
    else:
        out.append("   (no data yet)")

    # 4. [Phase 1] signal source breakdown — 看 implicit 净化有没有生效
    out.append("")
    out.append("━━━━━━━━━━━━━━━━━━━━")
    out.append("4️⃣ *Signal Source Breakdown* (Phase 1 + Phase 3 V1)")
    if by_source:
        items = sorted(by_source.items(), key=lambda kv: -kv[1])
        for src, cnt in items:
            marker = "🌱" if src in ("seed", "history_rule") else "🔴"
            out.append(f"   {marker} `{src:22s}` {cnt}")
        out.append("")
        out.append("   🌱 = bootstrap (不计入真实准确率)")
        out.append("   🔴 = 真实信号 (user + implicit + correction)")
    else:
        out.append("   (no source data yet)")

    # 5. [Phase 2 U3] Confusion Matrix — 看 ML 把哪些 intent 误判成了什么 (含测试流量)
    confusion_top = fb.get("confusion_top", [])
    n_conf_pairs = fb.get("confusion_total_pairs", 0)
    out.append("")
    out.append("━━━━━━━━━━━━━━━━━━━━")
    out.append("5️⃣ *Confusion Matrix* (Phase 2 — ML 错判拓扑, 全量含测试)")
    if confusion_top:
        out.append(f"   误分类组合数: *{n_conf_pairs}*  (含测试流量)")
        out.append(f"   Top 误判路径 (predicted → correct → count):")
        for item in confusion_top:
            pred = item.get("predicted", "?")
            corr = item.get("correct", "?")
            cnt = item.get("count", 0)
            out.append(f"   🔴 `{pred}` → `{corr}`  ×{cnt}")
        out.append("")
        out.append("   💡 例如 ML 把 `generic_chat` 都判成了 `code_review` →")
        out.append("      说明 `code_review` embedding 中心被闲聊 query 拉偏")
    else:
        out.append("   ✅ 暂无误分类记录")

    # 6. [Phase 3 V1] implicit_positive 通道活跃度
    out.append("")
    out.append("━━━━━━━━━━━━━━━━━━━━")
    out.append("6️⃣ *implicit_positive 通道* (Phase 3 V1 — 生产自监督信号)")
    _today = time.strftime("%Y-%m-%d")
    _today_count = _IMPLICIT_POS_DAILY_COUNT.get(_today, 0)
    out.append(f"   • 阈值: `{IMPLICIT_POS_THRESHOLD}`  (中段信号 0.55-0.70 也会回流)")
    out.append(f"   • generic_chat floor: `{IMPLICIT_POS_GENERIC_CHAT_FLOOR}`  (防 fallback 噪声)")
    out.append(f"   • cooldown: `{IMPLICIT_POS_COOLDOWN_SEC}s`")
    out.append(f"   • 测试 user_id 黑名单: `{len(IMPLICIT_POS_TEST_USERIDS)}` 个 (防污染生产模型)")
    out.append(f"   • 今日触发: *{_today_count}* 条  (累计 {_sum_daily_counts()} 条)")
    if _today_count == 0:
        out.append("   ⚠️ 今日 0 触发 — 检查 query 长度/cooldown/阈值")
    else:
        out.append("   ✅ 通道活跃 — 模型正在被真实流量喂食")

    # 7. [Phase 3 V2] Real-user confusion (剔测试噪声后的纯净混淆矩阵)
    confusion_real_top = fb.get("confusion_real_top", [])
    n_conf_real = fb.get("confusion_real_total_pairs", 0)
    out.append("")
    out.append("━━━━━━━━━━━━━━━━━━━━")
    out.append("7️⃣ *Real-user Confusion* (Phase 3 V2 — 剔 smoke/dbg/e2e/anon)")
    if n_real_user == 0:
        out.append("   (暂无真实生产用户 /correct 数据)")
    elif confusion_real_top:
        out.append(f"   真实用户误分类组合数: *{n_conf_real}*  (n={n_real_user})")
        out.append(f"   Top 真实误判路径:")
        for item in confusion_real_top:
            pred = item.get("predicted", "?")
            corr = item.get("correct", "?")
            cnt = item.get("count", 0)
            out.append(f"   🎯 `{pred}` → `{corr}`  ×{cnt}")
    else:
        out.append(f"   ✅ 真实用户 n={n_real_user} 无误分类 (完美)")

    out.append("")
    # === Phase 4 / A — 8️⃣ Pipeline 自查报表 ===
    # Redis snapshot diff: 1h / 24h / 7d 三档窗口 (需有 5min snapshot 后才有数据)
    out.append("")
    out.append("━━━━━━━━━━━━━━━━━━━━")
    out.append("8️⃣ *Pipeline 自查* (Phase 4 / A — 8 pipeline × hit/error/latency)")
    try:
        cur_snap = _pipeline_stats_snapshot_now()
        # 仅保留已知 pipeline (过滤 '?' / 'smart_route')
        # v2 实际只跑 8 pipeline + 2 个 fallback channel。
        # 历史名称 (code_review / bulk_lint / rootcause_analysis) 已废弃, 不列。
        KNOWN_PIPELINES = [
            # ─── v1 原生 4 个 ───
            "git_op", "test_run", "web_fetch", "multi_file_edit",
            # ─── v2 扩展 4 个 ───
            "log_analyze", "db_query", "service_health", "code_search",
            # ─── fallback channel ───
            "hermes_main", "smart_route",
        ]
        # 三个窗口分别聚合
        agg_1h = _aggregate_pipeline_stats(_load_pipeline_snapshots_in_window(3600), cur_snap)
        agg_24h = _aggregate_pipeline_stats(_load_pipeline_snapshots_in_window(86400), cur_snap)
        agg_7d = _aggregate_pipeline_stats(_load_pipeline_snapshots_in_window(7 * 86400), cur_snap)
        # pipeline 顺序: 已知 pipeline + 未知补在后面
        all_pipes = set(agg_1h.keys()) | set(agg_24h.keys()) | set(agg_7d.keys())
        ordered = [p for p in KNOWN_PIPELINES if p in all_pipes]
        extras = sorted(all_pipes - set(ordered))
        ordered.extend(extras)

        if not ordered:
            out.append("   ⏳ 暂无 snapshot 数据 (重启后 5min 内会采第一次)")
        else:
            out.append(f"   {'pipeline':<20s} {'win':<4s} {'hits':>5s} {'err':>4s} {'p50':>6s} {'p95':>6s}")
            for pname in ordered:
                for label, agg in (("1h", agg_1h), ("24h", agg_24h), ("7d", agg_7d)):
                    p = agg.get(pname, {})
                    if not p:
                        continue
                    hits = p.get("hits", 0)
                    errs = p.get("errors", 0) + p.get("err_count", 0)
                    if hits == 0 and errs == 0:
                        # 1h / 24h 完全空就不输出 (避免噪声), 7d 保留以显示 "0"
                        if label != "7d":
                            continue
                    p50 = p.get("p50_latency_sec")
                    p95 = p.get("p95_latency_sec")
                    p50_s = f"{p50:.1f}s" if p50 is not None else "—"
                    p95_s = f"{p95:.1f}s" if p95 is not None else "—"
                    out.append(f"   `{pname:<18s}` {label:<4s} {hits:>5d} {errs:>4d} {p50_s:>6s} {p95_s:>6s}")
        # 备注 totals
        totals_now = cur_snap.get("totals", {})
        out.append("")
        out.append(f"   全量累计: hits=`{totals_now.get('hits', 0)}` "
                   f"errors=`{totals_now.get('errors', 0)}` "
                   f"fallbacks=`{totals_now.get('fallbacks', 0)}` "
                   f"(snapshot ts={int(cur_snap.get('ts', 0))})")
    except Exception as _e:
        out.append(f"   ⚠️ Pipeline stats query failed: {_e}")

    # === Phase 4 / D — 9️⃣ Recent Fallback Reasons ===
    # 走 hermes_main 的原因 (classify 出了什么意图/分数/source, 用户原句)
    out.append("")
    out.append("━━━━━━━━━━━━━━━━━━━━")
    out.append("9️⃣ *Recent Fallback Reasons* (Phase 4 / D — 为什么走 hermes_main)")
    try:
        recent = _load_fallback_recent(limit=5)
        if not recent:
            out.append("   ✅ 最近 5 条 fallback 为空 (生产流量都路由成功)")
        else:
            for e in recent:
                ts_str = time.strftime("%H:%M:%S", time.localtime(float(e.get("ts", 0))))
                cls_int = e.get("classified_intent", "?")
                cls_conf = e.get("classified_confidence")
                cls_src = e.get("classified_source", "?")
                via = e.get("fallback_via", "?")
                lat = e.get("latency_sec", 0)
                conf_s = f"{cls_conf:.2f}" if cls_conf is not None else "—"
                msg_preview = (e.get("msg", "") or "")[:60].replace("\n", " ")
                out.append(f"   🕐 `{ts_str}` `{cls_int}` conf=`{conf_s}` src=`{cls_src}` → via=`{via}` ({lat:.2f}s)")
                out.append(f"      📝 _{msg_preview}_")
            out.append("")
            out.append("   💡 例: conf 太低 → rule 不命中 → smart_route")
            out.append("      若 source=`override` 仍 fallback → PIPELINE_DISPATCH 缺该 pipeline")
    except Exception as _e:
        out.append(f"   ⚠️ Fallback reason query failed: {_e}")

    out.append("")
    out.append(f"💡 发 `/correct <intent>` 可纠正上一条分类;")
    out.append(f"   Phase 1: implicit_positive 净化 (排除 continuation + 确认话术)")
    text = "\n".join(out)
    if len(text) > 3900:
        text = text[:3870] + "\n\n…(truncated)"
    return text


async def handle_router_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Telegram command: /router_stats — 显示反馈库/ML/分布观测面。

    让用户能直接看到闭环是不是真的在学习 (取代"盲等结果")。
    """
    if not await _authorize(update):
        return
    try:
        stats = algorithm_router.get_router_stats()
        text = format_router_stats_for_telegram(stats)
    except Exception as e:
        log.exception("get_router_stats failed")
        text = f"❌ Stats query failed: {e}"
    await update.message.reply_text(text, parse_mode="Markdown")


async def _remote_feedback_pull_loop() -> None:
    """[Phase 0/c] 后台协程: 周期性从 Redis 拉取其他 worker 的反馈, partial_fit 本地。

    多 worker 部署时, 每个进程只看到自己的 record_feedback 调用。
    pull_remote_feedback() 通过 query_hash + correct_intent 去重, 让全局反馈信号
    都能聚合到任一进程的 online SGDClassifier 上 — 不需要重启也不需要集中训练。
    Fail-open: Redis 不可用 / pull 失败 → 静默 continue, 不污染主路径。
    """
    while not _STOPPING:
        try:
            await asyncio.sleep(REMOTE_FEEDBACK_PULL_SEC)
            if _STOPPING:
                break
            try:
                # 单例在 algorithm_router._learn_router 模块全局; 未加载则跳过
                lr_singleton = getattr(algorithm_router, "_learn_router", None)
                if lr_singleton is None:
                    continue
            except Exception:
                continue
            try:
                out = lr_singleton.pull_remote_feedback(max_per_call=200)
                if out.get("applied", 0) > 0 or out.get("error"):
                    log.info("[remote_feedback_pull] %s", out)
            except Exception as e:
                log.debug("[remote_feedback_pull] loop call failed: %s", e)
            # === [Phase 2 U1] 时间触发 MLP 重训: 24h 陈旧 → auto-retrain ===
            # 每 5 分钟最多检查一次 (避免无谓的时间戳读取 + diff 计算)
            try:
                now_ts = time.time()
                if now_ts - getattr(lr_singleton, "_last_retrain_check_ts", 0.0) > 300.0:
                    lr_singleton._last_retrain_check_ts = now_ts
                    out_retrain = lr_singleton.maybe_retrain_if_stale()
                    if out_retrain.get("retrained"):
                        log.info("[periodic_retrain] %s", out_retrain)
                    elif out_retrain.get("reason") not in ("fresh",):
                        log.debug("[periodic_retrain] %s", out_retrain)
            except Exception as e:
                log.debug("[periodic_retrain] check failed: %s", e)
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.warning("[remote_feedback_pull] outer loop error: %s", e)
            await asyncio.sleep(5)


# === Telegram handlers ===

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Main message handler: algorithm router → pipeline → reply with live status."""
    if not await _authorize(update):
        return
    # Drop already-seen updates (e.g. Telegram redelivered after our restart)
    if _is_duplicate_update(update.update_id):
        log.info("dropping duplicate update_id=%s", update.update_id)
        return
    msg = update.message.text or ""

    # 优雅关闭期间: 不派发新任务, 快速失败并提示用户稍后重发
    if _STOPPING:
        try:
            await update.message.reply_text("⚠️ 服务正在重启中… 请稍后重发。")
        except Exception:
            pass
        return
    user_id = str(update.effective_user.id)
    chat_id = str(update.effective_chat.id)
    user = update.effective_user.username or user_id

    log.info(f"@{user} ({chat_id}): {msg[:100]}")

    # Live capture: 入站消息 → context-memory 引擎 (fail-open, 无阻塞)
    _ctxmem_publish("ctxmem:inbound", {
        "text": msg[:800], "channel": "telegram",
        "chat": chat_id, "user": user, "role": "user", "ts": time.time(),
    })

    # === Fix B: 注册 in-flight 任务, 崩溃后启动可扫描恢复 ===
    # task_id 用 update.update_id 作为天然 unique key (Telegram 端全局唯一),
    # SIGKILL/崩溃 残留的 status='running' 条目会被下次启动扫描到并自动重派。
    task_id = f"tg-{update.update_id}"
    # intent 暂未确定, 先记 raw msg + chat/user, _register_inflight 会在 classify 后再补一次
    _register_inflight(
        task_id=task_id,
        chat_id=update.effective_chat.id,
        user_id=user_id,
        intent="pending",   # 在 pipeline_key 确定后再覆盖
        query=msg,
        reply_to=update.message.message_id,
    )

    # === End-of-handler safety net: ensure the task is always deregistered ===
    # Wrap the entire classify+dispatch in try/finally so every exit path
    # (success / pipeline-error / fallback-error / cancelled) clears the
    # in-flight marker. Without this, a raise inside the pipeline would leak
    # the entry forever (the orphaned-scan would resurrect it on next boot).
    _handled_ok: bool = False
    try:

        if METRICS_ENABLED:
            # Channel-level: messages received. Intent unknown until classify.
            metrics.track_message(channel="telegram", intent="incoming")

        # Send typing indicator (decays automatically)
        try:
            await update.message.chat.send_action("typing")
        except Exception:
            pass

        # Build a status reporter anchored to the user's message
        reporter = ProgressReporter(
            context=context,
            chat_id=update.effective_chat.id,
            thread_id=getattr(update.message, "message_thread_id", None),
            reply_to=update.message.message_id,
        )
        await reporter.start()

        # Smart route: algorithm-driven with hermes fallback
        ctx = {
            "user_id": user_id,
            "chat_id": chat_id,
            "channel": "telegram",
            "cwd": "/root",
        }

        # === Fix #1: 拼最近 6 轮 chat history 到 ctx, 让 hermes_fallback 拼 prompt head
        # 治本: Pi fallback 不再只看到当前那条消息, 而是看到上下文
        ctx["recent_turns"] = _recent_turns(user_id, max_n=6)

        # Per-user model preference (default MiniMax-M3 / minimax-cn)
        prefs = _load_model_prefs().get(user_id, {})
        ctx["model"] = prefs.get("model", DEFAULT_MODEL)
        ctx["provider"] = prefs.get("provider", DEFAULT_PROVIDER)
        started = time.perf_counter()

        # Step 1: classify first so we can label the status message
        classify_t0 = time.perf_counter()
        decision = None  # 在 except 时不会被错误地复用上一轮
        # G6 — AgentLoop path. When ``agent_loop_used`` is True, the loop
        # already produced the result text and Step 2 (dispatch) is skipped.
        # On any failure or empty result we fall through to the legacy path.
        agent_loop_used = False
        agent_loop_result_text = None
        if msg.startswith("/img"):
            intent, conf, via = "image_gen", None, "algorithm"
            reporter.push("🎯 Routed → `image_gen` (SenseNova u1-fast)")
        elif agent_loop_factory is not None and agent_loop_factory.is_enabled(user_id):
            # === G6: Plan-Execute-Verify-Reflect + Slots + Clarify + Retry ===
            # All opt-in via env flags inside the factory. Fail-open: any
            # exception / no-text ⇒ ``agent_loop_used`` stays False and the
            # legacy path below runs unchanged.
            try:
                _al_result = await asyncio.to_thread(
                    agent_loop_factory.run_via_loop, msg, ctx
                )
            except Exception as _e:
                log.warning("[g6] AgentLoop path raised (%s); falling back to legacy", _e)
                _al_result = None
            if _al_result and _al_result.get("text"):
                agent_loop_used = True
                agent_loop_result_text = _al_result["text"]
                intent = _al_result["intent"]
                conf = _al_result.get("confidence", 0.0)
                via = "agent_loop"
                _al_pipeline = _al_result.get("pipeline") or str(intent)
                # Synthesize a decision-like stub so the legacy pipeline_key
                # computation below stays correct (we still want the inflight
                # intent tag to reflect the real pipeline name). NOTE: we
                # intentionally omit ``intent`` so the implicit_positive hook
                # below falls through to ``str(intent) if intent else None``
                # (the stub's intent is already a plain string, not an enum,
                # and legacy code expects ``decision.intent.value``).
                decision = type("_Stub", (), {
                    "pipeline": _al_pipeline,
                    "confidence": conf,
                })()
                conf_str = f" · conf {conf:.2f}" if isinstance(conf, (int, float)) else ""
                reporter.push(f"🎯 Routed → `{intent}`{conf_str}")
                # Mirror the legacy side-effects so /correct, debounce, and
                # implicit-correction all keep working.
                LAST_CLASSIFICATION[user_id] = {
                    "query": msg,
                    "predicted": str(intent),
                    "confidence": float(conf) if isinstance(conf, (int, float)) else 0.0,
                    "ts": time.time(),
                }
                # === Fix A: mark state dirty so debounce loop flushes to disk ===
                _mark_state_dirty()
                # === Phase 0/b: 检测"用户在上轮基础上换 intent" → 隐式纠正信号 ===
                try:
                    _detect_and_record_implicit_correction(user_id, str(intent))
                except Exception as _e:
                    log.debug("[implicit_correction] hook failed: %s", _e)
                if METRICS_ENABLED and isinstance(conf, (int, float)):
                    metrics.track_route(
                        intent=intent, source="agent_loop", pipeline=_al_pipeline,
                        confidence=conf, latency_ms=(time.perf_counter() - classify_t0) * 1000.0,
                    )
                # G7 — caller-side AgentLoop success count (channel view).
                # This complements the factory-side metrics: factory knows
                # the loop's internal verdict (success/clarify/no_text/...);
                # the adapter knows whether the *user* got an answer via
                # AgentLoop (here: yes).
                try:
                    if METRICS_ENABLED:
                        metrics.track_agent_loop_fallback("adapter:success")
                except Exception:
                    pass
                log.info(
                    "[g6] dispatched via AgentLoop (intent=%s conf=%.2f turns=%d attempts=%d elapsed=%.2fs)",
                    intent, float(conf) if isinstance(conf, (int, float)) else 0.0,
                    _al_result.get("turns", 0), _al_result.get("attempts", 0),
                    _al_result.get("elapsed", 0.0),
                )
            else:
                err = (_al_result or {}).get("error") or "no text"
                # G7 — caller-side fallback metric (channel view).
                # 这里的 fallback 与 factory 内部的 _emit_run 是两个维度：
                # factory 看到了 AgentLoop 出口的语义 (clarify/no_text/error)，
                # adapter 看到了"是否走到 legacy path"——两个 counter 都报 1。
                try:
                    if metrics is not None:
                        fallback_reason = "no_text" if not err else (
                            "clarify" if err is None else "error"
                        )
                        metrics.track_agent_loop_fallback(f"adapter:{fallback_reason}")
                except Exception:
                    pass
                log.info(
                    "[g6] AgentLoop produced no text (err=%s); falling back to legacy",
                    err,
                )
        else:
            try:
                decision = algorithm_router.classify(msg, ctx)
                intent = decision.intent if hasattr(decision, "intent") else str(decision)
                conf = getattr(decision, "confidence", None)
                via = "algorithm"
                conf_str = f" · conf {conf:.2f}" if isinstance(conf, (int, float)) else ""
                reporter.push(f"🎯 Routed → `{intent}`{conf_str}")
                # Remember for /correct: the user can re-label this routing decision.
                LAST_CLASSIFICATION[user_id] = {
                    "query": msg,
                    "predicted": str(intent),
                    "confidence": float(conf) if isinstance(conf, (int, float)) else 0.0,
                    "ts": time.time(),
                }
                # === Fix A: mark state dirty so debounce loop flushes to disk ===
                _mark_state_dirty()
                # === Phase 0/b: 检测"用户在上轮基础上换 intent" → 隐式纠正信号 ===
                # 只在 classify 成功路径触发 (decision 不为空); fail-open, 不影响主路由。
                try:
                    _detect_and_record_implicit_correction(user_id, str(intent))
                except Exception as _e:
                    log.debug("[implicit_correction] hook failed: %s", _e)
                if METRICS_ENABLED and isinstance(conf, (int, float)):
                    metrics.track_route(
                        intent=intent, source="rule", pipeline=intent,
                        confidence=conf, latency_ms=(time.perf_counter() - classify_t0) * 1000.0,
                    )
            except Exception as e:
                reporter.push(f"⚠️ Classifier failed: {e}; falling back to smart_route")
                intent = None
                via = "smart_route"

        # Step 2: dispatch (with on_progress wired into the pipeline callback)
        # === Bug fix: intent 是 enum, 但 PIPELINE_DISPATCH key 是 string (decision.pipeline)。
        # 原代码 intent in PIPELINE_DISPATCH 永远 False, 全部消息都走 fallback — 这是个隐 bug。
        # 修法: 用 decision.pipeline (string) 作为 lookup key, intent 作为指标标签。
        if decision is not None and hasattr(decision, "pipeline"):
            pipeline_key = decision.pipeline
        else:
            pipeline_key = intent.value if hasattr(intent, "value") else str(intent)
        # === G6: short-circuit dispatch when AgentLoop already produced text ===
        # The loop ran decide→act→observe end-to-end on a worker thread; the
        # pipeline was invoked inside ``act`` so re-running it here would be
        # a duplicate call (and potentially double-charge the LLM). Just set
        # ``result_text`` and let the post-dispatch flow use it.
        if agent_loop_used:
            result_text = agent_loop_result_text
            elapsed = time.perf_counter() - started
            if METRICS_ENABLED:
                metrics.track_pipeline(intent, time.perf_counter() - classify_t0, status="ok")
                metrics.track_response(channel="telegram", status="ok")
            log.info(
                "  → intent=%s via=agent_loop elapsed=%.3fs turns=%d attempts=%d",
                intent, elapsed,
                (_al_result or {}).get("turns", 0),
                (_al_result or {}).get("attempts", 0),
            )
            # === Fix B: 更新 in-flight 条目上的 intent (镜像 legacy 行为) ===
            if task_id in _INFLIGHT_TASKS:
                _INFLIGHT_TASKS[task_id]["intent"] = str(pipeline_key) if pipeline_key else "unknown"
                _save_pending_tasks()
            # Skip the legacy dispatch block below entirely by jumping to the
            # post-dispatch implicit_positive block via a flag (no GOTO in
            # Python; we wrap the legacy dispatch in an ``if`` below).
            _dispatch_done = True
        else:
            _dispatch_done = False
        # === Fix B: 更新 in-flight 条目上的 intent, 让崩溃扫描能看到原 intent ===
        # G6 path: AgentLoop already updated this in its branch above.
        if not _dispatch_done:
            if task_id in _INFLIGHT_TASKS:
                _INFLIGHT_TASKS[task_id]["intent"] = str(pipeline_key) if pipeline_key else "unknown"
                _save_pending_tasks()
        if not _dispatch_done and pipeline_key and pipeline_key in PIPELINE_DISPATCH:
            pipeline_fn = PIPELINE_DISPATCH[pipeline_key]
            # Build a per-pipeline callback if the dispatcher signature accepts one
            on_prog = _make_on_progress(reporter, intent.value if hasattr(intent, "value") else str(intent))

            def run_pipeline():
                try:
                    return ("ok", pipeline_fn(msg, ctx, on_prog))
                except Exception as e:
                    return ("err", str(e))

            pipe_t0 = time.perf_counter()
            status, payload = await asyncio.to_thread(run_pipeline)
            elapsed = time.perf_counter() - started
            if status == "err":
                log.info(f"  → intent={intent} via={via} elapsed={elapsed:.3f}s ERROR={payload[:200]}")
                if METRICS_ENABLED:
                    metrics.track_pipeline(intent, time.perf_counter() - pipe_t0, status="error", error=RuntimeError(payload))
                    metrics.track_response(channel="telegram", status="error")
                await reporter.fail(payload[:300])
                if "cancelled" in payload.lower():
                    await update.message.reply_text(
                        "⚠️ 服务正在重启，任务已中断（系统停止/更新时触发）。"
                        "请稍后重发；若已产生部分结果，会保存在 /root/.pi_pool_last_partial.log。\n\n"
                        "重启后发送 /resume 可自动续上 (无需重打)。"
                    )
                elif "timeout" in payload.lower():
                    await update.message.reply_text(
                        "⚠️ Pi 任务超过安全等待时间，已终止卡住的 worker。"
                        "你可以直接重发；若已产生部分结果，会保存在 /root/.pi_pool_last_partial.log。\n\n"
                        "下次发送 /resume 可自动续上。"
                    )
                else:
                    await update.message.reply_text(f"❌ Error:\n{payload[:1500]}")
                return
            if METRICS_ENABLED:
                metrics.track_pipeline(intent, time.perf_counter() - pipe_t0, status="ok")
            result_text = str(payload).strip() or "❌ Pipeline returned no output"
        elif not _dispatch_done:
            # Fallback: smart_route (Pi fallback / hermes_compat)
            on_prog = _make_on_progress(reporter, intent or "pi_fallback")
            fallback_t0 = time.perf_counter()
            result = await asyncio.to_thread(smart_route, msg, ctx, confidence_threshold=0.7, on_progress=on_prog)
            elapsed = time.perf_counter() - started
            via = result.get("via", "smart_route")
            intent = result.get("intent", intent or "?")
            log.info(f"  → intent={intent} via={via} elapsed={elapsed:.3f}s")
            # === Phase 4 / D: 记录 fallback reason (为什么走 hermes_main) ===
            # 双写本地 deque + Redis LIST, /router_stats 第 9 节会读
            try:
                _record_fallback_reason(
                    user_id=user_id,
                    msg=msg,
                    decision=decision,  # classify() 出来的原始意图 (可能 None)
                    via=via,
                    latency_sec=elapsed,
                )
            except Exception as _e:
                log.debug("[fallback_reason] hook failed: %s", _e)
            if METRICS_ENABLED:
                metrics.track_pipeline(intent or "smart_route", time.perf_counter() - fallback_t0,
                                       status="ok" if result.get("status") == "ok" else "error")
                if via in ("pi_fallback", "hermes", "smart_route"):
                    metrics.track_fallback(reason=via, latency_sec=time.perf_counter() - fallback_t0)
            if result.get("status") != "ok":
                err = result.get("error", "unknown")
                if METRICS_ENABLED:
                    metrics.track_response(channel="telegram", status="error")
                await reporter.fail(err[:200])
                if "cancelled" in err.lower():
                    await update.message.reply_text(
                        "⚠️ 服务正在重启，任务已中断（系统停止/更新时触发）。"
                        "请稍后重发；若已产生部分结果，会保存在 /root/.pi_pool_last_partial.log。\n\n"
                        "重启后发送 /resume 可自动续上 (无需重打)。"
                    )
                elif "timeout" in err.lower():
                    await update.message.reply_text(
                        "⚠️ Pi 任务超过安全等待时间，已终止卡住的 worker。"
                        "你可以直接重发；若已产生部分结果，会保存在 /root/.pi_pool_last_partial.log。\n\n"
                        "下次发送 /resume 可自动续上。"
                    )
                else:
                    await update.message.reply_text(f"❌ Error: {err}")
                return
            result_text = str(result.get("result", "")).strip() or "❌ Pipeline returned no output"

        # === Phase 0/a: 高置信度成功路由 → 自动记录 implicit_positive ===
        # 关键闭环: 这里是 真实流量 第一次进入 feedback store。
        # 只在 (a) pipeline 返回有内容 (b) decision 是 algorithm 路由 (c) conf >= 阈 3 个条件同时成立才记。
        # fail-open: 异常不污染消息主路径。
        try:
            _ci = (decision.confidence if decision is not None else None)
            _ci_intent = (decision.intent.value if decision is not None and hasattr(decision, "intent") else None) or (str(intent) if intent else None)
            if (decision is not None
                    and _ci_intent
                    and isinstance(_ci, (int, float))
                    and _ci >= IMPLICIT_POS_THRESHOLD
                    and len(result_text) > 0
                    and not result_text.startswith("❌")):
                _record_implicit_positive(user_id, msg, _ci_intent, float(_ci))
        except Exception as _e:
            log.debug("[implicit_positive] hook failed: %s", _e)

        # Final status line
        # Live capture: 出站结果 → context-memory 引擎 (decision 观测, fail-open)
        _ctxmem_publish("ctxmem:inbound", {
            "text": result_text[:500], "channel": "telegram",
            "chat": chat_id, "user": user, "role": "assistant", "ts": time.time(),
        })
        # === Fix #1: 追记到 chat_history (user+assistant 各一条) — 下轮 prompt 拼上下文
        _push_chat(user_id, "user", msg)
        _push_chat(user_id, "assistant", result_text)
        await reporter.finish(f"✅ Done in {elapsed:.1f}s")
        # === Fix B: mark success so finally uses "ok" status ===
        _handled_ok = True

        # Send the actual result as a fresh message (so it stays clean & copyable)
        # === Long text: 超过阈值 → 生成 .md 文件, 通过 sendDocument 发送 ===
        # 用户要求: 长文本回复必须生成为 md 文档, 通过文件发送到当前会话
        if result_text.startswith("IMG:"):
            img_path = result_text[4:]
            try:
                with open(img_path, "rb") as f:
                    await update.message.reply_photo(f, caption="🖼 " + img_path.split("/")[-1])
            except Exception as e:
                await update.message.reply_text(f"❌ 图片发送失败: {e}")
            if METRICS_ENABLED:
                metrics.track_response(channel="telegram", status="ok", mode="photo")
            return
        # === 长文本 → md 文件发送 (用户要求: 2026-08-02) ===
        if len(result_text) > _LONG_TEXT_THRESHOLD:
            delivered_as_file = await _send_long_reply(result_text, update, elapsed)
            if METRICS_ENABLED:
                metrics.track_response(channel="telegram", status="ok", mode="file")
            # 同步: 留下一点元数据让 status 行显示"📎 已存为文件"
            if delivered_as_file:
                try:
                    tail = f"\n\n(完整回复已存为 .md 文件附上, 共 {len(result_text)} 字符)"
                    await update.message.reply_text(tail)
                except Exception:
                    pass
        else:
            await update.message.reply_text(result_text)
            if METRICS_ENABLED:
                metrics.track_response(channel="telegram", status="ok", mode="text")
    finally:
        # === Fix B: ensure the in-flight marker is always cleared ===
        # On any path (success / pipeline-error / fallback-error / cancelled / raise),
        # remove the entry so the next restart sees a clean state.
        # EXCEPT: when the process is stopping (SIGTERM from systemd restart /
        # deploy), PRESERVE the task as 'interrupted' so the next boot's orphan
        # scan + /resume can pick it up — otherwise the user's query is lost
        # forever ("bot forgets the task after restart"). 2026-08-02 root cause:
        # graceful-deploy restart killed in-flight Pi workers and the finally
        # block deleted pending_tasks.json entries, so /resume found nothing.
        try:
            if _STOPPING and not _handled_ok:
                # Keep the entry (do NOT pop) and flip status to 'interrupted'.
                if task_id in _INFLIGHT_TASKS:
                    _INFLIGHT_TASKS[task_id]["status"] = "interrupted"
                    try:
                        _save_pending_tasks()
                    except Exception:
                        pass
                    log.info("inflight task %s -> interrupted (preserved for /resume)", task_id)
                else:
                    _finish_inflight(task_id, "error")
            else:
                _finish_inflight(task_id, "ok" if _handled_ok else "error")
        except Exception:
            pass


async def handle_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /start command."""
    if not await _authorize(update):
        return
    await update.message.reply_text(
        "🤖 **Algorithm-Driven Multi-Agent Bot**\n\n"
        "Routes your messages via deterministic Python code to:\n"
        "• code_review_fanout (parallel Pi workers)\n"
        "• bulk_lint_fanout\n"
        "• git_op / test_run\n"
        "• web_fetch / image_gen\n\n"
        "No LLM-skill matching — pure algorithmic routing.\n"
        "Falls back to a fresh Pi worker for ambiguous inputs.\n\n"
        "💡 You'll see a live status message that updates as I work."
    )


async def handle_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /help command."""
    if not await _authorize(update):
        return
    help_text = """**Algorithm-Driven Bot Help**

Try these:
• `review src/auth.py for security`
• `lint all Python files in /root/knowledge`
• `translate README.md to chinese`
• `git commit and push`
• `run pytest`
• `fetch https://example.com`

Routes are determined by code, not LLM. Fast + deterministic.
You'll see a live status message that updates as the pipeline runs.
"""
    await update.message.reply_text(help_text)

async def handle_correct(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /correct <intent>: re-label the user's most recent classification.

    Usage: /correct <intent>  (e.g. /correct test_run)
    Feeds (query, predicted, correct) into the learnable router: online
    partial_fit immediately, offline retrain when the batch threshold is hit.
    """
    if not await _authorize(update):
        return
    user_id = str(update.effective_user.id)
    args = (update.message.text or "").split()
    if len(args) < 2:
        valid = ", ".join(sorted(algorithm_router.INTENT_BINDINGS.keys()))
        await update.message.reply_text(
            f"Usage: /correct <intent>\n\nValid intents: {valid}\n\n"
            "Corrects the intent of your most recent message."
        )
        return
    correct = args[1].strip().lower()
    valid_intents = {i.value for i in algorithm_router.Intent}
    if correct not in valid_intents:
        await update.message.reply_text(
            f"❌ Unknown intent `{correct}`. Valid: {', '.join(sorted(valid_intents))}"
        )
        return
    last = LAST_CLASSIFICATION.get(user_id)
    if not last:
        await update.message.reply_text(
            "ℹ️ No previous classification in this session — send a message first, "
            "then /correct <intent>."
        )
        return
    query = last["query"]
    predicted = last["predicted"]
    try:
        result = algorithm_router.record_feedback(
            query=query,
            predicted=predicted,
            correct=correct,
            user_id=user_id,
            channel="telegram",
            confidence=last.get("confidence", 0.0),
        )
    except Exception as e:
        log.exception("record_feedback failed")
        await update.message.reply_text(f"❌ Feedback failed: {e}")
        return
    status = result.get("status", "ok")
    if status == "disabled":
        await update.message.reply_text("ℹ️ Feedback loop is disabled (ROUTER_FEEDBACK=off).")
        return
    # Live capture: /correct → context-memory 引擎 (检索权重热更新, fail-open)
    _ctxmem_publish("ctxmem:correct", {
        "query": query[:300], "predicted": predicted, "correct": correct,
        "user": user_id, "ts": time.time(),
    })
    await update.message.reply_text(
        f"✅ Feedback recorded: `{predicted}` → `{correct}`\n"
        f"query: {query[:80]}{'…' if len(query) > 80 else ''}\n"
        f"online_fit: {result.get('online', {}).get('fitted', '?')} · "
        f"n_since_fit: {result.get('online', {}).get('n_since_fit', '?')}"
    )


async def handle_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle /resume: re-dispatch the most recent orphaned task for this chat.

    Looks up tasks left behind by a previous crash/restart in
    pending_tasks.json (status='running' or 'interrupted'), picks the latest
    one for this chat, surgically removes it from the file (so subsequent
    /resume calls don't re-dispatch the same task), and runs it through the
    same fallback pipeline as a fresh message would.
    """
    if not await _authorize(update):
        return
    if _STOPPING:
        try:
            await update.message.reply_text("⚠️ 服务正在重启中… 请稍后再试 /resume。")
        except Exception:
            pass
        return
    chat_id = int(update.effective_chat.id)
    candidates = _load_resumable_tasks(chat_id=chat_id)
    if not candidates:
        await update.message.reply_text(
            "ℹ️ 没有可续上的未完成任务。\n"
            "如需跑新指令, 直接发送即可。"
        )
        return
    # Most recent first
    candidates.sort(key=lambda t: float(t.get("started_ts", 0.0)), reverse=True)
    target = candidates[0]
    tid = str(target.get("task_id", ""))
    query = str(target.get("query", "") or "")
    if not query:
        await update.message.reply_text("⚠️ Orphaned task has empty query — nothing to resume.")
        _remove_orphan(tid)
        return
    # Remove before re-dispatch to avoid double-resume if this call errors
    _remove_orphan(tid)
    # Also clear from in-memory map if present
    if tid in _INFLIGHT_TASKS:
        _INFLIGHT_TASKS.pop(tid, None)
    log.info("resume chat=%s task=%s query_len=%d", chat_id, tid, len(query))
    await update.message.reply_text(
        f"🔄 续上之前中断的任务 (intent: {target.get('intent', '?')})\n"
        f"前 200 字: {query[:200]}{'…' if len(query) > 200 else ''}"
    )
    # Re-dispatch via smart_route — same path a fresh message would take when
    # the intent classifier doesn't pick a typed pipeline. We deliberately
    # don't try to reconstruct the typed PIPELINE_DISPATCH path here because
    # intent may have changed since the crash; let the router re-classify.
    user_id = str(target.get("user_id", update.effective_user.id))
    ctx = {"chat_id": str(chat_id), "user": user_id, "channel": "telegram"}
    # Register a fresh in-flight entry under a new task_id so the user can
    # see progress + the cancel/restart hooks still apply.
    new_task_id = f"tg-resume-{tid}-{int(time.time())}"
    _register_inflight(
        task_id=new_task_id,
        chat_id=chat_id,
        user_id=user_id,
        intent="resume",
        query=query,
        reply_to=update.message.message_id,
    )
    try:
        result = await asyncio.to_thread(smart_route, query, ctx, confidence_threshold=0.7)
    except Exception as exc:
        log.exception("resume dispatch failed")
        await update.message.reply_text(f"❌ /resume 重派失败: {exc}")
        return
    finally:
        try:
            _finish_inflight(new_task_id, "ok" if result.get("status") == "ok" else "error")
        except Exception:
            pass
    if result.get("status") == "ok":
        out = str(result.get("result", "") or "").strip() or "(空响应)"
        # 复用长文本文件投递逻辑
        if len(out) > _LONG_TEXT_THRESHOLD:
            try:
                await _send_long_reply(out, update, 0.0)
            except Exception:
                await update.message.reply_text(out[:3500])
        else:
            await update.message.reply_text(out[:3500])
    else:
        await update.message.reply_text(
            f"❌ /resume 执行失败: {str(result.get('error', 'unknown'))[:400]}\n\n"
            "可手动重发原指令。"
        )


async def handle_model(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show / set per-user LLM preference (alias or provider/model)."""
    if not await _authorize(update):
        return
    user_id = str(update.effective_user.id)
    prefs = _load_model_prefs()
    cur = prefs.get(user_id, {})
    args = (update.message.text or "").split()
    if len(args) == 1:
        await update.message.reply_text(
            "当前模型: {} ({})\n可用: /models · 切换: /model <别名或 provider/model> · 恢复默认: /model reset".format(
                cur.get("model", DEFAULT_MODEL), cur.get("provider", DEFAULT_PROVIDER))
        )
        return
    spec = args[1]
    if spec == "reset":
        prefs.pop(user_id, None)
        _save_model_prefs(prefs)
        await update.message.reply_text("✅ 已恢复默认: {} ({})".format(DEFAULT_MODEL, DEFAULT_PROVIDER))
        return
    resolved = _resolve_model_spec(spec)
    if not resolved:
        await update.message.reply_text(
            "❌ 未知模型: {}\n别名: {} · 或 provider/model".format(spec, ", ".join(sorted(MODEL_ALIASES)))
        )
        return
    provider, model = resolved
    prefs[user_id] = {"provider": provider, "model": model}
    _save_model_prefs(prefs)
    await update.message.reply_text("✅ 已切换: {} ({})\n后续任务默认使用该模型。".format(model, provider))


async def handle_models(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List all models available to Pi workers."""
    if not await _authorize(update):
        return
    lines = ["**可用模型:**"]
    for p, models in _AVAILABLE_MODELS.items():
        for m in models:
            alias = [k for k, v in MODEL_ALIASES.items() if v == (p, m)]
            alias_str = " (`{}`)".format(alias[0]) if alias else ""
            lines.append("• {}{} [{}]".format(m, alias_str, p))
    lines.append("")
    lines.append("当前默认: {} ({})".format(DEFAULT_MODEL, DEFAULT_PROVIDER))
    await update.message.reply_text("\n".join(lines))


async def handle_provider_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show provider health snapshot: per-provider 429/5xx cool-down status."""
    if not await _authorize(update):
        return
    try:
        import provider_health as _ph
        snap = _ph.snapshot()
    except Exception as e:
        await update.message.reply_text(f"⚠️ provider_health 模块不可用: {e}")
        return
    if not snap["providers"]:
        await update.message.reply_text(
            "✅ provider health: 尚无观测数据 (本次启动还没 dispatch 任何任务)"
        )
        return
    lines = ["**Provider 健康度** (窗口={}s, 阈值={} fails)".format(
        snap["providers"][next(iter(snap["providers"]))]["window_sec"],
        snap["providers"][next(iter(snap["providers"]))]["threshold"])]
    for p, info in sorted(snap["providers"].items()):
        if info["cooling_down"]:
            icon = "❄️"
            extra = " · cool-down 还剩 {}s".format(info["cooldown_remaining_sec"])
        else:
            icon = "🟢"
            extra = ""
        lines.append(
            "{} {} · 窗口内失败 {}/{}{}".format(
                icon, p, info["failures_in_window"], info["threshold"], extra)
        )
    lines.append("")
    lines.append("仅观察, 不改 fallback 链顺序 (硬约束)。")
    await update.message.reply_text("\n".join(lines))


# === Main ===
def _start_metrics():
    """Start Prometheus exporter if metrics module is available."""
    if not METRICS_ENABLED:
        log.info("metrics module not available, skipping :9090 endpoint")
        return
    port = int(os.environ.get("METRICS_PORT", "9090"))
    addr = os.environ.get("METRICS_ADDR", "127.0.0.1")
    try:
        metrics.start_metrics_server(port, addr)
        log.info("Prometheus metrics on http://%s:%d/metrics", addr, port)
    except OSError as e:
        # E.g. port already in use (dispatcher.py also running). Don't crash.
        log.warning("metrics server failed to bind :%d (%s); metrics disabled", port, e)


def main():
    """Start Telegram bot."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        log.error("TELEGRAM_BOT_TOKEN env var not set")
        log.info("Set it via: export TELEGRAM_BOT_TOKEN=***")
        log.info("Get a token from @BotFather on Telegram")
        sys.exit(1)
    if not _allowed_user_ids():
        log.error("TELEGRAM_ALLOWED_USERS is empty; refusing to start an unrestricted bot")
        sys.exit(1)

    _start_metrics()
    log.info("Starting Telegram bot...")

    # === 优雅关闭 (2026-08-02): 接管 stop signals, 替代 PTB 默认行为 ===
    # 默认行为下 SIGTERM → PTB 优雅停止, 但 stop() 会等 update_queue 排空,
    # 而在途 Pi 任务最长 900s → 30s 后 systemd SIGKILL → 任务被掐断。
    # 现在: SIGTERM 先杀掉在途 Pi worker (pi_pool.terminate_all_workers),
    # 阻塞线程 ~0.5s 内返回 "cancelled", handler 快速收尾并回复用户,
    # PTB stop() 随即完成 —— 整个停止 < 5s, 不再有 SIGKILL 中断。
    global _STOPPING
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def _on_stop_signal(signame: str):
        global _STOPPING
        _STOPPING = True
        log.warning("Received %s: cancelling in-flight Pi workers...", signame)
        # === Fix A: 在 signal handler 里强制保存状态, 防 SIGKILL 遭遇在途变更 ===
        try:
            _save_state(force=True)
        except Exception as exc:
            log.warning("signal-time state save failed: %s", exc)
        try:
            from pi_pool import terminate_all_workers
            killed = terminate_all_workers()
            log.warning("terminated %d in-flight Pi worker(s)", killed)
        except Exception as e:
            log.warning("terminate_all_workers failed: %s", e)
        # 与 PTB 内部一致: SystemExit 触发 run() 的优雅关闭路径 (update_queue 排空)
        raise SystemExit

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGABRT):
        try:
            loop.add_signal_handler(sig, _on_stop_signal, signal.Signals(sig).name)
        except (NotImplementedError, RuntimeError) as exc:
            log.warning("cannot install handler for %s: %s", sig, exc)

    # === Fix P0 (2026-08-03): wait for TELEGRAM_PROXY before letting PTB start polling ===
    # See _wait_for_proxy docstring for the why. We do this AFTER signal
    # handlers are installed (so a SIGTERM during the wait is still honoured)
    # but BEFORE init_seen_updates + run_polling, so the worst case is a
    # loud log line followed by PTB bootstrap rather than a silent crash
    # loop that ends with NRestarts++.
    _wait_for_proxy(max_wait_s=float(os.environ.get("TELEGRAM_PROXY_WAIT_S", "120")))

    # Open the seen-updates SQLite store BEFORE polling; prune loop runs forever.
    _init_seen_updates()

    async def _shutdown_prune(application):
        # === Fix #2: 长期保留 prune task 引用, 避免 PTB 关闭时 GC 触发
        # "Task was destroyed but it is pending!" 的警告 + 资源泄漏。
        # 原代码 `asyncio.create_task(_prune_seen_updates_loop())` 不留引用:
        #   1. PTB 关闭时 asyncio 集合不会强引用, GC 时触发 Task destroyed 警告
        #   2. SQlite 连接未 flush → 退出后 WAL 中暂存数据丢失
        # 修法: 把 task 强引用挂到 application.bot_data, post_shutdown 主动 cancel + await。
        t = application.bot_data.get("_prune_seen_updates_task")
        if t and not t.done():
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.warning("prune task shutdown error: %s", exc)
        application.bot_data["_prune_seen_updates_task"] = None
        # === Fix A: cancel + flush state debounce loop too ===
        st = application.bot_data.get("_state_debounce_task")
        if st and not st.done():
            st.cancel()
            try:
                await st
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.warning("state debounce shutdown error: %s", exc)
        # 强制写盘一次 (即使有未合并的变更)
        try:
            _save_state(force=True)
        except Exception as exc:
            log.warning("final state save failed: %s", exc)
        # === Fix P0 (2026-08-03): clean shutdown of mem_leak_watch task ===
        mlw = application.bot_data.get("_mem_leak_watch_task")
        if mlw and not mlw.done():
            mlw.cancel()
            try:
                await mlw
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.warning("mem_watch shutdown error: %s", exc)
            application.bot_data["_mem_leak_watch_task"] = None
        # === Phase 0/c: clean shutdown of remote_feedback_pull task ===
        rfp = application.bot_data.get("_remote_feedback_pull_task")
        if rfp and not rfp.done():
            rfp.cancel()
            try:
                await rfp
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.warning("remote_feedback_pull shutdown error: %s", exc)
            application.bot_data["_remote_feedback_pull_task"] = None
        # === Phase 4 / A: clean shutdown of pipeline_stats_snapshot task ===
        pss = application.bot_data.get("_pipeline_stats_snapshot_task")
        if pss and not pss.done():
            pss.cancel()
            try:
                await pss
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log.warning("pipeline_stats_snapshot shutdown error: %s", exc)
            application.bot_data["_pipeline_stats_snapshot_task"] = None
        if _SEEN_UPDATES_CON is not None:
            try:
                _SEEN_UPDATES_CON.close()
                log.info("seen-updates store closed cleanly")
            except Exception as exc:
                log.warning("seen-updates store close error: %s", exc)

    async def _post_init(application):
        # NB: post_init 在 app.start() 之前被调用, 此时 application.running=False,
        # 直接调 application.create_task() 会触发 PTBUserWarning:
        #   "Tasks created via `Application.create_task` while the application
        #    is not running won't be automatically awaited!"
        # 我们用 asyncio.create_task() 创建后台协程 + 保留引用 + post_shutdown 清理。
        application.bot_data["_prune_seen_updates_task"] = asyncio.create_task(
            _prune_seen_updates_loop()
        )
        # === Fix A: 启动后加载 chat_history + last_classification, 启动 state debounce loop ===
        try:
            _load_state()
        except Exception as exc:
            log.warning("state load error: %s", exc)
        application.bot_data["_state_debounce_task"] = asyncio.create_task(
            _state_debounce_loop()
        )
        # === Fix P0 (2026-08-03): 启动内存泄漏早检测任务 ===
        application.bot_data["_mem_leak_watch_task"] = asyncio.create_task(
            _mem_leak_watch_loop()
        )
        # === Phase 0/c: 跨进程反馈聚合 — 周期性从 Redis 拉 feedback 并 partial_fit ===
        # 限多 worker 部署, 每个进程单独 partial_fit; pull_remote_feedback() 走 Redis set
        # 去重, 30s 间隔足以让全局反馈同步到任一进程的 online SGDClassifier。
        application.bot_data["_remote_feedback_pull_task"] = asyncio.create_task(
            _remote_feedback_pull_loop()
        )
        # === Phase 4 / A: Pipeline 自查报表 — 后台 snapshot 写 Redis (5min 一次) ===
        # 让 /router_stats 能查 1h/24h/7d 窗口。启动后立即采一次避免空 5min 等待。
        application.bot_data["_pipeline_stats_snapshot_task"] = asyncio.create_task(
            _pipeline_stats_snapshot_loop()
        )
        # === Fix B: 扫描上一次崩溃遗留的 in-flight 任务并通知用户 ===
        try:
            orphaned = _load_pending_tasks()
            if orphaned:
                log.warning(
                    "Detected %d orphaned task(s) from previous run — notifying users",
                    len(orphaned),
                )
                for t in orphaned:
                    try:
                        # 不自动重派 (用户可能已不在线, 重派可能产生重复结果):
                        # 仅发一条提示, 让用户主动 /resume 或重发。
                        await application.bot.send_message(
                            chat_id=int(t["chat_id"]),
                            text=(
                                "⚠️ 上次重启时有未完成任务被中断。\n\n"
                                f"原指令 (前 300 字):\n{t.get('query', '')[:300]}\n\n"
                                f"原 intent: {t.get('intent', '?')}\n"
                                f"起始时间: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(t.get('started_ts', 0))))}\n\n"
                                "回复 /resume 可自动续上 (无需重打指令)；"
                                "或直接重发同一条指令；部分结果可能已丢失。"
                            ),
                        )
                        log.info("notified chat=%s about orphaned task %s", t.get("chat_id"), t.get("task_id"))
                    except Exception as exc:
                        log.warning("notify orphaned failed: %s", exc)
                    # 标记为 'interrupted' (而非清除), 这样:
                    #   - 下次启动 _load_pending_tasks() 只看 running, 不会重复通知
                    #   - 但 /resume 走 _load_resumable_tasks() 仍能拉到这条
                    # NB: 重启后 _INFLIGHT_TASKS 是空的 (内存态), 不能走
                    # `tid in _INFLIGHT_TASKS` 判断 — 那永远 False 且
                    # _save_pending_tasks() 会把文件清空 (2026-08-02 root cause
                    # #2: orphan 通知后文件被清空, /resume 找不到任务)。
                    tid = str(t.get("task_id", ""))
                    if tid:
                        _INFLIGHT_TASKS[tid] = t
                        _INFLIGHT_TASKS[tid]["status"] = "interrupted"
                try:
                    _save_pending_tasks()
                except Exception:
                    pass
        except Exception as exc:
            log.warning("orphan-scan error: %s", exc)

    app = (
        Application.builder()
        .token(token)
        .proxy(os.environ.get("TELEGRAM_PROXY") or None)
        .get_updates_proxy(os.environ.get("TELEGRAM_PROXY") or None)
        .post_init(_post_init)
        .post_shutdown(_shutdown_prune)
        .build()
    )
    # Router overrides such as /pi and /hermes must reach the same text handler.
    app.add_handler(CommandHandler("start", handle_start))
    app.add_handler(CommandHandler("help", handle_help))
    app.add_handler(CommandHandler("correct", handle_correct))
    app.add_handler(CommandHandler("resume", handle_resume))
    app.add_handler(CommandHandler("model", handle_model))
    app.add_handler(CommandHandler("models", handle_models))
    app.add_handler(CommandHandler("provider_status", handle_provider_status))
    # === Phase 0: 闭环观测面 — /router_stats ===
    app.add_handler(CommandHandler("router_stats", handle_router_stats))
    app.add_handler(CommandHandler("stats", handle_router_stats))   # alias
    app.add_handler(MessageHandler(filters.TEXT & filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    log.info("Bot is running. Press Ctrl+C to stop.")
    # stop_signals=(): 我们已自行安装 stop 信号处理器 (见上), 避免 PTB 覆盖
    app.run_polling(allowed_updates=Update.ALL_TYPES, stop_signals=())


if __name__ == "__main__":
    main()