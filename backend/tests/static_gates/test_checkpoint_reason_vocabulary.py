"""The checkpoint's reason vocabulary is closed — a new terminal reason has to say so.

Why this gate exists
--------------------
A pause checkpoint is written because the work was **interrupted**, and its
``reason`` says which interruption it was. One writer breaks that rule: a
verification loop that **ENDS** with the plan's work unfinished leaves a
checkpoint too, and it says so in a word of its own (``verification_terminal``).

Those two facts used to share one field, and the reader could not tell them
apart: ``kind="verification"`` was read as "an interrupted verification round
to resume", so the next start picked up a round that had already ended and the
plan never advanced past it.

The distinction now lives in :func:`pause_state.is_resume_point`, and it works
by the **reason**: a reason that declares a termination is not a resume point,
every other reason is. That makes the *termination* set the set that has to be
kept closed — a new terminal reason that nobody classified would be read as an
interruption again, and the same bug comes back under a new name.

This gate is what keeps that set closed.

What it pins
------------
1. Every reason the **production** code writes is classified — it is in
   :data:`pause_state.INTERRUPTION_REASONS` or in
   :data:`pause_state.TERMINATION_REASONS`. A reason nobody classified fails
   here, at the commit that introduces it, rather than at the next resume.
2. The two sets are disjoint: no word claims to be both.
3. :func:`pause_state.is_resume_point` answers the way the sets say it does —
   ``False`` for every termination, ``True`` for every interruption, ``True``
   for a checkpoint with no reason at all, ``False`` for something that is not
   a checkpoint.

What it does not check
----------------------
Whether a reason is in the **right** set. That is a judgement about what
happened to the plan, and only the author of the write knows that. What this
gate enforces is that the judgement was made — that the word is not left
unclassified, where it would silently fall into the interruption reading.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import pause_state  # noqa: E402


#: The directories a production file may live in. Everything else (the
#: test tree, the caches) is not production code and writes no reasons.
_PRODUCTION_SKIP_PREFIXES = ("tests/", "tmp/", ".venv/", "venv1/")


def _production_files() -> List[Path]:
    files: List[Path] = []
    for path in sorted(BACKEND_DIR.rglob("*.py")):
        relative = path.relative_to(BACKEND_DIR).as_posix()
        if relative.startswith(_PRODUCTION_SKIP_PREFIXES):
            continue
        files.append(path)
    return files


def _module_constants(tree: ast.AST) -> Dict[str, str]:
    """The module-level string constants of one file, by name."""
    constants: Dict[str, str] = {}
    for node in getattr(tree, "body", []):
        if not isinstance(node, ast.Assign):
            continue
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        value = node.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            constants[node.targets[0].id] = value.value
    return constants


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _enclosing_function(tree: ast.AST) -> Optional[str]:
    """The name of the function a node sits in (``None`` at module level)."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if isinstance(child, ast.Call):
                    return node.name
    return None


def _reason_of(call: ast.Call) -> Optional[ast.AST]:
    for keyword in call.keywords:
        if keyword.arg == "reason":
            return keyword.value
    return None


def _resolve(value: ast.AST, constants: Dict[str, str]) -> Optional[str]:
    """The string a ``reason=`` argument carries, when it can be read off."""
    if isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value
    if isinstance(value, ast.Name):
        return constants.get(value.id)
    return None


def _checkpoint_reason_sites() -> List[Tuple[str, int, str]]:
    """Every ``reason=`` a checkpoint writer is given, in production code.

    The result is ``(file, line, reason)`` — the reason is the string as it
    reads at the call site. A reason that cannot be read off statically (a
    variable) is reported with the empty string, and the caller resolves it
    through the function that produced it.
    """
    sites: List[Tuple[str, int, str]] = []
    for path in _production_files():
        relative = path.relative_to(BACKEND_DIR).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):  # pragma: no cover — a file that does not parse
            continue
        constants = _module_constants(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if "checkpoint" not in _call_name(node):
                continue
            reason = _reason_of(node)
            if reason is None:
                continue
            resolved = _resolve(reason, constants)
            sites.append((relative, node.lineno, resolved or ""))
    return sites


def _classified() -> Set[str]:
    return set(pause_state.INTERRUPTION_REASONS) | set(
        pause_state.TERMINATION_REASONS
    )


# ---------------------------------------------------------------------------
# 1. The vocabulary is closed
# ---------------------------------------------------------------------------


def test_every_production_checkpoint_reason_is_classified():
    """生产代码写的每一个 reason 都必须被分类。

    A reason that is in neither set is read as an **interruption** (see
    :func:`pause_state.is_resume_point`), so an unclassified terminal reason
    silently comes back as a resume point. The failure has to be loud at the
    commit that introduces the word.
    """
    classified = _classified()
    unclassified = sorted({
        reason for _file, _line, reason in _checkpoint_reason_sites()
        if reason and reason not in classified
    })

    assert not unclassified, (
        "these checkpoint reasons are written by production code but are "
        f"classified by neither pause_state.INTERRUPTION_REASONS nor "
        f"pause_state.TERMINATION_REASONS: {unclassified!r}. A reason that "
        "is in neither set is read as an interruption, so a terminal reason "
        "left unclassified comes back as a resume point."
    )


def test_the_two_sets_are_disjoint():
    """一个词不能同时是「被打断」和「已终止」。"""
    overlap = set(pause_state.INTERRUPTION_REASONS) & set(
        pause_state.TERMINATION_REASONS
    )

    assert not overlap, (
        f"these reasons are in both sets: {sorted(overlap)!r}"
    )


def test_every_classified_reason_is_a_readable_word():
    """名单里的每一个词都得像个词 —— 空串和带空格的散文不是词。"""
    for name, words in (
        ("INTERRUPTION_REASONS", pause_state.INTERRUPTION_REASONS),
        ("TERMINATION_REASONS", pause_state.TERMINATION_REASONS),
    ):
        for word in words:
            assert isinstance(word, str) and word, (
                f"pause_state.{name} carries an empty word"
            )
            assert word == word.strip() and " " not in word, (
                f"pause_state.{name} carries {word!r}, which is not a word"
            )


# ---------------------------------------------------------------------------
# 2. The predicate answers the way the sets say it does
# ---------------------------------------------------------------------------


def test_a_termination_reason_is_not_a_resume_point():
    """名单里的每一个终止词都不是恢复点。"""
    for reason in pause_state.TERMINATION_REASONS:
        checkpoint = {"kind": "verification", "reason": reason}
        assert not pause_state.is_resume_point(checkpoint), (
            f"reason {reason!r} declares a termination, so the checkpoint it "
            "names is not a resume point"
        )


def test_an_interruption_reason_is_a_resume_point():
    """名单里的每一个被打断的词都是恢复点。"""
    for reason in pause_state.INTERRUPTION_REASONS:
        checkpoint = {"kind": "verification", "reason": reason}
        assert pause_state.is_resume_point(checkpoint), (
            f"reason {reason!r} names an interruption, so the checkpoint it "
            "names is a resume point"
        )


def test_a_checkpoint_with_no_reason_is_a_resume_point():
    """没有 reason 的检查点仍然是恢复点。

    The verification writer stores a null reason when it could not name one
    (``pause_reason_unavailable``) — a guessed reason would be worse than
    none, and a checkpoint that says "the work was stopped" is still an
    interruption.
    """
    assert pause_state.is_resume_point({"kind": "verification", "reason": None})
    assert pause_state.is_resume_point({"kind": "verification"})


def test_something_that_is_not_a_checkpoint_is_not_a_resume_point():
    """不是检查点的东西不是恢复点。"""
    assert not pause_state.is_resume_point(None)
    assert not pause_state.is_resume_point("verification")
    assert not pause_state.is_resume_point([])
