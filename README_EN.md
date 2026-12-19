<!-- via54Lab-brand-header:start -->
<div align="center">
  <img src="./assets/via54-icon-128.png?v=62" alt="via54algo" width="64" height="64" />
  <br/>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/via54lab-mark-dark.svg?v=71" />
    <img src="./assets/via54lab-mark.svg?v=71" alt="54" height="36" />
  </picture>
  <p><strong>via54algo</strong></p>
</div>
<!-- via54Lab-brand-header:end -->

<div align="center">

# via54algo

> **🌐 Language**: [🇨🇳 中文](./README.md) | [🇺🇸 English](#) (current)
>
> _This document is in English. For Chinese, click above._

</div>

---

## 1. What is via54algo?

**via54algo** is the open-source core of an algorithm-driven, multi-channel AI bot. Routing is **pure deterministic Python** — no LLM in the hot path. LLMs (Hermes / Pi / OpenClaw) only enter through one authorised bridge: `hermes_fallback.fallback_to_pi()`, and only when confidence drops below the ML threshold.

The system was built to be **fail-open, zero-downtime, audit-friendly**. Every decision can be traced; every promotion from "rule" to "ML" can be reverted. Production runtime shows:

- **20/20 acceptance suites green · 388+ assertions · 0 alerts** (`master_acceptance.last.json`)
- P99 routing latency < 50 ms (deterministic Layer 1 + Layer 2b)
- Cold-start to first message < 4 s

> [!NOTE]
> **Integration Principle**: In this system, except for `via54Larkbotgo` and `via54Larkfix` which are default mandatory components, third-party platforms such as Feishu, Telegram, Tencent Docs, Feishu Docs, Google Docs, etc., are all optional integration options, not default mandatory choices. Users can freely enable or disable corresponding adapters based on their deployment environments.

### Architecture (5 seconds)

```
Telegram / Discord / Feishu
        │
        ▼
   Channel Adapter (python-telegram-bot, discord.py, aiohttp)
        │
        ▼
   Algorithm Router (3-layer + ML)        ◀── Layer 1: override
        │                                  ◀── Layer 2: ML (Qwen3-Embedding + LogReg)
        │                                  ◀── Layer 2b: demoted regex
        ▼
   Pi Worker Pool (5 RPC pipelines)
        │
        ├─ code_review  bulk_lint  git_op  test_run  web_fetch
        │
        ▼
   Storage: Redis (hot) + LanceDB (vectors) + QMD (context memory)
        │
        ▼
   Hermes fallback (vendor) + OpenClaw (optional personal AI)
```

### One-Click Install

```bash
# Option A — full systemd (production)
make install

# Option B — Docker Compose (container-first)
docker compose up -d

# Option C — local dev only
make dev
```

That's it. Then:
```bash
$EDITOR .env                         # fill TELEGRAM_BOT_TOKEN etc.
sudo systemctl restart algorithm-telegram-bot.service
make test                            # master_acceptance self-test
```

### LLM Configuration

A single CLI handles all LLM wiring (provider keys, default model, probes, health). Works identically on Linux / macOS / Windows.

```bash
# what's deployed right now?
via54algo llm list                  # all 20+ registered providers
via54algo llm chain                 # the 3-slot deterministic fallback chain
via54algo llm health                # env-var availability (no network)

# add a new provider
via54algo llm add openai --key=sk-xxx       # writes .env
via54algo llm add anthropic                # interactive (no echo)

# switch the default
via54algo llm use openai gpt-5             # rewrites config/llm_providers.yaml
via54algo llm use anthropic claude-sonnet-4.5

# probe
via54algo llm test sensenova               # full pi_pool RPC roundtrip

# Or via Makefile
make llm-list
make llm-use P=openai M=gpt-5
make llm-add P=openai KEY=sk-xxx
make llm-test P=sensenova
make llm-health
make llm-doctor
```

### Configuration UI (3 choose 1)

Three interfaces share one schema (`algorithm/cli/_config_schema.py`). Pick whichever matches your workflow:

```bash
# [A] CLI wizard — (like openclaw `configure`)
via54algo configure                 # walk all sections (llm / telegram / service)
via54algo configure llm             # only the llm section
via54algo configure --show          # read-only dump
make cfg-wizard SEC=llm

# [B] Full-screen TUI — terminal form (like hermes schema-driven AutoField)
# ↑↓/←→: navigate · Enter: edit field · Ctrl-S: save · Ctrl-Q: quit
via54algo config-tui
via54algo config-tui --section service
make cfg-tui

# [C] Web UI — lightweight web (like openclaw Control UI)
# Vanilla JS, no CDN, no build chain. Default 127.0.0.1:8765.
via54algo webui
via54algo webui --host 0.0.0.0 --port 9000
make webui PORT=9000
```

| Interface | A · CLI wizard | B · TUI form | C · Web UI |
|---|---|---|---|
| **Inspired by** | openclaw `configure` | hermes schema-driven AutoField | openclaw Control UI |
| **Requires SSH/TTY** | Any | Any (TTY) | browser only |
| **Dependencies** | stdlib only | `prompt_toolkit` (built-in) | `fastapi` + `uvicorn` (optional) |
| **Multi-user** | ❌ | ❌ | ✅ (Local LAN) |
| **Schema validation** | ✅ (Enter=keep) | ✅ | ✅ (instant frontend validation) |

**Rules:**

- The **fallback chain** (`minimax-cn → sensenova → deepseek`) is hardcoded in `algorithm/workers/pi_pool.py` and **cannot** be reordered via yaml — it's a production safety contract. The CLI never edits it.
- **default** is hot-swappable via `llm use`. Takes effect after a manual `sudo systemctl restart algorithm-telegram-bot.service` (the CLI never self-restarts).
- Provider metadata lives in `config/llm_providers.yaml` — single source of truth, mirrored from `~/.hermes/.env` schema.

Full docs: [`docs/llm/llm-configuration.md`](./docs/llm/llm-configuration.md) (Chinese) · [`.en.md`](./docs/llm/llm-configuration.en.md) (English).

### Repository Layout

```
via54algo/
├── README.md                         ← Chinese README
├── README_EN.md                      ← you are here (English)
├── LICENSE                           MIT
├── CHANGELOG.md
├── CONTRIBUTING.md
├── .gitignore
├── .env.example                      skeleton for secrets
├── requirements.txt
├── Dockerfile.algo                   container image
├── docker-compose.yml                one-click container compose
├── Makefile                          one-click surface (install/up/down/test/...)
├── install.sh                        raw shell installer
│
├── algorithm/                        ★ core Python source (routers/channels/storage/workers/hooks/inference/utils)
│   ├── cli/                          ★ via54algo CLI (python -m algorithm.cli)
│   └── README.md                     bilingual directory guide
│
├── config/                           static configuration (yaml, single source of truth)
│   └── llm_providers.yaml            ★ LLM provider registry (20+ providers)
│
├── ops/                              watchdogs, health diagnostics, acceptance harnesses
│   └── README.md
│
├── tests/                            pytest suite (phase-numbered, 36 files)
│   └── README.md
│
├── deploy/                           one-click deployment artifacts
│   ├── README.md                     bilingual deploy guide
│   ├── systemd/                      *.service units (English by convention)
│   │   └── README.md                 bilingual systemd guide
│   ├── docker/                       (deprecated, see top-level docker-compose.yml)
│   └── env/
│       └── openclaw.example.json
│
└── docs/                             long-form bilingual documentation
    ├── ARCHITECTURE.md
    ├── ALGORITHM_ROUTER.md
    ├── HERMES_INTEGRATION.md
    ├── OPENCLAW_INTEGRATION.md
    ├── llm/
    │   ├── llm-configuration.md      ★ LLM provider 集成指南 (中文)
    │   └── llm-configuration.en.md   ★ LLM provider integration guide (English)
    └── DEPLOYMENT.md
```

### Vendored Components

| Component | Role | One-Click Surface |
|---|---|---|
| **Hermes** (vendor CLI) | Last-resort LLM fallback. Bridged **only** via `algorithm/workers/hermes_fallback.py`. | Lives outside this repo. `install.sh` assumes `/usr/local/lib/hermes-agent/venv`. See `docs/HERMES_INTEGRATION.md`. |
| **OpenClaw** (optional personal-AI gateway) | Optional sidecar on `127.0.0.1:18789`. | `make openclaw` → installs `openclaw-gateway.sh` + systemd unit + config skeleton. See `docs/OPENCLAW_INTEGRATION.md`. |
| **Redis 8.x** | Hot pipeline cache + feedback store. | Spun up automatically by `docker-compose.yml`. Local install: `apt install redis-server`. |
| **LanceDB** | Local vector store for embedder fallback chain. | First run downloads via `lancedb_embedder_selector.py`. |

### Hard Operational Rules

> 🚫 **`algorithm-telegram-bot` is a host systemd-managed service.**
> From inside the agent you MAY read state (journalctl, ps, JSONL) but MUST NOT stop / restart / disable / kill the service. If a change requires it, surface to the operator — never auto-restart.

### License

MIT — see [LICENSE](./LICENSE).

<!-- via54Lab-brand-footer:start -->
<br/>
---
<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/via54lab-lockup-horizontal-dark.svg?v=71" />
    <img src="./assets/via54lab-lockup-horizontal.svg?v=71" alt="via54Lab · Scalable Automation Lab" height="30" />
  </picture>
  <p><sub><a href="https://via54.net/index/">via54Lab · Scalable Automation Lab</a> · Brand Protocol v7.1 (D4)</sub></p>
</div>
<!-- via54Lab-brand-footer:end -->
