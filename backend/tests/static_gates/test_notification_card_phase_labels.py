"""The Feishu card has ONE phase vocabulary — the shared table.

Why this gate exists
--------------------
``backend/notifications/cards.py`` used to carry three phase
vocabularies of its own:

  1. ``_PHASE_LABEL`` — the header line ("⏸ 就绪", "🕒 已排队", …);
  2. ``_EXECUTION_PHASE_LABEL`` — the "what is the plan doing right
     now" sub-line ("排队中，等待调度", …);
  3. the inline base vocabulary inside ``_resolve_header`` — the short
     title of a mid-plan card ("就绪", "已排队", …).

Three tables means three spellings of one state, and it means the card
can disagree with the page: a card that says "排队中" while the page
says "排队中，等待调度" is not a wording nit, it is two facts about
one plan, and only one of them is current.

The card now renders what every other surface renders: the label comes
from ``plan_state.phase_label`` and the counts / round / duration come
from the shared ``ProgressView``.  This gate proves the card has NOT
grown a table of its own again.

Why a gate and not a unit test
------------------------------
A second table is not a crash — it is a dict that looks right.  No
assertion on the card's output would notice it: the card would render
"排队中" perfectly while the page renders something else.  Only reading
the SOURCE can tell "the table is gone" from "the table is there but
empty", so the gate parses ``cards.py`` instead of calling it.

What this test does
-------------------
1. Reads ``cards.py`` as source and asserts it owns no phase
   vocabulary — by three independent detectors, because a table can
   come back under any name:

     * no assignment to a name that looks like a phase table;
     * no dict literal that maps known phase codes to labels;
     * not one canonical phase label spelled out as a literal — those
       words live in ``plan_state`` and nowhere else.

2. Asserts the module imports ``phase_label`` from ``plan_state`` —
   the card must get its wording from the one table.

3. Asserts the module exposes no ``_PHASE_LABEL`` /
   ``_EXECUTION_PHASE_LABEL`` attribute (a table that was renamed
   instead of removed).

4. Asserts the composed display form the card renders:
   「验证中（verification_running）」 for a known phase and
   「未知阶段（no_such_phase）」 for one nobody knows.

5. Self-checks every detector on synthetic source, so a detector that
   finds nothing cannot pass by being broken.  A gate that silently
   stops detecting is worse than no gate: it reads green forever.

What is deliberately NOT asserted
----------------------------------
``ready`` remains a legal *input* to the state-update API (normalised
to ``queued`` upstream).  This gate is about the card's vocabulary
only — it says nothing about which phases a caller may send.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import List, Set, Tuple

from notifications import cards
from plan_state import PHASE_LABELS, UNKNOWN_PHASE_LABEL, phase_label
from plan_status import PlanStatus


_REPO_ROOT = Path(__file__).resolve().parents[3]
_CARDS_PY = _REPO_ROOT / "backend" / "notifications" / "cards.py"

#: A name that reads like a phase vocabulary.  ``_PHASE_LABEL``,
#: ``_EXECUTION_PHASE_LABEL``, ``_phase_labels`` — the shape of the
#: mistake, whatever it is called.
_PHASE_TABLE_NAME = re.compile(r"phase.*label|label.*phase", re.IGNORECASE)

#: The names the card used to carry.  Named explicitly because "the
#: table was renamed" is the sneakier version of the same mistake.
_LEGACY_TABLE_NAMES = ("_PHASE_LABEL", "_EXECUTION_PHASE_LABEL")

#: A helper that computes a count, a duration or a summary sentence on
#: the card's own.  The shared view computes all three; a second
#: computation is a second answer.
_RE_DERIVATION = re.compile(
    r"(task_counts|format_duration|summary_label)$"
)


# ---------------------------------------------------------------------------
# Source helpers
# ---------------------------------------------------------------------------


def _cards_source() -> str:
    return _CARDS_PY.read_text(encoding="utf-8")


def _cards_tree() -> ast.Module:
    return ast.parse(_cards_source())


def _string_keys(node: ast.Dict) -> List[str]:
    """The string-literal keys of a dict literal, in source order."""
    return [
        key.value
        for key in node.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    ]


def _target_names(node: ast.AST) -> List[str]:
    """The names an assignment target binds."""
    names: List[str] = []
    for target in ast.walk(node):
        if isinstance(target, ast.Name):
            names.append(target.id)
        elif isinstance(target, ast.Attribute):
            names.append(target.attr)
    return names


def _phase_table_assignments(tree: ast.Module) -> List[Tuple[int, str]]:
    """Assignments whose target reads like a phase vocabulary.

    Every assignment is checked, not only the module-level ones: a
    table rebuilt inside a function is the same second source of
    truth, only harder to see.
    """
    hits: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        targets: List[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        elif isinstance(node, ast.AugAssign):
            targets = [node.target]
        for target in targets:
            for name in _target_names(target):
                if _PHASE_TABLE_NAME.search(name):
                    hits.append((node.lineno, name))
    return hits


def _phase_table_literals(
    tree: ast.Module,
    codes: Set[str] = frozenset(PHASE_LABELS),
) -> List[Tuple[int, List[str]]]:
    """Dict literals that read as a phase→label vocabulary.

    A phase table maps phase codes to words: EVERY key is a phase code
    and every value is a word.  Both halves matter, because the card
    builds other dicts whose keys overlap with the phase codes:

      * task COUNTS — ``{"completed": 3, "failed": 0, …}``: the keys
        are phase codes, the values are numbers;
      * the task-status → emoji map — ``{"completed": "✅",
        "failed": "❌", "skipped": "⏭"}``: the values are words, but
        ``skipped`` is not a phase code.

    Neither is a vocabulary.  A gate that cries wolf is a gate that
    gets switched off.
    """
    hits: List[Tuple[int, List[str]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        keys = _string_keys(node)
        if not keys or len(keys) != len(node.keys):
            continue
        if not all(key in codes for key in keys):
            continue
        values = node.values
        if not values:
            continue
        if all(
            isinstance(value, ast.Constant) and isinstance(value.value, str)
            and value.value
            for value in values
        ):
            hits.append((node.lineno, keys))
    return hits


def _canonical_label_literals(
    tree: ast.Module,
    labels: Set[str] = frozenset(PHASE_LABELS.values()),
) -> List[Tuple[int, str]]:
    """String literals that spell a canonical phase label verbatim.

    The canonical labels live in ``plan_state``.  A card that spells
    one of them out has written a second copy of the table — even if
    it is a single word in a single branch.
    """
    hits: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in labels
        ):
            hits.append((node.lineno, node.value))
    return hits


def _imports_phase_label(tree: ast.Module) -> bool:
    """Does the module take ``phase_label`` from ``plan_state``?"""
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "plan_state":
            for alias in node.names:
                if alias.name == "phase_label":
                    return True
    return False


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_no_local_phase_table_in_cards():
    """``cards.py`` owns no phase vocabulary of its own.

    The card renders the shared table (``plan_state.phase_label``)
    and the shared view (``plan_status.build_progress_view``).  A
    second table in the card module is a second source of truth: the
    card and the page can then say different things about the same
    plan, and nothing fails when it happens.
    """
    tree = _cards_tree()

    assignments = _phase_table_assignments(tree)
    assert not assignments, (
        "cards.py must not assign a phase vocabulary of its own; found "
        f"{assignments}"
    )

    literals = _phase_table_literals(tree)
    assert not literals, (
        "cards.py must not define a dict that maps phase codes to "
        f"labels; found {literals}"
    )

    spelled_out = _canonical_label_literals(tree)
    assert not spelled_out, (
        "the canonical phase labels live in plan_state; cards.py must "
        f"not spell them out itself: {spelled_out}"
    )

    assert _imports_phase_label(tree), (
        "cards.py must take its phase wording from plan_state.phase_label"
    )

    for name in _LEGACY_TABLE_NAMES:
        assert not hasattr(cards, name), (
            f"cards.{name} is back — the card must not keep a local "
            "phase vocabulary"
        )

    # The composed form the card renders: the Chinese label AND the
    # machine value, so an operator can read the phase and quote it.
    assert cards._phase_text("verification_running") == (
        "验证中（verification_running）"
    ), cards._phase_text("verification_running")
    assert cards._phase_text("no_such_phase") == (
        f"{UNKNOWN_PHASE_LABEL}（no_such_phase）"
    ), cards._phase_text("no_such_phase")


def test_card_does_not_rederive_counts_or_durations():
    """The card must not translate the snapshot a second time.

    ``_task_counts`` and ``_format_duration`` are the two helpers that
    used to let the card compute a count or a duration on its own.
    The shared view computes both; a second computation is a second
    answer, and the two answers drift the first time one of them is
    edited.

    The plan's OWN runtime is what the view carries.  The card still
    formats the age of the current ACTIVITY (``_format_elapsed``) —
    that is a different fact (when the last activity started), not the
    plan's clock, and it has no counterpart in the view.
    """
    tree = _cards_tree()
    offenders = [
        (node.lineno, node.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and _RE_DERIVATION.search(node.name)
    ]
    assert not offenders, (
        "cards.py must not compute counts, durations or summaries of its "
        f"own — take them from the shared ProgressView; found {offenders}"
    )


def test_detectors_are_not_vacuous():
    """Every detector must FIRE on a source that has a table.

    A detector that finds nothing passes every gate above; only a
    synthetic offender proves it would have caught the real one.
    """
    with_table = '''
_PHASE_LABEL = {
    "queued": "排队中",
    "executing": "执行中",
}
'''
    table_tree = ast.parse(with_table)
    assert _phase_table_assignments(table_tree), (
        "the assignment detector must fire on a table named _PHASE_LABEL"
    )
    assert _phase_table_literals(table_tree), (
        "the dict detector must fire on a phase→label dict"
    )
    assert _canonical_label_literals(table_tree), (
        "the literal detector must fire on a spelled-out canonical label"
    )

    without_table = '''
def _phase_text(code):
    return phase_label(code)
'''
    clean_tree = ast.parse(without_table)
    assert not _phase_table_assignments(clean_tree), (
        "the assignment detector must stay quiet on a table-free source"
    )
    assert not _phase_table_literals(clean_tree), (
        "the dict detector must stay quiet on a table-free source"
    )
    assert not _canonical_label_literals(clean_tree), (
        "the literal detector must stay quiet on a table-free source"
    )

    # A count dict is not a phase table: its keys overlap with phase
    # codes, its values are numbers.  The detector must not cry wolf.
    counts = '''
counts = {"completed": 3, "failed": 0, "pending": 4}
'''
    counts_tree = ast.parse(counts)
    assert not _phase_table_literals(counts_tree), (
        "a dict of task counts is not a phase vocabulary"
    )

    # Neither is the task-status → emoji map: its values are words, but
    # ``skipped`` is not a phase code.
    status_emoji = '''
status_emoji = {"completed": "✅", "failed": "❌", "skipped": "⏭"}
'''
    status_tree = ast.parse(status_emoji)
    assert not _phase_table_literals(status_tree), (
        "a task-status emoji map is not a phase vocabulary"
    )

    # The historical table shape must be caught: every key is a phase
    # code, every value is a word.
    historical = '''
_EXECUTION_PHASE_LABEL = {
    "executing": "正在跑 tasks",
    "waiting_for_quota": "等待 provider 配额恢复",
    "queued": "排队中，等待调度",
}
'''
    historical_tree = ast.parse(historical)
    assert _phase_table_literals(historical_tree), (
        "the detector must fire on the historical execution table"
    )


def test_phase_label_has_no_ready_key():
    """No vocabulary in the card module may spell the waiting phase
    ``ready``."""
    tree = _cards_tree()

    # The inline vocabularies are dict literals, so this walk covers
    # every table the card may grow (and every one it may grow back).
    offenders = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict) and "ready" in _string_keys(node)
    ]
    assert not offenders, (
        "cards.py must not define a 'ready' key in any vocabulary; "
        f"found one at line(s) {offenders}"
    )

    # A comparison against the legacy phase is the same mistake wearing
    # a different hat: it would colour a card by a phase that no
    # longer exists in any table.
    comparisons = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and any(
            isinstance(operand, ast.Constant) and operand.value == "ready"
            for operand in node.comparators
        )
    ]
    assert not comparisons, (
        "cards.py must not compare against the legacy 'ready' phase; "
        f"found one at line(s) {comparisons}"
    )

    # A legacy row that still says ``ready`` renders through the ONE
    # table — the card has no fallback wording of its own.
    legacy_header = cards._resolve_header(
        PlanStatus(plan_id="p-legacy", phase="ready"),
        {"total": 1},
    )
    assert legacy_header["title"] == "排队中 · p-legacy", (
        "a legacy phase must be rendered by the shared label table: "
        f"{legacy_header}"
    )


def test_queued_label_is_chinese():
    """``queued`` is spelled 「排队中」 in the one table the card uses."""
    assert phase_label("queued") == "排队中", (
        "the waiting phase must be spelled 「排队中」 in the one table: "
        f"{phase_label('queued')!r}"
    )

    # The card renders the shared table's wording — check it through
    # the pure renderer, not the source.
    header = cards._resolve_header(
        PlanStatus(plan_id="p-queued", phase="queued"),
        {"total": 1},
    )
    assert header["title"] == "排队中 · p-queued", header

    # And the composed form carries the machine value along.
    assert cards._phase_text("queued") == "排队中（queued）", (
        cards._phase_text("queued")
    )

    # The verification sub-machine is a different vocabulary and must
    # not move with the waiting phase.
    for phase, label in (
        ("verification", "初次验证"),
        ("verification_passed", "验证通过"),
        ("verification_failed", "验证失败"),
    ):
        assert phase_label(phase) == label, (
            f"the verification label for {phase!r} must stay {label!r}: "
            f"{phase_label(phase)!r}"
        )


def test_color_branch_uses_queued():
    """The waiting branch fires on ``queued`` — and on its alias ``ready``.

    2027-01-01: this branch used to be GREEN — the colour of a finished
    plan — and the alias ``ready`` fell through to the default blue,
    the colour of a running one.  So a plan waiting for its turn looked
    like a plan that was done, or like a plan that was running, and the
    operator could not tell the three apart.

    The waiting bucket now has a colour of its own (``yellow``), and
    the two words of the bucket share it: ``ready`` is ``queued``'s
    historical alias, so a branch keyed on one of them alone is the
    defect this gate exists to catch.
    """
    header = cards._resolve_header(
        PlanStatus(plan_id="p-queued", phase="queued"),
        {"total": 1},
    )
    assert header["color"] == "yellow", (
        "a queued plan must render in the waiting colour of its own — "
        f"neither the working one nor the finished one: {header}"
    )

    source = _cards_source()
    assert '("queued", "ready")' in source, (
        "the waiting colour branch must name BOTH words of the waiting "
        "bucket: `queued` is the phase, `ready` is its historical alias, "
        "and they are the same bucket"
    )
    assert 'if phase == "ready":' not in source, (
        "the waiting colour branch must no longer be keyed on the legacy "
        "ready phase alone"
    )
