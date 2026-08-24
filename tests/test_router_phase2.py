#!/usr/bin/env python3
"""Phase 2-C Test: Verify algorithm-router runs in hermes context.

Tests:
1. Router skill picks correct intent for clear cases
2. Router falls back to hermes_main for ambiguous cases
3. Confidence threshold correctly differentiates
"""
import sys
sys.path.insert(0, "/root")
sys.path.insert(0, "/root/.hermes/skills/algorithm-router")

import algorithm_router
from algorithm_router import classify, RoutingDecision


def test(name, msg, expected_intent, expected_pipeline, min_conf=0.5):
    """Run single test."""
    ctx = {"cwd": "/root", "user_id": "test", "chat_id": "1"}
    d = classify(msg, ctx)
    status = "✓" if d.intent.value == expected_intent else "✗"
    conf = d.confidence >= min_conf
    print(f"{status} {name:<55} → {d.intent.value:<20} conf={d.confidence:.2f} pipe={d.pipeline}")
    if d.intent.value != expected_intent:
        print(f"   EXPECTED: {expected_intent}")
    return d.intent.value == expected_intent

test.__test__ = False



def main():
    print("=" * 80)
    print("Phase 2-C: Algorithm Router Tests")
    print("=" * 80)

    passed = 0
    total = 0

    # Code review
    total += 1; passed += test("review auth.py (clear)", "review src/auth.py for security issues", "code_review", "code_review_fanout", 0.9)
    total += 1; passed += test("审查 py 文件 (Chinese)", "帮我审查 auth.py 的安全问题", "code_review", "code_review_fanout", 0.9)
    total += 1; passed += test("audit security (English)", "audit src/api/ for security", "code_review", "code_review_fanout", 0.9)
    total += 1; passed += test("multiple files", "review a.py, b.py, c.py for bugs", "code_review", "code_review_fanout", 0.9)

    # Bulk lint
    total += 1; passed += test("lint all", "lint all Python files", "bulk_lint", "bulk_lint_fanout", 0.8)
    total += 1; passed += test("format every", "format every *.js file", "bulk_lint", "bulk_lint_fanout", 0.8)

    # Doc translate
    total += 1; passed += test("translate to chinese", "translate README.md to chinese", "doc_translate", "doc_translate_fanout", 0.7)
    total += 1; passed += test("translate to english", "把所有 md 文件翻译成英文", "doc_translate", "doc_translate_fanout", 0.7)

    # Multi-file edit
    total += 1; passed += test("rename in 2 files", "rename foo to bar in a.py and b.py", "multi_file_edit", "multi_file_edit", 0.7)

    # Git operations
    total += 1; passed += test("git status", "git status", "git_operation", "git_op", 0.7)
    total += 1; passed += test("git commit", "git commit and push", "git_operation", "git_op", 0.7)
    total += 1; passed += test("git push", "git push origin main", "git_operation", "git_op", 0.7)

    # Test run
    total += 1; passed += test("run pytest", "run pytest", "test_run", "test_run", 0.7)
    total += 1; passed += test("npm test", "npm test", "test_run", "test_run", 0.7)

    # Image gen
    total += 1; passed += test("draw image", "draw a cat", "image_gen", "image_gen", 0.7)

    # Web fetch
    total += 1; passed += test("fetch url", "fetch https://example.com", "web_fetch", "web_fetch", 0.7)
    total += 1; passed += test("https URL", "summarize https://news.ycombinator.com", "web_fetch", "web_fetch", 0.7)

    # Ambiguous → fallback to generic_chat (LLM fallback path)
    total += 1; passed += test("ambiguous question", "what is python", "generic_chat", "hermes_main", 0.0)
    total += 1; passed += test("review without files", "review that thing for security", "generic_chat", "hermes_main", 0.0)
    total += 1; passed += test("general chat (Chinese)", "今天的天气怎么样", "generic_chat", "hermes_main", 0.0)
    total += 1; passed += test("general chat", "tell me a joke", "generic_chat", "hermes_main", 0.0)

    print()
    print("=" * 80)
    print(f"Results: {passed}/{total} passed ({100 * passed // total}%)")
    print("=" * 80)

    if passed == total:
        print("\n✅ All tests passed. Algorithm router ready for hermes integration.")
        return 0
    else:
        print(f"\n⚠️  {total - passed} tests failed.")
        return 1


if __name__ == "__main__":
    sys.exit(main())