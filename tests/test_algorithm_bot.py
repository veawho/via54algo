#!/usr/bin/env python3
"""Regression tests for the standalone algorithm Telegram bot."""
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, "/root")

import algorithm_router
import hermes_fallback
import pi_pool
import telegram_adapter


def test_router_cases():
    cases = [
        ("review src/auth.py for security issues", "code_review", "code_review_fanout"),
        ("帮我审查 auth.py 的安全问题", "code_review", "code_review_fanout"),
        ("把所有 md 文件翻译成英文", "doc_translate", "doc_translate_fanout"),
        ("review that thing for security", "generic_chat", "hermes_main"),
        ("run pytest", "test_run", "test_run"),
        ("fetch https://example.com", "web_fetch", "web_fetch"),
    ]
    for message, intent, pipeline in cases:
        decision = algorithm_router.classify(message, {"cwd": "/root"})
        assert decision.intent.value == intent, (message, decision)
        assert decision.pipeline == pipeline, (message, decision)


def test_metrics_wrapper():
    decision = algorithm_router.classify_with_metrics("run pytest")
    assert decision.pipeline == "test_run"


def test_file_extraction_blocks_absolute_paths():
    assert telegram_adapter.extract_files(
        "review src/auth.py and foo-bar.test.ts"
    ) == ["src/auth.py", "foo-bar.test.ts"]
    assert telegram_adapter.extract_files("review /etc/shadow.py") == []


def test_allowlist():
    class Message:
        def __init__(self):
            self.replies = []

        async def reply_text(self, text):
            self.replies.append(text)

    class Object:
        pass

    def update(user_id):
        item = Object()
        item.effective_user = Object()
        item.effective_user.id = user_id
        item.effective_message = Message()
        return item

    # Use a synthetic, non-PII test user ID (any non-zero integer works).
    TEST_USER_ID = 111111111
    os.environ["TELEGRAM_ALLOWED_USERS"] = str(TEST_USER_ID)
    assert asyncio.run(telegram_adapter._authorize(update(TEST_USER_ID))) is True
    denied = update(9)
    assert asyncio.run(telegram_adapter._authorize(denied)) is False
    assert denied.effective_message.replies == ["⛔ Unauthorized"]


def test_fanout_preserves_input_order():
    original = pi_pool.run_pi_rpc

    def fake(prompt, **kwargs):
        time.sleep({"first": 0.12, "second": 0.01, "third": 0.05}[prompt])
        return pi_pool.PiResult(prompt, 1, 0)

    pi_pool.run_pi_rpc = fake
    try:
        results = pi_pool.fanout(["first", "second", "third"], n_workers=3)
    finally:
        pi_pool.run_pi_rpc = original
    assert [result.text for result in results] == ["first", "second", "third"]


def test_fallback_is_pi_not_hermes():
    original = pi_pool.run_pi_rpc

    def fake(prompt, **kwargs):
        return pi_pool.PiResult("PI_ONLY", 1, 0)

    pi_pool.run_pi_rpc = fake
    try:
        result = hermes_fallback.smart_route(
            "ambiguous chat",
            {"cwd": "/root", "user_id": "test", "channel": "test"},
        )
    finally:
        pi_pool.run_pi_rpc = original
    assert result["status"] == "ok"
    assert result["via"] == "pi_fallback"
    assert result["result"] == "PI_ONLY"


def test_test_pipeline_reports_missing_framework():
    with tempfile.TemporaryDirectory() as directory:
        assert pi_pool.pipeline_test_run(directory).startswith("No test framework")


def main():
    tests = [
        test_router_cases,
        test_metrics_wrapper,
        test_file_extraction_blocks_absolute_paths,
        test_allowlist,
        test_fanout_preserves_input_order,
        test_fallback_is_pi_not_hermes,
        test_test_pipeline_reports_missing_framework,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"PASS {len(tests)}/{len(tests)} regression tests")


if __name__ == "__main__":
    main()
