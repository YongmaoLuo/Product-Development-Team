"""A round without a judgment half must not be judged ``passed``.

2026-12-09, production incident.  A verification round finished with a
report that said ``FAILED`` — 89 verification points, 86 PASSED /
1 FAILED / 2 deferred, with ``overall_status`` and ``final_verdict``
both reading ``FAILED`` — and the backend judged the round **passed**.
The plan was closed as ``completed``.  Five minutes later the repair
that came to write the failure was refused with ``STALE_EPOCH``: the
generation had been retired by that very "passed".

The cause was a one-line fallback.  The round runner sends **only the
report** (the judgment is the parent's job — see
:func:`verification_worker.round_runner`), so the payload the parent
receives carries no ``status`` at all, and the old code read "the child
said nothing" as "passed" whenever the child exited ``0``.

What this file pins:

* a payload that carries a **judgment half** is taken as it is — the
  judgment's own vocabulary (``passed`` / ``loop_stopped`` /
  ``verification_failed``) is not remapped;
* a **judgment half that carries no verdict** is not a pass either: it
  says nothing, so the report's verdict decides, and if the report says
  nothing either the round failed;
* a payload with **no judgment half** is judged by the verdict its
  report carries, in the framework's own key order (``final_verdict``
  → ``overall_status`` → ``verdict`` → ``status``);
* the incident's own shape — a report that says ``FAILED`` — is
  **failed**, both as the fact row's payload and as the report the
  fact carries;
* ``PARTIAL`` is **failed**: it is not a pass, and the chain must not
  close the plan on it;
* a report that carries **no verdict at all** is **failed**, and it
  says so (``verification_report_without_verdict``): no verdict is not
  a pass;
* a child that exited non-zero is still failed, with the stop reason
  it already had.

The last group of tests enters through the **production entry** —
:func:`routes.verification.reap_verification_round`, the parent's half
that writes the round's ending — so "the round was judged failed" is
checked where the plan's ending is actually written, not only inside
the helper.

Hermeticity
------------
Everything lives inside ``tmp_path``: the fact file is written there
and read by the real fact pump.  No process is spawned — the reaper's
child is a fake.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: ``verification_loop`` imports it and ``server`` imports
# back, so importing the inner one first trips the cycle.
import server as server_mod  # noqa: E402
from routes import verification as routes_verification  # noqa: E402


#: The plan this file judges rounds for.
PLAN_ID = "20261209-round-fallback"


#: The verdict the incident's report carried: FAILED, twice over.
FAILED_REPORT_BODY: Dict[str, Any] = {
    "overall_status": "FAILED",
    "final_verdict": "FAILED",
    "summary": (
        "89 verification points: 86 PASSED, 1 FAILED, 2 deferred"
    ),
    "verification_results": [],
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _judge(payload: Optional[Dict[str, Any]], exit_code: Optional[int]):
    """Judge a round's payload — the helper under test."""
    return routes_verification._judge_round(payload, exit_code=exit_code)


class _FakeProcess:
    """A child that has already exited, cleanly."""

    def __init__(self, exit_code: int = 0) -> None:
        self._exit_code = exit_code

    def poll(self) -> int:
        return self._exit_code


def _write_fact(plan_dir: Path, payload: Dict[str, Any], *, seq: int = 5124):
    """Write one round-report fact — the incident's own shape."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    row = {
        "epoch": 1,
        "seq": seq,
        "kind": "verification_round_report",
        "plan_id": PLAN_ID,
        "round": 1,
        "report": payload,
        "ts": "2026-12-09T10:55:48Z",
    }
    facts_path = plan_dir / "executor_facts.jsonl"
    with facts_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return facts_path


def _reap(
    tmp_path: Path,
    monkeypatch: Any,
    *,
    exit_code: int = 0,
) -> Dict[str, Any]:
    """Reap a round through the production entry, with a real fact pump.

    Everything but the child process is the real thing: the fact file is
    read by the real pump, and the ending the parent would write is
    captured instead of written.
    """
    plan_dir = tmp_path / "plan"
    written: Dict[str, Any] = {"terminal": [], "stage": []}

    def _fake_terminal(plan_id: str, status: str, stop_reason: str, **kwargs):
        written["terminal"].append(
            {
                "plan_id": plan_id,
                "status": status,
                "stop_reason": stop_reason,
                "kwargs": kwargs,
            }
        )

    def _fake_finish(*args: Any, **kwargs: Any) -> None:
        written["stage"].append(kwargs)

    monkeypatch.setattr(
        server_mod, "_process_of",
        lambda state: _FakeProcess(exit_code),
    )
    monkeypatch.setattr(server_mod, "_plan_dir", lambda plan_id: plan_dir)
    monkeypatch.setattr(
        server_mod, "_verification_worker_handle", lambda plan_id: None,
    )
    monkeypatch.setattr(
        server_mod, "_round_is_invalidated", lambda plan_id, token: False,
    )
    monkeypatch.setattr(
        server_mod, "_persist_verification_terminal", _fake_terminal,
    )
    monkeypatch.setattr(
        server_mod, "_clear_verification_handle", lambda plan_id: None,
    )
    monkeypatch.setattr(
        server_mod, "_release_verification_connection", lambda plan_id: None,
    )
    monkeypatch.setattr(
        routes_verification, "_routing_last_applied_seq",
        lambda plan_id: None, raising=False,
    )
    monkeypatch.setattr(
        routes_verification, "finish_verification_stage", _fake_finish,
    )

    outcome = routes_verification.reap_verification_round(
        PLAN_ID, {"epoch": 1, "token": "token-1"},
    )
    return {"outcome": outcome, "written": written}


# ---------------------------------------------------------------------------
# The judgment half — taken as it is
# ---------------------------------------------------------------------------


def test_an_explicit_passed_judgment_is_taken_as_it_is():
    """``judgment`` says passed: the round is passed."""
    outcome = _judge(
        {
            "report": {"overall_status": "PASSED"},
            "judgment": {"status": "passed", "stop_reason": None},
        },
        exit_code=0,
    )

    assert outcome["status"] == "passed", (
        "a judgment half that says passed is the round's verdict; got %r"
        % (outcome["status"],)
    )


def test_an_explicit_failed_judgment_is_taken_as_it_is():
    """``judgment`` says failed: the round is failed, with its reason."""
    outcome = _judge(
        {
            "report": {"overall_status": "PASSED"},
            "judgment": {
                "status": "failed",
                "stop_reason": "same_failure_repeated",
            },
        },
        exit_code=0,
    )

    assert outcome["status"] == "failed", (
        "the judgment's own verdict wins over the report's; got %r"
        % (outcome["status"],)
    )
    assert outcome["stop_reason"] == "same_failure_repeated", (
        "the judgment's stop reason is kept; got %r"
        % (outcome["stop_reason"],)
    )


def test_the_judgment_vocabulary_is_not_remapped():
    """``loop_stopped`` is not a pass/fail word, and it is not remapped.

    The judgment half carries the orchestrator's own vocabulary
    (``passed`` / ``loop_stopped`` / ``verification_failed``).  A
    verdict mapping would turn ``loop_stopped`` into a failure and lose
    what the round actually said.
    """
    outcome = _judge(
        {"judgment": {"status": "loop_stopped", "stop_reason": None}},
        exit_code=0,
    )

    assert outcome["status"] == "loop_stopped", (
        "the judgment's own status must survive untouched; got %r"
        % (outcome["status"],)
    )


def test_an_empty_judgment_does_not_make_the_round_passed():
    """A judgment half that carries no verdict is not a pass.

    An **empty** judgment says nothing, so it cannot say the round
    passed.  The round's verdict comes from the report the child sent,
    and if the report says nothing either, the round failed.
    """
    outcome = _judge(
        {"judgment": {}, "report": {"overall_status": "FAILED"}},
        exit_code=0,
    )

    assert outcome["status"] == "failed", (
        "a judgment half that carries no verdict must not be read as a "
        "pass — the report's verdict decides; got %r"
        % (outcome["status"],)
    )


def test_an_empty_judgment_and_no_report_is_failed():
    """An empty judgment and no report at all ⇒ failed, with the reason."""
    outcome = _judge({"judgment": {}}, exit_code=0)

    assert outcome["status"] == "failed", (
        "a payload that says nothing at all must not be read as a pass; "
        "got %r" % (outcome["status"],)
    )
    assert outcome["stop_reason"] == "verification_report_without_verdict", (
        "the round must say why it was judged failed; got %r"
        % (outcome["stop_reason"],)
    )


# ---------------------------------------------------------------------------
# The incident — a report that says FAILED
# ---------------------------------------------------------------------------


def test_the_incidents_shape_is_failed():
    """The incident's payload: a report that says FAILED is a failed round.

    This is the shape the production fact carried (a report envelope
    around the report body), with the child's exit code ``0``.
    """
    outcome = _judge(
        {"report": {"report": dict(FAILED_REPORT_BODY)}},
        exit_code=0,
    )

    assert outcome["status"] == "failed", (
        "a report that says FAILED must not be judged passed — that is "
        "the incident of 2026-12-09; got %r" % (outcome["status"],)
    )


def test_the_report_the_fact_carries_is_failed():
    """The same report, in the shape the fact row carries it in."""
    outcome = _judge(
        {"report": dict(FAILED_REPORT_BODY)},
        exit_code=0,
    )

    assert outcome["status"] == "failed", (
        "the verdict is read from the report body itself; got %r"
        % (outcome["status"],)
    )


def test_the_verdict_keys_are_read_in_the_frameworks_order():
    """``final_verdict`` wins over ``overall_status`` — the framework's order."""
    outcome = _judge(
        {
            "report": {
                "final_verdict": "PASSED",
                "overall_status": "FAILED",
            }
        },
        exit_code=0,
    )

    assert outcome["status"] == "passed", (
        "the verdict keys are read in the framework's own order "
        "(final_verdict first); got %r" % (outcome["status"],)
    )


def test_a_passed_verdict_is_a_passed_round():
    """``final_verdict: PASSED`` + exit 0 → passed."""
    outcome = _judge(
        {"report": {"final_verdict": "PASSED"}},
        exit_code=0,
    )

    assert outcome["status"] == "passed", (
        "a report that says PASSED is a passed round; got %r"
        % (outcome["status"],)
    )


def test_a_partial_verdict_is_failed():
    """``PARTIAL`` is not a pass: some of the points failed."""
    outcome = _judge(
        {"report": {"overall_status": "PARTIAL"}},
        exit_code=0,
    )

    assert outcome["status"] == "failed", (
        "PARTIAL must not close the plan as a pass — fail safe; got %r"
        % (outcome["status"],)
    )


def test_an_unknown_verdict_word_is_failed():
    """A verdict word nobody knows is not a pass."""
    outcome = _judge(
        {"report": {"overall_status": "PROBABLY_FINE"}},
        exit_code=0,
    )

    assert outcome["status"] == "failed", (
        "a spelling nobody recognises must not be read as a pass; got %r"
        % (outcome["status"],)
    )


# ---------------------------------------------------------------------------
# No verdict at all
# ---------------------------------------------------------------------------


def test_a_report_without_a_verdict_is_failed_and_says_why():
    """No verdict in the report ⇒ failed, with the reason named."""
    outcome = _judge(
        {"report": {"report": {}}},
        exit_code=0,
    )

    assert outcome["status"] == "failed", (
        "a round that said nothing about the deliverable has not said "
        "the deliverable is good; got %r" % (outcome["status"],)
    )
    assert outcome["stop_reason"] == "verification_report_without_verdict", (
        "the round must say why it was judged failed; got %r"
        % (outcome["stop_reason"],)
    )


def test_an_empty_payload_is_failed():
    """No payload at all ⇒ failed (and it says why)."""
    for payload in (None, {}):
        outcome = _judge(payload, exit_code=0)
        assert outcome["status"] == "failed", (
            "an empty payload must not be read as a pass; got %r for %r"
            % (outcome["status"], payload)
        )
        assert outcome["stop_reason"] == (
            "verification_report_without_verdict"
        ), (
            "the round must say why it was judged failed; got %r for %r"
            % (outcome["stop_reason"], payload)
        )


def test_a_non_zero_exit_is_still_failed():
    """The existing failure branch is untouched."""
    outcome = _judge(
        {"report": {"overall_status": "PASSED"}},
        exit_code=1,
    )

    assert outcome["status"] == "failed", (
        "a child that exited non-zero has not reached a verdict; got %r"
        % (outcome["status"],)
    )
    assert outcome["stop_reason"] == "verification_worker_failed", (
        "the stop reason of a failed child is unchanged; got %r"
        % (outcome["stop_reason"],)
    )


def test_a_signalled_child_is_still_failed():
    """A signalled child (negative exit code) keeps its own reason."""
    outcome = _judge({}, exit_code=-15)

    assert outcome["status"] == "failed", (
        "a signalled child has not reached a verdict; got %r"
        % (outcome["status"],)
    )
    assert outcome["stop_reason"] == "verification_worker_killed", (
        "the stop reason of a signalled child is unchanged; got %r"
        % (outcome["stop_reason"],)
    )


def test_a_round_with_no_exit_code_is_still_running():
    """A child that has not exited yet concludes nothing."""
    outcome = _judge({"report": {"overall_status": "FAILED"}}, exit_code=None)

    assert outcome["status"] == "running", (
        "a round that has not ended may not be concluded; got %r"
        % (outcome["status"],)
    )


def test_the_report_is_kept_on_the_outcome():
    """The outcome still carries the report it was judged from."""
    payload = {"report": {"report": dict(FAILED_REPORT_BODY)}}
    outcome = _judge(payload, exit_code=0)

    assert outcome["report"] == payload["report"], (
        "the report the round was judged from must stay on the outcome; "
        "got %r" % (outcome["report"],)
    )


# ---------------------------------------------------------------------------
# The production entry — where the plan's ending is written
# ---------------------------------------------------------------------------


def test_the_reaped_round_of_a_failed_report_is_failed(
    tmp_path, monkeypatch,
):
    """The production entry: the plan's ending says failed.

    The round is reaped the way the parent's half reaps it: the real
    fact pump reads the incident's fact, and the ending the parent
    would write is captured.
    """
    plan_dir = tmp_path / "plan"
    _write_fact(plan_dir, {"report": {"report": dict(FAILED_REPORT_BODY)}})

    reaped = _reap(tmp_path, monkeypatch)
    outcome = reaped["outcome"]

    assert outcome is not None, (
        "a child that has exited has said how the round ended"
    )
    assert outcome["status"] == "failed", (
        "the round whose report says FAILED must not be judged passed — "
        "that is the incident of 2026-12-09; got %r"
        % (outcome["status"],)
    )
    terminal: List[Dict[str, Any]] = reaped["written"]["terminal"]
    assert terminal, "the round's ending must be written"
    assert terminal[0]["status"] == "failed", (
        "the ending the plan is closed with must be 'failed' — 'passed' "
        "closes the plan as completed; got %r" % (terminal[0]["status"],)
    )
    stage: List[Dict[str, Any]] = reaped["written"]["stage"]
    assert stage and stage[0].get("outcome") == "failed", (
        "the generation must be retired with the failed outcome; got %r"
        % (stage,)
    )


def test_the_reaped_round_of_a_passed_report_is_still_passed(
    tmp_path, monkeypatch,
):
    """The positive control: a report that says PASSED still closes well.

    Without this, "everything fails" would pass this file just as well
    as "only the unjudgeable rounds fail".
    """
    plan_dir = tmp_path / "plan"
    _write_fact(
        plan_dir,
        {"report": {"report": {"overall_status": "PASSED"}}},
    )

    reaped = _reap(tmp_path, monkeypatch)
    outcome = reaped["outcome"]

    assert outcome is not None
    assert outcome["status"] == "passed", (
        "a round whose report says PASSED is a passed round; got %r"
        % (outcome["status"],)
    )
    terminal: List[Dict[str, Any]] = reaped["written"]["terminal"]
    assert terminal and terminal[0]["status"] == "passed", (
        "the ending the plan is closed with must be 'passed'; got %r"
        % (terminal[0]["status"],)
    )


def test_the_reaped_round_of_a_verdictless_report_is_failed(
    tmp_path, monkeypatch,
):
    """The production entry, without a verdict: failed, and it says why."""
    plan_dir = tmp_path / "plan"
    _write_fact(plan_dir, {"report": {"report": {}}})

    reaped = _reap(tmp_path, monkeypatch)
    outcome = reaped["outcome"]

    assert outcome is not None
    assert outcome["status"] == "failed", (
        "a round with no verdict must not be judged passed; got %r"
        % (outcome["status"],)
    )
    assert outcome["stop_reason"] == (
        "verification_report_without_verdict"
    ), (
        "the round must say why it was judged failed; got %r"
        % (outcome["stop_reason"],)
    )
