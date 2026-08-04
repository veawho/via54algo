#!/usr/bin/env python3
"""Test for Phase 2 Task 7 — LanceDB embedder auto-selection."""
import sys, os, json, time
sys.path.insert(0, "/root")

from lancedb_embedder_selector import (
    EmbedderSelector, RecallStat, Choice, get_selector, CHOICE_FILE,
    WINDOW_SIZE, SWITCH_THRESHOLD, MIN_HITS_FOR_DECISION,
)

# === 1. 单测: Choice dataclass ===
c = Choice(primary="qwen3", reason="default", ts=time.time())
assert c.primary == "qwen3"
print(f"[1/8] Choice dataclass OK: primary={c.primary}")

# === 2. 单测: 窗口初始化 + 初始决策 ===
# 先重置 CHOICE_FILE (避免历史状态污染)
import json as _j
import time as _t
from dataclasses import asdict as _a
from lancedb_embedder_selector import Choice as _C, CHOICE_FILE as _CF
_CF.write_text(_j.dumps(_a(_C(primary="qwen3", reason="default", ts=_t.time())), ensure_ascii=False, indent=2))
sel = EmbedderSelector()
assert sel.choice().primary == "qwen3", f"default should be qwen3, got {sel.choice().primary}"
assert sel.choice().reason == "default"
print(f"[2/8] default choice: {sel.choice().primary} ({sel.choice().reason})")

# === 3. observe(): 主路强 → 不切换 ===
for i in range(10):
    s = sel.observe(primary_hits=3, primary_avg_cos=0.50,
                     secondary_hits=2, secondary_avg_cos=0.42)
assert sel.choice().primary == "qwen3", f"primary stays qwen3, got {sel.choice().primary}"
print(f"[3/8] 10× primary-strong → stay qwen3 ✅")

# === 4. observe(): 副路显著胜出 → 切换 ===
for i in range(20):
    s = sel.observe(primary_hits=1, primary_avg_cos=0.40,
                     secondary_hits=4, secondary_avg_cos=0.55)
assert sel.choice().primary == "bge-large-zh", f"expected switch, got {sel.choice().primary}"
print(f"[4/8] 20× secondary-strong → switched to {sel.choice().primary} ✅")

# === 5. 决策历史 ===
choice = sel.choice()
assert len(choice.history) >= 1, "history should record the switch"
last = choice.history[-1]
assert last["from"] == "qwen3" and last["to"] == "bge-large-zh"
print(f"[5/8] history records: {last['from']} → {last['to']} ({last['reason'][:60]}...)")

# === 6. stats() 输出格式 ===
stats = sel.stats()
assert "window_n" in stats and "current_primary" in stats
print(f"[6/8] stats(): window_n={stats['window_n']}, primary={stats['current_primary']}, "
      f"switches={stats['total_switches']}")

# === 7. 持久化验证 ===
assert CHOICE_FILE.exists(), "choice file should be persisted"
raw = json.loads(CHOICE_FILE.read_text())
assert raw["primary"] == "bge-large-zh"
assert raw["switches"] >= 1
print(f"[7/8] persisted to {CHOICE_FILE}: primary={raw['primary']}, switches={raw['switches']}")

# === 8. 重启 → 恢复决策 ===
sel2 = EmbedderSelector()
assert sel2.choice().primary == "bge-large-zh", f"reload failed, got {sel2.choice().primary}"
print(f"[8/8] reload persisted choice: {sel2.choice().primary} ✅")

# === 9. 集成 semantic_bridge (静态检查) ===
import semantic_bridge
import inspect
src = inspect.getsource(semantic_bridge.SemanticBridge.recall)
assert "lancedb_embedder_selector" in src, "selector must be wired in"
assert "_sel_choice" in src
print(f"[9/9] semantic_bridge.recall() integrates selector ✅")

# 还原状态: 把 choice 改回 qwen3 (清理测试副作用)
import lancedb_embedder_selector as les
les._singleton = None
sel_reset = EmbedderSelector()
sel_reset._choice = Choice(primary="qwen3", reason="test-reset", ts=time.time())
sel_reset._persist()
print(f"\n✅ ALL 9 ASSERTIONS PASSED — Task 7 (embedder auto-selector) DONE")
print(f"   (test side-effect cleaned: choice reset to qwen3)")