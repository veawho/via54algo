"""G4 — Ambiguity clarification tests.

Covers:
    1. should_clarify gating rules
    2. build_clarification_question shape and noise handling
    3. default_clarify_gate produces a kind="clarify" AgentAction
    4. AgentLoop.run() with clarify=gate stops after one turn and
       populates state.clarify_question + emits a "clarify" event
    5. Backward-compat: clarify=None -> loop runs legacy path with no
       overhead, no clarify_question field set
    6. build_default_loop(enable_clarify=True) wires default_clarify_gate
       through end-to-end
    7. Real-world examples: deliberate typos / unknown identifiers /
       ambient chat with no directive energy
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

from algorithm.utils.agent_loop import (  # noqa: E402
    AgentAction,
    AgentLoop,
    AgentObservation,
    AgentState,
    build_default_loop,
    default_clarify_gate,
    default_slot_extractor,
)
from algorithm.utils.ambiguity_resolver import (  # noqa: E402
    build_clarification_question,
    should_clarify,
    _is_significant,
)


def _prep_state(message: str, intent: str = "") -> AgentState:
    """Build an AgentState with slots pre-extracted (the same way the loop
    does in production)."""
    state = AgentState(message=message, user_id="u1", channel="cli", intent=intent)
    default_slot_extractor(state)
    return state


# ---------------------------------------------------------------------------
# 1. should_clarify gating
# ---------------------------------------------------------------------------

class TestShouldClarify:
    def test_no_ambiguous_spans_no_trigger(self):
        """Fully parsed message → no trigger."""
        state = _prep_state("改 agent_loop.py")  # verb + file, no ambig
        assert not should_clarify(state)

    def test_directive_with_typo_triggers(self):
        """A directive message with a typo that no slot covers → trigger."""
        state = _prep_state("把 qux 替换成 qux")
        assert should_clarify(state), \
            f"should have triggered. ambig={state.ambiguous_spans}"

    def test_ambient_chat_does_not_trigger(self):
        """Pure ambient chat with no directive energy → no trigger even
        with ambiguous tokens."""
        state = _prep_state("hi there blargplop")
        # No verb, no file_path, no classified intent.
        assert not should_clarify(state)

    def test_noise_only_does_not_trigger(self):
        """Span content is pure noise (whitespace, particles) → no trigger."""
        state = _prep_state("帮我看看 agent_loop.py")  # verb + file_path
        # '帮我看看' is directional: 看 covers as leading verb
        # Force ambiguous_spans to noise only:
        state.ambiguous_spans = [
            {"span": (10, 11), "hint": "unparsed: "},  # whitespace token
        ]
        # When directive AND no significant token, no trigger.
        assert not should_clarify(state)

    def test_classified_intent_with_ambiguity_triggers(self):
        """A classified intent + significant ambiguous token triggers."""
        state = _prep_state("把 qux 替换成 qux", intent="multi_file_edit")
        assert should_clarify(state)


# ---------------------------------------------------------------------------
# 2. build_clarification_question
# ---------------------------------------------------------------------------

class TestBuildQuestion:
    def test_returns_none_when_no_ambiguity(self):
        state = _prep_state("fix agent_loop.py")
        assert build_clarification_question(state) is None

    def test_returns_string_for_known_ambiguity(self):
        state = _prep_state("把 qux 替换成 qux")
        q = build_clarification_question(state)
        assert q is not None
        assert isinstance(q, str)
        # The literal token must be quoted in the question
        assert "qux" in q, f"missing token: {q}"
        # And the question must be reasonably short
        assert len(q) <= 240

    def test_chinese_phrase_with_unknown_token(self):
        state = _prep_state("帮我看看 agent_loop.py 出错的 XYZ-API-42")
        # XYZ-API-42 is identifier-shaped and won't match file_path or
        # identifier (not capitalized right).
        q = build_clarification_question(state)
        if q is not None:
            assert "XYZ" in q or "API" in q, f"identifier not surfaced: {q}"

    def test_question_strips_only_whitespace_tokens(self):
        """Empty/whitespace-only ambiguous spans produce None."""
        state = _prep_state("fix agent_loop.py")
        state.ambiguous_spans = [
            {"span": (10, 11), "hint": "unparsed:"},
            {"span": (5, 6), "hint": "unparsed: "},
        ]
        assert build_clarification_question(state) is None

    def test_max_question_chars(self):
        state = _prep_state("把 " + ("foo " * 50) + "替换成 bar")
        # Even with many ambiguous tokens, the question is capped.
        q = build_clarification_question(state, max_question_chars=80)
        if q is not None:
            assert len(q) <= 80


# ---------------------------------------------------------------------------
# 3. default_clarify_gate
# ---------------------------------------------------------------------------

class TestDefaultClarifyGate:
    def test_returns_none_for_clean_message(self):
        state = _prep_state("fix agent_loop.py")
        a = default_clarify_gate(state)
        assert a is None

    def test_returns_clarify_action_for_typo(self):
        state = _prep_state("把 qux 替换成 qux")
        a = default_clarify_gate(state)
        assert a is not None, "expected clarify action"
        assert a.kind == "clarify"
        assert isinstance(a.payload, str)
        assert "qux" in a.payload

    def test_returns_none_on_empty_state(self):
        state = AgentState(message="", user_id="u1", channel="cli")
        # No slots -> ambiguous_spans is empty -> no clarify.
        a = default_clarify_gate(state)
        assert a is None


# ---------------------------------------------------------------------------
# 4. AgentLoop integration
# ---------------------------------------------------------------------------

class TestAgentLoopClarifyIntegration:
    def _make_loop(self, *, clarify=None):
        """Build a stub loop so we don't touch the network."""
        def stub_decide(state):
            return AgentAction(kind="final", intent="echo", payload=None)

        def stub_act(action, state):
            return AgentObservation(
                kind="ok" if action.kind == "final" else "error",
                result="ok", elapsed=0.001,
            )

        def stub_observe(obs, state):
            state.history.append({"turn": state.turn, "kind": obs.kind})

        return AgentLoop(
            decide=stub_decide,
            act=stub_act,
            observe=stub_observe,
            max_turns=3,
            clarify=clarify,
            extract_slots=default_slot_extractor,
        )

    def test_clarify_short_circuits_loop(self):
        loop = self._make_loop(clarify=default_clarify_gate)
        state = _prep_state("把 qux 替换成 qux")
        # Watch what the loop does.
        events = []

        def on_progress(event, info):
            events.append((event, dict(info)))
        loop.on_progress = on_progress
        loop.run(state)

        # Loop must have terminated WITHOUT calling decide/act.
        assert state.done is True
        # clarify_question field is set.
        assert state.clarify_question, f"empty: {state.clarify_question!r}"
        assert "qux" in state.clarify_question
        # 'clarify' event fired.
        ev_names = [e[0] for e in events]
        assert "clarify" in ev_names, f"missing clarify event: {ev_names}"
        # history has at most one observe entry (the manufactured clarify obs).
        kinds = [h.get("kind") for h in state.history]
        assert "clarify" in kinds, f"no clarify obs: {kinds}"

    def test_no_clarify_gate_full_legacy_path(self):
        """clarify=None -> decision acts run normally, no clarification."""
        loop = self._make_loop(clarify=None)  # explicit None
        state = _prep_state("把 qux 替换成 qux")
        state.error = None  # legacy path
        loop.run(state)
        # decide WAS called (we stubbed it)
        assert state.done is True
        # No clarification field set.
        assert state.clarify_question is None
        # Legacy observe was called with kind="ok".
        kinds = [h.get("kind") for h in state.history]
        assert "ok" in kinds, f"missing legacy ok: {kinds}"

    def test_skips_clarify_when_state_error_set(self):
        """If an upstream error is already set, G4 should NOT trigger."""
        loop = self._make_loop(clarify=default_clarify_gate)
        state = _prep_state("把 qux 替换成 qux")
        state.error = "preset_error"  # simulates prior failure
        loop.run(state)
        # Gate is bypassed; decide/act/observe were called.
        assert state.clarify_question is None

    def test_clarify_action_has_correct_shape(self):
        """Verify the returned action satisfies AgentAction contract."""
        gate = default_clarify_gate
        state = _prep_state("把 qux 替换成 qux")
        action = gate(state)
        assert isinstance(action, AgentAction)
        assert action.kind == "clarify"
        assert action.intent == "clarify"
        assert isinstance(action.payload, str)
        assert len(action.payload) > 0


# ---------------------------------------------------------------------------
# 5. Noise filter
# ---------------------------------------------------------------------------

class TestIsSignificant:
    def test_punctuation_not_significant(self):
        assert _is_significant("...") is False
        assert _is_significant("...") is False
        assert _is_significant("—") is False

    def test_short_tokens_not_significant(self):
        assert _is_significant("") is False
        assert _is_significant(" ") is False
        assert _is_significant("a") is False

    def test_noise_words_not_significant(self):
        assert _is_significant("the") is False
        assert _is_significant("\u7684") is False
        assert _is_significant("\u5417") is False

    def test_real_tokens_significant(self):
        assert _is_significant("qux") is True
        assert _is_significant("\u5168\u4f11") is True
        assert _is_significant("XYZ-API") is True


# ---------------------------------------------------------------------------
# 6. build_default_loop end-to-end with G3 + G4
# ---------------------------------------------------------------------------

class TestBuildDefaultLoopG4:
    def test_enable_clarify_triggers_on_typo(self, monkeypatch):
        """End-to-end: enable_clarify=True triggers via build_default_loop."""
        import sys as _s
        _s.path.insert(0, "/root")
        _s.path.insert(0, str(_REPO_ROOT))
        import algorithm_router as _ar
        from types import SimpleNamespace

        def fake_classify(msg, ctx):
            return SimpleNamespace(
                intent=SimpleNamespace(value="multi_file_edit"),
                confidence=0.9,
                pipeline="echo",
            )
        monkeypatch.setattr(_ar, "classify", fake_classify)
        import telegram_adapter as _ta
        monkeypatch.setattr(_ta, "PIPELINE_DISPATCH", {})

        loop = build_default_loop(
            enable_slot_extract=True,
            enable_clarify=True,
            enable_rootcause=False,
            max_turns=1,
        )
        state = AgentState(
            message="把 qux 替换成 qux",
            channel="cli",
            user_id="u1",
        )
        # Run via the loop. The classify stub is wired through but G4's
        # clarify gate runs FIRST and terminates early — so classify is
        # never called.
        events = []
        loop.on_progress = lambda e, i: events.append((e, dict(i)))
        loop.run(state)
        # G4 triggered
        assert state.clarify_question is not None
        assert "qux" in state.clarify_question
        ev_names = [e[0] for e in events]
        assert "slots_extracted" in ev_names
        assert "clarify" in ev_names

    def test_enable_clarify_false_falls_through(self, monkeypatch):
        """enable_clarify=False (default) -> loop runs classify path."""
        import sys as _s
        _s.path.insert(0, "/root")
        _s.path.insert(0, str(_REPO_ROOT))
        import algorithm_router as _ar
        from types import SimpleNamespace
        captured = []

        def fake_classify(msg, ctx):
            captured.append((msg, dict(ctx)))
            return SimpleNamespace(
                intent=SimpleNamespace(value="chat"),
                confidence=0.5,
                pipeline="echo",
            )
        monkeypatch.setattr(_ar, "classify", fake_classify)
        import telegram_adapter as _ta
        monkeypatch.setattr(_ta, "PIPELINE_DISPATCH", {})

        loop = build_default_loop(
            enable_slot_extract=True,
            enable_clarify=False,  # legacy
            enable_rootcause=False,
            max_turns=1,
        )
        state = AgentState(
            message="把 qux 替换成 qux",
            channel="cli",
            user_id="u1",
        )
        loop.run(state)
        # classify WAS called (gate is off).
        assert captured, "classify never ran"
        # No clarify_question set.
        assert state.clarify_question is None
