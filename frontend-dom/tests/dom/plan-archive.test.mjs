/**
 * The plan's own action bar: when it is on screen, and what the
 * button on it does.
 *
 * The bar is shared by every plan view, because the command it carries
 * is about the **plan** and not about the view.  It is on screen while
 * the page is about one plan, and it is gone when the page is about
 * no plan in particular — the plan list and the scheduler panel.
 *
 * The button it carries writes one thing: the plan's own state, moved
 * to the ``archived`` phase.  That is a command with a server's answer
 * behind it, so the test asks the server — through a fetch stub that
 * records what was asked — rather than reading the source.
 *
 * The page under test is the file in the tree: the harness loads
 * ``frontend/index.html`` into jsdom and evaluates ``frontend/app.js``
 * into it, so a change to the frontend is a change to what these tests
 * see.
 */

import assert from "node:assert/strict";
import test from "node:test";

import { makeWindow } from "./_harness.mjs";

/**
 * A fetch stub that records every call and answers with something the
 * page can read.
 *
 * The answers are the emptiest ones the page tolerates: an empty plan
 * list, an empty scheduler snapshot, and a plan state that names the
 * phase the test wants.
 *
 * @param {Array<{path: string, options: object}>} calls the recorder
 * @param {string} phase the phase the plan state answers with
 * @returns {Function} the stub
 */
function makeFetchStub(calls, phase) {
  return async (url, options = {}) => {
    const path = String(url);
    calls.push({ path, options });

    const json = path.includes("/api/plans")
      ? []
      : path.includes("/api/scheduler/state")
        ? {
            capacity: { total: 4, used: 0, source: "config" },
            queue: [],
            running: [],
            plans: [],
            counts: {},
            fleet: {},
            waiting: [],
            parked: [],
            framework_fixes: [],
            review_queue: [],
            stopping: [],
            generated_at: "2026-12-17T00:00:00Z",
          }
        : path.includes("/api/plan/") && path.endsWith("/state")
          ? { current_phase: phase, flags: { arch_enabled: false, test_enabled: false } }
          : {};

    return { ok: true, status: 200, json: async () => json };
  };
}

/**
 * Let the promises the page started settle.
 *
 * The click handler is asynchronous — it waits for the server before it
 * draws anything — so the test has to wait for the same thing the
 * operator waits for: the answer.
 *
 * @returns {Promise<void>} the settled page
 */
function settle() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

/**
 * A window with the page booted, a plan open, and the calls recorded.
 *
 * The page is booted with ``init()`` on purpose: that is where the
 * archive button is bound, and a test that called the handler
 * directly would not notice a button nobody listens to.
 *
 * @param {string} phase the phase the open plan is in
 * @returns {{window: object, calls: Array}} the window and the recorder
 */
async function openPlan(phase) {
  const window = makeWindow();
  const calls = [];

  window.fetch = makeFetchStub(calls, phase);
  window.confirm = () => true;
  window.alert = () => {};

  window.init();
  await window.resumePlan("plan-1");
  await settle();

  return { window, calls };
}

test("the action bar is on screen while a plan is open", async (t) => {
  const { window } = await openPlan("queued");
  t.after(async () => {
    // The page has loads in flight; they have to land before the
    // window is torn down, or they answer into a window that is
    // gone.
    await settle();
    window.close();
  });

  const bar = window.document.querySelector("#plan-action-bar");
  assert.ok(bar, "the page has no #plan-action-bar element");

  assert.equal(
    bar.classList.contains("hidden"),
    false,
    "the action bar is hidden while a plan is open — the command it " +
      "carries is about the plan, and the plan is on screen",
  );

  assert.equal(
    window.document.querySelector("#plan-action-bar-id").textContent,
    "plan-1",
    "the action bar does not say which plan its button is about",
  );
});

test("the action bar is gone when the page is about no plan", async (t) => {
  const { window } = await openPlan("queued");
  t.after(async () => {
    // The page has loads in flight; they have to land before the
    // window is torn down, or they answer into a window that is
    // gone.
    await settle();
    window.close();
  });

  const bar = window.document.querySelector("#plan-action-bar");

  window.goHome();
  assert.equal(
    bar.classList.contains("hidden"),
    true,
    "the action bar is still on screen on the plan list — there is no " +
      "plan there to archive",
  );

  window.show("scheduler-view");
  assert.equal(
    bar.classList.contains("hidden"),
    true,
    "the action bar is still on screen on the scheduler page — the panel " +
      "is about the fleet, not about one plan",
  );
});

test("the archive button asks the server to archive the plan", async (t) => {
  const { window, calls } = await openPlan("queued");
  t.after(async () => {
    // The page has loads in flight; they have to land before the
    // window is torn down, or they answer into a window that is
    // gone.
    await settle();
    window.close();
  });

  window.document.querySelector("#btn-archive-plan").click();
  await settle();

  const archive = calls.find(
    (call) =>
      call.path.endsWith("/api/plan/plan-1/state") &&
      call.options.method === "POST",
  );

  assert.ok(
    archive,
    `the archive button did not write the plan's state; the calls were ${JSON.stringify(
      calls.map((call) => `${call.options.method || "GET"} ${call.path}`),
    )}`,
  );
  assert.deepEqual(
    JSON.parse(archive.options.body),
    { current_phase: "archived" },
    "the archive command did not carry the archived phase",
  );
});

test("a plan that is done cannot be archived", async (t) => {
  const { window, calls } = await openPlan("completed");
  t.after(async () => {
    // The page has loads in flight; they have to land before the
    // window is torn down, or they answer into a window that is
    // gone.
    await settle();
    window.close();
  });

  const button = window.document.querySelector("#btn-archive-plan");

  assert.equal(
    button.disabled,
    true,
    "the archive button is offered for a plan that is done — the server " +
      "refuses the write, and a button that always fails is worse than a " +
      "button that says it is not available",
  );

  button.click();
  await settle();

  assert.equal(
    calls.some(
      (call) =>
        call.path.endsWith("/api/plan/plan-1/state") &&
        call.options.method === "POST",
    ),
    false,
    "the archive command was sent for a plan that cannot be archived",
  );
});

test("a plan that is still working cannot be archived", async (t) => {
  const { window, calls } = await openPlan("executing");
  t.after(async () => {
    // The page has loads in flight; they have to land before the
    // window is torn down, or they answer into a window that is
    // gone.
    await settle();
    window.close();
  });

  const said = [];
  window.alert = (message) => said.push(String(message));

  window.document.querySelector("#btn-archive-plan").click();
  await settle();

  assert.equal(
    calls.some(
      (call) =>
        call.path.endsWith("/api/plan/plan-1/state") &&
        call.options.method === "POST",
    ),
    false,
    "the archive command was sent for a plan that is still working",
  );
  assert.equal(
    said.length,
    1,
    "the operator pressed the archive button on a plan that is still " +
      "working and was told nothing",
  );
});
