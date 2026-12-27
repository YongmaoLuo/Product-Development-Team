"""A resumed round keeps the tree it picked; a fresh round syncs.

**The failure this file exists to prevent** (2026-12-27).  Every time
the upstream merged a pull request, ``origin/main`` moved on.  The
backend was restarted while a verification round was in flight — and a
resumed round started by **syncing the base into the tree it was
verifying**.  So one round ran over two trees:

* the round's scope record (``verification_round_scope.json``) named the
  HEAD from **before** the merge — it was written before the preflight;
* the verdicts the round had already reached (on the pre-merge tree)
  were read as the round's own conclusions;
* the verification points that had not run yet ran on the **post-merge**
  tree;
* and every merge brought a round of merge audit with it — fourteen
  merges, audited one after the other, about 115 minutes.

The decision (2026-12-27, the user's second call): *"我把当前轮次做完，
至少可以基于咱们的非合并的代码验证我们本地功能的有效性"* — so the
resumed round finishes on the tree it picked, and the drift is left to
the **close gate**: the round ends, the gate sees that the base moved,
merges it in once, and the next round re-runs only the verification
points the merge touched (the reuse criterion in
:mod:`verification_round_scope`).

What is pinned here:

* a **resumed** round's round-start preflight does not sync at all —
  ``base_drift.check_and_merge_base`` is not called, so the tree does
  not move;
* a **fresh** round's round-start preflight still syncs;
* the round's scope record names the tree the round actually verified:
  after a fresh round's merge, it is the **post-merge** HEAD;
* "resumed" is decided by the **instance**, not by ``resume`` and not
  by the round number: a brand new round 2 is a brand new round, and a
  resumed round 1 is a resumed round 1.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from types import SimpleNamespace

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import base_drift  # noqa: E402
import verification_agent  # noqa: E402
from tests.app_source import find_def  # noqa: E402
from verification_round_scope import (  # noqa: E402
    load_round_instances,
    record_round_scope,
)


PLAN_DIR_NAME = "plan-20261227"


def _dotted(node) -> str:
    """``self.foo.bar`` for the call target of a call expression."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


class _FakePersistence:
    """The persistence surfaces the round touches."""

    def __init__(self) -> None:
        self.events = []
        self.reports = []

    def write_verification_point_log(self, vp_id, event_type, data):
        self.events.append((vp_id, event_type, data))

    def update_report(self, report_data):
        self.reports.append(report_data)


def _orchestrator(tmp_path: Path):
    """An orchestrator carrying only what the round-start preflight reads."""
    orch = verification_agent.Orchestrator.__new__(
        verification_agent.Orchestrator
    )
    orch.project_dir = tmp_path
    orch.plan_dir = tmp_path / PLAN_DIR_NAME
    orch.plan_dir.mkdir(parents=True, exist_ok=True)
    orch.persistence = _FakePersistence()
    orch._current_round = 1
    orch._last_base_drift_report = None
    return orch


def _stub_the_round(orch):
    """Make the round reach the preflight and stop there.

    The round's own bookkeeping is not what this file tests — it is
    stubbed so the test can look at the one thing that is.
    """
    orch._clear_verification_state_files = lambda: None
    orch._freshness_cache = SimpleNamespace(clear=lambda: None)
    orch._rebuild_coordinator = SimpleNamespace(clear=lambda: None)
    orch._freshness_coordinator = SimpleNamespace(clear=lambda: None)
    orch._run_merge_audit_preflight = lambda: None
    orch._run_binary_freshness_preflight = lambda: None


# ---------------------------------------------------------------------------
# "Resumed" is decided by the instance
# ---------------------------------------------------------------------------


def test_an_instance_that_already_ran_is_a_resumed_round(tmp_path):
    """An instance that knows its own commit has already run.

    That is the signal: the scope record's ``head_sha`` is written when
    a round starts, so an instance that carries one is an instance a
    round already used — and a round that is handed such an instance is
    **continuing** it.
    """
    orch = _orchestrator(tmp_path)
    record_round_scope(orch.plan_dir, 1, instance=7, head_sha="a" * 40)

    assert orch._round_continues_existing_instance(7) is True


def test_a_freshly_allocated_instance_is_not_a_resumed_round(tmp_path):
    """A brand new instance has never run — so it is not a resume."""
    orch = _orchestrator(tmp_path)
    # The allocator writes the instance into the document, with nothing
    # but its round number.
    from verification_round_scope import allocate_round_instance

    instance = allocate_round_instance(orch.plan_dir, 1, resume=False)

    assert orch._round_continues_existing_instance(instance) is False


def test_the_round_number_does_not_decide(tmp_path):
    """A brand new round 2 is a brand new round, whatever its number says.

    ``resume=True`` is the verdict cache's flag — a fresh round 2 has it
    too — and the round number is not an identity (the counter is reset
    when the plan's rounds are reset).  Only the instance is.
    """
    orch = _orchestrator(tmp_path)
    from verification_round_scope import allocate_round_instance

    instance = allocate_round_instance(orch.plan_dir, 2, resume=False)

    assert orch._round_continues_existing_instance(instance) is False


def test_no_instance_is_not_a_resumed_round(tmp_path):
    """No instance at all → the round allocates one → it is fresh."""
    orch = _orchestrator(tmp_path)

    assert orch._round_continues_existing_instance(0) is False


# ---------------------------------------------------------------------------
# The round-start preflight
# ---------------------------------------------------------------------------


def test_a_resumed_round_does_not_sync_the_base(tmp_path, monkeypatch):
    """A resumed round's preflight does not touch the base at all.

    The tree the round picked is the tree it verifies.  Merging the base
    in at the start would move that tree in the middle of the round:
    the scope record would name one tree and the verdicts would belong
    to another.
    """
    orch = _orchestrator(tmp_path)
    _stub_the_round(orch)
    record_round_scope(orch.plan_dir, 1, instance=7, head_sha="a" * 40)

    calls = []

    def _refuse(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("the base drift check must not run")

    monkeypatch.setattr(base_drift, "check_and_merge_base", _refuse)

    blocked = orch._run_base_drift_preflight(merge_base=False)

    assert blocked is None
    assert calls == []
    events = [event for _, event, _ in orch.persistence.events]
    assert "base_drift_deferred" in events


def test_a_fresh_round_still_syncs_the_base(tmp_path, monkeypatch):
    """A fresh round has no tree to keep, so it syncs as it always did."""
    orch = _orchestrator(tmp_path)
    _stub_the_round(orch)

    calls = []

    def _check(project_dir, **kwargs):
        calls.append((project_dir, kwargs))
        return base_drift.BaseDriftReport(
            status=base_drift.STATUS_NONE,
            base_ref="origin/main",
            base_sha="b" * 40,
            behind=0,
            ahead=0,
            mode="repair",
        )

    monkeypatch.setattr(base_drift, "check_and_merge_base", _check)

    blocked = orch._run_base_drift_preflight()

    assert blocked is None
    assert len(calls) == 1


def test_the_scope_record_names_the_tree_the_round_verified(tmp_path):
    """After a fresh round's merge, the scope record names the merged HEAD.

    The record is written when the round starts — **before** the
    preflight — so it used to name the pre-merge HEAD: a tree that is
    not the one the round verified.  The round re-records it after the
    preflight, so the head it names is the head the round is about.

    And the re-record does **not** throw the baseline away: the
    instance's own ``prev_head_sha`` is kept, so the change set stays
    "what changed since the last round" and not "what changed since
    nothing".

    The baseline is kept because its **lineage was verified** -- that is
    the condition the ledger now states.  A baseline nobody checked may be
    another tree entirely, and keeping it is how one wrong baseline
    survives every later round.
    """
    orch = _orchestrator(tmp_path)

    # What the round writes when it starts: the tree before the merge.
    record_round_scope(
        orch.plan_dir, 1, instance=3, head_sha="pre-merge-head",
        prev_head_sha="previous-round-head", lineage="verified",
    )
    # What the round writes again after the preflight merged the base in.
    record_round_scope(
        orch.plan_dir, 1, instance=3, head_sha="post-merge-head",
    )

    instances = load_round_instances(orch.plan_dir)
    assert instances[3]["head_sha"] == "post-merge-head"
    # The baseline is kept — a re-record is not a fresh start.
    assert instances[3]["prev_head_sha"] == "previous-round-head"


def test_the_round_records_its_scope_after_the_preflight():
    """The re-record sits **after** the merge, not before it.

    A record written before the merge names the tree the merge is about
    to replace — which is the defect this file is about.
    """
    found = find_def("run_full_verification")
    calls = [
        node for node in ast.walk(found.node) if isinstance(node, ast.Call)
    ]
    preflight = [
        c for c in calls if _dotted(c.func) == "self._run_base_drift_preflight"
    ]
    scope = [
        c for c in calls if _dotted(c.func) == "self._record_round_scope"
    ]

    assert preflight, "the round no longer runs the base-drift preflight"
    assert scope, "the round no longer records its scope"
    assert scope[-1].lineno > preflight[0].lineno, (
        f"the scope record must be written after the merge "
        f"({preflight[0].lineno}), it sits at {scope[-1].lineno}"
    )
