#!/usr/bin/env python3
"""Discord Channel Adapter for Algorithm-Driven Pipelines.

Receives Discord messages via discord.py, routes via algorithm_router, dispatches to Pi pipelines.
NO hermes-agent dependency.
"""
import os
import sys
import json
import logging
from pathlib import Path

# ── 跨平台路径引导 ──
try:
    from platform_paths import PROJECT_ROOT, DEFAULT_CWD, bootstrap_algorithm_path
    bootstrap_algorithm_path()
except ImportError:
    PROJECT_ROOT = Path("/root")
    DEFAULT_CWD = Path("/root")
# NOTE (Aug-3 micro-opt): skills-path insert removed — see dispatcher.py
# for rationale (stale Aug-1 copy in hermes skills would shadow live router).

import algorithm_router
import telegram_adapter  # reuse pipeline dispatcher
import algo_long_reply  # shared long-text → md file fallback


try:
    import discord
except ImportError:
    print("discord.py not installed. Install with:")
    print("  /usr/local/lib/hermes-agent/venv/bin/pip install discord.py")
    sys.exit(1)


logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger("discord-adapter")


DISCORD_BOT_TOKEN = os.environ.get("DISCORD_BOT_TOKEN")


# === Discord bot setup ===

intents = discord.Intents.default()
intents.message_content = True  # Required to read message content
client = discord.Client(intents=intents)


@client.event
async def on_ready():
    log.info(f"Logged in as {client.user} (id={client.user.id})")
    log.info(f"Connected to {len(client.guilds)} guilds")


@client.event
async def on_message(message):
    """Handle incoming Discord messages."""
    # Ignore own messages
    if message.author == client.user:
        return
    # Ignore DMs from bots
    if message.author.bot:
        return
    # Ignore messages without content
    if not message.content:
        return

    msg = message.content.strip()
    user_id = str(message.author.id)
    user_name = message.author.name
    channel_id = str(message.channel.id)

    log.info(f"@{user_name} ({channel_id}): {msg[:100]}")

    # Algorithm-driven routing
    ctx = {
        "user_id": user_id,
        "chat_id": channel_id,
        "channel": "discord",
        "cwd": "/root",
    }
    decision = algorithm_router.classify(msg, ctx)

    log.info(f"  → intent={decision.intent.value} pipeline={decision.pipeline} conf={decision.confidence}")

    # Dispatch to pipeline
    pipeline_fn = telegram_adapter.PIPELINE_DISPATCH.get(decision.pipeline)
    if not pipeline_fn:
        await message.channel.send(f"Unknown pipeline: {decision.pipeline}")
        return

    try:
        result_text = pipeline_fn(msg, ctx)
    except Exception as e:
        log.exception(f"Pipeline {decision.pipeline} failed")
        result_text = f"❌ Error in {decision.pipeline}: {e}"

    # Discord has a 2000 char limit per message — if reply is long, send as .md file
    # using the same shared fallback as Telegram (用户要求 2026-08-02: 算法中长文本必须生成 md 文件)
    import time as _t
    if len(result_text) > algo_long_reply.LONG_TEXT_THRESHOLD:
        try:
            fpath, fname = algo_long_reply.save_reply_md(result_text, user_id=user_id)
            caption = algo_long_reply.build_caption(fname, 0.0, len(result_text))
            await message.channel.send(
                content=caption,
                file=discord.File(str(fpath), filename=fname),
            )
            log.info("discord long-reply → file: %s (%d chars)", fname, len(result_text))
        except Exception as e:
            log.warning("discord file-send failed (%s), fallback to truncated text", e)
            await message.channel.send(result_text[:1890] + "\n\n... (truncated)")
    elif len(result_text) > 1900:
        # 短超出 2000 但未达文件阈值时, 仍然截断以符合 Discord 上限
        await message.channel.send(result_text[:1890] + "\n\n... (truncated)")
    else:
        await message.channel.send(result_text)


def main():
    if not DISCORD_BOT_TOKEN:
        log.error("DISCORD_BOT_TOKEN env var not set")
        log.info("Get a token from https://discord.com/developers/applications")
        sys.exit(1)

    log.info("Starting Discord bot...")
    client.run(DISCORD_BOT_TOKEN)


if __name__ == "__main__":
    main()