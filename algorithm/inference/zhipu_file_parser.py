#!/usr/bin/env python3
"""Zhipu file-parser (Prime / Expert / Lite).

Source: docs.bigmodel.cn/cn/guide/tools/file-parser
Endpoint: POST /v4/files/parser/create   (returns task_id, async)
          GET  /v4/files/parser/result/{task_id}/{format_type} (poll until done)

三档服务:
  - Prime  : PDF/DOC/XLS/PPT/PNG/JPG... 输出图片 + Markdown + JSON; 0.12 元/页
  - Expert : 仅 PDF, 图片 + Markdown; 0.012 元/页 (限时 6 折)
  - Lite   : 仅纯文本输出, 当前免费

输出 URL 24h 有效, 必须立即下载.

用途: via54algo 的 `accept_pdf` / `accept_image` worker 兜底 (主路径仍是
senseOCR + mmx vision); algorithm_router 可在 tier<2 时降级到这里.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Literal, Optional

from .zhipu_chat import (
    ZhipuAuthError, ZhipuChatError, ZhipuTransientError, is_configured,
)

BASE_URL = os.environ.get("ZHIPU_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
API_KEY = os.environ.get("ZHIPU_API_KEY", "")
POLL_INTERVAL_SEC = 3
POLL_TIMEOUT_SEC = 300  # 5 min

ToolType = Literal["prime", "expert", "lite"]
VALID_TOOLS: tuple = ("prime", "expert", "lite")
FormatType = Literal["html", "json", "markdown", "text"]


def create_task(
    *,
    file_path: str,
    tool_type: ToolType = "lite",
    file_type: Optional[str] = None,
    timeout_sec: int = 30,
) -> str:
    """上传文件并创建解析任务; 返回 task_id.

    tool_type: 'prime' | 'expert' | 'lite'
    file_type: 可选 hint ('pdf'/'docx'/'xlsx'/'png'/...); 不传则后端按扩展名猜.
    """
    if tool_type not in VALID_TOOLS:
        raise ZhipuChatError(f"invalid tool_type={tool_type!r}")
    if not is_configured():
        raise ZhipuAuthError("ZHIPU_API_KEY not set")

    fp = Path(file_path)
    if not fp.is_file():
        raise ZhipuChatError(f"file not found: {file_path}")

    # multipart/form-data — 用 stdlib 实现 (不依赖 requests)
    boundary = f"----v54a{int(time.time()*1e6)}"
    body = _build_multipart(boundary, fp, tool_type, file_type)
    req = urllib.request.Request(
        url=f"{BASE_URL.rstrip('/')}/files/parser/create",
        data=body,
        method="POST",
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {API_KEY}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.getcode() or 200
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        status = e.code

    if status in (401, 402):
        raise ZhipuAuthError(f"HTTP {status}: {raw[:200]}")
    if status == 429 or 500 <= status < 600:
        raise ZhipuTransientError(f"HTTP {status}: {raw[:200]}")
    if status >= 400:
        raise ZhipuChatError(f"HTTP {status}: {raw[:200]}")

    data = json.loads(raw)
    task_id = data.get("id") or data.get("task_id")
    if not task_id:
        raise ZhipuChatError(f"no task_id in response: {data}")
    return task_id


def get_result(
    task_id: str,
    *,
    format_type: FormatType = "markdown",
    timeout_sec: int = POLL_TIMEOUT_SEC,
    poll_interval: int = POLL_INTERVAL_SEC,
) -> Dict[str, Any]:
    """轮询直到任务完成; 返回完整 response (含 result_url / status).

    result URL 24h 有效; 调用方负责立即下载.
    """
    if not is_configured():
        raise ZhipuAuthError("ZHIPU_API_KEY not set")
    if format_type not in ("html", "json", "markdown", "text"):
        raise ZhipuChatError(f"invalid format_type={format_type!r}")

    url = f"{BASE_URL.rstrip('/')}/files/parser/result/{task_id}/{format_type}"
    headers = {"Authorization": f"Bearer {API_KEY}"}
    deadline = time.time() + timeout_sec
    last = None
    while time.time() < deadline:
        req = urllib.request.Request(url=url, method="GET", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                status = resp.getcode() or 200
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            status = e.code
        if status in (401, 402):
            raise ZhipuAuthError(f"HTTP {status}: {raw[:200]}")
        if status == 429 or 500 <= status < 600:
            raise ZhipuTransientError(f"HTTP {status}: {raw[:200]}")
        if status >= 400:
            raise ZhipuChatError(f"HTTP {status}: {raw[:200]}")
        last = json.loads(raw)
        # 终态: 'success' / 'failed' / 'expired'
        state = (last.get("status") or last.get("state") or "").lower()
        if state in ("success", "completed", "done"):
            return last
        if state in ("failed", "error", "expired"):
            raise ZhipuChatError(f"parser task {task_id} {state}: {last}")
        time.sleep(poll_interval)
    raise ZhipuTransientError(
        f"parser task {task_id} did not finish in {timeout_sec}s; last={last}"
    )


def download_result(url: str, save_to: str, timeout_sec: int = 60) -> str:
    """下载 result_url 内容; 返回保存路径. URL 24h 有效."""
    save_path = Path(save_to)
    save_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(url, timeout=timeout_sec) as resp:
            data = resp.read()
    except urllib.error.URLError as e:
        raise ZhipuTransientError(f"download failed: {e}") from e
    save_path.write_bytes(data)
    return str(save_path)


def parse_file(
    file_path: str,
    *,
    tool_type: ToolType = "lite",
    format_type: FormatType = "markdown",
    save_to: Optional[str] = None,
) -> Dict[str, Any]:
    """一站式: create → poll → (optional) download. Returns final response."""
    task_id = create_task(file_path=file_path, tool_type=tool_type)
    result = get_result(task_id, format_type=format_type)
    if save_to:
        url = result.get("result_url") or result.get("url") or result.get("download_url")
        if url:
            download_result(url, save_to)
            result["_saved_to"] = save_to
    result["_task_id"] = task_id
    result["_tool_type"] = tool_type
    result["_format_type"] = format_type
    return result


def _build_multipart(
    boundary: str, fp: Path, tool_type: str, file_type: Optional[str],
) -> bytes:
    """手搓 multipart/form-data — 不依赖第三方库."""
    def part(name: str, value: str) -> bytes:
        return (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"{name}\"\r\n\r\n"
            f"{value}\r\n"
        ).encode("utf-8")

    body = b""
    body += part("tool_type", tool_type)
    if file_type:
        body += part("file_type", file_type)
    # file 字段
    body += (
        f"--{boundary}\r\n"
        f"Content-Disposition: form-data; name=\"file\"; filename=\"{fp.name}\"\r\n"
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode("utf-8")
    body += fp.read_bytes()
    body += b"\r\n"
    body += f"--{boundary}--\r\n".encode("utf-8")
    return body


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["health", "parse"])
    p.add_argument("file", nargs="?")
    p.add_argument("--tool", default="lite", choices=VALID_TOOLS)
    p.add_argument("--format", default="markdown", choices=("html", "json", "markdown", "text"))
    p.add_argument("--save-to")
    args = p.parse_args()
    if args.cmd == "health":
        print(json.dumps({
            "provider": "zhipu-file-parser",
            "base_url": BASE_URL,
            "api_key_set": is_configured(),
            "tools": VALID_TOOLS,
        }, indent=2, ensure_ascii=False))
        raise SystemExit(0)
    if not args.file:
        print("usage: zhipu_file_parser.py parse <file> [--tool lite] [--format markdown] [--save-to out.md]")
        raise SystemExit(1)
    out = parse_file(
        args.file,
        tool_type=args.tool,
        format_type=args.format,
        save_to=args.save_to,
    )
    print(json.dumps(out, indent=2, ensure_ascii=False))
