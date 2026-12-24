"""A transport failure is the round's loss only when the round owns the port.

2026-10-25 (repair-r1-26)
--------------------------
The production round pointed twelve ``api_test`` VPs at
``127.0.0.1:51725`` — a port nothing had ever listened on.  All twelve
died inside twenty-two seconds with the same ``URLError [Errno 61]``,
and every one of them was written down as **FAILED**: twelve
independent contract violations, according to the report.  There was
exactly one event there — the environment was not serving — and the
verdict table said the product broke twelve times over.

2026-11-02 (VP-055) — the rule was narrowed by **ownership**
----------------------------------------------------------------
The first fix said: "a request that never got an answer is BLOCKED,
never FAILED".  That was too wide.  A request that got no answer from
an endpoint **this round never brought up** — a service somebody else
runs, an address outside this machine — says something about *that*
endpoint, not about this round, and filing it as a round-level loss
stops the api phase over an address the round does not own.

So the line is drawn by ownership:

  * the port is **the round's own** (its runtime map carries a ready
    service there) and the service is really gone → the round lost its
    service.  The verdict is ``BLOCKED`` and carries the marker
    ``BLOCKED_SERVICE_LOST``, the loss is recorded under the service's
    own name (``api_phase_service_lost``), and the api phase stops
    there: the points after it are ``SKIPPED``, because the service
    they would ask is gone;
  * anything else → the verdict stays the **verification point's own**
    ``FAILED``.  The transport's own words stay in the evidence, and
    the failure class says which fault it was (``never-started`` for a
    service that was never there).

A round the environment took out is still recorded as blocked as a
whole — the round writes its ``verification_round_blocked`` event and
every result of that round is recorded ``BLOCKED`` — but that is the
**round's own record**, not a side effect of one point's verdict.

The contract these tests pin:

  1. The round's own service, gone → ``BLOCKED`` /
     ``BLOCKED_SERVICE_LOST``, and the points after it are ``SKIPPED``.
  2. An endpoint the round does not own → the point's own ``FAILED``,
     and the round goes on.
  3. A request that **did** get an answer keeps the old semantics: a
     2xx/4xx that violates an assertion is ``FAILED``.  The
     classification layer only touches verdicts that never reached the
     service; it never re-judges a contract.
  4. A round the environment took out is **environment blocked** as a
     whole: the round writes a ``verification_round_blocked`` event,
     and every result of that round is recorded ``BLOCKED`` — the
     upper layer re-runs the round instead of repairing a product that
     was never asked.
"""

from __future__ import annotations

import errno as errno_module
import json
import socket
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_agent(tmp_path: Path):
    from verification_agent import VerificationAgent

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)
    return VerificationAgent(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=None,
    )


def _api_vp(url: str, assertions=None, vp_id: str = "VP-001") -> dict:
    """An ``api_test`` VP — the shape the framework grades directly."""
    return {
        "id": vp_id,
        "verification_method": "api_test",
        "request": {"method": "GET", "url": url},
        "assertions": assertions if assertions is not None else [{"status": 200}],
    }


def _closed_port() -> int:
    """A port nothing listens on.

    The port is bound (so the kernel picks a free one) and released
    again, so the connect that follows is refused — the production
    shape, reproduced without hard-coding a port that some other
    process might own.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _own_service(agent, port: int, pid: int = 111, name: str = "api"):
    """The round's own record that it brought this service up.

    The runtime map is the witness the ownership rule reads: the round
    brought the service up on this port and had it serving
    (``ready=True``).  A runtime that is **not** ready is a different
    fact — a service the round never had serving — and the rule leaves
    that one to the verification point.

    Only the runtime map is set.  The round's *declarations* are not:
    a declared service would be **started** by the pre-request
    ``ensure``, and a service this test never started must not be
    started by it either.
    """
    from service_manager import ServiceRuntime, ServiceRuntimeMap

    runtime = ServiceRuntime(
        name=name,
        port=int(port),
        pid=int(pid),
        start_cmd=f"python -m api.server --port {int(port)}",
        origin="spawned",
        ready=True,
    )
    agent._service_runtime_map = ServiceRuntimeMap(runtimes={name: runtime})
    return runtime


def _log_entries(plan_dir: Path) -> list:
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


class _Handler(BaseHTTPRequestHandler):
    """A real HTTP server — the "a response came back" half of the contract."""

    def log_message(self, *args):  # silence the test output
        pass

    def _respond(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        body = json.dumps({"signal_type": "trend"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _respond


@pytest.fixture(scope="module")
def server_url():
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()


class _FakeExecutor:
    """The executor's verdict table, without the executor."""

    def __init__(self, verdicts: list):
        self._verdicts = verdicts

    def collect_verdicts(self) -> list:
        return [dict(v) for v in self._verdicts]

    def _plan_retired_vps(self) -> dict:
        return {}


def _plan(count: int = 12) -> dict:
    return {
        "verification_points": [
            {
                "id": f"VP-{index:03d}",
                "title": f"vp {index}",
                "verification_method": "api_test",
            }
            for index in range(1, count + 1)
        ]
    }


# ---------------------------------------------------------------------------
# 1. The round's own service, gone: the round lost it
# ---------------------------------------------------------------------------


def test_the_rounds_own_service_lost_is_blocked(tmp_path: Path):
    """The service this round brought up is gone — that is the round's loss.

    ``FAILED`` here would say "the project answered wrong".  Nothing
    answered at all, and the port is the round's own: the round had
    that service serving, so the loss belongs to the round and is
    recorded as such.
    """
    agent = _make_agent(tmp_path)
    agent.start_verification_round(1)
    port = _closed_port()
    _own_service(agent, port)
    url = f"http://127.0.0.1:{port}/health"

    verdict = agent._run_api_test_vp(_api_vp(url))

    assert verdict["status"] == "BLOCKED", verdict
    assert verdict["status"] != "FAILED"
    # The marker that says *which* loss this is: the round lost the
    # service its own criterion was written against.
    assert verdict["status_detail"] == "BLOCKED_SERVICE_LOST"

    loss = verdict["evidence"]["api_phase_service_lost"]
    assert loss["scope"] == "round", loss
    assert loss["port"] == port, loss
    # The transport's own words are kept: the errno is what makes
    # "nothing was listening" checkable.
    assert loss["transport_error_kind"] == "connection-refused", loss
    assert "Errno 61" in str(loss["transport_error"] or ""), loss
    # The criterion was not observed at all — no assertion ran, so this
    # is neither a broken contract nor a satisfied one.
    assert verdict["evidence"]["assertions_executed"] == 0, verdict


def test_the_point_after_the_loss_is_skipped(tmp_path: Path):
    """The api phase stopped: the points after the loss are not asked.

    The service is gone, so a request after the loss would fail for
    the same reason and say the same thing.  Asking it would turn one
    fact — "the round lost its service" — into a row of identical
    failures.
    """
    agent = _make_agent(tmp_path)
    agent.start_verification_round(1)
    port = _closed_port()
    _own_service(agent, port)
    url = f"http://127.0.0.1:{port}/health"

    first = agent._run_api_test_vp(_api_vp(url, vp_id="VP-001"))
    assert first["status"] == "BLOCKED", first

    second = agent._run_api_test_vp(_api_vp(url, vp_id="VP-002"))

    assert second["status"] == "SKIPPED", second
    assert second["evidence"]["api_phase_service_lost"]["scope"] == "round"


# ---------------------------------------------------------------------------
# 2. An endpoint the round does not own: the point's own failure
# ---------------------------------------------------------------------------


def test_an_endpoint_the_round_does_not_own_stays_the_points_own_failure(
    tmp_path: Path,
):
    """Nobody's service → this point's own failure, and the round goes on.

    The round never brought this service up: it may be a service
    somebody else runs, or an address outside this machine.  Its
    silence says something about **that** endpoint, so the verdict is
    this point's own — and the round must not stop its api phase over
    an address it does not own.
    """
    agent = _make_agent(tmp_path)
    agent.start_verification_round(1)
    port = _closed_port()
    url = f"http://127.0.0.1:{port}/health"

    verdict = agent._run_api_test_vp(_api_vp(url))

    assert verdict["status"] == "FAILED", verdict
    assert verdict["status"] != "BLOCKED"

    evidence = verdict["evidence"]
    # The failure class says which of the three faults it was: the
    # round never had a ready service for this port.
    assert evidence["failure_class"] == "never-started", evidence
    basis = evidence["failure_class_basis"]
    assert basis["service_ready"] is False, basis
    assert basis["listener_pid"] is None, basis
    assert basis["response_received"] is False, basis
    assert basis["request_error"], basis
    # The transport's own complaint is kept: the errno is what makes
    # "nothing was listening" checkable.
    assert "Errno 61" in str(evidence.get("error") or ""), evidence
    assert evidence["signal"] == "connection_refused", evidence
    # The round was not stopped and no loss was recorded: this
    # endpoint is not the round's business.
    assert getattr(agent, "_api_phase_service_lost", None) is None
    assert getattr(agent, "_environment_blocked", False) is False


def test_a_name_that_does_not_resolve_is_the_points_own_failure(
    tmp_path: Path, monkeypatch,
):
    """DNS failure — the same class of fault, a different errno.

    The host does not resolve, so there is nothing to own and nobody
    to lose: the failure is this point's own.
    """
    agent = _make_agent(tmp_path)

    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError(
            socket.gaierror(-2, "Name or service not known")
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    verdict = agent._run_api_test_vp(
        _api_vp("http://no-such-host.invalid/health")
    )

    assert verdict["status"] == "FAILED", verdict
    assert verdict["status"] != "BLOCKED"
    evidence = verdict["evidence"]
    assert evidence["signal"] == "dns_error", evidence
    assert "Name or service not known" in str(evidence.get("error") or ""), evidence
    assert evidence["failure_class"] == "never-started", evidence
    assert getattr(agent, "_api_phase_service_lost", None) is None


def test_the_verdict_keeps_the_original_request_record(tmp_path: Path):
    """The classification adds to the evidence — it does not replace it."""
    agent = _make_agent(tmp_path)
    port = _closed_port()
    url = f"http://127.0.0.1:{port}/health"

    verdict = agent._run_api_test_vp(_api_vp(url))

    evidence = verdict["evidence"]
    assert evidence["request"]["url"] == url
    assert evidence["request"]["method"] == "GET"
    assert "URLError" in evidence["error"]


def test_a_schema_rejection_is_not_reclassified(tmp_path: Path):
    """A verdict the service never saw is not an environment failure.

    A malformed VP is the plan's problem, not the plumbing's — it must
    stay FAILED so the plan gets regenerated.
    """
    agent = _make_agent(tmp_path)

    verdict = agent._run_api_test_vp({
        "id": "VP-001",
        "verification_method": "api_test",
        "request": {"method": "GET", "url": "http://127.0.0.1:1/x"},
        "assertions": [],
    })

    assert verdict["status"] == "FAILED", verdict
    assert "error_kind" not in verdict["evidence"]


# ---------------------------------------------------------------------------
# 3. A response that came back keeps the old semantics
# ---------------------------------------------------------------------------


def test_http_200_wrong_value_still_failed(
    tmp_path: Path, server_url: str,
):
    """The classification layer never re-judges a contract.

    The service answered **200** and the field says something else than
    the VP expects.  That is a product defect, and it must keep saying
    so — otherwise the layer would downgrade real defects as well.
    """
    agent = _make_agent(tmp_path)

    verdict = agent._run_api_test_vp(
        _api_vp(
            f"{server_url}/signal",
            [{
                "name": "signal type",
                "json_path": "$.signal_type",
                "equals": "consolidation",
            }],
        )
    )

    assert verdict["status"] == "FAILED", verdict
    assert "error_kind" not in verdict["evidence"]
    assert verdict["evidence"]["status_code"] == 200


# ---------------------------------------------------------------------------
# 4. The round is environment blocked as a whole
# ---------------------------------------------------------------------------
#
# The round's own record of "the environment took this round out" is
# written by ``_mark_round_environment_blocked`` — the production entry
# point for that fact (the re-ensure flow calls it when the service is
# still unreachable after the round's one re-ensure).  The tests below
# call it with the transport's own facts, and then assert what the
# round does with that record: one event for the round, and every
# result of that round recorded BLOCKED.


def _mark_environment_blocked(agent, vp_ids, url: str):
    """The round's own record of an environment-blocked round."""
    for vp_id in vp_ids:
        agent._mark_round_environment_blocked(
            vp_id,
            url=url,
            errno=errno_module.ECONNREFUSED,
            error="URLError: <urlopen error [Errno 61] Connection refused>",
        )
    return agent


def test_round_marked_environment_blocked(tmp_path: Path):
    """Every VP of the round failed to connect → the round is blocked.

    The production shape: twelve VPs, one dead address, one event.
    The round writes ``verification_round_blocked`` and produces **no**
    FAILED at all — there is no product defect here to repair, only an
    environment that was not serving.
    """
    agent = _make_agent(tmp_path)
    agent.start_verification_round(1)
    port = _closed_port()
    url = f"http://127.0.0.1:{port}/health"

    vp_ids = [f"VP-{index:03d}" for index in range(1, 13)]
    _mark_environment_blocked(agent, vp_ids, url)

    verdicts = [
        {
            "vp_id": vp_id,
            "status": "FAILED",
            "reasons": [f"{vp_id} could not connect"],
            "evidence": {"vp_id": vp_id},
        }
        for vp_id in vp_ids
    ]

    envelope = agent._build_execution_results_from_executor(
        _plan(12), _FakeExecutor(verdicts),
    )

    entries = _log_entries(agent.plan_dir)
    blocked = [
        e for e in entries
        if e.get("event_type") == "verification_round_blocked"
    ]
    assert len(blocked) == 1, entries
    data = blocked[0]["data"]
    assert data["status"] == "environment_blocked"
    assert data["error_kind"] == "service_unreachable"
    assert len(data["blocked_vps"]) == 12
    assert data["details"][0]["errno"] == errno_module.ECONNREFUSED

    results = envelope["execution_results"]
    assert len(results) == 12
    assert [r["status"] for r in results] == ["BLOCKED"] * 12
    assert [r for r in results if r["status"] == "FAILED"] == []


def test_every_result_of_an_environment_blocked_round_is_blocked(
    tmp_path: Path,
):
    """Twelve results in, twelve BLOCKED out.

    The production round produced twelve identical connection
    refusals.  Whatever the other VPs of the round measured, they
    measured it against a broken environment — so the round is
    re-run, not repaired, and every one of its results says so.
    """
    agent = _make_agent(tmp_path)
    agent.start_verification_round(1)
    port = _closed_port()
    url = f"http://127.0.0.1:{port}/health"
    _mark_environment_blocked(agent, ["VP-001"], url)

    verdicts = [
        _verdict(f"VP-{index:03d}", "PASSED" if index % 2 else "FAILED")
        for index in range(1, 13)
    ]
    envelope = agent._build_execution_results_from_executor(
        _plan(12), _FakeExecutor(verdicts),
    )

    results = envelope["execution_results"]
    assert len(results) == 12
    assert {r["status"] for r in results} == {"BLOCKED"}
    for result in results:
        evidence = json.loads(result["evidence"])
        assert evidence["environment_blocked"] is True
        assert evidence["reason_code"] == "environment_blocked"
        assert "environment_blocked" in result["actual_result"]


def test_the_original_status_of_a_blocked_result_is_kept(tmp_path: Path):
    """Nothing is lost: the verdict the VP really got stays readable."""
    agent = _make_agent(tmp_path)
    agent.start_verification_round(1)
    port = _closed_port()
    url = f"http://127.0.0.1:{port}/health"
    _mark_environment_blocked(agent, ["VP-001"], url)

    envelope = agent._build_execution_results_from_executor(
        _plan(2), _FakeExecutor([
            _verdict("VP-001", "FAILED"),
            _verdict("VP-002", "PASSED"),
        ]),
    )

    by_id = {r["id"]: r for r in envelope["execution_results"]}
    assert json.loads(by_id["VP-001"]["evidence"])["original_status"] == "FAILED"
    assert json.loads(by_id["VP-002"]["evidence"])["original_status"] == "PASSED"


def test_a_manual_check_stays_skipped_in_a_blocked_round(tmp_path: Path):
    """A VP that was never going to run is not blocked by the environment.

    ``manual_check`` VPs wait for a human; the environment is not why.
    Rewriting them to BLOCKED would throw away the one thing the
    status says.
    """
    agent = _make_agent(tmp_path)
    agent.start_verification_round(1)
    port = _closed_port()
    url = f"http://127.0.0.1:{port}/health"
    _mark_environment_blocked(agent, ["VP-001"], url)

    envelope = agent._build_execution_results_from_executor(
        _plan(2), _FakeExecutor([
            _verdict("VP-001", "FAILED"),
            _verdict("VP-002", "SKIPPED"),
        ]),
    )

    by_id = {r["id"]: r for r in envelope["execution_results"]}
    assert by_id["VP-001"]["status"] == "BLOCKED"
    assert by_id["VP-002"]["status"] == "SKIPPED"


def test_a_healthy_round_is_not_marked_environment_blocked(tmp_path: Path):
    """The negative control: a round that reached the service is normal.

    Without this, "everything is BLOCKED" would pass every test above.
    """
    agent = _make_agent(tmp_path)
    agent.start_verification_round(1)

    envelope = agent._build_execution_results_from_executor(
        _plan(2), _FakeExecutor([
            _verdict("VP-001", "PASSED"),
            _verdict("VP-002", "FAILED"),
        ]),
    )

    results = envelope["execution_results"]
    assert [r["status"] for r in results] == ["PASSED", "FAILED"]
    entries = _log_entries(agent.plan_dir)
    assert [
        e for e in entries
        if e.get("event_type") == "verification_round_blocked"
    ] == []


def _verdict(vp_id: str, status: str) -> dict:
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{vp_id} said something"],
        "evidence": {"vp_id": vp_id},
    }
