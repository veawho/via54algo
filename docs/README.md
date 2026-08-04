# `docs/` — Long-form Documentation · 长篇文档

| EN | CN |
|---|---|
| Long-form bilingual docs. Each file is readable in either language; sections are duplicated rather than translated. | 长篇中英对照文档。每个文件都用其中一种语言可独立读；章节是双份而非互译。 |

---

## Index · 索引

| file / 文件 | topic / 主题 |
|---|---|
| [ARCHITECTURE.md](./ARCHITECTURE.md) | three-tier hot path / 三层热路径 |
| [ALGORITHM_ROUTER.md](./ALGORITHM_ROUTER.md) | 4-layer routing + feedback loop / 4 层路由 + 反馈回路 |
| [HERMES_INTEGRATION.md](./HERMES_INTEGRATION.md) | vendor trust boundary / vendor 信任边界 |
| [OPENCLAW_INTEGRATION.md](./OPENCLAW_INTEGRATION.md) | optional sidecar / 可选 sidecar |
| [DEPLOYMENT.md](./DEPLOYMENT.md) | systemd / docker-compose / bare nohup / 三种部署面 |

---

## Reading order · 推荐阅读顺序

1. **[/ARCHITECTURE.md](./ARCHITECTURE.md)** — start here.
2. **[/ALGORITHM_ROUTER.md](./ALGORITHM_ROUTER.md)** — understand the routing decisions.
3. **[/HERMES_INTEGRATION.md](./HERMES_INTEGRATION.md)** — vendor trust boundary.
4. **[/OPENCLAW_INTEGRATION.md](./OPENCLAW_INTEGRATION.md)** — optional sidecar.
5. **[/DEPLOYMENT.md](./DEPLOYMENT.md)** — install / run.

---

## Style guide · 风格约定

| EN | CN |
|---|---|
| All docs use the same heading hierarchy: `#` for title, `##` for EN section, `## CN — ...` for the mirrored Chinese section. Code blocks are language-tagged (`bash`, `python`, `ini`, ...) so GitHub renders them correctly. | 所有文档用相同标题层级：`#` 标题，`##` 为 EN 段，`## CN — ...` 为镜像中文段。代码块带语言标签（`bash`、`python`、`ini` 等），GitHub 能正确渲染。 |
