#!/usr/bin/env python3
"""
P14-T3: lance_cache_health.py
追踪 lancedb 和 hf_cache 的大小 + 修改时间 + 历史增长。

设计目标:
  - 检测 lancedb 异常写入 (chunks.lance, chunks_bge.lance)
  - 检测 hf_cache 增长 (新模型下载)
  - 与上一次报告对比, 算 24h 增长
  - 总大小超过阈值告警 (默认 30GB)

输入: /root/data/lancedb/, /root/data/hf_cache/, /root/data/lance_cache_health.last.json
输出: /root/logs/p14_cache/lance_cache_<YYYY-MM-DD>.json
      /root/logs/p14_cache/lance_alerts.log
      /root/data/p14_cache.last.json (与 cache_growth_analyzer 共享 meta)
      /root/data/lance_cache_health.last.json

退出码:
  0 = OK
  1 = WARN (size 增长过快)
  2 = CRIT (size 接近上限)
  3 = 数据不足 / 目录不存在
"""
import os
import sys
import json
import shutil
import argparse
import datetime as dt
from pathlib import Path

ROOT = Path("/root")
LANCEDB = ROOT / "data" / "lancedb"
HFCACHE = ROOT / "data" / "hf_cache"
LOG_DIR = ROOT / "logs" / "p14_cache"
ALERTS_LOG = LOG_DIR / "lance_alerts.log"
LAST_META = ROOT / "data" / "lance_cache_health.last.json"

# 阈值 (env-overridable)
SIZE_WARN_GB = float(os.environ.get("LANCEDB_SIZE_WARN_GB", "10"))
SIZE_CRIT_GB = float(os.environ.get("LANCEDB_SIZE_CRIT_GB", "30"))
GROWTH_WARN_MB_PER_DAY = float(os.environ.get("LANCEDB_GROWTH_WARN_MB", "500"))  # 24h 增量
GROWTH_CRIT_MB_PER_DAY = float(os.environ.get("LANCEDB_GROWTH_CRIT_MB", "2000"))


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def dir_size_mb(path: Path) -> float:
    """递归算目录大小 (MB), 与 `du -sb` 对齐 — 同一 inode (硬链接) 只计一次。

    hf_cache 大量用 hardlink (blobs -> snapshots), 不去重会重复计。
    """
    if not path.exists():
        return 0.0
    seen_inodes = set()
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                st = p.stat()
                # 跳过 FIFO/socket/块设备等
                import stat as stat_mod
                if not stat_mod.S_ISREG(st.st_mode):
                    continue
                ino = (st.st_dev, st.st_ino)
                if ino in seen_inodes:
                    continue
                seen_inodes.add(ino)
                total += st.st_size
            except (OSError, PermissionError):
                pass
    return total / (1024 * 1024)


def dir_mtime(path: Path) -> float:
    """目录最深的 mtime"""
    if not path.exists():
        return 0.0
    latest = path.stat().st_mtime
    for p in path.rglob("*"):
        try:
            m = p.stat().st_mtime
            if m > latest:
                latest = m
        except (OSError, PermissionError):
            pass
    return latest


def load_last() -> dict | None:
    if not LAST_META.exists():
        return None
    try:
        return json.loads(LAST_META.read_text())
    except Exception:
        return None


def analyze(lancedb_path: Path = LANCEDB, hf_path: Path = HFCACHE, last_meta_path: Path = LAST_META) -> dict:
    lancedb_mb = dir_size_mb(lancedb_path)
    hf_mb = dir_size_mb(hf_path)
    total_mb = lancedb_mb + hf_mb
    total_gb = total_mb / 1024

    # 临时覆盖 LAST_META 用于 self-test
    if last_meta_path != LAST_META:
        last_data = None
        if last_meta_path.exists():
            try:
                last_data = json.loads(last_meta_path.read_text())
            except Exception:
                last_data = None
    else:
        last_data = load_last()
    last_total_mb = last_data.get("total_mb", 0) if last_data else 0
    last_lancedb_mb = last_data.get("lancedb_mb", 0) if last_data else 0
    last_hf_mb = last_data.get("hf_cache_mb", 0) if last_data else 0

    delta_total_mb = total_mb - last_total_mb if last_data else 0
    delta_lancedb_mb = lancedb_mb - last_lancedb_mb if last_data else 0
    delta_hf_mb = hf_mb - last_hf_mb if last_data else 0

    alerts = []
    verdict = "ok"

    if total_gb >= SIZE_CRIT_GB:
        alerts.append({
            "type": "size_critical",
            "total_gb": round(total_gb, 2),
            "threshold_gb": SIZE_CRIT_GB,
        })
        verdict = "crit"
    elif total_gb >= SIZE_WARN_GB:
        alerts.append({
            "type": "size_warn",
            "total_gb": round(total_gb, 2),
            "threshold_gb": SIZE_WARN_GB,
        })
        verdict = "warn"

    if last_data and delta_total_mb >= GROWTH_CRIT_MB_PER_DAY:
        alerts.append({
            "type": "growth_critical",
            "delta_mb": round(delta_total_mb, 1),
            "threshold_mb": GROWTH_CRIT_MB_PER_DAY,
        })
        verdict = "crit"
    elif last_data and delta_total_mb >= GROWTH_WARN_MB_PER_DAY:
        alerts.append({
            "type": "growth_warn",
            "delta_mb": round(delta_total_mb, 1),
            "threshold_mb": GROWTH_WARN_MB_PER_DAY,
        })
        if verdict == "ok":
            verdict = "warn"

    return {
        "ok": True,
        "ts": dt.datetime.now(dt.timezone.utc).timestamp(),
        "iso": now_iso(),
        "lancedb_mb": round(lancedb_mb, 1),
        "hf_cache_mb": round(hf_mb, 1),
        "total_mb": round(total_mb, 1),
        "total_gb": round(total_gb, 2),
        "delta_total_mb": round(delta_total_mb, 1),
        "delta_lancedb_mb": round(delta_lancedb_mb, 1),
        "delta_hf_mb": round(delta_hf_mb, 1),
        "lancedb_mtime_iso": dt.datetime.fromtimestamp(dir_mtime(lancedb_path), dt.timezone.utc).isoformat() if lancedb_path.exists() else None,
        "hf_cache_mtime_iso": dt.datetime.fromtimestamp(dir_mtime(hf_path), dt.timezone.utc).isoformat() if hf_path.exists() else None,
        "thresholds": {
            "size_warn_gb": SIZE_WARN_GB,
            "size_crit_gb": SIZE_CRIT_GB,
            "growth_warn_mb": GROWTH_WARN_MB_PER_DAY,
            "growth_crit_mb": GROWTH_CRIT_MB_PER_DAY,
        },
        "verdict": verdict,
        "alerts": alerts,
        "has_baseline": last_data is not None,
    }


def write_alerts(alerts: list, verdict: str) -> None:
    if not alerts:
        return
    ALERTS_LOG.parent.mkdir(parents=True, exist_ok=True)
    ALERTS_LOG.touch()
    iso = now_iso()
    for a in alerts:
        if "critical" in a["type"]:
            level = "CRIT"
        elif "warn" in a["type"]:
            level = "WARN"
        else:
            level = "INFO"
        ALERTS_LOG.open("a").write(f"[{iso}] {level} lance_cache_health: {json.dumps(a)}\n")


def write_outputs(result: dict) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LAST_META.parent.mkdir(parents=True, exist_ok=True)
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    out_path = LOG_DIR / f"lance_cache_{today}.json"
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False))
    LAST_META.write_text(json.dumps(result, indent=2, ensure_ascii=False))


def self_test() -> int:
    """注入假路径, 验证两条路径"""
    import tempfile

    print("=== Self-test: lance_cache_health ===")
    rc = 0

    # 1. 小数据 + 无 baseline → ok
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "lancedb").mkdir()
        (tmp_path / "lancedb" / "small.lance").write_bytes(b"x" * 1024)
        (tmp_path / "hf_cache").mkdir()
        (tmp_path / "hf_cache" / "model").write_bytes(b"y" * 1024)
        fake_meta = tmp_path / "fake_last.json"
        if fake_meta.exists():
            fake_meta.unlink()

        result = analyze(tmp_path / "lancedb", tmp_path / "hf_cache", fake_meta)
        got = result.get("verdict", "?")
        ok_small = (got == "ok" and result["total_mb"] < 1)
        print(f"  {'✅' if ok_small else '❌'} small_data_no_baseline: verdict={got}, total_mb={result['total_mb']}")
        if not ok_small:
            rc = 1

        # 2. 写 baseline 假数据 (total=100MB) → 现在 total 应该 ~0, delta=-100MB, ok (no growth warn)
        fake_meta.write_text(json.dumps({
            "lancedb_mb": 50,
            "hf_cache_mb": 50,
            "total_mb": 100,
        }))
        result = analyze(tmp_path / "lancedb", tmp_path / "hf_cache", fake_meta)
        delta = result.get("delta_total_mb", 0)
        ok_shrink = (delta < 0 and result.get("verdict") == "ok")
        print(f"  {'✅' if ok_shrink else '❌'} shrink_no_warn: verdict={result.get('verdict')}, delta={delta}MB")
        if not ok_shrink:
            rc = 1

        # 3. 写大文件触发 size_warn (不真写 12GB, 改用更小阈值)
        big_file = tmp_path / "lancedb" / "big.lance"
        # 用 5MB 文件 + env override 阈值 1MB
        big_file.write_bytes(b"z" * (5 * 1024 * 1024))  # 5MB
        old_warn = os.environ.get("LANCEDB_SIZE_WARN_GB")
        os.environ["LANCEDB_SIZE_WARN_GB"] = "0.001"  # 1MB warn 阈值
        # 需要重载阈值 — 直接 patch module global
        import importlib
        global SIZE_WARN_GB
        SIZE_WARN_GB = 0.001
        try:
            result = analyze(tmp_path / "lancedb", tmp_path / "hf_cache", fake_meta)
            got = result.get("verdict", "?")
            ok_warn = (got in ("warn", "crit") and any(a["type"].startswith("size_") for a in result.get("alerts", [])))
            print(f"  {'✅' if ok_warn else '❌'} large_size_warn: verdict={got}, total_mb={result['total_mb']}, alerts={[a['type'] for a in result.get('alerts', [])]}")
            if not ok_warn:
                rc = 1
        finally:
            SIZE_WARN_GB = 10.0  # restore
            if old_warn is not None:
                os.environ["LANCEDB_SIZE_WARN_GB"] = old_warn

    print(f"=== Self-test rc={rc} ===")
    return rc


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()

    if args.self_test:
        return self_test()

    result = analyze()
    write_outputs(result)
    write_alerts(result.get("alerts", []), result.get("verdict", "ok"))

    verdict = result.get("verdict", "ok")
    n_alerts = len(result.get("alerts", []))
    print(f"verdict={verdict} total={result['total_gb']}GB "
          f"(lancedb={result['lancedb_mb']}MB hf_cache={result['hf_cache_mb']}MB) "
          f"delta={result['delta_total_mb']}MB n_alerts={n_alerts}")
    if result.get("has_baseline"):
        print(f"baseline_comparison: lancedb_delta={result['delta_lancedb_mb']}MB "
              f"hf_cache_delta={result['delta_hf_mb']}MB")

    if verdict == "crit":
        return 2
    if verdict == "warn":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())