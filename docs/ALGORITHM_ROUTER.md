# Algorithm Router · 算法路由器

> Inspired by smista's `RouteSource` and AtlasOmnia/`hermes-tool-router`.
> Detailed invariants are duplicated in `algorithm/README.md`.
> 灵感来自 smista 的 `RouteSource` 与 AtlasOmnia/`hermes-tool-router`。完整不变量在 `algorithm/README.md` 也有复述。

---

## EN — Four-layer precedence

```
Layer 1  Override      user explicit rule       "use Claude for security review"
Layer 2  ML            Qwen3-Embedding + LogReg  trained on real user feedback
Layer 2b Demoted Rule  regex/keyword             only when ML is uncertain
Layer 3  Default       hermes fallback (fresh Pi RPC)
```

### Decision walk-through

1. **Override** — if `intent.user_override` is set, use it. Always wins.
2. **ML** — `learnable_router.predict(intent)` returns `(pipeline, confidence)`.
   - If `confidence ≥ CONFIDENCE_THRESHOLD` (default 0.55) **and** model is warm (≥ N feedback samples), use it.
   - Else fall through to Layer 2b.
3. **Demoted Rule** — regex/keyword scan, **most-specific match wins**.
   - Specificity heuristic: number of distinct token classes matched.
4. **Default** — `hermes_fallback.fallback_to_pi()` with the previous turn's `context` attached so the Pi worker doesn't start cold.

### Feedback loop

```
real_query ──→ predict ──→ pipeline runs ──→ user rates ──→ feedback_store
    ▲                                                       │
    └────────────── online partial_fit ◀────────────────────┘
                              │
                              └── every N samples: offline MLP retrain (daemon)
```

### Important knobs (env)

| env | default | meaning |
|---|---|---|
| `LEARNABLE_ROUTER` | `on` | `off` collapses back to Layer 1 + Layer 3 |
| `ROUTER_FEEDBACK` | `on` | `off` disables writes to `feedback_store` |
| `CONFIDENCE_THRESHOLD` | `0.55` | below this → Layer 2b / Layer 3 |
| `PI_FALLBACK_TIMEOUT_SEC` | `900` | 15min default; long ops exceed 5min ceiling |
| `CTXMEM_TOP_K` | `6` | how many context turns to inject at Layer 3 |
| `CTXMEM_DECAY_HALF_LIFE_DAYS` | `7` | recency half-life for QMD ranking |

---

## CN — 四层优先级

```
Layer 1  Override      用户显式规则         "用 Claude 做安全审查"
Layer 2  ML            Qwen3-Embedding + LogReg  基于真实反馈训练
Layer 2b 降级规则      regex/keyword         仅在 ML 不确定时
Layer 3  Default       hermes fallback (新 Pi RPC worker)
```

### 决策流程

1. **Override** — 若 `intent.user_override` 已设置，永远用它。
2. **ML** — `learnable_router.predict(intent)` 返回 `(pipeline, confidence)`。
   - 若 `confidence ≥ CONFIDENCE_THRESHOLD`（默认 0.55）**且** 模型已 warm（≥ N 条反馈），用它。
   - 否则落到 Layer 2b。
3. **降级规则** — regex/keyword 扫描，**最具体的命中获胜**。
   - 特异性启发式：匹配到的 token 类数。
4. **Default** — `hermes_fallback.fallback_to_pi()`，并附带上一个 turn 的 `context`，避免 Pi 冷启动。

### 反馈回路

```
real_query ──→ predict ──→ pipeline 跑 ──→ 用户评分 ──→ feedback_store
    ▲                                                       │
    └────────────── 实时在线 partial_fit ◀──────────────────┘
                              │
                              └── 每 N 条: 离线 MLP 重训 (daemon)
```

### 关键环境变量

| env | 默认 | 含义 |
|---|---|---|
| `LEARNABLE_ROUTER` | `on` | `off` 退回 Layer 1 + Layer 3 |
| `ROUTER_FEEDBACK` | `on` | `off` 不写 `feedback_store` |
| `CONFIDENCE_THRESHOLD` | `0.55` | 低于此值 → Layer 2b / Layer 3 |
| `PI_FALLBACK_TIMEOUT_SEC` | `900` | 15min 默认；长任务超过 5min 上限 |
| `CTXMEM_TOP_K` | `6` | Layer 3 注入的上下文回合数 |
| `CTXMEM_DECAY_HALF_LIFE_DAYS` | `7` | QMD 排序的半衰期 |
