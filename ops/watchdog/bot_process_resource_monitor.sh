#!/usr/bin/env bash
# P7-T2: bot_process_resource_monitor.sh
# Check algorithm-telegram-bot process: memory, FD, threads, CPU.
# Alert if any exceeds threshold.
#
# Two memory sources:
#   - VmRSS (from /proc/PID/status): resident set size
#   - MemoryCurrent (from cgroup): full memory including page cache
# We alert on EITHER crossing threshold (cgroup is the canonical "OOM risk" measure).
#
# Thresholds (env-overridable):
#   MEMCG_WARN_MB=5500, MEMCG_CRIT_MB=5800  (cgroup memory; MemoryHigh=6G hard limit)
#   RSS_WARN_MB=3500, RSS_CRIT_MB=4500      (VmRSS; secondary signal — real process memory)
#   CACHE_GROWTH_WARN_MB=300                 (page cache growth per sample; 5min window)
#   FD_WARN=500, FD_CRIT=5000                (Max open files=524288)
#   THREADS_WARN=64, THREADS_CRIT=128
#   CPU_PCT_WARN=300, CPU_PCT_CRIT=400        (CPUQuota=400%)
#
# P14 更新: 区分 RSS (真实内存) vs memcg (含 page cache). RSS=1GB 稳定,
# memcg=5.27GB 几乎全是 hf_cache/lancedb page cache. 旧阈值 4500MB memcg
# 持续 WARN 误报. 新阈值 5500MB = MemoryHigh 90%,留 500MB headroom.
# 新增 page_cache_mb 和 cache_growth_mb,真正能区分 "内存泄漏" 与 "正常 cache 堆积".
#
# Output: /root/logs/p7_monitor/resource_<YYYY-MM-DD>.json
#         /root/logs/p7_monitor/alerts.log
#         /root/data/p7_resource.last.json
set -euo pipefail

ROOT="/root"
LOG_DIR="${ROOT}/logs/p7_monitor"
ALERTS_LOG="${LOG_DIR}/alerts.log"
META_FILE="${ROOT}/data/p7_resource.last.json"
SERVICE="algorithm-telegram-bot.service"

mkdir -p "${LOG_DIR}" "$(dirname "${META_FILE}")"

# Defaults (overridable)
MEMCG_WARN_MB=${MEMCG_WARN_MB:-5500}
MEMCG_CRIT_MB=${MEMCG_CRIT_MB:-5800}
RSS_WARN_MB=${RSS_WARN_MB:-3500}
RSS_CRIT_MB=${RSS_CRIT_MB:-4500}
CACHE_GROWTH_WARN_MB=${CACHE_GROWTH_WARN_MB:-300}
FD_WARN=${FD_WARN:-500}
FD_CRIT=${FD_CRIT:-5000}
THREADS_WARN=${THREADS_WARN:-64}
THREADS_CRIT=${THREADS_CRIT:-128}
CPU_PCT_WARN=${CPU_PCT_WARN:-300}
CPU_PCT_CRIT=${CPU_PCT_CRIT:-400}

PID=$(systemctl show -p MainPID --value "${SERVICE}" 2>/dev/null || echo "0")
TS=$(date +%s)
ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)

# Defaults when service down
rss_mb=0
memcg_mb=0
page_cache_mb=0
cache_growth_mb=0
fd_count=0
threads=0
cpu_pct=0
status="down"
n_alerts=0
alerts_json="[]"

if [ "${PID}" != "0" ] && [ -d "/proc/${PID}" ]; then
    status="up"
    # VmRSS from /proc
    rss_kb=$(grep -E '^VmRSS:' /proc/${PID}/status 2>/dev/null | awk '{print $2}' || echo "0")
    rss_mb=$((rss_kb / 1024))
    # MemoryCurrent from cgroup (canonical bot memory; in bytes)
    memcg_bytes=$(systemctl show -p MemoryCurrent --value "${SERVICE}" 2>/dev/null || echo "0")
    memcg_mb=$((memcg_bytes / 1024 / 1024))
    # FD count
    fd_count=$(ls /proc/${PID}/fd 2>/dev/null | wc -l || echo "0")
    # Threads
    threads=$(grep -E '^Threads:' /proc/${PID}/status 2>/dev/null | awk '{print $2}' || echo "0")
    # CPU: sample /proc/stat twice with 0.5s gap
    cpu1=$(awk '/^cpu / {print $2+$3+$4+$5+$6+$7+$8+$9}' /proc/stat 2>/dev/null || echo "0")
    proc_cpu1=$(awk '{print $14+$15+$16+$17}' /proc/${PID}/stat 2>/dev/null || echo "0")
    sleep 0.5
    cpu2=$(awk '/^cpu / {print $2+$3+$4+$5+$6+$7+$8+$9}' /proc/stat 2>/dev/null || echo "0")
    proc_cpu2=$(awk '{print $14+$15+$16+$17}' /proc/${PID}/stat 2>/dev/null || echo "0")
    cpu_delta=$((cpu2 - cpu1))
    if [ "${cpu_delta}" -gt 0 ]; then
        proc_delta=$((proc_cpu2 - proc_cpu1))
        cpu_pct=$(( 200 * proc_delta / cpu_delta ))  # × 2 for 0.5s sample, ×100 for %
    fi

    # Page cache = memcg - rss (page cache bound to cgroup)
    page_cache_mb=$((memcg_mb - rss_mb))
    if [ "${page_cache_mb}" -lt 0 ]; then page_cache_mb=0; fi

    # Cache growth vs prior sample (读同 dated log 最后一个完整 JSON 对象)
    cache_growth_mb=0
    dated_prev="${LOG_DIR}/resource_$(date +%Y-%m-%d).jsonl"
    if [ -f "${dated_prev}" ]; then
        prior_page_cache=$(python3 -c "
import json
path = '${dated_prev}'
try:
    with open(path) as f:
        txt = f.read()
    depth = 0; start = -1; last_obj = None
    for i, ch in enumerate(txt):
        if ch == '{':
            if depth == 0: start = i
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0 and start >= 0:
                try:
                    obj = json.loads(txt[start:i+1])
                    last_obj = obj
                    start = -1
                except: pass
    print(int(last_obj.get('page_cache_mb', 0)) if last_obj else 0)
except: print(0)
" 2>/dev/null)
        if [ -n "${prior_page_cache}" ] && [ "${prior_page_cache}" -gt 0 ]; then
            cache_growth_mb=$((page_cache_mb - prior_page_cache))
        fi
    fi

    # Alerts
    alerts=()
    if [ "${memcg_mb}" -ge "${MEMCG_CRIT_MB}" ]; then
        alerts+=("{\"type\":\"memcg_crit\",\"memcg_mb\":${memcg_mb},\"page_cache_mb\":${page_cache_mb},\"threshold\":${MEMCG_CRIT_MB}}")
    elif [ "${memcg_mb}" -ge "${MEMCG_WARN_MB}" ]; then
        alerts+=("{\"type\":\"memcg_warn\",\"memcg_mb\":${memcg_mb},\"page_cache_mb\":${page_cache_mb},\"threshold\":${MEMCG_WARN_MB}}")
    fi
    # Cache growth alert: 单 sample 内 page cache 暴涨 > 300MB (5min 窗口)
    if [ "${cache_growth_mb}" -ge "${CACHE_GROWTH_WARN_MB}" ]; then
        alerts+=("{\"type\":\"cache_growth_fast\",\"cache_growth_mb\":${cache_growth_mb},\"threshold\":${CACHE_GROWTH_WARN_MB}}")
    fi
    if [ "${rss_mb}" -ge "${RSS_CRIT_MB}" ]; then
        alerts+=("{\"type\":\"rss_crit\",\"rss_mb\":${rss_mb},\"threshold\":${RSS_CRIT_MB}}")
    elif [ "${rss_mb}" -ge "${RSS_WARN_MB}" ]; then
        alerts+=("{\"type\":\"rss_warn\",\"rss_mb\":${rss_mb},\"threshold\":${RSS_WARN_MB}}")
    fi
    if [ "${fd_count}" -ge "${FD_CRIT}" ]; then
        alerts+=("{\"type\":\"fd_crit\",\"fd\":${fd_count},\"threshold\":${FD_CRIT}}")
    elif [ "${fd_count}" -ge "${FD_WARN}" ]; then
        alerts+=("{\"type\":\"fd_warn\",\"fd\":${fd_count},\"threshold\":${FD_WARN}}")
    fi
    if [ "${threads}" -ge "${THREADS_CRIT}" ]; then
        alerts+=("{\"type\":\"threads_crit\",\"threads\":${threads},\"threshold\":${THREADS_CRIT}}")
    elif [ "${threads}" -ge "${THREADS_WARN}" ]; then
        alerts+=("{\"type\":\"threads_warn\",\"threads\":${threads},\"threshold\":${THREADS_WARN}}")
    fi
    if [ "${cpu_pct}" -ge "${CPU_PCT_CRIT}" ]; then
        alerts+=("{\"type\":\"cpu_crit\",\"cpu_pct\":${cpu_pct},\"threshold\":${CPU_PCT_CRIT}}")
    elif [ "${cpu_pct}" -ge "${CPU_PCT_WARN}" ]; then
        alerts+=("{\"type\":\"cpu_warn\",\"cpu_pct\":${cpu_pct},\"threshold\":${CPU_PCT_WARN}}")
    fi
    n_alerts=${#alerts[@]}
    if [ "${n_alerts}" -gt 0 ]; then
        alerts_json=$(printf '%s,' "${alerts[@]}")
        alerts_json="[${alerts_json%,}]"
    fi
fi

# Build JSON
out=$(cat <<EOF
{
  "ok": true,
  "ts": ${TS},
  "iso": "${ISO}",
  "service": "${SERVICE}",
  "pid": ${PID},
  "status": "${status}",
  "rss_mb": ${rss_mb},
  "memcg_mb": ${memcg_mb},
  "page_cache_mb": ${page_cache_mb:-0},
  "cache_growth_mb": ${cache_growth_mb:-0},
  "fd_count": ${fd_count},
  "threads": ${threads},
  "cpu_pct": ${cpu_pct},
  "n_alerts": ${n_alerts},
  "alerts": ${alerts_json},
  "thresholds": {
    "memcg_warn_mb": ${MEMCG_WARN_MB}, "memcg_crit_mb": ${MEMCG_CRIT_MB},
    "rss_warn_mb": ${RSS_WARN_MB}, "rss_crit_mb": ${RSS_CRIT_MB},
    "cache_growth_warn_mb": ${CACHE_GROWTH_WARN_MB},
    "fd_warn": ${FD_WARN}, "fd_crit": ${FD_CRIT},
    "threads_warn": ${THREADS_WARN}, "threads_crit": ${THREADS_CRIT},
    "cpu_warn_pct": ${CPU_PCT_WARN}, "cpu_crit_pct": ${CPU_PCT_CRIT}
  }
}
EOF
)

echo "${out}" | tee "${META_FILE}"

# Write dated log
dated="${LOG_DIR}/resource_$(date +%Y-%m-%d).jsonl"
echo "${out}" >> "${dated}"

# Write alerts log
if [ "${n_alerts}" -gt 0 ]; then
    echo "${ISO} ${SERVICE} ${n_alerts} alerts: ${alerts_json}" >> "${ALERTS_LOG}"
fi

# Self-test mode
if [ "${1:-}" = "--self-test" ]; then
    echo "SELF-TEST OK"
    exit 0
fi

# Exit code: 0=ok, 1=warn/crit alerts, 2=service down
if [ "${status}" = "down" ]; then
    exit 2
elif [ "${n_alerts}" -gt 0 ]; then
    exit 1
fi
exit 0
