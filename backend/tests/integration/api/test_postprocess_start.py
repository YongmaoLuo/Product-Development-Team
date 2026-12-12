"""``POST /api/verification/{id}/postprocess/start`` — the stranded-plan exit.

Background
----------
The finishing stage (收尾阶段) is entered from **one** place: the
verification gate in ``verification_loop._handle_passed_round``.  That gate
asks whether the plan declares a requirement book
(``postprocess.spec.has_postprocess_spec``) **at the moment the round
passes**.  A plan that had no book then went straight to ``completed`` —
the finishing stage never ran, and nothing would run it later.

So a plan whose book is written *after* the verdict is stranded: it
passed, the workflow considers it over, and the book nobody ever read.
The real case is ``20261210-UI-visibility-contra-2``: its verification
passed on 2026-12-11, the plan went ``completed``, the book was written
on 2026-12-12 — and the finishing stage still had not run.

What is pinned here
-------------------
1. **The three gates.**  The route refuses anything it cannot vouch for,
   and it refuses it *before* anything is written or started:
   the phase (only ``completed`` / ``verification_passed``), the verdict
   (``plan_verification.verification_status`` must be exactly
   ``passed``), and the book (a legal requirement book must exist).
2. **The happy path.**  A plan at ``completed`` whose verification
   passed and which declares a book answers 200, moves to
   ``post_processing``, and starts the stage — through the stubbed seam,
   exactly once.
3. **Nothing is re-run.**  The verdict is *read*, never produced: the
   verification row's round and the routing row are untouched, and no
   verification report or repair queue is written.
4. **The stranded case is refused, not guessed at.**  A plan at
   ``completed`` whose verification row is missing or says anything but
   ``passed`` is refused — ``completed`` is also where a plan lands when
   its *execution* finished, so the phase alone does not say the
   verification passed.
5. **A parked plan has its own door.**  ``postprocess_failed`` is
   refused with a detail that points at ``/postprocess/resume`` — the
   route that spends a retry budget.
6. **The second call is refused.**  The phase is moved *before* the
   stage starts, so the second call reads ``post_processing`` and is
   refused with a 409.

Nothing here runs the stage: ``verification_loop._start_postprocess`` is
stubbed, so no thread is spawned and no command is executed.  The plan's
directory and the state database are both temporary — the real
``plans/`` tree and the real ``state.db`` are never touched.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import server
import verification_loop
from routes import verification as routes_verification
from server import app
from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from state_machine.repositories.routing_repository import RoutingRepository
from state_machine.repositories.verification_repository import (
    VerificationRepository,
)
from tests.fixtures.postprocess.builders import make_item, make_progress, make_spec


PLAN_ID = "20261210-UI-visibility-contra-2"

#: The repository root — the two changelogs live there.
REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Per-test plans directory + state.db isolation."""
    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    migrate(conn)
    conn.close()

    monkeypatch.setattr(server, "PLANS_DIR", plans_dir)
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans_dir))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(db_path))
    monkeypatch.setattr(server, "_state_db_path", lambda request=None: db_path)
    server._execution_state.clear()
    server._verification_state.clear()

    yield plans_dir, db_path

    server._execution_state.clear()
    server._verification_state.clear()


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def starts(monkeypatch):
    """Record the stage starts instead of running the finishing stage."""
    calls = []

    def _fake(plan_id, on_failure=None):
        calls.append(plan_id)

    monkeypatch.setattr(verification_loop, "_start_postprocess", _fake)
    return calls


@pytest.fixture(autouse=True)
def _isolated_base_drift_env(monkeypatch):
    """The base-drift knobs must not come from somebody's shell.

    ``PDT_BASE_DRIFT_ENABLED=0`` switches the whole check off and
    ``PDT_BASE_DRIFT_BASE=upstream/main`` points it at another ref —
    either one would make the base-alignment cases here fail for a
    reason that has nothing to do with the code under test.  The same
    three variables are cleared in
    ``backend/tests/unit/test_base_drift_dirty_tree_incident.py``.
    """
    monkeypatch.delenv("PDT_BASE_DRIFT_ENABLED", raising=False)
    monkeypatch.delenv("PDT_BASE_DRIFT_BASE", raising=False)
    monkeypatch.delenv("PDT_BASE_DRIFT_MODE", raising=False)


@pytest.fixture
def phase_events():
    """The ``plan_phase_changed`` events this plan published, in order."""
    from notifications.state_events import (
        KIND_PLAN_PHASE_CHANGED,
        STATE_EVENT_BUS,
    )

    collected = []

    def _collect(event):
        if event.kind == KIND_PLAN_PHASE_CHANGED and event.plan_id == PLAN_ID:
            collected.append(dict(event.payload))

    STATE_EVENT_BUS.subscribe(_collect)
    try:
        yield collected
    finally:
        STATE_EVENT_BUS.unsubscribe(_collect)


def _seed_plan(
    plans_dir: Path,
    db_path: Path,
    *,
    phase: str,
    verification_status: str | None = "passed",
    plan_id: str = PLAN_ID,
) -> Path:
    """A plan whose routing row sits at ``phase``.

    ``verification_status=None`` means "no ``plan_verification`` row at
    all" — the legacy shape, where the plan reached ``completed``
    before the verification row existed.

    ``plan_id`` is the plan's own id; the archived case needs a
    directory whose name sorts at or before the archive cutoff.
    """
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(plan_id, phase)
        if verification_status is not None:
            VerificationRepository(conn).insert(plan_id, verification_status)
    finally:
        conn.close()
    return plan_dir


def _write_book(plan_dir: Path) -> None:
    """A legal requirement book — one item, the seven declared keys."""
    book = make_spec([make_item(id="verify-head-in-main")])
    (plan_dir / "postprocess.json").write_text(
        json.dumps(book, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _read_phase(db_path: Path, plan_id: str = PLAN_ID) -> str:
    conn = open_db(db_path)
    try:
        row = RoutingRepository(conn).current(plan_id)
    finally:
        conn.close()
    return (row or {}).get("current_phase")


def _read_verification_row(db_path: Path):
    conn = open_db(db_path)
    try:
        row = VerificationRepository(conn).current(PLAN_ID)
    finally:
        conn.close()
    return row


def test_a_passed_plan_with_a_book_starts_the_stage(env, client, starts):
    """The happy path: 200, the plan moves, the stage starts once."""
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    body = response.json()
    assert body["plan_id"] == PLAN_ID
    assert body["started"] is True
    assert body["phase"] == "post_processing"

    # The plan left the terminal phase.
    assert _read_phase(db_path) == "post_processing"

    # The stage was started — through the stubbed seam, exactly once.
    assert starts == [PLAN_ID]


def test_a_passed_plan_at_verification_passed_also_starts_the_stage(
    env, client, starts,
):
    """``verification_passed`` is the verification family's own terminal."""
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="verification_passed")
    _write_book(plan_dir)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    assert response.json()["started"] is True
    assert _read_phase(db_path) == "post_processing"
    assert starts == [PLAN_ID]


def test_the_verdict_is_read_not_produced(env, client, starts):
    """Nothing is re-run: the round, the verdict and the phase stay put.

    The route **reads** the verdict.  It must not spend a round, must not
    touch the verification report, and must not move the plan anywhere
    but ``post_processing``.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    before = _read_verification_row(db_path)
    assert before["verification_status"] == "passed"

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200

    after = _read_verification_row(db_path)
    assert after["verification_status"] == "passed"
    assert after["round"] == before["round"]
    assert after["max_rounds"] == before["max_rounds"]
    assert after["results"] == before["results"]
    assert after["verdicts"] == before["verdicts"]

    # No verification artefact was written next to the plan.
    assert not (plan_dir / "verification_report.json").exists()
    assert not (plan_dir / "verification_repair_tasks.json").exists()


@pytest.mark.parametrize("phase", ["verification_running", "executing", "failed", "stopped"])
def test_a_plan_that_is_not_over_cannot_start_the_stage(
    env, client, starts, phase,
):
    """Only ``completed`` / ``verification_passed`` may start the stage."""
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase=phase)
    _write_book(plan_dir)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "phase_mismatch"
    assert body["current_phase"] == phase
    # The phase did not move and nothing was started.
    assert _read_phase(db_path) == phase
    assert starts == []


def test_a_plan_without_a_passed_verdict_cannot_start_the_stage(
    env, client, starts,
):
    """``completed`` alone does not say the verification passed."""
    plans_dir, db_path = env
    plan_dir = _seed_plan(
        plans_dir, db_path, phase="completed", verification_status="failed",
    )
    _write_book(plan_dir)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "verification_not_passed"
    assert body["verification_status"] == "failed"
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_legacy_completed_plan_without_a_verification_row_is_refused(
    env, client, starts,
):
    """No verification row means the verdict is unknown — so it is refused."""
    plans_dir, db_path = env
    plan_dir = _seed_plan(
        plans_dir, db_path, phase="completed", verification_status=None,
    )
    _write_book(plan_dir)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "verification_not_passed"
    assert body["verification_status"] is None
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_plan_without_a_book_cannot_start_the_stage(env, client, starts):
    """No requirement book, no finishing stage."""
    plans_dir, db_path = env
    _seed_plan(plans_dir, db_path, phase="completed")

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "no_postprocess_spec"
    assert "postprocess.json" in body["detail"]
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_plan_with_an_illegal_book_cannot_start_the_stage(
    env, client, starts,
):
    """A malformed book is not a book — and it is not "no book" either.

    The file **is** there, so telling the operator to write it sends
    them to write a file they already wrote.  The answer says what is
    wrong with it instead, and the loader's message names the entry
    that is wrong — that is the whole point of writing the id into
    every rejection message.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    # Not JSON at all.
    (plan_dir / "postprocess.json").write_text("{not json", encoding="utf-8")

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "postprocess_spec_invalid"
    # The detail carries the reason — not "there is no book".
    assert "JSON" in body["detail"], body["detail"]
    assert "没有收尾要求书" not in body["detail"], body["detail"]
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_an_illegal_book_names_the_entry_that_is_wrong(
    env, client, starts,
):
    """The answer names the **entry**, so the author knows what to open.

    "The book is illegal" tells the author nothing; the loader writes
    the offending entry's id into every rejection message, and that id
    has to survive the trip into the answer.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    book = make_spec([make_item(id="verify-head-in-main")])
    book["items"][0]["external"] = True
    book["items"][0].pop("command", None)
    (plan_dir / "postprocess.json").write_text(
        json.dumps(book, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "postprocess_spec_invalid"
    assert "verify-head-in-main" in body["detail"], body["detail"]
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_parked_plan_is_pointed_at_the_resume_route(env, client, starts):
    """``postprocess_failed`` has its own door, and the detail says so."""
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="postprocess_failed")
    _write_book(plan_dir)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "phase_mismatch"
    assert body["current_phase"] == "postprocess_failed"
    assert "/postprocess/resume" in body["detail"]
    assert _read_phase(db_path) == "postprocess_failed"
    assert starts == []


def test_the_second_call_is_refused(env, client, starts):
    """The phase move is what serialises the two calls."""
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    first = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")
    assert first.status_code == 200

    second = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert second.status_code == 409
    body = second.json()
    assert body["error"] == "phase_mismatch"
    assert body["current_phase"] == "post_processing"
    # The stage was started once, not twice.
    assert starts == [PLAN_ID]


def test_an_unknown_plan_is_a_404(env, client, starts):
    """No plan, no start."""
    plans_dir, db_path = env

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 404
    assert "没有这个 plan" in response.json()["detail"]
    assert starts == []


# ---------------------------------------------------------------------------
# The review findings (2026-12-12): the claim is atomic, the phase that is
# answered is the phase that landed, the branch is aligned, the stage has not
# already finished, and a start that fails gives the phase back.
# ---------------------------------------------------------------------------


def _rendezvous_at_the_gate(monkeypatch, parties: int) -> None:
    """Make the first ``parties`` phase reads happen **at the same time**.

    The rendezvous sits on the **gate read** (``RoutingRepository.current``),
    not on the write: the gate read is the one every implementation of
    this route performs, so the two requests are guaranteed to have read
    the same phase before either of them writes.  A barrier on the write
    would only prove something about the implementation that has it —
    and the pre-fix route (which writes the phase without any
    compare-and-set) would slip past it, turning the case into a race
    instead of a reproduction.

    Only the first ``parties`` reads wait; every later read (the
    helpers' own reads, the write path's own row check) goes straight
    through, so no call can hang on a barrier nobody else will reach.
    """
    original_current = RoutingRepository.current
    barrier = threading.Barrier(parties)
    state = {"seen": 0}
    lock = threading.Lock()

    def _wait_once(self, *args, **kwargs):
        with lock:
            state["seen"] += 1
            first = state["seen"] <= parties
        if first:
            try:
                barrier.wait(timeout=20)
            except threading.BrokenBarrierError:  # pragma: no cover
                pass
        return original_current(self, *args, **kwargs)

    monkeypatch.setattr(RoutingRepository, "current", _wait_once)


def _read_row(db_path: Path) -> dict:
    """The plan's whole routing row."""
    conn = open_db(db_path)
    try:
        row = RoutingRepository(conn).current(PLAN_ID)
    finally:
        conn.close()
    return dict(row or {})


def _write_terminal_report(plan_dir: Path, terminal_status: str = "completed") -> None:
    """A terminal report — the finishing stage's own answer."""
    (plan_dir / "postprocess_report.json").write_text(
        json.dumps(
            {
                "spec_sha256": "0" * 64,
                "terminal_status": terminal_status,
                "items": [],
                "failure_context_ref": None,
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )


def _git(repo: Path, *args: str) -> str:
    """Run one git command inside ``repo`` and return its stdout."""
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _make_git_repo(root: Path, kind: str) -> Path:
    """A git work tree, and the branch's relation to ``origin/main``.

    ``"aligned"``      — ``origin/main`` is an ancestor of ``HEAD``: the
                         branch carries its base.
    ``"behind"``       — ``origin/main`` moved on without the branch: the
                         branch is **behind** its base.
    ``"no_base_ref"``  — a git work tree that never knew a base ref, so
                         ``origin/main`` does not resolve.
    """
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "postprocess start test")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "first")
    first = _git(repo, "rev-parse", "HEAD")

    if kind == "aligned":
        _git(repo, "update-ref", "refs/remotes/origin/main", first)
        (repo / "b.txt").write_text("two\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "second")
    elif kind == "behind":
        # The base moves on without the branch: main gets a commit the
        # branch never saw, and the branch is checked out again.
        _git(repo, "checkout", "-q", "-b", "feature")
        (repo / "b.txt").write_text("two\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "feature work")
        _git(repo, "checkout", "-q", "main")
        (repo / "c.txt").write_text("three\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "upstream work")
        _git(
            repo, "update-ref", "refs/remotes/origin/main",
            _git(repo, "rev-parse", "HEAD"),
        )
        _git(repo, "checkout", "-q", "feature")
    elif kind == "no_base_ref":
        (repo / "b.txt").write_text("two\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "second")
    else:  # pragma: no cover — a typo in a test
        raise AssertionError(f"unknown repo kind {kind!r}")
    return repo


def test_two_concurrent_starts_produce_exactly_one_start(env, starts, monkeypatch):
    """The claim is atomic: of two calls at once, exactly one starts.

    The old route read the phase, checked it, and only then wrote
    ``post_processing`` — a read-then-write window in which two calls
    both passed the gate and both started the stage (the outward
    actions of the requirement book included).

    The claim is now one compare-and-set: the write only happens while
    the row still says ``completed``, and it happens inside the
    transaction that performs it.  So the loser never gets past the
    gate, and it is told why.

    The two calls are made to arrive **at the same time**: the gate read
    is wrapped in a barrier, so both requests have read the same phase
    before either of them writes.  That is the reproduction of the old
    defect: two calls, one phase, both past the gate.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    _rendezvous_at_the_gate(monkeypatch, 2)

    responses = []
    lock = threading.Lock()

    def _call() -> None:
        # One client per thread: the two requests are two conversations.
        # The client is NOT used as a context manager on purpose: that
        # would run the app's lifespan, which takes the instance lock
        # the test environment already holds.
        thread_client = TestClient(app)
        response = thread_client.post(
            f"/api/verification/{PLAN_ID}/postprocess/start"
        )
        with lock:
            responses.append(response)

    threads = [threading.Thread(target=_call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert len(responses) == 2, "both calls must have answered"
    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200, 409], (
        f"exactly one call may start the stage and the other must be "
        f"refused; got {statuses}"
    )

    refused = [r for r in responses if r.status_code == 409][0]
    assert refused.json()["error"] == "phase_mismatch"

    # The stage was started exactly once — not twice.
    assert starts == [PLAN_ID]
    assert _read_phase(db_path) == "post_processing"


def test_six_concurrent_starts_produce_exactly_one_start(env, starts, monkeypatch):
    """Six calls at once: still exactly one start."""
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    _rendezvous_at_the_gate(monkeypatch, 6)

    responses = []
    lock = threading.Lock()

    def _call() -> None:
        thread_client = TestClient(app)
        response = thread_client.post(
            f"/api/verification/{PLAN_ID}/postprocess/start"
        )
        with lock:
            responses.append(response)

    threads = [threading.Thread(target=_call) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    statuses = sorted(response.status_code for response in responses)
    assert statuses.count(200) == 1, (
        f"exactly one of six concurrent starts may succeed; got {statuses}"
    )
    assert statuses.count(409) == 5, (
        f"the other five must be refused with a 409; got {statuses}"
    )
    assert starts == [PLAN_ID]


def test_the_phase_that_is_answered_is_the_phase_that_landed(env, client, starts):
    """The claim is a real CAS write, not a best-effort sidecar write.

    The authority owns the phase column and the version, so a claim that
    went through it moves the version.  And the **history** it keeps is
    the history of the phases the plan really went through: the
    operator's forced interlude into the finishing stage is not one of
    them — the plan comes back out of it, so it never left the phase it
    came from, and the history says exactly that.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    before = _read_row(db_path)
    assert before["current_phase"] == "completed"
    before_ledger = json.loads(before["completed_phases"] or "[]")

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    after = _read_row(db_path)
    assert after["current_phase"] == "post_processing"
    # The authority counts writes: the claim moved the version.
    assert after["version"] == before["version"] + 1
    # ...and the history says what the plan really went through — the
    # claim did not invent a phase the plan never left.
    ledger = json.loads(after["completed_phases"] or "[]")
    assert ledger == before_ledger, (
        f"the claim changed the phase history: {before_ledger} -> {ledger}"
    )
    assert "post_processing" not in ledger


def test_a_plan_whose_phase_moved_under_the_gate_is_refused(
    env, client, starts, monkeypatch,
):
    """The claim is guarded by the phase the gate read.

    The phase can move between the gate and the write — the watchdog
    flips a plan to ``failed`` mid-round, an operator forces a
    terminal, the scheduler moves it on.  A write that is not guarded
    by the phase that was read would start the finishing stage behind a
    phase nobody approved; the compare-and-set refuses it and the
    plan stays where the other writer put it.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    original_current = RoutingRepository.current
    state = {"moved": False}

    def _moved_under_us(self, plan_id):
        row = original_current(self, plan_id)
        if not state["moved"]:
            state["moved"] = True
            # Somebody else moves the plan while the gate is reading.
            other = open_db(db_path)
            try:
                migrate(other)
                RoutingRepository(other).try_mark_phase(
                    plan_id, ("completed",), "failed"
                )
            finally:
                other.close()
        return row

    monkeypatch.setattr(RoutingRepository, "current", _moved_under_us)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "phase_mismatch"
    # The plan is where the other writer put it — the stage did not run.
    assert _read_phase(db_path) == "failed"
    assert starts == []


def test_a_claim_that_cannot_be_written_is_a_500(env, client, starts, monkeypatch):
    """A write that did not land is never answered as a phase.

    The database refuses the claim: the route must not answer ``200
    post_processing`` (the phase is not there), and it must not start
    the stage behind a phase that does not exist.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _refused(self, *args, **kwargs):
        raise RuntimeError("the state database is not writable")

    monkeypatch.setattr(RoutingRepository, "try_mark_phase", _refused)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 500
    body = response.json()
    assert body["error"] == "postprocess_claim_failed"
    # The phase did not move, and nothing was started.
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_stage_that_cannot_start_gives_the_phase_back(env, client, monkeypatch):
    """A start that throws must not strand the plan.

    The claim is taken before the stage is started.  If the start
    throws (a thread that cannot be spawned), the plan would sit at
    ``post_processing`` with nothing running behind it — and every
    retry would be refused with a 409 that says "it is already
    running".  So the claim is given back.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _cannot_start(plan_id, on_failure=None):
        raise RuntimeError("the background thread could not be started")

    monkeypatch.setattr(verification_loop, "_start_postprocess", _cannot_start)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 500
    body = response.json()
    assert body["error"] == "postprocess_start_failed"
    # The phase is back where it was — the plan can be started again.
    assert _read_phase(db_path) == "completed"
    assert body["current_phase"] == "completed"


def test_a_plan_whose_stage_already_finished_cannot_start_the_stage(
    env, client, starts,
):
    """A finished stage is not started again.

    ``PostProcessOrchestrator.start()`` recomputes the first round from
    scratch, and a requirement book whose digest no longer matches the
    progress file's settles nothing — so every item runs again, the
    outward ones (a push, a pull request) included.  A plan that
    already carries a terminal report has run the stage; the report is
    refused here.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)
    _write_terminal_report(plan_dir, terminal_status="completed")

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "already_finished"
    assert "postprocess_report.json" in body["detail"]
    # The phase did not move and nothing was started.
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_corrupt_report_is_not_read_as_no_report(env, client, starts):
    """A damaged report is a refusal, not an empty stage.

    "The stage never ran" and "the stage's answer was destroyed" are
    different facts, and only the first one may start a stage.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)
    (plan_dir / "postprocess_report.json").write_text("{not json", encoding="utf-8")

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "postprocess_report_unreadable"
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_branch_behind_its_base_cannot_start_the_stage(env, client, starts, tmp_path):
    """A stale tree is not delivered.

    The finishing stage delivers the tree that is in the working
    directory.  A branch that is behind its base delivers a tree the
    verification never judged, so the start is refused — read-only: the
    route neither merges the base nor verifies again.

    "Read-only" is asserted on the tree itself: its HEAD, its dirt and
    the presence of an open merge are the same before the request and
    after it.  (Asserting only that ``HEAD != origin/main`` would not
    notice a route that merged the base — the merged tree is still not
    equal to the base it merged.)
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = _make_git_repo(tmp_path, "behind")
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    before = _git_state(repo)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_drift"
    assert "origin/main" in body["detail"]
    # The phase did not move and nothing was started.
    assert _read_phase(db_path) == "completed"
    assert starts == []
    # The tree was not touched: same HEAD, same dirt, no open merge.
    assert _git_state(repo) == before


def test_a_branch_that_carries_its_base_can_start_the_stage(
    env, client, starts, tmp_path,
):
    """An aligned branch starts the stage as usual."""
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = _make_git_repo(tmp_path, "aligned")
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    assert response.json()["started"] is True
    assert _read_phase(db_path) == "post_processing"
    assert starts == [PLAN_ID]


def test_a_base_that_cannot_be_resolved_cannot_start_the_stage(
    env, client, starts, tmp_path,
):
    """A git tree whose base cannot be resolved is not vouched for.

    The branch *is* a git branch, so the tree it would deliver is a
    git tree — and nothing proves it is aligned with the base.  The
    start is refused rather than guessed at.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = _make_git_repo(tmp_path, "no_base_ref")
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_plan_without_a_project_starts_the_stage(env, client, starts):
    """No project, no branch, no base — nothing to be stale.

    A plan that has no project directory has no tree to be behind, so
    the base-alignment gate has nothing to ask and the stage goes on.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    assert starts == [PLAN_ID]



# ---------------------------------------------------------------------------
# The second review round (2026-12-12): a gate that fails open, a phase
# change announced twice, a plan that is not a plan, an import that fails
# outside the rollback, a git call that may hold a request thread for
# minutes, a test that inherits somebody's shell, and a "the tree was not
# touched" assertion that could not fail.
# ---------------------------------------------------------------------------


def _fake_git(monkeypatch, *, returncode: int, stdout: str, stderr: str):
    """Make every git call this route makes answer the same way."""
    import base_drift

    def _fake(project_dir, args, timeout_sec=120):
        return subprocess.CompletedProcess(
            args=["git", "-C", str(project_dir), *[str(a) for a in args]],
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
        )

    monkeypatch.setattr(base_drift, "run_git", _fake)


def _git_state(repo: Path) -> dict:
    """The tree's state: its HEAD, its dirt, and whether a merge is open.

    ``HEAD`` alone is not enough: a route that merged the base would
    leave a **different** HEAD, but a route that only staged or started
    a merge would leave the same HEAD with a ``MERGE_HEAD`` beside it.
    The three facts together say "the tree was not touched".
    """
    return {
        "head": _git(repo, "rev-parse", "HEAD"),
        "status": _git(repo, "status", "--porcelain"),
        "merge_head": (repo / ".git" / "MERGE_HEAD").exists(),
    }


def test_a_git_failure_that_is_not_a_missing_repository_is_refused(
    env, client, starts, monkeypatch, tmp_path,
):
    """A check that could not run is refused — not silently switched off.

    ``detected dubious ownership`` (a repository owned by somebody
    else), a git binary that is not there, a timeout: none of them say
    "there is no tree here", and none of them say the tree is aligned.
    Answering them by allowing the start would turn a broken check into
    a disabled gate.

    The fixture really is inside a repository: git's own complaint says
    "in repository at '<dir>'", so the directory must be one — and the
    gate decides from the filesystem (is there a repository here, this
    directory or any ancestor of it?), not from git's wording.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = tmp_path / "repo"
    repo.mkdir()
    # The directory is inside a repository — the marker is there.
    (repo / ".git").mkdir()
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    _fake_git(
        monkeypatch,
        returncode=128,
        stdout="",
        stderr=(
            "fatal: detected dubious ownership in repository at "
            f"'{repo}'"
        ),
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    assert "dubious ownership" in body["detail"]
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_directory_that_is_not_a_git_repository_starts_the_stage(
    env, client, starts, monkeypatch, tmp_path,
):
    """A directory that belongs to no repository has no tree here.

    There is no branch and no base in a directory that is not inside a
    repository, so there is nothing to be stale: the stage goes on.

    The gate decides that from the filesystem (this directory and every
    ancestor of it carry no repository markers) and from git's exit
    code — not from git's wording, which a localized git would not
    give in English.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = tmp_path / "not-a-repo"
    repo.mkdir()
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    _fake_git(
        monkeypatch,
        returncode=128,
        stdout="",
        stderr=(
            "fatal: not a git repository (or any of the parent "
            "directories): .git"
        ),
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    assert response.json()["started"] is True
    assert _read_phase(db_path) == "post_processing"
    assert starts == [PLAN_ID]


def test_the_base_check_uses_a_short_timeout(
    env, client, starts, monkeypatch, tmp_path,
):
    """A synchronous request thread may not wait two minutes for git.

    The base-drift module's own budget is 120 seconds, which is right
    for the background verification thread.  This route is a request
    handler: two git calls with that budget would hold the thread for
    up to four minutes on a hung directory.
    """
    import base_drift

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = _make_git_repo(tmp_path, "aligned")
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    real_run_git = base_drift.run_git
    seen = []

    def _recording(project_dir, args, timeout_sec=120):
        seen.append(timeout_sec)
        return real_run_git(project_dir, args, timeout_sec)

    monkeypatch.setattr(base_drift, "run_git", _recording)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    assert seen, "the base check must have called git"
    assert all(timeout <= 10 for timeout in seen), (
        f"every git call must carry the route's own short budget; "
        f"got {seen}"
    )


def test_a_successful_start_publishes_exactly_one_phase_event(
    env, client, starts, phase_events,
):
    """One phase change, one event.

    The compare-and-set that takes the claim announces it (the
    authority publishes the Transition's event after the commit).  A
    second, explicit announcement would fire the same event twice for
    one phase change, and every subscriber would see it twice.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)
    # The seed itself created the row (and may have announced that);
    # only what happens from here on is this route's business.
    phase_events.clear()

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    assert len(phase_events) == 1, (
        f"exactly one phase change must be announced; got {phase_events}"
    )
    assert phase_events[0]["phase"] == "post_processing"
    assert phase_events[0]["previous_phase"] == "completed"


def test_a_rolled_back_start_announces_the_claim_and_the_give_back(
    env, client, monkeypatch, phase_events,
):
    """A start that failed announces both moves, in order.

    The claim moved the phase to ``post_processing`` and the give-back
    moved it back: two phase changes, two events, in that order — and
    not a third one from a redundant explicit announcement.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)
    phase_events.clear()

    def _cannot_start(plan_id, on_failure=None):
        raise RuntimeError("the background thread could not be started")

    monkeypatch.setattr(verification_loop, "_start_postprocess", _cannot_start)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 500
    assert len(phase_events) == 2, (
        f"the claim and the give-back are two phase changes; got "
        f"{phase_events}"
    )
    assert phase_events[0]["phase"] == "post_processing"
    assert phase_events[1]["phase"] == "completed"
    assert phase_events[1]["previous_phase"] == "post_processing"


def test_a_plan_without_a_routing_row_is_a_404(env, client, starts):
    """A directory without a routing row is not a plan the workflow knows.

    The answer for that is 404 — the endpoint's own contract says "no
    such plan" — and not a 409 about a phase that does not exist
    either.
    """
    plans_dir, db_path = env
    plan_dir = plans_dir / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    _write_book(plan_dir)
    # No routing row, no verification row: the state machine does not
    # know this plan at all.

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 404
    body = response.json()
    assert body["error"] == "Plan not found"
    assert starts == []


def test_an_import_that_fails_gives_the_phase_back(env, client, monkeypatch):
    """An import that raises is a stage that did not start.

    The import sits inside the try that starts the stage, so a broken
    import takes the same road as a broken start: the claim is given
    back and the route answers 5xx.  A plan parked at
    ``post_processing`` with nothing running behind it could never be
    started again.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    # ``None`` in ``sys.modules`` makes the import fail with an
    # ImportError — the shape of a module that cannot be loaded.
    monkeypatch.setitem(sys.modules, "verification_loop", None)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 500
    body = response.json()
    assert body["error"] == "postprocess_start_failed"
    assert _read_phase(db_path) == "completed"


# ---------------------------------------------------------------------------
# The third review round (2026-12-12): a gate that still failed open (a
# repository whose metadata is broken, a bare repository), a report that is
# not text at all, a give-back that restored the phase the gate **read**
# instead of the phase the claim came **from**, and a project directory that
# could not be read being taken for a project directory that is not there.
# ---------------------------------------------------------------------------


def test_a_repository_with_broken_metadata_cannot_start_the_stage(
    env, client, starts, monkeypatch, tmp_path,
):
    """A ``.git`` that is there but broken is a broken tree, not no tree.

    git answers "not a git repository" for a directory whose repository
    metadata is damaged — a ``.git`` whose ``HEAD`` names nothing, a
    ``gitdir`` that points at a directory that is not there.  The
    directory **has** a repository, so the tree the finishing stage
    would deliver is a tree nobody can vouch for: the start is refused
    instead of waved through.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = tmp_path / "broken-repo"
    (repo / ".git").mkdir(parents=True)
    # The metadata is there, and it is broken: a HEAD with nothing
    # behind it, no objects, no refs.
    (repo / ".git" / "HEAD").write_text(
        "ref: refs/heads/main\n", encoding="utf-8"
    )
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    _fake_git(
        monkeypatch,
        returncode=128,
        stdout="",
        stderr=(
            "fatal: not a git repository (or any of the parent "
            "directories): .git"
        ),
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    assert ".git" in body["detail"]
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_git_symlink_that_points_nowhere_cannot_start_the_stage(
    env, client, starts, monkeypatch, tmp_path,
):
    """A ``.git`` that points at nothing is still a ``.git``.

    ``Path.exists()`` follows symlinks, so a link to nowhere answers
    ``False`` — and reading that as "there is no repository here" is
    the fail-open this gate must not have.  A repository that is
    broken is a question to be answered, not assumed.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = tmp_path / "symlink-repo"
    repo.mkdir()
    (repo / ".git").symlink_to(tmp_path / "a-gitdir-that-is-not-there")
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    _fake_git(
        monkeypatch,
        returncode=128,
        stdout="",
        stderr=(
            "fatal: not a git repository (or any of the parent "
            "directories): .git"
        ),
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_bare_repository_cannot_start_the_stage(
    env, client, starts, monkeypatch, tmp_path,
):
    """A bare repository has no work tree — so it has no branch either.

    ``git rev-parse --is-inside-work-tree`` answers ``false`` (with a
    zero exit code) when the directory is a bare repository, or when
    it is the ``.git`` directory itself.  There is no working tree to
    be behind — and no working tree to be **aligned**, either: nothing
    about the branch's relation to its base can be said about a
    directory that has no branch.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = tmp_path / "bare-repo"
    repo.mkdir()
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    _fake_git(monkeypatch, returncode=0, stdout="false", stderr="")

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_report_that_is_not_utf8_cannot_start_the_stage(
    env, client, starts,
):
    """A report that is not text is a destroyed answer, not "no report".

    ``read_report`` reads the report as UTF-8.  A file that is not
    UTF-8 raises ``UnicodeDecodeError`` — which is a ``ValueError``,
    not an ``OSError`` — so it used to escape the reader as an
    unclassified crash and the route answered 500.  It is the same
    fact as a report that is not JSON (which has always been a 409):
    the stage's answer is there and cannot be read.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)
    (plan_dir / "postprocess_report.json").write_bytes(
        b"\xff\xfe\x00\x80 not utf-8 at all"
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "postprocess_report_unreadable"
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_plan_written_after_the_gate_read_is_refused(
    env, client, starts, monkeypatch,
):
    """The claim is made against the snapshot the gates read.

    A writer that touches the plan between the gate's read and the
    claim — even a writer that only updates metadata and leaves the
    phase where it was — moves the row's version.  The claim is made
    against the version this request read, so it is refused: the
    phase this request read is then provably **not** the phase the
    claim would have started from, and a give-back would put the plan
    back where it never was.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    original_current = RoutingRepository.current
    state = {"written": False}

    def _written_under_us(self, plan_id):
        row = original_current(self, plan_id)
        if not state["written"]:
            state["written"] = True
            # Somebody else writes the plan while the gate is reading:
            # the phase stays where it is, the version moves.
            other = open_db(db_path)
            try:
                migrate(other)
                RoutingRepository(other).write_plan_state(
                    plan_id,
                    completed_phases=[],
                    review_rounds={},
                    flags={},
                    last_updated=None,
                )
            finally:
                other.close()
        return row

    monkeypatch.setattr(RoutingRepository, "current", _written_under_us)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "phase_mismatch"
    # The phase is the one that is there **now**, read again.
    assert body["current_phase"] == "completed"
    # Nothing was claimed and nothing was started.
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_the_give_back_restores_the_phase_the_gate_read(
    env, client, monkeypatch,
):
    """The give-back puts the plan back where the claim came from.

    The claim is made against the version the gate read, so the phase
    the claim came from **is** the phase the gate read.  When the
    stage cannot be started, that phase is the one the plan goes back
    to — here ``verification_passed``, the verification family's own
    terminal, not the workflow's ``completed``.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="verification_passed")
    _write_book(plan_dir)

    def _cannot_start(plan_id, on_failure=None):
        raise RuntimeError("the background thread could not be started")

    monkeypatch.setattr(verification_loop, "_start_postprocess", _cannot_start)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 500
    body = response.json()
    assert body["error"] == "postprocess_start_failed"
    assert body["current_phase"] == "verification_passed"
    assert _read_phase(db_path) == "verification_passed"


def test_a_project_directory_that_cannot_be_read_cannot_start_the_stage(
    env, client, starts, monkeypatch,
):
    """A state database that cannot be read is not "no project directory".

    This is the **real** swallow path: ``server._get_project_dir``
    catches the exception of ``execution_repo.summary`` and answers
    ``None``, which is the same answer it gives for "this plan has no
    project directory" — so the route must not ask that helper for the
    distinction.  It resolves the project directory itself, and an
    execution row that cannot be read is "the question could not be
    answered", not "there is no tree": the start is refused.
    """
    from state_machine.repositories.execution_repository import (
        ExecutionRepository,
    )

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _cannot_read(self, plan_id):
        raise RuntimeError("the execution row could not be read")

    monkeypatch.setattr(ExecutionRepository, "summary", _cannot_read)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_state_machine_that_cannot_be_opened_cannot_start_the_stage(
    env, client, starts, monkeypatch,
):
    """A state database that cannot be opened is not "no project directory".

    The plan's directory exists, so the plan is there — but nothing about
    it can be read: not its phase, not its verdict, and not the tree it
    would deliver.  The plan's tree is therefore unknown, not absent: the
    start is refused.

    (The route opens the state database **once** — the project directory
    is read through the same connection — so the thing that has to break
    is that one open.)
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _cannot_open(*args, **kwargs):
        raise RuntimeError("the state database could not be opened")

    monkeypatch.setattr(server, "_open_verification_state", _cannot_open)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_plan_with_an_empty_project_directory_starts_the_stage(
    env, client, starts,
):
    """A plan without a project directory has no tree — and goes on.

    The difference that matters is between *answering with nothing* and
    *not being able to answer*: a plan that has no project directory
    (the state database says so) has no branch and no base, so there
    is nothing to be stale.  The stage goes on, and a warning says the
    question was not answered.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)
    # The seeded plan has no plan_execution row at all: the state
    # database really answers "this plan has no project directory".

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    assert response.json()["started"] is True
    assert _read_phase(db_path) == "post_processing"
    assert starts == [PLAN_ID]


# ---------------------------------------------------------------------------
# The fourth review round (2026-12-12): a repository predicate that only
# looked at the directory itself, a refusal branch that could not be
# reached in production, and an audit row that could not say who forced
# the phase.
# ---------------------------------------------------------------------------


def test_a_subdirectory_of_a_broken_clone_cannot_start_the_stage(
    env, client, starts, monkeypatch, tmp_path,
):
    """A clone's metadata may live in an **ancestor** of the tree.

    The project directory is a subdirectory of a clone whose ``.git``
    is a *file* pointing at a gitdir that is not there — the broken
    shape of a linked worktree whose target was moved away.  git says
    "not a git repository" for the subdirectory, exactly as it does
    for a directory that never was one, but the directory **belongs to
    a repository**: the metadata is one level up.

    The truth source is the base-drift module's own predicate, which
    walks up the ancestors and asks whether any of them carries the
    markers of a repository.  A check that only looked at
    ``project_dir/.git`` would read this as "no repository here" and
    let the start through.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    clone = tmp_path / "clone"
    (clone / "sub").mkdir(parents=True)
    # A gitfile that points at a gitdir which is not there.
    (clone / ".git").write_text(
        "gitdir: /nowhere/at/all\n", encoding="utf-8"
    )
    server._execution_state[PLAN_ID] = {"project_dir": str(clone / "sub")}

    _fake_git(
        monkeypatch,
        returncode=128,
        stdout="",
        stderr=(
            "fatal: not a git repository (or any of the parent "
            "directories): .git"
        ),
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    assert _read_phase(db_path) == "completed"
    assert starts == []


def _audit_entries(plan_dir: Path) -> list:
    """The plan's durable audit trail, one dict per line."""
    path = plan_dir / "logs" / "audit_events.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_the_operator_start_is_written_to_the_plan_audit_trail(
    env, client, starts,
):
    """The audit trail says **an operator** forced the phase.

    The authority's own audit row records that a forced phase move
    happened and what it moved — its actor is the compare-and-set
    itself, so it cannot say that an operator forced a terminal plan
    into the finishing stage through this endpoint.  The plan's own
    durable audit trail is where that is recorded: the endpoint, the
    phase the plan came from, and the phase it went to.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    entries = _audit_entries(plan_dir)
    assert len(entries) == 1, (
        f"exactly one audit record must be written; got {entries}"
    )
    entry = entries[0]
    assert entry["event_type"] == "postprocess_started_by_operator"
    data = entry["data"]
    assert data["plan_id"] == PLAN_ID
    assert data["previous_phase"] == "completed"
    assert data["new_phase"] == "post_processing"
    assert "postprocess/start" in data["endpoint"]


def test_the_give_back_is_written_to_the_plan_audit_trail(
    env, client, monkeypatch,
):
    """A start that failed and gave the phase back is audited too.

    The audit trail that records only the successes is a trail that
    hides the interesting case: the stage was asked for, it did not
    start, and the phase went back.

    And the two records come in the order the things happened: the
    operator started the stage (that record is written **before** the
    stage is started), and the failure follows it.  A trail that
    recorded the failure first would say the opposite.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _cannot_start(plan_id, on_failure=None):
        raise RuntimeError("the background thread could not be started")

    monkeypatch.setattr(verification_loop, "_start_postprocess", _cannot_start)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 500
    entries = _audit_entries(plan_dir)
    types = [entry["event_type"] for entry in entries]
    assert types == [
        "postprocess_started_by_operator",
        "postprocess_start_failed_given_back",
    ], types
    entry = entries[1]
    data = entry["data"]
    assert data["plan_id"] == PLAN_ID
    assert data["previous_phase"] == "completed"
    assert data["rolled_back"] is True


def test_a_give_back_that_was_refused_is_audited_as_such(
    env, client, monkeypatch,
):
    """A give-back that was **refused** is not a give-back.

    The rollback is itself a compare-and-set: if the row is not where
    the give-back expects it, the rollback is refused and the plan
    stays at ``post_processing`` — the 500 says so ("the phase could
    not go back — check by hand").  An audit event that calls that a
    give-back contradicts the answer the operator is reading, so the
    event name follows what happened.
    """
    from state_machine.repositories.routing_repository import ConflictError

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _cannot_start(plan_id, on_failure=None):
        raise RuntimeError("the background thread could not be started")

    monkeypatch.setattr(verification_loop, "_start_postprocess", _cannot_start)

    original_mark = RoutingRepository.try_mark_phase
    calls = {"n": 0}

    def _claim_then_refuse(self, *args, **kwargs):
        # The first call is the claim; the second is the give-back, and
        # the give-back is refused.
        calls["n"] += 1
        if calls["n"] == 1:
            return original_mark(self, *args, **kwargs)
        raise ConflictError(plan_id=PLAN_ID, reason="the give-back was refused")

    monkeypatch.setattr(RoutingRepository, "try_mark_phase", _claim_then_refuse)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 500
    body = response.json()
    assert body["error"] == "postprocess_start_failed"
    # The answer says the phase did not go back …
    assert "相位没能退回" in body["detail"]
    # … and the structured field says the same thing: the phase that
    # is on the row now, read again — not the one this request read.
    assert body["current_phase"] == "post_processing", body
    assert "post_processing" in body["detail"], body["detail"]
    # … and the audit trail says the same.
    entries = _audit_entries(plan_dir)
    types = [entry["event_type"] for entry in entries]
    assert types == [
        "postprocess_started_by_operator",
        "postprocess_start_failed_not_given_back",
    ], types
    entry = entries[1]
    assert entry["data"]["rolled_back"] is False


# ---------------------------------------------------------------------------
# The fifth review round (2026-12-12, the last one): an archived plan that
# could be started, a gate that read git's English, a docstring that no
# longer described the code, and an audit event that called a refused
# give-back a give-back.
# ---------------------------------------------------------------------------


ARCHIVED_PLAN_ID = "20260801-archived-postprocess-start"


def test_an_archived_plan_cannot_start_the_stage(env, client, starts):
    """An archived plan is read-only — and this endpoint writes.

    A plan whose directory name sorts at or before the archive cutoff
    is closed: every write endpoint that targets it answers 410 and
    leaves the four ``plan_*`` tables untouched.  This endpoint moves
    the phase and starts a stage whose requirement book may carry a
    push or a pull request, so it belongs to that set.

    The plan here satisfies **every** other gate — it is at
    ``completed``, its verification passed, it declares a legal
    requirement book — so the 410 cannot be mistaken for one of the
    other refusals, and nothing may be written.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(
        plans_dir, db_path, phase="completed", plan_id=ARCHIVED_PLAN_ID,
    )
    _write_book(plan_dir)

    before_tables = _plan_tables(db_path)

    response = client.post(
        f"/api/verification/{ARCHIVED_PLAN_ID}/postprocess/start"
    )

    assert response.status_code == 410
    assert response.json() == {"error": "archived"}
    # Nothing moved, and nothing started.
    assert _read_phase(db_path, ARCHIVED_PLAN_ID) == "completed"
    assert starts == []
    # The four plan_* tables are byte-identical.
    assert _plan_tables(db_path) == before_tables


def _plan_tables(db_path: Path) -> dict:
    """Every row of the four ``plan_*`` tables, by ordinal values."""
    conn = open_db(db_path)
    try:
        snapshot = {}
        for table in (
            "plan_routing", "plan_execution", "plan_verification",
            "plan_artifacts",
        ):
            cursor = conn.execute(f"SELECT * FROM {table}")
            snapshot[table] = [tuple(row) for row in cursor.fetchall()]
    finally:
        conn.close()
    return snapshot


def test_a_localized_git_still_gets_the_no_repository_answer(
    env, client, starts, monkeypatch, tmp_path,
):
    """The gate must not read git's English to decide.

    A git that speaks another language says "not a git repository" in
    that language.  A gate that reads the English wording would then
    refuse the very case it is supposed to let through — a directory
    that belongs to no repository at all, where there is no branch and
    no base and therefore nothing to be stale.

    The decision is made from the exit code and from the filesystem
    (the base-drift module's own predicate), so the wording git
    happens to use does not change the answer.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = tmp_path / "not-a-repo"
    repo.mkdir()
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    _fake_git(
        monkeypatch,
        returncode=128,
        stdout="",
        stderr="fatal: 这不是一个 git 仓库（或其任何父目录）：.git",
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    assert response.json()["started"] is True
    assert _read_phase(db_path) == "post_processing"
    assert starts == [PLAN_ID]


# ---------------------------------------------------------------------------
# The claim-time conflict: neutral, and truthful about what is known
# ---------------------------------------------------------------------------


def test_a_phase_moved_by_a_third_party_is_answered_neutrally(
    env, client, starts, monkeypatch,
):
    """A conflict does not say "another request got there first".

    The claim's compare-and-set refuses the write for one reason only:
    the row is not what this request read.  **Who** wrote it is a
    different question — it may have been another request, the
    watchdog, or an operator forcing a phase.  The answer must not
    assert a concurrency story it cannot know; it says what it does
    know: the phase moved, and here is the phase it is at now.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    original_current = RoutingRepository.current
    state = {"moved": False}

    def _moved_under_us(self, plan_id):
        row = original_current(self, plan_id)
        if not state["moved"]:
            state["moved"] = True
            # The watchdog (or an operator) moves the plan while the
            # gate is reading.
            other = open_db(db_path)
            try:
                migrate(other)
                RoutingRepository(other).try_mark_phase(
                    plan_id, ("completed",), "failed"
                )
            finally:
                other.close()
        return row

    monkeypatch.setattr(RoutingRepository, "current", _moved_under_us)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "phase_mismatch"
    # The phase that is there **now** is the one that is reported.
    assert body["current_phase"] == "failed"
    detail = body["detail"]
    # The answer must not tell a story it cannot know: nobody said
    # this was a race between two requests.
    assert "另一个请求" not in detail
    assert "抢先" not in detail
    # What it does know is said out loud.
    assert "failed" in detail
    # The plan is where the third party put it, and nothing started.
    assert _read_phase(db_path) == "failed"
    assert starts == []


# ---------------------------------------------------------------------------
# One rule, one place: the route asks the base-drift module
# ---------------------------------------------------------------------------


def test_the_route_asks_the_base_drift_module_how_to_read_the_tree(
    env, client, starts, monkeypatch, tmp_path,
):
    """The route does not carry a second copy of the rule.

    The route used to spell the three-way judgement out itself and to
    reach into a private symbol of the base-drift module to do it.  Two
    copies of one rule are two rules, and the copy that is written
    down twice is the copy that drifts.

    The rule now lives in ``base_drift.classify_work_tree``, and this
    test proves the route really asks it: the answer the module gives
    is the answer the route acts on.  Here the tree is a work tree that
    carries its base — without the patch the stage starts — and the
    module is told the tree is one it cannot vouch for.
    """
    import base_drift

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = _make_git_repo(tmp_path, "aligned")
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    def _cannot_vouch(*args, **kwargs):
        return base_drift.WORK_TREE_UNKNOWN

    monkeypatch.setattr(base_drift, "classify_work_tree", _cannot_vouch)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_the_route_lets_a_tree_through_when_the_module_says_there_is_none(
    env, client, starts, monkeypatch, tmp_path,
):
    """The other direction: the module's answer is what lets it through.

    A directory that belongs to no repository has no branch and no
    base, so there is nothing to be stale.  The route asks the module
    whether that is the case, and the module's answer is the one that
    is acted on.

    The tree here is **behind** its base, so a route that asked git
    itself would refuse it (409 ``base_drift``) — the answer is 200
    only because the module says there is no tree at all.
    """
    import base_drift

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = _make_git_repo(tmp_path, "behind")
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    def _no_tree(*args, **kwargs):
        return base_drift.WORK_TREE_NO_REPOSITORY

    monkeypatch.setattr(base_drift, "classify_work_tree", _no_tree)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    assert response.json()["started"] is True
    assert _read_phase(db_path) == "post_processing"
    assert starts == [PLAN_ID]


def test_the_route_carries_no_second_copy_of_the_work_tree_rule():
    """One implementation of the rule, and it is not in the route.

    The route used to reach into ``base_drift._belongs_to_repository``
    — a private symbol — and to spell the three-way judgement out in
    its own words.  The private reach is gone, and so is the second
    copy: the route names the public function and nothing else.
    """
    source = Path(routes_verification.__file__).read_text(encoding="utf-8")

    assert "_belongs_to_repository" not in source
    assert "classify_work_tree" in source


# ---------------------------------------------------------------------------
# The published description says what the code does
# ---------------------------------------------------------------------------


def _flat(text: str) -> str:
    """The text with its line breaks collapsed — for phrase matching."""
    return " ".join(text.split())


def test_the_rule_is_written_down_once_and_the_endpoint_points_at_it():
    """The rule is stated once — and the endpoint points at that place.

    FastAPI puts the endpoint's docstring into the OpenAPI
    ``description``: it is part of the contract this service makes to
    its callers, and it is re-published on every release.  The helper's
    docstring is where the rule is written down for the next reader.

    The rule used to be written out **twice** — once in each — and a
    rule that is stated twice is a rule that is stated once, with the
    second copy wrong.  So one of them is the source and the other
    points at it.

    The rule itself must be true: it is the one that lets a directory
    that belongs to **no repository at all** through **even when git is
    missing or timed out**, and refuses every other failure.  The rule
    used to be stated the other way round: a missing git and a timeout
    were listed among the failures that are always refused, which is
    only true for a directory that belongs to a repository.
    """
    helper = routes_verification._postprocess_base_alignment_refusal.__doc__
    endpoint = routes_verification.start_postprocess_route.__doc__

    assert helper and endpoint
    flat_helper = _flat(helper)
    assert "even when git is missing or timed out" in flat_helper
    assert "no repository at all" in flat_helper
    # The stale claim is gone from the source.
    assert "git is not there, the call timed out" not in flat_helper
    assert "a git that is not there, a timeout" not in flat_helper

    # The endpoint points at that one place instead of repeating it.
    flat_endpoint = _flat(endpoint)
    assert "_postprocess_base_alignment_refusal" in flat_endpoint
    assert "even when git is missing or timed out" not in flat_endpoint
    assert "no repository at all" not in flat_endpoint


def test_the_changelogs_say_what_the_route_does():
    """The changelog is a promise about the endpoint's answers.

    The entry said "a write that did not land is a 500".  That is not
    what the route does: the **loser** of the race is refused with a
    409 ``phase_mismatch`` (the phase it reports is the one that is on
    the row now), and only a claim that could not be written at all —
    the write threw, or the give-back failed too — is a 500.  Both
    changelogs carry the claim, so both are pinned here.
    """
    english = _flat((REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))
    chinese = _flat((REPO_ROOT / "CHANGELOG.zh.md").read_text(encoding="utf-8"))

    assert "a write that did not land is a 500" not in english
    assert (
        "the loser of that race is refused with a 409 `phase_mismatch`"
        in english
    )
    assert "写没落库就是 500" not in chinese
    assert "并发落败的一方被 409 `phase_mismatch` 拒绝" in chinese


# ---------------------------------------------------------------------------
# The seventh review round (2026-12-12): a stage that dies in its own
# thread, a conflict that is not about the row, and a filesystem walk
# without a budget.
# ---------------------------------------------------------------------------


def _wait_for_phase(db_path: Path, phase: str, timeout: float = 15.0) -> str:
    """Wait for the plan's phase to become ``phase``; return what it is.

    The give-back happens on the stage's own thread, so a test has to
    wait for it: the request has already answered by then.
    """
    deadline = time.monotonic() + timeout
    current = _read_phase(db_path)
    while current != phase and time.monotonic() < deadline:
        time.sleep(0.05)
        current = _read_phase(db_path)
    return current


def _wait_for_audit(
    plan_dir: Path, event_type: str, timeout: float = 15.0,
) -> list:
    """Wait for an audit event of that name to land; return the entries."""
    deadline = time.monotonic() + timeout
    entries = _audit_entries(plan_dir)
    while (
        event_type not in [entry["event_type"] for entry in entries]
        and time.monotonic() < deadline
    ):
        time.sleep(0.05)
        entries = _audit_entries(plan_dir)
    return entries


def test_a_stage_that_dies_in_its_own_thread_gives_the_phase_back(
    env, client, monkeypatch,
):
    """A failure inside the stage's thread must not strand the plan.

    The finishing subsystem is touched **inside** the stage's own
    thread, so a broken subsystem — a lazy import that fails, a
    requirement book that cannot be loaded, an orchestrator that cannot
    be built — fails long after the request answered 200.  The
    request's own ``try``/``except`` around the call cannot see it: the
    exception never comes back out of the thread.

    The claim must still be given back.  A plan parked at
    ``post_processing`` with nothing running behind it has no way back
    at all: every retry is a 409 that says "it is already running",
    and ``/postprocess/resume`` refuses it too.
    """
    import postprocess.spec

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _cannot_freeze(*args, **kwargs):
        raise RuntimeError("the requirement book cannot be frozen")

    # The gate reads the book with ``load_spec``; the stage freezes it.
    # The break is therefore on the stage's own step.
    monkeypatch.setattr(postprocess.spec, "freeze", _cannot_freeze)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    # The request cannot know: the stage had not failed yet.
    assert response.status_code == 200
    assert response.json()["started"] is True
    # The claim was given back — the plan is where it came from.
    assert _wait_for_phase(db_path, "completed") == "completed"
    # And the plan's own audit trail says what happened.
    entries = _wait_for_audit(plan_dir, "postprocess_start_failed_given_back")
    types = [entry["event_type"] for entry in entries]
    assert "postprocess_start_failed_given_back" in types, types
    data = [
        entry["data"] for entry in entries
        if entry["event_type"] == "postprocess_start_failed_given_back"
    ][0]
    assert data["previous_phase"] == "completed"
    assert data["rolled_back"] is True
    # The plan can be started again: the claim is not stuck.
    again = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")
    assert again.status_code == 200, again.text


def test_the_gate_does_not_strand_a_plan_whose_stage_died_early(
    env, monkeypatch,
):
    """The gate's own seam: the phase goes back, it does not strand.

    The gate leaves the plan at ``post_processing`` when it hands the
    plan to the finishing stage — that is the phase the real gate path
    has when the stage's thread starts.  (The case this one replaces
    seeded ``completed``, which is not the phase that path has, so it
    could not see the stranding at all.)

    When the stage's thread dies before it takes the plan over, the
    plan must not stay at ``post_processing``: every retry is a 409
    that says "it is already running", and ``/postprocess/resume``
    refuses that phase too — a plan there has no way back.

    The phase goes back to the terminal state the round earned: the
    verification PASSED, and the finishing stage is optional.
    """
    import postprocess.spec

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="post_processing")
    _write_book(plan_dir)

    def _cannot_freeze(*args, **kwargs):
        raise RuntimeError("the requirement book cannot be frozen")

    monkeypatch.setattr(postprocess.spec, "freeze", _cannot_freeze)

    # The gate's own call — the one the verification gate makes.
    verification_loop._start_postprocess(
        PLAN_ID,
        on_failure=verification_loop._postprocess_gate_give_back(PLAN_ID),
    )

    # The stage's thread died before it took the plan over, and the
    # phase went back instead of stranding.
    assert _wait_for_phase(db_path, "completed") == "completed"
    # The give-back really wrote: the row's version moved.  (A plan
    # that was never in ``post_processing`` cannot be given back — the
    # compare-and-set refuses it — so this is what tells the two
    # situations apart.)
    assert _read_row(db_path)["version"] > 0, (
        "the phase was never given back — it was not in post_processing"
    )
    # And the phase history does not claim the finishing stage ran.
    ledger = json.loads(_read_row(db_path)["completed_phases"] or "[]")
    assert "post_processing" not in ledger, ledger


def test_a_claim_that_could_not_be_written_is_not_a_phase_mismatch(
    env, client, starts, monkeypatch,
):
    """A conflict about the **write** is not a conflict about the phase.

    ``ConflictError`` carries the authority's own reason code when the
    write itself failed — the lock was not taken in time, the authority
    refused the move.  Answering 409 ``phase_mismatch`` for that tells
    the operator that the phase was changed when it was not: nothing
    was written, and the plan is exactly where it was.

    The answer for that case is a 500 ``postprocess_claim_failed``,
    and its detail says what went wrong instead of inventing a story
    about the phase.
    """
    from state_authority import ReasonCode
    from state_machine.repositories.routing_repository import ConflictError

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _lock_timeout(self, *args, **kwargs):
        raise ConflictError(
            plan_id=PLAN_ID,
            reason=(
                "the routing row could not be written: PLAN_LOCK_TIMEOUT"
            ),
            current_phase="completed",
            code=ReasonCode.PLAN_LOCK_TIMEOUT,
        )

    monkeypatch.setattr(RoutingRepository, "try_mark_phase", _lock_timeout)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 500
    body = response.json()
    assert body["error"] == "postprocess_claim_failed"
    detail = body["detail"]
    # The answer says what went wrong …
    assert "PLAN_LOCK_TIMEOUT" in detail
    # … and does not claim that the phase was changed.
    assert "相位在闸门读过之后被改动了" not in detail
    # The phase did not move, and nothing started.
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_a_conflict_about_the_row_is_still_a_409(
    env, client, starts, monkeypatch,
):
    """The row-conflict answer does not change.

    A conflict that says "the row is not what you read" is the
    concurrent-writer case: 409 ``phase_mismatch``, with the phase that
    is there now.  The write-failure case above does not take that
    answer away.
    """
    from state_authority import ReasonCode
    from state_machine.repositories.routing_repository import ConflictError

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _version_conflict(self, *args, **kwargs):
        raise ConflictError(
            plan_id=PLAN_ID,
            reason=(
                "version mismatch: row was bumped between read and update"
            ),
            current_phase="failed",
            code=ReasonCode.VERSION_CONFLICT,
        )

    monkeypatch.setattr(RoutingRepository, "try_mark_phase", _version_conflict)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "phase_mismatch"
    # The phase that is there **now** is the one that is reported.
    assert body["current_phase"] == "failed"
    assert starts == []


def test_a_conflict_without_a_code_is_still_a_409(
    env, client, starts, monkeypatch,
):
    """A conflict without a code is about the row's **state**.

    The predicate mismatch — the phase is not the one the caller
    expected — carries no code, and it means the same thing the
    version conflict means: somebody wrote the row.  So it is a 409
    ``phase_mismatch``, and it stays one.
    """
    from state_machine.repositories.routing_repository import ConflictError

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _predicate_mismatch(self, *args, **kwargs):
        raise ConflictError(
            plan_id=PLAN_ID,
            reason=(
                "predicate mismatch: current phase 'failed' is not in "
                "expected_phases=('completed', 'verification_passed')"
            ),
            current_phase="failed",
        )

    monkeypatch.setattr(
        RoutingRepository, "try_mark_phase", _predicate_mismatch,
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "phase_mismatch"
    assert body["current_phase"] == "failed"
    assert starts == []


def test_a_classification_that_does_not_finish_in_time_is_refused(
    env, client, starts, monkeypatch, tmp_path,
):
    """The filesystem walk has a budget too.

    The classification is a **filesystem** question: the base-drift
    module walks up from the directory and asks whether it, or any
    ancestor of it, carries the markers of a repository.  A hung mount
    answers ``stat`` never, and the route's git budget does not cover
    that walk — so the request thread would wait for the mount for as
    long as it hangs.

    The answer is "cannot tell", and a question that could not be
    answered is refused: 409 ``base_alignment_unknown``.
    """
    import base_drift

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = tmp_path / "hung-mount"
    repo.mkdir()
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    # git could not answer, so the module would walk the filesystem —
    # and the filesystem does not answer.
    _fake_git(
        monkeypatch,
        returncode=128,
        stdout="",
        stderr="fatal: not a git repository",
    )

    def _hung(*args, **kwargs):
        time.sleep(10)
        return base_drift.WORK_TREE_ALIGNED

    monkeypatch.setattr(base_drift, "classify_work_tree", _hung)
    # A one-second budget, so the test does not wait ten.
    monkeypatch.setattr(
        routes_verification, "_POSTPROCESS_BASE_CHECK_TIMEOUT_SEC", 1,
    )

    started_at = time.monotonic()
    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")
    elapsed = time.monotonic() - started_at

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    # The request did not wait for the hung walk.
    assert elapsed < 5, (
        f"the request waited {elapsed:.1f}s for a filesystem walk that "
        f"never finishes"
    )
    # The phase did not move, and nothing started.
    assert _read_phase(db_path) == "completed"
    assert starts == []


# ---------------------------------------------------------------------------
# The eighth review round (2026-12-13): a history that says the finishing
# stage ran when it did not, a progress file nobody looked at, a checkout
# that is gone, a state database opened twice, and a pile of threads walking
# a mount that does not answer.
# ---------------------------------------------------------------------------


def test_the_claim_and_the_give_back_leave_the_phase_history_alone(
    env, client, monkeypatch,
):
    """A plan whose finishing stage never ran must not look like one that did.

    The card reads the phase ledger — "every phase the plan has LEFT" —
    to tell 「✅ 收尾成功」 (the finishing stage closed this plan) from
    「✅ 已完成」 (the plan went straight from verification to done).  A
    ledger that carries ``post_processing`` because the plan was parked
    in the finishing stage for a moment and then put back is a lie the
    operator reads on the card.

    So neither write of this route touches the history: the claim and
    the give-back leave it exactly as they found it.
    """
    from notifications.cards import _resolve_header
    from plan_status import PlanStatus

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    before = _read_row(db_path)
    before_ledger = json.loads(before["completed_phases"] or "[]")

    def _cannot_start(plan_id, on_failure=None):
        raise RuntimeError("the background thread could not be started")

    monkeypatch.setattr(verification_loop, "_start_postprocess", _cannot_start)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 500
    after = _read_row(db_path)
    ledger = json.loads(after["completed_phases"] or "[]")
    assert ledger == before_ledger, (
        f"the claim and the give-back changed the phase history: "
        f"{before_ledger} -> {ledger}"
    )
    assert "post_processing" not in ledger
    # And the card says "done", not "the finishing stage closed it".
    header = _resolve_header(
        PlanStatus(
            plan_id=PLAN_ID,
            phase=after["current_phase"],
            verification_status="passed",
            post_processing_seen="post_processing" in ledger,
        ),
        {"total": 1, "completed": 1, "failed": 0, "skipped": 0},
    )
    assert "收尾成功" not in header["title"], header


def test_a_plan_with_a_progress_file_and_no_report_cannot_start_the_stage(
    env, client, starts,
):
    """A progress file without a report means the stage ran — and only half.

    The progress file records what an earlier run settled, and the
    report is the stage's terminal answer.  A plan with the first and
    without the second has been through the finishing stage and stopped
    half way: the outward actions it records as done may have been
    done.

    And a **start** recomputes the first round from scratch, which
    ignores a progress file whose fingerprint no longer matches the
    book — so every item runs again, the outward ones included.  The
    answer is a refusal that says which door to use instead.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    # An earlier run settled the first item and then died: its progress
    # file is on disk, its report never was.
    (plan_dir / "postprocess_progress.json").write_text(
        json.dumps(
            make_progress(
                items={"verify-head-in-main": {"status": "passed"}},
                spec_sha256="0" * 64,
            ),
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    # And the book was edited since — so that progress file's
    # fingerprint matches nothing any more.
    (plan_dir / "postprocess.json").write_text(
        json.dumps(
            make_spec(
                [
                    make_item(id="verify-head-in-main"),
                    make_item(id="verify-tail-in-main"),
                ]
            ),
            indent=2,
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "postprocess_unfinished"
    assert "postprocess_progress.json" in body["detail"], body["detail"]
    # The first item's outward action is not repeated: nothing started.
    assert starts == []
    assert _read_phase(db_path) == "completed"


def test_a_checkout_that_is_gone_cannot_start_the_stage(
    env, client, starts, tmp_path,
):
    """A deleted checkout is not "a directory that belongs to no repository".

    The classification asks the filesystem whether this directory — or
    an ancestor of it — carries the markers of a repository, and a
    directory that is not there answers that question with the markers
    of the **parent**.  So a deleted checkout would be classified as
    "no repository" and let through — while the tree the finishing
    stage would deliver is gone.

    The gate's own words say the opposite: "the project directory is
    gone" is a "cannot tell", and a "cannot tell" is refused.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = tmp_path / "checkout"
    repo.mkdir()
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}
    # The checkout is deleted — the plan's tree is gone.
    repo.rmdir()

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "base_alignment_unknown"
    assert "不存在" in body["detail"], body["detail"]
    assert _read_phase(db_path) == "completed"
    assert starts == []


def test_one_start_opens_the_state_database_once(
    env, client, starts, monkeypatch,
):
    """One request, one connection.

    The route reads the plan's phase, its verdict and its project
    directory — and the project directory used to be read through a
    **second** connection to the same database (with a second
    ``migrate`` on top of it).  Two connections per request buy
    nothing: it is the same database and the same row.
    """
    import state_machine.db.connection as connection_module

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    opened = []
    original_open = connection_module.open

    def _counting_open(*args, **kwargs):
        opened.append(args[0] if args else None)
        return original_open(*args, **kwargs)

    monkeypatch.setattr(connection_module, "open", _counting_open)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    assert len(opened) == 1, (
        f"one start opened the state database {len(opened)} times: {opened}"
    )
    assert starts == [PLAN_ID]


def test_hung_classifications_do_not_accumulate_threads(
    env, client, starts, monkeypatch, tmp_path,
):
    """A retry must not leave another thread behind.

    A classification that hangs — a mount that never answers ``stat`` —
    leaves its worker thread behind: the request thread gives up on it
    after the budget, but the worker is still walking the mount.  One
    hung request is a fact; a hundred of them are a process that runs
    out of threads, and every one of them was a retry of the same
    request.

    So the number of classifications in flight is **bounded**, and a
    request that finds the bound reached is refused instead of adding
    one more thread to the pile.
    """
    import base_drift

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = tmp_path / "hung-mount"
    repo.mkdir()
    server._execution_state[PLAN_ID] = {"project_dir": str(repo)}

    _fake_git(
        monkeypatch,
        returncode=128,
        stdout="",
        stderr="fatal: not a git repository",
    )

    release = threading.Event()

    def _hung(*args, **kwargs):
        release.wait(30)
        return base_drift.WORK_TREE_ALIGNED

    monkeypatch.setattr(base_drift, "classify_work_tree", _hung)
    # A one-second budget, so the test does not wait ten.
    monkeypatch.setattr(
        routes_verification, "_POSTPROCESS_BASE_CHECK_TIMEOUT_SEC", 1,
    )

    try:
        for _ in range(routes_verification._POSTPROCESS_CLASSIFY_MAX_INFLIGHT + 4):
            response = client.post(
                f"/api/verification/{PLAN_ID}/postprocess/start"
            )
            assert response.status_code == 409, response.text
            assert response.json()["error"] == "base_alignment_unknown"

        workers = [
            thread for thread in threading.enumerate()
            if thread.name == "pdt-postprocess-classify"
        ]
        assert len(workers) <= (
            routes_verification._POSTPROCESS_CLASSIFY_MAX_INFLIGHT
        ), (
            f"{len(workers)} classification threads are walking a mount that "
            f"does not answer"
        )
        # Nothing started, and the phase did not move.
        assert _read_phase(db_path) == "completed"
        assert starts == []
    finally:
        release.set()
        # Let the abandoned workers finish, so they give their slots back.
        for thread in [
            thread for thread in threading.enumerate()
            if thread.name == "pdt-postprocess-classify"
        ]:
            thread.join(timeout=5)


def test_a_conflict_about_the_write_is_not_reported_as_a_conflict_about_the_row():
    """The envelope carries the authority's own code — not the message's shape.

    A conflict about the **write** — the lock was not taken in time —
    means this write did not land and the row is untouched.  Reporting
    it as "somebody else wrote the row" (409 ``VERSION_CONFLICT``)
    sends the operator looking for a writer that was never there.

    The code the conflict **carries** is the authority's own reason
    code, and the status follows the same split the finishing stage's
    own route uses: a conflict about the row is a 409, a conflict about
    the write is a 500.
    """
    from state_authority import ReasonCode
    from state_machine.repositories.routing_repository import ConflictError

    lock_timeout = ConflictError(
        plan_id="p1",
        reason="the routing row could not be written: PLAN_LOCK_TIMEOUT",
        current_phase="completed",
        code=ReasonCode.PLAN_LOCK_TIMEOUT,
    )
    body = routes_verification._conflict_envelope(lock_timeout)
    assert body["error"]["code"] == "PLAN_LOCK_TIMEOUT", body
    assert routes_verification._conflict_status_code(lock_timeout) == 500

    version_conflict = ConflictError(
        plan_id="p1",
        reason="the row was bumped between read and update",
        current_phase="completed",
        code=ReasonCode.VERSION_CONFLICT,
    )
    body = routes_verification._conflict_envelope(version_conflict)
    assert body["error"]["code"] == "VERSION_CONFLICT", body
    assert routes_verification._conflict_status_code(version_conflict) == 409


def test_a_stage_that_crashed_after_it_took_the_plan_over_is_not_given_back(
    env, client, monkeypatch,
):
    """A stage that had taken the plan over is not "the stage never started".

    It may have done outward work already — a push, a pull request —
    and the phase the settle wrote is the truth about it.  So the
    claim is **not** given back: the trail says the stage crashed, and
    it says nothing about a give-back that would undo the stage's own
    verdict.

    And the plan is not stranded either: a stage that crashed with
    nothing to say parks the plan, so a human decides what to do with
    it (and the resume route reconciles the progress file against the
    report and repeats only what is unfinished).
    """
    import postprocess.orchestrator as orchestrator_module

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    class _CrashingOrchestrator:
        """The stage, taken over and then dead."""

        def __init__(self, plan_id, **kwargs):
            self._plan_id = plan_id

        def start(self):
            raise RuntimeError("the finishing stage crashed mid-round")

        def resume(self):
            raise RuntimeError("the finishing stage crashed mid-round")

    monkeypatch.setattr(
        orchestrator_module, "PostProcessOrchestrator", _CrashingOrchestrator,
    )

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    # The request cannot know: the stage had not failed yet.
    assert response.status_code == 200
    # The crash is on the record — and it is the stage's own failure.
    entries = _wait_for_audit(plan_dir, "postprocess_stage_crashed")
    crash = [
        entry for entry in entries
        if entry["event_type"] == "postprocess_stage_crashed"
    ]
    assert crash, entries
    data = crash[0]["data"]
    assert "crashed mid-round" in data["error"], data
    assert data["took_the_plan_over"] is True, data
    # No give-back was attempted: the stage had the plan, so a
    # give-back would have been a false record (the claim was NOT
    # returned — the stage's own verdict stands).
    types = [entry["event_type"] for entry in entries]
    assert "postprocess_start_failed_given_back" not in types, types
    assert "postprocess_start_failed_not_given_back" not in types, types
    # And the plan is parked, not stranded at post_processing.
    assert _wait_for_phase(db_path, "postprocess_failed") == (
        "postprocess_failed"
    )


def test_the_settles_own_failure_does_not_replace_the_stages_own(
    env, monkeypatch,
):
    """The crash is the fact; the settle's failure travels beside it.

    The settle runs **after** the stage crashed.  If the settle fails in
    turn — a database that cannot be written — that failure must not
    replace the crash: the crash is what the caller has to hear about,
    and the settle's failure is a second fact.

    So the trail carries the stage's own failure as the error, and the
    settle's failure beside it.
    """
    import postprocess.orchestrator as orchestrator_module

    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="post_processing")
    _write_book(plan_dir)

    class _CrashingOrchestrator:
        """The stage, taken over and then dead."""

        def __init__(self, plan_id, **kwargs):
            self._plan_id = plan_id

        def start(self):
            raise RuntimeError("the stage's own failure")

        def resume(self):
            raise RuntimeError("the stage's own failure")

    monkeypatch.setattr(
        orchestrator_module, "PostProcessOrchestrator", _CrashingOrchestrator,
    )

    def _settle_cannot_write(*args, **kwargs):
        raise OSError("the settle's own failure")

    monkeypatch.setattr(
        verification_loop, "_settle_postprocess_phase", _settle_cannot_write,
    )

    verification_loop._start_postprocess(PLAN_ID)

    entries = _wait_for_audit(plan_dir, "postprocess_stage_crashed")
    crash = [
        entry for entry in entries
        if entry["event_type"] == "postprocess_stage_crashed"
    ]
    assert crash, entries
    data = crash[0]["data"]
    # The stage's own failure is the error …
    assert data["error"] == "the stage's own failure", data
    # … and the settle's failure travels beside it.
    assert "the settle's own failure" in data.get("settle_error", ""), data
