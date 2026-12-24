"""Wiring tests for the framework-executed ``api_test`` path (2026-09-18).

The deterministic runner itself is covered in
``test_verification_api_runner.py``. This file covers the seams that
were easy to get wrong:

  * ``_convert_plan_to_executor_schema`` must carry ``request`` /
    ``assertions`` through — otherwise the runner sees a VP with no
    judgment inputs and grades it on a schema error.
  * ``_api_schema_report`` must surface malformed ``api_test`` VPs so the
    plan-regeneration loop can fix them before a round is burned.
  * ``_run_api_test_vp`` must produce the executor's verdict shape and
    write the audit artifact.
  * the ``echo`` filler must no longer be applied to ``api_test``.
"""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from service_freshness import PortProbe  # noqa: E402


def _make_agent(tmp_path: Path):
    from verification_agent import VerificationAgent

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)
    return VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=None,
    )


def _api_vp(vp_id: str = "VP-001", **over) -> dict:
    vp = {
        "id": vp_id,
        "title": "接口契约",
        "verification_method": "api_test",
        "request": {"method": "GET", "url": "http://127.0.0.1:1/x"},
        "assertions": [{"name": "ok", "status": 200}],
    }
    vp.update(over)
    return vp


# ---------------------------------------------------------------------------
# Executor-schema conversion
# ---------------------------------------------------------------------------


def test_conversion_carries_request_and_assertions():
    from verification_agent import VerificationAgent

    plan = {"verification_points": [_api_vp()]}

    converted = VerificationAgent._convert_plan_to_executor_schema(plan)

    [vp] = converted["vps"]
    assert vp["method"] == "api_test"
    assert vp["request"] == {"method": "GET", "url": "http://127.0.0.1:1/x"}
    assert vp["assertions"] == [{"name": "ok", "status": 200}]


def test_conversion_leaves_non_api_vps_without_the_fields():
    from verification_agent import VerificationAgent

    plan = {"verification_points": [
        {"id": "VP-002", "title": "审查", "verification_method": "code_review"},
    ]}

    converted = VerificationAgent._convert_plan_to_executor_schema(plan)

    [vp] = converted["vps"]
    assert vp["request"] is None
    assert vp["assertions"] is None


# ---------------------------------------------------------------------------
# _api_schema_report
# ---------------------------------------------------------------------------


def test_api_schema_report_flags_a_vp_with_no_assertions(tmp_path: Path):
    agent = _make_agent(tmp_path)
    plan = {"verification_points": [_api_vp(assertions=[])]}

    report = agent._api_schema_report(plan)

    assert [r["id"] for r in report] == ["VP-001"]
    assert any("assertions" in d for d in report[0]["issues"])


def test_api_schema_report_ignores_a_valid_vp(tmp_path: Path):
    agent = _make_agent(tmp_path)

    assert agent._api_schema_report({"verification_points": [_api_vp()]}) == []


def test_api_schema_report_ignores_other_methods(tmp_path: Path):
    agent = _make_agent(tmp_path)
    plan = {"verification_points": [
        {"id": "VP-009", "verification_method": "code_review"},
        {"id": "VP-010", "verification_method": "ui_validation"},
    ]}

    assert agent._api_schema_report(plan) == []


def test_api_schema_report_survives_malformed_plans(tmp_path: Path):
    agent = _make_agent(tmp_path)

    assert agent._api_schema_report(None) == []
    assert agent._api_schema_report({"verification_points": "nope"}) == []
    assert agent._api_schema_report({"verification_points": [None, 3]}) == []


# ---------------------------------------------------------------------------
# _run_api_test_vp
# ---------------------------------------------------------------------------


def test_run_api_test_vp_returns_the_vps_own_verdict_for_an_unreachable_url(
    tmp_path: Path,
):
    """Port 1 on loopback refuses immediately — no network, deterministic.

    2026-10-25 (repair-r1-26): a request that never reached the service
    is **BLOCKED**, not FAILED.  The production round pointed twelve
    ``api_test`` VPs at an address nothing was serving and recorded
    twelve contract violations; there was one event there — the
    environment was not serving, and a verdict about the environment
    must not be filed as a verdict about the product.

    2026-11-02 (VP-055): that rule was too wide, and the fix was to
    draw the line by **ownership**.  An endpoint this round never
    brought up — a service somebody else runs, an address outside this
    machine — is not the round's service: its silence says something
    about *that* endpoint, so the verdict stays this verification
    point's own failure and the round keeps going.  Only a port the
    round owns (its runtime map carries a ready service there) is the
    round's own loss, and that one is escalated as a round-level fact.

    The three-way failure class says which of the three faults it was,
    and the transport's own words stay in the evidence, so the claim
    can be checked afterwards.
    """
    agent = _make_agent(tmp_path)

    verdict = agent._run_api_test_vp(_api_vp())

    assert verdict["status"] == "FAILED", verdict
    assert verdict["status"] != "BLOCKED"
    evidence = verdict["evidence"]
    assert evidence["failure_class"] == "never-started", evidence
    basis = evidence["failure_class_basis"]
    # The round never had a service on this port, so the criterion was
    # not observed — it is not a criterion that failed.
    assert basis["service_ready"] is False, basis
    assert basis["listener_pid"] is None, basis
    assert basis["request_error"], basis
    assert basis["response_received"] is False, basis
    # The transport's own complaint is kept: the errno is what makes
    # "nothing was listening" checkable.
    assert "Errno 61" in str(evidence.get("error") or ""), evidence


def test_run_api_test_vp_writes_the_audit_artifact(tmp_path: Path):
    agent = _make_agent(tmp_path)

    agent._run_api_test_vp(_api_vp())

    artifact = agent.plan_dir / "vp_artifacts" / "VP-001" / "api_response.json"
    assert artifact.exists()
    payload = json.loads(artifact.read_text())
    assert payload["vp_id"] == "VP-001"
    assert payload["request"]["method"] == "GET"


def test_run_api_test_vp_grades_a_malformed_vp_as_schema_failure(tmp_path: Path):
    agent = _make_agent(tmp_path)
    vp = {"id": "VP-007", "verification_method": "api_test"}

    verdict = agent._run_api_test_vp(vp)

    assert verdict["status"] == "FAILED"
    assert verdict["evidence"]["schema_issues"]


def test_run_api_test_vp_never_raises(tmp_path: Path, monkeypatch):
    agent = _make_agent(tmp_path)

    import verification_api_runner as runner

    def _boom(*args, **kwargs):
        raise RuntimeError("runner exploded")

    monkeypatch.setattr(runner, "run_api_verification", _boom)

    verdict = agent._run_api_test_vp(_api_vp())

    assert verdict["status"] == "FAILED"
    assert "crashed" in verdict["reasons"][0]


# ---------------------------------------------------------------------------
# The health registration — what it keeps of the answer
# ---------------------------------------------------------------------------


def test_the_health_registration_keeps_the_answer_it_saw(tmp_path: Path):
    """The registration has to carry the body, not one word of it.

    2026-11-06 (VP-055): the record's ``body`` slot held the answer's
    **status word** (``"ok"``) instead of the answer itself, so the
    excerpt the evidence carries — the thing a reader looks at to see
    whether the health endpoint had the field the criterion is about —
    could never show it.  The status word is still recorded, in
    ``body_status``; the body is a different fact and it needs its own
    place.
    """
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:  # noqa: N802 - the stdlib's spelling
            body = _json.dumps(
                {"status": "ok", "plan_routing_rows": 99},
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        from service_declaration import ServiceDeclaration

        agent = _make_agent(tmp_path)
        declaration = ServiceDeclaration(
            name="api",
            port=port,
            start_cmd="true",
            cwd="backend",
            health_url=f"http://127.0.0.1:{port}/health",
            ready_timeout_seconds=1,
            log_path=str(tmp_path / "api.log"),
            reap_on_exit=True,
        )
        agent._service_declarations = {"api": declaration}

        probe = agent._probe_declared_health_url(
            _api_vp_on(port),
        )

        assert probe["performed"] is True, probe
        assert probe["reachable"] is True, probe
        # The body the health endpoint answered with, not its status word.
        assert "plan_routing_rows" in str(probe.get("body") or ""), probe
        # And the excerpt that reaches the evidence is cut from it.
        public = agent._public_probe(probe)
        assert "plan_routing_rows" in public["body_excerpt"], public
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------------------
# The filler must not come back for api_test
# ---------------------------------------------------------------------------


def test_echo_filler_is_not_applied_to_api_test(tmp_path: Path):
    agent = _make_agent(tmp_path)
    plan = {"verification_points": [
        {"id": "VP-001", "title": "t", "verification_method": "api_test"},
    ]}

    agent._enrich_vps_with_execution_metadata(plan)

    assert not plan["verification_points"][0].get("test_command")


def test_no_echo_filler_for_any_method(tmp_path: Path):
    """2026-09-18: the filler is gone for *every* method, not just
    api_test. It exited 0 while proving nothing, and the zero-tests gate
    then failed the VP — every VP generated that way was born dead."""
    agent = _make_agent(tmp_path)
    plan = {"verification_points": [
        {"id": f"VP-00{i}", "title": "t", "verification_method": method}
        for i, method in enumerate(
            ("api_test", "code_review", "ui_validation"), start=1
        )
    ]}

    agent._enrich_vps_with_execution_metadata(plan)

    for vp in plan["verification_points"]:
        assert not vp.get("test_command"), vp


# ---------------------------------------------------------------------------
# Regeneration guidance
# ---------------------------------------------------------------------------


def test_violation_guidance_covers_the_api_family(tmp_path: Path):
    agent = _make_agent(tmp_path)

    text = agent._violation_fix_guidance([], [{"id": "VP-001"}])

    assert "api_test" in text
    assert "json_path" in text
    assert "收窄" not in text  # the unbounded family's wording must not leak


def test_violation_guidance_stays_quiet_when_no_api_violations(tmp_path: Path):
    agent = _make_agent(tmp_path)

    text = agent._violation_fix_guidance([], [])

    assert "json_path" not in text


# ---------------------------------------------------------------------------
# target_url plumbing (2026-09-18)
#
# A ui_validation VP is *required* by the planning prompt to declare a
# target_url, but the field never reached either the executor schema or
# the sub-agent prompt — the reviewer had to infer the page from prose.
# ---------------------------------------------------------------------------


def test_conversion_carries_target_url():
    from verification_agent import VerificationAgent

    plan = {"verification_points": [{
        "id": "VP-001", "title": "页面", "verification_method": "ui_validation",
        "target_url": "http://127.0.0.1:3000/data-viewer",
    }]}

    converted = VerificationAgent._convert_plan_to_executor_schema(plan)

    assert converted["vps"][0]["target_url"] == (
        "http://127.0.0.1:3000/data-viewer"
    )


def test_the_vp_prompt_tells_the_reviewer_which_url_to_open():
    from verification_subagent import VerificationSubAgent

    agent = VerificationSubAgent(method="ui_validation")
    prompt = agent._build_prompt({
        "id": "VP-001", "title": "页面", "expected_result": "图表可见",
        "verification_method": "ui_validation",
        "target_url": "http://127.0.0.1:3000/data-viewer",
    }, attempt=0)

    assert "Target URL: http://127.0.0.1:3000/data-viewer" in prompt


def test_the_vp_prompt_omits_a_missing_target_url():
    from verification_subagent import VerificationSubAgent

    agent = VerificationSubAgent(method="code_review")
    prompt = agent._build_prompt({
        "id": "VP-001", "verification_method": "code_review",
    }, attempt=0)

    assert "Target URL:" not in prompt


def test_the_vp_prompt_names_an_evidence_command_but_says_it_does_not_grade():
    from verification_subagent import VerificationSubAgent

    agent = VerificationSubAgent(method="code_review")
    prompt = agent._build_prompt({
        "id": "VP-001", "verification_method": "code_review",
        "evidence_command": "cargo test --lib anchor",
    }, attempt=0)

    assert "cargo test --lib anchor" in prompt
    assert "does NOT decide the verdict" in prompt


# ---------------------------------------------------------------------------
# api_test schema gate — hard reject when retry budget cannot produce a
# runnable plan. Earlier rounds kept the "best of bad" plan and let the
# runner mark the VP FAILED at execution time; an api_test with malformed
# assertions literally cannot be graded, so proceeding silently is worse
# than refusing. The gate must raise rather than save.
# ---------------------------------------------------------------------------


def _verification_agent_with_mock_coding_tool(tmp_path: Path, mock):
    """Build a VerificationAgent wired to the supplied mock coding tool.

    The standard ``verification_agent`` fixture in test_verification_agent
    builds one with a single happy-path return; here we need to drive
    every ``query_json`` call (multiple retries, possibly all returning
    the same malformed plan) so the test asserts the gate fires on
    exactly the retry-exhausted boundary.
    """
    from verification_agent import VerificationAgent

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)

    class _StubCodingTool:
        query_json = mock

    return VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir,
        coding_tool=_StubCodingTool(),
    )


def test_api_schema_violations_fail_loudly_after_retries_exhausted(tmp_path):
    """A plan whose api_test VPs fail schema validation must NOT be
    saved as a 'best of bad' fallback when the LLM keeps reproducing
    the same defect. The runner literally cannot grade a VP with an
    assertion key outside SUBJECT_KEYS, so persisting the plan and
    letting execution proceed is worse than refusing outright.

    The exception this raises is documented as the signal: the
    orchestrator's only correct action is to surface the schema issues
    to the operator, NOT to mark the VP FAILED at run time.
    """
    from unittest.mock import MagicMock

    mock = MagicMock()
    # Every retry returns the same malformed plan — the LLM cannot
    # escape the trap on its own, which is exactly the case the brief
    # calls out (VP-007 walked all the way to execution before being
    # marked FAILED).
    malformed_plan = {
        "verification_points": [
            {
                "id": "VP-007",
                "title": "traversal kill",
                "verification_method": "api_test",
                "request": {
                    "method": "GET",
                    "url": "{{svc.api.url}}/api/plan/..%2F..%2Fetc%2Fpasswd/status",
                },
                # ``body_doesnt_contain`` is NOT in SUBJECT_KEYS — the
                # runner cannot judge this assertion under any name.
                "assertions": [
                    {"name": "status", "status": 404},
                    {"name": "no leak",
                     "body_doesnt_contain": "root:x:0:0"},
                ],
            },
        ],
    }
    mock.return_value = malformed_plan

    agent = _verification_agent_with_mock_coding_tool(tmp_path, mock)

    with pytest.raises(Exception) as excinfo:
        agent.generate_verification_plan(retry_llm=2)

    # Every retry was tried — and the gate then refused, which is the
    # whole point. Saving the plan and letting execution mark the VP
    # FAILED is the regression this test pins.
    assert mock.call_count == 2, (
        f"expected the LLM to be called retry_llm=2 times before the "
        f"gate fired; got {mock.call_count}"
    )
    message = str(excinfo.value).lower()
    assert (
        "schema" in message
        or "api_test" in message
        or "assertion" in message
        or "body_doesnt_contain" in message
    ), (
        f"hard-rejection message should name the failing schema or the "
        f"unknown assertion key, got: {excinfo.value!r}"
    )

    # And nothing was persisted to disk — the next round must start
    # from a clean slate, not from the rejected-by-gate plan. The plan
    # directory may contain sibling scaffolding (screenshots, logs)
    # that the agent creates independently, so check for the actual
    # plan artifact, not the whole directory.
    plan_file = tmp_path / "plan" / "verification_plan.json"
    assert not plan_file.exists(), (
        f"verification_plan.json must not exist after a hard rejection; "
        f"saving it would let the next round consume an unrunnable plan"
    )


def test_api_schema_violations_free_other_methods(tmp_path):
    """Service-reference and gate-gap violations can still fall back
    to the 'best of bad' plan — those don't keep the runner from
    grading VPs the way they are written. Only api_test schema
    violations trigger the hard reject, because ONLY they make a VP
    literally un-runnable.
    """
    from unittest.mock import MagicMock

    mock = MagicMock()
    plan_with_service_violation_only = {
        "verification_points": [
            {
                "id": "VP-001",
                # 2026-12-22: the point declares the scope it covers — the
                # generator refuses to persist a point without a usable
                # scope, and the authored declaration is its first-priority
                # source.  The fixture's project tree is an empty temp dir,
                # so ``backend/`` is a level-one area the tree does not
                # have: existence is not decidable there and the
                # declaration is kept as authored.
                "covers_paths": ["backend"],
                "title": "valid api_test",
                "verification_method": "api_test",
                "request": {"method": "GET",
                            "url": "{{svc.api.url}}/api/items?limit=10"},
                "assertions": [
                    {"name": "status", "status": 200},
                ],
            },
        ],
        # Service violations are taken from :meth:`_service_reference_report`,
        # not from the LLM output, so they live on a different code path.
    }
    mock.return_value = plan_with_service_violation_only

    agent = _verification_agent_with_mock_coding_tool(tmp_path, mock)

    # Service violations alone do NOT raise — only api_test schema
    # violations do. The plan is saved (with annotations) so the
    # rest of the contract can keep working.
    plan = agent.generate_verification_plan(retry_llm=1)

    assert plan is not None
    assert "verification_points" in plan


def test_disk_plan_with_api_schema_violations_is_rejected_on_load(tmp_path):
    """Loading a hand-edited (or stale) plan with api_test schema
    violations from disk must NOT silently re-use it — the same
    hard-reject contract applies. The brief calls out "generation /
    loading" both, so the cache path is also a gate.
    """
    from unittest.mock import MagicMock

    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)

    bad_disk_plan = {
        "verification_points": [
            {
                "id": "VP-100",
                "title": "stale",
                "verification_method": "api_test",
                "request": {"method": "GET", "url": "http://x/y"},
                "assertions": [{"name": "bad",
                                 "totally_made_up_subject": "hi"}],
            },
        ],
    }
    on_disk = plan_dir / "verification_plan.json"
    on_disk.write_text(json.dumps(bad_disk_plan), encoding="utf-8")

    mock = MagicMock()  # LLM should never be called on the load path.

    agent = _verification_agent_with_mock_coding_tool(tmp_path, mock)

    with pytest.raises(Exception):
        agent.generate_verification_plan(retry_llm=1)

    # The load path short-circuits before Phase-1; the LLM is not
    # called even once.
    assert mock.call_count == 0


# ---------------------------------------------------------------------------
# The regeneration guidance is the third surface that must know the whole
# vocabulary (2026-09-27).
#
# The plan-generation prompt, ``verification_api_runner.SUBJECT_KEYS`` and
# this guidance all have to agree. The guidance is the one a plan is
# re-written from *after* it was rejected, so a subject missing here is
# worse than missing from the prompt: the regenerated plan is asked to fix
# an assertion it is not told how to write, and it re-emits the same
# rejected spelling — which is exactly how the VP-007 loop failed to
# converge across four rounds.
# ---------------------------------------------------------------------------


def test_violation_guidance_advertises_every_subject_the_runner_accepts(tmp_path: Path):
    from verification_api_runner import SUBJECT_KEYS

    text = _make_agent(tmp_path)._violation_fix_guidance([], [{"id": "VP-001"}])

    for subject in SUBJECT_KEYS:
        assert f'"{subject}"' in text, (
            f"the api_test regeneration guidance does not name the subject "
            f"{subject!r}; the runner accepts it, so a plan rejected for "
            f"using it cannot be regenerated into a valid one."
        )


# ---------------------------------------------------------------------------
# Self-healing relaunch before an api_test request (2026-10-25)
# ---------------------------------------------------------------------------
#
# 2026-10-25, plan 20261023-PDT-MiniMax-CLI: the round resolved the
# service URL once, at preflight, and never looked at the port again. A
# service that died in between — a foreign sweep taking it, a crash —
# turned into a bare "connection refused" minutes later, with nothing in
# the round's log saying the service had been killed. The relaunch puts
# the service back **on the port the URL already names**, so the
# acceptance criterion does not move.


def _free_port() -> int:
    """A port nothing is listening on right now."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _service_agent(tmp_path: Path, port: int, ready: bool = True):
    """An agent that declared one service, listening on ``port``.

    ``ready`` is what the **round's own runtime map** says about that
    service, and it is the witness the relaunch-failure discriminator
    reads: ``True`` means the round brought the service up and had it
    serving, ``False`` means the round never had it serving.

    The fixture has to tell the truth about the scenario it stands
    for.  A fixture that says ``ready=True`` for a scenario named "the
    service never came up" teaches the wrong lesson twice over: the
    scenario stops meaning what its name says, and the discriminator
    under test answers a question nobody asked.
    """
    from service_declaration import ServiceDeclaration
    from service_manager import ServiceRuntime, ServiceRuntimeMap

    agent = _make_agent(tmp_path)
    decl = ServiceDeclaration(
        name="api", port=port,
        start_cmd=f"python -m api.server --port {port}",
    )
    agent._service_declarations = {"api": decl}
    runtime = ServiceRuntime(
        name="api", port=port, pid=111, start_cmd=decl.start_cmd,
        origin="spawned", ready=ready,
    )
    agent._service_runtime_map = ServiceRuntimeMap(runtimes={"api": runtime})
    return agent, decl


def _api_vp_on(port: int, **over) -> dict:
    return _api_vp(
        request={"method": "GET", "url": f"http://127.0.0.1:{port}/health"},
        **over,
    )


class _StubApiResult:
    """What ``run_api_verification`` returns, without the network."""

    def __init__(self) -> None:
        self.status = "PASSED"
        self.reasons: list = []
        self.evidence = {"status_code": 200}

    def to_verdict_dict(self) -> dict:
        return {
            "status": self.status,
            "reasons": list(self.reasons),
            "evidence": dict(self.evidence),
        }


def test_api_test_relaunches_a_dead_service_on_the_same_port(
    tmp_path: Path, monkeypatch
):
    import service_freshness
    import service_manager
    from service_manager import ServiceRuntime, ServiceRuntimeMap

    port = 18999
    agent, decl = _service_agent(tmp_path, port)
    monkeypatch.setattr(
        service_freshness, "probe_port",
        lambda p: PortProbe(port=p, listening=False),
    )
    restarted = {}

    def _fake_ensure(project_dir, declarations, **kwargs):
        restarted["declarations"] = dict(declarations)
        runtime = ServiceRuntime(
            name="api", port=port, pid=222,
            start_cmd=declarations["api"].start_cmd,
            origin="spawned", ready=True, detail="started (pid 222)",
        )
        return ServiceRuntimeMap(runtimes={"api": runtime})

    monkeypatch.setattr(service_manager, "ensure_services", _fake_ensure)

    events = []
    monkeypatch.setattr(
        agent, "_safe_log_freshness_event",
        lambda vp_id, event_type, data: events.append(
            (vp_id, event_type, data)
        ),
    )

    import verification_api_runner as runner

    requests = []

    def _fake_run(vp, *, artifact_dir=None):
        requests.append(vp)
        return _StubApiResult()

    monkeypatch.setattr(runner, "run_api_verification", _fake_run)

    verdict = agent._run_api_test_vp(_api_vp_on(port))

    assert verdict["status"] == "PASSED"
    assert requests, "the request still runs — after the relaunch"
    # The service that was restarted is the one on the VP's port.
    assert restarted["declarations"]["api"].port == port
    # The event names who died, who replaced it, on which port, and why.
    relaunched = [e for e in events if e[1] == "service_relaunched_before_vp"]
    assert len(relaunched) == 1, events
    vp_id, event_type, data = relaunched[0]
    assert vp_id == "VP-001"
    assert event_type == "service_relaunched_before_vp"
    assert data["old_pid"] == 111
    assert data["new_pid"] == 222
    assert data["port"] == port
    assert data["reason"]


def test_api_test_fails_when_the_service_cannot_be_relaunched(
    tmp_path: Path, monkeypatch
):
    import service_freshness
    import service_manager
    from service_manager import ServiceRuntime, ServiceRuntimeMap

    port = 18998
    # 2026-11-06 (VP-055): this scenario is "the service never came
    # up", so the round's own runtime map has to say so — ``ready=False``
    # — rather than claim a service the round never had serving.
    agent, decl = _service_agent(tmp_path, port, ready=False)
    monkeypatch.setattr(
        service_freshness, "probe_port",
        lambda p: PortProbe(port=p, listening=False),
    )

    def _fake_ensure(project_dir, declarations, **kwargs):
        runtime = ServiceRuntime(
            name="api", port=port, pid=None, origin="failed", ready=False,
            detail="started but not ready after 60s",
        )
        return ServiceRuntimeMap(runtimes={"api": runtime})

    monkeypatch.setattr(service_manager, "ensure_services", _fake_ensure)

    import verification_api_runner as runner

    requests = []

    def _fake_run(vp, *, artifact_dir=None):
        requests.append(vp)
        return _StubApiResult()

    monkeypatch.setattr(runner, "run_api_verification", _fake_run)

    verdict = agent._run_api_test_vp(_api_vp_on(port))

    # 2026-11-02 (VP-055): the service never came up, so the fault is
    # the environment's, not the deliverable's — the verdict is the
    # service gate's BLOCKED one, carrying the signal and the ports
    # behind it.
    assert verdict["status"] == "BLOCKED"
    assert verdict["reasons"][0] == "service unavailable at request time"
    assert not requests, "no request against a service that is not there"
    # The criterion is not softened into a skip.
    assert verdict["status"] != "SKIPPED"


def test_api_test_blocks_when_the_relaunched_service_never_came_up(
    tmp_path: Path, monkeypatch
):
    """A process that was created but never came up is the environment's.

    2026-11-05 (repair-50): the service manager writes the pid **before**
    it waits for the readiness, so "a process was created" is not "the
    service was up".  The production shape of a service that times out on
    its readiness therefore carries a pid and was never serving — and
    that fault is the environment's, not the criterion's.

    The verdict is the service gate's BLOCKED one: the machine-readable
    ``signal``, the ``blocked_ports`` behind it and the class ``infra``.
    """
    import service_freshness
    import service_manager
    from service_manager import ServiceRuntime, ServiceRuntimeMap

    port = 18994
    # 2026-11-06 (VP-055): the scenario is "the relaunched service
    # never came up", so the round's own runtime map must say the
    # round never had it serving — ``ready=False``.  A map that says
    # ``ready=True`` here would claim a service the round never had,
    # and the discriminator would then answer "the round lost its own
    # service" for a service it never had.
    agent, decl = _service_agent(tmp_path, port, ready=False)
    monkeypatch.setattr(
        service_freshness, "probe_port",
        lambda p: PortProbe(port=p, listening=False),
    )

    def _fake_ensure(project_dir, declarations, **kwargs):
        # The process was created — the pid is written before the
        # readiness wait — and it never became ready.
        runtime = ServiceRuntime(
            name="api", port=port, pid=222, origin="failed", ready=False,
            detail="started but not ready after 60s",
        )
        return ServiceRuntimeMap(runtimes={"api": runtime})

    monkeypatch.setattr(service_manager, "ensure_services", _fake_ensure)

    import verification_api_runner as runner

    requests = []

    def _fake_run(vp, *, artifact_dir=None):
        requests.append(vp)
        return _StubApiResult()

    monkeypatch.setattr(runner, "run_api_verification", _fake_run)

    verdict = agent._run_api_test_vp(_api_vp_on(port))

    assert verdict["status"] == "BLOCKED", verdict
    evidence = verdict.get("evidence") or {}
    assert evidence.get("signal"), evidence
    assert evidence.get("blocked_ports") == [port], evidence
    assert verdict.get("failure_class") == "infra", verdict
    assert not requests, "no request against a service that is not there"
    # The criterion is not softened into a skip.
    assert verdict["status"] != "SKIPPED"


def test_api_test_fails_when_the_round_lost_its_own_service(
    tmp_path: Path, monkeypatch
):
    """The round lost the service it owned — that is the round's own fault.

    2026-11-06 (VP-055): the round's runtime map says it brought this
    service up and had it serving (``ready=True``); the port is not
    listening any more and the relaunch cannot bring it back.

    This is not "the environment was unreachable": it is the round
    losing its own service, so the criterion about it was never
    observed **because of the round**.  It must therefore be FAILED, it
    must count against the same-cause threshold, and it must carry the
    machine-readable envelope (``signal`` / ``blocked_ports`` / the
    top-level ``failure_class``) rather than being a bare FAILED.

    This is the pin that keeps the discriminator honest in the other
    direction: the two "the service never came up" cases above must
    stay BLOCKED/infra, and this one must be FAILED/deliverable_defect
    — so the discriminator cannot be "always BLOCKED" or "always
    FAILED" and still pass.
    """
    import service_freshness
    import service_manager
    from service_manager import ServiceRuntime, ServiceRuntimeMap

    port = _free_port()
    # The round owned this service and had it serving.
    agent, decl = _service_agent(tmp_path, port, ready=True)
    monkeypatch.setattr(
        service_freshness, "probe_port",
        lambda p: PortProbe(port=p, listening=False),
    )

    def _fake_ensure(project_dir, declarations, **kwargs):
        # The relaunch could not bring it back.
        runtime = ServiceRuntime(
            name="api", port=port, pid=None, origin="failed", ready=False,
            detail="started but not ready after 60s",
        )
        return ServiceRuntimeMap(runtimes={"api": runtime})

    monkeypatch.setattr(service_manager, "ensure_services", _fake_ensure)

    import verification_api_runner as runner

    requests = []

    def _fake_run(vp, *, artifact_dir=None):
        requests.append(vp)
        return _StubApiResult()

    monkeypatch.setattr(runner, "run_api_verification", _fake_run)

    verdict = agent._run_api_test_vp(_api_vp_on(port))

    # The round owned the service and lost it: FAILED — not BLOCKED
    # (that would file the round's own defect as an environment
    # accident) and not SKIPPED (the criterion was not softened away).
    assert verdict["status"] == "FAILED", verdict
    assert verdict["status"] != "SKIPPED", verdict

    evidence = verdict.get("evidence") or {}
    # The evidence says which of the three faults it was.
    assert evidence["failure_class"] == "died-before-request", evidence
    basis = evidence["failure_class_basis"]
    assert basis["service_ready"] is True, basis
    assert basis["listener_pid"] is None, basis

    # The top-level class has to be earned, and it must not contradict
    # the evidence class: this is the round's own defect, so it is
    # ``deliverable_defect`` and it is certainly not ``infra``.
    assert verdict.get("failure_class") == "deliverable_defect", verdict
    assert verdict.get("failure_class_source") == "deterministic", verdict
    assert verdict.get("failure_class") != "infra", verdict

    # The verdict is not a bare FAILED: it carries the signal, the
    # ports behind it and the diagnosis of what was tried.
    assert evidence.get("signal") == "round_service_lost", evidence
    assert evidence.get("blocked_ports") == [port], evidence
    assert evidence.get("service_detail"), evidence

    # No request was made against a service that is not there.
    assert not requests, "no request against a service that is not there"


def test_api_test_does_not_restart_a_live_service(tmp_path: Path, monkeypatch):
    import service_freshness
    import service_manager

    port = 18997
    agent, decl = _service_agent(tmp_path, port)
    monkeypatch.setattr(
        service_freshness, "probe_port",
        lambda p: PortProbe(
            port=p, listening=True, pids=[111],
            cmdlines=["python -m api.server --port 18997"],
        ),
    )

    def _must_not_run(*args, **kwargs):
        raise AssertionError("a live service must not be restarted")

    monkeypatch.setattr(service_manager, "ensure_services", _must_not_run)

    import verification_api_runner as runner

    requests = []

    def _fake_run(vp, *, artifact_dir=None):
        requests.append(vp)
        return _StubApiResult()

    monkeypatch.setattr(runner, "run_api_verification", _fake_run)

    verdict = agent._run_api_test_vp(_api_vp_on(port))

    assert verdict["status"] == "PASSED"
    assert len(requests) == 1


def test_api_test_does_not_restart_a_service_the_plan_never_declared(
    tmp_path: Path, monkeypatch
):
    """A third-party endpoint is not ours to restart."""
    import service_freshness
    import service_manager

    port = 18996
    agent, decl = _service_agent(tmp_path, 18995)
    monkeypatch.setattr(
        service_freshness, "probe_port",
        lambda p: PortProbe(port=p, listening=False),
    )

    def _must_not_run(*args, **kwargs):
        raise AssertionError("an undeclared service must not be restarted")

    monkeypatch.setattr(service_manager, "ensure_services", _must_not_run)

    import verification_api_runner as runner

    requests = []

    def _fake_run(vp, *, artifact_dir=None):
        requests.append(vp)
        return _StubApiResult()

    monkeypatch.setattr(runner, "run_api_verification", _fake_run)

    verdict = agent._run_api_test_vp(_api_vp_on(port))

    assert verdict["status"] == "PASSED"
    assert len(requests) == 1
