# 双平台 AI 工具链集成 — 部署报告

> **时间**: 2026-08-11 04:48 UTC
> **执行人**: algorithm-telegram-bot worker
> **模式**: 全量部署 + 集成（17 docs MiniMax+Zhipu → 永久存储）

## 部署概览

| 维度 | 数据 |
|---|---|
| 抓取文档 | 18 篇（MiniMax 6 + Zhipu 12） |
| 原始 HTML | 32 MB（18 文件） |
| 提取正文 | ~220 KB（18 文件） |
| 集成手册 | 12 KB（INTEGRATED_REFERENCE.md） |
| 索引 | 2.3 KB（INDEX.md，自动生成） |
| 部署位置 | `/root/.hermes/research/dual-platform-integration/` |
| 技能位置 | `/root/.hermes/skills/dual-platform-docs-fetcher/` |
| Kanban 任务 | `dual-platform-integration-deploy-20260811` (done) |

## 部署目录

```
/root/.hermes/research/dual-platform-integration/
├── INTEGRATED_REFERENCE.md       # 12 章节集成手册
├── INDEX.md                      # 自动生成的索引（平台分组）
├── DEPLOYMENT_REPORT.md          # 本文件
├── raw_txt/                      # 18 个纯文本正文 (~220 KB)
└── raw_html/                     # 18 个原始 HTML (~32 MB)

/root/.hermes/skills/dual-platform-docs-fetcher/
├── SKILL.md                      # skill 描述
├── fetch_one.py                  # 增量抓取工具（curl+BS4）
└── integrate.py                  # 重新生成 INDEX 工具
```

## 集成动作清单

| # | 动作 | 状态 |
|---|---|---|
| 1 | 从 `/tmp/docs_fetch/` 迁移到 `/root/.hermes/research/dual-platform-integration/` | ✅ |
| 2 | 拆分为 raw_txt + raw_html + INTEGRATED_REFERENCE.md | ✅ |
| 3 | 创建 `dual-platform-docs-fetcher` skill (SKILL.md + fetch_one.py + integrate.py) | ✅ |
| 4 | 修复 fetch_one.py 文件命名（点号→下划线，与 integrate.py 兼容） | ✅ |
| 5 | 烟测：fetch_one.py 重新抓 1 个 URL → diff 与 baseline 完全一致 | ✅ |
| 6 | 运行 integrate.py 生成 INDEX.md | ✅ |
| 7 | Kanban 注册 `algo-research` 任务 `dual-platform-integration-deploy-20260811` | ✅ |
| 8 | 清理 `/tmp/docs_fetch/` 临时文件 | ✅ |

## skill 集成

`dual-platform-docs-fetcher` skill 提供三个命令：

```bash
# 增量抓取单个 URL
python3 fetch_one.py --url "https://..."

# 批量抓取
python3 fetch_one.py --url-list urls.txt --out-dir /path/

# 重新生成索引（按平台分组）
python3 integrate.py --txt-dir /path/raw_txt --out /path/INDEX.md
```

## 文档能力对照（核心摘要）

| 能力 | 唯一提供方 |
|---|---|
| 视频生成 (Hailuo) | MiniMax |
| 音乐生成 | MiniMax |
| 声音克隆/设计 | MiniMax |
| Web Search MCP | MiniMax + Zhipu |
| 知识库 + 上下文增强 | Zhipu |
| Batch API (-50%) | Zhipu |
| GLM in Excel | Zhipu |
| OCR 手写 | Zhipu |
| File Parser 三档 | Zhipu |
| Mini-Agent | MiniMax |
| mmx-cli | MiniMax |

## 维护说明

- **增量更新**: 用 `fetch_one.py` 抓新 URL → `raw_txt/` 自动并入
- **索引刷新**: 用 `integrate.py` 重新生成 `INDEX.md`
- **集成手册更新**: 当前 `INTEGRATED_REFERENCE.md` 是手工编排，集成变更时需手动同步
- **不重启宿主服务**: 文档只读引用，无服务状态变更

## 约束遵守

- ✅ 无 `systemctl stop/restart` 操作
- ✅ 无 `kill` 宿主进程
- ✅ 无 `pkill -f telegram_adapter`
- ✅ 无 `systemd-run timer`
- ✅ 仅文件系统读写 + SQLite INSERT（kanban）