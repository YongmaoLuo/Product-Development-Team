"""The parent/child id resolver and its truth table.

Why this file exists
--------------------
On 2026-12-10 task ``15`` was split into ``15-1..15-4`` and every
downstream reference to ``15`` was reported as dangling, because
``framework/task_graph.py`` compared ids literally (``dep not in ids``).
The answer is a resolver: one pure function that knows the parent/child
id equivalence, so the two surfaces that read a dependency edge — the
validator and the scheduler — cannot read it two different ways.

Three things are pinned here:

* the **truth table** — one case per rule R1..R15, each named after the
  rule it fixes;
* the resolver's **purity** — same input, same output, arguments
  untouched, no disk;
* the **agreement of the two call surfaces**.  The scheduler side
  (``agent._resolve_upstream_candidates``) still carries its own expansion
  of the rule; until that call site is handed over to
  ``task_graph.resolve``, this file holds both implementations to the
  same table, so the handover cannot change the meaning of either.

The rules, in the order the resolver applies them:

======  ==========================================================
Rule    Meaning
======  ==========================================================
R1      the id exists and was not superseded -> it decides itself,
        even when it also has children
R2      the id does not exist -> its breakdown children decide
R3      four children -> all four decide (no numeric ordering is
        assumed)
R4      the id does not exist and has no child -> dangling
R5      the id was superseded -> its children decide instead of it
R6      the id was superseded and has no child -> inert: ``ok`` with
        no candidates, never dangling
R7      the id exists and has no child -> it decides itself
R8      nothing exists at all -> dangling
R9      the prefix is literal: ``1`` is not the parent of ``10-1``
R10     the prefix is literal: ``15`` is not the parent of ``150-1``
R11     every ``<id>-`` sibling decides, including ``15-10``
R12     the rule holds for nested ids (``15-1`` -> ``15-1-1``)
R13     a superseded child that was itself split contributes its
        leaves, not itself
R14     an inert leaf contributes nothing but does not poison the
        parent
R15     a wholly inert subtree is ``ok`` with no candidates — the
        counterpart of R8
======  ==========================================================
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from framework import task_graph  # noqa: E402
from framework.task_graph import (  # noqa: E402
    Dangling,
    Resolved,
    find_dangling_references,
    resolve,
)
from task import SubTask  # noqa: E402

pytestmark = pytest.mark.unit


#: One row per rule: ``(rule, dep_id, task_ids, superseded_ids)``.
#:
#: The rows repeat the inputs of the fifteen cases below.  They are
#: spelled out a second time because the cross-surface comparison walks
#: them, and a rule that is only written down once is a rule that can
#: drift away from the case that checks it.
_RULES = (
    ("R1", "15", frozenset({"15", "15-1"}), frozenset()),
    ("R2", "15", frozenset({"15-1", "15-2", "16"}), frozenset()),
    (
        "R3",
        "15",
        frozenset({"15-1", "15-2", "15-3", "15-4", "18"}),
        frozenset(),
    ),
    ("R4", "34-2", frozenset({"34-1"}), frozenset()),
    ("R5", "15", frozenset({"15", "15-1", "15-2"}), frozenset({"15"})),
    ("R6", "34-2", frozenset({"34-2"}), frozenset({"34-2"})),
    ("R7", "15", frozenset({"15"}), frozenset()),
    ("R8", "15", frozenset(), frozenset()),
    ("R9", "1", frozenset({"10-1"}), frozenset()),
    ("R10", "15", frozenset({"150-1"}), frozenset()),
    ("R11", "15", frozenset({"15-1", "15-10", "15-2"}), frozenset()),
    ("R12", "15-1", frozenset({"15-1-1", "15-1-2"}), frozenset()),
    (
        "R13",
        "15",
        frozenset({"15", "15-1", "15-1-1"}),
        frozenset({"15", "15-1"}),
    ),
    ("R14", "15", frozenset({"15", "15-1", "15-2"}), frozenset({"15", "15-2"})),
    ("R15", "15", frozenset({"15", "15-1"}), frozenset({"15", "15-1"})),
)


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
# The truth table — one case per rule
# ---------------------------------------------------------------------------


def test_r1_existing_id_wins():
    """R1: an existing, not-superseded id decides itself.

    The row has a child, and that changes nothing: ``15`` is still the
    task that decides, so a dependency on it is not a dependency on
    ``15-1``.
    """
    result = resolve("15", {"15", "15-1"}, set())
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset({"15"})
    assert result.outcome == "ok"
    assert result.reason == ""


def test_r2_missing_parent_expands_to_children():
    """R2: a parent that is gone resolves to the children it was split into."""
    result = resolve("15", {"15-1", "15-2", "16"}, set())
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset({"15-1", "15-2"})
    assert result.outcome == "ok"


def test_r3_four_children_all_expand():
    """R3: every child decides — the 2026-12-10 shape (``15`` -> 15-1..15-4)."""
    result = resolve("15", {"15-1", "15-2", "15-3", "15-4", "18"}, set())
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset({"15-1", "15-2", "15-3", "15-4"})
    assert result.outcome == "ok"


def test_r4_missing_leaf_is_dangling():
    """R4: an id that exists neither as a row nor as a parent is dangling.

    This is the 2026-11-26 shape: ``34-2`` was removed outright and left
    no children behind, so nothing can stand in for it.
    """
    result = resolve("34-2", {"34-1"}, set())
    assert isinstance(result, Dangling)
    assert result.dep_id == "34-2"
    assert result.outcome == "missing"


def test_r5_superseded_parent_expands_to_children():
    """R5: a superseded row is a pointer, not a verdict — its children decide."""
    result = resolve("15", {"15", "15-1", "15-2"}, {"15"})
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset({"15-1", "15-2"})
    assert result.outcome == "ok"


def test_r6_superseded_without_children_is_ok_empty():
    """R6: a superseded row with no children is inert, not dangling.

    ``superseded`` says the work was handed to breakdown children.  When
    there are none, the row blocks nothing — reporting it as a dangling
    reference would call a healthy plan corrupt.
    """
    result = resolve("34-2", {"34-2"}, {"34-2"})
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset()
    assert result.outcome == "ok"
    assert result.reason == "upstream_superseded_no_children"


def test_r7_existing_id_without_children():
    """R7: an existing id with no children decides itself."""
    result = resolve("15", {"15"}, set())
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset({"15"})
    assert result.outcome == "ok"


def test_r8_absent_id_without_children_is_dangling():
    """R8: nothing exists under that id at all — dangling."""
    result = resolve("15", set(), set())
    assert isinstance(result, Dangling)
    assert result.dep_id == "15"
    assert result.outcome == "missing"


def test_r9_literal_prefix_only():
    """R9: the prefix is literal, so ``1`` is not the parent of ``10-1``."""
    result = resolve("1", {"10-1"}, set())
    assert isinstance(result, Dangling)
    assert result.dep_id == "1"
    assert result.outcome == "missing"


def test_r10_similar_prefix_is_not_a_child():
    """R10: ``15`` is not the parent of ``150-1`` either."""
    result = resolve("15", {"150-1"}, set())
    assert isinstance(result, Dangling)
    assert result.dep_id == "15"
    assert result.outcome == "missing"


def test_r11_every_sibling_prefix_expands():
    """R11: all ``15-`` siblings decide — ``15-10`` is a child, not a number."""
    result = resolve("15", {"15-1", "15-10", "15-2"}, set())
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset({"15-1", "15-10", "15-2"})
    assert result.outcome == "ok"


def test_r12_nested_prefix_expands():
    """R12: the rule holds for nested ids — ``15-1`` -> ``15-1-1``/``15-1-2``."""
    result = resolve("15-1", {"15-1-1", "15-1-2"}, set())
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset({"15-1-1", "15-1-2"})
    assert result.outcome == "ok"


def test_r13_recurses_through_superseded_child():
    """R13: a child that was itself split contributes its leaves, not itself.

    Stopping one level down would only move the deadlock one level down,
    so the recursion follows the pointer to the leaves.
    """
    result = resolve("15", {"15", "15-1", "15-1-1"}, {"15", "15-1"})
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset({"15-1-1"})
    assert result.outcome == "ok"


def test_r14_inert_leaf_contributes_nothing():
    """R14: an inert leaf contributes nothing but does not poison the parent.

    ``15-2`` was superseded and has no children, so it decides nothing;
    ``15-1`` still does, so the parent resolves.
    """
    result = resolve("15", {"15", "15-1", "15-2"}, {"15", "15-2"})
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset({"15-1"})
    assert result.outcome == "ok"


def test_r15_whole_subtree_inert_is_ok_empty():
    """R15: a wholly inert subtree is ``ok`` with no candidates.

    The counterpart of R8: an empty result is not a verdict, the
    ``outcome`` is.  This case exists so the two can never be confused.
    """
    result = resolve("15", {"15", "15-1"}, {"15", "15-1"})
    assert isinstance(result, Resolved)
    assert result.existing_ids == frozenset()
    assert result.outcome == "ok"
    assert result.reason == "upstream_superseded_no_children"


# ---------------------------------------------------------------------------
# The resolver is a pure function
# ---------------------------------------------------------------------------


def test_resolve_does_not_touch_its_arguments():
    """The caller's collections come back exactly as they were handed over."""
    task_ids = {"15", "15-1", "15-2"}
    superseded = {"15"}
    resolve("15", task_ids, superseded)
    assert task_ids == {"15", "15-1", "15-2"}
    assert superseded == {"15"}


def test_resolve_is_deterministic():
    """The same input gives the same answer every time it is asked."""
    first = resolve("15", {"15", "15-1"}, {"15"})
    for _ in range(100):
        assert resolve("15", {"15", "15-1"}, {"15"}) == first


def test_resolve_reads_no_file():
    """The resolver takes ids in and gives ids out — it touches no disk."""
    import builtins

    original_open = builtins.open

    def _no_open(*args, **kwargs):
        raise AssertionError("resolve() must not open a file")

    builtins.open = _no_open
    try:
        result = resolve("15", {"15-1"}, set())
    finally:
        builtins.open = original_open
    assert result.existing_ids == frozenset({"15-1"})


# ---------------------------------------------------------------------------
# The two call surfaces
# ---------------------------------------------------------------------------


def test_the_validator_takes_its_verdict_from_the_resolver(monkeypatch):
    """The validator asks the resolver, so the two cannot disagree.

    ``18 -> 15`` with ``15`` split into ``15-1``/``15-2`` is not a
    dangling reference any more, while ``19 -> 34-2`` (removed outright,
    no children) still is.
    """
    seen = []
    original = task_graph.resolve

    def _counting(dep_id, *args, **kwargs):
        seen.append(dep_id)
        return original(dep_id, *args, **kwargs)

    monkeypatch.setattr(task_graph, "resolve", _counting)

    tasks = [
        _task("15-1"),
        _task("15-2"),
        _task("18", depends_on=["15"]),
        _task("19", depends_on=["34-2"]),
    ]
    assert find_dangling_references(tasks) == [("19", "34-2")]
    assert seen == ["15", "34-2"], seen


def test_the_scheduler_side_agrees_with_the_resolver():
    """Both call surfaces read the same rule — the scheduler side included.

    ``agent._resolve_upstream_candidates`` is the executor's own
    expansion of the parent/child rule: a superseded upstream is
    followed to its children, a superseded upstream with no children is
    inert, and an id that exists nowhere is missing.  It still carries
    that expansion itself; the change that owns ``backend/agent.py``
    hands it over to ``task_graph.resolve``.  Until then this case holds
    the two to the same table, so the handover cannot quietly change
    what either of them means.
    """
    from agent import _resolve_upstream_candidates

    class _Row:
        """The scheduler side reads ``id`` and ``status`` off a task."""

        def __init__(self, row_id: str, status: str):
            self.id = row_id
            self.status = status

    for rule, dep_id, task_ids, superseded in _RULES:
        by_id = {
            task_id: _Row(
                task_id,
                "superseded" if task_id in superseded else "pending",
            )
            for task_id in task_ids
        }
        candidates, outcome = _resolve_upstream_candidates(dep_id, by_id)
        if outcome == "missing":
            scheduler = ("missing", frozenset())
        else:
            scheduler = ("ok", frozenset(c.id for c in candidates))

        result = resolve(dep_id, task_ids, superseded)
        if isinstance(result, Dangling):
            resolver = ("missing", frozenset())
        else:
            resolver = ("ok", result.existing_ids)

        assert resolver == scheduler, (
            "{0}: the resolver says {1!r}, the scheduler side says {2!r}".format(
                rule, resolver, scheduler
            )
        )
