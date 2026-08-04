# launchd / macOS Service Integration · 启动服务集成

> **Bilingual / 中英对照**

---

## EN · English

### What is this? / 这是什么

`launchd` is **macOS's equivalent of Linux's `systemd`**. These plists let you run
via54algo as a managed user service (LaunchAgent) that auto-starts at login,
auto-restarts on crash, and writes logs to `~/Library/Logs/via54algo/`.

| Linux (systemd) | macOS (launchd) |
|---|---|
| `/etc/systemd/system/algorithm-telegram-bot.service` | `~/Library/LaunchAgents/com.via54algo.algo.plist` |
| `sudo systemctl start ...` | `launchctl kickstart -k gui/$(id -u)/com.via54algo.algo` |
| `journalctl -u ... -f` | `tail -f ~/Library/Logs/via54algo/algo.log` |

### Files / 文件清单

| File | Purpose / 用途 |
|---|---|
| `com.via54algo.algo.plist` | Main dispatcher service. Restart on crash, throttled 10s. |
| `com.via54algo.watchdog.plist` | Sidecar watchdog. Runs every 5 min via `StartInterval`. |

### Install / 安装

The official installer does everything automatically:

```bash
./install_macos.sh   # one-shot install + load plists + start services
```

Manual install (if you want to wire it up yourself):

```bash
# 1. Replace placeholders
sed -e "s|__REPO_PATH__|$(pwd)|g" \
    -e "s|__VENV_PATH__|$HOME/.via54algo/venv|g" \
    -e "s|__HOME__|$HOME|g" \
    deploy/launchd/com.via54algo.algo.plist \
    > ~/Library/LaunchAgents/com.via54algo.algo.plist

# 2. Load
launchctl load -w ~/Library/LaunchAgents/com.via54algo.algo.plist

# 3. Verify
launchctl list | grep via54algo
```

### Day-to-day operations / 日常操作

```bash
# Start (after manual stop)
launchctl kickstart -k gui/$(id -u)/com.via54algo.algo

# Stop (graceful, sends SIGTERM)
launchctl kill SIGTERM gui/$(id -u)/com.via54algo.algo

# View logs
tail -f ~/Library/Logs/via54algo/algo.log
tail -f ~/Library/Logs/via54algo/algo.err.log

# Unload (won't auto-start until next launchctl load)
launchctl unload ~/Library/LaunchAgents/com.via54algo.algo.plist

# Reload after editing plist
launchctl unload ~/Library/LaunchAgents/com.via54algo.algo.plist
launchctl load -w ~/Library/LaunchAgents/com.via54algo.algo.plist
```

### Environment variables injected / 注入的环境变量

The plist sets these explicitly (overriding defaults from `platform_paths.py`):

- `VIA54_PROJECT_ROOT` — repo checkout path
- `VIA54_DATA_DIR` — `~/Library/Application Support/via54algo/data`
- `VIA54_LOGS_DIR` — `~/Library/Logs/via54algo`
- `VIA54_HERMES_HOME` — `~/Library/Application Support/Hermes`
- `REDIS_URL` — `redis://localhost:6379/0` (assumes `brew services start redis`)

### Limitations / 局限

- **No SUID** — launchd agents run as the user. If you need to bind to a
  privileged port (< 1024), you must use a `LaunchDaemon` (in
  `/Library/LaunchDaemons/`) instead, which requires sudo and a different
  install procedure. Not implemented in via54algo — out of scope.
- **No `journald` equivalent** — macOS logs are plain files. Use `Console.app`
  or `log stream --predicate 'subsystem == "com.via54algo"'` for richer
  filtering (not configured by default).

---

## ZH · 中文

### 这是什么?

`launchd` 是 **macOS 的 systemd 等价物**。这些 plist 把 via54algo 跑成托管的用户服务
(LaunchAgent): 登录时自启、崩溃时自动重启、日志写到 `~/Library/Logs/via54algo/`。

| Linux (systemd) | macOS (launchd) |
|---|---|
| `/etc/systemd/system/algorithm-telegram-bot.service` | `~/Library/LaunchAgents/com.via54algo.algo.plist` |
| `sudo systemctl start ...` | `launchctl kickstart -k gui/$(id -u)/com.via54algo.algo` |
| `journalctl -u ... -f` | `tail -f ~/Library/Logs/via54algo/algo.log` |

### 文件清单

| 文件 | 用途 |
|---|---|
| `com.via54algo.algo.plist` | 主 dispatcher 服务. 崩溃自动重启, 节流 10 秒. |
| `com.via54algo.watchdog.plist` | Sidecar watchdog. 用 `StartInterval` 每 5 分钟跑一次. |

### 安装

官方安装器全自动搞定:

```bash
./install_macos.sh   # 一键装 + 加载 plist + 启动服务
```

手动安装 (想自己接的):

```bash
# 1. 替换占位符
sed -e "s|__REPO_PATH__|$(pwd)|g" \
    -e "s|__VENV_PATH__|$HOME/.via54algo/venv|g" \
    -e "s|__HOME__|$HOME|g" \
    deploy/launchd/com.via54algo.algo.plist \
    > ~/Library/LaunchAgents/com.via54algo.algo.plist

# 2. 加载
launchctl load -w ~/Library/LaunchAgents/com.via54algo.algo.plist

# 3. 验证
launchctl list | grep via54algo
```

### 日常操作

```bash
# 启动 (手动 stop 后)
launchctl kickstart -k gui/$(id -u)/com.via54algo.algo

# 停止 (优雅, 发 SIGTERM)
launchctl kill SIGTERM gui/$(id -u)/com.via54algo.algo

# 看日志
tail -f ~/Library/Logs/via54algo/algo.log
tail -f ~/Library/Logs/via54algo/algo.err.log

# 卸载 (卸载后下次 launchctl load 才会启动)
launchctl unload ~/Library/LaunchAgents/com.via54algo.algo.plist

# 改 plist 后重载
launchctl unload ~/Library/LaunchAgents/com.via54algo.algo.plist
launchctl load -w ~/Library/LaunchAgents/com.via54algo.algo.plist
```

### 注入的环境变量

plist 显式设置这些 (覆盖 `platform_paths.py` 的默认值):

- `VIA54_PROJECT_ROOT` — 仓库路径
- `VIA54_DATA_DIR` — `~/Library/Application Support/via54algo/data`
- `VIA54_LOGS_DIR` — `~/Library/Logs/via54algo`
- `VIA54_HERMES_HOME` — `~/Library/Application Support/Hermes`
- `REDIS_URL` — `redis://localhost:6379/0` (假设已 `brew services start redis`)

### 局限

- **不能 SUID** — launchd agent 跑在当前用户下. 如果要绑 < 1024 端口, 必须用
  `/Library/LaunchDaemons/` (需要 sudo + 不同安装流程). via54algo 未实现 — 出 scope.
- **没有 journald 等价物** — macOS 日志是普通文件. 想过滤可
  `log stream --predicate 'subsystem == "com.via54algo"'` (默认不配).
