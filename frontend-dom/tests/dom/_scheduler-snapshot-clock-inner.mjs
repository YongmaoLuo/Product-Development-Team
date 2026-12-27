/**
 * The snapshot stamp, read in a process whose **timezone and locale are
 * both pinned**.
 *
 * Why a separate process
 * ----------------------
 *
 * The contract this file helps prove is that the stamp is read on the
 * operator's clock — *the reader's* clock, whatever machine the panel
 * happens to be opened on.  Two things about the reader's clock cannot
 * be pinned from inside a running process:
 *
 * * the **timezone** can (Node re-reads ``process.env.TZ`` when it is
 *   assigned), and
 * * the **locale** cannot.  ``Intl``'s default locale is fixed when the
 *   process starts, so ``toLocaleString()`` renders a 12-hour clock in
 *   ``en-US`` and a 24-hour one in ``en-GB`` — and the rendered text is
 *   what the panel shows.
 *
 * A child process is the only place the locale can be pinned, so the
 * contract test starts one with ``TZ=Asia/Shanghai`` and
 * ``LC_ALL=en_GB.UTF-8`` and reads what the panel drew.
 *
 * This file is **not** a test file: the npm script runs
 * ``tests/dom/*.test.mjs``, and this file is named so that it is not
 * picked up by that glob.  It is run by hand, by the contract test.
 */

import { makeWindow } from "./_harness.mjs";

/**
 * A UTC stamp, the shape the clock writer produces.
 *
 * @type {string}
 */
const STAMP = "2026-12-27T09:48:55Z";

const window = makeWindow();

window.renderSchedulerCapacity({
  generated_at: STAMP,
  capacity: { total: 4, source: "configured" },
});

const text = window.document.querySelector("#scheduler-view-generated-at").textContent;
const resolved = Intl.DateTimeFormat().resolvedOptions();

window.close();

process.stdout.write(
  JSON.stringify({
    text,
    locale: resolved.locale,
    timeZone: resolved.timeZone,
  }),
);
