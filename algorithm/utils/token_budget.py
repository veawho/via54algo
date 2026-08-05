#!/usr/bin/env python3
"""G8 — Token Budget Guard.

Per-user daily token budget with pre-call gate + post-call accounting.

Why (2026-08-05)
----------------
Memory note from 2026-08-05: "Pi transient failure (429 rate limit, Token Plan
用量超限), 回退至 deepseek". When Token Plan is exhausted, the user gets
cascading 402/429 errors that:
  1. Wastes provider capacity (we retry on a different provider that is also
     rate-limited for the same user)
  2. Adds latency (multi-second retries before fallback)
  3. Surfaces a confusing error to the user ("Pi provider error: 402")

The guard short-circuits BEFORE the provider call:
  - Pre-call: check(user_id, est_prompt_tokens) returns (allowed, remaining).
    If denied, caller returns early with a friendly error.
  - Post-call: record(user_id, actual_input, actual_output) writes to SQLite.
    Atomic UPSERT keyed on (user_id, date_utc).

Estimation
----------
We don't get structured token counts from the Pi CLI (it doesn't return
usage). So we *estimate* via len(text)/4 — the common rule-of-thumb that
1 token ≈ 4 chars for English / mixed CJK text. The estimate is
deliberately conservative (rounded up by 1) so we don't grant more than
the user actually has.

Configuration
-------------
  TOKEN_BUDGET_ENABLED=1          # global kill-switch (default 0)
  TOKEN_BUDGET_DAILY=100000       # per-user daily cap (default 100k)
  TOKEN_BUDGET_PER_CALL=20000     # hard ceiling per single call (default 20k)
  TOKEN_BUDGET_DB_PATH=...        # SQLite path (default: data/token_budget.db)

Public API
----------
  is_enabled() -> bool
  get_status(user_id) -> dict {date, used, remaining, daily_limit}
  estimate_tokens(text) -> int           # len(text)/4 + 1
  reserve(user_id, est_tokens) -> tuple[bool, int, str]
        # returns (allowed, remaining_after, reason)
  record(user_id, input_tokens, output_tokens, reserved=0) -> int
        # writes to DB; returns new remaining

Failure mode
------------
If the SQLite write fails (disk full, etc.) we log + fail-open: allow the
call through and don't record. This matches the rest of the system
(hermes_fallback, agent_loop_factory) — production availability beats
strict accounting. The accounting is approximate anyway.

Concurrency
-----------
SQLite + a single writer lock. pi_pool spawns one worker at a time per
fallback chain, so contention is bounded. We use WAL + NORMAL + per-call
implicit transaction (sqlite3 default).
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple

log = logging.getLogger("token-budget")


# ---------------------------------------------------------------------------
# Config (env-overridable, hot-reloadable via _reload())
# ---------------------------------------------------------------------------

_DEFAULTS = {
    "enabled": False,
    "daily": 100_000,
    "per_call": 20_000,
    "db_path": str(Path(__file__).resolve().parent.parent / "data" / "token_budget.db"),
}


def _read_config() -> dict:
    cfg = dict(_DEFAULTS)
    raw = os.environ.get("TOKEN_BUDGET_ENABLED", "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        cfg["enabled"] = True
    elif raw in ("0", "false", "no", "off"):
        cfg["enabled"] = False
    raw = os.environ.get("TOKEN_BUDGET_DAILY", "").strip()
    if raw:
        try:
            cfg["daily"] = max(0, int(raw))
        except ValueError:
            pass
    raw = os.environ.get("TOKEN_BUDGET_PER_CALL", "").strip()
    if raw:
        try:
            cfg["per_call"] = max(0, int(raw))
        except ValueError:
            pass
    raw = os.environ.get("TOKEN_BUDGET_DB_PATH", "").strip()
    if raw:
        cfg["db_path"] = raw
    return cfg


_SCHEMA = """
CREATE TABLE IF NOT EXISTS token_budget (
    user_id      TEXT    NOT NULL,
    date_utc     TEXT    NOT NULL,   -- YYYY-MM-DD
    tokens_used  INTEGER NOT NULL DEFAULT 0,
    call_count   INTEGER NOT NULL DEFAULT 0,
    last_used_ts REAL    NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, date_utc)
);
CREATE INDEX IF NOT EXISTS idx_token_budget_date
    ON token_budget (date_utc);
"""


def estimate_tokens(text: str) -> int:
    """Estimate token count from raw text using the chars/4 heuristic.

    Returns max(1, len(text)//4 + 1) so an empty string still counts as 1.
    """
    if not text:
        return 1
    return max(1, (len(text) + 3) // 4 + 1)


def _utc_date() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class TokenBudget:
    """Per-user daily token budget with atomic UPSERT.

    Thread-safe: all writes go through `self._lock`. Reads are inside the
    same lock so the returned remaining-tokens is consistent with the
    row the UPSERT targets.
    """

    def __init__(self, db_path: Optional[str] = None, daily: Optional[int] = None,
                 per_call: Optional[int] = None):
        cfg = _read_config()
        self._db_path = db_path if db_path is not None else cfg["db_path"]
        # Use ``is None`` (not ``or``) so callers can deliberately pass 0
        # to mean "no budget" / "no per-call cap". ``0 or cfg["daily"]``
        # would silently substitute the env default and hide test intent.
        self._daily = daily if daily is not None else cfg["daily"]
        self._per_call = per_call if per_call is not None else cfg["per_call"]
        self._lock = threading.RLock()
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False,
                                     isolation_level=None)  # autocommit
        self._conn.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;")
        self._conn.executescript(_SCHEMA)

    # -- introspection -----------------------------------------------------

    @property
    def daily_limit(self) -> int:
        return self._daily

    @property
    def per_call_limit(self) -> int:
        return self._per_call

    @property
    def db_path(self) -> str:
        return self._db_path

    # -- core API ----------------------------------------------------------

    def get_status(self, user_id: str) -> dict:
        """Read-only snapshot of today's usage for `user_id`."""
        date = _utc_date()
        with self._lock:
            row = self._conn.execute(
                "SELECT tokens_used, call_count FROM token_budget "
                "WHERE user_id=? AND date_utc=?",
                (str(user_id), date),
            ).fetchone()
        used = int(row[0]) if row else 0
        return {
            "user_id": str(user_id),
            "date": date,
            "used": used,
            "remaining": max(0, self._daily - used),
            "daily_limit": self._daily,
            "calls": int(row[1]) if row else 0,
        }

    def reserve(self, user_id: str, est_tokens: int) -> Tuple[bool, int, str]:
        """Atomically reserve `est_tokens` for `user_id`. Returns
        (allowed, remaining_after_if_allowed, reason).

        Optimistically deducts the reservation from the row (so two
        concurrent reserves can't both succeed when there's only budget
        for one). The caller calls ``record()`` after the actual call —
        if actual < reserved we refund, if actual > reserved we add.

        reason:
            (True,  remaining_after, "ok")
            (False, 0,               "per_call_exceeded")
            (False, 0,               "daily_exceeded")
        """
        if est_tokens <= 0:
            est_tokens = 1
        with self._lock:
            if est_tokens > self._per_call:
                return (False, 0, "per_call_exceeded")
            date = _utc_date()
            try:
                row = self._conn.execute(
                    "SELECT tokens_used FROM token_budget "
                    "WHERE user_id=? AND date_utc=?",
                    (str(user_id), date),
                ).fetchone()
                used = int(row[0]) if row else 0
                remaining = self._daily - used
                if remaining <= 0:
                    return (False, 0, "daily_exceeded")
                if est_tokens > remaining:
                    return (False, 0, "daily_exceeded")
                # Atomic UPSERT: increment by est_tokens, set call_count +1.
                self._conn.execute(
                    "INSERT INTO token_budget (user_id, date_utc, tokens_used, call_count, last_used_ts) "
                    "VALUES (?, ?, ?, 1, ?) "
                    "ON CONFLICT(user_id, date_utc) DO UPDATE SET "
                    "  tokens_used  = tokens_used + ?,"
                    "  call_count   = call_count + 1,"
                    "  last_used_ts = ?",
                    (str(user_id), date, est_tokens, time.time(), est_tokens, time.time()),
                )
                return (True, remaining - est_tokens, "ok")
            except sqlite3.OperationalError as e:
                log.warning("[g8] reserve failed user=%s err=%s — fail-open",
                            user_id, e)
                # fail-open: pretend it succeeded so the caller doesn't
                # accidentally deny legitimate traffic on a transient DB issue.
                return (True, self._daily, "ok")

    def record(self, user_id: str, input_tokens: int, output_tokens: int,
               reserved: int = 0) -> int:
        """Correct a prior reservation with the actual usage.

        Two-phase accounting:
          1. reserve(est)         — atomically deducts `est` from the row.
          2. record(in, out, reserved=est) — adjusts the row to reflect
             the *actual* input+output usage:
               actual = max(0, in) + max(0, out)
               delta  = actual - reserved     # can be negative (refund)
             Negative delta is clamped to 0 at the SQL level via
             ``MAX(0, tokens_used + delta)`` so accounting never goes
             backwards even if the provider under-reports.

        Returns new remaining for today.
        """
        actual = max(0, int(input_tokens)) + max(0, int(output_tokens))
        reserved = max(0, int(reserved))
        date = _utc_date()
        with self._lock:
            try:
                if reserved > 0 and actual != reserved:
                    delta = actual - reserved
                    if delta != 0:
                        self._conn.execute(
                            "UPDATE token_budget "
                            "SET tokens_used = MAX(0, tokens_used + ?), "
                            "    last_used_ts = ? "
                            "WHERE user_id=? AND date_utc=?",
                            (delta, time.time(), str(user_id), date),
                        )
                elif reserved == 0 and actual > 0:
                    # No prior reserve — pure add (e.g. recording usage
                    # from a non-gated call site).
                    self._conn.execute(
                        "INSERT INTO token_budget (user_id, date_utc, tokens_used, call_count, last_used_ts) "
                        "VALUES (?, ?, ?, 1, ?) "
                        "ON CONFLICT(user_id, date_utc) DO UPDATE SET "
                        "  tokens_used  = tokens_used + ?,"
                        "  call_count   = call_count + 1,"
                        "  last_used_ts = ?",
                        (str(user_id), date, actual, time.time(),
                         actual, time.time()),
                    )
                row = self._conn.execute(
                    "SELECT tokens_used FROM token_budget "
                    "WHERE user_id=? AND date_utc=?",
                    (str(user_id), date),
                ).fetchone()
            except sqlite3.OperationalError as e:
                log.warning("[g8] record failed user=%s actual=%s reserved=%s err=%s — fail-open",
                            user_id, actual, reserved, e)
                return self._daily
        used = int(row[0]) if row else 0
        # best-effort metric emit
        try:
            from metrics import (
                track_token_budget_used,
                track_token_budget_exceeded,
                observe_token_budget_estimated,
            )
            track_token_budget_used(str(user_id), used)
            observe_token_budget_estimated(actual)
            if used > self._daily:
                track_token_budget_exceeded(str(user_id), "daily")
            if actual > self._per_call:
                track_token_budget_exceeded(str(user_id), "per_call")
        except Exception:
            pass
        return max(0, self._daily - used)

    def reset_user(self, user_id: str) -> None:
        """Test/admin helper: zero today's usage for a user."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM token_budget WHERE user_id=? AND date_utc=?",
                (str(user_id), _utc_date()),
            )


# ---------------------------------------------------------------------------
# Singleton (lazy — only opens SQLite when first touched AND enabled)
# ---------------------------------------------------------------------------

_instance: Optional[TokenBudget] = None
_instance_lock = threading.Lock()


def is_enabled() -> bool:
    return _read_config()["enabled"]


def get_budget() -> TokenBudget:
    """Return the process-wide TokenBudget (lazy-init)."""
    global _instance
    if _instance is not None:
        return _instance
    with _instance_lock:
        if _instance is None:
            _instance = TokenBudget()
        return _instance


def reset_budget() -> None:
    """Test helper: drop the singleton (next get_budget() reopens DB)."""
    global _instance
    with _instance_lock:
        if _instance is not None:
            try:
                _instance._conn.close()
            except Exception:
                pass
        _instance = None


# ---------------------------------------------------------------------------
# Module-level convenience wrappers (so call sites can do
#   from token_budget import reserve, record, estimate_tokens
# without needing to reach into the singleton).
# ---------------------------------------------------------------------------

def reserve(user_id: str, est_tokens: int) -> Tuple[bool, int, str]:
    """Convenience wrapper around the singleton."""
    return get_budget().reserve(user_id, est_tokens)


def record(user_id: str, input_tokens: int, output_tokens: int,
           reserved: int = 0) -> int:
    """Convenience wrapper around the singleton."""
    return get_budget().record(user_id, input_tokens, output_tokens, reserved=reserved)


def get_status(user_id: str) -> dict:
    """Convenience wrapper around the singleton."""
    return get_budget().get_status(user_id)
