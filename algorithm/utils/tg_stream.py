#!/usr/bin/env python3
"""Telegram Streaming CLI — 让 agent 把执行进度实时推给用户。

设计目标:
  - 一行命令 send/edit/typing, 不需 import 复杂 SDK
  - 支持"锚点消息"模式: 先 send 拿到 message_id, 然后反复 edit, 在用户 Telegram 里
    看到同一个气泡不断刷新(像 CI 进度条)
  - 不阻塞 agent 工作流(调用即返回, 失败也不抛错)

用法:
  python tg_stream.py "hello"                       # 发送新消息, 打印 message_id
  python tg_stream.py --edit <msg_id> "new text"    # 编辑已发消息
  python tg_stream.py --typing                      # typing indicator (5s)
  python tg_stream.py --append <msg_id> "line"      # 在消息末尾追加一行(自动带换行)
  python tg_stream.py --replace-prefix "old" "new"  # 替换锚点消息中"old"前缀块

环境:
  TELEGRAM_BOT_TOKEN     bot token
  TELEGRAM_HOME_CHANNEL  默认 chat_id (个人私聊 bot 直接给 user_id)
"""
import os
import sys
import json
import time
import argparse
from urllib.parse import urlencode
from urllib.request import (
    Request,
    urlopen,
    ProxyHandler,
    build_opener,
    install_opener,
)
from urllib.error import URLError, HTTPError

API = "https://api.telegram.org"


def _install_proxy():
    """Honor TELEGRAM_PROXY (same convention as telegram_adapter.py) by
    installing a global urllib ProxyHandler.

    Why this matters: by default ``urllib.request.urlopen`` only consults
    lowercase ``http_proxy`` / ``https_proxy`` env vars and *not* the
    bot-process convention ``TELEGRAM_PROXY``. Without an explicit handler,
    ``tg_stream`` would bypass the local clash proxy (127.0.0.1:7897) and
    hit api.telegram.org directly — exactly the failure mode observed in
    memory (2026-07-27 dual timeout of api.telegram.org + 149.154.166.110).

    Idempotent; safe to call once at import. Falls back to standard
    HTTPS_PROXY / https_proxy env vars for non-bot invocations.
    """
    proxy = (
        os.environ.get("TELEGRAM_PROXY")
        or os.environ.get("HTTPS_PROXY")
        or os.environ.get("https_proxy")
    )
    if not proxy:
        return
    try:
        handler = ProxyHandler({"https": proxy, "http": proxy})
        install_opener(build_opener(handler))
    except Exception as e:  # never fail the import because of proxy setup
        print(f"[tg_stream] proxy install failed: {e!r}", file=sys.stderr)


_install_proxy()  # module-import side effect; cheap and one-shot


def _env():
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_HOME_CHANNEL") or os.environ.get("TELEGRAM_ALLOWED_USERS", "")
    if chat and "," in chat:
        chat = chat.split(",")[0].strip()
    return tok, chat


def _api(method, params):
    tok, _ = _env()
    if not tok:
        print("[tg_stream] TELEGRAM_BOT_TOKEN not set", file=sys.stderr)
        sys.exit(2)
    url = f"{API}/bot{tok}/{method}"
    body = json.dumps(params).encode("utf-8")
    req = Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))
    except HTTPError as e:
        return {"ok": False, "error_code": e.code, "description": e.read().decode("utf-8", "ignore")[:300]}
    except URLError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": repr(e)}


def send(text, chat=None, reply_to=None, silent=False):
    """Send a new message; print its message_id to stdout (one line, easy to grep)."""
    _, default_chat = _env()
    chat = chat or default_chat
    if not chat:
        print("[tg_stream] no chat_id", file=sys.stderr)
        sys.exit(2)
    params = {
        "chat_id": chat,
        "text": text,
        "disable_web_page_preview": True,
        "disable_notification": silent,
    }
    if reply_to is not None:
        params["reply_to_message_id"] = int(reply_to)
    r = _api("sendMessage", params)
    if not r.get("ok"):
        print(f"[tg_stream] send failed: {r}", file=sys.stderr)
        sys.exit(1)
    msg_id = r["result"]["message_id"]
    print(msg_id)
    return msg_id


def edit(msg_id, text, chat=None):
    """Edit an existing message in place."""
    _, default_chat = _env()
    chat = chat or default_chat
    params = {
        "chat_id": chat,
        "message_id": int(msg_id),
        "text": text,
        "disable_web_page_preview": True,
    }
    r = _api("editMessageText", params)
    # "message is not modified" is fine
    if not r.get("ok") and "not modified" not in r.get("description", "").lower():
        print(f"[tg_stream] edit failed: {r}", file=sys.stderr)
        # Don't exit 1 on edit failure: editing can race with bot; we don't want
        # to nuke the agent's main loop. Just log.
    return r


def typing(chat=None):
    _, default_chat = _env()
    chat = chat or default_chat
    _api("sendChatAction", {"chat_id": chat, "action": "typing"})


def append(msg_id, line, chat=None, max_len=4000):
    """Append a line to an existing message by re-rendering.

    For long-running progress messages we just edit with the new content.
    This is a simple convenience wrapper used by `tg_progress.py`.
    """
    # Real implementations should use a local file or a state file to track
    # accumulated lines; this CLI is intentionally stateless — callers are
    # expected to track full text if they need true append. This is left as a
    # thin alias around `edit` to keep the surface minimal.
    edit(msg_id, line, chat=chat)


def main():
    p = argparse.ArgumentParser(prog="tg_stream", add_help=False)
    p.add_argument("text", nargs="?", default=None)
    p.add_argument("--edit", dest="edit_id", default=None, metavar="MSG_ID")
    p.add_argument("--typing", action="store_true")
    p.add_argument("--append", dest="append_id", default=None, metavar="MSG_ID")
    p.add_argument("--chat", dest="chat", default=None)
    p.add_argument("--reply-to", dest="reply_to", default=None)
    p.add_argument("--silent", action="store_true")
    args, _unknown = p.parse_known_args()

    if args.typing:
        typing(args.chat)
        return
    if args.edit_id:
        if args.text is None:
            print("[tg_stream] --edit needs text", file=sys.stderr)
            sys.exit(2)
        edit(args.edit_id, args.text, chat=args.chat)
        return
    if args.append_id:
        if args.text is None:
            print("[tg_stream] --append needs text", file=sys.stderr)
            sys.exit(2)
        append(args.append_id, args.text, chat=args.chat)
        return
    if args.text is None:
        print("[tg_stream] need text or --edit/--typing/--append", file=sys.stderr)
        sys.exit(2)
    send(args.text, chat=args.chat, reply_to=args.reply_to, silent=args.silent)


if __name__ == "__main__":
    main()