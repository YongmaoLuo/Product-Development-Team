"""A derived repair command must still be red before the repair.

Why this file exists
--------------------
``_resolve_repair_test_command`` has three sources for a repair task's
criterion: the model's own command (``llm``), the verification point's
own command (``vp``), and the round's only evidence command
(``single_evidence``). The RED probe — "does this command fail on the
tree as it stands?" — ran on the first and only the first.

That left a hole. A derived command comes from ``verification_plan.json``:
the plan author's own words, written *before* the repair. Nothing stops
that command from already being green when the round runs — a case an
earlier round already fixed, a command that exercises something the round
never touched, a file-level command whose failing part is elsewhere. Such
a command cannot tell a correct repair from no change at all: the
completion gate would report success on a tree nobody touched, which is
the vacuous-verdict failure mode behind an earlier plan's 142 empty-diff
commits.

So the probe now runs on the derived paths too. A rejection reads as
"this source had nothing to offer" — not as a third outcome — so
resolution continues to the next source and ends at ``missing``, where
the assembler's own labelling takes over. The escape hatch
(``PDT_DISABLE_FALSIFIABILITY_PROBE``) and the "a timeout counts as
passing" semantics are unchanged.

What is pinned here
-------------------
* a green derived ``vp`` command is discarded (and the probe really ran);
* a red derived ``vp`` command is adopted;
* the same pair on the ``single_evidence`` path;
* the kill switch still applies to the derived paths.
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


#: The case that failed this round. A derived command has to select it,
#: or the narrowing rule drops it before the probe ever sees it — and the
#: probe would then never get to answer the question this file is about.
CASE_ID = "backend/tests/a.py::test_b"

#: A derived command that selects the failed case. It survives the
#: narrowing half of the rule and the shape check, so the RED probe is
#: the only thing that can reject it.
DERIVED = "pytest backend/tests/a.py::test_b -q"

#: What the probe answered. ``check_falsifiable`` returns
#: ``(ok, detail)``; ``ok=False`` means "already exits 0 before the work
#: is done".
GREEN = (False, "already exits 0 before the work is done")
RED = (True, "exits 1 as it should")


class _Probe:
    """A ``check_falsifiable`` double: one answer, and a record of the calls.

    The record matters. A test that only checks the outcome cannot tell
    "the probe rejected the command" from "the probe was never asked and
    the command went away for some other reason" — and the second reading
    would pass a test whose subject is the probe.
    """

    def __init__(self, answer: Tuple[bool, str]):
        self.answer = answer
        self.calls: List[str] = []

    def __call__(self, command: str, **kwargs) -> Tuple[bool, str]:
        self.calls.append(command)
        return self.answer


class _UnusableTool:
    """Any call is a failure — the resolver must not reach for the model."""

    def query_json(self, prompt: str, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the resolver must not call the model")


def _generator(tmp_path: Path) -> RepairTaskGenerator:
    plan_dir = tmp_path / "plans" / "P-1"
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "verification_plan.json").write_text(
        json.dumps({"verification_points": []}), encoding="utf-8",
    )
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    return RepairTaskGenerator(
        coding_tool=_UnusableTool(),
        plan_dir=plan_dir,
        project_dir=project_dir,
    )


def _evidence() -> List[Dict[str, Any]]:
    """One failed verification point whose command selects the failed case.

    The shape is the runner's own: the verdict's message, the captured
    output on its own lines (which is where pytest's short summary, and
    with it the node id, lives), and the point's declared command.
    """
    return [{
        "id": "VP-007",
        "vp_id": "VP-007",
        "test_command": DERIVED,
        "actual_result": "AssertionError: assert 1 == 2",
        "evidence": f"stdout:\nFAILED {CASE_ID} - AssertionError: assert 1 == 2\n",
    }]


def test_a_green_derived_vp_command_is_discarded(tmp_path, monkeypatch, capsys):
    """The ``vp`` derivation must not ship a command that already passes.

    The command comes from the plan, so it can be green before the repair
    starts. Shipping it makes the completion verdict vacuous: the gate
    goes green on a tree nobody touched. The rejection reads as "this
    source had nothing", so resolution continues and ends at ``missing``.
    """
    probe = _Probe(GREEN)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    gen = _generator(tmp_path)

    command, source = gen._resolve_repair_test_command(
        {"vp_id": "VP-007"}, _evidence(),
    )

    assert probe.calls == [DERIVED], "the derived command must be probed"
    assert (command, source) == ("", "missing")
    assert "Discarding vacuous derived test_command" in capsys.readouterr().out


def test_a_red_derived_vp_command_is_adopted(tmp_path, monkeypatch):
    """The counterweight: a probe that says "fails as it should" is kept.

    The derived path's behaviour is otherwise unchanged — same command
    string, same ``source`` — so a plan whose commands are sound still
    gets a criterion, and a probe that rejected everything would make
    every repair of a declarative plan unverifiable.
    """
    probe = _Probe(RED)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    gen = _generator(tmp_path)

    command, source = gen._resolve_repair_test_command(
        {"vp_id": "VP-007"}, _evidence(),
    )

    assert probe.calls == [DERIVED]
    assert (command, source) == (DERIVED, "vp")


def test_a_green_single_evidence_command_is_discarded(tmp_path, monkeypatch, capsys):
    """The same rule on the second derivation.

    It fires when the task names no ``vp_id``, so the round's only usable
    evidence command is the candidate — and that candidate is no more
    trustworthy than the plan author's.
    """
    probe = _Probe(GREEN)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    gen = _generator(tmp_path)

    command, source = gen._resolve_repair_test_command({}, _evidence())

    assert probe.calls == [DERIVED], "the derived command must be probed"
    assert (command, source) == ("", "missing")
    assert "Discarding vacuous derived test_command" in capsys.readouterr().out


def test_a_red_single_evidence_command_is_adopted(tmp_path, monkeypatch):
    """A red derived command on the ``single_evidence`` path is kept."""
    probe = _Probe(RED)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    gen = _generator(tmp_path)

    command, source = gen._resolve_repair_test_command({}, _evidence())

    assert probe.calls == [DERIVED]
    assert (command, source) == (DERIVED, "single_evidence")


def test_the_probe_kill_switch_still_applies_to_derived_commands(
    tmp_path, monkeypatch,
):
    """``PDT_DISABLE_FALSIFIABILITY_PROBE`` still turns the probe off.

    An operator debugging generation in an environment where the project
    cannot execute needs a way out that is not "edit the code". With the
    switch on, the probe is not merely overridden — it is never run, so
    the derived commands come through untouched.
    """
    monkeypatch.setenv(RepairTaskGenerator.FALSIFIABILITY_PROBE_ENV, "1")
    probe = _Probe(GREEN)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    gen = _generator(tmp_path)

    assert gen._resolve_repair_test_command(
        {"vp_id": "VP-007"}, _evidence(),
    ) == (DERIVED, "vp")
    assert gen._resolve_repair_test_command({}, _evidence()) == (
        DERIVED, "single_evidence",
    )
    assert probe.calls == [], "the kill switch must skip the probe entirely"
