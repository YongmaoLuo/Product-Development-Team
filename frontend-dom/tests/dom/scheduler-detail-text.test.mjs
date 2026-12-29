/**
 * The section's own wording, drawn the way the wording reads.
 *
 * The wording a section carries is the card's own wording, and it
 * arrives as a list of lines.  The page used to draw those lines as
 * inline pieces of a flex row, so a short line shared its row with the
 * line above it and the list read as one paragraph — the operator read
 * 「失败 VP」 as if it belonged to the VP on the line before it.  The
 * lines also carried the card's markdown markers verbatim, so
 * 「**📊 验证进度：**」 reached the screen with its asterisks on it.
 *
 * Three things are pinned here:
 *
 *   * every line of the wording is drawn on its own, in the order the
 *     server sent it;
 *   * the card's markdown is drawn as the card draws it — a heading is
 *     bold, a name is code — and the markers themselves are gone;
 *   * the wording folds the way the card folds its own blocks: the
 *     whole section opens, and the blocks under it — the points that
 *     are running, the points that finished, the points that failed —
 *     are folded away until the operator opens them.
 *
 * The failed points are pinned too: the card's block names them, with
 * the reason each one failed, so the page must not name them a second
 * time.  And the points that are running are pinned as a LIST: the
 * single 「正在验证」 at the top is one pointer at one point, and the
 * 「当前并行验证 (N)」 below it is the N points that are running.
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
 * The card's own verification block, as the detail document carries it.
 *
 * The wording is the card's: the point in flight, the progress bar,
 * the points running now, the points that finished, the failed one and
 * the reuse judgement.  The markers are the card's own markdown — a
 * heading is ``**bold**``, a name is `` `code` ``, and the failed
 * point's line carries both.
 *
 * The headings that stand on a line of their own (the parallel list,
 * the finished list, the failed list) are the blocks the card folds.
 * The lines that carry their content on the same line (the point in
 * flight, the bar, the reuse judgement) are not headings: there is
 * nothing under them to fold.
 */
const CARD_SECTION_TEXT = [
  "**🔄 正在验证：`[VP-011]`** 验证点十一（开始于 2026-12-22 17:00:00）",
  "**📈 总进度：**███████░░░ 70% (70/100)　✅70　⏳30",
  "**🔄 当前并行验证 (2)：**",
  "- `[VP-011]` 验证点十一",
  "- `[VP-012]` 验证点十二",
  "**📜 最近完成的 VP：**",
  "- `[VP-010]` 验证点十",
  "**❌ 失败 VP (1)：**",
  "🔴 **`VP-003`** · 验证点三",
  "> 断言失败：期望 3，实际 4",
  "♻️ **复用判断：** 复用 20 条 · 本轮待派发 50 条（共 70 个 VP）",
].join("\n");

/** The verification section of the plan under test. */
const RUNNING_SECTION = {
  kind: "verification",
  status: "running",
  round: 2,
  max_rounds: 5,
  stop_reason: null,
  failed_vps: [{ id: "VP-003", title: "验证点三" }],
  text: CARD_SECTION_TEXT,
};

/**
 * A round that is over: its wording carries no failure block at all.
 *
 * The card says a round that is not running has no business on the
 * card, so the wording says nothing about the points that failed —
 * and the points themselves are still there.
 */
const QUIET_SECTION = {
  kind: "verification",
  status: "passed",
  round: 3,
  max_rounds: 4,
  stop_reason: null,
  failed_vps: [
    { id: "VP-003", title: "验证点三" },
    { id: "VP-007", title: "验证点七" },
  ],
  text: [
    "**📈 总进度：**██████████ 100% (100/100)　✅100",
    "♻️ **复用判断：** 复用 30 条 · 本轮待派发 0 条（共 30 个 VP）",
  ].join("\n"),
};

/**
 * A round with more failures than the card lists.
 *
 * The heading carries the count (four) and the body lists three — the
 * card shows the first few and points at the report for the rest.
 */
const FOUR_FAILURES_SECTION = {
  kind: "verification",
  status: "running",
  round: 2,
  max_rounds: 5,
  stop_reason: null,
  failed_vps: [
    { id: "VP-001", title: "验证点一" },
    { id: "VP-002", title: "验证点二" },
    { id: "VP-003", title: "验证点三" },
    { id: "VP-004", title: "验证点四" },
  ],
  text: [
    "**🔄 正在验证：`[VP-011]`** 验证点十一",
    "**❌ 失败 VP (4)：**",
    "🔴 **`VP-001`** · 验证点一",
    "🔴 **`VP-002`** · 验证点二",
    "🔴 **`VP-003`** · 验证点三",
    "_完整证据见 plans/<plan_id>/verification_report.json_",
  ].join("\n"),
};

/**
 * A wording that carries its own tags.
 *
 * The wording is the server's, and a server can carry anything at all.
 * The panel draws the wording — it never executes it.
 */
const HOSTILE_SECTION = {
  kind: "verification",
  status: "running",
  round: 2,
  max_rounds: 5,
  stop_reason: null,
  failed_vps: [],
  text: [
    "**<img src=x onerror=alert(1)>**",
    "`<script>alert(2)</script>`",
    "<script>alert(3)</script>",
    "<img src=x onerror=alert(4)>",
  ].join("\n"),
};

/**
 * The plan's detail document — the card's own sections for this plan.
 *
 * @param {object} section the verification section the document carries
 * @returns {object} the document
 */
function planDetail(section = RUNNING_SECTION) {
  return {
    plan_id: PLAN_ID,
    phase: "verification_running",
    sections: [
      {
        kind: "status",
        title: "计划标题",
        plan_id: PLAN_ID,
        color: "blue",
        phase: "verification_running",
        phase_label: "验证中",
        running_sec: 130,
      },
      section,
    ],
    lines: [],
  };
}

/**
 * The scheduler panel's own read model.
 *
 * One plan is in it, and it is the plan under test: the panel draws a
 * card for it, and the card is where the plan's own detail lands.
 */
function schedulerSnapshot() {
  return {
    capacity: { total: 4, used: 1, source: "config" },
    queue: [],
    running: [],
    plans: [
      {
        plan_id: PLAN_ID,
        plan_name: "计划一",
        span: "running",
        phase: "verification_running",
        phase_label: "验证中",
        runtime: { label: "1 分" },
        capacity: { label: "1/4" },
      },
    ],
    counts: {},
    fleet: {},
    waiting: [],
    parked: [],
    framework_fixes: [],
    review_queue: [],
    stopping: [],
    generated_at: "2026-12-29T00:00:00Z",
  };
}

/**
 * A fetch stub that answers the page the way the server does.
 *
 * @param {object} options what the stub does with the detail document
 * @returns {Function} the stub
 */
function makeFetchStub(options = {}) {
  return async (url) => {
    const path = String(url);

    if (path.includes(`/api/verification/${PLAN_ID}/status`)) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          verification_status: "running",
          verification_round: 2,
          max_rounds: 5,
          verification_points: [],
        }),
      };
    }
    if (path.includes(`/api/verification/${PLAN_ID}/progress`)) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          vps: [],
          completed_vps: [],
          failed_vps: ["VP-003"],
          skipped_vps: [],
          current_vp: { id: "VP-011", title: "验证点十一" },
          pending_decisions: null,
        }),
      };
    }
    if (path.includes(`/api/scheduler/plan/${PLAN_ID}/detail`)) {
      if (options.detailFails) {
        return {
          ok: false,
          status: 500,
          json: async () => ({ detail: "boom" }),
        };
      }
      return {
        ok: true,
        status: 200,
        json: async () => options.detailDocument || planDetail(),
      };
    }
    if (path.includes("/api/scheduler/state")) {
      return { ok: true, status: 200, json: async () => schedulerSnapshot() };
    }
    if (path.includes(`/api/plan/${PLAN_ID}/status`)) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          progress_view: {
            tasks: { summary_label: "任务 116/116 完成" },
            runtime: { label: "已运行 71 小时 11 分" },
            phase: { code: "verification_running", label: "验证中" },
          },
        }),
      };
    }
    if (path.includes(`/api/plan/${PLAN_ID}/state`)) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          current_phase: "verification_running",
          flags: {},
        }),
      };
    }
    if (path.includes("/api/tasks/")) {
      return { ok: true, status: 200, json: async () => ({ tasks: [] }) };
    }

    return { ok: true, status: 200, json: async () => ({}) };
  };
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
 * A window with the plan open and its verification round on screen.
 *
 * @param {object} options what the fetch stub does
 * @returns {Promise<object>} the window
 */
async function openRunningRound(options = {}) {
  const window = makeWindow();
  window.fetch = makeFetchStub(options);
  window.confirm = () => true;
  window.alert = () => {};

  await window.resumePlan(PLAN_ID);
  await settle();
  await settle();
  await settle();

  return window;
}

/**
 * The card's own block on the page.
 *
 * @param {object} window the settled page
 * @returns {Element} the block
 */
function cardBlock(window) {
  const card = window.document.querySelector("#verification-card-detail");
  assert.ok(card, "the page has no #verification-card-detail element");
  return card;
}

/**
 * The block whose summary carries *needle*.
 *
 * @param {Element} card the card's own block
 * @param {string} needle the wording the summary carries
 * @returns {Element|null} the block, or null
 */
function blockWithSummary(card, needle) {
  return (
    Array.from(card.querySelectorAll("details")).find((details) => {
      const summary = details.querySelector(":scope > summary");
      return summary && summary.textContent.includes(needle);
    }) || null
  );
}

/**
 * The scheduler panel, with its list drawn.
 *
 * The panel only reads while it is on screen — that is what the tick
 * checks — so the view is put on screen the way the page puts it
 * there, and the list is drawn by the panel's own renderer.
 *
 * @param {object} options what the fetch stub does
 * @returns {Promise<object>} the window
 */
async function openSchedulerPanel(options = {}) {
  const window = makeWindow();
  window.fetch = makeFetchStub(options);
  window.confirm = () => true;
  window.alert = () => {};

  const view = window.document.querySelector("#scheduler-view");
  assert.ok(view, "the page has no #scheduler-view element");
  view.classList.remove("hidden");

  // The page is on screen.  jsdom says a document is hidden until it
  // is told otherwise, and the tick reads that before it reads
  // anything else — a hidden page is not polled, so the tick would
  // never run and the fold would never be redrawn.
  Object.defineProperty(window.document, "hidden", {
    value: false,
    configurable: true,
  });
  Object.defineProperty(window.document, "visibilityState", {
    value: "visible",
    configurable: true,
  });

  await window.loadSchedulerState({ quiet: true });
  await settle();

  return window;
}

/**
 * The scheduler panel, with the plan's card opened.
 *
 * The card is opened the way the operator opens it — by clicking its
 * header — so the detail that lands in it lands through the panel's
 * own write.
 *
 * @param {object} options what the fetch stub does
 * @returns {Promise<object>} the window
 */
async function openSchedulerCard(options = {}) {
  const window = await openSchedulerPanel(options);
  await window.togglePlanCard(PLAN_ID);
  await settle();
  return window;
}

/**
 * The open card's own block on the scheduler page.
 *
 * @param {object} window the settled page
 * @returns {Element} the block
 */
function planCardBlock(window) {
  const box = window.document.querySelector(".scheduler-plan-detail");
  assert.ok(box, "the scheduler page has no plan card on it");
  return box;
}

test("every line of the wording is a line of its own", async (t) => {
  const window = await openRunningRound();
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = cardBlock(window);

  // Every line of the wording is drawn, in the order the server sent
  // it: a heading is the summary of the block it opens, and a line that
  // carries its content is a line of its own.
  const drawn = Array.from(
    card.querySelectorAll(".scheduler-detail-text"),
    (el) => el.textContent.trim(),
  );

  assert.equal(
    drawn.length,
    CARD_SECTION_TEXT.split("\n").length,
    "the page drew fewer lines than the wording has — the wording is a " +
      "list, and a list that loses a line is a list the operator reads " +
      "wrong",
  );

  // The wording reads in the order the server sent it, and the first
  // line is the first thing the card said.
  assert.match(
    drawn[0],
    /正在验证/,
    "the first line on the page is not the first line of the wording",
  );

  // A line that is not a heading is a block of its own: the section is
  // a flex row, so a line that is not a block shares its row with the
  // line above it.  A heading is the summary of the block it opens.
  for (const el of card.querySelectorAll(".scheduler-detail-text")) {
    if (el.tagName === "SUMMARY") continue;
    assert.equal(
      el.tagName,
      "DIV",
      "a line of the wording is not a block of its own — the section is " +
        "a flex row, so a line that is not a block shares its row with " +
        "the line above it",
    );
  }
});

test("the card's markdown is drawn as the card draws it", async (t) => {
  const window = await openRunningRound();
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = cardBlock(window);
  const text = card.textContent;

  assert.doesNotMatch(
    text,
    /\*\*/,
    "the bold markers are on the screen — the operator is reading the " +
      "markers instead of the heading",
  );
  assert.doesNotMatch(
    text,
    /`/,
    "the code markers are on the screen — the operator is reading the " +
      "markers instead of the name",
  );

  assert.ok(
    card.querySelector("strong"),
    "no heading is drawn in bold — the card's own wording is markdown",
  );
  assert.ok(
    card.querySelector("code"),
    "no name is drawn as code — the card's own wording is markdown",
  );

  // A heading that carries a name inside it draws both.
  const heading = Array.from(card.querySelectorAll("strong")).find((el) =>
    el.textContent.includes("正在验证"),
  );
  assert.ok(heading, "the heading that names the VP in flight is not on the page");
  assert.ok(
    heading.querySelector("code"),
    "the name inside the heading is not drawn as code",
  );
});

test("the wording folds the way the card folds its blocks", async (t) => {
  const window = await openRunningRound();
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = cardBlock(window);

  const blocks = Array.from(card.querySelectorAll("details"));
  assert.ok(blocks.length > 1, "the wording is not folded at all");

  // The whole section opens: the operator reads the round's state at a
  // glance, and the header stays readable when it is folded.
  const outer = card.querySelector('[data-section="verification"] > details');
  assert.ok(outer, "the verification section does not fold");
  assert.ok(
    outer.hasAttribute("open"),
    "the verification section is folded by default — the operator has " +
      "to open it to see which round is running",
  );
  assert.match(
    outer.querySelector(":scope > summary").textContent,
    /验证状态/,
    "the folded section does not say what it is",
  );

  // The blocks under it are folded away: they are the round's history,
  // and history is what the operator opens when they want it.
  for (const needle of ["当前并行验证", "最近完成的 VP", "失败 VP"]) {
    const block = blockWithSummary(card, needle);
    assert.ok(block, `the ${needle} block is not on the page`);
    assert.ok(
      !block.hasAttribute("open"),
      `the ${needle} block is open by default — the round's history is ` +
        "what the operator opens when they want it",
    );
    assert.match(
      block.querySelector(":scope > summary").textContent,
      new RegExp(needle),
      `the ${needle} block does not carry the card's own heading`,
    );
  }

  // The block that lists the points that are running holds all of
  // them: the heading says how many, and the block holds that many.
  const running = blockWithSummary(card, "当前并行验证");
  const runningRows = Array.from(
    running.querySelectorAll(".scheduler-detail-text-line"),
    (el) => el.textContent.trim(),
  );
  assert.equal(
    runningRows.length,
    2,
    `the block that says two points are running holds ${runningRows.length} ` +
      "of them",
  );
});

test("the points that are running are listed one by one", async (t) => {
  const window = await openRunningRound();
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = cardBlock(window);

  const drawn = Array.from(card.querySelectorAll(".scheduler-detail-text"));

  // The heading says how many points are running.
  const heading = drawn.find((el) => el.textContent.includes("当前并行验证"));
  assert.ok(heading, "the heading that says how many points are running is not on the page");
  assert.match(
    heading.textContent,
    /\(2\)/,
    "the heading does not say how many points are running",
  );

  // Each point that is running is a line of its own — the operator
  // sees both of them, not one line that carries two.
  const running = drawn
    .map((el) => el.textContent.trim())
    .filter((text) => /^-\s*\[VP-01[12]\]/.test(text));

  assert.equal(
    running.length,
    2,
    `the wording says two points are running and draws ${running.length} ` +
      "of them as lines of their own — the operator cannot see what is " +
      "running now",
  );
  assert.ok(
    running.some((row) => row.includes("VP-011")),
    "the first point that is running is not on the page",
  );
  assert.ok(
    running.some((row) => row.includes("VP-012")),
    "the second point that is running is not on the page",
  );

  // The single pointer at the top is one point, and it is a line of
  // its own: it is not the list.
  const pointer = drawn.find((el) => el.textContent.includes("正在验证"));
  assert.ok(pointer, "the point in flight is not named on the page");
  assert.ok(
    !pointer.textContent.trim().startsWith("-"),
    "the pointer at the top is drawn as a row of the list — the one " +
      "point in flight and the points that are running are two " +
      "different facts",
  );
});

test("the failed points are named once", async (t) => {
  const window = await openRunningRound();
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = cardBlock(window);
  const text = card.textContent;

  const named = text.match(/VP-003/g) || [];
  assert.equal(
    named.length,
    1,
    `the failed point is named ${named.length} times on the page — the ` +
      "card's block names it with the reason it failed, and the page " +
      "must not name it a second time",
  );

  // The reason is still there: it is the card's own wording.
  assert.match(
    text,
    /断言失败/,
    "the reason the point failed is not on the page — the page used to " +
      "name the point without saying why it failed",
  );
});

/**
 * How many times the page says *needle*.
 *
 * @param {string} text the text on the page
 * @param {string} needle the words to count
 * @returns {number} the count
 */
function countOf(text, needle) {
  return (text.match(new RegExp(needle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "g")) || []).length;
}

test("the plan page keeps the fold the operator opened", async (t) => {
  const window = await openRunningRound();
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = cardBlock(window);
  const opened = blockWithSummary(card, "当前并行验证");
  assert.ok(opened, "the running block is not on the page");
  assert.ok(!opened.open, "the running block is open before the operator opened it");

  // The operator opens it.
  opened.open = true;

  // The tick: the page re-reads the plan and redraws the block.
  await window.fetchVerificationStatus();
  await settle();

  const after = cardBlock(window);
  const redrawn = blockWithSummary(after, "当前并行验证");
  assert.ok(redrawn, "the redraw lost the running block");
  assert.ok(
    redrawn.open,
    "the fold the operator opened closed itself under their hand — the " +
      "page re-reads the plan every five seconds, and a fold that " +
      "cannot be held open is a fold nobody opened",
  );
});

test("the plan page keeps the fold the operator closed", async (t) => {
  const window = await openRunningRound();
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = cardBlock(window);
  const outer = card.querySelector('[data-section="verification"] > details');
  assert.ok(outer, "the verification section does not fold");
  assert.ok(outer.open, "the verification section is closed before the operator closed it");

  // The operator folds the whole section away.
  outer.open = false;

  await window.fetchVerificationStatus();
  await settle();

  const after = cardBlock(window);
  const redrawn = after.querySelector('[data-section="verification"] > details');
  assert.ok(redrawn, "the redraw lost the verification section");
  assert.ok(
    !redrawn.open,
    "the fold the operator closed opened itself again — the section " +
      "is the round's state at a glance, and a section that opens " +
      "under the operator's hand is a section nobody folded",
  );
});

test("the scheduler page keeps the fold the operator opened", async (t) => {
  const window = await openSchedulerCard();
  t.after(async () => {
    await settle();
    window.close();
  });

  const box = planCardBlock(window);
  const opened = blockWithSummary(box, "当前并行验证");
  assert.ok(opened, "the plan's card does not carry the round's blocks");

  // The operator opens it.
  opened.open = true;

  // The tick: the panel re-reads the plan, redraws its list — the
  // redraw replaces the cards themselves — and writes the answer into
  // the card that is on the page now.
  await window.refreshScheduler();
  await settle();

  const after = planCardBlock(window);
  const redrawn = blockWithSummary(after, "当前并行验证");
  assert.ok(redrawn, "the tick lost the round's blocks");
  assert.ok(
    redrawn.open,
    "the fold the operator opened closed itself under their hand — the " +
      "panel redraws its cards every five seconds, and the redraw " +
      "replaces the card the fold was on",
  );
});

test("the scheduler page keeps the fold the operator closed", async (t) => {
  const window = await openSchedulerCard();
  t.after(async () => {
    await settle();
    window.close();
  });

  const box = planCardBlock(window);
  const outer = box.querySelector('[data-section="verification"] > details');
  assert.ok(outer, "the plan's card does not fold its verification section");
  assert.ok(outer.open, "the section is closed before the operator closed it");

  outer.open = false;

  await window.refreshScheduler();
  await settle();

  const after = planCardBlock(window);
  const redrawn = after.querySelector('[data-section="verification"] > details');
  assert.ok(redrawn, "the tick lost the verification section");
  assert.ok(
    !redrawn.open,
    "the fold the operator closed opened itself again on the scheduler page",
  );
});

test("a round that is over still names the points that failed", async (t) => {
  const window = await openSchedulerCard({
    detailDocument: planDetail(QUIET_SECTION),
  });
  t.after(async () => {
    await settle();
    window.close();
  });

  const text = planCardBlock(window).textContent;

  // The wording of a round that is not running carries no failure
  // block at all, so the rows are the only place the points are named.
  for (const id of ["VP-003", "VP-007"]) {
    assert.equal(
      countOf(text, id),
      1,
      `the failed point ${id} is named ${countOf(text, id)} times — the ` +
        "wording does not name it at all, and a point the page does not " +
        "name is a point nobody knows failed",
    );
  }
});

test("a round with more failures than the card lists names all of them", async (t) => {
  const window = await openSchedulerCard({
    detailDocument: planDetail(FOUR_FAILURES_SECTION),
  });
  t.after(async () => {
    await settle();
    window.close();
  });

  const text = planCardBlock(window).textContent;

  // The card lists the first three and points at the report for the
  // rest; the page must show the fourth as well — and must not say
  // the first three twice.
  for (const id of ["VP-001", "VP-002", "VP-003", "VP-004"]) {
    assert.equal(
      countOf(text, id),
      1,
      `the failed point ${id} is named ${countOf(text, id)} times — the ` +
        "card's own block names some of them, and a point the page " +
        "names twice is a point the operator reads twice",
    );
  }
});

test("the wording cannot bring its own tags onto the page", async (t) => {
  const window = await openRunningRound({
    detailDocument: planDetail(HOSTILE_SECTION),
  });
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = cardBlock(window);

  assert.equal(
    card.querySelector("img, script"),
    null,
    "the wording's own tags reached the DOM — the wording is the " +
      "server's, and the page draws it rather than running it",
  );

  // The wording is still on the page: the operator reads the server's
  // words, not a filtered version of them.
  const text = card.textContent;
  for (const literal of [
    "<img src=x onerror=alert(1)>",
    "<script>alert(2)</script>",
    "<script>alert(3)</script>",
    "<img src=x onerror=alert(4)>",
  ]) {
    assert.ok(
      text.includes(literal),
      `the page lost ${literal} — the wording is escaped, not edited`,
    );
  }
});
