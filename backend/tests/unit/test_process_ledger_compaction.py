"""A ledger's history is only worth keeping while something in it is alive.

Why these tests exist
---------------------
The ledger is append-only and nothing ever took its history off it.  A
plan that ran a few dozen rounds keeps every spawn, every exit and every
reaper's note for ever: 2026-12-25 measured 120 ledgers holding 550 MB
in total, 91 of them over 100 KB.  The file is read whole on a cold
cache, so a ledger that only grows is a ledger that gets slower to
read for every round it will never run again — and the shutdown sweep
that has to read those files is what timed out.

So a ledger that says "nothing of ours is running" and is bigger than
the threshold is emptied.  A ledger with anything alive in it is left
exactly as it is: the history is the evidence of that process.

What the tests hold down:

* a dead ledger over the threshold is emptied, and the caller can tell
  it was (the two numbers differ);
* a ledger with a live record is left alone;
* a small ledger is left alone — a rewrite is not free;
* the compacted ledger still answers, and still takes new events;
* a compaction that fails is reported, not raised.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import process_ledger as ledger


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _dead_ledger(plan_dir: Path, *, target_bytes: int) -> Path:
    """A ledger with a lot of history and nothing alive in it.

    Every line is an ``exit`` for a pid that was never spawned: it is
    evidence that something happened, and it puts nothing in the live
    set — exactly what a finished plan's history looks like.
    """
    plan_dir.mkdir(parents=True, exist_ok=True)
    path = plan_dir / ledger.LEDGER_FILENAME
    line = (
        json.dumps(
            {"event": "exit", "ts": 1.0, "terminal": True, "pid": 999_999}
        )
        + "\n"
    )
    with path.open("w", encoding="utf-8") as handle:
        written = 0
        while written < target_bytes:
            handle.write(line)
            written += len(line)
    return path


def _record(plan_id: str, pid: int = 4242) -> ledger.ProcessRecord:
    """A spawn record for a process that is still running."""
    return ledger.ProcessRecord(
        plan_id=plan_id,
        role="executor",
        pid=pid,
        pgid=pid,
        create_time=1.0,
        cmdline=("/bin/sleep", "30"),
        cwd="",
        owner_pid=os.getpid(),
        owner_role="backend",
    )


# ---------------------------------------------------------------------------
# the compaction
# ---------------------------------------------------------------------------


def test_a_dead_ledger_over_the_threshold_is_emptied(tmp_path):
    """死账本超过阈值 → 清空，而且调用方看得出来。"""
    plan_dir = tmp_path / "p1"
    path = _dead_ledger(plan_dir, target_bytes=ledger.COMPACT_MIN_BYTES + 4096)
    before = path.stat().st_size
    assert before > ledger.COMPACT_MIN_BYTES

    assert ledger.live_records(plan_dir) == {}, (
        "the fixture must really be dead — a ledger with a live record is "
        "not the case under test"
    )

    reported_before, after = ledger.compact_if_dead(plan_dir)

    assert reported_before == before, (
        "the caller must be told the size it started from; it was told "
        f"{reported_before}"
    )
    assert after < before, (
        f"the compacted ledger must be smaller; it is {after} bytes"
    )
    assert path.stat().st_size == after


def test_a_ledger_with_a_live_record_is_left_alone(tmp_path):
    """有存活记录 → 一个字节都不动。"""
    plan_dir = tmp_path / "p1"
    _dead_ledger(plan_dir, target_bytes=ledger.COMPACT_MIN_BYTES + 4096)
    ledger.record_spawn(plan_dir, _record("p1"))
    path = ledger.ledger_path(plan_dir)
    before = path.stat().st_size

    result = ledger.compact_if_dead(plan_dir)

    assert result == (before, before), (
        "a ledger with a live record must not be compacted; it reported "
        f"{result!r}"
    )
    assert path.stat().st_size == before
    assert 4242 in ledger.live_records(plan_dir), (
        "the live record must still be there after the compaction attempt"
    )


def test_a_small_ledger_is_left_alone(tmp_path):
    """小于阈值的账本不动 —— 一次重写不是免费的。"""
    plan_dir = tmp_path / "p1"
    path = _dead_ledger(plan_dir, target_bytes=1024)
    before = path.stat().st_size

    result = ledger.compact_if_dead(plan_dir)

    assert result == (before, before)
    assert path.stat().st_size == before


def test_a_missing_ledger_is_not_an_error(tmp_path):
    """没有台账 → (0, 0)，不抛。"""
    assert ledger.compact_if_dead(tmp_path / "nope") == (0, 0)


# ---------------------------------------------------------------------------
# the compacted ledger still works
# ---------------------------------------------------------------------------


def test_the_compacted_ledger_still_answers_and_still_takes_events(tmp_path):
    """压缩之后：live_records 仍然对，新的事件仍然写得进、读得出。"""
    plan_dir = tmp_path / "p1"
    _dead_ledger(plan_dir, target_bytes=ledger.COMPACT_MIN_BYTES + 4096)

    # The reader's fold is cached.  The compaction must not leave that
    # cache answering with the pre-compaction ledger.
    assert ledger.live_records(plan_dir) == {}
    ledger.compact_if_dead(plan_dir)
    assert ledger.live_records(plan_dir) == {}, (
        "a compacted ledger has nothing alive in it — the reader must say "
        "so, not answer with the fold it cached before the rewrite"
    )

    ledger.record_spawn(plan_dir, _record("p1"))

    live = ledger.live_records(plan_dir)
    assert 4242 in live, (
        "an event written after the compaction must be read back; the live "
        f"set was {sorted(live)!r}"
    )


# ---------------------------------------------------------------------------
# a failure is reported, not raised
# ---------------------------------------------------------------------------


class _OsWithoutReplace:
    """``os`` with ``replace`` broken — the rename is what fails."""

    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        if name == "replace":
            raise OSError("no space left on device")
        return getattr(self._real, name)


def test_a_failed_compaction_is_reported_not_raised(tmp_path, monkeypatch):
    """写失败只记一条 warning，不抛，账本原样留下。"""
    plan_dir = tmp_path / "p1"
    path = _dead_ledger(plan_dir, target_bytes=ledger.COMPACT_MIN_BYTES + 4096)
    before = path.stat().st_size

    monkeypatch.setattr(ledger, "os", _OsWithoutReplace(ledger.os))

    result = ledger.compact_if_dead(plan_dir)

    assert result == (before, before), (
        "a failed compaction must report the size it did not change; it "
        f"reported {result!r}"
    )
    assert path.stat().st_size == before, (
        "a failed compaction must leave the ledger as it was"
    )
    leftovers = list(plan_dir.glob("*.compact.tmp"))
    assert leftovers == [], (
        f"a failed compaction must not leave a temporary file behind; "
        f"{[str(p) for p in leftovers]!r}"
    )
