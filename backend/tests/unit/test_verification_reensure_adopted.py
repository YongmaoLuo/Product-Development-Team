"""The re-ensure that adopted a listener which does not answer (2026-12-30).

The failure this covers
-----------------------
On 2026-12-30 the plan ``20261214-Perpetual-Selection`` failed four
verification rounds in a row with ``verification_stop_reason=
service_preflight_failed``.  The round log said, every single time::

    [service_freshness] vp=__preflight__: the re-ensure of service 'api'
    was not adopted: the health URL http://127.0.0.1:8651/... did not
    answer 200

What was on port 8651 was a **wedged orphan** uvicorn: ``ppid=1``, started
2026-12-27, 49 threads blocked in a Python ``RLock`` wait and an event
loop parked in ``select``.  It accepted TCP and never answered anything.

Why the framework kept it
~~~~~~~~~~~~~~~~~~~~~~~~~
``service_manager.ensure_services`` decides "stale" by **mtime** only::

    stale = (not ignore_freshness and newest_source is not None
             and probe.process_start_epoch is not None
             and probe.process_start_epoch < newest_source)

The project's newest source file was **older** than the listener, so
``stale`` was ``False`` and the manager took the **adopt** branch: it
answered ``origin="adopted"``, ``ready=True``, detail "adopted a live,
fresh, matching listener" — and it asked the listener **no health
question at all**.  The round then asked the health URL, was refused,
re-ensured, **adopted the same process again**, was refused again, and
blocked the round.

So a re-ensure that only re-ensures can never recover from a listener
that is *there but does not answer*.  The round has to take the port
back — exactly once, and only when the listener is ours and unowned.

What these tests pin
--------------------
1. an **adopted** listener that does not answer is reclaimed (SIGTERM,
   then SIGKILL when it survives), the service is started **once** more,
   and the round is restored — and the kill went through
   ``service_manager.kill_service`` with a reason on the record;
2. a listener a **live** round owns is never signalled;
3. a runtime the round **spawned** itself is never signalled — the
   behaviour for that case is unchanged;
4. when the second attempt fails too, the answer names **both** attempts;
5. a listener that stops on SIGTERM is not signalled a second time.

No real process is started and no socket is opened: the manager's
``ensure_services``, the kill path and the port probe are all fakes, and
the fakes model the incident (a process that ignores SIGTERM and dies on
SIGKILL).
"""

from __future__ import annotations

import json
import signal
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import verification_agent  # noqa: E402
from verification_agent import Orchestrator  # noqa: E402


#: The port the wedged listener of the incident held.
PORT = 8651

#: The pid of that listener — an orphan, so it is in no ledger.
ADOPTED_PID = 29415

#: The pid of the fresh instance the reclaim brings up.
SPAWNED_PID = 29416

#: The owner token of a round that is still running.
LIVE_OWNER = "round-token-live"

#: The owner token of a round that is gone.
DEAD_OWNER = "round-token-dead"


def _make_agent(tmp_path: Path) -> Orchestrator:
    """An agent with an empty plan and an empty project."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)
    agent = Orchestrator(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=None,
    )
    _declare(agent)
    agent.start_verification_round(1)
    return agent


def _declare(agent: Orchestrator) -> None:
    """Give the round one declared service, with a health URL."""
    from service_declaration import ServiceDeclaration

    agent._service_declarations = {
        "api": ServiceDeclaration(
            name="api",
            port=PORT,
            start_cmd="python -m api.server",
            cwd=".",
            health_url=f"http://127.0.0.1:{PORT}/api/selection/strategies",
        ),
    }


def _runtime(
    name: str = "api", port: int = PORT, pid: int = ADOPTED_PID,
    origin: str = "adopted", ready: bool = True, detail: str = "",
) -> Any:
    """A runtime as the service manager hands one out."""
    import service_manager as sm

    return sm.ServiceRuntime(
        name=name,
        port=port,
        pid=pid,
        origin=origin,
        ready=ready,
        detail=detail,
        start_cmd="python -m api.server",
    )


def _map(*runtimes: Any) -> Any:
    """A runtime map carrying *runtimes*."""
    import service_manager as sm

    return sm.ServiceRuntimeMap(runtimes={r.name: r for r in runtimes})


class _World:
    """The state of the machine the fake manager and the fake kill share.

    ``listening``
        Is a listener on the port?  The wedged one holds it until the
        SIGKILL lands — that is the incident.
    ``healthy``
        Does the listener answer its health URL?  The wedged one does
        not; a fresh instance does.
    ``ignores_sigterm``
        Does the listener survive a SIGTERM?  The wedged one did.
    ``refuses``
        Does the manager refuse the signal?  It refuses a recycled pid,
        an unanchored one, and a process tree it could not read — and a
        refusal is a case an operator needs to see.
    """

    def __init__(self) -> None:
        self.listening = True
        self.healthy = False
        self.ignores_sigterm = True
        self.refuses = False
        #: Every plan directory the round asked the **owner registry**
        #: about — the record that the ownership question was asked at
        #: all, and not merely answered.
        self.owners_calls: List[Path] = []


class _KillRecorder:
    """The ``kill_service`` the test installs, and what it recorded.

    The signature is the real one (``backend/service_manager.py``), so a
    call that the production code could not make would fail here too.
    """

    def __init__(self, world: _World) -> None:
        self.world = world
        self.calls: List[Dict[str, Any]] = []

    def __call__(
        self,
        runtime: Any,
        caller: str = "",
        reason: str = "",
        round_token: str = "",
        *,
        plan_dir: Optional[Path] = None,
        sig: int = signal.SIGTERM,
        pids: Optional[List[int]] = None,
        pgid: Any = None,
        pids_first: bool = False,
        fallback_to_pids: bool = True,
    ) -> Dict[str, Any]:
        targets = list(pids or [])
        self.calls.append({
            "runtime": runtime,
            "caller": caller,
            "reason": reason,
            "round_token": round_token,
            "plan_dir": plan_dir,
            "sig": int(sig),
            "pids": targets,
            "pgid": pgid,
            "pids_first": pids_first,
        })
        signalled: List[str] = []
        signalled_pids: List[int] = []
        refused: List[Dict[str, Any]] = []
        if self.world.refuses:
            # The manager refused: a recycled pid, an unanchored one, or
            # a process tree it could not read.  Nothing goes out.
            refused = [{"pid": int(targets[0]) if targets else None,
                        "reason": "no_start_time_recorded"}]
        else:
            for pid in targets:
                signalled.append(f"pid {pid} {_signal_name(sig)}")
                signalled_pids.append(int(pid))
        if self.world.refuses:
            pass
        elif sig == signal.SIGKILL:
            # The wedge is broken by the only signal it cannot ignore.
            self.world.listening = False
        elif self.world.ignores_sigterm:
            # The signal went out and the service ignored it.
            pass
        else:
            self.world.listening = False
        return {
            "event": "kill_requested",
            "pid": getattr(runtime, "pid", None),
            "port": getattr(runtime, "port", None),
            "pgid": None,
            "refused_pgid": None,
            "refused_pids": [],
            "process_tree": "available",
            "refused_reason": "",
            "signal": int(sig),
            "caller": str(caller or ""),
            "reason": str(reason or ""),
            "round_token": str(round_token or ""),
            "signalled": signalled,
            "pids": signalled_pids,
            "group_signalled": False,
            "recorded": True,
            "refused": refused,
        }


def _signal_name(sig: int) -> str:
    return "SIGKILL" if int(sig) == signal.SIGKILL else "SIGTERM"


def _install(
    monkeypatch, world: _World,
    ensure_calls: List[Any], kills: _KillRecorder,
    ledger: Optional[Dict[str, Any]] = None,
    live_owners: Optional[List[str]] = None,
) -> None:
    """Install the fakes the reclaim path talks to.

    * ``ensure_services`` hands out an **adopted** runtime on the first
      call and a **spawned** one afterwards — the fresh instance the
      reclaim brings up;
    * ``kill_service`` is recorded, never sent;
    * ``service_freshness.probe_port`` answers from *world*;
    * ``verification_agent._service_self_check`` answers from *world*;
    * ``verification_agent._tcp_reachable`` says "yes": the port has a
      listener on it, which is the whole point.
    """
    import service_manager as sm

    def fake_ensure(project, declarations, round_number=0, **kwargs):
        ensure_calls.append(dict(declarations))
        if len(ensure_calls) == 1:
            return _map(_runtime(origin="adopted", ready=True))
        if world.listening:
            # The wedge is still on the port — a kill that was refused, or
            # one that did not land.  The manager finds the same listener
            # again and adopts it again, exactly as it does in production.
            return _map(_runtime(origin="adopted", ready=True))
        world.healthy = True
        return _map(_runtime(pid=SPAWNED_PID, origin="spawned", ready=True))

    monkeypatch.setattr(sm, "ensure_services", fake_ensure)
    monkeypatch.setattr(sm, "record_runtimes", lambda *a, **k: None)
    monkeypatch.setattr(sm, "kill_service", kills)
    monkeypatch.setattr(
        sm, "read_ledger",
        lambda plan_dir: dict(ledger or {}),
    )

    def fake_live_owners(plan_dir):
        world.owners_calls.append(Path(plan_dir))
        return list(live_owners or [])

    monkeypatch.setattr(sm, "live_service_owners", fake_live_owners)

    from service_freshness import PortProbe

    monkeypatch.setattr(
        "service_freshness.probe_port",
        lambda port: PortProbe(
            port=int(port),
            listening=bool(world.listening),
            pids=[ADOPTED_PID] if world.listening else [],
        ),
    )
    monkeypatch.setattr(
        verification_agent, "_tcp_reachable", lambda port: True,
    )
    monkeypatch.setattr(
        verification_agent, "_service_self_check",
        lambda url, *a, **k: {
            "status_code": 200 if world.healthy else 0,
            "url": url,
        },
    )
    # The waits are shrunk so the test measures the logic, not the clock.
    # ``raising=False``: on a tree that has no reclaim at all, the
    # constant does not exist — and the test has to fail on the
    # **behaviour**, not on a missing attribute.
    monkeypatch.setattr(
        Orchestrator, "_ADOPTED_RECLAIM_GRACE_SECONDS", 0.05,
        raising=False,
    )
    monkeypatch.setattr(
        Orchestrator, "_ADOPTED_RECLAIM_PORT_WAIT_SECONDS", 0.05,
        raising=False,
    )


def _log_entries(plan_dir: Path) -> list:
    """Every entry the round wrote to its verification log."""
    entries = []
    for log_file in sorted((plan_dir / "logs").glob("verification_*.log")):
        for line in log_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:  # pragma: no cover - defensive
                continue
    return entries


# ---------------------------------------------------------------------------
# 1. The adopted listener that does not answer is reclaimed and replaced
# ---------------------------------------------------------------------------


def test_an_adopted_listener_that_does_not_answer_is_reclaimed(
    tmp_path: Path, monkeypatch
):
    """The wedge is taken back, and the service comes up once more.

    The incident's process ignored SIGTERM and died on SIGKILL, so both
    signals are expected — and the answer is ``restored: True`` because
    the second attempt really does answer.
    """
    agent = _make_agent(tmp_path)
    world = _World()
    ensure_calls: List[Any] = []
    kills = _KillRecorder(world)
    _install(monkeypatch, world, ensure_calls, kills)

    result = agent.reensure_preflight_service("api", PORT)

    assert result["restored"] is True, result
    assert result["port"] == PORT
    assert result["pid"] == SPAWNED_PID, result

    # The service was asked to start **twice**: once for the adoption
    # that failed, once for the instance that answers.
    assert len(ensure_calls) == 2, ensure_calls

    # The kill went through the sanctioned path, with the reason on it.
    assert len(kills.calls) == 2, kills.calls
    term, kill = kills.calls
    assert term["sig"] == signal.SIGTERM
    assert kill["sig"] == signal.SIGKILL
    for call in kills.calls:
        assert call["caller"] == (
            "verification_agent.reensure_preflight_service"
        ), call
        assert "api" in call["reason"], call
        assert str(PORT) in call["reason"], call
        # Only the pid is signalled — never the group.
        assert call["pids"] == [ADOPTED_PID], call
        assert call["pgid"] is None, call
        assert Path(call["plan_dir"]) == agent.plan_dir, call

    # The kill decision is on the round's own event stream.
    events = [
        e for e in _log_entries(agent.plan_dir)
        if e.get("event_type") == "service_reensure_reclaimed_adopted"
    ]
    assert len(events) == 2, events
    assert events[0]["data"]["service"] == "api"
    assert events[0]["data"]["port"] == PORT
    assert events[0]["data"]["pid"] == ADOPTED_PID
    assert events[0]["data"]["signal"] == int(signal.SIGTERM)
    assert events[1]["data"]["signal"] == int(signal.SIGKILL)
    # The event says whether the signal actually went out.
    assert events[0]["data"]["outcome"] == "signalled"
    assert events[1]["data"]["outcome"] == "signalled"


def test_a_kill_the_manager_refuses_is_reported_as_a_refusal(
    tmp_path: Path, monkeypatch
):
    """A refused kill is a **different** case from a kill that went out.

    The manager refuses a recycled pid, an unanchored one, and a process
    tree it could not read.  The event says so — a reader must not take
    "the reclaim was attempted" for "the signal went out" — and the
    answer says the listener was **not** reclaimed.
    """
    agent = _make_agent(tmp_path)
    world = _World()
    world.refuses = True
    ensure_calls: List[Any] = []
    kills = _KillRecorder(world)
    _install(monkeypatch, world, ensure_calls, kills)

    result = agent.reensure_preflight_service("api", PORT)

    assert result["restored"] is False, result
    assert "NOT reclaimed" in result["detail"], result
    assert "refused" in result["detail"], result
    # The signal was asked for, and the refusal is on the record.
    assert len(kills.calls) == 2, kills.calls
    events = [
        e for e in _log_entries(agent.plan_dir)
        if e.get("event_type") == "service_reensure_reclaimed_adopted"
    ]
    assert len(events) == 2, events
    assert events[0]["data"]["outcome"] == "refused", events[0]
    assert events[0]["data"]["signalled"] == [], events[0]
    assert events[0]["data"]["refused"], events[0]


def test_a_listener_that_stops_on_sigterm_is_not_signalled_again(
    tmp_path: Path, monkeypatch
):
    """The escalation is for a service that **survives** SIGTERM.

    A service that goes down on the first signal is not signalled a
    second time: the second SIGKILL would be a signal at a pid that is
    already gone.
    """
    agent = _make_agent(tmp_path)
    world = _World()
    world.ignores_sigterm = False
    ensure_calls: List[Any] = []
    kills = _KillRecorder(world)
    _install(monkeypatch, world, ensure_calls, kills)

    result = agent.reensure_preflight_service("api", PORT)

    assert result["restored"] is True, result
    assert len(kills.calls) == 1, kills.calls
    assert kills.calls[0]["sig"] == signal.SIGTERM


# ---------------------------------------------------------------------------
# 2. A listener a live round owns is not signalled
# ---------------------------------------------------------------------------


def test_an_adopted_listener_a_live_round_owns_is_not_killed(
    tmp_path: Path, monkeypatch
):
    """The round that is using the service keeps it.

    The ledger says which round started which pid, and the owner
    registry says which of those rounds is still running.  A live owner
    means the listener is not the reclaim's to take.
    """
    agent = _make_agent(tmp_path)
    world = _World()
    ensure_calls: List[Any] = []
    kills = _KillRecorder(world)
    _install(
        monkeypatch, world, ensure_calls, kills,
        ledger={
            "services": [
                {
                    "name": "api", "port": PORT, "pid": ADOPTED_PID,
                    "owner_token": LIVE_OWNER,
                },
            ],
        },
        live_owners=[LIVE_OWNER],
    )

    result = agent.reensure_preflight_service("api", PORT)

    assert result["restored"] is False, result
    assert kills.calls == [], kills.calls
    # The round **asked** who owns the listener before it decided not to
    # signal it — the ownership question is asked, not assumed.
    assert world.owners_calls == [agent.plan_dir], world.owners_calls
    # The answer is the one the round has always given.
    assert "did not answer 200" in result["detail"], result
    assert len(ensure_calls) == 1, ensure_calls


def test_an_adopted_listener_a_dead_round_owns_is_still_reclaimed(
    tmp_path: Path, monkeypatch
):
    """A ledger entry alone does not hold the reclaim off.

    The owner registry is what says whether the round is **still
    running**: an entry whose owner is gone is a leftover, and a
    leftover is exactly what the reclaim is for.
    """
    agent = _make_agent(tmp_path)
    world = _World()
    ensure_calls: List[Any] = []
    kills = _KillRecorder(world)
    _install(
        monkeypatch, world, ensure_calls, kills,
        ledger={
            "services": [
                {
                    "name": "api", "port": PORT, "pid": ADOPTED_PID,
                    "owner_token": DEAD_OWNER,
                },
            ],
        },
        live_owners=[],
    )

    result = agent.reensure_preflight_service("api", PORT)

    assert result["restored"] is True, result
    assert len(kills.calls) == 2, kills.calls
    assert world.owners_calls == [agent.plan_dir], world.owners_calls


def test_a_ledger_entry_for_another_pid_does_not_claim_the_listener(
    tmp_path: Path, monkeypatch
):
    """The ledger is matched by **pid**, not by service name.

    Another round's instance of the same service on another port says
    nothing about *this* listener — and a live owner of that one must
    not hold the reclaim of this one off forever.
    """
    agent = _make_agent(tmp_path)
    world = _World()
    ensure_calls: List[Any] = []
    kills = _KillRecorder(world)
    _install(
        monkeypatch, world, ensure_calls, kills,
        ledger={
            "services": [
                {
                    "name": "api", "port": 9999, "pid": 4242,
                    "owner_token": LIVE_OWNER,
                },
            ],
        },
        live_owners=[LIVE_OWNER],
    )

    result = agent.reensure_preflight_service("api", PORT)

    assert result["restored"] is True, result
    assert len(kills.calls) == 2, kills.calls
    # No ledger entry names **this** pid, so there is no candidate owner
    # to ask the registry about: the ledger was read, and the registry
    # had nothing to be asked.
    assert world.owners_calls == [], world.owners_calls


# ---------------------------------------------------------------------------
# 3. A runtime the round started itself is never signalled
# ---------------------------------------------------------------------------


def test_a_spawned_runtime_whose_health_fails_is_left_alone(
    tmp_path: Path, monkeypatch
):
    """The behaviour for a spawned runtime is exactly what it was.

    The round's own instance is the round's own business: the reclaim
    exists for a listener the round did **not** start, and a runtime
    this round started is not a leftover anybody may take away.
    """
    agent = _make_agent(tmp_path)
    world = _World()
    ensure_calls: List[Any] = []
    kills = _KillRecorder(world)

    import service_manager as sm

    def fake_ensure(project, declarations, round_number=0, **kwargs):
        ensure_calls.append(dict(declarations))
        return _map(_runtime(pid=SPAWNED_PID, origin="spawned", ready=True))

    monkeypatch.setattr(sm, "ensure_services", fake_ensure)
    monkeypatch.setattr(sm, "record_runtimes", lambda *a, **k: None)
    monkeypatch.setattr(sm, "kill_service", kills)
    from service_freshness import PortProbe

    monkeypatch.setattr(
        "service_freshness.probe_port",
        lambda port: PortProbe(port=int(port), listening=True),
    )
    monkeypatch.setattr(
        verification_agent, "_tcp_reachable", lambda port: True,
    )
    monkeypatch.setattr(
        verification_agent, "_service_self_check",
        lambda url, *a, **k: {"status_code": 0, "url": url},
    )

    result = agent.reensure_preflight_service("api", PORT)

    assert result["restored"] is False, result
    assert kills.calls == [], kills.calls
    assert "did not answer 200" in result["detail"], result
    assert len(ensure_calls) == 1, ensure_calls


# ---------------------------------------------------------------------------
# 4. When the second attempt fails too, both attempts are named
# ---------------------------------------------------------------------------


def test_a_second_attempt_that_fails_names_both_attempts(
    tmp_path: Path, monkeypatch
):
    """The answer says what the first attempt said **and** what the
    second one said.

    A reader has to be able to tell "the reclaim did not help" from
    "the reclaim was never tried" — and the second attempt's own
    failure (here: a runtime that is not ready at all) is a different
    failure from the first one's (a health URL that does not answer).
    """
    agent = _make_agent(tmp_path)
    world = _World()
    ensure_calls: List[Any] = []
    kills = _KillRecorder(world)

    import service_manager as sm

    def fake_ensure(project, declarations, round_number=0, **kwargs):
        ensure_calls.append(dict(declarations))
        if len(ensure_calls) == 1:
            return _map(_runtime(origin="adopted", ready=True))
        # The fresh instance came up, but it is not ready.
        return _map(_runtime(
            pid=SPAWNED_PID, origin="failed", ready=False,
            detail="refusing to kill it",
        ))

    monkeypatch.setattr(sm, "ensure_services", fake_ensure)
    monkeypatch.setattr(sm, "record_runtimes", lambda *a, **k: None)
    monkeypatch.setattr(sm, "kill_service", kills)
    from service_freshness import PortProbe

    monkeypatch.setattr(
        "service_freshness.probe_port",
        lambda port: PortProbe(port=int(port), listening=True),
    )
    monkeypatch.setattr(
        verification_agent, "_tcp_reachable", lambda port: True,
    )
    monkeypatch.setattr(
        verification_agent, "_service_self_check",
        lambda url, *a, **k: {"status_code": 0, "url": url},
    )
    monkeypatch.setattr(
        Orchestrator, "_ADOPTED_RECLAIM_GRACE_SECONDS", 0.05,
        raising=False,
    )
    monkeypatch.setattr(
        Orchestrator, "_ADOPTED_RECLAIM_PORT_WAIT_SECONDS", 0.05,
        raising=False,
    )

    result = agent.reensure_preflight_service("api", PORT)

    assert result["restored"] is False, result
    # The first attempt's own words are in there …
    assert "did not answer 200" in result["detail"], result
    # … and the second attempt's, which are different.
    assert "did not report the service as ready" in result["detail"], result
    assert "the second re-ensure of 'api' did not come back" in (
        result["detail"]
    ), result
    # The reclaim itself is on the record.
    assert "was reclaimed" in result["detail"], result
    assert len(kills.calls) == 2, kills.calls


# ---------------------------------------------------------------------------
# The negative control: without the reclaim, the round stays stuck
# ---------------------------------------------------------------------------


def test_without_the_reclaim_the_round_is_stuck_on_the_wedge(
    tmp_path: Path, monkeypatch
):
    """What the reclaim replaces, stated as a fact about the old code.

    With the reclaim taken away — the runtime's ``origin`` is not
    ``"adopted"`` — the round adopts the wedge, is refused by the
    health gate, and stops there.  This is the loop the incident was
    in, and it is what the reclaim exists to end.
    """
    agent = _make_agent(tmp_path)
    world = _World()
    ensure_calls: List[Any] = []
    kills = _KillRecorder(world)

    import service_manager as sm

    def fake_ensure(project, declarations, round_number=0, **kwargs):
        ensure_calls.append(dict(declarations))
        return _map(_runtime(origin="relocated", ready=True))

    monkeypatch.setattr(sm, "ensure_services", fake_ensure)
    monkeypatch.setattr(sm, "record_runtimes", lambda *a, **k: None)
    monkeypatch.setattr(sm, "kill_service", kills)
    from service_freshness import PortProbe

    monkeypatch.setattr(
        "service_freshness.probe_port",
        lambda port: PortProbe(port=int(port), listening=True),
    )
    monkeypatch.setattr(
        verification_agent, "_tcp_reachable", lambda port: True,
    )
    monkeypatch.setattr(
        verification_agent, "_service_self_check",
        lambda url, *a, **k: {"status_code": 0, "url": url},
    )

    result = agent.reensure_preflight_service("api", PORT)

    assert result["restored"] is False, result
    assert kills.calls == [], kills.calls
    assert len(ensure_calls) == 1, ensure_calls
    assert "did not answer 200" in result["detail"], result
