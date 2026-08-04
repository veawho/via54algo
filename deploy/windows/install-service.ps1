# ─────────────────────────────────────────────────────────────────────────
# install-service.ps1 — Install via54algo as a Windows Service via NSSM
#
# 这是 install.ps1 调用的子脚本. 直接跑也行 (管理员 PowerShell):
#   PS> .\install-service.ps1 -RepoPath C:\via54algo -VenvPath "$env:LOCALAPPDATA\via54algo\venv"
#
# 服务名: via54algo
# NSSM 包装的等价 systemd 行为:
#   Restart=on-failure / RestartSec=10s
#   StandardOutput/StandardError  → %LOCALAPPDATA%\via54algo\logs
# ─────────────────────────────────────────────────────────────────────────
[CmdletBinding()]
param(
    [string]$RepoPath = "__REPO_PATH__",
    [string]$VenvPath = "__VENV_PATH__",
    [string]$PythonExe = "__PYTHON_EXE__",
    [string]$ServiceName = "via54algo",
    [string]$DisplayName = "via54 Algorithm-Driven Multi-Channel Bot",
    [string]$Description = "Algorithm-driven Telegram/Discord/Feishu bot. Router is pure deterministic Python; LLM fallback via hermes."
)

$ErrorActionPreference = "Stop"

# ── 前置检查 ─────────────────────────────────────────────────────────
if ($RepoPath -eq "__REPO_PATH__" -or $VenvPath -eq "__VENV_PATH__") {
    Write-Host "❌ 不要直接跑这个脚本. 通过 install.ps1 调用, 它会注入路径." -ForegroundColor Red
    Write-Host "   或手动指定 -RepoPath / -VenvPath 参数." -ForegroundColor Yellow
    exit 1
}
if (-not (Test-Path $PythonExe)) {
    Write-Host "❌ Python 没找到: $PythonExe" -ForegroundColor Red
    exit 1
}
if (-not (Test-Path "$RepoPath\algorithm")) {
    Write-Host "❌ Repo 路径无效: $RepoPath\algorithm" -ForegroundColor Red
    exit 1
}

# ── 准备日志目录 ─────────────────────────────────────────────────────
$logDir = Join-Path $env:LOCALAPPDATA "via54algo\logs"
$dataDir = Join-Path $env:LOCALAPPDATA "via54algo\data"
New-Item -ItemType Directory -Force -Path $logDir, $dataDir | Out-Null

# ── NSSM 安装服务 ────────────────────────────────────────────────────
$nssm = Get-Command "nssm" -ErrorAction SilentlyContinue
if (-not $nssm) {
    $nssm = Join-Path $env:ProgramFiles "nssm\nssm.exe"
}
Write-Host "  NSSM: $nssm"

# 卸旧 (如有)
& $nssm stop $ServiceName 2>$null
& $nssm remove $ServiceName confirm 2>$null

# 安装新服务
& $nssm install $ServiceName $PythonExe "$RepoPath\algorithm\routers\dispatcher.py" | Out-Null
& $nssm set $ServiceName AppDirectory $RepoPath | Out-Null
& $nssm set $ServiceName DisplayName $DisplayName | Out-Null
& $nssm set $ServiceName Description $Description | Out-Null
& $nssm set $ServiceName Start SERVICE_AUTO_START | Out-Null

# 环境变量 (systemd Environment= 的等价物)
& $nssm set $ServiceName AppEnvironmentExtra `
    "PATH=$VenvPath\Scripts;$env:PATH" `
    "VIA54_PROJECT_ROOT=$RepoPath" `
    "VIA54_DATA_DIR=$dataDir" `
    "VIA54_LOGS_DIR=$logDir" `
    "REDIS_URL=redis://localhost:6379/0" `
    "PYTHONPATH=$RepoPath" | Out-Null

# 输出重定向 → 等价 StandardOutput/StandardError=journal
& $nssm set $ServiceName AppStdout "$logDir\algo.log" | Out-Null
& $nssm set $ServiceName AppStderr "$logDir\algo.err.log" | Out-Null
& $nssm set $ServiceName AppRotateFiles 1 | Out-Null
& $nssm set $ServiceName AppRotateBytes 10485760 | Out-Null   # 10 MB

# 失败重启 → 等价 Restart=on-failure / RestartSec=10s
& $nssm set $ServiceName AppExitTypes Default | Out-Null
& $nssm set $ServiceName AppRestartDelay 10000 | Out-Null
& $nssm set $ServiceName AppStdoutCreationMethod Rotate | Out-Null
& $nssm set $ServiceName AppStderrCreationMethod Rotate | Out-Null

# 启动
& $nssm start $ServiceName | Out-Null
Start-Sleep -Seconds 2

# 验证
$status = & $nssm status $ServiceName
Write-Host "  via54algo service status: $status" -ForegroundColor Green
Get-Service $ServiceName | Format-Table Name, Status, StartType -AutoSize
