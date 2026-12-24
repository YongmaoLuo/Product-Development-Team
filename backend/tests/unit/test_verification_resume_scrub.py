"""2026-09-14: verification resume must not bleed the previous
cycle's repair_tasks into the new round's card.

Reported: the plan's card showed round-4 repair tasks from a
PREVIOUS execution cycle on the CURRENT round-1 verification card.

Root cause chain:

  * The previous cycle's ``_verification_legacy_state`` (including the
    round-close ``repair_tasks`` payload) is persisted to disk as the
    plan's verification runtime state.
  * On server restart, ``_recover_verification_states`` spread the
    persisted dict back into ``_verification_legacy_state`` wholesale —
    ``repair_tasks`` included.
  * When the operator later restarted execution + verification, the
    ``/start`` handler's ``setdefault`` preserved those stale fields
    for the auto-fix path, and the card rendered them under the new
    round number.

Fixes pinned here:

  * ``_recover_verification_states`` scrubs ``repair_tasks`` when
    rebuilding the in-memory entry (pending RP-* work is NOT lost —
    the auto-loop re-reads it from ``plan_tasks`` via
    ``_get_pending_repair_tasks``).
  * The card's ``_verification_sections`` drops repair tasks whose
    ``round`` is greater than the displayed round (defensive; see
    test_verification_card_routing.py for the card-level pins).

2026-11-25 (the state-authority migration) — the contract moved:

  * Old contract: the recovered entry was spread back into
    ``server._verification_state``.
  * New contract: it is spread back into
    ``server._verification_legacy_state`` — the container the
    production writers use for a round's own facts.
    ``server._verification_state`` is the HANDLE registry now: a record
    there carries the process, the role, the generation, the token and
    the plan directory, and nothing else.  The scrub itself is
    unchanged — the same ``repair_tasks`` are dropped, the same round
    and status survive.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import server as _server_mod
from plan_state import PlanState


class TestRecoverVerificationStateScrub(unittest.TestCase):
    """A recovered running-cycle entry must not carry the interrupted
    cycle's repair_tasks."""

    def test_recovery_drops_stale_repair_tasks(self):
        plan_id = "plan-resume-scrub"
        stale = {
            "plan_id": plan_id,
            "verification_status": "running",
            "verification_round": 4,
            "verification_max_rounds": 5,
            "results": {"pytest_summary": "1 failed",
                        "llm_findings": "", "performance_metrics": {}},
            "repair_tasks": [
                {"id": "R4-1", "title": "旧周期的修复任务",
                 "round": 4, "status": "pending"},
            ],
            "updated_at": "2026-09-13T02:00:00",
        }
        with tempfile.TemporaryDirectory() as td:
            # 2026-12-24 (terminal-state guards): recovery reads the
            # plan's phase and fails closed unless it is whitelisted, so
            # the fixture is a real plan directory sitting on
            # ``verification_running`` (the interrupted round's phase).
            plan_dir = Path(td) / plan_id
            plan_dir.mkdir()
            PlanState(plan_dir).force_set_phase("verification_running")
            with mock.patch.object(
                _server_mod, "_load_verification_runtime_state",
                return_value=stale,
            ), mock.patch.object(
                _server_mod, "_verification_legacy_state", {},
            ) as _vs, mock.patch.object(
                _server_mod, "PLANS_DIR",
            ) as _plans:
                _plans.exists.return_value = True
                _plans.iterdir.return_value = [plan_dir]
                _server_mod._recover_verification_states(_plans)

        recovered = _vs.get(plan_id)
        self.assertIsNotNone(recovered, "plan must be recovered")
        self.assertEqual(recovered.get("repair_tasks"), [])
        self.assertIsNone(recovered.get("orchestrator"))
        self.assertIsNone(recovered.get("thread"))
        # Round / status survive — only the per-cycle content is scrubbed.
        self.assertEqual(recovered.get("verification_round"), 4)

    def test_recovery_ignores_non_running_state(self):
        """Terminal persisted states are NOT loaded into memory."""
        plan_id = "plan-terminal-not-recovered"
        with tempfile.TemporaryDirectory() as td:
            plan_dir = Path(td) / plan_id
            plan_dir.mkdir()
            PlanState(plan_dir).force_set_phase("verification_running")
            with mock.patch.object(
                _server_mod, "_load_verification_runtime_state",
                return_value={"verification_status": "failed",
                              "repair_tasks": [{"id": "R2-1"}]},
            ), mock.patch.object(
                _server_mod, "_verification_legacy_state", {},
            ) as _vs, mock.patch.object(
                _server_mod, "PLANS_DIR",
            ) as _plans:
                _plans.exists.return_value = True
                _plans.iterdir.return_value = [plan_dir]
                _server_mod._recover_verification_states(_plans)

        self.assertNotIn(plan_id, _vs)


if __name__ == "__main__":
    unittest.main()
