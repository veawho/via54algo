#!/bin/bash
# bot_watchdog.sh — 侧车 watchdog (独立于 algorithm-telegram-bot, 不影响其运行状态)
#
# 作用: 每 30 秒检查 bot 主进程是否存活 + 最近 60 秒是否在用 CPU
#       如果两次连续检测都判定"失活", 通过 Telegram Bot API 给你发告警
#       (这样 bot 真死了你能收到通知, 而不是只能 journalctl -f 看)
#
# 不需要 bot 进程在线就能发告警 — 用 Bot API 直发.
#
# 配置: 从 /etc/algorithm-bot-watchdog.env 读 BOT_TOKEN 和 ADMIN_CHAT_ID
#       没有这两个变量时 watchdog 只写日志不发消息 (安全降级).
#
# 安装: sudo install -m755 /root/bot_watchdog.sh /usr/local/bin/
#       (systemd unit 写在 /etc/systemd/system/bot-watchdog.service, 由用户手工 enable --now)

set -u

ENV_FILE="${ENV_FILE:-/etc/algorithm-bot-watchdog.env}"
PID_FILE="${PID_FILE:-/run/algorithm-bot-watchdog.state}"
MAIN_PID_FILE="${MAIN_PID_FILE:-/run/algorithm-telegram-bot.pid}"
LOG_TAG="bot-watchdog"
CONSEC_FAIL=0
THRESHOLD=2  # 连续 2 次 (~60s) 才告警, 避免抖动

# 读 env (不存在就跳过 Telegram 告警)
BOT_TOKEN=""
ADMIN_CHAT_ID=""
if [[ -r "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  source "$ENV_FILE"
fi

log() { logger -t "$LOG_TAG" -- "$*"; echo "[$(date -Iseconds)] $*" >> /var/log/algorithm-bot/watchdog.log; }

notify() {
  local msg="$1"
  log "ALERT: $msg"
  if [[ -z "${BOT_TOKEN:-}" || -z "${ADMIN_CHAT_ID:-}" ]]; then
    log "(no BOT_TOKEN/ADMIN_CHAT_ID configured, skipping Telegram)"
    return 0
  fi
  # 5 秒超时 + 2 次重试 (避免 watchdog 自己卡死)
  for _ in 1 2; do
    if curl -sS --max-time 5 -X POST \
        "https://api.telegram.org/bot${BOT_TOKEN}/sendMessage" \
        -d "chat_id=${ADMIN_CHAT_ID}" \
        --data-urlencode "text=${msg}" \
        >> /var/log/algorithm-bot/watchdog.log 2>&1; then
      return 0
    fi
    sleep 2
  done
  log "ERROR: Telegram notify failed 2 times"
  return 1
}

check_bot_alive() {
  # 三重判定:
  # 1. main PID 文件存在
  # 2. 该 PID 在 ps 里活着
  # 3. 该 PID 在最近 90 秒内有 CPU 活动 (排除 "僵尸但未回收")
  if [[ ! -r "$MAIN_PID_FILE" ]]; then
    echo "no-pidfile"
    return 1
  fi
  local pid
  pid="$(cat "$MAIN_PID_FILE" 2>/dev/null | tr -d '[:space:]')"
  if ! [[ "$pid" =~ ^[0-9]+$ ]]; then
    echo "bad-pidfile"
    return 1
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "dead-pid=$pid"
    return 1
  fi
  # /proc/$pid/stat 字段 14 (utime, jiffies) + 15 (stime) 长时间不变 → 死循环 / 卡死
  local cpu_now cpu_then
  cpu_now=$(awk '{print $14+$15}' "/proc/$pid/stat" 2>/dev/null)
  sleep 30
  cpu_then=$(awk '{print $14+$15}' "/proc/$pid/stat" 2>/dev/null)
  if [[ -z "$cpu_now" || -z "$cpu_then" ]]; then
    echo "stat-unreadable"
    return 1
  fi
  if (( cpu_then - cpu_now == 0 )); then
    # 30 秒内 CPU 零增量 — 极可能是死循环
    echo "no-cpu-30s pid=$pid cpu=${cpu_now}→${cpu_then}"
    return 1
  fi
  echo "ok pid=$pid cpu_delta=$((cpu_then - cpu_now))"
  return 0
}

mkdir -p /var/log/algorithm-bot
log "watchdog started, env=${ENV_FILE}, main_pid_file=${MAIN_PID_FILE}"

while true; do
  result=$(check_bot_alive)
  rc=$?
  if (( rc == 0 )); then
    [[ "$CONSEC_FAIL" -gt 0 ]] && log "recovered: $result"
    CONSEC_FAIL=0
  else
    CONSEC_FAIL=$((CONSEC_FAIL + 1))
    log "fail #$CONSEC_FAIL/$THRESHOLD: $result"
    if (( CONSEC_FAIL >= THRESHOLD )); then
      notify "🚨 algorithm-telegram-bot watchdog: $result (consecutive $CONSEC_FAIL failures). host=$(hostname) ts=$(date -Iseconds)"
      CONSEC_FAIL=0   # 告警后重置, 避免每次循环都发
      sleep 60        # 告警后冷却 60s, 防止阈值附近反复推送
    fi
  fi
done
