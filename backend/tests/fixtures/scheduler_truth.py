"""backend/tests/fixtures/scheduler_truth.py — the scheduler's test data.

Why this module exists
----------------------
The scheduler page needs a lot of worlds: a plan in this phase, with or
without tasks, with or without an execution row, with or without a
verification row, with a fresh or a stale heartbeat.  There are two ways
to make them, and both of them are wrong on their own:

* write the operator's own ``.pdt/state.db`` — the test then runs against
  real plans, and one stray write is a corrupted plan;
* seed only the *names* the leftovers happen to carry — the test then
  proves that a name can be filtered, which is not what the scheduler
  does.  The scheduler filters on **facts** (does the plan have tasks, an
  execution, a verification?), so the test data has to carry facts.

So the data is made here, by factories, and every factory carries three
properties:

**Isolated.**  A factory refuses to write anywhere outside a temporary
directory, and refuses the repository's own state database by name.  The
refusal is a :func:`pytest.fail`, not an exception: a test that tries to
seed the operator's database must fail with a message that says why,
rather than write a row and report success.

**Decidable.**  A factory returns what it made: :class:`PlanSeed` carries
the facts the plan now has (task count, execution, verification), whether
the plan is *alive* (holding compute), and whether it is *visible* in the
scheduler's scope.  Those are derived from the rows that were written, by
the same rules the production readers apply — never by the test author's
opinion.

**Cleanable.**  A factory writes files under the directory it is handed and
rows in the database it is handed.  It starts no thread, spawns no process
and leaves nothing behind: the pid it writes into a running execution row
is the *test process's own*, which is alive for exactly as long as the row
claims to be alive, and needs no reaping.

The rules the expectations are derived from
--------------------------------------------
Two of them come from the production code, so there is one definition of
each and the factories cannot drift away from it:

* **Visibility** — a plan enters the scheduler's scope when it has tasks,
  an execution or a verification.  A plan with none of the three is
  invisible *only* while it is still in a creation phase
  (:data:`plan_state.CREATION_PHASES`); outside that set it stays
  visible, because an empty card is cheaper than a hidden plan the
  scheduler may be working on.
* **Liveness** — a plan holds compute while its execution subprocess is
  running, or while its verification round is running and its heartbeat is
  fresh enough to believe
  (:data:`plan_scheduler.facts.VERIFICATION_STALE_SECONDS`).

The leftover shapes
-------------------
:func:`make_residual` reproduces the six shapes the operator's own tree
carries: the leftovers of a human decision, of an execution, of an LLM
session, of a notification, and the two smoke interviews.  They are
*shapes* — what is left in a plan directory — and they are reproduced
without any of the names the operator's leftovers happen to carry, because
a name is not what the scheduler filters on.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence, Tuple

import pytest

from config_paths import STATE_DB as REPOSITORY_STATE_DB
from plan_scheduler.facts import VERIFICATION_PHASES, VERIFICATION_STALE_SECONDS
from plan_state import CREATION_PHASES, TERMINAL_PHASES
from state_machine.db.connection import open as open_state_db
from state_machine.db.schema import migrate
from tests.fixtures.authority_harness import insert_plan_routing_row

__all__ = [
    "PlanSeed",
    "REPOSITORY_STATE_DB",
    "RESIDUAL_KINDS",
    "make_plan",
    "make_residual",
    "seed_state_db",
]


# ---------------------------------------------------------------------------
# What a seeded plan looks like
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanSeed:
    """What a seeded plan is, and what it is expected to look like.

    The dataclass carries two things at once, because a seed is both: the
    *specification* the row writer needs (which phase, which tasks, which
    rows) and the *expectation* the test asserts on.

    The repr shows the expectations only — ``task_count``,
    ``has_execution``, ``has_verification`` and ``expected_visible`` — so
    a failing assertion prints the facts and not the recipe.  The
    specification and :attr:`alive` are attributes like any other.

    Attributes:
        plan_id: The plan this seed describes.
        phase: The phase written into ``plan_routing``.
        task_statuses: The statuses written into ``plan_tasks``, one row
            each, in the order they were given.
        execution: Whether an execution row was written.
        execution_started_at: The start time handed to the factory, or
            ``None`` for "now".
        verification: Whether a verification row was written.
        heartbeat_age_sec: How old the verification heartbeat is, in
            seconds, or ``None`` when no verification row was written.
        task_count: How many task rows the plan carries.
        has_execution: Whether the plan has an execution row.
        has_verification: Whether the plan has a verification row.
        alive: Whether the plan holds compute — an execution subprocess
            that is running, or a verification round whose heartbeat is
            fresh enough to believe.
        expected_visible: Whether the plan is in the scheduler's scope.
    """

    # --- the specification -------------------------------------------------
    plan_id: str = field(repr=False)
    phase: str = field(repr=False)
    task_statuses: Tuple[str, ...] = field(repr=False)
    execution: bool = field(repr=False)
    execution_started_at: Optional[datetime] = field(repr=False)
    verification: bool = field(repr=False)
    heartbeat_age_sec: Optional[int] = field(repr=False)

    # --- the expectations --------------------------------------------------
    task_count: int = 0
    has_execution: bool = False
    has_verification: bool = False
    alive: bool = field(default=False, repr=False)
    expected_visible: bool = False


# ---------------------------------------------------------------------------
# The refusal
# ---------------------------------------------------------------------------


def _repository_state_db() -> Path:
    """Return the operator's own state database, resolved."""
    return Path(REPOSITORY_STATE_DB).expanduser().resolve()


def _temporary_root() -> Path:
    """Return the root every temporary directory hangs off."""
    return Path(tempfile.gettempdir()).resolve()


def _is_under(path: Path, root: Path) -> bool:
    """Return whether *path* is *root* or lives under it."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _assert_seedable_path(raw: Any, *, what: str) -> Path:
    """Return the resolved path, or fail the test if it must not be written.

    Two refusals, and both of them are about the operator's data rather
    than about this test:

    * the repository's own state database (and anything else under its
      ``.pdt`` directory) is refused by name — that database holds real
      plans, and a test that writes into it corrupts them;
    * anything outside a temporary directory is refused — test data that
      lands in the operator's tree is test data that outlives the run.

    The refusal is a :func:`pytest.fail`: a test that tries to seed the
    wrong database has to fail with a message that says why, not raise an
    exception the caller might swallow.
    """
    path = Path(raw).expanduser()
    try:
        resolved = path.resolve()
    except OSError:  # pragma: no cover - an unreadable path is its own answer
        resolved = path.absolute()

    repository_db = _repository_state_db()
    if resolved == repository_db or _is_under(resolved, repository_db.parent):
        pytest.fail(
            "refusing to seed the repository state database "
            f"({resolved}): that database holds the operator's own plans. "
            "Point the factory at a database under tmp_path."
        )

    if not _is_under(resolved, _temporary_root()):
        pytest.fail(
            f"refusing to seed a {what} outside the temporary directory "
            f"({resolved}): test data belongs under tmp_path, never in the "
            "operator's tree."
        )
    return resolved


# ---------------------------------------------------------------------------
# The rules the expectations are derived from
# ---------------------------------------------------------------------------


def _expected_visible(
    phase: str,
    task_count: int,
    has_execution: bool,
    has_verification: bool,
) -> bool:
    """Return whether a plan with these facts is in the scheduler's scope.

    A plan is in scope when it carries any of the three facts the
    scheduler reads — tasks, an execution, a verification.  A plan that
    carries none of them is out of scope only while it is still in a
    creation phase; outside that set it stays in scope, because an empty
    card is cheaper than a hidden plan the scheduler may be working on.
    """
    if task_count > 0 or has_execution or has_verification:
        return True
    return phase not in CREATION_PHASES


def _expected_alive(
    phase: str,
    execution: bool,
    verification: bool,
    heartbeat_age_sec: Optional[int],
) -> bool:
    """Return whether a plan with these facts holds compute.

    A terminal plan holds nothing: its execution and its verification are
    history, and history is not compute.  Otherwise the execution side
    decides — a running subprocess — and, failing that, the verification
    side, whose heartbeat has to be fresh enough to believe.
    """
    if phase in TERMINAL_PHASES:
        return False
    if execution:
        return True
    if verification and phase in VERIFICATION_PHASES:
        age = 0 if heartbeat_age_sec is None else heartbeat_age_sec
        return age <= VERIFICATION_STALE_SECONDS
    return False


# ---------------------------------------------------------------------------
# Writing the rows
# ---------------------------------------------------------------------------


def _iso(epoch: float) -> str:
    """Return the epoch seconds as the state database writes timestamps."""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _format_timestamp(value: Any, now: float) -> str:
    """Return the timestamp to write: the caller's, or "now"."""
    if value is None:
        return _iso(now)
    if isinstance(value, datetime):
        return _iso(value.timestamp())
    return str(value)


def _terminal_verification_status(phase: str) -> str:
    """Return the verification status a finished plan carries."""
    if phase == "completed":
        return "passed"
    if phase == "failed":
        return "failed"
    return "stopped"


def _write_plan_rows(conn: Any, seed: PlanSeed, now: float) -> None:
    """Write one plan's rows: routing, tasks, execution, verification.

    The rows are written in the order the schema wants them: the
    execution row first, because ``plan_tasks`` declares a foreign key
    onto it.
    """
    stamp = _iso(now)
    terminal = seed.phase in TERMINAL_PHASES

    # 路由行由权威 harness 写 —— 测试树里只有它写权威行。
    insert_plan_routing_row(
        conn,
        seed.plan_id,
        replace=True,
        current_phase=seed.phase,
        updated_at=stamp,
    )

    if seed.execution:
        # A finished plan keeps the execution row it had — that row is
        # why the plan is on the page at all — but it is history, not a
        # running subprocess.
        conn.execute(
            "INSERT OR REPLACE INTO plan_execution "
            "(plan_id, attempt_count, project_dir, exec_status, exec_pid, "
            " started_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                seed.plan_id,
                1,
                None,
                seed.phase if terminal else "running",
                None if terminal else os.getpid(),
                _format_timestamp(seed.execution_started_at, now),
                stamp,
            ),
        )

    if seed.verification:
        # The heartbeat is stamped *up* to the next whole second: a plan
        # declared exactly at the freshness boundary then reads as fresh
        # for as long as the boundary says it should, instead of turning
        # stale a few milliseconds after it was written.
        age = 0 if seed.heartbeat_age_sec is None else seed.heartbeat_age_sec
        heartbeat = _iso(math.ceil(now) - age)
        conn.execute(
            "INSERT OR REPLACE INTO plan_verification "
            "(plan_id, verification_status, round, max_rounds, started_at, "
            " updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                seed.plan_id,
                _terminal_verification_status(seed.phase) if terminal else "running",
                1,
                3,
                heartbeat,
                heartbeat,
            ),
        )

    for index, status in enumerate(seed.task_statuses, start=1):
        conn.execute(
            "INSERT OR REPLACE INTO plan_tasks "
            "(plan_id, task_id, status, title, updated_at) VALUES (?, ?, ?, ?, ?)",
            (seed.plan_id, f"task-{index}", status, f"task {index}", stamp),
        )


def seed_state_db(db_path: Path, seeds: Iterable[PlanSeed]) -> None:
    """Write the rows of every seed into the state database.

    The database is created if it does not exist and brought up to the
    current schema, so a test can seed a database it has never seen
    before.  Writing a seed twice replaces its rows rather than adding a
    second copy of them.

    Args:
        db_path: The database to write into.  It must live under a
            temporary directory; the repository's own database is
            refused.
        seeds: The plans to write.  A single seed is accepted as well as
            a collection of them.
    """
    db = _assert_seedable_path(db_path, what="state database")
    if isinstance(seeds, PlanSeed):
        seeds = [seeds]
    conn = open_state_db(db)
    try:
        migrate(conn)
        now = time.time()
        for seed in seeds:
            _write_plan_rows(conn, seed, now)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# The factories
# ---------------------------------------------------------------------------


def make_plan(
    db_path: Path,
    plans_dir: Path,
    plan_id: str,
    *,
    phase: str = "interview",
    tasks: Sequence[str] = (),
    execution: bool = False,
    execution_started_at: Optional[datetime] = None,
    verification: bool = False,
    heartbeat_age_sec: Optional[int] = None,
    write_plan_dir: bool = True,
) -> PlanSeed:
    """Make one plan, in the database and on disk, and say what it looks like.

    Args:
        db_path: The state database to write into.  It must live under a
            temporary directory; the repository's own database is
            refused.
        plans_dir: The plans root the plan's directory is created under.
        plan_id: The plan's id.  A synthetic one (``pdt-td-…``) keeps a
            test from ever colliding with a real plan.
        phase: The phase to write into ``plan_routing``.
        tasks: The statuses of the task rows, one row each.  A task that
            is ``completed`` or ``voided`` was still work the plan had,
            so it counts towards the task count.
        execution: Whether to write an execution row.  A plan that is not
            finished gets a *running* one — the test process's own pid,
            which is alive for as long as the test is — and a finished
            plan gets the historical row it would have kept.
        execution_started_at: The start time for the execution row.
            ``None`` means "now".
        verification: Whether to write a verification row.
        heartbeat_age_sec: How old the verification heartbeat is.  The
            heartbeat is stamped ``now - heartbeat_age_sec``; a plan
            without a heartbeat is stamped "now".
        write_plan_dir: Whether to create the plan's directory.  The
            directory is what makes the plan visible to the readers that
            walk the plans tree; its contents are left to the other
            factories.

    Returns:
        The :class:`PlanSeed` describing the plan: its facts, whether it
        holds compute, and whether it is in the scheduler's scope.
    """
    db = _assert_seedable_path(db_path, what="state database")
    # 2026-11-26 (merge): 这个局部变量原来叫 ``plans`` —— main 新增的门禁
    # （``tests/static_gates/test_tests_do_not_write_real_plans.py``）按**名字**
    # 判定一条路径是不是指向运维人员那棵真树，而 ``plans`` 正是那棵树的名字。
    # 这里指向的不是那棵树：根是调用方注入的 ``plans_dir``，而且
    # :func:`_assert_seedable_path` 已经把它挡在临时目录之外（落不进临时目录
    # 就直接让用例失败）。所以这里只改名字，不改行为：``plan_root`` 不再是
    # 那棵树的名字，门禁也就认出这个根是「注入根」。
    plan_root = _assert_seedable_path(plans_dir, what="plans directory")

    statuses = tuple(tasks)
    age: Optional[int] = None
    if verification:
        age = 0 if heartbeat_age_sec is None else int(heartbeat_age_sec)

    seed = PlanSeed(
        plan_id=plan_id,
        phase=phase,
        task_statuses=statuses,
        execution=bool(execution),
        execution_started_at=execution_started_at,
        verification=bool(verification),
        heartbeat_age_sec=age,
        task_count=len(statuses),
        has_execution=bool(execution),
        has_verification=bool(verification),
        alive=_expected_alive(phase, bool(execution), bool(verification), age),
        expected_visible=_expected_visible(
            phase, len(statuses), bool(execution), bool(verification)
        ),
    )

    seed_state_db(db, [seed])

    if write_plan_dir:
        (plan_root / plan_id).mkdir(parents=True, exist_ok=True)

    return seed


#: The six leftover shapes, and what each of them leaves behind.
RESIDUAL_KINDS: tuple[str, ...] = (
    "hitl",
    "execution_log",
    "llm_sessions",
    "notifications",
    "interview_only",
    "interview_only_2",
)


def _residual_hitl(plan_dir: Path, plan_id: str, now: str) -> None:
    """Leave behind what a human decision leaves behind."""
    (plan_dir / "hitl_decisions.jsonl").write_text(
        json.dumps(
            {
                "decision_id": f"{plan_id}-decision",
                "plan_id": plan_id,
                "source": "verification",
                "question": "ship it?",
                "options": ["ship", "hold"],
                "default_option": "hold",
                "mode": "auto",
                "status": "answered",
                "answer": "hold",
                "answered_by": "pdt-td-operator",
                "created_at": now,
                "updated_at": now,
                "audit_seq": 1,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (plan_dir / "usage_report.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "generated_at": now,
                "sessions": {
                    "registry_entries": 1,
                    "distinct_sessions": 1,
                    "tracked": 0,
                    "untracked": 1,
                },
                "totals": {
                    "requests": 1,
                    "new_input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_creation_tokens": 0,
                    "total_tokens": 0,
                    "cost_usd": 0.0,
                    "cost_source": "cc_switch",
                    "repriced_cost_usd": None,
                    "cache_hit_rate": 0.0,
                },
                "by_data_source": [],
                "by_provider": [],
                "by_model": [],
                "by_scene": [],
                "by_task": [],
                "by_day": [],
                "by_vp": {},
                "by_round": {},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _residual_execution_log(plan_dir: Path, plan_id: str, now: str) -> None:
    """Leave behind what an execution leaves behind."""
    (plan_dir / "execution.log").write_text(
        "\n".join(
            [
                f"[{now}] plan {plan_id} execution started",
                f"[{now}] plan {plan_id} execution finished",
                "",
            ]
        ),
        encoding="utf-8",
    )


def _residual_llm_sessions(plan_dir: Path, plan_id: str, now: str) -> None:
    """Leave behind what an LLM session leaves behind."""
    (plan_dir / "llm_sessions.jsonl").write_text(
        json.dumps(
            {
                "ts": now,
                "plan_id": plan_id,
                "task_id": None,
                "vp_id": None,
                "round": None,
                "session_id": f"{plan_id}-session",
                "scene": "task",
                "provider": "pdt-td-provider",
                "model": "pdt-td-model",
                "ok": True,
                "usage": {"input_tokens": 0, "output_tokens": 0},
                "cost_usd": 0.0,
                "num_turns": 1,
                "duration_ms": 0,
                "error": None,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )


def _residual_notifications(plan_dir: Path, plan_id: str, now: str) -> None:
    """Leave behind what a notification leaves behind."""
    card_dir = plan_dir / "notifications"
    card_dir.mkdir(parents=True, exist_ok=True)
    (card_dir / "feishu_card.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "message_id": f"pdt-td-{plan_id}",
                "last_push_ts": now,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _residual_interview(plan_dir: Path, plan_id: str, now: str, scenario: str) -> None:
    """Leave behind what an interview leaves behind: one interview file.

    The two smoke shapes differ in the scenario they carry, not in the
    file they leave — which is why the scenario is part of the content
    rather than of the file name.
    """
    (plan_dir / "interview.json").write_text(
        json.dumps(
            {
                "product_form": "software",
                "in_scope": [],
                "out_of_scope": [],
                "scope_open_questions": [],
                "dimensions": {},
                "status": "complete",
                "scenario": scenario,
                "chat_history": [],
                "plan_id": plan_id,
                "updated_at": now,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def make_residual(plans_dir: Path, plan_id: str, kind: str) -> None:
    """Make one of the six leftover shapes in a plan directory.

    A leftover is what a finished run leaves behind: the plan directory
    is still there, carrying the files that run wrote, and nothing about
    it says the plan is still being worked on.  Paired with a routing row
    in a creation phase and no facts at all, that is the shape the
    scheduler must not show.

    Args:
        plans_dir: The plans root the plan's directory is created under.
        plan_id: The plan's id.
        kind: Which of the six shapes to make — one of
            :data:`RESIDUAL_KINDS`.

    Raises:
        ValueError: When *kind* is not one of the six shapes.
    """
    if kind not in RESIDUAL_KINDS:
        raise ValueError(
            f"unknown residual kind: {kind!r}; expected one of {RESIDUAL_KINDS}"
        )

    # 2026-11-26 (merge): 见上面 :func:`seed_plan` 的同一处说明 —— 局部变量
    # 不叫那棵树的名字，门禁才认得出这个根是注入进来的。
    plan_root = _assert_seedable_path(plans_dir, what="plans directory")
    plan_dir = plan_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)

    now = _iso(time.time())
    if kind == "hitl":
        _residual_hitl(plan_dir, plan_id, now)
    elif kind == "execution_log":
        _residual_execution_log(plan_dir, plan_id, now)
    elif kind == "llm_sessions":
        _residual_llm_sessions(plan_dir, plan_id, now)
    elif kind == "notifications":
        _residual_notifications(plan_dir, plan_id, now)
    elif kind == "interview_only":
        _residual_interview(plan_dir, plan_id, now, "pdt-td-smoke")
    else:  # interview_only_2
        _residual_interview(plan_dir, plan_id, now, "pdt-td-smoke-degraded")