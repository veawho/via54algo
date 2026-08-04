#!/usr/bin/env python3
"""Stress test Pi worker fan-out: 4, 8, 16, 32 workers."""
import json
import subprocess
import concurrent.futures
import time
import select


def pi_worker(task_id, prompt, model="MiniMax-M3", timeout=120):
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
        if time.time() - start > timeout:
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
    import re
    final = re.sub(r"<think>.*?</think>\n*", "", final, flags=re.DOTALL).strip()
    return {
        "task_id": task_id,
        "elapsed": elapsed,
        "events": event_count,
        "text": final[:100] if final else "(empty)",
        "error": error,
    }


def stress(n_workers):
    """Run n_workers in parallel."""
    tasks = [(i, f"Define {['Python','Rust','Go','JavaScript','Ruby','PHP','Swift','Kotlin','C++','C#','TypeScript','Scala','Haskell','Lua','Elixir','Clojure','Dart','R','Julia','MATLAB'][i % 20]} in 1 sentence.") for i in range(n_workers)]
    start = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as ex:
        results = [f.result() for f in [ex.submit(pi_worker, *t) for t in tasks]]
    total = time.time() - start
    successes = sum(1 for r in results if not r["error"] and r["text"] != "(empty)")
    avg = sum(r["elapsed"] for r in results) / len(results) if results else 0
    return {
        "n_workers": n_workers,
        "total_time": total,
        "avg_worker_time": avg,
        "speedup": avg * n_workers / total if total > 0 else 0,
        "successes": successes,
        "total": len(results),
    }


print(f"{'N':>4} {'Total(s)':>10} {'Avg(s)':>8} {'Speedup':>10} {'Success':>10}")
print("-" * 50)
for n in [1, 4, 8, 16]:
    r = stress(n)
    print(f"{r['n_workers']:>4} {r['total_time']:>10.2f} {r['avg_worker_time']:>8.2f} {r['speedup']:>10.2f}x {r['successes']}/{r['total']}")

# Memory check
print("\n=== Pi worker 内存 profile (4 workers) ===")
import threading
all_procs = []
for i in range(4):
    p = subprocess.Popen(
        ["pi", "--mode", "rpc", "--provider", "minimax-cn", "--model", "MiniMax-M3", "--no-session"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True
    )
    all_procs.append(p)

time.sleep(2)
total_rss = 0
for p in all_procs:
    try:
        with open(f"/proc/{p.pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    total_rss += kb
                    print(f"  PID {p.pid}: {kb // 1024} MB")
                    break
    except FileNotFoundError:
        pass
print(f"Total RSS for 4 workers: {total_rss / 1024:.0f} MB")
print(f"Estimated 32 workers: ~{total_rss * 8 / 1024:.0f} MB")
print(f"Estimated 64 workers: ~{total_rss * 16 / 1024:.0f} MB")

for p in all_procs:
    p.terminate()
    p.wait()