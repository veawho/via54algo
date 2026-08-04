#!/usr/bin/env python3
"""via54algo LLM admin — the simple LLM configuration entry point.

设计目标 (2026-08-04):
  - 一个命令搞定: list / use / test / health / add / chain / registry / docs
  - 不需要写 yaml / .env, 全部自动落盘到正确位置
  - 永远不破坏 fallback chain 铁律
  - 三平台一致: Linux / macOS / Windows 都跑同一个命令

命令:
  via54algo llm list              列出全部已注册的 provider
  via54algo llm chain             显示 deterministic fallback chain
  via54algo llm use <name> [model]  切换 default provider/model
  via54algo llm test <name>       给 provider 发一条 "hello" 探活
  via54algo llm health            检查每个 provider 的 is_available 状态
  via54algo llm add <name>        引导式添加 provider (交互写 key)
  via54algo llm registry          打印 registry path + 校验 yaml
  via54algo llm docs              打开/打印 llm-configuration 文档

实际生效机制:
  - 'use' 改 yaml: config/llm_providers.yaml → default: {provider, model}
    (热生效需: 重启宿主服务; 本 CLI 不允许自行重启 → 提示人工)
  - 'add' / 任何 *_API_KEY 设置:
      写到 .env (优先用户级) 或提示 export
  - 'test' / 'health': 不写文件, 只读 + 网络探测
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

# 让 algorithm/workers/* 可以 import
_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent.parent
sys.path.insert(0, str(_REPO_ROOT / "algorithm" / "workers"))
sys.path.insert(0, str(_REPO_ROOT / "algorithm"))

try:
    import provider_adapter as _pa  # noqa: E402
except ImportError as e:
    print(f"[via54algo llm] failed to import provider_adapter: {e}", file=sys.stderr)
    _pa = None  # type: ignore


# ---------------------------------------------------------------------------
# Pretty printers
# ---------------------------------------------------------------------------

def _color(s: str, code: str) -> str:
    if not sys.stdout.isatty():
        return s
    return f"\033[{code}m{s}\033[0m"


def _green(s: str) -> str: return _color(s, "32")
def _red(s: str) -> str: return _color(s, "31")
def _yellow(s: str) -> str: return _color(s, "33")
def _bold(s: str) -> str: return _color(s, "1")
def _dim(s: str) -> str: return _color(s, "2")


def _status_icon(configured: bool, enabled: bool) -> str:
    if not enabled:
        return _dim("○ disabled")
    if configured:
        return _green("● ready")
    return _yellow("◐ no-key")


# ---------------------------------------------------------------------------
# Sub-commands
# ---------------------------------------------------------------------------

def cmd_list(args: argparse.Namespace) -> int:
    """List all registered providers."""
    if _pa is None:
        return 1
    providers = _pa.list_providers()
    default_provider, default_model = _pa.get_default()
    print(_bold(f"via54algo LLM providers") + f"  (default: {default_provider}/{default_model})")
    print(_dim(f"Registry: {_pa._registry_path()}"))
    print()
    # 按 priority 排序, 铁律链在前
    sorted_p = sorted(providers, key=lambda p: (not p.get("enabled", False),
                                                  p.get("priority", 999),
                                                  p.get("name", "")))
    for p in sorted_p:
        name = p.get("name", "?")
        configured = _pa.is_provider_configured(name)
        enabled = bool(p.get("enabled", False))
        in_chain = "*" if name in {"minimax-cn", "sensenova", "deepseek"} else " "
        priority = p.get("priority", 999)
        region = p.get("region", "?")
        family = p.get("family", "?")
        status = _status_icon(configured, enabled)
        marker = _bold(_green("*")) if in_chain.strip() else " "
        print(f" {marker} [{priority:>3}] {name:<20} {status:<14} {region:<8} {family}")
        models = p.get("models") or []
        for m in models[:4]:
            mid = m.get("id", "?")
            label = m.get("label", "")
            default_mark = " (default)" if m.get("is_default") else ""
            deprecated = _dim(" (deprecated)") if m.get("deprecated") else ""
            print(f"        {_dim('└─')} {mid:<40} {label}{default_mark}{deprecated}")
        if len(models) > 4:
            print(f"        {_dim('└─ ... ' + str(len(models)-4) + ' more')}")
    print()
    print(_dim("* = in deterministic fallback chain (cannot be reordered)"))
    return 0


def cmd_chain(args: argparse.Namespace) -> int:
    """Show the deterministic fallback chain."""
    if _pa is None:
        return 1
    chain_meta = _pa.describe_chain()
    print(_bold("Deterministic fallback chain (铁律, 不可改)"))
    print(_dim("Source of truth: pi_pool.DEFAULT_FALLBACK_CHAIN"))
    print(_dim("This yaml section is display-only."))
    print()
    for i, entry in enumerate(chain_meta, 1):
        slot = entry.get("slot", "?")
        provider = entry.get("provider", "?")
        model = entry.get("model", "?")
        rationale = entry.get("rationale", "")
        configured = _pa.is_provider_configured(provider)
        status = _green("ready") if configured else _yellow("no-key")
        print(f"  {i}. {_bold(slot)}  {provider}/{model}  [{status}]")
        print(f"     {_dim(rationale)}")
    print()
    # live availability
    print(_bold("Live availability check:"))
    if _pa:
        for a in _pa.available():
            print(f"  {_green('✓')} {a.spec.label()}  (priority={a.priority})")
        for a in _pa.chain():
            if not a.is_available():
                print(f"  {_red('✗')} {a.spec.label()}  (env not set)")
    return 0


def cmd_use(args: argparse.Namespace) -> int:
    """Switch the default (provider, model)."""
    if _pa is None:
        return 1
    target_provider = args.provider
    target_model = args.model
    p = _pa.get_provider(target_provider)
    if not p:
        print(_red(f"Unknown provider: {target_provider}"))
        print(_dim("Run `via54algo llm list` to see registered providers."))
        return 2
    if not target_model:
        # pick default model
        models = p.get("models") or []
        d = next((m for m in models if m.get("is_default")), None)
        if not d and models:
            d = models[0]
        if not d:
            print(_red(f"Provider {target_provider} has no models registered"))
            return 3
        target_model = d["id"]
    # 校验 model 在 provider 的列表里
    valid_models = [m["id"] for m in p.get("models") or []]
    if valid_models and target_model not in valid_models:
        print(_red(f"Model {target_model} not registered for {target_provider}"))
        print(_dim("Available: " + ", ".join(valid_models[:8])))
        return 4
    if not _pa.is_provider_configured(target_provider):
        print(_yellow(f"⚠ Provider {target_provider} 未配置 API key."))
        print(_dim(f"  set {p.get('api_key_env')} in .env before invoking."))
        if not args.force:
            print(_dim("  pass --force to set default anyway (provider will be skipped at runtime)."))
            return 5
    # 写 yaml
    yaml_path = _pa._registry_path()
    import yaml  # type: ignore
    reg = _pa.reload_registry()
    reg.setdefault("default", {})
    reg["default"]["provider"] = target_provider
    reg["default"]["model"] = target_model
    # 不动 fallback_chain (铁律)
    with open(yaml_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(reg, f, allow_unicode=True, sort_keys=False)
    print(_green(f"✓ default set → {target_provider}/{target_model}"))
    print(_dim(f"  written to {yaml_path}"))
    print()
    print(_yellow("⚠ 注意: yaml 改了, 但宿主 algorithm-telegram-bot 进程是常驻的,"))
    print(_yellow("  默认 provider/model 在重启时才生效."))
    print(_yellow("  本 CLI 不允许自行重启宿主服务, 请人工执行:"))
    print(_bold("    sudo systemctl restart algorithm-telegram-bot"))
    return 0


def cmd_test(args: argparse.Namespace) -> int:
    """Send a hello probe to one provider."""
    if _pa is None:
        return 1
    name = args.provider
    p = _pa.get_provider(name)
    if not p:
        print(_red(f"Unknown provider: {name}"))
        return 2
    if not _pa.is_provider_configured(name):
        print(_red(f"Provider {name} not configured (env {p.get('api_key_env')} unset)"))
        return 3
    # 跑一次 pi rpc
    print(_bold(f"Probing {name}..."))
    base_url = os.environ.get(p.get("base_url_env", ""), p.get("base_url_default", ""))
    key_env = p.get("api_key_env", "")
    key_val = os.environ.get(key_env, "")
    model = args.model or (p.get("models") or [{}])[0].get("id", "")
    print(_dim(f"  base_url={base_url}"))
    print(_dim(f"  model={model}"))
    print(_dim(f"  key_env={key_env} (set={'yes' if key_val else 'no'})"))
    print()
    # 委托给 pi_pool, 但限制 timeout
    try:
        sys.path.insert(0, str(_REPO_ROOT / "algorithm" / "workers"))
        from pi_pool import run_pi_rpc  # type: ignore
        result = run_pi_rpc(
            prompt="[via54algo llm test] reply with exactly: OK",
            cwd=str(_REPO_ROOT),
            timeout=60,
            model=model,
            provider=name,
        )
        if result.error:
            print(_red(f"✗ {name} failed: {result.error[:200]}"))
            return 4
        print(_green(f"✓ {name} OK ({result.elapsed:.1f}s, {result.events_count} events)"))
        print(_dim(f"  reply: {result.text.strip()[:200]}"))
        return 0
    except ImportError as e:
        print(_yellow(f"⚠ pi_pool not importable (run from repo root): {e}"))
        return 5
    except Exception as e:
        print(_red(f"✗ {name} error: {e}"))
        return 6


def cmd_health(args: argparse.Namespace) -> int:
    """Show availability for every registered provider (no network)."""
    if _pa is None:
        return 1
    providers = _pa.list_providers()
    print(_bold("Provider health (env-based, no network)"))
    print()
    rows = []
    for p in providers:
        name = p.get("name", "?")
        configured = _pa.is_provider_configured(name)
        key_env = p.get("api_key_env", "?")
        base_env = p.get("base_url_env", "?")
        enabled = bool(p.get("enabled", False))
        in_chain = name in {"minimax-cn", "sensenova", "deepseek"}
        rows.append((name, configured, key_env, base_env, enabled, in_chain))
    rows.sort(key=lambda r: (not r[5], not r[1], not r[4], r[0]))
    print(f"  {'NAME':<20} {'STATUS':<14} {'KEY_ENV':<28} {'BASE_URL_ENV':<28} {'ROLE'}")
    print(f"  {'-'*20} {'-'*14} {'-'*28} {'-'*28} {'-'*8}")
    for name, configured, key_env, base_env, enabled, in_chain in rows:
        status = _status_icon(configured, enabled)
        role = _bold("chain") if in_chain else _dim("registry")
        print(f"  {name:<20} {status:<14} {key_env:<28} {base_env:<28} {role}")
    print()
    print(_dim("提示: chain = 在确定性 fallback 链里, registry = 仅元数据 (用户显式选才用)"))
    return 0


def cmd_add(args: argparse.Namespace) -> int:
    """Interactively add API key for a provider."""
    if _pa is None:
        return 1
    name = args.provider
    p = _pa.get_provider(name)
    if not p:
        print(_red(f"Unknown provider: {name}"))
        print(_dim("Run `via54algo llm list` first."))
        return 2
    if _pa.is_provider_configured(name):
        print(_yellow(f"{name} 已经有 API key 配置了 ({p.get('api_key_env')} set)"))
        if not args.force:
            return 0
    key_env = p.get("api_key_env", "")
    base_env = p.get("base_url_env", "")
    if not key_env:
        print(_red(f"Provider {name} has no api_key_env declared"))
        return 3
    print(_bold(f"Add API key for {name}"))
    print(_dim(f"  env:       {key_env}"))
    print(_dim(f"  help:      {p.get('api_key_help', 'N/A')}"))
    if base_env:
        print(_dim(f"  base_url:  ${base_env} (default {p.get('base_url_default')})"))
    print()
    # 非交互模式直接退出
    if args.key:
        key = args.key
    elif not sys.stdin.isatty():
        print(_yellow("非交互终端, 请用: --key <value> 传入, 或 export KEY=... 然后重新跑"))
        return 4
    else:
        import getpass
        key = getpass.getpass(f"  {key_env} (输入不回显): ").strip()
    if not key:
        print(_red("empty key"))
        return 5
    # 写到 .env (项目级) — 不覆盖已存在
    env_path = _REPO_ROOT / ".env"
    env_line = f"{key_env}={key}"
    base_line = ""
    if base_env and not os.environ.get(base_env):
        base_line = f"\n{base_env}={p.get('base_url_default', '')}"
    if env_path.exists():
        txt = env_path.read_text(encoding="utf-8")
        if key_env in txt:
            print(_yellow(f"⚠ {key_env} 已在 .env 里, 跳过写盘 (用 --force 覆盖)"))
        else:
            with open(env_path, "a", encoding="utf-8") as f:
                f.write(f"\n# added by `via54algo llm add {name}` on {_now()}\n{env_line}{base_line}\n")
            print(_green(f"✓ appended to {env_path}"))
    else:
        with open(env_path, "w", encoding="utf-8") as f:
            f.write(f"# created by `via54algo llm add {name}` on {_now()}\n{env_line}{base_line}\n")
        print(_green(f"✓ wrote {env_path}"))
    print()
    print(_yellow("⚠ .env 修改需要重启宿主服务才生效:"))
    print(_bold("    sudo systemctl restart algorithm-telegram-bot"))
    return 0


def cmd_registry(args: argparse.Namespace) -> int:
    """Print registry path + validation."""
    if _pa is None:
        return 1
    p = _pa._registry_path()
    print(_bold("LLM provider registry"))
    print(f"  path:  {p}")
    print(f"  exists: {p.exists()}")
    if p.exists():
        try:
            import yaml  # type: ignore
            with open(p, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
            n_providers = len(data.get("providers") or [])
            n_models = sum(len(pp.get("models") or []) for pp in data.get("providers") or [])
            default = data.get("default") or {}
            chain = data.get("fallback_chain") or []
            print(f"  schema:    {data.get('schema', '?')}")
            print(f"  version:   {data.get('version', '?')}")
            print(f"  providers: {n_providers}")
            print(f"  models:    {n_models}")
            print(f"  default:   {default.get('provider', '?')}/{default.get('model', '?')}")
            print(f"  chain:     {len(chain)} slots (display only)")
            print()
            print(_green("✓ yaml valid"))
        except Exception as e:
            print(_red(f"✗ yaml parse error: {e}"))
            return 2
    return 0


def cmd_docs(args: argparse.Namespace) -> int:
    """Print the docs/llm-configuration.md path + first 30 lines."""
    docs = _REPO_ROOT / "docs" / "llm" / "llm-configuration.md"
    en = _REPO_ROOT / "docs" / "llm" / "llm-configuration.en.md"
    if docs.exists():
        print(_bold("中文文档: ") + str(docs))
    if en.exists():
        print(_bold("English:  ") + str(en))
    print()
    if docs.exists():
        head = docs.read_text(encoding="utf-8").splitlines()[:30]
        print("\n".join(head))
    return 0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> str:
    import datetime
    return datetime.datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# argparse wiring
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="via54algo llm",
        description="via54algo LLM 配置入口 (list/use/test/health/add/chain/registry/docs)",
    )
    sub = p.add_subparsers(dest="subcmd", required=True)

    sub.add_parser("list", help="列出全部已注册的 provider").set_defaults(func=cmd_list)
    sub.add_parser("chain", help="显示 deterministic fallback chain").set_defaults(func=cmd_chain)
    sub.add_parser("health", help="检查每个 provider 的 env 配置状态 (no network)").set_defaults(func=cmd_health)
    sub.add_parser("registry", help="registry 元信息 + yaml 校验").set_defaults(func=cmd_registry)
    sub.add_parser("docs", help="打印配置文档路径 + 头部").set_defaults(func=cmd_docs)

    sp_use = sub.add_parser("use", help="切换 default provider/model (写 yaml)")
    sp_use.add_argument("provider", help="provider name (e.g. minimax-cn / sensenova / openai)")
    sp_use.add_argument("model", nargs="?", help="model id (省略则取 provider 的 default model)")
    sp_use.add_argument("--force", action="store_true", help="即使未配 key 也允许写入 default")
    sp_use.set_defaults(func=cmd_use)

    sp_test = sub.add_parser("test", help="发一条 hello 探活到指定 provider")
    sp_test.add_argument("provider", help="provider name")
    sp_test.add_argument("model", nargs="?", help="model id (省略取 default)")
    sp_test.set_defaults(func=cmd_test)

    sp_add = sub.add_parser("add", help="添加 provider 的 API key (写 .env)")
    sp_add.add_argument("provider", help="provider name")
    sp_add.add_argument("--key", help="直接传 key 值 (否则交互输入, 不回显)")
    sp_add.add_argument("--force", action="store_true", help="覆盖已有 key")
    sp_add.set_defaults(func=cmd_add)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("\n[via54algo llm] cancelled")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())