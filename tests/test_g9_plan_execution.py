#!/usr/bin/env python3
"""G9: Sequential Plan Execution + Production Result Delivery — acceptance test.

Fixes two production defects found in the G1/G6 rollout:

  1. plan_steps never advanced. ``default_plan`` emits 2–4 sub-goals but
     ``state.current_step`` stayed 0 forever, so the decider re-read step 0
     on every turn until ``max_turns`` forced a stop with an error. Multi-step
     plans could never complete — G9 adds step advancement on verify-pass and
     clean termination (``plan_complete=True``) when all steps are done.

  2. history entries carried no ``result`` key. The production factory
     (agent_loop_factory.run_via_loop) extracts the final answer from
     ``state.history[-1][\"result\"]`` — it was always None, so the AgentLoop
     path silently returned no text and every message fell back to legacy.
     G9 stores ``result`` + ``metadata`` in each observation entry.

G9 semantics introduced here:
  * verify-pass on a plan-worthy loop advances ``current_step`` (only when
    ``verify`` is wired; plan-without-verify keeps the advisory behaviour).
  * ``attempt`` is a per-step retry budget: it resets on step advancement, so
    ``max_attempts`` bounds retries per sub-goal, not per whole run.
  * the last verified step sets ``plan_complete=True`` and ``done=True`` —
    the loop terminates cleanly with the final result, no error, no max_turns.
  * give-up errors now name the failed step ("step 2/3 (...)").

No LLM calls, no network, no Telegram. Runs in <1 second.

Run: python3 tests/test_g9_plan_execution.py
"""
from __future__ import annotations
import os
import sys
import logging

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("test-g9")

_HERE = os.path.dirname(os.path.abspath(__file__))
_ALGO = os.path.dirname(_HERE)
sys.path.insert(0, os.path.join(_ALGO, "algorithm", "utils"))
sys.path.insert(0, os.path.join(_ALGO, "algorithm", "storage"))
sys.path.insert(0, _ALGO)

from agent_loop import (  # noqa: E402
    AgentLoop, AgentState, AgentAction, AgentObservation,
    build_default_loop,
)


def header(name: str) -> None:
    print(f"\n=== {name} ===")


PASS = "\033[32m✓\033[0m"
FAIL = "\033[31m✗\033[0m"


# ---------------------------------------------------------------------------
# Helpers: a plan-worthy 3-step loop whose decider always pipelines
# (mirrors the production decide() which returns kind="pipeline" and never
# kind="final" — before G9 this combination could never terminate cleanly).
# ---------------------------------------------------------------------------
def make_loop(**kw):
    return AgentLoop(
        decide=kw.pop("decide"),
        act=kw.pop("act"),
        observe=kw.pop("observe"),
        max_turns=kw.pop("max_turns", 10),
        plan=kw.pop("plan", lambda s: ["step a", "step b", "step c"]),
        verify=kw.pop("verify", lambda obs, s: obs.kind == "ok"),
        reflect=kw.pop("reflect", lambda obs, s: "retry: transient"),
        **kw,
    )


# ---------------------------------------------------------------------------
# Test 1: sequential advancement + clean completion (no final action needed)
# ---------------------------------------------------------------------------
def test_sequential_advancement_clean_completion():
    header("Test 1: 3-step plan advances 0→1→2→3 and terminates cleanly")
    seen = []

    def decide(state):
        seen.append(state.plan_steps[state.current_step])
        return AgentAction(kind="pipeline", intent="x", payload={})

    def act(action, state):
        step = state.plan_steps[state.current_step]
        return AgentObservation(kind="ok", result=f"done {step} — a substantive answer")

    def observe(obs, state):
        state.history.append({"turn": state.turn, "kind": obs.kind, "result": obs.result})

    loop = make_loop(decide=decide, act=act, observe=observe, max_turns=10)
    s = AgentState(message="review this", user_id="u1", channel="cli")
    final = loop.run(s)

    assert seen == ["step a", "step b", "step c"], f"steps executed out of order: {seen}"
    assert final.done is True, "loop must terminate"
    assert final.error is None, f"clean completion must have no error, got {final.error!r}"
    assert final.turn == 3, f"3 steps → 3 turns, got {final.turn}"
    assert final.current_step == 3, f"cursor must land on 3, got {final.current_step}"
    assert final.plan_complete is True, "all steps verified → plan_complete must be True"
    assert final.attempt == 0, f"no failures → attempt must be 0, got {final.attempt}"
    print(f"{PASS} 3 turns, steps in order, plan_complete=True, error=None")


# ---------------------------------------------------------------------------
# Test 2: max_turns would NOT have been hit — completion beats the cap
# ---------------------------------------------------------------------------
def test_completion_beats_max_turns():
    header("Test 2: plan completion happens before max_turns is reached")
    def decide(state):
        return AgentAction(kind="pipeline", intent="x", payload={})

    def act(action, state):
        return AgentObservation(kind="ok", result="substantive output for the step")

    def observe(obs, state):
        state.history.append({"turn": state.turn})

    # max_turns=2 < 3 steps: without G9 the loop would force-stop with an
    # error at turn 2. With G9, step 2 is verified at turn 2 → completion is
    # only reached after 3 steps, so max_turns still bounds the run — but a
    # 2-step plan at max_turns=5 must end at turn 2, not run to 5.
    loop = make_loop(decide=decide, act=act, observe=observe, max_turns=5,
                     plan=lambda s: ["s1", "s2"])
    s = AgentState(message="m", user_id="u1", channel="cli")
    final = loop.run(s)
    assert final.turn == 2, f"2-step plan should end at turn 2, got {final.turn}"
    assert final.plan_complete is True
    assert final.error is None
    print(f"{PASS} 2-step plan ended at turn 2/5 with plan_complete=True")


# ---------------------------------------------------------------------------
# Test 3: per-step retry budget — a failure on step N doesn't consume the
# budget of step N+1 (max_attempts=1 proves the reset is real)
# ---------------------------------------------------------------------------
def test_per_step_retry_budget():
    header("Test 3: attempt resets per step (max_attempts=1, 1 failure each)")
    fails_left = {"s1": 1, "s2": 1}

    def decide(state):
        return AgentAction(kind="pipeline", intent="x", payload={})

    def act(action, state):
        step = state.plan_steps[state.current_step]
        if fails_left.get(step, 0) > 0:
            fails_left[step] -= 1
            return AgentObservation(kind="error", error="transient failure")
        return AgentObservation(kind="ok", result=f"done {step} — a substantive answer")

    def observe(obs, state):
        state.history.append({"turn": state.turn, "kind": obs.kind})

    loop = make_loop(decide=decide, act=act, observe=observe, max_turns=10,
                     max_attempts=1, plan=lambda s: ["s1", "s2"])
    s = AgentState(message="m", user_id="u1", channel="cli")
    final = loop.run(s)

    # Without per-step reset: turn 3 (s2 first try) → attempt=2 > max_attempts=1
    # → premature give-up. With reset: s2 gets its own budget → 4 turns, done.
    assert final.turn == 4, f"expected 4 turns (fail,pass,fail,pass), got {final.turn}"
    assert final.plan_complete is True, "both steps must complete"
    assert final.error is None, f"no give-up expected, got {final.error!r}"
    assert final.current_step == 2
    print(f"{PASS} 2 steps × (1 fail + 1 pass) = 4 turns, both completed")


# ---------------------------------------------------------------------------
# Test 4: exhausted attempts on a specific step → error names the step
# ---------------------------------------------------------------------------
def test_exhausted_attempts_error_names_step():
    header("Test 4: give-up error mentions the failing step")
    def decide(state):
        return AgentAction(kind="pipeline", intent="x", payload={})

    def act(action, state):
        return AgentObservation(kind="error", error="perma-fail")

    def observe(obs, state):
        state.history.append({"turn": state.turn})

    loop = make_loop(decide=decide, act=act, observe=observe, max_turns=10,
                     max_attempts=2, plan=lambda s: ["stuck", "unreached"])
    s = AgentState(message="m", user_id="u1", channel="cli")
    final = loop.run(s)

    assert final.done is True
    assert final.plan_complete is False, "failed plan must not be complete"
    assert final.current_step == 0, "cursor must stay on the failing step"
    assert "plan-execute failed" in final.error, f"error: {final.error!r}"
    assert "step 1/2" in final.error, f"error should name step 1/2: {final.error!r}"
    assert "stuck" in final.error, f"error should include the step text: {final.error!r}"
    assert final.attempt >= 3, f"attempt should exceed max_attempts, got {final.attempt}"
    print(f"{PASS} error={final.error[:80]!r}")


# ---------------------------------------------------------------------------
# Test 5: legacy loop (no plan) totally unaffected
# ---------------------------------------------------------------------------
def test_legacy_loop_unaffected():
    header("Test 5: legacy decide/act/observe loop unchanged")
    def decide(state):
        if state.turn == 1:
            return AgentAction(kind="classify")
        return AgentAction(kind="final")

    def act(action, state):
        return AgentObservation(kind="ok", result="x" * 30)

    def observe(obs, state):
        state.history.append({"turn": state.turn})

    loop = AgentLoop(decide, act, observe, max_turns=5)
    s = AgentState(message="hi", user_id="u1", channel="cli")
    final = loop.run(s)

    assert final.done is True
    assert final.turn == 2, f"legacy loop should end at turn 2, got {final.turn}"
    assert final.plan_steps == []
    assert final.current_step == 0, "no plan → cursor must stay 0"
    assert final.plan_complete is False, "no plan → plan_complete must stay False"
    assert final.attempt == 0
    print(f"{PASS} legacy loop identical (turn={final.turn}, plan untouched)")


# ---------------------------------------------------------------------------
# Test 6: plan WITHOUT verify stays advisory (no advancement)
# ---------------------------------------------------------------------------
def test_plan_without_verify_advisory():
    header("Test 6: plan() wired but verify=None → advisory, control flow unchanged")
    seen = []

    def decide(state):
        step = state.plan_steps[state.current_step] if state.plan_steps else None
        seen.append(step)
        if state.turn == 1:
            return AgentAction(kind="pipeline", intent="x", payload={})
        return AgentAction(kind="final")

    def act(action, state):
        return AgentObservation(kind="ok", result="y" * 30)

    def observe(obs, state):
        state.history.append({"turn": state.turn})

    loop = AgentLoop(decide, act, observe, max_turns=5,
                     plan=lambda s: ["advisory step"])
    s = AgentState(message="m", user_id="u1", channel="cli")
    final = loop.run(s)

    assert final.turn == 2, "decider drives the loop (pipeline then final)"
    assert final.current_step == 0, "no verify → no advancement"
    assert final.plan_complete is False
    assert final.error is None
    assert seen == ["advisory step", "advisory step"], f"step context read each turn: {seen}"
    print(f"{PASS} advisory plan: cursor stays 0, decider-driven termination")


# ---------------------------------------------------------------------------
# Test 7: decider stops early with kind="final" → done but NOT plan_complete
# ---------------------------------------------------------------------------
def test_early_final_stop():
    header("Test 7: early final action → done=True, plan_complete=False")
    def decide(state):
        if state.turn == 1:
            return AgentAction(kind="pipeline", intent="x", payload={})
        return AgentAction(kind="final")

    def act(action, state):
        return AgentObservation(kind="ok", result="z" * 30)

    def observe(obs, state):
        state.history.append({"turn": state.turn})

    loop = make_loop(decide=decide, act=act, observe=observe, max_turns=10)
    s = AgentState(message="m", user_id="u1", channel="cli")
    final = loop.run(s)

    assert final.done is True
    assert final.current_step == 2, "steps 0+1 verified before the decider stopped"
    assert final.plan_complete is False, "only 2/3 steps done"
    assert final.error is None
    print(f"{PASS} early final stop keeps plan_complete=False (2/3 steps)")


# ---------------------------------------------------------------------------
# Test 8: history entries now carry result + metadata (factory delivery fix)
# ---------------------------------------------------------------------------
def test_history_carries_result_and_metadata():
    header("Test 8: observe() stores result + metadata for the factory")
    loop = make_loop(
        decide=lambda s: AgentAction(kind="pipeline", intent="x", payload={}),
        act=lambda a, s: AgentObservation(
            kind="ok", result="the final answer text",
            metadata={"via": "pipeline", "pipeline": "code_review"},
        ),
        observe=lambda obs, s: s.history.append({"turn": s.turn}),
        max_turns=5,
    )
    # Use the real build_default_loop observer: it must now record result.
    from agent_loop import build_default_loop as _bdl
    _probe = _bdl(on_progress=None, max_turns=5)
    loop.observe = _probe.observe

    s = AgentState(message="m", user_id="u1", channel="cli")
    final = loop.run(s)

    assert final.done is True
    assert final.history, "history must be populated"
    last = final.history[-1]
    assert last.get("result") == "the final answer text", \
        f"history[-1] must carry result, got {last.get('result')!r}"
    assert last.get("metadata", {}).get("pipeline") == "code_review", \
        f"metadata must survive, got {last.get('metadata')!r}"
    print(f"{PASS} history[-1] = {{kind, result, metadata, ...}} — factory can extract text")


# ---------------------------------------------------------------------------
# Test 9: on_progress events — plan → plan_step_done×N → plan_complete
# ---------------------------------------------------------------------------
def test_progress_events_sequence():
    header("Test 9: progress events fire plan → plan_step_done×2 → plan_complete")
    events = []

    def on_progress(event, info):
        events.append((event, dict(info)))

    def decide(state):
        return AgentAction(kind="pipeline", intent="x", payload={})

    def act(action, state):
        return AgentObservation(kind="ok", result="w" * 30)

    def observe(obs, state):
        state.history.append({"turn": state.turn})

    loop = make_loop(decide=decide, act=act, observe=observe, max_turns=10,
                     plan=lambda s: ["e1", "e2"])
    s = AgentState(message="m", user_id="u1", channel="cli")
    # AgentLoop takes on_progress in __init__ — rebuild with it wired.
    loop.on_progress = on_progress
    loop.run(s)

    names = [e for e, _ in events]
    assert names.count("plan") == 1, f"plan fires once, got {names}"
    assert names.count("plan_step_done") == 2, f"2 steps → 2 step_done, got {names}"
    assert names.count("plan_complete") == 1, f"plan_complete fires once, got {names}"
    step_idx = [info["step_index"] for n, info in events if n == "plan_step_done"]
    assert step_idx == [0, 1], f"steps complete in order, got {step_idx}"
    complete_info = [info for n, info in events if n == "plan_complete"][0]
    assert complete_info["step_count"] == 2
    print(f"{PASS} event sequence: {names}")


# ---------------------------------------------------------------------------
# Test 10: exhausted attempts WITHOUT reflect wired → max_turns still bounds
# ---------------------------------------------------------------------------
def test_max_turns_bounds_when_never_done():
    header("Test 10: verify fails + no reflect → loop bounded by max_turns")
    def decide(state):
        return AgentAction(kind="pipeline", intent="x", payload={})

    def act(action, state):
        return AgentObservation(kind="error", error="always fails")

    def observe(obs, state):
        state.history.append({"turn": state.turn})

    loop = AgentLoop(decide, act, observe, max_turns=4,
                     plan=lambda s: ["p"], verify=lambda o, s: o.kind == "ok",
                     reflect=None)
    s = AgentState(message="m", user_id="u1", channel="cli")
    final = loop.run(s)

    assert final.done is True, "loop must terminate"
    assert final.turn == 4, f"must stop at max_turns, got {final.turn}"
    assert "max_turns" in (final.error or ""), f"error should mention max_turns: {final.error!r}"
    assert final.plan_complete is False
    print(f"{PASS} bounded at max_turns={final.turn}, no infinite loop")


# ---------------------------------------------------------------------------
# Test 11: build_default_loop end-to-end — history delivers result (factory path)
# ---------------------------------------------------------------------------
def test_build_default_loop_observe_delivers_result():
    header("Test 11: build_default_loop observe() feeds the factory extractor")
    loop = build_default_loop(on_progress=None, max_turns=5,
                              enable_plan_execute=True)

    def decide(state):
        state.intent = "code_review"
        return AgentAction(kind="pipeline", intent="code_review",
                           payload={"pipeline": "code_review"})

    def act(action, state):
        return AgentObservation(
            kind="ok", result="Review complete: found 2 issues, both minor.",
            metadata={"via": "pipeline", "pipeline": "code_review"},
        )

    loop.decide = decide
    loop.act = act
    s = AgentState(message="review x.py", user_id="u1", channel="cli")
    final = loop.run(s)

    assert final.done is True, "3-step code_review plan must complete"
    assert final.plan_complete is True, f"plan must complete, got {final}"
    last = final.history[-1]
    assert isinstance(last.get("result"), str) and len(last["result"]) >= 16, \
        f"factory needs history[-1][result], got {last!r}"
    # The exact extraction the production factory performs:
    obs_text = last.get("result") if isinstance(last.get("result"), str) and last["result"].strip() else None
    assert obs_text is not None and "Review complete" in obs_text
    print(f"{PASS} plan_complete=True, factory extraction yields: {obs_text[:40]!r}")


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    tests = [
        test_sequential_advancement_clean_completion,
        test_completion_beats_max_turns,
        test_per_step_retry_budget,
        test_exhausted_attempts_error_names_step,
        test_legacy_loop_unaffected,
        test_plan_without_verify_advisory,
        test_early_final_stop,
        test_history_carries_result_and_metadata,
        test_progress_events_sequence,
        test_max_turns_bounds_when_never_done,
        test_build_default_loop_observe_delivers_result,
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
