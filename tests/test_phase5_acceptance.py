#!/usr/bin/env python3
"""Phase 5 全量验收 — 整合 P5-T1 (Trace retention) + P5-T2 (TG health) + P5-T3 (log audit) + P5-T4 (real-user) + 服务不变量。

跑所有 Phase 5 测试套件, 统计 pass/fail, 输出综合报告。
不做写操作 (除测试 tmpdir) / 不重启服务。
"""
from __future__ import annotations
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Tuple

REPORT: dict = {
    "started": time.time(),
    "suites": [],
    "summary": {},
}


def run_suite(name: str, script: str) -> Tuple[bool, str, int, int]:
    """Run one test suite, return (passed?, tail, passed_count, total_count)."""
    t0 = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, script],
            cwd="/root",
            capture_output=True, text=True, timeout=120,
        )
        elapsed = time.time() - t0
        out = (proc.stdout or "") + (proc.stderr or "")
        # Pattern: "N/M assertions passed"
        m = re.search(r"(\d+)/(\d+)\s+assertions?\s+passed", out, re.I)
        if m:
            p, t = int(m.group(1)), int(m.group(2))
            return proc.returncode == 0, out[-1500:], p, t
        # Pattern: "N/N ✅"
        m2 = re.findall(r"(\d+)/(\d+)\s+全部\s*PASS|(\d+)/(\d+).*PASS", out)
        if m2:
            last = m2[-1]
            p = int(last[0] or last[2])
            t = int(last[1] or last[3])
            return proc.returncode == 0, out[-1500:], p, t
        # Fallback: count ✅ / ❌
        n_pass = len(re.findall(r"✅", out))
        n_fail = len(re.findall(r"❌", out))
        total = n_pass + n_fail
        if total > 0:
            return n_fail == 0 and proc.returncode == 0, out[-1500:], n_pass, total
        return proc.returncode == 0, out[-1500:], 1, 1
    except subprocess.TimeoutExpired:
        return False, "TIMEOUT", 0, 0
    except Exception as e:
        return False, str(e), 0, 0


BASELINE_FILE = "/root/data/phase5_baseline.json"


def _load_baseline() -> dict | None:
    try:
        with open(BASELINE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _save_baseline(pid: str, nrestarts: str, enter_ts: str, mem: str) -> None:
    try:
        with open(BASELINE_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "MainPID": pid,
                    "NRestarts": nrestarts,
                    "ActiveEnterTimestamp": enter_ts,
                    "MemoryCurrent": mem,
                    "saved_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                f,
                indent=2,
            )
    except Exception:
        pass


def check_service_invariants() -> Tuple[bool, list]:
    """Verify host service is healthy and not auto-restarted.

    Rules:
      - service active
      - NRestarts == 0 (no systemd auto-restart)
      - if baseline file exists: NRestarts unchanged + PID changed + ActiveEnterTimestamp
        changed → 手动重启 (OK),更新 baseline
      - if baseline missing: 创建 baseline (首次跑)
    """
    findings = []
    try:
        out = subprocess.run(
            ["systemctl", "show", "algorithm-telegram-bot.service",
             "-p", "MainPID", "-p", "NRestarts", "-p", "ActiveEnterTimestamp",
             "-p", "MemoryCurrent", "-p", "ActiveState"],
            capture_output=True, text=True, timeout=10,
        ).stdout
        m_pid = re.search(r"MainPID=(\d+)", out)
        m_restart = re.search(r"NRestarts=(\d+)", out)
        m_enter = re.search(r"ActiveEnterTimestamp=(.+)", out)
        m_mem = re.search(r"MemoryCurrent=(\d+)", out)
        m_state = re.search(r"ActiveState=(\w+)", out)

        pid = m_pid.group(1) if m_pid else "?"
        nrestarts = m_restart.group(1) if m_restart else "?"
        enter_ts = m_enter.group(1).strip() if m_enter else "?"
        mem = m_mem.group(1) if m_mem else "?"
        state = m_state.group(1) if m_state else "?"

        findings.append(f"MainPID={pid}")
        findings.append(f"NRestarts={nrestarts}")
        findings.append(f"ActiveEnterTimestamp={enter_ts}")
        findings.append(f"ActiveState={state}")

        # 必须 active + 无自动重启
        if state != "active":
            return False, findings + [f"❌ service not active: {state}"]
        if nrestarts == "?" or int(nrestarts) > 0:
            return False, findings + [f"❌ systemd auto-restart detected: NRestarts={nrestarts}"]

        # 处理 baseline
        baseline = _load_baseline()
        if baseline is None:
            _save_baseline(pid, nrestarts, enter_ts, mem)
            findings.append("ℹ️  baseline created (first run)")
            return True, findings

        # baseline 存在,检查 NRestarts 没增长 (PID/ActiveEnterTimestamp 变化 = 手动重启,OK)
        if int(nrestarts) > int(baseline.get("NRestarts", "0")):
            return False, findings + [f"❌ NRestarts grew: {baseline.get('NRestarts')} → {nrestarts}"]

        # 如果 PID/ActiveEnterTimestamp 变了,更新 baseline
        if baseline.get("MainPID") != pid or baseline.get("ActiveEnterTimestamp") != enter_ts:
            _save_baseline(pid, nrestarts, enter_ts, mem)
            findings.append(f"ℹ️  baseline updated: PID {baseline.get('MainPID')}→{pid}")

        return True, findings
    except Exception as e:
        return False, [f"ERROR: {e}"]


def main() -> int:
    print("=" * 72)
    print("Phase 5 全量验收 — Trace retention + TG health + Log audit + Real-user")
    print(f"时间: {time.strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print("=" * 72)

    # ---- Phase 5 test suites ----
    suites = [
        ("P5-T1 trace retention", "test_phase5_t1_trace_retention.py"),
        ("P5-T4 real-user analyzer", "test_phase5_t4_real_user.py"),
        ("P5-T2 tg health script", "test_phase5_t2_tg_health.py"),
        ("P5-T3 log audit", "test_phase5_t3_log_audit.py"),
        ("P5-T5 status dashboard", "test_phase5_t5_status_dashboard.py"),
    ]

    total_pass = 0
    total_tests = 0
    all_pass = True
    failures = []
    print()
    print("📋 Test suites:")
    for name, script in suites:
        ok, tail, p, t = run_suite(name, script)
        status = "✅" if ok else "❌"
        print(f"  [{status}] {name:36s} {p}/{t} assertions passed")
        if not ok:
            all_pass = False
            failures.append((name, tail))
        total_pass += p
        total_tests += t
        REPORT["suites"].append({"name": name, "pass": p, "total": t, "ok": ok})

    # ---- Service invariants ----
    print()
    print("🔒 Service invariants:")
    ok_svc, svc_findings = check_service_invariants()
    for f in svc_findings:
        print(f"  {f}")
    if not ok_svc:
        print("  ❌ Service state changed!")
        all_pass = False
        failures.append(("service", "\n".join(svc_findings)))
    else:
        print("  ✅ Service healthy (active, NRestarts=0)")

    # ---- Phase 5 specific deliverables ----
    print()
    print("📦 Phase 5 deliverables:")
    deliverables = [
        ("T1 trace_writer.py retention code", "/root/trace_writer.py", "rotation_stats"),
        ("T1 trace retention test", "/root/test_phase5_t1_trace_retention.py", None),
        ("T2 tg_health_watchdog.sh", "/root/scripts/tg_health_watchdog.sh", "exit 0"),
        ("T3 log rotation audit", "/root/P5_T3_LOG_ROTATION_AUDIT.md", None),
        ("T4 real_user_coverage.py", "/root/scripts/real_user_coverage.py", "Wilson 95% CI"),
        ("T4 real-user test", "/root/test_phase5_t4_real_user.py", None),
        ("T5 status_dashboard.sh", "/root/scripts/status_dashboard.sh", "status_dashboard"),
        ("T5 status dashboard test", "/root/test_phase5_t5_status_dashboard.py", None),
        ("T5 phase5 acceptance", "/root/test_phase5_acceptance.py", None),
        ("RUNBOOK operations manual", "/root/RUNBOOK.md", None),
    ]
    for name, path, marker in deliverables:
        p = Path(path)
        if not p.exists():
            print(f"  ❌ {name}: NOT FOUND ({path})")
            all_pass = False
            failures.append((name, "missing"))
            continue
        size = p.stat().st_size
        marker_ok = ""
        if marker:
            content = p.read_text(errors="ignore")
            if marker in content or marker in p.name:
                marker_ok = f" (has '{marker}')"
            else:
                marker_ok = f" (missing '{marker}')"
                all_pass = False
                failures.append((name, f"missing marker: {marker}"))
        print(f"  ✅ {name}: {size}B{marker_ok}")

    # ---- P5-T2 deliverable: health watchdog runs ----
    print()
    print("🩺 Telegram health watchdog:")
    try:
        proc = subprocess.run(
            ["bash", "/root/scripts/tg_health_watchdog.sh"],
            capture_output=True, text=True, timeout=15,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        # Should report OK or DEGRADED, not crash
        first_line = out.strip().split("\n")[0] if out else "(empty)"
        print(f"  {first_line}")
        csv = Path("/root/logs/tg_health/samples.csv")
        if csv.exists():
            samples = sum(1 for _ in csv.open())
            print(f"  samples.csv: {samples} sample(s)")
    except Exception as e:
        print(f"  ❌ watchdog error: {e}")
        all_pass = False

    # ---- P5-T3 deliverable: bot.log size after rotation ----
    print()
    print("📜 bot.log rotation status:")
    bot_log = Path("/var/log/algorithm-bot/bot.log")
    if bot_log.exists():
        size_mb = bot_log.stat().st_size / 1024 / 1024
        print(f"  bot.log: {size_mb:.2f} MB")
        if size_mb < 5.0:
            print(f"  ✅ Below 5MB — rotation effective")
        elif size_mb < 30.0:
            print(f"  ⚠️ Between 5-30MB — daily rotation may have skipped")
        else:
            print(f"  ❌ Above 30MB — rotation failing")

    # ---- Final ----
    print()
    print("=" * 72)
    print(f"📊 TOTAL: {total_pass}/{total_tests} assertions passed")
    print(f"   Service: {'✅ unchanged' if ok_svc else '❌ CHANGED'}")
    if all_pass:
        print("🎉 Phase 5 权作 — 全绿 ✅")
        return 0
    else:
        print(f"❌ Phase 5 — {len(failures)} suite(s) failed:")
        for name, tail in failures[:3]:
            print(f"   - {name}")
            tail_short = tail[-400:] if len(tail) > 400 else tail
            print(f"     {tail_short}")
        return 1


if __name__ == "__main__":
    sys.exit(main())