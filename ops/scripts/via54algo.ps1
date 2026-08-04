# via54algo.ps1 — Windows wrapper for the via54algo CLI
#
# 用法 (PowerShell 5.1+ 兼容):
#   .\via54algo.ps1 llm list
#   .\via54algo.ps1 llm use openai gpt-5
#   .\via54algo.ps1 llm add openai --key sk-xxx
#   .\via54algo.ps1 doctor
#
# 安装到 PATH 后:
#   via54algo llm list
#
[CmdletBinding()]
param(
    [Parameter(Position=0)] [string]$Command = "help",
    [Parameter(ValueFromRemainingArguments=$true)] $Rest
)

$ErrorActionPreference = "Stop"

# ---------- locate repo ----------
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Resolve-Path (Join-Path $ScriptDir "..\..")

# 优先 python (Python launcher), 退回 py, 再退回 python3
$PyBin = $env:PY_BIN
if (-not $PyBin) {
    foreach ($c in @("python", "py", "python3")) {
        $found = Get-Command $c -ErrorAction SilentlyContinue
        if ($found) { $PyBin = $c; break }
    }
}
if (-not $PyBin) {
    Write-Error "python not found in PATH. Install Python 3.10+ or set PY_BIN."
    exit 1
}

function Show-Help {
    @"
via54algo (Windows wrapper)

USAGE:
    via54algo <command> [args]

COMMANDS:
    llm       LLM provider 配置 (list/use/test/health/add/chain/registry/docs)
    doctor    系统健康检查
    version   打印版本
    restart   提示人工重启
    logs      tail 最近日志
    help      打印此帮助

更多信息:
    docs\llm\llm-configuration.md
"@
}

switch ($Command) {
    "help"    { Show-Help; exit 0 }
    "version" { & $PyBin -m algorithm.cli version; exit $LASTEXITCODE }
    "doctor"  { & $PyBin -m algorithm.cli doctor; exit $LASTEXITCODE }
    "llm" {
        $argList = @("llm") + @($Rest)
        & $PyBin -m algorithm.cli @argList
        exit $LASTEXITCODE
    }
    "restart" {
        @"
⚠ 本脚本不允许自行重启 Windows 服务 algorithm-telegram-bot.

请人工执行:
    Restart-Service algorithm-telegram-bot
    # 或者用 NSSM:
    nssm restart algorithm-telegram-bot
"@
        exit 0
    }
    "logs" {
        $n = if ($Rest -and $Rest[0]) { [int]$Rest[0] } else { 50 }
        $logDir = if ($env:LOG_DIR) { $env:LOG_DIR } else { "$env:LOCALAPPDATA\via54algo\logs" }
        if (Test-Path $logDir) {
            Get-ChildItem $logDir -Filter *.log | Sort-Object LastWriteTime -Descending | Select-Object -First 5 | Format-Table
            Get-ChildItem $logDir -Filter *.log | Sort-Object LastWriteTime -Descending | Select-Object -First 1 | ForEach-Object { Get-Content $_.FullName -Tail $n }
        } else {
            Write-Error "log dir not found: $logDir"
            exit 1
        }
    }
    default {
        Write-Error "unknown command: $Command"
        Show-Help
        exit 1
    }
}