"""
The split gate is KIND-based, and it waits for the extra attempt to be
spent.

The incident this pins
======================

A task failed three times with three DIFFERENT fingerprints -- a hard
timeout, a test failure, a subagent that edited the tests. The old gate
was "split only on the SECOND occurrence of the SAME failure", so the
run refined three times and was NEVER allowed to split: the task died
and everything downstream of it was blocked. Failing differently is not
evidence that a task is too SMALL, but it IS evidence that one answer
at a time did not work -- and the executor's answer to that is the one
extra attempt it grants on a first occurrence.

The gate is now:

  * the KIND's remedy allows a split (``retry_then_split``), AND
  * the task has already SPENT its one extra attempt.

The fingerprint still counts and de-duplicates; it no longer decides.

What these tests pin
====================

a) Two ``test_failure``s with DIFFERENT fingerprints in one lineage:
   the second one opens the gate once the extra attempt is spent.
b) ``infra`` and ``lock_conflict``: never a split, however many times
   they repeat and however much budget is spent.
c) ``unknown``: never a split either -- with no error text there is no
   evidence to decompose on. The RETRY still happens.
d) The refiner is handed the lineage's whole failure history, so it can
   see that the task failed in several different ways.

Everything here drives the production entry point
``AutonomousAgent._execute_task_with_retry``. A gate that is only
reachable by calling the gate by hand is not a gate.
"""

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


#: Two real test failures with DIFFERENT fingerprints: the structured
#: tokens (the exception class) differ, so the executor counts them as
#: two different failures. That is the case the old gate could not
#: open.
TEST_FAILURE_A = "AssertionError: expected 3, got 2"
TEST_FAILURE_B = "ValueError: bad value in the parser"

#: A provider/environment problem. Not a statement about the task.
INFRA_FAILURE = "HARD TIMEOUT after 1800s while running the test_command"

#: Two tasks wanted the same file. The children want it again.
LOCK_CONFLICT_FAILURE = "File lock deadlock while acquiring backend/a.py"

#: A refused write OUTSIDE this run's project dir: nobody here
#: declared it, so it is filed as ``unknown`` (see
#: ``classify_failure``).
FOREIGN_WRITE_FAILURE = "undeclared_write: /elsewhere/other-plan/backend/x.py"


def _build_mock_agent(max_retries: int = 2):
    """A bare ``AutonomousAgent`` with every external dep mocked.

    Mirrors the real initialiser for the attributes the retry loop and
    the refine path read -- the gate's occurrence table, the failure
    history and the refinement count. ``_refine_after_failure`` is left
    UNMOCKED: these tests are about what reaches the refiner, so the
    real method has to run and ``refiner.refine`` is the observation
    point.
    """
    from agent import AutonomousAgent
    from retry_manager import RetryManager
    from task import SubTask

    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = Path("/tmp/_split_gate_kind_based_dummy")
    agent.plan_id = "test-plan"
    agent.logger = None

    agent.retry_manager = RetryManager()
    agent.config = MagicMock()
    agent.config.executor_system_prompt = ""
    agent.config.max_retries = max_retries

    cheat_response = "Some impl work.\n\nTEST_RESULT: PASSED\nREASON: looks good\n"
    agent.coding_tool = MagicMock()
    agent.coding_tool.query = MagicMock(return_value=cheat_response)

    agent.executor = MagicMock()
    agent.executor.had_previous_timeout = MagicMock(return_value=False)

    task_manager = MagicMock()
    task_manager.requirement = "Build something small."
    agent.task_manager = task_manager

    agent.subagent_cfg = None
    agent.parse_files_from_response = MagicMock(return_value={})
    agent.git_manager = MagicMock()
    agent.git_manager.get_changed_files = MagicMock(return_value=[])
    agent._commit_task_changes = MagicMock()
    agent._task_declared_files_exist = MagicMock(return_value=True)
    agent._get_git_diff_stat_for_review = MagicMock(return_value="")
    agent._clean_test_command = lambda cmd: cmd
    agent._session_task_completed_counts = {}

    # The gate's own state, mirrored from ``__init__``.
    agent._failure_occurrences = {}
    agent._failure_history = {}
    agent._refinement_count = 0

    task = SubTask(
        id="1",
        title="Test task",
        description="Implement X",
        test_command="echo test",
        status="pending",
    )
    agent.refiner = MagicMock()
    agent.refiner.refine = MagicMock(
        side_effect=lambda **kwargs: kwargs["tasks"],
    )
    agent._persist_refiner_output = MagicMock()
    task_manager.tasks = [task]

    return agent, task


def _run(agent, failure_reasons, task_id: str = "1", max_retries: int = 2):
    """Drive the production retry loop with a list of failure texts."""
    from task import SubTask

    agent._cross_verify_test_result = MagicMock(
        side_effect=[
            reason if isinstance(reason, tuple) else (False, reason)
            for reason in failure_reasons
        ],
    )
    task = SubTask(
        id=task_id,
        title="Test task",
        description="Implement X",
        test_command="echo test",
        status="pending",
    )
    return agent._execute_task_with_retry(task, max_retries=max_retries)


def _fail(reason: str):
    return (False, reason)


def _last_result(agent):
    """The context the refiner was handed."""
    return agent.refiner.refine.call_args.kwargs["last_result"]


# ---------------------------------------------------------------------------
# a) Two DIFFERENT failures of a splittable kind
# ---------------------------------------------------------------------------


def test_the_two_test_failures_really_do_have_different_fingerprints():
    """The premise of the whole test, asserted rather than assumed.

    If these two texts ever produced the same fingerprint, the test
    below would stop being about "two different failures" and would
    quietly become a test of the old rule.
    """
    from failure_classification import classify_failure

    one = classify_failure(TEST_FAILURE_A)
    two = classify_failure(TEST_FAILURE_B)
    assert one.kind == "test_failure"
    assert two.kind == "test_failure"
    assert one.fingerprint != two.fingerprint, (
        "these two failures must count as two DIFFERENT failures; got "
        f"{one.fingerprint} and {two.fingerprint}"
    )


def test_a_second_different_test_failure_unlocks_the_split():
    """The headline: the second, DIFFERENT failure opens the gate.

    The run grants one extra attempt on the first failure. By the time
    the second (different) failure arrives that attempt has been spent,
    so the refiner must be asked -- and it must be told it may split.
    """
    agent, _ = _build_mock_agent(max_retries=2)

    result = _run(
        agent,
        [
            _fail(TEST_FAILURE_A),
            _fail(TEST_FAILURE_A),
            _fail(TEST_FAILURE_B),
        ],
    )

    assert result is False
    assert agent.refiner.refine.call_count == 1, (
        "the task must not die unrefined just because it failed a "
        "DIFFERENT way the second time -- that is what left the "
        "downstream tasks blocked"
    )
    last_result = _last_result(agent)
    assert "split_allowed: true" in last_result, (
        "a test_failure may be split and the extra attempt is spent; "
        f"got:\n{last_result}"
    )


def test_the_first_failure_still_costs_an_attempt_and_not_a_split():
    """The other half: the extra attempt is still the first answer.

    A first failure buys one more attempt, never a split.
    """
    agent, _ = _build_mock_agent(max_retries=2)

    result = _run(
        agent, [_fail(TEST_FAILURE_A), _fail(TEST_FAILURE_A), _fail(TEST_FAILURE_B)],
    )

    assert result is False
    # Three subagent runs: the two configured ones plus the extra one.
    assert agent._cross_verify_test_result.call_count == 3


# ---------------------------------------------------------------------------
# b) Negative controls: kinds that are never a decomposition problem
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reason",
    [INFRA_FAILURE, LOCK_CONFLICT_FAILURE],
)
def test_a_kind_that_is_never_splittable_stays_shut(reason):
    """An infrastructure problem and a lock conflict are not statements
    about the size of the task.

    The refiner IS still invoked (its rule 1 lets it clarify a task's
    description, and for a timeout the useful refinement is often
    exactly that). What must not happen is the block telling it
    ``split_allowed: true``.
    """
    from failure_classification import classify_failure

    agent, _ = _build_mock_agent(max_retries=2)

    _run(agent, [_fail(reason), _fail(reason), _fail(reason)])

    assert agent.refiner.refine.call_count == 1
    last_result = _last_result(agent)
    assert "split_allowed: false" in last_result, (
        f"{classify_failure(reason).kind} is never a decomposition "
        f"problem; got:\n{last_result}"
    )


# ---------------------------------------------------------------------------
# c) Negative control: the unknown kind
# ---------------------------------------------------------------------------


def test_an_unknown_failure_never_unlocks_a_split():
    """No error text, no evidence to decompose on.

    A refused write outside this run's project dir is filed as
    ``unknown``: nobody here declared it, so a split would be
    authorised on an absence.
    """
    from failure_classification import classify_failure

    assert classify_failure(
        FOREIGN_WRITE_FAILURE, project_dir=Path("/tmp/our_project"),
    ).kind == "unknown"

    agent, _ = _build_mock_agent(max_retries=2)

    _run(
        agent,
        [
            _fail(FOREIGN_WRITE_FAILURE),
            _fail(FOREIGN_WRITE_FAILURE),
            _fail(FOREIGN_WRITE_FAILURE),
        ],
    )

    assert agent.refiner.refine.call_count == 1
    last_result = _last_result(agent)
    assert "split_allowed: false" in last_result, (
        f"an unknown failure must not open the gate; got:\n{last_result}"
    )


def test_an_unknown_failure_still_gets_its_extra_attempt():
    """``NEVER_SPLIT`` is about the SPLIT, not about the retry.

    ``_failure_disposition`` only short-circuits on
    ``REVERIFY_WITH_MORE_BUDGET``, so the first occurrence of an
    unknown failure still buys the one extra attempt.
    """
    agent, _ = _build_mock_agent(max_retries=2)

    _run(
        agent,
        [
            _fail(FOREIGN_WRITE_FAILURE),
            _fail(FOREIGN_WRITE_FAILURE),
            _fail(FOREIGN_WRITE_FAILURE),
        ],
    )

    assert agent._cross_verify_test_result.call_count == 3, (
        "the retry must still happen; only the split licence is gone"
    )


# ---------------------------------------------------------------------------
# d) The refiner is handed the lineage's failure history
# ---------------------------------------------------------------------------


def test_the_refiner_is_handed_the_whole_failure_history():
    """Both failures, by label.

    The refiner used to see only the LAST failure, so it could not
    tell "the same thing again" from "three different things" -- and
    three different things are three pieces of evidence that one
    subagent is not enough.
    """
    agent, _ = _build_mock_agent(max_retries=2)

    _run(
        agent,
        [
            _fail(TEST_FAILURE_A),
            _fail(TEST_FAILURE_A),
            _fail(TEST_FAILURE_B),
        ],
    )

    last_result = _last_result(agent)
    assert "[FAILURE HISTORY]" in last_result, (
        f"the failure history must reach the refiner; got:\n{last_result}"
    )
    assert TEST_FAILURE_A in last_result, (
        f"the FIRST failure must be in the history; got:\n{last_result}"
    )
    assert TEST_FAILURE_B in last_result, (
        f"the SECOND failure must be in the history; got:\n{last_result}"
    )
    # The current failure is the last line of the block.
    history = last_result.split("[FAILURE HISTORY]", 1)[1]
    assert TEST_FAILURE_B in history.strip().splitlines()[-1], (
        f"the current failure must be the last entry; got:\n{history}"
    )


def test_the_failure_history_is_capped_and_keeps_the_newest():
    """The block is a prompt, not a log: it must not grow without end.

    Six distinct failures in one lineage and only the newest five stay.
    """
    agent, task = _build_mock_agent(max_retries=2)

    # Six failures with six DIFFERENT fingerprints: the structured
    # tokens (the exception class) are what the fingerprint keys on, so
    # the classes have to differ -- otherwise these are one failure
    # seen six times and the cap would never be reached.
    for index, exception in enumerate([
        "ValueError", "TypeError", "KeyError", "IndexError",
        "AttributeError", "RuntimeError",
    ]):
        agent._note_failure(task, f"{exception}: distinct failure {index}")

    history = agent._failure_history[agent._lineage_id(task.id)]
    assert len(history) == 5, f"the history must be capped; got {history}"
    assert "distinct failure 0" not in " ".join(
        entry["label"] for entry in history
    ), "the OLDEST failure is the one dropped"
    assert "distinct failure 5" in " ".join(
        entry["label"] for entry in history
    ), "the NEWEST failure is the one kept"
