/**
 * The plan page's verification progress: the card's own block, and the
 * round's status on every verification point.
 *
 * The page used to say less about a running round than the Feishu card
 * did: a progress strip with three badges, and a list of ninety-one
 * verification points whose icon was the same dot for every one of them.
 * The operator saw the page and the card tell two different stories
 * about the same round.
 *
 * The fix is not a second wording on the page — it is the card's own
 * block.  The plan's detail document carries the ``verification``
 * section the Feishu card renders, and the page draws that section as
 * it is.  So there is one wording for "总进度", and it is the card's.
 *
 * The points' status is the other half: the point LIST is the plan's
 * own definition and the STATUS belongs to the round, so the two are
 * joined by id — a point draws the tick its round gave it.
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
 * The verification points as the plan DEFINES them.
 *
 * The definition carries no status — a point is an id, a title and a
 * method — which is exactly why every point used to draw the same dot.
 */
const POINTS = [
  { id: "VP-010", title: "验证点十", verification_method: "pytest" },
  { id: "VP-011", title: "验证点十一", verification_method: "pytest" },
  { id: "VP-012", title: "验证点十二", verification_method: "pytest" },
  { id: "VP-003", title: "验证点三", verification_method: "pytest" },
];

/**
 * The round's progress: the same points, with the round's status on
 * each of them.
 */
const ROUND_VPS = [
  { id: "VP-010", title: "验证点十", status: "completed" },
  { id: "VP-011", title: "验证点十一", status: "running" },
  { id: "VP-012", title: "验证点十二", status: "pending" },
  { id: "VP-003", title: "验证点三", status: "failed" },
];

/**
 * The card's own verification block, as the detail document carries it.
 *
 * The wording is the card's — the round line, the VP in flight, the
 * progress bar with its chips, the parallel verification list, the
 * recently finished VPs, the failed one and the reuse judgement.  The
 * chips carry a count of seventy and one of thirty: counts that end in
 * a zero digit are counts, and the bar must show them.
 */
const CARD_SECTION_TEXT = [
  "**🔄 当前轮次：round 2/5**（status = `running`）",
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

/**
 * The plan's detail document — the card's own sections for this plan.
 *
 * @returns {object} the document
 */
function planDetail() {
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
      {
        kind: "verification",
        status: "running",
        round: 2,
        max_rounds: 5,
        stop_reason: null,
        failed_vps: [{ id: "VP-003", title: "验证点三" }],
        text: CARD_SECTION_TEXT,
      },
    ],
    lines: [],
  };
}

/**
 * A fetch stub that answers the page the way the server does.
 *
 * The verification answers are the ones the page reads: the plan's
 * definition of its points, the round's status on them, and the card's
 * own block.  Everything else the page asks for on the way to the
 * verification panel is answered emptily.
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
          verification_points: POINTS,
        }),
      };
    }
    if (path.includes(`/api/verification/${PLAN_ID}/progress`)) {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          vps: ROUND_VPS,
          completed_vps: ["VP-010"],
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
      return { ok: true, status: 200, json: async () => planDetail() };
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

test("the verification area shows the card's own block", async (t) => {
  const window = await openRunningRound();
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = window.document.querySelector("#verification-card-detail");
  assert.ok(card, "the page has no #verification-card-detail element");

  const text = card.textContent;

  assert.match(text, /📈 总进度/, "the progress bar is not on the page");
  assert.match(
    text,
    /✅70/,
    "a count of seventy is not on the page — a count that ends in a zero " +
      "digit is a count, and the bar used to drop it",
  );
  assert.match(text, /⏳30/, "the in-flight count is not on the page");
  assert.match(text, /当前并行验证 \(2\)/, "the parallel verification list is missing");
  assert.match(text, /VP-011/, "the VP in flight is not named");
  assert.match(text, /最近完成的 VP/, "the recently finished VPs are missing");
  assert.match(text, /VP-010/, "the recently finished VP is not named");
  assert.match(text, /失败 VP/, "the failed VPs are missing");
  assert.match(text, /VP-003/, "the failed VP is not named");
  assert.match(text, /复用判断/, "the reuse judgement is missing");
  assert.match(text, /round 2\/5/, "the round is not named");
});

test("every verification point draws the icon its round gave it", async (t) => {
  const window = await openRunningRound();
  t.after(async () => {
    await settle();
    window.close();
  });

  const icons = new Map(
    Array.from(
      window.document.querySelectorAll("#verification-points-list .verification-point"),
      (el) => [
        el.dataset.vpId,
        el.querySelector(".verification-point-icon").textContent.trim(),
      ],
    ),
  );

  assert.equal(icons.size, POINTS.length, "the page drew fewer points than it was given");
  assert.equal(icons.get("VP-010"), "✅", "a finished VP does not draw the tick");
  assert.equal(icons.get("VP-011"), "🔄", "a VP in flight does not draw the arrow");
  assert.equal(icons.get("VP-012"), "⏳", "a waiting VP does not draw the hourglass");
  assert.equal(icons.get("VP-003"), "❌", "a failed VP does not draw the cross");

  const dots = Array.from(icons.values()).filter((icon) => icon === "•");
  assert.equal(
    dots.length,
    0,
    "a point still draws the plain dot — the page is drawing the plan's " +
      "definition instead of the round's status",
  );
});

test("the page draws the card's wording, not a wording of its own", async (t) => {
  const window = await openRunningRound();
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = window.document.querySelector("#verification-card-detail");
  const text = card.textContent;

  // The counts the card renders are the ones on the page.  The page
  // does not count the VPs a second time.
  assert.match(text, /70% \(70\/100\)/, "the card's own ratio is not on the page");

  // ... and the page writes no progress bar of its own next to it.
  const counts = window.document.querySelector("#verification-counts-detail");
  assert.doesNotMatch(
    counts.textContent,
    /📈 总进度/,
    "the page wrote a progress bar of its own — the card's block is the " +
      "one wording for it",
  );
});

test("a card block that cannot be read costs the page nothing", async (t) => {
  const window = await openRunningRound({ detailFails: true });
  t.after(async () => {
    await settle();
    window.close();
  });

  const card = window.document.querySelector("#verification-card-detail");
  assert.equal(
    card.textContent.trim(),
    "",
    "a detail document that could not be read still drew a card block",
  );

  // The failed VPs are still named — by the panel the page drew
  // before, so a failed read takes nothing away.
  const counts = window.document.querySelector("#verification-counts-detail");
  assert.match(
    counts.textContent,
    /失败的验证点/,
    "the failed VPs are gone from the page — the fallback lost what the " +
      "page used to show",
  );
});
