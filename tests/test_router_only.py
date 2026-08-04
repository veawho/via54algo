#!/usr/bin/env python3
"""Test routing decisions only (no Pi execution)"""
import sys
import re
import os
import json
from enum import Enum
from dataclasses import dataclass, asdict


class Intent(Enum):
    CODE_REVIEW = "code_review"
    BULK_LINT = "bulk_lint"
    DOC_TRANSLATE = "doc_translate"
    MULTI_FILE_EDIT = "multi_file_edit"
    GIT_OPERATION = "git_operation"
    TEST_RUN = "test_run"
    GENERIC_CHAT = "generic_chat"
    IMAGE_GEN = "image_gen"
    WEB_FETCH = "web_fetch"
    CRON_REPORT = "cron_report"


@dataclass
class RoutingDecision:
    intent: Intent
    confidence: float
    pipeline: str
    n_workers: int
    model: str
    timeout_sec: int
    reasoning: str


def classify_intent(message: str, context):
    msg = message.lower().strip()
    file_refs = re.findall(r'\b([\w/]+\.(?:py|js|ts|go|rs|java|cpp|c|h|md))\b', msg)
    if file_refs and any(kw in msg for kw in ["review", "审查", "audit", "security"]):
        return RoutingDecision(Intent.CODE_REVIEW, 0.95, "code_review_fanout", min(len(file_refs), 8), "MiniMax-M3", 300, f"{len(file_refs)} files")
    if re.search(r"\b(lint|format)\b", msg) and re.search(r"\b(all|every)\b", msg):
        return RoutingDecision(Intent.BULK_LINT, 0.90, "bulk_lint_fanout", 8, "MiniMax-M3", 180, "Bulk lint")
    if any(kw in msg for kw in ["translate", "翻译"]):
        return RoutingDecision(Intent.DOC_TRANSLATE, 0.85, "doc_translate_fanout", 4, "MiniMax-M3", 240, "Translate")
    if any(kw in msg for kw in ["rename", "refactor", "改"]) and file_refs:
        return RoutingDecision(Intent.MULTI_FILE_EDIT, 0.88, "multi_file_edit", min(len(file_refs), 4), "MiniMax-M3", 240, f"Refactor {len(file_refs)}")
    if any(kw in msg for kw in ["git", "commit", "push", "branch", "merge"]):
        return RoutingDecision(Intent.GIT_OPERATION, 0.85, "git_op", 1, "MiniMax-M3", 60, "Git")
    if any(kw in msg for kw in ["test", "pytest", "npm test"]):
        return RoutingDecision(Intent.TEST_RUN, 0.92, "test_run", 1, "MiniMax-M3", 180, "Test")
    if any(kw in msg for kw in ["draw", "画", "generate image"]):
        return RoutingDecision(Intent.IMAGE_GEN, 0.85, "image_gen", 1, "MiniMax-M3", 120, "Image gen")
    if re.search(r"https?://\S+", msg) or "fetch" in msg:
        return RoutingDecision(Intent.WEB_FETCH, 0.80, "web_fetch", 1, "MiniMax-M3", 60, "URL")
    if context.get("trigger") == "cron":
        return RoutingDecision(Intent.CRON_REPORT, 0.99, "cron_report", 1, "MiniMax-M3", 60, "Cron")
    return RoutingDecision(Intent.GENERIC_CHAT, 0.5, "hermes_main", 1, "MiniMax-M3", 300, "Fallback")


test_messages = [
    "review src/auth.py and src/api.py for security issues",
    "lint all Python files",
    "translate README.md to chinese",
    "rename foo to bar in src/x.py and src/y.py",
    "git commit and push",
    "run npm test",
    "draw a cat wearing sunglasses",
    "fetch https://example.com",
    "what is the weather today",
    "review all files in src/ for security",
    "lint every Python file and format them",
    "帮我审查 auth.py 的安全问题",
    "把所有 markdown 翻译成英文",
    "git push origin main",
    "今天的天气怎么样",
]

print(f"{'Message':<60} {'Intent':<20} {'Conf':<6} {'Pipeline':<25} {'Workers'}")
print("-" * 130)
for msg in test_messages:
    d = classify_intent(msg, {"trigger": None})
    print(f"{msg[:58]:<60} {d.intent.value:<20} {d.confidence:<6.2f} {d.pipeline:<25} {d.n_workers}")