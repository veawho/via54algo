#!/usr/bin/env python3
"""Shared utility for sending long text replies as markdown documents.

All channel adapters (Telegram, Discord, Feishu, ...) should use this helper
to keep the "long text → .md file → send as document" behavior consistent.

Rationale (2026-08-02 user requirement):
    长文本回复需要生成为md文档，并将文档通过文件发送的方式发送到当前会话。
"""
from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Callable, Optional, Tuple

log = logging.getLogger("algo-long-reply")

# === Threshold: results exceeding this char count are sent as .md files ===
LONG_TEXT_THRESHOLD = 4000

# === Where to stash .md files for upload ===
REPLY_DIR = Path("/tmp/algorithm-replies")
REPLY_DIR.mkdir(parents=True, exist_ok=True)


def _safe_filename(text: str) -> str:
    """Build a filesystem-safe basename from a snippet of the reply text."""
    # Take first non-empty line, fallback to first 40 chars
    first_line = ""
    for line in text.splitlines():
        s = line.strip().lstrip("#").strip()
        if s:
            first_line = s
            break
    if not first_line:
        first_line = text[:40]
    # Keep ASCII word-chars + CJK; drop everything else
    base = re.sub(r"[^\w\u4e00-\u9fff\-]+", "_", first_line, flags=re.UNICODE).strip("_")
    return (base[:40] or "reply")


def save_reply_md(text: str, user_id: str = "unknown") -> Tuple[Path, str]:
    """Write ``text`` to a timestamped .md file under REPLY_DIR.

    Returns (path, filename) where filename is just the basename.
    Caller is responsible for uploading and (optionally) cleanup.
    """
    ts = time.strftime("%Y%m%d_%H%M%S")
    safe_uid = re.sub(r"\D", "", str(user_id))[-6:] or "000000"
    base = _safe_filename(text)
    fname = f"reply_{ts}_u{safe_uid}_{base}.md"
    fpath = REPLY_DIR / fname
    # Avoid collision
    n = 1
    while fpath.exists():
        fname = f"reply_{ts}_u{safe_uid}_{base}_{n}.md"
        fpath = REPLY_DIR / fname
        n += 1
    fpath.write_text(text, encoding="utf-8")
    return fpath, fname


def should_send_as_file(text: str, threshold: int = LONG_TEXT_THRESHOLD) -> bool:
    """True if the reply is long enough to warrant sending as a file."""
    return len(text) > threshold


def build_caption(fname: str, elapsed: float, char_count: int, threshold: int = LONG_TEXT_THRESHOLD) -> str:
    """Build a short caption shown alongside the document."""
    return (
        f"📄 {fname}  ({elapsed:.1f}s · {char_count} chars > {threshold} → file)"
    )
