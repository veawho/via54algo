#!/usr/bin/env bash
# fd_monitor.sh — FD 长期监控(只读,不会改服务状态)
#
# 作用:对 algorithm-telegram-bot 进程按 PID 采样 /proc/$PID/fd,
#      输出 CSV 到 /root/logs/fd_monitor/samples.csv(append)。
#      计算 delta vs 上次 sample,触发 warn/crit 阈值时打 WARN。
#
# 用法:
#   ./fd_monitor.sh                    # 单次 snapshot(当前用法)
#   watch -n 60 ./fd_monitor.sh        # 实时观察
#   crontab: */5 * * * * /root/scripts/fd_monitor.sh >> /root/logs/fd_monitor/cron.log 2>&1
#
# 安全:此脚本只读 /proc,不动服务、不发信号、不写 systemd unit。
#      若进程不存在(PID 找不到),返回非零 exit code 但不破坏 CSV。

set -u
SERVICE="${1:-algorithm-telegram-bot.service}"
LOG_DIR="/root/logs/fd_monitor"
CSV="$LOG_DIR/samples.csv"
LAST="$LOG_DIR/last_snapshot.txt"
WARN_THRESHOLD="${FD_WARN:-256}"
CRIT_THRESHOLD="${FD_CRIT:-512}"

mkdir -p "$LOG_DIR"
touch "$CSV" "$LAST"

PID=$(systemctl show -p MainPID --value "$SERVICE" 2>/dev/null)
if [[ -z "$PID" || "$PID" == "0" ]]; then
    echo "$(date -Iseconds) ERROR: $SERVICE not active (no PID)" | tee -a "$LOG_DIR/errors.log"
    exit 1
fi

FD_DIR="/proc/$PID/fd"
if [[ ! -d "$FD_DIR" ]]; then
    echo "$(date -Iseconds) ERROR: $FD_DIR missing (PID $PID dead?)" | tee -a "$LOG_DIR/errors.log"
    exit 2
fi

# 采样
TIMESTAMP=$(date -Iseconds)
TOTAL=$(ls "$FD_DIR" 2>/dev/null | wc -l)

# 分类(target 列首段)
TYPES=$(ls -la "$FD_DIR" 2>/dev/null | awk 'NR>1 {print $NF}' | sed 's/.*->//' | awk -F: '{print $1}' | sort | uniq -c | sort -rn | awk '{printf "%s=%s ", $2, $1}')

# 上次 delta — last_snapshot.txt 内容是 "ISO_TIME,FD_COUNT"(无 header)
PREV_TOTAL=""
if [[ -s "$LAST" ]]; then
    PREV_TOTAL=$(tail -1 "$LAST" 2>/dev/null | awk -F, 'NF>=2 && $2 ~ /^[0-9]+$/{print $2}')
fi
DELTA="?"
if [[ -n "$PREV_TOTAL" ]]; then
    DELTA=$((TOTAL - PREV_TOTAL))
fi

# 阈值告警
LEVEL="OK"
if [[ "$TOTAL" -ge "$CRIT_THRESHOLD" ]]; then
    LEVEL="CRIT"
elif [[ "$TOTAL" -ge "$WARN_THRESHOLD" ]]; then
    LEVEL="WARN"
fi

# 写入 CSV(头一次加 header)
if [[ ! -s "$CSV" || $(head -1 "$CSV") != "timestamp,total,delta,level,top_types" ]]; then
    echo "timestamp,total,delta,level,top_types" > "$CSV"
fi
echo "$TIMESTAMP,$TOTAL,$DELTA,$LEVEL,\"$TYPES\"" >> "$CSV"

# 更新 last
echo "$TIMESTAMP,$TOTAL" > "$LAST"

# 输出到 stdout
printf '[%s] PID=%s FD=%-4s Δ=%-4s %-4s | top: %s\n' \
    "$TIMESTAMP" "$PID" "$TOTAL" "$DELTA" "$LEVEL" "$TYPES"

# 告警时 stderr + 单独告警 log
if [[ "$LEVEL" != "OK" ]]; then
    MSG="[$(date -Iseconds)] FD=$TOTAL >= $LEVEL threshold ($WARN_THRESHOLD/$CRIT_THRESHOLD) for $SERVICE (PID $PID)"
    echo "$MSG" | tee -a "$LOG_DIR/alerts.log" >&2
fi

exit 0