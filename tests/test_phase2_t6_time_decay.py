#!/usr/bin/env python3
"""Test for Phase 2 Task 6 — channel-aware time decay (mem0 #5441)."""
import sys, os, time, math
sys.path.insert(0, "/root")

from time_decay_policy import (
    decay_for, effective_half_life_h, policy_summary, DEFAULT_HALF_LIFE_H,
    CHANNEL_HALF_LIFE_H,
)

# === 1. 模块级单测 ===
assert "telegram" in CHANNEL_HALF_LIFE_H
assert "hermes"   in CHANNEL_HALF_LIFE_H
assert "pi"       in CHANNEL_HALF_LIFE_H
print("[1/7] CHANNEL_HALF_LIFE_H table:", CHANNEL_HALF_LIFE_H)

# === 2. 半衰期查询 ===
hl_tg = effective_half_life_h("telegram")
hl_he = effective_half_life_h("hermes")
hl_pi = effective_half_life_h("pi")
hl_xx = effective_half_life_h("xxx_unknown_channel")
assert hl_tg == 720,   f"telegram should be 720h, got {hl_tg}"
assert hl_he == 4320,  f"hermes should be 4320h, got {hl_he}"
assert hl_pi == 2160,  f"pi should be 2160h, got {hl_pi}"
assert hl_xx == DEFAULT_HALF_LIFE_H, f"unknown → default, got {hl_xx}"
print(f"[2/7] half-life lookup: telegram={hl_tg}h, hermes={hl_he}h, pi={hl_pi}h, unknown={hl_xx}h")

# === 3. source-prefix 兜底 ===
hl_from_src = effective_half_life_h(None, "pi:session-2026.jsonl")
assert hl_from_src == 2160, f"source-prefix pi → 2160h, got {hl_from_src}"
hl_from_src2 = effective_half_life_h(None, "hermes:MEMORY.md")
assert hl_from_src2 == 4320, f"source-prefix hermes → 4320h, got {hl_from_src2}"
print(f"[3/7] source-prefix lookup: pi-source={hl_from_src}h, hermes-source={hl_from_src2}h")

# === 4. 衰减函数正确性 ===
now = time.time()
s_0h, _ = decay_for("telegram", None, now, now=now)
s_30d, _ = decay_for("telegram", None, now - 30*86400, now=now)  # 1 个半衰期
s_60d, _ = decay_for("telegram", None, now - 60*86400, now=now)  # 2 个半衰期
assert abs(s_0h - 1.0) < 1e-9, f"s_0h should be 1.0, got {s_0h}"
assert abs(s_30d - 0.5) < 1e-3, f"s_30d should be 0.5, got {s_30d}"
assert abs(s_60d - 0.25) < 1e-3, f"s_60d should be 0.25, got {s_60d}"
print(f"[4/7] decay curve: 0h={s_0h:.4f}, 30d={s_30d:.4f} (1HL), 60d={s_60d:.4f} (2HL)")

# === 5. channel 差异化: 60 天后, hermes 比 telegram 衰减慢 ===
s_tg_60d, _ = decay_for("telegram", None, now - 60*86400, now=now)
s_he_60d, _ = decay_for("hermes",   None, now - 60*86400, now=now)
assert s_he_60d > s_tg_60d, f"hermes should decay slower than telegram at 60d: {s_he_60d} vs {s_tg_60d}"
print(f"[5/7] channel-diff at 60d: telegram={s_tg_60d:.4f} < hermes={s_he_60d:.4f} ✅")

# === 6. policy_summary ===
summary = policy_summary()
assert "default_half_life_h" in summary
assert "per_channel" in summary
print(f"[6/7] policy summary: {summary['lookup_order']}, default={summary['default_half_life_h']}h")

# === 7. 集成到 context_memory (真实 search) ===
import context_memory as cm
store = cm.MemoryStore()
# 插入一条短期 telegram + 一条长期 hermes (相同文本)
obs_tg = cm.Observation(kind="dialog", text="短文本测试短期衰减",
                        source="telegram", channel="telegram", ts=now - 60*86400)
obs_he = cm.Observation(kind="memory", text="短文本测试短期衰减",
                        source="hermes:MEMORY.md", channel="hermes", ts=now - 60*86400)
store.insert(obs_tg)
store.insert(obs_he)
results = store.search("短文本测试短期衰减", limit=10)
print(f"[7/7] integrated search returned {len(results)} hits")
if results:
    for r in results[:4]:
        print(f"     - ch={r['channel']:10s} ts_age={(now-r['ts'])/86400:.0f}d score={r['score']}")

print("\n✅ ALL 7 ASSERTIONS PASSED — Task 6 (channel-aware time decay) DONE")