#!/usr/bin/env python3
"""Test Phase 3 Task 10 — CheckpointStore (langgraph checkpoint simplified).

Validates:
    - save / load / load_last roundtrip
    - prune keeps only the latest max_turns
    - list_runs returns recent runs
    - best-effort: never raises on errors
    - cross-process visibility: a second store reading same DB sees writes
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "algorithm" / "storage"))
sys.path.insert(0, str(Path(__file__).parent))

from checkpoint_store import CheckpointStore, get_checkpoint_store


@dataclass
class _TestState:
    run_id: str
    turn: int
    channel: str = "telegram"
    user_id: str = "u1"
    message: str = ""
    history: list = field(default_factory=list)


def test_basic_roundtrip():
    """save → load returns matching state list."""
    db = str(Path(tempfile.gettempdir()) / "test-cp-roundtrip.db")
    Path(db).unlink(missing_ok=True)
    cs = CheckpointStore(db_path=db, max_turns=10)
    for i in range(3):
        cs.save(_TestState(run_id="r1", turn=i, message=f"m{i}"))
    history = cs.load("r1")
    assert len(history) == 3, f"expected 3 turns, got {len(history)}"
    assert [h["turn"] for h in history] == [0, 1, 2]
    assert [h["message"] for h in history] == ["m0", "m1", "m2"]
    cs.close()
    Path(db).unlink(missing_ok=True)
    print("  ✓ basic roundtrip")


def test_load_last_returns_highest_turn():
    """load_last returns the highest turn, not the first."""
    db = str(Path(tempfile.gettempdir()) / "test-cp-last.db")
    Path(db).unlink(missing_ok=True)
    cs = CheckpointStore(db_path=db, max_turns=10)
    # save out of order to test ordering robustness
    for t in [0, 2, 1, 4, 3]:
        cs.save(_TestState(run_id="r1", turn=t, message=f"turn-{t}"))
    last = cs.load_last("r1")
    assert last is not None
    assert last["turn"] == 4, f"expected turn=4, got {last['turn']}"
    assert last["message"] == "turn-4"
    cs.close()
    Path(db).unlink(missing_ok=True)
    print("  ✓ load_last returns highest turn")


def test_prune_keeps_latest_n():
    """With max_turns=5, saving 10 should prune to 5."""
    db = str(Path(tempfile.gettempdir()) / "test-cp-prune.db")
    Path(db).unlink(missing_ok=True)
    cs = CheckpointStore(db_path=db, max_turns=5)
    for i in range(10):
        cs.save(_TestState(run_id="r1", turn=i))
    history = cs.load("r1")
    assert len(history) == 5, f"expected 5 after prune, got {len(history)}"
    # the OLDEST 5 turns (0..4) should be pruned
    assert [h["turn"] for h in history] == [5, 6, 7, 8, 9], \
        f"expected turns 5-9, got {[h['turn'] for h in history]}"
    cs.close()
    Path(db).unlink(missing_ok=True)
    print("  ✓ prune keeps latest max_turns")


def test_list_runs_aggregates_by_run_id():
    """list_runs returns one row per distinct run_id with turn count."""
    db = str(Path(tempfile.gettempdir()) / "test-cp-listruns.db")
    Path(db).unlink(missing_ok=True)
    cs = CheckpointStore(db_path=db, max_turns=100)
    cs.save(_TestState(run_id="alice", turn=0))
    cs.save(_TestState(run_id="alice", turn=1))
    cs.save(_TestState(run_id="bob",   turn=0))
    cs.save(_TestState(run_id="bob",   turn=1))
    cs.save(_TestState(run_id="bob",   turn=2))
    runs = cs.list_runs(limit=10)
    by_id = {r["run_id"]: r["turns"] for r in runs}
    assert by_id.get("alice") == 2, f"alice turns: {by_id}"
    assert by_id.get("bob") == 3, f"bob turns: {by_id}"
    cs.close()
    Path(db).unlink(missing_ok=True)
    print("  ✓ list_runs aggregates by run_id")


def test_cross_process_visibility():
    """A second store instance sees writes from the first (same DB)."""
    db = str(Path(tempfile.gettempdir()) / "test-cp-cross.db")
    Path(db).unlink(missing_ok=True)
    cs1 = CheckpointStore(db_path=db, max_turns=10)
    cs2 = CheckpointStore(db_path=db, max_turns=10)
    cs1.save(_TestState(run_id="x", turn=0, message="from-cs1"))
    # cs2 should see it without any explicit sync
    last = cs2.load_last("x")
    assert last is not None
    assert last["message"] == "from-cs1"
    cs1.close()
    cs2.close()
    Path(db).unlink(missing_ok=True)
    print("  ✓ cross-process visibility")


def test_best_effort_no_raise():
    """save with a bad payload should NOT raise — best-effort guarantee."""
    db = str(Path(tempfile.gettempdir()) / "test-cp-besteffort.db")
    Path(db).unlink(missing_ok=True)
    cs = CheckpointStore(db_path=db, max_turns=10)
    # pass an object that is not dataclass-serializable
    class _Bad:
        def __repr__(self): return "bad"
        # no __dataclass_fields__ → asdict will fail
    bad = _Bad()
    # manually try — must not raise
    try:
        # simulate bad state (no dataclass fields)
        result = cs.save(bad)
        # may return False, that's OK
        assert result is False
    except Exception as e:
        raise AssertionError(f"save should not raise, got {e}")
    # a good save still works after a bad one
    cs.save(_TestState(run_id="r1", turn=0))
    assert len(cs.load("r1")) == 1
    cs.close()
    Path(db).unlink(missing_ok=True)
    print("  ✓ best-effort: bad save returns False, doesn't raise")


def test_singleton_accessor():
    """get_checkpoint_store() returns the same instance."""
    a = get_checkpoint_store()
    b = get_checkpoint_store()
    assert a is b, "singleton must be the same instance"
    print("  ✓ singleton accessor")


def test_crash_recovery_workflow():
    """Simulate worker crash mid-loop: new store picks up from load_last."""
    db = str(Path(tempfile.gettempdir()) / "test-cp-crash.db")
    Path(db).unlink(missing_ok=True)
    # Worker 1: runs turns 0-2, then "crashes" (process exits)
    worker1 = CheckpointStore(db_path=db, max_turns=10)
    for t in range(3):
        worker1.save(_TestState(run_id="session-A", turn=t, message=f"turn-{t}"))
    worker1.close()  # simulate process exit

    # Worker 2: starts fresh, recovers from last checkpoint
    worker2 = CheckpointStore(db_path=db, max_turns=10)
    last = worker2.load_last("session-A")
    assert last is not None
    assert last["turn"] == 2
    next_turn = last["turn"] + 1
    # continue from where worker 1 left off
    worker2.save(_TestState(run_id="session-A", turn=next_turn, message="resumed"))
    history = worker2.load("session-A")
    assert len(history) == 4
    assert history[-1]["message"] == "resumed"
    worker2.close()
    Path(db).unlink(missing_ok=True)
    print("  ✓ crash recovery: new worker resumes from load_last")


if __name__ == "__main__":
    print("Phase 3 — Task 10 CheckpointStore tests:")
    test_basic_roundtrip()
    test_load_last_returns_highest_turn()
    test_prune_keeps_latest_n()
    test_list_runs_aggregates_by_run_id()
    test_cross_process_visibility()
    test_best_effort_no_raise()
    test_singleton_accessor()
    test_crash_recovery_workflow()
    print("\n8/8 tests passed ✅")