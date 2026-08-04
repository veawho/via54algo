# Hermes Integration · Hermes 集成

> Hermes is the upstream LLM-agent vendor. We treat it as an **untrusted process** — `hermes_fallback.py` is the only authorised bridge.
> Hermes 是上游 LLM-agent vendor。本仓库把它当**不信任进程**对待；唯一授权桥接点是 `hermes_fallback.py`。

---

## EN

### What we call from Hermes
- None directly. The algorithm bot does NOT import the Hermes runtime; it just spawns Python subprocesses from `/usr/local/lib/hermes-agent/venv/bin/python`.
- The only consumer of the Hermes CLI is `hermes_fallback.fallback_to_pi()` — and even there we spin up a **fresh** Pi RPC worker, never the Hermes gateway.

### What Hermes calls back
- (Optional) Hermes skills live under `~/.hermes/skills/<name>/SKILL.md` and may be invoked by `~/.hermes/bin/...`. Those skills are user-data, not part of this repo.
- When `/root/.hermes/skills/algorithm-router/algorithm_router.py` existed, it shadowed the live `/root/algorithm_router.py` because `/root/.hermes/skills/algorithm-router/` was inserted into `sys.path` first. **Fixed in dispatcher.py** (Aug-3 commit) — the skills-path insert is gone.

### Configuration surface

| what | where |
|---|---|
| Hermes home | `HERMES_HOME=/root/.hermes` |
| Hermes venv (Python) | `/usr/local/lib/hermes-agent/venv/bin/python` |
| Hermes workspace | `/var/lib/hermes-agent/workspace/` (provider-dependent) |
| Hermes skills | `~/.hermes/skills/<name>/SKILL.md` |

### Hard rules

1. The algorithm bot **never** talks to Hermes's gateway directly. Only `hermes_fallback.fallback_to_pi()` is allowed.
2. The Telegram main loop is the OS main thread. **Never** wrap `telegram_adapter` in a thread; you'll hit `set_wakeup_fd only works in main thread`.
3. If `hermes_fallback` returns "Pi worker failed: timeout", the most common cause is **context bloat in `recent_turns`** — the QMD context engine ranks by recency, not by total length.

---

## CN

### 我们从 Hermes 调用什么
- 没有直接调用。算法 bot 不 import Hermes runtime；只是从 `/usr/local/lib/hermes-agent/venv/bin/python` 起 Python 子进程。
- 唯一消费 Hermes CLI 的是 `hermes_fallback.fallback_to_pi()` — 而且即便如此，我们也是 spawn 一个**全新的** Pi RPC worker，不是 Hermes gateway。

### Hermes 回调用什么
- （可选）Hermes skills 在 `~/.hermes/skills/<name>/SKILL.md` 下，可能由 `~/.hermes/bin/...` 调用。这些 skills 是用户数据，不是本仓库内容。
- 当 `/root/.hermes/skills/algorithm-router/algorithm_router.py` 存在时，它曾因 `/root/.hermes/skills/algorithm-router/` 被插到 `sys.path` 头部而**遮蔽**了真实的 `/root/algorithm_router.py`。**已在 dispatcher.py 修复**（Aug-3 提交）— skills-path insert 已删。

### 配置面

| 含义 | 位置 |
|---|---|
| Hermes home | `HERMES_HOME=/root/.hermes` |
| Hermes venv（Python） | `/usr/local/lib/hermes-agent/venv/bin/python` |
| Hermes workspace | `/var/lib/hermes-agent/workspace/`（依赖 provider） |
| Hermes skills | `~/.hermes/skills/<name>/SKILL.md` |

### 硬规则

1. 算法 bot **绝不**直接连 Hermes gateway。**唯一**允许的出口是 `hermes_fallback.fallback_to_pi()`。
2. Telegram 主循环必须是 OS 主线程。**绝不可**包到 thread 里 — 会撞 `set_wakeup_fd only works in main thread`。
3. 若 `hermes_fallback` 返回 "Pi worker failed: timeout"，最常见原因是 **`recent_turns` 上下文膨胀** — QMD 上下文引擎按"新鲜度"排，不是按"总长"。
