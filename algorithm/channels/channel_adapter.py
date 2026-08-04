#!/usr/bin/env python3
"""Channel Adapter — lightweight abstract base for chat-platform bridges.

Why this exists (vs OpenClaw Plugin-SDK 22 exports):
    - OpenClaw's TypeScript monorepo splits channel/identity/auth/slot/lifecycle
      into separate runtime contracts because its plugin marketplace needs
      sandboxed isolation. We are a Python single-process bot with three
      concrete adapters (Telegram / Discord / Feishu); we only need the 4-5
      surface methods they ALL already implement (with different syntax).
    - Copying 22 TS exports would just produce "fake TypeScript" in Python.
    - Wrapping the existing adapters as thin duck-typed wrappers gives us
      the same forward compatibility at <200 LOC and zero risk to the
      battle-tested handlers.

Contract surface (intentionally minimal):
    name           — channel identifier ("telegram", "discord", "feishu")
    is_available   — cheap probe (env / token present)
    send_text      — short text reply
    send_document  — file (used by algo_long_reply for >threshold replies)
    edit_message   — replace a previously sent message (used by progress edits)
    on_progress    — register a progress callback for streaming replies

Each concrete adapter is a thin wrapper that holds a reference to the
underlying SDK client (Application for Telegram, Client for Discord, FeishuClient)
and delegates to its native API. Existing on_message/on_feishu_event handlers
keep their original logic — the abstraction is purely additive.
"""
from __future__ import annotations

import logging
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional, Union

log = logging.getLogger("channel-adapter")


@dataclass
class SendResult:
    """What send_text / send_document / edit_message return.

    message_id is the platform-native id so callers can later edit it.
    delivered_as_file distinguishes "long reply went to a file" from
    "short reply went inline" for metrics.
    """
    message_id: Optional[int] = None
    delivered_as_file: bool = False
    error: Optional[str] = None


class ChannelAdapter(ABC):
    """Abstract base for chat-platform bridges.

    Concrete adapters are constructed ONCE per process, lazily, by
    `get_channel(name)` below. They hold references to the underlying
    SDK clients and expose the contract surface as plain async methods.
    """

    name: str

    @abstractmethod
    def is_available(self) -> bool:
        """Cheap synchronous probe — env vars / tokens present, SDK importable."""

    @abstractmethod
    async def send_text(
        self,
        text: str,
        reply_to: Optional[Union[int, str]] = None,
        thread_id: Optional[Union[int, str]] = None,
    ) -> SendResult:
        """Send a short text reply. Use reply_to to thread under an inbound msg."""

    @abstractmethod
    async def send_document(
        self,
        path: Union[str, Path],
        caption: str = "",
        reply_to: Optional[Union[int, str]] = None,
    ) -> SendResult:
        """Send a file (e.g. /tmp/algorithm-replies/*.md long reply)."""

    @abstractmethod
    async def edit_message(
        self,
        message_id: Union[int, str],
        text: str,
    ) -> bool:
        """Replace an existing message in place. Used by progress reporters."""

    @abstractmethod
    def on_progress(self, chat_id: Union[int, str]) -> Callable:
        """Return a fresh progress callback (event, info) -> awaitable for the given chat.

        The callback is forwarded to run_pi_rpc / pipelines and used by
        channel-specific ProgressReporter classes (Telegram's edits the
        status message, Discord/Feishu currently post new status messages).
        Returns None if the channel has no progress UI.
        """


# ---------------------------------------------------------------------------
# Lazy registry — only build adapters that have credentials
# ---------------------------------------------------------------------------

_REGISTRY: dict[str, ChannelAdapter] = {}


def _build_telegram() -> Optional[ChannelAdapter]:
    try:
        from channel_adapters_impl import TelegramChannelAdapter  # local import
    except ImportError as e:
        log.debug("telegram adapter unavailable: %s", e)
        return None
    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        log.debug("telegram adapter: TELEGRAM_BOT_TOKEN unset")
        return None
    return TelegramChannelAdapter()


def _build_discord() -> Optional[ChannelAdapter]:
    try:
        from channel_adapters_impl import DiscordChannelAdapter
    except ImportError as e:
        log.debug("discord adapter unavailable: %s", e)
        return None
    if not os.environ.get("DISCORD_BOT_TOKEN"):
        log.debug("discord adapter: DISCORD_BOT_TOKEN unset")
        return None
    return DiscordChannelAdapter()


def _build_feishu() -> Optional[ChannelAdapter]:
    try:
        from channel_adapters_impl import FeishuChannelAdapter
    except ImportError as e:
        log.debug("feishu adapter unavailable: %s", e)
        return None
    if not (os.environ.get("FEISHU_APP_ID") and os.environ.get("FEISHU_APP_SECRET")):
        log.debug("feishu adapter: FEISHU_APP_ID/FEISHU_APP_SECRET unset")
        return None
    return FeishuChannelAdapter()


_BUILDERS = {
    "telegram": _build_telegram,
    "discord":  _build_discord,
    "feishu":   _build_feishu,
}


def get_channel(name: str) -> Optional[ChannelAdapter]:
    """Return a cached ChannelAdapter or None if not configured.

    Example:
        ch = get_channel("telegram")
        if ch:
            await ch.send_text("hello", reply_to=12345)
    """
    if name in _REGISTRY:
        return _REGISTRY[name]
    builder = _BUILDERS.get(name)
    if builder is None:
        log.warning("unknown channel %r; known: %s", name, sorted(_BUILDERS))
        return None
    adapter = builder()
    if adapter is not None:
        _REGISTRY[name] = adapter
    return adapter


def list_available() -> list[str]:
    """Names of all configured channels (cheap, probes env vars only)."""
    out = []
    for name, builder in _BUILDERS.items():
        try:
            ad = builder()
            if ad is not None:
                out.append(name)
        except Exception as e:
            log.debug("channel %s probe failed: %s", name, e)
    return out


# ---------------------------------------------------------------------------
# Tiny self-test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("Channel registry (configured channels):")
    for name in list_available():
        ad = get_channel(name)
        print(f"  - {name}: available={ad.is_available()} type={type(ad).__name__}")
    if not list_available():
        print("  (none — set TELEGRAM_BOT_TOKEN / DISCORD_BOT_TOKEN / FEISHU_APP_ID)")