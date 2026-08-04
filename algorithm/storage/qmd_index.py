#!/usr/bin/env python3
"""qmd_index — QMD-style frontmatter + tag indexer (OpenClaw memory-host-sdk simplified).

Why this exists (vs OpenClaw memory-host-sdk QMD parser):
    - OpenClaw's QMD is a TypeScript parser for Markdown files with YAML
      frontmatter. It produces structured "memory cards" with tags, refs,
      and cross-links, indexed in a separate QMD store.
    - We already have SQLite + FTS5 as our memory engine. We don't need
      a separate QMD store; we need a lightweight way to EXTRACT tags and
      frontmatter from observation text so they can be indexed as
      additional FTS5 columns.
    - This module is purely additive — it parses and enriches, but does
      NOT touch the SQLite schema. Callers feed enriched metadata into
      existing FTS5 indexing paths.

Design constraints:
    - No new dependencies. We parse YAML with a tiny inline reader (good
      enough for the simple `key: value` frontmatter style). For complex
      YAML (lists, nested dicts), we fall back to returning the raw text.
    - Best-effort: malformed frontmatter is treated as plain text. The
      caller gets the body back, just with empty metadata.
    - Feature flag: QMD_INDEX_ENABLED=1 (default 0). Off by default so
      existing bots don't change behavior; opt in for new deployments.

QMD format (what we parse):
    ---
    title: My Memory
    tags: [python, sqlite, fts5]
    created: 2026-08-02
    ---
    Body of the memory. #inline-tag #another-tag

    The body can have #hashtag-style tags inline, one per occurrence.
    We deduplicate and return the union.

Surface:
    parse_frontmatter(text) -> (meta: dict, body: str)
    extract_tags(text) -> List[str]                 # from frontmatter + inline
    enrich(text) -> dict                             # {meta, tags, body}
    is_enabled() -> bool                             # QMD_INDEX_ENABLED check
"""
from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Tuple

log = logging.getLogger("qmd-index")


# ---------------------------------------------------------------------------
# Feature flag
# ---------------------------------------------------------------------------

def is_enabled() -> bool:
    """Opt-in via env var. Default OFF to keep existing bots unchanged."""
    return os.environ.get("QMD_INDEX_ENABLED", "0") == "1"


# ---------------------------------------------------------------------------
# Frontmatter parser (tiny YAML subset, no PyYAML dependency)
# ---------------------------------------------------------------------------

_FRONTMATTER_RE = re.compile(
    r"\A\s*---\s*\n(.*?)\n---\s*\n(.*)",
    re.DOTALL,
)


def _parse_simple_yaml(block: str) -> Dict[str, Any]:
    """Parse a tiny YAML subset: `key: value` per line, with optional [list].

    Supports:
        key: value                  → str
        key: [a, b, c]              → list[str]
        key: 123                    → int
        key: true / false           → bool
        # comment                  → skipped
        blank lines                 → skipped

    Anything more complex (nested dicts, multiline strings, anchors) is
    beyond this parser. We return whatever we could parse; the caller can
    detect missing keys.
    """
    out: Dict[str, Any] = {}
    for raw_line in block.splitlines():
        line = raw_line.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        # list form: [a, b, c]
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            if not inner:
                out[key] = []
            else:
                out[key] = [v.strip().strip("'\"") for v in inner.split(",") if v.strip()]
            continue
        # bool / int / str
        if value.lower() == "true":
            out[key] = True
            continue
        if value.lower() == "false":
            out[key] = False
            continue
        try:
            out[key] = int(value)
            continue
        except ValueError:
            pass
        # strip surrounding quotes
        if (value.startswith('"') and value.endswith('"')) or \
           (value.startswith("'") and value.endswith("'")):
            value = value[1:-1]
        out[key] = value
    return out


def parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """Extract YAML frontmatter and body. Returns ({}, text) on miss.

    A "miss" means: no `---\\n...\\n---` block at the start. In that case
    the entire input is returned as the body and meta is empty. This is
    the safe default — the caller can still index the body normally.
    """
    if not text:
        return {}, ""
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}, text
    yaml_block = m.group(1)
    body = m.group(2)
    try:
        meta = _parse_simple_yaml(yaml_block)
    except Exception as e:
        log.debug("frontmatter parse failed (returning empty meta): %s", e)
        return {}, body
    return meta, body


# ---------------------------------------------------------------------------
# Tag extraction (frontmatter tags + inline #hashtag)
# ---------------------------------------------------------------------------

# Match #tag — letters, digits, dash, underscore, dot, plus (CJK chars too).
# Avoid matching URLs (http://...) by requiring leading non-word boundary.
_INLINE_TAG_RE = re.compile(
    r"(?:^|[\s,;()\[\]{}])#([\w\-\.+]+)",
    re.UNICODE,
)


def extract_inline_tags(text: str) -> List[str]:
    """Extract #hashtag-style tags from inline text. Returns deduped, lowercased.

    Tags are matched at word boundaries (start of line, after whitespace, or
    after punctuation like ( ) [ ] , ;).
    """
    if not text:
        return []
    seen: Dict[str, None] = {}
    for m in _INLINE_TAG_RE.finditer(text):
        tag = m.group(1).strip().lower()
        if tag and len(tag) <= 64:
            seen[tag] = None
    return list(seen.keys())


def extract_tags(text: str) -> List[str]:
    """Union of frontmatter tags + inline #hashtags. Deduped, lowercased.

    Frontmatter tag sources:
        tags: [a, b, c]    — explicit list
        tags: a, b, c      — comma-separated (also accepted)
    If neither form is present, falls back to inline extraction only.
    """
    meta, body = parse_frontmatter(text)
    out: Dict[str, None] = {}

    # frontmatter tags
    fm_tags = meta.get("tags")
    if isinstance(fm_tags, list):
        for t in fm_tags:
            t = str(t).strip().lower()
            if t:
                out[t] = None
    elif isinstance(fm_tags, str):
        for t in fm_tags.split(","):
            t = t.strip().lower()
            if t:
                out[t] = None

    # inline tags from the full text (frontmatter + body)
    for t in extract_inline_tags(text):
        out[t] = None

    return list(out.keys())


# ---------------------------------------------------------------------------
# Enrich — main API
# ---------------------------------------------------------------------------

def enrich(text: str) -> Dict[str, Any]:
    """Parse + enrich a memory text. Returns {meta, tags, body}.

    Args:
        text: raw text (with or without frontmatter)

    Returns:
        {
            "meta":   dict from frontmatter ({} if none),
            "body":   text without frontmatter (or whole text if none),
            "tags":   deduplicated list of frontmatter + inline tags,
            "has_frontmatter": bool,
        }
    """
    meta, body = parse_frontmatter(text)
    tags = extract_tags(text)
    return {
        "meta": meta,
        "body": body,
        "tags": tags,
        "has_frontmatter": bool(meta),
    }


# ---------------------------------------------------------------------------
# FTS5 query helper — turn a tag into a token-restricted query
# ---------------------------------------------------------------------------

def tag_to_fts5_query(tag: str) -> str:
    """Convert a tag to an FTS5 MATCH expression.

    Used by callers who want to find memories tagged with X. The tag is
    quoted so it's treated as a phrase, not a boolean expression.
    """
    tag = (tag or "").strip().lower()
    if not tag:
        return ""
    # escape any embedded double-quote
    safe = tag.replace('"', '""')
    return f'tag:"{safe}"'


__all__ = [
    "is_enabled",
    "parse_frontmatter",
    "extract_tags",
    "extract_inline_tags",
    "enrich",
    "tag_to_fts5_query",
]