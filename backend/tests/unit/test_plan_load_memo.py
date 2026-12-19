"""The scheduler's per-plan load is memoised — and the memo is dropped
the moment the data moves.

2026-12-19: ``server._plan_load`` took **191ms**, of which **177ms** was
the verification read (one 23MB JSON column decoded on every read).
The scheduler asks for the load of every live plan on every snapshot,
so that read was the whole cost of the fleet reading.

The memo is not a second answer: it is **the same answer**, held for at
most :data:`server._PLAN_LOAD_MEMO_TTL_SECONDS`, and dropped the moment
the fingerprint says the data moved.  What this file holds down:

1. the second read inside the TTL does not read again;
2. a change in the plan's own files is visible **at once** — the memo
   does not cover it;
3. the memo does not outlive its TTL.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Dict, List

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import server  # noqa: E402

PLAN_ID = "memo-plan"


def _plan_dir() -> Path:
    return server.PLANS_DIR / PLAN_ID


def _reads(monkeypatch) -> List[str]:
    """Count the reads the load is made of.

    The load is the task rows plus the verification points; both are
    patched so the test does not need a plan, a database or a round.
    """
    seen: List[str] = []

    def task_rows(plan_id: str) -> Dict[str, Any]:
        seen.append("tasks:" + plan_id)
        return {}

    def verification_points(plan_id: str) -> int:
        seen.append("verification:" + plan_id)
        return 0

    monkeypatch.setattr(server, "_read_task_rows", task_rows)
    monkeypatch.setattr(server, "_verification_points_in_progress", verification_points)
    return seen


def _prepare(monkeypatch, tmp_path: Path) -> List[str]:
    """Point the plans root at a tmp tree and start from a cold memo."""
    monkeypatch.setattr("server.PLANS_DIR", tmp_path)
    _plan_dir().mkdir(parents=True, exist_ok=True)
    with server._PLAN_LOAD_MEMO_LOCK:
        server._PLAN_LOAD_MEMO.clear()
    seen = _reads(monkeypatch)
    return seen


def test_the_load_is_answered_from_the_memo(monkeypatch, tmp_path) -> None:
    """A second read inside the TTL does not read the world again.

    The scheduler asks for the load of every live plan on every
    snapshot; the snapshots come closer together than the verification
    read takes, so the reads pile up.
    """
    seen = _prepare(monkeypatch, tmp_path)

    server._plan_load(PLAN_ID)
    server._plan_load(PLAN_ID)

    assert len(seen) == 2, (
        "the load was read {0} times for two reads inside the TTL; the "
        "memo did not hold".format(len(seen))
    )


def test_a_change_in_the_plans_own_files_is_visible_at_once(
    monkeypatch, tmp_path
) -> None:
    """A file that moved is not covered by the memo.

    The memo's fingerprint is the marks of the plan's own files (and of
    the state database): a file that grew or was rewritten moves them,
    and the next read answers about the world as it is now.
    """
    seen = _prepare(monkeypatch, tmp_path)

    server._plan_load(PLAN_ID)
    assert len(seen) == 2

    (_plan_dir() / "tasks.json").write_text("[]", encoding="utf-8")
    server._plan_load(PLAN_ID)

    assert len(seen) == 4, (
        "the change was covered by the memo: the load was read {0} times "
        "for two reads and one change".format(len(seen))
    )


def test_the_memo_does_not_outlive_its_ttl(monkeypatch, tmp_path) -> None:
    """A memo older than the TTL is not answered from.

    The TTL is the bound on what the fingerprint cannot see.  A plan
    whose files the fingerprint cannot mark (a write that does not move
    a mark) must still be re-read once the bound is reached.
    """
    seen = _prepare(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_PLAN_LOAD_MEMO_TTL_SECONDS", 0.0)

    server._plan_load(PLAN_ID)
    server._plan_load(PLAN_ID)

    assert len(seen) == 4, (
        "the memo outlived its TTL: the load was read {0} times for two "
        "reads".format(len(seen))
    )


def test_the_memo_carries_the_value_it_read(monkeypatch, tmp_path) -> None:
    """The memo answers with the number that was read, not with another.

    A memo that carried the wrong number would be a lie the scheduler
    would act on.
    """
    _prepare(monkeypatch, tmp_path)
    values = {"count": 3}

    monkeypatch.setattr(
        server,
        "_verification_points_in_progress",
        lambda plan_id: values["count"],
    )

    first = server._plan_load(PLAN_ID)
    values["count"] = 9
    second = server._plan_load(PLAN_ID)

    assert first == 3
    assert second == 3, (
        "the memo answered {0} instead of the {1} it read".format(second, first)
    )
    assert time.monotonic() > 0
