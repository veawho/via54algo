#!/usr/bin/env python3
"""plugin_hooks_integration — wire HookRegistry into ChannelAdapter (Phase 3 Task 13).

Why this is a separate module:
    - channel_adapter.py is the Phase 1 abstraction; we don't want to
      modify it now (any change risks regressing the 3 concrete adapters).
    - Instead, this module provides a wrapper `wrap_with_hooks(adapter)`
      that returns a proxy object whose send_text / send_document /
      edit_message methods fire the relevant hooks around the original
      call. Same surface, zero risk to existing code.

Usage:
    from plugin_hooks_integration import wrap_with_hooks
    from channel_adapter import get_channel
    ch = get_channel("telegram")
    if ch:
        hooked = wrap_with_hooks(ch)
        await hooked.send_text("hello")  # fires BEFORE_SEND, then underlying

If no hooks are registered, the wrapper is a transparent pass-through.

Hook chain:
    BEFORE_SEND(text, channel=...) -> text
        Fires before send_text / send_document. Hooks may rewrite the text.
        If any hook returns a non-None value, it replaces the text.
    ON_ERROR(error, context={"op": "send_text", "channel": "telegram"})
        Fires when an adapter call raises. Hooks are best-effort and do
        not prevent the exception from re-raising to the caller.
"""
from __future__ import annotations

import asyncio
import functools
import logging
from typing import Any, Optional

from plugin_hooks import GLOBAL_HOOKS, HookEvent, HookRegistry

log = logging.getLogger("plugin-hooks-integration")


class _HookedAdapter:
    """Proxy around a ChannelAdapter that fires hooks on each call.

    The proxy delegates ALL attribute access to the wrapped adapter
    except send_text / send_document / edit_message, which are wrapped
    with hook firing. on_progress is passed through unchanged (callers
    register the callback before wrapping).
    """

    def __init__(self, adapter, registry: Optional[HookRegistry] = None):
        self._adapter = adapter
        self._hooks = registry or GLOBAL_HOOKS
        self.name = getattr(adapter, "name", "unknown")

    @property
    def wrapped(self):
        """Return the underlying unwrapped adapter."""
        return self._adapter

    # --- transparent pass-through for everything else ---

    def __getattr__(self, item):
        return getattr(self._adapter, item)

    # --- hooked methods ---

    async def send_text(self, text: str, **kwargs) -> Any:
        """send_text with BEFORE_SEND hook."""
        channel_name = self.name
        new_text = self._hooks.fire(
            HookEvent.BEFORE_SEND, text, channel=channel_name, op="send_text"
        )
        if new_text is None:
            new_text = text
        try:
            return await self._adapter.send_text(new_text, **kwargs)
        except Exception as e:
            self._hooks.fire(
                HookEvent.ON_ERROR, e,
                context={"op": "send_text", "channel": channel_name,
                         "text_length": len(new_text)},
            )
            raise

    async def send_document(self, path, **kwargs) -> Any:
        """send_document with BEFORE_SEND hook (caption only)."""
        caption = kwargs.get("caption", "") or ""
        new_caption = self._hooks.fire(
            HookEvent.BEFORE_SEND, caption,
            channel=self.name, op="send_document",
        )
        if new_caption is not None:
            kwargs["caption"] = new_caption
        try:
            return await self._adapter.send_document(path, **kwargs)
        except Exception as e:
            self._hooks.fire(
                HookEvent.ON_ERROR, e,
                context={"op": "send_document", "channel": self.name,
                         "path": str(path)},
            )
            raise

    async def edit_message(self, message_id, text: str, **kwargs) -> bool:
        """edit_message with BEFORE_SEND hook."""
        new_text = self._hooks.fire(
            HookEvent.BEFORE_SEND, text,
            channel=self.name, op="edit_message",
        )
        if new_text is None:
            new_text = text
        try:
            return await self._adapter.edit_message(message_id, new_text, **kwargs)
        except Exception as e:
            self._hooks.fire(
                HookEvent.ON_ERROR, e,
                context={"op": "edit_message", "channel": self.name,
                         "message_id": str(message_id)},
            )
            raise


def wrap_with_hooks(adapter, registry: Optional[HookRegistry] = None):
    """Wrap a ChannelAdapter with hook firing on send/edit operations.

    Args:
        adapter: any object implementing the ChannelAdapter surface
        registry: hook registry to use; defaults to GLOBAL_HOOKS

    Returns:
        A proxy with the same surface; calls fire hooks around send/edit.
    """
    if adapter is None:
        return None
    return _HookedAdapter(adapter, registry=registry)


# ---------------------------------------------------------------------------
# Convenience: register a default set of safe hooks
# ---------------------------------------------------------------------------

def install_default_hooks(
    registry: Optional[HookRegistry] = None,
    max_length: int = 4000,
    enable_logging: bool = False,
):
    """Install the safe-by-default hooks: length limit + optional logging.

    Args:
        registry: target registry; defaults to GLOBAL_HOOKS
        max_length: truncate outgoing text to this many chars
        enable_logging: also install a logger hook for outgoing transforms
    """
    from plugin_hooks import make_length_limit_hook, make_logger_hook
    reg = registry or GLOBAL_HOOKS
    handles = []
    handles.append(reg.register(
        HookEvent.BEFORE_SEND,
        make_length_limit_hook(max_chars=max_length),
        priority=10,
        label=f"length_limit_{max_length}",
    ))
    if enable_logging:
        handles.append(reg.register(
            HookEvent.BEFORE_SEND,
            make_logger_hook("outgoing"),
            priority=900,
            label="outgoing_logger",
        ))
    log.info("installed %d default hook(s) on registry=%s",
             len(handles), reg.name)
    return handles


__all__ = ["wrap_with_hooks", "install_default_hooks"]