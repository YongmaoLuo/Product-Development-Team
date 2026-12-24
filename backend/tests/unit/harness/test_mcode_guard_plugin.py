"""The MiniMax Code backend needs the write guard the Claude one has.

The Claude backend refuses four kinds of write: one that leaves the
project directory, one by a task that declared no files at all, one to
a file the task did not declare, and one to a file another task holds
the lock on.  It does that with a single PreToolUse hook whose verdict
is an exit code.

MiniMax Code had none of it.  Its backend wrote whatever the model
asked for, which is the gap this file closes.  The verdict has to be
the SAME verdict -- the same guard script, the same broker, the same
rules -- or the two backends drift apart and the guard means whatever
the backend you happened to pick says it means.

What is new is the plumbing, and the plumbing is where this backend
differs from the Claude one in ways that are easy to get wrong:

* MiniMax Code loads a **plugin**, and its plugin hooks match on the
  NATIVE tool names (``write`` / ``edit``), not on Claude's
  ``Write`` / ``Edit``.
* MiniMax Code hands a hook child a **sanitised environment** -- PATH,
  HOME, LANG, TERM, SHELL, USER, TMPDIR and a handful of others, and
  nothing else.  The ``PDT_*`` variables the guard reads therefore do
  NOT reach the hook by inheritance, no matter what the adapter puts
  in the mcode process's environment.  The context has to travel some
  other way, and this file pins the way it travels.
* A hook that runs out of time is **ignored** by MiniMax Code: the
  write would go through unguarded.  So the wait for the lock has to
  fit inside the handler's own budget, and a wait that did not fit has
  to end in a refusal rather than in silence.

What is pinned here:

1. the plugin package has the shape MiniMax Code actually loads;
2. installing it twice changes nothing;
3. the adapter hands the mcode process the guard's environment, and
   installs the plugin and the dispatch context before the run;
4. the native payload is translated into the shape the guard reads;
5. the four verdicts -- out of scope refused, in scope allowed, read
   only refused, lock busy refused -- produced by the real hook script
   against a real broker.

Run as a black box on purpose: the contract under test is an exit code
and a stream, so the only honest way to check one is to make the
process produce it.  Same reason as ``test_allowed_write_files_hook.py``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from file_lock_broker import FileLockBroker  # noqa: E402
from file_lock_protocol import locks_dir_for_plan, socket_path  # noqa: E402
from harness.contract import TaskInvocation  # noqa: E402
from harness.mcode import McodeHarness  # noqa: E402
from usage_registry import plan_usage_context  # noqa: E402


#: How long the caller waits for one hook spawn.
#:
#: The hook is a separate process, and the broker path starts a SECOND
#: interpreter (the lock CLI) on top of that, so the whole path costs
#: roughly two spawns.  A ceiling below that makes the CALLER die
#: before the guard has rendered its verdict -- the case then reports a
#: broken contract for what is really a slow machine.
#:
#: This is the test's own waiting ceiling and nothing else: no exit
#: code, no stderr match, no assertion and no loop count moves with it.
_HOOK_SPAWN_TIMEOUT_S = 150


def _guard():
    """The module under test, imported lazily.

    Imported at module scope it would be a COLLECTION error when the
    module does not exist yet -- pytest exits 2 for that, which reads as
    an interrupted run rather than as a failing case.  Imported here, a
    missing module fails the cases that need it, which is what a test
    is supposed to do.
    """
    from harness import mcode

    return mcode


def _outside_every_allowed_root() -> Path:
    """A path the guard must refuse, on every machine.

    The guard allows ALL temp scratch space, and WHERE pytest puts
    ``tmp_path`` is a property of the machine: on macOS the basetemp
    lives under the temp root, so a ``tmp_path`` target is legitimately
    allowed there and would assert nothing about the containment rule.
    The launch home is outside every allowed root on both platforms,
    so it is the one path that means the same thing everywhere.  The
    file is never written -- the guard only resolves the path it was
    asked about.
    """
    home = os.environ.get("PDT_TEST_REAL_HOME") or "/"
    return Path(home) / "pdt-mcode-guard-probe" / "outside.txt"


@pytest.fixture
def workspace(tmp_path):
    """A project dir, a plans dir and an installed plugin, ready to use."""
    from coding_tool import _ensure_guard_hook_path

    project = tmp_path / "project"
    plans = tmp_path / "plans"
    (project / "backend").mkdir(parents=True)
    plans.mkdir()
    data_dir = tmp_path / "minimax-data"
    root = _guard().install_plugin(data_dir)
    return {
        "project": project,
        "plans": plans,
        "data_dir": data_dir,
        "plugin": root,
        "hook": root / _guard().HOOK_SCRIPT_NAME,
        "guard": _ensure_guard_hook_path(),
        "cli": _BACKEND_DIR / "file_lock_cli.py",
        "markers": tmp_path / "markers",
        "scratch": tmp_path / "scratch",
    }


@pytest.fixture
def broker(workspace):
    b = FileLockBroker(workspace["project"], locks_dir_for_plan(workspace["plans"]))
    b.start()
    try:
        yield b
    finally:
        b.stop()


def _guard_env(workspace, *, broker_on=True, task_id="t1", allowed=None,
               read_only=False):
    """The environment the guard is run with -- the same one the Claude
    backend's hook runs with."""
    env = {
        "PATH": "/usr/bin:/bin",
        # The guard decides what counts as scratch space with
        # ``tempfile.gettempdir()`` -- in ITS OWN process.  The ambient
        # temp root is what the Claude backend's guard sees, so it is
        # what this one has to see as well; the per-dispatch scratch
        # directory the mcode process runs with is a different thing
        # entirely and must not leak into this decision.
        "TMPDIR": tempfile.gettempdir(),
        "PDT_PROJECT_DIR": str(workspace["project"]),
        "PDT_PLANS_DIR": str(workspace["plans"]),
        "PDT_FORMAL_REPO_PATH": str(workspace["project"]),
        "PDT_LOCK_CLI": str(workspace["cli"]),
        # The wait for a lock another task holds.  Taken from the
        # implementation rather than written here, so that the bound
        # this test relies on -- the wait has to finish inside the
        # hook's budget -- is the bound the implementation actually
        # uses.
        "PDT_LOCK_TIMEOUT": str(_guard().LOCK_WAIT_S),
    }
    if broker_on:
        env["PDT_LOCK_BROKER"] = str(socket_path(workspace["project"]))
        env["PDT_LOCK_TASK_ID"] = task_id
    if allowed is not None:
        env["PDT_ALLOWED_WRITE_FILES"] = json.dumps(allowed)
        env["PDT_UNDECLARED_WRITE_DIR"] = str(workspace["markers"])
    if read_only:
        env["PDT_READONLY_TASK"] = "1"
    return env


def _native_tool_input(tool_name, target):
    """The tool_input MiniMax Code's OWN tool sends.

    mcode's ``write`` takes ``{path, content}``; its ``edit`` takes
    ``{file_path, old_string, new_string, replace_all}``.  Claude's tools
    take ``{file_path, ...}`` for both.  The hook is fed the NATIVE
    shape on purpose: a suite that only ever feeds claude's shape says
    nothing about the shape the native tools really send, and the
    native ``write`` is the one that writes new files.
    """
    if tool_name == "edit":
        return {
            "file_path": str(target),
            "old_string": "a",
            "new_string": "b",
            "replace_all": False,
        }
    return {"path": str(target), "content": "x"}


def _run_hook(workspace, target, *, tool_name="write", broker_on=True,
              task_id="t1", allowed=None, read_only=False, context=True,
              tool_input=None):
    """Run the installed hook the way MiniMax Code runs it.

    MiniMax Code hands the hook a JSON payload on stdin, gives it a
    SANITISED environment, and reads the verdict from the exit code.
    The dispatch context travels in a file under ``TMPDIR`` -- the one
    variable of the sanitised set the adapter controls -- so the context
    is written there and ``TMPDIR`` points at it.

    ``tool_input`` overrides the payload's arguments; the default is the
    shape the native tool really sends.
    """
    scratch = workspace["scratch"]
    scratch.mkdir(parents=True, exist_ok=True)
    context_path = scratch / _guard().CONTEXT_FILE_NAME
    if context:
        context_path.write_text(
            json.dumps(
                {
                    "guard_script": str(workspace["guard"]),
                    "backend_dir": str(_BACKEND_DIR),
                    "python": sys.executable,
                    "env": _guard_env(
                        workspace,
                        broker_on=broker_on,
                        task_id=task_id,
                        allowed=allowed,
                        read_only=read_only,
                    ),
                }
            ),
            encoding="utf-8",
        )
    else:
        context_path.unlink(missing_ok=True)

    if tool_input is None:
        tool_input = _native_tool_input(tool_name, target)
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "mvs_session",
        "cwd": str(workspace["project"]),
        "tool_name": tool_name,
        "tool_input": tool_input,
    }
    proc = subprocess.run(
        [sys.executable, str(workspace["hook"])],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(workspace["project"]),
            "TMPDIR": str(scratch),
        },
        timeout=_HOOK_SPAWN_TIMEOUT_S,
    )
    return proc.returncode, proc.stderr


# ---------------------------------------------------------------------------
# the package MiniMax Code loads
# ---------------------------------------------------------------------------
def test_the_plugin_package_has_the_shape_minimax_loads(workspace):
    """A manifest MiniMax Code rejects is a guard that never runs.

    The manifest is read by MiniMax Code, not by this repository, so
    the fields are pinned against the schema it documents: a schema
    version, a name it accepts, a semver, an icon that EXISTS, and the
    hook document it is told to load.
    """
    manifest = json.loads(
        (workspace["plugin"] / ".minimax-plugin" / "plugin.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest["schemaVersion"] == 1
    assert manifest["name"] == _guard().PLUGIN_NAME
    assert re.match(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$", manifest["name"]), (
        "MiniMax Code accepts a plugin name only in this shape"
    )
    assert re.match(
        r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
        r"(?:-[0-9A-Za-z.-]+)?$",
        manifest["version"],
    ), "the version has to be semver"
    assert manifest["description"] and manifest["author"]
    assert manifest["category"] in (
        "Office", "Studio", "Design & Sites", "Code", "Business",
        "Productivity", "Science & Healthcare", "Education", "Other",
    )
    assert manifest["exampleQueries"] == []
    assert manifest["apps"] == []
    assert manifest["mcpServers"] == []
    assert manifest["skills"] == []
    assert manifest["hooks"] == ["hooks/hooks.json"]
    # The icon has to be a file that exists: MiniMax Code reads it
    # while it validates the manifest, and a missing one invalidates
    # the whole package.
    assert (workspace["plugin"] / manifest["icon"]).is_file()


def test_the_hook_document_matches_the_native_write_tools(workspace):
    """The matcher names the tools MiniMax Code actually calls.

    Claude's matcher is ``Edit|Write``; MiniMax Code's native names
    are lower-case ``edit`` / ``write``, and a matcher that names tools
    that do not exist never fires.
    """
    doc = json.loads(
        (workspace["plugin"] / "hooks" / "hooks.json").read_text(encoding="utf-8")
    )
    groups = doc["hooks"]["PreToolUse"]
    assert len(groups) == 1
    group = groups[0]
    assert group["matcher"] == "write|edit"
    handlers = group["hooks"]
    assert len(handlers) == 1
    handler = handlers[0]
    assert handler["type"] == "command"
    assert handler["command"].strip()
    assert isinstance(handler["timeout"], int)
    assert 1 <= handler["timeout"] <= 10, (
        "MiniMax Code accepts a handler timeout of 1 to 10 seconds and "
        f"ignores anything else: {handler['timeout']!r}"
    )
    # The command has to reach the script that does the work, and it
    # has to reach it through a variable MiniMax Code substitutes --
    # an absolute path would be this machine's answer only.
    assert "${PLUGIN_ROOT}" in handler["command"]
    assert _guard().HOOK_SCRIPT_NAME in handler["command"]


def test_installing_the_plugin_twice_changes_nothing(workspace):
    """The install runs on every dispatch, so it has to converge.

    A plugin that is rewritten on every run churns the data directory
    for nothing, and a half-written plugin is a plugin MiniMax Code
    refuses to load.
    """
    root = workspace["plugin"]
    before = {
        p.relative_to(root): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }
    assert before, "the install wrote nothing at all"

    again = _guard().install_plugin(workspace["data_dir"])
    assert again == root
    after = {
        p.relative_to(root): (p.read_bytes(), p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }
    assert after == before, "a second install rewrote the package"


# ---------------------------------------------------------------------------
# the environment the adapter hands the run
# ---------------------------------------------------------------------------
def _invocation(cwd, **kwargs):
    return McodeHarness().build_invocation(
        TaskInvocation(prompt="do the thing", cwd=str(cwd), **kwargs)
    )


def test_the_adapter_hands_the_run_the_guard_environment(tmp_path, frozen_env):
    """The guard's inputs have to reach the run, or the guard is blind.

    This is the pair that can be wrong: the adapter has to say where
    the project is, which task is running, what that task declared and
    where the broker is -- and the guard has to be the one reading
    them.
    """
    project = tmp_path / "project"
    project.mkdir()
    with plan_usage_context(
        task_id="7", task_allowed_files=["backend/a.py"]
    ):
        invocation = _invocation(project)
    env = invocation.env_delta
    assert env["PDT_PROJECT_DIR"] == str(project.resolve())
    assert env["PDT_LOCK_BROKER"] == str(socket_path(project))
    assert env["PDT_LOCK_CLI"] == str(_BACKEND_DIR / "file_lock_cli.py")
    assert env["PDT_LOCK_TASK_ID"] == "7"
    assert json.loads(env["PDT_ALLOWED_WRITE_FILES"]) == ["backend/a.py"]
    assert env["PDT_UNDECLARED_WRITE_DIR"]
    # The lock wait the adapter stamps is the one the guard actually
    # waits with, so it has to fit inside the hook's own budget: a
    # longer wait turns "the lock is busy" into "the hook ran out of
    # time", which is a refusal the agent cannot retry and a refusal
    # that costs the whole budget.
    assert int(env["PDT_LOCK_TIMEOUT"]) <= _guard().HOOK_BUDGET_S, (
        "the stamped lock wait has to finish inside the hook's budget"
    )


def test_a_read_only_task_is_told_so(tmp_path, frozen_env):
    project = tmp_path / "project"
    project.mkdir()
    with plan_usage_context(task_id="8", task_read_only=True):
        invocation = _invocation(project)
    assert invocation.env_delta["PDT_READONLY_TASK"] == "1"


def test_a_report_task_is_told_its_one_file(tmp_path, frozen_env):
    project = tmp_path / "project"
    project.mkdir()
    report = tmp_path / "report.md"
    with plan_usage_context(task_id="9", task_report_path=str(report)):
        invocation = _invocation(project)
    assert invocation.env_delta["PDT_REPORT_PATH"] == str(report)


def test_the_adapter_installs_the_plugin_and_the_context_before_the_run(
    tmp_path, frozen_env
):
    """The plugin has to be there BEFORE the run, and gone after it.

    MiniMax Code loads its plugins when it starts, so a plugin
    installed after the spawn is a plugin that was never loaded.  And
    the dispatch context has to be gone afterwards, or the next run
    would read the previous run's task context.
    """
    project = tmp_path / "project"
    project.mkdir()
    with plan_usage_context(task_id="7"):
        invocation = _invocation(project)

    data_dir = Path(frozen_env["MINIMAX_DATA_DIR"])
    plugin = data_dir / "plugins" / _guard().PLUGIN_NAME
    scratch = Path(invocation.env_delta["TMPDIR"])

    assert invocation.prepare() is not None
    with invocation.prepare():
        assert (plugin / ".minimax-plugin" / "plugin.json").is_file()
        assert (plugin / "hooks" / "hooks.json").is_file()
        assert (plugin / _guard().HOOK_SCRIPT_NAME).is_file()
        assert (scratch / _guard().CONTEXT_FILE_NAME).is_file()
    assert not scratch.exists(), "the dispatch context outlived the run"


def test_a_run_without_a_task_is_not_armed(tmp_path, frozen_env):
    """A run that is not a task's run does not get the guard.

    The rules the guard enforces are a task's rules -- the
    declaration, the read-only verdict, the lock identity -- and a run
    outside a task scope has none of them.  Arming it would mean
    writing into the account's own data directory for a run that has
    no permission slip to protect, and the account's directory is not
    PDT's to take over.
    """
    project = tmp_path / "project"
    project.mkdir()
    invocation = _invocation(project)

    data_dir = Path(frozen_env["MINIMAX_DATA_DIR"])
    assert [k for k in invocation.env_delta if k.startswith("PDT_")] == [], (
        "a run without a task must not carry the guard's variables"
    )
    assert "TMPDIR" not in invocation.env_delta, (
        "a run without a task must not have its temporary directory moved"
    )
    assert invocation.prepare is None, (
        "a run without a task must not carry a preparation hook"
    )
    assert not (data_dir / "plugins").exists(), (
        "a run without a task installed the guard plugin"
    )


# ---------------------------------------------------------------------------
# the payload translation
# ---------------------------------------------------------------------------
def test_the_native_payload_is_translated_into_the_shape_the_guard_reads():
    """The guard reads ``tool_input.file_path``; the native tools do not
    both say ``file_path``.

    mcode's own ``write`` takes ``{path, content}`` and its own ``edit``
    takes ``{file_path, old_string, new_string, replace_all}``.  The
    translation is what makes the two agree, so it has to know BOTH
    spellings: a translator that knows only ``file_path`` hands the
    guard an empty path for every native write, and an empty path is a
    write the guard allows.
    """
    guard = _guard()
    assert guard.map_native_payload(
        {"tool_name": "write", "tool_input": {"path": "/x/a.py", "content": "c"}}
    ) == {"tool_input": {"file_path": "/x/a.py"}}
    assert guard.map_native_payload(
        {"tool_name": "write", "tool_input": {"file_path": "/x/a.py", "content": "c"}}
    ) == {"tool_input": {"file_path": "/x/a.py"}}
    assert guard.map_native_payload(
        {
            "tool_name": "edit",
            "tool_input": {
                "file_path": "/x/a.py",
                "old_string": "a",
                "new_string": "b",
                "replace_all": False,
            },
        }
    ) == {"tool_input": {"file_path": "/x/a.py"}}
    assert guard.map_native_payload(
        {
            "tool_name": "edit",
            "tool_input": {
                "path": "/x/a.py",
                "old_string": "a",
                "new_string": "b",
                "replace_all": False,
            },
        }
    ) == {"tool_input": {"file_path": "/x/a.py"}}


def test_a_tool_that_does_not_write_is_not_guarded():
    """Only the writing tools are translated.

    A payload without a native write tool has nothing to refuse, and
    translating it anyway would hand the guard a path that was never
    in the tool call.
    """
    guard = _guard()
    assert guard.map_native_payload(
        {"tool_name": "read", "tool_input": {"file_path": "/x/a.py"}}
    ) is None
    assert guard.map_native_payload(
        {"tool_name": "bash", "tool_input": {"command": "echo hi"}}
    ) is None
    assert guard.map_native_payload(
        {"tool_name": "write", "tool_input": {"content": "no path here"}}
    ) is None
    assert guard.map_native_payload({}) is None


# ---------------------------------------------------------------------------
# the four verdicts
# ---------------------------------------------------------------------------
def test_a_write_outside_the_project_is_refused(workspace, broker):
    """The containment rule, through the MiniMax Code door."""
    code, stderr = _run_hook(
        workspace,
        _outside_every_allowed_root(),
        allowed=["backend/a.py"],
    )
    assert code == 2, (
        f"a write outside the project dir was allowed: {stderr!r}"
    )
    assert "outside the project dir" in stderr, stderr
    assert broker.held("t1") == [], (
        "a refused write left a lock row behind"
    )


def test_a_declared_write_inside_the_project_is_allowed(workspace, broker):
    """The happy path must be untouched -- a rule that refuses
    everything would pass every refusal test below and break every
    task."""
    target = workspace["project"] / "backend" / "a.py"
    code, stderr = _run_hook(workspace, target, allowed=["backend/a.py"])
    assert code == 0, f"a declared write was refused: {stderr!r}"
    assert broker.held("t1") == ["backend/a.py"], (
        "the allowed write did not take the lock it was entitled to"
    )


def test_a_read_only_task_is_refused(workspace, broker):
    """A task that declared no files may not write -- not even inside
    the project."""
    target = workspace["project"] / "backend" / "a.py"
    code, stderr = _run_hook(workspace, target, read_only=True)
    assert code == 2, f"a read-only task wrote: {stderr!r}"
    assert "READ-ONLY" in stderr, stderr
    assert broker.held("t1") == [], (
        "a refused write left a lock row behind"
    )


def test_a_file_the_task_did_not_declare_is_refused(workspace, broker):
    """Inside the project, but not on the task's list.

    This is the refusal that is not about WHERE the write lands but
    about WHAT it is: the task declared ``backend/a.py`` and asked for
    ``backend/b.py``.  The containment rule allows the path and the
    lock is free, so only the declaration can refuse it -- which is
    why the declaration has to travel to the hook at all.
    """
    target = workspace["project"] / "backend" / "b.py"
    code, stderr = _run_hook(workspace, target, allowed=["backend/a.py"])
    assert code == 2, f"an undeclared write went through: {stderr!r}"
    assert "did not declare" in stderr, stderr
    assert broker.held("t1") == [], (
        "a refused write left a lock row behind"
    )
    # The refusal is also recorded on the machine-readable channel: the
    # executor reads the marker to tell "the agent wrote something it
    # was not allowed to" apart from "the agent wrote nothing".
    markers = list(workspace["markers"].glob("*.jsonl"))
    assert markers, "the undeclared write left no marker behind"
    assert str(target) in markers[0].read_text(encoding="utf-8"), (
        f"the marker does not name the refused path: {markers[0]}"
    )


def test_the_budgets_are_ordered(workspace):
    """Three deadlines, and the order between them is the whole design.

    A hook that runs out of time is IGNORED by MiniMax Code, so the
    guard's own budget has to be smaller than the handler's timeout --
    otherwise the write goes through unguarded.  And the wait for a
    lock has to be smaller again, so that "the lock is busy" turns into
    a refusal the agent can retry rather than into a timeout that lets
    the write through.
    """
    guard = _guard()
    assert guard.LOCK_WAIT_S < guard.HOOK_BUDGET_S, (
        "the lock wait has to finish inside the hook's budget"
    )
    assert guard.HOOK_BUDGET_S < guard.HOOK_TIMEOUT_S, (
        "the hook's budget has to be smaller than the handler's timeout, "
        "or a slow guard is ignored and the write goes through"
    )
    assert guard.HOOK_TIMEOUT_S <= 10, (
        "MiniMax Code accepts a handler timeout of 1 to 10 seconds"
    )


def test_a_file_another_task_holds_is_refused(workspace, broker):
    """The lock is the fourth refusal: the file is free of the
    DECLARATION but not of the BROKER."""
    target = workspace["project"] / "backend" / "a.py"
    assert broker.acquire("other-task", target) in ("acquired", "already")
    code, stderr = _run_hook(workspace, target, allowed=["backend/a.py"])
    assert code == 2, f"a locked file was written anyway: {stderr!r}"
    assert "another task" in stderr.lower(), stderr
    assert "retry" in stderr.lower(), (
        f"the message has to tell the agent to retry: {stderr!r}"
    )


def test_a_native_write_payload_is_refused(workspace, broker):
    """The refusals have to hold for the shape mcode's own write sends.

    mcode's ``write`` names the path ``path``; claude's names it
    ``file_path``.  A hook that reads only the second one finds no path
    in a native write -- and a write with no path is a write the guard
    cannot judge, so the hook either refuses it (the rule holds) or
    lets it through (the guard is configured, running, and answering
    "yes" to writes it never looked at).
    """
    target = workspace["project"] / "backend" / "b.py"
    code, stderr = _run_hook(
        workspace,
        target,
        tool_input={"path": str(target), "content": "x"},
        allowed=["backend/a.py"],
    )
    assert code == 2, f"a native write went through: {stderr!r}"
    assert "did not declare" in stderr, stderr
    assert broker.held("t1") == [], "a refused write left a lock row behind"


def test_a_native_edit_payload_is_refused(workspace, broker):
    """The native ``edit`` names the path ``file_path``.

    Both native tools have to reach the guard: the one that creates a
    file and the one that changes an existing one are the same channel
    as far as the declaration is concerned.
    """
    target = workspace["project"] / "backend" / "b.py"
    code, stderr = _run_hook(
        workspace,
        target,
        tool_name="edit",
        tool_input={
            "file_path": str(target),
            "old_string": "a",
            "new_string": "b",
            "replace_all": False,
        },
        allowed=["backend/a.py"],
    )
    assert code == 2, f"a native edit went through: {stderr!r}"
    assert "did not declare" in stderr, stderr
    assert broker.held("t1") == [], "a refused write left a lock row behind"


def test_a_write_that_names_no_file_is_refused(workspace, broker):
    """A write payload with no path at all is refused, not allowed.

    The guard judges a file.  A payload that names no file cannot be
    judged -- and a hook that answers "allow" for it has become a no-op
    for that shape of call: the guard is configured, it runs, and it
    lets the write through.  That is the failure the acceptance
    criteria name -- a guard that is configured but does not actually
    take effect -- so a write the hook cannot hand to the guard is
    refused instead of allowed.
    """
    code, stderr = _run_hook(
        workspace,
        "",
        tool_input={"content": "x"},
        allowed=["backend/a.py"],
    )
    assert code == 2, f"a write with no target was allowed: {stderr!r}"
    assert stderr.strip(), "the refusal says nothing at all"
    assert broker.held("t1") == [], "a refused write left a lock row behind"


# ---------------------------------------------------------------------------
# one decision entry
# ---------------------------------------------------------------------------
def test_the_verdicts_come_from_the_guard_module_itself(workspace, broker):
    """The four refusals and the one allowance have to come from ONE place.

    Two rule sets is two sets of verdicts.  The Claude backend and the
    MiniMax Code backend would each answer for themselves, and the guard
    would mean whatever the backend you happened to pick says it means --
    the guard would stop being a guard and become a preference.

    So the decision is probed where it lives: ``backend/verification_write_guard.py``.
    The lock case is the one that has to be a REFUSAL and not a wait: a
    guard that waits for a lock it cannot get lets the write through the
    moment the hook's budget runs out, and a write that goes through
    unserialised is exactly what the lock exists to prevent.
    """
    from verification_write_guard import (
        REASON_LOCK_BUSY,
        REASON_OUTSIDE_PROJECT,
        REASON_READONLY_TASK,
        REASON_UNDECLARED_FILE,
        decide_write,
    )

    project = workspace["project"]
    declared = project / "backend" / "a.py"
    undeclared = project / "backend" / "b.py"

    def decide(target, **kwargs):
        env = _guard_env(workspace, allowed=["backend/a.py"], **kwargs)
        return decide_write({"tool_input": {"file_path": str(target)}}, env)

    outside = decide(_outside_every_allowed_root())
    assert outside.allowed is False
    assert outside.reason == REASON_OUTSIDE_PROJECT, outside

    readonly = decide(declared, read_only=True)
    assert readonly.allowed is False
    assert readonly.reason == REASON_READONLY_TASK, readonly

    undeclared_write = decide(undeclared)
    assert undeclared_write.allowed is False
    assert undeclared_write.reason == REASON_UNDECLARED_FILE, undeclared_write

    assert broker.acquire("other-task", declared) in ("acquired", "already")
    busy = decide(declared)
    assert busy.allowed is False, (
        f"a lock another task holds has to be a refusal: {busy!r}"
    )
    assert busy.reason == REASON_LOCK_BUSY, busy

    broker.release("other-task")
    allowed = decide(declared)
    assert allowed.allowed is True, allowed
    assert allowed.reason == "", allowed


def test_the_dispatch_context_names_the_guard_module(tmp_path):
    """The context has to name the module, not a copy of the rules.

    The Claude backend materialises its guard into a temporary script.
    Pointing MiniMax Code at that script would give the two backends
    two copies of the same rules -- and the moment the copies drift, the
    two backends drift with them.  So the context names the module the
    rules live in, and both backends run it.
    """
    guard = _guard()
    plan = guard.guard_plan(tmp_path / "project", tmp_path / "data")
    module = Path(plan.guard_script).resolve()
    assert module == (_BACKEND_DIR / "verification_write_guard.py").resolve(), (
        f"the dispatch context names {module}, not the guard module"
    )
    assert module.is_file()


def test_a_read_is_not_guarded_at_all(workspace, broker):
    """The hook is only wired to the writing tools.

    A read that went through the guard would take a lock on a file the
    task never intended to change.
    """
    code, stderr = _run_hook(
        workspace,
        workspace["project"] / "backend" / "a.py",
        tool_name="read",
        allowed=["backend/a.py"],
    )
    assert code == 0, f"a read was refused: {stderr!r}"
    assert broker.held("t1") == [], "a read took a lock"


def test_a_run_without_a_dispatch_context_is_not_guarded(workspace, broker):
    """The plugin stays installed in the user's data directory, so a
    MiniMax Code run that PDT did not start loads it too.  That run has
    no task, no declaration and no broker: there is nothing to refuse
    it by, and refusing every write there would brick the user's own
    use of the CLI."""
    target = workspace["project"] / "backend" / "a.py"
    code, stderr = _run_hook(
        workspace, target, allowed=["backend/a.py"], context=False
    )
    assert code == 0, f"a run without a context was refused: {stderr!r}"
    assert broker.held("t1") == [], "an unguarded run took a lock"


def test_a_guard_that_is_not_there_refuses_the_write(workspace, broker):
    """A context that names a guard that is not there is a BROKEN
    install -- and a guard that cannot answer must not answer "yes".

    This is the one branch where the hook refuses WITHOUT asking the
    guard, so it is the branch most likely to rot silently: nothing
    else in the pipeline would notice a write going through
    unguarded.  The two failure modes are deliberately different -- no
    context at all is somebody's own use of the CLI (allowed), a
    context that points at nothing is PDT's own install being broken
    (refused).
    """
    scratch = workspace["scratch"]
    scratch.mkdir(parents=True, exist_ok=True)
    (scratch / _guard().CONTEXT_FILE_NAME).write_text(
        json.dumps(
            {
                "guard_script": str(workspace["scratch"] / "no-such-guard.py"),
                "backend_dir": str(_BACKEND_DIR),
                "python": sys.executable,
                "env": _guard_env(workspace, allowed=["backend/a.py"]),
            }
        ),
        encoding="utf-8",
    )
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "mvs_session",
        "cwd": str(workspace["project"]),
        "tool_name": "write",
        "tool_input": {
            "path": str(workspace["project"] / "backend" / "a.py"),
            "content": "x",
        },
    }
    proc = subprocess.run(
        [sys.executable, str(workspace["hook"])],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(workspace["project"]),
            "TMPDIR": str(scratch),
        },
        timeout=_HOOK_SPAWN_TIMEOUT_S,
    )
    assert proc.returncode == 2, (
        f"a write went through with no guard to answer for it: {proc.stderr!r}"
    )
    assert "not installed" in proc.stderr, proc.stderr
    assert broker.held("t1") == [], "an unguarded write took a lock"
