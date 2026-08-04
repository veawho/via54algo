# ─────────────────────────────────────────────────────────────────────────
# uninstall-service.ps1 — Remove via54algo Windows Service
# ─────────────────────────────────────────────────────────────────────────
[CmdletBinding()]
param([string]$ServiceName = "via54algo")

$ErrorActionPreference = "Stop"

$nssm = Get-Command "nssm" -ErrorAction SilentlyContinue
if (-not $nssm) { $nssm = Join-Path $env:ProgramFiles "nssm\nssm.exe" }

if (Get-Service $ServiceName -ErrorAction SilentlyContinue) {
    Write-Host "停止服务..." -ForegroundColor Yellow
    & $nssm stop $ServiceName
    Start-Sleep -Seconds 2
    Write-Host "删除服务..." -ForegroundColor Yellow
    & $nssm remove $ServiceName confirm
    Write-Host "✅ done." -ForegroundColor Green
} else {
    Write-Host "服务 $ServiceName 未安装; 无事可做." -ForegroundColor Yellow
}
