#!/usr/bin/env bash
# daily_regression.sh — 每日全量回归 + 失败告警
#
# 在 run_full_regression.sh 之上加:
#   - 时间戳日志(单独目录,避免和手动跑冲突)
#   - 失败时写 CRIT 到 alerts.log
#   - 跑前 dedup alerts
#
# cron: 30 2 * * * (避开 02:00 备份 + 04:00 log 清理)
# 不需要重启服务。

set -euo pipefail

LOG_DIR="/root/logs/p6_monitor/daily_regression"
mkdir -p "$LOG_DIR"

TS=$(date -u +%Y%m%d_%H%M%S)
LOG_FILE="$LOG_DIR/regression_${TS}.log"
LATEST_LINK="$LOG_DIR/regression_latest.log"
ALERTS="/root/logs/p6_monitor/alerts.log"

# 写 header
{
    echo "=== Daily Regression Run @ $(date -Iseconds) ==="
    echo "Host: $(hostname)"
    echo "Uptime: $(uptime -p 2>/dev/null || uptime)"
    echo "Bot status: $(systemctl is-active algorithm-telegram-bot.service 2>/dev/null || echo unknown)"
    echo ""
} > "$LOG_FILE"

# 跑全量回归(用已有的 run_full_regression.sh)
if /root/scripts/run_full_regression.sh >> "$LOG_FILE" 2>&1; then
    echo "" >> "$LOG_FILE"
    echo "=== RESULT: PASS @ $(date -Iseconds) ===" >> "$LOG_FILE"
    ln -sf "$LOG_FILE" "$LATEST_LINK"
    exit 0
else
    RC=$?
    echo "" >> "$LOG_FILE"
    echo "=== RESULT: FAIL (rc=$RC) @ $(date -Iseconds) ===" >> "$LOG_FILE"

    # 抽取失败行(简单 grep 抓 FAIL/ERROR)
    FAIL_LINES=$(grep -E '^(FAIL|ERROR|FAILED|Traceback)' "$LOG_FILE" | head -5 | tr '\n' '|' | sed 's/|$//' || echo "see log")
    echo "[$(date -Iseconds)] CRIT daily_regression failed rc=$RC summary=$FAIL_LINES" >> "$ALERTS"

    ln -sf "$LOG_FILE" "$LATEST_LINK"

    # 去重(避免连续几天失败堆 N 行)
    /root/scripts/alert_dedup.sh "$ALERTS" 2>/dev/null || true

    exit $RC
fi
