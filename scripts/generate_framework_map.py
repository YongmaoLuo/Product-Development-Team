#!/usr/bin/env python3
"""Generate the framework map's ``graph.json`` from the backend's source of truth.

The map is *not* hand-drawn: every phase, edge, stage and number below is
extracted from the repository's own source files with :mod:`ast`.  Nothing is
imported from ``backend`` (importing the package would pull in its
dependencies and its side effects) and nothing is guessed -- a constant whose
shape the extractor does not understand is skipped, and the report says so.

The document has three layers:

``phases`` / ``edges``
    The phase vocabulary and the legal transitions, straight out of
    ``backend/plan_state.py``.  Unchanged since v1.

``stages`` / ``stage_of`` / ``stage_edges``
    The *user journey*: thirteen stages walked left to right, from the
    "开始" entry point to the terminal states.  A stage is a reading
    decision ("which phase is shown where"), so the membership table lives
    in this file and the descriptions in ``docs/framework-map/annotations.json``.

``structural_nodes`` / ``structural_edges`` / ``workflows`` / ``facts``
    The inside of the two stages that have an inside worth drawing
    (执行 and 验证), the nine workflows a manager asks about, and the
    concurrency numbers -- all read out of the code, never typed in twice.

Usage::

    python3 scripts/generate_framework_map.py            # rewrite graph.json
    python3 scripts/generate_framework_map.py --check    # fail if stale

``--check`` regenerates into memory and compares it with the committed
``docs/framework-map/graph.json``; the first difference is printed and the
exit status is 1 when the file is stale.  CI runs it (see
``backend/tests/static_gates/test_framework_map_is_fresh.py``).

The citations are checked twice over
-----------------------------------

A ``file:line`` pointer in ``docs/framework-map/annotations.json`` is
checked in two independent steps, and both of them run in the generate
path *and* in the ``--check`` path, so the two modes fail on exactly the
same problem with exactly the same message.

1. **The pointer still exists.**  :func:`citation` refuses a file that
   is gone, a line that is out of range and an anchor that no longer
   sits on the line it names.  This is the *drift* check: the code moved
   and the map did not.

2. **The module is still live.**  :func:`check_annotation_reachability`
   reads the ``backend/`` import graph with :mod:`ast` -- it parses the
   sources, it never imports them -- and asks whether the module the
   citation names can be reached from a production entry point.  This is
   the *deadness* check: the code is still there, but nothing runs it
   any more, so the map is describing a program that does not exist.

The historical mark
-------------------

An annotation entry that is *meant* to describe something the program no
longer does may carry::

    "status": "historical",
    "historical_note": "why the entry is kept"

The entry is then exempt from the reachability check, and the mark is
copied into the published ``graph.json`` so a reader can see it.  The
mark is explicit, greppable and statically checked: the generator
refuses an entry whose ``status`` is anything but ``"historical"``, and
refuses a historical entry that does not say why.  There is no filename
whitelist hiding in the generator.

Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
OUT_PATH = REPO_ROOT / "docs" / "framework-map" / "graph.json"
ANNOTATIONS_PATH = REPO_ROOT / "docs" / "framework-map" / "annotations.json"

SCHEMA_VERSION = 2

# ---------------------------------------------------------------------------
# The stage table.  Membership is explicit on purpose: "which phase is
# shown in which stage" is a reading decision, not a derivation.  The
# assertion at the bottom of :func:`build_graph` proves the table covers
# every phase of ``VALID_PHASES`` exactly once.
# ---------------------------------------------------------------------------

STAGE_ORDER = [
    "start",
    "interview",
    "prd",
    "arch",
    "test",
    "tasks",
    "plan_review",
    "queue",
    "execution",
    "verification",
    "postprocess",
    "blocked",
    "terminal",
]

#: The macro layout is a hand-written preset, and this is its contract.  The
#: preparation phase is a Z: the first row is read left to right, the second
#: row is read right to left.  The third row carries the iteration loop and
#: everything that follows it, also left to right.  ``blocked`` is a side
#: lane below the picture, not a row of its own journey.
#:
#: The rows are written in *journey* order, so row 1 reads backwards on the
#: screen -- that is the snake of the Z.
MACRO_ROWS = [
    ["start", "interview", "prd", "arch", "test"],
    ["tasks", "plan_review", "queue"],
    ["execution", "verification", "postprocess", "terminal"],
]

#: ``ltr`` / ``rtl`` -- the direction the journey walks through the row.
MACRO_ROW_DIRECTION = ["ltr", "rtl", "ltr"]

#: The branch stage: it hangs off the side of the picture, below every row.
MACRO_SIDE_STAGES = ["blocked"]

STAGE_META: Dict[str, Dict[str, str]] = {
    "start": {
        "label": "开始 · 计划入口",
        "desc": "旅程的入口。完整流程从访谈开始；快速通道从导入直接落到排队。",
        "color": "#4ade80",
        "kind": "meta",
    },
    "interview": {
        "label": "访谈",
        "desc": "把一句话需求问成一份需求说明；访谈完成后进入 PRD。",
        "color": "#38bdf8",
        "kind": "flow",
    },
    "prd": {
        "label": "PRD",
        "desc": "生成 → 审阅 → 修订 → 通过；通过后可跳到架构、测试或直接进任务生成。",
        "color": "#38bdf8",
        "kind": "flow",
    },
    "arch": {
        "label": "架构设计",
        "desc": "生成 → 审阅 → 修订 → 通过；通过后可跳到测试或直接进任务生成。",
        "color": "#818cf8",
        "kind": "flow",
    },
    "test": {
        "label": "测试设计",
        "desc": "生成 → 审阅 → 修订 → 通过；测试设计是任务生成的输入。",
        "color": "#c084fc",
        "kind": "flow",
    },
    "tasks": {
        "label": "任务列表生成",
        "desc": "预检审阅 → 任务生成；产出可执行的任务集，之后进入验证任务列表的审阅。",
        "color": "#38bdf8",
        "kind": "flow",
    },
    "plan_review": {
        "label": "验证任务列表",
        "desc": "验证计划书的人工审阅门：等人确认验证任务列表，通过后计划才会被调度。",
        "color": "#fbbf24",
        "kind": "flow",
    },
    "queue": {
        "label": "排队 / 调度",
        "desc": "调度器的收件箱：计划在这里等容量、等优先级。快车道导入也直接落到这里。",
        "color": "#f59e0b",
        "kind": "flow",
    },
    "execution": {
        "label": "执行",
        "desc": "执行器按任务图分层并发跑任务；provider 无余量时停在等待配额。",
        "color": "#34d399",
        "kind": "flow",
    },
    "verification": {
        "label": "验证",
        "desc": "验证子机按轮次跑验证点：首轮 + 至多一次重跑，失败进修复回流。",
        "color": "#a78bfa",
        "kind": "flow",
    },
    "postprocess": {
        "label": "收尾",
        "desc": "可选的收尾阶段；失败后等人决定是否再跑一次。",
        "color": "#2dd4bf",
        "kind": "flow",
    },
    "blocked": {
        "label": "框架修复阻塞",
        "desc": "被框架缺陷挡住：让出执行/验证槽位，回调度队列等修复合入。",
        "color": "#f87171",
        "kind": "branch",
    },
    "terminal": {
        "label": "终态",
        "desc": "完成、失败、停止、归档：计划生命周期的终点。",
        "color": "#94a3b8",
        "kind": "endpoint",
    },
}

STAGE_MEMBERS: Dict[str, List[str]] = {
    "interview": ["interview", "interview_complete"],
    "prd": ["prd_generation", "prd_review", "prd_refining", "prd_approved"],
    "arch": ["arch_generation", "arch_review", "arch_refining", "arch_approved"],
    "test": ["test_generation", "test_review", "test_refining", "test_approved"],
    "tasks": ["preflight_review", "tasks_generation", "verification_generation"],
    "plan_review": ["verification_plan_review"],
    # ``ready`` is not here: it is the historical *input* alias of
    # ``queued`` (backend/phase_vocabulary.py:56-59).  The read path
    # normalises it to ``queued`` and the write path never produces it
    # any more, so the map does not draw it as a phase of its own.
    "queue": ["queued", "import_failed"],
    "execution": ["executing", "waiting_for_quota"],
    "verification": [
        "verification",
        "verification_running",
        "verify_first_pass",
        "verify_recheck",
        "verification_passed",
        "verification_failed",
        "verification_repairing",
        "verification_loop_stopped",
        "user_stopping",
    ],
    "postprocess": ["post_processing", "postprocess_failed"],
    "blocked": ["blocked_on_framework_fix"],
    "terminal": ["completed", "failed", "stopped", "archived"],
}

#: ``start`` has no phase of its own -- it is the "you are here" marker at
#: the head of the journey.  Its outgoing edges are curated (see below).
META_STAGES = ["start"]

#: The two doors out of ``start``.  ``start -> queue`` is the fast lane:
#: ``POST /api/plan/import`` parks an imported plan in ``queued`` without
#: running interview / PRD / architecture / test-design generation.
CURATED_STAGE_EDGES = [
    {
        "source": "start",
        "target": "interview",
        "kinds": ["main"],
        "label": "完整流程",
        "desc": "从访谈开始的完整创建流程。",
    },
    {
        "source": "start",
        "target": "queue",
        "kinds": ["dedicated"],
        "label": "快速通道",
        "desc": "POST /api/plan/import：跳过访谈/PRD/架构/测试，直接落到 queued。",
    },
    {
        # 验证任务列表（plan_review）审核通过之后进入排队 / 调度（queue），
        # 由调度器在容量空时准入，再启动验证。
        #
        # 2026-12-01 合入 feat/verification-queue-admission 后，这条边
        # 已由相位转移表真实提供（``verification_plan_review -> queued``），
        # 不再只是目标形态；curated 条目只负责补 label / desc。
        #
        # 角色由 ``stage_edge_role`` 从 ``STAGE_ORDER`` 派生：plan_review
        # 紧挨在 queue 之前（+1），所以这条边是 ``forward``。
        "source": "plan_review",
        "target": "queue",
        "kinds": ["main"],
        "label": "验证队列准入",
        "desc": (
            "验证任务列表审核通过后进入调度排队；容量空时由调度器准入启动验证。"
        ),
    },
    {
        # 计划在队列里等容量，调度器准入后按分支派发：纯验证分支启动
        # 验证轮次（feat/verification-queue-admission 的「准入时按分支
        # 判定派发验证侧」）。
        #
        # 这一跳由调度器的准入路径（``server._scheduler_sink`` ->
        # ``start_verification``）提供，不在相位转移表里，所以仍是
        # **策展**边：它描述的是准入代码真实做的事，不是转移表的一行。
        "source": "queue",
        "target": "verification",
        "kinds": ["main"],
        "label": "调度准入启动验证",
        "desc": (
            "排队等容量的计划被调度器准入后启动验证轮次。"
        ),
    },
    {
        # 验证通过后进入收尾：转移表故意不给 ``verification_passed`` 出边
        # （安全边界 C3），生产路径是收尾门控用 ``force_set_phase`` 显式覆盖。
        # 与 ``queue -> verification`` 同类：描述代码真实做的事，不是转移表的一行。
        "source": "verification",
        "target": "postprocess",
        "kinds": ["main"],
        "label": "收尾门控（显式覆盖）",
        "desc": (
            "验证通过且存在收尾要求书时，收尾门控以显式覆盖进入收尾阶段；"
            "转移表故意不给 verification_passed 出边（安全边界）。"
        ),
    },
]

#: Stage edges the code can produce that the map deliberately does not
#: draw, because the map shows the *target* shape of the flow.
#:
#: ``plan_review -> verification`` is still a real code path after the
#: merge of ``feat/verification-queue-admission``: a plan sitting on
#: ``verification_plan_review`` may still be started directly (the
#: compatibility path), while the new shape routes the approved plan
#: through ``plan_review -> queue -> verification`` and lets the
#: scheduler admit it.  The map draws the new shape and suppresses this
#: direct jump; the suppression stays because the code really still
#: offers the jump.
#:
#: Re-checked 2026-12-01 when the branch merged; the suppression still
#: matches a code-derived edge.
TARGET_FORM_SUPPRESSED_STAGE_EDGES = [
    ("plan_review", "verification"),
]

#: The pair of stage edges that close the iteration loop.  Everything
#: else is either "one step forward" or "jumped ahead"; these two are
#: the loop the reader has to see as a loop.
LOOP_STAGE_EDGES = [
    ("execution", "verification"),
    ("verification", "execution"),
]

#: Every stage edge carries one of these roles.  The role is derived
#: from the stage order, so it cannot drift away from the layout.
#:
#: The fourth role is ``manual``: the move a *person* makes.  The
#: journey itself only moves forward -- the preparation stages never walk
#: a plan backwards (``backend/preflight_review.py`` and
#: ``backend/tasks_generator.py`` contain no ``transition_to`` at all) --
#: but the state machine grants the operator a set of permissions, and
#: those permissions are real relations, so the map draws them too.  What
#: the map does *not* do is pretend they are steps of the journey: a
#: manual edge is drawn as a dashed line, an automatic one as a solid
#: line.  The reader can then see both the flow and the operator's
#: escape hatches without mixing them up.
#:
#: The facts behind the manual edges:
#:
#: * The ways back are state-machine permissions: sending a document
#:   back to its own review (``preflight_review -> prd_review`` and its
#:   two siblings -- still inside the preparation stages) and
#:   re-running / re-queuing a plan (``failed`` / ``stopped`` ->
#:   ``executing`` or ``-> queued``).
#: * The operator's own exits are the stops: ``queued -> stopped``,
#:   ``verification_plan_review -> stopped`` and
#:   ``blocked_on_framework_fix -> stopped``.  The plan is parked by
#:   hand.
STAGE_EDGE_ROLES = ["forward", "skip", "loop", "manual"]

#: The stage edges a person triggers by hand.  The map draws them, but
#: as dashed lines: the relation is real, and the distinction is the
#: point.
#:
#: The list is the tripwire in two directions: every edge in it has to
#: be in the graph (otherwise a manual move quietly disappeared from
#: the map), and every edge *not* in it has to be automatic (otherwise
#: a manual move is drawn as if the machine did it).
#:
#: (defined after ``BACKWARD_STAGE_EDGES``: the ways back are manual
#: too, and they are listed there.)

#: The backwards stage edges the transition table can produce.  All of
#: them are manual (see ``MANUAL_STAGE_EDGES``), and the list stays the
#: tripwire: it is the exact set of backwards transitions, so a change
#: in the backend that adds a *new* backwards transition fails the build
#: instead of quietly disappearing from the map.
BACKWARD_STAGE_EDGES = [
    ("tasks", "prd"),
    ("tasks", "arch"),
    ("tasks", "test"),
    ("plan_review", "tasks"),
    ("execution", "queue"),
    ("postprocess", "queue"),
    ("blocked", "queue"),
    ("terminal", "queue"),
    ("terminal", "execution"),
    ("terminal", "verification"),
]

#: The stage edges a person triggers by hand.  The map draws them, but
#: as dashed lines: the relation is real, and the distinction is the
#: point.
#:
#: The list is the tripwire in two directions: every edge in it has to
#: be in the graph (otherwise a manual move quietly disappeared from
#: the map), and every edge *not* in it has to be automatic (otherwise
#: a manual move is drawn as if the machine did it).
MANUAL_STAGE_EDGES = list(BACKWARD_STAGE_EDGES) + [
    # -- the operator's own exits: stop / park the plan ---------------
    ("queue", "terminal"),
    ("plan_review", "terminal"),
    ("blocked", "terminal"),
]

#: The phases the executor may be started from.  This mirrors the
#: backend's own list -- ``_EXECUTION_START_SOURCE_PHASES`` at
#: ``backend/server.py:5675``: a plan can only start running when it is
#: queued, or when it comes back from a phase that may be re-run
#: (``failed`` / ``stopped`` / ``verification_failed`` /
#: ``verification_loop_stopped`` / ``completed`` / ``verification_passed``
#: / ``waiting_for_quota``).
#:
#: The preparation stages are *not* on that list, and ``/start`` also
#: insists on a ``tasks.json``.  So a stage edge like "PRD -> 执行" would
#: promise a jump the backend refuses to make: the task list has to be
#: queued first.  The transition table still has the row
#: (``prd_approved -> executing`` and its three siblings), which is why
#: the map has to drop those four stage edges instead of drawing them.
#:
#: The build checks this mirror against the constant in ``server.py`` --
#: if the backend moves, the build fails instead of the map quietly
#: going stale.
EXECUTION_START_SOURCE_PHASES = (
    "queued",
    "failed",
    "stopped",
    "verification_failed",
    "verification_loop_stopped",
    "completed",
    "verification_passed",
    "waiting_for_quota",
)

#: The stage edges the transition table produces but the backend refuses
#: to walk: the four "straight into 执行" jumps out of the preparation
#: stages.  They are not edges that are merely off by default -- they are
#: edges that do not exist, and the map must not draw them.
UNREACHABLE_EXECUTION_STAGE_EDGES = [
    ("prd", "execution"),
    ("arch", "execution"),
    ("test", "execution"),
    ("tasks", "execution"),
]


# ---------------------------------------------------------------------------
# The structural nodes -- the "inside" of the two stages that have one.
# The list is a tripwire: an entry may not be deleted from
# ``annotations.json`` without deleting it here, too.
# ---------------------------------------------------------------------------

STRUCTURAL_NODE_IDS = [
    "exec-taskgraph",
    "exec-micro",
    "exec-agents",
    "exec-completion",
    "exec-split",
    "ver-round",
    "ver-layers",
    "ver-agents",
    "ver-verdicts",
    "ver-repair",
]

#: The nine workflows a manager asks about.
WORKFLOW_IDS = [
    "full_creation",
    "fast_lane",
    "execution",
    "verification",
    "repair_loop",
    "postprocess",
    "framework_fix_blocked",
    "hitl_wait",
    "scheduler_queue",
]

#: The concurrency numbers the run view shows.  Every one of them is read
#: out of the code below; the tuple is the tripwire that says "this map
#: claims 5/5 and 2/2/1 and 4 -- if the code moves, the map must move".
EXPECTED_PROVIDER_GLOBAL = 5
EXPECTED_PROVIDER_PER_PROVIDER = 5
EXPECTED_FIX_MAX_ACTIVE = 2
EXPECTED_FIX_MAX_PER_REPO = 2
EXPECTED_FIX_OVERSUBSCRIBE = 1
EXPECTED_MAX_ROUNDS = 4

# The edge kinds, in the order they are reported for an edge that appears in
# more than one transition table.
EDGE_KINDS = ["main", "verification", "dedicated"]


class ExtractError(RuntimeError):
    """Raised when a constant has a shape the extractor refuses to guess at."""


class Source:
    """A single source file, parsed once, queried for its constants.

    The extractor understands only literal shapes: string/number constants,
    list/tuple/set literals, dict literals, a call to ``frozenset``/``set``/
    ``list``/``tuple`` around such a literal, a ``Name`` that refers to
    another already-extracted constant, and integer addition.  Anything
    else raises :class:`ExtractError` -- the caller then skips the fact
    rather than inventing a value for it.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.text = path.read_text(encoding="utf-8")
        self.tree = ast.parse(self.text, filename=str(path))
        self.raw: Dict[str, ast.AST] = {}
        self.lineno: Dict[str, int] = {}
        for node in self.tree.body:
            target: Optional[ast.AST] = None
            value: Optional[ast.AST] = None
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                target = node.targets[0]
                value = node.value
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.value is not None
            ):
                target = node.target
                value = node.value
            if target is None or value is None:
                continue
            name = target.id  # type: ignore[union-attr]
            self.raw[name] = value
            self.lineno[name] = value.lineno
        self._cache: Dict[str, Any] = {}

    # -- queries ---------------------------------------------------------

    def has(self, name: str) -> bool:
        return name in self.raw

    def value(self, name: str) -> Any:
        if name in self._cache:
            return self._cache[name]
        if name not in self.raw:
            raise ExtractError("{}: no constant named {!r}".format(self.path.name, name))
        value = self._eval(self.raw[name], (name,))
        self._cache[name] = value
        return value

    def dict_key_lines(self, name: str) -> Dict[Any, int]:
        """Line number of every key of a dict literal, for per-entry links."""
        node = self.raw.get(name)
        if not isinstance(node, ast.Dict):
            raise ExtractError("{}: {!r} is not a dict literal".format(self.path.name, name))
        lines: Dict[Any, int] = {}
        for key in node.keys:
            if key is None:
                continue
            lines[self._eval(key, (name,))] = key.lineno
        return lines

    # -- evaluation ------------------------------------------------------

    def _eval(self, node: ast.AST, stack: Tuple[str, ...]) -> Any:
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (str, int, float, bool)) or node.value is None:
                return node.value
            raise ExtractError("{}: unsupported constant {!r}".format(self.path.name, node.value))
        if isinstance(node, ast.Name):
            if node.id in stack:
                raise ExtractError("{}: recursive constant {!r}".format(self.path.name, node.id))
            return self.value(node.id)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return [self._eval(elt, stack) for elt in node.elts]
        if isinstance(node, ast.Dict):
            out: Dict[Any, Any] = {}
            for key, value in zip(node.keys, node.values):
                if key is None:
                    raise ExtractError("{}: dict unpacking is not supported".format(self.path.name))
                out[self._eval(key, stack)] = self._eval(value, stack)
            return out
        if isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Name)
                and func.id in ("frozenset", "set", "list", "tuple")
                and len(node.args) == 1
                and not node.keywords
            ):
                inner = self._eval(node.args[0], stack)
                if not isinstance(inner, list):
                    raise ExtractError("{}: {}(...) argument is not a literal".format(self.path.name, func.id))
                return inner
            raise ExtractError("{}: unsupported call {}".format(self.path.name, ast.dump(node)[:60]))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self._eval(node.left, stack)
            right = self._eval(node.right, stack)
            if isinstance(left, int) and isinstance(right, int):
                return left + right
            raise ExtractError("{}: unsupported addition".format(self.path.name))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            value = self._eval(node.operand, stack)
            if isinstance(value, (int, float)):
                return -value
            raise ExtractError("{}: unsupported negation".format(self.path.name))
        raise ExtractError("{}: unsupported node {}".format(self.path.name, type(node).__name__))


def optional(source: Source, name: str) -> Tuple[Optional[Any], Optional[str]]:
    """Read a constant that may not exist or may have an unsupported shape.

    Returns ``(value, None)`` on success and ``(None, reason)`` otherwise.
    The reason is reported so a skipped fact is visible instead of silent.
    """
    if not source.has(name):
        return None, "constant {!r} not found".format(name)
    try:
        return source.value(name), None
    except ExtractError as exc:
        return None, str(exc)


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def citation(path: str, line: int, anchor: Optional[str] = None) -> Dict[str, Any]:
    """A ``file:line`` pointer, checked against the file it points at.

    The map's claims are only worth something if they still point at the
    code they were read from, so the generator refuses to build a document
    whose citation has drifted: the line must exist and, when an ``anchor``
    is given, the anchor must be on that very line.
    """
    target = REPO_ROOT / path
    if not target.exists():
        raise SystemExit("citation points at a missing file: {}".format(path))
    lines = target.read_text(encoding="utf-8").split("\n")
    if line < 1 or line > len(lines):
        raise SystemExit("citation {}:{} is out of range".format(path, line))
    if anchor and anchor not in lines[line - 1]:
        raise SystemExit(
            "citation {}:{} no longer contains {!r} (now: {!r})".format(
                path, line, anchor, lines[line - 1].strip()
            )
        )
    out: Dict[str, Any] = {"file": path, "line": line}
    if anchor:
        out["anchor"] = anchor
    return out


def read_annotations() -> Dict[str, Any]:
    if not ANNOTATIONS_PATH.exists():
        raise SystemExit("missing {}".format(ANNOTATIONS_PATH))
    return json.loads(ANNOTATIONS_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Reachability: is the module a citation names part of the running program?
# ---------------------------------------------------------------------------

#: The production entry points of ``backend/``: the processes the backend
#: really starts.  Reachability is judged from these, because a module no
#: running process can reach is dead code, and a map that cites dead code
#: describes a program that does not exist.
#:
#: Each entry is a process that really starts:
#:
#: ``backend/server.py``
#:     The HTTP server -- everything the product does at runtime hangs off
#:     it.
#: ``backend/verification/__init__.py``
#:     The verification package's facade.  It is listed on its own so the
#:     package stays reachable even if ``server.py`` stops importing it
#:     by name: the facade is part of the published import surface.
#: ``backend/cli.py``
#:     Spawned as a subprocess by ``backend/routes/execution.py``.
#: ``backend/file_lock_cli.py``
#:     Spawned as a subprocess by ``backend/coding_tool.py`` (the file
#:     lock broker).
#: ``backend/secret_launcher.py``
#:     The launcher an operator runs; it ``execv``s ``python -m server``.
#: ``backend/verification_api_runner.py``
#:     Spawned as ``python -m verification_api_runner`` by
#:     ``backend/repair_generator.py``.
PRODUCTION_ENTRIES = (
    "backend/server.py",
    "backend/verification/__init__.py",
    "backend/cli.py",
    "backend/file_lock_cli.py",
    "backend/secret_launcher.py",
    "backend/verification_api_runner.py",
)

#: Directories under ``backend/`` that hold no production code: the test
#: tree and the scratch directory.
NON_PRODUCTION_DIRS = ("tests", "tmp")

#: The status an annotation entry may carry to be exempt from the
#: reachability gate.  See :func:`check_annotation_reachability`.
HISTORICAL_STATUS = "historical"

#: A ``backend/....py`` path inside an annotation's prose.
_BACKEND_MODULE_RE = re.compile(r"backend/[A-Za-z0-9_]+(?:/[A-Za-z0-9_]+)*\.py")


def _backend_module_paths(backend_root: Path) -> List[Path]:
    """Every production ``.py`` file under ``backend/``, relative to it.

    The test tree and the scratch directory are left out: they are not
    part of the running program, so a module only they import is not
    "unreachable production code" -- it is simply not production code.
    """
    out: List[Path] = []
    for path in backend_root.rglob("*.py"):
        rel = path.relative_to(backend_root)
        if any(
            part in NON_PRODUCTION_DIRS or part == "__pycache__"
            for part in rel.parts[:-1]
        ):
            continue
        out.append(rel)
    return sorted(out)


def _module_dotted_name(rel: Path) -> str:
    """The import name of a module (``verification/arch.py`` -> ``verification.arch``)."""
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts[-1] = parts[-1][: -len(".py")]
    return ".".join(parts)


def _module_package(rel: Path) -> str:
    """The package a module belongs to (``""`` for a top-level module)."""
    parts = list(rel.parts)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    else:
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_module(name: Optional[str], index: Dict[str, str]) -> Optional[str]:
    """A dotted import name -> the backend-relative module it names."""
    if not name:
        return None
    if name in index:
        return index[name]
    # ``backend/`` is the import root in production, so ``from backend.x
    # import y`` names the same module as ``from x import y``.
    if name.startswith("backend."):
        rest = name[len("backend.") :]
        if rest in index:
            return index[rest]
    return None


def _relative_package(package: str, level: int) -> str:
    """The package a relative import is anchored in."""
    parts = package.split(".") if package else []
    drop = level - 1
    if drop:
        parts = parts[:-drop] if drop <= len(parts) else []
    return ".".join(parts)


def _module_imports(
    backend_root: Path,
    rel: Path,
    index: Dict[str, str],
    root_module: str = "",
) -> Set[str]:
    """The modules one module imports, read with :mod:`ast`.

    Nothing is imported and no module is executed: the file is parsed and
    its import statements are read as syntax.  A module whose top level
    raises is read just the same.
    """
    path = backend_root / rel
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return set()
    package = _module_package(rel)
    out: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                target = _resolve_module(alias.name, index)
                if target is None:
                    target = _resolve_module(alias.name.split(".")[0], index)
                if target is not None:
                    out.add(target)
                if root_module and alias.name.startswith("backend."):
                    # Importing through the package runs its __init__.
                    out.add(root_module)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                base = _resolve_module(node.module, index)
            else:
                anchor = _relative_package(package, node.level)
                name = anchor + "." + node.module if node.module else anchor
                base = _resolve_module(name, index)
            if base is not None:
                out.add(base)
            if (
                root_module
                and node.level == 0
                and node.module
                and node.module.startswith("backend.")
            ):
                out.add(root_module)
            # ``from pkg import submodule`` also names the submodule.
            for alias in node.names:
                if node.level == 0:
                    candidate = node.module + "." + alias.name if node.module else None
                else:
                    anchor = _relative_package(package, node.level)
                    candidate = anchor + "." + alias.name if anchor else alias.name
                target = _resolve_module(candidate, index)
                if target is not None:
                    out.add(target)
    return out


def reachable_backend_modules(
    backend_root: Path, entries: Sequence[str]
) -> Set[str]:
    """The production modules reachable from ``entries``.

    ``entries`` are repository-relative paths (``backend/server.py``); the
    result holds backend-relative paths (``verification_loop.py``).  The
    walk follows the import graph the source really declares -- it does
    not import anything, so a module that would explode on import is
    still just a node in the graph.
    """
    modules = _backend_module_paths(backend_root)
    index = {_module_dotted_name(rel): str(rel) for rel in modules}
    root_module = index.get("", "")
    graph: Dict[str, Set[str]] = {
        str(rel): _module_imports(backend_root, rel, index, root_module)
        for rel in modules
    }

    reachable: Set[str] = set()
    pending: List[str] = []
    for entry in entries:
        prefix = "backend/"
        if not entry.startswith(prefix):
            raise SystemExit(
                "production entry {!r} is not a backend module".format(entry)
            )
        rel = entry[len(prefix) :]
        if rel not in graph:
            raise SystemExit("production entry {!r} does not exist".format(entry))
        pending.append(rel)
    while pending:
        current = pending.pop()
        if current in reachable:
            continue
        reachable.add(current)
        for nxt in graph.get(current, ()):
            if nxt not in reachable:
                pending.append(nxt)
    return reachable


def _is_historical(entry: Dict[str, Any]) -> bool:
    """Whether an annotation entry carries the explicit historical mark."""
    return entry.get("status") == HISTORICAL_STATUS


def annotation_module_references(
    annotations: Dict[str, Any]
) -> List[Tuple[str, str]]:
    """Every backend module an annotation names, with the entry it came from.

    Returns ``(location, module)`` pairs.  ``location`` is the path of
    the entry inside ``annotations.json`` (``structural_nodes.ver-round``,
    ``structural_edges[4]``), so a failure can point at the line a human
    has to edit.  Both the structured ``file`` citation and the
    ``backend/....py`` paths inside an entry's prose are collected: a
    prose citation to a dead module is the same defect as a structured
    one.

    An entry that carries the explicit historical mark contributes **no**
    references at all: it is allowed to describe something the program
    no longer does.  That exemption lives here and nowhere else, so
    there is exactly one place to look when asking "why was this one
    let through?".
    """
    refs: List[Tuple[str, str]] = []
    seen: Set[Tuple[str, str]] = set()

    def record(location: str, module: str) -> None:
        key = (location, module)
        if key not in seen:
            seen.add(key)
            refs.append(key)

    def scan_text(location: str, text: str) -> None:
        for match in _BACKEND_MODULE_RE.finditer(text):
            record(location, match.group(0))

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            historical = _is_historical(node)
            for key, value in node.items():
                child = "{}.{}".format(path, key) if path else key
                if isinstance(value, str):
                    if historical:
                        # The one place the historical mark is honoured.
                        continue
                    # The structured citation is reported against the
                    # entry itself; the prose against the field it is in.
                    if key == "file":
                        scan_text(path or key, value)
                    else:
                        scan_text(child, value)
                elif isinstance(value, (dict, list)):
                    walk(value, child)
        elif isinstance(node, list):
            for i, item in enumerate(node):
                child = "{}[{}]".format(path, i)
                if isinstance(item, str):
                    scan_text(child, item)
                elif isinstance(item, (dict, list)):
                    walk(item, child)

    walk(annotations, "")
    return refs


def _iter_annotation_entries(annotations: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """Every object in the annotation tree, with the path it sits at."""
    out: List[Tuple[str, Dict[str, Any]]] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            out.append((path or "<root>", node))
            for key, value in node.items():
                child = "{}.{}".format(path, key) if path else key
                if isinstance(value, (dict, list)):
                    walk(value, child)
        elif isinstance(node, list):
            for i, item in enumerate(node):
                child = "{}[{}]".format(path, i)
                if isinstance(item, (dict, list)):
                    walk(item, child)

    walk(annotations, "")
    return out


def check_annotation_reachability(
    annotations: Dict[str, Any],
    backend_root: Path,
    entries: Sequence[str] = PRODUCTION_ENTRIES,
) -> List[str]:
    """Check that every backend module an annotation names is live.

    Returns a list of human-readable problems -- empty when every
    annotation points at code the running program can reach.  An entry
    that carries the explicit historical mark is exempt: it is allowed
    to describe something the program no longer does, as long as it says
    so.

    **The historical mark.**  An annotation entry may carry
    ``"status": "historical"``.  It has to carry a ``historical_note``
    saying why, and the generator refuses an entry whose ``status`` is
    anything but ``historical`` -- so the mark is explicit, greppable and
    statically checkable, and never a filename whitelist hiding in the
    generator.
    """
    problems: List[str] = []
    for location, entry in _iter_annotation_entries(annotations):
        status = entry.get("status")
        if status is None:
            continue
        if status != HISTORICAL_STATUS:
            problems.append(
                "{}: unknown status {!r} (the only status an annotation may "
                "carry is {!r})".format(location, status, HISTORICAL_STATUS)
            )
            continue
        note = entry.get("historical_note")
        if not isinstance(note, str) or not note.strip():
            problems.append(
                "{}: a historical entry must say why "
                "('historical_note')".format(location)
            )
    if problems:
        return problems

    reachable = reachable_backend_modules(backend_root, entries)
    known = {
        "backend/" + str(rel)
        for rel in _backend_module_paths(backend_root)
    }
    for location, module in annotation_module_references(annotations):
        if module not in known:
            # Not a module of this backend at all -- not this gate's
            # business (the citation check covers structured pointers).
            continue
        if module[len("backend/") :] in reachable:
            continue
        problems.append(
            "{}: cites {}, which no production entry point can reach "
            "(entries: {})".format(
                location, module, ", ".join(entries)
            )
        )
    return problems


def build_facts(
    concurrency: Source,
    capacity: Source,
    scheduler_config: Source,
    server: Source,
    executor: Source,
    phases_module: Source,
    vp_split: Source,
    skipped: List[str],
) -> Dict[str, Any]:
    """The concurrency numbers of the run view -- every one read from code."""
    rows: List[Dict[str, Any]] = []

    def need(source: Source, name: str, label: str) -> Optional[Any]:
        value, why = optional(source, name)
        if value is None:
            skipped.append("{}.{}: {}".format(source.path.name, name, why))
            return None
        return value

    provider_global = need(concurrency, "DEFAULT_GLOBAL_LIMIT", "global")
    provider_each = need(concurrency, "DEFAULT_PROVIDER_LIMIT", "provider")
    fix_active = need(capacity, "DEFAULT_FRAMEWORK_FIX_MAX_ACTIVE", "fix active")
    fix_repo = need(capacity, "DEFAULT_FRAMEWORK_FIX_MAX_PER_REPO", "fix per repo")
    fix_over = need(capacity, "DEFAULT_FRAMEWORK_FIX_OVERSUBSCRIBE", "fix oversubscribe")
    max_rounds = need(server, "DEFAULT_MAX_VERIFICATION_ROUNDS", "rounds")
    plan_capacity = need(scheduler_config, "DEFAULT_CAPACITY", "capacity")
    phase_core = need(phases_module, "PHASE_CORE", "phase core")
    phase_gate = need(phases_module, "PHASE_FINAL_GATE", "phase gate")
    split_rounds = need(vp_split, "DEFAULT_MAX_SPLITS_PER_ROUND", "split rounds")
    split_depth = need(vp_split, "DEFAULT_MAX_SPLIT_DEPTH", "split depth")

    verdicts, why = optional(executor, "ALLOWED_STATUSES")
    if verdicts is None:
        skipped.append("verification_executor.ALLOWED_STATUSES: {}".format(why))
        verdicts = []

    # The round budget is a *default*, not a rule: a single plan may
    # bring its own budget when it starts (backend/server.py:4168-4177).
    # A plan that brings none gets one DERIVED from how many
    # verification points it has
    # (backend/verification_round_budget.py:67), and the constant here is
    # the floor and the fallback.
    # The fact itself cannot carry a note -- it is a label and a value --
    # so the wording goes into the label.
    rounds_override_note = (
        "单计划可在 /start 传 max_rounds 覆盖（backend/server.py:4168-4177）"
        + ("" if max_rounds is None else "，{} 只是默认（预算按验证点数量推导，backend/verification_round_budget.py:67）".format(max_rounds))
    )
    rounds_limit_label = "默认验证轮数上限 · " + rounds_override_note

    if None not in (
        provider_global,
        provider_each,
        fix_active,
        fix_repo,
        fix_over,
        max_rounds,
        plan_capacity,
    ):
        assert provider_global == EXPECTED_PROVIDER_GLOBAL, provider_global
        assert provider_each == EXPECTED_PROVIDER_PER_PROVIDER, provider_each
        assert fix_active == EXPECTED_FIX_MAX_ACTIVE, fix_active
        assert fix_repo == EXPECTED_FIX_MAX_PER_REPO, fix_repo
        assert fix_over == EXPECTED_FIX_OVERSUBSCRIBE, fix_over
        assert max_rounds == EXPECTED_MAX_ROUNDS, max_rounds

        rows.append(
            {
                "id": "scheduler",
                "scope": "调度",
                "agents": None,
                "agents_display": "—（账本按「计划」计）",
                "agents_note": "调度器自己不跑 Agent；容量账本的单位是「计划」。",
                "limits": [
                    {
                        "label": "全局容量（同时运行的计划）· 默认",
                        "value": plan_capacity,
                        "unit": "个计划",
                        "source": citation(
                            "backend/plan_scheduler/config.py",
                            scheduler_config.lineno["DEFAULT_CAPACITY"],
                            "DEFAULT_CAPACITY =",
                        ),
                    },
                    {
                        "label": "框架修复车道 · 全局同时活跃 · 默认",
                        "value": fix_active,
                        "unit": "个计划",
                        "source": citation(
                            "backend/plan_scheduler/capacity.py",
                            capacity.lineno["DEFAULT_FRAMEWORK_FIX_MAX_ACTIVE"],
                            "DEFAULT_FRAMEWORK_FIX_MAX_ACTIVE =",
                        ),
                    },
                    {
                        "label": "框架修复车道 · 每仓库上限 · 默认",
                        "value": fix_repo,
                        "unit": "个计划",
                        "source": citation(
                            "backend/plan_scheduler/capacity.py",
                            capacity.lineno["DEFAULT_FRAMEWORK_FIX_MAX_PER_REPO"],
                            "DEFAULT_FRAMEWORK_FIX_MAX_PER_REPO =",
                        ),
                    },
                    {
                        "label": "框架修复车道 · 超额订阅 · 默认",
                        "value": fix_over,
                        "unit": "个槽",
                        "source": citation(
                            "backend/plan_scheduler/capacity.py",
                            capacity.lineno["DEFAULT_FRAMEWORK_FIX_OVERSUBSCRIBE"],
                            "DEFAULT_FRAMEWORK_FIX_OVERSUBSCRIBE =",
                        ),
                    },
                ],
                "note": (
                    "账本把执行侧与验证侧并集计数：一个计划占一个槽，不是两个。"
                    "这四个数都是默认：backend/config.yaml 的 scheduler.capacity 能改全局容量"
                    "（backend/plan_scheduler/config.py:45、203），运行时的 capacity_override "
                    "设置优先（backend/plan_scheduler/engine.py:5738-5815；"
                    "backend/routes/scheduler.py:1401-1425 写入/删除）；框架修复车道的三个数"
                    "同理由 backend/config.yaml 的 framework_fix 段（backend/config.py:136）改，"
                    "运行时的 framework_fix.max_active / .max_per_repo / .oversubscribe "
                    "设置优先（backend/plan_scheduler/capacity.py:274-293、873-905）。"
                ),
            }
        )

        rows.append(
            {
                "id": "execution",
                "scope": "每计划 · 执行",
                "agents": None,
                "agents_display": "按 provider 配置",
                "agents_note": "每个 provider 按它自己配置的 max_concurrency 并发，"
                    "全局上限由 MAX_PARALLEL_TASKS 决定（未设置时默认 {}）。"
                    "修复任务也在这个执行池里跑。".format(provider_global),
                "limits": [
                    {
                        "label": "全局上限 · MAX_PARALLEL_TASKS 未设置时的默认",
                        "value": provider_global,
                        "unit": "个 Agent",
                        "source": citation(
                            "backend/provider_concurrency.py",
                            concurrency.lineno["DEFAULT_GLOBAL_LIMIT"],
                            "DEFAULT_GLOBAL_LIMIT",
                        ),
                    },
                    {
                        "label": "每 provider 上限 · 未配置时的默认",
                        "value": provider_each,
                        "unit": "个 Agent",
                        "source": citation(
                            "backend/provider_concurrency.py",
                            concurrency.lineno["DEFAULT_PROVIDER_LIMIT"],
                            "DEFAULT_PROVIDER_LIMIT",
                        ),
                    },
                    {
                        "label": "每 provider 实际上限 · CC Switch 的 max_concurrency",
                        "value": "按 provider 配置",
                        "unit": "",
                        "source": citation(
                            "backend/server.py",
                            8712,
                            "def _read_dynamic_provider_limits",
                        ),
                    },
                ],
                "note": "全局上限读自环境变量 MAX_PARALLEL_TASKS"
                    "（backend/provider_concurrency.py:64，272 行读取）；"
                    "每 provider 的实际上限优先取 CC Switch 里该 provider 的 max_concurrency"
                    "（backend/server.py:8642，8693 行组装成 PROVIDER_LIMITS），"
                    "读不到才回退 PROVIDER_LIMITS 环境变量"
                    "（backend/provider_concurrency.py:65，286 行读取）或默认 {}。"
                    "任务图分层与文件冲突微层决定这一轮实际并发多少，provider 槽位决定它最多能并发多少。".format(
                        provider_each
                    ),
            }
        )

        rows.append(
            {
                "id": "verification",
                "scope": "每计划 · 验证",
                "agents": None,
                "agents_display": "≤ provider 槽池宽度",
                "agents_note": "1 轮 + 并行 VP Agent；宽度由 provider 槽池当场决定，不设固定上限。",
                "limits": [
                    {
                        "label": rounds_limit_label,
                        "value": max_rounds,
                        "unit": "轮",
                        "source": citation(
                            "backend/server.py",
                            server.lineno["DEFAULT_MAX_VERIFICATION_ROUNDS"],
                            "DEFAULT_MAX_VERIFICATION_ROUNDS =",
                        ),
                    }
                ],
                "note": (
                    "一轮 = first_pass + 至多一次 recheck；core 层全绿才进 final gate。"
                    "失败生成修复任务（repair-r{N}-/RP-*），交回执行轮；"
                    "验证侧只生成、不执行修复（backend/agent.py:2850、2873）。"
                ),
            }
        )

    rows.append(
        {
            "id": "postprocess",
            "scope": "收尾",
            "agents": 1,
            "agents_display": "1（串行）",
            "agents_note": "串行条目：一次只跑一个收尾步骤。",
            "limits": [],
            "note": "收尾是可选的；失败后等人决定是否再跑一次。",
        }
    )
    rows.append(
        {
            "id": "hitl",
            "scope": "HITL 人工等待",
            "agents": 0,
            "agents_display": "0（等待不占 provider 槽）",
            "agents_note": "等的是人，不是 Agent：没有 provider 槽被占用。",
            "limits": [],
            "note": "但计划槽位只在进程存活期间保留 —— 人没答而进程已死，槽位就还回去了（backend/plan_scheduler/engine.py:4622 `_release_hitl_slots`）。",
        }
    )

    structural_facts = {
        "exec-agents": [
            {
                "label": "全局上限 · MAX_PARALLEL_TASKS 未设置时的默认",
                "value": provider_global,
                "source": "backend/provider_concurrency.py:52",
            },
            {
                "label": "每 provider 上限 · 未配置时的默认",
                "value": provider_each,
                "source": "backend/provider_concurrency.py:60",
            },
            {
                "label": "每 provider 实际上限 · CC Switch 的 max_concurrency",
                "value": "按 provider 配置",
                "source": (
                    "backend/server.py:8642（8679、8693 行组装）；读不到才回退 "
                    "PROVIDER_LIMITS（backend/provider_concurrency.py:65，286 行读取）"
                    "或默认 5（backend/provider_concurrency.py:60）"
                ),
            },
        ],
        "exec-completion": [
            {"label": "权威判据", "value": "pytest 退出码", "source": "backend/agent.py:9952"},
        ],
        "exec-split": [
            {"label": "修复期每轮最多拆分 VP", "value": split_rounds, "source": "backend/vp_split.py:65"},
            {"label": "修复期最大拆分深度", "value": split_depth, "source": "backend/vp_split.py:70"},
        ],
        "ver-round": [
            {
                "label": "默认轮数上限 · " + rounds_override_note,
                "value": max_rounds,
                "source": "backend/server.py:{}".format(
                    server.lineno["DEFAULT_MAX_VERIFICATION_ROUNDS"]
                ),
            },
        ],
        "ver-layers": [
            {"label": "core 层", "value": phase_core, "source": "backend/verification_phases.py:71"},
            {"label": "final gate 层", "value": phase_gate, "source": "backend/verification_phases.py:73"},
        ],
        "ver-verdicts": [
            {"label": "裁决闭集大小", "value": len(verdicts), "source": "backend/verification_executor.py:187"},
            {"label": "闭集", "value": " / ".join(verdicts), "source": "backend/verification_executor.py:187"},
        ],
    }

    return {
        "concurrency": rows,
        "structural": {key: value for key, value in structural_facts.items() if value},
    }


def build_graph() -> Tuple[Dict[str, Any], List[str]]:
    """Assemble the whole graph document.  Raises on any inconsistency."""
    skipped: List[str] = []

    plan_state = Source(REPO_ROOT / "backend" / "plan_state.py")
    base_drift = Source(REPO_ROOT / "backend" / "base_drift.py")
    engine = Source(REPO_ROOT / "backend" / "plan_scheduler" / "engine.py")
    policy = Source(REPO_ROOT / "backend" / "plan_scheduler" / "policy.py")
    executor = Source(REPO_ROOT / "backend" / "verification_executor.py")
    orchestrator = Source(REPO_ROOT / "backend" / "verification" / "orchestrator.py")
    server = Source(REPO_ROOT / "backend" / "server.py")
    retry_budget = Source(REPO_ROOT / "backend" / "postprocess" / "retry_budget.py")
    concurrency = Source(REPO_ROOT / "backend" / "provider_concurrency.py")
    capacity = Source(REPO_ROOT / "backend" / "plan_scheduler" / "capacity.py")
    scheduler_config = Source(REPO_ROOT / "backend" / "plan_scheduler" / "config.py")
    phases_module = Source(REPO_ROOT / "backend" / "verification_phases.py")
    vp_split = Source(REPO_ROOT / "backend" / "vp_split.py")
    vocabulary = Source(REPO_ROOT / "backend" / "phase_vocabulary.py")

    # The backend decides when the executor may be started; the map has to
    # agree with it.  The constant is mirrored above and checked here, so a
    # change in ``server.py`` fails the build instead of quietly changing
    # what the map claims.
    backend_execution_start = list(server.value("_EXECUTION_START_SOURCE_PHASES"))
    if backend_execution_start != list(EXECUTION_START_SOURCE_PHASES):
        raise SystemExit(
            "backend/server.py:_EXECUTION_START_SOURCE_PHASES is now {} -- update "
            "EXECUTION_START_SOURCE_PHASES in scripts/generate_framework_map.py.".format(
                backend_execution_start
            )
        )

    valid_phases: List[str] = list(plan_state.value("VALID_PHASES"))
    phase_set = set(valid_phases)
    phase_index = {phase: i for i, phase in enumerate(valid_phases)}

    labels: Dict[str, str] = dict(plan_state.value("PHASE_LABELS"))
    label_lines = plan_state.dict_key_lines("PHASE_LABELS")

    terminal_phases = set(plan_state.value("TERMINAL_PHASES"))
    creation_phases = set(plan_state.value("CREATION_PHASES"))

    # ``ready`` is the historical spelling of ``queued``; both names come
    # out of the code, so the alias is not a hand-written fact.
    alias_of: Dict[str, str] = {}
    queued = vocabulary.value("QUEUED")
    legacy_ready = vocabulary.value("LEGACY_READY")
    if legacy_ready in phase_set and queued in phase_set:
        alias_of[legacy_ready] = queued

    # The phases the map actually draws.  ``ready`` is only a legacy
    # *input* alias (backend/plan_state.py:566-583 documents that
    # ``queued`` is the only waiting phase and that the write path no
    # longer produces ``ready``), so it is not a node of the flow.
    flow_phases = [phase for phase in valid_phases if phase not in alias_of]

    # -- stages ---------------------------------------------------------

    owner: Dict[str, str] = {}
    for stage in STAGE_ORDER:
        for phase in STAGE_MEMBERS.get(stage, []):
            if phase in owner:
                raise SystemExit(
                    "phase {!r} is in both {!r} and {!r}".format(phase, owner[phase], stage)
                )
            owner[phase] = stage
    missing = [p for p in flow_phases if p not in owner]
    if missing:
        raise SystemExit("phases with no stage: {}".format(missing))
    extra = [p for p in owner if p not in phase_set]
    if extra:
        raise SystemExit("stage members that are not valid phases: {}".format(extra))
    # VALID_PHASES has 39 entries; one of them (``ready``) is a historical
    # input alias and is not drawn, so the stages own 38 phases.
    if len(owner) != 38:
        raise SystemExit("expected 38 phases across the stages, got {}".format(len(owner)))
    for stage in STAGE_ORDER:
        if stage in META_STAGES:
            if STAGE_MEMBERS.get(stage):
                raise SystemExit("meta stage {!r} must not hold phases".format(stage))
        elif not STAGE_MEMBERS.get(stage):
            raise SystemExit("stage {!r} holds no phase".format(stage))

    # The stages that may start the executor: the ones that own at least
    # one of the phases the backend allows ``/start`` from.  A stage that
    # owns none of them cannot jump into 执行 -- the plan has to be queued
    # first.  The set is derived from the phases, so it cannot drift away
    # from the backend's own list.
    execution_start_stages = set()
    for phase in EXECUTION_START_SOURCE_PHASES:
        if phase not in owner:
            raise SystemExit(
                "EXECUTION_START_SOURCE_PHASES names an unknown phase: {!r}".format(phase)
            )
        execution_start_stages.add(owner[phase])

    annotations = read_annotations()
    # Two phases share a product label with another phase (both
    # ``verification`` and ``verify_first_pass`` are "初次验证"), and
    # ``ready`` is the historical spelling of ``queued``.  The map shows
    # a readable label; the product label stays next to it so the reader
    # can see what the product really calls the phase.
    label_overrides: Dict[str, str] = dict(
        annotations.get("phase_label_overrides", {})
    )
    for phase, override in label_overrides.items():
        if phase not in phase_set:
            raise SystemExit(
                "phase_label_overrides names an unknown phase: {!r}".format(phase)
            )
        if not isinstance(override, str) or not override.strip():
            raise SystemExit(
                "phase_label_overrides[{!r}] is not a non-empty string".format(phase)
            )

    stage_descriptions = dict(annotations.get("stages", {}))

    stages = []
    for stage in STAGE_ORDER:
        meta = STAGE_META[stage]
        desc = meta["desc"]
        override = stage_descriptions.get(stage)
        if isinstance(override, dict) and override.get("desc"):
            desc = override["desc"]
        stages.append(
            {
                "id": stage,
                "label": meta["label"],
                "desc": desc,
                "color": meta["color"],
                "kind": meta["kind"],
                "phases": list(STAGE_MEMBERS.get(stage, [])),
            }
        )

    # -- macro positions -------------------------------------------------

    positions = dict(annotations.get("macro_positions", {}))
    if set(positions) != set(STAGE_ORDER):
        raise SystemExit(
            "macro_positions must cover every stage exactly: missing {}, unexpected {}".format(
                sorted(set(STAGE_ORDER) - set(positions)),
                sorted(set(positions) - set(STAGE_ORDER)),
            )
        )
    for stage in stages:
        spot = positions[stage["id"]]
        stage["x"] = float(spot["x"])
        stage["y"] = float(spot["y"])

    # The layout is a preset, so the coordinates are checked against the
    # shape they are supposed to have: three rows, the first two of them a
    # Z (the second one read right to left), and the branch stage on the
    # side.  A layout that drifts away from this is a layout nobody can
    # read, so it is a build failure and not a warning.
    by_id = {stage["id"]: stage for stage in stages}
    covered = [stage for row in MACRO_ROWS for stage in row]
    covered += list(MACRO_SIDE_STAGES)
    if sorted(covered) != sorted(STAGE_ORDER):
        raise SystemExit(
            "MACRO_ROWS + MACRO_SIDE_STAGES must cover every stage exactly once"
        )
    row_ys = []
    for index, row in enumerate(MACRO_ROWS):
        ys = {by_id[stage]["y"] for stage in row}
        if len(ys) != 1:
            raise SystemExit(
                "macro_positions: row {} must sit on one line, got y={}".format(
                    index, sorted(ys)
                )
            )
        row_ys.append(ys.pop())
        xs = [by_id[stage]["x"] for stage in row]
        direction = MACRO_ROW_DIRECTION[index]
        if direction == "ltr":
            ordered = all(b > a for a, b in zip(xs, xs[1:]))
        else:
            ordered = all(b < a for a, b in zip(xs, xs[1:]))
        if not ordered:
            raise SystemExit(
                "macro_positions: row {} must run {} (x={})".format(
                    index, direction, xs
                )
            )
    if any(b <= a for a, b in zip(row_ys, row_ys[1:])):
        raise SystemExit("macro_positions: the rows must be stacked top to bottom")
    for stage in MACRO_SIDE_STAGES:
        if by_id[stage]["y"] <= row_ys[-1]:
            raise SystemExit(
                "macro_positions: {!r} is a side lane below the last row".format(stage)
            )
    if by_id["execution"]["x"] >= by_id["verification"]["x"]:
        raise SystemExit(
            "macro_positions: the loop must read left to right (execution first)"
        )
    if by_id["start"]["x"] != min(s["x"] for s in stages if s["id"] != "blocked"):
        raise SystemExit("macro_positions: 'start' must be the leftmost stage")
    for index, row in enumerate(MACRO_ROWS):
        for stage in row:
            by_id[stage]["macro_row"] = index
    for stage in MACRO_SIDE_STAGES:
        by_id[stage]["macro_row"] = -1

    # -- phases ---------------------------------------------------------

    phase_descriptions = dict(annotations.get("phases", {}))

    phases = []
    for phase in flow_phases:
        phases.append(
            {
                "id": phase,
                "label": label_overrides.get(phase, labels.get(phase, phase)),
                "product_label": labels.get(phase, phase),
                "stage": owner[phase],
                "desc": phase_descriptions.get(phase, ""),
                "file": "backend/plan_state.py",
                "line": label_lines.get(phase, plan_state.lineno["VALID_PHASES"]),
                "terminal": phase in terminal_phases,
                "creation": phase in creation_phases,
            }
        )

    # -- edges ----------------------------------------------------------

    edge_kinds: Dict[Tuple[str, str], set] = {}
    tables = [
        ("main", "PHASE_TRANSITIONS"),
        ("verification", "VERIFICATION_PHASE_TRANSITIONS"),
        ("dedicated", "DEDICATED_PHASE_TRANSITIONS"),
    ]
    for kind, table in tables:
        transitions: Dict[str, List[str]] = plan_state.value(table)
        for source, targets in transitions.items():
            if source not in phase_set:
                raise SystemExit("{}: source {!r} is not a valid phase".format(table, source))
            for target in targets:
                if target not in phase_set:
                    raise SystemExit("{}: target {!r} is not a valid phase".format(table, target))
                # An edge that names the historical alias names the same
                # phase twice: ``ready`` is ``queued`` (backend/
                # phase_vocabulary.py:56-59), so the map does not draw it
                # -- a node the map has no room for would be a lie.  The
                # reason is recorded, so a reader can see what the table
                # has and the map does not.
                alias = source if source in alias_of else None
                if alias is None and target in alias_of:
                    alias = target
                if alias is not None:
                    skipped.append(
                        "edge {} -> {} is not drawn: {} is the historical "
                        "alias of {}".format(
                            source, target, alias, alias_of[alias]
                        )
                    )
                    continue
                edge_kinds.setdefault((source, target), set()).add(kind)

    edges = []
    for (source, target), kinds in sorted(
        edge_kinds.items(), key=lambda item: (phase_index[item[0][0]], phase_index[item[0][1]])
    ):
        edges.append(
            {
                "source": source,
                "target": target,
                "kinds": [kind for kind in EDGE_KINDS if kind in kinds],
            }
        )

    # -- stage edges ----------------------------------------------------

    pair_kinds: Dict[Tuple[str, str], set] = {}
    pair_counts: Dict[Tuple[str, str], int] = {}
    suppressed_hits: set = set()
    for edge in edges:
        source_stage = owner[edge["source"]]
        target_stage = owner[edge["target"]]
        if source_stage == target_stage:
            continue
        # The target shape of the flow: the plan enters the queue and
        # waits there, instead of jumping straight into the
        # verification sub-machine.  The edge is subtracted here, from
        # the *code-derived* edges, and the target-form replacement is
        # added by ``CURATED_STAGE_EDGES`` above.
        if (source_stage, target_stage) in TARGET_FORM_SUPPRESSED_STAGE_EDGES:
            suppressed_hits.add((source_stage, target_stage))
            skipped.append(
                "stage edge {} -> {} is not drawn: the target form goes "
                "through the queue".format(source_stage, target_stage)
            )
            continue
        # The executor only starts from the phases in
        # ``EXECUTION_START_SOURCE_PHASES`` (backend/server.py:5675), so a
        # stage that owns none of them cannot go straight into 执行: the
        # task list has to be queued first.  The transition table has the
        # row (``prd_approved -> executing`` and its three siblings), but
        # walking it is refused by the backend -- those four stage edges
        # are artefacts of the table, not steps of the journey.
        if target_stage == "execution" and source_stage not in execution_start_stages:
            continue
        key = (source_stage, target_stage)
        pair_counts[key] = pair_counts.get(key, 0) + 1
        pair_kinds.setdefault(key, set()).update(edge["kinds"])

    # A suppression that no longer matches anything is stale: the code
    # stopped offering the direct jump, so the suppression can go.  It is
    # reported (not fatal) because the review of the target form is a
    # human decision.
    for pair in TARGET_FORM_SUPPRESSED_STAGE_EDGES:
        if pair not in suppressed_hits:
            skipped.append(
                "the suppression of the stage edge {} -> {} matches nothing "
                "in the code any more: re-check the target form and drop "
                "the suppression".format(*pair)
            )

    stage_index = {stage: i for i, stage in enumerate(STAGE_ORDER)}
    stage_edges = []
    for (source, target), kinds in sorted(
        pair_kinds.items(), key=lambda item: (stage_index[item[0][0]], stage_index[item[0][1]])
    ):
        stage_edges.append(
            {
                "source": source,
                "target": target,
                "kinds": [kind for kind in EDGE_KINDS if kind in kinds],
                "count": pair_counts[(source, target)],
                "label": "",
                "desc": "",
            }
        )

    for curated in CURATED_STAGE_EDGES:
        key = (curated["source"], curated["target"])
        for edge in stage_edges:
            if (edge["source"], edge["target"]) == key:
                edge["kinds"] = sorted(
                    set(edge["kinds"]) | set(curated["kinds"]),
                    key=lambda kind: EDGE_KINDS.index(kind),
                )
                edge["label"] = curated["label"]
                edge["desc"] = curated["desc"]
                break
        else:
            stage_edges.append(
                {
                    "source": curated["source"],
                    "target": curated["target"],
                    "kinds": list(curated["kinds"]),
                    "count": 0,
                    "label": curated["label"],
                    "desc": curated["desc"],
                }
            )

    # -- stage edge roles ------------------------------------------------

    # Every stage edge says what it *means* for the journey: one step
    # forward, a jump ahead, one of the two edges that close the
    # iteration loop -- or a move a person makes.  The role is derived
    # from the stage order, so a stage that moves cannot silently
    # change the meaning of an edge.
    #
    # The "manual" role wins over the direction: a move the operator
    # makes stays a manual move whether it goes forward (stop the plan)
    # or backwards (send a document back to its review).
    def stage_edge_role(source: str, target: str) -> str:
        if (source, target) in MANUAL_STAGE_EDGES:
            return "manual"
        if (source, target) in LOOP_STAGE_EDGES:
            return "loop"
        source_index = stage_index[source]
        target_index = stage_index[target]
        if target_index == source_index + 1:
            return "forward"
        if target_index > source_index:
            return "skip"
        return "back"

    seen_pairs = set()
    for edge in stage_edges:
        key = (edge["source"], edge["target"])
        if key in seen_pairs:
            raise SystemExit(
                "duplicate stage edge: {} -> {}".format(key[0], key[1])
            )
        seen_pairs.add(key)
        role = stage_edge_role(key[0], key[1])
        if role not in STAGE_EDGE_ROLES:
            raise SystemExit("unknown stage edge role: {!r}".format(role))
        edge["role"] = role

    # The backwards edges the transition table can produce are drawn --
    # but as manual edges, because a way back is a permission the
    # operator has, not a step of the journey.  The set is checked
    # against ``BACKWARD_STAGE_EDGES``, so a new backwards transition in
    # the backend fails the build instead of quietly leaving the map.
    drawn_pairs = {(edge["source"], edge["target"]) for edge in stage_edges}
    backward = sorted(
        (edge["source"], edge["target"])
        for edge in stage_edges
        if stage_index[edge["target"]] < stage_index[edge["source"]]
        and (edge["source"], edge["target"]) not in LOOP_STAGE_EDGES
    )
    if backward != sorted(BACKWARD_STAGE_EDGES):
        raise SystemExit(
            "the backwards stage edges must be exactly {}, got {}".format(
                sorted(BACKWARD_STAGE_EDGES), backward
            )
        )

    # The manual edges are the tripwire in the other direction: every
    # manual edge has to be in the graph (a manual move that quietly
    # disappeared is a lie), and every manual edge has to be drawn as
    # manual (a manual move drawn as an automatic one is a lie too).
    manual_drawn = sorted(
        (edge["source"], edge["target"])
        for edge in stage_edges
        if edge["role"] == "manual"
    )
    if manual_drawn != sorted(MANUAL_STAGE_EDGES):
        raise SystemExit(
            "the manual stage edges must be exactly {}, got {}".format(
                sorted(MANUAL_STAGE_EDGES), manual_drawn
            )
        )
    missing_manual = sorted(set(MANUAL_STAGE_EDGES) - drawn_pairs)
    if missing_manual:
        raise SystemExit(
            "the manual stage edges {} are not in the graph at all".format(
                missing_manual
            )
        )

    loop_pairs = sorted(
        (edge["source"], edge["target"])
        for edge in stage_edges
        if edge["role"] == "loop"
    )
    if loop_pairs != sorted(LOOP_STAGE_EDGES):
        raise SystemExit(
            "the loop edges must be exactly {}, got {}".format(
                sorted(LOOP_STAGE_EDGES), loop_pairs
            )
        )

    # The four "straight into 执行" jumps out of the preparation stages
    # are not steps of the journey: the backend refuses to start the
    # executor from there.  The map must not draw them at all.
    drawn_pairs = {(edge["source"], edge["target"]) for edge in stage_edges}
    for pair in UNREACHABLE_EXECUTION_STAGE_EDGES:
        if pair in drawn_pairs:
            raise SystemExit(
                "the map must not draw the unreachable edge {} -> {}".format(*pair)
            )

    # -- structural nodes -----------------------------------------------

    annotated_nodes = dict(annotations.get("structural_nodes", {}))
    if sorted(annotated_nodes) != sorted(STRUCTURAL_NODE_IDS):
        raise SystemExit(
            "annotations.structural_nodes must be exactly {} (got {})".format(
                STRUCTURAL_NODE_IDS, sorted(annotated_nodes)
            )
        )

    facts = build_facts(
        concurrency,
        capacity,
        scheduler_config,
        server,
        executor,
        phases_module,
        vp_split,
        skipped,
    )

    structural_nodes = []
    for node_id in STRUCTURAL_NODE_IDS:
        entry = annotated_nodes[node_id]
        if "stage" not in entry:
            raise SystemExit("structural node {!r} has no stage".format(node_id))
        if entry["stage"] not in STAGE_META:
            raise SystemExit("structural node {!r} points at an unknown stage".format(node_id))
        # The citation is checked against the file it points at: a map
        # whose evidence has drifted is worse than no map.
        cited = citation(entry["file"], entry["line"], entry.get("anchor"))
        node = {
            "id": node_id,
            "label": entry["label"],
            "stage": entry["stage"],
            "desc": entry.get("desc", ""),
            "file": cited["file"],
            "line": cited["line"],
            "facts": facts["structural"].get(node_id, []),
        }
        # A historical node says so in the published map too -- a reader
        # must be able to see that the entry describes something the
        # program no longer does.
        if "status" in entry:
            node["status"] = entry["status"]
        structural_nodes.append(node)

    # -- reachability ----------------------------------------------------
    #
    # The citation check above proves the pointer still *exists*.  This
    # one proves the module it names is part of the running program: a
    # map that cites a module nothing can reach describes a program that
    # does not exist.  It runs here -- after the citations are checked,
    # as its own step -- so both the generate path and ``--check`` fail
    # on exactly the same problem, with exactly the same message.
    unreachable = check_annotation_reachability(
        annotations, REPO_ROOT / "backend", PRODUCTION_ENTRIES
    )
    if unreachable:
        raise SystemExit(
            "annotations cite backend modules no production entry point can "
            "reach:\n  " + "\n  ".join(unreachable)
        )

    # -- structural edges -----------------------------------------------

    structural_edges = []
    for edge in annotations.get("structural_edges", []):
        for side in ("source", "target"):
            endpoint = edge[side]
            if endpoint not in phase_set and endpoint not in STRUCTURAL_NODE_IDS:
                raise SystemExit(
                    "structural edge endpoint {!r} is neither a phase nor a structural node".format(
                        endpoint
                    )
                )
        serialized_edge = {
            "source": edge["source"],
            "target": edge["target"],
            "label": edge.get("label", ""),
            "desc": edge.get("desc", ""),
        }
        if "status" in edge:
            serialized_edge["status"] = edge["status"]
        structural_edges.append(serialized_edge)

    # -- workflows ------------------------------------------------------

    annotated_workflows = list(annotations.get("workflows", []))
    workflow_ids = [w["id"] for w in annotated_workflows]
    if workflow_ids != WORKFLOW_IDS:
        raise SystemExit(
            "annotations.workflows must be exactly {} in order (got {})".format(
                WORKFLOW_IDS, workflow_ids
            )
        )
    stage_ids = set(STAGE_ORDER)
    for workflow in annotated_workflows:
        target = workflow["target"]
        if target not in phase_set and target not in stage_ids and target not in STRUCTURAL_NODE_IDS:
            raise SystemExit("workflow {!r} points at an unknown target {!r}".format(workflow["id"], target))
        workflow["stage"] = owner.get(target) or (
            target if target in stage_ids else next(n["stage"] for n in structural_nodes if n["id"] == target)
        )

    # -- the facts of the stages ----------------------------------------

    stage_facts: Dict[str, List[Dict[str, str]]] = {stage: [] for stage in STAGE_ORDER}

    def add(stage: str, label: str, value: Any) -> None:
        stage_facts[stage].append({"label": label, "value": str(value)})

    creation_phases_list = plan_state.value("CREATION_PHASES")
    add("tasks", "创建相位数（代码真源）", len(creation_phases_list))
    add("plan_review", "验证任务列表审阅", "人工门：verification_plan_review")
    add("queue", "唯一等待相位", "{}（{}）".format(queued, vocabulary.lineno["QUEUED"]))
    add("execution", "调度器动作闭集", " / ".join(engine.value("ACTIONS")))
    add("execution", "tick 相位序", " → ".join(engine.value("TICK_PHASES")))
    add(
        "execution",
        "允许开始执行的源相位（server.py:{}）".format(
            server.lineno["_EXECUTION_START_SOURCE_PHASES"]
        ),
        " / ".join(EXECUTION_START_SOURCE_PHASES),
    )
    reasons, why = optional(policy, "REASONS")
    if reasons is None:
        skipped.append("plan_scheduler/policy.REASONS: {}".format(why))
    else:
        add("queue", "拒绝理由词表", "{} 个闭集词".format(len(reasons)))
    fix_priority, why = optional(policy, "FRAMEWORK_FIX_PRIORITY")
    ordinary_priority, why2 = optional(policy, "ORDINARY_MIN_PRIORITY")
    if fix_priority is None or ordinary_priority is None:
        skipped.append("plan_scheduler/policy priority: {}".format(why or why2 or "missing"))
    else:
        add("blocked", "框架修复车道优先级", "{}（普通计划 {}）".format(fix_priority, ordinary_priority))
    statuses, why = optional(executor, "ALLOWED_STATUSES")
    if statuses is None:
        skipped.append("verification_executor.ALLOWED_STATUSES: {}".format(why))
    else:
        add("verification", "裁决状态闭集", " / ".join(statuses))
    rounds, why = optional(server, "DEFAULT_MAX_VERIFICATION_ROUNDS")
    if rounds is None:
        skipped.append("server.DEFAULT_MAX_VERIFICATION_ROUNDS: {}".format(why))
    else:
        add(
            "verification",
            "默认验证轮数上限 · 单计划可在 /start 传 max_rounds 覆盖"
            "（backend/server.py:4168-4177），{} 只是默认（预算按验证点数量推导，backend/verification_round_budget.py:67）".format(rounds),
            rounds,
        )
    repairs, why = optional(orchestrator, "_MAX_SAME_FINGERPRINT_REPAIRS")
    if repairs is None:
        skipped.append("verification/orchestrator._MAX_SAME_FINGERPRINT_REPAIRS: {}".format(why))
    else:
        add("verification", "同指纹修复上限", repairs)
    all_statuses = base_drift.value("ALL_STATUSES")
    events = base_drift.value("EVENT_BY_STATUS")
    add("blocked", "唯一阻塞的 base drift 状态", "conflicts")
    add("blocked", "状态 → 事件名映射", "{} 个稳定事件名".format(len(events)))
    add("terminal", "终态数", len(plan_state.value("TERMINAL_PHASES")))
    max_retries, why = optional(retry_budget, "MAX_RETRIES")
    if max_retries is None:
        skipped.append("postprocess/retry_budget.MAX_RETRIES: {}".format(why))
    else:
        add("postprocess", "收尾续跑上限", max_retries)

    graph: Dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "source_hash": {
            "plan_state.py": sha256_of(plan_state.path),
            "base_drift.py": sha256_of(base_drift.path),
            "engine.py": sha256_of(engine.path),
            "provider_concurrency.py": sha256_of(concurrency.path),
            "plan_scheduler/capacity.py": sha256_of(capacity.path),
        },
        "stages": stages,
        "stage_of": owner,
        "phases": phases,
        "edges": edges,
        "stage_edges": stage_edges,
        "structural_nodes": structural_nodes,
        "structural_edges": structural_edges,
        "workflows": annotated_workflows,
        "facts": facts,
        "stage_facts": stage_facts,
        "stats": {
            "phase_count": len(phases),
            "edge_count": len(edges),
            "stage_count": len(stages),
            "structural_node_count": len(structural_nodes),
            "workflow_count": len(annotated_workflows),
            "stage_edge_count": len(stage_edges),
        },
    }
    return graph, skipped


def serialize(graph: Dict[str, Any]) -> str:
    return json.dumps(graph, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def first_difference(expected: str, actual: str) -> str:
    """Summarise the first place two serialisations disagree."""
    exp_lines = expected.split("\n")
    act_lines = actual.split("\n")
    for i, (exp, act) in enumerate(zip(exp_lines, act_lines), start=1):
        if exp != act:
            return "line {}:\n  expected: {}\n  actual:   {}".format(i, exp.strip(), act.strip())
    if len(exp_lines) != len(act_lines):
        return "line {}: expected {} lines, got {}".format(
            min(len(exp_lines), len(act_lines)) + 1, len(exp_lines), len(act_lines)
        )
    return "no textual difference (should not happen)"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="compare the regenerated graph with the committed one; exit 1 if stale",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=OUT_PATH,
        help="where to write graph.json (default: docs/framework-map/graph.json)",
    )
    args = parser.parse_args(argv)

    graph, skipped = build_graph()
    payload = serialize(graph)

    for note in skipped:
        print("skipped fact: {}".format(note), file=sys.stderr)

    if args.check:
        if not args.out.exists():
            print("missing {}".format(args.out), file=sys.stderr)
            return 1
        actual = args.out.read_text(encoding="utf-8")
        if actual != payload:
            print("graph.json is stale:", file=sys.stderr)
            print(first_difference(payload, actual), file=sys.stderr)
            return 1
        print(
            "graph.json is up to date ({} phases, {} edges, {} stages)".format(
                graph["stats"]["phase_count"],
                graph["stats"]["edge_count"],
                graph["stats"]["stage_count"],
            )
        )
        return 0

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(payload, encoding="utf-8")
    print(
        "wrote {} ({} phases, {} edges, {} stages, {} structural nodes, {} workflows)".format(
            args.out,
            graph["stats"]["phase_count"],
            graph["stats"]["edge_count"],
            graph["stats"]["stage_count"],
            graph["stats"]["structural_node_count"],
            graph["stats"]["workflow_count"],
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
