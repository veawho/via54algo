#!/usr/bin/env python3
"""Feedback store for the learnable router (Phase D).

Two-tier persistence for labeled examples (real queries + user feedback):
  - Redis SET    "algo:feedback:examples"  → JSONL member per example
                 keys   algo:feedback:by_intent:<intent>  → counts
                 keys   algo:feedback:stats                → counters
  - Disk JSONL   /root/data/feedback/feedback.jsonl        → durable log

Each record:
  {ts, query, predicted_intent, correct_intent, confidence,
   user_id, channel, source, corrected, embedding_hash}

The store is append-only. Updates via partial_fit are done in learnable_router.
This file only persists + queries + stats.
"""
from __future__ import annotations
import os
import json
import time
import hashlib
import logging
from pathlib import Path
from typing import Optional, Dict, List, Iterable

# ── 跨平台路径引导 ──
try:
    from platform_paths import DATA_DIR as _PP_DATA_DIR, bootstrap_algorithm_path
    bootstrap_algorithm_path()
except ImportError:
    _PP_DATA_DIR = Path("/root/data")

try:
    import redis
    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False

log = logging.getLogger("feedback-store")


FEEDBACK_DIR = Path(os.environ.get(
    "FEEDBACK_DIR", str(_PP_DATA_DIR / "feedback")))
FEEDBACK_DIR.mkdir(parents=True, exist_ok=True)
FEEDBACK_PATH = FEEDBACK_DIR / "feedback.jsonl"


class FeedbackStore:
    """Append-only store for labeled examples used by the learnable router."""

    REDIS_SET_KEY = "algo:feedback:examples"
    REDIS_STATS_KEY = "algo:feedback:stats"
    REDIS_COUNT_PREFIX = "algo:feedback:by_intent:"

    # [Phase 3 V2] 测试流量 user_id 黑名单 — 用于从 accuracy_user_only 进一步过滤
    # 得到 "真实生产用户" 的准确率 (KPI), 排除冒烟测试/调试/e2e/匿名/补丁测试。
    # 注意: 只用于统计分桶, 不影响 _persist (测试数据本身仍写入用于回归)。
    TEST_USER_IDS = frozenset({
        "anon",           # 默认匿名用户 (command-line / 未登录)
        "patch-test",     # 补丁测试套件 (test_phase*)
        "smoke-correct",  # 早期冒烟 /correct 测试
        "smoke-correct2", # 同上, 多次执行
        "dbg",            # debug 模式记录
        "e2e",            # 端到端测试
        "bootstrap",      # seed bootstrap 阶段的伪 user_id (add_seed 使用)
    })

    def __init__(self, redis_url: Optional[str] = None) -> None:
        self.redis_url = redis_url or os.environ.get("REDIS_URL", "redis://localhost:6379/0")
        self.redis = None
        if REDIS_AVAILABLE:
            try:
                self.redis = redis.from_url(self.redis_url, decode_responses=True)
                self.redis.ping()
                log.info(f"FeedbackStore connected to {self.redis_url}")
            except Exception as e:
                log.warning(f"FeedbackStore: Redis unavailable ({e}); disk-only mode")
                self.redis = None

    # ---- write API --------------------------------------------------

    def add(
        self,
        query: str,
        predicted_intent: str,
        correct_intent: str,
        confidence: float = 0.0,
        user_id: str = "anon",
        channel: str = "telegram",
        source: str = "user_feedback",
    ) -> Dict:
        """Record one labeled example. Returns the record (also persisted)."""
        corrected = (predicted_intent != correct_intent)
        record = {
            "ts": time.time(),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "query": query,
            "query_hash": hashlib.sha256(query.encode("utf-8", "ignore")).hexdigest()[:16],
            "predicted": predicted_intent,
            "correct": correct_intent,
            "corrected": corrected,
            "confidence": float(confidence),
            "user_id": str(user_id),
            "channel": channel,
            "source": source,
        }
        self._persist(record)
        return record

    def add_seed(self, query: str, intent: str, source: str = "seed") -> Dict:
        """Add a seed (bootstrap) example. predicted == correct, source='seed'."""
        return self.add(
            query=query, predicted_intent=intent, correct_intent=intent,
            confidence=1.0, source=source, user_id="bootstrap",
            channel="bootstrap",
        )

    def _persist(self, record: Dict) -> None:
        line = json.dumps(record, ensure_ascii=False)
        # Disk (append-only jsonl)
        try:
            with FEEDBACK_PATH.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception as e:
            log.warning(f"disk write failed: {e}")
        # Redis (set member + counters)
        if self.redis is not None:
            try:
                self.redis.sadd(self.REDIS_SET_KEY, line)
                pipe = self.redis.pipeline()
                pipe.hincrby(self.REDIS_STATS_KEY, "total", 1)
                pipe.hincrby(self.REDIS_STATS_KEY, "correct" if not record["corrected"] else "corrected", 1)
                pipe.hincrby(self.REDIS_COUNT_PREFIX + record["correct"], 1)
                pipe.execute()
            except Exception as e:
                log.debug(f"redis write failed: {e}")

    # ---- read API ---------------------------------------------------

    def load_all(self) -> List[Dict]:
        """Load every example from disk (durable)."""
        if not FEEDBACK_PATH.exists():
            return []
        out: List[Dict] = []
        with FEEDBACK_PATH.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    def iter_examples(self) -> Iterable[Dict]:
        """Yield examples from disk (streaming)."""
        if not FEEDBACK_PATH.exists():
            return
        with FEEDBACK_PATH.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue

    def count_by_intent(self) -> Dict[str, int]:
        if self.redis is not None:
            try:
                keys = self.redis.keys(self.REDIS_COUNT_PREFIX + "*")
                out = {}
                for k in keys:
                    intent = k.split(":", 3)[-1]
                    out[intent] = int(self.redis.get(k) or 0)
                return out
            except Exception:
                pass
        # Fallback: derive from disk
        counts: Dict[str, int] = {}
        for rec in self.iter_examples():
            counts[rec["correct"]] = counts.get(rec["correct"], 0) + 1
        return counts

    def stats(self) -> Dict:
        if self.redis is not None:
            try:
                raw = self.redis.hgetall(self.REDIS_STATS_KEY) or {}
                total = int(raw.get("total", 0))
                corrected = int(raw.get("corrected", 0))
                correct = int(raw.get("correct", 0))
                # [Phase 1] Redis 路径不感知 source, 回退到 disk 分桶; 红环补字段:
                disk_stats = self._stats_from_disk()
                return {
                    "total": total,
                    "correct": correct,
                    "corrected": corrected,
                    "accuracy": (correct / total) if total else 0.0,
                    "by_intent": self.count_by_intent(),
                    # [Phase 1] 真实准确率 (剔 seed), 源分桶
                    "accuracy_user_only": disk_stats["accuracy_user_only"],
                    "by_source": disk_stats["by_source"],
                    "n_user_only": disk_stats["n_user_only"],
                    # [Phase 2 U3] confusion matrix 复用 disk_stats 计算结果
                    "confusion_top": disk_stats.get("confusion_top", []),
                    "confusion_total_pairs": disk_stats.get("confusion_total_pairs", 0),
                    # [Phase 3 V2] 真实生产用户 KPI (再剔测试 user_id)
                    "accuracy_real_user": disk_stats.get("accuracy_real_user", 0.0),
                    "n_real_user": disk_stats.get("n_real_user", 0),
                    "confusion_real_top": disk_stats.get("confusion_real_top", []),
                    "confusion_real_total_pairs": disk_stats.get("confusion_real_total_pairs", 0),
                }
            except Exception:
                pass
        # Fallback (disk-only)
        return self._stats_from_disk()

    def _stats_from_disk(self) -> Dict:
        """[Phase 1] 磁盘全量统计, 按 source 分桶 + 计算真实准确率 (剔 seed)。

        [Phase 3 V2] 新增 accuracy_real_user:
          - 在 accuracy_user_only (剔 seed/history_rule) 基础上,
            再剔 user_id ∈ TEST_USER_IDS 的记录 (smoke 测试/调试/端到端/匿名),
            得到"真实生产用户"的准确率, 这是 /router_stats 的核心 KPI。
          - 同时计算 confusion_real_top (只在 real-user 上统计混淆矩阵),
            让运维看到的是真实信号, 不是测试噪声。
        """
        records = self.load_all()
        total = len(records)
        corrected = sum(1 for r in records if r.get("corrected"))
        correct = total - corrected
        by_intent: Dict[str, int] = {}
        by_source: Dict[str, int] = {}
        # 剔 seed/history_rule (bootstrap): 这些不参与真实准确率
        user_only_total = 0
        user_only_correct = 0
        # [Phase 3 V2] 真实用户准确率 — 再剔测试流量
        real_total = 0
        real_correct = 0
        # [Phase 2 U3] 混淆矩阵: 只统计被纠正的样本, predicted → correct → count
        # 让 /router_stats 能看出 "ML 把 X 错判成了什么" 的具体分布
        confusion: Dict[str, Dict[str, int]] = {}
        confusion_real: Dict[str, Dict[str, int]] = {}
        for r in records:
            # 兼容旧 schema (recovery seed 用 query_hash/intent/feedback, 无 correct 字段)
            intent_label = r.get("correct") or r.get("intent") or "<unknown>"
            by_intent[intent_label] = by_intent.get(intent_label, 0) + 1
            src = r.get("source", "unknown")
            by_source[src] = by_source.get(src, 0) + 1
            if src not in ("seed", "history_rule"):
                user_only_total += 1
                if not r.get("corrected"):
                    user_only_correct += 1
                # [Phase 3 V2] real-user 桶: 排除测试 user_id
                uid = str(r.get("user_id", "") or "")
                if uid and uid not in self.TEST_USER_IDS:
                    real_total += 1
                    if not r.get("corrected"):
                        real_correct += 1
                    if r.get("corrected"):
                        pred = r.get("predicted") or "<unknown>"
                        corr = r.get("correct") or "<unknown>"
                        if pred != corr:
                            confusion_real.setdefault(pred, {})
                            confusion_real[pred][corr] = confusion_real[pred].get(corr, 0) + 1
                # 仅记录真实流量的误分类 (剔 seed, seed 100% 自检通过不算信号)
                if r.get("corrected"):
                    pred = r.get("predicted") or "<unknown>"
                    corr = r.get("correct") or "<unknown>"
                    if pred != corr:
                        confusion.setdefault(pred, {})
                        confusion[pred][corr] = confusion[pred].get(corr, 0) + 1
        # 拍平排序: top-8 误分类对, 便于直接展示
        flat: List[Dict[str, Any]] = []
        for pred, m in confusion.items():
            for corr, cnt in m.items():
                flat.append({"predicted": pred, "correct": corr, "count": cnt})
        flat.sort(key=lambda x: -x["count"])
        # [Phase 3 V2] real-user confusion
        flat_real: List[Dict[str, Any]] = []
        for pred, m in confusion_real.items():
            for corr, cnt in m.items():
                flat_real.append({"predicted": pred, "correct": corr, "count": cnt})
        flat_real.sort(key=lambda x: -x["count"])
        return {
            "total": total,
            "correct": correct,
            "corrected": corrected,
            "accuracy": (correct / total) if total else 0.0,
            "by_intent": by_intent,
            "by_source": by_source,
            "accuracy_user_only": (user_only_correct / user_only_total) if user_only_total else 0.0,
            "n_user_only": user_only_total,
            # [Phase 3 V2] 真实生产用户 KPI
            "accuracy_real_user": (real_correct / real_total) if real_total else 0.0,
            "n_real_user": real_total,
            "confusion_top": flat[:8],          # [Phase 2 U3]
            "confusion_total_pairs": len(flat),  # [Phase 2 U3] 共有多少种误分类组合
            # [Phase 3 V2] 真实用户混淆矩阵
            "confusion_real_top": flat_real[:8],
            "confusion_real_total_pairs": len(flat_real),
        }

    def n_examples(self) -> int:
        if self.redis is not None:
            try:
                v = self.redis.hget(self.REDIS_STATS_KEY, "total")
                if v is not None:
                    return int(v)
            except Exception:
                pass
        return len(self.load_all())

    def clear(self) -> None:
        """Hard reset (use with care)."""
        if FEEDBACK_PATH.exists():
            FEEDBACK_PATH.unlink()
        if self.redis is not None:
            try:
                pipe = self.redis.pipeline()
                pipe.delete(self.REDIS_SET_KEY)
                pipe.delete(self.REDIS_STATS_KEY)
                for k in self.redis.keys(self.REDIS_COUNT_PREFIX + "*"):
                    pipe.delete(k)
                pipe.execute()
            except Exception:
                pass


# ---- CLI --------------------------------------------------------------

def _cmd_stats(_args):
    fs = FeedbackStore()
    s = fs.stats()
    print(json.dumps(s, indent=2, ensure_ascii=False))


def _cmd_dump(args):
    fs = FeedbackStore()
    records = fs.load_all()
    print(f"{len(records)} records (showing last {args.limit}):")
    for r in records[-args.limit:]:
        q = r["query"][:60]
        mark = "❌" if r["corrected"] else "✅"
        print(f"  {mark} {r['correct']:14s}  pred={r['predicted']:14s}  "
              f"'{q}'  ({r['source']})")


def _cmd_clear(_args):
    fs = FeedbackStore()
    fs.clear()
    print("feedback store cleared")


def main():
    import argparse
    p = argparse.ArgumentParser(description="Feedback store CLI")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stats", help="show stats").set_defaults(func=_cmd_stats)
    p2 = sub.add_parser("dump", help="dump recent records")
    p2.add_argument("--limit", type=int, default=20)
    p2.set_defaults(func=_cmd_dump)
    sub.add_parser("clear", help="clear all records").set_defaults(func=_cmd_clear)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args.func(args)


if __name__ == "__main__":
    main()