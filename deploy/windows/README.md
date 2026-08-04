# Windows Service Integration · Windows 服务集成

> **Bilingual / 中英对照**

---

## EN · English

### What is this? / 这是什么

Windows has **no built-in equivalent to `systemd` or `launchd`**. The standard
idiom is to use **NSSM** (Non-Sucking Service Manager) — a tiny free utility
that wraps any executable as a Windows Service.

| Linux (systemd) | Windows (NSSM) |
|---|---|
| `/etc/systemd/system/algorithm-telegram-bot.service` | `HKLM\SYSTEM\...\Services\via54algo` |
| `sudo systemctl start ...` | `nssm start via54algo` / `Start-Service via54algo` |
| `sudo systemctl restart ...` | `nssm restart via54algo` / `Restart-Service via54algo` |
| `journalctl -u ... -f` | `Get-Content "$env:LOCALAPPDATA\via54algo\logs\algo.log" -Tail 50 -Wait` |

### Prerequisites / 前置条件

| Software | Min version | Install |
|---|---|---|
| **Python** | 3.10+ | `winget install Python.Python.3.11` |
| **Redis** | 7+ | `winget install Memurai.MemuraiDeveloperEdition` (recommended — Windows-native) |
| **NSSM** | 2.24 | Auto-downloaded by `install.ps1` to `%ProgramFiles%\nssm\` |
| **PowerShell** | 5.1+ | Ships with Windows 10/11 |

### Files / 文件清单

| File | Purpose |
|---|---|
| `install-service.ps1` | Creates / reconfigures the `via54algo` service. Called by `install.ps1`. |
| `uninstall-service.ps1` | Removes the service. Safe to run multiple times. |

### Install / 安装

The official installer does everything automatically (run as Administrator):

```powershell
PS> .\install.ps1
```

Manual install (advanced / CI scenarios):

```powershell
# 1. Install NSSM
winget install NSSM.NSSM
# (or download from https://nssm.cc/download)

# 2. Install Python + Redis as above

# 3. Place repo somewhere stable (avoid paths with spaces)
#    C:\via54algo\ is recommended

# 4. Run install-service.ps1 with explicit paths
PS> .\deploy\windows\install-service.ps1 `
       -RepoPath "C:\via54algo" `
       -VenvPath "$env:LOCALAPPDATA\via54algo\venv" `
       -PythonExe "$env:LOCALAPPDATA\via54algo\venv\Scripts\python.exe"
```

### Day-to-day operations / 日常操作

```powershell
# Status
Get-Service via54algo

# Start
Start-Service via54algo

# Stop
Stop-Service via54algo

# Restart
Restart-Service via54algo

# View logs
Get-Content "$env:LOCALAPPDATA\via54algo\logs\algo.log" -Tail 50 -Wait

# Uninstall
.\deploy\windows\uninstall-service.ps1
```

### NSSM-specific niceties / NSSM 的贴心细节

These are set by `install-service.ps1` and map to systemd behavior:

| NSSM setting | systemd equivalent | Why |
|---|---|---|
| `AppRestartDelay=10000` | `RestartSec=10s` | Throttle restarts |
| `AppExitTypes=Default` | `Restart=on-failure` | Restart on non-zero exit only |
| `AppStdout=...\algo.log` | `StandardOutput=journal` | Capture stdout to log file |
| `AppRotateFiles=1`, `AppRotateBytes=10485760` | `SystemMaxUse=` (journald) | Auto-rotate logs at 10 MB |
| `AppEnvironmentExtra=PATH=...;VIA54_PROJECT_ROOT=...` | `Environment=` lines | Set env vars |

### Known limitations / 已知局限

- **No `fcntl` on Windows** — `algorithm/storage/context_memory.py` uses
  `fcntl.flock` for SQLite write coordination. via54algo's `platform_paths.py`
  provides a `msvcrt`-based shim (`fcntl.flock(...)` works cross-platform).
  Other libraries that import `fcntl` directly may still fail.
- **Path separator differences** — every `Path(...)` call in via54algo uses
  forward slashes or `pathlib.Path`, which Python normalizes. ✓ Safe.
- **Line endings** — bash scripts (`install.sh`, `install_macos.sh`) ship
  with LF endings. Don't convert to CRLF — they break on macOS/Linux too.
- **No `setsid`/`pkill`** — `deploy/systemd/openclaw-gateway.sh` is Linux-only.
  Use Docker Desktop on Windows instead for OpenClaw.
- **Redis alternatives**:
  - ✅ **Memurai** (recommended, native Windows port)
  - ✅ **Docker Desktop** + `docker run -d --name via54algo-redis -p 6379:6379 redis:8-alpine`
  - ⚠️ **WSL2 + redis-server** (works, but adds latency)
  - ❌ Microsoft's deprecated `redis-windows` (no longer maintained)

---

## ZH · 中文

### 这是什么?

Windows **没有内建的 systemd 或 launchd 等价物**。标准做法是用 **NSSM**
(Non-Sucking Service Manager) —— 一个轻量免费工具, 把任何可执行文件包装成 Windows 服务。

| Linux (systemd) | Windows (NSSM) |
|---|---|
| `/etc/systemd/system/algorithm-telegram-bot.service` | `HKLM\SYSTEM\...\Services\via54algo` |
| `sudo systemctl start ...` | `nssm start via54algo` / `Start-Service via54algo` |
| `sudo systemctl restart ...` | `nssm restart via54algo` / `Restart-Service via54algo` |
| `journalctl -u ... -f` | `Get-Content "$env:LOCALAPPDATA\via54algo\logs\algo.log" -Tail 50 -Wait` |

### 前置条件

| 软件 | 最低版本 | 安装 |
|---|---|---|
| **Python** | 3.10+ | `winget install Python.Python.3.11` |
| **Redis** | 7+ | `winget install Memurai.MemuraiDeveloperEdition` (推荐 — Windows 原生) |
| **NSSM** | 2.24 | `install.ps1` 自动下载到 `%ProgramFiles%\nssm\` |
| **PowerShell** | 5.1+ | Windows 10/11 自带 |

### 文件清单

| 文件 | 用途 |
|---|---|
| `install-service.ps1` | 创建/重配 `via54algo` 服务. `install.ps1` 调用. |
| `uninstall-service.ps1` | 卸载服务. 多次跑安全. |

### 安装

官方安装器全自动搞定 (管理员 PowerShell):

```powershell
PS> .\install.ps1
```

手动安装 (高级 / CI 场景):

```powershell
# 1. 装 NSSM
winget install NSSM.NSSM
# (或从 https://nssm.cc/download 下载)

# 2. 装 Python + Redis (同上)

# 3. 把仓库放稳定位置 (避免路径含空格)
#    推荐 C:\via54algo\

# 4. 显式传参跑 install-service.ps1
PS> .\deploy\windows\install-service.ps1 `
       -RepoPath "C:\via54algo" `
       -VenvPath "$env:LOCALAPPDATA\via54algo\venv" `
       -PythonExe "$env:LOCALAPPDATA\via54algo\venv\Scripts\python.exe"
```

### 日常操作

```powershell
# 状态
Get-Service via54algo

# 启动
Start-Service via54algo

# 停止
Stop-Service via54algo

# 重启
Restart-Service via54algo

# 看日志
Get-Content "$env:LOCALAPPDATA\via54algo\logs\algo.log" -Tail 50 -Wait

# 卸载
.\deploy\windows\uninstall-service.ps1
```

### NSSM 的贴心细节

`install-service.ps1` 设置这些, 对应 systemd 行为:

| NSSM 设置 | systemd 等价 | 原因 |
|---|---|---|
| `AppRestartDelay=10000` | `RestartSec=10s` | 节流重启 |
| `AppExitTypes=Default` | `Restart=on-failure` | 只在非零退出时重启 |
| `AppStdout=...\algo.log` | `StandardOutput=journal` | stdout 进日志文件 |
| `AppRotateFiles=1`, `AppRotateBytes=10485760` | `SystemMaxUse=` (journald) | 10 MB 自动轮转 |
| `AppEnvironmentExtra=PATH=...;VIA54_PROJECT_ROOT=...` | `Environment=` 行 | 设环境变量 |

### 已知局限

- **Windows 没有 fcntl** — `algorithm/storage/context_memory.py` 用
  `fcntl.flock` 做 SQLite 写协调. via54algo 的 `platform_paths.py` 提供
  `msvcrt` shim (`fcntl.flock(...)` 跨平台可用). 但其他直接 `import fcntl`
  的库可能失败.
- **路径分隔符差异** — via54algo 所有 `Path(...)` 都用 `/` 或 `pathlib.Path`,
  Python 自动规范化. ✓ 安全.
- **行尾** — bash 脚本 (`install.sh`, `install_macos.sh`) 是 LF. 不要转 CRLF
  —— 那样 macOS/Linux 也坏.
- **没有 setsid/pkill** — `deploy/systemd/openclaw-gateway.sh` 仅 Linux.
  Windows 上 OpenClaw 改用 Docker Desktop.
- **Redis 替代方案**:
  - ✅ **Memurai** (推荐, Windows 原生 port)
  - ✅ **Docker Desktop** + `docker run -d --name via54algo-redis -p 6379:6379 redis:8-alpine`
  - ⚠️ **WSL2 + redis-server** (能跑, 但有延迟)
  - ❌ 微软已弃的 `redis-windows` (不再维护)
