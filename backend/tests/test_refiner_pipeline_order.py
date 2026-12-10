"""The fold runs before the validation, and the validation sees what is returned.

Why this file exists
--------------------
The audit's serialization patch used to be folded onto the list
**after** the validator had already graded it.  So the validator
judged a list that was not the list the plan ended up with: the edge
the audit decided (two tasks that write the same bytes may not run at
the same time) was invisible to the check that decides whether the
list is good enough — and the list that came back had been changed
under the validator's feet.

The pipeline is one line of data flow now::

    merge the reply -> inherit -> fold once -> validate once -> return

What is pinned here:

* the order of the four stages, read off the calls themselves;
* the validator's argument and the returned list carry the same
  content, so the fold is inside the list the validator saw;
* the fold and the validation each run exactly once per round, so a
  correction round re-runs the whole round instead of folding the
  list a second time.

The fold itself — what it writes, and onto which rows — is pinned in
``backend/tests/test_refiner_fold_once.py``.  The split inheritance
that runs before the fold is pinned in
``backend/tests/test_refiner_split_inheritance.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import refiner as refiner_mod  # noqa: E402
from framework.task_output_validator import TaskOutputValidator  # noqa: E402
from refiner import TaskRefiner  # noqa: E402


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# The fixture
# ---------------------------------------------------------------------------


def _project(tmp_path: Path) -> Path:
    """A project the validator is happy with.

    Every path a task declares has to exist (validator step 3), and the
    commands name plain files, which step 4 does not look into.
    """
    project_dir = tmp_path / "project"
    (project_dir / "src").mkdir(parents=True)
    (project_dir / "src" / "placeholder.py").touch()
    (project_dir / "src" / "other.py").touch()
    return project_dir


def _plan() -> List[Dict[str, Any]]:
    """The two tasks the refiner is given.

    They write the same bytes but are judged by different commands, so
    the audit calls the pair a **collision** and not a **duplicate**:
    task ``2`` has to wait for task ``1``.
    """
    return [
        {
            "id": "1",
            "title": "task 1",
            "description": "description for 1",
            "test_command": "pytest src/placeholder.py -v",
            "depends_on": [],
            "files_to_modify": ["src/placeholder.py"],
        },
        {
            "id": "2",
            "title": "task 2",
            "description": "description for 2",
            "test_command": "pytest src/other.py -v",
            "depends_on": [],
            "files_to_modify": ["src/placeholder.py", "src/other.py"],
        },
    ]


def _reply(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The model's answer: the whole table, without the audit's edge.

    The model knows nothing about the collision the audit found, so the
    row it writes for task ``2`` carries no dependency on task ``1``.
    That is the row the fold has to put the edge back on.
    """
    return [dict(row, depends_on=[]) for row in rows]


# ---------------------------------------------------------------------------
# Watching the pipeline
# ---------------------------------------------------------------------------


def _watch(refiner: TaskRefiner, events: List[str]) -> TaskRefiner:
    """Make the stages of a round observable.

    The spies call through, so the pipeline still does its work; they
    only record that they ran, and when.
    """
    original_merge = refiner._merge_refiner_delta
    original_finalize = refiner._finalize_candidate
    original_fold = TaskRefiner._fold_serialization

    def merge_spy(old: List[Dict], new: List[Dict], focus: Any) -> List[Dict]:
        events.append("merge")
        return original_merge(old, new, focus)

    def finalize_spy(
        old: List[Dict], new: List[Dict], focus: Any
    ) -> List[Dict]:
        events.append("finalize")
        return original_finalize(old, new, focus)

    def fold_spy(
        tasks: List[Dict], necessity: Dict[str, Any], folded_ids: Any
    ) -> List[Dict]:
        events.append("fold")
        return original_fold(tasks, necessity, folded_ids)

    # Instance attributes: they shadow the class members (a staticmethod
    # is a non-data descriptor, so the instance wins) and they need no
    # patching of the class to put back.
    refiner._merge_refiner_delta = merge_spy  # type: ignore[assignment]
    refiner._finalize_candidate = finalize_spy  # type: ignore[assignment]
    refiner._fold_serialization = fold_spy  # type: ignore[assignment]
    return refiner


def _validator_spy(
    events: List[str], seen: List[List[Any]], created: List[Any]
) -> Any:
    """A validator that records the snapshot it was handed."""

    class SpyValidator(TaskOutputValidator):
        def __init__(self, project_dir: Any):
            super().__init__(project_dir)
            created.append(self)

        def validate(self, snapshot: Any) -> Any:
            events.append("validate")
            seen.append(list(snapshot))
            return super().validate(snapshot)

    return SpyValidator


def _refiner(
    project_dir: Path, events: List[str], replies: List[List[Dict[str, Any]]]
) -> TaskRefiner:
    """A refiner whose model answers ``replies``, one per round."""
    coding_tool = MagicMock()
    coding_tool.query_json.side_effect = [
        {"tasks": reply} for reply in replies
    ]
    refiner = TaskRefiner(coding_tool=coding_tool, project_dir=str(project_dir))
    return _watch(refiner, events)


def _refine(refiner: TaskRefiner, project_dir: Path) -> List[Dict[str, Any]]:
    """One refinement round over the fixture plan."""
    return refiner.refine(
        requirement="r",
        tasks=_plan(),
        last_coder_response="resp",
        last_result="result",
        exit_code=1,
        last_task_id="2",
        project_dir=str(project_dir),
    )


# ---------------------------------------------------------------------------
# The order of the stages
# ---------------------------------------------------------------------------


def test_fold_precedes_validate(tmp_path):
    """The fold runs before the validator, not after it.

    The fold is a write on the final list; the validation is the check
    on that list.  A check that ran before the write graded a list that
    was not the one that came back.
    """
    project_dir = _project(tmp_path)
    events: List[str] = []
    refiner = _refiner(project_dir, events, [_reply(_plan())])

    with patch.object(
        refiner_mod, "TaskOutputValidator", _validator_spy(events, [], [])
    ):
        _refine(refiner, project_dir)

    assert events == ["merge", "finalize", "fold", "validate"], (
        "the round is merge -> inherit -> fold -> validate; got "
        f"{events!r}"
    )


# ---------------------------------------------------------------------------
# The validator sees the list that is returned
# ---------------------------------------------------------------------------


def test_validate_sees_the_returned_list(tmp_path):
    """The validator's argument and the returned list are the same content.

    The audit's edge is the proof: task ``2`` waits for task ``1``, and
    the wait has to be inside the list the validator looked at — not
    added to the list after the validator had passed it.
    """
    project_dir = _project(tmp_path)
    events: List[str] = []
    seen: List[List[Any]] = []
    created: List[Any] = []
    refiner = _refiner(project_dir, events, [_reply(_plan())])

    with patch.object(
        refiner_mod, "TaskOutputValidator", _validator_spy(events, seen, created)
    ):
        returned = _refine(refiner, project_dir)

    assert len(seen) == 1, f"the validator ran {len(seen)} time(s)"
    validated = [task.model_dump() for task in seen[0]]

    assert validated == list(returned), (
        "the validator must see the list that is returned; "
        f"validated={validated!r} returned={list(returned)!r}"
    )

    by_id = {task["id"]: task for task in returned}
    assert by_id["2"]["depends_on"] == ["1"], (
        "the audit's serialization edge must be on the row that waits; "
        f"got {by_id['2']['depends_on']!r}"
    )


# ---------------------------------------------------------------------------
# Once per round
# ---------------------------------------------------------------------------


def test_fold_and_validate_run_once_per_round(tmp_path):
    """One fold and one validation per round.

    Two folds would write the graph twice; two validations would grade
    the list twice.  Both are the "two writers of one graph" this
    pipeline is meant to end.
    """
    project_dir = _project(tmp_path)
    events: List[str] = []
    refiner = _refiner(project_dir, events, [_reply(_plan())])

    with patch.object(
        refiner_mod, "TaskOutputValidator", _validator_spy(events, [], [])
    ):
        _refine(refiner, project_dir)

    assert events.count("fold") == 1, f"the fold ran {events.count('fold')} time(s)"
    assert (
        events.count("validate") == 1
    ), f"the validation ran {events.count('validate')} time(s)"


def test_a_correction_round_reruns_the_whole_round(tmp_path):
    """A second round folds and validates once more — on its own list.

    The correction round is a new round, not a patch on the first one:
    the whole round runs again, once each.
    """
    project_dir = _project(tmp_path)
    events: List[str] = []
    bad = [dict(row, title="") for row in _reply(_plan())]
    refiner = _refiner(project_dir, events, [bad, _reply(_plan())])

    with patch.object(
        refiner_mod, "TaskOutputValidator", _validator_spy(events, [], [])
    ):
        _refine(refiner, project_dir)

    assert events == [
        "merge",
        "finalize",
        "fold",
        "validate",
        "merge",
        "finalize",
        "fold",
        "validate",
    ], f"the correction round did not re-run the whole round; got {events!r}"
    assert events.count("fold") == 2, f"the fold ran {events.count('fold')} time(s)"
    assert (
        events.count("validate") == 2
    ), f"the validation ran {events.count('validate')} time(s)"
