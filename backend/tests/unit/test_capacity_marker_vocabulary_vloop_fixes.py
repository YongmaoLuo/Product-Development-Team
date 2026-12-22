"""The capacity marker's vocabulary has ONE home.

The criterion this file pins
----------------------------
The capacity-park marker is written by one function
(``agent._stop_reason_for_quota_wait``) into the free-form
``reason_detail`` slot of ``tasks.json``.  A reader that recognises
fewer fields than the writer writes answers "this is not a capacity
fact" about a marker the product really produced — and two readers
that disagree give one plan two phases.

So the vocabulary has to be **one table**, and the table has to be the
**writer's** field set:

* the reader that decides "is this a capacity fact?" uses that table —
  no second, narrower list may exist anywhere;
* the table and the writer's field set have an empty bidirectional
  difference: nothing the writer writes is unknown to the reader, and
  the reader claims nothing the writer does not write;
* the whitelist the log/marker contract is checked against is the same
  vocabulary.

And the recognition set may only ever **widen**.  Narrowing it would
turn "unreadable" into "recoverable" — a marker the reader cannot
recognise is a fact it cannot use, never a fact it may revive a plan
on.  The last case in this file is the negative control: rolling the
table back to the old four-key list must take the wait-side
vocabulary away from BOTH readers at once.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, Dict, List, Set

import capacity_wait
import plan_status


#: The backend package's directory — ``<repo>/backend``.
_BACKEND_DIR = Path(__file__).resolve().parents[2]

#: The writer of the marker.
_AGENT_PY = _BACKEND_DIR / "agent.py"

#: The production route that answers a plan's phase.
_ROUTES_PLANS_PY = _BACKEND_DIR / "routes" / "plans.py"

#: The file that pins the marker/log whitelist.
_SECURITY_TEST_PY = (
    _BACKEND_DIR / "tests" / "integration" / "test_vloop_fixes_security.py"
)

#: The phase a parked plan reads as.
PARKED = "waiting_for_quota"

#: The phase every other shape reads as.
READY = "ready"

#: The keys the production table used to carry — the four that were
#: there before the writer grew a wait side.  They are the table's
#: floor: the recognition set may widen, never narrow.
OLD_PRODUCTION_KEYS = frozenset({
    "providers", "needs_manual_topup", "waited_sec", "at",
})

#: A marker that carries ONLY the wait side of the vocabulary: how long
#: the provider's room stays gone, whether that wait was measured at
#: all, and what each provider's meter said.  The writer really
#: produces markers like this, so a reader that does not know these
#: three words cannot recognise the product's own markers.
WAIT_SIDE_MARKER: Dict[str, Any] = {
    "wait_sec": 60.0,
    "wait_known": True,
    "readings": [{"provider": "deepseek", "exhausted": True}],
}


def _writer_field_set() -> Set[str]:
    """The keys the marker's writer really writes.

    Read out of the source rather than restated here: a copy of the
    vocabulary in this file would be a third list, and this file is
    about there being exactly one.
    """
    tree = ast.parse(_AGENT_PY.read_text(encoding="utf-8"))
    found: List[Set[str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not isinstance(node.value, ast.Dict):
            continue
        keys = {
            key.value
            for key in node.value.keys
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        }
        if {"providers", "needs_manual_topup", "waited_sec"} <= keys:
            found.append(keys)
    assert len(found) == 1, (
        f"the marker writer's field set is not uniquely identifiable: "
        f"{found!r}"
    )
    return found[0]


def _whitelist_field_set() -> Set[str]:
    """The keys the marker/log contract is checked against."""
    tree = ast.parse(_SECURITY_TEST_PY.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name)
            and target.id == "MARKER_KEY_WHITELIST"
            for target in node.targets
        ):
            continue
        return {
            element.value
            for element in ast.walk(node.value)
            if isinstance(element, ast.Constant)
            and isinstance(element.value, str)
        }
    raise AssertionError("MARKER_KEY_WHITELIST was not found")


def _tasks_payload(marker: Dict[str, Any]) -> Dict[str, Any]:
    """A ``tasks.json`` payload carrying ``marker`` as the writer does."""
    return {
        "tasks": [],
        "stop_reason": PARKED,
        "reason_detail": json.dumps(marker),
    }


def _parked_row() -> Dict[str, Any]:
    """The durable execution row of a plan that stopped for capacity."""
    return {"exec_status": PARKED, "stop_reason": PARKED}


# ---------------------------------------------------------------------------
# One table
# ---------------------------------------------------------------------------


def test_the_readers_key_table_is_the_writers_field_set() -> None:
    """The reader's key table IS the writer's field set.

    Not a subset, not a superset: the same set.  A reader that knows
    less than the writer writes says "not a capacity fact" about the
    product's own markers; a reader that knows more decides questions
    about fields nobody writes.
    """
    writer = _writer_field_set()

    assert set(capacity_wait.CAPACITY_MARKER_KEYS) == writer, (
        f"the reader's key table is not the writer's field set: "
        f"{sorted(set(capacity_wait.CAPACITY_MARKER_KEYS) - writer)} extra, "
        f"{sorted(writer - set(capacity_wait.CAPACITY_MARKER_KEYS))} missing"
    )


def test_the_recognition_set_only_widens() -> None:
    """The table keeps every key the production reader used to know.

    The set of markers the reader recognises may grow — that is what
    makes a marker the writer really produced readable.  It may not
    shrink: a key that drops out turns a capacity fact back into an
    unreadable detail.
    """
    assert OLD_PRODUCTION_KEYS <= set(capacity_wait.CAPACITY_MARKER_KEYS), (
        f"the recognition set narrowed: "
        f"{sorted(OLD_PRODUCTION_KEYS - set(capacity_wait.CAPACITY_MARKER_KEYS))}"
    )


def test_the_writer_and_the_whitelist_have_an_empty_bidirectional_difference() -> None:
    """The whitelist is the writer's vocabulary, not a near neighbour."""
    writer = _writer_field_set()
    whitelist = _whitelist_field_set()

    assert writer - whitelist == set(), (
        f"the writer writes keys the whitelist does not allow: "
        f"{sorted(writer - whitelist)}"
    )
    assert whitelist - writer == set(), (
        f"the whitelist allows keys the writer never writes: "
        f"{sorted(whitelist - writer)}"
    )


# ---------------------------------------------------------------------------
# One reader
# ---------------------------------------------------------------------------


def test_plan_status_holds_no_second_key_table() -> None:
    """``plan_status`` does not keep its own list of the vocabulary.

    The list is a copy of a list, and a copy is free to drift.  The
    reader has to ask the module that owns the vocabulary.
    """
    tree = ast.parse(
        (_BACKEND_DIR / "plan_status.py").read_text(encoding="utf-8"),
    )
    literals: List[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(target, ast.Name)
            and target.id == "_CAPACITY_MARKER_KEYS"
            for target in node.targets
        ):
            continue
        if isinstance(node.value, (ast.Set, ast.List, ast.Tuple)):
            literals.append(ast.unparse(node.value))
        if isinstance(node.value, ast.Call):
            args = node.value.args
            if args and isinstance(args[0], (ast.Set, ast.List, ast.Tuple)):
                literals.append(ast.unparse(args[0]))
    assert not literals, (
        f"plan_status keeps its own copy of the capacity vocabulary: "
        f"{literals!r}"
    )


def test_plan_status_reads_the_one_key_table() -> None:
    """The phase table and the marker table are the same table."""
    assert set(plan_status._CAPACITY_MARKER_KEYS) == set(
        capacity_wait.CAPACITY_MARKER_KEYS,
    ), (
        f"two different key tables: reader="
        f"{sorted(capacity_wait.CAPACITY_MARKER_KEYS)} plan_status="
        f"{sorted(plan_status._CAPACITY_MARKER_KEYS)}"
    )


# ---------------------------------------------------------------------------
# The wait-side vocabulary is a capacity fact
# ---------------------------------------------------------------------------


def test_a_wait_side_only_marker_is_a_capacity_fact() -> None:
    """A marker carrying only the wait side is a capacity fact.

    The writer really produces such markers, so a reader that answers
    "not a capacity fact" about them is answering about a marker the
    product never wrote.
    """
    payload = _tasks_payload(WAIT_SIDE_MARKER)

    marker = capacity_wait.parse_capacity_marker(payload)
    assert marker is not None, (
        "a marker the writer really produced reads as 'not a capacity fact'"
    )
    assert marker.get("wait_known") is True, f"got {marker!r}"

    assert plan_status._capacity_marker(payload) is True, (
        "the phase reader does not recognise the wait-side vocabulary"
    )


def test_both_readers_derive_the_same_phase_for_a_wait_side_only_marker() -> None:
    """The production rule and the phase reader answer the same.

    Two readers that disagree give one plan two phases — and the plan
    is one plan.
    """
    payload = _tasks_payload(WAIT_SIDE_MARKER)
    row = _parked_row()

    production = plan_status.derive_phase_from_rows([], row, payload)
    phase_reader = plan_status.derive_phase("", row, payload)

    assert production.phase == PARKED, f"got {production!r}"
    assert phase_reader.phase == production.phase, (
        f"the two readers disagree: {production!r} vs {phase_reader!r}"
    )


def test_the_production_route_derives_the_phase_with_the_one_rule() -> None:
    """The route's phase is the rule that reads the one table.

    ``routes.plans.derive_phase`` is an alias of
    ``plan_status.derive_phase_from_rows``; a route that grew its own
    rule would give the plan a second answer.
    """
    tree = ast.parse(_ROUTES_PLANS_PY.read_text(encoding="utf-8"))
    bound = None
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(
            isinstance(target, ast.Name) and target.id == "derive_phase"
            for target in node.targets
        ):
            bound = node.value
    assert isinstance(bound, ast.Name), f"the route binds {bound!r}"
    assert bound.id == "derive_phase_from_rows", (
        f"the route derives the phase with {bound.id!r}, not with the one "
        f"rule that reads the one table"
    )


# ---------------------------------------------------------------------------
# The negative control
# ---------------------------------------------------------------------------


def test_narrowing_the_key_table_narrows_both_readers_at_once(
    monkeypatch: Any,
) -> None:
    """Rolling the table back takes the vocabulary away from BOTH readers.

    This is the negative control for the whole fix: it shows the table
    is what carries the answer.  Narrow it, and the wait-side
    vocabulary stops being a capacity fact — for the production reader
    AND for the phase reader, in the same breath.  A reader that kept
    its own copy would still answer "yes" here, and that is exactly
    the defect this round closes.
    """
    monkeypatch.setattr(
        capacity_wait, "CAPACITY_MARKER_KEYS", OLD_PRODUCTION_KEYS,
    )
    payload = _tasks_payload(WAIT_SIDE_MARKER)

    assert capacity_wait.parse_capacity_marker(payload) is None, (
        "the narrowed table still recognises the wait-side vocabulary"
    )
    assert plan_status._capacity_marker(payload) is False, (
        "the phase reader kept its own copy of the vocabulary: it still "
        "recognises a marker the production reader does not"
    )
