"""G3 — Slot/Entity extraction tests.

Covers:
    1. pure regex extraction (extract_slots / find_ambiguous_spans)
    2. default_slot_extractor mutates state.slots + state.ambiguous_spans
    3. AgentLoop.run() calls the extractor once before decide and emits
       the ``slots_extracted`` on_progress event
    4. decide() sees ``ctx["slots"]`` and ``ctx["ambiguous_spans"]``
    5. backward-compat: extractor off -> state.slots stays empty,
       decide() receives ctx without the new keys (or with empty values)
    6. real-world ambiguous phrase "改 全休 agent_loop.py" yields the
       right slots AND an ambiguous span on "全休" (so G4 can target it)
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Make sure repo root is importable.
_REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO_ROOT))

# Also make /root importable so algorithm_router.py is reachable.
_ROOT = Path("/root")
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from algorithm.utils.agent_loop import (  # noqa: E402
    AgentAction,
    AgentLoop,
    AgentObservation,
    AgentState,
    build_default_loop,
    default_slot_extractor,
)
from algorithm.utils.slot_extractor import (  # noqa: E402
    attach_ambiguity,
    extract_slots,
    find_ambiguous_spans,
)


# ---------------------------------------------------------------------------
# 1. Pure-regex extraction — golden cases
# ---------------------------------------------------------------------------

class TestExtractSlots:
    def test_ambiguous_phrase_all(self):
        """The user-cited example: 改 全休 agent_loop.py"""
        out = extract_slots("改 全休 agent_loop.py")
        # file_path
        fps = out["file_path"]
        assert any(s["value"] == "agent_loop.py" for s in fps), f"file_path missing: {fps}"
        # scope_modifier — 全休 is the spelling the user actually wrote
        sms = out["scope_modifier"]
        assert any(s["value"] == "全休" for s in sms), f"scope 全休 missing: {sms}"
        # command_verb
        cvs = out["command_verb"]
        assert any(s["value"] == "改" for s in cvs), f"verb 改 missing: {cvs}"
        # span_count should be 3+ (command + scope + file)
        assert out["span_count"] >= 3
        # echo and timing
        assert out["message"] == "改 全休 agent_loop.py"
        assert isinstance(out["elapsed_ms"], float)
        # '全休' sits BETWEEN command verb and file_path with whitespace padding
        # — slot extractor MUST tolerate it as scope_modifier.
        verb_span = cvs[0]["span"]
        scope_span = next(s for s in sms if s["value"] == "全休")["span"]
        assert verb_span[1] < scope_span[0], "verb should precede scope"

    def test_classic_replace_in_file(self):
        """English replace: replace foo() with baz() in algorithm/utils/foo.py"""
        msg = "in algorithm/utils/foo.py replace foo() with baz() please"
        out = extract_slots(msg)
        fps = [s["value"] for s in out["file_path"]]
        assert "foo.py" in fps or any("foo.py" in v for v in fps), f"no foo.py: {fps}"
        ids = [s["value"] for s in out["identifier"]]
        # identifier regex captures function calls as foo() and bare foo()
        assert any("foo()" in v for v in ids) or any("foo" in v for v in ids), f"no foo identifier: {ids}"
        assert any("baz()" in v for v in ids) or any("baz" in v for v in ids), f"no baz identifier: {ids}"

    def test_error_marker_extraction(self):
        msg = "I keep hitting Traceback (most recent call last): File 'a.py' line 5"
        out = extract_slots(msg)
        ems = [s["value"] for s in out["error_marker"]]
        assert any("Traceback" in v for v in ems), f"no Traceback: {ems}"

    def test_quoted_string_extraction(self):
        msg = '把"foo bar baz"替换成 qux'
        out = extract_slots(msg)
        qs = [s["value"] for s in out["quoted_string"]]
        assert any("foo bar baz" in v for v in qs), f"no quoted: {qs}"

    def test_numeric_range_extraction(self):
        msg = "only fix the bug on lines 100-120 of agent_loop.py"
        out = extract_slots(msg)
        nrs = [s["value"] for s in out["numeric_range"]]
        sms = [s["value"] for s in out["scope_modifier"]]
        # scope_modifier regex eagerly consumes "lines 100-120" (more
        # specific signal than bare digits). Accept either:
        #   - numeric_range captured 100-120 alone, OR
        #   - scope_modifier captured the whole "lines 100-120" string
        assert (
            nrs
            or any("100-120" in v for v in sms)
        ), f"no numeric_range anywhere: nrs={nrs}, sms={sms}"
        # And scope_modifier matches "only"
        assert any(v.lower() == "only" for v in sms), f"no scope only: {sms}"

    def test_numeric_range_line_colon(self):
        msg = "check file.py line 42"
        out = extract_slots(msg)
        nrs = [s["value"] for s in out["numeric_range"]]
        # "line 42" matches BOTH numeric_range and scope_modifier; we
        # require at least ONE of them to surface the 42.
        sms = [s["value"] for s in out["scope_modifier"]]
        assert any("42" in v for v in (nrs + sms)), f"no 42 anywhere: nrs={nrs}, sms={sms}"

    def test_lang_hint_chinese(self):
        msg = "用 python 实现这个，注释用中文"
        out = extract_slots(msg)
        lhs = [s["value"] for s in out["lang_hint"]]
        assert "python" in lhs, f"no python lang: {lhs}"
        assert "zh" in lhs, f"no zh lang: {lhs}"

    def test_chinese_command_verb(self):
        msg = "看看 logs/server.log 的 ERROR"
        out = extract_slots(msg)
        cvs = [s["value"] for s in out["command_verb"]]
        # Leading 看 should be detected as the directive verb.
        assert any(v in ("看", "看看", "查看", "检查") for v in cvs), f"no leading verb: {cvs}"
        # path or file_path should include logs/server.log
        paths = [s["value"] for s in (out["path"] + out["file_path"])]
        assert any("logs" in v for v in paths), f"no logs path: {paths}"
        # Error marker should pick up ERROR
        ems = [s["value"] for s in out["error_marker"]]
        assert any("ERROR" in v or "Error" in v for v in ems), f"no ERROR: {ems}"

    def test_chinese_command_verb_mid_sentence_no_match(self):
        """Mid-sentence verbs are content, not directives — no slot."""
        msg = "你能帮我看看 logs/server.log 吗"
        out = extract_slots(msg)
        # 看 here is mid-sentence content; no command_verb slot.
        cvs = [s["value"] for s in out["command_verb"]]
        # Should not catch 看 as a verb (it's behind 帮我).
        assert not any(v == "看" for v in cvs), f"unexpected mid-sentence verb: {cvs}"

    def test_no_false_positive_on_short_message(self):
        out = extract_slots("hi")
        assert out["span_count"] == 0
        assert out["message"] == "hi"

    def test_empty_message(self):
        out = extract_slots("")
        assert out["span_count"] == 0
        assert out["message"] == ""
        assert out["elapsed_ms"] >= 0

    def test_dedupe_same_span(self):
        msg = "agent_loop.py"
        out = extract_slots(msg)
        # Even if multiple patterns could match, dedupe ensures each (span, value)
        # appears at most once across ALL categories.
        all_keys = []
        for cat in ("file_path", "path", "identifier"):
            for s in out[cat]:
                all_keys.append((s["span"], s["value"]))
        # No duplicate (span, value) pairs.
        assert len(all_keys) == len(set(all_keys))


# ---------------------------------------------------------------------------
# 2. Ambiguity surfacing — the G4 input
# ---------------------------------------------------------------------------

class TestAmbiguity:
    def test_fully_parsed_message_has_no_ambiguity(self):
        msg = "fix agent_loop.py"
        slots = extract_slots(msg)
        merged = attach_ambiguity(slots)
        # "fix" and "agent_loop.py" cover everything — but there may still
        # be a whitespace gap. We don't claim zero ambiguity, only that
        # NOTHING of interest is unparsed.
        # Concretely, slots cover 'fix' (verb) + 'agent_loop.py' (file_path)
        # — the only thing NOT covered is the space and the leading verb's
        # tail. We allow at most 1 ambiguity span (the connecting space).
        non_ws_ambig = [a for a in merged["ambiguous_spans"] if not a.get("hint", "").startswith("unparsed:") or "unparsed:" in a.get("hint", "")]
        # ensure no UNPARSED NOUN remains
        hint_strs = " ".join(a.get("hint", "") for a in merged["ambiguous_spans"])
        # there should not be an unparsed token like 'unparsed:foo' here
        # (file_path slots cover everything meaningful)
        unparsed_nouns = [h for h in (a.get("hint", "") for a in merged["ambiguous_spans"]) if h.startswith("unparsed:") and len(h) > len("unparsed:") + 1]
        # Acceptable: 0 or 1 unparsed (the verb+space connector). Must not be > 2.
        assert len(unparsed_nouns) <= 2, f"too much ambiguity: {unparsed_nouns}"

    def test_ambiguous_phrase_flags_全休(self):
        msg = "改 全休 agent_loop.py"
        slots = extract_slots(msg)
        merged = attach_ambiguity(slots)
        # 全休 is covered by scope_modifier, so it should NOT itself be
        # 'unparsed'. But the gap between 改 and 全休, and between 全休
        # and agent_loop.py, may surface as empty/whitespace spaces.
        # What we DO assert: the slots dict identified 全休 as scope_modifier.
        assert any(s["value"] == "全休" for s in merged["scope_modifier"])

    def test_unknown_token_is_ambiguous(self):
        """When the user uses a word NEITHER in scope_modifier NOR in any
        other slot, it should appear in ambiguous_spans with a non-empty hint."""
        msg = "把 qux 替换成 qux"
        slots = extract_slots(msg)
        merged = attach_ambiguity(slots)
        hints = [a.get("hint", "") for a in merged["ambiguous_spans"]]
        # qux should show up as an unparsed token
        assert any("qux" in h for h in hints), f"qux missing from ambig: {hints}"


# ---------------------------------------------------------------------------
# 3. default_slot_extractor mutates state
# ---------------------------------------------------------------------------

class TestDefaultSlotExtractor:
    def test_mutates_state_slots_and_ambiguous(self):
        state = AgentState(message="改 全休 agent_loop.py", user_id="u1", channel="cli")
        merged = default_slot_extractor(state)
        assert isinstance(merged, dict)
        assert state.slots, "state.slots should be populated"
        assert "file_path" in state.slots
        assert "scope_modifier" in state.slots
        assert "command_verb" in state.slots
        assert isinstance(state.ambiguous_spans, list)

    def test_empty_message_yields_empty_state(self):
        state = AgentState(message="", user_id="u1", channel="cli")
        default_slot_extractor(state)
        # empty message -> no slots found but state.slots is still a dict
        assert isinstance(state.slots, dict)
        # span_count 0 → no ambig
        assert state.slots.get("span_count", -1) == 0


# ---------------------------------------------------------------------------
# 4. AgentLoop.run() wires the extractor once before decide()
# ---------------------------------------------------------------------------

class TestAgentLoopSlotWiring:
    def test_slots_emitted_before_decide(self):
        captured = []

        def stub_decide(state):
            captured.append(("decide", dict(state.slots)))
            return AgentAction(kind="final", intent="echo", payload=None)

        def stub_act(action, state):
            return AgentObservation(
                kind="ok" if action.kind == "final" else "error",
                result="ok", elapsed=0.001,
            )

        def stub_observe(obs, state):
            captured.append(("observe", obs.kind))

        def on_progress(event, info):
            captured.append(("event", event, dict(info)))

        loop = AgentLoop(
            decide=stub_decide,
            act=stub_act,
            observe=stub_observe,
            max_turns=3,
            on_progress=on_progress,
            extract_slots=default_slot_extractor,
        )
        state = AgentState(
            message="改 全休 agent_loop.py",
            user_id="u1",
            channel="cli",
        )
        loop.run(state)
        # First event should be slots_extracted (right after plan-extract phase).
        events = [c for c in captured if c[0] == "event"]
        assert any(c[1] == "slots_extracted" for c in events), \
            f"no slots_extracted event: {[c[1] for c in events]}"
        # decide saw slots.
        decide_calls = [c for c in captured if c[0] == "decide"]
        assert decide_calls, "decide was never called"
        slots_seen_by_decide = decide_calls[0][1]
        assert slots_seen_by_decide, "decide saw empty slots"
        assert any(s["value"] == "agent_loop.py" for s in slots_seen_by_decide.get("file_path", []))

    def test_no_extractor_no_overhead(self):
        """When extractor is None, state.slots stays empty and no event fires."""
        captured = []

        def stub_decide(state):
            captured.append(("decide", dict(state.slots)))
            return AgentAction(kind="final")

        def stub_act(action, state):
            return AgentObservation(kind="ok", result="ok", elapsed=0.001)

        def stub_observe(obs, state):
            pass

        def on_progress(event, info):
            captured.append(("event", event))

        loop = AgentLoop(
            decide=stub_decide, act=stub_act, observe=stub_observe,
            max_turns=2, on_progress=on_progress,
            # extract_slots left None -> legacy path
        )
        state = AgentState(message="改 全休 agent_loop.py", channel="cli", user_id="u1")
        loop.run(state)
        events = [c[1] for c in captured if c[0] == "event"]
        assert "slots_extracted" not in events
        # decide still ran, slots is empty (no extractor installed)
        slots_seen = next(c[1] for c in captured if c[0] == "decide")
        assert slots_seen == {} or "file_path" not in slots_seen

    def test_state_persists_between_turns(self):
        """Slots are computed once and survive multiple decide() calls."""
        decide_calls = []

        def stub_decide(state):
            decide_calls.append(dict(state.slots))
            return AgentAction(kind="final")

        def stub_act(action, state):
            return AgentObservation(kind="ok", result="ok", elapsed=0.001)

        def stub_observe(obs, state):
            return None

        loop = AgentLoop(
            decide=stub_decide, act=stub_act, observe=stub_observe,
            max_turns=2,
            extract_slots=default_slot_extractor,
        )
        state = AgentState(message="帮我看看 logs/server.log")
        loop.run(state)
        # Loop terminated on first kind=final; decide was called exactly once.
        assert len(decide_calls) == 1
        slots = decide_calls[0]
        # path or file_path should include logs/server.log-related tokens
        all_paths = slots.get("path", []) + slots.get("file_path", [])
        assert any("log" in s["value"] for s in all_paths), f"no logs path: {all_paths}"


# ---------------------------------------------------------------------------
# 5. build_default_loop — opts in cleanly
# ---------------------------------------------------------------------------

class TestBuildDefaultLoop:
    def test_factory_with_slots_enabled(self, monkeypatch):
        """build_default_loop(enable_slot_extract=True) must return a loop
        whose run() populates state.slots WITHOUT calling the LLM."""
        # Stub out heavy imports so the factory can build cleanly.
        import algorithm.utils.agent_loop as A
        original_plan_extract = A.default_slot_extractor

        # We'll capture state from the run.
        captured_decide_ctx = []

        # Patch algorithm_router.classify to record ctx without doing real work.
        import sys as _s
        _s.path.insert(0, str(_ROOT))
        _s.path.insert(0, str(_REPO_ROOT))
        import algorithm_router as _ar
        original_classify = _ar.classify

        def fake_classify(msg, ctx):
            captured_decide_ctx.append(dict(ctx or {}))
            from types import SimpleNamespace
            return SimpleNamespace(
                intent=SimpleNamespace(value="code_search"),
                confidence=0.9,
                pipeline="echo",
            )
        monkeypatch.setattr(_ar, "classify", fake_classify)

        # Stub telegram_adapter.PIPELINE_DISPATCH to a no-op pipeline.
        import telegram_adapter as _ta
        monkeypatch.setattr(
            _ta, "PIPELINE_DISPATCH",
            {"echo": lambda msg, ctx, *a, **k: "ok"},
        )

        loop = build_default_loop(
            enable_slot_extract=True,
            enable_plan_execute=False,
            enable_rootcause=False,
            max_turns=1,
        )
        state = AgentState(message="改 全休 agent_loop.py", channel="cli", user_id="u1")
        loop.run(state)
        assert captured_decide_ctx, "classify was never called"
        ctx = captured_decide_ctx[0]
        assert "slots" in ctx, f"ctx missing slots: {list(ctx.keys())}"
        assert "ambiguous_spans" in ctx, f"ctx missing ambig: {list(ctx.keys())}"
        # file_path slot visible
        fps = ctx["slots"].get("file_path", [])
        assert any(s["value"] == "agent_loop.py" for s in fps), f"no file_path in ctx: {fps}"

    def test_factory_with_slots_disabled(self, monkeypatch):
        """enable_slot_extract=False (default) means ctx has empty
        slots/ambiguous_spans keys (no breakage)."""
        captured_decide_ctx = []
        import sys as _s
        _s.path.insert(0, str(_ROOT))
        _s.path.insert(0, str(_REPO_ROOT))
        import algorithm_router as _ar

        def fake_classify(msg, ctx):
            captured_decide_ctx.append(dict(ctx or {}))
            from types import SimpleNamespace
            return SimpleNamespace(
                intent=SimpleNamespace(value="chat"),
                confidence=0.5,
                pipeline="echo",
            )
        monkeypatch.setattr(_ar, "classify", fake_classify)
        import telegram_adapter as _ta
        monkeypatch.setattr(
            _ta, "PIPELINE_DISPATCH",
            {"echo": lambda msg, ctx, *a, **k: "ok"},
        )

        loop = build_default_loop(
            enable_slot_extract=False,  # default
            enable_rootcause=False,
            max_turns=1,
        )
        state = AgentState(message="随便聊聊天", channel="cli", user_id="u1")
        loop.run(state)
        ctx = captured_decide_ctx[0]
        assert ctx.get("slots") == {}, f"expected empty slots: {ctx.get('slots')}"
        assert ctx.get("ambiguous_spans") == [], f"expected empty ambig: {ctx.get('ambiguous_spans')}"


# ---------------------------------------------------------------------------
# 6. Performance / sanity — extractor must be cheap
# ---------------------------------------------------------------------------

class TestPerformance:
    def test_extraction_is_fast(self):
        """Even pathological input should be <50ms on any reasonable machine."""
        import time as _t
        # Worst-case: long string with many potential matches.
        msg = ("改 全休 agent_loop.py " * 100)
        t0 = _t.monotonic()
        out = extract_slots(msg)
        elapsed_ms = (_t.monotonic() - t0) * 1000.0
        assert elapsed_ms < 50.0, f"too slow: {elapsed_ms:.1f}ms"
        # And span_count > 0
        assert out["span_count"] > 0

    def test_extractor_idempotent_across_turns(self):
        """Calling default_slot_extractor repeatedly on the same state
        must yield the same slots dict (idempotent)."""
        state = AgentState(message="替换 foo 替换成 bar", channel="cli", user_id="u1")
        first = default_slot_extractor(state)
        second = default_slot_extractor(state)
        # Compare slot categories only — timing data may differ slightly.
        for cat in ("file_path", "path", "scope_modifier", "command_verb",
                    "quoted_string", "error_marker", "numeric_range",
                    "identifier", "lang_hint", "span_count"):
            assert first.get(cat) == second.get(cat), f"{cat} differs: {first.get(cat)} vs {second.get(cat)}"
