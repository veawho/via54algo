# Architecture · 架构

> Bilingual reference. / 中英双语参考。

---

## EN — Three-tier Hot Path

```
┌─ Hot path (in-process) ─────────────────────────────────────────┐
│                                                                  │
│   Telegram / Feishu / Discord                                    │
│         │                                                        │
│         ▼                                                        │
│   telegram_adapter.py + channel_adapters_impl                    │
│         │                                                        │
│         ▼                                                        │
│   dispatcher.py  → algorithm_router  → learnable_router          │
│                                              │                   │
│                                              ▼                   │
│                       hermes_fallback (Pi RPC worker)            │
│                                              │                   │
│                                              ▼                   │
│                       5 pipelines:                                │
│                       code_review / bulk_lint /                  │
│                       git_op / test_run / web_fetch              │
└──────────────────────────────────────────────────────────────────┘

┌─ Storage ───────────────────────────────────────────────────────┐
│   Redis 8.x          (hot pipeline cache + feedback store)       │
│   LanceDB            (embedder + QMD retrieval vectors)          │
│   feedback_store.py  (online partial_fit + offline MLP)          │
│   context_memory.py  (QMD memory engine)                         │
│   checkpoint_store.py (pipeline intermediates)                   │
└──────────────────────────────────────────────────────────────────┘

┌─ Vendored Outbound ─────────────────────────────────────────────┐
│   Hermes CLI fallback  → /usr/local/lib/hermes-agent/venv/bin    │
│   OpenClaw gateway     → 127.0.0.1:18789 (optional)             │
└──────────────────────────────────────────────────────────────────┘
```

### Why three layers?

1. **In-process routing.** Deterministic Python; same input → same pipeline. No LLM in the hot path; P99 < 50ms.
2. **Storage tier.** Hot data in Redis (sub-ms reads). Cold vectors in LanceDB. Feedback loops stay bounded.
3. **Vendor tier.** Hermes and OpenClaw are external. We treat them as untrusted; `hermes_fallback.py` is the only authorised bridge.

---

## CN — 三层热路径

```
┌─ 热路径 (in-process) ─────────────────────────────────────────┐
│                                                                  │
│   Telegram / 飞书 / Discord                                       │
│         │                                                        │
│         ▼                                                        │
│   telegram_adapter.py + channel_adapters_impl                    │
│         │                                                        │
│         ▼                                                        │
│   dispatcher.py  → algorithm_router  → learnable_router          │
│                                              │                   │
│                                              ▼                   │
│                       hermes_fallback (Pi RPC worker)            │
│                                              │                   │
│                                              ▼                   │
│                       5 条 pipeline:                              │
│                       code_review / bulk_lint /                  │
│                       git_op / test_run / web_fetch              │
└──────────────────────────────────────────────────────────────────┘

┌─ 存储层 ─────────────────────────────────────────────────────────┐
│   Redis 8.x          (pipeline 热缓存 + feedback store)           │
│   LanceDB            (embedder + QMD 检索向量)                    │
│   feedback_store.py  (online partial_fit + offline MLP)          │
│   context_memory.py  (QMD 记忆引擎)                               │
│   checkpoint_store.py (pipeline 中间产物)                          │
└──────────────────────────────────────────────────────────────────┘

┌─ 外部 vendor ─────────────────────────────────────────────────────┐
│   Hermes CLI fallback  → /usr/local/lib/hermes-agent/venv/bin      │
│   OpenClaw gateway     → 127.0.0.1:18789 (可选)                   │
└──────────────────────────────────────────────────────────────────┘
```

### 为什么分三层？

1. **进程内路由。** 纯确定性 Python；同输入 → 同 pipeline。热路径无 LLM，P99 < 50ms。
2. **存储层。** Redis 存热数据（亚毫秒读），LanceDB 存冷向量，反馈环有界。
3. **vendor 层。** Hermes 和 OpenClaw 是外部依赖。本仓库视其为不信任源；唯一授权桥接点是 `hermes_fallback.py`。
