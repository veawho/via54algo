#!/usr/bin/env python3
"""
test_phase8_acceptance.py — Phase 8 验收测试 (15 断言)

覆盖:
  P8-T1 daily_regression.sh 存在 + 可执行 + 装 cron
  P8-T2 db_backup.sh 存在 + 可执行 + 装 cron + 真实跑出备份
  P8-T3 wal_checkpoint_all.sh 存在 + 可执行 + 装 cron + 跑成功
  P8-T4 alert_dedup.sh 存在 + 可执行 + 真实 dedup 生效
  P8-T5 (整合) 全部 cron 装好 + 全部脚本无 bash 语法错

不依赖服务重启,全只读 + 临时副作用(会写一次备份到 /root/backups/db/)。
"""

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path("/root")
SCRIPTS = ROOT / "scripts"
BACKUP_ROOT = ROOT / "backups" / "db"
DATA = ROOT / "data"

PASS = 0
FAIL = 0
WARN = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        print(f"  ✅ {name}")
        if detail:
            print(f"     {detail}")
        PASS += 1
    else:
        print(f"  ❌ {name}")
        if detail:
            print(f"     {detail}")
        FAIL += 1


def warn(name, detail=""):
    global WARN
    print(f"  ⚠️  {name}")
    if detail:
        print(f"     {detail}")
    WARN += 1


def run(cmd, timeout=60, check_rc=True):
    return subprocess.run(
        cmd, shell=True, capture_output=True, text=True, timeout=timeout
    )


def main():
    print("=" * 70)
    print("Phase 8 验收测试 — DR/Regression/Dedup/WAL 扩展")
    print("=" * 70)

    # === P8-T1: daily_regression.sh ===
    print("\n[P8-T1] daily_regression.sh — 每日回归 cron")
    p = SCRIPTS / "daily_regression.sh"
    check("脚本存在", p.exists())
    check("脚本可执行", p.exists() and os.access(p, os.X_OK))
    rc = run(f"bash -n {p}", check_rc=False)
    check("bash 语法无错", rc.returncode == 0, rc.stderr[:200] if rc.stderr else "")

    # === P8-T2: db_backup.sh ===
    print("\n[P8-T2] db_backup.sh — DR 备份")
    p = SCRIPTS / "db_backup.sh"
    check("脚本存在", p.exists())
    check("脚本可执行", p.exists() and os.access(p, os.X_OK))
    rc = run(f"bash -n {p}", check_rc=False)
    check("bash 语法无错", rc.returncode == 0, rc.stderr[:200] if rc.stderr else "")

    # 真实跑一次(产生今日备份)
    if p.exists():
        today_str = time.strftime("%Y-%m-%d")
        today_dir = BACKUP_ROOT / today_str
        rc = run(f"{p}", timeout=30, check_rc=False)
        check("db_backup.sh 真实跑成功", rc.returncode == 0,
              f"rc={rc.returncode}; out={rc.stdout[-200:]}")
        check("今日备份目录已创建", today_dir.exists(),
              f"path={today_dir}")
        if today_dir.exists():
            dbs = list(today_dir.glob("*.db"))
            check("context_memory.db 已备份", any("context_memory" in str(x) for x in dbs))
            check("telegram_seen_updates.db 已备份",
                  any("telegram_seen_updates" in str(x) for x in dbs))
            if dbs:
                sizes = [f"{x.name}={x.stat().st_size}" for x in dbs]
                print(f"     sizes: {sizes}")

    # === P8-T3: wal_checkpoint_all.sh ===
    print("\n[P8-T3] wal_checkpoint_all.sh — WAL 双 DB 覆盖")
    p = SCRIPTS / "wal_checkpoint_all.sh"
    check("脚本存在", p.exists())
    check("脚本可执行", p.exists() and os.access(p, os.X_OK))
    rc = run(f"bash -n {p}", check_rc=False)
    check("bash 语法无错", rc.returncode == 0, rc.stderr[:200] if rc.stderr else "")
    if p.exists():
        rc = run(f"{p}", timeout=30, check_rc=False)
        check("wal_checkpoint_all.sh 跑成功", rc.returncode == 0,
              f"rc={rc.returncode}; out={rc.stdout[-200:]}")

    # === P8-T4: alert_dedup.sh ===
    print("\n[P8-T4] alert_dedup.sh — 告警去重")
    p = SCRIPTS / "alert_dedup.sh"
    check("脚本存在", p.exists())
    check("脚本可执行", p.exists() and os.access(p, os.X_OK))
    rc = run(f"bash -n {p}", check_rc=False)
    check("bash 语法无错", rc.returncode == 0, rc.stderr[:200] if rc.stderr else "")

    # dedup 实测: 写 3 条相同 fingerprint + 1 条不同,跑 dedup,应剩 2 条
    if p.exists():
        test_log = "/tmp/test_dedup_alerts.log"
        ts = "2026-08-04T08:00:00+08:00"
        ts2 = "2026-08-04T08:00:30+08:00"
        ts3 = "2026-08-04T08:01:00+08:00"
        ts_old = "2026-08-04T07:00:00+08:00"
        with open(test_log, "w") as f:
            f.write(f"[{ts}] CRIT fd_monitor stale: 5m old (>25 m), path=/root/logs/fd_monitor/samples.csv\n")
            f.write(f"[{ts2}] CRIT fd_monitor stale: 6m old (>25 m), path=/root/logs/fd_monitor/samples.csv\n")
            f.write(f"[{ts3}] CRIT fd_monitor stale: 7m old (>25 m), path=/root/logs/fd_monitor/samples.csv\n")
            f.write(f"[{ts2}] WARN tg_health switch: from api.telegram.org to 149.154.166.110\n")
            f.write(f"[{ts_old}] CRIT something else: at /some/path\n")  # 窗口外

        # 设定 DEDUP_WINDOW_MIN=5 + NOW=ts3
        # 写一个 wrapper 用 env 注入
        wrapper = "/tmp/test_dedup_wrap.sh"
        now_fixed = int(time.mktime(time.strptime("2026-08-04 08:01:00", "%Y-%m-%d %H:%M:%S"))) - 8 * 3600  # CST→UTC approx
        # 简单做法: 直接用本地时区
        from datetime import datetime
        dt = datetime.fromisoformat(ts3)
        now_fixed = int(dt.timestamp())
        wrapper = "/tmp/test_dedup_wrap.sh"
        wrapper_script = (
            "#!/usr/bin/env bash\n"
            "export DEDUP_WINDOW_MIN=5\n"
            f"export NOW_EPOCH_OVERRIDE={now_fixed}\n"
            f"/root/scripts/alert_dedup.sh {test_log}\n"
        )
        Path(wrapper).write_text(wrapper_script)
        os.chmod(wrapper, 0o755)
        rc = run(wrapper, timeout=10, check_rc=False)
        check("dedup 跑成功", rc.returncode == 0, rc.stderr[:200] if rc.stderr else "")

        # 看 dedup 结果: 5 行输入,期望 3 行 (1 dedup'd + 1 unique + 1 old)
        if Path(test_log).exists():
            content = Path(test_log).read_text()
            lines = [l for l in content.splitlines() if l.strip()]
            check("dedup 减少行数 (5 → ≤3)", len(lines) <= 3, f"actual={len(lines)}")
            check("保留 old (窗口外) 行", "something else" in content)
            check("保留唯一 fingerprint 行", "tg_health" in content)
            if len(lines) > 0:
                print(f"     result lines: {len(lines)}")
                for l in lines:
                    print(f"       {l[:100]}")

        # 清理
        for tmp in [test_log, wrapper, "/tmp/alert_dedup_test.sh"]:
            if Path(tmp).exists():
                Path(tmp).unlink()

    # === P8-T5: 整合检查 ===
    print("\n[P8-T5] 整合 — 全部 cron + 全部脚本无语法错")
    cron = run("crontab -l", check_rc=False).stdout
    check("daily_regression cron 装好",
          "daily_regression.sh" in cron,
          f"matched: {'daily_regression.sh' in cron}")
    check("db_backup cron 装好",
          "db_backup.sh" in cron,
          f"matched: {'db_backup.sh' in cron}")
    check("wal_checkpoint_all cron 装好",
          "wal_checkpoint_all.sh" in cron or "wal_checkpoint.sh" in cron,
          f"new: {'wal_checkpoint_all.sh' in cron}; old: {'wal_checkpoint.sh' in cron}")

    # 全脚本语法检查
    scripts = list(SCRIPTS.glob("*.sh"))
    syntax_ok = 0
    syntax_bad = []
    for s in scripts:
        rc = run(f"bash -n {s}", check_rc=False)
        if rc.returncode == 0:
            syntax_ok += 1
        else:
            syntax_bad.append(f"{s.name}: {rc.stderr[:80]}")
    check(f"全部 {len(scripts)} 脚本语法 OK", len(syntax_bad) == 0,
          "bad=" + "; ".join(syntax_bad) if syntax_bad else f"{syntax_ok} scripts OK")

    # === 总结 ===
    print("\n" + "=" * 70)
    print(f"PASS: {PASS}  FAIL: {FAIL}  WARN: {WARN}")
    print("=" * 70)
    if FAIL == 0:
        print("🟢 Phase 8 全部通过")
        return 0
    else:
        print(f"🔴 Phase 8 有 {FAIL} 项失败")
        return 1


if __name__ == "__main__":
    sys.exit(main())
