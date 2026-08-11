#!/usr/bin/env python3
"""Zhipu BigModel — 通用 chat (OpenAI-compatible REST).

Endpoint: POST https://open.bigmodel.cn/api/paas/v4/chat/completions
Auth:     Authorization: Bearer $ZHIPU_API_KEY
SDK:      zai-sdk (新) / zhipuai (旧). 本模块用纯 urllib, 避免 venv 依赖.

支持模型:
  - glm-5.2        (最新主推)
  - glm-4.7
  - glm-4-plus
  - glm-4-flash    (Batch API 免费)

注意: 不是 all-call worker — 本模块是 reference adapter, 不在 hot path.
Hot path 仍走 algorithm_router → hermes_fallback → minimax-cn.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

# === Config (env-overridable) ===
BASE_URL = os.environ.get("ZHIPU_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
API_KEY = os.environ.get("ZHIPU_API_KEY", "")
DEFAULT_MODEL = os.environ.get("ZHIPU_CHAT_MODEL", "glm-5.2")
TIMEOUT_SEC = int(os.environ.get("ZHIPU_TIMEOUT_SEC", "60"))

# === Exposed chat models (mirror config/llm_providers.yaml#zhipu.models) ===
CHAT_MODELS = ("glm-5.2", "glm-4.7", "glm-4-plus", "glm-4-flash")


class ZhipuChatError(Exception):
    pass


class ZhipuAuthError(ZhipuChatError):
    """401 / 402 — key invalid / out of credit. Worker should NOT retry."""
    pass


class ZhipuTransientError(ZhipuChatError):
    """429 / 5xx / network. Worker may retry / fallback."""
    pass


def is_configured() -> bool:
    """True iff ZHIPU_API_KEY is set (non-empty after strip)."""
    return bool(API_KEY.strip())


def health_probe(model: str = DEFAULT_MODEL) -> Dict[str, Any]:
    """Cheap env-only probe; does NOT call API. For CLI `health` subcommand."""
    return {
        "provider": "zhipu",
        "model": model,
        "base_url": BASE_URL,
        "api_key_set": is_configured(),
        "valid_chat_model": model in CHAT_MODELS,
    }


def chat(
    messages: List[Dict[str, str]],
    model: str = DEFAULT_MODEL,
    *,
    temperature: float = 0.7,
    max_tokens: Optional[int] = None,
    timeout_sec: int = TIMEOUT_SEC,
    extra_body: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """OpenAI-compatible chat completion.

    messages: list of {"role": ..., "content": ...} (system/user/assistant/tool)
    model:    one of CHAT_MODELS
    extra_body: passed-through kwargs (e.g. {"tools": [...]}, {"response_format": ...})

    Returns: parsed JSON response from API.
    Raises:
        ZhipuAuthError           — 401 / 402
        ZhipuTransientError      — 429 / 5xx / network
        ZhipuChatError           — anything else
    """
    if not is_configured():
        raise ZhipuAuthError("ZHIPU_API_KEY not set; provider not configured")
    if model not in CHAT_MODELS:
        raise ZhipuChatError(f"model {model!r} not in CHAT_MODELS={CHAT_MODELS}")

    body: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    if extra_body:
        body.update(extra_body)

    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url=f"{BASE_URL.rstrip('/')}/chat/completions",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {API_KEY}",
        },
    )
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.getcode() or 200
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        status = e.code
    except urllib.error.URLError as e:
        raise ZhipuTransientError(f"network error: {e}") from e
    elapsed = time.time() - t0

    if status in (401, 402):
        raise ZhipuAuthError(f"HTTP {status}: {raw[:200]}")
    if status == 429 or 500 <= status < 600:
        raise ZhipuTransientError(f"HTTP {status}: {raw[:200]}")
    if status >= 400:
        raise ZhipuChatError(f"HTTP {status}: {raw[:200]}")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ZhipuChatError(f"bad JSON: {e}; raw={raw[:200]}") from e

    # Attach timing for downstream observability
    data.setdefault("_via54algo_meta", {})["elapsed_sec"] = round(elapsed, 3)
    return data


def chat_simple(prompt: str, model: str = DEFAULT_MODEL, **kwargs) -> str:
    """Convenience: single-turn user → assistant text content."""
    out = chat(
        messages=[{"role": "user", "content": prompt}],
        model=model,
        **kwargs,
    )
    choices = out.get("choices") or []
    if not choices:
        raise ZhipuChatError(f"empty choices: {out}")
    return choices[0].get("message", {}).get("content", "")


if __name__ == "__main__":
    # CLI smoke: `python3 zhipu_chat.py health` or `python3 zhipu_chat.py chat "<prompt>"`
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["health", "chat"])
    p.add_argument("arg", nargs="*")
    p.add_argument("--model", default=DEFAULT_MODEL)
    args = p.parse_args()
    if args.cmd == "health":
        print(json.dumps(health_probe(args.model), indent=2, ensure_ascii=False))
    elif args.cmd == "chat":
        prompt = " ".join(args.arg) or "你好, 请用 30 字内介绍 GLM-5.2"
        if not is_configured():
            print(json.dumps({"error": "ZHIPU_API_KEY not set"}, ensure_ascii=False))
            raise SystemExit(1)
        print(chat_simple(prompt, model=args.model))
