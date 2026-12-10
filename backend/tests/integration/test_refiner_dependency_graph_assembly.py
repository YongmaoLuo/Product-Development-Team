"""The assembled graph reaches both stores, and the validator sees it.

What this pins
--------------
The refiner does not return a diff: it returns a whole new task list,
and two stores have to end up agreeing on it -- ``tasks.json`` (the
authored, static definition) and ``plan_tasks`` in ``state.db`` (the
runtime DAG).  Between the model and those stores sit three pieces that
can each break the chain:

* ``framework.task_graph.resolve`` -- the prefix resolver that answers a
  dependency naming a removed *parent* with the parent's breakdown
  children (``18 -> 15`` is satisfied by ``15-1..15-4``).  Without it
  the eleven downstream rows of the vendored product dangle, and the
  whole 49-row list is refused;
* ``TaskManager.set_tasks`` -- the guarded write.  It refuses a cycle
  and a dangling edge *before* either store is touched;
* ``agent._apply_refiner_structure`` -- the thin dual-store writer that
  hands the same answer to both stores.

On top of those sits the validator: ``refiner.refine`` grades the
candidate list it is about to return, so the list the validator looked
at and the list that came back have to be the same content.  A fold
that ran after the validation would grade one list and return another
-- that is the 2026-12-10 shape, where the audit's serialization edge
was written onto the list *after* the check that decides whether the
list is good enough.

Three assertions, one per link:

``test_i1_fixture_survives_set_tasks``
    The 49-row product is accepted by the guard that writes it, and
    the guard is still strict about the product's own cycle.

``test_i2_both_stores_carry_the_same_graph``
    After the writer ran, the in-memory list, ``tasks.json`` and
    ``state.db`` carry the same dependency graph, row by row.

``test_i3_validate_sees_the_returned_list``
    The validator's argument and the returned list are the same
    content -- and that content is the *assembled* graph, the audit's
    edge included.

The vendored product
--------------------
``backend/tests/fixtures/refiner_15/refiner_15.json`` is the real
candidate list of the 2026-12-10 accident: 49 rows, task ``15`` split
into ``15-1..15-4``, and eleven downstream rows still naming the
removed parent ``15``.

It carries a **second** defect, which is not this file's subject: task
``5`` depends on task ``46`` and task ``46`` depends on task ``5`` -- a
genuine two-node cycle that is in the original product, not an
artefact of the vendoring.  The resolver is not what rejects it, and it
would mask the verdicts below, so every case in this file takes that
one back-edge out first (:func:`_without_unrelated_cycle`) -- the same
isolation the sibling negative-control file uses.  The control inside
``test_i1_fixture_survives_set_tasks`` pins that the un-isolated
product is still refused, so "the guard did not raise" cannot be
mistaken for "the guard stopped guarding".

How the round is replayed
-------------------------
:func:`replay_refine` runs the real pipeline with the model boundary
stubbed: the audit, the merge, the split inheritance and the fold all
run for real.  Two things are supplied from outside:

* the **model's answer** (:func:`_model_reply`) does not repeat the
  collision the audit found -- task ``46`` waits for task ``2`` and
  nothing else, exactly as the plan it came from had it.  The audit's
  recorded verdict (the ``serialized`` decisions the 2026-12-10 run
  produced, kept in the fixture's ``provenance.json``) is replayed on
  top of it, so the fold has exactly one edge to write: ``46 -> 5``.
  That is the edge whose provenance is provable -- the plan the product
  came from had ``46 -> ['2']``, and the audit is what added ``5``.
* the **candidate list** (:func:`_before_the_split`) is the product
  without the split subtree: the 45 rows the plan carried before task
  ``15`` was split into its four children.  The round's output is the
  49-row product again, the four children carrying the deps the
  inheritance gave them.

The validator is off inside the harness's replay -- a replay answers
"what does the merge produce", and a failed validation would send the
round back to a stub that answers the same thing again.  ``I3`` needs
the opposite, so it drives the refiner itself with the real
``TaskOutputValidator`` in place (:func:`_refine_with_validator`).
"""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterable, Iterator, List
from unittest.mock import MagicMock, patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import refiner as refiner_mod  # noqa: E402
from agent import AutonomousAgent  # noqa: E402
from framework.task_output_validator import TaskOutputValidator  # noqa: E402
from refiner import TaskRefiner  # noqa: E402
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402
from state_machine.repositories.plan_task_repository import (  # noqa: E402
    ALLOWED_STATIC_TASK_FIELDS,
    PlanTaskRepository,
)
from task import SubTask  # noqa: E402
from task_manager import CycleInTaskGraph, TaskManager  # noqa: E402
from tests.fixtures.refiner_15.harness import (  # noqa: E402
    load_fixture,
    load_provenance,
    make_variant,
    precreate_declared_files,
    replay_refine,
)

pytestmark = pytest.mark.integration

#: The plan the rows of this file belong to.
PLAN_ID = "test-plan-refiner-assembly"

#: The vendored product's second, unrelated defect: task ``5`` waits for
#: task ``46`` and task ``46`` waits for task ``5``.
UNRELATED_CYCLE = ("5", "46")

#: The row the 2026-12-10 accident split, and the four children it
#: became.  The parent is not in the product; the children are.
SPLIT_PARENT = "15"
SPLIT_CHILDREN = ("15-1", "15-2", "15-3", "15-4")

#: The row whose collision edge the necessity audit decided on, and the
#: edge it decided: task ``46`` waits for task ``5``.
COLLISION_ROW = "46"
COLLISION_EDGE = "5"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _deps(row: Dict[str, Any]) -> List[str]:
    """The dependency list of a task row, as a list of strings."""
    declared = row.get("depends_on")
    if not isinstance(declared, (list, tuple)):
        return []
    return [dep for dep in declared if isinstance(dep, str)]


def _without_unrelated_cycle(base: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return the candidate list with the product's unrelated cycle cut out.

    One back-edge -- ``5 -> 46`` -- is dropped.  It is the spurious half
    of the two-node cycle: the plan the product came from had task
    ``46`` waiting for task ``2`` alone, and the audit's decision to
    serialize the two tasks closed the loop the other way.  Dropping it
    leaves every row in place and every other edge intact; what it
    removes is a defect that has nothing to do with the question this
    file is about, and that would otherwise be the verdict a reader saw
    instead of the one under test.

    Args:
        base: The candidate list to derive from.

    Returns:
        A derived candidate list with the back-edge removed.
    """
    return make_variant(
        base, [("drop_dep", UNRELATED_CYCLE[0], UNRELATED_CYCLE[1])]
    )


def _before_the_split(base: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return the candidate list as it stood before task ``15`` was split.

    The split parent and its four children are gone; the other rows are
    the ones the round leaves alone, and the four children are what the
    round adds back.

    Args:
        base: The candidate list to derive from.

    Returns:
        A derived candidate list without the split subtree.
    """
    return make_variant(base, [("remove_subtree", SPLIT_PARENT)])


def _model_reply(base: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return what the model answered for the round.

    The necessity audit is the only party that knows two rows write the
    same bytes, so the model's answer never repeats the edge the audit
    decided.  Task ``46`` waits for task ``2`` and nothing else here --
    the plan the product came from had it exactly that way -- and the
    audit's verdict puts the ``46 -> 5`` edge back.

    Args:
        base: The candidate list to derive from.

    Returns:
        A derived candidate list without the audit's collision edge.
    """
    reply = [copy.deepcopy(dict(row)) for row in base]
    for row in reply:
        if row.get("id") == COLLISION_ROW:
            row["depends_on"] = [
                dep for dep in _deps(row) if dep != COLLISION_EDGE
            ]
    return reply


def _necessity_patch() -> Dict[str, Any]:
    """Return the necessity audit's verdict, as the product recorded it.

    The fixture's ``provenance.json`` keeps the ``serialized`` decisions
    the 2026-12-10 audit produced.  Replaying them puts the audit back
    in front of the fold, so the fold has a decision of its own to write
    -- and the fold's edge is the one the model's answer did not carry.

    Returns:
        The patch to merge into the audit's decision envelope.
    """
    return {"serialized": load_provenance()["serialized_patch"]}


def _assemble(tmp_path: Path) -> Dict[str, Any]:
    """Replay one round over the vendored product and return its parts.

    The project tree the validator would look at is built from the
    declared write domain, so every path a row declares exists.

    Args:
        tmp_path: The throw-away directory the round may write into.

    Returns:
        A mapping with the candidate list the round ran over
        (``current``), the list it produced (``effective``), the model's
        answer (``reply``) and the project tree (``project_dir``).
    """
    product = _without_unrelated_cycle(load_fixture())
    current = _before_the_split(product)
    reply = _model_reply(product)

    project_dir = tmp_path / "proj"
    precreate_declared_files(project_dir, product)

    effective = replay_refine(
        current,
        project_dir=project_dir,
        reply_tasks=reply,
        necessity_patch=_necessity_patch(),
    )
    return {
        "current": current,
        "reply": reply,
        "effective": effective,
        "project_dir": project_dir,
    }


def _replayed_audit(refiner: TaskRefiner, patch: Dict[str, Any]) -> Any:
    """Wrap the refiner's audit so a recorded verdict can be replayed.

    Args:
        refiner: The refiner whose audit is wrapped.
        patch: The patch merged into the audit's decision envelope.

    Returns:
        The wrapped audit.
    """
    original = refiner._audit_necessity

    def audit(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        decision = original(*args, **kwargs)
        decision.update(copy.deepcopy(dict(patch)))
        return decision

    return audit


def _validator_spy(events: List[str], seen: List[List[Any]]) -> Any:
    """A validator that records the snapshot it was handed.

    Args:
        events: The event log the validation is announced in.
        seen: The snapshots the validator was handed.

    Returns:
        A ``TaskOutputValidator`` subclass that records its argument.
    """

    class SpyValidator(TaskOutputValidator):
        def validate(self, snapshot: Any) -> Any:
            events.append("validate")
            seen.append(list(snapshot))
            return super().validate(snapshot)

    return SpyValidator


def _refine_with_validator(
    candidates: List[Dict[str, Any]],
    reply: List[Dict[str, Any]],
    project_dir: Path,
    events: List[str],
    seen: List[List[Any]],
) -> List[Dict[str, Any]]:
    """Replay one round with the **real** output validator in place.

    The harness's :func:`replay_refine` leaves the validator off on
    purpose -- a replay answers "what does the merge produce", and a
    failed validation would send the round back to a stub that answers
    the same thing again.  This file needs the opposite: the validator
    has to see the list the round returns.  So the refiner is driven
    here, with the same stubbed model boundary and the same recorded
    verdict, and with the project directory the validator reads.

    Args:
        candidates: The candidate list the round runs over.
        reply: What the stubbed model answers.
        project_dir: The project tree the validator looks at.
        events: The event log the validation is announced in.
        seen: The snapshots the validator was handed.

    Returns:
        The list the round returned.
    """
    tool = MagicMock()
    tool.query_json.return_value = {"tasks": copy.deepcopy(reply)}

    refiner = TaskRefiner.__new__(TaskRefiner)  # bypass the AgentConfig wiring
    refiner.coding_tool = tool
    refiner.logger = None
    refiner.config = SimpleNamespace(
        refiner_system_prompt="Replay of the vendored refiner_15 product.",
        domain_knowledge="",
    )
    refiner.project_dir = str(project_dir)
    refiner._audit_necessity = _replayed_audit(refiner, _necessity_patch())

    with patch.object(refiner_mod, "TaskOutputValidator", _validator_spy(events, seen)):
        return refiner.refine(
            requirement="Replay of the vendored refiner_15 product.",
            tasks=copy.deepcopy(candidates),
            last_coder_response="",
            last_result="replay",
            exit_code=1,
            last_task_id=SPLIT_PARENT,
        )


class _StubAgent:
    """Host for ``AutonomousAgent._apply_refiner_structure``.

    The method only needs a ``TaskManager``, a repository, a ``plan_id``
    and a logger -- no executor, no coding tool, no LLM.  The methods
    are bound, not reimplemented, so the tests below still exercise the
    production writer.
    """

    _TERMINAL_REPAIR_TASK_GROUP_PREFIX = (
        AutonomousAgent._TERMINAL_REPAIR_TASK_GROUP_PREFIX
    )
    _apply_refiner_structure = AutonomousAgent._apply_refiner_structure
    _repair_failed_vp_map = AutonomousAgent._repair_failed_vp_map
    _is_refiner_protected = AutonomousAgent._is_refiner_protected

    def __init__(self, task_manager, repo, logger=None, plan_id=PLAN_ID):
        self.task_manager = task_manager
        self._repo = repo
        self.plan_id = plan_id
        self.logger = logger

    def _get_task_progress_repository(self):
        return self._repo


def _static_payload(row: Dict[str, Any]) -> Dict[str, Any]:
    """The static fields of a row, as ``add_task`` accepts them.

    Args:
        row: The task row to read.

    Returns:
        A payload of the row's static fields.
    """
    payload = {
        key: row.get(key)
        for key in ALLOWED_STATIC_TASK_FIELDS
        if key != "id" and row.get(key) is not None
    }
    payload["id"] = row["id"]
    return payload


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[Any]:
    """A state database under ``tmp_path``, and nothing else.

    The plan's own ``state.db`` is never touched: the mirror this file
    writes into lives under the throw-away directory.
    """
    os.environ["PDT_STATE_DB_PATH"] = str(tmp_path / "state.db")
    connection = open_db(tmp_path / "state.db")
    migrate(connection)
    try:
        yield connection
    finally:
        connection.close()
        os.environ.pop("PDT_STATE_DB_PATH", None)


# ---------------------------------------------------------------------------
# I1 -- the guard accepts the product
# ---------------------------------------------------------------------------


def test_i1_fixture_survives_set_tasks(tmp_path: Path) -> None:
    """The 49-row product is accepted by the guard that writes it.

    The eleven downstream rows name the removed parent ``15``; the
    prefix resolver answers them with the parent's four breakdown
    children, so the list is a graph the guard can write.  Without that
    rule the whole 49-row list would be refused, which is exactly what
    happened on 2026-12-10.

    The control matters as much as the verdict: the product carries one
    real cycle of its own (``5 <-> 46``), and the guard still refuses
    it.  A guard that had been weakened to make this case pass would
    fail the control.
    """
    assembled = _assemble(tmp_path)
    effective = assembled["effective"]

    assert len(effective) == 49, (
        f"the round produced {len(effective)} rows, not the 49 of the product"
    )

    tasks_file = tmp_path / "tasks.json"
    manager = TaskManager(project_dir=tmp_path, tasks_file=tasks_file)

    manager.set_tasks(effective)

    persisted = json.loads(tasks_file.read_text(encoding="utf-8"))["tasks"]
    assert len(persisted) == 49, (
        f"tasks.json holds {len(persisted)} rows, not the 49 that were accepted"
    )
    assert {row["id"] for row in persisted} == {
        row["id"] for row in effective
    }, "tasks.json does not hold the rows that were accepted"

    # The control: the product's own cycle is still refused, and it is
    # refused as a cycle -- not as a dangling edge.
    with pytest.raises(CycleInTaskGraph):
        manager.set_tasks(load_fixture())


# ---------------------------------------------------------------------------
# I2 -- both stores carry the same graph
# ---------------------------------------------------------------------------


def test_i2_both_stores_carry_the_same_graph(tmp_path: Path, conn: Any) -> None:
    """After the writer ran, the two stores and the memory agree.

    The refiner returns a whole list, and the writer hands that list to
    both stores: ``tasks.json`` through ``set_tasks`` and ``plan_tasks``
    through the repository.  A writer that derived the two answers
    separately let them drift -- which is how a repair task could be
    deleted from disk while its row stayed in SQLite, and how a split
    parent could be removed from one store and not the other.

    So all three readings of the graph are compared, row by row: the
    list the caller holds, the list on disk, and the rows in the
    database.  The four children the round added are in all three, with
    the deps the split inheritance gave them.
    """
    assembled = _assemble(tmp_path)
    current = assembled["current"]
    effective = assembled["effective"]

    repo = PlanTaskRepository(conn)
    for row in current:
        repo.add_task(PLAN_ID, _static_payload(row))

    tasks_file = tmp_path / "tasks.json"
    tasks_file.write_text(
        json.dumps({"tasks": current}, ensure_ascii=False), encoding="utf-8",
    )
    manager = TaskManager(project_dir=tmp_path, tasks_file=tasks_file)
    agent = _StubAgent(manager, repo)

    applied = agent._apply_refiner_structure(
        [dict(row) for row in current],
        [dict(row) for row in effective],
        SubTask(id=SPLIT_PARENT, title="t", description="d"),
    )
    assert applied is True, "the writer refused the round's own product"

    disk = json.loads(tasks_file.read_text(encoding="utf-8"))["tasks"]
    mirror = repo.load_all(PLAN_ID)
    memory = [task.model_dump() for task in manager.tasks]

    expected = {row["id"]: _deps(row) for row in effective}
    on_disk = {row["id"]: _deps(row) for row in disk}
    in_database = {tid: _deps(entry) for tid, entry in mirror.items()}
    in_memory = {row["id"]: _deps(row) for row in memory}

    assert set(on_disk) == set(expected), (
        "tasks.json does not hold the rows the round produced; "
        f"missing={sorted(set(expected) - set(on_disk))} "
        f"extra={sorted(set(on_disk) - set(expected))}"
    )
    assert set(in_database) == set(expected), (
        "state.db does not hold the rows the round produced; "
        f"missing={sorted(set(expected) - set(in_database))} "
        f"extra={sorted(set(in_database) - set(expected))}"
    )
    assert set(in_memory) == set(expected), (
        "the manager does not hold the rows the round produced; "
        f"missing={sorted(set(expected) - set(in_memory))} "
        f"extra={sorted(set(in_memory) - set(expected))}"
    )

    assert on_disk == expected, (
        "tasks.json and the round's list disagree about the graph; "
        f"differs on {sorted(k for k in expected if on_disk.get(k) != expected[k])}"
    )
    assert in_database == expected, (
        "state.db and the round's list disagree about the graph; "
        f"differs on "
        f"{sorted(k for k in expected if in_database.get(k) != expected[k])}"
    )
    assert in_memory == expected, (
        "the manager and the round's list disagree about the graph; "
        f"differs on {sorted(k for k in expected if in_memory.get(k) != expected[k])}"
    )

    # The children the round added are in all three readings, with the
    # deps the split inheritance gave them.
    inherited = ["1", "7", "8", "9", "14"]
    for child in SPLIT_CHILDREN:
        assert on_disk[child] == inherited, (
            f"tasks.json carries {on_disk[child]!r} for {child}"
        )
        assert in_database[child] == inherited, (
            f"state.db carries {in_database[child]!r} for {child}"
        )
        assert in_memory[child] == inherited, (
            f"the manager carries {in_memory[child]!r} for {child}"
        )


# ---------------------------------------------------------------------------
# I3 -- the validator sees the returned list
# ---------------------------------------------------------------------------


def test_i3_validate_sees_the_returned_list(tmp_path: Path) -> None:
    """The validator graded the list that came back.

    The round validates its candidate before returning it, so the list
    the validator looked at and the list that came back are the same
    content.  When the audit's edge was written onto the list *after*
    the validation, the validator had graded a different list than the
    one the plan ended up with -- and the check that decides whether the
    list is good enough was blind to the edge that was added.

    The edge is the proof.  The model's answer for task ``46`` waits
    for task ``2`` alone; the audit decided task ``46`` must also wait
    for task ``5``, and the fold is what writes that edge.  So the
    snapshot the validator saw has to carry it -- and the returned list
    has to be that same snapshot.
    """
    assembled = _assemble(tmp_path)
    current = assembled["current"]
    reply = assembled["reply"]
    project_dir = assembled["project_dir"]

    events: List[str] = []
    seen: List[List[Any]] = []

    returned = _refine_with_validator(
        current, reply, project_dir, events, seen,
    )

    assert events == ["validate"], (
        f"the round validated {len(events)} time(s), not once: {events!r}"
    )
    assert len(seen) == 1, f"the validator saw {len(seen)} snapshot(s)"

    validated = [task.model_dump() for task in seen[0]]

    assert validated == list(returned), (
        "the validator must see the list that is returned; "
        f"differs on "
        f"{sorted(a.get('id') for a, b in zip(validated, list(returned)) if a != b)}"
    )

    by_id = {row["id"]: row for row in validated}
    assert by_id[COLLISION_ROW]["depends_on"] == ["2", COLLISION_EDGE], (
        "the audit's edge must be inside the snapshot the validator "
        f"looked at; got {by_id[COLLISION_ROW]['depends_on']!r}"
    )
