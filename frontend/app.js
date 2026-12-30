/**
 * Spec-Driven Dev System — Frontend Application v2
 * Supports: Interview → PRD → PRD Review Loop → [Arch → Arch Review Loop] →
 *           [Test → Test Review Loop] → Tasks
 */

const API = "/api";

// --- State ---
let currentPlanId = null;
let currentPlanState = null;
let interviewStarted = false;
window.verificationState = null;

// --- Sidebar ---

/** The one place a phase becomes text.

    The **label** is the server's: every row that carries a phase
    carries its Chinese label beside it, read from one table
    (``backend/plan_state.PHASE_LABELS``).  The frontend used to keep
    two tables of its own and they disagreed — ``interviewed`` was
    「需求收集」 in one and 「已访谈」 in the other — so the page showed
    one plan under two names.  There is no table here any more: this
    function combines what it is given.

    The **phase** stays in the brackets: it is the machine value the
    rest of the system speaks, and an operator reading 「验证中」 needs
    to be able to name the phase without guessing.

    A row that carries no label reads 「未知阶段」 — the server's own
    fallback word.  A row that carries no phase shows its label alone.

    The programmatic uses of a phase — ``phaseClass()``, the
    conditionals that route a plan, the ``data-*`` attributes — do not
    come through here: they read the raw phase, because they decide
    *what* to show, not what the phase is called.

    2026-11-20 (base 合并): base added a table of its own — a
    ``phaseLabel`` helper keyed by the listing's status bucket — to
    name the execution phases (running, failed, completed, stopped,
    verification, conflict, archived) in the sidebar; this block is
    where the two tables met.  Both sides want the same thing said: a
    plan in one of those phases reads as a Chinese word in the sidebar,
    not as ``running``.  That word now comes from the server's one
    table, which already names every one of them (executing →
    「执行中」, failed → 「失败」, completed → 「已完成」, stopped →
    「已停止」, verification_running → 「验证中」, archived →
    「已归档」), and every listing row carries it beside the phase.
    So the sidebar says it through this function, and the frontend
    keeps no second table to drift from the server's. */
function formatPhase(entry) {
    const { phase, label } = entry || {};
    const raw = phase === null || phase === undefined ? "" : String(phase).trim();
    const text = label === null || label === undefined ? "" : String(label).trim();
    const name = text || "未知阶段";
    return raw ? `${name}（${raw}）` : name;
}

function phaseClass(status) {
    const known = [
        "new",
        "interviewed",
        "prd",
        "reviewed",
        "queued",
        "running",
        "failed",
        "completed",
        "stopped",
        "verification",
        "conflict",
        "archived",
    ];
    return known.includes(status) ? `phase-${status}` : "phase-default";
}

async function loadSidebar() {
    try {
        const data = await api("/plans");
        const plans = Array.isArray(data) ? data : (data.plans || []);
        renderSidebar(plans);
    } catch (err) {
        renderSidebarError(err);
    }
}

/** The sidebar could not read the plans.  Say so.

    「暂无计划」 is a statement about a read that SUCCEEDED and found
    nothing.  After a refusal — ``GET /api/plans`` answers 503 when the
    instance's data plane does not describe the plans tree it serves —
    it is a lie: the operator is told there is nothing to work on when
    in fact the backend refused to answer.  The failure is painted
    instead, with the reason the request wrapper threw. */
function renderSidebarError(err) {
    const container = $("#sidebar-plans");
    if (!container) return;
    const reason = err && err.message ? String(err.message) : String(err || "");
    container.innerHTML = `
        <div class="sidebar-empty">计划列表加载失败<br>${escapeHtml(reason)}</div>`;
}

function renderSidebar(plans) {
    const container = $("#sidebar-plans");
    if (!plans || !plans.length) {
        container.innerHTML = '<div class="sidebar-empty">暂无计划<br>点击 + 新建</div>';
        return;
    }
    container.innerHTML = plans.map((p) => {
        // The phase and its label are the server's; the pill's colour
        // is the listing's own bucket, which is a CSS class and not a
        // label — so it keeps reading the raw status.
        const phaseText = formatPhase({ phase: p.phase, label: p.label });
        return `
        <div class="sidebar-plan-item${escapeHtml(currentPlanId === p.id ? " active" : "")}" data-plan="${escapeHtml(p.id)}">
            <div class="sidebar-plan-name">${escapeHtml(p.id)}</div>
            <div class="sidebar-plan-phase ${escapeHtml(phaseClass(p.status))}">${escapeHtml(phaseText)}</div>
            <div class="sidebar-plan-dots">
                <span class="sidebar-plan-dot${escapeHtml(p.steps.interview ? " done" : "")}"></span>
                <span class="sidebar-plan-dot${escapeHtml(p.steps.prd ? " done" : "")}"></span>
                <span class="sidebar-plan-dot${escapeHtml(p.steps.review ? " done" : "")}"></span>
                <span class="sidebar-plan-dot${escapeHtml(p.steps.arch ? " done" : "")}"></span>
                <span class="sidebar-plan-dot${escapeHtml(p.steps.test ? " done" : "")}"></span>
                <span class="sidebar-plan-dot${escapeHtml(p.steps.tasks ? " done" : "")}"></span>
            </div>
        </div>
    `;
    }).join("");

    container.querySelectorAll(".sidebar-plan-item").forEach((item) => {
        item.addEventListener("click", () => {
            resumePlan(item.dataset.plan);
        });
    });
}

function updateSidebarActiveItem(planId) {
    $$(".sidebar-plan-item").forEach((item) => {
        item.classList.toggle("active", item.dataset.plan === planId);
    });
}

// --- Sidebar auto-refresh ---

/** How often the sidebar re-reads the plan list.

    The plan list moves while the operator works: a plan starts, a run
    ends, a plan is archived.  The sidebar was painted once, at load
    time, so the status it showed was the status the plan had when the
    page was opened — and, for a plan started from another tab, the
    status it had before this page existed. */
const SIDEBAR_POLL_MS = 30000;

/** The one timer handle.  A second handle would be a second set of
    reads against the same list. */
let _sidebarPoller = null;

/** Re-read the plan list and repaint the sidebar.

    The read is the one the existing ``loadSidebar`` already performs,
    with the one failure behaviour it already has: a refused read
    paints 「计划列表加载失败」 into the sidebar and raises no dialog. */
async function refreshSidebar() {
    if (document.hidden) return;
    await loadSidebar();
}

/** Start the sidebar's timer.

    The previous timer is stopped first, so a second call leaves one
    timer instead of two.  A hidden page starts no timer at all:
    nobody is looking at the sidebar, and every tick would cost the
    backend a read nobody sees. */
function startSidebarPolling() {
    stopSidebarPolling();
    if (document.hidden) return;
    _sidebarPoller = setInterval(refreshSidebar, SIDEBAR_POLL_MS);
}

/** Stop the sidebar's timer. */
function stopSidebarPolling() {
    if (_sidebarPoller) {
        clearInterval(_sidebarPoller);
        _sidebarPoller = null;
    }
}

/** The page came back to the foreground.

    The plan list may have moved on while the page was hidden — a plan
    started from another tab, a run that ended.  The list is read once
    right away, and only then the timer is started again, so the first
    read after a long absence is not one tick late. */
function handleSidebarVisibilityChange() {
    if (document.hidden) {
        stopSidebarPolling();
        return;
    }
    refreshSidebar();
    startSidebarPolling();
}

// --- Helpers ---

// See frontend/api.js — the same guard header, for the same reason:
// a custom header forces a CORS preflight that this server never grants,
// so a foreign page cannot drive the loopback API from the browser.
const REQUEST_GUARD_HEADERS = { "X-PDT-Request": "1" };

/** Mark a failure that happened before any response arrived.

    The browser's fetch rejects with a TypeError when the connection
    was refused or cut — "Failed to fetch" — and that rejection carries
    no status code, because no server ever answered.  The mark is
    what lets a caller tell 「the server said no」 from 「the server was
    not there」: the first is a fact about the data, the second is a
    fact about the connection, and the panel draws them differently.

    The mark goes on the error that was thrown rather than on a new
    one: the message is the browser's own, and a caller that logs the
    failure logs what the browser said. */
function markTransportFailure(err) {
    if (err && typeof err === "object") {
        err.transport = true;
        return err;
    }
    const failure = new Error(String(err));
    failure.transport = true;
    return failure;
}

/** Did the request fail before any response came back?

    Two failures, two different facts:

    * the server answered and refused — an HTTP status, a reason the
      data update failed, and a state the operator has to act on;
    * the server never answered — the connection was refused or cut,
      which is what a restart looks like from the browser, and the
      next read may well succeed.

    The mark is put on by ``api()`` at the moment the fetch itself
    failed.  The status code is the other half of the answer: an
    error that carries one was answered by the server, whatever else
    happened to it. */
function isTransportFailure(err) {
    if (!err || typeof err !== "object") return false;
    if (err.transport !== true) return false;
    if (err.status !== undefined && err.status !== null) return false;
    return true;
}

async function api(path, options = {}) {
    const { headers, ...rest } = options;
    let res;
    try {
        res = await fetch(`${API}${path}`, {
            ...rest,
            headers: {
                ...REQUEST_GUARD_HEADERS,
                "Content-Type": "application/json",
                ...(headers || {}),
            },
        });
    } catch (err) {
        // The request never came back with a response at all: the
        // server was not listening, or the connection was cut on the
        // way.  Nothing answered, so this is not a refusal — and a
        // caller that has to tell the two apart cannot do it from the
        // message alone.
        throw markTransportFailure(err);
    }
    if (!res.ok) {
        let err = await res.json().catch(() => ({ detail: res.statusText }));
        let detail = err.detail;
        if (Array.isArray(detail) && detail.length) detail = JSON.stringify(detail);
        const error = new Error(detail || `HTTP ${res.status}`);
        // The status code travels with the failure: a caller that has
        // to tell one refusal from another — a 409 from a write that
        // may not happen yet, say — cannot do it from the message
        // alone, because the message is the server's word for it.
        error.status = res.status;
        error.detail = err.detail;
        error.error = err.error;
        throw error;
    }
    return res.json();
}

function $(sel) { return document.querySelector(sel); }
function $$(sel) { return document.querySelectorAll(sel); }

/** Run a load the page does not wait for, without letting its failure
    escape.

    ``init()`` fires three loads and returns: the plans list, the
    sidebar, the scheduler state.  A promise nobody holds is a promise
    whose rejection nobody catches — and an uncaught rejection is a
    page-level failure (the browser reports it as an unhandled promise
    rejection, and the end-to-end acceptance criteria count it as one).

    The loader paints its own error state; this is the net under it: a
    loader that rejects anyway must not take the page down with it.
    The failure is written to the console, where the operator's screen
    already carries the loader's own error state. */
function loadInBackground(loader, label) {
    try {
        const result = loader();
        if (result && typeof result.catch === "function") {
            result.catch((err) => {
                console.error(`[${label}] load failed:`, err);
            });
        }
    } catch (err) {
        console.error(`[${label}] load failed:`, err);
    }
}
// The legacy escaping helper — the renderers that predate escapeHtml()
// still call this one.  It must never throw: a task id in tasks.json is
// allowed to be a **number**, and `s.replace` on a Number is a TypeError
// that used to blank the whole task list (loadTasks catches it and paints
// 「任务尚未生成」 over a plan that *has* tasks — silently, with a clean
// console).  Coerce first, escape second.
//
// The escaped set is deliberately unchanged: escapeHtml() also escapes the
// apostrophe, and adding it here would change what the page renders.
function esc(s) { return String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;"); }

// HTML-escape for innerHTML template interpolation. Used by every plan/task
// view renderer so server-supplied fields (plan id, status, title, etc.) cannot
// reach innerHTML verbatim. Null / undefined / numbers are coerced to strings
// rather than throwing — render-time data can be missing without bringing the
// view down.
function escapeHtml(value) {
    return String(value == null ? "" : value)
        .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// The card's own markdown, drawn the way the card draws it.
//
// The wording the server sends is the card's wording, and the card
// (Feishu, lark_md) draws a heading as bold and a name as code.  The
// panel draws the same two, so the operator reads the sentence instead
// of the markers — a line that says 「**📊 验证进度：**」 on screen is
// a line the operator has to decode.
//
// The value handed in must ALREADY be escaped: the caller escapes it
// first (escapeHtml) and this only turns the markers into tags, so the
// only tags that can reach the DOM are the ones written here.  A raw
// value would carry its own tags onto the page, which is why the name
// says what the value is.
//
// Two markers, two tags: `**x**` is bold and `x` is code.  The scan
// takes the leftmost marker first, so a marker inside a code span is
// part of that span and not a marker of its own; and a code span
// inside a bold one is drawn too — the card's own wording has both
// (``**🔄 正在验证：`[VP-066]`**``).
function renderEscapedMarkdown(escaped) {
    const codeSpans = (text) => String(text).replace(
        /`([^`]+)`/g,
        (match, inner) => "<code>" + inner + "</code>",
    );
    return String(escaped == null ? "" : escaped).replace(
        /(\*\*[^*]+\*\*|`[^`]+`)/g,
        (match) => (match.charAt(0) === "`"
            ? codeSpans(match)
            : "<strong>" + codeSpans(match.slice(2, -2)) + "</strong>"),
    );
}

// --- Step indicator ownership ---
//
// The step indicator (`#steps-nav`) sits in `<main>`, above every
// view, and `show()` used to switch only the `.view` elements — the
// indicator was never part of that switch.  So the scheduler page,
// which creates no plan, showed the steps of a plan that was not
// being created.
//
// The component stays where it is; what changed is who owns its
// visibility.  `VIEW_STEPS_VISIBLE` is that ownership, declared: a
// view key says whether the view shows the steps.  `show()` is the
// only switch that reads it, so the indicator follows the view that
// is on screen instead of being set by hand at each call site.
//
// A key that is not in the table shows no steps.  That is the safe
// default: an unknown view is not known to be a creation-phase view,
// so it does not claim the steps.
const VIEW_STEPS_VISIBLE = {
    interview: true,
    prd: true,
    prd_review: true,
    tasks: true,
    plans: false,
    scheduler: false,
};

// The DOM id of a view → the key of `VIEW_STEPS_VISIBLE`.  The PRD
// review view is the one the table calls `prd_review`; every other
// view's id is its key with a `-view` suffix.
const VIEW_STEP_KEYS = {
    "interview-view": "interview",
    "prd-view": "prd",
    "review-view": "prd_review",
    "tasks-view": "tasks",
    "plans-view": "plans",
    "scheduler-view": "scheduler",
};

// Does the view `id` show the step indicator?  An id that is in
// neither table is unknown, and an unknown view shows no steps.
function stepsVisibleFor(id) {
    const key = VIEW_STEP_KEYS[id] ?? id;
    return VIEW_STEPS_VISIBLE[key] === true;
}

function show(id) {
    $$(".view").forEach((v) => v.classList.add("hidden"));
    const el = $(`#${id}`);
    if (el) el.classList.remove("hidden");

    // The step indicator follows the view that is on screen.  This is
    // the only place that sets it: a caller that shows a view does
    // not also have to decide whether the steps belong on the page.
    const nav = $("#steps-nav");
    if (nav) {
        if (stepsVisibleFor(id)) nav.classList.remove("hidden");
        else nav.classList.add("hidden");
    }
    updatePlanActionBar(id);
    schedulerSyncUrl(id);
}

/** The plan's own action bar.

    It carries the commands that are about **the plan** and not about
    the view, so every plan view shares one bar — and the bar is on
    screen exactly while the page is about one plan.  The plan list and
    the scheduler page are about no plan in particular, so it goes away
    there.

    ``show()`` is the only place that decides, the same way the step
    indicator is decided: the bar follows the view that is on screen,
    and a caller that shows a view does not also have to decide whether
    the bar belongs on the page.

    The bar carries the plan's own id, so that the operator can see
    which plan the button is about. */
function updatePlanActionBar(viewId) {
    const bar = $("#plan-action-bar");
    if (!bar) return;

    const onAPlan =
        Boolean(currentPlanId) &&
        viewId !== "plans-view" &&
        viewId !== "scheduler-view";

    if (onAPlan) {
        bar.classList.remove("hidden");
        const label = $("#plan-action-bar-id");
        if (label) label.textContent = currentPlanId;
    } else {
        bar.classList.add("hidden");
    }

    refreshPlanArchiveButton();
}

/** The archive button's own state.

    A plan that is **done** may not be archived at all: ``completed``
    says the work really finished, and archiving it would erase the
    very fact the phase carries — the server refuses the write for the
    same reason, and a button that always fails is worse than a button
    that says it is not available.

    A plan that is **still working** is a different case: the button is
    there — the operator has to be able to ask — and pressing it says
    why nothing happened.

    The state is refreshed whenever the plan's own state is read, so a
    phase that changes under the open plan is answered by the button
    and not by the phase the button was drawn with. */
function refreshPlanArchiveButton() {
    const button = $("#btn-archive-plan");
    if (!button) return;

    const phase =
        currentPlanState && currentPlanState.current_phase
            ? String(currentPlanState.current_phase)
            : "";
    const refused = PLAN_ARCHIVE_DISABLED_PHASES.includes(phase);
    button.disabled = refused;
    button.title = refused
        ? "这个计划已经做完了，不能归档。"
        : "归档这个计划：把它收起来，不再出现在侧栏";
}

/** The scheduler view's own address.

    The panel is the one view an operator can come back to by URL:
    every other view needs a plan id, and a view that needs one
    cannot be addressed by an address that does not carry it.

    The hash is written with **replaceState**, never pushState: the
    browser's back button must keep meaning "leave the page" and not
    "walk through the panel's own history".  And replaceState fires
    neither hashchange nor popstate, so writing the address from the
    view cannot start a loop between the two. */
const SCHEDULER_HASH = "#/scheduler";

/** Put the address in step with the view on screen.

    The scheduler view has an address of its own; every other view is
    the plain page again, because a view that needs a plan id cannot
    be addressed by an address that does not carry one.

    An address the browser refuses to change is not a reason to leave
    the panel unpainted: the panel is what the operator is looking at,
    and the address is only how they come back to it.
 */
function schedulerSyncUrl(viewId) {
    if (!window.history || typeof window.history.replaceState !== "function") return;
    const target = viewId === "scheduler-view"
        ? SCHEDULER_HASH
        : window.location.pathname;
    const current = window.location.hash
        ? window.location.pathname + window.location.hash
        : window.location.pathname;
    if (current === target) return;
    try {
        window.history.replaceState(null, "", target);
    } catch (err) {
        console.warn("the address could not be updated:", err);
    }
}

function safeBind(id, event, handler) {
    const el = $(id);
    if (el) el.addEventListener(event, handler);
    else console.warn(`Element ${id} not found — event not bound.`);
}

function showLoading(text = "处理中...") {
    $("#loading-text").textContent = text;
    $("#loading").classList.remove("hidden");
}

function hideLoading() {
    $("#loading").classList.add("hidden");
}

// --- Dynamic Steps ---

function renderSteps(archEnabled = false, testEnabled = false) {
    const nav = $("#steps-nav");
    const steps = [
        { key: "interview", label: "需求收集" },
        { key: "prd", label: "PRD" },
        { key: "review", label: "PRD审阅" },
    ];
    if (archEnabled) {
        steps.push({ key: "arch-review", label: "架构审阅" });
    }
    if (testEnabled) {
        steps.push({ key: "test-review", label: "测试审阅" });
    }
    steps.push({ key: "tasks", label: "任务" });

    let html = "";
    steps.forEach((step, i) => {
        html += `<div class="step" data-step="${escapeHtml(step.key)}"><span class="step-num">${escapeHtml(i + 1)}</span><span class="step-label">${escapeHtml(step.label)}</span></div>`;
        if (i < steps.length - 1) {
            html += `<div class="step-line"></div>`;
        }
    });
    nav.innerHTML = html;

    // Re-bind step clicks
    $$(".step").forEach((s) => {
        s.addEventListener("click", () => {
            if (!currentPlanId) return;
            handleStepClick(s.dataset.step);
        });
    });
}

function setStep(stepKey) {
    $$(".step").forEach((s) => s.classList.remove("active", "done"));
    const steps = Array.from($$(".step")).map((s) => s.dataset.step);
    const idx = steps.indexOf(stepKey);
    $$(".step").forEach((s, i) => {
        if (i < idx) s.classList.add("done");
        else if (i === idx) s.classList.add("active");
    });
}

async function handleStepClick(step) {
    if (!currentPlanId) return;
    if (step === "interview") {
        try {
            const interview = await api(`/interview/${currentPlanId}`);
            showInterview(currentPlanId, interview);
        } catch {
            showInterview(currentPlanId);
        }
    } else if (step === "prd") {
        showLoading("加载 PRD...");
        try {
            await api(`/prd/${currentPlanId}`);
            showPrdView(currentPlanId);
        } catch {
            hideLoading();
        }
    } else if (step === "review") {
        showReviewView(currentPlanId);
    } else if (step === "arch-review") {
        showArchReviewView(currentPlanId);
    } else if (step === "test-review") {
        showTestReviewView(currentPlanId);
    } else if (step === "tasks") {
        showLoading("加载任务...");
        api(`/tasks/${currentPlanId}`)
            .then(() => showTasksView(currentPlanId))
            .catch(() => hideLoading());
    }
}

// --- Plan State ---

async function loadPlanState(planId) {
    try {
        const state = await api(`/plan/${planId}/state`);
        currentPlanState = state;
        renderSteps(state.flags.arch_enabled, state.flags.test_enabled);
        // The phase the commands of the open plan are judged by is the
        // phase the state just read, so the button that carries them
        // answers the phase that is actually in force.
        refreshPlanArchiveButton();
        return state;
    } catch {
        currentPlanState = null;
        renderSteps(false, false);
        refreshPlanArchiveButton();
        return null;
    }
}

async function checkAllReviewsComplete() {
    const state = currentPlanState || await loadPlanState(currentPlanId);
    const problems = [];

    try {
        const d = await api(`/review/${currentPlanId}/items`);
        if (d.items.some((i) => i.status === "pending")) problems.push("PRD 审阅");
    } catch { /* not yet generated — skip */ }

    if (state && state.flags.arch_enabled) {
        try {
            const d = await api(`/arch/${currentPlanId}/review/items`);
            if (d.items.some((i) => i.status === "pending")) problems.push("架构审阅");
        } catch { /* not yet generated — skip */ }
    }

    if (state && state.flags.test_enabled) {
        try {
            const d = await api(`/test/${currentPlanId}/review/items`);
            if (d.items.some((i) => i.status === "pending")) problems.push("测试设计审阅");
        } catch { /* not yet generated — skip */ }
    }

    return problems;
}

function pollPlanState(planId, checkFn, onComplete, interval = 2000, maxAttempts = 30) {
    let attempts = 0;
    const timer = setInterval(async () => {
        attempts++;
        try {
            const state = await api(`/plan/${planId}/state`);
            currentPlanState = state;
            if (checkFn(state)) {
                clearInterval(timer);
                onComplete(state);
            }
        } catch {
            // ignore polling errors
        }
        if (attempts >= maxAttempts) {
            clearInterval(timer);
            onComplete(null);
        }
    }, interval);
    return timer;
}

// --- Review Controller ---

class ReviewController {
    constructor(planId, phase, apiPrefix, containerId, progressId, onAllAccepted) {
        this.planId = planId;
        this.phase = phase;
        this.apiPrefix = apiPrefix;
        this.containerId = containerId;
        this.progressId = progressId;
        this.onAllAccepted = onAllAccepted;
    }

    async loadItems() {
        showLoading("加载审阅项...");
        try {
            const data = await api(`${this.apiPrefix}/${this.planId}/review/items`);
            this.renderItems(data);
        } finally {
            hideLoading();
        }
    }

    renderItems(data) {
        const container = $(this.containerId);
        const total = data.total;
        const reviewed = data.items.filter((i) => i.status !== "pending").length;

        const progressHtml = `
            <span>${reviewed}/${total} 已审阅</span>
            <div class="progress-bar">
                <div class="progress-fill" style="width: ${total ? (reviewed / total) * 100 : 0}%"></div>
            </div>
        `;
        $(this.progressId).innerHTML = progressHtml;

        container.innerHTML =
            data.items
                .map(
                    (item) => `
            <div class="review-item ${item.status}" data-index="${item.index}">
                <div class="review-item-header">
                    <span class="review-item-title">决策点 ${item.index + 1}: ${item.title}</span>
                    ${item.status !== "pending"
                        ? `<span class="review-item-badge" style="background:${
                            item.status === "accepted" ? "var(--success)" : "var(--text-dim)"
                          };color:${item.status === "skipped" ? "var(--text)" : "#fff"}">${
                            { accepted: "已接受", skipped: "已跳过" }[item.status] || item.status
                          }</span>`
                        : ""}
                </div>
                <div class="review-item-content">${esc(item.content)}</div>
                ${item.status === "pending"
                    ? `
                    <div class="review-actions">
                        <button class="btn btn-success btn-accept" data-index="${item.index}">接受</button>
                        <button class="btn btn-revise" data-index="${item.index}" style="background:var(--info);border-color:var(--info);color:#fff">修订</button>
                        <button class="btn btn-skip" data-index="${item.index}">跳过</button>
                    </div>
                    <input class="review-revise-input" data-index="${item.index}" placeholder="输入修订意见，按 Enter 提交..." />
                `
                    : `
                    <div class="review-actions">
                        <button class="btn btn-reset" data-index="${item.index}">撤销</button>
                    </div>
                `}
            </div>`
                )
                .join("") +
            this._renderAddFooter();

        this.bindEvents(container);
    }

    _renderAddFooter() {
        return `
            <div class="review-add-footer">
                <div class="review-add-title">+ 追加新的决策点</div>
                <div class="review-add-hint">
                    描述你发现的缺口（例如「缺少监控告警策略」），LLM 会结合已有决策点
                    生成 CPEA 补齐。如果其实已被覆盖，会返回 NO_GAP 不写盘。
                </div>
                <textarea class="review-add-input" rows="2"
                    placeholder="输入缺口描述..."></textarea>
                <div class="review-add-actions">
                    <button class="btn btn-primary review-add-submit">追加</button>
                    <span class="review-add-feedback"></span>
                </div>
            </div>
        `;
    }

    bindEvents(container) {
        container.querySelectorAll(".btn-accept").forEach((btn) => {
            btn.addEventListener("click", () => this.submitAction(btn.dataset.index, "accept"));
        });
        container.querySelectorAll(".btn-revise").forEach((btn) => {
            btn.addEventListener("click", () => {
                const input = container.querySelector(`.review-revise-input[data-index="${btn.dataset.index}"]`);
                input.classList.toggle("show");
                if (input.classList.contains("show")) input.focus();
            });
        });
        container.querySelectorAll(".review-revise-input").forEach((input) => {
            input.addEventListener("keydown", async (e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    const q = input.value.trim();
                    if (q) {
                        input.value = "";
                        await this.submitAction(input.dataset.index, "revise", "", q);
                    }
                }
            });
        });
        container.querySelectorAll(".btn-skip").forEach((btn) => {
            btn.addEventListener("click", () => this.submitAction(btn.dataset.index, "skip"));
        });
        container.querySelectorAll(".btn-reset").forEach((btn) => {
            btn.addEventListener("click", () => this.submitAction(btn.dataset.index, "reset"));
        });
        const addBtn = container.querySelector(".review-add-submit");
        const addInput = container.querySelector(".review-add-input");
        if (addBtn && addInput) {
            addBtn.addEventListener("click", () => this.submitAdd(addInput));
            addInput.addEventListener("keydown", (e) => {
                if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
                    e.preventDefault();
                    this.submitAdd(addInput);
                }
            });
        }
    }

    async submitAdd(inputEl) {
        const requirement = (inputEl.value || "").trim();
        if (!requirement) {
            this._showAddFeedback("请先描述缺口", "warn");
            return;
        }
        this._showAddFeedback("提交中…", "info");
        inputEl.disabled = true;
        try {
            const resp = await api(
                `${this.apiPrefix}/${this.planId}/decision_point/add`,
                {
                    method: "POST",
                    body: JSON.stringify({ requirement, count: 1 }),
                }
            );
            inputEl.value = "";
            if (resp.no_gap_reason) {
                this._showAddFeedback(`未追加：${resp.no_gap_reason}`, "warn");
            } else if ((resp.added || []).length > 0) {
                const titles = resp.added.map((dp) => dp.title).join("、");
                this._showAddFeedback(`已追加：${titles}`, "success");
                // Reload the list so the new pending card shows up with
                // its accept/revise/skip buttons.
                await this.loadItems();
                await this.checkComplete();
                return;
            } else {
                this._showAddFeedback("LLM 未返回内容，请重试", "warn");
            }
        } catch (err) {
            this._showAddFeedback(`追加失败：${err.message || err}`, "error");
        } finally {
            inputEl.disabled = false;
        }
    }

    _showAddFeedback(msg, level) {
        const el = document.querySelector(`#${this.containerId} .review-add-feedback`);
        if (!el) return;
        const colors = {
            info: "var(--text-dim)",
            success: "var(--success)",
            warn: "var(--warn, #d97706)",
            error: "var(--error, #dc2626)",
        };
        el.textContent = msg;
        el.style.color = colors[level] || colors.info;
    }

    async submitAction(index, action, note = "", question = "") {
        showLoading("提交审阅...");
        try {
            await api(`${this.apiPrefix}/${this.planId}/review/item/${index}`, {
                method: "POST",
                body: JSON.stringify({ action, note, question }),
            });
            await this.loadItems();
            await this.checkComplete();
        } finally {
            hideLoading();
        }
    }

    async checkComplete() {
        try {
            const data = await api(`${this.apiPrefix}/${this.planId}/review/items`);
            const allReviewed = data.items.every((i) => i.status !== "pending");

            if (allReviewed && data.items.length > 0) {
                if (this.onAllAccepted) this.onAllAccepted();
            }
        } catch {
            // ignore
        }
    }

    async acceptAll() {
        showLoading("正在接受全部...");
        try {
            const data = await api(`${this.apiPrefix}/${this.planId}/review/items`);
            const pending = data.items.filter((i) => i.status === "pending");
            if (pending.length === 0) return;
            for (const item of pending) {
                await api(`${this.apiPrefix}/${this.planId}/review/item/${item.index}`, {
                    method: "POST",
                    body: JSON.stringify({ action: "accept", note: "", question: "" }),
                });
            }
            await this.loadItems();
            await this.checkComplete();
        } finally {
            hideLoading();
        }
    }
}

// --- Plans View ---

async function loadPlans() {
    const container = $("#plans-list");
    let data;
    try {
        data = await api("/plans");
    } catch (err) {
        renderPlansError(err);
        return null;
    }
    const plans = Array.isArray(data) ? data : (data.plans || []);

    if (!plans.length) {
        container.innerHTML = `
            <div class="empty-state">
                <p>暂无计划</p>
                <p>点击「新建计划」开始</p>
            </div>`;
        return;
    }

    container.innerHTML = plans
        .map((p) => {
            // The card's status class is the listing's own bucket; the
            // text beside it is the phase and the label the server
            // sent, put together by the one function that does that.
            const phaseText = formatPhase({ phase: p.phase, label: p.label });
            return `
        <div class="plan-card" data-plan="${escapeHtml(p.id)}">
            <div class="plan-card-header">
                <span class="plan-id">${escapeHtml(p.id)}</span>
                <span class="plan-status ${escapeHtml(p.status)}">${escapeHtml(phaseText)}</span>
            </div>
            <div class="plan-requirement">${escapeHtml(p.requirement || "无需求描述")}</div>
            <div class="plan-steps">
                <span class="plan-step-dot ${escapeHtml(p.steps.interview ? "done" : "")}" title="需求收集"></span>
                <span class="plan-step-dot ${escapeHtml(p.steps.prd ? "done" : "")}" title="PRD"></span>
                <span class="plan-step-dot ${escapeHtml(p.steps.review ? "done" : "")}" title="审阅"></span>
                <span class="plan-step-dot ${escapeHtml(p.steps.arch ? "done" : "")}" title="架构"></span>
                <span class="plan-step-dot ${escapeHtml(p.steps.test ? "done" : "")}" title="测试"></span>
                <span class="plan-step-dot ${escapeHtml(p.steps.tasks ? "done" : "")}" title="任务"></span>
            </div>
        </div>`;
        })
        .join("");

    container.querySelectorAll(".plan-card").forEach((card) => {
        card.addEventListener("click", () => {
            const planId = card.dataset.plan;
            resumePlan(planId);
        });
    });
}

/** The plans listing could not be read.  Show it where the plans would
    have been.

    ``GET /api/plans`` answers 503 when the instance's data plane does
    not describe the plans tree it serves
    (``state_db_does_not_describe_plans_dir``).  That refusal is by
    design — an empty answer built from somebody else's database looks
    exactly like "this instance has no plans" — so the frontend has to
    show it.  Painting 「暂无计划」 over it would dress a broken data
    plane up as an ordinary empty list, and the operator would never
    learn that the backend refused to answer.

    The reason is the message the request wrapper threw, and it reaches
    the DOM through ``escapeHtml()`` like every other piece of
    server-supplied text. */
function renderPlansError(err) {
    const container = $("#plans-list");
    if (!container) return;
    const reason = err && err.message ? String(err.message) : String(err || "");
    container.innerHTML = `
        <div class="empty-state">
            <p>计划列表加载失败</p>
            <p>${escapeHtml(reason)}</p>
        </div>`;
}

async function resumePlan(planId) {
    currentPlanId = planId;
    interviewStarted = true;
    updateSidebarActiveItem(planId);

    const state = await loadPlanState(planId);
    const phase = state ? state.current_phase : "interview";

    // Route to correct view based on phase
    if (phase.startsWith("interview")) {
        try {
            const interview = await api(`/interview/${planId}`);
            showInterview(planId, interview);
        } catch {
            showInterview(planId);
        }
    } else if (phase === "prd_generation") {
        showPrdView(planId);
    } else if (phase === "prd_review" || phase === "prd_refining") {
        if (phase === "prd_refining") {
            show("prd-refine-view");
            pollForRefinement(planId, "prd");
        } else {
            showReviewView(planId);
        }
    } else if (phase === "prd_approved") {
        showArchOptionView(planId);
    } else if (phase === "arch_generation") {
        showArchView(planId);
    } else if (phase === "arch_review" || phase === "arch_refining") {
        if (phase === "arch_refining") {
            show("arch-refine-view");
            pollForRefinement(planId, "arch");
        } else {
            showArchReviewView(planId);
        }
    } else if (phase === "arch_approved") {
        showTestOptionView(planId);
    } else if (phase === "test_generation") {
        showTestView(planId);
    } else if (phase === "test_review" || phase === "test_refining") {
        if (phase === "test_refining") {
            show("test-refine-view");
            pollForRefinement(planId, "test");
        } else {
            showTestReviewView(planId);
        }
    } else if (phase === "test_approved" || phase === "tasks_generation" || phase === "queued" || phase === "ready" || phase === "executing" || phase === "user_stopping" || phase === "failed" || phase === "stopped" || phase.startsWith("verification")) {
        // `failed` and `stopped` are the EXECUTION terminal phases: the
        // plan ran and the run ended.  Where it ended and why is what the
        // operator opened the plan to see — the verification panel carries
        // the stop reason, the round counter, the results and the repair
        // list.  Landing on the interview screen instead asked the operator
        // to re-describe a requirement whose verdict was already written
        // down, and kept the stop reason in the database where nobody sees
        // it.  The interview fallback below is for the plans that really
        // have no later stage to look at.
        //
        // `user_stopping` belongs here too: a plan that is being stopped
        // has not gone back to the beginning.  The operator who opens it
        // during the stopping window is watching a stop, not restarting
        // an interview — and the execution panel is where the stop is
        // shown.
        showTasksView(planId);
    } else {
        showInterview(planId);
    }
}

function pollForRefinement(planId, type) {
    const prefix = type === "prd" ? "prd" : type === "arch" ? "arch" : "test";
    const viewMap = { prd: "review-view", arch: "arch-review-view", test: "test-review-view" };
    pollPlanState(
        planId,
        (state) => state.current_phase === `${type}_review`,
        (state) => {
            if (state) {
                show(viewMap[type]);
                if (type === "prd") showReviewView(planId);
                else if (type === "arch") showArchReviewView(planId);
                else showTestReviewView(planId);
            }
        }
    );
}

// --- Interview ---

function addChatMsg(container, role, content) {
    const div = document.createElement("div");
    div.className = `chat-msg ${role}`;
    let html = "";
    if (role === "system") {
        html += `<div class="msg-label">Interviewer</div>`;
    } else {
        html += `<div class="msg-label">You</div>`;
    }
    if (Array.isArray(content)) {
        html += "<ul>" + content.map((q) => `<li>${escapeHtml(q)}</li>`).join("") + "</ul>";
    } else {
        html += `<div>${escapeHtml(content)}</div>`;
    }
    div.innerHTML = html;
    container.appendChild(div);
    container.scrollTop = container.scrollHeight;
}

function showInterview(planId, interviewData) {
    currentPlanId = planId;
    setStep("interview");
    show("interview-view");

    const chat = $("#interview-chat");
    chat.innerHTML = "";

    const isComplete = interviewData && interviewData.status === "complete";
    $("#interview-complete-bar").classList.toggle("hidden", !isComplete);
    $(".input-area").classList.toggle("hidden", isComplete);

    if (interviewData && interviewData.chat_history) {
        for (const msg of interviewData.chat_history) {
            addChatMsg(chat, msg.role === "user" ? "user" : "system", msg.content);
        }
    }

    if (interviewData && interviewData.dimensions) {
        const dims = interviewData.dimensions;
        const summary = [];
        if (dims.background) summary.push(`背景: ${dims.background}`);
        if (dims.goals) summary.push(`目标: ${dims.goals}`);
        if (dims.acceptance) summary.push(`验收: ${dims.acceptance}`);
        if (summary.length) {
            addChatMsg(chat, "system", `已收集信息:\n${summary.join("\n")}`);
        }
    }
}

async function startInterview(requirement) {
    showLoading("开始访谈...");
    try {
        const data = await api("/interview/start", {
            method: "POST",
            body: JSON.stringify({ requirement }),
        });
        currentPlanId = data.plan_id;
        await loadPlanState(currentPlanId);
        await loadSidebar();
        updateSidebarActiveItem(currentPlanId);

        const chat = $("#interview-chat");
        addChatMsg(chat, "user", requirement);

        if (data.questions && data.questions.length) {
            addChatMsg(chat, "system", data.questions);
        }
        if (data.complete) {
            addChatMsg(chat, "system", "需求收集完成！点击下方「生成 PRD」继续。");
            $("#interview-complete-bar").classList.remove("hidden");
            $(".input-area").classList.add("hidden");
        }
    } finally {
        hideLoading();
    }
}

async function continueInterview(reply) {
    showLoading("分析回答中...");
    try {
        const data = await api(`/interview/${currentPlanId}/continue`, {
            method: "POST",
            body: JSON.stringify({ reply }),
        });

        const chat = $("#interview-chat");
        addChatMsg(chat, "user", reply);

        if (data.questions && data.questions.length) {
            addChatMsg(chat, "system", data.questions);
        }
        if (data.complete) {
            addChatMsg(chat, "system", "需求收集完成！点击下方「生成 PRD」继续。");
            $("#interview-complete-bar").classList.remove("hidden");
            $(".input-area").classList.add("hidden");
        }
    } finally {
        hideLoading();
    }
}

// --- PRD View ---

async function showPrdView(planId) {
    currentPlanId = planId;
    setStep("prd");
    show("prd-view");

    showLoading("加载 PRD...");
    try {
        const data = await api(`/prd/${planId}`);
        $("#prd-content").textContent = data.prd;
    } finally {
        hideLoading();
    }
}

async function generatePrd() {
    showLoading("正在生成 PRD（AI 生成，可能需要 30 秒）...");
    try {
        const data = await api(`/prd/${currentPlanId}/generate`, { method: "POST" });
        $("#prd-content").textContent = data.prd;
        setStep("prd");
        show("prd-view");
        loadInBackground(loadSidebar, "sidebar");
    } finally {
        hideLoading();
    }
}

async function regenPrd() {
    if (!confirm("重新生成将覆盖当前 PRD 和审阅记录，确定继续？")) return;
    showLoading("正在重新生成 PRD...");
    try {
        const data = await api(`/prd/${currentPlanId}/regenerate`, { method: "POST" });
        await loadPlanState(currentPlanId);
        $("#prd-content").textContent = data.prd;
        setStep("prd");
        show("prd-view");
        loadInBackground(loadSidebar, "sidebar");
    } finally {
        hideLoading();
    }
}

// --- PRD Review ---

let prdReviewController = null;

async function showReviewView(planId) {
    currentPlanId = planId;
    setStep("review");
    show("review-view");

    prdReviewController = new ReviewController(
        planId,
        "prd",
        "/review",
        "#review-items",
        "#review-progress",
        () => showArchOptionView(planId)
    );
    await prdReviewController.loadItems();
}

async function refinePRD() {
    showLoading("正在修订 PRD...");
    try {
        await api(`/prd/${currentPlanId}/refine`, { method: "POST" });
        await loadPlanState(currentPlanId);
        showReviewView(currentPlanId);
    } finally {
        hideLoading();
    }
}

// --- Architecture Option ---

async function showArchOptionView(planId) {
    currentPlanId = planId;
    setStep("review");
    show("arch-option-view");
}

// --- Architecture View ---

async function showArchView(planId) {
    currentPlanId = planId;
    setStep("arch-review");
    show("arch-view");

    showLoading("加载架构设计...");
    try {
        const data = await api(`/arch/${planId}`);
        $("#arch-content").textContent = data.arch;
    } finally {
        hideLoading();
    }
}

async function generateArch() {
    showLoading("正在生成架构设计（AI 生成，可能需要 30 秒）...");
    try {
        const data = await api(`/arch/${currentPlanId}/generate`, { method: "POST" });
        await loadPlanState(currentPlanId);
        $("#arch-content").textContent = data.arch;
        setStep("arch-review");
        show("arch-view");
    } finally {
        hideLoading();
    }
}

async function regenArch() {
    if (!confirm("重新生成将覆盖当前架构设计和审阅记录，确定继续？")) return;
    showLoading("正在重新生成架构设计...");
    try {
        const data = await api(`/arch/${currentPlanId}/regenerate`, { method: "POST" });
        await loadPlanState(currentPlanId);
        $("#arch-content").textContent = data.arch;
        setStep("arch-review");
        show("arch-view");
        loadInBackground(loadSidebar, "sidebar");
    } finally {
        hideLoading();
    }
}

// --- Architecture Review ---

let archReviewController = null;

async function showArchReviewView(planId) {
    currentPlanId = planId;
    setStep("arch-review");
    show("arch-review-view");

    archReviewController = new ReviewController(
        planId,
        "arch",
        "/arch",
        "#arch-review-items",
        "#arch-review-progress",
        () => showTestOptionView(planId)
    );
    await archReviewController.loadItems();
}

async function refineArch() {
    showLoading("正在修订架构设计...");
    try {
        await api(`/arch/${currentPlanId}/refine`, { method: "POST" });
        await loadPlanState(currentPlanId);
        showArchReviewView(currentPlanId);
    } finally {
        hideLoading();
    }
}

// --- Test Design Option ---

async function showTestOptionView(planId) {
    currentPlanId = planId;
    setStep("arch-review");
    show("test-option-view");
}

// --- Test Design View ---

async function showTestView(planId) {
    currentPlanId = planId;
    setStep("test-review");
    show("test-view");

    showLoading("加载测试设计...");
    try {
        const data = await api(`/test/${planId}`);
        $("#test-content").textContent = data.test_design;
    } finally {
        hideLoading();
    }
}

async function generateTestDesign() {
    showLoading("正在生成测试设计（AI 生成，可能需要 30 秒）...");
    try {
        const data = await api(`/test/${currentPlanId}/generate`, { method: "POST" });
        await loadPlanState(currentPlanId);
        $("#test-content").textContent = data.test_design;
        setStep("test-review");
        show("test-view");
    } finally {
        hideLoading();
    }
}

async function regenTestDesign() {
    if (!confirm("重新生成将覆盖当前测试设计和审阅记录，确定继续？")) return;
    showLoading("正在重新生成测试设计...");
    try {
        const data = await api(`/test/${currentPlanId}/regenerate`, { method: "POST" });
        await loadPlanState(currentPlanId);
        $("#test-content").textContent = data.test_design;
        setStep("test-review");
        show("test-view");
        loadInBackground(loadSidebar, "sidebar");
    } finally {
        hideLoading();
    }
}

// --- Test Design Review ---

let testReviewController = null;

async function showTestReviewView(planId) {
    currentPlanId = planId;
    setStep("test-review");
    show("test-review-view");

    testReviewController = new ReviewController(
        planId,
        "test",
        "/test",
        "#test-review-items",
        "#test-review-progress",
        () => showTasksView(planId)
    );
    await testReviewController.loadItems();
}

async function refineTestDesign() {
    showLoading("正在修订测试设计...");
    try {
        await api(`/test/${currentPlanId}/refine`, { method: "POST" });
        await loadPlanState(currentPlanId);
        showTestReviewView(currentPlanId);
    } finally {
        hideLoading();
    }
}

// --- Execution ---

let _executionPoller = null;

// Is a stop in flight?  The flag is what keeps the badge honest while
// the stop is being carried out: the backend answers `stopping` in
// milliseconds and does the sweep in the background, so the plan is
// still coming down long after the request came back.
//
// It is cleared by `startExecution()` — a new run is a new stop — and
// never by the poller: the poller reads it, it does not own it.
let _executionStopping = false;

function showExecutionPanel() {
    $("#execution-panel").classList.remove("hidden");
    $("#execution-panel").scrollIntoView({ behavior: "smooth", block: "nearest" });
    $("#project-dir-input").focus();
}

function setExecBadge(status) {
    const badge = $("#execution-status-badge");
    // `stopping` is a state of its own, not a synonym for `stopped`:
    // the plan is still coming down when it shows.  Without the entry
    // the badge renders the raw English word, which reads as a bug
    // rather than as a state.
    const labels = { running: "执行中", completed: "已完成", failed: "失败", stopping: "正在停止", stopped: "已停止", paused: "已暂停", not_started: "未开始" };
    badge.textContent = labels[status] || status;
    badge.className = `exec-badge ${status}`;
}

// What the badge should show for one status payload.
//
// `stopping` outranks everything: while the plan is coming down the
// work is still running, so no other word is true yet.  The stop
// writes its checkpoint on the way through, so `paused` is already
// true inside the stopping window — without this rule the badge would
// say 已暂停 while the plan was still being taken down.
//
// `paused` outranks `status` because the two do not agree. A plan that
// was stopped and left alone reports `status: "stopped"` — the same
// value a plan that finished gets — and one that outlived a backend
// restart is not in the execution state at all, so it reports
// `not_started`. Only the checkpoint says whether the work is waiting
// to be continued, so it gets the last word. The poller and
// `resumeExecutionPanel` both go through here; letting them pick their
// own rule is how the badge ends up flickering between 已暂停 and
// 已停止 every two seconds.
function execBadgeState(data) {
    if (data.status === "stopping") return "stopping";
    return data.paused ? "paused" : data.status;
}

function appendExecLogs(lines) {
    const el = $("#execution-logs");
    const wasAtBottom = el.scrollHeight - el.scrollTop <= el.clientHeight + 40;
    el.textContent = lines.join("\n");
    if (wasAtBottom) el.scrollTop = el.scrollHeight;
}

async function startExecution() {
    const projectDir = $("#project-dir-input").value.trim();
    if (!currentPlanId) {
        alert("尚未选择计划");
        return;
    }
    // An empty directory is not an error here. The backend reads
    // `project_dir` off the resume point first and only falls back to
    // this body, so continuing a paused plan must not make the
    // operator retype a path the checkpoint already carries. A start
    // with neither — no box filled in and no resume point — is answered
    // with a 400, which the catch below already puts in an alert.
    showLoading("正在启动执行...");
    try {
        await api(`/execution/${currentPlanId}/start`, {
            method: "POST",
            body: JSON.stringify(projectDir ? { project_dir: projectDir } : {}),
        });
        $("#execution-setup").classList.add("hidden");
        $("#execution-controls").classList.remove("hidden");
        $("#execution-logs").classList.remove("hidden");
        // A new run is a new stop: the previous stop's window is over.
        _executionStopping = false;
        setExecBadge("running");
        startExecutionPolling();
    } catch (err) {
        alert(`启动执行失败：${err.message || "未知错误"}`);
        console.error(err);
    } finally {
        hideLoading();
    }
}

async function stopExecution() {
    try {
        const result = await api(`/execution/${currentPlanId}/stop`, { method: "POST" });
        // The answer says which of the two things happened: the plan is
        // stopping (the sweep is still running), or it is already down.
        // Saying 「已停止」 while the first is true is the lie this
        // replaces — the operator stops looking at a plan that is still
        // spending.
        if (result && result.status === "stopping") {
            _executionStopping = true;
            setExecBadge("stopping");
            // Keep polling: the plan reaches its terminal state only
            // after it has really fallen silent, and only the poll
            // knows when that has happened.
            startExecutionPolling();
            return;
        }
        stopExecutionPolling();
        setExecBadge("stopped");
    } catch (err) {
        // A stop that could not be asked for is not a stopped plan: the
        // badge keeps saying what the server says.
        alert(`停止执行失败：${err.message || "未知错误"}`);
        console.error(err);
    }
}

function startExecutionPolling() {
    stopExecutionPolling();
    _executionPoller = setInterval(async () => {
        try {
            const data = await api(`/execution/${currentPlanId}/status`);
            appendExecLogs(data.logs);
            if (_executionStopping) {
                // A stop is in flight.  `running` here is a poll that
                // was already on its way when the operator clicked the
                // button — it read the world before the stop began, so
                // it does not get to repaint the badge.  Only a status
                // that is neither ends the stop.
                if (data.status === "stopping" || data.status === "running") {
                    setExecBadge("stopping");
                    return;
                }
                // The plan is really down: the badge may say so now.
                setExecBadge("stopped");
                stopExecutionPolling();
                return;
            }
            setExecBadge(execBadgeState(data));
            if (data.paused) {
                // Nothing moves until the operator continues the plan,
                // so polling it only re-reads the same checkpoint. It
                // starts again from startExecution() once the resume
                // succeeds.
                stopExecutionPolling();
                return;
            }
            if (data.status !== "running") {
                stopExecutionPolling();
                if (data.status === "completed") {
                    loadInBackground(loadSidebar, "sidebar");
                }
            }
        } catch { /* ignore */ }
    }, 2000);
}

function stopExecutionPolling() {
    if (_executionPoller) {
        clearInterval(_executionPoller);
        _executionPoller = null;
    }
}

async function resumeExecutionPanel(planId) {
    try {
        const data = await api(`/execution/${planId}/status`);
        // `not_started` is where a paused plan lands once the backend
        // has restarted — the in-memory execution state is gone, the
        // checkpoint is not — so the early return has to let a paused
        // plan through or the pause is invisible until the next start.
        if (data.status === "not_started" && !data.paused) return;
        showExecutionPanel();
        setExecBadge(execBadgeState(data));
        appendExecLogs(data.logs);
        $("#project-dir-input").value = data.project_dir || "";
        // A paused plan keeps the setup row: that row's button is the
        // existing 开始执行, which is the continue affordance — no new
        // control is introduced for pausing.
        $("#execution-setup").classList.toggle("hidden", !data.paused);
        $("#execution-controls").classList.remove("hidden");
        $("#execution-logs").classList.remove("hidden");
        if (data.status === "running") startExecutionPolling();
    } catch { /* ignore */ }
}

// --- Verification ---

let _verificationPoller = null;

function setVerificationBadge(status) {
    const badge = $("#verification-status-badge");
    const labels = {
        pending: "未开始",
        running: "验证中",
        passed: "已通过",
        failed: "验证失败",
        loop_stopped: "循环停止",
        // The verification chain is being stopped: the round is still
        // coming down, so this is not yet 循环停止.  Without the entry
        // the badge renders the raw English word.
        stopping: "正在停止",
        not_started: "未开始",
        verification_failed: "验证失败",
    };
    badge.textContent = labels[status] || status;
    let cssStatus = status.replace(/^verification_/, "");
    if (cssStatus === "not_started") cssStatus = "pending";
    badge.className = `verification-badge ${cssStatus}`;
}

/** The icon a verification point draws.

    The vocabulary is the round's: ``completed``, ``running``,
    ``failed``, ``skipped``, ``pending``.  ``passed`` is the older word
    for the same thing and still draws the tick.  A point the round has
    no word for draws the plain dot — the page does not guess. */
function verificationPointIcon(status) {
    const icons = {
        completed: "✅",
        passed: "✅",
        failed: "❌",
        running: "🔄",
        pending: "⏳",
        skipped: "⏭️",
        partial: "⚠️",
    };
    return icons[status] || "•";
}

/** The plan's verification points, each carrying the round's status.

    The point LIST is the plan's own definition — the ids and the
    titles — and the STATUS of a point belongs to the round that runs
    it.  Neither half carries both: the definition has no status (so
    every point drew the same dot), and the round's progress has the
    status but not the point's own title and method.

    So the two are joined here, by id.  A point the round does not
    know keeps whatever status it came with. */
function verificationPointsWithStatus(points, vps) {
    if (!Array.isArray(points)) return points;
    const statusById = new Map();
    (Array.isArray(vps) ? vps : []).forEach((vp) => {
        if (vp && vp.id) statusById.set(String(vp.id), vp.status || "");
    });
    return points.map((p) => ({
        ...p,
        status: statusById.get(String(p.id)) || p.status,
    }));
}

function renderVerificationPoints(points) {
    const container = $("#verification-points-list");
    if (!points || !points.length) {
        container.innerHTML = '<div style="color:var(--text-dim);font-size:13px;">暂无验证点</div>';
        return;
    }

    container.innerHTML = points
        .map(
            (p) => `
        <div class="verification-point" data-vp-id="${escapeHtml(p.id)}">
            <div class="verification-point-icon">${escapeHtml(verificationPointIcon(p.status))}</div>
            <div class="verification-point-body">
                <div class="verification-point-title">${escapeHtml(p.title || "")}</div>
                <div class="verification-point-id">${escapeHtml(p.id)}</div>
            </div>
            <span class="verification-method-tag">${escapeHtml(p.verification_method || "unknown")}</span>
            <div class="verification-point-progress">
                <div class="verification-point-progress-bar" style="width:${escapeHtml(p.progress || 0)}%"></div>
            </div>
        </div>`
        )
        .join("");
}

function updateVerificationPointsProgress(points) {
    if (!points || !points.length) return;
    points.forEach((p) => {
        const el = $(`.verification-point[data-vp-id="${p.id}"]`);
        if (!el) return;
        const iconEl = el.querySelector(".verification-point-icon");
        const bar = el.querySelector(".verification-point-progress-bar");
        if (iconEl) iconEl.textContent = verificationPointIcon(p.status);
        if (bar) bar.style.width = `${p.progress || 0}%`;
    });
}

function renderVerificationResult(data) {
    const overallEl = $("#verification-overall-result");
    const statsEl = $("#verification-stats");
    const deviationsEl = $("#verification-deviations");

    const status = data.overall_status || data.verification_status || "FAILED";
    const passed = data.passed_count || 0;
    const failed = data.failed_count || 0;
    const skipped = data.skipped_count || 0;

    const statusClass = status.toLowerCase().replace(/^verification_/, "");
    overallEl.className = `verification-overall ${statusClass}`;
    overallEl.textContent =
        status === "PASSED" || status === "passed"
            ? "✅ 验证通过"
            : status === "FAILED" || status === "failed"
              ? "❌ 验证失败"
              : status === "LOOP_STOPPED" || status === "loop_stopped"
                ? "⚠️ 循环停止"
                : `⚠️ ${status}`;

    statsEl.innerHTML = `
        <div class="verification-stat">
            <span>通过:</span>
            <span class="verification-stat-value passed">${escapeHtml(passed)}</span>
        </div>
        <div class="verification-stat">
            <span>失败:</span>
            <span class="verification-stat-value failed">${escapeHtml(failed)}</span>
        </div>
        ${skipped > 0 ? `
        <div class="verification-stat">
            <span>跳过:</span>
            <span class="verification-stat-value">${escapeHtml(skipped)}</span>
        </div>` : ""}
    `;

    const deviations = data.requirement_deviations || [];
    if (deviations.length > 0) {
        deviationsEl.innerHTML = deviations
            .map(
                (d) => `
            <div class="verification-deviation">
                <div class="verification-deviation-title">需求偏离 — ${escapeHtml(d.type || "未知")} (${escapeHtml(d.severity || "medium")})</div>
                <div class="verification-deviation-desc">${escapeHtml(d.description || "")}</div>
            </div>`
            )
            .join("");
    } else {
        deviationsEl.innerHTML = '<div style="color:var(--text-dim);font-size:13px;">无需求偏离记录</div>';
    }
}

function renderRepairTasks(tasks) {
    const container = $("#verification-repair-tasks");
    if (!tasks || !tasks.length) {
        container.innerHTML = '<div style="color:var(--text-dim);font-size:13px;">暂无修复任务</div>';
        return;
    }

    container.innerHTML = tasks
        .map(
            (t) => `
        <div class="verification-repair-task" data-repair-id="${escapeHtml(t.id)}">
            <span class="verification-repair-task-id">${escapeHtml(t.id)}</span>
            <div class="verification-repair-task-body">
                <div class="verification-repair-task-title">${escapeHtml(t.title || "")}</div>
                <div class="verification-repair-task-desc">${escapeHtml(t.deviation_description || t.description || "")}</div>
            </div>
            <button class="btn btn-primary btn-execute-repair" data-repair-id="${escapeHtml(t.id)}" style="padding:6px 14px;font-size:12px;">执行</button>
        </div>`
        )
        .join("");

    container.querySelectorAll(".btn-execute-repair").forEach((btn) => {
        btn.addEventListener("click", () => executeSingleRepair(btn.dataset.repairId));
    });
}

function updateVerificationActions(status) {
    const startBtn = $("#btn-start-verification");
    const stopBtn = $("#btn-stop-verification");

    startBtn.classList.add("hidden");
    stopBtn.classList.add("hidden");

    if (status === "pending" || status === "not_started") {
        startBtn.classList.remove("hidden");
    } else if (status === "running") {
        stopBtn.classList.remove("hidden");
    }
    // No action button for a finished round. There used to be a
    // "确认修复并重新验证" button here, but the auto-loop confirms and
    // chains rounds itself, so it was a no-op that only flipped
    // in-memory flags ("already running" forever after). Recovery from a
    // failed/stopped round is a restart: POST /verification/{id}/reset
    // then /start.
}

function updateVerificationVisibility(status) {
    const progressArea = $("#verification-progress-area");
    const resultArea = $("#verification-result-area");
    const repairArea = $("#verification-repair-area");

    progressArea.classList.add("hidden");
    resultArea.classList.add("hidden");
    repairArea.classList.add("hidden");

    if (status === "running") {
        progressArea.classList.remove("hidden");
    } else if (status === "passed" || status === "failed" || status === "loop_stopped" || status === "verification_failed") {
        resultArea.classList.remove("hidden");
    }

    if (status === "failed" || status === "verification_failed" || status === "loop_stopped") {
        repairArea.classList.remove("hidden");
    }
}

/** One section of the plan's detail document.

    ``GET /api/scheduler/plan/{id}/detail`` answers with the sections a
    panel draws, and each one carries the Feishu card's own wording for
    the facts it shows.  The plan page draws those sections rather than
    writing a wording of its own, so the page and the card cannot drift
    apart.

    A document that cannot be read is not a failure of the page: the
    section is simply absent, and the next tick tries again. */
function planDetailSection(detail, kind) {
    const sections = detail && Array.isArray(detail.sections) ? detail.sections : [];
    const section = sections.find((s) => s && s.kind === kind);
    return section && typeof section === "object" ? section : null;
}

/** The verification section of the plan's detail document.

    The plan's detail document (``GET /api/scheduler/plan/{id}/detail``)
    answers with the sections a panel draws, and its ``verification``
    section is the very block the Feishu card renders under
    「🔍 verification 状态」 — the same builder, the same wording, the
    same counts.

    The plan page draws that block instead of writing a progress bar of
    its own, so the page and the card cannot drift apart: there is one
    wording for "总进度", and it is the card's.

    Returns ``null`` when the document carries no verification section —
    the plan never ran verification, or the document could not be read.
    In that case the page falls back to what it drew before. */
function verificationCardSection(detail) {
    return planDetailSection(detail, "verification");
}

function renderVerificationPanel(data) {
    if (!data) return;

    // The verification progress carries the plan's outstanding human
    // decisions; the plan page shows them as a read-only count.
    if (data.pending_decisions) renderPendingDecisions(data.pending_decisions);

    const status = data.verification_status || data.status || "pending";
    const round = data.current_round ?? data.verification_round ?? 0;
    const maxRounds = data.max_rounds ?? data.verification_max_rounds ?? 4;

    setVerificationBadge(status);
    $("#verification-round").textContent = `Round ${round}/${maxRounds}`;

    updateVerificationVisibility(status);
    updateVerificationActions(status);

    if (status === "running") {
        // 2026-12-22: the card's own verification block is on screen
        // now, and it names the failed VPs — and why they failed — in
        // the card's own words.  While it is there, the page does not
        // draw a second wording for the same VPs.
        const cardSection = verificationCardSection(data.plan_detail);
        const cardDetail = $("#verification-card-detail");
        if (cardDetail) {
            // 2026-12-29: this block is redrawn on every tick, so the
            // folds the operator opened are read before the redraw and
            // written back after it — a fold that closed itself under
            // the operator's hand is a fold nobody opened.
            const folds = schedulerFoldState(cardDetail);
            cardDetail.innerHTML = cardSection ? schedulerSectionHtml(cardSection) : "";
            schedulerRestoreFolds(cardDetail, folds);
        }

        // 2026-08-25: surface failed/skipped VPs as a dedicated
        // detail panel above the points list. The list itself
        // already shows per-VP icons, but the user explicitly
        // wanted a structured view of "exactly which VP failed
        // and what was it" — mirrors the task panel treatment.
        //
        // 2026-12-22: these two panels are what the page draws when
        // the card's block is not available (the detail document could
        // not be read), so a failed read costs the page nothing it
        // used to show.
        const failedVps = (data.vps || []).filter((v) => v.status === "failed");
        const skippedVps = (data.vps || []).filter((v) => v.status === "skipped");
        const vpCountsContainer = $("#verification-counts-detail");
        if (vpCountsContainer) {
            const fallbackPanels = cardSection
                ? ""
                : [
                      renderStatusDetailPanel("failed", "失败的验证点", failedVps),
                      renderStatusDetailPanel("skipped", "跳过的验证点", skippedVps),
                  ].join("");
            vpCountsContainer.innerHTML = [
                renderProgressView(data.progress_view),
                fallbackPanels,
            ].join("");
        }

        // The points are the plan's own definition; their status is the
        // round's.  Joined by id, so a point draws the tick its round
        // gave it instead of the same dot as every other point.
        if (data.verification_points) {
            const container = $("#verification-points-list");
            const existingIds = new Set(
                Array.from(container.querySelectorAll(".verification-point")).map((el) => el.dataset.vpId)
            );
            const newIds = new Set(data.verification_points.map((p) => p.id));
            const idsChanged =
                existingIds.size !== newIds.size ||
                !Array.from(newIds).every((id) => existingIds.has(id));

            const points = verificationPointsWithStatus(
                data.verification_points,
                data.vps,
            );
            if (container.children.length === 0 || !window.verificationState || idsChanged) {
                renderVerificationPoints(points);
            } else {
                updateVerificationPointsProgress(points);
            }
        }
    }

    if (status === "passed" || status === "failed" || status === "loop_stopped" || status === "verification_failed") {
        renderVerificationResult(data);
    }

    if (
        (status === "failed" || status === "verification_failed" || status === "loop_stopped") &&
        data.repair_tasks
    ) {
        const container = $("#verification-repair-tasks");
        const existingIds = new Set(
            Array.from(container.querySelectorAll(".verification-repair-task")).map((el) => el.dataset.repairId)
        );
        const newIds = new Set(data.repair_tasks.map((t) => t.id));
        const idsChanged =
            existingIds.size !== newIds.size ||
            !Array.from(newIds).every((id) => existingIds.has(id));
        if (container.children.length === 0 || !window.verificationState || idsChanged) {
            renderRepairTasks(data.repair_tasks);
        }
    }
}

/** The plan's detail document — the card's own sections for this plan.

    ``GET /api/scheduler/plan/{id}/detail`` answers with the sections a
    panel draws, and the ``verification`` section among them is the very
    block the Feishu card renders.  The plan page draws that block
    rather than writing a progress bar of its own, so the page and the
    card cannot drift apart.

    A document that cannot be read is not a failure of the page: the
    verification area falls back to what it drew before, and the next
    tick tries again. */
async function fetchPlanDetail(planId) {
    if (!planId) return null;
    try {
        return await api(`/scheduler/plan/${encodeURIComponent(planId)}/detail`);
    } catch {
        return null;
    }
}

async function fetchVerificationStatus() {
    if (!currentPlanId) return;
    try {
        // 2026-08-25: merge /status (plan + summary) with /progress
        // (runtime per-VP status). /status alone returns
        // the static plan definition with no per-VP status, so
        // the failed/skipped detail panel would always be empty.
        //
        // The plan's own progress is not read from either of them: it
        // comes from the plan status snapshot, already formatted.
        //
        // 2026-12-22: the plan's detail document comes along too.  It
        // carries the card's own verification section, and that section
        // is what the page draws for the round's progress — the page
        // writes no second "总进度" of its own.
        const [statusResp, progressResp, progressView, planDetail] = await Promise.all([
            api(`/verification/${currentPlanId}/status`),
            api(`/verification/${currentPlanId}/progress`).catch(() => null),
            fetchProgressView(currentPlanId),
            fetchPlanDetail(currentPlanId),
        ]);
        // Runtime overlays (preferred over /status's static fields):
        const data = Object.assign({}, statusResp);
        if (progressResp) {
            data.vps = progressResp.vps || [];
            data.completed_vps = progressResp.completed_vps || [];
            data.failed_vps = progressResp.failed_vps || [];
            data.skipped_vps = progressResp.skipped_vps || [];
            data.current_vp = progressResp.current_vp;
            // The progress projection carries the plan's outstanding
            // human decisions. Carried over here so the panel that
            // renders this payload can show them.
            data.pending_decisions = progressResp.pending_decisions;
        }
        // The progress view — the server's formatted progress. The
        // panel renders it; it does not count the points again.
        data.progress_view = progressView;
        // The plan's detail document — the card's own sections.
        data.plan_detail = planDetail;
        window.verificationState = data;
        renderVerificationPanel(data);
    } catch (e) {
        console.warn("Verification status fetch failed:", e);
    }
}

function startVerificationPolling() {
    stopVerificationPolling();
    fetchVerificationStatus();
    _verificationPoller = setInterval(fetchVerificationStatus, 5000);
}

function stopVerificationPolling() {
    if (_verificationPoller) {
        clearInterval(_verificationPoller);
        _verificationPoller = null;
    }
}

async function startVerification() {
    if (!currentPlanId) return;
    showLoading("正在启动验证...");
    try {
        await api(`/verification/${currentPlanId}/start`, { method: "POST" });
        $("#verification-panel").classList.remove("hidden");
        startVerificationPolling();
    } catch (err) {
        alert(`启动验证失败：${err.message || "未知错误"}`);
    } finally {
        hideLoading();
    }
}

async function stopVerification() {
    if (!currentPlanId) return;
    showLoading("正在停止验证...");
    try {
        await api(`/verification/${currentPlanId}/stop`, { method: "POST" });
        stopVerificationPolling();
        await fetchVerificationStatus();
    } catch (err) {
        alert(`停止验证失败：${err.message || "未知错误"}`);
    } finally {
        hideLoading();
    }
}

async function executeAllRepairs() {
    if (!currentPlanId) return;
    showLoading("正在执行所有修复任务...");
    try {
        await api(`/verification/${currentPlanId}/execute-repairs`, {
            method: "POST",
            body: JSON.stringify({ mode: "all" }),
        });
        await fetchVerificationStatus();
    } catch (err) {
        alert(`执行修复任务失败：${err.message || "未知错误"}`);
    } finally {
        hideLoading();
    }
}

async function executeSingleRepair(repairId) {
    if (!currentPlanId || !repairId) return;
    showLoading("正在执行修复任务...");
    try {
        await api(`/verification/${currentPlanId}/execute-repairs`, {
            method: "POST",
            body: JSON.stringify({ mode: "single", repair_id: repairId }),
        });
        await fetchVerificationStatus();
    } catch (err) {
        alert(`执行修复任务失败：${err.message || "未知错误"}`);
    } finally {
        hideLoading();
    }
}

async function customExecuteRepairs() {
    const repairTasks = window.verificationState?.repair_tasks || [];
    if (!repairTasks.length) {
        alert("暂无修复任务");
        return;
    }
    const selected = prompt(
        `输入要执行的修复任务ID，用逗号分隔：\n可用任务: ${repairTasks.map((t) => t.id).join(", ")}`
    );
    if (!selected) return;
    const ids = selected
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
    if (!ids.length) return;

    showLoading("正在执行选定修复任务...");
    try {
        await api(`/verification/${currentPlanId}/execute-repairs`, {
            method: "POST",
            body: JSON.stringify({ mode: "custom", repair_ids: ids }),
        });
        await fetchVerificationStatus();
    } catch (err) {
        alert(`执行修复任务失败：${err.message || "未知错误"}`);
    } finally {
        hideLoading();
    }
}

async function resumeVerificationPanel(planId, progressView = null) {
    const planPhase = currentPlanState?.current_phase || "";
    const isVerificationPhase = planPhase.startsWith("verification");
    const canStartVerification = ["queued", "executing"].includes(planPhase);
    const shouldShowPanel = isVerificationPhase || canStartVerification;

    try {
        // The plan's detail document comes along: it carries the card's
        // own verification section, so the first paint of the panel is
        // already the card's wording and not the fallback.
        const [data, planDetail] = await Promise.all([
            api(`/verification/${planId}/status`),
            fetchPlanDetail(planId),
        ]);
        const status = data.verification_status || data.status || "not_started";

        // KEY FIX: Don't hide panel when canStartVerification is true
        // Panel should be visible in ready/executing phases to allow starting verification
        if (!canStartVerification && !isVerificationPhase && status === "not_started" && !data.verification_points) {
            $("#verification-panel").classList.add("hidden");
            return;
        }

        $("#verification-panel").classList.remove("hidden");
        // The plan's progress is the server's formatted view — carried
        // in, never counted here.
        data.progress_view = progressView;
        // The card's own sections for this plan.
        data.plan_detail = planDetail;
        window.verificationState = data;
        renderVerificationPanel(data);
        if (status === "running") {
            startVerificationPolling();
        }
    } catch (e) {
        if (shouldShowPanel) {
            $("#verification-panel").classList.remove("hidden");
            renderVerificationPanel({ verification_status: "pending", current_round: 0, max_rounds: 4 });
        } else {
            $("#verification-panel").classList.add("hidden");
        }
    }
}

// --- Tasks View ---

// --- Pending decisions (read-only) ---
//
// The plan's outstanding human decisions.
//
// The backend answers "how is this plan doing" with three
// projections — the plan summary, the execution progress and the
// verification progress — and all three carry the same
// `pending_decisions` block: a count plus the items. This page reads
// that block and shows it, because a plan that waits for a person
// looks exactly like a plan that is simply not moving.
//
// Read-only on purpose. Answering a decision is an HTTP exchange the
// operator performs outside this page — the PRD keeps the interactive
// card and the buttons out of it — so there is no button here and this
// file never asks the decision service for anything.
//
// Every string reaches the DOM through `textContent`. `question` and
// `decision_id` are free text written by whoever raised the decision:
// a decision that says `<img src=x onerror=...>` has to render as
// those characters, not as markup.

//: What the block reads when nothing has told it otherwise. The
//: projection degrades to an empty block every time the decision table
//: cannot be read, so "0 条" is the honest answer for a plan whose
//: decisions nobody could read.
const PENDING_DECISIONS_EMPTY = "待决策 0 条";

// The block's host on the plan page. Created on demand so the page
// carries no empty placeholder for it, and placed under the plan
// page's heading — the count of the decisions that are waiting is the
// first thing the page has to say.
function pendingDecisionsHost() {
    const view = $("#tasks-view");
    if (!view) return null;
    let host = view.querySelector(".pending-decisions");
    if (!host) {
        host = document.createElement("div");
        host.className = "pending-decisions";
        host.textContent = PENDING_DECISIONS_EMPTY;
        const heading = view.querySelector("h2");
        view.insertBefore(host, heading ? heading.nextSibling : view.firstChild);
    }
    return host;
}

// Render one `pending_decisions` block.
//
// `block` is the projection's own shape — `{count, items}` — and it
// may be missing entirely: a plan page that throws on a missing block
// is a plan page that cannot be opened. A missing block and an empty
// item list both render "待决策 0 条".
function renderPendingDecisions(block) {
    const host = pendingDecisionsHost();
    if (!host) return;
    const items = block && Array.isArray(block.items) ? block.items : [];
    const declared = block && Number.isFinite(block.count) ? block.count : 0;
    const count = items.length || declared;
    const detail = items
        .map((item) => {
            const fields = item || {};
            return [fields.decision_id, fields.question].filter(Boolean).join(" ");
        })
        .filter(Boolean)
        .join("；");
    host.textContent = detail ? `待决策 ${count} 条：${detail}` : `待决策 ${count} 条`;
}

// --- Usage panel (per-plan LLM accounting, 2026-09-21) ---
//
// Numbers come from GET /api/plan/{id}/usage, which aggregates CC
// Switch's own ledger for the sessions this plan used (proxy-observed
// calls + direct calls CC Switch learned from the session JSONL scan).

const USAGE_CROSS_CHECK = {
    consistent: ["已对账", "usage-badge passed"],
    partial: ["部分未对账", "usage-badge partial"],
    mismatch: ["对账异常", "usage-badge failed"],
    ledger_unavailable: ["账本不可用", "usage-badge unknown"],
    no_data: ["暂无数据", "usage-badge pending"],
};

function formatTokens(value) {
    const n = Number(value) || 0;
    return n.toLocaleString("en-US");
}

function formatUsd(value) {
    return `$${(Number(value) || 0).toFixed(4)}`;
}

async function loadUsagePanel(planId, { refresh = false } = {}) {
    const panel = $("#usage-panel");
    if (!panel) return;
    panel.classList.remove("hidden");
    const btn = $("#btn-refresh-usage");
    if (btn && !btn.dataset.bound) {
        btn.dataset.bound = "1";
        btn.addEventListener("click", () => loadUsagePanel(currentPlanId, { refresh: true }));
    }
    try {
        const report = await api(`/plan/${planId}/usage${refresh ? "?refresh=true" : ""}`);
        renderUsagePanel(report);
    } catch {
        $("#usage-body").classList.add("hidden");
        $("#usage-empty").classList.remove("hidden");
    }
}

function usageBreakdownTable(title, rows) {
    if (!rows || rows.length === 0) return "";
    const top = rows.slice(0, 6);
    const body = top
        .map(
            (r) => `<tr>
                <td>${r.key}</td>
                <td class="num">${formatTokens(r.requests)}</td>
                <td class="num">${formatTokens(r.new_input_tokens)}</td>
                <td class="num">${formatTokens(r.output_tokens)}</td>
                <td class="num">${formatTokens(r.cache_read_tokens)}</td>
                <td class="num">${formatUsd(r.cost_usd)}</td>
            </tr>`
        )
        .join("");
    return `<div class="usage-breakdown">
        <div class="usage-breakdown-title">${title}</div>
        <table class="usage-table">
            <thead><tr>
                <th></th><th class="num">请求</th><th class="num">新增输入</th>
                <th class="num">输出</th><th class="num">缓存命中</th><th class="num">成本</th>
            </tr></thead>
            <tbody>${body}</tbody>
        </table>
    </div>`;
}

function renderUsagePanel(report) {
    if (!report) return;
    $("#usage-empty").classList.add("hidden");
    $("#usage-body").classList.remove("hidden");

    const totals = report.totals || {};
    const sessions = report.sessions || {};
    const crossCheck = report.cross_check || {};
    const [label, cls] = USAGE_CROSS_CHECK[crossCheck.verdict] || ["未知", "usage-badge unknown"];
    const badge = $("#usage-cross-check-badge");
    badge.textContent = label;
    badge.className = cls;

    const untracked = sessions.untracked || 0;
    $("#usage-meta").innerHTML = `
        <span>会话 ${escapeHtml(formatTokens(sessions.distinct_sessions))}</span>
        <span>已记账 ${escapeHtml(formatTokens(sessions.tracked))}</span>
        <span class="${escapeHtml(untracked ? "usage-warn" : "")}">未记账 ${escapeHtml(formatTokens(untracked))}</span>
        <span>请求 ${escapeHtml(formatTokens(totals.requests))}</span>`;

    const hitRate = Math.round((Number(totals.cache_hit_rate) || 0) * 100);
    // Cost is CC Switch's number, always — that is what actually bills.
    // The re-priced figure is the same tokens valued at CC Switch's
    // current rates, shown only when it disagrees with the ledger.
    const repriced = totals.repriced_cost_usd;
    const repricedNote =
        repriced != null && Math.abs(repriced - (Number(totals.cost_usd) || 0)) > 1e-6
            ? `<div class="usage-repriced">按 CC Switch 现行单价重算：${escapeHtml(formatUsd(repriced))}</div>`
            : "";
    $("#usage-totals").innerHTML = `
        <div class="usage-stat"><div class="usage-stat-label">新增输入</div>
            <div class="usage-stat-value">${escapeHtml(formatTokens(totals.new_input_tokens))}</div></div>
        <div class="usage-stat"><div class="usage-stat-label">输出</div>
            <div class="usage-stat-value">${escapeHtml(formatTokens(totals.output_tokens))}</div></div>
        <div class="usage-stat"><div class="usage-stat-label">缓存命中 (${escapeHtml(hitRate)}%)</div>
            <div class="usage-stat-value">${escapeHtml(formatTokens(totals.cache_read_tokens))}</div></div>
        <div class="usage-stat"><div class="usage-stat-label">缓存创建</div>
            <div class="usage-stat-value">${escapeHtml(formatTokens(totals.cache_creation_tokens))}</div></div>
        <div class="usage-stat"><div class="usage-stat-label">计费成本 (CC Switch)</div>
            <div class="usage-stat-value">${escapeHtml(formatUsd(totals.cost_usd))}</div>
            ${escapeHtml(repricedNote)}</div>`;

    $("#usage-breakdowns").innerHTML =
        usageBreakdownTable("按 Provider", report.by_provider) +
        usageBreakdownTable("按场景", report.by_scene) +
        usageBreakdownTable("按来源", report.by_data_source);

    const notes = (crossCheck.notes || []).map((n) => `<li>${escapeHtml(n)}</li>`).join("");
    $("#usage-notes").innerHTML = notes ? `<ul>${escapeHtml(notes)}</ul>` : "";
    $("#usage-updated").textContent = report.generated_at
        ? `更新于 ${new Date(report.generated_at).toLocaleString()}`
        : "";
}

async function showTasksView(planId) {
    currentPlanId = planId;
    setStep("tasks");
    show("tasks-view");
    // The plan's progress view is read once for this page and handed
    // to the two renderers that show it: one snapshot, one answer.
    const progressView = await fetchProgressView(planId);
    await loadTasks(planId, progressView);
    await resumeExecutionPanel(planId);
    await resumeVerificationPanel(planId, progressView);
    await loadUsagePanel(planId);
}

// The plan's progress view — the server's formatted progress.
//
// `/api/plan/{id}/status` is the one snapshot that carries
// `progress_view`: the counts as a sentence and the duration as a
// label, both formatted by the backend (`plan_status.build_progress_view`).
// The page renders those two strings; it does not count the tasks
// again, and it holds no clock of its own.
//
// A snapshot that cannot be read is not a failure of the page: the
// detail still renders, it simply has no progress strip.
async function fetchProgressView(planId) {
    if (!planId) return null;
    try {
        const status = await api(`/plan/${planId}/status`);
        return status.progress_view || null;
    } catch {
        return null;
    }
}

async function loadTasks(planId, progressView = null) {
    showLoading("加载任务...");
    try {
        // The plan summary is read next to the task list because it
        // carries the outstanding human decisions, which the plan page
        // shows as a read-only count. The summary is fetched with its
        // own catch: a summary that cannot be read must not take the
        // task list down with it.
        //
        // 2026-12-25: the plan's detail document comes along too.  It
        // carries the card's own execution blocks — the tasks that
        // finished lately and the ones waiting — and the task list
        // draws them, so the page says what the card says instead of
        // saying less than it does.  It is fetched with its own catch
        // as well: a document that cannot be read costs the page the
        // activity block and nothing else.
        const [taskData, summary, planDetail] = await Promise.all([
            api("/tasks/" + planId),
            api("/plan/" + planId + "/summary").catch(() => null),
            fetchPlanDetail(planId),
        ]);
        renderTasks(Object.assign({}, taskData, {
            pending_decisions: summary ? summary.pending_decisions : undefined,
            progress_view: progressView,
            plan_detail: planDetail,
        }));
    } catch {
        $("#tasks-list").innerHTML = `
            <div class="empty-state">
                <p>任务尚未生成</p>
                <button class="btn btn-primary" id="btn-gen-tasks-inline" style="margin-top:12px">生成任务</button>
            </div>`;
        const btn = $("#btn-gen-tasks-inline");
        if (btn) btn.addEventListener("click", generateTasks);
    } finally {
        hideLoading();
    }
}

async function generateTasks() {
    const problems = await checkAllReviewsComplete();
    if (problems.length > 0) {
        alert(`以下审阅还有未完成的项，请先完成审阅再生成任务：\n\n${problems.join("\n")}`);
        return;
    }
    showLoading("正在生成任务列表（AI 生成，可能需要 30 秒）...");
    try {
        const data = await api(`/tasks/${currentPlanId}/generate`, { method: "POST" });
        renderTasks(data.tasks);
        setStep("tasks");
        show("tasks-view");
        loadInBackground(loadSidebar, "sidebar");
    } finally {
        hideLoading();
    }
}

/** The execution activity the card's own blocks carry.

    The task list page shows what the plan did lately — the tasks that
    finished, the ones waiting for the executor — in the card's own
    words.  The words come from the plan's detail document, so the page
    writes no second version of them and picks no tasks of its own.

    The skipped tasks are not among them: this page already draws a
    panel of its own for them, and showing the same tasks twice on one
    screen would read as a bug rather than as a faithful copy. */
const TASK_ACTIVITY_KINDS = ["recent_completed", "pending"];

function taskActivitySections(detail) {
    return TASK_ACTIVITY_KINDS
        .map((kind) => planDetailSection(detail, kind))
        .filter((section) => section);
}

/** Draw the plan's execution activity into its own block.

    The block has an id of its own so the page can find it again after
    every refresh, and it is emptied when the document carries no
    activity — a plan that has not finished anything draws no frame
    where the activity would be. */
function renderTaskActivity(detail) {
    const container = $("#tasks-activity-detail");
    if (!container) return "";
    const html = taskActivitySections(detail)
        .map((section) => schedulerSectionHtml(section))
        .join("");
    // 2026-12-29: the same folds are read and written back here — the
    // activity block is redrawn whenever the plan's tasks are read.
    const folds = schedulerFoldState(container);
    container.innerHTML = html;
    schedulerRestoreFolds(container, folds);
    return html;
}

function renderTasks(data) {
    const container = $("#tasks-list");
    const tasks = data.tasks || [];

    // The plan summary carries the outstanding human decisions; the
    // plan page shows them as a read-only count above the task list.
    // The guard keeps a payload that does not carry the block — the
    // task list on its own — from overwriting a count that a fuller
    // payload has already put there.
    if (data.pending_decisions) renderPendingDecisions(data.pending_decisions);

    // The plan's execution activity — the card's own blocks.  It is
    // drawn into its own block above the task list, and the block is
    // emptied when the document carries none, so a refresh never
    // leaves yesterday's activity on the screen.
    renderTaskActivity(data.plan_detail);

    if (!tasks.length) {
        container.innerHTML = `
            <div class="empty-state"><p>暂无任务</p></div>
        `;
        return;
    }

    const failedTasks = tasks.filter((t) => (t.status || "pending") === "failed");
    const skippedTasks = tasks.filter((t) => (t.status || "pending") === "skipped");

    container.innerHTML = [
        renderProgressView(data.progress_view),
        renderStatusDetailPanel("failed", "失败的任务", failedTasks),
        renderStatusDetailPanel("skipped", "跳过的任务", skippedTasks),
        `<div class="tasks-card-list">${tasks.map((t) => renderTaskCard(t)).join("")}</div>`,
    ].join("");
}

// Progress view — the server's formatted progress, laid out.
//
// The counts and the duration arrive as sentences: the backend formats
// them once (plan_status build_progress_view) and ships them in
// progress_view. This function only puts them on the screen — it
// computes nothing. A frontend that re-derives "3/8" or "30 分 30 秒"
// from raw numbers is a second dialect of the same facts, and the two
// drift apart.
//
// The never-executed case is not special-cased here: the server says
// "—", and "—" is what the page shows. The frontend holds no clock of
// its own, so it has no duration it could fall back on.
//
// The pill row keeps the class the stylesheet already owns — the
// stylesheet is not part of this change, and an unstyled strip would
// read as a broken page.
function renderProgressView(pv) {
    if (!pv) return "";
    const tasks = pv.tasks || {};
    const runtime = pv.runtime || {};
    const summaryLabel = tasks.summary_label || "";
    const runtimeLabel = runtime.label || "";
    // The phase arrives as a pair the server has already formatted: the
    // raw machine value, kept for the programmatic readers, and the
    // Chinese word the server read from its one table. formatPhase() is
    // the one function that puts the two together — the frontend maps
    // nothing itself.
    const phaseText = formatPhase({
        phase: pv.phase && pv.phase.code,
        label: pv.phase && pv.phase.label,
    });
    // A plan may carry a phase and nothing else — no counts yet, no
    // clock of its own. That is still a fact worth showing, so the
    // phase alone keeps the strip alive.
    const hasPhase = Boolean(pv.phase && (pv.phase.code || pv.phase.label));
    if (!summaryLabel && !runtimeLabel && !hasPhase) return "";
    return `
        <div class="task-counts-strip progress-view">
            <span class="exec-badge in_progress">📋 ${escapeHtml(summaryLabel)}</span>
            <span class="exec-badge pending">⏱️ ${escapeHtml(runtimeLabel)}</span>
            <span class="exec-badge pending" data-fact="phase">🧭 ${escapeHtml(phaseText)}</span>
        </div>
    `;
}

// Status detail panel — surfaces every failed/skipped item with
// its id, title, and the runtime reason. Empty state keeps the
// panel visible (instead of disappearing) so the user always sees
// confirmation that nothing went wrong.
function renderStatusDetailPanel(kind, label, items) {
    const n = items.length;
    const icon = kind === "failed" ? "❌" : "⏭️";
    const emptyMsg =
        kind === "failed" ? "无失败任务 ✓" : "无跳过任务";
    return `
        <div class="task-status-detail">
            <div class="task-status-detail-header ${kind}">
                <span>${icon}</span>
                <span>${label} (${n})</span>
            </div>
            <div class="task-status-detail-body">
                ${n === 0
                    ? `<div class="task-status-detail-empty">${emptyMsg}</div>`
                    : items
                          .map(
                              (it) => `
                    <div class="task-status-detail-item">
                        <span class="task-status-detail-id">${esc(it.id || "?")}</span>
                        <div class="task-status-detail-body-wrap">
                            <div class="task-status-detail-title">${esc(it.title || "(无标题)")}</div>
                            ${renderStatusDetailVerdictMeta(it)}
                            ${renderStatusDetailReason(kind, it)}
                        </div>
                    </div>`,
                          )
                          .join("")}
            </div>
        </div>
    `;
}

// 2026-12-26: 一条失败结论的**轮次**与**判定时间**。
//
// The operator's question is "are these failures stale, or did this round
// just produce them?" — the round number cannot answer it (an
// interrupted round leaves the old failures and the new work on the same
// round number); the judgement time can.  Old data carries neither
// field, so nothing is drawn — the panel reads exactly as it did before.
//
// 2026-12-27: 一条**任务**的**结束时间**也走这一行（``end_ts``）。操作者
// 看任务行是为了判断效率，成功与失败的任务都要看得见时间。旧任务没有
// 这个字段，那一行与从前逐字相同。
function renderStatusDetailVerdictMeta(item) {
    const round = Number(item.verdict_round);
    const clock = formatVerdictClock(item.verdict_recorded_at);
    const parts = [];
    if (Number.isInteger(round) && round >= 1) parts.push(`round ${round}`);
    if (clock) parts.push(`${clock} 判`);
    const taskClock = formatTaskClock(item.end_ts);
    if (taskClock) parts.push(taskClock);
    if (!parts.length) return "";
    return `<div class="task-status-detail-meta">${esc(parts.join(" · "))}</div>`;
}

// A UTC ISO-8601 stamp → the local clock's HH:MM.  An unparsable stamp
// falls back to the raw text: an unreadable timestamp is better than a
// wrong one.
function formatVerdictClock(value) {
    if (!value) return "";
    const text = String(value).trim();
    if (!text) return "";
    const parsed = new Date(text);
    if (Number.isNaN(parsed.getTime())) return text;
    const hh = String(parsed.getHours()).padStart(2, "0");
    const mm = String(parsed.getMinutes()).padStart(2, "0");
    return `${hh}:${mm}`;
}

// 2026-12-27: a task's own finish time → the local clock's MM-DD HH:MM.
//
// The operator reads a task row to judge how long things take, and a
// row without a time says nothing about that.  The **date** is in
// there because a run often crosses midnight: HH:MM alone cannot tell
// yesterday from today.
//
// The stamp is UTC (the shape the clock writer produces); the operator
// reads it on their own clock, so it is converted here rather than
// printed raw.  An unparsable stamp falls back to the raw text — an
// unreadable timestamp is better than a wrong one.
function formatTaskClock(value) {
    if (!value) return "";
    const text = String(value).trim();
    if (!text) return "";
    const parsed = new Date(text);
    if (Number.isNaN(parsed.getTime())) return text;
    const mm = String(parsed.getMonth() + 1).padStart(2, "0");
    const dd = String(parsed.getDate()).padStart(2, "0");
    const hh = String(parsed.getHours()).padStart(2, "0");
    const mi = String(parsed.getMinutes()).padStart(2, "0");
    return `${mm}-${dd} ${hh}:${mi}`;
}

function renderStatusDetailReason(kind, item) {
    // For tasks: failure_reason comes from state_machine.plan_task_repository.
    // For VPs (reused below): actual_result + reasons[0] from the verdict.
    if (item.failure_reason) {
        return `<div class="task-status-detail-reason">失败原因: ${esc(item.failure_reason)}</div>`;
    }
    if (kind === "skipped" && item.actual_result) {
        return `<div class="task-status-detail-reason">${esc(item.actual_result)}</div>`;
    }
    if (item.actual_result) {
        return `<div class="task-status-detail-reason">${esc(item.actual_result)}</div>`;
    }
    return "";
}

const _TASK_STATUS_LABELS = {
    completed: "已完成",
    failed: "失败",
    skipped: "已跳过",
    in_progress: "进行中",
    pending: "待执行",
    running: "进行中",
    stopped: "已停止",
};

function renderTaskCard(t) {
    const status = t.status || "pending";
    const label = _TASK_STATUS_LABELS[status] || status;
    // 2026-08-26: surface failure details inside the card itself so
    // the user sees *which* task is broken (by id + reason) without
    // having to scroll back up to the summary panel. The panel above
    // the list still mirrors the same info, but a failed card that
    // sits inline with 27 completed cards is otherwise invisible
    // unless the user notices the 3px red bar.
    const reasonText = (status === "failed" || status === "skipped")
        ? (t.failure_reason || t.actual_result || "")
        : "";
    const reasonBlock = reasonText
        ? `<div class="task-card-reason ${status}">${
              status === "failed" ? "失败原因" : "跳过原因"
          }: ${esc(reasonText)}</div>`
        : "";
    return `
        <div class="task-card ${status}">
            <span class="task-id ${status}">${esc(t.id || "?")}</span>
            <div class="task-body">
                <div class="task-title">${esc(t.title || "")}</div>
                <div class="task-desc">${esc(t.description || "")}</div>
                ${reasonBlock}
                <div class="task-test">$ ${esc(t.test_command || "无测试命令")}</div>
            </div>
            <span class="task-status-badge exec-badge ${status}">${label}</span>
        </div>`;
}

// --- Scheduler View ---
//
// The scheduler's read model comes from ONE endpoint
// (GET /api/scheduler/state) and the panel renders it the way it
// arrives: the order of the queue and the words on the reasons are
// the server's, not ours.  The panel never sorts the queue and never
// composes a reason of its own — a second order and a second
// vocabulary would be two answers to "who runs next" and "why not",
// and the operator would have no way of telling which of the two the
// scheduler is using.
//
// The four actions are the four the API has (promote / pause / resume
// / start).  Each one is a command: the answer says what the command
// did, not that it was accepted.  There is no global on/off switch
// here on purpose — the operator's rollback lever is a configuration
// key and it stays in the configuration, because a button that stops
// every plan at once is one mis-click away from an outage.

/** The reason vocabulary is closed on the server side
    (plan_scheduler.policy.REASONS); this maps each of the server's
    words to the text the panel draws.  A word that is not in the map
    is drawn as the word itself — never as an empty cell, and never as
    a guess. */
const SCHEDULER_REASON_TEXT = {
    running: "运行中",
    waiting_for_slot: "等待名额",
    blocked_by_capacity: "名额已满",
    workspace_busy: "工作区占用",
    due_later: "尚未到点",
    hitl_pending: "等待人工回答",
    paused: "已暂停",
    over_capacity: "超出名额",
};

/** The label each action's button carries. */
const SCHEDULER_ACTION_LABELS = {
    promote: "提升",
    pause: "暂停",
    resume: "恢复排队",
    start: "立即启动（可抢占）",
    "rerun-verification": "重跑验证",
    archive: "归档",
    clear: "清除",
};

/** 每个动作一句话，作为按钮的 tooltip。「恢复排队」和「立即启动」在
    有空位时结果相同，差别只在名额满时是否抢占别人，所以悬停时也
    把这句写出来。 */
const SCHEDULER_ACTION_HINTS = {
    promote: "只调整队列顺序，不占名额、不打断任何人",
    pause: "停止计划并释放名额",
    resume: "回到队首等待名额，不抢占正在运行的计划",
    start: "排到队首并尽快运行；名额已满时会抢占一个已运行较久的计划",
    "rerun-verification": "重跑验证轮（不重新排队执行）",
    archive: "把这个计划收起来：它不再出现在侧栏和调度页",
    clear: "从调度页清除：不再显示",
};

function schedulerActionHint(action) {
    return SCHEDULER_ACTION_HINTS[action] ?? "";
}

/** Some phases need the button to say more than the action's own name.
    On a failed plan 「启动」 reads as "run the whole thing again", but
    the button only puts the plan back in the queue — the verification
    is a separate command with a separate button.  The phase-specific
    label says which one the operator is about to press. */
const SCHEDULER_ACTION_LABEL_BY_PHASE = {
    failed: { start: "重新排队执行" },
};

/** Which actions may be offered for a plan in a given phase.  This is
    the action matrix from the design: the panel offers what the server
    accepts, so a button that is on screen is a button the command will
    carry out.  A phase that is not in the table gets no buttons.

    The plans that did not finish successfully carry the **archive**
    command: they are the ones the operator has to deal with, and
    putting one away is one of the ways to deal with it.

    The plans that **finished successfully** carry the **clear**
    command: their card is the page's memory of work that just worked,
    and the operator is the one who says when that memory is no longer
    needed.  The clear only takes the card off the page — it changes no
    phase and deletes nothing. */
const SCHEDULER_ACTIONS_BY_PHASE = {
    queued: ["promote", "pause", "start"],
    executing: ["pause"],
    stopped: ["resume", "start", "archive"],
    failed: ["start", "rerun-verification", "archive"],
    waiting_for_quota: ["start"],
    verification_loop_stopped: ["rerun-verification", "archive"],
    verification_failed: ["rerun-verification"],
    postprocess_failed: ["archive"],
    completed: ["clear"],
};

/** The text one action's button carries.  The phase-specific label wins
    when there is one; otherwise the action's own label; and an action
    nobody labelled falls back to its own name, so a button never reads
    "undefined".  A missing phase is not an error — the queue row and
    the running row pass no phase at all. */
function schedulerActionLabel(action, phase) {
    return (
        SCHEDULER_ACTION_LABEL_BY_PHASE[phase]?.[action] ??
        SCHEDULER_ACTION_LABELS[action] ??
        action
    );
}

/** The reason the server gave, as the text the panel draws. */
function schedulerReasonText(reason) {
    if (reason === null || reason === undefined) return "";
    const word = String(reason);
    return SCHEDULER_REASON_TEXT[word] || word;
}

function schedulerSetText(selector, text) {
    const el = $(selector);
    if (el) el.textContent = text;
}

function schedulerToggle(el, visible) {
    if (el) el.classList.toggle("hidden", !visible);
}

/** The fleet strip — the readouts, out of one reading.

    The row answers the operator's first question — 「how full is it?」
    — and it answers it out of **one** reading: the fleet block the
    scheduler's read model carries.  Both rows (the home page's and the
    scheduler view's) are drawn here, so they cannot disagree, and no
    second request is made to learn how busy the fleet is: a second
    request is a second moment, and a plan may finish between them.

    Three numbers, three dimensions, three units:

    * 「计划数」 — how many plans are working (the fleet's
      ``plan_count``), how many slots there are (``capacity``) and how
      many plans are waiting (``queue``);
    * 「并行 Agent」 — the load those plans carry (``agent_load``), with
      the server's own unit for it (``agent_load_label``);
    * 「活动条目数」 — the entries the backend is tracking
      (``active_entries``), with its own unit
      (``active_entries_label``).

    Six plans holding six slots can carry eight agents, because one
    plan may be executing *and* verifying at the same time.  Each
    number keeps its own unit, so the operator can tell 「计划数少但
    agent 多」 from 「计划数多但 agent 少」 at a glance — and the
    entries are never dressed as agents.

    The looks are the server's too: ``over_capacity`` and
    ``high_load`` are read as they are, and the page compares no two
    numbers of its own.  A fleet over its slots says so and is not
    clamped — seven against six is seven, and that is the fact the
    strip exists for. */
function renderFleetStrip(fleet) {
    const f = fleet && typeof fleet === "object" ? fleet : {};

    // The plan readout: the plans that are working, the slots there
    // are, and the plans waiting for one.
    const planCount = fleetNumberText(f.plan_count);
    const slots = fleetNumberText(f.capacity);
    const waiting = fleetNumberText(f.queue);

    // The load readout: the work the working plans carry, and the unit
    // the server sent with it.  The unit travels with the number: a
    // number without its unit is a number the operator has to guess at.
    const agentLoad = fleetNumberText(f.agent_load);
    const agentUnit = String(f.agent_load_label || "");

    // The entries readout: the entries the backend is tracking.  A
    // plan that executes and verifies at the same time is one plan and
    // two entries, so this is a dimension of its own.
    const entries = fleetNumberText(f.active_entries);
    const entriesUnit = String(f.active_entries_label || "");

    // The server's two booleans, read as they are.  A page that
    // compared the numbers itself would be deciding a second time
    // what the server has already decided.
    const over = Boolean(f.over_capacity);
    const high = Boolean(f.high_load);

    const planReadout = [
        ["#scheduler-capacity-used", planCount],
        ["#scheduler-view-capacity-used", planCount],
        ["#scheduler-capacity-total", slots],
        ["#scheduler-view-capacity-total", slots],
        ["#scheduler-capacity-queue", waiting],
        ["#scheduler-view-capacity-queue", waiting],
    ];

    const agentReadout = [
        ["#scheduler-capacity-agent-count", agentLoad],
        ["#scheduler-view-agent-count", agentLoad],
        ["#scheduler-capacity-agent-unit", agentUnit],
        ["#scheduler-view-agent-unit", agentUnit],
    ];

    const entriesReadout = [
        ["#scheduler-capacity-active-entries", entries],
        ["#scheduler-view-active-entries", entries],
        ["#scheduler-capacity-entries-unit", entriesUnit],
        ["#scheduler-view-entries-unit", entriesUnit],
    ];

    [...planReadout, ...agentReadout, ...entriesReadout].forEach(
        ([selector, text]) => schedulerSetText(selector, text)
    );

    // The over-capacity mark: the alarm, drawn as the alarm it is.  It
    // stands next to the numbers it talks about, and those numbers are
    // not clamped.
    const flags = [
        ["#scheduler-capacity-over", over],
        ["#scheduler-view-capacity-over", over],
    ];
    flags.forEach(([selector, flagged]) => {
        const el = $(selector);
        if (!el) return;
        el.classList.toggle("hidden", !flagged);
        el.textContent = flagged ? "（超出）" : "";
    });

    // The load mark: a fleet carrying more work than it has slots for
    // is busy, not broken — so it does not wear the alarm's mark, and
    // it never stands in for one.
    const loads = [
        ["#scheduler-capacity-high", high],
        ["#scheduler-view-capacity-high", high],
    ];
    loads.forEach(([selector, flagged]) => {
        const el = $(selector);
        if (!el) return;
        el.classList.toggle("hidden", !flagged);
    });
}

/** The number a readout draws — or a dash when the reading carries
    none.  A dash says the server did not say; a zero says the server
    said zero, and the two are not the same fact. */
function fleetNumberText(value) {
    if (value === null || value === undefined || value === "") return "—";
    const number = Number(value);
    return Number.isFinite(number) ? String(number) : "—";
}

/** Render the capacity control — the number in force, where it came
    from, and the stamp of the reading it belongs to.

    The numbers the operator reads are the fleet strip's (see
    ``renderFleetStrip()``), and they are drawn there and nowhere
    else: a number written in two places is two numbers, and the
    operator cannot tell which of them the server had last said.

    The control that changes the capacity follows the server as well:
    the number in force is the server's, and the word beside it says
    whether that number is the operator's own override or the
    configured one.

    One exception, and it is the operator's right: a pick that has
    **not** been applied yet is theirs, not the server's.  The panel
    polls every five seconds, and a poll that overwrites the control
    would wipe the pick without a word — the operator would then press
    「应用」 and write the server's old number, so the override that
    lands on the server is the server's number and not the one the
    operator picked.  So the pending mark holds the control until the
    pick is applied (or rejected), and the control follows the server
    again after that. */
function renderSchedulerCapacity(snapshot) {
    const capacity = (snapshot && snapshot.capacity) || {};
    const total = Number(capacity.total) || 0;

    // The stamp is UTC on the wire; the operator reads their own clock.
    // The same helper draws the finishing row's time, so the two say the
    // same thing in the same way.  A stamp that cannot be read is a dash
    // — never the raw string, which would be a time in no one's timezone.
    schedulerSetText(
        "#scheduler-view-generated-at",
        schedulerLocalTime(snapshot && snapshot.generated_at),
    );

    // Where the number in force came from.  The operator's own number
    // is marked, so a configured capacity is never passed off as an
    // override — and the override is never passed off as the
    // configured one.
    const isOverride = capacity.source === "override";
    schedulerSetText("#scheduler-capacity-source", isOverride ? "(覆盖)" : "");

    // The select shows the capacity in force.  It carries the numbers
    // an operator may pick (1..12); a number outside them is added, so
    // the control never shows a number the scheduler is not running
    // with.
    const select = $("#scheduler-capacity-select");
    if (select) {
        const value = String(total);
        // The server's number is recorded next to the pick.  It is
        // what the control falls back to once the pick is dropped
        // (see schedulerClearCapacityDraft), and it is written on
        // every read — the poll included — so it always holds the
        // number the server last reported.
        select.dataset.serverValue = value;
        let option = select.querySelector(`option[value="${value}"]`);
        if (!option) {
            option = document.createElement("option");
            option.value = value;
            option.textContent = value;
            select.appendChild(option);
        }
        // A pick the operator has not applied yet is **theirs**: the
        // panel polls every five seconds, and a poll that overwrites
        // the control would silently wipe the pick — the operator
        // would then press 「应用」 and write the server's old number.
        // The pending mark holds the control; the mark is cleared when
        // the pick is applied (or rejected), and the control follows
        // the server again after that.
        if (select.dataset.pending !== "1") {
            select.value = value;
        }
    }
}

/** End the draft — the pick the operator has not applied — and put the
    server's number back on the control.

    A pick is **the operator's** while it waits to be written: the
    five-second poll leaves the control alone while the mark is
    there, so the pick survives until it is applied or rejected.  That
    is the whole of its life — three paths end it: the pick is
    applied, the configured capacity is put back, and the operator
    leaves the view.

    Leaving the view is the one that used to leak.  The mark stayed
    on the control across the switch, so coming back showed the
    operator a number the scheduler was **not** running with, and the
    pick could be applied long after the operator had gone.  So the
    switch ends the draft too, and the control goes back to the
    number the server last reported — the number in force.

    Nothing to end is nothing to do: with no pick held the control
    already shows the server's number, and it is left alone.  With no
    number recorded (the first read failed, say) the mark goes and
    the number on screen stays — there is nothing to put back. */
function schedulerClearCapacityDraft() {
    const select = $("#scheduler-capacity-select");
    if (!select) return;
    const held = select.dataset.pending === "1";
    delete select.dataset.pending;
    // No pick was held: the control is the server's already.
    if (!held) return;
    // The server's number was never recorded: the mark goes, the
    // number on screen stays.
    if (select.dataset.serverValue === undefined) return;
    select.value = select.dataset.serverValue;
}

/** Write the capacity that was picked — or put the configured one back.

    ``total`` is the number to run with; ``null`` (or no number at all)
    asks for the configured capacity back, and the body the wire
    carries says so — {"reset": true} — instead of carrying a number.

    The number in force afterwards is the **server's**, so the panel
    reads the state again instead of trusting the pick.  A failed write
    says what went wrong — the error's own text, in the action-result
    box — and puts the control back to the number that is really in
    force, so the operator's rejected pick is never mistaken for the
    capacity the scheduler is running with.

    Either way the pick is **settled** — applied or rejected — so the
    pending mark is cleared here and the control follows the server
    again: the same routine that ends the draft when the operator
    leaves the view puts the server's number back.  Until then the
    mark keeps the poll from wiping the pick.

    The answer is read before the state is, because the answer is the
    server's own word about what it took: the server may take a number
    other than the pick — the override may be refused, the number may
    be capped — and the panel must show the number that is really in
    force.  So the answer's number is recorded on the control, and a
    server that changed the number says so, so the operator can tell
    the number they asked for from the number the scheduler runs
    with. */
async function schedulerApplyCapacity(total) {
    const reset = total === null || total === undefined;
    const body = reset ? {"reset": true} : {total: total};
    try {
        const result = await api("/scheduler/capacity", {method: "POST", body: JSON.stringify(body)});
        // The answer says which number is in force now — not the
        // number that was asked for.
        const answer = (result && result.capacity) || {};
        const serverTotal = Number(answer.total);
        const select = $("#scheduler-capacity-select");
        const notice = $("#scheduler-capacity-notice");
        if (answer.total !== undefined && answer.total !== null) {
            // The number in force is recorded on the control: it is
            // what the control falls back to once the draft is
            // dropped, so the pick must never be recorded in its
            // place.
            if (select) select.dataset.serverValue = String(serverTotal);
            // The answer is news only when it is not the pick.  A
            // server that regularizes the pick says so; a server that
            // took the pick as it was leaves no message, so a message
            // from an earlier write does not outlive it.
            if (notice) {
                if (!reset && serverTotal !== Number(total)) {
                    notice.textContent = `服务端规整为 ${serverTotal}`;
                } else {
                    notice.textContent = "";
                }
            }
        }
        // The pick is settled: it is the server's number now, so the
        // control stops holding it and follows the server again.  The
        // draft ends first, so the control goes back on the number the
        // server just named — the same routine that ends the draft
        // when the operator leaves the view.
        schedulerClearCapacityDraft();
        // The state is read once more, and the control goes back on the
        // number that read brought.
        await loadSchedulerState();
        // The mark must not outlive the write: it is what holds the
        // poll off the control, and the write is done.
        if (select) delete select.dataset.pending;
        return result;
    } catch (err) {
        // The pick failed: read the state again so the control is
        // filled from the server's number, and then say what went
        // wrong.  The mark is cleared here too — the rejected pick
        // must not stay on the control as if it were the capacity in
        // force.
        await loadSchedulerState();
        schedulerClearCapacityDraft();
        const select = $("#scheduler-capacity-select");
        if (select) delete select.dataset.pending;
        renderSchedulerError(err);
        throw err;
    }
}

/** The action buttons of one row.  A row that names no plan gets no
    button: a button that acts on nothing is worse than no button.
    The phase is optional — a row that does not know its phase gets the
    action's own label. */
function schedulerActionButtons(planId, actions, phase) {
    if (!planId || !actions || !actions.length) {
        return '<span class="scheduler-action-none">—</span>';
    }
    return actions
        .map((action) =>
            `<button class="btn btn-outline scheduler-action" data-action="${escapeHtml(action)}" data-plan="${escapeHtml(planId)}" title="${escapeHtml(schedulerActionHint(action))}">${escapeHtml(schedulerActionLabel(action, phase))}</button>`
        )
        .join(" ");
}

/** The one plan whose card is open.

    The panel is an **accordion**: at most one card is open at any
    moment, so the state is one value and not a collection of them.  A
    collection would let two cards be open at once, and the read budget
    would then depend on how many cards the operator happened to open
    — the API's load would drift with the operator's curiosity, and two
    detail panels would show two moments that do not belong together.

    The state is **not persisted**.  Not in ``localStorage``, not in
    ``sessionStorage``, not in the URL: an open card shows what the plan
    was doing a moment ago, and a page that came back with a restored
    card would show that moment as if it were now — and a deep link to
    a plan that has since finished would open a card that answers a
    question nobody is asking.  So a reload brings every card back
    folded, and the operator opens the one they are looking at again. */
let _expandedPlanId = null;

/** One plan's card.

    The card is written **folded**: it says so with
    ``data-expanded="false"`` and the stylesheet keeps the detail out
    of sight.  Nothing is fetched while the card is folded — the
    plan's progress lines are asked for when the operator opens the
    card, and only then.

    The card is drawn from the **row** and from nothing else.  The
    header carries what the panel already knows about the plan: its
    id, the phase the **backend** named (the panel does not translate
    it), and the facts the row carries.  The actions are the row's
    own — the renderer puts them on it — and they stay on the card
    whether it is folded or open: they are the operator's buttons, not
    the plan's progress.

    The facts are the row's too, and the card does not go looking for
    them: each side's renderer reads the fields it owns and hands the
    card a list of facts to draw.  The two sides carry different
    fields, and a card that read them itself would know about a row
    it is only half of.

    Every class the card's markup uses is one the stylesheet already
    styles, and a fact is written with the name it is known by — so a
    reader (or a test) can ask for ``running_sec`` and be answered
    with the duration, rather than with a paragraph to take apart.

    The actions sit **beside** the header, not inside it: the header
    is a button, and a button inside a button is not markup — the
    parser closes the outer one and the header comes out empty. */
function schedulerCard(row) {
    const item = row || {};
    const planId = item.plan_id ? String(item.plan_id) : "";
    // The plan's **name** — the title it carries, or its own id when
    // it carries none.  The id stays on the card as its identity: it
    // is what the buttons act on and what a detail is asked for.
    const planName = item.plan_name ? String(item.plan_name) : planId;
    // The group the card is drawn in.  It is the card's own attribute,
    // and the stylesheet tells the groups apart by it.
    const span = item.span ? String(item.span) : "";
    // The scheduler's rows name the label ``phase_label`` and the
    // plans listing names it ``label``; both are the server's word for
    // the phase, read from one table.  Read whichever arrived.
    const phaseText = formatPhase({
        phase: item.phase,
        label: item.label || item.phase_label,
    });
    const facts = Array.isArray(item.facts) ? item.facts : [];

    const factsHtml = facts
        .map((fact) => {
            const entry = fact || {};
            const value = entry.value === null || entry.value === undefined
                ? null
                : String(entry.value);
            if (value === null) return "";
            const name = entry.name ? String(entry.name) : "";
            const label = entry.label ? String(entry.label) : "";
            return `<span data-fact="${escapeHtml(name)}" data-value="${escapeHtml(value)}">${escapeHtml(label)} ${escapeHtml(value)}</span>`;
        })
        .join("");

    const actionsHtml = item.actions_html ? String(item.actions_html) : "";

    return `<li class="scheduler-plan-card" data-expanded="false" data-plan-id="${escapeHtml(planId)}" data-span="${escapeHtml(span)}">
        <button type="button" class="scheduler-plan-header" data-scheduler-toggle="${escapeHtml(planId)}">
            <strong>${escapeHtml(planName || "—")}</strong>
            <span>${escapeHtml(phaseText)}</span>
            ${factsHtml}
        </button>
        <div class="scheduler-row-actions">${actionsHtml}</div>
        <div class="scheduler-plan-detail"></div>
    </li>`;
}

/** The card of one plan, if the page is showing it. */
function schedulerCardElement(planId) {
    const id = planId ? String(planId) : "";
    if (!id) return null;
    const cards = document.querySelectorAll(".scheduler-plan-card");
    for (const card of cards) {
        if (card.dataset.planId === id) return card;
    }
    return null;
}

/** One card's markup, turned into a node.

    A plan that is new to the page arrives as **markup** — the card
    renderer draws it — and the parser is what turns that markup into a
    node the page can hold.

    The markup is parsed in a ``template`` element: a template parses
    without putting anything on the page, so nothing in the markup can
    fire an event or fetch a resource by accident.  The card goes on
    the page only when the panel has decided to show it.

    What comes back is **one** card — the one the markup is about —
    and markup that carries no card gives back nothing. */
function schedulerCardFromHtml(html) {
    const markup = String(html == null ? "" : html).trim();
    if (!markup) return null;
    const template = document.createElement("template");
    template.innerHTML = markup;
    return template.content.querySelector(".scheduler-plan-card") || null;
}

/** Write a plan's new facts into the card the page already has.

    The card the operator is looking at must stay **the same card**:
    the fold they opened, the answer they are reading and everything
    the page knows about that card live on that node.  A card that was
    drawn again would lose all three.

    So the update writes **into** the card — the header's contents and
    the actions' contents — and leaves the card itself alone.  The
    header node stays the node it was, so a click on it is still a
    click on the same button.

    What the update does **not** touch is the card's state: the fold
    and the detail area belong to the operator and to the plan, not to
    the poll.  A card that is open keeps what it shows, and a card that
    is folded keeps its detail empty. */
function schedulerUpdateCard(card, row) {
    if (!card) return;
    const next = schedulerCardFromHtml(schedulerCard(row || {}));
    if (!next) return;

    // The header's words are what changed; the header itself is the
    // button the operator clicks, and it stays the node it was.
    const header = card.querySelector(".scheduler-plan-header");
    const nextHeader = next.querySelector(".scheduler-plan-header");
    if (header && nextHeader && header.innerHTML !== nextHeader.innerHTML) {
        header.innerHTML = nextHeader.innerHTML;
    }

    // The actions are the plan's, and they are written into the
    // actions the card already has.
    const actions = card.querySelector(".scheduler-row-actions");
    const nextActions = next.querySelector(".scheduler-row-actions");
    if (actions && nextActions && actions.innerHTML !== nextActions.innerHTML) {
        actions.innerHTML = nextActions.innerHTML;
    }
}

/** Bring one container's cards in line with the rows it is given.

    The cards are **keyed by the plan they are about**: a plan that is
    still on the page keeps the card it already has, and only the parts
    that changed are written into it.  A plan that is new is parsed out
    of its markup and put on the page; a plan that has gone takes its
    own card off the page — and only its own card.

    The order is the server's.  A card that has moved is **moved**
    (``insertBefore``) rather than drawn again, so the card the
    operator is looking at keeps its identity — and its fold, and its
    answer — while the list changes shape around it.

    A row that names no plan is not a card: there is nothing to key it
    by, and a card that names no plan cannot be acted on. */
function schedulerSyncCards(containerId, rows) {
    const container = document.querySelector(containerId);
    if (!container) return;

    const list = Array.isArray(rows) ? rows : [];

    // The cards that are on the page, keyed by the plan they are about.
    const cards = new Map();
    for (const card of Array.from(container.querySelectorAll(".scheduler-plan-card"))) {
        const id = card.dataset.planId ? String(card.dataset.planId) : "";
        if (!id) continue;
        cards.set(id, card);
    }

    // The plans the server has just named: the ones whose cards stay.
    const wanted = new Set();
    for (const row of list) {
        const item = row || {};
        const id = item.plan_id ? String(item.plan_id) : "";
        if (!id) continue;
        wanted.add(id);
    }

    // A plan that has gone takes its card off the page — and only its
    // own card goes with it.  The card is taken off as a node: a
    // container that was emptied would draw every card again.
    for (const [id, card] of Array.from(cards.entries())) {
        if (wanted.has(id)) continue;
        cards.delete(id);
        container.removeChild(card);
    }

    // The cards, in the order the server gave them.  The list is walked
    // from the end, so that each card can be put in front of the one
    // that follows it: a card that is already where it belongs is left
    // exactly where it is.
    let anchor = null;
    for (let index = list.length - 1; index >= 0; index -= 1) {
        const row = list[index] || {};
        const id = row.plan_id ? String(row.plan_id) : "";
        if (!id) continue;
        let card = cards.get(id);
        if (!card) {
            // A plan that is new: its card is parsed out of its markup.
            card = schedulerCardFromHtml(schedulerCard(row));
            if (!card) continue;
            cards.set(id, card);
        } else {
            // A plan that is still here: only what changed is written
            // into the card it already has.
            schedulerUpdateCard(card, row);
        }
        const inPlace = card.parentNode === container
            && (anchor === null
                ? card.nextElementSibling === null
                : card.nextElementSibling === anchor);
        if (!inPlace) container.insertBefore(card, anchor);
        anchor = card;
    }
}

/** How long a plan's run has been going, as the panel says it.

    The runtime sits next to the plan's status, and a runtime the
    panel does not know is said as 「—」: "the run has been going for
    no time at all" and "the panel does not know how long the run has
    been going" are different statements, and only the first one is
    true of a plan that never started.

    Under a minute is counted in seconds, a longer run in minutes and
    seconds — the same shape the card's own runtime uses, so the panel
    and the card say the same thing about the same run. */
function schedulerFormatDuration(sec) {
    if (sec === null || sec === undefined) return "—";
    const total = Number(sec);
    if (!Number.isFinite(total) || total < 0) return "—";
    const seconds = Math.floor(total);
    if (seconds < 60) return String(seconds) + "s";
    const minutes = Math.floor(seconds / 60);
    return String(minutes) + "m " + String(seconds % 60) + "s";
}

/** One plan's progress, drawn as the card's own sections.

    The detail endpoint answers with the plan's facts in **two**
    shapes: the ``lines`` a renderer prints one by one, and the
    ``sections`` a panel draws — a status header with a colour and an
    elapsed time, a phase banner, a progress bar, the running tasks,
    the blocked tasks, the verification round, the failed tasks.

    The sections are what the panel draws, and every word in them is
    the backend's own: the panel never writes a second wording about a
    plan's state, it draws the facts the card's builders produced.

    Every value that comes from the server is escaped on the way in.
    The markup is **concatenated** rather than interpolated, so every
    ``${…}`` in this function carries a value that has already been
    through ``escapeHtml()`` — a reader (and the gate that reads
    this file) can tell at a glance that nothing reaches the DOM
    unescaped. */
function schedulerSectionHtml(section) {
    const data = section && typeof section === "object" ? section : {};
    const kind = data.kind ? String(data.kind) : "";

    // The section's own wording, one line per entry.  The wording is
    // the card's own and it comes from the server, so it is escaped
    // here — the same way every other renderer escapes what it is
    // handed — and the card's own markdown is drawn on top of it, the
    // way the card draws it.
    //
    // Each line is a block of its own.  The section is a flex row, so
    // a line that does not take the whole width shares its row with
    // the line above it — and a list of sentences that runs together
    // is a paragraph the operator has to read twice.
    const escapeHtmlTextLines = (value) => String(value == null ? "" : value)
        .split("\n")
        .map((line) => line.trim())
        .filter((line) => line !== "")
        .map((line) => `<div class="scheduler-detail-text scheduler-detail-text-line">${renderEscapedMarkdown(escapeHtml(line))}</div>`)
        .join("");

    // The section's own wording, grouped into the blocks the card
    // groups it into.  The card folds the points that are running, the
    // points that finished and the points that failed — they are the
    // round's history, and history is what the operator scrolls back
    // through.  The page folds the same blocks: a heading that stands
    // on a line of its own opens a block, and the lines under it are
    // what the block holds.
    //
    // A heading is a **bold** span that ends in a colon and stands
    // alone on its line.  A line that carries its heading AND its
    // content on one line (「♻️ **复用判断：** 复用 0 条 …」,
    // 「**📊 验证进度：**███████░ 93% …」) is not a heading: there is
    // nothing under it to fold, and it stays the line it is.
    //
    // A block with nothing under it is drawn as the line it is — an
    // empty fold is a line the operator opens and finds nothing.
    const HEADING_LINE = /^([^*]*)\*\*([^*]+)\*\*\s*$/;
    const isHeadingLine = (line) => {
        const match = HEADING_LINE.exec(line);
        if (!match) return false;
        const title = match[2];
        return title.endsWith("：") || title.endsWith(":");
    };
    const escapeHtmlTextBlocks = (value) => {
        const lines = String(value == null ? "" : value)
            .split("\n")
            .map((line) => line.trim())
            .filter((line) => line !== "");
        const open = [];
        const blocks = [];
        let current = null;
        for (const line of lines) {
            if (isHeadingLine(line)) {
                current = { heading: line, lines: [] };
                blocks.push(current);
                continue;
            }
            (current ? current.lines : open).push(line);
        }
        const openHtml = open
            .map((line) => escapeHtmlTextLines(line))
            .join("");
        const blocksHtml = blocks.map((block) => {
            if (!block.lines.length) {
                return escapeHtmlTextLines(block.heading);
            }
            return '<details class="scheduler-detail-block">' +
                `<summary class="scheduler-detail-text scheduler-detail-block-summary">${renderEscapedMarkdown(escapeHtml(block.heading))}</summary>` +
                block.lines.map((line) => escapeHtmlTextLines(line)).join("") +
                '</details>';
        }).join("");
        return openHtml + blocksHtml;
    };

    // The failure review: what went wrong with the plan, and what to
    // do about it.  It is drawn as a **foldable** block — the operator
    // opens it when they want to read the analysis, and the card keeps
    // the shape it had when they do not.
    //
    // The wording is the server's own — the same paragraph the
    // announcement carried — so it is escaped on the way in, like every
    // other value this renderer draws.  The block is drawn with the
    // styles the other sections already use, and it says which kind it
    // is the way every other section says it.
    if (kind === "failure_review") {
        const title = data.title ? String(data.title) : "失败分析";
        const problem = data.problem ? String(data.problem) : "";
        const problemLine = `<p class="scheduler-detail-text">问题：${escapeHtml(problem)}</p>`;
        const suggestion = data.suggestion ? String(data.suggestion) : "";
        const suggestionLine = `<p class="scheduler-detail-text">建议：${escapeHtml(suggestion)}</p>`;
        return `<details data-section="failure_review">` +
            `<summary class="scheduler-detail-section-title">${escapeHtml(title)}</summary>` +
            problemLine +
            suggestionLine +
            `</details>`;
    }

    // The status header: the plan's own title, its id, the phase it
    // is in, and how long the run has been going.  The colour is the
    // backend's — the panel does not decide what a plan's colour is.
    if (kind === "status") {
        const color = data.color ? String(data.color) : "grey";
        const title = data.title ? String(data.title) : "";
        const planId = data.plan_id ? String(data.plan_id) : "";
        // The phase is worded by the server: it arrives as the raw
        // value with the Chinese label beside it, and formatPhase() is
        // the one function that puts the two together.  The panel does
        // not fall back to the raw value on its own — a bare
        // `verification_running` on the screen is the English value
        // where the server's word belongs.
        const badge = formatPhase({
            phase: data.phase,
            label: data.phase_label,
        });
        return `<div class="scheduler-detail-section scheduler-detail-status" data-section="status" data-status-color="${escapeHtml(color)}">
            <span class="scheduler-detail-status-dot"></span>
            <span class="scheduler-detail-section-title">${escapeHtml(title)}</span>
            <span class="scheduler-detail-plan-id">${escapeHtml(planId)}</span>
            <span class="scheduler-detail-phase-badge">${escapeHtml(badge)}</span>
            <span class="scheduler-detail-duration">${escapeHtml(schedulerFormatDuration(data.running_sec))}</span>
        </div>`;
    }

    // The phase banner: the backend's own sentence.  There is no
    // structure to draw for it — the sentence IS the section.
    if (kind === "phase") {
        return '<div class="scheduler-detail-section" data-section="phase">' +
            '<span class="scheduler-detail-section-title">当前状态</span>' +
            escapeHtmlTextBlocks(data.text) +
            '</div>';
    }

    // The progress bar: the card's own counts, percentage and bar.
    // The section's wording is exactly these three pieces put
    // together, so it is not repeated — the pieces are drawn instead.
    if (kind === "task_progress") {
        const counts = data.counts && typeof data.counts === "object" ? data.counts : {};
        const total = Number(counts.total) || 0;
        const completed = Number(counts.completed) || 0;
        const percent = Math.round(Number(data.percent) || 0);
        const bar = data.bar ? String(data.bar) : "";
        // The counts are the card's own chips, and a count of zero is
        // dropped — the card drops it too, so the two show the same
        // chips.
        const chips = [
            ["✅", counts.completed],
            ["⏳", counts.in_progress],
            ["📋", counts.pending],
            ["❌", counts.failed],
            ["⏭", counts.skipped],
        ]
            .filter((chip) => Number(chip[1]) > 0)
            .map((chip) => chip[0] + Number(chip[1]))
            .join(" ");
        const percentText = String(percent) + "% (" + String(completed) + "/" + String(total) + ")";
        return `<div class="scheduler-detail-section" data-section="task_progress">
            <span class="scheduler-detail-section-title">任务执行状态</span>
            <code class="scheduler-detail-bar">${escapeHtml(bar)}</code>
            <span class="scheduler-detail-pct">${escapeHtml(percentText)}</span>
            <span class="scheduler-detail-counts scheduler-detail-muted">${escapeHtml(chips)}</span>
        </div>`;
    }

    // The running tasks.  When nothing is running the card says what
    // the executor is doing instead ("the executor is idle"), and
    // that sentence is the section's own wording — so it is drawn when
    // there are no rows to draw.
    if (kind === "in_progress") {
        const items = Array.isArray(data.items) ? data.items : [];
        const rows = items.map((item) => {
            const entry = item && typeof item === "object" ? item : {};
            return `<div class="scheduler-task-row" data-task-status="in_progress">
                <span class="scheduler-task-icon">🔄</span>
                <span class="scheduler-task-id">${escapeHtml(entry.id || "")}</span>
                <span class="scheduler-task-title">${escapeHtml(entry.title || "")}</span>
            </div>`;
        }).join("");
        return '<div class="scheduler-detail-section" data-section="in_progress">' +
            '<span class="scheduler-detail-section-title">正在执行</span>' +
            (rows || escapeHtmlTextBlocks(data.text)) +
            '</div>';
    }

    // The waiting tasks, the tasks that finished lately and the ones
    // that were skipped.  These are the card's own blocks: the rows
    // are the rows the server chose, and the mark in front of a
    // finished task is the mark the card put there — the page keeps
    // no table of its own and picks nothing on its own.
    //
    // The heading is the server's too: it arrives with the section,
    // so the page says what the card says about the same plan.
    if (kind === "pending" || kind === "recent_completed" || kind === "skipped") {
        const items = Array.isArray(data.items) ? data.items : [];
        const rows = items.map((item) => {
            const entry = item && typeof item === "object" ? item : {};
            const icon = entry.icon ? String(entry.icon) : "";
            // The status is the task's own outcome for a finished task
            // and the section's own kind for the other two — the
            // stylesheet already colours the rows by it.
            const status = entry.status ? String(entry.status) : kind;
            // 2026-12-27: 任务行带结束时间 —— 完成的与跳过的都带，操作
            // 者才谈得上「效率」。旧任务没有这个字段时什么也不画。
            const clock = formatTaskClock(entry.end_ts);
            return `<div class="scheduler-task-row" data-task-status="${escapeHtml(status)}">
                <span class="scheduler-task-icon">${escapeHtml(icon)}</span>
                <span class="scheduler-task-id">${escapeHtml(entry.id || "")}</span>
                <span class="scheduler-task-title">${escapeHtml(entry.title || "")}</span>
                ${clock ? `<span class="scheduler-detail-muted">${escapeHtml(clock)}</span>` : ""}
            </div>`;
        }).join("");
        const title = data.title ? String(data.title) : "";
        return '<div class="scheduler-detail-section" data-section="' + escapeHtml(kind) + '">' +
            '<span class="scheduler-detail-section-title">' + escapeHtml(title) + '</span>' +
            (rows || escapeHtmlTextBlocks(data.text)) +
            '</div>';
    }

    // The blocked tasks: the ones an upstream dependency holds up.
    // The reason is the card's own wording — a task waiting on a
    // dependency that failed is blocked by it, a task waiting on one
    // that is still running is waiting for it.
    if (kind === "blocked") {
        const items = Array.isArray(data.items) ? data.items : [];
        const rows = items.map((item) => {
            const entry = item && typeof item === "object" ? item : {};
            const dep = entry.dep ? String(entry.dep) : "";
            const reason = dep
                ? (entry.state === "failed"
                    ? "被 " + dep + " 阻塞（失败）"
                    : "等待 " + dep)
                : "";
            return `<div class="scheduler-task-row" data-task-status="blocked">
                <span class="scheduler-task-icon">🚧</span>
                <span class="scheduler-task-id">${escapeHtml(entry.id || "")}</span>
                <span class="scheduler-task-title">${escapeHtml(entry.title || "")}</span>
                <span class="scheduler-detail-muted">${escapeHtml(reason)}</span>
            </div>`;
        }).join("");
        return '<div class="scheduler-detail-section" data-section="blocked">' +
            '<span class="scheduler-detail-section-title">被阻塞的待执行任务</span>' +
            rows +
            '</div>';
    }

    // The verification round: its status, the round it is on, why it
    // stopped, and the VPs this round failed.  The wording is drawn
    // as well — it carries what the round is doing right now (the VP
    // in flight, the activity), which the fields do not.
    //
    // The failed VPs are part of that wording: the card's own block
    // names them one by one, with the reason each one failed.  The
    // page used to draw them a second time as rows of their own, and
    // the operator read the same points twice — once with their
    // reasons and once without.
    //
    // But the wording does not always name them.  A round that is not
    // running carries no failure block at all (the card says a round
    // that is over has no business on the card), and a round with more
    // failures than the card lists names only the first few.  A failed
    // point the wording does NOT name is therefore drawn as a row of
    // its own — otherwise it would disappear from the page, and a
    // failed point that cannot be seen is a failure nobody knows
    // about.  A point the wording names is not drawn again.
    //
    // The whole section folds, the way the card folds its own body:
    // the header — the title, the state, the round — stays readable
    // when it is folded, and the wording under it opens.
    if (kind === "verification") {
        const status = data.status ? String(data.status) : "";
        const round = Number(data.round) || 0;
        const maxRounds = Number(data.max_rounds) || 0;
        const stopReason = data.stop_reason ? String(data.stop_reason) : "";
        const roundText = maxRounds > 0
            ? "round " + String(round) + "/" + String(maxRounds)
            : "round " + String(round);
        const wording = String(data.text == null ? "" : data.text);
        const failedVps = Array.isArray(data.failed_vps) ? data.failed_vps : [];
        // The ids the wording names, WHOLE: 「VP-003」 is one id and
        // 「VP-0031」 is another one — a prefix is not a match, and a
        // match on a prefix would call a failed point named when the
        // wording never named it.
        const NAMED_ID = /[A-Za-z][A-Za-z0-9]*-\d+/g;
        const namedIds = new Set(wording.match(NAMED_ID) || []);
        // The list carries either dicts (the section builder's own rows)
        // or bare ids (the progress endpoint's own list).  Both name a
        // point, so both are read the same way.
        const failedId = (item) => {
            if (item && typeof item === "object") return String(item.id || "");
            return String(item == null ? "" : item);
        };
        const failedTitle = (item) => {
            if (item && typeof item === "object") return String(item.title || "");
            return "";
        };
        const unnamedFailed = failedVps.filter((item) => {
            const id = failedId(item);
            return id !== "" && !namedIds.has(id);
        });
        const failedRows = unnamedFailed.map((item) => {
            return `<div class="scheduler-task-row" data-task-status="failed">
                <span class="scheduler-task-icon">❌</span>
                <span class="scheduler-task-id">${escapeHtml(failedId(item))}</span>
                <span class="scheduler-task-title">${escapeHtml(failedTitle(item))}</span>
            </div>`;
        }).join("");
        return '<div class="scheduler-detail-section" data-section="verification">' +
            '<details class="scheduler-detail-block" open>' +
            '<summary class="scheduler-detail-block-summary">' +
            '<span class="scheduler-detail-section-title">验证状态</span>' +
            `<span class="scheduler-detail-phase-badge">${escapeHtml(status)}</span>` +
            `<span class="scheduler-detail-muted">${escapeHtml(roundText)}</span>` +
            (stopReason ? `<span class="scheduler-detail-text">${escapeHtml(stopReason)}</span>` : "") +
            '</summary>' +
            failedRows +
            escapeHtmlTextBlocks(data.text) +
            '</details>' +
            '</div>';
    }

    // The failed tasks: what failed, why, and how many attempts it
    // took.  The attempt count is drawn only when the task was tried
    // more than once — a single attempt is the common case and needs
    // no count.
    if (kind === "failure") {
        const items = Array.isArray(data.items) ? data.items : [];
        const rows = items.map((item) => {
            const entry = item && typeof item === "object" ? item : {};
            const attempt = Number(entry.attempt) || 0;
            const maxAttempts = Number(entry.max_attempts) || 0;
            const attemptText = attempt > 1
                ? "（尝试 " + String(attempt) + "/" + String(maxAttempts) + "）"
                : "";
            // 2026-12-27: 失败的任务也带结束时间 —— 成功的行有、失败的行
            // 没有，那正是最需要时间的那一行。旧任务没有这个字段时什么
            // 也不画。
            const clock = formatTaskClock(entry.end_ts);
            return `<div class="scheduler-task-row" data-task-status="failed">
                <span class="scheduler-task-icon">❌</span>
                <span class="scheduler-task-id">${escapeHtml(entry.id || "")}</span>
                <span class="scheduler-task-title">${escapeHtml(entry.title || "")}</span>
                <span class="scheduler-detail-text">${escapeHtml(entry.reason || "")}</span>
                <span class="scheduler-detail-muted">${escapeHtml(attemptText)}</span>
                ${clock ? `<span class="scheduler-detail-muted">${escapeHtml(clock)}</span>` : ""}
            </div>`;
        }).join("");
        return '<div class="scheduler-detail-section" data-section="failure">' +
            '<span class="scheduler-detail-section-title">失败任务详情</span>' +
            rows +
            '</div>';
    }

    // A kind the panel does not know is still a section: it is drawn
    // as a generic block carrying its own wording, and it never stops
    // the panel from drawing the rest of the answer.
    return '<div class="scheduler-detail-section" data-section="' + escapeHtml(kind) + '">' +
        '<span class="scheduler-detail-section-title">' + escapeHtml(kind) + '</span>' +
        escapeHtmlTextBlocks(data.text) +
        '</div>';
}

/** Which fold is this one?

    A fold is known by its section and by what its summary says: the
    summary is the card's own wording, so it says which block it is
    (「🔄 当前并行验证 (2)」、 「❌ 失败 VP (4)」).

    The numbers in it are not part of that identity.  A block whose
    count changed (「❌ 失败 VP (4)」 → 「❌ 失败 VP (5)」) is the same
    block, and the operator had it open. */
function schedulerFoldKey(details) {
    const summary = details.querySelector(":scope > summary");
    const section = details.closest("[data-section]");
    const kind = section ? String(section.getAttribute("data-section") || "") : "";
    const text = summary ? String(summary.textContent || "") : "";
    return kind + "|" + text.replace(/\d+/g, "");
}

/** Which folds the operator opened, and which they closed.

    The panel re-reads the plan every few seconds and redraws the whole
    block — a fold the operator opened would close under their hand
    without anything being said, and a section they folded away would
    open again by itself.  So the state of every fold is read before
    the redraw and written back after it. */
function schedulerFoldState(container) {
    const state = new Map();
    if (!container) return state;
    for (const details of container.querySelectorAll("details")) {
        state.set(schedulerFoldKey(details), details.open);
    }
    return state;
}

/** Put the operator's folds back after a redraw.

    A fold the operator opened stays open; a fold they closed stays
    closed.  A fold the redraw brought that was not on the page before
    keeps the state it was drawn with — the card's own wording decides
    which blocks are folded away, not the redraw. */
function schedulerRestoreFolds(container, state) {
    if (!container || !state || !state.size) return;
    for (const details of container.querySelectorAll("details")) {
        const was = state.get(schedulerFoldKey(details));
        if (was === undefined) continue;
        details.open = was;
    }
}

/** The plan's progress a card shows when it is open.

    The detail endpoint answers with the plan's facts in two shapes:
    the ``sections`` a panel draws, and the ``lines`` a renderer prints
    one by one.  The sections are drawn when the answer carries them —
    they are the plan's structure, and printing the lines instead
    throws that structure away.

    The lines are the fallback: an answer that carries no sections is
    shown as the paragraphs it has always been, so a backend that has
    not learned to answer with sections yet does not blank the card.

    The wording is the backend's — the same builders the progress card
    uses — so the panel and the card cannot disagree about what a plan
    is doing. */
function schedulerCardDetailHtml(payload) {
    const data = payload && typeof payload === "object" ? payload : {};
    const sections = Array.isArray(data.sections) ? data.sections : [];
    if (sections.length) {
        return sections
            .map((section) => schedulerSectionHtml(section))
            .join("");
    }
    const lines = Array.isArray(data.lines) ? data.lines : [];
    if (!lines.length) {
        return "<p>这个计划还没有进度信息</p>";
    }
    return lines
        .map((line) => {
            const text = line && typeof line === "object" ? line.text : line;
            return `<p>${escapeHtml(text == null ? "" : text)}</p>`;
        })
        .join("");
}

/** What a card says when its detail could not be read.

    The failure is the plan's own and it is said in the plan's own
    card: the other plans in the list are fine, and they must stay on
    screen. */
function schedulerCardErrorHtml(message) {
    return `<p><span class="exec-badge failed">详情读取失败</span> ${escapeHtml(message || "未知错误")}</p>`;
}

/** Put the answer into the card, if that card is still the open one.

    The panel redraws its cards every five seconds, and a redraw
    replaces the card a request was made from.  So the card is looked
    up **again** after the request, and the answer goes to the card
    that is on the page now — an answer written into a card that is no
    longer there is an answer nobody reads.

    A card that is no longer the open one is left alone: the operator
    folded it, or opened another one, while the answer was on its way,
    and a word written into a folded card is a word nobody asked for.

    The folds go with the answer: the folds the operator opened are
    read before the write and written back after it, so a fold stays
    the way the operator left it.  The caller that redraws the list
    reads the folds itself and hands them over — the redraw replaces
    the card the folds were on, and a fold read after the redraw is the
    redraw's own fold. */
function schedulerWriteCardDetail(detail, folds) {
    if (!detail) return;
    if (_expandedPlanId !== detail.planId) return;
    const card = schedulerCardElement(detail.planId);
    if (!card) return;
    const box = card.querySelector(".scheduler-plan-detail");
    if (box) {
        const state = folds && folds.size ? folds : schedulerFoldState(box);
        box.innerHTML = detail.html;
        schedulerRestoreFolds(box, state);
    }
}

/** The folds the operator left on a plan's card.

    Read **before** the list is redrawn: the redraw replaces the
    cards, and the card the operator opened a fold in is not on the
    page any more by the time the answer comes back. */
function schedulerPlanFolds(planId) {
    const card = schedulerCardElement(planId);
    if (!card) return new Map();
    const box = card.querySelector(".scheduler-plan-detail");
    return schedulerFoldState(box);
}

/** Ask the open plan how it is doing.

    This is the **second** read of a tick.  The read model says which
    plans run and which wait; the open card says what the one plan the
    operator opened is doing right now.  The two are two reads on
    purpose — the plan's own progress is not in the read model, and the
    panel does not go and build it out of the model's fields.

    The wording is the server's: the detail endpoint answers with the
    plan's progress as **sections** — a status header with a colour and
    an elapsed time, a phase banner, a progress bar, the running tasks
    — and the card's own renderer draws them one by one.  A front end
    that re-derived "3/8" from raw numbers would be a second dialect
    of the same facts, and the two would drift.

    At most one card is open, so this is at most one request per tick.
    A panel whose cards are all folded spends the read model alone —
    there is no open plan to ask about.

    The answer is handed back rather than written into the card: the
    caller knows whether a redraw is coming, and the answer belongs in
    the card that is on the page when it lands. */
async function refreshExpandedPlan() {
    const planId = _expandedPlanId;
    if (!planId) return null;
    try {
        const payload = await api(`/scheduler/plan/${encodeURIComponent(planId)}/detail`);
        // The answer says **which contract** the plan's progress is drawn
        // under: ``live`` while the plan is in play, ``history`` once it
        // is not, and ``none`` when there is no plan to speak of.
        //
        // A ``none`` means there is nothing to draw: the card says so in
        // its own words instead of showing a plan that is not there.  Any
        // other contract — and an answer from a backend that does not
        // carry the key at all — keeps the card's own renderer.
        const contract = payload && payload.detail_contract;
        if (contract === "none") {
            return { planId: planId, html: "<p>这个计划还没有进度信息</p>" };
        }
        return { planId: planId, html: schedulerCardDetailHtml(payload) };
    } catch (err) {
        // The failure belongs to this card: say what went wrong here
        // rather than leaving the list blank.
        const message = err && err.message ? err.message : String(err || "");
        return { planId: planId, html: schedulerCardErrorHtml(message) };
    }
}

/** Open one card, or fold it again.

    Folding and opening are a **front-end** state: the card says which
    it is with ``data-expanded`` and nothing else changes.  No write
    endpoint is called — opening a card is the operator's business,
    not the plan's.

    Opening is the one moment the plan's own status is asked for, and
    it is asked for once: the card is opened, the status is read, and
    the answer goes into that card.

    The panel is an **accordion**: opening another card folds this one,
    so at most one card is open at any moment — and the read budget
    does not grow with the number of cards the operator opened.

    Folding asks for nothing.  A folded card is worth exactly what the
    panel already knows, and a click that was only meant to look must
    not spend a request. */
async function togglePlanCard(planId) {
    const id = planId ? String(planId) : "";
    if (!id) return;
    const card = schedulerCardElement(id);
    if (!card) return;

    // The card that is open, if it is another one, folds itself.
    if (_expandedPlanId && _expandedPlanId !== id) {
        const previous = schedulerCardElement(_expandedPlanId);
        if (previous) {
            previous.dataset.expanded = "false";
            const previousDetail = previous.querySelector(".scheduler-plan-detail");
            if (previousDetail) previousDetail.innerHTML = "";
        }
    }

    // The same card, clicked again: it folds, and nothing is asked for.
    if (_expandedPlanId === id) {
        _expandedPlanId = null;
        card.dataset.expanded = "false";
        const detail = card.querySelector(".scheduler-plan-detail");
        if (detail) detail.innerHTML = "";
        return;
    }

    _expandedPlanId = id;
    card.dataset.expanded = "true";
    const detail = await refreshExpandedPlan();
    schedulerWriteCardDetail(detail);
}

/** Put the open card back the way the operator left it.

    The panel repaints every five seconds.  A card that is written
    folded every time would fold itself out from under the operator who
    opened it, so the card that is open is re-opened after the repaint.

    A plan that is not on the page any more — it was finished, or it
    was taken off the queue — has no card to open, so nothing is
    open. */
function schedulerRestoreExpandedCard() {
    if (!_expandedPlanId) return;
    const card = schedulerCardElement(_expandedPlanId);
    if (!card) {
        _expandedPlanId = null;
        return;
    }
    card.dataset.expanded = "true";
}

/** The order the cards are drawn in: what runs, what waits, what needs
    the operator, and what has just finished.

    These are the spans the server sends, and the page names them one
    by one — it does not count them.  A plan that is over but not
    finished — a stopped or a failed one — is drawn in the attention
    span, because the operator has to be able to see it; a plan that
    finished successfully and recently is drawn in the finished span,
    because the operator has to be able to remember what just worked.
    A plan that is over, done and old is simply not drawn, and that is
    the server's answer. */
const SCHEDULER_SPAN_ORDER = ["running", "queued", "attention", "finished"];

/** The label of one of a card's own measurements, or the dash.

    The server measured these while it read the row the card is drawn
    from, and it wrote them as labels — 「30 分 30 秒」, 「占用」.  The
    card shows them as they are: a second measurement would be a
    second answer to the same question.

    A measurement the server did not make is the dash: "there is
    nothing here", not "not filled in yet". */
function schedulerCardLabel(value) {
    if (value === null || value === undefined) return "—";
    const text = String(value).trim();
    return text || "—";
}

/** The panel's four states.

    They are four different elements and exactly one of them is on
    screen at a time:

    * 空态 — the read succeeded and it carried no plan;
    * 错误态 — the read failed and there is nothing to keep;
    * 过期态 — the read failed and the panel still holds the last good
      frame;
    * 重连态 — the read never reached the server: the connection was
      refused or cut, so the panel is waiting for the next poll rather
      than reporting a failed update.

    「没有计划」 and 「没读到计划」 are different facts, and an operator
    who reads the first one when the second one happened believes
    every plan has finished.  So they are four branches and four
    containers, and the script says which one it is in rather than
    saying something that could mean any of them.

    The fourth one is not a fourth kind of failure: it is the *absence*
    of a failure.  A server that is restarting did not refuse
    anything, so the panel does not tell the operator that the data
    update failed — it says the connection is interrupted and waits. */
const SCHEDULER_STATE_OK = "ok";
const SCHEDULER_STATE_EMPTY = "empty";
const SCHEDULER_STATE_ERROR = "error";
const SCHEDULER_STATE_STALE = "stale";
const SCHEDULER_STATE_RECONNECT = "reconnect";

/** The mark a duration carries once the read that measured it is old.

    The duration on a card is the server's own measurement of the
    plan's clock, taken on the read that drew the card.  When that
    read fails the number on screen has stopped walking — and a
    number that has stopped walking has to say so, or it reads as a
    live number that happens not to have moved. */
const SCHEDULER_STALE_MARK = "（已过期）";

/** The moment the last read that succeeded landed.

    It is the **banner's** timestamp and nothing else: the stale banner
    says how old the frame it kept is, and this is the moment that
    answers it.  It does not decide which state a failure is drawn as —
    the panel asks the scene for that (see renderSchedulerErrorOrStale),
    because a read that succeeded and carried no plan drew no card, and
    a timestamp cannot tell that apart from a read that drew a frame. */
let _schedulerLastSuccessAt = null;

/** Show exactly one of the panel's four states.

    Each container is shown only when the state is its own, so the
    four can never be on screen together — and one state drawn in
    two places is not one state: the operator would read two facts
    where there is one. */
function renderSchedulerState(state) {
    schedulerToggle($("#scheduler-empty"), state === SCHEDULER_STATE_EMPTY);
    schedulerToggle($("#scheduler-error"), state === SCHEDULER_STATE_ERROR);
    schedulerToggle($("#scheduler-stale-banner"), state === SCHEDULER_STATE_STALE);
    schedulerToggle($("#scheduler-reconnect-banner"), state === SCHEDULER_STATE_RECONNECT);
}

/** Empty the panel's list of cards.

    The two states that have nothing to show call this: no card is
    drawn, and a row of grey boxes would read as 「the plans are
    coming」 — which is a promise the panel cannot keep. */
function clearSchedulerPlans() {
    const body = $("#scheduler-plan-list");
    if (!body) return;
    body.innerHTML = "";
    schedulerToggle(body, false);
}

/** The empty state: the read succeeded and it carried no plan.

    The operator is told so, and offered the way out of it: a new plan
    is the only thing that makes this answer different next time. */
function renderSchedulerEmptyState() {
    clearSchedulerPlans();
    renderSchedulerState(SCHEDULER_STATE_EMPTY);
}

/** The error state: the read failed and there is nothing to keep.

    The reason is written out, because 「读取失败」 on its own leaves
    the operator guessing, and a retry is offered because the failure
    may be over in a second. */
function renderSchedulerErrorState(message) {
    schedulerSetText("#scheduler-error-reason", message);
    clearSchedulerPlans();
    renderSchedulerState(SCHEDULER_STATE_ERROR);
}

/** The stale state: the read failed and the frame it had is kept.

    The frame is the last thing the server said about the fleet, and
    it is worth more than an error that replaced it — the operator may
    be looking at a plan that is running right now.  So the cards stay
    and the banner says how old they are. */
function renderSchedulerStaleState(message) {
    schedulerSetText("#scheduler-stale-time", schedulerClockText(_schedulerLastSuccessAt));
    schedulerSetText("#scheduler-stale-reason", message ? `（${message}）` : "");
    markSchedulerDurationsStale();
    renderSchedulerState(SCHEDULER_STATE_STALE);
}

/** The moment of the last good read, as hh:mm:ss.

    A time of day is what an operator can compare with the clock on
    their own wall; a full timestamp is noise on a panel that
    refreshes every five seconds. */
function schedulerClockText(when) {
    const date = when instanceof Date ? when : new Date(when);
    if (!date || Number.isNaN(date.getTime())) return "—";
    const pad = (number) => String(number).padStart(2, "0");
    return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

/** Mark the durations on the cards as expired.

    Only the runtime fact is marked: it is the one that was a live
    measurement a moment ago, and it is the one that stops walking
    when the read that measured it fails. */
function markSchedulerDurationsStale() {
    const facts = document.querySelectorAll('#scheduler-plan-list [data-fact="runtime"]');
    facts.forEach((fact) => {
        fact.setAttribute("data-stale", "true");
        const text = fact.textContent || "";
        if (text.indexOf(SCHEDULER_STALE_MARK) === -1) {
            fact.textContent = `${text} ${SCHEDULER_STALE_MARK}`;
        }
    });
}

/** The reconnect state: the read never reached the server.

    A refused or cut connection is not a failed update — it is a
    server that is not there *yet*.  A restart looks exactly like this
    from the browser, and the operator did not break anything, so the
    panel must not say that the data update failed.

    What it says instead is that the connection is interrupted and
    that the panel is reconnecting on its own:

    * with a frame to keep, the cards stay, and the notice says when
      that frame was read — the same moment the stale banner would
      have said, because it is the same fact;
    * with nothing to keep, there is no frame to date, so the notice
      carries the failure of the attempt itself.

    The durations are marked as expired either way: the server is not
    answering, so the number on screen has stopped walking, and a
    number that has stopped walking has to say so.

    It is a state the next successful read takes off the screen — a
    reconnect that never ends is not a state the operator can act on,
    and the panel does not pretend the interruption is permanent. */
function renderSchedulerReconnectState(message) {
    const drawnCards = document.querySelectorAll("#scheduler-plan-list [data-plan-id]");
    if (drawnCards.length) {
        schedulerSetText(
            "#scheduler-reconnect-detail",
            `（最后成功 ${schedulerClockText(_schedulerLastSuccessAt)}）`,
        );
    } else {
        schedulerSetText(
            "#scheduler-reconnect-detail",
            message ? `（${message}）` : "",
        );
    }
    markSchedulerDurationsStale();
    renderSchedulerState(SCHEDULER_STATE_RECONNECT);
}

/** The read failed.  The panel says which kind of failure this is.

    There are two kinds, and they are told apart by **what answered**,
    not by a memory of it:

    * the server answered and refused — the data update really did
      fail, and the panel says so;
    * the server never answered — the connection was refused or cut,
      which is what a restart looks like from here, and the panel says
      that it is reconnecting.

    A failed update and an interrupted connection are different facts
    about different things, and the operator can act on one of them
    only.  「数据更新失败」 on a panel whose server is restarting sends
    the operator looking for a fault that is not there.

    Once the failure is known to be a failed *update*, the criterion
    is the **scene**, not a memory of it: how many cards the list
    holds right now.  A panel that holds a frame keeps it and shows
    the stale banner; a panel that holds nothing shows the error
    state — the reason and a retry.  The two say very different things
    to the operator: one says 「here is what I knew a moment ago」, the
    other says 「I know nothing」.

    The question is asked of the document, because the document is the
    only thing that knows.  A read that succeeded and carried no plan
    drew no card, so the failure after it has nothing to keep — and a
    memory of 「the last read succeeded」 would call that a frame and
    hang a banner about one over a list that has never held anything. */
function renderSchedulerErrorOrStale(err) {
    const message = err && err.message ? String(err.message) : "调度请求失败";
    // The connection was interrupted, so nothing was refused: the
    // panel waits for the next read instead of reporting a failure.
    if (isTransportFailure(err)) {
        renderSchedulerReconnectState(message);
        return;
    }
    const drawnCards = document.querySelectorAll("#scheduler-plan-list [data-plan-id]");
    if (!drawnCards.length) {
        renderSchedulerErrorState(message);
        return;
    }
    renderSchedulerStaleState(message);
}

/** Every plan the scheduler knows about, drawn as one list of cards.

    The rows come from the read model's own ``plans`` — one row per
    plan, and every row carries the four things a folded card shows:
    the plan's name, its phase, how long it has been running and
    whether it holds capacity.  All four come out of the **same** row,
    so the card cannot show two moments at once: a card whose phase is
    from one read and whose duration is from another would look right
    and be wrong.

    The duration is the **plan** clock — the time since the plan itself
    started, measured by the server on this very read.  The slot clock
    is not read here at all: it restarts at zero when the scheduler
    restarts, and a card that said 「0 秒」 for a plan that has been
    working for half an hour would tell the operator the plan has just
    started.

    A folded card costs nothing beyond the read that drew it: no
    plan's detail is asked for until the operator opens its card. */
function renderSchedulerCards(state) {
    const data = state && typeof state === "object" ? state : {};
    const rows = Array.isArray(data.plans) ? data.plans : [];
    const body = $("#scheduler-plan-list");
    if (!body) return;

    if (!rows.length) {
        // The read succeeded and it carried no plan: the empty state.
        // It is a fact about a read that worked, so it is never
        // reached from a read that failed.
        renderSchedulerEmptyState();
        return;
    }

    // The groups come in the order the operator reads them: what runs,
    // what waits, what needs a decision, and what has just finished.
    // The sort is a **stable** one, so the plans of one group keep the
    // order the read model gave them, and a group the order does not
    // name goes last rather than not at all: a plan in a group nobody
    // knows about is still a plan.
    const spanRank = (span) => {
        const index = SCHEDULER_SPAN_ORDER.indexOf(String(span || ""));
        return index === -1 ? SCHEDULER_SPAN_ORDER.length : index;
    };
    const ordered = rows
        .map((row, index) => ({row: row || {}, index: index}))
        .sort((a, b) => {
            const bySpan = spanRank(a.row.span) - spanRank(b.row.span);
            return bySpan !== 0 ? bySpan : a.index - b.index;
        })
        .map((entry) => entry.row);

    body.innerHTML = ordered
        .map((row) => {
            const item = row || {};
            const planId = item.plan_id ? String(item.plan_id) : "";
            const runtime = item.runtime || {};
            const capacity = item.capacity || {};
            // The buttons are the phase's own: the matrix says what the
            // server accepts, so a button on screen is a button the
            // command will carry out.
            const actions = SCHEDULER_ACTIONS_BY_PHASE[item.phase] || [];
            return schedulerCard({
                ...item,
                facts: [
                    {
                        name: "runtime",
                        label: "已运行",
                        value: schedulerCardLabel(runtime.label),
                    },
                    {
                        name: "capacity",
                        label: "容量",
                        value: schedulerCardLabel(capacity.label),
                    },
                ],
                actions_html: actions.length
                    ? schedulerActionButtons(planId, actions, item.phase)
                    : "",
            });
        })
        .join("");

    // The read succeeded and it carried plans: the panel is in no
    // state at all, and the stale banner and the error state both go
    // off the screen — a failure that has been over must not outlive
    // the read that ended it.
    schedulerToggle(body, true);
    renderSchedulerState(SCHEDULER_STATE_OK);
}

/** The queue, in the order the server gave it.  An empty queue is an
    empty state, not an error: "nothing is waiting" is a normal thing to
    look at.

    The queue is drawn as **cards**, one per waiting plan, and every
    card starts folded: a plan's progress lines are asked for when the
    operator opens its card, not on every poll.

    The cards are **synced**, not drawn again: a plan that is still
    waiting keeps the card it has, so the fold the operator opened and
    the answer they are reading survive the poll. */
function renderSchedulerQueue(snapshot) {
    const rows = snapshot && Array.isArray(snapshot.queue) ? snapshot.queue : [];
    const body = $("#scheduler-queue-cards");
    if (!body) return;

    const cards = rows.map((row) => {
        const item = row || {};
        const planId = item.plan_id ? String(item.plan_id) : "";
        return {
            ...item,
            facts: [
                {name: "position", label: "位置", value: item.position},
                {name: "seq", label: "序号", value: item.seq},
                {name: "priority", label: "优先级", value: item.priority},
                // A plan that was never promoted reads as 「—」:
                // there is nothing here, not "not filled in yet".
                {
                    name: "promote_order",
                    label: "提升",
                    value:
                        item.promote_order === null ||
                        item.promote_order === undefined
                            ? "—"
                            : item.promote_order,
                },
                {
                    name: "reason",
                    label: "原因",
                    value: schedulerReasonText(item.reason),
                },
            ],
            actions_html: schedulerActionButtons(planId, ["promote", "pause", "start"]),
        };
    });

    // The cards are **synced**, not drawn again: a plan that is still
    // waiting keeps the card it has, and only what changed is written
    // into it.
    schedulerSyncCards("#scheduler-queue-cards", cards);

    schedulerToggle($("#scheduler-queue-empty"), rows.length === 0);
}

/** How long a plan has been running, in the words an operator reads.

    Seconds become a duration: hours and minutes, minutes and seconds,
    or plain seconds.  A number that was not given is a dash and not a
    zero — a plan whose start time is unknown has not run for zero
    seconds, it has run for an unknown length. */
function schedulerDurationText(seconds) {
    if (seconds === null || seconds === undefined) return "—";
    const text = String(seconds).trim();
    if (!text) return "—";
    const total = Number(text);
    if (!Number.isFinite(total)) return "—";
    const value = Math.max(0, Math.floor(total));
    if (value >= 3600) {
        const hours = Math.floor(value / 3600);
        const minutes = Math.floor((value % 3600) / 60);
        return `${hours}h ${minutes}m`;
    }
    if (value >= 60) {
        const minutes = Math.floor(value / 60);
        return `${minutes}m ${value % 60}s`;
    }
    return `${value}s`;
}

/** The plans that hold a slot, with the time they have been running and
    whether they may be interrupted.

    The duration is the plan's own clock — how long the plan has been
    running — and it falls back to the slot clock, the time since the
    slot was acquired, for a listing that does not carry the plan
    clock.

    The running plans are drawn as **cards**, one per plan, and every
    card starts folded: a plan's progress lines are asked for when the
    operator opens its card, not on every poll.

    The cards are **synced**, not drawn again: a plan that is still
    running keeps the card it has, so the fold the operator opened and
    the answer they are reading survive the poll. */
function renderSchedulerRunning(snapshot) {
    const rows = snapshot && Array.isArray(snapshot.running) ? snapshot.running : [];
    const body = $("#scheduler-running-cards");
    if (!body) return;

    const cards = rows.map((row) => {
        const item = row || {};
        const planId = item.plan_id ? String(item.plan_id) : "";
        return {
            ...item,
            facts: [
                // The plan's own clock, and the slot clock it falls
                // back to for a listing that carries no plan clock.
                {
                    name: "running_sec",
                    label: "已运行",
                    value: schedulerDurationText(
                        item.running_sec ?? item.elapsed_sec
                    ),
                },
                // The backend's own flag: the eviction rule is
                // measured against the slot clock, and the panel does
                // not recompute it.
                {
                    name: "evictable",
                    label: "可驱逐",
                    value: item.evictable ? "是" : "否",
                },
                {
                    name: "workspace",
                    label: "工作区",
                    value:
                        item.workspace === null || item.workspace === undefined
                            ? "—"
                            : item.workspace,
                },
            ],
            actions_html: schedulerActionButtons(planId, ["pause"]),
        };
    });

    // The cards are **synced**, not drawn again: a plan that is still
    // running keeps the card it has, and only what changed is written
    // into it.
    schedulerSyncCards("#scheduler-running-cards", cards);

    schedulerToggle($("#scheduler-running-empty"), rows.length === 0);
}

// --- The waiting list ---
//
// The read model carries a third list beside the queue and the
// running plans: the **waits** — the finishing stage's own waiting
// rows.  Until this block existed, the whole of that story on this
// page was four characters in the queue's reason column
// (「等待人工回答」): the question was nowhere, the time left on it
// was nowhere, and there was no way to act on it from here.
//
// A wait is not a queued plan.  A queued plan waits for a slot; a
// wait waits for a person, and only a person can settle it.  So the
// waiting list is drawn as its own table, with the question in it —
// the operator must be able to read *what* they are being asked
// without leaving the page.
//
// The three operations are the three the architecture decided on
// (architecture decision point 6): 延长 and 终止 are the scheduler's
// own wait endpoints, and 回答 reuses the existing HITL answer path
// rather than growing a second approval channel.  A second channel
// would be a second answer to the same question, and the operator
// would have no way of telling which one the server is using.

/** The kind of wait, in the words an operator reads.  The vocabulary
    is the server's (``postprocess.waits.WAIT_TYPES``) — a human wait
    and an external one.  A word outside the map is drawn as the word
    itself: never as an empty cell, and never as a guess. */
const SCHEDULER_WAIT_TYPE_TEXT = {
    human: "人工",
    external: "外部",
    failure_review: "失败复盘",
};

/** How much time 延长 pushes a wait's deadline out by.

    One hour is enough to finish the thing the question is about, and
    short enough that a wait nobody comes back to still expires on its
    own. */
const SCHEDULER_WAIT_EXTEND_SECONDS = 3600;

/** How much of the question the cell shows.

    This shortens what the **eye** reads in a narrow column and
    nothing else: the whole question stays in the row's ``title``,
    because a question the operator cannot read in full is a question
    nobody can answer. */
const SCHEDULER_QUESTION_MAX = 80;

/** The kind of wait, as the panel draws it. */
function schedulerWaitingTypeText(waitType) {
    if (waitType === null || waitType === undefined) return "—";
    const word = String(waitType);
    return SCHEDULER_WAIT_TYPE_TEXT[word] || word;
}

/** How long a wait has left, in the words an operator reads.

    The countdown is the wait's own clock.  Zero is zero seconds — not
    a dash and not "unknown": the read model answers zero for a
    deadline that has passed and for one it could not read, and the
    panel draws the number it was given rather than a second opinion
    of its own. */
function schedulerRemainingText(seconds) {
    if (seconds === null || seconds === undefined) return "—";
    const total = Number(seconds);
    if (!Number.isFinite(total)) return "—";
    const value = Math.max(0, Math.floor(total));
    if (value >= 86400) {
        const days = Math.floor(value / 86400);
        const hours = Math.floor((value % 86400) / 3600);
        return hours ? `${days}天${hours}小时` : `${days}天`;
    }
    if (value >= 3600) {
        const hours = Math.floor(value / 3600);
        const minutes = Math.floor((value % 3600) / 60);
        return minutes ? `${hours}小时${minutes}分` : `${hours}小时`;
    }
    if (value >= 60) {
        const minutes = Math.floor(value / 60);
        const rest = value % 60;
        return rest ? `${minutes}分${rest}秒` : `${minutes}分`;
    }
    return `${value}秒`;
}

/** The question as the cell shows it — shortened for the eye only.
    The whole question stays in the row's ``title``. */
function schedulerQuestionText(question) {
    const text = question === null || question === undefined ? "" : String(question);
    if (text.length <= SCHEDULER_QUESTION_MAX) return text;
    return text.slice(0, SCHEDULER_QUESTION_MAX) + "…";
}

/** How long ago the stop command was asked for — whole seconds, the
    unit the panel speaks in.  An age nobody knows is "—" and not a
    zero: a zero would say the command was taken just now. */
function schedulerStoppingAgeText(seconds) {
    if (seconds === null || seconds === undefined) return "—";
    const total = Number(seconds);
    if (!Number.isFinite(total)) return "—";
    return `${Math.max(0, Math.floor(total))}s`;
}

/** The waiting list — what the operator is actually waiting for.

    The row carries the plan, the item, the kind of wait, the time
    left and the question itself, plus the three operations.  The
    order is the read model's own; the panel does not sort the waits
    either.

    The plans that are **stopping** are drawn in the same panel, and
    they come first.  A plan whose stop command was accepted but not
    yet carried out is in neither the queue nor the running list, so
    without this row it would simply be gone — and the operator would
    not know whether the plan is on its way out or has fallen off
    the panel (arch decision R3).

    An empty list is an empty state, not an error: "nothing is
    waiting" is a normal thing to look at. */
function renderSchedulerWaiting(snapshot) {
    const rows = snapshot && Array.isArray(snapshot.waiting) ? snapshot.waiting : [];
    const stopping = snapshot && Array.isArray(snapshot.stopping) ? snapshot.stopping : [];
    const body = $("#scheduler-waiting-body");
    if (!body) return;

    // The panel is repainted every five seconds.  The rows of the last
    // paint are cleared before the new ones are drawn, so a plan that
    // stopped and started again leaves no row behind, and the stopping
    // rows do not stack under themselves either.
    body.innerHTML = "";

    const stoppingRows = stopping
        .map((row) => {
            const item = row || {};
            const planId = item.plan_id ? String(item.plan_id) : "";
            const action = item.action ? String(item.action) : "—";
            return `<tr data-stopping-plan="${escapeHtml(planId)}"><td>${escapeHtml(planId || "—")}</td><td>停止中</td><td>${escapeHtml(action)}</td><td>${escapeHtml(schedulerStoppingAgeText(item.age_seconds))}</td><td></td></tr>`;
        })
        .join("");

    const waitRows = rows
        .map((row) => {
            const item = row || {};
            const planId = item.plan_id ? String(item.plan_id) : "";
            const itemId = item.item_id ? String(item.item_id) : "";
            const question =
                item.question === null || item.question === undefined ? "" : String(item.question);
            // A wait that is no longer pending cannot be pushed out.
            // The server refuses such an extension with a conflict,
            // so the button says so before the operator presses it.
            const extendable = item.extendable !== false;
            // A **failure review** wait is not one of the scheduler's
            // own durable waits: it has no deadline to push out and no
            // wait to terminate.  Offering 延长 / 终止 for it would
            // offer a command the server has no such wait for.
            const isFailureReview = item.wait_type === "failure_review";
            // A wait somebody has to answer: a **human** wait, and the
            // failure review's own question.  An external wait is
            // rechecked by the system, and offering an answer for it
            // would be an answer to nobody.
            const answerable = item.wait_type === "human" || item.wait_type === "failure_review";
            const extendTitle = `延长 ${SCHEDULER_WAIT_EXTEND_SECONDS / 3600} 小时`;

            const buttons = [];
            if (item.wait_type !== "failure_review") {
                // The scheduler's own two operations, drawn here next to
                // the guard that keeps them off a failure review row:
                // they act on the scheduler's own durable wait records,
                // and a failure review has no such record.  The answer
                // below is the shared helper's — the waiting table and
                // the finishing block draw the same row, and a second
                // copy of that markup would be a second answer to
                // "what can I do about this question".
                buttons.push(`<button class="btn btn-outline scheduler-action scheduler-waiting-action" data-action="extend" data-plan="${escapeHtml(planId)}" data-item="${escapeHtml(itemId)}" title="${escapeHtml(extendTitle)}"${extendable ? "" : " disabled"}>延长</button>`);
                buttons.push(`<button class="btn btn-outline scheduler-action scheduler-waiting-action" data-action="terminate" data-plan="${escapeHtml(planId)}" data-item="${escapeHtml(itemId)}">终止</button>`);
            }
            if (answerable) {
                // A failure review row's item_id **is** the decision id,
                // so the row hands it to the answer path directly; an
                // ordinary human wait's item_id is not a decision id,
                // and there the answer path looks the decision up.
                const decision = isFailureReview ? ` data-decision="${escapeHtml(itemId)}"` : "";
                buttons.push(schedulerWaitingActions(item, { answerOnly: true, decision }));
            }

            return `<tr data-plan-id="${escapeHtml(planId)}" data-item-id="${escapeHtml(itemId)}">
                <td>${escapeHtml(planId || "—")}</td>
                <td>${escapeHtml(itemId || "—")}</td>
                <td>${escapeHtml(schedulerWaitingTypeText(item.wait_type))}</td>
                <td>${escapeHtml(schedulerRemainingText(item.remaining_seconds))}</td>
                <td class="scheduler-waiting-question" title="${escapeHtml(question)}">${escapeHtml(schedulerQuestionText(question))}</td>
                <td class="scheduler-row-actions">${buttons}</td>
            </tr>`;
        })
        .join("");

    // The stopping rows go in first: they are the ones the operator is
    // waiting for, and they are in no other list.
    if (stoppingRows) body.insertAdjacentHTML("beforeend", stoppingRows);
    if (waitRows) body.insertAdjacentHTML("beforeend", waitRows);

    // The hint says that this panel is showing something other than
    // the waits — and only while it is.
    schedulerToggle($("#scheduler-stopping-hint"), Boolean(stoppingRows));

    const filled = Boolean(stoppingRows) || Boolean(waitRows);
    schedulerToggle($("#scheduler-waiting-table"), filled);
    schedulerToggle($("#scheduler-waiting-empty"), !filled);
}

/** The three operations of one waiting row.

    延长 / 终止 / 回答 are three commands against three server paths:
    two of them are the scheduler's own wait endpoints, and the third
    is the existing HITL answer path.

    The waiting table and the finishing block both draw a waiting
    row, and they draw the **same** three operations: a second copy of
    this markup would be a second answer to "what can I do about this
    question", and the two could drift apart without anybody noticing.

    ``options`` narrows what one call draws:

    * ``answerOnly`` — draw the answer and nothing else.  The waiting
      table draws 延长 / 终止 itself, because the guard that keeps them
      off a **failure review** row belongs with the row that carries
      the wait type.
    * ``decision`` — the ``data-decision`` attribute the answer
      carries.  A failure review row's ``item_id`` **is** the HITL
      decision id, and the row hands it to the answer path directly.
    */
function schedulerWaitingActions(item, options) {
    const opts = options || {};
    const wait = item || {};
    const planId = wait.plan_id ? String(wait.plan_id) : "";
    const itemId = wait.item_id ? String(wait.item_id) : "";
    // A wait that is no longer pending cannot be pushed out.
    // The server refuses such an extension with a conflict,
    // so the button says so before the operator presses it.
    const extendable = wait.extendable !== false;
    // A **failure review** wait is not one of the scheduler's own
    // durable waits: it has no deadline to push out and no wait to
    // terminate, so it is neither extended nor terminated.
    const isFailureReview = wait.wait_type === "failure_review";
    // A wait somebody has to answer: a **human** wait, and the failure
    // review's own question.  An external wait is rechecked by the
    // system, and offering an answer for it would be an answer to
    // nobody.
    const answerable = wait.wait_type === "human" || wait.wait_type === "failure_review";
    const extendTitle = `延长 ${SCHEDULER_WAIT_EXTEND_SECONDS / 3600} 小时`;

    const buttons = [];
    if (!opts.answerOnly && !isFailureReview) {
        buttons.push(`<button class="btn btn-outline scheduler-action scheduler-waiting-action" data-action="extend" data-plan="${escapeHtml(planId)}" data-item="${escapeHtml(itemId)}" title="${escapeHtml(extendTitle)}"${extendable ? "" : " disabled"}>延长</button>`);
        buttons.push(`<button class="btn btn-outline scheduler-action scheduler-waiting-action" data-action="terminate" data-plan="${escapeHtml(planId)}" data-item="${escapeHtml(itemId)}">终止</button>`);
    }
    if (answerable) {
        const decision = opts.decision || "";
        buttons.push(`<input class="scheduler-waiting-answer" type="text" placeholder="回答" data-plan="${escapeHtml(planId)}" data-item="${escapeHtml(itemId)}"${decision} />`);
        buttons.push(`<button class="btn btn-outline scheduler-action scheduler-waiting-action" data-action="answer" data-plan="${escapeHtml(planId)}" data-item="${escapeHtml(itemId)}"${decision}>回答</button>`);
    }

    return buttons.join(" ");
}

// --- The finishing block ---
//
// A plan that has a requirement book enters the finishing stage
// (``post_processing``) and leaves it as ``completed`` — or stops in
// ``postprocess_failed`` when a required item did not pass.  Neither
// phase holds a slot and neither is a run, so those plans are in
// neither the queue nor the running list: without this block the
// operator cannot see that a plan has reached the finishing stage at
// all, and a plan whose finishing stage failed looks like a plan that
// is still working.
//
// The block is drawn from the server's own answer — the read model
// (``GET /api/scheduler/state``) carries the rows under
// ``finishing_plans``: the phase, the failing items and the waits are
// all the server's, and the panel draws them.

/** How many failing items one card lists.

    Five is what an operator reads without scrolling; the rest are
    counted, so the card says how many there are instead of stopping
    for no reason. */
const SCHEDULER_FINISHING_ITEM_LIMIT = 5;

/** The badge's colour, by the phase.

    收尾中 is the quiet blue of a stage that is still working;
    收尾失败 is the orange of a stage that has stopped and wants a
    person.  The words are the server's — the panel only says which
    of its own colours that phase is drawn in. */
function schedulerFinishingBadgeClass(phase) {
    return phase === "postprocess_failed"
        ? "scheduler-finishing-badge-postprocess_failed"
        : "";
}

/** The items of the terminal report that did not pass.

    The report's own vocabulary: a verdict that is neither PASS nor
    SKIPPED is a failure (fail-closed), and a SKIPPED item is an
    optional one that did not have to run. */
function schedulerFinishingFailures(postprocess) {
    if (!postprocess || typeof postprocess !== "object") return [];
    // The summary the server sends carries the report's items under
    // ``item_verdicts``; ``items`` is read as well so a summary that
    // names them the other way is still drawn.
    const items = postprocess.item_verdicts || postprocess.items || [];
    if (!Array.isArray(items)) return [];
    return items.filter((entry) => {
        const verdict = String((entry && entry.verdict) || "").toUpperCase();
        return verdict !== "PASS" && verdict !== "SKIPPED";
    });
}

/** A stamp, in the operator's own timezone.

    The server writes UTC; the operator reads their own clock.  A
    stamp that cannot be read is drawn as a dash — not as a guess. */
function schedulerLocalTime(stamp) {
    if (!stamp) return "—";
    const moment = new Date(stamp);
    if (!moment || Number.isNaN(moment.getTime())) return "—";
    return moment.toLocaleString();
}

/** One wait of a finishing plan: the question, the time left, and the
    three operations.

    The three operations are the very ones the waiting table offers —
    the same helper draws them — so a question cannot be acted on one
    way in one block and another way in the other. */
function schedulerFinishingWaitHtml(wait) {
    const item = wait || {};
    const question =
        item.question === null || item.question === undefined ? "" : String(item.question);
    return `<div class="scheduler-finishing-wait">
        <div class="scheduler-finishing-question" title="${escapeHtml(question)}">${escapeHtml(schedulerQuestionText(question))}</div>
        <div class="scheduler-row-actions">
            <span class="scheduler-finishing-remaining">剩余 ${escapeHtml(schedulerRemainingText(item.remaining_seconds))}</span>
            ${schedulerWaitingActions(item)}
        </div>
    </div>`;
}

/** One finishing plan's card.

    The card says which plan it is, which phase the plan is in, when
    it was last touched, which items did not pass — and the question
    the plan is waiting on, with the three operations that settle it. */
function schedulerFinishingCardHtml(plan) {
    const item = plan || {};
    const planId = String(item.plan_id || "");
    const phase = String(item.phase || "");
    // The badge names the phase the way every other display names it:
    // the server's Chinese label beside the raw phase code, both put
    // together by the one combination function.  A row that carries no
    // label reads 「未知阶段」 — the same Chinese fallback the other
    // displays use — so the raw phase never stands alone as the only
    // visible word.  The badge's *colour* still reads the raw phase:
    // that is a programmatic decision, not a name.
    const phaseText = formatPhase({ phase: item.phase, label: item.phase_label });

    const failures = schedulerFinishingFailures(item.postprocess);
    const shown = failures.slice(0, SCHEDULER_FINISHING_ITEM_LIMIT);
    const rest = failures.length - shown.length;

    const items = shown.length
        ? `<ul class="scheduler-finishing-items">${shown.map((entry) => {
            const id = String((entry && entry.id) || "");
            const verdict = String((entry && entry.verdict) || "");
            return `<li class="scheduler-finishing-item">
                <span class="scheduler-finishing-item-id">${escapeHtml(id)}</span>
                <span class="scheduler-finishing-item-verdict">${escapeHtml(verdict)}</span>
            </li>`;
        }).join("")}</ul>`
        : "";
    const more = rest > 0 ? `<div class="scheduler-finishing-more">等 ${rest} 项</div>` : "";

    const waits = Array.isArray(item.waits) ? item.waits : [];
    const waitBlocks = waits.map((wait) => schedulerFinishingWaitHtml(wait)).join("");

    return `<article class="scheduler-finishing-card" data-plan-id="${escapeHtml(planId)}">
        <div class="scheduler-finishing-header">
            <span class="scheduler-finishing-id">${escapeHtml(planId || "—")}</span>
            <span class="scheduler-finishing-badge ${schedulerFinishingBadgeClass(phase)}">${escapeHtml(phaseText)}</span>
            <span class="scheduler-finishing-time">${escapeHtml(schedulerLocalTime(item.updated_at))}</span>
        </div>
        ${items}
        ${more}
        <div class="scheduler-finishing-waits">${waitBlocks}</div>
    </article>`;
}

/** Draw the finishing block.

    An empty finishing list is an empty state, not an error: "nothing
    is being finished" is a normal thing to look at. */
function renderSchedulerFinishing(plans) {
    const rows = Array.isArray(plans) ? plans : [];
    const box = $("#scheduler-finishing-cards");
    if (!box) return;

    if (!rows.length) {
        box.innerHTML = "";
        schedulerToggle(box, false);
        schedulerToggle($("#scheduler-finishing-empty"), true);
        return;
    }

    box.innerHTML = rows.map((plan) => schedulerFinishingCardHtml(plan)).join("");
    schedulerToggle(box, true);
    schedulerToggle($("#scheduler-finishing-empty"), false);
}

/** Draw the finishing block out of the read model's own rows.

    The rows come out of the very document the panel already read —
    the state document carries them under ``finishing_plans`` — so
    this block costs no read of its own.  There is one read model, and
    the finishing block is part of it.

    A failure here is a failure of an addition to the panel, not of
    the panel: the last frame stays on screen and the failure is
    written to the console.  It never paints over a panel that is
    otherwise working. */
async function loadSchedulerFinishing(plans) {
    try {
        const rows = Array.isArray(plans) ? plans : [];
        renderSchedulerFinishing(rows);
        schedulerClearPollError("finishing");
        return rows;
    } catch (err) {
        schedulerLogPollError(err, "finishing");
        return [];
    }
}

/** The review queue (待你审核): what is waiting for the operator's
    answer.

    The three kinds of waiting item are always in the markup — a pull
    request to merge, a HITL decision, and an approval — so "empty"
    and "missing" are two different things: an empty group is hidden,
    and a group with rows is shown.  The panel is repainted every five
    seconds, so the rows of the last paint go before the new ones go
    in; a row that outlived its paint would stack under itself.

    A row that names a link is that link: the pull request is the
    thing the operator has to act on, and the browser takes them
    there.  A row that names no link is clicked to go to the plan it
    is about — the same navigation the plan list uses, so there is no
    second way of opening a plan. */
function renderReviewQueue(queue) {
    const data = queue && typeof queue === "object" ? queue : {};
    const groups = [
        ["review-queue-pr-merge", "pr_merge"],
        ["review-queue-hitl", "hitl"],
        ["review-queue-approval", "approval"],
    ];

    groups.forEach(([id, key]) => {
        const box = document.getElementById(id);
        if (!box) return;
        const rows = Array.isArray(data[key]) ? data[key] : [];

        // The rows of the last paint go first.
        box.querySelectorAll(".scheduler-review-row").forEach((row) => row.remove());

        rows.forEach((row) => {
            const item = row && typeof row === "object" ? row : {};
            const planId = item.plan_id ? String(item.plan_id) : "";
            const title = item.title ? String(item.title) : "";
            const detail = item.detail ? String(item.detail) : "";
            // Only a web link is a link: anything else is treated as
            // no link at all, and the row goes to the plan instead.
            const raw = item.link ? String(item.link) : "";
            const link = /^https?:\/\//i.test(raw) ? raw : "";
            const inner = [
                `<span class="scheduler-review-title">${escapeHtml(title || "—")}</span>`,
                `<span class="scheduler-review-detail">${escapeHtml(detail)}</span>`,
                `<span class="scheduler-review-plan">${escapeHtml(planId || "—")}</span>`,
            ].join(" ");
            const html = link
                ? `<a class="scheduler-review-row" data-review-plan="${escapeHtml(planId)}" href="${escapeHtml(link)}" target="_blank" rel="noopener noreferrer">${inner}</a>`
                : `<button type="button" class="scheduler-review-row" data-review-plan="${escapeHtml(planId)}">${inner}</button>`;
            box.insertAdjacentHTML("beforeend", html);
        });

        // An empty group is hidden: the three kinds of waiting item
        // are always in the markup, and the operator must not be shown
        // a heading with nothing under it.
        if (rows.length) {
            box.style.display = "";
        } else {
            box.style.display = "none";
        }
    });
}

/** Render the scheduler's read model.  The panel draws what it is
    given: the order of the queue, the numbers of the capacity and the
    words on the reasons are all the server's. */
function renderScheduler(snapshot) {
    // The ordinary lists are drawn without the framework-fix lane's
    // own plans: a repair plan is in the lane's column or in the
    // ordinary one, never in both.  The read model already partitions
    // them — the panel does not take that on trust, because a plan
    // drawn twice would show the operator two different things.
    const data = withoutFrameworkFixes(snapshot);
    // The strip first: the numbers the operator reads come out of the
    // read model's own fleet block, and the control that follows them
    // is drawn after.
    renderFleetStrip(data.fleet);
    renderSchedulerCapacity(data);
    // The panel's one list: every plan the read model knows about,
    // drawn from the read model's own rows — one row per plan, and
    // every row carries the four things a folded card shows.
    renderSchedulerCards(data);
    // The waiting list: what the operator is waiting for — one row per
    // wait, with the question and the time left on it, and the three
    // operations the operator may carry out on it.
    renderSchedulerWaiting(data);
    // The lane's own column, drawn from the snapshot as it came in.
    renderFrameworkFixes(snapshot);
    // The review queue is part of the same read model: what is waiting
    // for the operator's answer is answered by the same document that
    // answers what is running.
    renderReviewQueue(data.review_queue);
    // The cards are written folded; the one the operator opened is
    // re-opened here, so a repaint does not close it under the
    // operator's eyes.
    schedulerRestoreExpandedCard();
}

// --- The framework-fix lane's own column ---

/** The badge's word for one entry of the lane's column.

    The words are the **server's**: the read model hands the state and
    its label down together (``display_state`` and ``display_label``),
    so the panel writes down the word it is given instead of making one
    up.  The page keeps no table of its own — a second table is a
    second answer to the same question, and the phase labels already
    live in one place on the server (``plan_state.PHASE_LABELS``).

    A row that carries no label reads 「未知阶段」 — the server's own
    fallback word.  What the badge must never show is the **raw token**:
    a state outside the closed set (a repair plan's own phase, say)
    is a word the operator cannot read, and it belongs in the badge's
    CSS class, where it is a colour bucket and not text. */
function frameworkFixBadgeLabel(entry) {
    const label = entry && entry.display_label
        ? String(entry.display_label).trim()
        : "";
    if (label) return label;
    return "未知阶段";
}

/** The entries the operator has dismissed in this session.

    The server records a dismissal in the plan's own block and in the
    append-only audit chain — but the read model does not take the
    entry out of the partition yet, so the panel's five-second poll
    would put it straight back and the 忽略 button would undo itself,
    once every five seconds, for as long as the operator sat there.

    So the panel keeps its own answer for the session it is in: an
    entry the operator dismissed is not drawn again.  This hides the
    entry from the operator who dismissed it and from nobody else —
    the server still answers for everything else, and the entry is
    still the server's to name. */
const dismissedFrameworkFixPlanIds = new Set();

/** The lane's own plan ids — the plans that belong to its column and
    to no other one.

    The ids come out of the read model's own partition, so the panel
    and the server agree on which plans are the lane's. */
function frameworkFixPlanIds(snapshot) {
    const rows = snapshot && Array.isArray(snapshot.framework_fixes)
        ? snapshot.framework_fixes
        : [];
    const ids = new Set();
    rows.forEach((row) => {
        const planId = row && row.plan_id ? String(row.plan_id) : "";
        if (planId) ids.add(planId);
    });
    return ids;
}

/** The snapshot without the lane's own plans.

    The four ordinary lists are filtered here, so a plan that arrives
    in both columns is drawn in the lane's column only.  A snapshot
    that names no lane plans is handed back untouched. */
function withoutFrameworkFixes(snapshot) {
    const data = snapshot && typeof snapshot === "object" ? snapshot : {};
    const ids = frameworkFixPlanIds(data);
    if (!ids.size) return data;
    const filtered = { ...data };
    ["queue", "running", "waiting", "parked", "plans"].forEach((key) => {
        const rows = Array.isArray(data[key]) ? data[key] : [];
        filtered[key] = rows.filter((row) => {
            const planId = row && row.plan_id ? String(row.plan_id) : "";
            return !ids.has(planId);
        });
    });
    return filtered;
}

/** The pull request's address, if it is one a link may point at.

    The address comes from the server, and escaping it is not enough:
    ``escapeHtml`` makes a string safe to put **in** the markup, not
    safe to point a link **at**.  A ``javascript:`` address survives
    escaping unchanged, so the scheme is checked here and an address
    that is not an HTTP(S) one counts as no address at all — the entry
    then draws no link, exactly as it does when the repair has no pull
    request yet. */
function frameworkFixPullRequestUrl(value) {
    const url = value == null ? "" : String(value).trim();
    if (!url) return "";
    if (!/^https?:\/\//i.test(url)) return "";
    return url;
}

/** The lane's own column, drawn from the read model's partition.

    The column is **hidden while it is empty**: an empty column takes
    no room on the panel, so a scheduler with no repair plans looks
    exactly as it did before the lane existed.

    Each entry carries the plan's own id, the badge that says which
    state the entry is in, and the one operation the operator has on
    it — 忽略, which asks first and writes only after the answer.

    It also carries the two facts the read model already sends and
    that the operator cannot do without: **which round** of which plan
    failed (a plan that fails three times produces three repair plans
    that look identical otherwise), and the **pull request** that
    carries the fix — the fix is not on the branch the operator is
    looking at, and the pull request's address is the only place it can
    be read.  Both are optional: an entry that names neither draws
    neither, and a missing field must not reach the panel as
    ``undefined``. */
function renderFrameworkFixes(snapshot) {
    const panel = $("#framework-fix-panel");
    const list = $("#framework-fix-list");
    if (!panel || !list) return;

    const rows = (snapshot && Array.isArray(snapshot.framework_fixes)
        ? snapshot.framework_fixes
        : []).filter((row) => {
            // An entry the operator dismissed is not drawn again: the
            // read model still names it, and the poll would otherwise
            // put it straight back.
            const planId = row && row.plan_id ? String(row.plan_id) : "";
            return !dismissedFrameworkFixPlanIds.has(planId);
        });

    if (!rows.length) {
        list.innerHTML = "";
        panel.classList.add("hidden");
        return;
    }

    panel.classList.remove("hidden");
    list.innerHTML = rows.map((row) => {
        const item = row || {};
        const planId = item.plan_id ? String(item.plan_id) : "";
        const state = item.display_state ? String(item.display_state) : "";
        const badge = state ? escapeHtml(state) : "unknown";
        const summary = item.signature_summary
            ? String(item.signature_summary)
            : "";
        const blocked = Number(item.attach_blocked_count || 0);
        const source = item.source && item.source.plan_id
            ? String(item.source.plan_id)
            : "";
        // The round the failure came from.  It is optional: a row that
        // names no round (or a round of zero) says only which plan
        // failed, and never says "undefined" or "NaN".
        const round = Number(item.source && item.source.round);
        const roundLabel = Number.isFinite(round) && round > 0
            ? `第 ${round} 轮`
            : "";
        const sourceLabel = source
            ? `来自 ${source}${roundLabel ? ` ${roundLabel}` : ""}`
            : roundLabel;
        const prUrl = frameworkFixPullRequestUrl(item.pr_url);
        return `
            <div class="ff-entry" data-plan-id="${escapeHtml(planId)}">
                <span class="ff-plan-id">${escapeHtml(planId)}</span>
                <span class="ff-badge ${badge}">${escapeHtml(frameworkFixBadgeLabel(item))}</span>
                ${summary ? `<span class="ff-summary">${escapeHtml(summary)}</span>` : ""}
                ${sourceLabel ? `<span class="ff-source">${escapeHtml(sourceLabel)}</span>` : ""}
                ${prUrl ? `<a class="ff-pr-link" href="${escapeHtml(prUrl)}" target="_blank" rel="noopener noreferrer">PR</a>` : ""}
                ${blocked ? `<span class="ff-blocked">阻塞 ${escapeHtml(blocked)}</span>` : ""}
                <button class="ff-dismiss" type="button" data-plan-id="${escapeHtml(planId)}">忽略</button>
            </div>`;
    }).join("");
}

/** What the panel says after a dismissal was refused.

    The refusal is the backend's own answer — the repair is still
    running, or its pull request still holds the repository's merge
    slot — and the operator has to be able to read it. */
function frameworkFixNotice(text, level) {
    const notice = $("#framework-fix-notice");
    if (!notice) return;
    notice.textContent = String(text || "");
    notice.classList.remove("hidden");
    notice.classList.toggle("framework-fix-notice-error", level === "error");
    notice.classList.toggle("framework-fix-notice-ok", level !== "error");
}

/** Take a dismissed entry off the panel.

    The entry is gone because the server dismissed it, not because the
    panel decided so: this only runs after the server has answered
    that the dismissal was written. */
function frameworkFixRemoveEntry(planId) {
    const list = $("#framework-fix-list");
    if (!list) return;
    const id = String(planId || "");
    list.querySelectorAll(".ff-entry").forEach((entry) => {
        if (String(entry.dataset.planId || "") === id) {
            entry.remove();
        }
    });
    if (!list.querySelector(".ff-entry")) {
        const panel = $("#framework-fix-panel");
        if (panel) panel.classList.add("hidden");
    }
}

/** Ask the operator to confirm a dismissal — and to say why.

    The server refuses a dismissal nobody can explain, so the reason is
    asked for here rather than typed into a box afterwards.  Cancelling
    resolves ``null``, and the caller writes nothing at all: the
    endpoint is not called.

    Returns a promise of the answer — an object carrying the plan id
    and the reason — or ``null`` when the operator cancelled. */
function confirmFrameworkFixDismiss(planId) {
    return new Promise((resolve) => {
        const layer = $("#framework-fix-confirm");
        if (!layer) {
            resolve(null);
            return;
        }
        const input = $("#framework-fix-reason");
        const error = $("#framework-fix-confirm-error");
        const text = $("#framework-fix-confirm-text");
        const ok = $("#framework-fix-confirm-ok");
        const cancel = $("#framework-fix-confirm-cancel");
        const id = String(planId || "");

        if (input) input.value = "";
        if (error) {
            error.textContent = "";
            error.classList.add("hidden");
        }
        if (text) {
            text.textContent = `计划 ${id} 的框架修复条目将被忽略。`;
        }
        layer.classList.remove("hidden");
        if (input) input.focus();

        const close = (answer) => {
            layer.classList.add("hidden");
            if (ok) ok.removeEventListener("click", onOk);
            if (cancel) cancel.removeEventListener("click", onCancel);
            document.removeEventListener("keydown", onKey);
            resolve(answer);
        };
        const onOk = () => {
            const reason = input ? String(input.value || "").trim() : "";
            if (!reason) {
                if (error) {
                    error.textContent = "忽略原因必填 —— 一次没人能解释的忽略不是忽略。";
                    error.classList.remove("hidden");
                }
                return;
            }
            close({ planId: id, reason });
        };
        const onCancel = () => close(null);
        const onKey = (event) => {
            if (event && event.key === "Escape") onCancel();
        };

        if (ok) ok.addEventListener("click", onOk);
        if (cancel) cancel.addEventListener("click", onCancel);
        document.addEventListener("keydown", onKey);
    });
}

/** Write the dismissal — the only place the endpoint is called.

    The 409 is the answer that matters: the defect is still being
    repaired, or the repair's pull request still holds the
    repository's merge slot.  Nothing was dismissed in that case, so
    the entry stays exactly where it was and the reason is shown
    instead. */
async function dismissFrameworkFix(planId, reason) {
    const id = String(planId || "");
    try {
        await api(`/plan/${encodeURIComponent(id)}/framework-fix/dismiss`, {
            method: "POST",
            body: JSON.stringify({ reason: String(reason || "") }),
        });
    } catch (err) {
        const status = err && err.status ? Number(err.status) : 0;
        if (status === 409) {
            frameworkFixNotice(
                "这条修复仍在进行中，或它的 PR 仍占用着合并槽 —— 现在不能忽略。",
                "error",
            );
            return false;
        }
        const message = err && err.message ? String(err.message) : "未知错误";
        frameworkFixNotice(`忽略失败：${message}`, "error");
        return false;
    }
    dismissedFrameworkFixPlanIds.add(id);
    frameworkFixRemoveEntry(id);
    frameworkFixNotice(`已忽略计划 ${id} 的框架修复条目。`, "ok");
    return true;
}

/** The 忽略 button's own path: ask, then write.

    The two are two functions on purpose.  The question is asked
    first, and an empty answer — a cancelled confirmation — writes
    nothing: the endpoint is not called at all. */
async function frameworkFixDismissClick(planId) {
    const answer = await confirmFrameworkFixDismiss(planId);
    if (!answer) return;
    await dismissFrameworkFix(answer.planId, answer.reason);
}

/** One listener for every 忽略 button: the entries are drawn by the
    renderer, so they are bound by delegation rather than one by one. */
function bindFrameworkFixActions() {
    const panel = $("#framework-fix-panel");
    if (!panel) return;
    panel.addEventListener("click", (event) => {
        const target = event.target;
        const button = target && target.closest ? target.closest(".ff-dismiss") : null;
        if (!button) return;
        event.preventDefault();
        frameworkFixDismissClick(button.dataset.planId);
    });
}

/** The failure each read last had, filed under the read that had it.

    Two failures are the same failure when they come from the same read
    and carry the same message.  The poll runs every five seconds, so a
    backend that is down would otherwise write the same line every five
    seconds for as long as the operator sat there watching.

    The read is part of the key, and that is deliberate.  Every read
    goes through the same api() wrapper, so a backend that is down
    makes them all fail with the very same message — and they are
    still separate failures, because separate reads are broken.  A
    marker shared by every read cannot tell them apart: the second
    read that fails with the same message is swallowed by the first
    one's marker, and the console shows one line for two broken reads.

    Because the key is the read, a read that succeeds again forgets
    only its own failure.  Another read may still be failing with the
    same message, and that failure must not be written a second time
    on the next tick.

    The marker is only about the console.  The last good frame on
    screen is kept by the quiet reads themselves: they simply do not
    paint over it. */
const _schedulerPollErrors = {};

/** The key a failure is filed under when it does not say which read it
    came from.  It is a key of the same map, so a failure that nobody
    attributes to a read never shares a memory with one that is. */
const _schedulerPollUnscoped = "unscoped";

/** Write a failed quiet read to the console — once per failure.

    The same read failing the same way is written once.  A different
    message is a different kind of failure and is written as well: the
    marker is a memory of the last failure of *this* read, not a mute
    that silences the console for ever.

    The marker is written before the line, so the tick that follows
    finds it and stays quiet. */
function schedulerLogPollError(err, source) {
    const message = err && err.message ? String(err.message) : String(err || "");
    if (!message) return;
    const key = source ? String(source) : _schedulerPollUnscoped;
    if (_schedulerPollErrors[key] === message) return;
    _schedulerPollErrors[key] = message;
    console.warn("scheduler refresh failed:", message);
}

/** The failure is gone: the read that failed succeeded again.

    Only that read's failure is forgotten.  A read that did not fail
    must not clear another read's failure, or the very next tick would
    write that failure a second time. */
function schedulerClearPollError(source) {
    const key = source ? String(source) : _schedulerPollUnscoped;
    delete _schedulerPollErrors[key];
}

/** The number the state reads are given.

    Two reads can be in flight at once — the poll's read and the read
    that follows a write — and they do not come back in the order they
    were started.  The read that comes back **last** is not the newest
    read: a read that was started before a write carries the snapshot
    from before that write, and painting it puts back the number the
    write has just moved past.

    So every read takes a number, and only the read with the newest
    number paints.  The counter is module-level because the reads are
    module-level: two reads that do not share one counter cannot be
    told apart. */
let schedulerStateSeq = 0;

/** Read the read model.  A scheduler that is not running answers an
    empty document, so there is nothing to catch here but a transport
    failure — and that one is shown rather than thrown away.

    A quiet read is the poll's read.  It keeps the last good frame
    instead of painting over it, and says what went wrong in the
    console rather than on the operator's screen.

    Only the newest read paints.  A read that a newer read has
    superseded returns without painting anything, so a snapshot taken
    before a write cannot undo that write. */
async function loadSchedulerState(options = {}) {
    // The number is taken before the read goes out: a read started
    // later is the newer one, and this read has to be able to say so
    // once the answer comes back.
    const seq = ++schedulerStateSeq;
    try {
        const snapshot = await api("/scheduler/state");
        // A newer read has been started since: this one carries the
        // older snapshot, and painting it would put back a number that
        // has already been applied.
        if (seq !== schedulerStateSeq) return null;
        renderScheduler(snapshot);
        // The read succeeded: the panel holds a frame now, and the
        // frame is from this moment.  A later failure keeps this frame
        // and says how old it is — so the moment is written down here
        // and not read off the clock later.
        _schedulerLastSuccessAt = new Date();
        if (options.quiet) schedulerClearPollError("state");
        // One read, one moment: the cards are drawn from the rows this
        // very read carried, so the phase on a card and the duration
        // beside it are two readings of the same instant.  A second
        // read would put another moment on the page — and this one
        // already carries every card.
        //
        // Everything base's panel used to read alongside this refresh
        // is answered by the very snapshot this function already has:
        //
        // * the parallel-agent count — the snapshot's own fleet block
        //   carries it, and renderFleetStrip() draws it into the same
        //   element base's own reader wrote to
        //   (``#scheduler-view-agent-count``);
        // * the plan list — the cards in it all come out of
        //   ``snapshot.plans``, and the one list draws them with the
        //   buttons their phase allows.  A plan that is over is not
        //   drawn at all.
        //
        // The finishing block reads its rows out of this very
        // document: the plans that are being finished are in no queue
        // and in no running line, so the engine's snapshot cannot name
        // them — the state document carries them under
        // ``finishing_plans``.  There is no second read here.
        //
        // It is fired and forgotten (see loadInBackground), so a
        // failure to draw it cannot take the panel down with it.
        loadInBackground(
            () => loadSchedulerFinishing(snapshot.finishing_plans),
            "scheduler finishing"
        );
        return snapshot;
    } catch (err) {
        if (options.quiet) {
            // The poll's read: the operator did not ask for it, so the
            // failure is a note in the console rather than an error
            // painted over a panel that is otherwise fine.
            schedulerLogPollError(err, "state");
        }
        // The panel says what happened, in the way that fits what it
        // holds: a frame to keep, or nothing to keep.  The poll's
        // failure says it the same way — it keeps the frame and adds a
        // banner, and it never throws the frame away.
        renderSchedulerErrorOrStale(err);
        return null;
    }
}

/** How often the scheduler view re-reads the read model.  Five seconds
    is short enough that a queued plan shows up while the operator is
    still looking at the panel, and long enough that the panel does not
    hammer the API. */
const SCHEDULER_POLL_MS = 5000;

/** The one timer that drives the panel's refreshes.  A single handle is
    what keeps a second visit from stacking a second timer on top of the
    first. */
let _schedulerPoller = null;

/** Is the scheduler view the one on screen?  A poll that runs while the
    operator is on another view refreshes a panel nobody is looking at,
    so it draws nothing. */
function schedulerViewVisible() {
    const view = $("#scheduler-view");
    return Boolean(view) && !view.classList.contains("hidden");
}

/** Is a refresh of the panel already on its way?

    A tick that takes longer than the poll period leaves the next tick
    with nothing to do but add another request — and the requests pile
    up.  On 2026-12-26 the read model took 40–70 seconds to rebuild on a
    loaded machine, so a tab that polls every five seconds had eight
    requests in flight at once, and six tabs had forty: the server's
    thread pool was full of requests that were all waiting for the same
    answer.

    So a tick that arrives while the last one is still running is
    **skipped** rather than stacked on top of it.  The tick that is
    running will paint when it lands, and the next tick after that
    reads again. */
let _schedulerRefreshInFlight = false;

/** Re-read the read model and redraw the panel.  This is a redraw and
    nothing else: the page is not reloaded, so the operator keeps the
    view they are in, and the loader that already exists is the one
    that does the reading.

    A hidden page reads nothing.  The guard is here rather than in the
    timer so that every caller is covered — the interval, the manual
    refresh and the refresh that happens when the tab comes back.

    **One tick at a time.**  A tick that arrives while the last one is
    still running is skipped: the panel is already being brought up to
    date, and a second read on top of it only adds a request that will
    land after the one in flight.  The flag is cleared in a ``finally``,
    so a tick that fails cannot leave the panel stuck on "one at a time".

    The poll reads quietly.  It is the one reader the operator did not
    ask a question, so a failure it hits is a note in the console
    rather than an error painted over a panel that is otherwise fine —
    and the panel keeps the frame it last drew.

    The open card rides on this tick.  It is a **second read of the
    same tick**, not a second timer: the read model says which plans
    run and which wait, and the open card says what the one plan the
    operator opened is doing right now.  A panel whose cards are all
    folded spends the read model alone; a panel with one card open
    spends one request more, and no more than that.

    The open card's status is read **before** the read model, so the
    answer is already in hand when the list is redrawn: the redraw
    replaces the cards, and the answer is written into the card the
    redraw made, in the same moment it is drawn.  An answer that came
    a round trip after the redraw would leave the open card empty long
    enough for the operator to see it blink, once every tick. */
async function refreshScheduler() {
    if (document.hidden || !schedulerViewVisible()) return;
    if (_schedulerRefreshInFlight) return;
    _schedulerRefreshInFlight = true;
    try {
        const detail = await refreshExpandedPlan();
        // The list is redrawn below, and the redraw replaces the cards
        // themselves — so the folds the operator opened are read here,
        // before the redraw, and handed to the write below.
        const folds = schedulerPlanFolds(detail && detail.planId);
        await loadSchedulerState({ quiet: true });
        schedulerWriteCardDetail(detail, folds);
    } finally {
        _schedulerRefreshInFlight = false;
    }
}

/** Start the panel's refresh timer.  The previous timer is cleared
    first, so entering the view twice cannot leave two of them running
    and double the request rate. */
function startSchedulerPolling() {
    stopSchedulerPolling();
    if (!schedulerViewVisible()) return;
    _schedulerPoller = setInterval(refreshScheduler, SCHEDULER_POLL_MS);
}

/** Stop the panel's refresh timer. */
function stopSchedulerPolling() {
    if (_schedulerPoller) {
        clearInterval(_schedulerPoller);
        _schedulerPoller = null;
    }
}

/** React to the page being hidden or shown.

    A hidden tab stops polling: nobody is looking at the panel, so the
    requests are pure load.  A tab that comes back refreshes at once —
    the operator should not have to wait out an interval to see the
    state they came back for — and then resumes the cadence.

    The scheduler view is checked as well as the page: coming back to
    the tab while another view is on screen starts nothing, because
    there is no panel on screen to keep current. */
function handleSchedulerVisibilityChange() {
    if (document.hidden) {
        stopSchedulerPolling();
        return;
    }
    if (!schedulerViewVisible()) return;
    refreshScheduler();
    startSchedulerPolling();
}

/** The Chinese sentence each outcome is shown as.  The server speaks in
    words like ``applied`` / ``blocked_by_capacity``; the panel speaks
    in sentences an operator can act on. */
const SCHEDULER_OUTCOME_TEXT = {
    applied: "已执行",
    started: "已启动（有空位）",
    blocked_by_capacity: "名额已满，排队等待",
    conflict: "动作与当前状态冲突",
    not_found: "计划不存在",
};

/** The short sentence the result box's first line carries.

    The outcome alone does not say what happened: ``applied`` is the
    answer to a promotion, to a pause and to a resume alike, and
    ``started`` is the answer both to a start into a free slot and to
    a start that had to take a slot away from somebody.  So the
    detail decides the sentence, and the outcome decides it only when
    the detail says nothing more.

    A pause that timed out is the one answer that is not in the
    command's own words: the command was carried out on the record and
    the worker is still working on it, so the plan is **stopping** —
    and that is what the panel says, at once, instead of the word
    "pending" that tells the operator nothing they can act on. */
function schedulerOutcomeText(result) {
    if (!result) return "";
    if (result.status === "stopping") return "停止中";
    const outcome = result.outcome ? String(result.outcome) : "";
    const detail = result.detail !== undefined && result.detail !== null
        ? String(result.detail)
        : "";
    if (outcome === "applied") {
        if (detail === "resumed") return "已恢复排队";
        if (detail.startsWith("promote_order:")) return "已提升顺序";
        if (detail === "verification_rerun") return "已提交重跑验证";
        if (detail === "archived") return "已归档";
        if (detail === "paused" || detail === "stopping" || detail === "idle") {
            return "已暂停";
        }
        return SCHEDULER_OUTCOME_TEXT.applied;
    }
    if (outcome === "started") {
        if (detail.startsWith("evicted:")) return "已启动（抢占了名额）";
        return SCHEDULER_OUTCOME_TEXT.started;
    }
    return SCHEDULER_OUTCOME_TEXT[outcome] ?? outcome;
}

/** What a command did, in the command's own words.

    The outcome line carries the short sentence and the detail line the
    long one; both are the panel's own words, so a server token never
    reaches the operator.  A pause that timed out is answered 「停止中」
    — see ``schedulerOutcomeText``. */
function renderSchedulerOutcome(result) {
    schedulerSetText("#scheduler-action-outcome", schedulerOutcomeText(result));
    schedulerSetText("#scheduler-action-detail", schedulerDetailText(result));
    const box = $("#scheduler-action-result");
    if (box) box.classList.remove("error");
    schedulerToggle($("#scheduler-action-result"), true);
}

/** The long sentence the result box's second line carries: what the
    command did to the queue, in the operator's terms.

    The server's detail is a token; the panel shows the sentence that
    token stands for.  A detail the panel does not know is shown as
    it is — a word nobody has translated yet is still information, and
    an empty line would not be. */
function schedulerDetailText(result) {
    if (!result) return "";
    const outcome = result.outcome ? String(result.outcome) : "";
    const raw = result.detail;
    if (outcome === "not_found") return "调度器里没有这个计划。";
    if (raw === undefined || raw === null) return "";
    if (typeof raw === "object") {
        try {
            return JSON.stringify(raw);
        } catch {
            return "";
        }
    }
    const detail = String(raw);
    if (outcome === "conflict") {
        return `该动作不适用于计划当前状态（${detail}）。`;
    }
    if (detail === "resumed") {
        return "已回到队首等待名额；未抢占任何正在运行的计划。";
    }
    if (detail.startsWith("promote_order:")) {
        const position = detail.slice("promote_order:".length).trim();
        return `队列位置已提升到第 ${position} 位。`;
    }
    if (detail === "verification_rerun") {
        return "已重绕轮次并提交验证启动。";
    }
    if (detail === "archived") {
        return "计划已归档：它不再出现在侧栏和调度页。";
    }
    if (detail === "paused" || detail === "stopping" || detail === "idle") {
        return "计划已停止，名额已释放。";
    }
    if (detail === "slot_free") {
        return "当前有空位，下一轮调度即开始。";
    }
    if (detail.startsWith("evicted:")) {
        const victim = detail.slice("evicted:".length).trim();
        return `名额已满，已抢占 ${victim} 并让它排回队列；本计划排到队首。`;
    }
    if (detail === "no_eligible_victim") {
        return "所有在跑计划都在保护期内，无法抢占；已排在队首等待。";
    }
    if (detail.startsWith("eviction_incomplete:")) {
        const victim = detail.slice("eviction_incomplete:".length).trim();
        return `${victim} 尚未停下来，名额还没腾出；已排在队首等待。`;
    }
    return detail;
}

function renderSchedulerError(err) {
    const message = err && err.message ? String(err.message) : "调度请求失败";
    schedulerSetText("#scheduler-action-outcome", "");
    schedulerSetText("#scheduler-action-detail", message);
    const box = $("#scheduler-action-result");
    if (box) box.classList.add("error");
    schedulerToggle($("#scheduler-action-result"), true);
}

/** An action has been carried out: show what it did and read the read
    model again, so the panel shows the state the command produced.

    A pause that timed out is the one answer that does **not** wait:
    the command is on the record, the worker is still carrying it out,
    and the answer says ``stopping``.  The read model is therefore
    refreshed in the background — the page must not block on a
    scheduler that is busy, because that wait is what made the whole
    page hang on a single click.

    The refresh goes through ``loadInBackground`` and not through a
    bare call: a load nobody holds is a rejection nobody catches, and
    an uncaught rejection is a page-level failure.  It is the **same**
    entry point either way — ``loadSchedulerState``, with the sequence
    guard that keeps two reads from painting over each other. */
async function schedulerActionDone(result) {
    renderSchedulerOutcome(result);
    if (result && result.status === "stopping") {
        loadInBackground(loadSchedulerState, "scheduler state");
        return;
    }
    await loadSchedulerState();
}

/** The four actions.  Each one is a command, and each one goes through
    api() — which is what carries the request guard's X-PDT-Request
    header. */
async function schedulerPromote(planId) {
    try {
        const result = await api(`/plan/${encodeURIComponent(planId)}/scheduler/promote`, { method: "POST" });
        await schedulerActionDone(result);
        return result;
    } catch (err) {
        renderSchedulerError(err);
        throw err;
    }
}

async function schedulerPause(planId) {
    try {
        const result = await api(`/plan/${encodeURIComponent(planId)}/scheduler/pause`, { method: "POST" });
        await schedulerActionDone(result);
        return result;
    } catch (err) {
        renderSchedulerError(err);
        throw err;
    }
}

async function schedulerResume(planId) {
    try {
        const result = await api(`/plan/${encodeURIComponent(planId)}/scheduler/resume`, { method: "POST" });
        await schedulerActionDone(result);
        return result;
    } catch (err) {
        renderSchedulerError(err);
        throw err;
    }
}

async function schedulerStart(planId) {
    try {
        const result = await api(`/plan/${encodeURIComponent(planId)}/scheduler/start`, { method: "POST" });
        await schedulerActionDone(result);
        return result;
    } catch (err) {
        renderSchedulerError(err);
        throw err;
    }
}

/** Run the verification round of a plan again.

    Two commands, in this order.  The first rewinds the round counter
    (the plan's budget is untouched — only the counter moves back), so
    the batch may run again; the second begins the round.  Without the
    first there are no rounds left to run, and the second would be a
    no-op.

    These are *verification* commands, not scheduler commands: a re-run
    does not put the plan back in the queue.  That is the other button.

    The body is JSON.stringify({}) and not {} because api() spreads
    its options straight into fetch() and serialises nothing itself —
    a plain object would reach the server as "[object Object]" and be
    rejected. */
async function schedulerRerunVerification(planId) {
    try {
        await api(`/verification/${encodeURIComponent(planId)}/reset_rounds`, {
            method: "POST",
            body: JSON.stringify({}),
        });
        await api(`/verification/${encodeURIComponent(planId)}/start`, {
            method: "POST",
            body: JSON.stringify({}),
        });
        await schedulerActionDone({ outcome: "applied", detail: "verification_rerun" });
    } catch (err) {
        renderSchedulerError(err);
        throw err;
    }
}

/** Put a plan away from the scheduler page.

    The command is the plan's own state endpoint with the ``archived``
    phase — the same command the plan's own action bar carries, so a
    plan that needs attention can be put away from either side.

    The operator is asked to confirm first: the plan disappears from
    the listing, and the button that undoes it is not next to this
    one.

    The body is JSON.stringify({...}) and not {...} because api()
    spreads its options straight into fetch() and serialises nothing
    itself — a plain object would reach the server as "[object
    Object]" and be rejected. */
async function schedulerArchive(planId) {
    if (!planId) return;
    if (!confirm(`确定归档计划 ${planId} 吗？归档后它会从列表中消失。`)) {
        return;
    }
    try {
        await api(`/plan/${encodeURIComponent(planId)}/state`, {
            method: "POST",
            body: JSON.stringify({ current_phase: "archived" }),
        });
    } catch (err) {
        renderSchedulerError(err);
        return;
    }
    await schedulerActionDone({ outcome: "applied", detail: "archived" });
}

/** Take one finished plan off the scheduler page.

    The clear is the plan's own **dismissal** and nothing else: the
    server writes one record and stamps no phase, so the plan's
    history — that it completed, what it produced, when — stays exactly
    where it was.  The card goes; the plan does not.

    There is no undo.  The button is the whole of it, so the command is
    asked for directly and the panel is refreshed afterwards — the card
    list is part of the read model, and the read model is what says
    which cards are on the page. */
async function schedulerClear(planId) {
    if (!planId) return;
    try {
        await api(`/scheduler/plan/${encodeURIComponent(planId)}/clear`, {
            method: "POST",
            body: JSON.stringify({}),
        });
    } catch (err) {
        renderSchedulerError(err);
        return;
    }
    await schedulerActionDone({ outcome: "applied", detail: "cleared" });
}


/** Push a wait's deadline out.

    The command is the scheduler's own wait endpoint — the panel does
    not write a deadline itself, and it does not read one back: the
    read model is the only source of "how much time is left". */
async function schedulerExtendWait(planId, itemId) {
    try {
        const result = await api(
            `/scheduler/${encodeURIComponent(planId)}/waits/${encodeURIComponent(itemId)}/extend`,
            {
                method: "POST",
                body: JSON.stringify({ seconds: SCHEDULER_WAIT_EXTEND_SECONDS }),
            },
        );
        await schedulerActionDone({ outcome: "applied", detail: result });
        return result;
    } catch (err) {
        renderSchedulerError(err);
        throw err;
    }
}

/** Terminate a wait.

    A terminated wait is final: it is never expired, and a late
    answer to it is refused.  So the command is a command, and its
    answer says what it did — not that it was accepted. */
async function schedulerTerminateWait(planId, itemId) {
    try {
        const result = await api(
            `/scheduler/${encodeURIComponent(planId)}/waits/${encodeURIComponent(itemId)}/terminate`,
            {
                method: "POST",
                body: JSON.stringify({}),
            },
        );
        await schedulerActionDone({ outcome: "applied", detail: result });
        return result;
    } catch (err) {
        renderSchedulerError(err);
        throw err;
    }
}

/** The HITL decision a wait is answered through.

    The waiting row carries the wait's ``item_id``; the HITL decision
    row carries that very id in its ``task_id`` — the finishing stage
    writes its question into the **existing** HITL table rather than
    growing a second one.  So the panel finds the decision by that id
    and answers it: it never guesses a decision id, and the plan in
    the path keeps the answer inside the plan it belongs to. */
async function schedulerWaitDecisionId(planId, itemId) {
    const decisions = await api(
        `/hitl/${encodeURIComponent(planId)}/decisions?status=pending`,
    );
    const rows = Array.isArray(decisions) ? decisions : [];
    const match = rows.find(
        (decision) => decision && String(decision.task_id || "") === String(itemId),
    );
    return match ? String(match.decision_id || "") : "";
}

/** Answer a human wait through the existing HITL path.

    The answer is the operator's own text.  The HITL route stores the
    option as it was given — which of the offered options it is is
    not the route's business to decide — so what is typed here is
    what is written down.

    ``decisionIdHint`` is the decision id the waiting row already
    carries.  A failure review row's ``item_id`` **is** that id, so
    the answer goes straight to it; a row whose id is not a decision
    id passes no hint and the decision is looked up as before. */
async function schedulerAnswerWait(planId, itemId, option, decisionIdHint) {
    try {
        const decisionId = decisionIdHint || await schedulerWaitDecisionId(planId, itemId);
        if (!decisionId) {
            throw new Error("该等待没有可回答的人工决策");
        }
        const result = await api(
            `/hitl/${encodeURIComponent(planId)}/decisions/${encodeURIComponent(decisionId)}/answer`,
            {
                method: "POST",
                body: JSON.stringify({ option: option }),
            },
        );
        await schedulerActionDone({ outcome: "applied", detail: result });
        return result;
    } catch (err) {
        renderSchedulerError(err);
        throw err;
    }
}

/** The answer the operator typed into one waiting row.

    The answer is looked for in the row the button belongs to: the
    same plan and the same item can be drawn twice — once in the
    waiting table and once on a finishing card — and the answer
    belongs to the row the operator typed it in. */
function schedulerWaitingAnswerText(planId, itemId, scope) {
    const inputs = scope
        ? Array.from(scope.querySelectorAll(".scheduler-waiting-answer"))
        : Array.from($$(".scheduler-waiting-answer"));
    const match = inputs.find(
        (input) => input.dataset.plan === planId && input.dataset.item === itemId,
    );
    return match ? String(match.value || "").trim() : "";
}

/** Carry out the action a button asks for.

    ``scope`` is the row the button is in: the answer is read out of
    that row, not out of the first row that happens to carry the same
    plan and item.  ``button`` is the button that was pressed.  The
    answer action needs the decision id the waiting row carried on
    that button, so the button comes along instead of a fifth string
    the caller would have to read out of it. */
async function schedulerRunAction(action, planId, itemId, scope, button) {
    try {
        if (action === "promote") {
            await schedulerPromote(planId);
        } else if (action === "pause") {
            await schedulerPause(planId);
        } else if (action === "resume") {
            await schedulerResume(planId);
        } else if (action === "start") {
            await schedulerStart(planId);
        } else if (action === "rerun-verification") {
            await schedulerRerunVerification(planId);
        } else if (action === "archive") {
            await schedulerArchive(planId);
        } else if (action === "clear") {
            await schedulerClear(planId);
        } else if (action === "extend") {
            await schedulerExtendWait(planId, itemId);
        } else if (action === "terminate") {
            await schedulerTerminateWait(planId, itemId);
        } else if (action === "answer") {
            const option = schedulerWaitingAnswerText(planId, itemId, scope);
            if (!option) {
                renderSchedulerError(new Error("请先填写回答内容"));
                return;
            }
            // The clicked button carries the decision id the waiting
            // row put on it — a failure review row's id **is** the
            // decision's id.  An ordinary row carries none, and the
            // answer path looks the decision up by itself.
            const decisionIdHint = button && button.dataset ? button.dataset.decision || "" : "";
            await schedulerAnswerWait(planId, itemId, option, decisionIdHint);
        }
    } catch {
        // The failure is already on screen in the action-result box.
    }
}

/** One listener for every action button: the buttons are drawn by the
    renderers, so they are bound by delegation rather than one by one. */
function bindSchedulerActions() {
    const root = $("#scheduler-view");
    if (!root) return;
    root.addEventListener("click", (event) => {
        const target = event.target;
        const button = target && target.closest ? target.closest(".scheduler-action") : null;
        if (!button) return;
        event.preventDefault();
        // The row the button is in: the answer is read out of that
        // row, not out of the first row that happens to carry the same
        // plan and item.
        const scope = button.closest("tr") || button.closest(".scheduler-finishing-wait");
        schedulerRunAction(
            button.dataset.action,
            button.dataset.plan,
            button.dataset.item,
            scope,
            button,
        );
    });
}

/** One listener for every card header: the cards are drawn by the
    renderers, so they are bound by delegation rather than one by one.

    The header is the card's own click target — the action buttons sit
    beside it, not inside it, so a click on one of them is not a click
    on the card. */
function bindSchedulerCards() {
    const root = $("#scheduler-view");
    if (!root) return;
    root.addEventListener("click", (event) => {
        const target = event.target;
        if (!target || !target.closest) return;
        const header = target.closest(".scheduler-plan-header");
        if (!header) return;
        event.preventDefault();
        togglePlanCard(header.dataset.schedulerToggle);
    });
}

/** One listener for the review queue: a row that names no link is
    clicked to go to the plan it is about.

    The navigation is the one the plan list uses — a second way of
    opening a plan would be a second thing to keep in step with the
    first.  A row that carries a link is that link, and the browser
    takes the operator to the pull request. */
function bindSchedulerReviewQueue() {
    const root = $("#scheduler-review-queue");
    if (!root) return;
    root.addEventListener("click", (event) => {
        const target = event.target;
        if (!target || !target.closest) return;
        const row = target.closest("[data-review-plan]");
        if (!row) return;
        // A row that carries a link is that link.
        if (row.getAttribute("href")) return;
        const planId = row.getAttribute("data-review-plan");
        if (!planId) return;
        event.preventDefault();
        loadInBackground(() => resumePlan(planId), "review queue");
    });
}

// --- Event Bindings ---

/** Start a new plan: the interview, from the beginning.

    It is the sidebar's 「+」 and the scheduler's empty state's
    「新建计划」 — the same action in two places, so it is one
    function and the two buttons cannot drift apart. */
function startNewPlan() {
    currentPlanId = null;
    interviewStarted = false;
    renderSteps(false, false);
    setStep("interview");
    show("interview-view");
    updateSidebarActiveItem(null);
    $("#interview-chat").innerHTML = `
        <div class="chat-msg system">
            <div class="msg-label">Interviewer</div>
            请描述你的需求（一句话即可）
        </div>`;
    $("#interview-complete-bar").classList.add("hidden");
    $(".input-area").classList.remove("hidden");
    $("#interview-input").focus();
}

/** The phases whose plan may not be archived at all.

    ``completed`` says the work really finished, and archiving it would
    erase the very fact the phase carries — the server refuses the
    write for the same reason, so the button is not offered there.

    These are the machine's own words, and what a phase is *called* is
    the server's table (``backend/plan_state.PHASE_LABELS``): the page
    keeps no second one, and a list of machine values is not a table of
    labels. */
const PLAN_ARCHIVE_DISABLED_PHASES = ["completed"];

/** The phases whose plan is still doing something.

    A plan that is executing, waiting for provider capacity or in the
    middle of a verification round is not finished with anything, and
    putting it away now would hide work that is still going on.  The
    button is there — the operator has to be able to ask — and pressing
    it says why nothing happened.

    This is a phase→**command** mapping, the same kind of thing the
    scheduler's action matrix is: it says which command the page may
    offer for a plan in a given phase, not which plans are visible.
    Which plans are drawn is the server's answer. */
const PLAN_ARCHIVE_RUNNING_PHASES = [
    "executing",
    "waiting_for_quota",
    "verification",
    "verification_running",
    "verification_repairing",
    "verification_rerunning",
    "verify_first_pass",
    "verify_recheck",
    "verification_plan_review",
    "verification_failed",
    "blocked_on_framework_fix",
    "user_stopping",
    "post_processing",
];

/** Put the plan that is open away.

    The command is the plan's own state endpoint with the ``archived``
    phase: the server accepts it from every phase except ``completed``,
    and the plan is gone from the listing afterwards.

    Three refusals, and each of them says so:

    * a plan that is done cannot be archived at all;
    * a plan that is still working cannot be archived while it is
      working;
    * a plan that is not open is not archived either — the bar is not
      on screen, and the function says so rather than guessing which
      plan was meant.

    The operator is asked to confirm: archiving takes the plan out of
    the listing, and there is no undo button next to this one. */
async function archiveCurrentPlan() {
    if (!currentPlanId) return;

    const phase =
        currentPlanState && currentPlanState.current_phase
            ? String(currentPlanState.current_phase)
            : "";

    if (PLAN_ARCHIVE_DISABLED_PHASES.includes(phase)) {
        alert("这个计划已经做完了，不能归档。");
        return;
    }

    if (PLAN_ARCHIVE_RUNNING_PHASES.includes(phase)) {
        alert("这个计划还在进行中，不能归档。");
        return;
    }

    if (!confirm(`确定归档计划 ${currentPlanId} 吗？归档后它会从侧栏消失。`)) {
        return;
    }

    try {
        await api(`/plan/${encodeURIComponent(currentPlanId)}/state`, {
            method: "POST",
            body: JSON.stringify({ current_phase: "archived" }),
        });
    } catch (err) {
        const reason = err && err.message ? err.message : "未知错误";
        alert(`归档失败：${reason}`);
        return;
    }

    goHome();
    // goHome() reads the plan list and the scheduler state, but not
    // the sidebar: the plan that was just archived is still on the
    // list until the list is read again.
    loadInBackground(loadSidebar, "sidebar");
}

function goHome() {
    currentPlanId = null;
    currentPlanState = null;
    interviewStarted = false;
    renderSteps(false, false);
    setStep("interview");
    // Leaving the scheduler view ends the pick the operator never
    // applied: the control goes back to the number the server last
    // reported, so what it shows is always what the scheduler runs
    // with.  Every way back to the plan list comes through here.
    schedulerClearCapacityDraft();
    show("plans-view");
    loadInBackground(loadPlans, "plans");
    loadInBackground(loadSchedulerState, "scheduler state");
    updateSidebarActiveItem(null);
    stopSchedulerPolling();
}

function init() {
    // Sidebar home button
    $("#btn-sidebar-home").addEventListener("click", goHome);

    // New plan button (now in sidebar) — and the empty state's way out
    // of it, which is the same action.
    safeBind("#btn-new-plan", "click", startNewPlan);
    safeBind("#scheduler-empty-new-plan", "click", startNewPlan);

    // The plan's own archive button.  It lives on the action bar that
    // every plan view shares, so it is bound once here.
    safeBind("#btn-archive-plan", "click", archiveCurrentPlan);

    // Send interview message
    $("#btn-send-interview").addEventListener("click", async () => {
        const input = $("#interview-input");
        const text = input.value.trim();
        if (!text) return;
        input.value = "";

        if (!interviewStarted && !currentPlanId) {
            interviewStarted = true;
            await startInterview(text);
        } else if (currentPlanId) {
            await continueInterview(text);
        }
    });

    $("#interview-input").addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey) {
            e.preventDefault();
            $("#btn-send-interview").click();
        }
    });

    // Interview complete: Generate PRD
    $("#btn-generate-prd").addEventListener("click", async () => {
        await generatePrd();
    });

    // Interview complete: back to plans
    $("#btn-to-home-from-interview").addEventListener("click", goHome);

    // Navigation: PRD
    $("#btn-back-interview").addEventListener("click", async () => {
        try {
            const interview = await api(`/interview/${currentPlanId}`);
            showInterview(currentPlanId, interview);
        } catch {
            showInterview(currentPlanId);
        }
    });
    $("#btn-to-review").addEventListener("click", () => {
        showReviewView(currentPlanId);
    });
    $("#btn-regen-prd").addEventListener("click", regenPrd);

    // Navigation: PRD Review
    $("#btn-back-prd").addEventListener("click", () => {
        showPrdView(currentPlanId);
    });
    $("#btn-regen-prd-in-review").addEventListener("click", regenPrd);
    $("#btn-accept-all-prd").addEventListener("click", () => {
        if (prdReviewController) prdReviewController.acceptAll();
    });
    $("#btn-to-arch-option").addEventListener("click", async () => {
        try {
            const reviewData = await api(`/review/${currentPlanId}/items`);
            const allReviewed = reviewData.items.every((i) => i.status !== "pending");
            const hasRejected = reviewData.items.some((i) => i.status === "rejected");
            if (!allReviewed) {
                alert("请先完成所有决策点的审阅");
                return;
            }
            if (hasRejected) {
                $("#prd-rejected-count").textContent = reviewData.items.filter((i) => i.status === "rejected").length;
                show("prd-refine-view");
                await refinePRD();
            } else {
                showArchOptionView(currentPlanId);
            }
        } catch {
            showArchOptionView(currentPlanId);
        }
    });

    // PRD Refinement done
    $("#btn-prd-refine-done").addEventListener("click", () => {
        showReviewView(currentPlanId);
    });

    // Architecture Option
    $("#btn-skip-arch").addEventListener("click", async () => {
        await api(`/plan/${currentPlanId}/state`, {
            method: "POST",
            body: JSON.stringify({ arch_enabled: false }),
        });
        await loadPlanState(currentPlanId);
        const problems = await checkAllReviewsComplete();
        if (problems.length > 0) {
            alert(`以下审阅还有未完成的项，请先完成审阅再生成任务：\n\n${problems.join("\n")}`);
            return;
        }
        showTasksView(currentPlanId);
    });
    $("#btn-enable-arch").addEventListener("click", async () => {
        await generateArch();
    });

    // Navigation: Architecture
    $("#btn-back-prd-from-arch").addEventListener("click", () => {
        showPrdView(currentPlanId);
    });
    $("#btn-to-arch-review").addEventListener("click", () => {
        showArchReviewView(currentPlanId);
    });
    $("#btn-regen-arch").addEventListener("click", regenArch);

    // Navigation: Architecture Review
    $("#btn-back-arch").addEventListener("click", () => {
        showArchView(currentPlanId);
    });
    $("#btn-regen-arch-in-review").addEventListener("click", regenArch);
    $("#btn-accept-all-arch").addEventListener("click", () => {
        if (archReviewController) archReviewController.acceptAll();
    });
    $("#btn-to-test-option").addEventListener("click", async () => {
        try {
            const reviewData = await api(`/arch/${currentPlanId}/review/items`);
            const allReviewed = reviewData.items.every((i) => i.status !== "pending");
            const hasRejected = reviewData.items.some((i) => i.status === "rejected");
            if (!allReviewed) {
                alert("请先完成所有架构决策点的审阅");
                return;
            }
            if (hasRejected) {
                $("#arch-rejected-count").textContent = reviewData.items.filter((i) => i.status === "rejected").length;
                show("arch-refine-view");
                await refineArch();
            } else {
                showTestOptionView(currentPlanId);
            }
        } catch {
            showTestOptionView(currentPlanId);
        }
    });

    // Architecture Refinement done
    $("#btn-arch-refine-done").addEventListener("click", () => {
        showArchReviewView(currentPlanId);
    });

    // Test Design Option
    $("#btn-skip-test").addEventListener("click", async () => {
        await api(`/plan/${currentPlanId}/state`, {
            method: "POST",
            body: JSON.stringify({ test_enabled: false }),
        });
        await loadPlanState(currentPlanId);
        const problems = await checkAllReviewsComplete();
        if (problems.length > 0) {
            alert(`以下审阅还有未完成的项，请先完成审阅再生成任务：\n\n${problems.join("\n")}`);
            return;
        }
        showTasksView(currentPlanId);
    });
    $("#btn-enable-test").addEventListener("click", async () => {
        await generateTestDesign();
    });

    // Navigation: Test Design
    $("#btn-back-arch-from-test").addEventListener("click", () => {
        showArchView(currentPlanId);
    });
    $("#btn-to-test-review").addEventListener("click", () => {
        showTestReviewView(currentPlanId);
    });
    $("#btn-regen-test").addEventListener("click", regenTestDesign);

    // Navigation: Test Review
    $("#btn-back-test").addEventListener("click", () => {
        showTestView(currentPlanId);
    });
    $("#btn-regen-test-in-review").addEventListener("click", regenTestDesign);
    $("#btn-accept-all-test").addEventListener("click", () => {
        if (testReviewController) testReviewController.acceptAll();
    });
    $("#btn-to-tasks-from-test").addEventListener("click", async () => {
        try {
            const reviewData = await api(`/test/${currentPlanId}/review/items`);
            const allReviewed = reviewData.items.every((i) => i.status !== "pending");
            const hasRejected = reviewData.items.some((i) => i.status === "rejected");
            if (!allReviewed) {
                alert("请先完成所有测试决策点的审阅");
                return;
            }
            if (hasRejected) {
                $("#test-rejected-count").textContent = reviewData.items.filter((i) => i.status === "rejected").length;
                show("test-refine-view");
                await refineTestDesign();
            } else {
                await generateTasks();
            }
        } catch {
            await generateTasks();
        }
    });

    // Test Refinement done
    $("#btn-test-refine-done").addEventListener("click", () => {
        showTestReviewView(currentPlanId);
    });

    // Execution
    safeBind("#btn-start-execution", "click", showExecutionPanel);
    safeBind("#btn-confirm-execute", "click", startExecution);
    safeBind("#project-dir-input", "keydown", (e) => {
        if (e.key === "Enter") startExecution();
    });
    safeBind("#btn-stop-execution", "click", stopExecution);
    safeBind("#btn-restart-execution", "click", () => {
        $("#execution-setup").classList.remove("hidden");
        $("#execution-controls").classList.add("hidden");
        $("#execution-logs").classList.add("hidden");
        $("#execution-logs").textContent = "";
        setExecBadge("not_started");
    });

    // Verification
    safeBind("#btn-start-verification", "click", startVerification);
    safeBind("#btn-stop-verification", "click", stopVerification);
    safeBind("#btn-execute-all-repairs", "click", executeAllRepairs);
    safeBind("#btn-custom-execute-repairs", "click", customExecuteRepairs);

    // Navigation: Tasks
    $("#btn-back-tasks").addEventListener("click", () => {
        if (currentPlanState && currentPlanState.flags.test_enabled) {
            showTestReviewView(currentPlanId);
        } else if (currentPlanState && currentPlanState.flags.arch_enabled) {
            showArchReviewView(currentPlanId);
        } else {
            showReviewView(currentPlanId);
        }
    });
    $("#btn-to-home").addEventListener("click", goHome);

    // Scheduler view
    safeBind("#btn-open-scheduler", "click", () => {
        show("scheduler-view");
        loadInBackground(() => loadSchedulerState(), "scheduler state");
        startSchedulerPolling();
    });
    safeBind("#btn-refresh-scheduler", "click", () => {
        // The manual refresh answers at once, and it answers both
        // questions the panel holds: the read model, and the open
        // card's own status.  The open card's read comes first, for the
        // same reason the tick's does — the answer has to be in hand
        // when the list is redrawn.  This is the tick's two steps: the
        // failure is painted onto the card instead of only logged.
        loadInBackground(async () => {
            const detail = await refreshExpandedPlan();
            // The list is redrawn below, and the redraw replaces the
            // cards — so the folds are read before it.
            const folds = schedulerPlanFolds(detail && detail.planId);
            await loadSchedulerState();
            schedulerWriteCardDetail(detail, folds);
        }, "scheduler state");
    });
    safeBind("#btn-scheduler-back-home", "click", goHome);
    // The error state's retry: the operator asks for another read.  A
    // read that succeeds takes the error off the screen and redraws
    // the panel — the failure is over, and a banner that outlived it
    // would be a lie of its own.
    safeBind("#scheduler-error-retry", "click", () => {
        loadInBackground(() => loadSchedulerState(), "scheduler state");
    });
    // The stale banner's retry: the same question, asked while the
    // panel still holds the frame it drew.  The frame stays on the
    // screen either way — a read that works redraws it, and a read
    // that fails leaves it and says so again.
    safeBind("#scheduler-stale-retry", "click", () => {
        loadInBackground(() => loadSchedulerState(), "scheduler state");
    });
    // The capacity knob: the picked number is written to the server,
    // and the reset puts the configured capacity back.
    // A pick that has not been applied yet is the operator's: the
    // mark tells renderSchedulerCapacity() to leave the control alone
    // when the five-second poll comes round, so the pick is not
    // silently wiped before 「应用」 is pressed.
    safeBind("#scheduler-capacity-select", "change", (e) => {
        const select = e.target;
        if (!select) return;
        // The pick is the operator's from here on.  The mark holds
        // it against the five-second poll; it lives until one of
        // three paths settles it — the pick is applied, the
        // configured capacity is put back, or the operator leaves
        // the view — and on each of them the control goes back to
        // the server's number.
        select.dataset.pending = "1";
    });
    safeBind("#scheduler-capacity-apply", "click", async () => {
        const select = $("#scheduler-capacity-select");
        const total = select ? Number(select.value) : NaN;
        if (!Number.isFinite(total)) return;
        try {
            await schedulerApplyCapacity(total);
        } catch {
            // The failure is already on screen in the action-result box.
        }
    });
    safeBind("#scheduler-capacity-reset", "click", async () => {
        try {
            await schedulerApplyCapacity(null);
        } catch {
            // The failure is already on screen in the action-result box.
        }
    });
    bindSchedulerActions();
    bindSchedulerCards();
    bindFrameworkFixActions();
    // The review queue: a row that names no link goes to the plan it
    // is about, through the plan list's own navigation.
    bindSchedulerReviewQueue();

    // Initial load.  None of these is waited for — they are fired and
    // forgotten, so each one carries its own rejection handler (see
    // loadInBackground): a refused read must not become an uncaught
    // exception on a page nobody is looking at yet.
    //
    // The **address** decides the first view: an address that names
    // the scheduler panel opens the panel, and every other address
    // opens the plan list, which owns no steps.  The switch is
    // `show()`, so the step indicator is hidden by the same call that
    // opens the view.
    //
    // The address is read **before** the first `show()`: `show()` puts
    // the address in step with the view it opens (see
    // `schedulerSyncUrl`), and a `show("plans-view")` would take the
    // scheduler hash off the address — so a deep link would be erased
    // before the page had a chance to read it, and the panel would
    // never come back on a refresh.
    const wantsScheduler = window.location.hash === SCHEDULER_HASH;
    show(wantsScheduler ? "scheduler-view" : "plans-view");
    renderSteps(false, false);
    loadInBackground(loadPlans, "plans");
    loadInBackground(loadSidebar, "sidebar");
    loadInBackground(loadSchedulerState, "scheduler state");

    // The sidebar keeps its own list current from here on: the poll
    // reads the plan list on a timer, and a hidden page polls nothing.
    startSidebarPolling();

    // The scheduler view is the one view with an address of its own,
    // so a refresh on it must come back to it.  The view is opened
    // above — before the first read is answered — so the panel is what
    // the operator sees.  The poll starts **after** the view is open:
    // a poll that starts while the panel is still hidden finds nothing
    // on screen and never runs at all.
    if (wantsScheduler) {
        startSchedulerPolling();
    }
}

document.addEventListener("DOMContentLoaded", init);

/** The address and the view on screen, in step.

    The scheduler view has an address of its own, so an address that
    names it opens it — and an address that stops naming it goes back
    to the plan list.

    The listener is on **hashchange** alone.  ``replaceState`` fires
    neither hashchange nor popstate, so writing the address from the
    view cannot start a loop; and the two branches below are the only
    places the view is changed from the address, so one change settles
    one change. */
function handleSchedulerHashChange() {
    const wantsScheduler = window.location.hash === SCHEDULER_HASH;
    const onScheduler = schedulerViewVisible();
    if (wantsScheduler && !onScheduler) {
        show("scheduler-view");
        loadInBackground(() => loadSchedulerState(), "scheduler state");
        startSchedulerPolling();
        return;
    }
    if (!wantsScheduler && onScheduler) {
        goHome();
    }
}

window.addEventListener("hashchange", handleSchedulerHashChange);

/** One event, two consumers.

    The scheduler panel and the sidebar both want to know that the page
    came back to the foreground.  They share this one registration
    instead of each adding a listener for the same event. */
function handleVisibilityChange() {
    handleSchedulerVisibilityChange();
    handleSidebarVisibilityChange();
}

// Registered here, at the top level of the module, and not inside
// init(): init() is re-callable, and a listener registered per call
// would run the handler once per registration — another refresh and
// another timer every time the tab is switched.
document.addEventListener("visibilitychange", handleVisibilityChange);
