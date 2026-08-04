#!/usr/bin/env python3
"""LanceDB 双 embedder 自动选优 (Phase 2 Task 7).

机制:
1. 每次 recall() 调用后, 收集两路命中统计 (命中数 + 平均 cos)
2. 滑动窗口统计最近 N 次 (默认 50), 计算两路 avg_cos / hit_rate
3. 决策: 若副路 avg_cos 显著高于主路 (>1.10×) 且 hit_rate 也不差 → 下次自动把副路当主路用
4. 决策结果持久化到 /root/data/lancedb_embedder_choice.json
5. 启动时读取上次决策, 应用到 SemanticBridge

关键点:
- 不替换 semantic_bridge.py (保持向后兼容), 通过 Selector.decide() 提供 hint
- Selector 提供 observe(recall_stats) → next_pick() 接口
- 默认: 选 Qwen3 (primary); 副路胜出后切到 bge-large-zh
"""
from __future__ import annotations
import os
from pathlib import Path

# ── 跨平台路径引导 ──
try:
    from platform_paths import DATA_DIR as _PP_DATA_DIR
except ImportError:
    _PP_DATA_DIR = Path("/root/data")

import json
import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Deque, Dict, List, Optional

log = logging.getLogger("ctxmem.embedder-selector")

CHOICE_FILE = Path(os.environ.get(
    "CTXMEM_EMBEDDER_CHOICE", str(_PP_DATA_DIR / "lancedb_embedder_choice.json")
))

# === 可调阈值 (env 可覆盖) ===
WINDOW_SIZE = int(os.environ.get("CTXMEM_EMB_WINDOW", "50"))         # 滑动窗口
SWITCH_THRESHOLD = float(os.environ.get("CTXMEM_EMB_SWITCH", "1.10"))  # 副/主 > 1.10 才切
MIN_HITS_FOR_DECISION = int(os.environ.get("CTXMEM_EMB_MIN_HITS", "5"))  # 至少 5 次有命中才决策
PERSIST_EVERY = int(os.environ.get("CTXMEM_EMB_PERSIST", "10"))       # 每 10 次 observe 落盘


@dataclass
class RecallStat:
    """One observation: 两路各自的命中数 + 平均 cos."""
    ts: float
    primary_hits: int
    primary_avg_cos: float
    secondary_hits: int
    secondary_avg_cos: float

    @property
    def total_hits(self) -> int:
        return self.primary_hits + self.secondary_hits


@dataclass
class Choice:
    """Decision: which embedder to use as PRIMARY."""
    primary: str = "qwen3"   # 默认 qwen3
    reason: str = "default"
    ts: float = 0.0
    decisions: int = 0       # 累计决策次数
    switches: int = 0        # 累计切换次数
    history: List[Dict] = field(default_factory=list)  # 最近 5 次决策


class EmbedderSelector:
    """Track recall stats → decide primary embedder → persist.

    用法:
        sel = EmbedderSelector()
        stats = sel.observe(primary_hits=3, primary_avg_cos=0.45,
                             secondary_hits=5, secondary_avg_cos=0.52)
        if stats.should_switch:
            apply_choice(sel.choice())
    """

    def __init__(self, window_size: int = WINDOW_SIZE,
                 switch_threshold: float = SWITCH_THRESHOLD,
                 min_hits: int = MIN_HITS_FOR_DECISION,
                 choice_file: Path = CHOICE_FILE):
        self.window_size = window_size
        self.switch_threshold = switch_threshold
        self.min_hits = min_hits
        self.choice_file = choice_file
        self._window: Deque[RecallStat] = deque(maxlen=window_size)
        self._lock = threading.RLock()
        self._observe_count = 0
        self._choice = self._load()

    # ---- 持久化 ----
    def _load(self) -> Choice:
        if self.choice_file.exists():
            try:
                raw = json.loads(self.choice_file.read_text())
                c = Choice(
                    primary=raw.get("primary", "qwen3"),
                    reason=raw.get("reason", "default"),
                    ts=raw.get("ts", 0.0),
                    decisions=raw.get("decisions", 0),
                    switches=raw.get("switches", 0),
                    history=raw.get("history", [])[-5:],
                )
                log.info("loaded embedder choice: primary=%s (reason=%s)",
                         c.primary, c.reason)
                return c
            except Exception as e:
                log.warning("failed to load choice (%s); using default", e)
        return Choice()

    def _persist(self) -> None:
        try:
            self.choice_file.parent.mkdir(parents=True, exist_ok=True)
            self.choice_file.write_text(json.dumps(asdict(self._choice), ensure_ascii=False, indent=2))
        except Exception as e:
            log.warning("failed to persist choice (fail-open): %s", e)

    # ---- 观察一次召回 ----
    def observe(self, primary_hits: int, primary_avg_cos: float,
                secondary_hits: int, secondary_avg_cos: float) -> Dict:
        """Record one recall; return stats with decision recommendation.

        Returns dict: {window_n, primary_avg, secondary_avg,
                       should_switch, suggested_primary, reason}
        """
        stat = RecallStat(
            ts=time.time(),
            primary_hits=primary_hits, primary_avg_cos=primary_avg_cos,
            secondary_hits=secondary_hits, secondary_avg_cos=secondary_avg_cos,
        )
        with self._lock:
            self._window.append(stat)
            self._observe_count += 1
            stats = self._aggregate()
            stats["should_switch"] = self._should_switch(stats)
            if stats["should_switch"]:
                stats["suggested_primary"] = "bge-large-zh" if self._choice.primary == "qwen3" else "qwen3"
                stats["reason"] = (
                    f"secondary avg_cos {stats['secondary_avg']:.3f} > "
                    f"primary {stats['primary_avg']:.3f} × {self.switch_threshold:.2f}"
                )
            else:
                stats["suggested_primary"] = self._choice.primary
                stats["reason"] = (
                    f"primary avg_cos {stats['primary_avg']:.3f} ≥ "
                    f"secondary {stats['secondary_avg']:.3f} × {self.switch_threshold:.2f}"
                )
            # 周期性落盘 + 触发切换
            if self._observe_count % PERSIST_EVERY == 0:
                self._persist()
            if stats["should_switch"]:
                self._apply(stats["suggested_primary"], stats["reason"])
        return stats

    def _aggregate(self) -> Dict:
        """Aggregate window → avg cos & hit rate per path."""
        if not self._window:
            return {"window_n": 0, "primary_avg": 0.0, "secondary_avg": 0.0,
                    "primary_hits_total": 0, "secondary_hits_total": 0}
        # 加权平均: cos × hits / total_hits (无命中则跳过)
        p_num = p_den = s_num = s_den = 0
        for s in self._window:
            if s.primary_hits > 0:
                p_num += s.primary_avg_cos * s.primary_hits
                p_den += s.primary_hits
            if s.secondary_hits > 0:
                s_num += s.secondary_avg_cos * s.secondary_hits
                s_den += s.secondary_hits
        return {
            "window_n": len(self._window),
            "primary_avg":   round(p_num / p_den, 4) if p_den > 0 else 0.0,
            "secondary_avg": round(s_num / s_den, 4) if s_den > 0 else 0.0,
            "primary_hits_total":   sum(s.primary_hits   for s in self._window),
            "secondary_hits_total": sum(s.secondary_hits for s in self._window),
        }

    def _should_switch(self, stats: Dict) -> bool:
        if stats["window_n"] < self.min_hits:
            return False
        if stats["primary_avg"] <= 0 or stats["secondary_avg"] <= 0:
            return False
        # 副路 avg_cos 比主路高 (且超阈值) → 切换
        ratio = stats["secondary_avg"] / stats["primary_avg"]
        return ratio >= self.switch_threshold

    def _apply(self, new_primary: str, reason: str) -> None:
        if new_primary == self._choice.primary:
            return
        old = self._choice.primary
        self._choice.primary = new_primary
        self._choice.reason = reason
        self._choice.ts = time.time()
        self._choice.decisions += 1
        self._choice.switches += 1
        self._choice.history.append({
            "ts": self._choice.ts, "from": old, "to": new_primary, "reason": reason,
        })
        self._choice.history = self._choice.history[-5:]
        log.info("embedder switched: %s → %s (%s)", old, new_primary, reason)
        self._persist()

    def choice(self) -> Choice:
        """Return current choice (read-only snapshot)."""
        return self._choice

    def stats(self) -> Dict:
        """Return current window stats + choice (for /stats)."""
        with self._lock:
            agg = self._aggregate()
            agg["current_primary"] = self._choice.primary
            agg["choice_reason"] = self._choice.reason
            agg["total_decisions"] = self._choice.decisions
            agg["total_switches"] = self._choice.switches
            agg["history"] = self._choice.history
            return agg


# ---- 便捷 singleton ----
_singleton: Optional[EmbedderSelector] = None
_singleton_lock = threading.Lock()


def get_selector() -> EmbedderSelector:
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                _singleton = EmbedderSelector()
    return _singleton