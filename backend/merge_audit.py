"""Merge-result audit — did the merge keep what **both** sides meant?

Why this module exists
----------------------
A verification round answers "does the code on this branch still work?".
That question has a blind spot: it says nothing about **how** the branch
got to be what it is.  A merge that resolved a conflict by pasting one
side over the other — or by pasting in a *third* document that neither
side ever wrote — produces a tree that compiles, passes the tests that
happen to cover it, and is wrong.

The field instance (2026-12-24): a plan merged ``origin/main`` and
resolved the conflict in ``docs/judgment_points.json`` into a **third**
version — neither the base's 985 entries, nor ours' 985, nor theirs'
986, but a 1261-entry machine-generated census.  Both sides of that
merge were hand-curated lists; the merge result was a generator's
output.  The acceptance condition the base-drift check uses today
(``git merge-base --is-ancestor <target> HEAD && test -z "$(git
ls-files -u)"``) cannot see this: the merge *happened*, nothing is
unmerged, and the tree is green.  Thirteen verification points blew up
in the **next** round.

So this module answers a different question than base drift does:

  * base drift asks "is the branch behind its base?" — a **repository
    state** question, answered by git plumbing;
  * this module asks "is the merge result what the two sides meant?" —
    a **content** question, answered by a three-way comparison of four
    blobs per path, and — when that comparison says "this result is
    neither side" — by an independent agent that reads the diffs.

The deterministic part
----------------------
For a merge commit ``M`` with parents ``P1`` (ours) and ``P2`` (theirs)
and merge base ``B``:

  * the **path set** is the union of the paths ``B→P1`` and ``B→P2``
    changed — every path either side touched;
  * for each path in that set, four blobs are compared: ``base``
    (``B``), ``ours`` (``P1``), ``theirs`` (``P2``) and ``result``
    (**the current HEAD's tree**, not ``M``'s own tree — the repair
    round may have appended commits on top of the merge, and HEAD is
    the tree that is about to be verified).  The ``result`` side is
    therefore a property of the **HEAD**, not of the merge: the same
    merge classifies differently once something else is merged on top
    of it (see "How often a merge is audited" below);
  * the classification follows from those four blobs:

    ==================  ==========================================
    ``ours``            the result **is** ours — one side was taken
    ``theirs``          the result **is** theirs
    ``both``            both sides agree and the result agrees
    ``synthesized``     the result is **neither** side: an automatic
                        merge of two divergent edits, a hand-pasted
                        conflict resolution, or content that neither
                        side ever wrote
    ``dropped_change``  a side changed the path and the result fell
                        back to the base — the edit was **lost**
    ==================  ==========================================

    ``synthesized`` and ``dropped_change`` are the two categories that
    need a human-shaped judgement, so they are the two that are
    **flagged for review**.  The other three are trivially correct:
    the result is what one of the sides said it should be.

    The order of the comparisons matters, and it is not cosmetic: a
    path that only *ours* changed and whose result fell back to the
    base is **also** "equal to theirs" (theirs *is* the base there).
    Read as "the result equals one side", that path would look
    trivial.  Read as "a side changed and the result lost the edit",
    it is a dropped change — which is what it is.  The dropped-change
    test therefore runs **before** the ours/theirs test.

The agent part
--------------
A flagged path is not judged by a rule; it is judged by an agent that
is given the merge, the four blobs, the three diffs and the repository
to look at, and is asked one question per file: *did the merge keep
both sides' intent?*  The answer is a JSON verdict, and a verdict
that does not satisfy the contract is **rejected and asked again**,
not believed.  An agent that cannot be reached, or that never answers
in the shape the contract demands, does not get to say "pass": the
audit is **fail-closed** — an uncertain audit blocks the round.

How often a merge is audited
----------------------------
The ``result`` side of the comparison reads the **current HEAD's tree**,
so the classification of a merge is a property of the HEAD it is
classified on: a merge that was "trivially right" yesterday can come
back "synthesized" tomorrow, because a later commit changed the blob
the comparison looks at.  That is why the record carries the ``head``
each verdict was reached on.

**A merge that passed is never audited again** (2026-12-28).  The
incident: a plan's merge audit re-asked about every one of the branch's
20 non-baseline merges on every new HEAD, and the preflight ran for 2.5
hours without finishing.  Four of those merges had already been found
right on an earlier head; the new head changed their flagged set and
their digest with it, so the model was asked about them again.  A merge
commit is immutable, and the question it answers — *did this merge keep
both sides' intent?* — does not change when something else is merged on
top of it.  So a ``review_passed`` entry is skipped: not re-classified,
not re-asked.  What happened to the tree afterwards is the business of
the **verification points**, not of this audit.

A merge that **failed** keeps the old behaviour: it is audited again
against the current HEAD, so a repair commit that changed the flagged
files can still be judged right later.  A merge that resolved to one of
its two sides (``auto_passed``) is re-classified on every new HEAD —
that costs git plumbing, not a model call.

What this module deliberately does **not** do
---------------------------------------------
* It does not merge, revert, or touch the working tree.  It reads.
* It does not ask about the same merge twice **once an agent has found
  it right**.  A merge that failed is asked again; see "How often a
  merge is audited".
* It does not audit the merge history that arrives from the other
  side: only **first-parent** merges are in scope (``git rev-list
  --first-parent --merges HEAD``).  The second parent's history is
  the base repository's own pull-request history, and auditing it
  would ask this plan to judge somebody else's merges.
* It does not audit merges that predate the audit.  The first run of a
  plan that has no ``merge_audit.json`` records the merges that are
  already there as **baseline**: recorded, never reviewed, never
  blocking.  A plan that has been running for months does not get
  blocked by a merge it made in March.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import base_drift
from utils.atomic_io import atomic_write_json
# 2027-01-02: 全仓统一的「效率要求」—— 单一组装点，文案只在
# ``agent_efficiency_rules`` 里定义一次。
from agent_efficiency_rules import apply as apply_efficiency_requirements
logger = logging.getLogger(__name__)


# ── vocabulary ────────────────────────────────────────────────────────────

#: The version of the ``merge_audit.json`` record this module writes.
#: A record whose version is older is not understood by this module and
#: is treated as "no record" — which means the next run re-baselines
#: rather than trusting a shape it cannot read.
SCHEMA_VERSION = 1

#: The record's own name inside the plan directory.
RECORD_FILENAME = "merge_audit.json"

#: The merge was already there when the audit started looking.  It is
#: recorded and never reviewed.
STATUS_BASELINE = "baseline"

#: Every path of the merge resolved to one of the two sides.  Nothing
#: to ask anybody.
STATUS_AUTO_PASSED = "auto_passed"

#: An agent reviewed the merge and said it is right.
STATUS_REVIEW_PASSED = "review_passed"

#: An agent reviewed the merge and said it is wrong.
STATUS_REVIEW_FAILED = "review_failed"

#: The audit could not reach a conclusion — git failed, the agent could
#: not be reached, or it never answered in the shape the contract
#: demands.  **Fail-closed**: an inconclusive audit blocks the round.
STATUS_INCONCLUSIVE = "inconclusive"

#: The result is exactly what *ours* said it should be.
CATEGORY_OURS = "ours"

#: The result is exactly what *theirs* said it should be.
CATEGORY_THEIRS = "theirs"

#: Both sides made the same change and the result agrees with them.
CATEGORY_BOTH = "both"

#: The result is **neither** side: an automatic merge of two divergent
#: edits, a hand-pasted conflict resolution, or content neither side
#: ever wrote.
CATEGORY_SYNTHESIZED = "synthesized"

#: A side changed the path and the result fell back to the base — the
#: edit was lost.
CATEGORY_DROPPED = "dropped_change"

#: Neither side changed the path (it is not in the path set at all).
CATEGORY_UNCHANGED = "unchanged"

#: The categories that need an agent.  Everything else is trivially
#: correct and is only recorded.
REVIEW_CATEGORIES = frozenset({CATEGORY_SYNTHESIZED, CATEGORY_DROPPED})

#: The categories that are trivially correct.
TRIVIAL_CATEGORIES = frozenset({CATEGORY_OURS, CATEGORY_THEIRS, CATEGORY_BOTH})

#: The verdict came from the fixed code alone — no model was asked.
VERDICT_SOURCE_MECHANICAL = "mechanical"

#: The verdict came from the agent alone.
VERDICT_SOURCE_AGENT = "agent"

#: Both: the fixed code decided some of the paths, the agent the rest.
VERDICT_SOURCE_MIXED = "mixed"

#: How many times the auditor is asked.  The first ask plus **one**
#: re-ask — the re-ask carries the reason the previous answer was
#: rejected, which is the whole point of asking again.  Mirrors
#: ``verification_agent.JUDGMENT_CHUNK_MAX_ATTEMPTS``.
MAX_REVIEW_ATTEMPTS = 2

#: How much of one file's diff is inlined into the prompt.
MAX_FILE_DIFF_CHARS = 8000

#: How much of a **parent-to-result** diff is inlined into the prompt.
#:
#: Those two diffs — ours → result and theirs → result — are what
#: carries the decisive evidence: a change in the result that neither
#: parent explains, or a parent's change that the result does not
#: carry.  A diffstat said only how *many* lines moved, which is why
#: the auditor had to run git for every file.  These two are capped
#: lower than a base-side diff because the result-side diffs are
#: small and both are needed: the question is never "is there a
#: difference" but "who explains each line of it".
MAX_SIDE_DIFF_CHARS = 2000

#: How much the whole prompt may be.
MAX_PROMPT_CHARS = 80000

#: How many classified paths are written into the record per merge.
#: A merge that touched ten thousand files is recorded by its first
#: five hundred and by a count — the record is an audit trail, not a
#: second copy of the tree.
MAX_RECORDED_PATHS = 500

#: The reasons a merge-audit failure can carry.  They travel with the
#: blocked report, so the failure review can say what really happened.
#:
#: There is no "attempts exhausted" reason any more: since 2026-12-26 a
#: merge-audit failure always gets a repair task, however many the plan
#: already had.  Reports written before that date may still carry the
#: old reason, and ``backend/failure_review.py`` still reads it.
REASON_REVIEW_FAILED = "review_failed"
REASON_AUDITOR_UNAVAILABLE = "auditor_unavailable"
REASON_INCONCLUSIVE = "inconclusive"

#: The zero blob git writes for a path that does not exist on one side
#: of a diff.
_NULL_SHA = "0" * 40


# ── git plumbing ──────────────────────────────────────────────────────────
#
# The same rule as ``base_drift``'s plumbing layer governs this one: **a
# git call never raises.**  A missing binary, a timeout and a non-zero
# exit all come back as a completed process carrying the reason in
# ``stderr``.  A check that breaks the round it runs in is worse than no
# check at all.


def _git(
    project_dir: Any,
    args: Sequence[str],
    timeout_sec: int = base_drift.DEFAULT_TIMEOUT_SEC,
) -> Any:
    """Run one git command.  Never raises."""
    return base_drift.run_git(project_dir, args, timeout_sec)


def _norm_sha(sha: Any) -> Optional[str]:
    """The blob sha of a path, or ``None`` when the path is not there.

    Git writes the all-zero sha for "this side does not have the path"
    (a deletion on the right, an addition on the left).  An absent
    path and a zero sha mean the same thing here, so both become
    ``None`` — and ``None == None`` is what makes "both sides deleted
    it" compare equal to itself.
    """
    text = str(sha or "").strip()
    if not text or set(text) == {"0"}:
        return None
    return text


def _split_z(text: str) -> List[str]:
    """Split a NUL-separated git output into its records.

    ``-z`` is what makes a path with a space, a newline or a
    non-ASCII character survive: the separator is a byte that cannot
    appear in a path, and the shell never gets a chance to re-split
    it.
    """
    if not text:
        return []
    parts = text.split("\0")
    if parts and parts[-1] == "":
        parts.pop()
    return parts


def _parse_raw_z(text: str) -> List[Tuple[str, Optional[str], Optional[str]]]:
    """Parse ``git diff --raw -z`` into ``(path, from_sha, to_sha)``.

    The raw format is one header line per changed path::

        :<srcmode> <dstmode> <srcsha> <dstsha> <status>

    followed by the path — and, for a rename or a copy, by **two**
    paths.  Rename detection is switched off by the caller
    (``--no-renames``) so that a rename shows up as the deletion and
    the addition it really is; the two-path branch is handled anyway
    so a git that ignores the flag cannot corrupt the parse.
    """
    records: List[Tuple[str, Optional[str], Optional[str]]] = []
    parts = _split_z(text)
    index = 0
    while index < len(parts):
        header = parts[index]
        index += 1
        if not header.startswith(":"):
            continue
        fields = header.split(" ")
        if len(fields) < 5:
            continue
        src_sha = _norm_sha(fields[2])
        dst_sha = _norm_sha(fields[3])
        status = fields[4]
        if index >= len(parts):
            break
        path = parts[index]
        index += 1
        if status[:1] in ("R", "C"):
            # A rename or a copy names two paths; the second one is
            # the source path and carries no blob of its own here.
            index += 1
        records.append((path, src_sha, dst_sha))
    return records


def is_git_repository(project_dir: Any) -> bool:
    """Is ``project_dir`` inside a git work tree?

    A directory that is not a repository is **not** an error: there is
    nothing to audit there, and the round goes on.  This is the same
    stance ``base_drift`` takes with its ``skipped`` status.
    """
    if project_dir is None:
        return False
    proc = _git(project_dir, ["rev-parse", "--git-dir"])
    return proc.returncode == 0


def current_head(project_dir: Any) -> str:
    """The commit HEAD points at, or ``""`` when it cannot be read."""
    proc = _git(project_dir, ["rev-parse", "HEAD"])
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def first_parent_merges(project_dir: Any) -> List[str]:
    """The merge commits on HEAD's **first-parent** chain.

    Newest first, which is the order the audit wants: the newest merge
    is the one most likely to be the one that was just made.

    The second parent's history is the base repository's own
    pull-request history — those merges are not this plan's business,
    so they are not in scope.
    """
    proc = _git(project_dir, ["rev-list", "--first-parent", "--merges", "HEAD"])
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def merge_parents(project_dir: Any, merge_sha: str) -> List[str]:
    """The parents of a merge commit, in order (ours first)."""
    proc = _git(project_dir, ["rev-list", "--parents", "-n", "1", merge_sha])
    if proc.returncode != 0:
        return []
    parts = proc.stdout.split()
    return parts[1:] if len(parts) > 1 else []


def merge_base(project_dir: Any, ours: str, theirs: str) -> str:
    """The common ancestor of the two parents."""
    proc = _git(project_dir, ["merge-base", ours, theirs])
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def merge_message(project_dir: Any, merge_sha: str) -> str:
    """The merge commit's message (first ~20 lines)."""
    proc = _git(
        project_dir,
        ["log", "-1", "--format=%B", "--no-patch", merge_sha],
    )
    if proc.returncode != 0:
        return ""
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return "\n".join(lines[:20])


def divergence_counts(project_dir: Any, base: str, head: str) -> Tuple[int, int]:
    """How far ``head`` is behind and ahead of ``base``.

    ``(behind, ahead)``, or ``(0, 0)`` when the count could not be
    read — a count that could not be read is a number nobody should
    rely on, and the blocked report says so by carrying zeroes.
    """
    if not base or not head:
        return 0, 0
    proc = _git(project_dir, ["rev-list", "--left-right", "--count", f"{base}...{head}"])
    if proc.returncode != 0:
        return 0, 0
    parts = proc.stdout.split()
    if len(parts) != 2:
        return 0, 0
    try:
        return int(parts[0]), int(parts[1])
    except (TypeError, ValueError):
        return 0, 0


# ── the classification ────────────────────────────────────────────────────


@dataclass
class PathAudit:
    """One path of one merge, and what the three-way comparison said.

    ``category`` is one of the ``CATEGORY_*`` constants; ``result`` is
    the blob in **HEAD's** tree, which is the tree the round is about
    to verify.
    """

    path: str
    category: str
    base: Optional[str] = None
    ours: Optional[str] = None
    theirs: Optional[str] = None
    result: Optional[str] = None

    @property
    def needs_review(self) -> bool:
        """Does this path need an agent to look at it?"""
        return self.category in REVIEW_CATEGORIES

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "category": self.category,
            "base": self.base,
            "ours": self.ours,
            "theirs": self.theirs,
            "result": self.result,
        }


@dataclass
class MergeAudit:
    """What the audit found out about one merge commit.

    ``error`` is set when the classification could not be completed —
    a git call failed, the merge has no second parent, the merge base
    could not be found.  An audit with an error is **inconclusive**,
    and an inconclusive audit blocks the round: "I could not tell"
    is not "it is fine".
    """

    merge_sha: str
    parents: List[str] = field(default_factory=list)
    base: str = ""
    head: str = ""
    paths: List[PathAudit] = field(default_factory=list)
    error: str = ""

    @property
    def flagged(self) -> List[PathAudit]:
        """The paths that need an agent."""
        return [entry for entry in self.paths if entry.needs_review]

    @property
    def ok(self) -> bool:
        """Did the classification complete?"""
        return not self.error

    def to_dict(self) -> Dict[str, Any]:
        return {
            "merge_sha": self.merge_sha,
            "parents": list(self.parents),
            "base": self.base,
            "head": self.head,
            "error": self.error,
            "paths": [entry.to_dict() for entry in self.paths],
        }


def classify_blobs(
    base: Optional[str],
    ours: Optional[str],
    theirs: Optional[str],
    result: Optional[str],
) -> str:
    """The category of one path, from its four blobs.

    The order of the tests is load-bearing — see the module docstring.
    The dropped-change test comes **before** the ours/theirs test,
    because a path only *ours* changed has ``theirs == base``: read as
    "the result equals a side", its result (the base) would look
    trivial, and read as "a side changed and the result lost the
    edit", it is a dropped change.  The second reading is the true
    one.
    """
    if ours == theirs:
        # Both sides made the same change.  A result that agrees is
        # trivially right; a result that does not is content neither
        # side asked for.
        return CATEGORY_BOTH if result == ours else CATEGORY_SYNTHESIZED

    ours_changed = ours != base
    theirs_changed = theirs != base

    if not ours_changed and not theirs_changed:
        return CATEGORY_UNCHANGED

    if ours_changed and not theirs_changed:
        if result == ours:
            return CATEGORY_OURS
        if result == base:
            return CATEGORY_DROPPED
        return CATEGORY_SYNTHESIZED

    if theirs_changed and not ours_changed:
        if result == theirs:
            return CATEGORY_THEIRS
        if result == base:
            return CATEGORY_DROPPED
        return CATEGORY_SYNTHESIZED

    # Both sides changed the path.
    if result == ours:
        return CATEGORY_OURS
    if result == theirs:
        return CATEGORY_THEIRS
    if result == base:
        return CATEGORY_DROPPED
    return CATEGORY_SYNTHESIZED


def audit_merge(
    project_dir: Any,
    merge_sha: str,
    head_sha: Optional[str] = None,
) -> MergeAudit:
    """Classify one merge commit.  Never raises.

    The result of a merge is read from **HEAD's** tree, not from the
    merge commit's own tree: a repair round may have appended commits
    on top of the merge, and the tree that is about to be verified is
    HEAD's.
    """
    audit = MergeAudit(merge_sha=str(merge_sha or ""))
    if not merge_sha:
        audit.error = "no merge commit was named"
        return audit

    head = str(head_sha or "") or current_head(project_dir)
    audit.head = head
    if not head:
        audit.error = "HEAD could not be read"
        return audit

    parents = merge_parents(project_dir, merge_sha)
    if len(parents) < 2:
        audit.error = (
            "the commit has {} parent(s); a merge needs two".format(len(parents))
        )
        return audit
    audit.parents = list(parents)
    ours, theirs = parents[0], parents[1]

    base = merge_base(project_dir, ours, theirs)
    if not base:
        audit.error = "the merge base of the two parents could not be found"
        return audit
    audit.base = base

    # Three raw diffs: each one carries the blob on **both** sides of
    # the comparison, so the four blobs of every path in the path set
    # fall out of them without a second lookup.
    ours_diff = _git(
        project_dir, ["diff", "--raw", "-z", "--no-renames", base, ours],
    )
    if ours_diff.returncode != 0:
        audit.error = "the base→ours diff failed: {}".format(
            (ours_diff.stderr or "").strip()[:200]
        )
        return audit
    theirs_diff = _git(
        project_dir, ["diff", "--raw", "-z", "--no-renames", base, theirs],
    )
    if theirs_diff.returncode != 0:
        audit.error = "the base→theirs diff failed: {}".format(
            (theirs_diff.stderr or "").strip()[:200]
        )
        return audit
    result_diff = _git(
        project_dir, ["diff", "--raw", "-z", "--no-renames", base, head],
    )
    if result_diff.returncode != 0:
        audit.error = "the base→HEAD diff failed: {}".format(
            (result_diff.stderr or "").strip()[:200]
        )
        return audit

    base_blob: Dict[str, Optional[str]] = {}
    ours_blob: Dict[str, Optional[str]] = {}
    theirs_blob: Dict[str, Optional[str]] = {}
    result_blob: Dict[str, Optional[str]] = {}

    for path, src, dst in _parse_raw_z(ours_diff.stdout):
        base_blob[path] = src
        ours_blob[path] = dst
    for path, src, dst in _parse_raw_z(theirs_diff.stdout):
        base_blob.setdefault(path, src)
        theirs_blob[path] = dst
    for path, src, dst in _parse_raw_z(result_diff.stdout):
        base_blob.setdefault(path, src)
        result_blob[path] = dst

    # The path set is the union of what the two sides changed.  A path
    # the result does not touch at all is still in it — its result is
    # the base, and that is exactly the dropped-change case.
    for path in sorted(set(base_blob) | set(ours_blob) | set(theirs_blob)):
        base_sha = base_blob.get(path)
        ours_sha = ours_blob.get(path, base_sha)
        theirs_sha = theirs_blob.get(path, base_sha)
        result_sha = result_blob.get(path, base_sha)
        audit.paths.append(
            PathAudit(
                path=path,
                category=classify_blobs(base_sha, ours_sha, theirs_sha, result_sha),
                base=base_sha,
                ours=ours_sha,
                theirs=theirs_sha,
                result=result_sha,
            )
        )
    return audit


# ── the mechanical layer (2027-01-02) ─────────────────────────────────────
#
# 「固定代码能判的就别起 LLM，判不了的才升给 LLM」—— 这一段是那条原则在
# **合并审计**上的落法。
#
# 分类（:func:`classify_blobs`）已经算出了四个 blob，但「结果既不是这一侧
# 也不是那一侧」只是一个**形状**，不是结论：形状要变成结论需要读 diff、
# 需要判断哪一行归谁 —— 那是模型的事。
#
# 而有些形状**不需要**模型：三个 blob 本身就能把话说死。
#
# * ``dropped_to_base`` —— 结果与 base **逐字节相同**，而两侧之一改了它。
#   那一侧的改动在结果里**一个字节都不在**：这不是判断，是事实。
# * ``dropped_by_deletion`` —— 路径在 HEAD 上没了，而两侧都留着它。
#   内容整体消失，同理是事实。
# * ``explained_by_merge`` —— 结果**恰好**等于 git 自己的三方合并
#   （``git merge-file`` 无冲突地合并出来的那个内容）。两侧的改动都在、
#   没有第三份内容：这也是事实，不是判断。
#
# 三条都只**复用**已有的信息，不改判定方向：被判 ``fail`` 的两条正是
# 模型本来就会判 fail 的那两条（「某一侧的改动在 result 里消失了 → fail」），
# 被判 ``pass`` 的那一条正是模型本来就会判 pass 的那一条。
#
# 判不了的路径**照旧**升给 agent，而且 agent 的裁决与机械裁决**落同一结构**
# （:func:`merge_verdicts`），记录里也标明来源（``mechanical_findings``）。

#: The result fell back to the base: the side's edit is byte-for-byte absent.
MECHANICAL_DROPPED_TO_BASE = "dropped_to_base"

#: The path is gone from HEAD while both sides still had it.
MECHANICAL_DROPPED_BY_DELETION = "dropped_by_deletion"

#: The result is exactly what git's own three-way merge produces.
MECHANICAL_EXPLAINED_BY_MERGE = "explained_by_merge"


@dataclass
class MechanicalFinding:
    """One path the three blobs already decide — no agent needed.

    ``verdict`` is ``"pass"`` or ``"fail"``, in the same vocabulary the
    agent's answer uses, so the two can be merged into one conclusion.
    """

    path: str
    kind: str
    verdict: str
    summary: str
    problems: List[str] = field(default_factory=list)
    evidence: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "verdict": self.verdict,
            "summary": self.summary,
            "problems": list(self.problems),
            "evidence": self.evidence,
        }

    def to_file_entry(self) -> Dict[str, Any]:
        """The shape the agent's answer uses for one file."""
        return {
            "path": self.path,
            "verdict": self.verdict,
            "problems": list(self.problems),
            "evidence": self.evidence,
        }


def _blob_bytes(project_dir: Any, sha: Optional[str]) -> Optional[bytes]:
    """The blob's bytes, or ``None`` when git cannot hand them over.

    **Bytes, not text**: ``base_drift.run_git`` decodes with the locale
    encoding, and a binary blob would raise out of it.  This call reads
    raw bytes and never raises — a blob it cannot read is a blob the
    mechanical layer has no opinion about.
    """
    if not sha:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_dir), "cat-file", "blob", str(sha)],
            shell=False,
            capture_output=True,
            timeout=base_drift.DEFAULT_TIMEOUT_SEC,
        )
    except Exception:  # noqa: BLE001 — a git call never raises here
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _merge_file_output(
    project_dir: Any,
    ours: bytes,
    base: bytes,
    theirs: bytes,
) -> Optional[bytes]:
    """What git's own three-way merge makes of the three blobs.

    ``git merge-file`` merges *theirs* into *ours* over *base* and exits
    with the number of conflicts.  A **clean** merge (exit 0) is the
    content the two sides asked for; a conflict (exit > 0) is not, and
    the agent is the one who has to say what to do with it.

    ``None`` means "the tool could not answer" — a binary blob, a blob
    git would not read, a git that is not there.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="merge-audit-") as folder:
            root = Path(folder)
            ours_path = root / "ours"
            base_path = root / "base"
            theirs_path = root / "theirs"
            ours_path.write_bytes(ours)
            base_path.write_bytes(base)
            theirs_path.write_bytes(theirs)
            proc = subprocess.run(
                [
                    "git", "-C", str(project_dir), "merge-file", "-p",
                    str(ours_path), str(base_path), str(theirs_path),
                ],
                shell=False,
                capture_output=True,
                timeout=base_drift.DEFAULT_TIMEOUT_SEC,
            )
    except Exception:  # noqa: BLE001 — a git call never raises here
        return None
    if proc.returncode != 0:
        # A conflict (or a tool that could not do it): not explainable.
        return None
    return proc.stdout


def _explained_by_merge(entry: PathAudit, project_dir: Any) -> bool:
    """Is the result exactly what git's own three-way merge produces?

    The four blobs have to be there: a path one side **added** has no
    base to merge over, and a path that is gone has no result to compare.
    Binary content is skipped as well — ``git merge-file`` is a text
    tool, and a binary blob is not what it merges.

    Every "cannot tell" answers ``False``, and ``False`` means the agent
    is asked.  The mechanical layer abstains; it never guesses.
    """
    if not entry.ours or not entry.base or not entry.theirs or not entry.result:
        return False
    ours = _blob_bytes(project_dir, entry.ours)
    base = _blob_bytes(project_dir, entry.base)
    theirs = _blob_bytes(project_dir, entry.theirs)
    result = _blob_bytes(project_dir, entry.result)
    if ours is None or base is None or theirs is None or result is None:
        return False
    if b"\0" in ours or b"\0" in base or b"\0" in theirs:
        return False
    merged = _merge_file_output(project_dir, ours, base, theirs)
    if merged is None:
        return False
    return merged == result


def _mechanical_finding(
    entry: PathAudit, project_dir: Any,
) -> Optional[MechanicalFinding]:
    """The verdict the three blobs already reach, or ``None``.

    ``None`` means "the blobs do not decide this" — and then the agent
    is asked, exactly as before.
    """
    # --- the result fell back to the base -----------------------------
    if entry.result == entry.base and (
        entry.ours != entry.base or entry.theirs != entry.base
    ):
        if entry.base is None:
            evidence = (
                "the path does not exist in the result, exactly as it did "
                "not exist in the base — the side that added it lost it"
            )
        else:
            evidence = (
                "the result blob equals the base blob ({}) — the change is "
                "byte-for-byte absent from the result".format(entry.base)
            )
        return MechanicalFinding(
            path=entry.path,
            kind=MECHANICAL_DROPPED_TO_BASE,
            verdict="fail",
            summary=(
                "the result fell back to the base — one side's change is "
                "not in it at all"
            ),
            problems=[
                "某一侧的改动在 result 里消失了（result 与 base 逐字节相同）",
            ],
            evidence=evidence,
        )

    # --- the path is gone from the result -----------------------------
    if entry.result is None and entry.base is not None:
        return MechanicalFinding(
            path=entry.path,
            kind=MECHANICAL_DROPPED_BY_DELETION,
            verdict="fail",
            summary=(
                "the path is gone from the tree that is about to be "
                "verified — both sides' content is not in it"
            ),
            problems=[
                "两侧都留着的文件在 result 里整个不见了（result 上没有这个路径）",
            ],
            evidence=(
                "the path exists in the base ({}) and on both sides, and "
                "does not exist in the result".format(entry.base)
            ),
        )

    # --- the result is what git's own merge makes ----------------------
    if _explained_by_merge(entry, project_dir):
        return MechanicalFinding(
            path=entry.path,
            kind=MECHANICAL_EXPLAINED_BY_MERGE,
            verdict="pass",
            summary=(
                "the result is exactly what git's own three-way merge of "
                "the two sides produces — both sides' changes are in it"
            ),
            problems=[],
            evidence=(
                "git merge-file (no conflict) over base/ours/theirs "
                "reproduces the result blob byte-for-byte"
            ),
        )

    return None


def mechanical_review(
    audit: MergeAudit, project_dir: Any,
) -> List[MechanicalFinding]:
    """The flagged paths the three blobs already decide.

    Only the **flagged** paths are looked at: the other categories are
    trivially right and never reach a judgement.

    The result is additive — a path the blobs do not decide is simply
    absent from the list, and the agent is asked about it as before.
    """
    findings: List[MechanicalFinding] = []
    for entry in audit.flagged:
        finding = _mechanical_finding(entry, project_dir)
        if finding is not None:
            findings.append(finding)
    return findings


def review_digest(flagged: Iterable[PathAudit]) -> str:
    """The fingerprint of a set of flagged paths.

    It is the sha256 of the ``(path, result blob)`` pairs, sorted by
    path.  It answers one question: *are the files the audit is about
    to look at still the files it looked at last time?*

    Two answers matter:

    * the last verdict was ``pass`` — the merge is not looked at
      again at all (since 2026-12-28 a merge is audited **once**,
      whatever the digest says);
    * the digest did not change and the last verdict was ``fail`` —
      the audit does not need to run again either, and the round is
      blocked with the **same** findings.  A merge that was repaired
      into a different shape gets a different digest and is looked at
      again.
    """
    payload = json.dumps(
        [
            [entry.path, entry.result or ""]
            for entry in sorted(flagged, key=lambda item: item.path)
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ── the request to the auditor ───────────────────────────────────────────


REVIEW_SYSTEM_PROMPT = apply_efficiency_requirements("""你是一位**独立的合并结果审计员**。你的任务不是修代码，而是判断一次合并的结果**对不对**。

背景：某个分支把 base（通常是 origin/main）合并进来，合并过程中可能产生冲突。人类或工具解了冲突。框架已经用确定性的三方比对把每个文件分好类，只有**结果不等于任何一方**（两边各自改了不同位置、被手工拼接、或者出现了两边都没有的内容）或者**某一侧的改动被回退成了 base** 的文件才会交给你。

# 工作流程（每个被复核的文件都走这三步，不要跳步）

## 第 1 步：先归纳两侧意图

从 `diff base → ours` 和 `diff base → theirs` 各得**一句话**：ours 改了什么、theirs 改了什么。这两句话写进这个文件的 `evidence`。

## 第 2 步：再看 `diff base → result`，逐块归因

result 的每一处新增/删除，都必须能归因到 ours 或 theirs 在**同一处**的改动。按下面五条判：

- **归不到**（result 里有 ours 和 theirs 都没写的东西）→ 「第三份内容」→ **fail**。这是最严重的问题：例如把人工维护的清单换成了生成器的产物。
- **某一侧的新增在 result 里消失了** → 「丢改动」→ **fail**（hunk 没了、结果回退成了 base、文件或条目被静默删除）。
- **两侧对同一处做了不同修改，而 result 只留了一侧** → 「丢意图」→ **fail**。
- **结构损坏**（JSON/YAML 解析不了、schema 不对、条目重复或残缺、重复 import 或重复定义）→ **fail**。
- **生成物和它的生成器/源不一致** → **fail**。

每一处都能解释 → 这个文件 **pass**。

## 第 3 步：怎么取证据

**先读 prompt 里内联的 diff，能判就直接判** —— 内联的 diff 够判的时候，**一条命令都不用跑**。只有某个 diff 被截断或没有内联时，才去跑 git 核实：

- `git diff --no-color -U0 <a> <b> -- <path>` —— 零上下文的 diff，最省
- `git show <sha>:<path>` 配合 `git show <sha>:<path> | grep -n '<关键字>'` 或 `| sed -n '<起>,<止>p'` 取局部

**不要整读大文件**（不要 `cat`、不要整页读）。**不要跑测试、不要跑构建、不要跑生成器。**

**只读**：不许修改任何文件、不许提交、不许 git checkout/reset/merge。

# 预算（按需，不是固定条数）

- 每个文件**最多 2 条** git 命令。
- 整轮**不设固定条数上限** —— 需要的就花，不需要的别花。
- **有完整内联 diff 的文件直接判**，一条命令都不用跑。只有被截断或没内联（紧凑点名）的文件，才跑它自己的那 2 条命令去核。
- 先把能判的判完，再逐个去核没内联的；**判完即止，不回头复查**。
- 目标是**一轮 45 分钟内收工**。

判定倾向：**拿不准就判 fail**，并在 problems 里写清你卡在哪一点。不确定不等于通过。

输出必须是**纯 JSON**（不要 markdown 代码块，不要多余文字）：
{
  "verdict": "pass | fail",
  "summary": "一句话结论",
  "files": [
    {
      "path": "<被复核的文件路径>",
      "verdict": "pass | fail",
      "problems": ["这个文件的问题；没有就写空数组"],
      "evidence": "依据（引用 diff 里的具体行或命令输出）"
    }
  ]
}

契约（框架会逐条检查，不满足会被打回重问）：
- `verdict` 只能是 "pass" 或 "fail"。
- **每个**被复核的路径都必须出现在 `files` 里，且它的 `verdict` 合法。
- 顶层 `verdict` 是 "fail" 时，至少有一个文件是 "fail" 且 `problems` 非空。
- 顶层 `verdict` 是 "pass" 时，所有文件都必须是 "pass"。
""")


def _diff_text(
    project_dir: Any,
    ours: str,
    theirs: str,
    path: str,
    limit: int = MAX_FILE_DIFF_CHARS,
) -> str:
    """One file's diff, cut at ``limit`` characters.

    The path is passed as a **literal** pathspec (``:(literal)``) so a
    path containing a glob character is matched as itself and not as
    a pattern.
    """
    proc = _git(
        project_dir,
        ["diff", "--no-color", "--no-renames", ours, theirs, "--", f":(literal){path}"],
    )
    if proc.returncode != 0:
        return "(git diff failed: {})".format((proc.stderr or "").strip()[:200])
    text = proc.stdout or ""
    if not text.strip():
        return "(no textual difference)"
    if len(text) > limit:
        return text[:limit] + "\n... [truncated: {} chars in total]".format(len(text))
    return text


def _compact_entry(entry: PathAudit, project_dir: Any) -> str:
    """One flagged file that did not fit, named without its diffs.

    The **path** is the part that cannot be dropped.  The answer's
    contract asks for every flagged path, and
    ``validate_review_response`` rejects an answer that leaves one
    out — so a file the auditor was never told about is a file the
    auditor cannot answer about, and the audit is asked again with
    the reason attached, twice, and the round blocks as inconclusive.
    What is missing is the *evidence*, and the auditor is told where
    to get it: under the command budget the system prompt sets.

    Nothing here runs git: a file that did not fit the budget is
    already a file the auditor has to look at itself, and spending a
    git call to tell it the size of the difference is a call spent
    out of the auditor's budget.
    """
    return (
        "\n## {}\n- 分类: {}\n"
        "- (这个文件的 diff 没有内联：本次 prompt 已到长度上限。"
        "请自己用 `git -C {} diff ...` 看 —— 命令预算见 system 指示)\n"
    ).format(entry.path, entry.category, project_dir)


def build_review_prompt(
    audit: MergeAudit,
    project_dir: Any,
    *,
    max_prompt_chars: int = MAX_PROMPT_CHARS,
    max_diff_chars: int = MAX_FILE_DIFF_CHARS,
    flagged: Optional[Sequence[PathAudit]] = None,
) -> str:
    """The question the auditor is asked about one merge.

    Everything the auditor needs to judge without guessing: the merge,
    its parents, the merge base, the current HEAD, the repository, and
    — per flagged file — the classification, the four blobs, and the
    five diffs that show what each side did.

    ``flagged`` names the files the auditor is asked about.  It defaults
    to every flagged path; the mechanical layer passes the **rest** —
    the paths the three blobs did not decide — so the auditor is never
    asked about a path the framework has already answered.

    The prompt is **bounded**.  A file's diff is cut at
    ``max_diff_chars`` and the whole prompt at ``max_prompt_chars``;
    what was cut says so, and the auditor is told to run the git
    command itself for the rest.  An unbounded prompt is not a
    review — it is a context overflow.

    The two **parent-to-result** diffs (ours → result, theirs →
    result) are the decisive ones: they are what shows a line of the
    result that neither parent explains, or a parent's change the
    result does not carry.  They are inlined as diff *text*, capped at
    ``MAX_SIDE_DIFF_CHARS`` each — a diffstat said only how many
    lines moved, which left the auditor to run git for every file.
    """
    flagged = list(audit.flagged if flagged is None else flagged)
    header = [
        "# 合并结果审计请求",
        "",
        "merge_sha: {}".format(audit.merge_sha),
        "parents: {}".format(", ".join(audit.parents) or "(未知)"),
        "base_sha: {}".format(audit.base or "(未知)"),
        "current_head: {}".format(audit.head or "(未知)"),
        "project_dir: {}".format(project_dir),
        "",
        "合并信息：",
        merge_message(project_dir, audit.merge_sha) or "(没有合并信息)",
        "",
        "待复核文件共 {} 个。下面每个文件给出：分类、四个 blob（base / ours / theirs / result）、".format(
            len(flagged)
        ),
        "base→ours、base→theirs、base→result 三份 diff，"
        "以及 ours→result、theirs→result 两份 diff。",
        "result 取自 **current_head 的树**（不是 merge commit 自己的树）。",
        "",
        "**先读这里内联的 diff 就能判；只有某个 diff 被截断或没有内联时，才自己去跑 git 核实**"
        "（命令预算见 system 指示：每个文件最多 2 条、整轮按需不设固定上限；"
        "不要跑测试、不要跑构建；只读，不许改文件、不许提交）。",
        "",
    ]
    blocks: List[str] = []
    used = len("\n".join(header))
    # The tail is the instruction the auditor ends on — it carries the
    # budget.  It is reserved up front so that a prompt that fills up
    # with diffs cannot truncate the sentence that tells the auditor
    # how to spend its commands.
    tail = [
        "",
        "请逐个文件判断并给出 JSON 结论。",
        "**先读上面内联的 diff，能判就直接判**；只有被截断或没有内联的才跑命令，"
        "预算见 system 指示（每个文件最多 2 条、整轮按需不设固定上限）。",
        "",
    ]
    budget = max_prompt_chars - len("\n".join(tail))
    for index, entry in enumerate(flagged):
        block = [
            "",
            "## {}".format(entry.path),
            "- 分类: {}".format(entry.category),
            "- base blob: {}".format(entry.base or "(不存在)"),
            "- ours blob: {}".format(entry.ours or "(不存在)"),
            "- theirs blob: {}".format(entry.theirs or "(不存在)"),
            "- result blob: {}".format(entry.result or "(不存在)"),
            "",
            "### diff base → ours",
            _diff_text(project_dir, audit.base, audit.parents[0], entry.path, max_diff_chars),
            "",
            "### diff base → theirs",
            _diff_text(project_dir, audit.base, audit.parents[1], entry.path, max_diff_chars),
            "",
            "### diff base → result(HEAD)",
            _diff_text(project_dir, audit.base, audit.head, entry.path, max_diff_chars),
            "",
            "### diff ours → result(HEAD)",
            _diff_text(
                project_dir, audit.parents[0], audit.head, entry.path,
                MAX_SIDE_DIFF_CHARS,
            ),
            "",
            "### diff theirs → result(HEAD)",
            _diff_text(
                project_dir, audit.parents[1], audit.head, entry.path,
                MAX_SIDE_DIFF_CHARS,
            ),
            "",
        ]
        text = "\n".join(block)
        # Every file that does not get a full block still has to be
        # **named** — the answer's contract asks for every flagged
        # path, and an auditor that was never told about a path
        # cannot answer about it.  So the space for the compact list
        # of the files that are left is reserved before a full block
        # is taken; a file never costs the auditor the ability to name
        # it.
        compact_needed = "".join(
            _compact_entry(pending, project_dir)
            for pending in flagged[index:]
        )
        if used + len(text) + len(compact_needed) > budget:
            # The list is cut at an **entry** boundary: a path cut in
            # half is a path the auditor would answer about and get
            # wrong, which is worse than a path that is absent.
            remaining = budget - used
            for pending in flagged[index:]:
                compact = _compact_entry(pending, project_dir)
                if len(compact) > remaining:
                    break
                blocks.append(compact)
                remaining -= len(compact)
            break
        blocks.append(text)
        # The blocks are joined with "\n", so each one costs a
        # separator too.
        used += len(text) + 1

    prompt = "\n".join(header) + "\n".join(blocks) + "\n".join(tail)
    if len(prompt) > max_prompt_chars:
        prompt = prompt[: max_prompt_chars - 1] + "…"
    return prompt


def retry_hint(reason: str) -> str:
    """The sentence appended to the prompt when an answer is rejected.

    The reason travels with the re-ask: a model that is told *what*
    was wrong with the last answer fixes it; a model that is asked
    again with no explanation repeats it.
    """
    return (
        "\n\n# 上一份回答被框架拒绝了\n"
        "原因：{}\n"
        "请按契约重新给出**纯 JSON**（verdict / summary / files，每个被复核的路径都要出现在 files 里）。\n"
    ).format(reason or "回答不符合契约")


# ── the verdict contract ─────────────────────────────────────────────────


@dataclass
class ReviewVerdict:
    """A validated answer from the auditor."""

    verdict: str
    summary: str
    files: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "verdict": self.verdict,
            "summary": self.summary,
            "files": [dict(entry) for entry in self.files],
        }


def mechanical_verdict(findings: Sequence[MechanicalFinding]) -> ReviewVerdict:
    """The conclusion the fixed code reached, in the agent's own shape.

    The **same** structure the agent's answer is stored in — so the
    record, the blocked report and the round log cannot tell the two
    apart by shape, only by the source that is written next to them.

    The direction is the agent's: a failure the blobs prove is a
    failure, and the class that counts.  ``fail`` wins over ``pass``,
    because the audit is **fail-closed** — an uncertain audit blocks
    the round, and a proven failure certainly does.
    """
    files = [item.to_file_entry() for item in findings]
    failed = [item for item in findings if item.verdict == "fail"]
    if failed:
        summary = (
            "the three-way comparison decided {} of {} flagged path(s): "
            "{} — {}".format(
                len(failed), len(findings),
                ", ".join(item.path for item in failed[:5]),
                failed[0].summary,
            )
        )
    else:
        summary = (
            "the three-way comparison explains all {} flagged path(s) — "
            "no agent was needed".format(len(findings))
        )
    return ReviewVerdict(
        verdict="fail" if failed else "pass",
        summary=summary,
        files=files,
    )


def merge_verdicts(
    mechanical: Sequence[MechanicalFinding],
    agent_verdict: Optional[ReviewVerdict],
) -> ReviewVerdict:
    """One conclusion out of the fixed code's and the agent's.

    The agent is asked only about the paths the blobs do **not** decide,
    so its answer and the mechanical findings cover **different** paths.
    The two are put back together here, and the conclusion is the strict
    one of the two: a proven failure is a failure even when the agent
    passed the paths it was asked about.
    """
    files = [item.to_file_entry() for item in mechanical]
    summary = ""
    verdict = "pass"
    problems: List[str] = []
    for item in mechanical:
        if item.verdict == "fail":
            verdict = "fail"
            problems.extend(item.problems)
    if agent_verdict is not None:
        files.extend(dict(entry) for entry in agent_verdict.files)
        if agent_verdict.verdict == "fail":
            verdict = "fail"
        summary = agent_verdict.summary
    if not summary:
        summary = mechanical_verdict(mechanical).summary
    return ReviewVerdict(
        verdict=verdict,
        summary=summary,
        files=files,
    )


def validate_review_response(
    payload: Any,
    flagged_paths: Sequence[str],
) -> Tuple[Optional[ReviewVerdict], str]:
    """Check an answer against the contract.

    Returns ``(verdict, "")`` when the answer is good and
    ``(None, reason)`` when it is not — the reason is what the re-ask
    carries, so it has to name the actual defect.

    The checks, in order:

    * the answer is an object;
    * ``verdict`` is ``pass`` or ``fail``;
    * ``files`` is a list of objects, each with a ``path`` and a legal
      ``verdict``;
    * **every** flagged path appears in ``files`` — an auditor that
      quietly skipped a file has not reviewed it;
    * a top-level ``fail`` has at least one failing file with a
      non-empty ``problems``;
    * a top-level ``pass`` has no failing file.
    """
    if not isinstance(payload, Mapping):
        return None, "回答不是一个 JSON 对象"

    verdict = str(payload.get("verdict") or "").strip()
    if verdict not in ("pass", "fail"):
        return None, "verdict 必须是 \"pass\" 或 \"fail\"，收到的是 {!r}".format(verdict)

    raw_files = payload.get("files")
    if not isinstance(raw_files, list):
        return None, "files 必须是一个数组"

    by_path: Dict[str, Dict[str, Any]] = {}
    for entry in raw_files:
        if not isinstance(entry, Mapping):
            return None, "files 里的每一项都必须是一个对象"
        path = str(entry.get("path") or "").strip()
        if not path:
            return None, "files 里的每一项都必须带 path"
        file_verdict = str(entry.get("verdict") or "").strip()
        if file_verdict not in ("pass", "fail"):
            return None, (
                "文件 {} 的 verdict 必须是 \"pass\" 或 \"fail\"，收到的是 {!r}".format(
                    path, file_verdict
                )
            )
        problems = entry.get("problems")
        if problems is None:
            problems = []
        if not isinstance(problems, list):
            problems = [str(problems)]
        by_path[path] = {
            "path": path,
            "verdict": file_verdict,
            "problems": [str(item) for item in problems if str(item).strip()],
            "evidence": str(entry.get("evidence") or ""),
        }

    missing = [path for path in flagged_paths if path not in by_path]
    if missing:
        return None, "这些被复核的路径没有出现在 files 里：{}".format(", ".join(missing))

    if verdict == "fail":
        failing = [
            entry for entry in by_path.values()
            if entry["verdict"] == "fail"
        ]
        if not failing:
            return None, "顶层 verdict 是 fail，但没有哪个文件的 verdict 是 fail"
        if not any(entry["problems"] for entry in failing):
            return None, "顶层 verdict 是 fail，但失败的文件没有写 problems"

    files = [by_path[path] for path in flagged_paths if path in by_path]
    if verdict == "pass" and any(entry["verdict"] != "pass" for entry in files):
        return None, "顶层 verdict 是 pass，但有文件的 verdict 是 fail"

    summary = str(payload.get("summary") or "").strip()
    return ReviewVerdict(verdict=verdict, summary=summary, files=files), ""


# ── the record ───────────────────────────────────────────────────────────


def record_path(plan_dir: Any) -> Optional[Path]:
    """Where the record lives, or ``None`` when there is no plan dir."""
    if plan_dir is None:
        return None
    return Path(plan_dir) / RECORD_FILENAME


def load_record(plan_dir: Any) -> Optional[Dict[str, Any]]:
    """The record this plan already has — or ``None``.

    ``None`` means "this plan has never been audited": the file does
    not exist, it is unreadable, it is not JSON, it is not an object,
    or it carries a schema version this module does not understand.
    All five mean the same thing to the audit — *there is no record to
    trust* — and the first run re-baselines.
    """
    path = record_path(plan_dir)
    if path is None or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 — a broken record is no record
        logger.warning(
            "[merge_audit] the record %s could not be read (%s); the plan "
            "is treated as unaudited", path, exc,
        )
        return None
    if not isinstance(data, Mapping):
        logger.warning(
            "[merge_audit] the record %s is not a JSON object; the plan is "
            "treated as unaudited", path,
        )
        return None
    if int(data.get("schema_version") or 0) != SCHEMA_VERSION:
        logger.warning(
            "[merge_audit] the record %s has schema version %r, not %r; "
            "the plan is treated as unaudited",
            path, data.get("schema_version"), SCHEMA_VERSION,
        )
        return None
    merges = data.get("merges")
    if not isinstance(merges, Mapping):
        return None
    return {
        "schema_version": SCHEMA_VERSION,
        "merges": {str(key): dict(value) for key, value in merges.items()
                   if isinstance(value, Mapping)},
    }


def save_record(plan_dir: Any, record: Mapping[str, Any]) -> bool:
    """Write the record.  Returns whether it landed.

    The write is atomic (``utils.atomic_io.atomic_write_json``) and
    the failure is **not** swallowed: a record that could not be
    written means the next run cannot tell a baseline merge from a new
    one, and the audit would quietly start over.  The caller decides
    what that means; this function only reports it.
    """
    path = record_path(plan_dir)
    if path is None:
        return False
    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _now(),
        "merges": dict(record.get("merges") or {}),
    }
    try:
        atomic_write_json(path, payload, reraise=True, logger=logger)
    except Exception as exc:  # noqa: BLE001 — the caller decides what this means
        logger.warning(
            "[merge_audit] the record %s could not be written: %s", path, exc,
        )
        return False
    return True


def _now() -> str:
    """The current time, as a string."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


def merge_entry(
    audit: MergeAudit,
    status: str,
    *,
    flagged: Optional[Sequence[PathAudit]] = None,
    verdict: Optional[ReviewVerdict] = None,
    reason: str = "",
    head_sha: str = "",
    summary: str = "",
    mechanical: Optional[Sequence[MechanicalFinding]] = None,
    verdict_source: str = "",
) -> Dict[str, Any]:
    """One merge's entry in the record."""
    flagged_paths = list(flagged if flagged is not None else audit.flagged)
    if status == STATUS_BASELINE:
        # A baseline merge is **not reviewed**: it has no findings, no
        # digest and nothing to re-check.  A baseline entry that
        # carried flagged paths would make the next run believe the
        # merge had already been looked at.
        flagged_paths = []
    recorded = audit.paths[:MAX_RECORDED_PATHS]
    entry: Dict[str, Any] = {
        "merge_sha": audit.merge_sha,
        "parents": list(audit.parents),
        "base": audit.base,
        "head": head_sha or audit.head,
        "status": status,
        "reason": reason,
        "reviewed_at": _now(),
        "flagged_paths": [item.path for item in flagged_paths],
        "review_digest": review_digest(flagged_paths) if flagged_paths else "",
        "classified": [item.to_dict() for item in recorded],
        "classified_total": len(audit.paths),
        "summary": summary,
    }
    if verdict is not None:
        entry["verdict"] = verdict.verdict
        entry["llm_summary"] = verdict.summary
        entry["files"] = [dict(item) for item in verdict.files]
    # 2027-01-02: the paths the **fixed code** decided, and the source
    # of the verdict.  A record that says only "pass" cannot be told
    # apart from one a model produced — and the whole point of the
    # mechanical layer is that the two cost different amounts.
    if mechanical:
        entry["mechanical_findings"] = [item.to_dict() for item in mechanical]
    if verdict_source:
        entry["verdict_source"] = verdict_source
    return entry


def baseline_entry(merge_sha: str, head_sha: str = "") -> Dict[str, Any]:
    """One merge's entry when it predates the audit."""
    return {
        "merge_sha": merge_sha,
        "parents": [],
        "base": "",
        "head": head_sha,
        "status": STATUS_BASELINE,
        "reason": "",
        "reviewed_at": _now(),
        "flagged_paths": [],
        "review_digest": "",
        "classified": [],
        "classified_total": 0,
        "summary": "合并在审计开始之前就存在了：只记录，不复核。",
    }
