"""The task statuses the executor will never schedule again.

Why this module exists
----------------------

The executor's own rule — *a task in one of these statuses is finished,
so it must not be scheduled again* — was written down in :mod:`agent`,
and a second module that had to answer the same question wrote down its
own list.  Two lists are two answers.

The second list was missing the statuses the executor had since grown
(``failed`` and ``superseded``), so a row the executor would never run
was read as runnable.  A task id handed out for such a row is an **empty
dispatch**: the executor finds an empty queue, reports "all tasks
completed", and exits successfully — a round that looks like it repaired
something and repaired nothing.

So the set lives here, in a leaf module both sides import:

* :mod:`agent` — the dispatcher itself;
* :mod:`verification_agent` — the base-drift channel, which writes a
  merge task and has to know whether the row it landed on is one the
  executor will run.

A leaf module carries no imports of its own, so neither side can reach
the other through it.  That is how the historical
``verification_agent -> agent`` cycle was born, and it is why the
constant lives here rather than in either of them.
"""

from __future__ import annotations

__all__ = ["EXECUTOR_TERMINAL_TASK_STATUSES"]


#: The task statuses the executor will never schedule again.
#:
#: Excluded: ``completed``, ``failed``, ``skipped``.
#: NOT excluded: ``pending`` (needs scheduling), ``in_progress`` (a crash
#: recovery point that may still finish), ``breakdown_in_progress`` (a
#: parent task whose children have just been inserted into tasks.json and
#: must remain in the DAG so the children can be scheduled).
#:
#: ``superseded``
#:     Refiner-orphan residue that must NOT be re-executed.  Set by
#:     ``_load_tasks`` when a state.db entry is not in ``tasks.json`` and
#:     either has no full fields (so it cannot be reconciled into the
#:     DAG) or is already in a terminal state (so re-running would
#:     re-write a finished task).  See
#:     ``PlanTaskRepository.iter_orphan_tasks`` and the
#:     ``task_orphans_reconciled`` audit event.
#:
#:     2026-10-16: the meaning is NARROWED to "this row stopped running
#:     because its work was handed to breakdown children", and the
#:     resolver follows that pointer (see ``_resolve_upstream_candidates``).
#:     Rows that mean "the premise was revoked" are ``voided`` below
#:     instead — those two used to share this one label, which is why a
#:     split parent used to read as a permanent red failure on the card.
#:
#: ``voided``
#:     2026-10-16: the premise behind this task was revoked (a
#:     verification reset discarded the verdicts it was generated from,
#:     or a human ran the ``obsolete`` delta action).  It and its whole
#:     downstream subtree are marked by ``TaskManager.void_task``;
#:     neither the dispatcher nor the card may schedule or count it as
#:     work.  Distinguishing it from ``superseded`` is what lets a split
#:     parent be "handed over" while a voided one is "cancelled" — same
#:     terminal-ness, opposite resolver behaviour, and
#:     ``is_dependency_ready`` treats them differently on purpose.
#:
#: ``dependency_failed`` is deliberately NOT in this set: the "downstream
#: tasks continue running" rule means there is no propagation-driven
#: terminal status.  A failed leaf stays ``failed`` (and is detected by
#: ``_is_plan_failed``) but its downstream tasks keep their own
#: lifecycle, not a synthesised ``dependency_failed`` label.
EXECUTOR_TERMINAL_TASK_STATUSES = frozenset({
    "completed",
    "failed",
    "skipped",
    "superseded",
    "voided",
})
