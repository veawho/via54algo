#!/usr/bin/env python3
"""P10 consolidation test — captures all fixes done in this session

Covers:
  P10-T1: 8 cron'd python scripts have correct shebang (venv python, not env)
  P10-T2: All 8 scripts run OK in cron-like env (PATH=/usr/bin:/bin only)
  P10-T3: p7_monitor alerts surfaced to status_dashboard.sh
  P10-T4: alert_dedup cron entry for p7_monitor/alerts.log
  P10-T5: status_dashboard OK count is calculated (not hardcoded)
  P10-T6: All previous acceptance tests still pass (P5+P6+P7)

Total: 25 断言

运行: python3 /root/scripts/test_p10_consolidation.py
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path("/root")
SCRIPTS = ROOT / "scripts"
DASHBOARD = SCRIPTS / "status_dashboard.sh"
EXPECTED_PYTHON = "/usr/local/lib/hermes-agent/venv/bin/python3"

CRON_PY_SCRIPTS = [
    "pipeline_csv_export.py",
    "pipeline_regression_detector.py",
    "pipeline_slow_query_log.py",
    "pipeline_sla_tracker.py",
    "pipeline_throughput_analyzer.py",
    "trace_intent_distribution.py",
    "trace_anomaly_detector.py",
    "feedback_loop_health.py",
]

results = []


def assert_(name, ok, detail=""):
    results.append({"name": name, "ok": bool(ok), "detail": detail})
    icon = "✅" if ok else "❌"
    print(f"{icon} {name}: {detail}")
    return ok


def main():
    # ============================================================
    # P10-T1: All 8 cron'd python scripts use venv python shebang
    # ============================================================
    print("\n=== P10-T1: shebang verification ===")
    for script_name in CRON_PY_SCRIPTS:
        p = SCRIPTS / script_name
        if not p.exists():
            assert_(f"t1_exists_{script_name}", False, f"missing {p}")
            continue
        first_line = p.read_text().split("\n", 1)[0]
        ok = first_line == f"#!{EXPECTED_PYTHON}"
        assert_(f"t1_shebang_{script_name}", ok, first_line)

    # ============================================================
    # P10-T2: All 8 scripts run OK in cron-like env
    # ============================================================
    print("\n=== P10-T2: cron-like env execution ===")
    for script_name in CRON_PY_SCRIPTS:
        p = SCRIPTS / script_name
        if not p.exists():
            assert_(f"t2_run_{script_name}", False, "missing")
            continue
        # env -i clears env; PATH only has system bins (no venv)
        r = subprocess.run(
            ["env", "-i", "PATH=/usr/bin:/bin", str(p)],
            capture_output=True, text=True, timeout=30,
        )
        out = None
        try:
            out = json.loads(r.stdout)
        except Exception:
            pass
        ok = r.returncode == 0 and out is not None and out.get("ok") is not False
        detail = f"rc={r.returncode}"
        if out:
            detail += f" ok={out.get('ok')}"
        assert_(f"t2_run_{script_name}", ok, detail)

    # ============================================================
    # P10-T3: p7_monitor alerts surfaced to status_dashboard
    # ============================================================
    print("\n=== P10-T3: status_dashboard p7 integration ===")
    ok = DASHBOARD.exists()
    assert_("t3_dashboard_exists", ok, str(DASHBOARD))
    content = DASHBOARD.read_text()
    ok = "p7_monitor" in content or "p7_resource" in content
    assert_("t3_dashboard_checks_p7", ok, "p7 monitor referenced in dashboard")
    ok = "memcg_mb" in content
    assert_("t3_dashboard_parses_memcg", ok, "memcg_mb parsed from p7_resource.last.json")
    ok = "4500" in content
    assert_("t3_dashboard_threshold_4500", ok, "4500MB WARN threshold present")

    # ============================================================
    # P10-T4: alert_dedup cron entry for p7_monitor
    # ============================================================
    print("\n=== P10-T4: alert_dedup cron for p7_monitor ===")
    r = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    cron_text = r.stdout
    ok = "alert_dedup.sh /root/logs/p7_monitor/alerts.log" in cron_text
    assert_("t4_p7_alert_dedup_cron", ok, "present" if ok else "missing")

    # ============================================================
    # P10-T5: dashboard OK count is calculated
    # ============================================================
    print("\n=== P10-T5: dashboard OK count calculated ===")
    ok = "OK_COUNT=" in content or "OK=$((7" in content or "OK=${OK_COUNT}" in content
    # Better: ensure it computes dynamically (not literal OK=7)
    import re
    matches = re.findall(r"OK=(\\\$\(\([^)]+\)\)|\$\{?OK_COUNT\}?)", content)
    ok = bool(matches) and "OK=$((7" not in content.replace(" ", "")
    assert_("t5_ok_count_dynamic", ok, "OK count is calculated, not hardcoded 7")

    # ============================================================
    # P10-T6: Previous acceptance tests still pass (delegated)
    # ============================================================
    print("\n=== P10-T6: existing acceptance tests still green ===")
    for label, script in [
        ("p5", "test_p5_pipeline_observability.py"),
        ("p6", "test_p6_routing_quality.py"),
        ("p7", "test_p7_operational_health.py"),
    ]:
        p = SCRIPTS / script
        if not p.exists():
            assert_(f"t6_{label}_test_exists", False, f"missing {p}")
            continue
        r = subprocess.run(
            [sys.executable, str(p)],
            capture_output=True, text=True, timeout=120,
        )
        # Parse final summary line: "P5 Summary: 24/24" etc.
        summary = None
        for line in r.stdout.splitlines()[-10:]:
            if "Summary:" in line and "/" in line:
                summary = line.split("Summary:")[-1].strip()
                break
        passed_match = None
        if summary:
            import re as _re
            m = _re.search(r"(\d+)/(\d+)", summary)
            if m:
                passed_match = (int(m.group(1)), int(m.group(2)))
        ok = r.returncode == 0 and passed_match and passed_match[0] == passed_match[1]
        detail = f"summary={summary} rc={r.returncode}"
        assert_(f"t6_{label}_green", ok, detail)

    # ============================================================
    # Summary
    # ============================================================
    total = len(results)
    passed = sum(1 for r in results if r["ok"])
    print(f"\n=== P10 Summary: {passed}/{total} ===")
    report = {
        "schema_version": 1,
        "ts": __import__("time").time(),
        "total": total,
        "passed": passed,
        "results": results,
    }
    report_path = ROOT / "data" / "p10_consolidation_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"Report: {report_path}")
    sys.exit(0 if passed == total else 1)

if __name__ == "__main__":
    main()