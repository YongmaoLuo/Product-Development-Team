/**
 * The panel's reconnect state: a connection that was cut is not a failed
 * update.
 *
 * What the contract is
 * --------------------
 * A backend restart looks like this from the browser: the fetch never
 * comes back with a response — the connection was refused while the
 * supervisor was still starting the new process — and the panel's
 * five-second poll hits that every time.  The operator sees nothing
 * wrong with their own setup, so the panel must not tell them that the
 * data update failed.
 *
 * So the two failures are told apart by **what answered**:
 *
 * * nothing answered (the fetch itself failed) — the panel says the
 *   connection is interrupted and that it is reconnecting, keeps the
 *   frame it had, and the next successful read takes the notice off the
 *   screen on its own;
 * * the server answered and refused (a non-2xx response) — the panel
 *   says what it says today: the stale banner over the frame it kept,
 *   or the error state when it has nothing to keep.
 *
 * The tests drive the panel the way the poll drives it — through
 * ``refreshScheduler()``, with ``fetch`` stubbed — rather than calling
 * the renderers directly.  A test that called the renderer would pass
 * even if the panel never reached it, and what this contract is about
 * is what the operator sees when the server is down.
 */

import assert from "node:assert/strict";
import test from "node:test";

import { makeWindow } from "./_harness.mjs";

/**
 * One read model, as the server hands it over: one plan, so the panel
 * has a frame to keep.
 *
 * @returns {object} the snapshot
 */
function snapshot() {
  return {
    fleet: {
      plan_count: 1,
      capacity: 2,
      queue: 0,
      agent_load: 1,
      agent_load_label: "个",
      active_entries: 3,
      active_entries_label: "条",
    },
    capacity: { total: 2 },
    plans: [
      {
        plan_id: "plan-reconnect-1",
        plan_name: "重启重连测试",
        span: "running",
        phase: "executing",
        label: "执行中",
        runtime: { label: "已运行 2 分钟" },
        capacity: { label: "容量 1" },
      },
    ],
  };
}

/** A response the server answered with, and the read succeeded. */
function okResponse(body) {
  return {
    ok: true,
    status: 200,
    statusText: "OK",
    json: async () => body,
  };
}

/** A response the server answered with, and it refused. */
function errorResponse(status, detail) {
  return {
    ok: false,
    status,
    statusText: "Server Error",
    json: async () => ({ detail }),
  };
}

/**
 * Put the panel on screen.
 *
 * Two things have to be true before the poll reads anything, and both
 * are the panel's own rules: the page must be visible (a hidden tab
 * reads nothing — nobody is looking at the panel) and the scheduler
 * view must be the one on screen.
 *
 * jsdom starts a document in the 「prerender」 visibility state, so
 * ``document.hidden`` is true out of the box and the poll would sit
 * still.  The property is shadowed on the document itself, because
 * jsdom's own getter has no setter.
 */
function showSchedulerPanel(window) {
  const view = window.document.querySelector("#scheduler-view");
  assert.ok(view, "the page has no #scheduler-view element");
  view.classList.remove("hidden");
  Object.defineProperty(window.document, "hidden", {
    value: false,
    configurable: true,
  });
}

/**
 * Is the element on screen?
 *
 * The panel shows and hides its states with the ``hidden`` class, and
 * jsdom loads no stylesheet — so the class is the truth here, not the
 * computed style.
 */
function isVisible(window, selector) {
  const el = window.document.querySelector(selector);
  assert.ok(el, `${selector} is not in the page`);
  return !el.classList.contains("hidden");
}

/** The text of an element, or "" when it is not there. */
function textOf(window, selector) {
  const el = window.document.querySelector(selector);
  return el ? el.textContent : "";
}

/**
 * A window whose scheduler view is on screen and whose fetch is
 * stubbed.
 *
 * @param {import("jsdom").JSDOM["window"]} window the window
 * @returns {() => void} a setter for what the next read answers
 */
function stubFetch(window) {
  let answer = () => okResponse(snapshot());
  window.fetch = async () => answer();
  return (next) => {
    answer = next;
  };
}

/** A read that never reached the server. */
function transportFailure() {
  throw new TypeError("Failed to fetch");
}

test("a cut connection with a frame to keep says reconnecting, not that the update failed", async (t) => {
  const window = makeWindow();
  t.after(() => window.close());
  showSchedulerPanel(window);
  const answer = stubFetch(window);

  await window.refreshScheduler();
  assert.equal(
    window.document.querySelectorAll("#scheduler-plan-list [data-plan-id]").length,
    1,
    "the first read did not draw the card the panel was supposed to keep",
  );

  answer(transportFailure);
  await window.refreshScheduler();

  assert.equal(
    isVisible(window, "#scheduler-stale-banner"),
    false,
    "the panel said 数据更新失败 while the server was not there — the " +
      "data did not fail to update, the request never got through",
  );
  assert.equal(
    isVisible(window, "#scheduler-reconnect-banner"),
    true,
    "the panel did not say that it is reconnecting",
  );
  assert.equal(
    isVisible(window, "#scheduler-error"),
    false,
    "the panel showed the 调度数据读取失败 state while the server was " +
      "not there",
  );
  assert.match(
    textOf(window, "#scheduler-reconnect-banner"),
    /重连/,
    "the reconnect notice does not say that it is reconnecting",
  );
  assert.doesNotMatch(
    textOf(window, "#scheduler-reconnect-banner"),
    /数据更新失败/,
    "the reconnect notice says the update failed",
  );

  // The frame is kept: it is the last thing the server said about the
  // fleet, and the operator may be looking at a plan that is running.
  assert.equal(
    window.document.querySelectorAll("#scheduler-plan-list [data-plan-id]").length,
    1,
    "the cut connection threw the panel's frame away",
  );
  assert.match(
    textOf(window, "#scheduler-reconnect-detail"),
    /最后成功 \d{2}:\d{2}:\d{2}/,
    "the reconnect notice does not say when the frame it kept was read",
  );

  // The duration has stopped walking, so it says so.
  assert.match(
    textOf(window, '#scheduler-plan-list [data-fact="runtime"]'),
    /已过期/,
    "the runtime on the card reads as a live number although the server " +
      "has not answered for a while",
  );

  // And the recovery: the next good read takes the notice off the
  // screen, without a reload.
  answer(() => okResponse(snapshot()));
  await window.refreshScheduler();

  assert.equal(
    isVisible(window, "#scheduler-reconnect-banner"),
    false,
    "the reconnect notice outlived the failure that caused it",
  );
  assert.equal(
    isVisible(window, "#scheduler-stale-banner"),
    false,
    "the stale banner appeared after the server came back",
  );
  assert.equal(
    isVisible(window, "#scheduler-error"),
    false,
    "the error state appeared after the server came back",
  );
  assert.equal(
    window.document.querySelectorAll("#scheduler-plan-list [data-plan-id]").length,
    1,
    "the panel lost its cards when the server came back",
  );
  assert.doesNotMatch(
    textOf(window, '#scheduler-plan-list [data-fact="runtime"]'),
    /已过期/,
    "the card still says its duration is expired although the read that " +
      "drew it succeeded",
  );
});

test("a cut connection with no frame to keep says reconnecting, not that the read failed", async (t) => {
  const window = makeWindow();
  t.after(() => window.close());
  showSchedulerPanel(window);
  const answer = stubFetch(window);

  answer(transportFailure);
  await window.refreshScheduler();

  assert.equal(
    isVisible(window, "#scheduler-reconnect-banner"),
    true,
    "the panel did not say that it is reconnecting",
  );
  assert.equal(
    isVisible(window, "#scheduler-error"),
    false,
    "the panel showed the 调度数据读取失败 state for a server that is " +
      "not there yet",
  );
  assert.equal(
    isVisible(window, "#scheduler-stale-banner"),
    false,
    "the panel showed the 数据更新失败 banner for a server that is not " +
      "there yet",
  );
  assert.match(
    textOf(window, "#scheduler-reconnect-detail"),
    /Failed to fetch/,
    "the reconnect notice does not carry the failure of the attempt",
  );
  assert.equal(
    window.document.querySelectorAll("#scheduler-plan-list [data-plan-id]").length,
    0,
    "the panel drew a card it never read",
  );
});

test("a refused read still says the data update failed", async (t) => {
  const window = makeWindow();
  t.after(() => window.close());
  showSchedulerPanel(window);
  const answer = stubFetch(window);

  await window.refreshScheduler();
  assert.equal(
    window.document.querySelectorAll("#scheduler-plan-list [data-plan-id]").length,
    1,
    "the first read did not draw the card the panel was supposed to keep",
  );

  answer(() => errorResponse(500, "调度器内部错误"));
  await window.refreshScheduler();

  assert.equal(
    isVisible(window, "#scheduler-stale-banner"),
    true,
    "a read the server refused does not show the stale banner — the " +
      "data update really did fail",
  );
  assert.match(
    textOf(window, "#scheduler-stale-banner"),
    /数据更新失败/,
    "the stale banner does not say that the update failed",
  );
  assert.equal(
    isVisible(window, "#scheduler-reconnect-banner"),
    false,
    "a refused read was drawn as a reconnect — the server answered, so " +
      "this is a failed update and not an interrupted connection",
  );
  assert.equal(
    window.document.querySelectorAll("#scheduler-plan-list [data-plan-id]").length,
    1,
    "the refused read threw the panel's frame away",
  );
});

test("a refused read with nothing to keep still shows the error state", async (t) => {
  const window = makeWindow();
  t.after(() => window.close());
  showSchedulerPanel(window);
  const answer = stubFetch(window);

  answer(() => errorResponse(503, "服务不可用"));
  await window.refreshScheduler();

  assert.equal(
    isVisible(window, "#scheduler-error"),
    true,
    "a refused read with no frame to keep does not show the error state",
  );
  assert.match(
    textOf(window, "#scheduler-error"),
    /调度数据读取失败/,
    "the error state does not say that the read failed",
  );
  assert.equal(
    isVisible(window, "#scheduler-reconnect-banner"),
    false,
    "a refused read was drawn as a reconnect — the server answered, so " +
      "this is a failed read and not an interrupted connection",
  );
});
