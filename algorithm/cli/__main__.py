#!/usr/bin/env python3
"""via54algo CLI entrypoint — `python -m algorithm.cli <subcmd> [args]`.

顶层入口. 现在包含:
  llm          LLM provider 配置 (list/use/test/health/add/chain/registry/docs)
  configure    [A] 引导式 CLI 配置向导 (借鉴 openclaw `configure`)
  config-tui   [B] 全屏 TUI 表单 (借鉴 hermes schema-driven AutoField)
  webui        [C] 轻量 Web 配置界面 (借鉴 openclaw Control UI / hermes Web)
  doctor       系统健康检查 (Telegram / Redis / Pi CLI / fallback chain)
  version      打印版本
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent.parent


def main(argv=None) -> int:
    # 初始化顶层 ArgumentParser (Initialize top-level ArgumentParser)
    parser = argparse.ArgumentParser(
        prog="via54algo",
        description="via54algo CLI — 顶层命令入口 (algorithm 子系统)",
    )
    parser.add_argument("--repo-root", action="store_true",
                        help="print repo root path and exit")
    sub = parser.add_subparsers(dest="subcmd")

    if argv is None:
        argv = sys.argv[1:]

    # 如果有 --repo-root 参数，打印仓库根目录路径并退出 (Print repo root and exit)
    if "--repo-root" in argv:
        print(_REPO_ROOT)
        return 0

    # 注册各个子命令解析器 (Register parser for each subcommand)
    sub.add_parser("version", help="print version")
    sub.add_parser("doctor", help="system health check (llm / redis / pi / telegram)")
    sub.add_parser("configure", help="[A] 引导式 CLI 配置向导 (借鉴 openclaw)")
    sub.add_parser("config-tui", help="[B] 全屏 TUI 表单 (借鉴 hermes schema-driven)")
    sub.add_parser("webui", help="[C] 轻量 Web 配置界面 (借鉴 openclaw Control UI)")

    # 双平台（MiniMax 与 Zhipu BigModel）集成子命令 (Dual-platform integration subcommand)
    sp_dp = sub.add_parser("dual-platform",
                           help="双平台 AI 工具链集成 (MiniMax + Zhipu BigModel)")
    sp_dp.add_argument("dp_args", nargs=argparse.REMAINDER,
                       help="透传给 `via54algo dual-platform` 的子命令 (list/health/fetch/integrate/...)")

    sp_llm = sub.add_parser("llm", help="LLM provider 配置")
    sp_llm.add_argument("llm_args", nargs=argparse.REMAINDER,
                        help="透传给 `via54algo llm` 的子命令")

    args, unknown = parser.parse_known_args(argv)

    if args.subcmd == "version":
        import importlib
        ver_mod = importlib.import_module("algorithm.cli.version")
        print(f"via54algo {ver_mod.__version__}")
        return 0

    if args.subcmd == "doctor":
        return _cmd_doctor()

    if args.subcmd == "llm":
        from algorithm.cli.llm_admin import main as llm_main  # type: ignore
        return llm_main(args.llm_args or unknown)

    if args.subcmd == "configure":
        from algorithm.cli.configure import main as cfg_main  # type: ignore
        return cfg_main(unknown or [])

    if args.subcmd == "config-tui":
        from algorithm.cli.config_tui import main as tui_main  # type: ignore
        return tui_main(unknown or [])

    if args.subcmd == "webui":
        from algorithm.cli.webui import main as webui_main  # type: ignore
        return webui_main(unknown or [])

    if args.subcmd == "dual-platform":
        from algorithm.cli.dual_platform import main as dp_main  # type: ignore
        return dp_main(args.dp_args or unknown)

    parser.print_help()
    return 1


def _cmd_doctor() -> int:
    """Quick health probe — extend as needed."""
    import shutil, subprocess
    print("via54algo doctor — quick health probe")
    print(f"  repo: {_REPO_ROOT}")
    # pi binary
    pi = shutil.which("pi")
    print(f"  pi:   {'✓ ' + pi if pi else '✗ NOT FOUND'}")
    # redis
    try:
        r = subprocess.run(["redis-cli", "ping"], capture_output=True, text=True, timeout=3)
        ok = r.returncode == 0 and "PONG" in r.stdout
        print(f"  redis: {'✓ PONG' if ok else '✗ ' + r.stdout.strip() or r.stderr.strip()}")
    except Exception as e:
        print(f"  redis: ✗ {e}")
    # python
    print(f"  py:   {sys.version.split()[0]}")
    # fallback chain
    try:
        sys.path.insert(0, str(_REPO_ROOT / "algorithm" / "workers"))
        import provider_adapter as _pa  # type: ignore
        n = len(_pa.list_providers())
        print(f"  llm:  ✓ registry loaded ({n} providers)")
    except Exception as e:
        print(f"  llm:  ✗ {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())