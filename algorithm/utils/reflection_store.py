#!/usr/bin/env python3
"""G2: Self-Reflection Memory — durable store for failed-action lessons.

Why this exists (vs Reflexion's full memory layer):
    - Reflexion (Shinn et al. 2023) maintains three stores: Actor parameters,
      Evaluator signals, and Self-Reflection textual memory with semantic
      retrieval. We are a Telegram bot; we have neither the training-loop
      hooks nor the embedding index to do full semantic recall cheaply.
    - We CAN capture what Reflexion's reflection memory actually does for
      us: surface "last time we tried <X>, it failed because <Y>, next
      time try <Z>" to the decider. For three concrete benefits:
        1. Same-intent repeat failures get reduced (avoidance-from-history).
        2. Cross-session lessons: user reports a bug, fixes ship, next
           session the bot "remembers" what worked.
        3. Auditability: every reflection is human-readable on disk.
    - The store is JSONL append-only (one line = one reflection). Reads
      use jaccard-token overlap (faster, no embeddings) plus optional
      intent exact match boost. Sufficient for the "did this happen
      recently?" question that dominates real routing.

Design constraints:
    - Best-effort, never-block. A failing write logs and returns False.
    - Single-process safe via RLock (the agent loop is single-threaded
      per state, but EventCaptor / metrics may share the file).
    - Bounded disk growth: default cap 2000 lines per file, oldest pruned.
    - Schema is forward-compatible: extra fields go into meta (JSON).

Surface:
    add(int             intent, kind, error, suggestion, *, channel, user_id,
        message, plan_step, attempt)     -> bool   # dedup-gated
    query(intent, message, k=3, *, channel=None) -> List[Dict]
        # returns k most-recent matching reflections, newest first
    stats()                             -> Dict   # counters for /status
"""
from __future__ import annotations

import json
import os
import time
import logging
import threading
from pathlib import Path
from typing import Optional, Dict, List, Tuple, Iterable

# Cross-platform safe path
try:
    from platform_paths import DATA_DIR as _PP_DATA_DIR, bootstrap_algorithm_path
    bootstrap_algorithm_path()
except ImportError:
    _PP_DATA_DIR = Path("/root/data")

log = logging.getLogger("reflection-store")

REFLECTION_DIR = None  # resolved lazily in _resolve_path() so env
                     # overrides (REFLECTION_DIR=tmp/...) work even after
                     # import. Tests rely on this.

REFLECTION_PATH = None  # resolved lazily; see _resolve_path()

MAX_LINES_DEFAULT = 2000


def _resolve_path() -> Path:
    """Lazy path resolver — reads REFLECTION_DIR env at call time."""
    base = Path(os.environ.get(
        "REFLECTION_DIR", str(_PP_DATA_DIR / "reflections")))
    base.mkdir(parents=True, exist_ok=True)
    return base / "reflections.jsonl"


def _max_lines() -> int:
    return int(os.environ.get("REFLECTION_MAX_LINES",
                              str(MAX_LINES_DEFAULT)))


# ---------------------------------------------------------------------------
# Cheap, stable tokenizers for jaccard-overlap recall
# ---------------------------------------------------------------------------
def _tokens(text: str) -> List[str]:
    """Word tokens, lowercased, with CJK bigram fallback.

    - ASCII: split on whitespace + punctuation, drop <2-char tokens.
    - CJK:   adjacent-character bigrams (mirrors context_memory.cjk_bigram
             but without joining to a string — we want a set of tokens).
    Returns a list (preserving duplicates for jaccard denom correctness
    is not the goal; we use set() at the call site).
    """
    if not text:
        return []
    out: List[str] = []
    # ASCII pass
    cur = []
    for ch in text.lower():
        if ch.isascii() and (ch.isalnum() or ch == "_"):
            cur.append(ch)
        else:
            if cur:
                tok = "".join(cur)
                if len(tok) > 1:
                    out.append(tok)
                cur = []
    if cur:
        tok = "".join(cur)
        if len(tok) > 1:
            out.append(tok)
    # CJK bigram pass — only triggers if any non-ASCII char present
    if any(ord(c) > 127 for c in text):
        cjk_chars = [c for c in text if ord(c) > 127]
        for i in range(len(cjk_chars) - 1):
            out.append(cjk_chars[i] + cjk_chars[i + 1])
    return out


def _jaccard(a: List[str], b: List[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    union = len(sa | sb)
    return inter / union if union else 0.0


# ---------------------------------------------------------------------------
# The store itself
# ---------------------------------------------------------------------------
class ReflectionStore:
    """Append-only JSONL store with jaccard-tok recall."""

    def __init__(self, path: Optional[Path] = None):
        # Lazy-resolve so test isolation (REFLECTION_DIR=tmpdir) works
        # across reset+rebuild cycles.
        self.path = Path(path) if path is not None else _resolve_path()
        self._lock = threading.RLock()
        # Cache hot load of recent lines for fast query. We keep the last
        # 200 in memory (more than enough for k=3 jaccard recall).
        self._cache: List[Dict] = []
        self._loaded = False

    # ---- lifecycle ----
    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            cap = _max_lines()
            try:
                if self.path.exists():
                    lines = self.path.read_text(encoding="utf-8", errors="replace").splitlines()
                    tail = lines[-cap:] if len(lines) > cap else lines
                    parsed = []
                    for ln in tail:
                        ln = ln.strip()
                        if not ln:
                            continue
                        try:
                            obj = json.loads(ln)
                            if isinstance(obj, dict):
                                obj.setdefault("ts", 0.0)
                                obj.setdefault("intent", "")
                                obj.setdefault("kind", "error")
                                obj.setdefault("error", "")
                                obj.setdefault("suggestion", "")
                                obj.setdefault("message", "")
                                parsed.append(obj)
                        except (ValueError, TypeError):
                            continue  # skip corrupt lines
                    self._cache = parsed
                self._loaded = True
            except Exception as e:
                log.warning("ReflectionStore load failed (fail-open): %s", e)
                self._cache = []
                self._loaded = True

    def _maybe_prune(self) -> None:
        """Cap disk growth by trimming to the most recent MAX_LINES."""
        cap = _max_lines()
        if cap <= 0:
            return
        if not self.path.exists():
            return
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
            if len(lines) > cap:
                kept = lines[-cap:]
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
                tmp.replace(self.path)
        except Exception as e:
            log.warning("ReflectionStore prune failed (ignored): %s", e)

    # ---- write ----
    def add(
        self,
        *,
        intent: str,
        kind: str,
        error: str,
        suggestion: str,
        message: str = "",
        plan_step: Optional[str] = None,
        attempt: int = 0,
        channel: str = "",
        user_id: str = "",
    ) -> bool:
        """Append one reflection. Returns True if written, False on dedup / error."""
        if not error and not suggestion:
            return False  # nothing useful to remember
        self._ensure_loaded()
        with self._lock:
            rec = {
                "ts": time.time(),
                "intent": (intent or "")[:64],
                "kind": (kind or "error")[:32],
                "error": (error or "")[:400],
                "suggestion": (suggestion or "")[:400],
                "message": (message or "")[:400],
                "plan_step": (plan_step or "")[:200] if plan_step else None,
                "attempt": int(max(0, attempt)),
                "channel": (channel or "")[:32],
                "user_id": (user_id or "")[:64],
            }
            # Dedup: skip if same (intent, error, suggestion) already in cache
            sig = (rec["intent"], rec["kind"], rec["error"], rec["suggestion"])
            for prev in reversed(self._cache[-50:]):
                if (prev.get("intent", ""), prev.get("kind", ""),
                        prev.get("error", ""), prev.get("suggestion", "")) == sig:
                    return False
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except Exception as e:
                log.warning("ReflectionStore append failed: %s", e)
                return False
            self._cache.append(rec)
            # Cap cache to keep query cheap
            if len(self._cache) > 512:
                self._cache = self._cache[-512:]
            # Best-effort background-style prune (sync, but cheap)
            self._maybe_prune()
            return True

    # ---- read ----
    def query(
        self,
        intent: str,
        message: str,
        k: int = 3,
        *,
        channel: Optional[str] = None,
    ) -> List[Dict]:
        """Return up to k relevant reflections, newest-first.

        Scoring: jaccard(message tokens ∩ prev.message tokens) +
                 0.3 if intent matches exactly +
                 recency decay (small bonus for newer entries).
        Returns: list of reflection dicts (with a "_score" key added).
        """
        self._ensure_loaded()
        msg_tokens = _tokens(message or "")
        if not msg_tokens and not intent:
            return []
        with self._lock:
            scored: List[Tuple[float, Dict]] = []
            now = time.time()
            for prev in self._cache:
                if channel and prev.get("channel") and prev["channel"] != channel:
                    # Skip other-channel noise unless score is very high.
                    # We don't drop outright — sometimes the lesson is portable.
                    pass
                sim = _jaccard(msg_tokens, _tokens(prev.get("message", "")))
                # Intent-match boost
                if intent and prev.get("intent") == intent:
                    sim += 0.3
                # Tiny recency bonus (≤0.1)
                age_h = max(0.0, (now - float(prev.get("ts", 0))) / 3600.0)
                sim += max(0.0, 0.1 - 0.001 * age_h)
                if sim <= 0.05:
                    continue
                out = dict(prev)
                out["_score"] = round(sim, 4)
                scored.append((sim, out))
            # Sort by score desc, then by ts desc (newest as tiebreak)
            scored.sort(key=lambda x: (-x[0], -float(x[1].get("ts", 0))))
            return [r for _, r in scored[: max(1, int(k))]]

    # ---- introspection ----
    def stats(self) -> Dict:
        self._ensure_loaded()
        with self._lock:
            by_intent: Dict[str, int] = {}
            for r in self._cache:
                by_intent[r.get("intent", "")] = by_intent.get(r.get("intent", ""), 0) + 1
            return {
                "total": len(self._cache),
                "by_intent": by_intent,
                "path": str(self.path),
                "max_lines": _max_lines(),
            }


# ---------------------------------------------------------------------------
# Module-level singleton (mirrors get_cm pattern in context_memory.py)
# ---------------------------------------------------------------------------
_instance: Optional["ReflectionStore"] = None
_inst_lock = threading.Lock()


def get_reflection_store() -> Optional[ReflectionStore]:
    """Return process-wide singleton, or None on catastrophic failure."""
    global _instance
    if _instance is not None:
        return _instance
    with _inst_lock:
        if _instance is None:
            try:
                _instance = ReflectionStore()
            except Exception as e:
                log.warning("ReflectionStore ctor failed: %s", e)
                return None
    return _instance


def reset_for_tests(delete_file: bool = True) -> None:
    """Clear singleton + (optionally) delete on-disk file.

    Args:
      delete_file: when True (default), also unlinks both the live
        instance path and the lazy-default path — used for
        per-test isolation. Pass False to keep persisted data alive
        across reset (used by Test 8 to verify cold-load roundtrip).
    """
    global _instance
    with _inst_lock:
        if _instance is not None:
            _instance._loaded = False
            _instance._cache = []
            if delete_file:
                try:
                    if _instance.path.exists():
                        _instance.path.unlink()
                except Exception:
                    pass
        _instance = None
        if delete_file:
            try:
                default_path = _resolve_path()
                if default_path.exists():
                    default_path.unlink()
            except Exception:
                pass
