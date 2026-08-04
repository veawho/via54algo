#!/usr/bin/env bash
# OpenClaw Gateway cross-platform launcher
#
# 用法:  gateway.sh {start|stop|restart|status|logs}
#
# Auto-detects OS:
#   Linux  → uses setsid + pgrep + ss
#   macOS  → uses nohup + lsof
#   Other  → falls back to a minimal lsof-based check

set -euo pipefail

# ── OS 检测 ──────────────────────────────────────────────────────────
case "$(uname -s 2>/dev/null || echo Windows)" in
    Linux*)   PLATFORM=linux ;;
    Darwin*)  PLATFORM=macos ;;
    *)        PLATFORM=other ;;
esac

# ── 路径解析 (跨平台) ────────────────────────────────────────────────
# OpenClaw 配置目录:
#   Linux  → /root/.openclaw
#   macOS  → $HOME/.openclaw
#   Windows → %USERPROFILE%\.openclaw (or $HOME/.openclaw under Git Bash)
if [ "$PLATFORM" = "linux" ]; then
    OPENCLAW_HOME="${OPENCLAW_HOME:-/root/.openclaw}"
elif [ "$PLATFORM" = "macos" ]; then
    OPENCLAW_HOME="${OPENCLAW_HOME:-$HOME/.openclaw}"
else
    OPENCLAW_HOME="${OPENCLAW_HOME:-$HOME/.openclaw}"
fi

PIDFILE="$OPENCLAW_HOME/gateway.pid"
LOGFILE="$OPENCLAW_HOME/gateway.log"
STATE_LOG="${OPENCLAW_STATE_LOG:-$OPENCLAW_HOME/openclaw-$(date +%Y-%m-%d).log}"

mkdir -p "$OPENCLAW_HOME" 2>/dev/null || {
    echo "❌ Cannot create $OPENCLAW_HOME" >&2
    exit 1
}

# ── 工具选择 (跨平台) ────────────────────────────────────────────────
_port_listening() {
    # 返回 0 if port 18789 is listening
    local port="${1:-18789}"
    if command -v ss >/dev/null 2>&1; then
        ss -tln 2>/dev/null | grep -q ":$port " && return 0
    fi
    if command -v lsof >/dev/null 2>&1; then
        lsof -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1 && return 0
    fi
    if command -v netstat >/dev/null 2>&1; then
        netstat -an 2>/dev/null | grep -E "LISTEN.*[:.]$port\b" >/dev/null && return 0
    fi
    return 1
}

_detach_cmd() {
    # 输出后台 detach 命令 (Linux vs macOS 不同)
    if [ "$PLATFORM" = "linux" ]; then
        echo "setsid nohup"
    else
        echo "nohup"
    fi
}

_kill_pid() {
    # 跨平台杀 PID
    local pid="$1"
    if [ -z "$pid" ]; then return 0; fi
    kill -TERM "$pid" 2>/dev/null || true
    sleep 1
    kill -KILL "$pid" 2>/dev/null || true
}

_pgrep_openclaw() {
    # 跨平台 pgrep -f "openclaw gateway"
    if command -v pgrep >/dev/null 2>&1; then
        pgrep -f "openclaw[- ]gateway" 2>/dev/null || true
    elif command -v ps >/dev/null 2>&1; then
        ps -ax 2>/dev/null | grep -E "openclaw[- ]gateway" | grep -v grep | awk '{print $1}' || true
    fi
}

# ── 启动 ─────────────────────────────────────────────────────────────
start() {
    if [ -f "$PIDFILE" ] && _kill_pid_test "$(cat "$PIDFILE" 2>/dev/null)"; then
        echo "Gateway already running (pid $(cat "$PIDFILE"))."
        return 0
    fi

    local detach
    detach="$(_detach_cmd)"
    echo "Starting gateway (platform=$PLATFORM, detach='$detach')"

    # shellcheck disable=SC2086
    $detach openclaw gateway run --log-level info > "$LOGFILE" 2>&1 < /dev/null &
    local pid=$!
    echo "$pid" > "$PIDFILE"

    for _i in $(seq 1 30); do
        if _port_listening 18789; then
            echo "OK: listening on 127.0.0.1:18789"
            return 0
        fi
        sleep 1
    done
    echo "WARN: port 18789 not listening yet; check $LOGFILE"
}

_kill_pid_test() {
    local pid="$1"
    [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

stop() {
    if [ -f "$PIDFILE" ]; then
        local pid
        pid="$(cat "$PIDFILE")"
        _kill_pid "$pid"
        rm -f "$PIDFILE"
        echo "Gateway stop signal sent (pid=$pid)."
    else
        local pids
        pids="$(_pgrep_openclaw)"
        if [ -n "$pids" ]; then
            for p in $pids; do _kill_pid "$p"; done
            echo "Gateway stopped (pidfile missing; killed via pgrep)."
        else
            echo "Gateway not running."
        fi
    fi
}

status() {
    if command -v openclaw >/dev/null 2>&1; then
        openclaw gateway status 2>&1 | grep -E "Gateway:|Connectivity|Listening|probe" || true
    else
        echo "openclaw CLI not found in PATH"
    fi
}

logs() {
    if [ -f "$STATE_LOG" ]; then
        tail -n 40 "$STATE_LOG"
    elif [ -f "$LOGFILE" ]; then
        tail -n 40 "$LOGFILE"
    else
        echo "No log file found at $LOGFILE or $STATE_LOG"
    fi
}

case "${1:-}" in
    start)   start   ;;
    stop)    stop    ;;
    restart) stop; sleep 3; start ;;
    status)  status  ;;
    logs)    logs    ;;
    *) echo "Usage: $0 {start|stop|restart|status|logs}"; exit 1 ;;
esac
