# via54algo · 双平台 AI 工具链集成报告

> **集成日期**：2026-08-11 ~14:00 UTC
> **执行者**：算法组 (via Telegram request: "将所有配置都集成到via54algo")
> **运行模式**：纯文件 + 代码写入, **未重启任何宿主服务**

---

## 一、目标 / 背景

把 2026-08-11 早先在 hermes 侧抓取的"双平台 AI 工具链" (MiniMax +
Zhipu BigModel, 18 篇文档) 的 **全部产物** 收编进 `via54algo` 内部,
使该集成成为 `via54algo` 的内置能力 (而非外部依赖).

---

## 二、变更清单 (本次)

### 2.1 新增 provider (`config/llm_providers.yaml`)

| provider | base_url | 模型 | 备注 |
|---|---|---|---|
| `zhipu` | `https://open.bigmodel.cn/api/paas/v4` | glm-5.2 / glm-4.7 / glm-4-plus / glm-4-flash / cogview-3 | docs.bigmodel.cn 最新平台, OpenAI-compat |
| `minimax-global` | `https://api.minimax.io/anthropic` | MiniMax-M3-global | 海外 deployment |

**约束遵守**:

- ✅ 不修改 `default` (仍 `minimax-cn` / `MiniMax-M3`)
- ✅ 不修改 `fallback_chain` (仍 `minimax-cn → sensenova → deepseek`)
- ✅ 两个新 provider 都是 `enabled: false` + `priority: 100` (不可重排到主链)
- ✅ 原有 `glm` provider 保留为 z.ai 别名 (兼容存量 GLM_API_KEY)

provider 总数: **16 → 18**.

### 2.2 `.env.example`

```diff
+ MINIMAX_GLOBAL_API_KEY=
+ MINIMAX_GLOBAL_BASE_URL=https://api.minimax.io/anthropic

+ # === ZHIPU BIGMODEL (智谱 AI 开放平台, 2026-08-11 集成) ===
+ ZHIPU_API_KEY=
+ ZHIPU_BASE_URL=https://open.bigmodel.cn/api/paas/v4
```

### 2.3 新增算法模块 (`algorithm/inference/`)

| 文件 | 行数 | 作用 |
|---|---|---|
| `zhipu_chat.py` | 170 | Zhipu OpenAI-compatible chat (glm-5.2/4.7/4-plus/4-flash) |
| `zhipu_file_parser.py` | 232 | file-parser (Prime/Expert/Lite 三档, multipart, 24h URL) |
| `minimax_mcp_client.py` | 199 | MiniMax MCP Python 子进程 wrapper (10 tools) |
| `dual_platform_skill_loader.py` | 131 | hermes skill SSOT 加载 (fetch_one + integrate) |

适配器模式: 仅 **std-lib** (urllib + json + html.parser), 不引入第三方
依赖, 兼容 hermes venv (`/usr/local/lib/hermes-agent/venv`).

### 2.4 新增 CLI 子命令 (`algorithm/cli/dual_platform.py`, 255 行)

```bash
via54algo dual-platform list                    # 列 18 文档
via54algo dual-platform health                  # 健康 (hermes + 适配器)
via54algo dual-platform fetch <URL>             # 单 URL 增量抓取
via54algo dual-platform fetch-all               # 全量 (走 hermes integrate)
via54algo dual-platform integrate               # 重生成 INTEGRATED_REFERENCE.md
via54algo dual-platform ad-hoc zhipu-chat "…"   # ad-hoc 调用
via54algo dual-platform ad-hoc zhipu-parse <f>  # ad-hoc 调用
via54algo dual-platform ad-hoc minimax-mcp …    # ad-hoc 调用
```

`__main__.py` 加 9 行注册子命令.

### 2.5 Makefile 新增 5 个目标

```diff
+ dual-platform-list         列出 18 篇抓取文档
+ dual-platform-health       hermes skill + 本地缓存 + 适配器健康
+ dual-platform-fetch [URL]  单 URL 增量抓取 (无 URL=全量重集成)
+ dual-platform-integrate    从 raw_txt/ 重生成 INTEGRATED_REFERENCE.md
+ dual-platform-test         31 个 check 烟测

+ # test 目标依赖 venv (优先 .venv-test, 缺则用 system python3)
```

`make help` 已包含 5 个新目标.

### 2.6 新增文档 (`docs/llm/dual-platform/`)

```
dual-platform/                ← 新增目录
├── README.md                  5 KB   入口说明
├── INDEX.md                   3 KB   18 文档分类索引
├── INTEGRATED_REFERENCE.md   12 KB   12 章节集成手册 (从 hermes 复制)
├── HERMES_DEPLOYMENT_REPORT.md 3 KB  上次 hermes 部署的烟测报告
├── INTEGRATION_REPORT.md      (本文件)
├── raw_txt/   (18 文件, 220 KB)
└── raw_html/  (18 文件, 32 MB) — 可选, 可按需重新生成
```

主索引 `docs/llm/llm-configuration.md` 加第 12 章节 + TOC 条目, 中英对照
(73 行新增).

### 2.7 新增测试 (`tests/dual_platform/`)

```
tests/dual_platform/
├── run_smoke.py    201 行  纯-stdlib 烟测 (31 checks)
└── test_smoke.py   138 行  pytest 版 (备用)
```

`run_smoke.py` **不依赖 pytest**, 直接可用 `python3` 跑; 同时
`make dual-platform-test` 优先用 `.venv-test/bin/python` (已装 pytest+yaml).

### 2.8 未改动

- ❌ **`pi_pool.DEFAULT_FALLBACK_CHAIN`** (仍是 3 槽位, 铁律)
- ❌ **default 模型** (`minimax-cn` / `MiniMax-M3`)
- ❌ **`/root/.hermes/skills/dual-platform-docs-fetcher/`** (SSOT 在 hermes,
  via54algo 侧只复制产物 + 写引用)
- ❌ **任何 systemd 服务** — 本次为纯文件 + 代码写入, **未触碰**任何运行态

---

## 三、烟测结果

```
$ make dual-platform-test
============================================================
# 31/31 checks passed
# ✓ ALL GREEN — dual-platform integration is consistent
============================================================

明细:
  # 1. hermes skill availability     (3/3)
  # 2. local cache                   (3/3)
  # 3. llm_providers.yaml additions  (7/7)
  # 4. .env.example additions        (4/4)
  # 5. fallback_chain preserved 铁律 (3/3)
  # 6. adapter modules import        (5/5)
  # 7. adapter metadata              (6/6)
```

附加烟测:
- ✅ `make dual-platform-list` — 列出 18 文件
- ✅ `make dual-platform-health` — 整体 ✓ OK
- ✅ `via54algo llm list | wc -l` — 18 providers (16+2)

---

## 四、安全红线遵守 (证据)

| 红线 | 证据 |
|---|---|
| 1. 不 stop/restart/disable algorithm-telegram-bot | `git status` 显示本次未动任何 systemd unit; 无 `systemctl` 调用 |
| 2. 不 kill 宿主 python | 无 `kill`/`pkill`/`killall` 调用 |
| 3. 不创建重启 timer | 无 `systemd-run`/`at`/`cron` 调用 |
| 4. 不修改 fallback chain | 见 2.1 — `pi_pool.DEFAULT_FALLBACK_CHAIN` 完全未触碰; yaml 中 `fallback_chain[]` 段 3 槽位不变 |
| 5. 不自动重启宿主 | 无 `systemctl restart` 调用, `make` 也无 restart target |

---

## 五、回滚方案

```bash
# 1. 撤回本次全部变更 (保留 .gitignore 已知 dirty)
cd /home/via54lab/桌面/developments/via54algo
git restore .env.example Makefile algorithm/cli/__main__.py config/llm_providers.yaml docs/llm/llm-configuration.md
git clean -fd algorithm/cli/dual_platform.py algorithm/inference/zhipu_chat.py \
              algorithm/inference/zhipu_file_parser.py algorithm/inference/minimax_mcp_client.py \
              algorithm/inference/dual_platform_skill_loader.py docs/llm/dual-platform/ \
              tests/dual_platform/
```

回滚后, 双平台集成将被移除, 系统恢复成"主链 minimax-cn → sensenova → deepseek" 的初始状态.

---

## 六、后续工作 (建议)

| # | 项目 | 优先级 |
|---|------|--------|
| 1 | 评估 algorithm_router.py 的 provider_resolution 扩展点, 把 `zhipu`/`minimax-global` 真正接入 hot path | P2 |
| 2 | 加 `algorithm/inference/zhipu_batch.py` + `zhipu_web_search.py` + `zhipu_knowledge.py` 适配器 (12 章剩下的能力) | P2 |
| 3 | 把 `minimax_mcp_client.call_tool` 改成走 `MCP_PYTHON_SUBPROCESS_TIMEOUT` + retry | P3 |
| 4 | 加 raw_html 增量 diff 到 hermes skill (避免 32MB 拖慢 git) | P3 |
| 5 | 加 pre-commit hook 验证 `make dual-platform-test` 通过 | P2 |

---

## 七、产物清单

| 路径 | 大小 | 类型 |
|---|---|---|
| `config/llm_providers.yaml` | +73 行 | modified |
| `.env.example` | +6 行 | modified |
| `Makefile` | +33 行 | modified |
| `algorithm/cli/__main__.py` | +9 行 | modified |
| `algorithm/cli/dual_platform.py` | 255 行 | **new** |
| `algorithm/inference/zhipu_chat.py` | 170 行 | **new** |
| `algorithm/inference/zhipu_file_parser.py` | 232 行 | **new** |
| `algorithm/inference/minimax_mcp_client.py` | 199 行 | **new** |
| `algorithm/inference/dual_platform_skill_loader.py` | 131 行 | **new** |
| `docs/llm/llm-configuration.md` | +73 行 (新增第 12 章) | modified |
| `docs/llm/dual-platform/README.md` | 5 KB | **new** |
| `docs/llm/dual-platform/INDEX.md` | 3 KB | **new** |
| `docs/llm/dual-platform/INTEGRATED_REFERENCE.md` | 12 KB | **new** (copied from hermes) |
| `docs/llm/dual-platform/HERMES_DEPLOYMENT_REPORT.md` | 3 KB | **new** (copied from hermes) |
| `docs/llm/dual-platform/INTEGRATION_REPORT.md` | (本文件) | **new** |
| `docs/llm/dual-platform/raw_txt/*.txt` | 18 文件, 220 KB | **new** |
| `docs/llm/dual-platform/raw_html/*.html` | 18 文件, 32 MB | **new** |
| `tests/dual_platform/run_smoke.py` | 201 行 | **new** |
| `tests/dual_platform/test_smoke.py` | 138 行 | **new** |

---

**集成完毕** · 31/31 green · **未触碰任何宿主服务**
