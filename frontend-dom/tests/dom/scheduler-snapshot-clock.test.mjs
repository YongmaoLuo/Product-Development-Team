/**
 * The snapshot stamp reads on the operator's clock.
 *
 * The scheduler panel's corner carries a 「快照」 stamp: the moment the
 * reading behind the panel was taken.  The server writes that moment in
 * **UTC** — the wire format is UTC everywhere — but the operator reads
 * it on **their own** clock.  A stamp printed raw is a time in nobody's
 * timezone: it is eight hours off the wall clock of every reader east
 * of Greenwich, and the reader has to do the arithmetic themselves
 * before they can believe it.
 *
 * The panel already has the right helper for this: the finishing row's
 * time is drawn by ``schedulerLocalTime()``, and the snapshot stamp is
 * drawn by the same one, so the two corners of the panel say the same
 * kind of thing in the same way.
 *
 * A stamp that cannot be read is a **dash**, never the raw string: the
 * raw string of an unreadable stamp is a time in no timezone at all,
 * and a dash says "the server did not say" without pretending
 * otherwise.
 *
 * The page under test is the file in the tree: the harness loads
 * ``frontend/index.html`` into jsdom and evaluates ``frontend/app.js``
 * into it, so a change to the frontend is a change to what these tests
 * see.  The renderer under test is the one the scheduler panel calls:
 * ``renderSchedulerCapacity()``.
 */

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { makeWindow } from "./_harness.mjs";

/**
 * A UTC stamp, the shape the clock writer produces.
 *
 * @type {string}
 */
const STAMP = "2026-12-27T09:48:55Z";

/**
 * The timezone the reader is pinned to — a non-UTC one, so the test
 * proves the conversion on a runner whose own clock is UTC.
 *
 * @type {string}
 */
const TZ = "Asia/Shanghai";

/**
 * The runner whose timezone *and* locale are pinned.
 *
 * ``Intl``'s default locale is fixed when the process starts, so the
 * 24-hour reading of the stamp can only be asked of a child process.
 *
 * @type {string}
 */
const INNER = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  "_scheduler-snapshot-clock-inner.mjs",
);

/**
 * The reading of a stamp in the reader's timezone.
 *
 * Computed through ``Intl`` on purpose: the panel reads the clock with
 * ``toLocaleString()``, so the expected value is computed by a
 * **different** mechanism than the one under test, and with the
 * timezone named outright rather than taken from the ambient machine.
 * A test that copied the panel's own arithmetic would agree with it
 * even when both were wrong.
 *
 * @param {string} stamp the UTC stamp
 * @param {string} locale the locale to read it in
 * @returns {string} the local reading
 */
function localReading(stamp, locale = undefined) {
  return new Intl.DateTimeFormat(locale, {
    timeZone: TZ,
    year: "numeric",
    month: "numeric",
    day: "numeric",
    hour: "numeric",
    minute: "numeric",
    second: "numeric",
  }).format(new Date(stamp));
}

/**
 * The clock of a stamp in the reader's timezone, as ``HH:MM:SS``.
 *
 * @param {string} stamp the UTC stamp
 * @param {string} locale the locale to read it in
 * @returns {string} the local clock
 */
function localClock(stamp, locale = undefined) {
  return new Intl.DateTimeFormat(locale, {
    timeZone: TZ,
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).format(new Date(stamp));
}

/**
 * Draw the snapshot stamp and read what the panel drew.
 *
 * @param {object} snapshot the snapshot the server sent
 * @returns {string} the text of the stamp
 */
function drawnStamp(snapshot) {
  const window = makeWindow();
  try {
    window.renderSchedulerCapacity(snapshot);
    return window.document.querySelector("#scheduler-view-generated-at").textContent;
  } finally {
    window.close();
  }
}

test("the snapshot stamp reads on the operator's clock", () => {
  const previous = process.env.TZ;
  process.env.TZ = TZ;
  try {
    assert.equal(
      Intl.DateTimeFormat().resolvedOptions().timeZone,
      TZ,
      "the runtime timezone pin did not take effect, so this test could " +
        "not tell a converted stamp from a raw one",
    );

    const text = drawnStamp({
      generated_at: STAMP,
      capacity: { total: 4, source: "configured" },
    });

    assert.notEqual(
      text,
      STAMP,
      "the raw UTC stamp is on the panel — the reader is shown a time in " +
        "nobody's timezone",
    );
    assert.ok(
      !text.includes("T") && !text.includes("Z"),
      `the panel shows an ISO stamp rather than a local reading: ${text}`,
    );
    assert.equal(
      text,
      localReading(STAMP),
      "the stamp is not the local reading of the server's UTC stamp",
    );
  } finally {
    if (previous === undefined) delete process.env.TZ;
    else process.env.TZ = previous;
  }
});

test("the snapshot stamp reads in the reader's timezone, on a 24-hour clock", () => {
  const result = spawnSync(process.execPath, [INNER], {
    env: {
      ...process.env,
      TZ,
      LC_ALL: "en_GB.UTF-8",
      LANG: "en_GB.UTF-8",
    },
    encoding: "utf8",
  });

  assert.equal(
    result.status,
    0,
    `the pinned run failed:\n${result.stderr}`,
  );

  const report = JSON.parse(result.stdout);

  assert.equal(
    report.timeZone,
    TZ,
    "the pinned run did not run in the pinned timezone",
  );

  const expected = localClock(STAMP, "en-GB");
  assert.equal(
    expected,
    "17:48:55",
    "the expected reading is not the reading of the stamp in Asia/Shanghai",
  );

  assert.ok(
    report.text.includes(expected),
    `the panel does not carry the local reading (${expected}): ${report.text}`,
  );
  assert.ok(
    !report.text.includes("09:48:55"),
    `the panel still carries the UTC reading: ${report.text}`,
  );
});

test("a snapshot with no stamp says so", () => {
  const text = drawnStamp({ capacity: { total: 4, source: "configured" } });

  assert.equal(
    text,
    "—",
    "a snapshot with no stamp drew something other than a dash",
  );
});

test("a stamp that cannot be read is not shown raw", () => {
  const text = drawnStamp({
    generated_at: "not-a-date",
    capacity: { total: 4, source: "configured" },
  });

  assert.equal(
    text,
    "—",
    "a stamp that cannot be read was shown as it came in — the panel " +
      "claims a time it cannot know",
  );
});
