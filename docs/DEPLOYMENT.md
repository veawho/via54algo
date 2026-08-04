# Deployment · 部署

> **Three platforms × three deployment surfaces** / **三个平台 × 三种部署方式**
>
> | Platform / 平台 | Native service manager / 原生服务管理 | One-click installer / 一键安装 |
> |---|---|---|
> | **Linux**   | systemd              | `make install` / `bash install.sh` |
> | **macOS**   | launchd              | `make install` / `bash install_macos.sh` |
> | **Windows** | NSSM (Service Wrapper) | `make install` (Git Bash) / `pwsh install.ps1` |
> | **Any**     | Docker Compose        | `docker compose up -d` |

> **Path defaults / 路径默认:**
> - **Linux**: `/root/data`, `/root/logs`, `/root/.hermes` (host service scenarios); `~/via54algo/...` for non-root users
> - **macOS**: `~/Library/Application Support/via54algo/...`, `~/Library/Logs/via54algo`
> - **Windows**: `%LOCALAPPDATA%\via54algo\...`
>
> Override any of these with env vars: `VIA54_DATA_DIR`, `VIA54_LOGS_DIR`, `VIA54_HERMES_HOME`, etc.

---

## EN · English

### Quick matrix / 速查表

| What / 想干啥 | Linux | macOS | Windows |
|---|---|---|---|
| **One-click install** | `make install` | `make install` (needs Homebrew) | `make install` (Git Bash, as Admin) |
| **Start service** | `make up` | `make up` | `make up` |
| **Stop service** | `make down` | `make down` | `make down` |
| **Restart service** | `make restart` | `make restart` | `make restart` |
| **Status** | `make status` | `make status` | `make status` |
| **Tail logs** | `make logs` | `make logs` | `make logs` |
| **Run self-test** | `make test` | `make test` | `make test` |
| **Container-only** | `docker compose up -d` | `docker compose up -d` | `docker compose up -d` |

---

### Linux (systemd)

```bash
# clone
git clone https://github.com/via54/via54algo.git
cd via54algo

# one-shot install (requires sudo; creates venv + systemd unit + enables service)
make install

# fill in env (bot token etc.)
$EDITOR .env
sudo systemctl restart algorithm-telegram-bot.service

# tail logs
make logs
```

What `make install` does:
1. Creates Python venv at `/usr/local/lib/hermes-agent/venv` (or wherever `HERMES_VENV` points)
2. Copies `.env.example` → `.env` if missing
3. Installs `algorithm-telegram-bot.service` to `/etc/systemd/system/`
4. `systemctl daemon-reload && systemctl enable --now`
5. Runs `master_acceptance.py --quick` as final check

### macOS (launchd)

```bash
# prerequisite: install Homebrew (https://brew.sh)
# clone
git clone https://github.com/via54/via54algo.git
cd via54algo

# one-shot install (uses Homebrew for Python 3.11 + redis; no sudo needed)
make install

# fill in env
$EDITOR .env
make restart

# tail logs
tail -f ~/Library/Logs/via54algo/algo.log
```

What `make install` does on macOS:
1. `brew install python@3.11 redis` (if not present)
2. Creates venv at `~/.via54algo/venv`
3. Copies `.env.example` → `.env`
4. Substitutes placeholders in `deploy/launchd/*.plist` and copies to `~/Library/LaunchAgents/`
5. `launchctl load -w` for auto-start at login
6. Runs `master_acceptance.py --quick`

> 📖 Full details: [`deploy/launchd/README.md`](../deploy/launchd/README.md)

### Windows (NSSM)

```powershell
# prerequisites:
#   winget install Python.Python.3.11
#   winget install Memurai.MemuraiDeveloperEdition
# clone (Git Bash or PowerShell)
git clone https://github.com/via54/via54algo.git
cd via54algo

# one-shot install (run PowerShell as Administrator)
make install   # from Git Bash
# or directly:
pwsh -ExecutionPolicy Bypass -File .\install.ps1

# fill in env
notepad .env
make restart

# tail logs
Get-Content "$env:LOCALAPPDATA\via54algo\logs\algo.log" -Tail 50 -Wait
```

What `install.ps1` does on Windows:
1. Locates Python 3.10+ (prefers `py -3.11`)
2. Verifies Redis is reachable (Memurai / WSL / Docker)
3. Creates venv at `%LOCALAPPDATA%\via54algo\venv`
4. Downloads NSSM 2.24 to `%ProgramFiles%\nssm\` if missing
5. Calls `deploy/windows/install-service.ps1` which uses NSSM to register `via54algo` service
6. Starts service + runs self-test

> 📖 Full details: [`deploy/windows/README.md`](../deploy/windows/README.md)

### Any platform (Docker Compose)

```bash
# clone + .env (same on all three)
git clone https://github.com/via54/via54algo.git
cd via54algo
cp .env.example .env && $EDITOR .env

# start
docker compose up -d

# tail
docker compose logs -f algo

# stop
docker compose down
```

Inside the container, paths are always `/app/...` (Linux). For host-side Hermes config,
set `HERMES_HOME` in `.env` to your platform's Hermes directory:

```bash
# Linux (matches install.sh)
HERMES_HOME=/root/.hermes

# macOS
HERMES_HOME=$HOME/Library/Application Support/Hermes

# Windows (Git Bash)
HERMES_HOME=$USERPROFILE/AppData/Local/Hermes
```

### Bare `nohup` / foreground (dev only)

```bash
# Activate venv first
source ~/.via54algo/venv/bin/activate   # macOS / Linux non-root
# or
/usr/local/lib/hermes-agent/venv/bin/python ...   # Linux root

# Run foreground
python algorithm/routers/dispatcher.py

# Or background with nohup
nohup python algorithm/routers/dispatcher.py > logs/bot.log 2>&1 &
echo $! > /var/run/algorithm-bot.pid    # Linux/macOS
# On Windows: Start-Process python -ArgumentList "algorithm/routers/dispatcher.py" -RedirectStandardOutput logs/bot.log
```

### Verification / 自检

```bash
# canonical self-test (works on all platforms)
make test         # full master_acceptance (388+ assertions)
make test-quick   # ~25-assertion subset (~5 seconds)

# health snapshot (system_health_synthesizer.py — Linux/macOS)
python ops/health/system_health_synthesizer.py --json | jq
```

### Troubleshooting / 排错

| Symptom | Linux | macOS | Windows |
|---|---|---|---|
| `ImportError: No module named algorithm_router` | Service unit's `WorkingDirectory=/root` not set; install didn't symlink | `sys.path` bootstrap in `platform_paths.py` should handle it; check `VIA54_PROJECT_ROOT` | Same — check `VIA54_PROJECT_ROOT` env in NSSM config (`nssm get via54algo AppEnvironmentExtra`) |
| `redis.exceptions.ConnectionError` | `apt install redis-server && systemctl start redis` | `brew services start redis` | `winget install Memurai.MemuraiDeveloperEdition` (or WSL/Docker) |
| `Permission denied: '/root/data'` | Re-run as root or set `VIA54_DATA_DIR` | Should never happen; check `~/Library/...` is writable | Run PowerShell as Admin; or set `VIA54_DATA_DIR` |
| Bot starts but no Telegram messages | `TELEGRAM_BOT_TOKEN` empty in `.env` | Same | Same — re-edit `.env` and `make restart` |
| `fcntl` ImportError | Never (Linux has fcntl) | Never (macOS has fcntl) | `platform_paths.py` provides `msvcrt` shim — should be transparent |
| Logs nowhere to be found | `journalctl -u algorithm-telegram-bot` | `tail -f ~/Library/Logs/via54algo/*.log` | `Get-Content "$env:LOCALAPPDATA\via54algo\logs\*.log" -Tail 50 -Wait` |

---

## 中文 · ZH

### 速查表

| 想干啥 | Linux | macOS | Windows |
|---|---|---|---|
| **一键装** | `make install` | `make install` (要 Homebrew) | `make install` (Git Bash, 管理员) |
| **启动服务** | `make up` | `make up` | `make up` |
| **停止服务** | `make down` | `make down` | `make down` |
| **重启服务** | `make restart` | `make restart` | `make restart` |
| **看状态** | `make status` | `make status` | `make status` |
| **跟日志** | `make logs` | `make logs` | `make logs` |
| **跑自检** | `make test` | `make test` | `make test` |
| **纯容器** | `docker compose up -d` | `docker compose up -d` | `docker compose up -d` |

---

### Linux (systemd)

```bash
# 克隆
git clone https://github.com/via54/via54algo.git
cd via54algo

# 一键装 (需要 sudo; 建 venv + systemd unit + 启用服务)
make install

# 填 env (bot token 等)
$EDITOR .env
sudo systemctl restart algorithm-telegram-bot.service

# 跟日志
make logs
```

`make install` 做的事:
1. 在 `/usr/local/lib/hermes-agent/venv` 建 venv
2. `.env.example` → `.env` (没有就拷)
3. `algorithm-telegram-bot.service` 装到 `/etc/systemd/system/`
4. `systemctl daemon-reload && systemctl enable --now`
5. 跑 `master_acceptance.py --quick` 终检

### macOS (launchd)

```bash
# 前置: 装 Homebrew (https://brew.sh)
git clone https://github.com/via54/via54algo.git
cd via54algo

# 一键装 (用 Homebrew 装 Python 3.11 + redis; 不要 sudo)
make install

# 填 env
$EDITOR .env
make restart

# 跟日志
tail -f ~/Library/Logs/via54algo/algo.log
```

macOS 上 `make install` 做的事:
1. `brew install python@3.11 redis` (没装的话)
2. 在 `~/.via54algo/venv` 建 venv
3. 拷 `.env.example` → `.env`
4. 替换 `deploy/launchd/*.plist` 占位符, 拷到 `~/Library/LaunchAgents/`
5. `launchctl load -w` 登录时自启
6. 跑 `master_acceptance.py --quick`

> 📖 详见: [`deploy/launchd/README.md`](../deploy/launchd/README.md)

### Windows (NSSM)

```powershell
# 前置:
#   winget install Python.Python.3.11
#   winget install Memurai.MemuraiDeveloperEdition
git clone https://github.com/via54/via54algo.git
cd via54algo

# 一键装 (管理员 PowerShell)
make install   # 从 Git Bash
# 或直接:
pwsh -ExecutionPolicy Bypass -File .\install.ps1

# 填 env
notepad .env
make restart

# 跟日志
Get-Content "$env:LOCALAPPDATA\via54algo\logs\algo.log" -Tail 50 -Wait
```

Windows 上 `install.ps1` 做的事:
1. 找 Python 3.10+ (优先 `py -3.11`)
2. 验证 Redis 可达 (Memurai / WSL / Docker)
3. 在 `%LOCALAPPDATA%\via54algo\venv` 建 venv
4. 下载 NSSM 2.24 到 `%ProgramFiles%\nssm\` (没装的话)
5. 调 `deploy/windows/install-service.ps1` 用 NSSM 注册 `via54algo` 服务
6. 启服务 + 跑自检

> 📖 详见: [`deploy/windows/README.md`](../deploy/windows/README.md)

### 任意平台 (Docker Compose)

```bash
# clone + .env (三平台一样)
git clone https://github.com/via54/via54algo.git
cd via54algo
cp .env.example .env && $EDITOR .env

# 启动
docker compose up -d

# 跟日志
docker compose logs -f algo

# 停
docker compose down
```

容器内路径永远是 `/app/...` (Linux)。要接主机 Hermes 配置, 在 `.env` 设 `HERMES_HOME`:

```bash
# Linux (跟 install.sh 对齐)
HERMES_HOME=/root/.hermes

# macOS
HERMES_HOME=$HOME/Library/Application Support/Hermes

# Windows (Git Bash)
HERMES_HOME=$USERPROFILE/AppData/Local/Hermes
```

### 裸 nohup / 前台跑 (仅开发)

```bash
# 先激活 venv
source ~/.via54algo/venv/bin/activate   # macOS / Linux 非 root
# 或
/usr/local/lib/hermes-agent/venv/bin/python ...   # Linux root

# 前台跑
python algorithm/routers/dispatcher.py

# 后台跑
nohup python algorithm/routers/dispatcher.py > logs/bot.log 2>&1 &
echo $! > /var/run/algorithm-bot.pid    # Linux/macOS
# Windows: Start-Process python -ArgumentList "algorithm/routers/dispatcher.py" -RedirectStandardOutput logs/bot.log
```

### 自检

```bash
# 标准自检 (三平台通用)
make test         # 完整 master_acceptance (388+ 断言)
make test-quick   # ~25 断言子集 (~5 秒)

# 健康快照 (Linux/macOS)
python ops/health/system_health_synthesizer.py --json | jq
```

### 排错

| 现象 | Linux | macOS | Windows |
|---|---|---|---|
| `ImportError: No module named algorithm_router` | systemd unit 的 `WorkingDirectory=/root` 没设; install 没 symlink | `platform_paths.py` 的 `sys.path` bootstrap 应兜住; 检查 `VIA54_PROJECT_ROOT` | 同上 — NSSM 配里的 `VIA54_PROJECT_ROOT` (`nssm get via54algo AppEnvironmentExtra`) |
| `redis.exceptions.ConnectionError` | `apt install redis-server && systemctl start redis` | `brew services start redis` | `winget install Memurai.MemuraiDeveloperEdition` (或 WSL/Docker) |
| `Permission denied: '/root/data'` | 重跑用 root 或设 `VIA54_DATA_DIR` | 不该发生; 检查 `~/Library/...` 可写 | 用管理员跑 PowerShell; 或设 `VIA54_DATA_DIR` |
| Bot 起来了但 Telegram 不收消息 | `.env` 里 `TELEGRAM_BOT_TOKEN` 空 | 同 | 同 — 重编辑 `.env` 然后 `make restart` |
| `fcntl` ImportError | 永不 (Linux 有 fcntl) | 永不 (macOS 有 fcntl) | `platform_paths.py` 提供 `msvcrt` shim — 应该透明 |
| 找不到日志 | `journalctl -u algorithm-telegram-bot` | `tail -f ~/Library/Logs/via54algo/*.log` | `Get-Content "$env:LOCALAPPDATA\via54algo\logs\*.log" -Tail 50 -Wait` |
