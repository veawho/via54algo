#!/usr/bin/env bash
# cron_health_watchdog.sh — 检查所有 watchdog CSV 是否按预期节奏有新行
#
# 用途:如果 tg_health / fd_monitor / provider_health watchdog 进程死了,
#     CSV 会停止增长但 service 看不到任何异常。本 watchdog 检测 stale,
#     超过 STALE_MIN 分钟没新行 → 写 alerts.log。
#
# 设计:
#   - 只读 /root/logs/*/samples.csv 与 /root/data/provider_health.jsonl
#   - 写 /root/logs/p6_monitor/alerts.log + last_state.txt
#   - 全程不动 service / cron / PID / 任何生产状态
#
# Cron 建议 (每 10 分钟):
#   */10 * * * * /root/scripts/cron_health_watchdog.sh >> /root/logs/p6_monitor/cron.log 2>&1

set -u

LOG_DIR="${CRON_HEALTH_LOG_DIR:-/root/logs/p6_monitor}"
ALERTS="$LOG_DIR/alerts.log"
STATE="$LOG_DIR/last_state.txt"
CRON_LOG="$LOG_DIR/cron.log"

mkdir -p "$LOG_DIR"
touch "$ALERTS" "$STATE"

# 默认 25min (基于 provider_health p95=20min + 余量)。环境变量可覆盖。
STALE_MIN="${CRON_STALE_MIN:-25}"
NOW_EPOCH=$(date +%s)

declare -A WATCHDOGS=(
    ["tg_health"]="/root/logs/tg_health/samples.csv"
    ["fd_monitor"]="/root/logs/fd_monitor/samples.csv"
    ["provider_health"]="/root/data/provider_health.jsonl"
    ["redis_health"]="/root/data/redis_health.last.json"
)

# fd_monitor 没装 cron (PID 反复换,NRestarts=0 但 service auto-replace 误报多),
# 数据稀疏,WARN 级别而非 CRIT (CronHealth level override).
declare -A LEVELS=(
    ["tg_health"]="CRIT"
    ["fd_monitor"]="WARN"
    ["provider_health"]="CRIT"
    ["redis_health"]="CRIT"
)

ok_count=0
warn_count=0

echo "[$(date -Iseconds)] cron_health_watchdog run" >> "$CRON_LOG"

for name in "${!WATCHDOGS[@]}"; do
    path="${WATCHDOGS[$name]}"
    state_key="last_epoch_${name}"

    if [[ ! -f "$path" ]]; then
        echo "[$(date -Iseconds)] WARN $name file_missing: $path" >> "$ALERTS"
        warn_count=$((warn_count+1))
        continue
    fi

    # 取最后一行时间戳 — CSV 用 ISO, JSONL 用 epoch
    if [[ "$path" == *.csv ]]; then
        last_ts=$(tail -1 "$path" 2>/dev/null | cut -d, -f1)
        if [[ -z "$last_ts" ]]; then
            last_epoch=0
        else
            last_epoch=$(date -d "$last_ts" +%s 2>/dev/null || echo 0)
        fi
    else
        # JSONL — 取最后一行的 ts 字段
        last_ts=$(tail -1 "$path" 2>/dev/null | python3 -c "
import sys, json, time
try:
    line = sys.stdin.read().strip()
    if not line: print(0); sys.exit()
    d = json.loads(line)
    print(int(d.get('ts', 0)))
except Exception as e:
    print(0)
" 2>/dev/null)
        last_epoch="${last_ts:-0}"
    fi

    age_sec=$((NOW_EPOCH - last_epoch))
    age_min=$((age_sec / 60))

    if (( last_epoch == 0 )); then
        echo "[$(date -Iseconds)] WARN $name no_data: $path" >> "$ALERTS"
        warn_count=$((warn_count+1))
    elif (( age_min > STALE_MIN )); then
        level="${LEVELS[$name]:-CRIT}"
        echo "[$(date -Iseconds)] $level $name stale: ${age_min}m old (>$STALE_MIN m), path=$path" >> "$ALERTS"
        warn_count=$((warn_count+1))
    else
        echo "[$(date -Iseconds)] OK $name age=${age_min}m" >> "$CRON_LOG"
        ok_count=$((ok_count+1))
    fi

    # 写 last_state
    echo "${state_key}=${last_epoch}" >> "$STATE.tmp"
done

# 原子替换 last_state (避免读到半行)
mv -f "$STATE.tmp" "$STATE" 2>/dev/null || true

echo "[$(date -Iseconds)] cron_health_watchdog done: ok=$ok_count warn=$warn_count" >> "$CRON_LOG"

# 退出码:有 warn 返 1 (供 cron 邮件 — 当前未配)
if (( warn_count > 0 )); then
    exit 1
fi
exit 0