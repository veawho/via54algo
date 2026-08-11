# 📚 双平台 AI 工具链集成参考

> **来源**：
> - MiniMax 平台（`platform.minimaxi.com` × 6 篇）
> - 智谱 BigModel 平台（`docs.bigmodel.cn` × 12 篇）
>
> **生成时间**：2026-08-11 UTC
> **抓取路径**：`/tmp/docs_fetch/*.txt`（已提取纯文本）

---

## 一、平台速览

| 维度 | **MiniMax** | **Zhipu BigModel** |
|---|---|---|
| API Host（国内） | `https://api.minimaxi.com` | `https://open.bigmodel.cn/api/paas/v4` |
| API Host（海外） | `https://api.minimax.io` | （同左） |
| Python SDK | `minimax-mcp`（MCP）/`mmx-cli` | `zai-sdk` (新) / `zhipuai` (旧) |
| Java SDK | `minimax-mcp-js` | `ai.z.openapi:zai-sdk:0.3.5` |
| 核心模型 | MiniMax-M3、Hailuo-02/2.3、Speech 2.8、Music 3.0、Image 01 | GLM-5.2、GLM-4.7、CogView-3、Embedding-3-pro、GLM-rerank |
| 计费模式 | Token Plan 订阅 | 按 Token / 按页 / 按 GB-小时混合 |
| 默认传输 | stdio / SSE / REST | HTTPS REST |

---

## 二、能力矩阵

| 能力 | MiniMax | Zhipu BigModel |
|---|---|---|
| **文本对话** | `mmx text chat` | `client.chat.completions.create(model="glm-5.2", ...)` |
| **文生图** | `text_to_image` (image-01) | `cogview-3` / Image API |
| **图生视频** | `image_to_video` / `generate_video` | ❌（需走视频专项模型，未见文档） |
| **视频生成** | `generate_video`（Hailuo-02、T2V-01、I2V-01） | ❌（无公开 Video API） |
| **TTS 语音合成** | `text_to_audio`（speech-02-hd 等 8 个模型） | ❌（未在本批文档） |
| **声音克隆** | `voice_clone`（MP3/M4A/WAV，2000 字符演示） | ❌ |
| **音色设计** | `voice_design`（prompt + preview_text） | ❌ |
| **音乐生成** | `music_generation`（支持歌词+标签 [Intro][Verse]） | ❌ |
| **图像理解** | `understand_image`（MCP） | `glm-4v-plus` / `GLM-4.6V-flash` |
| **OCR** | ❌ | `zhipu-ocr`（20+ 语言，hand_write） |
| **文件解析** | ❌ | `file-parser`（Prime/Expert/Lite 三档） |
| **网络搜索** | `web_search`（MCP，Token Plan） | 3 档：API / Chat-in-Search / Search Agent |
| **批量调用** | ❌（无专属 Batch） | `Batch API`（**价格降 50%**，GLM-4-Flash 免费） |
| **Excel 集成** | ❌ | `GLM in Excel`（Microsoft 365 侧边栏插件） |
| **知识库** | ❌（本批无 KB 文档） | 全模态 KB（文本/图片/音视频，1GB 免费） |
| **上下文增强** | ❌ | ✅ 知识库内置（双索引 + RRF 融合） |
| **MCP Server** | ✅ 官方 Python + JS 版 | ✅ `zhipu-web-search-sse` SSE 端点 |
| **CLI** | ✅ `mmx-cli`（npm 全局） | ❌（SDK only） |
| **Agent 框架** | ✅ Mini-Agent（独立 GitHub 项目） | ❌ |

---

## 三、集成模式分类

### 3.1 MCP 协议集成（两平台都支持）

**MiniMax MCP**（`minimax-mcp` Python / `minimax-mcp-js` JS）：
```jsonc
// Claude Desktop / Cursor 配置
{
  "mcpServers": {
    "minimax": {
      "command": "uvx",           // Python 版
      // "command": "npx",        // JS 版用 npx -y minimax-mcp-js
      "args": ["minimax-mcp"],
      "env": {
        "MINIMAX_API_KEY": "<key>",
        "MINIMAX_MCP_BASE_PATH": "/path/to/output",
        "MINIMAX_API_HOST": "https://api.minimaxi.com"
      }
    }
  }
}
```
工具集：`text_to_audio` / `list_voices` / `voice_clone` / `voice_design` / `play_audio` / `music_generation` / `generate_video` / `image_to_video` / `query_video_generation` / `text_to_image`

**Zhipu Web-Search MCP**（仅 SSE 端点）：
```jsonc
{
  "mcpServers": {
    "zhipu-web-search-sse": {
      "url": "https://open.bigmodel.cn/api/mcp-broker/proxy/web-search/mcp?Authorization=<ZHIPU_API_KEY>"
    }
  }
}
```

### 3.2 CLI 集成（仅 MiniMax 有）

```bash
# 安装
npm install -g mmx-cli

# 登录（Key 自动识别 cn/global）
mmx auth login --api-key sk-xxxxx

# 多模态命令
mmx text chat --message "..."
mmx image "赛博朋克城市夜景，16:9"
mmx video generate --prompt "..."
mmx speech synthesize --text "..." --out voiceover.mp3
mmx music generate --prompt "..." --out song.mp3
mmx vision describe --image ./x.jpg
mmx search query --query "..."

# 运维
mmx quota                    # 用量
mmx config set --key region --value cn   # 国内
mmx config set --key region --value global  # 海外
```

### 3.3 SDK 集成（标准 REST）

**MiniMax**：直接 HTTP（无统一官方 Python SDK，重点是 MCP/CLI）

**Zhipu**：
```python
# 新 SDK
from zai import ZhipuAiClient
client = ZhipuAiClient(api_key="YOUR_KEY")
# 文件解析
client.file_parser.create(file=..., file_type="pdf", tool_type="lite")
# OCR
client.ocr.handwriting_ocr(file=..., tool_type="hand_write", probability=True)
# 批量
client.batches.create(input_file_id=..., endpoint="/v4/chat/completions")
# 搜索
client.web_search.web_search(search_engine="search_pro", search_query=..., count=15)
# 对话（含工具）
client.chat.completions.create(model="glm-4-air", messages=..., tools=[...])
```

### 3.4 Agent 框架（仅 MiniMax Mini-Agent）

```bash
uv tool install git+https://github.com/MiniMax-AI/Mini-Agent.git
# 配置 ~/.mini-agent/config/config.yaml
# model: MiniMax-M3
# api_base: https://api.minimaxi.com  (国内)
mini-agent --workspace /path/to/project
```
特性：执行循环 + 持久化记忆 + 自动上下文摘要 + 内置 15 Skills + MCP 兼容 + 详细日志 + ACP/Zed 集成。

---

## 四、知识库体系（Zhipu 重点）

| 维度 | 内容 |
|---|---|
| **版本** | 全模态版 / 文本版 / QA 版 |
| **导入** | 本地（≤100MB）/ URL / 飞书文档 / 问答对 |
| **支持格式** | PDF、Word、Excel、PPT、TXT、MD、图片(5MB)、视频(15min)、音频(30min) |
| **向量化模型** | Embedding-3-pro（推荐）/ Embedding-3 / Embedding-2 / Embedding-Multimodal（全模态） |
| **检索方式** | 向量 / 关键词（BM25）/ 混合（推荐，配比 0.8） |
| **增强功能** | 问题改写 / QA 干预 / Rerank / 多模态（图片+音频+视频） |
| **召回参数** | top_k=8、score 阈值=0.3 |

**上下文增强（Contextual Retrieval）** — 解决传统 RAG 三痛点：
1. 上下文缺失 → 语义漂移
2. 元信息丢失 → 检索失败
3. 单一检索 → 能力缺口

**三重保障**：
1. 双索引（Vector DB + ES BM25）
2. 加权 RRF 融合 + Rerank
3. 高效缓存（命中率 80%+，平均 85%）

**性能**：
- 缓存命中率 80%+
- 单文档处理 ~100s（200+ chunks 文档 ~300s）
- 召回率提升：学术论文 +23.25%、车书问答 +12%、保险条款 +17.83%
- 失败率下降：34.75% / 37.5% / 38.4%

---

## 五、文件解析（Zhipu Prime/Expert/Lite）

| 服务 | 格式 | 大小 | 输出 | 计费 |
|---|---|---|---|---|
| **Prime** | PDF/DOC/XLS/PPT/PNG/JPG + 16 种 | PDF ≤100M, XLS ≤10M, IMG ≤20M | 图片 + Markdown + JSON 版面 | **0.12 元/页**（按页） |
| **Expert** | PDF | ≤100M | 图片 + Markdown | 0.012 元/页（限时 6 折） |
| **Lite** | PDF/DOCX/.../MD | ≤50M | **纯文本**（无图片） | **当前免费** |

调用流程：`POST /v4/files/parser/create` → 拿到 `task_id` → `GET /v4/files/parser/result/{task_id}/{format_type}` 轮询。下载链接 24h 有效。

---

## 六、Batch API（Zhipu 独有，**便宜 50%**）

```
POST /v4/files          → 上传 .jsonl（max 50,000 reqs, 100MB）
POST /v4/batches        → 创建 Batch 任务
GET  /v4/batches/{id}   → 查询状态
POST /v4/batches/{id}/cancel → 取消
GET  /v4/files/content/{id}  → 下载 output/error 文件
```

**状态机**：`validating → in_progress → finalizing → completed` / `failed | expired | cancelled`

**典型用途**：文章分类 / 情感分析 / 信息提取（GLM-4 处理价格减半，GLM-4-Flash 免费）

---

## 七、Web Search 体系（Zhipu 三档）

| 服务 | 用途 | 输出 |
|---|---|---|
| **Web Search API** | 原始结构化结果（标题/URL/摘要/媒体/发布时间） | JSON |
| **Web Search in Chat** | Completions API + tools 集成 | LLM 回答 + 引用 |
| **Search Agent** | 多轮对话 + query 拆解 + 状态管理 | 综合报告 |

参数：`search_engine` (search_pro)、`count` (1-50)、`search_domain_filter`、`search_recency_filter`、`content_size` (low/medium/high)

---

## 八、Prompting 最佳实践（MiniMax 官方指南）

**通用原则**：
1. 指令明确具体（golden rule：拿给不熟背景的同事看，他困惑模型也困惑）
2. 补充约束的**意图**（"会被 TTS 朗读，所以请用纯文本"）
3. 用示例引导（few-shot，分类/抽取任务给 3-5 个差异化示例）
4. 使用模板（变量化 Prompt）
5. 匹配输出语言

**长上下文**：
- **任务放在素材之后**（最大提升点）
- 为素材建索引并用 `**name** —— date` 分隔
- 让模型先引用/概述再回答

**工具调用**：
- 定义工具契约（名称、用途、输入、返回、失败处理）
- 独立查询并行，依赖查询串行
- 避免过度调用（"工具能实质提升质量时才用"）
- 失败两次即停

**降低幻觉**：允许拒绝 + 来源引用 + 先约束再生成

**长任务**：分窗口推进、用 `tests.py` 跟踪、`init.sh` 启动服务器、压缩 vs 新开窗口

---

## 九、Excel 插件（Zhipu 独有）

`GLM in Excel` — Microsoft 365 侧边栏插件
- 核心模型：**GLM-5**
- 能力：数据解释 / 公式生成 / 图表可视化 / 错误检测与修复 / 跨 sheet 查询
- 优势：十万级单元格 + 跨表依赖 + 单元格级引用溯源
- 部署：下载 `manifest.prod.xml` → 放入 `%LOCALAPPDATA%\Microsoft\Office\16.0\Wef`（Mac: `~/Library/Containers/com.microsoft.Excel/Data/Documents/wef/`）→ 启用共享 → 添加信任目录 → 重启 Excel → 插入 → 我的加载项

---

## 十、定价汇总（Zhipu BigModel）

| 项 | 价格 |
|---|---|
| Embedding 向量化 | **0.5 元/百万 Tokens** |
| GLM-rerank-pro / GLM-rerank | 0.8 元/百万 Tokens |
| bge-reranker-large | **免费** |
| 上下文增强 (GLM-4.7-flash) | **免费** |
| 深度解析 | **0.12 元/页** |
| 图片理解 (GLM-4.6V-flash) | **免费** |
| OCR 手写 | **0.01 元/页** |
| Batch 调用 | **价格 -50%（GLM-4-Flash 免费）** |
| 知识库存储 | 0.04 元/GB/小时（1GB 永久免费） |

---

## 十一、应用场景决策树

```
你需要的场景
├── 文本对话/推理  → GLM-5.2 (Zhipu) 或 MiniMax-M3 (MiniMax)
├── 多模态生成
│   ├── 文生图 → cogview-3 / image-01
│   ├── 文生视频 → MiniMax 独有 (Hailuo-02/T2V-01)
│   ├── 文生音乐 → MiniMax 独有 (music_generation)
│   ├── 文生语音 → MiniMax 独有 (text_to_audio)
│   ├── 声音克隆 → MiniMax 独有 (voice_clone)
│   └── 图像理解 → GLM-4v-plus 或 understand_image (MCP)
├── 信息检索
│   ├── 实时网络 → web_search (两平台都有)
│   ├── 文档搜索 → Zhipu 知识库（4 种版本 + 上下文增强）
│   └── Excel 数据 → GLM in Excel 插件
├── 文档处理
│   ├── PDF/Word 解析 → file-parser (Prime/Expert/Lite)
│   ├── OCR 手写 → zhipu-ocr (20+ 语言)
│   └── 批量任务 → Batch API (Zhipu, -50% 价格)
├── 集成方式
│   ├── IDE/编辑器 → MCP (Claude Desktop/Cursor/OpenCode)
│   ├── 终端 → mmx-cli (MiniMax)
│   ├── 自动化 → Python/Java SDK
│   └── Agent → Mini-Agent (MiniMax)
└── 成本敏感 → Zhipu Batch + 知识库 + Lite 解析
```

---

## 十二、跨平台互补性总结

| 互补维度 | 推荐组合 |
|---|---|
| **文本对话** | Zhipu GLM-5.2（成本敏感）+ MiniMax-M3（质量优先） |
| **多模态生成** | MiniMax（视频/音乐/声音克隆无替代） |
| **企业知识库** | Zhipu（独有上下文增强 + 全模态） |
| **批处理** | Zhipu Batch（独家 50% 折扣） |
| **Excel 工作流** | Zhipu GLM in Excel（独家） |
| **Agent 框架** | MiniMax Mini-Agent（成熟度更高） |
| **MCP 工具** | 两平台都支持，MiniMax 工具集更丰富 |

---

**文档生成完毕** · 18 个原始文档已转纯文本存于 `/tmp/docs_fetch/*.txt`