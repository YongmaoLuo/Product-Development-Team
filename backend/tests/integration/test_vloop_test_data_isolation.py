"""2026-12-20 (vloop fixes) — test data: generation, isolation, cleanup
and the read-only invariant fixture.

Why this file exists
---------------------
The seven defects of this round each needed test data, and getting that
data wrong is a defect of its own:

* a suite that writes into the operator's ``state.db`` leaves rows
  that show up in the plan list as if they were real plans — that
  happened on 2026-09-13 (200 junk ``plan_tasks`` rows), and the
  damage is invisible until somebody reads the operator's plan list;
* a suite that shares one database between cases produces
  order-dependent results: green on one machine, red on another;
* a suite that checks a 540K-character incident payload in is slow,
  stale and unreadable.

The test design (decision point 12) asks for three things, and this
file pins all three:

1. **Generation.**  The data is produced inside the case, by the
   production classes: state rows go in through ``VerificationRepository``
   / ``ExecutionRepository``, the plan directory is built with
   ``make_vp`` / ``make_verification_plan``, the round's 82 results are
   synthesised from a fixed seed (the incident's characters are *not*
   checked in), the handover sidecar is written in the shape the worker
   reads, and the clock is **injected** (``now=``) instead of slept on.

2. **Isolation and cleanup.**  Every case gets its own database under
   ``tmp_path``, built by the production connection factory and the
   production migration; the module-level retry ledger
   (``quota_resume._LAST_ATTEMPT``) is emptied on the way in and on the
   way out; and the operator's own ``state.db`` is fingerprinted
   (size / mtime / sha256) before and after the work and must not have
   moved.

3. **The read-only invariant fixture.**  The plan files that predate
   the ``covers`` contract are *not* rewritten to look tidy.  A plan
   that carries no ``covers_paths`` is read, judged fail-closed, and
   left byte-identical: the same sha256 and the same mtime, before and
   after.

The invariant fixture carries its own negative control: the same
content, written through the production writer, *does* change — so the
pin is load-bearing and not a comparison of two identical constants.

Covers: test decision point 12 (test data strategy — generation,
isolation, cleanup and the invariant fixture) and decision point 1
(layered fixtures, pure functions first).
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` has to be imported FIRST: it pulls in the routers at its
# own module scope, and reaching ``routes.verification`` directly trips
# a circular import.
import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import quota_resume  # noqa: E402
import verification_worker  # noqa: E402
from config_paths import resolve_plans_dir, resolve_state_db_path  # noqa: E402
from plan_artifacts import MACHINE_PLAN_FILENAME  # noqa: E402
from state_machine.db import connection as state_connection  # noqa: E402
from state_machine.db import schema as state_schema  # noqa: E402
from state_machine.repositories.execution_repository import (  # noqa: E402
    ExecutionRepository,
)
from state_machine.repositories.verification_repository import (  # noqa: E402
    VerificationRepository,
)
from tests.conftest_verification import (  # noqa: E402
    make_vp,
    make_verification_plan,
)
from verification_api_runner import _load_vp_from_plan  # noqa: E402
from verification_plan_delta import plan_file_digest  # noqa: E402
from verification_round_scope import (  # noqa: E402
    COVERS_MISSING_REASON,
    SCOPE_FILE_NAME,
    SCOPE_VERSION,
    covers_missing_reason,
    load_round_scope,
    may_reuse,
    record_round_scope,
)

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# The numbers
# ---------------------------------------------------------------------------

#: The plan this file drives.  Every case has a plan directory of its
#: own, so one id can be reused without two cases sharing a directory.
PLAN_ID = "vloop-test-data-isolation"

#: The round the seeded plan is on, and the round before it.  The
#: previous round is 1 — 1 is a positive number, not a false-y one.
CURRENT_ROUND = 2
PREV_ROUND = 1

#: The round budget the seeded row carries.
MAX_ROUNDS = 5

#: How many results the incident's round carried.  The payload itself
#: (540K characters) is not checked in — only its SIZE is pinned, and
#: the results themselves are synthesised (see :func:`_procedural_results`).
RESULT_COUNT = 82

#: How many of those results failed.  In the incident the failures sat
#: at the tail, and the tail is where a reader looks first.
FAILED_TAIL = 4

#: The seed the results are synthesised from.  A fixed seed is what
#: makes the list the same on every run and on every machine.
RESULT_SEED = 20261220

#: The moment the sweep is given as "now".  A constant, because the
#: point of injecting a clock is that the answer must not depend on
#: the wall clock.
NOW = 1_700_000_000.0

#: The provider the routing table is pinned to.  The sweep asks "is the
#: window open again?" of the providers the ROUTING TABLE names, so the
#: table has to be pinned — otherwise the answer would depend on
#: whether the machine running the case happens to have one.
ROUTED_PROVIDER = "p1"

#: The head the seeded round scope records.
HEAD_SHA = "a" * 40
PREV_HEAD_SHA = "b" * 40

#: The change set the seeded round scope records.
CHANGED = ("backend/verification/worker.py",)

#: The name of the handover sidecar.  The worker is told where it is
#: through an environment variable; the name on disk is ours.
SIDECAR_NAME = "resume_verdicts.json"

#: A fixed old moment, stamped onto a file before it is fingerprinted.
#: It is what makes "the timestamp moved" a deterministic claim instead
#: of one that depends on how coarse the filesystem's timestamps are.
_OLD_MTIME = 1_000_000_000


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _fingerprint(path: Any) -> Dict[str, Any]:
    """The three facts about a file that a write would change.

    ``size`` says how much is there, ``mtime_ns`` says when it last
    changed, and ``sha256`` says what is in it.  All three, because a
    file can change in three ways: a write that only moves the
    timestamp, a write that only moves the bytes, and a write that
    does both.

    A file that is not there fingerprints as "not there" — the absence
    is a fact too, and a file that appears is a change.
    """
    target = Path(path)
    if not target.exists():
        return {"exists": False, "size": None, "mtime_ns": None, "sha256": None}
    stat = target.stat()
    return {
        "exists": True,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
    }


def _procedural_results(count: int = RESULT_COUNT) -> List[Dict[str, Any]]:
    """The round's result list, synthesised from a fixed seed.

    The incident carried 82 results; checking those 540K characters in
    would make the fixture big, stale and unreadable, so the COUNT and
    the SHAPE are pinned here instead and the bodies are generated.

    A fixed seed is what makes the list the same on every run: a list
    that drifted between runs would make every assertion about it
    flaky, and a flaky fixture is worse than no fixture.

    The failures sit at the tail, which is where the incident put them.
    """
    rng = random.Random(RESULT_SEED)
    results: List[Dict[str, Any]] = []
    for index in range(count):
        failed = index >= count - FAILED_TAIL
        results.append(
            {
                "vp_id": f"VP-{index + 1:03d}",
                "status": "FAILED" if failed else "PASSED",
                "reason": "assertion failed" if failed else "ok",
                "duration_ms": rng.randint(1, 500),
            }
        )
    return results


def _sidecar_entries() -> List[Dict[str, Any]]:
    """The handover sidecar, in the shape the worker reads.

    ``FactVerifRepo._read_resume_verdict_entries`` wants a list of
    dicts, each carrying a readable ``round``; an entry without one is
    skipped, because a handover that cannot be attributed to a round is
    not a handover.

    One entry belongs to the PREVIOUS round on purpose: the worker's
    current-round view and its cross-round history are two different
    things, and a sidecar that only ever holds one round cannot tell
    them apart.
    """
    entries: List[Dict[str, Any]] = [
        {
            "vp_id": f"VP-{index + 1:03d}",
            "status": "PASSED",
            "round": CURRENT_ROUND,
            "evidence": {"command": "pytest -q", "exit_code": 0},
            "definition_fingerprint": f"fp-{index + 1:03d}",
        }
        for index in range(3)
    ]
    entries.append(
        {
            "vp_id": "VP-001",
            "status": "PASSED",
            "round": PREV_ROUND,
            "evidence": {"command": "pytest -q", "exit_code": 0},
            "definition_fingerprint": "fp-001",
        }
    )
    return entries


class _WorkerContext:
    """The smallest context ``FactVerifRepo`` will accept.

    The repository needs a configuration and an ``emit``; it does not
    need a server, a plan or a tree.  A stub context keeps the sidecar
    read a READ — which is the whole point of the fixture.
    """

    def __init__(self, config: Any) -> None:
        self.config = config
        self.emitted: List[Any] = []

    def emit(self, *args: Any, **kwargs: Any) -> None:
        self.emitted.append((args, kwargs))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class _AttemptLedger:
    """The handle on the sweep's module-level retry ledger.

    ``quota_resume._LAST_ATTEMPT`` is module state on purpose (the
    heartbeat thread has nowhere else to keep it), which is exactly why
    a case has to empty it: a stamp left behind puts the NEXT case's
    plan into its cooldown, and the two cases would depend on each
    other.
    """

    def __init__(self) -> None:
        self._module = quota_resume

    def stamps(self) -> Dict[str, float]:
        """The stamps currently in the ledger."""
        return dict(self._module._LAST_ATTEMPT)

    def clear(self) -> None:
        """Empty the ledger."""
        self._module._LAST_ATTEMPT.clear()


@pytest.fixture(autouse=True)
def attempt_ledger():
    """Empty the retry ledger on the way in and on the way out.

    The final assert is the point: a ledger that is not empty when the
    case ends is a ledger that leaked into the next one, and the case
    that leaked it is the one that should have been failed.
    """
    ledger = _AttemptLedger()
    ledger.clear()
    yield ledger
    ledger.clear()
    assert quota_resume._LAST_ATTEMPT == {}, (
        "quota_resume._LAST_ATTEMPT leaked out of the case: "
        f"{quota_resume._LAST_ATTEMPT!r}"
    )


@pytest.fixture(autouse=True)
def routing_table_names_one_provider(monkeypatch):
    """The routing table names exactly the provider these cases use.

    Without the pin the answer would depend on whether the machine
    running the case happens to have a routing table — green in a
    container (no table, so the whole-map fallback) and red on the
    developer's box (a real table naming four other providers, so the
    pinned provider is filtered out and the plan never revives).
    """
    monkeypatch.setattr(
        quota_resume, "_routed_provider_names", lambda: [ROUTED_PROVIDER]
    )


@pytest.fixture
def tmp_state_root(tmp_path, monkeypatch):
    """This case's own data root: a database and a plans tree.

    The root is the case's ``tmp_path``, so two cases can never share a
    database and the suite stays parallel-safe.  The two environment
    variables are pointed at it as well, so the production resolvers
    agree with the fixture instead of disagreeing with it.
    """
    root = Path(tmp_path)
    plans_dir = root / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("PDT_STATE_DB_PATH", str(root / "state.db"))
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans_dir))

    return root


@pytest.fixture
def tmp_state_db(tmp_state_root):
    """A throwaway state database carrying the PRODUCTION schema.

    The database is built by the production connection factory
    (:func:`state_machine.db.connection.open`) and the production
    migration (:func:`state_machine.db.schema.migrate`), so the tables
    a case writes are the tables the product writes.  A hand-written
    ``CREATE TABLE`` would let a case drift away from the columns the
    product actually uses, and the drift would only show up in
    production.
    """
    conn = state_connection.open(tmp_state_root / "state.db")
    state_schema.migrate(conn)
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The data generator
# ---------------------------------------------------------------------------


def _generate_test_data(conn, root: Path, plan_id: str = PLAN_ID) -> Dict[str, Any]:
    """Build this case's data: state rows, plan files, sidecar, results.

    Everything is produced here, by the production classes, and
    everything lands under ``root`` — the case's own ``tmp_path``.  The
    return value is the manifest of what was written, so a case can
    assert on the artefacts instead of on the calls that made them.
    """
    plans_dir = root / "plans"
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    results = _procedural_results()

    # The state rows, through the production repositories.
    verification = VerificationRepository(conn)
    verification.init_round(plan_id, CURRENT_ROUND, MAX_ROUNDS)
    for result in results[:3]:
        verification.append_verdict(
            plan_id,
            {
                "vp_id": result["vp_id"],
                "status": result["status"],
                "round": CURRENT_ROUND,
                "evidence": {"command": "pytest -q", "exit_code": 0},
                "definition_fingerprint": f"fp-{result['vp_id']}",
            },
        )

    execution = ExecutionRepository(conn)
    execution.insert(
        plan_id,
        exec_status=quota_resume.QUOTA_PARK_REASON,
        stop_reason=quota_resume.QUOTA_PARK_REASON,
        project_dir=str(root),
    )

    # The plan directory: the machine plan, the round scope snapshot and
    # the handover sidecar.
    plan = make_verification_plan(
        [make_vp(id=result["vp_id"]) for result in results],
        plan_id=plan_id,
    )
    plan_file = plan_dir / MACHINE_PLAN_FILENAME
    plan_file.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    record_round_scope(
        plan_dir,
        PREV_ROUND,
        head_sha=HEAD_SHA,
        prev_head_sha=PREV_HEAD_SHA,
        changed=CHANGED,
    )

    sidecar = plan_dir / SIDECAR_NAME
    sidecar.write_text(
        json.dumps(_sidecar_entries(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        "results": results,
        "plan": plan,
        "plan_file": plan_file,
        "plan_dir": plan_dir,
        "scope_file": plan_dir / SCOPE_FILE_NAME,
        "sidecar": sidecar,
    }


def _read_sidecar(plan_dir: Path, sidecar: Path) -> Dict[str, List[Dict[str, Any]]]:
    """Read the sidecar back through the production reader.

    Two views come out of it, and they are not the same thing: the
    CURRENT round's view and the CROSS-ROUND history.  A sidecar that
    only ever holds one round cannot tell them apart, so the fixture
    carries an entry from the previous round on purpose.
    """
    config = verification_worker.WorkerConfig.from_env(
        {
            verification_worker.ENV_PLAN_ID: PLAN_ID,
            verification_worker.ENV_EPOCH: "1",
            verification_worker.ENV_TOKEN: "token-1",
            verification_worker.ENV_PLAN_DIR: str(plan_dir),
            verification_worker.ENV_ROUND: str(CURRENT_ROUND),
            verification_worker.ENV_MAX_ROUNDS: str(MAX_ROUNDS),
            verification_worker.ENV_RESUME: "1",
            verification_worker.ENV_RESUME_VERDICTS: str(sidecar),
        }
    )
    repo = verification_worker.FactVerifRepo(_WorkerContext(config))
    return {
        "current": repo._load_resume_verdicts(),
        "history": repo._load_all_verdicts(),
    }


# ---------------------------------------------------------------------------
# The cases
# ---------------------------------------------------------------------------


def test_tmp_state_db_fixture_isolated_and_cleanable(
    tmp_state_db, tmp_state_root, attempt_ledger
):
    """The temporary database is this case's alone, and it can be removed.

    Three things are pinned:

    * the database is built by the production factory and the production
      migration, so the tables are the product's tables;
    * the rows in it were written by the production repositories, and
      they are in THIS database — not in the operator's;
    * the whole root can be deleted afterwards, and the retry ledger
      the sweep dirtied is empty again.
    """
    db_path = tmp_state_root / "state.db"
    real_db = Path(state_connection.REAL_STATE_DB)

    # The database is not the operator's, and the production factory
    # says so out loud: a test that asked for the live database gets a
    # refusal, not a handle.
    assert db_path != real_db
    with pytest.raises(RuntimeError) as refusal:
        state_connection.open(real_db)
    assert "live state.db" in str(refusal.value)

    # And the production resolvers agree with the fixture: the code
    # under test resolves THIS case's database and THIS case's plans
    # tree, not the operator's.
    assert Path(resolve_state_db_path()) == db_path
    assert Path(resolve_plans_dir()) == tmp_state_root / "plans"

    # The schema is the production one.
    tables = {
        row[0]
        for row in tmp_state_db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert {"plan_verification", "plan_execution"} <= tables

    # The rows went in through the production repositories.
    written = _generate_test_data(tmp_state_db, tmp_state_root)
    verification = VerificationRepository(tmp_state_db)
    row = verification.current(PLAN_ID)
    assert row is not None
    assert row["round"] == CURRENT_ROUND
    assert len(verification.verdicts(PLAN_ID)) == 3

    parked = ExecutionRepository(tmp_state_db).summary(PLAN_ID)
    assert parked["exec_status"] == quota_resume.QUOTA_PARK_REASON

    # The plan directory holds what it should: the machine plan, the
    # round scope snapshot and the handover sidecar.
    assert written["plan_file"].exists()
    assert written["scope_file"].exists()
    assert written["sidecar"].exists()
    assert len(written["results"]) == RESULT_COUNT

    # The sidecar reads back as two different views.
    views = _read_sidecar(written["plan_dir"], written["sidecar"])
    assert len(views["current"]) == 3
    assert len(views["history"]) == 4
    assert {entry["round"] for entry in views["history"]} == {
        CURRENT_ROUND,
        PREV_ROUND,
    }

    # The sweep, with an INJECTED clock, revives the parked plan and
    # stamps the retry ledger with that clock — not with the wall clock.
    revived: List[str] = []
    resumed = quota_resume.run_resume_sweep(
        conn=tmp_state_db,
        probe=lambda: {ROUTED_PROVIDER: SimpleNamespace(exhausted=False)},
        now=NOW,
        resume_execution_fn=lambda plan: bool(revived.append(plan.plan_id)) or True,
        resume_verification_fn=lambda plan: False,
    )
    assert revived == [PLAN_ID]
    assert attempt_ledger.stamps() == {PLAN_ID: NOW}

    # The ledger is cleaned up, so the next case starts from nothing.
    attempt_ledger.clear()
    assert attempt_ledger.stamps() == {}

    # And the whole root can go: nothing of this case survives it.
    shutil.rmtree(tmp_state_root)
    assert not db_path.exists()
    assert not written["plan_dir"].exists()


def test_real_state_db_untouched_snapshot(tmp_state_db, tmp_state_root, attempt_ledger):
    """The operator's own ``state.db`` does not move.

    Three facts are compared before and after the whole data-generation
    flow: the file's size, its modification time and its sha256.  A
    write that only moves the timestamp, a write that only moves the
    bytes, and a write that does both are three different accidents,
    and only one of them would be caught by comparing a single one.

    The comparison mechanism is checked against itself first: a
    fingerprint of a file that is then changed really does change, so
    a green comparison here means "the bytes are the same", not "the
    comparison does not work".
    """
    real_db = Path(state_connection.REAL_STATE_DB)

    before = _fingerprint(real_db)

    # The mechanism, checked against itself: a changed file changes its
    # fingerprint.  (On a synthetic file — the operator's database is
    # never copied into a fixture.)
    #
    # The timestamp is pinned to a fixed old moment before the first
    # fingerprint, so the comparison does not depend on how coarse the
    # filesystem's timestamps happen to be.
    probe_file = tmp_state_root / "fingerprint_probe.txt"
    probe_file.write_bytes(b"before")
    os.utime(probe_file, (_OLD_MTIME, _OLD_MTIME))
    probe_before = _fingerprint(probe_file)
    probe_file.write_bytes(b"after!!")
    probe_after = _fingerprint(probe_file)
    assert probe_after != probe_before
    assert probe_after["sha256"] != probe_before["sha256"]
    assert probe_after["size"] != probe_before["size"]
    assert probe_after["mtime_ns"] != probe_before["mtime_ns"]

    # The whole flow: state rows, plan files, sidecar, 82 results, and
    # a sweep with an injected clock.
    written = _generate_test_data(tmp_state_db, tmp_state_root)
    quota_resume.run_resume_sweep(
        conn=tmp_state_db,
        probe=lambda: {ROUTED_PROVIDER: SimpleNamespace(exhausted=False)},
        now=NOW,
        resume_execution_fn=lambda plan: True,
        resume_verification_fn=lambda plan: False,
    )
    assert len(written["results"]) == RESULT_COUNT
    assert attempt_ledger.stamps(), "the sweep should have stamped the ledger"

    after = _fingerprint(real_db)

    assert after == before, (
        "the operator's state.db changed while the case ran: "
        f"{before} != {after}"
    )
    # The three facts, named one by one, so the failure says WHICH one
    # moved rather than "the fingerprints differ".
    assert after["size"] == before["size"]
    assert after["mtime_ns"] == before["mtime_ns"]
    assert after["sha256"] == before["sha256"]


def test_readonly_invariant_fixture_pins_plan_hashes(tmp_path):
    """The pre-existing plan files are read, judged, and left alone.

    A plan that predates the ``covers`` contract carries no
    ``covers_paths`` — the key is missing, or empty, or null.  The
    contract says such a plan is judged fail-closed (it is a plan
    defect, and the judge says so), and that the file is **not**
    rewritten to look tidy: the plan on disk is evidence, and tidying
    it destroys the evidence.

    So this case reads the plan, judges every verification point in it,
    and then checks that the file is byte-identical and mtime-identical
    to how it was found — the production digest
    (:func:`plan_file_digest`) included.

    The negative control is the same content written through the
    production writer: THAT changes, which is what makes the pin
    load-bearing rather than a comparison of two constants.
    """
    plan_dir = Path(tmp_path) / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True)

    # The pre-existing plan: three ways of saying "no scope".
    plan = {
        "plan_id": PLAN_ID,
        "verification_points": [
            {
                "id": "VP-001",
                "title": "缺键：没有 covers_paths 这个键",
                "verification_method": "api_test",
                "priority": "medium",
                "expected_result": "通过",
            },
            {
                "id": "VP-002",
                "title": "空列表：声明了范围，但范围是空的",
                "verification_method": "api_test",
                "priority": "medium",
                "expected_result": "通过",
                "covers_paths": [],
            },
            {
                "id": "VP-003",
                "title": "null：范围是 null",
                "verification_method": "api_test",
                "priority": "medium",
                "expected_result": "通过",
                "covers_paths": None,
            },
        ],
    }
    plan_file = plan_dir / MACHINE_PLAN_FILENAME
    plan_file.write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # The pre-existing round scope snapshot, in the version the product
    # writes (``SCOPE_VERSION``).
    scope_file = plan_dir / SCOPE_FILE_NAME
    scope_file.write_text(
        json.dumps(
            {
                "version": SCOPE_VERSION,
                "rounds": {
                    str(PREV_ROUND): {
                        "round": PREV_ROUND,
                        "head_sha": HEAD_SHA,
                        "prev_head_sha": PREV_HEAD_SHA,
                        "changed": list(CHANGED),
                    }
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    before = {
        "plan": _fingerprint(plan_file),
        "scope": _fingerprint(scope_file),
        "digest": plan_file_digest(plan_file),
    }

    # Read the plan the way the product reads it, and judge every
    # verification point in it.  All three shapes are "no scope", and
    # all three are judged fail-closed — with the reason spelled out.
    for vp_id in ("VP-001", "VP-002", "VP-003"):
        vp = _load_vp_from_plan(plan_dir, vp_id)
        assert vp is not None, f"{vp_id} should be readable from the plan"
        covers = vp.get("covers_paths")
        assert (
            covers_missing_reason("PASSED", covers, CHANGED, False)
            == COVERS_MISSING_REASON
        )
        assert may_reuse("PASSED", covers, CHANGED, False) is False

    # Read the scope snapshot the way the product reads it.
    entry = load_round_scope(plan_dir, PREV_ROUND)
    assert entry is not None
    assert entry["round"] == PREV_ROUND
    assert tuple(entry["changed"]) == CHANGED

    # Nothing was rewritten.
    after = {
        "plan": _fingerprint(plan_file),
        "scope": _fingerprint(scope_file),
        "digest": plan_file_digest(plan_file),
    }
    assert after == before, (
        "the read-only invariant fixture was rewritten: "
        f"{before} != {after}"
    )
    assert after["plan"]["sha256"] == before["plan"]["sha256"]
    assert after["plan"]["mtime_ns"] == before["plan"]["mtime_ns"]
    assert after["scope"]["sha256"] == before["scope"]["sha256"]
    assert after["scope"]["mtime_ns"] == before["scope"]["mtime_ns"]
    assert after["digest"] == before["digest"]

    # The negative control: the SAME content, written through the
    # production writer, DOES change.  Without this, "the hash did not
    # move" could just mean the comparison compares two constants.
    control_dir = Path(tmp_path) / "control" / PLAN_ID
    control_dir.mkdir(parents=True)
    control_scope = control_dir / SCOPE_FILE_NAME
    control_scope.write_text(
        scope_file.read_text(encoding="utf-8"), encoding="utf-8"
    )
    os.utime(control_scope, (_OLD_MTIME, _OLD_MTIME))
    control_before = _fingerprint(control_scope)
    record_round_scope(
        control_dir,
        CURRENT_ROUND,
        head_sha="c" * 40,
        changed=["backend/verification/other.py"],
    )
    control_after = _fingerprint(control_scope)
    assert control_after["sha256"] != control_before["sha256"]
    assert control_after["mtime_ns"] != control_before["mtime_ns"]
