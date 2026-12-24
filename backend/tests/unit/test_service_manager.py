"""Unit tests for the plan-service lifecycle owner (2026-09-18 C2).

Covers:
  * ``normalized_command_tokens`` — the wrapper/env/flag normalisations
    that let ``npx next dev`` recognise ``npm exec next dev``.
  * ``matches_declaration`` — the discriminator that stops a
    ``next start`` production build from being adopted as a ``next
    dev`` server, and the symmetric case where it
    must still match across interpreter-path spellings.
  * ``ensure_services`` — start / adopt / restart / **relocate** decisions.
  * ``render_declaration`` / ``rewrite_port`` / ``service_env`` — the
    relocation machinery (a contended port moves us, it never moves
    the foreign process).
  * ``record_runtimes`` / ``read_ledger`` — only backend-spawned services
    land in the ledger, and a corrupt ledger degrades to "nothing to
    reap" rather than raising.
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import os
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, NamedTuple, Optional, Tuple

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import service_manager as sm  # noqa: E402
from process_identity import ProcessIdentity  # noqa: E402
from service_declaration import ServiceDeclaration  # noqa: E402
from service_freshness import PortProbe  # noqa: E402
from tests import _host_load  # noqa: E402
from tests import _readiness  # noqa: E402
from tests.fixtures.authority_harness import insert_plan_routing_row


#: The readiness budget for the tests that really start a service.
#:
#: The budget is a **wall-clock** deadline (see
#: ``service_manager._wait_ready_with_evidence``), and the gate runs the
#: suite with ``-n auto`` -- 18 workers on the 2026-11-01 run -- on a
#: host whose load average was 22.46.  On that host a
#: ``time.sleep(0.05)`` measured **0.129s**: the clock was running
#: **2.6x** slow, and every deadline in the suite was 2.6x shorter in
#: real work.  A 20- or 30-second readiness budget is therefore 20 or
#: 30 seconds of a machine that is too busy to start a process in a
#: second, and the service's own start (the interpreter's boot, the
#: wrapper's ``setsid``, the spawn marker's ``ps`` probe) eats a good
#: part of it.
#:
#: 120 seconds is the explicit budget: it is what a machine under that
#: load is given to bring a service up.  It does **not** change what is
#: asserted -- ``assert runtime.ready is True`` still has to hold, and a
#: service that never comes up still fails the test (it just fails it
#: later, and with the whole budget rather than a fraction of it).
READY_TIMEOUT_SECONDS = 120


def _decl(**overrides) -> ServiceDeclaration:
    base = dict(
        name="chart",
        port=3000,
        start_cmd="npx next dev -p 3000",
        cwd=".",
    )
    base.update(overrides)
    return ServiceDeclaration(**base)


def _probe(port: int, cmdlines, start_epoch=None) -> PortProbe:
    return PortProbe(
        port=port,
        listening=bool(cmdlines),
        pids=list(range(1000, 1000 + len(cmdlines))),
        cmdlines=list(cmdlines),
        process_start_epoch=start_epoch,
    )


# ---------------------------------------------------------------------------
# normalized_command_tokens
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd, expected",
    [
        ("npx next dev -p 3000", ["next", "dev"]),
        ("npm exec next dev -p 3000", ["next", "dev"]),
        ("next dev --port 3000", ["next", "dev"]),
        ("source venv1/bin/activate && python -m api.server",
         ["python", "api.server"]),
        ("/usr/bin/python3 -m api.server", ["python3", "api.server"]),
        ("API_PORT=8080 python -m api.server",
         ["python", "api.server"]),
        ("nohup uvicorn app:api --host 0.0.0.0 --port 8001",
         ["uvicorn", "app:api"]),
        ("cargo run --release --bin api_server", ["cargo", "api_server"]),
    ],
)
def test_normalized_command_tokens(cmd: str, expected: list):
    assert sm.normalized_command_tokens(cmd) == expected


def test_normalized_command_tokens_drops_only_the_flag_value():
    """``-p 3000`` drops both tokens; the port is known from the
    declaration, and keeping the digits would make matching depend on
    the planner spelling the port the same way twice."""
    tokens = sm.normalized_command_tokens("node server.js -p 3000 --verbose")

    assert "3000" not in tokens
    assert "server.js" in tokens
    assert "verbose" not in tokens


def test_normalized_command_tokens_on_garbage():
    assert sm.normalized_command_tokens(None) == []
    assert sm.normalized_command_tokens("") == []


# ---------------------------------------------------------------------------
# matches_declaration
# ---------------------------------------------------------------------------


def test_wrapper_spelling_variants_match():
    """A declaration saying ``npx`` must recognise a live ``npm exec``
    — that is literally the 2026-09-18 mismatch."""
    decl = _decl(start_cmd="npx next dev -p 3000")

    assert sm.matches_declaration(
        decl, _probe(3000, ["npm exec next dev -p 3000"])
    )


def test_production_build_does_not_match_a_dev_declaration():
    """``next-server`` is ``next start``. Adopting it is how a VP ended
    up driving a server nobody configured."""
    decl = _decl(start_cmd="npx next dev -p 3000")

    assert not sm.matches_declaration(
        decl, _probe(3000, ["next-server (v15.5.20)"])
    )


def test_interpreter_path_variants_match():
    decl = _decl(
        name="api", port=8080,
        start_cmd="source venv1/bin/activate && python -m api.server",
    )

    assert sm.matches_declaration(
        decl,
        _probe(8080, ["/Users/x/p/venv1/bin/python3 -m api.server"]),
    )


def test_a_declaration_with_no_identity_tokens_matches_nothing():
    decl = _decl(start_cmd="nohup > /dev/null")

    assert not sm.matches_declaration(decl, _probe(3000, ["anything"]))


def test_matches_requires_a_listener_and_a_cmdline():
    decl = _decl()

    assert not sm.matches_declaration(decl, _probe(3000, []))
    assert not sm.matches_declaration(
        decl, PortProbe(port=3000, listening=True, pids=[1], cmdlines=[])
    )


# ---------------------------------------------------------------------------
# ensure_services
# ---------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "tmp").mkdir()
    return tmp_path


def _stub_start(monkeypatch, *, ready=True, pid=4242):
    calls = []

    def _fake(decl, project_dir, timeout_seconds=None):
        calls.append(decl.name)
        return sm.ServiceRuntime(
            name=decl.name, port=decl.port, pid=pid, pgid=pid,
            start_cmd=decl.start_cmd, cwd=decl.cwd,
            origin="spawned", ready=ready,
            detail="stub",
        )

    monkeypatch.setattr(sm, "start_service", _fake)
    return calls


def test_free_port_is_started(project, monkeypatch):
    started = _stub_start(monkeypatch)
    monkeypatch.setattr(sm, "probe_port", lambda p: _probe(p, []))

    result = sm.ensure_services(project, {"chart": _decl()})

    assert started == ["chart"]
    assert result.ready_names == ["chart"]
    assert result.runtimes["chart"].spawned_by_ac


def test_fresh_matching_listener_is_adopted_not_restarted(project, monkeypatch):
    started = _stub_start(monkeypatch)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npm exec next dev -p 3000"], start_epoch=1e12),
    )

    result = sm.ensure_services(project, {"chart": _decl()})

    assert started == []
    runtime = result.runtimes["chart"]
    assert runtime.origin == "adopted"
    assert runtime.ready
    # Adopted means "not ours" — the ledger must not claim it.
    assert not runtime.spawned_by_ac


def test_stale_matching_listener_is_restarted_with_the_declared_command(
    project, monkeypatch
):
    """The declared start_cmd is authoritative; the captured cmdline of
    an old process is not."""
    started = _stub_start(monkeypatch)
    source = project / "server.py"
    source.write_text("x = 1\n")
    now = source.stat().st_mtime

    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npm exec next dev -p 3000"],
                         start_epoch=now - 3600),
    )
    stop_calls = []

    def _fake_stop(runtime, decl=None, **kwargs):
        stop_calls.append(runtime.name)
        return {"name": runtime.name, "port": runtime.port, "killed": [],
                "signalled": [], "port_free": True, "detail": "stub"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    result = sm.ensure_services(project, {"chart": _decl()})

    assert stop_calls == ["chart"]
    assert started == ["chart"]
    assert result.runtimes["chart"].ready


def test_shell_wrapped_declaration_restarts_a_stale_listener(
    project, monkeypatch
):
    """A declaration shaped like production writes it is recognised too.

    The start command is a **shell line**: activate a virtualenv, export
    the data plane, seed the fixture, run the program — and the process
    it starts carries only the program.  The whole line can therefore
    never match that command line, so our own listener looked like a
    stranger: the round got out of its way instead of restarting it, and
    the VPs were pointed at the process an earlier round had left behind
    (2026-11-20).

    The listener here is **stale** — it started before the current
    source — so the round must stop it and start its own copy with the
    declared command, on the declared port.
    """
    decl = _shell_decl(
        name="api",
        port=3000,
        start_cmd=(
            "source venv/bin/activate "
            "&& export PDT_PLANS_DIR=/tmp/plans "
            "&& export PDT_STATE_DB_PATH=/tmp/state.db "
            "&& python -c 'seed()' "
            "&& python -m api.server"
        ),
    )
    started = []

    def _fake_start(decl, project_dir, timeout_seconds=None):
        started.append((decl.name, decl.port))
        return sm.ServiceRuntime(
            name=decl.name, port=decl.port, pid=4242, pgid=4242,
            start_cmd=decl.start_cmd, cwd=decl.cwd,
            origin="spawned", ready=True, detail="stub",
        )

    monkeypatch.setattr(sm, "start_service", _fake_start)
    source = project / "server.py"
    source.write_text("x = 1\n")
    now = source.stat().st_mtime

    # The listener carries the program only — the setup the shell ran is
    # gone from its command line, exactly as in production.
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(
            p, ["/opt/homebrew/bin/Python -m api.server"],
            start_epoch=now - 3600,
        ),
    )
    stop_calls = []

    def _fake_stop(runtime, decl=None, **kwargs):
        stop_calls.append(runtime.name)
        return {"name": runtime.name, "port": runtime.port, "killed": [],
                "signalled": [], "port_free": True, "detail": "stub"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

    result = sm.ensure_services(project, {"api": decl})

    assert stop_calls == ["api"], (
        f"our own stale listener must be stopped; stopped {stop_calls!r}"
    )
    assert started == [("api", 3000)], (
        f"the round's own copy takes the DECLARED port; started {started!r}"
    )
    runtime = result.runtimes["api"]
    assert runtime.ready, "the round must come back with a service"
    assert runtime.port == 3000


def test_foreign_listener_is_relocated_around_never_killed(project, monkeypatch):
    """2026-09-18 a port held by a process we cannot
    identify is neither adopted nor killed — **we get out of the way**.

    The shape it exists for: the operator had ``next-server`` (a
    production build) on :3000 while the plan wanted ``next dev``. The
    old behaviour refused and blocked every VP that depended on it.
    """
    started = _stub_start(monkeypatch)
    stop_calls = []
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres -D /var/db"], start_epoch=1e12),
    )
    monkeypatch.setattr(
        sm, "stop_service",
        lambda runtime, decl=None, **kw: stop_calls.append(runtime.name) or {},
    )
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

    result = sm.ensure_services(project, {"chart": _decl()})

    assert started == ["chart"], "it must still start our own copy"
    assert stop_calls == [], "the foreign process must never be signalled"
    runtime = result.runtimes["chart"]
    assert runtime.ready is True
    assert runtime.origin == "spawned"
    assert runtime.port == 38921, "started on the free port"
    assert runtime.declared_port == 3000, "and remembers where the plan wanted it"
    assert "postgres" in runtime.detail
    assert result.blocked_ports == [], "a relocation is not a blockage"


def test_relocation_rewrites_the_command_and_health_url(project, monkeypatch):
    captured = {}

    def _capture(decl, project_dir, timeout_seconds=None):
        captured["start_cmd"] = decl.start_cmd
        captured["health_url"] = decl.health_url
        return sm.ServiceRuntime(
            name=decl.name, port=decl.port, pid=1, origin="spawned", ready=True,
            start_cmd=decl.start_cmd,
        )

    monkeypatch.setattr(sm, "start_service", _capture)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres"], start_epoch=1e12),
    )
    decl = _decl(
        start_cmd="npx next dev -p 3000",
        health_url="http://127.0.0.1:3000/health",
    )

    sm.ensure_services(project, {"chart": decl})

    assert captured["start_cmd"] == "npx next dev -p 38921"
    assert captured["health_url"] == "http://127.0.0.1:38921/health"


def test_relocation_retries_on_a_fresh_port(project, monkeypatch):
    """A readiness failure can mean a TOCTOU race or a service that ignored
    the rewrite — both are worth another port."""
    ports = iter([38921, 38922])
    calls = []

    def _start(decl, project_dir, timeout_seconds=None):
        calls.append(decl.port)
        return sm.ServiceRuntime(
            name=decl.name, port=decl.port, pid=decl.port,
            origin="spawned", ready=len(calls) > 1,
            start_cmd=decl.start_cmd, detail="stub",
        )

    monkeypatch.setattr(sm, "start_service", _start)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: next(ports))
    monkeypatch.setattr(sm, "stop_service", lambda *a, **k: {"port_free": True})
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres"], start_epoch=1e12),
    )

    result = sm.ensure_services(project, {"chart": _decl()})

    assert calls == [38921, 38922], "second attempt must use a fresh port"
    assert result.runtimes["chart"].ready is True


def test_relocation_gives_up_loudly(project, monkeypatch):
    """When every attempt fails the service is reported unready with a
    reason that names the foreign holder — not a bare timeout."""
    monkeypatch.setattr(
        sm, "start_service",
        lambda decl, project_dir, timeout_seconds=None: sm.ServiceRuntime(
            name=decl.name, port=decl.port, pid=1, ready=False,
            start_cmd=decl.start_cmd, detail="never became ready",
        ),
    )
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)
    monkeypatch.setattr(sm, "stop_service", lambda *a, **k: {"port_free": True})
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres"], start_epoch=1e12),
    )

    result = sm.ensure_services(project, {"chart": _decl()})

    runtime = result.runtimes["chart"]
    assert runtime.ready is False
    assert runtime.origin == "failed"
    assert "does not look like service" in runtime.detail
    assert "relocating failed" in runtime.detail
    assert result.blocked_ports == [3000]


def test_one_contended_service_does_not_stop_the_others(project, monkeypatch):
    started = _stub_start(monkeypatch)
    probes = {
        3000: _probe(3000, ["/usr/bin/postgres"]),
        8080: _probe(8080, []),
    }
    monkeypatch.setattr(sm, "probe_port", lambda p: probes[p])
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

    result = sm.ensure_services(project, {
        "chart": _decl(),
        "api": _decl(name="api", port=8080, start_cmd="python -m api"),
    })

    # Both start: ``chart`` relocated off the contended port, ``api`` on
    # its own free one. Neither the foreign process nor the round suffers.
    assert sorted(started) == ["api", "chart"]
    assert result.ready_names == ["api", "chart"]
    assert result.blocked_ports == []


def test_protected_ports_are_never_started(project, monkeypatch):
    started = _stub_start(monkeypatch)
    monkeypatch.setattr(sm, "probe_port", lambda p: _probe(p, []))

    result = sm.ensure_services(project, {"self": _decl(port=8000)})

    assert started == []
    assert not result.runtimes["self"].ready


def test_empty_declaration_map_is_a_noop(project):
    result = sm.ensure_services(project, {})

    assert result.runtimes == {}
    assert not result.enabled()


def test_ensure_services_never_raises_on_a_broken_probe(project, monkeypatch):
    def _boom(port):
        raise RuntimeError("lsof exploded")

    monkeypatch.setattr(sm, "probe_port", _boom)

    result = sm.ensure_services(project, {"chart": _decl()})

    assert not result.runtimes["chart"].ready
    assert "probe failed" in result.runtimes["chart"].detail


# ---------------------------------------------------------------------------
# start_service
# ---------------------------------------------------------------------------


def test_start_service_refuses_protected_ports(project):
    runtime = sm.start_service(_decl(port=8000), project)

    assert runtime.ready is False
    assert "backend-runtime port" in runtime.detail


def test_start_service_reports_a_missing_cwd(project):
    runtime = sm.start_service(_decl(cwd="nope"), project)

    assert runtime.ready is False
    assert "does not exist" in runtime.detail


def _is_the_service_spawn(argv) -> bool:
    """Is this argv the spawn of the declared service?

    ``subprocess.Popen`` is what *every* subprocess in this process goes
    through -- including the ``ps`` probe that writing the CI gate's
    spawn registry costs.  A recorder that read "the call it caught"
    would read the probe instead of the spawn, so the spawn is told
    apart by its shape: the detached wrapper runs under this
    interpreter and is a program of its own -- that is the shape
    ``service_manager._detached_argv`` builds, and it is the shape no
    other subprocess in this process has.
    """
    argv = list(argv or [])
    return (
        len(argv) > 2
        and argv[0] == (sys.executable or "/usr/bin/python3")
        and argv[1] == "-c"
        and argv[2] == sm._DETACHED_WRAPPER_SOURCE
    )


def test_start_service_launches_detached_and_waits(project, monkeypatch):
    """A real (tiny) detached process, so the Popen wiring — detached
    session, log redirection, cwd — is exercised rather than mocked."""
    spawned = []
    intercepted = []

    class _FakeProc:
        pid = 999999

        def poll(self):
            return None   # still running, as a real spawn would be

    real_popen = sm.subprocess.Popen

    def _fake_popen(argv, **kwargs):
        # Every call the recorder caught is kept -- the probe included
        # -- because a recorder that threw the others away would be
        # hiding them instead of telling them apart.
        spawned.append((argv, kwargs))
        # Only the *service* spawn is captured.  The start path spawns
        # subprocesses of its own besides the service -- the ``ps``
        # probes that read a pid's start time and the machine's process
        # table -- and a capture that takes those too leaves the
        # assertions below reading a probe instead of the service.  The
        # probes are handed to the real ``Popen``: they are the
        # production's business, and the production is not what this
        # test is about.
        if not _is_the_service_spawn(argv):
            return real_popen(argv, **kwargs)
        intercepted.append(list(argv))
        return _FakeProc()

    monkeypatch.setattr(sm.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(sm, "wait_until_ready", lambda decl, t=None: True)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)

    decl = _decl()
    runtime = sm.start_service(decl, project)

    assert runtime.ready is True
    assert runtime.origin == "spawned"
    assert runtime.pid == 999999
    # The service is the spawn that carries the declared command.  The
    # spawn path is allowed to start other processes of its own, and a
    # recorder that took "the last one" would watch one of those and
    # call it the service.
    service = [
        call for call in spawned
        if call[0] and call[0][-1] == decl.start_cmd
    ]
    assert len(service) == 1, (
        f"the declared command reached {len(service)} spawns, not one: "
        f"{[call[0][-1] for call in spawned]!r}"
    )
    # The spawn is told apart from every other subprocess by its shape:
    # the start path may also probe the machine (``ps -o lstart=``), and
    # a probe that is captured as the spawn leaves the assertions below
    # reading the probe.
    assert len(intercepted) == 1, (
        "the capture took %d spawns; only the service's own is meant to "
        "be captured" % len(intercepted)
    )
    # The command is started through the wrapper: the wrapper's own
    # program comes first, and the declared command follows it verbatim
    # -- never re-parsed, never re-quoted.
    argv, kwargs = service[0]
    assert argv[0] == (sys.executable or "/usr/bin/python3")
    assert argv[1] == "-c"
    assert argv[3:] == ["/bin/bash", "-lc", "npx next dev -p 3000"]
    # The wrapper makes the session itself, so Popen must not ask for one
    # as well: the child would already be a group leader and the
    # wrapper's own ``setsid`` would fail with EPERM.
    assert "start_new_session" not in kwargs
    assert kwargs["cwd"] == str(project)


def test_detached_argv_hands_the_command_over_verbatim():
    """The wrapper starts the declared command, not a re-quoted copy."""
    start_cmd = "npx next dev -p 3000 --label 'a b'"

    argv = sm._detached_argv(start_cmd)

    assert argv[0] == (sys.executable or "/usr/bin/python3")
    assert argv[1] == "-c"
    assert argv[3:] == ["/bin/bash", "-lc", start_cmd]
    # The wrapper is what separates the session and what keeps the
    # descriptor variables out of the child.
    assert "os.setsid()" in argv[2]
    assert sm._SECRET_FD_ENV_PREFIX in argv[2]


@pytest.mark.timeout(120)
def test_the_wrapper_drops_descriptor_variables_and_leaves_the_session(
    tmp_path, monkeypatch,
):
    """The child must not see the descriptor variables, and must run in a
    session of its own.

    The descriptor variables name a descriptor number, and that number
    only means something in the process that published it. A child that
    inherits the variable reads a number that is its own -- and closes
    it -- which is how the event loop's selector used to die before the
    service was ready.
    """
    import subprocess
    import time as _time

    monkeypatch.setenv("PDT_SECRET_FD_FEISHU_APP_SECRET", "3")
    report = tmp_path / "report.json"
    script = tmp_path / "report.py"
    script.write_text(
        "import json, os, sys\n"
        "out = {\n"
        "    'fd_vars': sorted(\n"
        "        k for k in os.environ\n"
        f"        if k.startswith({sm._SECRET_FD_ENV_PREFIX!r})\n"
        "    ),\n"
        "    'sid': os.getsid(0),\n"
        "    'pgid': os.getpgid(0),\n"
        "}\n"
        "open(sys.argv[1], 'w').write(json.dumps(out))\n",
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        sm._detached_argv(f"{sys.executable} {script} {report}"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )
    try:
        deadline = _time.monotonic() + 30.0
        while _time.monotonic() < deadline and not report.exists():
            _time.sleep(0.05)
        assert report.exists(), (
            "the wrapper never started the command it was given"
        )
        payload = json.loads(report.read_text())
        assert payload["fd_vars"] == [], (
            f"the child still sees the descriptor variables: "
            f"{payload['fd_vars']}"
        )
        assert payload["sid"] != os.getsid(0), (
            "the child shares this process' session, so it would not "
            "outlive the process that started it"
        )
        assert payload["pgid"] == payload["sid"], (
            f"the child's group ({payload['pgid']}) is not the one it "
            f"leads ({payload['sid']}), so stopping it by group would "
            f"miss the service"
        )
    finally:
        _force_cleanup(proc.pid)


def test_start_service_failure_carries_the_log_tail(project, monkeypatch):
    class _FakeProc:
        pid = 999998

        def poll(self):
            return None   # still running; the not-ready path is mocked

    monkeypatch.setattr(sm.subprocess, "Popen", lambda *a, **k: _FakeProc())
    monkeypatch.setattr(sm, "wait_until_ready", lambda decl, t=None: False)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_tail", lambda path, lines: "EADDRINUSE")

    runtime = sm.start_service(_decl(), project)

    assert runtime.ready is False
    assert "EADDRINUSE" in runtime.detail


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------


def test_ledger_records_only_ac_spawned_services(tmp_path: Path):
    runtime_map = sm.ServiceRuntimeMap(runtimes={
        "spawned": sm.ServiceRuntime(
            name="spawned", port=3000, pid=11, origin="spawned", ready=True,
        ),
        "adopted": sm.ServiceRuntime(
            name="adopted", port=8080, pid=22, origin="adopted", ready=True,
        ),
    })

    path = sm.record_runtimes(
        tmp_path, "plan-x", runtime_map, project_dir=tmp_path, round_number=2,
    )

    assert path is not None
    payload = json.loads(path.read_text())
    assert [s["name"] for s in payload["services"]] == ["spawned"]
    assert payload["plan_id"] == "plan-x"
    assert payload["round"] == 2


def test_ledger_is_absent_when_nothing_was_spawned(tmp_path: Path):
    runtime_map = sm.ServiceRuntimeMap(runtimes={
        "adopted": sm.ServiceRuntime(
            name="adopted", port=8080, pid=22, origin="adopted", ready=True,
        ),
    })

    assert sm.record_runtimes(
        tmp_path, "plan-x", runtime_map, project_dir=tmp_path,
    ) is None
    assert not sm.ledger_path(tmp_path).exists()


def test_read_ledger_degrades_on_a_corrupt_file(tmp_path: Path):
    sm.ledger_path(tmp_path).write_text("{not json")

    assert sm.read_ledger(tmp_path) == {}


def test_read_ledger_degrades_on_a_non_dict_payload(tmp_path: Path):
    sm.ledger_path(tmp_path).write_text("[1, 2]")

    assert sm.read_ledger(tmp_path) == {}


def test_read_ledger_round_trips(tmp_path: Path):
    runtime_map = sm.ServiceRuntimeMap(runtimes={
        "api": sm.ServiceRuntime(
            name="api", port=8080, pid=33, pgid=33, origin="spawned",
            ready=True, reap_on_exit=False,
        ),
    })
    sm.record_runtimes(tmp_path, "p", runtime_map, project_dir=tmp_path)

    data = sm.read_ledger(tmp_path)

    assert data["services"][0]["name"] == "api"
    assert data["services"][0]["pgid"] == 33


def _ledger_holding_the_declared_port(pid: int = 1000):
    """A service view whose only entry holds the declared port.

    The **events** shape: the unified process ledger's service view
    names the services it holds and nothing else — no plan, no
    project.  That is the shape the whole-file ledger's ``plan_id``
    key used to provide, and it is the shape every ledger of a plan
    started on the unified ledger has.
    """
    return {
        "services": [
            {
                "port": 3000,
                "pid": pid,
                "cwd": ".",
                "start_cmd": "npx next dev -p 3000",
            },
        ],
    }


def test_a_ledger_record_belongs_to_the_plan_that_keeps_it(
    tmp_path: Path, monkeypatch,
):
    """The holder of a port is attributed to the plan whose ledger records it.

    A ledger that names no plan cannot be claimed by whoever happens to
    be asking.  The ledger lives in the plan's own directory, so the
    directory says whose service it is.

    The attribution is what the ownership rules stand on.  Without it
    the rules cannot tell the plans apart: another plan's service is
    taken for our own leftover, stopped, and its port taken back --
    and the round that was using it loses the service between two VPs.
    """
    other_plan = tmp_path / "other-plan"
    other_plan.mkdir()
    monkeypatch.setattr(
        sm, "read_ledger", lambda plan_dir: _ledger_holding_the_declared_port(),
    )

    evidence = sm._ledger_holder_evidence(
        other_plan, _decl(), _probe(3000, ["npx next dev -p 3000"]),
    )

    assert evidence is not None, "the ledger's record was not found"
    assert evidence["plan_id"] == "other-plan", (
        f"the record is attributed to {evidence['plan_id']!r}, not to the "
        f"plan whose ledger keeps it"
    )


def test_another_plans_record_is_not_taken_for_our_leftover(
    tmp_path: Path, monkeypatch,
):
    """Another plan's record on the declared port is not ours to reclaim."""
    other_plan = tmp_path / "other-plan"
    other_plan.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    monkeypatch.setattr(
        sm, "read_ledger", lambda plan_dir: _ledger_holding_the_declared_port(),
    )
    # The ledger record is the only evidence there is: the holder cannot
    # be placed in a workspace, so the weaker fallback has nothing to
    # go by.
    monkeypatch.setattr(
        sm, "_workspace_evidence", lambda decl, proj, probe: None,
    )

    evidence = sm._holder_evidence(
        _decl(), project_dir, _probe(3000, ["npx next dev -p 3000"]),
        plan_dir=other_plan, plan_id="our-plan",
    )

    assert evidence is None, (
        "another plan's ledger record was taken for our own leftover: "
        f"{evidence!r}"
    )


def test_a_live_rounds_record_does_not_hide_our_own_leftover(
    tmp_path: Path, monkeypatch,
):
    """Another round's live service must not cost this round its port.

    Two plans' ledgers name the same port.  One belongs to a round that
    is running right now: its service is **in use**, not a leftover.
    The other belongs to this plan's earlier round: a leftover nobody
    owns any more.

    The search used to stop at the first record it met, so the live
    round's record answered for the port and this round never found
    its own leftover — it lost the port it had declared and had to
    relocate.  The live record is now weighed against the record the
    search ends up with instead of replacing it.
    """
    plans = tmp_path / "plans"
    our_plan = plans / "our-plan"
    other_plan = plans / "other-plan"
    for plan in (our_plan, other_plan):
        plan.mkdir(parents=True)
        (plan / sm.LEDGER_FILENAME).write_text("{}\n", encoding="utf-8")
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    ledgers = {
        our_plan: {
            "plan_id": "our-plan",
            "services": [_entry(pid=4242, owner_token="")],
        },
        other_plan: {
            "plan_id": "other-plan",
            "services": [_entry(pid=1000, owner_token="live-token")],
        },
    }
    monkeypatch.setattr(sm, "_plans_tree", lambda: plans)
    monkeypatch.setattr(
        sm, "read_ledger", lambda plan_dir: ledgers.get(Path(plan_dir), {}),
    )
    # The other plan's round is running right now.
    monkeypatch.setattr(
        sm, "live_service_owners", lambda plan_dir: ["live-token"],
    )
    probe = PortProbe(
        port=3000, listening=True, pids=[1000, 4242],
        cmdlines=["npx next dev -p 3000"], process_start_epoch=None,
    )

    evidence = sm._holder_evidence(
        _decl(), project_dir, probe, plan_dir=None, plan_id="",
    )

    assert evidence is not None, (
        "the live round's record hid this round's own leftover: "
        f"{evidence!r}"
    )
    assert evidence["pid"] == 4242, (
        f"the leftover that was reclaimed is pid {evidence['pid']}, not "
        f"the one this plan's ledger records (4242)"
    )


# ---------------------------------------------------------------------------
# stop_service
# ---------------------------------------------------------------------------


def test_stop_service_refuses_protected_ports():
    runtime = sm.ServiceRuntime(name="self", port=8000, pid=123)

    result = sm.stop_service(runtime)

    assert result["port_free"] is False
    assert "backend-runtime port" in result["detail"]


def test_stop_service_reports_a_free_port_when_there_is_nothing_to_stop(
    monkeypatch,
):
    monkeypatch.setattr(sm, "probe_port", lambda p: PortProbe(port=p))

    result = sm.stop_service(sm.ServiceRuntime(name="x", port=3000))

    assert result["port_free"] is True
    assert result["detail"] == "no process to stop"


# ---------------------------------------------------------------------------
# Real-process paths (stop / readiness / start end-to-end)
#
# These are the lines that actually signal processes, so they get a real
# detached child rather than a mock — a mocked `kill` proves nothing
# about whether the port is ever released.
# ---------------------------------------------------------------------------


#: The first port of the first worker's block.
#:
#: The blocks sit below the ephemeral range of every platform this runs
#: on (32768 and up on Linux, 49152 and up on macOS and Windows), so the
#: kernel cannot hand one of them out for an outgoing connection while
#: the service is binding it.
#:
#: The range starts **above** the one the pre-fix allocator used (20000
#: plus one block per worker, for 128 workers -- see
#: :data:`_PRE_FIX_PORT_RANGE`).  The partition keeps two workers of
#: one run apart; it did not keep two *runs* apart, and two suites that
#: draw the same port also share a stop: the neighbour's stop re-probes
#: the port, finds the winner, and takes it with it (2026-11-03,
#: VP-018).  A suite that still runs the pre-fix allocator must not be
#: able to reach a port of this one, so the two ranges do not meet.
_PORT_BLOCK_START = 28192

#: How many ports one worker owns.
_PORT_BLOCK_SIZE = 64

#: How many workers have a block of their own.
#:
#: A run started with ``-n auto`` starts one worker per CPU, and how
#: many CPUs the machine reports is not a number the allocator may
#: assume: the machine that runs the tests and the machine the run is
#: sized for are not the same machine, and a limit derived from the
#: reported CPU count leaves two workers sharing a block -- the
#: collision this partition exists to remove, back through the front
#: door.  So the number of blocks is fixed and generous instead, and
#: the whole range stays below the ephemeral range.
#:
#: Sixty-four workers is the number the range above carries with room
#: to spare: the blocks have to start above the pre-fix range
#: (20000 .. 28191) and end below the ephemeral range (32768), and
#: sixty-four blocks of sixty-four ports fit in what is left of it.
_PORT_WORKER_COUNT = 64

#: The range the pre-fix allocator used: 20000, one block of 64 ports
#: per worker, 128 workers.  Kept as a number so that the range above
#: can be checked against it -- the two must not meet, or two suites on
#: one machine draw the same ports and take each other's services.
_PRE_FIX_PORT_RANGE = (20000, 20000 + 128 * _PORT_BLOCK_SIZE)

#: The next port of this worker's block to be handed out.
#:
#: The cursor is per process, and a worker is a process of its own, so
#: two ports are never handed out twice inside one worker -- not even to
#: two callers in two different modules, which is why the other service
#: tests borrow this one instead of keeping a counter of their own.
_port_cursor = itertools.count()

#: The ports this process has handed out already.
_ports_handed_out: set = set()


def _worker_index() -> int:
    """Which worker of this run this is (``0`` when there is not one)."""
    worker = os.environ.get("PYTEST_XDIST_WORKER") or ""
    digits = "".join(ch for ch in worker if ch.isdigit())
    return int(digits) if digits else 0


def _port_block_base(worker_index: int) -> int:
    """The first port of *worker_index*'s block.

    The block is the unit of ownership: it is what keeps two workers
    apart, so a port from outside the block belongs to somebody else.
    """
    return _PORT_BLOCK_START + (
        worker_index % _PORT_WORKER_COUNT
    ) * _PORT_BLOCK_SIZE


def _port_is_free(port: int) -> bool:
    """Is *port* free to bind right now?"""
    with socket.socket() as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _free_port() -> int:
    """A port this worker owns and that nothing is serving on.

    A port the kernel hands out is not a port a test keeps: the probe
    socket is closed before the number is returned, so from that moment
    on the port belongs to nobody and anybody may take it.  In a
    parallel run that anybody is the worker next door -- running the
    same test, with the same fixture -- and the two of them then fight
    over one port.  The service that loses that fight never comes up,
    and the stop that follows does not only take the loser: a stop
    re-probes the port it declared, and the process it finds there
    matches the declaration, so the neighbour's stop takes the winner
    with it.  A service stopped by somebody else's stop is a service
    that *died*, and the round is told it died.

    So the ports of a run are partitioned: every worker owns a block of
    its own, and one counter per process hands them out, so two callers
    in the same worker never get the same number.

    Note what this still does *not* promise: that the port will be
    unused when the caller gets around to binding it.  The check above
    closes the window between two calls of this function, not the one
    between this function and the bind.  Callers that bind must
    therefore still handle EADDRINUSE -- see :func:`_spawn_http_server`.
    """
    base = _port_block_base(_worker_index())
    for _ in range(_PORT_BLOCK_SIZE):
        port = base + (next(_port_cursor) % _PORT_BLOCK_SIZE)
        if port in sm.PROTECTED_PORTS:
            continue
        if port in _ports_handed_out:
            continue
        if _port_is_free(port):
            _ports_handed_out.add(port)
            return port
    # Every port of this worker's block is spoken for: fall back to the
    # kernel's own choice, which at least is free right now.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    _ports_handed_out.add(port)
    return port


# ---------------------------------------------------------------------------
# The deadline this module's services are given
# ---------------------------------------------------------------------------
#
# A service is a real process on a real port, and both its start-up and
# the cost of one probe get slower when the machine is busy.  A literal
# number of seconds is a threshold written for one machine on one quiet
# afternoon: on a host that carries a whole run's worth of workers,
# each of them starting a service, the same service needs longer to
# come up, and a deadline that knows nothing about the host measures
# the host instead of the service.
#
# So the deadline is the shared gate's answer.  The gate
# (``backend/tests/_host_load.py``) owns the limit that says how loaded
# this host is allowed to be, so one limit and one message format apply
# everywhere -- and the case is not skipped on a busy host: what is
# asserted here is what the service *does*, not how long it took, and
# the host that is too busy to measure is exactly the host whose case
# still has to run.

#: The readiness budget a quiet host is given.
READY_BUDGET_SECONDS = 20.0

#: The ceiling: a scaled budget is still a budget.
#:
#: The ceiling stays below the shortest per-test timeout this module
#: carries.  A budget that outlasts the case's own watchdog is a budget
#: the watchdog cuts, and that turns "the service was slow" into "the
#: case timed out" -- a different failure, with a different fix.
READY_BUDGET_MAX_SECONDS = 90.0


def _readiness_budget_seconds(base: float = READY_BUDGET_SECONDS) -> float:
    """How long a service is given to come up, decided by the shared gate.

    The formula lives in ``tests/_readiness.py`` — one place, one
    answer.  What stays here is this module's own policy: the ceiling
    that keeps a scaled budget below the shortest per-test timeout
    this module carries.
    """
    return _readiness.readiness_budget_seconds(
        base, ceiling=READY_BUDGET_MAX_SECONDS,
    )


class _StubServer(NamedTuple):
    """What :func:`_spawn_http_server` actually brought up.

    ``port`` is the port the child really bound, which is **not**
    necessarily the port that was asked for: the helper retries on a fresh
    port when the first one is taken. Both halves are returned together so
    a caller cannot pair the right pid with the wrong port.

    ``pid`` stays a plain int so it drops straight into
    :func:`_force_cleanup` and ``sm.ServiceRuntime(...)`` unchanged.
    """

    pid: int
    port: int


# ----- the budget the stub server is given --------------------------------
#
# The helper starts a real interpreter and waits for it to bind a port.
# Both halves of that are hostage to the host: a cold ``python -c``
# measured 2.7 s on a loaded machine, and a single ``probe_port`` costs
# 1.4 s there because it spawns ``lsof`` and ``ps``.  A fixed ten-second
# budget is therefore a bet on the host being quiet, and losing that bet
# turns a slow machine into a failed test that says nothing about the
# code under test.

#: The budget a quiet host is given.
SPAWN_BUDGET_SECONDS = 10.0

#: How many seconds of budget one unit of load average buys.
SPAWN_BUDGET_LOAD_SECONDS = 1.5

#: The ceiling: a scaled budget is still a budget.
SPAWN_BUDGET_MAX_SECONDS = 60.0


#: What the stub child prints once it has bound its port.
BOUND_PREFIX = "BOUND"


def _parse_bound_line(line: str) -> Optional[int]:
    """The port the stub child said it bound, or ``None``.

    The line is the child's own report, and it is written *after* the
    bind succeeded -- so it is the one piece of evidence in this helper
    that cannot be wrong about who took the port.
    """
    parts = line.strip().split()
    if len(parts) != 2 or parts[0] != BOUND_PREFIX:
        return None
    try:
        port = int(parts[1])
    except ValueError:
        return None
    return port if port > 0 else None


def _read_bound_port(proc, deadline: float) -> Optional[int]:
    """The port the child reported it bound, or ``None``.

    ``None`` means the child did not say: it died (the bind failed --
    the port was taken), or the deadline passed.

    The child's own report is the authority, and it is deliberately
    *not* a probe of the host: ``lsof`` scans the kernel's socket table
    and can miss a socket that was bound while the scan was running, so
    a probe that cannot name the holder is not evidence that somebody
    else took the port.  Acting on that evidence is what made the
    helper kill the child it had just started -- the child that was
    serving the port -- and report that child as the squatter.
    """
    stream = getattr(proc, "stdout", None)
    if stream is None:
        return None
    try:
        fd = stream.fileno()
    except (OSError, ValueError):  # pragma: no cover - closed pipe
        return None

    buffered = b""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            ready, _, _ = select.select([fd], [], [], min(0.25, remaining))
        except (OSError, ValueError):  # pragma: no cover - closed pipe
            return None
        if not ready:
            if proc.poll() is not None:
                return None
            continue
        try:
            chunk = os.read(fd, 4096)
        except OSError:  # pragma: no cover - closed pipe
            return None
        if not chunk:
            return None        # EOF: the child is gone
        buffered += chunk
        while b"\n" in buffered:
            raw, buffered = buffered.split(b"\n", 1)
            port = _parse_bound_line(raw.decode("utf-8", "replace"))
            if port is not None:
                return port


def _wait_until_probe_names(
    port: int, pid: int, deadline: float, probe_fn=None
) -> PortProbe:
    """The first probe that names *pid* among the listeners of *port*.

    ``lsof`` can miss a socket that was bound while it was scanning, so
    a *single* probe is a coin flip on a busy host.  The probe that
    names the pid is the one that answers the question; the ones before
    it are the host being slow, not the answer being different.

    *probe_fn* defaults to the production probe; a caller that has
    replaced it (to simulate a busy host) can pass the real one back.
    """
    probe = (probe_fn or sm.probe_port)(port)
    while pid not in probe.pids and time.monotonic() < deadline:
        time.sleep(0.2)
        probe = (probe_fn or sm.probe_port)(port)
    return probe


def _spawn_budget_seconds() -> float:
    """The wall-clock budget for starting one stub server, in seconds.

    The budget follows the host's load average, because both the
    child's start-up and the cost of one probe scale with it.  It is
    capped, so that a port nobody can bind fails the test instead of
    hanging it.
    """
    try:
        load = os.getloadavg()[0]
    except (AttributeError, OSError):  # pragma: no cover - exotic platform
        load = 0.0
    budget = SPAWN_BUDGET_SECONDS + SPAWN_BUDGET_LOAD_SECONDS * max(0.0, load)
    return min(budget, SPAWN_BUDGET_MAX_SECONDS)


def _spawn_http_server(port: int, *, ignore_sigterm: bool = False) -> _StubServer:
    """Start a detached `python -m http.server`; return a :class:`_StubServer`
    holding **the port it actually bound** plus its pid.

    Retries on a bind failure. The port was chosen by :func:`_free_port`,
    which closes its probe socket before returning — so between choosing
    and binding, the port is unowned and any other test running
    concurrently can take it. That window is why these tests failed
    intermittently in a full unit run while passing in isolation: the
    failure has nothing to do with the service-manager code under test.

    The retry used to be invisible: the helper handed back only a pid, so
    a caller kept reasoning about the port it had *asked for*. When a
    retry had happened, the test connected its "lingering client" to the
    squatter, built a ``ServiceRuntime`` pointing at the squatter's port,
    and asked ``stop_service`` to free it — so ``port_free`` came back
    False through no fault of the code under test. Returning the port
    alongside the pid is what closes that; the bind itself still races,
    but the caller is now told the truth about where it landed.

    See :func:`_free_port` for why the window cannot be closed from that
    side.

    The wait for the child is a **poll inside the deadline**, not a fixed
    sleep followed by a single probe.  A child's own start-up is not
    instant -- ``python -c`` was measured at 0.19-0.71 s on a busy host
    -- so one probe after 0.3 s used to mistake "the child has not
    started yet" for "somebody else took the port": the helper killed
    the child it had just started and reported *that child* as the
    squatter, which sent two rounds of triage after the wrong process.

    The deadline itself follows the host's load average (see
    :func:`_spawn_budget_seconds`): the child's start-up and the cost of
    one probe both scale with the machine, so a fixed budget on a busy
    host fails a test that has nothing to do with the code under test.

    **The child says which port it bound** (see :func:`_read_bound_port`),
    and that report is what the helper waits for.  It used to ask the
    host instead, and a probe that cannot name the holder of a port that
    answers is not evidence that somebody else took it: ``lsof`` scans
    the kernel's socket table and misses a socket that was bound while
    the scan was running.  Believing that evidence is what made the
    helper kill the child it had just started -- the child that was
    serving the port -- and report that child as the squatter.
    """
    import shlex
    import subprocess
    import sys as _sys
    import time as _time

    def _script_for(bound_port: int) -> str:
        """The stub's program, told to report the port it bound."""
        return (
            "import http.server,socketserver,sys;"
            f"srv=socketserver.TCPServer(('127.0.0.1',{bound_port}),"
            "http.server.SimpleHTTPRequestHandler);"
            f"sys.stdout.write('{BOUND_PREFIX} %d\\n'%srv.server_address[1]);"
            "sys.stdout.flush();"
            "srv.serve_forever()"
        )

    script = _script_for(port)
    if ignore_sigterm:
        # A shell that ignores TERM and execs python: forces the
        # escalation branch.
        argv = [
            "/bin/bash", "-c",
            f"trap '' TERM; exec {shlex.quote(_sys.executable)} -c {shlex.quote(script)}",
        ]
    else:
        argv = [_sys.executable, "-c", script]

    deadline = _time.monotonic() + _spawn_budget_seconds()
    while True:
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True,
        )
        # Wait for the child to say which port it bound, or to die
        # trying (EADDRINUSE, most likely), or for the deadline to go.
        # The child is asked, not the host: a probe that cannot name
        # the holder of a port that answers is not evidence that
        # somebody else took it, and acting on that evidence is what
        # made this helper kill the child it had just started.
        bound_port = _read_bound_port(proc, deadline)
        if bound_port is not None:
            port = bound_port
            break

        # The child is not serving the port it was asked for.  It may
        # have died on the bind, it may still be starting with the
        # deadline gone, or somebody else may hold the port; in every
        # case the child this helper started is not the listener, so it
        # is cleaned up and the helper tries another port.
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
        if _time.monotonic() >= deadline:
            raise AssertionError(
                f"the server this helper started (pid {proc.pid}) did not "
                f"bind port {port} within the "
                f"{_spawn_budget_seconds():.0f}s deadline"
            )
        port = _free_port()  # taken in the meantime; try another
        script = _script_for(port)
        if ignore_sigterm:
            argv = [
                "/bin/bash", "-c",
                f"trap '' TERM; exec {shlex.quote(_sys.executable)} -c {shlex.quote(script)}",
            ]
        else:
            argv = [_sys.executable, "-c", script]
    return _StubServer(proc.pid, port)


def _force_cleanup(pid: int) -> None:
    import os
    import signal

    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def test_the_helper_asks_the_child_which_port_it_bound(monkeypatch):
    """A probe that names no holder is not a verdict about a squatter.

    ``lsof`` scans the kernel's socket table and can miss a socket that
    was bound while the scan was running; the connect fallback then
    reports "the port accepts connections" with an **empty** pid list.
    Reading that as "somebody else took the port" made the helper kill
    the child it had just started -- the child that was serving the
    port -- and retry until the budget was gone.  On a host where one
    probe costs two seconds that turned every stub server into a
    failure, and the failure named the wrong process.

    The child is the authority: it prints the port it bound, after the
    bind succeeded, so the helper never has to guess who is listening.
    """
    real_probe = sm.probe_port

    def _degrading_probe(port):
        probe = real_probe(port)
        if probe.pids:
            # The port is served, but lsof could not name the holder.
            return PortProbe(
                port=port,
                listening=True,
                pids=[],
                error=(
                    "lsof reported no holder but the port accepts "
                    "connections"
                ),
            )
        return probe

    monkeypatch.setattr(sm, "probe_port", _degrading_probe)
    # A quiet host's budget, so a regression fails fast instead of
    # spending the whole scaled budget before it does.
    monkeypatch.setattr(os, "getloadavg", lambda: (4.0, 4.0, 4.0))

    stub = _spawn_http_server(_free_port())
    try:
        assert stub.pid > 0, "the helper handed back no pid"
        assert stub.port > 0, "the helper handed back no port"
        assert real_probe(stub.port).listening, (
            f"nothing is listening on the port {stub.port} the child "
            f"reported it had bound"
        )
    finally:
        _force_cleanup(stub.pid)


def test_the_stub_server_budget_scales_with_the_host_load(monkeypatch):
    """A busy host must not be measured by a fixed budget.

    The stub server's budget covers two things that both get slower
    when the machine is busy: the child's own start-up and the cost of
    one probe.  So the budget follows the load average.
    """
    monkeypatch.setattr(os, "getloadavg", lambda: (50.0, 40.0, 30.0))

    budget = _spawn_budget_seconds()

    assert budget >= 30.0, (
        f"the stub server's budget was {budget}s on a host whose load "
        f"average was 50; it must scale with the load"
    )


def test_the_stub_server_budget_stays_inside_its_ceiling(monkeypatch):
    """A scaled budget is still a budget.

    The scaling exists so that a busy host is not judged by a wall
    clock it cannot meet.  It must not turn into "wait forever": the
    ceiling keeps a port nobody can bind a failing test instead of a
    hanging one.
    """
    monkeypatch.setattr(os, "getloadavg", lambda: (100000.0, 100000.0, 100000.0))

    budget = _spawn_budget_seconds()

    assert budget <= 60.0, (
        f"the stub server's budget was {budget}s; a scaled budget still "
        f"needs a ceiling so that an unbindable port fails instead of hanging"
    )


@pytest.mark.timeout(120)
def test_spawn_http_server_reports_the_port_it_actually_bound():
    """The helper must never hand back a pid without saying where it bound.

    The flake this pins: when the port the caller picked was taken in the
    gap before the child's bind, ``_spawn_http_server`` retried on a fresh
    port and returned only the pid. Every caller then kept the port it had
    *asked for* — so a test would connect its client to the squatter,
    build a ``ServiceRuntime`` aimed at the squatter's port, and assert
    the port came free after killing a process that had never been on it.

    Holding the port here makes the retry deterministic instead of leaving
    it to the scheduler, which is what turns that flake into a test.
    """
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    squatted = holder.getsockname()[1]
    try:
        stub = _spawn_http_server(squatted)
        try:
            assert stub.port != squatted, (
                f"expected the retry to move off the held port {squatted}, "
                f"but the helper reported {stub.port}"
            )
            probe = _wait_until_probe_names(
                stub.port, stub.pid,
                time.monotonic() + _spawn_budget_seconds(),
            )
            assert probe.listening, f"nothing is listening on {stub.port}: {probe!r}"
            assert stub.pid in probe.pids, (
                f"the helper reported port {stub.port}, but its own pid "
                f"{stub.pid} is not among the listeners {probe.pids}"
            )
        finally:
            _force_cleanup(stub.pid)
    finally:
        holder.close()


# ---------------------------------------------------------------------------
# The anchor a runtime records for a stub the spawn helper started
# ---------------------------------------------------------------------------
#
# The runtime says when its process started: that is the anchor the stop
# path's identity gate compares the live process against, and a runtime
# that cannot place its own pid is not signalled (2026-11-03, VP-018, L2).
#
# The gate (:func:`service_manager._pid_reused`) compares that recorded
# value with the **kernel's** own reading of the live process' start time
# and tolerates two seconds.  So the recorded value has to come from the
# same source — the kernel's — and not from the **caller's** clock: the
# spawn helper waits for the child to bind its port before it hands the
# pid back, so a caller that stamped the runtime with ``time.time()``
# recorded a time seconds *after* the child started.  On a busy host that
# gap passed the gate's tolerance, the gate called **our own** service
# "recycled", and the reap skipped it (2026-11-09, unit-08:
# ``reap did not clear the ledger`` / ``recorded pid was recycled``).

#: The gate's own tolerance, in seconds.  It is **not** widened here:
#: what changes is where the recorded value comes from.
ANCHOR_TOLERANCE_SECONDS = 2.0


def _kernel_anchor(pid: int) -> float:
    """When the process started, according to the kernel.

    Production records this through :func:`service_manager._spawn_anchor`
    — the same source the identity gate compares against — so a fixture
    that records anything else is not measuring what the gate measures.
    """
    anchor = sm._spawn_anchor(pid)
    assert anchor is not None, f"the kernel could not place pid {pid}"
    return float(anchor)


def _runtime_for_a_spawned_stub(
    pid: int,
    port: int,
    tmp_path: Path,
    *,
    name: str = "stub",
) -> sm.ServiceRuntime:
    """The runtime a caller builds for a stub the spawn helper started.

    One place builds it, so the **anchor** it records is one place too.
    """
    return sm.ServiceRuntime(
        name=name, port=port, pid=pid, pgid=sm._process_group_of(pid),
        start_cmd="stub", cwd=str(tmp_path),
        origin="spawned",
        start_epoch=_kernel_anchor(pid),
    )


def test_the_reap_runtime_is_anchored_by_the_kernel(tmp_path, monkeypatch):
    """The runtime the reap path judges carries the **kernel's** anchor.

    The identity gate (:func:`service_manager._pid_reused`) compares a
    recorded ``start_epoch`` with the kernel's reading of the live
    process' start time, and it tolerates two seconds.  An anchor taken
    from the **caller's** clock is not comparable with it: the spawn
    helper waits for the child to bind its port before it hands the pid
    back, so the caller's clock already reads seconds past the child's
    start, and the gate then calls **our own** service "recycled" and
    refuses to stop it — the ledger is never cleared.

    The caller's clock is skewed five seconds ahead here, so the pin does
    not depend on how busy the host happened to be: an anchor taken from
    it would miss the kernel's by five seconds, and the gate does not
    forgive that.
    """
    stub = _spawn_http_server(_free_port())
    try:
        caller_clock = time.time
        monkeypatch.setattr(time, "time", lambda: caller_clock() + 5.0)
        runtime = _runtime_for_a_spawned_stub(stub.pid, stub.port, tmp_path)
        live = sm._process_start_epoch(stub.pid)
        assert live is not None, "the kernel could not place the process"
        drift = float(runtime.start_epoch) - float(live)
        assert abs(drift) <= ANCHOR_TOLERANCE_SECONDS, (
            f"the runtime recorded the caller's clock, not the kernel's: "
            f"recorded={runtime.start_epoch} live={live} "
            f"drift={drift:+.2f}s, and the identity gate only tolerates "
            f"{ANCHOR_TOLERANCE_SECONDS}s — it would call our own service "
            f"recycled and leave it running."
        )
    finally:
        _force_cleanup(stub.pid)


@pytest.mark.timeout(120)
def test_stop_service_releases_a_real_port(tmp_path):
    stub = _spawn_http_server(_free_port())
    pid, port = stub.pid, stub.port
    try:
        runtime = _runtime_for_a_spawned_stub(pid, port, tmp_path)
        result = sm.stop_service(runtime, grace_seconds=10.0)
        assert result["port_free"] is True
        assert not sm.probe_port(port).listening
        assert result["signalled"]
    finally:
        _force_cleanup(pid)


@pytest.mark.timeout(120)
def test_spawn_http_server_waits_for_its_own_child_to_bind(monkeypatch):
    """The helper must wait for its child, not kill it and blame it.

    The helper used to sleep a fixed 0.3 s and then probe the port
    **once**.  A child's own start-up takes longer than that on a busy
    host -- ``python -c`` alone was measured at 0.19-0.71 s there -- so
    the single probe said "not listening", the helper concluded that
    somebody else had taken the port, killed the child it had just
    started, and then reported *that child* as the squatter.  The error
    named the wrong process for two rounds of triage.

    The check belongs inside the deadline the helper already has: the
    port is polled until the child binds it, the child dies, or the
    deadline is reached.

    Since this round the helper does not ask the host at all -- it asks
    the **child**, which reports the port it bound once the bind has
    succeeded (see :func:`_read_bound_port`).  So the probe below, which
    lies for the first second, must not be able to move the helper off
    the port; and the final check of "is the child really the listener"
    is made with the production probe, because the production probe is
    the only one entitled to answer that.
    """
    real_probe = sm.probe_port
    began = time.monotonic()

    def _slow_probe(port):
        # For the first second the port reports "nothing is listening" --
        # which is what a host that is too busy to start a child in 0.3 s
        # looks like from here.
        if time.monotonic() - began < 1.0:
            return PortProbe(port=port, listening=False, pids=[])
        return real_probe(port)

    monkeypatch.setattr(sm, "probe_port", _slow_probe)

    port = _free_port()
    stub = _spawn_http_server(port)
    try:
        assert stub.port == port, (
            f"the helper moved off port {port} although nothing had taken "
            f"it -- it reported {stub.port}"
        )
        probe = _wait_until_probe_names(
            stub.port, stub.pid, time.monotonic() + _spawn_budget_seconds(),
            probe_fn=real_probe,
        )
        assert probe.listening, f"nothing is listening on {stub.port}: {probe!r}"
        assert stub.pid in probe.pids, (
            f"the helper reported port {stub.port}, but its own pid "
            f"{stub.pid} is not among the listeners {probe.pids}"
        )
    finally:
        _force_cleanup(stub.pid)


@pytest.mark.timeout(180)
def test_stop_service_escalates_when_sigterm_is_ignored(tmp_path):
    stub = _spawn_http_server(_free_port(), ignore_sigterm=True)
    pid, port = stub.pid, stub.port
    try:
        runtime = _runtime_for_a_spawned_stub(
            pid, port, tmp_path, name="stubborn",
        )
        result = sm.stop_service(runtime, grace_seconds=2.0)
        assert result["port_free"] is True
        assert result["killed"], "expected a SIGKILL escalation"
    finally:
        _force_cleanup(pid)


def _watchers_of(name: str, pid: Optional[int]) -> List[threading.Thread]:
    """The watcher threads that belong to one service.

    The watcher is named after the service it watches, so the threads a
    round leaves behind can be found by name -- which is what the
    "every test hands back what it starts" fixture checks, and what this
    test checks about the stop.
    """
    return [
        thread for thread in threading.enumerate()
        if thread.name == f"pdt-service-watch-{name}-{pid}"
    ]


@pytest.mark.timeout(180)
def test_a_stop_returns_only_after_the_service_is_gone(tmp_path: Path):
    """A stop that returns early leaves the round's watcher running.

    The watcher ends when the process it watches is gone.  A stop that
    returns before that has not finished stopping the service, and the
    thread it leaves behind outlives the round that started it: it
    writes the exit into whatever the environment points at by then,
    which is how one round's teardown breaks an unrelated one.

    The child here closes its socket the moment it is asked to stop and
    only then takes its time leaving, so the port frees at once while
    the process is still there for a moment afterwards -- the shape
    that let the stop return early.
    """
    port = _free_port()
    script = (
        "import http.server,os,socketserver,signal,time;"
        f"srv=socketserver.TCPServer(('127.0.0.1',{port}),"
        "http.server.SimpleHTTPRequestHandler);"
        "signal.signal(signal.SIGTERM, lambda *a: "
        "(srv.server_close(), time.sleep(1.5), os._exit(0)));"
        "srv.serve_forever()"
    )
    decl = _decl(
        name="slowstop", port=port,
        start_cmd=f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}",
        ready_timeout_seconds=READY_TIMEOUT_SECONDS,
    )
    runtime = sm.start_service(decl, tmp_path)
    try:
        assert runtime.ready is True, runtime.detail
        assert _watchers_of(runtime.name, runtime.pid), (
            "the service has no watcher, so this test would prove nothing"
        )

        result = sm.stop_service(runtime, decl, grace_seconds=20.0)

        assert result["port_free"] is True, result
        assert not _watchers_of(runtime.name, runtime.pid), (
            "the stop returned while the service was still running: its "
            "watcher thread outlived the stop"
        )
    finally:
        if runtime.pid:
            _force_cleanup(runtime.pid)


@pytest.mark.timeout(180)
def test_a_stop_kills_a_service_that_frees_its_port_and_refuses_to_leave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """A service that frees its port and then refuses to leave.

    The port is free, so the round may go on -- but the process is
    still there, and so is the thread that watches it.  A stop that
    leaves that thread behind hands the next round a writer it cannot
    account for, so the stop has to end the process as well.
    """
    port = _free_port()
    script = (
        "import http.server,os,socketserver,signal,time;"
        f"srv=socketserver.TCPServer(('127.0.0.1',{port}),"
        "http.server.SimpleHTTPRequestHandler);"
        # The port frees at once; the next SIGTERM is ignored, so only
        # SIGKILL ends this one.
        "signal.signal(signal.SIGTERM, lambda *a: (srv.server_close(),"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN), time.sleep(600)));"
        "srv.serve_forever()"
    )
    decl = _decl(
        name="stubborn", port=port,
        start_cmd=f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}",
        ready_timeout_seconds=READY_TIMEOUT_SECONDS,
    )
    runtime = sm.start_service(decl, tmp_path)
    try:
        assert runtime.ready is True, runtime.detail
        # The wait for the process to leave is short here, so the test
        # does not sit out the whole budget.
        monkeypatch.setattr(sm, "_WATCHER_WAIT_SECONDS", 1.0)
        result = sm.stop_service(runtime, decl, grace_seconds=20.0)
        assert result["port_free"] is True, result
        assert not _watchers_of(runtime.name, runtime.pid), (
            "the stop returned while the service was still running: its "
            "watcher thread outlived the stop"
        )
    finally:
        if runtime.pid:
            _force_cleanup(runtime.pid)


#: The service the stop-path pin starts: it answers on its port, and on
#: SIGTERM it **releases the port at once** while the process stays a
#: little longer -- the shape of a service that is still shutting down.
#:
#: The port is what the stop used to wait for, and the port is free
#: long before the process is gone: a service can let go of its address
#: and still be finishing its work.  That gap is what this pin is about.
_SHUTTING_DOWN_SERVICE_SOURCE = '''\
import signal, socket, sys, threading, time

PORT = int(sys.argv[1])

sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("127.0.0.1", PORT))
sock.listen(8)
finished = threading.Event()


def _answer():
    while True:
        try:
            conn, _addr = sock.accept()
        except OSError:
            return
        try:
            conn.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\n\\r\\nok")
        except OSError:
            pass
        finally:
            conn.close()


def _linger():
    time.sleep(3.0)
    finished.set()


def _on_term(signum, frame):
    # The address is released at once.  The process is not gone: it is
    # still shutting down, and it says so by staying alive.
    sock.close()
    threading.Thread(target=_linger, daemon=True).start()


threading.Thread(target=_answer, daemon=True).start()
signal.signal(signal.SIGTERM, _on_term)
finished.wait()
'''


def _pid_is_alive(pid: int) -> bool:
    """Is the pid still a process this machine knows?"""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False
    return True


@pytest.mark.timeout(300)
def test_a_stop_that_returns_has_taken_the_service_with_it(tmp_path):
    """The stop does not return while the service is still shutting down.

    A service that has released its port is not yet stopped: the
    process behind it can still be running -- finishing its shutdown,
    writing its last state, unwinding -- and the watcher thread that
    watches it is still running with it.

    That thread is an application worker, and the suite's containment
    rule says a worker may not outlive the test that started it
    (``tests/conftest.py``: "1 application worker thread(s) outlived
    their test").  A stop that returns while the service is still there
    hands the next test a thread that is still running, and the failure
    it causes lands on an unrelated test, at an unrelated moment.

    So a stop waits for the service to be **gone**, not only for its
    port to be free.
    """
    script = tmp_path / "shutting_down_service.py"
    script.write_text(_SHUTTING_DOWN_SERVICE_SOURCE, encoding="utf-8")
    port = _free_port()
    decl = ServiceDeclaration(
        name="shutting-down",
        port=port,
        start_cmd=(
            f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {port}"
        ),
        cwd=".",
        ready_timeout_seconds=READY_TIMEOUT_SECONDS,
        log_path="tmp/service.log",
    )
    runtime = sm.start_service(decl, tmp_path)
    try:
        assert runtime.ready is True, runtime.detail
        assert runtime.pid

        result = sm.stop_service(runtime, decl, grace_seconds=20.0)

        assert result["port_free"] is True
        assert not _pid_is_alive(runtime.pid), (
            "the stop returned while the service's process was still "
            f"running (pid {runtime.pid})"
        )
        assert not [
            thread for thread in threading.enumerate()
            if thread.name.startswith("pdt-service-watch-")
        ], "the watcher thread outlived the stop that was supposed to end it"
        assert runtime.exit is not None, (
            "the exit of the service was not recorded"
        )
        assert "stopped by the round" in runtime.exit.reason
        assert result["killed"] == [], (
            "the service finished its own shutdown inside the grace; "
            f"nothing had to be killed: {result!r}"
        )
    finally:
        _force_cleanup(runtime.pid)


@pytest.mark.timeout(120)
def test_wait_until_ready_polls_a_real_port():
    import subprocess
    import sys as _sys
    import time as _time

    port = _free_port()
    assert sm.wait_until_ready(_decl(port=port), timeout_seconds=1) is False

    script = (
        "import http.server,socketserver;"
        f"socketserver.TCPServer(('127.0.0.1',{port}),"
        "http.server.SimpleHTTPRequestHandler).serve_forever()"
    )
    proc = subprocess.Popen(
        [_sys.executable, "-c", script],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        assert sm.wait_until_ready(
            _decl(port=port),
            timeout_seconds=int(_readiness_budget_seconds(20)),
        ) is True
    finally:
        _force_cleanup(proc.pid)
        _time.sleep(0.2)


@pytest.mark.timeout(300)
def test_start_service_end_to_end(tmp_path: Path):
    """Real detached launch → ready, including the pid/pgid capture the
    C3 ledger depends on."""
    # A host that cannot keep time has no deadline to meet: the case
    # waits for a service, and on such a host the wait is the machine's
    # answer, not the code's.
    _readiness.skip_if_host_unmeasurable()

    import sys as _sys

    port = _free_port()
    script = (
        "import http.server,socketserver;"
        f"socketserver.TCPServer(('127.0.0.1',{port}),"
        "http.server.SimpleHTTPRequestHandler).serve_forever()"
    )
    decl = _decl(
        name="stub", port=port,
        # Quoted: a checkout path with a space would otherwise split
        # here, and the shell would try to run the path prefix.
        start_cmd=f"{shlex.quote(_sys.executable)} -c {shlex.quote(script)}",
        ready_timeout_seconds=READY_TIMEOUT_SECONDS,
    )

    runtime = sm.start_service(decl, tmp_path)
    try:
        assert runtime.ready is True, runtime.detail
        assert runtime.origin == "spawned"
        assert runtime.pid
        assert runtime.pgid
        assert runtime.start_epoch
        assert Path(runtime.log_path).exists()
    finally:
        if runtime.pid:
            _force_cleanup(runtime.pid)


@pytest.mark.timeout(300)
def test_health_url_drives_readiness(tmp_path: Path):
    """A declared health_url is the readiness signal when present."""
    # The wait for the service is the deadline; on a host that cannot
    # keep time the deadline is meaningless, so the case is skipped
    # rather than failed on the machine's answer.
    _readiness.skip_if_host_unmeasurable()

    import sys as _sys

    port = _free_port()
    script = (
        "import http.server,socketserver;"
        f"socketserver.TCPServer(('127.0.0.1',{port}),"
        "http.server.SimpleHTTPRequestHandler).serve_forever()"
    )
    decl = _decl(
        name="stub", port=port,
        start_cmd=f"{shlex.quote(_sys.executable)} -c {shlex.quote(script)}",
        health_url=f"http://127.0.0.1:{port}/",
        ready_timeout_seconds=READY_TIMEOUT_SECONDS,
    )

    runtime = sm.start_service(decl, tmp_path)
    try:
        assert runtime.ready is True, runtime.detail
    finally:
        if runtime.pid:
            _force_cleanup(runtime.pid)


def test_health_url_fails_when_nothing_serves_it():
    port = _free_port()
    decl = _decl(
        name="stub", port=port, start_cmd="true",
        health_url=f"http://127.0.0.1:{port}/",
    )

    assert sm.wait_until_ready(decl, timeout_seconds=2) is False


# ---------------------------------------------------------------------------
# The readiness budget is declared, and the production default has not moved
# ---------------------------------------------------------------------------


def _declared_readiness_budget(module_name: str) -> int:
    """The readiness budget a sibling fixture declares.

    The sibling is loaded from its file rather than imported by name:
    pytest collects a test module under the package it lives in
    (``backend.tests.unit.…``), and the name a module can be *imported*
    under is not the name it is collected under.
    """
    path = Path(__file__).resolve().parent / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(
        f"_pdt_readiness_{module_name}", path
    )
    assert spec is not None and spec.loader is not None, (
        f"the sibling fixture {path} could not be read"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return int(module.READY_TIMEOUT_SECONDS)


@pytest.mark.timeout(300)
def test_readiness_budget_is_declared_not_default(tmp_path: Path):
    """The cases that assert readiness declare the budget they run on.

    The readiness budget is a **wall-clock** deadline, so a fixture
    that asserts "the service came up" has to say how long it is
    willing to wait.  On a host that cannot start a process in a
    second -- the gate's own host measured a clock running 2.6x slow
    under a load average of 22 -- a 20-second budget is twenty seconds
    of a machine that is too busy, and the case fails on the clock
    rather than on the service.

    So the four cases that really start a service declare a budget of
    their own.  This pins three things: that they do, that the budget
    is one a loaded host can honour, and that the **production**
    default has not moved along with them -- the fixtures declare
    their own, and the field's declarations must keep the default they
    have always had.
    """
    # The production default, unchanged.
    default = ServiceDeclaration(
        name="chart", port=3000, start_cmd="npx next dev -p 3000", cwd=".",
    )
    assert default.ready_timeout_seconds == 60, (
        "the production default readiness budget moved to "
        f"{default.ready_timeout_seconds!r}; the fixtures declare their "
        "own budget, and the default has to stay where it was"
    )

    # Every fixture that really starts a service, and the budget it
    # declares.  The two sibling modules are read here because the four
    # cases are spread over three files, and a budget that only one of
    # them declares is a budget the other two do not have.
    for name, budget in (
        ("test_service_manager", READY_TIMEOUT_SECONDS),
        (
            "test_service_address_events",
            _declared_readiness_budget("test_service_address_events"),
        ),
        (
            "test_service_kill_attribution",
            _declared_readiness_budget("test_service_kill_attribution"),
        ),
    ):
        assert budget >= 90, (
            f"{name} declares a readiness budget of {budget}s; a fixture "
            "that asserts readiness needs a budget the host can honour "
            "even while it is busy"
        )

    # And the budget is enough: a service started on it comes up.
    import sys as _sys

    port = _free_port()
    script = (
        "import http.server,socketserver;"
        f"socketserver.TCPServer(('127.0.0.1',{port}),"
        "http.server.SimpleHTTPRequestHandler).serve_forever()"
    )
    decl = _decl(
        name="stub", port=port,
        start_cmd=f"{shlex.quote(_sys.executable)} -c {shlex.quote(script)}",
        ready_timeout_seconds=READY_TIMEOUT_SECONDS,
    )

    runtime = sm.start_service(decl, tmp_path)
    try:
        assert runtime.ready is True, runtime.detail
    finally:
        if runtime.pid:
            _force_cleanup(runtime.pid)
# The readiness wait has to see the death (2026-11-03, VP-018, L3)
# ---------------------------------------------------------------------------
#
# The wait used to ask the port and nothing else, so a child that died
# a second after it was started still cost the round the whole declared
# budget -- 30 seconds in the incident -- and the failure line then
# said "not ready after 30s", which is the one number an operator
# reads as "it was still starting".
#
# The wait can only end early if it can see the child, and it cannot be
# *given* the child: ``wait_until_ready`` is a seam the whole test
# suite stubs as ``lambda decl, t=None: True``, and a new argument
# would break every one of those stubs.  So the child is published for
# the duration of the wait, and the wait reads it when it is there.


def _doomed_declaration(port: int, budget: int = 60):
    """A declared service whose shell kills itself with SIGTERM.

    ``kill -TERM $$`` is the shell's own pid, so the child dies **from
    the signal** -- ``rc`` is ``-15`` -- rather than exiting with a
    code, which is what the incident's seven dead services did.
    """
    return _decl(
        name="doomed", port=port,
        start_cmd="kill -TERM $$",
        ready_timeout_seconds=budget,
    )


def _waited_seconds(detail: str) -> Optional[float]:
    """The number of seconds the failure line reports, or ``None``."""
    match = re.search(r"after (\d+(?:\.\d+)?)s", detail)
    return float(match.group(1)) if match else None


@pytest.mark.timeout(120)
def test_the_readiness_wait_ends_when_the_child_dies(tmp_path: Path):
    """A child that dies at once must not burn the declared budget."""
    port = _free_port()
    decl = _doomed_declaration(port, budget=60)

    started = time.monotonic()
    runtime = sm.start_service(decl, tmp_path)
    elapsed = time.monotonic() - started

    assert runtime.ready is False, runtime.detail
    assert elapsed < 20, (
        f"the wait burned {elapsed:.1f}s of a declared 60s budget"
    )
    # The declared budget is not what happened, and the line must not
    # claim it was.
    assert "60s" not in runtime.detail, runtime.detail
    waited = _waited_seconds(runtime.detail)
    assert waited is not None, runtime.detail
    assert waited < 10, runtime.detail


@pytest.mark.timeout(120)
def test_the_failure_line_states_the_actual_wait_and_the_signal(tmp_path: Path):
    """The failure line says what happened, not what was declared."""
    port = _free_port()
    decl = _doomed_declaration(port, budget=60)

    runtime = sm.start_service(decl, tmp_path)

    assert runtime.ready is False, runtime.detail
    assert "SIGTERM" in runtime.detail, runtime.detail
    assert "60s" not in runtime.detail, runtime.detail
    waited = _waited_seconds(runtime.detail)
    assert waited is not None, runtime.detail
    assert waited < 10, runtime.detail


# ---------------------------------------------------------------------------
# Reaping (C3)
# ---------------------------------------------------------------------------


def _write_ledger(
    plan_dir: Path, entries: list, project_dir: Path = None,
    path: Path = None,
) -> None:
    plan_dir.mkdir(parents=True, exist_ok=True)
    payload = {"plan_id": plan_dir.name, "services": entries}
    if project_dir is not None:
        # The workspace the services were started in — the ledger says
        # whose process a leftover is.
        payload["project_dir"] = str(project_dir)
    (path or sm.ledger_path(plan_dir)).write_text(
        json.dumps(payload),
        encoding="utf-8",
    )


def _entry(name="chart", port=3000, pid=4242, **over):
    base = {
        "name": name, "port": port, "pid": pid, "pgid": pid,
        "start_epoch": 1.0, "start_cmd": "npx next dev -p 3000",
        "cwd": ".", "log_path": "", "origin": "spawned",
        "reap_on_exit": True,
    }
    base.update(over)
    return base


def test_reap_is_a_noop_without_a_ledger(tmp_path: Path):
    report = sm.reap_services(tmp_path)

    assert report.reaped == []
    assert report.clean
    assert report.ledger_cleared is False


def test_reap_of_an_already_gone_service_clears_the_ledger(
    tmp_path: Path, monkeypatch
):
    _write_ledger(tmp_path, [_entry()])
    monkeypatch.setattr(sm, "probe_port", lambda p: PortProbe(port=p))

    report = sm.reap_services(tmp_path)

    assert report.reaped == ["chart"]
    assert report.ledger_cleared is True
    assert not sm.ledger_path(tmp_path).exists()


def test_reap_respects_reap_on_exit_false(tmp_path: Path, monkeypatch):
    _write_ledger(tmp_path, [_entry(reap_on_exit=False)])
    monkeypatch.setattr(sm, "probe_port", lambda p: PortProbe(port=p))

    report = sm.reap_services(tmp_path)

    assert report.reaped == []
    assert report.skipped[0]["reason"] == "reap_on_exit=false"
    # The opt-out is durable: the ledger survives so a later sweep
    # still knows about it.
    assert sm.ledger_path(tmp_path).exists()


def test_reap_refuses_a_recycled_pid(tmp_path: Path, monkeypatch):
    """PID reuse is how an orphan sweep kills something it never
    started."""
    _write_ledger(tmp_path, [_entry(pid=4242, start_epoch=1000.0)])
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1e9),
    )
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 9e8)

    report = sm.reap_services(tmp_path)

    assert "recorded pid was recycled" in report.skipped[0]["reason"]


def test_reap_leaves_a_foreign_holder_alone(tmp_path: Path, monkeypatch):
    _write_ledger(tmp_path, [_entry(pid=4242)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres -D /var/db"]),
    )
    stop_calls = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stop_calls.append(1) or {"port_free": False},
    )

    report = sm.reap_services(tmp_path)

    assert stop_calls == []
    assert report.foreign_ports == [3000]
    assert not report.clean
    assert sm.ledger_path(tmp_path).exists()


def test_reap_kills_the_recorded_process(tmp_path: Path, monkeypatch):
    _write_ledger(tmp_path, [_entry(pid=4242, pgid=4242)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    killed = []

    def _fake_stop(runtime, decl=None, **kw):
        killed.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(tmp_path)

    assert killed == [4242]
    assert report.reaped == ["chart"]
    assert report.ledger_cleared is True


def test_reap_kills_a_matching_holder_that_is_not_the_recorded_pid(
    tmp_path: Path, monkeypatch
):
    """A VP that started its own copy of the declared service: the
    recorded pid is stale, but the live holder's cmdline matches, so
    the service is still the backend's to reap.

    The recorded pid is what gets handed to ``stop_service``; it is the
    *declaration* that lets ``stop_service`` re-probe and find the real
    holder, so the test asserts the declaration is forwarded.
    """
    _write_ledger(tmp_path, [_entry(pid=4242)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npm exec next dev -p 3000"], start_epoch=1.0),
    )
    seen = []

    def _fake_stop(runtime, decl=None, **kw):
        seen.append((runtime.pid, decl))
        return {"port_free": True}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(tmp_path)

    assert len(seen) == 1
    pid, decl = seen[0]
    assert pid == 4242
    assert decl is not None and decl.port == 3000
    assert report.reaped == ["chart"]


def test_reap_kills_the_group_of_the_recorded_pid(tmp_path: Path, monkeypatch):
    """The ``next dev`` shape: the backend's ledger records the wrapper it
    spawned, but the port is held by a **grandchild**.

    ``npx next dev -p N`` is three processes — ``npm exec`` → ``node
    .../.bin/next dev`` → ``next-server`` — and only the last one binds
    the port. It also rewrites its own process title, so
    ``matches_declaration`` cannot recognise it either. Without a
    group-based ownership proof ``reap_services`` refuses and the dev
    server outlives its workflow forever: the port stays held by a
    process whose ledger entry was written by an earlier plan, days
    after that plan finished.

    ``stop_service`` is already group-aware (it ``killpg``s); this test
    pins that the gate in front of it lets the group through.
    """
    _write_ledger(tmp_path, [_entry(pid=4242, pgid=4242)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    # ``_probe`` hands out pids 1000.. — 4242 is deliberately NOT among
    # them, and the cmdline is the rewritten title, so the process group
    # is the only thing connecting the listener to the ledger entry.
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["next-server (v15.5.20)"], start_epoch=1.0),
    )
    monkeypatch.setattr(
        sm, "_process_group_of", lambda pid: 4242 if pid == 1000 else pid,
    )
    seen = []

    def _fake_stop(runtime, decl=None, **kw):
        seen.append(runtime)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(tmp_path)

    assert report.reaped == ["chart"], report.to_dict()
    assert report.foreign_ports == []
    # And it must hand the group to ``stop_service``, not just the pid —
    # the recorded pid is the one process that is NOT holding the port.
    assert seen and seen[0].pgid == 4242


def test_reap_still_refuses_a_holder_in_another_group(tmp_path, monkeypatch):
    """Group matching must not decay into a blanket adoption."""
    _write_ledger(tmp_path, [_entry(pid=4242, pgid=4242)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres -D /var/db"], start_epoch=1.0),
    )
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: 9999)
    stop_calls = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stop_calls.append(1) or {"port_free": False},
    )

    report = sm.reap_services(tmp_path)

    assert stop_calls == []
    assert report.foreign_ports == [3000]


def test_reap_without_a_recorded_pgid_stays_conservative(tmp_path, monkeypatch):
    """No group on record → no group proof; fall back to pid / cmdline."""
    _write_ledger(tmp_path, [_entry(pid=4242, pgid=None)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["next-server (v15.5.20)"], start_epoch=1.0),
    )
    queried = []
    monkeypatch.setattr(
        sm, "_process_group_of", lambda pid: queried.append(pid) or 4242,
    )
    monkeypatch.setattr(
        sm, "stop_service", lambda *a, **k: {"port_free": False},
    )

    report = sm.reap_services(tmp_path)

    assert queried == [], "looked up a group the ledger never recorded"
    assert report.foreign_ports == [3000]


def test_reap_skips_protected_ports(tmp_path: Path, monkeypatch):
    _write_ledger(tmp_path, [_entry(port=8000)])
    monkeypatch.setattr(sm, "probe_port", lambda p: PortProbe(port=p))

    report = sm.reap_services(tmp_path)

    assert report.reaped == []
    assert "backend-runtime port" in report.skipped[0]["reason"]


def test_reap_skips_entries_without_a_usable_port(tmp_path: Path):
    _write_ledger(tmp_path, [_entry(port="3000")])

    report = sm.reap_services(tmp_path)

    assert report.reaped == []
    assert "no usable port" in report.skipped[0]["reason"]


def _register_live_owner(plan_dir: Path, prefix: str = "round") -> str:
    """Register an owner token that is alive for the rest of the test."""
    token = sm.new_owner_token(prefix)
    sm.register_service_owner(plan_dir, token)
    return token


def _caller_token() -> str:
    """A token that owns nothing — the caller of an orphan sweep."""
    return sm.new_owner_token("sweep")


def test_reap_skips_entries_owned_by_a_newer_run(tmp_path: Path, monkeypatch):
    """A round that is still running owns its services.

    2026-10-24, live: the plan's api service came up at 15:44:32 and was
    SIGTERMed at 15:45:19, before its own round's first api_test ran at
    15:48:43 — an *older* round's exit-time reap read the newer round's
    entries out of the one ledger the plan directory has and stopped them.
    The ledger now says which round started what, and a reap only touches
    the entries its own round owns (or entries whose owner is gone).
    """
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    newer = _register_live_owner(plan_dir)

    _write_ledger(plan_dir, [_entry(owner_token=newer)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stopped.append(1) or {"port_free": True, "detail": ""},
    )

    report = sm.reap_services(
        plan_dir, "plan-x", owner_token=sm.new_owner_token("round"),
    )

    assert stopped == [], (
        "an older round's reap stopped the services a live round owns — "
        "that is the 2026-10-24 defect: the api service was killed 47s "
        "after it came up, before its own round's first test ran"
    )
    assert report.reaped == []
    assert report.skipped[0]["reason"] == "owned by a live run"
    # The entry stays in the ledger: its owner is the one that reaps it.
    assert sm.read_ledger(plan_dir)["services"][0]["owner_token"] == newer


def test_reap_still_kills_entries_owned_by_the_caller(tmp_path: Path, monkeypatch):
    """The anti-vacuity control: the owner's own reap still kills."""
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    caller = _register_live_owner(plan_dir)

    _write_ledger(plan_dir, [_entry(owner_token=caller)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stopped.append(1) or {"port_free": True, "detail": ""},
    )

    report = sm.reap_services(plan_dir, "plan-x", owner_token=caller)

    assert len(stopped) == 1, "the round that started a service must stop it"
    assert report.reaped == ["chart"]
    assert not sm.ledger_path(plan_dir).exists()


def test_reap_leaves_unattributed_entries_alone_while_a_round_runs(
    tmp_path: Path, monkeypatch,
):
    """An entry nobody claims may belong to the round that is running.

    The ledger is written by the *project's* own ``service_manager``
    (see ``verification_agent._load_service_manager``), so a project
    that has not picked up the owner token yet writes unattributed
    entries. While a round is running, those entries may be that
    round's services — stopping them is the 2026-10-24 defect with
    one more step of indirection.
    """
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    _register_live_owner(plan_dir)

    _write_ledger(plan_dir, [_entry()])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stopped.append(1) or {"port_free": True, "detail": ""},
    )

    report = sm.reap_services(plan_dir, "plan-x")

    assert stopped == [], (
        "an unattributed entry was stopped while a round was running — it "
        "may be that round's service"
    )
    assert report.reaped == []
    assert sm.read_ledger(plan_dir)["services"][0]["name"] == "chart"


def test_reap_kills_entries_whose_owner_is_gone(tmp_path: Path, monkeypatch):
    """An owner that died without reaping leaves services nobody owns.

    The token is deregistered (or its process is gone), so the entry is
    reapable — otherwise a crashed round would strand its services on
    their ports forever.
    """
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    gone = sm.new_owner_token("round")
    sm.register_service_owner(plan_dir, gone)
    sm.release_service_owner(plan_dir, gone)

    _write_ledger(plan_dir, [_entry(owner_token=gone)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stopped.append(1) or {"port_free": True, "detail": ""},
    )

    report = sm.reap_services(plan_dir, "plan-x", owner_token=_caller_token())

    assert len(stopped) == 1, (
        "an entry whose owner is gone is an orphan; nobody else will reap it"
    )
    assert report.reaped == ["chart"]


def test_the_shutdown_sweep_reaps_what_the_leaving_process_started(
    tmp_path: Path, monkeypatch, plans_root_lock,
):
    """The backend's own rounds are over when the backend exits.

    The owner tokens name a pid — and while the backend is shutting
    down, that pid is still alive. Without releasing this process'
    owners before the sweep, the sweep would treat the backend's own
    services as the property of a running round and leave them holding
    their ports after the backend exited (the C3 promise).
    """
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    token = sm.new_owner_token("verification_loop")
    sm.register_service_owner(plan_dir, token)

    _write_ledger(plan_dir, [_entry(owner_token=token)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stopped.append(1) or {"port_free": True, "detail": ""},
    )

    # A sweep belongs to the backend that owns the plans root, so the
    # test has to hold that root's instance lock first — the same
    # precondition the real backend satisfies at boot.
    plans_root_lock(tmp_path)

    reports = sm.reap_all_plans(
        tmp_path, reason="server_shutdown", release_own_owners=True,
    )

    assert len(stopped) == 1, (
        "the backend exited leaving the service it started on its port"
    )
    assert reports[0].reaped == ["chart"]


def test_the_startup_sweep_leaves_another_processs_round_alone(
    tmp_path: Path, monkeypatch, plans_root_lock,
):
    """A second backend may be running rounds against the same tree."""
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    other = sm.new_owner_token("verification_loop")
    # pid 1 is always alive and is never this process — the shape of
    # "another backend is running rounds against this plans tree".
    sm.register_service_owner(plan_dir, other, pid=1)

    _write_ledger(plan_dir, [_entry(owner_token=other)])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stopped.append(1) or {"port_free": True, "detail": ""},
    )

    # The sweep has to reach the tree for this case to say anything at
    # all: without the lock the sweep is refused, and "nothing was
    # stopped" would be true for the wrong reason.
    plans_root_lock(tmp_path)

    sm.reap_all_plans(tmp_path, reason="startup_sweep")

    assert stopped == [], (
        "the startup sweep stopped a service another backend process is "
        "still using"
    )


def test_reap_all_plans_only_visits_plans_with_a_ledger(
    tmp_path: Path, plans_root_lock,
):
    plans_root_lock(tmp_path)
    _write_ledger(tmp_path / "a", [_entry()])
    _write_ledger(tmp_path / "b", [_entry(name="api", port=8080)])
    (tmp_path / "c").mkdir()
    (tmp_path / "c" / "managed_services.json").write_text(
        json.dumps({"services": []}), encoding="utf-8",
    )

    reports = sm.reap_all_plans(tmp_path)

    assert sorted(r.plan_id for r in reports) == ["a", "b"]


# ---------------------------------------------------------------------------
# Round liveness (2026-10-25)
# ---------------------------------------------------------------------------
#
# 2026-10-25, observed on plan 20261023-PDT-MiniMax-CLI: a *second*
# backend process (same repo, same shared ``plans/`` directory) ran its
# startup / shutdown sweep and reaped the services the *first* backend's
# running verification round was using. The four safety checks in
# ``reap_services`` all passed — the ledger's pid was not recycled, the
# listener was the recorded pid, the port was not protected — because
# none of them asks the only question that matters here: "is this plan's
# round still running?"
#
# The round now leaves a heartbeat behind while it runs, and a sweep
# leaves a plan alone while that heartbeat is fresh.


def test_round_liveness_marker_round_trips(tmp_path: Path):
    path = sm.write_round_liveness(tmp_path, round_number=3)

    assert path is not None
    marker = sm.read_round_liveness(tmp_path)
    assert marker["round"] == 3
    assert sm.round_is_live(tmp_path) is True

    assert sm.clear_round_liveness(tmp_path) is True
    assert not sm.round_liveness_path(tmp_path).exists()
    assert sm.round_is_live(tmp_path) is False


def test_round_liveness_expires_with_its_ttl(tmp_path: Path):
    sm.write_round_liveness(tmp_path, round_number=1)
    beat = sm.read_round_liveness(tmp_path)["heartbeat_at"]

    assert sm.round_is_live(tmp_path, now=beat + 60) is True
    expired = beat + sm.ROUND_LIVENESS_TTL_SECONDS + 60
    assert sm.round_is_live(tmp_path, now=expired) is False


def test_a_corrupt_liveness_marker_is_not_live(tmp_path: Path):
    sm.round_liveness_path(tmp_path).write_text("{not json", encoding="utf-8")

    assert sm.round_is_live(tmp_path) is False


def test_reap_skips_plan_whose_round_is_live(tmp_path: Path, monkeypatch):
    """A sweep must not take the services of a round that is still running."""
    _write_ledger(tmp_path, [_entry()])
    sm.write_round_liveness(tmp_path, round_number=1)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    killed = []

    def _fake_stop(runtime, decl=None, **kw):
        killed.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(tmp_path)

    assert killed == []
    assert report.reaped == []
    assert report.skipped[0]["reason"] == "plan-round-live"
    # The ledger survives: the round still owns these services, and the
    # next sweep has to be able to find them again.
    assert sm.ledger_path(tmp_path).exists()


def test_reap_all_plans_skips_a_plan_whose_round_is_live(
    tmp_path: Path, monkeypatch, plans_root_lock
):
    plan_dir = tmp_path / "live"
    _write_ledger(plan_dir, [_entry()])
    sm.write_round_liveness(plan_dir, round_number=1)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    killed = []

    def _fake_stop(runtime, decl=None, **kw):
        killed.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    # The sweep has to reach the tree for this case to say anything at
    # all: a sweep belongs to the backend that owns the plans root, so
    # the test has to hold that root's instance lock first — the same
    # precondition the real backend satisfies at boot.
    plans_root_lock(tmp_path)

    reports = sm.reap_all_plans(tmp_path)

    assert killed == []
    assert [r.plan_id for r in reports] == ["live"]
    assert reports[0].skipped[0]["reason"] == "plan-round-live"


def test_reap_reaps_a_plan_whose_round_liveness_expired(
    tmp_path: Path, monkeypatch
):
    """An expired heartbeat means the round is gone: the orphan is ours."""
    _write_ledger(tmp_path, [_entry()])
    sm.write_round_liveness(tmp_path, round_number=1)
    marker = sm.read_round_liveness(tmp_path)
    marker["heartbeat_at"] = time.time() - sm.ROUND_LIVENESS_TTL_SECONDS - 60
    sm.round_liveness_path(tmp_path).write_text(
        json.dumps(marker), encoding="utf-8",
    )
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    killed = []

    def _fake_stop(runtime, decl=None, **kw):
        killed.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(tmp_path)

    assert killed == [4242]
    assert report.reaped == ["chart"]


def test_the_plans_own_round_end_reap_clears_the_marker(
    tmp_path: Path, monkeypatch
):
    """The round is over when its own reap runs — the marker goes first, so
    the guard cannot block the teardown the round asked for."""
    _write_ledger(tmp_path, [_entry()])
    sm.write_round_liveness(tmp_path, round_number=1)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    killed = []

    def _fake_stop(runtime, decl=None, **kw):
        killed.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(
        tmp_path, "plan-x", reason="verification_loop_exit",
    )

    assert killed == [4242]
    assert report.reaped == ["chart"]
    assert not sm.round_liveness_path(tmp_path).exists()


def test_pid_reused_tolerates_ps_granularity(monkeypatch):
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1000.0)

    assert sm._pid_reused({"pid": 1, "start_epoch": 1001.0}) is False
    assert sm._pid_reused({"pid": 1, "start_epoch": 1400.0}) is True
    assert sm._pid_reused({"pid": None, "start_epoch": 1.0}) is False
    assert sm._pid_reused({"pid": 1}) is False


@pytest.mark.timeout(300)
def test_reap_end_to_end_frees_a_real_port(tmp_path: Path):
    """The whole C3 promise: a service the backend started is gone after the
    workflow exits, and the ledger that recorded it is cleared."""
    import subprocess
    import sys as _sys
    import time as _time

    # Go through the same relocation machinery production uses, rather
    # than hand-rolling a port here.
    #
    # This test's subject is the start → ledger → reap cycle. Which port
    # that happens on is not part of it, and the test used to pin one:
    # `_free_port()` asked the kernel for a free port, released it, and
    # then spliced it into a `start_cmd` and assumed it stayed ours. It
    # did not, about one run in ten — a desktop application on this
    # machine was caught holding it — and every later step then reasoned
    # from a premise that had already stopped being true.
    #
    # `allocate_free_port` documents that same window and says the answer
    # is to retry on a fresh port when readiness fails, which is exactly
    # what `_relocate_service` does. Using it means the test stops
    # re-implementing a race the production path already handles, and
    # stops failing for a reason that says nothing about the contract.
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    port = holder.getsockname()[1]          # a port we deliberately hold
    try:
        script = (
            "import http.server,socketserver;"
            f"socketserver.TCPServer(('127.0.0.1',{port}),"
            "http.server.SimpleHTTPRequestHandler).serve_forever()"
        )
        decl = _decl(
            name="stub", port=port,
            start_cmd=f"{shlex.quote(_sys.executable)} -c {shlex.quote(script)}",
            ready_timeout_seconds=READY_TIMEOUT_SECONDS,
        )
        # Held, so the declared port is unusable and the service must
        # land elsewhere — the exact situation `_relocate_service` is for.
        runtime = sm._relocate_service(decl, tmp_path, foreign_cmdline="the test's own holder socket")
    finally:
        holder.close()
    port = runtime.port
    assert runtime.ready, (
        f"the relocated stub never started: {runtime.detail!r}"
    )
    runtime_map = sm.ServiceRuntimeMap(runtimes={"stub": runtime})
    # The ledger is written directly, not through ``record_runtimes``:
    # ``record_runtimes`` also *pins* the process (a pin says "a live
    # round is using this one right now"), and this test is about
    # reaping an orphan, not about a round's own service.
    _write_ledger(tmp_path, [runtime.to_dict()])
    assert sm.ledger_path(tmp_path).exists()

    try:
        report = sm.reap_services(tmp_path, grace_seconds=10.0)

        assert report.reaped == ["stub"], report.to_dict()
        assert not sm.probe_port(port).listening
        assert report.ledger_cleared is True
        assert not sm.ledger_path(tmp_path).exists()
    finally:
        _force_cleanup(runtime_map.runtimes["stub"].pid)
        _time.sleep(0.2)


# ---------------------------------------------------------------------------
# T2 / T3 — the callers, against a listener the probe used to mistake
# ---------------------------------------------------------------------------
#
# The probe's own test (T1, in test_service_freshness) pins the query.
# These pin the consequence: a client that connected and whose peer has
# closed must not make `stop_service` or `reap_services` report that a
# killed process still holds the port. Both callers are correct to
# refuse to signal a process they did not start — that is the 2026-09-07
# boundary — so a false "someone is listening" from the probe turned a
# completed stop into a reported failure.
#
# The socket is never closed before the assertion, so by the time the
# probe runs it is guaranteed to be in CLOSE_WAIT. That makes these
# deterministic, which is the point: a test that only fails one run in
# twenty cannot tell you whether a fix worked.
#
# Both take their port from the `_StubServer` the spawn returned rather
# than from `_free_port()` directly. That is what keeps them deterministic
# under contention: the port they connect to, the port they build the
# `ServiceRuntime` from, and the port the server really bound on are the
# same number, whichever one the spawn ended up choosing.


def test_stop_reports_the_port_free_despite_a_lingering_client(tmp_path):
    """A connected client is not a listener (T2)."""
    stub = _spawn_http_server(_free_port())
    pid, port = stub.pid, stub.port
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    client_port = client.getsockname()[1]
    try:
        runtime = _runtime_for_a_spawned_stub(pid, port, tmp_path)
        result = sm.stop_service(runtime, grace_seconds=10.0)
        assert result["port_free"] is True, (
            f"stop reported the port held: {result.get('detail')!r}. "
            f"A client of ours was left in CLOSE_WAIT on remote port {port} "
            f"(local {client_port}); that is not a listener."
        )
    finally:
        client.close()
        _force_cleanup(pid)


def test_reap_clears_the_ledger_despite_a_lingering_client(tmp_path):
    """Same shape, through the reap path (T3)."""
    stub = _spawn_http_server(_free_port())
    pid, port = stub.pid, stub.port
    client = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        runtime = _runtime_for_a_spawned_stub(pid, port, tmp_path)
        # What the identity gate compares the recorded anchor with: the
        # kernel's own reading of the same process.  Read it **before**
        # the reap — afterwards the process is gone and the kernel has
        # nothing to say.
        live = sm._process_start_epoch(pid)
        drift = (
            float(runtime.start_epoch) - float(live)
            if live is not None else None
        )
        # The ledger is written directly: a pin means "a live round is
        # using this process", and this test is about the reaping of an
        # orphan (see ``test_reap_end_to_end_frees_a_real_port``).
        _write_ledger(tmp_path, [runtime.to_dict()])
        report = sm.reap_services(tmp_path, grace_seconds=10.0)

        assert report.reaped == ["stub"], (
            f"reap did not clear the ledger: {report.to_dict()}. Our own "
            f"client was in CLOSE_WAIT on this port; the probe read it as "
            f"a listener and the service looked foreign. The recorded "
            f"anchor sits {drift}s from the kernel's reading of the same "
            f"process (recorded={runtime.start_epoch}, live={live}), and "
            f"the identity gate only tolerates {ANCHOR_TOLERANCE_SECONDS}s."
        )
        assert report.foreign_ports == []
    finally:
        client.close()
        _force_cleanup(pid)


# ---------------------------------------------------------------------------
# Round lease (2026-10-25, repair-r1-14)
# ---------------------------------------------------------------------------
#
# The 2026-10-25 round started the plan's ``api`` service (port 62946,
# pid 6723) and two minutes later a *different* backend process's
# shutdown sweep stopped it: the ledger entry named the process but
# carried no evidence that a round was still using it, so the sweep read
# the entry as an orphan. The round's first ``api_test`` then found a
# refused connection, and nine VPs failed the same way.
#
# The lease is that evidence. It is written into the ledger entry of
# every service the round starts, and it names the round that owns it:
# ``<round_id>@<backend_pid>``. A reaper that finds a live lease leaves
# the service alone; a reaper that finds no lease at all must say
# "unknown", not "live" — the absence of a lease is not evidence of a
# running round, and a verdict that cannot tell the two apart is a
# verdict that is always true.


def _dead_pid() -> int:
    """A pid that is not running — the owner of a dead lease."""
    for candidate in range(99_999, 99_900, -1):
        try:
            os.kill(candidate, 0)
        except ProcessLookupError:
            return candidate
        except OSError:
            continue
    raise AssertionError("no unused pid found")


def _lease(**over) -> dict:
    base = sm.make_lease(
        round_id="plan-r1", backend_pid=os.getpid(), port=3000,
        listener_pid=4242,
    ).to_dict()
    base.update(over)
    return base


def test_ensure_services_writes_lease_for_every_declared_service(
    tmp_path: Path, monkeypatch,
):
    """Every service the round starts must carry a lease in the ledger."""
    project = tmp_path / "project"
    project.mkdir()
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    # One process per service.  The ledger's unit is the **process** —
    # a spawn event for a pid replaces the earlier one — so two
    # services that shared a pid would be one entry in the service
    # view, and the test would be counting one service twice.  Real
    # services have their own processes; the stub gives them one each.
    pids = {"api": 4242, "api-mcode": 4243}

    def _fake_start(decl, project_dir, timeout_seconds=None):
        pid = pids[decl.name]
        return sm.ServiceRuntime(
            name=decl.name, port=decl.port, pid=pid, pgid=pid,
            start_cmd=decl.start_cmd, cwd=decl.cwd,
            origin="spawned", ready=True, detail="stub",
        )

    monkeypatch.setattr(sm, "start_service", _fake_start)
    monkeypatch.setattr(sm, "probe_port", lambda p: _probe(p, []))

    declarations = {
        "api": _decl(name="api", port=18231),
        "api-mcode": _decl(name="api-mcode", port=8231),
    }
    with sm.round_lease_context(plan_dir, round_id="plan-r1"):
        result = sm.ensure_services(project, declarations)

    ledger = sm.read_ledger(plan_dir)
    entries = ledger.get("services") or []
    assert len(entries) == 2, ledger
    for entry in entries:
        lease = entry.get("lease")
        assert lease, f"no lease on {entry.get('name')}: {entry}"
        assert lease["owner"], entry
        # The owner names the round and the process that owns it.
        assert lease["owner"] == f"plan-r1@{os.getpid()}", entry
        assert lease["backend_pid"] == os.getpid(), entry
        assert lease["port"] == entry["port"], entry
        assert lease["listener_pid"] == entry["pid"], entry
        assert lease["heartbeat_at"] > 0, entry

    # The round's own token is on the map, so the ``services_ensured``
    # event can carry it.
    assert result.lease_owner == f"plan-r1@{os.getpid()}", result.to_dict()

    # The plan-level liveness marker names the same owner: the two
    # records of "this round is running" must not disagree.
    marker = sm.read_round_liveness(plan_dir)
    assert marker["owner"] == result.lease_owner, marker


def test_service_address_event_never_has_empty_round_token(
    tmp_path: Path, monkeypatch,
):
    """A reaped service must name the round it belonged to."""
    # The lease's owner is gone, so the service is an orphan and the
    # sweep may stop it — but the event still says whose it was.
    dead_owner = sm.make_lease(
        round_id="plan-r7", backend_pid=_dead_pid(), port=3000,
        listener_pid=4242,
    )
    _write_ledger(tmp_path, [_entry(lease=dead_owner.to_dict())])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    monkeypatch.setattr(
        sm, "stop_service",
        lambda runtime, decl=None, **kw: {"port_free": True, "detail": "x"},
    )

    sm.reap_services(tmp_path, reason="server_shutdown")

    events = sm.read_service_events(tmp_path)
    reaped = [e for e in events if e["event"] == "reaped"]
    assert reaped, events
    for event in reaped:
        assert event["round_token"], event
        assert event["round_token"] == dead_owner.owner, event
        assert "plan-r7" in event["round_token"], event


def test_lease_absent_means_unknown_not_live(tmp_path: Path):
    """The negative control: no lease is "unknown", never "live"."""
    entry = _entry(lease=_lease())

    assert sm.lease_state(sm.ServiceLease.from_dict(entry["lease"])) == "live"

    # The lease is removed by hand — the same question, asked again.
    del entry["lease"]
    assert sm.lease_state(sm.ServiceLease.from_dict(entry.get("lease"))) == (
        "unknown"
    )
    # A lease that cannot be read is unknown too, not live.
    assert sm.lease_state(sm.ServiceLease.from_dict({"owner": ""})) == (
        "unknown"
    )
    assert sm.lease_state(None) == "unknown"


def test_reap_skips_a_service_whose_lease_is_live(
    tmp_path: Path, monkeypatch,
):
    """The protection itself: a leased service of a live round is left
    alone by a foreign sweep."""
    _write_ledger(tmp_path, [_entry(lease=_lease())])
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    killed = []

    def _fake_stop(runtime, decl=None, **kw):
        killed.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(tmp_path)

    assert killed == [], "a live round's service was reaped"
    assert report.reaped == []
    assert report.skipped[0]["reason"] == "lease-live"
    # The ledger survives: the round still owns these services.
    assert sm.ledger_path(tmp_path).exists()


def test_preflight_passes_the_round_id_down(
    tmp_path: Path, monkeypatch,
):
    """The preflight must name the round that owns the services.

    A lease is evidence only if the round says who it is. A call site
    that leaves the round unnamed produces a service that no reaper can
    recognise as "in use" — which is exactly what the 2026-10-25 sweep
    did to the round's api service.
    """
    import verification_agent as va

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    agent = va.Orchestrator(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=None,
    )
    agent._current_round = 3
    agent._service_declarations = {"api": _decl(name="api", port=18231)}

    monkeypatch.setattr(
        agent, "_maybe_rebuild_before_service_start", lambda: None,
    )
    monkeypatch.setattr(agent, "_touch_round_liveness", lambda: None)

    seen: dict = {}

    def _fake_ensure(project_dir_arg, declarations, **kwargs):
        seen.update(kwargs)
        # The round's identity travels with the call as ambient
        # context: it is what the services get leased to.
        seen["context"] = sm.current_round_lease_context()
        return sm.ServiceRuntimeMap(runtimes={})

    monkeypatch.setattr(sm, "ensure_services", _fake_ensure)
    monkeypatch.setattr(sm, "record_runtimes", lambda *a, **k: None)

    events: list = []
    monkeypatch.setattr(
        agent, "_safe_log_freshness_event",
        lambda vp_id, event_type, data: events.append(
            (vp_id, event_type, data)
        ),
    )

    agent._preflight_declared_services({})

    # The round id and the plan directory reach the ledger writer.
    context = seen.get("context") or {}
    assert context.get("round_id"), seen
    assert "plan-r3" in context["round_id"], context
    assert Path(context["plan_dir"]) == plan_dir, context

    # The event says who owns the services, even when the map itself
    # carries no lease (a stub, an adopted service).
    ensured = [e for e in events if e[1] == "services_ensured"]
    assert ensured, events
    assert ensured[0][2].get("lease_owner"), ensured[0][2]


def test_lease_heartbeat_is_refreshed_while_the_round_runs(
    tmp_path: Path,
):
    """A lease is a heartbeat, not a timestamp.

    A round that runs longer than the lease TTL must not have its
    services read as orphans half-way through: the round keeps saying
    "still here", and the lease says it too.
    """
    stale = sm.make_lease(
        round_id="plan-r1", backend_pid=os.getpid(), port=3000,
        listener_pid=4242,
    ).to_dict()
    stale["heartbeat_at"] = time.time() - (sm.LEASE_TTL_SECONDS + 60)
    _write_ledger(tmp_path, [_entry(lease=stale)])

    # Without a refresh the lease has expired: the round is not
    # speaking, so the service looks like an orphan.
    assert sm.lease_state(sm.ServiceLease.from_dict(stale)) == "dead"

    refreshed = sm.refresh_round_leases(tmp_path, round_id="plan-r1")

    assert refreshed == 1, refreshed
    ledger = sm.read_ledger(tmp_path)
    lease = sm.ServiceLease.from_dict(ledger["services"][0]["lease"])
    assert lease is not None, ledger
    assert sm.lease_state(lease) == "live", lease
    # The lease still belongs to the same round.
    assert lease.owner.startswith("plan-r1@"), lease


# ---------------------------------------------------------------------------
# Cross-round reapers — one backend's shutdown sweep must not take the
# services of another backend's running round
# ---------------------------------------------------------------------------
#
# 2026-10-25, plan 20261023-PDT-MiniMax-Code-CLI: two backend processes
# share one ``plans/`` directory. The second one's *shutdown* hook swept
# every plan's ledger and SIGTERM'd the api service that the first
# one's running verification round was using; the round's api_test VP
# failed minutes later with a bare "connection refused".
#
# The lease is what says whose the service is. A reaper that is not the
# round reads it, and leaves the service alone while the owning round's
# heartbeat is still fresh — and says so in the event log, because a
# deferral nobody can read is a silent failure.


def _foreign_lease(*, heartbeat_at=None, owner_pid=None) -> dict:
    """A lease held by a round that is NOT this process.

    The owner is a **running** process by default — the parent, which
    stands in for the other backend sharing the plans directory. A
    round that is still speaking is the case the deferral is about.

    The owner string is ``round-9@<other pid>``: the round is not ours
    and the process behind it is not ours either. The heartbeat is
    five seconds old — inside the fresh window, and inside the ten
    seconds the acceptance criteria name.
    """
    pid = owner_pid if owner_pid is not None else os.getppid()
    lease = sm.make_lease(
        round_id="round-9", backend_pid=pid, port=3000, listener_pid=4242,
    )
    data = lease.to_dict()
    data["heartbeat_at"] = (
        time.time() - 5 if heartbeat_at is None else heartbeat_at
    )
    return data


def _expired_lease(**over) -> dict:
    """A lease whose heartbeat has aged out of its window."""
    lease = _foreign_lease(**over)
    lease["heartbeat_at"] = time.time() - (sm.LEASE_TTL_SECONDS + 60)
    return lease


def _stub_probe_and_stop(monkeypatch) -> list:
    """The port is held by a process that matches the declaration."""
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    killed: list = []

    def _fake_stop(runtime, decl=None, **kw):
        killed.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)
    return killed


@pytest.mark.parametrize("reason", ["server_shutdown", "startup_sweep"])
def test_shutdown_reap_defers_service_leased_by_foreign_live_round(
    tmp_path: Path, monkeypatch, reason: str,
):
    """The bug this closes: a backend sharing the plans directory with
    another backend's *running* round must not stop that round's
    services when it shuts down."""
    _write_ledger(tmp_path, [_entry(lease=_foreign_lease())])
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(tmp_path, reason=reason)

    assert killed == [], "a live round's service was reaped by a foreign sweep"
    assert report.reaped == []
    skipped = report.skipped[0]
    assert skipped["reason"] == "reap_deferred_live_round"
    assert skipped["lease_owner"], skipped
    assert skipped["reaper_pid"] == os.getpid(), skipped
    assert skipped["heartbeat_age"] >= 0, skipped
    assert skipped["port"] == 3000, skipped
    # The ledger survives: the round still owns these services, and the
    # next sweep has to be able to find them again.
    assert sm.ledger_path(tmp_path).exists()


def test_the_deferral_is_written_down_not_silent(
    tmp_path: Path, monkeypatch,
):
    """A deferral that leaves no trace is a silent failure."""
    lease = _foreign_lease()
    _write_ledger(tmp_path, [_entry(lease=lease)])
    _stub_probe_and_stop(monkeypatch)

    sm.reap_services(tmp_path, reason="server_shutdown")

    events = sm.read_service_events(tmp_path)
    deferred = [
        e for e in events if e["event"] == "reap_deferred_live_round"
    ]
    assert len(deferred) == 1, events
    event = deferred[0]
    assert event["reaper_pid"] == os.getpid(), event
    assert event["lease_owner"] == lease["owner"], event
    assert event["heartbeat_age"] >= 0, event
    assert event["port"] == 3000, event
    # The event names the round that owns the service, like every other
    # event in this log.
    assert event["round_token"] == lease["owner"], event


def test_shutdown_reap_stops_stale_lease(
    tmp_path: Path, monkeypatch,
):
    """A deferral must not become a leak: an expired lease is an
    orphan, and orphans are what a sweep exists to collect.

    "Expired" means *outside the lease's own window* — the window is
    ``LEASE_TTL_SECONDS`` (1800s), the one the lease contract already
    defines, so the timestamp here sits behind it rather than at some
    arbitrary number of seconds.
    """
    _write_ledger(tmp_path, [_entry(lease=_expired_lease())])
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(tmp_path, reason="server_shutdown")

    assert killed == [4242]
    assert report.reaped == ["chart"]
    events = sm.read_service_events(tmp_path)
    assert not [
        e for e in events if e["event"] == "reap_deferred_live_round"
    ], events


def test_the_freshness_window_is_the_lease_ttl_itself(
    tmp_path: Path, monkeypatch,
):
    """The deferral lasts exactly as long as the lease says the round is
    alive — no shorter (that would kill live rounds) and no longer
    (that would leak orphans)."""
    inside = _foreign_lease(heartbeat_at=time.time() - 300)
    outside = _foreign_lease(heartbeat_at=time.time() - (sm.LEASE_TTL_SECONDS + 60))
    assert inside["heartbeat_at"] > outside["heartbeat_at"]

    _write_ledger(tmp_path, [
        _entry(name="api", port=3000, lease=inside),
        _entry(name="chart", port=3001, lease=outside),
    ])
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(tmp_path, reason="server_shutdown")

    assert [s["name"] for s in report.skipped] == ["api"], report.to_dict()
    assert report.reaped == ["chart"], report.to_dict()
    assert killed == [4242]


def test_a_foreign_sweep_reaps_a_service_whose_round_is_gone(
    tmp_path: Path, monkeypatch,
):
    """The other half of the deferral: the process that took the lease
    is gone, so the round that used the service is over — the service
    is an orphan even though the lease's heartbeat has not aged out
    yet. Leaving it would be the leak."""
    _write_ledger(
        tmp_path, [_entry(lease=_foreign_lease(owner_pid=_dead_pid()))],
    )
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(tmp_path, reason="server_shutdown")

    assert killed == [4242]
    assert report.reaped == ["chart"]
    events = sm.read_service_events(tmp_path)
    assert not [
        e for e in events if e["event"] == "reap_deferred_live_round"
    ], events


def test_shutdown_reap_stops_own_service(
    tmp_path: Path, monkeypatch,
):
    """The other half of the rule: the reaper's own services are its own
    to collect. Deferring them would trade a cross-backend kill for a
    service leak."""
    mine = sm.make_lease(
        round_id="plan-r1", backend_pid=os.getpid(), port=3000,
        listener_pid=4242,
    ).to_dict()
    _write_ledger(tmp_path, [_entry(lease=mine)])
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(tmp_path, reason="server_shutdown")

    assert killed == [4242]
    assert report.reaped == ["chart"]
    events = sm.read_service_events(tmp_path)
    assert not [
        e for e in events if e["event"] == "reap_deferred_live_round"
    ], events


def test_the_rule_is_decided_entry_by_entry(tmp_path: Path, monkeypatch):
    """One ledger can hold services of two rounds: the live one is left
    alone, the expired one is collected."""
    _write_ledger(tmp_path, [
        _entry(name="api", port=3000, lease=_foreign_lease()),
        _entry(name="chart", port=3001, lease=_expired_lease()),
    ])
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(tmp_path, reason="server_shutdown")

    assert report.reaped == ["chart"], report.to_dict()
    assert [s["name"] for s in report.skipped] == ["api"], report.to_dict()
    assert killed == [4242]


def test_a_named_sweep_defers_another_rounds_service_and_keeps_its_marker(
    tmp_path: Path, monkeypatch,
):
    """``own_round_end`` means "this plan's round is being torn down".
    A cross-round reason says the teardown is **not** ours: the other
    round's marker must survive, or the next sweep would find the plan
    unprotected."""
    _write_ledger(tmp_path, [_entry(lease=_foreign_lease())])
    sm.write_round_liveness(tmp_path, round_number=1)
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(
        tmp_path, "plan-under-repair", reason="server_shutdown",
    )

    assert killed == [], "a live round's service was reaped by a foreign sweep"
    assert report.skipped[0]["reason"] == "reap_deferred_live_round"
    assert sm.round_liveness_path(tmp_path).exists(), (
        "the other round's liveness marker was cleared by a foreign sweep"
    )


def test_reap_all_plans_defers_the_services_of_a_live_round(
    tmp_path: Path, monkeypatch, plans_root_lock,
):
    """The shape the incident had: one backend's sweep over every plan
    in a directory another backend's round is using."""
    plan_dir = tmp_path / "running"
    _write_ledger(plan_dir, [_entry(lease=_foreign_lease())])
    killed = _stub_probe_and_stop(monkeypatch)

    # A sweep belongs to the backend that owns the plans root: without
    # the lock the sweep is refused, and "nothing was reaped" would be
    # true for the wrong reason.
    plans_root_lock(tmp_path)

    reports = sm.reap_all_plans(tmp_path, reason="server_shutdown")

    assert killed == [], "a live round's service was reaped by a foreign sweep"
    assert [r.plan_id for r in reports] == ["running"]
    assert reports[0].skipped[0]["reason"] == "reap_deferred_live_round"
    events = sm.read_service_events(plan_dir)
    assert [
        e for e in events if e["event"] == "reap_deferred_live_round"
    ], events


@pytest.mark.timeout(180)
def test_a_foreign_sweep_leaves_a_real_running_service_alone(tmp_path: Path):
    """The incident, with real processes instead of stubs.

    The tests above pin the *decision* — this one pins the consequence
    on a process that is really there: a service another round's lease
    names must still be listening, and still answer, after a shutdown
    sweep from a backend that is not that round.

    It also carries its own negative control. The same sweep over the
    same service, with the lease aged out of its window, collects it —
    so the deferral is the lease's doing and not a sweep that quietly
    stopped reaping anything.
    """
    import subprocess
    import urllib.request

    port = sm.allocate_free_port()
    script = (
        "import http.server,socketserver;"
        f"socketserver.TCPServer(('127.0.0.1',{port}),"
        "http.server.SimpleHTTPRequestHandler).serve_forever()"
    )
    decl = _decl(
        name="api", port=port,
        start_cmd=f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}",
        cwd=str(tmp_path), ready_timeout_seconds=READY_TIMEOUT_SECONDS,
    )
    # A round that is alive and is not this process.
    owner = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
    )
    runtime = None
    try:
        runtime_map = sm.ensure_services(tmp_path, {"api": decl})
        runtime = runtime_map.runtimes["api"]
        assert runtime.ready, runtime.detail
        sm.record_runtimes(
            tmp_path, tmp_path.name, runtime_map, project_dir=tmp_path,
        )

        ledger = json.loads(sm.ledger_path(tmp_path).read_text())
        entry = ledger["services"][0]
        entry["lease"] = sm.make_lease(
            round_id="round-9", backend_pid=owner.pid, port=runtime.port,
            listener_pid=runtime.pid,
        ).to_dict()
        sm.ledger_path(tmp_path).write_text(
            json.dumps(ledger), encoding="utf-8",
        )

        report = sm.reap_services(tmp_path, reason="server_shutdown")

        assert report.reaped == [], report.to_dict()
        assert report.deferred, report.to_dict()
        assert report.deferred[0]["reason"] == "reap_deferred_live_round"
        assert sm.probe_port(runtime.port).listening, (
            "a foreign sweep took a service a live round still holds"
        )
        with urllib.request.urlopen(
            f"http://127.0.0.1:{runtime.port}/", timeout=5,
        ) as response:
            assert response.status == 200

        # --- negative control: the lease ages out, the sweep collects ---
        ledger["services"][0]["lease"]["heartbeat_at"] = (
            time.time() - (sm.LEASE_TTL_SECONDS + 60)
        )
        sm.ledger_path(tmp_path).write_text(
            json.dumps(ledger), encoding="utf-8",
        )

        report = sm.reap_services(tmp_path, reason="server_shutdown")

        assert report.reaped == ["api"], report.to_dict()
        deadline = time.monotonic() + 15
        while (
            time.monotonic() < deadline
            and sm.probe_port(runtime.port).listening
        ):
            time.sleep(0.2)
        assert not sm.probe_port(runtime.port).listening, (
            "an aged-out lease left the service running — the deferral "
            "would have become a leak"
        )
    finally:
        if runtime is not None:
            _force_cleanup(runtime.pid)
        try:
            owner.kill()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Round ownership — who may stop a service, and who may claim it
# ---------------------------------------------------------------------------
#
# 2026-10-26, plan 20261023-PDT-MiniMax-Code-CLI: the round's own
# ``api_test`` (VP-005) failed with a bare "connection refused" — the
# service it was talking to had been stopped by a reap that did not
# belong to that round.
#
# Two things were missing. The ledger said nothing about **which round**
# owned a service, so a reader could not tell "a round is using this"
# from "this is an orphan"; and the round-exit path stopped whatever the
# ledger named, whoever owned it.
#
# The lease answers the first question. The reap answers the second: a
# round-exit reap stops what its own round owns and leaves the rest
# alone, and the next round takes over the leftovers whose lease has
# expired.


def test_round_exit_reap_leaves_a_service_leased_by_another_round(
    tmp_path: Path, monkeypatch,
):
    """The bug this closes: ending a round must not stop a service that
    another round's lease says is still in use."""
    _write_ledger(tmp_path, [_entry(lease=_foreign_lease())])
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(
        tmp_path, "plan-x", reason="verification_loop_exit",
    )

    assert killed == [], "a round-exit reap stopped another round's service"
    assert report.reaped == []
    skipped = report.skipped[0]
    assert skipped["reason"] == "lease_owner_mismatch", skipped
    assert skipped["lease_owner"], skipped
    assert skipped["reaper_pid"] == os.getpid(), skipped
    assert skipped["port"] == 3000, skipped
    # The lease survives: the other round still owns the service, and the
    # next sweep has to be able to find it again.
    assert sm.ledger_path(tmp_path).exists()
    ledger = sm.read_ledger(tmp_path)
    assert ledger["services"][0]["lease"]["owner"], ledger


def test_the_owner_mismatch_is_written_down_not_silent(
    tmp_path: Path, monkeypatch,
):
    """A decision nobody can read is a silent failure."""
    lease = _foreign_lease()
    _write_ledger(tmp_path, [_entry(lease=lease)])
    _stub_probe_and_stop(monkeypatch)

    sm.reap_services(tmp_path, "plan-x", reason="verification_loop_exit")

    events = sm.read_service_events(tmp_path)
    mismatched = [
        e for e in events if e["event"] == "lease_owner_mismatch"
    ]
    assert len(mismatched) == 1, events
    event = mismatched[0]
    assert event["lease_owner"] == lease["owner"], event
    assert event["reaper_pid"] == os.getpid(), event
    assert event["port"] == 3000, event
    # The event names the round that owns the service, like every other
    # event in this log.
    assert event["round_token"] == lease["owner"], event


def test_round_exit_reap_stops_the_service_this_round_leased(
    tmp_path: Path, monkeypatch,
):
    """The other half of the rule: the reaper's own services are its own
    to collect. Leaving them would trade a cross-round kill for a
    service leak."""
    mine = sm.make_lease(
        round_id="plan-r1", backend_pid=os.getpid(), port=3000,
        listener_pid=4242,
    ).to_dict()
    _write_ledger(tmp_path, [_entry(lease=mine)])
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(
        tmp_path, "plan-x", reason="verification_loop_exit",
    )

    assert killed == [4242]
    assert report.reaped == ["chart"]
    assert not [
        e for e in sm.read_service_events(tmp_path)
        if e["event"] == "lease_owner_mismatch"
    ]


def test_round_exit_reap_collects_an_orphan_whose_lease_expired(
    tmp_path: Path, monkeypatch,
):
    """The other half of the rule: a lease that has aged out of its
    window is not a live round — it is an orphan, and orphans are what
    a reap exists to collect. Refusing to collect it would turn the
    deferral into a leak."""
    _write_ledger(tmp_path, [_entry(lease=_expired_lease())])
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(
        tmp_path, "plan-x", reason="verification_loop_exit",
    )

    assert killed == [4242]
    assert report.reaped == ["chart"]


def test_ensure_services_takes_over_a_stale_residual_lease(
    tmp_path: Path, monkeypatch,
):
    """A leftover entry from an earlier round must not keep saying "a
    round owns this" once that round is gone: the new round claims the
    service and says whose claim it took over."""
    project = tmp_path / "project"
    project.mkdir()
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    # The leftover is a plan a *previous* round left behind, so it is
    # in the retired whole-file ledger — the file a plan started before
    # the switch keeps.  It is deliberately not written at
    # ``ledger_path``: that path now names the unified process ledger,
    # which is an event log, and a whole-file dict written there would
    # put a second shape in a file that is supposed to hold one.
    _write_ledger(
        plan_dir,
        [_entry(name="api", port=18231, lease=_expired_lease())],
        path=sm.process_ledger.legacy_ledger_path(plan_dir),
    )
    _stub_start(monkeypatch)
    monkeypatch.setattr(sm, "probe_port", lambda p: _probe(p, []))

    with sm.round_lease_context(plan_dir, round_id="plan-r2"):
        sm.ensure_services(project, {"api": _decl(name="api", port=18231)})

    events = sm.read_service_events(plan_dir)
    taken = [e for e in events if e["event"] == "lease_taken_over"]
    assert len(taken) == 1, events
    event = taken[0]
    assert event["from_owner"], event
    assert event["to_owner"] == f"plan-r2@{os.getpid()}", event
    assert event["reason"] == "stale", event

    # The ledger now says who owns the service: the round that is
    # running it, not the round that ran it last.
    ledger = sm.read_ledger(plan_dir)
    lease = ledger["services"][0]["lease"]
    assert lease["owner"] == f"plan-r2@{os.getpid()}", ledger


def test_ensure_services_does_not_take_over_a_live_residual_lease(
    tmp_path: Path, monkeypatch,
):
    """A lease whose heartbeat is still fresh belongs to a round that is
    still speaking: it is not a leftover, and taking it over would
    steal a live round's claim."""
    project = tmp_path / "project"
    project.mkdir()
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _write_ledger(
        plan_dir,
        [_entry(name="api", port=18231, lease=_foreign_lease())],
    )
    _stub_start(monkeypatch)
    monkeypatch.setattr(sm, "probe_port", lambda p: _probe(p, []))

    with sm.round_lease_context(plan_dir, round_id="plan-r2"):
        sm.ensure_services(project, {"api": _decl(name="api", port=18231)})

    events = sm.read_service_events(plan_dir)
    assert not [
        e for e in events if e["event"] == "lease_taken_over"
    ], events


def test_the_round_exit_hook_leaves_another_rounds_service_alone(
    tmp_path: Path, monkeypatch,
):
    """The hook the workflow actually calls.

    ``server._reap_managed_services`` is the round-exit path, and it is
    the one that has to know **which** round it is ending: the plan's
    marker names it, and the ledger's leases say whose the services
    are. A service another round's lease names is left alone, and the
    decision says whose round was being ended.
    """
    import server

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _write_ledger(plan_dir, [_entry(lease=_foreign_lease())])
    round_owner = f"plan-r1@{os.getpid()}"
    sm.write_round_liveness(plan_dir, round_number=1, owner=round_owner)
    killed = _stub_probe_and_stop(monkeypatch)

    server._reap_managed_services(
        plan_dir.name, plan_dir, "verification_loop_exit",
    )

    assert killed == [], "the round-exit hook stopped another round's service"
    events = sm.read_service_events(plan_dir)
    mismatched = [
        e for e in events if e["event"] == "lease_owner_mismatch"
    ]
    assert len(mismatched) == 1, events
    assert mismatched[0]["expected_owner"] == round_owner, mismatched[0]


# ---------------------------------------------------------------------------
# Symmetry — the two cross-round sweeps judge a lease the same way, and
# say what they decided
# ---------------------------------------------------------------------------
#
# 2026-10-26, plan 20261023-PDT-MiniMax-Code-CLI, task repair-r1-20:
# the plan's own ``api`` service is a ``backend.server`` instance, so a
# backend booting (``startup_sweep``) and a backend going down
# (``server_shutdown``) are the *same* kind of scan over every plan in
# the plans directory — and either of them can take a live round's
# service down. The round's own ``api_test`` then answers with a bare
# "connection refused" minutes later.
#
# Two things were missing. The two sweeps judged the same ledger entry
# through two separate copies of the rule, so "the same judgment" was
# a coincidence rather than a fact about the code; and the *decision*
# was only half written down: the deferral event named the process that
# made it, while the event for the consequential half — the one that
# says a service was stopped — named nobody.


def test_both_cross_round_sweeps_judge_a_live_lease_the_same_way(
    tmp_path: Path, monkeypatch,
):
    """``startup_sweep`` and ``server_shutdown`` must reach the same
    verdict on the same ledger entry — and write down the same verdict.

    A sweep that boots and a sweep that shuts down see the same plans
    directory, so a rule that only one of them applies is a rule that
    will eventually take a live round's service down.
    """
    seen = {}
    for reason in ("startup_sweep", "server_shutdown"):
        plan_dir = tmp_path / reason
        _write_ledger(plan_dir, [_entry(lease=_foreign_lease())])
        killed = _stub_probe_and_stop(monkeypatch)

        report = sm.reap_services(plan_dir, reason=reason)

        assert killed == [], f"{reason} stopped a live round's service"
        assert report.reaped == [], reason
        events = sm.read_service_events(plan_dir)
        seen[reason] = [
            (e["event"], e.get("decision"), e.get("reaper_pid"))
            for e in events
        ]

    assert seen["startup_sweep"] == seen["server_shutdown"], seen
    assert seen["startup_sweep"] == [
        ("reap_deferred_live_round", "deferred_live_round", os.getpid())
    ], seen


def test_both_cross_round_sweeps_collect_an_orphan_the_same_way(
    tmp_path: Path, monkeypatch,
):
    """The other half of the rule, and the half that must not change: an
    orphan — no lease, or a lease whose heartbeat has aged out — is
    collected by either sweep.

    A sweep that refuses to collect anything would trade a cross-round
    kill for a service leak.
    """
    seen = {}
    for reason in ("startup_sweep", "server_shutdown"):
        plan_dir = tmp_path / reason
        _write_ledger(plan_dir, [_entry(lease=_expired_lease())])
        killed = _stub_probe_and_stop(monkeypatch)

        report = sm.reap_services(plan_dir, reason=reason)

        assert killed == [4242], reason
        assert report.reaped == ["chart"], reason
        events = sm.read_service_events(plan_dir)
        seen[reason] = [
            (e["event"], e.get("decision"), e.get("reaper_pid"))
            for e in events
        ]

    assert seen["startup_sweep"] == seen["server_shutdown"], seen
    assert seen["startup_sweep"] == [
        ("reaped", "reaped", os.getpid())
    ], seen


def test_the_collect_decision_names_the_process_that_made_it(
    tmp_path: Path, monkeypatch,
):
    """The consequential half of the record.

    The deferral event has named the process that made the decision
    since 2026-10-25; the event for the decision that actually stops a
    service named nobody. So a reader could tell "the sweep saw that
    service and left it alone" from "the sweep never saw it", but not
    **who took it down**.
    """
    _write_ledger(tmp_path, [_entry(lease=_expired_lease())])
    _stub_probe_and_stop(monkeypatch)

    sm.reap_services(tmp_path, reason="server_shutdown")

    events = sm.read_service_events(tmp_path)
    reaped = [e for e in events if e["event"] == "reaped"]
    assert len(reaped) == 1, events
    event = reaped[0]
    assert event["reaper_pid"] == os.getpid(), event
    assert event["decision"] == "reaped", event
    assert event["reason"], event


def test_an_orphan_without_a_lease_is_collected_and_recorded(
    tmp_path: Path, monkeypatch,
):
    """No lease at all: the entry is an orphan, the sweep collects it,
    and the collection is written down like every other decision."""
    _write_ledger(tmp_path, [_entry()])
    killed = _stub_probe_and_stop(monkeypatch)

    report = sm.reap_services(tmp_path, reason="startup_sweep")

    assert killed == [4242]
    assert report.reaped == ["chart"]
    events = sm.read_service_events(tmp_path)
    reaped = [e for e in events if e["event"] == "reaped"]
    assert len(reaped) == 1, events
    assert reaped[0]["decision"] == "reaped", reaped[0]
    assert reaped[0]["reaper_pid"] == os.getpid(), reaped[0]


def test_every_reap_decision_carries_reaper_pid_reason_and_decision(
    tmp_path: Path, monkeypatch,
):
    """The three fields the brief names, on every decision a sweep makes.

    A decision recorded without them is a decision nobody can act on:
    the log says *what* happened, but not *who decided* and not *which
    of the possible decisions* it was.
    """
    _write_ledger(tmp_path, [
        _entry(name="api", port=3000, lease=_foreign_lease()),
        _entry(name="chart", port=3001, lease=_expired_lease()),
    ])
    _stub_probe_and_stop(monkeypatch)

    sm.reap_services(tmp_path, reason="startup_sweep")

    events = sm.read_service_events(tmp_path)
    decisions = [
        e for e in events
        if e["event"] in {
            "reaped", "reap_deferred_live_round", "lease_owner_mismatch",
        }
    ]
    assert len(decisions) == 2, events
    for event in decisions:
        assert event["reaper_pid"] == os.getpid(), event
        assert event["reason"], event
        assert event["decision"], event
    assert {
        e["decision"] for e in decisions
    } == {"deferred_live_round", "reaped"}, decisions


def test_the_owner_mismatch_records_the_decision_it_made(
    tmp_path: Path, monkeypatch,
):
    """The round-exit path records its decision the same way the two
    cross-round sweeps do — the same three fields, the same event."""
    _write_ledger(tmp_path, [_entry(lease=_foreign_lease())])
    _stub_probe_and_stop(monkeypatch)

    sm.reap_services(tmp_path, "plan-x", reason="verification_loop_exit")

    events = sm.read_service_events(tmp_path)
    mismatched = [
        e for e in events if e["event"] == "lease_owner_mismatch"
    ]
    assert len(mismatched) == 1, events
    event = mismatched[0]
    assert event["decision"] == "left_alone_owner_mismatch", event
    assert event["reaper_pid"] == os.getpid(), event
    assert event["reason"], event


def test_the_two_sweeps_share_one_lease_judgment():
    """The rule is one named judgment, not two copies of it.

    ``startup_sweep`` and ``server_shutdown`` reach the same verdict
    because they call the same function — a copy that drifts is a sweep
    that eventually takes a live round's service down.
    """
    assert sm.lease_is_held_by_a_live_round(
        sm.ServiceLease.from_dict(_foreign_lease())
    ) is True
    assert sm.lease_is_held_by_a_live_round(
        sm.ServiceLease.from_dict(_expired_lease())
    ) is False
    # No lease at all is not a live round: an entry nobody claimed is an
    # orphan, and orphans are what a sweep exists to collect.
    assert sm.lease_is_held_by_a_live_round(None) is False


def test_the_server_reports_both_sweeps_the_same_way(
    tmp_path: Path, monkeypatch, caplog,
):
    """The shutdown hook used to throw its reports away.

    The startup sweep said what it decided (deferred, reaped) in the
    server's own log; the shutdown hook — the one that ends a live
    round's service — said nothing at all. So the decision that hurt
    was the one nobody could read in the log of the process that made
    it. Both now report through the same helper.
    """
    import logging

    import server

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    _write_ledger(plan_dir, [_entry(lease=_foreign_lease())])

    report = sm.reap_services(plan_dir, reason="server_shutdown")

    with caplog.at_level(logging.INFO, logger="server"):
        server._log_reap_reports([report], "server_shutdown")

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "server_shutdown" in m and "left" in m and "alone" in m
        for m in messages
    ), messages
# 2026-10-25 — our own leftover on the declared port is reclaimed
# ---------------------------------------------------------------------------
#
# The shape this exists for (plan 20261024-vp-quota-parked, 2026-10-24):
# the declared port was held by an instance an *earlier round of the same
# plan* had started.  That instance served another data plane, so every
# request to it answered "404 Plan not found" — and the round's effective
# declarations still pointed at the declared port, because the framework
# had relocated this round's own copy to a free port and left the
# declaration where it was.  The VPs therefore talked to the leftover.
#
# The old answer was rule 3: "never kill a process we cannot identify, so
# relocate around it".  The new answer is: identify *our own* leftovers
# and take the declared port back, so the effective port stays stable.


def _shell_decl(**overrides) -> ServiceDeclaration:
    """A declaration shaped like the ones production writes.

    A shell line: setup first (activate a virtualenv, export the data
    plane), the program last.  The running process only carries the
    program — so the *whole line* can never match it, which is exactly
    why the leftover used to look like a stranger.
    """
    base = dict(
        name="api",
        port=3000,
        start_cmd=(
            "source venv/bin/activate && export PDT_PLANS_DIR=/old/plans "
            "&& exec python -m api.server"
        ),
        cwd=".",
    )
    base.update(overrides)
    return ServiceDeclaration(**base)


def _holder_probe(port: int, pid: int, cmdline: str) -> PortProbe:
    """A probe that says "somebody is listening on *port*"."""
    return PortProbe(
        port=port, listening=True, pids=[pid], cmdlines=[cmdline],
    )


def _ledger_with_holder(
    plan_dir: Path,
    *,
    port: int,
    pid: int,
    project_dir: Path,
    plan_id: str = "20261024-vp-quota-parked",
    owner_token: str = "",
    start_cmd: str = (
        "source venv/bin/activate && export PDT_PLANS_DIR=/old/plans "
        "&& exec python -m api.server"
    ),
) -> None:
    """Write the ledger an earlier round of this plan would have left.

    The entry carries the *declared* start command, the way production
    writes it — so the data plane the leftover was serving is readable
    from the ledger.

    The ledger is written **directly**, not through ``record_runtimes``:
    this fixture is a leftover of a round that is *over*, and a round
    that is over leaves no live pin behind (a pin says "this process is
    in use right now").  Writing it through ``record_runtimes`` would
    pin the very process these tests are about to reclaim.
    """
    runtime = sm.ServiceRuntime(
        name="api", port=port, pid=pid, pgid=pid,
        start_cmd=start_cmd, cwd=".",
        origin="spawned", ready=True, owner_token=owner_token,
    )
    _write_ledger(plan_dir, [runtime.to_dict()], project_dir=project_dir)


def _stub_reclaim_spy(monkeypatch) -> tuple:
    """Record the stops and the starts ``ensure_services`` performs.

    Returns ``(stopped, started)`` — the pids that were signalled and the
    ports this round's own copy was started on.
    """
    stopped: list = []
    started: list = []

    def _fake_stop(runtime, decl=None, **kwargs):
        stopped.append(runtime.pid)
        return {
            "name": runtime.name, "port": runtime.port, "killed": [],
            "signalled": [f"pid {runtime.pid}"], "port_free": True,
            "detail": "stub",
        }

    def _fake_start(decl, project_dir, timeout_seconds=None):
        started.append(decl.port)
        return sm.ServiceRuntime(
            name=decl.name, port=decl.port, pid=5151, pgid=5151,
            start_cmd=decl.start_cmd, cwd=decl.cwd,
            origin="spawned", ready=True, detail="stub",
        )

    monkeypatch.setattr(sm, "stop_service", _fake_stop)
    monkeypatch.setattr(sm, "start_service", _fake_start)
    return stopped, started


def test_our_own_leftover_is_reclaimed_instead_of_relocated(tmp_path, monkeypatch):
    """The declared port comes back to us — the round does not move.

    The ledger of this plan says the holder of the port is a process we
    started in an earlier round.  It is ours, so it is ours to stop, and
    this round's copy takes the *declared* port: the effective
    declarations the VPs read stay valid.
    """
    project = tmp_path / "project"
    project.mkdir()
    plan_dir = tmp_path / "plans" / "20261024-vp-quota-parked"
    plan_dir.mkdir(parents=True)
    _ledger_with_holder(
        plan_dir, port=3000, pid=4242, project_dir=project,
    )

    decl = _shell_decl()
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _holder_probe(3000, 4242, "/usr/bin/python3 -m api.server"),
    )
    stopped, started = _stub_reclaim_spy(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

    result = sm.ensure_services(
        project, {"api": decl}, plan_dir=plan_dir, plan_id=plan_dir.name,
    )

    assert stopped == [4242], (
        f"our own leftover must be stopped; stopped {stopped!r}"
    )
    assert started == [3000], (
        f"this round's copy must take the DECLARED port, so the effective "
        f"declarations stay valid; started on {started!r}"
    )
    runtime = result.runtimes["api"]
    assert runtime.port == 3000
    assert runtime.declared_port == 3000
    assert runtime.reclaimed is True, (
        f"the reclaim must be recorded on the runtime; got {runtime.to_dict()!r}"
    )
    assert runtime.reclaim_reason, "a reclaim without a reason is not an audit trail"
    assert runtime.ready
    assert result.blocked_ports == []


def test_a_leftover_of_another_workspace_is_relocated_not_reclaimed(
    tmp_path, monkeypatch,
):
    """Another workspace's process is not ours to stop — rule 3 stands."""
    project = tmp_path / "project"
    project.mkdir()
    other_workspace = tmp_path / "other-project"
    other_workspace.mkdir()
    plan_dir = tmp_path / "plans" / "20261024-vp-quota-parked"
    plan_dir.mkdir(parents=True)
    _ledger_with_holder(
        plan_dir, port=3000, pid=4242, project_dir=other_workspace,
    )

    decl = _shell_decl()
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _holder_probe(3000, 4242, "/usr/bin/python3 -m api.server"),
    )
    stopped, started = _stub_reclaim_spy(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

    result = sm.ensure_services(
        project, {"api": decl}, plan_dir=plan_dir, plan_id=plan_dir.name,
    )

    assert stopped == [], "a process of another workspace must never be signalled"
    assert started == [38921], "and the round gets out of its way instead"
    runtime = result.runtimes["api"]
    assert runtime.reclaimed is False
    assert runtime.port == 38921
    assert runtime.declared_port == 3000


def test_a_service_a_live_round_still_owns_is_not_reclaimed(tmp_path, monkeypatch):
    """A running round's service is not a leftover — it is in use."""
    project = tmp_path / "project"
    project.mkdir()
    plan_dir = tmp_path / "plans" / "20261024-vp-quota-parked"
    plan_dir.mkdir(parents=True)
    # A round that is running right now: its owner is this process, so it
    # is alive.
    sm.register_service_owner(plan_dir, "run-live", current=True)
    _ledger_with_holder(
        plan_dir, port=3000, pid=4242, project_dir=project,
        owner_token="run-live",
    )

    decl = _shell_decl()
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _holder_probe(3000, 4242, "/usr/bin/python3 -m api.server"),
    )
    stopped, started = _stub_reclaim_spy(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

    result = sm.ensure_services(
        project, {"api": decl}, plan_dir=plan_dir, plan_id=plan_dir.name,
    )

    assert stopped == [], (
        f"a service a live round owns must not be stopped; stopped {stopped!r}"
    )
    assert started == [38921]
    assert result.runtimes["api"].reclaimed is False


def test_a_leftover_of_our_own_program_in_our_workspace_is_reclaimed(
    tmp_path, monkeypatch,
):
    """No ledger, but the shape still says "ours".

    The holder runs the program our declaration starts, out of our own
    workspace.  That is a leftover of this workspace — the round needs
    the declared port more than the leftover does.
    """
    project = tmp_path / "project"
    project.mkdir()
    plan_dir = tmp_path / "plans" / "20261024-vp-quota-parked"
    plan_dir.mkdir(parents=True)

    decl = _shell_decl()
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _holder_probe(3000, 4242, "/usr/bin/python3 -m api.server"),
    )
    monkeypatch.setattr(sm, "_process_cwd", lambda pid: str(project))
    stopped, started = _stub_reclaim_spy(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

    result = sm.ensure_services(
        project, {"api": decl}, plan_dir=plan_dir, plan_id=plan_dir.name,
    )

    assert stopped == [4242], (
        f"a leftover of our own program in our own workspace must be "
        f"stopped; stopped {stopped!r}"
    )
    assert started == [3000], "and the declared port must come back to us"
    assert result.runtimes["api"].reclaimed is True


def test_a_stranger_on_the_declared_port_is_still_relocated(tmp_path, monkeypatch):
    """The safety rule is untouched: a stranger is never signalled."""
    project = tmp_path / "project"
    project.mkdir()
    plan_dir = tmp_path / "plans" / "20261024-vp-quota-parked"
    plan_dir.mkdir(parents=True)

    decl = _shell_decl()
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _holder_probe(
            3000, 4242, "/usr/bin/postgres -D /var/db",
        ),
    )
    monkeypatch.setattr(sm, "_process_cwd", lambda pid: str(project))
    stopped, started = _stub_reclaim_spy(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

    result = sm.ensure_services(
        project, {"api": decl}, plan_dir=plan_dir, plan_id=plan_dir.name,
    )

    assert stopped == [], "a stranger must never be signalled"
    assert started == [38921], "the round relocates around it, as before"
    runtime = result.runtimes["api"]
    assert runtime.reclaimed is False
    assert runtime.port == 38921


def test_the_reclaim_reason_names_the_data_plane_the_leftover_served(
    tmp_path, monkeypatch,
):
    """The reason says *why* the leftover was in the way.

    A leftover that serves another plans dir is the whole incident: it
    cannot see this plan's fixture, so every request to it answers
    "404 Plan not found".  The reason has to name that, because it is
    the fact that made the reclaim necessary.
    """
    project = tmp_path / "project"
    project.mkdir()
    plan_dir = tmp_path / "plans" / "20261024-vp-quota-parked"
    plan_dir.mkdir(parents=True)
    _ledger_with_holder(
        plan_dir, port=3000, pid=4242, project_dir=project,
    )

    decl = _shell_decl(
        start_cmd=(
            "source venv/bin/activate && export PDT_PLANS_DIR=/new/plans "
            "&& exec python -m api.server"
        ),
    )
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _holder_probe(3000, 4242, "/usr/bin/python3 -m api.server"),
    )
    _stub_reclaim_spy(monkeypatch)

    result = sm.ensure_services(
        project, {"api": decl}, plan_dir=plan_dir, plan_id=plan_dir.name,
    )

    runtime = result.runtimes["api"]
    assert "reclaimed" in runtime.reclaim_reason
    assert "PDT_PLANS_DIR" in runtime.reclaim_reason, (
        f"the reason must name the data plane the leftover was serving: "
        f"{runtime.reclaim_reason!r}"
    )
    assert "/old/plans" in runtime.reclaim_reason
    assert "/new/plans" in runtime.reclaim_reason
    assert runtime.reclaim_reason in runtime.detail, (
        f"the reason must reach the detail the operator reads: "
        f"{runtime.detail!r}"
    )


def test_the_reclaimed_instance_is_ours_to_reap(tmp_path, monkeypatch):
    """A reclaimed instance is spawned by us — the ledger must claim it."""
    project = tmp_path / "project"
    project.mkdir()
    plan_dir = tmp_path / "plans" / "20261024-vp-quota-parked"
    plan_dir.mkdir(parents=True)
    _ledger_with_holder(
        plan_dir, port=3000, pid=4242, project_dir=project,
    )

    decl = _shell_decl()
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _holder_probe(3000, 4242, "/usr/bin/python3 -m api.server"),
    )
    _stub_reclaim_spy(monkeypatch)

    result = sm.ensure_services(
        project, {"api": decl}, plan_dir=plan_dir, plan_id=plan_dir.name,
    )

    runtime = result.runtimes["api"]
    assert runtime.spawned_by_ac, (
        f"the reclaimed instance was started by this round, so the ledger "
        f"has to claim it: {runtime.to_dict()!r}"
    )
    assert runtime.to_dict()["reclaimed"] is True
    assert runtime.to_dict()["reclaim_reason"]


def test_a_live_rounds_service_is_not_reclaimed_even_when_it_looks_like_ours(
    tmp_path, monkeypatch,
):
    """A running round's service is in use — the shape must not override it.

    The holder here looks exactly like a leftover: it runs our program,
    out of our workspace, on a port our ledger records.  But the ledger
    says a round that is **running right now** owns it, so it is not a
    leftover — it is a service another round is using.  The verdict the
    ledger gives has to hold: the weaker "same program, same workspace"
    shape must not talk its way past it, because that is how a running
    round loses its api server.
    """
    project = tmp_path / "project"
    project.mkdir()
    plan_dir = tmp_path / "plans" / "20261024-vp-quota-parked"
    plan_dir.mkdir(parents=True)
    sm.register_service_owner(plan_dir, "run-live", current=True)
    _ledger_with_holder(
        plan_dir, port=3000, pid=4242, project_dir=project,
        owner_token="run-live",
    )

    decl = _shell_decl()
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _holder_probe(3000, 4242, "/usr/bin/python3 -m api.server"),
    )
    # The holder's cwd is our workspace — the shape a leftover has.
    monkeypatch.setattr(sm, "_process_cwd", lambda pid: str(project))
    stopped, started = _stub_reclaim_spy(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

    result = sm.ensure_services(
        project, {"api": decl}, plan_dir=plan_dir, plan_id=plan_dir.name,
    )

    assert stopped == [], (
        f"a service a live round owns must not be signalled, whatever it "
        f"looks like; stopped {stopped!r}"
    )
    assert started == [38921], (
        f"the round gets out of its way instead; started on {started!r}"
    )
    assert result.runtimes["api"].reclaimed is False


def _write_round_pin(
    plan_dir: Path, *, port: int, pid: int, writer_pid: int,
    expires_at: Optional[float] = None,
) -> None:
    """Write the pin file a **live** round leaves behind.

    The shape is the one production writes: the pin names the process,
    the port it holds, and the process that wrote the pin — the witness
    that survives an empty ``round_token``.
    """
    pins = {
        "updated_at": "",
        "pins": [{
            "name": "api",
            "pid": pid,
            "pgid": None,
            "boot_id": str(pid),
            "port": port,
            "declared_port": port,
            "round_token": "",
            "writer_pid": writer_pid,
            "created_at": time.time() - 1.0,
            "expires_at": (
                time.time() + 3600.0 if expires_at is None else expires_at
            ),
        }],
    }
    (Path(plan_dir) / ".round_pins.json").write_text(
        json.dumps(pins), encoding="utf-8",
    )


def test_a_live_rounds_pin_shields_the_holder_from_the_reclaim(
    tmp_path, monkeypatch,
):
    """A live round's pin protects the holder — the reclaim must not fire.

    The shape is the leftover's: our own program, out of our own
    workspace, on a port we declared, and **no ledger entry** to say it
    is ours.  The workspace fallback answers, and the reclaim is about
    to signal it.

    But a live round has **pinned** that holder, and the pin is the
    strongest witness there is — it names the process itself.  A
    running round that loses its api service between two VPs is the
    2026-10-25 incident, so the reclaim is vetoed: nothing is
    signalled, the holder survives, and this round gets out of the way
    onto a free port.

    The veto is asked at the **action** — the last gate before the
    signal — so it covers every kind of evidence, not only the ones
    that happen to remember to ask the ledger.

    Three cases are pinned here:

    * this plan's own pin file holds the pin;
    * **another** plan's does — a round of a different plan is using
      the port just as much as one of ours does;
    * a pin that has **expired** protects nobody, and the reclaim goes
      through as it always did.  Without that case the veto would be a
      blanket "never reclaim", and a real leftover would live for good.
    """
    project = tmp_path / "project"
    project.mkdir()
    decl = _shell_decl()

    # A **real** holder: our own program, out of our own workspace,
    # holding the declared port.  It has to be a live process — a pin
    # that names a process that is gone protects nothing.
    package = project / "api"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "server.py").write_text(
        "import time\n\ntime.sleep(120)\n", encoding="utf-8",
    )
    holder = subprocess.Popen(
        [sys.executable, "-m", "api.server"],
        cwd=str(project),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        monkeypatch.setattr(
            sm, "probe_port",
            lambda p: _holder_probe(
                decl.port, holder.pid, "/usr/bin/python3 -m api.server",
            ),
        )
        # The holder's cwd is our workspace — the shape a leftover has.
        monkeypatch.setattr(sm, "_process_cwd", lambda pid: str(project))
        monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

        # --- 1. this plan's own pin -------------------------------------
        own_tree = tmp_path / "tree-own"
        own_plan = own_tree / "20261024-vp-quota-parked"
        own_plan.mkdir(parents=True)
        _write_round_pin(
            own_plan, port=decl.port, pid=holder.pid, writer_pid=os.getpid(),
        )
        monkeypatch.setattr(sm, "_plans_tree", lambda: own_tree)
        stopped, started = _stub_reclaim_spy(monkeypatch)

        result = sm.ensure_services(
            project, {"api": decl}, plan_dir=own_plan, plan_id=own_plan.name,
        )

        assert stopped == [], (
            f"a holder a live round has pinned must not be signalled; "
            f"stopped {stopped!r}"
        )
        assert holder.poll() is None, (
            "the holder must survive: a running round is using it"
        )
        assert started == [38921], (
            f"the round gets out of the way instead; started on {started!r}"
        )
        assert result.runtimes["api"].reclaimed is False
        assert result.runtimes["api"].port == 38921

        # --- 2. another plan's pin --------------------------------------
        cross_tree = tmp_path / "tree-cross"
        cross_plan = cross_tree / "20261103-other-round"
        cross_plan.mkdir(parents=True)
        _write_round_pin(
            cross_plan, port=decl.port, pid=holder.pid,
            writer_pid=os.getpid(),
        )
        this_plan = cross_tree / "20261024-vp-quota-parked"
        this_plan.mkdir(parents=True)
        monkeypatch.setattr(sm, "_plans_tree", lambda: cross_tree)
        stopped, started = _stub_reclaim_spy(monkeypatch)

        result = sm.ensure_services(
            project, {"api": decl},
            plan_dir=this_plan, plan_id=this_plan.name,
        )

        assert stopped == [], (
            f"another plan's live round is using the port just as much; "
            f"stopped {stopped!r}"
        )
        assert holder.poll() is None, "the holder must survive"
        assert started == [38921], started
        assert result.runtimes["api"].reclaimed is False

        # --- 3. an expired pin protects nobody --------------------------
        _write_round_pin(
            cross_plan, port=decl.port, pid=holder.pid,
            writer_pid=os.getpid(), expires_at=time.time() - 1.0,
        )
        stopped, started = _stub_reclaim_spy(monkeypatch)

        result = sm.ensure_services(
            project, {"api": decl},
            plan_dir=this_plan, plan_id=this_plan.name,
        )

        assert stopped == [holder.pid], (
            f"an expired pin protects nobody: the holder is a leftover "
            f"again and has to be reclaimed; stopped {stopped!r}"
        )
        assert started == [decl.port], (
            f"the declared port comes back to us; started on {started!r}"
        )
        assert result.runtimes["api"].reclaimed is True
    finally:
        _force_cleanup(holder.pid)


# ---------------------------------------------------------------------------
# The declared service stays healthy until the last VP (2026-10-25, repair-r1-22)
# ---------------------------------------------------------------------------
#
# The 2026-10-24 production round started the plan's ``api`` service and
# then had twelve ``api_test`` VPs fail with a connection refusal --
# against an address the round had never verified.  The address was
# re-derived from the runtime map every time the plan was resolved, and
# the map is a *record*: anything that merges into it may rewrite it.
#
# So the round now binds every service to the instance its own
# ``ensure`` produced, and each VP's request is built from that
# instance.  This is the end-to-end version of that contract, with a
# **real** service: the round brings up an HTTP server, the runtime map
# is then rewritten to an address the round never verified, and three
# ``api_test`` VPs are dispatched.  The VPs must reach the instance the
# ``ensure`` produced -- before the fix they followed the map to the
# foreign port and every one of them failed with a connection refusal --
# and the service must still be serving when the last VP is done.


@pytest.mark.timeout(300)
def test_declared_service_stays_healthy_until_the_last_vp(tmp_path: Path):
    """The service the round ensured serves every VP, and is still up
    after the last one."""
    import sys as _sys

    from verification_agent import VerificationAgent

    port = _free_port()
    script = (
        "import http.server,socketserver;"
        f"socketserver.TCPServer(('127.0.0.1',{port}),"
        "http.server.SimpleHTTPRequestHandler).serve_forever()"
    )
    decl = ServiceDeclaration(
        name="api",
        port=port,
        start_cmd=f"{shlex.quote(_sys.executable)} -c {shlex.quote(script)}",
        cwd=".",
        health_url=f"http://127.0.0.1:{port}/",
        ready_timeout_seconds=READY_TIMEOUT_SECONDS,
    )

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=None,
    )
    agent._service_declarations = {"api": decl}
    agent.start_verification_round(1)

    runtime = None
    try:
        runtime_map = agent._preflight_declared_services({"services": []})
        runtime = runtime_map.runtimes["api"]
        assert runtime.ready is True, runtime.detail
        assert runtime.port == port

        # The map is a **record** of what the ensure found; anything that
        # merges into it may rewrite it.  The address the VPs are
        # dispatched to must not follow it.
        foreign_port = _free_port()
        agent._service_runtime_map.runtimes["api"] = sm.ServiceRuntime(
            name="api",
            port=foreign_port,
            declared_port=port,
            pid=999,
            pgid=999,
            start_epoch=1.0,
            start_cmd=decl.start_cmd,
            cwd=".",
            origin="spawned",
            ready=True,
        )

        plan = {
            "verification_points": [
                {
                    "id": f"VP-{index:03d}",
                    "verification_method": "api_test",
                    "uses_services": ["api"],
                    "request": {"method": "GET", "url": "{{svc.api.url}}/"},
                    "assertions": [{"status": 200}],
                }
                for index in (1, 2, 3)
            ]
        }
        resolved = agent._resolve_service_placeholders(plan)

        for vp in resolved["verification_points"]:
            verdict = agent._run_api_test_vp(vp)
            assert verdict["status"] == "PASSED", verdict
            artifact = json.loads(
                (
                    plan_dir / "vp_artifacts" / vp["id"] / "api_response.json"
                ).read_text(encoding="utf-8"),
            )
            assert artifact["request"]["url"] == f"http://127.0.0.1:{port}/"

        # The service that served them is still up, and it is still the
        # one the round is bound to.
        assert sm.probe_port(port).listening is True
        assert agent._service_bindings["api"].port == port
    finally:
        if runtime is not None and runtime.pid:
            _force_cleanup(runtime.pid)


# ---------------------------------------------------------------------------
# Round pins (2026-10-25, repair-r1-23)
# ---------------------------------------------------------------------------
#
# 2026-10-25, production: the plan's api service came up at 21:54:08
# (pid 585, port 58396) and was SIGTERMed at 21:54:11 — three seconds
# later, by a sweep that did not know a round was running.  The ledger
# entry named the process, but its ``owner_token`` was **empty**, so the
# sweep read the entry as an orphan: "nobody claims it" is what a
# crashed round looks like too.
#
# A **pin** is that fact written the other way round.  The round pins the
# processes it is using (pid, pgid, boot id, port); the pin expires on
# its own; and it does not need an owner token to be effective — which is
# the whole point, because the empty token is exactly what let the sweep
# through.  A reap reads the pins before it decides to kill.
#
# The pin file is a sibling of the ledger and of the owner registry, so
# the two module instances (the project's copy of ``service_manager`` and
# the harness' one) share it the same way: through the disk.


def _pin(
    pid: int = 4242,
    port: int = 3000,
    *,
    round_token: str = "",
    writer_pid: Optional[int] = None,
    ttl: float = 3600.0,
    name: str = "api",
) -> dict:
    """One pin, in the shape a round writes it."""
    now = time.time()
    return {
        "name": name,
        "pid": pid,
        "pgid": pid,
        "boot_id": f"{pid}@{int(now)}",
        "port": port,
        "declared_port": port,
        "round_token": round_token,
        "writer_pid": os.getpid() if writer_pid is None else writer_pid,
        "created_at": now,
        "expires_at": now + ttl,
    }


def _write_pins(plan_dir: Path, pins: list) -> None:
    """Write the pin file the way a round does."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / ".round_pins.json").write_text(
        json.dumps({"updated_at": "2026-10-25T00:00:00", "pins": pins}),
        encoding="utf-8",
    )


def _pinned_runtime(pid: int = 4242, port: int = 3000) -> "sm.ServiceRuntime":
    """A runtime as the round sees it: started by us, and ready."""
    return sm.ServiceRuntime(
        name="api", port=port, pid=pid, pgid=pid, start_epoch=1.0,
        origin="spawned", ready=True,
    )


def _alive_process(monkeypatch, *pids) -> None:
    """Say which pids are live processes.

    The pids in these tests are made up (4242, 900 …), so a test that
    means "a live round is using this process" has to say so: a pin
    protects a *process*, and there is nothing to protect when the
    process is gone.  This process (the one that writes the pin) is
    always alive — it is the round's own process.
    """
    alive = {int(p) for p in pids} | {os.getpid()}
    monkeypatch.setattr(sm, "_pid_alive", lambda pid: int(pid) in alive)


def test_own_stale_holder_is_reclaimed_on_the_declared_port(tmp_path, monkeypatch):
    """Our own leftover comes back to us — a *live* one does not.

    The declared port is what the VPs' effective declarations point at,
    so a leftover of our own has to be taken back (rule 3) rather than
    relocated around: the leftover served another data plane, so every
    request to it answered "404 Plan not found".

    "Stale" is what the round pin decides.  A holder a **live** round
    has pinned is in use, not a leftover — stopping it is how a running
    round loses its api server between two VPs (2026-10-25, repair-r1-23).
    """
    project = tmp_path / "project"
    project.mkdir()
    decl = _shell_decl()

    # --- the stale leftover -------------------------------------------
    plan_dir = tmp_path / "plans" / "20261024-vp-quota-parked"
    plan_dir.mkdir(parents=True)
    _ledger_with_holder(
        plan_dir, port=3000, pid=4242, project_dir=project,
    )
    # The round that started it is long over: its pin has expired.
    _write_pins(plan_dir, [_pin(pid=4242, port=3000, ttl=-1.0)])

    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _holder_probe(3000, 4242, "/usr/bin/python3 -m api.server"),
    )
    stopped, started = _stub_reclaim_spy(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)

    result = sm.ensure_services(
        project, {"api": decl}, plan_dir=plan_dir, plan_id=plan_dir.name,
    )

    assert stopped == [4242], (
        f"a stale leftover of ours must be stopped; stopped {stopped!r}"
    )
    assert started == [3000], (
        f"this round's copy must take the DECLARED port, so the effective "
        f"declarations stay valid; started on {started!r}"
    )
    assert result.runtimes["api"].reclaimed is True

    # --- the holder a live round is using ------------------------------
    # The same leftover, but a live round has pinned it.  The ledger
    # entry carries no owner token — that is the production shape — so
    # the pin is the only thing that says "this one is in use".
    live_dir = tmp_path / "plans" / "20261024-vp-quota-live"
    live_dir.mkdir(parents=True)
    _ledger_with_holder(
        live_dir, port=3000, pid=4242, project_dir=project,
    )
    live_token = "run-live"
    sm.register_service_owner(live_dir, live_token, current=True)
    _write_pins(
        live_dir, [_pin(pid=4242, port=3000, round_token=live_token)],
    )
    # The pinned process is running: a pin protects a live process.
    _alive_process(monkeypatch, 4242)

    stopped, started = _stub_reclaim_spy(monkeypatch)

    live_result = sm.ensure_services(
        project, {"api": decl}, plan_dir=live_dir, plan_id=live_dir.name,
    )

    assert stopped == [], (
        f"a service a live round has pinned is in use, not a leftover; "
        f"stopped {stopped!r}"
    )
    assert started == [38921], "the round gets out of its way instead"
    assert live_result.runtimes["api"].reclaimed is False


def test_reap_skips_pinned_pid(tmp_path, monkeypatch):
    """The production shape: the ledger has no owner, the pin has the round.

    The 2026-10-25 sweep found the ledger entry with an empty
    ``owner_token`` and read it as an orphan.  The pin is the answer to
    that: it names the process, and it does not need a token.
    """
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    _write_ledger(plan_dir, [_entry(pid=4242, pgid=4242, owner_token="")])
    # The round that is using the service pins it.  The pin was written
    # by a process that is still alive, so the pin holds.
    sm.pin_services_for_round(
        plan_dir, "", [_pinned_runtime()], ttl_sec=600,
    )
    _alive_process(monkeypatch, 4242)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stopped.append(1) or {"port_free": True, "detail": ""},
    )

    report = sm.reap_services(plan_dir, "plan-x")

    assert stopped == [], (
        "a pinned service was stopped — the round that is using it would "
        "lose it between two VPs (2026-10-25: pid 585, 3s after ready)"
    )
    assert report.reaped == []
    assert report.reap_skipped_pinned, report.to_dict()
    assert report.skipped[0]["reason"] == "reap_skipped_pinned"
    # The entry stays in the ledger: the round that owns it reaps it.
    assert sm.read_ledger(plan_dir)["services"]


def test_startup_sweep_respects_live_pin(tmp_path, monkeypatch, plans_root_lock):
    """The tree-wide sweep reads the pins before it kills anything."""
    plans_dir = tmp_path / "plans"
    plan_dir = plans_dir / "plan-x"
    plan_dir.mkdir(parents=True)
    _write_ledger(plan_dir, [_entry(pid=4242, pgid=4242, owner_token="")])
    sm.pin_services_for_round(
        plan_dir, "", [_pinned_runtime()], ttl_sec=600,
    )
    _alive_process(monkeypatch, 4242)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stopped.append(1) or {"port_free": True, "detail": ""},
    )

    plans_root_lock(plans_dir)

    reports = sm.reap_all_plans(plans_dir, reason="startup_sweep")

    assert len(reports) == 1, reports
    assert stopped == [], "the startup sweep stopped a pinned service"
    assert reports[0].reaped == []
    assert reports[0].reap_skipped_pinned, reports[0].to_dict()


def test_pin_expiry_allows_reclaim(tmp_path, monkeypatch):
    """An expired pin protects nothing — the orphan is reaped."""
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    _write_ledger(plan_dir, [_entry(pid=4242, pgid=4242, owner_token="")])
    sm.pin_services_for_round(
        plan_dir, "", [_pinned_runtime()], ttl_sec=0.0,
    )
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []

    def _fake_stop(runtime, *args, **kwargs):
        stopped.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(plan_dir, "plan-x")

    assert stopped == [4242], (
        "an expired pin must not keep a service alive for ever"
    )
    assert report.reaped == ["chart"]
    assert report.reap_skipped_pinned == []


def test_pin_removed_after_round_exit(tmp_path, monkeypatch):
    """The round's own exit reap stops its service — and drops its pin."""
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    token = _register_live_owner(plan_dir)
    _write_ledger(plan_dir, [_entry(pid=4242, pgid=4242, owner_token=token)])
    sm.pin_services_for_round(
        plan_dir, token, [_pinned_runtime()], ttl_sec=600,
    )
    assert sm.round_pins_path(plan_dir).exists()
    _alive_process(monkeypatch, 4242)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []
    monkeypatch.setattr(
        sm, "stop_service",
        lambda *a, **k: stopped.append(1) or {"port_free": True, "detail": ""},
    )

    report = sm.reap_services(plan_dir, "plan-x", owner_token=token)

    assert report.reaped == ["chart"]
    assert not sm.round_pins_path(plan_dir).exists(), (
        "the round is over — its pin must not keep the service alive"
    )


def test_a_stale_pin_does_not_shield_the_next_rounds_service(
    tmp_path, monkeypatch,
):
    """The pin of the round before must not shield the next round.

    The rounds of one plan share one plan directory, so the pin of the
    round before is still in the file when the next round starts.
    Matched by *port* it would look like a shield, and the new round's
    service would survive its own exit reap — the service would outlive
    the round that started it.

    The pid is the stronger witness: it names the process, the port
    only the socket.  So the pin that names the ledger's process wins,
    and the one that only shares the port does not.
    """
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    _write_ledger(plan_dir, [_entry(pid=900, pgid=900, owner_token="run-2")])
    _write_pins(plan_dir, [
        # The round before: its writer is still alive, so its pin is in
        # force — but it names a process of its own.
        _pin(pid=4242, port=3000, round_token=""),
        # This round's own pin: the process the ledger names.
        _pin(pid=900, port=3000, round_token="run-2"),
    ])
    _alive_process(monkeypatch, 4242, 900)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []

    def _fake_stop(runtime, *args, **kwargs):
        stopped.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(plan_dir, "plan-x", owner_token="run-2")

    assert stopped == [900], (
        "the round's own service must be reaped by the round's own exit "
        f"reap; stopped {stopped!r}"
    )
    assert report.reaped == ["chart"]
    assert report.reap_skipped_pinned == []


def test_a_pin_whose_process_is_gone_protects_nothing(
    tmp_path, monkeypatch,
):
    """A pin protects a *process* — when that process is gone, it is spent.

    The pin of a round that died can outlive the round (its writer is
    the backend, which lives on).  A spent pin must not go on shielding
    whatever lands on the port next.
    """
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    _write_ledger(plan_dir, [_entry(pid=4242, pgid=4242, owner_token="")])
    sm.pin_services_for_round(
        plan_dir, "", [_pinned_runtime()], ttl_sec=600,
    )
    # The pinned process is gone; the process that wrote the pin (this
    # one) is not.
    _alive_process(monkeypatch)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []

    def _fake_stop(runtime, *args, **kwargs):
        stopped.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(plan_dir, "plan-x")

    assert stopped == [4242], (
        "a pin of a process that is gone protects nothing; "
        f"stopped {stopped!r}"
    )
    assert report.reaped == ["chart"]
    assert report.reap_skipped_pinned == []
    assert not sm.round_pins_path(plan_dir).exists(), (
        "a spent pin must be dropped, not left to shield the next round"
    )


def test_a_pin_on_the_declared_port_does_not_cover_a_relocated_service(
    tmp_path, monkeypatch,
):
    """A pin protects a *process* — the declared port is not it.

    A round that had to relocate serves somewhere else.  The pin of the
    round that holds the declared port says nothing about the relocated
    one, and it must not shield it: the relocated service would outlive
    the round that started it.
    """
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    _write_ledger(plan_dir, [_entry(
        port=38921, pid=900, pgid=900, owner_token="",
        declared_port=3000,
    )])
    # The round that holds the declared port.
    _write_pins(plan_dir, [_pin(pid=585, port=3000, round_token="")])
    _alive_process(monkeypatch, 585, 900)
    monkeypatch.setattr(sm, "_process_start_epoch", lambda pid: 1.0)
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: pid)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["npx next dev -p 3000"], start_epoch=1.0),
    )
    stopped = []

    def _fake_stop(runtime, *args, **kwargs):
        stopped.append(runtime.pid)
        return {"port_free": True, "detail": "stopped"}

    monkeypatch.setattr(sm, "stop_service", _fake_stop)

    report = sm.reap_services(plan_dir, "plan-x")

    assert stopped == [900], (
        "the pin of another round does not shield the service that was "
        f"relocated; stopped {stopped!r}"
    )
    assert report.reaped == ["chart"]
    assert report.reap_skipped_pinned == []


# ---------------------------------------------------------------------------
# A relocation that could not place the service (2026-10-25, repair-r1-29)
# ---------------------------------------------------------------------------
#
# The production round asked a port (51725) that nothing had ever
# listened on.  The address had come from somewhere, and the round's
# own record did not say where: when a relocation gives up, the runtime
# it hands back still carries the **declared** port and only says
# ``origin="failed"`` in prose.  A downstream reader that asks "is it
# ready?" and does not read the prose has an address in its hand.
#
# So the failure is now **explicit** — a field, not a sentence — and
# every port the relocation tried is written into the address event
# stream, so "where did this port come from" is answerable from the
# file even for the ports that did not work.


def _stub_failed_start(monkeypatch, *, pid=None):
    """A ``start_service`` that never becomes ready."""

    def _fake(decl, project_dir, timeout_seconds=None):
        return sm.ServiceRuntime(
            name=decl.name, port=decl.port, pid=pid, ready=False,
            start_cmd=decl.start_cmd, detail="never became ready",
        )

    monkeypatch.setattr(sm, "start_service", _fake)


def test_a_failed_relocation_is_explicitly_unusable(project, monkeypatch):
    """The runtime says "no address" in a field, not only in prose.

    ``ready=False`` says "the service did not come up".  ``unusable``
    says something stronger: the port this record names is **not an
    address at all** — it is the declared port, and somebody else holds
    it.  The two are different facts, and only the second one may not
    be used as a fallback.
    """
    _stub_failed_start(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)
    monkeypatch.setattr(sm, "stop_service", lambda *a, **k: {"port_free": True})
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres"], start_epoch=1e12),
    )

    result = sm.ensure_services(project, {"chart": _decl()})

    runtime = result.runtimes["chart"]
    assert runtime.ready is False
    assert runtime.origin == "failed"
    assert runtime.unusable is True, (
        "a relocation that could not place the service must say so in a "
        "field; the port it names is somebody else's"
    )
    assert runtime.failure_reason, "the unusable runtime must say why"
    assert "relocating failed" in runtime.failure_reason
    assert runtime.usable is False


def test_a_relocated_service_is_usable(project, monkeypatch):
    """The other half of the same contract: a service that did come up
    is usable, and says so."""
    _stub_start(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres"], start_epoch=1e12),
    )

    result = sm.ensure_services(project, {"chart": _decl()})

    runtime = result.runtimes["chart"]
    assert runtime.ready is True
    assert runtime.unusable is False
    assert runtime.usable is True


def test_a_failed_relocation_still_blocks_the_declared_port(project, monkeypatch):
    """The declared port stays blocked.

    Somebody else holds it, so it is the one port a VP must never be
    sent to.  Marking the runtime unusable must not unblock it.
    """
    _stub_failed_start(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: 38921)
    monkeypatch.setattr(sm, "stop_service", lambda *a, **k: {"port_free": True})
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres"], start_epoch=1e12),
    )

    result = sm.ensure_services(project, {"chart": _decl()})

    assert result.blocked_ports == [3000], (
        "the port the stranger holds must stay blocked"
    )


def test_every_candidate_port_a_relocation_tried_is_recorded(
    project, tmp_path, monkeypatch,
):
    """Every port the relocation tried is in the address event stream.

    The chain that produced an address has to be reconstructible from
    the file alone — including the candidates that did **not** work,
    because those are the ports somebody will later ask about.
    """
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir()
    ports = iter([38921, 38922, 38923])
    _stub_failed_start(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: next(ports))
    monkeypatch.setattr(sm, "stop_service", lambda *a, **k: {"port_free": True})
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres"], start_epoch=1e12),
    )

    runtime_map = sm.ensure_services(
        project, {"chart": _decl()}, plan_dir=plan_dir, plan_id="plan-x",
    )
    sm.record_runtimes(
        plan_dir, "plan-x", runtime_map, project_dir=project,
    )

    attempts = [
        e for e in sm.read_address_events(plan_dir)
        if e.get("event") == "relocate_attempt"
    ]
    assert [e["new_port"] for e in attempts] == [38921, 38922, 38923], (
        "every candidate port must be in the stream; got "
        f"{[e.get('new_port') for e in attempts]!r}"
    )
    for event in attempts:
        assert event["declared_port"] == 3000, (
            "a candidate event must name the port it moved away from"
        )
    assert runtime_map.runtimes["chart"].candidate_ports == [
        38921, 38922, 38923,
    ]


def test_the_failure_reason_names_the_candidate_ports(project, monkeypatch):
    """The reason the relocation failed lists the ports it tried.

    The runtime's own record is what an operator reads when the round
    says "the service could not be placed"; the ports it tried belong
    in that sentence.
    """
    ports = iter([38921, 38922, 38923])
    _stub_failed_start(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: next(ports))
    monkeypatch.setattr(sm, "stop_service", lambda *a, **k: {"port_free": True})
    monkeypatch.setattr(
        sm, "probe_port",
        lambda p: _probe(p, ["/usr/bin/postgres"], start_epoch=1e12),
    )

    result = sm.ensure_services(project, {"chart": _decl()})

    reason = result.runtimes["chart"].failure_reason
    for port in (38921, 38922, 38923):
        assert str(port) in reason, (
            f"the failure reason must name the candidate port {port}; "
            f"got {reason!r}"
        )


# ---------------------------------------------------------------------------
# The round does not adopt a service it could not place (2026-10-25, repair-r1-29)
# ---------------------------------------------------------------------------
#
# Marking the runtime unusable is only half of the fix.  The other half
# is that **no reader adopts it**: the round's effective address table,
# the binding its VPs are dispatched to, and the gates a re-ensure has
# to pass all refuse a runtime that says "this names no address".
#
# And the declared port is not a fallback for it.  The declared port is
# the stranger's — falling back to it would aim the round's VPs at the
# process squatting the port, which is how a round ends up graded on
# somebody else's server.


def _unusable_runtime(name="chart", port=3000):
    """The runtime a failed relocation hands back."""
    runtime = sm.ServiceRuntime(
        name=name, port=port, declared_port=port, pid=None,
        start_cmd="npx next dev -p 3000", cwd=".", origin="failed",
        ready=False, detail="the declared port is held by somebody else",
    )
    runtime.unusable = True
    runtime.failure_reason = runtime.detail
    return runtime


def _agent_with(tmp_path: Path, *, runtime=None):
    """A round that already ensured (and failed to ensure) one service."""
    from verification_agent import VerificationAgent

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)
    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=None,
    )
    agent._service_declarations = {"chart": _decl()}
    if runtime is not None:
        agent._service_runtime_map = sm.ServiceRuntimeMap(
            runtimes={"chart": runtime},
        )
    return agent


def test_the_round_does_not_adopt_an_unusable_runtime(tmp_path: Path):
    """The effective address table has no entry for it.

    Not the declared port: the declared port is the stranger's, and a
    round that falls back to it is a round that talks to the stranger.
    """
    agent = _agent_with(tmp_path, runtime=_unusable_runtime())

    assert "chart" not in agent._effective_declarations()


def test_a_runtime_that_is_only_not_ready_keeps_the_declared_port(
    tmp_path: Path,
):
    """The contrast: "not up yet" is not "not ours".

    A service that simply did not come up **still owns** its declared
    port, so the declared address stays the effective one and the
    blocked-port gate is what says BLOCKED.  The two cases are not
    conflated.
    """
    runtime = sm.ServiceRuntime(
        name="chart", port=3000, declared_port=3000, pid=None,
        start_cmd="npx next dev -p 3000", cwd=".", origin="spawned",
        ready=False, detail="did not come up",
    )
    agent = _agent_with(tmp_path, runtime=runtime)

    assert agent._effective_declarations()["chart"].port == 3000


def test_binding_an_unusable_runtime_is_refused(tmp_path: Path):
    agent = _agent_with(tmp_path)

    assert agent._bind_service_runtime("chart", _unusable_runtime()) is None
    assert "chart" not in agent._service_bindings


def test_a_reensure_reporting_an_unusable_runtime_is_not_adopted(
    tmp_path: Path,
):
    """A re-ensure that reports "could not be placed" is refused — and
    the refusal says *why*, not merely "not ready"."""
    agent = _agent_with(tmp_path)

    passed, detail = agent._service_reensure_gates(
        "chart", _unusable_runtime(),
    )

    assert passed is False
    assert "unusable" in detail


def test_a_vp_that_needs_an_unusable_service_is_blocked(
    tmp_path: Path, monkeypatch,
):
    """A VP that needs a service the round could not place is BLOCKED.

    Not FAILED: there is nowhere to send it.  The service is named by a
    placeholder that cannot resolve, so no port is left to match on —
    the block is by name.
    """
    import asyncio

    agent = _agent_with(tmp_path, runtime=_unusable_runtime())
    agent._blocked_service_ports = {3000}

    # The stranger is still sitting on the declared port: the recovery
    # probes it, finds it alive, and leaves it alone.
    monkeypatch.setattr(
        "service_freshness.probe_port",
        lambda port: _probe(port, ["/usr/bin/postgres"], start_epoch=1e12),
    )

    dispatched: list = []

    async def fake_run_single_vp(vp):
        dispatched.append(vp.get("id"))
        return {"status": "PASSED"}

    monkeypatch.setattr(agent, "_run_single_vp_async", fake_run_single_vp)

    plan = {
        "verification_points": [
            {
                "id": "VP-001",
                "verification_method": "code_review",
                "target_url": "curl {{svc.chart.url}}/api",
            }
        ]
    }
    resolved = agent._resolve_service_placeholders(plan)

    assert "127.0.0.1:3000" not in (
        resolved["verification_points"][0]["target_url"]
    ), (
        "the declared port is the stranger's — no path may fall back to it"
    )

    executor = agent._build_verification_executor(resolved)

    async def drive():
        return [
            await executor.sub_agent_runner(vp)
            for vp in executor.verification_plan["vps"]
        ]

    results = asyncio.run(drive())

    assert dispatched == [], dispatched
    assert results[0]["status"] == "BLOCKED", results[0]
    assert results[0]["evidence"].get("unusable_services") == ["chart"], (
        "the verdict has to name the service that could not be placed — a "
        "blocked port on its own does not say who was missing"
    )


# ---------------------------------------------------------------------------
# The acceptance command names these four (2026-10-25, repair-r1-34)
# ---------------------------------------------------------------------------
#
# The four cases below are the ones this round's acceptance command
# selects.  Each one reaches the same fact — a relocation that could
# not place the service — through a **different door**, so no single
# reader can be broken without one of them going red:
#
#   * the producer marks the runtime unusable;
#   * the round's address table refuses the service;
#   * no reader falls back to the declared port;
#   * the ports the relocation tried are in the log.
#
# The behaviour was implemented in repair-r1-29; what was missing were
# the cases the acceptance command names.  They reach it differently
# from their siblings above: the producer is called **directly** (not
# through ``ensure_services``), and the runtime that reaches the
# consumers is the one a real failed relocation produced rather than a
# hand-built one.


def _failed_relocation(project, monkeypatch, ports=(38921, 38922, 38923)):
    """The runtime a relocation that could not place the service hands back.

    ``_relocate_service`` is called directly — the producer of the
    runtime, without the ``ensure`` around it — so the contract is
    pinned where it is written.
    """
    port_iter = iter(ports)
    _stub_failed_start(monkeypatch)
    monkeypatch.setattr(sm, "allocate_free_port", lambda: next(port_iter))
    monkeypatch.setattr(sm, "stop_service", lambda *a, **k: {"port_free": True})
    return sm._relocate_service(
        _decl(), project, foreign_cmdline="/usr/bin/postgres -D /var/db",
    )


def test_failed_relocation_runtime_is_unusable(project, monkeypatch):
    """The runtime a failed relocation hands back names **no** address.

    ``ready=False`` says "the service did not come up".  ``unusable``
    says something stronger: the port this record carries is the
    **declared** one, and the declared one belongs to somebody else —
    so it is not an address, and no reader may send a request to it.
    """
    runtime = _failed_relocation(project, monkeypatch)

    assert runtime.origin == "failed"
    assert runtime.ready is False
    assert runtime.unusable is True, (
        "a relocation that could not place the service must say so in a "
        "field; the port it names is somebody else's"
    )
    assert runtime.usable is False, (
        "the declared port is not an address — nothing may be sent to it"
    )
    assert runtime.port == 3000, (
        "the runtime names the declared port, which is the stranger's"
    )
    assert runtime.declared_port == 3000
    assert runtime.failure_reason, "the unusable runtime must say why"
    assert "relocating failed" in runtime.failure_reason


def test_effective_declarations_rejects_failed_runtime(
    tmp_path, project, monkeypatch,
):
    """The round's address table has no entry for a service that failed.

    The table the VPs read is built from the runtime map, and a runtime
    that names no address must not appear in it.  The runtime here is
    the one a real failed relocation produced — not a hand-built one —
    so the producer and the consumer are pinned together.
    """
    runtime = _failed_relocation(project, monkeypatch)

    agent = _agent_with(tmp_path, runtime=runtime)

    effective = agent._effective_declarations()
    assert "chart" not in effective, (
        f"a service that could not be placed must not be in the round's "
        f"address table; got {effective!r}"
    )
    assert "chart" in (agent._service_runtime_map.runtimes or {}), (
        "the runtime map still names the service — the table refused it, "
        "it did not simply lose it"
    )


def test_no_fallback_to_declared_port(tmp_path, project, monkeypatch):
    """The declared port is never used as an address for a failed service.

    The declared port is the stranger's.  Every reader that could hand
    it out refuses it: the address table, the binder the VPs are
    dispatched through, and the runtime's own answer to "may a request
    be sent here?".  A fallback would aim the round at the process
    squatting the port — which is how a round ends up graded on
    somebody else's server.
    """
    runtime = _failed_relocation(project, monkeypatch)
    agent = _agent_with(tmp_path, runtime=runtime)

    assert runtime.usable is False, (
        "the runtime's own answer must be 'not an address'"
    )
    assert "chart" not in agent._effective_declarations(), (
        "the address table must not fall back to the declared port"
    )
    assert agent._bind_service_runtime("chart", runtime) is None, (
        "the binder must refuse a runtime that names no address"
    )
    assert "chart" not in agent._service_bindings

    # The binder's own refusal, on the case the ``unusable`` flag
    # exists for: a runtime that says it is **ready** and still names
    # no address — the port it carries is the stranger's.  (A runtime
    # that simply did not come up is refused by the readiness check, so
    # it says nothing about the guard.)
    ready_but_not_ours = sm.ServiceRuntime(
        name="chart", port=3000, declared_port=3000, pid=None,
        start_cmd="npx next dev -p 3000", cwd=".", origin="spawned",
        ready=True, detail="the declared port is held by somebody else",
    )
    ready_but_not_ours.unusable = True
    assert agent._bind_service_runtime("chart", ready_but_not_ours) is None, (
        "a runtime that says 'this names no address' must not be bound, "
        "even when it says it is ready"
    )

    unusable = agent._unusable_services()
    assert "chart" in unusable, (
        f"the service that could not be placed must be named; got "
        f"{unusable!r}"
    )
    assert unusable["chart"]["port"] == 3000, (
        "the service must be reported against the port that is not ours"
    )


def test_retry_candidates_logged(project, tmp_path, monkeypatch):
    """Every port the relocation tried is in the plan's log.

    The chain that produced an address has to be reconstructible from
    the file alone — including the candidates that did **not** work,
    because those are the ports somebody will later ask about.  Each
    event names the port it tried and the declared port it moved away
    from, so the file answers "where did this port come from" on its
    own.
    """
    plan_dir = tmp_path / "plan-candidates"
    plan_dir.mkdir()
    ports = (38921, 38922, 38923)

    runtime = _failed_relocation(project, monkeypatch, ports=ports)
    runtime_map = sm.ServiceRuntimeMap(runtimes={"chart": runtime})
    sm.record_runtimes(
        plan_dir, "plan-candidates", runtime_map, project_dir=project,
    )

    attempts = [
        e for e in sm.read_address_events(plan_dir)
        if e.get("event") == "relocate_attempt"
    ]
    assert [e["new_port"] for e in attempts] == list(ports), (
        f"every candidate port must be in the log; got "
        f"{[e.get('new_port') for e in attempts]!r}"
    )
    for event in attempts:
        assert event["declared_port"] == 3000, (
            "a candidate event must name the port it moved away from"
        )
        assert str(event["new_port"]) in event["reason"], (
            f"the event must name the port it tried; got {event['reason']!r}"
        )
    assert list(runtime.candidate_ports) == list(ports), (
        "the runtime's own record must carry the ports it tried"
    )
    for port in ports:
        assert str(port) in runtime.failure_reason, (
            f"the failure reason must name the candidate port {port}; got "
            f"{runtime.failure_reason!r}"
        )


# ---------------------------------------------------------------------------
# 2026-10-25 — the data plane a service is serving
# ---------------------------------------------------------------------------
#
# "The service is up" and "the service is serving the round's data" are
# two different claims, and the round used to ask only the first one.
#
# The 2026-10-24 production round was graded on exactly that gap: the
# port answered, ``/health`` said 200 ``status: ok``, and the database
# behind it held **zero** routing rows — so every assertion that
# followed ran against an empty table, and the round reported the
# project as broken.
#
# So the readiness wait asks the second question as well, and the
# answer is recorded on the runtime: "it came up" and "it came up
# serving data" have to be two separately readable facts.

#: A real HTTP server that answers ``/health`` and ``/health/data``.
#:
#: It is a *real* server on purpose: the probe has to travel the same
#: road a VP's request travels, and a stubbed function would prove
#: nothing about that.
class _DataPlaneServer:
    def __init__(
        self, *, rows: int = 4, health_status: int = 200,
        data_status: int = 200, state_db_path: str = "",
    ):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.rows = rows
        self.health_status = health_status
        self.data_status = data_status
        #: The ``instance`` block the instance publishes.  It is read
        #: **per request**, so a test may replace it with a hostile one
        #: (no block at all, a null path, a path that is not a string).
        self.instance: Optional[dict] = {
            "boot_id": "boot-1234", "state_db_path": state_db_path,
        }
        #: One entry per request: the path that was asked for.
        self.requests: list = []
        server = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):  # noqa: N802 - the handler API's own name
                server.requests.append(self.path)
                if self.path.split("?")[0].endswith("/health/data"):
                    status = server.data_status
                    payload = {
                        "status": "ok",
                        "plan_routing_rows": server.rows,
                    }
                    if server.instance is not None:
                        payload["instance"] = server.instance
                    body = json.dumps(payload).encode()
                else:
                    status = server.health_status
                    body = b'{"status": "ok"}'
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # noqa: A003 - silence the log
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, daemon=True,
        )
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _data_plane_decl(server: _DataPlaneServer) -> ServiceDeclaration:
    """A declaration that points at *server*."""
    return _decl(
        name="api",
        port=server.port,
        start_cmd="true",
        health_url=f"http://127.0.0.1:{server.port}/health",
    )


def test_the_data_plane_probe_reads_the_instance_fact_sheet():
    """The probe answers with the instance's own fact sheet.

    ``/health/data`` publishes three things: the state of the data
    plane, how many routing rows it holds, and — in its ``instance``
    block — which process is answering.
    """
    server = _DataPlaneServer(rows=4)
    try:
        evidence = sm.data_plane_evidence(server.port)
    finally:
        server.close()

    assert evidence.verdict == sm.DATA_PLANE_PROVED, evidence.to_dict()
    assert evidence.proved is True
    assert evidence.blocked is False
    assert evidence.plan_routing_rows == 4
    assert evidence.boot_id == "boot-1234"
    assert evidence.status == "ok"


def test_data_plane_evidence_records_the_state_db_the_instance_reports():
    """The instance names the database it is serving.

    A round has to judge an instance against **its own** database —
    the one its ``/health/data`` names — and not against the one the
    prober happens to have open.  The evidence therefore carries the
    path the instance published, so the reader of the log can see
    which state database answered.
    """
    server = _DataPlaneServer(
        rows=4, state_db_path="/tmp/p/.pdt/verify/state.db",
    )
    try:
        evidence = sm.data_plane_evidence(server.port)
    finally:
        server.close()

    assert evidence.state_db_path == "/tmp/p/.pdt/verify/state.db"
    assert evidence.to_dict()["state_db_path"] == "/tmp/p/.pdt/verify/state.db"


def test_a_missing_or_unusable_state_db_path_leaves_the_evidence_empty():
    """No instance block, no path, a null path, a number: all the same.

    The probe never raises, and an instance that does not say which
    database it serves must not be read as saying "the wrong one":
    the field stays empty and the verdict is untouched.
    """
    hostile = (
        None,                                             # no instance block
        {"boot_id": "boot-1234"},                         # no path at all
        {"boot_id": "boot-1234", "state_db_path": None},   # null
        {"boot_id": "boot-1234", "state_db_path": 17},     # not a string
    )
    for instance in hostile:
        server = _DataPlaneServer(rows=4)
        server.instance = instance
        try:
            evidence = sm.data_plane_evidence(server.port)
        finally:
            server.close()

        assert evidence.state_db_path == "", instance
        assert evidence.to_dict()["state_db_path"] == "", instance
        assert evidence.verdict == sm.DATA_PLANE_PROVED, instance
        assert evidence.boot_id == (
            "boot-1234" if instance else ""
        ), instance


def test_an_empty_data_plane_is_not_a_proof():
    """200 with zero rows is an answer — and it is not a good one."""
    server = _DataPlaneServer(rows=0)
    try:
        evidence = sm.data_plane_evidence(server.port)
    finally:
        server.close()

    assert evidence.verdict == sm.DATA_PLANE_EMPTY, evidence.to_dict()
    assert evidence.plan_routing_rows == 0
    assert evidence.blocked is True


def test_a_service_without_a_data_plane_is_not_gated():
    """404 — the instance does not publish a data plane at all.

    A project service with no database behind it is not a service
    serving the wrong database, so it is never gated on one.
    """
    server = _DataPlaneServer(data_status=404)
    try:
        evidence = sm.data_plane_evidence(server.port)
    finally:
        server.close()

    assert evidence.verdict == sm.DATA_PLANE_ABSENT, evidence.to_dict()
    assert evidence.blocked is False


def test_a_broken_data_plane_is_not_a_proof():
    """The endpoint exists but cannot answer: that is not usable data."""
    server = _DataPlaneServer(data_status=503)
    try:
        evidence = sm.data_plane_evidence(server.port)
    finally:
        server.close()

    assert evidence.verdict == sm.DATA_PLANE_BROKEN, evidence.to_dict()
    assert evidence.blocked is True


def test_readiness_needs_a_data_plane_with_routing_rows(monkeypatch):
    """A service that is up and serving nothing is not ready.

    The round has four routing rows to serve; an instance that reports
    none is not serving them, so it must not become the round's
    address — every assertion that followed would be graded against an
    empty table.
    """
    monkeypatch.setattr(
        "service_freshness.expected_routing_rows", lambda *a, **k: 4,
    )
    server = _DataPlaneServer(rows=0)
    try:
        ready = sm.wait_until_ready(
            _data_plane_decl(server), timeout_seconds=2,
        )
    finally:
        server.close()

    assert ready is False, (
        "a service that serves no routing rows must not be ready"
    )


def test_readiness_accepts_a_service_serving_routing_rows(monkeypatch):
    """The same service, serving the round's rows, is ready."""
    monkeypatch.setattr(
        "service_freshness.expected_routing_rows", lambda *a, **k: 4,
    )
    server = _DataPlaneServer(rows=4)
    try:
        ready, evidence = sm.wait_until_ready_with_evidence(
            _data_plane_decl(server), timeout_seconds=2,
        )
    finally:
        server.close()

    assert ready is True
    assert evidence.verdict == sm.DATA_PLANE_PROVED, evidence.to_dict()
    assert evidence.plan_routing_rows == 4


def test_a_service_without_a_data_plane_is_still_ready(monkeypatch):
    """No data plane of its own → never gated on one."""
    monkeypatch.setattr(
        "service_freshness.expected_routing_rows", lambda *a, **k: 4,
    )
    server = _DataPlaneServer(data_status=404)
    try:
        ready, evidence = sm.wait_until_ready_with_evidence(
            _data_plane_decl(server), timeout_seconds=2,
        )
    finally:
        server.close()

    assert ready is True
    assert evidence.verdict == sm.DATA_PLANE_ABSENT, evidence.to_dict()


def test_the_runtime_carries_the_data_plane(monkeypatch):
    """The round's log has to be able to say "it came up serving data".

    ``services_ensured`` is written from the runtime map, so the
    evidence has to be on the runtime: ``status``,
    ``plan_routing_rows`` and ``boot_id`` — the three facts a reader
    needs to tell "it came up" from "it came up serving *this* data".
    """
    monkeypatch.setattr(
        "service_freshness.expected_routing_rows", lambda *a, **k: 4,
    )
    server = _DataPlaneServer(rows=4)
    try:
        runtime = sm.ServiceRuntime(
            name="api", port=server.port, origin="spawned", ready=True,
        )
        sm._record_data_plane(runtime)
    finally:
        server.close()

    assert runtime.data_plane is not None
    assert runtime.data_plane.plan_routing_rows == 4
    assert runtime.data_plane.boot_id == "boot-1234"

    payload = sm.ServiceRuntimeMap(runtimes={"api": runtime}).to_dict()
    recorded = payload["data_plane"]["api"]
    assert recorded["plan_routing_rows"] == 4
    assert recorded["boot_id"] == "boot-1234"
    assert recorded["status"] == "ok"


# ---------------------------------------------------------------------------
# The data-plane gate judges the database the service itself names
# ---------------------------------------------------------------------------
#
# 2026-10-27, fact A: a copy relocated onto a free port, serving the
# copy's **own** empty state database, was refused for ever.  The gate
# compared the copy's empty database against the *round's* fixture —
# a database that holds rows the copy never had and never would have.
#
# The judgement now comes from the two statements the service made
# about its own data: the database its **declaration** names, and the
# database its **answer** names.


def _routing_db(path: Path, rows: int) -> Path:
    """A state database holding *rows* ``plan_routing`` rows."""
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE plan_routing (plan_id TEXT PRIMARY KEY)")
        for index in range(rows):
            insert_plan_routing_row(
                conn,
                f"plan-{index}",
            )
        conn.commit()
    finally:
        conn.close()
    return path


def _db_decl() -> ServiceDeclaration:
    """A declaration that names the state database it serves."""
    return _decl(
        name="api",
        start_cmd=(
            "export PDT_STATE_DB_PATH=$PWD/.pdt/verify/state.db "
            "&& exec python -m api.server"
        ),
    )


def test_an_instance_is_judged_by_the_db_its_declaration_names(tmp_path):
    """The declaration names the database; the instance names the same one.

    The round's own fixture has rows, but the service serves a
    database it declared for itself, and that database is empty.  An
    empty instance is therefore exactly what the declaration asks for
    — refusing it strands the round (2026-10-27, fact A).
    """
    db = _routing_db(tmp_path / "project" / ".pdt" / "verify" / "state.db", 0)
    evidence = sm.DataPlaneEvidence(
        verdict=sm.DATA_PLANE_EMPTY, plan_routing_rows=0,
        state_db_path=str(db),
    )

    assert sm._data_plane_is_acceptable(evidence, 4, _db_decl()) is True


def test_an_instance_serving_a_foreign_db_is_refused(tmp_path):
    """The instance names a database the declaration never named.

    That is a service serving data the round did not ask for, and it
    is refused whatever the round's own fixture holds.
    """
    _routing_db(tmp_path / "project" / ".pdt" / "verify" / "state.db", 0)
    foreign = _routing_db(tmp_path / "elsewhere" / "state.db", 0)
    evidence = sm.DataPlaneEvidence(
        verdict=sm.DATA_PLANE_EMPTY, plan_routing_rows=0,
        state_db_path=str(foreign),
    )

    assert sm._data_plane_is_acceptable(evidence, 4, _db_decl()) is False


def test_a_declared_db_with_rows_still_refuses_an_empty_instance(tmp_path):
    """"It should have data and it says it has none" is still a refusal.

    The database the declaration names holds rows, so the instance that
    reports none of them is not serving that database — whatever the
    round's own fixture says.
    """
    db = _routing_db(tmp_path / "project" / ".pdt" / "verify" / "state.db", 3)
    evidence = sm.DataPlaneEvidence(
        verdict=sm.DATA_PLANE_EMPTY, plan_routing_rows=0,
        state_db_path=str(db),
    )

    assert sm._data_plane_is_acceptable(evidence, 4, _db_decl()) is False


# ---------------------------------------------------------------------------
# 2026-11-07 (VP-016): the instance's own answer decides when the database
# it named cannot be read at all
# ---------------------------------------------------------------------------
#
# The gate fell back to the round's own fixture whenever it could not read
# the database the instance named.  A service that declares **and** answers
# for one empty database of its own — a database that has not been created
# yet — was refused for ever: the fixture held rows the copy never had and
# never would have (2026-10-27, fact A, again).
#
# The instance's own answer is then the only fact about that database there
# is, and it decides.


def _unreadable_db_decl() -> ServiceDeclaration:
    """A declaration naming a database that does not exist yet."""
    return _decl(
        name="api",
        start_cmd=(
            "export PDT_STATE_DB_PATH=$PWD/tmp/vp_load_rig/state.db "
            "&& exec python -m api.server"
        ),
    )


def test_an_instance_that_named_an_unreadable_db_is_judged_by_its_own_answer(
    tmp_path, monkeypatch,
):
    """The declaration and the answer name one database — and it is not there.

    There is no count of its own to be had, and the round's own fixture
    says nothing about the database *this* instance serves.  The
    instance's own answer is then the fact that decides: it says its
    data plane holds no routing rows, so it is empty, and an empty
    instance that serves the database it declared is acceptable
    (2026-11-07, VP-016).
    """
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "tmp" / "vp_load_rig" / "state.db"
    assert not db.exists()
    evidence = sm.DataPlaneEvidence(
        verdict=sm.DATA_PLANE_EMPTY, plan_routing_rows=0,
        state_db_path=str(db),
    )

    assert sm._data_plane_is_acceptable(
        evidence, 4, _unreadable_db_decl(),
    ) is True


def test_an_instance_that_claims_rows_in_an_unreadable_db_is_refused(
    tmp_path, monkeypatch,
):
    """The same unreadable database — but the instance claims rows in it.

    A count the file cannot confirm is a contradiction: the instance says
    its data plane holds routing rows while the verdict says it is empty.
    Such an instance is refused, whatever the round's own fixture holds
    (2026-11-07, VP-016).
    """
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "tmp" / "vp_load_rig" / "state.db"
    assert not db.exists()
    evidence = sm.DataPlaneEvidence(
        verdict=sm.DATA_PLANE_EMPTY, plan_routing_rows=3,
        state_db_path=str(db),
    )

    assert sm._data_plane_is_acceptable(
        evidence, 4, _unreadable_db_decl(),
    ) is False


def test_the_round_fixture_still_decides_when_no_db_is_named():
    """Neither the declaration nor the answer names a database.

    Then there is nothing of the instance's own to count, and the
    round's own fixture is the only fact left — the judgement this
    module made before (2026-11-07, VP-016).
    """
    decl = _decl(start_cmd="npx next dev -p 3000")
    evidence = sm.DataPlaneEvidence(
        verdict=sm.DATA_PLANE_EMPTY, plan_routing_rows=0, state_db_path="",
    )

    assert sm._data_plane_is_acceptable(evidence, 4, decl) is False
    assert sm._data_plane_is_acceptable(evidence, 0, decl) is True


def test_the_declared_state_db_path_is_read_off_the_declaration():
    """The declaration names the database — in the shape it spells it.

    ``$PWD`` (and ``$(pwd)``, and ``${PWD}``) mean "the directory the
    service runs in", and the quotes are shell quoting.  What is left
    is the path *inside* that directory — the tail the instance's own
    answer carries.
    """
    for spelling in (
        "$PWD/.pdt/verify/state.db",
        "${PWD}/.pdt/verify/state.db",
        "$(pwd)/.pdt/verify/state.db",
        '"$PWD/.pdt/verify/state.db"',
        "$PWD/./.pdt/verify/state.db",
    ):
        decl = _decl(
            start_cmd=(
                f"export PDT_STATE_DB_PATH={spelling} "
                "&& exec python -m api.server"
            ),
        )
        assert sm.declared_state_db_path(decl) == ".pdt/verify/state.db", spelling

    assert sm.declared_state_db_path(
        _decl(start_cmd="npx next dev -p 3000"),
    ) == ""


# ---------------------------------------------------------------------------
# 2026-10-27 — the two call sites get the declaration
# ---------------------------------------------------------------------------
#
# The predicate (:func:`_data_plane_is_acceptable`) judges an instance by
# the database its **declaration** names and the database its **answer**
# names.  The two call sites were still calling it without the
# declaration, so the judgement fell back to the round's own fixture — a
# database that has nothing to do with the one the service serves.


def test_a_relocated_copy_is_ready_when_it_serves_its_own_declared_db(
    tmp_path, monkeypatch,
):
    """A copy on a free port, serving the database it declared, is ready.

    The round's own fixture holds rows the copy never had (2026-10-27,
    fact A): the copy declares the database it is going to serve, and it
    serves it.  An empty database is exactly what that declaration asks
    for, so the wait must accept the copy instead of waiting out the
    timeout.

    The instance does not name its database — that is the shape the
    failing round recorded (``state_db_path`` was not in the answer
    then) — so the **declaration** is the only statement about the data
    plane there is.  The name it carries is relative to the directory
    the service runs in, so the wait runs in that directory: the round
    is asking about the copy's database, not about its own.
    """
    monkeypatch.setattr(
        "service_freshness.expected_routing_rows", lambda *a, **k: 4,
    )
    project = tmp_path / "project"
    _routing_db(project / ".pdt" / "verify" / "state.db", 0)
    monkeypatch.chdir(project)
    server = _DataPlaneServer(rows=0)
    try:
        decl = _decl(
            port=server.port,
            health_url=f"http://127.0.0.1:{server.port}/health",
            start_cmd=(
                "export PDT_STATE_DB_PATH=$PWD/.pdt/verify/state.db && true"
            ),
        )
        ready = sm.wait_until_ready(decl, timeout_seconds=2)
    finally:
        server.close()

    assert ready is True, (
        "a copy that serves the database it declared must be ready, even "
        "when the round's own fixture holds rows the copy never had"
    )
    evidence = sm._take_data_plane(decl.port)
    assert evidence.verdict == sm.DATA_PLANE_EMPTY, evidence.to_dict()


def test_an_adopted_instance_serving_a_foreign_db_is_refused(tmp_path):
    """An adopted instance that serves a database the declaration never named.

    The listener was already there when the round arrived: it is
    adopted, it answers 200 — and it serves somebody else's database.
    The gate has to refuse it (2026-10-27, fact A), which it can only do
    if it is given the service's own declaration: the instance's answer
    names a foreign database, and the declaration says which database
    this service was supposed to serve.
    """
    _routing_db(tmp_path / "project" / ".pdt" / "verify" / "state.db", 0)
    foreign = _routing_db(tmp_path / "elsewhere" / "state.db", 0)
    runtime = sm.ServiceRuntime(
        name="api", port=65001, origin="adopted", ready=True,
    )
    runtime.data_plane = sm.DataPlaneEvidence(
        verdict=sm.DATA_PLANE_EMPTY, plan_routing_rows=0,
        state_db_path=str(foreign),
    )

    sm._apply_data_plane_gate(runtime, 4, _db_decl())

    assert runtime.ready is False, (
        "an adopted instance serving a database the declaration never "
        "named must not be used as the round's address"
    )


# ---------------------------------------------------------------------------
# Fact A, end to end: a stranger on the declared port, a real relocation,
# a real readiness verdict
# ---------------------------------------------------------------------------
#
# Everything above stubs the process table: the "stranger" is a probe
# result and the copy is a stubbed start.  Fact A happened to a **real**
# round — a real process held the declared port, a real copy was started
# on a free one, and a real readiness wait decided whether that copy was
# usable.  No stub can answer that: it cannot hold a port, cannot serve
# a health URL, cannot name a database, and cannot still be alive after
# the round walked away from it.
#
# So this case runs the whole chain on real processes:
#
#   * a stranger — a process this module did not start — holds the
#     declared port;
#   * the round relocates: a copy starts on a free port, serving the
#     database it declared for itself;
#   * the readiness wait judges that copy by **its own** database and not
#     by the round's fixture, which holds rows the copy never had;
#   * the stranger is still alive afterwards — a port held by a process
#     we cannot positively identify is not ours to kill, so the round
#     gets out of the way instead (arch decision 4: R4).


#: The source of the stand-in service.  A file rather than an inline
#: ``-c`` script, because the start command has to name a program the
#: module can recognise (``svc.py``) — a declaration whose identity
#: tokens are empty matches nothing, and a stranger would then be
#: adopted instead of relocated around.
_STANDALONE_SERVICE_SOURCE = '''\
"""A stand-in for a PDT service.

``/health``      -> 200
``/health/data`` -> 200, with the number of ``plan_routing`` rows in the
                    database this process was started on and the path of
                    that database (the instance fact sheet).
"""
import argparse
import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _routing_rows(db_path):
    """How many plan_routing rows the database holds."""
    try:
        conn = sqlite3.connect(
            Path(db_path).resolve().as_uri() + "?mode=ro", uri=True,
            timeout=2.0,
        )
    except Exception:
        return 0
    try:
        row = conn.execute("SELECT COUNT(*) FROM plan_routing").fetchone()
    except Exception:
        return 0
    finally:
        conn.close()
    return int(row[0]) if row else 0


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        if self.path.split("?")[0].endswith("/health/data"):
            rows = _routing_rows(self.server.db_path)
            payload = {
                "status": "ok",
                "plan_routing_rows": rows,
                "instance": {
                    "boot_id": "stand-in-%d" % os.getpid(),
                    "pid": os.getpid(),
                    "state_db_path": self.server.db_path,
                    "plan_routing_rows": rows,
                },
            }
        else:
            payload = {"status": "ok"}
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--db", required=True)
    args = parser.parse_args()
    httpd = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    httpd.db_path = os.path.abspath(args.db)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
'''


def _wait_for_a_listener(port: int, proc, timeout: float = 20.0) -> None:
    """Wait until *proc* is listening on *port*.

    Fails loudly when the process died on the way there — a stranger
    that never came up would make the whole case vacuous.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(
                f"the stranger on port {port} exited with {proc.returncode} "
                f"before it started listening"
            )
        if sm.probe_port(port).listening:
            return
        time.sleep(0.1)
    raise AssertionError(
        f"nothing was listening on port {port} after {timeout}s"
    )


@pytest.mark.integration
@pytest.mark.timeout(300)
def test_end_to_end_relocation_around_a_stranger_ends_ready(
    tmp_path: Path, monkeypatch,
):
    """A real stranger, a real relocation, a real readiness verdict.

    The shape fact A had (2026-10-27): the declared port was held by a
    process nobody could identify, so the round started a copy on a free
    port — and the copy serves the database **it** declared, which is
    empty, while the round's own fixture holds rows the copy never had.

    Three things have to hold at once, and only the real chain can show
    them holding at once:

      * the copy ends up **ready** — judged by the database it declared
        and named, not by the round's fixture;
      * the copy is on a **port of its own** — the stranger's port was
        not taken from it;
      * the stranger is **still alive** — the round got out of the way
        instead of killing a process it could not identify (R4).

    And the address event stream has to say where the port came from:
    the "relocated" event names the port that was held and the port the
    copy landed on.
    """
    import subprocess

    project_dir = tmp_path / "project"
    project_dir.mkdir()
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    # The round's own fixture: four routing rows.  This is the database
    # the round falls back to when the instance does not say which
    # database it serves — and it is NOT the database this service
    # serves.  It is what made the copy look wrong.
    round_fixture_db = _routing_db(tmp_path / "round_fixture.db", 4)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(round_fixture_db))
    assert sm._expected_routing_rows() == 4, (
        "the round's own fixture must hold rows for this case to mean "
        "anything: the copy's database is the empty one"
    )

    # The database the service declares for itself: the same table, no
    # rows.  It lives under the directory the service runs in, which is
    # what ``$PWD/.pdt/verify/state.db`` names.
    service_db = _routing_db(
        project_dir / ".pdt" / "verify" / "state.db", 0,
    )
    (project_dir / "svc.py").write_text(_STANDALONE_SERVICE_SOURCE)

    # A stranger holds the declared port.  A real process, in its own
    # session, started by nobody in this module.
    declared_port = sm.allocate_free_port()
    assert declared_port, "could not get a free port for the stranger"
    stranger = subprocess.Popen(
        [
            sys.executable, "-c",
            "import socket,time;s=socket.socket();"
            "s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);"
            f"s.bind(('127.0.0.1',{declared_port}));s.listen(5);"
            "time.sleep(300)",
        ],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )
    runtime = None
    try:
        _wait_for_a_listener(declared_port, stranger)
        assert str(declared_port) not in str(service_db), (
            "the declared port must not appear in the database path: the "
            "relocation rewrites every standalone occurrence of the port"
        )

        decl = _decl(
            name="svc",
            port=declared_port,
            cwd=".",
            start_cmd=(
                "export PDT_STATE_DB_PATH=$PWD/.pdt/verify/state.db && "
                f"{shlex.quote(sys.executable)} svc.py "
                f"--port {declared_port} "
                f"--db {shlex.quote(str(service_db))}"
            ),
            health_url=f"http://127.0.0.1:{declared_port}/health",
            ready_timeout_seconds=READY_TIMEOUT_SECONDS,
        )

        result = sm.ensure_services(
            project_dir, {"svc": decl}, plan_dir=plan_dir,
        )
        runtime = result.runtimes["svc"]

        # The copy came up, on a port of its own, serving its own
        # database — the round's fixture never entered into it.
        assert runtime.ready is True, runtime.detail
        assert runtime.origin == "spawned"
        assert runtime.port != declared_port, (
            "the copy must have moved off the port the stranger holds"
        )
        assert runtime.declared_port == declared_port
        assert runtime.data_plane is not None, (
            "the readiness wait must have recorded what the copy serves"
        )
        assert Path(runtime.data_plane.state_db_path).resolve() == (
            service_db.resolve()
        ), (
            "the copy must serve the database it declared for itself"
        )

        # The stranger is untouched: the round got out of the way.
        assert stranger.poll() is None, (
            "the stranger must still be running: a port held by a process "
            "we cannot positively identify is not ours to kill"
        )

        # And the address event stream says where the port came from.
        events = sm.read_address_events(plan_dir)
        kinds = [event["event"] for event in events]
        assert "relocated" in kinds, kinds
        relocated = [e for e in events if e["event"] == "relocated"][0]
        assert relocated["old_port"] == declared_port
        assert relocated["new_port"] == runtime.port
    finally:
        if runtime is not None:
            sm.stop_service(runtime, grace_seconds=5.0)
        stranger.kill()
        stranger.wait(timeout=10)


# ---------------------------------------------------------------------------
# The boot path: what the reaper's scan costs, and what the notifier's start
#
# Both of these sit between "the server was asked to start" and "the port
# answers", and both used to sit on the lifespan's own thread: the scan
# because it spawned ``ps`` twice for every process on the machine, the
# notifier because its client pulls the whole Feishu SDK in on ``start()``.
#
# They are pinned here because the task's file scope allows this file and
# the two other test modules only -- a new test module would be a file
# outside that scope.
# ---------------------------------------------------------------------------


class _FakeApp:
    """The smallest thing the notifier helpers need: a state to write to."""

    class _State:
        def __init__(self):
            self.feishu_notifier = None

    def __init__(self):
        self.state = self._State()


def _proc(pid: int, argv: str):
    """A process record, as the reaper's process table reports it."""
    import orphan_reaper as reaper

    return reaper.ProcInfo(
        pid=pid,
        ppid=1,
        pgid=pid,
        uid=reaper._current_uid(),
        rss_kb=1024,
        argv=argv,
    )


def _machine_read_fakes(monkeypatch, marked_pid: int, owner: int):
    """Teach the reaper's machine-wide read what the machine says.

    The reaper reads the whole machine in one go, and the platform it
    asks is the platform's own: ``ps`` on macOS, ``/proc`` on Linux.
    Both are answered here, so the cases below assert the *property*
    (one pass, not one pass per process) on either platform, instead of
    asserting the shape of one platform's route.

    The marked process carries a marker that names a **live** owner --
    this process -- so the ladder has a real owner to judge, and the
    owner probe has a real start time to compare.
    """
    import orphan_reaper as reaper

    owner_start = reaper.process_start_epoch(owner)
    marked = {
        "PDT_SPAWN_OWNER_PID": str(owner),
        "PDT_SPAWN_OWNER_START": owner_start,
        "PDT_SPAWN_KIND": "service",
    }
    calls = []

    def _fake_ps(args, timeout=10.0):
        calls.append(list(args))
        if args[:2] == ["-E", "-axo"]:
            return (
                f" {marked_pid} /usr/bin/python3 -c sleep 1 "
                f"PDT_SPAWN_OWNER_PID={owner} PDT_SPAWN_KIND=service\n"
                " 102 /usr/bin/sleep 30\n"
                " 103 /usr/bin/env\n"
            )
        return None

    def _fake_proc_environ(pid):
        # A process whose environment carries no variable is *unreadable*,
        # not empty: the same answer the macOS batch gives for a line
        # without a single ``k=v``.
        return dict(marked) if pid == marked_pid else None

    monkeypatch.setattr(reaper, "_run_ps", _fake_ps)
    monkeypatch.setattr(reaper, "_proc_environ", _fake_proc_environ)
    return calls, marked


def test_a_scan_reads_the_whole_machine_in_one_spawn(monkeypatch):
    """One pass over the machine, not two spawns for each of them.

    The per-process route cost two spawns per process -- the environment,
    then the command line that has to be stripped off it -- so a scan of a
    machine with 833 processes cost 1666 spawns and 47 seconds.  The scan
    sits on the boot path, so all of that was time the port spent not
    answering.

    What the property forbids is a spawn *per process*.  On macOS the
    whole machine is read with ONE ``ps``; on Linux it is read from
    ``/proc`` with none at all -- both are one pass, and both are
    asserted here, because the number of spawns a scan costs is a
    property of the machine and not of the platform it runs on.
    """
    import orphan_reaper as reaper

    procs = [
        _proc(101, "/usr/bin/python3 -c sleep 1"),
        _proc(102, "/usr/bin/sleep 30"),
        _proc(103, "/usr/bin/env"),
    ]
    owner = os.getpid()
    calls, marked = _machine_read_fakes(monkeypatch, 101, owner)

    result = reaper.scan(reaper.ReaperConfig(), list_procs=lambda: procs)

    expected_spawns = 1 if sys.platform == "darwin" else 0
    assert len(calls) == expected_spawns, (
        f"the scan spawned ps {len(calls)} times for {len(procs)} processes; "
        f"it must read the whole machine in a single spawn on macOS and in "
        f"none at all on Linux, never one per process: {calls}"
    )

    envs = {verdict.proc.pid: verdict.proc.env for verdict in result.verdicts}
    assert envs[101] is not None, (
        "the marked process' environment was not read at all"
    )
    assert envs[101].get("PDT_SPAWN_OWNER_PID") == str(owner), envs[101]
    assert envs[102] is None, (
        "a process whose environment carries no variable is *unreadable*, "
        "not empty: an empty mapping would claim it carries no marker"
    )


@pytest.mark.skipif(
    sys.platform != "darwin", reason="the batch route is the macOS one"
)
def test_a_real_marked_child_is_still_recognised(tmp_path):
    """The regression the batch read has to earn: a real child, a real marker.

    The batch read is a different way of getting the same answer, so the
    answer itself has to be checked against a process that really carries
    the marker -- a fixture would only prove that the fixture is read.
    """
    import os as _os
    import subprocess as _subprocess

    import orphan_reaper as reaper

    owner = _subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    child = _subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        env=dict(
            _os.environ,
            PDT_SPAWN_OWNER_PID=str(owner.pid),
            PDT_SPAWN_OWNER_START="12345",
            PDT_SPAWN_KIND="service",
        ),
    )
    try:
        result = reaper.run_once(
            reaper.ReaperConfig(plans_root=tmp_path, pid_scope=(child.pid,)),
            # The default budget is ten seconds, and the macOS batch route
            # reads the environment of EVERY process on the machine in one
            # spawn -- whose cost grows with the machine.  On a loaded one
            # that spawn outlives the budget, the batch yields nothing, the
            # scan falls back to the per-process route, and the budget is
            # already spent: the child is then reported *unreadable* -- a
            # skip -- even though its marker is right there.  What this
            # test is about is the marker being read, so the read is given
            # a budget that fits the machine instead of the machine's size.
            scan_fn=lambda config: reaper.scan(config, budget_seconds=60.0),
        )
        verdicts = {verdict.proc.pid: verdict for verdict in result.verdicts}
        assert child.pid in verdicts, (
            f"the scan did not see the child {child.pid} at all"
        )
        verdict = verdicts[child.pid]
        assert verdict.reason != reaper.REASON_UNMARKED, (
            "the child carries a marker and was read as unmarked -- the "
            "environment was not read"
        )
        assert verdict.reason != reaper.REASON_ENV_UNREADABLE, (
            "the child's environment could not be read at all"
        )
        assert verdict.owner_pid == owner.pid, (
            f"the marker named {verdict.owner_pid}, not {owner.pid}"
        )
    finally:
        for proc in (child, owner):
            proc.kill()
            proc.wait(timeout=10)


def test_a_scan_gives_up_when_its_budget_is_spent():
    """A scan must not drag on: what the budget does not reach is unreadable.

    An unreadable environment is a state the ladder already knows: it is a
    skip, never a kill.  So the budget does not weaken the scan -- it stops
    the scan from being the reason the machine never gets a port.
    """
    import orphan_reaper as reaper

    procs = [_proc(200 + index, "/usr/bin/sleep 30") for index in range(10)]
    read = []

    def _slow_env_reader(pid):
        read.append(pid)
        time.sleep(0.05)
        return {"PDT_SPAWN_OWNER_PID": "1"}

    began = time.monotonic()
    result = reaper.scan(
        reaper.ReaperConfig(),
        list_procs=lambda: procs,
        env_reader=_slow_env_reader,
        port_map_provider=lambda: None,
        budget_seconds=0.2,
    )
    elapsed = time.monotonic() - began

    assert elapsed < 0.45, (
        f"the scan took {elapsed:.3f}s although its budget was 0.2s"
    )
    reasons = [verdict.reason for verdict in result.verdicts]
    assert reaper.REASON_ENV_UNREADABLE in reasons, (
        f"the processes the budget did not reach must be reported as "
        f"unreadable: {reasons}"
    )
    assert len(read) < len(procs), (
        "the budget did not stop the scan: every process was read anyway"
    )


def test_a_scan_keeps_what_it_read_when_the_budget_runs_out(monkeypatch):
    """The budget bounds the reading, not the judging.

    The machine-wide read is ONE pass whose cost does not grow with the
    machine, and the walk that follows it is a lookup.  A budget that
    ran out during the setup must therefore not make the walk report
    every process on the machine as *unreadable*: unreadable is the
    state the ladder skips, so a budget that expired late would
    silently stop the reaper from reclaiming anything at all -- the
    very thing the budget was meant to protect.

    The setup here spends the budget on purpose (the port probe is
    slow), which is what a busy host does to the real scan.
    """
    import orphan_reaper as reaper

    procs = [
        _proc(301, "/usr/bin/python3 -c sleep 1"),
        _proc(302, "/usr/bin/sleep 30"),
    ]
    owner = os.getpid()
    _machine_read_fakes(monkeypatch, 301, owner)

    def _slow_port_map():
        time.sleep(0.3)
        return None

    result = reaper.scan(
        reaper.ReaperConfig(),
        list_procs=lambda: procs,
        port_map_provider=_slow_port_map,
        budget_seconds=0.1,
    )

    envs = {verdict.proc.pid: verdict.proc.env for verdict in result.verdicts}
    assert envs.get(301) is not None, (
        "the environment was read -- in one pass, before the budget ran "
        "out -- and the walk threw it away: the budget must bound the "
        "reading, not the judging"
    )
    assert envs[301].get("PDT_SPAWN_OWNER_PID") == str(owner), envs[301]
    reasons = {verdict.proc.pid: verdict.reason for verdict in result.verdicts}
    assert reasons[301] != reaper.REASON_ENV_UNREADABLE, (
        "the marked process was reported as unreadable although its "
        f"environment had been read: {reasons[301]}"
    )


def test_a_scan_does_not_spawn_a_process_per_marked_process(monkeypatch):
    """The owners are asked about in ONE spawn, not one spawn each.

    Reading a process' start time costs a ``ps`` spawn, and a scan asks
    about the owner of every marked process -- the owner being alive is
    the normal case.  135 marked processes were therefore 135 spawns,
    which is the very amplification the machine-wide environment read
    was meant to remove: the scan's cost has to be a number of spawns,
    not a number of processes.

    The judgement itself does not change: an owner that is alive is
    still an owner that is alive.
    """
    import subprocess as _subprocess

    import orphan_reaper as reaper

    owner = os.getpid()
    # The owner's start time, read before the counting starts: the
    # marker has to carry it, or the ladder cannot tell *this* owner from
    # a recycled pid and reports "alive but unverified" instead.
    owner_start = reaper.process_start_epoch(owner)
    procs = [_proc(400 + index, "/usr/bin/sleep 30") for index in range(5)]
    spawns = []

    real_run = _subprocess.run

    def _counting_run(args, **kwargs):
        spawns.append(list(args))
        return real_run(args, **kwargs)

    monkeypatch.setattr(reaper.subprocess, "run", _counting_run)

    result = reaper.scan(
        reaper.ReaperConfig(),
        list_procs=lambda: procs,
        env_reader=lambda pid: {
            "PDT_SPAWN_OWNER_PID": str(owner),
            "PDT_SPAWN_OWNER_START": owner_start,
        },
        port_map_provider=lambda: None,
    )

    assert len(spawns) <= 1, (
        f"the scan spawned {len(spawns)} processes to ask about "
        f"{len(procs)} marked processes; the owners must be asked about "
        f"in one spawn: {spawns}"
    )
    reasons = {verdict.proc.pid: verdict.reason for verdict in result.verdicts}
    assert reasons[400] == reaper.REASON_OWNER_ALIVE, (
        f"the owner is alive, so the candidate must be skipped, not judged "
        f"by a broken probe: {reasons[400]}"
    )


def test_the_feishu_notifier_start_is_not_on_the_readiness_path(monkeypatch):
    """A slow notifier must not keep the port from answering.

    The notifier's client imports the whole Feishu SDK -- tens of seconds
    on a loaded machine -- and it used to do that on the lifespan's own
    thread, before uvicorn binds the socket.
    """
    import notifications.feishu_notifier as feishu_module
    import server as server_mod

    release = threading.Event()
    started = threading.Event()
    stopped = []

    class _SlowNotifier:
        """A notifier whose construction takes as long as the SDK import."""

        _min_interval_seconds = 60.0

        def __init__(self):
            started.set()
            release.wait(10)

        def start(self):
            return None

        def stop(self, timeout: float = 5.0) -> None:
            stopped.append(timeout)

    monkeypatch.setattr(feishu_module, "FeishuNotifier", _SlowNotifier)

    app = _FakeApp()
    began = time.monotonic()
    handle = server_mod._start_feishu_notifier(app)
    elapsed = time.monotonic() - began

    try:
        assert elapsed < 0.5, (
            f"starting the notifier took {elapsed:.3f}s on the caller's "
            f"thread; it must be started on its own"
        )
        assert started.wait(5), "the notifier was never constructed"
        assert app.state.feishu_notifier is None, (
            "the notifier must not be published before it is up"
        )
    finally:
        release.set()
        handle.thread.join(timeout=10)

    assert not handle.thread.is_alive(), "the notifier's thread outlived the call"
    assert app.state.feishu_notifier is not None, (
        "the notifier was constructed but never published"
    )

    server_mod._stop_feishu_notifier(app, handle)
    assert stopped, "the notifier was never stopped"
    assert app.state.feishu_notifier is None, (
        "a stopped notifier must not stay published"
    )


def test_the_shutdown_tolerates_a_notifier_that_never_came_up():
    """The server may stop before the notifier is up.

    The notifier is started on its own thread, so the shutdown can run
    while it is still importing the SDK.  Stopping a notifier that is not
    there must not raise.
    """
    import server as server_mod

    app = _FakeApp()
    handle = server_mod._FeishuNotifierHandle()
    handle.thread = threading.Thread(target=lambda: None, name="notifier-stub")
    handle.thread.start()
    handle.thread.join(timeout=5)

    server_mod._stop_feishu_notifier(app, handle)

    assert app.state.feishu_notifier is None


def test_a_notifier_that_comes_up_after_the_shutdown_is_not_started(monkeypatch):
    """A late notifier must not outlive the server.

    The notifier is built on its own thread, so the shutdown can run
    while it is still importing the SDK.  A notifier that comes up after
    the shutdown would leave a worker thread behind -- one that nothing
    would ever stop.
    """
    import notifications.feishu_notifier as feishu_module
    import server as server_mod

    release = threading.Event()
    constructed = threading.Event()
    started = []

    class _LateNotifier:
        """A notifier that is constructed long after the shutdown began."""

        _min_interval_seconds = 60.0

        def __init__(self):
            constructed.set()
            release.wait(2)

        def start(self):
            started.append(True)

        def stop(self, timeout: float = 5.0) -> None:
            return None

    monkeypatch.setattr(feishu_module, "FeishuNotifier", _LateNotifier)

    app = _FakeApp()
    handle = server_mod._start_feishu_notifier(app)
    try:
        assert constructed.wait(5), "the notifier was never constructed"
        server_mod._stop_feishu_notifier(app, handle)
    finally:
        release.set()
        handle.thread.join(timeout=10)

    assert not started, (
        "the notifier was started after the shutdown had begun; it would "
        "leave a worker thread behind"
    )
    assert app.state.feishu_notifier is None
# The group a stop is allowed to signal (2026-10-29, repair-r1-01)
# ---------------------------------------------------------------------------

#: The caller of :func:`service_manager.kill_service`.  It is started as
#: a child of the helper, so the group it is pointed at holds the
#: process it was started by.
_CALLER_SRC = r'''
import json, os, sys

sys.path.insert(0, sys.argv[1])
import service_manager as sm

target_pgid = int(sys.argv[2])
runtime = sm.ServiceRuntime(
    name="probe", port=0, pid=999999, pgid=target_pgid,
)
result = sm.kill_service(
    runtime,
    "test.ancestor_group",
    "the group that holds the caller's ancestor",
    plan_dir=sys.argv[3],
    sig=15,
    pgid=target_pgid,
)
sys.stdout.write(json.dumps({
    "group_signalled": result["group_signalled"],
    "signalled": result["signalled"],
    "pgid": result["pgid"],
}))
'''

#: The helper: it owns the group the caller is pointed at, and it is the
#: caller's ancestor.
_HELPER_SRC = r'''
import json, os, subprocess, sys

caller = subprocess.Popen(
    [
        sys.executable, sys.argv[4],
        sys.argv[1], str(os.getpgrp()), sys.argv[3],
    ],
    start_new_session=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
)
out, _ = caller.communicate(timeout=60)
with open(sys.argv[2], "w", encoding="utf-8") as handle:
    handle.write(json.dumps({"caller_output": out}))
'''


def test_kill_service_refuses_a_group_that_holds_the_callers_ancestor(
    tmp_path: Path,
):
    """A group that holds an ancestor of the caller is never signalled.

    The shape is the one the CI hit: the caller lives in a group of its
    own (a service started with ``start_new_session=True``), and the
    group it is asked to stop holds the shell that is waiting for the
    test session.  Signalling that group kills the shell, the shell
    forwards the signal to the child it waits for, and the caller dies
    of a signal it never sent.

    The tree is built for real: this test starts a helper in its own
    session, the helper starts the caller in another one, and the caller
    is pointed at the helper's group.  The helper has to survive.
    """
    caller_path = tmp_path / "caller.py"
    caller_path.write_text(_CALLER_SRC, encoding="utf-8")
    result_file = tmp_path / "caller.json"
    plan_dir = tmp_path / "plans"
    plan_dir.mkdir()

    helper = subprocess.Popen(
        [
            sys.executable, "-c", _HELPER_SRC,
            str(_BACKEND_DIR), str(result_file), str(plan_dir), str(caller_path),
        ],
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _out, err = helper.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        helper.kill()
        _out, err = helper.communicate(timeout=10)
        pytest.fail(f"the helper never finished; stderr={err!r}")

    assert helper.returncode == 0, (
        "the helper was killed by the very group its descendant was told "
        f"to stop (exit {helper.returncode!r}); stderr={err!r}"
    )
    payload = json.loads(result_file.read_text(encoding="utf-8"))
    caller_result = json.loads(payload["caller_output"])
    assert caller_result["group_signalled"] is False, (
        "the group that holds the caller's ancestor was signalled: "
        f"{caller_result!r}"
    )
    assert caller_result["signalled"] == [], (
        f"the refused group still reached a process: {caller_result!r}"
    )


@pytest.mark.timeout(600)
def test_stopping_a_relocated_service_never_reaches_the_test_session(
    tmp_path: Path, monkeypatch,
):
    """A service that is stopped for real must not take the test with it.

    The service is started the way production starts one -- through the
    wrapper, which gives it a session of its own -- and it is stopped
    through :func:`service_manager.stop_service`.  The group signal that
    stop emits has exactly one legal target: the service's own group.
    The test session's group, and the group of any ancestor of it, are
    not legal: signalling those takes the test run down, which is the
    failure this test exists to prevent (the CI run died of a SIGTERM
    nobody in the repo sent).

    The service is *relocated* -- it lands on a port of its own because
    the declared one is held -- because that is the shape the CI hit:
    the runtime that carries the stop was written by a round that had
    already moved the service.
    """
    recorded: List[Tuple[int, int]] = []
    real_killpg = os.killpg
    own_group = os.getpgrp()

    def _recording_killpg(pgid, sig):
        recorded.append((int(pgid), int(sig)))
        if int(pgid) == own_group:
            # A signal aimed at the test session's own group would kill
            # this pytest run before it could say anything -- the very
            # failure the test is about (measured: the run ends with
            # exit 143 and no summary line).  The recorder is the last
            # line of defence: it writes the attempt down and refuses
            # to deliver it, so the defect is reported instead of
            # killing the reporter.
            return None
        return real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", _recording_killpg)

    # The declared port is held by somebody else, so the service has to
    # move -- and the port it moves to is one the kernel hands out at
    # run time, never a literal.
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    declared_port = holder.getsockname()[1]
    try:
        script = (
            "import http.server,socketserver;"
            f"socketserver.TCPServer(('127.0.0.1',{declared_port}),"
            "http.server.SimpleHTTPRequestHandler).serve_forever()"
        )
        decl = _decl(
            name="stub", port=declared_port,
            start_cmd=f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}",
            ready_timeout_seconds=READY_TIMEOUT_SECONDS,
        )
        runtime = sm._relocate_service(
            decl, tmp_path, foreign_cmdline="the test's own holder socket",
        )
    finally:
        holder.close()

    assert runtime.ready, f"the relocated stub never started: {runtime.detail!r}"
    service_pgid = runtime.pgid or sm._process_group_of(runtime.pid)
    assert service_pgid is not None, (
        "the service has no group of its own, so a stop could not tell "
        "whose processes it is about to signal"
    )
    assert service_pgid != os.getpgrp(), (
        "the service was started inside the test session's group; the "
        "wrapper is supposed to give it a session of its own"
    )

    try:
        result = sm.stop_service(runtime, grace_seconds=15.0)

        assert result["port_free"], result
        assert recorded, (
            "the stop never signalled the group it owns: "
            f"{result!r}"
        )
        for pgid, sig in recorded:
            assert pgid == service_pgid, (
                f"the stop signalled group {pgid} (signal {sig}), which is "
                f"not the service's own group {service_pgid}"
            )
            assert pgid != os.getpgrp(), (
                f"the stop signalled the test session's own group {pgid}"
            )
        # And the session this test runs in is still there.
        os.kill(os.getpid(), 0)
    finally:
        _force_cleanup(runtime.pid)


# ---------------------------------------------------------------------------
# The host's timing capability, and the group a stop is allowed to signal
# ---------------------------------------------------------------------------


def test_the_readiness_budget_follows_the_host_s_timing_capability(
    monkeypatch,
):
    """A host that stretches a short sleep needs a longer budget.

    The gate measures how badly this host stretches a short sleep and
    hands the measurement to the code it runs.  A budget that ignores
    that measurement is a budget the machine cannot meet, and the
    service is then reported as "never came up" when it was merely
    slow — which is what the CI run did on a host that stretched a
    50 ms sleep into 195 ms.
    """
    monkeypatch.setenv(sm.HOST_TIMING_SKEW_ENV, "4.0")
    assert sm.readiness_budget_seconds(20.0) == pytest.approx(80.0)

    monkeypatch.setenv(sm.HOST_TIMING_SKEW_ENV, "1.0")
    assert sm.readiness_budget_seconds(20.0) == pytest.approx(20.0)


def test_a_host_that_cannot_measure_time_gets_a_generous_budget(monkeypatch):
    """A host that says it cannot measure wall-clock is believed.

    The gate's verdict is "this host cannot time anything"; the
    budgets in the code it runs have to widen accordingly, because a
    budget the host cannot meet is not a measurement of the code.
    """
    monkeypatch.delenv(sm.HOST_TIMING_SKEW_ENV, raising=False)
    monkeypatch.setenv(sm.HOST_TIMING_MEASURABLE_ENV, "0")
    assert sm.readiness_budget_seconds(20.0) > 20.0


def test_the_readiness_wait_runs_on_the_scaled_budget(monkeypatch):
    """The wait is bounded by the scaled budget, not by the declared one.

    The declared timeout is what the declaration asks for; the budget
    the wait actually runs on is that number measured against this
    host's own timing.
    """
    seen: dict = {}

    def _fake_wait(decl, timeout_seconds=None):
        seen["timeout"] = timeout_seconds
        return True, None

    monkeypatch.setenv(sm.HOST_TIMING_SKEW_ENV, "3.0")
    monkeypatch.setattr(sm, "_wait_ready_with_evidence", _fake_wait)
    decl = _decl(ready_timeout_seconds=READY_TIMEOUT_SECONDS)
    sm.wait_until_ready(decl, float(READY_TIMEOUT_SECONDS))
    assert seen["timeout"] == pytest.approx(READY_TIMEOUT_SECONDS * 3.0), seen


# ---------------------------------------------------------------------------
# The declared readiness budget is a ceiling, and it is widened once
# ---------------------------------------------------------------------------
#
# The caller's declared budget is what the caller asked for.  The
# manager may widen it to meet a slow host -- but it may widen it
# **once**, and never past a ceiling.
#
# Three widenings used to be folded into each other on the way to the
# deadline: the host's timing skew (up to 8x), the host's load (up to
# 3x), and the production path handing the wrapper a budget that had
# already been adjusted once.  A 1-second budget could therefore be
# waited out for 24 seconds, and a service that answered at 3.2s was
# reported as ready -- the manager had answered a question nobody
# asked.


def _saturated_host(monkeypatch):
    """Make this host as busy as a host is allowed to look."""
    monkeypatch.setattr(os, "getloadavg", lambda: (1000.0, 1000.0, 1000.0))
    monkeypatch.setattr(os, "cpu_count", lambda: 1)


#: The declared budget the readiness-ceiling cases work with.
#:
#: A tenth of a second: small enough that the cases stay fast, and
#: small enough that a deadline three times too wide is still a
#: visible difference.  It is a **literal on purpose** -- these cases
#: are about a wait that has to *fail*, and a budget that grew with
#: the host's load would make the case wait longer the busier the
#: host is, which is the opposite of what it is about.
_CEILING_BUDGET_SECONDS = 0.1

#: The declared budget the "the widening never shortens" case works
#: with: a service that answers well inside it has to be ready.
_FLOOR_BUDGET_SECONDS = 0.2


def _answers_after(monkeypatch, seconds: float):
    """A service that answers -- but only once *seconds* have passed."""
    def _answering(decl):
        time.sleep(seconds)
        return True

    monkeypatch.setattr(sm, "_service_is_answering", _answering)
    monkeypatch.setattr(
        sm, "data_plane_evidence", lambda port: sm.DataPlaneEvidence(),
    )


def _never_answers(monkeypatch):
    """A service that never answers -- so the wait runs to its deadline.

    The wait ends for exactly three reasons: the service answers, the
    child dies, or the deadline passes.  With no answer and no child,
    the deadline is the only thing that can end the wait -- which
    makes the wait's own duration a reading of the deadline it used.
    """
    monkeypatch.setattr(sm, "_service_is_answering", lambda decl: False)


def _tight_poll(monkeypatch):
    """Ask the wait to poll often, so its deadline is read tightly.

    The poll interval is how late the waiter can notice that its own
    deadline has passed: it overshoots by up to one interval.  Polling
    every ten milliseconds keeps that overshoot far below the
    tolerance the assertions below use -- so what they measure is the
    deadline, and not the polling.
    """
    monkeypatch.setattr(sm, "_READY_POLL_INTERVAL", 0.01)


def _observe_the_internal_wait(monkeypatch) -> dict:
    """Wrap the internal readiness waiter in a spy that **delegates**.

    The spy records the budget the wrapper handed down and then runs
    the **real** waiter, so the deadline that shows up in the evidence
    is the one the production code actually ran on.

    A spy that *replaced* the waiter would only ever see the number
    the wrapper handed down -- which is a different fact, and is
    exactly what a second widening inside the waiter slips past: the
    wrapper's number stays correct while the deadline the waiter used
    grows underneath it.
    """
    seen: dict = {}
    original = sm._wait_ready_with_evidence

    def _spy(decl, timeout_seconds=None):
        seen["timeout"] = timeout_seconds
        ready, evidence = original(decl, timeout_seconds)
        seen["ready"] = ready
        seen["evidence"] = evidence
        return ready, evidence

    monkeypatch.setattr(sm, "_wait_ready_with_evidence", _spy)
    return seen


def test_the_readiness_deadline_never_exceeds_three_times_the_declared_budget(
    monkeypatch,
):
    """The declared budget is a ceiling, not a suggestion.

    The host may stretch a second into eight, and the host may be so
    busy that one poll costs a whole second -- but the wait still runs
    on at most three times the budget the caller declared.  A service
    that answers after that is late, and a manager that calls it ready
    has answered a question nobody asked.
    """
    monkeypatch.setenv(sm.HOST_TIMING_SKEW_ENV, "8.0")
    _saturated_host(monkeypatch)
    _answers_after(monkeypatch, 0.5)

    decl = _decl(ready_timeout_seconds=_CEILING_BUDGET_SECONDS)
    ready, _evidence = sm.wait_until_ready_with_evidence(
        decl, timeout_seconds=_CEILING_BUDGET_SECONDS,
    )

    assert ready is False, (
        "a service that answered 0.5s into a 0.1s budget was reported as "
        "ready: the budget is the caller's, and the deadline may not "
        f"exceed {sm._READY_TIMEOUT_MAX_FACTOR}x it"
    )


def test_the_readiness_budget_is_widened_once_on_the_whole_path(monkeypatch):
    """The budget is adjusted once -- not once per layer of the path.

    The host's timing skew and the host's load are two widenings of
    the same number.  Applied one after the other they multiply: a
    host twice as slow, on a host three times as busy as it is wide,
    waited 0.6s for a 0.1s budget while the caller was told 0.1s.
    The wait is widened against the **declared** budget, once.
    """
    monkeypatch.setenv(sm.HOST_TIMING_SKEW_ENV, "2.0")
    _saturated_host(monkeypatch)
    _answers_after(monkeypatch, 0.4)

    decl = _decl(ready_timeout_seconds=_CEILING_BUDGET_SECONDS)
    ready, _evidence = sm.wait_until_ready_with_evidence(
        decl, timeout_seconds=_CEILING_BUDGET_SECONDS,
    )

    assert ready is False, (
        "the readiness budget was widened twice: the host's timing skew "
        "and the host's load were both applied to the same number, and "
        "a service that answered 0.4s into a 0.1s budget was reported "
        "as ready"
    )


def test_the_declaration_s_own_budget_obeys_the_same_ceiling(monkeypatch):
    """A wait that is given no budget uses the declaration's.

    The declaration's ``ready_timeout_seconds`` is a declared budget
    like any other, and it is the one the wait falls back on when the
    caller names none.  It gets the same ceiling.
    """
    monkeypatch.setenv(sm.HOST_TIMING_SKEW_ENV, "2.0")
    _saturated_host(monkeypatch)
    _answers_after(monkeypatch, 0.4)

    decl = _decl(ready_timeout_seconds=_CEILING_BUDGET_SECONDS)
    ready, _evidence = sm.wait_until_ready_with_evidence(decl)

    assert ready is False, (
        "the declaration's own readiness budget was widened past the "
        "ceiling: a service that answered 0.4s into a 0.1s declared "
        "budget was reported as ready"
    )


def test_the_readiness_deadline_is_never_shorter_than_the_declared_budget(
    monkeypatch,
):
    """The widening never shortens the budget.

    The declared value is the floor the caller asked for: a host that
    keeps time and has capacity to spare gives the wait exactly what
    was declared -- and a service that answers inside that budget is
    ready.
    """
    monkeypatch.setenv(sm.HOST_TIMING_SKEW_ENV, "1.0")
    monkeypatch.setattr(os, "getloadavg", lambda: (0.5, 0.5, 0.5))
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    _answers_after(monkeypatch, 0.05)

    decl = _decl(ready_timeout_seconds=_FLOOR_BUDGET_SECONDS)
    ready, _evidence = sm.wait_until_ready_with_evidence(
        decl, timeout_seconds=_FLOOR_BUDGET_SECONDS,
    )

    assert ready is True, (
        "a service that answered 0.05s into a 0.2s budget must be ready: "
        "the widening may grow the budget, it may not shrink it"
    )


def test_the_wrapper_hands_the_wait_a_budget_that_is_already_capped(
    monkeypatch,
):
    """The number the wait is given is the deadline it will keep.

    The wrapper hands the internal wait the **effective** budget: the
    declared one, widened once and capped.  A number that is handed
    down still to be widened is how the same budget came to be
    adjusted three times over.
    """
    seen: dict = {}

    def _fake_wait(decl, timeout_seconds=None):
        seen["timeout"] = timeout_seconds
        return True, None

    monkeypatch.setenv(sm.HOST_TIMING_SKEW_ENV, "8.0")
    _saturated_host(monkeypatch)
    monkeypatch.setattr(sm, "_wait_ready_with_evidence", _fake_wait)
    decl = _decl(ready_timeout_seconds=READY_TIMEOUT_SECONDS)
    sm.wait_until_ready(decl, float(READY_TIMEOUT_SECONDS))

    assert seen["timeout"] == pytest.approx(
        READY_TIMEOUT_SECONDS * sm._READY_TIMEOUT_MAX_FACTOR,
    ), seen


# ---------------------------------------------------------------------------
# The deadline the waiter itself runs on
# ---------------------------------------------------------------------------
#
# The wrapper hands the internal waiter a budget, and the waiter turns
# that budget into a deadline.  Two facts have to hold at once: the
# number handed down is the capped budget, and the deadline the waiter
# used is *that* number -- not a wider one it derived for itself.
#
# The second fact is the one that is easy to fake.  Watching only the
# number the wrapper hands down says nothing about the deadline the
# waiter used, and a waiter that widens the budget once more -- once
# more against the host's load -- keeps that number correct while the
# deadline underneath it grows.  So the tests below watch the waiter
# run, and read the deadline off the evidence it leaves behind.

#: How much later than the deadline the waiter may notice it.
#:
#: The waiter polls, so it notices its deadline at the next poll, not
#: at the deadline.  The tolerance covers that one poll -- and only
#: that: it is far smaller than the distance to the next interesting
#: deadline, so a deadline that was widened again cannot hide inside
#: it.
_DEADLINE_TOLERANCE_SECONDS = 0.15


def test_the_readiness_deadline_never_exceeds_the_declared_budget_times_the_ceiling(
    monkeypatch,
):
    """The deadline the waiter runs on is the declared budget, capped.

    The host's timing skew (up to 8x) and the host's load (up to 3x)
    are two reasons to widen a budget -- and applied one after the
    other they multiply into 24x.  The wait may run on at most
    :data:`_READY_TIMEOUT_MAX_FACTOR` times the budget the caller
    declared, and it is the waiter's **own** deadline that has to say
    so.
    """
    monkeypatch.setenv(sm.HOST_TIMING_SKEW_ENV, "8.0")
    _saturated_host(monkeypatch)
    _tight_poll(monkeypatch)
    _never_answers(monkeypatch)
    seen = _observe_the_internal_wait(monkeypatch)

    declared = _CEILING_BUDGET_SECONDS
    decl = _decl(ready_timeout_seconds=declared)
    ready, evidence = sm.wait_until_ready_with_evidence(
        decl, timeout_seconds=declared,
    )

    cap = declared * sm._READY_TIMEOUT_MAX_FACTOR
    assert ready is False, "the service never answered, so it is not ready"
    assert seen["timeout"] == pytest.approx(cap), (
        f"the budget handed to the waiter was not the capped one: {seen}"
    )
    assert evidence.waited_seconds is not None, (
        f"the waiter left no record of how long it waited: {seen}"
    )
    assert evidence.waited_seconds <= cap + _DEADLINE_TOLERANCE_SECONDS, (
        f"the waiter ran on {evidence.waited_seconds}s for a budget of "
        f"{cap}s: the deadline was widened past the ceiling"
    )


def test_the_readiness_deadline_is_the_declared_budget_on_a_quiet_host(
    monkeypatch,
):
    """A host that keeps time and has room is given exactly what it declared.

    Nothing has to be widened for such a host -- neither its timing nor
    its load -- so the wait runs on the declared budget, and the
    waiter's own deadline says the same thing.
    """
    monkeypatch.delenv(sm.HOST_TIMING_SKEW_ENV, raising=False)
    monkeypatch.setenv(sm.HOST_TIMING_MEASURABLE_ENV, "1")
    monkeypatch.setattr(os, "getloadavg", lambda: (0.5, 0.5, 0.5))
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    _tight_poll(monkeypatch)
    _never_answers(monkeypatch)
    seen = _observe_the_internal_wait(monkeypatch)

    declared = _FLOOR_BUDGET_SECONDS
    decl = _decl(ready_timeout_seconds=declared)
    ready, evidence = sm.wait_until_ready_with_evidence(
        decl, timeout_seconds=declared,
    )

    assert ready is False, "the service never answered, so it is not ready"
    assert seen["timeout"] == pytest.approx(declared), (
        f"a quiet host was given a budget other than the declared one: {seen}"
    )
    assert evidence.waited_seconds is not None, (
        f"the waiter left no record of how long it waited: {seen}"
    )
    assert evidence.waited_seconds <= declared + _DEADLINE_TOLERANCE_SECONDS, (
        f"the waiter ran on {evidence.waited_seconds}s for a declared "
        f"budget of {declared}s: the deadline was widened on a quiet host"
    )
    assert evidence.waited_seconds >= declared - _DEADLINE_TOLERANCE_SECONDS, (
        f"the waiter ran on {evidence.waited_seconds}s for a declared "
        f"budget of {declared}s: the deadline was shortened"
    )


def test_the_readiness_budget_is_adjusted_exactly_once(monkeypatch):
    """The budget is adjusted once -- and the waiter runs on that number.

    The wrapper hands the internal waiter a budget that has already
    been widened against this host and capped.  The waiter must run on
    **that** number: a waiter that widens it once more -- once more
    against the host's load -- turns a 0.6s budget into a 1.8s wait,
    and a service that answers late is reported as ready.

    So both ends of the handoff are watched: the number the wrapper
    hands down, and the deadline the waiter itself ran on.  The second
    one is what a spy that *replaced* the waiter could never have
    seen.
    """
    monkeypatch.delenv(sm.HOST_TIMING_SKEW_ENV, raising=False)
    monkeypatch.setenv(sm.HOST_TIMING_MEASURABLE_ENV, "1")
    _saturated_host(monkeypatch)
    _tight_poll(monkeypatch)
    _never_answers(monkeypatch)
    seen = _observe_the_internal_wait(monkeypatch)

    declared = _FLOOR_BUDGET_SECONDS
    decl = _decl(ready_timeout_seconds=declared)
    ready, evidence = sm.wait_until_ready_with_evidence(
        decl, timeout_seconds=declared,
    )

    budget = declared * sm._READY_TIMEOUT_MAX_FACTOR
    assert ready is False, "the service never answered, so it is not ready"
    # (a) the number handed down is the capped budget ...
    assert seen["timeout"] == pytest.approx(budget), (
        f"the budget handed to the waiter was not the capped one: {seen}"
    )
    # (b) ... and the deadline the waiter used is that same number.
    assert evidence.waited_seconds is not None, (
        f"the waiter left no record of how long it waited: {seen}"
    )
    assert evidence.waited_seconds <= budget + _DEADLINE_TOLERANCE_SECONDS, (
        f"the waiter ran on {evidence.waited_seconds}s for a budget of "
        f"{budget}s: the budget was adjusted a second time inside the "
        f"waiter"
    )
    assert evidence.waited_seconds >= budget - _DEADLINE_TOLERANCE_SECONDS, (
        f"the waiter ran on {evidence.waited_seconds}s for a budget of "
        f"{budget}s: the deadline was shortened"
    )


def test_the_readiness_budget_ceiling_is_a_named_point(monkeypatch):
    """The ceiling is a point a review can point at.

    The upper bound of a declared readiness budget used to live
    inline inside the calculation, so "the ceiling" was a number
    buried in an expression -- something no review could cite by
    name, and something a second copy of the same bound could
    quietly drift away from.

    So the bound is a named point of its own, and two things are
    checked here: what that point answers, and that the calculation
    actually consults it.  A named point that answers the right
    number but is not the one the deadline is bounded by would pin
    nothing at all -- so the second half of this case lowers the
    named point and watches the deadline follow it down.
    """
    declared = _CEILING_BUDGET_SECONDS

    assert sm._readiness_budget_ceiling(declared) == pytest.approx(
        declared * sm._READY_TIMEOUT_MAX_FACTOR,
    ), "the named ceiling is not the declared budget times the max factor"

    # A host whose timing skew (8x) and load (3x) both want to widen
    # the budget -- 24x, far past the ceiling -- still gets the
    # declared budget times the max factor, and nothing more.
    monkeypatch.setenv(sm.HOST_TIMING_SKEW_ENV, "8.0")
    _saturated_host(monkeypatch)

    assert sm._readiness_wait_budget_seconds(declared) == pytest.approx(
        sm._readiness_budget_ceiling(declared),
    ), "the effective deadline is not bounded by the named ceiling"

    # And the named point is the one the deadline is bounded by: a
    # ceiling lowered to another number lowers the deadline with it.
    # A calculation carrying its own copy of the bound would answer
    # the same as above and ignore this.
    monkeypatch.setattr(
        sm, "_readiness_budget_ceiling", lambda value: value * 1.5,
    )
    assert sm._readiness_wait_budget_seconds(declared) == pytest.approx(
        declared * 1.5,
    ), "the effective deadline ignores the named ceiling"


def test_a_stop_never_signals_a_group_the_target_does_not_lead(
    tmp_path: Path, monkeypatch,
):
    """A group is only signalled when the target leads it.

    The service's group is recorded when the child has made itself a
    group leader.  When it has not — the wait gave up, or the kernel
    recycled the pid — the group the number happens to be in belongs to
    somebody else: the caller's own group, or a stranger's.  Signalling
    that group takes processes this stop never judged, which is how a
    stop turns into a second bug: the CI run died of a SIGTERM nobody
    in the repo sent.
    """
    groups: List[Tuple[int, int]] = []
    pids: List[Tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: groups.append((int(pgid), int(sig))))
    monkeypatch.setattr(os, "kill", lambda pid, sig: pids.append((int(pid), int(sig))))

    # The recorded group belongs to a life that is gone; the pid now
    # sits in a group of somebody else's.
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: 44712)
    runtime = sm.ServiceRuntime(name="stub", port=45991, start_cmd="true", cwd=".")
    runtime.pid = 4242
    runtime.pgid = 42058

    sm.stop_service(runtime, grace_seconds=0.2)

    assert not groups, (
        f"the stop signalled a group the target does not lead: {groups}"
    )


def test_a_group_the_target_still_leads_is_signalled(
    tmp_path: Path, monkeypatch,
):
    """The fix does not turn the stop into a no-op.

    A service that is still running and still leads its own group is
    stopped through that group, exactly as before.

    The group signal is the wider of the two signals, so it needs the
    wider proof: the leader has to be placeable in time (2026-11-03,
    VP-018, L2).  The runtime therefore carries the start time it
    recorded, and the probe reports the same one for the live pid.
    """
    groups: List[Tuple[int, int]] = []
    pids: List[Tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: groups.append((int(pgid), int(sig))))
    monkeypatch.setattr(os, "kill", lambda pid, sig: pids.append((int(pid), int(sig))))
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: 4242)
    monkeypatch.setattr(
        sm,
        "probe_process_identity",
        lambda pid: ProcessIdentity(
            pid=4242,
            create_time=1_700_000_000.5,
            pgid=4242,
        ),
    )

    runtime = sm.ServiceRuntime(name="stub", port=45992, start_cmd="true", cwd=".")
    runtime.pid = 4242
    runtime.pgid = 4242
    runtime.start_epoch = 1_700_000_000.5

    sm.stop_service(runtime, grace_seconds=0.2)

    assert groups == [(4242, int(signal.SIGTERM))], (
        f"the stop did not signal the group the service leads: {groups}"
    )


def test_a_stop_falls_back_to_the_pid_when_no_group_can_be_proved(
    tmp_path: Path, monkeypatch,
):
    """Without a provable group the stop still stops the process.

    The group is the thing that cannot be guessed; the pid is the
    thing the round recorded.  The stop degrades to the pid rather
    than signalling a group nobody can prove.
    """
    groups: List[Tuple[int, int]] = []
    pids: List[Tuple[int, int]] = []
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: groups.append((int(pgid), int(sig))))
    monkeypatch.setattr(os, "kill", lambda pid, sig: pids.append((int(pid), int(sig))))
    # A stranger's group: the pid is in it, but it does not lead it.
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: 99999)

    runtime = sm.ServiceRuntime(name="stub", port=45993, start_cmd="true", cwd=".")
    runtime.pid = 4242
    runtime.pgid = None

    sm.stop_service(runtime, grace_seconds=0.2)

    assert not groups, (
        f"the stop signalled a group it could not prove: {groups}"
    )
    assert (4242, int(signal.SIGTERM)) in pids, (
        f"the stop did not signal the process it was asked to stop: {pids}"
    )


def test_the_gate_hands_its_host_timing_verdict_to_the_code_it_runs(
    tmp_path: Path,
):
    """The gate measures the host, and the code it runs is told.

    A readiness budget written on an idle machine is a budget written
    for the wrong machine: on the host that failed the round-4 gate a
    50 ms sleep took 194 ms, and every service that was "not ready"
    was measured against a clock that does not keep time.  The gate
    already measures the host (``host timing probe``); what was missing
    is that the answer never reached the code under test.

    So the gate exports the verdict — ``PDT_HOST_TIMING_MEASURABLE`` —
    and the factor it implies — ``PDT_HOST_TIMING_SKEW`` — into the
    environment of every phase it runs, and the readiness budget reads
    it from there.
    """
    repo_root = _BACKEND_DIR.parent
    gate = repo_root / "scripts" / "run_tests.sh"
    assert gate.exists(), f"the gate script is not where it belongs: {gate}"

    log = tmp_path / "env.log"
    stub = tmp_path / "fake_pytest"
    stub.write_text(
        "#!/bin/sh\n"
        "printf '%s|%s\\n' \"${PDT_HOST_TIMING_MEASURABLE:-}\" "
        "\"${PDT_HOST_TIMING_SKEW:-}\" >> \"$PDT_STUB_LOG\"\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)

    env = dict(os.environ)
    env["PYTEST_BIN"] = str(stub)
    env["PDT_STUB_LOG"] = str(log)
    for name in ("PDT_HOST_TIMING_MEASURABLE", "PDT_HOST_TIMING_SKEW",
                 "PDT_RUN_TESTS_DRY_RUN"):
        env.pop(name, None)

    completed = subprocess.run(
        ["bash", str(gate), "--lane", "unit"],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        env=env,
        timeout=300,
    )
    assert completed.returncode == 0, (
        f"the unit lane produced exit code {completed.returncode}:\n"
        + completed.stdout
        + completed.stderr
    )
    recorded = [
        line for line in log.read_text(encoding="utf-8").splitlines() if line
    ]
    assert recorded, (
        "the gate ran no phase, so nothing could have been told to it:\n"
        + completed.stdout
        + completed.stderr
    )
    measurable, _, skew = recorded[0].partition("|")
    assert measurable in ("0", "1"), (
        f"the gate did not tell the code whether the host can measure time: "
        f"{recorded[0]!r}"
    )
    assert skew, (
        f"the gate told the code the verdict but not the factor: "
        f"{recorded[0]!r}"
    )
    assert float(skew) >= 1.0, (
        f"the factor the gate handed down is not a factor: {recorded[0]!r}"
    )


@pytest.mark.parametrize("lane", ["unit", "e2e", "wallclock"])
def test_every_phase_the_gate_runs_is_told_the_host_timing_verdict(
    tmp_path: Path, lane: str,
):
    """Every phase the gate runs is measured before it runs.

    The budget a phase runs on has to survive the load *while the phase
    runs*, so the host is measured before **each** phase — not once for
    the whole run, and not once for the first phase only.  A phase that
    ran unmeasured was running on a budget written for somebody else's
    machine: on the host that failed the round-4 gate a 50 ms sleep
    took 194 ms.

    All three lanes are checked, because a measurement written by hand
    at each phase's call site is a measurement the next phase added to
    the gate will forget.  The wall-clock phase ran unmeasured for
    exactly that reason: the two calls that existed sat at the call
    sites of the first two phases, and the third phase had none.
    """
    repo_root = _BACKEND_DIR.parent
    gate = repo_root / "scripts" / "run_tests.sh"
    assert gate.exists(), f"the gate script is not where it belongs: {gate}"

    log = tmp_path / "env.log"
    stub = tmp_path / "fake_pytest"
    stub.write_text(
        "#!/bin/sh\n"
        "printf '%s|%s\\n' \"${PDT_HOST_TIMING_MEASURABLE:-}\" "
        "\"${PDT_HOST_TIMING_SKEW:-}\" >> \"$PDT_STUB_LOG\"\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)

    env = dict(os.environ)
    env["PYTEST_BIN"] = str(stub)
    env["PDT_STUB_LOG"] = str(log)
    # The verdict is forced so the measurement is the same on every
    # host: what is under test is *that* the phase is measured, not
    # what this machine's clock says today.
    env["PDT_HOST_TIMING_PROBE"] = "pass"
    for name in ("PDT_HOST_TIMING_MEASURABLE", "PDT_HOST_TIMING_SKEW",
                 "PDT_HOST_MEASURABLE", "PDT_RUN_TESTS_DRY_RUN"):
        env.pop(name, None)

    completed = subprocess.run(
        ["bash", str(gate), "--lane", lane],
        capture_output=True,
        text=True,
        cwd=str(repo_root),
        env=env,
        timeout=300,
    )
    assert completed.returncode == 0, (
        f"the {lane} lane produced exit code {completed.returncode}:\n"
        + completed.stdout
        + completed.stderr
    )
    recorded = [
        line for line in log.read_text(encoding="utf-8").splitlines() if line
    ]
    assert recorded, (
        f"the {lane} lane ran no phase, so nothing could have been told "
        f"to it:\n"
        + completed.stdout
        + completed.stderr
    )
    for record in recorded:
        measurable, _, skew = record.partition("|")
        assert measurable in ("0", "1"), (
            f"the {lane} lane ran a phase that was not told whether the "
            f"host can measure time: {record!r}\n"
            + completed.stdout
            + completed.stderr
        )
        assert skew, (
            f"the {lane} lane ran a phase that was told the verdict but "
            f"not the factor: {record!r}\n"
            + completed.stdout
            + completed.stderr
        )
        assert float(skew) >= 1.0, (
            f"the {lane} lane ran a phase with a factor that is not a "
            f"factor: {record!r}\n"
            + completed.stdout
            + completed.stderr
        )


def test_the_ci_runner_hands_the_host_timing_signal_to_the_code_it_runs():
    """The runner's subprocess environment carries the host's timing.

    The runner is what spawns the code under test, so the signal has
    to be in the environment it hands down: the readiness budget reads
    it from there, and a run whose budget was decided on a host that
    cannot keep time has to say so.
    """
    import verification_ci_runner as vcr

    env = vcr.ci_subprocess_env()
    measurable = env.get("PDT_HOST_TIMING_MEASURABLE")
    assert measurable in ("0", "1"), (
        "the runner did not tell the code it runs whether the host can "
        f"measure time: {measurable!r}"
    )
    skew = env.get("PDT_HOST_TIMING_SKEW")
    assert skew, "the runner did not hand the factor down"
    assert float(skew) >= 1.0, (
        f"the factor the runner handed down is not a factor: {skew!r}"
    )


# The kill audit, and the pids a stop must never name.
#
# A gate run that ends with the pytest process killed by a SIGTERM names
# no sender: the stderr says ``Terminated: 15`` and nothing else, and
# "who sent it" has nothing to look at.  Two things close that gap.
#
# The first is the audit: every ``os.kill`` and every ``os.killpg`` a
# process makes is written down -- target, signal, and the stack that
# asked for it -- *before* the signal goes out, because a signal can take
# the evidence with it.
#
# The second is the narrowing: a stop must never signal the process that
# asked for it, nor one of its ancestors.  A group is already refused
# when it holds them (see
# ``test_kill_service_refuses_a_group_that_holds_the_callers_ancestor``);
# the pids were not, and a pid is what a stop falls back to when the
# group is refused.
# ---------------------------------------------------------------------------


def _kill_audit_records(directory: Path) -> List[dict]:
    """Every kill record written under *directory*, oldest first."""
    records: List[dict] = []
    for path in sorted(directory.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
    return records


def test_every_kill_is_written_down_with_its_target_and_signal(
    tmp_path: Path, monkeypatch,
):
    """A plain ``os.kill`` must leave a record naming what it aimed at.

    Signal 0 -- the existence check -- so that proving the recorder works
    costs no process its life.
    """
    monkeypatch.setenv("PDT_KILL_AUDIT_DIR", str(tmp_path))

    os.kill(os.getpid(), 0)

    records = _kill_audit_records(tmp_path)
    mine = [
        r
        for r in records
        if r.get("kind") == "kill" and r.get("target") == os.getpid()
    ]
    assert mine, (
        "os.kill reached the kernel and nothing was written down about "
        f"it; the records under {tmp_path} were: {records!r}"
    )
    assert mine[-1].get("signal") == 0


def test_every_group_kill_is_written_down_with_its_target_and_signal(
    tmp_path: Path, monkeypatch,
):
    """A group kill is written down too.

    ``pgid=2`` and signal 0: an ordinary group, and a call that resolves
    the group without delivering anything to it.
    """
    monkeypatch.setenv("PDT_KILL_AUDIT_DIR", str(tmp_path))

    try:
        os.killpg(2, 0)
    except OSError:
        pass

    records = _kill_audit_records(tmp_path)
    mine = [
        r for r in records if r.get("kind") == "killpg" and r.get("target") == 2
    ]
    assert mine, (
        "os.killpg reached the kernel and nothing was written down "
        f"about it; the records under {tmp_path} were: {records!r}"
    )
    assert mine[-1].get("signal") == 0


def test_the_kill_record_names_the_caller_and_not_the_hook(
    tmp_path: Path, monkeypatch,
):
    """The stack in the record is the caller's, so the record is evidence.

    A record that only said "the audit hook saw it" would name no call
    site, and the whole point of the file is to name one.
    """
    monkeypatch.setenv("PDT_KILL_AUDIT_DIR", str(tmp_path))

    os.kill(os.getpid(), 0)

    records = _kill_audit_records(tmp_path)
    mine = [r for r in records if r.get("kind") == "kill"]
    assert mine, "nothing was written down"
    assert "test_service_manager" in (mine[-1].get("stack") or ""), (
        "the record's stack does not name the calling test: "
        f"{mine[-1].get('stack')!r}"
    )


def test_kill_service_never_signals_the_caller_itself(
    tmp_path: Path, monkeypatch,
):
    """A stop must never signal the process that asked for it.

    The group is already refused when it holds the caller; the pid is
    what the stop falls back to, and a fallback that lands on the caller
    is the caller killing itself with a signal it never sent.
    """
    signalled: List[tuple] = []
    monkeypatch.setattr(
        sm.os, "kill", lambda pid, sig: signalled.append(("kill", pid, sig))
    )
    monkeypatch.setattr(
        sm.os, "killpg", lambda pgid, sig: signalled.append(("killpg", pgid, sig))
    )

    runtime = sm.ServiceRuntime(name="self", port=0, pid=os.getpid())
    result = sm.kill_service(
        runtime,
        caller="test_service_manager",
        reason="the caller is the target",
        plan_dir=tmp_path,
    )

    assert signalled == [], (
        f"the stop signalled the process that asked for it: {signalled!r}"
    )
    assert result["signalled"] == []
    assert os.getpid() in result.get("refused_pids", []), (
        f"the refusal was not recorded: {result!r}"
    )


def test_kill_service_never_signals_an_ancestor_of_the_caller(
    tmp_path: Path, monkeypatch,
):
    """A stop must never signal one of the caller's ancestors either.

    The shell that owns the test session is an ancestor of the process
    that asks for the stop; a signal that reaches it takes the session
    with it.
    """
    signalled: List[tuple] = []
    monkeypatch.setattr(
        sm.os, "kill", lambda pid, sig: signalled.append(("kill", pid, sig))
    )
    monkeypatch.setattr(
        sm.os, "killpg", lambda pgid, sig: signalled.append(("killpg", pgid, sig))
    )

    parent = os.getppid()
    runtime = sm.ServiceRuntime(name="parent", port=0, pid=parent)
    result = sm.kill_service(
        runtime,
        caller="test_service_manager",
        reason="the caller's ancestor is the target",
        plan_dir=tmp_path,
    )

    assert signalled == [], (
        f"the stop signalled an ancestor of the caller: {signalled!r}"
    )
    assert result["signalled"] == []
    assert parent in result.get("refused_pids", []), (
        f"the refusal was not recorded: {result!r}"
    )


# ---------------------------------------------------------------------------
# The port a test's service gets
# ---------------------------------------------------------------------------
#
# A port the kernel hands out is not a port a test keeps: the probe
# socket is closed before the number is returned, so from that moment on
# the port belongs to nobody and anybody may take it.  In a parallel run
# that anybody is the worker next door -- running the same test, with the
# same fixture -- and the two of them then fight over one port.
#
# The service that loses that fight never comes up.  And the stop that
# follows does not only take the loser: a stop re-probes the port it
# declared, and the process it finds there matches the declaration, so
# the neighbour's stop takes the winner with it.  A service that was
# stopped by somebody else's stop is a service that *died*, and the
# round is told it died.
#
# So the ports of a run are partitioned.  Every worker owns a block of
# its own, and one counter per process hands the ports out, so two
# callers in the same worker never get the same number -- not even two
# callers in two different modules.  That is why the counter lives here
# and the other service tests borrow it: a counter per module would hand
# the same number to two modules of the same worker, which is the
# collision this is here to remove.
#
# The blocks sit below the ephemeral range of every platform this runs
# on (32768 and up on Linux, 49152 and up on macOS and Windows), so the
# kernel cannot hand one of them out for an outgoing connection while
# the service is binding it.


def test_the_port_range_does_not_meet_the_range_of_the_pre_fix_allocator(
    monkeypatch,
) -> None:
    """Two suites on one machine must not draw the same port.

    The partition above keeps two **workers of one run** apart.  It does
    not keep two **runs** apart: the blocks are numbered from a fixed
    start, so a suite that still runs the pre-fix allocator draws the
    same numbers as this one.  The two suites then fight over one port,
    and the fight has the shape described above -- the neighbour's stop
    re-probes the port, finds the winner, sees a command line that
    matches its own declaration, and takes it with it (2026-11-03,
    VP-018).

    So the allocator works in a range of its own, above the one the
    pre-fix allocator used.  The two must not meet; that is the whole
    of the fix, and it is a fix in the *harness*: the stop path can only
    refuse to kill a stranger once the stop path knows about it, and a
    suite that runs the pre-fix code does not.
    """
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    port = _free_port()

    low, high = _PRE_FIX_PORT_RANGE
    assert not (low <= port < high), (
        f"port {port} is inside the range the pre-fix allocator used "
        f"({low}-{high - 1}); two allocators that share a port also share "
        f"a stop, and one suite's stop takes the other's service"
    )


def test_two_workers_do_not_draw_the_same_port(monkeypatch):
    """The port of one worker must not be the port of another.

    A port the kernel hands out is not a port a test keeps: the probe
    socket is closed before the number is returned, so the port is
    unowned from that moment on and anybody can take it.  In a parallel
    run that anybody is the worker next door -- running the same test,
    with the same fixture -- and the two of them then fight over one
    port, which is how a service ends up not serving at all.

    So the ports of a run are partitioned by worker, and this pins that
    the two partitions do not meet.
    """
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    first = _free_port()
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw3")
    second = _free_port()

    assert first != second, (
        f"two workers drew the same port {first}; the ports of a run are "
        f"partitioned by worker so that they cannot compete for one"
    )


def test_a_worker_only_draws_ports_from_its_own_block(monkeypatch):
    """A worker's ports come from its own block, and from nowhere else.

    The block is the unit of ownership: it is what keeps two workers
    apart, so a port from outside the block belongs to somebody else.
    """
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw5")
    port = _free_port()

    base = _PORT_BLOCK_START + 5 * _PORT_BLOCK_SIZE
    assert base <= port < base + _PORT_BLOCK_SIZE, (
        f"worker 5 drew port {port}, which is outside its own block "
        f"{base}-{base + _PORT_BLOCK_SIZE - 1}"
    )


def test_a_port_is_never_handed_out_twice():
    """One process hands every port out once.

    The counter is shared by every module of the worker, so a port that
    one module has taken is not offered to the next one -- two modules
    of the same worker drawing the same number is the collision that
    made one module's stop kill the other's service.
    """
    ports = [_free_port() for _ in range(8)]

    assert len(set(ports)) == len(ports), (
        f"the same port was handed out twice: {ports}"
    )


def test_the_port_is_below_the_ephemeral_range(monkeypatch):
    """The port is one the kernel will not hand out on its own.

    The ephemeral range is where the kernel takes ports from for an
    outgoing connection (32768 and up on Linux, 49152 and up on macOS
    and Windows).  A port out of that range cannot be taken away from
    the service while the service is binding it.
    """
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    port = _free_port()

    assert port < 32768, (
        f"port {port} is inside the ephemeral range; a port of this "
        f"partition has to sit below it"
    )


def test_a_port_that_something_answers_on_is_not_handed_out(monkeypatch):
    """A port somebody is serving on is not handed out.

    The check is what makes the number usable: a port that something
    answers on is not a port the service can bind, and a service that
    cannot bind never comes up.
    """
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw9")
    taken = _free_port()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", taken))
        sock.listen(1)
        port = _free_port()

    assert port != taken, (
        f"port {taken} was handed out while something was serving on it"
    )


def test_a_protected_port_is_never_handed_out(monkeypatch):
    """The backend's own ports are never handed out.

    Those three ports carry the backend's control plane; a service on
    one of them is a service that takes the backend down.
    """
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    for _ in range(16):
        assert _free_port() not in sm.PROTECTED_PORTS


def test_the_blocks_of_the_workers_of_a_run_do_not_meet():
    """Every worker of a run must get a block of its own.

    The partition is only a partition while there are enough blocks for
    the workers a run can have.  A run started with ``-n auto`` starts
    one worker per CPU, and how many CPUs the machine reports is not a
    number the allocator gets to assume: the machine that runs the
    tests and the machine the run is sized for are not the same
    machine, and a limit derived from the reported CPU count would
    hand two workers the same block -- the collision this partition
    exists to remove, back through the front door.
    """
    worker_count = 64
    bases = {_port_block_base(index) for index in range(worker_count)}

    assert len(bases) == worker_count, (
        f"{worker_count} workers share only {len(bases)} blocks; a run "
        f"needs one block per worker for the ports of the run to be "
        f"partitioned"
    )


# ---------------------------------------------------------------------------
# The deadline this module's services are given
# ---------------------------------------------------------------------------
#
# A service is a real process on a real port, and both its start-up and
# the cost of one probe get slower when the machine is busy.  A literal
# number of seconds is a threshold written for one machine on one quiet
# afternoon: on a host that carries a whole run's worth of workers,
# each of them starting a service, the same service needs longer to
# come up, and a deadline that knows nothing about the host measures
# the host instead of the service.
#
# So the deadline is the shared gate's answer.  The gate
# (``backend/tests/_host_load.py``) owns the limit that says how loaded
# this host is allowed to be, so one limit and one message format apply
# everywhere -- and the case is not skipped on a busy host: what is
# asserted here is what the service *does*, not how long it took, and
# the host that is too busy to measure is exactly the host whose case
# still has to run.


def test_the_readiness_budget_scales_with_the_host_load(monkeypatch):
    """A busy host must not be measured by a fixed deadline.

    The service is a real process on a real port, and both its
    start-up and the cost of one probe get slower when the machine is
    busy.  A deadline that knows nothing about the host measures the
    host instead of the service, and the case fails for a reason that
    has nothing to do with the code under test.

    So the budget follows the load -- and it follows the **shared
    gate's** limit, so that one limit and one message format apply
    everywhere.
    """
    monkeypatch.setattr(os, "getloadavg", lambda: (50.0, 40.0, 30.0))

    budget = _readiness_budget_seconds()

    assert budget > READY_BUDGET_SECONDS, (
        f"the readiness budget was {budget}s on a host whose load average "
        f"was 50; it must scale with the load"
    )


def test_the_readiness_budget_is_never_shorter_than_the_base(monkeypatch):
    """Scaling the budget must not shorten it.

    The budget a quiet host gets is the budget the deadline used to be.
    A longer wait for a service that is on its way up is patience, not
    a weaker assertion -- but a *shorter* one would be the opposite.
    """
    monkeypatch.setattr(os, "getloadavg", lambda: (0.0, 0.0, 0.0))

    assert _readiness_budget_seconds() == READY_BUDGET_SECONDS


def test_the_readiness_budget_stays_inside_its_ceiling(monkeypatch):
    """A scaled budget is still a budget.

    Without a ceiling a host that never settles would keep the case
    waiting; the ceiling keeps a service that is never coming up a
    failing case instead of a hanging one.
    """
    monkeypatch.setattr(
        os, "getloadavg", lambda: (100000.0, 100000.0, 100000.0)
    )

    assert _readiness_budget_seconds() <= READY_BUDGET_MAX_SECONDS


def test_no_readiness_deadline_in_this_module_is_a_wall_clock_literal():
    """Every readiness deadline in this module is the gate's answer.

    Two shapes of a deadline live in this module, and only one of them
    is allowed to be a literal:

      * a wait that has to **succeed** -- the service has to come up,
        and how long that takes is a property of the host, not of the
        code under test.  Such a wait is the shared gate's budget.
      * a wait that has to **fail** -- the service must *not* answer,
        and the point of the case is that it does not.  Such a wait is
        a second or two, and it stays a literal: a budget that grows
        with the load would make the case wait longer the busier the
        host is, which is the opposite of what it is about.

    So a literal of ten seconds or more is a wall-clock threshold
    written for one machine, and this pins that there is none.
    """
    source = Path(__file__).read_text(encoding="utf-8")

    declared = re.findall(r"ready_timeout_seconds\s*=\s*\d+", source)
    assert not declared, (
        "a readiness deadline in this module is a literal number of "
        f"seconds: {declared!r}; the deadline has to be the one the "
        "shared gate works out for the host the case is running on"
    )

    waited = [
        value
        for value in re.findall(r"timeout_seconds\s*=\s*(\d+)", source)
        if int(value) >= 10
    ]
    assert not waited, (
        "a readiness wait in this module is a wall-clock literal of ten "
        f"seconds or more: {waited!r}; a wait that has to succeed is the "
        "shared gate's budget"
    )


# ---------------------------------------------------------------------------
# The anchor has to travel with the record (2026-11-03, VP-018)
# ---------------------------------------------------------------------------
#
# The stop path's identity gate compares the start time of the live
# process with the start time the **record** carries.  A record that
# does not carry one leaves the gate nothing to compare against, and a
# gate with nothing to compare against is a gate that cannot refuse:
# the pid is signalled on the strength of the number alone.
#
# The ledger already knows when every service started — the row is
# written from the runtime, which took the anchor right after the
# spawn.  What was missing was the last step of the journey: the row's
# start time has to reach the runtime that the stop path builds.


def test_a_ledger_row_carries_its_start_time_into_the_runtime() -> None:
    """The runtime rebuilt from a ledger row knows when its service started.

    Without it the identity gate has nothing to compare the live
    process against, and a pid that the kernel has handed to somebody
    else is signalled on the strength of the number alone.
    """
    entry = _entry(pid=4242, pgid=4242, start_epoch=1_700_000_000.5)

    runtime = sm._runtime_from_ledger_entry(entry)

    assert runtime.start_epoch == 1_700_000_000.5, (
        "the start time of the service must survive the trip through the "
        f"ledger; got {runtime.start_epoch!r}"
    )


def test_the_ledger_evidence_carries_the_start_time_of_the_holder(tmp_path: Path) -> None:
    """The evidence about a leftover says when that leftover started.

    The reclaim path builds its runtime out of this evidence, so the
    start time has to be part of it — otherwise the reclaim stops a pid
    it cannot identify.
    """
    plan_dir = tmp_path / "plan"
    _write_ledger(plan_dir, [
        _entry(port=3000, pid=4242, start_epoch=1_700_000_000.5),
    ])
    decl = _decl(port=3000)
    probe = PortProbe(
        port=3000, listening=True, pids=[4242],
        cmdlines=["npx next dev -p 3000"],
    )

    evidence = sm._ledger_holder_evidence(plan_dir, decl, probe)

    assert evidence is not None, "the ledger row was not matched"
    assert evidence["start_epoch"] == 1_700_000_000.5, (
        "the evidence must say when the holder started; got "
        f"{evidence!r}"
    )


def test_the_reclaim_path_refuses_a_pid_the_ledger_says_was_recycled(
    tmp_path: Path, monkeypatch,
) -> None:
    """The ledger's start time is the reclaim path's anchor.

    The ledger says "pid 4242 started at 1.0".  The number is alive,
    but it started just now: the kernel handed the number to somebody
    else.  A reclaim that signals it kills an unrelated process on the
    strength of a row that is about a different life.
    """
    port = _free_port()
    decl = _decl(port=port, name="chart")

    # A live process that is not the one the ledger row is about.
    other = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
    )
    try:
        # The identity of the process has to be readable, or there is
        # nothing to compare the ledger's start time against.
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            identity = sm.probe_process_identity(other.pid)
            if identity is not None and identity.create_time is not None:
                break
            time.sleep(0.05)
        else:
            pytest.fail("the other process never became readable")

        evidence = {
            "source": "ledger",
            "plan_id": "plan-1",
            "pid": other.pid,
            "pgid": None,
            "start_epoch": 1.0,
            "start_cmd": decl.start_cmd,
            "cwd": str(tmp_path),
        }
        monkeypatch.setattr(
            sm, "start_service",
            lambda decl, project_dir: sm.ServiceRuntime(
                name=decl.name, port=decl.port,
            ),
        )

        sm._reclaim_leftover(decl, tmp_path, evidence)

        assert other.poll() is None, (
            "a pid the ledger says was recycled must not be signalled; it "
            f"was killed (exit code {other.poll()})"
        )
    finally:
        try:
            other.kill()
        except OSError:
            pass
        try:
            other.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - cleanup only
            pass


# ---------------------------------------------------------------------------
# The anchor is the kernel's record, not our clock (2026-11-03, VP-018, L2)
# ---------------------------------------------------------------------------
#
# The anchor — ``runtime.start_epoch`` — is the number the stop path
# compares the live process against, and that comparison tolerates two
# seconds (:data:`process_identity.CREATE_TIME_TOLERANCE`).
#
# The anchor is read on the **parent's** clock, right after the fork.
# Between the fork and that reading the parent can be descheduled: the
# root-cause report caught the anchor five seconds late once, which is
# more than twice the tolerance, and moving the reading up next to the
# fork only narrowed that window — it did not remove it.
#
# The kernel knows when the child started.  The anchor has to be its
# answer, and our own clock only when the kernel has none.


class _LateClock:
    """``time`` with the clock reading five seconds in the future.

    Only :mod:`service_manager` sees this clock — the rest of the
    process keeps the real one — so the test measures the service
    manager's own reading and nothing else.
    """

    def __init__(self, clock, delay: float) -> None:
        self._clock = clock
        self._delay = delay

    def time(self) -> float:
        return self._clock() + self._delay

    def __getattr__(self, name: str):
        return getattr(time, name)


def _late_clock(monkeypatch, delay: float = 5.0) -> None:
    """Make the service manager's own clock read five seconds late."""
    monkeypatch.setattr(sm, "time", _LateClock(time.time, delay))


def _stub_declaration(port: int):
    import sys as _sys

    script = (
        "import http.server,socketserver;"
        f"socketserver.TCPServer(('127.0.0.1',{port}),"
        "http.server.SimpleHTTPRequestHandler).serve_forever()"
    )
    return _decl(
        name="stub", port=port,
        start_cmd=f"{shlex.quote(_sys.executable)} -c {shlex.quote(script)}",
        ready_timeout_seconds=int(_readiness_budget_seconds(20)),
    )


@pytest.mark.timeout(120)
def test_the_anchor_is_the_kernel_s_own_record_and_not_our_clock(
    tmp_path: Path, monkeypatch,
) -> None:
    """A late reading of our own clock must not become the identity.

    The parent is descheduled for five seconds between the fork and the
    clock read — the shape of the failure the report found.  The anchor
    the service is recorded with still has to be the moment the service
    really started: an anchor five seconds late makes the identity gate
    call our own service "recycled" and refuse to stop it.
    """
    decl = _stub_declaration(_free_port())

    _late_clock(monkeypatch)

    runtime = sm.start_service(decl, tmp_path)
    try:
        assert runtime.pid, runtime.detail
        identity = sm.probe_process_identity(runtime.pid)
        if identity is None or identity.create_time is None:
            pytest.skip("the kernel cannot describe the process here")
        drift = abs(float(runtime.start_epoch) - float(identity.create_time))
        assert drift <= sm.CREATE_TIME_TOLERANCE, (
            "the anchor must be the kernel's own record of the child's "
            f"start, not a late reading of our clock: it is {drift:.3f}s "
            f"away from it, and the identity comparison only tolerates "
            f"{sm.CREATE_TIME_TOLERANCE}s"
        )
    finally:
        if runtime.pid:
            _force_cleanup(runtime.pid)


@pytest.mark.timeout(120)
def test_the_stop_path_still_signals_a_service_whose_clock_read_was_late(
    tmp_path: Path, monkeypatch,
) -> None:
    """A late anchor must not turn our own service into a stranger.

    The gate compares the live start time with the recorded one and
    refuses when the two disagree by more than the tolerance.  An anchor
    that is five seconds late makes the gate call our own service
    "recycled" — and then the service is never stopped, the port stays
    held, and the next round waits for a service that is not coming.
    """
    decl = _stub_declaration(_free_port())

    _late_clock(monkeypatch)

    runtime = sm.start_service(decl, tmp_path)
    try:
        assert runtime.ready is True, runtime.detail
        if sm.probe_process_identity(runtime.pid) is None:
            pytest.skip("the kernel cannot describe the process here")
        outcome = sm.kill_service(
            runtime, "test.late_clock", "the service is ours",
            plan_dir=tmp_path,
        )
        assert outcome["signalled"], (
            "our own service must still be signalled; it was refused: "
            f"{outcome['refused']!r}"
        )
    finally:
        if runtime.pid:
            _force_cleanup(runtime.pid)


# ---------------------------------------------------------------------------
# The readiness wait's wall-clock bound
# ---------------------------------------------------------------------------
#
# The bound is production's: ``service_manager._adaptive_ready_timeout``
# (``backend/service_manager.py:3259``) -- the number the readiness
# wait is given before it starts asking whether the service answers.  A
# declared timeout is a promise made about a machine with nothing else
# running on it, so the bound is widened with the host load; and it is
# *never* shortened, because the declared value is the floor the caller
# asked for.


def test_adaptive_ready_timeout_widens_with_the_host_load(monkeypatch):
    """A busy host gets more wall clock, not less.

    The load average is twice the number of cpus, so the bound is
    doubled: the service may be answering perfectly well and still miss
    a wall clock that was measured on an idle machine.
    """
    monkeypatch.setattr(os, "getloadavg", lambda: (8.0, 8.0, 8.0))
    monkeypatch.setattr(os, "cpu_count", lambda: 4)

    assert sm._adaptive_ready_timeout(10.0) == 20.0, (
        "the wait must be widened by the host's load"
    )


def test_adaptive_ready_timeout_never_shortens(monkeypatch):
    """The declared bound is a floor, not a starting point.

    A host with capacity to spare keeps the bound the caller declared:
    the wait may grow, it may not shrink.
    """
    monkeypatch.setattr(os, "getloadavg", lambda: (0.5, 0.5, 0.5))
    monkeypatch.setattr(os, "cpu_count", lambda: 8)

    assert sm._adaptive_ready_timeout(10.0) == 10.0, (
        "a quiet host must not be given less wall clock than was declared"
    )


def test_adaptive_ready_timeout_keeps_the_declared_bound_at_the_cpus(
    monkeypatch,
):
    """A host that is exactly as loaded as it is wide keeps its bound.

    The load *equals* the number of cpus: the host is busy, but not
    busier than it is wide.  The bound stands.
    """
    monkeypatch.setattr(os, "getloadavg", lambda: (4.0, 4.0, 4.0))
    monkeypatch.setattr(os, "cpu_count", lambda: 4)

    assert sm._adaptive_ready_timeout(10.0) == 10.0


def test_adaptive_ready_timeout_stops_at_its_ceiling(monkeypatch):
    """A pathological load cannot turn the wait into a hang.

    The widening is capped, so a host that reports a load average of a
    thousand still gets a bounded wait: a bound that grows without end
    turns a service that will never come up into a wait that never
    ends.
    """
    monkeypatch.setattr(os, "getloadavg", lambda: (1000.0, 1000.0, 1000.0))
    monkeypatch.setattr(os, "cpu_count", lambda: 1)

    assert sm._adaptive_ready_timeout(10.0) == 10.0 * sm._READY_TIMEOUT_MAX_FACTOR, (
        "the widening must stop at its ceiling"
    )


@pytest.mark.parametrize("error", [OSError, AttributeError])
def test_adaptive_ready_timeout_keeps_the_declared_bound_without_a_load(
    monkeypatch, error,
):
    """A host that cannot report its load keeps the declared bound.

    The bound is never read from the load when there is no load to
    read: the declared value is the answer, and a host that cannot
    answer the question must not cost the caller the wait it asked for.
    """
    def _no_load():
        raise error("no load average here")

    monkeypatch.setattr(os, "getloadavg", _no_load)

    assert sm._adaptive_ready_timeout(10.0) == 10.0, (
        "a host without a load average keeps the declared bound"
    )


# ---------------------------------------------------------------------------
# The workspace fallback has to be actionable (2026-11-20)
# ---------------------------------------------------------------------------
#
# The ledger cannot always claim the holder of a declared port.  The
# record may name the **wrapper** a round spawned while the port is
# held by the program that wrapper ran, and the ledger's own record of
# that program's group may have gone with the wrapper.  What is left is
# the **workspace** fallback: our own program, out of our own
# workspace, on a port we declared.
#
# That fallback used to answer with an identity and nothing else — no
# start time, no group.  The reclaim built its runtime out of that, the
# stop path found a live pid it could not place in time, and **refused**
# to signal it.  Fail-closed, and right as far as it went — but the port
# stayed held by the very leftover the reclaim was called for, and the
# round went on reading that old process' answers.
#
# The evidence therefore has to carry two more readings, both measured
# off the process that was recognised:
#
#   * the **anchor** — when the holder started, so the stop path can
#     compare it against the live process;
#   * the **group** — and only when the holder **leads** it, because a
#     group signal reaches every member of the group it names, and a
#     group the holder does not lead belongs to somebody else.


def test_workspace_leftover_evidence_carries_a_live_anchor(
    tmp_path: Path, monkeypatch,
) -> None:
    """The fallback evidence must say when the holder started.

    Without the start time the stop path cannot place a live pid in
    time: it refuses the signal (fail-closed), the port stays held by
    the leftover, and the reclaim that was supposed to take the declared
    port back has taken nothing back.

    The group is the other half of the answer, and it is the narrower
    one: it is filled in only when the holder **leads** the group.  A
    process that merely sits in somebody else's group must not drag
    that group into a stop — the group signal reaches every member of
    it, and those members are not ours.

    The evidence is read through :func:`_holder_evidence`, which is the
    path the round takes: the ledger cannot claim the holder, so the
    workspace fallback answers.
    """
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    # A plan directory with no ledger in it: the ledger cannot claim the
    # holder, so the workspace fallback is what answers.
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    decl = _decl(
        name="api", port=8917,
        start_cmd=(
            "source backend/.venv/bin/activate && python -m backend.server"
        ),
    )
    probe = PortProbe(
        port=decl.port,
        listening=True,
        pids=[1000],
        cmdlines=["/…/Python -m backend.server"],
        process_start_epoch=1_795_118_191.0,
    )
    monkeypatch.setattr(sm, "_process_cwd", lambda pid: str(project_dir))
    # The listener leads the group it is in.
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: 1000)

    evidence = sm._holder_evidence(
        decl, project_dir, probe, plan_dir=plan_dir,
    )

    assert evidence is not None, (
        "our own program, out of our own workspace, on a port we declared "
        "is our own leftover"
    )
    assert evidence["pid"] == 1000, evidence
    assert evidence["start_epoch"] == 1_795_118_191.0, (
        "the evidence must say when the holder started; without it the stop "
        f"path cannot place the pid in time. Got {evidence!r}"
    )
    assert evidence["pgid"] == 1000, (
        "the holder leads the group it is in, so that group is ours to "
        f"signal: {evidence!r}"
    )

    # The holder that does **not** lead its group: the group belongs to
    # somebody else, and a group signal reaches every member of it.
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: 999)
    led_by_other = sm._holder_evidence(
        decl, project_dir, probe, plan_dir=plan_dir,
    )
    assert led_by_other is not None
    assert led_by_other["pgid"] is None, (
        "a group the holder does not lead is somebody else's, and a group "
        f"signal reaches every member of it: {led_by_other!r}"
    )
    assert led_by_other["start_epoch"] == 1_795_118_191.0, (
        "the anchor does not depend on the group: it is measured, not "
        f"guessed. Got {led_by_other!r}"
    )

    # A group that cannot be read at all is no group: the reading is
    # missing, so nothing is claimed on the strength of it.
    monkeypatch.setattr(sm, "_process_group_of", lambda pid: None)
    unreadable = sm._holder_evidence(
        decl, project_dir, probe, plan_dir=plan_dir,
    )
    assert unreadable is not None
    assert unreadable["pgid"] is None, unreadable

    # And a start time that cannot be read is no anchor: the evidence
    # carries none, and the stop path refuses the pid as it does today.
    blind = PortProbe(
        port=decl.port,
        listening=True,
        pids=[1000],
        cmdlines=["/…/Python -m backend.server"],
        process_start_epoch=None,
    )
    without_anchor = sm._holder_evidence(
        decl, project_dir, blind, plan_dir=plan_dir,
    )
    assert without_anchor is not None
    assert without_anchor.get("start_epoch") is None, (
        f"there is no anchor to carry: {without_anchor!r}"
    )


#: A service that does nothing but hold a port and answer a health
#: request — the shape of a leftover: our own program, out of our own
#: workspace, on a port we declared, left behind by an earlier round.
_WORKSPACE_HOLDER_SOURCE = '''\
import http.server
import sys

port = int(sys.argv[sys.argv.index("--port") + 1])


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"status": "ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


http.server.HTTPServer(("127.0.0.1", port), Handler).serve_forever()
'''


@pytest.mark.timeout(180)
def test_workspace_leftover_reclaim_stops_with_that_anchor(
    tmp_path: Path, monkeypatch,
) -> None:
    """The reclaim has to reach the process, not merely describe it.

    The leftover is a **real** process: our own program, out of our own
    workspace, holding the port we declared.  The evidence the
    workspace fallback produces has to be enough for the stop path to
    place that pid in time and signal it — and the declared port has to
    come back, because a reclaim that leaves the port held has not
    reclaimed anything.

    Three things are pinned here:

    * the **anchor** reaches the stop, and the signal goes out: the
      runtime the reclaim hands over carries the start time of the
      process it is about to signal;
    * the **group** reaches the stop too, and only when the holder
      leads it — a group read out of a record may belong to somebody
      else by now, and a group signal reaches every member of it;
    * the **fail-closed** rule survives: without the anchor the stop is
      refused, the reclaim reports ``failed``, and this round's own
      copy is never started on top of a port the leftover still holds.
    """
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    port = _free_port()
    script = project_dir / "svc.py"
    script.write_text(_WORKSPACE_HOLDER_SOURCE)
    start_cmd = (
        f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} "
        f"--port {port}"
    )
    decl = _decl(
        name="chart", port=port, start_cmd=start_cmd,
        health_url=f"http://127.0.0.1:{port}/health",
        ready_timeout_seconds=int(_readiness_budget_seconds(30)),
    )

    holder = subprocess.Popen(
        [sys.executable, str(script), "--port", str(port)],
        cwd=str(project_dir),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL, start_new_session=True,
    )
    runtime = None
    try:
        _wait_for_a_listener(port, holder)
        probe = sm.probe_port(port)
        evidence = sm._workspace_evidence(decl, project_dir, probe)
        assert evidence is not None, (
            "our own program, out of our own workspace, on a port we "
            "declared is our own leftover"
        )
        assert evidence["pid"] == holder.pid, evidence
        assert evidence["start_epoch"] is not None, (
            f"the evidence must carry the anchor; got {evidence!r}"
        )
        assert evidence["pgid"] == holder.pid, (
            "the holder leads the session it was started in, so that group "
            f"is ours to signal: {evidence!r}"
        )

        # --- the fail-closed rule survives ---------------------------------
        #
        # Without the anchor the stop path cannot place a live pid in
        # time, so it refuses to signal it — the rule this change must
        # not relax.  The reclaim then fails, and this round's own copy
        # is never started on top of a port the leftover still holds.
        blind = PortProbe(
            port=port, listening=True, pids=[holder.pid],
            cmdlines=probe.cmdlines, process_start_epoch=None,
        )
        unanchored = sm._workspace_evidence(decl, project_dir, blind)
        assert unanchored is not None
        assert unanchored.get("start_epoch") is None, unanchored

        started = []
        real_stop = sm.stop_service

        def _short_grace_stop(runtime_, decl_=None, *, grace_seconds=10.0,
                              **kwargs):
            # The real stop, with a shorter wait for the port to come
            # back: the verdict is the real one, the case is just not
            # charged for ten seconds of a grace nothing answers.
            return real_stop(
                runtime_, decl_, grace_seconds=1.0, **kwargs
            )

        with monkeypatch.context() as inner:
            inner.setattr(
                sm, "start_service",
                lambda d, p: started.append(d) or sm.ServiceRuntime(
                    name=d.name, port=d.port,
                ),
            )
            inner.setattr(sm, "stop_service", _short_grace_stop)
            refused = sm._reclaim_leftover(decl, project_dir, unanchored)
        assert refused.origin == "failed", (
            f"a reclaim that could not stop the leftover must fail: "
            f"{refused.detail!r}"
        )
        assert started == [], (
            "the round must not start its own copy while the leftover "
            "still holds the declared port"
        )
        assert holder.poll() is None, (
            "the holder must survive a refused stop; it was killed"
        )

        # --- the group the reclaim hands over is the measured one -------
        handed = {}

        def _capture_stop(runtime_, decl_=None, **kwargs):
            handed["pgid"] = runtime_.pgid
            handed["start_epoch"] = runtime_.start_epoch
            return {"port_free": False, "detail": "captured"}

        doctored = dict(evidence)
        doctored["pgid"] = holder.pid + 1
        with monkeypatch.context() as inner:
            inner.setattr(sm, "stop_service", _capture_stop)
            sm._reclaim_leftover(decl, project_dir, doctored)
        assert handed.get("start_epoch") is not None, (
            "the runtime the reclaim hands to the stop must carry the "
            f"anchor of the process it is about to signal: {handed!r}"
        )
        assert handed.get("pgid") is None, (
            "a group the holder is not measured in must not be handed to "
            f"the stop: {handed!r}"
        )

        # --- the reclaim itself -------------------------------------------
        groups = []
        real_killpg = os.killpg

        def _record_killpg(pgid, sig):
            groups.append((int(pgid), int(sig)))
            real_killpg(pgid, sig)

        monkeypatch.setattr(sm.os, "killpg", _record_killpg)

        with sm.address_event_context(plan_dir):
            runtime = sm._reclaim_leftover(decl, project_dir, evidence)

        assert runtime.origin == "spawned", (
            f"the reclaim did not start this round's own copy: "
            f"{runtime.detail!r}"
        )
        assert runtime.ready is True, runtime.detail
        assert runtime.reclaimed is True, runtime.detail
        assert runtime.pid != holder.pid, (
            "the copy that took the port back must be a new process"
        )
        assert groups == [(holder.pid, int(signal.SIGTERM))], (
            "the holder leads the group it was started in, so that group "
            f"is ours to signal and the stop has to reach it: {groups!r}"
        )

        deadline = time.monotonic() + 10.0
        while holder.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert holder.poll() is not None, (
            "the leftover must be gone once the reclaim has run"
        )
        # A replacement, not a second copy alongside the leftover.
        assert sm.probe_port(port).pids == [runtime.pid], (
            "exactly one service may hold the declared port after the "
            f"reclaim: {sm.probe_port(port).pids!r}"
        )
    finally:
        if runtime is not None and runtime.pid:
            try:
                sm.stop_service(runtime, plan_dir=plan_dir)
            except Exception:  # noqa: BLE001 - cleanup only
                pass
        _force_cleanup(holder.pid)
