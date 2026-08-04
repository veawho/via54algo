#!/usr/bin/env python3
"""Real fallback-chain test: minimax-cn quota exhausted (429) -> sensenova -> deepseek."""
import sys, time, os
sys.path.insert(0, "/root")
import pi_pool

t0 = time.time()
r = pi_pool.run_pi_rpc("只回复:OK", cwd="/root",
                       provider="minimax-cn", model="MiniMax-M3",
                       max_attempts=3, retry_backoff_sec=0)
el = time.time() - t0
print("status:", "ok" if not r.error else "ERR: " + r.error[:100])
print("model:", r.model)
print("text:", repr(r.text.strip()[:40]))
print("elapsed: %.1fs" % el)
