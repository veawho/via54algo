#!/usr/bin/env bash
# pi_progress.sh — 自动把每个 bash 命令推到 Telegram
#
# 用法:  source /root/pi_progress.sh
# 之后任何命令运行前会先 push 一行 "🔧 $cmd" 到锚点消息, 完成后 push "  ↳ exit=N · Xs"
#
# 要求环境变量:
#   TELEGRAM_BOT_TOKEN, TELEGRAM_HOME_CHANNEL (从 .env.bot 自动注入)
#   或者 TG_STATE_FILE 指向已存在的 /tmp/tg_progress.json

# 必须已经 source 过 tg_progress 的 state (header 创建过锚点)
# 如果还没创建锚点, 自动创建
_pi_progress_init() {
  if [[ -z "${TELEGRAM_BOT_TOKEN:-}" ]]; then
    if [[ -f /root/.env.bot ]]; then
      set -a; source /root/.env.bot; set +a
    fi
  fi
  export TELEGRAM_BOT_TOKEN TELEGRAM_HOME_CHANNEL
  export TG_STATE_FILE="${TG_STATE_FILE:-/tmp/tg_progress.json}"

  if [[ ! -f "$TG_STATE_FILE" ]]; then
    python3 /root/tg_progress.py header "🤖 Pi session started" >/dev/null 2>&1
  fi

  _PI_PROGRESS_ON=1
  _PI_PROGRESS_DEPTH=0
}

# 在每个简单命令前 push, 完成后 push 退出码
_pi_progress_preexec() {
  local cmd="$BASH_COMMAND"
  # 跳过我们自己的 push/edit 调用避免循环
  case "$cmd" in
    _pi_progress_*|python3*tg_progress*|python3*tg_stream*|export|TELEGRAM_*) return ;;
  esac
  # 跳过空命令/赋值
  [[ -z "$cmd" || "$cmd" =~ ^[[:space:]]*$ ]] && return

  local depth_marker=""
  for ((i=0; i<${_PI_PROGRESS_DEPTH:-0}; i++)); do depth_marker+="  "; done
  _PI_PROGRESS_DEPTH_PLACEHOLDER=$_PI_PROGRESS_DEPTH
  # detach 用 setsid + 重定向, 保证父 shell 退出后 python3 仍能完成 push
  nohup setsid python3 /root/tg_progress.py push "${depth_marker}🔧 ${cmd:0:120}" \
    >/dev/null 2>&1 < /dev/null &
  disown 2>/dev/null || true
}

_pi_progress_postexec() {
  local rc=$?
  local cmd="${BASH_COMMAND:-?}"
  # 只在非零退出码 push 错误 (零退出码会被下一个 preexec 自然覆盖)
  if [[ $rc -ne 0 && $rc -ne 130 ]]; then
    local depth_marker=""
    for ((i=0; i<${_PI_PROGRESS_DEPTH:-0}; i++)); do depth_marker+="  "; done
    nohup setsid python3 /root/tg_progress.py push "${depth_marker}  ❌ exit=$rc" \
      >/dev/null 2>&1 < /dev/null &
    disown 2>/dev/null || true
  fi
  return $rc
}

# 提供一个嵌套深度指示 (subshell 嵌套会自增)
_pi_progress_cmd() {
  _PI_PROGRESS_DEPTH=$((_PI_PROGRESS_DEPTH+1))
  "$@"
  local rc=$?
  _PI_PROGRESS_DEPTH=$((_PI_PROGRESS_DEPTH-1))
  return $rc
}

enable_pi_progress() {
  _pi_progress_init
  trap '_pi_progress_preexec' DEBUG
  trap '_pi_progress_postexec; true' ERR 2>/dev/null || true
}

disable_pi_progress() {
  trap - DEBUG
  _PI_PROGRESS_ON=0
}

# 自动 init 当 source 时: 设置 trap DEBUG
_pi_progress_init
enable_pi_progress
echo "[pi_progress] 已启用 — 每条 bash 命令会自动 push 到 Telegram" >&2