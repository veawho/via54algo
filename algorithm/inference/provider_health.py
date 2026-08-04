#!/usr/bin/env python3
"""Provider health tracker — observes 429 / 5xx / network errors per provider.

Why: pi_pool already retries the fallback chain on transient errors, but if
sensenova is permanently rate-limited from this IP/account we waste the first
~2s of every request hitting it before falling through. This module:

  - Records every transient failure to an in-memory sliding window
  - Persists to /root/data/provider_health.jsonl so restarts don't lose state
  - Exposes is_provider_cooling_down(provider) so callers can short-circuit

Design constraints (2026-08-02):
  - Provider priority order in pi_pool is FROZEN (production safety contract).
    This module never reorders the chain. It only marks a provider as
    temporarily cooled so *new dispatches* can skip it (until cool-down ends).
  - User-explicit provider choices (via /model prefs) are NEVER overridden.
    Cooling down only affects the fallback chain candidates.
  - Persistence is best-effort; an unreadable file never breaks dispatch.

Cool-down policy:
  - Each 429 / 5xx / network failure increments a 5-minute sliding counter
  - Threshold: 3 failures in 5 minutes → cool-down for 60s
  - Any successful response clears that provider's counter immediately
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from typing import Dict, Optional

# === Public knobs (env-overridable) ===
_WINDOW_SEC = int(os.environ.get("PROVIDER_HEALTH_WINDOW_SEC", "300"))   # 5 min
_FAILURE_THRESHOLD = int(os.environ.get("PROVIDER_HEALTH_THRESHOLD", "3"))  # 3 fails
_COOLDOWN_SEC = int(os.environ.get("PROVIDER_HEALTH_COOLDOWN_SEC", "60"))  # 60s
_LOG_FILE = os.environ.get(
    "PROVIDER_HEALTH_LOG",
    "/root/data/provider_health.jsonl",
)

# === Transient error keywords (mirrors pi_pool._is_transient_error) ===
# NOTE: keep this set in sync with pi_pool._is_transient_error — these two
# functions together decide whether a failure triggers fallback (next
# provider in chain) AND whether the failing provider enters cooldown so
# future dispatches skip it. Without billing markers here, a 402 from
# minimax-cn would NOT enter cooldown and would be retried again on the
# next request — wasting the user-explicit slot.
#
# 2026-08-02 fix: worker-level timeouts (idle timeout / wall-clock timeout)
# must NOT count as provider failures — pi_pool deliberately does not
# advance the chain on them, and misclassifying them here would put a
# healthy provider into cooldown. Only socket/HTTP-level timeouts surface
# as econnreset / etimedout, which ARE included below.
_TRANSIENT_KEYWORDS = (
    "429", "rate limit", "too many requests", "overloaded",
    "capacity", "502", "503", "504", "bad gateway",
    "service unavailable", "connection reset", "connection refused",
    "socket hang up", "remoteprotocolerror", "server disconnected",
    "network error", "econnreset", "etimedout",
    # --- billing / quota (2026-08-02) ---
    "402", "insufficient balance", "insufficient credit", "insufficient funds",
    "payment required", "quota exceeded", "quota_exceeded", "quota limit",
    "billing", "out of credit", "balance exhausted", "credit exhausted",
)


def classify_error(error: str) -> Optional[str]:
    """Classify an error string. Return 'transient' | None."""
    if not error:
        return None
    lo = error.lower()
    for kw in _TRANSIENT_KEYWORDS:
        if kw in lo:
            return "transient"
    return None


# === Thread-safe state ===
_lock = threading.Lock()
_failures: Dict[str, deque] = {}        # provider -> deque[float] (timestamps)
_last_success: Dict[str, float] = {}    # provider -> ts of last success
_cooldown_until: Dict[str, float] = {}  # provider -> ts until which cooling down


def _now() -> float:
    return time.time()


def _trim(window: deque, cutoff: float) -> None:
    while window and window[0] < cutoff:
        window.popleft()


def record_failure(provider: str, error: str) -> bool:
    """Record a transient failure. Return True if this triggered a cool-down."""
    if not provider or not error:
        return False
    kind = classify_error(error)
    if kind != "transient":
        return False
    now = _now()
    with _lock:
        dq = _failures.setdefault(provider, deque())
        dq.append(now)
        _trim(dq, now - _WINDOW_SEC)
        triggered = False
        if len(dq) >= _FAILURE_THRESHOLD:
            if _cooldown_until.get(provider, 0) < now:
                triggered = True
            _cooldown_until[provider] = now + _COOLDOWN_SEC
        _persist_locked(provider, "failure", len(dq), triggered)
        return triggered


def record_success(provider: str) -> None:
    """A successful response from this provider clears the failure history."""
    if not provider:
        return
    with _lock:
        _failures.pop(provider, None)
        _cooldown_until.pop(provider, None)
        _last_success[provider] = _now()
        _persist_locked(provider, "success", 0, False)


def is_provider_cooling_down(provider: str) -> bool:
    """True iff provider is currently in cool-down (skip in fallback chain)."""
    if not provider:
        return False
    with _lock:
        until = _cooldown_until.get(provider, 0)
        if until <= _now():
            _cooldown_until.pop(provider, None)
            return False
        return True


def cooldown_remaining_sec(provider: str) -> int:
    """Seconds remaining in cool-down, or 0 if not cooling down."""
    if not provider:
        return 0
    with _lock:
        until = _cooldown_until.get(provider, 0)
        rem = int(until - _now())
        return max(0, rem)


def snapshot() -> dict:
    """Return a JSON-serializable snapshot of current health state."""
    with _lock:
        now = _now()
        out = {"now": now, "providers": {}}
        # Include any provider we've ever observed (success, failure, or cool-down)
        all_providers = set(_failures) | set(_cooldown_until) | set(_last_success)
        for provider in all_providers:
            dq = list(_failures.get(provider, deque()))
            _trim(dq, now - _WINDOW_SEC)
            until = _cooldown_until.get(provider, 0)
            out["providers"][provider] = {
                "failures_in_window": len(dq),
                "threshold": _FAILURE_THRESHOLD,
                "window_sec": _WINDOW_SEC,
                "cooling_down": until > now,
                "cooldown_remaining_sec": max(0, int(until - now)),
                "last_success_ts": _last_success.get(provider, 0),
            }
        return out


def _persist_locked(provider: str, kind: str, count: int, triggered: bool) -> None:
    """Best-effort JSONL append. Caller must hold _lock."""
    try:
        line = json.dumps({
            "ts": _now(),
            "provider": provider,
            "kind": kind,
            "failures_in_window": count,
            "cooldown_triggered": triggered,
        }, ensure_ascii=False)
        with open(_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass  # persistence is best-effort


def known_providers() -> list[str]:
    """All providers we have ever observed (success or failure)."""
    with _lock:
        return sorted(set(list(_failures) + list(_cooldown_until) + list(_last_success)))


if __name__ == "__main__":
    # CLI: `python3 provider_health.py` → snapshot
    print(json.dumps(snapshot(), indent=2, ensure_ascii=False))