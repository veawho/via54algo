#!/usr/bin/env python3
"""Test Phase 3 Task 13b — ChannelAdapter + Hooks integration.

Validates:
    - wrap_with_hooks() returns a proxy with the same surface
    - send_text fires BEFORE_SEND with text and channel name
    - send_text fires ON_ERROR when underlying call raises
    - send_document fires BEFORE_SEND on caption
    - edit_message fires BEFORE_SEND
    - Hook chain transform: outgoing text is rewritten
    - install_default_hooks registers expected hooks
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).parent))


def _run(coro):
    """Run an async coroutine in tests."""
    return asyncio.get_event_loop().run_until_complete(coro) if False else asyncio.run(coro)


def test_wrap_returns_proxy():
    """wrap_with_hooks returns an object, not None."""
    from plugin_hooks_integration import wrap_with_hooks
    mock = MagicMock()
    mock.name = "telegram"
    wrapped = wrap_with_hooks(mock)
    assert wrapped is not None
    assert wrapped is not mock  # not the same object
    assert wrapped.wrapped is mock  # but exposes original
    print("  ✓ wrap_with_hooks returns proxy")


def test_send_text_fires_before_send_hook():
    """send_text fires BEFORE_SEND and uses transformed text."""
    from plugin_hooks import HookRegistry, HookEvent
    from plugin_hooks_integration import wrap_with_hooks
    reg = HookRegistry(name="t1")
    reg.register(HookEvent.BEFORE_SEND, lambda text, **kw: text.upper())

    mock = MagicMock()
    mock.name = "telegram"
    mock.send_text = AsyncMock(return_value="ok")

    wrapped = wrap_with_hooks(mock, registry=reg)
    asyncio.run(wrapped.send_text("hello", reply_to=42))

    # Verify the underlying send_text received the transformed text
    call_args = mock.send_text.call_args
    sent_text = call_args[0][0]  # first positional arg
    sent_kwargs = call_args[1]   # kwargs
    assert sent_text == "HELLO", f"underlying got {sent_text!r}"
    assert sent_kwargs.get("reply_to") == 42, "extra kwargs preserved"
    print("  ✓ send_text fires BEFORE_SEND with transformed text")


def test_send_text_fires_on_error():
    """send_text fires ON_ERROR when underlying raises."""
    from plugin_hooks import HookRegistry, HookEvent
    from plugin_hooks_integration import wrap_with_hooks
    reg = HookRegistry(name="t2")
    captured = []
    def on_error(err, **kw):
        captured.append({"err": err, **kw})
    reg.register(HookEvent.ON_ERROR, on_error)

    mock = MagicMock()
    mock.name = "discord"
    mock.send_text = AsyncMock(side_effect=RuntimeError("network down"))

    wrapped = wrap_with_hooks(mock, registry=reg)
    try:
        asyncio.run(wrapped.send_text("boom"))
        raise AssertionError("expected RuntimeError")
    except RuntimeError as e:
        assert "network down" in str(e)
    assert len(captured) == 1
    rec = captured[0]
    assert "network down" in str(rec["err"])
    assert rec["context"]["op"] == "send_text"
    assert rec["context"]["channel"] == "discord"
    print("  ✓ send_text fires ON_ERROR on underlying failure")


def test_send_document_fires_before_send_on_caption():
    """send_document rewrites caption via BEFORE_SEND."""
    from plugin_hooks import HookRegistry, HookEvent
    from plugin_hooks_integration import wrap_with_hooks
    reg = HookRegistry(name="t3")
    reg.register(HookEvent.BEFORE_SEND, lambda text, **kw: f"[{text}]")

    mock = MagicMock()
    mock.name = "feishu"
    mock.send_document = AsyncMock(return_value="ok")

    wrapped = wrap_with_hooks(mock, registry=reg)
    asyncio.run(wrapped.send_document("/tmp/x.md", caption="hello"))

    call_args = mock.send_document.call_args
    assert call_args[1]["caption"] == "[hello]", f"got caption={call_args[1]['caption']!r}"
    print("  ✓ send_document rewrites caption via BEFORE_SEND")


def test_edit_message_fires_before_send():
    """edit_message fires BEFORE_SEND on the new text."""
    from plugin_hooks import HookRegistry, HookEvent
    from plugin_hooks_integration import wrap_with_hooks
    reg = HookRegistry(name="t4")
    reg.register(HookEvent.BEFORE_SEND, lambda text, **kw: text + " [edited]")

    mock = MagicMock()
    mock.name = "telegram"
    mock.edit_message = AsyncMock(return_value=True)

    wrapped = wrap_with_hooks(mock, registry=reg)
    asyncio.run(wrapped.edit_message(99, "old text"))

    sent_text = mock.edit_message.call_args[0][1]
    assert sent_text == "old text [edited]", f"got {sent_text!r}"
    print("  ✓ edit_message fires BEFORE_SEND")


def test_pass_through_when_no_hooks():
    """With no hooks registered, send_text sends original text unchanged."""
    from plugin_hooks import HookRegistry, HookEvent
    from plugin_hooks_integration import wrap_with_hooks
    reg = HookRegistry(name="empty")

    mock = MagicMock()
    mock.name = "telegram"
    mock.send_text = AsyncMock(return_value="ok")

    wrapped = wrap_with_hooks(mock, registry=reg)
    asyncio.run(wrapped.send_text("raw text"))
    assert mock.send_text.call_args[0][0] == "raw text"
    print("  ✓ pass-through when no hooks registered")


def test_install_default_hooks_length_limit():
    """install_default_hooks installs a length_limit hook that truncates."""
    from plugin_hooks_integration import install_default_hooks
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="defaults")
    handles = install_default_hooks(registry=reg, max_length=50, enable_logging=False)
    assert len(handles) == 1

    long = "x" * 100
    out = reg.fire(HookEvent.BEFORE_SEND, long)
    assert len(out) <= 50
    assert "truncated" in out
    print("  ✓ install_default_hooks installs length limiter")


def test_install_default_hooks_with_logging():
    """install_default_hooks with enable_logging=True installs 2 hooks."""
    from plugin_hooks_integration import install_default_hooks
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="defaults2")
    handles = install_default_hooks(registry=reg, max_length=100, enable_logging=True)
    assert len(handles) == 2
    print("  ✓ install_default_hooks with logging installs 2 hooks")


def test_hook_returns_none_uses_original():
    """If hook returns None, original value is used (no rewrite)."""
    from plugin_hooks import HookRegistry, HookEvent
    from plugin_hooks_integration import wrap_with_hooks
    reg = HookRegistry(name="none_test")
    reg.register(HookEvent.BEFORE_SEND, lambda text, **kw: None)  # no-op

    mock = MagicMock()
    mock.name = "telegram"
    mock.send_text = AsyncMock(return_value="ok")

    wrapped = wrap_with_hooks(mock, registry=reg)
    asyncio.run(wrapped.send_text("original"))
    assert mock.send_text.call_args[0][0] == "original"
    print("  ✓ hook returning None → original passed through")


if __name__ == "__main__":
    print("Phase 3 — Task 13b ChannelAdapter hooks integration tests:")
    test_wrap_returns_proxy()
    test_send_text_fires_before_send_hook()
    test_send_text_fires_on_error()
    test_send_document_fires_before_send_on_caption()
    test_edit_message_fires_before_send()
    test_pass_through_when_no_hooks()
    test_install_default_hooks_length_limit()
    test_install_default_hooks_with_logging()
    test_hook_returns_none_uses_original()
    print("\n9/9 tests passed ✅")