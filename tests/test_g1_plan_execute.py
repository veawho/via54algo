#!/usr/bin/env python3
"""G1: Plan-Execute-Verify-Reflect acceptance test.

Validates the four-stage agent loop extension added in agent_loop.py.
Test focuses on the three new hooks (plan/verify/reflect) and the
default implementations shipped with the module — no LLM calls, no
network, no Telegram. Runs in <1 second on a single core.

Run: python3 test_g1_plan_execute.py
"""
from __future__ import annotations
import os
import sys
import logging

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("test-g1")

# Resolve /root/via54algo/algorithm on sys.path
_HERE = os.path.dirname(os.path.abspath(__file__))
_ALGO = os.path.dirname(_HERE)
sys.path.insert(0, os.path.join(_ALGO, "algorithm", "utils"))
sys.path.insert(0, os.path.join(_ALGO, "algorithm", "storage"))


def header(name: str) -> None:
    print(f"\n=== {name} ===")


PASS = "\033[32m✓\033[0m"
FAIL = "\033[31m✗\033[0m"


# ---------------------------------------------------------------------------
# Test 1: default_plan produces a step list for plan-worthy intents
# ---------------------------------------------------------------------------
def test_default_plan_for_complex_intent():
    header("Test 1: default_plan — plan-worthy intent produces steps")
    from agent_loop import AgentState, default_plan

    s = AgentState(message="review this code", intent="code_review", confidence=0.9)
    steps = default_plan(s)
    assert isinstance(steps, list), f"plan should return list, got {type(steps)}"
    assert 2 <= len(steps) <= 5, f"plan should have 2-5 steps, got {len(steps)}"
    assert all(isinstance(s, str) and len(s) > 0 for s in steps), "all steps should be non-empty strings"
    print(f"{PASS} code_review → {len(steps)} steps: {steps[0][:40]}...")
    # Spot-check the right kinds of sub-goals
    joined = " ".join(steps).lower()
    assert "安全" in joined or "security" in joined, "code_review plan should mention security"
    assert "风格" in joined or "style" in joined or "bug" in joined, "code_review plan should mention style/bugs"
    print(f"{PASS} code_review plan covers security + style + summary")

    # Each plan-worthy intent must produce a non-empty plan
    from agent_loop import _PLAN_WORTHY_INTENTS
    for intent in _PLAN_WORTHY_INTENTS:
        s = AgentState(message=f"do {intent}", intent=intent, confidence=0.9)
        steps = default_plan(s)
        assert steps, f"plan-worthy intent {intent} should have a plan, got empty"
    print(f"{PASS} all {len(_PLAN_WORTHY_INTENTS)} plan-worthy intents produce plans")


def test_default_plan_for_simple_intent():
    header("Test 2: default_plan — simple intent produces no plan")
    from agent_loop import AgentState, default_plan

    s = AgentState(message="hi there", intent="generic_chat", confidence=0.95)
    assert default_plan(s) == [], "generic_chat with high conf should produce no plan"
    print(f"{PASS} generic_chat @ conf=0.95 → no plan (latency preserved)")

    s = AgentState(message="what time is it", intent="cron_report", confidence=0.9)
    assert default_plan(s) == [], "cron_report should produce no plan"
    print(f"{PASS} cron_report @ conf=0.9 → no plan")


def test_default_plan_low_confidence():
    header("Test 3: default_plan — low confidence triggers scope-clarify step")
    from agent_loop import AgentState, default_plan

    s = AgentState(message="maybe do X", intent="some_thing", confidence=0.5)
    steps = default_plan(s)
    assert steps, "low confidence should trigger a scope-clarify step"
    assert any("clarif" in s.lower() or "scope" in s.lower() for s in steps), \
        f"step should mention clarify/scope, got: {steps}"
    print(f"{PASS} conf=0.5 → 1 clarify step: {steps[0][:50]}")


# ---------------------------------------------------------------------------
# Test 4: default_verify accepts substance, rejects error markers
# ---------------------------------------------------------------------------
def test_default_verify_accepts_and_rejects():
    header("Test 4: default_verify — substance vs error markers")
    from agent_loop import AgentState, AgentObservation, default_verify

    s = AgentState(message="x", intent="code_review")
    good = AgentObservation(kind="ok", result="This is a thorough review of the file: found 2 issues at line 42.")
    bad_short = AgentObservation(kind="ok", result="ok")
    bad_error = AgentObservation(kind="ok", result="Error: file not found")
    bad_kind = AgentObservation(kind="error", error="boom")

    assert default_verify(good, s) is True, "substantive result should pass"
    assert default_verify(bad_short, s) is False, "<16 chars should fail"
    assert default_verify(bad_error, s) is False, "Error: prefix should fail"
    assert default_verify(bad_kind, s) is False, "obs.kind=error should fail"
    print(f"{PASS} accepts substantive result, rejects short / error-marked / obs.error")


# ---------------------------------------------------------------------------
# Test 5: default_reflect produces a useful hint
# ---------------------------------------------------------------------------
def test_default_reflect():
    header("Test 5: default_reflect — produces hint on failure, None on success")
    from agent_loop import AgentState, AgentObservation, default_reflect

    s = AgentState(message="x", intent="code_review")
    err_obs = AgentObservation(kind="error", error="timeout after 30s")
    ok_obs = AgentObservation(kind="ok", result="done")

    r1 = default_reflect(err_obs, s)
    assert r1 is not None and "timeout" in r1, f"reflection should include the error, got: {r1}"
    print(f"{PASS} error → reflection includes 'timeout': {r1!r}")

    r2 = default_reflect(ok_obs, s)
    assert r2 is None, f"success should yield no reflection, got: {r2}"
    print(f"{PASS} success → None (no reflection noise)")


# ---------------------------------------------------------------------------
# Test 6: AgentLoop wires plan/verify/reflect into run()
# ---------------------------------------------------------------------------
def test_loop_runs_plan_then_verify_then_reflect():
    header("Test 6: AgentLoop — plan → act → observe → verify → reflect pipeline")
    from agent_loop import (
        AgentLoop, AgentState, AgentAction, AgentObservation,
    )

    events = []

    def decide(state):
        # First turn: simulate classification, then final.
        if not state.intent:
            state.intent = "code_review"
            state.confidence = 0.85
            return AgentAction(kind="pipeline", intent="code_review", payload={"pipeline": "x"})
        return AgentAction(kind="final")

    def act(action, state):
        # Force a failing observation on first turn, success on second.
        if state.attempt == 0:
            return AgentObservation(kind="error", error="simulated downstream failure")
        return AgentObservation(kind="ok", result="A thorough review of the code: 3 issues found at line 7, 12, 25.")

    def observe(obs, state):
        state.history.append({"turn": state.turn, "kind": obs.kind})

    def plan(state):
        events.append(("plan_called", list(state.intent or "")))
        return ["scan for security issues", "check style", "summarise"]

    def verify(obs, state):
        events.append(("verify_called", obs.kind, len(str(obs.result or ""))))
        return obs.kind == "ok" and len(str(obs.result or "")) >= 16

    def reflect(obs, state):
        events.append(("reflect_called", obs.error or ""))
        return f"retry: previous error was {obs.error}"

    loop = AgentLoop(
        decide=decide, act=act, observe=observe,
        max_turns=10, plan=plan, verify=verify, reflect=reflect,
        max_attempts=3,
    )
    s = AgentState(message="review this code", user_id="u1", channel="cli")
    final = loop.run(s)

    # Plan fired once at the top.
    plan_calls = [e for e in events if e[0] == "plan_called"]
    assert len(plan_calls) == 1, f"plan() should fire exactly once, got {len(plan_calls)}"
    print(f"{PASS} plan() fired exactly once before any turn")

    # Verify fired on every turn.
    verify_calls = [e for e in events if e[0] == "verify_called"]
    assert len(verify_calls) >= 2, f"verify() should fire on each turn, got {len(verify_calls)}"
    print(f"{PASS} verify() fired on every turn ({len(verify_calls)} calls)")

    # Reflect fired exactly once (only the failing turn).
    reflect_calls = [e for e in events if e[0] == "reflect_called"]
    assert len(reflect_calls) == 1, f"reflect() should fire once on the failing turn, got {len(reflect_calls)}"
    print(f"{PASS} reflect() fired once on the failing turn")

    # Final state: reflection populated, attempt > 0, plan_steps recorded.
    assert s.plan_steps and len(s.plan_steps) == 3, f"plan_steps should be 3, got {s.plan_steps}"
    assert s.reflection and "retry" in s.reflection, f"reflection should be set, got {s.reflection}"
    assert s.verify_passed is True, f"final verify should pass, got {s.verify_passed}"
    # G9: the verified step advances the cursor (0 → 1). attempt is a per-
    # step retry budget and resets on step advancement, so it is 0 here even
    # though turn 1 failed once — the failure budget applies to the *current*
    # sub-goal, not the whole run. The decider stopped early (kind="final")
    # so plan_complete stays False.
    assert s.current_step == 1, f"G9: step 0 verified → current_step should be 1, got {s.current_step}"
    assert s.attempt == 0, f"G9: attempt resets on step advance, got {s.attempt}"
    assert s.plan_complete is False, "G9: early final stop → plan_complete must stay False"
    print(f"{PASS} state: plan_steps={len(s.plan_steps)} reflection={s.reflection[:30]!r} step={s.current_step} attempt={s.attempt}")


# ---------------------------------------------------------------------------
# Test 7: Backward compatibility — legacy three-phase callers unaffected
# ---------------------------------------------------------------------------
def test_backward_compat_legacy_loop():
    header("Test 7: backward compat — legacy three-phase loop unchanged")
    from agent_loop import AgentLoop, AgentState, AgentAction, AgentObservation

    def decide(state):
        if state.turn == 1:
            return AgentAction(kind="classify")
        return AgentAction(kind="final")

    def act(action, state):
        return AgentObservation(kind="ok" if action.kind == "final" else "error",
                                result="x" * 30, elapsed=0.001)

    def observe(obs, state):
        state.history.append({"turn": state.turn, "kind": obs.kind})

    # No plan/verify/reflect passed — must behave exactly like before.
    loop = AgentLoop(decide, act, observe, max_turns=5)
    s = AgentState(message="hi", user_id="u1", channel="cli")
    final = loop.run(s)

    assert final.done, "should terminate"
    assert final.turn == 2, f"expected 2 turns, got {final.turn}"
    assert s.plan_steps == [], "no plan() wired → plan_steps must stay empty"
    assert s.verify_passed is None, "no verify() wired → verify_passed must stay None"
    assert s.reflection is None, "no reflect() wired → reflection must stay None"
    assert s.attempt == 0, "no reflect() wired → attempt must stay 0"
    print(f"{PASS} legacy 3-phase loop unaffected (turn={final.turn}, plan_steps={s.plan_steps}, attempt={s.attempt})")


# ---------------------------------------------------------------------------
# Test 8: build_default_loop wires plan/verify/reflect when enable_plan_execute=True
# ---------------------------------------------------------------------------
def test_build_default_loop_plan_execute():
    header("Test 8: build_default_loop(enable_plan_execute=True) wires all 3 hooks")
    from agent_loop import build_default_loop, AgentLoop, AgentState

    loop = build_default_loop(on_progress=None, max_turns=5, enable_plan_execute=True)
    assert isinstance(loop, AgentLoop)
    assert loop.plan is not None, "plan should be wired when enable_plan_execute=True"
    assert loop.verify is not None, "verify should be wired when enable_plan_execute=True"
    assert loop.reflect is not None, "reflect should be wired when enable_plan_execute=True"
    assert loop.max_attempts >= 1, "max_attempts should be at least 1"
    print(f"{PASS} enable_plan_execute=True → plan/verify/reflect all wired (max_attempts={loop.max_attempts})")

    # And the inverse: default (False) → nothing wired
    loop2 = build_default_loop(on_progress=None, max_turns=5)
    assert loop2.plan is None, "plan must be None when enable_plan_execute=False (default)"
    assert loop2.verify is None, "verify must be None when enable_plan_execute=False (default)"
    assert loop2.reflect is None, "reflect must be None when enable_plan_execute=False (default)"
    print(f"{PASS} enable_plan_execute=False (default) → no plan/verify/reflect (backward compat)")


# ---------------------------------------------------------------------------
# Test 9: G1 terminator — exhausted attempts on a plan-worthy loop
# ---------------------------------------------------------------------------
def test_g1_exhausted_attempts_terminates_with_error():
    header("Test 9: G1 — exhausted attempts terminate the loop with an error")
    from agent_loop import AgentLoop, AgentState, AgentAction, AgentObservation

    def decide(state):
        if not state.intent:
            state.intent = "code_review"
            state.confidence = 0.9
        # Stay in pipeline until the planner gives up; final only on the
        # last desperate turn. This lets the verify→reflect→retry loop
        # actually accumulate attempts.
        if state.attempt >= 3:
            return AgentAction(kind="final")
        return AgentAction(kind="pipeline", intent="code_review", payload={"pipeline": "x"})

    def act(action, state):
        # Always fail (passes nothing to verify).
        return AgentObservation(kind="error", error="perma-fail")

    def observe(obs, state):
        state.history.append({"turn": state.turn})

    def plan(state):
        return ["only step"]

    def verify(obs, state):
        return obs.kind == "ok"

    def reflect(obs, state):
        return f"attempt {state.attempt + 1} failed"

    loop = AgentLoop(decide, act, observe, max_turns=10, max_attempts=2,
                     plan=plan, verify=verify, reflect=reflect)
    s = AgentState(message="review", user_id="u1", channel="cli")
    final = loop.run(s)
    # After the second verify failure (max_attempts=2 → bump to 3 → > max_attempts),
    # the loop should set state.error and terminate cleanly without
    # silently looping on the broken sub-task.
    assert final.error is not None, f"expected error on exhausted attempts, got {final.error!r}"
    assert "plan-execute failed" in final.error, f"error should mention plan-execute: {final.error!r}"
    assert final.attempt >= 3, f"attempt should be at least 3, got {final.attempt}"
    print(f"{PASS} loop terminated with plan-exhaustion error after {final.attempt} attempts: {final.error[:60]!r}")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    tests = [
        test_default_plan_for_complex_intent,
        test_default_plan_for_simple_intent,
        test_default_plan_low_confidence,
        test_default_verify_accepts_and_rejects,
        test_default_reflect,
        test_loop_runs_plan_then_verify_then_reflect,
        test_backward_compat_legacy_loop,
        test_build_default_loop_plan_execute,
        test_g1_exhausted_attempts_terminates_with_error,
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
