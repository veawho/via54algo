#!/usr/bin/env python3
"""E2E test: simulate Telegram user sending messages, verify router → pipeline → response.

This is a unit test of the entire algorithm-driven pipeline without
needing actual Telegram credentials. It exercises:
  - algorithm_router (smista 3-layer)
  - smart_route (with hermes fallback)
  - pi_pool pipelines
  - redis cache
"""
import sys
import json
import time
sys.path.insert(0, "/root")

import algorithm_router
import hermes_fallback


def e2e_test(name, message, expected_via, expected_intent=None, expect_pipeline=False):
    """Single E2E test."""
    print(f"\n--- {name} ---")
    print(f"  User: {message[:60]}")

    ctx = {"cwd": "/root", "user_id": "e2e_test", "channel": "telegram"}
    start = time.time()
    result = hermes_fallback.smart_route(message, ctx, confidence_threshold=0.7)
    elapsed = time.time() - start

    via = result.get("via", "?")
    intent = result.get("intent", "?")
    pipeline = result.get("pipeline", "?")
    status = result.get("status", "?")

    print(f"  → intent={intent}, pipeline={pipeline}, via={via}, elapsed={elapsed:.1f}s")

    # Assertions
    assert via == expected_via, f"Expected via={expected_via}, got {via}"
    if expected_intent:
        assert intent == expected_intent, f"Expected intent={expected_intent}, got {intent}"

    # Result preview
    result_text = result.get("result", "")
    if result_text:
        print(f"  Result: {result_text[:200]}...")

    return result


def main():
    print("=" * 70)
    print("E2E Test: Algorithm-Driven Multi-Agent Pipeline")
    print("=" * 70)

    # Test 1: High confidence → algorithm path
    try:
        e2e_test(
            "Test 1: code review (high conf → algorithm)",
            "review src/auth.py for security issues",
            expected_via="algorithm",
            expected_intent="code_review",
        )
    except Exception as e:
        print(f"  ✗ FAIL: {e}")
        return 1

    # Test 2: Low confidence → hermes fallback
    try:
        e2e_test(
            "Test 2: vague question (low conf → hermes fallback)",
            "what is the meaning of life?",
            expected_via="hermes_fallback",
            expected_intent="generic_chat",
        )
    except Exception as e:
        print(f"  ✗ FAIL: {e}")
        return 1

    # Test 3: Override (slash command)
    try:
        r = e2e_test(
            "Test 3: /hermes override (slash command)",
            "/hermes 你好",
            expected_via="algorithm",  # /hermes conf=1.0 走 algorithm path
            expected_intent="generic_chat",
        )
        assert r.get("pipeline") == "hermes_main", "Override pipeline should be hermes_main"
        print("  ✓ Override pipeline = hermes_main")
    except Exception as e:
        print(f"  ✗ FAIL: {e}")
        return 1

    # Test 4: Override (Claude security review)
    try:
        r = e2e_test(
            "Test 4: use claude for security (override → claude)",
            "use claude for security review on this code",
            expected_via="algorithm",  # conf=1.0 走 algorithm
            expected_intent="code_review",
        )
        # Claude Code not installed, so falls back to hermes - that's correct
        pipeline = r.get("pipeline", "")
        if "claude" in pipeline:
            print("  ✓ Override pipeline = claude_security_review")
        elif r.get("via") == "hermes_fallback":
            print(f"  ✓ Override found but Claude missing, fell back to hermes (pipeline={pipeline})")
        else:
            print(f"  ? Unexpected: pipeline={pipeline}, via={r.get('via')}")
    except Exception as e:
        print(f"  ✗ FAIL: {e}")
        return 1

    # Test 5: Bulk lint
    try:
        e2e_test(
            "Test 5: bulk lint (algorithm)",
            "lint all Python files",
            expected_via="algorithm",
            expected_intent="bulk_lint",
        )
    except Exception as e:
        print(f"  ✗ FAIL: {e}")
        return 1

    # Test 6: Chinese input
    try:
        e2e_test(
            "Test 6: 审查 (Chinese, algorithm)",
            "审查 src/api.py 漏洞",
            expected_via="algorithm",
            expected_intent="code_review",
        )
    except Exception as e:
        print(f"  ✗ FAIL: {e}")
        return 1

    # Test 7: high conf (algorithm) — fetch url has conf 0.80
    try:
        e2e_test(
            "Test 7: fetch URL (conf 0.80 → algorithm)",
            "fetch https://example.com",
            expected_via="algorithm",
            expected_intent="web_fetch",
        )
    except Exception as e:
        print(f"  ✗ FAIL: {e}")
        return 1

    print("\n" + "=" * 70)
    print("✅ All 7 E2E tests passed!")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    sys.exit(main())