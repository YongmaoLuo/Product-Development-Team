"""2026-12-20 — the vLoop fixes' performance structure and budget lane.

What this file is for
---------------------
Four places in the vLoop fixes carry a cost, and each of them can go
wrong in a way that no correctness test notices:

* the **judgment sharding** (defect 5) — a round's results are split
  over several prompts, and the split must not copy the whole round
  into every batch;
* the **quota sweep** — the heartbeat reads the parked table and asks
  the quota endpoint whether the window opened again.  The probe is a
  request to a provider: sending it once per parked plan instead of
  once per sweep would multiply the traffic on the heartbeat by the
  size of the park;
* the **verdict ledger load** (defect 2) — the worker reads the
  verdicts the parent handed over, and the read must happen once, not
  once per verdict;
* the **startup reconciliation** — the boot scan walks every plan
  directory, and the work it does per plan must not grow with the
  number of plans.

Two layers, on purpose
----------------------
The split follows the test design's decision point 10:

* the **structural** assertions live here too, but carry no wall-clock
  bound.  They are deterministic — they count probes, file reads and
  repository calls — so they run in the ordinary integration lane on
  every pull request and they cannot go red because the runner was
  busy;
* the **wall-clock** budgets carry ``pytest.mark.perf`` and live in
  the serial lane (``pytest tests/ -m "time_sensitive or perf"``),
  which is the only lane that has the machine to itself.  A bound
  measured beside eight parallel workers measures the workers.

One case carries both kinds of bound — the judgment shard build — and
it is marked ``integration`` rather than ``perf``.  The reason is the
repository's own autouse host-load gate: it skips a ``perf`` case
**whole** on a busy host, which is right for a case that only measures
the clock and wrong for one that also carries the deterministic budget
bounds — a busy host would have taken the evidence away with the
clock, and the run would have reported green over an empty room.  So
that case asks the shared gate once, retires the wall-clock bound
alone when the host cannot measure it, and prints what it did not
measure.

The budgets are *generous* on purpose.  They are a trip-wire for an
order-of-magnitude regression, not a benchmark: a budget that trips on
a slow runner is a false alarm, and a false alarm is a budget nobody
trusts.  Every case prints the number it measured, so the trend is in
the lane log even when the budget is not near.

Load discipline
---------------
No case in this file burns CPU on purpose, and none of them waits:
the sweep is driven by an injected clock, the recovery scan walks
throwaway directories, and the ledger is a JSON file written once.  The
wall-clock cases are the only ones that measure time, and they are
marked ``perf`` so they run in the serial lane.

Covers: test decision point 10 (performance strategy — the budgets and
the structural assertions for sharding, scanning and the ledger load).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` has to be imported FIRST: it pulls in the routers at its
# own module scope, and reaching ``routes.execution`` directly trips a
# circular import.
import server as server_mod  # noqa: E402,F401  (imported for its side effect)
import executor_facts  # noqa: E402
import quota_resume  # noqa: E402
import verification_worker  # noqa: E402
from quota_resume import ParkedPlan  # noqa: E402
from routes.execution import _recover_execution_states  # noqa: E402
from state_machine.db import schema as _schema  # noqa: E402
from tests import _host_load  # noqa: E402
from verification_agent import (
    JUDGMENT_PROMPT_CHAR_BUDGET,
    Orchestrator,
)


# ---------------------------------------------------------------------------
# The numbers
# ---------------------------------------------------------------------------

#: The sharding budget, in seconds.  The design's number: a round's
#: results are split and rendered, and that must not take a noticeable
#: part of a verification round.
SHARD_BUDGET_SEC = 2.0

#: The sweep budget, in seconds.  The design's number: the sweep is on
#: the heartbeat's path, and the heartbeat runs every thirty seconds.
SWEEP_BUDGET_SEC = 1.0

#: The reconciliation budget, in seconds.  The design does not name one
#: for the boot scan, so this is the design target (a scan of a hundred
#: plans is a boot-time job, not a request) with a five-fold margin.
RECOVER_BUDGET_SEC = 5.0

#: The ledger-load budget, in seconds.  Same reasoning: the design
#: target is a second, the margin is five-fold.
WORKER_BUDGET_SEC = 5.0

#: How many parked plans the sweep cases seed.  A hundred is the shape
#: of a park after a provider's quota ran out across a fleet.
PARKED_PLANS = 100

#: How many verdicts the ledger cases load.  The design names the
#: order of magnitude the product actually reaches (1818 was the count
#: in the incident); two thousand is the next round up.
LEDGER_VERDICTS = 2000

#: How many results the incident's round carried, and how many
#: characters it added up to (~540K).  The budget is measured on a
#: round a little *over* that line, so the sharding actually has to
#: split it — a round that fits the budget takes the single-prompt
#: path and would not measure the sharding at all.
SHARD_ITEMS = 82
SHARD_ITEM_CHARS = 7300

#: The stamp the seeded rows carry.  Nothing here reads a timestamp, so
#: a constant keeps the seed honest.
_STAMP = "2026-12-20T00:00:00Z"

#: The provider the routing table is pinned to.  The sweep asks "is the
#: window open again?" of the providers the ROUTING TABLE names, so the
#: table has to be pinned — otherwise the answer would depend on
#: whether the machine running the case happens to have one.
_ROUTED_PROVIDER = "p1"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _the_routing_table_names_p1(monkeypatch):
    """The routing table names exactly the provider these cases use.

    Without this the answer would depend on whether the machine running
    the case happens to have a routing table: the same case would be
    green in a container (no table, so the whole-map fallback) and red
    on the developer's box (a real table naming four other providers,
    so ``p1`` is filtered out and the plan never revives).
    """
    monkeypatch.setattr(
        quota_resume, "_routed_provider_names", lambda: [_ROUTED_PROVIDER]
    )


@pytest.fixture(autouse=True)
def _clear_the_sweep_ledgers():
    """The sweep's ledgers are module state; every case starts empty.

    Two of them: the retry ledger (when each plan was last attempted)
    and the park-reason ledger (why it was last left parked).  A case
    that left an attempt behind would put the next case's plan into its
    cooldown, and the two cases would depend on each other — the
    failure mode this file is supposed to be pinning, not reproducing.
    """
    quota_resume._LAST_ATTEMPT.clear()
    quota_resume._LAST_PARK_REASON.clear()
    yield
    quota_resume._LAST_ATTEMPT.clear()
    quota_resume._LAST_PARK_REASON.clear()


# ---------------------------------------------------------------------------
# Helpers — the parked world
# ---------------------------------------------------------------------------


def _state_db() -> sqlite3.Connection:
    """An in-memory state database carrying the *real* schema.

    The real schema is applied on purpose: a hand-written
    ``CREATE TABLE plan_execution (plan_id, exec_status)`` would let
    the sweep drift away from the columns the product actually writes,
    and the drift would only show up in production.
    """
    conn = sqlite3.connect(":memory:", isolation_level=None)
    _schema.migrate(conn)
    return conn


def _seed_execution(conn: sqlite3.Connection, plan_id: str) -> None:
    """Write one parked ``plan_execution`` row."""
    conn.execute(
        "INSERT OR REPLACE INTO plan_execution "
        "(plan_id, exec_status, stop_reason, project_dir, updated_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (plan_id, "waiting_for_quota", "waiting_for_quota", None, _STAMP),
    )


def _park_n_plans(n: int) -> sqlite3.Connection:
    """A state database with ``n`` parked execution plans in it."""
    conn = _state_db()
    for index in range(n):
        _seed_execution(conn, "vloop-perf-parked-%04d" % index)
    return conn


def _open_window() -> SimpleNamespace:
    """A provider whose quota window is open again."""
    return SimpleNamespace(exhausted=False)


class _Probe:
    """The quota probe, counting its own calls.

    The count is the measurement: "the probe was called once" has to be
    an observation, not an inference from the empty result.
    """

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> Dict[str, Any]:
        self.calls += 1
        return {_ROUTED_PROVIDER: _open_window()}


class _Resumer:
    """The revival callback, counting the plans it was handed."""

    def __init__(self) -> None:
        self.plans: List[str] = []

    def __call__(self, plan: ParkedPlan) -> bool:
        self.plans.append(plan.plan_id)
        return True


# ---------------------------------------------------------------------------
# Helpers — the ledger world
# ---------------------------------------------------------------------------


def _verdict(vp_id: str, status: str, round_no: int) -> Dict[str, Any]:
    """One handed-over verdict."""
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
    }


def _sidecar(plan_dir: Path, entries: List[Any]) -> Path:
    """The JSON file the parent hands the verdicts over in."""
    plan_dir.mkdir(parents=True, exist_ok=True)
    path = plan_dir / "resume-verdicts.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def _worker_config(
    plan_dir: Path,
    sidecar: Optional[Path],
    *,
    resume: bool,
    round_no: int = 2,
) -> verification_worker.WorkerConfig:
    """The configuration the parent hands the worker."""
    env = {
        verification_worker.ENV_PLAN_ID: "vloop-perf-worker",
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-vloop-perf",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: str(round_no),
        verification_worker.ENV_RESUME: "1" if resume else "0",
    }
    if sidecar is not None:
        env[verification_worker.ENV_RESUME_VERDICTS] = str(sidecar)
    return verification_worker.WorkerConfig.from_env(env)


def _count_reads(target: Path) -> Any:
    """A counting stand-in around the ledger's read.

    The ledger is read through :meth:`pathlib.Path.read_text`, so the
    counter wraps that method and records the paths it was called with.
    The wrapper calls the original, so the behaviour is untouched: the
    only thing that changes is that the calls are counted.
    """
    reads: List[str] = []
    original = Path.read_text

    def counting(self, *args: Any, **kwargs: Any) -> str:
        if str(self) == str(target):
            reads.append(str(self))
        return original(self, *args, **kwargs)

    return counting, reads


# ---------------------------------------------------------------------------
# Helpers — the recovery world
# ---------------------------------------------------------------------------


class _CountingExecutionRepo:
    """The execution repository the recovery scan reads through.

    It counts the reads, because "the scan does the same work per plan
    whatever the number of plans" is a claim about *how often* the
    repository is asked, and a claim about counts needs a counter.
    """

    def __init__(self) -> None:
        self.reads: List[str] = []

    def summary(self, plan_id: str) -> Dict[str, Any]:
        self.reads.append(plan_id)
        return {
            "exec_status": "not_started",
            "exec_pid": None,
            "started_at": None,
            "ended_at": None,
            "stop_reason": None,
            "project_dir": None,
        }


def _plan_dirs(plans_dir: Path, n: int) -> Path:
    """``n`` throwaway plan directories."""
    plans_dir.mkdir(parents=True, exist_ok=True)
    for index in range(n):
        (plans_dir / ("vloop-perf-plan-%04d" % index)).mkdir(
            parents=True, exist_ok=True
        )
    return plans_dir


def _install_the_state_machine(monkeypatch, repo: _CountingExecutionRepo) -> None:
    """Hand the recovery scan a state machine that counts.

    The scan opens the state machine once and walks the plan
    directories; the repository it reads through is the thing whose call
    count this file asserts on.
    """
    sm = (None, None, repo, None, None)
    monkeypatch.setattr(server_mod, "_open_state_machine", lambda request=None: sm)
    monkeypatch.setattr(server_mod, "_close_state_machine", lambda opened: None)
    # The scan writes the recovered run states into the server's
    # in-memory registry; a throwaway one keeps the case from leaving
    # state behind for the next one.
    monkeypatch.setattr(server_mod, "_execution_state", {})


# ---------------------------------------------------------------------------
# Helpers — the sharding world
# ---------------------------------------------------------------------------


def _round_envelope() -> Dict[str, Any]:
    """A round in the shape of the incident: 82 results, ~600K characters.

    The size is deliberately *over* the compact layer's budget
    (``MAX_PROMPT_TOKENS * 3`` characters), because a round that fits
    the budget takes the single-prompt path — and the single-prompt
    path does not measure the sharding.
    """
    results = []
    for index in range(SHARD_ITEMS):
        results.append(
            {
                "id": "VP-%03d" % index,
                "status": "FAILED" if index % 20 == 0 else "PASSED",
                "actual_result": "x" * SHARD_ITEM_CHARS,
                "evidence": "y" * 100,
            }
        )
    return {
        "verification_points": [
            {
                "id": result["id"],
                "title": "t",
                "related_prd_criteria": "c",
                "verification_method": "m",
                "priority": "P0",
                "expected_result": "e",
            }
            for result in results
        ],
        "execution_results": results,
    }


def _orchestrator(tmp_path: Path) -> Orchestrator:
    """An orchestrator over throwaway plan/project directories."""
    plan_dir = tmp_path / "plan"
    project_dir = tmp_path / "project"
    plan_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    return Orchestrator(
        plan_dir=plan_dir,
        project_dir=project_dir,
        coding_tool=object(),
    )


def _skip_for_a_busy_host() -> None:
    """Skip the case when the host cannot measure a wall-clock bound.

    The decision is the repository's own shared gate
    (:mod:`tests._host_load`): a bound the code honours can still fail
    when the host is busy, and that failure is indistinguishable from a
    regression at a glance.  The gate stands down on CI, where the
    runner's load is not the code's own doing.
    """
    reason = _host_load.skip_reason()
    if reason:
        pytest.skip(reason)


def _wall_clock_retired_reason() -> Optional[str]:
    """Why this host cannot measure a wall-clock bound, or ``None``.

    The same shared gate, asked instead of obeyed.  A case that carries
    a deterministic bound *and* a wall-clock bound asks this question
    and uses the answer for the wall-clock bound alone: a busy host
    takes the clock away, it does not take the evidence away.

    ``None`` means "this host can measure" — the wall-clock bound is
    asserted.  A string means the wall-clock bound retires, and the
    string says why; the case still runs, and the retirement is
    printed rather than left implicit.
    """
    return _host_load.skip_reason()


def _report(lines: List[str], request: Any) -> None:
    """Publish what this case measured.

    The print is this repository's convention for the perf lane
    (``tests/perf/test_framework_fix_perf.py`` publishes its
    measurements the same way).  On its own it would not be enough:
    pytest captures the stdout of a passing case and throws it away, so
    the line would never reach the lane's log — the one place a
    measurement, and above all a *retirement*, is worth having.
    Writing it through the terminal reporter puts it in the log without
    a change to the repository's pytest configuration, which this task
    does not own.
    """
    for line in lines:
        print(line)

    reporter = request.config.pluginmanager.get_plugin("terminalreporter")
    capture = request.config.pluginmanager.get_plugin("capturemanager")
    if reporter is None:
        return
    if capture is None:
        for line in lines:
            reporter.write_line(line)
        return
    # The reporter writes to stdout, which the capture manager owns; the
    # write has to happen with the capture suspended or the line lands
    # in the capture buffer and is thrown away with the passing case.
    with capture.global_and_fixture_disabled():
        for line in lines:
            reporter.write_line(line)


# ---------------------------------------------------------------------------
# 1. The structure — the sweep
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_sweep_without_parked_plans_probes_zero_times():
    """Nothing parked: the sweep never asks the quota endpoint.

    A heartbeat that probes on every tick drags a request to the
    provider endpoint every thirty seconds, forever, on a machine that
    has nothing to revive.  The sweep reads the table *first*, and the
    probe is only sent when the table had rows.

    The probe counts its own calls, so "not called" is an observation
    rather than an inference from the empty result.
    """
    conn = _park_n_plans(0)
    probe = _Probe()
    resumer = _Resumer()

    revived = quota_resume.run_resume_sweep(
        conn=conn,
        probe=probe,
        now=1000.0,
        resume_execution_fn=resumer,
        resume_verification_fn=resumer,
    )

    assert probe.calls == 0, (
        "a sweep with nothing parked asked the quota endpoint %d time(s); "
        "it must ask exactly zero" % probe.calls
    )
    assert revived == []
    assert resumer.plans == []


@pytest.mark.integration
@pytest.mark.parametrize("parked", [1, 10, 100])
def test_sweep_probes_exactly_once_whatever_the_park_size(parked: int):
    """The probe is sent **once per sweep**, not once per parked plan.

    The sweep answers three questions in one go: who is parked, is the
    window open again, and who can be revived.  The second question is
    asked of the provider **once** — the reading covers the whole
    machine — and a sweep that asked it per parked plan would multiply
    the traffic on the heartbeat by the size of the park.

    So the count is pinned at one for every park size: one plan, ten
    plans, a hundred plans.  A sweep that nested the probe inside the
    loop would pass with one plan and fail with a hundred; that is why
    the three sizes are here.
    """
    conn = _park_n_plans(parked)
    probe = _Probe()
    resumer = _Resumer()

    revived = quota_resume.run_resume_sweep(
        conn=conn,
        probe=probe,
        now=1000.0,
        resume_execution_fn=resumer,
        resume_verification_fn=resumer,
    )

    assert probe.calls == 1, (
        "%d parked plans made the sweep ask the quota endpoint %d time(s); "
        "it must ask exactly once, whatever the size of the park"
        % (parked, probe.calls)
    )
    # The revival is bounded by the park: one call per parked plan, and
    # no more — a plan that is revived twice in one sweep would be
    # started twice.
    assert len(resumer.plans) == parked, resumer.plans
    assert len(revived) == parked, revived


@pytest.mark.integration
def test_sweep_over_a_hundred_ticks_probes_once_per_tick_and_honours_the_window():
    """A hundred ticks: one probe each, and the retry window still holds.

    The heartbeat sweeps every thirty seconds.  Two things have to be
    true across a hundred of those ticks:

    * the probe is sent **once per tick** — the sweep reads the parked
      table once and asks the quota endpoint once, whatever the park
      holds;
    * the revival attempts are bounded by the **retry window**
      (:data:`quota_resume.MIN_RETRY_SEC`) — a plan whose revival was
      refused is not retried on the very next tick.  Without the window
      a sweep would be a busy loop: a hundred ticks in thirty seconds
      of wall clock would be a hundred attempts per plan.

    The plans here are *unreadable* — their own record carries no wait
    and no moment, so they carry no deadline of their own and the
    sweep answers them the way it answered every parked plan before the
    wait existed.
    """
    ticks = 100
    conn = _park_n_plans(PARKED_PLANS)
    probe = _Probe()
    resumer = _Resumer()

    now = 1000.0
    for _tick in range(ticks):
        quota_resume.run_resume_sweep(
            conn=conn,
            probe=probe,
            now=now,
            resume_execution_fn=resumer,
            resume_verification_fn=resumer,
        )
        now += 30.0

    assert probe.calls == ticks, (
        "a hundred ticks sent %d probes; each tick must send exactly one"
        % probe.calls
    )
    # The retry window is the bound: a plan may be attempted again once
    # the window has passed, so over ``ticks`` ticks of thirty seconds
    # a plan is attempted at most once per window plus the first one.
    elapsed = 30.0 * (ticks - 1)
    per_plan_ceiling = 1 + int(elapsed // quota_resume.MIN_RETRY_SEC)
    attempts: Dict[str, int] = {}
    for plan_id in resumer.plans:
        attempts[plan_id] = attempts.get(plan_id, 0) + 1
    worst = max(attempts.values()) if attempts else 0
    assert worst <= per_plan_ceiling, (
        "a plan was attempted %d time(s) over %d ticks; the %ds retry "
        "window allows at most %d"
        % (worst, ticks, quota_resume.MIN_RETRY_SEC, per_plan_ceiling)
    )
    # And no tick may attempt a plan more than once — the sweep walks
    # the park once.
    assert len(resumer.plans) <= ticks * PARKED_PLANS, len(resumer.plans)


# ---------------------------------------------------------------------------
# 2. The structure — the verdict ledger
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_worker_reads_the_verdict_ledger_once(tmp_path: Path):
    """The handed-over ledger is read **once**, not once per verdict.

    Two thousand verdicts are read out of the parent's JSON file.  The
    read must happen once: a reader that re-read the file per verdict
    would turn one file read into two thousand, and the cost of the
    round would grow with the square of the history.

    The count is taken by a stand-in around the read itself — the
    wrapper calls the original, so nothing about the behaviour changes.
    """
    plan_dir = Path(tmp_path) / "plan"
    entries = [
        _verdict("VP-%04d" % index, "PASSED", 1 if index % 2 else 2)
        for index in range(LEDGER_VERDICTS)
    ]
    sidecar = _sidecar(plan_dir, entries)

    config = _worker_config(plan_dir, sidecar, resume=True)
    emitter = executor_facts.FactEmitter(
        plan_dir, config.epoch, config.seq_start
    )
    context = verification_worker.WorkerContext(config=config, emitter=emitter)

    counting, reads = _count_reads(sidecar)
    original = Path.read_text
    Path.read_text = counting
    try:
        repo = verification_worker.FactVerifRepo(context)
    finally:
        Path.read_text = original

    assert len(reads) == 1, (
        "the ledger was read %d time(s) for %d verdicts; it must be read "
        "once" % (len(reads), LEDGER_VERDICTS)
    )
    assert len(repo._load_all_verdicts()) == LEDGER_VERDICTS, (
        "the history must hold every handed-over verdict"
    )


# ---------------------------------------------------------------------------
# 3. The structure — the startup reconciliation
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize("plans", [1, 100])
def test_recover_execution_states_reads_each_plan_a_constant_number_of_times(
    plans: int,
    monkeypatch,
    tmp_path: Path,
):
    """The boot scan does the same work per plan whatever the plan count.

    The scan walks the plan directories and asks the execution
    repository about each plan.  The work it does per plan must be
    **constant**: a scan that asked the repository twice per plan, or
    once per plan *pair*, would cost more the more plans a machine
    carries — and the machine that carries the most plans is the one
    that can least afford a slow boot.

    So the number of reads is asserted for one plan and for a hundred,
    and it must be exactly the number of plans in both cases: one read
    per plan, never more.
    """
    repo = _CountingExecutionRepo()
    _install_the_state_machine(monkeypatch, repo)

    plans_dir = _plan_dirs(tmp_path / "plans", plans)

    actions = _recover_execution_states(plans_dir)

    assert len(repo.reads) == plans, (
        "%d plans made the scan read the repository %d time(s); it must "
        "read it exactly once per plan" % (plans, len(repo.reads))
    )
    assert len(set(repo.reads)) == plans, (
        "the scan read the same plan more than once: %r" % repo.reads
    )
    assert len(actions) == plans, actions


# ---------------------------------------------------------------------------
# 4. The budgets — the serial lane, and the one bound that must hold
#    on every machine
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_judgment_shard_build_under_budget(request: Any, tmp_path: Path):
    """Splitting and rendering the incident's round stays under two seconds.

    The round is the one from the incident: 82 results, ~600K
    characters — over the compact layer's budget, so the sharding
    actually splits it.

    What is asserted, on **every** machine:

    * the **batch count** — bounded by what the budget allows, so a
      sharding that cut one entry per batch would be caught;
    * the **size of one shard** — every single prompt fits the compact
      layer's budget on its own.  This is the bound the incident turns
      on: the layer cuts the *middle* out of a prompt that is over the
      budget, and the middle is where the round's failures live.  A
      sharding that packed one shard to the brim and left the rest in
      a second one would still lose them;
    * the **size of the result** — the prompts together do not grow
      with the number of batches.  This is the memory invariant the
      sharding has to keep: an implementation that copied the whole
      round into every batch would produce the same wall clock and a
      prompt set that grew with the batch count, and the model cost
      would go up with it;
    * the **peak allocation** — the sharding does not copy the round.

    And one thing that is asserted only when the host can measure it:
    the **wall clock** — the split and the rendering together stay
    under two seconds.

    Why the wall clock is the only conditional
    ------------------------------------------
    Every other bound here is a property of the *bytes*, not of the
    machine: they hold on a busy host exactly as they hold on an idle
    one.  A busy host takes the clock away — it does not take the
    evidence away — so the deterministic bounds are asserted
    everywhere, and the wall-clock bound alone retires, with the
    measurement and an explicit "not measured" notice in the log.

    The measured numbers are printed either way, so the lane log
    carries the trend even on a run where the budget is not near.
    """
    agent = _orchestrator(tmp_path)
    envelope = _round_envelope()
    input_chars = sum(
        len(str(result.get("actual_result") or ""))
        + len(str(result.get("evidence") or ""))
        for result in envelope["execution_results"]
    )

    tracemalloc.start()
    started = time.perf_counter()
    batches = agent._judgment_batches(envelope)
    elapsed = time.perf_counter() - started
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    prompts = [prompt for prompt, _ids in batches]
    prompt_chars = sum(len(prompt) for prompt in prompts)
    longest_prompt = max((len(prompt) for prompt in prompts), default=0)

    # The clock is the only thing a busy host can take away.  The
    # question is asked once, here, and the answer decides whether the
    # wall-clock bound is asserted — never whether the case runs.
    retired_reason = _wall_clock_retired_reason()

    reported = [
        "[perf] judgment shard build: %d results, %d chars, %d batch(es), "
        "%.1f ms, peak %.2f MB, prompts %d chars, longest shard %d chars"
        % (
            len(envelope["execution_results"]),
            input_chars,
            len(batches),
            elapsed * 1000,
            peak / 1e6,
            prompt_chars,
            longest_prompt,
        )
    ]
    if retired_reason:
        # The retirement is spelled out, with the number that was
        # measured and the reason it was not asserted: a bound that was
        # not measured must not read like a bound that was met.
        reported.append(
            "[perf] judgment shard build wall clock: NOT MEASURED — this "
            "item was not tested (%s); the build itself took %.1f ms"
            % (retired_reason, elapsed * 1000)
        )
    _report(reported, request)

    assert len(batches) > 1, (
        "the round was supposed to be over the budget, so the sharding "
        "had to split it; it came back as %d batch(es)" % len(batches)
    )
    # The batch count is bounded by the budget: one batch per budget's
    # worth of characters, plus one for the remainder.
    budget = int(JUDGMENT_PROMPT_CHAR_BUDGET)
    ceiling = -(-input_chars // budget) + 1
    assert len(batches) <= ceiling, (
        "%d results of %d chars came back as %d batches; the budget of %d "
        "chars allows at most %d" % (len(envelope["execution_results"]),
                                    input_chars, len(batches), budget, ceiling)
    )
    # And every shard fits the budget **on its own**.  The total is
    # allowed to be several budgets — that is the point of the split —
    # but a single prompt over the budget is a prompt the compact
    # layer cuts the middle out of, and the middle is where the
    # round's FAILED entries are.
    assert longest_prompt <= budget, (
        "one of the %d shards is %d characters; the budget of %d is per "
        "shard, and a shard over it is a shard the compact layer cuts "
        "the middle out of"
        % (len(prompts), longest_prompt, budget)
    )
    # The result does not grow with the batch count: the prompts
    # together hold the round **once**, plus the part every prompt
    # repeats (the plan section and the system instruction).  An
    # implementation that copied the whole round into every batch would
    # come back with roughly ``batches × input`` characters here, and
    # the bound is tight enough to say so.
    plan_section_chars = len(
        agent._build_judgment_prompt(envelope, result_blocks=[])
    )
    ceiling_chars = (
        input_chars + len(batches) * plan_section_chars + 100_000
    )
    assert prompt_chars <= ceiling_chars, (
        "the %d prompts hold %d characters for a round of %d (the bound "
        "is %d); the round is being copied per batch"
        % (len(prompts), prompt_chars, input_chars, ceiling_chars)
    )
    # And the peak allocation stays a small multiple of the input.
    assert peak <= (input_chars + 1) * 12, (
        "the peak allocation was %.2f MB for a round of %d chars; the "
        "sharding is copying the round" % (peak / 1e6, input_chars)
    )
    # The wall clock, when this host can measure it.
    if not retired_reason:
        assert elapsed < SHARD_BUDGET_SEC, (
            "sharding and rendering %d results took %.3fs; the budget is "
            "%.1fs" % (len(envelope["execution_results"]), elapsed,
                       SHARD_BUDGET_SEC)
        )


@pytest.mark.perf
def test_sweep_100_parked_plans_under_1s():
    """A sweep of a hundred parked plans stays under a second.

    The sweep is on the heartbeat's path, and the heartbeat runs every
    thirty seconds: a sweep that took a noticeable part of that window
    would slow the whole resumption loop down, and the plans that wait
    for their quota would wait longer than they have to.

    The probe's own time is not counted — it is a stand-in, not a
    provider request — so the number is the sweep's own cost.
    """
    _skip_for_a_busy_host()

    conn = _park_n_plans(PARKED_PLANS)
    probe = _Probe()
    resumer = _Resumer()

    started = time.perf_counter()
    quota_resume.run_resume_sweep(
        conn=conn,
        probe=probe,
        now=1000.0,
        resume_execution_fn=resumer,
        resume_verification_fn=resumer,
    )
    elapsed = time.perf_counter() - started

    print(
        "\n[perf] sweep of %d parked plans: %.1f ms, %d probe(s)"
        % (PARKED_PLANS, elapsed * 1000, probe.calls)
    )

    assert probe.calls == 1, probe.calls
    assert elapsed < SWEEP_BUDGET_SEC, (
        "sweeping %d parked plans took %.3fs; the budget is %.1fs"
        % (PARKED_PLANS, elapsed, SWEEP_BUDGET_SEC)
    )


@pytest.mark.perf
def test_recover_execution_states_100_plans_under_budget(monkeypatch, tmp_path: Path):
    """The boot scan of a hundred plans stays inside its budget.

    The scan runs once, at boot, over every plan the machine carries —
    so it is the last thing that should be slow on a machine with a lot
    of plans.  The budget is a boot-time budget, not a request budget.
    """
    _skip_for_a_busy_host()

    repo = _CountingExecutionRepo()
    _install_the_state_machine(monkeypatch, repo)
    plans_dir = _plan_dirs(tmp_path / "plans", 100)

    started = time.perf_counter()
    _recover_execution_states(plans_dir)
    elapsed = time.perf_counter() - started

    print(
        "\n[perf] startup reconciliation of %d plans: %.1f ms, %d read(s)"
        % (100, elapsed * 1000, len(repo.reads))
    )

    assert len(repo.reads) == 100, len(repo.reads)
    assert elapsed < RECOVER_BUDGET_SEC, (
        "reconciling 100 plans took %.3fs; the budget is %.1fs"
        % (elapsed, RECOVER_BUDGET_SEC)
    )


@pytest.mark.perf
def test_worker_load_2000_verdicts_under_budget(tmp_path: Path):
    """Loading two thousand handed-over verdicts stays inside its budget.

    The worker reads the verdicts the parent handed over before it
    starts judging.  The load happens once, at the start of the round,
    and the budget says how much of the round's own time it may take.
    """
    _skip_for_a_busy_host()

    plan_dir = tmp_path / "plan"
    entries = [
        _verdict("VP-%04d" % index, "PASSED", 1 if index % 2 else 2)
        for index in range(LEDGER_VERDICTS)
    ]
    sidecar = _sidecar(plan_dir, entries)

    config = _worker_config(plan_dir, sidecar, resume=True)
    emitter = executor_facts.FactEmitter(
        plan_dir, config.epoch, config.seq_start
    )
    context = verification_worker.WorkerContext(config=config, emitter=emitter)

    started = time.perf_counter()
    repo = verification_worker.FactVerifRepo(context)
    elapsed = time.perf_counter() - started

    print(
        "\n[perf] worker ledger load: %d verdicts, %.1f ms"
        % (LEDGER_VERDICTS, elapsed * 1000)
    )

    assert len(repo._load_all_verdicts()) == LEDGER_VERDICTS
    assert elapsed < WORKER_BUDGET_SEC, (
        "loading %d verdicts took %.3fs; the budget is %.1fs"
        % (LEDGER_VERDICTS, elapsed, WORKER_BUDGET_SEC)
    )
