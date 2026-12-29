"""A dispatch that was cut off is resumed; a dispatch that finished is not.

The defect this file nails
--------------------------
The plan's session sidecar recorded **which conversation** a plan was
using, but never recorded **whether the work using it finished**.  The
two are different questions, and the second one is the one a restart
needs:

* a **finished** operation leaves its session id behind on purpose (the
  PRD refine re-opens the conversation that wrote the document), so the
  id's presence says nothing about interruption;
* an **interrupted** operation has to be distinguishable from a
  finished one, or a restart cannot tell "this agent was cut off" from
  "this agent answered".

Before this change there was no such record at all, so the answer to
"which agent was interrupted?" only surfaced when some component
happened to need its own key again — which is not an answer a restart
can give.

What this pins
--------------
1. The session id is on disk **before** the dispatch goes out (a
   dispatch that is cut off never returns, so a write-back after it
   would never run).
2. An interrupted dispatch is **resumed** by the next entry into that
   operation — the same session, not a new one.
3. A **finished** operation leaves no in-flight record, so the next
   entry into it is a **fresh** conversation.  This is the
   "显式重新生成不能错误复用旧会话" half of the contract: the refine's
   right to re-open the writing conversation and the regeneration's
   right to start a new one are both preserved, because they are two
   different records.
4. The startup scan turns those records into a **list of interrupted
   agents** — a list that is on disk and can be asked for, not a fact
   that only lives in memory.

The reverse controls are in the same file: a session write must not
erase an in-flight record (they are two sections of one file), and a
sidecar that cannot be read must degrade to a fresh session rather than
raise.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from dispatch_sessions import (  # noqa: E402
    finish_dispatch,
    interrupted_dispatches,
    open_dispatch_session,
)
from plan_sessions import (  # noqa: E402
    KEY_PRD,
    load_inflight,
    load_inflight_record,
    load_session_id,
    save_session_id,
    sessions_path,
)


# ---------------------------------------------------------------------------
# The mechanism
# ---------------------------------------------------------------------------


def test_the_session_id_is_on_disk_before_the_dispatch_goes_out(tmp_path):
    """The record is written first, because the dispatch may never return.

    A dispatch that is cut off never comes back, so a write-back after
    it would never run.  The id has to be on disk while the dispatch is
    still in flight.
    """
    session = open_dispatch_session(
        tmp_path, key=KEY_PRD, kind="prd_generation",
    )

    record = load_inflight_record(tmp_path, KEY_PRD)
    assert record is not None, (
        "the dispatch's session id must be recorded before the dispatch "
        "goes out"
    )
    assert record["session_id"], "the record must name the session"
    assert record["kind"] == "prd_generation"
    assert session.pinned_session_id == record["session_id"]
    assert session.stage == "pinned"


def test_an_interrupted_dispatch_is_resumed_by_the_next_entry(tmp_path):
    """The next entry re-opens the conversation the cut-off one was in.

    This is the whole point of the record: the second entry has to know
    which session to continue, and that session has to be the one the
    interrupted dispatch was really running under.
    """
    first = open_dispatch_session(
        tmp_path, key=KEY_PRD, kind="prd_generation",
    )
    pinned = first.pinned_session_id

    # The dispatch was killed: it never reached its terminal state, so
    # nothing cleared the record.
    second = open_dispatch_session(
        tmp_path, key=KEY_PRD, kind="prd_generation",
    )

    assert second.stage == "resumed", (
        "a dispatch that never finished must be resumed, not restarted"
    )
    assert second.session_id == pinned
    assert second.pinned_session_id is None, (
        "a session that exists is re-opened, not created"
    )


def test_a_finished_dispatch_leaves_no_record_and_the_next_is_fresh(tmp_path):
    """A finished operation must not look like an interrupted one.

    And the next generation of the same document must be a **new**
    conversation — the PRD refine's right to re-open the writing
    conversation and the regeneration's right to start a new one are two
    different records, and this is the second one.
    """
    first = open_dispatch_session(
        tmp_path, key=KEY_PRD, kind="prd_generation",
    )
    # The dispatch reported the id it ran under — what the real tool
    # writes back onto the handle at every dispatch.
    first.session_id = first.pinned_session_id
    finish_dispatch(tmp_path, KEY_PRD, first, record_key=KEY_PRD)

    assert load_inflight_record(tmp_path, KEY_PRD) is None, (
        "a finished dispatch must not leave an in-flight record behind"
    )
    # The id that produced the document is still recorded — that is the
    # refine's contract, and it is untouched by this change.
    assert load_session_id(tmp_path, KEY_PRD) == first.pinned_session_id

    second = open_dispatch_session(
        tmp_path, key=KEY_PRD, kind="prd_generation",
    )
    assert second.stage == "pinned", (
        "a second generation is a new conversation, not a continuation "
        "of the previous one"
    )
    assert second.pinned_session_id != first.pinned_session_id


def test_a_session_write_does_not_erase_the_in_flight_record(tmp_path):
    """The two records are two sections of one file, and one must not
    eat the other.

    The session write is the refine's contract; the in-flight record is
    the interruption signal.  A write of either must leave the other
    alone, or an interrupted agent becomes invisible the moment
    something else records a session.
    """
    open_dispatch_session(tmp_path, key=KEY_PRD, kind="prd_generation")
    save_session_id(tmp_path, "interview", "an-interview-session")

    assert load_inflight_record(tmp_path, KEY_PRD) is not None, (
        "recording another session must not erase the in-flight record"
    )
    assert load_session_id(tmp_path, "interview") == "an-interview-session"


def test_an_unreadable_sidecar_degrades_to_a_fresh_session(tmp_path):
    """A corrupt sidecar costs the record, never the dispatch."""
    sessions_path(tmp_path).write_text("{not json", encoding="utf-8")

    session = open_dispatch_session(
        tmp_path, key=KEY_PRD, kind="prd_generation",
    )

    assert session.stage == "pinned"
    assert session.pinned_session_id


def test_the_interrupted_list_names_the_dispatch(tmp_path):
    open_dispatch_session(
        tmp_path, key=KEY_PRD, kind="prd_generation",
    )

    rows = interrupted_dispatches(tmp_path)

    assert len(rows) == 1
    assert rows[0]["key"] == KEY_PRD
    assert rows[0]["kind"] == "prd_generation"
    assert rows[0]["session_id"]


# ---------------------------------------------------------------------------
# The startup scan
# ---------------------------------------------------------------------------


def _plan_tree(tmp_path: Path, plan_id: str = "plan-a") -> Path:
    plans_dir = tmp_path / "plans"
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True)
    return plans_dir


def test_the_scan_names_the_interrupted_agents(tmp_path):
    """The scan answers "which agent was interrupted?" from the disk."""
    from restart_scan import scan_interrupted_agents

    plans_dir = _plan_tree(tmp_path)
    open_dispatch_session(
        plans_dir / "plan-a", key=KEY_PRD, kind="prd_generation",
    )

    rows = scan_interrupted_agents(plans_dir)

    assert len(rows) == 1, rows
    assert rows[0]["plan_id"] == "plan-a"
    assert rows[0]["key"] == KEY_PRD
    assert rows[0]["kind"] == "prd_generation"
    assert rows[0]["session_id"]
    assert rows[0]["source"] == "session_sidecar"


def test_the_scan_ignores_a_finished_dispatch(tmp_path):
    """An empty list is an answer: "nothing was interrupted"."""
    from restart_scan import scan_interrupted_agents

    plans_dir = _plan_tree(tmp_path)
    session = open_dispatch_session(
        plans_dir / "plan-a", key=KEY_PRD, kind="prd_generation",
    )
    finish_dispatch(plans_dir / "plan-a", KEY_PRD, session)

    assert scan_interrupted_agents(plans_dir) == []


def test_the_scan_names_the_executor_tasks_of_the_pause_checkpoint(tmp_path):
    """The shutdown checkpoint names the executor's tasks — and the
    session each was running under."""
    from restart_scan import scan_interrupted_agents

    plans_dir = _plan_tree(tmp_path)
    plan_dir = plans_dir / "plan-a"
    (plan_dir / "pause_state.json").write_text(
        json.dumps({
            "version": 1,
            "kind": "execution",
            "paused_at": "2026-12-29T00:00:00Z",
            "reason": "server_shutdown",
            "interrupted_tasks": [{
                "task_id": "task:7",
                "status": "in_progress",
                "phase": "coding",
                "session_id": "a-task-session",
                "paused_at": "2026-12-29T00:00:00Z",
                "strategy": "session_resume",
                "reason": "session_id_available",
            }],
            "unfinished_tasks": [],
        }),
        encoding="utf-8",
    )

    rows = scan_interrupted_agents(plans_dir)

    assert len(rows) == 1, rows
    assert rows[0]["kind"] == "executor_task"
    assert rows[0]["key"] == "task:7"
    assert rows[0]["session_id"] == "a-task-session"
    assert rows[0]["source"] == "pause_checkpoint"


def test_the_scan_names_the_vp_attempts_that_never_finished(tmp_path):
    """A verification point's attempt record is cleared when the attempt
    ends, so a leftover key is an attempt that was cut off."""
    from restart_scan import scan_interrupted_agents

    plans_dir = _plan_tree(tmp_path)
    plan_dir = plans_dir / "plan-a"
    save_session_id(plan_dir, "vp:1:VP-015", "a-vp-session")
    save_session_id(plan_dir, "prd", "a-prd-session")

    rows = scan_interrupted_agents(plans_dir)

    vp_rows = [row for row in rows if row["source"] == "vp_session_sidecar"]
    assert len(vp_rows) == 1, rows
    assert vp_rows[0]["key"] == "vp:1:VP-015"
    assert vp_rows[0]["session_id"] == "a-vp-session"
    assert vp_rows[0]["kind"] == "vp_attempt"
    # The PRD's session id is not an attempt record — it is the refine's
    # contract, and it must not show up as an interrupted agent.
    assert [row for row in rows if row["key"] == "prd"] == []


def test_the_scan_writes_the_list_out(tmp_path):
    """The list has to survive the process that found it."""
    from restart_scan import (
        interrupted_path,
        read_interrupted_file,
        scan_and_record,
    )

    plans_dir = _plan_tree(tmp_path)
    open_dispatch_session(
        plans_dir / "plan-a", key=KEY_PRD, kind="prd_generation",
    )

    scan_and_record(plans_dir)

    assert interrupted_path(plans_dir / "plan-a").exists()
    stored = read_interrupted_file(plans_dir / "plan-a")
    assert len(stored) == 1
    assert stored[0]["key"] == KEY_PRD


def test_the_scan_of_an_empty_tree_is_empty(tmp_path):
    from restart_scan import scan_interrupted_agents

    plans_dir = tmp_path / "plans"
    plans_dir.mkdir()

    assert scan_interrupted_agents(plans_dir) == []


def test_a_stale_list_is_overwritten_with_an_empty_one(tmp_path):
    """The written list must never disagree with the live answer.

    A plan whose interrupted agents have since finished keeps a file
    that still names them, while the live scan answers "nothing is
    interrupted" — two answers to the same question that disagree.
    """
    from restart_scan import (
        interrupted_path,
        read_interrupted_file,
        scan_and_record,
    )

    plans_dir = _plan_tree(tmp_path)
    plan_dir = plans_dir / "plan-a"
    open_dispatch_session(
        plan_dir, key=KEY_PRD, kind="prd_generation",
    )
    scan_and_record(plans_dir)
    assert len(read_interrupted_file(plan_dir)) == 1

    # The agent finishes: the operation reached its terminal state, so
    # the in-flight record is gone.
    session = open_dispatch_session(
        plan_dir, key=KEY_PRD, kind="prd_generation",
    )
    session.session_id = session.pinned_session_id
    finish_dispatch(plan_dir, KEY_PRD, session)

    scan_and_record(plans_dir)

    assert interrupted_path(plan_dir).exists()
    assert read_interrupted_file(plan_dir) == [], (
        "the written list must not keep naming an agent that finished"
    )


def test_a_clean_plan_gets_no_file(tmp_path):
    """No file for a plan that never had one: the answer "nothing was
    interrupted" needs no file, and writing one into every plan
    directory on every boot would cost one fsync per plan."""
    from restart_scan import interrupted_path, scan_and_record

    plans_dir = _plan_tree(tmp_path)

    scan_and_record(plans_dir)

    assert not interrupted_path(plans_dir / "plan-a").exists()
