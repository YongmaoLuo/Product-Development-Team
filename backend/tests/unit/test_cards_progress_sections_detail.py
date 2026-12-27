"""Unit tests for the context sections of ``build_progress_sections``.

The scheduler page's plan-detail panel has to answer the same questions
the Feishu card answers — *what is running right now*, *what is waiting
to be picked up*, *what finished lately*, *what is waiting on what*,
*what did the verification round say*, *what failed and why* and *what
was skipped* — and it must not grow a second phrasing of them. The
wording lives in the card's section builders, and the panel renders
those builders' output.

These tests pin the sections that complete the structured progress
area:

  * ``in_progress`` — the running tasks, as ``id`` / ``title`` rows;
  * ``pending`` — the waiting tasks, as ``id`` / ``title`` rows;
  * ``recent_completed`` — the tasks that finished lately, as ``id`` /
    ``title`` / ``status`` rows with the mark the card put in front of
    them;
  * ``blocked`` — the tasks an upstream failure holds up, as ``id`` /
    ``title`` / ``dep`` / ``state`` rows;
  * ``verification`` — the round's status, number, bound and stop
    reason, and the VPs that failed it;
  * ``failure`` — the failed tasks as ``id`` / ``title`` / ``reason`` /
    ``attempt`` / ``max_attempts`` rows;
  * ``skipped`` — the skipped tasks as ``id`` / ``title`` rows;

and the rules around them: the sections come out in a fixed order, every
section's wording is the card builder's own wording, a section whose
data is absent does not appear at all, the card's own rendering of the
three shared blocks has not moved, and the verification section's
terminal judgement is the one :func:`notifications.cards.build_card`
makes — the plan's *phase* is never a source for it.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from notifications import cards
from notifications.cards import build_progress_sections


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _payload(**overrides: Any) -> Dict[str, Any]:
    """A plan-status-shaped payload carrying every kind of context."""
    payload: Dict[str, Any] = {
        "plan_id": "p1",
        "current_phase": "verification_failed",
        "summary": {
            "state": {"current_phase": "verification_failed"},
            "tasks": {"total": 4, "completed": 1, "failed": 1},
        },
        "execution": {
            "tasks": [
                {"id": "1-1", "title": "写门禁", "status": "in_progress"},
                {
                    "id": "1-2", "title": "跑测试", "status": "failed",
                    "failure_reason": "断言失败",
                },
                {
                    "id": "1-3", "title": "发布", "status": "pending",
                    "depends_on": ["1-2"],
                },
                {
                    "id": "1-4", "title": "收尾", "status": "pending",
                    "depends_on": ["1-3"],
                },
            ],
        },
        "verification": {
            "verification_status": "failed",
            "verification_round": 2,
            "max_rounds": 4,
            "stop_reason": "same_failure_repeated_after_max_attempts",
            "failed_vps": ["VP-2"],
            "vps": [{"id": "VP-2", "title": "端口"}],
        },
    }
    payload.update(overrides)
    return payload


def _kinds(sections: List[Dict[str, Any]]) -> List[str]:
    return [section["kind"] for section in sections]


def _section(
    sections: List[Dict[str, Any]], kind: str,
) -> Optional[Dict[str, Any]]:
    for section in sections:
        if section["kind"] == kind:
            return section
    return None


def _local(stamp: str) -> str:
    """一个 UTC 戳 → 本地时区的 ``MM-DD HH:MM``（现算，不写死时区）。

    **没有时区的戳按 UTC 读** —— 写侧永远带偏移，这个分支只为旧数据，
    与 ``cards._task_clock`` 的读法一致（否则卡片与断言会差一个时区）。
    """
    from datetime import datetime, timezone

    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().strftime("%m-%d %H:%M")


def _plan_status(verification_status: str, phase: str = "verification_failed") -> Any:
    """A snapshot carrying one verification status — the card's input.

    The phase is the payload's own, so the card and the panel are
    looking at the same snapshot: the card renders its body from the
    snapshot it is handed, and the panel renders its body from the
    snapshot its own context carries.

    2026-12-27: the phase also decides the card's WINDOW — a
    verification phase shows the verification blocks, an execution phase
    shows the task blocks.  The panel shows both.
    """
    from plan_status import PlanStatus

    return PlanStatus(
        plan_id="p1",
        phase=phase,
        verification_status=verification_status,
        verification_round=2,
        verification_max_rounds=4,
        execution_in_flight=False,
        verification_in_flight=False,
        tasks={},
    )


def _card_text(card: Dict[str, Any]) -> str:
    """Everything the card rendered, as one string.

    2026-12-28: the card speaks Card JSON 2.0 (its body is under
    ``body.elements``) and its detail sections are FOLDED into
    ``collapsible_panel`` — a folded section is still ON the card, so
    the text is read out of the panels too.
    """
    return "\n".join(cards._section_text_lines(card["body"]["elements"]))


# ---------------------------------------------------------------------------
# The context sections
# ---------------------------------------------------------------------------


def _activity_payload(**overrides: Any) -> Dict[str, Any]:
    """A payload carrying the three shared execution blocks.

    It has a running task, a waiting task, a task that finished (with
    the stamp that says when), a failed task and a skipped one — so
    every block has something to show.
    """
    payload = _payload(
        summary={
            "state": {"current_phase": "verification_failed"},
            "tasks": {
                "total": 5, "completed": 1, "failed": 1,
                "pending": 1, "skipped": 1,
            },
        },
        execution={
            "tasks": [
                {"id": "1-1", "title": "写门禁", "status": "in_progress"},
                {
                    "id": "1-2", "title": "跑测试", "status": "completed",
                    "end_ts": "2026-12-25 10:00:00",
                },
                {
                    "id": "1-3", "title": "发布", "status": "failed",
                    "end_ts": "2026-12-25 11:00:00",
                    "failure_reason": "断言失败",
                },
                {"id": "1-4", "title": "收尾", "status": "skipped"},
                {
                    "id": "1-5", "title": "验收", "status": "pending",
                    "depends_on": ["1-3"],
                },
            ],
        },
    )
    payload.update(overrides)
    return payload


def _card_with_activity() -> Dict[str, Any]:
    """The card for the same plan — the panel's other surface.

    2026-12-27: the card is built in the EXECUTION window (phase
    ``executing``), because that is the window that carries the three
    shared blocks.  The panel shows every section; the card shows the
    window the plan is in.
    """
    payload = _activity_payload()
    return cards.build_card(
        "p1",
        _plan_status("failed", phase="executing"),
        summary=payload["summary"],
        execution_progress=payload["execution"],
        verification_progress=payload["verification"],
    )


def test_in_progress_section_lists_running_tasks():
    """The running tasks are listed with their id and their title."""
    sections = build_progress_sections(_payload())

    in_progress = _section(sections, "in_progress")
    assert in_progress is not None, "a payload with a running task has one"
    assert in_progress["items"] == [{"id": "1-1", "title": "写门禁"}]

    # The wording is the card's own running-tasks block.
    assert "写门禁" in in_progress["text"]
    assert "🔄 **正在执行：**" in in_progress["text"]


def test_pending_section_lists_waiting_tasks():
    """The waiting tasks are listed with their id and their title."""
    sections = build_progress_sections(_activity_payload())

    pending = _section(sections, "pending")
    assert pending is not None, "a payload with a waiting task has one"
    assert pending["items"] == [{"id": "1-5", "title": "验收"}]
    assert pending["title"] == "📋 等待中的任务："

    # The wording is the card's own waiting block.
    assert "📋 **等待中的任务：**" in pending["text"]
    assert "- `[1-5]` 验收" in pending["text"]


def test_recent_completed_section_lists_finished_tasks():
    """The tasks that finished lately are listed, newest last."""
    sections = build_progress_sections(_activity_payload())

    recent = _section(sections, "recent_completed")
    assert recent is not None, "a payload with a finished task has one"
    # 2026-12-27: 每行带上**结束时间** —— 完成的与失败的都带。
    assert recent["items"] == [
        {
            "id": "1-2", "title": "跑测试", "status": "completed",
            "icon": "✅", "end_ts": "2026-12-25 10:00:00",
        },
        {
            "id": "1-3", "title": "发布", "status": "failed", "icon": "❌",
            "end_ts": "2026-12-25 11:00:00",
        },
    ]
    assert recent["title"] == "📜 最近完成活动："

    # The wording is the card's own activity block.
    assert "📜 **最近完成活动：**" in recent["text"]
    assert (
        f"- ✅ `[1-2]` 跑测试 · {_local('2026-12-25 10:00:00')}"
        in recent["text"]
    )
    assert (
        f"- ❌ `[1-3]` 发布 · {_local('2026-12-25 11:00:00')}"
        in recent["text"]
    )


def test_skipped_section_lists_skipped_tasks():
    """The skipped tasks are listed with their id and their title."""
    sections = build_progress_sections(_activity_payload())

    skipped = _section(sections, "skipped")
    assert skipped is not None, "a payload with a skipped task has one"
    # 2026-12-27: 行上带结束时间；这个被跳过的任务**没有**结束时间，
    # 那个字段是空的 —— 那一行与从前逐字相同。
    assert skipped["items"] == [
        {"id": "1-4", "title": "收尾", "end_ts": ""},
    ]
    assert skipped["title"] == "⏭ 跳过的任务："

    # The wording is the card's own skipped block.
    assert "**⏭ 跳过的任务：**" in skipped["text"]
    assert "• `[1-4]` 收尾" in skipped["text"]


def test_the_shared_blocks_are_the_cards_own_wording():
    """The three shared blocks say what the card says, word for word.

    The panel and the card are two surfaces of one plan: the panel's
    section text must be a part of the card's own rendering, not a
    sentence written beside it.
    """
    sections = build_progress_sections(_activity_payload())
    card_text = _card_text(_card_with_activity())

    for kind in ("pending", "recent_completed", "skipped"):
        section = _section(sections, kind)
        assert section is not None, kind
        assert section["text"] in card_text, (
            f"the {kind} section says something the card does not say:\n"
            f"  panel: {section['text']!r}\n"
            f"  card:  {card_text!r}"
        )


def test_the_cards_own_blocks_did_not_move():
    """The card renders the three blocks exactly as it rendered them.

    2026-12-25: the waiting / recently-finished / skipped blocks moved
    into shared helpers so that the plan-detail panel could render the
    same ones.  The card's own wording must not have moved with them —
    the lines below are frozen, character for character.

    2026-12-27: the finished rows carry the **end time** of the task —
    the operator reads a task row to judge how long things took, and
    the failed row is the one that needs it most.  The expected clocks
    are computed, not typed: a card that showed the wrong local time
    would be worse than one that showed none.
    """
    card_text = _card_text(_card_with_activity())

    assert "📋 **等待中的任务：**\n- `[1-5]` 验收" in card_text, card_text
    assert (
        "📜 **最近完成活动：**\n"
        f"- ✅ `[1-2]` 跑测试 · {_local('2026-12-25 10:00:00')}\n"
        f"- ❌ `[1-3]` 发布 · {_local('2026-12-25 11:00:00')}"
    ) in card_text, card_text
    assert "**⏭ 跳过的任务：**\n• `[1-4]` 收尾" in card_text, card_text


def test_blocked_section_lists_waiting_and_failed_deps():
    """A blocked task says which dep holds it — and whether it failed."""
    sections = build_progress_sections(_payload())

    blocked = _section(sections, "blocked")
    assert blocked is not None, "a payload with blocked tasks has one"
    assert blocked["items"] == [
        {"id": "1-3", "title": "发布", "dep": "1-2", "state": "failed"},
        {"id": "1-4", "title": "收尾", "dep": "1-3", "state": "waiting"},
    ]

    assert "**🚧 被阻塞的待执行任务：**" in blocked["text"]
    assert "• `1-3` 发布　↳ 被 [`1-2`] 阻塞（失败）" in blocked["text"]
    assert "• `1-4` 收尾　↳ 等待 [`1-3`]" in blocked["text"]


def test_verification_section_carries_round_and_failed_vps():
    """The verification section carries the round's facts and the VPs."""
    sections = build_progress_sections(_payload())

    verification = _section(sections, "verification")
    assert verification is not None, "a payload with verification has one"
    assert verification["status"] == "failed"
    assert verification["round"] == 2
    assert verification["max_rounds"] == 4
    assert verification["stop_reason"] == (
        "same_failure_repeated_after_max_attempts"
    )
    assert verification["failed_vps"] == [{"id": "VP-2", "title": "端口"}]
    assert verification["text"], "the section carries the card's wording"


def test_failure_section_lists_failed_task_reason():
    """A failed task is listed with the reason it failed."""
    sections = build_progress_sections(_payload())

    failure = _section(sections, "failure")
    assert failure is not None, "a payload with a failed task has one"
    assert len(failure["items"]) == 1

    item = failure["items"][0]
    assert item["id"] == "1-2"
    assert item["title"] == "跑测试"
    assert item["reason"] == "断言失败"
    assert item["attempt"] == 1
    assert item["max_attempts"] >= 1

    # The wording is the card's own failure detail.
    assert "**❌ 失败任务详情：**" in failure["text"]
    assert "• `[1-2]` 跑测试" in failure["text"]
    assert "└─ 断言失败" in failure["text"]


def test_absent_data_emits_no_section():
    """A section whose data is absent does not appear at all."""
    # Neither an execution nor a verification.
    sections = build_progress_sections({
        "plan_id": "p1",
        "current_phase": "executing",
        "summary": {"tasks": {"total": 1, "completed": 1}},
    })
    kinds = _kinds(sections)
    assert "in_progress" not in kinds, kinds
    assert "blocked" not in kinds, kinds
    assert "verification" not in kinds, kinds
    assert "failure" not in kinds, kinds

    # An execution with nothing running, nothing blocked, nothing failed.
    sections = build_progress_sections(_payload(execution={
        "tasks": [{"id": "1-1", "title": "已完成", "status": "completed"}],
    }))
    kinds = _kinds(sections)
    assert "blocked" not in kinds, kinds
    assert "failure" not in kinds, kinds
    # The running-tasks section is the execution part's own section: it is
    # there, and it says that nothing is running.
    in_progress = _section(sections, "in_progress")
    assert in_progress is not None, kinds
    assert in_progress["items"] == []
    # The verification section is a different kind of data — it stays.
    assert "verification" in kinds, kinds


def test_section_text_comes_from_builders():
    """Every section's wording is the card builder's own wording."""
    payload = _payload()
    sections = build_progress_sections(payload)
    context = cards._progress_context(payload)

    in_progress = _section(sections, "in_progress")
    assert in_progress["text"] == "\n".join(cards._section_text_lines(
        cards._in_progress_tasks_section(
            context["task_progress"], context["activity"],
        )
    ))

    blocked = _section(sections, "blocked")
    assert blocked["text"] == "\n".join(cards._section_text_lines(
        cards._blocked_tasks_section(context["execution"])
    ))

    failure = _section(sections, "failure")
    assert failure["text"] == "\n".join(cards._section_text_lines(
        cards._failed_tasks_section(context["execution"])
    ))

    verification = _section(sections, "verification")
    # The payload's round failed, so the wording is the terminal one —
    # the judgement the section itself makes, spelled out here so the
    # comparison below is against a known value and not against
    # whatever the implementation happens to do.
    is_terminal = "failed" in cards._VERIFICATION_TERMINAL_STATUSES
    # 2026-12-28: the section is rendered with the round's liveness —
    # the same reading the panel uses, so the two surfaces show the
    # same round's evidence (or the same absence of it).
    _v_live = context.get("verification_in_flight")
    if _v_live is None:
        _v_live = cards._verification_round_live(context["verification"])
    assert verification["text"] == "\n".join(cards._section_text_lines(
        cards._verification_sections(
            context["verification"], is_terminal, context["status"],
            verification_in_flight=bool(_v_live),
        )
    ))


def test_verification_is_terminal_matches_build_card():
    """The terminal judgement is the one ``build_card`` makes.

    2026-12-27: the 「📋 历史轮次」 line is GONE — it repeated the
    header.  What the card still says about the round is the progress
    bar and the VP lists, and the panel's verification section is the
    card's own wording.
    """
    for verification_status, terminal in (
        ("passed", True),
        ("failed", True),
        ("loop_stopped", True),
        ("running", False),
    ):
        payload = _payload(verification_status=verification_status)
        sections = build_progress_sections(payload)
        verification = _section(sections, "verification")
        assert verification is not None, verification_status
        assert verification["status"] == verification_status.lower()

        # The card decides the same thing from the same snapshot field.
        card = cards.build_card(
            "p1",
            _plan_status(verification_status),
            verification_progress=payload["verification"],
        )
        card_text = _card_text(card)
        # The REMOVED line is 「🔄 当前轮次：round N/M（status = …）」.
        # The stuck-state guidance block still NAMES the round — it says
        # the round ENDED, which is the disambiguation the removed line
        # used to provide.
        assert "当前轮次：round" not in card_text, verification_status
        assert "历史轮次：round" not in card_text, verification_status
        # The verdict is in the header, and it is the terminal one.
        title = card["header"]["title"]["content"]
        if terminal:
            assert "验证" in title, (title, verification_status)

        # And the panel says what the card says.
        assert verification["text"] in card_text, verification_status


def test_verification_status_falls_back_to_the_progress_payload():
    """A payload with no snapshot status reads the round's own status."""
    payload = _payload()
    assert "verification_status" not in payload, payload

    sections = build_progress_sections(payload)
    verification = _section(sections, "verification")
    assert verification is not None
    assert verification["status"] == "failed"
    assert verification["round"] == 2
    assert verification["max_rounds"] == 4
    assert verification["stop_reason"] == (
        "same_failure_repeated_after_max_attempts"
    )

    # The plan's PHASE is not a source for any of it: the phase here
    # says the plan failed its verification, and the round's status is
    # what the section reports.
    card = cards.build_card(
        "p1",
        _plan_status("failed"),
        verification_progress=payload["verification"],
    )
    assert "❌ 验证失败" in card["header"]["title"]["content"]


def test_section_order_is_fixed():
    """The sections come out in the card's order."""
    sections = build_progress_sections(_activity_payload())

    assert _kinds(sections) == [
        "status",
        "phase",
        "task_progress",
        "in_progress",
        "pending",
        "recent_completed",
        "blocked",
        "verification",
        "failure",
        "skipped",
    ]
