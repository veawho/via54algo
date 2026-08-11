# 18 文档索引 · Dual-Platform Docs Index

> **生成方式**：自动扫描 `raw_txt/`
> **文件命名**：`{host}_{原URL path}.txt`，下划线替代点/斜杠

---

## A · MiniMax (platform.minimaxi.com) · 6 篇

| # | 文档 | 字数 | 类别 |
|---|------|------|------|
| 1 | [`mcp-guide`](./raw_txt/platform_minimaxi_com_docs_guides_mcp-guide.txt) | 20 KB | MCP 集成 |
| 2 | [`token-plan-mcp-guide`（guides）](./raw_txt/platform_minimaxi_com_docs_guides_token-plan-mcp-guide.txt) | 3 KB | MCP (Token Plan) |
| 3 | [`mcp-guide`（token-plan）](./raw_txt/platform_minimaxi_com_docs_token-plan_mcp-guide.txt) | 3 KB | MCP (Token Plan) |
| 4 | [`mini-agent`](./raw_txt/platform_minimaxi_com_docs_token-plan_mini-agent.txt) | 5 KB | Agent 框架 |
| 5 | [`minimax-cli`](./raw_txt/platform_minimaxi_com_docs_token-plan_minimax-cli.txt) | 6 KB | CLI |
| 6 | [`prompting-best-practices`](./raw_txt/platform_minimaxi_com_docs_token-plan_prompting-best-practices.txt) | 14 KB | Prompt 技巧 |

---

## B · Zhipu BigModel (docs.bigmodel.cn) · 12 篇

### B.1 平台总览 (2)
| # | 文档 | 字数 |
|---|------|------|
| 1 | [`api-introduction`](./raw_txt/docs_bigmodel_cn_cn_api_introduction.txt) | 4 KB |
| 2 | [`best-practice/academic-data`](./raw_txt/docs_bigmodel_cn_cn_best-practice_case_academic-data.txt) | 14 KB |

### B.2 工具 (8)
| # | 工具 | 文档 | 字数 |
|---|------|------|------|
| 3 | 批处理 | [`batch`](./raw_txt/docs_bigmodel_cn_cn_guide_tools_batch.txt) | 25 KB |
| 4 | 文件解析 | [`file-parser`](./raw_txt/docs_bigmodel_cn_cn_guide_tools_file-parser.txt) | 11 KB |
| 5 | Excel 插件 | [`glm-in-excel`](./raw_txt/docs_bigmodel_cn_cn_guide_tools_glm-in-excel.txt) | 7 KB |
| 6 | 网络搜索 | [`web-search`](./raw_txt/docs_bigmodel_cn_cn_guide_tools_web-search.txt) | 29 KB |
| 7 | OCR | [`zhipu-ocr`](./raw_txt/docs_bigmodel_cn_cn_guide_tools_zhipu-ocr.txt) | 7 KB |
| 8 | 知识库-上下文 | [`knowledge/contextual`](./raw_txt/docs_bigmodel_cn_cn_guide_tools_knowledge_contextual.txt) | 17 KB |
| 9 | 知识库-多模态 | [`knowledge/multimodal-retrieval`](./raw_txt/docs_bigmodel_cn_cn_guide_tools_knowledge_multimodal-retrieval.txt) | 9 KB |
| 10 | 知识库-QA | [`knowledge/q&a`](./raw_txt/docs_bigmodel_cn_cn_guide_tools_knowledge_qanda.txt) | 8 KB |

### B.3 知识库元数据 (2)
| # | 文档 | 字数 |
|---|------|------|
| 11 | [`knowledge/price`](./raw_txt/docs_bigmodel_cn_cn_guide_tools_knowledge_price.txt) | 2 KB |
| 12 | [`knowledge/retrieval`](./raw_txt/docs_bigmodel_cn_cn_guide_tools_knowledge_retrieval.txt) | 2 KB |

---

## 按能力快速定位

```
文本对话          → MiniMax: M3    | Zhipu: GLM-5.2 / GLM-4.7 (file 2)
文生图            → MiniMax: image-01 (MCP file 1) | Zhipu: cogview-3
文/图生视频        → MiniMax: M1/M6 (file 1)   | Zhipu: ❌
文生音乐/语音/克隆 → MiniMax: M1/M6           | Zhipu: ❌
文件解析          → Zhipu: file 4 (Prime/Expert/Lite)
OCR              → Zhipu: file 7 (20+ 语言)
网络搜索          → Zhipu: file 6 (3 档)
批处理           → Zhipu: file 3 (-50% 价格)
Excel 集成       → Zhipu: file 5
知识库            → Zhipu: file 8/9/10/11/12
Agent 框架       → MiniMax: file 4 (Mini-Agent)
CLI             → MiniMax: file 5 (mmx-cli)
Prompt 技巧      → MiniMax: file 6
```

---

## 抓取元数据

- **首抓**：2026-08-11T~12:48 UTC（hermes `/tmp/docs_fetch`）
- **迁移至本仓库**：2026-08-11T13:59 UTC
- **抓取脚本**：`/root/.hermes/skills/dual-platform-docs-fetcher/fetch_one.py` (SSOT)
- **增量重抓**：`fetch_one.py --url <URL>` → 与 baseline diff 后回填
