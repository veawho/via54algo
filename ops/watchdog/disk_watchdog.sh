#!/usr/bin/env bash
# disk_watchdog.sh — 监控关键数据目录大小, 超过阈值告警
#
# 设计:
#   - 监控点: hf_cache / lancedb / context_memory.db-wal / algorithm_traces.jsonl / bot.log
#   - 阈值可调 (env override): DISK_WARN_GB / DISK_CRIT_GB / WAL_WARN_MB
#   - 写 /root/logs/p6_monitor/disk_alerts.log
#   - 只读,不清理任何文件 (清理需要人工授权,避免误删模型缓存)
#
# Cron 建议 (每 30 分钟):
#   */30 * * * * /root/scripts/disk_watchdog.sh >> /root/logs/p6_monitor/disk_cron.log 2>&1

set -u

LOG_DIR="${DISK_WATCHDOG_LOG_DIR:-/root/logs/p6_monitor}"
ALERTS="$LOG_DIR/disk_alerts.log"
CRON_LOG="$LOG_DIR/disk_cron.log"

DISK_WARN_GB="${DISK_WARN_GB:-10}"   # hf_cache / lancedb 超过 10GB 警告
DISK_CRIT_GB="${DISK_CRIT_GB:-20}"   # 超过 20GB critical
WAL_WARN_MB="${WAL_WARN_MB:-10}"     # WAL 超过 10MB 警告
TRACE_WARN_MB="${TRACE_WARN_MB:-64}" # trace 超过 64MB 警告
BOTLOG_WARN_MB="${BOTLOG_WARN_MB:-50}" # bot.log 超过 50MB 警告

mkdir -p "$LOG_DIR"
touch "$ALERTS" "$CRON_LOG"

declare -A PATHS=(
    ["hf_cache"]="/root/data/hf_cache"
    ["lancedb"]="/root/data/lancedb"
    ["context_memory.db-wal"]="/root/data/context_memory.db-wal"
    ["trace"]="/root/data/algorithm_traces.jsonl"
    ["bot.log"]="/var/log/algorithm-bot/bot.log"
)

ok_count=0
warn_count=0
crit_count=0

echo "[$(date -Iseconds)] disk_watchdog run" >> "$CRON_LOG"

# --- 大目录 (GB 级别) ---
for name in hf_cache lancedb; do
    path="${PATHS[$name]}"
    [[ ! -d "$path" ]] && continue

    size_gb=$(du -sb "$path" 2>/dev/null | awk '{printf "%.6f", $1/1024/1024/1024}')

    # 整数比较用 awk (避免 %.1f 凑整丢精度)
    is_warn=$(awk -v s="$size_gb" -v w="$DISK_WARN_GB" 'BEGIN{print (s+0 > w+0) ? 1 : 0}')
    is_crit=$(awk -v s="$size_gb" -v w="$DISK_CRIT_GB" 'BEGIN{print (s+0 > w+0) ? 1 : 0}')

    if (( is_crit == 1 )); then
        echo "[$(date -Iseconds)] CRIT $name=${size_gb}GB (>$DISK_CRIT_GB GB) path=$path" >> "$ALERTS"
        crit_count=$((crit_count+1))
    elif (( is_warn == 1 )); then
        echo "[$(date -Iseconds)] WARN $name=${size_gb}GB (>$DISK_WARN_GB GB) path=$path" >> "$ALERTS"
        warn_count=$((warn_count+1))
    else
        echo "[$(date -Iseconds)] OK $name=${size_gb}GB" >> "$CRON_LOG"
        ok_count=$((ok_count+1))
    fi
done

# --- 单文件 (MB 级别) ---
for name in context_memory.db-wal trace bot.log; do
    path="${PATHS[$name]}"
    [[ ! -f "$path" ]] && continue

    size_mb=$(du -sb "$path" 2>/dev/null | awk '{printf "%.1f", $1/1024/1024}')

    case "$name" in
        context_memory.db-wal) warn_th="$WAL_WARN_MB" ;;
        trace)                 warn_th="$TRACE_WARN_MB" ;;
        bot.log)               warn_th="$BOTLOG_WARN_MB" ;;
    esac

    is_warn=$(awk -v s="$size_mb" -v w="$warn_th" 'BEGIN{print (s+0 > w+0) ? 1 : 0}')

    if (( is_warn == 1 )); then
        echo "[$(date -Iseconds)] WARN $name=${size_mb}MB (>$warn_th MB) path=$path" >> "$ALERTS"
        warn_count=$((warn_count+1))
    else
        echo "[$(date -Iseconds)] OK $name=${size_mb}MB" >> "$CRON_LOG"
        ok_count=$((ok_count+1))
    fi
done

# --- 根盘总体 ---
root_pct=$(df /root 2>/dev/null | tail -1 | awk '{print $5}' | tr -d '%')
root_pct=${root_pct:-0}
if (( root_pct > 90 )); then
    echo "[$(date -Iseconds)] CRIT root_disk=${root_pct}% (>90%)" >> "$ALERTS"
    crit_count=$((crit_count+1))
elif (( root_pct > 80 )); then
    echo "[$(date -Iseconds)] WARN root_disk=${root_pct}% (>80%)" >> "$ALERTS"
    warn_count=$((warn_count+1))
else
    echo "[$(date -Iseconds)] OK root_disk=${root_pct}%" >> "$CRON_LOG"
    ok_count=$((ok_count+1))
fi

echo "[$(date -Iseconds)] disk_watchdog done: ok=$ok_count warn=$warn_count crit=$crit_count" >> "$CRON_LOG"

if (( crit_count > 0 )); then
    exit 2
elif (( warn_count > 0 )); then
    exit 1
fi
exit 0