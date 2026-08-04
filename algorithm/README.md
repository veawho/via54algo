# `algorithm/` — Core Algorithm Source

| EN | CN |
|---|---|
| Production Python source of the via54 algorithm-driven multi-channel bot. Pure deterministic Python; no LLM in the routing hot path. Designed for fail-open behaviour and zero-downtime deployment. | via54 算法驱动多通道 Bot 的 Python 源码。路由热路径纯确定性 Python，不调 LLM，failsafe 行为，零停机部署。 |

---

## 🧠 Architecture at a Glance / 架构一览

```
        ┌──── Telegram ────┐
User ──→│──── Discord ─────│──→ Channel Adapters
        └──── Feishu ──────┘            │
                                        ↓
                          ┌─────────────────────┐
                          │  Algorithm Router    │  ◀── Layer 1: override
                          │  (3-layer + ML L2)   │  ◀── Layer 2: ML classifier
                          └─────────┬───────────┘  ◀── Layer 2b: demoted rules
                                    │              ◀── Layer 3: hermes fallback
                                    ↓
                          ┌─────────────────────┐
                          │   Pi Worker Pool     │
                          │  (5 RPC pipelines)   │
                          └─────────┬───────────┘
                                    │
                                    ↓
                          ┌─────────────────────┐
                          │  Storage / Memory    │
                          │  Redis + LanceDB     │
                          │  ContextMemory (QMD) │
                          └─────────────────────┘
```

```
        ┌──── Telegram ────┐
用户 ──→│──── Discord ─────│──→ 通道适配器
        └──── 飞书 ────────┘            │
                                        ↓
                          ┌─────────────────────┐
                          │   算法路由器         │  ◀── Layer 1: 显式覆盖
                          │  (3 层 + 机器学习)   │  ◀── Layer 2: 学习式分类器
                          └─────────┬───────────┘  ◀── Layer 2b: 降级规则
                                    │              ◀── Layer 3: hermes fallback
                                    ↓
                          ┌─────────────────────┐
                          │   Pi Worker 池       │
                          │  (5 条 RPC pipeline) │
                          └─────────┬───────────┘
                                    │
                                    ↓
                          ┌─────────────────────┐
                          │   存储 / 记忆        │
                          │  Redis 热缓存 + LanceDB│
                          │  ContextMemory (QMD) │
                          └─────────────────────┘
```

---

## 📂 Layout / 目录布局

```
algorithm/
├── README.md                       ← you are here
├── routers/                        ← deterministic routing layer
│   ├── algorithm_router.py         ← 3-layer + ML Layer 2 (smista-inspired)
│   ├── learnable_router.py         ← ML classifier (Qwen3-Embedding + LogReg)
│   └── dispatcher.py               ← multi-channel main loop (Telegram main + Feishu/Discord subprocess)
├── channels/                       ← inbound adapters
│   ├── telegram_adapter.py         ← python-telegram-bot, "🔍 ..." status + live edit
│   ├── discord_adapter.py
│   ├── feishu_adapter.py
│   ├── channel_adapter.py          ← abstract base
│   └── channel_adapters_impl.py    ← factory
├── storage/                        ← persistence
│   ├── context_memory.py           ← ★ context memory engine (采集/抽取/存储/检索/注入/压缩)
│   ├── feedback_store.py           ← user feedback → online partial_fit
│   ├── checkpoint_store.py         ← pipeline intermediate state
│   ├── lancedb_embedder_selector.py← embedder fallback chain
│   └── qmd_index.py                ← QMD retrieval index
├── workers/                        ← outbound
│   ├── pi_pool.py                  ← 5 RPC pipelines: code_review / bulk_lint / git_op / test_run / web_fetch
│   ├── pi_cache.py                 ← Redis cache layer
│   ├── hermes_fallback.py          ★ hermes_cli fallback (vendor bridge)
│   ├── llm_summarizer.py
│   ├── semantic_bridge.py          ← algorithm ↔ LLM boundary
│   └── provider_adapter.py
├── hooks/                          ← plugin pipeline
│   ├── plugin_hooks.py
│   └── plugin_hooks_integration.py
├── inference/                      ← model selection & image gen
│   ├── provider_health.py          ← SenseNova + minimax-cn routing
│   ├── sn_imagegen.py              ← SenseNova image generation adapter
│   └── algo_long_reply.py
└── utils/
    ├── metrics.py                  ← Prometheus counters / histograms
    ├── rootcause_analyzer.py
    ├── dashboard.py
    ├── tg_stream.py
    ├── pi_progress.sh
    └── agent_loop.py
```

---

## 🔑 Key invariants / 关键不变量

| EN | CN |
|---|---|
| 1. **Routing never calls LLM.** Pure deterministic Python; same input → same pipeline. | 1. **路由永不调 LLM。** 纯确定性 Python；同输入 → 同 pipeline。 |
| 2. **Fail-open.** Low ML confidence → Layer 3 (hermes) fallback, never silent miss. | 2. **Failsafe 行为。** ML 置信度低 → Layer 3 (hermes) 兜底，永不静默 miss-route。 |
| 3. **Override ≻ ML ≻ Rule ≻ Default.** Priority is strictly enforced. | 3. **Override ≻ ML ≻ Rule ≻ Default。** 优先级严格生效。 |
| 4. **Specificity tiebreak.** When two rules match, the more specific wins. | 4. **特异性平局规则。** 两条规则都命中时，更具体的赢。 |
| 5. **ML is opt-in.** `LEARNABLE_ROUTER=off` collapses back to Layer 1 + Layer 3. | 5. **ML 可选。** `LEARNABLE_ROUTER=off` 时退回 Layer 1 + Layer 3。 |
| 6. **Feedback is opt-in.** `ROUTER_FEEDBACK=off` disables recording to `feedback_store`. | 6. **反馈可选。** `ROUTER_FEEDBACK=off` 时不写 `feedback_store`。 |
| 7. **Telegram main loop must be the OS main thread.** (python-telegram-bot installs SIGINT/SIGTERM handlers that only work from the main thread.) | 7. **Telegram 主循环必须是 OS 主线程**（python-telegram-bot 注册的信号处理仅主线程可用）。 |

---

## 🚀 Run locally / 本地运行

```bash
# 0. prepare venv (one-off)
make install        # or: bash install.sh

# 1. fill in env
cp .env.example .env
$EDITOR .env        # at minimum: TELEGRAM_BOT_TOKEN + TELEGRAM_ADMIN_CHAT_ID

# 2. foreground
/root/.hermes/../hermes-agent/venv/bin/python algorithm/routers/dispatcher.py
# or systemd (recommended in prod)
sudo systemctl start algorithm-telegram-bot.service
```
