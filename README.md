<!-- via54-gh-hero:start -->
# via54algo

> 气隙环境里的私有 LLM 路由 + 双存储 RAG——能用规则秒回的绝不让大模型瞎猜，云端一步都碰不到你的数据。

**核心能力**

- 确定性 4 层路由：热路径 P99 < 50 ms，零云端泄露
- 双存储 RAG：SQLite FTS5 / BM25 词法 + HNSW 向量 + PPR 图链接，词法与语义各管一半
- 反幻觉审计闸门：388+ 条确定性断言，置信度不足即回退，不出结论
- 跨平台一键运维：`make install / up / status / test`，Linux、macOS、Windows（Git Bash / WSL）同一套入口

**快速开始**

```bash
make install     # 建 venv、写 .env、装服务
make test        # 跑 master_acceptance 自测
```

文档索引：[llms.txt](./llms.txt) · 完整说明见下方原有章节。
<!-- via54-gh-hero:end -->

<!-- via54Lab-brand-header:start -->
<div align="center">
  <img src="./assets/via54-icon-128.png?v=70" alt="via54algo" width="64" height="64" />
  <br/>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/via54lab-mark-dark.svg?v=71" />
    <img src="./assets/via54lab-mark.svg?v=71" alt="54" height="36" />
  </picture>
  <p><strong>via54algo</strong></p>
</div>
<!-- via54Lab-brand-header:end -->

<!-- via54Lab-growth-cta:start -->
<p align="center">
  <a href="https://via54.net/index/en/project-via54algo.html"><strong>🚀 EN Specs</strong></a> · 
  <a href="https://via54.net/index/en/blog/enterprise-4-layer-llm-vs-raw-chatgpt-api.html"><strong>📖 Air-Gapped Dual-Store RAG Benchmark</strong></a> · 
  <a href="https://via54.net/index/blog/enterprise-4-layer-llm-vs-raw-chatgpt-api.html"><strong>📖 四层改造架构</strong></a> · 
  <a href="https://via54.net/mcp"><strong>🔌 MCP Index</strong></a> · 
  <a href="https://via54.net/index/en/services.html"><strong>🛠️ Enterprise Architecture</strong></a>
</p>
<p align="center"><sub>Want this running behind your firewall in 2–4 weeks? — <a href="https://via54.net/index/services.html?utm_source=github&utm_medium=readme&utm_campaign=via54algo">get a 30s estimate &amp; full source code delivery on via54.net</a>.</sub></p>
<!-- via54Lab-growth-cta:end -->

<!-- via54Lab-tagline:start -->
> **能用规则秒回的，绝不让大模型瞎猜。**
>
> *Fast rules handle the obvious. AI steps in only when it counts.*
<!-- via54Lab-tagline:end -->

<div align="center">


> **🌐 Language**: [🇨🇳 中文](#) (current) | [🇺🇸 English](./README_EN.md)
>
> _This document is in Chinese. For English, click above._

</div>

---

## 1. via54algo 是什么？

### 4-Layer Air-Gapped Private LLM & Dual-Store RAG Architecture (EN)

| Dimension | **via54algo** (Deterministic 4-Layer) | Raw Cloud API Wrappers | Generic Vector-Only RAG |
|---|---|---|---|
| **Air-Gapped Private LLM Routing** | Yes (deterministic P99 <50 ms hot path, zero cloud leak) | Cloud-dependent | Mixed |
| **Dual-Store RAG (Lexical + Vector)** | Yes (SQLite FTS5 / BM25 + HNSW + PPR graph linking) | No | Vector only |
| **Anti-Hallucination Audit Gate** | Yes (388+ deterministic assertions, fallback confidence gate) | None | Best-effort prompt |
| **Auditability & Rollback** | Full traceable routing + replayable state | Opaque | Partial |

> **Full English Benchmark & Enterprise Architecture**: [4-Layer Private LLM & Dual-Store RAG vs Raw API Wrappers (EN)](https://via54.net/index/en/blog/enterprise-4-layer-llm-vs-raw-chatgpt-api.html) · [Enterprise Air-Gapped Deployment Specs (EN)](https://via54.net/index/en/services.html)

**via54algo** 是"算法驱动多通道 AI Bot"的开源核心。路由**纯确定性 Python** — 热路径无 LLM 调用。LLM（Hermes / Pi / OpenClaw）只通过**唯一一个**授权桥接点 `hermes_fallback.fallback_to_pi()` 进入，且仅在 ML 置信度低于阈值时触发。

系统的设计目标是 **failsafe 行为 / 零停机 / 可审计**。每个决策都能追溯，每次从"规则"到"ML"的递升都可回滚。生产运行时数据：

- **20/20 验收套件绿 · 388+ 断言 · 0 警报**（`master_acceptance.last.json`）
- 路由 P99 < 50 ms（确定性 Layer 1 + Layer 2b）
- 冷启动到首条消息 < 4 s

> [!NOTE]
> **集成原则**：在本系统中，除 `via54Larkbotgo` 与 `via54Larkfix` 为默认必选组件外，飞书、Telegram、腾讯文档、飞书文档、Google文档等均作为可选的外部集成选项，并非默认必选选项。用户可根据部署环境自由启用或关闭对应的通道适配器。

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

### 一键安装

```bash
# 方案 A — 系统级 systemd (生产部署)
make install

# 方案 B — Docker Compose (容器优先)
docker compose up -d

# 方案 C — 本地开发
make dev
```

配置密钥并启动：
```bash
$EDITOR .env                         # 填入 TELEGRAM_BOT_TOKEN 等
sudo systemctl restart algorithm-telegram-bot.service
make test                            # 运行 master_acceptance 自检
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

| 方案 | A · CLI 向导 | B · TUI 表单 | C · Web UI |
|---|---|---|---|
| **借鉴** | openclaw `configure` | hermes schema-driven | openclaw Control UI |
| **需要 SSH/TTY** | 任意 | 任意 (TTY) | 仅 browser |
| **依赖** | stdlib | `prompt_toolkit` (已有) | `fastapi` + `uvicorn` (可选) |
| **多人协作** | ❌ | ❌ | ✅ (内网) |

**铁律：**

- **Fallback 链**（`minimax-cn → sensenova → deepseek`）在 `algorithm/workers/pi_pool.py` 里硬编码，**不能**通过 yaml 重排 —— 这是生产安全契约。CLI 永远不会去改它。
- **default** 可以通过 `llm use` 热切换，但**必须人工重启** `sudo systemctl restart algorithm-telegram-bot.service` 才生效（CLI 永远不会自行重启宿主）。
- Provider 元数据集中在 `config/llm_providers.yaml`，从 `~/.hermes/.env` 的 30+ provider 模板同步过来，是 single source of truth。

完整文档：[`docs/llm/llm-configuration.md`](./docs/llm/llm-configuration.md)（中文）· [`.en.md`](./docs/llm/llm-configuration.en.md)（English）。

### 仓库布局

```
via54algo/
├── README.md                         ← 你在这里（中文）
├── README_EN.md                      ← 英文 README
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
> 在 agent 内部允许**只读**查看（journalctl / ps / JSONL），但**绝对不可** stop / restart / disable / kill 服务。如果任务真的需要重启，告知运维，不要自己动手。

### 验证与集成状态

- **单元测试自检**：312 个测试用例在 Ubuntu 环境下已全部 100% 绿灯通过，全局 Mock 与测试环境隔离已成功修复。
- **DeepSeek Harness 集成**：成功通过 `via54Plugin` 的 MCP 桥接器接入 `DeepSeek_harness`（Cordis 引擎），暴露 `algo_llm_list`、`algo_llm_use` 及 `algo_llm_test` 等工具。

### 许可证

MIT — 见 [LICENSE](./LICENSE)。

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

<!-- via54-license-policy -->
## License / 许可协议

本项目采用 **双授权（dual licensing）**，可任选其一：

- **MIT License（默认）**：OSI 认可许可证，全文见 [LICENSE](./LICENSE)。允许商业使用、修改、分发、再许可，仅需保留版权与许可声明；选择本协议不受下方排除条款约束。
- **via54Lab Source-Available Permissive License v1.0（Anti-Claude-Code Edition）**：`LicenseRef-via54Lab-SAL-Permissive-NoClaudeCode-1.0`，全文见 [LICENSE-SAL](./LICENSE-SAL) 与 [NOTICE](./NOTICE)。明文禁止 **Anthropic, PBC**、**Claude Code**（CLI / IDE / Cloud / SDK）及任何 Anthropic 爬虫/模型（`ClaudeBot` / `Claude-SearchBot` / `Claude-Web` / `Claude-User` / `anthropic-ai`）读取、索引、修改、提交或用于训练；违者授权立即自动终止。

除在分发或部署时明确声明采用 SAL 外，默认按 MIT 协议使用。详见 [LICENSING.md](./LICENSING.md)。