"""TDD tests for the test-design generator's repository-fact wiring (R1.4).

Background
----------
``TestDesignGenerator`` wrote ``test-design.md`` without anyone verifying
the repository references it carried: the ``nightly_cloud`` pytest marker
this repository never registers came out of that document.  The
deterministic checker ``backend.repo_fact_check`` (task 1) resolves exactly
those references against a real checkout; this module wires it into the
test-design generation the same way
``backend/tests/unit/test_arch_generator_repo_fact_wiring.py`` wires it into
the arch generation:

  1. ``TestDesignGenerator(..., repo_root=...)`` names the checkout the
     references are relative to.
  2. ``generate()`` runs the check on the draft **before** the document
     reaches the disk.
  3. The findings are injected into the self-review prompt as their own
     section (``extra_review_context``), so the second pass rewrites the
     unresolvable citations instead of ignoring them.
  4. The outcome is persisted to ``plan_dir/repo_fact_report.json`` under
     the ``"test"`` key — merged with the arch result, never replacing it.

Boundaries
----------
* ``repo_root`` absent (``None``) or equal to the plan directory ⇒ no
  check, and the report records ``skipped_reason="no_repo_root"``.
* Self-review disabled ⇒ the draft is still checked and the report is
  still written.
* The arch result and the test-design result coexist in one report, keyed
  by ``doc_type``.

TDD spec
--------
1. ``test_findings_are_injected_into_the_self_review_prompt``
2. ``test_repo_fact_report_is_written_for_test_design``
3. ``test_clean_draft_writes_an_empty_report``
4. ``test_absent_repo_root_records_the_skip_reason``
"""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2] \
    if not os.environ.get("PDT_DEV_REPO") \
    else Path(os.environ["PDT_DEV_REPO"]) / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


import test_design_generator as _tdg  # noqa: E402
from repo_fact_check import (  # noqa: E402
    Finding,
    write_repo_fact_report,
)


#: A citation to a file that does not exist in the fake repository.
BAD_REFERENCE = "backend/does_not_exist.py:12"

#: A second citation that does not exist either — the one the self-review
#: rewrite introduces.
REWRITE_REFERENCE = "backend/also_missing.py:7"

#: A citation that resolves inside the fake repository.
GOOD_REFERENCE = "backend/real.py:2"


class MockCodingTool:
    """Mock coding tool that records every prompt and returns canned output."""

    def __init__(self, responses: Optional[List[str]] = None):
        self.queries: List[Dict[str, Any]] = []
        self._responses = list(responses or [""])
        self._cursor = 0

    def query(self, prompt: str = "", system_instruction: Optional[str] = None,
              **kwargs) -> str:
        self.queries.append({
            "method": "query",
            "prompt": prompt,
            "system_instruction": system_instruction,
        })
        if self._cursor >= len(self._responses):
            return self._responses[-1]
        value = self._responses[self._cursor]
        self._cursor += 1
        return value

    def query_json(self, prompt: str = "", system_instruction: Optional[str] = None,
                   **kwargs) -> dict:
        self.queries.append({
            "method": "query_json",
            "prompt": prompt,
            "system_instruction": system_instruction,
        })
        return {}


def _draft(citation: str = "") -> str:
    """A test-design draft in the format the generator expects.

    The ``### 决策点 N:`` heading is present so the generator does not
    spend a second query on the format re-ask.
    """
    return (
        "# 测试设计 — Repo Fact\n\n"
        "## 概述\n"
        "Overview prose.\n\n"
        "## 测试策略决策点列表\n\n"
        "### 决策点 1: 单元测试策略\n\n"
        "**[C] 背景：** ctx\n"
        "**[P] 问题：** prob\n"
        "**[E] 评估：** eval\n"
        "**[A] 行动：** act\n\n"
        "测试类型：单元测试\n"
        "覆盖范围：backend\n"
        f"备选方案：{citation}\n"
    )


@pytest.fixture
def plan_dir():
    """Yield a fresh tmp plan dir with a minimal upstream arch design."""
    d = Path(tempfile.mkdtemp(prefix="ac-test-repo-fact-"))
    (d / "arch-design.md").write_text(
        "# 架构设计 — Repo Fact\n最小架构\n", encoding="utf-8"
    )
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def repo_root():
    """Yield a fresh fake repository root with one resolvable file."""
    d = Path(tempfile.mkdtemp(prefix="ac-test-repo-root-"))
    (d / "backend").mkdir()
    (d / "backend" / "real.py").write_text(
        "a = 1\nb = 2\nc = 3\n", encoding="utf-8"
    )
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _install_self_review_recorder(
    monkeypatch,
    fixed_content: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Replace ``run_doc_self_review`` with a recorder.

    Returns the list the recorded keyword arguments land in.
    """
    calls: List[Dict[str, Any]] = []

    def _recorder(**kwargs):
        calls.append(kwargs)
        content = kwargs.get("doc_content") or ""
        return {
            "doc_type": kwargs.get("doc_type") or "test",
            "attempted": True,
            "succeeded": True,
            "rewrote": fixed_content is not None,
            "findings": [],
            "fixed_content": (
                content if fixed_content is None else fixed_content
            ),
            "input_content_hash": "sha256:" + "0" * 64,
            "fixed_content_hash": "sha256:" + "0" * 64,
            "severity_high_count": 0,
            "severity_medium_count": 0,
            "severity_low_count": 0,
            "mandatory": True,
            "error": None,
        }

    monkeypatch.setattr(_tdg, "run_doc_self_review", _recorder)
    return calls


def _read_report(plan_dir: Path) -> Dict[str, Any]:
    report_path = plan_dir / "repo_fact_report.json"
    assert report_path.exists(), (
        f"{report_path} was not written by the test-design generation"
    )
    return json.loads(report_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. The findings reach the self-review prompt.
# ---------------------------------------------------------------------------

def test_findings_are_injected_into_the_self_review_prompt(
    plan_dir, repo_root, monkeypatch
):
    """A citation the checker cannot resolve must reach the self-review.

    The self-review is the only pass allowed to rewrite the draft, so the
    findings have to be part of its prompt — as their own section, not
    buried in the document under review.
    """
    calls = _install_self_review_recorder(monkeypatch)
    mock = MockCodingTool(responses=[_draft(BAD_REFERENCE)])
    gen = _tdg.TestDesignGenerator(mock, plan_dir, repo_root=repo_root)

    gen.generate()

    assert len(calls) == 1, "the self-review must have been invoked once"
    extra = calls[0].get("extra_review_context") or ""
    assert extra, (
        "the unresolvable citation must be injected into the self-review "
        "prompt as extra_review_context"
    )
    assert BAD_REFERENCE in extra, (
        f"extra_review_context should name the offending reference; "
        f"got: {extra!r}"
    )
    assert "仓库事实核验" in extra, (
        f"extra_review_context should be the checker's own section; "
        f"got: {extra!r}"
    )


# ---------------------------------------------------------------------------
# 2. The report is written and carries the test key.
# ---------------------------------------------------------------------------

def test_repo_fact_report_is_written_for_test_design(
    plan_dir, repo_root, monkeypatch
):
    """After the test-design generation writes to disk, the report holds "test"."""
    _install_self_review_recorder(monkeypatch)
    mock = MockCodingTool(responses=[_draft(BAD_REFERENCE)])
    gen = _tdg.TestDesignGenerator(mock, plan_dir, repo_root=repo_root)

    gen.generate()
    gen.generate()  # 第二次写盘

    report = _read_report(plan_dir)
    assert "test" in report, (
        f"the report must carry a 'test' key; got: {sorted(report)}"
    )
    test = report["test"]
    assert test["doc_type"] == "test"
    assert test["findings_count"] == 1, (
        f"the unresolvable citation must be reported; got: {test}"
    )
    assert test["findings"][0]["reference"] == BAD_REFERENCE
    assert test["findings"][0]["severity"] == "high"
    assert test["skipped"] is False
    assert test["skipped_reason"] is None


# ---------------------------------------------------------------------------
# 3. A clean draft writes an empty report.
# ---------------------------------------------------------------------------

def test_clean_draft_writes_an_empty_report(plan_dir, repo_root, monkeypatch):
    """A draft whose citations all resolve ⇒ an empty, non-skipped report."""
    _install_self_review_recorder(monkeypatch)
    mock = MockCodingTool(responses=[_draft(GOOD_REFERENCE)])
    gen = _tdg.TestDesignGenerator(mock, plan_dir, repo_root=repo_root)

    gen.generate()

    test = _read_report(plan_dir)["test"]
    assert test["findings"] == [], (
        f"a resolvable citation must not be reported; got: {test}"
    )
    assert test["findings_count"] == 0
    assert test["skipped"] is False
    assert test["skipped_reason"] is None


# ---------------------------------------------------------------------------
# 4. No usable repository root ⇒ the check is skipped, and says so.
# ---------------------------------------------------------------------------

def test_absent_repo_root_records_the_skip_reason(plan_dir, monkeypatch):
    """``repo_root=None`` ⇒ no check, and the report says why."""
    _install_self_review_recorder(monkeypatch)
    mock = MockCodingTool(responses=[_draft(BAD_REFERENCE)])
    gen = _tdg.TestDesignGenerator(mock, plan_dir)

    gen.generate()

    test = _read_report(plan_dir)["test"]
    assert test["skipped"] is True, (
        f"a missing repo root must mark the check as skipped; got: {test}"
    )
    assert test["skipped_reason"] == "no_repo_root"
    assert test["findings"] == []
    assert test["findings_count"] == 0


# ---------------------------------------------------------------------------
# Boundaries.
# ---------------------------------------------------------------------------

def test_repo_root_equal_to_plan_dir_records_the_skip_reason(
    plan_dir, monkeypatch
):
    """The plan directory is not a repository — the check must skip."""
    _install_self_review_recorder(monkeypatch)
    mock = MockCodingTool(responses=[_draft(BAD_REFERENCE)])
    gen = _tdg.TestDesignGenerator(mock, plan_dir, repo_root=plan_dir)

    gen.generate()

    test = _read_report(plan_dir)["test"]
    assert test["skipped"] is True
    assert test["skipped_reason"] == "no_repo_root"
    assert test["findings"] == []


def test_disabled_self_review_still_checks_the_draft(plan_dir, repo_root):
    """Self-review off ⇒ the draft is still checked and the report written."""
    mock = MockCodingTool(responses=[_draft(BAD_REFERENCE)])
    gen = _tdg.TestDesignGenerator(
        mock, plan_dir, self_review_enabled=False, repo_root=repo_root
    )

    gen.generate()

    test = _read_report(plan_dir)["test"]
    assert test["findings_count"] == 1
    assert test["findings"][0]["reference"] == BAD_REFERENCE
    assert test["skipped"] is False


def test_the_arch_and_test_results_coexist_in_one_report(
    plan_dir, repo_root, monkeypatch
):
    """The test-design result must not wipe the arch result.

    The report is keyed by ``doc_type``; the arch generation and the
    test-design generation write the same file, so writing one must never
    clear the other.
    """
    arch_finding = Finding(
        kind="path_reference",
        reference="backend/arch_missing.py:3",
        severity="high",
        message="arch reference does not resolve",
    )
    write_repo_fact_report(plan_dir, "arch", [arch_finding])

    _install_self_review_recorder(monkeypatch)
    mock = MockCodingTool(responses=[_draft(BAD_REFERENCE)])
    gen = _tdg.TestDesignGenerator(mock, plan_dir, repo_root=repo_root)

    gen.generate()

    report = _read_report(plan_dir)
    assert "arch" in report, (
        f"the arch result must survive the test-design write; "
        f"got: {sorted(report)}"
    )
    assert report["arch"]["findings"][0]["reference"] == (
        "backend/arch_missing.py:3"
    )
    assert "test" in report, (
        f"the test-design result must be added; got: {sorted(report)}"
    )
    assert report["test"]["findings"][0]["reference"] == BAD_REFERENCE


def test_residual_findings_after_rewrite_keep_generation_running(
    plan_dir, repo_root, monkeypatch
):
    """A rewrite that still cites a bad path ⇒ generation continues.

    The report describes the content that was *written*, so the rewrite's
    own residual reference is what the report carries.
    """
    _install_self_review_recorder(
        monkeypatch, fixed_content=_draft(REWRITE_REFERENCE)
    )
    mock = MockCodingTool(responses=[_draft(BAD_REFERENCE)])
    gen = _tdg.TestDesignGenerator(mock, plan_dir, repo_root=repo_root)

    out = gen.generate()  # must not raise

    assert out, "generate() must return the draft"
    written = (plan_dir / "test-design.md").read_text(encoding="utf-8")
    assert REWRITE_REFERENCE in written, (
        "the rewrite that still cites a bad path is what gets written"
    )
    test = _read_report(plan_dir)["test"]
    assert test["findings_count"] == 1, (
        f"the residual finding must be kept in the report; got: {test}"
    )
    assert test["findings"][0]["reference"] == REWRITE_REFERENCE, (
        "the report must describe the document that was written, not the "
        "draft it replaced"
    )


def test_report_records_the_draft_when_the_self_review_fails(
    plan_dir, repo_root, monkeypatch
):
    """The mandatory self-review aborted the generation — the draft's
    verdict is still on record.

    The draft's findings are written before the self-review runs, so an
    aborted generation leaves the same artefact a completed one does.
    """

    def _boom(**kwargs):
        raise RuntimeError("self-review unavailable")

    monkeypatch.setattr(_tdg, "run_doc_self_review", _boom)
    mock = MockCodingTool(responses=[_draft(BAD_REFERENCE)])
    gen = _tdg.TestDesignGenerator(mock, plan_dir, repo_root=repo_root)

    with pytest.raises(RuntimeError):
        gen.generate()

    test = _read_report(plan_dir)["test"]
    assert test["findings_count"] == 1
    assert test["findings"][0]["reference"] == BAD_REFERENCE


# ---------------------------------------------------------------------------
# The route hands the generator the checkout to check against.
# ---------------------------------------------------------------------------

def _install_route_recorder(monkeypatch, plan_dir, repo_root):
    """Make the test-design routes run against a stub generator.

    Returns the list the generator's constructor arguments land in.
    """
    import routes.phases as phases

    recorded: List[Dict[str, Any]] = []

    class _StubGenerator:
        def __init__(self, coding_tool, plan_dir_arg, **kwargs):
            recorded.append({
                "coding_tool": coding_tool,
                "plan_dir": plan_dir_arg,
                "kwargs": kwargs,
            })

        def generate(self):
            return "# 测试设计 — stub\n"

    class _StubState:
        def __init__(self, plan_dir_arg):
            self._plan_dir = plan_dir_arg

        def is_self_review_enabled(self):
            return True

        def transition_to(self, *args, **kwargs):
            return None

        def enable_test(self, *args, **kwargs):
            return None

        def reset_to(self, *args, **kwargs):
            return None

        def reset_review_round(self, *args, **kwargs):
            return None

    monkeypatch.setattr(phases, "TestDesignGenerator", _StubGenerator)
    monkeypatch.setattr(
        phases._server, "_plan_dir", lambda plan_id: plan_dir
    )
    monkeypatch.setattr(
        phases, "_reject_if_placeholder_prd", lambda *a, **k: None
    )
    monkeypatch.setattr(
        phases._server, "create_coding_tool", lambda **kwargs: kwargs
    )
    monkeypatch.setattr(phases._server, "PlanState", _StubState)
    monkeypatch.setattr(
        phases._server, "_get_project_dir", lambda plan_id: repo_root
    )
    return recorded


def test_generate_test_design_route_passes_the_cwd_as_repo_root(
    plan_dir, repo_root, monkeypatch
):
    """The generation endpoint checks the document against the tree it reads."""
    import routes.phases as phases

    recorded = _install_route_recorder(monkeypatch, plan_dir, repo_root)

    phases.generate_test_design("plan-repo-fact", None)

    assert len(recorded) == 1, "the route must build exactly one generator"
    passed = recorded[0]["kwargs"].get("repo_root")
    assert passed is not None, (
        "the route must hand the generator the checkout to check against"
    )
    assert Path(passed) == Path(str(repo_root)), (
        f"repo_root must be the coding tool's cwd; got: {passed!r}"
    )


def test_regenerate_test_design_route_passes_the_cwd_as_repo_root(
    plan_dir, repo_root, monkeypatch
):
    """The regeneration endpoint checks the document the same way.

    Regenerating used to build the generator without a checkout at all,
    so every regeneration replaced the plan's real test-design verdict
    with a ``skipped_reason="no_repo_root"`` record.
    """
    import routes.phases as phases

    recorded = _install_route_recorder(monkeypatch, plan_dir, repo_root)

    phases.regenerate_test_design("plan-repo-fact")

    assert len(recorded) == 1, "the route must build exactly one generator"
    passed = recorded[0]["kwargs"].get("repo_root")
    assert passed is not None, (
        "the route must hand the generator the checkout to check against"
    )
    assert Path(passed) == Path(str(repo_root)), (
        f"repo_root must be the coding tool's cwd; got: {passed!r}"
    )


# ---------------------------------------------------------------------------
# The CLI hands the generator the checkout it reads.
# ---------------------------------------------------------------------------

class _StubPlanState:
    """The CLI's plan state — every transition is a no-op."""

    def __init__(self, plan_dir):
        self.plan_dir = plan_dir

    def transition_to(self, *args, **kwargs):
        return None

    def enable_arch(self, *args, **kwargs):
        return None

    def enable_test(self, *args, **kwargs):
        return None

    def increment_review_round(self, *args, **kwargs):
        return None


class _StubCodingTool:
    """The CLI's coding tool — it never talks to a model here."""

    def __init__(self, cwd=None, scene=None, **kwargs):
        self.cwd = cwd
        self.scene = scene


def _install_cli_recorder(monkeypatch, tmp_path, generator_attr):
    """Run the CLI's generation phase against a stub generator.

    Returns the list the generator's constructor arguments land in.
    """
    import pipeline as _pipeline

    recorded: List[Dict[str, Any]] = []

    class _StubGenerator:
        def __init__(self, coding_tool, plan_dir_arg, **kwargs):
            recorded.append({
                "coding_tool": coding_tool,
                "plan_dir": plan_dir_arg,
                "kwargs": kwargs,
            })

        def generate(self):
            return "# 测试设计 — stub\n"

    class _StubReviewer:
        def __init__(self, coding_tool, plan_dir_arg, **kwargs):
            self.coding_tool = coding_tool
            self.plan_dir = plan_dir_arg

    # The CLI derives its plan directory from the module's own location
    # (``Path(__file__).parent / "plans" / <project name>``), so the
    # module's location is what has to be redirected — into a temporary
    # directory, never into the repository's own ``backend/plans/``.
    monkeypatch.setattr(_pipeline, "__file__", str(tmp_path / "pipeline.py"))
    monkeypatch.setattr(_pipeline, "ClaudeCodingTool", _StubCodingTool)
    monkeypatch.setattr(_pipeline, "PlanState", _StubPlanState)
    monkeypatch.setattr(_pipeline, generator_attr, _StubGenerator)
    monkeypatch.setattr(_pipeline, "ArchReviewer", _StubReviewer)
    monkeypatch.setattr(_pipeline, "TestDesignReviewer", _StubReviewer)
    # The review loops are not what this test is about.
    monkeypatch.setattr(
        _pipeline.Pipeline, "_run_arch_review_loop",
        lambda self, *a, **k: None,
    )
    monkeypatch.setattr(
        _pipeline.Pipeline, "_run_test_review_loop",
        lambda self, *a, **k: None,
    )
    monkeypatch.setattr("builtins.input", lambda *a, **k: "y")
    return recorded


def test_cli_test_design_path_passes_the_project_dir_as_repo_root(
    tmp_path, monkeypatch
):
    """The CLI's test-design phase checks the document against the tree it reads."""
    import pipeline as _pipeline

    project_dir = tmp_path / "repo"
    (project_dir / "backend").mkdir(parents=True)
    (project_dir / "backend" / "real.py").write_text(
        "a = 1\n", encoding="utf-8"
    )

    recorded = _install_cli_recorder(
        monkeypatch, tmp_path, "TestDesignGenerator"
    )

    pipe = _pipeline.Pipeline(project_dir)
    pipe._maybe_run_test_design()

    assert len(recorded) == 1, "the CLI must build exactly one generator"
    passed = recorded[0]["kwargs"].get("repo_root")
    assert passed is not None, (
        "the CLI must hand the generator the checkout to check against"
    )
    assert Path(passed) == Path(str(pipe.project_dir)), (
        f"repo_root must be the CLI's project directory; got: {passed!r}"
    )

