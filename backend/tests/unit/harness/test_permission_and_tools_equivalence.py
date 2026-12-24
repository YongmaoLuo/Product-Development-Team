"""What a backend can do with the permission mode and the tools it is asked for.

Two backends, two vocabularies
===============================

A dispatch asks for one thing in the vocabulary of the claude CLI: a
*permission mode* (``default`` / ``acceptEdits`` / ``plan`` /
``bypassPermissions``) and a set of *tools* the run may use.  The
MiniMax Code CLI has a vocabulary of its own for both, and the two do
not line up:

* ``mcode exec --permission`` accepts exactly ``smart``, ``full`` and
  ``off`` -- its own ``--help`` says so -- and two of the four claude
  modes have no counterpart there at all;
* ``mcode exec`` has no ``--allowedTools`` at all, so a request that
  names the tools the run may use cannot be honoured by narrowing the
  command line.  It can only be honoured by refusing the dispatch, or
  by a hook that refuses the tools that were not on the list.

A difference that is written down is a difference somebody can plan
around.  A difference that is silently closed is a task that runs with
permissions nobody asked for -- which is the failure this file exists to
make impossible.

What is pinned here
===================

1. the two tables -- the permission modes and the tools -- say what they
   claim, for every row, with a level and a note;
2. a request that asks for something the backend cannot do is REFUSED,
   by name, before a command line exists: the refusal never quietly
   becomes a different permission;
3. the tool whitelist is refused before the run rather than honoured by
   accident;
4. a read-only task is refused at the write, by the guard that is
   installed for it.

No process is spawned to build a command line and no ``Popen`` is
mocked (test decision point 2): the command line is the whole
observable.  The one place a process IS spawned is the read-only proof
at the end, and it is spawned on purpose: the contract under test
there is an exit code, so the only honest way to check one is to make
the process produce it -- the same black box the guard plugin's own
file uses.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from harness import claude as claude_adapter
from harness import contract
from harness import mcode as mcode_adapter
from harness.claude import ClaudeHarness
from harness.contract import HarnessConfigError, TaskInvocation
from harness.mcode import McodeHarness
from usage_registry import plan_usage_context


#: The four permission modes a request may name.
#:
#: They are the claude CLI's own modes, and they are the whole
#: vocabulary: a mode outside this set is refused by name rather than
#: guessed at, because a guess is how a request ends up running with a
#: permission nobody asked for.
MODES = ("default", "acceptEdits", "plan", "bypassPermissions")

#: The three levels an equivalence row may carry.
LEVELS = ("equivalent", "partial", "missing")


# ---------------------------------------------------------------------------
# 1. The vocabulary the request speaks
# ---------------------------------------------------------------------------


def test_the_request_names_the_four_permission_modes():
    """The modes are a closed set, and the set is written down."""
    assert tuple(mode.value for mode in contract.PermissionMode) == MODES


def test_the_levels_are_a_closed_set_too():
    """A level that is not one of the three would say nothing."""
    assert tuple(level.value for level in contract.EquivalenceLevel) == LEVELS


def test_a_request_starts_out_unattended():
    """The default is the mode that lets a run work with nobody watching.

    Every dispatch PDT makes is unattended by construction, so the
    default has to be the permissive mode -- and it has to be the
    default, not something a caller has to remember to ask for.
    """
    request = TaskInvocation(prompt="p")

    assert request.permission_mode == contract.PermissionMode.BYPASS_PERMISSIONS
    assert request.permission_mode == "bypassPermissions"


def test_a_request_asks_for_no_tool_and_no_skill_by_default():
    """Nothing is required until something requires it."""
    request = TaskInvocation(prompt="p")

    assert request.required_tools == ()
    assert request.required_skills == ()


# ---------------------------------------------------------------------------
# 2. The permission-mode table
# ---------------------------------------------------------------------------


def test_the_table_has_one_row_for_every_mode():
    """A mode with no row is a mode nobody has answered for."""
    assert set(mcode_adapter.PERMISSION_MODE_EQUIVALENTS) == set(MODES)


def test_every_row_carries_a_level_and_a_note():
    """A row that does not say how close it is says nothing at all."""
    for mode, row in mcode_adapter.PERMISSION_MODE_EQUIVALENTS.items():
        assert row["level"] in LEVELS, mode
        assert row["note"].strip(), mode


def test_bypass_permissions_is_the_full_permission():
    """The unattended mode is the same permission on both backends."""
    row = mcode_adapter.PERMISSION_MODE_EQUIVALENTS["bypassPermissions"]

    assert row["mcode_value"] == "full"
    assert row["level"] == "equivalent"


def test_default_is_the_smart_permission_and_only_partly_the_same():
    """The asking mode is not the same permission, and the row says so.

    claude's ``default`` asks a person; ``mcode exec`` has nobody to
    ask, and its ``smart`` policy decides on its own.  That is close
    enough to run the task and far enough from the same thing to be
    worth writing down.
    """
    row = mcode_adapter.PERMISSION_MODE_EQUIVALENTS["default"]

    assert row["mcode_value"] == "smart"
    assert row["level"] == "partial"


@pytest.mark.parametrize("mode", ["acceptEdits", "plan"])
def test_the_modes_minimax_code_cannot_run_have_no_value(mode):
    """A mode with no counterpart carries no value at all.

    Not a value that means "the closest thing": a value, because the
    closest thing to "accept the edits and ask about the rest" is a
    permission that does something else.
    """
    row = mcode_adapter.PERMISSION_MODE_EQUIVALENTS[mode]

    assert row["mcode_value"] is None
    assert row["level"] == "missing"


def test_every_value_the_table_names_is_one_the_cli_accepts():
    """``mcode exec --help`` says: "permission policy: smart, full, or off".

    A value the CLI does not accept is a command line that cannot run,
    so the table may only name the three the CLI documents.
    """
    assert set(mcode_adapter.MCODE_PERMISSION_VALUES) == {"smart", "full", "off"}

    for mode, row in mcode_adapter.PERMISSION_MODE_EQUIVALENTS.items():
        value = row["mcode_value"]
        assert value is None or value in mcode_adapter.MCODE_PERMISSION_VALUES, mode


def test_the_off_policy_is_not_reachable_from_a_claude_request():
    """mcode's third policy has no claude mode behind it.

    It is in the CLI's list, so it has to be in the CLI's list here --
    but no row of the table may use it, because no claude mode means
    "off".
    """
    used = {row["mcode_value"] for row in mcode_adapter.PERMISSION_MODE_EQUIVALENTS.values()}

    assert "off" not in used


# ---------------------------------------------------------------------------
# 3. The tool table
# ---------------------------------------------------------------------------


def test_the_tool_table_covers_the_core_tools():
    """Every tool a request may name has an answer."""
    assert set(mcode_adapter.TOOL_EQUIVALENCE) == set(contract.CLAUDE_CORE_TOOLS)


def test_every_tool_row_carries_a_level_and_a_note():
    """A tool row that does not say how close it is says nothing."""
    for tool, row in mcode_adapter.TOOL_EQUIVALENCE.items():
        assert row["level"] in LEVELS, tool
        assert row["note"].strip(), tool


def test_a_tool_the_backend_lacks_has_no_counterpart():
    """MiniMax Code has no notebook tool at all.

    It has ``write``, ``edit``, ``apply_patch`` and friends -- file
    tools -- but nothing that edits a notebook cell, so a task that
    needs one cannot be run by this backend.
    """
    row = mcode_adapter.TOOL_EQUIVALENCE["NotebookEdit"]

    assert row["mcode_tool"] is None
    assert row["level"] == "missing"


def test_the_tools_that_carry_over_name_the_minimax_code_tool():
    """The row names the tool that takes the call."""
    assert mcode_adapter.TOOL_EQUIVALENCE["Bash"]["mcode_tool"] == "bash"
    assert mcode_adapter.TOOL_EQUIVALENCE["Read"]["mcode_tool"] == "read"
    assert mcode_adapter.TOOL_EQUIVALENCE["Edit"]["mcode_tool"] == "edit"
    assert mcode_adapter.TOOL_EQUIVALENCE["Write"]["mcode_tool"] == "write"
    assert mcode_adapter.TOOL_EQUIVALENCE["Grep"]["mcode_tool"] == "grep"
    assert mcode_adapter.TOOL_EQUIVALENCE["Glob"]["mcode_tool"] == "glob"
    assert mcode_adapter.TOOL_EQUIVALENCE["WebFetch"]["mcode_tool"] == "web_fetch"
    assert mcode_adapter.TOOL_EQUIVALENCE["WebSearch"]["mcode_tool"] == "web_search"
    assert mcode_adapter.TOOL_EQUIVALENCE["Task"]["mcode_tool"] == "task"
    assert mcode_adapter.TOOL_EQUIVALENCE["TodoWrite"]["mcode_tool"] == "todowrite"


def test_the_tools_that_are_the_same_thing_are_marked_as_such():
    """An exact carry-over is not "close enough"."""
    for tool in ("Edit", "Glob", "WebFetch", "WebSearch"):
        assert mcode_adapter.TOOL_EQUIVALENCE[tool]["level"] == "equivalent", tool


def test_a_tool_that_is_only_partly_the_same_says_what_differs():
    """The differences that matter are written into the row.

    MiniMax Code's ``write`` and ``read`` take the file under
    ``path`` where claude's take it under ``file_path``, and its
    ``bash`` starts every call in the same directory rather than
    carrying a shell across calls.  A row that only said "partial"
    would leave the reader to find out.
    """
    assert mcode_adapter.TOOL_EQUIVALENCE["Write"]["level"] == "partial"
    assert "file_path" in mcode_adapter.TOOL_EQUIVALENCE["Write"]["note"]

    assert mcode_adapter.TOOL_EQUIVALENCE["Read"]["level"] == "partial"
    assert "file_path" in mcode_adapter.TOOL_EQUIVALENCE["Read"]["note"]

    assert mcode_adapter.TOOL_EQUIVALENCE["Bash"]["level"] == "partial"


# ---------------------------------------------------------------------------
# 4. The refusal -- a permission mode the backend cannot run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["acceptEdits", "plan"])
def test_a_mode_the_backend_cannot_run_is_refused_by_name(mode):
    """The refusal names the mode and says it is missing."""
    harness = McodeHarness()

    with pytest.raises(HarnessConfigError) as excinfo:
        harness.build_invocation(TaskInvocation(prompt="p", permission_mode=mode))

    message = str(excinfo.value)

    # The mode that could not be honoured.
    assert mode in message
    # The level it stands at.
    assert "missing" in message
    # The mode that would have worked, so the caller can pick one.
    assert "bypassPermissions" in message


@pytest.mark.parametrize("mode", ["acceptEdits", "plan"])
def test_the_refusal_is_not_a_silent_downgrade(mode):
    """No command line is built at all.

    The failure this guards against is the quiet one: the backend has
    no equivalent for the mode, so it runs the task under a different
    permission and says nothing.  There is no argv to inspect here --
    the refusal happens while the command line is being built, so
    nothing was spawned and nothing was downgraded.
    """
    harness = McodeHarness()

    with pytest.raises(HarnessConfigError) as excinfo:
        harness.build_invocation(TaskInvocation(prompt="p", permission_mode=mode))

    message = str(excinfo.value)
    assert "--permission full" not in message, (
        "the refusal offered a permission the task did not ask for"
    )


def test_the_unattended_task_still_runs_with_the_full_permission():
    """The refusal is about the modes that are missing, not about all of them."""
    argv = McodeHarness().build_invocation(TaskInvocation(prompt="p")).argv

    assert argv[argv.index("--permission") + 1] == "full"


def test_the_default_mode_runs_with_the_smart_permission():
    """A mode with a partial equivalent runs under it, and under nothing else."""
    argv = McodeHarness().build_invocation(
        TaskInvocation(prompt="p", permission_mode="default")
    ).argv

    assert argv[argv.index("--permission") + 1] == "smart"


# ---------------------------------------------------------------------------
# 5. The refusal -- a tool the backend does not have
# ---------------------------------------------------------------------------


def test_a_required_tool_the_backend_lacks_is_refused_by_name():
    """The tool is named, so the caller knows what to change."""
    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(
            TaskInvocation(prompt="p", required_tools=("NotebookEdit",))
        )

    message = str(excinfo.value)

    assert "NotebookEdit" in message
    assert "missing" in message


def test_a_required_tool_the_backend_has_runs():
    """A tool the backend has is not a reason to refuse."""
    invocation = McodeHarness().build_invocation(
        TaskInvocation(prompt="p", required_tools=("Read", "Bash"))
    )

    assert invocation.argv


def test_a_tool_that_is_only_partly_the_same_is_not_a_refusal():
    """A difference that is written down is not a missing tool.

    ``Grep`` is partial -- MiniMax Code's takes a pattern where
    claude's takes a regular expression -- and the task still runs.
    The row is where the difference is reported.
    """
    invocation = McodeHarness().build_invocation(
        TaskInvocation(prompt="p", required_tools=("Grep",))
    )

    assert invocation.argv


def test_a_tool_outside_the_vocabulary_is_refused_by_name():
    """A tool nobody has is a tool the task cannot be run with."""
    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(
            TaskInvocation(prompt="p", required_tools=("Frobnicator",))
        )

    assert "Frobnicator" in str(excinfo.value)


def test_a_task_that_needs_a_skill_the_backend_cannot_load_is_refused_by_name(
    monkeypatch,
):
    """The skill is named, so the caller knows what to change."""
    from harness import mcode

    monkeypatch.setattr(mcode, "SKILL_SUPPORT", "none")

    with pytest.raises(HarnessConfigError) as excinfo:
        mcode.McodeHarness().build_invocation(
            TaskInvocation(prompt="p", required_skills=("code-review",))
        )

    assert "code-review" in str(excinfo.value)


def test_a_task_that_needs_a_skill_the_backend_can_load_runs():
    """Both backends load skills natively, so the requirement is met."""
    invocation = McodeHarness().build_invocation(
        TaskInvocation(prompt="p", required_skills=("code-review",))
    )

    assert invocation.argv


# ---------------------------------------------------------------------------
# 6. The claude backend, which is the reference for both vocabularies
# ---------------------------------------------------------------------------


def test_claude_runs_the_four_modes_it_documents():
    """The claude CLI is where the vocabulary comes from."""
    assert set(claude_adapter.CLAUDE_PERMISSION_MODES) == set(MODES)

    for mode in claude_adapter.CLAUDE_PERMISSION_MODES:
        argv = ClaudeHarness().build_invocation(
            TaskInvocation(prompt="p", permission_mode=mode)
        ).argv
        assert argv[argv.index("--permission-mode") + 1] == mode


def test_claude_starts_out_unattended():
    """The default command line does not change."""
    argv = ClaudeHarness().build_invocation(TaskInvocation(prompt="p")).argv

    assert argv[argv.index("--permission-mode") + 1] == "bypassPermissions"


def test_a_mode_outside_the_vocabulary_is_refused_by_name():
    """A mode nobody can spell is refused, and the legal ones are named."""
    with pytest.raises(HarnessConfigError) as excinfo:
        ClaudeHarness().build_invocation(
            TaskInvocation(prompt="p", permission_mode="yolo")
        )

    message = str(excinfo.value)

    assert "yolo" in message
    for mode in claude_adapter.CLAUDE_PERMISSION_MODES:
        assert mode in message


def test_claude_has_every_core_tool():
    """The vocabulary is claude's own, so it has all of them."""
    for tool in contract.CLAUDE_CORE_TOOLS:
        invocation = ClaudeHarness().build_invocation(
            TaskInvocation(prompt="p", required_tools=(tool,))
        )
        assert invocation.argv, tool


# ---------------------------------------------------------------------------
# 7. The tool whitelist, which mcode cannot narrow on the command line
# ---------------------------------------------------------------------------


def test_the_backends_disagree_about_the_tool_whitelist():
    """Only claude can narrow the tool set from the command line."""
    assert McodeHarness().capabilities().tool_whitelist is False
    assert ClaudeHarness().capabilities().tool_whitelist is True


def test_a_tool_whitelist_is_refused_before_the_run():
    """The refusal names the capability, the evidence and the tools."""
    from coding_tool import _check_tool_whitelist

    with pytest.raises(HarnessConfigError) as excinfo:
        _check_tool_whitelist(McodeHarness(), ["Bash", "Read"])

    message = str(excinfo.value)

    assert "tool_whitelist" in message
    assert "mcode" in message
    assert "capabilities()" in message
    assert "tool_whitelist=False" in message
    assert "allowed_tools" in message
    assert "Bash" in message


def test_a_dispatch_that_asks_for_no_whitelist_is_not_refused():
    """The refusal is about the restriction, not about the backend."""
    from coding_tool import _check_tool_whitelist

    _check_tool_whitelist(McodeHarness(), None)
    _check_tool_whitelist(McodeHarness(), [])
    _check_tool_whitelist(ClaudeHarness(), ["Bash"])


def test_a_read_only_task_needs_no_whitelist():
    """A read-only task asks for no tool restriction, so it is not refused.

    It is also the case the whitelist refusal must not catch by
    accident: a task that may not write does not need the tool set
    narrowed, because the guard refuses the write at the write.
    """
    invocation = McodeHarness().build_invocation(TaskInvocation(prompt="p"))

    assert invocation.argv


# ---------------------------------------------------------------------------
# 8. The read-only task -- the hook proves there are no writes
# ---------------------------------------------------------------------------


def test_a_read_only_task_is_told_so_at_the_write(tmp_path):
    """The guard's verdict travels in the run's environment.

    The hook child of MiniMax Code gets a sanitised environment, so the
    verdict cannot travel by inheritance -- it travels in the dispatch
    context the adapter writes, and the run's own environment is where
    the context is assembled from.
    """
    project = tmp_path / "project"
    (project / "backend").mkdir(parents=True)

    with plan_usage_context(task_id="8", task_read_only=True):
        invocation = McodeHarness().build_invocation(
            TaskInvocation(prompt="p", cwd=str(project))
        )

    assert invocation.env_delta["PDT_READONLY_TASK"] == "1"


def test_the_guard_refuses_the_write_of_a_read_only_task(tmp_path):
    """The proof is the refusal, produced by the real guard.

    The guard script is the one both backends run: it reads the
    read-only verdict out of its environment and refuses the write
    before it takes any lock.
    """
    from coding_tool import _ensure_guard_hook_path

    project = tmp_path / "project"
    (project / "backend").mkdir(parents=True)
    target = project / "backend" / "a.py"

    proc = subprocess.run(
        [sys.executable, str(_ensure_guard_hook_path())],
        input=json.dumps({"tool_input": {"file_path": str(target)}}),
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(project),
            "TMPDIR": tempfile.gettempdir(),
            "PDT_PROJECT_DIR": str(project),
            "PDT_LOCK_TASK_ID": "8",
            "PDT_READONLY_TASK": "1",
        },
        timeout=120,
    )

    assert proc.returncode == 2, (
        f"the write of a read-only task was allowed: {proc.stderr!r}"
    )
    assert "READ-ONLY" in proc.stderr, proc.stderr
