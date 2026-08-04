#!/usr/bin/env bash
# db_backup.sh — 每日 context_memory.db 备份 (DR 兜底)
#
# 策略:
#   - 每日 02:00 (避开 cron 4:00 log 清理) 跑一次
#   - 用 SQLite .backup 命令做 hot backup (WAL-aware, 不锁)
#   - 备份到 /root/backups/context_memory/YYYY-MM-DD/context_memory.db
#   - 同时备份 telegram_seen_updates.db (状态关键)
#   - 保留 7 天,自动清理
#   - 失败 → 写 alerts.log (CRIT)
#
# 不需要重启服务,纯读 + hot backup。

set -euo pipefail

BACKUP_ROOT="/root/backups/db"
DATA_DIR="/root/data"
TODAY=$(date -u +%Y-%m-%d)
BACKUP_DIR="$BACKUP_ROOT/$TODAY"
ALERTS="/root/logs/p6_monitor/alerts.log"
LOG="/root/logs/p6_monitor/backup_cron.log"

mkdir -p "$BACKUP_DIR"

log() { echo "[$(date -Iseconds)] $*" | tee -a "$LOG"; }
alert() { echo "[$(date -Iseconds)] $1 $2" >> "$ALERTS"; }

BACKUP_OK=0
BACKUP_FAIL=0

for db_name in context_memory.db telegram_seen_updates.db; do
    SRC="$DATA_DIR/$db_name"
    if [[ ! -f "$SRC" ]]; then
        alert "CRIT db_backup missing source: $SRC"
        log "FAIL: $db_name not found at $SRC"
        BACKUP_FAIL=$((BACKUP_FAIL+1))
        continue
    fi

    DEST="$BACKUP_DIR/$db_name"
    # SQLite hot backup — atomic, WAL-aware
    if sqlite3 "$SRC" ".backup '$DEST'" 2>>"$LOG"; then
        SIZE=$(stat -c %s "$DEST")
        log "OK: $db_name → $DEST ($SIZE bytes)"
        BACKUP_OK=$((BACKUP_OK+1))
    else
        alert "CRIT db_backup failed: $db_name"
        log "FAIL: $db_name backup returned non-zero"
        BACKUP_FAIL=$((BACKUP_FAIL+1))
    fi
done

# 清理 >7 天
DELETED=$(find "$BACKUP_ROOT" -mindepth 1 -maxdepth 1 -type d -mtime +7 -exec rm -rf {} + -print 2>/dev/null | wc -l)
if [[ "$DELETED" -gt 0 ]]; then
    log "cleanup: removed $DELETED old backup dirs (>7d)"
fi

TOTAL=$((BACKUP_OK + BACKUP_FAIL))
if [[ "$BACKUP_FAIL" -gt 0 ]]; then
    alert "CRIT db_backup partial: $BACKUP_OK/$TOTAL ok, $BACKUP_FAIL failed"
    exit 1
fi

log "summary: $BACKUP_OK/$TOTAL databases backed up to $BACKUP_DIR"
exit 0
