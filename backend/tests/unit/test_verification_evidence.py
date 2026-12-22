"""Unit tests for the evidence contract (2026-09-18 C6).

``code_review`` and ``ui_validation`` rest on an LLM's word. This module
is what makes that word checkable:

  * a citation must resolve to a file that exists, a line in range, and
    a snippet actually present near that line;
  * a checkpoint must name a selector and record an actual value;
  * a PASSED resting on unresolvable evidence is downgraded to FAILED.

The downgrade is deliberately one-way — only PASSED is touched — because
a reviewer reporting *missing* code cannot always cite a line, and
downgrading a FAILED would be a no-op anyway.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from verification_evidence import (  # noqa: E402
    CI_OUTPUT_FILENAME,
    CITATIONS_FILENAME,
    CHECKPOINTS_FILENAME,
    MAX_EVIDENCE_OUTPUT_CHARS,
    NO_BASIS_REASON,
    apply_placeholder_prose_guard_to_verdict,
    apply_to_verdict,
    artifact_dir_for,
    attach_evidence_command,
    is_placeholder_prose,
    run_evidence_command,
    verify_checkpoints,
    verify_citations,
    verify_evidence,
)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    (src / "engine.rs").write_text(
        "fn main() {\n"
        "    let metric = find_metric(&bars);\n"
        "    assert!(metric.is_some());\n"
        "}\n"
    )
    return tmp_path


def _write(plan_dir: Path, vp_id: str, name: str, payload) -> Path:
    directory = artifact_dir_for(plan_dir, vp_id)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    target.write_text(json.dumps(payload, ensure_ascii=False))
    return target


# ---------------------------------------------------------------------------
# verify_citations
# ---------------------------------------------------------------------------


def test_a_resolvable_citation_passes(project: Path):
    citations = [{
        "file": "src/engine.rs",
        "line": 2,
        "snippet": "let metric = find_metric(&bars);",
    }]

    assert verify_citations(citations, project) == []


def test_a_multi_line_snippet_matches_on_its_first_line(project: Path):
    citations = [{
        "file": "src/engine.rs",
        "line": 2,
        "snippet": "let metric = find_metric(&bars);\nassert!(metric.is_some());",
    }]

    assert verify_citations(citations, project) == []


def test_whitespace_and_indentation_do_not_matter(project: Path):
    citations = [{
        "file": "src/engine.rs", "line": 2,
        "snippet": "   let    metric  =  find_metric(&bars);   ",
    }]

    assert verify_citations(citations, project) == []


def test_an_off_by_one_citation_is_tolerated(project: Path):
    citations = [{
        "file": "src/engine.rs", "line": 4,
        "snippet": "let metric = find_metric(&bars);",
    }]

    assert verify_citations(citations, project) == []


@pytest.mark.parametrize(
    "citation, kind",
    [
        ({"line": 1, "snippet": "x"}, "malformed"),
        ({"file": "src/engine.rs", "snippet": "x"}, "malformed"),
        ({"file": "src/engine.rs", "line": 1}, "malformed"),
        ({"file": "src/engine.rs", "line": 1, "snippet": "   "}, "malformed"),
        ({"file": "src/nope.rs", "line": 1, "snippet": "x"}, "missing_file"),
        ({"file": "src/engine.rs", "line": 999, "snippet": "x"}, "line_out_of_range"),
        ({"file": "../outside.rs", "line": 1, "snippet": "x"}, "outside_project"),
        ("not-an-object", "malformed"),
    ],
)
def test_bad_citations_are_reported_with_a_kind(project: Path, citation, kind):
    issues = verify_citations([citation], project)

    assert issues, citation
    assert issues[0].kind == kind


def test_a_snippet_that_is_not_in_the_file_is_rejected(project: Path):
    citations = [{
        "file": "src/engine.rs", "line": 2,
        "snippet": "let this_line_does_not_exist = true;",
    }]

    issues = verify_citations(citations, project)

    assert [i.kind for i in issues] == ["snippet_mismatch"]


def test_an_empty_citation_list_is_not_evidence(project: Path):
    assert [i.kind for i in verify_citations([], project)] == ["missing_evidence"]
    assert [i.kind for i in verify_citations(None, project)] == ["missing_evidence"]


def test_every_citation_is_checked(project: Path):
    citations = [
        {"file": "src/engine.rs", "line": 2, "snippet": "let metric = find_metric(&bars);"},
        {"file": "src/engine.rs", "line": 999, "snippet": "x"},
    ]

    issues = verify_citations(citations, project)

    assert [i.kind for i in issues] == ["line_out_of_range"]


# ---------------------------------------------------------------------------
# verify_checkpoints
# ---------------------------------------------------------------------------


def test_a_well_formed_checkpoint_list_passes():
    checkpoints = [{
        "selector": '[data-testid="chart-grid"]',
        "expected": "chart grid visible",
        "actual": "visible, 3 canvases",
        "passed": True,
    }]

    assert verify_checkpoints(checkpoints) == []


@pytest.mark.parametrize(
    "checkpoint",
    [
        {"expected": "x", "actual": "y", "passed": True},
        {"selector": "s", "actual": "y", "passed": True},
        {"selector": "s", "expected": "x", "passed": True},
        {"selector": "s", "expected": "x", "actual": "y", "passed": "yes"},
        "not-an-object",
    ],
)
def test_bad_checkpoints_are_rejected(checkpoint):
    issues = verify_checkpoints([checkpoint])

    assert issues
    assert all(i.kind == "malformed" for i in issues)


def test_an_empty_checkpoint_list_is_not_evidence():
    assert [i.kind for i in verify_checkpoints([])] == ["missing_evidence"]


# ---------------------------------------------------------------------------
# verify_evidence / apply_to_verdict
# ---------------------------------------------------------------------------


def test_api_test_has_no_artifact_contract(project: Path, tmp_path: Path):
    assert verify_evidence("api_test", tmp_path, project, "VP-001") == []


def test_a_missing_citations_artifact_is_reported(tmp_path: Path, project: Path):
    issues = verify_evidence("code_review", tmp_path, project, "VP-001")

    assert [i.kind for i in issues] == ["missing_artifact"]
    assert CITATIONS_FILENAME in issues[0].detail


def test_a_missing_checkpoints_artifact_is_reported(tmp_path: Path, project: Path):
    issues = verify_evidence("ui_validation", tmp_path, project, "VP-001")

    assert [i.kind for i in issues] == ["missing_artifact"]
    assert CHECKPOINTS_FILENAME in issues[0].detail


def test_an_unparseable_artifact_is_reported(tmp_path: Path, project: Path):
    directory = artifact_dir_for(tmp_path, "VP-001")
    directory.mkdir(parents=True)
    (directory / CITATIONS_FILENAME).write_text("{not json")

    assert [i.kind for i in verify_evidence(
        "code_review", tmp_path, project, "VP-001"
    )] == ["missing_artifact"]


def test_a_supported_passed_verdict_is_left_alone(tmp_path: Path, project: Path):
    _write(tmp_path, "VP-001", CITATIONS_FILENAME, {"citations": [{
        "file": "src/engine.rs", "line": 2,
        "snippet": "let metric = find_metric(&bars);",
    }]})
    verdict = {"status": "PASSED", "reasons": ["ok"], "evidence": {"a": 1}}

    checked = apply_to_verdict(verdict, "code_review", tmp_path, project, "VP-001")

    assert checked["status"] == "PASSED"
    assert checked["reasons"] == ["ok"]


def test_an_unsupported_passed_verdict_is_downgraded(tmp_path: Path, project: Path):
    verdict = {"status": "PASSED", "reasons": ["looks good"], "evidence": {}}

    checked = apply_to_verdict(verdict, "code_review", tmp_path, project, "VP-001")

    assert checked["status"] == "FAILED"
    assert "无法核对" in checked["actual_result"]
    assert any("missing_artifact" in r for r in checked["reasons"])
    assert checked["evidence"]["evidence_check"]["issues"]


def test_a_failed_verdict_is_left_completely_alone(tmp_path: Path, project: Path):
    """Only PASSED is inspected. A FAILED stands on its own — and a
    reviewer reporting missing code often has no line to cite — so
    touching it would only add noise to every failure path, including
    the exception paths that never had a chance to write an artifact."""
    verdict = {"status": "FAILED", "reasons": ["not implemented"], "evidence": {}}

    checked = apply_to_verdict(verdict, "code_review", tmp_path, project, "VP-001")

    assert checked is verdict


def test_a_wrong_citation_downgrades_a_passed_verdict(tmp_path: Path, project: Path):
    _write(tmp_path, "VP-001", CITATIONS_FILENAME, {"citations": [{
        "file": "src/engine.rs", "line": 2,
        "snippet": "let manufactured_evidence = true;",
    }]})

    checked = apply_to_verdict(
        {"status": "PASSED", "reasons": [], "evidence": {}},
        "code_review", tmp_path, project, "VP-001",
    )

    assert checked["status"] == "FAILED"
    assert any(
        "snippet_mismatch" in r for r in checked["reasons"]
    )


def test_the_original_verdict_is_not_mutated(tmp_path: Path, project: Path):
    verdict = {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    apply_to_verdict(verdict, "code_review", tmp_path, project, "VP-001")

    assert verdict["status"] == "PASSED"
    assert verdict["reasons"] == ["ok"]


def test_apply_to_verdict_passes_non_dicts_through(tmp_path: Path, project: Path):
    assert apply_to_verdict(None, "code_review", tmp_path, project, "V") is None


def test_checkpoints_artifact_end_to_end(tmp_path: Path, project: Path):
    _write(tmp_path, "VP-002", CHECKPOINTS_FILENAME, {"checkpoints": [{
        "selector": "canvas", "expected": "rendered", "actual": "rendered",
        "passed": True,
    }]})

    checked = apply_to_verdict(
        {"status": "PASSED", "reasons": [], "evidence": {}},
        "ui_validation", tmp_path, project, "VP-002",
    )

    assert checked["status"] == "PASSED"


# ---------------------------------------------------------------------------
# e2e — two sub-classes, two artifacts (2026-11-09)
# ---------------------------------------------------------------------------
#
# ``e2e`` has two faces (2026-11-04, arch 决策点 7).  The ``browser`` face
# is a sub-agent's job and owes ``checkpoints.json``; the ``command`` face
# is run by the deterministic runner, which leaves ``ci_output.json``
# behind and never writes a checkpoint.  Holding the command face to the
# browser contract judged a deterministic PASSED FAILED for a file it was
# never going to write.


def _command_vp(**over) -> dict:
    vp = {
        "id": "VP-CMD",
        "verification_method": "e2e",
        "e2e_kind": "command",
        "entry_command": "python3 -c \"print('ok')\"",
    }
    vp.update(over)
    return vp


def test_a_command_kind_e2e_is_held_to_the_ci_output_contract(
    tmp_path: Path, project: Path,
):
    issues = verify_evidence(
        "e2e", tmp_path, project, "VP-CMD", vp=_command_vp(),
    )

    assert [i.kind for i in issues] == ["missing_artifact"]
    assert CI_OUTPUT_FILENAME in issues[0].detail
    assert CHECKPOINTS_FILENAME not in issues[0].detail


def test_a_command_kind_e2e_with_a_ci_output_artifact_passes(
    tmp_path: Path, project: Path,
):
    _write(tmp_path, "VP-CMD", CI_OUTPUT_FILENAME, {
        "vp_id": "VP-CMD", "exit_code": 0,
    })

    assert verify_evidence(
        "e2e", tmp_path, project, "VP-CMD", vp=_command_vp(),
    ) == []


def test_a_ci_output_artifact_that_names_no_vp_passes(
    tmp_path: Path, project: Path,
):
    """``vp_id`` is optional: an artifact that names no VP cannot be
    about another one."""
    _write(tmp_path, "VP-CMD", CI_OUTPUT_FILENAME, {"exit_code": 0})

    assert verify_evidence(
        "e2e", tmp_path, project, "VP-CMD", vp=_command_vp(),
    ) == []


def test_a_ci_output_artifact_naming_another_vp_is_reported(
    tmp_path: Path, project: Path,
):
    _write(tmp_path, "VP-CMD", CI_OUTPUT_FILENAME, {"vp_id": "VP-OTHER"})

    issues = verify_evidence(
        "e2e", tmp_path, project, "VP-CMD", vp=_command_vp(),
    )

    assert [i.kind for i in issues] == ["vp_id_mismatch"]


def test_an_unparseable_ci_output_artifact_is_reported(
    tmp_path: Path, project: Path,
):
    directory = artifact_dir_for(tmp_path, "VP-CMD")
    directory.mkdir(parents=True)
    (directory / CI_OUTPUT_FILENAME).write_text("{not json")

    issues = verify_evidence(
        "e2e", tmp_path, project, "VP-CMD", vp=_command_vp(),
    )

    assert [i.kind for i in issues] == ["malformed"]


def test_a_browser_kind_e2e_still_demands_checkpoints(
    tmp_path: Path, project: Path,
):
    vp = {"id": "VP-B", "verification_method": "e2e", "e2e_kind": "browser"}

    issues = verify_evidence("e2e", tmp_path, project, "VP-B", vp=vp)

    assert [i.kind for i in issues] == ["missing_artifact"]
    assert CHECKPOINTS_FILENAME in issues[0].detail


def test_an_undeclared_e2e_sub_class_still_demands_checkpoints(
    tmp_path: Path, project: Path,
):
    """A point that declares no sub-class is a browser point."""
    vp = {"id": "VP-U", "verification_method": "e2e"}

    issues = verify_evidence("e2e", tmp_path, project, "VP-U", vp=vp)

    assert [i.kind for i in issues] == ["missing_artifact"]
    assert CHECKPOINTS_FILENAME in issues[0].detail


def test_a_bare_e2e_call_still_demands_checkpoints(tmp_path: Path, project: Path):
    """The bare call knows nothing about the sub-class — the browser
    contract is the one that holds by default."""
    issues = verify_evidence("e2e", tmp_path, project, "VP-017")

    assert [i.kind for i in issues] == ["missing_artifact"]
    assert CHECKPOINTS_FILENAME in issues[0].detail


def test_a_command_kind_e2e_pass_survives_apply_to_verdict(
    tmp_path: Path, project: Path,
):
    _write(tmp_path, "VP-CMD", CI_OUTPUT_FILENAME, {"vp_id": "VP-CMD"})

    checked = apply_to_verdict(
        {"status": "PASSED", "reasons": [], "evidence": {}},
        "e2e", tmp_path, project, "VP-CMD", vp=_command_vp(),
    )

    assert checked["status"] == "PASSED"


def test_a_command_kind_e2e_without_the_artifact_is_downgraded(
    tmp_path: Path, project: Path,
):
    checked = apply_to_verdict(
        {"status": "PASSED", "reasons": [], "evidence": {}},
        "e2e", tmp_path, project, "VP-CMD", vp=_command_vp(),
    )

    assert checked["status"] == "FAILED"
    assert any(CI_OUTPUT_FILENAME in r for r in checked["reasons"])
    assert not any(CHECKPOINTS_FILENAME in r for r in checked["reasons"])


# ---------------------------------------------------------------------------
# Agent wiring
# ---------------------------------------------------------------------------


def _make_agent(tmp_path: Path):
    from verification_agent import VerificationAgent

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)
    return VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=None,
    )


def test_apply_evidence_check_downgrades_in_the_agent(tmp_path: Path):
    agent = _make_agent(tmp_path)
    vp = {"id": "VP-001", "verification_method": "code_review"}

    checked = agent._apply_evidence_check(
        vp, {"status": "PASSED", "reasons": ["looks good"], "evidence": {}},
    )

    assert checked["status"] == "FAILED"


def test_apply_evidence_check_leaves_other_methods_alone(tmp_path: Path):
    agent = _make_agent(tmp_path)
    verdict = {"status": "PASSED", "reasons": [], "evidence": {}}
    vp = {"id": "VP-001", "verification_method": "api_test"}

    assert agent._apply_evidence_check(vp, verdict) is verdict


def test_apply_evidence_check_accepts_resolvable_evidence(tmp_path: Path):
    agent = _make_agent(tmp_path)
    (agent.project_dir / "src").mkdir(parents=True, exist_ok=True)
    (agent.project_dir / "src" / "a.py").write_text("value = 1\n")
    _write(agent.plan_dir, "VP-001", CITATIONS_FILENAME, {"citations": [{
        "file": "src/a.py", "line": 1, "snippet": "value = 1",
    }]})
    verdict = {"status": "PASSED", "reasons": ["ok"], "evidence": {}}

    checked = agent._apply_evidence_check(
        {"id": "VP-001", "verification_method": "code_review"}, verdict,
    )

    assert checked["status"] == "PASSED"


class _Executor:
    """The executor's verdict table, reduced to what the flush writes."""

    def __init__(self):
        self.updates: dict = {}

    def apply_verdict_updates(self, updates):
        self.updates = dict(updates)
        return list(updates)


def test_the_agent_keeps_a_command_kind_e2e_pass(tmp_path: Path):
    agent = _make_agent(tmp_path)
    _write(agent.plan_dir, "VP-CMD", CI_OUTPUT_FILENAME, {"vp_id": "VP-CMD"})

    checked = agent._apply_evidence_check(
        _command_vp(), {"status": "PASSED", "reasons": [], "evidence": {}},
    )

    assert checked["status"] == "PASSED"


def test_the_agent_still_holds_a_browser_kind_e2e_to_checkpoints(tmp_path: Path):
    agent = _make_agent(tmp_path)

    checked = agent._apply_evidence_check(
        {"id": "VP-B", "verification_method": "e2e", "e2e_kind": "browser"},
        {"status": "PASSED", "reasons": [], "evidence": {}},
    )

    assert checked["status"] == "FAILED"


def test_a_deterministic_command_e2e_pass_survives_the_evidence_check(
    tmp_path: Path,
):
    """The whole chain: the runner judges the point, leaves
    ``ci_output.json`` behind, and the evidence check lets that PASSED
    stand."""
    from verification_subagent import (
        DETERMINISTIC_MODE,
        resolve,
        run_deterministic,
    )

    agent = _make_agent(tmp_path)
    vp = _command_vp()

    route, mode = resolve(vp)
    assert mode == DETERMINISTIC_MODE, f"{route}/{mode}"

    outcome = run_deterministic(
        vp,
        project_dir=agent.project_dir,
        artifact_dir=agent.plan_dir / "vp_artifacts",
    )
    verdict = outcome.verdict or {}
    assert verdict.get("status") == "PASSED", verdict

    checked = agent._apply_evidence_check(vp, {
        "id": vp["id"],
        "status": verdict.get("status"),
        "reasons": list(verdict.get("reasons") or []),
        "evidence": verdict.get("evidence") or {},
    })

    assert checked.get("status") == "PASSED", checked.get("actual_result")


def test_the_deferred_recheck_keeps_a_command_kind_e2e_pass(tmp_path: Path):
    """A deferred check carries the whole gate — and the sub-class with
    it, so the round-end re-check applies the same contract."""
    agent = _make_agent(tmp_path)
    _write(agent.plan_dir, "VP-CMD", CI_OUTPUT_FILENAME, {"vp_id": "VP-CMD"})

    checked = agent._recheck_deferred_evidence(
        "VP-CMD", "e2e",
        {"status": "PASSED", "reasons": [], "evidence": {}},
        _command_vp(),
    )

    assert checked is not None
    assert checked["status"] == "PASSED"


def test_a_deferred_command_kind_e2e_stays_passed_at_flush(tmp_path: Path):
    agent = _make_agent(tmp_path)
    _write(agent.plan_dir, "VP-CMD", CI_OUTPUT_FILENAME, {"vp_id": "VP-CMD"})
    agent._defer_evidence_check(
        "VP-CMD", _command_vp(),
        {"status": "PASSED", "reasons": [], "evidence": {}}, "e2e",
    )

    applied = agent._flush_deferred_evidence_checks(_Executor())

    assert applied == []


def test_a_deferred_browser_kind_e2e_is_downgraded_at_flush(tmp_path: Path):
    agent = _make_agent(tmp_path)
    agent._defer_evidence_check(
        "VP-B", {"id": "VP-B", "verification_method": "e2e"},
        {"status": "PASSED", "reasons": [], "evidence": {}}, "e2e",
    )

    applied = agent._flush_deferred_evidence_checks(_Executor())

    assert applied == ["VP-B"]


def test_apply_evidence_check_never_raises(tmp_path: Path, monkeypatch):
    import verification_evidence

    agent = _make_agent(tmp_path)

    def _boom(*a, **k):
        raise RuntimeError("evidence check exploded")

    monkeypatch.setattr(verification_evidence, "apply_to_verdict", _boom)

    verdict = {"status": "PASSED", "reasons": [], "evidence": {}}
    checked = agent._apply_evidence_check(
        {"id": "VP-001", "verification_method": "code_review"}, verdict,
    )

    assert checked is verdict


def test_the_runner_injects_the_artifact_dir(tmp_path: Path):
    """The sub-agent can only write the artifact if it is told where."""
    agent = _make_agent(tmp_path)
    seen: list[dict] = []

    async def _capture(vp):
        seen.append(dict(vp))
        return {"status": "PASSED", "reasons": [], "evidence": {}}

    agent._run_single_vp_async = _capture  # type: ignore[assignment]
    plan = {"verification_points": [{
        "id": "VP-009", "title": "t", "verification_method": "code_review",
    }]}
    executor = agent._build_verification_executor(plan)

    import asyncio

    asyncio.run(executor.sub_agent_runner(executor.verification_plan["vps"][0]))

    assert seen and seen[0]["evidence_artifact_dir"] == str(
        agent.plan_dir / "vp_artifacts" / "VP-009"
    )


# ---------------------------------------------------------------------------
# The prompt contract
# ---------------------------------------------------------------------------


def test_code_review_prompt_requires_citations():
    from verification_subagent import VerificationSubAgent

    agent = VerificationSubAgent(method="code_review")
    parts = agent._evidence_contract({
        "verification_method": "code_review",
        "evidence_artifact_dir": "/tmp/artifacts/VP-001",
    })

    text = "\n".join(parts)
    assert "citations.json" in text
    assert "/tmp/artifacts/VP-001" in text
    assert "downgraded to FAILED" in text


def test_ui_validation_prompt_requires_checkpoints():
    from verification_subagent import VerificationSubAgent

    agent = VerificationSubAgent(method="ui_validation")
    text = "\n".join(agent._evidence_contract({
        "verification_method": "ui_validation",
        "evidence_artifact_dir": "/tmp/artifacts/VP-002",
    }))

    assert "checkpoints.json" in text
    assert "/tmp/artifacts/VP-002" in text


def test_no_contract_block_without_an_artifact_dir():
    from verification_subagent import VerificationSubAgent

    agent = VerificationSubAgent(method="code_review")

    assert agent._evidence_contract({"verification_method": "code_review"}) == []


def test_api_test_gets_no_contract_block():
    """api_test's basis is produced by the framework, not by a sub-agent."""
    from verification_subagent import VerificationSubAgent

    agent = VerificationSubAgent(method="api_test")

    assert agent._evidence_contract({
        "verification_method": "api_test",
        "evidence_artifact_dir": "/tmp/artifacts/VP-003",
    }) == []


# ---------------------------------------------------------------------------
# evidence_command — supporting evidence, never the verdict
# ---------------------------------------------------------------------------


def test_evidence_command_result_is_attached_without_changing_status(
    tmp_path: Path, project: Path
):
    """The whole point of retiring the VP ``test_command``: a command's
    exit code must not be able to grade the VP."""
    verdict = {"status": "PASSED", "reasons": ["reviewer says ok"], "evidence": {}}
    vp = {"id": "VP-001", "evidence_command": "exit 1"}

    checked = attach_evidence_command(verdict, vp, project)

    assert checked["status"] == "PASSED", "a failing evidence command must not grade"
    assert any("[evidence]" in r for r in checked["reasons"])
    assert checked["evidence"]["evidence_command"]["exit_code"] == 1


def test_a_passing_evidence_command_does_not_upgrade_a_failure(
    tmp_path: Path, project: Path
):
    verdict = {"status": "FAILED", "reasons": ["reviewer says broken"], "evidence": {}}
    vp = {"id": "VP-001", "evidence_command": "exit 0"}

    checked = attach_evidence_command(verdict, vp, project)

    assert checked["status"] == "FAILED"


def test_no_evidence_command_leaves_the_verdict_untouched(project: Path):
    verdict = {"status": "PASSED", "reasons": [], "evidence": {}}

    assert attach_evidence_command(verdict, {"id": "VP-001"}, project) is verdict
    assert attach_evidence_command(
        verdict, {"id": "VP-001", "evidence_command": "   "}, project,
    ) is verdict


def test_the_command_runs_in_the_project_dir(project: Path):
    vp = {"id": "VP-001", "evidence_command": "pwd"}

    checked = attach_evidence_command(
        {"status": "PASSED", "reasons": [], "evidence": {}}, vp, project,
    )

    assert str(project) in checked["evidence"]["evidence_command"]["stdout"]


def test_the_command_reports_the_project_dir_even_when_the_parent_pwd_is_relative(
    project: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A relative ``$PWD`` inherited from the parent must not be reported.

    ``/bin/sh`` answers ``pwd`` with ``$PWD`` verbatim when the variable is
    set -- it does not re-derive it from the working directory the process
    was handed.  A parent that exports ``PWD=.`` (the executor runs its
    tasks from its own directory) therefore makes the command answer
    ``.``, and the evidence claims a directory that is not the project dir
    at all.  The command runs with ``cwd=project_dir``, so the directory it
    reports has to agree with that -- otherwise the evidence is a report
    about somewhere else.
    """
    monkeypatch.setenv("PWD", ".")

    vp = {"id": "VP-001", "evidence_command": "pwd"}

    checked = attach_evidence_command(
        {"status": "PASSED", "reasons": [], "evidence": {}}, vp, project,
    )

    stdout = checked["evidence"]["evidence_command"]["stdout"]
    assert str(project) in stdout, (
        f"the command ran in {project} but reported {stdout!r} -- the "
        f"parent's relative $PWD was inherited instead of the project dir"
    )


def test_a_failing_evidence_command_is_reported_not_raised(project: Path):
    vp = {"id": "VP-001", "evidence_command": "definitely-not-a-command-xyz"}

    checked = attach_evidence_command(
        {"status": "PASSED", "reasons": [], "evidence": {}}, vp, project,
    )

    assert checked["status"] == "PASSED"
    assert checked["evidence"]["evidence_command"]["exit_code"] not in (0, None)


def test_evidence_command_output_is_bounded(project: Path):
    vp = {"id": "VP-001", "evidence_command": "yes x | head -c 200000"}

    checked = attach_evidence_command(
        {"status": "PASSED", "reasons": [], "evidence": {}}, vp, project,
    )

    payload = checked["evidence"]["evidence_command"]
    assert len(payload["stdout"]) <= MAX_EVIDENCE_OUTPUT_CHARS


def test_evidence_command_timeout_is_reported(project: Path):
    vp = {"id": "VP-001", "evidence_command": "sleep 5"}

    outcome = run_evidence_command(vp["evidence_command"], project, timeout_seconds=1)

    assert outcome.timed_out is True
    assert "timed out" in outcome.error
    assert outcome.exit_code is None


def test_the_agent_attaches_a_declared_evidence_command(tmp_path: Path):
    agent = _make_agent(tmp_path)
    (agent.project_dir / "marker.txt").write_text("hello\n")
    vp = {
        "id": "VP-001",
        "verification_method": "api_test",
        "evidence_command": "cat marker.txt",
    }

    checked = agent._attach_evidence_command(vp, {"status": "PASSED"})

    assert "hello" in checked["evidence"]["evidence_command"]["stdout"]


def test_the_agent_never_raises_on_a_broken_evidence_command(tmp_path: Path, monkeypatch):
    import verification_evidence

    agent = _make_agent(tmp_path)

    def _boom(*a, **k):
        raise RuntimeError("evidence exploded")

    monkeypatch.setattr(verification_evidence, "attach_evidence_command", _boom)

    verdict = {"status": "PASSED"}
    checked = agent._attach_evidence_command(
        {"id": "VP-001", "evidence_command": "true"}, verdict,
    )

    assert checked is verdict


# ---------------------------------------------------------------------------
# Placeholder prose — a conclusion whose text says nothing (2026-12-21, VP-030)
# ---------------------------------------------------------------------------
#
# VP-030 第 1 轮交回一份 PASSED，两段文字（``actual_result`` 与
# ``evidence``）却都是 ``...``：报告里的结论无字可依，验证者只能判
# 「证据缺失」。而同一轮的 ``citations.json`` 完整、逐条核对通过 ——
# 依据已经在框架手里，只是没有写进报告。
#
# 这一组用例钉住那道闸：占位符不能作为通过的文字依据。


def _write_citations(plan_dir: Path, vp_id: str, citations) -> Path:
    directory = artifact_dir_for(plan_dir, vp_id)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / CITATIONS_FILENAME
    target.write_text(
        json.dumps({"citations": citations}, ensure_ascii=False),
        encoding="utf-8",
    )
    return target


def _placeholder_verdict() -> dict:
    """The shape VP-030 produced: a PASSED whose text says nothing."""
    return {
        "id": "VP-030",
        "status": "PASSED",
        "reasons": ["..."],
        "actual_result": "...",
        "evidence": {"details": "...", "raw": ["..."]},
    }


def test_a_code_review_passed_with_placeholder_prose_is_recorded_with_citable_evidence(
    project: Path, tmp_path: Path,
):
    plan_dir = tmp_path / "plan"
    _write_citations(plan_dir, "VP-030", [{
        "file": "src/engine.rs", "line": 2,
        "snippet": "let metric = find_metric(&bars);",
    }])

    guarded = apply_placeholder_prose_guard_to_verdict(
        _placeholder_verdict(), "code_review", plan_dir, project, "VP-030",
    )

    # The conclusion stands — its basis checks out.
    assert guarded["status"] == "PASSED"
    # Both report segments now carry a checkable citation: the file, the
    # line, and the text that line actually holds.
    assert "src/engine.rs:2" in guarded["actual_result"]
    assert "let metric = find_metric(&bars);" in guarded["actual_result"]
    assert "src/engine.rs:2" in guarded["evidence"]["details"]
    assert guarded["evidence"]["raw"] == [
        "src/engine.rs:2 | let metric = find_metric(&bars);",
    ]
    # No placeholder survives anywhere in the record.
    assert "..." not in guarded["actual_result"]
    assert "..." not in guarded["evidence"]["details"]
    assert guarded["reasons"] == [
        "src/engine.rs:2 | let metric = find_metric(&bars);",
    ]


def test_a_code_review_passed_with_placeholder_prose_is_recorded_with_citable_evidence_in_a_serialized_evidence_segment(
    project: Path, tmp_path: Path,
):
    # One path (the re-run projection) carries the evidence segment as a
    # serialized fragment rather than as a dict.  The placeholder lives
    # inside that fragment, so the gate has to look inside it too — and
    # the framework's address facts have to survive the rewrite.
    plan_dir = tmp_path / "plan"
    _write_citations(plan_dir, "VP-030", [{
        "file": "src/engine.rs", "line": 2,
        "snippet": "let metric = find_metric(&bars);",
    }])
    verdict = _placeholder_verdict()
    verdict["evidence"] = json.dumps(
        {"details": "...", "raw": ["..."], "requested_url": ""},
        ensure_ascii=False,
    )

    guarded = apply_placeholder_prose_guard_to_verdict(
        verdict, "code_review", plan_dir, project, "VP-030",
    )

    assert guarded["status"] == "PASSED"
    assert "src/engine.rs:2" in guarded["actual_result"]
    segment = json.loads(guarded["evidence"])
    assert "src/engine.rs:2" in segment["details"]
    assert segment["raw"] == [
        "src/engine.rs:2 | let metric = find_metric(&bars);",
    ]
    # The address facts the framework added are not thrown away.
    assert "requested_url" in segment


def test_a_code_review_passed_without_citable_evidence_is_not_recorded_as_passed(
    project: Path, tmp_path: Path,
):
    plan_dir = tmp_path / "plan"

    # (1) No citations at all.
    guarded = apply_placeholder_prose_guard_to_verdict(
        _placeholder_verdict(), "code_review", plan_dir, project, "VP-030",
    )

    assert guarded["status"] != "PASSED"
    assert "结论无依据" in guarded["actual_result"]
    assert "..." not in guarded["actual_result"]
    assert "..." not in guarded["evidence"]["details"]

    # (2) Citations that do not resolve — a conclusion nobody can re-check.
    _write_citations(plan_dir, "VP-030", [{
        "file": "src/engine.rs", "line": 2,
        "snippet": "let manufactured_evidence = true;",
    }])
    guarded = apply_placeholder_prose_guard_to_verdict(
        _placeholder_verdict(), "code_review", plan_dir, project, "VP-030",
    )

    assert guarded["status"] != "PASSED"
    assert "结论无依据" in guarded["actual_result"]
    assert "..." not in guarded["actual_result"]
    assert "..." not in guarded["evidence"]["details"]


def test_real_prose_is_not_treated_as_a_placeholder(
    project: Path, tmp_path: Path,
):
    # The placeholder forms: nothing but a full stop or an ellipsis.
    assert is_placeholder_prose("...") is True
    assert is_placeholder_prose("…") is True
    assert is_placeholder_prose(".") is True
    assert is_placeholder_prose("   ") is True
    assert is_placeholder_prose('"..."') is True

    # A sentence that merely contains an ellipsis — or ends with one — is
    # prose, and the gate must not touch it.
    assert is_placeholder_prose("the gate passes…") is False
    assert is_placeholder_prose("the gate passes...") is False
    assert is_placeholder_prose("... and then the gate passes") is False
    assert is_placeholder_prose("检查通过…") is False
    assert is_placeholder_prose("结论成立。") is False

    # A verdict whose prose says something is left exactly as it is.
    plan_dir = tmp_path / "plan"
    verdict = {
        "id": "VP-030",
        "status": "PASSED",
        "reasons": ["四层判据齐全，三个扫描器各有负控样本"],
        "actual_result": "四层判据齐全",
        "evidence": {
            "details": "backend/gate.py:12 | def test_gate():",
            "raw": ["backend/gate.py:12 | def test_gate():"],
        },
    }
    guarded = apply_placeholder_prose_guard_to_verdict(
        verdict, "code_review", plan_dir, project, "VP-030",
    )

    assert guarded is verdict


# ---------------------------------------------------------------------------
# A stale artifact suppresses *rendering* — never the fail closed (2026-12-22)
# ---------------------------------------------------------------------------
#
# VP-030 第 2 轮：报告里的两段文字仍然是占位符，验证者判「证据缺失」。
# 读代码发现这一闸里有一条未覆盖的分支：
#
#   产物早于本轮起点时，``apply_placeholder_prose_guard_to_verdict`` 原来
#   直接 ``return verdict`` —— 连**fail closed** 那一支一起跳过了。于是
#   「两段都是占位符」的结论仍然是 PASSED。
#
# 陈旧只该压制「用这份引用渲染」这一支：那份引用属于上一次尝试，不能当
# 本轮的依据。它**不该**压制「没有依据 → 不得记 PASSED」这一支 ——
# 结论有没有依据，与这份引用新不新鲜是两件事。


def _iso(epoch: float) -> str:
    """The stamp shape the framework writes (``YYYY-MM-DDTHH:MM:SSZ``)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _write_citations_at(plan_dir: Path, vp_id: str, citations, epoch: float):
    """The citations artifact, written at a chosen moment."""
    target = _write_citations(plan_dir, vp_id, citations)
    os.utime(target, (epoch, epoch))
    return target


def test_a_code_review_with_placeholder_prose_and_a_stale_artifact_is_not_recorded_as_passed(
    project: Path, tmp_path: Path,
):
    plan_dir = tmp_path / "plan"
    _write_citations_at(plan_dir, "VP-030", [{
        "file": "src/engine.rs", "line": 2,
        "snippet": "let metric = find_metric(&bars);",
    }], time.time() - 3600)

    guarded = apply_placeholder_prose_guard_to_verdict(
        _placeholder_verdict(), "code_review", plan_dir, project, "VP-030",
        round_started_at=_iso(time.time()),
    )

    # Both report segments say nothing → the conclusion has no basis, and
    # a conclusion without a basis may never be recorded as a pass — not
    # even when the citations it could have used belong to an earlier
    # attempt.
    assert guarded["status"] != "PASSED"
    assert NO_BASIS_REASON in guarded["actual_result"]
    # The stale citations are not the basis either: they were written by
    # an earlier attempt, so they may not be rendered as this round's
    # evidence.
    assert "src/engine.rs:2" not in guarded["actual_result"]
    assert "src/engine.rs:2" not in guarded["evidence"]["details"]
    assert "..." not in guarded["actual_result"]


def test_a_code_review_with_placeholder_prose_and_a_fresh_artifact_is_still_rendered(
    project: Path, tmp_path: Path,
):
    # The negative control for the test above: the very same artifact,
    # written inside this round, still renders the conclusion.  The stale
    # branch did not swallow the ordinary one.
    plan_dir = tmp_path / "plan"
    _write_citations_at(plan_dir, "VP-030", [{
        "file": "src/engine.rs", "line": 2,
        "snippet": "let metric = find_metric(&bars);",
    }], time.time() - 3600)

    guarded = apply_placeholder_prose_guard_to_verdict(
        _placeholder_verdict(), "code_review", plan_dir, project, "VP-030",
        round_started_at=_iso(time.time() - 7200),
    )

    assert guarded["status"] == "PASSED"
    assert "src/engine.rs:2" in guarded["actual_result"]
    assert "let metric = find_metric(&bars);" in guarded["actual_result"]


def test_a_code_review_with_one_placeholder_segment_and_a_stale_artifact_is_left_alone(
    project: Path, tmp_path: Path,
):
    # One half of the record says something → this is not a "no basis"
    # conclusion, so it is not failed closed.  But the half that says
    # nothing may not be filled in from a stale artifact either: the
    # conclusion is kept exactly as it is.
    plan_dir = tmp_path / "plan"
    _write_citations_at(plan_dir, "VP-030", [{
        "file": "src/engine.rs", "line": 2,
        "snippet": "let metric = find_metric(&bars);",
    }], time.time() - 3600)
    verdict = {
        "id": "VP-030",
        "status": "PASSED",
        "reasons": ["四层判据齐全，三个扫描器各有负控样本"],
        "actual_result": "四层判据齐全，三个扫描器各有负控样本",
        "evidence": {"details": "...", "raw": ["..."]},
    }

    guarded = apply_placeholder_prose_guard_to_verdict(
        verdict, "code_review", plan_dir, project, "VP-030",
        round_started_at=_iso(time.time()),
    )

    assert guarded["status"] == "PASSED"
    assert NO_BASIS_REASON not in guarded["actual_result"]
    assert "src/engine.rs:2" not in guarded["evidence"]["details"]
    assert guarded["evidence"]["details"] == "..."
