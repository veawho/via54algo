#!/usr/bin/env python3
"""Provider Adapter — lightweight abstraction over (provider, model) pairs.

Why this exists (vs OpenClaw `ai/` 22 exports):
    - OpenClaw's TypeScript monorepo has runtime contracts for streaming,
      tool calls, multimodal blocks, etc. We are a Python single-process bot
      that wraps the Pi CLI in a subprocess. We do NOT need 22 exports — we
      need exactly the contract surface used by pi_pool: name, priority,
      availability probe, and a chat() entry that delegates to
      _run_pi_rpc_once() with the right (provider, model) tuple.

铁律 (deterministic fallback chain):
    pi_pool.DEFAULT_FALLBACK_CHAIN = [
        ("minimax-cn", "MiniMax-M3"),
        ("sensenova", "deepseek-v4-flash"),
        ("deepseek", "deepseek-v4-flash"),
    ]
    是生产安全契约, 不可被 yaml/.env 改写. 本模块只:
      - 从 config/llm_providers.yaml 加载 provider registry (元数据, 不决定顺序)
      - 让所有 yaml 中注册的 provider 都能通过 CLI 切换 (vi `via54algo llm use`)
      - 但默认 chain 仍然是上面的硬编码 (legacy / 安全)

LLM 配置入口:
    用户级: `via54algo llm {list, use, test, health, add}`
    文件级: config/llm_providers.yaml (本文件 schema 文档)
            .env (各 provider 的 *_API_KEY / *_BASE_URL)

Surface area (intentionally minimal):
    class ProviderAdapter(ABC):
        name: str
        model: str
        priority: int           # lower = higher in the chain
        is_available() -> bool  # cheap probe (env / config presence)
        chat(prompt, cwd, timeout, on_progress, ...) -> PiResult

This module does NOT replace pi_pool.run_pi_rpc; it sits beside it and lets
callers introspect / override the chain without rewriting subprocess glue.
"""
from __future__ import annotations

import logging
import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

# Re-use PiResult so callers get the same shape they already know.
try:
    from pi_pool import PiResult  # type: ignore  # noqa: E402
except ImportError:  # pragma: no cover
    @dataclass
    class PiResult:  # minimal fallback for tooling that imports this module standalone
        text: str = ""
        events_count: int = 0
        elapsed: float = 0.0
        model: str = "none"
        error: Optional[str] = None
        provider: Optional[str] = None

log = logging.getLogger("provider-adapter")


# ---------------------------------------------------------------------------
# LLM Provider Registry (loaded from config/llm_providers.yaml)
# ---------------------------------------------------------------------------

_REGISTRY_CACHE: Optional[dict] = None


def _repo_root() -> Path:
    """Locate via54algo repo root regardless of CWD.

    Layout: <repo>/algorithm/workers/provider_adapter.py  →  <repo>/config/llm_providers.yaml
    """
    here = Path(__file__).resolve().parent        # algorithm/workers/
    return here.parent.parent                     # <repo>/


def _registry_path() -> Path:
    return _repo_root() / "config" / "llm_providers.yaml"


def _load_registry(force: bool = False) -> dict:
    """Load + cache the LLM provider registry from config/llm_providers.yaml.

    Returns an empty registry on any parse error (so CLI doesn't crash on
    a typo). Real callers (pi_pool) treat the fallback chain as the source
    of truth, so an empty registry just means 'no additional metadata'.
    """
    global _REGISTRY_CACHE
    if _REGISTRY_CACHE is not None and not force:
        return _REGISTRY_CACHE
    try:
        import yaml  # type: ignore
        with open(_registry_path(), "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except ImportError:
        log.warning("PyYAML not installed; provider registry metadata disabled")
        data = {"providers": [], "default": {}, "fallback_chain": []}
    except FileNotFoundError:
        log.warning("llm_providers.yaml not found at %s", _registry_path())
        data = {"providers": [], "default": {}, "fallback_chain": []}
    except Exception as e:
        log.warning("Failed to load llm_providers.yaml: %s", e)
        data = {"providers": [], "default": {}, "fallback_chain": []}
    _REGISTRY_CACHE = data
    return data


def reload_registry() -> dict:
    """Force-reload the registry (used after `via54algo llm` edits)."""
    return _load_registry(force=True)


def get_registry() -> dict:
    return _load_registry()


def list_providers() -> List[dict]:
    """Return the list of provider entries from the registry."""
    return list(_load_registry().get("providers") or [])


def get_default() -> Tuple[str, str]:
    """Return (provider, model) from registry.default, fallback to hardcoded."""
    reg = _load_registry()
    d = reg.get("default") or {}
    return (d.get("provider") or "minimax-cn", d.get("model") or "MiniMax-M3")


def get_provider(name: str) -> Optional[dict]:
    """Return the registry entry for a provider name (case-sensitive)."""
    for p in list_providers():
        if p.get("name") == name:
            return p
    return None


def is_provider_configured(name: str) -> bool:
    """Cheap probe: is the provider's API key env var set?

    Used by `via54algo llm health` and the CLI to color rows green/red.
    Does NOT perform network calls.
    """
    p = get_provider(name)
    if not p:
        return False
    key_env = p.get("api_key_env")
    if not key_env:
        return False
    val = os.environ.get(key_env) or ""
    # Local providers (ollama) accept any non-empty string.
    if p.get("region") == "local":
        return bool(val.strip())
    return bool(val.strip()) and val.strip().lower() not in {"your_api_key", "changeme", "xxx"}


def describe_chain() -> List[dict]:
    """Return the registry.fallback_chain entries (for CLI display only)."""
    return list(_load_registry().get("fallback_chain") or [])


# ---------------------------------------------------------------------------
# Legacy chain adapter layer (kept for backwards compatibility)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProviderSpec:
    """Static identity of a (provider, model) pair — frozen so chains are immutable."""
    name: str
    model: str
    priority: int            # lower number = tried first
    notes: str = ""

    def label(self) -> str:
        return f"{self.name}/{self.model}"


class ProviderAdapter(ABC):
    """Abstract contract — every concrete adapter is a thin (provider, model) wrapper."""

    spec: ProviderSpec

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def model(self) -> str:
        return self.spec.model

    @property
    def priority(self) -> int:
        return self.spec.priority

    @abstractmethod
    def is_available(self) -> bool:
        """Cheap synchronous availability probe.

        Must NOT perform network calls. Should check:
          - provider CLI is on PATH
          - required env vars are set
          - the model is locally cached (best-effort)
        """

    @abstractmethod
    def chat(
        self,
        prompt: str,
        cwd: str = "/root",
        timeout: int = 900,
        idle_timeout_sec: int = 300,
        on_progress: Optional[Callable[[str, dict], None]] = None,
        intent: str = "default",
    ) -> PiResult:
        """Run a single inference attempt and return a PiResult.

        Implementations should delegate to pi_pool._run_pi_rpc_once() with
        (provider=self.spec.name, model=self.spec.model).
        """


# ---------------------------------------------------------------------------
# Concrete adapters
# ---------------------------------------------------------------------------

class _PiSubprocessAdapter(ProviderAdapter):
    """Base for adapters that delegate to the Pi CLI subprocess."""

    def __init__(self, spec: ProviderSpec):
        self.spec = spec

    def is_available(self) -> bool:
        # Cheap: pi binary on PATH + provider name is registered.
        from shutil import which
        if which("pi") is None:
            log.debug("adapter %s unavailable: 'pi' CLI not on PATH", self.spec.label())
            return False
        # Provider-specific env presence via registry (yaml) — single source of truth.
        if not is_provider_configured(self.spec.name):
            log.debug("adapter %s unavailable: registry env unset", self.spec.label())
            return False
        return True

    def chat(
        self,
        prompt: str,
        cwd: str = "/root",
        timeout: int = 900,
        idle_timeout_sec: int = 300,
        on_progress: Optional[Callable[[str, dict], None]] = None,
        intent: str = "default",
    ) -> PiResult:
        # Late import: avoid hard dependency at module load (lets unit tests
        # mock pi_pool without dragging the subprocess stack).
        try:
            from pi_pool import _run_pi_rpc_once  # type: ignore
            result = _run_pi_rpc_once(
                prompt=prompt,
                cwd=cwd,
                model=self.spec.model,
                provider=self.spec.name,
                timeout=timeout,
                idle_timeout_sec=idle_timeout_sec,
                on_progress=on_progress,
                heartbeat_sec=3.0,
                terminate_grace_sec=5.0,
                intent=intent,
            )
        except ImportError:
            # Provider_health tests / standalone CLI usage — fall back to a stub result
            return PiResult(text="", events_count=0, elapsed=0.0,
                            model=self.spec.model, provider=self.spec.name,
                            error="pi_pool not importable (standalone mode)")
        # 铁律规则：即使结果返回了，也要检查是否包含错误
        if result and result.error:
            self._trigger_rootcause(result.error, prompt, cwd, intent)
        return result

    def _trigger_rootcause(self, error: str, prompt: str, cwd: str, intent: str) -> None:
        """铁律规则：provider 失败时触发根因分析（非阻塞，只记录日志）。"""
        try:
            try:
                from rootcause_analyzer import get_analyzer  # type: ignore
            except ImportError:
                return
            rca = get_analyzer()
            rc_result = rca.analyze_error(
                error=error,
                provider=self.spec.name,
                context={
                    "model": self.spec.model,
                    "prompt_len": len(prompt),
                    "cwd": cwd,
                    "intent": intent,
                    "priority": self.spec.priority,
                },
            )
            if rc_result:
                log.warning(
                    f"铁律: {self.spec.label()} 失败分析 -> "
                    f"{rc_result.category}/{rc_result.severity} "
                    f"{rc_result.root_cause[:80]}"
                )
                if rc_result.alternatives:
                    log.info(f"铁律备选: {', '.join(rc_result.alternatives[:2])}")
        except Exception as rce:
            log.debug(f"铁律 provider 分析降级: {rce}")


class MiniMaxAdapter(_PiSubprocessAdapter):
    """Primary adapter — MiniMax M3 via the minimax-cn provider."""

    def __init__(self):
        super().__init__(ProviderSpec(
            name="minimax-cn",
            model="MiniMax-M3",
            priority=10,
            notes="primary, default for most intents",
        ))


class SensenovaAdapter(_PiSubprocessAdapter):
    """Fallback 1 — DeepSeek v4 Flash via Sensenova gateway."""

    def __init__(self):
        super().__init__(ProviderSpec(
            name="sensenova",
            model="deepseek-v4-flash",
            priority=20,
            notes="fallback when primary is rate-limited (429/5xx)",
        ))


class DeepSeekAdapter(_PiSubprocessAdapter):
    """Fallback 2 — DeepSeek v4 Flash via official DeepSeek API."""

    def __init__(self):
        super().__init__(ProviderSpec(
            name="deepseek",
            model="deepseek-v4-flash",
            priority=30,
            notes="last-resort fallback (deepseek official)",
        ))


# ---------------------------------------------------------------------------
# The deterministic fallback chain — DO NOT make this config-driven.
# Order encodes the production safety contract (best → cheapest).
# ---------------------------------------------------------------------------

DEFAULT_CHAIN: List[ProviderAdapter] = [
    MiniMaxAdapter(),
    SensenovaAdapter(),
    DeepSeekAdapter(),
]


def chain() -> List[ProviderAdapter]:
    """Return a sorted, deduplicated snapshot of the provider chain."""
    seen = set()
    out: List[ProviderAdapter] = []
    for adapter in sorted(DEFAULT_CHAIN, key=lambda a: a.priority):
        if adapter.spec.label() in seen:
            continue
        seen.add(adapter.spec.label())
        out.append(adapter)
    return out


def available() -> List[ProviderAdapter]:
    """Return only adapters that pass is_available()."""
    return [a for a in chain() if a.is_available()]


def as_tuples() -> List[tuple]:
    """Compatibility shim — return [(provider, model), ...] for pi_pool.run_pi_rpc."""
    return [(a.spec.name, a.spec.model) for a in chain()]


def find_and_chat(
    prompt: str,
    cwd: str = "/root",
    timeout: int = 900,
    idle_timeout_sec: int = 300,
    on_progress: Optional[Callable[[str, dict], None]] = None,
    intent: str = "default",
) -> PiResult:
    """Try each available provider in priority order until one succeeds.

    铁律规则：每次降级都记录根因，最终全部失败时触发完整分析。
    """
    errors: List[str] = []
    for adapter in chain():
        if not adapter.is_available():
            log.debug(f"铁律: {adapter.spec.label()} 不可用，跳过")
            errors.append(f"{adapter.spec.label()}: unavailable")
            continue
        try:
            log.info(f"铁律: 尝试 {adapter.spec.label()} (priority={adapter.priority})")
            result = adapter.chat(
                prompt=prompt,
                cwd=cwd,
                timeout=timeout,
                idle_timeout_sec=idle_timeout_sec,
                on_progress=on_progress,
                intent=intent,
            )
            if result and not result.error:
                return result
            if result and result.error:
                err = f"{adapter.spec.label()}: {result.error[:100]}"
                errors.append(err)
                log.warning(f"铁律降级: {err}")
        except Exception as e:
            err = f"{adapter.spec.label()}: {str(e)[:100]}"
            errors.append(err)
            log.warning(f"铁律降级: {err}")

    # 全部失败 → 触发完整根因分析
    error_summary = " | ".join(errors)
    log.error(f"铁律: 所有 provider 降级失败: {error_summary}")
    try:
        try:
            from rootcause_analyzer import get_analyzer  # type: ignore
            rca = get_analyzer()
            rc_result = rca.analyze_error(
                error=error_summary,
                context={
                    "prompt_len": len(prompt),
                    "cwd": cwd,
                    "intent": intent,
                    "provider_chain": [a.spec.label() for a in chain()],
                },
            )
            if rc_result:
                log.error(
                    f"铁律完整分析: {rc_result.category}/{rc_result.severity}\n"
                    f"根因: {rc_result.root_cause[:200]}\n"
                    f"最优路径: {rc_result.best_path[:200]}"
                )
        except ImportError:
            pass
    except Exception as rce:
        log.debug(f"铁律完整分析降级: {rce}")

    return PiResult(
        text="",
        events_count=0,
        elapsed=0.0,
        model="none",
        error=f"all providers failed: {error_summary}",
    )


# ---------------------------------------------------------------------------
# Tiny self-test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    print("Provider chain (deterministic priority order):")
    for a in chain():
        avail = "OK" if a.is_available() else "MISSING"
        print(f"  [{a.priority:>3}] {a.spec.label():40s}  avail={avail}  ({a.spec.notes})")
    print()
    print(f"as_tuples() -> {as_tuples()}")
    print()
    print(f"Registry: {len(list_providers())} providers loaded from {_registry_path()}")
    print(f"Default:  {get_default()}")