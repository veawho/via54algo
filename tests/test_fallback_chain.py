#!/usr/bin/env python3
"""Unit test for pi_pool fallback chain (main → sensenova → deepseek)."""
import sys
sys.path.insert(0, "/root")
import pi_pool
_orig_run_once = pi_pool._run_pi_rpc_once


# --- monkeypatch: record calls, simulate failures per scenario ---
calls = []

def make_fake(fail_providers, ok_text="OK"):
    def fake(prompt, cwd, model, provider, timeout, idle_timeout_sec,
             on_progress, heartbeat_sec, terminate_grace_sec, **kw):
        calls.append((provider, model))
        if provider in fail_providers:
            return pi_pool.PiResult(text="", events_count=0, elapsed=0.1,
                                    model=model, error="HTTP 503 service unavailable")
        return pi_pool.PiResult(text=ok_text, events_count=1, elapsed=0.2, model=model)
    return fake

def reset():
    calls.clear()

def show(label, r):
    print(f"{label}: status={'ok' if not r.error else 'ERR:'+r.error[:40]} "
          f"model={r.model} text={r.text[:20]!r} calls={calls}")

# Scenario 1: main fails transiently -> fallback1 (sensenova) succeeds
reset()
pi_pool._run_pi_rpc_once = make_fake({"minimax-cn"})
r = pi_pool.run_pi_rpc("t", provider="minimax-cn", model="MiniMax-M3",
                       max_attempts=1, retry_backoff_sec=0)
show("S1 main→fb1", r)
assert not r.error and r.model == "deepseek-v4-flash" and len(calls) == 2, "S1 FAIL"
assert calls == [("minimax-cn", "MiniMax-M3"), ("sensenova", "deepseek-v4-flash")], "S1 chain order FAIL"

# Scenario 2: main+fb1 fail -> fb2 (deepseek) succeeds
reset()
pi_pool._run_pi_rpc_once = make_fake({"minimax-cn", "sensenova"})
r = pi_pool.run_pi_rpc("t", provider="minimax-cn", model="MiniMax-M3",
                       max_attempts=1, retry_backoff_sec=0)
show("S2 main→fb1→fb2", r)
assert not r.error and len(calls) == 3 and calls[-1] == ("deepseek", "deepseek-v4-flash"), "S2 FAIL"

# Scenario 3: all three fail -> final error, three calls
reset()
pi_pool._run_pi_rpc_once = make_fake({"minimax-cn", "sensenova", "deepseek"})
r = pi_pool.run_pi_rpc("t", provider="minimax-cn", model="MiniMax-M3",
                       max_attempts=1, retry_backoff_sec=0)
show("S3 all fail", r)
assert r.error and len(calls) == 3, "S3 FAIL"

# Scenario 4: hard timeout (non-transient) -> NO fallback, single call
reset()
def fake_timeout(prompt, cwd, model, provider, **kw):
    calls.append((provider, model))
    return pi_pool.PiResult(text="partial", events_count=2, elapsed=901.0,
                            model=model, error="Pi worker timed out after 900s")
pi_pool._run_pi_rpc_once = fake_timeout
r = pi_pool.run_pi_rpc("t", provider="minimax-cn", model="MiniMax-M3",
                       max_attempts=1, retry_backoff_sec=0)
show("S4 timeout no-fallback", r)
assert r.error and len(calls) == 1, "S4 FAIL (timeout must not switch provider)"

# Scenario 5: user picked sensenova (on chain) -> its own failure falls to next unused
reset()
pi_pool._run_pi_rpc_once = make_fake({"sensenova"})
r = pi_pool.run_pi_rpc("t", provider="sensenova", model="glm-5.2",
                       max_attempts=1, retry_backoff_sec=0)
show("S5 user=sensenova/glm → fb", r)
assert not r.error and len(calls) == 2 and calls[1] == ("minimax-cn", "MiniMax-M3"), "S5 FAIL"
# order: sensenova/glm-5.2 first, then chain: minimax-cn skipped? no — seen only contains (sensenova, glm-5.2),
# chain adds (minimax-cn, MiniMax-M3) then (sensenova, deepseek-v4-flash) skipped? it IS unused -> added,
# then (deepseek, deepseek-v4-flash). So candidates = [(sensenova,glm-5.2),(minimax-cn,MiniMax-M3),(sensenova,dsv4),(deepseek,dsv4)]
# first transient fail on sensenova/glm → attempt2 = minimax-cn (ok) → model would be MiniMax-M3!
print("S5 NOTE: expected model is", "MiniMax-M3" if len(calls) == 2 else r.model)

print("\nALL SCENARIOS PASSED")
pi_pool._run_pi_rpc_once = _orig_run_once

