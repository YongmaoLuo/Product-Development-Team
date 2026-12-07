"""A re-run that turns a point green must reach the verdict stream too.

Why this file exists
--------------------
The round re-runs, once, the points the environment blocked.  The
dispatcher is the very closure the executor used, so the re-run is
graded by the same rules as the first attempt — the same gates, the
same evidence, the same verdicts.

What the first attempt does with a verdict is **two** things: it folds
it into the execution envelope (which the report is built from) and it
records it — one entry in the verdict stream
(``verif_repo.append_verdict``) plus a refreshed progress view
(``verif_repo.update_progress_state``).  The re-run used to do only the
first half.  A point that was blocked and then passed therefore had a
report saying PASSED while its last recorded verdict still said BLOCKED,
and the progress view kept listing it as failed.

What is pinned here
-------------------
1. A point whose entry the re-run **replaced** gets a second entry in
   the verdict stream and leaves ``failed_vps`` for the bucket its new
   status belongs to.
2. A point the re-run could **not** reach keeps its original entry, and
   records nothing: no verdict, no progress write.
3. The envelope — which is what the report is built from — is not
   changed by the recording: same entries, same order.

The last two are the boundary the fix must not cross; the first is the
defect.  Each is asserted separately so a regression names itself.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


#: The address the round could not reach on the first attempt.
DEAD_URL = "http://127.0.0.1:51725/api/plans"

#: What a transport failure leaves behind.  ``reason_code`` is the name
#: the environment-blocked test reads.
UNREACHABLE_EVIDENCE = {
    "vp_id": "VP-044",
    "request": {"method": "GET", "url": DEAD_URL},
    "error": "URLError: <urlopen error [Errno 61] Connection refused>",
    "error_kind": "service_unreachable",
    "reason_code": "service_unreachable",
    "errno": 61,
    "url": DEAD_URL,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeVerifRepo:
    """A verdict store that remembers every write, in order.

    It answers ``summary`` the way the real repository does — with the
    row, whose ``progress_state`` column is the stored view — because
    that is the read the fix amends the view through.
    """

    def __init__(self, progress_state=None):
        self.verdicts = []
        self.progress_writes = []
        self.envelopes = []
        self._progress_state = dict(progress_state or {})

    # -- the repository's surface ------------------------------------

    def append_verdict(self, plan_id, verdict):
        self.verdicts.append(dict(verdict))

    def update_progress_state(
        self, plan_id, current_vp, completed_vps, failed_vps, skipped_vps,
    ):
        payload = {
            "current_vp": current_vp,
            "completed_vps": list(completed_vps or []),
            "failed_vps": list(failed_vps or []),
            "skipped_vps": list(skipped_vps or []),
        }
        self.progress_writes.append(payload)
        self._progress_state = dict(payload)

    def save_execution_results(self, plan_id, results):
        self.envelopes.append(results)

    def summary(self, plan_id):
        return {
            "plan_id": plan_id,
            "verdicts": list(self.verdicts),
            "progress_state": dict(self._progress_state),
        }


def _make_agent(tmp_path, repo=None):
    from verification_agent import Orchestrator

    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    return Orchestrator(
        plan_dir=plan_dir, project_dir=project_dir, verif_repo=repo,
    )


def _blocked_entry(vp_id="VP-044"):
    """The executor's entry for a point whose service was unreachable."""
    evidence = dict(UNREACHABLE_EVIDENCE)
    evidence["vp_id"] = vp_id
    return {
        "id": vp_id,
        "status": "BLOCKED",
        "actual_result": (
            "service_unreachable: the request never reached the service"
        ),
        "evidence": json.dumps(evidence, ensure_ascii=False),
    }


def _stored_view(failed=("VP-044", "VP-049"), completed=("VP-001",)):
    """The progress view the executor's own writes left behind."""
    return {
        "current_vp": None,
        "completed_vps": list(completed),
        "failed_vps": list(failed),
        "skipped_vps": [],
    }


def _passing_verdict(vp_id="VP-044"):
    return {
        "status": "PASSED",
        "reasons": ["all assertions passed"],
        "evidence": {"status_code": 200, "vp_id": vp_id},
    }


def _round_with_one_blocked_point(tmp_path):
    """An agent, a plan and an envelope with one blocked point."""
    repo = _FakeVerifRepo(_stored_view())
    agent = _make_agent(tmp_path, repo)
    agent._executor_vps_by_id = {
        "VP-044": {
            "id": "VP-044",
            "method": "api_test",
            "request": {"method": "GET", "url": DEAD_URL},
            "assertions": [{"status": 200}],
        },
    }
    plan_data = {
        "verification_points": [{
            "id": "VP-044",
            "verification_method": "api_test",
            "request": {"method": "GET", "url": DEAD_URL},
            "assertions": [{"status": 200}],
        }],
    }
    execution_results = {
        "verification_points": plan_data["verification_points"],
        "execution_results": [_blocked_entry()],
    }
    return agent, repo, plan_data, execution_results


# ---------------------------------------------------------------------------
# 1. The defect: a point the re-run turned green
# ---------------------------------------------------------------------------


def test_a_green_rerun_appends_a_second_verdict(tmp_path):
    """The re-run's verdict is recorded — the stream's last word on the
    point is the verdict the report is built from."""
    agent, repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )

    still_blocked = agent._merge_rerun_results(
        execution_results, {"VP-044": _passing_verdict()}, ["VP-044"],
    )

    assert still_blocked == [], "a passing re-run is not still blocked"
    assert len(repo.verdicts) == 1, (
        "the re-run's verdict must be appended to the verdict stream; got "
        f"{repo.verdicts!r}"
    )
    recorded = repo.verdicts[0]
    assert recorded["vp_id"] == "VP-044"
    assert recorded["status"] == "PASSED", (
        "the recorded verdict must be the re-run's, not the first "
        f"attempt's; got {recorded['status']!r}"
    )
    assert recorded["evidence"] == {"status_code": 200, "vp_id": "VP-044"}


def test_a_green_rerun_moves_the_point_out_of_failed_vps(tmp_path):
    """The progress view stops calling the point failed."""
    agent, repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )

    agent._merge_rerun_results(
        execution_results, {"VP-044": _passing_verdict()}, ["VP-044"],
    )

    assert len(repo.progress_writes) == 1, (
        "the progress view must be rewritten; got "
        f"{repo.progress_writes!r}"
    )
    written = repo.progress_writes[0]
    assert "VP-044" not in written["failed_vps"], (
        "a point the re-run passed must leave failed_vps; got "
        f"{written['failed_vps']!r}"
    )
    assert "VP-044" in written["completed_vps"], (
        "a point the re-run passed belongs in completed_vps; got "
        f"{written['completed_vps']!r}"
    )
    # The points the re-run never touched keep their place.
    assert written["failed_vps"] == ["VP-049"]
    assert "VP-001" in written["completed_vps"]


def test_the_round_entry_point_records_the_green_rerun(tmp_path):
    """The production entry point — not only the merge helper — records.

    ``_rerun_environment_blocked_vps`` is what the round calls; a fix
    that only satisfied the helper would leave the round's own path
    unrecorded.
    """
    agent, repo, plan_data, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )
    # No declared service: there is nothing to bring back, so the round
    # goes straight to the re-run.
    agent._service_declarations = {}

    dispatched = []

    async def _runner(vp):
        dispatched.append(str(vp.get("id")))
        return _passing_verdict(str(vp.get("id")))

    agent._vp_dispatch_runner = _runner

    updated = agent._rerun_environment_blocked_vps(plan_data, execution_results)

    assert dispatched == ["VP-044"]
    assert updated["execution_results"][0]["status"] == "PASSED"
    assert [v["status"] for v in repo.verdicts] == ["PASSED"], (
        "the round's own re-run path must record the verdict; got "
        f"{repo.verdicts!r}"
    )
    assert repo.progress_writes, "the round must refresh the progress view"
    assert "VP-044" not in repo.progress_writes[-1]["failed_vps"]


# ---------------------------------------------------------------------------
# 2. The boundary: a point the re-run could not reach
# ---------------------------------------------------------------------------


def test_a_still_blocked_point_records_nothing(tmp_path):
    """The re-run said the same thing: nothing is replaced, nothing is
    recorded, and the first attempt's entry stays where it is."""
    agent, repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )
    original = dict(execution_results["execution_results"][0])

    rerun = {
        "VP-044": {
            "status": "BLOCKED",
            "reasons": ["the service is still unreachable"],
            "evidence": dict(UNREACHABLE_EVIDENCE),
        },
    }

    still_blocked = agent._merge_rerun_results(
        execution_results, rerun, ["VP-044"],
    )

    assert still_blocked == ["VP-044"]
    assert repo.verdicts == [], (
        "a point the re-run could not reach must not get a second "
        f"verdict; got {repo.verdicts!r}"
    )
    assert repo.progress_writes == [], (
        "a point the re-run could not reach must not move in the progress "
        f"view; got {repo.progress_writes!r}"
    )
    assert execution_results["execution_results"][0] == original, (
        "the original evidence is the record of what happened"
    )


def test_a_still_blocked_point_keeps_its_failed_bucket(tmp_path):
    """Its bucket is untouched too — the view is not rewritten at all."""
    agent, repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )

    agent._merge_rerun_results(
        execution_results,
        {
            "VP-044": {
                "status": "BLOCKED",
                "reasons": ["still unreachable"],
                "evidence": dict(UNREACHABLE_EVIDENCE),
            },
        },
        ["VP-044"],
    )

    assert repo.summary("plan")["progress_state"]["failed_vps"] == [
        "VP-044", "VP-049",
    ]


# ---------------------------------------------------------------------------
# 3. The boundary: the envelope the report is built from
# ---------------------------------------------------------------------------


def test_the_envelope_is_not_changed_by_the_recording(tmp_path):
    """Recording the verdict must not touch what the report reads.

    The envelope keeps exactly the entries it had, in the order it had
    them, with the re-run's entry in the blocked one's place.
    """
    agent, repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )
    execution_results["execution_results"] = [
        {"id": "VP-001", "status": "PASSED", "actual_result": "ok",
         "evidence": "{}"},
        _blocked_entry("VP-044"),
        {"id": "VP-049", "status": "FAILED", "actual_result": "broke",
         "evidence": "{}"},
    ]

    agent._merge_rerun_results(
        execution_results, {"VP-044": _passing_verdict()}, ["VP-044"],
    )

    entries = execution_results["execution_results"]
    assert [entry["id"] for entry in entries] == ["VP-001", "VP-044", "VP-049"]
    assert [entry["status"] for entry in entries] == [
        "PASSED", "PASSED", "FAILED",
    ]
    # The untouched entries are the very objects they were.
    assert entries[0]["actual_result"] == "ok"
    assert entries[2]["actual_result"] == "broke"


def test_a_verdict_with_no_envelope_entry_records_nothing(tmp_path):
    """A point the envelope has no entry for is not in the round."""
    agent, repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )

    still_blocked = agent._merge_rerun_results(
        execution_results, {"VP-999": _passing_verdict("VP-999")}, ["VP-999"],
    )

    assert still_blocked == []
    assert repo.verdicts == []
    assert repo.progress_writes == []


# ---------------------------------------------------------------------------
# 4. The other statuses — the bucket rule is not decided here
# ---------------------------------------------------------------------------


def test_a_deferred_rerun_leaves_every_terminal_bucket(tmp_path):
    """DEFERRED belongs to no terminal bucket, on the write side as well."""
    agent, repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )

    agent._merge_rerun_results(
        execution_results,
        {
            "VP-044": {
                "status": "DEFERRED",
                "reasons": ["a gate deferred it"],
                "evidence": {},
            },
        },
        ["VP-044"],
    )

    written = repo.progress_writes[-1]
    assert "VP-044" not in written["failed_vps"]
    assert "VP-044" not in written["completed_vps"]
    assert "VP-044" not in written["skipped_vps"]
    assert [v["status"] for v in repo.verdicts] == ["DEFERRED"]


def test_a_rerun_that_still_fails_stays_in_failed_vps(tmp_path):
    """A re-run that reached the service and failed is a real failure."""
    agent, repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )

    agent._merge_rerun_results(
        execution_results,
        {
            "VP-044": {
                "status": "FAILED",
                "reasons": ["the contract broke"],
                "evidence": {"status_code": 500},
            },
        },
        ["VP-044"],
    )

    written = repo.progress_writes[-1]
    assert "VP-044" in written["failed_vps"]
    assert "VP-044" not in written["completed_vps"]
    assert [v["status"] for v in repo.verdicts] == ["FAILED"]


# ---------------------------------------------------------------------------
# 5. The round with no verdict store at all
# ---------------------------------------------------------------------------


def test_a_round_without_a_repository_still_merges(tmp_path):
    """No repository: the envelope is merged exactly as before."""
    agent = _make_agent(tmp_path, None)
    agent._executor_vps_by_id = {
        "VP-044": {"id": "VP-044", "method": "api_test"},
    }
    execution_results = {"execution_results": [_blocked_entry()]}

    still_blocked = agent._merge_rerun_results(
        execution_results, {"VP-044": _passing_verdict()}, ["VP-044"],
    )

    assert still_blocked == []
    assert execution_results["execution_results"][0]["status"] == "PASSED"


# ---------------------------------------------------------------------------
# 6. The verdict the re-run records must survive the next round
# ---------------------------------------------------------------------------
#
# Recording the verdict is only half of "recorded the same way": the entry
# also has to carry the provenance the first attempt's entry carries.
# Without it the next round hydrates the entry, finds no fingerprint, calls
# it stale (``verification_verdict_provenance.is_stale`` — "no fingerprint
# = stale, provenance cannot be proven"), drops it, and the point goes back
# into ``pending`` to be run again — the exact disease
# ``command_fingerprint`` was introduced to cure.
#
# The stamping is **not** re-implemented here: the re-run's verdict goes
# through the executor's own stamping, so the field names and their
# semantics have exactly one source.


#: The command the plan gives VP-044 — the thing the fingerprint is of.
VP044_COMMAND = "pytest tests/api -q"


def _executor_plan():
    """The executor-schema plan: one point, with a command and a scope."""
    return {
        "vps": [{
            "id": "VP-044",
            "method": "api_test",
            "test_command": VP044_COMMAND,
            "expected_result": "200",
            "covers_paths": ["backend/api.py"],
        }],
    }


def _real_executor(tmp_path, repo, plan_id="plan"):
    """A real :class:`VerificationExecutor` over ``repo`` and the plan.

    Real, because the thing under test is what the executor does with a
    stored verdict: a fake would only prove the fake agrees with itself.
    """
    from verification_executor import VerificationExecutor

    plan_dir = tmp_path / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    return VerificationExecutor(
        verification_plan=_executor_plan(),
        plan_id=plan_id,
        plan_dir=plan_dir,
        sub_agent_runner=lambda vp: {},
        verif_repo=repo,
        round_no=1,
    )


def test_a_green_rerun_survives_the_next_rounds_provenance_check(tmp_path):
    """落库 → 水合 → ``is_stale`` must be ``False``.

    The round after this one builds an executor over the same store; its
    hydration is where a verdict without provenance is dropped.
    """
    import verification_verdict_provenance as verdict_provenance

    repo = _FakeVerifRepo(_stored_view())
    agent, _repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )
    agent.verif_repo = repo
    executor = _real_executor(tmp_path, repo)

    agent._merge_rerun_results(
        execution_results, {"VP-044": _passing_verdict()}, ["VP-044"],
        executor=executor,
    )

    stored = repo.verdicts[-1]
    assert verdict_provenance.is_stale(
        stored, executor._current_command_for("VP-044"),
    ) is False, (
        "the stored verdict must carry the provenance of the command it "
        f"was earned under; got {stored!r}"
    )

    # The next round: a fresh executor hydrates from the same store.
    nxt = _real_executor(tmp_path, repo)
    assert "VP-044" in nxt._verdicts, (
        "the re-run's verdict was dropped on hydration as stale; the point "
        "would be run again — got "
        f"{sorted(nxt._verdicts)!r}"
    )
    assert verdict_provenance.is_stale(
        nxt._verdicts["VP-044"], nxt._current_command_for("VP-044"),
    ) is False


def test_a_green_rerun_carries_the_definition_fingerprint(tmp_path):
    """The definition it was earned under travels with it, as on the
    first attempt's path."""
    from verification_executor import DEFINITION_FINGERPRINT_FIELD

    repo = _FakeVerifRepo(_stored_view())
    agent, _repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )
    agent.verif_repo = repo
    executor = _real_executor(tmp_path, repo)

    agent._merge_rerun_results(
        execution_results, {"VP-044": _passing_verdict()}, ["VP-044"],
        executor=executor,
    )

    stored = repo.verdicts[-1]
    assert stored.get(DEFINITION_FINGERPRINT_FIELD), (
        "the stored verdict must say which definition earned it; got "
        f"{stored.get(DEFINITION_FINGERPRINT_FIELD)!r}"
    )


def test_a_green_rerun_carries_its_scope_and_sequence(tmp_path):
    """``covers_paths`` and ``seq`` — the rest of the first attempt's row."""
    from verification_executor import COVERS_PATHS_FIELD

    repo = _FakeVerifRepo(_stored_view())
    agent, _repo, _plan, execution_results = _round_with_one_blocked_point(
        tmp_path,
    )
    agent.verif_repo = repo
    executor = _real_executor(tmp_path, repo)

    agent._merge_rerun_results(
        execution_results, {"VP-044": _passing_verdict()}, ["VP-044"],
        executor=executor,
    )

    stored = repo.verdicts[-1]
    assert list(stored.get(COVERS_PATHS_FIELD) or []) == ["backend/api.py"], (
        f"the stored verdict must carry its scope; got {stored!r}"
    )
    assert stored.get("seq") == executor._verdict_seq, (
        "the re-run's row must take the next sequence number of the very "
        f"executor that stamped it; got {stored.get('seq')!r}"
    )


def test_the_round_entry_point_stamps_through_the_rounds_own_executor(tmp_path):
    """The round's own path — not only the merge helper — stamps.

    ``run_full_verification`` publishes the executor it built on ``self``
    and ``_rerun_environment_blocked_vps`` reads it from there; nothing
    hands it over as an argument.  A fix that only satisfied the helper
    would leave the round's own path stamping nothing.
    """
    import verification_verdict_provenance as verdict_provenance

    repo = _FakeVerifRepo(_stored_view())
    agent, _repo, plan_data, execution_results = (
        _round_with_one_blocked_point(tmp_path)
    )
    agent.verif_repo = repo
    executor = _real_executor(tmp_path, repo)
    # What ``run_full_verification`` does when it builds the executor.
    agent._round_executor = executor
    agent._service_declarations = {}

    async def _runner(vp):
        return _passing_verdict(str(vp.get("id")))

    agent._vp_dispatch_runner = _runner

    agent._rerun_environment_blocked_vps(plan_data, execution_results)

    stored = repo.verdicts[-1]
    assert verdict_provenance.is_stale(
        stored, executor._current_command_for("VP-044"),
    ) is False, (
        "the round's own re-run path must record a verdict the next "
        f"round can still trust; got {stored!r}"
    )
