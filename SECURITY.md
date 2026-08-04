# Security Policy · 安全策略

> Bilingual. / 中英对照。

---

## EN

### Supported Versions / 支持的版本

| version / 版本 | supported / 是否支持 |
|---|---|
| `main` (post-2026-08-04) | ✅ actively maintained / 积极维护 |
| any pre-`main` archive | ❌ not supported / 不支持 |

### Reporting a Vulnerability / 报告漏洞

- Open a **private GitHub security advisory** at `github.com/via54/via54algo/security/advisories/new`.
- Or email `security@via54.example` (PGP key on request).
- Please **do not** open a public issue for security bugs.

We aim to acknowledge within 72 h and ship a patch within 14 d for severity ≥ Medium.

### Operational Security / 运维安全

- **Never** log `TELEGRAM_BOT_TOKEN`, OpenClaw tokens, or any LLM provider key. The watchdog asserts `logs/*.log` are free of these every `*/5` cron.
- **Never** disable the `memory.pressure` watcher (cgroup v2). The bot has been seen to survive 6h sustained 95% memory pressure; without the watcher, OOM-kill becomes silent.
- **Never** run the algorithm bot as a non-root user unless you have read-write access to `/root/.hermes` and the data dir. The current systemd unit assumes `root`.

---

## CN

### 支持的版本

| 版本 | 是否支持 |
|---|---|
| `main`（2026-08-04 之后） | ✅ 积极维护 |
| 任何 pre-`main` 归档 | ❌ 不支持 |

### 报告漏洞

- 在 `github.com/via54/via54algo/security/advisories/new` 开 **GitHub 私密安全公告**。
- 或发邮件到 `security@via54.example`（需要 PGP 公钥请来信）。
- **不要**为安全 bug 开公开 issue。

我们争取 72 小时内确认，Medium 级别以上 14 天内出补丁。

### 运维安全

- **永远不要**在日志里出现 `TELEGRAM_BOT_TOKEN`、OpenClaw token、任何 LLM provider key。watchdog 每 `*/5` cron 都会断言 `logs/*.log` 不含这些。
- **永远不要**关掉 `memory.pressure` watcher（cgroup v2）。bot 能扛 95% 内存压力 6h；关了之后 OOM-kill 会变静默。
- **绝不可**用非 root 用户跑算法 bot —— 除非你对 `/root/.hermes` 与数据目录有读写权限。当前 systemd unit 假设是 `root`。
