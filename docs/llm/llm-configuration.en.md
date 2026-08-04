# via54algo LLM Configuration Guide

> **TL;DR** — One command for LLM config: `via54algo llm list/use/test/health/add`.
> Works the same on Linux / macOS / Windows. No yaml edits, no code changes, no auto-restart.

---

## Contents

1. [Design Philosophy](#1-design-philosophy)
2. [Deployed LLMs](#2-deployed-llms)
3. [Add a New LLM](#3-add-a-new-llm)
4. [Switch Default](#4-switch-default)
5. [Probe / Test](#5-probe--test)
6. [Health Check](#6-health-check)
7. [Deterministic Fallback](#7-deterministic-fallback)
8. [Config Files](#8-config-files)
9. [CLI Reference](#9-cli-reference)
10. [Platform Differences](#10-platform-differences)
11. [Troubleshooting](#11-troubleshooting)

---

## 1. Design Philosophy

via54algo's LLM dispatch follows a **deterministic safety contract**:

1. **Fallback chain is frozen**: `(minimax-cn, MiniMax-M3) → (sensenova, deepseek-v4-flash) → (deepseek, deepseek-v4-flash)` is hardcoded in `algorithm/workers/pi_pool.py:DEFAULT_FALLBACK_CHAIN`. Any 429/5xx/402/billing-exhausted auto-falls-through; **user tasks never break**.
2. **Provider metadata is configurable**: `config/llm_providers.yaml` lists 30+ providers (family, region, models, env vars). Users can register/unregister without touching chain order.
3. **default is hot-swappable**: `via54algo llm use <provider> <model>` rewrites yaml's `default` block. Takes effect on next user-explicit dispatch (not on the deterministic chain).
4. **The algo bot never self-restarts**: `algorithm-telegram-bot` is a long-running systemd service. Config changes need manual `sudo systemctl restart algorithm-telegram-bot`. The CLI prompts and never restarts silently.

---

## 2. Deployed LLMs

Currently deployed on `Ubuntu 26.04`:

| Provider | Model | API Key Env | Base URL | Role |
|---|---|---|---|---|
| **minimax-cn** | `MiniMax-M3` | `MINIMAX_CN_API_KEY` | `https://api.minimaxi.com/anthropic` | Primary (priority=10) |
| **sensenova** | `deepseek-v4-flash` | `SENSENOVA_API_KEY` | `https://api.sensenova.cn/v1` | Fallback 1 (priority=20) |
| **deepseek** | `deepseek-v4-flash` | `DEEPSEEK_API_KEY` | `https://api.deepseek.com/v1` | Fallback 2 (priority=30) |

These three providers' keys are pre-set in `~/.hermes/.env`. After installing via54algo they're auto-discovered and joined to the fallback chain.

---

## 3. Add a New LLM

Example: add OpenAI (gpt-5).

```bash
# 1. Check openai is registered
via54algo llm list

# 2. Write the key to .env (interactive, no echo)
via54algo llm add openai
# prompt: enter OPENAI_API_KEY (no echo): sk-...

# Or pass directly:
via54algo llm add openai --key=sk-xxxx

# 3. Switch default to gpt-5
via54algo llm use openai gpt-5

# 4. Probe (network call)
via54algo llm test openai gpt-5

# 5. Restart the host (must be manual)
sudo systemctl restart algorithm-telegram-bot
```

File locations:

- `OPENAI_API_KEY` is written to `<repo>/.env` (project-scoped, doesn't pollute `~/.bashrc`)
- Default switch is written to `config/llm_providers.yaml` under `default: {provider, model}`
- After restart `pi_pool` reads the new default; user-explicit requests go to openai; fallback chain remains minimax-cn → sensenova → deepseek.

---

## 4. Switch Default

```bash
via54algo llm use <provider> [model]
```

Writes `default:` block in `config/llm_providers.yaml`. Validates:

- provider must be registered in yaml
- model must be in that provider's `models:` list
- if provider has no API key, default behaviour is to refuse; pass `--force` to write anyway (provider will be skipped at runtime)

**Hot reload**: yaml changes require **manual restart** of the host service (the algo process is long-running). The CLI prompts explicitly:

```bash
$ via54algo llm use openai gpt-5
✓ default set → openai/gpt-5
  written to /root/Desktop/developments/via54algo/config/llm_providers.yaml

⚠ Note: yaml is changed but the host algorithm-telegram-bot process is long-running.
  The default provider/model takes effect only after restart.
  This CLI is NOT allowed to restart the host. Please run manually:
    sudo systemctl restart algorithm-telegram-bot
```

---

## 5. Probe / Test

```bash
via54algo llm test <provider> [model]
```

Sends `"[via54algo llm test] reply with exactly: OK"` to the provider; verifies:

- API key is valid
- base_url is reachable
- model id is accepted by the provider

Goes through the full `pi_pool.run_pi_rpc()` path (Pi subprocess + JSONL RPC). Default timeout 60s.

---

## 6. Health Check

```bash
via54algo llm health
```

No network calls — only checks env vars. Output:

- `● ready`    — enabled + API key set
- `◐ no-key`   — enabled but API key unset
- `○ disabled` — enabled=false in yaml

---

## 7. Deterministic Fallback

Hardcoded in `algorithm/workers/pi_pool.py`:

```python
DEFAULT_FALLBACK_CHAIN = [
    ("minimax-cn", "MiniMax-M3"),       # priority 10
    ("sensenova", "deepseek-v4-flash"), # priority 20
    ("deepseek", "deepseek-v4-flash"),  # priority 30
]
```

Triggers fallback:

- network/transient: 429 / 5xx / connection reset / handshake timeout
- billing/quota: 402 / insufficient balance / payment required / quota exceeded / billing

Does NOT trigger fallback (returns immediately to caller):

- idle timeout (Pi worker may have written files mid-flight)
- protocol errors (same)
- cancelled (graceful shutdown)

Cool-down (`provider_health.py`):

- 3 failures in a sliding window (default 5 min) → provider enters 60s cool-down
- During cool-down the provider is skipped from the fallback chain
- User-explicit provider choice is NEVER skipped due to cool-down
- A single success clears the counter immediately

---

## 8. Config Files

| File | Purpose | Edited by |
|---|---|---|
| `config/llm_providers.yaml` | provider metadata (family/region/models/env vars/priority) | `via54algo llm use` writes default block; other sections require PR review |
| `.env` (project-scoped) | all `*_API_KEY` / `*_BASE_URL` | `via54algo llm add` writes automatically; or manually |
| `algorithm/workers/pi_pool.py` | `DEFAULT_FALLBACK_CHAIN` (hardcoded) | **NEVER** edit; PR review only |
| `algorithm/workers/provider_adapter.py` | adapter abstraction + registry loader | review |
| `~/.pi/agent/settings.json` | pi CLI internal provider registration (optional) | `pi --setup` or manually |

---

## 9. CLI Reference

```text
via54algo llm list               list all registered providers (sorted by priority)
via54algo llm chain              show the deterministic fallback chain
via54algo llm health             check each provider's env config (no network)
via54algo llm use <p> [model]    switch default (writes yaml); --force to override
via54algo llm test <p> [model]   probe (via pi_pool.run_pi_rpc)
via54algo llm add <p>            add API key (writes .env); --key= to pass directly
via54algo llm registry           registry metadata + yaml validation
via54algo llm docs               print doc paths
via54algo doctor                 system health probe
via54algo version                print version
via54algo restart                prompt for manual restart (this CLI never self-restarts)
via54algo logs [N]               tail last N log lines (default 50)
```

---

## 10. Platform Differences

| Platform | Entry | Python | Logs |
|---|---|---|---|
| **Linux** | `ops/scripts/via54algo` (bash) | `python3` | `/var/log/algorithm-telegram-bot/` |
| **macOS** | same bash script | `python3` (Homebrew) | `~/Library/Logs/via54algo/` |
| **Windows** | `ops/scripts/via54algo.ps1` | `python` (py launcher) | `%LOCALAPPDATA%\via54algo\logs\` |

Service management:

- **Linux**: `systemctl restart algorithm-telegram-bot`
- **macOS**: `launchctl unload && launchctl load ~/Library/LaunchAgents/com.via54algo.algo.plist`
- **Windows**: `Restart-Service algorithm-telegram-bot` (NSSM wrapper)

---

## 11. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `llm list` shows no providers | yaml missing or invalid | run `via54algo llm registry` for yaml validation |
| `llm test` returns 401 | key wrong or revoked | `via54algo llm add <p> --key=<new> --force` |
| `llm test` returns 402 / out-of-credit | provider has no balance | add credit, or let chain fall through to next provider |
| `llm use` doesn't take effect | host not restarted | `sudo systemctl restart algorithm-telegram-bot` |
| `llm use` says `not configured` | no key | run `llm add` first, or pass `--force` |
| Fallback always lands on sensenova | minimax-cn in cool-down | inspect `provider_health.jsonl`; auto-recovers in 60s |
| Whole chain fails | global outage / all keys invalid | `journalctl -u algorithm-telegram-bot -n 100` for root cause |