"""Unit tests for the crash-analysis lane.

What is under test
------------------
``backend/crash_analysis.py`` answers one question — *where did this
crash come from?* — and, when the answer is "the framework, and the
process died before it dispatched anything", hands the failure to the
framework-fix lane.

The 2026-12-27 incident is the shape every case below is built from: an
executor that died two seconds into its run, on a transient timeout
while asking CC Switch for the provider chain, at a point where the
plan's own code had not run at all.

The contract the tests pin
--------------------------
* **The verdict comes from the traceback's frames.** A frame under the
  framework checkout is framework code; a frame under the plan's own
  project directory is plan code; the standard library belongs to
  neither. The frames are walked innermost first, because the last
  frame is where the exception was raised.
* **A startup crash is a crash with no active task.** After the
  attribution change, ``active_task_id`` is ``None`` for a process that
  died before it dispatched anything — which is exactly the case that
  belongs to the framework's startup path.
* **"Unknown" is an answer.** A missing or malformed traceback yields
  the unknown verdict, never an exception.
* **Only a framework startup crash is dispatched.** A crash in the
  plan's own code is the plan's to answer for; a crash with a task
  running is a task-time crash the existing lanes already read.
* **Nothing here raises.** A crash has already happened; a second
  failure while analysing it is worse than an analysis that says
  nothing.

The framework-fix lane is reached through monkeypatched seams
(``framework_fix.spawner.dispatch_hit`` and ``framework_fix.lifecycle.hold``),
so no test in this file touches the production state database — the
suite's hermetic environment redirects it to a throwaway, and these
cases do not open it at all.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import crash_analysis


#: The error line the 2026-12-27 incident ended on.
INCIDENT_ERROR_LINE = (
    "provider_order.ProviderOrderError: api_unreachable: TimeoutError: "
    "timed out [asked http://127.0.0.1:4000/api/providers]"
)


def _incident_traceback(framework_root: Path) -> str:
    """The incident's traceback, rooted at ``framework_root``.

    Two traceback sections, because that is what a chained exception
    produces: the timeout underneath, and the framework error it caused.
    The last frame is the one that raised.
    """
    return "\n".join([
        "Traceback (most recent call last):",
        f'  File "{framework_root}/backend/provider_order.py", line 315, in _chain_from_api',
        "    with urllib.request.urlopen(request, timeout=_API_TIMEOUT_SEC) as resp:",
        '  File "/opt/homebrew/lib/python3.11/urllib/request.py", line 216, in urlopen',
        "    return opener.open(url, data, timeout)",
        '  File "/opt/homebrew/lib/python3.11/socket.py", line 718, in readinto',
        "    return self._sock.recv_into(b)",
        "TimeoutError: timed out",
        "",
        "The above exception was the direct cause of the following exception:",
        "",
        "Traceback (most recent call last):",
        f'  File "{framework_root}/backend/cli.py", line 986, in main',
        "    autonomous_coding(",
        f'  File "{framework_root}/backend/agent.py", line 15728, in autonomous_coding',
        "    provider_priority_list = load_fallback_order()",
        f'  File "{framework_root}/backend/provider_order.py", line 583, in load_fallback_order',
        "    return list(_load_fallback_order_cached())",
        f'  File "{framework_root}/backend/provider_order.py", line 333, in _chain_from_api',
        "    raise ProviderOrderError(",
        INCIDENT_ERROR_LINE,
        "",
    ])


def _plan_traceback(project_dir: Path) -> str:
    """A traceback whose frames all live in the plan's own code."""
    return "\n".join([
        "Traceback (most recent call last):",
        f'  File "{project_dir}/src/main.py", line 12, in run',
        "    return build()",
        f'  File "{project_dir}/src/build.py", line 40, in build',
        "    raise ValueError('the plan's own bug')",
        "ValueError: the plan's own bug",
        "",
    ])


def _seed_verification_round(plan_id: str, round_n: int) -> None:
    """Put the plan's verification row at ``round_n`` in the throwaway store.

    The round lives in the plan's own state, in the authoritative
    ``plan_verification`` row, and the plan's routing row is what makes
    the state readable at all.  The suite's hermetic environment points
    that store at a scratch database, so this writes nothing an operator
    would ever read.
    """
    from config_paths import resolve_state_db_path
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.verification_repository import (
        VerificationRepository,
    )
    from tests.fixtures.authority_harness import insert_plan_routing_row

    conn = open_db(resolve_state_db_path())
    try:
        migrate(conn)
        insert_plan_routing_row(
            conn,
            plan_id,
            replace=True,
            substage=None,
            current_phase="executing",
            version=0,
            completed_phases="[]",
            review_rounds="{}",
            flags="{}",
            verification=json.dumps({
                "status": "pending",
                "round": round_n,
                "max_rounds": 3,
                "stop_reason": None,
            }),
            last_updated="2026-12-30T00:00:00",
            updated_at="2026-12-30T00:00:00Z",
        )
        VerificationRepository(conn).insert(
            plan_id, "running", round=round_n, max_rounds=3
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def dispatched(monkeypatch):
    """Record the dispatches instead of making them.

    The framework-fix lane's real entry opens the registry, and the
    registry opens a database.  Replacing the two seams keeps this file
    out of the state database entirely — the production ``.pdt/state.db``
    is never opened by a test here.
    """
    import framework_fix.lifecycle as lifecycle
    import framework_fix.spawner as spawner

    calls: dict = {"dispatch": [], "hold": []}

    def _dispatch_hit(*, hit, reproduction=None, repo="", **kwargs):
        calls["dispatch"].append({
            "hit": hit,
            "reproduction": reproduction,
            "repo": repo,
        })
        return {
            "action": "spawned",
            "blocking": True,
            "disposition": "fix_plan",
            "fingerprint": "fp-123",
            "fix_plan_id": "fix-20260101-0001",
            "decision": None,
        }

    def _hold(**kwargs):
        calls["hold"].append(kwargs)
        return None

    monkeypatch.setattr(spawner, "dispatch_hit", _dispatch_hit)
    monkeypatch.setattr(lifecycle, "hold", _hold)
    return calls


# ---------------------------------------------------------------------------
# The verdict
# ---------------------------------------------------------------------------


def test_the_incident_shape_is_a_framework_startup_crash(tmp_path: Path) -> None:
    """Framework frames, and no task running: this is the framework's fault."""
    framework_root = tmp_path / "framework"
    report = {
        "active_task_id": None,
        "traceback": _incident_traceback(framework_root),
    }

    analysis = crash_analysis.analyze_crash(
        report,
        framework_root=framework_root,
        project_dir=tmp_path / "project",
    )

    assert analysis["origin"] == "framework"
    assert analysis["startup"] is True
    assert analysis["error_class"] == "ProviderOrderError"
    assert analysis["first_error_line"] == INCIDENT_ERROR_LINE
    assert "backend/provider_order.py" in analysis["framework_files"]
    assert "backend/agent.py" in analysis["framework_files"]


def test_the_framework_files_are_relative_and_in_traceback_order(
    tmp_path: Path,
) -> None:
    """Repo-relative, without repeats, in the order the frames appear."""
    framework_root = tmp_path / "framework"
    report = {
        "active_task_id": None,
        "traceback": _incident_traceback(framework_root),
    }

    analysis = crash_analysis.analyze_crash(
        report, framework_root=framework_root, project_dir=tmp_path / "project"
    )

    assert analysis["framework_files"] == [
        "backend/provider_order.py",
        "backend/cli.py",
        "backend/agent.py",
    ]
    # The standard library belongs to neither side.
    assert all(
        not name.startswith("/opt/") for name in analysis["framework_files"]
    )


def test_frames_only_under_the_project_are_the_plans_fault(tmp_path: Path) -> None:
    """The plan's own code is the plan's to answer for."""
    project_dir = tmp_path / "project"
    report = {
        "active_task_id": None,
        "traceback": _plan_traceback(project_dir),
    }

    analysis = crash_analysis.analyze_crash(
        report, framework_root=tmp_path / "framework", project_dir=project_dir
    )

    assert analysis["origin"] == "plan"
    assert analysis["project_files"] == ["src/main.py", "src/build.py"]
    assert analysis["framework_files"] == []
    assert analysis["error_class"] == "ValueError"


def test_no_traceback_is_an_unknown_verdict(tmp_path: Path) -> None:
    """Nothing to read is not a guess."""
    report = {"active_task_id": None}

    analysis = crash_analysis.analyze_crash(
        report, framework_root=tmp_path / "framework", project_dir=tmp_path / "project"
    )

    assert analysis["origin"] == "unknown"
    assert analysis["error_class"] == ""
    assert analysis["first_error_line"] == ""


def test_a_malformed_report_never_raises(tmp_path: Path) -> None:
    """Every shape of broken report answers ``unknown``."""
    for broken in (None, [], "not a report", 42, {"traceback": 42}):
        analysis = crash_analysis.analyze_crash(
            broken,
            framework_root=tmp_path / "framework",
            project_dir=tmp_path / "project",
        )
        assert analysis["origin"] == "unknown", broken


def test_a_crash_with_a_task_running_is_not_a_startup_crash(
    tmp_path: Path,
) -> None:
    """A task was running, so this is not a startup crash."""
    framework_root = tmp_path / "framework"
    report = {
        "active_task_id": "repair-152-2",
        "traceback": _incident_traceback(framework_root),
    }

    analysis = crash_analysis.analyze_crash(
        report, framework_root=framework_root, project_dir=tmp_path / "project"
    )

    assert analysis["origin"] == "framework"
    assert analysis["startup"] is False


def test_the_analysis_is_json_able(tmp_path: Path) -> None:
    """The artifact is a document, so it has to survive being written."""
    framework_root = tmp_path / "framework"
    report = {
        "active_task_id": None,
        "traceback": _incident_traceback(framework_root),
    }

    analysis = crash_analysis.analyze_crash(
        report, framework_root=framework_root, project_dir=tmp_path / "project"
    )

    assert json.loads(json.dumps(analysis)) == analysis


# ---------------------------------------------------------------------------
# The routing
# ---------------------------------------------------------------------------


def test_a_framework_startup_crash_is_dispatched_and_held(
    tmp_path: Path, dispatched
) -> None:
    """The whole point: the crash reaches the lane that fixes the framework."""
    framework_root = tmp_path / "framework"
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    report = {
        "active_task_id": None,
        "traceback": _incident_traceback(framework_root),
    }

    artifact = crash_analysis.route_crash(
        "plan-1",
        plan_dir,
        tmp_path / "project",
        report,
        framework_root=framework_root,
    )

    assert artifact is not None
    assert len(dispatched["dispatch"]) == 1, "the crash was not dispatched"
    dispatch = dispatched["dispatch"][0]
    hit = dispatch["hit"]
    assert hit.vp_id is None
    assert hit.plan_id == "plan-1"
    assert hit.error_class == "ProviderOrderError"
    assert hit.first_error_line == INCIDENT_ERROR_LINE
    assert "backend/provider_order.py" in list(hit.framework_files)
    assert hit.acceptance_critical is True
    assert hit.out_of_scope_change is True
    assert dispatch["reproduction"] is None
    assert dispatch["repo"] == str(framework_root)

    assert len(dispatched["hold"]) == 1, "the plan was not held"
    hold = dispatched["hold"][0]
    assert hold["plan_id"] == "plan-1"
    assert hold["vp_id"] == "", "the hold must cover the whole plan"
    assert hold["fingerprint"] == "fp-123"
    assert hold["source"] == "startup_crash_analysis"


def test_a_crash_with_a_task_running_is_not_dispatched(
    tmp_path: Path, dispatched
) -> None:
    """A task-time crash is not the framework's startup path."""
    framework_root = tmp_path / "framework"
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    report = {
        "active_task_id": "repair-152-2",
        "traceback": _incident_traceback(framework_root),
    }

    artifact = crash_analysis.route_crash(
        "plan-1",
        plan_dir,
        tmp_path / "project",
        report,
        framework_root=framework_root,
    )

    assert artifact is not None
    assert dispatched["dispatch"] == []
    assert dispatched["hold"] == []
    assert artifact["routing"]["action"] == "none"


def test_a_plan_crash_is_not_dispatched(tmp_path: Path, dispatched) -> None:
    """The plan's own code is the plan's to answer for."""
    project_dir = tmp_path / "project"
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    report = {
        "active_task_id": None,
        "traceback": _plan_traceback(project_dir),
    }

    artifact = crash_analysis.route_crash(
        "plan-1",
        plan_dir,
        project_dir,
        report,
        framework_root=tmp_path / "framework",
    )

    assert artifact is not None
    assert dispatched["dispatch"] == []
    assert artifact["origin"] == "plan"
    assert artifact["routing"]["action"] == "none"


def test_an_unknown_crash_is_not_dispatched(tmp_path: Path, dispatched) -> None:
    """Nothing to attribute means nothing to dispatch."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    artifact = crash_analysis.route_crash(
        "plan-1",
        plan_dir,
        tmp_path / "project",
        {"active_task_id": None},
        framework_root=tmp_path / "framework",
    )

    assert artifact is not None
    assert dispatched["dispatch"] == []
    assert artifact["origin"] == "unknown"
    assert artifact["routing"]["action"] == "none"


def test_no_fix_plan_means_no_hold(tmp_path: Path, monkeypatch) -> None:
    """A dispatcher that built no plan has nothing to hold the plan for."""
    import framework_fix.spawner as spawner

    holds: list = []

    def _dispatch_hit(*, hit, reproduction=None, repo="", **kwargs):
        return {
            "action": "not_blocking",
            "blocking": False,
            "disposition": "",
            "fingerprint": "fp-123",
            "fix_plan_id": "",
            "decision": None,
        }

    monkeypatch.setattr(spawner, "dispatch_hit", _dispatch_hit)
    monkeypatch.setattr(
        "framework_fix.lifecycle.hold", lambda **kwargs: holds.append(kwargs)
    )

    framework_root = tmp_path / "framework"
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    artifact = crash_analysis.route_crash(
        "plan-1",
        plan_dir,
        tmp_path / "project",
        {
            "active_task_id": None,
            "traceback": _incident_traceback(framework_root),
        },
        framework_root=framework_root,
    )

    assert artifact is not None
    assert holds == [], "a plan was held for a fix that was never built"
    assert artifact["routing"]["fix_plan_id"] == ""
    assert artifact["routing"]["held"] is False


def test_the_hold_carries_the_plans_verification_round(
    tmp_path: Path, dispatched
) -> None:
    """The round the plan is on is the round the hold is recorded against.

    The round comes from the plan's own state, read through the reader
    every other reader goes through -- not from a sidecar file.
    """
    _seed_verification_round("plan-1", 4)
    framework_root = tmp_path / "framework"
    plan_dir = tmp_path / "plan-1"
    plan_dir.mkdir()

    crash_analysis.route_crash(
        "plan-1",
        plan_dir,
        tmp_path / "project",
        {
            "active_task_id": None,
            "traceback": _incident_traceback(framework_root),
        },
        framework_root=framework_root,
    )

    assert len(dispatched["hold"]) == 1
    assert dispatched["hold"][0]["round_no"] == 4


def test_a_plan_without_state_is_held_on_round_zero(
    tmp_path: Path, dispatched
) -> None:
    """No state is round zero, not a failed hold."""
    framework_root = tmp_path / "framework"
    plan_dir = tmp_path / "plan-1"
    plan_dir.mkdir()

    crash_analysis.route_crash(
        "plan-1",
        plan_dir,
        tmp_path / "project",
        {
            "active_task_id": None,
            "traceback": _incident_traceback(framework_root),
        },
        framework_root=framework_root,
    )

    assert len(dispatched["hold"]) == 1
    assert dispatched["hold"][0]["round_no"] == 0


def test_the_artifact_is_written_where_a_reader_can_find_it(
    tmp_path: Path, dispatched
) -> None:
    """The analysis is written under the plan's own directory."""
    framework_root = tmp_path / "framework"
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    report = {
        "active_task_id": None,
        "traceback": _incident_traceback(framework_root),
    }

    artifact = crash_analysis.route_crash(
        "plan-1",
        plan_dir,
        tmp_path / "project",
        report,
        framework_root=framework_root,
    )

    path = plan_dir / "crash_analysis.json"
    assert path.exists()
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["plan_id"] == "plan-1"
    assert written["origin"] == "framework"
    assert written["startup"] is True
    assert written["error_class"] == "ProviderOrderError"
    assert written["first_error_line"] == INCIDENT_ERROR_LINE
    assert written["routing"]["action"] == "spawned"
    assert written["routing"]["fix_plan_id"] == "fix-20260101-0001"
    assert written["routing"]["fingerprint"] == "fp-123"
    assert written["analyzed_at"]
    assert artifact == written


def test_the_artifact_names_the_crash_report_it_describes(
    tmp_path: Path, dispatched
) -> None:
    """The artifact points at the report a reader has to open."""
    framework_root = tmp_path / "framework"
    plan_dir = tmp_path / "plan"
    (plan_dir / "logs").mkdir(parents=True)
    (plan_dir / "logs" / "executor_crash_20261227T105251635739Z.json").write_text(
        "{}", encoding="utf-8"
    )

    artifact = crash_analysis.route_crash(
        "plan-1",
        plan_dir,
        tmp_path / "project",
        {
            "active_task_id": None,
            "traceback": _incident_traceback(framework_root),
        },
        framework_root=framework_root,
    )

    assert artifact is not None
    assert artifact["crash_report"] == (
        "executor_crash_20261227T105251635739Z.json"
    )


def test_a_broken_dispatch_is_not_a_second_crash(tmp_path: Path, monkeypatch) -> None:
    """The analysis must not fail the run that already failed."""
    import framework_fix.spawner as spawner

    def _explode(*args, **kwargs):
        raise RuntimeError("the lane is on fire")

    monkeypatch.setattr(spawner, "dispatch_hit", _explode)

    framework_root = tmp_path / "framework"
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    artifact = crash_analysis.route_crash(
        "plan-1",
        plan_dir,
        tmp_path / "project",
        {
            "active_task_id": None,
            "traceback": _incident_traceback(framework_root),
        },
        framework_root=framework_root,
    )

    assert artifact is None

    # The analysis is on disk even though the routing could not finish:
    # the verdict is the valuable part, and it was reached before the
    # dispatch was attempted.
    written = json.loads(
        (plan_dir / "crash_analysis.json").read_text(encoding="utf-8")
    )
    assert written["origin"] == "framework"
    assert written["error_class"] == "ProviderOrderError"


# ---------------------------------------------------------------------------
# The production path — the route's own execution monitor
# ---------------------------------------------------------------------------


def test_a_crashed_executor_reaches_the_crash_analysis_lane(
    tmp_path: Path, monkeypatch, reclaim_workers
) -> None:
    """The route's own watcher hands a crashed run to the lane.

    This is the production entry: the execution monitor thread -- the
    one that decides what a crashed run means -- reaching the
    crash-analysis lane with the crash report it just wrote.  The route
    asks the question; what to do with the answer is the lane's
    business, not the route's.
    """
    from tests.unit.test_executor_watcher_handoff import (
        _isolate_server,
        _release_and_join,
    )

    server, plan_id, project_dir, plan_dir, calls, fake = _isolate_server(
        tmp_path, monkeypatch, returncode=1,
    )

    routed: list = []
    monkeypatch.setattr(
        crash_analysis,
        "route_crash",
        lambda *args, **kwargs: routed.append((args, kwargs)),
    )

    server.start_execution(
        plan_id,
        server.StartExecutionRequest(project_dir=str(project_dir)),
    )
    _release_and_join(fake, calls, reclaim_workers)

    assert routed, (
        "the crashed executor never reached the crash-analysis lane"
    )
    args, _kwargs = routed[0]
    assert args[0] == plan_id
    assert Path(args[1]) == plan_dir
    assert Path(args[2]) == project_dir

    report = args[3]
    assert isinstance(report, dict)
    assert report["active_task_id"] is None, (
        "the report still names a task; the lane would read this as a "
        "task-time crash rather than a startup crash"
    )
    assert report["killed_by"] == "exit_code"


def test_a_clean_exit_never_reaches_the_crash_analysis_lane(
    tmp_path: Path, monkeypatch, reclaim_workers
) -> None:
    """A run that ended well is not a crash, so it is not analysed."""
    from tests.unit.test_executor_watcher_handoff import (
        _isolate_server,
        _release_and_join,
    )

    server, plan_id, project_dir, plan_dir, calls, fake = _isolate_server(
        tmp_path, monkeypatch, returncode=0,
    )

    routed: list = []
    monkeypatch.setattr(
        crash_analysis,
        "route_crash",
        lambda *args, **kwargs: routed.append((args, kwargs)),
    )

    server.start_execution(
        plan_id,
        server.StartExecutionRequest(project_dir=str(project_dir)),
    )
    _release_and_join(fake, calls, reclaim_workers)

    assert routed == [], "a clean exit was analysed as a crash"
