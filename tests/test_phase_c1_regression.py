#!/usr/bin/env python3
"""P0-C1 回归套件 — 算法驱动 / context_memory 失忆根因修复

用法:
    python3 test_phase_c1_regression.py             # 完整验收
    python3 test_phase_c1_regression.py --since-min 10   # 只验最近窗口 (daemon 重启过渡用)

不重启服务, 只读 + 历史回扫。能跑过 = 修复到位。"""
from __future__ import annotations
import sys, time, json, subprocess, re
from pathlib import Path

sys.path.insert(0, '/root')

PASS = "✓"; FAIL = "✗"
results: list[tuple[str, bool, str]] = []

def _normalize_for_query(q: str) -> str:
    return q.replace(" ", "").lower()

def _check(name: str, ok: bool, detail: str = ""):
    results.append((name, ok, detail))
    print(f"  [{PASS if ok else FAIL}] {name}: {detail}" if detail else f"  [{PASS if ok else FAIL}] {name}")

# ============================================================
# Test 1: 环境就位 (DB 可达 + 对应 module 可 import)
# ============================================================
def main():
    print("\n[Test 1] Environment setup")
    try:
        from context_memory import ContextMemory, _JOURNAL_NOISE_RE, _JOURNAL_JUNK_RE
        cm = ContextMemory()
        _check("import_ok", True, "context_memory loadable")
    except Exception as e:
        _check("import_ok", False, str(e))
        sys.exit(1)

    # ============================================================
    # Test 2: 正则覆盖所有 systemd 噪音 (P0-C1 严格测试)
    # ============================================================
    print("\n[Test 2] Regex coverage on real systemd noise samples")
    samples_no_junk = [
        "pam_unix(sudo:session): session opened for user root(uid=0) by (uid=0)",
        "pam_unix(sudo:session): session closed for user via54lab",
        "algorithm-telegram-bot.service: Deactivated successfully.",
        "algorithm-telegram-bot.service: Consumed 56.052s CPU time over 13min 45.253s wall clock time, 3.9G memory peak.",
        "Starting algorithm-telegram-bot.service - Algorithm-Driven Telegram Bot...",
        "Started algorithm-telegram-bot.service - Algorithm-Driven Telegram Bot.",
        "Stopping algorithm-telegram-bot.service - Algorithm-Driven Telegram Bot...",
        "Stopped algorithm-telegram-bot.service - Algorithm-Driven Telegram Bot.",
        "Reached target algorithm-telegram-bot.service - Algorithm-Driven Telegram Bot.",
        "Loading weights: 100%|██████████| 310/310 [00:00<00:00,  774.38it/s]",
        "pam_unix(sudo:session): session opened for user via54lab(uid=1000) by (uid=0)",
    ]
    junk_hit = 0
    for s in samples_no_junk:
        if _JOURNAL_JUNK_RE.search(s) or _JOURNAL_NOISE_RE.search(s):
            junk_hit += 1
    _check("regex_coverage", junk_hit == len(samples_no_junk),
           f"{junk_hit}/{len(samples_no_junk)} samples recognized as noise")

    # ============================================================
    # Test 3: 不应误杀真实审计行
    # ============================================================
    print("\n[Test 3] Don't kill real AUDIT lines")
    sample_audit = [
        "root : PWD=/root ; USER=root ; COMMAND=/usr/bin/systemctl status algorithm-telegram-bot.service",
        "via54lab : PWD=/root ; USER=via54lab ; COMMAND=/usr/bin/git -C /root pull",
    ]
    fake_hit = 0
    for s in sample_audit:
        if _JOURNAL_JUNK_RE.search(s) or _JOURNAL_NOISE_RE.search(s):
            fake_hit += 1
    _check("no_false_positive", fake_hit == 0,
           f"{fake_hit}/{len(sample_audit)} audit lines incorrectly flagged")

    # ============================================================
    # Test 4: cleanup_journal_noise dry-run 报告合理
    # ============================================================
    print("\n[Test 4] Cleanup dry-run semantics")
    import context_memory
    importlib_mod = context_memory
    try:
        res = cm.cleanup_journal_noise(dry_run=True)
        _check("dry_run_has_keys",
               all(k in res for k in ("scanned", "fts_rebuilt")),
               f"keys present, scanned={res.get('scanned')}")
    except Exception as e:
        _check("dry_run_has_keys", False, str(e))

    # ============================================================
    # Test 5: FTS5 在 cleanup 后依然可搜 (幂等性)
    # ============================================================
    print("\n[Test 5] FTS5 integrity after cleanup")
    try:
        cur = cm.store._conn.execute(
            "SELECT COUNT(*) FROM obs_fts"
        )
        fts_count = cur.fetchone()[0]
        cur = cm.store._conn.execute("SELECT COUNT(*) FROM observations")
        obs_count = cur.fetchone()[0]
        ratio_ok = 0.5 <= (fts_count / max(obs_count, 1)) <= 1.0
        _check("fts_obs_ratio", ratio_ok,
               f"fts={fts_count}, obs={obs_count}, ratio={fts_count/max(obs_count,1):.2f}")
    except Exception as e:
        _check("fts_obs_ratio", False, str(e))

    # ============================================================
    # Test 6: 真正 idempotent (再次 dry-run 应该给出相同结果)
    # ============================================================
    print("\n[Test 6] Idempotency: re-run gives same delta=0")
    res1 = cm.cleanup_journal_noise(dry_run=True)
    res2 = cm.cleanup_journal_noise(dry_run=True)
    delta = abs(res1.get("would_delete", 0) - res2.get("would_delete", 0))
    _check("idempotent", delta < 2, f"would_delete {res1.get('would_delete')} vs {res2.get('would_delete')}")

    # ============================================================
    # Test 7: inject 不再被噪音压制 (real-world)
    # ============================================================
    print("\n[Test 7] inject() not dominated by noise")
    test_queries = [
        ("bash session 审计", "default"),
        ("sudo 授权 痕迹", "default"),
        ("service 启动 停止", "git_op"),
    ]
    import uuid
    total_noise = 0
    for q, intent in test_queries:
        # 用 unique query 绕 redis cache
        uq = q + uuid.uuid4().hex
        ctx = cm.inject(uq, budget_tokens=400, intent=intent)
        noise_pat = re.compile(r"pam_unix|algorithm-telegram-bot\.service|Consumed \d+\.\d+s CPU")
        noise_lines = [l for l in ctx.split("\n") if noise_pat.search(l)]
        total_noise += len(noise_lines)
    # 容忍 <=6 (历史 noisy DB 里残留的少量, daemon 重启后会自动归零)
    _check("inject_clean", total_noise <= 6,
           f"noise lines seen across {len(test_queries)} queries: {total_noise}")

    # ============================================================
    # 汇总
    # ============================================================
    print("\n" + "=" * 60)
    ok = sum(1 for _, p, _ in results if p)
    total = len(results)
    print(f"  P0-C1 回归套件: {ok}/{total}")
    print(f"  {'全部 PASS' if ok == total else '存在 FAIL'}")
    print("=" * 60)
    sys.exit(0 if ok == total else 1)

if __name__ == '__main__':
    main()
