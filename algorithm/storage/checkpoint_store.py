#!/usr/bin/env python3
"""CheckpointStore — turn-level Agent state persistence (langgraph checkpoint simplified).

Why this exists (vs langgraph checkpoint ~1500 LOC):
    - langgraph's checkpoint is built for graph state machines with
      channel-based replay, fork/branch support, and time-travel debugging.
      We are a Telegram/Discord/Feishu bot where each AgentState is at most
      10 turns of simple conversation context. We don't need fork/branch.
    - We DO need: (1) crash recovery — if a worker dies mid-loop, the next
      worker picks up where it left off, and (2) cross-process visibility —
      so multiple workers can see "what was user X doing 5 turns ago".
    - Both are achievable with one SQLite table that maps (run_id, turn) →
      serialized AgentState. No graph traversal, no fork, no time-travel.

Design constraints:
    - SQLite is already the memory engine's factsource. Same file.
    - Schema is JSON-serialized so adding fields doesn't break old rows.
    - Indexed by run_id + turn for O(log n) retrieval.
    - Retention: configurable max_turns per run, oldest auto-pruned.
    - Best-effort: a failed checkpoint must NEVER block the agent loop
      (langgraph does the same — checkpoint is observable, not blocking).

Surface area:
    class CheckpointStore
        save(state: AgentState)         — persist current turn
        load(run_id) -> List[AgentState] — full history for a run
        load_last(run_id) -> AgentState  — most recent turn (None if absent)
        list_runs(limit) -> List[str]    — recent run_ids (for diagnostics)
        prune(run_id, max_turns)         — keep only the latest N turns
        close()                          — close SQLite connection

Schema:
    CREATE TABLE IF NOT EXISTS checkpoints (
        run_id     TEXT NOT NULL,
        turn       INTEGER NOT NULL,
        channel    TEXT,
        user_id    TEXT,
        payload    TEXT NOT NULL,      -- JSON-serialized AgentState
        created_at REAL NOT NULL,
        PRIMARY KEY (run_id, turn)
    );
    CREATE INDEX IF NOT EXISTS idx_checkpoints_created
        ON checkpoints(created_at);
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

# ── 跨平台路径引导 ──
try:
    from platform_paths import DATA_DIR as _PP_DATA_DIR, bootstrap_algorithm_path
    bootstrap_algorithm_path()
except ImportError:
    _PP_DATA_DIR = Path("/root/data")
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path
from typing import List, Optional

log = logging.getLogger("checkpoint-store")


# ---------------------------------------------------------------------------
# Defaults — all overridable via env vars
# ---------------------------------------------------------------------------

DEFAULT_DB = os.environ.get(
    "CHECKPOINT_DB", str(_PP_DATA_DIR / "algorithm_bot.db")
)
DEFAULT_MAX_TURNS = int(os.environ.get("CHECKPOINT_MAX_TURNS", "32"))


# ---------------------------------------------------------------------------
# CheckpointStore
# ---------------------------------------------------------------------------

class CheckpointStore:
    """SQLite-backed turn-level Agent state persistence.

    Each `save(state)` writes one row keyed by (state.run_id, state.turn).
    Each `load(run_id)` returns the full history in turn order.

    This class is intentionally simple. It does NOT implement:
        - Fork / branch (langgraph has this; we don't need it)
        - Time-travel (langgraph has this; we don't need it)
        - Channel-based replay (langgraph has this; we don't need it)
    What it DOES give us:
        - Crash recovery: load_last(run_id) → continue from there
        - Cross-process visibility: any worker can read any run
        - Bounded storage: prune(run_id, max_turns) caps memory usage
    """

    def __init__(self, db_path: str = DEFAULT_DB, max_turns: int = DEFAULT_MAX_TURNS):
        self.db_path = Path(db_path)
        self.max_turns = max_turns
        self._conn: Optional[sqlite3.Connection] = None
        self._ensure_schema()
        log.info("CheckpointStore ready: db=%s max_turns=%d", self.db_path, self.max_turns)

    # ---- connection management ----

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
        return self._conn

    def _ensure_schema(self) -> None:
        """Create tables if missing. Safe to call repeatedly."""
        try:
            conn = self._connect()
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS checkpoints (
                    run_id     TEXT NOT NULL,
                    turn       INTEGER NOT NULL,
                    channel    TEXT,
                    user_id    TEXT,
                    payload    TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (run_id, turn)
                );
                CREATE INDEX IF NOT EXISTS idx_checkpoints_created
                    ON checkpoints(created_at);
                CREATE INDEX IF NOT EXISTS idx_checkpoints_user
                    ON checkpoints(user_id, created_at);
            """)
            conn.commit()
        except Exception as e:
            log.warning("CheckpointStore schema init failed (non-fatal): %s", e)

    # ---- core API ----

    def save(self, state) -> bool:
        """Persist AgentState for the current (run_id, turn).

        Args:
            state: AgentState dataclass (from agent_loop.py) — duck-typed
                   so this module doesn't import agent_loop (avoid cycles).

        Returns:
            True on success, False on any error (best-effort, never raises).
        """
        try:
            conn = self._connect()
            payload = json.dumps(asdict(state), ensure_ascii=False)
            conn.execute(
                """
                INSERT OR REPLACE INTO checkpoints
                    (run_id, turn, channel, user_id, payload, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    state.run_id if hasattr(state, "run_id") else f"{state.channel}:{state.user_id}",
                    state.turn,
                    getattr(state, "channel", None),
                    getattr(state, "user_id", None),
                    payload,
                    time.time(),
                ),
            )
            conn.commit()
            # opportunistic prune
            run_id = state.run_id if hasattr(state, "run_id") else f"{state.channel}:{state.user_id}"
            self.prune(run_id, self.max_turns)
            return True
        except Exception as e:
            log.warning("CheckpointStore.save failed (non-fatal): %s", e)
            return False

    def load(self, run_id: str) -> List[dict]:
        """Return full history for a run_id, oldest turn first.

        Returns list of dicts (raw asdict output). Empty list if no rows.
        """
        try:
            conn = self._connect()
            rows = conn.execute(
                "SELECT payload FROM checkpoints WHERE run_id = ? ORDER BY turn ASC",
                (run_id,),
            ).fetchall()
            return [json.loads(r["payload"]) for r in rows]
        except Exception as e:
            log.warning("CheckpointStore.load failed: %s", e)
            return []

    def load_last(self, run_id: str) -> Optional[dict]:
        """Return the most recent turn for a run_id, or None if absent."""
        try:
            conn = self._connect()
            row = conn.execute(
                "SELECT payload FROM checkpoints WHERE run_id = ? ORDER BY turn DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if row is None:
                return None
            return json.loads(row["payload"])
        except Exception as e:
            log.warning("CheckpointStore.load_last failed: %s", e)
            return None

    def list_runs(self, limit: int = 50, since_hours: Optional[float] = None) -> List[dict]:
        """Return recent runs (most recent first) with turn count.

        Args:
            limit: max number of distinct runs to return
            since_hours: if set, only include runs with checkpoints in the
                last N hours (useful for "what's been happening lately")
        """
        try:
            conn = self._connect()
            if since_hours is not None:
                cutoff = time.time() - since_hours * 3600
                rows = conn.execute(
                    """
                    SELECT run_id, MAX(created_at) AS last_seen, COUNT(*) AS turns
                    FROM checkpoints
                    WHERE created_at >= ?
                    GROUP BY run_id
                    ORDER BY last_seen DESC
                    LIMIT ?
                    """,
                    (cutoff, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT run_id, MAX(created_at) AS last_seen, COUNT(*) AS turns
                    FROM checkpoints
                    GROUP BY run_id
                    ORDER BY last_seen DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            log.warning("CheckpointStore.list_runs failed: %s", e)
            return []

    def prune(self, run_id: str, max_turns: int) -> int:
        """Keep only the latest max_turns rows for a run_id.

        Returns number of rows deleted. Safe to call after every save.
        """
        try:
            conn = self._connect()
            cur = conn.execute(
                "SELECT COUNT(*) AS n FROM checkpoints WHERE run_id = ?",
                (run_id,),
            )
            n = cur.fetchone()["n"]
            if n <= max_turns:
                return 0
            excess = n - max_turns
            cur = conn.execute(
                """
                DELETE FROM checkpoints
                WHERE run_id = ? AND turn IN (
                    SELECT turn FROM checkpoints WHERE run_id = ?
                    ORDER BY turn ASC LIMIT ?
                )
                """,
                (run_id, run_id, excess),
            )
            conn.commit()
            deleted = cur.rowcount
            if deleted:
                log.debug("pruned %d old turns for run_id=%s", deleted, run_id)
            return deleted
        except Exception as e:
            log.warning("CheckpointStore.prune failed: %s", e)
            return 0

    def close(self) -> None:
        """Close the SQLite connection. Idempotent."""
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


# ---------------------------------------------------------------------------
# Singleton accessor — same pattern as Phase 2's get_selector()
# ---------------------------------------------------------------------------

_INSTANCE: Optional[CheckpointStore] = None


def get_checkpoint_store() -> CheckpointStore:
    """Return a process-wide CheckpointStore singleton.

    Safe to call from any module. The first call initializes the schema.
    """
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = CheckpointStore()
    return _INSTANCE


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys
    from dataclasses import dataclass, field

    @dataclass
    class _TestState:
        run_id: str = "test-run-1"
        turn: int = 0
        channel: str = "telegram"
        user_id: str = "u1"
        message: str = ""
        history: list = field(default_factory=list)

    cs = CheckpointStore(db_path="/tmp/test-checkpoint.db", max_turns=5)
    # write 8 turns, should prune to 5
    for i in range(8):
        s = _TestState(turn=i, message=f"hello {i}")
        cs.save(s)
    runs = cs.list_runs(limit=10)
    print(f"runs after 8 saves: {runs}")
    history = cs.load("test-run-1")
    print(f"history turns: {[h['turn'] for h in history]}")
    assert len(history) == 5, f"expected 5 turns after prune, got {len(history)}"
    last = cs.load_last("test-run-1")
    print(f"last turn: {last['turn']}, message: {last['message']}")
    assert last["turn"] == 7, f"expected turn=7, got {last['turn']}"
    print("OK — checkpoint store self-test passed")
    cs.close()
    Path("/tmp/test-checkpoint.db").unlink(missing_ok=True)
    sys.exit(0)