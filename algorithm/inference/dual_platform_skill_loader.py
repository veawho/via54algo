#!/usr/bin/env python3
"""Dual-platform docs fetcher skill loader.

This module bridges to the **hermes-side** skill at
`<HERMES_HOME>/skills/dual-platform-docs-fetcher/` (single source of truth for
the fetch / integrate scripts `fetch_one.py` + `integrate.py`).

via54algo 引用的方式:
    from algorithm.inference.dual_platform_skill_loader import fetch_one, integrate

这是 reference loader — via54algo 不复制 fetch 脚本, 避免双份真相.
若 hermes skill 缺失, 走 fallback: 直接用 urllib + stdlib html.parser 兜底.

跨平台路径解析 (2026-08-11 加固):
  - 优先级: VIA54_HERMES_HOME env → HERMES_HOME env → platform_paths.HERMES_HOME
            → $HOME/.hermes → /root/.hermes (legacy host service 兼容)
  - 老代码读到的 HERMES_SKILL_DIR / HERMES_FETCH / HERMES_INTEGRATE 仍是 Path 对象,
    行为不变; 唯一起点从硬编码 /root/... 改为可配置.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


def _resolve_hermes_home() -> Path:
    """解析 HERMES_HOME — 五层 fallback, 全部跨平台.

    顺序 (高 → 低优先):
      1. 环境变量 VIA54_HERMES_HOME   (来自 unit template / 显式 export)
      2. 环境变量 HERMES_HOME         (linux host service 标准)
      3. platform_paths.HERMES_HOME   (linux root / macOS / Windows 默认值)
      4. $HOME/.hermes                (普通用户兜底, 若已存在)
      5. /root/.hermes                (legacy host service 兼容)
    """
    for key in ("VIA54_HERMES_HOME", "HERMES_HOME"):
        v = os.environ.get(key)
        if v:
            return Path(v)
    try:
        from platform_paths import HERMES_HOME
        return HERMES_HOME
    except ImportError:
        pass
    home = Path(os.environ.get("HOME", "/root"))
    cand = home / ".hermes"
    if cand.is_dir():
        return cand
    legacy = Path("/root/.hermes")
    if legacy.is_dir():
        return legacy
    # 最后兜底: 返回 platform_paths 默认 (可能不存在, 由上层 is_*_present() 处理)
    return home / ".hermes"


# === hermes skill 路径 (SSOT, 通过 _resolve_hermes_home() 跨平台) ===
# 设计: 这些常量是 module-level 缓存的 Path, 但底下 _HERMES_HOME 通过
# funcattrs.cached_property 等价物 (自己实现一个) 保证 env var 变更后
# 调用 reload_paths() 即可重读.
#
# ⚠ 调用方修改 VIA54_HERMES_HOME 后必须调 reload_paths() 让常量生效.
#    正常用法: env 在 service 启动前 export → 第一次 import 就解析对.
_HERMES_HOME: Path = _resolve_hermes_home()
HERMES_SKILL_DIR: Path = _HERMES_HOME / "skills" / "dual-platform-docs-fetcher"
HERMES_FETCH: Path = HERMES_SKILL_DIR / "fetch_one.py"
HERMES_INTEGRATE: Path = HERMES_SKILL_DIR / "integrate.py"
HERMES_RESEARCH_DIR: Path = _HERMES_HOME / "research" / "dual-platform-integration"
LOCAL_DUAL_PLATFORM_DIR: Path = Path(__file__).resolve().parents[2] / "docs" / "llm" / "dual-platform"
LOCAL_INTEGRATED_REF: Path = LOCAL_DUAL_PLATFORM_DIR / "INTEGRATED_REFERENCE.md"
LOCAL_RAW_TXT_DIR: Path = LOCAL_DUAL_PLATFORM_DIR / "raw_txt"


def reload_paths() -> None:
    """重读所有路径常量 (从 env / platform_paths). 调用方改 VIA54_HERMES_HOME 后必须调一次."""
    global _HERMES_HOME, HERMES_SKILL_DIR, HERMES_FETCH, HERMES_INTEGRATE, HERMES_RESEARCH_DIR
    _HERMES_HOME = _resolve_hermes_home()
    HERMES_SKILL_DIR = _HERMES_HOME / "skills" / "dual-platform-docs-fetcher"
    HERMES_FETCH = HERMES_SKILL_DIR / "fetch_one.py"
    HERMES_INTEGRATE = HERMES_SKILL_DIR / "integrate.py"
    HERMES_RESEARCH_DIR = _HERMES_HOME / "research" / "dual-platform-integration"


def is_hermes_skill_available() -> bool:
    """True iff the hermes dual-platform skill is installed and has its scripts."""
    return HERMES_FETCH.is_file() and HERMES_INTEGRATE.is_file()


def is_local_cache_present() -> bool:
    """True iff via54algo has a populated local cache (raw_txt + integrated ref)."""
    return LOCAL_INTEGRATED_REF.is_file() and LOCAL_RAW_TXT_DIR.is_dir() and any(LOCAL_RAW_TXT_DIR.iterdir())


def _import_module_from_path(path: Path, name: str):
    """Import a Python script by file path, returning the module object."""
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot import spec from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod  # 注册, 防止内部互相 import
    spec.loader.exec_module(mod)
    return mod


def fetch_one(url: str, *, raw_html: bool = False) -> Dict[str, Any]:
    """Fetch & parse one doc page via the hermes skill.

    Returns {"text": ..., "html": ..., "url": ..., "ok": True/False, ...}.
    Falls back to a minimal urllib-based fetcher if hermes is unavailable.
    """
    if is_hermes_skill_available():
        mod = _import_module_from_path(HERMES_FETCH, "hermes_dp_fetch_one")
        return mod.fetch_one(url, raw_html=raw_html)
    # fallback: 内置简易抓取
    return _fallback_fetch_one(url, raw_html=raw_html)


def integrate(raw_dir: Optional[Path] = None, out_path: Optional[Path] = None) -> Dict[str, Any]:
    """Re-generate INTEGRATED_REFERENCE.md from raw_txt/ via hermes integrate.py."""
    raw_dir = Path(raw_dir) if raw_dir else LOCAL_RAW_TXT_DIR
    out_path = Path(out_path) if out_path else LOCAL_INTEGRATED_REF
    if is_hermes_skill_available():
        mod = _import_module_from_path(HERMES_INTEGRATE, "hermes_dp_integrate")
        return mod.integrate(raw_dir=raw_dir, out_path=out_path)
    raise RuntimeError(
        f"hermes skill not found at {HERMES_SKILL_DIR}; "
        f"manual integrate: run {HERMES_INTEGRATE} --raw {raw_dir} --out {out_path}"
    )


def health() -> Dict[str, Any]:
    """Quick status — used by `via54algo dual-platform health` subcommand."""
    return {
        "hermes_skill_available": is_hermes_skill_available(),
        "hermes_skill_path": str(HERMES_SKILL_DIR),
        "hermes_home_resolved": str(_HERMES_HOME),
        "local_cache_present": is_local_cache_present(),
        "local_dual_platform_dir": str(LOCAL_DUAL_PLATFORM_DIR),
        "integrated_ref": str(LOCAL_INTEGRATED_REF),
        "integrated_ref_bytes": LOCAL_INTEGRATED_REF.stat().st_size if LOCAL_INTEGRATED_REF.is_file() else 0,
        "raw_txt_count": sum(1 for _ in LOCAL_RAW_TXT_DIR.glob("*.txt")) if LOCAL_RAW_TXT_DIR.is_dir() else 0,
    }


def _fallback_fetch_one(url: str, *, raw_html: bool = False) -> Dict[str, Any]:
    """Urllib + stdlib html.parser fallback. Used only if hermes skill missing."""
    try:
        import urllib.request
        import urllib.error
        from html.parser import HTMLParser

        req = urllib.request.Request(url, headers={"User-Agent": "via54algo/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = resp.getcode() or 200

        if raw_html:
            return {"url": url, "ok": 200 == status, "html": raw, "status": status}

        # strip tags roughly
        class _Strip(HTMLParser):
            def __init__(self):
                super().__init__()
                self.parts = []
                self.skip = 0
            def handle_starttag(self, tag, attrs):
                if tag in ("script", "style", "nav", "header", "footer"):
                    self.skip += 1
            def handle_endtag(self, tag):
                if tag in ("script", "style", "nav", "header", "footer") and self.skip:
                    self.skip -= 1
            def handle_data(self, d):
                if not self.skip:
                    self.parts.append(d)

        s = _Strip(); s.feed(raw)
        text = "\n".join(line.strip() for line in "".join(s.parts).splitlines() if line.strip())
        return {"url": url, "ok": 200 == status, "text": text, "status": status}
    except Exception as e:
        return {"url": url, "ok": False, "error": str(e)[:300]}


if __name__ == "__main__":
    print(json.dumps(health(), indent=2, ensure_ascii=False))
