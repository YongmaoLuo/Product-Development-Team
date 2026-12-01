"""The version-keyed snapshot cache (task 12 / repair-06).

Why this file exists
--------------------

``build_plan_status`` assembles a snapshot out of five stores and a file.
The card polls it, the roster polls it, and three status endpoints poll
it — so the assembly runs a lot, and the answer it produces changes
only when the plan changes.

That is what a cache is for, and it is also what a cache is dangerous
for: a cached answer that outlives the state it describes is a reader
being told about a plan that no longer looks like that.  The cache is
therefore **keyed by the record's own version**, and every read
compares the entry it holds against the record as it stands *now*:

* the entry carries the triple the snapshot was assembled from —
  ``(version, phase, executor_epoch)``;
* the reader reads the record's triple (one row, one query) and
  compares;
* a difference means the entry describes a state that no longer exists,
  so the snapshot is rebuilt.

The write path's invalidation is the other half: the authority drops
the entry of the plan it wrote, after the commit.  The comparison is
what makes the cache safe even when that half is missing — a write
that reached around the authority does not drop the entry, but it does
change the record, and the record is what the reader compares against.

What these tests pin
--------------------

* a second read of an unchanged plan returns the **same object**;
* a write through the authority moves the version, and the next read
  sees it;
* a write that **bypassed** the authority still forces a rebuild,
  because the version comparison does not care who wrote the row;
* the entry carries the triple, and a difference in any of its three
  parts is a difference;
* the invalidation drops the entry;
* the cache describes **one file**: an entry left over from another
  database must not be served for a plan of the same name in this one.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from tests.fixtures.authority_harness import insert_plan_routing_row

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


# ---------------------------------------------------------------------------
# The cache hit
# ---------------------------------------------------------------------------


def test_cache_returns_same_snapshot(isolated_data_root, make_plan):
    """Two reads of an unchanged plan return the SAME object.

    Not "the same facts" — the same object.  A reader that got a
    second, equal answer would have done the work twice for nothing,
    and the two objects would be two answers that could drift apart
    from here on.
    """
    from plan_status import build_plan_status

    plan_id = make_plan(phase="executing", version=7, epoch=2)

    first = build_plan_status(plan_id)
    second = build_plan_status(plan_id)

    assert second is first, (
        "the second read of an unchanged plan rebuilt the snapshot — the "
        "cache is not doing its job"
    )


# ---------------------------------------------------------------------------
# The write
# ---------------------------------------------------------------------------


def test_apply_then_read_sees_new_version(isolated_data_root, make_plan):
    """A write through the authority moves the version, and the read sees it.

    The version is the counter every state write moves, so it is the
    one number that says "this snapshot was assembled from the record
    as it stands now".
    """
    from plan_status import build_plan_status
    from state_authority import Actor, Expectation, Transition, apply

    plan_id = make_plan(phase="executing", version=3, epoch=1)
    assert build_plan_status(plan_id).version == 3

    result = apply(
        plan_id,
        Expectation(phase="executing", version=3),
        Transition(target_phase="completed", reason="cache_probe"),
        Actor(role="route"),
    )
    assert result.ok is True, result.code
    assert result.version == 4

    after = build_plan_status(plan_id)
    assert after.version == 4
    assert after.phase == "completed"


def test_direct_db_write_still_rebuilds(isolated_data_root, make_plan):
    """A write that bypassed the authority still forces a rebuild.

    This is the case the cache cannot delegate to anybody else: the
    write did not go through the door that drops the entry, so the
    entry is still there — and it describes the plan as it was before
    the write.  The reader has to notice on its own, which it can only
    do by comparing the record.

    The comparison is on the triple, so a write that moves the version
    alone is enough; the phase moves too, so both halves of the
    comparison are exercised.
    """
    from plan_status import build_plan_status

    plan_id = make_plan(phase="executing", version=3)
    first = build_plan_status(plan_id)
    assert first.version == 3

    conn = sqlite3.connect(str(isolated_data_root.state_db))
    try:
        conn.execute(
            "UPDATE plan_routing SET version = version + 1, current_phase = ? "
            "WHERE plan_id = ?",
            ("queued", plan_id),
        )
        conn.commit()
    finally:
        conn.close()

    second = build_plan_status(plan_id)
    assert second is not first, (
        "the reader was served the pre-write snapshot — the version "
        "comparison did not happen"
    )
    assert second.version == 4
    assert second.phase == "queued"


# ---------------------------------------------------------------------------
# The triple
# ---------------------------------------------------------------------------


def test_the_entry_carries_the_freshness_triple(isolated_data_root, make_plan):
    """The entry remembers all three facts, and all three are compared.

    The version alone is not enough: a write that bypassed the
    authority may move the phase without moving the version, and a
    takeover changes the generation without changing either.  A
    comparison that looked at one field would miss one of those.
    """
    import plan_status

    plan_id = make_plan(phase="executing", version=7, epoch=2)
    snapshot = plan_status.build_plan_status(plan_id)

    assert plan_status.cached_snapshot_if_current(
        plan_id, (7, "executing", 2)
    ) is snapshot

    # A different version.
    assert plan_status.cached_snapshot_if_current(
        plan_id, (8, "executing", 2)
    ) is None
    # A different phase.
    assert plan_status.cached_snapshot_if_current(
        plan_id, (7, "queued", 2)
    ) is None
    # A different generation.
    assert plan_status.cached_snapshot_if_current(
        plan_id, (7, "executing", 3)
    ) is None


def test_the_triple_is_read_from_the_record(isolated_data_root, make_plan):
    """The triple a reader compares against is the record's own.

    Read out of the database rather than out of the cache, and read as
    one query — the price of the probe, and the reason the probe is
    worth doing.
    """
    import plan_status

    plan_id = make_plan(phase="executing", version=7, epoch=2)
    plan_status.build_plan_status(plan_id)

    assert plan_status.snapshot_freshness_triple(plan_id) == (7, "executing", 2)


def test_a_plan_with_no_record_has_an_empty_triple(isolated_data_root):
    """No row → no version, no phase, no generation.

    The triple of a plan that has never been written is still a
    triple, and it is the one a cached "empty" snapshot was assembled
    from — so the probe matches it and the empty answer is served
    instead of being rebuilt on every poll.
    """
    import plan_status

    assert plan_status.snapshot_freshness_triple("no-such-plan") == (0, "", 0)


# ---------------------------------------------------------------------------
# The invalidation
# ---------------------------------------------------------------------------


def test_invalidation_drops_the_entry(isolated_data_root, make_plan):
    """The write path's half: drop the entry, and it is gone.

    The authority calls this after the commit, so a reader that arrives
    between the commit and the next version bump cannot be served the
    pre-write answer.
    """
    import plan_status

    plan_id = make_plan(phase="executing", version=7, epoch=2)
    plan_status.build_plan_status(plan_id)
    assert plan_status.cached_snapshot_if_current(
        plan_id, (7, "executing", 2)
    ) is not None

    plan_status.invalidate_plan_snapshot(plan_id)

    assert plan_status.cached_snapshot_if_current(
        plan_id, (7, "executing", 2)
    ) is None


# ---------------------------------------------------------------------------
# The cache describes one file
# ---------------------------------------------------------------------------


def test_the_cache_does_not_leak_across_databases(
    isolated_data_root, make_plan, monkeypatch, tmp_path
):
    """An entry from another database is not served for this one's plan.

    The entries describe rows in ONE file.  A process that starts
    pointing at another file — a test sandbox, a second data root — is
    looking at a different set of plans, and an entry left over from the
    previous file would be served for a plan whose row this instance
    has never read.

    The plan below exists in BOTH files, with the same version and the
    same generation, and a different phase: without the alignment the
    first file's answer would be served for the second file's plan.
    """
    import plan_status

    plan_id = make_plan(phase="executing", version=7, epoch=2)
    first = plan_status.build_plan_status(plan_id)
    assert plan_status.cached_snapshot_if_current(
        plan_id, (7, "executing", 2)
    ) is first

    other_db = tmp_path / "other" / "state.db"
    other_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(other_db))
    try:
        conn.execute(
            "CREATE TABLE plan_routing ("
            "plan_id TEXT PRIMARY KEY, current_phase TEXT, "
            "version INTEGER, executor_epoch INTEGER)"
        )
        insert_plan_routing_row(
            conn,
            plan_id,
            current_phase="queued",
            version=7,
            executor_epoch=2,
        )
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr("server._state_db_path", lambda request=None: other_db)

    triple = plan_status.snapshot_freshness_triple(plan_id)
    assert triple == (7, "queued", 2), (
        "the triple must be read out of the file this instance points at"
    )
    assert plan_status.cached_snapshot_if_current(plan_id, triple) is None, (
        "the entry that described the first file's row was served for the "
        "second file's plan"
    )
