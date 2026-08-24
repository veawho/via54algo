#!/usr/bin/env python3
"""Regression tests for resilient Pi RPC worker lifecycle behavior."""
import json
import os
import stat
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, "/root")

import pi_pool


FAKE_PI = r'''#!/usr/bin/env python3
import json
import os
import signal
import sys
import time

payload = json.loads(sys.stdin.readline())
mode = os.environ["FAKE_PI_MODE"]
marker = os.environ.get("FAKE_PI_MARKER", "")

print(json.dumps({"id": payload.get("id"), "type": "response", "command": "prompt", "success": True}), flush=True)
print(json.dumps({"type": "agent_start"}), flush=True)

if mode == "transient_then_success":
    count_file = os.environ["FAKE_PI_COUNT_FILE"]
    try:
        attempt = int(open(count_file).read()) + 1
    except Exception:
        attempt = 1
    open(count_file, "w").write(str(attempt))
    if attempt == 1:
        sys.stderr.write("HTTP 429 rate limit: please retry\n")
        sys.exit(1)
    print(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": marker}}), flush=True)
    print(json.dumps({"type": "agent_settled"}), flush=True)
    sys.exit(0)

if mode == "timeout":
    def term(_sig, _frame):
        open(os.environ["FAKE_PI_TERM_FILE"], "w").write("TERM")
        sys.exit(143)
    signal.signal(signal.SIGTERM, term)
    while True:
        time.sleep(0.1)

if mode == "partial_timeout":
    print(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": marker}}), flush=True)
    time.sleep(0.1)
    print(json.dumps({"type": "agent_start"}), flush=True)
    while True:
        time.sleep(0.1)

raise SystemExit("unknown mode")
'''


def _fake_pi_env(tmp: str, mode: str) -> dict:
    fake = Path(tmp) / "pi"
    fake.write_text(FAKE_PI)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return {
        "PATH": f"{tmp}:{os.environ.get('PATH', '')}",
        "FAKE_PI_MODE": mode,
    }


def test_retries_transient_worker_failure_then_succeeds():
    with tempfile.TemporaryDirectory() as tmp:
        env = _fake_pi_env(tmp, "transient_then_success")
        env["FAKE_PI_COUNT_FILE"] = str(Path(tmp) / "count")
        env["FAKE_PI_MARKER"] = "RETRY_OK"
        old = os.environ.copy()
        os.environ.update(env)
        try:
            result = pi_pool.run_pi_rpc(
                "test", cwd=tmp, timeout=8, idle_timeout_sec=3,
                max_attempts=2, retry_backoff_sec=0,
            )
        finally:
            os.environ.clear()
            os.environ.update(old)
        assert result.error is None, result.error
        assert result.text == "RETRY_OK"
        assert Path(env["FAKE_PI_COUNT_FILE"]).read_text() == "2"


def test_timeout_terminates_worker_cleanly():
    with tempfile.TemporaryDirectory() as tmp:
        env = _fake_pi_env(tmp, "timeout")
        env["FAKE_PI_TERM_FILE"] = str(Path(tmp) / "term")
        old = os.environ.copy()
        os.environ.update(env)
        try:
            result = pi_pool.run_pi_rpc(
                "test", cwd=tmp, timeout=1, idle_timeout_sec=10,
                max_attempts=1, terminate_grace_sec=2,
            )
        finally:
            os.environ.clear()
            os.environ.update(old)
        assert result.error and "timeout" in result.error
        assert Path(env["FAKE_PI_TERM_FILE"]).read_text() == "TERM"


def test_timeout_preserves_partial_output():
    with tempfile.TemporaryDirectory() as tmp:
        env = _fake_pi_env(tmp, "partial_timeout")
        env["FAKE_PI_MARKER"] = "PARTIAL_RESULT"
        old = os.environ.copy()
        os.environ.update(env)
        try:
            result = pi_pool.run_pi_rpc(
                "test", cwd=tmp, timeout=1, idle_timeout_sec=10,
                max_attempts=1, terminate_grace_sec=0.1,
            )
        finally:
            os.environ.clear()
            os.environ.update(old)
        assert result.error and "timeout" in result.error
        assert result.text == "PARTIAL_RESULT"
        p1 = Path("/root/.pi_pool_last_partial.log")
        p2 = Path("/root/logs/pi_pool_last_partial.log")
        partial = ""
        if p1.exists():
            partial = p1.read_text()
        elif p2.exists():
            partial = p2.read_text()
        assert "PARTIAL_RESULT" in partial



if __name__ == "__main__":
    test_retries_transient_worker_failure_then_succeeds()
    print("PASS test_retries_transient_worker_failure_then_succeeds")
    test_timeout_terminates_worker_cleanly()
    print("PASS test_timeout_terminates_worker_cleanly")
    test_timeout_preserves_partial_output()
    print("PASS test_timeout_preserves_partial_output")
