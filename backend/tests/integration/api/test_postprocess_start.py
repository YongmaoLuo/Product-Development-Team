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
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import server
import verification_loop
from server import app
from state_machine.db.connection import open as open_db
from state_machine.db.schema import migrate
from state_machine.repositories.routing_repository import RoutingRepository
from state_machine.repositories.verification_repository import (
    VerificationRepository,
)
from tests.fixtures.postprocess.builders import make_item, make_spec


PLAN_ID = "20261210-UI-visibility-contra-2"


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

    def _fake(plan_id):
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
) -> Path:
    """A plan whose routing row sits at ``phase``.

    ``verification_status=None`` means "no ``plan_verification`` row at
    all" — the legacy shape, where the plan reached ``completed``
    before the verification row existed.
    """
    plan_dir = plans_dir / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)

    conn = open_db(db_path)
    try:
        migrate(conn)
        RoutingRepository(conn).insert(PLAN_ID, phase)
        if verification_status is not None:
            VerificationRepository(conn).insert(PLAN_ID, verification_status)
    finally:
        conn.close()
    return plan_dir


def _write_book(plan_dir: Path) -> None:
    """A legal requirement book — one item, the seven declared keys."""
    book = make_spec([make_item(id="verify-head-in-main")])
    (plan_dir / "postprocess.json").write_text(
        json.dumps(book, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _read_phase(db_path: Path) -> str:
    conn = open_db(db_path)
    try:
        row = RoutingRepository(conn).current(PLAN_ID)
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
    """A malformed book is not a book."""
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    # Not JSON at all.
    (plan_dir / "postprocess.json").write_text("{not json", encoding="utf-8")

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 409
    body = response.json()
    assert body["error"] == "no_postprocess_spec"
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
    went through it moves the version and leaves the phase it left in
    the ledger.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    before = _read_row(db_path)
    assert before["current_phase"] == "completed"

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 200
    after = _read_row(db_path)
    assert after["current_phase"] == "post_processing"
    # The authority counts writes: the claim moved the version.
    assert after["version"] == before["version"] + 1
    # ...and the ledger says which phase the plan left.
    ledger = json.loads(after["completed_phases"] or "[]")
    assert "completed" in ledger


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

    def _cannot_start(plan_id):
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
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    repo = tmp_path / "repo"
    repo.mkdir()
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
    """Only git's own "not a git repository" answer means "no tree here".

    There is no branch and no base in a directory that is not a
    repository, so there is nothing to be stale: the stage goes on.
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

    def _cannot_start(plan_id):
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

    def _cannot_start(plan_id):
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

    The routing row was read from that very database a moment ago, so
    it *is* there — it just cannot be opened now (the file is
    unreadable, the schema did not migrate).  The plan's tree is
    therefore unknown, not absent: the start is refused.
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    monkeypatch.setattr(server, "_open_state_machine", lambda *a, **k: None)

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
    """
    plans_dir, db_path = env
    plan_dir = _seed_plan(plans_dir, db_path, phase="completed")
    _write_book(plan_dir)

    def _cannot_start(plan_id):
        raise RuntimeError("the background thread could not be started")

    monkeypatch.setattr(verification_loop, "_start_postprocess", _cannot_start)

    response = client.post(f"/api/verification/{PLAN_ID}/postprocess/start")

    assert response.status_code == 500
    entries = _audit_entries(plan_dir)
    assert len(entries) == 1, (
        f"the give-back must be audited; got {entries}"
    )
    entry = entries[0]
    assert entry["event_type"] == "postprocess_start_failed_and_rolled_back"
    data = entry["data"]
    assert data["plan_id"] == PLAN_ID
    assert data["previous_phase"] == "completed"
    assert data["rolled_back"] is True
