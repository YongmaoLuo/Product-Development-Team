/**
 * The three golden structure snapshots, read as tests.
 *
 * A golden snapshot is a frozen answer to "what did this structure look
 * like when somebody decided it?".  It is not a picture of the page and
 * it is not a claim that the structure is right — it says that the
 * structure changed on purpose, or it says nothing at all.  A renderer
 * that quietly drops the archived rows, reorders the sections, or
 * renames an attribute turns the snapshot red, and the person who sees
 * it has to decide whether the change was intended.  That decision is
 * the whole point: without it, structural drift is indistinguishable
 * from a page that still works.
 *
 * What is frozen
 * --------------
 * Three small JSON files under ``backend/tests/golden/``:
 *
 *   * ``sidebar.json`` — the ``data-plan`` of every sidebar row, in
 *     order.  Sixteen ids, seven of them archived ones, interleaved so
 *     that a filter or a re-sort cannot leave the list unchanged.
 *   * ``scheduler_card.json`` — the ``data-plan-id`` and ``data-span`` of
 *     every scheduler card, in order.
 *   * ``detail.json`` — the ``data-section`` of every section of a
 *     detail card, in order.
 *
 * Each file holds no timestamp, no random id and no path from the
 * machine that wrote it: a snapshot that differs between two people is a
 * snapshot that goes red for a reason that has nothing to do with the
 * page.
 *
 * Where the paths come from
 * -------------------------
 * The goldens live in ``backend/tests/golden/`` and the test lives in
 * ``frontend-dom/tests/dom/``, so the path back to the repository root
 * is three levels up.  It is resolved against this file's own URL rather
 * than the working directory, because npm runs the test from
 * ``frontend-dom/`` and anything else runs it from somewhere else — a
 * snapshot that can only be found from one of them is a snapshot that is
 * not always read.
 *
 * The page under test is the file in the tree: the harness loads
 * ``frontend/index.html`` into jsdom and evaluates ``frontend/app.js``
 * into it, so a change to the frontend is a change to what these tests
 * see.
 */

import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { makeWindow } from "./_harness.mjs";

/**
 * One golden file, read from the repository.
 *
 * @param {string} name the file's name without the extension
 * @returns {any} the parsed golden
 */
function golden(name) {
  const url = new URL(
    `../../../backend/tests/golden/${name}.json`,
    import.meta.url,
  );
  return JSON.parse(readFileSync(url, "utf8"));
}

/**
 * The archived rows the sidebar golden has to hold.
 *
 * They are the ones a filter would drop: a sidebar that stopped
 * drawing them is the drift this golden exists to catch, so a golden
 * that had lost them would stop asking about it.  The ids carry the
 * archivedness — an id that starts with ``archived-`` is an archived
 * plan — which is what keeps the golden file a flat list of ids.
 */
const ARCHIVED_IDS = [
  "archived-1",
  "archived-2",
  "archived-3",
  "archived-4",
  "archived-5",
  "archived-6",
  "archived-7",
];

/**
 * One row of the plan listing, as the server hands it over.
 *
 * The golden names the ids; an id that starts with ``archived-`` is an
 * archived plan, and the rest are running ones.  The name carries the
 * archivedness so the golden file stays a flat list of ids.
 *
 * @param {string} id the plan id
 * @returns {object} the row
 */
function sidebarPlan(id) {
  const archived = id.startsWith("archived-");
  return {
    id,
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

/**
 * One row of the scheduler's plan list, as the server hands it over.
 *
 * @param {{plan_id: string, span: string}} card the golden's card
 * @returns {object} the row
 */
function schedulerRow(card) {
  return {
    plan_id: card.plan_id,
    plan_name: card.plan_id,
    span: card.span,
    phase: "executing",
    label: "执行中",
    runtime: { label: "已运行 2 分钟" },
    capacity: { label: "容量 1" },
  };
}

/**
 * One section of a detail card, as the server hands it over.
 *
 * @param {string} kind the section kind the golden names
 * @returns {object} the section
 */
function detailSection(kind) {
  if (kind === "status") {
    return {
      kind,
      title: "计划标题",
      plan_id: "plan-golden",
      color: "blue",
      phase: "executing",
      phase_label: "执行中",
      running_sec: 130,
    };
  }
  if (kind === "phase") {
    return { kind, text: "执行阶段：正在实现" };
  }
  if (kind === "task_progress") {
    return {
      kind,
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
    };
  }
  if (kind === "in_progress") {
    return { kind, items: [{ id: "task-07", title: "实现合同测试" }] };
  }
  // A golden that names a section kind nobody here can build is a
  // golden whose fixture is out of date, and it has to say so rather
  // than quietly draw nothing.
  throw new Error(
    `the detail golden names a section kind this test cannot build: ${kind}`,
  );
}

/**
 * The message a failed comparison prints.
 *
 * Both sides go into the message: a snapshot that says only "the
 * structures differ" leaves the reader to go and find what the two
 * structures were.  The golden is named too, because the file it lives
 * in is the one the plan protects — a drift is decided in that file,
 * not in the test.
 *
 * @param {string} goldenFile the golden, as a repository-relative path
 * @param {string} what the structure being compared
 * @param {any} actual what the page drew
 * @param {any} expected what the golden says it drew
 * @returns {string} the assertion message
 */
function driftMessage(goldenFile, what, actual, expected) {
  return (
    `${what} no longer matches ${goldenFile}, so the structure changed ` +
    "without anybody deciding that it should.\n" +
    `actual:   ${JSON.stringify(actual)}\n` +
    `expected: ${JSON.stringify(expected)}`
  );
}

test("golden sidebar structure", (t) => {
  const window = makeWindow();
  t.after(() => window.close());

  const expected = golden("sidebar");

  // The golden is both the rows the sidebar is given and the rows it
  // is expected to draw, so it is checked against the contract the
  // plan pinned for it before it is used as either: sixteen rows, seven
  // of them archived.  Without this a golden that had lost the
  // archived ids would give the fixture no archived rows either, and
  // the test would go on being green about a question it had stopped
  // asking.
  assert.ok(
    Array.isArray(expected.plan_ids),
    "the sidebar golden must hold an array of plan ids",
  );
  assert.equal(
    expected.plan_ids.length,
    16,
    "the sidebar golden no longer names sixteen rows — how many rows the " +
      "listing holds is part of what the golden froze",
  );
  assert.deepStrictEqual(
    expected.plan_ids.filter((id) => id.startsWith("archived-")),
    ARCHIVED_IDS,
    "the sidebar golden no longer holds archived-1..archived-7 — the " +
      "archived rows are the ones a filter would drop, so a golden " +
      "without them cannot notice a filter",
  );

  const plans = expected.plan_ids.map(sidebarPlan);
  window.renderSidebar(plans);

  const actual = Array.from(
    window.document.querySelectorAll("#sidebar-plans [data-plan]"),
    (el) => el.getAttribute("data-plan"),
  );

  assert.deepStrictEqual(
    actual,
    expected.plan_ids,
    driftMessage(
      "backend/tests/golden/sidebar.json",
      "the sidebar's rows",
      actual,
      expected.plan_ids,
    ),
  );
});

test("golden scheduler card structure", (t) => {
  const window = makeWindow();
  t.after(() => window.close());

  const expected = golden("scheduler_card");
  window.renderSchedulerCards({ plans: expected.cards.map(schedulerRow) });

  const actual = Array.from(
    window.document.querySelectorAll("#scheduler-plan-list [data-plan-id]"),
    (el) => ({
      plan_id: el.getAttribute("data-plan-id"),
      span: el.getAttribute("data-span"),
    }),
  );

  assert.deepStrictEqual(
    actual,
    expected.cards,
    driftMessage(
      "backend/tests/golden/scheduler_card.json",
      "the scheduler cards",
      actual,
      expected.cards,
    ),
  );
});

test("golden detail structure", (t) => {
  const window = makeWindow();
  t.after(() => window.close());

  const expected = golden("detail");
  const html = window.schedulerCardDetailHtml({
    sections: expected.sections.map(detailSection),
  });

  const container = window.document.createElement("div");
  container.innerHTML = html;
  const actual = Array.from(
    container.querySelectorAll("[data-section]"),
    (el) => el.getAttribute("data-section"),
  );

  assert.deepStrictEqual(
    actual,
    expected.sections,
    driftMessage(
      "backend/tests/golden/detail.json",
      "the detail card's sections",
      actual,
      expected.sections,
    ),
  );
});
