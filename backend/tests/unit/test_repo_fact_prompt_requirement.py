"""TDD tests for the repository-fact verification obligation that the
generator prompts carry (plan R1.2).

Background
----------
The HITL plan that motivated this work wrote ``nightly_cloud`` — a pytest
marker this repository never registers — and stated "Python 3.9" as the
project's interpreter.  Neither was invented out of thin air: the arch /
test-design / tasks prompts never asked the model to *check* the
repository before stating a fact about it, so the model guessed, and the
guess read exactly like a fact.

``backend/repo_fact_check.py`` (R1.3) rejects such references after the
fact.  This task closes the loop on the other side: the three generator
prompts now carry the obligation to verify before writing, so the
deterministic checker has something true to check.

The obligation is written once —
``repo_fact_check.REPO_FACT_VERIFICATION_REQUIREMENT`` — and imported by
the three generators, so the wording the model reads cannot drift away
from the wording the checker enforces.

TDD spec
--------
1. ``test_arch_prompt_requires_repo_fact_verification`` — the prompt
   :meth:`ArchGenerator._render_markdown` sends tells the model to verify
   with Read/Grep and to cite ``file:line``.
2. ``test_test_design_prompt_requires_repo_fact_verification`` — same for
   the prompt :meth:`TestDesignGenerator.generate` sends.
3. ``test_tasks_prompt_requires_repo_fact_verification`` — same for
   :meth:`TasksGenerator._build_plan_prompts`.
4. ``test_import_prompt_is_untouched`` — the fast lane
   (``_build_import_prompts``) is a different door with a different
   contract; the requirement must not leak into it.
"""

from __future__ import annotations

from pathlib import Path

from arch_generator import ArchGenerator
from repo_fact_check import REPO_FACT_VERIFICATION_REQUIREMENT
from tasks_generator import TasksGenerator
from test_design_generator import TestDesignGenerator


#: A reply that satisfies the generators' format check, so the *first*
#: prompt is the one under test and no format re-ask follows it.
_VALID_DOC = """### 决策点 1: 示例

**[C] 背景：** 示例
**[P] 问题：** 示例
**[E] 评估：** 示例
**[A] 行动：** 示例
"""


class _CapturingTool:
    """A coding tool that records the prompts it was asked to send.

    The generators reach the model through
    ``coding_tool.query_in_session(tool, session, prompt=..., ...)``,
    which forwards straight to ``tool.query``.  Recording the prompt is
    therefore enough to see what the model was actually told.
    """

    def __init__(self, reply: str = _VALID_DOC) -> None:
        self.reply = reply
        self.prompts: list[str] = []

    def query(self, prompt: str = "", **kwargs) -> str:
        self.prompts.append(prompt or "")
        return self.reply

    @property
    def first_prompt(self) -> str:
        assert self.prompts, "the tool was never asked to send a prompt"
        return self.prompts[0]


def _plan_dir(tmp_path: Path) -> Path:
    """A plan directory holding just enough upstream material."""
    plan_dir = tmp_path / "20261210-repo-fact-prompt"
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "prd.md").write_text("# PRD\n最小 PRD\n", encoding="utf-8")
    return plan_dir


def _assert_requires_verification(prompt: str) -> None:
    """The prompt must carry the shared obligation, verbatim.

    Verbatim rather than "contains some wording about checking": the
    obligation is defined once in ``repo_fact_check`` precisely so the
    three prompts cannot drift away from the checker that enforces it.
    """
    assert REPO_FACT_VERIFICATION_REQUIREMENT in prompt, (
        "the prompt must carry repo_fact_check's shared verification "
        "obligation verbatim"
    )
    assert "仓库事实核验（CRITICAL）" in prompt, (
        "the obligation must arrive as its own named section, so the model "
        "reads it as a requirement and not as part of the numbered list"
    )
    assert "Read/Grep" in prompt, (
        "the prompt must name the tools the model has to verify with"
    )
    assert "file:line" in prompt, (
        "the prompt must require the citation format the checker reads"
    )


def test_arch_prompt_requires_repo_fact_verification(tmp_path):
    """The arch prompt must ask for Read/Grep verification and file:line."""
    plan_dir = _plan_dir(tmp_path)
    tool = _CapturingTool()

    ArchGenerator(tool, plan_dir)._render_markdown()

    _assert_requires_verification(tool.first_prompt)


def test_test_design_prompt_requires_repo_fact_verification(tmp_path):
    """The test-design prompt must ask for the same verification.

    ``self_review_enabled=False`` keeps the second-pass reviewer out of
    the way: the prompt under test is the *generation* prompt, and the
    reviewer is a separate dispatch with its own prompt.
    """
    plan_dir = _plan_dir(tmp_path)
    tool = _CapturingTool()

    TestDesignGenerator(
        tool, plan_dir, self_review_enabled=False
    ).generate()

    _assert_requires_verification(tool.first_prompt)


def test_tasks_prompt_requires_repo_fact_verification(tmp_path):
    """The tasks prompt must ask for the same verification."""
    plan_dir = _plan_dir(tmp_path)
    tool = _CapturingTool()

    prompt, _system_instruction = TasksGenerator(
        tool, plan_dir, self_review_enabled=False
    )._build_plan_prompts()

    _assert_requires_verification(prompt)


def test_import_prompt_is_untouched(tmp_path):
    """The fast lane keeps its own contract.

    The import lane hands PDT a document instead of generating one from
    a PRD, and the plan's own wording ("R1.2 only for the three
    generation prompts") leaves it alone.  This is the negative control:
    it fails if the obligation is ever added to the import prompt too.
    """
    plan_dir = _plan_dir(tmp_path)
    tool = _CapturingTool()

    prompt, _system_instruction = TasksGenerator(
        tool, plan_dir, self_review_enabled=False, import_mode=True
    )._build_import_prompts()

    assert REPO_FACT_VERIFICATION_REQUIREMENT not in prompt, (
        "the import lane's prompt must not change (R1.2 scopes the "
        "obligation to the three generation prompts)"
    )
