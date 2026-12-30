"""The 失败复盘 waiting row must be readable, answerable — and carry no
延长 / 终止.

What this gate witnesses
------------------------
The scheduler panel's waiting table draws one row per wait.  Until the
failure-review row existed, the panel could only draw two kinds of row:
a **human** wait (somebody has to answer it) and an **external** wait
(the system rechecks it).  A third kind arrived with the failure-review
hook: a wait whose ``wait_type`` is ``failure_review`` and whose
``item_id`` **is** the HITL decision id.

That third kind breaks the panel's two assumptions, so it is pinned
here:

1. **It must be answerable.**  The old rule was "only a *human* wait has
   somebody to answer it", so a failure-review row drew no answer input
   at all — the operator saw a question and no way to answer it.
2. **It must not be extendable or terminable.**  延长 and 终止 act on
   the scheduler's own wait endpoints; a failure-review row is not a
   durable wait the scheduler owns, so those two buttons must not be
   drawn for it.  Offering them would offer a command the server has no
   such wait for.
3. **Its answer must reach the existing answer route.**  The row
   already carries the decision id, so the panel sends it along with the
   answer instead of looking the decision up a second time — and the
   answer still goes through the **existing** HITL answer route, not a
   new endpoint.

Why the shape is checked on the source
--------------------------------------
The repo has no JS toolchain in its test lanes, so this is a **shape
gate**: it reads ``frontend/app.js`` / ``frontend/index.html`` as source
and pins the contract in them (test decision point R8).

Non-vacuity
------------
Every assertion below reads the *current* asset and compares it with a
literal written out here.  The helper that extracts a function body
raises when the declaration is absent, so a rename cannot pass by
matching nothing.  The frozen-pin test compares the **bytes on disk**
with the hash the scope gate pins, so a stale pin fails here too.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path


#: The repository root.  ``backend/tests/static_gates/`` → up three
#: levels is the checkout, and the frontend assets live at its top.
_REPO_ROOT = Path(__file__).resolve().parents[3]
_APP_JS = _REPO_ROOT / "frontend" / "app.js"
_INDEX_HTML = _REPO_ROOT / "frontend" / "index.html"
_SCOPE_GATES = _REPO_ROOT / "backend" / "tests" / "static_gates" / (
    "test_verification_mode_scope_gates.py"
)

#: The wait type the failure-review hook writes.  It is the server's
#: own vocabulary (``backend/routes/scheduler.py`` builds the row), so
#: the panel spells it exactly.
_FAILURE_REVIEW = "failure_review"

#: The cache-busting version ``index.html`` gives ``app.js``.  The
#: browser must not keep the old file after the panel changed.
#:
#: 2026-11-24（合入 origin/main / 9900373b）：合并后的 `frontend/index.html` 把
#: ``app.js`` 的缓存版本号前移到 ``?v=21``（本分支在 deb9b009 之后自己改的，
#: base 侧此后没有再改这个文件），本 gate 仍钉着合并前的 ``?v=20``，于是
#: ``test_asset_version_bumped`` 红了。按该 gate 的既定流程把这个版本号前移到合并态
#: 的实测值——不是抄来的：``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=21``。
#: 2026-11-26（repair-14「框架修复条目补来源轮次与 PR 链接」）：`frontend/app.js`
#: 改了（条目多画了「第 N 轮」与 PR 链接），`frontend/index.html` 随之把缓存版本号
#: 前移到 ``?v=22``。按该 gate 的既定流程把这个版本号再前移一次——不是抄来的：
#: ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=22``。
#: 2026-11-29（框架修复栏徽章标签改由服务端下发）：`frontend/app.js` 改了，浏览器
#: 必须拿到新文件，`frontend/index.html` 随之把缓存版本号前移到 ``?v=23``。按该 gate
#: 的既定流程把这个版本号再前移一次——不是抄来的：
#: ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=23``。
#: 2026-12-17（feat/plan-archive-and-attention-span）：`frontend/app.js` 改了（计划级
#: 操作条与 attention 组），浏览器必须拿到新文件，`frontend/index.html` 随之把缓存版本号
#: 前移到 ``?v=24``。按该 gate 的既定流程把这个版本号再前移一次——不是抄来的：
#: ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=24``。
# 2026-12-22（计划详情页的验证进度对齐飞书卡片）：`frontend/app.js` 改了
# （计划页改画卡片自己的 verification 段，验证点图标按轮次 status 显示），
# 浏览器必须拿到新文件，`frontend/index.html` 随之把缓存版本号前移到
# ``?v=25``。按该 gate 的既定流程把这个版本号再前移一次——不是抄来的：
# ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=25``。
# 2026-12-25（任务区对齐飞书卡片的「最近完成活动」）：`frontend/app.js` 改了
# （任务列表页改画卡片自己的执行活动段），浏览器必须拿到新文件，
# `frontend/index.html` 随之把缓存版本号前移到 ``?v=26``。按该 gate 的既定流程
# 把这个版本号再前移一次——不是抄来的：
# ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=26``。
# 2026-12-26（调度页保留「最近一个月内完成的成功 Plan」+ 清除按钮）：
# `frontend/app.js` 又改了（`SCHEDULER_SPAN_ORDER` 加上 `finished`、
# `SCHEDULER_ACTIONS_BY_PHASE` 加上 `completed: ["clear"]`、新增走 `api()` 的
# `schedulerClear()`），浏览器必须拿到新文件，`frontend/index.html` 随之把缓存
# 版本号前移到 ``?v=27``。按该 gate 的既定流程把这个版本号再前移一次——不是
# 抄来的：``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=27``。
# 2026-12-26（调度页轮询不再在上一轮未结束时叠发请求）：`frontend/app.js` 又改了
# （`refreshScheduler()` 加上 in-flight 保护：上一轮 tick 还在跑时，下一个
# `setInterval` tick 直接跳过），浏览器必须拿到新文件，`frontend/index.html` 随之
# 把缓存版本号前移到 ``?v=28``。按该 gate 的既定流程把这个版本号再前移一次——不是
# 抄来的：``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=28``。
# 2026-12-26（失败的验证点显示它属于哪一轮、是什么时候判出来的）：`frontend/app.js`
# 又改了（新增 `renderStatusDetailVerdictMeta()` 与 `formatVerdictClock()`，失败
# 验证点的明细面板每条多一行 `round N · HH:MM`），浏览器必须拿到新文件，
# `frontend/index.html` 随之把缓存版本号前移到 ``?v=29``。按该 gate 的既定流程把
# 这个版本号再前移一次——不是抄来的：``grep 'app.js?v=' frontend/index.html`` 读出
# ``?v=29``。
# 2026-12-27（卡片里的任务行带上完成/失败时间）：`frontend/app.js` 又改了（新增
# `formatTaskClock()`，最近完成活动 / 跳过的任务 / 失败任务三处任务行各多一段本地
# 时间 `MM-DD HH:MM`，失败任务与跳过任务的明细面板也带上任务的结束时间），浏览器
# 必须拿到新文件，`frontend/index.html` 随之把缓存版本号前移到 ``?v=30``。按该 gate
# 的既定流程把这个版本号再前移一次——不是抄来的：
# ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=30``。
# 2026-12-27（调度页的快照时间戳按操作者自己的钟读）：`frontend/app.js` 又改了
# （`renderSchedulerCapacity()` 画快照那一行时改用 `schedulerLocalTime()`，面板不再把
# 服务器给的 UTC 戳原样印出来），浏览器必须拿到新文件，`frontend/index.html` 随之把
# 缓存版本号前移到 ``?v=31``。按该 gate 的既定流程把这个版本号再前移一次——不是抄来的：
# ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=31``。
# 2026-12-29（调度页 / 计划页的验证状态文本行逐行成行）：`frontend/app.js` 又改了
# （`escapeHtmlTextLines()` 的每一行改成一个自己的块，卡片自己的 markdown 记号画成
# 卡片画的样子，验证段不再把失败 VP 画第二遍），浏览器必须拿到新文件，
# `frontend/index.html` 随之把缓存版本号前移到 ``?v=32``。按该 gate 的既定流程把
# 这个版本号再前移一次——不是抄来的：
# ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=32``。
# 2026-12-29（第二次，前端的分节可折叠）：`frontend/app.js` 又改了（服务端文案按标题
# 分组、每组一个 `<details>`，验证段整块也折），浏览器必须拿到新文件，
# `frontend/index.html` 随之把缓存版本号前移到 ``?v=33``。按该 gate 的既定流程把
# 这个版本号再前移一次——不是抄来的：
# ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=33``。
# 2026-12-29（第三次，独立审查的修复）：`frontend/app.js` 又改了（轮询重渲染后保留
# 各 `<details>` 的展开/收起状态；文案没有点名的失败 VP 不许从页面上消失），浏览器
# 必须拿到新文件，`frontend/index.html` 随之把缓存版本号前移到 ``?v=34``。按该 gate
# 的既定流程把这个版本号再前移一次——不是抄来的：
# ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=34``。
# 2026-12-30（本次，传输层失败不再显示「数据更新失败」）：`frontend/app.js` 又改了
# （`api()` 在 fetch 边界给传输层失败打标记，失败路径分流到重连态：重启期间不再显示
# 「数据更新失败」），浏览器必须拿到新文件，`frontend/index.html` 随之把缓存版本号
# 前移到 ``?v=35``。按该 gate 的既定流程把这个版本号再前移一次——不是抄来的：
# ``grep 'app.js?v=' frontend/index.html`` 读出 ``?v=35``。
_APP_JS_VERSION = 35


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _source(path: Path) -> str:
    """Return the text of ``path`` as UTF-8.

    ``errors="replace"`` keeps a stray byte from turning a shape gate
    into an unhandled ``UnicodeDecodeError`` — a gate that dies on a
    malformed byte reports nothing useful about the contract it was
    written to protect.
    """
    return path.read_text(encoding="utf-8", errors="replace")


def _function_body(source: str, name: str) -> str:
    """Return the body text of the top-level ``function name(...)``.

    The body ends at the first line that is exactly ``}`` — the file's
    top-level functions close at column zero, so that line ends the
    function no matter what the body contains.  Brace counting would be
    the alternative, and it miscounts the template literals this file is
    full of.

    Raises :class:`AssertionError` when the declaration is absent, so a
    rename that nobody updates this gate with fails loudly instead of
    matching nothing and passing.
    """
    pattern = re.compile(
        r"^(?:async\s+)?function\s+" + re.escape(name) + r"\s*\([^)]*\)",
        re.MULTILINE,
    )
    match = pattern.search(source)
    assert match is not None, f"function {name}() not found in the source"
    lines = source[match.end() :].splitlines()
    collected: list[str] = []
    for line in lines:
        if line.rstrip() == "}":
            return "\n".join(collected)
        collected.append(line)
    raise AssertionError(f"unterminated function {name}()")


def _constant_body(source: str, name: str) -> str:
    """Return the body text of the top-level ``const name = {...}``.

    The literal has no nested braces, so the block ends at the first
    closing brace.  Raises :class:`AssertionError` when the declaration
    is absent.
    """
    match = re.search(
        r"^const\s+" + re.escape(name) + r"\s*=\s*\{(.*?)\}",
        source,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, f"const {name} not found in the source"
    return match.group(1)


def _frozen_pin(gate_source: str, rel_path: str) -> str:
    """Return the sha256 the scope gate pins for ``rel_path``.

    Raises :class:`AssertionError` when the file is not pinned there at
    all — a file the gate does not hold is a file nothing keeps still.
    """
    match = re.search(
        r'"' + re.escape(rel_path) + r'":\s*\(\s*"([0-9a-f]{64})"',
        gate_source,
    )
    assert match is not None, f"{rel_path} is not pinned in the scope gate"
    return match.group(1)


# ---------------------------------------------------------------------------
# 1. The wait type has a word of its own
# ---------------------------------------------------------------------------


def test_wait_type_text_has_failure_review() -> None:
    """``SCHEDULER_WAIT_TYPE_TEXT`` knows the failure-review wait.

    The vocabulary is the server's: a wait type outside the map is
    drawn as the word itself, never as an empty cell and never as a
    guess.  The map is where that word is chosen, so a new wait type
    has to be added there — otherwise the row reads ``failure_review``
    in English where every other row reads a Chinese word.
    """
    body = _constant_body(_source(_APP_JS), "SCHEDULER_WAIT_TYPE_TEXT")
    assert re.search(rf"\b{_FAILURE_REVIEW}\s*:", body), (
        "SCHEDULER_WAIT_TYPE_TEXT 没有 failure_review 的文案"
    )


# ---------------------------------------------------------------------------
# 2. The row is answerable
# ---------------------------------------------------------------------------


def test_answerable_includes_failure_review() -> None:
    """A failure-review wait is answerable, like a human wait.

    The old rule was "only a **human** wait has somebody to answer it".
    A failure-review row is a question for a person too — it is the
    hook's own question — so it has to be drawn with an answer input.
    Without this the operator reads the question and has no way to
    answer it.
    """
    body = _function_body(_source(_APP_JS), "renderSchedulerWaiting")
    assert re.search(rf"answerable\s*=[^\n]*{_FAILURE_REVIEW}", body), (
        "renderSchedulerWaiting() 没有把 failure_review 判为可回答"
    )


# ---------------------------------------------------------------------------
# 3. The row carries no 延长 / 终止
# ---------------------------------------------------------------------------


def test_extend_terminate_hidden_for_failure_review() -> None:
    """A failure-review wait is neither extended nor terminated.

    延长 and 终止 act on the scheduler's own durable wait endpoints; a
    failure-review row is not such a wait, so those two buttons must not
    be drawn for it.  Both literals stay in the renderer — the other
    wait kinds still carry them — they are only guarded.
    """
    body = _function_body(_source(_APP_JS), "renderSchedulerWaiting")
    assert re.search(rf"wait_type\s*!==\s*[\"']{_FAILURE_REVIEW}[\"']", body), (
        "renderSchedulerWaiting() 没有把 failure_review 行挡在延长/终止之外"
    )
    for action in ("extend", "terminate"):
        assert f'data-action="{action}"' in body, (
            f"等待行没有 {action} 操作"
        )


# ---------------------------------------------------------------------------
# 4. The answer carries the decision id
# ---------------------------------------------------------------------------


def test_answer_passes_decision_id_directly() -> None:
    """The row carries the decision id and the answer uses it.

    A failure-review row's ``item_id`` **is** the HITL decision id, so
    the row hands it to the answer path directly (``data-decision``) and
    ``schedulerAnswerWait()`` takes it as a hint.  The hint is only a
    hint: a wait whose id is not a decision id (the ordinary human
    wait) still falls back to looking the decision up.
    """
    js = _source(_APP_JS)
    waiting_body = _function_body(js, "renderSchedulerWaiting")
    answer_body = _function_body(js, "schedulerAnswerWait")

    assert "data-decision" in waiting_body, (
        "等待行没有把 decision id 带给回答操作"
    )
    assert "decisionIdHint" in answer_body, (
        "schedulerAnswerWait() 没有接收 decision id 提示"
    )


# ---------------------------------------------------------------------------
# 5. The browser gets the new file
# ---------------------------------------------------------------------------


def test_asset_version_bumped() -> None:
    """``index.html`` asks for the new ``app.js``.

    The panel's JavaScript is served with a ``?v=`` cache-buster; a
    browser that keeps the old file would keep the old panel — the
    failure-review row would stay unanswerable in every tab that was
    opened before the change.
    """
    html = _source(_INDEX_HTML)
    assert f"app.js?v={_APP_JS_VERSION}" in html, (
        f"index.html 没有引用 app.js?v={_APP_JS_VERSION}"
    )


# ---------------------------------------------------------------------------
# 6. The frozen pins match the bytes on disk
# ---------------------------------------------------------------------------


def test_frozen_pins_match_disk() -> None:
    """The scope gate's pins are the hashes of the files on disk.

    ``frontend/app.js`` and ``frontend/index.html`` are frozen byte for
    byte by the verification-mode scope gate.  This change is approved,
    so the pins move; what must not happen is a pin that names a hash
    no file has — that is a gate that has stopped guarding anything.
    """
    gate_source = _source(_SCOPE_GATES)
    for rel_path, path in (
        ("frontend/app.js", _APP_JS),
        ("frontend/index.html", _INDEX_HTML),
    ):
        on_disk = hashlib.sha256(path.read_bytes()).hexdigest()
        pinned = _frozen_pin(gate_source, rel_path)
        assert pinned == on_disk, (
            f"{rel_path} 的冻结哈希与磁盘不一致：\n"
            f"  钉住的：{pinned}\n"
            f"  磁盘的：{on_disk}"
        )
