"""
Optional ``extra_review_context`` injection into the self-review prompt.

Background (plan task 4 / upstream decision point R1.4)
-------------------------------------------------------
The repo fact-check findings must reach the self-review so the LLM
rewrites the document around them.  ``run_doc_self_review`` had
exactly **one** injection point — the upstream document — so there was
nowhere to put a *second*, independent body of context.  This module
adds an optional ``extra_review_context`` that lands in the prompt as
its own section.

What is pinned here:

  1. the injected text lands in the prompt as its **own section**,
     positioned after the upstream block and before the document under
     review;
  2. an absent / empty injection leaves the prompt **byte-identical**
     to the prompt this tree produced before the feature existed — the
     frozen digests below were taken from the pre-change tree, so the
     "unchanged" claim is not a tautology over the new default value;
  3. the JSON output contract (``findings`` / ``fixed_content``) and
     the returned report's key set are untouched by the injection.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from self_review import _build_prompt, run_doc_self_review  # noqa: E402


_CONTENT = "# 架构\n\n正文"
_UPSTREAM = "# PRD\n\n上游正文"
_EXTRA = "## 仓库事实核验\n- bad.py:9"

# Digests of the prompts this tree produced **before** ``extra_review_context``
# existed.  They were taken from the pre-change ``backend/self_review.py``
# (git HEAD) loaded as a separate module, so they are the reference the
# "no injection -> byte-identical prompt" contract is measured against —
# not a tautology over the new default value.
_FROZEN_WITH_UPSTREAM = (
    "2adeca21b91607bde77b1c09a3347e8270b2b2657296f27085b36aa47c3c5749"
)
_FROZEN_NO_UPSTREAM = (
    "30cad3ebcecc0e491606a5f7fcc93b97e6a5934d8f23ada85d97c90fd1e1388e"
)


def _run_self_review(**kwargs):
    """Run the self-review against a fake tool.

    Returns ``(report, captured_prompts)``.  The fake tool always
    answers with a well-formed review JSON so the call completes on the
    first attempt.
    """
    captured = []

    class _Tool:
        def query(self, prompt, **_kwargs):
            captured.append(prompt)
            return json.dumps(
                {"findings": [], "fixed_content": _CONTENT},
                ensure_ascii=False,
            )

    report = run_doc_self_review(
        doc_content=_CONTENT,
        doc_type="arch",
        coding_tool=_Tool(),
        **kwargs,
    )
    return report, captured


def _first_prompt(**kwargs) -> str:
    _report, captured = _run_self_review(**kwargs)
    assert captured, "the fake coding tool was never called"
    return captured[0]


# ---------------------------------------------------------------------------
# 1. The injected context shows up as its own section
# ---------------------------------------------------------------------------


def test_extra_context_appears_as_its_own_section():
    """The injection is a section of its own, between upstream and doc."""
    prompt = _first_prompt(
        upstream_content=_UPSTREAM,
        upstream_label="PRD",
        extra_review_context=_EXTRA,
    )

    # Present exactly once — no accidental duplication.
    assert prompt.count(_EXTRA) == 1

    upstream_at = prompt.index("## 上游文档（PRD）")
    extra_at = prompt.index(_EXTRA)
    doc_at = prompt.index("## 待审文档（arch）")
    assert upstream_at < extra_at < doc_at

    # "Own section" == separated from its neighbours by a blank line.
    assert f"{_UPSTREAM}\n\n{_EXTRA}\n\n## 待审文档（arch）" in prompt


# ---------------------------------------------------------------------------
# 2. No injection -> byte-identical prompt
# ---------------------------------------------------------------------------


def test_no_extra_context_leaves_prompt_unchanged():
    """None / empty / blank injections leave the prompt untouched."""
    legacy = _build_prompt(
        doc_type="arch",
        content=_CONTENT,
        upstream_content=_UPSTREAM,
        upstream_label="PRD",
    )

    for empty in (None, "", "   ", "\n"):
        assert _build_prompt(
            doc_type="arch",
            content=_CONTENT,
            upstream_content=_UPSTREAM,
            upstream_label="PRD",
            extra_review_context=empty,
        ) == legacy, f"extra_review_context={empty!r} changed the prompt"

    # The legacy prompt is the pre-change prompt, byte for byte.
    assert hashlib.sha256(legacy.encode("utf-8")).hexdigest() == (
        _FROZEN_WITH_UPSTREAM
    )
    no_upstream = _build_prompt(
        doc_type="prd",
        content=_CONTENT,
        upstream_content=None,
        upstream_label="上游文档",
    )
    assert hashlib.sha256(no_upstream.encode("utf-8")).hexdigest() == (
        _FROZEN_NO_UPSTREAM
    )

    # Same through the runtime path.
    assert _first_prompt(
        upstream_content=_UPSTREAM, upstream_label="PRD"
    ) == _first_prompt(
        upstream_content=_UPSTREAM,
        upstream_label="PRD",
        extra_review_context=None,
    )


# ---------------------------------------------------------------------------
# 3. The JSON output contract is unaffected
# ---------------------------------------------------------------------------


def test_extra_context_does_not_change_json_contract():
    """The prompt still asks for findings + fixed_content, identically."""
    without = _first_prompt(
        upstream_content=_UPSTREAM,
        upstream_label="PRD",
    )
    with_extra = _first_prompt(
        upstream_content=_UPSTREAM,
        upstream_label="PRD",
        extra_review_context=_EXTRA,
    )

    for prompt in (without, with_extra):
        assert '"findings"' in prompt
        assert '"fixed_content"' in prompt

    # The whole output-requirements block is byte-identical.
    def _output_block(prompt: str) -> str:
        start = prompt.index("## 输出要求")
        end = prompt.index("## 重要约束")
        return prompt[start:end]

    assert _output_block(with_extra) == _output_block(without)

    # The returned report keeps the very same key set.
    report_without, _ = _run_self_review(
        upstream_content=_UPSTREAM,
        upstream_label="PRD",
    )
    report_with, _ = _run_self_review(
        upstream_content=_UPSTREAM,
        upstream_label="PRD",
        extra_review_context=_EXTRA,
    )
    assert set(report_with) == set(report_without)
    assert report_with["findings"] == report_without["findings"]
    assert report_with["fixed_content"] == report_without["fixed_content"]
