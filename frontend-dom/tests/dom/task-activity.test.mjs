/**
 * The task list page's execution activity: what the plan did lately.
 *
 * The gap this closes: the page did not show what the plan had
 * recently finished, the way the Feishu card does.
 *
 * The fix is not a wording of the page's own.  The plan's detail
 * document (``GET /api/scheduler/plan/{id}/detail``) carries the
 * card's own execution blocks — the tasks that finished lately, the
 * ones waiting for the executor — and the task list page draws those
 * blocks.  So there is one wording for "最近完成活动", and it is the
 * card's.
 *
 * Two things the page must NOT do, and both are asserted here:
 *
 *   * it must not pick the recent tasks itself — the document says
 *     which tasks they are, and a page that re-picked them would show
 *     a different list than the card;
 *   * it must not lose the task list when the document cannot be read
 *     — a document that fails to arrive costs the activity block and
 *     nothing else.
 *
 * The page under test is the file in the tree: the harness loads
 * ``frontend/index.html`` into jsdom and evaluates ``frontend/app.js``
 * into it, so a change to the frontend is a change to what these tests
 * see.
 */

import assert from "node:assert/strict";
import test from "node:test";

import { makeWindow } from "./_harness.mjs";

/** The plan the page is opened on. */
const PLAN_ID = "plan-1";

/**
 * The card's own execution blocks, as the detail document carries them.
 *
 * The recently finished tasks are the ones the card's block names, in
 * the order it names them, with the outcome each of them got.
 */
const RECENT_COMPLETED_SECTION = {
  kind: "recent_completed",
  title: "📜 最近完成活动：",
  items: [
    { id: "T-9", title: "九号任务", status: "completed", icon: "✅" },
    { id: "T-8", title: "八号任务", status: "failed", icon: "❌" },
  ],
  text: "📜 **最近完成活动：**\n- ✅ `[T-9]` 九号任务\n- ❌ `[T-8]` 八号任务",
};

const PENDING_SECTION = {
  kind: "pending",
  title: "📋 等待中的任务 (1)：",
  items: [{ id: "T-7", title: "七号任务" }],
  text: "📋 **等待中的任务 (1)：**\n- `[T-7]` 七号任务",
};

const SKIPPED_SECTION = {
  kind: "skipped",
  title: "⏭ 跳过的任务：",
  items: [{ id: "T-6", title: "六号任务" }],
  text: "**⏭ 跳过的任务：**\n• `[T-6]` 六号任务",
};

/**
 * The plan's task list.
 *
 * ``T-1`` is a finished task that the card's block does **not** name.
 * A page that picked the recent tasks by itself would add it to the
 * activity block, and the two surfaces would show different lists.
 */
const TASKS = [
  { id: "T-1", title: "一号任务", status: "completed", end_ts: "2026-12-25 09:00:00" },
  { id: "T-6", title: "六号任务", status: "skipped" },
];

/**
 * The plan's detail document — the card's own sections for this plan.
 *
 * @param {object} options what the document carries
 * @returns {object} the document
 */
function planDetail(options = {}) {
  const sections = [
    {
      kind: "status",
      title: "计划标题",
      plan_id: PLAN_ID,
      color: "blue",
      phase: "executing",
      phase_label: "执行中",
      running_sec: 130,
    },
    {
      kind: "phase",
      text: "**📍 当前状态：**执行中（executing）",
    },
  ];
  if (!options.noRecent) {
    sections.push(RECENT_COMPLETED_SECTION);
  }
  sections.push(PENDING_SECTION, SKIPPED_SECTION);
  return {
    plan_id: PLAN_ID,
    phase: "executing",
    sections,
    lines: [],
  };
}

/**
 * A fetch stub that answers the page the way the server does.
 *
 * @param {object} options what the stub does with the detail document
 * @returns {Function} the stub
 */
function makeFetchStub(options = {}) {
  const calls = { detail: 0 };
  const stub = async (url) => {
    const path = String(url);

    if (path.includes(`/api/scheduler/plan/${PLAN_ID}/detail`)) {
      calls.detail += 1;
      if (options.detailFails) {
        return {
          ok: false,
          status: 500,
          json: async () => ({ detail: "boom" }),
        };
      }
      return { ok: true, status: 200, json: async () => planDetail(options) };
    }
    if (path.includes("/api/tasks/")) {
      return { ok: true, status: 200, json: async () => ({ tasks: TASKS }) };
    }
    if (path.includes(`/api/plan/${PLAN_ID}/status`)) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          progress_view: {
            tasks: { summary_label: "任务 2/2 完成" },
            runtime: { label: "已运行 2 分钟" },
            phase: { code: "executing", label: "执行中" },
          },
        }),
      };
    }
    if (path.includes(`/api/plan/${PLAN_ID}/summary`)) {
      return { ok: true, status: 200, json: async () => ({ pending_decisions: null }) };
    }
    if (path.includes(`/api/plan/${PLAN_ID}/state`)) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ current_phase: "executing", flags: {} }),
      };
    }
    if (path.includes(`/api/execution/${PLAN_ID}/status`)) {
      return {
        ok: true,
        status: 200,
        json: async () => ({ status: "not_started", logs: [] }),
      };
    }

    return { ok: true, status: 200, json: async () => ({}) };
  };
  stub.calls = calls;
  return stub;
}

/**
 * Let the promises the page started settle.
 *
 * @returns {Promise<void>} the settled page
 */
function settle() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

/**
 * A window with the task list open.
 *
 * @param {object} options what the fetch stub does
 * @returns {Promise<object>} the window
 */
async function openTaskList(options = {}) {
  const window = makeWindow();
  window.fetch = makeFetchStub(options);
  window.confirm = () => true;
  window.alert = () => {};

  await window.showTasksView(PLAN_ID);
  await settle();
  await settle();
  await settle();

  return window;
}

test("the task list shows what the plan finished lately", async (t) => {
  const window = await openTaskList();
  t.after(async () => {
    await settle();
    window.close();
  });

  const activity = window.document.querySelector("#tasks-activity-detail");
  assert.ok(activity, "the page has no #tasks-activity-detail element");

  const text = activity.textContent;

  assert.match(text, /最近完成活动/, "the recently finished tasks are missing");
  assert.match(text, /T-9/, "the first finished task is not named");
  assert.match(text, /九号任务/, "the first finished task's title is not shown");
  assert.match(text, /T-8/, "the second finished task is not named");
  assert.match(text, /八号任务/, "the second finished task's title is not shown");
  assert.match(text, /等待中的任务/, "the waiting tasks are missing");
  assert.match(text, /T-7/, "the waiting task is not named");
});

test("the page draws the card's rows, not rows of its own", async (t) => {
  const window = await openTaskList();
  t.after(async () => {
    await settle();
    window.close();
  });

  const activity = window.document.querySelector("#tasks-activity-detail");

  // The task list carries a finished task the card's block does not
  // name.  A page that picked the recent tasks by itself would show it
  // here, and the card would disagree.
  assert.doesNotMatch(
    activity.textContent,
    /一号任务/,
    "the page picked the recently finished tasks by itself — the document " +
      "says which tasks they are",
  );

  // ... and the rows the document names are drawn as the rows the
  // other sections draw, with the task's id and title on them.
  const rows = Array.from(activity.querySelectorAll(".scheduler-task-row"));
  const ids = rows.map((row) => row.querySelector(".scheduler-task-id").textContent);
  assert.deepEqual(ids, ["T-9", "T-8", "T-7"], "the page drew other rows");

  // The mark in front of a finished task is the one the card put
  // there — the page keeps no table of its own.
  const icons = rows.map((row) => row.querySelector(".scheduler-task-icon").textContent);
  assert.equal(icons[0], "✅", "the finished task does not draw the tick");
  assert.equal(icons[1], "❌", "the failed task does not draw the cross");
});

test("the page says what the card says", async (t) => {
  const window = await openTaskList();
  t.after(async () => {
    await settle();
    window.close();
  });

  const activity = window.document.querySelector("#tasks-activity-detail");

  // The heading is the server's — the same words the card's block
  // carries, not a heading the page wrote.
  const title = activity.querySelector(".scheduler-detail-section-title");
  assert.equal(title.textContent, "📜 最近完成活动：", "the heading is not the card's");

  // The skipped tasks are not drawn here: this page already has a
  // panel of its own for them, and the same tasks twice on one screen
  // would read as a bug rather than as a faithful copy.
  assert.doesNotMatch(
    activity.textContent,
    /六号任务/,
    "the page drew the skipped tasks a second time — it already has a " +
      "panel of its own for them",
  );
});

test("a detail document that cannot be read costs the page nothing", async (t) => {
  const window = makeWindow();
  const stub = makeFetchStub({ detailFails: true });
  window.fetch = stub;
  window.confirm = () => true;
  window.alert = () => {};

  await window.showTasksView(PLAN_ID);
  await settle();
  await settle();
  await settle();

  t.after(async () => {
    await settle();
    window.close();
  });

  // The page did ask for the document — it is the read that failed,
  // not a read the page never made.
  assert.ok(
    stub.calls.detail > 0,
    "the page never asked for the plan's detail document",
  );

  const activity = window.document.querySelector("#tasks-activity-detail");
  assert.ok(
    activity,
    "the page has no #tasks-activity-detail element — the activity block " +
      "has no home of its own",
  );
  assert.equal(
    activity.textContent.trim(),
    "",
    "a detail document that could not be read still drew an activity block",
  );

  // The task list is still there — the failed read took nothing away.
  const list = window.document.querySelector("#tasks-list");
  assert.match(list.textContent, /一号任务/, "the task list is gone");
});

test("a refresh shows the activity the document carries now", async (t) => {
  const window = await openTaskList();
  t.after(async () => {
    await settle();
    window.close();
  });

  const activity = window.document.querySelector("#tasks-activity-detail");
  assert.match(activity.textContent, /T-9/, "the first paint has no activity");

  // The plan moved on: the document now names another task, and the
  // page must show what it says now — not what it said a moment ago.
  window.fetch = makeFetchStub({
    noRecent: true,
  });
  await window.loadTasks(PLAN_ID);
  await settle();
  await settle();

  assert.doesNotMatch(
    activity.textContent,
    /T-9/,
    "the page kept the activity it drew a moment ago — the block is not " +
      "written into on every refresh",
  );
  assert.match(activity.textContent, /等待中的任务/, "the refresh lost the activity");
});
