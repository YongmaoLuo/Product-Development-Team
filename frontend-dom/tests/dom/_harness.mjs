/**
 * The DOM the frontend renders into.
 *
 * The page under test is the page in the tree: ``frontend/index.html``
 * is parsed and ``frontend/app.js`` is evaluated into it, so a change
 * to the frontend is a change to what the tests see.  Nothing here is
 * a copy of the markup, and nothing here is a mock of the renderers.
 *
 * Two things are deliberately not what a browser gives you.
 *
 * The first is the scripts inside the page.  jsdom is created with
 * ``runScripts: "outside-only"``, so the ``<script src="app.js">`` in
 * the page never runs; the application source is evaluated by hand
 * instead, which is also what puts the render functions on the
 * window for the tests to call.
 *
 * The second is ``DOMContentLoaded``.  app.js registers ``init`` on it,
 * and ``init`` is the only part of the file that talks to the server:
 * it fires three reads and starts two poll timers.  A harness that let
 * it run would try to fetch (there is no server here, and jsdom has no
 * ``fetch``), and it would leave a 30-second interval running that
 * keeps the node process alive long after the test is over.  So the
 * registration is intercepted and dropped: the renderers under test
 * are pure, and a page that never booted is the honest way to test
 * them.
 *
 * The window belongs to the caller.  Close it when the test is done —
 * ``window.close()`` — so the jsdom instance is torn down with it.
 */

import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { JSDOM } from "jsdom";

/**
 * ``frontend/`` — the panel under test.
 *
 * Three levels up from ``frontend-dom/tests/dom/`` is the repository
 * root, and the panel is the ``frontend/`` directory inside it.  The
 * npm project that carries these contracts lives in ``frontend-dom/``
 * rather than inside ``frontend/``, because the panel is served as it
 * is written and must stay four hand-written files.
 */
const FRONTEND_DIR = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "..",
  "..",
  "frontend",
);

const INDEX_HTML = path.join(FRONTEND_DIR, "index.html");
const APP_JS = path.join(FRONTEND_DIR, "app.js");

/**
 * Evaluate the application into the window without letting the page
 * boot.
 *
 * The interception is in place only while the source is evaluated: the
 * application registers its ``DOMContentLoaded`` handler while it is
 * being evaluated, and every other listener it registers (the hash
 * change, the visibility change) is left alone.
 */
function evaluateWithoutBooting(window, source) {
  const document = window.document;
  const addEventListener = document.addEventListener.bind(document);
  document.addEventListener = function (type, listener, options) {
    if (type === "DOMContentLoaded") return undefined;
    return addEventListener(type, listener, options);
  };
  try {
    window.eval(source);
  } finally {
    delete document.addEventListener;
  }
}

/**
 * A jsdom window with the frontend loaded into it.
 *
 * @returns {import("jsdom").JSDOM["window"]} the window, with
 *   ``renderSidebar``, ``schedulerCardDetailHtml`` and
 *   ``renderProgressView`` on it.
 */
export function makeWindow() {
  const dom = new JSDOM(fs.readFileSync(INDEX_HTML, "utf8"), {
    url: "http://localhost/",
    runScripts: "outside-only",
  });
  const { window } = dom;
  evaluateWithoutBooting(window, fs.readFileSync(APP_JS, "utf8"));
  return window;
}
