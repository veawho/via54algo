#!/usr/bin/env python3
"""Phase 5 P5-T4 — Real-User Coverage Analyzer tests.

Tests the /root/scripts/real_user_coverage.py standalone tool:
  T4.1  Wilson CI calculation accuracy
  T4.2  Sample size formula correctness
  T4.3  TEST_USER_IDS classification
  T4.4  Empty file handling
  T4.5  Real vs test bucket separation
  T4.6  User sort order (descending by n)
"""
from __future__ import annotations
import json
import math
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/root/scripts")
sys.path.insert(0, "/root")

from real_user_coverage import (  # noqa: E402
    TEST_USER_IDS, classify, load_records,
    required_sample_size, wilson_ci,
)


# Synthetic, non-PII placeholder for "a real user ID" in test fixtures.
# Any 9-digit positive integer that is NOT in TEST_USER_IDS works.
_FAKE_REAL_USER_ID = "999999999"


def test_t4_1_wilson_ci_accuracy(tmp: Path) -> bool:
    """Wilson CI with known values."""
    # n=100, p=0.5 → CI ≈ [0.40, 0.60]
    lo, hi = wilson_ci(0.5, 100)
    assert 0.39 < lo < 0.41, f"lo={lo}"
    assert 0.59 < hi < 0.61, f"hi={hi}"
    # n=0 → CI = (0, 1)
    lo, hi = wilson_ci(0.5, 0)
    assert lo == 0.0 and hi == 1.0
    # n=2, p=1.0 → CI = [some_lo, 1.0]
    lo, hi = wilson_ci(1.0, 2)
    assert hi == 1.0
    assert 0.0 < lo < 0.5
    print(f"  T4.1  wilson_ci_accuracy         ✅ (n=100,p=0.5 → [{lo:.3f},{hi:.3f}])")
    return True


def test_t4_2_sample_size_formula(tmp: Path) -> bool:
    """required_sample_size matches textbook values."""
    # For ±5% margin @ 95% conf, p=0.5: n = 1.96^2 * 0.25 / 0.05^2 ≈ 384
    n = required_sample_size(0.05, 0.95, 0.5)
    assert 380 <= n <= 390, f"n={n}, expected ~384"
    # For ±10% margin @ 95%: n ≈ 96
    n = required_sample_size(0.10, 0.95, 0.5)
    assert 90 <= n <= 100, f"n={n}, expected ~96"
    # For ±5% @ 99%: n ≈ 664
    n = required_sample_size(0.05, 0.99, 0.5)
    assert 650 <= n <= 680, f"n={n}, expected ~664"
    print(f"  T4.2  sample_size_formula        ✅ (5%/95%/p=.5 → {required_sample_size(0.05,0.95,0.5)})")
    return True


def test_t4_3_test_user_classification(tmp: Path) -> bool:
    """TEST_USER_IDS contains the expected names."""
    expected = {"anon", "patch-test", "smoke-correct", "smoke-correct2",
                "dbg", "e2e", "bootstrap"}
    assert TEST_USER_IDS == expected, f"got {TEST_USER_IDS}"
    print("  T4.3  test_user_classification   ✅")
    return True


def test_t4_4_empty_file(tmp: Path) -> bool:
    """Empty feedback.jsonl returns empty list."""
    p = tmp / "empty.jsonl"
    p.write_text("")
    recs = load_records(p)
    assert recs == []
    # Missing file
    assert load_records(tmp / "missing.jsonl") == []
    print("  T4.4  empty_file_handling        ✅")
    return True


def test_t4_5_real_vs_test_separation(tmp: Path) -> bool:
    """Records are correctly bucketed into test vs real."""
    p = tmp / "mixed.jsonl"
    rows = [
        {"user_id": "anon", "corrected": True, "channel": "telegram", "source": "user_feedback"},
        {"user_id": "anon", "corrected": False, "channel": "telegram", "source": "user_feedback"},
        {"user_id": _FAKE_REAL_USER_ID, "corrected": False, "channel": "telegram", "source": "user_feedback"},
        {"user_id": _FAKE_REAL_USER_ID, "corrected": False, "channel": "telegram", "source": "user_feedback"},
        {"user_id": "patch-test", "corrected": True, "channel": "telegram", "source": "user_feedback"},
        {"user_id": "bootstrap", "corrected": False, "channel": "bootstrap", "source": "seed"},
    ]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    recs = load_records(p)
    cls = classify(recs)
    assert cls["buckets"]["test"]["count"] == 4, f"test count={cls['buckets']['test']['count']}"
    assert cls["buckets"]["test"]["correct"] == 2
    assert cls["buckets"]["real"]["count"] == 2, f"real count={cls['buckets']['real']['count']}"
    assert cls["buckets"]["real"]["correct"] == 2
    print("  T4.5  real_vs_test_separation    ✅")
    return True


def test_t4_6_user_sort_order(tmp: Path) -> bool:
    """Users sorted descending by n."""
    p = tmp / "sort.jsonl"
    rows = []
    # anon: 5, real: 3, bootstrap: 10
    for _ in range(5):
        rows.append({"user_id": "anon", "corrected": True, "channel": "t", "source": "x"})
    for _ in range(3):
        rows.append({"user_id": "999", "corrected": False, "channel": "t", "source": "x"})
    for _ in range(10):
        rows.append({"user_id": "bootstrap", "corrected": False, "channel": "b", "source": "seed"})
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    recs = load_records(p)
    cls = classify(recs)
    user_ids = [u["user_id"] for u in cls["users"]]
    assert user_ids[0] == "bootstrap"  # n=10
    assert user_ids[1] == "anon"  # n=5
    assert user_ids[2] == "999"  # n=3
    print(f"  T4.6  user_sort_descending      ✅ ({user_ids})")
    return True


def test_t4_7_cli_runs(tmp: Path) -> bool:
    """The script runs as CLI on a real-shaped file."""
    p = tmp / "cli.jsonl"
    rows = []
    for i in range(20):
        rows.append({"user_id": "anon", "corrected": i % 3 == 0,
                     "channel": "telegram", "source": "user_feedback"})
    for i in range(8):
        rows.append({"user_id": _FAKE_REAL_USER_ID, "corrected": False,
                     "channel": "telegram", "source": "user_feedback"})
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    proc = subprocess.run(
        [sys.executable, "/root/scripts/real_user_coverage.py", "--feedback", str(p)],
        capture_output=True, text=True, timeout=10,
    )
    assert proc.returncode == 0, f"exit={proc.returncode}\n{proc.stderr}"
    out = proc.stdout
    assert "P5-T4" in out
    assert "Wilson 95% CI" in out
    assert "REAL" in out
    assert _FAKE_REAL_USER_ID in out
    # 8 real records all correct → accuracy 100%
    assert "100.00%" in out or "100.0%" in out
    print("  T4.7  cli_runs_end_to_end       ✅")
    return True


def main() -> int:
    print("=" * 72)
    print("Phase 5 P5-T4 — Real-User Coverage Analyzer")
    print("=" * 72)
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        tests = [
            test_t4_1_wilson_ci_accuracy,
            test_t4_2_sample_size_formula,
            test_t4_3_test_user_classification,
            test_t4_4_empty_file,
            test_t4_5_real_vs_test_separation,
            test_t4_6_user_sort_order,
            test_t4_7_cli_runs,
        ]
        passed = 0
        for t in tests:
            try:
                if t(tmp):
                    passed += 1
            except AssertionError as e:
                print(f"  ❌ {t.__name__} FAILED: {e}")
        print("-" * 72)
        print(f"{passed}/{len(tests)} assertions passed")
        return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    sys.exit(main())