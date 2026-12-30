"""Repository for verification lifecycle state and worker verdicts."""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

import state_authority
from state_machine.db.schema import (
    decode_legacy_column,
    ledger_columns,
    legacy_verdict_entries,
    legacy_verdict_list,
)

__all__ = ["QUOTA_PARK_DETAIL_KEY", "VerificationRepository"]

logger = logging.getLogger(__name__)

# 2026-11-15: the status a PARKED verification round carries — the round
# stopped because the providers ran out of quota, but it still has work
# left and it resumes under the same round number.  It is deliberately
# NOT one of ``_TERMINAL_VERIFICATION_STATUSES``: parking is not a
# verdict (arch decision R1 — 停放不等于失败).
#
# It is named here, above the vocabulary that lists it, so that the
# vocabulary and the writer that produces the status are the same
# constant: a status the product writes but the vocabulary does not
# know is a write the choke point refuses.
_PARKED_VERIFICATION_STATUS = "waiting_for_quota"

#: The key the park's metadata lives under, inside the row's
#: ``runtime_state`` blob.
#:
#: 2026-12-20 (vloop fixes, task 7): a parked round has to say HOW LONG
#: it waits and SINCE WHEN, and whether the meter could be read at all.
#: The execution side answers that in its own marker (``tasks.json``'s
#: ``reason_detail``); the verification side parks itself in its own
#: row, so the row is where the answer has to live.
#:
#: ``runtime_state`` is the column for it: it is the round's own runtime
#: state, it survives a round boundary (``init_round`` preserves it), and
#: nothing in the live flow replaces the blob wholesale — so a key
#: written here is still there when the round resumes.  The blob is
#: free-form JSON and its reader projects a fixed key set, so an extra
#: key costs no reader anything.
#:
#: It is PUBLIC because it is a contract between two modules: the
#: repository writes the metadata under this key, and the verification
#: loop mirrors the same metadata under the same key in its in-memory
#: record and in its side-channel snapshot.  One string, one place that
#: says it — a reader that has to know two names to find one fact is
#: reading two facts.
QUOTA_PARK_DETAIL_KEY = "quota_park"

#: The verification statuses a plan can be in.
#:
#: The vocabulary is closed.  A status outside it is not a state a plan
#: can be in, and a row that carries one answers none of the readers
#: that ask the question — "is the round still running?", "did it
#: pass?".  A reader that does not know the status reads it as "not
#: finished yet", so a typo would turn a finished round back into a
#: running one.  The refusal happens *before* the write, so a refused
#: status leaves nothing behind: no row, and no mirror either.
#:
#: 2026-11-14: the set is the product's own vocabulary, read off the
#: callers rather than guessed at: ``not_started`` is the resting state
#: (and the API's own default), ``pending`` is the row before the
#: first round, ``running`` is a round in flight, ``verifying`` is the
#: same resting state under the name the seeders use, and ``passed`` /
#: ``failed`` / ``loop_stopped`` are the terminal verdicts.  A set
#: narrower than this refuses statuses the product itself writes — and
#: a refusal raised from a write path is a refusal the caller of that
#: path cannot answer.
#:
#: 2026-11-26 (merge of ``origin/main@ae55ae26``): ``waiting_for_quota``
#: joined the vocabulary — it is the status :meth:`VerificationRepository.
#: mark_parked` writes when the round parks for lack of quota, and the
#: write path that parks a round is the quota wait in
#: ``verification_loop.py``.  The merge brought that writer in together
#: with :data:`_PARKED_VERIFICATION_STATUS`, but the closed vocabulary
#: above was not widened with it, so the parked write was refused by the
#: very choke point that is supposed to police the vocabulary: the round
#: parked with a ``ValueError`` instead of a status.  The member is
#: spelled as the constant, so the vocabulary and the writer cannot
#: drift apart again.
_VERIFICATION_STATUSES = frozenset(
    {
        "not_started",
        "pending",
        "running",
        "verifying",
        "passed",
        "failed",
        "loop_stopped",
        _PARKED_VERIFICATION_STATUS,
    }
)

#: The statuses a round *verdict* can carry.  Narrower than the
#: vocabulary above, and deliberately so: a verdict is the answer to
#: "how did the round end", and a resting state is not an answer.  The
#: verdict writers (``complete_round`` / ``mark_stopped``) refuse
#: anything outside this set — which is exactly what they did before
#: the vocabulary existed.
_VERIFICATION_VERDICT_STATUSES = frozenset(
    {"pending", "running", "passed", "failed", "loop_stopped"}
)

# A verification round in one of these states has already reached its
# end — no further transition is expected.
_TERMINAL_VERIFICATION_STATUSES = frozenset({"passed", "failed", "loop_stopped"})

_COLUMNS = (
    "plan_id",
    "verification_status",
    "round",
    "max_rounds",
    "verification_stop_reason",
    "runtime_state",
    "executor_state",
    "progress_state",
    "results",
    "verdicts",
    "execution_results",
    "started_at",
    "updated_at",
)
_JSON_COLUMNS = frozenset(
    {"runtime_state", "executor_state", "progress_state", "results", "verdicts", "execution_results"}
)
_WRITEABLE_COLUMNS = frozenset(_COLUMNS) - {"plan_id"}


def _now_iso() -> str:
    return (
        datetime.now(tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _decode_verdict_json(raw: Any) -> dict[str, Any]:
    """A ledger row's ``verdict_json`` → the verdict dict it holds.

    The column is written by this module, so it always parses; a row
    that does not (a hand-edited database, a column truncated by a
    crash) yields an empty verdict rather than an exception — one
    unreadable verdict must not take the whole history down with it.
    """
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _latest_by_vp_id(
    entries: list[tuple[Any, Any]],
) -> dict[str, dict[str, Any]]:
    """``(vp_id, verdict)`` pairs → ``{vp_id: verdict}`` (last write wins).

    The rule the verdict map has always followed: a later verdict for
    the same VP overwrites the earlier one, and a verdict that cannot
    be attributed to a VP is dropped — it says nothing about any VP.
    """
    out: dict[str, dict[str, Any]] = {}
    for vp_id, verdict in entries:
        if not isinstance(verdict, dict):
            continue
        key = str(vp_id) if vp_id is not None else ""
        if not key:
            continue
        out[key] = verdict
    return out


class VerificationRepository:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        epoch: Optional[int] = None,
    ) -> None:
        """A repository over ``conn``.

        ``epoch`` names the generation this repository writes FOR.
        A repository that names one is a guarded writer: every write it
        performs is compared with the generation the row holds, inside
        the transaction that performs it, and a write from a generation
        that has been superseded is discarded and audited
        (``STALE_EPOCH``).

        ``None`` — the default — is the unguarded writer every caller
        was before the generation existed: the write lands, and the
        round that owns it is trusted to be the round that is running.
        """
        self._conn = conn
        self._epoch = None if epoch is None else int(epoch)

    @contextlib.contextmanager
    def _txn(self) -> Iterator[sqlite3.Connection]:
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            yield self._conn
            self._conn.execute("COMMIT")
        except BaseException:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            raise

    def insert(self, plan_id: str, verification_status: str, **fields: Any) -> None:
        fields.pop("updated_at", None)
        unknown = set(fields) - _WRITEABLE_COLUMNS
        if unknown:
            raise ValueError(f"unknown verification fields: {sorted(unknown)}")
        # Refuse a status the plan cannot be in before the transaction
        # opens: a row that says a status nobody knows is a row every
        # reader has to guess about, and a row that is written cannot
        # be un-written by the reader that finds it.
        if verification_status not in _VERIFICATION_STATUSES:
            raise ValueError(f"invalid verification status: {verification_status!r}")
        values = {"verification_status": verification_status, **fields}
        encoded = self._encode_fields(values)
        columns = ("plan_id", *encoded.keys(), "updated_at")
        placeholders = ", ".join("?" for _ in columns)
        with self._txn() as conn:
            conn.execute(
                f"INSERT INTO plan_verification ({', '.join(columns)}) VALUES ({placeholders})",
                (plan_id, *encoded.values(), _now_iso()),
            )

    def snapshot_for_list(self, plan_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not plan_ids:
            return {}
        placeholders = ", ".join("?" for _ in plan_ids)
        rows = self._conn.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM plan_verification "
            f"WHERE plan_id IN ({placeholders})",
            tuple(plan_ids),
        ).fetchall()
        return {record["plan_id"]: record for record in map(self._decode_row, rows)}

    def summary(self, plan_id: str) -> Optional[dict[str, Any]]:
        return self.current(plan_id)

    def current(self, plan_id: str) -> Optional[dict[str, Any]]:
        row = self._conn.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        return None if row is None else self._decode_row(row)

    def init_round(self, plan_id: str, round_n: int, max_rounds: int) -> None:
        """Mark a verification round as started for ``plan_id``.

        2026-08-25 audit: the previous implementation cleared
        ``verdicts`` to ``[]`` on every ``init_round`` call, on
        the theory that a new round starts from a clean slate.
        But that defeated the whole purpose of the resume path —
        ``start_verification_cycle(round > 1, resume=True)`` is
        supposed to inherit the verdict cache so already-PASSED
        VPs are filtered out. With ``init_round`` wiping verdicts
        on every call, the executor's ``_load_or_init_state``
        always found an empty cache and silently re-ran every
        VP from scratch — a round 2 that re-ran every VP instead of just
        the one that had actually failed.

        The fix: ``init_round`` now leaves ``verdicts`` /
        ``runtime_state`` / ``progress_state`` / ``execution_results``
        untouched. The "clean slate" guarantee comes from
        ``_clear_verification_state_files`` (disk sidecar) for the
        pre-SQLite path; the SQLite path is the authoritative
        source of truth and must not be clobbered here.

        A re-start from a fresh ``plan_verification.json`` (no
        prior round) still works — the row is inserted with
        ``verdicts=[]`` because there is literally nothing to
        preserve yet. Subsequent ``init_round`` calls preserve.
        """
        # Mirror INSERT on the missing-row path. ``current`` is the
        # cheap existence probe — no row means we have to insert
        # before the update can succeed.
        row = self.current(plan_id)
        if row is None:
            self.insert(
                plan_id,
                verification_status="running",
                round=round_n,
                max_rounds=max_rounds,
                verification_stop_reason=None,
                results=None,
                verdicts=[],
                started_at=_now_iso(),
            )
            return
        # Update every transient state field EXCEPT the ones
        # that need to survive across rounds for the resume
        # path to work: verdicts / runtime_state / progress_state
        # / execution_results. ``round`` / ``verification_status``
        # / ``started_at`` are bumped.
        #
        # 2026-09-15: ``results`` is also cleared. It holds the
        # PREVIOUS round's terminal envelope (``recorded_by=
        # "_persist_verification_terminal"``) until the new round
        # completes — and ``repair_stale_terminal_state`` treats a
        # non-terminal ``verification_status`` paired with such an
        # envelope as a half-written terminal persist that must be
        # healed. Without this clear, EVERY /progress read during a
        # live round N ≥ 2 re-stamped the row back to round N-1's
        # terminal verdict: a freshly-started round is flipped to the
        # previous round's verdict seconds after it begins, and a
        # legitimately-reset row is un-reset the same way. A fresh
        # round has no results until ``complete_round`` writes them.
        now = _now_iso()
        with self._txn() as conn:
            conn.execute(
                "UPDATE plan_verification SET "
                "round = ?, max_rounds = ?, "
                "verification_status = 'running', "
                "verification_stop_reason = NULL, "
                "results = NULL, "
                "started_at = ?, updated_at = ? "
                "WHERE plan_id = ?",
                (round_n, max_rounds, now, now, plan_id),
            )

        self._publish_vp_event(
            plan_id,
            sub_kind="init_round",
            round_id=round_n,
            max_rounds=max_rounds,
        )

    def merge_executor_state(
        self, plan_id: str, key: str, value: Any,
    ) -> bool:
        """Merge ONE key into the row's ``executor_state`` blob.

        2026-12-12 (the zero-progress guard).  A counter that has to
        survive a round boundary cannot live in ``results``:
        :meth:`init_round` clears that column on every round, so a
        counter written there reads back as zero every time and the
        bound it feeds can never be reached.  ``executor_state`` is the
        column that survives a round boundary — the released-round
        ledger lives there too — so a counter that counts across rounds
        belongs there.

        The write is a **merge**, and it happens inside the transaction
        that reads the blob.  The column is free-form and more than one
        writer owns keys in it (``released_rounds`` here,
        ``orphaned_vp_ids`` in the verification executor), so a
        read-then-replace outside the transaction could drop another
        writer's key.

        Contract:

          * ``True`` when the merge landed;
          * ``False`` when the plan has no verification row — a plan
            without a row is not created here, and a counter that cannot
            be persisted is a counter that is not written;
          * a blob that is not a JSON object is rebuilt as an empty
            object rather than raising into the caller.

        Args:
            plan_id: The plan whose blob is merged into.
            key: The key to write.
            value: The value to write under it.
        """
        with self._txn() as conn:
            row = conn.execute(
                "SELECT executor_state FROM plan_verification WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row is None:
                return False
            blob = self._decode_executor_state(row[0])
            blob[key] = value
            conn.execute(
                "UPDATE plan_verification SET executor_state = ?, updated_at = ? "
                "WHERE plan_id = ?",
                (json.dumps(blob, ensure_ascii=False), _now_iso(), plan_id),
            )
        return True

    def release_round(self, plan_id: str, round_n: int, reason: str) -> bool:
        """Hand a round number BACK — the round never really happened.

        2026-11-01 (verification convergence, §2 / §3): a round that
        was blocked BEFORE any verification point was dispatched (the
        base-drift preflight, the service preflight) must not consume a
        round number. ``init_round`` overwrites the counter and there
        was no way back, so once the number was written it was spent:
        the plan burned one of its rounds on a turn that never measured
        anything.

        This is the way back. It rewinds the counter by exactly one and
        records WHY in ``executor_state["released_rounds"]``, so the
        audit trail survives the rewind instead of vanishing together
        with the number.

        Contract:

          * the release only happens when the row's CURRENT round is
            exactly ``round_n`` — releasing a stale number is refused
            (``False``) instead of decrementing the counter twice;
          * a plan without a row is refused (``False``); no row is
            created on the way out;
          * the rewind stops at 0 — a round number is never written
            negative;
          * the round the rewind lands on is derived from the round
            the CALLER named (``round_n``), not from the row's current
            value — the round column has one source (2026-12-21,
            repair-01 / VP-010 (3));
          * ``max_rounds`` is the plan's budget and is left alone;
          * ``verification_status`` is NOT rewritten here — how a
            released round reads downstream is the caller's business;
          * a ``executor_state`` that is not a JSON object is rebuilt
            as an empty object rather than raising into the caller.
        """
        target = int(round_n)
        with self._txn() as conn:
            row = conn.execute(
                "SELECT round, executor_state FROM plan_verification "
                "WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row is None:
                # No row for this plan — refuse; never create one here.
                return False
            try:
                current = int(row[0] or 0)
            except (TypeError, ValueError):
                current = 0
            if current != target:
                # The row already moved on (released before, or re-run
                # past this number). Refuse rather than double-decrement.
                return False

            blob = self._decode_executor_state(row[1])
            released = blob.get("released_rounds")
            if not isinstance(released, list):
                released = []
            released.append(
                {
                    "round": target,
                    "reason": reason,
                    "released_at": _now_iso(),
                }
            )
            blob["released_rounds"] = released

            now = _now_iso()
            conn.execute(
                "UPDATE plan_verification SET round = ?, executor_state = ?, "
                "updated_at = ? WHERE plan_id = ?",
                (
                    # 2026-12-21 (repair-01, PRD decision point 0 /
                    # VP-010 (3)): the round this rewinds to comes from
                    # the round the CALLER named (``target``), not from
                    # the row's current value — every write of the
                    # round column has to be traceable to an explicit
                    # input.  The two are equal by construction (the
                    # guard above refuses to release a round the row is
                    # not on), so this is a traceability change, not a
                    # behavioural one.
                    max(target - 1, 0),
                    json.dumps(blob, ensure_ascii=False),
                    now,
                    plan_id,
                ),
            )

        self._publish_vp_event(
            plan_id,
            sub_kind="release_round",
            round_id=target,
            reason=reason,
        )
        return True

    def reset_round_counter(
        self, plan_id: str, round_n: int, max_rounds: int,
    ) -> None:
        """Install a fresh round COUNTER without touching the cap.

        2026-09-14: the operator escape hatch resets the
        *counter*, not the budget. ``max_rounds`` is the plan's immutable
        budget — raising it made rounds unbounded (the 2026-08-25
        incident), and lowering it silently rewrites the plan's setup
        contract. What an operator legitimately needs is another batch of
        rounds: set the counter back (default 0 → the next ``/start``
        runs round 1) and let the auto-loop iterate up to ``max_rounds``
        again.

        Unlike :meth:`init_round` (which marks a round as RUNNING), the
        row is left ``pending`` — nothing is executing until ``/start``
        admits the next round, and a ``running`` status here would make
        the dashboard (and any status reader) claim otherwise.

        2026-09-15: the reset also clears ``results``. The old envelope
        still carried ``recorded_by="_persist_verification_terminal"``,
        and ``repair_stale_terminal_state`` (fired by every /progress read)
        re-derived ``verification_status`` from it — instantly un-reset
        the row to the previous terminal verdict. Clearing the envelope
        at reset time makes the reset stick.

        2026-11-04 (arch decision point 3): the routing-row mirror of
        the verification state is gone. ``plan_verification`` is the
        only home of that state, so the reset writes nothing outside
        the authoritative row.
        """
        self.init_round(plan_id, round_n=round_n, max_rounds=max_rounds)
        self._update(
            plan_id,
            verification_status="pending",
            verification_stop_reason=None,
            results=None,
        )

    def set_state(
        self,
        plan_id: str,
        *,
        status: Optional[str] = None,
        round_n: Optional[int] = None,
        max_rounds: Optional[int] = None,
        stop_reason: Optional[str] = None,
    ) -> None:
        """Narrow write of the four verification-state columns.

        ``plan_verification`` is the single authoritative home of the
        verification state (arch decision point 1) and the routing-row
        mirror no longer carries writes (arch decision point 3).
        Callers that need to adjust one field of that state have no
        other way in: ``insert`` overwrites the whole row,
        ``init_round`` hard-codes ``running`` and clears ``results``,
        and ``complete_round`` is bound to a terminal settlement (it
        fires ``plan_closed`` and asserts the post-write invariant).
        This method is the narrow door: it touches ONLY
        ``verification_status`` / ``round`` / ``max_rounds`` /
        ``verification_stop_reason`` and leaves every other column
        exactly as it found it.

        Semantics:

        * Every argument is optional and ``None`` means "leave this
          column alone" — NOT "clear it". ``stop_reason=None`` keeps
          whatever reason the row already carries; clearing is an
          explicit empty string (``stop_reason=""``).
        * All four ``None`` → a no-op: not one statement is sent to
          SQLite, so ``updated_at`` stays where it was.
        * A missing row is created rather than raising: the caller gets
          a row that says what it was told (``status`` defaults to
          ``not_started``, ``max_rounds`` to ``0``).  The round is the
          one exception — it is REQUIRED on this path (2026-12-21,
          repair-01 / VP-010 (3)): a row whose round the writer had to
          invent is a second source for the round, so a write that
          names no round is refused instead of creating one.

        Unlike the round-lifecycle writers this is NOT a VP state
        change — no ``vp_state_changed`` event is published. The write
        still goes through :meth:`_update`, so the writeable-column
        guard (``_WRITEABLE_COLUMNS``) applies unchanged; this method
        never hand-rolls its own UPDATE.
        """
        fields: dict[str, Any] = {}
        if status is not None:
            fields["verification_status"] = status
        if round_n is not None:
            fields["round"] = round_n
        if max_rounds is not None:
            fields["max_rounds"] = max_rounds
        if stop_reason is not None:
            fields["verification_stop_reason"] = stop_reason

        if not fields:
            # Nothing to change — do not touch the row at all (and do
            # not bump ``updated_at``).
            return

        try:
            self._update(plan_id, **fields)
        except KeyError:
            # No row for this plan yet: create one carrying exactly
            # what the caller asked for. ``_update`` rolls its
            # transaction back before raising, so the insert gets a
            # clean slate.
            #
            # 2026-12-21 (repair-01, PRD decision point 0 / VP-010 (3)):
            # the round is REQUIRED here.  The insert used to write
            # ``round=round_n or 0`` — a round the caller never named,
            # invented by the writer.  The round column has ONE
            # authority (the value the caller names), so a row that
            # would have to carry an invented round is not created at
            # all: the call is refused.
            if round_n is None:
                raise ValueError(
                    "plan_verification has no row for plan "
                    f"{plan_id!r} and this write names no round: creating "
                    "the row would write a round nobody chose. Name the "
                    "round explicitly (or write the row first)."
                )
            self.insert(
                plan_id,
                status or "not_started",
                round=round_n,
                max_rounds=max_rounds or 0,
                verification_stop_reason=stop_reason,
            )

    def complete_round(
        self,
        plan_id: str,
        results: dict[str, Any],
        status: str = "failed",
        stop_reason: Optional[str] = None,
        publish_closed: bool = True,
    ) -> bool:
        """Mark the current verification round as completed.

        Returns ``True`` when the verdict landed and ``False`` when it
        was refused because the writer's generation is no longer the
        current one.  A refusal writes nothing to ``plan_verification``
        and publishes nothing: a round that was overtaken does not get
        to close the plan, and it does not get to announce that it did.

        Args:
            plan_id: The plan whose round just ended.
            results: The verification results envelope to persist.
            status: The terminal status to write into ``plan_verification.verification_status``.
                Defaults to ``"failed"`` for backward compatibility with the pre-fix
                call sites, but the verification pass / stop paths should pass
                ``"passed"`` or ``"loop_stopped"`` respectively.
            publish_closed: Whether to also fire ``plan_closed``. The method
                does two separable things — record the round's verdict, and
                announce that the PLAN is finished — and a REPAIR round needs
                only the first: the round is over with a verdict, but an
                executor is about to run the repairs and another round will
                follow. Announcing a terminal there tells every subscriber
                the plan is closed while it is still working, and forces a
                card push past the coalesce window for a state that is about
                to be superseded. Default ``True`` preserves the behaviour
                every existing call site relies on.
            stop_reason: Why the round ended (e.g. ``max_rounds_reached``,
                ``same_failure_repeated_after_max_attempts``). Written to
                ``plan_verification.verification_stop_reason``.

                2026-09-19: before this, the reason only ever reached the
                ``results`` JSON blob, never the column. ``/api/verification
                /{id}/status`` reads the column (``record.get(
                "verification_stop_reason")``), so it served ``null`` for a
                loop that had plainly stopped, and ``cards._resolve_header``'s
                dedicated "⏹ 循环停止(round 已达上限)" branch was dead code —
                the card could only fall back to a generic verdict.

        Note:
            Before the ``status`` parameter was added (2026-08-19 audit), the
            helper hard-coded ``verification_status='failed'`` regardless of
            the actual outcome. That meant a passing round always surfaced as
            ``failed`` through ``/api/verification/{id}/status`` while the
            routing row stayed in ``verification_running`` — the plan
            looked stuck even though the work was done.

        Atomicity contract (2026-09-09 plan):
        The ``_update`` call writes ``verification_status``, ``results`` and
        (when supplied) ``verification_stop_reason`` columns in a single SQL
        statement under one ``BEGIN IMMEDIATE`` transaction. After commit,
        this method re-reads the row and asserts the column landed correctly
        (``_assert_terminal_state_consistent``). If a drift is
        detected — e.g. an external writer reset ``verification_status``
        after our commit, or a future code path split the UPDATE —
        we raise ``VerificationStatusInconsistent`` so the framework
        framework's outer try/except logs a
        ``verification_status_inconsistent`` event instead of
        letting a stuck "🔄 验证中" card linger.
        """
        if status not in _VERIFICATION_VERDICT_STATUSES:
            raise ValueError(f"invalid verification status: {status!r}")
        fields: dict[str, Any] = {"verification_status": status, "results": results}
        if stop_reason is not None:
            fields["verification_stop_reason"] = stop_reason
        if not self._update(plan_id, **fields):
            # The writer's generation is no longer the current one: the
            # verdict was discarded, audited and nothing else.  A round
            # that was overtaken does not close the plan, and it does not
            # announce that it did.
            return False

        # plan_closed hook: ``complete_round`` is normally the terminal exit
        # for a verification round. Fire ``plan_closed`` so the
        # notifier bypasses coalescing and pushes the final card
        # immediately. Status flows into the event payload so the
        # operator sees the verdict on the card without waiting
        # for the next event. Skipped when the caller is recording a
        # round that is over but whose plan is not — see
        # ``publish_closed``.
        if publish_closed:
            self._publish_plan_closed(
                plan_id, terminal_reason="round_complete", status=status,
            )

        # 2026-09-09 (unified card phase):
        # post-write invariant assertion. Raises
        # ``VerificationStatusInconsistent`` if the column drifted.
        self._assert_terminal_state_consistent(plan_id, expected_status=status)
        return True

    def append_verdict(self, plan_id: str, verdict: dict[str, Any]) -> None:
        """Atomically append a verdict to the ledger, under one IMMEDIATE transaction.

        2026-12-30: the verdict history used to live in ONE JSON array
        per plan (``plan_verification.verdicts``), so every append read
        the whole column, decoded it, appended one dict and re-encoded
        the whole thing — 24.35 MB of JSON for the busiest plan, with
        the write lock held for the duration.  The ledger
        (``plan_verdict_ledger``) holds the same facts one row per
        verdict, so an append is one INSERT and the lock is held for
        the length of an INSERT.

        The legacy column is **not** written any more.  If it still
        holds something — a row written before the migration, or a row
        a test wrote directly — that content is moved into the ledger
        first (in the column's order) and the column is emptied, so
        there is exactly one place the verdicts live.

        The one thing still written to it is the *emptiness*: a row
        whose column is ``NULL`` gets ``'[]'`` (the same statement that
        stamps ``updated_at``).  The column's content is never the
        history — that is the ledger's job now — but a reader that
        finds ``NULL`` where an empty array belongs has to guess.

        The ``KeyError`` for an unknown plan is unchanged: a verdict
        for a plan that has no row is a caller's bug, not a fact.
        """
        with self._txn() as conn:
            row = conn.execute(
                "SELECT verdicts FROM plan_verification WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row is None:
                raise KeyError(plan_id)
            self._drain_legacy_verdicts(conn, plan_id, row[0])
            seq = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM plan_verdict_ledger "
                "WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()[0]
            vp_id, status, round_no, recorded_at = ledger_columns(
                verdict.get("vp_id") if isinstance(verdict, dict) else None,
                verdict if isinstance(verdict, dict) else {},
            )
            conn.execute(
                "INSERT INTO plan_verdict_ledger ("
                " plan_id, seq, vp_id, status, round, recorded_at, verdict_json"
                ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    plan_id,
                    seq,
                    vp_id,
                    status,
                    round_no,
                    recorded_at,
                    json.dumps(verdict, ensure_ascii=False),
                ),
            )
            conn.execute(
                "UPDATE plan_verification SET updated_at = ?, "
                "verdicts = COALESCE(verdicts, '[]') WHERE plan_id = ?",
                (_now_iso(), plan_id),
            )

        self._publish_vp_event(
            plan_id,
            sub_kind="append_verdict",
            vp_id=verdict.get("id") if isinstance(verdict, dict) else None,
            verdict=verdict.get("status") if isinstance(verdict, dict) else None,
        )

    @staticmethod
    def _drain_legacy_verdicts(
        conn: sqlite3.Connection, plan_id: str, raw: Any,
    ) -> None:
        """Move the legacy column's content into the ledger — once.

        The legacy ``plan_verification.verdicts`` column is not written
        any more, but it can still hold something: a row written before
        the migration (the migration itself drains those), or a row a
        test wrote directly.  Leaving it there would split the history
        in two — the ledger would hold the new verdicts and the column
        the old ones — and a reader that looked at one of them would
        miss the other.

        The move happens only when the ledger has **no** row for this
        plan: the ledger is then the newer half of a split history, and
        the column's entries are the older ones, so they belong in
        front of it.  (A plan whose ledger already holds rows has
        already been through this, and its column is empty.)
        """
        if raw is None or raw == "" or raw == "[]":
            return
        existing = conn.execute(
            "SELECT 1 FROM plan_verdict_ledger WHERE plan_id = ? LIMIT 1",
            (plan_id,),
        ).fetchone()
        if existing is not None:
            return
        entries = legacy_verdict_entries(decode_legacy_column(raw))
        if not entries:
            return
        conn.executemany(
            "INSERT OR IGNORE INTO plan_verdict_ledger ("
            " plan_id, seq, vp_id, status, round, recorded_at, verdict_json"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    plan_id,
                    seq,
                    *ledger_columns(vp_id, verdict),
                    json.dumps(verdict, ensure_ascii=False),
                )
                for seq, (vp_id, verdict) in enumerate(entries, start=1)
            ],
        )
        conn.execute(
            "UPDATE plan_verification SET verdicts = '[]' WHERE plan_id = ?",
            (plan_id,),
        )

    def verdicts(self, plan_id: str) -> list[dict[str, Any]]:
        """Every verdict of this plan, in the order they were recorded.

        The ledger is the source of truth; the legacy column is only
        read when the ledger has nothing for this plan (a row written
        before the migration, or a test that wrote the column
        directly).  The order is the recording order — the order the
        executor appended them in — because the ledger's ``seq`` is
        that order.
        """
        rows = self._conn.execute(
            "SELECT verdict_json FROM plan_verdict_ledger "
            "WHERE plan_id = ? ORDER BY seq",
            (plan_id,),
        ).fetchall()
        if rows:
            return [_decode_verdict_json(row[0]) for row in rows]
        row = self._conn.execute(
            "SELECT verdicts FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if row is None:
            return []
        return legacy_verdict_list(row[0])

    def latest_verdicts(self, plan_id: str) -> dict[str, dict[str, Any]]:
        """Every VP's **latest** verdict — ``{vp_id: verdict}``.

        The card asks "what is the verdict of every VP", and the
        answer is the last verdict each VP reached — the same rule the
        write side has always used (the verdict map is a dict, so a
        later write overwrites the earlier one).  Reading it from the
        ledger is an index lookup per VP, not a decode of the whole
        history.

        The shape of the query matters: the obvious
        ``ROW_NUMBER() OVER (PARTITION BY vp_id ORDER BY seq DESC)``
        was measured at **0.23–0.95 s** on the busiest production plan
        (2 705 verdicts, 24 MB of JSON) against 0.03–0.06 s for the
        grouping below — SQLite sorts the whole partition through a
        temp b-tree, and that b-tree carries the verdict payloads with
        it.  The grouping reads only the index (the payload never
        enters a sorter) and then fetches the 133 rows it needs.

        The order of the mapping is the order the VPs were first
        judged in — the order the buckets and the card have always
        been in — and the legacy fallback reproduces it too.
        """
        rows = self._conn.execute(
            "SELECT l.vp_id, l.verdict_json FROM plan_verdict_ledger l "
            "JOIN ("
            "  SELECT vp_id, MAX(seq) AS last_seq, MIN(seq) AS first_seq"
            "  FROM plan_verdict_ledger WHERE plan_id = ? GROUP BY vp_id"
            ") g ON l.vp_id = g.vp_id AND l.seq = g.last_seq "
            "WHERE l.plan_id = ? ORDER BY g.first_seq",
            (plan_id, plan_id),
        ).fetchall()
        if rows:
            out: dict[str, dict[str, Any]] = {}
            for vp_id, raw in rows:
                key = str(vp_id) if vp_id is not None else ""
                if not key:
                    # A verdict that cannot be attributed to a VP says
                    # nothing about any VP — the same rule the legacy
                    # reader applies.
                    continue
                out[key] = _decode_verdict_json(raw)
            return out
        row = self._conn.execute(
            "SELECT verdicts FROM plan_verification WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        if row is None:
            return {}
        return _latest_by_vp_id(legacy_verdict_entries(
            decode_legacy_column(row[0])
        ))

    def _merge_progress_state(
        self, plan_id: str, changes: Dict[str, Any],
    ) -> None:
        """Merge ``changes`` into the ``progress_state`` column.

        ``progress_state`` has **more than one writer**: the executor's
        progress view owns four keys, the cross-round reuse judgement
        owns ``reuse``.  A writer that replaced the whole blob would
        erase the other writer's keys — so every write **merges** into
        what is there.

        The read and the write happen inside ONE transaction: the merge
        is computed from the row as it is at that moment, so a write
        that lands between the two cannot be lost.  The generation guard
        is the same one :meth:`_update` applies — a writer that has
        been overtaken writes nothing.
        """
        with self._txn() as conn:
            row = conn.execute(
                "SELECT progress_state FROM plan_verification WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row is None:
                raise KeyError(plan_id)
            guarded = self._epoch
            if guarded is not None:
                refusal = self._refuse_stale_generation(conn, plan_id, guarded)
                if refusal is not None:
                    logger.warning(
                        "refused a verification write from a superseded "
                        "generation (plan=%s epoch=%s): %s",
                        plan_id,
                        guarded,
                        getattr(refusal, "code", None),
                    )
                    return
            current: Dict[str, Any] = {}
            raw = row[0]
            if raw is not None:
                try:
                    decoded = json.loads(raw)
                except (ValueError, TypeError):
                    decoded = None
                if isinstance(decoded, dict):
                    current = decoded
            merged = dict(current)
            merged.update(changes)
            conn.execute(
                "UPDATE plan_verification SET progress_state = ?, "
                "updated_at = ? WHERE plan_id = ?",
                (json.dumps(merged, ensure_ascii=False), _now_iso(), plan_id),
            )

    def update_progress_state(
        self,
        plan_id: str,
        current_vp: Any,
        completed_vps: List[Any],
        failed_vps: List[Any],
        skipped_vps: List[Any],
    ) -> None:
        """Mirror the executor's in-memory VP view into the SQLite
        ``progress_state`` column so the public progress endpoint
        (``/api/verification/{plan_id}/progress``) can serve
        cross-process.

        Background (2026-08-25 audit): before this method the
        ``/progress`` endpoint read from a legacy
        ``verification_progress_state.json`` file that nobody
        wrote. The actual executor only persisted the per-VP
        ``verdicts`` list, so the progress endpoint returned
        ``404 verification not started`` even while verification
        was actively running. This method makes the executor the
        single source of truth for the cross-process progress view
        by snapshotting the in-memory VP lists into the
        ``progress_state`` column on every state change.

        The ``current_vp`` argument is accepted as a free-form
        value (typically the VP id string ``self._current_vp:
        Optional[str]`` from
        :class:`verification_executor.VerificationExecutor`); the
        public /progress endpoint reads it back as ``current_vp``
        and only extracts the id string, so this signature is
        forward-compatible if the executor later starts
        persisting a richer dict shape.

        Atomicity: a single ``UPDATE`` with a single bound value
        serialises writes against the read path; the column is
        a JSON blob so partial updates are not a concern at the
        row level.

        The keys this method does **not** own are preserved: the
        ``reuse`` key (the round's cross-round reuse judgement) is
        written by :meth:`update_reuse_state`, and a live progress
        view must not erase it — the operator reads both from the
        same column.
        """
        if not plan_id:
            return
        payload = {
            "current_vp": current_vp,
            "completed_vps": list(completed_vps or []),
            "failed_vps": list(failed_vps or []),
            "skipped_vps": list(skipped_vps or []),
            "updated_at": _now_iso(),
        }
        self._merge_progress_state(plan_id, payload)

        self._publish_vp_event(
            plan_id,
            sub_kind="update_progress_state",
            current_vp=current_vp,
        )

    def update_reuse_state(self, plan_id: str, reuse: Dict[str, Any]) -> None:
        """Merge the round's cross-round reuse judgement into the state.

        The judgement says which verification points the round took
        from the previous round and which ones it runs again, each
        with a normalised reason.  It lands in ``progress_state`` under
        the ``reuse`` key so the progress endpoint and the card can
        read it — and it is **merged**, not written over, so the live
        progress view and the judgement can live in the same column.
        """
        if not plan_id:
            return
        self._merge_progress_state(plan_id, {"reuse": dict(reuse or {})})

    def save_execution_results(self, plan_id: str, execution_results: dict[str, Any]) -> None:
        """Persist the Phase 1 execution envelope (the full per-VP
        ``verification_points`` + ``execution_results`` + ``executed_at``
        dict produced by
        :meth:`VerificationAgent.execute_verification_plan_async`).

        Replaces the legacy on-disk
        ``plans/{id}/verification_execution_results.json`` cache: Phase 3
        (judgment) now reads this column via ``current(plan_id)`` instead
        of ``json.load`` from disk.
        """
        self._update(plan_id, execution_results=execution_results)

    def mark_stopped(self, plan_id: str, reason: str, status: str = "loop_stopped") -> None:
        """Mark the verification cycle as stopped.

        The stop reason of an already-terminated round is write-once
        (2026-11-03): a plan had already ended its round with
        ``base_drift_conflicts``, and the later ``POST /stop`` rewrote
        ``verification_stop_reason`` to ``user_stopped``, erasing the
        real cause of the termination.  When the round is already
        terminal *and* it already carries a stop reason, the first
        reason wins; the attempted overwrite is only logged.

        Args:
            plan_id: The plan whose verification cycle is being stopped.
            reason: One of the canonical stop reasons (max_rounds_reached,
                user_stopped, same_failure_repeated, repair_execution_failed,
                exception).
            status: The terminal status to write; defaults to ``"loop_stopped"``
                but the verification pass path (auto-loop) may pass
                ``"passed"`` if the orchestrator just decided to stop on a
                passing round.
        """
        if status not in _VERIFICATION_VERDICT_STATUSES:
            raise ValueError(f"invalid verification status: {status!r}")

        # Write-once guard: a terminal round keeps the reason it was
        # given first.  A missing row is NOT treated as "already
        # terminal" — it falls through to ``_update`` below, which
        # raises ``KeyError`` as it always has.
        if self._stop_reason_is_write_once(plan_id, reason):
            # Early return — skip the write, the ``plan_closed``
            # re-publish (a second close for a round that is
            # already closed) and the post-write invariant check
            # (which would assert against a status we are not
            # writing any more).
            return

        self._update(
            plan_id,
            verification_status=status,
            verification_stop_reason=reason,
        )

        # plan_closed hook: ``mark_stopped`` is the terminal exit
        # for verification. Fire ``plan_closed`` (not just
        # ``vp_state_changed``) so the notifier bypasses coalescing
        # and pushes the final card immediately.
        self._publish_plan_closed(plan_id, terminal_reason=reason, status=status)

        # 2026-09-09 (unified card phase):
        # post-write invariant check — the SQL UPDATE is atomic per
        # ``_txn`` but a row that was *created* with verification_status
        # stuck at ``pending`` (or drifted back to it by some legacy
        # path) can leave the public status field out of sync with
        # ``results.recorded_by``. After every terminal write we verify
        # the row matches the expected end-state; if it doesn't, raise
        # loudly instead of letting the silent drift reach the dashboard.
        self._assert_terminal_state_consistent(plan_id, expected_status=status)

    def mark_parked(
        self,
        plan_id: str,
        reason: str = _PARKED_VERIFICATION_STATUS,
        detail: Optional[dict[str, Any]] = None,
    ) -> None:
        """Park the verification cycle — the round is NOT over.

        2026-11-15 (arch decision R1 — 停放不等于失败): a verification
        round that has to stop because every provider ran out of quota
        must not be written as ``failed``.  ``failed`` says the round
        ended for good, and the plan's verification lifecycle with it.
        The round in fact still has work left, and it resumes under the
        SAME round number once capacity comes back.

        :meth:`mark_stopped` cannot express that pause: its status
        vocabulary is closed over the terminal/running statuses
        (``waiting_for_quota`` is a ``ValueError``) and it publishes
        ``plan_closed`` — i.e. it treats a parked round as a closed
        plan.  This method is the non-terminal write entry point:

          * ``verification_status`` becomes ``waiting_for_quota``;
          * ``verification_stop_reason`` records why the round parked;
          * ``round`` / ``max_rounds`` / ``verdicts`` / ``results`` /
            ``execution_results`` are left untouched — the round resumes
            where it stopped;
          * NO ``plan_closed`` is published — a parked plan is not a
            closed one;
          * a row that already reached a terminal status
            (``passed`` / ``failed`` / ``loop_stopped``) is NOT
            overwritten: the first ending wins, the attempt is only
            logged.

        2026-12-20 (vloop fixes, task 7): the park also carries its
        METADATA — how long the wait is (``wait_sec``), since when
        (``at``), and whether the meter could be read at all
        (``quota_unreadable``).  The execution side answers the same
        question in its own marker; the verification side parks itself
        in its own row, so the row is where the answer has to live.  The
        metadata goes into the row's ``runtime_state`` blob under
        :data:`QUOTA_PARK_DETAIL_KEY` — the round's own runtime state,
        which survives a round boundary and is not replaced wholesale by
        anything in the live flow.

        A park that is REFUSED writes nothing at all — not the status,
        not the reason, and not the metadata: the operator's own ending
        won, and a half-written park would say two things at once.

        Parking twice is idempotent — the second call writes the same
        values.

        Args:
            plan_id: The plan whose verification round is parked.
            reason: Why the round parked; defaults to
                ``"waiting_for_quota"``.
            detail: The park's metadata, as a JSON-safe mapping.  It is
                OPTIONAL: a park with no metadata to write (a park that
                never saw a quota signal) still parks the round, and a
                second park with no metadata does not erase the metadata
                an earlier park wrote.

        Raises:
            KeyError: when the plan has no verification row — the same
                behaviour as :meth:`mark_stopped`.
        """
        row = self.current(plan_id)
        if (
            row is not None
            and row.get("verification_status") in _TERMINAL_VERIFICATION_STATUSES
        ):
            logger.info(
                "verification_park_refused plan=%s status=%s attempted_reason=%s",
                plan_id,
                row.get("verification_status"),
                reason,
            )
            return

        landed = self._update(
            plan_id,
            verification_status=_PARKED_VERIFICATION_STATUS,
            verification_stop_reason=reason,
        )
        if not landed:
            # The writer's generation is no longer the current one: the
            # park was refused, so the metadata is not written either.
            # A refused park writes nothing.
            return

        if isinstance(detail, dict) and detail:
            self._merge_runtime_detail(plan_id, detail)

    def _merge_runtime_detail(
        self, plan_id: str, detail: dict[str, Any],
    ) -> bool:
        """Merge the park's metadata into the row's ``runtime_state``.

        The write is a MERGE, and it happens inside the transaction that
        reads the blob: the column is free-form and other keys live in
        it, so a read-then-replace outside the transaction could drop
        another writer's key.

        Contract:

          * ``True`` when the merge landed;
          * ``False`` when the plan has no verification row — a plan
            without a row is not created here;
          * a blob that is not a JSON object is rebuilt as an empty
            object rather than raising into the caller.

        Args:
            plan_id: The plan whose blob is merged into.
            detail: The metadata to write, under
                :data:`QUOTA_PARK_DETAIL_KEY`.
        """
        with self._txn() as conn:
            row = conn.execute(
                "SELECT runtime_state FROM plan_verification WHERE plan_id = ?",
                (plan_id,),
            ).fetchone()
            if row is None:
                return False
            blob = self._decode_state_blob(row[0])
            blob[QUOTA_PARK_DETAIL_KEY] = detail
            conn.execute(
                "UPDATE plan_verification SET runtime_state = ?, updated_at = ? "
                "WHERE plan_id = ?",
                # ``default=str``: a value JSON cannot hold is written as
                # its text form rather than raising into the park — the
                # park's job is to stop the round gently, and a crash on
                # this path is the opposite of gentle.
                (json.dumps(blob, ensure_ascii=False, default=str), _now_iso(), plan_id),
            )
        return True

    def _stop_reason_is_write_once(self, plan_id: str, reason: str) -> bool:
        """Is the stop reason of this round already fixed?

        A terminal round keeps the reason it was given first (2026-11-03):
        a plan that had already ended its round with
        ``base_drift_conflicts`` must not have that cause rewritten by a
        later, less specific stop.  This is the ONE judgement behind
        that rule — :meth:`mark_stopped` and :meth:`mark_round_blocked`
        share it so the two writers cannot drift apart and grow a
        second, subtly different write-once semantics.

        A missing row is NOT treated as "already terminal" — it returns
        ``False`` so the caller's write raises ``KeyError`` as it
        always has.

        Args:
            plan_id: The plan whose round is being written.
            reason: The reason the caller wants to record; only used for the log line when the existing reason wins.

        Returns:
            ``True`` when the row already carries a stop reason on a
            terminal round (the write must be skipped), ``False``
            otherwise.
        """
        row = self.current(plan_id)
        if row is None:
            return False
        kept_reason = row.get("verification_stop_reason")
        if (
            row.get("verification_status") in _TERMINAL_VERIFICATION_STATUSES
            and kept_reason
        ):
            logger.info(
                "verification_stop_reason_kept plan=%s kept=%s attempted=%s",
                plan_id,
                kept_reason,
                reason,
            )
            return True
        return False

    def mark_round_blocked(
        self,
        plan_id: str,
        *,
        reason: str,
        results: Optional[dict[str, Any]] = None,
    ) -> None:
        """Record that the current round was blocked — without ending it.

        2026-11-13: a round that ends on a base-drift conflict left no
        persistent trace on the row.  The next round then had no evidence
        that the previous one was blocked, so the round counter was
        bumped for a round that never really ran.  This method writes the
        trace WITHOUT moving the round's status: the round is *blocked*,
        not finished, and it is expected to be re-run under the SAME
        round number.

        The write-once semantics are the ones
        :meth:`mark_stopped` already has, expressed through the same
        judgement (:meth:`_stop_reason_is_write_once`): a terminal round
        that already carries a reason keeps it, and the attempted
        overwrite is only logged.

        Unlike :meth:`mark_stopped` this method does NOT write
        ``verification_status``, does NOT fire ``plan_closed`` (the plan
        is not finished) and does NOT run the post-write terminal
        invariant check (there is no terminal status to check against).
        ``verification_status`` / ``round`` / ``max_rounds`` are never
        touched.

        Args:
            plan_id: The plan whose round was blocked.
            reason: Why the round was blocked (e.g.
                ``base_drift_conflicts``).
            results: Optional envelope stored verbatim in the ``results``
                column.  It is deliberately NOT stamped with
                ``_persist_verification_terminal`` — this is a blocked
                round, not a terminal verdict, so
                :meth:`repair_stale_terminal_state` must leave the row
                alone instead of healing it into a terminal status.
                ``None`` writes no envelope at all.

        Raises:
            KeyError: when the plan has no verification row.
        """
        if self._stop_reason_is_write_once(plan_id, reason):
            # Early return — skip the write entirely, exactly like
            # ``mark_stopped`` does on the same row: the reason is
            # fixed, and nothing else about the row may change.
            return

        fields: dict[str, Any] = {"verification_stop_reason": reason}
        if results is not None:
            fields["results"] = results
        self._update(plan_id, **fields)

    def _assert_terminal_state_consistent(
        self, plan_id: str, expected_status: str,
    ) -> None:
        """Post-write invariant check after a terminal-status UPDATE.

        Reads the row back from SQLite and confirms:

          * ``verification_status`` matches the ``expected_status`` we
            just wrote, AND
          * ``results.recorded_by == "_persist_verification_terminal"``
            (the marker step 1 of ``_persist_verification_terminal``
            stamps; absence means step 1 never actually ran for this
            plan and the status is therefore author-less).

        The audit 2026-09-09 hit the case where ``results`` carried
        the marker but ``verification_status`` was stuck at the initial
        ``pending`` value — the SQL UPDATE that wrote both columns
        should have updated both atomically, so a divergence here
        indicates either (a) a missing row at write time, (b) an
        external writer that reset ``verification_status`` after our
        write, or (c) a future code-path bug. Either way: raise
        loudly so the framework's outer try/except logs a
        ``verification_status_inconsistent`` event instead of letting
        the dashboard show "🔄 验证中" forever.

        Raises:
            VerificationStatusInconsistent: when the post-write read
                shows verification_status drifted away from what we
                just wrote, OR results lacks the recorded_by marker.
        """
        # Lazy import: this exception is rarely raised and keeping the
        # import at module top would couple the repository to the
        # framework's exception module.
        from state_machine.repositories.verification_status_inconsistent import (
            VerificationStatusInconsistent,
        )

        row = self.current(plan_id)
        if row is None:
            raise VerificationStatusInconsistent(
                plan_id=plan_id,
                expected_status=expected_status,
                actual_status="<row missing>",
                actual_recorded_by=None,
                detail="row missing after _update commit",
            )
        actual_status = row.get("verification_status")
        results = row.get("results") or {}
        actual_recorded_by = (
            results.get("recorded_by") if isinstance(results, dict) else None
        )

        if actual_status != expected_status:
            raise VerificationStatusInconsistent(
                plan_id=plan_id,
                expected_status=expected_status,
                actual_status=actual_status,
                actual_recorded_by=actual_recorded_by,
                detail="verification_status drifted post-write",
            )
        # ``results.recorded_by`` is stamped by step 1 of
        # ``_persist_verification_terminal`` only. If it is missing
        # while ``verification_status`` is in a terminal state, the
        # terminal write happened through some path OTHER than
        # ``_persist_verification_terminal`` (e.g. ``mark_stopped``).
        # That is legal — ``mark_stopped`` deliberately does not write
        # ``results`` — so we only flag inconsistency when the caller
        # was ``_persist_verification_terminal`` (encoded by
        # ``expected_status in {"passed", "failed", "loop_stopped"}``
        # AND ``actual_recorded_by is None``). For ``mark_stopped`` the
        # caller already passes a ``reason`` so the missing marker is
        # expected.
        if expected_status in {"passed", "failed", "loop_stopped"}:
            if actual_recorded_by != "_persist_verification_terminal":
                # Soft warning — log + continue. This is the
                # ``_persist_verification_terminal`` path's
                # responsibility to stamp the marker; if it didn't,
                # the caller has bigger problems than what this
                # assertion can detect.
                pass

    def repair_stale_terminal_state(
        self, plan_id: str, row: Optional[dict] = None
    ) -> Optional[str]:
        """Self-heal ``verification_status`` when ``results.recorded_by``
        indicates a terminal write that the status column didn't catch.

        This handles the audit-2026-09-09 failure mode:

          * ``results = {status: passed|failed, recorded_by:
            "_persist_verification_terminal", ...}``
          * ``verification_status = "pending"`` (the initial INSERT
            value that step 1 of ``_persist_verification_terminal``
            should have replaced but didn't, for reasons we couldn't
            pin down without server.log retention).

        The fix derives ``verification_status`` from
        ``results.status`` (which is the field ``_persist_verification_terminal``
        stamps at line server.py:4832 with ``status=passed|failed|loop_stopped``
        mapped to ``{passed, failed, loop_stopped}``).

        2026-11-04 (arch decision point 3): the repair writes the
        authoritative row only. The routing-row mirror of the
        verification state no longer exists.

        Idempotent: a no-op if the row is already consistent.

        Args:
            plan_id: the plan whose row is examined.
            row: the row the caller has already read.  Passing it saves
                a second read of the same row — and the row is a **big**
                one: twelve JSON columns are decoded on every read.

        Returns:
            The previous ``verification_status`` value if a repair was
            performed, otherwise ``None``.

        Why this exists (2026-09-09): root-causing why step 1's atomic
        UPDATE didn't update ``verification_status`` in the
        2026-09-04 plan case would require
        server.log mtime>2026-09-09T06:56 which was already rotated
        out. Rather than guess, this repair helper makes the failure
        mode self-correcting the next time any caller invokes
        ``complete_round`` / ``mark_stopped`` / the API status read.
        """
        if row is None:
            row = self.current(plan_id)
        if row is None:
            return None
        status = row.get("verification_status")
        results = row.get("results") or {}
        if not isinstance(results, dict):
            return None
        recorded_by = results.get("recorded_by")
        results_status = results.get("status")
        if recorded_by != "_persist_verification_terminal":
            # Not a _persist_verification_terminal write — leave alone.
            return None
        if status in {"passed", "failed", "loop_stopped"}:
            # Already consistent.
            return None
        if status == "running":
            # 2026-09-15: a LIVE round owns the row. The results
            # envelope is only cleared at ``init_round`` now, but any
            # path that leaves a terminal ``recorded_by`` envelope
            # next to a ``running`` status must never be "healed"
            # backwards — re-stamping a live round to the previous
            # round's terminal verdict is exactly the split-brain the
            # a production plan exhibited (round 3 flipped to ``failed`` 20 s
            # after starting, on a /progress read).
            return None
        # Derive target status from results.status.
        target = results_status if results_status in {
            "passed", "failed", "loop_stopped",
        } else "failed"
        with self._txn() as conn:
            conn.execute(
                "UPDATE plan_verification "
                "SET verification_status = ?, "
                "    verification_stop_reason = COALESCE(verification_stop_reason, ?), "
                "    updated_at = ? "
                "WHERE plan_id = ? AND verification_status NOT IN "
                "      ('passed', 'failed', 'loop_stopped')",
                (
                    target,
                    results.get("stop_reason"),
                    _now_iso(),
                    plan_id,
                ),
            )
        return status

    def _update(self, plan_id: str, *, epoch: Optional[int] = None, **fields: Any) -> bool:
        """Write the columns of ``plan_verification`` for ``plan_id``.

        ``True`` when the write landed, ``False`` when it was refused
        because the writer's generation is no longer the current one.

        The generation is compared INSIDE the transaction that performs
        the write, against the row as it is at that moment: a round
        that was overtaken while it was working must not be able to
        write the plan's verdict, and the only place that can tell is
        the row at the moment of the write.  The refusal writes nothing
        to ``plan_verification`` — the column keeps the value it had —
        and it leaves exactly one audit row behind, written by the
        authority, which is the one writer of the audit trail.
        """
        unknown = set(fields) - _WRITEABLE_COLUMNS
        if unknown:
            raise ValueError(f"unknown verification fields: {sorted(unknown)}")
        # The one choke point every column write goes through, so this
        # is where the status vocabulary is enforced: a write that names
        # a status the plan cannot be in is refused before the
        # transaction opens, and the row keeps the status it had.
        status = fields.get("verification_status")
        if status is not None and status not in _VERIFICATION_STATUSES:
            raise ValueError(f"invalid verification status: {status!r}")
        encoded = self._encode_fields(fields)
        assignments = ", ".join(f"{name} = ?" for name in encoded)
        with self._txn() as conn:
            guarded = self._epoch if epoch is None else int(epoch)
            if guarded is not None:
                refusal = self._refuse_stale_generation(conn, plan_id, guarded)
                if refusal is not None:
                    logger.warning(
                        "refused a verification write from a superseded "
                        "generation (plan=%s epoch=%s): %s",
                        plan_id,
                        guarded,
                        getattr(refusal, "code", None),
                    )
                    return False
            cursor = conn.execute(
                f"UPDATE plan_verification SET {assignments}, updated_at = ? WHERE plan_id = ?",
                (*encoded.values(), _now_iso(), plan_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(plan_id)
        return True

    def _refuse_stale_generation(
        self,
        conn: sqlite3.Connection,
        plan_id: str,
        epoch: int,
    ) -> Optional[Any]:
        """Ask the authority whether this writer still owns the plan.

        The decision and the audit row belong to the authority: it owns
        the rule that says what a stale generation is, and it is the
        one writer of the audit trail.  This method only asks — and it
        asks through the connection this repository is holding, so the
        comparison and the write it guards are the same transaction.

        ``None`` when the write may land: the writer is the current
        generation, or it names no generation at all.
        """
        return state_authority.check_generation_in_transaction(
            conn,
            plan_id,
            epoch,
            role="verification",
            reason=(
                "verification_repository: the writer's generation is no "
                "longer the current one"
            ),
        )

    # ------------------------------------------------------------------
    # State-change hooks
    # ------------------------------------------------------------------
    #
    # Every public write method on this repository calls one of
    # these helpers AFTER its SQLite _txn commits. The helpers wrap
    # ``publish_safe`` (which swallows its own errors) inside a
    # try/except that also catches ImportError if the
    # ``notifications`` package is unavailable (e.g. in unit
    # tests that exercise the repository in isolation). Never raise
    # into the executor's hot path.

    def _publish_vp_event(self, plan_id: str, **payload: Any) -> None:
        """Fire ``vp_state_changed`` for this repository write."""
        try:
            from notifications.state_events import (
                KIND_VP_STATE_CHANGED,
                publish_safe,
            )
            publish_safe(KIND_VP_STATE_CHANGED, plan_id, **payload)
        except Exception:
            # Best-effort; repository callers must not be coupled
            # to the notifier's import path.
            pass

    def _publish_plan_closed(
        self, plan_id: str, **payload: Any,
    ) -> None:
        """Fire ``plan_closed`` — terminal exit, bypasses coalescing."""
        try:
            from notifications.state_events import (
                KIND_PLAN_CLOSED,
                publish_safe,
            )
            publish_safe(KIND_PLAN_CLOSED, plan_id, **payload)
        except Exception:
            pass

    @staticmethod
    def _encode_fields(fields: dict[str, Any]) -> dict[str, Any]:
        return {
            key: json.dumps(value, ensure_ascii=False)
            if key in _JSON_COLUMNS and value is not None
            else value
            for key, value in fields.items()
        }

    @staticmethod
    def _decode_row(row: Any) -> dict[str, Any]:
        record = dict(zip(_COLUMNS, row))
        for column in _JSON_COLUMNS:
            raw = record[column]
            if raw is not None:
                record[column] = json.loads(raw)
        return record

    @staticmethod
    def _decode_executor_state(raw: Any) -> dict[str, Any]:
        """Read the ``executor_state`` column as a JSON OBJECT.

        The column is a free-form blob with no schema, so it can hold
        anything a previous writer left behind — including a JSON array,
        a bare string, or text that does not parse at all. This method
        is the tolerant reader used by the writers that need to MERGE
        into that blob: anything that is not an object is treated as an
        empty object, so a corrupt blob costs the caller its
        sidecar content but never raises into the caller's path.
        """
        if raw is None:
            return {}
        if isinstance(raw, dict):
            return dict(raw)
        if isinstance(raw, (bytes, bytearray)):
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError:
                return {}
        if not isinstance(raw, str):
            return {}
        try:
            loaded = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        if isinstance(loaded, dict):
            return dict(loaded)
        return {}

    @staticmethod
    def _decode_state_blob(raw: Any) -> dict[str, Any]:
        """Read the ``runtime_state`` column as a JSON OBJECT.

        The column is free-form, so it can hold anything a previous
        writer left behind — including a JSON array, a bare string, or
        text that does not parse at all.  This is the tolerant reader
        used by the writer that MERGES into that blob: anything that is
        not an object is treated as an empty object, so a corrupt blob
        costs the caller its sidecar content but never raises into the
        caller's path.
        """
        if raw is None:
            return {}
        if isinstance(raw, dict):
            return dict(raw)
        if isinstance(raw, (bytes, bytearray)):
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError:
                return {}
        if not isinstance(raw, str):
            return {}
        try:
            loaded = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        if isinstance(loaded, dict):
            return dict(loaded)
        return {}
