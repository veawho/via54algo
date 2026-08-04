#!/usr/bin/env bash
# alert_dedup.sh — 告警去重 (防止 cron 风暴)
#
# 策略:
#   - 每次 cron watchdog 写 alerts.log 之前,先 dedup
#   - 相同 fingerprint (datapath + alert_type) 在 5min 窗口内只保留最新一条
#   - 指纹: 第 4 列起的告警类型 + 路径
#   - 兼容性: 不改 alerts.log 格式,只在写之前压缩
#
# 用法:  source 到现有 watchdog 脚本顶部,或独立 dedup <alerts_log>
#        当前实现: 直接 dedup 给定 log

set -euo pipefail

DEDUP_LOG="${1:-/root/logs/p6_monitor/alerts.log}"
DEDUP_WINDOW_MIN="${DEDUP_WINDOW_MIN:-5}"

[[ ! -f "$DEDUP_LOG" ]] && exit 0

# 允许测试/外部注入固定 NOW (默认当前时间)
NOW_EPOCH="${NOW_EPOCH_OVERRIDE:-$(date +%s)}"
WINDOW_S=$((DEDUP_WINDOW_MIN * 60))

# 用 awk dedup: 保留每条 fingerprint 在窗口内的最后一条
TMP=$(mktemp)
awk -v now="$NOW_EPOCH" -v win="$WINDOW_S" '
function ts_to_epoch(ts,    cmd, line, n) {
    cmd = "date -d \"" ts "\" +%s 2>/dev/null"
    cmd | getline line
    close(cmd)
    n = line + 0
    if (n == 0) return 0
    return n
}
{
    # 格式: [ISO_TS] LEVEL MSG...
    # 提取时间戳 (去掉方括号)
    if (match($0, /^\[([^]]+)\]/, m)) {
        ts = m[1]
    } else { print; next }

    # 提取 fingerprint = LEVEL + 后续第 2 段起的内容(去掉时间)
    # 第 1 段是 [TS], 第 2 段是 LEVEL, 第 3 段起是 "type key=value ..." 之类
    fp = ""
    for (i = 3; i <= NF; i++) fp = fp " " $i
    sub(/^ /, "", fp)

    e = ts_to_epoch(ts)
    key = fp

    # 只在窗口内做去重
    if (e > 0 && (now - e) <= win) {
        # 窗口内: 保留最新 (覆盖)
        last[key] = $0
        last_e[key] = e
        if (!(key in seen) || e > last_e[key]) {
            seen[key] = 1
        }
    } else {
        # 窗口外: 保留原始
        print > "'"$TMP.OLD"'"
    }
    all[key] = $0
    all_e[key] = e
}
END {
    # 简化版: 直接遍历文件重写窗口内,保留每 fingerprint 最后一条
    # (实际实现见下方 python 版本 — 更稳)
}
' "$DEDUP_LOG" >/dev/null 2>&1 || true

# awk 复杂去重易错,改用 python — 更稳
python3 - "$DEDUP_LOG" "$NOW_EPOCH" "$WINDOW_S" <<'PYEOF'
import sys, re, time
from datetime import datetime, timezone
from pathlib import Path

log_path = Path(sys.argv[1])
now_epoch = int(sys.argv[2])
window_s = int(sys.argv[3])

if not log_path.exists():
    sys.exit(0)

lines = log_path.read_text(errors='replace').splitlines()
kept = []
last_in_window = {}  # fp -> (epoch, line)

ISO_RE = re.compile(r'^\[([^\]]+)\]')

for line in lines:
    m = ISO_RE.match(line)
    if not m:
        kept.append(line)
        continue
    try:
        ts = m.group(1)
        # 处理 +08:00 / +00:00 / Z
        ts_norm = ts.replace('Z', '+00:00')
        dt = datetime.fromisoformat(ts_norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ep = int(dt.timestamp())
    except Exception:
        kept.append(line)
        continue

    # fingerprint: 第 3 段起(去时间/级别)
    parts = line.split(None, 2)
    if len(parts) < 3:
        kept.append(line)
        continue
    fp = parts[2]
    # 截掉 stale 数字 (e.g. "33m" "5m") 让同类型告警 fingerprint 一致
    fp = re.sub(r'\b\d+m\b', 'Xm', fp)
    fp = re.sub(r'\b\d+\.\dx?\b', 'Xx', fp)
    fp = re.sub(r'\b\d+(\.\d+)?\b', 'N', fp)

    age = now_epoch - ep
    if 0 <= age <= window_s:
        # 窗口内: 只保留最后一个
        last_in_window[fp] = (ep, line)
    else:
        kept.append(line)

# 把窗口内最后一条追加
for fp, (ep, line) in last_in_window.items():
    kept.append(line)

# 重新按时间排序(保持日志可读)
def sort_key(l):
    m = ISO_RE.match(l)
    if not m: return 0
    try:
        ts = m.group(1).replace('Z', '+00:00')
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0

kept.sort(key=sort_key)

new_content = '\n'.join(kept)
if new_content and not new_content.endswith('\n'):
    new_content += '\n'
log_path.write_text(new_content)

PYEOF

exit 0
