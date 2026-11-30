"""The executor's token must not leave the authority, and the state
endpoints must not answer a caller that is not the bundled UI.

What this file is
-----------------
The runtime half of test-design decision point 11: *an AST gate, a
runtime token scan and endpoint auth are three complementary layers,
and a missing one leaves a bypass surface.*

* The **AST gate** (``backend/tests/static_gates/``) says that the
  authority is the only writer of an authority row.  It is about the
  *shape* of the code.
* The **token scan** (this file, first half) says that the secret the
  authority mints does not travel to the places a reader can see.  It
  is about the *runtime*.
* The **endpoint auth** (this file, second half) says that the three
  state endpoints do not answer a caller that did not come from the
  bundled UI.  It is about the *caller*.

The three are complementary because each one closes a hole the other
two leave open.  A gate cannot see a token that a log line prints; a
scan cannot see a route that answers an unauthenticated caller; and
neither of them can see a *second* writer that the allowlist forgot.

Why the token is a secret at all
--------------------------------
``executor_token`` is the opaque handle of one executor generation.
Whoever holds it can act as that generation: the routing row is the
record of "who owns this plan right now", and the token is how a
writer proves it is that writer and not a superseded one.  A token
that reaches a log line, an audit row or an HTTP response has left the
row it belonged to -- and a log file is the one place a secret that
was supposed to stay in a database reliably ends up readable by
everybody with access to the machine.

What is allowed
---------------
An eight-character *prefix* of the token.  A prefix names a generation
for a human reading a log line ("epoch 4, token a1b2c3d4") without
naming it for a caller who could act on it.  The scan therefore
reports the WHOLE token only -- and the negative control below proves
the scan is not vacuous.

What is deliberately NOT scanned
--------------------------------
The plan's process ledger (``process_ledger.jsonl``).  It records the
full token on purpose: it is the record of which generation a process
belongs to, and the reaper decides what to kill by it.  A ledger that
did not carry the token could not identify a stale process.  The
ledger is plan-scoped and stays inside the plan's own directory; the
three surfaces scanned here are the ones that leave the plan.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Set

import pytest
from fastapi.testclient import TestClient

import executor_runtime
import request_guard
import state_authority

#: How many characters of a token may show up in a place that is allowed
#: to name a generation.  A prefix is for a human reading a log line; the
#: whole token is for the process that owns the generation.
TOKEN_PREFIX_LENGTH = 8

#: The three state endpoints.  Each one answers with the plan's own
#: facts -- its phase, its version, the pid of the executor that owns it
#: -- so each one is a place where an unauthorised caller could learn
#: what the workflow is doing.
STATE_ENDPOINTS = (
    "GET /api/system/active",
    "POST /api/execution/{plan_id}/start",
    "POST /api/execution/{plan_id}/stop",
)

#: The fields an unauthorised caller must not learn from a state
#: endpoint: which executor owns the plan, what phase it is in, and how
#: far it has got.
FORBIDDEN_RESPONSE_FIELDS = ("executor_pid", "phase", "version")


# ---------------------------------------------------------------------------
# The scan
# ---------------------------------------------------------------------------


def full_token_offsets(text: str, token: str) -> List[int]:
    """Where *text* carries the whole of *token*.

    The whole token, and only the whole token.  An eight-character
    prefix names a generation for a human without naming it for a
    caller who could act on it, so a prefix is not a leak and must not
    be reported as one.

    Returns the offsets of the occurrences, so a failure can say
    *where* the token was found rather than only that it was.
    """
    if not token:
        raise ValueError(
            "an empty token would be found in every text; a scan that "
            "cannot fail is not a scan"
        )
    offsets: List[int] = []
    start = text.find(token)
    while start != -1:
        offsets.append(start)
        start = text.find(token, start + 1)
    return offsets


def _leak_report(text: str, token: str, where: str) -> str:
    """The failure message for a token that was found, or ``""``."""
    offsets = full_token_offsets(text, token)
    if not offsets:
        return ""
    snippets = [
        text[max(0, offset - 24): offset + len(token) + 24]
        for offset in offsets
    ]
    return (
        f"the whole executor token appears {len(offsets)} time(s) in "
        f"{where}: {snippets!r}. The token is the handle of one "
        f"executor generation; a reader that holds it can act as that "
        f"generation, so it must not leave the row that owns it"
    )


def _keys_in(payload: Any) -> Set[str]:
    """Every key that appears anywhere in a JSON payload.

    Recursive on purpose: the state endpoints answer with nested
    envelopes, and a field hidden one level down is still a field the
    caller can read.
    """
    found: Set[str] = set()
    if isinstance(payload, dict):
        for key, value in payload.items():
            found.add(str(key))
            found |= _keys_in(value)
    elif isinstance(payload, list):
        for item in payload:
            found |= _keys_in(item)
    return found


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def app():
    """The FastAPI app under test.

    Imported lazily: the module collection must not depend on the whole
    backend stack being importable.
    """
    import server

    return server.app


@pytest.fixture()
def client(app):
    """A client for the guarded API.

    The suite's hermetic plugin injects ``X-PDT-Request: 1`` into every
    ``TestClient``, so this client satisfies the request guard; the
    unauthorised cases pop the header back out.
    """
    return TestClient(app)


@pytest.fixture()
def executor_plan(make_plan):
    """A plan the authority has handed to an executor.

    The routing row carries a real ``executor_token`` -- minted by the
    authority itself, never written by the test -- and a live pid, so
    the plan is on the roster and the scans below are looking at a
    system that really holds a secret.

    The pid is this process's own: it is alive for the length of the
    test, and it costs no subprocess.  The point of the fixture is the
    *token*, not the liveness.
    """
    plan_id = make_plan(phase="executing", version=3, epoch=1)
    handle = state_authority.start_stage(plan_id, role="execution")
    bound = state_authority.bind_pid(
        handle, os.getpid(), datetime.now().isoformat()
    )
    assert bound.ok, f"the pid could not be bound to the generation: {bound!r}"
    return plan_id, handle


def _write_tasks_file(plan_dir: Path) -> None:
    """Put a task list in the plan's directory.

    ``POST /api/execution/{id}/start`` answers 404 when the plan has no
    task file, and a 404 would prove nothing about the body the
    endpoint publishes when it does answer.
    """
    (plan_dir / "tasks.json").write_text(
        json.dumps({"tasks": [{"id": "task-1", "status": "pending"}]}),
        encoding="utf-8",
    )


@pytest.fixture()
def running_executor(executor_plan):
    """Make the plan look like a run that is really going on.

    ``executing`` is the one phase in the vocabulary that describes a
    PROCESS rather than the plan's artefacts, so a reader that sees it
    with no execution record behind it refuses it -- "a routing row can
    hold it with nothing running behind it", and the reader is right.
    The production code writes the in-memory record before it stamps
    the phase, so that is what this writes: the same in-memory entry,
    in the same registry, for the length of the test.
    """
    plan_id, handle = executor_plan
    import server

    server._execution_state[plan_id] = {
        "status": "running",
        "process": None,
        "started_at": datetime.now().isoformat(),
    }
    try:
        yield plan_id, handle
    finally:
        server._execution_state.pop(plan_id, None)


# ---------------------------------------------------------------------------
# The scan itself
# ---------------------------------------------------------------------------


def test_a_token_written_on_purpose_is_found():
    """The negative control: the scan is not vacuous.

    A scanner that finds nothing is indistinguishable from a scanner
    that does not work.  So the token is written into a text on purpose,
    and the scan has to report it.
    """
    token = "a1b2c3d4e5f60718293a4b5c6d7e8f90"

    offsets = full_token_offsets(f"the executor's token is {token}.", token)

    assert offsets, (
        "a token that was written into a text on purpose was not found -- "
        "the scan this file relies on cannot fail, so it proves nothing"
    )


def test_a_prefix_of_the_token_is_not_the_token():
    """An eight-character prefix is allowed, and is not reported.

    The prefix names a generation for a human reading a log line
    without naming it for a caller who could act on it.  A scan that
    flagged prefixes would make the allowed prefix impossible to write.
    """
    token = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    prefix = token[:TOKEN_PREFIX_LENGTH]

    assert prefix in token
    assert full_token_offsets(f"token={prefix}", token) == [], (
        "an eight-character prefix was reported as the token itself; the "
        "scan has to report the WHOLE token and nothing shorter"
    )


def test_an_empty_token_is_refused():
    """A scan against an empty token would match everywhere."""
    with pytest.raises(ValueError):
        full_token_offsets("anything", "")


# ---------------------------------------------------------------------------
# Surface one: the executor's log
# ---------------------------------------------------------------------------


def test_the_executor_log_carries_no_full_token(
    isolated_data_root, executor_plan
):
    """The executor's log names the generation, never the token.

    The executor's own output is the one stream every operator, every
    log shipper and every support bundle can read, so a token printed
    there is a token that has left the row it belonged to.

    The child prints the PREFIX of the token it was handed: the prefix
    really is in the log, which is what makes the assertion below
    non-vacuous -- the log is not empty, and the token really was
    within reach of being written there.
    """
    plan_id, handle = executor_plan
    plan_dir = isolated_data_root.plan_dir(plan_id)

    spec = executor_runtime.ExecutorSpec(
        argv=[
            sys.executable,
            "-c",
            "import os; print('token prefix:', "
            "os.environ.get('PDT_EXECUTOR_TOKEN', '')[:8])",
        ],
        plan_dir=plan_dir,
        log_name="executor.log",
        token=handle.token,
        role=executor_runtime.ROLE_EXECUTOR,
        epoch=handle.epoch,
        plan_id=plan_id,
    )
    spawned = executor_runtime.spawn(spec)
    spawned.process.wait(timeout=60)

    log_text = Path(spawned.log_path).read_text(encoding="utf-8")

    assert handle.token[:TOKEN_PREFIX_LENGTH] in log_text, (
        "the executor's log does not carry the prefix the child was "
        "given -- the log the scan reads is not the log the executor "
        "writes to, so the scan below would prove nothing"
    )
    report = _leak_report(log_text, handle.token, "the executor's log")
    assert not report, report


def test_a_token_written_into_the_executor_log_is_found(
    isolated_data_root, executor_plan
):
    """The negative control for the log surface.

    The token is appended to the executor's log on purpose; the scan
    has to report it.  Without this, "the log carries no token" could
    be true because the scan never looks at the log.
    """
    plan_id, handle = executor_plan
    plan_dir = isolated_data_root.plan_dir(plan_id)

    spec = executor_runtime.ExecutorSpec(
        argv=[sys.executable, "-c", "print('the executor ran')"],
        plan_dir=plan_dir,
        log_name="executor.log",
        token=handle.token,
        role=executor_runtime.ROLE_EXECUTOR,
        epoch=handle.epoch,
        plan_id=plan_id,
    )
    spawned = executor_runtime.spawn(spec)
    spawned.process.wait(timeout=60)

    with open(spawned.log_path, "a", encoding="utf-8") as handle_file:
        handle_file.write(f"the token is {handle.token}\n")

    log_text = Path(spawned.log_path).read_text(encoding="utf-8")

    assert full_token_offsets(log_text, handle.token), (
        "a token written into the executor's log on purpose was not "
        "found -- the scan cannot fail, so it proves nothing"
    )


# ---------------------------------------------------------------------------
# Surface two: the audit trail
# ---------------------------------------------------------------------------


def test_the_audit_trail_carries_no_full_token(
    isolated_data_root, executor_plan
):
    """``state_audit.detail`` records what happened, not who held the secret.

    The audit trail is the record every disagreement is read back from,
    and it is read by people who are not the executor.  The authority
    writes the phase, the version, the epoch and the reason there --
    the token is the one thing that does not belong: it is the handle,
    not the story.
    """
    plan_id, handle = executor_plan

    conn = isolated_data_root.connect()
    try:
        rows = conn.execute(
            "SELECT detail FROM state_audit WHERE plan_id = ? ORDER BY rowid",
            (plan_id,),
        ).fetchall()
    finally:
        conn.close()

    assert rows, (
        "the audit trail holds no row for this plan -- the scan would "
        "read nothing and prove nothing"
    )
    for (detail,) in rows:
        report = _leak_report(
            str(detail), handle.token, "the audit trail's detail"
        )
        assert not report, report


def test_a_token_written_into_the_audit_detail_is_found(
    isolated_data_root, executor_plan
):
    """The negative control for the audit surface.

    The token is put into a detail on purpose; the scan has to report
    it.
    """
    plan_id, handle = executor_plan

    conn = isolated_data_root.connect()
    try:
        conn.execute(
            "INSERT INTO state_audit (plan_id, ts, actor_role, epoch, "
            "expect, outcome, reason_code, detail) VALUES (?, ?, ?, ?, "
            "?, ?, ?, ?)",
            (
                plan_id,
                datetime.now().isoformat(),
                "execution",
                handle.epoch,
                "{}",
                "applied",
                None,
                json.dumps({"token": handle.token}),
            ),
        )
        conn.commit()
        rows = conn.execute(
            "SELECT detail FROM state_audit WHERE plan_id = ? ORDER BY rowid",
            (plan_id,),
        ).fetchall()
    finally:
        conn.close()

    assert any(
        full_token_offsets(str(detail), handle.token) for (detail,) in rows
    ), (
        "a token written into an audit detail on purpose was not found -- "
        "the scan cannot fail, so it proves nothing"
    )


# ---------------------------------------------------------------------------
# Surface three: the state endpoints
# ---------------------------------------------------------------------------


def test_the_roster_carries_no_full_token(client, running_executor):
    """``GET /api/system/active`` names the executor, never the token.

    The roster is the endpoint that publishes the most: the pid of the
    executor, the phase, the version, the generation.  All of those are
    facts about the plan.  The token is the handle that lets its holder
    act, and it has no business in a roster.
    """
    plan_id, handle = running_executor

    response = client.get("/api/system/active")

    assert response.status_code == 200, response.text
    assert plan_id in response.text, (
        "the plan is not on the roster -- the response proves nothing "
        "about what the roster says about a plan that has an executor"
    )
    report = _leak_report(response.text, handle.token, "the roster")
    assert not report, report


def test_the_start_refusal_carries_no_full_token(
    client, executor_plan, isolated_data_root, tmp_path
):
    """``POST /api/execution/{id}/start`` answers with the refusal envelope.

    The envelope names the code, the phase and the version -- the facts
    a caller needs to decide what to do next.  The token is not one of
    them.
    """
    plan_id, handle = executor_plan
    _write_tasks_file(isolated_data_root.plan_dir(plan_id))
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    response = client.post(
        f"/api/execution/{plan_id}/start",
        json={"project_dir": str(project_dir)},
    )

    assert response.status_code == 409, response.text
    body = response.json()
    assert body.get("error", {}).get("code") == "STATE_NOT_ALLOWED", (
        f"the start did not answer with the authority's refusal envelope: "
        f"{body!r}. A 409 from somewhere else would say nothing about the "
        f"body the endpoint publishes when it refuses"
    )
    report = _leak_report(response.text, handle.token, "the start refusal")
    assert not report, report


def test_the_stop_answer_carries_no_full_token(client, executor_plan):
    """``POST /api/execution/{id}/stop`` answers about the stop, not the token."""
    plan_id, handle = executor_plan

    response = client.post(f"/api/execution/{plan_id}/stop")

    assert response.status_code == 200, response.text
    report = _leak_report(response.text, handle.token, "the stop answer")
    assert not report, report


# ---------------------------------------------------------------------------
# The caller: the state endpoints and an unauthorised request
# ---------------------------------------------------------------------------


def _call(client: TestClient, method: str, path: str, **kwargs) -> Any:
    """Make one call with the guard header removed.

    The suite's hermetic plugin injects ``X-PDT-Request: 1`` into every
    ``TestClient``; popping it off is how a bare request is put on the
    wire.  It removes what the plugin added -- it does not add a
    bypass.
    """
    client.headers.pop(request_guard.REQUEST_HEADER, None)
    return client.request(method, path, **kwargs)


@pytest.mark.parametrize("endpoint", STATE_ENDPOINTS)
def test_an_unauthorised_state_endpoint_is_refused(
    endpoint, client, executor_plan, isolated_data_root, tmp_path
):
    """An unauthorised caller gets 401/403 and nothing about the plan.

    The three state endpoints are the ones that publish what the
    workflow is doing.  The request guard refuses them before the
    handler runs, so the body carries the refusal and nothing else --
    no pid, no phase, no version.
    """
    plan_id, handle = executor_plan
    _write_tasks_file(isolated_data_root.plan_dir(plan_id))
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    method, template = endpoint.split(" ", 1)
    path = template.format(plan_id=plan_id)
    kwargs: Dict[str, Any] = {}
    if method == "POST":
        kwargs["json"] = {"project_dir": str(project_dir)}

    response = _call(client, method, path, **kwargs)

    assert response.status_code in (401, 403), (
        f"{endpoint} answered {response.status_code} to a request with no "
        f"guard header; the request guard has to refuse it"
    )

    body = response.json()
    assert body.get("error") == "forbidden", (
        f"{endpoint} answered {response.status_code} with {body!r}; the "
        f"refusal has to be the request guard's, which answers before "
        f"the handler runs"
    )
    leaked = sorted(_keys_in(body) & set(FORBIDDEN_RESPONSE_FIELDS))
    assert not leaked, (
        f"{endpoint} answered an unauthorised caller with {leaked!r}; the "
        f"refusal must not carry any fact about the plan"
    )
    assert "executor_pid" not in response.text, (
        f"{endpoint} named the executor's pid in the body it gave an "
        f"unauthorised caller"
    )
    report = _leak_report(response.text, handle.token, endpoint)
    assert not report, report


@pytest.mark.parametrize("endpoint", STATE_ENDPOINTS)
def test_the_state_endpoints_answer_an_authorised_caller(
    endpoint, client, executor_plan, isolated_data_root, tmp_path
):
    """The positive control: the endpoints exist and answer.

    A refusal that answered 403 to everybody would satisfy the test
    above.  This one says the same call, with the header the guard
    wants, is served -- so what the unauthorised case proves is the
    guard's doing.
    """
    plan_id, handle = executor_plan
    _write_tasks_file(isolated_data_root.plan_dir(plan_id))
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    method, template = endpoint.split(" ", 1)
    path = template.format(plan_id=plan_id)
    kwargs: Dict[str, Any] = {}
    if method == "POST":
        kwargs["json"] = {"project_dir": str(project_dir)}

    response = client.request(method, path, **kwargs)

    assert response.status_code != 403, (
        f"{endpoint} answered 403 to an authorised caller: {response.text}"
    )
