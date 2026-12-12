/**
 * The three DOM contracts of the frontend, written down as tests.
 *
 * Each of them is a statement about what the page must keep doing,
 * not a snapshot of what it happens to do today:
 *
 *   * the sidebar draws every row it is handed, in the order it was
 *     handed them — deciding which rows an operator sees belongs to
 *     the server, and a page that quietly drops rows has no way to
 *     say so;
 *   * the detail card draws its four sections in the order the
 *     server sent them;
 *   * the progress strip reads the server's formatted words and
 *     never re-derives a number of its own.
 *
 * The page under test is the file in the tree: the harness loads
 * ``frontend/index.html`` into jsdom and evaluates ``frontend/app.js``
 * into it, so a change to the frontend is a change to what these
 * tests see.
 */

import assert from "node:assert/strict";
import test from "node:test";

import { makeWindow } from "./_harness.mjs";

/**
 * Which of the sixteen rows are archived.
 *
 * Seven of them.  The count is not decoration: it is what proves the
 * sidebar is not filtering on the way to the screen.
 */
const ARCHIVED_INDICES = new Set([0, 2, 4, 6, 8, 10, 14]);

/** One row of the plan listing, as the server hands it over. */
function planFixture(index) {
  const archived = ARCHIVED_INDICES.has(index);
  return {
    id: `plan-${String(index).padStart(2, "0")}`,
    status: archived ? "archived" : "running",
    phase: archived ? "archived" : "executing",
    label: archived ? "已归档" : "执行中",
    steps: {
      interview: true,
      prd: true,
      review: true,
      arch: false,
      test: false,
      tasks: false,
    },
  };
}

test("sidebar renders every row it is given", (t) => {
  const window = makeWindow();
  t.after(() => window.close());

  const plans = Array.from({ length: 16 }, (_, i) => planFixture(i));
  window.renderSidebar(plans);

  const items = Array.from(window.document.querySelectorAll(".sidebar-plan-item"));
  assert.equal(
    items.length,
    16,
    "the sidebar drew fewer rows than it was given — which rows an " +
      "operator may see is the server's decision, not the page's",
  );
  assert.deepEqual(
    items.map((item) => item.dataset.plan),
    plans.map((plan) => plan.id),
    "the sidebar drew the rows in another order than it was given them",
  );

  const archived = items.filter((item) => item.textContent.includes("已归档"));
  assert.equal(
    archived.length,
    7,
    "the archived rows are not on the screen — the page filtered them " +
      "out, and a filtered row is a row nobody can account for",
  );
});

test("detail renders four sections in order", (t) => {
  const window = makeWindow();
  t.after(() => window.close());

  const html = window.schedulerCardDetailHtml({
    sections: [
      {
        kind: "status",
        title: "计划标题",
        plan_id: "plan-20261210",
        color: "blue",
        phase: "executing",
        phase_label: "执行中",
        running_sec: 130,
      },
      { kind: "phase", text: "执行阶段：正在实现" },
      {
        kind: "task_progress",
        percent: 38,
        bar: "████░░░░░░",
        counts: {
          total: 8,
          completed: 3,
          in_progress: 1,
          pending: 3,
          failed: 1,
          skipped: 0,
        },
      },
      {
        kind: "in_progress",
        items: [{ id: "task-07", title: "实现合同测试" }],
      },
    ],
  });

  const container = window.document.createElement("div");
  container.innerHTML = html;

  assert.deepEqual(
    Array.from(container.querySelectorAll("[data-section]"), (el) =>
      el.getAttribute("data-section"),
    ),
    ["status", "phase", "task_progress", "in_progress"],
    "the detail card drew its sections in another order than the " +
      "server sent them",
  );
});

test("progress view reads only formatted fields", (t) => {
  const window = makeWindow();
  t.after(() => window.close());

  const html = window.renderProgressView({
    tasks: { summary_label: "任务 3/8 已完成" },
    runtime: { label: "已运行 2 分钟" },
    phase: { code: "executing", label: "执行中" },
  });

  const container = window.document.createElement("div");
  container.innerHTML = html;
  const badges = Array.from(
    container.querySelectorAll(".exec-badge"),
    (el) => el.textContent.trim(),
  );

  assert.equal(
    badges.length,
    3,
    "the progress strip drew a chip the server did not format",
  );
  assert.match(badges[0], /任务 3\/8 已完成/);
  assert.match(badges[1], /已运行 2 分钟/);
  assert.match(badges[2], /执行中（executing）/);

  assert.doesNotMatch(
    html,
    /\b(total|completed|failed)\b/,
    "the progress strip named a raw counter — the numbers the server " +
      "counts are the server's to render",
  );

  // Everything the strip drew besides the three words the server
  // formatted.  A number in here is a number the page derived on its
  // own, which is the failure the contract is about.
  const residue = html
    .replace("任务 3/8 已完成", "")
    .replace("已运行 2 分钟", "")
    .replace("执行中（executing）", "");
  assert.doesNotMatch(
    residue,
    /\d/,
    "the progress strip drew a number the server did not format",
  );
});
