#!/usr/bin/env python3
"""plugin_hooks — lightweight pluggable hook system (OpenClaw Plugin-SDK simplified).

Why this exists (vs OpenClaw Plugin-SDK 22 exports):
    - OpenClaw's TypeScript Plugin-SDK is a full plugin runtime with
      lifecycle hooks, sandbox isolation, capability tokens, hot-reload,
      and dependency injection. It is built for a multi-plugin marketplace.
    - We are a single Python bot. We don't need sandboxing, hot-reload,
      or capability tokens. We DO need three concrete extension points:
        before_send  — transform outgoing messages
        after_receive — transform / log incoming messages
        on_error     — handle adapter / pipeline errors
    - These three hooks cover 90% of real extension use cases (logging,
      rate limiting, message rewriting, error notification, metrics).

Design constraints:
    - Hooks are registered AFTER adapter construction (lazy), so callers
      can wire them in their own startup code.
    - Hooks are best-effort: one failing hook does NOT prevent other
      hooks from running, and does NOT fail the adapter call. The hook
      contract is "fire and log"; callers wrap their own try/except if
      they need to block.
    - No new thread / queue / event-loop. Hooks run synchronously in the
      adapter's call site. This is fine because all our adapters are
      async-IO-bound (network) and a few ms of hook code is negligible.
    - Hooks are STACKABLE — multiple hooks per event run in registration
      order. Each hook receives the output of the previous one (chain).

Surface:
    enum HookEvent                     — BEFORE_SEND, AFTER_RECEIVE, ON_ERROR
    class HookRegistry                 — list of (priority, callable) per event
        register(event, fn, priority=100)
        fire(event, *args, **kwargs) -> last non-None return value

    ChannelAdapter.add_hook(event, fn) — convenience wrapper
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("plugin-hooks")


# ---------------------------------------------------------------------------
# HookEvent — the 3 events we expose
# ---------------------------------------------------------------------------

class HookEvent(str, Enum):
    """Three extension points modeled on OpenClaw's plugin lifecycle."""
    BEFORE_SEND = "before_send"      # text -> text  (outgoing transform)
    AFTER_RECEIVE = "after_receive"  # msg -> msg    (incoming log / transform)
    ON_ERROR = "on_error"            # (error, context) -> None  (error sink)


# ---------------------------------------------------------------------------
# HookHandle — for unregister
# ---------------------------------------------------------------------------

@dataclass
class _HookEntry:
    fn: Callable
    priority: int = 100
    label: str = ""
    call_count: int = 0
    error_count: int = 0
    last_error: Optional[str] = None


# ---------------------------------------------------------------------------
# HookRegistry
# ---------------------------------------------------------------------------

class HookRegistry:
    """Per-adapter (or global) hook chain.

    Hooks are ordered by priority (lower runs first; default 100). Within
    the same priority, registration order is preserved (FIFO).

    `fire()` invokes each hook in priority order, threading the return
    value through. Hooks that return None pass through the previous value.
    A hook that raises an exception is logged and skipped — the chain
    continues with the next hook.
    """

    def __init__(self, name: str = "global"):
        self.name = name
        self._entries: Dict[HookEvent, List[_HookEntry]] = {e: [] for e in HookEvent}

    def register(
        self,
        event: HookEvent,
        fn: Callable,
        priority: int = 100,
        label: str = "",
    ) -> "_HookHandle":
        """Register a hook. Returns a handle for unregister()."""
        if not callable(fn):
            raise TypeError(f"hook fn must be callable, got {type(fn)}")
        entry = _HookEntry(fn=fn, priority=priority, label=label or getattr(fn, "__name__", "hook"))
        self._entries[event].append(entry)
        # re-sort by priority
        self._entries[event].sort(key=lambda e: (e.priority, 0))
        log.debug("hook registered: registry=%s event=%s fn=%s priority=%d",
                  self.name, event.value, entry.label, priority)
        return _HookHandle(registry=self, event=event, entry=entry)

    def unregister(self, handle: "_HookHandle") -> bool:
        """Remove a previously-registered hook."""
        try:
            self._entries[handle.event].remove(handle.entry)
            return True
        except (KeyError, ValueError):
            return False

    def fire(self, event: HookEvent, *args: Any, **kwargs: Any) -> Any:
        """Invoke all hooks for `event`, threading the return value.

        The first hook receives the original args/kwargs. Each subsequent
        hook receives (previous_return_value, *args, **kwargs). A hook
        returning None passes through the previous value (so transforms
        that don't apply can be no-ops).

        Returns the last non-None value, or the first value if no hook
        modified it.
        """
        entries = self._entries.get(event, [])
        if not entries:
            return args[0] if args else None
        value: Any = args[0] if args else None
        for entry in entries:
            t0 = time.monotonic()
            try:
                # Subsequent hooks receive (current_value, *args[1:], **kwargs)
                ret = entry.fn(value, *args[1:], **kwargs)
                entry.call_count += 1
                if ret is not None:
                    value = ret
            except Exception as e:
                entry.call_count += 1
                entry.error_count += 1
                entry.last_error = f"{type(e).__name__}: {e}"
                log.warning("hook %s failed (skipped): %s | registry=%s event=%s",
                            entry.label, e, self.name, event.value)
                continue
            finally:
                elapsed = time.monotonic() - t0
                if elapsed > 0.5:
                    log.warning("hook %s slow: %.3fs registry=%s event=%s",
                                entry.label, elapsed, self.name, event.value)
        return value

    def stats(self) -> Dict[str, Any]:
        """Diagnostic snapshot for /debug or dashboard."""
        out: Dict[str, Any] = {"registry": self.name, "events": {}}
        for event, entries in self._entries.items():
            out["events"][event.value] = [
                {
                    "label": e.label,
                    "priority": e.priority,
                    "calls": e.call_count,
                    "errors": e.error_count,
                    "last_error": e.last_error,
                }
                for e in entries
            ]
        return out


# ---------------------------------------------------------------------------
# HookHandle — token returned by register()
# ---------------------------------------------------------------------------

@dataclass
class _HookHandle:
    registry: HookRegistry
    event: HookEvent
    entry: _HookEntry

    def remove(self) -> bool:
        """Unregister this hook. Idempotent."""
        return self.registry.unregister(self)


# ---------------------------------------------------------------------------
# Global registry (auto-attached to all ChannelAdapter instances)
# ---------------------------------------------------------------------------

GLOBAL_HOOKS = HookRegistry(name="global")


# ---------------------------------------------------------------------------
# Pre-built hooks — small examples for callers to copy/extend
# ---------------------------------------------------------------------------

def make_length_limit_hook(max_chars: int = 4000) -> Callable:
    """BEFORE_SEND hook: truncate overlong messages.

    Useful for adapters that have hard message-length limits (Telegram =
    4096 chars, Discord = 2000, Feishu = 4000).
    """
    def _hook(text: str, *args, **kwargs) -> Optional[str]:
        if isinstance(text, str) and len(text) > max_chars:
            return text[: max_chars - 50] + "\n\n[…truncated; full text sent as file]"
        return None  # pass through
    _hook.__name__ = f"length_limit_{max_chars}"
    return _hook


def make_logger_hook(logger_name: str = "hook-log") -> Callable:
    """AFTER_RECEIVE hook: log incoming message shape (length, first 100 chars).

    Useful for traffic auditing during initial deployment.
    """
    hook_log = logging.getLogger(logger_name)

    def _hook(msg, *args, **kwargs):
        if isinstance(msg, str):
            hook_log.info("recv: len=%d preview=%r", len(msg), msg[:100])
        elif isinstance(msg, dict):
            hook_log.info("recv: keys=%s preview=%r",
                          list(msg.keys()),
                          str(msg)[:100])
        return None  # pass through
    _hook.__name__ = f"logger_{logger_name}"
    return _hook


def make_error_notifier_hook(notify_fn: Callable[[str], None]) -> Callable:
    """ON_ERROR hook: forward error strings to a notifier (e.g. send to admin).

    `notify_fn` should be a callable that takes a single string.
    """
    def _hook(error, *args, **kwargs):
        try:
            notify_fn(str(error))
        except Exception:
            pass
        return None
    _hook.__name__ = f"error_notifier_{getattr(notify_fn, '__name__', 'fn')}"
    return _hook


__all__ = [
    "HookEvent",
    "HookRegistry",
    "GLOBAL_HOOKS",
    "make_length_limit_hook",
    "make_logger_hook",
    "make_error_notifier_hook",
]