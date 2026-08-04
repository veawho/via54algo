#!/usr/bin/env python3
"""Parallel fan-out to multiple Pi workers via RPC.

This mimics hermes-agent's delegate_task pattern: spawn isolated
subagents for parallel workstreams.
"""
import json
import subprocess
import concurrent.futures
import time
import select


def pi_worker(task_id, prompt, model="MiniMax-M3"):
    """Spawn one Pi RPC worker for a single task. Returns dict."""
    proc = subprocess.Popen(
        ["pi", "--mode", "rpc", "--provider", "minimax-cn",
         "--model", model, "--no-session"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    payload = json.dumps({"type": "prompt", "message": prompt}) + "\n"
    proc.stdin.write(payload)
    proc.stdin.flush()

    start = time.time()
    final = ""
    event_count = 0
    error = None

    while True:
        if time.time() - start > 120:
            error = "timeout"
            break
        r, _, _ = select.select([proc.stdout], [], [], 0.5)
        if r:
            line = proc.stdout.readline()
            if not line:
                break
            try:
                evt = json.loads(line)
                event_count += 1
                if evt.get("type") == "message_update":
                    ame = evt.get("assistantMessageEvent", {})
                    if ame.get("type") == "text_delta":
                        final += ame.get("delta", "")
                if evt.get("type") == "agent_settled":
                    break
            except json.JSONDecodeError:
                pass

    try:
        proc.stdin.close()
    except Exception:
        pass
    proc.wait(timeout=5)

    elapsed = time.time() - start
    # Strip <think>...</think>
    import re
    final = re.sub(r"<think>.*?</think>\n*", "", final, flags=re.DOTALL).strip()

    return {
        "task_id": task_id,
        "elapsed": elapsed,
        "events": event_count,
        "text": final,
        "error": error,
    }


tasks = [
    (1, "What is Python? Answer in 1 sentence."),
    (2, "What is Rust? Answer in 1 sentence."),
    (3, "What is Go? Answer in 1 sentence."),
    (4, "What is JavaScript? Answer in 1 sentence."),
]

print(f"=== Parallel Pi Worker Fan-Out ===")
print(f"Spawning {len(tasks)} Pi workers (provider=minimax-cn, model=MiniMax-M3)...")
start = time.time()
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
    futures = {ex.submit(pi_worker, *t): t[0] for t in tasks}
    results = []
    for f in concurrent.futures.as_completed(futures):
        results.append(f.result())
total = time.time() - start
results.sort(key=lambda x: x["task_id"])

for r in results:
    print(f"\n[Worker {r['task_id']}] {r['elapsed']:.1f}s, {r['events']} events")
    print(f"  {r['text'][:200]}")

print(f"\n=== Summary ===")
print(f"Total time: {total:.1f}s (parallel)")
print(f"Avg per worker: {sum(r['elapsed'] for r in results)/len(results):.1f}s")
print(f"Speedup vs sequential: {sum(r['elapsed'] for r in results)/total:.2f}x")