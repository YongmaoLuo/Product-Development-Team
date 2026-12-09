"""Fast lane HTTP route: import external upstream material as a new plan.

``POST /api/plan/import`` is the short way in. The caller already did the
research and already has *something* — a requirement, notes, a rough task
list — in whatever shape their own system produced it. This writes that
material into the plan directory untouched, asks the same high-tier model
``POST /api/tasks/{plan_id}/generate`` uses to turn it into a
``SubTask`` list, audits the answer, and then **stops**. There is no
``/start`` call here: the plan lands in ``queued``, the one waiting
phase (``plan_state.VALID_PHASES``) — the phase the scheduler collects
from, and the phase a plan whose ``tasks.json`` exists infers for
itself.

Why generation rather than normalisation
----------------------------------------
The earlier version of this route mapped the caller's fields onto
``SubTask`` fields itself — ``name`` → ``title``, ``files`` →
``files_to_modify``, and so on. That made this file a second, private
schema that no caller had agreed to: a field the mapping did not know was
dropped without a word, and the imported task list was a *finished
document* that happened to be shaped like the executor's. The imported
list is the same kind of thing PRD and architecture design are — an
upstream input whose format the caller owns — so it gets the same
treatment they do: a path the model reads, and a model that produces
something that already obeys PDT's constraints. What is left in
``fast_lane.py`` is the audit, not the parser.

Why the file exists rather than another handler in ``routes/plans.py``
------------------------------------------------------------------------
``routes/plans.py`` reads plans; every route it owns is a ``GET``. The
one route here that WRITES a plan would have made that module's stated
scope ("plan inventory: listing, status, summary, usage, task rows") a
lie, and the module docstring is the only thing telling the next reader
which file owns which phase.

Everything it touches is an existing, already-owned mechanism:

* ``framework.ids.derive_plan_id`` - the repository's one plan-id rule
  (``<YYYYMMDD>-<slug>``). Not re-derived here.
* ``TasksGenerator`` in import mode - the same model, gates and self-review
  as every generated plan.
* ``TaskManager.save_tasks`` - the writer every other task-producing path
  uses, including its cycle guard.
* ``_server._seed_plan_routing_phase`` + ``_server.PlanState`` - the
  plan-state store. Fast lane writes one phase, and it is the same
  ``queued`` the rest of the product parks a finished task list in.

The request model lives here rather than in ``server.py`` because it is
this feature's contract alone; ``server`` keeps the models the pre-existing
routes share, and adding a fourth import site for one route's body would
have made the diff reach a file the fast-lane change does not need to
touch.
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import json

from pydantic import BaseModel

from fast_lane import (
    find_duplicate_import,
    import_payload_summary,
    read_import_session,
    store_import_payload,
    store_import_session,
    validate_tasks,
)
from coding_tool import JsonSession
from framework.ids import derive_plan_id
from framework.task_graph import DanglingTaskDependency
from hooks.config import write_for_plan
from plan_mode import MODE_PRODUCTION
from plan_scheduler.engine import SCHEDULER_INTENT_FILE
from task import SubTask
from task_manager import CycleInTaskGraph, TaskManager
from tasks_generator import TasksGenerationError, TasksGenerator

# Late binding into the application module: ``server`` owns the shared
# helpers and module globals, and the suite monkeypatches them as
# ``server.<name>``. See ``routes/phases.py`` for the rule.
import server as _server


router = APIRouter()


class ImportPlanRequest(BaseModel):
    """Body of ``POST /api/plan/import``.

    ``project_dir`` is required and ``content`` is declared as ``Any`` on
    purpose. The imported material is an upstream input the caller owns, so
    nothing about its shape is this route's business: a string, a bare
    array, an object with keys nobody here has heard of — all three are
    accepted and all three are stored verbatim. The three aliases are the
    same slot under different names, because which one a caller reaches for
    is a habit, not a requirement; exactly one of them must be present.
    """

    project_dir: Optional[str] = None
    title: Optional[str] = None
    #: ``content`` is the documented spelling. ``tasks`` / ``raw`` /
    #: ``requirement`` are accepted aliases for the same slot — the last
    #: because it is what the field was called before the lane stopped
    #: parsing a task list, and keeping it costs one line.
    content: Any = None
    tasks: Any = None
    raw: Any = None
    requirement: Any = None
    #: Where a human-in-the-loop question about this plan is delivered, and
    #: the session the plan was created in.  ``hook_destination`` is the
    #: cc-connect project the question is delivered to and
    #: ``hook_session_id`` is the cc-connect session key inside it — the
    #: two values the delivery command is given, and the whole of what
    #: this body decides about the delivery.  Both are optional, and a
    #: caller that sends neither is a caller with no session to ask —
    #: which is the normal case for a ``curl``.  See
    #: :func:`bind_hook_for_plan`.
    hook_destination: Optional[str] = None
    hook_session_id: Optional[str] = None
    #: How urgent this plan is, as the caller sees it **right now**: the
    #: smaller the number, the earlier the plan runs.  It is the
    #: caller's own expression of intent, offered once, with this
    #: request — so it is written into the queue row when the plan
    #: joins the scheduler's line and is fixed there.  It is not read
    #: from the configuration and not read from the environment: a
    #: priority that came from a setting would put the same plan in a
    #: different place on another machine and after a restart, and the
    #: queue would no longer be the caller's queue.  A request that
    #: says nothing gets ``0``.
    priority: int = 0
    #: The mode this plan runs in: ``production`` (it runs for real) or
    #: ``test`` (the pipeline is exercised and nothing real is touched).
    #: The caller declares it **once**, here, and the plan keeps it: the
    #: cost gate, the executor and the verification sub-agent are three
    #: processes that have to agree on the mode, and they read it from
    #: the plan's flags rather than from a request.  A request that says
    #: nothing gets ``production`` -- the mode that is safe to assume,
    #: because falling back to ``test`` would silently turn real work
    #: into a rehearsal.  A value that is not a mode at all is resolved
    #: by ``plan_mode.resolve_mode``: it falls back to ``production`` and
    #: says so in the log, so the caller is told what the plan actually
    #: is instead of finding out later that its mode was ignored.
    mode: str = MODE_PRODUCTION
    #: 明确要求「即使内容与项目都相同也再导入一份」时才置 True。
    #: 默认 False：重复导入被 409 拒绝，避免同一需求跑两遍。
    allow_duplicate: bool = False


class RevisePlanRequest(BaseModel):
    """Body of ``POST /api/plan/{plan_id}/revise``.

    ``feedback`` is the caller's note about the task list as a whole —
    the reason this door exists. It is required and must not be empty:
    a revision with nothing to say is not a revision, and treating it as
    one would ask the model to redo the list for no reason and charge
    the caller for the answer.

    ``content`` optionally replaces the imported material, so a caller
    who also has new upstream material hands it over in the same round
    trip. It is stored verbatim, exactly as the import stores its own.
    """

    feedback: Optional[str] = None
    content: Any = None


#: Order in which the aliases are consulted. First one that is not ``None``
#: wins, so a caller sending both ``content`` and ``raw`` gets ``content``.
_CONTENT_ALIASES = ("content", "tasks", "raw", "requirement")


def _payload_of(req: ImportPlanRequest) -> Tuple[Any, str]:
    """``(payload, field_name)`` for the alias the caller actually used.

    ``None`` is the "not supplied" answer, which is why the aliases are
    read positionally rather than through a default: a caller who
    explicitly sends ``content: null`` has said nothing to import, and a
    caller who sends a list has said something.
    """
    for name in _CONTENT_ALIASES:
        value = getattr(req, name, None)
        if value is not None:
            return value, name
    return None, ""


def _seed_text(title: Optional[str], payload: Any) -> str:
    """The free text the plan id is derived from.

    ``title`` wins because that is the short label the caller typed.
    Without one, the payload's own string form is used: it is the one
    rendering every shape has, so a caller who sent a bare array still
    gets a readable id. Neither is required — a caller who sent something
    with no printable content at all still gets a valid, unique plan id
    from the last-resort slug.
    """
    return (title or "").strip() or import_payload_summary(payload)


def _allocate_plan_id(seed: str) -> Tuple[str, Optional[str]]:
    """A free ``<YYYYMMDD>-<slug>`` id, and a warning when it had to move.

    Re-importing the same title on the same day derives the same id, and
    the existing directory holds a plan somebody may already have
    started. Appending ``-2`` keeps the derivation rule (still a valid
    leaf for ``framework.ids.validate_plan_id``) and refuses to overwrite
    anything; the caller is told which directory it actually got.
    """
    base = derive_plan_id(seed, max_len=20)
    plan_id = base
    suffix = 2
    while _server._plan_dir(plan_id).exists():
        plan_id = f"{base}-{suffix}"
        suffix += 1
    warning = None
    if plan_id != base:
        warning = (
            f"a plan directory named {base} already exists; "
            f"this import was written to {plan_id}"
        )
    return plan_id, warning


def _persist_tasks(plan_dir: Path, requirement: str, tasks_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Write ``plans/<id>/tasks.json`` through the existing writer.

    ``TaskManager``'s first argument is the plan directory, not the
    checkout the tasks modify - the tasks carry that in their own
    ``project_dir`` field. Using the class rather than a hand-rolled
    ``json.dump`` is what keeps the envelope (``requirement`` /
    ``stop_reason`` / ``reason_detail`` / ``tasks``), the atomic replace
    and the pre-write cycle guard identical to the generated path.

    The response payload is read back off disk rather than rebuilt from
    the in-memory models, because ``save_tasks`` strips the runtime
    fields on its way out; rebuilding that strip list here would be a
    second copy of a rule that already lives in the writer.
    """
    manager = TaskManager(plan_dir)
    manager.requirement = requirement
    manager.tasks = [SubTask(**item) for item in tasks_data.get("tasks", [])]
    manager.save_tasks()
    saved = json.loads((plan_dir / "tasks.json").read_text(encoding="utf-8"))
    return list(saved.get("tasks", []))


def _mark_queued(
    plan_id: str, plan_dir: Path, mode: str = MODE_PRODUCTION
) -> str:
    """Put the new plan in ``queued`` **with its mode**, through the
    existing state store.

    2026-10-25 (R10): the phase this lane writes is ``queued`` — the
    one waiting phase, and the phase the scheduler collects from. The
    lane used to write ``ready``, which is now only the *historical
    alias* of ``queued``: a brand-new import is not legacy data, so the
    write path must not speak the old word (every write of it would log
    a deprecation and every reader of it would have to normalise it
    back).

    ``_seed_plan_routing_phase`` is the idempotent ``INSERT OR IGNORE``
    the interview path uses; ``transition_to`` then resolves the phase
    through the same legality check every other transition goes through
    and is a no-op when the seed already landed. If SQLite is
    unavailable both fall back to the on-disk inference, which reads
    ``tasks.json``'s existence as ``queued`` - the same answer.

    The **mode** is written here too, and *after* the transition: the
    transition is what makes the plan a plan, and the mode is a property
    of a plan that exists.  It is written once, in the plan's flags,
    because that is where every other reader of the mode looks — the
    cost gate, the executor and the verification sub-agent are three
    processes, and none of them sees this request.

    Returns the mode the plan actually carries, not the one that was
    asked for: ``set_mode`` resolves the value (an unknown mode falls
    back to ``production`` and says so in the log), so the caller
    answers with the mode that was stored.
    """
    _server._seed_plan_routing_phase(plan_id, phase="queued")
    try:
        # 2026-11-11: constructing a ``PlanState`` writes nothing, so the
        # "fall back to the on-disk inference" promised above needs to be
        # stated.  A seed that failed (SQLite unavailable → warning, no
        # row) leaves nothing for ``transition_to`` to move, and
        # ``transition_to`` is a no-op when the inferred phase already
        # equals the target — so without this call the plan would stay
        # unregistered on disk while the caller was told it imported.
        _ps = _server.PlanState(plan_dir)
        _ps.ensure_row()
        _ps.transition_to("queued")
        resolved_mode = _ps.set_mode(mode)
    except ValueError as exc:  # noqa: BLE001 - surfaced, never swallowed
        raise HTTPException(
            500,
            {
                "error": "Plan imported but its state could not be set to queued",
                "detail": str(exc),
                "plan_id": plan_id,
            },
        )
    return resolved_mode


#: The phase a plan whose import failed is registered in.
#:
#: 2026-11-04: the import lane's own dead end.  The plan exists (its
#: directory holds the material that was imported and the failure that
#: stopped it) and it is not runnable (the audit, or one of the
#: executor gates, refused the list).  Naming that state is what makes
#: the plan findable: a reader that goes through ``plan_routing`` can
#: answer "it is there, and it failed" instead of "no such plan".
#:
#: It is not ``queued`` — the scheduler collects only ``queued``, so a
#: failed import is never pulled into the line — and it is not terminal:
#: a failed import is exactly the plan an operator needs to see.
IMPORT_FAILED_PHASE = "import_failed"


def _register_import_failed(plan_id: str, reason: str) -> None:
    """Register the plan whose import failed, so it is not an orphan.

    The plan's directory is **kept**: it holds the material that was
    imported and the failure that stopped it, and it is what an operator
    reads to find out what happened.  Deleting it would throw away the
    evidence; leaving it unregistered is what made the plan unreadable.
    A directory with no row behind it is an orphan — every reader that
    goes through the tables answers "no such plan" about it, and
    ``resume`` cannot pick it up.

    Two writes, and only two:

    * ``plan_routing.current_phase = 'import_failed'`` — written through
      ``_seed_plan_routing_phase``, which is an ``INSERT OR IGNORE`` that
      swallows its own failures.  So the phase is read **back** to find
      out whether it actually landed: a row that did not land (SQLite
      unavailable, or a row that belonged to an older plan with the same
      id and carries another phase) is an error in the log — not a
      different answer to the caller.  The import failed either way, and
      the caller still gets its 422/504.
    * ``plan_execution.stop_reason`` — the original error text, exactly
      as it was written.  The HTTP response is the first copy of the
      reason and the caller throws it away; this is the copy that stays
      with the plan.

    Nothing here writes a queue row: a failed import is not a waiting
    plan, and ``import_failed`` is not the phase the scheduler collects.

    Args:
        plan_id: the plan whose import failed.
        reason: the error text, unprocessed — the caller gets the same
            words in the response body.
    """
    _server._seed_plan_routing_phase(plan_id, phase=IMPORT_FAILED_PHASE)

    try:
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.execution_repository import (
            ExecutionRepository,
        )
        from state_machine.repositories.routing_repository import (
            RoutingRepository,
        )

        conn = open_db(_server._state_db_path())
        try:
            migrate(conn)

            # Read the phase back: calling the seed is not the same as
            # the row carrying the phase.
            row = RoutingRepository(conn).find(plan_id) or {}
            phase = str(row.get("current_phase") or "")
            if phase != IMPORT_FAILED_PHASE:
                _server.logger.error(
                    "import_failed_phase_not_registered: plan %s was "
                    "seeded at %r but plan_routing reads %r",
                    plan_id, IMPORT_FAILED_PHASE, phase or None,
                )

            # The reason, on the plan itself.
            ExecutionRepository(conn).update_fields(
                plan_id,
                create_if_missing=True,
                stop_reason=reason,
            )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - logged, never swallowed
        # The registration is a side effect of a failure that already
        # happened: the caller is told the import failed either way, and
        # a plan that could not be registered is still not runnable.
        _server.logger.error(
            "import_failed_registration_failed: plan %s could not be "
            "registered as %s (%s: %s)",
            plan_id, IMPORT_FAILED_PHASE, type(exc).__name__, exc,
        )


def _record_scheduler_intent(plan_dir: Path, priority: int) -> int:
    """Record the priority the caller asked for, in the plan's own files.

    The number is the **caller's**, and it is written once, here, in the
    plan's own directory.  It is the plan's artifact rather than the
    scheduler's, because the queue row — which is the scheduler's own
    fact, and which only the scheduler's worker may write — is the
    scheduler's *copy* of it.  The copy has to have something to copy
    from, and it has to be able to copy it long after the import: a
    plan imported while the scheduler was switched off still has to
    join the line with the priority the caller asked for.

    The number is *fixed* at the moment the plan is asked for.  A plan
    that is already in the line keeps the number it was given: the
    caller's intent was expressed once, and a repeated import of the
    same plan is not a new intent — it is the same plan.  Changing the
    order of a waiting plan is the operator's business, and the
    operator's business is the promotion.

    Nothing here reads a configuration file and nothing here reads the
    environment.  The number came from the request; that is the whole
    of its provenance.

    Args:
        plan_dir: the plan's own directory.
        priority: the number the caller sent with the request.

    Returns:
        The priority the plan is fixed at — the one that was already
        written, or the one that was just written.

    Raises:
        OSError: when the artifact cannot be written.  The caller is
            told, because a caller that asked for a priority deserves
            to know it did not get one.
    """
    path = plan_dir / SCHEDULER_INTENT_FILE
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        existing = None
    if isinstance(existing, dict):
        recorded = existing.get("priority")
        if isinstance(recorded, int) and not isinstance(recorded, bool):
            # Already fixed: a repeated import is not a new intent.
            return int(recorded)

    path.write_text(
        json.dumps({"priority": int(priority)}, ensure_ascii=False),
        encoding="utf-8",
    )
    return int(priority)


def _hitl_default_target() -> Tuple[str, str]:
    """The deployment's default human-in-the-loop target.

    Read from the ``hitl`` section of ``backend/config.yaml`` — the file
    the operator edits — through ``backend.config.load_config()``, the
    one loader that file has.  The answer is a ``(destination,
    session_id)`` pair: the cc-connect project the question goes to, and
    the cc-connect session key inside it.

    **Why a deployment-level default exists.**  Without one, the target
    of a HITL question is decided by whoever happened to create the
    plan, so the questions scatter across every session that ever
    created one and nobody can answer all of them in one place.  The
    default is one private chat that the operator can point anywhere,
    and it is a *file* setting rather than a constant so that moving the
    deployment means editing a file.

    **Every degradation lands on "ask nobody".**  A section that is
    missing, a section that is not a mapping, a key that is absent, a
    value that is not a string, and a configuration file that cannot be
    read at all all produce the same answer: no default, and therefore
    an empty hook list.  None of them raise — a plan whose target
    cannot be decided is still a plan, and a plan with no hooks is a
    state a plan already knows how to be in.
    """
    try:
        from config import load_config
    except ImportError:  # pragma: no cover - the two spellings are one file
        from backend.config import load_config  # type: ignore

    try:
        config = load_config()
    except Exception as exc:  # noqa: BLE001 - the plan must still be created
        _server.logger.warning(
            "hitl_default_unreadable: the default HITL target could not be "
            "read (%s: %s); the plan asks nobody",
            type(exc).__name__,
            exc,
        )
        return ("", "")

    section = config.get("hitl")
    if not isinstance(section, dict):
        return ("", "")
    return (
        _config_text(section.get("default_destination")),
        _config_text(section.get("default_session_id")),
    )


def _config_text(value: Any) -> str:
    """A configuration value as text; anything unusable is empty.

    Only a string is a target.  A number, a mapping or a list in the
    configuration file is a mistake, and a mistake that silently became
    a destination would deliver the question somewhere nobody is
    listening.
    """
    if isinstance(value, str):
        return value.strip()
    return ""


def bind_hook_for_plan(
    plan_dir: Path,
    destination: Optional[str] = None,
    session_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Record who a human-in-the-loop question about this plan goes to.

    *Who* is asked is a property of the plan, not of the backend: a plan
    created from a Claude Code session asks the group that session lives
    in, and a plan created by a bare ``curl`` has no session and
    therefore nobody to ask.  So the origin is stored next to the plan,
    in ``<plan_dir>/hitl_config.json``.

    The reader and the writer of that file both live in
    ``hooks.config`` and nowhere else; this function is only the caller
    that hands the origin over, and it is shared by both plan-creation
    doors — this lane and the interview in ``routes/phases.py``.

    **How** the question is delivered is decided by the same writer, and
    it is a command rather than a description of a transport.  The hook
    this origin implies is a ``cmd`` hook: the command runs
    ``backend.hooks.session_send`` with the plan's destination and its
    session as its arguments, and that module is what turns a
    cc-connect project and a cc-connect session key into a delivered
    message.  So ``destination`` is the cc-connect project the question
    goes to and ``session_id`` is the cc-connect session key inside it —
    the two values the command is given, and nothing else about the
    delivery is decided here.

    **What happens when the caller names no target.**  A creation
    request that names neither a destination nor a session gets the
    deployment's default target from ``backend/config.yaml`` — the
    ``hitl`` section, read through :func:`_hitl_default_target`.  That
    default exists so that a plan created outside any session still has
    one place to ask, instead of scattering the questions across
    whichever sessions happened to create plans.

    A caller that names a target of its own keeps it, **exactly as
    given**: the value is not completed, not overridden and not
    interpreted.  That includes a half-named target — a destination with
    no session, or a session with no destination — which stays exactly
    as incomplete as it was given, and a plan whose target is
    incomplete has nobody to ask.  The default fills in a request that
    names nothing; it never edits a request that named something.

    The default is a **creation-time** default, not a read-time
    inheritance: it is consulted here, once, while the plan's own file
    is being written, and the plan reads its own file and nothing else
    afterwards.  So changing the configuration changes where *new* plans
    ask and leaves every existing plan asking where it was told to.

    A plan whose target is still nobody gets an **empty** hook list, not
    an error: that is the documented degradation, and it is written down
    rather than left implicit, so a later reader can tell "nobody was
    asked" from "nobody ever wrote this down".

    The write is **not** allowed to fail the creation.  A plan whose
    hook configuration cannot be persisted is still a plan, and a plan
    with no hooks is a state a plan already knows how to be in — its
    decisions are simply unroutable, which notifies nobody and blocks
    nothing.  A failed plan creation, on the other hand, is a plan that
    does not exist.  The failure is therefore logged loudly and the
    creation continues.
    """
    destination = (destination or "").strip()
    session_id = (session_id or "").strip()
    if not destination and not session_id:
        # The caller named no target of its own, so the deployment's
        # default answers.  A caller that named *something* keeps its
        # own answer, verbatim — the default is a fallback, not an
        # editor.
        destination, session_id = _hitl_default_target()
    origin = {
        # An empty source is how ``hooks.config`` spells "this plan did
        # not come from a session"; a hook needs a session to have come
        # from as well as a place to be delivered to.
        "source": "plan_creation" if session_id else "",
        "session_id": session_id,
        "destination": destination,
    }
    try:
        return write_for_plan(plan_dir, origin)
    except Exception as exc:  # noqa: BLE001 - logged, never swallowed silently
        _server.logger.error(
            "hitl_hook_binding_failed: cannot bind the hook of plan %s (%s); "
            "the plan keeps no hook configuration",
            plan_dir,
            type(exc).__name__,
        )
        return {}


# ---------------------------------------------------------------------------
# The checkout every task works in
# ---------------------------------------------------------------------------


def _stamp_project_dir(tasks_data: Dict[str, Any], project_dir: str) -> List[Any]:
    """Put the plan's checkout on every task that has none.

    The start path refuses a start that carries no directory
    (``POST /api/execution/{id}/start``: "project_dir is required"), so a
    task without one is a plan that can never be admitted: the scheduler
    retries that admission every tick, and the plan sits at the head of
    the line looking like it is waiting for a slot.

    The lane cannot leave that to the model.  The workspace gate
    (``validate_workspace``) clears the directory of every task that
    points into the repository hosting this server — the framework
    refuses to let a task work in the checkout that runs it — and the
    task is then left with none, even though the request named the
    checkout that task was supposed to work in.  The request's directory
    is therefore put back on every task that has none.

    A task that names a directory of its own keeps it: the model's own
    path is a fact, and the audit has already checked it against the
    request's.

    Args:
        tasks_data: the task list.  Mutated in place.
        project_dir: the checkout the request named.  Empty means there
            is nothing to put on the tasks.

    Returns:
        The ids of the tasks that still carry no directory.
    """
    target = (project_dir or "").strip()
    tasks = tasks_data.get("tasks")
    if not isinstance(tasks, list):
        return []

    for task in tasks:
        if not isinstance(task, dict):
            continue
        own = str(task.get("project_dir") or "").strip()
        if not own and target:
            task["project_dir"] = target

    if target and not str(tasks_data.get("project_dir") or "").strip():
        tasks_data["project_dir"] = target

    missing = [
        task.get("id")
        for task in tasks
        if isinstance(task, dict)
        and not str(task.get("project_dir") or "").strip()
    ]

    # The hardening gate ran before this step and saw the gap.  It is
    # resolved now, so the warning it left behind must not reach the
    # caller: that entry says a directory could not be resolved, and
    # that is no longer true of these tasks.
    harden = tasks_data.get("harden_warnings")
    if isinstance(harden, dict) and "tasks_without_project_dir" in harden:
        harden["tasks_without_project_dir"] = missing

    return missing


@router.post("/api/plan/import")
def import_plan(req: ImportPlanRequest, request: Request):
    """Import external upstream material as a new plan, parked in ``queued``.

    Skips interview / PRD / architecture / test-design generation — the
    caller's material stands in for all four. It does not skip validation:
    the generated list is audited, and one that would break at dispatch
    time is refused with one sentence per problem, without the plan ever
    reaching ``queued``.
    """
    project_dir = (req.project_dir or "").strip()
    if not project_dir:
        raise HTTPException(
            400,
            {
                "error": "Invalid import request",
                "problems": [
                    "project_dir is required: give the absolute path of the "
                    "checkout these tasks will modify"
                ],
            },
        )

    payload, payload_field = _payload_of(req)
    if payload is None:
        raise HTTPException(
            400,
            {
                "error": "Invalid import request",
                "problems": [
                    "content is required: send the upstream material under "
                    "'content' (aliases: tasks / raw / requirement); any JSON "
                    "value is accepted"
                ],
            },
        )

    # The same material for the same checkout, imported twice, is one
    # requirement run twice -- and the second run costs a full model's
    # worth of tokens to arrive at the same plan.  So the second import
    # is refused *before* anything is created: no plan directory, no
    # file, no model call.  The caller who really means two plans says so
    # with ``allow_duplicate``.
    if not req.allow_duplicate:
        duplicate = find_duplicate_import(_server.PLANS_DIR, project_dir, payload)
        if duplicate:
            raise HTTPException(
                409,
                {
                    "error": "duplicate_import",
                    "detail": (
                        f"this exact material was already imported for {project_dir} "
                        f"as plan {duplicate}; importing it again would run the same "
                        "work twice. Reset/revise that plan instead, or pass "
                        "allow_duplicate=true if a second plan is really intended."
                    ),
                    "existing_plan_id": duplicate,
                    "allow_duplicate": False,
                },
            )

    seed = _seed_text(req.title, payload)
    if not seed:
        seed = "fast-lane-import"
    plan_id, id_warning = _allocate_plan_id(seed)
    plan_dir = _server._plan_dir(plan_id)
    plan_dir.mkdir(parents=True, exist_ok=True)

    # Stored before the model is asked anything: import.json is what the
    # prompt names, and the model reads it from disk like every other
    # upstream doc in this repository (see the v15 path-only contract).
    store_import_payload(plan_dir, payload)

    warnings: List[str] = [id_warning] if id_warning else []

    # The rule for naming a tool's working root lives in ``routes.phases``
    # (the module that builds the phase tools); it is imported here rather
    # than at module level because ``routes.phases`` reads the server's
    # request models at import time, and the server imports this module.
    from routes.phases import _coding_tool_cwd

    coding_tool = _server.create_coding_tool(
        cwd=_coding_tool_cwd(plan_id, plan_dir, project_dir), scene="tasks_generation"
    )
    # ``self_review_enabled`` is DP1's default (``True``) rather than a
    # read from the state store, and that is not a shortcut: ``_allocate_plan_id``
    # hands back a directory that did not exist a line ago, so there is
    # no prior state to read. Constructing a ``PlanState`` to ask would
    # *create* the routing row this route is supposed to seed at ``queued``
    # later, at whatever phase an empty directory infers (``interview``),
    # and ``_seed_plan_routing_phase`` is INSERT OR IGNORE — so the read
    # would make the write a no-op and strand the plan in ``interview``.
    generator = TasksGenerator(
        coding_tool, plan_dir,
        self_review_enabled=True,
        import_mode=True,
        import_project_dir=project_dir,
    )
    # The conversation this import runs in. Created here rather than
    # inside the generator because the lane has to remember it: a later
    # revision of this plan is a follow-up question in the same
    # conversation, not a fresh interview of the same material.
    session = JsonSession()
    try:
        tasks_data = generator.generate(session=session)
    except TimeoutError as exc:
        _server.logger.warning("Fast lane import timed out: %s", exc)
        # The directory exists and the import failed: register it, so
        # the plan is findable instead of an orphan.
        _register_import_failed(plan_id, str(exc))
        raise HTTPException(
            504,
            {
                "error": "Fast lane import timed out",
                "detail": str(exc),
                "plan_id": plan_id,
                "retry_after": 60,
            },
        )
    except TasksGenerationError as exc:
        # Same mapping as POST /api/tasks/{plan_id}/generate: the LLM
        # mis-fired (0 tasks) or a post-generation gate rejected the list.
        # The generator already wrote the payload to tasks.json; surface it
        # so the caller can decide whether to retry.
        _server.logger.warning(
            "Fast lane import generation failed for plan %s: %s", plan_id, exc
        )
        # The generator refused the list: register the plan as failed
        # rather than leaving a directory with no row behind it.
        _register_import_failed(plan_id, str(exc))
        raise HTTPException(
            422,
            {
                "error": "Tasks generation failed",
                "detail": str(exc),
                "error_payload": exc.error_payload,
                "plan_id": plan_id,
                "source_field": payload_field,
                "retry_hint": (
                    "Re-run POST /api/plan/import with the same material; "
                    "the LLM call will be retried against the same "
                    "import.json."
                ),
            },
        )

    problems = validate_tasks(tasks_data, project_dir)
    if problems:
        # The audit refused the list.  The problems are the reason, and
        # they are recorded verbatim on the plan.
        _register_import_failed(plan_id, "; ".join(problems))
        raise HTTPException(
            422,
            {
                "error": "Generated task list is not a runnable plan",
                "problems": problems,
                "plan_id": plan_id,
            },
        )

    # The two gates the generated path runs before it will let a plan be
    # started. Reused rather than reimplemented: they answer "can the
    # executor run this" against each task's own project_dir, which is a
    # rule this route has no copy of and must not grow one.
    try:
        tasks_data = generator.validate_workspace(
            tasks_data, search_dirs=None,
            formal_repo_dir=_server._PROJECT_ROOT,
        )
        tasks_data = generator.harden_for_execution(tasks_data)
    except TasksGenerationError as exc:
        _server.logger.warning(
            "Fast lane import hardening failed for plan %s: %s", plan_id, exc
        )
        # The executor's own gates refused the list: same registration
        # as the audit's refusal, one step later.
        _register_import_failed(plan_id, str(exc))
        raise HTTPException(
            422,
            {
                "error": "Generated tasks are not runnable",
                "detail": str(exc),
                "error_payload": exc.error_payload,
                "plan_id": plan_id,
            },
        )

    # The checkout every task works in.  The start path refuses a start
    # without one, so a task that carries none is a plan that can never
    # be admitted — and the workspace gate above is what cleared it: a
    # task pointing into the repository hosting this server loses its
    # directory there.  The request named the checkout; it goes back on
    # every task that has none.
    missing = _stamp_project_dir(tasks_data, project_dir)
    if missing:
        problems = [
            f"task {task_id!r} carries no project_dir, and the request's "
            "project_dir could not be put on it"
            for task_id in missing
        ]
        _register_import_failed(plan_id, "; ".join(problems))
        raise HTTPException(
            422,
            {
                "error": "Generated tasks are not runnable",
                "problems": problems,
                "plan_id": plan_id,
            },
        )

    warnings.extend(_harden_warnings(tasks_data))

    written = _persist_tasks(plan_dir, seed, tasks_data)
    # The plan's place in the scheduler's line, and the priority the
    # caller asked for when it asked for the plan.  The number is the
    # caller's, so it is written into the plan's own artifact — and the
    # **worker** writes the queue row, because the queue is the
    # scheduler's own fact and it has one writer.  The route only hands
    # the job over.
    #
    # The artifact is written **before** the plan's phase is published:
    # the scheduler collects the plans waiting in the queued phase, and
    # a tick that read the phase in the window between the two would
    # admit the plan at the default priority — the caller's number would
    # still be missing when the worker copies it.  The ordering is the
    # contract: the intent exists before the plan is collectable.
    #
    # An artifact that could not be written does not undo the import:
    # the plan is on disk, its task list is written, and the phase write
    # happens afterwards — it is parked in the phase the scheduler
    # collects from.  The scheduler reconciles a waiting plan that has no
    # queue row at its next tick, so the plan still runs - at the
    # default priority, because the number the caller gave is gone.  The
    # failure is logged loudly and the caller is told, because a caller
    # that asked for a priority deserves to know it did not get one.
    try:
        priority = _record_scheduler_intent(plan_dir, req.priority)
    except Exception as exc:  # noqa: BLE001 - logged, never swallowed
        _server.logger.error(
            "scheduler_intent_write_failed: the priority of plan %s could "
            "not be recorded (%s: %s); the scheduler will pick it up at "
            "the default priority",
            plan_id,
            type(exc).__name__,
            exc,
        )
        warnings.append(
            "the plan's priority could not be recorded "
            f"({type(exc).__name__}); it will be scheduled at the default "
            "priority"
        )
        priority = int(req.priority)

    # The plan's mode is written with its phase and kept there: the
    # caller declares it once, here, and every reader downstream reads it
    # from the plan's flags.  The value that comes back is the one the
    # plan actually carries (an unknown mode was resolved to
    # ``production`` and logged), so the response never disagrees with
    # the plan.
    mode = _mark_queued(plan_id, plan_dir, req.mode)

    # The hand-over.  A scheduler that is not running has no worker to
    # take the job, and that is not a failure: the plan's own artifact
    # carries the priority, and the worker reads it from there when it
    # builds the queue row.
    engine = getattr(request.app.state, "scheduler_engine", None)
    if engine is not None:
        try:
            engine.submit_enqueue(plan_id, priority, timeout=0.0)
        except Exception as exc:  # noqa: BLE001 - logged, never swallowed
            _server.logger.error(
                "scheduler_enqueue_failed: plan %s could not be handed to "
                "the scheduler (%s: %s); the scheduler will pick it up at "
                "the priority the caller asked for",
                plan_id,
                type(exc).__name__,
                exc,
            )
            warnings.append(
                "the plan could not be handed to the scheduler "
                f"({type(exc).__name__}); it will be scheduled at the "
                "priority you asked for"
            )
    # The plan's hook binding: the session it was created in, and where a
    # human-in-the-loop question about it goes.  Recorded once the plan
    # exists — a plan that never reached ``queued`` is not a plan, and
    # has nobody to ask.
    bind_hook_for_plan(plan_dir, req.hook_destination, req.hook_session_id)
    # Remember the conversation the import ran in, so a later revision
    # of this plan resumes it instead of starting over. Written last:
    # a plan that never reached ``queued`` has nothing to revise.
    store_import_session(plan_dir, session.session_id)

    return {
        "plan_id": plan_id,
        "source_field": payload_field,
        "tasks": written,
        "warnings": warnings,
        "mode": mode,
    }


# ---------------------------------------------------------------------------
# The lane's second door: revise an imported plan's whole task list
# ---------------------------------------------------------------------------


def _read_tasks_file(tasks_file: Path) -> Dict[str, Any]:
    """The plan's stored task list, as the revision's starting point.

    Read defensively: a file that is not a JSON object has no list to
    revise, and the caller is told the same thing a plan without a
    ``tasks.json`` is told — there is nothing here to revise.
    """
    try:
        data = json.loads(tasks_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HTTPException(
            409,
            {
                "error": "this plan has no tasks to revise",
                "detail": str(exc),
            },
        )
    if not isinstance(data, dict):
        raise HTTPException(
            409,
            {"error": "this plan has no tasks to revise"},
        )
    return data


def _plan_project_dir(tasks_data: Dict[str, Any]) -> str:
    """The checkout this plan's tasks target, read off the stored list.

    The revise request carries no ``project_dir``: the plan already has
    one, and a revision that retargeted the plan at a different checkout
    would be a change nobody asked for. The audit below then checks the
    revised list against exactly this directory, so a task that points
    somewhere else is reported rather than quietly accepted.
    """
    tasks = tasks_data.get("tasks")
    if not isinstance(tasks, list):
        return ""
    for task in tasks:
        if isinstance(task, dict):
            own = str(task.get("project_dir") or "").strip()
            if own:
                return own
    return ""


def _persist_revised_tasks(
    plan_dir: Path,
    tasks_data: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Write the revised list back through the writer the import used.

    ``TaskManager`` is built on the plan directory, so it loads the
    envelope the plan already has — ``requirement`` / ``stop_reason`` /
    ``reason_detail`` — and only the task list is replaced. The caller
    gave feedback about the tasks, not about the plan's identity, so
    the requirement stays what the import wrote.

    The response payload is read back off disk rather than rebuilt from
    the in-memory models, for the same reason the import route reads it
    back: ``save_tasks`` strips the runtime fields on its way out, and
    rebuilding that strip list here would be a second copy of a rule
    that lives in the writer.
    """
    manager = TaskManager(plan_dir)
    manager.tasks = [SubTask(**item) for item in tasks_data.get("tasks", [])]
    manager.save_tasks()
    saved = json.loads((plan_dir / "tasks.json").read_text(encoding="utf-8"))
    return list(saved.get("tasks", []))


@router.post("/api/plan/{plan_id}/revise")
def revise_plan(plan_id: str, req: RevisePlanRequest):
    """Revise an imported plan's whole task list, in place.

    The lane's second door. ``POST /api/plan/import`` is the way in;
    this is the way to say "not quite" about what came out. The plan
    keeps its directory, its phase and its execution state — only the
    task list is replaced, and only after the replacement passes the
    same audit the import applied. A rejected revision leaves the plan
    exactly as it was: the generator's writes are deferred until the
    result has been audited and accepted.
    """
    feedback = (req.feedback or "").strip()
    if not feedback:
        raise HTTPException(
            400,
            {
                "error": "Invalid revise request",
                "problems": [
                    "feedback is required: send a non-empty note about the "
                    "task list you want changed"
                ],
            },
        )

    plan_dir = _server._plan_dir(plan_id)
    if not plan_dir.exists():
        raise HTTPException(
            404,
            {"error": "Plan not found", "plan_id": plan_id},
        )

    tasks_file = plan_dir / "tasks.json"
    if not tasks_file.exists():
        raise HTTPException(
            409,
            {
                "error": "this plan has no tasks to revise",
                "plan_id": plan_id,
            },
        )

    # New upstream material, if the caller sent any: the revision is
    # audited against the same ``import.json`` the import was, so it has
    # to be replaced before the model is asked.
    if req.content is not None:
        store_import_payload(plan_dir, req.content)

    existing = _read_tasks_file(tasks_file)
    project_dir = _plan_project_dir(existing)

    # The conversation the import ran in, if there was one. A revision
    # in the same session is a follow-up question about a list the model
    # has already seen; a revision in a new one is a fresh interview
    # that has to be told what the list looks like.
    session_id = read_import_session(plan_dir)
    session = JsonSession(session_id)
    session_reused = bool(session_id)

    # The rule for naming a tool's working root lives in ``routes.phases``
    # (the module that builds the phase tools); it is imported here rather
    # than at module level because ``routes.phases`` reads the server's
    # request models at import time, and the server imports this module.
    from routes.phases import _coding_tool_cwd

    coding_tool = _server.create_coding_tool(
        cwd=_coding_tool_cwd(plan_id, plan_dir, project_dir), scene="tasks_generation"
    )
    generator = TasksGenerator(
        coding_tool, plan_dir,
        self_review_enabled=True,
        import_mode=True,
        import_project_dir=project_dir,
    )
    try:
        tasks_data = generator.revise_from_feedback(session, feedback)
    except TimeoutError as exc:
        _server.logger.warning("Fast lane revise timed out: %s", exc)
        raise HTTPException(
            504,
            {
                "error": "Fast lane revise timed out",
                "detail": str(exc),
                "plan_id": plan_id,
                "retry_after": 60,
            },
        )
    except TasksGenerationError as exc:
        # Same mapping as the import: the model mis-fired (0 tasks) or a
        # post-generation gate rejected the list. The plan's own list is
        # untouched — the generator's writes are deferred.
        _server.logger.warning(
            "Fast lane revise generation failed for plan %s: %s", plan_id, exc
        )
        raise HTTPException(
            422,
            {
                "error": "Tasks revision failed",
                "detail": str(exc),
                "error_payload": exc.error_payload,
                "plan_id": plan_id,
                "retry_hint": (
                    "Re-run POST /api/plan/{plan_id}/revise with the same "
                    "feedback; the plan's task list is unchanged."
                ),
            },
        )
    except RuntimeError as exc:
        # The mandatory self-review could not produce an applicable
        # rewrite. Same class of failure as above, and the same
        # consequence: the plan still runs the list it ran before.
        _server.logger.warning(
            "Fast lane revise self-review failed for plan %s: %s", plan_id, exc
        )
        raise HTTPException(
            422,
            {
                "error": "Tasks revision failed",
                "detail": str(exc),
                "plan_id": plan_id,
            },
        )

    problems = validate_tasks(tasks_data, project_dir)
    if problems:
        raise HTTPException(
            400,
            {
                "error": "Revised task list is not a runnable plan",
                "problems": problems,
                "plan_id": plan_id,
            },
        )

    # The two gates the import route runs, on the same terms: the
    # revised list has to be as runnable as an imported one, or the
    # caller is told why instead of finding out at dispatch time.
    try:
        tasks_data = generator.validate_workspace(
            tasks_data, search_dirs=None,
            formal_repo_dir=_server._PROJECT_ROOT,
        )
        tasks_data = generator.harden_for_execution(tasks_data)
    except TasksGenerationError as exc:
        _server.logger.warning(
            "Fast lane revise hardening failed for plan %s: %s", plan_id, exc
        )
        raise HTTPException(
            400,
            {
                "error": "Revised tasks are not runnable",
                "detail": str(exc),
                "problems": [str(exc)],
                "plan_id": plan_id,
            },
        )

    # The plan's own checkout, put back on the tasks this revision left
    # without one — the same step the import applies, and for the same
    # reason: the start path refuses a start that carries no directory.
    # ``_plan_project_dir`` read it off the plan's stored list, so the
    # revision cannot retarget the plan at a different checkout.
    missing = _stamp_project_dir(tasks_data, project_dir)
    if missing:
        problems = [
            f"task {task_id!r} carries no project_dir, and the plan's own "
            "project_dir could not be put on it"
            for task_id in missing
        ]
        raise HTTPException(
            400,
            {
                "error": "Revised task list is not a runnable plan",
                "problems": problems,
                "plan_id": plan_id,
            },
        )

    try:
        written = _persist_revised_tasks(plan_dir, tasks_data)
    except (CycleInTaskGraph, DanglingTaskDependency) as exc:
        # The writer's own graph guard, which the audit above already
        # applies — a disagreement between the two is a bug, and the
        # plan's list is still the old one either way.
        _server.logger.warning(
            "Fast lane revise refused by the task graph guard for plan %s: %s",
            plan_id, exc,
        )
        raise HTTPException(
            400,
            {
                "error": "Revised task list is not a runnable plan",
                "problems": [str(exc)],
                "plan_id": plan_id,
            },
        )

    # The conversation may have moved (a provider fallback can switch
    # sessions mid-answer), so what is remembered is the id the last
    # answer actually came from.
    store_import_session(plan_dir, session.session_id)

    return {
        "plan_id": plan_id,
        "tasks": written,
        "revised": True,
        "session_reused": session_reused,
    }


def _harden_warnings(tasks_data: Dict[str, Any]) -> List[str]:
    """Render ``harden_for_execution``'s warnings as readable sentences.

    One entry is left to report: a task whose ``files_to_modify`` is the
    "intended a change, never named the files" sentinel.  That one is
    runnable — the executor decides which files to change — and it is
    not something the caller can discover from the response alone.

    The other entry of the hardening gate — a task with no resolvable
    ``project_dir`` — is not a warning this lane passes on.  A task
    without a directory cannot be started: the start path refuses a start
    that carries none.  So the lane resolves it instead of reporting it.
    The checkout the request named is stamped onto every task that has
    none (``_stamp_project_dir``), and an import that still has a task
    without one is refused rather than queued.  The entry is therefore
    empty by the time this renders.
    """
    harden = tasks_data.get("harden_warnings")
    if not isinstance(harden, dict):
        return []
    out: List[str] = []
    for task_id in harden.get("unresolved_files_to_modify") or []:
        out.append(
            f"task {task_id!r}: files_to_modify was never resolved; the "
            "executor will decide which files to change"
        )
    for task_id in harden.get("tasks_without_project_dir") or []:
        out.append(
            f"task {task_id!r}: no project_dir could be resolved; the run's "
            "working directory will be used"
        )
    return out