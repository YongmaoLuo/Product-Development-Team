"""Unit tests: the live plan set — the union of the two sides, by plan id.

What this file holds down
-------------------------
The operator panel has to answer one question with one number: *how
many plans are working right now?*  Two sides can answer it and they
disagree.  The **facts side** says which plans hold compute — a plan
whose execution subprocess is alive, or whose verification round is
running.  The **process side** says which plans the backend can see
running, whether or not they went through the ledger.  The ledger only
records the plans that *asked the scheduler for a slot*, so the three
paths that never ask — ``start_all``, a verification started directly,
and a plan adopted after a restart — are missing from it.  A panel that
counts the ledger alone says "5 used" while six plans are working, and
the operator cannot tell which of the two numbers is the lie.

The union is the answer, and the union is a **plan** union: a plan that
is working on both sides is one plan holding one slot, not two.  This
module is where that union is computed — as a pure function, over two
id lists, with no database, no clock and no dependency on the ledger
that would make the import graph circular.

The contracts this file pins:

1. **The union is by plan id.**  A plan on both sides appears once.
2. **Empty means zero.**  No working plans is an answer, not a crash.
3. **A blank id is not a plan.**  ``None`` and the empty string name
   no plan, so they are ignored rather than counted.
4. **The module stands alone.**  It does not import the ledger, the
   routes, the clock or the database — the union is a function of its
   two arguments and of nothing else.

The tests assert **the set of plans and its size** — the numbers the
panel draws — and not the shape of whatever produced the two id lists.
Where those come from is the caller's business.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from plan_scheduler import live_plans
from plan_scheduler.live_plans import live_plan_ids, plan_count

pytestmark = pytest.mark.unit


#: The modules this one may not reach for.  ``sqlite3`` and ``time``
#: are the two ways a "pure" helper grows a dependency on the world:
#: the database and the clock.  ``plan_scheduler.capacity`` is the
#: ledger, and importing it here would close a cycle — the ledger needs
#: the union, so the union cannot need the ledger.
_FORBIDDEN_IMPORTS = {"sqlite3", "time", "datetime", "plan_scheduler.capacity"}


# ---------------------------------------------------------------------------
# 1. The union is by plan id
# ---------------------------------------------------------------------------


def test_union_dedupes_by_plan_id() -> None:
    """Two sides with a plan in common are one set of plans, and it is counted once.

    ``b`` is working on both sides — it is one plan, so the union is
    ``{a, b, c}`` and the count is three, not four.
    """
    result = live_plan_ids(facts_ids=["a", "b"], process_ids=["b", "c"])

    assert isinstance(result, frozenset)
    assert result == frozenset({"a", "b", "c"})
    assert plan_count(["a", "b"], ["b", "c"]) == 3


def test_plan_alive_in_both_counts_once() -> None:
    """One plan working on both sides holds one slot, not two.

    This is the case the whole union exists for: a plan that executes
    *and* verifies is one plan, so the count must not become two and
    report the scheduler as over capacity while it is not.
    """
    result = live_plan_ids(facts_ids=["solo"], process_ids=["solo"])

    assert result == frozenset({"solo"})
    assert plan_count(["solo"], ["solo"]) == 1


def test_union_dedupes_repeated_ids_within_one_side() -> None:
    """The same plan listed twice on one side is still one plan."""
    result = live_plan_ids(facts_ids=["a", "a", "b"], process_ids=["b"])

    assert result == frozenset({"a", "b"})
    assert plan_count(["a", "a", "b"], ["b"]) == 2


# ---------------------------------------------------------------------------
# 2. Empty means zero
# ---------------------------------------------------------------------------


def test_empty_inputs_return_zero() -> None:
    """Nothing working on either side is an answer: an empty set and a zero."""
    result = live_plan_ids(facts_ids=[], process_ids=[])

    assert result == frozenset()
    assert plan_count([], []) == 0


def test_one_empty_side_still_counts_the_other() -> None:
    """A side with nothing on it does not swallow the side that has plans."""
    assert live_plan_ids(facts_ids=[], process_ids=["a"]) == frozenset({"a"})
    assert plan_count([], ["a"]) == 1
    assert live_plan_ids(facts_ids=["a"], process_ids=[]) == frozenset({"a"})
    assert plan_count(["a"], []) == 1


# ---------------------------------------------------------------------------
# 3. A blank id is not a plan
# ---------------------------------------------------------------------------


def test_blank_and_none_ids_ignored() -> None:
    """``None`` and the empty string name no plan, so they are not counted."""
    result = live_plan_ids(facts_ids=["", None, "a"], process_ids=[])

    assert result == frozenset({"a"})
    assert plan_count(["", None, "a"], []) == 1


def test_blank_ids_on_the_process_side_are_ignored_too() -> None:
    """The process side is cleaned the same way the facts side is."""
    result = live_plan_ids(facts_ids=[], process_ids=["", None, "a", "  "])

    assert result == frozenset({"a"})
    assert plan_count([], ["", None, "a", "  "]) == 1


def test_a_blank_id_does_not_erase_a_real_one() -> None:
    """Ignoring the blanks leaves the real plan standing."""
    result = live_plan_ids(facts_ids=["", None], process_ids=["a"])

    assert result == frozenset({"a"})
    assert plan_count(["", None], ["a"]) == 1


# ---------------------------------------------------------------------------
# 4. The module stands alone
# ---------------------------------------------------------------------------


def test_module_stands_alone() -> None:
    """The union reaches for no database, no clock, no ledger and no route."""
    source = Path(live_plans.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            imported.add(module)
            for alias in node.names:
                imported.add(f"{module}.{alias.name}")

    assert not imported & _FORBIDDEN_IMPORTS
    assert not any(name.startswith("routes") for name in imported)