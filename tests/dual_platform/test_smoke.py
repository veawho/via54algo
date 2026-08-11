#!/usr/bin/env python3
"""Smoke test for the dual-platform integration.

Verifies (without network calls):
    1. hermes skill is reachable + scripts present
    2. local cache (raw_txt + INTEGRATED_REFERENCE.md) has 18 docs
    3. llm_providers.yaml registers `zhipu` and `minimax-global`
    4. .env.example exposes ZHIPU_* and MINIMAX_GLOBAL_* keys
    5. fallback_chain is untouched (3 slots: minimax-cn → sensenova → deepseek)
    6. default is minimax-cn / MiniMax-M3 (preserved)
    7. algorithm adapter modules import cleanly
"""
from __future__ import annotations

import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))


def test_hermes_skill_present():
    p = Path("/root/.hermes/skills/dual-platform-docs-fetcher")
    assert p.is_dir(), f"hermes skill dir missing: {p}"
    assert (p / "fetch_one.py").is_file(), "fetch_one.py missing"
    assert (p / "integrate.py").is_file(), "integrate.py missing"


def test_local_cache_present():
    from algorithm.inference.dual_platform_skill_loader import (
        LOCAL_INTEGRATED_REF, LOCAL_RAW_TXT_DIR,
    )
    assert LOCAL_INTEGRATED_REF.is_file(), "INTEGRATED_REFERENCE.md missing"
    assert LOCAL_RAW_TXT_DIR.is_dir(), "raw_txt/ missing"
    files = list(LOCAL_RAW_TXT_DIR.glob("*.txt"))
    assert len(files) >= 18, f"raw_txt should have ≥18 docs, got {len(files)}"
    assert LOCAL_INTEGRATED_REF.stat().st_size > 4000, "INTEGRATED_REFERENCE.md too small"


def test_yaml_has_zhipu_and_minimax_global():
    with open(REPO / "config" / "llm_providers.yaml") as f:
        d = yaml.safe_load(f)
    names = {p["name"] for p in d["providers"]}
    assert "zhipu" in names, "zhipu provider missing from llm_providers.yaml"
    assert "minimax-global" in names, "minimax-global provider missing"

    by_name = {p["name"]: p for p in d["providers"]}
    zp = by_name["zhipu"]
    assert zp["base_url_default"] == "https://open.bigmodel.cn/api/paas/v4", \
        f"zhipu base_url should be open.bigmodel.cn, got {zp['base_url_default']}"
    assert zp["api_key_env"] == "ZHIPU_API_KEY"
    glm_models = {m["id"] for m in zp["models"]}
    assert "glm-5.2" in glm_models, "zhipu should expose glm-5.2"
    assert "glm-4-flash" in glm_models, "zhipu should expose glm-4-flash (Batch free)"

    mg = by_name["minimax-global"]
    assert mg["base_url_default"] == "https://api.minimax.io/anthropic"
    assert mg["api_key_env"] == "MINIMAX_GLOBAL_API_KEY"


def test_env_example_has_new_keys():
    with open(REPO / ".env.example") as f:
        body = f.read()
    for key in ("ZHIPU_API_KEY", "ZHIPU_BASE_URL",
                "MINIMAX_GLOBAL_API_KEY", "MINIMAX_GLOBAL_BASE_URL"):
        assert key + "=" in body, f"{key} missing from .env.example"


def test_fallback_chain_preserved():
    """Hard rule: don't touch the 3-slot chain."""
    with open(REPO / "config" / "llm_providers.yaml") as f:
        d = yaml.safe_load(f)
    chain = d.get("fallback_chain") or []
    assert len(chain) == 3, f"chain should have exactly 3 slots, got {len(chain)}"
    assert d["default"] == {"provider": "minimax-cn", "model": "MiniMax-M3"}, \
        f"default should be minimax-cn/MiniMax-M3; got {d['default']}"
    providers_in_chain = [c["provider"] for c in chain]
    expected = ["minimax-cn", "sensenova", "deepseek"]
    assert providers_in_chain == expected, \
        f"fallback_chain providers should be {expected}; got {providers_in_chain}"


def test_adapter_modules_import_cleanly():
    from algorithm.inference import zhipu_chat            # noqa: F401
    from algorithm.inference import zhipu_file_parser     # noqa: F401
    from algorithm.inference import minimax_mcp_client    # noqa: F401
    from algorithm.inference import dual_platform_skill_loader  # noqa: F401
    from algorithm.cli import dual_platform                # noqa: F401


def test_zhipu_chat_health_probe_no_network():
    from algorithm.inference.zhipu_chat import health_probe, CHAT_MODELS
    h = health_probe()
    assert h["provider"] == "zhipu"
    assert h["base_url"] == "https://open.bigmodel.cn/api/paas/v4"
    assert "glm-5.2" in CHAT_MODELS


def test_zhipu_file_parser_validates_tool_type():
    from algorithm.inference.zhipu_file_parser import VALID_TOOLS
    assert "prime" in VALID_TOOLS
    assert "expert" in VALID_TOOLS
    assert "lite" in VALID_TOOLS


def test_minimax_mcp_tool_set():
    from algorithm.inference.minimax_mcp_client import TOOL_NAMES
    expected = {"text_to_audio", "voice_clone", "music_generation",
                "generate_video", "text_to_image", "image_to_video"}
    assert expected.issubset(set(TOOL_NAMES))


def test_skill_loader_health():
    from algorithm.inference.dual_platform_skill_loader import health
    h = health()
    assert h["hermes_skill_available"] is True
    assert h["raw_txt_count"] >= 18
    assert h["integrated_ref_bytes"] > 4000
