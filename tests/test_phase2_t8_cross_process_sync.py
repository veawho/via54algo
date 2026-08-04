#!/usr/bin/env python3
"""Test for Phase 2 Task 8 — cross-process feedback sync via Redis."""
import sys, os, json, time
sys.path.insert(0, "/root")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

from feedback_store import FeedbackStore
from learnable_router import LearnableRouter

# === 1. 两个独立 FeedbackStore 进程模拟 (使用同一 Redis) ===
fs_a = FeedbackStore()
fs_b = FeedbackStore()
assert fs_a.redis is not None, "Redis must be available for this test"
assert fs_b.redis is not None
# 清空 Redis SET (避免测试间污染)
try:
    fs_a.redis.delete(fs_a.REDIS_SET_KEY)
except Exception:
    pass
print("[1/7] two FeedbackStore instances connected to same Redis ✅")

# === 2. 进程 A 写入 3 条 feedback (用 INTENT_LIST 中实际存在的 intent) ===
queries_a = [
    ("如何配置 redis 热缓存",   "code_review"),  # 看代码相关 → code_review
    ("修复 auth 鉴权 bug",      "multi_file_edit"),  # 改多文件 → multi_file_edit
    ("重构 user 模块",          "bulk_lint"),  # 大批量改动 → bulk_lint
]
for q, intent in queries_a:
    fs_a.add(query=q, predicted_intent="default", correct_intent=intent)
print(f"[2/7] process A wrote {len(queries_a)} feedback records to Redis")

# === 3. 进程 B 启动, 不调用 pull → 在线模型仍是默认 ===
# 进程 B 实例化 LearnableRouter
router_b = LearnableRouter()
print(f"[3/7] process B instantiated: seen_remote_keys={len(getattr(router_b, '_seen_remote_keys', set()))}")

# === 4. 进程 B 拉取进程 A 的反馈, 应用到自己的 online model ===
result = router_b.pull_remote_feedback()
assert result["pulled"] >= 3, f"expected ≥3, got {result['pulled']}"
assert result["applied"] >= 3, f"expected ≥3 applied, got {result['applied']}"
print(f"[4/7] process B pulled: pulled={result['pulled']}, applied={result['applied']}, "
      f"skipped={result['skipped']}")

# === 5. 第二次拉取应该全 skipped (去重生效) ===
result2 = router_b.pull_remote_feedback()
assert result2["applied"] == 0, f"second pull should apply 0, got {result2['applied']}"
assert result2["skipped"] >= 3, f"second pull should skip ≥3, got {result2['skipped']}"
print(f"[5/7] dedup OK: second pull applied=0, skipped={result2['skipped']}")

# === 6. 新进程 A 写入新记录, 进程 B 再拉 ===
fs_a.add(query="跑测试看 pass 没", predicted_intent="default", correct_intent="test_run")
result3 = router_b.pull_remote_feedback()
assert result3["applied"] >= 1, f"new record should apply ≥1, got {result3['applied']}"
print(f"[6/7] new feedback detected: applied={result3['applied']}")

# === 7. stats() 反映 seen_remote_keys ===
stats = router_b.stats()
assert "seen_remote_keys" in stats
assert stats["seen_remote_keys"] >= 4, f"seen should ≥4, got {stats['seen_remote_keys']}"
print(f"[7/7] stats.seen_remote_keys={stats['seen_remote_keys']} ✅")

# 清理
try:
    fs_a.redis.delete(fs_a.REDIS_SET_KEY)
except Exception:
    pass

print(f"\n✅ ALL 7 ASSERTIONS PASSED — Task 8 (cross-process sync) DONE")