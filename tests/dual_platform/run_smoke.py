#!/usr/bin/env python3
"""Pure-stdlib smoke test for the dual-platform integration (no pytest needed).

Run: `python3 tests/dual_platform/run_smoke.py`
Exits 0 if all checks pass, 1 on first failure.

Verifies:
    1. hermes skill is reachable + scripts present
    2. local cache (raw_txt + INTEGRATED_REFERENCE.md) has 18 docs
    3. llm_providers.yaml registers `zhipu` and `minimax-global`
    4. .env.example exposes ZHIPU_* and MINIMAX_GLOBAL_* keys
    5. fallback_chain is untouched (3 slots: minimax-cn → sensenova → deepseek)
    6. default is minimax-cn / MiniMax-M3 (preserved)
    7. algorithm adapter modules import cleanly
"""
from __future__ import annotations

import importlib
import sys
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))


def _ensure_yaml():
    """PyYAML may or may not be installed; load yaml if available, else skip yaml tests."""
    try:
        import yaml  # noqa: F401
        return True
    except ImportError:
        return False


def check(label, cond, detail=""):
    ok = bool(cond)
    icon = "✓" if ok else "✗"
    suffix = f"  ({detail})" if detail else ""
    print(f"  {icon} {label}{suffix}")
    return ok


def main():
    has_yaml = _ensure_yaml()
    print(f"via54algo dual-platform smoke (yaml: {'✓' if has_yaml else '✗ (some checks skipped)'})\n")
    if not has_yaml:
        print("  ⚠ PyYAML not installed; yaml-level checks will be skipped.")
        print("    Fix: .venv-test/bin/pip install pyyaml\n")
    failures = 0
    n_checks = 0

    # --- 1. hermes skill ---
    print("# 1. hermes skill availability")
    p = Path("/root/.hermes/skills/dual-platform-docs-fetcher")
    n_checks += 1
    failures += not check("hermes skill dir exists", p.is_dir(), str(p))
    n_checks += 1
    failures += not check("fetch_one.py present", (p / "fetch_one.py").is_file())
    n_checks += 1
    failures += not check("integrate.py present", (p / "integrate.py").is_file())

    # --- 2. local cache ---
    print("\n# 2. local cache (via54algo docs/llm/dual-platform)")
    from algorithm.inference.dual_platform_skill_loader import (
        LOCAL_INTEGRATED_REF, LOCAL_RAW_TXT_DIR,
    )
    n_checks += 1
    failures += not check("INTEGRATED_REFERENCE.md present",
                          LOCAL_INTEGRATED_REF.is_file(),
                          str(LOCAL_INTEGRATED_REF))
    n_checks += 1
    failures += not check("INTEGRATED_REFERENCE.md size > 4KB",
                          LOCAL_INTEGRATED_REF.is_file() and
                          LOCAL_INTEGRATED_REF.stat().st_size > 4000,
                          f"{LOCAL_INTEGRATED_REF.stat().st_size if LOCAL_INTEGRATED_REF.exists() else 0}B")
    files = list(LOCAL_RAW_TXT_DIR.glob("*.txt")) if LOCAL_RAW_TXT_DIR.is_dir() else []
    n_checks += 1
    failures += not check("raw_txt/ has ≥18 docs", len(files) >= 18, f"{len(files)} files")

    # --- 3. llm_providers.yaml ---
    print("\n# 3. llm_providers.yaml additions")
    if has_yaml:
        import yaml
        with open(REPO / "config" / "llm_providers.yaml") as f:
            d = yaml.safe_load(f)
        names = {p["name"] for p in d["providers"]}
        n_checks += 1
        failures += not check("zhipu provider present", "zhipu" in names)
        n_checks += 1
        failures += not check("minimax-global provider present", "minimax-global" in names)

        by_name = {p["name"]: p for p in d["providers"]}
        zp = by_name["zhipu"]
        n_checks += 1
        failures += not check(
            "zhipu.base_url = open.bigmodel.cn/api/paas/v4",
            zp["base_url_default"] == "https://open.bigmodel.cn/api/paas/v4",
            zp["base_url_default"],
        )
        n_checks += 1
        failures += not check("zhipu.api_key_env = ZHIPU_API_KEY",
                              zp["api_key_env"] == "ZHIPU_API_KEY")
        glm_models = {m["id"] for m in zp["models"]}
        for model in ("glm-5.2", "glm-4-flash"):
            n_checks += 1
            failures += not check(f"zhipu exposes {model}", model in glm_models)

        mg = by_name["minimax-global"]
        n_checks += 1
        failures += not check(
            "minimax-global.base_url = api.minimax.io/anthropic",
            mg["base_url_default"] == "https://api.minimax.io/anthropic",
        )

    # --- 4. .env.example ---
    print("\n# 4. .env.example additions")
    body = (REPO / ".env.example").read_text()
    for key in ("ZHIPU_API_KEY", "ZHIPU_BASE_URL",
                "MINIMAX_GLOBAL_API_KEY", "MINIMAX_GLOBAL_BASE_URL"):
        n_checks += 1
        failures += not check(f".env.example has {key}", key + "=" in body)

    # --- 5. fallback chain preserved (铁律) ---
    print("\n# 5. fallback_chain + default preserved (⚠ 铁律)")
    if has_yaml:
        import yaml
        with open(REPO / "config" / "llm_providers.yaml") as f:
            d = yaml.safe_load(f)
        n_checks += 1
        failures += not check(
            "default = minimax-cn / MiniMax-M3",
            d["default"] == {"provider": "minimax-cn", "model": "MiniMax-M3"},
            str(d["default"]),
        )
        chain = d.get("fallback_chain") or []
        n_checks += 1
        failures += not check("chain has 3 slots", len(chain) == 3, f"{len(chain)} slots")
        n_checks += 1
        failures += not check(
            "chain order = minimax-cn → sensenova → deepseek",
            [c["provider"] for c in chain] == ["minimax-cn", "sensenova", "deepseek"],
            " → ".join(c["provider"] for c in chain),
        )

    # --- 6. adapter modules ---
    print("\n# 6. adapter modules import cleanly")
    for mod_name in ("zhipu_chat", "zhipu_file_parser", "minimax_mcp_client",
                     "dual_platform_skill_loader"):
        n_checks += 1
        try:
            importlib.import_module(f"algorithm.inference.{mod_name}")
            check(f"algorithm.inference.{mod_name}", True)
        except Exception as e:
            check(f"algorithm.inference.{mod_name}", False, str(e)[:80])
            failures += 1
    try:
        importlib.import_module("algorithm.cli.dual_platform")
        check("algorithm.cli.dual_platform", True)
    except Exception as e:
        check("algorithm.cli.dual_platform", False, str(e)[:80])
        failures += 1

    # --- 7. zhipu / minimax metadata ---
    print("\n# 7. adapter metadata")
    from algorithm.inference.zhipu_chat import CHAT_MODELS, health_probe
    h = health_probe()
    n_checks += 1
    failures += not check("zhipu chat base_url", h["base_url"] ==
                          "https://open.bigmodel.cn/api/paas/v4")
    n_checks += 1
    failures += not check("zhipu chat default model = glm-5.2",
                          "glm-5.2" in CHAT_MODELS)
    from algorithm.inference.zhipu_file_parser import VALID_TOOLS
    for t in ("prime", "expert", "lite"):
        n_checks += 1
        failures += not check(f"file-parser tool '{t}'", t in VALID_TOOLS)
    from algorithm.inference.minimax_mcp_client import TOOL_NAMES
    n_checks += 1
    failures += not check("minimax-mcp toolset has text_to_audio",
                          "text_to_audio" in TOOL_NAMES)
    n_checks += 1
    failures += not check("minimax-mcp toolset has music_generation",
                          "music_generation" in TOOL_NAMES)

    # --- summary ---
    print(f"\n{'='*60}")
    print(f"# {n_checks - failures}/{n_checks} checks passed")
    if failures:
        print(f"# ✗ {failures} FAILURES")
        return 1
    print("# ✓ ALL GREEN — dual-platform integration is consistent")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
