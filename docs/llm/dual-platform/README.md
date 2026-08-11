# 双平台 AI 工具链集成（MiniMax + Zhipu BigModel）

> **集成日期**：2026-08-11 UTC
> **集成批次**：18 篇原始文档（6 MiniMax + 12 Zhipu）
> **来源**：hermes `/root/.hermes/research/dual-platform-integration/` (HTML 抓取 + BeautifulSoup 提取)
> **本目录状态**：只读快照，作为 via54algo 的"嵌入式参考资料"

---

## 一、目录内容

```
docs/llm/dual-platform/
├── README.md                       ← 你在这里（模块说明）
├── INDEX.md                        ← 18 文档索引（按平台/能力分组）
├── INTEGRATED_REFERENCE.md         ★ 12 章节集成手册 (12 KB)
├── HERMES_DEPLOYMENT_REPORT.md     上次 hermes 侧部署的烟测报告
│
├── raw_txt/   (18 个 .txt 文件, 纯文本, ~220 KB)
│   ├── platform_minimaxi_com_docs_guides_mcp-guide.txt      (20 KB)
│   ├── platform_minimaxi_com_docs_token-plan_*.txt          (× 4)
│   ├── docs_bigmodel_cn_cn_api_introduction.txt              (4 KB)
│   ├── docs_bigmodel_cn_cn_guide_tools_*.txt                (× 10)
│   └── docs_bigmodel_cn_cn_best-practice_case_*.txt         (× 1)
│
└── raw_html/  (18 个 .html 文件, 浏览器渲染用, ~5 MB)
    └── (与 raw_txt/ 一一对应)
```

---

## 二、能力矩阵（速查）

| 能力 | MiniMax | Zhipu BigModel |
|---|---|---|
| 文本对话 | `MiniMax-M3` | `GLM-5.2` |
| 文生图 | `image-01` | `cogview-3` |
| 文/图生视频 | `Hailuo-02` / `T2V-01` / `I2V-01` | ❌ |
| 文生音乐 | `music_generation` | ❌ |
| 语音合成 | `text_to_audio` (speech-02-hd 等 8 个) | ❌ |
| 声音克隆 | `voice_clone` | ❌ |
| 图像理解 | `understand_image` (MCP) | `glm-4v-plus` |
| OCR | ❌ | `zhipu-ocr` (20+ 语言) |
| 文件解析 | ❌ | `file-parser` (Prime/Expert/Lite) |
| 网络搜索 | `web_search` (MCP) | 3 档: API / Chat / Agent |
| 批处理 | ❌ | `Batch API` (-50% 价格) |
| Excel 集成 | ❌ | `GLM in Excel` |
| 知识库 | ❌ | 全模态 KB (4 版本 + 上下文增强) |
| MCP 集成 | ✅ Python + JS 双实现 | ✅ 仅 SSE 端点 |
| CLI | ✅ `mmx-cli` | ❌ |
| Agent 框架 | ✅ `Mini-Agent` | ❌ |

完整集成细节见 **[`INTEGRATED_REFERENCE.md`](./INTEGRATED_REFERENCE.md)** (12 章, 8.8 KB)。

---

## 三、在 via54algo 中的接入点

### 3.1 配置 (`config/llm_providers.yaml`)

新增两个 provider：

```yaml
- name: zhipu                    # 智谱 BigModel (docs.bigmodel.cn 最新平台)
  type: openai_compat
  base_url: https://open.bigmodel.cn/api/paas/v4
  enabled: false                 # 提供 ZHIPU_API_KEY 即生效
  region: cn
  models:
    - glm-5.2                    # 最新主推
    - glm-4.7
    - glm-4-flash                # Batch 免费

- name: minimax-global           # MiniMax 海外 (api.minimax.io)
  type: anthropic_compat
  base_url: https://api.minimax.io/anthropic
  enabled: false
  region: global
  models:
    - MiniMax-M3-global
```

> ⚠️ **不修改**现有 fallback_chain（仍硬编码 `minimax-cn → sensenova → deepseek`）。
> 这两个新 provider 仅作为"可启用清单"，由用户自由启用/切换。

### 3.2 env (`.env.example`)

新增：

```bash
ZHIPU_API_KEY=
ZHIPU_BASE_URL=https://open.bigmodel.cn/api/paas/v4
MINIMAX_GLOBAL_API_KEY=
MINIMAX_GLOBAL_BASE_URL=https://api.minimax.io/anthropic
```

### 3.3 算法 (`algorithm/inference/`)

新增适配器（在 v0.2 阶段集成到 worker 池前先停在这里）：

```
algorithm/inference/
├── zhipu_chat.py           # zai-sdk / OpenAI-compat 通用对话
├── zhipu_file_parser.py    # PDF/Word/Excel → Markdown
├── zhipu_ocr.py            # 手写/印刷 OCR (20+ 语言)
├── zhipu_batch.py          # Batch API (价格 -50%)
├── zhipu_web_search.py     # Web Search 3 档
├── zhipu_knowledge.py      # 知识库 + 上下文增强
├── minimax_mcp_client.py   # MiniMax MCP Python 客户端
└── dual_platform_skill_loader.py  # 从 hermes skill 加载
```

> **2026-08-11 状态**：仅放 reference adapter + 烟测脚本，不接入 hot path（需要等 algorithm_router.py 的 provider_resolution 扩展点评估）。

### 3.4 CLI (`algorithm/cli/dual_platform.py`)

```bash
# 抓取（增量 / 全量）
via54algo dual-platform fetch [--url <one> ...] [--incremental]
# 集成（重新生成 INTEGRATED_REFERENCE.md）
via54algo dual-platform integrate
# 健康检查（zai-sdk probe）
via54algo dual-platform health
# 列出 platform docs
via54algo dual-platform list
```

### 3.5 Makefile 入口

```bash
make dual-platform-list
make dual-platform-fetch       # 全量抓取
make dual-platform-integrate   # 重新集成
make dual-platform-health      # 探活（zai-sdk + mmx-cli）
```

---

## 四、维护约定

1. **SSOT 在 hermes**：`/root/.hermes/skills/dual-platform-docs-fetcher/` 是真正可调用的抓取/集成脚本（fetch_one.py + integrate.py）。`dual_platform_skill_loader.py` 自动从那里 import。
2. **via54algo 这边只缓存产物**：raw_html/raw_txt 是快照，修改请同步回 hermes skill。
3. **新增文档**：双运行 `fetch_one.py <url>`（hermes）和 `make dual-platform-fetch URL=...`（via54algo），diff 一致后 commit。
4. **版本升级**：GLM-5.2 → GLM-5.3 等模型变动时，改 `config/llm_providers.yaml#zhipu.models[]` 并同步到 `INTEGRATED_REFERENCE.md`。

---

## 五、风险与已知限制

| 风险 | 缓解 |
|---|---|
| bigmodel.cn 文档站会随时间漂移 | raw_html/raw_txt 是抓取时的快照，rebaseline 用 `make dual-platform-fetch --incremental` |
| zai-sdk 版本升级会破坏 API | 适配器 (zhipu_*.py) 是 thin wrapper，SDK 改动后只需改一处 |
| MiniMax MCP 进程可能在隔离容器中无法启动 | `minimax_mcp_client.py` 提供子进程 wrapper，失败时回落到 anthropic REST |
| 用户误把 zhipu/minimax-global 加入主链 | 主链不可编辑（pi_pool 硬编码）；这两个是 `priority: 100`（不可达） |

---

## 六、集成报告

完整的本次集成变更清单（含 llm_providers.yaml diff、algorithm/*.py 新增、tests/dual_platform/ 等）：

**[`INTEGRATION_REPORT.md`](./INTEGRATION_REPORT.md)** (本次生成)

---

**维护者**：via54algo 算法组 · **回滚点**：git revert（所有改动都在 git tracked 路径下）
