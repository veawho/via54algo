# ─────────────────────────────────────────────────────────────────────────
# install.ps1 — via54 algo one-shot installer for Windows (PowerShell)
#
# Differences from install.sh (Linux):
#   - PowerShell 5.1+ (ships with Windows 10/11)
#   - No systemd — uses NSSM (Non-Sucking Service Manager) wrapper
#   - Python: requires 3.10+ (install via python.org or winget)
#   - Redis: Memurai (Win port) or run via WSL2 / Docker Desktop
#   - Logs: %LOCALAPPDATA%\via54algo\logs
#   - Data: %LOCALAPPDATA%\via54algo\data
#
# 用法 (Run as Administrator):
#   PS> .\install.ps1
#   PS> .\install.ps1 -WithOpenclaw
#   PS> .\install.ps1 -Local  # 只建 venv + .env + 自检, 不装服务
# ─────────────────────────────────────────────────────────────────────────
[CmdletBinding()]
param(
    [switch]$WithOpenclaw,
    [switch]$WithHermes,
    [switch]$Local
)

$ErrorActionPreference = "Stop"

# ── 辅助函数 ──────────────────────────────────────────────────────────
function Write-Section($n, $msg) { Write-Host "[$n/7] $msg" -ForegroundColor Cyan }
function Write-Warn($msg)       { Write-Host "      ⚠ $msg" -ForegroundColor Yellow }
function Write-OK($msg)         { Write-Host "      $msg" -ForegroundColor Green }

# ── 0. 前置检查 ───────────────────────────────────────────────────────
Write-Host "▶ via54 algo installer (Windows)" -ForegroundColor Green
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "  repo: $ScriptDir"

# 检查管理员权限 (装服务需要)
$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $Local -and -not $isAdmin) {
    Write-Host "❌ 需要管理员权限装服务. 以管理员身份重跑 PowerShell, 或加 -Local." -ForegroundColor Red
    exit 1
}

# 检查 Python 3.10+
$py = $null
foreach ($cand in @("py -3.11", "py -3.12", "py -3", "python3.11", "python3.12", "python", "python3")) {
    try {
        $v = (& $cand --version 2>$null) | Select-String -Pattern "Python (\d+)\.(\d+)" | ForEach-Object { $_.Matches[0].Groups }
        if ($v -and [int]$v[1].Value -ge 3 -and [int]$v[2].Value -ge 10) {
            $py = $cand
            $pyVer = "$($v[1].Value).$($v[2].Value)"
            break
        }
    } catch {}
}
if (-not $py) {
    Write-Host "❌ Python 3.10+ 没找到. 安装:" -ForegroundColor Red
    Write-Host "    winget install Python.Python.3.11" -ForegroundColor Yellow
    Write-Host "    或: https://www.python.org/downloads/" -ForegroundColor Yellow
    exit 1
}
Write-Host "  python: $py ($pyVer)"

# ── 1. Redis (Memurai 或自带的 WSL/Docker) ──────────────────────────
Write-Section 1 "Redis 检查"
$redisCli = $null
foreach ($cand in @("redis-cli", "memurai-cli", "wsl redis-cli", "docker exec via54algo-redis redis-cli")) {
    $found = Get-Command ($cand.Split(' ')[0]) -ErrorAction SilentlyContinue
    if ($found -and (& $cand ping 2>$null) -match "PONG") {
        $redisCli = $cand; break
    }
}
if (-not $redisCli) {
    Write-Warn "Redis 未在 PATH 里找到. 选项:"
    Write-Host "    • winget install Memurai.MemuraiDeveloperEdition  (推荐 — Windows 原生)"
    Write-Host "    • docker run -d --name via54algo-redis -p 6379:6379 redis:8-alpine"
    Write-Host "    • wsl --install && wsl sudo apt install redis-server"
    Write-Host "  装好后再重跑 install.ps1."
    if (-not $Local) { exit 1 }
}

# ── 2. venv ───────────────────────────────────────────────────────────
$userVenv = Join-Path $env:LOCALAPPDATA "via54algo\venv"
if (-not (Test-Path $userVenv)) {
    Write-Section 2 "创建 venv: $userVenv"
    New-Item -ItemType Directory -Force -Path (Split-Path $userVenv) | Out-Null
    & $py -m venv $userVenv
} else {
    Write-Section 2 "venv 已存在: $userVenv"
}

# ── 3. .env ───────────────────────────────────────────────────────────
$envFile = Join-Path $ScriptDir ".env"
if (-not (Test-Path $envFile)) {
    Write-Section 3 "从 .env.example 创建 .env"
    Copy-Item (Join-Path $ScriptDir ".env.example") $envFile
    Write-Warn "请编辑 $envFile 填 TELEGRAM_BOT_TOKEN 等"
} else {
    Write-Section 3 ".env 已存在"
}

# ── 4. pip install ───────────────────────────────────────────────────
Write-Section 4 "pip install (idempotent)"
$pyExe = Join-Path $userVenv "Scripts\python.exe"
& $pyExe -m pip install --quiet --upgrade pip wheel
& $pyExe -m pip install --quiet `
    "python-telegram-bot>=20,<22"  `
    "discord.py>=2,<3"             `
    "redis>=5,<6"                  `
    "aiohttp>=3.9"                 `
    "lancedb>=0.4"                 `
    "pyyaml>=6"                    `
    "prometheus-client>=0.20"      `
    "fastapi>=0.110"               `
    "uvicorn>=0.27"                `
    "httpx>=0.27"                  `
    "python-dotenv>=1"             `
    "pydantic>=2"
Write-OK "done."

# ── 5. NSSM 服务包装 (Linux systemd 的 Windows 等价物) ───────────────
if (-not $Local) {
    Write-Section 5 "安装 Windows 服务 (NSSM 包装)"
    $nssm = Get-Command "nssm" -ErrorAction SilentlyContinue
    if (-not $nssm) {
        Write-Host "      下载 NSSM..." -ForegroundColor Cyan
        $nssmDir = Join-Path $env:ProgramFiles "nssm"
        if (-not (Test-Path $nssmDir)) {
            New-Item -ItemType Directory -Force -Path $nssmDir | Out-Null
        }
        $nssmExe = Join-Path $nssmDir "win64\nssm.exe"
        if (-not (Test-Path $nssmExe)) {
            # 下载 NSSM 2.24 (最新稳定)
            $url = "https://nssm.cc/release/nssm-2.24.zip"
            $tmpZip = Join-Path $env:TEMP "nssm.zip"
            Invoke-WebRequest -Uri $url -OutFile $tmpZip -UseBasicParsing
            Expand-Archive -Path $tmpZip -DestinationPath $env:TEMP\nssm_extract -Force
            Copy-Item "$env:TEMP\nssm_extract\nssm-2.24\win64\nssm.exe" $nssmDir -Force
            [Environment]::SetEnvironmentVariable("PATH", "$env:ProgramFiles\nssm;$env:PATH", "Machine")
        }
        $nssm = Join-Path $nssmDir "nssm.exe"
    }
    Write-OK "NSSM: $nssm"

    # 替换 install-service.ps1 里的占位符后执行
    $svcScript = Join-Path $ScriptDir "deploy\windows\install-service.ps1"
    $svcScriptContent = Get-Content $svcScript -Raw
    $svcScriptContent = $svcScriptContent.Replace("__REPO_PATH__", $ScriptDir)
    $svcScriptContent = $svcScriptContent.Replace("__VENV_PATH__", $userVenv)
    $svcScriptContent = $svcScriptContent.Replace("__PYTHON_EXE__", $pyExe)
    Invoke-Expression $svcScriptContent
} else {
    Write-Section 5 "跳过 (Local 模式)"
}

# ── 6. via54algo CLI wrapper + LLM registry probe ────────────────────
Write-Section 6 "安装 via54algo CLI wrapper + LLM registry"
$cliScript = Join-Path $ScriptDir "ops\scripts\via54algo.ps1"
$cliDst = Join-Path $env:LOCALAPPDATA "via54algo\bin\via54algo.ps1"
New-Item -ItemType Directory -Force -Path (Split-Path $cliDst) | Out-Null
Copy-Item $cliScript $cliDst -Force
Write-OK "via54algo.ps1 已复制到 $cliDst"
Write-Host "      添加到 PATH: [Environment]::SetEnvironmentVariable('PATH', `$env:LOCALAPPDATA\via54algo\bin;`$env:PATH, 'User')" -ForegroundColor Yellow

# LLM registry yaml 校验 + env 状态
if (Test-Path $pyExe) {
    & $pyExe -m algorithm.cli llm registry 2>&1 | ForEach-Object { Write-Host "      $_" }
    Write-Host ""
    & $pyExe -m algorithm.cli llm health 2>&1 | Select-Object -First 25 | ForEach-Object { Write-Host "      $_" }
} else {
    Write-Warn "python 不可用, 跳过 LLM probe"
}

# ── 7. self-test ─────────────────────────────────────────────────────
Write-Section 7 "master_acceptance 自检"
if (Test-Path $pyExe) {
    & $pyExe (Join-Path $ScriptDir "ops\acceptance\master_acceptance.py") --quick 2>&1 | Select-Object -Last 20
    if ($LASTEXITCODE -ne 0) { Write-Warn "self-test 失败; 看日志." }
} else {
    Write-Host "      (python 不可用, 跳过)"
}

Write-Host ""
Write-Host "✅ 安装完成 (Windows)." -ForegroundColor Green
Write-Host ""
Write-Host "下一步:"
Write-Host "  • 编辑 .env (TELEGRAM_BOT_TOKEN 等)"
Write-Host "  • 配置 LLM: via54algo llm list            # 查看已注册的 provider"
Write-Host "  • 添加 key: via54algo llm add openai --key sk-xxx"
Write-Host "  • 切换 default: via54algo llm use openai gpt-5"
Write-Host "  • 探活: via54algo llm test sensenova"
Write-Host "  • 配置界面 (3 选 1):"
Write-Host "      via54algo configure           # [A] CLI 向导 (类似 openclaw)"
Write-Host "      via54algo config-tui          # [B] 全屏 TUI 表单"
Write-Host "      via54algo webui               # [C] Web UI (默认 127.0.0.1:8765)"
Write-Host "  • Restart-Service via54algo"
Write-Host "  • Get-Content '$env:LOCALAPPDATA\via54algo\logs\algo.log' -Tail 50 -Wait"
Write-Host "  • 详细文档: docs\llm\llm-configuration.md (中英)"
Write-Host ""
