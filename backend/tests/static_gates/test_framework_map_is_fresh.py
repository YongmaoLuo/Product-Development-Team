"""The framework map must match the source it is generated from.

``docs/framework-map/graph.json`` is produced by
``scripts/generate_framework_map.py``, which reads the phase vocabulary and
the transition tables out of ``backend/plan_state.py`` (and a few sibling
modules) with :mod:`ast`.  If those tables change and the map is not
regenerated, the published documentation silently describes a workflow that
no longer exists -- so the map is a build artefact, and a stale one is a
failure, not a warning.

The check runs the generator's own ``--check`` mode as a subprocess: it uses
the repository's Python (not the test runner's interpreter) and exercises
exactly the command a developer would run.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
GENERATOR = REPO_ROOT / "scripts" / "generate_framework_map.py"
GRAPH_JSON = REPO_ROOT / "docs" / "framework-map" / "graph.json"
ANNOTATIONS_JSON = REPO_ROOT / "docs" / "framework-map" / "annotations.json"

STAGE_COUNT = 13
PHASE_COUNT = 37
STRUCTURAL_NODE_COUNT = 10
STRUCTURAL_EDGE_COUNT = 12
WORKFLOW_COUNT = 9
STAGE_EDGE_COUNT = 34
FORWARD_EDGE_COUNT = 8
SKIP_EDGE_COUNT = 11
LOOP_EDGE_COUNT = 2
MANUAL_EDGE_COUNT = 13

#: The edges a person triggers by hand: the ten ways back and the three
#: operator stops.  They are drawn as dashed lines.
MANUAL_STAGE_EDGES = [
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
    ("queue", "terminal"),
    ("plan_review", "terminal"),
    ("blocked", "terminal"),
]


def _payload() -> dict:
    return json.loads(GRAPH_JSON.read_text(encoding="utf-8"))


def test_generator_check_passes():
    """``--check`` must agree with the committed graph.json."""
    result = subprocess.run(
        [sys.executable, str(GENERATOR), "--check"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        "docs/framework-map/graph.json is stale; run "
        "`python3 scripts/generate_framework_map.py` and commit the result.\n"
        "stdout:\n{0}\nstderr:\n{1}".format(result.stdout, result.stderr)
    )


def test_graph_json_shape():
    """The map is thirteen stages over thirty-eight phases."""
    payload = _payload()
    assert payload["schema"] == 2
    assert payload["stats"]["phase_count"] == PHASE_COUNT
    assert payload["stats"]["stage_count"] == STAGE_COUNT
    assert len(payload["stages"]) == STAGE_COUNT
    assert len(payload["phases"]) == PHASE_COUNT
    assert len(payload["structural_nodes"]) == STRUCTURAL_NODE_COUNT
    assert len(payload["workflows"]) == WORKFLOW_COUNT
    assert payload["stats"]["stage_edge_count"] == STAGE_EDGE_COUNT
    assert len(payload["stage_edges"]) == STAGE_EDGE_COUNT


def test_every_phase_belongs_to_exactly_one_stage():
    """The stage table covers the phase vocabulary once and only once."""
    payload = _payload()
    stage_of = payload["stage_of"]
    phase_ids = {phase["id"] for phase in payload["phases"]}
    assert set(stage_of) == phase_ids
    assert len(stage_of) == PHASE_COUNT
    for phase in payload["phases"]:
        assert phase["stage"] in {stage["id"] for stage in payload["stages"]}
        assert stage_of[phase["id"]] == phase["stage"]


def test_structural_edges_point_at_real_nodes():
    """Every structural edge endpoint exists."""
    payload = _payload()
    known = {phase["id"] for phase in payload["phases"]}
    known |= {node["id"] for node in payload["structural_nodes"]}
    assert payload["structural_edges"], "the map must draw the inside of 执行 / 验证"
    for edge in payload["structural_edges"]:
        assert edge["source"] in known, edge
        assert edge["target"] in known, edge


def test_macro_layout_is_a_z_with_the_loop_below():
    """The macro picture: a Z at the top, the iteration loop below it.

    The layout is a hand-written preset, so its shape is part of the
    contract: the preparation phase is two rows that snake (the first row
    reads left to right, the second right to left), the iteration loop
    sits on the row below and reads left to right, and the branch stage
    hangs off the side.
    """
    payload = _payload()
    stages = payload["stages"]

    rows = {}
    for stage in stages:
        rows.setdefault(stage["y"], []).append(stage)
    heights = sorted(rows)
    assert len(heights) == 4, heights

    top = rows[heights[0]]
    assert [s["id"] for s in top] == ["start", "interview", "prd", "arch", "test"]
    assert [s["x"] for s in top] == sorted(s["x"] for s in top), "row 1 must read left to right"

    second = rows[heights[1]]
    assert [s["id"] for s in second] == ["tasks", "plan_review", "queue"]
    xs = [s["x"] for s in second]
    assert xs == sorted(xs, reverse=True), "row 2 must read right to left -- that is the Z"

    third = rows[heights[2]]
    assert [s["id"] for s in third] == [
        "execution", "verification", "postprocess", "terminal"
    ]
    assert [s["x"] for s in third] == sorted(s["x"] for s in third), "the loop reads left to right"

    side = rows[heights[3]]
    assert [s["id"] for s in side] == ["blocked"], "the branch stage is the side lane"

    by_id = {stage["id"]: stage for stage in stages}
    assert by_id["execution"]["x"] < by_id["verification"]["x"]
    assert by_id["start"]["x"] == min(
        s["x"] for s in stages if s["id"] != "blocked"
    ), "start is the head of the journey"


def test_concurrency_numbers_come_from_the_code():
    """The run view's numbers are the code's numbers."""
    payload = _payload()
    rows = {row["id"]: row for row in payload["facts"]["concurrency"]}
    # The repair lane is not a lane of its own: the repair tasks run in
    # the execution agent pool, so there is no separate "修复" row.
    assert "repair" not in rows, sorted(rows)
    assert rows["execution"]["limits"][0]["value"] == 5
    assert rows["execution"]["limits"][1]["value"] == 5
    fix = {limit["label"]: limit["value"] for limit in rows["scheduler"]["limits"]}
    assert fix["框架修复车道 · 全局同时活跃 · 默认"] == 2
    assert fix["框架修复车道 · 每仓库上限 · 默认"] == 2
    assert fix["框架修复车道 · 超额订阅 · 默认"] == 1
    assert "全局容量（同时运行的计划）· 默认" in fix
    assert fix["全局容量（同时运行的计划）· 默认"] == 4
    rounds = [
        limit
        for limit in rows["verification"]["limits"]
        if limit["label"].startswith("默认验证轮数上限")
    ]
    assert len(rounds) == 1, rows["verification"]["limits"]
    assert rounds[0]["value"] == 4
    assert "max_rounds" in rounds[0]["label"], rounds[0]["label"]


def test_stage_edges_carry_a_role():
    """Every macro edge says what it means for the journey."""
    payload = _payload()
    roles = {"forward", "skip", "loop", "manual"}
    pairs = [(edge["source"], edge["target"]) for edge in payload["stage_edges"]]
    assert len(pairs) == len(set(pairs)), "a stage edge is drawn twice"
    for edge in payload["stage_edges"]:
        assert edge["role"] in roles, edge
    loops = sorted(
        (edge["source"], edge["target"])
        for edge in payload["stage_edges"]
        if edge["role"] == "loop"
    )
    assert loops == [("execution", "verification"), ("verification", "execution")], loops
    # PRD can go straight to the verification task list -- the dedicated
    # branch has to be visible in the macro map.
    dedicated = [
        edge
        for edge in payload["stage_edges"]
        if (edge["source"], edge["target"]) == ("prd", "tasks")
    ]
    assert len(dedicated) == 1, "the PRD -> tasks branch is missing"
    assert "dedicated" in dedicated[0]["kinds"], dedicated[0]


def test_the_map_does_not_draw_unreachable_execution_edges():
    """准备阶段不能直接跳进执行 —— 后端不认这四条转移。

    ``backend/server.py:5534`` names the phases the executor may be
    started from (``_EXECUTION_START_SOURCE_PHASES``): the plan has to be
    queued first, and ``/start`` insists on a ``tasks.json``.  The
    transition table still carries the rows (``prd_approved ->
    executing`` and its three siblings), so the map has to drop them -- an
    edge that promises a jump the backend refuses is worse than a missing
    edge.
    """
    payload = _payload()
    pairs = {(edge["source"], edge["target"]) for edge in payload["stage_edges"]}
    for source in ("prd", "arch", "test", "tasks"):
        assert (source, "execution") not in pairs, (
            "{} -> execution cannot be executed: the plan has to be "
            "queued first".format(source)
        )
    into_execution = sorted(
        (edge["source"], edge["target"])
        for edge in payload["stage_edges"]
        if edge["target"] == "execution"
    )
    assert into_execution == [
        ("queue", "execution"),
        ("terminal", "execution"),
        ("verification", "execution"),
    ], into_execution


def test_the_backward_edges_are_drawn_as_manual_moves():
    """回退边要画，但画成虚线：那是操作者的动作，不是流程的一步。

    A backwards move is not a step of the journey -- it is a permission
    the state machine grants to an operator (re-run, re-queue, send a
    document back to its own review).  The map keeps the relation (it is
    real) and marks it as manual, so the reader can tell the flow from
    the operator's escape hatches.

    The ten ways back are exactly the transitions the transition table
    can walk backwards; a *new* backwards transition in the backend has to
    fail the build instead of quietly leaving the map.
    """
    payload = _payload()
    back = [
        edge
        for edge in payload["stage_edges"]
        if edge["role"] == "back"
    ]
    assert back == [], back
    ways_back = [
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
    pairs = {(edge["source"], edge["target"]) for edge in payload["stage_edges"]}
    for pair in ways_back:
        assert pair in pairs, "the way back {} must stay in the map".format(pair)
        edge = next(
            edge
            for edge in payload["stage_edges"]
            if (edge["source"], edge["target"]) == pair
        )
        assert edge["role"] == "manual", edge


def test_the_manual_edges_are_exactly_the_operator_moves():
    """实线是自动流转，虚线是手动操作：手动边只有这 13 条。

    Ten of them are the ways back (the state machine's permissions), three
    of them are the operator's own stops (``queued -> stopped``,
    ``verification_plan_review -> stopped`` and
    ``blocked_on_framework_fix -> stopped``).  Everything else the map
    draws is done by the machine, and is drawn as a solid line.
    """
    payload = _payload()
    manual = sorted(
        (edge["source"], edge["target"])
        for edge in payload["stage_edges"]
        if edge["role"] == "manual"
    )
    assert manual == sorted(MANUAL_STAGE_EDGES), manual
    assert len(manual) == MANUAL_EDGE_COUNT, len(manual)


def test_the_stage_edges_are_only_the_flow():
    """The flow is 34 edges: 8 steps forward, 11 jumps, 2 loops, 13 manual."""
    payload = _payload()
    roles = [edge["role"] for edge in payload["stage_edges"]]
    assert len(payload["stage_edges"]) == STAGE_EDGE_COUNT, len(payload["stage_edges"])
    assert roles.count("forward") == FORWARD_EDGE_COUNT, roles.count("forward")
    assert roles.count("skip") == SKIP_EDGE_COUNT, roles.count("skip")
    assert roles.count("loop") == LOOP_EDGE_COUNT, roles.count("loop")
    assert roles.count("manual") == MANUAL_EDGE_COUNT, roles.count("manual")
    pairs = {(edge["source"], edge["target"]) for edge in payload["stage_edges"]}
    assert ("prd", "tasks") in pairs, "the PRD -> tasks branch must stay"
    assert ("queue", "execution") in pairs, "the queue -> execution step must stay"


def test_the_verification_task_list_enters_the_queue_before_verification():
    """目标形态：验证任务列表审核通过后先排队，调度器准入后才启动验证。

    The map draws the *target* shape of the flow: a plan that passed
    the verification task list review waits in the scheduler's inbox
    (``plan_review -> queue``) instead of jumping straight into the
    verification sub-machine.  The direct ``plan_review ->
    verification`` edge is therefore not drawn -- it is the shape the
    code has today, not the shape the framework is moving to
    (in-flight branch ``feat/verification-queue-admission``).
    """
    payload = _payload()
    pairs = {(edge["source"], edge["target"]) for edge in payload["stage_edges"]}
    assert ("plan_review", "queue") in pairs, (
        "the verification task list must be admitted through the queue"
    )
    assert ("plan_review", "verification") not in pairs, (
        "the direct plan_review -> verification edge must not be drawn: "
        "the target form goes through the queue"
    )
    edge = next(
        edge
        for edge in payload["stage_edges"]
        if (edge["source"], edge["target"]) == ("plan_review", "queue")
    )
    assert edge["role"] == "forward", edge
    assert edge["label"], "the queue admission edge must explain itself"


def test_phase_labels_are_readable_and_keep_the_product_label():
    """Two phases share a product label, so the map overrides the display."""
    payload = _payload()
    phases = {phase["id"]: phase for phase in payload["phases"]}
    assert phases["verification"]["label"] == "待验证"
    assert phases["verification"]["product_label"] == "初次验证"
    assert "ready" not in phases
    assert phases["queued"]["label"] == "排队中"


def test_the_historical_alias_is_not_drawn_anywhere():
    """``ready`` 是 ``queued`` 的历史输入别名，地图上不再有它。

    ``ready`` stays in ``VALID_PHASES`` so that old rows on disk stay
    readable, but the write path never produces it any more (the read
    path normalises it to ``queued``), so the map does not draw it -- a
    phase the reader cannot find is worse than a missing one.  The
    alias is gone from the edges as well: an edge that names it names
    the same phase twice.
    """
    payload = _payload()
    assert "ready" not in {phase["id"] for phase in payload["phases"]}
    for edge in payload["edges"]:
        assert edge["source"] != "ready", edge
        assert edge["target"] != "ready", edge
    assert "ready" not in payload["stage_of"]
    workflows = {workflow["id"]: workflow for workflow in payload["workflows"]}
    assert workflows["fast_lane"]["target"] == "queued"


def test_task_split_is_connected_to_the_task_graph():
    """任务拆分 hangs off 执行 and feeds the task graph."""
    payload = _payload()
    pairs = {
        (edge["source"], edge["target"])
        for edge in payload["structural_edges"]
    }
    assert ("executing", "exec-split") in pairs, sorted(pairs)
    assert ("exec-split", "exec-taskgraph") in pairs, sorted(pairs)


def test_annotations_are_v2():
    """The hand-written layer says what the code cannot."""
    annotations = json.loads(ANNOTATIONS_JSON.read_text(encoding="utf-8"))
    assert annotations["schema"] == 2
    assert len(annotations["stage_order"]) == STAGE_COUNT
    assert len(annotations["structural_nodes"]) == STRUCTURAL_NODE_COUNT
    assert len(annotations["structural_edges"]) == STRUCTURAL_EDGE_COUNT
    assert len(annotations["workflows"]) == WORKFLOW_COUNT
    assert len(annotations["macro_positions"]) == STAGE_COUNT
    assert len(annotations["phases"]) == PHASE_COUNT
