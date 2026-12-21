"""Unit tests for the per-VP verdict scope fence (2026-12-21).

Why the fence exists
--------------------
A verification sub-agent judges **one** verification point.  It used to
be free to answer a different question: a point whose own four
criteria all held was reported FAILED because the whole tree's gate
was red, because the repository's rules were broken somewhere else, or
because the PRD's global acceptance criterion ("the whole-tree gate has
zero failures") was not met.  Those are real facts, and they are not
the verdict of this point — and a verdict that is not the point's own
verdict is a defect report against the wrong subject.

The fence says what the verdict answers, what makes a FAILED a FAILED,
and what may only ever be an observation.  Whole-tree acceptance
belongs to the Phase 2 ``full_ci`` / ``e2e`` points (or to the point
that owns that criterion).

What is pinned here
-------------------

1. **The prompt states the fence**, in the words the framework uses.
2. **The code_review template states it too** — that template is the
   system prompt of the method both of the offending points used.
3. **Nothing was taken away.**  The evidence contract, the adversarial
   self-check and the process safety rules are still there: the fence
   narrows the verdict, it does not weaken the evidence.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


# Ensure backend/ is on sys.path so ``import verification_subagent``
# works regardless of the test runner's entry point.
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


def _subagent_module():
    """The module under test."""
    try:
        import verification_subagent
    except ImportError as exc:  # pragma: no cover - the RED phase
        pytest.fail(f"verification_subagent is not importable: {exc}")
    return verification_subagent


def _prompt() -> str:
    """The prompt a code_review sub-agent is given for one point."""
    module = _subagent_module()
    sub_agent = module.VerificationSubAgent(
        method="code_review", plan_id="p1",
    )
    return sub_agent._build_prompt(
        {
            "id": "VP-014",
            "title": "契约变更的测试同步",
            "expected_result": (
                "1. 契约变更的测试随之更新\n"
                "2. 旧的断言不再被引用\n"
                "3. 新旧两条路径都有覆盖"
            ),
            "verification_method": "code_review",
        },
        attempt=0,
    )


def _code_review_template() -> str:
    """The code_review method's system prompt."""
    module = _subagent_module()
    return module._TEMPLATES["code_review"]


# ---------------------------------------------------------------------------
# 1. The prompt states the fence
# ---------------------------------------------------------------------------


def test_the_prompt_says_the_verdict_answers_one_question():
    """The verdict is about THIS VP's criteria, and nothing else."""
    prompt = _prompt()

    assert "本 VP 判据" in prompt, (
        "the prompt does not name the point's own criteria; a sub-agent "
        "that cannot tell which criteria it is judging will judge the "
        "wrong thing"
    )
    assert "Expected result" in prompt, (
        "the prompt does not point at the criteria the verdict is read "
        "against"
    )


def test_the_prompt_says_a_failed_must_name_its_criterion():
    """A FAILED without a named criterion is not a verdict."""
    prompt = _prompt()

    assert "FAILED" in prompt, "the prompt does not mention FAILED at all"
    assert "which criterion" in prompt.lower() or "哪一条判据" in prompt, (
        "the prompt does not say that a FAILED has to name the criterion "
        "it quotes"
    )


def test_the_prompt_says_all_criteria_holding_means_passed():
    """Other problems are observations, not a verdict."""
    prompt = _prompt()

    assert "PASSED" in prompt, "the prompt does not mention PASSED at all"
    assert "observation" in prompt.lower(), (
        "the prompt does not say that what is outside the point's "
        "criteria is an observation"
    )


def test_the_prompt_names_what_may_not_fail_a_point():
    """The whole tree, the other tests, the PRD's global criteria."""
    prompt = _prompt()

    for marker in ("整树门禁", "AGENTS.md", "PR CI 绿"):
        assert marker in prompt, (
            f"the prompt does not name {marker!r} as something that may "
            "not fail this point"
        )


def test_the_prompt_says_whole_tree_acceptance_belongs_to_phase_two():
    """The whole-tree gate is Phase 2's job, not a Phase 1 point's."""
    prompt = _prompt()

    assert "Phase 2" in prompt, (
        "the prompt does not say where whole-tree acceptance belongs"
    )
    assert "full_ci" in prompt and "e2e" in prompt, (
        "the prompt does not name the methods that own whole-tree "
        "acceptance"
    )


# ---------------------------------------------------------------------------
# 2. The code_review template states it too
# ---------------------------------------------------------------------------


def test_the_code_review_template_carries_the_fence():
    """VP-014 and VP-010 both used code_review."""
    template = _code_review_template()

    assert "本 VP 判据" in template, (
        "the code_review template does not fence the verdict to the "
        "point's own criteria"
    )
    assert "整树门禁" in template, (
        "the code_review template does not name the whole-tree gate as "
        "something that may not fail a point"
    )
    assert "AGENTS.md" in template, (
        "the code_review template does not name the repository-level "
        "rules as something that may not fail a point"
    )
    assert "observations" in template or "observation" in template, (
        "the code_review template does not say that what is outside the "
        "point's criteria is an observation"
    )


def test_the_code_review_template_keeps_its_own_hard_gate():
    """The fence is added to the hard gate, not swapped for it."""
    template = _code_review_template()

    assert "DO NOT mark PASSED without citing the specific lines" in template, (
        "the code_review template lost its own first hard-gate rule"
    )
    assert "DO NOT collapse multiple criteria into one verdict" in template, (
        "the code_review template lost its own second hard-gate rule"
    )


# ---------------------------------------------------------------------------
# 3. Nothing was taken away
# ---------------------------------------------------------------------------


def test_the_prompt_keeps_the_evidence_contract():
    """The fence narrows the verdict; it does not weaken the evidence."""
    prompt = _prompt()

    assert "EVIDENCE" in prompt, (
        "the prompt lost its evidence contract"
    )
    assert "ADVERSARIAL SELF-CHECK" in prompt, (
        "the prompt lost its adversarial self-check"
    )
    assert "PROCESS SAFETY" in prompt, (
        "the prompt lost its process safety rules"
    )
    assert "STRICT SCOPE" in prompt, (
        "the prompt lost its strict-scope paragraph — the fence is added "
        "to it, not swapped for it"
    )
