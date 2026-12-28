"""The budget ladder folds the rungs that ask for the same number of seconds.

The defect this pins
--------------------
``budget_ladder`` returned a fixed triple — ``(base, max(base, heavy),
max(base, 2*heavy))`` — and the full-suite lane's own budget *is* the
heavy budget, so that lane's ladder was 1800 → 1800 → 3600.  The second
rung asked for exactly the number of seconds the first one had already
spent and been killed at: escalating into it bought a second wait, not a
bigger budget.

The contract now
----------------
The ladder is a **variable-length** sequence of strictly increasing
budgets.  The raw triple is generated exactly as before and the
adjacent rungs that ask for the same number of seconds are folded into
one, so:

* the full-suite lane escalates 1800 → 3600;
* a lane whose own budget differs from the heavy one keeps every rung
  (600 → 1800 → 3600, and 5 → 7 → 14), because each of those rungs is
  a different number of seconds.

What these tests hold in place
------------------------------
1. the full-suite lane's folded ladder;
2. the **property** that ties the new sequence to the old contract: the
   new sequence equals the old triple with its adjacent equal rungs
   folded away, it is strictly increasing, it has at least one rung,
   and its first and last rung are the old triple's first and last —
   so the folding narrows the rungs without moving the budgets;
3. that the upgrade loop maps a rung to its budget through the folded
   sequence and numbers the attempts from 1 — the same numbering the
   ``command_timed`` fact uses ("which attempt of the budget ladder it
   was"), so the two channels agree on what "attempt 2" means.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import agent as agent_module  # noqa: E402
import verify_budget  # noqa: E402
from agent import AutonomousAgent  # noqa: E402


# ---------------------------------------------------------------------------
# The old contract, computed independently
# ---------------------------------------------------------------------------


def _old_triple(command: str, env: Dict[str, str]) -> Tuple[int, int, int]:
    """The ladder before the folding, from the public contract.

    The light lane's budget is the command's own tier, the heavy budget
    is the heavy lane's, and the third rung was twice the heavy one.
    It is written out here rather than read off the implementation, so
    the property test compares two independent statements of the
    contract instead of the implementation with itself.
    """
    base = verify_budget.timeout_seconds(command, env)
    raw = env.get(verify_budget.HEAVY_TIMEOUT_ENV)
    try:
        heavy = int(str(raw).strip())
    except (TypeError, ValueError):
        heavy = verify_budget.DEFAULT_HEAVY_TIMEOUT_SEC
    if heavy <= 0:
        heavy = verify_budget.DEFAULT_HEAVY_TIMEOUT_SEC
    return (base, max(base, heavy), max(base, 2 * heavy))


def _folded(triple: Tuple[int, ...]) -> Tuple[int, ...]:
    """The triple with its adjacent equal rungs folded away."""
    rungs: List[int] = []
    for rung in triple:
        if not rungs or rungs[-1] != rung:
            rungs.append(rung)
    return tuple(rungs)


#: The commands and environments the property is checked against.  They
#: cover both lanes, both budget variables, a heavy budget below the
#: light one, and a command that is not pytest at all.
LADDER_CASES = (
    ("pytest tests/unit -q", {}),
    ("pytest tests/unit/test_x.py -q", {}),
    ("pytest tests/unit -q", {"PDT_CROSS_VERIFY_TIMEOUT_SEC": "5"}),
    (
        "pytest tests/unit/test_x.py -q",
        {
            "PDT_CROSS_VERIFY_TIMEOUT_SEC": "5",
            "PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC": "7",
        },
    ),
    (
        "pytest tests/unit -q",
        {
            "PDT_CROSS_VERIFY_TIMEOUT_SEC": "5",
            "PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC": "7",
        },
    ),
    (
        "pytest tests/unit/test_x.py -q",
        {
            "PDT_CROSS_VERIFY_TIMEOUT_SEC": "600",
            "PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC": "100",
        },
    ),
    ("cargo test", {}),
    ("", {}),
)


# ---------------------------------------------------------------------------
# The folded ladder
# ---------------------------------------------------------------------------


def test_heavy_lane_ladder_dedup():
    """The full-suite lane escalates 1800 → 3600.

    The rung that asked for 1800 seconds a second time is gone; the two
    budgets that were always there — the heavy budget and twice it —
    are both still there.
    """
    assert verify_budget.budget_ladder("pytest tests/unit -q", env={}) == (
        1800,
        3600,
    )


def test_light_lane_keeps_every_rung():
    """A lane whose own budget differs keeps all three of its rungs."""
    assert verify_budget.budget_ladder("pytest tests/unit/test_x.py -q", env={}) == (
        600,
        1800,
        3600,
    )


@pytest.mark.parametrize("command,env", LADDER_CASES)
def test_new_ladder_is_the_old_triple_folded(command, env):
    """The new sequence is the old triple with its equal neighbours folded.

    The folding narrows the rungs; it does not move a budget.  The first
    and the last rung are the old triple's first and last, every rung is
    strictly larger than the one before it, and there is always at least
    one rung to spend.
    """
    triple = _old_triple(command, env)
    expected = _folded(triple)

    ladder = verify_budget.budget_ladder(command, env)

    assert ladder == expected, (command, env, triple, ladder)
    assert len(ladder) >= 1, (command, env)
    assert ladder[0] == triple[0], (command, env, triple, ladder)
    assert ladder[-1] == triple[-1], (command, env, triple, ladder)
    for earlier, later in zip(ladder, ladder[1:]):
        assert earlier < later, (command, env, ladder)


def test_the_ladder_is_a_tuple_of_ints():
    """The shape stays a tuple of integers — a variable-length one."""
    ladder = verify_budget.budget_ladder("pytest tests/unit -q", env={})
    assert isinstance(ladder, tuple)
    assert all(isinstance(rung, int) for rung in ladder)


# ---------------------------------------------------------------------------
# The upgrade loop
# ---------------------------------------------------------------------------


class _ScriptExhausted(BaseException):
    """Raised when the runner is called more often than the script allows."""


class _RecordingLogger:
    """A logger that keeps every event it is handed."""

    def __init__(self) -> None:
        self.events: List[Dict[str, Any]] = []

    def _record(self, level: str, event: str, message: str, **kwargs: Any) -> None:
        self.events.append(
            {"level": level, "event": event, "message": message, **kwargs}
        )

    def info(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("info", event, message, **kwargs)

    def warning(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("warning", event, message, **kwargs)

    def error(self, event: str, message: str, **kwargs: Any) -> None:
        self._record("error", event, message, **kwargs)

    def event_names(self) -> List[str]:
        return [e["event"] for e in self.events]

    def events_named(self, name: str) -> List[Dict[str, Any]]:
        return [e for e in self.events if e["event"] == name]


class _StubTask:
    """The two fields ``_cross_verify_test_result`` reads off a task."""

    def __init__(self, commands: List[str], project_dir: Path) -> None:
        self.id = "task-budget-ladder-dedup"
        self.project_dir = str(project_dir)
        self.test_commands = list(commands)
        self.test_command = self.test_commands[0] if self.test_commands else ""

    def get_test_commands(self) -> List[str]:
        return list(self.test_commands)


def _make_agent(logger: Any, project_dir: Path) -> AutonomousAgent:
    """An ``AutonomousAgent`` with only the fields this method touches."""
    stub = object.__new__(AutonomousAgent)
    stub.logger = logger
    stub.project_dir = Path(project_dir)
    return stub


def _install_runner(
    monkeypatch: pytest.MonkeyPatch, script: List[Any]
) -> List[Dict[str, Any]]:
    """Replace ``agent.run_bounded`` with a scripted one."""
    calls: List[Dict[str, Any]] = []

    def _fake_run_bounded(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess:
        calls.append({"cmd": cmd, "timeout": kwargs.get("timeout")})
        if len(calls) > len(script):
            raise _ScriptExhausted(
                f"the runner was called {len(calls)} times but the script "
                f"only describes {len(script)} calls"
            )
        outcome = script[len(calls) - 1]
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(
                cmd=cmd, timeout=kwargs.get("timeout")
            )
        return subprocess.CompletedProcess(
            args=cmd, returncode=outcome, stdout="1 passed in 0.01s", stderr=""
        )

    monkeypatch.setattr(agent_module, "run_bounded", _fake_run_bounded)
    return calls


def test_upgrade_loop_maps_the_folded_sequence(monkeypatch, tmp_path):
    """The loop spends the folded rungs, in order, and numbers them from 1.

    The heavy lane's ladder is 1800 → 3600, so the first attempt runs
    with 1800 seconds and the second with 3600 — and the attempt
    numbers the events carry are 1 and 2, which is the numbering the
    ``command_timed`` fact uses for "which attempt of the budget ladder
    it was".
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, ["timeout", "timeout", "timeout"])

    logger = _RecordingLogger()
    agent = _make_agent(logger, tmp_path)
    task = _StubTask(["pytest tests/unit -q"], tmp_path)

    passed, reason = agent._cross_verify_test_result(
        task=task,
        ai_claimed_passed=True,
        ai_reason="",
        coder_response="",
    )

    assert passed is False
    assert reason.startswith("verifier_timeout:"), reason
    assert [call["timeout"] for call in calls] == [1800, 3600]
    assert len(calls) == 2, "the folded ladder has two rungs"

    reverifies = logger.events_named("test_cross_verify_reverify")
    assert len(reverifies) == 1, logger.event_names()
    assert reverifies[0]["data"]["attempt"] == 1
    assert reverifies[0]["data"]["timeout_used"] == 1800
    assert reverifies[0]["data"]["next_timeout"] == 3600

    inconclusive = logger.events_named("test_cross_verify_inconclusive")
    assert len(inconclusive) == 1, logger.event_names()
    assert inconclusive[0]["data"]["attempts"] == 2
    assert inconclusive[0]["data"]["budget_ladder"] == [1800, 3600]


def test_upgrade_loop_still_spends_three_rungs_when_the_budgets_differ(
    monkeypatch, tmp_path
):
    """A lane whose rungs differ keeps every one of them.

    The light lane's ladder is 600 → 1800 → 3600, so a timeout escalates
    through three budgets and the attempt numbers run 1, 2, 3.
    """
    monkeypatch.delenv("PDT_CROSS_VERIFY_TIMEOUT_SEC", raising=False)
    monkeypatch.delenv("PDT_CROSS_VERIFY_HEAVY_TIMEOUT_SEC", raising=False)
    calls = _install_runner(monkeypatch, ["timeout", "timeout", "timeout"])

    logger = _RecordingLogger()
    agent = _make_agent(logger, tmp_path)
    task = _StubTask(["pytest tests/unit/test_x.py -q"], tmp_path)

    agent._cross_verify_test_result(
        task=task,
        ai_claimed_passed=True,
        ai_reason="",
        coder_response="",
    )

    assert [call["timeout"] for call in calls] == [600, 1800, 3600]
    assert len(calls) == 3

    reverifies = logger.events_named("test_cross_verify_reverify")
    assert [entry["data"]["attempt"] for entry in reverifies] == [1, 2]
    assert [entry["data"]["next_timeout"] for entry in reverifies] == [1800, 3600]

    inconclusive = logger.events_named("test_cross_verify_inconclusive")
    assert inconclusive[0]["data"]["attempts"] == 3
