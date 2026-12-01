"""The verification state lives in exactly one place.

``plan_verification`` is the authoritative home of a plan's
verification state (arch decision point 1).  The ``plan_routing`` row
used to carry a **mirror** of it — a JSON copy of the status, the
round, the cap and the stop reason — written by the verification
repository and by the verification loop through a raw
``UPDATE plan_routing SET verification = ?``.

That machine is gone (arch decision point 3).  Two stores, two
writers and two answers was the reason the summary endpoint and the
verification status endpoint could disagree about the same round; the
authoritative row wins now, and the routing column carries the frozen
**baseline** alone — a reviewed document and the hash it was frozen
from, which are not verification state and have no home in
``plan_verification``.

What is pinned here:

* the round reset writes the authoritative row and touches the routing
  row not at all;
* the stale-terminal repair does the same;
* the verification side reaches for no routing write of any kind — not
  through the authority, and not around it;
* the baseline write is the routing column's only writer, and it goes
  through the authority;
* a replay writes no routing row, so it cannot move the version of a
  row it did not change.

The mirror's disappearance has its own gate
(``backend/tests/static_gates/test_verification_mirror_write_removed.py``).
What this module pins is the half of the contract that gate cannot see
from the outside: that the *surviving* writers still write what they
are supposed to write, and only that.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

import state_authority

# ``server`` and ``verification_loop`` import each other, so the order
# matters: ``server`` first, then ``verification_loop`` finds the
# finished module in ``sys.modules`` instead of a half-built one.
import server  # noqa: F401
import verification_loop
from state_authority import ApplyResult
from state_machine.repositories.routing_repository import (
    RoutingRepository,
)
from state_machine.repositories.verification_repository import (
    VerificationRepository,
)


#: The backend package — the module that owns the mirror machine's
#: former home.
_BACKEND_DIR = Path(__file__).resolve().parents[2]


def _routing_row(state_db: Path, plan_id: str) -> dict[str, Any]:
    """The ``plan_routing`` row of ``plan_id`` as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_routing WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _verification_row(state_db: Path, plan_id: str) -> dict[str, Any]:
    """The ``plan_verification`` row of ``plan_id`` as a plain dict."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM plan_verification WHERE plan_id = ?", (plan_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _audit_rows(state_db: Path, plan_id: str) -> list[dict[str, Any]]:
    """Every ``state_audit`` row of ``plan_id``, oldest first."""
    conn = sqlite3.connect(str(state_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM state_audit WHERE plan_id = ? ORDER BY rowid",
            (plan_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _reasons(audit_rows: list[dict[str, Any]]) -> list[str]:
    """The ``reason`` each audit row carries."""
    return [json.loads(row["detail"]).get("reason") for row in audit_rows]


@pytest.fixture
def verification_repo(isolated_data_root):
    """A repository on the test's own database."""
    conn = isolated_data_root.connect()
    try:
        yield VerificationRepository(conn)
    finally:
        conn.close()


@pytest.fixture
def spy_apply(monkeypatch):
    """Record every call to the authority, and let it do the write."""
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_apply = state_authority.apply

    def _spy(*args: Any, **kwargs: Any) -> ApplyResult:
        calls.append((args, kwargs))
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(state_authority, "apply", _spy)
    return calls


# ---------------------------------------------------------------------------
# The verification side writes the authoritative row, and only that
# ---------------------------------------------------------------------------


def test_the_round_reset_writes_only_the_authoritative_row(
    isolated_data_root, verification_repo, make_plan, spy_apply
) -> None:
    """The reset rewrites the round counter — in the one row that holds it."""
    plan_id = make_plan(phase="verification", version=2)
    verification_repo.insert(
        plan_id,
        "failed",
        round=1,
        max_rounds=3,
        results={"status": "failed"},
    )

    verification_repo.reset_round_counter(plan_id, round_n=0, max_rounds=3)

    current = verification_repo.current(plan_id)
    assert current is not None
    assert current["verification_status"] == "pending"
    assert current["round"] == 0
    assert current["max_rounds"] == 3

    # The routing row carries no verification state any more, and the
    # write did not move it: a mirror is not a move, and there is no
    # mirror left to move it.
    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert not row.get("verification"), (
        "the verification state was written onto the routing row"
    )
    assert row["version"] == 2
    assert row["current_phase"] == "verification"


def test_the_repair_writes_only_the_authoritative_row(
    isolated_data_root, verification_repo, make_plan, spy_apply
) -> None:
    """The stale-terminal repair restores the verdict it just found."""
    plan_id = make_plan(phase="verification_running", version=2)
    verification_repo.insert(
        plan_id,
        "pending",
        results={
            "status": "passed",
            "recorded_by": "_persist_verification_terminal",
        },
    )

    previous = verification_repo.repair_stale_terminal_state(plan_id)

    assert previous == "pending"
    current = verification_repo.current(plan_id)
    assert current is not None
    assert current["verification_status"] == "passed"

    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert not row.get("verification"), (
        "the verification state was written onto the routing row"
    )
    assert row["version"] == 2
    assert row["current_phase"] == "verification_running"


def test_the_reset_of_a_plan_without_a_routing_row_is_a_no_op(
    isolated_data_root, verification_repo, spy_apply
) -> None:
    """There is no routing row to write to — and that is not an error."""
    plan_id = "no-routing-row-here"
    verification_repo.insert(plan_id, "failed", round=1, max_rounds=3)

    verification_repo.reset_round_counter(plan_id, round_n=0, max_rounds=3)

    assert spy_apply == []
    assert _routing_row(isolated_data_root.state_db, plan_id) == {}
    current = verification_repo.current(plan_id)
    assert current is not None
    assert current["verification_status"] == "pending"


# ---------------------------------------------------------------------------
# The verification side reaches for no routing write at all
# ---------------------------------------------------------------------------


def test_the_verification_repository_writes_no_routing_row(
    isolated_data_root, verification_repo, make_plan, spy_apply
) -> None:
    """Neither through the authority nor around it.

    The routing column has one writer — the baseline write below — and
    it is not this one.  A second writer of the same column is the
    split brain the mirror machine was: two answers about the same
    plan, and no way to tell which one is the fresh one.
    """
    plan_id = make_plan(phase="verification", version=2)
    verification_repo.insert(
        plan_id,
        "failed",
        round=1,
        max_rounds=3,
        results={"status": "failed"},
    )

    verification_repo.reset_round_counter(plan_id, round_n=0, max_rounds=3)
    verification_repo.repair_stale_terminal_state(plan_id)

    assert spy_apply == [], (
        "the verification side writes the routing row through the "
        "authority — it does not write that column at all"
    )
    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert not row.get("verification")
    assert row["version"] == 2


def test_the_verification_loop_holds_no_mirror_writer() -> None:
    """The loop's mirror writer is gone, and nothing replaced it.

    ``_update_plan_state_to_terminal`` wrote the round's terminal
    verdict into ``plan_routing.verification`` outside the state
    authority.  Restoring it would put a second writer back on the
    column, so the module must not carry the name at all — not as a
    function, not as an import, and not as an attribute another module
    could reach through the module handle.
    """
    assert not hasattr(verification_loop, "_update_plan_state_to_terminal"), (
        "the verification loop carries the mirror writer again"
    )

    source = (_BACKEND_DIR / "verification_loop.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    definitions = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    assert "_update_plan_state_to_terminal" not in definitions


# ---------------------------------------------------------------------------
# The one writer the routing column still has
# ---------------------------------------------------------------------------


def test_the_baseline_write_is_the_only_writer_and_it_goes_through_the_authority(
    isolated_data_root, make_plan, spy_apply
) -> None:
    """The frozen baseline is the column's only content, and its only writer.

    The baseline is a reviewed document and the hash it was frozen
    from — not verification state.  It has no home in
    ``plan_verification``, so it stays on the routing row, and the
    write goes through the authority like every other routing write:
    the version moves with it and the move is audited.
    """
    plan_id = make_plan(phase="verification", version=2)
    conn = isolated_data_root.connect()
    try:
        RoutingRepository(conn).write_verification_baseline(
            plan_id,
            {"baseline": "reviewed document"},
            "sha256-of-the-document",
        )
    finally:
        conn.close()

    assert len(spy_apply) == 1, (
        "the baseline write must reach the authority exactly once"
    )
    args, kwargs = spy_apply[0]
    assert args[0] == plan_id
    assert args[1].phase == "verification"
    assert args[1].version == 2
    # A baseline is a fact about a document, not a phase move.
    assert args[2].target_phase is None
    assert args[3].role == "routing_repository"
    assert kwargs["db_path"] == str(isolated_data_root.state_db)

    row = _routing_row(isolated_data_root.state_db, plan_id)
    mirror = json.loads(row["verification"])
    assert mirror["baseline"] == {"baseline": "reviewed document"}
    assert mirror["baseline_doc_sha256"] == "sha256-of-the-document"
    # The column carries the baseline and nothing else — the four
    # lifecycle keys are the verification state's, and they live in
    # ``plan_verification``.
    assert set(mirror) == {"baseline", "baseline_doc_sha256"}
    # The mirror wrote to the routing row, so the routing row moved.
    assert row["version"] == 3
    # ...and it did not move the phase: a mirror is not a move.
    assert row["current_phase"] == "verification"

    audit = _audit_rows(isolated_data_root.state_db, plan_id)
    assert "routing_repository.write_verification_baseline" in _reasons(audit)


# ---------------------------------------------------------------------------
# The vocabulary the verification side writes
# ---------------------------------------------------------------------------


def test_invalid_status_is_rejected(
    isolated_data_root, verification_repo, make_plan
) -> None:
    """A status nobody can act on is refused — and nothing is written.

    The verification status is what every reader of the plan asks
    about: the dashboard, the card, the summary endpoint.  A row that
    says ``"definitely_not_a_status"`` answers none of them, and it
    answers them wrongly — a reader that does not know the status
    treats it as "not finished yet".  So the refusal happens before the
    transaction opens: the table keeps no row, and the routing mirror
    is not written either.
    """
    plan_id = make_plan(phase="verification", version=2)

    with pytest.raises(ValueError):
        verification_repo.insert(plan_id, "definitely_not_a_status")

    assert verification_repo.current(plan_id) is None, (
        "a refused status left a row behind"
    )
    row = _routing_row(isolated_data_root.state_db, plan_id)
    assert not row.get("verification"), (
        "a refused status was mirrored onto the routing row"
    )


def test_an_invalid_status_does_not_reach_the_table(
    isolated_data_root, verification_repo, make_plan
) -> None:
    """The refusal happens before the write, so the old status survives."""
    plan_id = make_plan(phase="verification", version=2)
    verification_repo.insert(plan_id, "running", round=1, max_rounds=3)

    with pytest.raises(ValueError):
        verification_repo.complete_round(
            plan_id, {"status": "?"}, status="not_a_verdict",
        )

    current = verification_repo.current(plan_id)
    assert current is not None
    assert current["verification_status"] == "running"


def test_every_status_the_product_writes_is_accepted(
    isolated_data_root, verification_repo
) -> None:
    """The vocabulary is the product's own, not a narrower guess.

    A closed vocabulary is only a vocabulary if it covers every status
    the product actually puts on a row.  A set that is too narrow does
    not merely reject typos: it refuses the statuses the product
    writes — the resting state the API reports as ``not_started``, the
    initial ``pending`` row, the ``verifying`` seed the round seeders
    use, the ``waiting_for_quota`` a round parks on — and a refusal
    raised from a write path is a refusal the caller of that path
    cannot answer.

    The list is spelled out here rather than read from the module, so
    that narrowing the vocabulary shows up here as a failure instead of
    hiding inside the constant.
    """
    product_statuses = (
        "not_started",
        "pending",
        "running",
        "verifying",
        "passed",
        "failed",
        "loop_stopped",
        "waiting_for_quota",
    )
    for status in product_statuses:
        plan_id = f"plan-for-{status}"
        verification_repo.insert(plan_id, status)
        current = verification_repo.current(plan_id)
        assert current is not None, f"{status} was refused"
        assert current["verification_status"] == status


# ---------------------------------------------------------------------------
# A replayed write
# ---------------------------------------------------------------------------


def test_a_replayed_reset_writes_no_routing_row(
    isolated_data_root, verification_repo, make_plan, spy_apply
) -> None:
    """The same reset, written twice, lands once.

    The round reset is written from more than one place — a plan that
    is re-armed and a plan that is repaired both reach it — and the
    same call can arrive twice.  A second write of a fact that is
    already on the row moves the version and leaves a second audit row
    for a change that did not happen: the trail says the plan moved
    when it did not move at all.

    On the authoritative row the replay is an update of the row that is
    already there — one row, not two.  On the routing row it is
    nothing at all: the verification side does not write that column,
    so a replay cannot move its version either.
    """
    plan_id = make_plan(phase="verification", version=2)
    verification_repo.insert(
        plan_id,
        "failed",
        round=1,
        max_rounds=3,
        results={"status": "failed"},
    )

    verification_repo.reset_round_counter(plan_id, round_n=0, max_rounds=3)
    first = _routing_row(isolated_data_root.state_db, plan_id)
    first_audit = _audit_rows(isolated_data_root.state_db, plan_id)

    verification_repo.reset_round_counter(plan_id, round_n=0, max_rounds=3)
    second = _routing_row(isolated_data_root.state_db, plan_id)
    second_audit = _audit_rows(isolated_data_root.state_db, plan_id)

    assert second["verification"] == first["verification"]
    assert second["version"] == first["version"], (
        "the replay moved the version of a row it did not change"
    )
    assert len(second_audit) == len(first_audit), (
        "the replay left a second audit row for a change that did not happen"
    )
    # The authoritative row is still one row: a replay updates it, it
    # does not add a second one.
    assert len(_verification_row(isolated_data_root.state_db, plan_id)) > 0
    conn = sqlite3.connect(str(isolated_data_root.state_db))
    try:
        rows = conn.execute(
            "SELECT COUNT(*) FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
    finally:
        conn.close()
    assert rows[0] == 1, "the replay wrote a second verification row"
