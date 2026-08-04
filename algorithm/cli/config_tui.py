#!/usr/bin/env python3
"""via54algo config-tui — 全屏 TUI 表单 (借鉴 hermes schema-driven AutoField).

特点:
  - 左侧 section 列表 (Tab/方向键切换)
  - 右侧字段表单 (每字段: label + 当前值 + 帮助)
  - 选中字段回车进入编辑 (provider/choice 用下拉, secret 用 mask)
  - 底部快捷键: Ctrl-S 保存 / Ctrl-Q 退出 / Ctrl-R 重载
  - 全部基于 prompt_toolkit (不依赖 rich/textual)

用法:
  via54algo config-tui
  via54algo config-tui --section llm
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

_PT_ERR: object = None
try:
    from prompt_toolkit import Application
    from prompt_toolkit.formatted_text import FormattedText, HTML
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.layout import Layout, HSplit, VSplit, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.dimension import D
    from prompt_toolkit.styles import Style
    from prompt_toolkit.shortcuts import input_dialog, radiolist_dialog
    HAS_PT = True
except ImportError as e:
    HAS_PT = False
    _PT_ERR = e

from _config_schema import (  # type: ignore
    SECTIONS, Section, Field, load_current, apply_change,
)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

class State:
    def __init__(self) -> None:
        self.current_section_idx: int = 0
        self.current_field_idx: int = 0
        self.dirty: bool = False
        self.status_msg: str = "Ready. Enter 编辑字段, Ctrl-S 保存, Ctrl-Q 退出."
        self.status_color: str = "class:status"
        # editable buffers keyed by (section_name, field_key)
        self.edits: Dict[str, Dict[str, str]] = {}
        for sec in SECTIONS:
            self.edits[sec.name] = {}

    def reload(self) -> None:
        cur = load_current()
        for sec in SECTIONS:
            self.edits[sec.name] = dict(cur.get(sec.name, {}))
        self.dirty = False
        self.flash("Reloaded from disk.")

    def current_section(self) -> Section:
        return SECTIONS[self.current_section_idx]

    def current_field(self) -> Field:
        return self.current_section().fields[self.current_field_idx]

    def flash(self, msg: str, color: str = "class:status") -> None:
        self.status_msg = msg
        self.status_color = color


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------

def render_sidebar(state: State) -> FormattedText:
    out: List[Any] = []
    out.append(HTML(f"<title>via54algo config-tui</title>\n"))
    out.append(HTML("<dim>v0.5.0 — TUI 配置</dim>\n\n"))
    for i, sec in enumerate(SECTIONS):
        if i == state.current_section_idx:
            out.append(HTML(f"<bgblue> ▶ {sec.icon} <b>{sec.title}</b> </bgblue>\n"))
        else:
            out.append(HTML(f"   {sec.icon} {sec.title}\n"))
    out.append(HTML("\n<dim>↑↓ 切换 section</dim>\n"))
    out.append(HTML("<dim>Tab/↑↓ 字段</dim>\n"))
    out.append(HTML("<dim>Enter 编辑</dim>\n"))
    out.append(HTML("<dim>Ctrl-S 保存</dim>\n"))
    out.append(HTML("<dim>Ctrl-Q 退出</dim>\n"))
    if state.dirty:
        out.append(HTML("\n<ansiyellow>● unsaved changes</ansiyellow>\n"))
    else:
        out.append(HTML("\n<ansigreen>● saved</ansigreen>\n"))
    return FormattedText(out)


def render_main(state: State) -> FormattedText:
    sec = state.current_section()
    out: List[Any] = []
    out.append(HTML(f"<b>{sec.icon} {sec.title}</b>\n"))
    out.append(HTML(f"<dim>{sec.description}</dim>\n\n"))
    # group fields
    groups: Dict[str, List[Field]] = {}
    for f in sec.fields:
        groups.setdefault(f.group, []).append(f)
    fidx = 0
    for gname, fs in groups.items():
        out.append(HTML(f"<ansicyan>── {gname} ──</ansicyan>\n"))
        for f in fs:
            cur_val = state.edits[sec.name].get(f.key, "") or ""
            marker = "▶" if fidx == state.current_field_idx else " "
            if fidx == state.current_field_idx:
                out.append(HTML(f"<reverse> {marker} {f.label:<28} </reverse>"))
            else:
                out.append(HTML(f" {marker} {f.label:<28} "))
            # value
            if f.kind == "secret" and cur_val:
                shown = "*" * min(len(cur_val), 12) + f" ({len(cur_val)} chars)"
            elif cur_val:
                shown = cur_val
            else:
                shown = "<dim>(unset)</dim>"
            if cur_val:
                out.append(HTML(f"<ansigreen>{shown}</ansigreen>\n"))
            else:
                out.append(HTML(f"{shown}\n"))
            # help (only on focused field to avoid clutter)
            if fidx == state.current_field_idx and f.help:
                out.append(HTML(f"     <dim>{f.help}</dim>\n"))
            fidx += 1
        out.append(HTML("\n"))
    return FormattedText(out)


def render_status(state: State) -> FormattedText:
    return FormattedText([HTML(f"<{state.status_color}>{state.status_msg}</{state.status_color}>")])


# ---------------------------------------------------------------------------
# Main TUI loop
# ---------------------------------------------------------------------------

async def _tui_loop(state: State, initial_section: Optional[str] = None) -> None:
    if not HAS_PT:
        print(f"prompt_toolkit 未安装: {_PT_ERR}", file=sys.stderr)
        return

    state.reload()
    if initial_section:
        for i, s in enumerate(SECTIONS):
            if s.name == initial_section:
                state.current_section_idx = i
                break

    # Save action
    async def save():
        if not state.dirty:
            state.flash("Nothing to save.", "class:status.warn")
            return
        changes = 0
        for sec in SECTIONS:
            for key, val in state.edits[sec.name].items():
                # compare with on-disk value
                on_disk = load_current().get(sec.name, {}).get(key, "")
                if val != on_disk:
                    actions = apply_change(sec.name, key, val)
                    if actions and "error" not in actions:
                        changes += 1
        if changes:
            state.dirty = False
            state.flash(f"✓ Saved {changes} field(s). 重启宿主服务生效.", "class:status.ok")
        else:
            state.dirty = False
            state.flash("No effective changes.", "class:status")

    # Edit current field
    async def edit_current():
        f = state.current_field()
        sec = state.current_section()
        cur = state.edits[sec.name].get(f.key, "")
        new_val = ""
        try:
            if f.kind == "secret":
                # plain masked input via prompt_toolkit
                new_val = await input_dialog(
                    title=f"编辑 {f.label}",
                    text="(空 = 保留当前值)",
                    password=True,
                ).run_async()
                if new_val is None or new_val == "":
                    return
            elif f.kind == "choice":
                choices = f.choices_callable() if f.choices_callable else f.choices
                items = [(c, c) for c in (choices or [cur or "(none)"])]
                new_val = await radiolist_dialog(
                    title=f"选择 {f.label}",
                    text=f.help or "",
                    values=items,
                    default=cur or (choices[0] if choices else ""),
                ).run_async()
                if new_val is None:
                    return
            elif f.kind == "bool":
                from prompt_toolkit.shortcuts import yes_no_dialog
                new_val = "true" if await yes_no_dialog(
                    title=f"切换 {f.label}", text="").run_async() else "false"
            else:
                new_val = await input_dialog(
                    title=f"编辑 {f.label}",
                    text=f.help or "",
                ).run_async()
                if new_val is None:
                    return
        except Exception as e:
            state.flash(f"edit cancelled: {e}", "class:status.warn")
            return
        if new_val != cur:
            state.edits[sec.name][f.key] = new_val
            state.dirty = True
            state.flash(f"edited {f.label} (pending save)", "class:status.warn")

    # Key bindings
    kb = KeyBindings()

    @kb.add("q", "ctrl")
    def _(event):
        if state.dirty:
            async def _confirm():
                from prompt_toolkit.shortcuts import button_dialog
                res = await button_dialog(
                    title="未保存改动",
                    text="有未保存改动, 确定退出?",
                    buttons=[("取消", False), ("退出", True)],
                ).run_async()
                if res:
                    event.app.exit()
            asyncio.ensure_future(_confirm())
        else:
            event.app.exit()

    @kb.add("s", "ctrl")
    async def _(event):
        await save()

    @kb.add("r", "ctrl")
    def _(event):
        state.reload()

    @kb.add("up")
    def _(event):
        f = state.current_field_idx
        if f > 0:
            state.current_field_idx = f - 1
        elif state.current_section_idx > 0:
            state.current_section_idx -= 1
            state.current_field_idx = len(state.current_section().fields) - 1

    @kb.add("down")
    def _(event):
        sec = state.current_section()
        f = state.current_field_idx
        if f < len(sec.fields) - 1:
            state.current_field_idx = f + 1
        elif state.current_section_idx < len(SECTIONS) - 1:
            state.current_section_idx += 1
            state.current_field_idx = 0

    @kb.add("left")
    def _(event):
        if state.current_section_idx > 0:
            state.current_section_idx -= 1
            state.current_field_idx = 0

    @kb.add("right")
    def _(event):
        if state.current_section_idx < len(SECTIONS) - 1:
            state.current_section_idx += 1
            state.current_field_idx = 0

    @kb.add("enter")
    async def _(event):
        await edit_current()

    # Layout
    sidebar = Window(
        content=FormattedTextControl(lambda: render_sidebar(state)),
        width=D(min=28, preferred=32),
        style="class:sidebar",
    )
    main = Window(
        content=FormattedTextControl(lambda: render_main(state)),
        wrap_lines=True,
        style="class:main",
    )
    status = Window(
        content=FormattedTextControl(lambda: render_status(state)),
        height=1,
        style="class:status",
    )

    root = HSplit([
        VSplit([sidebar, main], padding=0),
        status,
    ])

    style = Style.from_dict({
        "sidebar":   "bg:#1f2937 #e5e7eb",
        "main":      "bg:#000000 #e5e7eb",
        "title":     "bold #60a5fa",
        "status":    "bg:#374151 #fbbf24",
        "status.ok": "bg:#374151 #34d399 bold",
        "status.warn": "bg:#374151 #f59e0b",
        "status.err": "bg:#7f1d1d #fca5a5",
    })

    app = Application(
        layout=Layout(root, focused_element=main),
        key_bindings=kb,
        style=style,
        full_screen=True,
        mouse_support=False,
    )
    await app.run_async()


# ---------------------------------------------------------------------------
# CLI entry
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="via54algo config-tui",
        description="全屏 TUI 配置 (Tab 切换, Ctrl-S 保存)",
    )
    p.add_argument("--section", choices=[s.name for s in SECTIONS],
                   help="启动时聚焦的 section")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    if not HAS_PT:
        print(f"[via54algo config-tui] prompt_toolkit not installed: {_PT_ERR}",
              file=sys.stderr)
        print("  install: pip install prompt_toolkit", file=sys.stderr)
        return 1
    parser = build_parser()
    args = parser.parse_args(argv)
    state = State()
    try:
        asyncio.run(_tui_loop(state, args.section))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
