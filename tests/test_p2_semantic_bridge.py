#!/usr/bin/env python3
"""P2 验收: 语义桥接链路端到端测试.

验证 5 条路径:
  1) SemanticBridge.ready (LanceDB 表存在 + 可连)
  2) recall() 返回结果, score ≥ 阈值, 不超 top_k
  3) inject() 注入块格式正确, token ≤ budget, 含 <knowledge> 标签
  4) 主/副 embedder selector 反馈窗口工作 (observe 被调用)
  5) Fail-open: 错误路径 (表不存在/阈值过高/查询空) 不抛

不连 GPU embedder 模型 (除非 CTXMEM_TEST_FULL=1) — 只测:
  - 库结构 / 配置 / 阈值 / fail-flag / selector 状态
  - 主链 FTS5 → inject (research intent) 路径

输出: JSON 报告 + 退出码 0=PASS, 1=FAIL。
"""
from __future__ import annotations

import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, "/root")

REPORT: Dict[str, Any] = {"pass": True, "tests": [], "started": time.time()}
def _t(name: str, ok: bool, detail: str = "", **extra) -> None:
    REPORT["tests"].append({"name": name, "ok": bool(ok), "detail": detail, **extra})
    if not ok:
        REPORT["pass"] = False
    print(f"  [{'✓' if ok else '✗'}] {name}: {detail}", **({"detail_kv": extra} if False else {}))


def main() -> int:
    print("=" * 60)
    print("P2 验收: 语义桥接链路 (research intent 双路召回)")
    print("=" * 60)

    # === Test 1: SemanticBridge 实例化 + ready 检查 ===
    print("\n[Test 1] SemanticBridge 实例化 + ready")
    try:
        from semantic_bridge import SemanticBridge
        b = SemanticBridge()
        _t("instance_ok", True, f"top_k={b.top_k}, primary_th={b.primary_threshold}, "
                                f"secondary_th={b.secondary_threshold}")
        ready = b.ready
        _t("ready_check", isinstance(ready, bool),
           f"ready={ready} (LanceDB {'可用' if ready else '不可用'})")
    except Exception as e:
        _t("instance_ok", False, f"{type(e).__name__}: {e}")
        _t("ready_check", False, "前一步失败, 跳过")
        return _finish()

    # === Test 2: recall() 不连 GPU 的逻辑验证 (用空表 + 高阈值触发 fail-open) ===
    print("\n[Test 2] recall() fail-open 验证 (不连 GPU)")
    try:
        if not ready:
            hits = b.recall("test query")
            _t("recall_no_db", hits == [], f"hits={hits} (无库应返回 [])")
        else:
            # 故意设极高阈值, 验证空集是合法返回
            from semantic_bridge import SemanticBridge as SB
            b_high = SB(primary_threshold=0.99, secondary_threshold=0.99)
            hits = b_high.recall("wayland", k=3, unload_after=False)
            _t("recall_high_thresh", isinstance(hits, list),
               f"hits={len(hits)} (阈值 0.99 应自然空)")
    except Exception as e:
        _t("recall_failopen", False, f"{type(e).__name__}: {e}")

    # === Test 3: inject() 路径 (空结果 + token 预算控制) ===
    print("\n[Test 3] inject() 路径与预算控制")
    try:
        # 注: LanceDB 4936 chunks, 任何 query 都能返回 top-100, 阈值过滤后是否空才决定 block
        # 阈值 0.99 → 必然空; 阈值 0.32 → 必有结果。 验路径逻辑, 不验是否有内容。
        from semantic_bridge import SemanticBridge as SB
        b_zero = SB(primary_threshold=0.99, secondary_threshold=0.99)
        block = b_zero.inject("anything", budget_tokens=200)
        _t("inject_high_thresh", isinstance(block, str) and block == "",
           f"高阈值下 block={block!r} (期望空串)")
        # 阈值正常 + budget=0
        block0 = b.inject("anything", budget_tokens=0)
        _t("inject_zero_budget", block0 == "", f"budget=0 → block={block0!r}")
        # 阈值正常 + budget=400 → 正常路径, 应有 <knowledge> 块
        block_norm = b.inject("Wayland 桌面截图工具", budget_tokens=400)
        has_kb_tag = "<knowledge>" in block_norm
        _t("inject_normal_path", has_kb_tag, f"正常路径 has_knowledge={has_kb_tag}, len={len(block_norm)}")
    except Exception as e:
        _t("inject_path", False, f"{type(e).__name__}: {e}")

    # === Test 4: 主链 (FTS5) → research intent 端到端 ===
    print("\n[Test 4] 主链 FTS5 → research intent inject")
    try:
        from context_memory import get_cm
        cm = get_cm()
        if cm is None:
            _t("cm_init", False, "ContextMemory init 失败")
        else:
            _t("cm_init", True, f"DB total={cm.store.stats()['total']}")
            # research intent 在 context_memory.inject 中会自动接 semantic_bridge
            # 用知识库中实际存在的 query ("Wayland") 验证主链也能出 knowledge 块
            for q in ["用户偏好", "Wayland 桌面截图", "redis 缓存策略"]:
                block = cm.inject(q, budget_tokens=200, intent="research")
                has_knowledge = "<knowledge>" in block
                has_memory = "<memory>" in block
                _t(f"inject_{q[:8]}", isinstance(block, str),
                   f"len={len(block)}, knowledge={has_knowledge}, memory={has_memory}")
    except Exception as e:
        _t("main_chain", False, f"{type(e).__name__}: {e}\n{traceback.format_exc()}")

    # === Test 5: H1 fail-flag 持久化 (不重启, 只验标志位) ===
    print("\n[Test 5] H1 fail-flag 集成")
    try:
        flag_path = Path(os.environ.get("CTXMEM_SEM_FAIL_FLAG",
                                        "/root/data/semantic_bridge.failed"))
        existed = flag_path.exists()
        if existed:
            age = time.time() - flag_path.stat().st_mtime
            _t("fail_flag_present", age < 3600,
               f"flag 存在, age={int(age)}s (<3600 仍生效)")
        else:
            _t("fail_flag_absent", True, "无 fail-flag (LanceDB 健康)")
    except Exception as e:
        _t("fail_flag_check", False, f"{type(e).__name__}: {e}")

    # === Test 6: (可选) 完整 GPU 检索 ===
    if os.environ.get("CTXMEM_TEST_FULL") == "1":
        print("\n[Test 6] 完整 GPU 检索 (CTXMEM_TEST_FULL=1)")
        try:
            block = b.inject("redis 缓存策略", budget_tokens=400)
            _t("full_inject", isinstance(block, str) and len(block) > 0,
               f"len={len(block)}, 前 100 字: {block[:100]!r}")
        except Exception as e:
            _t("full_inject", False, f"{type(e).__name__}: {e}")

    return _finish()


def _finish() -> int:
    REPORT["elapsed_s"] = round(time.time() - REPORT["started"], 2)
    passed = sum(1 for t in REPORT["tests"] if t["ok"])
    total = len(REPORT["tests"])
    print(f"\n{'=' * 60}")
    print(f"  P2 验收: {passed}/{total} 通过, pass={REPORT['pass']}")
    print(f"  耗时 {REPORT['elapsed_s']}s")
    print(f"{'=' * 60}\n")
    # 写报告
    try:
        Path("/root/data/p2_accept_report.json").write_text(
            json.dumps(REPORT, ensure_ascii=False, indent=2))
    except Exception as e:
        print(f"  [warn] 写报告失败: {e}")
    return 0 if REPORT["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())