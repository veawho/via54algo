#!/usr/bin/env python3
"""Redis cache layer for Pi worker outputs.

Caches deterministic pipeline results (research, static analysis) keyed by:
  - prompt hash
  - model name
  - cwd git SHA (if in git repo)

Write operations (multi-file edit, code_review for live code) are NOT cached by default
because their results may go stale as files change.
"""
import os
import sys
import json
import hashlib
import subprocess
import logging
from pathlib import Path
from typing import Optional


logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger("cache")


REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
REDIS_PREFIX = "pi-cache:"


# === Redis client (lazy init) ===

_redis = None


def get_redis():
    """Lazy-init Redis client. Returns None if not available."""
    global _redis
    if _redis is None:
        try:
            import redis
            _redis = redis.from_url(REDIS_URL, decode_responses=True)
            _redis.ping()
            log.info(f"Connected to Redis at {REDIS_URL}")
        except Exception as e:
            log.warning(f"Redis unavailable: {e}")
            _redis = False  # Mark as failed
    return _redis if _redis else None


# === Cache key generation ===

def git_sha(cwd: str) -> str:
    """Get current git SHA, or 'no-git' if not in a git repo."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, cwd=cwd, timeout=5
        )
        if out.returncode == 0:
            return out.stdout.strip()[:12]  # short SHA
    except Exception:
        pass
    return "no-git"


def cache_key(prompt: str, model: str, cwd: str, cache_git_sha: bool = True) -> str:
    """Generate cache key for a Pi call."""
    parts = [prompt, model]
    if cache_git_sha:
        parts.append(git_sha(cwd))
    blob = "\x1f".join(parts).encode()
    h = hashlib.sha256(blob).hexdigest()[:24]
    return f"{REDIS_PREFIX}{h}"


# === Cache operations ===

def get(key: str) -> Optional[dict]:
    """Get cached result. Returns parsed dict or None."""
    r = get_redis()
    if not r:
        return None
    try:
        val = r.get(key)
        if val:
            log.debug(f"Cache hit: {key}")
            return json.loads(val)
        return None
    except Exception as e:
        log.warning(f"Cache get error: {e}")
        return None


def set_(key: str, value: dict, ttl_seconds: int = 3600):
    """Set cached result with TTL."""
    r = get_redis()
    if not r:
        return
    try:
        r.setex(key, ttl_seconds, json.dumps(value))
        log.debug(f"Cache set: {key} (TTL={ttl_seconds}s)")
    except Exception as e:
        log.warning(f"Cache set error: {e}")


def invalidate(key: str):
    """Invalidate a specific cache entry."""
    r = get_redis()
    if not r:
        return
    try:
        r.delete(key)
        log.info(f"Cache invalidated: {key}")
    except Exception as e:
        log.warning(f"Cache delete error: {e}")


# === Cache wrapper for Pi calls ===

def cached_pi_rpc(
    prompt: str,
    cwd: str = "/root",
    model: str = "MiniMax-M3",
    provider: str = "minimax-cn",
    timeout: int = 120,
    idle_timeout_sec: int = None,  # type: ignore[assignment]
    cache_git_sha: bool = True,
    cache_ttl: int = 3600,
    cache_enabled: bool = True,
):
    """Pi RPC with cache. Returns (result, was_cached) tuple.

    Uses cache_git_sha=True for read-only/research ops (lints, analysis).
    Uses cache_git_sha=False for write ops (edits) — they go stale.
    """
    # Lazy import to avoid circular dependency
    from pi_pool import run_pi_rpc

    key = None
    if cache_enabled:
        key = cache_key(prompt, model, cwd, cache_git_sha)
        cached = get(key)
        if cached:
            log.info(f"Cache HIT for {key[:40]}...")
            return cached["result"], True

    # Cache miss or disabled: call Pi
    result = run_pi_rpc(
        prompt, cwd=cwd, model=model, provider=provider,
        timeout=timeout, idle_timeout_sec=idle_timeout_sec,
    )

    # Store in cache
    if cache_enabled and key and not result.error:
        set_(key, {
            "result": {
                "text": result.text,
                "events_count": result.events_count,
                "elapsed": result.elapsed,
                "model": result.model,
            },
            "prompt": prompt[:200],
            "model": model,
            "cwd": cwd,
            "cached_at": time.time(),
        }, ttl_seconds=cache_ttl)

    return result, False


# === Stats ===

def cache_stats() -> dict:
    """Get cache statistics."""
    r = get_redis()
    if not r:
        return {"status": "unavailable"}
    keys = list(r.scan_iter(match=f"{REDIS_PREFIX}*"))
    total_size = sum(r.memory_usage(k) for k in keys[:100])  # sample first 100
    return {
        "status": "ok",
        "keys": len(keys),
        "estimated_size_kb": total_size // 1024 if keys else 0,
    }


import time


if __name__ == "__main__":
    # Quick test
    print("Cache stats:", cache_stats())

    # Test cache get/set
    test_key = cache_key("test prompt", "MiniMax-M3", "/root", False)
    print(f"Test key: {test_key}")
    set_(test_key, {"hello": "world"})
    print(f"Get: {get(test_key)}")
    invalidate(test_key)
    print(f"After invalidate: {get(test_key)}")