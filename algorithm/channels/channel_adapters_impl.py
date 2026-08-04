#!/usr/bin/env python3
"""Concrete ChannelAdapter implementations.

Each adapter is a thin wrapper around the platform SDK that already exists
in telegram_adapter / discord_adapter / feishu_adapter. The original handler
logic (on_message / on_feishu_event / etc.) is untouched — these adapters
only expose the unified ABC contract so callers that don't care about
platform specifics can use a single API.

This module is imported lazily by channel_adapter.get_channel().
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Optional, Union

from channel_adapter import ChannelAdapter, SendResult

log = logging.getLogger("channel-adapters-impl")


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

class TelegramChannelAdapter(ChannelAdapter):
    name = "telegram"

    def __init__(self):
        # Lazy: only touch telegram SDK when adapter is actually built.
        import telegram_adapter  # noqa: F401  (forces module load)

    def is_available(self) -> bool:
        return bool(os.environ.get("TELEGRAM_BOT_TOKEN"))

    async def send_text(
        self,
        text: str,
        reply_to: Optional[Union[int, str]] = None,
        thread_id: Optional[Union[int, str]] = None,
    ) -> SendResult:
        """Send a short text via the global Application's bot.

        Note: this requires `application` to be set up by `main()` already.
        If called before main() finishes initialising, returns an error.
        """
        try:
            from telegram_adapter import application  # type: ignore
            if application is None or application.bot is None:
                return SendResult(error="telegram application not initialised yet")
            chat_id = int(reply_to) if reply_to is not None else int(thread_id)  # type: ignore[arg-type]
            sent = await application.bot.send_message(
                chat_id=chat_id,
                text=text,
                message_thread_id=int(thread_id) if thread_id is not None else None,
            )
            return SendResult(message_id=sent.message_id)
        except Exception as e:
            log.exception("telegram send_text failed")
            return SendResult(error=str(e))

    async def send_document(
        self,
        path: Union[str, Path],
        caption: str = "",
        reply_to: Optional[Union[int, str]] = None,
    ) -> SendResult:
        try:
            from telegram_adapter import application  # type: ignore
            if application is None or application.bot is None:
                return SendResult(error="telegram application not initialised yet")
            chat_id = int(reply_to) if reply_to is not None else None
            with open(path, "rb") as fh:
                fname = Path(path).name
                sent = await application.bot.send_document(
                    chat_id=chat_id,
                    document=fh,
                    filename=fname,
                    caption=caption,
                )
            return SendResult(message_id=sent.message_id, delivered_as_file=True)
        except Exception as e:
            log.exception("telegram send_document failed")
            return SendResult(error=str(e))

    async def edit_message(self, message_id: Union[int, str], text: str) -> bool:
        try:
            from telegram_adapter import application  # type: ignore
            if application is None or application.bot is None:
                return False
            # Telegram edit_message_text needs chat_id + message_id; we keep
            # the contract minimal by requiring the caller to also know
            # chat_id (use update.effective_chat.id from the inbound update).
            # This stub returns False to signal "use existing ProgressReporter
            # if you have the chat_id". A future improvement can extend
            # edit_message to accept chat_id.
            log.debug("telegram.edit_message: use existing ProgressReporter for full edit support")
            return False
        except Exception:
            return False

    def on_progress(self, chat_id: Union[int, str]):
        # Progress reporting needs the full Update context. Returning None
        # here forces callers to keep using telegram_adapter's
        # ProgressReporter directly until we wire a richer contract.
        return None


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------

class DiscordChannelAdapter(ChannelAdapter):
    name = "discord"

    def __init__(self):
        import discord_adapter  # noqa: F401  (forces module load)

    def is_available(self) -> bool:
        return bool(os.environ.get("DISCORD_BOT_TOKEN"))

    async def send_text(
        self,
        text: str,
        reply_to: Optional[Union[int, str]] = None,
        thread_id: Optional[Union[int, str]] = None,
    ) -> SendResult:
        try:
            from discord_adapter import client
            if client is None:
                return SendResult(error="discord client not initialised yet")
            channel = await client.fetch_channel(int(reply_to))  # type: ignore[arg-type]
            sent = await channel.send(text)
            return SendResult(message_id=sent.id)
        except Exception as e:
            log.exception("discord send_text failed")
            return SendResult(error=str(e))

    async def send_document(
        self,
        path: Union[str, Path],
        caption: str = "",
        reply_to: Optional[Union[int, str]] = None,
    ) -> SendResult:
        try:
            import discord  # type: ignore
            from discord_adapter import client
            if client is None:
                return SendResult(error="discord client not initialised yet")
            channel = await client.fetch_channel(int(reply_to))  # type: ignore[arg-type]
            with open(path, "rb") as fh:
                fname = Path(path).name
                sent = await channel.send(
                    content=caption,
                    file=discord.File(fp=fh, filename=fname),
                )
            return SendResult(message_id=sent.id, delivered_as_file=True)
        except Exception as e:
            log.exception("discord send_document failed")
            return SendResult(error=str(e))

    async def edit_message(self, message_id: Union[int, str], text: str) -> bool:
        # Discord edit_message needs channel + message_id. Stub for now.
        return False

    def on_progress(self, chat_id: Union[int, str]):
        return None


# ---------------------------------------------------------------------------
# Feishu
# ---------------------------------------------------------------------------

class FeishuChannelAdapter(ChannelAdapter):
    name = "feishu"

    def __init__(self):
        import feishu_adapter  # noqa: F401  (forces module load)

    def is_available(self) -> bool:
        return bool(os.environ.get("FEISHU_APP_ID") and os.environ.get("FEISHU_APP_SECRET"))

    async def send_text(
        self,
        text: str,
        reply_to: Optional[Union[int, str]] = None,
        thread_id: Optional[Union[int, str]] = None,
    ) -> SendResult:
        try:
            from feishu_adapter import FeishuClient  # type: ignore
            client = FeishuClient(
                os.environ["FEISHU_APP_ID"],
                os.environ["FEISHU_APP_SECRET"],
            )
            resp = client.send_text(str(reply_to or thread_id), text)
            if resp.success():
                return SendResult(message_id=getattr(resp.data, "message_id", None))
            return SendResult(error=f"{resp.code} {resp.msg}")
        except Exception as e:
            log.exception("feishu send_text failed")
            return SendResult(error=str(e))

    async def send_document(
        self,
        path: Union[str, Path],
        caption: str = "",
        reply_to: Optional[Union[int, str]] = None,
    ) -> SendResult:
        try:
            from feishu_adapter import FeishuClient  # type: ignore
            client = FeishuClient(
                os.environ["FEISHU_APP_ID"],
                os.environ["FEISHU_APP_SECRET"],
            )
            ok = client.send_file(str(reply_to or thread_id), str(path), Path(path).name)
            return SendResult(delivered_as_file=ok, error=None if ok else "feishu upload failed")
        except Exception as e:
            log.exception("feishu send_document failed")
            return SendResult(error=str(e))

    async def edit_message(self, message_id: Union[int, str], text: str) -> bool:
        # Feishu message editing API is richer; left as future work.
        return False

    def on_progress(self, chat_id: Union[int, str]):
        return None