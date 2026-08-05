"""Slot/Entity extraction — pure regex, no LLM, O(ms).

Why this exists (G3):
    The agent loop used to forward the raw user message to the decider /
    LLM as one opaque string. That meant ambiguous inputs like
    "改 全休 agent_loop.py" or "把 foo 换成 bar" were either silently
    mis-resolved or wasted an LLM call just to extract what a 30-LOC
    regex layer can do deterministically.

    G3 introduces a structured "slot" view of the message BEFORE the
    decider runs. Each slot is a (key, value, span) triple where span
    is the (start, end) character offset into the original message —
    G4 (ambiguity clarification) consumes these spans to point users
    at the ambiguous region rather than asking open-ended questions.

Slot inventory (9 categories, conservative):

    file_path        — repo-relative file mention with .py/.md/.json/...
    scope_modifier   — "全部" / "all" / "only X" / "只改..." / "全休"
    command_verb     — first-action verb: 改/修/查/删/写/补/加/run/...
    quoted_string    — "..." or '...' or 「...」or "…"
    error_marker     — Traceback / Exception: / Error: / 失败/出错/...
    numeric_range    — 1-10 / 第3行 / L100-L120 / :42 / 第 3 段
    path             — absolute /home/foo or ./relative or ../up
    identifier       — foo(), ClassName, ENV_VAR
    lang_hint        — "用 python" / "in rust" / "中文回答"

Each slot yields `{"value": ..., "span": (start, end)}`. The message
itself is returned alongside so callers can re-attach the spans.

No external deps. No LLM. Idempotent. Safe to call inside a request
hot path. Each pattern is intentionally narrow — false-negatives are
acceptable (the decider still works on the raw message), false-positives
are not (the slot must literally appear in the message).

Usage:
    from slot_extractor import extract_slots
    out = extract_slots("改 全休 agent_loop.py")
    #   {
    #     "file_path":     [{"value": "agent_loop.py", "span": (5, 19)}],
    #     "command_verb":  [{"value": "改",            "span": (0, 1)}],
    #     "scope_modifier": [{"value": "全部",         "span": (2, 4)}],
    #     ...
    #     "message": "改 全休 agent_loop.py",
    #     "span_count": 3,
    #   }
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

Span = Tuple[int, int]
Slot = Dict[str, Any]  # {"value": str, "span": Span}
SlotMap = Dict[str, List[Slot]]


# ── Pattern catalogue ─────────────────────────────────────────────────────
# Each pattern is a pre-compiled regex with named/positional groups.
# Order matters within a category — first match wins per (start, end)
# window. Patterns are intentionally narrow to minimise false positives.

# file_path: things that end in .py/.md/.yaml/.yml/.json/.toml/.txt/.sh/.js/.ts/.go
_RE_FILE_EXT = (
    r"\b[\w./-]+\.(?:py|md|markdown|rst|yaml|yml|json|toml|txt|sh|bash|js|ts|tsx|jsx|"
    r"go|rs|java|kt|c|cc|cpp|h|hpp|cs|rb|php|sql|html|css|scss|vue|svelte|ipynb|log)\b"
)
_RE_FILE_PATH = re.compile(_RE_FILE_EXT, flags=re.UNICODE)

# scope_modifier: explicit universal/limited markers. Chinese + English.
_RE_SCOPE = re.compile(
    r"(全部|全休|所有|整个|全量|全篇|全栈|全员|all|entire|everything|"
    r"only|just|只改|只修|只查|只读|只写|单单|仅|仅仅|只|专门|"
    r"第[一二三四五六七八九十0-9]+个|第[一二三四五六七八九十0-9]+段|"
    r"line\s*\d+|lines?\s*\d+\s*[-~]\s*\d+|L\d+\s*[-~]\s*L?\d*)",
    flags=re.IGNORECASE | re.UNICODE,
)

# command_verb: leading or near-leading imperative verb. Anchored to
# line-start OR after a colon/semicolon to avoid mid-sentence noise.
_CV_VERBS = (
    # Chinese
    "改", "修", "修一下", "修改", "删除", "删", "替换", "换", "更换", "查", "查找",
    "搜索", "搜索一下", "看", "读", "检查", "分析", "解析", "调试", "跑", "运行",
    "执行", "测试", "写", "加", "补", "添", "插入", "提交", "推送", "部署",
    "回滚", "撤销", "重做", "重构", "优化", "整理", "清空", "清理", "统计",
    "统计一下", "列出", "显示", "打印", "解释", "说明", "总结", "生成", "创建",
    "新建", "去掉", "移除", "忽略", "跳过", "继续", "中止", "停止", "重启",
    # English
    "fix", "patch", "edit", "rewrite", "refactor", "delete", "remove", "replace",
    "swap", "swap", "search", "grep", "find", "lookup", "inspect", "analyse",
    "analyze", "parse", "debug", "run", "execute", "test", "write", "add",
    "append", "prepend", "insert", "commit", "push", "deploy", "rollback",
    "revert", "redo", "optimize", "improve", "tidy", "clean", "clear",
    "count", "list", "show", "print", "explain", "summarize", "summary",
    "generate", "create", "build", "make", "skip", "ignore", "continue",
    "abort", "stop", "restart", "kill",
)

# Build a union regex that prefers longer verbs first (greedy match).
_CV_PATTERN = re.compile(
    r"(?:^|[\s，,。；;:：])(?P<verb>" + "|".join(re.escape(v) for v in sorted(_CV_VERBS, key=len, reverse=True)) + r")(?=[\s，,。.;；:：\u4e00-\u9fffA-Za-z0-9_/.\-]|$)",
    flags=re.UNICODE,
)

# quoted_string: ASCII / Chinese quotes. Non-greedy.
_RE_QUOTED = re.compile(
    r"\"([^\"\\]*(?:\\.[^\"\\]*)*)\"|"
    r"'([^'\\]*(?:\\.[^'\\]*)*)'|"
    r"「([^」]*)」|"
    r"『([^』]*)』|"
    r"“([^”]*)”|"
    r"‘([^’]*)’",
    flags=re.UNICODE,
)

# error_marker: classic stack-trace / exception signatures.
_RE_ERROR = re.compile(
    r"(Traceback \(most recent call last\)|"
    r"Exception(?:[ \t]+[A-Za-z_][\w.]*)?:|"
    r"Error:[^\n]*|"
    r"FAILED[^\n]*|"
    r"panic:[^\n]*|"
    r"Segmentation fault[^\n]*|"
    r"SyntaxError[^\n]*|"
    r"IndentationError[^\n]*|"
    r"\b(?:errno|err)[: =][^\n]*|"
    # Bare log-level markers — must be upper-cased to avoid the noun "error".
    r"\b(?:ERROR|WARN(?:ING)?|INFO|FATAL|CRITICAL|DEBUG)\b[^\n]*|"
    r"错误[^\n。;]*?|"
    r"失败[^\n。;]*?|"
    r"出错[^\n。;]*?|"
    # Exception: a terminating adjective like "出错的 XYZ-API-42"
    # shouldn't drag the whole identifier into error_marker; stop the
    # match at the first identifier-shaped token (Latin/dash/digit
    # run ≥ 3 chars) so it lands in `ambiguous_spans` instead.
    r"出错[^\n。;]*?(?=[A-Za-z][A-Za-z0-9_-]{2,}|$)|"
    r"异常[^\n。;]*?)",
    flags=re.UNICODE,
)

# numeric_range: 1-10 / 第3行 / :42 / lines 10-20 / L100-L120
_RE_NUMERIC = re.compile(
    r"(?:第\s*([0-9]{1,4})\s*(?:行|段|个|章|节|层|页))|"
    r"([Ll]:?\s*\d+(?:\s*[-~]\s*[Ll]?\s*\d+)?)|"
    r"(:\d{1,5}(?::\d{1,5})?)|"
    r"(\b\d{1,5}\s*[-~]\s*\d{1,5}\b)|"
    r"(\b\d+\s*次\b)",
    flags=re.UNICODE,
)

# path: absolute, home-relative, ./relative, ../up. Slightly broader
# than file_path (accepts dirs without an extension).
_RE_PATH = re.compile(
    r"(?:^|[\s(])(?:"
    r"/[\w./-]+|"           # /abs/path
    r"~/?[\w./-]*|"          # ~/foo or ~/  (home-relative)
    r"\./[\w./-]+|"          # ./rel
    r"\.\./[\w./-]+"          # ../up
    r")(?:[\s),;：。]|$)",
    flags=re.UNICODE,
)

# identifier: function/method calls, ClassNames, ENV_VARS.
# function/method: foo() / obj.method()
# ClassName: Capitalised word with optional digits
# ENV_VAR: ALL_CAPS_WITH_UNDERSCORES
_RE_IDENT = re.compile(
    r"(?P<func>(?:[A-Za-z_][\w]*\.)*[A-Za-z_][\w]*\s*\(\s*\))|"
    r"(?P<class>\b[A-Z][A-Za-z0-9_]{1,40}\b)|"
    r"(?P<env>\b[A-Z][A-Z0-9_]{2,40}\b)",
    flags=re.UNICODE,
)

# lang_hint: programming language / locale signal.
_LANG_TOKENS = {
    "python": "python", "py": "python",
    "javascript": "javascript", "js": "javascript", "node": "javascript",
    "typescript": "typescript", "ts": "typescript",
    "go": "go", "golang": "go",
    "rust": "rust", "rs": "rust",
    "java": "java", "kotlin": "kotlin", "kt": "kotlin",
    "c++": "cpp", "cpp": "cpp", "cc": "cpp",
    "c#": "csharp", "csharp": "csharp", "cs": "csharp",
    "ruby": "ruby", "rb": "ruby",
    "php": "php",
    "shell": "shell", "bash": "shell", "sh": "shell", "zsh": "shell",
    "sql": "sql",
    "html": "html", "css": "css", "scss": "scss",
    "中文": "zh", "汉语": "zh", "英文": "en", "英语": "en", "日语": "ja", "日文": "ja",
}
_RE_LANG = re.compile(
    r"(?:用|in|use|using|写|改|转)\s+([A-Za-z+#]+)|"
    r"(中文回答|英文回答|中文回复|英文回复|用中文|用英文)",
    flags=re.IGNORECASE | re.UNICODE,
)


def _dedupe_spans(slots: List[Slot]) -> List[Slot]:
    """Drop slots whose span exactly duplicates an earlier slot's span.

    Keeps the first occurrence so determinism is preserved across runs.
    """
    seen: set = set()
    out: List[Slot] = []
    for s in slots:
        key = (s.get("span"), s.get("value"))
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out


def _overlaps(span_a: Span, span_b: Span) -> bool:
    a0, a1 = span_a
    b0, b1 = span_b
    return not (a1 <= b0 or b1 <= a0)


def _filter_overlapping(slots_by_cat: Dict[str, List[Slot]]) -> Dict[str, List[Slot]]:
    """Remove lower-priority slots whose span overlaps a higher-priority one.

    Priority (high → low):
        file_path > path > scope_modifier > command_verb > identifier >
        quoted_string > error_marker > numeric_range > lang_hint
    Within the same category, first-wins (insertion order).
    """
    priority = [
        # error_marker FIRST so stack-trace / Exception strings beat
        # identifier matches like bare "Traceback" / "File" / "Error".
        "error_marker",
        "file_path", "path", "scope_modifier", "command_verb",
        "identifier", "quoted_string", "numeric_range", "lang_hint",
    ]
    taken: List[Span] = []
    for cat in priority:
        kept: List[Slot] = []
        for s in slots_by_cat.get(cat, []):
            sp = s.get("span")
            if not isinstance(sp, tuple) or len(sp) != 2:
                kept.append(s)
                continue
            if any(_overlaps(sp, t) for t in taken):
                continue
            kept.append(s)
            taken.append(sp)
        slots_by_cat[cat] = kept
    return slots_by_cat


def _match_all(pattern: re.Pattern, text: str) -> List[Slot]:
    out: List[Slot] = []
    for m in pattern.finditer(text):
        # Try named groups first; fall back to group(0).
        groups = [(k, v) for k, v in m.groupdict().items() if v]
        if groups:
            for _k, v in groups:
                v = v.strip()
                if v:
                    out.append({"value": v, "span": (m.start(), m.end())})
                    break
        else:
            # Numeric/quoted patterns: take the first non-empty group.
            for g in m.groups():
                if g is not None and str(g).strip():
                    out.append({"value": str(g).strip(), "span": (m.start(), m.end())})
                    break
            else:
                v = m.group(0).strip()
                if v:
                    out.append({"value": v, "span": (m.start(), m.end())})
    return out


def _match_command_verb(text: str) -> List[Slot]:
    """Match command verbs only at the very start of the message (leading verb).

    Mid-sentence "we need to fix this" is ignored on purpose — mid-sentence
    "fix" is content, not a directive. Only the *leading* verb (after
    optional greeting) is a slot.
    """
    out: List[Slot] = []
    stripped = text.lstrip()
    leading_ws = len(text) - len(stripped)
    if not stripped:
        return out
    m = _CV_PATTERN.match(stripped)
    if not m:
        return out
    verb = m.group("verb")
    # The regex consumed one whitespace char before the verb.
    # Adjust the span back to include the verb's leading char.
    start = m.start("verb") + leading_ws
    end = m.end("verb") + leading_ws
    if 0 <= start < end <= len(text):
        out.append({"value": verb, "span": (start, end)})
    return out


def _match_lang(text: str) -> List[Slot]:
    """Match language hints. Two-pass: regex + dictionary lookup."""
    out: List[Slot] = []
    for m in _RE_LANG.finditer(text):
        # Take the FIRST non-empty group OR the whole match.
        groups = m.groups()
        cand = next((g for g in groups if g and g.strip()), None)
        if not cand:
            cand = m.group(0)
        # Try to normalise through the LANG_TOKENS dict; fall back to raw.
        key = cand.strip().lower()
        # Strip "用" prefix (用中文 → 中文, 用英文 → 英文) before lookup.
        if key.startswith("用"):
            key = key[1:]
        norm = _LANG_TOKENS.get(key, key)
        out.append({"value": norm, "span": (m.start(), m.end())})
    return out


def extract_slots(message: str) -> Dict[str, Any]:
    """Extract structured slots from a user message.

    Returns:
        {
            "file_path":        [{value, span}, ...],
            "scope_modifier":   [{value, span}, ...],
            "command_verb":     [{value, span}, ...],
            "quoted_string":    [{value, span}, ...],
            "error_marker":     [{value, span}, ...],
            "numeric_range":    [{value, span}, ...],
            "path":             [{value, span}, ...],
            "identifier":       [{value, span}, ...],
            "lang_hint":        [{value, span}, ...],
            "message":          str,             # echo for callers
            "span_count":       int,             # total slots after dedup
            "elapsed_ms":       float,           # processing time
        }

    Pure function. Safe to call inside the hot path.
    """
    import time as _t
    t0 = _t.monotonic()
    text = message or ""
    by_cat: SlotMap = {}
    by_cat["file_path"]      = _dedupe_spans(_match_all(_RE_FILE_PATH, text))
    by_cat["path"]           = _dedupe_spans(_match_all(_RE_PATH, text))
    by_cat["scope_modifier"] = _dedupe_spans(_match_all(_RE_SCOPE, text))
    by_cat["command_verb"]   = _dedupe_spans(_match_command_verb(text))
    by_cat["quoted_string"]  = _dedupe_spans(_match_all(_RE_QUOTED, text))
    by_cat["error_marker"]   = _dedupe_spans(_match_all(_RE_ERROR, text))
    by_cat["numeric_range"]  = _dedupe_spans(_match_all(_RE_NUMERIC, text))
    by_cat["identifier"]     = _dedupe_spans(_match_all(_RE_IDENT, text))
    by_cat["lang_hint"]      = _dedupe_spans(_match_lang(text))

    by_cat = _filter_overlapping(by_cat)

    total = sum(len(v) for v in by_cat.values())
    out: Dict[str, Any] = dict(by_cat)
    out["message"] = text
    out["span_count"] = total
    out["elapsed_ms"] = round((_t.monotonic() - t0) * 1000.0, 3)
    return out


def find_ambiguous_spans(message: str, slots: Dict[str, Any]) -> List[Tuple[int, int, str]]:
    """G3 helper: surface character runs that are NOT covered by any slot
    and are not whitespace/punctuation. These are G4's input — the
    "where should we ask for clarification?" candidates.

    Returns a list of (start, end, hint) tuples. `hint` is a short
    explanation like "unparsed:全休" or "unparsed:foo".
    """
    text = message or ""
    covered: List[Span] = []
    for cat in ("file_path", "path", "scope_modifier", "command_verb",
                "quoted_string", "error_marker", "numeric_range",
                "identifier", "lang_hint"):
        for s in slots.get(cat, []):
            sp = s.get("span")
            if isinstance(sp, tuple) and len(sp) == 2:
                covered.append(sp)
    covered.sort()
    # Merge overlaps to avoid double-counting.
    merged: List[Span] = []
    for sp in covered:
        if merged and sp[0] <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], sp[1]))
        else:
            merged.append(sp)
    uncovered: List[Tuple[int, int, str]] = []
    cur = 0
    for a, b in merged:
        if cur < a:
            chunk = text[cur:a]
            stripped = chunk.strip()
            if stripped and not stripped.isspace():
                # Trim to first/last non-space char.
                lead = len(chunk) - len(chunk.lstrip())
                trail = len(chunk) - len(chunk.rstrip())
                uncovered.append((cur + lead, a - (trail if (a - cur) > trail else 0), f"unparsed:{stripped[:32]}"))
        cur = max(cur, b)
    if cur < len(text):
        tail = text[cur:].strip()
        if tail and not tail.isspace():
            lead = len(text) - len(text.lstrip())
            uncovered.append((cur + (len(text[cur:]) - len(text[cur:].lstrip())),
                              len(text),
                              f"unparsed:{tail[:32]}"))
    return uncovered


def attach_ambiguity(slots: Dict[str, Any]) -> Dict[str, Any]:
    """Convenience: take a slots dict, return it augmented with
    `ambiguous_spans` derived from find_ambiguous_spans().

    G4 will consume `ambiguous_spans` to decide whether the message is
    ambiguous enough to trigger a clarification prompt.
    """
    msg = slots.get("message") or ""
    ambig = find_ambiguous_spans(msg, slots)
    out = dict(slots)
    out["ambiguous_spans"] = [{"span": (a, b), "hint": h} for (a, b, h) in ambig]
    out["ambiguity_count"] = len(ambig)
    return out


__all__ = [
    "extract_slots",
    "find_ambiguous_spans",
    "attach_ambiguity",
    "SlotMap",
    "Slot",
    "Span",
]
