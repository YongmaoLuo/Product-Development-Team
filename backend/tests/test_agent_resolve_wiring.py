"""The executor's upstream resolution goes through ``task_graph.resolve``.

Why this file exists
--------------------
The executor used to carry a **second** implementation of the
parent/child id rule.  ``agent._resolve_upstream_candidates`` expanded
``15`` into ``15-1..15-4`` with its own ``<parent>-`` prefix test,
while ``framework/task_graph.py`` carried the same rule for the
validator side.  Two implementations of one rule is two answers waiting
to disagree.

The handover is what these tests pin: the executor asks
:func:`framework.task_graph.resolve` and does not expand anything
itself.  Three things are checked:

* the **outcomes** stay the same — a parent expands to its children, an
  id that exists nowhere is ``missing``, an inert (superseded, childless)
  row is ``ok`` with no candidates;
* the **candidates** come back in ``by_id`` insertion order, so the
  dispatcher logs them the same way on every run;
* the **resolver is the only expander** — the executor calls
  ``task_graph.resolve`` exactly once per dependency, through both of
  its call surfaces, so a local expansion branch cannot creep back in
  without turning this file red.

The truth table itself (rules R1..R15) lives in
``tests/test_task_graph_resolve.py``; this file pins the wiring, not the
rule.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from agent import _resolve_upstream_candidates, is_dependency_ready  # noqa: E402
from framework import task_graph  # noqa: E402
from task import SubTask  # noqa: E402

pytestmark = pytest.mark.unit


def _task(task_id: str, depends_on=(), status: str = "pending") -> SubTask:
    """A minimal task row — the resolver only ever sees ids and statuses."""
    return SubTask(
        id=task_id,
        title=task_id,
        description="",
        test_command="echo noop",
        files_to_modify=["__NO_FILE_CHANGES__"],
        status=status,
        depends_on=list(depends_on),
    )


# ---------------------------------------------------------------------------
# The outcomes
# ---------------------------------------------------------------------------


def test_upstream_parent_expands_to_children():
    """A parent id that is gone resolves to the children it was split into.

    ``15`` was split into ``15-1``/``15-2``; the dependency on ``15``
    therefore has to be decided by both children.
    """
    t1 = _task("15-1")
    t2 = _task("15-2")
    by_id = {"15-1": t1, "15-2": t2}

    candidates, outcome = _resolve_upstream_candidates("15", by_id)

    assert outcome == "ok"
    assert candidates == [t1, t2]


def test_missing_upstream_is_missing():
    """An id that is neither a row nor a breakdown parent is missing.

    ``34-2`` was removed outright and left no children behind, so
    nothing can stand in for it.
    """
    by_id = {"15-1": _task("15-1")}

    candidates, outcome = _resolve_upstream_candidates("34-2", by_id)

    assert candidates == []
    assert outcome == "missing"


def test_superseded_without_children_is_ok():
    """A superseded row with no children is inert, not missing.

    ``superseded`` says the work was handed to breakdown children.  When
    there are none, the row blocks nothing — reporting it as missing
    would call a healthy plan corrupt.
    """
    by_id = {"34-2": _task("34-2", status="superseded")}

    candidates, outcome = _resolve_upstream_candidates("34-2", by_id)

    assert candidates == []
    assert outcome == "ok"


# ---------------------------------------------------------------------------
# The order of the candidates
# ---------------------------------------------------------------------------


def test_candidates_follow_by_id_insertion_order():
    """The candidates come back in ``by_id`` order, not in sorted order.

    The resolver answers with a set of ids, so the order is the
    caller's to keep.  The dispatcher logs the candidates verbatim, and
    a log that reorders itself between runs is a log nobody can diff.
    """
    t2 = _task("15-2")
    t1 = _task("15-1")
    by_id = {"15-2": t2, "15-1": t1}

    candidates, outcome = _resolve_upstream_candidates("15", by_id)

    assert outcome == "ok"
    assert candidates == [t2, t1]


# ---------------------------------------------------------------------------
# The resolver is the only expander
# ---------------------------------------------------------------------------


def test_resolve_is_the_only_expander(monkeypatch):
    """Both executor call surfaces go through ``task_graph.resolve``.

    The executor must not expand a dependency on its own: the whole
    point of the handover is that one function owns the parent/child
    rule.  Counting the calls pins that from both sides — the direct
    resolver call and the readiness gate that goes through it — and the
    count is ``1`` per dependency, because the recursion into the
    children belongs to the resolver too.

    A local expansion branch would either call the resolver zero times
    or once per child; both are red here.
    """
    calls = []
    original = task_graph.resolve

    def _counting(dep_id, *args, **kwargs):
        calls.append(dep_id)
        return original(dep_id, *args, **kwargs)

    monkeypatch.setattr(task_graph, "resolve", _counting)

    by_id = {
        "15-1": _task("15-1"),
        "15-2": _task("15-2"),
        "15-3": _task("15-3"),
    }

    # Call surface 1 — the resolver call itself.
    candidates, outcome = _resolve_upstream_candidates("15", by_id)
    assert outcome == "ok"
    assert [c.id for c in candidates] == ["15-1", "15-2", "15-3"]
    assert calls == ["15"], calls

    # Call surface 2 — the readiness gate, which reaches the resolver
    # through the same call.
    calls.clear()
    downstream = _task("16", depends_on=["15"])
    ready, reason = is_dependency_ready(
        downstream, list(by_id.values()) + [downstream]
    )
    assert ready is False
    assert reason == "upstream_pending:15-1"
    assert calls == ["15"], calls
