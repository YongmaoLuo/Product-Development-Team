"""A suspended finishing stage must not park the plan on an earlier report.

What this file witnesses
------------------------
The finishing stage (收尾阶段) writes **no** report when an item waits for
a human: it is suspended, not finished, and a report that claimed a
terminal status would be a lie about a stage that has not finished.

But the report of an **earlier** run may still be on disk — the run that
failed.  Reading that file back after this run suspended the stage says
"the stage failed", parks the plan at ``postprocess_failed`` and closes
the question that is in fact still open.  The report on disk is the
older truth; the answer this run has in hand is the newer one.

So the run's own result is what the plan's phase follows.  A
``terminal_status`` of ``None`` in it means "suspended, waiting for a
human": nothing at all is written — no terminal record, no phase change,
no phase event.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: ``verification_loop`` imports it and ``server`` imports
# back, so importing the inner one first trips the cycle.
import server as srv  # noqa: E402
import verification_loop as vl  # noqa: E402

from notifications import state_events  # noqa: E402


#: The plan every case runs under.
PLAN_ID = "p-settle-postprocess"


@pytest.fixture
def armed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """Arm the module and capture every terminal record and phase event.

    Attributes:
        plan_dir: The plan's directory.
        terminals: Every terminal record the code wrote.
        events: Every ``publish_safe`` call, as ``(kind, plan_id, payload)``.
    """
    plans_root = tmp_path / "plans"
    plans_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(srv, "PLANS_DIR", plans_root)

    terminals: List[Tuple[Any, ...]] = []

    def _record_terminal(
        plan_id: str, status: str, stop_reason: Optional[str], **kwargs: Any
    ) -> None:
        terminals.append((plan_id, status, stop_reason, kwargs))

    monkeypatch.setattr(srv, "_record_verification_terminal", _record_terminal)

    events: List[Tuple[str, str, Dict[str, Any]]] = []

    def _publish(kind: str, plan_id: str, **payload: Any) -> None:
        events.append((kind, plan_id, payload))

    monkeypatch.setattr(state_events, "publish_safe", _publish)

    plan_dir = plans_root / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)

    return SimpleNamespace(
        plan_dir=plan_dir,
        terminals=terminals,
        events=events,
    )


def _write_stale_failed_report(plan_dir: Path) -> Path:
    """Write the terminal report of an earlier, failed run.

    Args:
        plan_dir: The plan's directory.

    Returns:
        The path of the report that was written.
    """
    path = plan_dir / "postprocess_report.json"
    path.write_text(
        json.dumps(
            {
                "spec_sha256": "0" * 64,
                "terminal_status": "postprocess_failed",
                "items": [
                    {
                        "id": "publish-notes",
                        "verdict": "FAIL",
                        "evidence_excerpt": "",
                        "audit": {
                            "action": "发布说明",
                            "command": ["echo", "ok"],
                            "target": "notes",
                        },
                    },
                ],
                "failure_context_ref": None,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def test_suspended_run_does_not_park_the_plan_from_a_stale_report(
    armed: SimpleNamespace,
) -> None:
    """This run suspended → the plan stays in ``post_processing``.

    The report on disk is the earlier run's failure.  This run's own
    answer says the stage is suspended (an item waits for a human), so
    the plan is parked nowhere: the phase stays ``post_processing`` and
    no failed terminal record is written.
    """
    ps = srv.PlanState(armed.plan_dir)
    ps.force_set_phase("post_processing")
    _write_stale_failed_report(armed.plan_dir)

    vl._settle_postprocess_phase(
        PLAN_ID,
        armed.plan_dir,
        {
            "spec_sha256": "0" * 64,
            "terminal_status": None,
            "items": [],
            "failure_context_ref": None,
        },
    )

    assert armed.terminals == [], (
        "a suspended stage writes no terminal record at all — the records "
        f"are {armed.terminals!r}"
    )
    assert armed.events == [], (
        f"a suspended stage publishes no phase event — {armed.events!r}"
    )
    assert srv.PlanState(armed.plan_dir).get_current_phase() == (
        "post_processing"
    ), "the plan stays where a stage that has not finished belongs"
