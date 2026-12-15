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
        <svg width="28" height="28" viewBox="0 0 32 32" fill="none">
          <rect x="2" y="2" width="28" height="28" rx="8" fill="#111318"/>
          <path d="M9 11.5L16 21.5L23 11.5" stroke="#FFFFFF" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
          <circle cx="16" cy="9.5" r="2" fill="#0866FF"/>
        </svg>
      </span>
      <span class="logo-dark" aria-hidden="true">
        <svg width="28" height="28" viewBox="0 0 32 32" fill="none">
          <rect x="2" y="2" width="28" height="28" rx="8" fill="#F5F7FA"/>
          <path d="M9 11.5L16 21.5L23 11.5" stroke="#111215" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
          <circle cx="16" cy="9.5" r="2" fill="#0A84FF"/>
        </svg>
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
