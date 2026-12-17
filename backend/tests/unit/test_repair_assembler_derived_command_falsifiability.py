"""The plan's own command must be red before it can judge a repair.

Why this file exists
--------------------
A repair task's ``test_command`` is the criterion the completion gate
re-runs.  A command that already exits 0 *before* the repair runs cannot
tell a correct fix from no change at all, so shipping it makes the
verdict vacuous — the failure mode behind an earlier plan's 142
empty-diff commits.

The generator has always asked that question.  Its model-written
command and the two commands it derives from ``verification_plan.json``
all go through the RED probe before they are stamped.

The **assembler** — the code path production repair assembly actually
runs — did not.  It resolved the plan's ``evidence_command`` with a
*shape* check (:func:`test_command_quality.inspect_command`) and
stamped it verbatim, so a command that was already green reached the
completion gate unchecked.  That is not a second opinion about the same
rule; it is the same rule with one of its doors left open.  The two
implementations are now one
(:func:`repair_generator._passes_falsifiability_probe`), and this file
pins the assembler's half of it.

What is pinned here
-------------------
* a green plan-derived command is discarded, and the resolution falls
  through to the next source and ends at the assembler's own labelling;
* a red plan-derived command is adopted, byte for byte;
* the probe is asked in the task's *own* workspace — the directory the
  repair runs in — because that is the tree the verdict is measured
  against;
* an unusable probe scope fails closed (the command is discarded), and
  the kill switch means the probe is never asked at all;
* a structurally broken command is still caught by the shape check,
  before the probe is consulted.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import repair_generator as rg  # noqa: E402
from repair_generator import RepairTaskAssembler  # noqa: E402


#: The plan author's own command, shaped like a real one.  It passes the
#: shape check, so the RED probe is the only thing that can reject it.
PLAN_COMMAND = "pytest -q tests/test_vp.py"

#: Structurally broken by construction: the chain ends in ``tee``, so a
#: failing run reports success.  The shape check catches this one
#: before the probe is ever consulted.
BROKEN_COMMAND = "pytest -q tests/test_api.py | tee out.log"

#: The probe's two answers.  ``check_falsifiable`` returns
#: ``(ok, detail)``; ``ok=False`` means "already exits 0 before the work
#: is done", ``ok=True`` means "fails as it should".
GREEN = (False, "already exits 0 before the work is done")
RED = (True, "fails as required before the work (exit 1)")


class _Probe:
    """A ``check_falsifiable`` double: one answer, and a record of the calls.

    The record matters twice over.  A test that only checks the outcome
    cannot tell "the probe rejected the command" from "the probe was
    never asked and the command went away for some other reason" — and
    the second reading would pass a test whose subject is the probe.
    The recorded ``cwd`` pins *where* the probe was asked, which is the
    other half of the contract: a command's verdict is only meaningful
    relative to the tree it ran against.
    """

    def __init__(self, answer: Tuple[bool, str]):
        self.answer = answer
        self.calls: List[Tuple[str, Optional[str]]] = []

    def __call__(self, command: str, **kwargs) -> Tuple[bool, str]:
        self.calls.append((command, kwargs.get("cwd")))
        return self.answer


def _workspace(base: Path) -> Path:
    """A usable workspace: an existing directory outside the backend tree."""
    workspace = base / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _plan(tmp_path: Path, vps: List[Dict[str, Any]]) -> Path:
    """Write a ``verification_plan.json`` and return its path."""
    plan_dir = tmp_path / "plans" / "P-1"
    plan_dir.mkdir(parents=True, exist_ok=True)
    plan_path = plan_dir / "verification_plan.json"
    plan_path.write_text(
        json.dumps({"verification_points": vps}), encoding="utf-8",
    )
    return plan_path


def _assembler(
    workspace: Optional[Path],
    commands: Dict[str, str],
    plan_path: Optional[Path] = None,
) -> RepairTaskAssembler:
    """An assembler over one failed VP, with the plan's own command."""
    return RepairTaskAssembler(
        round_number=1,
        failed_vps=[{
            "id": "VP-011",
            "title": "VP-011 failed",
            "actual_result": "assertion failed",
            "evidence": "see logs",
        }],
        vp_test_commands=commands,
        plan_path=str(plan_path) if plan_path else None,
        project_dir=str(workspace) if workspace else None,
    )


def _content(workspace: Optional[Path] = None) -> Dict[str, Any]:
    """One repair content row, shaped like the generator's output.

    The generator stamps the workspace onto every row it produces
    (:meth:`RepairTaskGenerator.generate_repair_contents`), so that is
    the shape production assembly actually sees.
    """
    content: Dict[str, Any] = {
        "failed_vp_id": "VP-011",
        "title": "修复 VP-011",
        "description": "d",
        "files_to_modify": ["src/app.rs"],
    }
    if workspace is not None:
        content["project_dir"] = str(workspace)
    return content


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def test_a_green_plan_command_is_discarded(tmp_path, monkeypatch, capsys):
    """The assembler's plan-derived command must be red before it is stamped.

    The command comes from the plan, so it can be green before the
    repair starts.  Shipping it makes the completion verdict vacuous:
    the gate goes green on a tree nobody touched.  A rejection reads as
    "this source had nothing to offer", so resolution continues to the
    next source instead of stopping on a vacuous command.
    """
    probe = _Probe(GREEN)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    workspace = _workspace(tmp_path)
    assembler = _assembler(workspace, {"VP-011": PLAN_COMMAND})

    tasks = assembler.assemble([_content(workspace)])

    assert probe.calls == [(PLAN_COMMAND, str(workspace))], (
        "the plan's command must be probed, in the task's own workspace"
    )
    assert len(tasks) == 1, "the repair must still be dispatched"
    assert tasks[0]["test_command"] == ""
    assert assembler.test_command_sources["repair-01"] == "missing"
    assert assembler.unverifiable_no_test_command == 1
    out = capsys.readouterr().out
    assert "Discarding vacuous derived test_command from vp VP-011" in out
    assert "it already passes before the repair" in out


def test_a_red_plan_command_is_adopted(tmp_path, monkeypatch):
    """The counterweight: a probe that says "fails as it should" is kept.

    The assembler's behaviour is otherwise unchanged — same command
    string, same ``source`` — so a plan whose commands are sound still
    gets a criterion, and a probe that rejected everything would make
    every repair of a declarative plan unverifiable.
    """
    probe = _Probe(RED)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    workspace = _workspace(tmp_path)
    assembler = _assembler(workspace, {"VP-011": PLAN_COMMAND})

    tasks = assembler.assemble([_content(workspace)])

    assert probe.calls == [(PLAN_COMMAND, str(workspace))]
    assert tasks[0]["test_command"] == PLAN_COMMAND
    assert assembler.test_command_sources["repair-01"] == "vp"
    assert assembler.unverifiable_no_test_command == 0


def test_a_discarded_plan_command_falls_through_to_the_next_source(
    tmp_path, monkeypatch,
):
    """A vacuous command is not a dead end — the next source is tried.

    The rejection reads as "this source had nothing", so resolution
    continues: an ``api_test`` point still gets its replay command, and
    the task keeps an objective criterion instead of degrading to the
    adversarial second pass.
    """
    probe = _Probe(GREEN)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    workspace = _workspace(tmp_path)
    plan_path = _plan(tmp_path, [{
        "id": "VP-011",
        "verification_method": "api_test",
        "request": "GET /api/health",
        "assertions": ["status == 200"],
    }])
    assembler = _assembler(workspace, {"VP-011": PLAN_COMMAND}, plan_path)

    tasks = assembler.assemble([_content(workspace)])

    assert probe.calls == [(PLAN_COMMAND, str(workspace))]
    assert tasks[0]["test_command"] != PLAN_COMMAND
    assert "verification_api_runner" in tasks[0]["test_command"]
    assert assembler.test_command_sources["repair-01"] == "api_replay"
    assert assembler.unverifiable_no_test_command == 0


# ---------------------------------------------------------------------------
# Where the probe runs
# ---------------------------------------------------------------------------


def test_the_probe_runs_in_the_workspace_the_task_is_stamped_with(
    tmp_path, monkeypatch,
):
    """The probe's directory and the task's ``project_dir`` are one place.

    A command's verdict is only meaningful relative to the tree it ran
    against: the same command can be red in one workspace and green in
    another.  The assembler resolves the workspace the same way it
    stamps it, so the two cannot disagree.
    """
    probe = _Probe(RED)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    assembler_workspace = _workspace(tmp_path / "assembler")
    task_workspace = _workspace(tmp_path / "task")
    assembler = _assembler(
        assembler_workspace, {"VP-011": PLAN_COMMAND},
    )

    tasks = assembler.assemble([_content(task_workspace)])

    assert probe.calls == [(PLAN_COMMAND, str(task_workspace))]
    assert tasks[0]["project_dir"] == str(task_workspace)


# ---------------------------------------------------------------------------
# The edges
# ---------------------------------------------------------------------------


def test_an_unusable_probe_scope_discards_the_command(tmp_path):
    """No workspace to probe in -> nothing was proved -> fail closed.

    The real probe is used here on purpose: an unusable scope (no
    declared directory) must refuse to run the command at all, and a
    refusal is a rejection.  "Cannot prove it is red" is not "it is
    red".
    """
    assembler = _assembler(None, {"VP-011": PLAN_COMMAND})

    tasks = assembler.assemble([_content(None)])

    assert len(tasks) == 1
    assert tasks[0]["test_command"] == ""
    assert assembler.test_command_sources["repair-01"] == "missing"
    assert assembler.unverifiable_no_test_command == 1


def test_the_kill_switch_means_the_probe_is_never_asked(
    tmp_path, monkeypatch,
):
    """``PDT_DISABLE_FALSIFIABILITY_PROBE`` turns the probe off, not the rule.

    An operator debugging generation in an environment where the project
    cannot execute needs a way out that is not "edit the code".  With
    the switch on the probe is not merely overridden — it is never run,
    so the plan's command comes through untouched.
    """
    monkeypatch.setenv(RepairTaskAssembler.FALSIFIABILITY_PROBE_ENV, "1")
    probe = _Probe(GREEN)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    workspace = _workspace(tmp_path)
    assembler = _assembler(workspace, {"VP-011": PLAN_COMMAND})

    tasks = assembler.assemble([_content(workspace)])

    assert probe.calls == [], "the kill switch must skip the probe entirely"
    assert tasks[0]["test_command"] == PLAN_COMMAND
    assert assembler.test_command_sources["repair-01"] == "vp"


def test_a_structurally_broken_plan_command_never_reaches_the_probe(
    tmp_path, monkeypatch,
):
    """The shape check still comes first.

    A command that can only report success is refused before anything is
    executed: the probe would answer "it is red" for a command that can
    never fail, and the reason it is refused is not the reason the
    probe refuses.
    """
    probe = _Probe(RED)
    monkeypatch.setattr(rg, "check_falsifiable", probe)
    workspace = _workspace(tmp_path)
    assembler = _assembler(workspace, {"VP-011": BROKEN_COMMAND})

    tasks = assembler.assemble([_content(workspace)])

    assert probe.calls == [], "a shape rejection happens before the probe"
    assert tasks[0]["test_command"] == ""
    assert assembler.test_command_sources["repair-01"] == "missing"
