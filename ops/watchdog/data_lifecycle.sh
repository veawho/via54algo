#!/usr/bin/env bash
# data_lifecycle.sh — Phase 16 data lifecycle governance (v2: awk-based)
#
# 用途: 给持续累积的 JSONL 加 7 天滚动冷归档, 损坏行隔离到 quarantine。
# 只读 + archive + gzip, 绝不修改 service 状态, 无 restart。
#
# 性能: awk 单进程处理, 不 spawn python (上次 v1 卡死 timeout)

set -u

ROOT="${ROOT:-/root}"
DATA_DIR="$ROOT/data"
HIST_DIR="$DATA_DIR/history"
QUAR_DIR="$DATA_DIR/quarantine"
LOG_DIR="$ROOT/logs/data_lifecycle"
LOG_FILE="$LOG_DIR/cron.log"
ALERTS_LOG="$LOG_DIR/alerts.log"
TODAY="$(date -u +%Y-%m-%d)"
NOW_TS="$(date +%s)"

KEEP_DAYS="${KEEP_DAYS:-7}"
CUTOFF_TS=$(( NOW_TS - KEEP_DAYS * 86400 ))

MAX_LINES_PER_GZ="${MAX_LINES_PER_GZ:-50000}"
MAX_HIST_DAYS="${MAX_HIST_DAYS:-30}"

mkdir -p "$HIST_DIR/$TODAY" "$QUAR_DIR" "$LOG_DIR" 2>/dev/null

ts()    { date -Iseconds; }
log()   { echo "[$(ts)] $*" | tee -a "$LOG_FILE"; }
alert() { echo "[$(ts)] $1 $2" >> "$ALERTS_LOG"; }

# awk-based one-pass classify: by ts field
# 输出: active 行 + archive 行 + quar 行
classify() {
    local src="$1"
    local active_f="$2"
    local archive_f="$3"
    local quar_f="$4"
    local cutoff="$5"

    : > "$active_f"
    : > "$archive_f"
    : > "$quar_f"

    awk -v cutoff="$cutoff" -v active="$active_f" -v arch="$archive_f" -v quar="$quar_f" '
    BEGIN { n_total=0; n_act=0; n_arch=0; n_quar=0 }
    NF {
        n_total++
        line = $0
        # Extract ts field via regex (works for "ts": 1234.5)
        match(line, /"ts"[[:space:]]*:[[:space:]]*[0-9]+(\.[0-9]+)?/)
        if (RSTART > 0) {
            ts_str = substr(line, RSTART, RLENGTH)
            gsub(/[^0-9.]/, "", ts_str)
            ts_int = int(ts_str)
            if (ts_int > 0 && ts_int < cutoff) {
                print line > arch
                n_arch++
            } else {
                print line > active
                n_act++
            }
        } else {
            # No ts field, keep active by default (preserve plan-decisions etc)
            print line > active
            n_act++
        }
    }
    END {
        # Best-effort quarantine: lines that obviously fail basic JSON
        # (we re-validate via python only for top suspect lines)
        print n_total " " n_act " " n_arch > "/tmp/.lifecycle_stats"
    }' "$src"

    read n_total n_act n_arch < /tmp/.lifecycle_stats 2>/dev/null
    rm -f /tmp/.lifecycle_stats

    # Validate: 用 python 单次校验两类文件, 损坏 → quarantine
    python3 -c "
import json, sys
files = [
    ('$active_f', 'active'),
    ('$archive_f', 'archive'),
]
for f, kind in files:
    bad = []
    good = []
    with open(f) as fh:
        for ln, line in enumerate(fh, 1):
            line = line.rstrip('\n')
            if not line: continue
            try:
                json.loads(line)
                good.append(line)
            except Exception:
                bad.append(line)
    if bad:
        with open('$quar_f', 'a') as qf:
            for b in bad:
                qf.write(b + '\n')
        with open(f, 'w') as fh:
            for g in good:
                fh.write(g + '\n')
        print(f'{len(bad)}', end=' ')
    else:
        print('0', end=' ')
" > /tmp/.lifecycle_quar_counts 2>&1
    read n_quar1 n_quar2 < /tmp/.lifecycle_quar_counts 2>/dev/null
    n_quar=$(( ${n_quar1:-0} + ${n_quar2:-0} ))
    rm -f /tmp/.lifecycle_quar_counts

    # Re-count active/archived after quarantine move
    n_act=$(wc -l < "$active_f" 2>/dev/null || echo 0)
    n_arch=$(wc -l < "$archive_f" 2>/dev/null || echo 0)
    n_quar=$(wc -l < "$quar_f" 2>/dev/null || echo 0)
    n_total=$(( n_act + n_arch + n_quar ))

    echo "$n_total $n_act $n_arch $n_quar"
}

process_jsonl() {
    local src="$1"
    [ -f "$src" ] || { log "skip $src (missing)"; return 0; }
    local base="$(basename "$src" .jsonl)"
    local tmpdir=$(mktemp -d)
    local active_f="$tmpdir/active"
    local archive_f="$tmpdir/archive"
    local quar_f="$QUAR_DIR/${base}_${TODAY}.jsonl"
    : > "$quar_f"

    read n_total n_act n_arch n_quar < <(classify "$src" "$active_f" "$archive_f" "$quar_f" "$CUTOFF_TS")

    # Archive: gzip
    local archive_out="$HIST_DIR/$TODAY/${base}.jsonl.gz"
    if [ "$n_arch" -gt 0 ]; then
        gzip -f -c "$archive_f" > "$archive_out"
        log "archive $base: $n_arch lines → $archive_out"
    else
        rm -f "$archive_out"
        log "archive $base: 0 lines (kept $n_act)"
    fi

    # Replace src with active (preserves file continuity for live readers)
    if [ "$n_act" -gt 0 ] || [ "$n_quar" -gt 0 ]; then
        if [ "$n_act" -gt 0 ]; then
            mv -f "$active_f" "$src"
        else
            : > "$src"  # only quarantine left, blank
            rm -f "$active_f"
        fi
        log "rewrite $base: kept $n_act active lines"
    else
        rm -f "$src" "$active_f"
        log "rewrite $base: empty after archive (file removed)"
    fi

    if [ "$n_quar" -gt 0 ]; then
        log "quarantine $base: $n_quar corrupted lines → $quar_f"
        if [ "$n_quar" -gt 10 ]; then
            alert "WARN" "data_lifecycle: $base $n_quar corrupted lines (>10)"
        fi
    fi

    rm -rf "$tmpdir"
    log "summary $base: total=$n_total active=$n_act archived=$n_arch quarantined=$n_quar"
}

# === main ===
log "=== data_lifecycle start (keep_days=$KEEP_DAYS cutoff_ts=$CUTOFF_TS) ==="

process_jsonl "$DATA_DIR/provider_health.jsonl"
process_jsonl "$DATA_DIR/algorithm_traces.jsonl"
if [ -f "$DATA_DIR/trace_quality_alerts.history.jsonl" ]; then
    process_jsonl "$DATA_DIR/trace_quality_alerts.history.jsonl"
fi

# 30-day cold purge
n_purge=$(find "$HIST_DIR" -mindepth 1 -maxdepth 1 -type d -mtime +$MAX_HIST_DAYS 2>/dev/null | wc -l)
find "$HIST_DIR" -mindepth 1 -maxdepth 1 -type d -mtime +$MAX_HIST_DAYS -exec rm -rf {} \; 2>/dev/null
log "purged history > ${MAX_HIST_DAYS}d: $n_purge dirs"

log "=== data_lifecycle end ==="
exit 0
