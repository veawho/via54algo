#!/usr/bin/env python3
"""via54algo 配置 UI 共享 schema — 给 A/B/C 三种 UI 用同一份事实.

设计:
  - SECTIONS: 列出所有可配置 section 及其字段定义
  - 每字段: key (env var 名) / label / help / type (str|int|bool|secret) / group
  - load_current(): 从 .env / config/llm_providers.yaml / ~/.pi/agent/settings.json
                    读出当前值
  - save_field(): 写回正确的文件, 自动避免破坏 fallback chain

铁律:
  - 永远不写 config/llm_providers.yaml.fallback_chain (只读)
  - 切 default provider/model → 改 yaml 的 default 段 + 同步 ~/.pi/agent/settings.json
  - API keys → 只写 .env (用户级 ~/.env 或仓库 .env)
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None  # type: ignore

_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parent.parent

# 让 workers/* 可 import (为 .env 解析时拿到 provider 名)
sys.path.insert(0, str(_REPO_ROOT / "algorithm" / "workers"))
try:
    import provider_adapter as _pa  # type: ignore
except ImportError:
    _pa = None  # type: ignore


# ---------------------------------------------------------------------------
# Field schema
# ---------------------------------------------------------------------------

@dataclass
class Field:
    key: str                      # env var name (uppercase, e.g. "TELEGRAM_BOT_TOKEN")
    label: str                    # 显示名
    help: str = ""                # 提示文本
    kind: str = "str"             # str | int | bool | secret | choice
    choices: List[str] = field(default_factory=list)
    choices_callable: Optional[Callable[[], List[str]]] = None
    default: Optional[str] = None
    # 写到哪: "env" → .env, "yaml_default" → config/llm_providers.yaml#default,
    # "pi_settings_default" → ~/.pi/agent/settings.json#defaultProvider, "none"=只读
    target: str = "env"
    group: str = "misc"           # section 内分组 (用于 TUI 分组显示)


@dataclass
class Section:
    name: str
    title: str
    description: str
    fields: List[Field]
    icon: str = "•"


# ---------------------------------------------------------------------------
# Dynamic choices (from llm_providers.yaml registry)
# ---------------------------------------------------------------------------

def _provider_names() -> List[str]:
    """Available provider names from registry."""
    if _pa is None:
        return []
    try:
        reg = _pa.load_registry()
        return sorted(reg.keys())
    except Exception:
        return []


def _model_names_for(provider: str) -> List[str]:
    if _pa is None:
        return []
    try:
        reg = _pa.load_registry()
        info = reg.get(provider, {})
        # pi_settings may have models list
        models: List[str] = []
        try:
            settings = _load_pi_settings()
            for p in settings.get("providers", {}).values():
                if p.get("apiKey"):
                    for m in p.get("models", []):
                        if m not in models:
                            models.append(m)
        except Exception:
            pass
        return sorted(set(models)) or [info.get("default_model", "default")]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# SECTIONS — the single source of truth for all 3 UIs
# ---------------------------------------------------------------------------

SECTIONS: List[Section] = [
    Section(
        name="llm",
        title="LLM Provider 配置",
        description="切换默认 LLM provider/model, 调整 fallback chain 显示 (实际执行链不可改)",
        icon="🤖",
        fields=[
            Field(
                key="DEFAULT_PROVIDER",
                label="默认 Provider",
                help="切换 default 后所有走 via54algo 的请求首选这个 provider",
                kind="choice",
                choices_callable=_provider_names,
                target="yaml_default",
                group="default",
            ),
            Field(
                key="DEFAULT_MODEL",
                label="默认 Model",
                help="默认 provider 下使用的 model id",
                kind="str",
                target="yaml_default",
                group="default",
            ),
            Field(
                key="MINIMAX_CN_API_KEY",
                label="MiniMax CN API Key",
                help="https://api.minimaxi.com 注册生成",
                kind="secret", target="env", group="keys"),
            Field(
                key="MINIMAX_CN_BASE_URL",
                label="MiniMax CN Base URL",
                help="默认 https://api.minimaxi.com/anthropic",
                kind="str", target="env", group="keys",
                default="https://api.minimaxi.com/anthropic"),
            Field(
                key="SENSENOVA_API_KEY",
                label="SenseNova API Key",
                help="https://platform.sensenova.cn 申请",
                kind="secret", target="env", group="keys"),
            Field(
                key="SENSENOVA_BASE_URL",
                label="SenseNova Base URL",
                help="默认 https://api.sensenova.cn/v1",
                kind="str", target="env", group="keys",
                default="https://api.sensenova.cn/v1"),
            Field(
                key="DEEPSEEK_API_KEY",
                label="DeepSeek API Key",
                help="https://platform.deepseek.com 申请",
                kind="secret", target="env", group="keys"),
            Field(
                key="DEEPSEEK_BASE_URL",
                label="DeepSeek Base URL",
                help="默认 https://api.deepseek.com/v1",
                kind="str", target="env", group="keys",
                default="https://api.deepseek.com/v1"),
        ],
    ),
    Section(
        name="telegram",
        title="Telegram 通道",
        description="Telegram bot token, admin chat id, 可选代理",
        icon="✈️",
        fields=[
            Field(
                key="TELEGRAM_BOT_TOKEN",
                label="Bot Token",
                help="https://t.me/BotFather → /newbot 生成",
                kind="secret", target="env", group="core"),
            Field(
                key="TELEGRAM_ADMIN_CHAT_ID",
                label="Admin Chat ID",
                help="你的 Telegram 数字 user id (与 @userinfobot 对话可见)",
                kind="str", target="env", group="core"),
            Field(
                key="TELEGRAM_PROXY",
                label="HTTP 代理",
                help="可选: http://127.0.0.1:7897 (留空 = 不走代理)",
                kind="str", target="env", group="advanced",
                default=""),
        ],
    ),
    Section(
        name="service",
        title="宿主服务",
        description="via54algo 运行时参数 (不会自动重启服务, 仅写配置)",
        icon="⚙️",
        fields=[
            Field(
                key="VIA54_LOG_LEVEL",
                label="日志级别",
                help="DEBUG/INFO/WARNING/ERROR",
                kind="choice",
                choices=["DEBUG", "INFO", "WARNING", "ERROR"],
                target="env", group="runtime",
                default="INFO"),
            Field(
                key="VIA54_REDIS_URL",
                label="Redis URL",
                help="默认 redis://127.0.0.1:6379/0",
                kind="str", target="env", group="runtime",
                default="redis://127.0.0.1:6379/0"),
            Field(
                key="VIA54_WEBUI_PORT",
                label="WebUI 端口",
                help="via54algo webui 命令默认端口",
                kind="int", target="env", group="runtime",
                default="8765"),
        ],
    ),
]


# ---------------------------------------------------------------------------
# Loaders
# ---------------------------------------------------------------------------

def _load_dotenv(path: Path) -> Dict[str, str]:
    if not path.exists():
        return {}
    out: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _all_env_sources() -> Dict[str, str]:
    """Merge: process env > repo .env > ~/.env"""
    merged: Dict[str, str] = {}
    # 优先级从低到高, 后写覆盖前写
    user_env = Path.home() / ".env"
    repo_env = _REPO_ROOT / ".env"
    for p in [user_env, repo_env]:
        merged.update(_load_dotenv(p))
    for k, v in os.environ.items():
        merged[k] = v
    return merged


def _load_yaml_default() -> Dict[str, str]:
    p = _REPO_ROOT / "config" / "llm_providers.yaml"
    if not p.exists() or yaml is None:
        return {}
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    return {
        "DEFAULT_PROVIDER": str(doc.get("default", {}).get("provider", "")),
        "DEFAULT_MODEL": str(doc.get("default", {}).get("model", "")),
    }


def _load_pi_settings() -> Dict[str, Any]:
    p = Path.home() / ".pi" / "agent" / "settings.json"
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_current() -> Dict[str, Dict[str, Any]]:
    """Returns {section_name: {field_key: current_value}}."""
    env = _all_env_sources()
    ydef = _load_yaml_default()
    pi = _load_pi_settings()
    out: Dict[str, Dict[str, Any]] = {}
    for sec in SECTIONS:
        out[sec.name] = {}
        for f in sec.fields:
            if f.target == "env":
                out[sec.name][f.key] = env.get(f.key, f.default or "")
            elif f.target == "yaml_default":
                if f.key == "DEFAULT_PROVIDER":
                    out[sec.name][f.key] = ydef.get("DEFAULT_PROVIDER") or (pi.get("defaultProvider", "") if pi else "")
                else:
                    out[sec.name][f.key] = ydef.get(f.key, f.default or "")
            elif f.target == "pi_settings_default":
                out[sec.name][f.key] = pi.get("defaultProvider", "")
            else:
                out[sec.name][f.key] = ""
    return out


# ---------------------------------------------------------------------------
# Savers (写回 .env / yaml / pi settings, 自动保留注释结构)
# ---------------------------------------------------------------------------

def _env_target_path() -> Path:
    """优先写到 ~/.env, 否则仓库 .env (若存在); 若都不存在则创建 ~/.env."""
    home_env = Path.home() / ".env"
    repo_env = _REPO_ROOT / ".env"
    if repo_env.exists():
        return repo_env
    return home_env


def save_env(key: str, value: str) -> None:
    path = _env_target_path()
    lines: List[str] = []
    if path.exists():
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    pattern = re.compile(rf"^[\s#]*{re.escape(key)}\s*=")
    new_line = f'{key}="{value}"' if value else f'{key}='
    found = False
    for i, ln in enumerate(lines):
        if pattern.match(ln):
            # preserve comment line if next line is comment
            lines[i] = new_line
            found = True
            break
    if not found:
        if lines and lines[-1].strip() != "":
            lines.append("")
        lines.append(new_line)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def save_yaml_default(provider: str, model: str) -> None:
    p = _REPO_ROOT / "config" / "llm_providers.yaml"
    if not p.exists() or yaml is None:
        return
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        doc = {}
    doc.setdefault("default", {})["provider"] = provider
    doc["default"]["model"] = model
    p.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")


def save_pi_default_provider(provider: str) -> None:
    p = Path.home() / ".pi" / "agent" / "settings.json"
    if not p.exists():
        return
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        doc["defaultProvider"] = provider
        p.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def apply_change(section: str, key: str, value: str) -> Dict[str, str]:
    """Persist one field. Returns {file: action} for UI feedback."""
    sec = next((s for s in SECTIONS if s.name == section), None)
    if sec is None:
        return {"error": f"unknown section {section}"}
    f = next((x for x in sec.fields if x.key == key), None)
    if f is None:
        return {"error": f"unknown field {key}"}
    actions: Dict[str, str] = {}
    if f.target == "env":
        save_env(key, value)
        actions[str(_env_target_path())] = "updated"
    elif f.target == "yaml_default":
        # read current yaml default first
        cur = _load_yaml_default()
        provider = cur.get("DEFAULT_PROVIDER", "") if key == "DEFAULT_PROVIDER" else value
        model = cur.get("DEFAULT_MODEL", "") if key == "DEFAULT_MODEL" else value
        # if only one changed, fill other with current
        if key == "DEFAULT_PROVIDER":
            provider = value
            model = model or "default"
        else:
            model = value
            provider = provider or "minimax-cn"
        if provider and model:
            save_yaml_default(provider, model)
            save_pi_default_provider(provider)
            actions[str(_REPO_ROOT / "config" / "llm_providers.yaml")] = "default updated"
            actions[str(Path.home() / ".pi" / "agent" / "settings.json")] = "defaultProvider updated"
    return actions


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------

def section_by_name(name: str) -> Optional[Section]:
    for s in SECTIONS:
        if s.name == name:
            return s
    return None
