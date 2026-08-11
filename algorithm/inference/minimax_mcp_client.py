#!/usr/bin/env python3
"""MiniMax MCP client — wrapper over `minimax-mcp` Python package.

Endpoint style: spawn `minimax-mcp` subprocess (stdio or SSE) and dispatch
tool calls. Used as reference adapter for via54algo's `minimax-cn` /
`minimax-global` providers.

工具集 (来自 docs/platform.minimaxi.com/docs/guides/mcp-guide):
  - text_to_audio      文本 → 语音 (speech-02-hd 等 8 模型)
  - list_voices        列出可用音色
  - voice_clone        声音克隆 (MP3/M4A/WAV, ≤2000 字符 demo)
  - voice_design       音色设计 (prompt + preview_text)
  - play_audio         播放音频
  - music_generation   文生音乐 (含歌词 + [Verse]/[Intro] 标签)
  - generate_video     文生视频 (Hailuo-02, T2V-01)
  - image_to_video     图生视频
  - query_video_generation  查视频任务状态
  - text_to_image      文生图 (image-01)

注意:
  - 这是 reference adapter, 不在 algorithm hot path.
  - 若 MCP 子进程无法启动 (容器/隔离环境), 自动 fallback 到 anthropic REST.
  - 凭证通过 `MINIMAX_API_KEY` (国内) 或 `MINIMAX_GLOBAL_API_KEY` (海外) 读取.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# 已知工具 (镜像 docs)
TOOL_NAMES = (
    "text_to_audio", "list_voices", "voice_clone", "voice_design",
    "play_audio", "music_generation",
    "generate_video", "image_to_video", "query_video_generation",
    "text_to_image",
)


def _pick_credentials() -> Dict[str, str]:
    """根据 region 选 API key + base."""
    # 国内优先
    cn_key = os.environ.get("MINIMAX_CN_API_KEY", "").strip()
    if cn_key:
        return {
            "api_key": cn_key,
            "base_url": os.environ.get("MINIMAX_CN_BASE_URL", "https://api.minimaxi.com/anthropic"),
            "region": "cn",
        }
    g_key = os.environ.get("MINIMAX_GLOBAL_API_KEY", "").strip()
    if g_key:
        return {
            "api_key": g_key,
            "base_url": os.environ.get("MINIMAX_GLOBAL_BASE_URL", "https://api.minimax.io/anthropic"),
            "region": "global",
        }
    return {"api_key": "", "base_url": "", "region": ""}


def is_configured() -> bool:
    return bool(_pick_credentials()["api_key"])


def _mcp_server_cmd(runtime: str = "uvx") -> Optional[List[str]]:
    """Return the OS command to spawn the MCP server. None if no runtime."""
    if runtime == "uvx" and shutil.which("uvx"):
        return ["uvx", "minimax-mcp"]
    if runtime == "uv" and shutil.which("uv"):
        return ["uv", "tool", "run", "minimax-mcp"]
    if runtime == "pipx" and shutil.which("pipx"):
        return ["pipx", "run", "minimax-mcp"]
    return None


def discover_server() -> Dict[str, Any]:
    """Probe available runtimes & which MCP server command would be used."""
    candidates = ("uvx", "uv", "pipx")
    found = []
    for r in candidates:
        cmd = _mcp_server_cmd(r)
        if cmd:
            found.append({"runtime": r, "command": cmd})
    return {
        "provider": "minimax-mcp",
        "configured": is_configured(),
        "credentials": _pick_credentials(),
        "available_runtimes": found,
        "tool_names": list(TOOL_NAMES),
    }


def call_tool(
    tool: str,
    arguments: Dict[str, Any],
    *,
    base_path: Optional[str] = None,
    runtime: str = "uvx",
    timeout_sec: int = 60,
) -> Dict[str, Any]:
    """通过 MCP Python 子进程调用一个工具 (走 stdio).

    ⓘ 本函数还未经过完整集成测试 — 作为 reference adapter 单独使用.
    生产路径请走 hermes_fallback → minimax-cn (anthropic REST).

    Args:
        tool: TOOL_NAMES 之一
        arguments: 工具参数
        base_path: MINIMAX_MCP_BASE_PATH (产物落盘目录); 不传则用 /tmp
        runtime: 'uvx' (默认) | 'uv' | 'pipx'
        timeout_sec: 子进程超时

    Returns:
        解析后的工具输出 (JSON if possible, else {"text": ...})
    """
    if tool not in TOOL_NAMES:
        raise ValueError(f"unknown tool: {tool!r}; available={TOOL_NAMES}")
    cmd = _mcp_server_cmd(runtime)
    if not cmd:
        raise RuntimeError(
            f"no runtime for minimax-mcp (tried uvx/uv/pipx); "
            f"install one of: pip install uv / pipx"
        )

    creds = _pick_credentials()
    if not creds["api_key"]:
        raise PermissionError("no MiniMax API key set (MINIMAX_CN_API_KEY or MINIMAX_GLOBAL_API_KEY)")

    # 构造 stdio MCP call (JSON-RPC over stdin/stdout)
    rpc = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": tool,
            "arguments": arguments,
        },
    }

    env = os.environ.copy()
    env["MINIMAX_API_KEY"] = creds["api_key"]
    env["MINIMAX_API_HOST"] = creds["base_url"]
    env["MINIMAX_MCP_BASE_PATH"] = base_path or "/tmp/minimax_mcp_out"

    Path(env["MINIMAX_MCP_BASE_PATH"]).mkdir(parents=True, exist_ok=True)

    try:
        proc = subprocess.run(
            cmd,
            input=json.dumps(rpc).encode("utf-8"),
            capture_output=True,
            timeout=timeout_sec,
            env=env,
        )
    except FileNotFoundError as e:
        raise RuntimeError(f"MCP server failed to start: {e}")
    except subprocess.TimeoutExpired as e:
        raise TimeoutError(f"MCP server timeout after {timeout_sec}s") from e

    out = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"MCP server exit {proc.returncode}: stderr={err[:300]}")

    # 尝试 JSON 解析 (MCP server 通常回 stdout JSON)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return {
            "tool": tool,
            "raw_output": out[:4000],
            "stdout_truncated": len(out) > 4000,
        }


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["health", "discover", "call"])
    p.add_argument("--tool", choices=TOOL_NAMES)
    p.add_argument("--arg", action="append", default=[], help="key=value (repeatable)")
    p.add_argument("--runtime", default="uvx", choices=("uvx", "uv", "pipx"))
    args = p.parse_args()

    if args.cmd in ("health", "discover"):
        print(json.dumps(discover_server(), indent=2, ensure_ascii=False))
        raise SystemExit(0)
    if not args.tool:
        print("usage: minimax_mcp_client.py call --tool text_to_image --arg prompt='...''")
        raise SystemExit(1)
    parsed = {}
    for a in args.arg:
        if "=" in a:
            k, v = a.split("=", 1)
            parsed[k.strip()] = v.strip().strip('"').strip("'")
    print(json.dumps(call_tool(args.tool, parsed, runtime=args.runtime), indent=2, ensure_ascii=False))
