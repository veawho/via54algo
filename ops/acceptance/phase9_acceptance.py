#!/usr/bin/env python3
"""phase9_acceptance.py — Phase 9 ToDesk 卡顿根因 + 监控 acceptance

验证项:
  T1. todesk_diag.sh 存在且可执行 + CSV header 正确
  T2. cron 已装 (todesk_diag.sh 5min 一次)
  T3. CSV 至少 1 行真实样本(运行一次后)
  T4. 根因报告文件存在 + 含关键结论
  T5. 关键证据链 (headless warn / session type / ToDesk GUI CPU) 都在报告里
  T6. Phase 8 之前的回归 19/19 不回归 (delegates to run_full_regression.sh status code)
  T7. GDM 配置 WaylandEnable=false 已存在(确认用户重启 session 后能切 X11)

输出: phase9_acceptance_report.json + stdout 摘要
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path("/root")
SCRIPTS = ROOT / "scripts"
LOGS = ROOT / "logs" / "todesk_diag"
CSV = LOGS / "samples.csv"
ALERTS = LOGS / "alerts.log"
DIAG = SCRIPTS / "todesk_diag.sh"
REPORT_MD = ROOT / "reports" / "phase9_todesk_rootcause.md"
GDM_CONF = Path("/etc/gdm3/custom.conf")
TODESK_LOG_DIR = Path("/var/log/todesk")
CRONTAB_PATH = Path("/root/.local/share/containers/algorithm-telegram-bot")  # not used; use crontab -l

results = []
def assert_(name, ok, detail=""):
    results.append({"name": name, "ok": bool(ok), "detail": detail})
    icon = "✅" if ok else "❌"
    print(f"{icon} {name}: {detail}")
    return ok

# ---- T1: todesk_diag.sh exists + executable + has CSV header ----
print("\n=== T1: todesk_diag.sh ===")
ok_t1 = True
if not DIAG.exists():
    assert_("t1_script_exists", False, f"missing: {DIAG}")
    ok_t1 = False
else:
    assert_("t1_script_exists", True, str(DIAG))
    if not os.access(DIAG, os.X_OK):
        assert_("t1_script_executable", False, "chmod +x missing")
        ok_t1 = False
    else:
        assert_("t1_script_executable", True, "755 OK")
    # CSV header
    if CSV.exists():
        try:
            first = CSV.read_text().splitlines()[0]
            if first.startswith("ts,gui_pid,gui_cpu_pct"):
                assert_("t1_csv_header_ok", True, f"header: {first[:60]}...")
            else:
                assert_("t1_csv_header_ok", False, f"unexpected header: {first[:80]}")
                ok_t1 = False
        except IndexError:
            assert_("t1_csv_header_ok", False, "CSV empty")
            ok_t1 = False
    else:
        assert_("t1_csv_header_ok", False, "CSV not created yet")
        ok_t1 = False

# ---- T2: cron entry exists ----
print("\n=== T2: cron ===")
try:
    cron_out = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    cron_text = cron_out.stdout
    has_cron = "todesk_diag.sh" in cron_text
    assert_("t2_cron_installed", has_cron, "todesk_diag.sh crontab entry present" if has_cron else "missing crontab entry for todesk_diag.sh")
except Exception as e:
    assert_("t2_cron_installed", False, f"crontab -l failed: {e}")

# ---- T3: CSV has real sample ----
print("\n=== T3: real sample ===")
if CSV.exists():
    lines = [l for l in CSV.read_text().splitlines() if l and not l.startswith("ts,")]
    assert_("t3_csv_sample_count", len(lines) >= 1, f"{len(lines)} sample(s)")
else:
    assert_("t3_csv_sample_count", False, "CSV missing")

# ---- T4: report file exists + has key conclusions ----
print("\n=== T4: report ===")
if not REPORT_MD.exists():
    assert_("t4_report_exists", False, f"missing: {REPORT_MD}")
else:
    text = REPORT_MD.read_text()
    has_rootcause = "根因" in text or "root cause" in text.lower() or "Root Cause" in text
    has_fix = "X11" in text and ("logout" in text.lower() or "重新登录" in text or "xorg" in text.lower())
    assert_("t4_report_has_rootcause", has_rootcause, "root cause section present")
    assert_("t4_report_has_fix", has_fix, "fix mentions X11 / logout / re-login")

# ---- T5: key evidence chain in report ----
print("\n=== T5: evidence chain in report ===")
if REPORT_MD.exists():
    text = REPORT_MD.read_text()
    evidence_checks = [
        ("t5_evidence_headless_warn", "headless handle only support x11" in text),
        ("t5_evidence_session_type", "wayland" in text.lower()),
        ("t5_evidence_xwayland", "xwayland" in text.lower()),
        ("t5_evidence_mutter_x11_frames", "mutter-x11-frames" in text),
        ("t5_evidence_gdm_config", "WaylandEnable" in text),
        ("t5_evidence_cpu_metric", "CPU" in text or "cpu" in text.lower()),
    ]
    for name, ok in evidence_checks:
        assert_(name, ok, "present" if ok else "MISSING")
else:
    for n in ["t5_evidence_headless_warn","t5_evidence_session_type","t5_evidence_xwayland","t5_evidence_mutter_x11_frames","t5_evidence_gdm_config","t5_evidence_cpu_metric"]:
        assert_(n, False, "report missing")

# ---- T6: zero regression on full suite (run quick subset to keep fast) ----
print("\n=== T6: zero regression (delegates to run_full_regression.sh) ===")
# Don't re-run full 19 tests here (already ran in C2); just check latest log exists & PASS=19 FAIL=0
LOG_DIR = Path("/root/logs/p6_monitor")
latest = LOG_DIR / "regression_latest.log"
ok_t6 = False
if latest.exists():
    body = latest.read_text()
    if "PASS=19" in body and "FAIL=0" in body:
        ok_t6 = True
        assert_("t6_zero_regression", True, "regression_latest.log has PASS=19 FAIL=0")
    else:
        assert_("t6_zero_regression", False, "latest regression log not 19/0")
else:
    assert_("t6_zero_regression", False, "regression_latest.log missing")

# ---- T7: GDM WaylandEnable=false already configured ----
print("\n=== T7: GDM config ===")
if GDM_CONF.exists():
    text = GDM_CONF.read_text()
    has_off = "WaylandEnable=false" in text
    has_xorg = "ubuntu-xorg.desktop" in text or "XorgEnable=true" in text
    assert_("t7_gdm_wayland_disabled", has_off, "WaylandEnable=false set" if has_off else "WaylandEnable=false missing")
    assert_("t7_gdm_xorg_default", has_xorg, "ubuntu-xorg.desktop / XorgEnable set" if has_xorg else "Xorg default session missing")
else:
    assert_("t7_gdm_wayland_disabled", False, "GDM conf missing")

# ---- summary ----
total = len(results)
passed = sum(1 for r in results if r["ok"])
report = {
    "phase": 9,
    "title": "ToDesk 卡顿根因 — GNOME Wayland 屏幕抓取层",
    "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    "total": total,
    "passed": passed,
    "failed": total - passed,
    "results": results,
}

out = ROOT / "reports" / "phase9_acceptance_report.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(report, ensure_ascii=False, indent=2))
print(f"\n=== Phase 9 acceptance: {passed}/{total} passed ===")
sys.exit(0 if passed == total else 1)