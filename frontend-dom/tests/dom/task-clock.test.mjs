/**
 * A task row says when the task ended.
 *
 * The operator reads a task row to judge how long things take, so a row
 * without a time says nothing about that.  Both outcomes carry the
 * time — the finished one and the failed one — because the failed one is
 * the row that needs it most.
 *
 * The clock is the **operator's own** local time: the stamp on the wire
 * is UTC, and the person reading the card reads it on their own clock.
 *
 * The page under test is the file in the tree: the harness loads
 * ``frontend/index.html`` into jsdom and evaluates ``frontend/app.js``
 * into it, so a change to the frontend is a change to what these tests
 * see.  The renderer under test is the one the scheduler panel calls:
 * ``schedulerCardDetailHtml`` → ``schedulerSectionHtml``.
 *
 * A row whose task carries no ``end_ts`` is drawn exactly as it was
 * before — the clock is added, never substituted.
 */

import assert from "node:assert/strict";
import test from "node:test";

import { makeWindow } from "./_harness.mjs";

/**
 * A UTC stamp, the shape the clock writer produces.
 *
 * @type {string}
 */
const STAMP = "2026-12-26T18:55:00Z";

/**
 * The local reading of a UTC stamp, as ``MM-DD HH:MM``.
 *
 * Computed through ``Intl`` on purpose: the panel formats the clock by
 * hand, so the expected value is computed by a **different** mechanism
 * than the one under test.  A test that copied the panel's own
 * arithmetic would agree with it even when both were wrong.
 *
 * @param {string} stamp the UTC stamp
 * @returns {string} the local clock reading
 */
function localClock(stamp) {
  const parts = new Intl.DateTimeFormat("en-CA", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(new Date(stamp));
  const part = (type) => parts.find((p) => p.type === type).value;
  return `${part("month")}-${part("day")} ${part("hour")}:${part("minute")}`;
}

/**
 * The muted texts a row draws.
 *
 * The clock is the row's **second** piece of muted text: the failure
 * row also carries the attempt count in that style, so the two cannot
 * be told apart by class.  The list is returned whole — the clock is
 * told apart by its shape (``MM-DD HH:MM``, and that shape **is** the
 * contract), and a row that draws **nothing else** is asserted as an
 * empty list, so a clock drawn in the wrong shape cannot slip past a
 * "no clock here" assertion.
 *
 * @param {object} row the row
 * @returns {string[]} the muted texts
 */
function rowMuted(row) {
  return Array.from(row.querySelectorAll(".scheduler-detail-muted")).map((el) =>
    el.textContent.trim(),
  );
}

/**
 * The clock a row draws, or ``null`` when it draws none.
 *
 * @param {object} row the row
 * @returns {string|null} the clock
 */
function rowClock(row) {
  const clocks = rowMuted(row).filter((text) =>
    /^\d{2}-\d{2} \d{2}:\d{2}$/.test(text),
  );
  if (!clocks.length) return null;
  assert.equal(
    clocks.length,
    1,
    "the row draws more than one clock — a row's clock is one piece of text",
  );
  return clocks[0];
}

test("a finished task row carries the time the task ended", () => {
  const window = makeWindow();

  const html = window.schedulerCardDetailHtml({
    sections: [
      {
        kind: "recent_completed",
        title: "📜 最近完成活动：",
        items: [
          {
            id: "T-1",
            title: "一号任务",
            status: "completed",
            icon: "✅",
            end_ts: STAMP,
          },
          {
            id: "T-2",
            title: "二号任务",
            status: "failed",
            icon: "❌",
            end_ts: STAMP,
          },
          {
            // A task from before the field existed: its row must read
            // exactly as it did.
            id: "T-3",
            title: "三号任务",
            status: "completed",
            icon: "✅",
          },
        ],
        text: "",
      },
    ],
  });

  const host = window.document.createElement("div");
  host.innerHTML = html;
  const taskRows = Array.from(host.querySelectorAll(".scheduler-task-row"));
  assert.equal(taskRows.length, 3, "the section did not draw three task rows");

  assert.equal(
    rowClock(taskRows[0]),
    localClock(STAMP),
    "the finished task's row does not carry its finish time",
  );
  assert.equal(
    rowClock(taskRows[1]),
    localClock(STAMP),
    "the failed task's row does not carry its finish time",
  );
  // A task with no end_ts draws **nothing** else on its row: a clock in
  // any shape would be a clock invented for a task that has none.
  assert.deepEqual(
    rowMuted(taskRows[2]),
    [],
    "a task with no end_ts drew something — old rows must not change",
  );

  window.close();
});

test("a failed task row carries the time the task ended", () => {
  const window = makeWindow();

  const html = window.schedulerCardDetailHtml({
    sections: [
      {
        kind: "failure",
        items: [
          {
            id: "T-4",
            title: "四号任务",
            reason: "断言失败",
            attempt: 2,
            max_attempts: 5,
            end_ts: STAMP,
          },
          {
            id: "T-5",
            title: "五号任务",
            reason: "断言失败",
            attempt: 1,
            max_attempts: 5,
          },
        ],
        text: "",
      },
    ],
  });

  const host = window.document.createElement("div");
  host.innerHTML = html;
  const taskRows = Array.from(host.querySelectorAll(".scheduler-task-row"));
  assert.equal(taskRows.length, 2, "the section did not draw two task rows");

  assert.equal(
    rowClock(taskRows[0]),
    localClock(STAMP),
    "the failed task's row does not carry its finish time",
  );
  // The attempt count is the row's other piece of muted text; a task
  // with no end_ts carries that one and **nothing** else.
  assert.deepEqual(
    rowMuted(taskRows[1]),
    [""],
    "a task with no end_ts drew something — old rows must not change",
  );

  window.close();
});

test("the failed-task panel says when the task ended", () => {
  const window = makeWindow();

  // The task page's own panel for the tasks that failed — the renderer
  // the task list calls for it.
  const html = window.renderStatusDetailPanel("failed", "失败的任务", [
    {
      id: "T-6",
      title: "六号任务",
      status: "failed",
      failure_reason: "断言失败",
      end_ts: STAMP,
    },
    {
      // A task from before the field existed: its panel must read
      // exactly as it did.
      id: "T-7",
      title: "七号任务",
      status: "failed",
      failure_reason: "断言失败",
    },
  ]);

  const host = window.document.createElement("div");
  host.innerHTML = html;
  const items = Array.from(host.querySelectorAll(".task-status-detail-item"));
  assert.equal(items.length, 2, "the panel did not draw two items");

  const metas = items.map(
    (item) => item.querySelector(".task-status-detail-meta"),
  );
  assert.ok(metas[0], "the failed task's panel says nothing about its time");
  assert.equal(
    metas[0].textContent.trim(),
    localClock(STAMP),
    "the failed task's panel does not carry its finish time",
  );
  assert.equal(
    metas[1],
    null,
    "a task with no end_ts drew a meta line — old items must not change",
  );

  window.close();
});
