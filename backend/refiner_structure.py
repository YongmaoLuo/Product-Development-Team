"""The refiner's structural mutation, decided once for both truth sources.

The refiner returns a whole new task list, not a diff. Two stores have
to end up agreeing on it:

  * ``tasks.json`` — the authored, static definition (written by
    :meth:`TaskManager.set_tasks`);
  * ``plan_tasks`` in ``state.db`` — the runtime DAG the dispatcher
    schedules from (written by :class:`PlanTaskRepository`).

Until 2026-09-16 the agent fed the *raw* LLM list to the disk writer and
a *separately derived* id diff to the database writer. The two
derivations disagreed in two ways, both observable:

1. **Repair tasks.** The database path skipped any task whose
   ``task_group`` starts with ``repair`` (the orchestrator owns those;
   the refiner has no knowledge of the VP-failed → repair-round
   mapping), but the disk path had no such guard. A refiner that
   dropped a ``repair-*`` row from its returned list deleted it from
   ``tasks.json`` while the row lived on in SQLite — and on the next
   ``_load_tasks`` the row came back through the orphan-reconcile step.
   The task flickered between stores instead of simply surviving.

2. **Split parents.** The database path deleted the parent row; the
   disk path relied on the whole-file rewrite to drop it. If the two
   ever ran out of step the parent stayed on disk with no row to
   hydrate a terminal status from, came back as ``pending``, and the
   dispatcher re-executed it — the "re-executes the original parent
   task forever" dead-lock.

The fix is to make the decision **once**, here, as a pure function, and
hand the *same* answer to both writers. :func:`plan_refiner_structure`
takes the pre-refinement list and the refiner's returned list and
produces the single list both stores must converge on, plus the ids that
were added, removed, reinstated or reverted — so the caller can also log
what happened instead of leaving an operator to diff two files.

This module has no I/O and imports nothing from the agent, so the rules
can be tested directly (see ``tests/unit/test_refiner_structure.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: ``task_group`` prefix marking tasks the refiner does not own. Matched
#: with ``startswith`` so it covers both the legacy ``RP-*`` ids
#: (``task_group="repair-round-N"``) and the post-v9 ``R{number}-{i}``
#: schema. ``agent.AutonomousAgent._TERMINAL_REPAIR_TASK_GROUP_PREFIX``
#: carries the same literal; it is passed in explicitly rather than
#: imported so this module stays dependency-free.
DEFAULT_PROTECTED_TASK_GROUP_PREFIX = "repair"

#: Static fields compared to decide whether the refiner *edited* a
#: protected task. Runtime fields (``status``, ``failure_reason``, …)
#: are deliberately excluded: the LLM echoes stale copies of them and a
#: difference there is not an edit worth reverting.
#:
#: ``depends_on`` is excluded as well (2026-12-10). The dependency
#: structure is not the refiner's to write, so a difference there is not
#: an edit worth reverting either — and it must not be *reported* as
#: one, or every repair task whose dependencies ``depends_on_fixup``
#: had rewritten would show up as "the refiner tried to edit it".
_PROTECTED_COMPARE_FIELDS: Tuple[str, ...] = (
    "title",
    "description",
    "test_command",
    "test_commands",
    "files_to_modify",
    "model_type",
    "project_dir",
)

#: The fields that make up a protected task's **content** — the values
#: the protection freezes. The refiner may not rewrite what a repair
#: round decided; it may refine everything else (its dependency
#: structure, the keys it adds).
#:
#: Deliberately narrower than ``_PROTECTED_COMPARE_FIELDS``: the
#: comparison asks "did the refiner touch this task at all?", the freeze
#: asks "which of its values are the repair round's to decide?".
_PROTECTED_CONTENT_FIELDS: Tuple[str, ...] = (
    "title",
    "description",
    "test_command",
    "test_commands",
    "files_to_modify",
)

#: The fields that make up a task's **judging command** — the objective
#: half of the dual-criterion completion rule.
#:
#: Deliberately separate from ``_PROTECTED_COMPARE_FIELDS``, because the
#: rule they carry is universal rather than group-scoped. A task that can
#: rewrite its own judge is grading its own homework whether or not it
#: belongs to the repair group, and the fields the refiner may
#: legitimately refine (``title``, ``description``, ``depends_on``,
#: ``files_to_modify``) are exactly the ones that must NOT be frozen.
_JUDGE_FIELDS: Tuple[str, ...] = ("test_command", "test_commands")


def _judge_commands(task: Any) -> Tuple[Tuple[str, ...], str]:
    """Normalised ``(list_form, single_form)`` view of a task's judge.

    Normalised because the two shapes are interchangeable and an LLM
    echoes them inconsistently: ``test_commands: []`` and an absent
    ``test_commands`` mean the same thing, and so do ``""`` and a missing
    ``test_command``. Comparing raw values would report a rewrite every
    time the model switched shape without changing the command.
    """
    try:
        raw_list = task.get("test_commands") or []
        raw_single = task.get("test_command") or ""
    except AttributeError:
        return (), ""
    commands = tuple(
        str(item).strip() for item in raw_list if str(item or "").strip()
    )
    return commands, str(raw_single).strip()


def is_protected(
    task: Any,
    prefix: str = DEFAULT_PROTECTED_TASK_GROUP_PREFIX,
) -> bool:
    """True when ``task`` belongs to a task group the refiner must not touch."""
    try:
        group = task.get("task_group")
    except AttributeError:
        return False
    return isinstance(group, str) and bool(group) and group.startswith(prefix)


def _content_of(
    task: Any,
    keys: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """The comparable static content of a task dict (see compare fields).

    ``keys`` narrows the view to a subset of fields — the content fields
    the protection freezes, as opposed to the full compare set.
    """
    fields = _PROTECTED_COMPARE_FIELDS if keys is None else tuple(keys)
    try:
        return {f: task.get(f) for f in fields}
    except AttributeError:
        return {}


def _restore_protected(
    original: Dict[str, Any],
    replacement: Any,
) -> Dict[str, Any]:
    """The protected task as the merge of its old and its refined dict.

    The content fields come from ``original`` — the refiner does not get
    to rewrite what a repair round decided — and everything else comes
    from ``replacement``, the refiner's own version.

    That is a **field-level** merge, not a whole-dict replacement, and
    the difference is the whole point (2026-12-10). The restore used to
    write the old dict over the refiner's entry, which froze the
    content *and* the dependency structure: ``depends_on_fixup`` had
    already pointed a downstream task at the children its parent was
    split into, and the restore put the old parent id back. The
    protection had become a third writer of the dependency graph — the
    2026-10-14 (``repair-r3-08-1``) and 2026-10-29 (``repair-r1-01-2``)
    incidents are what that cost.

    A key only one of the two dicts has survives: the old dict's keys
    are the base, and the refiner's keys are copied over it. A content
    field the old dict never carried is not introduced — there is no old
    value to restore, and the refiner's value must not sneak in through
    the gap.
    """
    restored = dict(original)
    content = _content_of(original, keys=_PROTECTED_CONTENT_FIELDS)
    for field in content:
        if field in original:
            restored[field] = content[field]
        else:
            restored.pop(field, None)
    if isinstance(replacement, dict):
        for key, value in replacement.items():
            if key in _PROTECTED_CONTENT_FIELDS:
                continue  # the content is the old dict's to decide
            restored[key] = value
    return restored


def inherit_failed_vp(
    parent_id: str,
    effective_by_id: Dict[str, Dict[str, Any]],
    failed_vp_by_task_id: Any,
) -> List[str]:
    """Copy a split parent's ``failed_vp_id`` onto each of its children.

    2026-10-13. The breakdown children of a repair task were born with no
    ``failed_vp_id``: the refiner authors their content, and the field is
    stamped by the orchestrator when it *generates* a repair task. Every
    such row already written reads NULL, and
    ``verification_loop._get_pending_repair_tasks`` revives a ``failed``
    row only when its VP is in this round's failure set — so a child that
    failed was stranded exactly the way the deleted parent used to be.

    A child is the parent's work continuing — its own description says so,
    naming the parent task whose verdict it addresses — so the VP it was
    written for is the parent's. Only ``failed_vp_id`` is
    copied. ``round`` is deliberately NOT: a NULL round is what keeps the
    child out of ``_supersede_prior_round_repairs``, which retires rows
    from a *strictly earlier* round for the same VP
    (``row_round is None → continue``) and would otherwise cancel the
    revival on the very next round.

    ``failed_vp_by_task_id`` is supplied by the caller because
    ``failed_vp_id`` lives only in ``plan_tasks`` — ``SubTask`` has no
    such field and ``TaskManager._STATIC_TASK_FIELDS`` never carried it,
    so ``current_tasks`` cannot know it. See
    ``AutonomousAgent._repair_failed_vp_map``.

    Mutates ``effective_by_id`` in place (the dicts
    :attr:`RefinerStructurePlan.effective` is built from) and returns the
    ids it stamped.
    """
    if not failed_vp_by_task_id:
        return []
    try:
        vp_id = str(failed_vp_by_task_id.get(parent_id) or "").strip()
    except AttributeError:
        return []
    if not vp_id:
        return []
    stamped: List[str] = []
    prefix = f"{parent_id}-"
    for cid, child in effective_by_id.items():
        if not isinstance(cid, str) or not cid.startswith(prefix):
            continue
        try:
            if str(child.get("failed_vp_id") or "").strip():
                continue  # the refiner declared one; do not clobber it
        except AttributeError:
            continue
        child["failed_vp_id"] = vp_id
        stamped.append(cid)
    return sorted(stamped)


def unconstructable_entries(
    updated_tasks: Sequence[Any],
) -> List[Tuple[str, str]]:
    """``[(task_id, reason)]`` for refiner entries that cannot become a task.

    The refiner is an LLM, so its returned list is untrusted input. A
    single entry that does not satisfy :class:`task.SubTask` — most
    commonly an absolute ``files_to_modify`` path, which the model
    reaches for when the file it has in mind lives outside the executor's
    ``project_dir`` — used to be discovered only when
    ``TaskManager.set_tasks`` constructed the model, at which point the
    ``pydantic.ValidationError`` propagated out of
    ``_refine_after_failure``, was caught by the generic task handler, and
    surfaced as ``task_error`` followed by ``execution_stopped | No
    schedulable micro-layer found``. That reads like a dispatcher bug and
    strands the plan; it is neither — the refiner returned junk, which is
    a normal thing for an LLM to do and must be rejected like the other
    ``refine_rejected`` cases rather than allowed to crash the loop.

    Validating here rather than inside the writer keeps the check ahead
    of *both* stores, so a rejected refinement leaves the previous good
    task list exactly as it was.
    """
    from task import SubTask

    problems: List[Tuple[str, str]] = []
    for entry in updated_tasks or []:
        if not isinstance(entry, dict):
            problems.append((
                "<non-dict>",
                f"entry is {type(entry).__name__}, expected a mapping",
            ))
            continue
        tid = str(entry.get("id") or "<missing id>")
        try:
            SubTask(**entry)
        except Exception as exc:  # noqa: BLE001 - any validation failure
            problems.append((tid, f"{type(exc).__name__}: {str(exc)[:300]}"))
    return problems


@dataclass(frozen=True)
class RefinerStructurePlan:
    """The single answer both stores must converge on."""

    #: The list to write to ``tasks.json`` **and** to reconcile
    #: ``plan_tasks`` against. Protected tasks are restored to their
    #: pre-refinement content; dropped protected tasks are re-inserted.
    effective: List[Dict[str, Any]]

    #: Present before the refinement, absent from :attr:`effective` —
    #: these are the split/replaced parents, removed from both stores.
    removed_ids: Tuple[str, ...]

    #: Absent before, present in :attr:`effective` — the new children.
    added_ids: Tuple[str, ...]

    #: Protected tasks the refiner dropped and this plan put back.
    reinstated_ids: Tuple[str, ...]

    #: Protected tasks the refiner rewrote; their original content was
    #: restored. Reported separately from :attr:`reinstated_ids` because
    #: the two mean different things to an operator ("the LLM forgot
    #: about the repair round" vs "the LLM tried to edit it").
    reverted_ids: Tuple[str, ...]

    #: **Any** task — protected or not — whose judging command the
    #: refiner tried to change. The original command was restored and the
    #: rest of the refiner's edit kept. Distinct from
    #: :attr:`reverted_ids` on purpose: that one means "the LLM tried to
    #: edit a repair task", this one means "the LLM tried to rewrite the
    #: test that grades a task". An operator needs to tell those apart —
    #: the second is the signature of a refiner that has decided the
    #: cheapest way to pass is to change the judge.
    #:
    #: Only tasks that already existed when the refinement started can
    #: appear here. A task the refiner *creates* has no first version to
    #: protect: authoring its command is exactly what the refiner is for.
    judge_rewritten_ids: Tuple[str, ...] = ()

    @property
    def is_noop(self) -> bool:
        return not (self.removed_ids or self.added_ids or self.reinstated_ids
                    or self.reverted_ids or self.judge_rewritten_ids)

    def to_dict(self) -> Dict[str, Any]:
        """Log payload. Lists, not sets, so the JSON is stable."""
        return {
            "added_ids": list(self.added_ids),
            "removed_ids": list(self.removed_ids),
            "reinstated_ids": list(self.reinstated_ids),
            "reverted_ids": list(self.reverted_ids),
            "judge_rewritten_ids": list(self.judge_rewritten_ids),
            "effective_count": len(self.effective),
        }


def plan_refiner_structure(
    current_tasks: Sequence[Dict[str, Any]],
    updated_tasks: Sequence[Dict[str, Any]],
    protected_prefix: str = DEFAULT_PROTECTED_TASK_GROUP_PREFIX,
    failed_vp_by_task_id: Any = None,
) -> RefinerStructurePlan:
    """Decide the one task list both stores end up with.

    Parameters
    ----------
    current_tasks:
        The pre-refinement list (``SubTask.model_dump()`` of everything
        the dispatcher knew about), including protected repair tasks.
    updated_tasks:
        The refiner's returned list, verbatim.
    protected_prefix:
        ``task_group`` prefix the refiner may not add to, edit or drop.
    failed_vp_by_task_id:
        ``{task_id: failed_vp_id}`` for the rows that carry one — read
        from ``plan_tasks`` by the caller, because that column is not on
        :class:`task.SubTask` and so cannot arrive via ``current_tasks``.
        When a protected task is split into ``{tid}-1``/``{tid}-2``/…,
        each child inherits its parent's VP through
        :func:`inherit_failed_vp`, so a child that fails is re-queued by
        ``verification_loop._get_pending_repair_tasks`` exactly like any
        other failed repair task. Omitted / empty → no inheritance, which
        is the pre-2026-10-13 behaviour.

    Returns
    -------
    RefinerStructurePlan
        See the attribute docs. ``effective`` preserves the refiner's
        ordering for the tasks it returned; reinstated protected tasks
        are appended, because task order is not load-bearing (the DAG
        is layered by ``depends_on``) and appending keeps the refiner's
        own ordering readable.

    Notes
    -----
    A protected task present in :attr:`RefinerStructurePlan.effective`
    keeps its **pre-refinement content** — its title, its description,
    its judging command, the files it touches — field by field. Letting
    the refiner edit those would let it rewrite a task whose id is
    bound to a verification round it never saw.

    Everything else the refiner wrote is kept: the dependency structure
    in particular. The protection is not a licence to roll the
    dependency graph back — ``depends_on_fixup`` may already have
    pointed a task at the children its parent was split into, and
    putting the parent id back is how the 2026-10-14 and 2026-10-29
    incidents happened (2026-12-10).
    """
    current_by_id: Dict[str, Dict[str, Any]] = {}
    for task in current_tasks or []:
        tid = task.get("id") if isinstance(task, dict) else None
        if tid:
            current_by_id[str(tid)] = task

    # Keep the refiner's first-seen order and drop duplicate ids: a list
    # with the same id twice would otherwise be written to both stores
    # twice and lose its runtime state on the second pass. First
    # occurrence wins, so the kept entry is the one whose position in
    # ``order`` is also the one used.
    refiner_by_id: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for task in updated_tasks or []:
        tid = task.get("id") if isinstance(task, dict) else None
        if not tid:
            continue
        tid = str(tid)
        if tid in refiner_by_id:
            continue
        order.append(tid)
        refiner_by_id[tid] = task

    # ------------------------------------------------------------------
    # The judging command is write-once, not never-written.
    #
    # 2026-10-11. Someone has to author a test_command the first time:
    # either the task generator, or the refiner when it splits a failed
    # task into children. A child is a *different task* with a smaller
    # scope, so it needs its own judge — freezing the parent's onto it
    # would grade the child against work it was never asked to do.
    #
    # What must not happen is the *second* write. A command that grades
    # a task and can be edited by the same loop that is being graded is
    # not a judge. The way that shows up: with a build tool missing from
    # the executor's PATH every failure looks like a defective command,
    # so the refiner "fixes" the command — prefixing it with a PATH that
    # names the missing binary — while the task list grows every round.
    #
    # So: a NEW task's command is the refiner's to write (it is graded
    # on its quality by the caller — see
    # ``AutonomousAgent._enforce_new_subtask_test_command``), and an
    # EXISTING task's command is frozen. ``is_protected`` below only
    # guards ``task_group.startswith("repair")``, and every task in that
    # plan had ``task_group = None``, so it fired zero times; the rule
    # below is what covers the rest.
    # ------------------------------------------------------------------

    reinstated: List[str] = []
    reverted: List[str] = []
    effective_by_id: Dict[str, Dict[str, Any]] = dict(refiner_by_id)

    for tid, original in current_by_id.items():
        if not is_protected(original, protected_prefix):
            continue
        # A task the refiner split into ``{tid}-1``/``{tid}-2``/… is
        # superseded by those children. Protection exists so the
        # refiner cannot rewrite a repair task's *content*; it must
        # not keep a split parent alive beside its own children.
        #
        # Dropping the parent here is what puts it in ``removed_ids``
        # and lets the caller delete the row. While a protected parent
        # survived, ``removed_ids`` stayed empty, the row was never
        # deleted, and ``record_task_failure`` then pinned it at
        # ``failed`` beside children that had all completed.
        # 2026-10-05: four repair parents were stranded this way.
        if any(cid.startswith(f"{tid}-") for cid in refiner_by_id):
            # 2026-10-13: the parent is about to be deleted, and the
            # ``failed_vp_id`` it carries dies with it unless the
            # children — which ARE its work, continuing — take it over.
            # Stamped on the dicts ``RefinerStructurePlan.effective`` is
            # built from, so the writer that follows hands the same
            # answer to both stores: ``plan_tasks`` picks it up through
            # ``ALLOWED_STATIC_TASK_FIELDS`` (it is an allow-listed
            # static column), and ``tasks.json`` drops it the way it
            # drops ``breakdown_count`` — ``SubTask`` declares neither,
            # and this column has never been read off disk. See
            # ``inherit_failed_vp``.
            inherit_failed_vp(tid, effective_by_id, failed_vp_by_task_id)
            effective_by_id.pop(tid, None)
            continue
        replacement = refiner_by_id.get(tid)
        if replacement is None:
            reinstated.append(tid)
        elif _content_of(replacement) != _content_of(original):
            reverted.append(tid)
        # Protected: the pre-refinement CONTENT wins — field by field,
        # not dict by dict. The dependency structure and the keys the
        # refiner added are the refiner's to keep: rolling ``depends_on``
        # back to the parent id is what turned the protection into a
        # third writer of the dependency graph (2026-10-14, 2026-10-29).
        effective_by_id[tid] = _restore_protected(original, replacement)

    # The judging command is write-once for EVERY task that already
    # exists, not just the protected ones.
    #
    # This runs after the protected loop so it cannot disturb that
    # loop's ``reverted`` verdict, which compares whole content and must
    # keep seeing the refiner's raw entry. For a non-protected task the
    # refiner is free to refine everything that describes the work — its
    # title, its description, its dependencies, which files it touches —
    # but not the command that decides whether the work is done. Only
    # the judge fields are restored; everything else the refiner wrote
    # stands, so a legitimate refinement is not thrown away.
    judge_rewritten: List[str] = []
    for tid, original in current_by_id.items():
        if is_protected(original, protected_prefix):
            continue  # handled above: the original content already won
        replacement = effective_by_id.get(tid)
        if not isinstance(replacement, dict):
            continue
        if _judge_commands(replacement) == _judge_commands(original):
            continue
        patched = dict(replacement)
        for field in _JUDGE_FIELDS:
            if field in original:
                patched[field] = original[field]
            else:
                patched.pop(field, None)
        effective_by_id[tid] = patched
        judge_rewritten.append(tid)

    effective: List[Dict[str, Any]] = [
        effective_by_id[tid] for tid in order if tid in effective_by_id
    ]
    for tid in reinstated:
        effective.append(effective_by_id[tid])

    effective_ids = {str(t["id"]) for t in effective}
    return RefinerStructurePlan(
        effective=effective,
        removed_ids=tuple(sorted(set(current_by_id) - effective_ids)),
        added_ids=tuple(sorted(effective_ids - set(current_by_id))),
        reinstated_ids=tuple(sorted(reinstated)),
        reverted_ids=tuple(sorted(reverted)),
        judge_rewritten_ids=tuple(
            sorted(i for i in judge_rewritten if i in effective_ids)
        ),
    )
