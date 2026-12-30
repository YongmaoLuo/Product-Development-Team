"""The verification worker — the child process that runs one round.

Why this file exists
--------------------
The verification round used to run on a ``threading.Thread`` inside the
backend process, and that choice made one question unanswerable:
**"did the verification die, and how?"**

A thread cannot be killed and it has no exit code.  So "the round is
dead" could only be *inferred* — from a heartbeat that stopped, from a
log that stopped growing — and an inference is not a fact.  Worse, the
two inferences were treated as terminal verdicts: a quiet log was
enough to write ``failed`` over a plan whose round was still running.

The fix is a process, not a better guess:

* a child process **can be signalled**, so a wedged round is stopped
  instead of abandoned;
* a child process **has an exit code**, and the parent can read the real
  status with ``waitpid`` / ``Popen.poll()`` — the fact that says how
  the round ended, instead of a guess about it;
* a child process **cannot write the state database**, because it does
  not have one — so the authority over the plan stays in one place.

This module is the child side of that arrangement.  It is a **CLI**:
the parent starts it with :func:`executor_runtime.spawn`, which puts
the plan id, the generation and the token into the environment.  The
worker reads them back, runs the round, and reports what happened.

The one channel out
-------------------
The worker says what happened by **appending fact rows** to the plan's
fact file (``plans/<id>/executor_facts.jsonl``) through
:mod:`executor_facts`.  That is the whole protocol: no broker, no
socket, no second implementation of the state machine.  The parent
reads the rows in order and turns them into state — the authority that
applies a fact is the parent's, never the child's.

What this module deliberately does not do
-----------------------------------------
It does not open the state database, and it does not import the state
stack.  The rule is not "be careful": it is **structural** — this file
imports the standard library and :mod:`executor_facts`, and nothing
else.  A test reads this file's own import statements and fails if one
of them names a state library, so the boundary cannot rot as the
surrounding code moves.

The round's engine is bound *inside* the runner (see
:func:`engine_runner`), and the runner is the only place that knows how
to drive the verification machinery.  The worker shell stays free of
that knowledge, which is what makes the shell testable on its own and
what makes the exit code mean "the round ended" rather than "some
module was imported".

The environment
---------------
============================  ==========================================
``PDT_VERIFICATION_PLAN_ID``  the plan the round belongs to (required)
``PDT_VERIFICATION_EPOCH``    the generation the round belongs to (required)
``PDT_VERIFICATION_TOKEN``    the identity of this generation (required)
``PDT_VERIFICATION_PLAN_DIR`` the plan's directory — where the facts go.
    Optional: when it is absent the directory is derived from the plan
    id (``<plans root>/<plan id>``).
``PDT_VERIFICATION_PROJECT_DIR``  the tree the round verifies
``PDT_VERIFICATION_ROUND``    the round number
``PDT_VERIFICATION_MAX_ROUNDS``   the round budget
``PDT_VERIFICATION_TOOL``     the coding tool to verify with
``PDT_VERIFICATION_AUTO_FIX`` ``1`` — chain rounds; ``0`` — one round
``PDT_VERIFICATION_FORCE``    ``1`` — re-verify what already passed
``PDT_VERIFICATION_RESUME``   ``1`` — pick the round up where it stopped
``PDT_VERIFICATION_RESUME_VERDICTS``  path to the JSON file holding this round's persisted verdicts (resume only)
``PDT_VERIFICATION_RUNNER``   the round runner (see below)
``PDT_VERIFICATION_FACT_SEQ_START``  the sequence number to continue from
============================  ==========================================

The command line
----------------
The environment is the channel the **parent** speaks, because the parent
is the one that spawns the child and it is the one that knows the round's
shape.  The command line is the door a person opens by hand::

    python -m backend.verification_worker --plan-id p1 --epoch 2 --token tok

The three arguments name the same three things the environment names —
the plan, the generation and the generation's identity — and **an
argument wins over the environment**: it is the more specific statement.
The plan's directory is not among them, because it follows from the plan
id (``<plans root>/<plan id>``).

The same entry point is callable in process, without spawning anything:
:func:`run` runs the round on the same state machine, in the same
process, with the same fact file.  One implementation, two ways in — not
two implementations.

Exit codes
----------
``0``
    The round reached a verdict.
``1``
    The round raised.  The failure is in the fact file, not only in the
    log.
``2``
    The worker could not be configured — a missing plan id, a missing
    generation, or a plan directory that is not there.  Nothing was run
    and nothing was written.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional


#: The backend package's own directory.
#:
#: The worker is started two ways: ``python -m verification_worker`` from
#: inside ``backend/`` (the parent does that — the package directory is
#: already on ``sys.path``) and ``python -m backend.verification_worker``
#: from the repository root (an operator does that, and the repository
#: root is what lands on ``sys.path`` there).  The second form cannot
#: see ``executor_facts``, so the directory is added here — derived from
#: this file's own location, so it is the same directory on every
#: machine that checks the tree out.
_BACKEND_DIR = Path(__file__).resolve().parent

if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

#: The repository root — ``backend/``'s parent.
#:
#: Why it is needed at all
#: -----------------------
#: The first form above (``python -m verification_worker`` with
#: ``cwd=backend/``) puts **only** ``backend/`` on ``sys.path``.  Fifteen
#: modules under ``backend/`` import their siblings with the *absolute*
#: ``backend.`` prefix — ``backend/prompts.py`` does it at module level
#: (``from backend.framework.prompts import ...``) and the rest do it
#: lazily inside functions — so with ``backend/`` alone on the path the
#: import raises ``ModuleNotFoundError: No module named 'backend'``.
#: The parent's own command line reaches that line through
#: ``verification_worker`` → ``verification.orchestrator`` → ``prompts``,
#: so the worker died before the round started and its log stayed at zero
#: lines; the parent saw only an exit code.
#:
#: Why it is **appended** and not inserted
#: ---------------------------------------
#: The two directories must both be reachable, but they must not be
#: equally loud.  ``backend/`` is the worker's own flat namespace:
#: ``executor_facts``, ``config_paths``, ``prompts``, ``verification``
#: and the rest are imported as **top-level** names by this file and by
#: everything it drives.  The repository root is added **last**, at the
#: lowest precedence on the path, so:
#:
#: * every top-level name still resolves inside ``backend/`` first — no
#:   module of the same name at the repository root (``scripts``,
#:   ``tools``, ``tests``, …) can shadow one of the worker's own
#:   modules, whichever way the worker was started;
#: * ``import backend.x`` still works, because ``backend`` is a package
#:   under the repository root and nothing earlier on the path answers to
#:   that name;
#: * nothing already on ``sys.path`` — the standard library, the venv's
#:   site-packages — can be shadowed by a stray file at the repository
#:   root, because they all come first.
#:
#: The guard ``not in sys.path`` keeps the second startup form
#: (``python -m backend.verification_worker`` from the repository root,
#: where the root is already ``sys.path[0]``) from growing a duplicate
#: entry and from changing the order that form already had.
_REPO_ROOT = _BACKEND_DIR.parent

if str(_REPO_ROOT) not in sys.path:
    sys.path.append(str(_REPO_ROOT))

from executor_facts import FactEmitter  # noqa: E402 — after the path bootstrap
from config_paths import resolve_plans_dir  # noqa: E402 — after the path bootstrap
from usage_registry import plan_usage_context  # noqa: E402 — after the path bootstrap
# 2026-12-12: the typed "the provider chain ran out of budget" signal.
# It is a leaf module (typing + provider_order), and the worker needs
# it to tell a quota exhaustion from a crash on the way out.
from capacity_wait import QuotaWaitExhausted  # noqa: E402 — after the path bootstrap
# The round **instance** — this round's identity.  A leaf module (pure
# functions over the scope document), imported here so the worker and the
# parent agree on which round a verdict belongs to.
from verification_round_scope import (  # noqa: E402 — after the path bootstrap
    instance_of_verdict,
)


__all__ = [
    "DEFAULT_RUNNER",
    "ENGINE_RUNNER",
    "ENV_AUTO_FIX",
    "ENV_CONFIG_ERROR",
    "ENV_EPOCH",
    "ENV_FORCE",
    "ENV_MAX_ROUNDS",
    "ENV_PLAN_DIR",
    "ENV_PLAN_ID",
    "ENV_PROJECT_DIR",
    "ENV_RESUME",
    "ENV_RESUME_VERDICTS",
    "ENV_ROUND",
    "ENV_ROUND_INSTANCE",
    "ENV_RUNNER",
    "ENV_SEQ_START",
    "ENV_TOKEN",
    "ENV_TOOL",
    "ENV_VP_SCRATCH_ROOT",
    "EXIT_CONFIG_ERROR",
    "EPOCH_UNRESOLVED_ERROR_KIND",
    "EXIT_QUOTA_WAIT",
    "EXIT_ROUND_ERROR",
    "EXIT_ROUND_FINISHED",
    "FACT_COMMAND_TIMED",
    "FACT_EXECUTION_RESULTS",
    "FACT_PROGRESS_UPDATED",
    "FACT_REUSE_JUDGED",
    "FACT_ROUND_FAILED",
    "FACT_ROUND_FINISHED",
    "FACT_ROUND_QUOTA_EXHAUSTED",
    "FACT_ROUND_REPORT",
    "FACT_ROUND_STARTED",
    "FACT_VERDICT_APPENDED",
    "FACT_VP_TIMED",
    "FactVerifRepo",
    "ROUND_RUNNER",
    "SERVICE_PREFLIGHT_ERROR_KIND",
    "WorkerConfig",
    "WorkerConfigError",
    "WorkerContext",
    "cli_argv",
    "engine_runner",
    "ensure_service_ready_for_preflight",
    "epoch_unresolved_error_kind",
    "install_round_service_preflight",
    "main",
    "probe_service_for_preflight",
    "register_runner",
    "reensure_preflight_service",
    "resolve_runner",
    "round_instance_epoch",
    "round_runner",
    "run",
    "run_service_preflight",
    "run_worker",
]


# ---------------------------------------------------------------------------
# The environment the parent writes
# ---------------------------------------------------------------------------

#: The plan the round belongs to.
ENV_PLAN_ID = "PDT_VERIFICATION_PLAN_ID"

#: The generation the round belongs to.  A fact written by a superseded
#: generation is recognisable as stale by it.
ENV_EPOCH = "PDT_VERIFICATION_EPOCH"

#: The identity of this generation.  It travels with the child so a
#: later sweep can find the processes of a generation that outlived the
#: backend that started it.
ENV_TOKEN = "PDT_VERIFICATION_TOKEN"

#: The plan's directory.  The fact file lives in it.
ENV_PLAN_DIR = "PDT_VERIFICATION_PLAN_DIR"

#: The tree the round verifies.
ENV_PROJECT_DIR = "PDT_VERIFICATION_PROJECT_DIR"

#: The round number.
ENV_ROUND = "PDT_VERIFICATION_ROUND"

#: The round **instance** — this round's identity.
#:
#: The round number is not an identity: ``reset_rounds`` puts the counter
#: back to 1, so the same number then names two different rounds.  The
#: instance number is monotonic and survives the reset, so it is what
#: tells "this round" from "the previous one".
ENV_ROUND_INSTANCE = "PDT_VERIFICATION_ROUND_INSTANCE"

#: The round budget.
ENV_MAX_ROUNDS = "PDT_VERIFICATION_MAX_ROUNDS"

#: The coding tool the round verifies with.
ENV_TOOL = "PDT_VERIFICATION_TOOL"

#: Whether the round chains into the next one.
ENV_AUTO_FIX = "PDT_VERIFICATION_AUTO_FIX"

#: Whether the round re-verifies what already passed.
ENV_FORCE = "PDT_VERIFICATION_FORCE"

#: Whether the round picks up where the interrupted one stopped.
ENV_RESUME = "PDT_VERIFICATION_RESUME"

#: The file holding the verdicts this round already persisted before it
#: was interrupted.  Only the parent can read the state database (the
#: worker has no state stack), so on a resume the parent copies this
#: round's verdicts next to the worker's sandbox database and names the
#: file here.  Absent on a fresh round.
ENV_RESUME_VERDICTS = "PDT_VERIFICATION_RESUME_VERDICTS"

#: Which runner drives the round.
ENV_RUNNER = "PDT_VERIFICATION_RUNNER"

#: The sequence number the plan's facts have reached.  The worker
#: continues the history instead of starting a second one.
ENV_SEQ_START = "PDT_VERIFICATION_FACT_SEQ_START"

#: The scratch root this round's verification points build their isolated
#: copies and probe trees in.  The parent creates it (one root per round)
#: and deletes it when the round ends; without it the sub-agent builds
#: directories of its own in /tmp, and those stay there for ever.
ENV_VP_SCRATCH_ROOT = "PDT_VP_SCRATCH_ROOT"

#: The name of the variable that carries the configuration error code.
#: It exists so the constants below can be read as one block.
ENV_CONFIG_ERROR = "PDT_VERIFICATION_CONFIG_ERROR"


# ---------------------------------------------------------------------------
# The facts the worker writes
# ---------------------------------------------------------------------------

#: The round started.  It carries the round number and the generation.
FACT_ROUND_STARTED = "verification_round_started"

#: The round reached a verdict.  It carries the verdict, the stop
#: reason and the repair tasks the round produced.
FACT_ROUND_FINISHED = "verification_round_finished"

#: The round raised.  It carries the error.
FACT_ROUND_FAILED = "verification_round_failed"

#: The round reached a verdict on one verification point.  The verdict
#: is the round's own; the **parent** is the one that applies it to the
#: plan's state.
FACT_VERDICT_APPENDED = "verification_verdict_appended"

#: The round's progress view changed: which verification point it is on,
#: and which ones it has finished, failed or skipped.
FACT_PROGRESS_UPDATED = "verification_progress_updated"

#: The round's execution envelope — the per-verification-point results
#: the round produced.
FACT_EXECUTION_RESULTS = "verification_execution_results"

#: The round's report.  It is what the parent judges the round by: the
#: parent runs the judgment in its own process, against its own
#: database, so the verdict that lands on the plan is the parent's.
FACT_ROUND_REPORT = "verification_round_report"

#: The round stopped because the provider chain ran out of budget.
#:
#: 2026-12-12.  A round that ran out of budget did not crash, and it
#: did not conclude anything about the product — so it is neither
#: ``FACT_ROUND_FINISHED`` nor ``FACT_ROUND_FAILED``.  It is its own
#: fact, and it carries the kind of the wait and how long the window
#: says is coming, so the parent can park the round with the same
#: answer the child had.
FACT_ROUND_QUOTA_EXHAUSTED = "verification_round_quota_exhausted"

#: The round judged its **cross-round reuse** before it dispatched
#: anything: which verification points it takes from the previous round
#: and which ones it runs again, each with a normalised reason.
#:
#: 2026-12-22.  The judgement itself is the framework's — no model is
#: asked — but until it was said out loud the operator could only see
#: "how many verdicts are there".  This fact carries the judgement, so
#: the parent can put it in the database while the round is still
#: running and the card can say *why* a point ran again.
FACT_REUSE_JUDGED = "verification_reuse_judged"

#: One verification **command** finished, and this is how long it took.
#:
#: 2026-12-29.  The round's cost was never observable per command: the
#: facts said a round happened, not what inside it was slow.  So the
#: elapsed time of every command the framework runs is written here —
#: the exit code it produced, whether it ran out of budget, which
#: attempt of the budget ladder it was, and the tree it ran against.
#: The number is an **observation**, never a judgement: the parent's
#: dispatch tolerates unknown kinds, so these facts advance the
#: sequence and change no state.
FACT_COMMAND_TIMED = "command_timed"

#: One verification **point** reached its conclusion, and this is how
#: long it took.
#:
#: The same observation one level up: the point's own elapsed time,
#: the status it concluded with, and how many commands it ran.  It is
#: what makes a slow point attributable to a slow command rather than
#: to the point's own overhead.
FACT_VP_TIMED = "vp_timed"


# ---------------------------------------------------------------------------
# The exit codes
# ---------------------------------------------------------------------------

#: The round reached a verdict.
EXIT_ROUND_FINISHED = 0

#: The round raised.
EXIT_ROUND_ERROR = 1

#: The worker could not be configured; nothing ran and nothing was
#: written.
EXIT_CONFIG_ERROR = 2

#: The round stopped because the provider chain ran out of budget.
#:
#: 2026-12-12.  This is a **dedicated** exit code, and it has to be
#: one: the round's ending crosses a process boundary here, and the
#: only thing the parent gets by default is the exit status.  With
#: the generic ``EXIT_ROUND_ERROR`` the parent cannot tell "the round
#: crashed" from "the providers ran dry" — and it answers the second
#: one by writing a crash verdict, which is what turned a five-hour
#: quota window into a failed plan.
#:
#: The kind of the wait and its length ride along on the fact
#: (:data:`FACT_ROUND_QUOTA_EXHAUSTED`); this code says THAT it was a
#: quota exhaustion.
EXIT_QUOTA_WAIT = 3

#: The round was **written off** before it could run.
#:
#: 2026-12-30 (the kill-leftovers incident).  The watchdog judges a round
#: dead by writing a durable mark into the plan directory (see
#: :mod:`zombie_rounds`): the round may not take the plan back and it may
#: not write an ending for it.  A worker that starts after that mark is
#: written spends the plan's money on a round the plan has moved past —
#: in the incident the round was judged dead at 12:09:31 and its worker
#: started at 12:10:43 with the very token that had been invalidated, and
#: ran for seventeen minutes.
#:
#: So the worker **looks before it starts**, and when the mark is there it
#: leaves at once: no verification point runs, no fact is written, and no
#: ending is offered.  The exit code says which of the two happened, so
#: the parent can tell "the round crashed" from "the round was over".
EXIT_ROUND_INVALIDATED = 4


#: The runner that drives the round with the repository's own engine.
ENGINE_RUNNER = "engine"

#: The runner that runs the round **without** judging it.
#:
#: The measurement and the judgment are two different jobs, and they
#: belong to two different processes: the measurement is the round's
#: work (it runs the verification points), and the judgment is the
#: chain's work (it decides whether the plan repairs and re-runs).  A
#: parent that drives a chain needs the measurement from the child and
#: keeps the judgment itself — so this runner runs the verification
#: points and reports what it measured, and nothing more.
ROUND_RUNNER = "round"

#: The runner used when the environment names none.
DEFAULT_RUNNER = ENGINE_RUNNER


class WorkerConfigError(ValueError):
    """The worker was asked to run without enough to run with.

    A configuration error is not a round failure: nothing was verified
    and nothing was written, so the caller has to be told the two
    apart — which is why this is its own exception and its own exit
    code.
    """


# ---------------------------------------------------------------------------
# The configuration
# ---------------------------------------------------------------------------


def _as_bool(value: Any, default: bool = False) -> bool:
    """Read a flag out of an environment value.

    ``1`` / ``true`` / ``yes`` / ``on`` are true; everything else that is
    not empty is false.  An empty value means "the parent did not say",
    which is the default.
    """
    if value is None:
        return default
    text = str(value).strip().lower()
    if not text:
        return default
    return text in ("1", "true", "yes", "on")


def _as_int(value: Any, default: int = 0) -> int:
    """Read an integer out of an environment value."""
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    """Read a number out of a value."""
    if value is None or str(value).strip() == "":
        return default
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_exit_code(value: Any) -> Optional[int]:
    """The exit code a command produced, or ``None`` when it produced none.

    ``None`` is not "zero": a command that was killed before it could
    report, or one that never started, has **no** exit code, and
    recording zero for it would claim the command succeeded.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class WorkerConfig:
    """What the parent told the worker to do.

    Attributes:
        plan_id: The plan the round belongs to.
        epoch: The generation the round belongs to.
        token: The identity of this generation.
        plan_dir: The plan's directory — where the facts go.
        project_dir: The tree the round verifies.
        round: The round number.
        round_instance: The round **instance** — this round's identity.
            The round number is not an identity (the counter can be reset
            back to 1, so the same number names two different rounds); the
            instance number is monotonic and says which round is "this
            one" and which is "the previous one".  ``0`` = the parent did
            not say — then the worker cannot tell the two apart and keeps
            the round-numbered view.
        max_rounds: The round budget.
        tool: The coding tool the round verifies with.
        auto_fix: Whether the round chains into the next one.
        force: Whether the round re-verifies what already passed.
        resume: Whether the round picks up where the last one stopped.
        runner: The name of the runner that drives the round.
        seq_start: The sequence number the plan's facts have reached.
        resume_verdicts: Path to the JSON file with this round's persisted
            verdicts (resume only; ``None`` on a fresh round).
    """

    plan_id: str
    epoch: int
    token: str
    plan_dir: Path
    project_dir: Optional[Path] = None
    round: int = 1
    round_instance: int = 0
    max_rounds: int = 0
    tool: Optional[str] = None
    auto_fix: bool = True
    force: bool = False
    resume: bool = False
    runner: str = DEFAULT_RUNNER
    seq_start: int = 0
    resume_verdicts: Optional[Path] = None

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "WorkerConfig":
        """Read the configuration out of the environment.

        The plan id and the generation are required: a fact that cannot
        be attributed to a plan, or that cannot be told from a
        superseded generation, is not a fact the parent can apply.  The
        plan's **directory** is not required — when the environment does
        not name one, it is derived from the plan id
        (``<plans root>/<plan id>``), so the entry point can be driven
        by hand with nothing but ``--plan-id`` / ``--epoch`` / ``--token``.

        Raises:
            WorkerConfigError: If the plan id, the generation or the
                token is missing — the three things without which a
                round cannot be attributed to a plan or to a
                generation.  It is also raised when the environment
                names a plan directory that is not there.
        """
        source = os.environ if env is None else env

        plan_id = str(source.get(ENV_PLAN_ID, "") or "").strip()
        if not plan_id:
            raise WorkerConfigError(
                "%s is missing: a round that belongs to no plan cannot "
                "be attributed to anything" % (ENV_PLAN_ID,)
            )

        raw_epoch = str(source.get(ENV_EPOCH, "") or "").strip()
        if not raw_epoch:
            raise WorkerConfigError(
                "%s is missing: a round that belongs to no generation "
                "cannot be told from a superseded one" % (ENV_EPOCH,)
            )
        try:
            epoch = int(raw_epoch)
        except ValueError as exc:
            raise WorkerConfigError(
                "%s must be an integer, got %r" % (ENV_EPOCH, raw_epoch)
            ) from exc

        token = str(source.get(ENV_TOKEN, "") or "").strip()
        if not token:
            raise WorkerConfigError(
                "%s is missing: the generation's identity is what ties a "
                "fact to the round that wrote it" % (ENV_TOKEN,)
            )

        raw_plan_dir = str(source.get(ENV_PLAN_DIR, "") or "").strip()
        if raw_plan_dir:
            plan_dir = Path(raw_plan_dir)
            if not plan_dir.is_dir():
                raise WorkerConfigError(
                    "%s is not a directory: %s" % (ENV_PLAN_DIR, plan_dir)
                )
        else:
            # The parent names the plan's directory when it spawns the
            # child, because the parent is the one that knows where the
            # plan lives.  A worker started by hand has no parent to ask,
            # so the directory is **derived from the plan id**: the facts
            # belong to a plan, and a plan's artefacts live in
            # ``<plans root>/<plan id>``.  The plans root is resolved
            # through :func:`config_paths.resolve_plans_dir`, so the
            # ``PDT_PLANS_DIR`` override is honoured the same way it is
            # everywhere else in the backend.
            plan_dir = resolve_plans_dir() / plan_id

        raw_project_dir = str(source.get(ENV_PROJECT_DIR, "") or "").strip()
        project_dir = Path(raw_project_dir) if raw_project_dir else None

        raw_resume_verdicts = str(
            source.get(ENV_RESUME_VERDICTS, "") or ""
        ).strip()
        resume_verdicts = (
            Path(raw_resume_verdicts) if raw_resume_verdicts else None
        )

        return cls(
            plan_id=plan_id,
            epoch=epoch,
            token=token,
            plan_dir=plan_dir,
            project_dir=project_dir,
            round=_as_int(source.get(ENV_ROUND), 1),
            round_instance=_as_int(source.get(ENV_ROUND_INSTANCE), 0),
            max_rounds=_as_int(source.get(ENV_MAX_ROUNDS), 0),
            tool=(str(source.get(ENV_TOOL, "") or "").strip() or None),
            auto_fix=_as_bool(source.get(ENV_AUTO_FIX), True),
            force=_as_bool(source.get(ENV_FORCE), False),
            resume=_as_bool(source.get(ENV_RESUME), False),
            runner=(
                str(source.get(ENV_RUNNER, "") or "").strip() or DEFAULT_RUNNER
            ),
            seq_start=_as_int(source.get(ENV_SEQ_START), 0),
            resume_verdicts=resume_verdicts,
        )


# ---------------------------------------------------------------------------
# The context the runner is handed
# ---------------------------------------------------------------------------


@dataclass
class WorkerContext:
    """What a runner is given: the configuration and the way to speak.

    Attributes:
        config: The configuration the parent wrote.
        emitter: The fact emitter the runner's facts go through.
    """

    config: WorkerConfig
    emitter: FactEmitter
    #: The facts the runner emitted, in order.  Kept so a caller can
    #: read the round's own account of itself without re-reading the
    #: file.
    emitted: list = field(default_factory=list)

    def emit(self, kind: str, **fields: Any) -> int:
        """Append one fact and return the sequence number it got."""
        seq = self.emitter.emit(dict(kind=str(kind), **fields))
        self.emitted.append({"kind": str(kind), "seq": seq, **fields})
        return seq


# ---------------------------------------------------------------------------
# The repository the worker hands to the engine
# ---------------------------------------------------------------------------


class FactVerifRepo:
    """The state repository the engine writes through: facts, not rows.

    The engine writes three things into the plan's state: a verdict per
    verification point, the progress view, and the execution envelope.
    None of them is the worker's to write — the database belongs to the
    parent, and the parent is the authority.  So the engine is handed
    **this** instead: the same five methods, and every write becomes a
    fact the parent applies.

    The two reads answer from what this round has produced so far.  A
    round judging its own verification points needs to see the verdicts
    it has already reached; the history of the rounds before it is the
    parent's business, and the parent is the one that judges the round.

    Since 2026-12-20 the round's own view and the **cross-round history**
    are two separate things, and they are never mixed:

    * the **current-round view** (:meth:`_load_resume_verdicts` /
      ``summary()["verdicts"]``) — what this round has already concluded.
      An older round's verdict says nothing about this one, so it never
      enters this view: a PASSED from another round must not become this
      round's "already verified".
    * the **cross-round history** (:meth:`_load_all_verdicts` /
      ``summary()["all_verdicts"]``) — every verdict the parent handed
      over, each keeping the round it was reached in.  The executor
      buckets the history by that stamp, and the reuse judgement reads
      the previous round's bucket out of it.  A stamp rewritten here would
      make the previous round's conclusion look like this round's own.

    Since 2026-12-21 the history reaches a **fresh** round too: a round
    that is not a resume has concluded nothing itself, but the earlier
    rounds' conclusions are exactly what the cross-round reuse judgement
    reads.  A fresh round's *own* view stays empty — it has skipped
    nothing yet.
    """

    def __init__(self, context: "WorkerContext") -> None:
        self._context = context
        self._history: List[Dict[str, Any]] = self._load_all_verdicts()
        self._verdicts: List[Dict[str, Any]] = self._load_resume_verdicts()
        self._progress: Dict[str, Any] = {}
        self._results: Optional[Dict[str, Any]] = None
        self._reuse: Optional[Dict[str, Any]] = None

    def _read_resume_verdict_entries(self) -> List[Dict[str, Any]]:
        """The verdicts the parent handed over — the well-formed ones.

        The parent has copied the persisted verdicts out of the state
        database's ``plan_verification.verdicts`` into a JSON file and
        named it in :data:`ENV_RESUME_VERDICTS`; reading it here is what
        lets the executor see the conclusions the earlier rounds reached
        (and, on a resume, what the interrupted worker process already
        decided).

        2026-12-21（缺陷 2）：读它**不再**看 ``resume`` 标志。一轮不是续跑
        时它自己还没结论，但**更早几轮**的结论必须到达它 —— 跨轮复用的判据
        读的就是那一份；读不到，复用永远是 0。

        An entry that is not a dict, or that carries no readable round, is
        **skipped**: a broken handover must not take the round down, and
        the round then sees less history — the safe direction.  A missing
        or unreadable file means "nothing was handed over"; the round then
        runs its verification points from scratch, which is the safe
        direction too.

        The entries come back as copies, and their ``round`` stamp is
        kept exactly as it was written: the stamp is what tells the rounds
        apart, and rewriting it here would lose that.
        """
        config = self._context.config
        if config.resume_verdicts is None:
            return []
        try:
            raw = json.loads(
                Path(config.resume_verdicts).read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            return []
        if isinstance(raw, dict):
            raw = list(raw.values())
        if not isinstance(raw, list):
            return []
        entries: List[Dict[str, Any]] = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            try:
                int(entry.get("round"))
            except (TypeError, ValueError):
                continue
            entries.append(dict(entry))
        return entries

    def _load_all_verdicts(self) -> List[Dict[str, Any]]:
        """**Every** verdict the parent handed over, each with its round.

        This is the cross-round history: the conclusions of the rounds
        before this one, next to this round's own handed-over verdicts,
        each stamped with the round it was reached in.  Nothing is
        filtered out here and no stamp is rewritten — the executor buckets
        the history by that stamp, so a history that lost it could not be
        told apart from this round's own conclusions.

        2026-12-21（缺陷 2）：一轮**不是**续跑时它也**有**历史 —— 更早几轮
        的结论正是跨轮复用的输入。没有它，复用永远是 0。
        """
        return self._read_resume_verdict_entries()

    def _load_resume_verdicts(
        self, round_no: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """**This round's** view of the verdicts that were handed over.

        A fresh round (``resume=False``) starts from an empty table: it has
        concluded nothing yet, so there is nothing of its own to resume
        from.  On a resume the parent has copied this round's verdicts out
        of the state database's ``plan_verification.verdicts`` into a JSON
        file and named it in :data:`ENV_RESUME_VERDICTS`; reading it here
        is what lets the executor's own hydration see the verdicts the
        previous worker process produced before it was interrupted.

        The view is filtered to the round **instance** — this round's
        identity.  Filtering by the round *number* is what let an earlier
        cycle's conclusion at the same number pose as this round's own:
        the counter can be reset back to 1, so "round 3" then names two
        different rounds, and the older one's PASSED made the verification
        point look already answered — so it was never dispatched.

        When the parent did not say which instance this is (``0``), the
        round-numbered view is the only one there is — the pre-instance
        contract.

        The loaded verdicts are **not** emitted as facts: they are history
        the parent already holds, not something this worker just decided.

        The other rounds' verdicts are not thrown away: they are the
        cross-round history (:meth:`_load_all_verdicts`), and mixing them
        into this view would let an older round's PASSED speak for this
        round.
        """
        if not self._context.config.resume:
            # 一轮不是续跑：它自己的结论表从空开始。
            return []
        wanted_instance = int(self._context.config.round_instance or 0)
        wanted_round = int(
            self._context.config.round if round_no is None else round_no
        )
        loaded: List[Dict[str, Any]] = []
        for entry in self._history:
            if wanted_instance > 0:
                instance = instance_of_verdict(entry)
                if instance != wanted_instance:
                    continue
            else:
                try:
                    entry_round = int(entry.get("round"))
                except (TypeError, ValueError):
                    continue
                if entry_round != wanted_round:
                    continue
            loaded.append(dict(entry))
        return loaded

    # -- the repository's surface ------------------------------------

    def append_verdict(self, plan_id: str, verdict: Dict[str, Any]) -> None:
        """Record one verdict as a fact."""
        payload = dict(verdict or {})
        self._verdicts.append(payload)
        self._context.emit(
            FACT_VERDICT_APPENDED,
            plan_id=str(plan_id),
            verdict=payload,
        )

    def update_progress_state(
        self,
        plan_id: str,
        current_vp: Any,
        completed_vps: Any,
        failed_vps: Any,
        skipped_vps: Any,
    ) -> None:
        """Record the round's progress view as a fact."""
        payload = {
            "current_vp": current_vp,
            "completed_vps": list(completed_vps or []),
            "failed_vps": list(failed_vps or []),
            "skipped_vps": list(skipped_vps or []),
        }
        self._progress = payload
        self._context.emit(
            FACT_PROGRESS_UPDATED, plan_id=str(plan_id), progress=payload,
        )

    def save_execution_results(
        self, plan_id: str, execution_results: Dict[str, Any]
    ) -> None:
        """Record the round's execution envelope as a fact."""
        payload = dict(execution_results or {})
        self._results = payload
        self._context.emit(
            FACT_EXECUTION_RESULTS, plan_id=str(plan_id), results=payload,
        )

    def update_reuse_state(self, plan_id: str, reuse: Dict[str, Any]) -> None:
        """Record the round's cross-round reuse judgement as a fact.

        The judgement is the framework's own — the executor computes it
        from the round scope, no model is asked — but the child cannot
        write the database, so it says it and the **parent** applies it.
        That is what makes the judgement visible *while* the round runs
        rather than after it ends.

        The payload's shape is fixed: ``round`` / ``prev_round`` /
        ``counts`` / ``reused`` / ``decisions``.  It is kept out of
        ``summary()`` on purpose: that method answers "what this round
        knows about itself", and the reuse judgement is a **judgement**
        about the round, not a piece of the round's own state.
        """
        payload = dict(reuse or {})
        self._reuse = payload
        self._context.emit(
            FACT_REUSE_JUDGED, plan_id=str(plan_id), reuse=payload,
        )

    # -- the timing observations ------------------------------------
    #
    # How long a command took, and how long a verification point
    # took, are facts about the round — and they are facts the parent
    # does not apply: the parent's dispatch tolerates unknown kinds, so
    # these two advance the sequence number and change no state.  They
    # are written **here**, through the one emitter that owns
    # ``epoch``/``seq``, because a second writer would be a second
    # numbering of the same history.
    #
    # The field contract lives with the writer, not with the caller:
    # the caller says what it observed, and this method says what a
    # timing fact looks like.  A duration is never negative, an exit
    # code that was never produced is ``None`` (not ``0`` — "the
    # command did not finish" and "the command succeeded" are two
    # different observations), and a timeout is a flag.

    def record_command_timing(
        self,
        *,
        vp_id: str,
        round: Any,
        round_instance: Any,
        command_index: int,
        command: str,
        duration_ms: int,
        exit_code: Optional[int],
        timed_out: bool,
        attempt: int,
        budget_sec: Any,
        tree_sha: str,
    ) -> int:
        """Record one command's elapsed time as a fact."""
        return self._context.emit(
            FACT_COMMAND_TIMED,
            vp_id=str(vp_id),
            round=_as_int(round, 0),
            round_instance=_as_int(round_instance, 0),
            command_index=max(0, _as_int(command_index, 0)),
            command=str(command),
            duration_ms=max(0, _as_int(duration_ms, 0)),
            exit_code=_as_exit_code(exit_code),
            timed_out=bool(timed_out),
            attempt=max(1, _as_int(attempt, 1)),
            budget_sec=_as_float(budget_sec, 0.0),
            tree_sha=str(tree_sha),
        )

    def record_vp_timing(
        self,
        *,
        vp_id: str,
        round: Any,
        round_instance: Any,
        duration_ms: int,
        status: str,
        command_count: int,
        tree_sha: str,
    ) -> int:
        """Record one verification point's elapsed time as a fact."""
        return self._context.emit(
            FACT_VP_TIMED,
            vp_id=str(vp_id),
            round=_as_int(round, 0),
            round_instance=_as_int(round_instance, 0),
            duration_ms=max(0, _as_int(duration_ms, 0)),
            status=str(status),
            command_count=max(0, _as_int(command_count, 0)),
            tree_sha=str(tree_sha),
        )

    def summary(self, plan_id: str) -> Dict[str, Any]:
        """What this round knows about itself.

        ``verdicts`` is **this round's** view of the handed-over verdicts
        (plus the ones this round has reached since); ``all_verdicts``
        is the **handed-over** history — every round's verdicts, each
        keeping the round it was reached in.  The two are separate on
        purpose: the first is what this round may skip, the second is
        what the reuse judgement reads.
        """
        return {
            "round": int(self._context.config.round),
            "verdicts": list(self._verdicts),
            "all_verdicts": list(self._history),
            "progress_state": dict(self._progress),
            "runtime_state": {"pending_vps": []},
            "executor_state": {},
        }

    def current(self, plan_id: str) -> Dict[str, Any]:
        """The round this worker is running."""
        return {
            "plan_id": str(plan_id),
            "round": int(self._context.config.round),
            "max_rounds": int(self._context.config.max_rounds),
            "status": "running",
            "verification_status": "running",
        }


# ---------------------------------------------------------------------------
# The round's service preflight
# ---------------------------------------------------------------------------
#
# The gate asks one question — "may this round dispatch its verification
# points at all?" — and it has to be asked **inside** the round: the
# services come up inside the round, and the round is what knows whether
# the thing answering its address is the round's own.
#
# So the gate lives here, in the module both processes can import: the
# parent installs it on the agent it built (the in-process round), and
# the child installs it on the agent it built (the delegated round).  One
# implementation, two callers — two gates that ask the question
# differently are two gates that can disagree, and the 2026-10-26 round
# dispatched twelve verification points at a service its own gate had
# already refused.
#
# Nothing here touches the state stack: the gate asks the **agent** — the
# agent owns the addresses, the declarations and the instance behind
# them — and the agent's own methods do the asking.

#: Why the round was blocked.
#:
#: The word is the agent's own: the loop recognises the blocked round by
#: the same word the agent stopped it with.  A near-miss spelling would
#: leave the round unrecognised — and an unrecognised blocked round
#: reads as "the round produced no result", which sends the repair chain
#: after a product nobody ever looked at.
SERVICE_PREFLIGHT_ERROR_KIND = "service_preflight_failed"

logger = logging.getLogger("verification.preflight")

#: The worker's own logger.  The preflight's logger above belongs to
#: the preflight; the worker's own story — a round that was written off
#: before it could run, a tree it collected on the way out — is the
#: worker's to tell.
worker_logger = logging.getLogger("verification.worker")


def _plan_event_logger(agent: Any):
    """The plan's own structured event log, or ``None``.

    The same logger the rest of the verification path writes to — the
    plan's ``execution.log``, the log the operator already reads for this
    plan.  The **agent** owns it: the agent already holds the plan's
    event logger, and asking the agent for it keeps the child shell free
    of an import edge into the plan's logging stack.  A deferred edge
    into a first-party module is a seam, and a seam has to be written
    down before it is taken — the shell's seams are the engine and the
    tool, and nothing else.

    ``None`` is a supported answer and means "exactly what happens
    without it": the gate still answers, it just does not announce.
    """
    return getattr(agent, "logger", None)


def install_round_service_preflight(
    orchestrator: Any, plan_id: str, plan_dir: Any,
) -> bool:
    """Give the round its service preflight.

    The agent owns the round's services; the round owns the question
    "may this round dispatch its verification points at all?".  The
    agent calls the hook right after it has brought the services up, and
    before the first verification point is dispatched.

    Returns ``True`` when the hook was installed.  A round whose
    orchestrator carries no agent runs without a preflight: the gate is
    a safety net, not a prerequisite, and a legacy path must not stop
    verifying because of it.
    """
    agent = getattr(orchestrator, "verification_agent", None)
    setter = getattr(agent, "set_round_service_preflight", None)
    if setter is None:
        return False
    try:
        setter(lambda: run_service_preflight(agent, plan_id, plan_dir))
    except Exception:  # noqa: BLE001 — a round without a gate still runs
        return False
    return True


def run_service_preflight(
    agent: Any, plan_id: str, plan_dir: Any,
) -> Optional[Dict[str, Any]]:
    """Ask whether the round's services may be used at all.

    Every service the round is bound to is looked at three times over:

      1. a TCP connection to the port — is anything serving there;
      2. the health URL, asked **with the request guard's header**, so
         the probe travels the same road a verification point's request
         travels;
      3. the ``instance`` block the service publishes about itself,
         compared with the identity the round recorded when it started
         it — is the thing answering the round's own instance.

    A service that fails any of the three is re-ensured **once** and
    looked at again: a service that died after the round started it
    can come back.  A service that is still not there after that ends
    the round — the return value is the failure record the round is
    blocked with, naming the service, the port, the process and the
    reason.

    ``plan_dir`` stays in the signature because the callers own the
    round's directory, but the preflight does not need it: the plan's
    own event log is the **agent's**, and the agent is asked for it.
    """
    try:
        targets = agent.service_preflight_targets()
    except Exception as exc:  # noqa: BLE001 — a round that cannot read
        # its own services cannot establish that they are usable.
        return {
            "service": "",
            "port": 0,
            "pid": None,
            "error_kind": "preflight_error",
            "detail": (
                "the round could not read its own services: "
                f"{type(exc).__name__}: {exc}"
            ),
        }

    for target in targets:
        failure = probe_service_for_preflight(agent, target)
        if failure is None:
            continue
        if not failure.pop("start_attempted", False):
            # The service was reachable but not usable — the round's
            # one re-ensure is spent here.  When the **port** was dead,
            # the shared precondition has already spent it: it is the
            # one that brings a service back, and it asked the same
            # question this gate asks.
            outcome = reensure_preflight_service(agent, target)
            if not outcome.get("restored"):
                failure["detail"] = (
                    f"{failure['detail']}; the re-ensure did not bring the "
                    f"service back ({outcome.get('detail') or 'no detail'})"
                )
                return failure
            # The service may have **moved**: a re-ensure that could not
            # place the service on its old port puts it somewhere else, so
            # the round asks the agent again where the service is.
            try:
                fresh = agent.service_preflight_targets()
            except Exception as exc:  # noqa: BLE001 — defensive
                fresh = []
                failure["detail"] = (
                    f"{failure['detail']}; the round could not re-read its "
                    f"services after the re-ensure: {exc}"
                )
            moved = next(
                (
                    t for t in fresh
                    if str(t.get("service")) == str(target.get("service"))
                ),
                None,
            )
            if moved is not None:
                failure = probe_service_for_preflight(agent, moved)
                if failure is None:
                    continue
        failure["detail"] = (
            f"{failure['detail']}; the service is still not usable after "
            f"the re-ensure"
        )
        return failure

    # 2026-10-26: the round's services are usable — but is the round
    # asking the **instance** it thinks it is asking?
    #
    # On 2026-10-26 a verification point was refused a connection on port
    # 64469 at 02:25:01, and the round could not say whether the refusal
    # was about the product or about a service that had been replaced
    # behind its back.  The criterion the round was verifying was never
    # looked at, because the round never learned who was answering it.
    #
    # So the round names the instance before it dispatches anything: the
    # **epoch** — the pid and the boot id of the process serving the
    # round's own address.  A round that talks to no service has no
    # instance to name, so there is nothing to enforce.  A round that
    # talks to a service and cannot name the instance behind it would be
    # reading somebody else's data, so it dispatches nothing.
    if targets:
        epoch = round_instance_epoch(agent)
        if epoch is not None and not epoch:
            return {
                "service": "",
                "port": 0,
                "pid": None,
                "error_kind": epoch_unresolved_error_kind(),
                "detail": (
                    "the round could not name the instance serving its "
                    "address, so it cannot say whose answers it would be "
                    "reading; the round dispatched nothing"
                ),
                "start_attempted": False,
            }

    try:
        plan_logger = _plan_event_logger(agent)
        if plan_logger is not None:
            plan_logger.info(
                "service_preflight",
                f"the round's services are usable: {len(targets)} checked",
                data={"plan_id": plan_id, "services": len(targets)},
            )
    except Exception:  # noqa: BLE001 — logging must never break a round
        logger.info(
            "service_preflight: the round's services are usable: %d checked",
            len(targets),
        )
    return None


#: The error kind a round blocked by an unnamed instance carries.
#:
#: The word is the agent's own — ``verification_agent.
#: EPOCH_UNRESOLVED_ERROR_KIND`` — and it is the same word.  The worker
#: does not import the agent to ask for it: a deferred edge into the
#: agent would make the child shell depend on the engine it exists to
#: stay clear of, and a seam has to be written down before it is taken.
#: A test says the two agree.
EPOCH_UNRESOLVED_ERROR_KIND = "instance_epoch_unresolved"


def epoch_unresolved_error_kind() -> str:
    """The error kind a round blocked by an unnamed instance carries."""
    return EPOCH_UNRESOLVED_ERROR_KIND


def round_instance_epoch(agent: Any) -> Optional[Dict[str, Any]]:
    """The instance the round is asking — named by the agent.

    The agent owns the addresses, so it owns the answer to "who is
    serving them".  The epoch is read over ``/health/data`` — the same
    road a verification point's request travels — so the round's idea of
    who is answering is the service's own statement about itself.

    Returns:
        ``None`` — the agent knows nothing about epochs (a legacy
        orchestrator): the round runs the way it has always run, and
        nothing is enforced.
        ``{}`` — the agent knows about epochs and **could not name the
        instance**: an answer nobody can attribute says nothing about
        the product, so the round must not dispatch.
        A dict — the named instance.
    """
    establish = getattr(agent, "round_instance_epoch", None)
    if not callable(establish):
        establish = getattr(agent, "establish_instance_epoch", None)
    if not callable(establish):
        # A round whose agent does not know about epochs (a legacy
        # orchestrator) is a round that has always run the way it always
        # ran.
        return None
    try:
        epoch = establish()
    except Exception as exc:  # noqa: BLE001 - a broken reader blocks
        logger.warning(
            "[verification_preflight] could not read the round's instance "
            "epoch: %s", exc,
        )
        return {}
    return dict(epoch) if isinstance(epoch, dict) else {}


def ensure_service_ready_for_preflight(
    agent: Any, target: Dict[str, Any],
) -> Dict[str, Any]:
    """Ask the round's **one** precondition about a preflight target.

    The target names the service and the port; the agent knows the
    declaration.  The agent's own method is used, so the start goes
    through the round's adoption gates — the address the round's
    verification points are dispatched to follows the binding, so a
    service that came back on another port is reached **there**.

    This is the same function the per-verification-point gate uses
    (see ``verification_agent.Orchestrator.ensure_vp_services_ready``).
    Two gates that ask the question differently are two gates that can
    disagree, and the 2026-10-26 round dispatched twelve verification
    points at a service its own gate had already refused.
    """
    service = str(target.get("service") or "")
    try:
        port = int(target.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    declaration = None
    getter = getattr(agent, "service_declaration", None)
    if callable(getter):
        try:
            declaration = getter(service)
        except Exception:  # noqa: BLE001 — defensive
            declaration = None
    if declaration is None:
        return {
            "ready": False,
            "error_kind": "no_declaration",
            "detail": f"the round has no declaration for service {service!r}",
            "start_attempted": False,
        }
    try:
        outcome = agent.ensure_service_ready(declaration)
    except Exception as exc:  # noqa: BLE001 — a broken gate blocks
        return {
            "ready": False,
            "error_kind": "preflight_error",
            "detail": (
                "the round's service precondition raised: "
                f"{type(exc).__name__}: {exc}"
            ),
            "start_attempted": False,
        }
    if not isinstance(outcome, dict):
        return {
            "ready": False,
            "error_kind": "preflight_error",
            "detail": "the round's service precondition returned no result",
            "start_attempted": False,
        }
    return outcome


def probe_service_for_preflight(
    agent: Any, target: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Look at one service; return the failure, or ``None`` when it is usable.

    The readiness question — is the service actually serving? — is asked
    by the **one** precondition every verification path shares
    (:func:`verification_agent.ensure_service_ready`): the same port
    probe, the same start attempt and the same HTTP self-check.

    What is left here is the question only the **round** can answer:
    is the instance answering the round's own?
    """
    service = str(target.get("service") or "")
    try:
        port = int(target.get("port") or 0)
    except (TypeError, ValueError):
        port = 0
    pid = target.get("pid")
    if not port:
        return {
            "service": service,
            "port": 0,
            "pid": pid,
            "error_kind": "tcp_connect_failed",
            "detail": f"the round has no address for the service {service!r}",
            "start_attempted": False,
        }
    outcome = ensure_service_ready_for_preflight(agent, target)
    if not outcome.get("ready"):
        return {
            "service": service,
            "port": port,
            "pid": pid,
            "error_kind": str(
                outcome.get("error_kind") or "tcp_connect_failed"
            ),
            "detail": str(outcome.get("detail") or ""),
            "start_attempted": bool(outcome.get("start_attempted")),
        }
    observed = agent.probe_service_instance(port)
    mismatch = agent.service_identity_mismatch(
        service, port, observed=observed,
    )
    if mismatch is None:
        return None
    reasons = mismatch.get("reasons") or []
    return {
        "service": service,
        "port": port,
        "pid": pid,
        "error_kind": "identity_mismatch",
        "detail": (
            "the instance answering is not the round's own: "
            + ("; ".join(reasons) if reasons else "the instance does not match")
        ),
        "mismatched_fields": list(mismatch.get("mismatched_fields") or []),
        "start_attempted": False,
    }


def reensure_preflight_service(
    agent: Any, target: Dict[str, Any],
) -> Dict[str, Any]:
    """Spend the round's one re-ensure on a service that is not there.

    The re-ensure is the project's own start path — the same one the
    round's start-up used — and its result goes through the same
    adoption gates.  A re-ensure that fails is not retried: a round
    that kept trying would spend a start attempt per verification
    point, which is the very thing this gate exists to prevent.
    """
    service = str(target.get("service") or "")
    port = int(target.get("port") or 0)
    try:
        outcome = agent.reensure_preflight_service(service, port)
    except Exception as exc:  # noqa: BLE001 — a failed re-ensure blocks
        return {
            "restored": False,
            "port": port,
            "pid": None,
            "detail": (
                f"the re-ensure of {service!r} raised: "
                f"{type(exc).__name__}: {exc}"
            ),
        }
    if not isinstance(outcome, dict):
        return {
            "restored": False,
            "port": port,
            "pid": None,
            "detail": f"the re-ensure of {service!r} returned no result",
        }
    return outcome


# ---------------------------------------------------------------------------
# The runners
# ---------------------------------------------------------------------------

#: A runner is called with the context and returns the round's outcome.
Runner = Callable[[WorkerContext], Mapping[str, Any]]


#: The runners this process knows, by name.
_RUNNERS: Dict[str, Runner] = {}


def register_runner(name: str, runner: Runner) -> Runner:
    """Register a runner under ``name`` and return it.

    A test registers its own runner here; a deployment can register one
    that drives a different engine.  The name is what the environment
    carries, so the registration has to happen **before** the worker
    resolves it.
    """
    if not name:
        raise ValueError("a runner needs a name")
    if not callable(runner):
        raise TypeError("a runner has to be callable")
    _RUNNERS[str(name)] = runner
    return runner


def resolve_runner(name: str) -> Runner:
    """Resolve a runner name into the callable that runs the round.

    Three shapes are understood:

    * ``"engine"`` — the repository's own engine;
    * ``"round"`` — the repository's own engine, without the judgment;
    * a registered name — whatever :func:`register_runner` put there;
    * ``"package.module:callable"`` — the callable is imported and
      called.  This is the shape a test uses to hand the worker a
      round that is milliseconds long and says exactly what it says.

    Raises:
        WorkerConfigError: If the name names nothing that can be run.
    """
    wanted = (name or DEFAULT_RUNNER).strip()

    if wanted == ENGINE_RUNNER:
        return engine_runner

    if wanted == ROUND_RUNNER:
        return round_runner

    registered = _RUNNERS.get(wanted)
    if registered is not None:
        return registered

    if ":" in wanted:
        module_name, _, attribute = wanted.partition(":")
        try:
            module = importlib.import_module(module_name)
        except ImportError as exc:
            raise WorkerConfigError(
                "the round runner %r could not be imported: %s"
                % (wanted, exc)
            ) from exc
        runner = getattr(module, attribute, None)
        if runner is None:
            raise WorkerConfigError(
                "the round runner %r names no callable %r"
                % (wanted, attribute)
            )
        if not callable(runner):
            raise WorkerConfigError(
                "the round runner %r is not callable" % (wanted,)
            )
        return runner

    raise WorkerConfigError(
        "unknown round runner %r (expected %r, a registered name, or "
        "'package.module:callable')" % (wanted, ENGINE_RUNNER)
    )


def engine_runner(context: WorkerContext) -> Dict[str, Any]:
    """Run one verification round with the repository's own engine.

    The engine is bound **here** and not at the module's top, so the
    worker shell keeps no dependency on the verification machinery: the
    shell can be imported, inspected and tested without it, and the
    exit code means "the round ended" rather than "a module loaded".

    The round runs with the state repository **detached**: the child
    has no business writing the plan's state, and the authority over
    the plan stays with the parent, which applies the facts this round
    produced.

    The repository the engine writes through is
    :class:`FactVerifRepo` — a verdict, a progress view and an
    execution envelope all leave the child as **facts**, never as
    rows.  The parent applies them, in the parent's own process,
    against the parent's own database.
    """
    from verification.orchestrator import VerificationOrchestrator

    config = context.config
    project_dir = config.project_dir or config.plan_dir

    coding_tool = None
    if config.tool:
        from coding_tool import create_coding_tool

        coding_tool = create_coding_tool(
            config.tool, cwd=str(project_dir), scene="verification",
        )

    repo = FactVerifRepo(context)
    orchestrator = VerificationOrchestrator(
        config.plan_dir,
        project_dir,
        coding_tool=coding_tool,
        verif_repo=repo,
    )
    report = orchestrator.start_verification_cycle(
        round_number=config.round,
        force=config.force,
        resume=config.resume,
        round_instance=config.round_instance,
    )
    result = orchestrator.check_cycle_conditions(
        report, round_number=config.round,
    )
    outcome = {
        "status": (result or {}).get("status", "failed"),
        "stop_reason": (result or {}).get("stop_reason"),
        "repair_tasks": (result or {}).get("repair_tasks", []),
        "round": config.round,
    }
    # The report is a **fact**, not a log line: it is what the parent
    # judges the round by, and the parent is the one that writes the
    # plan's ending.  Both halves travel: the round's report (what was
    # measured) and the judgment this round reached about it.
    context.emit(
        FACT_ROUND_REPORT,
        plan_id=config.plan_id,
        round=config.round,
        report={"report": report, "judgment": outcome},
    )
    return outcome


def round_runner(context: WorkerContext) -> Dict[str, Any]:
    """Run ONE verification round — the verification points — and report it.

    This is :func:`engine_runner` **without the judgment**.

    The two halves of a round are two different jobs, and they belong to
    two different processes.  The measurement is the round's own work: it
    runs the verification points, and it is the part that has to be a
    **child process** — a thread cannot be killed and has no exit code.
    The judgment is the chain's work: it decides whether the plan
    repairs and re-runs, and the chain lives in the parent.

    So this runner measures and reports; the parent judges.  What comes
    back is the round's report — what was measured — and nothing about
    what should happen next.

    The round runs with the state repository **detached**, exactly as in
    :func:`engine_runner`: the verdicts, the progress view and the
    execution envelope leave the child as **facts**, and the parent
    applies them against the parent's own database.
    """
    config = context.config

    # 2026-12-30 (the kill-leftovers incident): the round looks again
    # before it dispatches its first verification point.  The check at
    # the worker's entry catches a round that was written off before
    # the worker started; this one catches the other half of the race —
    # the round that was written off **while** the worker was starting
    # up, in the seconds between the entry check and the first
    # dispatch.  The judgement and the spawn can be a tick apart, and
    # both orders have to come out right: judged first → nothing starts;
    # started first → the worker leaves at once.
    #
    # The check comes **before** the orchestrator is even imported: a
    # round that is over has no use for an orchestrator, and importing
    # one would be work on behalf of a round nobody is waiting for.
    if _round_was_written_off(config):
        worker_logger.warning(
            "[verification-worker] the round was written off before it "
            "could dispatch; it leaves at once plan=%s round=%s",
            config.plan_id, config.token,
        )
        return {
            "status": "round_invalidated",
            "stop_reason": "round_invalidated",
            "repair_tasks": [],
            "round": config.round,
        }

    from verification.orchestrator import VerificationOrchestrator

    project_dir = config.project_dir or config.plan_dir

    coding_tool = None
    if config.tool:
        from coding_tool import create_coding_tool

        coding_tool = create_coding_tool(
            config.tool, cwd=str(project_dir), scene="verification",
        )

    repo = FactVerifRepo(context)
    orchestrator = VerificationOrchestrator(
        config.plan_dir,
        project_dir,
        coding_tool=coding_tool,
        verif_repo=repo,
    )
    # 2026-11-20 (VP-013): the round's service preflight is installed
    # HERE, in the process that runs the round.
    #
    # The gate asks whether the round's services may be used at all, and
    # the answer is only knowable inside the round: the services come up
    # inside the round, and the round is what knows whether the thing
    # answering its address is the round's own.  A parent that installed
    # the gate on its own agent would be asking about services that its
    # own agent never brought up — the delegated round would measure
    # against a gate that never looked at anything.
    install_round_service_preflight(
        orchestrator, config.plan_id, config.plan_dir,
    )
    report = orchestrator.start_verification_cycle(
        round_number=config.round,
        force=config.force,
        resume=config.resume,
        round_instance=config.round_instance,
    )
    context.emit(
        FACT_ROUND_REPORT,
        plan_id=config.plan_id,
        round=config.round,
        report={"report": report},
    )
    # The outcome says what this runner knows: the round ran.  It says
    # nothing about what the round concluded — that is the parent's
    # judgment, and a child that judged its own round would have to be
    # the chain as well.
    return {
        "status": "round_finished",
        "stop_reason": None,
        "repair_tasks": [],
        "round": config.round,
    }


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def run_worker(config: WorkerConfig, runner: Optional[Runner] = None) -> int:
    """Run the round and report it as facts.  Returns the exit code.

    The round's outcome is a **fact**, not a log line: it is written to
    the plan's fact file before this returns, so a parent that finds
    the child gone can still read what the round concluded.

    A round that raises is a fact too — ``FACT_ROUND_FAILED`` — and the
    exit code says which of the two happened.

    **The plan this round belongs to is bound HERE** (2026-12-09). The
    worker is the only layer that knows which plan the round is for,
    and it is the layer that owns the round's whole lifetime — so the
    attribution is bound at its own entry, the way the server binds it
    for its own background threads. Without this the worker's LLM
    usage had nowhere to land: the round ran in a subprocess whose
    environment named the plan under a variable the usage registry
    does not read, so every verification dispatch was dropped by
    ``record_llm_call`` and the plan's ledger looked like a plan that
    spent nothing.

    **The worker takes its own children with it** (2026-12-30).  The
    verification points run as processes this worker started, and a
    worker that leaves without them leaves them running: in the
    incident the worker was terminated at 12:28:00 and its fourteen
    sub-agents were still alive at 12:37, ``ppid=1``, writing into the
    plan's scratch tree.  So the worker collects its own round's
    processes on the way out — on a signal and on an ordinary end.
    """
    with plan_usage_context(plan_id=config.plan_id):
        try:
            return _run_round_and_report(config, runner)
        finally:
            _collect_this_rounds_processes(config)


def _round_was_written_off(config: WorkerConfig) -> bool:
    """Has this round been written off?

    2026-12-30 (the kill-leftovers incident).  The watchdog judges a
    round dead by writing a durable mark into the plan directory (see
    :mod:`zombie_rounds`): the round may not take the plan back and it
    may not write an ending for it.

    The mark is read from the **plan's own directory** — the same file
    the watchdog wrote — and it is keyed by this round's own token, so
    a mark left by an earlier round of the same plan does not refuse
    this one.

    Never raises: a mark that cannot be read says "not written off".
    A worker that cannot read the mark runs its round, which is the
    old behaviour; a worker that could read it and ignored it would
    spend a dead round's money.
    """
    token = str(getattr(config, "token", "") or "").strip()
    if not token:
        return False
    try:
        import zombie_rounds

        return bool(zombie_rounds.is_invalidated(config.plan_dir, token))
    except Exception:  # noqa: BLE001 — an unreadable mark is not a verdict
        worker_logger.warning(
            "[verification-worker] the zombie-round marker of plan %s "
            "could not be read; the round runs", config.plan_id,
            exc_info=True,
        )
        return False


def _collect_this_rounds_processes(config: WorkerConfig) -> None:
    """Take this round's own processes down with the worker.

    2026-12-30 (the kill-leftovers incident).  The verification points
    run as processes the **worker** started, and the worker is the only
    process that knows about them: the server's registry cannot see
    them (they were registered in the worker's own registry), and the
    server's in-memory round ledger does not hold them either.

    So the worker collects them itself, and the collection is scoped by
    the round's token — the same token the records carry — so the
    worker takes down **its own** round's processes and nobody else's.

    The sweep is best-effort and never raises: a worker that cannot
    collect its tree still leaves, and the ledger still says what
    happened.
    """
    token = str(getattr(config, "token", "") or "").strip()
    if not token:
        return
    try:
        import process_reaper

        outcome = process_reaper.reap_plan(
            config.plan_dir, config.plan_id,
            reason="verification_worker_stopped",
            tokens=[token],
        )
    except Exception:  # noqa: BLE001 — the exit must not be blocked
        worker_logger.warning(
            "[verification-worker] the round's own processes could not be "
            "collected plan=%s round=%s", config.plan_id, token,
            exc_info=True,
        )
        return
    if outcome.reaped:
        worker_logger.warning(
            "[verification-worker] the round's own processes were collected "
            "plan=%s round=%s pids=%s", config.plan_id, token,
            list(outcome.reaped),
        )


def _die_by_the_signal(signum: int) -> None:
    """End this process the way the signal asked.

    The default action of a signal is to end the process **by that
    signal**, and the parent reads that: ``Popen.poll()`` answers
    ``-15`` for a child killed by SIGTERM and ``-2`` for one killed by
    SIGINT.  The verification worker's exit status is how the parent
    tells "the operator stopped the round" from "the round crashed" —
    the branch is ``exit_status < 0``
    (``backend/routes/verification.py``, ``reap_verification_round``) —
    so a worker that answered the signal with an ordinary exit code
    would turn a stop into a failure.

    So the handler puts the default action back and lets the signal
    arrive again.  The process dies by the signal, exactly as it would
    have without the handler; the difference is that the tree it
    started has already been collected.

    The fallback is the shell's own convention (``128 + signal``) for
    the case where the signal cannot be delivered at all.
    """
    import signal

    try:
        signal.signal(signum, signal.SIG_DFL)
    except Exception:  # noqa: BLE001 — the fallback covers it
        pass
    try:
        os.kill(os.getpid(), signum)
    except Exception:  # noqa: BLE001 — the fallback covers it
        pass
    os._exit(128 + int(signum))


def _install_stop_handlers(config: WorkerConfig) -> None:
    """Make the worker answer SIGTERM and SIGINT by leaving — and taking
    its own processes with it.

    2026-12-30.  The default action of SIGTERM is to end the process
    where it stands: no ``finally`` block runs, no cleanup happens, and
    everything the worker started stays behind.  That is precisely the
    shape of the incident — the worker was terminated at 12:27:59 and
    its sub-agents were still running nine minutes later.

    So the worker handles the two signals that mean "stop" itself: it
    collects its own round's processes and then dies **by the signal**,
    the way it would have died without the handler — so the parent
    still reads "killed by SIGTERM" and still knows the round was
    interrupted rather than crashed.

    A **second** signal is not a second sweep: the first one is still
    collecting, and sweeping again would signal processes the first
    sweep already collected.

    Installed on the main thread only — it is the only thread the
    operating system will deliver a signal to.  A worker that cannot
    install them still runs; it just dies on the spot, the way it did
    before.
    """
    import signal
    import threading

    if threading.current_thread() is not threading.main_thread():
        worker_logger.warning(
            "[verification-worker] the stop handlers were not installed: "
            "signals can only be installed from the main thread (running "
            "on %s)", threading.current_thread().name,
        )
        return

    state = {"stopping": False}

    def _handler(signum, frame):  # noqa: ANN001 — the signal's own shape
        if state["stopping"]:
            # The first signal is still collecting the tree.  Leave
            # without collecting anything twice.
            _die_by_the_signal(signum)
        state["stopping"] = True
        worker_logger.warning(
            "[verification-worker] %s arrived; the round's own processes "
            "are being collected plan=%s", signal.Signals(signum).name,
            getattr(config, "plan_id", "?"),
        )
        _collect_this_rounds_processes(config)
        _die_by_the_signal(signum)

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(signum, _handler)
        except (ValueError, OSError, RuntimeError) as exc:
            worker_logger.warning(
                "[verification-worker] the %s handler was not installed: %s",
                signal.Signals(signum).name, exc,
            )


def _run_round_and_report(
    config: WorkerConfig, runner: Optional[Runner] = None,
) -> int:
    """The round itself — see :func:`run_worker`."""
    emitter = FactEmitter(config.plan_dir, config.epoch, config.seq_start)
    context = WorkerContext(config=config, emitter=emitter)

    # 2026-12-30 (the kill-leftovers incident): the round looks before it
    # starts.  A round the watchdog has already written off may not run:
    # it would spend the plan's money on a round the plan has moved
    # past, and it would leave its sub-agents behind when it was
    # stopped.  Nothing is written when the mark is there — not even a
    # "round started" fact: the round did not start, and the parent
    # must not be told that it did.
    if _round_was_written_off(config):
        worker_logger.warning(
            "[verification-worker] the round was written off before it "
            "could run; it leaves at once plan=%s round=%s",
            config.plan_id, config.token,
        )
        return EXIT_ROUND_INVALIDATED

    context.emit(
        FACT_ROUND_STARTED,
        plan_id=config.plan_id,
        round=config.round,
        token=config.token,
        auto_fix=config.auto_fix,
        force=config.force,
        resume=config.resume,
    )

    try:
        if runner is None:
            runner = resolve_runner(config.runner)
        outcome = runner(context)
    except QuotaWaitExhausted as exc:
        # 2026-12-12: the provider chain ran out of budget.  This is
        # NOT a crash and it is NOT a verdict about the product — it is
        # the round stopping and coming back, and the parent has to be
        # able to TELL it apart from a crash.  With the generic
        # ``EXIT_ROUND_ERROR`` the parent cannot: it sees a failed
        # child, writes ``post_repair_verification_crashed``, and a
        # five-hour window reads as a broken plan.
        #
        # So the ending crosses the process boundary as its own fact
        # and its own exit code.  The kind of the wait and how long
        # the window says is coming travel with it, so the parent parks
        # the round with the child's own answer and not with a guess.
        context.emit(
            FACT_ROUND_QUOTA_EXHAUSTED,
            plan_id=config.plan_id,
            round=config.round,
            # ``wait_kind`` and not ``kind``: ``kind`` is the fact's own
            # name, and a field of the same name would collide with it.
            wait_kind=str(getattr(exc, "kind", "") or ""),
            wait_sec=float(getattr(exc, "wait_sec", 0.0) or 0.0),
            waited_sec=float(getattr(exc, "waited_sec", 0.0) or 0.0),
            needs_manual_topup=bool(
                getattr(exc, "needs_manual_topup", False)
            ),
            providers=list(getattr(exc, "providers", None) or []),
            # What each provider's meter said when the wait ran out.
            # The verdict says the chain ran dry; the readings say WHO
            # was dry — the question an operator asks when the park is
            # explained hours later, and the one the 2026-12-19 loop
            # could not answer.
            readings=list(getattr(exc, "readings", None) or []),
            error=str(exc),
        )
        return EXIT_QUOTA_WAIT
    except BaseException as exc:  # noqa: BLE001 — the failure is a fact
        context.emit(
            FACT_ROUND_FAILED,
            plan_id=config.plan_id,
            round=config.round,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return EXIT_ROUND_ERROR

    outcome = dict(outcome or {})
    if str(outcome.get("status") or "") == "round_invalidated":
        # 2026-12-30: the round was written off while it was starting.
        # Nothing was measured, so nothing is announced: a
        # ``round_finished`` fact would tell the parent that a round
        # ended, and the round never began.  The exit code carries the
        # answer instead, and the mark that wrote the round off also
        # refuses any ending the parent might build on top of it.
        worker_logger.warning(
            "[verification-worker] the round was written off while it "
            "was starting; it leaves without a verdict plan=%s round=%s",
            config.plan_id, config.token,
        )
        return EXIT_ROUND_INVALIDATED
    context.emit(
        FACT_ROUND_FINISHED,
        plan_id=config.plan_id,
        round=config.round,
        status=outcome.get("status"),
        stop_reason=outcome.get("stop_reason"),
        repair_tasks=outcome.get("repair_tasks", []),
        outcome=outcome,
    )
    return EXIT_ROUND_FINISHED


def run(plan_id: str, epoch: int, token: str) -> int:
    """Run one round for the given generation — in process, no fork.

    The command line and the environment are two doors into this
    worker; this is the third.  A caller that already knows the plan,
    the generation and the token can run the round **without spawning
    anything**: the same state machine, the same engine, the same fact
    file.

    The round's shape (the plan's directory, the tree, the round
    number) still comes from the environment, because the parent is the
    one that knows it.  What this function states is the three things
    that identify the round — and it states them the way the command
    line does: as an override of the environment.
    """
    environment = dict(os.environ)
    environment[ENV_PLAN_ID] = str(plan_id)
    environment[ENV_EPOCH] = str(int(epoch))
    environment[ENV_TOKEN] = str(token)
    try:
        config = WorkerConfig.from_env(environment)
    except WorkerConfigError as exc:
        print("verification worker: %s" % (exc,), file=sys.stderr)
        return EXIT_CONFIG_ERROR
    try:
        runner = resolve_runner(config.runner)
    except WorkerConfigError as exc:
        print("verification worker: %s" % (exc,), file=sys.stderr)
        return EXIT_CONFIG_ERROR
    return run_worker(config, runner)


def cli_argv(
    plan_id: str,
    epoch: int,
    token: str,
    *,
    executable: Optional[str] = None,
) -> List[str]:
    """The command line the parent starts this worker with.

    The three things that identify the round — the plan, the generation
    and the token — travel on the **command line**, not only in the
    environment.  That is deliberate: an environment variable dies with
    the process that set it, and the process table only shows the
    command line.  The kill ladder and the orphan reaper find a
    generation's process group by looking for its token there, so a
    token that only ever rode in the environment would make the reaper
    blind to every executor the backend actually starts.

    The environment keeps carrying the same three values as well: the
    command line is the channel a *scan* can read, and the environment
    is the channel the child *reads*.  The two agree because the parent
    writes both from the same facts.

    ``executable`` overrides the interpreter; it defaults to the one
    running this module, which is the one that can import it.
    """
    return [
        str(executable or sys.executable),
        "-m",
        "verification_worker",
        "--plan-id",
        str(plan_id),
        "--epoch",
        str(int(epoch)),
        "--token",
        str(token),
    ]


def _parse_args(argv: Optional[list] = None) -> Dict[str, str]:
    """Read the command line.

    The environment is the primary channel — the parent writes it when
    it spawns the child — but the command line is accepted too, because
    a worker that can only be started by one particular parent is a
    worker nobody can drive by hand.  An argument wins over the
    environment: it is the more specific statement.

    Only the three things that identify the round are read here.  The
    rest of the round's shape comes from the environment, because the
    parent is the one that knows it.
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog="verification_worker",
        description="Run one verification round and report it as facts.",
    )
    parser.add_argument("--plan-id", dest="plan_id", default=None)
    parser.add_argument("--epoch", dest="epoch", default=None)
    parser.add_argument("--token", dest="token", default=None)
    parsed, _unknown = parser.parse_known_args(
        list(argv) if argv is not None else None
    )
    return {
        ENV_PLAN_ID: "" if parsed.plan_id is None else str(parsed.plan_id),
        ENV_EPOCH: "" if parsed.epoch is None else str(parsed.epoch),
        ENV_TOKEN: "" if parsed.token is None else str(parsed.token),
    }


def main(argv: Optional[list] = None) -> int:
    """The command line entry point.

    Everything the worker needs is in the environment, because the
    parent writes the environment when it spawns the child and an
    argument list is one more thing that can disagree with it.  The
    command line is accepted as an override for the same reason a
    door has a handle: somebody has to be able to open it by hand.

    Returns the exit code the parent reads.
    """
    import sys

    overrides = _parse_args(argv)
    environment = dict(os.environ)
    for key, value in overrides.items():
        if value:
            environment[key] = value

    try:
        config = WorkerConfig.from_env(environment)
    except WorkerConfigError as exc:
        # There is nowhere to write the fact — the plan's directory is
        # exactly what is missing — so the reason goes to stderr and to
        # the exit code.
        print("verification worker: %s" % (exc,), file=sys.stderr)
        return EXIT_CONFIG_ERROR

    try:
        runner = resolve_runner(config.runner)
    except WorkerConfigError as exc:
        print("verification worker: %s" % (exc,), file=sys.stderr)
        return EXIT_CONFIG_ERROR

    # 2026-12-30 (the kill-leftovers incident): the worker answers the
    # two signals that mean "stop" itself, so that it takes its own
    # round's processes with it.  The default action of SIGTERM ends
    # the process where it stands, and everything it started stays
    # behind — which is what left fourteen sub-agents running for nine
    # minutes after the worker was terminated.
    _install_stop_handlers(config)

    return run_worker(config, runner)


if __name__ == "__main__":  # pragma: no cover — the module's own entry
    import sys

    sys.exit(main())
