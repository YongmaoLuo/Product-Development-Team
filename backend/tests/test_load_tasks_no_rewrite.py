"""The loader must not rewrite the dependency structure it reads.

Why this file exists
--------------------
``AutonomousAgent._load_tasks`` used to run a **third** parent→child
rewrite of its own.  The refiner had already rewritten the refs once
when it split a task, and the validator had since learned to read them
through the one prefix-aware resolver
(:func:`framework.task_graph.resolve`).  The loader kept a third copy
of the rule:

    rewrites = TaskRefiner._rewrite_split_depends_on(
        raw_tasks, existing_tasks_map={tid: {} for tid in existing_ids},
    )
    if rewrites:
        atomic_write_json(tasks_file, data, indent=2, reraise=True)

That copy was written for the era when a dependency on a split parent
was a *dangling* reference that had to be healed into its children.
It is now the wrong operation twice over:

* the parent reference is **legal** — the resolver reads ``18 -> 15``
  as "decided by ``15-1..15-4``", so the validator never rejects it;
* the rewrite **destroys** information — it replaces the parent id
  with the child ids, so a plan that recorded both loses the parent,
  and the file on disk is rewritten under the reader's feet.

So the loader keeps the file's dependency structure byte-for-byte and
lets the single resolver define what the structure *means*.  What is
still stripped is a **truly** dangling edge — one that names neither a
row nor a breakdown parent — and that happens on the existing
``DanglingTaskDependency`` path, not on a rewrite.

What is pinned here:

* the structure survives the load unchanged;
* the file on disk is not rewritten by the load;
* the load emits no ``load_self_heal`` event any more;
* a truly dangling edge is still stripped — the repair that must stay.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

pytestmark = pytest.mark.unit


#: ``TaskManager`` derives the plan id from the parent directory name of
#: the tasks file, so a random ``tmp_path`` would put every row in a
#: different namespace and the assertions here would pass vacuously.
PLAN_ID = "test-plan-load-tasks-no-rewrite"


#: The dependency list under test, copied verbatim from the production
#: incident (``backend/tests/fixtures/refiner_15/refiner_15.json``):
#: task ``18`` waits for the split parent ``15`` *and* for the children
#: ``15-1..15-4`` that took over its work.
PARENT_REF_DEPS = [
    "9", "1", "7", "8", "14", "15-1", "15-2", "15-3", "15-4", "15",
]


def _row(task_id: str, depends_on: List[str] | None = None) -> Dict[str, Any]:
    """One task row, in the shape ``tasks.json`` carries."""
    return {
        "id": task_id,
        "title": f"row {task_id}",
        "description": "body",
        "test_command": "pytest -q",
        "files_to_modify": ["__NO_FILE_CHANGES__"],
        "depends_on": list(depends_on or []),
        "model_type": "medium",
        "project_dir": None,
    }


def _plan_with_parent_ref() -> List[Dict[str, Any]]:
    """The minimal plan that reproduces the incident.

    ``15`` was split into ``15-1..15-4``; the parent id is gone from the
    table but ``18`` still waits for it.  Under the prefix-aware
    resolver that reference names the four children, so nothing about
    this plan is dangling.
    """
    return [
        _row("1"),
        _row("7", ["1"]),
        _row("8", ["7", "1"]),
        _row("9", ["1", "8", "7"]),
        _row("14", ["9", "1", "7", "8"]),
        _row("15-1", ["1", "7", "8", "9", "14"]),
        _row("15-2", ["1", "7", "8", "9", "14"]),
        _row("15-3", ["1", "7", "8", "9", "14"]),
        _row("15-4", ["1", "7", "8", "9", "14"]),
        _row("18", PARENT_REF_DEPS),
    ]


def _plan_with_true_dangling() -> List[Dict[str, Any]]:
    """A plan with one edge that names nothing at all.

    ``34-2`` is neither a row nor a breakdown parent — there is no
    ``34-2-*`` either — so nothing can stand in for it.
    """
    return [
        _row("1"),
        _row("19", ["1", "34-2"]),
    ]


class _LogRecorder:
    """Captures the structured events the executor would emit."""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def _record(self, level: str):
        def _fn(event: str, message: str, **kwargs: Any) -> None:
            self.events.append({
                "level": level.upper(),
                "event": event,
                "message": message,
                "data": kwargs.get("data"),
            })
        return _fn

    def __getattr__(self, name: str):
        if name in ("info", "warning", "error", "debug", "critical"):
            return self._record(name)
        raise AttributeError(name)

    def events_named(self, event: str) -> List[Dict[str, Any]]:
        return [e for e in self.events if e["event"] == event]


class _StubCodingTool:
    """``_load_tasks`` must never need an LLM."""

    def query(self, *a: Any, **k: Any):  # pragma: no cover - must not run
        raise AssertionError("_load_tasks must not call the coding tool")

    query_json = query


@pytest.fixture
def plan_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    d = tmp_path / PLAN_ID
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(d / "state.db"))
    yield d


def _write_tasks(plan_dir: Path, tasks: List[Dict[str, Any]]) -> Path:
    tasks_file = plan_dir / "tasks.json"
    tasks_file.write_text(
        json.dumps({"requirement": "r", "tasks": tasks}, ensure_ascii=False),
        encoding="utf-8",
    )
    return tasks_file


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _agent_for(plan_dir: Path, logger: Any):
    """Build a real ``AutonomousAgent`` bound to ``plan_dir``.

    ``AutonomousAgent.__init__`` builds a ``GitManager`` against
    ``project_dir`` and requires it to be a repository, so the fixture
    directory is initialised first.
    """
    import git

    from agent import AutonomousAgent

    try:
        git.Repo(plan_dir)
    except git.InvalidGitRepositoryError:
        git.Repo.init(plan_dir)

    return AutonomousAgent(
        requirement="r",
        project_dir=plan_dir,
        coding_tool=_StubCodingTool(),
        logger=logger,
        tasks_file=plan_dir / "tasks.json",
    )


# ---------------------------------------------------------------------------
# The structure survives the load
# ---------------------------------------------------------------------------


def test_load_keeps_parent_refs_with_children(plan_dir):
    """A dependency on a split parent is legal and must survive the load.

    ``18`` waits for ``15`` and for the children ``15-1..15-4`` that
    took over ``15``'s work.  The resolver reads the parent reference
    as "decided by the four children", so there is nothing to repair —
    and the rewrite that used to run here replaced the parent id with
    its children, dropping ``"15"`` from the list.
    """
    tasks_file = _write_tasks(plan_dir, _plan_with_parent_ref())
    logger = _LogRecorder()
    agent = _agent_for(plan_dir, logger)

    agent._load_tasks()

    by_id = {t.id: t for t in agent._all_tasks}
    assert by_id["18"].depends_on == PARENT_REF_DEPS, (
        "the loader must not rewrite the dependency structure it read; "
        "the parent reference names the children and is legal as it stands"
    )
    # The children's own lists are untouched too.
    for child in ("15-1", "15-2", "15-3", "15-4"):
        assert by_id[child].depends_on == ["1", "7", "8", "9", "14"]
    assert tasks_file.exists()


# ---------------------------------------------------------------------------
# The file on disk is not rewritten by the load
# ---------------------------------------------------------------------------


def test_load_does_not_rewrite_tasks_json(plan_dir):
    """Reading a plan must not write to it.

    The load path used to persist its rewrite back to ``tasks.json``,
    so a read changed the file it had just read.  The bytes must come
    out the way they went in.
    """
    tasks_file = _write_tasks(plan_dir, _plan_with_parent_ref())
    before = _sha256(tasks_file)
    logger = _LogRecorder()
    agent = _agent_for(plan_dir, logger)

    agent._load_tasks()

    after = _sha256(tasks_file)
    assert after == before, (
        "the loader rewrote tasks.json while reading it; a load must not "
        "be a write"
    )


def test_load_emits_no_self_heal_event(plan_dir):
    """The ``load_self_heal`` event is gone with the rewrite it reported."""
    _write_tasks(plan_dir, _plan_with_parent_ref())
    logger = _LogRecorder()
    agent = _agent_for(plan_dir, logger)

    agent._load_tasks()

    assert not logger.events_named("load_self_heal"), (
        "the loader still reports a self-heal; the rewrite it describes "
        "must not happen any more"
    )
    assert not logger.events_named("load_self_heal_persist_failed")


# ---------------------------------------------------------------------------
# The repair that must stay
# ---------------------------------------------------------------------------


def test_truly_dangling_is_still_stripped(plan_dir):
    """A reference that names nothing is still stripped.

    ``34-2`` is neither a row nor a breakdown parent, so no rewrite can
    rescue it and no resolver reads it as anything.  The edge carries no
    ordering information, so the loader drops it and keeps loading —
    that repair stays.
    """
    _write_tasks(plan_dir, _plan_with_true_dangling())
    logger = _LogRecorder()
    agent = _agent_for(plan_dir, logger)

    agent._load_tasks()

    by_id = {t.id: t for t in agent._all_tasks}
    assert by_id["19"].depends_on == ["1"], (
        "a truly dangling edge must still be stripped from the loaded task"
    )
    assert logger.events_named("task_dangling_deps_stripped"), (
        "the strip must still be reported; a silent repair is a repair "
        "nobody can audit"
    )
