#!/usr/bin/env python3
"""Phase 4 全量验收 — 整合 P0-C1 + P2 + P0-A + Phase 1-3 + Router 的端到端验证。

跑所有既有测试套件,统计 pass/fail,输出综合报告。
不做任何写操作 / 不重启服务。
"""
from __future__ import annotations
import subprocess
import sys
import time
import json
import re
import os
from pathlib import Path
from typing import Tuple

REPORT: dict = {
    "started": time.time(),
    "suites": [],
    "summary": {},
}


def run_suite(name: str, script: str, cwd: str = "/root") -> Tuple[bool, str, int, int]:
    """跑一个测试套件,返回 (pass, detail, passed, total)."""
    t0 = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, script],
            cwd=cwd, capture_output=True, text=True, timeout=300,
        )
        elapsed = time.time() - t0
        out = (proc.stdout or "") + (proc.stderr or "")
        # 优先: "ALL X ASSERTIONS PASSED" / "X/Y tests passed" / "X/9 全部 PASS" 等
        # 但要排除 "[1/7]" 这种 sub-test 索引(每行一个),优先抓末尾的总计行
        m_all = re.findall(r"(?:ALL\s+)?(\d+)\s*(?:/\s*(\d+))?\s*(?:ASSERTIONS|TESTS?|SCENARIOS?|CASES?)?\s*(?:PASSED|PASS|通过|ALL\s*PASS)", out, re.I)
        if m_all:
            # 取最后一组 (通常是总计)
            last = m_all[-1]
            p = int(last[0])
            t = int(last[1]) if last[1] else p
            if t > 0:
                return proc.returncode == 0, out[-1200:], p, t
        # 次选: 中文 "X/Y" + "全部 PASS" 模式
        m_zh = re.search(r"(\d+)/(\d+)[^\n]*全部\s*PASS|全部\s*PASS[^\n]*(\d+)/(\d+)", out)
        if m_zh:
            p = int(m_zh.group(1) or m_zh.group(3))
            t = int(m_zh.group(2) or m_zh.group(4))
            return proc.returncode == 0, out[-1200:], p, t
        # fallback: 检查 PASS / FAIL 标记
        n_pass = len(re.findall(r"[✓✅]\s", out))
        n_fail = len(re.findall(r"[✗❌]\s", out))
        total = n_pass + n_fail
        if total > 0:
            return n_fail == 0 and proc.returncode == 0, out[-1200:], n_pass, total
        # 最终 fallback: 凭 exit code (一些套件只输出 "ALL SCENARIOS PASSED" 不带 X/Y)
        return proc.returncode == 0, out[-1200:], 1, 1
    except subprocess.TimeoutExpired:
        return False, "TIMEOUT (>300s)", 0, 0
    except Exception as e:
        return False, str(e), 0, 0


def main() -> int:
    print("=" * 70)
    print("Phase 4 全量验收 — 端到端整合验证")
    print(f"时间: {time.strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"服务 PID: {os.environ.get('MAINPID', 'n/a')}")
    print("=" * 70)

    # ===== Suite 1: Phase 1 abstractions =====
    suites = [
        ("P1.1 abstractions", "test_phase1_abstractions.py"),
        # Phase 2
        ("P2.T6 time decay", "test_phase2_t6_time_decay.py"),
        ("P2.T7 embedder selector", "test_phase2_t7_embedder_selector.py"),
        ("P2.T8 cross-process sync", "test_phase2_t8_cross_process_sync.py"),
        ("P2.T9 skill registry", "test_phase2_t9_skill_registry.py"),
        # Phase 3
        ("P3.T10 checkpoint", "test_phase3_t10_checkpoint.py"),
        ("P3.T11 media facade", "test_phase3_t11_media.py"),
        ("P3.T12 QMD index", "test_phase3_t12_qmd.py"),
        ("P3.T13 plugin hooks", "test_phase3_t13_hooks.py"),
        ("P3.T13b integration", "test_phase3_t13b_integration.py"),
        # Router regression
        ("P1 router 21-case", "test_router_phase2.py"),
        # P0/P2 priorities
        ("P0-A trace writer", "test_p0a_trace_writer.py"),
        ("P0 fallback chain", "test_fallback_chain.py"),
        ("P0 fallback billing", "test_fallback_billing.py"),
        # P0-C1 — 失忆根因修复
        ("P0-C1 regression", "test_phase_c1_regression.py"),
        # P2 — 语义桥接
        ("P2 semantic bridge", "test_p2_semantic_bridge.py"),
    ]

    total_pass = 0
    total_tests = 0
    all_pass = True
    failures = []

    for label, script in suites:
        path = Path("/root") / script
        if not path.exists():
            print(f"  [skip] {label}: 脚本不存在")
            REPORT["suites"].append({"name": label, "skip": True, "reason": "not_found"})
            continue
        print(f"\n{'─' * 60}")
        print(f"[run] {label}  ({script})")
        ok, detail, p, t = run_suite(label, script)
        print(f"  → {p}/{t} tests passed" + ("" if ok else f"  ✗ FAIL"))
        if not ok:
            print(f"  detail (last 400 chars):\n  {detail[-400:]}")
            all_pass = False
            failures.append({"name": label, "passed": p, "total": t, "detail": detail[-800:]})
        total_pass += p
        total_tests += t
        REPORT["suites"].append({
            "name": label, "passed": p, "total": t,
            "ok": ok, "elapsed_s": round(time.time(), 2),
        })

    # ===== 综合校验:运行中服务指标 =====
    print(f"\n{'─' * 60}")
    print("[live-check] 正在运行的服务指标")
    try:
        import sys
        sys.path.insert(0, "/root")
        from feedback_store import FeedbackStore
        fs = FeedbackStore()
        s = fs.stats()
        REPORT["live_feedback"] = s
        print(f"  accuracy_real_user = {s['accuracy_real_user']:.2%} (n={s['n_real_user']})")
        print(f"  accuracy_user_only = {s['accuracy_user_only']:.2%} (n={s['n_user_only']})")
        print(f"  by_source: {s['by_source']}")
    except Exception as e:
        print(f"  [warn] feedback_store stats 失败: {e}")

    # ===== 总结 =====
    elapsed = time.time() - REPORT["started"]
    REPORT["summary"] = {
        "total_pass": total_pass,
        "total_tests": total_tests,
        "all_pass": all_pass,
        "failures": [f["name"] for f in failures],
        "elapsed_s": round(elapsed, 2),
    }

    print(f"\n{'=' * 70}")
    print(f"  Phase 4 全量验收: {total_pass}/{total_tests} tests passed")
    print(f"  {'✅ ALL PASS' if all_pass else '❌ ' + str(len(failures)) + ' suite(s) FAILED'}")
    print(f"  耗时 {elapsed:.1f}s")
    print(f"{'=' * 70}")

    # 写报告
    try:
        Path("/root/data/phase4_accept_report.json").write_text(
            json.dumps(REPORT, ensure_ascii=False, indent=2, default=str))
        print(f"\n  报告写入: /root/data/phase4_accept_report.json")
    except Exception as e:
        print(f"  [warn] 写报告失败: {e}")

    return 0 if all_pass else 1


if __name__ == "__main__":
    sys.exit(main())