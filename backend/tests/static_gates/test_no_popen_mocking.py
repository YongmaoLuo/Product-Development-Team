"""No test may mock ``subprocess.Popen``.

Why this gate exists
--------------------
``subprocess.Popen`` is where a harness process actually starts.  A
test that replaces it does not test the harness: it tests the test's
own stand-in, and it does so *at the one seam where the harness's
behaviour is decided* — the order of the sandbox decision, the
environment merge, the spawn and the reap.

The failure this prevents is quiet.  A harness test that mocks
``Popen`` passes whether the runner spawns the command line the
adapter built, spawns the wrong one, or spawns nothing at all: the
mock swallows the argv, the assertion looks at the mock's
return value, and the run is green.  The mock is also how a *regression*
hides: a change that moved the spawn out of the runner and back into
the dispatch module would still pass every test that mocks
``Popen``, because the mock is installed on the module the test
imported.

That is why the harness test suite says, in its own docstrings, that
no ``Popen`` is mocked.  A promise in a docstring is a promise that
the next commit can break by accident; this gate is the promise made
executable.

What counts as mocking
-----------------------
The forbidden shapes are the ones that *replace* the spawn point:

* ``patch("subprocess.Popen")`` — the string target form;
* ``patch.object(subprocess, "Popen")`` — the attribute form;
* ``setattr(subprocess, "Popen", ...)`` — and ``monkeypatch.setattr``,
  which is the same thing with a fixture that restores it afterwards.

The string target has a second spelling, and it is the same mock:
``patch("coding_tool.subprocess.Popen")`` names the spawn point
through the module that imported ``subprocess``.  That module *is* the
``subprocess`` module — ``coding_tool.subprocess`` is the global
``subprocess`` module, not a copy of it — so the replacement reaches
the very same object and replaces the spawn point just as completely.
A gate that only recognised the bare spelling therefore saw a tree
that was clean while the harness suite was replacing the spawn point
underneath it.  The module-qualified spelling is recognised as its
own shape, and it is registered like any other shape: by file, by
shape and by count.

A test that *mentions* ``"subprocess.Popen"`` is not mocking it.  The
assertion ``assert "subprocess.Popen" not in source`` is the harness
suite checking that the dispatch module does not spawn any more, and
flagging that assertion would flag the very check this gate exists to
make possible.  So the gate reads the AST: it looks at calls, and at
what those calls are called on.

Why the legacy sites are named rather than allowed by default
-------------------------------------------------------------
Thirty-eight test modules and one capture script mock ``Popen`` today,
all of them predating the harness layer: a tripwire that fails a test if
anything spawns, a spawn that has to *raise* so the failed-spawn path can
be pinned, recorders that capture the argv and the child's environment,
the service manager's own child being faked, and the server's own child
being stubbed.  They are named in :data:`ALLOWED_MOCK_SITES`, each with
the reason it exists — which child it fakes and why that child cannot be
the real one — rather than being excluded by a pattern: an exclusion list
that nobody reads is how a gate stops catching anything.

A registration names the mock *shapes* a file may use and how many
times each may occur, not just the file.  A file that adds a mock point
is then a red gate until the registration says so, so a registration
cannot decay into a blanket permission for the file it names.

The harness test suite is **not** allowlistable.  There is no entry
for it and there may not be one: the whole point of the suite is that
it runs against the real spawn point.

Why a *gate* and not just the rule
----------------------------------
Because the rule is one line long and the failure is invisible.  A
mocked ``Popen`` in one test file does not fail that file; it removes
the harness's spawn from that file's coverage, and the suite stays
green while the guarantee it was written to provide evaporates.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import NamedTuple

#: The backend directory, derived from this file's location rather than
#: from the process working directory (CI runs the suite with
#: ``working-directory: backend``).
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: The test tree this gate reads.
TESTS_DIR = BACKEND_DIR / "tests"

#: The attribute that is never mocked.
MOCKED_ATTRIBUTE = "Popen"

#: The string target that is never patched.
MOCKED_TARGET = "subprocess.Popen"

#: The module-qualified spelling of the same target: the spawn point
#: reached through the module that imported ``subprocess`` — e.g.
#: ``"coding_tool.subprocess.Popen"``.  The qualifier names the very
#: same module object, so the replacement is the same replacement.
MODULE_TARGET_SUFFIX = ".subprocess.Popen"

#: The six shapes a mock of the spawn point can take, named once so
#: that a registration and the scanner cannot drift apart.
PATCH_STRING = 'patch("subprocess.Popen")'
PATCH_OBJECT = 'patch.object(subprocess, "Popen")'
SETATTR_STRING = 'setattr("subprocess.Popen", ...)'
SETATTR_ATTRIBUTE = 'setattr(subprocess, "Popen", ...)'
PATCH_MODULE_STRING = 'patch("<module>.subprocess.Popen")'
SETATTR_MODULE_STRING = 'setattr("<module>.subprocess.Popen", ...)'

#: Every shape the scanner can report.  A registration that names a
#: shape outside this set is a permission for a site nobody checked.
MOCK_SHAPES: tuple[str, ...] = (
    PATCH_STRING,
    PATCH_OBJECT,
    SETATTR_STRING,
    SETATTR_ATTRIBUTE,
    PATCH_MODULE_STRING,
    SETATTR_MODULE_STRING,
)

#: The harness test suites, which may never be allowlisted: they run
#: against the real spawn point.
HARNESS_TEST_DIRS: tuple[str, ...] = (
    "tests/unit/harness",
    "tests/integration/harness",
)

#: A registration has to say what the test observes through the
#: replacement and why that child cannot be the real one.  A reason
#: shorter than this cannot carry both halves.
MIN_REASON_LENGTH = 60

#: Provenance is not a reason.  "It was already there" describes when a
#: mock appeared, never why the spawn point may be replaced here, so
#: these phrasings buy a registration without saying anything about
#: the child that was faked.
BANNED_REASON_PHRASES: tuple[str, ...] = (
    "历史遗留",
    "historical leftover",
    "legacy leftover",
)


class AllowedMock(NamedTuple):
    """One registered file: why it replaces the spawn point, and where.

    ``reason`` says what the file observes through the replacement and
    why the child cannot be the real one -- the part a reviewer needs.

    ``sites`` says which mock shapes the file may use and how many times
    each of them may occur.  It is what keeps a registration from
    turning into a blanket permission: a file that adds a shape, or one
    more occurrence of a shape it already had, is a red gate until the
    registration says so.
    """

    reason: str
    sites: dict[str, int]


#: The mock sites that predate the harness layer, each named with the
#: reason it exists and the exact set of shapes it is allowed to use.
#: A new one is a red gate until it is written down here.
#:
#: Keys are paths relative to :data:`BACKEND_DIR`.
ALLOWED_MOCK_SITES: dict[str, AllowedMock] = {
    "tests/api/test_backend_dir_guard.py": AllowedMock(
        reason=(
            "the guard is about a spawn that must NOT happen: the endpoint "
            "has to refuse a project dir inside backend/ before any executor "
            "starts, so the file installs a fake that records every spawn "
            "and asserts that none was recorded. The child cannot be the "
            "real one because the assertion is the absence of a child, and a "
            "real executor would be a process the test cannot un-start"
        ),
        sites={SETATTR_MODULE_STRING: 2},
    ),
    "tests/api/test_execution_monitor_containment.py": AllowedMock(
        reason=(
            "the containment check watches an execution that is still running, "
            "so the child is a fake that never exits and never releases its "
            "handle; the real executor cannot be the child because it would "
            "finish on its own and the containment window the test reads "
            "would be gone before it could be looked at"
        ),
        sites={SETATTR_MODULE_STRING: 1},
    ),
    "tests/api/test_execution_state_persistence.py": AllowedMock(
        reason=(
            "the endpoint's answer has to carry the pid the spawn reported, "
            "so the fake reports a pid the test knows in advance; the real "
            "executor cannot be the child because its pid is a value the "
            "test could not predict, and the assertion compares the two"
        ),
        sites={SETATTR_MODULE_STRING: 1},
    ),
    "tests/api/test_pid_in_response_payload.py": AllowedMock(
        reason=(
            "the response has to carry the pid the spawn reported, so the "
            "fake reports a pid the test knows in advance; the real executor "
            "cannot be the child because the assertion is the equality of "
            "two pids, one of which the test has to choose"
        ),
        sites={SETATTR_MODULE_STRING: 1},
    ),
    "tests/api/test_start_endpoint.py": AllowedMock(
        reason=(
            "the start endpoint's contract is what this file pins: a body "
            "without a project dir has to be refused before any spawn, and "
            "an accepted body has to answer with the executor's pid and "
            "start the child with the plan's own cwd and env. The child is "
            "a recording fake that blocks until released, because the real "
            "executor cannot be the child: it would really run the plan's "
            "work and its lifetime is not something the test decides"
        ),
        sites={SETATTR_MODULE_STRING: 7},
    ),
    "tests/backend/test_execution_start.py": AllowedMock(
        reason=(
            "the backend's own start path is what this file pins — the "
            "execution is registered and the channel it was started for is "
            "recorded. The child is a fake the assertions read instead of a "
            "real executor, which cannot be the child because a real one "
            "would really run the plan the backend was asked to start"
        ),
        sites={SETATTR_MODULE_STRING: 2},
    ),
    "tests/conftest.py": AllowedMock(
        reason=(
            "the fixture gives the whole tree an executor whose lifetime, "
            "exit code and output the test chooses, so that a test about "
            "the plan's state can read a finished child instead of racing "
            "a real one. The real executor cannot be the child because the "
            "assertions are made about an exit code the test picked and "
            "about the fact that no plan really ran"
        ),
        sites={SETATTR_MODULE_STRING: 1},
    ),
    "tests/e2e/test_capacity_wait_plan_state_end_to_end.py": AllowedMock(
        reason=(
            "the end-to-end run counts the processes a plan round really "
            "starts: it wraps the real Popen and records the argv, which is the "
            "assertion the capacity wait is about"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/fixtures/harness/capture_claude_baseline.py": AllowedMock(
        reason=(
            "the capture script's whole purpose is to record the argv the "
            "dispatch builds without running the CLI; it fakes the child "
            "process to do that"
        ),
        sites={PATCH_STRING: 1},
    ),
    "tests/integration/api/test_api_error_matrix.py": AllowedMock(
        reason=(
            "the API error matrix stubs the server's own child so the matrix "
            "can walk every error path"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/integration/api/test_archived_plan_write_returns_410.py": AllowedMock(
        reason=(
            "the archived-plan test stubs the server's own child for the same "
            "reason as the error matrix"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/integration/plan_scheduler/test_executor_override_envelope.py": AllowedMock(
        reason=(
            "the recorder captures the command line and the keywords the launch "
            "envelope hands to the spawn point: the envelope is the contract "
            "under test, and the child itself is never really started"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/integration/test_capacity_wait_negative_control.py": AllowedMock(
        reason=(
            "the negative control drives the capacity wait's own child through "
            "a counting wrapper: the wrapper records the spawn instead of "
            "replacing the behaviour"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/integration/test_capacity_wait_positive_control.py": AllowedMock(
        reason=(
            "the positive control uses the same counting wrapper as its "
            "negative counterpart, so the two measure the same spawn"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/integration/test_execution_api.py": AllowedMock(
        reason=(
            "the integration test walks the real FastAPI app's start "
            "endpoint and reads the plan's running state while the child is "
            "still alive, so the executor is a fake that blocks until "
            "released. The real executor cannot be the child because the "
            "assertions are about the response and the recorded state, and a "
            "real executor would really run the plan's work"
        ),
        sites={SETATTR_MODULE_STRING: 2},
    ),
    "tests/integration/test_executor_runtime_spawn.py": AllowedMock(
        reason=(
            "the spy wraps the real Popen so the test can read the spawn's own "
            "arguments: the assertion is that the child's stdout is a log file "
            "and not a pipe, and only the real spawn's kwargs can prove that"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/integration/test_service_spawn_repro.py": AllowedMock(
        reason=(
            "the spies wrap the real Popen to order the manager's spawn against "
            "its readiness probe and its process-group bookkeeping; the child "
            "is still really started, and the spies only record when it "
            "happened"
        ),
        sites={SETATTR_ATTRIBUTE: 2},
    ),
    "tests/integration/test_vloop_fixes_api.py": AllowedMock(
        reason=(
            "the api_env fixture gives each case its own plan tree and state "
            "db, and this replacement is the guard on the spawn seam: if a "
            "start route reaches the spawn, it gets a stand-in with a fixed "
            "pid and a zero exit code instead of a child, so the assertions "
            "stay on the endpoint's answer and on the plan's state rows. The "
            "real child cannot be the one because it would run the plan's "
            "work and write into the very plan tree and state db the case "
            "asserts on — the db is opened across processes by env var — and "
            "would leave a running process the case never reaps"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/perf/postprocess/test_waiting_read_model_budget.py": AllowedMock(
        reason=(
            "a tripwire: the read model must not start a process at all, so "
            "every attempt to spawn one raises instead of spawning it"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/test_auto_verification_state.py": AllowedMock(
        reason=(
            "the auto-verification state machine is what this file pins: a "
            "finished run has to mark the verification state, and a failed "
            "one has to start the repair. The child is a fake whose exit "
            "code the test chooses, because the state machine's reaction to "
            "that exit code is the contract; the real executor cannot be "
            "the child because it would really run a verification round"
        ),
        sites={SETATTR_MODULE_STRING: 4},
    ),
    "tests/test_b1_verification_retrospective_fixes.py": AllowedMock(
        reason=(
            "the retrospective pins that the routed provider's endpoint and "
            "key reach the settings file the child reads, and that a spawn "
            "that fails is reported as a failure. The child is mocked so the "
            "settings payload and the argv can be read off the call; the "
            "real CLI cannot be the child because running it would really "
            "call the model the provider names"
        ),
        sites={PATCH_MODULE_STRING: 3},
    ),
    "tests/test_execution_lifecycle.py": AllowedMock(
        reason=(
            "the lifecycle is what this file pins: a run that exits cleanly "
            "is completed, one that exits badly is failed, and one that was "
            "killed is stamped with the signal's number. The child is a fake "
            "whose exit code and signal the test decides; the real executor "
            "cannot be the child because the durable facts the plan is "
            "stamped with are read from that exit code"
        ),
        sites={SETATTR_MODULE_STRING: 5},
    ),
    "tests/test_execution_start_api.py": AllowedMock(
        reason=(
            "the start endpoint's contract is what this file pins: the sync "
            "targets it records, the pid it answers with, the project dir it "
            "persists. The child is a fake that blocks until released, so "
            "the response can be read while the child is still alive; the "
            "real executor cannot be the child because a real one would "
            "really run the plan the endpoint was asked to start"
        ),
        sites={SETATTR_MODULE_STRING: 6},
    ),
    "tests/test_provider_fallback.py": AllowedMock(
        reason=(
            "the fallback walk is what this file pins: which provider was "
            "tried, in which order, and what the dispatch did with each one. "
            "The child is mocked so the walk's own argv and env can be read "
            "off the call; the real CLI cannot be the child because the "
            "walk would really call every provider it reaches"
        ),
        sites={PATCH_MODULE_STRING: 1},
    ),
    "tests/test_provider_no_fallback.py": AllowedMock(
        reason=(
            "the no-fallback refusals are what this file pins: a dispatch "
            "with no provider at all, and a dispatch whose only provider is "
            "unavailable. The child is mocked so the refusal is reached and "
            "read off the argv; the real CLI cannot be the child because "
            "there is deliberately no provider to call"
        ),
        sites={PATCH_MODULE_STRING: 2},
    ),
    "tests/test_smoke.py": AllowedMock(
        reason=(
            "the smoke test pins the round trip from start to completed, so "
            "the child is a fake with the exit code the test chose; the real "
            "executor cannot be the child because the assertion is the "
            "plan's state after that child exited, and a real executor would "
            "really run the plan"
        ),
        sites={SETATTR_MODULE_STRING: 1},
    ),
    "tests/test_start_api_backward_compat.py": AllowedMock(
        reason=(
            "the backward-compatible start payloads are what this file pins "
            "— an omitted project dir, an empty body — and each of them has "
            "to be answered without really starting an executor. The child "
            "is a recording fake, because the assertion is both the answer "
            "and the fact that no spawn was attempted"
        ),
        sites={SETATTR_MODULE_STRING: 4},
    ),
    "tests/unit/plan_scheduler/test_dryrun_sinks.py": AllowedMock(
        reason=(
            "a tripwire: recording a decision must not start a process, so the "
            "replacement records the attempt and the assertion is that nothing "
            "was recorded"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/plan_scheduler/test_postprocess_waiting_snapshot.py": AllowedMock(
        reason=(
            "a tripwire: the snapshot read must neither shell out nor open a "
            "database, so every process start raises instead of starting one"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_agent_attempt_baseline_persistence.py": AllowedMock(
        reason=(
            "a tripwire: the attempt baseline has to be written in pure Python, "
            "so every process start raises instead of starting one"
        ),
        sites={SETATTR_ATTRIBUTE: 2},
    ),
    "tests/unit/test_child_env_temp_sweep_passthrough.py": AllowedMock(
        reason=(
            "the recorder captures the environment the service's own spawn "
            "would have been given; the child is faked because the environment "
            "handed to it is what the test is about, not the service behind it"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_coding_tool.py": AllowedMock(
        reason=(
            "the dispatch's own child is faked so the order of spawn, live "
            "registration and dispatch registration can be driven "
            "deterministically, and so the argv and the child environment the "
            "dispatch built can be read off the call; the CLI is never really "
            "run, because running it would really call the model"
        ),
        sites={SETATTR_ATTRIBUTE: 1, PATCH_MODULE_STRING: 32},
    ),
    "tests/unit/test_coding_tool_cc_switch_current_provider.py": AllowedMock(
        reason=(
            "the recorder captures the argv and the environment the child was "
            "started with, which is what the cc-switch current-provider "
            "assertion is about"
        ),
        sites={PATCH_OBJECT: 1},
    ),
    "tests/unit/test_coding_tool_scene_routing.py": AllowedMock(
        reason=(
            "the recorder captures the environment the child was started with, "
            "which is what the scene-routing assertion is about"
        ),
        sites={PATCH_OBJECT: 1},
    ),
    "tests/unit/test_coding_tool_scene_tier_overrides.py": AllowedMock(
        reason=(
            "the recorder captures the command line and the environment the "
            "child was started with — the scene's pinned model is read off the "
            "child env — and the CLI itself is never run"
        ),
        sites={PATCH_OBJECT: 1},
    ),
    "tests/unit/test_coding_tool_plan_mode_env.py": AllowedMock(
        reason=(
            "the plan mode's env block is what this file pins: it has to be "
            "in the settings file the child reads, because the CLI folds "
            "its settings scopes into its own environment late enough to "
            "win. The child is mocked so the file's contents can be read; "
            "the real CLI cannot be the child because running it would "
            "really call the model"
        ),
        sites={PATCH_MODULE_STRING: 1},
    ),
    "tests/unit/test_coding_tool_secret_redaction.py": AllowedMock(
        reason=(
            "the credential has to be gone from the settings file by the "
            "time the child is gone, and a spawn that fails has to be "
            "reported as a failure rather than swallowed. The child is a "
            "mock so the file's contents and the failure path can be read; "
            "the real CLI cannot be the child because a real run would "
            "really send the credential to the provider"
        ),
        sites={PATCH_MODULE_STRING: 4},
    ),
    "tests/unit/test_coding_tool_settings_injection.py": AllowedMock(
        reason=(
            "the settings payload the dispatch hands the child is what this "
            "file pins: the --settings flag, the template it was derived "
            "from, the env block it carries. The child is mocked so the "
            "argv can be read off the call; the real CLI cannot be the child "
            "because running it would really call the model"
        ),
        sites={PATCH_MODULE_STRING: 8},
    ),
    "tests/unit/test_coding_tool_settings_template_recovery.py": AllowedMock(
        reason=(
            "a template that vanishes between two attempts of one task has "
            "to be recovered from the instance's own cache, and the retried "
            "dispatch has to carry --settings again. The child is mocked so "
            "the argv of each attempt can be read; the real CLI cannot be "
            "the child because two attempts would really call the model "
            "twice"
        ),
        sites={PATCH_MODULE_STRING: 2},
    ),
    "tests/unit/test_coding_tool_settings_write_order.py": AllowedMock(
        reason=(
            "the order of the writes is what this file pins: the parent's "
            "provider env must not win over the tool's own overrides. The "
            "child is mocked so the settings file can be read after the "
            "dispatch; the real CLI cannot be the child because the point "
            "is which endpoint the file names, and a real run would really "
            "call it"
        ),
        sites={PATCH_MODULE_STRING: 3},
    ),
    "tests/unit/test_coding_tool_work_root.py": AllowedMock(
        reason=(
            "the dispatch has to run in the tool's own working root, so the "
            "cwd the spawn was given is what the file reads. The child is "
            "mocked so that cwd can be read off the call; the real CLI "
            "cannot be the child because it would really run the task in "
            "that root"
        ),
        sites={PATCH_MODULE_STRING: 1},
    ),
    "tests/unit/test_coding_tool_tier_overrides_e2e.py": AllowedMock(
        reason=(
            "the recorder captures the child environment the dispatch really "
            "built; only the child is faked, so the shipped template drives the "
            "tier without a model ever being called"
        ),
        sites={PATCH_OBJECT: 1},
    ),
    "tests/unit/test_cooperative_stop_sequence.py": AllowedMock(
        reason=(
            "the dispatch's own child is faked so the cooperative-stop sequence "
            "— registered while in flight, deregistered after — can be driven "
            "deterministically"
        ),
        sites={PATCH_OBJECT: 2},
    ),
    "tests/unit/test_credentials_switch.py": AllowedMock(
        reason=(
            "a tripwire: the test fails if anything spawns at all, which is the "
            "assertion the credential switch is about"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_dispatch_inherit_mode.py": AllowedMock(
        reason=(
            "inherit mode's contract is what this file pins: no provider "
            "block is written into the child env, because Claude Code "
            "resolves its own credentials. The child is mocked so the child "
            "env can be read; the real CLI cannot be the child because the "
            "assertion is about what the dispatch did NOT write into it"
        ),
        sites={PATCH_MODULE_STRING: 1},
    ),
    "tests/unit/test_execution_start_phases.py": AllowedMock(
        reason=(
            "a tripwire: the start has to be refused before the spawn, so "
            "the replacement raises on every spawn attempt. The real child "
            "cannot be the child because the assertion is that no spawn was "
            "attempted at all"
        ),
        sites={SETATTR_MODULE_STRING: 1},
    ),
    "tests/unit/test_harness_streaming_contract.py": AllowedMock(
        reason=(
            "the streaming contract is what this file pins: a run that "
            "streamed and a run that did not. The child is a fake that "
            "writes the given stream lines, so the run's events can be "
            "produced deterministically; the real CLI cannot be the child "
            "because its stream is whatever the model happened to say"
        ),
        sites={PATCH_MODULE_STRING: 2},
    ),
    "tests/unit/test_judgment_snapshots_executor_runner.py": AllowedMock(
        reason=(
            "a tripwire: rendering a golden group must not start a process, so "
            "every process start raises instead of starting one"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_judgment_snapshots_remaining.py": AllowedMock(
        reason=(
            "a tripwire: rendering a golden group must not start a process, so "
            "every process start raises instead of starting one"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_provider_429_stream_breaker_wiring.py": AllowedMock(
        reason=(
            "the breaker is wired where the child's stream is read: the faked "
            "child produces the 429 storm the wiring has to turn into an "
            "ApiError, which the real CLI cannot be asked to do"
        ),
        sites={SETATTR_ATTRIBUTE: 5},
    ),
    "tests/unit/test_service_failure_diagnostics.py": AllowedMock(
        reason=(
            "the service manager's own child is faked so the not-ready "
            "diagnostics can be produced without a real service"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_service_manager.py": AllowedMock(
        reason=(
            "the service manager's own child is faked so the manager's "
            "start/stop bookkeeping can be tested without a real service"
        ),
        sites={SETATTR_ATTRIBUTE: 2},
    ),
    "tests/unit/test_service_manager_log_excerpt.py": AllowedMock(
        reason=(
            "the service manager's own child is faked (still running) so the "
            "log-excerpt path of a service that never became ready can be read"
        ),
        sites={SETATTR_ATTRIBUTE: 2},
    ),
    "tests/unit/test_service_manager_temp_sweep_env.py": AllowedMock(
        reason=(
            "the recorder captures the environment the service's own spawn "
            "would have been given; the production's own ps probes are handed "
            "to the real Popen, so the pins read the service's env and not a "
            "probe's"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_service_restart_agent.py": AllowedMock(
        reason=(
            "the restart agent's fast path has to probe the service's "
            "readiness before it decides the service is up. The spawn is "
            "faked so the probe's answer is decided by the test; the real "
            "child cannot be the child because the file is about the probe's "
            "own bookkeeping, and a real service would have to be running "
            "and answering for the probe to have anything to report"
        ),
        sites={SETATTR_MODULE_STRING: 2},
    ),
    "tests/unit/test_service_spawn_disables_temp_sweep.py": AllowedMock(
        reason=(
            "the recorder captures the argv and the environment the service "
            "child would have been given; the reaper's ps probe is handed to "
            "the real Popen, so the pin reads the production's own code path"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_service_spawn_probe_budget.py": AllowedMock(
        reason=(
            "the recorder counts the processes the spawn path creates — the "
            "budget this file pins is one process, the service — and the second "
            "site is a tripwire: recording a start time must not create one"
        ),
        sites={SETATTR_ATTRIBUTE: 2},
    ),
    "tests/unit/test_service_spawn_shape.py": AllowedMock(
        reason=(
            "the recorder captures the argv the service manager spawns with; "
            "that argv is the shape the test asserts"
        ),
        sites={SETATTR_ATTRIBUTE: 2},
    ),
    "tests/unit/test_service_spawn_tags.py": AllowedMock(
        reason=(
            "the recorder captures the argv and the environment the service "
            "manager spawns with, which is what the spawn tags assert"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_service_spawn_teardown_is_complete.py": AllowedMock(
        reason=(
            "the service's own child is faked so the registry entry it writes "
            "can be read; the reaper's ps probe is handed to the real Popen"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_session_reuse_planning_phases.py": AllowedMock(
        reason=(
            "the recorder captures the argv the dispatch spawns, which is what "
            "the session-reuse assertion is about"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_shutdown_all_executions_checkpoints.py": AllowedMock(
        reason=(
            "the shutdown has to find every execution that is still running "
            "and checkpoint it. The child is a fake that stays alive, so the "
            "shutdown can be driven while it is running; the real executor "
            "cannot be the child because the file is about which executions "
            "the shutdown found, not about the work they were doing"
        ),
        sites={SETATTR_MODULE_STRING: 1},
    ),
    "tests/unit/test_spawn_repro_harness.py": AllowedMock(
        reason=(
            "a repro harness for the spawn path: the child is faked so the path "
            "can be replayed without a real service behind it"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_subagent_ledger.py": AllowedMock(
        reason=(
            "the replacement makes the claude spawn raise, so the failed-spawn "
            "path can be pinned — that spawn never produced a process, and "
            "every other spawn is handed to the real Popen"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_subprocess_cleanup.py": AllowedMock(
        reason=(
            "the background manager's process-group bookkeeping is what this "
            "file pins: the child has to be started in its own session and "
            "killed as a group. The child is mocked so the spawn's own kwargs "
            "can be read; the real child cannot be the child because the "
            "assertions are about the kill the manager sends, and a real "
            "child would really have to be killed"
        ),
        sites={PATCH_MODULE_STRING: 4},
    ),
    "tests/unit/test_tasks_generator_call_order.py": AllowedMock(
        reason=(
            "the recorder captures the argv and the stdin prompt of every "
            "dispatch of the two-stage task generation — the estimate's call, "
            "the synthesis's call, and the session flag each one carries — "
            "because the order the stages run in and the prompt each stage "
            "was given are what this file pins; the child cannot be the real "
            "one because the assertion is about the shape of the call the CLI "
            "reads, and really running it would really call the model"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_test_command_rules.py": AllowedMock(
        reason=(
            "a tripwire: the collect probe must not start a process, so the "
            "test makes spawning raise"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
    "tests/unit/test_undeclared_write_gate_baseline.py": AllowedMock(
        reason=(
            "a tripwire: the baseline must be read in pure Python, so every "
            "process start raises instead of starting one"
        ),
        sites={SETATTR_ATTRIBUTE: 2},
    ),
    "tests/unit/test_verification_plan_doc_structure.py": AllowedMock(
        reason=(
            "a tripwire: the structure check must not shell out, so the test "
            "makes subprocess raise"
        ),
        sites={SETATTR_ATTRIBUTE: 1},
    ),
}


def _is_subprocess_module(node: ast.AST) -> bool:
    """True when *node* refers to the ``subprocess`` module.

    Both ``subprocess`` and ``module.subprocess`` (the module imported
    into another module's namespace) count: the second is how a test
    reaches the very same object.
    """
    if isinstance(node, ast.Name):
        return node.id == "subprocess"
    if isinstance(node, ast.Attribute):
        return node.attr == "subprocess"
    return False


def _target_kind(node: ast.AST) -> str | None:
    """Which spelling of the spawn-point target *node* names.

    Returns ``"plain"`` for ``"subprocess.Popen"``, ``"module"`` for
    the module-qualified spelling (``"coding_tool.subprocess.Popen"``),
    and ``None`` when *node* is not a string target at all.

    The two spellings name the same object: ``coding_tool.subprocess``
    *is* the global ``subprocess`` module, so a target that reaches the
    spawn point through it replaces the spawn point exactly as the bare
    spelling does.  A gate that recognised only the bare spelling saw a
    clean tree while the harness suite was replacing the spawn point
    underneath it.
    """
    if isinstance(node, ast.Constant):
        return _target_kind_of_value(node.value)
    if isinstance(node, ast.JoinedStr):
        # An f-string target is built at runtime; a literal that spells
        # the whole name is still the same target.
        for part in node.values:
            if not isinstance(part, ast.Constant):
                continue
            kind = _target_kind_of_value(part.value)
            if kind is not None:
                return kind
    return None


def _target_kind_of_value(value: object) -> str | None:
    """Which spelling of the target the string *value* names."""
    if not isinstance(value, str):
        return None
    if value == MOCKED_TARGET:
        return "plain"
    if value.endswith(MODULE_TARGET_SUFFIX):
        return "module"
    return None


def _call_kind(node: ast.Call) -> str | None:
    """The mocking shape of *node*, or ``None`` when it is not a mock.

    One of ``"patch"``, ``"patch.object"`` or ``"setattr"``.
    """
    func = node.func
    if isinstance(func, ast.Name):
        if func.id == "patch":
            return "patch"
        if func.id == "setattr":
            return "setattr"
        return None
    if isinstance(func, ast.Attribute):
        if func.attr == "patch":
            return "patch"
        if func.attr == "object" and isinstance(func.value, (ast.Name, ast.Attribute)):
            inner = func.value
            if isinstance(inner, ast.Name) and inner.id == "patch":
                return "patch.object"
            if isinstance(inner, ast.Attribute) and inner.attr == "patch":
                return "patch.object"
        if func.attr == "setattr":
            return "setattr"
    return None


def find_popen_mocks(source: str) -> list[tuple[int, str]]:
    """Return ``(lineno, description)`` for every mock of ``Popen``.

    Args:
        source: The text of the test module to scan.

    Returns:
        One ``(lineno, description)`` pair per mock, in source order.
        The description names the shape — ``patch("subprocess.Popen")``
        and friends — and never quotes a line of the file, so a failure
        message cannot carry the file's own text.
    """
    tree = ast.parse(source)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        kind = _call_kind(node)
        if kind == "patch":
            target = _target_kind(node.args[0]) if node.args else None
            if target == "plain":
                found.append((node.lineno, PATCH_STRING))
            elif target == "module":
                found.append((node.lineno, PATCH_MODULE_STRING))
        elif kind == "patch.object":
            if (
                len(node.args) >= 2
                and _is_subprocess_module(node.args[0])
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == MOCKED_ATTRIBUTE
            ):
                found.append((node.lineno, PATCH_OBJECT))
        elif kind == "setattr":
            if not node.args:
                continue
            # ``monkeypatch.setattr("subprocess.Popen", fake)`` — the
            # string form of the same mock — and its module-qualified
            # spelling.
            target = _target_kind(node.args[0])
            if target == "plain":
                found.append((node.lineno, SETATTR_STRING))
                continue
            if target == "module":
                found.append((node.lineno, SETATTR_MODULE_STRING))
                continue
            if (
                len(node.args) >= 2
                and _is_subprocess_module(node.args[0])
                and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == MOCKED_ATTRIBUTE
            ):
                found.append((node.lineno, SETATTR_ATTRIBUTE))
    found.sort(key=lambda hit: hit[0])
    return found


def mock_site_counts(source: str) -> dict[str, int]:
    """Count the mock shapes in *source*, by shape.

    Args:
        source: The text of the test module to scan.

    Returns:
        One entry per mock shape, mapped to how many times the module
        uses it.  The shape names are the ones a registration writes
        down, so the two sides cannot drift apart.
    """
    counts: dict[str, int] = {}
    for _lineno, description in find_popen_mocks(source):
        counts[description] = counts.get(description, 0) + 1
    return counts


def unregistered_mock_sites(rel: str, source: str) -> list[str]:
    """Complain about every mock site in *source* that is not registered.

    Args:
        rel: The module's path relative to :data:`BACKEND_DIR`.
        source: The text of the test module to scan.

    Returns:
        One complaint per problem, empty when the module's mock sites
        are exactly the ones :data:`ALLOWED_MOCK_SITES` registers for it.
        A file that is not registered at all is reported once per site;
        a registered file is reported when a shape is missing, extra, or
        used more often than the registration allows.
    """
    mocks = find_popen_mocks(source)
    if not mocks:
        return []
    allowed = ALLOWED_MOCK_SITES.get(rel)
    if allowed is None:
        return [
            f"{rel}:{lineno}: {description} (the file is not registered)"
            for lineno, description in mocks
        ]
    counts = mock_site_counts(source)
    complaints: list[str] = []
    for description in sorted(set(counts) | set(allowed.sites)):
        found = counts.get(description, 0)
        permitted = allowed.sites.get(description, 0)
        if found != permitted:
            complaints.append(
                f"{rel}: {description} x{found}, but the registration "
                f"allows x{permitted}"
            )
    return complaints


def _test_modules():
    """Yield ``(relative_path, absolute_path)`` for every test module."""
    for path in sorted(TESTS_DIR.rglob("*.py")):
        rel = path.relative_to(BACKEND_DIR)
        if "__pycache__" in rel.parts:
            continue
        yield rel, path


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_no_popen_mocking() -> None:
    """No test module mocks the spawn point — and the gate can still fail.

    Two halves of one guarantee: the tree is clean, and the gate is
    not a rubber stamp.  A gate that cannot fail is indistinguishable
    from a passing one, so a violating sample is injected and has to
    be reported.
    """
    offenders: list[str] = []
    for rel, path in _test_modules():
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):  # pragma: no cover - unreadable file
            continue
        try:
            complaints = unregistered_mock_sites(str(rel), source)
        except SyntaxError:  # pragma: no cover - a broken file is another test's problem
            continue
        offenders.extend(complaints)

    assert not offenders, (
        "a test mocks subprocess.Popen outside the registration. The "
        "harness suite runs against the real spawn point: a mocked Popen "
        "passes whether the runner spawns the command line the adapter "
        "built or the wrong one, and it hides a regression that moves the "
        "spawn back out of the runner.\n  " + "\n  ".join(offenders)
    )

    # The gate has to be able to fail.
    injected = find_popen_mocks(
        "from unittest.mock import patch\n"
        "\n"
        "def test_something():\n"
        '    with patch("subprocess.Popen", fake):\n'
        "        run_the_thing()\n"
    )
    assert injected, (
        "the gate did not report an injected Popen mock, so it cannot "
        "fail and the assertion above proves nothing"
    )

    # ... and it has to be able to fail on the module-qualified
    # spelling too.  That spelling is the one the harness suite used:
    # a gate that only knew the bare spelling read a clean tree while
    # the spawn point was being replaced underneath it.
    injected_module = find_popen_mocks(
        "from unittest.mock import patch\n"
        "\n"
        "def test_something():\n"
        '    with patch("coding_tool.subprocess.Popen", fake):\n'
        "        run_the_thing()\n"
    )
    assert injected_module, (
        "the gate did not report an injected module-qualified Popen "
        "mock, so it cannot fail on the spelling the harness suite "
        "actually used, and the assertion above proves nothing"
    )


def test_a_registered_file_may_not_add_a_new_mock_point() -> None:
    """A registered file may not grow a mock site without being registered.

    The registration says which mock shapes a file may use and how many
    times each of them may occur.  A file that adds one -- a shape it
    never used, or one more occurrence of a shape it already had -- has
    to be registered again.  Otherwise the registration degrades into a
    blanket permission for that file, and the next mock point arrives
    with nobody reading what it replaced the spawn point for.
    """
    rel = "tests/unit/test_service_manager.py"
    assert rel in ALLOWED_MOCK_SITES, (
        "the example file is not registered, so this test proves nothing "
        "about a registered file"
    )
    permitted = ALLOWED_MOCK_SITES[rel].sites.get(SETATTR_ATTRIBUTE, 0)
    injected = (
        "import subprocess\n"
        'monkeypatch.setattr(subprocess, "Popen", fake)\n'
    ) * (permitted + 1)
    complaints = unregistered_mock_sites(rel, injected)
    assert complaints, (
        "a registered file may add a new mock point unnoticed: the "
        "registration is supposed to say how many mock sites the file "
        "has, and the gate is supposed to hold the file to it"
    )


def test_a_registered_file_may_not_swap_its_mock_shape() -> None:
    """The registration says *which* shape a file replaces the spawn with.

    A file that replaces it in a way the registration does not name -- a
    shape it never used, or a shape it no longer uses -- is a red gate.
    The registration is the only place that says what the file observes
    through the replacement, so a replacement it does not describe is a
    replacement nobody read.
    """
    rel = "tests/unit/test_service_manager.py"
    injected = (
        "from unittest.mock import patch\n"
        "\n"
        "with patch.object(subprocess, \"Popen\"):\n"
        "    pass\n"
    )
    complaints = unregistered_mock_sites(rel, injected)
    assert complaints, (
        "a registered file may replace the spawn point in a way the "
        "registration does not name, and the gate did not notice"
    )


def test_the_gate_catches_every_mocking_shape() -> None:
    """Each forbidden shape is reported, and each allowed one is not.

    The allowed shapes matter as much as the forbidden ones: a gate
    that also flagged a test which merely *mentions*
    ``"subprocess.Popen"`` would flag the harness suite's own check
    that the dispatch module does not spawn, and would be allowlisted
    within a week.
    """
    shapes = {
        "patch": 'with patch("subprocess.Popen", fake):\n    pass\n',
        "patch.object": "with patch.object(subprocess, \"Popen\"):\n    pass\n",
        "setattr": "monkeypatch.setattr(subprocess, \"Popen\", fake)\n",
        "module.setattr": "monkeypatch.setattr(ct.subprocess, \"Popen\", fake)\n",
        "setattr string": 'monkeypatch.setattr("subprocess.Popen", fake)\n',
        "module patch string": (
            'with patch("coding_tool.subprocess.Popen", fake):\n    pass\n'
        ),
        "module setattr string": (
            'monkeypatch.setattr("coding_tool.subprocess.Popen", fake)\n'
        ),
    }
    for label, source in shapes.items():
        hits = find_popen_mocks(source)
        assert hits, f"the gate did not report the {label} shape"

    allowed = {
        "mention": 'assert "subprocess.Popen" not in source\n',
        "other attribute": 'monkeypatch.setattr(subprocess, "DEVNULL", fake)\n',
        "other module": 'monkeypatch.setattr(other, "Popen", fake)\n',
        "another module's Popen": 'with patch("other_thing.Popen", fake):\n    pass\n',
        "no mock": "process = subprocess.Popen(argv)\n",
    }
    for label, source in allowed.items():
        assert not find_popen_mocks(source), f"the gate reported the {label} shape"


def test_the_allowlist_names_no_harness_test() -> None:
    """The harness test suite may never be allowlisted.

    The harness suite is the one that runs against the real spawn
    point.  An entry for it would turn "no harness test mocks Popen"
    into "no harness test mocks Popen except the ones somebody listed",
    which is the rule this gate exists to remove.
    """
    offenders = [
        name
        for name in ALLOWED_MOCK_SITES
        if any(name.startswith(prefix) for prefix in HARNESS_TEST_DIRS)
    ]
    assert not offenders, (
        "ALLOWED_MOCK_SITES names a harness test module. The harness "
        "suite runs against the real spawn point and may not mock "
        "it.\n  " + "\n  ".join(offenders)
    )


def test_every_allowlist_entry_is_used_and_explained() -> None:
    """No stale entries, no stale shapes, and no entry without a reason.

    A stale entry is a hole: the mock is deleted, the entry stays, and
    the next person to add the mock finds it already allowed.  A stale
    *shape* is the same hole one level down: the file keeps mocking
    Popen, but not the way the registration says it does, so the
    registration no longer describes anything.  An entry without a
    reason is a hole with a worse shape, because nobody can tell
    whether it is still true.
    """
    used: set[str] = set()
    shapes: dict[str, dict[str, int]] = {}
    for rel, path in _test_modules():
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):  # pragma: no cover - unreadable file
            continue
        try:
            counts = mock_site_counts(source)
        except SyntaxError:  # pragma: no cover - a broken file is another test's problem
            continue
        if counts:
            used.add(str(rel))
            shapes[str(rel)] = counts

    stale = [name for name in ALLOWED_MOCK_SITES if name not in used]
    assert not stale, (
        "ALLOWED_MOCK_SITES names a file that no longer mocks Popen. A "
        "stale entry is a hole: the mock comes back and finds itself "
        "already allowed.\n  " + "\n  ".join(stale)
    )

    unused_shapes = [
        f"{name}: {shape} x{count}"
        for name, allowed in ALLOWED_MOCK_SITES.items()
        for shape, count in sorted(allowed.sites.items())
        if shapes.get(name, {}).get(shape, 0) != count
    ]
    assert not unused_shapes, (
        "ALLOWED_MOCK_SITES registers a mock site the file does not have "
        "that way. A registration that no longer describes the file is a "
        "hole: the next mock point arrives and finds itself already "
        "allowed.\n  " + "\n  ".join(unused_shapes)
    )

    unexplained = [
        name
        for name, allowed in ALLOWED_MOCK_SITES.items()
        if not allowed.reason.strip()
    ]
    assert not unexplained, (
        "ALLOWED_MOCK_SITES has an entry without a reason. The reason is "
        "the part a reviewer needs; an entry without one cannot be "
        "checked.\n  " + "\n  ".join(unexplained)
    )

    unknown_shapes = [
        f"{name}: {shape}"
        for name, allowed in ALLOWED_MOCK_SITES.items()
        for shape in sorted(allowed.sites)
        if shape not in MOCK_SHAPES
    ]
    assert not unknown_shapes, (
        "ALLOWED_MOCK_SITES registers a mock shape the gate does not "
        "recognise. A shape that cannot be scanned matches nothing, so it "
        "reads as a permission for a site nobody checked.\n  "
        + "\n  ".join(unknown_shapes)
    )


def test_every_registration_explains_itself() -> None:
    """A registration has to carry a reason, and the reason has to be one.

    The reason is the part a reviewer reads: it says what the test
    observes through the replacement and why the child that was faked
    cannot be the real one.  A reason that only says where the mock
    came from -- "it was already there" -- is not a reason at all: it
    grants a site without anybody having checked what the faked child
    stands in for.

    So this is a mechanical check on the words, not a judgement about
    prose: a registration may not carry a provenance excuse, and it
    may not be so short that it cannot name both halves.
    """
    thin = [
        f"{name} ({len(allowed.reason)} chars)"
        for name, allowed in ALLOWED_MOCK_SITES.items()
        if len(allowed.reason.strip()) < MIN_REASON_LENGTH
    ]
    assert not thin, (
        "ALLOWED_MOCK_SITES has a reason too short to say what the test "
        "observes through the replacement and why that child cannot be "
        "the real one.\n  " + "\n  ".join(thin)
    )

    excused = [
        f"{name}: {phrase!r}"
        for name, allowed in ALLOWED_MOCK_SITES.items()
        for phrase in BANNED_REASON_PHRASES
        if phrase in allowed.reason.lower() or phrase in allowed.reason
    ]
    assert not excused, (
        "ALLOWED_MOCK_SITES justifies a replacement by its history. "
        "Provenance says when a mock appeared, never why this child may "
        "be faked.\n  " + "\n  ".join(excused)
    )


def test_the_gate_reads_the_real_tree() -> None:
    """The scan target must be the test tree, and it must not be empty.

    A gate whose scan root has moved reads nothing and passes
    vacuously — which is how the original defect shipped: the paths
    were there and the check was not running.
    """
    modules = list(_test_modules())
    assert modules, (
        "the test tree came back empty, so the gate would scan nothing "
        "and pass vacuously"
    )
    assert any(
        str(rel).startswith(HARNESS_TEST_DIRS[0]) for rel, _ in modules
    ), (
        "the harness unit tests are not in the scanned tree, so the "
        "suite this gate is about would not be read"
    )
