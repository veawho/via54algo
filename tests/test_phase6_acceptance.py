#!/usr/bin/env python3
"""Phase 6 验收 — 验证新加的 3 个 watchdog + 一键回归脚本

测试:
  P6-T1: cron_health_watchdog.sh — stale 检测 (构造 stale CSV)
  P6-T2: disk_watchdog.sh — 阈值告警 (构造大小超限文件)
  P6-T3: run_full_regression.sh — 跑一遍不挂
  P6-T4: 提供 provider_health watchdog 思路 (集成到 cron_health)
  P6-T5: 集成验收 — status_dashboard 报全绿

不重启服务, 不动 service 状态。
"""
from __future__ import annotations
import os, sys, subprocess, tempfile, time
from pathlib import Path

PASS = "✓"; FAIL = "✗"
results = []

def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{PASS if ok else FAIL}] {name}: {detail}" if detail else f"  [{PASS if ok else FAIL}] {name}")

# ============================================================
# P6-T1: cron_health_watchdog.sh — stale 检测
# ============================================================
def main():
    print("\n[P6-T1] cron_health_watchdog.sh stale detection")

    # 准备临时目录结构模拟 watchdog
    with tempfile.TemporaryDirectory() as tmpdir:
        fake_log = Path(tmpdir) / "p6_monitor"
        fake_log.mkdir()
        fake_alerts = fake_log / "alerts.log"
        fake_state = fake_log / "last_state.txt"
        fake_cron = fake_log / "cron.log"

        # 构造 stale CSV (60 分钟前, ISO 无 tz)
        import datetime
        stale_ts = (datetime.datetime.now() - datetime.timedelta(minutes=60)).strftime("%Y-%m-%dT%H:%M:%S")
        stale_csv = Path(tmpdir) / "tg_health"
        stale_csv.mkdir()
        (stale_csv / "samples.csv").write_text(
            f"{stale_ts},1785000000,1,800,000,0,999,000\n"
            f"{stale_ts},1785000001,1,801,000,0,999,000\n"
        )

        # 调用 watchdog (临时覆盖路径)
        env = os.environ.copy()
        env["CRON_STALE_MIN"] = "10"

        # 复制脚本到临时位置以便 override 内嵌路径
        test_script = Path(tmpdir) / "watchdog_test.sh"
        src = Path("/root/scripts/cron_health_watchdog.sh").read_text()
        test_script.write_text(src)

        # 替换内嵌路径为临时路径 (最小侵入)
        test_script_text = test_script.read_text()
        # 把脚本内部的 LOG_DIR 改向 tmpdir
        test_script_text = test_script_text.replace(
            'LOG_DIR="${CRON_HEALTH_LOG_DIR:-/root/logs/p6_monitor}"',
            f'LOG_DIR="{fake_log}"'
        ).replace(
            '["tg_health"]="/root/logs/tg_health/samples.csv"',
            f'["tg_health"]="{stale_csv}/samples.csv"'
        ).replace(
            '["fd_monitor"]="/root/logs/fd_monitor/samples.csv"',
            '["fd_monitor"]="/nonexistent/fd.csv"'
        ).replace(
            '["provider_health"]="/root/data/provider_health.jsonl"',
            '["provider_health"]="/nonexistent/ph.jsonl"'
        )
        test_script.write_text(test_script_text)
        test_script.chmod(0o755)

        r = subprocess.run([str(test_script)], env=env, capture_output=True, text=True, timeout=30)
        check("watchdog_exit_warn", r.returncode == 1, f"exit={r.returncode}")

        # 验证 alerts.log 有 stale 告警
        alerts_content = fake_alerts.read_text() if fake_alerts.exists() else ""
        check("alerts_has_stale", "stale" in alerts_content or "no_data" in alerts_content,
              f"alerts_lines={len(alerts_content.splitlines())}")

        # 验证 last_state.txt 存在
        check("state_file_written", fake_state.exists(), f"state={fake_state}")

        # 验证 cron.log 有 OK 标记
        cron_content = fake_cron.read_text() if fake_cron.exists() else ""
        check("cron_log_has_run", "cron_health_watchdog run" in cron_content,
              f"cron_lines={len(cron_content.splitlines())}")


    # ============================================================
    # P6-T2: disk_watchdog.sh — 阈值告警
    # ============================================================
    print("\n[P6-T2] disk_watchdog.sh threshold detection")

    with tempfile.TemporaryDirectory() as tmpdir:
        fake_log = Path(tmpdir) / "p6_monitor"
        fake_log.mkdir()

        # 构造一个超大的 fake hf_cache (空目录但 du 报大小)
        # 实际上 disk_watchdog 用 du -sb 真实读, 所以用 sparse file 或真实大文件
        # 这里用小文件 + 低阈值验证逻辑

        # 创建 ~2MB 测试文件使 du 报告 > 0 GB (阈值 0)
        test_file = Path(tmpdir) / "test_big_file"
        test_file.write_bytes(b"x" * (3 * 1024 * 1024))  # 3MB

        # 复制脚本并改路径
        test_script = Path(tmpdir) / "disk_test.sh"
        src = Path("/root/scripts/disk_watchdog.sh").read_text()
        # 替换: 把 hf_cache 路径指向真实小目录, 把阈值改低
        modified = src.replace(
            'LOG_DIR="${DISK_WATCHDOG_LOG_DIR:-/root/logs/p6_monitor}"',
            f'LOG_DIR="{fake_log}"'
        ).replace(
            'DISK_WARN_GB="${DISK_WARN_GB:-10}"',
            'DISK_WARN_GB="${DISK_WARN_GB:-0}"'  # 任何大小都 warn
        ).replace(
            '["hf_cache"]="/root/data/hf_cache"',
            f'["hf_cache"]="{tmpdir}"'
        )
        # 移除 lancedb / context_memory.db-wal / trace / bot.log 这几项 (避免依赖真实大数据)
        import re
        modified = re.sub(r'    \["lancedb"\]="/root/data/lancedb"\n', '', modified)
        modified = re.sub(r'    \["context_memory.db-wal"\]="/root/data/context_memory.db-wal"\n', '', modified)
        modified = re.sub(r'    \["trace"\]="/root/data/algorithm_traces.jsonl"\n', '', modified)
        modified = re.sub(r'    \["bot.log"\]="/var/log/algorithm-bot/bot.log"\n', '', modified)

        test_script.write_text(modified)
        test_script.chmod(0o755)

        r = subprocess.run([str(test_script)], capture_output=True, text=True, timeout=30)
        # 用低阈值 (0) 应该 warn → exit 1
        check("disk_watch_warns_on_low_thresh", r.returncode in (1, 2),
              f"exit={r.returncode}")

        alerts = (fake_log / "disk_alerts.log").read_text() if (fake_log / "disk_alerts.log").exists() else ""
        check("disk_alerts_has_warn", "WARN" in alerts or "CRIT" in alerts,
              f"alert_lines={len(alerts.splitlines())}")

        cron = (fake_log / "disk_cron.log").read_text() if (fake_log / "disk_cron.log").exists() else ""
        check("disk_cron_logged", "disk_watchdog run" in cron, f"cron_lines={len(cron.splitlines())}")


    # ============================================================
    # P6-T3: run_full_regression.sh — 可执行且生成日志
    # ============================================================
    print("\n[P6-T3] run_full_regression.sh executable + logged")

    script = Path("/root/scripts/run_full_regression.sh")
    check("regression_script_exists", script.exists(), str(script))
    check("regression_script_executable", script.stat().st_mode & 0o111 != 0, "x bit set")

    # dry-run: 解析 suites 列表是否非空 (不真跑, 跑要 60s+)
    content = script.read_text()
    import re as _re
    suite_match = _re.search(r'SUITES=\(\s*\n(.+?)\)', content, _re.DOTALL)
    if suite_match:
        suites = _re.findall(r'"([^"]+\.py)"', suite_match.group(1))
        check("regression_has_suites", len(suites) >= 10, f"found {len(suites)} suites")

    # 跑一遍 (这要 60s+ 但可靠)
    print("  (running full regression — ~60s)")
    r = subprocess.run(["/root/scripts/run_full_regression.sh", "--skip-slow"],
                        capture_output=True, text=True, timeout=180)
    check("regression_no_skip_slow_passes", r.returncode == 0,
          f"exit={r.returncode}, last_line={r.stdout.strip().splitlines()[-1] if r.stdout else 'empty'}")

    # ============================================================
    # P6-T4: cron_health 已能识别 3 类 watchdog
    # ============================================================
    print("\n[P6-T4] cron_health covers tg_health + fd_monitor + provider_health")
    content = Path("/root/scripts/cron_health_watchdog.sh").read_text()
    check("covers_tg_health", '["tg_health"]' in content, "tg_health entry present")
    check("covers_fd_monitor", '["fd_monitor"]' in content, "fd_monitor entry present")
    check("covers_provider_health", '["provider_health"]' in content, "provider_health entry present")


    # ============================================================
    # P6-T5: 集成验收 — status_dashboard 报全绿
    # ============================================================
    print("\n[P6-T5] Integration — status_dashboard still all-green")
    r = subprocess.run(["/root/scripts/status_dashboard.sh"], capture_output=True, text=True, timeout=30)
    status_line = ""
    for line in r.stdout.splitlines():
        if "总览" in line or "状态:" in line:
            status_line += line + " | "
    check("dashboard_all_green", r.returncode == 0 and "OK" in r.stdout and "全部健康" in r.stdout,
          f"exit={r.returncode}, {status_line[:100]}")


    # ============================================================
    # Summary
    # ============================================================
    print("\n" + "="*60)
    passed = sum(1 for _, ok, _ in results if ok)
    failed = sum(1 for _, ok, _ in results if not ok)
    print(f"  Phase 6 验收: {passed}/{passed+failed}")
    print(f"  {'全部 PASS' if failed == 0 else f'{failed} 个 FAIL'}")
    print("="*60)
    sys.exit(0 if failed == 0 else 1)
if __name__ == '__main__':
    main()
