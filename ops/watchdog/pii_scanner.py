#!/usr/bin/env python3
"""
P20-T2: pii_scanner.py
SQLite 内容 PII 扫描 — 通过正则检测 observations 等 TEXT 字段中的潜在敏感信息

输入:  /root/data/context_memory.db (默认)
       /root/data/algorithm_traces.jsonl (附加 — message_preview)
输出:  /root/data/pii_scan.last.json
       /root/logs/pii_scan/scan_<YYYY-MM-DD>.json
       /root/logs/pii_scan/scan_<YYYY-MM-DD>.md
       /root/logs/pii_scan/alerts.log

设计:
  - 只读 sqlite (PRAGMA query_only)
  - 抽样: 默认前 N=10000 行 (避免慢)
  - 正则模式: email / phone / path / token-like / URL

阈值:
  - PII_RATE_WARN_PCT = 5 (扫描行中含 PII 行的比例)
  - PII_RATE_CRIT_PCT = 20
  - TOKEN_LIKE_WARN = 5 (高风险 token-like 段)
"""
import os
import re
import sys
import json
import time
import sqlite3
import argparse
import datetime as dt
from pathlib import Path
from collections import Counter

ROOT = Path("/root")
DB_PATH = ROOT / "data" / "context_memory.db"
TRACE_JSONL = ROOT / "data" / "algorithm_traces.jsonl"
LAST_META = ROOT / "data" / "pii_scan.last.json"
LOG_DIR = ROOT / "logs" / "pii_scan"
ALERTS_LOG = LOG_DIR / "alerts.log"

SAMPLE_LIMIT = int(os.environ.get("P20_SAMPLE_LIMIT", "10000"))
PII_RATE_WARN_PCT = float(os.environ.get("P20_PII_RATE_WARN", "5.0"))
PII_RATE_CRIT_PCT = float(os.environ.get("P20_PII_RATE_CRIT", "20.0"))
TOKEN_LIKE_WARN = int(os.environ.get("P20_TOKEN_LIKE_WARN", "5"))

# PII 正则 (常见类型)
PII_PATTERNS = {
    "email": re.compile(r'\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b'),
    "phone_cn": re.compile(r'\b1[3-9]\d{9}\b'),
    "phone_intl": re.compile(r'\+\d{1,3}[\s\-]?\d{6,12}'),
    "url_http": re.compile(r'https?://[\w\-./?=&%#]+'),
    "path_etc": re.compile(r'(?:/etc/|/var/|/root/|/tmp/)\S+'),
    "token_like": re.compile(r'\b(?:token|api_?key|secret|passwd?)[=:\s]+[\w\-]{16,}', re.I),
    "ip_addr": re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b'),
    "jwt_like": re.compile(r'\beyJ[\w\-_]+\.[\w\-_]+\.[\w\-_]+'),
    "credit_card_like": re.compile(r'\b(?:\d[ \-]?){13,16}\b'),
    "chat_id_like": re.compile(r'\bchat_id[=:\s]+\d{6,}'),
}


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def scan_text(text):
    """在单条文本中检测 PII"""
    if not text:
        return {}
    matches = {}
    for ptype, pattern in PII_PATTERNS.items():
        found = pattern.findall(str(text))
        if found:
            unique_count = len(set(found))
            if unique_count > 0:
                matches[ptype] = {
                    "raw_count": len(found),
                    "unique_count": unique_count,
                    "samples": list(set(found))[:3],
                }
    return matches


def scan_db(db_path, table="observations", text_col="content", limit=SAMPLE_LIMIT):
    """扫描 db 一张表的 TEXT 列"""
    if not db_path.exists():
        return {"error": "missing"}
    try:
        uri = f"file:{db_path}?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=10)
        n_total = con.execute(f"SELECT COUNT(*) FROM [{table}]").fetchone()[0]
        rows = con.execute(f"SELECT [{text_col}] FROM [{table}] LIMIT {limit}").fetchall()
        con.close()
    except Exception as e:
        return {"error": str(e)[:200]}

    n_pii_rows = 0
    pii_type_rows = Counter()
    pii_type_total = Counter()
    n_scanned = 0

    for (text,) in rows:
        if text is None:
            continue
        n_scanned += 1
        matches = scan_text(text)
        if matches:
            n_pii_rows += 1
            for ptype in matches:
                pii_type_rows[ptype] += 1
                pii_type_total[ptype] += matches[ptype]["raw_count"]

    return {
        "table": table,
        "text_col": text_col,
        "n_total": n_total,
        "n_scanned": n_scanned,
        "n_pii_rows": n_pii_rows,
        "pii_rate_pct": round(n_pii_rows / n_scanned * 100, 2) if n_scanned > 0 else 0,
        "pii_type_rows": dict(pii_type_rows),
        "pii_type_total": dict(pii_type_total),
    }


def scan_traces_jsonl(jsonl_path, limit=SAMPLE_LIMIT):
    """扫描 algorithm_traces.jsonl 的 message_preview 字段"""
    if not jsonl_path.exists():
        return {"error": "missing"}

    n_total = 0
    n_pii_rows = 0
    pii_type_rows = Counter()
    pii_type_total = Counter()

    with open(jsonl_path) as f:
        for line in f:
            if n_total >= limit:
                break
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            n_total += 1
            # 主要扫 message_preview;reasoning;channel;user_id
            text_to_scan = (d.get("message_preview", "") or "") + " " + (d.get("reasoning", "") or "")
            matches = scan_text(text_to_scan)
            if matches:
                n_pii_rows += 1
                for ptype in matches:
                    pii_type_rows[ptype] += 1
                    pii_type_total[ptype] += matches[ptype]["raw_count"]

    return {
        "file": str(jsonl_path),
        "n_scanned": n_total,
        "n_pii_rows": n_pii_rows,
        "pii_rate_pct": round(n_pii_rows / n_total * 100, 2) if n_total > 0 else 0,
        "pii_type_rows": dict(pii_type_rows),
        "pii_type_total": dict(pii_type_total),
    }


def build_alerts(snap):
    alerts = []
    db_scan = snap.get("db_scan", {})
    jsonl_scan = snap.get("jsonl_scan", {})

    if not db_scan.get("error"):
        rate = db_scan.get("pii_rate_pct", 0)
        n_pii = db_scan.get("n_pii_rows", 0)
        if rate >= PII_RATE_CRIT_PCT:
            alerts.append({"level": "crit", "msg": f"context_memory.db PII rate {rate}% >= {PII_RATE_CRIT_PCT}% ({n_pii} rows)"})
        elif rate >= PII_RATE_WARN_PCT:
            alerts.append({"level": "warn", "msg": f"context_memory.db PII rate {rate}% >= {PII_RATE_WARN_PCT}% ({n_pii} rows)"})

        # 高风险 token-like
        token_n = db_scan.get("pii_type_rows", {}).get("token_like", 0)
        if token_n >= TOKEN_LIKE_WARN:
            alerts.append({"level": "crit", "msg": f"DB has {token_n} token-like rows (potential secrets)"})
        elif token_n > 0:
            alerts.append({"level": "warn", "msg": f"DB has {token_n} token-like rows"})

    if not jsonl_scan.get("error"):
        rate = jsonl_scan.get("pii_rate_pct", 0)
        n_pii = jsonl_scan.get("n_pii_rows", 0)
        if rate >= PII_RATE_CRIT_PCT:
            alerts.append({"level": "crit", "msg": f"traces.jsonl PII rate {rate}% >= {PII_RATE_CRIT_PCT}% ({n_pii} messages)"})
        elif rate >= PII_RATE_WARN_PCT:
            alerts.append({"level": "warn", "msg": f"traces.jsonl PII rate {rate}% >= {PII_RATE_WARN_PCT}% ({n_pii} messages)"})

    return alerts


def verdict_from_alerts(alerts):
    levels = {a["level"] for a in alerts}
    if "crit" in levels: return "crit"
    if "warn" in levels: return "warn"
    return "ok"


def render_markdown(snap):
    lines = []
    lines.append(f"# PII Scanner Report — {snap['today_date']}")
    lines.append("")
    lines.append(f"**状态**: {snap['verdict'].upper()}")
    lines.append(f"**生成时间**: {snap['iso']}")
    lines.append("")

    db_scan = snap.get("db_scan", {})
    if not db_scan.get("error"):
        lines.append(f"## context_memory.db (sample {db_scan['n_scanned']}/{db_scan['n_total']})")
        lines.append("")
        lines.append(f"- PII rows: {db_scan['n_pii_rows']} ({db_scan['pii_rate_pct']}%)")
        lines.append("- 类型分布:")
        for ptype, count in sorted(db_scan.get("pii_type_rows", {}).items(), key=lambda x: -x[1]):
            total = db_scan.get("pii_type_total", {}).get(ptype, count)
            lines.append(f"  - `{ptype}`: {count} 行 (总 {total} matches)")
        lines.append("")

    jsonl_scan = snap.get("jsonl_scan", {})
    if not jsonl_scan.get("error"):
        lines.append(f"## algorithm_traces.jsonl (sample {jsonl_scan['n_scanned']})")
        lines.append("")
        lines.append(f"- PII rows: {jsonl_scan['n_pii_rows']} ({jsonl_scan['pii_rate_pct']}%)")
        for ptype, count in sorted(jsonl_scan.get("pii_type_rows", {}).items(), key=lambda x: -x[1]):
            total = jsonl_scan.get("pii_type_total", {}).get(ptype, count)
            lines.append(f"  - `{ptype}`: {count} 行 (总 {total} matches)")
        lines.append("")

    if snap.get("alerts"):
        lines.append("## 告警")
        lines.append("")
        for a in snap["alerts"]:
            emoji = "🔴" if a["level"] == "crit" else "🟡"
            lines.append(f"- {emoji} **{a['level'].upper()}**: {a['msg']}")
        lines.append("")
    return "\n".join(lines)


def self_test():
    print("=== Self-test: pii_scanner ===")
    # Test scan_text
    text1 = "Contact user@example.com or visit https://example.com/api?id=123 or api_key=abcd1234abcd1234abcd1234"
    matches = scan_text(text1)
    assert "email" in matches, f"expected email in {matches}"
    assert "url_http" in matches, f"expected url_http in {matches}"
    assert "token_like" in matches, f"expected token_like in {matches}"
    print(f"  ✅ scan_text_patterns: email/url_http/token_like detected")

    # Test scan_traces_jsonl with mock jsonl
    import tempfile
    tf = tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False)
    tf.write(b'{"message_preview": "my email is alice@example.com please call"}\n')
    tf.write(b'{"message_preview": "hello world"}\n')
    tf.write(b'{"message_preview": "checkout https://secret.com for tokens"}\n')
    tf.close()
    result = scan_traces_jsonl(Path(tf.name), limit=1000)
    assert result["n_pii_rows"] == 2, f"expected 2 pii rows, got {result['n_pii_rows']}"
    assert result["pii_type_rows"].get("email") == 1, f"expected 1 email row"
    print(f"  ✅ jsonl_scan: pii_rows={result['n_pii_rows']} types={list(result['pii_type_rows'].keys())}")
    Path(tf.name).unlink()
    print("=== Self-test rc=0 ===")
    return 0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--no-write", action="store_true")
    args = p.parse_args()

    if args.self_test:
        return self_test()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    ALERTS_LOG.parent.mkdir(parents=True, exist_ok=True)

    today = dt.date.today().isoformat()
    db_scan = scan_db(DB_PATH)
    jsonl_scan = scan_traces_jsonl(TRACE_JSONL)

    snap = {
        "schema_version": 1,
        "ts": time.time(),
        "iso": now_iso(),
        "today_date": today,
        "verdict": "ok",
        "db_scan": db_scan,
        "jsonl_scan": jsonl_scan,
        "thresholds": {
            "sample_limit": SAMPLE_LIMIT,
            "pii_rate_warn_pct": PII_RATE_WARN_PCT,
            "pii_rate_crit_pct": PII_RATE_CRIT_PCT,
            "token_like_warn": TOKEN_LIKE_WARN,
        },
    }
    snap["alerts"] = build_alerts(snap)
    snap["verdict"] = verdict_from_alerts(snap["alerts"])

    if not args.no_write:
        LAST_META.write_text(json.dumps(snap, indent=2, ensure_ascii=False))
        (LOG_DIR / f"scan_{today}.json").write_text(json.dumps(snap, indent=2, ensure_ascii=False))
        (LOG_DIR / f"scan_{today}.md").write_text(render_markdown(snap))

        if snap["alerts"]:
            with open(ALERTS_LOG, "a") as f:
                f.write(f"[{now_iso()}] overall={snap['verdict']} n_alerts={len(snap['alerts'])}\n")
                for a in snap["alerts"]:
                    f.write(f"[{now_iso()}] {a['level'].upper()} {a['msg']}\n")

    print(f"verdict={snap['verdict']}")
    if not db_scan.get("error"):
        print(f"  context_memory.db: scanned={db_scan['n_scanned']}/{db_scan['n_total']} "
              f"pii_rows={db_scan['n_pii_rows']} ({db_scan['pii_rate_pct']}%)")
    if not jsonl_scan.get("error"):
        print(f"  traces.jsonl: scanned={jsonl_scan['n_scanned']} "
              f"pii_rows={jsonl_scan['n_pii_rows']} ({jsonl_scan['pii_rate_pct']}%)")
    if snap["alerts"]:
        for a in snap["alerts"][:5]:
            print(f"  {a['level'].upper()}: {a['msg']}")

    if snap["verdict"] == "crit": return 2
    if snap["verdict"] == "warn": return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
