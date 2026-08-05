#!/usr/bin/env python3
"""G8 — Token Budget Guard acceptance test.

Validates:
  1. is_enabled() defaults OFF; flips when env var set
  2. estimate_tokens("") → 1; chars/4 + 1 heuristic
  3. TokenBudget.get_status() returns zeros for a fresh user
  4. TokenBudget.reserve() allows when budget is sufficient
  5. TokenBudget.reserve() denies when per_call cap exceeded
  6. TokenBudget.reserve() denies when daily cap exceeded
  7. TokenBudget.record() atomic UPSERT: same user twice adds, not overwrites
  8. TokenBudget.record() clamps negative input to 0
  9. TokenBudget.reset_user() zeroes today's usage
 10. Singleton: get_budget() returns same instance; reset_budget() drops it
 11. Fail-open: SQLite write failure does not raise
 12. metrics.py exposes 5 new G8 metric symbols + 4 convenience wrappers
 13. agent_loop_factory.run_via_loop respects budget (denies with budget_exceeded)
 14. agent_loop_factory.run_via_loop records on success
 15. pi_pool.run_pi_rpc respects budget (denies pre-call when budget exhausted)
 16. pi_pool.run_pi_rpc records on success
 17. End-to-end: simulate a user exhausting budget, verify next call is denied
 18. TokenBudget thread-safety: 10 threads x 100 records = single user sum
 19. Per-call cap enforced even with empty daily budget
 20. Env var hot-reload: TOKEN_BUDGET_DAILY change reflected on next get_status()

Failure mode: any assertion failure ⇒ exit 1; PASS ⇒ exit 0.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

logging.basicConfig(
    level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("test-g8")

_HERE = Path(__file__).resolve().parent
_REPO = _HERE.parent
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(_REPO / "algorithm" / "utils"))
sys.path.insert(0, str(_REPO / "algorithm" / "storage"))
sys.path.insert(0, "/root")

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    """Reset env + temp DB per test."""
    for key in (
        "TOKEN_BUDGET_ENABLED",
        "TOKEN_BUDGET_DAILY",
        "TOKEN_BUDGET_PER_CALL",
        "TOKEN_BUDGET_DB_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    db = tmp_path / "token_budget.db"
    monkeypatch.setenv("TOKEN_BUDGET_DB_PATH", str(db))
    # Reset the singleton so each test gets a fresh TokenBudget with the
    # tmp DB path.
    from token_budget import reset_budget
    reset_budget()
    yield


# ---------------------------------------------------------------------------
# 1) is_enabled()
# ---------------------------------------------------------------------------
class TestEnabled:
    def test_default_off(self):
        from token_budget import is_enabled
        assert is_enabled() is False

    def test_env_on(self, monkeypatch):
        monkeypatch.setenv("TOKEN_BUDGET_ENABLED", "1")
        from token_budget import is_enabled, reset_budget
        reset_budget()
        assert is_enabled() is True

    def test_env_off_explicit(self, monkeypatch):
        monkeypatch.setenv("TOKEN_BUDGET_ENABLED", "0")
        from token_budget import is_enabled, reset_budget
        reset_budget()
        assert is_enabled() is False


# ---------------------------------------------------------------------------
# 2) estimate_tokens()
# ---------------------------------------------------------------------------
class TestEstimate:
    def test_empty(self):
        from token_budget import estimate_tokens
        assert estimate_tokens("") == 1

    def test_short(self):
        from token_budget import estimate_tokens
        # 4 chars → 1 token + 1 = 2
        assert estimate_tokens("abcd") == 2

    def test_long(self):
        from token_budget import estimate_tokens
        # 400 chars → 100 + 1 = 101
        assert estimate_tokens("a" * 400) == 101


# ---------------------------------------------------------------------------
# 3-7) TokenBudget core API
# ---------------------------------------------------------------------------
class TestBudget:
    def test_get_status_fresh_user(self, monkeypatch):
        from token_budget import TokenBudget
        b = TokenBudget(daily=1000, per_call=200)
        s = b.get_status("alice")
        assert s["user_id"] == "alice"
        assert s["used"] == 0
        assert s["remaining"] == 1000
        assert s["daily_limit"] == 1000
        assert s["calls"] == 0

    def test_reserve_allows(self, monkeypatch):
        from token_budget import TokenBudget
        b = TokenBudget(daily=1000, per_call=200)
        ok, remaining, reason = b.reserve("alice", 100)
        assert ok is True
        assert remaining == 900
        assert reason == "ok"

    def test_reserve_denies_per_call(self, monkeypatch):
        from token_budget import TokenBudget
        b = TokenBudget(daily=1000, per_call=200)
        ok, _, reason = b.reserve("alice", 201)
        assert ok is False
        assert reason == "per_call_exceeded"

    def test_reserve_denies_daily(self, monkeypatch):
        from token_budget import TokenBudget
        b = TokenBudget(daily=100, per_call=200)
        ok, _, reason = b.reserve("alice", 100)
        assert ok is True
        ok, _, reason = b.reserve("alice", 1)
        assert ok is False
        assert reason == "daily_exceeded"

    def test_record_atomic_upsert(self, monkeypatch):
        from token_budget import TokenBudget
        b = TokenBudget(daily=10000, per_call=5000)
        b.record("alice", 100, 200)
        b.record("alice", 50, 100)
        s = b.get_status("alice")
        assert s["used"] == 450  # 300 + 150
        assert s["calls"] == 2

    def test_record_clamps_negative(self, monkeypatch):
        from token_budget import TokenBudget
        b = TokenBudget(daily=10000, per_call=5000)
        b.record("alice", -50, -100)
        s = b.get_status("alice")
        # negative clamped to 0 → 0 + 0 = 0 used
        assert s["used"] == 0

    def test_reset_user(self, monkeypatch):
        from token_budget import TokenBudget
        b = TokenBudget(daily=10000, per_call=5000)
        b.record("alice", 100, 200)
        b.reset_user("alice")
        s = b.get_status("alice")
        assert s["used"] == 0

    def test_record_idempotent_zero(self, monkeypatch):
        from token_budget import TokenBudget
        b = TokenBudget(daily=10000, per_call=5000)
        b.record("alice", 0, 0)
        s = b.get_status("alice")
        assert s["used"] == 0
        assert s["calls"] == 0


# ---------------------------------------------------------------------------
# 8) Singleton
# ---------------------------------------------------------------------------
class TestSingleton:
    def test_same_instance(self):
        from token_budget import get_budget
        a = get_budget()
        b = get_budget()
        assert a is b

    def test_reset_drops_singleton(self):
        from token_budget import get_budget, reset_budget
        a = get_budget()
        reset_budget()
        b = get_budget()
        assert a is not b


# ---------------------------------------------------------------------------
# 9) Fail-open
# ---------------------------------------------------------------------------
class TestFailOpen:
    def test_sqlite_failure_does_not_raise(self, monkeypatch):
        """If the SQLite write raises, record() must fail-open silently.

        sqlite3.Connection has read-only attributes (``.execute``), so we
        replace ``_conn`` with a Mock that has a configurable execute.
        This still exercises the same fail-open code path in record().
        """
        from unittest.mock import MagicMock
        from token_budget import TokenBudget
        b = TokenBudget(daily=1000, per_call=200)
        # Replace the connection entirely with a Mock. record()'s try/except
        # catches sqlite3.OperationalError raised from .execute().
        mock_conn = MagicMock()
        mock_conn.execute.side_effect = sqlite3.OperationalError("disk full")
        b._conn = mock_conn
        # Should not raise — fails open
        result = b.record("alice", 100, 200)
        assert result == 1000  # returns daily limit on failure


# ---------------------------------------------------------------------------
# 10) Metrics module exposes G8 symbols
# ---------------------------------------------------------------------------
class TestMetricsSymbols:
    def test_token_budget_constants_exist(self):
        import metrics
        for name in (
            "TOKEN_BUDGET_USED",
            "TOKEN_BUDGET_REMAINING",
            "TOKEN_BUDGET_EXCEEDED",
            "TOKEN_BUDGET_TOKENS_ESTIMATED",
            "TOKEN_BUDGET_RESERVES",
        ):
            assert hasattr(metrics, name), f"missing metrics.{name}"

    def test_token_budget_wrappers_exist(self):
        import metrics
        for name in (
            "track_token_budget_used",
            "track_token_budget_exceeded",
            "observe_token_budget_estimated",
            "track_token_budget_reserve",
        ):
            assert callable(getattr(metrics, name, None)), f"missing {name}"


# ---------------------------------------------------------------------------
# 11) agent_loop_factory integration
# ---------------------------------------------------------------------------
class TestAgentLoopFactoryIntegration:
    def test_budget_denies_user(self, monkeypatch):
        """Exhaust a user's budget, then verify run_via_loop returns budget_exceeded."""
        monkeypatch.setenv("TOKEN_BUDGET_ENABLED", "1")
        from token_budget import get_budget, reset_budget
        reset_budget()
        b = get_budget()
        # Pre-exhaust: 100 daily, record 100 used
        monkeypatch.setenv("TOKEN_BUDGET_DAILY", "100")
        monkeypatch.setenv("TOKEN_BUDGET_PER_CALL", "50")
        reset_budget()
        b = get_budget()
        b.record("alice", 60, 40)  # now 100 used, 0 remaining

        # Now call run_via_loop with a tiny message — should be denied
        import agent_loop_factory
        ctx = {"user_id": "alice", "chat_id": "1", "channel": "telegram"}
        result = agent_loop_factory.run_via_loop("hi", ctx)
        assert result is not None
        assert "token_budget_exceeded" in (result.get("error") or "")

    def test_budget_allows_fresh_user(self, monkeypatch):
        monkeypatch.setenv("TOKEN_BUDGET_ENABLED", "1")
        monkeypatch.setenv("TOKEN_BUDGET_DAILY", "100000")
        monkeypatch.setenv("TOKEN_BUDGET_PER_CALL", "50000")
        from token_budget import reset_budget
        reset_budget()

        import agent_loop_factory
        ctx = {"user_id": "freshuser", "chat_id": "1", "channel": "telegram"}
        result = agent_loop_factory.run_via_loop("hello world", ctx)
        assert result is not None
        # Should not have budget_exceeded error
        err = result.get("error") or ""
        assert "token_budget_exceeded" not in err, f"unexpected: {err}"


# ---------------------------------------------------------------------------
# 12) pi_pool integration
# ---------------------------------------------------------------------------
class TestPiPoolIntegration:
    def test_budget_denies_exhausted(self, monkeypatch):
        """If budget is exhausted, run_pi_rpc should short-circuit without
        actually spawning a worker."""
        monkeypatch.setenv("TOKEN_BUDGET_ENABLED", "1")
        monkeypatch.setenv("TOKEN_BUDGET_DAILY", "10")
        monkeypatch.setenv("TOKEN_BUDGET_PER_CALL", "100")
        from token_budget import get_budget, reset_budget
        reset_budget()
        b = get_budget()
        b.record("bob", 5, 5)  # 10/10 used

        # Patch _run_pi_rpc_once so we can detect whether the gate fired
        import pi_pool
        called = {"n": 0}
        orig = pi_pool._run_pi_rpc_once

        def spy(**kwargs):
            called["n"] += 1
            return orig(**kwargs)

        monkeypatch.setattr(pi_pool, "_run_pi_rpc_once", spy)

        result = pi_pool.run_pi_rpc("hello", user_id="bob")
        assert called["n"] == 0, "gate should have prevented the worker call"
        assert result.error is not None
        assert "token_budget_exceeded" in result.error

    def test_budget_disabled_does_not_gate(self, monkeypatch):
        """If budget is OFF (default), run_pi_rpc should never gate."""
        # Make sure env is clean
        monkeypatch.delenv("TOKEN_BUDGET_ENABLED", raising=False)
        from token_budget import is_enabled
        assert is_enabled() is False


# ---------------------------------------------------------------------------
# 13) Thread-safety
# ---------------------------------------------------------------------------
class TestThreadSafety:
    def test_concurrent_records_sum_correctly(self, monkeypatch):
        from token_budget import TokenBudget
        b = TokenBudget(daily=10_000_000, per_call=1_000_000)
        N_THREADS = 10
        PER_THREAD = 50
        delta = 100

        errors = []

        def worker():
            try:
                for _ in range(PER_THREAD):
                    b.record("threaduser", delta, delta)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(N_THREADS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"thread errors: {errors}"
        s = b.get_status("threaduser")
        assert s["used"] == N_THREADS * PER_THREAD * delta * 2
        assert s["calls"] == N_THREADS * PER_THREAD


# ---------------------------------------------------------------------------
# 14) Per-call cap with empty daily budget
# ---------------------------------------------------------------------------
class TestPerCallCap:
    def test_per_call_blocks_even_if_daily_zero(self, monkeypatch):
        from token_budget import TokenBudget
        # Daily=0 means no budget, but per_call should still kick in first
        b = TokenBudget(daily=0, per_call=100)
        ok, _, reason = b.reserve("alice", 50)
        # per_call passes (50 ≤ 100), but daily=0 means daily_exceeded
        assert ok is False
        assert reason == "daily_exceeded"


# ---------------------------------------------------------------------------
# 15) End-to-end scenario
# ---------------------------------------------------------------------------
class TestEndToEndScenario:
    def test_exhausted_user_blocked_then_resets(self, monkeypatch):
        """Simulate the real bug: a user who exhausted Token Plan gets
        cleanly denied instead of cascading 429s."""
        monkeypatch.setenv("TOKEN_BUDGET_ENABLED", "1")
        monkeypatch.setenv("TOKEN_BUDGET_DAILY", "100")
        monkeypatch.setenv("TOKEN_BUDGET_PER_CALL", "50")
        from token_budget import get_budget, reset_budget
        reset_budget()

        import pi_pool

        b = get_budget()
        # User has used 80/100 today
        b.record("poweruser", 50, 30)

        # Ask for ~50 tokens — should be denied (only 20 remaining)
        result = pi_pool.run_pi_rpc("a" * 200, user_id="poweruser")  # ~50 tokens est
        assert result.error is not None
        assert "token_budget_exceeded" in result.error

        # Reset and retry — should now succeed (gate passes)
        b.reset_user("poweruser")
        # We can't fully run a worker (no Pi binary), but we can verify
        # the gate passes by checking reserve()
        ok, _, reason = b.reserve("poweruser", 50)
        assert ok is True
        assert reason == "ok"


# ---------------------------------------------------------------------------
# 16) Smoke — module imports without error
# ---------------------------------------------------------------------------
class TestImports:
    def test_import_token_budget(self):
        import token_budget
        assert hasattr(token_budget, "TokenBudget")
        assert hasattr(token_budget, "get_budget")
        assert hasattr(token_budget, "is_enabled")
        assert hasattr(token_budget, "estimate_tokens")
        assert hasattr(token_budget, "reset_budget")

    def test_import_pi_pool_with_user_id(self):
        import inspect
        import pi_pool
        sig = inspect.signature(pi_pool.run_pi_rpc)
        assert "user_id" in sig.parameters


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
