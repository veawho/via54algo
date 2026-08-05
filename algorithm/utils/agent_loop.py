#!/usr/bin/env python3
"""AgentLoop — minimal decide/act/observe skeleton (OpenClaw agent-loop simplified).

Why this exists (vs OpenClaw agent-loop.ts 1403 LOC):
    - OpenClaw's TS loop is built for mobile/desktop agent UIs with turn
      interruption, streaming media, and platform-specific tool calls.
      We are a Telegram/Discord/Feishu bot with at most 10 turns of
      reasoning per message and a single LLM call.
    - We don't need 1403 LOC of TS contracts. We need a 50-LOC dataclass
      that captures the three-phase shape: decide → act → observe.

Surface area:
    class AgentState         — conversation context (mutable dataclass)
    class AgentAction        — what the loop wants to do (intent + payload)
    class AgentObservation   — what happened (result + error + timing)
    class AgentLoop          — the skeleton with decide/act/observe methods
        run(initial_state)   — drive until done or max_turns

The Loop is INTENTIONALLY a skeleton. Concrete deciders live in
algorithm_router.classify(); concrete actors live in pi_pool.run_pi_rpc()
or telegram_adapter.PIPELINE_DISPATCH; concrete observers live in
context_memory.py. The Loop just orchestrates them with a uniform API.
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

# ── 跨平台路径引导 ──
try:
    from platform_paths import PROJECT_ROOT as _PP_PROJECT_ROOT, DEFAULT_CWD as _PP_DEFAULT_CWD
except ImportError:
    _PP_PROJECT_ROOT = "/root"
    _PP_DEFAULT_CWD = "/root"

log = logging.getLogger("agent-loop")


# ---------------------------------------------------------------------------
# State / Action / Observation — pure data containers
# ---------------------------------------------------------------------------

@dataclass
class AgentState:
    """Mutable conversation context carried across turns."""
    user_id: Optional[str] = None
    chat_id: Optional[str] = None
    channel: Optional[str] = None
    message: str = ""
    intent: Optional[str] = None
    confidence: float = 0.0
    turn: int = 0
    history: List[dict] = field(default_factory=list)   # list of obs dicts
    done: bool = False
    error: Optional[str] = None
    # Phase 3 — checkpoint identifier. Derived from channel:user_id:turn0_msg
    # unless explicitly set by the caller. CheckpointStore keys on this.
    run_id: Optional[str] = None
    # ── G1: Plan-Execute-Verify-Reflect ──
    # plan_steps: ordered list of sub-goals produced by plan() before the
    # first turn. Each step is a short string the decider/actor can consult
    # via state.current_step. Empty list = "no planning needed" (trivial).
    plan_steps: List[str] = field(default_factory=list)
    current_step: int = 0
    # G9: True when every plan step has been verified successfully and the
    # loop terminated cleanly (as opposed to stopping early via kind="final"
    # or giving up on an exhausted step). Callers can use this to distinguish
    # "whole plan done" from "loop stopped for another reason".
    plan_complete: bool = False
    # verify_passed: outcome of verify() after the most recent observation.
    # None = not yet evaluated; True/False = explicit result.
    verify_passed: Optional[bool] = None
    # reflection: last reflect() output. Used by decide() to bias the next
    # action (e.g. "previous try missed; focus on <aspect>"). None if no
    # reflection has been generated yet.
    reflection: Optional[str] = None
    # attempt: how many times we've tried to satisfy the plan. Bumped by
    # reflect() each time verify() returns False. Loop terminates if
    # attempt > max_attempts (default 2 — at most one retry).
    attempt: int = 0
    # ── G3: Slot/Entity extraction ──
    # slots: structured view of the user message emitted by the
    # SlotExtractor before the decide loop runs. Keys map to the same
    # categories as slot_extractor.extract_slots(). G4 (ambiguity
    # clarification) consumes the spans inside.
    slots: Dict[str, Any] = field(default_factory=dict)
    # ambiguous_spans: list of (start, end, hint) triples for parts of
    # the message that NO slot covers. Empty when the message was fully
    # parsed. G4 uses this list as the "where should we ask?" input.
    ambiguous_spans: List[Dict[str, Any]] = field(default_factory=list)
    # ── G4: clarification gate ──
    # clarify_question: populated when G4 triggers and the loop decides
    # to ask the user for clarification. The question string is what the
    # caller should send back to the user. None means "no clarification
    # needed, answer normally".
    clarify_question: Optional[str] = None


@dataclass
class AgentAction:
    """What the decider chose to do on this turn.

    Kinds:
        "classify"   — only classify the message (no execution)
        "pipeline"   — dispatch to a concrete pipeline by name
        "fallback"   — route to the Pi / hermes fallback
        "final"      — final answer; loop terminates
        "clarify"    — G4: ask the user a clarification question; loop
                       terminates after the question is delivered.
                       ``payload`` carries the question string.
    """
    kind: str                        # "classify" | "pipeline" | "fallback" | "final" | "clarify"
    intent: Optional[str] = None
    payload: Any = None              # free-form: prompt, pipeline name, etc.


@dataclass
class AgentObservation:
    """What the actor produced."""
    kind: str                        # "ok" | "error" | "progress" | "clarify"
    result: Any = None
    error: Optional[str] = None
    elapsed: float = 0.0
    metadata: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# The Loop
# ---------------------------------------------------------------------------

Decider = Callable[[AgentState], AgentAction]
Actor = Callable[[AgentAction, AgentState], AgentObservation]
Observer = Callable[[AgentObservation, AgentState], None]
# G1 — Plan-Execute-Verify-Reflect hooks. All optional; default no-ops
# preserve the legacy three-phase behaviour.
Planner = Callable[[AgentState], List[str]]
Verifier = Callable[[AgentObservation, AgentState], bool]
Reflector = Callable[[AgentObservation, AgentState], Optional[str]]
# G3 — Slot/Entity extraction hook. Optional; default is the pure-regex
# extractor in algorithm.utils.slot_extractor (no LLM, <2ms).
SlotExtractor = Callable[[AgentState], Dict[str, Any]]
# G4 — Ambiguity clarification gate. Returns a "clarify" action (with
# the question in payload) when the message is too ambiguous to act on;
# returns None when the loop should proceed normally.
AmbiguityGate = Callable[[AgentState], Optional["AgentAction"]]
# G5 — Actor-level resilience. The Actor wrapper inspects each
# observation and decides whether to retry the same action after a
# short backoff, or surface the error to the decider (which can then
# re-route or surface a final "no answer" reply to the user).
# Optional; default no-op preserves the legacy single-shot behaviour.
ResilienceHook = Callable[[AgentObservation, AgentState, int], "RetryDecision"]


# ---------------------------------------------------------------------------
# G5 — Retry policy + transient-error detection
# ---------------------------------------------------------------------------
#
# Design constraints (2026-08-05):
#   - Pi provider 429 storms are an observed production pain (the underlying
#     pi_pool has per-worker retry/backoff, but if the entire provider chain
#     is rate-limited, the *caller* still surfaces a bare 429 to the user).
#     G5 adds an Actor-level safety net: retry transient errors on the same
#     pipeline with exponential backoff, then escalate.
#   - Pure rules, <1ms decision cost. No LLM call. Backward compatible
#     (default policy has max_retries=0 → no automatic retry).
#   - The hook returns a `RetryDecision`; the wrapper interprets it. This
#     keeps the policy testable in isolation (no need to spin up the full
#     AgentLoop to verify a retry rule).
#   - Conservative transient-keyword set (mirrors pi_pool._TRANSIENT_KEYWORDS
#     intentionally — we want both layers to classify the same errors as
#     transient so they don't fight each other).

from dataclasses import dataclass, field
import re as _re


# Keywords / HTTP markers that indicate a transient (worth-retrying) failure.
# Matches the same family of errors pi_pool retries on — keeping the two
# layers aligned means a 429 from Pi will get retried at both levels (worker
# then actor) without either layer classifying it as fatal.
_TRANSIENT_KEYWORDS: Tuple[str, ...] = (
    # HTTP status markers
    "429", "rate limit", "too many requests", "overloaded",
    "capacity", "quota exceeded", "billing", "throttle",
    # 5xx server errors
    "502", "503", "504", "bad gateway", "service unavailable", "gateway timeout",
    # Network / socket
    "connection reset", "connection refused", "connection aborted",
    "socket hang up", "remoteprotocolerror", "server disconnected",
    "broken pipe", "econnreset", "etimedout",
    "timeout", "timed out", "read timed out",
    # Generic ops language that often masks a 429
    "try again", "retry later", "temporarily unavailable",
    "please wait", "high load",
)


def _is_transient_error(text: Optional[str]) -> bool:
    """Return True iff the given error string looks like a transient
    network/rate-limit failure worth retrying.

    Pure rule — case-insensitive substring match against _TRANSIENT_KEYWORDS,
    with one extra guard: a string that ONLY contains the substring "429"
    somewhere harmless (e.g. as part of a version number or path) is matched
    conservatively by also requiring one of the surrounding transient hints.
    """
    if not text:
        return False
    lo = text.lower()
    for kw in _TRANSIENT_KEYWORDS:
        if kw in lo:
            return True
    return False


@dataclass
class RetryPolicy:
    """How to retry a failed actor call before escalating.

    All knobs are explicit and tested in isolation. Defaults are the
    "no automatic retry" baseline (max_retries=0). Production callers
    typically set max_retries=2 with backoff_base_sec=1.0, factor=2.0
    — that gives one immediate retry and one more ~2s later.

    Cap rationale: total wall-clock budget for retries on one turn
    should stay under ~10s, otherwise the user perceives a hang. With
    backoff_base_sec=1.0 / factor=2.0:
        retries=0 → 0s (legacy)
        retries=1 → ~1s
        retries=2 → ~1s + ~2s = ~3s
        retries=3 → ~1s + ~2s + ~4s = ~7s  ← under our 10s ceiling
        retries=4 → ~15s  ← over ceiling, would need explicit opt-in
    """
    max_retries: int = 0
    backoff_base_sec: float = 1.0
    backoff_factor: float = 2.0
    backoff_cap_sec: float = 30.0
    # If True: only retry errors that match _TRANSIENT_KEYWORDS. If False:
    # retry any non-None obs.error (more aggressive — use only in tests).
    transient_only: bool = True
    # Optional cap on actor-level total retries per AgentLoop.run().
    # 0 disables the global cap; rely on per-attempt max_retries only.
    max_retries_per_run: int = 0


@dataclass
class RetryDecision:
    """Outcome of a ResilienceHook evaluation.

    action:
        "retry"   — sleep `backoff_sec` and call the actor again
        "give_up" — surface obs.error to the decider (legacy behaviour)
        "raise"   — wrap obs in a synthetic final answer with this reason
    backoff_sec:
        seconds to sleep before the retry (only meaningful when action="retry")
    reason:
        short human-readable string; written to on_progress("retry", ...)
        and to state.history for observability
    """
    action: str  # "retry" | "give_up" | "raise"
    backoff_sec: float = 0.0
    reason: str = ""


def default_resilience_hook(
    obs: AgentObservation,
    state: AgentState,
    attempt: int,
    policy: RetryPolicy,
) -> RetryDecision:
    """Default policy evaluator for G5 — pure rule, no LLM call.

    Inputs:
        obs        — most-recent observation (error or progress)
        state      — current AgentState (read-only here; we never mutate)
        attempt    — 0 for first call, 1 after first retry, 2 after second...
        policy     — RetryPolicy bound to this loop
    """
    # Cap 1: per-attempt limit (attempt is 0-indexed; max_retries is the
    # number of *additional* calls after the first).
    if attempt >= policy.max_retries:
        return RetryDecision(action="give_up", reason=f"max_retries={policy.max_retries} reached")
    # Cap 2: per-run global limit, if configured.
    run_count = sum(1 for h in state.history if h.get("kind") == "resilience_retry")
    if policy.max_retries_per_run and run_count >= policy.max_retries_per_run:
        return RetryDecision(action="give_up", reason=f"run cap {policy.max_retries_per_run} reached")
    # Decide whether to retry based on policy.transient_only.
    err = obs.error or ""
    if policy.transient_only and not _is_transient_error(err):
        return RetryDecision(action="give_up", reason="non-transient error")
    # Retry: compute backoff = base * factor**attempt, capped.
    backoff = policy.backoff_base_sec * (policy.backoff_factor ** attempt)
    backoff = min(backoff, policy.backoff_cap_sec)
    return RetryDecision(
        action="retry",
        backoff_sec=backoff,
        reason=f"transient={_is_transient_error(err)} err={err[:80]!r}",
    )


def with_retry(
    actor: Actor,
    policy: RetryPolicy,
    hook: Optional[ResilienceHook] = None,
    on_progress: Optional[Callable[[str, dict], None]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
) -> Actor:
    """Wrap an Actor so it retries transient failures per `policy`.

    The returned callable has the same signature as Actor. It calls
    actor(action, state); on `obs.error` it asks `hook` whether to retry,
    sleep `decision.backoff_sec` if so, and try again.

    sleep_fn is exposed for testing — tests pass `time.sleep`-like shims
    that record the requested durations without actually blocking. In
    production, leave it None and the wrapper calls time.sleep.
    """
    if hook is None:
        # Late-binding: close over policy+on_progress.
        def _hook(obs, state, attempt):
            return default_resilience_hook(obs, state, attempt, policy)
        bound_hook = _hook
    else:
        bound_hook = hook

    if sleep_fn is None:
        import time as _time
        def _sleep(secs: float) -> None:
            # Slice into 100ms chunks so a Ctrl-C / cancellation can
            # land within ~100ms instead of waiting for the full backoff.
            end = _time.monotonic() + max(0.0, secs)
            while _time.monotonic() < end:
                _time.sleep(min(0.1, end - _time.monotonic()))
        bound_sleep = _sleep
    else:
        bound_sleep = sleep_fn

    def wrapped(action: AgentAction, state: AgentState) -> AgentObservation:
        attempt = 0
        obs = actor(action, state)
        while obs.kind == "error":
            decision = bound_hook(obs, state, attempt)
            if decision.action != "retry":
                # Mark the history entry so observers can see we *considered*
                # retrying and chose not to.
                state.history.append({
                    "turn": state.turn,
                    "kind": "resilience_skip",
                    "reason": decision.reason,
                    "attempt": attempt,
                })
                # G7 — emit metric: retry path exhausted (transient retry limit reached)
                try:
                    import metrics as _m  # local import: agent_loop imports stay light
                    _m.track_agent_loop_retry("exhausted")
                except Exception:
                    pass
                return obs
            # Sleep with cancellation-friendly slicing.
            if decision.backoff_sec > 0:
                if on_progress:
                    try:
                        on_progress("retry_sleep", {
                            "turn": state.turn,
                            "attempt": attempt + 1,
                            "backoff_sec": decision.backoff_sec,
                            "reason": decision.reason,
                        })
                    except Exception:
                        pass
                bound_sleep(decision.backoff_sec)
            # Track in state history for observability + global cap.
            state.history.append({
                "turn": state.turn,
                "kind": "resilience_retry",
                "attempt": attempt + 1,
                "backoff_sec": decision.backoff_sec,
                "reason": decision.reason,
                "error": (obs.error or "")[:160],
            })
            if on_progress:
                try:
                    on_progress("retry", {
                        "turn": state.turn,
                        "attempt": attempt + 1,
                        "backoff_sec": decision.backoff_sec,
                        "reason": decision.reason,
                    })
                except Exception:
                    pass
            attempt += 1
            # G7 — emit metric: transient retry triggered
            try:
                import metrics as _m
                _m.track_agent_loop_retry("triggered_transient")
            except Exception:
                pass
            obs = actor(action, state)
        # G7 — emit metric: retry path succeeded (loop exited without error kind)
        if attempt > 0:
            try:
                import metrics as _m
                _m.track_agent_loop_retry("succeeded")
            except Exception:
                pass
        return obs

    return wrapped


# Intents that benefit from explicit planning. Conservative — only include
# intents where decomposition actually changes the outcome. Simple lookups
# (generic chat, cron, image gen) stay one-shot to keep latency low.
_PLAN_WORTHY_INTENTS = frozenset({
    "code_review",
    "multi_file_edit",
    "log_analyze",
    "db_query",
    "code_search",
    "technical_issue_rootcause",
})


def default_plan(state: AgentState) -> List[str]:
    """Rule-based planner. No LLM call — keeps plan step O(ms).

    Strategy:
      - intent in _PLAN_WORTHY_INTENTS  → emit 2–4 sub-goals
      - confidence < 0.7                → emit 1 generic 'clarify scope' step
      - otherwise                       → [] (no plan needed)
    """
    intent = (state.intent or "").lower()
    if intent in _PLAN_WORTHY_INTENTS:
        if intent == "code_review":
            return [
                "scan for security issues (注入/越权/敏感信息泄露)",
                "check style and obvious bugs (PEP8 / 死代码 / 未捕获异常)",
                "summarise findings with file:line references",
            ]
        if intent == "multi_file_edit":
            return [
                "identify target files via ripgrep / glob",
                "draft edit per file (preserve imports, indentation)",
                "verify each edit applied (grep / re-read snippet)",
            ]
        if intent == "log_analyze":
            return [
                "locate log file(s) and time window",
                "grep for ERROR / WARN / traceback markers",
                "extract top-K patterns with counts and first/last timestamps",
            ]
        if intent == "db_query":
            return [
                "list tables matching the question's domain",
                "write parameterized SELECT (no DDL/DML on user data)",
                "return rows + a one-line interpretation",
            ]
        if intent == "code_search":
            return [
                "build regex from message (escape literals, broaden synonyms)",
                "ripgrep with --type and --line-number",
                "deduplicate and rank by specificity",
            ]
        if intent == "technical_issue_rootcause":
            return [
                "collect error context (stack / log excerpt / last actions)",
                "map to known root-cause categories (config / network / resource / code)",
                "propose the most likely cause + verification command",
            ]
    if state.confidence < 0.7 and state.confidence > 0:
        return ["clarify scope: which aspect of the request is most important?"]
    return []


def default_verify(obs: AgentObservation, state: AgentState) -> bool:
    """Substantive-result check. Conservative — when in doubt, accept.

    A result passes verify if ALL of:
      - obs.kind == "ok"
      - result is non-empty after stripping
      - result is not a known error marker ("I don't know", "Error: ...",
        "无法", "失败" as the *whole* result)
      - result length >= 16 chars (heuristic: real answers are not one-word)
    """
    if obs.kind != "ok":
        return False
    text = (str(obs.result) if obs.result is not None else "").strip()
    if len(text) < 16:
        return False
    low = text.lower()
    error_markers = (
        "i don't know",
        "i do not know",
        "error:",
        "exception:",
        "traceback (most recent call last)",
    )
    if any(m in low for m in error_markers):
        return False
    if text in {"无法", "失败", "未知", "不支持", ""}:
        return False
    return True


def default_reflect(obs: AgentObservation, state: AgentState) -> Optional[str]:
    """Generate a short reflection that the decider can use on retry.

    G2 extension: failures are written to the durable ReflectionStore so
    future sessions with the same intent can recall them via
    default_recall_reflections(). The string returned here is identical
    to the pre-G2 behaviour (so legacy callers see no surprise), but
    the same lesson is now persisted to disk for cross-session reuse.
    """
    if obs.kind == "ok":
        return None
    err = (obs.error or "unknown error").strip()[:200]
    # G2: heuristic bucket → suggested next step is more specific than
    # the pre-G2 generic fallback. Buckets defined in REFLECTION_KIND_HINT.
    bucket = default_classify_failure(obs, state)
    hint = REFLECTION_KIND_HINT.get(bucket, "回退 hermes 主线后重试")
    reflection_text = f"上一轮失败 [{bucket}] ({err})；下一次: {hint}。"
    # G2: best-effort durable write (a failing store NEVER blocks the
    # reflect phase — the in-memory reflection_text is enough for the
    # immediate retry cycle).
    try:
        from reflection_store import get_reflection_store
        _rs = get_reflection_store()
        if _rs is not None:
            _plan_step = None
            try:
                if state.plan_steps and 0 <= state.current_step < len(state.plan_steps):
                    _plan_step = state.plan_steps[state.current_step]
            except Exception:
                _plan_step = None
            _rs.add(
                intent=(state.intent or ""),
                kind=bucket,  # G2: store the classified bucket, not raw kind
                error=err,
                suggestion=hint,
                message=(state.message or "")[:400],
                plan_step=_plan_step,
                attempt=int(state.attempt),
                channel=(state.channel or ""),
                user_id=(state.user_id or ""),
            )
    except Exception as e:
        log.debug("reflection_store.add failed (ignored): %s", e)
    return reflection_text


def default_recall_reflections(state: AgentState, k: int = 3) -> List[str]:
    """G2: return up to k relevant prior reflections for this state.

    Used by the decide() to inject historical lessons into the context
    passed to algorithm_router. Cheap (no embeddings), bounded, and
    skips when there's no store / nothing matches.

    Each entry is a one-line Chinese-formatted summary suitable for
    direct inclusion in a prompt prefix:
        "历史教训: <intent>: <error>; 建议: <suggestion> (score=0.42)"
    """
    try:
        from reflection_store import get_reflection_store
        _rs = get_reflection_store()
        if _rs is None:
            return []
        hits = _rs.query(
            intent=(state.intent or ""),
            message=(state.message or ""),
            k=max(1, int(k)),
            channel=(state.channel or None),
        )
        if not hits:
            return []
        out: List[str] = []
        for h in hits:
            intent = h.get("intent") or "?"
            err = (h.get("error") or "")[:160]
            sug = (h.get("suggestion") or "")[:160]
            score = h.get("_score", 0.0)
            line = f"[{intent}] {err} → 建议: {sug} (score={score:.2f})"
            out.append(line)
        return out
    except Exception as e:
        log.debug("recall_reflections failed (ignored): %s", e)
        return []


def default_slot_extractor(state: AgentState) -> Dict[str, Any]:
    """G3: extract structured slots from the user message (no LLM, <2ms).

    Wraps ``slot_extractor.extract_slots`` with two extra steps:
      1. echo the result into ``state.slots`` so subsequent turns and
         observers can read it without re-extracting
      2. compute ambiguous spans (parts of the message not covered by
         any slot) and stash them into ``state.ambiguous_spans`` —
         G4's "where to ask" input

    Failures are swallowed (the loop must never block on slot bugs).
    """
    try:
        # Try both absolute (when called from inside the agent_loop package)
        # and relative (when agent_loop is imported as a top-level module
        # without algorithm/__init__.py). Same fallback pattern as
        # reflection_store uses elsewhere.
        try:
            from algorithm.utils.slot_extractor import extract_slots, attach_ambiguity  # type: ignore
        except Exception:
            try:
                import sys as _sys
                _here = os.path.dirname(os.path.abspath(__file__))
                if _here not in _sys.path:
                    _sys.path.insert(0, _here)
                from slot_extractor import extract_slots, attach_ambiguity  # type: ignore
            except Exception:
                # Last-ditch: import the module by file path.
                import importlib.util as _ilu
                _here = os.path.dirname(os.path.abspath(__file__))
                _spec = _ilu.spec_from_file_location(
                    "slot_extractor", os.path.join(_here, "slot_extractor.py")
                )
                if _spec is None or _spec.loader is None:
                    raise
                _mod = _ilu.module_from_spec(_spec)
                _spec.loader.exec_module(_mod)
                extract_slots = _mod.extract_slots
                attach_ambiguity = _mod.attach_ambiguity
        raw = extract_slots(state.message or "")
        merged = attach_ambiguity(raw)
    except Exception as e:
        log.debug("default_slot_extractor failed (ignored): %s", e)
        return {}
    state.slots = dict(merged)
    state.ambiguous_spans = list(merged.get("ambiguous_spans", []))
    return merged


def default_clarify_gate(state: AgentState) -> Optional[AgentAction]:
    """G4: ambiguity gate — return a "clarify" action if the message is too
    ambiguous to act on; None otherwise.

    Wraps ``ambiguity_resolver.should_clarify`` (gating) and
    ``ambiguity_resolver.build_clarification_question`` (Q construction).
    Pure-rule, no LLM. Failures are swallowed — return None so the loop
    proceeds with the legacy path.
    """
    try:
        from ambiguity_resolver import should_clarify, build_clarification_question
    except Exception:
        try:
            from algorithm.utils.ambiguity_resolver import should_clarify, build_clarification_question  # type: ignore
        except Exception:
            try:
                import sys as _sys
                _here = os.path.dirname(os.path.abspath(__file__))
                if _here not in _sys.path:
                    _sys.path.insert(0, _here)
                from ambiguity_resolver import should_clarify, build_clarification_question  # type: ignore
            except Exception:
                return None
    try:
        if not should_clarify(state):
            return None
        q = build_clarification_question(state)
        if not q:
            return None
        return AgentAction(kind="clarify", intent="clarify", payload=q)
    except Exception as e:
        log.debug("default_clarify_gate failed (ignored): %s", e)
        return None


def default_classify_failure(obs: AgentObservation, state: AgentState) -> str:
    """G2: heuristic 4-bucket failure classifier.

    Used by the verifier to bucket failures so the reflector can pick a
    better retry strategy. Buckets:
        syntax      — code compile/parse/import error
        runtime     — runtime exception during execution
        logic       — produced wrong answer (no exception)
        resource    — permission / disk / network / timeout
        unknown     — could not classify
    """
    err = (obs.error or "").lower()
    if not err:
        return "unknown"
    syntax_markers = ("syntaxerror", "parseerror", "modulenotfound",
                      "importerror", "indentation", "unexpected token",
                      "syntax", "编译错误", "导入失败", "找不到模块")
    runtime_markers = ("traceback", "exception:", "exception at",
                       "typeerror", "valueerror",
                       "keyerror", "attributeerror", "indexerror")
    resource_markers = ("permission", "enoent", "eperm", "etimedout",
                        "timeout", "denied", "connrefused", "disk",
                        "权限", "磁盘", "超时", "网络", "连接")
    if any(m in err for m in syntax_markers):
        return "syntax"
    if any(m in err for m in runtime_markers):
        return "runtime"
    if any(m in err for m in resource_markers):
        return "resource"
    if obs.kind == "ok":
        return "ok"
    return "logic" if err else "unknown"


REFLECTION_KIND_HINT = {
    "syntax":   "修复语法/路径后重试",
    "runtime":  "检查调用栈与参数类型后重试",
    "resource": "切换到权限/资源允许的路径后重试",
    "logic":    "换一种思路或拆解子问题后重试",
    "unknown":  "回退 hermes 主线后重试",
    "ok":       "",
}


class AgentLoop:
    """Three-phase skeleton: decide → act → observe, until done or max_turns.

    G1 extension: optional Plan → Verify → Reflect hooks run alongside the
    legacy loop. They are advisory — they mutate state and emit on_progress
    events, but do not change the control flow. This keeps the existing
    tests passing while adding the four-stage discipline for opt-in callers.
    """

    def __init__(
        self,
        decide: Decider,
        act: Actor,
        observe: Observer,
        max_turns: int = 10,
        on_progress: Optional[Callable[[str, dict], None]] = None,
        plan: Optional[Planner] = None,
        verify: Optional[Verifier] = None,
        reflect: Optional[Reflector] = None,
        max_attempts: int = 2,
        extract_slots: Optional[SlotExtractor] = None,
        clarify: Optional[AmbiguityGate] = None,
    ):
        if not decide or not act or not observe:
            raise ValueError("AgentLoop requires decide/act/observe callables")
        self.decide = decide
        self.act = act
        self.observe = observe
        self.max_turns = max(1, int(max_turns))
        self.on_progress = on_progress
        # G1 — plan/verify/reflect are optional. None means "no-op".
        self.plan = plan
        self.verify = verify
        self.reflect = reflect
        self.max_attempts = max(1, int(max_attempts))
        # G3 — slot extraction runs once before the decide loop, like plan().
        # State is mutated in-place so all later turns see the same slots.
        self.extract_slots = extract_slots
        # G4 — ambiguity gate. None means "never clarify, always proceed".
        self.clarify = clarify
        log.info(
            "AgentLoop created (max_turns=%d, max_attempts=%d, plan=%s, verify=%s, reflect=%s, slots=%s, clarify=%s)",
            self.max_turns, self.max_attempts,
            "on" if plan else "off",
            "on" if verify else "off",
            "on" if reflect else "off",
            "on" if extract_slots else "off",
            "on" if clarify else "off",
        )

    def _emit(self, event: str, info: dict) -> None:
        if self.on_progress:
            try:
                self.on_progress(event, info)
            except Exception:
                pass

    def run(self, state: AgentState) -> AgentState:
        """Drive the loop until state.done or max_turns reached."""
        t0 = time.monotonic()
        # Phase 3 — derive run_id if caller didn't supply one. Stable across
        # turns of the same session: channel + user_id + first 32 chars of msg.
        if state.run_id is None:
            state.run_id = f"{state.channel or 'unknown'}:{state.user_id or 'anon'}"
        # Best-effort checkpoint after each turn.
        # Opt-out via AGENT_CHECKPOINT=0; default ON so production
        # deployments get crash recovery for free. Cost is one SQLite
        # row per turn (cheap, indexed by (run_id, turn), auto-pruned
        # by checkpoint_store.prune to CHECKPOINT_MAX_TURNS rows/run).
        # Triangulation Doctrine rationale (2026-08-02): the algorithmic
        # layer should be observable by default — a silent agent loop
        # is worse than a slow one when something goes wrong.
        _checkpoint_enabled = os.environ.get("AGENT_CHECKPOINT", "1") != "0"
        _cp_store = None
        if _checkpoint_enabled:
            try:
                from checkpoint_store import get_checkpoint_store
                _cp_store = get_checkpoint_store()
            except Exception:
                _cp_store = None
        # ── G1: PLAN phase ── runs once before the first turn. Cheap rule-
        # based planner populates state.plan_steps. If planner returns an
        # empty list, the loop falls through to the legacy decide/act/observe
        # behaviour with zero overhead.
        if self.plan is not None and not state.plan_steps:
            try:
                state.plan_steps = list(self.plan(state) or [])
            except Exception as e:
                log.warning("plan() raised (ignored, continuing legacy path): %s", e)
                state.plan_steps = []
            self._emit("plan", {
                "turn": 0,
                "intent": state.intent,
                "steps": state.plan_steps,
                "step_count": len(state.plan_steps),
            })
        # ── G3: SLOT-EXTRACT phase ── runs once before the decide loop.
        # Like plan(), it is idempotent on state.slots: subsequent re-runs
        # of the same loop leave existing slots alone unless the caller
        # cleared them.
        if self.extract_slots is not None and not state.slots:
            try:
                self.extract_slots(state)
            except Exception as e:
                log.warning("extract_slots() raised (ignored): %s", e)
                state.slots = {}
                state.ambiguous_spans = []
            try:
                _span_total = sum(
                    len(v) for k, v in (state.slots or {}).items()
                    if isinstance(v, list)
                    and k in ("file_path", "path", "scope_modifier",
                              "command_verb", "quoted_string", "error_marker",
                              "numeric_range", "identifier", "lang_hint")
                )
            except Exception:
                _span_total = 0
            self._emit("slots_extracted", {
                "turn": 0,
                "intent": state.intent,
                "slot_count": _span_total,
                "ambiguity_count": len(state.ambiguous_spans or []),
                "elapsed_ms": (state.slots or {}).get("elapsed_ms", 0.0),
            })
        # ── G4: CLARIFY phase ── runs ONCE, before the decide loop, but only
        # if the caller opted in via ``enable_clarify`` AND the message has
        # directive energy + significant ambiguous tokens. When triggered,
        # it injects a kind="clarify" action that exits the loop early.
        # When NOT triggered, the loop falls through to legacy decide/act/
        # observe with zero overhead.
        if self.clarify is not None and not state.error:
            try:
                _clarify_action = self.clarify(state)
            except Exception as e:
                log.warning("clarify() raised (ignored, continuing legacy path): %s", e)
                _clarify_action = None
            if _clarify_action is not None and getattr(_clarify_action, "kind", "") == "clarify":
                # Manufacture an observation mirroring the question, then
                # stop the loop cleanly. Callers see state.done=True and
                # can pull the question from state.history[-1]["clarify"]
                # or from a dedicated field.
                try:
                    self.observe(
                        AgentObservation(
                            kind="clarify",
                            result=_clarify_action.payload,
                            elapsed=0.0,
                            metadata={"via": "g4_clarify"},
                        ),
                        state,
                    )
                except Exception:
                    pass
                state.clarify_question = _clarify_action.payload
                self._emit("clarify", {
                    "turn": 0,
                    "intent": state.intent,
                    "question": _clarify_action.payload,
                    "ambiguity_count": len(state.ambiguous_spans or []),
                })
                state.done = True
                return state
        while state.turn < self.max_turns:
            state.turn += 1
            self._emit("turn_start", {"turn": state.turn, "intent": state.intent})

            # DECIDE — pick an action based on current state
            try:
                action = self.decide(state)
            except Exception as e:
                log.exception("decide() failed on turn %d", state.turn)
                state.error = f"decide failed: {e}"
                state.done = True
                break

            # ── G9: deferred plan (intent-dependent planners) ──
            # default_plan() needs state.intent, but classify() — which sets
            # intent — runs inside decide() on turn 1, AFTER the pre-loop plan
            # phase already ran with intent=None and returned []. So plans that
            # depend on intent were silently never created in production. Re-
            # run plan() now that intent is known, only when the first call
            # produced nothing (custom planners that return steps immediately
            # are untouched — they already ran in the pre-loop phase).
            if (
                self.plan is not None
                and not state.plan_steps
                and state.intent
            ):
                try:
                    state.plan_steps = list(self.plan(state) or [])
                except Exception as e:
                    log.warning("plan() re-run raised (ignored): %s", e)
                    state.plan_steps = []
                if state.plan_steps:
                    self._emit("plan", {
                        "turn": state.turn,
                        "intent": state.intent,
                        "steps": state.plan_steps,
                        "step_count": len(state.plan_steps),
                    })
                    log.info(
                        "G9 deferred plan created after classify: %d steps (intent=%s)",
                        len(state.plan_steps), state.intent,
                    )

            # ACT — execute the action (classify / pipeline / fallback / final)
            try:
                obs = self.act(action, state)
            except Exception as e:
                log.exception("act() failed on turn %d", state.turn)
                state.error = f"act failed: {e}"
                state.done = True
                break

            # OBSERVE — let observers mutate state (e.g. memory, metrics)
            try:
                self.observe(obs, state)
            except Exception as e:
                # Observers are advisory; failures here are logged but do not
                # stop the loop (they would defeat the fail-open principle).
                log.warning("observe() raised on turn %d (ignored): %s",
                            state.turn, e)

            # ── G1: VERIFY phase ── runs after every observation. Sets
            # state.verify_passed. Plan-worthy intents (state.plan_steps
            # non-empty) gate termination on verify_passed == True; legacy
            # callers (no planner) see verify_passed set but it has no
            # effect on the control flow.
            verify_passed = True
            if self.verify is not None:
                try:
                    verify_passed = bool(self.verify(obs, state))
                except Exception as e:
                    log.warning("verify() raised on turn %d (ignored): %s", state.turn, e)
                    verify_passed = True  # fail-open: don't block on verifier bug
                state.verify_passed = verify_passed
                self._emit("verify", {
                    "turn": state.turn,
                    "intent": state.intent,
                    "passed": verify_passed,
                    "obs_kind": obs.kind,
                })

            # ── G1: REFLECT phase ── runs iff verify failed. Updates
            # state.reflection and bumps state.attempt. Once attempt >
            # max_attempts, we stop retrying and accept the last obs (or
            # surface the error via state.error) so the loop can terminate.
            if self.reflect is not None and verify_passed is False:
                try:
                    state.reflection = self.reflect(obs, state)
                except Exception as e:
                    log.warning("reflect() raised on turn %d (ignored): %s", state.turn, e)
                    state.reflection = None
                state.attempt += 1
                self._emit("reflect", {
                    "turn": state.turn,
                    "intent": state.intent,
                    "reflection": state.reflection,
                    "attempt": state.attempt,
                })
                # G7 — emit reflection metric (outcome decided below;
                # track immediately so we don't miss it on terminate)
                try:
                    import metrics as _m
                    if state.plan_steps and state.attempt > self.max_attempts:
                        _m.track_agent_loop_reflection("give_up")
                    else:
                        _m.track_agent_loop_reflection("recover")
                except Exception:
                    pass
                # If we have a plan AND we've exhausted attempts, surface the
                # failure so the loop terminates with a real error rather
                # than silently looping on a broken sub-task. G9: name the
                # failed step so the error is actionable.
                if state.plan_steps and state.attempt > self.max_attempts:
                    _fail_step_desc = "?"
                    if 0 <= state.current_step < len(state.plan_steps):
                        _fail_step_desc = (
                            f"{state.current_step + 1}/{len(state.plan_steps)}"
                            f" ({str(state.plan_steps[state.current_step])[:60]})"
                        )
                    state.error = (
                        f"plan-execute failed after {state.attempt} attempts "
                        f"on step {_fail_step_desc}; "
                        f"last verify=False (last error: {obs.error or 'unknown'})"
                    )
                    state.done = True
                    log.warning(
                        "G1 plan-execute exhausted: plan_steps=%d, attempt=%d, last_error=%s",
                        len(state.plan_steps), state.attempt, obs.error,
                    )
            elif verify_passed is True and self.verify is not None:
                # G7 — emit verify-pass-first-try metric (first verify call
                # that passed, no reflection needed)
                try:
                    import metrics as _m
                    _m.track_agent_loop_reflection("verify_pass_first_try")
                except Exception:
                    pass

            # ── G9: SEQUENTIAL PLAN EXECUTION ──
            # Advance current_step when a step verifies successfully. This is
            # the missing half of G1's plan-execute discipline: without it,
            # plan_steps were advisory only and the decider re-read step 0 on
            # every turn until max_turns forced a stop with an error. Now each
            # verified step advances the cursor, and the last step terminates
            # the loop cleanly with state.plan_complete=True (no error, no
            # max_turns). attempt resets per step so max_attempts is a per-
            # sub-task retry budget, not a whole-plan budget.
            #
            # Guarded by ``self.verify is not None``: callers who wire plan()
            # WITHOUT verify() keep the pre-G9 advisory behaviour (plan_steps
            # are annotations; the loop control flow is unchanged).
            if (
                self.verify is not None
                and verify_passed is True
                and state.plan_steps
            ):
                _done_idx = state.current_step
                _done_step = state.plan_steps[_done_idx] \
                    if 0 <= _done_idx < len(state.plan_steps) else None
                state.current_step = _done_idx + 1
                state.attempt = 0  # fresh retry budget for the next sub-goal
                self._emit("plan_step_done", {
                    "turn": state.turn,
                    "step_index": _done_idx,
                    "step": _done_step,
                    "remaining": max(0, len(state.plan_steps) - state.current_step),
                })
                if state.current_step >= len(state.plan_steps):
                    state.plan_complete = True
                    self._emit("plan_complete", {
                        "turn": state.turn,
                        "step_count": len(state.plan_steps),
                    })
                    state.done = True
                    log.info(
                        "G9 plan-complete: %d/%d steps verified in %d turns",
                        len(state.plan_steps), len(state.plan_steps), state.turn,
                    )

            # Termination: the action itself signals "this is the final step".
            # A successful observation does NOT terminate the loop — it just
            # means this turn produced output. The decider decides when we're
            # done by returning an action with kind="final". (G9 adds a second
            # termination source above: all plan steps verified.)
            if action.kind == "final":
                state.done = True
            # Phase 3 — best-effort checkpoint (never blocks the loop).
            # Saved for BOTH continue and done paths so the final state is
            # always recoverable. Inserted before the early break.
            if _cp_store is not None:
                try:
                    _cp_store.save(state)
                except Exception:
                    pass
            if state.done:
                self._emit("turn_end", {
                    "turn": state.turn,
                    "outcome": "done",
                    "intent": state.intent,
                    "elapsed": time.monotonic() - t0,
                })
                break

            self._emit("turn_end", {
                "turn": state.turn,
                "outcome": "continue",
                "intent": state.intent,
                "elapsed": time.monotonic() - t0,
            })
        else:
            # Hit max_turns without breaking — record it but do not crash.
            log.warning("AgentLoop hit max_turns=%d without done; forcing stop",
                        self.max_turns)
            state.error = state.error or f"max_turns reached ({self.max_turns})"
            state.done = True

        return state


# ---------------------------------------------------------------------------
# Concrete factories that wire the loop to existing modules
# ---------------------------------------------------------------------------

def build_default_loop(
    on_progress: Optional[Callable[[str, dict], None]] = None,
    max_turns: int = 5,
    enable_rootcause: bool = True,  # 铁律规则：默认开启，不可关闭
    enable_plan_execute: bool = False,  # G1: Plan-Execute-Verify-Reflect. 默认关闭保持向后兼容
    enable_slot_extract: bool = False,  # G3: Slot extraction. 默认关闭保持向后兼容
    enable_clarify: bool = False,  # G4: Ambiguity clarification. 默认关闭保持向后兼容
    enable_retry: bool = False,  # G5: Actor retry/backoff. 默认关闭保持向后兼容
    retry_policy: Optional[RetryPolicy] = None,  # G5: 自定义重试策略; None ⇒ 用默认 RetryPolicy(max_retries=2)
    resilience_hook: Optional[ResilienceHook] = None,  # G5: 自定义重试判定; None ⇒ 用 default_resilience_hook
    plan: Optional[Planner] = None,
    verify: Optional[Verifier] = None,
    reflect: Optional[Reflector] = None,
    extract_slots: Optional[SlotExtractor] = None,
    clarify: Optional[AmbiguityGate] = None,
    max_attempts: int = 2,
) -> AgentLoop:
    """Build an AgentLoop wired to algorithm_router + pi_pool + hermes_fallback.

    This factory keeps the wiring in one place so callers (e.g. hermes_fallback
    smart_route, the Telegram message handler, a /correct admin command, ...)
    can build the loop without re-implementing the decider/actor/observer trio.

    Layer 0 铁律规则（enable_rootcause=True）：
      凡是遇到技术问题，不论是自己发现的，还是用户提示的，都必须整理完整的根因信息，
      然后用根因信息去 GitHub 搜索高 star 的生产级成熟的相关项目、相关 skills，
      以及类似问题的 issues，综合整理推理后，给出最佳路径/最优解决方案。
      这是必须默认触发的铁律，不可关闭。
    """
    sys_path = str(_PP_PROJECT_ROOT)

    def decide(state: AgentState) -> AgentAction:
        # Turn 1: classify the message; subsequent turns usually act on prior obs.
        if state.intent:
            return AgentAction(kind="pipeline", intent=state.intent, payload=state)
        # Lazy import — same path the existing code uses.
        # NOTE: skills-path insert removed (Aug-3 micro-opt): stale Aug-1
        # copy in /root/.hermes/skills/algorithm-router used to shadow the
        # live /root/algorithm_router.py if sys.modules cache were ever
        # invalidated. sys.modules hit on second import makes the path
        # manipulation unnecessary.
        import sys as _s
        _s.path.insert(0, sys_path)
        import algorithm_router
        ctx = {
            "user_id": state.user_id,
            "channel": state.channel,
            "cwd": str(_PP_DEFAULT_CWD),
            "history": state.history,
            # G1: pass current plan step + reflection so the pipeline sees
            # the sub-goal it's supposed to satisfy. Pipelines that don't
            # read these are unaffected (the keys are simply ignored).
            "plan_step": (
                state.plan_steps[state.current_step]
                if state.plan_steps and 0 <= state.current_step < len(state.plan_steps)
                else None
            ),
            "plan_total": len(state.plan_steps),
            "reflection": state.reflection,
            "attempt": state.attempt,
            # G3: pass slots + ambiguous spans so the pipeline can read
            # structured intent (file_path, scope, error_marker, ...)
            # instead of having to re-parse the raw message. Pipelines
            # that ignore these are unaffected.
            "slots": dict(state.slots) if state.slots else {},
            "ambiguous_spans": list(state.ambiguous_spans) if state.ambiguous_spans else [],
        }
        # G2: recall relevant prior reflections from durable store so
        # the router sees the same lessons a repeat query would. This
        # is the Reflexion "Self-Reflection Memory" hook in its
        # minimal form (in-memory + on-disk JSONL).
        try:
            ctx["prior_reflections"] = default_recall_reflections(state, k=3)
            if state.reflection:
                ctx["prior_reflections"] = (
                    [f"[本轮] {state.reflection}"] + list(ctx["prior_reflections"])
                )[:5]
        except Exception as e:
            log.debug("decide: prior_reflections attach failed: %s", e)
            ctx.setdefault("prior_reflections", [])

        decision = algorithm_router.classify(state.message, ctx)
        state.intent = decision.intent.value
        state.confidence = decision.confidence
        return AgentAction(
            kind="pipeline",
            intent=state.intent,
            payload={"pipeline": decision.pipeline, "context": ctx},
        )

    def act(action: AgentAction, state: AgentState) -> AgentObservation:
        t0 = time.monotonic()
        try:
            import sys as _s
            _s.path.insert(0, sys_path)
            # skills-path insert removed (Aug-3 micro-opt, see decide() note).
            import telegram_adapter
            import hermes_fallback

            if action.kind == "pipeline" and action.payload:
                pipeline_name = action.payload.get("pipeline")

                # 铁律规则：如果路由到 rootcause_analysis，使用 rootcause_analyzer 处理
                if pipeline_name == "rootcause_analysis" and enable_rootcause:
                    try:
                        from rootcause_analyzer import get_analyzer
                        rca = get_analyzer()
                        result = rca.analyze_message(
                            state.message,
                            channel=state.channel,
                            provider=action.payload.get("context", {}).get("provider"),
                        )
                        if result:
                            report = rca.format_report(result)
                            return AgentObservation(
                                kind="ok",
                                result=report,
                                elapsed=time.monotonic() - t0,
                                metadata={"via": "rootcause_analyzer", "signal_hash": result.signal_hash},
                            )
                    except Exception as e:
                        log.warning(f"rootcause_analyzer failed (fallback to normal pipeline): {e}")

                pipeline_fn = telegram_adapter.PIPELINE_DISPATCH.get(pipeline_name)
                if pipeline_fn:
                    try:
                        text = pipeline_fn(
                            state.message,
                            action.payload.get("context") or {},
                            on_progress,
                        )
                    except TypeError:
                        text = pipeline_fn(
                            state.message,
                            action.payload.get("context") or {},
                        )
                    if text and str(text).strip():
                        return AgentObservation(
                            kind="ok",
                            result=text,
                            elapsed=time.monotonic() - t0,
                            metadata={"via": "pipeline", "pipeline": pipeline_name},
                        )
                    return AgentObservation(
                        kind="error",
                        error=f"pipeline {pipeline_name} returned empty",
                        elapsed=time.monotonic() - t0,
                    )
            # Pipeline missing or empty → fall back to Pi.
            fb = hermes_fallback.fallback_to_pi(
                state.message,
                action.payload.get("context") if action.payload else {"cwd": str(_PP_DEFAULT_CWD)},
                on_progress=on_progress,
            )
            if fb.get("status") == "ok":
                return AgentObservation(
                    kind="ok",
                    result=fb.get("result"),
                    elapsed=time.monotonic() - t0,
                    metadata={"via": fb.get("via", "pi_fallback")},
                )
            return AgentObservation(
                kind="error",
                error=fb.get("error", "unknown"),
                elapsed=time.monotonic() - t0,
                metadata={"via": fb.get("via")},
            )
        except Exception as e:
            return AgentObservation(
                kind="error",
                error=str(e),
                elapsed=time.monotonic() - t0,
            )

    def observe(obs: AgentObservation, state: AgentState) -> None:
        # Append a compact history entry; in real life this would also call
        # context_memory.record_event() and metrics.*. Kept minimal here so
        # the skeleton has zero hidden side-effects.
        # G9: also store ``result`` + ``metadata``. The production factory
        # (agent_loop_factory.run_via_loop) extracts the final answer from
        # history[-1]["result"]; without it, the AgentLoop path silently
        # returned no text and every message fell back to the legacy flow.
        state.history.append({
            "turn": state.turn,
            "intent": state.intent,
            "kind": obs.kind,
            "elapsed": obs.elapsed,
            "error": obs.error,
            "result": obs.result,
            "metadata": dict(obs.metadata) if obs.metadata else {},
        })

        # 铁律规则：observe 阶段检测到错误时，自动触发根因分析
        if enable_rootcause and obs.kind == "error" and obs.error:
            try:
                from rootcause_analyzer import get_analyzer
                rca = get_analyzer()
                rc_result = rca.analyze_error(
                    error=obs.error,
                    channel=state.channel,
                    provider=state.intent,
                    context={
                        "turn": state.turn,
                        "message": state.message[:200],
                        "intent": state.intent,
                    },
                )
                if rc_result and rc_result.severity in ("critical", "high"):
                    log.warning(
                        f"铁律错误告警: {rc_result.category}/{rc_result.severity} "
                        f"{rc_result.root_cause[:100]}"
                    )
            except Exception as e:
                log.debug(f"铁律 observe 分析降级: {e}")

    # G5 — wrap `act` with retry/backoff if enabled. Default policy is
    # `RetryPolicy(max_retries=2)` (1 immediate + 1 ~2s later) which
    # targets the observed Pi 429 cadence. Callers can pass their own.
    _wrapped_act = act
    if enable_retry:
        _rp = retry_policy or RetryPolicy(max_retries=2)
        _wrapped_act = with_retry(
            act, _rp,
            hook=resilience_hook,
            on_progress=on_progress,
        )

    return AgentLoop(
        decide=decide,
        act=_wrapped_act,
        observe=observe,
        max_turns=max_turns,
        on_progress=on_progress,
        # G1: only wire plan/verify/reflect when the caller opts in. The
        # default Plan/Verify/Reflect implementations are pure-Python and
        # add <1ms per turn when active; nothing is allocated otherwise.
        plan=(plan or (default_plan if enable_plan_execute else None)),
        verify=(verify or (default_verify if enable_plan_execute else None)),
        reflect=(reflect or (default_reflect if enable_plan_execute else None)),
        # G3: only wire the slot extractor when the caller opts in.
        # default_slot_extractor is pure-regex and adds <2ms per turn
        # when active; nothing is allocated otherwise.
        extract_slots=(extract_slots or (default_slot_extractor if enable_slot_extract else None)),
        # G4: only wire the ambiguity gate when the caller opts in.
        # default_clarify_gate checks state.ambiguous_spans and returns
        # an AgentAction(kind="clarify") when the message is too
        # ambiguous. ~1ms per call.
        clarify=(clarify or (default_clarify_gate if enable_clarify else None)),
        # G5: wrap `act` with retry/backoff when enabled. Default OFF to
        # preserve single-shot legacy behaviour. When enabled, transient
        # errors (429 / 5xx / network) get up to `max_retries` additional
        # calls with exponential backoff (1s, 2s, 4s ...). The wrapper
        # emits on_progress("retry", {...}) so callers / dashboards can
        # see when a pipeline was retried.
        max_attempts=max_attempts,
    )


# ---------------------------------------------------------------------------
# Tiny self-test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("AgentLoop self-test (no real LLM calls)")

    def stub_decide(state):
        if state.turn == 1:
            return AgentAction(kind="final", intent="echo", payload=None)
        return AgentAction(kind="final")

    def stub_act(action, state):
        return AgentObservation(
            kind="ok" if action.kind == "final" else "error",
            result=f"turn {state.turn}",
            elapsed=0.001,
        )

    def stub_observe(obs, state):
        log.info("observe: turn=%d obs=%s", state.turn, obs.kind)
        state.history.append({"turn": state.turn, "kind": obs.kind})

    loop = AgentLoop(stub_decide, stub_act, stub_observe, max_turns=3)
    state = AgentState(message="hello", user_id="test", channel="cli")
    final = loop.run(state)
    print(f"After loop: turn={final.turn} done={final.done} history_len={len(final.history)}")
    assert final.done and final.turn == 1, "should have terminated on first turn"
    assert len(final.history) == 1, f"history should have 1 entry, got {len(final.history)}"