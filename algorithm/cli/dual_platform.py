#!/usr/bin/env python3
"""`via54algo dual-platform <subcmd>` — 双平台文档抓取 / 集成 / 健康命令.

Sub-commands:
  list                 列出 18 文档 (raw_txt/)
  health               hermes skill + 本地缓存健康检查
  fetch <url>          单 URL 增量抓取 (透传 hermes fetch_one.py)
  fetch --all          全量回抓 (从 INDEX.md)
  integrate            重集成 (从 raw_txt/ 重生成 INTEGRATED_REFERENCE.md)
  ad-hoc zhipu-chat    调 zhipu_chat.chat_simple (需 ZHIPU_API_KEY)
  ad-hoc zhipu-parse   调 zhipu_file_parser.parse_file (需 ZHIPU_API_KEY)
  ad-hoc minimax-mcp   调 minimax_mcp_client.discover_server / call_tool

本模块是 thin wrapper — 重活都在 hermes skill / 适配器 module 内.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import List, Optional

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DUAL_DIR = _REPO_ROOT / "docs" / "llm" / "dual-platform"


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--raw-html", action="store_true",
                        help="also save raw HTML alongside extracted text")


def _cmd_list(args) -> int:
    """列出 18 抓取的文档."""
    from algorithm.inference import dual_platform_skill_loader as dp
    print(f"# dual-platform local cache ({dp.LOCAL_RAW_TXT_DIR})")
    if not dp.LOCAL_RAW_TXT_DIR.is_dir():
        print("(local cache missing — run `make dual-platform-fetch` first)")
        return 1
    files = sorted(dp.LOCAL_RAW_TXT_DIR.glob("*.txt"))
    print(f"# total: {len(files)} files\n")
    for i, fp in enumerate(files, 1):
        size = fp.stat().st_size
        print(f"  [{i:2d}] {size:>6d}B  {fp.name}")
    return 0


def _cmd_health(args) -> int:
    """两个维度的健康检查: hermes skill + 本地缓存."""
    from algorithm.inference import dual_platform_skill_loader as dp
    from algorithm.inference import zhipu_chat
    from algorithm.inference import minimax_mcp_client

    print("# dual-platform overall health\n")
    print("## 1. hermes skill (SSOT for fetch/integrate scripts)")
    h = dp.health()
    print(f"  hermes skill available : {h['hermes_skill_available']}")
    print(f"  hermes skill path      : {h['hermes_skill_path']}")
    print(f"  local cache present    : {h['local_cache_present']}")
    print(f"  raw_txt count          : {h['raw_txt_count']}")
    print(f"  integrated_ref bytes   : {h['integrated_ref_bytes']}")

    print("\n## 2. Zhipu chat (provider: zhipu)")
    zp = zhipu_chat.health_probe()
    print(f"  base_url       : {zp['base_url']}")
    print(f"  api_key_set    : {zp['api_key_set']}  {'✓' if zp['api_key_set'] else '(set ZHIPU_API_KEY to enable)'}")
    print(f"  default model  : {zp['model']}")

    print("\n## 3. Zhipu file-parser")
    print(f"  base_url       : {zhipu_chat.BASE_URL}  (shared)")
    print(f"  api_key_set    : {zhipu_chat.is_configured()}")

    print("\n## 4. MiniMax MCP client")
    mm = minimax_mcp_client.discover_server()
    print(f"  configured     : {mm['configured']}")
    if mm["credentials"]:
        c = mm["credentials"]
        print(f"  region         : {c.get('region')}  base: {c.get('base_url')}")
    print(f"  available runtimes:")
    for r in mm["available_runtimes"]:
        print(f"    - {r['runtime']}: {' '.join(r['command'])}")
    print(f"  tool count     : {len(mm['tool_names'])}")

    overall_ok = h["hermes_skill_available"] and h["local_cache_present"]
    print(f"\n# overall: {'✓ OK' if overall_ok else '✗ BROKEN'}")
    return 0 if overall_ok else 1


def _cmd_fetch(args) -> int:
    """单 URL 增量抓取 (优先用 hermes skill)."""
    if not args.urls:
        print("usage: via54algo dual-platform fetch <url> [--raw-html]")
        return 1
    from algorithm.inference import dual_platform_skill_loader as dp
    for u in args.urls:
        print(f"# fetching {u}")
        try:
            r = dp.fetch_one(u, raw_html=args.raw_html)
            ok = r.get("ok")
            text_len = len(r.get("text") or "")
            html_len = len(r.get("html") or "")
            print(f"  ok={ok}  text={text_len}B  html={html_len}B")
            if not ok:
                err = r.get("error") or f"status={r.get('status')}"
                print(f"  err: {err[:200]}")
                return 2
        except Exception as e:
            print(f"  raised: {e}")
            return 3
    return 0


def _cmd_fetch_all(args) -> int:
    """全量回抓 (从 INDEX.md 自动读取 18 URL)."""
    print("# fetch-all from INDEX.md")
    from algorithm.inference import dual_platform_skill_loader as dp
    # 通过 hermes skill 重新全量抓 (回 base URL)
    if not dp.is_hermes_skill_available():
        print(f"✗ hermes skill missing: {dp.HERMES_SKILL_DIR}")
        return 1
    # 委托给 hermes integrate.py (它内置 fetch + integrate 流)
    try:
        out = dp.integrate(raw_dir=dp.LOCAL_RAW_TXT_DIR, out_path=dp.LOCAL_INTEGRATED_REF)
        print(json.dumps(out, ensure_ascii=False, indent=2)[:600])
        return 0
    except Exception as e:
        print(f"✗ integrate failed: {e}")
        return 2


def _cmd_integrate(args) -> int:
    """从 raw_txt/ 重生成 INTEGRATED_REFERENCE.md."""
    from algorithm.inference import dual_platform_skill_loader as dp
    if not dp.is_hermes_skill_available():
        print(f"✗ hermes skill missing: {dp.HERMES_SKILL_DIR}")
        return 1
    try:
        out = dp.integrate()
        print(json.dumps(out, indent=2, ensure_ascii=False)[:1200])
        return 0
    except Exception as e:
        print(f"✗ integrate failed: {e}")
        return 2


def _cmd_adhoc(args) -> int:
    """ad-hoc 调用适配器 (无需注册到 router)."""
    from algorithm.inference import dual_platform_skill_loader as dp
    if args.target == "zhipu-chat":
        from algorithm.inference import zhipu_chat
        if not zhipu_chat.is_configured():
            print("✗ ZHIPU_API_KEY not set")
            return 2
        prompt = " ".join(args.prompt) or "你好, 用 30 字内介绍 GLM-5.2"
        print(zhipu_chat.chat_simple(prompt, model=args.model or "glm-5.2"))
        return 0
    if args.target == "zhipu-parse":
        from algorithm.inference import zhipu_file_parser
        if not zhipu_file_parser.is_configured():
            print("✗ ZHIPU_API_KEY not set")
            return 2
        if not args.file:
            print("usage: ad-hoc zhipu-parse <file>")
            return 1
        out = zhipu_file_parser.parse_file(
            args.file,
            tool_type=args.tool or "lite",
            format_type=args.format or "markdown",
            save_to=args.save_to,
        )
        print(json.dumps(out, indent=2, ensure_ascii=False)[:2000])
        return 0
    if args.target == "minimax-mcp":
        from algorithm.inference import minimax_mcp_client
        if not minimax_mcp_client.is_configured():
            print("✗ MINIMAX_CN_API_KEY or MINIMAX_GLOBAL_API_KEY not set")
            return 2
        if args.tool:
            args_dict = {}
            for a in (args.kv or []):
                if "=" in a:
                    k, v = a.split("=", 1)
                    args_dict[k.strip()] = v.strip().strip('"').strip("'")
            out = minimax_mcp_client.call_tool(
                args.tool, args_dict, runtime=args.runtime or "uvx"
            )
            print(json.dumps(out, indent=2, ensure_ascii=False)[:3000])
            return 0
        print(json.dumps(minimax_mcp_client.discover_server(), indent=2, ensure_ascii=False))
        return 0
    print(f"unknown ad-hoc target: {args.target}")
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="via54algo dual-platform",
        description="双平台 AI 工具链集成 (MiniMax + Zhipu BigModel)",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_list = sub.add_parser("list", help="列出 18 抓取文档")
    p_list.set_defaults(func=_cmd_list)

    p_health = sub.add_parser("health", help="hermes skill + 本地缓存 + 适配器健康")
    p_health.set_defaults(func=_cmd_health)

    p_fetch = sub.add_parser("fetch", help="增量抓取单个 URL")
    p_fetch.add_argument("urls", nargs="+")
    _add_common(p_fetch)
    p_fetch.set_defaults(func=_cmd_fetch)

    p_fetch_all = sub.add_parser("fetch-all", help="全量回抓 (走 hermes integrate)")
    p_fetch_all.set_defaults(func=_cmd_fetch_all)

    p_int = sub.add_parser("integrate", help="从 raw_txt/ 重生成 INTEGRATED_REFERENCE.md")
    p_int.set_defaults(func=_cmd_integrate)

    p_adhoc = sub.add_parser("ad-hoc", help="ad-hoc 调用适配器 (zhipu-chat / zhipu-parse / minimax-mcp)")
    p_adhoc.add_argument("target", choices=("zhipu-chat", "zhipu-parse", "minimax-mcp"))
    p_adhoc.add_argument("prompt_or_file", nargs="*", help="prompt text or file path (target-specific)")
    p_adhoc.add_argument("--model", default="glm-5.2")
    p_adhoc.add_argument("--tool", help="(zhipu-parse: prime/expert/lite; minimax-mcp: tool name)")
    p_adhoc.add_argument("--format", default="markdown", choices=("html", "json", "markdown", "text"))
    p_adhoc.add_argument("--save-to")
    p_adhoc.add_argument("--runtime", choices=("uvx", "uv", "pipx"))
    p_adhoc.add_argument("--kv", action="append", default=[],
                         help="(minimax-mcp: tool args as key=value, repeatable)")
    # 适配器 arg 结构 (取 prompt_or_file 的别名以减少分支)
    p_adhoc.set_defaults(
        func=lambda a: _cmd_adhoc_compat(a, p_adhoc),
    )
    return parser


def _cmd_adhoc_compat(args, parser) -> int:
    """转发 prompt/file/kv 等位置参数."""
    if args.target == "zhipu-chat":
        args.prompt = args.prompt_or_file
    elif args.target == "zhipu-parse":
        args.file = (args.prompt_or_file or [None])[0]
    elif args.target == "minimax-mcp":
        # 没有 positional
        pass
    return _cmd_adhoc(args)


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
