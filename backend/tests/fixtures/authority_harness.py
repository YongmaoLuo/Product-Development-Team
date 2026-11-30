"""The authority harness — a per-test data root and the ``make_plan``
factory.

Why this module exists
----------------------

A test that touches the authority tables needs three things, and until now
it had to improvise all three:

* **A data root of its own.**  The authority tables live in one SQLite
  file and the plan artifacts live in one directory tree, and both are
  resolved through environment variables.  A test that writes to either
  without redirecting them writes into the operator's tree — the failure
  that produced 200 junk ``plan_tasks`` rows in the live database on
  2026-09-13, rows that then showed up in the plan list as if they were
  real plans.
* **A schema.**  The tables have to exist before a test can put a row in
  them, and "the table is created lazily by whichever module happens to
  open the database first" means the schema a test sees depends on the
  order the suite ran in.
* **A way to say what a plan looks like.**  A test that wants "a plan in
  the executing phase at version 3" should say so in one line, instead of
  writing the same INSERT over and over — and the test-design forbids the
  hand-written INSERT outright, because a test that writes its own
  authority rows is a test that can write them wrongly.

This module provides the three: :func:`isolated_data_root` (a data root
with the schema already built), :func:`make_plan` (the factory), and the
negative control that proves the operator's database was never touched.

The rules it keeps
------------------

* **One data root per test, one database per data root.**  The root is
  derived from the test's own ``tmp_path``, so two tests can never share
  a database and the suite can run in parallel.
* **The live database is never opened.**  Two independent guards cover
  this: the connection factory refuses to open the operator's
  ``state.db`` from a test, and the harness compares the live database's
  mtime and row count before and after the session.
* **A factory writes rows; a test does not.**  This module is the one
  place in the test tree that writes an authority row -- ``make_plan``
  for a plan, ``insert_plan_routing_row`` for a row a test needs in a
  particular shape, and ``seed_legacy_plan_routing`` for the
  pre-identity table the migration tests need -- so the shape of that
  row is decided once.  The static gate
  (``backend/tests/static_gates/test_no_handwritten_authority_inserts.py``)
  is what keeps it that way.
* **An illegal phase is refused before the write.**  A refused plan must
  leave no trace: a row nobody will ever read is litter in the very table
  this harness exists to keep clean.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import pytest

from state_machine.db import connection as _connection
from state_machine.db.connection import ALLOW_REAL_DB_ENV
from state_machine.db.connection import open as open_state_db
from state_machine.db.schema import migrate

# The escape hatch that lets a test open the live database is removed the
# moment the harness is imported — i.e. at the start of the session, before
# any test runs.  While it is set, the guard in ``connection.open`` is
# disarmed and a test can write to the operator's database; a test run must
# never carry that permission.
os.environ.pop(ALLOW_REAL_DB_ENV, None)


#: The tables whose row count is part of the live database's fingerprint.
#: These are the authority tables: the ones a test that strayed would
#: write into.
_AUTHORITY_TABLES = (
    "plan_routing",
    "plan_execution",
    "plan_verification",
    "plan_artifacts",
    "plan_tasks",
    "plan_decisions",
)


#: The executor-identity columns the harness writes.  The architecture
#: puts them on ``plan_routing`` (``executor_epoch`` / ``lease_expires_at``);
#: the production schema grows them in its own migration step.  Until then
#: the harness adds them to ITS OWN throwaway database, so a routing row
#: can carry an epoch — and once the production schema carries them, the
#: ALTER below finds them already there and does nothing.
_IDENTITY_COLUMNS = (
    ("executor_epoch", "INTEGER"),
    ("lease_expires_at", "TEXT"),
)


#: The columns of a ``plan_tasks`` row a factory call may set.  Anything
#: else is a typo, and a typo that is silently dropped is a fixture that
#: does not say what it says.
_TASK_COLUMNS = (
    "status",
    "title",
    "description",
    "model_type",
    "priority",
)


def _now_iso() -> str:
    """UTC now, in the format the routing repository writes.

    Same shape as ``RoutingRepository._now_iso`` — a second-resolution
    UTC timestamp with a ``Z`` suffix — so a row written by the factory
    is indistinguishable from one written by production code.
    """
    return (
        datetime.now(tz=timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _file_stamp(path: Path) -> Dict[str, Any]:
    """The comparable facts about one file: does it exist, and when did it
    last change."""
    if not path.exists():
        return {"exists": False, "mtime_ns": None, "size": None}
    stat = path.stat()
    return {"exists": True, "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}


def _row_count(path: Path) -> Optional[int]:
    """The number of rows in the authority tables, or ``None`` when the
    database cannot be read.

    Read-only, and never creating a file: a fingerprint that touched the
    database it is fingerprinting would change what it measures.
    """
    if not path.exists():
        return None
    for query in ("mode=ro", "immutable=1"):
        try:
            conn = sqlite3.connect(f"{path.as_uri()}?{query}", uri=True)
        except sqlite3.Error:
            continue
        try:
            total = 0
            for table in _AUTHORITY_TABLES:
                present = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,),
                ).fetchone()
                if present is None:
                    continue
                total += conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            return total
        except sqlite3.Error:
            continue
        finally:
            conn.close()
    return None


def real_state_db_fingerprint() -> Dict[str, Any]:
    """A comparable snapshot of the live state database.

    Three things, because a file can change in three ways: the database
    itself (mtime and size), its write-ahead log (a write that has not
    been checkpointed yet lives there), and the number of authority rows
    it holds.  Any one of them changing means the operator's database was
    written to.

    The path is read from the connection module at call time rather than
    captured at import time, so a test can point "the live database" at a
    scratch file and prove that the fingerprint really does notice a
    write — a guard that cannot fail is not a guard.
    """
    path = Path(_connection.REAL_STATE_DB)
    return {
        "path": str(path),
        "db": _file_stamp(path),
        "wal": _file_stamp(path.with_name(path.name + "-wal")),
        "rows": _row_count(path),
    }


#: The fingerprint taken when this module was imported — the start of the
#: session, before any test ran.  It is the "before" half of the
#: before/after comparison.
_SESSION_START_FINGERPRINT = real_state_db_fingerprint()


def real_state_db_fingerprint_at_session_start() -> Dict[str, Any]:
    """The live database's fingerprint as it was when the session started."""
    return dict(_SESSION_START_FINGERPRINT)


def reap_children(pids: Iterable[int]) -> List[Tuple[int, int]]:
    """Kill every pid that is a child of this process, and reap it.

    Both halves matter.  ``SIGKILL`` stops the child, because a test that
    leaves a subprocess running leaves it writing into the NEXT test's
    database.  ``waitpid`` reaps it, because a killed child that is never
    waited for stays in the process table as a zombie — a resource the
    suite leaks one per test.

    A pid that is not a child of this process is left alone: the pids
    come from a test, and a pid that was never a child (a recycled one,
    say) belongs to somebody else.  ``waitpid`` is what tells the two
    apart — it raises ``ChildProcessError`` for a pid this process cannot
    reap, and that is the signal to keep our hands off it.

    Returns the ``(pid, status)`` pairs it reaped, so a caller can tell
    a killed child from one that exited on its own.
    """
    reaped: List[Tuple[int, int]] = []
    for pid in pids:
        pid = int(pid)
        try:
            waited, status = os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            # Not our child (or already reaped): never signal it.
            continue
        if waited == 0:
            # Still running: kill it, then collect it.
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                continue
            try:
                _, status = os.waitpid(pid, 0)
            except (ChildProcessError, OSError):
                continue
        reaped.append((pid, status))
    return reaped


def _normalize_phase(phase: Any) -> str:
    """Return the phase's canonical spelling, or refuse it.

    The vocabulary is the production one (``plan_state.VALID_PHASES``), not
    a copy of it: a fixture that accepted a phase the application would
    reject would build rows the application cannot read back.

    The refusal is a ``ValueError`` — the same exception the production
    transition path raises for the same reason — and it happens before
    anything is written.
    """
    from plan_state import VALID_PHASES, normalize_phase

    normalized = normalize_phase(phase)
    if normalized not in VALID_PHASES:
        raise ValueError(
            f"Invalid phase: {phase!r}. Must be one of {VALID_PHASES}"
        )
    return normalized


def _ensure_identity_columns(conn: sqlite3.Connection) -> None:
    """Make sure the routing row can carry an epoch and a lease.

    The columns are the ones the architecture names.  The production
    schema grows them in its own migration step; until it does, the
    harness adds them to its own throwaway database.  The ALTER is
    skipped when the column is already there, so this is a no-op once the
    production schema carries them — the same idempotence the production
    migration has to have.
    """
    existing = {
        row[1] for row in conn.execute("PRAGMA table_info(plan_routing)")
    }
    for name, declaration in _IDENTITY_COLUMNS:
        if name in existing:
            continue
        try:
            conn.execute(
                f"ALTER TABLE plan_routing ADD COLUMN {name} {declaration}"
            )
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise


def _write_routing_row(
    conn: sqlite3.Connection,
    values: Dict[str, Any],
    *,
    replace: bool = False,
    ignore: bool = False,
) -> None:
    """Write one ``plan_routing`` row.

    This is the one statement in the test tree that writes an authority
    row.  Everything that wants a routing row -- the factory, the
    legacy-shape seeder, the tests that need a column the factory does
    not carry -- comes through here, so the shape of that row is decided
    once and the static gate can insist that it stays that way.

    The columns are named explicitly.  A positional ``VALUES`` list would
    be shorter and would break the moment the table grows a column --
    and it could not be read back by anybody.

    ``replace`` and ``ignore`` are the two conflict policies the
    migrations used to spell out themselves, and they are mutually
    exclusive: "replace the row that is there" and "leave the row that
    is there alone" are different intentions, and a statement that
    asked for both would be a statement nobody could read.
    """
    if replace and ignore:
        raise ValueError(
            "replace=True and ignore=True ask for opposite conflict "
            "policies; pick one"
        )

    names = list(values)
    params = [values[name] for name in names]
    columns = ", ".join(names)
    placeholders = ", ".join("?" for _ in names)

    if replace:
        conn.execute(
            "DELETE FROM plan_routing WHERE plan_id = ?", (values["plan_id"],)
        )
        conn.execute(
            "INSERT INTO plan_routing (" + columns + ") VALUES (" + placeholders + ")",
            params,
        )
        return

    if ignore:
        conn.execute(
            "INSERT OR IGNORE INTO plan_routing ("
            + columns
            + ") VALUES ("
            + placeholders
            + ")",
            params,
        )
        return

    conn.execute(
        "INSERT INTO plan_routing (" + columns + ") VALUES (" + placeholders + ")",
        params,
    )


def insert_plan_routing_row(
    conn: sqlite3.Connection,
    plan_id: str,
    *,
    replace: bool = False,
    ignore: bool = False,
    **columns: Any,
) -> None:
    """Write one ``plan_routing`` row -- the only authority-row writer.

    ``columns`` names the columns to write, by their real names.  A
    column the table does not have is refused: it is a typo, and a
    typo that is silently dropped produces a row that does not say what
    the test meant it to say.

    ``updated_at`` is filled in when the caller does not give it and the
    table has the column -- the column is ``NOT NULL``, and a row
    without a timestamp is a row no reader can order.

    ``replace`` writes the row over an existing one, and ``ignore``
    leaves an existing row alone.  They are the two conflict policies
    a hand-written statement used to spell out, and they are the only
    two this writer knows.

    The caller owns the transaction: the harness does not commit here.
    """
    table_columns = [
        row[1] for row in conn.execute("PRAGMA table_info(plan_routing)")
    ]
    if not table_columns:
        raise ValueError(
            "there is no plan_routing table on this connection -- open the "
            "database through the harness (isolated_data_root.connect()), "
            "so the schema is built before a row is written"
        )

    values: Dict[str, Any] = {"plan_id": plan_id}
    values.update(columns)

    unknown = sorted(set(values) - set(table_columns))
    if unknown:
        raise ValueError(
            f"unknown plan_routing column(s) {unknown}; the table carries "
            f"{sorted(table_columns)}"
        )

    if "updated_at" in table_columns and "updated_at" not in values:
        values["updated_at"] = _now_iso()

    _write_routing_row(conn, values, replace=replace, ignore=ignore)


def write_plan_routing_row(
    data_root: "AuthorityDataRoot",
    plan_id: str,
    *,
    replace: bool = False,
    ignore: bool = False,
    **columns: Any,
) -> None:
    """Write one ``plan_routing`` row into *data_root*'s database.

    The convenience form of :func:`insert_plan_routing_row` for a test
    that already has a data root and does not want to own a connection.
    """
    conn = data_root.connect()
    try:
        insert_plan_routing_row(
            conn, plan_id, replace=replace, ignore=ignore, **columns
        )
        conn.commit()
    finally:
        conn.close()


def seed_legacy_plan_routing(
    conn: sqlite3.Connection,
    rows: Iterable[Any],
    columns: Optional[Sequence[str]] = None,
) -> None:
    """Write rows shaped like the pre-identity ``plan_routing`` table.

    The migration tests need a table that predates the executor-identity
    columns -- that is the whole situation the presence-guarded upgrade
    step exists for.  This seeder writes exactly the columns it is
    given, no more and no less, and leaves the table's shape alone: a
    row that carries a column the old table did not have is not a row
    the old table could hold.

    A row is either a mapping (column name -> value) or a sequence,
    in which case *columns* names what the sequence holds.
    """
    for row in rows:
        if isinstance(row, dict):
            values = dict(row)
        elif columns is not None:
            values = dict(zip(columns, row))
        else:
            raise ValueError(
                "a legacy row must be a mapping, or a sequence whose columns "
                "are named"
            )
        if not values:
            raise ValueError("a legacy row must name at least one column")
        _write_routing_row(conn, values)


def _normalize_tasks(tasks: Any) -> List[Dict[str, Any]]:
    """Turn the ``tasks`` argument into rows.

    A task is either an id (``"task-a"``) or a mapping (``{"task_id":
    "task-a", "status": "completed"}``).  A mapping may only carry the
    columns the harness knows: an unknown key is a typo, and a typo that
    is silently dropped is a fixture that does not say what it says.
    """
    if tasks is None:
        return []
    if isinstance(tasks, (str, bytes)):
        tasks = [tasks]
    rows: List[Dict[str, Any]] = []
    for task in tasks:
        if isinstance(task, str):
            rows.append({"task_id": task, "status": "pending"})
            continue
        if not isinstance(task, dict):
            raise ValueError(
                f"a task must be an id or a mapping, not {type(task).__name__}"
            )
        unknown = sorted(set(task) - {"task_id", *_TASK_COLUMNS})
        if unknown:
            raise ValueError(
                f"unknown task column(s) {unknown}; the harness writes "
                f"{('task_id', *_TASK_COLUMNS)}"
            )
        task_id = task.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError(f"a task needs a non-empty task_id, got {task_id!r}")
        row = {"task_id": task_id, "status": task.get("status", "pending")}
        for column in _TASK_COLUMNS:
            if column in task:
                row[column] = task[column]
        rows.append(row)
    return rows


def _normalize_lease(lease: Any) -> Optional[str]:
    """The lease value as the text the routing row stores."""
    if lease is None:
        return None
    if isinstance(lease, datetime):
        return lease.isoformat()
    return str(lease)


@dataclass
class AuthorityDataRoot:
    """One test's data root: its plans tree and its state database.

    ``root`` is the directory the two live in, ``plans_dir`` the plan
    artifact tree and ``state_db`` the SQLite file.  The three are the
    data root; the class exists so a test can be handed one object
    instead of three paths.
    """

    root: Path
    plans_dir: Path
    state_db: Path
    #: The child processes this test started and the harness has to take
    #: back when the test ends.
    children: List[int] = field(default_factory=list)

    def connect(self) -> sqlite3.Connection:
        """Open the state database with the schema in place.

        The schema is created through the production migration, so the
        test double and the application agree on the shape of the tables
        — a test that read a column the application never writes would
        pass here and fail in production.
        """
        conn = open_state_db(self.state_db)
        migrate(conn)
        return conn

    def register_child(self, pid: int) -> int:
        """Hand a child process to the harness.

        The harness kills and reaps it when the test ends, so a test that
        starts a subprocess cannot leak it into the next test.
        """
        self.children.append(int(pid))
        return int(pid)

    def spawn(self, argv: Sequence[str], **kwargs: Any) -> "subprocess.Popen":
        """Start a child process and hand it to the harness.

        The child is registered, so the fixture's finalizer kills and
        reaps it when the test ends — a subprocess that outlives its
        test keeps running against the NEXT test's database, which is the
        2026-09-14 "database disk image is malformed" flake in its
        simplest form.
        """
        process = subprocess.Popen(list(argv), **kwargs)
        self.register_child(process.pid)
        return process

    def reap(self) -> List[Tuple[int, int]]:
        """Kill and reap the children this test registered.

        This is what the fixture's finalizer calls, so a test that wants
        to see the effect before the test ends can call it itself.
        """
        return reap_children(self.children)

    def plan_dir(self, plan_id: str) -> Path:
        """The directory of ``plan_id`` inside this root."""
        return self.plans_dir / plan_id


@pytest.fixture
def isolated_data_root(tmp_path, monkeypatch) -> AuthorityDataRoot:
    """A data root that belongs to this test alone.

    The root is this test's ``tmp_path``: pytest gives every test a
    directory of its own, so two tests cannot end up with the same
    database and the suite stays parallel-safe.

    The database arrives with the schema already built, so a test does not
    depend on whichever module happened to open it first to decide what
    the tables look like.

    The two environment variables are pointed at the root as well, so the
    production resolvers (``config_paths.resolve_state_db_path`` /
    ``resolve_plans_dir``) agree with it.  The suite's own autouse
    ``isolated_plans_dir`` fixture already redirects them to the same
    two paths; setting them here makes the harness self-contained, and
    the values are identical so the two mechanisms cannot disagree.
    """
    root = Path(tmp_path)
    plans_dir = root / "plans"
    state_db = root / "state.db"
    plans_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("PDT_STATE_DB_PATH", str(state_db))
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans_dir))

    data_root = AuthorityDataRoot(
        root=root, plans_dir=plans_dir, state_db=state_db
    )
    conn = data_root.connect()
    conn.close()

    yield data_root

    # Take back anything the test started: killed so it stops, reaped so
    # it does not stay behind as a zombie.
    data_root.reap()


@pytest.fixture(scope="session")
def _real_state_db_is_never_written():
    """The live database is exactly as it was when the session started.

    The negative control for the whole suite: the "before" side is the
    fingerprint taken when the harness module was imported, and the
    "after" side is taken here, when the session ends.  A test that
    reached the operator's database — through a resolver that ignored the
    override, or through a bare ``sqlite3.connect`` — leaves a mark here
    that no amount of green assertions can hide.

    It is session-scoped and requested by the harness tests, so it costs
    the rest of the suite nothing.
    """
    yield
    after = real_state_db_fingerprint()
    assert after == _SESSION_START_FINGERPRINT, (
        "the live state.db changed during this session — something in the "
        f"suite wrote to the operator's database: {after} != "
        f"{_SESSION_START_FINGERPRINT}"
    )


@pytest.fixture
def make_plan(isolated_data_root: AuthorityDataRoot):
    """The factory that declares what a plan looks like.

    ``make_plan(phase="executing", version=3, epoch=1)`` returns the plan
    id and leaves a ``plan_routing`` row behind that says exactly that —
    the phase, the version and the epoch are read back out of the row
    unchanged.  Tasks, when given, become ``plan_tasks`` rows of the same
    plan.

    An illegal phase raises ``ValueError`` and writes nothing: a refused
    plan must not leave a row in the very table this harness exists to
    keep clean.
    """

    def _make_plan(
        phase: Any = "interview",
        version: int = 0,
        epoch: Optional[int] = None,
        lease: Any = None,
        tasks: Optional[Sequence[Any]] = None,
        *,
        plan_id: Optional[str] = None,
    ) -> str:
        # Validate first: a refused plan writes nothing at all.
        normalized_phase = _normalize_phase(phase)
        task_rows = _normalize_tasks(tasks)
        lease_value = _normalize_lease(lease)

        plan = plan_id or f"harness-{uuid.uuid4().hex[:12]}"
        plan_dir = isolated_data_root.plan_dir(plan)
        plan_dir.mkdir(parents=True, exist_ok=True)

        conn = isolated_data_root.connect()
        try:
            _ensure_identity_columns(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                insert_plan_routing_row(
                    conn,
                    plan,
                    current_phase=normalized_phase,
                    version=int(version),
                    executor_epoch=None if epoch is None else int(epoch),
                    lease_expires_at=lease_value,
                    last_updated=_now_iso(),
                    updated_at=_now_iso(),
                )
                for task in task_rows:
                    conn.execute(
                        "INSERT INTO plan_tasks ("
                        "plan_id, task_id, status, title, description, "
                        "model_type, priority, updated_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            plan,
                            task["task_id"],
                            task.get("status"),
                            task.get("title"),
                            task.get("description"),
                            task.get("model_type"),
                            task.get("priority"),
                            _now_iso(),
                        ),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return plan

    return _make_plan
