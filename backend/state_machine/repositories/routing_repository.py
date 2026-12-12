"""Repository layer for the ``plan_routing`` hot row.

The :class:`RoutingRepository` is the state-machine's startup-mutex
layer: ``plan_routing`` is the single row that records the current
phase / substage / version for each plan.  Two concurrent
``start execution`` calls (e.g. a user click + the executor's
auto-restart) MUST resolve to one winner — the predicate that
:meth:`try_mark_phase` enforces is exactly that contract.

One workflow-state column
-------------------------
``plan_routing`` carries exactly one workflow-state column:
``current_phase``.  Before schema v5 it carried two — ``stage`` *and*
``current_phase`` — which had to agree, were written by disjoint code
paths, and drifted apart in production (a live row read
``stage='tasks_ready'`` while ``current_phase='verification_repairing'``,
so the scheduler and the API disagreed about whether the plan was
runnable).  ``current_phase`` survived because ``stage`` was a lossy
projection of it.  See
``state_machine.db.schema._v5_collapse_routing_stage``.  Do NOT add a
second state column here.

CAS contract
------------
``try_mark_phase(plan_id, expected_phases, new_phase, substage=None)``

Succeeds only when the current row satisfies BOTH:

  1. ``current_phase`` is in ``expected_phases``
  2. ``version`` has not advanced since the row was read by the
     caller (i.e. we read ``v0`` in the same transaction, and the
     row's ``version`` at update time is still ``v0``)

When both hold the row is updated to ``(new_phase, substage)`` and
``version`` is incremented by 1.  When either fails the row is left
untouched and :class:`ConflictError` is raised (a 409 to the API
caller).

``try_mark_phase(plan_id, new_phase, expected_version=N)``

The version shape of the same contract: the caller says which
version it read, and the move happens only while the row is still at
that version.  A snapshot that has fallen behind is an **answer, not
an error** — the method returns ``False`` and the row is left exactly
as it was.  The version the caller named travels with the write as
the authority's expectation, so the decision is made inside the
transaction that performs the write.

The single writer
-----------------
``current_phase`` has exactly one writer, and it is this class.  Three
of its methods touch the phase, and all three are here for that
reason — a caller that wrote ``plan_routing`` on its own would be a
second writer:

  * :meth:`try_mark_phase` — the CAS above.
  * :meth:`reset_phase` — the verification reset's phase write.  Same
    CAS shape, but it leaves ``completed_phases`` alone: a reset
    discards the verdicts, not the phase history.
  * :meth:`delete` — the whole row goes, the phase with it.

The other write methods name columns the phase does not live in
(``verification``, ``completed_phases``, ``flags``, …).  Those are
not phase writes, and they do not need to be: the phase is one
column, and one column has one writer.

Concurrency safety
------------------
SQLite WAL is in autocommit mode (``isolation_level=None``) and we
use ``BEGIN IMMEDIATE`` so we hold the write lock for the entire
predicate-check + update window.  Two concurrent CAS attempts
serialise: the second one wakes up after the first commits, sees
the bumped ``version``, and the ``WHERE version = :v0`` predicate
fails → :class:`ConflictError`.

The ``BEGIN IMMEDIATE`` skeleton is wrapped in a small
``@contextmanager _txn()`` so every write path shares the exact
same ``BEGIN IMMEDIATE → UPDATE → COMMIT`` lifecycle (and a single
exception handler that ROLLBACKs if anything in the body raises).
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional, Union

from state_machine.db.archive_scan import scan_archived_plans

import state_authority
from state_authority import (
    Actor,
    Expectation,
    ReasonCode,
    Transition,
)

__all__ = [
    "RoutingRepository",
    "ConflictError",
    "PlanNotFoundError",
]


#: How many times a compare-and-swap is re-read and re-applied before
#: the repository gives up.  The CAS used to be a single transaction —
#: read the row, check the predicate, write it — and it is now two
#: steps: the repository reads the row, and the authority re-checks
#: that reading inside the transaction that writes.  A writer that
#: commits in between makes the reading stale, and the repository
#: re-reads and tries again: the same guarantee, arrived at by a
#: different road.  The attempts bound the road.
_CAS_ATTEMPTS = 5


# Sentinel for "row missing" in a SELECT.  We use this rather than
# ``None`` because the row itself is returned as a dict and ``None``
# is the documented "not found" return value of ``find`` / ``current``.
_MISSING = object()


# Terminal phases — the same set as ``plan_state.TERMINAL_PHASES``;
# deliberately duplicated here to avoid a circular import (plan_state
# sits above the state-machine layer, which imports this repository).
#
# 2026-11-09: ``archived`` is terminal too — an archived plan is shelved
# for good and never runs again.
#
# 2026-11-13: the phase *history* rule that used to live next to this
# set is gone: the ledger belongs to the state authority now (it is one
# of the columns the authority owns), and the authority applies the
# very same rule — the phase we are leaving is completed, leaving
# ``executing`` for a verification phase completes ``execution``, and a
# terminal phase completes ``execution`` too, except ``archived``,
# which is precisely the plan that never ran.  One place decides, so
# the routing row and the plan-state layer cannot drift apart.
_TERMINAL_PHASES = {"completed", "failed", "stopped", "archived"}


def _decode_completed_phases(raw: Any) -> list[str]:
    """Decode the ``completed_phases`` column into a list of phases.

    The column is free-form TEXT (whatever JSON the last writer left
    behind), so an empty string / NULL / unparsable text all degrade
    to ``[]`` — the same fallback ``PlanState._sqlite_row_to_state``
    uses (plan_state.py:312).
    """
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _decode_verification_mirror(raw: Any) -> dict[str, Any]:
    """Decode the ``verification`` mirror column into a dict.

    The column is free-form TEXT (whatever JSON the last writer left
    behind), so an empty string / NULL / unparsable text / a payload
    that is not an object all degrade to ``{}``.  A broken mirror must
    never cost us the baseline we are about to write — it is a
    container, not a source of truth.
    """
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return dict(value)


def _next_completed_phases(
    current_phase: Optional[str],
    new_phase: str,
    completed: list[str],
) -> list[str]:
    """Return the ``completed_phases`` list after a phase transition.

    Mirrors ``PlanState.transition_to`` (plan_state.py:602-613) rule
    for rule and in the same order, so the routing row and the state
    layer agree on the history:

      1. the phase we are leaving is completed;
      2. leaving ``executing`` for a ``verification*`` phase completes
         ``execution``;
      3. entering a terminal phase completes ``execution``.

    Every append is idempotent — the list never gains a duplicate.

    2026-11-09: rule 3 does **not** apply to ``archived``.  The
    archived plan is precisely the plan that **never ran** (a batch of
    old plans we shelved for good), so stamping ``execution`` onto its
    history would record something that did not happen — and it would
    make an archived plan indistinguishable from a plan that really
    executed and then failed.  ``completed`` / ``failed`` / ``stopped``
    keep the rule word for word; only ``archived`` is let through
    without an execution record.  ``plan_state.PlanState._transition_to``
    carries the same exclusion, so the two layers keep agreeing on the
    history.
    """
    result = list(completed)
    if current_phase and current_phase not in result:
        result.append(current_phase)
    if (
        current_phase == "executing"
        and new_phase.startswith("verification")
        and "execution" not in result
    ):
        result.append("execution")
    if (
        new_phase in _TERMINAL_PHASES
        and new_phase != "archived"
        and "execution" not in result
    ):
        result.append("execution")
    return result


class ConflictError(Exception):
    """Raised by :meth:`RoutingRepository.try_mark_phase` on CAS failure.

    The failure modes that produce this:

      * The current ``current_phase`` is not in ``expected_phases``
        (predicate mismatch).
      * The current ``version`` differs from the version the row
        carried when the caller computed ``expected_phases``
        (lost-update race).
      * The write itself was refused — the authority did not allow the
        move, the lock was not taken in time, the database said no.

    All of them leave the row untouched.  They are not the same fact
    though, and the caller answers them differently: a conflict about
    the row's **state** means somebody else wrote the row (read it
    again — a 409), a conflict about the **write** means this write did
    not land and the row is where it was (a 500).

    ``code`` says which one it is.  It carries the authority's own
    ``ReasonCode`` (a string enum, so it compares equal to its own
    value) when the authority named one — the write-failure modes —
    and it is ``None`` when the conflict is about the row's state: the
    phase is not the one the caller expected, or the row kept moving
    under the CAS.
    """

    def __init__(
        self,
        plan_id: str,
        reason: str,
        current_phase: Optional[str] = None,
        current_version: Optional[int] = None,
        code: Optional[str] = None,
    ) -> None:
        self.plan_id = plan_id
        self.reason = reason
        self.current_phase = current_phase
        self.current_version = current_version
        self.code = code
        super().__init__(
            f"ConflictError(plan_id={plan_id!r}, reason={reason!r}, "
            f"current_phase={current_phase!r}, current_version={current_version!r}, "
            f"code={code!r})"
        )


class PlanNotFoundError(Exception):
    """Raised by :meth:`RoutingRepository.try_mark_phase` on missing plan.

    Distinct from :class:`ConflictError` because the failure mode is
    different: this is "the plan does not exist" (caller typo /
    orphan retry), not "the plan exists but the CAS predicate
    failed".  API consumers should NOT collapse the two into a
    single 409.
    """

    def __init__(self, plan_id: str) -> None:
        self.plan_id = plan_id
        super().__init__(f"PlanNotFoundError(plan_id={plan_id!r})")


class RoutingRepository:
    """CRUD + CAS layer for the ``plan_routing`` table.

    Consumes the autocommit-mode connection produced by
    :func:`state_machine.db.connection.open` and migrated by
    :func:`state_machine.db.schema.migrate`.  Every write method
    goes through :meth:`_txn`, which wraps the body in
    ``BEGIN IMMEDIATE`` + ``COMMIT``/``ROLLBACK`` so partial writes
    are impossible.
    """

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        # Set ``row_factory`` to :class:`sqlite3.Row` so SELECT
        # results are column-indexable both by ordinal (row[0]) and
        # by name (row["version"]).  The connection comes from
        # :func:`state_machine.db.connection.open` in autocommit
        # mode WITHOUT a row factory — repositories are responsible
        # for installing the one their code depends on.  This
        # keeps the base ``open()`` free of repository-layer
        # concerns and lets future repos (e.g. ones that want
        # ``Row`` vs. ``dict``-returning helpers) install their
        # own factory independently.
        self._conn.row_factory = sqlite3.Row

    # ------------------------------------------------------------------
    # Transaction skeleton (write path)
    # ------------------------------------------------------------------

    @contextlib.contextmanager
    def _txn(self) -> Iterator[sqlite3.Connection]:
        """Wrap the body in a ``BEGIN IMMEDIATE`` transaction.

        On normal exit we ``COMMIT``; on any exception we
        ``ROLLBACK`` and re-raise so callers see the original
        error.  Using ``BEGIN IMMEDIATE`` (not ``DEFERRED``) means
        we acquire the write lock up-front, which is what makes the
        CAS predicate race-free under WAL.

        The connection is expected to be in autocommit mode
        (``isolation_level = None``); ``BEGIN IMMEDIATE`` is a
        no-op there because the implicit transaction is replaced
        by an explicit one — but it also serves as documentation
        that this block is a transaction.
        """
        busy_exc: Optional[sqlite3.OperationalError] = None
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            yield self._conn
            self._conn.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            # SQLITE_BUSY / "database is locked" bubbles out of the
            # body OR out of BEGIN IMMEDIATE itself when busy_timeout
            # expires.  Capture it; we will translate to ConflictError
            # below so the API layer can map it to HTTP 409 instead of
            # leaking a low-level sqlite3.OperationalError to the
            # caller.  All other OperationalError variants (e.g. schema
            # problems) keep their original type.
            msg = str(exc).lower()
            if "locked" in msg or "busy" in msg:
                busy_exc = exc
            # Roll back before re-raising.
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                # ROLLBACK can itself fail if the txn is in a
                # weird state; the original exception is what
                # matters, so swallow this one.
                pass
            if busy_exc is not None:
                # Translate to ConflictError so the business layer
                # never surfaces an unhandled OperationalError to
                # the API.  The plan_id is unknown here (the busy
                # error could surface anywhere in the txn); the
                # caller of the repository method that triggered
                # this _txn can re-raise a more specific
                # ConflictError if it has better context.
                raise ConflictError(
                    plan_id="<unknown>",
                    reason=f"SQLITE_BUSY: {exc}",
                ) from exc
            raise
        except BaseException:
            # Roll back before re-raising; use ``execute`` rather
            # than ``rollback()`` because the connection is in
            # autocommit mode (rollback() expects an implicit
            # transaction).
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                # ROLLBACK can itself fail if the txn is in a
                # weird state; the original exception is what
                # matters, so swallow this one.
                pass
            raise

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _now_iso() -> str:
        """Return the current UTC time as an ISO-8601 string.

        We pin UTC explicitly (not localtime) so a Docker container
        in a different timezone does not desync the ``updated_at``
        value used by the archived-derivation cutoff.
        """
        return (
            datetime.now(tz=timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        """Convert a :class:`sqlite3.Row` into a plain dict.

        The repository contract is "return dicts", not "return
        sqlite3.Row" — keeping the boundary here lets callers stay
        agnostic of the connection's ``row_factory``.
        """
        return {key: row[key] for key in row.keys()}

    def _db_path(self) -> Optional[str]:
        """The file this repository's connection is attached to.

        The repository's contract is "the database I was constructed
        with", so the writes it delegates to the state authority have
        to land in *that* database.  The authority opens its own
        connection (it has to: it owns the transaction and the lock),
        so it has to be told which file that is.
        """
        return state_authority.db_path_of(self._conn)

    # ------------------------------------------------------------------
    # Read API
    # ------------------------------------------------------------------

    def find(self, plan_id: str) -> Optional[dict[str, Any]]:
        """Return the ``plan_routing`` row for ``plan_id`` or ``None``.

        Returns a plain dict covering the full schema, including the
        plan-state columns (``current_phase`` / ``completed_phases`` /
        ``review_rounds`` / ``flags`` / ``verification`` /
        ``last_updated``) so :class:`PlanState` can hydrate its
        ``_state`` shape from the row.
        """
        cur = self._conn.execute(
            "SELECT plan_id, current_phase, substage, version, "
            "completed_phases, review_rounds, flags, verification, "
            "last_updated, updated_at "
            "FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return self._row_to_dict(row)

    def current(self, plan_id: str) -> Optional[dict[str, Any]]:
        """Convenience accessor — same contract as :meth:`find`.

        Per the interface spec ``current`` is the read-path the API
        layer uses when answering "what phase is this plan in
        right now?".  We pin it as a thin alias for :meth:`find`
        so future refactors (e.g. caching) can diverge one without
        the other.
        """
        return self.find(plan_id)

    def current_version(self, plan_id: str) -> Optional[int]:
        """Return the current ``version`` for ``plan_id`` or ``None``.

        Used by the predicate layer to snapshot the version BEFORE
        calling :meth:`try_mark_phase`.  The actual CAS check
        happens inside the transaction; this method is just the
        "read for snapshot" step.
        """
        cur = self._conn.execute(
            "SELECT version FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return int(row[0])

    def list_by_phase(self, phase: str) -> list[dict[str, Any]]:
        """Return every routing row whose ``current_phase`` is ``phase``.

        The sweep that moves the legacy waiting phase onto the current
        one needs exactly this: the rows that still hold the old word.
        Asking the repository for them keeps the *rows* behind the
        authority — a module that fetches them itself keeps a second
        copy of the truth about them.

        The rows come back in ``plan_id`` order, so a sweep over them
        visits the plans in a stable order and two runs over the same
        data do the same work in the same sequence.
        """
        cur = self._conn.execute(
            "SELECT plan_id, current_phase, version FROM plan_routing "
            "WHERE current_phase = ? ORDER BY plan_id ASC",
            (phase,),
        )
        return [self._row_to_dict(row) for row in cur.fetchall()]

    def list_all(
        self,
        data_dir: Optional[Union[str, Path]] = None,
    ) -> list[dict[str, Any]]:
        """Return every plan row, with ``archived`` derived at the cutoff.

        The merged list has two sections, in this order:

          1. Every ``plan_routing`` row (routing dimensions:
             ``plan_id``, ``current_phase``, ``substage``, ``version``,
             ``updated_at``, ``archived=False``), sorted by
             ``updated_at`` DESC.
          2. Every directory-derived archived row
             (``plan_id``, ``requirement_first_line``,
             ``created_at``, ``archived=True``), sorted by
             ``created_at`` DESC.  The workflow-state fields are
             **deliberately omitted** — archived plans do not enter
             the SQLite state machine.

        The two sections never interleave because the sort keys are
        heterogeneous (routing has ``updated_at``; archive has
        ``created_at``); this matches the spec's "new first, then
        archived by created_at desc" ordering.

        Archive merge rules:

          * ``data_dir is None`` -> archive scan is skipped, the
            result is the SQLite-only section.
          * ``data_dir`` path does not exist -> the archive scan
            returns ``[]`` (safe side), so the result is the
            SQLite-only section.
          * If the same ``plan_id`` appears in BOTH sections (a
            "stale bootstrap" — the plan was archived but the
            SQLite row was never cleaned up), the **archived
            version wins**.  The SQLite row is left untouched
            (no DELETE); this layer simply refuses to surface it
            twice by filtering SQLite rows whose ``plan_id`` is
            in the archived set.
          * The ``archived`` flag is derived at read-time ONLY —
            it is NOT persisted to ``plan_routing``.

        Parameters
        ----------
        data_dir:
            Optional path to the plans directory tree
            (e.g. ``backend/plans``).  When provided, the archive
            scan runs against it; when ``None``, the archive
            section is skipped.
        """
        # ---- Step 1: SQLite rows ----
        # Sort by ``updated_at`` DESC at the SQL layer so the order
        # is deterministic regardless of insertion timing (two
        # rows inserted in the same second otherwise have identical
        # ``updated_at`` strings, and SQLite's natural order is
        # implementation-defined).  When two rows tie on
        # ``updated_at``, we fall back to ``plan_id`` DESC for a
        # fully-deterministic order.
        cur = self._conn.execute(
            "SELECT plan_id, current_phase, substage, version, updated_at "
            "FROM plan_routing "
            "ORDER BY updated_at DESC, plan_id ASC"
        )
        sqlite_rows: list[dict[str, Any]] = []
        for row in cur.fetchall():
            d = self._row_to_dict(row)
            d["archived"] = False
            sqlite_rows.append(d)

        # ---- Step 2: archived directory scan ----
        archived_rows: list[dict[str, Any]] = []
        if data_dir is not None:
            archived_rows = scan_archived_plans(Path(data_dir))

        # Sort archived rows by created_at DESC (already a string
        # ``YYYY-MM-DD``, which is lexicographically sortable).
        archived_rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)

        # ---- Step 3: archive-wins dedup ----
        # If a plan_id is in BOTH sections (stale bootstrap), drop
        # the SQLite row — the archive row is authoritative.
        if archived_rows:
            archived_ids = {r["plan_id"] for r in archived_rows}
            sqlite_rows = [
                r for r in sqlite_rows if r["plan_id"] not in archived_ids
            ]

        # ---- Step 4: assemble merged list ----
        # SQLite rows first (new plans), then archived rows.
        return [*sqlite_rows, *archived_rows]

    # ------------------------------------------------------------------
    # Write API
    # ------------------------------------------------------------------

    def insert(
        self,
        plan_id: str,
        phase: str,
        substage: Optional[str] = None,
    ) -> None:
        """Insert a brand-new ``plan_routing`` row.

        Used by the bootstrap path (a plan that just entered the
        state-machine goes through ``insert`` first, then
        :meth:`try_mark_phase` to advance).  ``version`` starts at
        0; ``updated_at`` is the current UTC time.

        The row is created through the state authority — the one door
        every state change goes through — so "the plan exists" and
        "the plan exists in the audit trail" are committed together
        and cannot disagree.  The phase is stored verbatim: ``ready``
        is a historical *input* alias, and a plan that is born with
        it keeps it.
        """
        writes: dict[str, dict[str, Any]] = {}
        if substage is not None:
            writes["plan_routing"] = {"substage": substage}
        result = state_authority.bootstrap_plan(
            plan_id,
            phase,
            Actor(role="routing_repository"),
            table_writes=writes or None,
            db_path=self._db_path(),
            reason="routing_repository.insert",
        )
        if not result.ok:
            raise ConflictError(
                plan_id=plan_id,
                reason=(
                    f"the routing row could not be created: "
                    f"{result.code.value if result.code else 'unknown'}"
                ),
                current_phase=result.phase,
                current_version=result.version,
                code=result.code,
            )

    def insert_if_missing(self, plan_id: str, phase: str) -> bool:
        """Create the ``plan_routing`` row only when it does not exist yet.

        **Create-only.**  When the row is already there, NOT ONE column
        is written: ``ON CONFLICT(plan_id) DO NOTHING`` makes the whole
        statement a no-op, so a phase another writer CAS'd in stays
        exactly where it is.  That is the load-bearing half — the
        broad routing write (:meth:`write_plan_state`) re-states the
        columns ``PlanState`` owns from that instance's *cached*
        snapshot, which is the shape that made
        ``POST /api/verification/{id}/reset_rounds`` answer
        ``409 stage_mismatch`` on the very next ``/start``.

        Why this exists (2026-11-13, merge of upstream ``aabce578``):
        the upstream contract is "the first real write CREATES the
        routing row, and the row carries the phase the plan holds".
        Without it, a plan whose state says ``prd_review`` would get a
        row saying ``interview`` — the column DEFAULT — and the routing
        row would contradict the state it was created from.

        Only ``plan_id`` / ``current_phase`` / ``version`` /
        ``updated_at`` are named.  The JSON columns (``completed_phases``
        / ``review_rounds`` / ``flags`` / ``verification`` /
        ``last_updated``) stay NULL and decode to their documented
        defaults; the ``verification`` column in particular is NOT
        touched here — it has exactly one writer,
        :meth:`write_verification_baseline`.

        Returns:
            ``True`` when this call created the row; ``False`` when the
            row was already there (nothing was written).
        """
        # The row is created through the state authority — the one door
        # that owns ``plan_routing`` — so the row and the audit row
        # describing its creation land in one transaction.
        created = state_authority.bootstrap_plan(
            plan_id,
            phase,
            Actor(role="routing_repository"),
            db_path=self._db_path(),
            reason="routing_repository.insert_if_missing",
        )
        if created.ok:
            return True
        if created.code == ReasonCode.STATE_NOT_ALLOWED:
            # The row is already there.  That is the answer the caller
            # asked for, not a failure of the call.
            return False
        raise ConflictError(
            plan_id=plan_id,
            reason=(
                f"the routing row could not be created: "
                f"{created.code.value if created.code else 'unknown'}"
            ),
            current_phase=created.phase,
            current_version=created.version,
            code=created.code,
        )

    def write_plan_state(
        self,
        plan_id: str,
        *,
        phase: Optional[str] = None,
        completed_phases: list,
        review_rounds: dict,
        flags: dict,
        last_updated: Optional[str],
        completed_phases_mode: str = "merge",
    ) -> None:
        """Write the ``PlanState``-owned columns.

        Owns: ``completed_phases`` / ``review_rounds`` / ``flags`` /
        ``last_updated``, plus ``current_phase`` **only when** the
        caller passes one.

        Does NOT own the ``verification`` column: it is the mirror of
        the verification state, whose authoritative home is the
        ``plan_verification`` table (arch decision point 1), and the
        mirror no longer carries the verification state at all (arch
        decision point 3).  The one thing the column still records is
        the frozen baseline — see :meth:`write_verification_baseline`,
        which is its only writer.

        Does NOT own — and must never touch — ``version`` and
        ``substage``.  ``version`` is the CAS counter that
        :meth:`try_mark_phase` bumps; ``substage`` is that CAS's
        companion output.

        ``phase=None`` (the default) leaves ``current_phase`` alone.
        That is the important half of this contract: a ``PlanState``
        instance caches the row it loaded, so a metadata-only write
        (``set_verification_max_rounds``, ``enable_arch``, …) that
        blindly re-stated its cached phase would drag the column back
        over a phase another writer had CAS'd in the meantime.  The
        2026-09-15 incident was exactly that shape — ``/reset_rounds``
        ends with ``set_verification_max_rounds``, which snapped the
        routing value back and made the next ``/start`` answer
        ``409 stage_mismatch``.  Pre-v5 a special case in the caller
        papered over it for the ``stage`` column; now the rule lives
        here, where it applies to the only column there is.

        ``PlanState`` therefore passes ``phase`` only when *it* moved
        the phase (a ``transition_to`` / ``force_set_phase`` / …), and
        omits it on pure metadata writes.

        This method used to be an ``INSERT OR REPLACE`` over the whole
        row, which silently reset ``version`` to 0 and wiped
        ``substage`` on every call.  ``ON CONFLICT DO UPDATE`` with an
        explicit column list fixes that cause: the conflicting row keeps
        every column this method does not name.

        The ``INSERT`` arm only fires for a plan that has no routing row
        yet (a plan bootstrapped by a code path that skipped
        :meth:`insert`); it seeds ``version = 0`` and, when no ``phase``
        is given, the column default.

        ``completed_phases`` is written as a MERGE by default
        ------------------------------------------------
        ``completed_phases_mode`` selects how the incoming list is
        combined with what is already on the row:

          * ``"merge"`` (the default) — the row keeps its existing
            entries and gains the incoming entries it does not have
            yet, in the incoming order, without duplicates.  The
            existing entries keep their positions.
          * ``"replace"`` — the incoming list overwrites the column
            verbatim (the historical whole-column-overwrite
            behaviour).

        Why ``merge`` is the default: ``completed_phases`` is the
        phase *history*, and a history is append-only.  The caller
        here is a :class:`PlanState` instance, which caches the row it
        loaded — so its in-memory ``completed_phases`` can be a stale
        snapshot that predates an append another writer just made
        (e.g. the routing CAS in :meth:`try_mark_phase`, which
        maintains the very same ledger atomically with the phase it
        moves).  A stale snapshot may only *add* the phases it knows
        about; it must never delete history somebody else recorded.
        Overwriting the column would silently drop those entries and
        re-open the exact bug the CAS was introduced to close: a plan
        whose ``execution`` marker disappears makes
        ``PlanState.transition_to("verification_running")`` refuse the
        transition and the round fail in the same second it started.

        ``replace`` therefore exists only for the explicit
        roll-back path (:meth:`plan_state.PlanState.reset_to`), where
        dropping history is the *point* — the plan is being rewound to
        an earlier phase and everything after it must be forgotten.
        Every other caller keeps the default.

        The read of the current value and the write that follows it
        happen in the SAME ``_txn()`` transaction, so the merge is
        computed against the committed state, not against a value
        another writer could change underneath us.
        """
        if completed_phases_mode not in ("merge", "replace"):
            raise ValueError(
                "completed_phases_mode must be 'merge' or 'replace'; "
                f"got {completed_phases_mode!r}"
            )

        metadata: dict[str, Any] = {
            "review_rounds": json.dumps(review_rounds),
            "flags": json.dumps(flags),
            "last_updated": last_updated,
        }
        writes = {"plan_routing": metadata}

        for _attempt in range(_CAS_ATTEMPTS):
            row = self._conn.execute(
                "SELECT current_phase, version FROM plan_routing "
                "WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()

            if row is None:
                # The plan has no routing row yet: this write creates
                # it.  The creation goes through the authority too, so
                # the row and the audit row describing it land in one
                # transaction.
                created = state_authority.bootstrap_plan(
                    plan_id,
                    phase,
                    Actor(role="routing_repository"),
                    table_writes=writes,
                    completed_phases=list(completed_phases or []),
                    db_path=self._db_path(),
                    reason="routing_repository.write_plan_state",
                )
                if created.ok:
                    return
                if created.code == ReasonCode.STATE_NOT_ALLOWED:
                    # Somebody created the row between the read and the
                    # write.  Read it again and take the ordinary path.
                    continue
                raise ConflictError(
                    plan_id=plan_id,
                    reason=(
                        f"the routing row could not be created: "
                        f"{created.code.value if created.code else 'unknown'}"
                    ),
                    current_phase=created.phase,
                    current_version=created.version,
                    code=created.code,
                )

            current_phase, current_version = row[0], int(row[1])
            result = state_authority.apply(
                plan_id,
                Expectation(phase=current_phase, version=current_version),
                Transition(
                    target_phase=phase,
                    table_writes=writes,
                    completed_phases=list(completed_phases or []),
                    completed_phases_mode=completed_phases_mode,
                    # The plan-state layer owns the workflow's edges —
                    # ``transition_to`` applies them, ``force_set_phase``
                    # deliberately does not.  This write records the
                    # decision that layer made; it does not make one.
                    enforce_transition=False,
                    reason="routing_repository.write_plan_state",
                ),
                Actor(role="routing_repository"),
                db_path=self._db_path(),
            )
            if result.ok:
                return
            if result.code in (
                ReasonCode.VERSION_CONFLICT,
                ReasonCode.STATE_NOT_ALLOWED,
            ):
                # Somebody wrote the row between the read and the
                # write.  Read it again and write against what is
                # there now.
                continue
            raise ConflictError(
                plan_id=plan_id,
                reason=(
                    f"the routing row could not be written: "
                    f"{result.code.value if result.code else 'unknown'}"
                ),
                current_phase=result.phase,
                current_version=result.version,
                code=result.code,
            )

        raise ConflictError(
            plan_id=plan_id,
            reason=(
                f"the routing row kept moving: the write was attempted "
                f"{_CAS_ATTEMPTS} times and every attempt found a newer "
                f"row than the one it read"
            ),
            current_phase=current_phase,
            current_version=current_version,
        )

    def write_verification_baseline(
        self,
        plan_id: str,
        baseline: dict,
        doc_sha256: str = "",
    ) -> None:
        """Write ONLY the frozen baseline into the ``verification`` column.

        The ``plan_routing.verification`` column is a **mirror** of the
        verification state; the authoritative home of that state is the
        ``plan_verification`` table (arch decision point 1).  Since arch
        decision point 3 the mirror no longer carries the four lifecycle
        keys (``status`` / ``round`` / ``max_rounds`` / ``stop_reason``)
        — :meth:`write_plan_state` does not touch the column at all.

        The one thing the column still records is the frozen **baseline**
        and the hash of the document it was frozen from: they are not
        verification state and ``plan_verification`` has no such
        columns.  This method is therefore the column's only writer, and
        it is a narrow read-modify-write:

        * the read and the write are the same decision: the read
          produces the payload, and the write is retried against a
          newer row when another writer moved in between, so the merge
          is never computed against a value that has already changed;
        * only ``baseline`` / ``baseline_doc_sha256`` are overwritten —
          every other key already in the column is kept verbatim;
        * a corrupted blob is treated as "no keys" and rewritten, never
          raised: a broken container must not cost us the baseline;
        * a missing row is created (the baseline must not be silently
          dropped) with the schema's default phase (``interview``) and
          ``insert``'s defaults for everything else.

        The write itself goes through the state authority — the one door
        that owns the routing row — so the column and the audit row
        describing the write land in one transaction, and a write that
        lost a race is retried against the row that is actually there.
        """
        for _attempt in range(_CAS_ATTEMPTS):
            row = self._conn.execute(
                "SELECT current_phase, version, verification "
                "FROM plan_routing WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            payload = _decode_verification_mirror(row[2]) if row else {}
            payload["baseline"] = dict(baseline)
            payload["baseline_doc_sha256"] = str(doc_sha256 or "")
            writes = {"plan_routing": {"verification": json.dumps(payload)}}

            if row is None:
                # The plan has no routing row yet: create it with the
                # schema's default phase and the baseline already in it.
                created = state_authority.bootstrap_plan(
                    plan_id,
                    "interview",
                    Actor(role="routing_repository"),
                    table_writes=writes,
                    db_path=self._db_path(),
                    reason="routing_repository.write_verification_baseline",
                )
                if created.ok:
                    return
                if created.code == ReasonCode.STATE_NOT_ALLOWED:
                    # Somebody created the row between the read and the
                    # write.  Read it again and take the ordinary path.
                    continue
                raise ConflictError(
                    plan_id=plan_id,
                    reason=(
                        f"the routing row could not be created: "
                        f"{created.code.value if created.code else 'unknown'}"
                    ),
                    current_phase=created.phase,
                    current_version=created.version,
                    code=created.code,
                )

            current_phase, current_version = row[0], int(row[1])
            result = state_authority.apply(
                plan_id,
                Expectation(phase=current_phase, version=current_version),
                Transition(
                    # The column is written, the phase is not: this is a
                    # metadata write about the baseline, not a phase
                    # move.
                    target_phase=None,
                    table_writes=writes,
                    enforce_transition=False,
                    reason="routing_repository.write_verification_baseline",
                ),
                Actor(role="routing_repository"),
                db_path=self._db_path(),
            )
            if result.ok:
                return
            if result.code in (
                ReasonCode.VERSION_CONFLICT,
                ReasonCode.STATE_NOT_ALLOWED,
            ):
                # Somebody wrote the row between the read and the
                # write.  Read it again and write against what is
                # there now.
                continue
            raise ConflictError(
                plan_id=plan_id,
                reason=(
                    f"the verification baseline could not be written: "
                    f"{result.code.value if result.code else 'unknown'}"
                ),
                current_phase=result.phase,
                current_version=result.version,
                code=result.code,
            )

        raise ConflictError(
            plan_id=plan_id,
            reason=(
                f"the routing row kept moving: the baseline write was "
                f"attempted {_CAS_ATTEMPTS} times and every attempt found "
                f"a newer row than the one it read"
            ),
            current_phase=current_phase,
            current_version=current_version,
        )

    def _merge_completed_phases(
        self,
        plan_id: str,
        incoming: list,
        mode: str,
    ) -> list:
        """Combine the on-disk history with ``incoming`` per ``mode``.

        Must be called INSIDE the caller's ``_txn()`` — the read and
        the write that uses its result have to see the same
        transaction, otherwise the merge would be computed against a
        value another writer could change in between.

        A missing row reads as ``[]`` (the plan has no history yet).
        """
        cur = self._conn.execute(
            "SELECT completed_phases FROM plan_routing WHERE plan_id = ?",
            (plan_id,),
        )
        row = cur.fetchone()
        existing = _decode_completed_phases(row[0]) if row is not None else []
        if mode == "replace":
            return list(incoming)
        merged = list(existing)
        for item in incoming:
            if item not in merged:
                merged.append(item)
        return merged

    def try_mark_phase(
        self,
        plan_id: str,
        expected_phases: Union[tuple[str, ...], str, None] = None,
        new_phase: Optional[str] = None,
        substage: Optional[str] = None,
        *,
        expected_version: Optional[int] = None,
        keep_history: bool = False,
    ) -> bool:
        """CAS the row's phase; return True on success, raise on failure.

        Two call shapes
        ---------------
        ``try_mark_phase(plan_id, expected_phases, new_phase, substage=None)``
            The phase CAS.  The current ``current_phase`` must be in
            ``expected_phases``.  On success the row is updated to
            ``(new_phase, substage)`` and ``version`` is incremented by
            1.  On any failure mode (missing plan, predicate mismatch,
            version mismatch) the row is left untouched and an exception
            is raised.

        ``try_mark_phase(plan_id, new_phase, expected_version=N)``
            The version CAS.  The caller says which version it read,
            and the move happens only while the row is still at that
            version.  A snapshot that has fallen behind is an **answer,
            not an error**: the method returns ``False`` and the row is
            left exactly as it was.  The phase predicate is optional
            here — the version is the precondition the caller stated,
            and it is the one the authority checks.

        Both shapes write through the state authority, which owns the
        phase column, the version and the phase history — so "the
        phase moved" and "the history was recorded" land in one
        transaction, and a failed CAS writes nothing at all.

        ``keep_history`` says which of the two rules the **phase
        history** is under during this write.  The default (``False``)
        is the workflow's own rule: the history is derived from the
        edge — the phase the plan is leaving is a phase the plan has
        been through, and so it is recorded.  A caller that moves a
        plan into a phase it may just as well leave again — the
        operator forcing a plan into the finishing stage, and the
        give-back that undoes it — says ``keep_history=True``: the
        history stays **exactly** as it is, because the plan did not
        really go anywhere.  The column is the authority's either way;
        the caller only says which rule the write is under.

        The CAS is a read followed by a write, and the write carries
        the reading it was made against: the authority re-checks the
        phase and the version inside the transaction that performs the
        write, so a row that changed in between is a conflict rather
        than a lost update.  A row that changed in a way that does not
        touch the predicate — a metadata write, which moves the version
        and nothing else — is read again and the CAS is attempted once
        more, because the predicate is what this method promises to
        enforce.

        Returns
        -------
        bool
            ``True`` on success (caller can proceed knowing the
            update is durable).  In the version shape ``False`` means
            "the row is no longer at the version you read" — nothing
            was written.

        Raises
        ------
        ValueError
            If ``expected_phases`` is empty and no ``expected_version``
            was given (a programmer error — an empty tuple would mean
            "match any phase", which is the silent-failure mode the
            API contract rejects).
        PlanNotFoundError
            If no row exists for ``plan_id``.
        ConflictError
            If the predicate or version check fails.
        """
        # The two shapes are told apart by what the caller put in the
        # second position: a tuple of phases is the predicate, a plain
        # string is the phase to move to.  A string can never be a
        # predicate — ``"queued" in "queued"`` is a substring test, not
        # a membership test — so the two can never be confused.
        if isinstance(expected_phases, str) and new_phase is None:
            new_phase = expected_phases
            expected_phases = None
        if new_phase is None:
            raise ValueError(
                "try_mark_phase needs the phase to move to: call it as "
                "try_mark_phase(plan_id, expected_phases, new_phase) or "
                "try_mark_phase(plan_id, new_phase, expected_version=...)"
            )
        if isinstance(expected_phases, str):
            raise ValueError(
                "expected_phases must be a tuple of phases, not a "
                f"string; got {expected_phases!r}"
            )
        if not expected_phases and expected_version is None:
            raise ValueError(
                "expected_phases must be a non-empty tuple; an empty "
                "tuple would silently match any current phase and is "
                "the bug 2 regression mode."
            )

        if expected_version is not None:
            return self._try_mark_phase_at_version(
                plan_id,
                expected_phases,
                new_phase,
                substage,
                expected_version,
                keep_history=keep_history,
            )

        from notifications.state_events import KIND_PLAN_PHASE_CHANGED

        current_phase: Optional[str] = None
        current_version: int = 0

        for _attempt in range(_CAS_ATTEMPTS):
            row = self._conn.execute(
                "SELECT current_phase, version FROM plan_routing "
                "WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row is None:
                raise PlanNotFoundError(plan_id)
            current_phase, current_version = row[0], int(row[1])

            # The predicate check.  A phase that is not one of the
            # expected ones is a conflict, and no write is attempted.
            if current_phase not in expected_phases:
                raise ConflictError(
                    plan_id=plan_id,
                    reason=(
                        f"predicate mismatch: current phase "
                        f"{current_phase!r} is not in expected_phases="
                        f"{tuple(expected_phases)!r}"
                    ),
                    current_phase=current_phase,
                    current_version=current_version,
                )

            result = state_authority.apply(
                plan_id,
                Expectation(phase=current_phase, version=current_version),
                Transition(
                    target_phase=new_phase,
                    table_writes={"plan_routing": {"substage": substage}},
                    # The routing row is a MIRROW of a decision the
                    # workflow made elsewhere: the edge tables are not
                    # consulted, because this write is not the
                    # workflow taking a step.
                    enforce_transition=False,
                    # An empty list says "leave the history alone": the
                    # authority merges nothing into it, so the column
                    # keeps the entries it already carries.  ``None``
                    # is the workflow's own rule — the history is
                    # derived from the edge this write makes.
                    completed_phases=[] if keep_history else None,
                    event={
                        "kind": KIND_PLAN_PHASE_CHANGED,
                        "phase": new_phase,
                        "previous_phase": current_phase,
                        "substage": substage,
                    },
                    reason="routing_repository.try_mark_phase",
                ),
                Actor(role="routing_repository"),
                db_path=self._db_path(),
            )

            if result.ok:
                return True

            if result.code == ReasonCode.VERSION_CONFLICT:
                # Somebody wrote the row between the read and the write.
                # The predicate is what decides this CAS, so read the
                # row again and check the predicate against it: the
                # phase may still be ours (a metadata write moved only
                # the version), or it may have moved too.
                continue

            if result.code == ReasonCode.STATE_NOT_ALLOWED:
                # The authority refused the move.  Either the phase
                # moved under the read — the predicate no longer holds
                # — or the target is not a phase at all.  The row tells
                # us which of the two it is.
                fresh = self._conn.execute(
                    "SELECT current_phase, version FROM plan_routing "
                    "WHERE plan_id = ?",
                    (plan_id,),
                ).fetchone()
                if fresh is None:
                    raise PlanNotFoundError(plan_id)
                if fresh[0] not in expected_phases:
                    raise ConflictError(
                        plan_id=plan_id,
                        reason=(
                            f"predicate mismatch: current phase "
                            f"{fresh[0]!r} is not in expected_phases="
                            f"{tuple(expected_phases)!r}"
                        ),
                        current_phase=fresh[0],
                        current_version=int(fresh[1]),
                    )
                raise ConflictError(
                    plan_id=plan_id,
                    reason=(
                        f"the phase could not be moved to {new_phase!r}: "
                        f"the authority refused the move"
                    ),
                    current_phase=fresh[0],
                    current_version=int(fresh[1]),
                    code=ReasonCode.STATE_NOT_ALLOWED,
                )

            raise ConflictError(
                plan_id=plan_id,
                reason=(
                    f"the routing row could not be written: "
                    f"{result.code.value if result.code else 'unknown'}"
                ),
                current_phase=result.phase,
                current_version=result.version,
                code=result.code,
            )

        raise ConflictError(
            plan_id=plan_id,
            reason=(
                f"version mismatch: row was bumped between read and update "
                f"(the CAS was attempted {_CAS_ATTEMPTS} times and every "
                f"attempt found a newer row than the one it read)"
            ),
            current_phase=current_phase,
            current_version=current_version,
        )

    def _try_mark_phase_at_version(
        self,
        plan_id: str,
        expected_phases: Optional[tuple[str, ...]],
        new_phase: str,
        substage: Optional[str],
        expected_version: int,
        *,
        keep_history: bool = False,
    ) -> bool:
        """Move the phase if the row is still at the version the caller read.

        This is the version shape of :meth:`try_mark_phase`: the caller
        states the version it read, and the move happens only while the
        row is still at it.  A snapshot that has fallen behind is an
        answer — ``False`` — and not an error, so a caller that lost
        the race finds out without having to catch anything.

        The decision belongs to the authority: the version the caller
        named travels with the write as the expectation, and the
        authority compares it with the row INSIDE the transaction that
        performs the write.  A row that moved in between is refused
        with ``VERSION_CONFLICT`` and nothing is written to the plan's
        row — the refusal is audited, because a disagreement between
        two writers is worth seeing.

        ``expected_phases`` is optional here.  When the caller names
        one, it is checked against the row before the write, exactly as
        the phase CAS does; when it does not, the version is the
        precondition the caller stated, and that is the one the
        authority checks.
        """
        from notifications.state_events import KIND_PLAN_PHASE_CHANGED

        row = self._conn.execute(
            "SELECT current_phase, version FROM plan_routing "
            "WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if row is None:
            raise PlanNotFoundError(plan_id)
        current_phase, current_version = row[0], int(row[1])

        if expected_phases is not None and current_phase not in expected_phases:
            raise ConflictError(
                plan_id=plan_id,
                reason=(
                    f"predicate mismatch: current phase "
                    f"{current_phase!r} is not in expected_phases="
                    f"{tuple(expected_phases)!r}"
                ),
                current_phase=current_phase,
                current_version=current_version,
            )

        result = state_authority.apply(
            plan_id,
            Expectation(version=int(expected_version)),
            Transition(
                target_phase=new_phase,
                table_writes={"plan_routing": {"substage": substage}},
                # The routing row is a MIRROW of a decision the
                # workflow made elsewhere: the edge tables are not
                # consulted, because this write is not the workflow
                # taking a step.
                enforce_transition=False,
                # An empty list says "leave the history alone" — see
                # :meth:`try_mark_phase`.
                completed_phases=[] if keep_history else None,
                event={
                    "kind": KIND_PLAN_PHASE_CHANGED,
                    "phase": new_phase,
                    "previous_phase": current_phase,
                    "substage": substage,
                },
                reason="routing_repository.try_mark_phase",
            ),
            Actor(role="routing_repository"),
            db_path=self._db_path(),
        )

        if result.ok:
            return True

        if result.code == ReasonCode.VERSION_CONFLICT:
            # The caller's snapshot has fallen behind.  The answer is
            # "no", and the row is left exactly as it was.
            return False

        if result.code == ReasonCode.STATE_NOT_ALLOWED:
            raise ConflictError(
                plan_id=plan_id,
                reason=(
                    f"the phase could not be moved to {new_phase!r}: "
                    f"the authority refused the move"
                ),
                current_phase=result.phase,
                current_version=result.version,
                code=ReasonCode.STATE_NOT_ALLOWED,
            )

        raise ConflictError(
            plan_id=plan_id,
            reason=(
                f"the routing row could not be written: "
                f"{result.code.value if result.code else 'unknown'}"
            ),
            current_phase=result.phase,
            current_version=result.version,
            code=result.code,
        )

    def reset_phase(self, plan_id: str, new_phase: str) -> bool:
        """Move the row to ``new_phase`` **without** touching the history.

        This is the phase write the verification reset needs.  The plan
        goes back to the ``verification`` phase so it is immediately
        restartable, but the phase **history** (``completed_phases``) is
        left exactly as it was: a reset discards the verdicts, not the
        record of which phases the plan has been through.  That is why
        this is a method of its own and not :meth:`try_mark_phase` — the
        CAS maintains the history with the same rules
        ``PlanState.transition_to`` applies, and the reset must not
        apply them.

        The write still goes through the state authority, which owns the
        phase column and the version.  The row is read, and the write is
        predicated on the version that read observed; a row that moved
        in between is read again and the write is retried, so a metadata
        write (one that moves only the version) does not turn the reset
        into a conflict.

        Returns:
            ``True`` when the row was moved; ``False`` when the plan has
            no routing row (nothing was written — the same answer the
            bare ``UPDATE ... WHERE plan_id = ?`` gave the caller before
            this method existed).

        Raises:
            ConflictError: the row could not be written (the version
                kept moving between the read and the write, or the
                authority refused the move).
        """
        current_phase: Optional[str] = None
        current_version: int = 0

        for _attempt in range(_CAS_ATTEMPTS):
            row = self.current(plan_id)
            if row is None:
                return False
            current_phase = str(row.get("current_phase") or "")
            current_version = int(row.get("version") or 0)

            result = state_authority.apply(
                plan_id,
                Expectation(phase=current_phase, version=current_version),
                Transition(
                    target_phase=new_phase,
                    table_writes={"plan_routing": {"substage": None}},
                    # A reset discards the verdicts, not the record of
                    # which phases the plan has been through.
                    completed_phases=[],
                    enforce_transition=False,
                    reason="routing_repository.reset_phase",
                ),
                Actor(role="routing_repository"),
                db_path=self._db_path(),
            )

            if result.ok:
                return True

            if result.code == ReasonCode.VERSION_CONFLICT:
                # Somebody wrote the row between the read and the write.
                # A metadata write moved only the version; read the row
                # again and retry against the version actually there.
                continue

            raise ConflictError(
                plan_id=plan_id,
                reason=(
                    f"the phase could not be moved to {new_phase!r}: "
                    f"{result.code.value if result.code else 'unknown'}"
                ),
                current_phase=result.phase,
                current_version=result.version,
            )

        raise ConflictError(
            plan_id=plan_id,
            reason=(
                "version mismatch: row was bumped between read and update "
                f"(the reset was attempted {_CAS_ATTEMPTS} times and every "
                "attempt found a newer row than the one it read)"
            ),
            current_phase=current_phase,
            current_version=current_version,
        )

    def delete(self, plan_id: str) -> bool:
        """Delete the plan's routing row.

        The whole row goes — the phase with it.  So this is a write of
        the phase, and it lives here for the same reason the phase CAS
        does: the routing row has exactly one writer, and a caller that
        removed the row behind its back would be a second one.

        The write goes through the **state authority's** door
        (:func:`state_authority.delete_routing_row`): the delete runs
        under the plan's lock, in one transaction with the audit row
        that records it, so "the row is gone" and "the trail says why"
        cannot disagree.

        Returns:
            ``True`` when a row was deleted; ``False`` when the plan had
            no routing row (nothing was written).

        Raises:
            ConflictError: the row could not be deleted (the database
                was busy).
        """
        try:
            return state_authority.delete_routing_row(
                plan_id,
                state_authority.Actor(role="routing_repository"),
                db_path=self._db_path(),
                reason="routing_repository.delete",
            )
        except state_authority.StageRefused as exc:
            result = exc.result
            raise ConflictError(
                plan_id=plan_id,
                reason=(
                    "the routing row could not be deleted: "
                    f"{result.code.value if result.code else 'unknown'}"
                ),
                current_phase=result.phase,
                current_version=result.version,
            ) from exc
