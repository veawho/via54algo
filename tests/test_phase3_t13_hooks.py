#!/usr/bin/env python3
"""Test Phase 3 Task 13 — Plugin hook system.

Validates:
    - HookRegistry.register / fire / unregister
    - Priority ordering: lower priority runs first
    - Threading: hook N+1 receives hook N's return value
    - Best-effort: a failing hook does not stop the chain
    - Pre-built hooks (length_limit, logger, error_notifier)
    - Handle.remove() idempotent
    - Stats reporting
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))


def test_register_and_fire_single():
    """One hook transforms the value."""
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="t1")
    reg.register(HookEvent.BEFORE_SEND, lambda x: x.upper())
    out = reg.fire(HookEvent.BEFORE_SEND, "hello")
    assert out == "HELLO", f"got {out}"
    print("  ✓ register+fire single hook")


def test_register_priority_ordering():
    """Lower priority runs first."""
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="t2")
    order = []
    # lambda adds an order-tag (for tracing) and a digit (for threading).
    # Digit values are NAMED after priority so threading is predictable.
    reg.register(HookEvent.BEFORE_SEND, lambda x: (order.append("p10") or x + "0"), priority=10)
    reg.register(HookEvent.BEFORE_SEND, lambda x: (order.append("p50") or x + "1"), priority=50)
    reg.register(HookEvent.BEFORE_SEND, lambda x: (order.append("p100") or x + "2"), priority=100)
    out = reg.fire(HookEvent.BEFORE_SEND, "")
    assert order == ["p10", "p50", "p100"], f"order: {order}"
    assert out == "012", f"threading broken: got {out}"
    print(f"  ✓ priority ordering: {order}")


def test_hook_chaining_threads_value():
    """Each hook sees the previous return value."""
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="t3")
    reg.register(HookEvent.BEFORE_SEND, lambda x: x + "a")
    reg.register(HookEvent.BEFORE_SEND, lambda x: x + "b")
    reg.register(HookEvent.BEFORE_SEND, lambda x: x + "c")
    out = reg.fire(HookEvent.BEFORE_SEND, "start:")
    assert out == "start:abc", f"got {out}"
    print("  ✓ hook chaining threads value")


def test_hook_return_none_passes_through():
    """A hook returning None keeps the previous value."""
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="t4")
    reg.register(HookEvent.BEFORE_SEND, lambda x: x + "first")
    reg.register(HookEvent.BEFORE_SEND, lambda x: None)  # no-op
    reg.register(HookEvent.BEFORE_SEND, lambda x: x + "third")
    out = reg.fire(HookEvent.BEFORE_SEND, "0:")
    assert out == "0:firstthird", f"got {out}"
    print("  ✓ hook returning None passes through")


def test_failing_hook_does_not_stop_chain():
    """A raising hook is logged and skipped; chain continues."""
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="t5")
    def bad_hook(x):
        raise RuntimeError("boom")
    reg.register(HookEvent.BEFORE_SEND, bad_hook, priority=10, label="bad")
    reg.register(HookEvent.BEFORE_SEND, lambda x: x + "good", priority=20, label="good")
    out = reg.fire(HookEvent.BEFORE_SEND, "start:")
    assert out == "start:good", f"got {out}"
    stats = reg.stats()
    bad_stats = stats["events"]["before_send"][0]
    good_stats = stats["events"]["before_send"][1]
    assert bad_stats["errors"] >= 1
    assert good_stats["errors"] == 0
    print(f"  ✓ failing hook skipped, chain continues: out={out!r}")


def test_handle_remove():
    """Handle.remove() unregisters the hook; second call is idempotent."""
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="t6")
    h = reg.register(HookEvent.BEFORE_SEND, lambda x: x + "x")
    out1 = reg.fire(HookEvent.BEFORE_SEND, "a")
    assert out1 == "ax"
    assert h.remove() is True
    out2 = reg.fire(HookEvent.BEFORE_SEND, "a")
    assert out2 == "a", f"after remove, got {out2}"
    # second remove is a no-op (returns False)
    assert h.remove() is False
    print("  ✓ handle.remove() unregisters + idempotent")


def test_extra_args_passed_through():
    """Hook receives (current_value, *extra_args, **extra_kwargs)."""
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="t7")
    seen = []
    def hook(value, channel, user_id, **kw):
        seen.append((value, channel, user_id, kw))
        return value + f"->{channel}"
    reg.register(HookEvent.BEFORE_SEND, hook)
    out = reg.fire(HookEvent.BEFORE_SEND, "msg", "telegram", "u1", foo="bar")
    assert seen == [("msg", "telegram", "u1", {"foo": "bar"})], f"seen: {seen}"
    assert out == "msg->telegram"
    print("  ✓ extra args and kwargs passed through")


def test_no_hooks_registered_returns_value_unchanged():
    """Firing with no hooks returns args[0] unchanged."""
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="t8")
    assert reg.fire(HookEvent.BEFORE_SEND, "raw") == "raw"
    assert reg.fire(HookEvent.ON_ERROR, "err1", "ctx") == "err1"
    print("  ✓ no hooks → value passes through")


def test_length_limit_hook():
    """Pre-built length_limit truncates overlong messages."""
    from plugin_hooks import make_length_limit_hook
    hook = make_length_limit_hook(max_chars=100)
    long_text = "x" * 200
    out = hook(long_text)
    assert len(out) <= 100, f"got len {len(out)}"
    assert "truncated" in out
    short_text = "short"
    assert hook(short_text) is None, "short text should pass through"
    print("  ✓ length_limit_hook")


def test_logger_hook():
    """Pre-built logger hook does not raise; returns None (pass-through)."""
    from plugin_hooks import make_logger_hook
    hook = make_logger_hook()
    assert hook("hello") is None
    assert hook({"key": "val"}) is None
    print("  ✓ logger_hook (no exception)")


def test_error_notifier_hook():
    """Pre-built error_notifier calls notify_fn with the error string."""
    from plugin_hooks import make_error_notifier_hook
    captured = []
    hook = make_error_notifier_hook(lambda s: captured.append(s))
    hook(RuntimeError("boom"))
    hook("plain string")
    assert len(captured) == 2
    assert "boom" in captured[0]
    assert "plain string" in captured[1]
    # a notify_fn that itself raises should be swallowed (best-effort)
    bad_hook = make_error_notifier_hook(lambda s: 1 / 0)
    assert bad_hook("anything") is None  # does not raise
    print("  ✓ error_notifier_hook")


def test_stats_structure():
    """stats() returns registry/events/{event}/[hooks] structure."""
    from plugin_hooks import HookRegistry, HookEvent
    reg = HookRegistry(name="t12")
    h = reg.register(HookEvent.BEFORE_SEND, lambda x: x, priority=10, label="xform")
    reg.fire(HookEvent.BEFORE_SEND, "a")
    s = reg.stats()
    assert s["registry"] == "t12"
    assert "before_send" in s["events"]
    hook_list = s["events"]["before_send"]
    assert len(hook_list) == 1
    assert hook_list[0]["label"] == "xform"
    assert hook_list[0]["priority"] == 10
    assert hook_list[0]["calls"] == 1
    assert hook_list[0]["errors"] == 0
    print("  ✓ stats() returns full snapshot")


def test_global_registry_singleton():
    """GLOBAL_HOOKS is a stable singleton."""
    from plugin_hooks import GLOBAL_HOOKS, HookRegistry
    assert isinstance(GLOBAL_HOOKS, HookRegistry)
    assert GLOBAL_HOOKS.name == "global"
    print("  ✓ GLOBAL_HOOKS singleton")


if __name__ == "__main__":
    print("Phase 3 — Task 13 plugin hooks tests:")
    test_register_and_fire_single()
    test_register_priority_ordering()
    test_hook_chaining_threads_value()
    test_hook_return_none_passes_through()
    test_failing_hook_does_not_stop_chain()
    test_handle_remove()
    test_extra_args_passed_through()
    test_no_hooks_registered_returns_value_unchanged()
    test_length_limit_hook()
    test_logger_hook()
    test_error_notifier_hook()
    test_stats_structure()
    test_global_registry_singleton()
    print("\n13/13 tests passed ✅")