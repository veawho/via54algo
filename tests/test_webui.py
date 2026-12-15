#!/usr/bin/env python3
"""Tests for via54algo WebUI (algorithm/cli/webui.py)."""
from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from algorithm.cli import webui


def test_index_html_marvis_hig_and_preserved_contracts():
    app = webui._make_app()
    client = TestClient(app)

    res = client.get("/")
    assert res.status_code == 200
    html = res.text

    # Light default + Dark toggle persisted in localStorage['via54_theme']
    assert 'data-theme="light"' in html
    assert '[data-theme="dark"]' in html
    assert 'via54_theme' in html
    assert "setTheme('light')" in html
    assert "setTheme('dark')" in html

    # Marvis x macOS Liquid Glass HIG visual tokens & structure
    for token in (
        "--v54-bg:",
        "--v54-glass:",
        "--v54-glass-blur:",
        "tabular-nums",
        "v54-navbar",
        "v54-sidebar",
        "v54-workspace",
        "v54-kpi-grid",
        "v54-terminal",
        "v54-seg",
        "v54-pill",
    ):
        assert token in html, f"missing HIG token/class: {token}"

    # 100% preserved DOM IDs
    for dom_id in ('id="sections"', 'id="content"', 'id="toast"'):
        assert dom_id in html, f"missing preserved DOM id: {dom_id}"

    # 100% preserved JS handlers and functions
    for js_sym in (
        "function api(",
        "function toast(",
        "function renderSidebar(",
        "function setActive(",
        "function fieldInput(",
        "function onEdit(",
        "function renderMain(",
        "async function reloadAll(",
        "async function saveAll(",
        "async function init(",
        'onclick="reloadAll()"',
        'onclick="saveAll()"',
    ):
        assert js_sym in html, f"missing preserved JS symbol: {js_sym}"


def test_api_health_sections_current_reload(monkeypatch):
    monkeypatch.setattr(
        webui,
        "load_current",
        lambda: {
            "llm": {"DEFAULT_PROVIDER": "minimax-cn", "MINIMAX_CN_API_KEY": "sk-secret-value-12345"},
            "telegram": {"TELEGRAM_BOT_TOKEN": ""},
            "service": {"VIA54_LOG_LEVEL": "INFO", "VIA54_WEBUI_PORT": "8765"},
        },
    )
    app = webui._make_app()
    client = TestClient(app)

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json() == {"status": "ok", "service": "via54algo-webui", "version": "0.5.0"}

    r_sec = client.get("/api/sections")
    assert r_sec.status_code == 200
    names = [s["name"] for s in r_sec.json()["sections"]]
    assert names == ["llm", "telegram", "service"]

    r_cur = client.get("/api/current")
    assert r_cur.status_code == 200
    cur = r_cur.json()["sections"]
    assert cur["llm"]["DEFAULT_PROVIDER"] == "minimax-cn"
    assert cur["llm"]["MINIMAX_CN_API_KEY"] == "************ (21 chars)"
    assert cur["telegram"]["TELEGRAM_BOT_TOKEN"] == ""
    assert cur["service"]["VIA54_WEBUI_PORT"] == "8765"

    r_reload = client.post("/api/reload")
    assert r_reload.status_code == 200
    assert r_reload.json() == {"ok": True}


def test_api_apply_validation_and_success(monkeypatch):
    calls = []

    def fake_apply(section: str, key: str, value: str):
        calls.append((section, key, value))
        if section == "bad":
            return {"error": "unknown section bad"}
        return {".env": "updated"}

    monkeypatch.setattr(webui, "apply_change", fake_apply)
    app = webui._make_app()
    client = TestClient(app)

    r_missing = client.post("/api/apply", json={"section": "", "key": ""})
    assert r_missing.status_code == 400

    r_err = client.post("/api/apply", json={"section": "bad", "key": "X", "value": "1"})
    assert r_err.status_code == 400

    r_ok = client.post("/api/apply", json={"section": "service", "key": "VIA54_LOG_LEVEL", "value": "DEBUG"})
    assert r_ok.status_code == 200
    assert r_ok.json() == {"ok": True, "actions": {".env": "updated"}}
    assert ("service", "VIA54_LOG_LEVEL", "DEBUG") in calls


def test_cli_parser_defaults():
    args = webui.build_parser().parse_args([])
    assert args.host == "127.0.0.1"
    assert args.port == 0
    assert args.reload is False
