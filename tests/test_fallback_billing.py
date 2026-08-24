#!/usr/bin/env python3
"""Regression test: 402 Insufficient Balance from minimax-cn must trigger
the fallback chain (sensenova → deepseek), not surface to the user.

This is the exact failure observed in production (2026-08-02 21:38):
  ❌ Pi worker failed: Pi provider error: 402: {"message":"Insufficient
  Balance","type":"unknown_error",...}
Without the billing markers in _is_transient_error(), attempt 1 failed and
the bot returned the raw error, interrupting user execution.
"""
import sys
sys.path.insert(0, "/root")
import pi_pool
_orig_run_once = pi_pool._run_pi_rpc_once
import provider_health as ph



# --- unit-test the classification function directly ---
print("=== _is_transient_error (pi_pool) unit cases ===")
cases = [
    # (error_string, expected, label)
    ("Pi provider error: 402: {\"message\":\"Insufficient Balance\",\"type\":\"unknown_error\"}", True,  "real 402 / Insufficient Balance"),
    ("HTTP 402 Payment Required",                                                True,  "402 Payment Required"),
    ("Pi provider error: 402",                                                   True,  "bare 402"),
    ("insufficient credit on account",                                           True,  "insufficient credit"),
    ("out of credit, please recharge",                                           True,  "out of credit"),
    ("quota exceeded for this model",                                            True,  "quota exceeded"),
    ("billing error: account in arrears",                                        True,  "billing"),
    ("429 rate limit exceeded",                                                  True,  "429 (regression)"),
    ("HTTP 503 service unavailable",                                             True,  "503 (regression)"),
    ("connection reset by peer",                                                 True,  "connection reset (regression)"),
    ("idle timeout after 600s without worker events",                            False, "idle timeout (must NOT trigger fallback)"),
    ("Pi worker timed out after 900s",                                           False, "wall-clock timeout (must NOT trigger fallback)"),
    ("Pi worker cancelled: service is shutting down",                            False, "cancelled (must NOT trigger fallback)"),
    ("Pi RPC exited before accepting the prompt",                                False, "protocol error (must NOT trigger fallback)"),
    ("",                                                                         False, "empty error"),
    (None,                                                                       False, "None error"),
]
for err, expected, label in cases:
    got = pi_pool._is_transient_error(err)
    status = "OK " if got == expected else "FAIL"
    print(f"  [{status}] expected={expected} got={got}  {label}: {err!r}")
    assert got == expected, f"FAIL: {label}: expected={expected}, got={got}"

# --- provider_health.classify_error must match ---
print("\n=== provider_health.classify_error unit cases ===")
for err, expected, label in cases:
    got = ph.classify_error(err)
    expected_kind = "transient" if expected else None
    status = "OK " if got == expected_kind else "FAIL"
    print(f"  [{status}] expected={expected_kind} got={got}  {label}")
    assert got == expected_kind, f"FAIL: {label}"

# --- end-to-end fallback chain: minimax-cn 402 → sensenova → deepseek ---
print("\n=== end-to-end: minimax-cn 402 → sensenova ok ===")
calls = []
def fake_402_then_ok(prompt, cwd, model, provider, **kw):
    calls.append((provider, model))
    if provider == "minimax-cn":
        return pi_pool.PiResult(text="", events_count=0, elapsed=0.5, model=model,
                                error='Pi provider error: 402: {"message":"Insufficient Balance","type":"unknown_error"}')
    return pi_pool.PiResult(text="fallback succeeded", events_count=1,
                            elapsed=0.3, model=model)
pi_pool._run_pi_rpc_once = fake_402_then_ok
r = pi_pool.run_pi_rpc("hello", provider="minimax-cn", model="MiniMax-M3",
                       max_attempts=3, retry_backoff_sec=0)
print(f"  status={'ok' if not r.error else 'ERR:'+r.error}")
print(f"  text={r.text!r}")
print(f"  model={r.model}")
print(f"  provider={r.provider}")
print(f"  calls={calls}")
assert not r.error, f"should have succeeded via fallback, got error={r.error}"
assert r.model == "deepseek-v4-flash", f"expected sensenova's deepseek-v4-flash, got {r.model}"
assert r.provider == "sensenova", \
    f"attribution: success came from sensenova, got provider={r.provider}"
assert calls == [("minimax-cn", "MiniMax-M3"), ("sensenova", "deepseek-v4-flash")], \
    f"chain order wrong: {calls}"

# --- end-to-end: minimax-cn+sensenova both 402 → deepseek succeeds ---
print("\n=== end-to-end: minimax-cn+sensenova 402 → deepseek ok ===")
calls.clear()
def fake_two_402(prompt, cwd, model, provider, **kw):
    calls.append((provider, model))
    if provider in ("minimax-cn", "sensenova"):
        return pi_pool.PiResult(text="", events_count=0, elapsed=0.5, model=model,
                                error="Pi provider error: 402 insufficient balance")
    return pi_pool.PiResult(text="deepseek succeeded", events_count=1,
                            elapsed=0.3, model=model)
pi_pool._run_pi_rpc_once = fake_two_402
r = pi_pool.run_pi_rpc("hello", provider="minimax-cn", model="MiniMax-M3",
                       max_attempts=3, retry_backoff_sec=0)
print(f"  status={'ok' if not r.error else 'ERR:'+r.error}")
print(f"  text={r.text!r}")
print(f"  calls={calls}")
assert not r.error, f"expected deepseek fallback success, got {r.error}"
assert r.model == "deepseek-v4-flash"
assert r.provider == "deepseek", \
    f"attribution: success came from deepseek, got provider={r.provider}"
assert calls == [
    ("minimax-cn", "MiniMax-M3"),
    ("sensenova", "deepseek-v4-flash"),
    ("deepseek", "deepseek-v4-flash"),
], f"chain order wrong: {calls}"

# --- end-to-end: all three 402 → final error returned (no user code touched) ---
print("\n=== end-to-end: all three 402 → final error (no execution interrupted) ===")
calls.clear()
def fake_all_402(prompt, cwd, model, provider, **kw):
    calls.append((provider, model))
    return pi_pool.PiResult(text="", events_count=0, elapsed=0.5, model=model,
                            error="Pi provider error: 402 insufficient balance")
pi_pool._run_pi_rpc_once = fake_all_402
r = pi_pool.run_pi_rpc("hello", provider="minimax-cn", model="MiniMax-M3",
                       max_attempts=3, retry_backoff_sec=0)
print(f"  status={'ok' if not r.error else 'ERR:'+r.error[:60]}")
print(f"  calls={calls}")
assert r.error, "expected final error after all 3 candidates exhausted"
assert "402" in r.error or "insufficient balance" in r.error.lower()
assert len(calls) == 3, f"expected 3 calls (one per candidate), got {len(calls)}"

# --- timeout must still NOT trigger fallback (regression guard) ---
print("\n=== regression: timeout still does NOT trigger fallback ===")
calls.clear()
def fake_timeout(prompt, cwd, model, provider, **kw):
    calls.append((provider, model))
    return pi_pool.PiResult(text="partial", events_count=2, elapsed=901.0,
                            model=model, error="Pi worker timed out after 900s")
pi_pool._run_pi_rpc_once = fake_timeout
r = pi_pool.run_pi_rpc("hello", provider="minimax-cn", model="MiniMax-M3",
                       max_attempts=3, retry_backoff_sec=0)
print(f"  calls={calls} error_present={'yes' if r.error else 'no'}")
assert r.error, "expected timeout error to be surfaced"
assert len(calls) == 1, f"timeout must NOT trigger fallback, got {len(calls)} calls"

print("\nALL BILLING-FALLBACK TESTS PASSED")
pi_pool._run_pi_rpc_once = _orig_run_once