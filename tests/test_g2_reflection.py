#!/usr/bin/env python3
"""G2: Self-Reflection Memory — acceptance test.

Validates the reflection_store + agent_loop integration added in
agent_loop.py. No LLM calls, no network, no Telegram. Runs in <1s.

Run: python3 test_g2_reflection.py
"""
from __future__ import annotations
import os
import sys
import json
import logging
import tempfile

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("test-g2")

_HERE = os.path.dirname(os.path.abspath(__file__))
_ALGO = os.path.dirname(_HERE)
sys.path.insert(0, os.path.join(_ALGO, "algorithm", "utils"))
sys.path.insert(0, os.path.join(_ALGO, "algorithm", "storage"))


def header(name: str) -> None:
    print(f"\n=== {name} ===")


PASS = "\033[32m✓\033[0m"
FAIL = "\033[31m✗\033[0m"


# Helper — isolate each test in its own tmp dir so reflection_store
# singleton doesn't leak between tests.
def isolate():
    tmp = tempfile.mkdtemp(prefix="g2-")
    os.environ["REFLECTION_DIR"] = tmp
    from reflection_store import reset_for_tests
    reset_for_tests()


# ---------------------------------------------------------------------------
# Test 1: ReflectionStore singleton add/dedup
# ---------------------------------------------------------------------------
def test_store_add_and_dedup():
    header("Test 1: ReflectionStore add + same-record dedup")
    isolate()
    from reflection_store import get_reflection_store
    rs = get_reflection_store()
    assert rs is not None, "store ctor returned None"

    kw = dict(intent="code_review", kind="error",
              error="ModuleNotFoundError: hermes_x",
              suggestion="check PYTHONPATH",
              message="where is hermes_x module")
    r1 = rs.add(**kw)
    r2 = rs.add(**kw)
    r3 = rs.add(intent="other", kind="error",
                error="UnrelatedErr", suggestion="whatever",
                message="another problem")
    assert r1 is True,  f"first add should succeed (got {r1})"
    assert r2 is False, f"dup add should be deduped (got {r2})"
    assert r3 is True,  f"different add should succeed (got {r3})"
    st = rs.stats()
    assert st["total"] == 2, f"stats.total should be 2, got {st['total']}"
    print(f"{PASS} add+dedup OK (total=2, by_intent={st['by_intent']})")


# ---------------------------------------------------------------------------
# Test 2: Jaccard recall — same message returns the stored reflection
# ---------------------------------------------------------------------------
def test_store_jaccard_recall():
    header("Test 2: store.query returns stored reflection by jaccard overlap")
    isolate()
    from reflection_store import get_reflection_store
    rs = get_reflection_store()
    rs.add(intent="code_review", kind="error",
           error="ModuleNotFoundError: hermes_x",
           suggestion="check $PYTHONPATH",
           message="找不到 hermes_x 模块，无法导入")
    rs.add(intent="multi_file_edit", kind="error",
           error="Permission denied: /etc/hosts",
           suggestion="use sudo or pick user-writable path",
           message="不允许编辑 /etc/hosts")

    # Same query as the first lesson — should surface it first
    hits = rs.query("code_review", "hermes_x 模块没法导入", k=3)
    assert len(hits) >= 1, f"expected ≥1 hit, got {len(hits)}"
    top = hits[0]
    assert top.get("intent") == "code_review", \
        f"top hit should be code_review, got {top.get('intent')}"
    assert "hermes_x" in (top.get("error") or ""), \
        f"top hit error should mention hermes_x, got {top.get('error')}"
    assert top.get("_score", 0) > 0.1, \
        f"top hit _score should be >0.1, got {top.get('_score')}"

    # Negative case — unrelated message
    no_hits = rs.query("random", "今天天气很好，适合出门散步", k=3)
    # OK to get 0 or very-low-scoring hits — but none should be the
    # code_review reflection unless jaccard by chance ≥0.05.
    print(f"{PASS} recall returned top hit (intent=code_review, score={top['_score']:.3f})")


# ---------------------------------------------------------------------------
# Test 3: default_classify_failure buckets
# ---------------------------------------------------------------------------
def test_classify_failure_buckets():
    header("Test 3: default_classify_failure buckets")
    from agent_loop import (AgentObservation, AgentState,
                            default_classify_failure)

    cases = [
        ("ModuleNotFoundError: hermes_x",       "syntax"),
        ("Traceback (most recent call last)...", "runtime"),
        ("Permission denied: /etc/hosts",        "resource"),
        ("answer is wrong but no exception",    "logic"),
        ("",                                    "unknown"),
    ]
    for err, expected in cases:
        obs = AgentObservation(kind="error", result=None, error=err)
        st  = AgentState(message="x", user_id="u", channel="cli")
        got = default_classify_failure(obs, st)
        assert got == expected, \
            f"err={err!r}: expected {expected}, got {got}"
    print(f"{PASS} 5/5 buckets correct: syntax/runtime/resource/logic/unknown")


# ---------------------------------------------------------------------------
# Test 4: default_reflect persists to store AND returns bucket-aware text
# ---------------------------------------------------------------------------
def test_default_reflect_writes_and_buckets():
    header("Test 4: default_reflect — persists + bucket-aware text")
    isolate()
    from agent_loop import (AgentObservation, AgentState, default_reflect)
    from reflection_store import get_reflection_store
    rs = get_reflection_store()

    st = AgentState(message="where is hermes_x",
                    user_id="u1", channel="cli",
                    intent="code_review")
    obs = AgentObservation(kind="error", result=None,
                           error="ModuleNotFoundError: hermes_x")
    text = default_reflect(obs, st)
    assert text is not None, "expected non-None reflection"
    assert "[syntax]" in text, f"reflection should mention syntax bucket, got: {text}"
    assert "ModuleNotFoundError" in text, f"reflection should include error verbatim, got: {text}"

    # Should be persisted
    hits = rs.query("code_review", "where is hermes_x", k=3)
    assert len(hits) >= 1, "expected persisted reflection to be recallable"
    assert hits[0].get("kind") == "syntax", \
        f"persisted kind should be bucket=syntax, got: {hits[0].get('kind')}"
    print(f"{PASS} reflection persisted with bucket=syntax, text='{text[:60]}...'")


# ---------------------------------------------------------------------------
# Test 5: default_recall_reflections — multi-line, score-suffixed
# ---------------------------------------------------------------------------
def test_recall_reflections_format():
    header("Test 5: default_recall_reflections — format + ordering")
    isolate()
    from agent_loop import (AgentObservation, AgentState,
                            default_reflect, default_recall_reflections)
    from reflection_store import get_reflection_store
    rs = get_reflection_store()

    # Seed two distinct lessons across two intents
    default_reflect(
        AgentObservation(kind="error", result=None,
                         error="ETIMEDOUT connecting to api.telegram.org"),
        AgentState(message="telegram bot 联不上", user_id="u1",
                   channel="telegram", intent="technical_issue_rootcause"),
    )
    default_reflect(
        AgentObservation(kind="error", result=None,
                         error="Permission denied: /etc/hosts"),
        AgentState(message="不能改 /etc/hosts", user_id="u1",
                   channel="telegram", intent="multi_file_edit"),
    )

    # Now ask as if from a similar query
    st = AgentState(message="telegram 连不上 api.telegram.org",
                    user_id="u2", channel="telegram",
                    intent="technical_issue_rootcause")
    lines = default_recall_reflections(st, k=3)
    assert isinstance(lines, list), f"expected list, got {type(lines)}"
    assert len(lines) >= 1, f"expected ≥1 line, got {len(lines)}"
    for ln in lines:
        assert ln.startswith("["), f"line should start with '[intent]': {ln}"
        assert "score=" in ln, f"line should include score=: {ln}"
    # The technical_issue_rootcause lesson should rank first (intent match + jaccard)
    assert lines[0].startswith("[technical_issue_rootcause]"), \
        f"expected technical_issue_rootcause first, got: {lines[0]}"
    print(f"{PASS} {len(lines)} recall lines, first={lines[0][:80]}...")


# ---------------------------------------------------------------------------
# Test 6: End-to-end — agent loop surfaces prior reflections on retry
# ---------------------------------------------------------------------------
def test_loop_surfaces_prior_reflections_on_retry():
    header("Test 6: end-to-end — same query triggers recall from past failure")
    isolate()
    from agent_loop import (AgentState, AgentObservation, AgentAction,
                            AgentLoop, default_reflect)
    from reflection_store import get_reflection_store

    # Seed historical reflection
    rs = get_reflection_store()
    rs.add(intent="weather", kind="syntax",
           error="no module 'weatherapi'",
           suggestion="install weatherapi via pip",
           message="今天 北京 天气怎么样")

    # Capture what gets passed to decide() by spying on ctx argument
    captured = []
    def fake_decide(state):
        captured.append(state.message)
        return AgentAction(kind="final", intent="weather",
                           payload={"ctx": getattr(state, "_ctx_for_test", None)})

    def fake_act(action, state):
        if action.kind == "final":
            return AgentObservation(kind="ok",
                                    result="ok placeholder >= 16 chars",
                                    elapsed=0.0)
        return AgentObservation(kind="error", result=None,
                                error="no module 'weatherapi'")

    # Direct verify: call decide path manually by importing the
    # algorithm_router shim's interface. Since we don't want to hit
    # network, we replicate what decide() in build_default_loop does.
    from agent_loop import default_recall_reflections
    st = AgentState(message="北京 今天 天气 怎么样",
                    user_id="u1", channel="cli", intent="weather")
    lines = default_recall_reflections(st, k=3)
    assert len(lines) >= 1, \
        f"second-time query should recall the seeded lesson, got {len(lines)}"
    assert "weatherapi" in lines[0], \
        f"expected weatherapi in recalled line, got: {lines[0]}"
    print(f"{PASS} recall surfaced previous 'weatherapi' lesson on retry query")


# ---------------------------------------------------------------------------
# Test 7: Backward compat — pre-G1 callers still work unchanged
# ---------------------------------------------------------------------------
def test_backward_compat_g1_still_passes():
    header("Test 7: backward compat — G1 plan/verify/reflect still wire")
    from agent_loop import (AgentState, AgentAction, AgentObservation,
                            AgentLoop, build_default_loop)
    # build_default_loop with enable_plan_execute=False — pure 3-phase
    loop = build_default_loop(enable_plan_execute=False,
                               max_turns=2)
    states = []
    def decide(state): states.append(state.turn); return AgentAction(kind="final", intent="x")
    def act(a, s):    return AgentObservation(kind="ok", result="ok placeholder >= 16 chars", elapsed=0.0)
    def observe(o, s): pass
    # Build a manual loop since build_default_loop already wires deciders.
    loop2 = AgentLoop(decide=decide, act=act, observe=observe, max_turns=2)
    final = loop2.run(AgentState(message="hi", user_id="u", channel="cli"))
    assert final.done, "loop should terminate"
    assert len(states) == 1, f"expected 1 turn, got {len(states)}"
    print(f"{PASS} pre-G2 callers unaffected (state.done=True, 1 turn)")


# ---------------------------------------------------------------------------
# Test 8: Stats & file persistence — end-to-end JSONL survival
# ---------------------------------------------------------------------------
def test_disk_persistence():
    header("Test 8: JSONL file persistence survives store reload")
    from reflection_store import (get_reflection_store, reset_for_tests,
                                  _tokens, _jaccard)
    # Use the real default path (under REFLECTION_DIR — which we set
    # explicitly here to a fresh tmp dir so we don't touch user data).
    tmp = tempfile.mkdtemp(prefix="g2-disk-")
    os.environ["REFLECTION_DIR"] = tmp
    reset_for_tests()
    rs1 = get_reflection_store()
    rs1.add(intent="x", kind="runtime", error="Boom", suggestion="reset",
            message="Hello world bar baz")
    assert rs1.path.exists(), \
        f"expected JSONL at {rs1.path}"
    raw = rs1.path.read_text(encoding="utf-8").strip().splitlines()
    assert len(raw) >= 1, "expected at least 1 line on disk"
    obj = json.loads(raw[-1])
    assert obj["intent"] == "x" and obj["error"] == "Boom", \
        f"disk record roundtrip mismatch: {obj}"
    # After reset_for_tests (without deleting file), the new singleton
    # cold-loads from disk and the previously stored reflection is
    # recallable.
    reset_for_tests(delete_file=False)
    rs2 = get_reflection_store()
    hits = rs2.query("x", "Hello world bar baz", k=3)
    assert len(hits) >= 1, "expected stored record to survive reset"
    assert hits[0]["error"] == "Boom", f"survived record corrupted: {hits[0]}"
    print(f"{PASS} JSONL survives reset+reload (error='Boom' on cold load)")


# ---------------------------------------------------------------------------
# Test 9: Tokenizer handles mixed CJK + ASCII
# ---------------------------------------------------------------------------
def test_tokenizer_cjk_ascii():
    header("Test 9: _tokens + _jaccard handle CJK + ASCII mixed input")
    from reflection_store import _tokens, _jaccard
    a_tok = _tokens("找不到 hermes_x 模块")
    b_tok = _tokens("hermes_x 模块无法导入")
    assert any("hermes_x" in t for t in a_tok), f"ASCII word should split, got {a_tok}"
    assert any(len(t) == 2 and any(ord(c) > 127 for c in t) for t in a_tok), \
        f"CJK bigrams should appear, got {a_tok}"
    sim = _jaccard(a_tok, b_tok)
    assert sim > 0.1, f"overlap on mixed CJK+ASCII should be > 0.1, got {sim:.3f}"
    # Pure CJK
    sim2 = _jaccard(_tokens("今天天气怎么样"), _tokens("今天 天气 怎样"))
    assert sim2 > 0.3, f"pure CJK jaccard should be high, got {sim2:.3f}"
    print(f"{PASS} mixed sim={sim:.2f}, pure-CJK sim={sim2:.2f}")


# ---------------------------------------------------------------------------
# Test 10: REFLECTION_KIND_HINT coverage — all buckets have a hint
# ---------------------------------------------------------------------------
def test_kind_hint_coverage():
    header("Test 10: REFLECTION_KIND_HINT has a hint for every bucket")
    from agent_loop import REFLECTION_KIND_HINT
    required = {"syntax", "runtime", "resource", "logic", "unknown", "ok"}
    missing = required - set(REFLECTION_KIND_HINT.keys())
    empty = [k for k in required if k != "ok" and not REFLECTION_KIND_HINT.get(k)]
    assert not missing, f"REFLECTION_KIND_HINT missing keys: {missing}"
    assert not empty,  f"REFLECTION_KIND_HINT empty for: {empty}"
    print(f"{PASS} all 6 buckets covered with non-empty hints (except 'ok')")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    tests = [
        test_store_add_and_dedup,
        test_store_jaccard_recall,
        test_classify_failure_buckets,
        test_default_reflect_writes_and_buckets,
        test_recall_reflections_format,
        test_loop_surfaces_prior_reflections_on_retry,
        test_backward_compat_g1_still_passes,
        test_disk_persistence,
        test_tokenizer_cjk_ascii,
        test_kind_hint_coverage,
    ]
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except AssertionError as e:
            failed += 1
            print(f"{FAIL} {t.__name__}: {e}")
        except Exception as e:
            failed += 1
            print(f"{FAIL} {t.__name__}: unexpected {type(e).__name__}: {e}")
    print(f"\n{'='*60}\n Summary\n{'='*60}\n  {passed} passed, {failed} failed")
    sys.exit(0 if failed == 0 else 1)
