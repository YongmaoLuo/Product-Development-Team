"""
Tests for ``TasksGenerator._backfill_files_to_modify_from_description``
(Principle 2 — 2026-08-19).

Background
----------
``framework/task_output_validator.py`` step-3 hard-rejects any
plan whose ``files_to_modify`` is ``[]`` or contains a path that
doesn't exist on disk. The post-read gate then aborts the dispatcher
with ``unfixable failure``.

The generator therefore backfills ``files_to_modify`` BEFORE the
validator sees it:
  1. Replace ``[]`` or missing with sentinel.
  2. Scan each task's description for relative source-file paths
     and merge them into ``files_to_modify`` (with hygiene rules).

This file pins that contract so LLM-output volatility cannot break
the plan-load path again.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def gen():
    """A TasksGenerator instance wired against an in-memory plan_dir.

    We don't need the LLM / coding tool to test this pure helper;
    only the helper method itself.
    """
    from tasks_generator import TasksGenerator

    tool = _StubCodingTool(response={})
    plan_dir = Path("/tmp/backfill-test-plan")
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "prd.md").write_text("# PRD\n", encoding="utf-8")
    return TasksGenerator(coding_tool=tool, plan_dir=plan_dir)


class _StubCodingTool:
    """Minimal stand-in for the coding tool — not exercised by these tests."""

    def __init__(self, response: dict):
        self._response = response

    def run_query(self, *args, **kwargs):  # pragma: no cover
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Backfill behavior
# ---------------------------------------------------------------------------


def test_backfill_replaces_empty_with_sentinel(gen):
    tasks = [{"id": "1", "title": "investigation", "description": "", "files_to_modify": []}]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert out[0]["files_to_modify"] == ["__UNKNOWN_MODIFICATIONS__"]


def test_backfill_replaces_missing_field_with_sentinel(gen):
    tasks = [{"id": "1", "title": "investigation", "description": ""}]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert out[0]["files_to_modify"] == ["__UNKNOWN_MODIFICATIONS__"]


def test_backfill_extracts_paths_from_description(gen):
    tasks = [
        {
            "id": "1",
            "title": "modify auth",
            "description": (
                "Touch backend/agent.py and backend/tests/unit/test_auth.py "
                "to fix the login flow."
            ),
            "files_to_modify": [],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert "__UNKNOWN_MODIFICATIONS__" in files
    assert "backend/agent.py" in files
    assert "backend/tests/unit/test_auth.py" in files


# ---------------------------------------------------------------------------
# Pass 5 (2026-09-20): clear a flagged test_command instead of shipping it
# ---------------------------------------------------------------------------
#
# The detector used to warn and leave the command in place. That argument
# was about not *blocking the plan*, which still holds — but shipping the
# command is a separate question, and `repair_generator` already answers
# it the other way: a structurally-unpassable command scores every honest
# ``TEST_RESULT: PASSED`` as a lie, whereas an empty one degrades to the
# audit second pass, which can actually pass.

#: The verbatim shape.
PROBE_CHAIN = (
    "cd ~/Documents/x && grep -n 'TODO' src/types.rs && "
    "ls -la target/lib.dylib 2>/dev/null && "
    "ls -la venv/lib/*.so 2>/dev/null && "
    "source venv/bin/activate && python3 -c \"import x\""
)


def test_a_flagged_command_is_cleared_not_shipped(gen):
    tasks = [{
        "id": "1", "title": "t", "description": "", "files_to_modify": [],
        "test_command": PROBE_CHAIN,
    }]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert out[0]["test_command"] == "", (
        "a command that can never exit 0 must not survive generation"
    )


def test_a_clean_command_survives(gen):
    tasks = [{
        "id": "1", "title": "t", "description": "", "files_to_modify": [],
        "test_command": "backend/.venv/bin/python3 -m pytest tests/x.py -v",
    }]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert out[0]["test_command"].endswith("pytest tests/x.py -v")


def test_a_flagged_command_in_the_list_form_is_cleared_too(gen):
    """The form the generator actually writes.

    The 2026-09-20 regeneration produced 17 tasks, every one carrying
    ``test_commands`` (a list). A pass that reads only ``test_command``
    sees none of them — which is how two provably vacuous commands
    survived a check that reported zero problems.
    """
    tasks = [{
        "id": "1", "title": "t", "description": "", "files_to_modify": [],
        "test_commands": [PROBE_CHAIN, "pytest tests/x.py -q"],
    }]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert out[0]["test_commands"] == ["pytest tests/x.py -q"]


def test_a_task_with_both_forms_has_the_offender_dropped_from_both(gen):
    tasks = [{
        "id": "1", "title": "t", "description": "", "files_to_modify": [],
        "test_commands": ["pytest tests/x.py -q"],
        "test_command": PROBE_CHAIN,
    }]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert out[0]["test_commands"] == ["pytest tests/x.py -q"]
    assert out[0]["test_command"] == ""


def test_a_clean_list_form_command_survives(gen):
    tasks = [{
        "id": "1", "title": "t", "description": "", "files_to_modify": [],
        "test_commands": ["cargo test -p native_ext --lib types"],
    }]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert out[0]["test_commands"] == ["cargo test -p native_ext --lib types"]


def test_clearing_happens_after_the_verification_only_tagging(gen):
    """Order matters: the tag keys on the task *having* a command.

    Clearing first would leave a sentinel-only task untagged, and the
    empty-output gate in ``agent.py`` would then block a task whose only
    deliverable was a written finding.
    """
    tasks = [{
        "id": "1", "title": "audit", "description": "",
        "files_to_modify": [], "test_command": PROBE_CHAIN,
    }]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert out[0]["verification_only"] is True
    assert out[0]["test_command"] == ""


def test_a_task_with_no_command_is_left_alone(gen):
    """Pass 5 must not invent the key on a task that never had one.

    A missing ``test_command`` is the dual-signal gate's problem, not
    this pass's — and adding an empty one here would make an absent
    field look handled, which is the ``setdefault(..., "")`` bug the
    repair path already fixed.
    """
    tasks = [{"id": "1", "title": "t", "description": "", "files_to_modify": []}]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert out[0].get("test_command") is None
    assert "verification_only" not in out[0]


def test_backfill_dedupes_with_existing(gen):
    tasks = [
        {
            "id": "1",
            "title": "modify auth",
            "description": "Touch backend/agent.py again.",
            "files_to_modify": ["backend/agent.py"],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    # No duplicates, no sentinel added because files_to_modify was non-empty.
    assert out[0]["files_to_modify"] == ["backend/agent.py"]


def test_backfill_skips_absolute_paths(gen):
    tasks = [
        {
            "id": "1",
            "title": "x",
            "description": "Touch /Users/whoami/foo.py to see if it works.",
            "files_to_modify": [],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert "/Users/whoami/foo.py" not in out[0]["files_to_modify"]
    assert "__UNKNOWN_MODIFICATIONS__" in out[0]["files_to_modify"]


def test_backfill_skips_urls(gen):
    tasks = [
        {
            "id": "1",
            "title": "x",
            "description": "See https://example.com/api/v1/foo.py for details.",
            "files_to_modify": [],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    # URL path was skipped. The non-URL part "foo.py" must NOT survive
    # by itself either because it's not preceded by a path separator.
    assert "https://example.com/api/v1/foo.py" not in out[0]["files_to_modify"]
    assert "foo.py" not in out[0]["files_to_modify"]
    assert "__UNKNOWN_MODIFICATIONS__" in out[0]["files_to_modify"]


def test_backfill_caps_extracted_paths_only(gen):
    """Cap applies ONLY to description-extracted paths, never to
    ``files_to_modify`` entries the LLM already wrote explicitly.
    The downstream ``_enforce_files_to_modify_limit`` helper splits
    tasks with >5 explicit files into children, so truncation here
    would lose data."""
    paths_in_desc = [f"src/file_{i}.py" for i in range(10)]
    explicit = ["src/explicit_a.py", "src/explicit_b.py", "src/explicit_c.py"]
    tasks = [
        {
            "id": "1",
            "title": "x",
            "description": "Touch " + " ".join(paths_in_desc),
            "files_to_modify": explicit,
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    # Explicit entries preserved verbatim (no truncation).
    for path in explicit:
        assert path in files
    # Extracted paths capped at 5.
    extracted = [f for f in files if f not in explicit]
    assert len(extracted) == 5
    # The remaining 5 description-paths are dropped — the cap kicks in.
    assert "src/file_9.py" not in files


def test_backfill_skips_non_task_dicts(gen):
    """Robust against malformed LLM output that yields a string or None."""
    tasks = [
        "this-is-a-string-not-a-dict",
        None,
        {"id": "1", "title": "ok", "description": "backend/agent.py", "files_to_modify": []},
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    # First two pass through unchanged; third gets sentinel + path
    assert out[0] == "this-is-a-string-not-a-dict"
    assert out[1] is None
    assert "__UNKNOWN_MODIFICATIONS__" in out[2]["files_to_modify"]
    assert "backend/agent.py" in out[2]["files_to_modify"]


def test_backfill_returns_same_list_in_place(gen):
    """The helper returns the input list (mutated in place) for chaining."""
    tasks = [{"id": "1", "title": "x", "description": "", "files_to_modify": []}]
    out = gen._backfill_files_to_modify_from_description(tasks)
    assert out is tasks


# ---------------------------------------------------------------------------
# 2026-12-21: a dotted directory (``.github/workflows/ci.yml``)
# ---------------------------------------------------------------------------
#
# The scanner's left boundary was ``\b``, and a word boundary cannot
# sit on a dot: in ``.github/workflows/ci.yml`` the boundary is between
# ``.`` and ``g``, so the match started at ``g`` and the extracted path
# was ``github/workflows/ci.yml`` — a path that exists nowhere. It was
# merged into ``files_to_modify``, the scope check did not cover it
# (the scope named ``.github/workflows/ci.yml``), and the round died on
# ``scope_violation``.

#: A path whose first segment starts with a dot.
DOTTED_PATH = ".github/workflows/ci.yml"

#: The corrupted form the old scanner produced for it.
DOTTED_TWIN = "github/workflows/ci.yml"


def test_backfill_keeps_the_leading_dot_of_a_dotted_directory(gen):
    """The dotted path is extracted whole, dot included."""
    tasks = [
        {
            "id": "1",
            "title": "ci",
            "description": "新建 `.github/workflows/ci.yml`：PR 必跑",
            "files_to_modify": [],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert DOTTED_PATH in files, (
        "the dotted path must reach files_to_modify with its leading dot; "
        f"got: {files}"
    )
    assert DOTTED_TWIN not in files, (
        "the dot-less form is not a path in this repo; it must not be "
        f"invented; got: {files}"
    )


def test_backfill_drops_the_dotless_twin_of_a_dotted_path(gen):
    """Both spellings in one description → the dotted one survives.

    The two spellings name one file. The dotted one is the path that
    exists on disk; the dot-less one is the corrupted spelling, and it
    is a path no scope covers — keeping it would put the round back
    where the bug put it.
    """
    tasks = [
        {
            "id": "1",
            "title": "ci",
            "description": (
                "新建 `.github/workflows/ci.yml`：PR 必跑"
                "（不要写成 github/workflows/ci.yml）"
            ),
            "files_to_modify": [],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert DOTTED_PATH in files, f"got: {files}"
    assert DOTTED_TWIN not in files, (
        "the dot-less twin must not reach files_to_modify; got: "
        f"{files}"
    )


def test_backfill_keeps_normal_paths_and_still_skips_absolute_ones(gen):
    """The dotted-path fix leaves the other two shapes alone.

    A normal relative path is still extracted whole, and an absolute
    path is still not mistaken for a repo-relative one (the scanner
    returns it without its leading slash, and the caller's guard drops
    it).
    """
    tasks = [
        {
            "id": "1",
            "title": "ci",
            "description": (
                "修改 backend/agent.py 与 .github/workflows/ci.yml，"
                "参考 /Users/whoami/foo.py。"
            ),
            "files_to_modify": [],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert "backend/agent.py" in files, f"got: {files}"
    assert DOTTED_PATH in files, f"got: {files}"
    assert "/Users/whoami/foo.py" not in files, f"got: {files}"
    assert "Users/whoami/foo.py" not in files, (
        "the tail of an absolute path is not a repo-relative path; "
        f"got: {files}"
    )


def test_backfill_never_rewrites_an_explicit_entry(gen):
    """What the model wrote is the model's declaration.

    The dot-less twin rule applies to *extracted* paths only: an entry
    the model put into ``files_to_modify`` itself is left exactly as it
    is, and the scope check (which sees the whole list) is what judges
    it.
    """
    tasks = [
        {
            "id": "1",
            "title": "ci",
            "description": "新建 `.github/workflows/ci.yml`：PR 必跑",
            "files_to_modify": [DOTTED_TWIN],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert DOTTED_TWIN in files, (
        "an explicit entry is never rewritten by this helper; got: "
        f"{files}"
    )
    assert DOTTED_PATH in files, f"got: {files}"


def test_path_regex_matches_a_dotted_path_whole():
    """The scanner's own contract, one level below the helper.

    The helper's tests above pin what reaches ``files_to_modify``; this
    one pins the shape of the match itself, so a future change to the
    regex cannot quietly re-cut the path.
    """
    from tasks_generator import TasksGenerator

    assert TasksGenerator._PATH_REGEX.findall(
        "新建 `.github/workflows/ci.yml`：PR 必跑"
    ) == [DOTTED_PATH]


# ---------------------------------------------------------------------------
# 2026-12-21: a relative-path prefix is not part of the path
# ---------------------------------------------------------------------------
#
# The dotted-directory branch also swallowed the relative-path
# prefixes: ``./backend/main.py`` came back whole, and
# ``../scripts/frontend-prod.sh`` with its ``../``.  A scope entry
# names the path *without* the prefix (``backend/``, ``scripts/``), so
# the prefixed form matches no scope — the same ``scope_violation``
# the dotted directory was, one shape later.  The prefix must not
# travel into the extracted path.


def test_backfill_drops_a_relative_path_prefix(gen):
    """``./backend/main.py`` is the path ``backend/main.py``."""
    tasks = [
        {
            "id": "1",
            "title": "main",
            "description": "修改 ./backend/main.py 里的入口。",
            "files_to_modify": [],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert "backend/main.py" in files, f"got: {files}"
    assert "./backend/main.py" not in files, (
        "a relative-path prefix is not part of the path; got: "
        f"{files}"
    )


def test_backfill_drops_a_parent_relative_path_prefix(gen):
    """``../scripts/frontend-prod.sh`` is ``scripts/frontend-prod.sh``.

    This is the shape a real description used: the 20261117-Tailscale
    plan's task 8 wrote ``../scripts/frontend-prod.sh`` in its 修改位置
    section, and the file it declared was
    ``scripts/frontend-prod.sh``.
    """
    tasks = [
        {
            "id": "1",
            "title": "frontend prod",
            "description": "修改 ../scripts/frontend-prod.sh 里的前端产物路径。",
            "files_to_modify": [],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert "scripts/frontend-prod.sh" in files, f"got: {files}"
    assert "../scripts/frontend-prod.sh" not in files, (
        "a parent-relative prefix is not part of the path; got: "
        f"{files}"
    )


def test_backfill_drops_an_ellipsis_prefix(gen):
    """``...main.py`` is the path ``main.py``."""
    tasks = [
        {
            "id": "1",
            "title": "main",
            "description": "修改 ...main.py 里的入口。",
            "files_to_modify": [],
        }
    ]
    out = gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert "main.py" in files, f"got: {files}"
    assert "...main.py" not in files, (
        "an ellipsis is not part of the path; got: "
        f"{files}"
    )


# ---------------------------------------------------------------------------
# The same fix, end to end: the public entry point and the scope check
# ---------------------------------------------------------------------------
#
# The helper-level tests above pin the extraction.  This one pins the
# *live path*: ``TasksGenerator.generate()`` writes the task list, and
# the list is checked against the scope map before it reaches disk.  A
# dotted path used to arrive at that check as ``github/workflows/ci.yml``
# — a path the scope did not cover — and the round died on
# ``scope_violation``.


class _ScopeFakeTool:
    """A coding tool that answers the estimate and the synthesis.

    The stages are told apart by the system instruction they go out
    with — the same constants the production code passes — so a stage
    that asked with the wrong instruction gets the wrong answer and
    fails the test rather than quietly passing.
    """

    def __init__(self, estimate_reply, synthesis_reply):
        self._estimate_reply = estimate_reply
        self._synthesis_reply = synthesis_reply
        #: The stages that ran, in order.
        self.stages = []

    def query(self, *args, **kwargs):  # pragma: no cover — unused
        raise NotImplementedError

    def query_json(self, *args, **kwargs):
        from tasks_generator import SCOPE_ESTIMATE_SYSTEM_INSTRUCTION

        system_instruction = kwargs.get("system_instruction") or (
            args[1] if len(args) > 1 else ""
        )
        if system_instruction == SCOPE_ESTIMATE_SYSTEM_INSTRUCTION:
            stage, reply = "estimate", self._estimate_reply
        else:
            stage, reply = "synthesis", self._synthesis_reply
        self.stages.append(stage)
        # A copy every time: the pipeline edits the reply in place, so
        # handing back the same object twice would let one stage's
        # edits land in the next stage's answer.
        return copy.deepcopy(reply)


def test_generate_writes_the_dotted_path_it_found_in_the_description(
    tmp_path, monkeypatch,
):
    """A dotted path in a description must not cost the round.

    The scope map names the dotted file; the task's description names
    it too; the list the generator writes must carry it whole, and the
    scope check must find nothing to complain about.
    """
    from tasks_generator import TasksGenerator

    monkeypatch.setattr(
        TasksGenerator, "_run_preflight_gate", lambda self: None,
    )
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    tool = _ScopeFakeTool(
        {"scopes": [{"scope_key": "T1", "files": [DOTTED_PATH]}]},
        {
            "requirement": "调整 CI 工作流的触发条件",
            "tasks": [
                {
                    "id": "1",
                    "title": "调整 CI 工作流的触发条件",
                    "description": "新建 `.github/workflows/ci.yml`：PR 必跑",
                    "files_to_modify": [],
                    "scope_key": "T1",
                    "depends_on": [],
                    "test_command": "pytest backend/tests/unit",
                }
            ],
        },
    )
    gen = TasksGenerator(
        coding_tool=tool,
        plan_dir=plan_dir,
        self_review_enabled=False,
        import_mode=False,
    )

    gen.generate()

    written = json.loads(
        (plan_dir / "tasks.json").read_text(encoding="utf-8")
    )
    files = written["tasks"][0]["files_to_modify"]
    assert DOTTED_PATH in files, f"got: {files}"
    assert DOTTED_TWIN not in files, f"got: {files}"
    assert tool.stages == ["estimate", "synthesis"], (
        "a list that stays inside its scope must not cost a rewrite; got: "
        f"{tool.stages}"
    )


def test_generate_writes_the_unprefixed_path_it_found_in_the_description(
    tmp_path, monkeypatch,
):
    """A relative-path prefix must not cost the round either.

    The scope map names a directory (``backend/``); the description
    names the file through a prefix (``./backend/main.py``).  The list
    the generator writes must carry the path the scope covers, and the
    scope check must find nothing to complain about.
    """
    from tasks_generator import TasksGenerator

    monkeypatch.setattr(
        TasksGenerator, "_run_preflight_gate", lambda self: None,
    )
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    tool = _ScopeFakeTool(
        {"scopes": [{"scope_key": "T1", "files": ["backend/"]}]},
        {
            "requirement": "调整服务入口的启动参数",
            "tasks": [
                {
                    "id": "1",
                    "title": "调整服务入口的启动参数",
                    "description": "修改 ./backend/main.py 里的入口。",
                    "files_to_modify": [],
                    "scope_key": "T1",
                    "depends_on": [],
                    "test_command": "pytest backend/tests/unit",
                }
            ],
        },
    )
    gen = TasksGenerator(
        coding_tool=tool,
        plan_dir=plan_dir,
        self_review_enabled=False,
        import_mode=False,
    )

    gen.generate()

    written = json.loads(
        (plan_dir / "tasks.json").read_text(encoding="utf-8")
    )
    files = written["tasks"][0]["files_to_modify"]
    assert "backend/main.py" in files, f"got: {files}"
    assert "./backend/main.py" not in files, f"got: {files}"
    assert tool.stages == ["estimate", "synthesis"], (
        "a list that stays inside its scope must not cost a rewrite; got: "
        f"{tool.stages}"
    )


# ---------------------------------------------------------------------------
# 2026-12-28: a module-path match must never be a partial token
# ---------------------------------------------------------------------------
#
# Plan 20261228-pdt-optimization-prd died twice with
# ``scope violation: id=13 -> docs/framework-.py``.  The generator
# fabricated that path itself: the extensionless-module pass (pass 2b)
# matched ``docs/framework-`` — the module regex backtracked the last
# segment of ``docs/framework-map/annotations.json`` down to the ``-``,
# which the trailing ``\b`` still accepted because ``-`` is not a word
# character — and appended ``.py``.  ``docs/`` exists, so the "parent
# exists → file to be created" rule accepted the fabricated path, and
# the scope check then rejected the whole plan.
#
# The fix has two halves and both are pinned below: the regex boundary
# refuses to continue into the same token, and pass 2b refuses a
# candidate whose tail is truncated (or whose path is an existing
# directory).


@pytest.fixture
def repo_gen(tmp_path):
    """A generator whose plan_dir sits inside a synthetic repo.

    ``_find_repo_root`` walks up from ``plan_dir`` and stops at the
    first ancestor holding a ``.git`` directory, so pass 2b's
    parent-exists guard is active.  The tree mirrors the repo that
    produced the violation: a real ``docs/framework-map/`` directory
    (so a fabricated ``docs/….py`` WOULD pass the parent guard) and a
    real ``backend/failure_miner/`` package directory (so a genuine
    extensionless module path still backfills).
    """
    from tasks_generator import TasksGenerator

    (tmp_path / ".git").mkdir()
    framework_map = tmp_path / "docs" / "framework-map"
    framework_map.mkdir(parents=True)
    (framework_map / "annotations.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "backend" / "failure_miner").mkdir(parents=True)
    plan_dir = tmp_path / "plans" / "plan-x"
    plan_dir.mkdir(parents=True)
    (plan_dir / "prd.md").write_text("# PRD\n", encoding="utf-8")
    return TasksGenerator(
        coding_tool=_StubCodingTool(response={}), plan_dir=plan_dir
    )


def test_module_path_regex_never_matches_a_partial_token():
    """The scanner's contract, one level below the helper.

    A module path that is really a longer path must not match at all —
    not even a truncated prefix of it.
    """
    from tasks_generator import TasksGenerator

    regex = TasksGenerator._MODULE_PATH_REGEX
    # The two shapes that produced ``docs/framework-.py``:
    assert regex.findall("docs/framework-map/annotations.json") == []
    assert regex.findall("docs/framework-map/") == []
    # A bare path is still a path — pass 2b decides what to do with it:
    assert regex.findall("docs/framework-map") == ["docs/framework-map"]
    # And a real module path still matches whole:
    assert regex.findall("backend/failure_miner/normalizer") == [
        "backend/failure_miner/normalizer"
    ]


def test_backfill_does_not_fabricate_a_partial_module_path(repo_gen):
    """``docs/framework-map/annotations.json`` must not yield
    ``docs/framework-.py``.

    This is the production entry: the helper the generator calls on
    every task it writes.
    """
    tasks = [
        {
            "id": "13",
            "title": "update framework map",
            "description": (
                "## 修改位置\n"
                "- 更新 `docs/framework-map/annotations.json`\n"
                "- 更新 `docs/framework-map/` 下的产物"
            ),
            "files_to_modify": [],
        }
    ]
    out = repo_gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert "docs/framework-.py" not in files, f"got: {files}"
    assert not any(
        f.startswith("docs/framework") and f.endswith(".py") for f in files
    ), f"got: {files}"
    # The real file the description names is still extracted:
    assert "docs/framework-map/annotations.json" in files, f"got: {files}"


def test_backfill_does_not_fabricate_a_sibling_of_an_existing_directory(
    repo_gen,
):
    """``docs/framework-map`` is a real DIRECTORY.

    ``docs/framework-map.py`` would be a sibling file that exists
    nowhere — the same fabrication, one shape later.
    """
    tasks = [
        {
            "id": "13",
            "title": "update framework map",
            "description": (
                "## 修改位置\n"
                "- 更新 `docs/framework-map` 下的产物"
            ),
            "files_to_modify": [],
        }
    ]
    out = repo_gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert "docs/framework-map.py" not in files, f"got: {files}"


def test_backfill_does_not_fabricate_a_module_from_a_truncated_token(repo_gen):
    """A path cut off mid-word, with a CJK character right after it.

    The regex boundary cannot see that continuation — the lookahead is
    ASCII-only, and ``\\b`` holds because ``-`` is not a word character
    — so pass 2b has to refuse the truncated tail itself.  The path is
    written WITHOUT backticks on purpose: a backtick after the ``-``
    makes ``\\b`` fail, so the regex would not match at all and the
    test would pass without ever reaching the guard.
    """
    tasks = [
        {
            "id": "13",
            "title": "update framework map",
            "description": (
                "## 修改位置\n"
                "- 修正 docs/framework-条目"
            ),
            "files_to_modify": [],
        }
    ]
    out = repo_gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert "docs/framework-.py" not in files, f"got: {files}"
    assert not any(
        f.startswith("docs/framework") and f.endswith(".py") for f in files
    ), f"got: {files}"


def test_backfill_still_backfills_a_real_extensionless_module_path(repo_gen):
    """The fix must not cost the behaviour the pass exists for.

    ``backend/failure_miner/normalizer`` is a module path with no
    extension and its parent directory exists in the repo, so pass 2b
    still backfills ``backend/failure_miner/normalizer.py``.
    """
    tasks = [
        {
            "id": "1",
            "title": "new module",
            "description": (
                "## 修改位置\n"
                "- 新建模块 `backend/failure_miner/normalizer`"
            ),
            "files_to_modify": [],
        }
    ]
    out = repo_gen._backfill_files_to_modify_from_description(tasks)
    files = out[0]["files_to_modify"]
    assert "backend/failure_miner/normalizer.py" in files, f"got: {files}"
