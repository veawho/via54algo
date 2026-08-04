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
from typing import Any, Callable, List, Optional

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


@dataclass
class AgentAction:
    """What the decider chose to do on this turn."""
    kind: str                        # "classify" | "pipeline" | "fallback" | "final"
    intent: Optional[str] = None
    payload: Any = None              # free-form: prompt, pipeline name, etc.


@dataclass
class AgentObservation:
    """What the actor produced."""
    kind: str                        # "ok" | "error" | "progress"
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


class AgentLoop:
    """Three-phase skeleton: decide → act → observe, until done or max_turns."""

    def __init__(
        self,
        decide: Decider,
        act: Actor,
        observe: Observer,
        max_turns: int = 10,
        on_progress: Optional[Callable[[str, dict], None]] = None,
    ):
        if not decide or not act or not observe:
            raise ValueError("AgentLoop requires decide/act/observe callables")
        self.decide = decide
        self.act = act
        self.observe = observe
        self.max_turns = max(1, int(max_turns))
        self.on_progress = on_progress
        log.info("AgentLoop created (max_turns=%d)", self.max_turns)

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

            # Termination: the action itself signals "this is the final step".
            # A successful observation does NOT terminate the loop — it just
            # means this turn produced output. The decider decides when we're
            # done by returning an action with kind="final".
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
        }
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
        state.history.append({
            "turn": state.turn,
            "intent": state.intent,
            "kind": obs.kind,
            "elapsed": obs.elapsed,
            "error": obs.error,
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

    return AgentLoop(
        decide=decide,
        act=act,
        observe=observe,
        max_turns=max_turns,
        on_progress=on_progress,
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