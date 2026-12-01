#!/usr/bin/env python3
"""Generate the framework map's ``graph.json`` from the backend's source of truth.

The map is *not* hand-drawn: every phase, edge and fact below is extracted
from the repository's own source files with :mod:`ast`.  Nothing is imported
from ``backend`` (importing the package would pull in its dependencies and
its side effects) and nothing is guessed -- a constant whose shape the
extractor does not understand is skipped, and the report says so.

Usage::

    python3 scripts/generate_framework_map.py            # rewrite graph.json
    python3 scripts/generate_framework_map.py --check    # fail if stale

``--check`` regenerates into memory and compares it with the committed
``docs/framework-map/graph.json``; the first difference is printed and the
exit status is 1 when the file is stale.  CI runs it (see
``backend/tests/static_gates/test_framework_map_is_fresh.py``).

Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
OUT_PATH = REPO_ROOT / "docs" / "framework-map" / "graph.json"
ANNOTATIONS_PATH = REPO_ROOT / "docs" / "framework-map" / "annotations.json"

SCHEMA_VERSION = 1

# ---------------------------------------------------------------------------
# The group table.  Membership is explicit on purpose: "which phase belongs
# to which group" is a reading decision, not a derivation.  ``creation`` is
# taken from the code (``CREATION_PHASES``); the rest are spelled out here.
# ---------------------------------------------------------------------------

GROUP_ORDER = [
    "creation",
    "intake",
    "execution",
    "verification",
    "postprocess",
    "blocked",
    "terminal",
]

GROUP_META: Dict[str, Dict[str, str]] = {
    "creation": {
        "label": "创建",
        "desc": "访谈 -> PRD -> 架构 -> 测试 -> 预检 -> 任务生成：把一句话需求变成可执行的任务集。",
        "color": "#38bdf8",
        "kind": "flow",
    },
    "intake": {
        "label": "接入",
        "desc": "计划进入调度器收件箱的等待相位，以及快车道导入失败的落点。",
        "color": "#f59e0b",
        "kind": "flow",
    },
    "execution": {
        "label": "执行",
        "desc": "执行子进程正在跑任务，以及所有 provider 都无余量时的停驻。",
        "color": "#34d399",
        "kind": "flow",
    },
    "verification": {
        "label": "验证",
        "desc": "验证子机的轮次结构：验证计划书、首轮、重跑、修复与计划级停止。",
        "color": "#a78bfa",
        "kind": "flow",
    },
    "postprocess": {
        "label": "收尾",
        "desc": "可选的收尾阶段与它的续跑预算；失败后等人决定是否再跑一次。",
        "color": "#2dd4bf",
        "kind": "flow",
    },
    "blocked": {
        "label": "阻塞",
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

GROUP_MEMBERS: Dict[str, List[str]] = {
    "intake": ["ready", "queued", "import_failed"],
    "execution": ["executing", "waiting_for_quota"],
    "verification": [
        "verification_plan_review",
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


def build_group_facts(
    plan_state: Source,
    base_drift: Source,
    engine: Source,
    policy: Source,
    executor: Source,
    orchestrator: Source,
    server: Source,
    retry_budget: Source,
    concurrency: Source,
    skipped: List[str],
) -> Dict[str, List[Dict[str, str]]]:
    """Group-level facts, every one of them read out of the code."""
    facts: Dict[str, List[Dict[str, str]]] = {group: [] for group in GROUP_ORDER}

    def add(group: str, label: str, value: Any) -> None:
        facts[group].append({"label": label, "value": str(value)})

    creation_phases = plan_state.value("CREATION_PHASES")
    add("creation", "创建相位数", len(creation_phases))
    add(
        "creation",
        "相位标签真源",
        "PHASE_LABELS（{}:{}）".format(plan_state.path.name, plan_state.lineno["PHASE_LABELS"]),
    )

    vocabulary = Source(REPO_ROOT / "backend" / "phase_vocabulary.py")
    queued = vocabulary.value("QUEUED")
    legacy_ready = vocabulary.value("LEGACY_READY")
    add("intake", "等待相位", "{}（唯一等待相位）".format(queued))
    add("intake", "历史别名", "{} → {}".format(legacy_ready, queued))

    limit, why = optional(concurrency, "DEFAULT_GLOBAL_LIMIT")
    if limit is None:
        skipped.append("provider_concurrency.DEFAULT_GLOBAL_LIMIT: {}".format(why))
    else:
        add("execution", "默认全局并发上限", limit)

    actions = engine.value("ACTIONS")
    add("execution", "调度器动作闭集", " / ".join(actions))
    tick_phases = engine.value("TICK_PHASES")
    add("execution", "tick 相位序", " → ".join(tick_phases))

    reasons, why = optional(policy, "REASONS")
    if reasons is None:
        skipped.append("plan_scheduler/policy.REASONS: {}".format(why))
    else:
        add("execution", "拒绝理由词表", "{} 个闭集词".format(len(reasons)))

    fix_priority, why = optional(policy, "FRAMEWORK_FIX_PRIORITY")
    ordinary_priority, why2 = optional(policy, "ORDINARY_MIN_PRIORITY")
    if fix_priority is None or ordinary_priority is None:
        skipped.append("plan_scheduler/policy priority: {}".format(why or why2 or "missing"))
    else:
        add(
            "execution",
            "框架修复车道优先级",
            "{}（普通计划 {}）".format(fix_priority, ordinary_priority),
        )

    statuses, why = optional(executor, "ALLOWED_STATUSES")
    if statuses is None:
        skipped.append("verification_executor.ALLOWED_STATUSES: {}".format(why))
    else:
        add("verification", "裁决状态闭集", " / ".join(statuses))

    rounds, why = optional(server, "DEFAULT_MAX_VERIFICATION_ROUNDS")
    if rounds is None:
        skipped.append("server.DEFAULT_MAX_VERIFICATION_ROUNDS: {}".format(why))
    else:
        add("verification", "默认验证轮数上限", rounds)

    repairs, why = optional(orchestrator, "_MAX_SAME_FINGERPRINT_REPAIRS")
    if repairs is None:
        skipped.append("verification/orchestrator._MAX_SAME_FINGERPRINT_REPAIRS: {}".format(why))
    else:
        add("verification", "同指纹修复上限", repairs)

    all_statuses = base_drift.value("ALL_STATUSES")
    events = base_drift.value("EVENT_BY_STATUS")
    add("verification", "base drift 状态数", len(all_statuses))
    add("blocked", "唯一阻塞的 base drift 状态", "conflicts")
    add("blocked", "状态 → 事件名映射", "{} 个稳定事件名".format(len(events)))

    max_retries, why = optional(retry_budget, "MAX_RETRIES")
    if max_retries is None:
        skipped.append("postprocess/retry_budget.MAX_RETRIES: {}".format(why))
    else:
        add("postprocess", "收尾续跑上限", max_retries)

    terminal = plan_state.value("TERMINAL_PHASES")
    add("terminal", "终态数", len(terminal))
    add("terminal", "终态集合", " / ".join(sorted(terminal)))

    return facts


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
    vocabulary = Source(REPO_ROOT / "backend" / "phase_vocabulary.py")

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

    # -- groups ---------------------------------------------------------

    members: Dict[str, List[str]] = {}
    members["creation"] = [p for p in valid_phases if p in creation_phases]
    for group, names in GROUP_MEMBERS.items():
        members[group] = list(names)

    owner: Dict[str, str] = {}
    for group in GROUP_ORDER:
        for phase in members[group]:
            if phase in owner:
                raise SystemExit(
                    "phase {!r} is in both {!r} and {!r}".format(phase, owner[phase], group)
                )
            owner[phase] = group
    missing = [p for p in valid_phases if p not in owner]
    if missing:
        raise SystemExit("phases with no group: {}".format(missing))
    extra = [p for p in owner if p not in phase_set]
    if extra:
        raise SystemExit("group members that are not valid phases: {}".format(extra))

    groups = [
        {
            "id": group,
            "label": GROUP_META[group]["label"],
            "desc": GROUP_META[group]["desc"],
            "color": GROUP_META[group]["color"],
            "kind": GROUP_META[group]["kind"],
        }
        for group in GROUP_ORDER
    ]

    # -- phases ---------------------------------------------------------

    annotations: Dict[str, Any] = {}
    if ANNOTATIONS_PATH.exists():
        annotations = json.loads(ANNOTATIONS_PATH.read_text(encoding="utf-8"))
    phase_descriptions = dict(annotations.get("phases", {}))
    group_descriptions = dict(annotations.get("groups", {}))
    for group in groups:
        if group["id"] in group_descriptions:
            group["desc"] = group_descriptions[group["id"]]

    phases = []
    for phase in valid_phases:
        phases.append(
            {
                "id": phase,
                "label": labels.get(phase, phase),
                "group": owner[phase],
                "desc": phase_descriptions.get(phase, ""),
                "file": "backend/plan_state.py",
                "line": label_lines.get(phase, plan_state.lineno["VALID_PHASES"]),
                "terminal": phase in terminal_phases,
                "creation": phase in creation_phases,
                "alias_of": alias_of.get(phase),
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

    # -- group edges ----------------------------------------------------

    pair_counts: Dict[Tuple[str, str], int] = {}
    group_index = {group: i for i, group in enumerate(GROUP_ORDER)}
    for edge in edges:
        source_group = owner[edge["source"]]
        target_group = owner[edge["target"]]
        if source_group == target_group:
            continue
        key = (source_group, target_group)
        pair_counts[key] = pair_counts.get(key, 0) + 1
    group_edges = [
        {"source": source, "target": target, "count": count}
        for (source, target), count in sorted(
            pair_counts.items(),
            key=lambda item: (group_index[item[0][0]], group_index[item[0][1]]),
        )
    ]

    group_facts = build_group_facts(
        plan_state,
        base_drift,
        engine,
        policy,
        executor,
        orchestrator,
        server,
        retry_budget,
        concurrency,
        skipped,
    )

    graph: Dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "source_hash": {
            "plan_state.py": sha256_of(plan_state.path),
            "base_drift.py": sha256_of(base_drift.path),
            "engine.py": sha256_of(engine.path),
        },
        "groups": groups,
        "phases": phases,
        "edges": edges,
        "group_edges": group_edges,
        "group_facts": group_facts,
        "stats": {"phase_count": len(phases), "edge_count": len(edges)},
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
            "graph.json is up to date ({} phases, {} edges)".format(
                graph["stats"]["phase_count"], graph["stats"]["edge_count"]
            )
        )
        return 0

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(payload, encoding="utf-8")
    print(
        "wrote {} ({} phases, {} edges, {} groups)".format(
            args.out,
            graph["stats"]["phase_count"],
            graph["stats"]["edge_count"],
            len(graph["groups"]),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
