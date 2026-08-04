#!/usr/bin/env python3
"""Phase 5 P5-T1 — TraceWriter retention / rotation.

Tests:
  T1.1  No caps   → no rotation ever (count cap=0)
  T1.2  Line cap  → drops oldest lines when count exceeds cap
  T1.3  Age cap   → drops lines older than max_age_s
  T1.4  Byte cap  → drops oldest when file size exceeds cap
  T1.5  Fail-open → rotation failure does NOT propagate (write still succeeds)
  T1.6  Atomic    → os.replace() swap means tail sees only the rotated content
  T1.7  Throttle  → multiple writes within window only check once

All tests use a tmpdir — never touch /root/data/algorithm_traces.jsonl.
The real production file is left alone (rotation effective only after service
restart since this is loaded once at import time).
"""
from __future__ import annotations
import json
import os
import sys
import time
import tempfile
import threading
from pathlib import Path
from typing import List

# Make /root importable so we can `import trace_writer` without packaging.
sys.path.insert(0, "/root")

from trace_writer import TraceWriter  # noqa: E402


# ---- helpers ----

class _Intent:
    GENERIC = "generic_chat"


def _decision(intent: str = "generic_chat", conf: float = 0.9,
              source: str = "rule", ts: float = None):
    """Build a minimal duck-typed RoutingDecision-like object.

    trace_writer.record() duck-types on .intent.value, .source.value.
    For tests we use strings directly (it accepts both).
    """
    class _D:
        pass
    d = _D()
    d.intent = type("I", (), {"value": intent})()
    d.source = type("S", (), {"value": source})()
    d.pipeline = "test_pipeline"
    d.confidence = conf
    d.reasoning = f"test reasoning ts={ts}"
    d.allow = True
    return d


def _seed(ts: float, message: str = "x") -> dict:
    return {"ts": ts, "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts)),
            "message": message}


# ---- tests ----

def test_t1_1_no_caps_no_rotation(tmp: Path) -> bool:
    """With all caps=0, no rotation should ever happen."""
    p = tmp / "t1_1.jsonl"
    tw = TraceWriter(path=p, enabled=True,
                     max_lines=0, max_age_days=0, max_bytes=0,
                     rotate_check_every_s=0.001)  # eager check
    for i in range(50):
        tw.record(_decision(), f"msg-{i}", {"user_id": "u1"})
    assert tw.rotation_stats()["rotate_count"] == 0, "expected 0 rotations with no caps"
    # File should have all 50 lines.
    with open(p) as f:
        assert sum(1 for _ in f) == 50
    print("  T1.1  no_caps_no_rotation       ✅")
    return True


def test_t1_2_line_cap_drops_oldest(tmp: Path) -> bool:
    """max_lines=10 → file should never exceed 10 lines."""
    p = tmp / "t1_2.jsonl"
    tw = TraceWriter(path=p, enabled=True,
                     max_lines=10, max_age_days=0, max_bytes=0,
                     rotate_check_every_s=0.001)
    for i in range(25):
        ts = time.time() - (25 - i)  # increasing ts
        tw.record(_decision(ts=ts), f"msg-{i}")
        # Force-check by resetting throttle
        tw._last_rotate_check_mono = 0.0
        tw._maybe_rotate()
    n = sum(1 for _ in open(p))
    assert n <= 10, f"expected ≤10 lines, got {n}"
    # Last line should be msg-24 (newest).
    with open(p) as f:
        lines = f.readlines()
    assert "msg-24" in lines[-1], f"expected newest msg-24 in last line, got: {lines[-1]}"
    assert "msg-0" not in "".join(lines), "msg-0 should have been dropped"
    assert tw.rotation_stats()["rotate_count"] >= 1, "expected ≥1 rotation"
    print(f"  T1.2  line_cap_drops_oldest      ✅ ({tw.rotation_stats()['rotate_count']} rotations)")
    return True


def test_t1_3_age_cap_drops_old(tmp: Path) -> bool:
    """max_age_days=1 → drop lines older than 1 day."""
    p = tmp / "t1_3.jsonl"
    # Write 5 lines, some old (10 days), some fresh (1h)
    now = time.time()
    tw = TraceWriter(path=p, enabled=True,
                     max_lines=0, max_age_days=1.0, max_bytes=0,
                     rotate_check_every_s=0.001)
    # Seed manually with explicit ts.
    with open(p, "w") as f:
        for i in range(3):
            old_ts = now - (10 * 86400) - i  # 10 days ago
            d = _decision(ts=old_ts)
            payload = {
                "ts": old_ts,
                "iso": "2026-07-01",
                "intent": "generic_chat",
                "source": "rule",
                "pipeline": "x",
                "confidence": 0.9,
                "message_preview": f"old-{i}",
            }
            f.write(json.dumps(payload) + "\n")
        for i in range(3):
            fresh_ts = now - 60 + i  # 1 min ago
            payload = {
                "ts": fresh_ts,
                "iso": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "intent": "generic_chat",
                "source": "rule",
                "pipeline": "x",
                "confidence": 0.9,
                "message_preview": f"fresh-{i}",
            }
            f.write(json.dumps(payload) + "\n")
    # Trigger rotation
    tw._last_rotate_check_mono = 0.0
    rotated = tw._rotate()
    assert rotated, "expected rotation to happen"
    # Now file should only contain 3 fresh lines.
    with open(p) as f:
        kept = f.readlines()
    assert len(kept) == 3, f"expected 3 kept lines, got {len(kept)}"
    assert all("fresh-" in k for k in kept), "only fresh lines should remain"
    print("  T1.3  age_cap_drops_old          ✅")
    return True


def test_t1_4_byte_cap_drops_oldest(tmp: Path) -> bool:
    """max_bytes=2000 → file size never exceeds 2KB."""
    p = tmp / "t1_4.jsonl"
    tw = TraceWriter(path=p, enabled=True,
                     max_lines=0, max_age_days=0, max_bytes=2000,
                     rotate_check_every_s=0.001)
    big_msg = "x" * 500  # each line ~600 bytes
    for i in range(20):
        tw.record(_decision(), big_msg)
        tw._last_rotate_check_mono = 0.0
        tw._maybe_rotate()
    size = p.stat().st_size
    assert size <= 2000, f"expected ≤2000 bytes, got {size}"
    print(f"  T1.4  byte_cap_drops_oldest      ✅ ({size} bytes)")
    return True


def test_t1_5_fail_open_on_rotation_error(tmp: Path, monkey_lock=None) -> bool:
    """If _rotate() raises, record() still succeeds (fail-open)."""
    p = tmp / "t1_5.jsonl"
    tw = TraceWriter(path=p, enabled=True,
                     max_lines=10, max_age_days=0, max_bytes=0,
                     rotate_check_every_s=0.001)

    # Inject a failure into _rotate by monkey-patching.
    def _bad_rotate():
        raise RuntimeError("simulated EROFS / disk full")
    tw._rotate = _bad_rotate  # type: ignore
    # Force throttle gate open.
    tw._last_rotate_check_mono = 0.0
    # Now record 30 messages — _maybe_rotate will raise, but record() must
    # catch it and return True.
    for i in range(30):
        ok = tw.record(_decision(), f"msg-{i}")
        tw._last_rotate_check_mono = 0.0
        assert ok, f"record() must NOT propagate rotation error at i={i}"
    # File should have all 30 lines (rotation never succeeded).
    n = sum(1 for _ in open(p))
    assert n == 30, f"expected 30 lines (rotation failed), got {n}"
    print("  T1.5  fail_open_rotation_error   ✅")
    return True


def test_t1_6_atomic_replace(tmp: Path) -> bool:
    """os.replace() means readers see only complete file (no torn JSON)."""
    p = tmp / "t1_6.jsonl"
    tw = TraceWriter(path=p, enabled=True,
                     max_lines=5, max_age_days=0, max_bytes=0,
                     rotate_check_every_s=0.001)
    for i in range(20):
        tw.record(_decision(), f"msg-{i}")
        tw._last_rotate_check_mono = 0.0
        tw._maybe_rotate()
    # Every line must be valid JSON (no torn writes from concurrent tail).
    bad = 0
    for line in open(p):
        try:
            json.loads(line)
        except json.JSONDecodeError:
            bad += 1
    assert bad == 0, f"found {bad} torn JSON lines after rotation"
    print(f"  T1.6  atomic_replace_no_torn     ✅ ({p.stat().st_size} bytes, all valid JSON)")
    return True


def test_t1_7_throttle(tmp: Path) -> bool:
    """Within throttle window, _should_check_rotation returns False."""
    p = tmp / "t1_7.jsonl"
    tw = TraceWriter(path=p, enabled=True,
                     max_lines=10, max_age_days=0, max_bytes=0,
                     rotate_check_every_s=10.0)  # long window
    assert tw._should_check_rotation() is True, "first call should pass"
    # Reset to now.
    tw._last_rotate_check_mono = time.monotonic()
    assert tw._should_check_rotation() is False, "within window must skip"
    # Force-expire the window.
    tw._last_rotate_check_mono = time.monotonic() - 100.0
    assert tw._should_check_rotation() is True, "after window must pass"
    print("  T1.7  throttle_respects_window   ✅")
    return True


def test_t1_8_rotation_stats(tmp: Path) -> bool:
    """rotation_stats() returns useful diagnostic snapshot."""
    p = tmp / "t1_8.jsonl"
    tw = TraceWriter(path=p, enabled=True,
                     max_lines=5, max_age_days=7.0, max_bytes=4096,
                     rotate_check_every_s=0.001)
    for i in range(10):
        tw.record(_decision(), f"m-{i}")
        tw._last_rotate_check_mono = 0.0
        tw._maybe_rotate()
    s = tw.rotation_stats()
    assert s["max_lines"] == 5
    assert s["max_bytes"] == 4096
    assert abs(s["max_age_days"] - 7.0) < 0.001
    assert s["rotate_count"] >= 1
    assert s["size_bytes"] > 0
    print(f"  T1.8  rotation_stats_diagnostics ✅ (rotates={s['rotate_count']}, kept={s['size_bytes']}B)")
    return True


def main() -> int:
    print("=" * 70)
    print("Phase 5 P5-T1 — TraceWriter retention / rotation")
    print("=" * 70)
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        tests = [
            test_t1_1_no_caps_no_rotation,
            test_t1_2_line_cap_drops_oldest,
            test_t1_3_age_cap_drops_old,
            test_t1_4_byte_cap_drops_oldest,
            test_t1_5_fail_open_on_rotation_error,
            test_t1_6_atomic_replace,
            test_t1_7_throttle,
            test_t1_8_rotation_stats,
        ]
        passed = 0
        for t in tests:
            try:
                if t(tmp):
                    passed += 1
            except AssertionError as e:
                print(f"  ❌ {t.__name__} FAILED: {e}")
        print("-" * 70)
        print(f"{passed}/{len(tests)} assertions passed")
        return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    sys.exit(main())