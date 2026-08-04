#!/usr/bin/env python3
"""Feishu/Lark Channel Adapter for Algorithm-Driven Pipelines.

Receives Feishu webhook events, routes via algorithm_router, dispatches to Pi pipelines.
NO hermes-agent dependency.
"""
import os
import sys
import json
import asyncio
import logging
from pathlib import Path
from typing import Optional

# ── 跨平台路径引导 ──
try:
    from platform_paths import PROJECT_ROOT, DEFAULT_CWD, bootstrap_algorithm_path
    bootstrap_algorithm_path()
except ImportError:
    PROJECT_ROOT = Path("/root")
    DEFAULT_CWD = Path("/root")
# NOTE (Aug-3 micro-opt): skills-path insert removed — see dispatcher.py.

import algorithm_router

try:
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import (
        CreateMessageRequest,
        CreateMessageRequestBody,
        CreateFileRequest,
        CreateFileRequestBody,
        ListMessageRequest,
    )
except ImportError:
    print("lark_oapi not installed. Install with:")
    print("  /usr/local/lib/hermes-agent/venv/bin/pip install lark-oapi")
    sys.exit(1)


logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger("feishu-adapter")


# === Feishu App credentials (set via env vars) ===
FEISHU_APP_ID = os.environ.get("FEISHU_APP_ID")
FEISHU_APP_SECRET = os.environ.get("FEISHU_APP_SECRET")
FEISHU_VERIFICATION_TOKEN = os.environ.get("FEISHU_VERIFICATION_TOKEN")
FEISHU_ENCRYPT_KEY = os.environ.get("FEISHU_ENCRYPT_KEY")


# === Pipeline dispatcher (import from telegram adapter for consistency) ===

import telegram_adapter  # reuse pipeline dispatcher
import algo_long_reply  # shared long-text → md file fallback (2026-08-02)
PIPELINE_DISPATCH = telegram_adapter.PIPELINE_DISPATCH


# === Feishu message sender ===

class FeishuClient:
    """Wrapper for sending messages to Feishu."""

    def __init__(self, app_id: str, app_secret: str):
        self.client = lark.Client.builder() \
            .app_id(app_id) \
            .app_secret(app_secret) \
            .build()

    def send_text(self, chat_id: str, text: str):
        """Send a text message to a chat."""
        req = CreateMessageRequest.builder() \
            .receive_id_type("chat_id") \
            .request_body(CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("text")
                .content(json.dumps({"text": text[:3500]}))  # Feishu text limit
                .build()) \
            .build()
        resp = self.client.im.v1.message.create(req)
        if not resp.success():
            log.error(f"Feishu send failed: {resp.code} {resp.msg}")
        return resp

    def send_file(self, chat_id: str, file_path: str, file_name: str) -> bool:
        """Upload ``file_path`` then send as a file message to ``chat_id``.

        Feishu file messages use a 2-step API: upload to obtain file_key, then
        send a message with msg_type='file' referencing the file_key.
        Returns True on success, False if any step failed.
        """
        try:
            with open(file_path, "rb") as fh:
                req = CreateFileRequest.builder() \
                    .request_body(CreateFileRequestBody.builder()
                        .file_type("stream")
                        .file_name(file_name)
                        .file(fh)
                        .build()) \
                    .build()
                upload_resp = self.client.im.v1.file.create(req)
            if not upload_resp.success() or not upload_resp.data or not upload_resp.data.file_key:
                log.error("Feishu upload failed: %s %s", upload_resp.code, upload_resp.msg)
                return False
            file_key = upload_resp.data.file_key

            content = json.dumps({"file_key": file_key})
            req2 = CreateMessageRequest.builder() \
                .receive_id_type("chat_id") \
                .request_body(CreateMessageRequestBody.builder()
                    .receive_id(chat_id)
                    .msg_type("file")
                    .content(content)
                    .build()) \
                .build()
            send_resp = self.client.im.v1.message.create(req2)
            if not send_resp.success():
                log.error("Feishu file-msg send failed: %s %s",
                          send_resp.code, send_resp.msg)
                return False
            return True
        except Exception as e:
            log.exception("Feishu send_file error: %s", e)
            return False

    def list_recent_messages(self, chat_id: str, count: int = 1):
        """List recent messages in a chat (for catching up missed messages)."""
        req = ListMessageRequest.builder() \
            .container_id_type("chat") \
            .container_id(chat_id) \
            .count(count) \
            .build()
        resp = self.client.im.v1.message.list(req)
        return resp.data.items if resp.success() else []


# === Webhook handler ===

async def handle_feishu_event(event_data: dict, feishu_client: FeishuClient):
    """Process incoming Feishu webhook event."""
    try:
        # Parse event
        header = event_data.get("header", {})
        event_type = header.get("event_type")
        if event_type != "im.message.receive_v1":
            log.debug(f"Ignoring event type: {event_type}")
            return

        event = event_data["event"]
        msg = event["message"]
        sender = event["sender"]
        chat_id = msg["chat_id"]
        message_id = msg["message_id"]
        msg_type = msg["message_type"]

        # Only handle text messages for now
        if msg_type != "text":
            await feishu_client.send_text(chat_id, f"❌ Unsupported message type: {msg_type}")
            return

        # Extract text content
        text = json.loads(msg["content"])["text"].strip()
        user_id = sender["sender_id"]["open_id"]
        user_name = sender.get("sender_id", {}).get("name", "user")

        log.info(f"@{user_name} ({user_id}): {text[:100]}")

        # Skip messages from bots
        if sender["sender_type"] == "bot":
            return

        # Algorithm-driven routing
        ctx = {
            "user_id": user_id,
            "chat_id": chat_id,
            "channel": "feishu",
            "cwd": "/root",
        }
        decision = algorithm_router.classify(text, ctx)

        log.info(f"  → intent={decision.intent.value} pipeline={decision.pipeline} conf={decision.confidence}")

        # Dispatch to pipeline
        pipeline_fn = PIPELINE_DISPATCH.get(decision.pipeline)
        if not pipeline_fn:
            await feishu_client.send_text(chat_id, f"Unknown pipeline: {decision.pipeline}")
            return

        try:
            result_text = pipeline_fn(text, ctx)
        except Exception as e:
            log.exception(f"Pipeline {decision.pipeline} failed")
            result_text = f"❌ Error in {decision.pipeline}: {e}"

        # Reply — long text 走 .md 文件 fallback (用户要求 2026-08-02)
        if len(result_text) > algo_long_reply.LONG_TEXT_THRESHOLD:
            try:
                fpath, fname = algo_long_reply.save_reply_md(result_text, user_id=user_id)
                caption = algo_long_reply.build_caption(fname, 0.0, len(result_text))
                ok = await asyncio.to_thread(
                    feishu_client.send_file, chat_id, str(fpath), fname
                )
                if ok:
                    # 文件随附件即可, 补一句简要 caption 作单独 text
                    await feishu_client.send_text(chat_id, caption)
                    log.info("feishu long-reply → file: %s (%d chars)",
                             fname, len(result_text))
                else:
                    await feishu_client.send_text(
                        chat_id, result_text[:3490] + "\n\n... (truncated, file upload failed)"
                    )
            except Exception as e:
                log.warning("feishu file-send failed (%s), fallback to text", e)
                await feishu_client.send_text(
                    chat_id, result_text[:3490] + "\n\n... (truncated)"
                )
        elif len(result_text) > 3500:
            await feishu_client.send_text(
                chat_id, result_text[:3490] + "\n\n... (truncated)"
            )
        else:
            await feishu_client.send_text(chat_id, result_text)

    except Exception as e:
        log.exception(f"Error handling event: {e}")


# === Webhook server ===

from aiohttp import web


async def webhook_handler(request):
    """Receive Feishu webhook events."""
    data = await request.json()
    log.debug(f"Webhook received: {json.dumps(data)[:200]}")

    # URL verification challenge
    if data.get("type") == "url_verification":
        return web.json_response({"challenge": data["challenge"]})

    # Event v2
    if data.get("schema") == "2.0":
        if not FEISHU_APP_ID or not FEISHU_APP_SECRET:
            return web.json_response({"code": -1, "msg": "credentials not set"})

        client = FeishuClient(FEISHU_APP_ID, FEISHU_APP_SECRET)
        # Process async
        asyncio.create_task(handle_feishu_event(data, client))
        return web.json_response({"code": 0, "msg": "ok"})

    return web.json_response({"code": -1, "msg": "unsupported"})


def main():
    """Start Feishu webhook server."""
    if not FEISHU_APP_ID or not FEISHU_APP_SECRET:
        log.error("FEISHU_APP_ID and FEISHU_APP_SECRET must be set")
        log.info("Get them from https://open.feishu.cn/")
        sys.exit(1)

    host = os.environ.get("FEISHU_WEBHOOK_HOST", "0.0.0.0")
    port = int(os.environ.get("FEISHU_WEBHOOK_PORT", "8765"))
    path = os.environ.get("FEISHU_WEBHOOK_PATH", "/feishu/webhook")

    app = web.Application()
    app.router.add_post(path, webhook_handler)

    log.info(f"Starting Feishu webhook server at http://{host}:{port}{path}")
    log.info("Set this URL as your Feishu bot's event subscription URL")
    web.run_app(app, host=host, port=port)


if __name__ == "__main__":
    main()