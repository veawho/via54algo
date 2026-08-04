#!/usr/bin/env python3
"""
P23: alerts_unified_aggregator.py — 跨 source alerts 统一聚合

输入: /root/logs/*/alerts.log  (18 个, 多种格式)

格式归一化 (5 类):
  F1: [iso] level msg           — master_acceptance, pii_scan, pipeline_sla, health_report, ...
  F2: iso\ttype\tjson           — pipeline_regression, feedback_loop
  F3: isoZ service N alerts: [json]  — p7_monitor (bot_process_resource_monitor.sh)
  F4: iso+08 LEVEL msg          — p6_monitor (cron_health_watchdog.sh)
  F5: iso LEVEL msg             — fallback_attribution (bracket-less)

输出:
  /root/data/alerts_unified.last.json — 聚合 snapshot
  /root/data/alerts_unified.last.md   — 人类可读总览
  /root/logs/alerts_unified/agg_YYYY-MM-DD.json — 日归档
  /root/logs/alerts_unified/alerts.log  — 自身 alerts (F1 格式)

聚合维度:
  - by_source:    {source: count_1h, count_24h, top_type, top_level}
  - by_level:     {warn/crit: count}
  - by_type:      {alert_type: count}
  - top_alerts:   最近 1h 重复最多的 5 个 type

退出码: 0=无 alert / 1=有 warn / 2=有 crit

风险: 零 restart, 只读 + 写新文件
"""
import os
import sys
import re
import json
import time
import glob
import argparse
import datetime as dt
from pathlib import Path
from collections import Counter, defaultdict

ROOT = Path("/root")
DATA = ROOT / "data"
LOGS = ROOT / "logs"
AGG_DIR = LOGS / "alerts_unified"
AGG_LOG = AGG_DIR / "alerts.log"
LAST_JSON = DATA / "alerts_unified.last.json"
LAST_MD = DATA / "alerts_unified.last.md"

LEVELS = ("crit", "warn", "info", "unknown")
META_TYPES = {"_msg", "_raw", "overall", "_none", "WARN", "CRIT", "INFO", "ERROR"}

# 各格式解析器: 试匹配 → 成功返回 dict {ts, level, msg, raw} 或 None
ISO_PATTERNS = [
    re.compile(r'\[(?P<iso>[^\]]+)\]\s+(?P<rest>.*)'),         # F1
    re.compile(r'^(?P<iso>\d{4}-\d{2}-\d{2}T[\d:.+Z]+)\s+(?P<rest>.*)'),  # F4/F5
]

TS_PATTERNS = [
    re.compile(r'^(\d{4}-\d{2}-\d{2}T[\d:.\-+Z]+)'),   # ISO ts
]


def _try_parse_ts(s: str) -> dt.datetime | None:
    """容忍 +00:00 / +08:00 / Z / 无 tz"""
    s = s.strip()
    # 去掉 trailing 'Z' 转 +00:00
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    # +0800 → +08:00
    m = re.match(r'^(.+?)([+-]\d{2})(\d{2})$', s)
    if m:
        s = m.group(1) + m.group(2) + ':' + m.group(3)
    try:
        return dt.datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None


def parse_line(line: str) -> dict | None:
    """尝试用所有已知格式解析一行"""
    line = line.rstrip("\n")
    if not line.strip():
        return None

    # F3: ISO SERVICE N alerts: [json]  (p7_monitor)
    m = re.match(
        r'^(?P<iso>\d{4}-\d{2}-\d{2}T[\d:.]+Z?)\s+(?P<svc>\S+)\s+(?P<n>\d+)\s+alerts:\s+(?P<json>\[.*\])\s*$',
        line
    )
    if m:
        ts = _try_parse_ts(m.group('iso'))
        try:
            items = json.loads(m.group('json'))
            alerts = []
            for it in items:
                t = (it.get('type') or 'unknown').lower()
                lvl = (it.get('level') or 'warn').lower()
                if lvl not in ('crit', 'warn', 'info'):
                    lvl = 'warn'
                alerts.append({
                    'ts': ts.isoformat() if ts else m.group('iso'),
                    'level': lvl,
                    'type': t,
                    'msg': json.dumps(it, ensure_ascii=False)[:200],
                    'raw': line,
                })
            return {'multi': True, 'alerts': alerts}
        except json.JSONDecodeError:
            pass

    # F1/F4/F5: [iso] rest  或  iso rest
    iso = None
    rest = line
    m = re.match(r'^\[([^\]]+)\]\s+(.*)$', line)
    if m:
        iso = m.group(1)
        rest = m.group(2)
    else:
        # Try bare ISO at start
        m2 = re.match(r'^(\d{4}-\d{2}-\d{2}T[\d:.\-+Z]+)\s+(.*)$', line)
        if m2:
            iso = m2.group(1)
            rest = m2.group(2)

    if not iso:
        return None

    # F2: iso\ttype\t[json|rest...]  (tab-separated, no brackets)
    if '\t' in rest:
        parts = rest.split('\t')
        if len(parts) >= 2:
            # 识别 parts[0] 是不是 LEVEL (CRIT/WARN/INFO/ERROR)
            lvl_idx = -1
            if parts[0].strip().upper() in ('CRIT', 'WARN', 'INFO', 'ERROR'):
                lvl_idx = 0
            lvl = 'warn'
            if lvl_idx == 0:
                lvl_raw = parts[0].strip().lower()
                if lvl_raw == 'error':
                    lvl_raw = 'crit'
                if lvl_raw in ('crit', 'warn', 'info'):
                    lvl = lvl_raw
                t_name = parts[1].strip() if len(parts) >= 2 else '_raw'
            else:
                t_name = parts[0].strip()
            # 优先尝试解析最后一个 tab 段为 json
            j_txt = parts[-1].strip()
            type_from_json = None
            if j_txt.startswith('{') and j_txt.endswith('}'):
                try:
                    j = json.loads(j_txt)
                    lvl_j = (j.get('level') or j.get('severity') or '').lower()
                    if lvl_j in ('crit', 'warn', 'info'):
                        lvl = lvl_j
                    type_from_json = j.get('type')
                except json.JSONDecodeError:
                    pass
            actual_type = type_from_json or t_name
            msg = rest[:200]
            return {
                'ts': iso, 'level': lvl, 'type': actual_type,
                'msg': msg, 'raw': line,
            }

    # F1/F4/F5: iso LEVEL msg
    m3 = re.match(r'^(CRIT|WARN|INFO|ERROR)\s+(.*)$', rest, re.IGNORECASE)
    if m3:
        lvl = m3.group(1).lower()
        if lvl == 'error':
            lvl = 'crit'
        msg_text = m3.group(2)
        # 智能提取 type: msg 第一段 (到空格/冒号/中文逗号)
        type_guess = None
        # 冒号后通常是 description, 前面是 type-like 名
        # 例: "provider_timeout 归因 142" → "provider_timeout"
        # 例: "pi_prompt: pi_prompt: only 1 traces" → "pi_prompt"
        # 例: "test_p21_master_acceptance.py: rc=-1 passed=0/0" → "test_p21_master_acceptance.py"
        m_t = re.match(r'^([a-zA-Z_][\w\.\-]*)\s*[:：\s]', msg_text)
        if m_t:
            candidate = m_t.group(1)
            # 过滤掉完全是一般词的: "test", "passed" 等
            if candidate.lower() not in ('overall', 'test', 'msg', 'alert', 'anomaly', 'cron'):
                type_guess = candidate
        return {
            'ts': iso, 'level': lvl,
            'type': type_guess or '_msg',
            'msg': msg_text[:200], 'raw': line,
        }

    # overall= 行 (整体)
    m4 = re.match(r'^(overall=\w+(?:\s+n_alerts=\d+)?)\s*$', rest)
    if m4:
        return {'ts': iso, 'level': 'info', 'type': 'overall', 'msg': m4.group(1), 'raw': line}

    # "<name> overall=<value>" 模式: name 取为 type (daily_health / master_acceptance 等)
    m5 = re.match(r'^(?P<name>[a-zA-Z_][\w\-]*)\s+overall=\w+', rest)
    if m5:
        return {'ts': iso, 'level': 'info', 'type': m5.group('name'),
                'msg': rest[:200], 'raw': line}

    # 默认
    return {'ts': iso, 'level': 'info', 'type': '_raw', 'msg': rest[:200], 'raw': line}


def scan_log(path: Path) -> list:
    """扫单个 alerts.log → 解析后的 alert list (含 source)"""
    source = path.parent.name
    out = []
    try:
        # 只读最近 50KB 防止巨文件 OOM
        size = path.stat().st_size
        if size > 200_000:
            with open(path, 'rb') as f:
                f.seek(-200_000, 2)
                buf = f.read().decode('utf-8', errors='replace')
                text = buf.split('\n', 1)[-1] if '\n' in buf else buf
        else:
            text = path.read_text(errors='replace')
        for line in text.splitlines():
            parsed = parse_line(line)
            if parsed is None:
                continue
            if parsed.get('multi'):
                for a in parsed['alerts']:
                    a['source'] = source
                    out.append(a)
            else:
                parsed['source'] = source
                out.append(parsed)
    except (OSError, IOError) as e:
        pass
    return out


def aggregate(window_min: int = 60) -> dict:
    """聚合所有 alerts, 返回按 source/level/type/critical 分组"""
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=window_min)

    by_source = defaultdict(lambda: {
        'total': 0, 'in_window': 0, 'levels': Counter(), 'types': Counter(),
        'last_ts': None,
    })
    by_level = Counter()
    by_type = Counter()
    by_type_real = Counter()  # 过滤 meta types
    top_alerts_in_window = Counter()
    recent_crits = []

    log_paths = sorted(glob.glob(str(LOGS / "*" / "alerts.log")))
    for p in log_paths:
        alerts = scan_log(Path(p))
        for a in alerts:
            t = _try_parse_ts(a['ts'])
            ts_norm = a['ts']
            in_window = False
            if t:
                # 缺 tz 视为 UTC
                if t.tzinfo is None:
                    t = t.replace(tzinfo=dt.timezone.utc)
                ts_norm = t.isoformat()
                if t >= cutoff:
                    in_window = True

            src = a['source']
            s = by_source[src]
            s['total'] += 1
            lvl = a['level'] if a['level'] in LEVELS else 'unknown'
            tp = a['type']
            s['levels'][lvl] += 1
            s['types'][tp] += 1
            if s['last_ts'] is None or ts_norm > s['last_ts']:
                s['last_ts'] = ts_norm

            if in_window:
                s['in_window'] += 1
                by_level[lvl] += 1
                by_type[tp] += 1
                if tp not in META_TYPES:
                    by_type_real[tp] += 1
                if lvl == 'crit':
                    top_alerts_in_window[tp] += 1
                    if len(recent_crits) < 20:
                        recent_crits.append({
                            'ts': ts_norm,
                            'source': src,
                            'type': tp,
                            'msg': a['msg'][:150],
                        })

    # 整理 source dict (Counter → dict)
    sources_clean = {}
    for src, s in by_source.items():
        sources_clean[src] = {
            'total': s['total'],
            'in_window': s['in_window'],
            'last_ts': s['last_ts'],
            'levels': dict(s['levels']),
            'top_type': (s['types'].most_common(1)[0] if s['types'] else ('_none', 0)),
        }

    return {
        'window_min': window_min,
        'sources': sources_clean,
        'by_level': dict(by_level),
        'by_type': dict(by_type),
        'by_type_real': dict(by_type_real),  # 过滤掉 _msg/_raw/overall/WARN 等元类型
        'top_in_window': top_alerts_in_window.most_common(10),
        'recent_crits': recent_crits,
        'n_sources_scanned': len(log_paths),
        'n_alerts_total': sum(s['total'] for s in by_source.values()),
        'n_alerts_in_window': sum(by_level.values()),
    }


def render_md(snap: dict) -> str:
    lines = []
    lines.append(f"# Alerts Unified — {snap['window_min']}m window")
    lines.append(f"扫描 {snap['n_sources_scanned']} 个 alerts.log (总 {snap['n_alerts_total']} 条, 窗口内 {snap['n_alerts_in_window']})")
    lines.append("")
    crit = snap['by_level'].get('crit', 0)
    warn = snap['by_level'].get('warn', 0)
    if crit > 0:
        lines.append(f"⚠️  **{crit} CRIT** + {warn} WARN in window")
    elif warn > 0:
        lines.append(f"⚠️ {warn} WARN in window")
    else:
        lines.append("✅ Clean")
    lines.append("")
    lines.append("## Sources (top 10 by in-window)")
    lines.append("| source | total | in_window | top_type | last_ts |")
    lines.append("|---|---|---|---|---|")
    sorted_src = sorted(snap['sources'].items(), key=lambda x: -x[1]['in_window'])
    for src, s in sorted_src[:10]:
        tt = s['top_type']
        tt_str = f"{tt[0]}({tt[1]})" if tt[1] > 0 else '-'
        last = (s['last_ts'] or '-')[:19]
        lines.append(f"| {src} | {s['total']} | {s['in_window']} | {tt_str} | {last} |")
    lines.append("")
    if snap.get('by_type_real'):
        lines.append("## Top alert types in window (real)")
        for tp, n in Counter(snap['by_type_real']).most_common(8):
            lines.append(f"- `{tp}` × {n}")
    if snap['recent_crits']:
        lines.append("")
        lines.append("## Recent CRITs")
        for c in snap['recent_crits'][:5]:
            lines.append(f"- [{c['ts'][:19]}] {c['source']}: {c['type']} — {c['msg'][:80]}")
    return "\n".join(lines) + "\n"


def self_test() -> int:
    """minimal self-test"""
    cases = [
        # F1
        "[2026-08-04T01:23:45+00:00] WARN test_pipe: hit_rate_drop",
        # F2
        "2026-08-04T01:23:45+00:00\thits_silence\ttest_pipe\t{\"type\":\"hits_silence\",\"recent\":0}",
        # F4 (no brackets, +08:00)
        "2026-08-04T09:00:01+08:00 CRIT provider_health stale: 30m old",
        # F3 (p7_monitor)
        '2026-08-04T01:26:33Z algorithm-telegram-bot.service 1 alerts: [{"type":"memcg_warn","memcg_mb":5042,"threshold":4500}]',
        # F5 (no level prefix)
        "2026-08-04T01:00:00+00:00 daily_health overall=ok",
    ]
    rc = 0
    expected_levels = ['warn', 'warn', 'crit', 'warn', 'info']
    for line, exp in zip(cases, expected_levels):
        p = parse_line(line)
        if p is None:
            print(f"  ❌ parse failed: {line[:50]}")
            rc = 1
            continue
        if p.get('multi'):
            lvl = p['alerts'][0]['level']
        else:
            lvl = p['level']
        if lvl != exp:
            print(f"  ❌ level mismatch: {line[:40]} → {lvl} (expected {exp})")
            rc = 1
        else:
            print(f"  ✅ parsed [{exp}]: {line[:50]}...")
    return rc


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--self-test', action='store_true')
    ap.add_argument('--window-min', type=int, default=60)
    args = ap.parse_args()

    if args.self_test:
        rc = self_test()
        print(f"Self-test rc={rc}")
        return rc

    AGG_DIR.mkdir(parents=True, exist_ok=True)
    DATA.mkdir(parents=True, exist_ok=True)

    snap = aggregate(window_min=args.window_min)
    snap['ts'] = time.time()
    snap['iso'] = dt.datetime.now(dt.timezone.utc).isoformat()
    snap['schema_version'] = 1

    LAST_JSON.write_text(json.dumps(snap, indent=2, ensure_ascii=False))
    LAST_MD.write_text(render_md(snap))

    # 日归档
    today = dt.date.today().isoformat()
    arch = AGG_DIR / f"agg_{today}.json"
    arch.write_text(json.dumps(snap, indent=2, ensure_ascii=False))

    crit = snap['by_level'].get('crit', 0)
    warn = snap['by_level'].get('warn', 0)
    if crit > 0:
        rc = 2
    elif warn > 0:
        rc = 1
    else:
        rc = 0

    print(f"[{snap['iso']}] alerts_unified window={args.window_min}m "
          f"sources={snap['n_sources_scanned']} "
          f"in_window={snap['n_alerts_in_window']} "
          f"crit={crit} warn={warn} → rc={rc}")
    return rc


if __name__ == "__main__":
    sys.exit(main())