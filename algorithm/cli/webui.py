#!/usr/bin/env python3
"""via54algo webui — 轻量 Web 配置界面 (借鉴 openclaw Control UI / hermes Web SPA).

特点:
  - FastAPI + uvicorn (已在 requirements.txt 中作为可选依赖)
  - 单页应用 (vanilla JS, 无 CDN, 无构建链, 适合内网/SSH 转发)
  - API:
      GET  /api/sections        列出全部 section + 字段 schema + 当前值
      GET  /api/current         列出当前所有 section 实际值 (masked secrets)
      POST /api/apply           {section, key, value} → 写盘
      POST /api/reload          重新读盘
      GET  /api/health          健康检查
      GET  /                    返回单页 HTML
  - 默认端口 8765 (可由 VIA54_WEBUI_PORT 覆盖)
  - 仅监听 127.0.0.1 (安全: 默认不暴露到 0.0.0.0)

用法:
  via54algo webui                  # 启动 (默认 127.0.0.1:8765)
  via54algo webui --host 0.0.0.0   # 暴露给局域网 (慎用)
  via54algo webui --port 9000
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

from _config_schema import (  # type: ignore
    SECTIONS, Section, Field, load_current, apply_change,
)


# ---------------------------------------------------------------------------
# HTML / JS (single-page, no CDN, no build)
# ---------------------------------------------------------------------------

INDEX_HTML = r"""<!doctype html>
<html lang="zh" data-theme="light">
<head>
<meta charset="utf-8" />
<title>via54algo webui — via54Lab OS</title>
<meta name="viewport" content="width=device-width, initial-scale=1" />
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCAxMDI0IDEwMjQiIHdpZHRoPSIxMDI0IiBoZWlnaHQ9IjEwMjQiPg0KICA8ZGVmcz4NCiAgICA8bGluZWFyR3JhZGllbnQgaWQ9ImJnX3ZpYTU0YWxnbyIgeDE9IjE0MCIgeTE9IjkwIiB4Mj0iODg0IiB5Mj0iOTM0IiBncmFkaWVudFVuaXRzPSJ1c2VyU3BhY2VPblVzZSI+DQogICAgICA8c3RvcCBvZmZzZXQ9IjAlIiBzdG9wLWNvbG9yPSIjMjJEM0VFIi8+DQogICAgICA8c3RvcCBvZmZzZXQ9IjUyJSIgc3RvcC1jb2xvcj0iIzA4OTFCMiIvPg0KICAgICAgPHN0b3Agb2Zmc2V0PSIxMDAlIiBzdG9wLWNvbG9yPSIjMTY0RTYzIi8+DQogICAgPC9saW5lYXJHcmFkaWVudD4NCiAgICA8cmFkaWFsR3JhZGllbnQgaWQ9ImdsX3ZpYTU0YWxnbyIgY3g9IjMwJSIgY3k9IjE4JSIgcj0iNzIlIj4NCiAgICAgIDxzdG9wIG9mZnNldD0iMCUiIHN0b3AtY29sb3I9IiNGRkZGRkYiIHN0b3Atb3BhY2l0eT0iMC4zNCIvPg0KICAgICAgPHN0b3Agb2Zmc2V0PSI1NSUiIHN0b3AtY29sb3I9IiNGRkZGRkYiIHN0b3Atb3BhY2l0eT0iMC4wNiIvPg0KICAgICAgPHN0b3Agb2Zmc2V0PSIxMDAlIiBzdG9wLWNvbG9yPSIjRkZGRkZGIiBzdG9wLW9wYWNpdHk9IjAiLz4NCiAgICA8L3JhZGlhbEdyYWRpZW50Pg0KICAgIDxjbGlwUGF0aCBpZD0ic3FfdmlhNTRhbGdvIj4NCiAgICAgIDxyZWN0IHg9IjY0IiB5PSI2NCIgd2lkdGg9Ijg5NiIgaGVpZ2h0PSI4OTYiIHJ4PSIyMjQiIHJ5PSIyMjQiLz4NCiAgICA8L2NsaXBQYXRoPg0KICA8L2RlZnM+DQogIDxnIGNsaXAtcGF0aD0idXJsKCNzcV92aWE1NGFsZ28pIj4NCiAgICA8cmVjdCB4PSI2NCIgeT0iNjQiIHdpZHRoPSI4OTYiIGhlaWdodD0iODk2IiBmaWxsPSJ1cmwoI2JnX3ZpYTU0YWxnbykiLz4NCiAgICA8cmVjdCB4PSI2NCIgeT0iNjQiIHdpZHRoPSI4OTYiIGhlaWdodD0iODk2IiBmaWxsPSJ1cmwoI2dsX3ZpYTU0YWxnbykiLz4NCiAgICA8ZWxsaXBzZSBjeD0iNTEyIiBjeT0iMTA4IiByeD0iNDYwIiByeT0iMTgwIiBmaWxsPSIjRkZGRkZGIiBmaWxsLW9wYWNpdHk9IjAuMTAiLz4NCiAgICANCiAgICAgIDxwYXRoIGQ9Ik03NzggODg2IEM4MzQgODg2IDg4NiA4MzQgODg2IDc3OCBMODg2IDgzNCBDODg2IDg2NCA4NjQgODg2IDgzNCA4ODYgWiINCiAgICAgICAgICAgIGZpbGw9IiNBNUYzRkMiIGZpbGwtb3BhY2l0eT0iMC41MiIvPg0KICAgICAgPGNpcmNsZSBjeD0iODE4IiBjeT0iODE4IiByPSIyMiIgZmlsbD0iI0E1RjNGQyIgZmlsbC1vcGFjaXR5PSIwLjM2Ii8+DQogIDwvZz4NCiAgPHJlY3QgeD0iNjgiIHk9IjY4IiB3aWR0aD0iODg4IiBoZWlnaHQ9Ijg4OCIgcng9IjIyMCIgcnk9IjIyMCIgZmlsbD0ibm9uZSIgc3Ryb2tlPSIjRkZGRkZGIiBzdHJva2Utb3BhY2l0eT0iMC4yNCIgc3Ryb2tlLXdpZHRoPSI4Ii8+DQogIDxnIHRyYW5zZm9ybT0idHJhbnNsYXRlKDE3OCAxNzgpIHNjYWxlKDEuMzA0Njg3NSkiPg0KICAgICAgPHBhdGggZD0iTTEwMCAyNTZDMTQ0IDEyOCAyMDYgMTI4IDI1NiAyNTZDMzA2IDM4NCAzNjggMzg0IDQxMiAyNTYiIGZpbGw9Im5vbmUiIHN0cm9rZT0iI0ZGRkZGRiIgc3Ryb2tlLXdpZHRoPSI0MCIgc3Ryb2tlLWxpbmVjYXA9InJvdW5kIi8+DQogICAgICA8Y2lyY2xlIGN4PSIxNzgiIGN5PSIxNjAiIHI9IjIwIiBmaWxsPSIjRkZGRkZGIi8+DQogICAgICA8Y2lyY2xlIGN4PSIzMzQiIGN5PSIzNTIiIHI9IjIwIiBmaWxsPSIjRkZGRkZGIi8+PC9nPg0KPC9zdmc+DQo=" />
<script>
(function () {
  try {
    var saved = localStorage.getItem("via54_theme");
    var theme = (saved === "dark" || saved === "light") ? saved : "light";
    document.documentElement.setAttribute("data-theme", theme);
  } catch (e) {
    document.documentElement.setAttribute("data-theme", "light");
  }
})();
</script>
<style>
  /* ==========================================================================
   * via54Lab OS — Marvis × macOS Sequoia × iOS 18 Liquid Glass HIG
   * Persistence: [data-theme="light"|"dark"] via localStorage['via54_theme']
   * ========================================================================== */
  :root,
  [data-theme="light"] {
    color-scheme: light;
    --v54-bg: #F5F6F8;
    --v54-card: #FFFFFF;
    --v54-card-translucent: rgba(255, 255, 255, 0.86);
    --v54-subtle: #EEF0F4;
    --v54-subtle-alpha: rgba(15, 15, 15, 0.035);
    --v54-subtle-hover: rgba(15, 15, 15, 0.06);

    --v54-glass: rgba(255, 255, 255, 0.76);
    --v54-glass-elevated: rgba(255, 255, 255, 0.84);
    --v54-glass-blur: blur(24px) saturate(180%);
    --v54-glass-border: rgba(0, 0, 0, 0.07);
    --v54-specular-top: inset 0 1px 0 rgba(255, 255, 255, 0.90);

    --v54-border: rgba(0, 0, 0, 0.07);
    --v54-border-strong: rgba(0, 0, 0, 0.12);

    --v54-text: #111318;
    --v54-text-secondary: #4B5565;
    --v54-text-muted: #7A8496;

    --v54-accent: #0866FF;
    --v54-accent-hover: #0052D9;
    --v54-accent-secondary: #0EA5E9;
    --v54-accent-soft: rgba(8, 102, 255, 0.10);
    --v54-accent-border: rgba(8, 102, 255, 0.24);

    --v54-pill-ink: #111318;
    --v54-pill-ink-hover: #262A34;
    --v54-pill-ink-text: #FFFFFF;

    --v54-green: #34C759;
    --v54-green-soft: rgba(52, 199, 89, 0.13);
    --v54-green-ink: #167934;
    --v54-amber: #FF9500;
    --v54-amber-soft: rgba(255, 149, 0, 0.14);
    --v54-amber-ink: #9A5500;
    --v54-red: #FF3B30;
    --v54-red-soft: rgba(255, 59, 48, 0.12);
    --v54-red-ink: #B42318;
    --v54-purple: #AF52DE;
    --v54-purple-soft: rgba(175, 82, 222, 0.12);
    --v54-purple-ink: #7D2BA8;

    --v54-shadow-xs: 0 1px 3px rgba(0, 0, 0, 0.03);
    --v54-shadow-sm: 0 2px 8px rgba(0, 0, 0, 0.04);
    --v54-shadow-md: 0 12px 32px rgba(0, 0, 0, 0.06);
    --v54-shadow-lg: 0 20px 48px rgba(0, 0, 0, 0.09);
    --v54-shadow-glass: 0 8px 28px rgba(0, 0, 0, 0.06), 0 2px 6px rgba(0, 0, 0, 0.03);

    --v54-seg-bg: rgba(15, 15, 15, 0.055);
    --v54-seg-thumb: #FFFFFF;
    --v54-seg-shadow: 0 1px 3px rgba(0, 0, 0, 0.09), 0 1px 1px rgba(0, 0, 0, 0.04);

    --v54-term-bg: #16181D;
    --v54-term-bar: #1F2229;
    --v54-term-border: rgba(255, 255, 255, 0.08);
    --v54-term-text: #EAECEF;
    --v54-term-muted: #8E97A8;

    --v54-ambient-1: rgba(8, 102, 255, 0.055);
    --v54-ambient-2: rgba(14, 165, 233, 0.045);

    --v54-font-sans: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text", "Inter", "PingFang SC", "Hiragino Sans GB", "Segoe UI", sans-serif;
    --v54-font-mono: "SF Mono", "JetBrains Mono", "Cascadia Code", ui-monospace, monospace;

    --v54-radius-shell: 24px;
    --v54-radius-card-lg: 20px;
    --v54-radius-card: 16px;
    --v54-radius-control: 12px;
    --v54-radius-input: 10px;
    --v54-radius-pill: 9999px;

    --v54-navbar-height: 60px;
    --v54-sidebar-width: 268px;
    --v54-touch-min: 44px;

    --v54-ease-apple: cubic-bezier(0.25, 0.1, 0.25, 1);
    --v54-ease-spring: cubic-bezier(0.22, 1.18, 0.36, 1);
    --v54-dur-fast: 150ms;
    --v54-dur-std: 240ms;
    --v54-focus-ring: 0 0 0 3px rgba(8, 102, 255, 0.28);
  }

  [data-theme="dark"] {
    color-scheme: dark;
    --v54-bg: #111215;
    --v54-card: #1D1E22;
    --v54-card-translucent: rgba(38, 39, 44, 0.82);
    --v54-subtle: #25272D;
    --v54-subtle-alpha: rgba(255, 255, 255, 0.05);
    --v54-subtle-hover: rgba(255, 255, 255, 0.085);

    --v54-glass: rgba(28, 29, 34, 0.76);
    --v54-glass-elevated: rgba(36, 37, 43, 0.84);
    --v54-glass-border: rgba(255, 255, 255, 0.09);
    --v54-specular-top: inset 0 1px 0 rgba(255, 255, 255, 0.07);

    --v54-border: rgba(255, 255, 255, 0.08);
    --v54-border-strong: rgba(255, 255, 255, 0.14);

    --v54-text: #F5F7FA;
    --v54-text-secondary: #A8B0BE;
    --v54-text-muted: #768092;

    --v54-accent: #0A84FF;
    --v54-accent-hover: #409CFF;
    --v54-accent-secondary: #38BDF8;
    --v54-accent-soft: rgba(10, 132, 255, 0.16);
    --v54-accent-border: rgba(10, 132, 255, 0.34);

    --v54-pill-ink: #F5F7FA;
    --v54-pill-ink-hover: #FFFFFF;
    --v54-pill-ink-text: #111215;

    --v54-green: #30D158;
    --v54-green-soft: rgba(48, 209, 88, 0.16);
    --v54-green-ink: #6CE48A;
    --v54-amber: #FF9F0A;
    --v54-amber-soft: rgba(255, 159, 10, 0.17);
    --v54-amber-ink: #FFC057;
    --v54-red: #FF453A;
    --v54-red-soft: rgba(255, 69, 58, 0.16);
    --v54-red-ink: #FF827A;
    --v54-purple: #BF5AF2;
    --v54-purple-soft: rgba(191, 90, 242, 0.16);
    --v54-purple-ink: #DA98FB;

    --v54-shadow-xs: 0 1px 4px rgba(0, 0, 0, 0.24);
    --v54-shadow-sm: 0 2px 10px rgba(0, 0, 0, 0.30);
    --v54-shadow-md: 0 12px 34px rgba(0, 0, 0, 0.44);
    --v54-shadow-lg: 0 24px 56px rgba(0, 0, 0, 0.58);
    --v54-shadow-glass: 0 12px 36px rgba(0, 0, 0, 0.45), 0 0 0 1px rgba(255, 255, 255, 0.04);

    --v54-seg-bg: rgba(255, 255, 255, 0.07);
    --v54-seg-thumb: #2C2E35;
    --v54-seg-shadow: 0 2px 6px rgba(0, 0, 0, 0.36);

    --v54-term-bg: #15161A;
    --v54-term-bar: #1D1F25;
    --v54-term-border: rgba(255, 255, 255, 0.08);
    --v54-term-text: #F5F7FA;
    --v54-term-muted: #768092;

    --v54-ambient-1: rgba(10, 132, 255, 0.08);
    --v54-ambient-2: rgba(56, 189, 248, 0.05);

    --v54-focus-ring: 0 0 0 3px rgba(10, 132, 255, 0.36);
  }

  *, *::before, *::after { box-sizing: border-box; }
  html { -webkit-text-size-adjust: 100%; text-rendering: optimizeLegibility; }
  body {
    margin: 0;
    min-height: 100dvh;
    font-family: var(--v54-font-sans);
    font-size: 14.5px;
    line-height: 1.55;
    color: var(--v54-text);
    background-color: var(--v54-bg);
    background-image:
      radial-gradient(900px 420px at 12% -6%, var(--v54-ambient-1), transparent 70%),
      radial-gradient(760px 380px at 88% -4%, var(--v54-ambient-2), transparent 70%);
    background-attachment: fixed;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
    transition: background-color var(--v54-dur-std) var(--v54-ease-apple),
                color var(--v54-dur-std) var(--v54-ease-apple);
  }

  code, pre, kbd, samp, .v54-mono { font-family: var(--v54-font-mono); }
  .v54-tabular { font-variant-numeric: tabular-nums; font-feature-settings: "tnum" 1; }
  :where(a, button, input, select, textarea, [tabindex]):focus-visible {
    outline: none;
    box-shadow: var(--v54-focus-ring);
  }

  /* Brand lockups (v5.0 A1 Contract) */
  .logo-light { display: inline-flex; align-items: center; }
  .logo-dark { display: none; align-items: center; }
  [data-theme="dark"] .logo-light { display: none; }
  [data-theme="dark"] .logo-dark { display: inline-flex; }

  /* Floating Liquid Glass Header */
  .v54-navbar {
    position: sticky;
    top: 0;
    z-index: 80;
    padding: 12px clamp(12px, 2.5vw, 24px);
    pointer-events: none;
  }
  .v54-nav-inner {
    pointer-events: auto;
    max-width: 1440px;
    min-height: var(--v54-navbar-height);
    margin-inline: auto;
    padding: 8px 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    border-radius: var(--v54-radius-pill);
    background: var(--v54-glass);
    backdrop-filter: var(--v54-glass-blur);
    -webkit-backdrop-filter: var(--v54-glass-blur);
    border: 1px solid var(--v54-glass-border);
    box-shadow: var(--v54-shadow-glass), var(--v54-specular-top);
  }
  .v54-nav-brand {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    flex-shrink: 0;
    text-decoration: none;
    color: var(--v54-text);
    white-space: nowrap;
  }
  .v54-brand-title {
    font-size: 15px;
    font-weight: 700;
    letter-spacing: -0.02em;
    color: var(--v54-text);
  }
  .v54-brand-sub {
    font-size: 11px;
    font-weight: 600;
    color: var(--v54-text-muted);
    letter-spacing: 0.01em;
  }
  .v54-nav-actions {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
    justify-content: flex-end;
  }

  /* Apple Segmented Control (Theme Toggle) */
  .v54-seg {
    display: inline-flex;
    align-items: center;
    padding: 3px;
    gap: 2px;
    border-radius: var(--v54-radius-pill);
    background: var(--v54-seg-bg);
    border: 1px solid var(--v54-border);
  }
  .v54-seg-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 5px;
    min-height: 28px;
    padding: 4px 11px;
    border: 0;
    border-radius: var(--v54-radius-pill);
    background: transparent;
    color: var(--v54-text-secondary);
    font-family: inherit;
    font-size: 12px;
    font-weight: 600;
    line-height: 1;
    cursor: pointer;
    white-space: nowrap;
    transition: background-color var(--v54-dur-fast) var(--v54-ease-apple),
                color var(--v54-dur-fast) var(--v54-ease-apple),
                box-shadow var(--v54-dur-fast) var(--v54-ease-apple);
  }
  .v54-seg-btn:hover { color: var(--v54-text); }
  .v54-seg-btn.is-active,
  .v54-seg-btn[aria-pressed="true"] {
    background: var(--v54-seg-thumb);
    color: var(--v54-text);
    box-shadow: var(--v54-seg-shadow);
  }

  /* Apple Pills */
  .v54-pill, .badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: var(--v54-radius-pill);
    font-size: 11.5px;
    font-weight: 600;
    line-height: 1.3;
    white-space: nowrap;
    background: var(--v54-subtle);
    color: var(--v54-text-secondary);
    border: 1px solid var(--v54-border);
    font-variant-numeric: tabular-nums;
  }
  .v54-pill-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: currentColor;
    flex-shrink: 0;
  }
  .v54-pill-ink {
    background: var(--v54-pill-ink);
    color: var(--v54-pill-ink-text);
    border-color: transparent;
  }
  .v54-pill-accent {
    background: var(--v54-accent-soft);
    color: var(--v54-accent);
    border-color: var(--v54-accent-border);
  }
  .v54-pill-green {
    background: var(--v54-green-soft);
    color: var(--v54-green-ink);
    border-color: transparent;
  }
  .v54-pill-amber {
    background: var(--v54-amber-soft);
    color: var(--v54-amber-ink);
    border-color: transparent;
  }
  .v54-pill-red {
    background: var(--v54-red-soft);
    color: var(--v54-red-ink);
    border-color: transparent;
  }
  .v54-pill-purple {
    background: var(--v54-purple-soft);
    color: var(--v54-purple-ink);
    border-color: transparent;
  }

  /* 2-Column Marvis Workbench Shell */
  .app,
  .v54-app-shell--2col {
    display: grid;
    grid-template-columns: var(--v54-sidebar-width) minmax(0, 1fr);
    gap: 16px;
    max-width: 1440px;
    margin-inline: auto;
    padding: 4px clamp(12px, 2.5vw, 24px) 28px;
    align-items: start;
  }

  /* Translucent Sidebar */
  .sidebar,
  .v54-sidebar {
    display: flex;
    flex-direction: column;
    gap: 14px;
    padding: 16px;
    border-radius: var(--v54-radius-shell);
    background: var(--v54-card-translucent);
    backdrop-filter: blur(18px) saturate(160%);
    -webkit-backdrop-filter: blur(18px) saturate(160%);
    border: 1px solid var(--v54-border);
    box-shadow: var(--v54-shadow-sm), var(--v54-specular-top);
    position: sticky;
    top: calc(var(--v54-navbar-height) + 24px);
    max-height: calc(100dvh - var(--v54-navbar-height) - 44px);
    overflow-y: auto;
  }
  .v54-sidebar-label {
    padding: 4px 10px;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.06em;
    text-transform: uppercase;
    color: var(--v54-text-muted);
  }
  #sections {
    display: flex;
    flex-direction: column;
    gap: 4px;
  }
  .sidebar .sec {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    width: 100%;
    padding: 10px 12px;
    border-radius: var(--v54-radius-control);
    border: 1px solid transparent;
    background: transparent;
    color: var(--v54-text-secondary);
    font-family: inherit;
    font-size: 13.5px;
    font-weight: 500;
    text-align: left;
    cursor: pointer;
    transition: background-color var(--v54-dur-fast) var(--v54-ease-apple),
                color var(--v54-dur-fast) var(--v54-ease-apple),
                border-color var(--v54-dur-fast) var(--v54-ease-apple);
  }
  .sidebar .sec:hover {
    background: var(--v54-subtle-alpha);
    color: var(--v54-text);
  }
  .sidebar .sec.active {
    background: var(--v54-card);
    color: var(--v54-text);
    font-weight: 600;
    border-color: var(--v54-border-strong);
    box-shadow: var(--v54-shadow-xs);
  }
  .sec-main {
    display: flex;
    flex-direction: column;
    min-width: 0;
  }
  .sec-title {
    display: flex;
    align-items: center;
    gap: 7px;
    color: inherit;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .sidebar .sec small {
    display: block;
    color: var(--v54-text-muted);
    font-family: var(--v54-font-mono);
    font-size: 11px;
    margin-top: 2px;
  }
  .v54-sidebar-meta {
    margin-top: 4px;
    padding: 12px;
    border-radius: var(--v54-radius-card);
    background: var(--v54-subtle);
    border: 1px solid var(--v54-border);
    font-size: 11.5px;
    color: var(--v54-text-secondary);
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .v54-sidebar-meta-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .v54-kbd {
    padding: 2px 7px;
    border-radius: 6px;
    background: var(--v54-card);
    border: 1px solid var(--v54-border);
    font-family: var(--v54-font-mono);
    font-size: 10.5px;
    font-weight: 600;
    color: var(--v54-text-muted);
  }

  /* Main Workspace Surface */
  .main,
  .v54-workspace {
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 16px;
    padding: 22px;
    border-radius: var(--v54-radius-shell);
    background: var(--v54-card);
    border: 1px solid var(--v54-border);
    box-shadow: var(--v54-shadow-sm);
  }

  /* KPI Telemetry Strip */
  .v54-kpi-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 12px;
  }
  .v54-kpi-cell {
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding: 14px 16px;
    border-radius: var(--v54-radius-card);
    background: var(--v54-subtle);
    border: 1px solid var(--v54-border);
  }
  .v54-kpi-label {
    font-size: 11.5px;
    font-weight: 600;
    color: var(--v54-text-muted);
  }
  .v54-kpi-value {
    font-size: 22px;
    font-weight: 700;
    letter-spacing: -0.025em;
    line-height: 1.2;
    color: var(--v54-text);
    font-variant-numeric: tabular-nums;
    font-feature-settings: "tnum" 1;
  }
  .v54-kpi-sub {
    font-size: 11.5px;
    font-weight: 500;
    color: var(--v54-text-secondary);
    font-variant-numeric: tabular-nums;
  }
  .v54-kpi-sub.is-warn { color: var(--v54-amber-ink); }
  .v54-kpi-sub.is-ok { color: var(--v54-green-ink); }

  /* Workspace Header & Section Content */
  .v54-workspace-header {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 12px;
    padding-bottom: 14px;
    border-bottom: 1px solid var(--v54-border);
  }
  .main h2 {
    margin: 0 0 4px;
    font-size: 20px;
    font-weight: 700;
    letter-spacing: -0.02em;
    color: var(--v54-text);
  }
  .main .desc {
    color: var(--v54-text-secondary);
    font-size: 13.5px;
    margin: 0;
  }

  /* Elevated Config Group Cards */
  .group {
    margin: 14px 0 0;
    padding: 18px 20px;
    border-radius: var(--v54-radius-card);
    background: var(--v54-card);
    border: 1px solid var(--v54-border);
    box-shadow: var(--v54-shadow-xs);
  }
  .group-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding-bottom: 10px;
    margin-bottom: 6px;
    border-bottom: 1px solid var(--v54-border);
  }
  .group h3 {
    font-size: 11.5px;
    font-weight: 700;
    text-transform: uppercase;
    color: var(--v54-accent);
    letter-spacing: 0.06em;
    margin: 0;
  }

  .field {
    display: grid;
    grid-template-columns: minmax(200px, 260px) minmax(0, 1fr);
    gap: 6px 16px;
    align-items: start;
    padding: 12px 0;
    border-bottom: 1px solid var(--v54-border);
  }
  .field:last-child { border-bottom: 0; padding-bottom: 2px; }
  .field-meta {
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding-top: 4px;
  }
  .field-title-row {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 6px;
  }
  .field label {
    font-weight: 600;
    font-size: 13.5px;
    color: var(--v54-text);
  }
  .field-key {
    font-family: var(--v54-font-mono);
    font-size: 11px;
    color: var(--v54-text-muted);
  }
  .field-control {
    display: flex;
    flex-direction: column;
    gap: 4px;
    min-width: 0;
  }
  .field input,
  .field select {
    width: 100%;
    min-height: 38px;
    background: var(--v54-subtle);
    border: 1px solid var(--v54-border);
    color: var(--v54-text);
    padding: 7px 12px;
    border-radius: var(--v54-radius-input);
    font-family: inherit;
    font-size: 13.5px;
    transition: border-color var(--v54-dur-fast) var(--v54-ease-apple),
                background-color var(--v54-dur-fast) var(--v54-ease-apple),
                box-shadow var(--v54-dur-fast) var(--v54-ease-apple);
  }
  .field input:hover,
  .field select:hover {
    border-color: var(--v54-border-strong);
  }
  .field input:focus,
  .field select:focus {
    outline: none;
    background: var(--v54-card);
    border-color: var(--v54-accent);
    box-shadow: var(--v54-focus-ring);
  }
  .field input[type=password] {
    font-family: var(--v54-font-mono);
    letter-spacing: 0.03em;
  }
  .field input[type=number] {
    font-variant-numeric: tabular-nums;
  }
  .field .current {
    font-family: var(--v54-font-mono);
    font-size: 11.5px;
    color: var(--v54-text-muted);
    font-variant-numeric: tabular-nums;
  }
  .field .help {
    font-size: 12px;
    color: var(--v54-text-secondary);
    line-height: 1.45;
  }

  /* Actions Bar & Apple HIG Buttons */
  .actions {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 10px;
    padding-top: 8px;
    border-top: 1px solid var(--v54-border);
  }
  .actions-buttons {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  .actions-hint {
    font-size: 12px;
    color: var(--v54-text-muted);
    font-variant-numeric: tabular-nums;
  }
  button,
  .v54-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 7px;
    min-height: 38px;
    padding: 8px 16px;
    border-radius: var(--v54-radius-control);
    border: 1px solid var(--v54-border);
    background: var(--v54-subtle);
    color: var(--v54-text);
    font-family: inherit;
    font-size: 13.5px;
    font-weight: 600;
    line-height: 1.2;
    cursor: pointer;
    white-space: nowrap;
    transition: transform var(--v54-dur-fast) var(--v54-ease-spring),
                background-color var(--v54-dur-fast) var(--v54-ease-apple),
                border-color var(--v54-dur-fast) var(--v54-ease-apple),
                box-shadow var(--v54-dur-fast) var(--v54-ease-apple);
  }
  button:hover,
  .v54-btn:hover {
    background: var(--v54-subtle-hover);
    border-color: var(--v54-border-strong);
    transform: translateY(-1px);
  }
  button:active,
  .v54-btn:active { transform: scale(0.98); }
  .v54-btn-primary {
    background: var(--v54-accent);
    border-color: transparent;
    color: #FFFFFF;
    box-shadow: 0 4px 12px rgba(8, 102, 255, 0.22);
  }
  .v54-btn-primary:hover {
    background: var(--v54-accent-hover);
    border-color: transparent;
    color: #FFFFFF;
  }
  .v54-btn-ghost {
    min-height: 28px;
    padding: 4px 10px;
    font-size: 11.5px;
    background: transparent;
    border-color: transparent;
    color: var(--v54-term-muted);
  }
  .v54-btn-ghost:hover {
    background: rgba(255, 255, 255, 0.08);
    border-color: transparent;
    color: var(--v54-term-text);
    transform: none;
  }

  /* macOS Traffic-Light Console Card */
  .v54-terminal {
    overflow: hidden;
    border-radius: var(--v54-radius-card);
    background: var(--v54-term-bg);
    border: 1px solid var(--v54-term-border);
    box-shadow: var(--v54-shadow-md);
    color: var(--v54-term-text);
  }
  .v54-terminal-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 10px 14px;
    background: var(--v54-term-bar);
    border-bottom: 1px solid var(--v54-term-border);
  }
  .v54-traffic-lights {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    flex-shrink: 0;
  }
  .v54-traffic-dot {
    width: 11px;
    height: 11px;
    border-radius: 50%;
    display: inline-block;
    box-shadow: inset 0 0 0 0.5px rgba(0, 0, 0, 0.22);
  }
  .v54-traffic-dot--red { background: #FF5F56; }
  .v54-traffic-dot--amber { background: #FFBD2E; }
  .v54-traffic-dot--green { background: #27C93F; }
  .v54-terminal-title {
    font-family: var(--v54-font-mono);
    font-size: 12px;
    font-weight: 500;
    color: var(--v54-term-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .v54-terminal-body {
    margin: 0;
    padding: 12px 16px;
    max-height: 190px;
    overflow: auto;
    font-family: var(--v54-font-mono);
    font-size: 12px;
    line-height: 1.65;
    color: var(--v54-term-text);
    font-variant-numeric: tabular-nums;
    white-space: pre-wrap;
    word-break: break-word;
  }
  .log-line { display: block; }
  .log-ts { color: var(--v54-term-muted); }
  .log-ok { color: #6CE48A; }
  .log-warn { color: #FFC057; }
  .log-err { color: #FF827A; }
  .log-info { color: #64D2FF; }

  /* Liquid Glass Toast */
  .toast {
    position: fixed;
    bottom: 20px;
    right: 20px;
    z-index: 120;
    padding: 11px 16px;
    border-radius: var(--v54-radius-control);
    background: var(--v54-glass-elevated);
    backdrop-filter: var(--v54-glass-blur);
    -webkit-backdrop-filter: var(--v54-glass-blur);
    border: 1px solid var(--v54-glass-border);
    box-shadow: var(--v54-shadow-lg), var(--v54-specular-top);
    color: var(--v54-text);
    font-size: 13px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    max-width: min(420px, calc(100vw - 32px));
  }
  .toast.ok { border-color: var(--v54-green); color: var(--v54-green-ink); }
  .toast.err { border-color: var(--v54-red); color: var(--v54-red-ink); }
  .toast.warn { border-color: var(--v54-amber); color: var(--v54-amber-ink); }

  /* Responsive & Accessibility */
  @media (max-width: 860px) {
    .app,
    .v54-app-shell--2col {
      grid-template-columns: minmax(0, 1fr);
    }
    .sidebar,
    .v54-sidebar {
      position: static;
      max-height: none;
    }
    .field {
      grid-template-columns: minmax(0, 1fr);
      gap: 8px;
    }
    .v54-nav-inner {
      border-radius: var(--v54-radius-card);
      flex-wrap: wrap;
    }
  }
  @media (max-width: 768px), (pointer: coarse) {
    button, .v54-btn, .v54-seg-btn, .sidebar .sec {
      min-height: var(--v54-touch-min);
    }
  }
  @media (prefers-reduced-transparency: reduce) {
    :root, [data-theme="light"] {
      --v54-glass: #FFFFFF;
      --v54-glass-elevated: #FFFFFF;
      --v54-card-translucent: #FFFFFF;
      --v54-glass-blur: none;
    }
    [data-theme="dark"] {
      --v54-glass: #1D1E22;
      --v54-glass-elevated: #25272D;
      --v54-card-translucent: #1D1E22;
      --v54-glass-blur: none;
    }
    .v54-nav-inner, .sidebar, .v54-sidebar, .toast {
      backdrop-filter: none !important;
      -webkit-backdrop-filter: none !important;
    }
  }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation-duration: 0.01ms !important;
      transition-duration: 0.01ms !important;
    }
    button:hover, .v54-btn:hover { transform: none !important; }
  }
</style>
</head>
<body>
<header class="v54-navbar">
  <div class="v54-nav-inner">
    <a class="v54-nav-brand" href="/" aria-label="via54algo webui">
      <span class="logo-light" aria-hidden="true">
        <img src="data:image/png;base64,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" alt="via54Lab" style="height:34px;width:auto;display:block;"/>
      </span>
      <span class="logo-dark" aria-hidden="true">
        <img src="data:image/png;base64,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" alt="via54Lab" style="height:34px;width:auto;display:block;"/>
      </span>
      <div>
        <div class="v54-brand-title">via54algo webui</div>
        <div class="v54-brand-sub">via54Lab OS · Control UI</div>
      </div>
    </a>

    <div class="v54-nav-actions">
      <span id="health-pill" class="v54-pill v54-pill-green v54-tabular">
        <span class="v54-pill-dot"></span>
        <span id="health-text">Online</span>
      </span>
      <span id="pending-pill" class="v54-pill v54-tabular">0 待保存</span>
      <div class="v54-seg" role="group" aria-label="Theme">
        <button type="button" id="theme-light-btn" class="v54-seg-btn is-active" aria-pressed="true" onclick="setTheme('light')">☀ Light</button>
        <button type="button" id="theme-dark-btn" class="v54-seg-btn" aria-pressed="false" onclick="setTheme('dark')">☾ Dark</button>
      </div>
    </div>
  </div>
</header>

<div class="app v54-app-shell--2col">
  <aside class="sidebar v54-sidebar">
    <div class="v54-sidebar-label">配置模块 · Sections</div>
    <div id="sections"></div>
    <div class="v54-sidebar-meta">
      <div class="v54-sidebar-meta-row">
        <span>Schema</span>
        <span class="v54-mono">_config_schema.py</span>
      </div>
      <div class="v54-sidebar-meta-row">
        <span>Runtime</span>
        <span class="v54-mono">Vanilla JS · No CDN</span>
      </div>
      <div class="v54-sidebar-meta-row">
        <span>Quick Save</span>
        <span class="v54-kbd">Ctrl / ⌘ S</span>
      </div>
    </div>
  </aside>

  <main class="main v54-workspace">
    <div id="kpi-grid" class="v54-kpi-grid">
      <div class="v54-kpi-cell">
        <span class="v54-kpi-label">配置分区</span>
        <span id="kpi-sections" class="v54-kpi-value">0</span>
        <span class="v54-kpi-sub">Active Modules</span>
      </div>
      <div class="v54-kpi-cell">
        <span class="v54-kpi-label">当前分区字段</span>
        <span id="kpi-fields" class="v54-kpi-value">0</span>
        <span id="kpi-sec-name" class="v54-kpi-sub v54-mono">—</span>
      </div>
      <div class="v54-kpi-cell">
        <span class="v54-kpi-label">已配置字段</span>
        <span id="kpi-configured" class="v54-kpi-value">0 / 0</span>
        <span class="v54-kpi-sub is-ok">Masked Secrets Safe</span>
      </div>
      <div class="v54-kpi-cell">
        <span class="v54-kpi-label">待保存变更</span>
        <span id="kpi-pending" class="v54-kpi-value">0</span>
        <span id="kpi-pending-sub" class="v54-kpi-sub is-ok">Synced</span>
      </div>
    </div>

    <div id="content"><p class="desc">加载中...</p></div>

    <div class="actions">
      <div class="actions-buttons">
        <button type="button" class="v54-btn" onclick="reloadAll()">↻ 重新加载</button>
        <button type="button" class="v54-btn v54-btn-primary" onclick="saveAll()">💾 保存全部</button>
      </div>
      <span id="actions-hint" class="actions-hint">所有变更将原子写回对应配置文件</span>
    </div>

    <section class="v54-terminal" aria-label="Console Log">
      <div class="v54-terminal-bar">
        <div class="v54-traffic-lights" aria-hidden="true">
          <span class="v54-traffic-dot v54-traffic-dot--red"></span>
          <span class="v54-traffic-dot v54-traffic-dot--amber"></span>
          <span class="v54-traffic-dot v54-traffic-dot--green"></span>
        </div>
        <span class="v54-terminal-title">via54algo-webui · Activity &amp; API Console</span>
        <button type="button" class="v54-btn v54-btn-ghost" onclick="clearConsole()">Clear</button>
      </div>
      <pre id="console-log" class="v54-terminal-body"></pre>
    </section>
  </main>
</div>

<div id="toast" class="toast" style="display:none"></div>

<script>
const SECTIONS = [];
let CURRENT = {};
let EDITS = {};
let activeIdx = 0;
let toastTimer = null;

function escHtml(v) {
  return String(v == null ? "" : v)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function setTheme(theme) {
  const next = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", next);
  try { localStorage.setItem("via54_theme", next); } catch (e) {}
  syncThemeButtons(next);
  logConsole("INFO", `theme switched -> ${next}`);
}

function syncThemeButtons(theme) {
  const cur = theme || document.documentElement.getAttribute("data-theme") || "light";
  const lBtn = document.getElementById("theme-light-btn");
  const dBtn = document.getElementById("theme-dark-btn");
  if (lBtn) {
    lBtn.classList.toggle("is-active", cur === "light");
    lBtn.setAttribute("aria-pressed", String(cur === "light"));
  }
  if (dBtn) {
    dBtn.classList.toggle("is-active", cur === "dark");
    dBtn.setAttribute("aria-pressed", String(cur === "dark"));
  }
}

function logConsole(level, msg) {
  const el = document.getElementById("console-log");
  if (!el) return;
  const now = new Date();
  const ts = now.toTimeString().slice(0, 8);
  const cls = level === "OK" ? "log-ok" : level === "ERR" ? "log-err" : level === "WARN" ? "log-warn" : "log-info";
  const line = document.createElement("span");
  line.className = "log-line";
  line.innerHTML = `<span class="log-ts">[${ts}]</span> <span class="${cls}">[${escHtml(level)}]</span> ${escHtml(msg)}\n`;
  el.appendChild(line);
  while (el.childNodes.length > 80) el.removeChild(el.firstChild);
  el.scrollTop = el.scrollHeight;
}

function clearConsole() {
  const el = document.getElementById("console-log");
  if (el) el.innerHTML = "";
  logConsole("INFO", "console cleared");
}

function pendingCount() {
  let n = 0;
  for (const s of Object.keys(EDITS)) n += Object.keys(EDITS[s] || {}).length;
  return n;
}

function updateTelemetry() {
  const sec = SECTIONS[activeIdx];
  const pending = pendingCount();

  const kpiSec = document.getElementById("kpi-sections");
  const kpiFields = document.getElementById("kpi-fields");
  const kpiSecName = document.getElementById("kpi-sec-name");
  const kpiConf = document.getElementById("kpi-configured");
  const kpiPending = document.getElementById("kpi-pending");
  const kpiPendingSub = document.getElementById("kpi-pending-sub");
  const pendingPill = document.getElementById("pending-pill");
  const hint = document.getElementById("actions-hint");

  if (kpiSec) kpiSec.textContent = String(SECTIONS.length);
  if (kpiFields) kpiFields.textContent = sec ? String(sec.fields.length) : "0";
  if (kpiSecName) kpiSecName.textContent = sec ? sec.name : "—";

  let totalFields = 0;
  let configured = 0;
  for (const s of SECTIONS) {
    const cur = CURRENT[s.name] || {};
    for (const f of s.fields) {
      totalFields++;
      const v = cur[f.key];
      if (v !== undefined && v !== null && String(v) !== "") configured++;
    }
  }
  if (kpiConf) kpiConf.textContent = `${configured} / ${totalFields}`;

  if (kpiPending) kpiPending.textContent = String(pending);
  if (kpiPendingSub) {
    kpiPendingSub.textContent = pending > 0 ? "Unsaved edits" : "Synced";
    kpiPendingSub.className = "v54-kpi-sub " + (pending > 0 ? "is-warn" : "is-ok");
  }
  if (pendingPill) {
    pendingPill.textContent = `${pending} 待保存`;
    pendingPill.className = "v54-pill v54-tabular " + (pending > 0 ? "v54-pill-amber" : "");
  }
  if (hint) {
    hint.textContent = pending > 0
      ? `检测到 ${pending} 项未保存修改，点击「保存全部」或按 Ctrl/⌘+S 写入磁盘`
      : "所有变更将原子写回对应配置文件";
  }
}

async function api(path, opts = {}) {
  const r = await fetch(path, {
    method: opts.method || "GET",
    headers: {"Content-Type": "application/json"},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return r.json();
}

function toast(msg, kind = "ok") {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.className = "toast " + kind;
  t.style.display = "block";
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.style.display = "none"; }, 3500);
}

function renderSidebar() {
  const el = document.getElementById("sections");
  el.innerHTML = SECTIONS.map((s, i) => {
    const secPending = Object.keys(EDITS[s.name] || {}).length;
    const pillCls = secPending > 0 ? "v54-pill v54-pill-amber" : "v54-pill";
    const pillTxt = secPending > 0 ? `${secPending} 改` : String((s.fields || []).length);
    return `<button type="button" class="sec ${i === activeIdx ? "active" : ""}" onclick="setActive(${i})">
      <span class="sec-main">
        <span class="sec-title">${escHtml(s.icon)} ${escHtml(s.title)}</span>
        <small>${escHtml(s.name)}</small>
      </span>
      <span class="${pillCls}">${escHtml(pillTxt)}</span>
    </button>`;
  }).join("");
}

function setActive(i) {
  activeIdx = i;
  renderSidebar();
  renderMain();
  updateTelemetry();
}

function kindPillClass(kind) {
  if (kind === "secret") return "v54-pill-purple";
  if (kind === "choice") return "v54-pill-accent";
  if (kind === "int") return "v54-pill-green";
  return "";
}

function fieldInput(secName, f, val) {
  const cur = CURRENT[secName]?.[f.key] || "";
  let html = "";
  if (f.kind === "secret") {
    const masked = cur
      ? (String(cur).includes(" chars)") ? String(cur) : "*".repeat(Math.min(cur.length, 12)) + ` (${cur.length} chars)`)
      : "(unset)";
    const statusPill = cur
      ? `<span class="v54-pill v54-pill-green">已配置</span>`
      : `<span class="v54-pill v54-pill-amber">未设置</span>`;
    html = `<input type="password" value="" placeholder="${escHtml(masked)}" onchange="onEdit('${secName}','${f.key}', this.value)" />
            <div class="current">current: ${escHtml(masked)} ${statusPill}</div>`;
  } else if (f.kind === "choice") {
    html = `<select onchange="onEdit('${secName}','${f.key}', this.value)">
              ${(f.choices || []).map(c => `<option value="${escHtml(c)}" ${c === val ? "selected" : ""}>${escHtml(c)}</option>`).join("")}
            </select>`;
  } else if (f.kind === "int") {
    html = `<input type="number" value="${escHtml(val || "")}" onchange="onEdit('${secName}','${f.key}', this.value)" />`;
  } else {
    html = `<input type="text" value="${escHtml(val || "")}" placeholder="${escHtml(f.default || "")}" onchange="onEdit('${secName}','${f.key}', this.value)" />`;
  }
  return html;
}

function onEdit(sec, key, val) {
  EDITS[sec] = EDITS[sec] || {};
  EDITS[sec][key] = val;
  renderSidebar();
  updateTelemetry();
  logConsole("WARN", `staged ${sec}.${key} (pending save)`);
}

function renderMain() {
  const sec = SECTIONS[activeIdx];
  if (!sec) return;
  const cur = CURRENT[sec.name] || {};
  const ed = EDITS[sec.name] || {};
  let html = `<div class="v54-workspace-header">
                <div>
                  <h2>${escHtml(sec.icon)} ${escHtml(sec.title)}</h2>
                  <p class="desc">${escHtml(sec.description)}</p>
                </div>
                <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
                  <span class="v54-pill v54-mono">${escHtml(sec.name)}</span>
                  <span class="v54-pill v54-pill-accent v54-tabular">${sec.fields.length} 字段</span>
                </div>
              </div>`;
  const groups = {};
  for (const f of sec.fields) (groups[f.group] = groups[f.group] || []).push(f);
  for (const [gname, fs] of Object.entries(groups)) {
    html += `<div class="group">
               <div class="group-header">
                 <h3>${escHtml(gname)}</h3>
                 <span class="v54-pill v54-tabular">${fs.length} 项</span>
               </div>`;
    for (const f of fs) {
      const val = ed[f.key] !== undefined ? ed[f.key] : cur[f.key] || "";
      html += `<div class="field">
                 <div class="field-meta">
                   <div class="field-title-row">
                     <label>${escHtml(f.label)}</label>
                     <span class="badge ${kindPillClass(f.kind)}">${escHtml(f.kind)}</span>
                   </div>
                   <span class="field-key">${escHtml(f.key)}${f.target ? ` · ${escHtml(f.target)}` : ""}</span>
                 </div>
                 <div class="field-control">
                   ${fieldInput(sec.name, f, val)}
                   ${f.help ? `<div class="help">${escHtml(f.help)}</div>` : ""}
                 </div>
               </div>`;
    }
    html += `</div>`;
  }
  document.getElementById("content").innerHTML = html;
}

async function reloadAll() {
  try {
    const data = await api("/api/current");
    CURRENT = data.sections;
    EDITS = {};
    renderSidebar();
    renderMain();
    updateTelemetry();
    toast("已重新加载", "ok");
    logConsole("OK", "GET /api/current · reloaded configuration snapshot");
  } catch (e) {
    toast("加载失败: " + e.message, "err");
    logConsole("ERR", "GET /api/current failed: " + e.message);
  }
}

async function saveAll() {
  let count = 0;
  try {
    for (const secName of Object.keys(EDITS)) {
      for (const [key, val] of Object.entries(EDITS[secName])) {
        const res = await api("/api/apply", {method: "POST", body: {section: secName, key, value: val}});
        count++;
        logConsole("OK", `POST /api/apply ${secName}.${key} -> ${JSON.stringify(res.actions || {})}`);
      }
    }
    EDITS = {};
    await reloadAll();
    toast(`✓ 保存 ${count} 个字段`, "ok");
  } catch (e) {
    toast("保存失败: " + e.message, "err");
    logConsole("ERR", "POST /api/apply failed: " + e.message);
  }
}

async function init() {
  syncThemeButtons();
  logConsole("INFO", "initializing via54algo WebUI (Marvis × macOS Liquid Glass HIG)");
  try {
    const data = await api("/api/sections");
    SECTIONS.length = 0;
    SECTIONS.push(...data.sections);
    logConsole("OK", `GET /api/sections · loaded ${SECTIONS.length} sections`);
    await reloadAll();
    api("/api/health").then(h => {
      if (!h) return;
      const ht = document.getElementById("health-text");
      if (ht && h.version) ht.textContent = `${h.status === "ok" ? "Online" : h.status} · v${h.version}`;
      logConsole("OK", `GET /api/health · ${h.service || "webui"} v${h.version || ""}`);
    }).catch(() => {});
  } catch (e) {
    document.getElementById("content").innerHTML = `<p style="color: var(--v54-red-ink)">初始化失败: ${escHtml(e.message)}</p>`;
    const hp = document.getElementById("health-pill");
    const ht = document.getElementById("health-text");
    if (hp) hp.className = "v54-pill v54-pill-red v54-tabular";
    if (ht) ht.textContent = "Offline";
    logConsole("ERR", "init failed: " + e.message);
  }
}

document.addEventListener("keydown", function (e) {
  if ((e.ctrlKey || e.metaKey) && e.key && e.key.toLowerCase() === "s") {
    e.preventDefault();
    saveAll();
  }
});

init();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# FastAPI app factory
# ---------------------------------------------------------------------------

def _make_app() -> Any:
    try:
        from fastapi import FastAPI, HTTPException
        from fastapi.responses import HTMLResponse, JSONResponse
    except ImportError as e:
        raise RuntimeError(f"fastapi not installed: {e}. pip install fastapi uvicorn") from e

    app = FastAPI(title="via54algo webui", version="0.5.0")

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return INDEX_HTML

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "service": "via54algo-webui", "version": "0.5.0"}

    @app.get("/api/sections")
    async def sections():
        return {
            "sections": [
                {
                    "name": s.name, "title": s.title, "icon": s.icon,
                    "description": s.description,
                    "fields": [
                        {
                            "key": f.key, "label": f.label, "kind": f.kind,
                            "help": f.help, "default": f.default,
                            "choices": f.choices_callable() if f.choices_callable else f.choices,
                            "group": f.group, "target": f.target,
                        }
                        for f in s.fields
                    ],
                }
                for s in SECTIONS
            ],
        }

    @app.get("/api/current")
    async def current():
        cur = load_current()
        # Mask secrets for display
        masked: Dict[str, Dict[str, str]] = {}
        for sec in SECTIONS:
            masked[sec.name] = {}
            for f in sec.fields:
                v = cur.get(sec.name, {}).get(f.key, "")
                if f.kind == "secret" and v:
                    masked[sec.name][f.key] = "*" * min(len(v), 12) + f" ({len(v)} chars)"
                else:
                    masked[sec.name][f.key] = v
        return {"sections": masked}

    @app.post("/api/apply")
    async def apply(body: Dict[str, Any]):
        section = body.get("section", "")
        key = body.get("key", "")
        value = str(body.get("value", ""))
        if not section or not key:
            raise HTTPException(400, "section and key required")
        actions = apply_change(section, key, value)
        if "error" in actions:
            raise HTTPException(400, actions["error"])
        return {"ok": True, "actions": actions}

    @app.post("/api/reload")
    async def reload():
        return {"ok": True}

    return app


# ---------------------------------------------------------------------------
# CLI entry
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="via54algo webui",
        description="轻量 Web 配置界面 (默认 127.0.0.1:8765)",
    )
    p.add_argument("--host", default="127.0.0.1", help="绑定地址 (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=0,
                   help="端口 (default: VIA54_WEBUI_PORT 或 8765)")
    p.add_argument("--reload", action="store_true", help="启用 uvicorn 自动重载 (dev)")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # 默认端口解析
    if args.port == 0:
        try:
            from _config_schema import _all_env_sources  # type: ignore
            env = _all_env_sources()
            args.port = int(env.get("VIA54_WEBUI_PORT", "8765"))
        except Exception:
            args.port = 8765

    try:
        import uvicorn  # noqa: F401
    except ImportError:
        print("[via54algo webui] uvicorn not installed.", file=sys.stderr)
        print("  install: pip install uvicorn", file=sys.stderr)
        return 1

    app = _make_app()
    print(f"via54algo webui → http://{args.host}:{args.port}")
    print("  Ctrl-C to stop.")
    print(f"  sections loaded: {len(SECTIONS)} ({', '.join(s.name for s in SECTIONS)})")
    import uvicorn
    uvicorn.run(app, host=args.host, port=args.port, log_level="info", reload=args.reload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
