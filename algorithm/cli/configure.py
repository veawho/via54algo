#!/usr/bin/env python3
"""via54algo configure — 借鉴 openclaw `configure` 的引导式 wizard.

用法:
  via54algo configure                # 跑全部 section
  via54algo configure llm            # 只跑 llm section
  via54algo configure llm,service    # 跑多个
  via54algo configure --show         # 只显示当前配置, 不进入引导
  via54algo configure --show llm     # 只显示某 section

特点:
  - 每字段显示 当前值 / 默认值 / 帮助, 一行 enter 保留当前值
  - secret 字段默认不回显, 提供 "show" 选项
  - 写完一个 section 就落盘到正确文件 (.env / yaml / pi settings)
  - 永远不动 fallback_chain (铁律)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _config_schema import (  # type: ignore
    SECTIONS, Section, Field, load_current, apply_change, _all_env_sources,
)


# ---------------------------------------------------------------------------
# Pretty printers (ANSI; 复用 llm_admin 的色彩逻辑)
# ---------------------------------------------------------------------------

def _c(s: str, code: str) -> str:
    if not sys.stdout.isatty():
        return s
    return f"\033[{code}m{s}\033[0m"


def G(s: str) -> str: return _c(s, "32")
def R(s: str) -> str: return _c(s, "31")
def Y(s: str) -> str: return _c(s, "33")
def B(s: str) -> str: return _c(s, "1")
def D(s: str) -> str: return _c(s, "2")
def CY(s: str) -> str: return _c(s, "36")


def _prompt_str(label: str, default: str, help_text: str = "") -> str:
    """Plain input with default shown."""
    if default:
        prompt = f"  {label} [{D(default)}]: "
    else:
        prompt = f"  {label}: "
    try:
        val = input(prompt).strip()
    except EOFError:
        val = ""
    return val or default


def _prompt_secret(label: str, current: str, help_text: str = "") -> str:
    """Secret: try prompt_toolkit, fallback to plain input."""
    masked = "*" * min(len(current), 12) if current else "(empty)"
    hint = f" [{masked}, enter 保留]" if current else f" [{D('empty, enter 设置')}]"
    print(f"  {label}{D(hint)}")
    if help_text:
        print(f"    {D(help_text)}")
    secret_hint = D("(输入 'show' 显示当前值 / 'skip' 跳过 / 直接回车保留)")
    print(f"    {secret_hint}")
    try:
        raw = input(f"  > ").strip()
    except EOFError:
        raw = ""
    if raw == "" or raw.lower() == "skip":
        return current
    if raw.lower() == "show":
        empty_marker = D('(empty)')
        print(f"    {Y('current:')} {current or empty_marker}")
        try:
            raw = input(f"  > ").strip()
        except EOFError:
            raw = ""
        if raw == "" or raw.lower() == "skip":
            return current
    return raw


def _prompt_bool(label: str, current: str) -> str:
    cur_bool = str(current).lower() in ("1", "true", "yes", "on")
    hint = "Y/n" if cur_bool else "y/N"
    raw = input(f"  {label} [{hint}]: ").strip().lower()
    if raw == "":
        return "true" if cur_bool else "false"
    return "true" if raw in ("y", "yes", "1", "true") else "false"


def _prompt_int(label: str, current: str) -> str:
    raw = _prompt_str(label, current)
    if raw == current:
        return current
    try:
        return str(int(raw))
    except ValueError:
        print(f"    {R('invalid int, keep current')} {current}")
        return current


def _prompt_choice(label: str, current: str, choices: List[str]) -> str:
    if not choices:
        return _prompt_str(label, current)
    print(f"  {label} [{D(current)}]")
    for i, c in enumerate(choices, 1):
        marker = "→" if c == current else " "
        print(f"    {D(marker)} [{i}] {c}")
    raw = input(f"    choose [1-{len(choices)}] (enter 保留): ").strip()
    if raw == "":
        return current
    try:
        idx = int(raw)
        if 1 <= idx <= len(choices):
            return choices[idx - 1]
    except ValueError:
        pass
    if raw in choices:
        return raw
    print(f"    {R('invalid, keep current')} {current}")
    return current


def prompt_field(f: Field, current: str) -> str:
    if f.help:
        print(f"    {D(f.help)}")
    if f.kind == "secret":
        return _prompt_secret(f.label, current, f.help)
    if f.kind == "bool":
        return _prompt_bool(f.label, current)
    if f.kind == "int":
        return _prompt_int(f.label, current)
    if f.kind == "choice":
        choices = f.choices_callable() if f.choices_callable else f.choices
        return _prompt_choice(f.label, current, choices)
    return _prompt_str(f.label, current)


# ---------------------------------------------------------------------------
# Show current (read-only mode)
# ---------------------------------------------------------------------------

def show_section(sec: Section, current: Dict[str, str]) -> None:
    print(f"\n{B(CY(sec.icon) + ' ' + sec.title)}")
    print(f"  {D(sec.description)}")
    groups: Dict[str, List[Field]] = {}
    for f in sec.fields:
        groups.setdefault(f.group, []).append(f)
    for gname, fs in groups.items():
        print(f"  {D('──')} {B(gname)}")
        for f in fs:
            val = current.get(f.key, "") or D("(unset)")
            shown = val
            if f.kind == "secret" and val and not val.startswith("("):
                shown = "*" * min(len(val), 12) + D(f"  ({len(val)} chars)")
            print(f"    {f.label:<28} {shown}")


def cmd_show(args: argparse.Namespace) -> int:
    cur = load_current()
    if args.sections:
        names = [n.strip() for n in ",".join(args.sections).split(",") if n.strip()]
        for n in names:
            sec = next((s for s in SECTIONS if s.name == n), None)
            if not sec:
                print(f"{R('unknown section:')} {n}")
                continue
            show_section(sec, cur.get(n, {}))
        return 0
    for sec in SECTIONS:
        show_section(sec, cur.get(sec.name, {}))
    return 0


# ---------------------------------------------------------------------------
# Wizard (interactive)
# ---------------------------------------------------------------------------

def run_section(sec: Section, current: Dict[str, str]) -> int:
    print(f"\n{B(CY(sec.icon) + ' ' + sec.title)}")
    print(f"  {D(sec.description)}")
    print(f"  {D('(空行 = 保留当前值, 输入 q 跳过本 section)')}")
    groups: Dict[str, List[Field]] = {}
    for f in sec.fields:
        groups.setdefault(f.group, []).append(f)
    changed = 0
    for gname, fs in groups.items():
        print(f"\n  {B('── ' + gname + ' ──')}")
        for f in fs:
            cur_val = current.get(f.key, "") or ""
            new_val = prompt_field(f, cur_val)
            if new_val != cur_val:
                actions = apply_change(sec.name, f.key, new_val)
                for path, act in actions.items():
                    print(f"    {G('✓')} {Path(path).name}: {act}")
                changed += 1
    if changed == 0:
        print(f"  {D('(no changes)')}")
    else:
        print(f"\n  {G(f'{changed} field(s) saved.')}")
        print(f"  {Y('提示: 涉及 default provider/model 或 API key 的改动需要重启宿主服务生效.')}")
        print(f"  {Y('      本 CLI 不允许自行重启服务 → 请人工执行 systemctl restart algorithm-telegram-bot')}")
    return 0


def cmd_wizard(args: argparse.Namespace) -> int:
    cur = load_current()
    sections = SECTIONS
    if args.sections:
        names = [n.strip() for n in ",".join(args.sections).split(",") if n.strip()]
        sections = [s for s in SECTIONS if s.name in names]
        if not sections:
            print(f"{R('no valid sections')}")
            return 1
    print(B(CY("via54algo configure")) + f" {D('— 引导式配置向导')}")
    print(D("(借鉴 openclaw `configure` / hermes CLI yaml 文档式注释)"))
    for sec in sections:
        run_section(sec, cur.get(sec.name, {}))
    return 0


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="via54algo configure",
        description="引导式配置向导 (LLM / Telegram / 宿主服务)",
    )
    sp = p.add_subparsers(dest="mode")

    sp_w = sp.add_parser("wizard", help="run wizard (default)")
    sp_w.add_argument("sections", nargs="*", help="section 列表 (llm / telegram / service)")

    sp_s = sp.add_parser("show", help="只读显示当前配置")
    sp_s.add_argument("sections", nargs="*", help="section 列表, 默认全部")

    return p


def main(argv: Optional[List[str]] = None) -> int:
    # 支持不带子命令: via54algo configure llm
    if argv and argv[0] in ("wizard", "show"):
        parser = build_parser()
    else:
        # 默认 wizard
        parser = argparse.ArgumentParser(
            prog="via54algo configure",
            description="引导式配置向导 (LLM / Telegram / 宿主服务)",
        )
        parser.add_argument("--show", action="store_true",
                            help="只显示当前配置, 不进入引导")
        parser.add_argument("sections", nargs="*",
                            help="section 列表 (llm / telegram / service)")
        ns = parser.parse_args(argv)
        if ns.show:
            return cmd_show(argparse.Namespace(sections=ns.sections))
        return cmd_wizard(argparse.Namespace(sections=ns.sections))

    ns = parser.parse_args(argv)
    if ns.mode == "show":
        return cmd_show(ns)
    return cmd_wizard(ns)


if __name__ == "__main__":
    sys.exit(main())
