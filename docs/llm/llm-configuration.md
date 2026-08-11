# via54algo LLM 配置指南 / LLM Configuration Guide

> **TL;DR** — 一行命令搞定 LLM 配置: `via54algo llm list/use/test/health/add`.
> 三平台一致 (Linux / macOS / Windows). 不写 yaml, 不改代码, 不重启宿主.
>
> **TL;DR (EN)** — One command for LLM config: `via54algo llm list/use/test/health/add`.
> Works the same on Linux / macOS / Windows. No yaml edits, no code changes, no auto-restart.

---

## 目录 / Contents

1. [设计哲学 / Design Philosophy](#1-设计哲学--design-philosophy)
2. [已部署的 LLM / Deployed LLMs](#2-已部署的-llm--deployed-llms)
3. [新增一个 LLM / Add a New LLM](#3-新增一个-llm--add-a-new-llm)
4. [切换默认 / Switch Default](#4-切换默认--switch-default)
5. [探活 / Probe / Test](#5-探活--probe--test)
6. [健康检查 / Health Check](#6-健康检查--health-check)
7. [Fallback Chain 铁律 / Deterministic Fallback](#7-fallback-chain-铁律--deterministic-fallback)
8. [配置文件 / Config Files](#8-配置文件--config-files)
9. [CLI 命令清单 / CLI Reference](#9-cli-命令清单--cli-reference)
10. [三平台差异 / Platform Differences](#10-三平台差异--platform-differences)
11. [故障排查 / Troubleshooting](#11-故障排查--troubleshooting)
12. [双平台 AI 工具链集成 / Dual-Platform Integration](#12-双平台-ai-工具链集成--dual-platform-integration)

---

## 1. 设计哲学 / Design Philosophy

### 中文

via54algo 的 LLM 调用遵循**铁律** (deterministic safety contract):

1. **Fallback chain 不可改**: `(minimax-cn, MiniMax-M3) → (sensenova, deepseek-v4-flash) → (deepseek, deepseek-v4-flash)` 三个槽位在 `algorithm/workers/pi_pool.py:DEFAULT_FALLBACK_CHAIN` 硬编码. 任何 429/5xx/402/余额耗尽都会自动降级, **不打断用户任务**.
2. **Provider 元数据可注册**: `config/llm_providers.yaml` 列出 30+ provider 的元信息 (family, region, models, env vars), 用户可以注册/取消注册, 但**不影响 fallback chain 顺序**.
3. **default 可热切换**: `via54algo llm use <provider> <model>` 改 yaml 里的 `default: {provider, model}`, 下次用户显式调用 (不走 fallback) 时生效.
4. **本算法不允许自行重启宿主服务**: `algorithm-telegram-bot` 是常驻 systemd 进程, 配置变更需人工 `sudo systemctl restart algorithm-telegram-bot`. CLI 会明确提示, 不会偷偷重启.

### English

via54algo's LLM dispatch follows a **deterministic safety contract**:

1. **Fallback chain is frozen**: `(minimax-cn, MiniMax-M3) → (sensenova, deepseek-v4-flash) → (deepseek, deepseek-v4-flash)` is hardcoded in `algorithm/workers/pi_pool.py:DEFAULT_FALLBACK_CHAIN`. Any 429/5xx/402/billing-exhausted auto-falls-through; **user tasks never break**.
2. **Provider metadata is configurable**: `config/llm_providers.yaml` lists 30+ providers (family, region, models, env vars). Users can register/unregister without touching chain order.
3. **default is hot-swappable**: `via54algo llm use <provider> <model>` rewrites yaml's `default` block. Takes effect on next user-explicit dispatch (not on the deterministic chain).
4. **The algo bot never self-restarts**: `algorithm-telegram-bot` is a long-running systemd service. Config changes need manual `sudo systemctl restart algorithm-telegram-bot`. The CLI prompts and never restarts silently.

---

## 2. 已部署的 LLM / Deployed LLMs

### 中文

当前机器 (`Ubuntu 26.04`) 已部署:

| Provider | Model | API Key Env | Base URL | 角色 |
|---|---|---|---|---|
| **minimax-cn** | `MiniMax-M3` | `MINIMAX_CN_API_KEY` | `https://api.minimaxi.com/anthropic` | 主链 (priority=10) |
| **sensenova** | `deepseek-v4-flash` | `SENSENOVA_API_KEY` | `https://api.sensenova.cn/v1` | 降级 1 (priority=20) |
| **deepseek** | `deepseek-v4-flash` | `DEEPSEEK_API_KEY` | `https://api.deepseek.com/v1` | 降级 2 (priority=30) |

这三个 provider 的 key 在 `~/.hermes/.env` 已经设置好了. 安装 via54algo 后会自动发现并归入 fallback chain.

### English

Currently deployed on `Ubuntu 26.04`:

| Provider | Model | API Key Env | Base URL | Role |
|---|---|---|---|---|
| **minimax-cn** | `MiniMax-M3` | `MINIMAX_CN_API_KEY` | `https://api.minimaxi.com/anthropic` | Primary (priority=10) |
| **sensenova** | `deepseek-v4-flash` | `SENSENOVA_API_KEY` | `https://api.sensenova.cn/v1` | Fallback 1 (priority=20) |
| **deepseek** | `deepseek-v4-flash` | `DEEPSEEK_API_KEY` | `https://api.deepseek.com/v1` | Fallback 2 (priority=30) |

These three providers' keys are pre-set in `~/.hermes/.env`. After installing via54algo they're auto-discovered and joined to the fallback chain.

---

## 3. 新增一个 LLM / Add a New LLM

### 中文

示例: 新增 OpenAI 官方 (gpt-5).

```bash
# 1. 列出可选 provider, 看 openai 在不在
via54algo llm list

# 2. 写 key 到 .env (交互, 不回显)
via54algo llm add openai
# 提示: 输入 OPENAI_API_KEY (输入不回显): sk-...

# 或者直接传:
via54algo llm add openai --key=sk-xxxx

# 3. 改默认到 gpt-5
via54algo llm use openai gpt-5

# 4. 探活 (网络请求)
via54algo llm test openai gpt-5

# 5. 重启宿主 (必须人工)
sudo systemctl restart algorithm-telegram-bot
```

写盘位置:

- `OPENAI_API_KEY` 写到 `<repo>/.env` (项目级, 不污染 `~/.bashrc`)
- default 切换写到 `config/llm_providers.yaml` 的 `default: {provider, model}`
- 重启后 `pi_pool` 会读到新 default, 用户显式请求会走 openai; fallback 仍走 minimax-cn → sensenova → deepseek.

### English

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

## 4. 切换默认 / Switch Default

### 中文

```bash
via54algo llm use <provider> [model]
```

写 `config/llm_providers.yaml` 里的 `default:` 段. 校验:

- provider 必须在 yaml 注册
- model 必须在该 provider 的 `models:` 列表里
- 如果 provider 没配 key, 默认拒绝; 用 `--force` 强制写 (但运行时会被跳过)

**热生效**: yaml 改了, **必须重启宿主**才生效 (算法进程是常驻的). CLI 会明确提示.

```bash
$ via54algo llm use openai gpt-5
✓ default set → openai/gpt-5
  written to /root/Desktop/developments/via54algo/config/llm_providers.yaml

⚠ 注意: yaml 改了, 但宿主 algorithm-telegram-bot 进程是常驻的,
  默认 provider/model 在重启时才生效.
  本 CLI 不允许自行重启宿主服务, 请人工执行:
    sudo systemctl restart algorithm-telegram-bot
```

### English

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

## 5. 探活 / Probe / Test

### 中文

```bash
via54algo llm test <provider> [model]
```

发一条 `"[via54algo llm test] reply with exactly: OK"` 给 provider, 验证:

- API key 有效
- base_url 通
- model id 被 provider 接受

实际通过 `pi_pool.run_pi_rpc()` 走完整路径 (Pi subprocess + JSONL RPC), timeout 默认 60s.

### English

```bash
via54algo llm test <provider> [model]
```

Sends `"[via54algo llm test] reply with exactly: OK"` to the provider; verifies:

- API key is valid
- base_url is reachable
- model id is accepted by the provider

Goes through the full `pi_pool.run_pi_rpc()` path (Pi subprocess + JSONL RPC). Default timeout 60s.

---

## 6. 健康检查 / Health Check

### 中文

```bash
via54algo llm health
```

无网络请求 — 只看 env var 是否设置. 输出:

- `● ready`    — enabled + API key 设置了
- `◐ no-key`   — enabled 但 API key 未设
- `○ disabled` — yaml 里 enabled=false

### English

```bash
via54algo llm health
```

No network calls — only checks env vars. Output:

- `● ready`    — enabled + API key set
- `◐ no-key`   — enabled but API key unset
- `○ disabled` — enabled=false in yaml

---

## 7. Fallback Chain 铁律 / Deterministic Fallback

### 中文

`algorithm/workers/pi_pool.py` 硬编码:

```python
DEFAULT_FALLBACK_CHAIN = [
    ("minimax-cn", "MiniMax-M3"),       # priority 10
    ("sensenova", "deepseek-v4-flash"), # priority 20
    ("deepseek", "deepseek-v4-flash"),  # priority 30
]
```

触发降级的错误:

- 网络/transient: 429 / 5xx / 连接重置 / 超时握手
- 计费/额度: 402 / insufficient balance / payment required / quota exceeded / billing

不触发降级 (会立刻返回给 caller):

- idle timeout (Pi worker 可能在中途改过文件)
- 协议错误 (同上)
- cancelled (优雅关闭)

冷却机制 (`provider_health.py`):

- 窗口内 3 次失败 (默认 5 分钟) → 该 provider 进入 60s 冷却
- 期间该 provider 在 fallback chain 里被跳过
- 用户显式选择的 provider 永远不被冷却跳过
- 一次成功立即清零计数

### English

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

## 8. 配置文件 / Config Files

### 中文

| 文件 | 作用 | 谁编辑 |
|---|---|---|
| `config/llm_providers.yaml` | provider 元数据 (family/region/models/env vars/priority) | `via54algo llm use` 改 default 段; 其他段人工维护 (PR review) |
| `.env` (项目级) | 所有 `*_API_KEY` / `*_BASE_URL` | `via54algo llm add` 自动写; 或手动 |
| `algorithm/workers/pi_pool.py` | `DEFAULT_FALLBACK_CHAIN` (硬编码) | **不可改**, PR review only |
| `algorithm/workers/provider_adapter.py` | adapter 抽象 + registry 加载 | review |
| `~/.pi/agent/settings.json` | pi CLI 内部 provider 注册 (optional) | `pi --setup` 或人工 |

### English

| File | Purpose | Edited by |
|---|---|---|
| `config/llm_providers.yaml` | provider metadata (family/region/models/env vars/priority) | `via54algo llm use` writes default block; other sections require PR review |
| `.env` (project-scoped) | all `*_API_KEY` / `*_BASE_URL` | `via54algo llm add` writes automatically; or manually |
| `algorithm/workers/pi_pool.py` | `DEFAULT_FALLBACK_CHAIN` (hardcoded) | **NEVER** edit; PR review only |
| `algorithm/workers/provider_adapter.py` | adapter abstraction + registry loader | review |
| `~/.pi/agent/settings.json` | pi CLI internal provider registration (optional) | `pi --setup` or manually |

---

## 9. CLI 命令清单 / CLI Reference

### 中文

```text
via54algo llm list               列出全部已注册的 provider (按 priority 排序)
via54algo llm chain              显示 deterministic fallback chain
via54algo llm health             检查每个 provider 的 env 配置 (no network)
via54algo llm use <p> [model]    切换 default (写 yaml); --force 强制
via54algo llm test <p> [model]   探活 (走 pi_pool.run_pi_rpc)
via54algo llm add <p>            添加 API key (写 .env); --key= 直接传
via54algo llm registry           registry 元信息 + yaml 校验
via54algo llm docs               打印配置文档路径
via54algo doctor                 系统健康检查
via54algo version                打印版本
via54algo restart                提示人工重启 (本 CLI 不允许自行重启宿主)
via54algo logs [N]               tail 最近 N 行日志 (默认 50)
```

### English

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

## 10. 三平台差异 / Platform Differences

### 中文

| 平台 | 入口 | Python 路径 | 日志路径 |
|---|---|---|---|
| **Linux** | `ops/scripts/via54algo` (bash) | `python3` | `/var/log/algorithm-telegram-bot/` |
| **macOS** | 同上 (bash 通用) | `python3` (Homebrew) | `~/Library/Logs/via54algo/` |
| **Windows** | `ops/scripts/via54algo.ps1` | `python` (py launcher) | `%LOCALAPPDATA%\via54algo\logs\` |

服务管理:

- **Linux**: `systemctl restart algorithm-telegram-bot`
- **macOS**: `launchctl unload && launchctl load ~/Library/LaunchAgents/com.via54algo.algo.plist`
- **Windows**: `Restart-Service algorithm-telegram-bot` (NSSM 包装)

### English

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

## 11. 故障排查 / Troubleshooting

### 中文

| 症状 | 原因 | 解决 |
|---|---|---|
| `llm list` 不显示 provider | yaml 缺失或语法错 | `via54algo llm registry` 看 yaml 校验 |
| `llm test` 报 401 | key 错或被吊销 | `via54algo llm add <p> --key=<new> --force` 重写 |
| `llm test` 报 402 / 余额 | 该 provider 没额度 | 加 key, 或者等链降级到下一个 provider |
| `llm use` 后没生效 | 没重启宿主 | `sudo systemctl restart algorithm-telegram-bot` |
| `llm use` 报 `not configured` | 没配 key | 先 `llm add`, 或 `--force` |
| Fallback 一直走 sensenova | minimax-cn 在冷却 | 看 `provider_health.jsonl`; 60s 后自动恢复 |
| 全链失败 | 全网问题 / 全 key 失效 | `journalctl -u algorithm-telegram-bot -n 100` 看根因 |

### English

| Symptom | Cause | Fix |
|---|---|---|
| `llm list` shows no providers | yaml missing or invalid | run `via54algo llm registry` for yaml validation |
| `llm test` returns 401 | key wrong or revoked | `via54algo llm add <p> --key=<new> --force` |
| `llm test` returns 402 / out-of-credit | provider has no balance | add credit, or let chain fall through to next provider |
| `llm use` doesn't take effect | host not restarted | `sudo systemctl restart algorithm-telegram-bot` |
| `llm use` says `not configured` | no key | run `llm add` first, or pass `--force` |
| Fallback always lands on sensenova | minimax-cn in cool-down | inspect `provider_health.jsonl`; auto-recovers in 60s |
| Whole chain fails | global outage / all keys invalid | `journalctl -u algorithm-telegram-bot -n 100` for root cause |
---

## 12. 双平台 AI 工具链集成 / Dual-Platform Integration

> 🆕 **2026-08-11 集成**: 18 篇双平台原始文档 (6 MiniMax + 12 Zhipu BigModel)
> 已收编进 `via54algo/docs/llm/dual-platform/`. 本节只列入口, 详见该目录.

### 12.1 入口

```bash
# 列出本地缓存 (18 文档)
make dual-platform-list

# 健康检查 (hermes skill + 本地缓存 + 4 个适配器)
make dual-platform-health

# 增量抓取 (单 URL) / 全量重集成
make dual-platform-fetch URL="https://docs.bigmodel.cn/cn/guide/tools/batch"
make dual-platform-integrate

# 烟测
make dual-platform-test    # 31 个 check
```

CLI 等价:

```bash
via54algo dual-platform list
via54algo dual-platform health
via54algo dual-platform fetch <url>
via54algo dual-platform integrate
via54algo dual-platform ad-hoc zhipu-chat "你好"
via54algo dual-platform ad-hoc zhipu-parse /path/to/file.pdf --tool lite
via54algo dual-platform ad-hoc minimax-mcp                          # discover
via54algo dual-platform ad-hoc minimax-mcp --tool text_to_image \
       --kv 'prompt=赛博朋克夜景, 16:9'
```

### 12.2 在 `llm_providers.yaml` 中的两个新 provider

| provider | base_url | models |
|---|---|---|
| `zhipu` (智谱 BigModel) | `https://open.bigmodel.cn/api/paas/v4` | glm-5.2, glm-4.7, glm-4-plus, glm-4-flash, cogview-3 |
| `minimax-global` (MiniMax 海外) | `https://api.minimax.io/anthropic` | MiniMax-M3-global |

> ⚠️ **铁律未破坏**: fallback_chain 仍硬编码 `minimax-cn → sensenova → deepseek`
> (`pi_pool.py` 中, 不可由 yaml 改). 两个新 provider 仅作为"可启用清单",
> 用户自由 enable/use, 不影响主链.

### 12.3 算法适配器 (4 个 reference adapter)

```
algorithm/inference/
├── dual_platform_skill_loader.py   # hermes skill 加载 (SSOT)
├── zhipu_chat.py                   # OpenAI-compat 通用对话
├── zhipu_file_parser.py            # Prime/Expert/Lite 文件解析
└── minimax_mcp_client.py           # MCP stdio 子进程 wrapper
```

> 当前状态: **reference adapter** (不在 hot path). 接 router 需要后续评估
> algorithm_router.py 的 provider_resolution 扩展点.

### 12.4 完整文档索引

主索引: [`dual-platform/README.md`](./dual-platform/README.md) · 
分类索引: [`dual-platform/INDEX.md`](./dual-platform/INDEX.md) · 
集成手册: [`dual-platform/INTEGRATED_REFERENCE.md`](./dual-platform/INTEGRATED_REFERENCE.md) (12 章节) · 
本次集成报告: [`dual-platform/INTEGRATION_REPORT.md`](./dual-platform/INTEGRATION_REPORT.md)

---
