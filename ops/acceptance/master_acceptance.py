#!/usr/bin/env python3
"""
P21: master_acceptance.py
Master Acceptance Runner — 一键跑所有 test scripts + 输出 merged final report

输入:  /root/scripts/test_p*.py (自动发现)
输出:  /root/data/master_acceptance.last.json
       /root/data/master_acceptance.last.md  (人类可读最终报告)
       /root/logs/master_acceptance/run_<TIMESTAMP>.log
       /root/logs/master_acceptance/alerts.log

设计:
  - 自动发现 test_p*.py (排除 self_test)
  - 顺序跑 (并发会让 hermes 压力上升,串行安全)
  - 每个 test 超时 120s
  - 汇总成 master JSON + Markdown
  - 关键 finding 提取

退出码:
  0 = 全过
  1 = 部分失败
  2 = 多数失败
"""
import os
import re
import sys
import json
import time
import glob
import argparse
import datetime as dt
import subprocess
from pathlib import Path
from collections import OrderedDict

ROOT = Path("/root")
SCRIPTS = ROOT / "scripts"
LAST_META = ROOT / "data" / "master_acceptance.last.json"
LAST_MD = ROOT / "data" / "master_acceptance.last.md"
LOG_DIR = ROOT / "logs" / "master_acceptance"
ALERTS_LOG = LOG_DIR / "alerts.log"

TEST_TIMEOUT_S = int(os.environ.get("P21_TEST_TIMEOUT", "120"))


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat()


# Master acceptance runner 自身需要从发现中排除, 防止递归调用超时
SELF_SCRIPT = Path(__file__).name


def discover_tests():
    """自动发现 test_p*.py (排除 master_acceptance 自身 + 任何 _master_acceptance.py)"""
    patterns = [SCRIPTS / "test_p*.py"]
    found = set()
    for p in patterns:
        for f in sorted(p.parent.glob(p.name)):
            # 排除 master_acceptance 自身 + 同名 *_master_acceptance.py (防止递归)
            if f.name == SELF_SCRIPT or f.stem.endswith("_master_acceptance"):
                continue
            found.add(f)
    return sorted(found)


def run_test(script_path):
    """跑单个 test, 返回 (rc, stdout_summary, passed, total)"""
    started = time.time()
    try:
        result = subprocess.run(
            ["python3", str(script_path)],
            capture_output=True, text=True, timeout=TEST_TIMEOUT_S,
        )
        elapsed = round(time.time() - started, 2)
        out = result.stdout
        # 提取 PASS N/N 或 PASS: N/M
        summary_match = re.search(r'(?:PASS|Summary):?\s*(\d+)\s*/\s*(\d+)', out)
        summary = (int(summary_match.group(1)), int(summary_match.group(2))) if summary_match else (0, 0)
        return {
            "name": script_path.name,
            "rc": result.returncode,
            "passed": summary[0],
            "total": summary[1],
            "elapsed_s": elapsed,
            "ok": result.returncode == 0 and summary[0] == summary[1] and summary[1] > 0,
            "stdout_tail": out[-300:] if result.returncode != 0 else "",
        }
    except subprocess.TimeoutExpired:
        return {
            "name": script_path.name,
            "rc": -1,
            "passed": 0,
            "total": 0,
            "elapsed_s": TEST_TIMEOUT_S,
            "ok": False,
            "error": "timeout",
        }
    except Exception as e:
        return {
            "name": script_path.name,
            "rc": -1,
            "passed": 0,
            "total": 0,
            "elapsed_s": 0,
            "ok": False,
            "error": str(e)[:200],
        }


def build_alerts(results):
    alerts = []
    failed = [r for r in results if not r["ok"]]
    if failed:
        for r in failed:
            alerts.append({
                "level": "warn",
                "msg": f"{r['name']}: rc={r['rc']} passed={r['passed']}/{r['total']}",
            })
    return alerts


def verdict_from_alerts(alerts):
    return "ok" if not alerts else "warn"


def render_markdown(snap):
    lines = []
    lines.append(f"# Master Acceptance Report — {snap['today_date']}")
    lines.append("")
    lines.append(f"**状态**: {snap['verdict'].upper()}")
    lines.append(f"**生成时间**: {snap['iso']}")
    lines.append(f"**总耗时**: {snap['total_elapsed_s']}s")
    lines.append("")

    n_pass = sum(1 for r in snap["results"] if r["ok"])
    n_total = len(snap["results"])
    total_asserts = sum(r["passed"] for r in snap["results"])
    total_asserts_all = sum(r["total"] for r in snap["results"])

    lines.append(f"## 概览")
    lines.append("")
    lines.append(f"- Tests 通过: {n_pass}/{n_total}")
    lines.append(f"- 断言累计: {total_asserts}/{total_asserts_all}")
    lines.append("")

    lines.append("## Phase 详情")
    lines.append("")
    lines.append("| Test Script | 状态 | 断言 | 耗时 |")
    lines.append("|---|---|---|---|")
    for r in snap["results"]:
        status = "✅" if r["ok"] else "❌"
        elapsed_str = f"{r['elapsed_s']}s"
        passed_str = f"{r['passed']}/{r['total']}"
        lines.append(f"| {r['name']} | {status} | {passed_str} | {elapsed_str} |")
    lines.append("")

    if snap.get("alerts"):
        lines.append("## 告警")
        lines.append("")
        for a in snap["alerts"]:
            lines.append(f"- ⚠️ **{a['level'].upper()}**: {a['msg']}")
        lines.append("")

    if snap.get("key_findings"):
        lines.append("## Key Findings (累积)")
        lines.append("")
        for kf in snap["key_findings"]:
            lines.append(f"- **{kf['phase']}**: {kf['finding']}")
        lines.append("")

    lines.append(f"---")
    lines.append(f"Generated by master_acceptance.py · {n_total} tests · {total_asserts}/{total_asserts_all} 断言")
    return "\n".join(lines)


def collect_key_findings():
    """从所有 acceptance_report.json 中提取 key_finding / summary"""
    findings = []
    for f in sorted((ROOT / "data").glob("p*_acceptance_report.json")):
        try:
            d = json.loads(f.read_text())
            phase = d.get("phase", f.stem)
            finding = d.get("key_finding") or d.get("summary", "n/a")
            findings.append({"phase": phase, "finding": finding[:300]})
        except json.JSONDecodeError:
            pass
    return findings


def self_test():
    print("=== Self-test: master_acceptance ===")
    # Mock with simple test scripts
    import tempfile
    tf_dir = Path(tempfile.mkdtemp())
    test1 = tf_dir / "test_pA.py"
    test1.write_text("import sys\nsys.exit(0)\n")
    test2 = tf_dir / "test_pB.py"
    test2.write_text("import sys\nsys.exit(1)\n")
    # Test discovery via glob
    found = list(tf_dir.glob("test_p*.py"))
    assert len(found) == 2
    print(f"  ✅ discovery: {len(found)} tests found")
    import shutil
    shutil.rmtree(tf_dir)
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

    timestamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    run_log = LOG_DIR / f"run_{timestamp}.log"

    today = dt.date.today().isoformat()
    tests = discover_tests()

    log_lines = [f"=== master_acceptance {now_iso()} ==="]
    log_lines.append(f"Found {len(tests)} tests")
    run_log.write_text("\n".join(log_lines) + "\n")

    # 顺序跑所有 test
    started = time.time()
    results = []
    for i, t in enumerate(tests, 1):
        with open(run_log, "a") as lf:
            lf.write(f"\n--- [{i}/{len(tests)}] {t.name} ---\n")
        r = run_test(t)
        results.append(r)
        with open(run_log, "a") as lf:
            lf.write(f"rc={r['rc']} passed={r['passed']}/{r['total']} ok={r['ok']} elapsed={r['elapsed_s']}s\n")
            if not r["ok"] and r.get("stdout_tail"):
                lf.write(f"--- stdout_tail ---\n{r['stdout_tail']}\n")

    total_elapsed = round(time.time() - started, 2)

    snap = {
        "schema_version": 1,
        "ts": time.time(),
        "iso": now_iso(),
        "today_date": today,
        "verdict": "ok",
        "total_elapsed_s": total_elapsed,
        "n_tests": len(tests),
        "n_passed": sum(1 for r in results if r["ok"]),
        "total_asserts": sum(r["passed"] for r in results),
        "total_asserts_all": sum(r["total"] for r in results),
        "results": results,
        "key_findings": collect_key_findings(),
        "thresholds": {"timeout_s": TEST_TIMEOUT_S},
    }
    snap["alerts"] = build_alerts(results)
    snap["verdict"] = verdict_from_alerts(snap["alerts"])

    if not args.no_write:
        LAST_META.write_text(json.dumps(snap, indent=2, ensure_ascii=False))
        LAST_MD.write_text(render_markdown(snap))
        if snap["alerts"]:
            with open(ALERTS_LOG, "a") as f:
                f.write(f"[{now_iso()}] overall={snap['verdict']} n_alerts={len(snap['alerts'])}\n")
                for a in snap["alerts"]:
                    f.write(f"[{now_iso()}] {a['level'].upper()} {a['msg']}\n")

    print(f"verdict={snap['verdict']} tests={snap['n_passed']}/{snap['n_tests']} "
          f"asserts={snap['total_asserts']}/{snap['total_asserts_all']} elapsed={total_elapsed}s")
    for r in results:
        if r["ok"]:
            print(f"  ✅ {r['name']}: {r['passed']}/{r['total']} ({r['elapsed_s']}s)")
        else:
            print(f"  ❌ {r['name']}: rc={r['rc']} {r.get('error', '')}")

    return 0 if snap["verdict"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
