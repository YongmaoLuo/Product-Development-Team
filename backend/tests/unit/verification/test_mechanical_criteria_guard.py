"""机械可判的判据不许留在散文里（2027-01-01）—— 生成侧护栏 + 混合判据。

两层
----
* **生成侧**：一条判据的正文命中**两个以上**机械词族（冲突标记 / 两侧 /
  保留 / sha256 pin / 行号锚点 / 台账），却既没用 ``repo_check``、也没写
  ``mechanical_checks`` → 判为计划缺陷，打回重生成。提示词说了不等于生成
  器照做，所以要有这层兜底。
* **执行侧（混合判据）**：一条判据的**机械那半**由框架**先**跑：不过就
  直接判 FAILED（一次 LLM 会话都不开）；过了就把结果交给子 agent，让它只
  判剩下模糊的那半。

为什么值得单独一层
------------------
现场（20261219-pdt-read-efficiency，17:23–18:26）：37 条 ``code_review``
并发，12 条撞 3600 秒墙钟上限被杀。它们的判据全是机械可判的 —— 一条
「确认没有冲突标记」花掉了 295 轮 / 137 次 Bash 调用。判据答得出来，
只是答的人是子 agent。
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_mechanical_criteria import (  # noqa: E402
    MECHANICAL_CHECKS_FIELD,
    detect_mechanical_criteria_violations,
    looks_mechanical,
    matched_families,
    render_mechanical_criteria_feedback,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _merge_vp(**overrides) -> dict:
    """A merge-preservation criterion written as prose (the defect)."""
    vp = {
        "id": "VP-031",
        "title": "合并后两侧的改动都保留，且没有冲突标记",
        "verification_method": "code_review",
        "expected_result": (
            "合并结果里两侧的新增行都还在，树里没有冲突标记，"
            "sha256 pin 与实测相等"
        ),
    }
    vp.update(overrides)
    return vp


def _ordinary_vp(**overrides) -> dict:
    """An ordinary code-review criterion — nothing mechanical about it."""
    vp = {
        "id": "VP-032",
        "title": "解析器的错误信息是否可读",
        "verification_method": "code_review",
        "expected_result": "解析失败时给出的错误信息指出具体的行号",
    }
    vp.update(overrides)
    return vp


def _plan(*vps) -> dict:
    return {"verification_points": list(vps)}


# ---------------------------------------------------------------------------
# the vocabulary
# ---------------------------------------------------------------------------


def test_two_families_make_a_criterion_mechanical():
    assert looks_mechanical(_merge_vp())
    assert set(matched_families(_merge_vp()["expected_result"])) >= {
        "conflict_marker", "both_sides",
    }


def test_one_family_is_not_enough():
    """A single word family is ordinary wording, not a mechanical criterion."""
    vp = _ordinary_vp(expected_result="这一行的处理要给出具体的锚点说明")
    assert matched_families(vp["expected_result"]) == ["line_anchor"]
    assert not looks_mechanical(vp)


# ---------------------------------------------------------------------------
# the generation-side guard
# ---------------------------------------------------------------------------


def test_a_mechanical_criterion_left_as_prose_is_a_violation():
    report = detect_mechanical_criteria_violations(_plan(_merge_vp()))
    assert len(report) == 1
    assert report[0]["id"] == "VP-031"
    assert any("mechanical_checks" in issue for issue in report[0]["issues"])


def test_a_criterion_with_a_mechanical_half_is_not_a_violation():
    vp = _merge_vp(**{
        MECHANICAL_CHECKS_FIELD: [
            {"kind": "no_conflict_markers", "paths": ["backend/x.py"]},
        ],
    })
    assert detect_mechanical_criteria_violations(_plan(vp)) == []


def test_an_ordinary_criterion_is_not_a_violation():
    assert detect_mechanical_criteria_violations(_plan(_ordinary_vp())) == []


def test_a_repo_check_point_is_not_a_violation():
    """The runner owns that method's vocabulary — the audit stays out of it."""
    vp = {
        "id": "VP-033",
        "verification_method": "repo_check",
        "expected_result": "树里没有冲突标记，两侧都保留",
        "checks": [{"kind": "no_conflict_markers", "paths": ["backend/x.py"]}],
    }
    assert detect_mechanical_criteria_violations(_plan(vp)) == []


def test_a_malformed_mechanical_half_is_a_violation():
    """A half the runner cannot grade is a half that would not be checked."""
    vp = _merge_vp(**{
        MECHANICAL_CHECKS_FIELD: [{"kind": "sha256_pin_equals", "path": "a.py"}],
    })
    report = detect_mechanical_criteria_violations(_plan(vp))
    assert len(report) == 1
    assert any("sha256" in issue for issue in report[0]["issues"])


def test_a_malformed_plan_is_not_a_violation():
    assert detect_mechanical_criteria_violations(None) == []
    assert detect_mechanical_criteria_violations({"verification_points": "nope"}) == []


def test_the_feedback_names_the_fix():
    report = detect_mechanical_criteria_violations(_plan(_merge_vp()))
    text = render_mechanical_criteria_feedback(report)
    assert "VP-031" in text
    assert "repo_check" in text
    assert MECHANICAL_CHECKS_FIELD in text


# ---------------------------------------------------------------------------
# the plan-generation guard
# ---------------------------------------------------------------------------


def _agent(tmp_path: Path):
    from verification_agent import VerificationAgent

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)
    return VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=None,
    )


def test_a_malformed_repo_check_point_is_reported(tmp_path):
    agent = _agent(tmp_path)
    report = agent._repo_check_schema_report(_plan({
        "id": "VP-1",
        "verification_method": "repo_check",
        "checks": [{"kind": "sha256_pin_equals", "path": "a.py"}],
    }))
    assert len(report) == 1
    assert report[0]["id"] == "VP-1"


def test_a_valid_repo_check_point_is_not_reported(tmp_path):
    agent = _agent(tmp_path)
    report = agent._repo_check_schema_report(_plan({
        "id": "VP-1",
        "verification_method": "repo_check",
        "checks": [{"kind": "no_conflict_markers", "paths": ["a.py"]}],
    }))
    assert report == []


def test_the_report_ignores_other_methods(tmp_path):
    agent = _agent(tmp_path)
    report = agent._repo_check_schema_report(_plan({
        "id": "VP-1",
        "verification_method": "code_review",
    }))
    assert report == []


# ---------------------------------------------------------------------------
# the production dispatch branch
# ---------------------------------------------------------------------------


def _repo_check_vp(**overrides) -> dict:
    vp = {
        "id": "VP-050",
        "title": "机械检查",
        "verification_method": "repo_check",
        "checks": [{"kind": "no_conflict_markers", "paths": ["a.py"]}],
    }
    vp.update(overrides)
    return vp


def test_the_agent_grades_a_repo_check_point_without_a_model(tmp_path):
    """The production branch: the framework grades it, no session is opened."""
    agent = _agent(tmp_path)
    (agent.project_dir / "a.py").write_text("print('hi')\n", encoding="utf-8")

    verdict = agent._run_repo_check_vp(_repo_check_vp())

    assert verdict["status"] == "PASSED"
    assert verdict["evidence"]["vp_id"] == "VP-050"


def test_the_agent_fails_a_repo_check_point_that_violates_its_check(tmp_path):
    agent = _agent(tmp_path)
    (agent.project_dir / "a.py").write_text(
        "print('hi')\n<<<<<<< HEAD\n", encoding="utf-8",
    )

    verdict = agent._run_repo_check_vp(_repo_check_vp())

    assert verdict["status"] == "FAILED"
    assert any("<<<<<<<" in reason for reason in verdict["reasons"])


def test_the_agent_writes_the_audit_artifact(tmp_path):
    agent = _agent(tmp_path)
    (agent.project_dir / "a.py").write_text("print('hi')\n", encoding="utf-8")

    agent._run_repo_check_vp(_repo_check_vp())

    artifact = agent.plan_dir / "vp_artifacts" / "VP-050" / "repo_check.json"
    assert artifact.exists()


# ---------------------------------------------------------------------------
# the gap is annotated, not a rejection
# ---------------------------------------------------------------------------


def test_the_gap_is_annotated_onto_the_plan():
    from verification_mechanical_criteria import GAP_FIELD, annotate_plan

    plan = _plan(_merge_vp())
    findings = annotate_plan(plan, detect_mechanical_criteria_violations(plan))

    assert len(findings) == 1
    assert plan[GAP_FIELD]["violations"][0]["id"] == "VP-031"


def test_a_plan_without_the_gap_carries_none():
    from verification_mechanical_criteria import GAP_FIELD, annotate_plan

    plan = _plan(_ordinary_vp())
    annotate_plan(plan, detect_mechanical_criteria_violations(plan))
    assert GAP_FIELD not in plan


# ---------------------------------------------------------------------------
# the hybrid: the mechanical half runs BEFORE the model
# ---------------------------------------------------------------------------


class _CapturingTool:
    """A stand-in coding tool that records the prompt it was handed."""

    def __init__(self, responses: List[Dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.prompts: List[str] = []
        self.calls = 0

    def query_json(self, prompt=None, system_instruction=None, **kwargs):
        self.calls += 1
        self.prompts.append(str(prompt or ""))
        if not self._responses:
            raise AssertionError("the scripted coding tool ran out of responses")
        return self._responses.pop(0)


def _mixed_vp(repo: Path, **overrides) -> dict:
    payload = b"print('hi')\n"
    (repo / "a.py").write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    vp = {
        "id": "VP-040",
        "title": "合并保真",
        "verification_method": "code_review",
        "expected_result": "两侧的语义都还在",
        MECHANICAL_CHECKS_FIELD: [
            {"kind": "sha256_pin_equals", "path": "a.py", "sha256": digest},
        ],
    }
    vp.update(overrides)
    return vp


@pytest.mark.asyncio
async def test_a_failed_mechanical_half_opens_no_llm_session(tmp_path):
    """The production entry: the mechanical half fails → FAILED, no session."""
    from verification_subagent import VerificationSubAgent

    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "a.py").write_bytes(b"print('hi')\n")
    vp = _mixed_vp(
        repo,
        **{MECHANICAL_CHECKS_FIELD: [
            {"kind": "sha256_pin_equals", "path": "a.py", "sha256": "b" * 64},
        ]},
    )

    tool = _CapturingTool([{"verdict": "PASSED", "reasons": [], "evidence": []}])
    agent = VerificationSubAgent(method="code_review", max_retries=0)

    verdict = await agent.run(
        vp_node=vp,
        coding_tool=tool,
        log_dir=tmp_path / "logs",
        project_dir=repo,
    )

    assert verdict.verdict == "FAILED"
    assert tool.calls == 0, "the model must not be asked once the tree answered"
    assert any("sha256_pin_equals" in reason for reason in verdict.reasons)


@pytest.mark.asyncio
async def test_a_passed_mechanical_half_is_handed_to_the_model(tmp_path):
    """The result travels into the prompt; the model judges the rest only."""
    from verification_subagent import VerificationSubAgent

    repo = tmp_path / "project"
    repo.mkdir()
    vp = _mixed_vp(repo)

    tool = _CapturingTool([{"verdict": "PASSED", "reasons": ["ok"], "evidence": []}])
    agent = VerificationSubAgent(method="code_review", max_retries=0)

    verdict = await agent.run(
        vp_node=vp,
        coding_tool=tool,
        log_dir=tmp_path / "logs",
        project_dir=repo,
    )

    assert tool.calls == 1
    prompt = tool.prompts[0]
    assert "MECHANICAL CHECKS" in prompt
    assert "sha256_pin_equals" in prompt
    assert "Judge ONLY the criteria that are NOT covered" in prompt


@pytest.mark.asyncio
async def test_a_point_without_a_mechanical_half_is_unaffected(tmp_path):
    """The ordinary path must not change: no mechanical half, no precheck."""
    from verification_subagent import VerificationSubAgent

    tool = _CapturingTool([{"verdict": "PASSED", "reasons": ["ok"], "evidence": []}])
    agent = VerificationSubAgent(method="code_review", max_retries=0)

    await agent.run(
        vp_node={
            "id": "VP-041",
            "verification_method": "code_review",
            "expected_result": "普通判据",
        },
        coding_tool=tool,
        log_dir=tmp_path / "logs",
        project_dir=tmp_path,
    )

    assert tool.calls == 1
    assert "MECHANICAL CHECKS" not in tool.prompts[0]


# ---------------------------------------------------------------------------
# the plumbing: the declared criteria reach the runner
# ---------------------------------------------------------------------------


def test_the_criteria_reach_the_executor_schema():
    """The plan's ``checks`` must survive the conversion to the executor.

    The dispatcher hands the **executor**'s copy of the plan to the runner
    (see ``verification_agent._executor_vps_by_id``).  A converter that
    drops ``checks`` leaves the runner with a point that declares nothing
    to check — the same hole ``request`` / ``assertions`` had for
    ``api_test``.
    """
    from verification_agent import VerificationAgent

    checks = [{"kind": "no_conflict_markers", "paths": ["backend/x.py"]}]
    plan = {
        "verification_points": [
            {
                "id": "VP-050",
                "title": "合并后没有冲突标记",
                "verification_method": "repo_check",
                "expected_result": "没有冲突标记",
                "checks": checks,
            }
        ],
    }

    converted = VerificationAgent._convert_plan_to_executor_schema(plan)

    assert converted["vps"][0]["checks"] == checks, (
        f"the declared criteria must reach the runner: {converted['vps'][0]!r}"
    )


def test_a_repo_check_point_without_criteria_is_an_incomplete_definition():
    """``checks`` is the criterion payload of ``repo_check`` — like
    ``request`` for ``api_test`` and ``ci_entry`` for ``full_ci``."""
    from verification_plan_delta import (
        VP_DEFINITION_GAP_CODE_REPO_CHECK_MISSING,
        vp_definition_gaps,
    )

    vp = {
        "id": "VP-051",
        "title": "合并后没有冲突标记",
        "verification_method": "repo_check",
        "expected_result": "没有冲突标记",
    }

    gaps = vp_definition_gaps(vp)

    assert any(
        VP_DEFINITION_GAP_CODE_REPO_CHECK_MISSING in gap for gap in gaps
    ), f"{gaps!r}"


def test_a_repo_check_point_with_criteria_is_a_complete_definition():
    """The positive control: the gap must not fire on a well-formed point."""
    from verification_plan_delta import vp_definition_gaps

    vp = {
        "id": "VP-052",
        "title": "合并后没有冲突标记",
        "verification_method": "repo_check",
        "expected_result": "没有冲突标记",
        "checks": [{"kind": "no_conflict_markers"}],
    }

    assert vp_definition_gaps(vp) == [], f"{vp_definition_gaps(vp)!r}"
