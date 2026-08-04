# via54algo · 算法驱动多通道 Bot

> **Bilingual README · 中英对照**
> English sections first, 中文段落紧随其后。章节用 `---` 分隔。

<p align="center">
  <img alt="status"  src="https://img.shields.io/badge/status-green-brightgreen?style=flat-square" />
  <img alt="license" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" />
  <img alt="python"  src="https://img.shields.io/badge/python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" />
  <img alt="redis"   src="https://img.shields.io/badge/redis-8.x-DC382D?style=flat-square&logo=redis&logoColor=white" />
  <img alt="stack"   src="https://img.shields.io/badge/stack-pure_python%20%2B%20hermes%20%2B%20openclaw-9cf?style=flat-square" />
</p>

---

## 🌏 Languages · 语言

- 🇬🇧 **English** — continue below.
- 🇨🇳 **中文** — see 「[中文说明](#zh-中文)」一节。

---

## EN · English

### What is via54algo?

**via54algo** is the open-source core of an algorithm-driven, multi-channel AI bot. Routing is **pure deterministic Python** — no LLM in the hot path. LLMs (Hermes / Pi / OpenClaw) only enter through one authorised bridge: `hermes_fallback.fallback_to_pi()`, and only when confidence drops below the ML threshold.

The system was built to be **fail-open, zero-downtime, audit-friendly**. Every decision can be traced; every promotion from "rule" to "ML" can be reverted. Production runtime shows:

- **20/20 acceptance suites green · 388+ assertions · 0 alerts** (`master_acceptance.last.json`)
- P99 routing latency < 50 ms (deterministic Layer 1 + Layer 2b)
- Cold-start to first message < 4 s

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

### One-Click Install · 一键装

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

### LLM Configuration · LLM 配置入口

A single CLI handles all LLM wiring (provider keys, default model, probes,
health). Works identically on Linux / macOS / Windows.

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

### Configuration UI · 配置界面 (3 选 1)

Three interfaces share one schema (`algorithm/cli/_config_schema.py`).
Pick whichever matches your workflow:

```bash
# [A] CLI wizard — 引导式 (类似 openclaw `configure`)
via54algo configure                 # walk all sections (llm / telegram / service)
via54algo configure llm             # only the llm section
via54algo configure --show          # read-only dump
make cfg-wizard SEC=llm

# [B] Full-screen TUI — 终端全屏表单 (借鉴 hermes schema-driven AutoField)
# ↑↓/←→: navigate · Enter: edit field · Ctrl-S: save · Ctrl-Q: quit
via54algo config-tui
via54algo config-tui --section service
make cfg-tui

# [C] Web UI — 轻量 Web 界面 (借鉴 openclaw Control UI)
# Vanilla JS, no CDN, no build chain. Default 127.0.0.1:8765.
via54algo webui
via54algo webui --host 0.0.0.0 --port 9000
make webui PORT=9000
```

| | A · CLI wizard | B · TUI form | C · Web UI |
|---|---|---|---|
| **借鉴** | openclaw `configure` | hermes schema-driven AutoField | openclaw Control UI |
| **需要 SSH/TTY** | 任意 | 任意 (TTY) | 仅 browser |
| **依赖** | stdlib only | `prompt_toolkit` (已有) | `fastapi` + `uvicorn` (可选) |
| **多人协作** | ❌ | ❌ | ✅ (内网) |
| **schema-driven 校验** | ✅ (回车=保留) | ✅ | ✅ (前端即时校验) |

**Rules:**

- The **fallback chain** (`minimax-cn → sensenova → deepseek`) is hardcoded in
  `algorithm/workers/pi_pool.py` and **cannot** be reordered via yaml — it's a
  production safety contract. The CLI never edits it.
- **default** is hot-swappable via `llm use`. Takes effect after a manual
  `sudo systemctl restart algorithm-telegram-bot.service` (the CLI never
  self-restarts).
- Provider metadata lives in `config/llm_providers.yaml` — single source of
  truth, mirrored from `~/.hermes/.env` schema.

Full docs: [`docs/llm/llm-configuration.md`](./docs/llm/llm-configuration.md)
(中文) · [`.en.md`](./docs/llm/llm-configuration.en.md) (English).

### Repository Layout · 仓库布局

```
via54algo/
├── README.md                         ← you are here (bilingual)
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

### Vendored Components · 外部依赖

| Component / 组件 | Role / 角色 | One-Click Surface / 一键入口 |
|---|---|---|
| **Hermes** (vendor CLI) | Last-resort LLM fallback. Bridged **only** via `algorithm/workers/hermes_fallback.py`. | Lives outside this repo. `install.sh` assumes `/usr/local/lib/hermes-agent/venv`. See `docs/HERMES_INTEGRATION.md`. |
| **OpenClaw** (optional personal-AI gateway) | Optional sidecar on `127.0.0.1:18789`. | `make openclaw` → installs `openclaw-gateway.sh` + systemd unit + config skeleton. See `docs/OPENCLAW_INTEGRATION.md`. |
| **Redis 8.x** | Hot pipeline cache + feedback store. | Spun up automatically by `docker-compose.yml`. Local install: `apt install redis-server`. |
| **LanceDB** | Local vector store for embedder fallback chain. | First run downloads via `lancedb_embedder_selector.py`. |

### Hard Operational Rules · 运营红线

> 🚫 **`algorithm-telegram-bot` is a host systemd-managed service.**
> From inside the agent you MAY read state (journalctl, ps, JSONL) but
> MUST NOT stop / restart / disable / kill the service. If a change
> requires it, surface to the operator — never auto-restart.

### License / 许可证

MIT — see [LICENSE](./LICENSE).

---

## ZH · 中文

### via54algo 是什么？

**via54algo** 是"算法驱动多通道 AI Bot"的开源核心。路由**纯确定性 Python** — 热路径无 LLM 调用。LLM（Hermes / Pi / OpenClaw）只通过**唯一一个**授权桥接点 `hermes_fallback.fallback_to_pi()` 进入，且仅在 ML 置信度低于阈值时触发。

系统的设计目标是 **failsafe 行为 / 零停机 / 可审计**。每个决策都能追溯，每次从"规则"到"ML"的晋升都可回滚。生产运行时数据：

- **20/20 验收套件绿 · 388+ 断言 · 0 警报**（`master_acceptance.last.json`）
- 路由 P99 < 50 ms（确定性 Layer 1 + Layer 2b）
- 冷启动到首条消息 < 4 s

### 架构（5 秒版）

```
Telegram / Discord / 飞书
        │
        ▼
   通道适配器（python-telegram-bot、discord.py、aiohttp）
        │
        ▼
   算法路由器（3 层 + ML）              ◀── Layer 1: 显式覆盖
        │                                ◀── Layer 2: ML（Qwen3-Embedding + LogReg）
        │                                ◀── Layer 2b: 降级 regex
        ▼
   Pi Worker 池（5 条 RPC pipeline）
        │
        ├─ code_review  bulk_lint  git_op  test_run  web_fetch
        │
        ▼
   存储：Redis（热）+ LanceDB（向量）+ QMD（上下文记忆）
        │
        ▼
   Hermes fallback（vendor）+ OpenClaw（可选个人 AI 网关）
```

### LLM 配置入口

一行命令搞定 LLM 配置（新增 provider、切换 default、探活、健康检查）。
三平台一致（Linux / macOS / Windows）。

```bash
# 看现在部署了哪些
via54algo llm list                # 20+ 已注册 provider
via54algo llm chain               # 3 槽位确定性 fallback 链
via54algo llm health              # env 变量检测（无网络请求）

# 新增 provider
via54algo llm add openai --key=sk-xxx      # 写 .env
via54algo llm add anthropic               # 交互输入（不回显）

# 切换默认
via54algo llm use openai gpt-5            # 改 config/llm_providers.yaml
via54algo llm use anthropic claude-sonnet-4.5

# 探活
via54algo llm test sensenova              # 走完整 pi_pool RPC 路径

# 或者用 Makefile
make llm-list
make llm-use P=openai M=gpt-5
make llm-add P=openai KEY=sk-xxx
make llm-test P=sensenova
make llm-health
make llm-doctor
```

### 配置界面 · Configuration UI (3 选 1)

三种界面共享同一份 schema（`algorithm/cli/_config_schema.py`），选最适合你工作流的：

```bash
# [A] CLI 向导 — 引导式 (借鉴 openclaw `configure`)
via54algo configure                 # 走全部 section (llm / telegram / service)
via54algo configure llm             # 只跑 llm
via54algo configure --show          # 只读 dump
make cfg-wizard SEC=llm

# [B] 全屏 TUI — 终端表单 (借鉴 hermes schema-driven AutoField)
# ↑↓/←→: 切换 · Enter: 编辑 · Ctrl-S: 保存 · Ctrl-Q: 退出
via54algo config-tui
via54algo config-tui --section service
make cfg-tui

# [C] Web UI — 轻量 Web (借鉴 openclaw Control UI)
# Vanilla JS, 无 CDN, 无构建链. 默认 127.0.0.1:8765.
via54algo webui
via54algo webui --host 0.0.0.0 --port 9000
make webui PORT=9000
```

| | A · CLI 向导 | B · TUI 表单 | C · Web UI |
|---|---|---|---|
| **借鉴** | openclaw `configure` | hermes schema-driven | openclaw Control UI |
| **要 SSH/TTY** | 任意 | 任意 (TTY) | 仅 browser |
| **依赖** | stdlib | `prompt_toolkit` (已有) | `fastapi` + `uvicorn` (可选) |
| **多人协作** | ❌ | ❌ | ✅ (内网) |

**铁律：**

- **Fallback 链**（`minimax-cn → sensenova → deepseek`）在
  `algorithm/workers/pi_pool.py` 里硬编码，**不能**通过 yaml 重排 ——
  这是生产安全契约。CLI 永远不会去改它。
- **default** 可以通过 `llm use` 热切换，但**必须人工重启**
  `sudo systemctl restart algorithm-telegram-bot.service` 才生效（CLI 永远不会自行重启宿主）。
- Provider 元数据集中在 `config/llm_providers.yaml`，从 `~/.hermes/.env`
  的 30+ provider 模板同步过来，是 single source of truth。

完整文档：[`docs/llm/llm-configuration.md`](./docs/llm/llm-configuration.md)（中文）·
[`.en.md`](./docs/llm/llm-configuration.en.md)（English）。

### 仓库布局

```
via54algo/
├── README.md                         ← 你在这里（中英对照）
├── LICENSE                           MIT
├── CHANGELOG.md
├── CONTRIBUTING.md
├── .gitignore
├── .env.example                      密钥骨架
├── requirements.txt
├── Dockerfile.algo                   容器镜像
├── docker-compose.yml                一键容器编排
├── Makefile                          一键入口（install/up/down/test/...）
├── install.sh                        裸 shell 安装器
│
├── algorithm/                        ★ 核心 Python 源码（routers/channels/storage/workers/hooks/inference/utils）
│   ├── cli/                          ★ via54algo CLI (python -m algorithm.cli)
│   └── README.md                     中英对照目录指南
│
├── config/                           静态配置（yaml, 单一事实来源）
│   └── llm_providers.yaml            ★ LLM provider 注册表 (20+ providers)
│
├── ops/                              watchdog、健康诊断、验收 harness
│   └── README.md
│
├── tests/                            pytest 套件（按 phase 编号，36 个文件）
│   └── README.md
│
├── deploy/                           一键部署产物
│   ├── README.md                     中英对照部署指南
│   ├── systemd/                      *.service 文件（按惯例仅英文）
│   │   └── README.md                 中英对照 systemd 指南
│   ├── docker/                       （已弃用，见顶层 docker-compose.yml）
│   └── env/
│       └── openclaw.example.json
│
└── docs/                             长篇中英对照文档
    ├── ARCHITECTURE.md
    ├── ALGORITHM_ROUTER.md
    ├── HERMES_INTEGRATION.md
    ├── OPENCLAW_INTEGRATION.md
    ├── llm/
    │   ├── llm-configuration.md      ★ LLM provider 集成指南 (中文)
    │   └── llm-configuration.en.md   ★ LLM provider integration guide (English)
    └── DEPLOYMENT.md
```

### 外部依赖

| 组件 | 角色 | 一键入口 |
|---|---|---|
| **Hermes**（vendor CLI） | 最后兜底的 LLM 路径。**唯一**桥接点是 `algorithm/workers/hermes_fallback.py`。 | 不在本仓库里。`install.sh` 假定 `/usr/local/lib/hermes-agent/venv`。详见 `docs/HERMES_INTEGRATION.md`。 |
| **OpenClaw**（可选个人 AI 网关） | 可选 sidecar，监听 `127.0.0.1:18789`。 | `make openclaw` → 安装 `openclaw-gateway.sh` + systemd unit + 配置骨架。详见 `docs/OPENCLAW_INTEGRATION.md`。 |
| **Redis 8.x** | pipeline 热缓存 + feedback store。 | `docker-compose.yml` 自动启。本地装：`apt install redis-server`。 |
| **LanceDB** | 本地向量库，给 embedder fallback chain 用。 | 首次跑 `lancedb_embedder_selector.py` 时下载。 |

### 运营红线

> 🚫 **`algorithm-telegram-bot` 是宿主机 systemd 托管服务。**
> 在 agent 内部允许**只读**查看（journalctl / ps / JSONL），
> 但**绝对不可** stop / restart / disable / kill 服务。
> 如果任务真的需要重启，告知运维，不要自己动手。

### 许可证

MIT — 见 [LICENSE](./LICENSE)。
