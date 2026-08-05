"""G4 — Ambiguity clarification helpers.

Goal:
    When a user message contains tokens that no G3 slot covered (computed
    by ``slot_extractor.find_ambiguous_spans``) AND the message looks
    directive (has a command_verb OR an intent was already classified),
    we should ask the user to clarify those tokens before dispatching to
    a pipeline / LLM call. A wasted LLM call on a typo'd identifier is
    far more expensive than one short clarification round-trip.

Triggering rules (intentionally conservative — only clarify when it's
worth more than going ahead):

    1. ``state.slots`` is empty AND the message has directive energy
       (command_verb or classified intent). Pure ambient chat doesn't
       trigger this.
    2. ``state.ambiguous_spans`` covers >= 1 *significant* token
       (significance = longer than 1 char OR contains no obvious noise
       word from a stop-list). A single character of stray whitespace
       never triggers clarification.
    3. The ambiguous tokens include something that's plausibly a name
       (identifier-shaped) OR the message has an obvious typo pattern
       (digit swap, mixed case noise, ...).

Question construction:
    Use the *exact* chars the user wrote (preserved verbatim) and surface
    them in a short Chinese-formatted question. Example::

        \u201c\u4f60\u63d0\u5230\u7684 \u2018\u5168\u4f11\u2019 \u4e0d\u662f\u6211\u77e5\u9053\u7684\u8303\u56f4\u4fee\u9970\u7b26\uff0c\u4f60\u60f3\u8bf4\u7684\u662f\u201c\u5168\u90e8\u201d\u5417\uff1f\u8bf7\u8f93\u51fa\u4f60\u60f3\u8981\u7684\u4fee\u6539\u8303\u56f4\u3002\u201d

No LLM call. Pure function. ~1ms.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

import os as _os
import sys as _sys
_HERE = _os.path.dirname(_os.path.abspath(__file__))
if _HERE not in _sys.path:
    _sys.path.insert(0, _HERE)
try:
    from slot_extractor import Span, Slot  # type: ignore  # noqa: F401
except Exception:
    try:
        from algorithm.utils.slot_extractor import Span, Slot  # type: ignore  # noqa: F401
    except Exception:
        # Span/Slot are only used for type hints below; missing them is OK
        Span = None  # type: ignore
        Slot = None  # type: ignore


# Tokens that are noise, not worth a clarification question.
_NOISE_TOKENS = frozenset({
    # CJK function words / particles / punctuation
    "\u7684", "\u4e86", "\u662f", "\u6211", "\u4f60", "\u4ed6", "\u5979", "\u5b83",
    "\u5728", "\u4e0a", "\u4e0b", "\u4e2d", "\u91cc", "\u4e2a", "\u4e9b", "\u90a3",
    "\u8fd9", "\u90a3\u4e2a", "\u8fd9\u4e2a", "\u90a3\u4e9b", "\u8fd9\u4e9b",
    "\u5417", "\u5462", "\u554a", "\u561b", "\u54e6", "\u5614", "\u54a6", "\u5494",
    "\u5305", "\u8ba9", "\u628a", "\u5c06", "\u4ee5", "\u4e3a", "\u4ec0",
    "\u4ec0\u4e48", "\u600e", "\u600e\u4e48", "\u4e3a\u4ec0\u4e48",
    "\u4e0d", "\u5224", "\u5224\u65ad",
    # English stop-words
    "the", "a", "an", "of", "to", "for", "in", "on", "and", "or", "but",
    "i", "you", "we", "they", "it", "this", "that", "these", "those",
    "is", "are", "was", "were", "be", "been", "do", "does", "did",
    "have", "has", "had", "can", "could", "should", "would", "may",
    "might", "must", "will", "shall", "me", "my", "your", "their", "our",
    "with", "by", "from", "as", "at", "if", "then", "so", "than", "into",
})

# Hard-stop: never ask clarifications on these words even if they appear
# in the ambiguous span. Common CJK/English particles + greetings.
_HARD_STOP = frozenset({
    "\u4f60\u597d", "\u4f60\u597d\u554a", "\u55e8", "\u55e8\u554a",
    "\u8c22\u8c22", "\u591a\u8c22", "\u4e0d\u8c22",
    "hi", "hello", "hey", "thanks", "thank", "bye", "ok", "okay",
})

# Looks-like-typo heuristic. Catches patterns like full-token typo with
# repeated chars ("xxxxxxx") OR random consonant clusters ("qwer").
_TYPO_PATTERNS = [
    re.compile(r"(.)\1{3,}"),            # xxxx — four+ repeats
    re.compile(r"^[bcdfghjklmnpqrstvwxz]{5,}$", re.IGNORECASE),  # CCCC
]


# Directive-energy signals. Tokens that strongly suggest the user is
# asking us to DO something, even when the command_verb slot missed.
_DIRECTIVE_SIGNALS = frozenset({
    "\u628a", "\u5c06", "\u8bf7", "\u5e2e\u6211", "\u5e2e\u67e5", "\u5e2e\u5199",
    "\u5e2e\u770b", "\u8ba9", "\u7ed9\u6211", "\u67e5",
    "please", "please,",
})


def _has_directive_signal(message: str, ambiguous_tokens: List[str]) -> bool:
    """Decide if the message has directive energy outside of command_verb."""
    if not message:
        return False
    stripped = message.lstrip()
    head = stripped[:4]
    if any(head.startswith(sig) for sig in _DIRECTIVE_SIGNALS):
        return True
    # mid-message directives matter too: "帮我", "请"
    if "\u5e2e\u6211" in message or "\u8bf7" in stripped[:8]:
        return True
    return False


def _looks_like_known_identifier(tok: str, slots: Dict[str, Any]) -> bool:
    """Return True when ``tok`` looks like a *legitimate* identifier that
    the user is clearly referring to (CamelCase class name, function
    call, already-known module). When False, the identifier is treated
    as ambiguous and surfaced in the clarification question.

    Heuristics — keep them conservative so we err on the side of asking
    rather than silently misrouting.
    """
    if not tok or not isinstance(tok, str):
        return True
    s = re.sub(r"[^A-Za-z0-9_]", "", tok)
    if not s:
        return True

    # CamelCase / PascalCase class or function name (lower/upper mix
    # with both shapes present): "AgentLoop", "extractSlots",
    # "UserService". The first char may be lower for fn names.
    if len(s) >= 4 and re.search(r"[A-Z]", s) and re.search(r"[a-z]", s):
        # Heuristic: at least one internal uppercase letter (CamelCase)
        # or the trailing pattern of a snake_case function
        if re.search(r"[a-z][A-Z]", s) or "_" in tok:
            return True

    # The identifier is part of the file_path slot's basename →
    # the user is clearly referring to the same symbol.
    for fp in (slots or {}).get("file_path") or []:
        v = (fp or {}).get("value", "")
        if isinstance(v, str) and tok in v:
            return True

    # Long snake/kebab names that look intentional are usually legit.
    if len(s) >= 8 and re.fullmatch(r"[a-z][a-z0-9_]*", s):
        return True

    return False


# Identifiers / proper nouns that almost certainly need the user to
# clarify (function names, class names). 1+ alpha + 1+ digit OR mixed
# case noise counts.
def _looks_like_identifier(tok: str) -> bool:
    if not tok:
        return False
    # letters and digits only — likely code identifier
    stripped = re.sub(r"[^A-Za-z0-9_]", "", tok)
    if len(stripped) >= 6 and re.search(r"[A-Za-z]", stripped) and re.search(r"[0-9]", stripped):
        return True
    if any(p.match(stripped) for p in _TYPO_PATTERNS):
        return True
    return False


def _is_significant(tok: str) -> bool:
    """Decide whether a token is worth asking about."""
    t = (tok or "").strip()
    if not t:
        return False
    if t in _HARD_STOP:
        return False
    if t in _NOISE_TOKENS:
        return False
    if len(t) <= 1:
        return False
    # Pure punctuation — not significant.
    if all(not c.isalnum() for c in t):
        return False
    return True


def _extract_tokens_from_ambiguous(ambiguous: List[Dict[str, Any]]) -> List[str]:
    """Pull the literal token out of each ambiguous-span dict.

    Ambiguous-span dicts from slot_extractor carry a ``hint`` like
    "unparsed:\u5168\u4f11". We split that off and keep just the literal.
    """
    out: List[str] = []
    for a in ambiguous or []:
        hint = (a or {}).get("hint", "")
        if not isinstance(hint, str):
            continue
        if hint.startswith("unparsed:"):
            tok = hint[len("unparsed:"):]
        else:
            tok = hint
        if tok:
            out.append(tok.strip())
    return out


def should_clarify(
    state: Any,
    *,
    min_significant_tokens: int = 1,
    require_directive: bool = True,
) -> bool:
    """Decide whether G4 should trigger a clarification round.

    Conservative by design. Returns False when:
      - the message had at least one slot extracted AND no
        significant ambiguous token
      - the message has no directive energy AND no slots
      - the user is just chatting (no command verb, no classified intent)

    Returns True when:
      - we found ≥ ``min_significant_tokens`` non-noise tokens in
        ``state.ambiguous_spans``
      - AND either the message is directive (command_verb present or
        intent classified) OR we already know the requested file_path
        (the user clearly meant to do something to it)
    """
    slots = getattr(state, "slots", None) or {}
    ambiguous = getattr(state, "ambiguous_spans", None) or []
    intent = (getattr(state, "intent", None) or "").strip().lower()
    message = (getattr(state, "message", "") or "")

    # Cheap fast-path: no ambiguous spans at all.
    if not ambiguous:
        return False

    # Gather the literal tokens from each ambiguous span.
    raw_tokens = _extract_tokens_from_ambiguous(ambiguous)
    significant = [t for t in raw_tokens if _is_significant(t)]

    if len(significant) < min_significant_tokens:
        return False

    if require_directive:
        has_verb = bool(slots.get("command_verb"))
        has_file = bool(slots.get("file_path"))
        has_intent = bool(intent) and intent != "unknown"
        has_signal = _has_directive_signal(message, raw_tokens)
        if not (has_verb or has_intent or has_file or has_signal):
            return False

    return True


def build_clarification_question(
    state: Any,
    *,
    max_tokens: int = 3,
    max_question_chars: int = 240,
) -> Optional[str]:
    """Construct a short clarification question for the user.

    Returns:
      - ``None`` when there's nothing worth asking (caller should
        continue and not terminate the loop on clarify).
      - A short Chinese question (max ``max_question_chars`` characters)
        ending with a request for the user to restate the ambiguous
        portion.

    Example:
        state.message = "\u6539 \u5168\u4f11 agent_loop.py"
        ambiguous_spans = [{"hint": "unparsed:\u5168\u4f11", "span": (2, 4)}]
        → "\u4f60\u63d0\u5230\u7684 \u2018\u5168\u4f11\u2019 ... \u8bf7\u8f93\u51fa\u4f60\u60f3\u8981\u7684\u4fee\u6539\u8303\u56f4\u3002"
    """
    ambiguous = getattr(state, "ambiguous_spans", None) or []
    raw_tokens = _extract_tokens_from_ambiguous(ambiguous)

    # Also surface identifier slots that look like potentially-typo'd
    # names. Without this, an input like "看看 agent_loop.py 出错的
    # XYZ-API-42" loses XYZ/API because they get classified as
    # identifiers instead of ambiguous spans. The user clearly is
    # referencing something the assistant doesn't recognise, so it
    # deserves a clarification round just as much.
    slots = getattr(state, "slots", None) or {}
    for ident in (slots.get("identifier") or []):
        val = (ident or {}).get("value", "")
        if isinstance(val, str) and val and _is_significant(val):
            if not _looks_like_known_identifier(val, slots):
                raw_tokens.append(val)

    # Dedup preserving order.
    seen = set()
    deduped_tokens = []
    for t in raw_tokens:
        if t in seen:
            continue
        seen.add(t)
        deduped_tokens.append(t)

    significant = [t for t in deduped_tokens if _is_significant(t)][:max_tokens]
    if not significant:
        return None

    # Compose a question in Chinese (matches the project's Chinese-first
    # UI surface). The literal tokens are quoted verbatim so the user
    # can see exactly what we didn't understand.
    quoted = "\u3001".join(f"\u201c{t}\u201d" for t in significant)
    n = len(significant)

    # If any token looks like a code identifier / typo, suggest an
    # identifier-shaped correction.
    if any(_looks_like_identifier(t) for t in significant):
        lead = (
            f"\u4f60\u63d0\u5230\u7684\u672a\u77e5\u8bcd {quoted} \u770b\u8d77\u6765\u50cf\u4ee3\u7801"
        )
    elif any("\u4e2d\u6587" in t or "\u5168" in t or "\u53ea" in t for t in significant):
        lead = (
            f"\u4f60\u63d0\u5230\u7684\u8303\u56f4\u63cf\u8ff0 {quoted} \u6211\u8fd8\u4e0d\u80fd\u786e\u5b9a"
        )
    else:
        lead = f"\u4f60\u63d0\u5230\u7684 {quoted} \u4e0d\u662f\u6211\u77e5\u9053\u7684"

    suffix_options = [
        "\u8bf7\u91cd\u65b0\u8868\u8ff0\u4f60\u60f3\u8981\u7684\u5185\u5bb9\u3002",
        "\u8bf7\u8f93\u51fa\u4f60\u60f3\u8868\u8fbe\u7684\u539f\u610f\u3002",
        "\u8bf7\u53cd\u8be5\u9879\u6216\u4fee\u6539\u540e\u91cd\u8bd5\u3002",
    ]
    suffix = suffix_options[n % len(suffix_options)]
    q = f"{lead}\uff0c{suffix}"
    if len(q) > max_question_chars:
        q = q[: max_question_chars - 1] + "\u2026"
    return q


__all__ = [
    "should_clarify",
    "build_clarification_question",
    "_is_significant",
    "_looks_like_identifier",
]
