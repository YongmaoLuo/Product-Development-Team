"""The contract the derived repair commands answer to.

Why this file exists
--------------------
``test_repair_command_gate.py`` used to pin the *opposite* contract:
that the RED probe stays off the derived paths, so a command derived
from ``verification_plan.json`` was never executed. It asserted that
with ``calls == []``.

That contract is gone. A derived command was written *before* the
repair, so it may already be green on the tree the repair will be
judged against -- and a green criterion cannot tell a correct fix from
no change at all. The probe now runs on every source, the model's own
command included, and a derived command that already passes is
discarded exactly like a structurally broken one: resolution continues
to the next source and ends at ``missing``.

A test file that pins a contract nobody holds any more is worse than
no file at all: it goes red at some unrelated moment and reads like a
regression in whatever changed that day. So the old assertion is
deleted, and the new one is pinned here -- in a file whose whole
subject is the probe on the derived paths, and whose command line is
the authority for that contract.

What is pinned here
-------------------
* a green derived ``vp`` command is discarded, and the resolution ends
  at ``missing``;
* a red derived ``vp`` command is adopted, byte for byte;
* the old file no longer asserts the inverted contract -- neither the
  function that carried it nor its ``calls == []`` assertion.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import repair_generator as rg  # noqa: E402
from repair_generator import RepairTaskGenerator  # noqa: E402


#: The file that used to pin the inverted contract. Read as text: the
#: point of the assertion is what the file *says*, not what it runs.
GATE = Path(__file__).resolve().parent / "test_repair_command_gate.py"

#: A structurally sound command, the kind a plan author writes. It
#: passes the shape check, so the probe is the only thing that can
#: reject it -- which is what makes this file's subject reachable.
_HEALTHY_COMMAND = "pytest -q tests/test_api.py"

#: The probe's two answers. ``check_falsifiable`` returns
#: ``(ok, detail)``; ``ok=False`` means "already exits 0 before the
#: repair", ``ok=True`` means "fails as it should".
_GREEN = (False, "already green")
_RED = (True, "fails as it should")


class _Probe:
    """A ``check_falsifiable`` double: one answer, and a record of the calls.

    The record matters. A test that only checks the outcome cannot tell
    "the probe rejected the command" from "the probe was never asked and
    the command went away for some other reason" -- and the second
    reading would pass a test whose subject is the probe.
    """

    def __init__(self, answer: Tuple[bool, str]):
        self.answer = answer
        self.calls: List[str] = []

    def __call__(self, command: str, **kwargs) -> Tuple[bool, str]:
        self.calls.append(command)
        return self.answer


class _ExplodingCodingTool:
    """Any call is a failure -- the resolver must not reach for the model."""

    def query_json(self, prompt: str, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the resolver must not call the model")


def _generator(
    tmp_path: Path,
    coding_tool: Any,
    plan_points: List[Dict[str, Any]] = (),
) -> RepairTaskGenerator:
    """The gate file's own generator, pattern for pattern.

    A plan directory holding a ``verification_plan.json`` and an empty
    project directory: the derived command comes from the evidence, so
    the plan file is empty on purpose.
    """
    plan_dir = tmp_path / "plans" / "P-1"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification_plan.json").write_text(
        json.dumps({"verification_points": list(plan_points)}),
        encoding="utf-8",
    )
    return RepairTaskGenerator(
        coding_tool=coding_tool,
        plan_dir=plan_dir,
        project_dir=project_dir,
    )


def _resolve(gen, task, evidence):
    return gen._resolve_repair_test_command(task, evidence)


def _evidence() -> List[Dict[str, Any]]:
    """One failed verification point carrying the plan author's command."""
    return [{
        "id": "VP-007",
        "vp_id": "VP-007",
        "test_command": _HEALTHY_COMMAND,
        "actual_result": "3 failed",
        "evidence": "pytest output",
    }]


def test_a_green_derived_vp_command_is_discarded_by_the_probe(
    tmp_path, monkeypatch, capsys,
):
    """A derived command that already passes must not become the criterion.

    The command comes from the plan, so it can be green before the
    repair starts. Shipping it makes the completion verdict vacuous:
    the gate goes green on a tree nobody touched. The rejection reads
    as "this source had nothing", so resolution continues and ends at
    ``missing``.
    """
    probe = _Probe(_GREEN)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    gen = _generator(tmp_path, _ExplodingCodingTool())

    assert _resolve(gen, {"vp_id": "VP-007"}, _evidence()) == ("", "missing")
    # One call: the second derivation reuses the memoised answer.
    assert probe.calls == [_HEALTHY_COMMAND], "the derived command must be probed"
    assert "Discarding vacuous derived test_command" in capsys.readouterr().out


def test_a_red_derived_vp_command_is_adopted(tmp_path, monkeypatch):
    """The counterweight: a probe that says "fails as it should" is kept.

    The derived path's behaviour is otherwise unchanged -- same command
    string, same ``source`` -- so a plan whose commands are sound still
    gets a criterion, and a probe that rejected everything would make
    every repair of a declarative plan unverifiable.
    """
    probe = _Probe(_RED)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    gen = _generator(tmp_path, _ExplodingCodingTool())

    assert _resolve(gen, {"vp_id": "VP-007"}, _evidence()) == (
        _HEALTHY_COMMAND, "vp",
    )
    assert probe.calls == [_HEALTHY_COMMAND], "the derived command must be probed"


def test_the_old_skip_probe_assertion_is_gone():
    """The inverted contract must leave the gate file, not just fail.

    Deleting the assertion is the point; a file that still says "a
    derived command must not be executed" is a file that will go red the
    next time somebody reads it as a specification.
    """
    text = GATE.read_text(encoding="utf-8")

    assert "def test_the_red_probe_stays_off_the_derived_paths(" not in text
    assert "calls == []" not in text
