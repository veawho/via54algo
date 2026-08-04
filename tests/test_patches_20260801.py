#!/usr/bin/env python3
"""Regression tests for the 2026-08-01 experience-integration patches.

Covers the 4 patches from the algorithm-learning-chain audit:
  ① feishu/discord classify_intent -> classify
  ② /correct feedback command (record_feedback wiring)
  ③ feedback() mirrors corrected examples into LanceDB
  ④ KNN pre-retrieval before _classify_ml()

Run with: sudo -n env HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
    PYTHONDONTWRITEBYTECODE=1 /usr/local/lib/hermes-agent/venv/bin/python \
    /root/test_patches_20260801.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, "/root")

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"{mark} {name}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


def test_patch1_classify_intent_removed() -> None:
    """Feishu/Discord must call the real classify(), not the old name."""
    import ast

    for path in ("/root/feishu_adapter.py", "/root/discord_adapter.py"):
        tree = ast.parse(open(path).read())
        bad = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", "") == "classify_intent"
        ]
        check(f"patch1: no classify_intent in {os.path.basename(path)}", not bad,
              f"lines {bad}")
        good = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", "") == "classify"
        ]
        check(f"patch1: classify() used in {os.path.basename(path)}", bool(good),
              f"lines {good}")


def test_patch2_correct_command_registered() -> None:
    """telegram_adapter must register /correct and define its handler."""
    src = open("/root/telegram_adapter.py").read()
    check("patch2: CommandHandler correct registered",
          'CommandHandler("correct"' in src)
    check("patch2: handle_correct defined", "async def handle_correct" in src)
    check("patch2: LAST_CLASSIFICATION store", "LAST_CLASSIFICATION" in src)
    check("patch2: record_feedback called", "record_feedback(" in src)


def test_patch2_record_feedback_roundtrip() -> None:
    """record_feedback must persist + trigger online partial_fit."""
    import algorithm_router

    result = algorithm_router.record_feedback(
        query="run pytest for the patch test",
        predicted="generic_chat",
        correct="test_run",
        user_id="patch-test",
        channel="telegram",
        confidence=0.4,
    )
    rec = result.get("record", {})
    check("patch2: record persisted",
          rec.get("query") == "run pytest for the patch test"
          and rec.get("correct") == "test_run",
          f"record={rec.get('query')}->{rec.get('correct')}")
    check("patch2: online updated", result.get("online", {}).get("updated") is True,
          f"online={result.get('online')}")
    check("patch2: confidence carried", rec.get("confidence") == 0.4,
          f"conf={rec.get('confidence')}")


def test_patch3_feedback_mirrors_lancedb() -> None:
    """A corrected example must land in the LanceDB chunk table."""
    import json

    sys.path.insert(0, "/root/knowledge/src")
    from knowledge.store import lance, settings as ksettings

    db = lance()
    name = ksettings.lancedb_table
    if name not in db.table_names():
        check("patch3: lancedb table exists", False, "table missing")
        return
    tbl = db.open_table(name)
    # Scan recent rows for our patch-test marker (meta.kind == feedback).
    found = False
    try:
        data = tbl.to_arrow().to_pylist()
        for row in data[-50:]:
            meta = json.loads(row.get("meta") or "{}")
            if meta.get("kind") == "feedback" and meta.get("intent") == "test_run":
                found = True
                break
    except Exception as e:
        check("patch3: scan", False, str(e))
        return
    check("patch3: feedback row in lancedb", found,
          "no meta.kind=feedback row in last 50")


def test_patch4_knn_lookup_interface() -> None:
    """_knn_lookup must exist, be callable, and return (intent, sim)."""
    import algorithm_router

    check("patch4: _knn_lookup defined", hasattr(algorithm_router, "_knn_lookup"))
    if hasattr(algorithm_router, "_knn_lookup"):
        intent, sim = algorithm_router._knn_lookup("run pytest in the project")
        check("patch4: _knn_lookup returns tuple", isinstance(intent, (str, type(None)))
              and isinstance(sim, float),
              f"got ({intent!r}, {sim!r})")


def test_patch4_online_model_is_sgd() -> None:
    """Online model must be SGDClassifier (partial_fit-capable)."""
    from learnable_router import OnlineClassifier

    import numpy as np

    model = OnlineClassifier(n_features=8, n_classes=3)
    X = np.array([[1.0, 0.0], [0.0, 1.0], [1.0, 1.0]], dtype=np.float32)
    y = np.array([0, 1, 2], dtype=np.int64)
    model.partial_fit(X, y)
    model.partial_fit(np.array([[0.9, 0.1]], dtype=np.float32), np.array([0], dtype=np.int64))
    proba = model.predict_proba(np.array([[1.0, 0.0]], dtype=np.float32))
    check("patch4: partial_fit works", proba.shape == (1, 3),
          f"proba={proba.shape}")
    check("patch4: model is SGD", type(model._model).__name__ == "SGDClassifier",
          type(model._model).__name__)


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for test in tests:
        try:
            test()
        except Exception as e:
            import traceback
            traceback.print_exc()
            check(test.__name__, False, str(e))
    print(f"\n{'FAIL' if FAILED else 'OK'}: {len(tests) - len(FAILED)}/{len(tests)} patch tests")
    raise SystemExit(1 if FAILED else 0)


if __name__ == "__main__":
    main()
