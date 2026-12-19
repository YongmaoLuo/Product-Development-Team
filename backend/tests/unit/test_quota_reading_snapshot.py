"""The readings that travel with a quota verdict.

Background
----------
A quota verdict is one word: "the chain ran out of budget".  It is
carried on the event, written into ``tasks.json``'s ``reason_detail``,
and printed in the park line — and none of those places could say
WHICH providers were out.  So when a park was explained hours later,
the only available evidence was a list of provider NAMES, and whether
"Huawei" was really empty too was a question nobody could answer.

2026-12-19 turned that gap into a bug: the resume sweep judged "the
quota window is open again" against the WHOLE quota map, and a provider
outside the routing table was never exhausted, so the window always read
as open and the plan was revived straight back into the wall.  The
evidence that would have shown it — "these four were all empty, and
this fifth one nobody routes to was not" — was not written anywhere.

So the readings travel with the verdict: one row per provider, saying
what its meter said at the moment the verdict was made.

Contract pinned here
--------------------
* :func:`provider_order.quota_reading_snapshot` builds those rows —
  every field, JSON-safe, a row for a provider the reading does not
  carry too.
* The typed signal (:func:`coding_tool.quota_exhaustion_signal`) carries
  them, and the exception keeps its message.
* The worker FACT, the verification park line and the agent's
  ``waiting_for_quota`` marker all carry them too.
* The quota watchdog's probe event carries them, so the reading is
  legible in the log the moment it is taken.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from capacity_wait import QuotaWaitExhausted  # noqa: E402
from provider_order import (  # noqa: E402
    SHAPE_ROLLING,
    ProviderQuota,
    quota_reading_snapshot,
)

pytestmark = pytest.mark.unit


#: A provider that is out of budget, with every fact a reading carries.
EXHAUSTED = ProviderQuota(
    provider="MiniMax Token Plan Apple",
    shape=SHAPE_ROLLING,
    remaining_pct=0.0,
    exhausted=True,
    exhausted_tier="five_hour",
    exhausted_resets_at=datetime(2026, 12, 19, 9, 30, tzinfo=timezone.utc),
    unreadable=False,
)

#: A provider that still has budget.
OPEN = ProviderQuota(
    provider="MiniMax Token Plan Huawei",
    shape=SHAPE_ROLLING,
    remaining_pct=42.5,
    exhausted=False,
    exhausted_tier=None,
    exhausted_resets_at=None,
    unreadable=False,
)

#: The refusal text the classifier reads as "the provider is out".
CAPACITY_402_TEXT = "Provider returned 402: insufficient balance"


def _quota_map(*rows: ProviderQuota) -> Dict[str, ProviderQuota]:
    return {row.provider: row for row in rows}


# ---------------------------------------------------------------------------
# The snapshot itself
# ---------------------------------------------------------------------------


def test_a_row_carries_every_fact_the_reading_has():
    """The row says what the meter said, field by field.

    A verdict with a provider NAME attached is still not evidence: the
    name says where the refusal came from, the reading says what the
    window looked like.
    """
    rows = quota_reading_snapshot(_quota_map(EXHAUSTED))

    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "MiniMax Token Plan Apple"
    assert row["exhausted"] is True
    assert row["remaining_pct"] == 0.0
    assert row["exhausted_tier"] == "five_hour"
    assert row["unreadable"] is False


def test_a_reset_moment_becomes_an_iso_string():
    """The reset moment is written as a string, not as a datetime.

    A datetime cannot be serialised into a log line or a fact without a
    bespoke encoder, and the whole point of the row is that it can be
    read back by anything.
    """
    rows = quota_reading_snapshot(_quota_map(EXHAUSTED))

    assert rows[0]["resets_at"] == "2026-12-19T09:30:00+00:00"
    json.dumps(rows)  # must not raise


def test_a_provider_the_reading_does_not_carry_still_gets_a_row():
    """A missing reading is a fact too.

    The provider was asked about and there is no reading for it: it is
    neither exhausted nor known to be open.  Dropping the row would
    hide the very question this file exists to answer — "was that one
    empty as well?".
    """
    rows = quota_reading_snapshot(_quota_map(EXHAUSTED), names=["MiniMax Token Plan Father"])

    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "MiniMax Token Plan Father"
    assert row.get("missing") is True
    assert row["exhausted"] is False
    assert row["remaining_pct"] is None
    assert row["exhausted_tier"] is None
    assert row["resets_at"] is None


def test_the_names_decide_the_order():
    """The rows come back in the order the caller asked for.

    The caller knows what it is waiting for, and the order it asked in
    is the order it wants to read.
    """
    rows = quota_reading_snapshot(
        _quota_map(EXHAUSTED, OPEN),
        names=["MiniMax Token Plan Huawei", "MiniMax Token Plan Apple"],
    )

    assert [row["provider"] for row in rows] == [
        "MiniMax Token Plan Huawei",
        "MiniMax Token Plan Apple",
    ]


def test_without_names_every_provider_is_listed_sorted():
    """No names means the whole map, sorted by name."""
    rows = quota_reading_snapshot(_quota_map(EXHAUSTED, OPEN))

    assert [row["provider"] for row in rows] == [
        "MiniMax Token Plan Apple",
        "MiniMax Token Plan Huawei",
    ]


def test_a_row_never_raises_on_a_row_it_cannot_read():
    """An unreadable row answers the defaults rather than blowing up.

    The snapshot is taken while a failure is already being handled; a
    snapshot that raised would take the verdict down with it.
    """
    class _Hostile:
        def __getattr__(self, name: str) -> Any:
            raise RuntimeError("this row cannot be read")

    rows = quota_reading_snapshot({"p1": _Hostile()}, names=["p1"])

    assert len(rows) == 1
    assert rows[0]["exhausted"] is False
    assert rows[0]["remaining_pct"] is None


# ---------------------------------------------------------------------------
# The typed signal
# ---------------------------------------------------------------------------


def test_the_signal_carries_the_readings_of_the_chain():
    """The classifier's answer carries the rows behind it.

    Driven through the production classifier — the same function the
    executor and the verification side both call — so the test cannot
    drift away from what the product actually raises.
    """
    from coding_tool import ApiError, quota_exhaustion_signal

    signal = quota_exhaustion_signal(
        ApiError(CAPACITY_402_TEXT, status="402"),
        providers=["MiniMax Token Plan Apple", "MiniMax Token Plan Huawei"],
        quota_map=_quota_map(EXHAUSTED, OPEN),
    )

    assert signal is not None
    rows = signal.readings
    assert [row["provider"] for row in rows] == [
        "MiniMax Token Plan Apple",
        "MiniMax Token Plan Huawei",
    ]
    assert rows[0]["exhausted"] is True
    assert rows[0]["exhausted_tier"] == "five_hour"
    assert rows[1]["exhausted"] is False


def test_the_exception_keeps_its_message():
    """Adding the readings did not change what the exception says.

    The message is asserted by many callers, and it is the operator's
    first look at the failure.  The rows are evidence beside the
    message, never a rewrite of it.
    """
    exc = QuotaWaitExhausted(
        providers=["MiniMax Token Plan Apple"],
        waited_sec=0.0,
        kind="window",
        wait_sec=6203.0,
        readings=[{"provider": "MiniMax Token Plan Apple", "exhausted": True}],
    )

    assert str(exc) == (
        "provider capacity wait exhausted after 0s: MiniMax Token Plan Apple"
    )
    assert exc.readings == [
        {"provider": "MiniMax Token Plan Apple", "exhausted": True}
    ]


def test_a_signal_without_readings_is_still_a_signal():
    """The readings are optional.

    A caller that has no reading to offer still raises the verdict, and
    the verdict is what the product acts on.
    """
    exc = QuotaWaitExhausted(providers=["p1"])

    assert exc.readings == []


# ---------------------------------------------------------------------------
# The worker FACT
# ---------------------------------------------------------------------------


def test_the_worker_fact_carries_the_readings(tmp_path):
    """The child's ending crosses the process boundary with the rows.

    The fact is how the parent learns what happened in the child, so
    the readings have to be in it — a parent that only knows the chain
    ran out cannot say which member was actually empty.
    """
    import executor_facts
    import verification_worker

    plan_dir = tmp_path / "plans" / "pq-readings"
    plan_dir.mkdir(parents=True)
    config = verification_worker.WorkerConfig.from_env({
        verification_worker.ENV_PLAN_ID: "pq-readings",
        verification_worker.ENV_EPOCH: "1",
        verification_worker.ENV_TOKEN: "token-readings",
        verification_worker.ENV_PLAN_DIR: str(plan_dir),
        verification_worker.ENV_ROUND: "2",
        verification_worker.ENV_SEQ_START: "0",
    })

    def _runner(context: Any) -> Dict[str, Any]:
        raise QuotaWaitExhausted(
            providers=["MiniMax Token Plan Apple"],
            waited_sec=0.0,
            kind="window",
            wait_sec=6203.0,
            readings=[
                {
                    "provider": "MiniMax Token Plan Apple",
                    "exhausted": True,
                    "remaining_pct": 0.0,
                    "exhausted_tier": "five_hour",
                    "resets_at": "2026-12-19T09:30:00+00:00",
                    "unreadable": False,
                },
            ],
        )

    exit_code = verification_worker.run_worker(config, _runner)

    assert exit_code == verification_worker.EXIT_QUOTA_WAIT

    rows = list(executor_facts.read_facts(plan_dir))
    payload = next(
        row for row in rows
        if str(row.get("kind") or "")
        == verification_worker.FACT_ROUND_QUOTA_EXHAUSTED
    )
    readings = list(payload.get("readings") or [])
    assert len(readings) == 1, (
        f"the fact must carry the readings (got {payload.get('readings')!r})"
    )
    assert readings[0]["provider"] == "MiniMax Token Plan Apple"
    assert readings[0]["exhausted"] is True
    assert readings[0]["exhausted_tier"] == "five_hour"
    assert readings[0]["resets_at"] == "2026-12-19T09:30:00+00:00"


# ---------------------------------------------------------------------------
# The agent's marker
# ---------------------------------------------------------------------------


def test_the_waiting_for_quota_marker_carries_the_readings(tmp_path):
    """The marker in ``tasks.json`` says WHO was empty.

    The marker is what the next reader of the plan sees, and it is what
    the operator reads to understand why a run stopped.  Without the
    rows, "the chain ran out" is a claim about four providers and no
    evidence about any of them.
    """
    from agent import AutonomousAgent

    class _TaskManager:
        def __init__(self) -> None:
            self.written: List[Any] = []

        def set_stop_reason(self, reason: str, detail: str) -> None:
            self.written.append((reason, detail))

    class _Logger:
        def __init__(self) -> None:
            self.events: List[Dict[str, Any]] = []

        def warning(self, event: str, message: str, **kwargs: Any) -> None:
            self.events.append({"event": event, "data": kwargs.get("data")})

        def __getattr__(self, name: str) -> Any:
            def _noop(*args: Any, **kwargs: Any) -> None:
                return None

            return _noop

    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.logger = _Logger()
    agent.task_manager = _TaskManager()
    agent._quota_wait_requested = False

    readings = [
        {
            "provider": "MiniMax Token Plan Apple",
            "exhausted": True,
            "remaining_pct": 0.0,
            "exhausted_tier": "five_hour",
            "resets_at": "2026-12-19T09:30:00+00:00",
            "unreadable": False,
        },
    ]
    reason_detail = agent._stop_reason_for_quota_wait(
        QuotaWaitExhausted(
            providers=["MiniMax Token Plan Apple"],
            waited_sec=0.0,
            kind="window",
            wait_sec=6203.0,
            readings=readings,
        ),
        task=SimpleNamespace(id="t1"),
        attempt=1,
        max_attempts=1,
    )

    marker = json.loads(reason_detail)
    assert marker["readings"] == readings, (
        f"the marker must carry the readings (got {marker!r})"
    )

    # The marker is still recognised as a capacity fact — the new key
    # does not change what counts as a marker.
    from capacity_wait import parse_capacity_marker

    assert parse_capacity_marker({"reason_detail": reason_detail}) is not None


def test_the_marker_of_a_signal_without_readings_still_parses():
    """A marker with no rows is still a marker.

    The rows are evidence; the marker is the claim.  A signal that
    carries no readings must not produce a detail that the phase rule
    stops recognising.
    """
    from agent import AutonomousAgent
    from capacity_wait import parse_capacity_marker

    class _TaskManager:
        def set_stop_reason(self, reason: str, detail: str) -> None:
            return None

    class _Logger:
        def __getattr__(self, name: str) -> Any:
            def _noop(*args: Any, **kwargs: Any) -> None:
                return None

            return _noop

    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.logger = _Logger()
    agent.task_manager = _TaskManager()
    agent._quota_wait_requested = False

    reason_detail = agent._stop_reason_for_quota_wait(
        QuotaWaitExhausted(providers=["p1"], waited_sec=0.0),
        task=SimpleNamespace(id="t1"),
        attempt=1,
        max_attempts=1,
    )

    marker = json.loads(reason_detail)
    assert marker["readings"] == []
    assert parse_capacity_marker({"reason_detail": reason_detail}) is not None


# ---------------------------------------------------------------------------
# The probe event
# ---------------------------------------------------------------------------


def test_the_probe_event_carries_the_readings():
    """The probe's own log line says what each meter said.

    The probe is the moment the reading is taken, so it is the one
    place where the raw rows are still available — before a verdict
    narrows them down to a verdict about the chain.
    """
    import quota_watchdog

    class _Logger:
        def __init__(self) -> None:
            self.events: List[Dict[str, Any]] = []

        def info(self, event: str, message: str, **kwargs: Any) -> None:
            self.events.append({"event": event, "data": kwargs.get("data")})

    logger = _Logger()
    watchdog = quota_watchdog.QuotaWatchdog(fetch=lambda: {})
    watchdog._log_probe(
        logger=logger,
        scene="quota_resume_sweep",
        blocked=["MiniMax Token Plan Apple"],
        reading=_quota_map(EXHAUSTED, OPEN),
        shared=False,
    )

    data = logger.events[0]["data"]
    rows = list(data.get("readings") or [])
    assert len(rows) == 2, (
        f"the probe event must carry every provider's reading (got {data!r})"
    )
    assert rows[0]["provider"] == "MiniMax Token Plan Apple"
    assert rows[0]["exhausted"] is True
    assert rows[1]["provider"] == "MiniMax Token Plan Huawei"
    assert rows[1]["remaining_pct"] == 42.5


def test_the_signal_rebuilt_from_a_fact_carries_the_readings():
    """The parent's rebuild of the child's fact keeps the readings.

    The child cannot raise an exception in the parent — it says so with
    a fact, and the parent rebuilds the typed signal from that fact. A
    rebuild that dropped the readings would park the round with the
    evidence gone, and the park line would say "the chain ran dry" with
    nothing behind it.
    """
    from routes.verification import _quota_exhaustion_signal_from_fact

    readings = [
        {
            "provider": "MiniMax Token Plan Huawei",
            "exhausted": True,
            "remaining_pct": 0.0,
            "exhausted_tier": "five_hour",
            "resets_at": "2026-12-19T09:30:00+00:00",
            "unreadable": False,
        },
    ]
    signal = _quota_exhaustion_signal_from_fact({
        "providers": ["MiniMax Token Plan Huawei"],
        "wait_kind": "window",
        "wait_sec": 6203.0,
        "waited_sec": 0.0,
        "readings": readings,
    })

    assert signal.readings == readings
    assert signal.kind == "window"
    assert signal.wait_sec == pytest.approx(6203.0)
