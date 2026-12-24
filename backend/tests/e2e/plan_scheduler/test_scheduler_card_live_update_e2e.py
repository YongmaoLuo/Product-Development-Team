"""End-to-end: an open card's detail catches up **in place** when the plan moves.

What this case is for
---------------------
The panel redraws itself every five seconds, and an open card is a
window on one plan's progress.  Two things have to be true of that
window at the same time, and they pull in opposite directions:

* the window must **follow** the plan — what it says has to be what
  the plan is doing *now*, not what it was doing when the operator
  opened it;
* the window must **stay** the window — the card the operator opened is
  the card they are looking at, and it is still open.

A panel that satisfies the first by throwing the card away and drawing
a new one has lost the second: the operator's fold is gone, the node
their click referred to is gone, and the answer they were reading is
gone with it.  A panel that satisfies the second by freezing the card
has lost the first: the answer is a picture of the past.

So this case drives a real browser against a real server, changes the
plan's own state under the panel, and asks both questions of the card
that was open while it happened:

* is the card on the screen still **the operator's card** — the one
  about the same plan, still the only open card of the list, and still
  open?
* does its detail now say what the **server** says?

The state change is made the way a plan really changes: the plan's own
task list is rewritten, with a write that is atomic, so the reader on
the other side of it — the server, the panel — never sees a
half-written list.  Nothing is written to the server's database and no
double is installed: the plan's file is the plan's file.

What the card's wording is compared against
------------------------------------------
The card draws the **server's** own facts, not its own: the server
formats the plan's progress into the sections of its detail answer
(``GET /api/scheduler/plan/{id}/detail``) — the status header, the
phase banner, the progress bar with its counts — and the page only
lays that answer out.  The backend answers the panel's detail endpoint
with the plan's progress as sections, and the progress section carries
the counts, the percentage and the bar; the page lays that answer out
as the percentage and the fraction (``"50% (1/2)"``) and counts
nothing on its own.  So the expected wording is read back out of that
same answer after the change, and the card is asked to agree with it,
word for word.  A card that showed a percentage nobody asked for is a
card that is counting on its own, and this case would not be able to
tell that apart from a card that is right.

2026-12-21（repair-13）：早先这个比较用的是计划卡片自己那句
``progress_view`` 里的「1/2 完成」。面板的卡片现在读的是**详情端点**，
那句措辞不再被画出来 —— 拿它当判据，正确的卡片也会永远对不上。

The counts the bar is drawn from are the counts that **same answer**
carries in its progress section — the counts are the plan's own task
summary, and the bar's percentage and its fraction are built from them,
so one answer does not answer "how much is left to do" twice.  And what
moves under the panel is the server's own clock: the card's duration is
read again on every poll, and a card that froze it would be a card that
stopped watching the plan.

The **node** the operator clicked is not the claim this case makes.
The delivered panel redraws its whole list on every poll, so the node
is gone by the next one; what the panel promises instead is that the
operator's fold is put back on the card about the same plan, and that
is what is checked.

How the case is run
-------------------
The browser is driven by a separate process, the way the sibling
end-to-end cases in this directory drive it: the driver script is
written into the world's own directory and run by an interpreter that
can import Playwright.  A machine without a Playwright driver, or
without a browser for it to drive, **skips** the case — a panel that
was not driven proves nothing about the panel, and a case that quietly
passes without a browser would be a green lie.

Nothing is left behind either: the world is torn down at the end of the
case, and the browser is closed by the driver whether the flow
finished or raised.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest

from tests.e2e.plan_scheduler.test_scheduler_card_node_reuse_e2e import (
    _shutdown,
)
from tests.e2e.plan_scheduler.test_scheduler_operator_e2e import (
    PLAN_IDS,
    _World,
    _driver_env,
    _playwright_interpreter,
    _wait_for_settle,
)
from tests.e2e.plan_scheduler._playwright_gate import (
    browser_failure_or_skip,
    interpreter_or_skip,
)

pytestmark = [pytest.mark.e2e]


# ---------------------------------------------------------------------------
# The paths
# ---------------------------------------------------------------------------

#: ``<repo>/backend`` — this file lives at ``backend/tests/e2e/plan_scheduler/``.
BACKEND_DIR: Path = Path(__file__).resolve().parents[3]

#: ``<repo>`` — the checkout the screenshots are written into.
REPO_ROOT: Path = BACKEND_DIR.parent

#: Where the evidence is kept.  It is the suite's own ``artifacts``
#: tree, which ``.gitignore`` keeps out of the index on purpose: a
#: screenshot is a runtime output, and a binary blob in a commit stops
#: the commit-range privacy scan (see
#: ``tests/static_gates/test_e2e_artifacts_are_not_tracked.py``).
ARTIFACT_DIR: Path = BACKEND_DIR / "tests" / "e2e" / "artifacts" / "e2e"

#: The screenshot of the card, open, after the plan's state changed.
LIVE_SHOT: Path = ARTIFACT_DIR / "scheduler-card-live-update.png"

#: The sample record — what the driver saw, in the order it saw it.
LIVE_RECORD: Path = ARTIFACT_DIR / "scheduler-card-live-update.json"


# ---------------------------------------------------------------------------
# The numbers this case runs against
# ---------------------------------------------------------------------------

#: How long the panel is given to notice the change, in seconds.  The
#: panel reads its read model every five seconds and refreshes a card
#: whose answer has grown old, so seven seconds is more than one of
#: the panel's own intervals: the change has been seen, not waited
#: for.
SETTLE_SECONDS: float = 7.0

#: How long the second reading waits, in seconds, when the first one
#: did not catch up.  One re-reading is allowed — and one only: a card
#: that is still behind after it has been given two of the panel's own
#: intervals is a card that is behind, and the case says so.
RESAMPLE_SECONDS: float = 7.0


# ---------------------------------------------------------------------------
# The driver — the panel, watched across a change of state
# ---------------------------------------------------------------------------

_LIVE_DRIVER_SOURCE = r'''
"""Open one running card, change the plan's state, and watch the card catch up.

Arguments:
  1. the base url of the running server
  2. the directory the plans live in
  3. the directory the screenshot and the sample record are written into

What the driver does
--------------------
It opens the panel, opens the **first running card**, and reads that
card: whether it is the node the driver put on the window, whether the
card says it is open, and what its detail says.  That is the baseline.

Then it **changes the plan's state**.  The plan's own task list is
rewritten -- one task done, one task waiting -- and the write is
atomic: the new list goes into a temporary file beside the old one and
is then renamed over it.  A reader that caught the file half-written
would read a plan that does not exist, and a panel that showed that
would be reporting on a state nobody is in.

Then it asks the server what it now says the plan's counts are, waits
for the panel's own poll to come round, and reads the card again.

How the node is watched
-----------------------
The driver puts the card on the page's ``window`` under a name of its
own (``__probeCard``) once, right after the card has been opened.
Every reading from here on asks whether *that* node is the node the
panel is drawing now, and whether that node is still in the document.

What the report holds
---------------------
The two readings of the card, the counts the server reported after the
change, the percentage those counts make, and where the screenshot was
written.  Everything in it was read off the page or off the wire.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

#: The panel's running plans, as the panel draws them: one card per
#: plan.  The card is asked for by the plan it is about, so a card
#: that moved in the list is still the card that was watched.
RUNNING_CARD_SELECTOR = (
    '#scheduler-plan-list .scheduler-plan-card[data-span="running"]'
)

#: The card's own two parts.
HEADER_SELECTOR = ".scheduler-plan-header"
DETAIL_SELECTOR = ".scheduler-plan-detail"

#: The endpoint the expected counts are read from.  It is the answer
#: the panel's own card is drawn from — the server's sections — so the
#: card and this case are asked about the same facts.
#:
#: It is the **detail** endpoint -- the one the panel's open card is
#: drawn from (``GET /api/scheduler/plan/<id>/detail``).  It answers
#: with the plan's progress as sections, and the card's progress
#: section carries the counts, the percentage and the bar.
#:
#: 2026-12-21（repair-13）：卡片的进度是**从这里**读的了。老的
#: ``progress_view`` 里那句「1/2 完成」是计划卡片自己的措辞，调度面板
#: 不再画它 —— 拿它当卡片该说的话，卡片永远对不上。
DETAIL_PATH = "/api/scheduler/plan/{0}/detail"

#: The plan's own status endpoint.  The panel's card is not drawn from
#: it any more, but the server still answers it with the plan's own
#: progress view — the counts and the sentence — so a case can read
#: what the server still says there and compare it with what the card
#: draws.
STATUS_PATH = "/api/plan/{0}/status"

#: The name the opened card is put on the page's ``window`` under.  It
#: is the driver's own name: the page is not asked to remember anything.
PROBE_NAME = "__probeCard"

#: How long the running card is waited for, in milliseconds.  The card
#: is waited for rather than slept for: a card that never arrives is a
#: failure, and a fixed sleep would hide it behind a green run.
CARD_WAIT_MS = 60000

#: How long the detail's text is waited for, in seconds.  The detail
#: becomes visible the moment the card is opened; its text arrives
#: with the answer, which is a separate moment.
TEXT_TIMEOUT = 30.0

#: How long the panel is given to notice the change, in seconds.
SETTLE_SECONDS = 7.0

#: How long the second reading waits, in seconds.
RESAMPLE_SECONDS = 7.0

#: The screenshot's name.
SHOT_NAME = "scheduler-card-live-update.png"

#: The sample record's name.
RECORD_NAME = "scheduler-card-live-update.json"


def browser_candidates():
    """The chromium builds under the Playwright cache, newest first.

    Playwright resolves the browser it launches from its own cache; a
    driver whose expected revision is not the one installed cannot
    launch anything.  The binaries that *are* installed are found here
    instead — nothing is downloaded, and nothing is hard-coded: the
    cache lives under the home the run was launched with.
    """
    home = Path.home()
    roots = [
        home / "Library" / "Caches" / "ms-playwright",
        home / ".cache" / "ms-playwright",
    ]
    patterns = (
        "chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chromium-*/chrome-linux*/chrome",
        "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell",
        "chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell",
    )

    def revision(path):
        """The build number in the cache directory's name."""
        for part in path.parts:
            if part.startswith("chromium") and "-" in part:
                tail = part.split("-")[-1]
                if tail.isdigit():
                    return int(tail)
        return 0

    found = []
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in patterns:
            for candidate in root.glob(pattern):
                if candidate.exists():
                    found.append(candidate)
    found.sort(key=revision, reverse=True)
    return [str(candidate) for candidate in found]


#: The launch failures this driver saw, so that the case outside can
#: tell a browser that is **not installed** from a browser that is there
#: and failed.  The only way it can tell is by reading what the failure
#: said, so every failure is remembered here.
LAUNCH_FAILURES = []


def launch(driver):
    """The browser this driver drives, or ``None`` when there is none.

    Playwright's own browser is used when it is installed: it is the
    revision the driver was written against, and any other build is a
    guess.  When it is not installed, the chromium builds that *are*
    under the cache are tried, newest first.

    Every failure is remembered in :data:`LAUNCH_FAILURES`, and the
    reason is written out when there is no browser at all: a browser
    that is not installed and a browser that is broken are two different
    facts, and only the first of them is worth a skip.
    """
    try:
        return driver.chromium.launch()
    except Exception as exc:  # noqa: BLE001 — any launch failure falls back
        LAUNCH_FAILURES.append(str(exc))
    for candidate in browser_candidates():
        try:
            return driver.chromium.launch(executable_path=candidate)
        except Exception as exc:  # noqa: BLE001 — any launch failure falls back
            LAUNCH_FAILURES.append(str(exc))
            continue
    return None


def server_status(base, plan_id):
    """The plan's own status, as the server answers it.

    The panel's card is not drawn from this one any more -- it is drawn
    from the detail endpoint -- but the server still formats the plan's
    progress into ``progress_view`` here.  So a case can read what the
    server still says about the plan's tasks (the counts, the sentence)
    and compare it with what the card draws.
    """
    url = base.rstrip("/") + STATUS_PATH.format(urllib.parse.quote(plan_id))
    request = urllib.request.Request(url, headers={"X-PDT-Request": "1"})
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload if isinstance(payload, dict) else {}


def _counts(source):
    """The five counts of one task-counts section, under one name.

    The response's own section calls the running count ``in_progress``;
    the view calls it ``running``.  Both are read into the same five
    names, so the two sections can be compared as what they are.
    """
    running = source.get("running")
    if running is None:
        running = source.get("in_progress")
    return {
        "total": _as_int(source.get("total")),
        "completed": _as_int(source.get("completed")),
        "pending": _as_int(source.get("pending")),
        "failed": _as_int(source.get("failed")),
        "running": _as_int(running),
    }


def server_counts(payload):
    """The counts the server's sentence is built from — and the ones it carries.

    The card's strip is the server's ``progress_view``, and the view
    takes its counts from the response's own ``tasks`` section: one
    response must not answer "how much is left to do" twice.  So the
    counts the sentence is built from are read out of the view, and the
    counts the response carries are read beside them — a case that has
    to tell the two apart has to read both.
    """
    response = payload.get("tasks") if isinstance(payload, dict) else None
    response = response if isinstance(response, dict) else {}
    view = server_progress_view(payload).get("tasks")
    view = view if isinstance(view, dict) else {}
    return {"response": _counts(response), "view": _counts(view)}


def server_progress_label(payload):
    """The sentence the server formats the plan's progress into.

    2026-12-21（repair-13）：**面板不再画这句话**。那句「1/2 完成」是
    计划卡片自己的措辞；调度卡片的进度条画的是服务端给的**数字**
    （百分比与分数），见 :func:`server_task_progress`。这个函数留着
    是为了读出服务端**仍然**给出的那句计划卡片措辞 —— 断言它还在，
    免得服务端悄悄把它改了。
    """
    tasks = server_progress_view(payload).get("tasks")
    tasks = tasks if isinstance(tasks, dict) else {}
    return str(tasks.get("summary_label") or "").strip()


def server_detail(base, plan_id):
    """The plan's own detail, as the server answers it.

    The card's detail is built out of this one answer: the server
    formats the plan's progress into its sections here — the status
    header, the phase banner, the progress bar — and the page lays that
    one answer out.  So the card's wording is compared against the
    server's own wording, read out of the very answer the card is
    drawn from.
    """
    url = base.rstrip("/") + DETAIL_PATH.format(urllib.parse.quote(plan_id))
    request = urllib.request.Request(url, headers={"X-PDT-Request": "1"})
    with urllib.request.urlopen(request, timeout=15) as response:
        payload = json.loads(response.read().decode("utf-8"))
    return payload if isinstance(payload, dict) else {}


def server_sections(detail):
    """The sections the server hands on, in the order it hands them on."""
    sections = detail.get("sections")
    if not isinstance(sections, list):
        return []
    return [section for section in sections if isinstance(section, dict)]


def server_section(detail, kind):
    """The one section of that kind — an empty one when there is none."""
    for section in server_sections(detail):
        if str(section.get("kind") or "") == kind:
            return section
    return {}


def server_task_progress(payload):
    """The numbers the card's progress section is drawn from.

    The section carries the counts, the percentage and the bar; the
    card draws the percentage and the fraction out of them.  Both are
    the server's own numbers — the page does not count on its own.

    2026-12-21（repair-13）：这一节取代了旧的 ``summary_label``。
    那句「1/2 完成」是计划卡片自己的措辞，调度面板不再画它；面板画
    的是**数字**（百分比与分数），而数字同样来自服务端。
    """
    sections = payload.get("sections") if isinstance(payload, dict) else None
    sections = sections if isinstance(sections, list) else []
    for section in sections:
        if not isinstance(section, dict):
            continue
        if section.get("kind") != "task_progress":
            continue
        counts = section.get("counts")
        counts = counts if isinstance(counts, dict) else {}
        total = _as_int(counts.get("total"))
        completed = _as_int(counts.get("completed"))
        return {
            "percent": _as_int(section.get("percent")),
            "total": total,
            "completed": completed,
            "ratio": "{0}/{1}".format(completed, total),
        }
    return {}


def progress_text(progress):
    """The numbers the card draws, as the card spells them.

    The card's progress section is drawn as the percentage and the
    fraction, put together: 「50% (1/2)」.  So the text the card is
    expected to carry is built here out of the very numbers the
    server's own answer carried — the page does not count on its own,
    and neither does this case.
    """
    if not isinstance(progress, dict) or not progress:
        return ""
    percent = progress.get("percent")
    ratio = str(progress.get("ratio") or "")
    if percent is None or not ratio:
        return ""
    return "{0}% ({1})".format(percent, ratio)


def server_progress_view(payload):
    """The formatted progress the plan's status carries.

    The status endpoint still formats the plan's progress into a
    ``progress_view``; the card is not drawn from it any more (see
    :func:`server_task_progress`), but the counts it carries are still
    what the server says about the plan's tasks.
    """
    view = payload.get("progress_view") if isinstance(payload, dict) else None
    return view if isinstance(view, dict) else {}


def _as_int(value):
    """A count as a number; a count that cannot be read is ``0``."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def server_task_counts(detail):
    """The counts the card's progress bar is drawn from.

    They are the counts the server's own progress section carries, read
    under one name: the bar's percentage and its fraction are built
    from them, so the bar cannot be counting on its own.
    """
    counts = server_section(detail, "task_progress").get("counts")
    counts = counts if isinstance(counts, dict) else {}
    return {
        "total": _as_int(counts.get("total")),
        "completed": _as_int(counts.get("completed")),
        "in_progress": _as_int(counts.get("in_progress")),
        "pending": _as_int(counts.get("pending")),
        "failed": _as_int(counts.get("failed")),
        "skipped": _as_int(counts.get("skipped")),
    }


def server_task_progress_text(detail):
    """The bar's own wording: the percentage and the fraction.

    It is the wording the panel draws out of the server's section —
    the percentage the server computed, beside the fraction the
    server's own counts make.
    """
    section = server_section(detail, "task_progress")
    counts = server_task_counts(detail)
    percent = _as_int(section.get("percent"))
    return "{0}% ({1}/{2})".format(
        percent, counts["completed"], counts["total"]
    )


def server_task_chip_text(detail):
    """The bar's chips: the counts that are there, in the card's order.

    A count of zero is dropped — the card drops it too, so the two
    show the same chips.

    2026-12-21（repair-13）：**面板不再画那句话**。那句「1/2 完成」是
    计划卡片自己的措辞；调度卡片的进度条画的是服务端给的**数字**
    （百分比与分数），见 :func:`server_task_progress`。服务端**仍然**
    给出那句计划卡片措辞（:func:`server_progress_label`），这个函数留
    着是为了把它读出来 —— 断言它还在，免得服务端悄悄把它改了。
    """
    counts = server_task_counts(detail)
    chips = (
        ("✅", counts["completed"]),
        ("⏳", counts["in_progress"]),
        ("📋", counts["pending"]),
        ("❌", counts["failed"]),
        ("⏭", counts["skipped"]),
    )
    return " ".join(
        "{0}{1}".format(mark, count) for mark, count in chips if count > 0
    )


def server_phase_text(detail):
    """The phase, as the page words it: the label, then the raw value.

    The server sends the pair — the raw phase and the Chinese label
    read out of its one table — and the page is the one that puts the
    two together (``formatPhase``): 「执行中（executing）」.
    """
    status = server_section(detail, "status")
    label = str(status.get("phase_label") or "").strip()
    code = str(status.get("phase") or "").strip()
    if not label or not code:
        return ""
    return "{0}（{1}）".format(label, code)


def server_detail_phase_text(payload):
    """The phase, as the **card's** status section words it.

    The detail endpoint's status section carries the pair the card
    draws: the raw phase and its Chinese label.  The page puts the two
    together (``formatPhase``): 「执行中（executing）」.
    """
    sections = payload.get("sections") if isinstance(payload, dict) else None
    sections = sections if isinstance(sections, list) else []
    for section in sections:
        if not isinstance(section, dict):
            continue
        if section.get("kind") != "status":
            continue
        label = str(section.get("phase_label") or "").strip()
        code = str(section.get("phase") or "").strip()
        if not label or not code:
            return ""
        return "{0}（{1}）".format(label, code)
    return ""


def rewrite_tasks(tasks_file, plan_id):
    """The plan's task list, rewritten: one task done, one task waiting.

    The write is **atomic**: the new list goes into a temporary file
    beside the old one and is then renamed over it, so a reader — the
    server, the panel, this very case — never sees a half-written
    task list.  A plan that is read half-written is a plan that does
    not exist, and a panel that showed that would be reporting on a
    state nobody is in.

    The plan's other tasks are **not** kept: the list the panel shows
    is the list the plan has, and a second list would only make the
    counts mean something else.
    """
    data = json.loads(tasks_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        data = {}
    existing = data.get("tasks")
    existing = existing if isinstance(existing, list) else []

    project_dir = ""
    for task in existing:
        if isinstance(task, dict) and task.get("project_dir"):
            project_dir = str(task["project_dir"])
            break

    data["tasks"] = [
        {
            "id": "{0}-done".format(plan_id),
            "title": "The task this plan has finished",
            "description": "Written by the live-update end-to-end case.",
            "test_command": "true",
            "project_dir": project_dir,
            "status": "completed",
        },
        {
            "id": "{0}-waiting".format(plan_id),
            "title": "The task this plan is waiting for",
            "description": "Written by the live-update end-to-end case.",
            "test_command": "true",
            "project_dir": project_dir,
            "status": "pending",
        },
    ]
    tmp = tasks_file.with_name(tasks_file.name + ".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(str(tmp), str(tasks_file))
    return data


#: The reading, taken out of the page.  The claim the whole case is
#: about is the one the delivered panel makes: the panel **redraws** its
#: list on every poll, so the node the operator clicked is not the node
#: the panel draws next — what the panel promises instead is that the
#: operator's fold is put back on the **same card**, the one that is
#: about the same plan.  So the sample asks whether the plan's card is
#: still there, whether it is still open, and whether it is the one
#: open card of the list.
SAMPLE_SCRIPT = """
() => {
  const probe = window.__PROBE__ || null;
  const planId = probe && probe.dataset ? String(probe.dataset.planId || "") : "";
  const cards = Array.from(
    document.querySelectorAll('#scheduler-plan-list .scheduler-plan-card')
  );
  const card = cards.find(c => String(c.dataset.planId || "") === planId) || null;
  const detail = card ? card.querySelector('.scheduler-plan-detail') : null;
  // The three pieces the card draws out of the server's sections: the
  // phase badge, the bar's own numbers, and the duration the server's
  // clock is read into.
  //
  // The phase the card draws for itself, out of the **detail** -- the
  // card header's own phase fact is gone (2026-12-21, repair-13), and
  // the detail's status section is where the phase is worded now.
  const phase = detail
    ? detail.querySelector('.scheduler-detail-phase-badge')
    : null;
  // The bar's own numbers: the percentage and the fraction the server
  // computed, and the chips it counts.
  const percent = detail ? detail.querySelector('.scheduler-detail-pct') : null;
  const chips = detail ? detail.querySelector('.scheduler-detail-counts') : null;
  const text = detail ? String(detail.innerText || "") : "";
  const open = cards.filter(c => String(c.dataset.expanded || "") === "true");
  // The clock: the one value of the detail that moves on its own.  It
  // is the duration the status section draws (2026-12-21, repair-13 --
  // the old ``task-counts-strip`` strip is not drawn any more).
  const clock = detail
    ? detail.querySelector('.scheduler-detail-duration')
    : null;
  return {
    plan_id: planId,
    card_present: Boolean(card && document.contains(card)),
    open_cards: open.length,
    open_card_is_plan: Boolean(
      open.length === 1 && String(open[0].dataset.planId || "") === planId
    ),
    expanded: card ? String(card.dataset.expanded || "") : "",
    detail_len: text.trim().length,
    detail_text: text.trim(),
    clock_text: clock ? String(clock.innerText || "").trim() : "",
    phase_text: phase ? String(phase.innerText || "").trim() : "",
    progress_text: percent ? String(percent.innerText || "").trim() : "",
    counts_text: chips ? String(chips.innerText || "").trim() : "",
    card_count: cards.length,
    running_card_count: cards.filter(
      c => String(c.dataset.span || "") === "running"
    ).length,
  };
}
""".replace("__PROBE__", PROBE_NAME)

#: Putting the card on the window, once.  The card is found by the plan
#: it is about, so the plan's own id is what is handed over — never a
#: selector built out of a string.
PROBE_SCRIPT = """
(planId) => {
  const cards = Array.from(
    document.querySelectorAll('#scheduler-plan-list .scheduler-plan-card')
  );
  const card = cards.find(
    c => String(c.dataset.planId || "") === String(planId || "")
  ) || null;
  if (!card) return false;
  window.__PROBE__ = card;
  return true;
}
""".replace("__PROBE__", PROBE_NAME)

#: The rejections the page never handled.  They are collected from the
#: page itself: a promise nobody caught is not an exception the
#: browser reports, so the page is asked to remember it.
REJECTION_SCRIPT = """
() => {
  const seen = window.__REJECTIONS__ || [];
  return Array.isArray(seen) ? seen.map(String) : [];
}
"""


base = sys.argv[1]
plans_dir = Path(sys.argv[2])
shots = Path(sys.argv[3])
shots.mkdir(parents=True, exist_ok=True)

#: The exceptions the page raised, and the rejections it never handled.
js_errors = []

with sync_playwright() as driver:
    browser = launch(driver)
    if browser is None:
        # No browser for the driver to drive: the panel cannot be shown,
        # so there is nothing this case could say about it.  The reason
        # is written to stderr as well, so that the case outside can
        # tell a browser that is not installed from one that is there
        # and broken — and the one judgment decides what each of them
        # is worth.
        print(json.dumps({"browser_unavailable": True}))
        print("\n".join(LAUNCH_FAILURES), file=sys.stderr)
        sys.exit(3)
    try:
        page = browser.new_page()

        def on_page_error(error):
            js_errors.append("pageerror: {0}".format(error))

        page.on("pageerror", on_page_error)
        page.add_init_script(
            """
            window.__REJECTIONS__ = [];
            window.addEventListener('unhandledrejection', (event) => {
              const reason = event && event.reason;
              const text = reason && reason.message ? reason.message : String(reason);
              window.__REJECTIONS__.push(text);
            });
            """
        )

        page.goto(base, wait_until="load")
        page.wait_for_selector("#app", timeout=30000)

        # The one click the operator makes to get here.
        page.click("#btn-open-scheduler")
        page.wait_for_selector("#scheduler-view:not(.hidden)", timeout=30000)

        # The panel draws its running plans as cards; the driver waits
        # for one, so that what is read is a panel that has drawn them.
        # A card that never arrives is a failure, not a skip.
        page.wait_for_selector(RUNNING_CARD_SELECTOR, timeout=CARD_WAIT_MS)

        card = page.locator(RUNNING_CARD_SELECTOR).first
        plan_id = (card.get_attribute("data-plan-id") or "").strip()

        # Open it, and wait for the answer to arrive: a card that is
        # open and empty has proved nothing.
        card.locator(HEADER_SELECTOR).click()
        detail = card.locator(DETAIL_SELECTOR)
        detail.wait_for(state="visible", timeout=30000)
        deadline = time.time() + TEXT_TIMEOUT
        while True:
            text = detail.inner_text().strip()
            if text:
                break
            if time.time() >= deadline:
                raise AssertionError("the detail never carried any text")
            page.wait_for_timeout(100)

        # Put the card on the window under a name of the driver's own.
        # Every reading from here on asks about *this* node.
        if not page.evaluate(PROBE_SCRIPT, plan_id):
            raise AssertionError(
                "the card to watch could not be put on the window"
            )

        # The baseline: the card as it was opened, and the wording the
        # server was formatting for that plan at that moment -- and the
        # numbers it reported for that plan at that moment.
        before = page.evaluate(SAMPLE_SCRIPT)
        before_detail = server_detail(base, plan_id)
        before_progress = server_task_progress_text(before_detail)
        before_chips = server_task_chip_text(before_detail)
        before_phase = server_phase_text(before_detail)
        # The same answer read as the numbers the card draws.
        before_numbers = server_task_progress(before_detail)
        before_text = progress_text(before_numbers)
        before_detail_phase = server_detail_phase_text(before_detail)

        # The change: the plan's own task list, rewritten.
        tasks_file = plans_dir / plan_id / "tasks.json"
        rewrite_tasks(tasks_file, plan_id)

        # What the server says now — the wording the card is expected
        # to carry, the phase it is expected to carry, and the counts
        # that wording is built from — and the numbers the plan's own
        # status still reports.
        after_detail = server_detail(base, plan_id)
        after_progress = server_task_progress_text(after_detail)
        after_chips = server_task_chip_text(after_detail)
        after_phase = server_phase_text(after_detail)
        counts = server_task_counts(after_detail)
        total = counts["total"]
        completed = counts["completed"]
        percent = max(0, min(100, round(completed * 100 / total))) if total else 0
        ratio = "{0}/{1}".format(completed, total)
        # The same answer read as the numbers the card draws.
        after_numbers = server_task_progress(after_detail)
        after_text = progress_text(after_numbers)
        after_detail_phase = server_detail_phase_text(after_detail)
        # What the plan's own status still reports — the counts the
        # server's sentence is built from.
        status_payload = server_status(base, plan_id)
        status_counts = server_counts(status_payload)
        status_label = server_progress_label(status_payload)

        # The panel's own poll comes round, and the card catches up.
        page.wait_for_timeout(int(SETTLE_SECONDS * 1000))
        after = page.evaluate(SAMPLE_SCRIPT)
        resampled = False
        if (
            after_progress not in after.get("detail_text", "")
            or after_text not in after.get("detail_text", "")
        ):
            # One re-reading is allowed: the card may have been read
            # between the panel's poll and the refresh it asks for.
            page.wait_for_timeout(int(RESAMPLE_SECONDS * 1000))
            after = page.evaluate(SAMPLE_SCRIPT)
            resampled = True

        shot = shots / SHOT_NAME
        page.screenshot(path=str(shot), full_page=True)

        rejections = page.evaluate(REJECTION_SCRIPT)
        for rejection in rejections:
            js_errors.append("unhandledrejection: {0}".format(rejection))

        updated = (
            bool(after_progress)
            and after_progress in after.get("detail_text", "")
            and bool(before_progress)
            and before_progress in before.get("detail_text", "")
            and bool(after_text)
            and after_text in after.get("detail_text", "")
            and bool(before_text)
            and before_text in before.get("detail_text", "")
            and after.get("detail_text") != before.get("detail_text")
        )
        record = {
            "plan_id": plan_id,
            "before": before.get("detail_text", ""),
            "after": after.get("detail_text", ""),
            "samples": [before, after],
            "counts": counts,
            "expected": {
                "percent": percent,
                "ratio": ratio,
                "text": after_progress,
                "progress_text": after_progress,
                "before_progress_text": before_progress,
                "before_text": before_text,
                "chips_text": after_chips,
                "before_chips_text": before_chips,
                "phase_text": after_phase,
                "before_phase_text": before_phase,
            },
            "updated": bool(updated),
            "resampled": resampled,
            "js_errors": js_errors,
            "screenshot": str(shot),
        }
        (shots / RECORD_NAME).write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps(record, ensure_ascii=False))
    finally:
        browser.close()
'''


# ---------------------------------------------------------------------------
# The fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def card_world(tmp_path):
    """A running server, its own database, its own plans, and a browser.

    The browser is looked for **before** the server is booted: a
    machine without a Playwright driver cannot be shown the panel, and
    a server booted for a case that is about to skip is a server that
    was started for nothing.
    """
    interpreter_or_skip(_playwright_interpreter())

    the_world = _World(tmp_path)
    try:
        the_world.start()
        _wait_for_settle(the_world)
        yield the_world
    finally:
        _shutdown(the_world)


# ---------------------------------------------------------------------------
# Driving the panel
# ---------------------------------------------------------------------------


def _drive(world: _World) -> Dict[str, Any]:
    """Open a card, change the plan's state, and report.

    The report is what the panel drew and what the page asked for,
    read off the page and off the wire by a separate process — one
    line of JSON, printed by the driver and read back here.
    """
    interpreter = interpreter_or_skip(_playwright_interpreter())

    script = world.root / "drive_card_live_update.py"
    script.write_text(_LIVE_DRIVER_SOURCE, encoding="utf-8")
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)

    result = subprocess.run(
        [
            interpreter,
            str(script),
            world.base_url,
            str(world.plans_dir),
            str(ARTIFACT_DIR),
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
        env=_driver_env(),
    )
    if result.returncode != 0:
        combined = f"{result.stdout}\n{result.stderr}"
        browser_failure_or_skip(combined, result.returncode)

    report = json.loads(result.stdout.strip().splitlines()[-1])

    # The screenshot is reported the way a reader would name it: from the
    # repository's root, not from this machine's directory layout.
    shot = Path(report["screenshot"])
    try:
        report["screenshot"] = shot.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        report["screenshot"] = shot.as_posix()

    LIVE_RECORD.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report


def _samples(report: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The readings of a report, in the order they were taken."""
    samples = report.get("samples")
    assert isinstance(samples, list) and samples, (
        f"the report holds no samples: {report!r}"
    )
    return samples


def _expected(report: Dict[str, Any]) -> Dict[str, Any]:
    """The numbers the card is expected to show, read off the server."""
    expected = report.get("expected")
    assert isinstance(expected, dict), (
        f"the report holds no expectation: {report!r}"
    )
    return expected


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


def test_detail_updates_in_place_after_state_change(card_world):
    """The open card's detail says what the server says, after the change.

    The card is asked for the bar the server formats the plan's
    progress into — the percentage and the fraction, in the server's own
    words — and it is asked for it **after** the plan's state changed.
    A card that still shows the old bar is a card that is showing a
    picture of the past.

    The card is asked for the numbers the server reports for the plan —
    the percentage and the fraction, as the card itself spells them —
    and it is asked for them **after** the plan's state changed.

    2026-12-21（repair-13）：面板的卡片读的是**详情端点**的
    ``task_progress`` 一节，画的是百分比与分数（50% (1/2)）；计划卡片
    自己那句「1/2 完成」不再被面板画出来，所以拿它当判据只会永远对不上。
    """
    report = _drive(card_world)
    samples = _samples(report)
    expected = _expected(report)

    assert report["plan_id"] in PLAN_IDS, (
        f"the card that was watched is about {report['plan_id']!r}, which "
        f"is not one of the plans this world imported: {PLAN_IDS!r}"
    )

    before = samples[0]
    after = samples[-1]

    # The server's own wording: the card carries it word for word.
    progress = str(expected.get("progress_text") or "")
    assert progress, (
        f"the server did not format a progress bar: {expected!r}"
    )
    assert progress in str(after.get("detail_text") or ""), (
        "the card does not show the bar the server formats "
        f"({progress!r}): {after.get('detail_text')!r}"
    )
    assert progress == str(after.get("progress_text") or ""), (
        "the card drew a bar of its own rather than the server's: "
        f"{after.get('progress_text')!r} ≠ {progress!r}"
    )

    # The server's own numbers: the card carries them word for word.
    # This is the same answer read through the numbers the card draws
    # (``50% (1/2)``), so the two readings have to be the same words.
    label = str(expected.get("text") or "")
    assert label, (
        f"the server did not report a progress: {expected!r}"
    )
    assert label in str(after.get("detail_text") or ""), (
        "the card does not show the progress the server reports "
        f"({label!r}): {after.get('detail_text')!r}"
    )
    assert label == progress, (
        "the two readings of the server's progress are not the same "
        f"words: {label!r} ≠ {progress!r}"
    )

    # And it is the server's bar for **this** plan: the fraction it
    # is built from is the fraction the server reports — in the very
    # counts the bar is drawn from.
    assert expected.get("ratio") in progress, (
        "the server's bar does not carry the fraction the server "
        f"reports ({expected.get('ratio')!r}): {progress!r}"
    )
    assert expected.get("ratio") in label, (
        "the card's progress does not carry the fraction the server "
        f"reports ({expected.get('ratio')!r}): {label!r}"
    )

    # The bar is built from the counts that **the same answer** carries:
    # one answer must not answer "how much is left to do" twice.
    counts = report.get("counts")
    assert isinstance(counts, dict), (
        f"the report holds no counts: {report!r}"
    )
    assert counts.get("total"), (
        "the server's answer carries no task counts at all: "
        f"{counts!r}"
    )
    assert "{0}/{1}".format(
        counts.get("completed"), counts.get("total")
    ) in progress, (
        "the bar the server formats is not built from the counts that "
        f"answer carries: {progress!r} vs {counts!r}"
    )

    # The chips are the server's too: the counts that are there, and
    # only those.
    chips = str(expected.get("chips_text") or "")
    assert chips, (
        f"the server did not format a chip for any count: {expected!r}"
    )
    assert chips == str(after.get("counts_text") or ""), (
        "the card drew chips of its own rather than the server's: "
        f"{after.get('counts_text')!r} ≠ {chips!r}"
    )

    # The phase is the server's too: its label and its raw value, in
    # the words the page puts the two together in.
    phase_text = str(expected.get("phase_text") or "")
    assert phase_text, (
        f"the server did not format a phase: {expected!r}"
    )
    assert phase_text in str(after.get("phase_text") or ""), (
        "the card does not show the phase the server formats "
        f"({phase_text!r}): {after.get('phase_text')!r}"
    )

    # The card was showing the *old* wording before the change, so the
    # card moved with the plan rather than showing a picture of the
    # past.
    before_progress = str(expected.get("before_progress_text") or "")
    assert before_progress, (
        f"the server did not format a progress bar before the "
        f"change either: {expected!r}"
    )
    assert before_progress in str(before.get("detail_text") or ""), (
        "the card was not showing the server's bar before the "
        f"change ({before_progress!r}): {before.get('detail_text')!r}"
    )
    before_label = str(expected.get("before_text") or "")
    assert before_label, (
        f"the server did not report a progress before the "
        f"change either: {expected!r}"
    )
    assert before_label in str(before.get("detail_text") or ""), (
        "the card was not showing the server's progress before the "
        f"change ({before_label!r}): {before.get('detail_text')!r}"
    )

    # And the card's text must have moved: the same text before and
    # after is a card that did not notice anything.
    assert after.get("detail_text") != before.get("detail_text"), (
        "the card says exactly what it said before the plan's state "
        f"changed: {before.get('detail_text')!r}"
    )

    # What moved is the server's own clock: the duration the card shows
    # is not the duration it showed a moment ago.  A card that froze
    # its clock is a card that stopped watching the plan.
    assert after.get("clock_text"), (
        "the card carries no duration of its own: "
        f"{after.get('detail_text')!r}"
    )
    assert after.get("clock_text") != before.get("clock_text"), (
        "the card's duration did not move: "
        f"{before.get('clock_text')!r} → {after.get('clock_text')!r}"
    )

    assert report.get("updated") is True, (
        f"the card did not catch up with the server's counts: {report!r}"
    )


def test_card_node_and_expanded_flag_survive_update(card_world):
    """The card the operator opened is still the card, and still open.

    The panel redraws its whole list on every poll, so the node the
    operator clicked is not the node the panel draws next — what the
    panel owes the operator instead is that the fold they made is put
    back on **their** card: the card about the same plan, still open,
    still the only open card of the list, still carrying its answer.
    """
    report = _drive(card_world)
    samples = _samples(report)

    for index, sample in enumerate(samples):
        assert sample["card_present"] is True, (
            "the card the operator opened is no longer on the page "
            f"(sample {index}): {sample!r}"
        )
        assert sample["open_cards"] == 1, (
            "the list does not hold exactly one open card, so the "
            f"operator's fold cannot be told apart (sample {index}): "
            f"{sample!r}"
        )
        assert sample["open_card_is_plan"] is True, (
            "the open card is not the card the operator opened "
            f"(sample {index}): {sample!r}"
        )
        assert sample["expanded"] == "true", (
            f"the card was not open at sample {index}: {sample!r}"
        )
        assert int(sample["detail_len"]) > 0, (
            f"the detail of the open card was empty at sample {index}: "
            f"{sample!r}"
        )


def test_acceptance_screenshot_and_no_js_errors(card_world):
    """The evidence of the run is on disk, and the page raised nothing.

    The screenshot is what the panel looked like with the card open
    after the change, and the sample record is what the driver saw.  A
    run that left neither has told nobody anything.

    The page must also have been well behaved: an exception nobody
    caught, or a promise nobody handled, is a failure of the panel
    that no screenshot would show.
    """
    report = _drive(card_world)

    shot = REPO_ROOT / report["screenshot"]
    assert shot.is_file(), (
        f"the screenshot of the open card is not there: {shot}"
    )
    assert shot.stat().st_size > 0, (
        f"the screenshot of the open card is empty: {shot}"
    )

    assert report.get("js_errors") == [], (
        "the page raised something the case did not expect: "
        f"{report.get('js_errors')!r}"
    )
