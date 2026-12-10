"""Task-graph primitives: dangling references and true cycles.

Why this module exists (2026-09-21, a production plan)
-----------------------------------------------------------------------
Two guards — ``task_manager._ensure_acyclic`` and
``agent._validate_dependencies`` — both used Kahn's residual to answer
"is this task graph cyclic?" and both got it wrong in the same way.

Kahn's residual answers a *different* question: "which nodes can never be
scheduled?" A node lands in the residual for any of three reasons:

1. it is in a cycle;
2. a ``depends_on`` entry names an id that does not exist — the in-degree
   is counted from ``len(deps)`` while the reverse adjacency is only
   built for ids that *do* exist, so the count never reaches zero;
3. it is downstream of (1) or (2).

Only (1) is a cycle. Reporting (2) and (3) as "Cycle detected" made one
dangling reference look like an 18-node cycle: the refiner split parent
``3`` into ``3-1..3-4`` and left a single stale reference to the removed
parent, and every task downstream of it was named as a cycle member. The
resulting ``CycleInTaskGraph`` had no handler on the refinement path, so
the executor died with ``No schedulable micro-layer found``.

So the three questions are now asked separately and precisely:

* :func:`find_dangling_references` — which ``depends_on`` entries name a
  task that is not in the list (the actionable, almost-always-true cause);
* :func:`find_cycle_groups` — which nodes are *actually* in a cycle
  (strongly-connected components of size ≥ 2, plus self-loops);
* everything else is simply "blocked", and callers report it as such.

Prefix resolution (2026-12-10)
------------------------------
The 2026-09-21 fix above settled *what* to ask; it did not settle *how*
a dependency id is matched.  On 2026-12-10 task ``15`` was split into
``15-1..15-4`` and the downstream references to ``15`` were reported as
dangling, because the ids were compared literally.  :func:`resolve` is
the answer: one pure function that knows the parent/child equivalence, so
the surfaces that read a dependency edge cannot read it two ways.

``superseded`` is a pointer, not a verdict — it says the row's work was
handed to breakdown children.  A superseded row therefore decides through
its children, and a superseded row with no children at all is inert: it
blocks nothing, and it says so with ``upstream_superseded_no_children``.

Two surfaces consume the rule.  The validator side,
:func:`find_dangling_references`, takes its dangling verdict from
:func:`resolve`.  The cycle side (:func:`find_self_loops` and
:func:`find_cycle_groups`) reads every dependency edge through
:func:`resolve` as well, so the graph it scans is the graph the plan
actually means: a parent reference such as ``18 -> 15`` becomes the edges
to ``15-1``/``15-2``, and the cycles that resolution creates are the
cycles that get reported.  The scheduler side
(``agent._resolve_upstream_candidates``) expands a dependency into the
candidate tasks that have to succeed; it still carries its own expansion
of the same rule, and the change that owns ``backend/agent.py`` hands it
over to :func:`resolve`.  Until that handover lands,
``backend/tests/test_task_graph_resolve.py`` holds both implementations to
one truth table, so the handover cannot change the meaning of either.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Sequence, Set, Tuple


class DanglingTaskDependency(ValueError):
    """A ``depends_on`` entry names a task id that does not exist.

    Inherits ``ValueError`` so existing ``except ValueError`` blocks keep
    working — this is a malformed-input error, not a crash.

    Distinct from :class:`task_manager.CycleInTaskGraph` because the two
    need different responses: a dangling reference is a *bookkeeping* bug
    (the producer referenced a task that was renamed / removed / split)
    and is repairable by rewriting the edge, whereas a cycle is a
    structural bug in the plan itself.
    """

    def __init__(self, pairs: Sequence[Tuple[str, str]]):
        self.pairs = [(str(t), str(d)) for t, d in pairs]
        preview = ", ".join(f"{t} -> {d}" for t, d in self.pairs[:5])
        more = (
            f" (+{len(self.pairs) - 5} more)"
            if len(self.pairs) > 5
            else ""
        )
        super().__init__(
            f"Task {self.pairs[0][0]} depends on missing task "
            f"{self.pairs[0][1]}"
            + (f"; also: {preview}{more}" if len(self.pairs) > 1 else "")
        )


def _deps_of(task) -> List[str]:
    deps = getattr(task, "depends_on", None) or []
    return [d for d in deps if isinstance(d, str)]


@dataclass(frozen=True)
class Resolved:
    """A dependency that names something: the ids that decide it.

    ``existing_ids`` is the set of tasks whose outcome decides the
    dependent task.  It is **allowed to be empty** — a superseded row
    with no breakdown children is inert, it blocks nothing, and it says
    so through ``reason``.  The empty set is therefore not the verdict;
    ``outcome`` is.

    Attributes:
        existing_ids: The ids that decide the dependency.
        outcome: Always ``"ok"`` — a resolved dependency is not missing.
        reason: Empty for an ordinary resolution; the
            ``upstream_superseded_no_children`` token for an inert row.
    """

    existing_ids: frozenset[str]
    outcome: str = "ok"
    reason: str = ""


@dataclass(frozen=True)
class Dangling:
    """A dependency that names neither a task nor any breakdown child.

    Attributes:
        dep_id: The id that could not be resolved.
        outcome: Always ``"missing"``.
    """

    dep_id: str
    outcome: str = "missing"


def _breakdown_children(node_id: str, ids: FrozenSet[str]) -> List[str]:
    """The breakdown children of ``node_id``.

    The one definition of "``X`` was split" in this module: the literal
    ``<parent>-`` prefix test, the same shape ``agent._breakdown_children``
    and the refiner's writers use.  It is literal on purpose — ``"1"`` is
    not the parent of ``"10-1"``, and ``"15"`` is not the parent of
    ``"150-1"``.

    Args:
        node_id: The parent id to look under.
        ids: Every id in the plan.

    Returns:
        The ids that start with ``node_id + "-"``.
    """
    return [tid for tid in ids if tid.startswith(node_id + "-")]


def _deciding_ids(
    node_id: str, ids: FrozenSet[str], superseded: FrozenSet[str]
) -> Set[str]:
    """The ids that decide ``node_id`` — itself, or the leaves it became.

    A row that was not superseded decides itself.  A superseded row is a
    pointer to the breakdown children that took over its work, so it
    contributes those children instead of itself; a child that was itself
    split contributes its own children.  The recursion needs no cycle
    guard: every step takes an id that is strictly longer than the one it
    came from, so it is bounded by the longest id in the plan.

    Args:
        node_id: The id to expand.
        ids: Every id in the plan.
        superseded: The ids of the rows that were split.

    Returns:
        The ids that decide ``node_id`` — possibly none, when the whole
        subtree is inert.
    """
    if node_id not in superseded:
        return {node_id}
    decided: Set[str] = set()
    for child in _breakdown_children(node_id, ids):
        decided |= _deciding_ids(child, ids, superseded)
    return decided


def resolve(
    dep_id: str,
    task_ids: Iterable[str],
    superseded_ids: Iterable[str] = (),
) -> Resolved | Dangling:
    """Resolve one ``depends_on`` entry to the ids that decide it.

    Pure: it reads no disk and no state, it takes no task object, and it
    does not modify its arguments.  The same input always gives the same
    output.

    The rules, in the order they are applied:

    1. the id exists and was not superseded — it decides itself, even
       when it also has children (``15`` with a child ``15-1`` is still
       decided by ``15``);
    2. the id does not exist — its breakdown children decide, and a child
       that was itself split is followed to its leaves;
    3. the id exists, was superseded, and has no children — an inert
       pointer: :class:`Resolved` with no ids and the reason
       ``upstream_superseded_no_children``, which blocks nothing;
    4. the id does not exist and has no breakdown child — dangling.

    Args:
        dep_id: The id the dependency names.
        task_ids: Every task id in the plan.
        superseded_ids: The ids of the rows that were split.

    Returns:
        :class:`Resolved` when the dependency names something,
        :class:`Dangling` when it names nothing at all.
    """
    ids = frozenset(task_ids)
    superseded = frozenset(superseded_ids)
    if dep_id in ids and dep_id not in superseded:
        return Resolved(existing_ids=frozenset({dep_id}), outcome="ok", reason="")
    children = _breakdown_children(dep_id, ids)
    if not children:
        if dep_id in ids:
            # The row exists, it was superseded, and nothing took over its
            # work: an inert pointer.  It blocks nothing, so it is "ok"
            # with no candidates — not a dangling reference.
            return Resolved(
                existing_ids=frozenset(),
                outcome="ok",
                reason="upstream_superseded_no_children",
            )
        return Dangling(dep_id=dep_id)
    decided: Set[str] = set()
    for child in children:
        decided |= _deciding_ids(child, ids, superseded)
    if not decided:
        # Every child is an inert pointer as well, so the whole subtree
        # decides nothing.  Still "ok": the premise never went missing.
        return Resolved(
            existing_ids=frozenset(),
            outcome="ok",
            reason="upstream_superseded_no_children",
        )
    return Resolved(existing_ids=frozenset(decided), outcome="ok", reason="")


def _superseded_ids(tasks: Iterable) -> Set[str]:
    """The ids of the rows that were split.

    ``superseded`` is a pointer, not a verdict: it says the row's work was
    handed to breakdown children.  One definition, read by every surface
    that needs it, so the resolver never sees two different notions of
    "superseded".

    Args:
        tasks: The rows of the plan.

    Returns:
        The ids whose ``status`` is ``"superseded"``.
    """
    return {t.id for t in tasks if getattr(t, "status", None) == "superseded"}


def _resolved_dependencies(tasks: Iterable) -> Dict[str, Set[str]]:
    """The ids that decide each task, after prefix resolution.

    The cycle side reads a dependency edge through the same resolver the
    validator does, so the two cannot disagree about what an edge means.
    Two kinds of edge do not enter the graph:

    * a **dangling** dependency -- the id names nothing at all.  That is
      :func:`find_dangling_references`' verdict, reported first; letting
      such an edge into the graph would re-create the 2026-09-21 bug,
      where one missing id turned a whole downstream cone into a "cycle";
    * an **inert** dependency -- a superseded row with no children.  It
      decides nobody, so it blocks nobody and edges nobody.

    Args:
        tasks: The rows of the plan.

    Returns:
        A mapping from task id to the ids that decide it.  Every id in the
        mapping is a row in the plan -- a removed parent is never named.
    """
    tasks = list(tasks)
    ids = {t.id for t in tasks}
    superseded = _superseded_ids(tasks)
    decided: Dict[str, Set[str]] = {t.id: set() for t in tasks}
    for task in tasks:
        for dep in _deps_of(task):
            resolved = resolve(dep, ids, superseded)
            if isinstance(resolved, Dangling):
                continue
            decided[task.id].update(resolved.existing_ids)
    return decided


def find_dangling_references(
    tasks: Iterable,
) -> List[Tuple[str, str]]:
    """Return ``[(task_id, missing_dep_id), ...]`` in input order.

    The dangling verdict comes from :func:`resolve` — the one place that
    knows the parent/child id equivalence.  A dependency on a task that
    was split (``18 -> 15`` when ``15`` became ``15-1..15-4``) resolves
    to the children and is therefore **not** dangling; a dependency on an
    id that is neither a row nor a breakdown parent still is.

    Empty when every ``depends_on`` entry resolves. Never raises — a task
    without a usable ``depends_on`` simply contributes nothing.
    """
    tasks = list(tasks)
    ids = {t.id for t in tasks}
    superseded = _superseded_ids(tasks)
    out: List[Tuple[str, str]] = []
    for task in tasks:
        for dep in _deps_of(task):
            if isinstance(resolve(dep, ids, superseded), Dangling):
                out.append((task.id, dep))
    return out


def find_self_loops(tasks: Iterable) -> List[str]:
    """Return the ids of tasks that depend on themselves.

    A task is a self-loop when the ids that *decide* it include the task
    itself.  Both readings of the question are covered:

    * the literal one -- ``7`` names ``7``;
    * the resolved one -- ``15-1`` names ``15``, and ``15`` was split into
      the single child ``15-1``, so the edge it really means is
      ``15-1 -> 15-1``.

    The literal reading is kept on its own as well: a task that names
    itself is a cycle whatever the resolver says about that edge, and the
    gate that rejects self-dependencies must never be relaxed.
    """
    tasks = list(tasks)
    decided = _resolved_dependencies(tasks)
    return [
        task.id
        for task in tasks
        if task.id in decided.get(task.id, set())
        or task.id in _deps_of(task)
    ]


def _strongly_connected(
    nodes: List[str], adjacency: Dict[str, List[str]]
) -> List[List[str]]:
    """Iterative Tarjan SCC (recursion would blow the stack on long
    hierarchical chains — a 4-deep split is common, an accidental
    self-referential chain is not impossible)."""
    index: Dict[str, int] = {}
    low: Dict[str, int] = {}
    on_stack: set = set()
    stack: List[str] = []
    components: List[List[str]] = []
    counter = 0

    for root in nodes:
        if root in index:
            continue
        work: List[List] = [[root, 0]]
        while work:
            frame = work[-1]
            node, pointer = frame
            if pointer == 0:
                index[node] = low[node] = counter
                counter += 1
                stack.append(node)
                on_stack.add(node)

            neighbours = adjacency.get(node, [])
            advanced = False
            while pointer < len(neighbours):
                nxt = neighbours[pointer]
                pointer += 1
                if nxt not in index:
                    frame[1] = pointer
                    work.append([nxt, 0])
                    advanced = True
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
                    frame[1] = pointer
                    continue
                frame[1] = pointer
            if advanced:
                continue

            if low[node] == index[node]:
                component: List[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                components.append(component)

            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])

    return components


def find_cycle_groups(tasks: Iterable) -> List[List[str]]:
    """Return the ids that are genuinely inside a cycle, grouped.

    The graph is built from the **resolved** edges: every dependency id is
    read through :func:`resolve`, so a parent reference (``18 -> 15``
    after ``15`` was split into ``15-1..15-4``) becomes the edges it
    really means.  Reading the ids literally would miss the cycles the
    resolution creates -- ``15-1 -> 18`` and ``18 -> 15`` are a cycle once
    ``15`` resolves to ``15-1`` -- and would keep reporting the ones the
    resolution dissolves.

    A group is a strongly-connected component of size ≥ 2, or a single
    node that depends on itself. Nodes merely *downstream* of a cycle are
    NOT included — they are blocked, not cyclic, and conflating the two is
    exactly the bug this module was written to end.

    Groups are sorted (by their sorted member list) so the reporting order
    is deterministic.
    """
    tasks = list(tasks)
    if not tasks:
        return []

    ids = {t.id for t in tasks}
    decided = _resolved_dependencies(tasks)
    adjacency: Dict[str, List[str]] = {t.id: [] for t in tasks}
    for task in tasks:
        for dep in sorted(decided[task.id]):
            if dep in ids:
                adjacency[dep].append(task.id)

    # ``ids`` is a set, so iterate it SORTED: Tarjan emits components in
    # traversal order, and PYTHONHASHSEED makes set order differ between
    # processes. Feeding it an unsorted set made the member order inside a
    # group flap between runs (``['b', 'a']`` vs ``['a', 'b']``), which is
    # visible in the operator-facing "cycle in tasks.json" message.
    groups = [
        sorted(c) for c in _strongly_connected(sorted(ids), adjacency) if len(c) > 1
    ]
    groups.extend([[tid] for tid in find_self_loops(tasks)])
    return sorted(groups, key=lambda g: sorted(g))
