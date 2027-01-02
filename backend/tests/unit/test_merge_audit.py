"""The merge-result audit: did the merge keep what **both** sides meant?

**The failure this file exists to prevent** (2026-12-24).  A plan
merged ``origin/main`` and resolved the conflict in
``docs/judgment_points.json`` into a **third** version: neither the
base's 985 entries, nor ours' 985, nor theirs' 986, but a 1261-entry
machine-generated census.  Both sides of that merge were hand-curated
lists; the merge result was a generator's output.  The base-drift
acceptance condition (``git merge-base --is-ancestor <target> HEAD &&
test -z "$(git ls-files -u)"``) cannot see this — the merge *happened*,
nothing is unmerged, and the tree is green.  Thirteen verification
points blew up in the **next** round.

So the audit is asked a different question than base drift is:

  * a **deterministic** three-way comparison (git plumbing, no model)
    decides which paths are trivially right — the result is one of the
    two sides — and which are not;
  * a path whose result is **neither** side, or whose result lost one
    side's edit, is judged by an **independent agent**;
  * the agent's answer is checked against a contract, and an answer
    that does not satisfy it is asked again with the reason attached;
  * an audit that could not settle the question **blocks** the round.
    "I could not tell" is not "it is fine".

**The vocabulary of the scenarios.**  The branch the plan stands on is
``main``, and the base is merged **into** it — so ``main`` is the
merge's *first* parent (``ours``) and the merged branch is its
*second* parent (``theirs``).  ``_theirs_side`` builds the second
parent, ``_ours_side`` builds the first one.

What is pinned here:

* the **classification** — a clean auto-merge of two divergent edits,
  a conflict resolved by taking one side, a conflict resolved into a
  third version, an edit that was dropped back to the base, and a
  deletion/rename that must not be reported as a problem;
* the **scope** — only first-parent merges are audited; the base
  repository's own pull-request history is not this plan's business;
* the **baseline** — the merges a plan already carried when the audit
  started looking are recorded and never reviewed;
* the **idempotence** — a merge that was reviewed and passed is not
  reviewed again, on any later head; a merge that failed is audited
  again against the current head, and blocks again with the *same*
  findings and without paying for a second opinion when its files
  have not changed;
* the **preflight** — a pass lets the round go on, a fail blocks it
  and turns into a repair task whose title says what it is, and an
  auditor that cannot be reached blocks it too.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import base_drift  # noqa: E402
import merge_audit  # noqa: E402
import verification_agent  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers — real git repositories
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run one git command inside ``repo``."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            "git {} failed: {}".format(" ".join(args), proc.stderr.strip())
        )
    return proc


def _init_repo(path: Path) -> Path:
    """An empty repository with a deterministic identity."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "audit@test.local")
    _git(path, "config", "user.name", "merge audit")
    _git(path, "config", "commit.gpgsign", "false")
    return path


def _write(repo: Path, name: str, content: str) -> None:
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _category_of(audit: merge_audit.MergeAudit, path: str) -> str:
    """The category of one path — the test's window into the audit."""
    for entry in audit.paths:
        if entry.path == path:
            return entry.category
    raise AssertionError(
        "path {!r} is not in the audit: {}".format(
            path, [(e.path, e.category) for e in audit.paths],
        )
    )


def _repo_with_base(tmp_path: Path, name: str = "repo") -> Path:
    """A repository with one commit and no merges yet."""
    repo = _init_repo(tmp_path / name)
    _write(repo, "f.txt", "a\nb\nc\n")
    _commit(repo, "base")
    return repo


def _theirs_side(
    repo: Path,
    content: str = None,
    name: str = "f.txt",
    extra: str = None,
) -> None:
    """Build the merge's **second** parent (the branch being merged in).

    ``content`` changes ``name``; ``extra`` adds an unrelated commit so
    that the branch is not a no-op (git would refuse to merge it
    otherwise).
    """
    _git(repo, "checkout", "-b", "theirs")
    if content is not None:
        _write(repo, name, content)
    if extra is not None:
        _write(repo, extra, "theirs\n")
    _commit(repo, "theirs change")
    _git(repo, "checkout", "main")


def _ours_side(
    repo: Path,
    content: str = None,
    name: str = "f.txt",
    delete: bool = False,
    rename: str = None,
    extra: str = None,
) -> None:
    """Build the merge's **first** parent (the branch the plan stands on)."""
    if delete:
        (repo / name).unlink()
    elif rename:
        _git(repo, "mv", name, rename)
    elif content is not None:
        _write(repo, name, content)
    if extra is not None:
        _write(repo, extra, "ours\n")
    _commit(repo, "ours change")


def _merge(repo: Path, branch: str = "theirs", message: str = "merge"):
    """Start the merge and stop before the commit.

    ``--no-commit`` is what lets a test say "the merge was resolved
    like *this*" instead of "the merge happened and then somebody
    changed the file".
    """
    return _git(repo, "merge", "--no-ff", "--no-commit", branch, "-m", message,
                check=False)


def _finish_merge(repo: Path, content: str = None, message: str = "merge") -> str:
    """Write the resolution (if any) and commit the merge."""
    if content is not None:
        _write(repo, "f.txt", content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _head(repo)


# ---------------------------------------------------------------------------
# The classification
# ---------------------------------------------------------------------------


def test_a_clean_auto_merge_of_two_divergent_edits_is_synthesized(tmp_path):
    """Two sides edited **different** lines; the merge kept both.

    The result is neither side and not the base — a synthesized
    result.  This is the ordinary, correct outcome of git's own
    three-way merge, and it is exactly the case the user described:
    "if all three are different, a merge was performed, and that needs
    checking".
    """
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, content="a\nb\nTHEIRS\n")
    _ours_side(repo, content="OURS\nb\nc\n")
    _merge(repo)
    merge = _finish_merge(repo)

    audit = merge_audit.audit_merge(repo, merge)

    assert audit.ok, audit.error
    assert _category_of(audit, "f.txt") == merge_audit.CATEGORY_SYNTHESIZED
    assert [entry.path for entry in audit.flagged] == ["f.txt"]


def test_a_conflict_resolved_with_ours_is_ours(tmp_path):
    """Taking one side whole is trivial — no agent is asked."""
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, content="a\nb\nc\nTHEIRS\n")
    _ours_side(repo, content="a\nb\nc\nOURS\n")
    assert _merge(repo).returncode != 0, "the merge was expected to conflict"
    merge = _finish_merge(repo, "a\nb\nc\nOURS\n")

    audit = merge_audit.audit_merge(repo, merge)

    assert audit.ok, audit.error
    assert _category_of(audit, "f.txt") == merge_audit.CATEGORY_OURS
    assert audit.flagged == []


def test_a_conflict_resolved_with_theirs_is_theirs(tmp_path):
    """The other side, taken whole, is trivial as well."""
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, content="a\nb\nc\nTHEIRS\n")
    _ours_side(repo, content="a\nb\nc\nOURS\n")
    assert _merge(repo).returncode != 0, "the merge was expected to conflict"
    merge = _finish_merge(repo, "a\nb\nc\nTHEIRS\n")

    audit = merge_audit.audit_merge(repo, merge)

    assert audit.ok, audit.error
    assert _category_of(audit, "f.txt") == merge_audit.CATEGORY_THEIRS
    assert audit.flagged == []


def test_a_conflict_resolved_into_a_third_version_is_synthesized(tmp_path):
    """The field incident: the result is content **neither** side wrote.

    Both sides appended their own line; the resolution contains a third
    line that neither side ever wrote.  That is exactly the shape of
    the ``judgment_points.json`` accident — a hand-pasted (or
    generator-produced) document replacing two curated ones — and it is
    the case the audit exists for.
    """
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, content="a\nb\nc\nTHEIRS\n")
    _ours_side(repo, content="a\nb\nc\nOURS\n")
    assert _merge(repo).returncode != 0, "the merge was expected to conflict"
    merge = _finish_merge(repo, "a\nb\nc\nTHIRD\n")

    audit = merge_audit.audit_merge(repo, merge)

    assert audit.ok, audit.error
    assert _category_of(audit, "f.txt") == merge_audit.CATEGORY_SYNTHESIZED
    assert [entry.path for entry in audit.flagged] == ["f.txt"]


def test_a_dropped_edit_is_a_dropped_change(tmp_path):
    """One side changed the file; the result fell back to the base.

    This is the case the ordering of the classifier's tests decides:
    the result equals "theirs" *and* the base (theirs did not change
    it), so read as "the result is one of the sides" it would look
    trivial.  Read as "a side changed and the result lost the edit"
    it is a dropped change — and a dropped change has to be looked at.
    """
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, extra="other.txt")
    _ours_side(repo, content="a\nb\nc\nOURS\n")
    _merge(repo)
    # Somebody "resolves" the clean merge by throwing the edit away.
    merge = _finish_merge(repo, "a\nb\nc\n")

    audit = merge_audit.audit_merge(repo, merge)

    assert audit.ok, audit.error
    assert _category_of(audit, "f.txt") == merge_audit.CATEGORY_DROPPED
    assert [entry.path for entry in audit.flagged] == ["f.txt"]


def test_a_deletion_is_not_reported_as_a_problem(tmp_path):
    """A side deleted the file and the merge kept the deletion."""
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, extra="other.txt")
    _ours_side(repo, delete=True)
    _merge(repo)
    merge = _finish_merge(repo)

    audit = merge_audit.audit_merge(repo, merge)

    assert audit.ok, audit.error
    assert _category_of(audit, "f.txt") == merge_audit.CATEGORY_OURS
    assert audit.flagged == []


def test_a_rename_is_not_reported_as_a_problem(tmp_path):
    """A side renamed the file; the merge kept the rename.

    Rename detection is switched off on purpose: a rename is a
    deletion plus an addition, and both halves have to be classified
    without a false alarm.
    """
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, extra="other.txt")
    _ours_side(repo, rename="g.txt")
    _merge(repo)
    merge = _finish_merge(repo)

    audit = merge_audit.audit_merge(repo, merge)

    assert audit.ok, audit.error
    assert audit.flagged == [], [
        (entry.path, entry.category) for entry in audit.paths
    ]
    categories = {entry.path: entry.category for entry in audit.paths}
    assert categories["f.txt"] == merge_audit.CATEGORY_OURS
    assert categories["g.txt"] == merge_audit.CATEGORY_OURS


def test_a_path_with_spaces_and_non_ascii_is_classified(tmp_path):
    """A path the shell would re-split is still classified correctly."""
    repo = _repo_with_base(tmp_path)
    name = "docs/判断 点.txt"
    _write(repo, name, "base\n")
    _commit(repo, "add the odd path")
    _theirs_side(repo, extra="other.txt")
    _ours_side(repo, content="ours\n", name=name)
    _merge(repo)
    merge = _finish_merge(repo)

    audit = merge_audit.audit_merge(repo, merge)

    assert audit.ok, audit.error
    assert _category_of(audit, name) == merge_audit.CATEGORY_OURS
    assert audit.flagged == []


# ---------------------------------------------------------------------------
# The scope — first-parent merges only
# ---------------------------------------------------------------------------


def test_only_first_parent_merges_are_in_scope(tmp_path):
    """The base repository's own merge history is not this plan's business.

    A merge whose **second** parent carries merge history is audited
    for the merge itself; the merges inside that second parent are the
    base repository's pull-request history and are not audited.
    """
    repo = _init_repo(tmp_path / "repo")
    _write(repo, "f.txt", "a\n")
    _commit(repo, "base")

    _git(repo, "checkout", "-b", "pr")
    _write(repo, "pr.txt", "pr\n")
    _commit(repo, "pr change")
    _git(repo, "checkout", "main")
    _git(repo, "merge", "--no-ff", "pr", "-m", "merge the pr")
    upstream_merge = _head(repo)

    # The pr branch merges main back: its second parent is the merge
    # commit above.
    _git(repo, "checkout", "pr")
    _git(repo, "merge", "--no-ff", "main", "-m", "merge main into pr")
    our_merge = _head(repo)

    merges = merge_audit.first_parent_merges(repo)

    assert merges == [our_merge], merges
    assert upstream_merge not in merges


# ---------------------------------------------------------------------------
# The record — baseline and idempotence
# ---------------------------------------------------------------------------


def test_the_first_run_records_the_existing_merges_as_a_baseline(tmp_path):
    """A plan that has been running for months is not blocked by March.

    Without a record, the merges that are already there are recorded
    as ``baseline``: recorded, never reviewed, never blocking.
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, content="a\nb\nTHEIRS\n")
    _ours_side(repo, content="OURS\nb\nc\n")
    _merge(repo)
    merge = _finish_merge(repo)

    record = merge_audit.load_record(plan_dir)
    assert record is None

    entry = merge_audit.merge_entry(
        merge_audit.audit_merge(repo, merge),
        merge_audit.STATUS_BASELINE,
    )
    assert entry["status"] == merge_audit.STATUS_BASELINE
    assert entry["flagged_paths"] == []


def test_the_record_round_trips(tmp_path):
    """A written record is read back with its merges and its status."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    audit = merge_audit.MergeAudit(
        merge_sha="abc123",
        parents=["p1", "p2"],
        base="base1",
        head="head1",
        paths=[merge_audit.PathAudit("f.txt", merge_audit.CATEGORY_SYNTHESIZED,
                                     result="r1")],
    )
    entry = merge_audit.merge_entry(
        audit, merge_audit.STATUS_REVIEW_FAILED,
        verdict=merge_audit.ReviewVerdict(
            verdict="fail", summary="bad", files=[
                {"path": "f.txt", "verdict": "fail", "problems": ["p"],
                 "evidence": "e"},
            ],
        ),
        reason=merge_audit.REASON_REVIEW_FAILED,
    )

    assert merge_audit.save_record(plan_dir, {"merges": {"abc123": entry}})
    record = merge_audit.load_record(plan_dir)

    assert record is not None
    assert record["schema_version"] == merge_audit.SCHEMA_VERSION
    stored = record["merges"]["abc123"]
    assert stored["status"] == merge_audit.STATUS_REVIEW_FAILED
    assert stored["flagged_paths"] == ["f.txt"]
    assert stored["review_digest"]


def test_the_digest_changes_when_the_flagged_file_changes():
    """The digest is the fingerprint of *the files that were reviewed*.

    A repair commit that touches the flagged file produces a different
    digest — which is what makes the audit look again.  A commit that
    touches nothing relevant leaves it alone.
    """
    flagged = [merge_audit.PathAudit("f.txt", merge_audit.CATEGORY_SYNTHESIZED,
                                     result="blob-1")]
    same = [merge_audit.PathAudit("f.txt", merge_audit.CATEGORY_SYNTHESIZED,
                                   result="blob-1")]
    other = [merge_audit.PathAudit("f.txt", merge_audit.CATEGORY_SYNTHESIZED,
                                    result="blob-2")]

    assert merge_audit.review_digest(flagged) == merge_audit.review_digest(same)
    assert merge_audit.review_digest(flagged) != merge_audit.review_digest(other)


# ---------------------------------------------------------------------------
# The verdict contract
# ---------------------------------------------------------------------------


def test_a_verdict_must_cover_every_flagged_path():
    """An auditor that skipped a file has not reviewed it."""
    good = {
        "verdict": "pass",
        "summary": "fine",
        "files": [{"path": "f.txt", "verdict": "pass", "problems": [],
                   "evidence": "diff shows both sides"}],
    }
    verdict, error = merge_audit.validate_review_response(good, ["f.txt"])
    assert verdict is not None, error
    assert verdict.passed

    missing = {
        "verdict": "pass",
        "summary": "fine",
        "files": [],
    }
    verdict, error = merge_audit.validate_review_response(missing, ["f.txt"])
    assert verdict is None
    assert "f.txt" in error


def test_a_pass_with_a_failing_file_is_rejected():
    """The top-level verdict and the per-file verdicts must agree."""
    payload = {
        "verdict": "pass",
        "summary": "fine",
        "files": [{"path": "f.txt", "verdict": "fail", "problems": ["x"],
                   "evidence": "y"}],
    }
    verdict, error = merge_audit.validate_review_response(payload, ["f.txt"])
    assert verdict is None
    assert error


def test_a_fail_without_problems_is_rejected():
    """A failure has to say what is wrong."""
    payload = {
        "verdict": "fail",
        "summary": "bad",
        "files": [{"path": "f.txt", "verdict": "fail", "problems": [],
                   "evidence": "y"}],
    }
    verdict, error = merge_audit.validate_review_response(payload, ["f.txt"])
    assert verdict is None
    assert "problems" in error


def test_an_unknown_verdict_is_rejected():
    """``maybe`` is not a verdict."""
    verdict, error = merge_audit.validate_review_response(
        {"verdict": "maybe", "files": []}, ["f.txt"]
    )
    assert verdict is None
    assert "verdict" in error


# ---------------------------------------------------------------------------
# The preflight
# ---------------------------------------------------------------------------


class _FakePersistence:
    """The persistence surfaces the preflight touches."""

    def __init__(self) -> None:
        self.events = []
        self.reports = []

    def write_verification_point_log(self, vp_id, event_type, data):
        self.events.append((vp_id, event_type, data))

    def update_report(self, report_data):
        self.reports.append(report_data)


class _FakeTool:
    """A coding tool that answers with the queued verdicts."""

    def __init__(self, answers=()) -> None:
        self.answers = list(answers)
        self.calls = []

    def query_json(self, prompt, system_instruction=None, **kwargs):
        self.calls.append({
            "prompt": prompt,
            "system_instruction": system_instruction,
            "kwargs": kwargs,
        })
        if not self.answers:
            raise AssertionError("the auditor was asked more times than expected")
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _orchestrator(tmp_path: Path, repo: Path, answers=()):
    """An orchestrator carrying only what the merge-audit preflight reads."""
    orch = verification_agent.Orchestrator.__new__(
        verification_agent.Orchestrator
    )
    orch.project_dir = repo
    orch.plan_dir = tmp_path / "plan"
    orch.plan_dir.mkdir(parents=True, exist_ok=True)
    orch.persistence = _FakePersistence()
    orch._current_round = 1
    orch._last_base_drift_report = None
    orch.coding_tool = _FakeTool(answers)
    return orch


def _pass_answer(paths):
    return {
        "verdict": "pass",
        "summary": "both sides' intent survived",
        "files": [
            {"path": path, "verdict": "pass", "problems": [],
             "evidence": "the diff shows both sides"}
            for path in paths
        ],
    }


def _fail_answer(paths):
    return {
        "verdict": "fail",
        "summary": "the merge replaced a curated list with generated output",
        "files": [
            {"path": path, "verdict": "fail",
             "problems": ["the result is content neither side wrote"],
             "evidence": "diff base→result has 1261 entries"}
            for path in paths
        ],
    }


def _make_a_synthesized_merge(repo: Path) -> str:
    """A merge whose result is content neither side wrote."""
    _theirs_side(repo, content="a\nb\nTHEIRS\n")
    _ours_side(repo, content="OURS\nb\nc\n")
    _merge(repo)
    return _finish_merge(repo, "OURS\nb\nTHEIRS\n")


def _make_an_unexplainable_merge(repo: Path) -> str:
    """A merge whose result the three sides do **not** explain.

    The same two sides as :func:`_make_a_synthesized_merge`, but the
    resolution is a **third** version: git's own three-way merge would
    not produce it, so the four blobs do not decide it — and the agent
    is the one who has to say what it is.

    2027-01-02 (P1-2): the clean auto-merge is now decided by the fixed
    code (``git merge-file`` reproduces it byte-for-byte), so a test
    about the **agent** has to use a merge the blobs cannot explain.
    """
    _theirs_side(repo, content="a\nb\nTHEIRS\n")
    _ours_side(repo, content="OURS\nb\nc\n")
    _merge(repo)
    return _finish_merge(repo, "THIRD\nb\nc\n")


def _make_a_trivial_merge(repo: Path) -> str:
    """A merge whose result is exactly one of the two sides."""
    _theirs_side(repo, extra="other.txt")
    _ours_side(repo, content="OURS\nb\nc\n")
    _merge(repo)
    return _finish_merge(repo)


def test_a_merge_nobody_looked_at_is_a_baseline_and_costs_nothing(tmp_path):
    """The first run records the existing merges and asks nobody."""
    repo = _repo_with_base(tmp_path)
    _make_a_synthesized_merge(repo)
    merge = _head(repo)

    orch = _orchestrator(tmp_path, repo)

    blocked = orch._run_merge_audit_preflight()

    assert blocked is None
    assert orch.coding_tool.calls == []
    record = merge_audit.load_record(orch.plan_dir)
    assert record["merges"][merge]["status"] == merge_audit.STATUS_BASELINE
    events = [event for _, event, _ in orch.persistence.events]
    assert "merge_audit_baseline" in events


def test_a_trivial_merge_is_not_asked_about(tmp_path):
    """A merge whose result is one of the two sides needs no agent."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    # The plan's first run: the baseline.
    assert orch._run_merge_audit_preflight() is None

    _make_a_trivial_merge(repo)
    merge = _head(repo)

    blocked = orch._run_merge_audit_preflight()

    assert blocked is None
    assert orch.coding_tool.calls == []
    record = merge_audit.load_record(orch.plan_dir)
    assert record["merges"][merge]["status"] == merge_audit.STATUS_AUTO_PASSED


def test_a_reviewed_merge_that_passes_lets_the_round_go_on(tmp_path):
    """The pass path: no blocked report, and the record says so."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)
    merge = _head(repo)

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])

    blocked = orch._run_merge_audit_preflight()

    assert blocked is None
    assert len(orch.coding_tool.calls) == 1
    record = merge_audit.load_record(orch.plan_dir)
    assert record["merges"][merge]["status"] == merge_audit.STATUS_REVIEW_PASSED
    events = [event for _, event, _ in orch.persistence.events]
    assert "merge_audit_passed" in events


def test_a_reviewed_merge_that_passes_is_not_reviewed_again(tmp_path):
    """The same files, already passed: the model is not asked again."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])
    assert orch._run_merge_audit_preflight() is None
    assert len(orch.coding_tool.calls) == 1

    # The next round, with nothing changed: no second opinion.
    assert orch._run_merge_audit_preflight() is None
    assert len(orch.coding_tool.calls) == 1


# ---------------------------------------------------------------------------
# The "the audit started" event
# ---------------------------------------------------------------------------
#
# 2026-12-27: the round log recorded that the merge audit had PASSED
# but never that it had STARTED, so the card could not name the audit
# while it ran — and the audit is the part of the round that costs the
# most time (fifteen minutes, twelve merges, one model call each).
# The event has to be written BEFORE the model is asked, because the
# asking is the slow part.


def _events_of(orch, event_type):
    """Every ``(vp_id, data)`` logged under one event type."""
    return [
        (vp_id, data)
        for vp_id, event, data in orch.persistence.events
        if event == event_type
    ]


def test_the_audit_says_it_started_before_it_asks_the_model(tmp_path):
    """The event that lets the card name the audit — written before the
    slow part, and carrying which merge and how much of it."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)
    merge = _head(repo)

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])

    assert orch._run_merge_audit_preflight() is None

    started = _events_of(orch, "merge_audit_started")
    assert len(started) == 1, started
    vp_id, data = started[0]
    assert vp_id == "__preflight__"
    assert data["merge_sha"] == merge
    assert len(data["merge_sha"]) == 40
    assert data["flagged_count"] == 1
    assert data["head"] == _head(repo)

    # It precedes the verdict: the card has to learn about the audit
    # while it runs, not after it is over.
    names = [event for _, event, _ in orch.persistence.events]
    assert names.index("merge_audit_started") < names.index(
        "merge_audit_passed"
    )


def test_a_merge_that_costs_no_model_time_writes_no_start_event(tmp_path):
    """A merge whose result is one of the two sides needs no agent, so
    there is nothing to report and the card must not say otherwise."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_a_trivial_merge(repo)

    assert orch._run_merge_audit_preflight() is None

    assert orch.coding_tool.calls == []
    assert _events_of(orch, "merge_audit_started") == []


def test_a_merge_that_is_not_reviewed_again_writes_no_second_start_event(
    tmp_path,
):
    """The same files, already passed: the model is not asked again, so
    the audit is not running again either."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])
    assert orch._run_merge_audit_preflight() is None
    assert len(_events_of(orch, "merge_audit_started")) == 1

    # The next round, with nothing changed: no second opinion.
    assert orch._run_merge_audit_preflight() is None

    assert len(orch.coding_tool.calls) == 1
    assert len(_events_of(orch, "merge_audit_started")) == 1


def test_a_rejected_answer_is_asked_again_without_a_second_start_event(
    tmp_path,
):
    """The re-ask belongs to the audit, not to a second audit.

    The auditor's answer that does not satisfy the contract is asked
    again **inside** the model call, so the audit is still the same
    audit: the card must not see the audit start twice, or it would
    read as two different merges under review.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([
        # "maybe" is not a verdict the contract knows: it is rejected,
        # and the auditor is asked again with the reason attached.
        {"verdict": "maybe", "summary": "not sure", "files": []},
        _pass_answer(["f.txt"]),
    ])

    assert orch._run_merge_audit_preflight() is None

    assert len(orch.coding_tool.calls) == 2
    assert len(_events_of(orch, "merge_audit_started")) == 1


def test_a_reviewed_merge_that_fails_blocks_the_round(tmp_path, monkeypatch):
    """The fail path: BLOCKED, with the findings in the report."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)
    merge = _head(repo)

    written = []
    monkeypatch.setattr(
        verification_agent, "persist_conflict_repair_task",
        lambda plan_id, task, **kwargs: written.append((plan_id, task)) or True,
    )
    orch.coding_tool = _FakeTool([_fail_answer(["f.txt"])])

    blocked = orch._run_merge_audit_preflight()

    assert blocked is not None
    assert blocked["overall_status"] == "BLOCKED"
    assert blocked["stop_reason"] == "base_drift_conflicts"
    assert blocked["verification_results"] == []
    assert "merge-result audit" in blocked["summary"]

    audit_payload = blocked["merge_audit"]
    assert audit_payload["merge_sha"] == merge
    assert audit_payload["verdict"] == "fail"
    assert audit_payload["files"][0]["path"] == "f.txt"
    assert audit_payload["files"][0]["problems"]

    # The repair task is written through the channel that already
    # exists, and it says what it is.
    assert len(written) == 1, written
    plan_id, task = written[0]
    assert plan_id == "plan"
    assert task["files_to_modify"] == ["f.txt"]
    assert "合并结果审计未通过" in task["title"]
    assert "不是 git 冲突标记问题" in task["description"]
    assert "问题: " in task["description"]

    record = merge_audit.load_record(orch.plan_dir)
    assert record["merges"][merge]["status"] == merge_audit.STATUS_REVIEW_FAILED


def test_a_failed_review_blocks_again_without_a_second_opinion(tmp_path):
    """The same files, already failed: blocked again, nobody asked."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([_fail_answer(["f.txt"])])
    first = orch._run_merge_audit_preflight()
    assert first is not None
    assert len(orch.coding_tool.calls) == 1

    second = orch._run_merge_audit_preflight()

    assert second is not None
    assert len(orch.coding_tool.calls) == 1, "the auditor was asked twice"
    assert second["merge_audit"]["files"][0]["path"] == "f.txt"


def test_a_pass_is_not_paid_for_again_when_a_later_commit_changes_the_file(
    tmp_path,
):
    """A merge is audited **once** — a later commit does not re-open it.

    The old contract asked the auditor again whenever the flagged file
    changed after the pass.  That asks the wrong question: the audit
    judges the **merge** — "did this merge keep both sides' intent?" —
    and a merge commit is immutable.  A later ordinary commit that
    changes the file is the business of the verification points, which
    run on the tree as it is; the merge audit does not re-litigate the
    merge because somebody edited the file afterwards.

    (2026-12-28: the preflight re-asked about every merge on every
    new head and ran for 2.5 hours without finishing.)
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])
    assert orch._run_merge_audit_preflight() is None
    assert len(orch.coding_tool.calls) == 1

    # The fixer changed the file: the digest changes — and under the
    # old contract that was enough to look again.  It is not.
    _write(repo, "f.txt", "OURS\nb\nTHEIRS\nFIXED\n")
    _commit(repo, "fix the merge result")

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])
    assert orch._run_merge_audit_preflight() is None
    assert orch.coding_tool.calls == [], (
        "the auditor was asked about a merge that already passed"
    )


def test_a_merge_that_passed_is_not_asked_about_after_a_later_merge(tmp_path):
    """A second merge does not re-open the first one's verdict.

    The first merge here touched ``f.txt`` and the second one touches
    it too, so on the new head the first merge classifies **differently**
    than the head it passed on — which is exactly what used to make its
    digest stop matching and the model get asked again.

    Only the new merge is asked about.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    first = _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])
    assert orch._run_merge_audit_preflight() is None
    assert len(orch.coding_tool.calls) == 1

    second = _make_a_merge_on(repo, "f.txt", "theirs-second")

    orch.coding_tool = _FakeTool([
        _pass_answer(["f.txt"]),
        _pass_answer(["f.txt"]),
    ])
    assert orch._run_merge_audit_preflight() is None
    assert len(orch.coding_tool.calls) == 1, (
        "the merge that already passed was asked about again"
    )
    prompt = orch.coding_tool.calls[0]["prompt"]
    assert "merge_sha: {}".format(second) in prompt
    assert "merge_sha: {}".format(first) not in prompt


def test_a_pass_recorded_on_an_older_head_is_not_asked_about_again(tmp_path):
    """The head the pass was recorded on does not decide anything.

    The record keeps the head each verdict was reached on, and a merge
    is audited once: a pass written down on the head before the last
    commit is still that pass on the head after it.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    merge = _make_an_unexplainable_merge(repo)
    passed_on = _head(repo)

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])
    assert orch._run_merge_audit_preflight() is None
    assert len(orch.coding_tool.calls) == 1

    # A later commit moves the head and changes the tree the merge is
    # classified against.
    _write(repo, "f.txt", "OURS\nb\nTHEIRS\nFIXED\n")
    _commit(repo, "a later change")
    assert _head(repo) != passed_on

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])
    assert orch._run_merge_audit_preflight() is None
    assert orch.coding_tool.calls == [], (
        "the auditor was asked about a merge that already passed"
    )

    record = merge_audit.load_record(orch.plan_dir)
    assert record["merges"][merge]["status"] == merge_audit.STATUS_REVIEW_PASSED
    # The verdict keeps the head it was reached on: it does not expire.
    assert record["merges"][merge]["head"] == passed_on


def test_a_failed_merge_is_audited_again_on_a_later_head(tmp_path):
    """The repair loop still works: a failed merge is judged again.

    ``review_failed`` is the one status the review-once rule does not
    touch.  A repair commit that changed the flagged file has to be
    able to come back green, and it can only come back green if the
    auditor is asked about it again.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    merge = _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([_fail_answer(["f.txt"])])
    blocked = orch._run_merge_audit_preflight()
    assert blocked is not None
    assert len(orch.coding_tool.calls) == 1

    # The fixer changed the flagged file and committed: the head moved.
    _write(repo, "f.txt", "OURS\nb\nTHEIRS\nFIXED\n")
    _commit(repo, "fix the merge result")

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])
    assert orch._run_merge_audit_preflight() is None
    assert len(orch.coding_tool.calls) == 1, (
        "the failed merge was not judged again on the new head"
    )
    record = merge_audit.load_record(orch.plan_dir)
    assert record["merges"][merge]["status"] == merge_audit.STATUS_REVIEW_PASSED


def test_an_answer_that_breaks_the_contract_is_asked_again(tmp_path):
    """A malformed answer is rejected, and the reason goes with the re-ask."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([
        {"verdict": "maybe", "files": []},
        _pass_answer(["f.txt"]),
    ])

    blocked = orch._run_merge_audit_preflight()

    assert blocked is None
    assert len(orch.coding_tool.calls) == 2
    assert "上一份回答被框架拒绝了" in orch.coding_tool.calls[1]["prompt"]


def test_an_auditor_that_never_answers_in_shape_blocks_the_round(tmp_path):
    """Fail-closed: two bad answers block the round."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([{"verdict": "maybe"}, {"verdict": "maybe"}])

    blocked = orch._run_merge_audit_preflight()

    assert blocked is not None
    assert blocked["stop_reason"] == "base_drift_conflicts"
    assert blocked["merge_audit"]["reason"] == (
        merge_audit.REASON_AUDITOR_UNAVAILABLE
    )
    assert len(orch.coding_tool.calls) == 2


def test_an_auditor_that_cannot_be_reached_blocks_the_round(tmp_path):
    """Fail-closed: an auditor that raises blocks the round."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([RuntimeError("the provider is down")])

    blocked = orch._run_merge_audit_preflight()

    assert blocked is not None
    assert blocked["merge_audit"]["reason"] == (
        merge_audit.REASON_AUDITOR_UNAVAILABLE
    )
    events = [event for _, event, _ in orch.persistence.events]
    assert "merge_audit_unavailable" in events


def test_a_directory_that_is_not_a_repository_is_skipped(tmp_path):
    """No repository, no merge, no audit — and the round goes on."""
    plain = tmp_path / "plain"
    plain.mkdir()
    orch = _orchestrator(tmp_path, plain)

    blocked = orch._run_merge_audit_preflight()

    assert blocked is None
    assert orch.coding_tool.calls == []


def test_a_tool_that_cannot_take_a_tool_restriction_is_still_asked(tmp_path):
    """Only the providers that can enforce read-only get the restriction.

    ``VendorCCodingTool`` and ``OpenCodeCodingTool`` have no
    ``allowed_tools`` parameter, and passing one would raise a
    ``TypeError`` that this preflight would read as "the auditor is
    unreachable" — a tool that cannot enforce the restriction must not
    disable the audit.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None
    _make_an_unexplainable_merge(repo)

    class _PlainTool:
        """A tool whose ``query_json`` has no ``allowed_tools``.

        The shape of ``VendorCCodingTool.query_json`` and
        ``OpenCodeCodingTool.query_json``.
        """

        def __init__(self) -> None:
            self.calls = []

        def query_json(self, prompt, system_instruction=None, retries=3,
                       timeout=None):
            self.calls.append({})
            return _pass_answer(["f.txt"])

    plain = _PlainTool()
    orch.coding_tool = plain

    blocked = orch._run_merge_audit_preflight()

    assert blocked is None
    assert len(plain.calls) == 1
    assert "allowed_tools" not in plain.calls[0]


def test_the_tool_restriction_is_passed_to_a_tool_that_takes_it(tmp_path):
    """A tool that accepts ``allowed_tools`` gets the read-only set."""
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None
    _make_an_unexplainable_merge(repo)

    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])

    blocked = orch._run_merge_audit_preflight()

    assert blocked is None
    kwargs = orch.coding_tool.calls[0]["kwargs"]
    assert kwargs["allowed_tools"] == ["Bash", "Read", "Grep", "Glob"]


def test_the_audit_repair_is_written_past_ten_attempts(
    tmp_path, monkeypatch,
):
    """A merge nobody can get right still gets a repair task — no budget.

    The audit's repair used to be bounded: the guard that watched the
    merge-attempt budget only fires when the previous task **failed**,
    while an audit repair is often **completed** — the fixer handed
    something in and the merge was still wrong.  So the audit path had
    a budget gate of its own, and past it the round wrote nothing: no
    task id, the loop stopped the plan, and the merge stayed wrong.

    Since 2026-12-26 there is no budget on either path.  A plan that
    already carries twelve merge tasks and an audit failure still gets
    a **thirteenth** repair task, and the blocked report carries its
    id.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None
    _make_an_unexplainable_merge(repo)

    # A throwaway state database: the writer reads the plan's own rows,
    # and this test must not read the operator's live one.
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setattr(
        verification_agent, "count_base_drift_merge_tasks",
        lambda plan_id, **kwargs: 12,
    )
    written = []
    monkeypatch.setattr(
        verification_agent, "persist_conflict_repair_task",
        lambda plan_id, task, **kwargs: written.append(task) or True,
    )
    orch.coding_tool = _FakeTool([_fail_answer(["f.txt"])])

    blocked = orch._run_merge_audit_preflight()

    assert blocked is not None
    assert len(written) == 1, written
    assert blocked["base_drift_repair_task_id"] == written[0]["id"]
    assert "第 13 次" in written[0]["title"], written[0]["title"]
    assert blocked["merge_audit"]["reason"] == (
        merge_audit.REASON_REVIEW_FAILED
    )
    assert "budget is spent" not in blocked["summary"]


# ---------------------------------------------------------------------------
# The repair task the audit failure produces
# ---------------------------------------------------------------------------


def _audit_report(base_sha: str = "1234567890abcdef"):
    """A base-drift-shaped report carrying an audit payload."""
    return {
        "status": "conflicts",
        "base_ref": "origin/main",
        "base_sha": base_sha,
        "behind": 1,
        "ahead": 0,
        "conflict_files": [{"path": "app.py", "conflict_blocks": 0}],
        "merge_audit": {
            "merge_sha": "abcdef1234567890",
            "parents": ["p1", "p2"],
            "base": base_sha,
            "head": "head1",
            "verdict": "fail",
            "reason": "review_failed",
            "summary": "the merge replaced a curated list",
            "files": [{
                "path": "app.py",
                "category": "synthesized",
                "problems": ["the result is content neither side wrote"],
                "evidence": "diff base→result has 1261 entries",
            }],
        },
    }


def _task_manager(*tasks):
    """A manager over a plan whose ``tasks.json`` holds ``tasks``."""
    import tempfile

    from task_manager import TaskManager

    directory = Path(tempfile.mkdtemp())
    tasks_file = directory / "tasks.json"
    tasks_file.write_text(
        json.dumps({"tasks": list(tasks)}, ensure_ascii=False), encoding="utf-8",
    )
    return TaskManager(
        project_dir=directory,
        tasks_file=tasks_file,
        runtime_overrides={tasks[0]["id"]: {"status": "completed"}},
    )


def test_the_audit_repair_title_is_not_the_plain_conflict_title():
    """A merge that failed the audit is not a git conflict.

    The plain conflict title is
    ``合并 <base>：解决 N 个文件的冲突``.  An audit repair that reused it
    would (a) describe the work wrongly and (b) collide with the
    plain conflict task for the same base — and the dispatcher reads a
    title match as "this repair already ran" and refuses it as a
    loop before it runs a line.

    **Negative control**: with the old title shape the very same pair
    *is* taken as a duplicate.  Without this, the property above could
    pass for a reason that has nothing to do with the title.
    """
    conflict_task = base_drift.build_conflict_repair_task(
        {
            "status": "conflicts",
            "base_ref": "origin/main",
            "base_sha": "1234567890abcdef",
            "behind": 1,
            "conflict_files": [{"path": "app.py", "conflict_blocks": 1}],
        },
        plan_id="plan-1",
        project_dir=Path("/repo"),
        round_number=3,
    )
    audit_task = base_drift.build_conflict_repair_task(
        _audit_report(),
        plan_id="plan-1",
        project_dir=Path("/repo"),
        round_number=3,
        existing_task_ids=[conflict_task["id"]],
    )

    assert audit_task["title"] != conflict_task["title"], (
        audit_task["title"], conflict_task["title"],
    )
    assert "合并结果审计未通过" in audit_task["title"]

    # The negative control: the old shape *is* a duplicate.  The plain
    # conflict task is the **completed** one; the audit repair is the
    # new task the dispatcher is about to refuse.
    old_shape = "合并 origin/main@12345678：解决 1 个文件的冲突"
    audit_task["title"] = old_shape
    conflict_task["title"] = old_shape
    manager = _task_manager(conflict_task, audit_task)
    loaded = {task.id: task for task in manager.tasks}
    duplicate = manager.find_completed_duplicate(loaded[audit_task["id"]])
    assert duplicate is not None, (
        "the old title shape must still be caught as a duplicate — "
        "otherwise this file proves nothing"
    )


def test_the_audit_repair_title_carries_the_attempt_number():
    """The same merge, audited and rejected twice, is a second attempt.

    The attempt number keeps the audit repair distinguishable from the
    plain conflict repair **and** from an earlier audit repair, so the
    dispatcher does not read it as a repeat.
    """
    first = base_drift.build_conflict_repair_task(
        _audit_report(), plan_id="plan-1", project_dir=Path("/repo"),
        round_number=3, attempt=1,
    )
    second = base_drift.build_conflict_repair_task(
        _audit_report(), plan_id="plan-1", project_dir=Path("/repo"),
        round_number=4, attempt=2,
    )

    assert "第 1 次" in first["title"], first["title"]
    assert "第 2 次" in second["title"], second["title"]
    assert first["title"] != second["title"]


def test_the_audit_repair_description_names_the_findings():
    """The fixer has to be told what the auditor found.

    The ordinary conflict description would send the fixer looking for
    conflict markers that are not there: the merge is finished, and
    what is wrong is the **content** of the files it produced.
    """
    task = base_drift.build_conflict_repair_task(
        _audit_report(), plan_id="plan-1", project_dir=Path("/repo"),
        round_number=3,
    )
    description = task["description"]

    assert "app.py" in description
    assert "the result is content neither side wrote" in description
    assert "diff base→result has 1261 entries" in description
    assert "不是 git 冲突标记问题" in description
    assert "不要重新 merge" in description
    assert "不要凭空造内容" in description


# ---------------------------------------------------------------------------
# The call site
# ---------------------------------------------------------------------------


def test_the_round_stops_at_the_merge_audit(monkeypatch, tmp_path):
    """A blocked audit stops the round before any verification point.

    The report has to reach the persistence layer — a BLOCKED round
    nobody can read is a round that looks like it never happened — and
    the round must not carry on: no plan, no service preflight, no
    verification point against a tree an auditor rejected.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    orch._clear_verification_state_files = lambda: None
    orch.start_verification_round = lambda round_number, round_instance=0: None
    orch._freshness_cache = SimpleNamespace(clear=lambda: None)
    orch._rebuild_coordinator = SimpleNamespace(clear=lambda: None)
    orch._freshness_coordinator = SimpleNamespace(clear=lambda: None)

    monkeypatch.setattr(
        base_drift, "check_and_merge_base",
        lambda *a, **k: base_drift.BaseDriftReport(
            status=base_drift.STATUS_NONE, base_ref="origin/main",
            base_sha="", behind=0, ahead=0, conflict_files=[], mode="report",
        ),
    )
    monkeypatch.setattr(
        verification_agent, "persist_conflict_repair_task",
        lambda plan_id, task, **kwargs: True,
    )

    # The plan's first run writes the baseline; the merge is made after
    # it, so the next run sees a **new** merge.
    assert orch._run_merge_audit_preflight() is None
    _make_an_unexplainable_merge(repo)
    orch.coding_tool = _FakeTool([_fail_answer(["f.txt"])])

    reached = []
    monkeypatch.setattr(
        verification_agent.Orchestrator, "generate_verification_plan",
        lambda self, *a, **k: reached.append("plan"),
    )

    report = orch.run_full_verification(round_number=1)

    assert report["overall_status"] == "BLOCKED"
    assert report["stop_reason"] == "base_drift_conflicts"
    assert reached == [], reached
    assert len(orch.persistence.reports) == 1, orch.persistence.reports


# ---------------------------------------------------------------------------
# The auditor's prompt — the flow and the budget
# ---------------------------------------------------------------------------


def test_the_system_prompt_gives_the_auditor_a_budget():
    """An auditor with no budget runs until the round times out.

    The failure this prevents is the 2026-12-25 one: a merge with
    dozens of flagged files, an auditor that opened every file and ran
    the test suite, and a round that hit the wall-clock ceiling with
    no verdict.  So the prompt states a budget the auditor can see:
    two commands per file, and the round spends them **as needed**
    rather than by a fixed count.

    It also says what the budget buys: the diffs are already in the
    prompt, so the auditor's own git calls are the *exception*, not
    the way of working.

    The round total is deliberately **not** a number.  A fixed total
    turned into a verdict rather than a cost: with dozens of flagged
    files and a prompt that can only inline a few of them, the files
    past the total had no evidence and no budget to get any, so
    "拿不准就判 fail" failed the whole merge for want of a number
    someone picked.  The per-file limit is the one that does the work
    — it bounds what one file can cost without deciding which files
    may be looked at.
    """
    prompt = merge_audit.REVIEW_SYSTEM_PROMPT

    assert "最多 2 条" in prompt
    assert "先读 prompt 里内联的 diff，能判就直接判" in prompt
    # On demand, not a fixed total: the round spends what the files
    # that have no inline diff actually need.
    assert "不设固定条数上限" in prompt
    assert "最多 20 条" not in prompt
    # The old sentence offered running the tests as a way to verify.
    assert "可以读仓库来核实" not in prompt
    assert "跑测试" not in prompt.replace("不要跑测试", "")


def test_the_system_prompt_forbids_the_expensive_verifications():
    """Tests, builds and generators are what made the round slow.

    The auditor's question is a question about *content* — does the
    result keep both sides, and does it contain a third version.  A
    test run cannot answer it; it can only take minutes.  So the
    prompt forbids the three expensive kinds of verification, and
    forbids writing to the repository while it is at it.
    """
    prompt = merge_audit.REVIEW_SYSTEM_PROMPT

    assert "不要跑测试" in prompt
    assert "不要跑构建" in prompt
    assert "不要跑生成器" in prompt
    assert "不要整读大文件" in prompt
    assert "不许修改任何文件" in prompt
    assert "不许 git checkout/reset/merge" in prompt


def test_the_system_prompt_names_the_ways_an_answer_fails():
    """The fail taxonomy is the contract between the prompt and the answer.

    "Is it right?" is not answerable; "is there a line of the result
    that neither parent explains?" is.  The prompt names each way an
    answer can fail, so the auditor has something to point at — and
    the two worst ones (a third version, a dropped change) are the
    ones the whole audit exists to catch.
    """
    prompt = merge_audit.REVIEW_SYSTEM_PROMPT

    assert "第三份内容" in prompt
    assert "丢改动" in prompt
    assert "丢意图" in prompt
    assert "拿不准就判 fail" in prompt
    assert "在 problems 里写清你卡在哪一点" in prompt
    # The JSON contract is unchanged.
    assert '"verdict": "pass | fail"' in prompt
    assert '"problems"' in prompt
    assert '"evidence"' in prompt


def test_the_review_prompt_inlines_the_result_side_diffs(tmp_path):
    """The two parent-to-result diffs are inlined as text, not as a stat.

    A diffstat says how many lines moved; it says nothing about
    *which*.  So an auditor given only diffstats has to run git for
    every single file to find out what actually moved — which is the
    hour of wall clock the budget was supposed to remove.  The two
    result-side diffs are the decisive ones: the first shows what the
    result has that ours does not, the second what it has that theirs
    does not.
    """
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, content="a\nb\nTHEIRS\n")
    _ours_side(repo, content="OURS\nb\nc\n")
    _merge(repo)
    merge = _finish_merge(repo, "OURS\nb\nTHEIRS\n")

    audit = merge_audit.audit_merge(repo, merge)
    prompt = merge_audit.build_review_prompt(audit, repo)

    assert "### diff ours → result(HEAD)" in prompt
    assert "### diff theirs → result(HEAD)" in prompt
    assert "diffstat" not in prompt
    # The diff is there as text: the line ours lost, the line the
    # result has instead.
    ours_section = prompt.split("### diff ours → result(HEAD)")[1]
    assert "-c" in ours_section
    assert "+THEIRS" in ours_section
    theirs_section = prompt.split("### diff theirs → result(HEAD)")[1]
    assert "-a" in theirs_section
    assert "+OURS" in theirs_section


def test_the_review_prompt_carries_the_same_on_demand_budget(tmp_path):
    """The prompt's own words must not contradict the system prompt.

    The prompt says twice how to spend its commands — once in the
    header, once in the tail the auditor ends on.  If either of them
    still said "twenty commands for the round", the auditor would be
    reading two different budgets, and the one it reads last is the
    one it follows.

    So both carry the per-file limit and neither carries a fixed
    round total: the round spends what the files that have no inline
    diff need, and no more.
    """
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, content="a\nb\nTHEIRS\n")
    _ours_side(repo, content="OURS\nb\nc\n")
    _merge(repo)
    merge = _finish_merge(repo, "OURS\nb\nTHEIRS\n")

    audit = merge_audit.audit_merge(repo, merge)
    prompt = merge_audit.build_review_prompt(audit, repo)

    header = prompt.split("## ")[0]
    tail = prompt.rsplit("请逐个文件判断并给出 JSON 结论。", 1)[1]

    for section in (header, tail):
        assert "每个文件最多 2 条" in section, section
        assert "整轮按需不设固定上限" in section, section
        assert "最多 20 条" not in section, section


def test_the_review_prompt_truncates_a_long_result_side_diff(tmp_path):
    """A long diff is cut, and the cut says so.

    The prompt is bounded, and what was cut has to be visible: a
    truncated diff that looks like a complete one is worse than no
    diff, because the auditor reads it as "that is all of it" and
    judges from half the evidence.
    """
    repo = _init_repo(tmp_path / "big")
    _write(repo, "f.txt", "base\n")
    _commit(repo, "base")
    _theirs_side(repo, content="base\n" + "".join(
        "theirs {}\n".format(index) for index in range(400)
    ))
    _ours_side(repo, content="base\n" + "".join(
        "ours {}\n".format(index) for index in range(400)
    ))
    _merge(repo)
    merge = _finish_merge(repo, "base\n" + "".join(
        "ours {}\n".format(index) for index in range(400)
    ) + "".join(
        "theirs {}\n".format(index) for index in range(400)
    ))

    audit = merge_audit.audit_merge(repo, merge)
    prompt = merge_audit.build_review_prompt(audit, repo)

    # The *result-side* diff is the one that is cut: it is capped at
    # the side cap, and the cut says so.  A truncated diff that looks
    # like a complete one is worse than no diff, because the auditor
    # reads it as "that is all of it" and judges from half the
    # evidence.
    ours_section = prompt.split("### diff ours → result(HEAD)")[1]
    ours_section = ours_section.split("### diff theirs → result(HEAD)")[0]
    assert "[truncated:" in ours_section
    assert "chars in total" in ours_section
    assert len(ours_section) <= merge_audit.MAX_SIDE_DIFF_CHARS + 200


def _repo_with_three_flagged_files(tmp_path: Path) -> Path:
    """A merge that left three files for the auditor.

    Each file was edited on both sides and resolved into a third
    version — the "synthesized" category, the one the auditor is
    actually asked about.
    """
    repo = _init_repo(tmp_path / "many")
    for index in range(3):
        _write(repo, "f{}.txt".format(index), "base\n")
    _commit(repo, "base")

    _git(repo, "checkout", "-b", "theirs")
    for index in range(3):
        _write(repo, "f{}.txt".format(index), "theirs\n")
    _commit(repo, "theirs change")

    _git(repo, "checkout", "main")
    for index in range(3):
        _write(repo, "f{}.txt".format(index), "ours\n")
    _commit(repo, "ours change")

    _merge(repo)
    for index in range(3):
        _write(repo, "f{}.txt".format(index), "ours\ntheirs\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "merge")
    return repo


def test_every_flagged_path_reaches_the_auditor_when_the_budget_runs_out(tmp_path):
    """A path the auditor was never told about cannot be answered about.

    The answer's contract asks for **every** flagged path, and
    ``validate_review_response`` rejects an answer that leaves one
    out.  So a prompt that silently drops the files that did not fit
    makes the contract unsatisfiable: the auditor answers, the
    framework asks again with the reason attached, the answer is the
    same, and the round blocks as inconclusive — after the auditor
    spent the whole budget twice on a question it was never given
    the paths for.

    So the files that do not fit are still named, compactly, and the
    auditor is pointed at its command budget for them.
    """
    repo = _repo_with_three_flagged_files(tmp_path)

    audit = merge_audit.audit_merge(repo, _head(repo))
    assert len(audit.flagged) == 3, [entry.path for entry in audit.flagged]

    # A budget far too small for the three files' diffs.
    prompt = merge_audit.build_review_prompt(
        audit, repo, max_prompt_chars=1800,
    )

    for entry in audit.flagged:
        assert entry.path in prompt, (
            "{} is flagged but never named in the prompt".format(entry.path)
        )
    assert "这个文件的 diff 没有内联" in prompt


def test_the_review_prompt_stays_within_its_budget(tmp_path):
    """The bound is the bound, however many files there are.

    A prompt that grows with the number of flagged files is the
    context overflow the bound exists to prevent, and the overflow
    is what turns one audit into two attempts and a blocked round.
    """
    repo = _repo_with_three_flagged_files(tmp_path)

    audit = merge_audit.audit_merge(repo, _head(repo))
    prompt = merge_audit.build_review_prompt(audit, repo)

    assert len(prompt) <= merge_audit.MAX_PROMPT_CHARS


# ---------------------------------------------------------------------------
# The record survives an interruption (2026-12-27)
# ---------------------------------------------------------------------------


def _make_a_merge_on(repo: Path, name: str, branch: str) -> str:
    """One merge whose result is content neither side wrote.

    The file and the branch are named so a test can build two merges in
    the same repository.
    """
    _git(repo, "checkout", "-b", branch)
    _write(repo, name, "THEIRS\n")
    _commit(repo, "theirs change")
    _git(repo, "checkout", "main")
    _write(repo, name, "OURS\n")
    _commit(repo, "ours change")
    _merge(repo, branch=branch)
    _write(repo, name, "OURS\nTHEIRS\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "merge")
    return _head(repo)


def _raise_on(merge_sha: str):
    """A classifier that dies on one merge.

    This is what a server going down looks like from inside the loop:
    the code that answers the next merge never returns, so the loop
    never reaches its end — and a conclusion that is only written at
    the end is a conclusion that is lost.
    """
    real = merge_audit.audit_merge

    def _audit(project_dir, sha, head):
        if sha == merge_sha:
            raise RuntimeError("the server went down")
        return real(project_dir, sha, head)

    return _audit


def test_a_pass_is_written_down_before_the_loop_finishes(tmp_path, monkeypatch):
    """A conclusion that was reached is written down **there and then**.

    The record used to be written only when the whole loop finished, so
    a server that went down between one merge and the next threw the
    conclusion away: the next boot found no record of the pass and
    audited every merge again.

    Production (2026-12-27): five merges were audited and passed
    between 02:29 and 02:45, the server restarted at 03:23, and the
    record was gone — the next boot re-audited all fourteen merges,
    about 115 minutes of LLM calls, for a conclusion that had already
    been reached.

    The interruption here is a classifier that dies on the **second**
    merge: the loop never reaches its end, so the end-of-loop write
    never happens.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    # The plan's first run: the baseline.
    assert orch._run_merge_audit_preflight() is None

    # The merges are audited newest first, so the newer one is the one
    # that passes and the older one is the one the crash hits.
    older = _make_a_merge_on(repo, "f.txt", "theirs-old")
    newer = _make_a_merge_on(repo, "g.txt", "theirs-new")

    monkeypatch.setattr(merge_audit, "audit_merge", _raise_on(older))
    orch.coding_tool = _FakeTool([_pass_answer(["g.txt"])])

    blocked = orch._run_merge_audit_preflight()

    # The crash is caught by the outer net, and the round is blocked.
    assert blocked is not None

    # The pass that WAS reached is on disk already.
    record = merge_audit.load_record(orch.plan_dir)
    assert record is not None
    assert record["merges"][newer]["status"] == merge_audit.STATUS_REVIEW_PASSED


def test_a_pass_that_survived_an_interruption_is_not_paid_for_twice(
    tmp_path, monkeypatch
):
    """The next run does not ask about the merge that already passed.

    The record is the cache: a merge whose files have not changed is
    not audited again.  That is what makes the interrupted audit cheap
    to resume — and it only works because the pass was written down
    when it was reached.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    older = _make_a_merge_on(repo, "f.txt", "theirs-old")
    newer = _make_a_merge_on(repo, "g.txt", "theirs-new")

    monkeypatch.setattr(merge_audit, "audit_merge", _raise_on(older))
    orch.coding_tool = _FakeTool([_pass_answer(["g.txt"])])
    assert orch._run_merge_audit_preflight() is not None

    # The next boot: the classifier works again, and the auditor is
    # asked about the merge that was never reached — and about that one
    # only.  (The older merge's result is flagged on both files: the
    # audit compares the base with the tree that is on disk now.)
    monkeypatch.undo()
    orch.coding_tool = _FakeTool([_pass_answer(["f.txt", "g.txt"])])
    orch._run_merge_audit_preflight()

    assert len(orch.coding_tool.calls) == 1
    prompt = orch.coding_tool.calls[0]["prompt"]
    assert "merge_sha: {}".format(newer) not in prompt, (
        "the merge that already passed was asked again"
    )
    record = merge_audit.load_record(orch.plan_dir)
    assert record["merges"][newer]["status"] == merge_audit.STATUS_REVIEW_PASSED


# ---------------------------------------------------------------------------
# The mechanical layer (2027-01-02, P1-2)
# ---------------------------------------------------------------------------
#
# 「固定代码能判的就别起 LLM，判不了的才升给 LLM」。
#
# 三个 blob 已经能说死的情形不必问模型：
#
# * ``explained_by_merge`` —— 结果**恰好**等于 git 自己的三方合并
#   （``git merge-file`` 无冲突地合并出来的那个内容）。两侧的改动都在、
#   没有第三份内容：这是事实，不是判断。
# * ``dropped_to_base`` —— 结果与 base **逐字节相同**，而两侧之一改了它：
#   那一侧的改动在结果里**一个字节都不在**。
# * ``dropped_by_deletion`` —— 路径在 HEAD 上没了，而两侧都留着它。
#
# 判不了的路径**照旧**升给 agent，而且 agent 的裁决与机械裁决落**同一结构**，
# 记录里也标明来源。


def _make_a_dropped_merge(repo: Path) -> str:
    """A merge whose result threw one side's edit away.

    The result is byte-for-byte the base, so the side's edit is
    byte-for-byte absent from it — a fact, not a judgement.
    """
    _theirs_side(repo, extra="other.txt")
    _ours_side(repo, content="a\nb\nc\nOURS\n")
    _merge(repo)
    return _finish_merge(repo, "a\nb\nc\n")


def test_a_clean_auto_merge_is_decided_without_the_agent(tmp_path):
    """The ordinary merge — the one the agent was asked about every time.

    Two sides edited different lines; git's own three-way merge keeps
    both.  The blobs say so, so **no model is asked**.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    merge = _make_a_synthesized_merge(repo)

    blocked = orch._run_merge_audit_preflight()

    assert blocked is None
    assert orch.coding_tool.calls == [], "判得了就不该起模型"
    record = merge_audit.load_record(orch.plan_dir)
    entry = record["merges"][merge]
    assert entry["status"] == merge_audit.STATUS_REVIEW_PASSED
    assert entry["verdict_source"] == merge_audit.VERDICT_SOURCE_MECHANICAL
    kinds = [item["kind"] for item in entry["mechanical_findings"]]
    assert kinds == [merge_audit.MECHANICAL_EXPLAINED_BY_MERGE], entry


def test_the_skipped_agent_is_recorded_as_an_event(tmp_path):
    """A merge that costs no model time must **say** so.

    The round log is what the card reads: a merge that was decided by
    fixed code and one that was decided by a model cost different
    amounts, and the log has to be able to tell them apart.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    merge = _make_a_synthesized_merge(repo)
    assert orch._run_merge_audit_preflight() is None

    skipped = _events_of(orch, "merge_audit_agent_skipped_mechanical")
    assert len(skipped) == 1, skipped
    _vp_id, data = skipped[0]
    assert data["merge_sha"] == merge
    assert data["verdict"] == "pass"
    assert data["paths"] == ["f.txt"]
    # A merge that never reached the model must not claim it started.
    assert _events_of(orch, "merge_audit_started") == []


def test_a_dropped_edit_is_decided_without_the_agent_and_blocks(tmp_path):
    """A provably lost edit is a failure — and it blocks, fail-closed.

    The direction is the agent's: the model's own rules say "某一侧的
    新增在 result 里消失了 → fail".  Fixed code reaches the same
    conclusion without the model.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    merge = _make_a_dropped_merge(repo)

    blocked = orch._run_merge_audit_preflight()

    assert blocked is not None, "a lost edit must block the round"
    assert orch.coding_tool.calls == [], "判得了就不该起模型"
    record = merge_audit.load_record(orch.plan_dir)
    entry = record["merges"][merge]
    assert entry["status"] == merge_audit.STATUS_REVIEW_FAILED
    assert entry["verdict_source"] == merge_audit.VERDICT_SOURCE_MECHANICAL
    findings = entry["mechanical_findings"]
    assert [item["kind"] for item in findings] == [
        merge_audit.MECHANICAL_DROPPED_TO_BASE,
    ]
    assert findings[0]["verdict"] == "fail"
    # The findings travel with the blocked report, in the agent's shape.
    payload = blocked.get("merge_audit") or {}
    assert payload["verdict"] == "fail"
    assert [item["path"] for item in payload["files"]] == ["f.txt"]


def test_a_merge_the_blobs_cannot_explain_still_asks_the_agent(tmp_path):
    """A third version is not something three blobs can settle.

    The result is content neither side wrote and git's own merge would
    not produce — so the agent is asked, exactly as before.
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    merge = _make_an_unexplainable_merge(repo)
    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])

    blocked = orch._run_merge_audit_preflight()

    assert blocked is None
    assert len(orch.coding_tool.calls) == 1
    record = merge_audit.load_record(orch.plan_dir)
    entry = record["merges"][merge]
    assert entry["status"] == merge_audit.STATUS_REVIEW_PASSED
    assert entry["verdict_source"] == merge_audit.VERDICT_SOURCE_AGENT
    assert "mechanical_findings" not in entry


def test_a_broken_mechanical_rule_falls_back_to_the_agent(tmp_path, monkeypatch):
    """规则自己出错 → 静默回落：每一条路径都照旧问模型。

    一条新规则出错绝不能变成新的阻断源 —— 也不能变成"谁都别查了"。
    """
    repo = _repo_with_base(tmp_path)
    orch = _orchestrator(tmp_path, repo)
    assert orch._run_merge_audit_preflight() is None

    _make_an_unexplainable_merge(repo)
    orch.coding_tool = _FakeTool([_pass_answer(["f.txt"])])

    def boom(*args, **kwargs):
        raise RuntimeError("the rule is broken")

    monkeypatch.setattr(merge_audit, "mechanical_review", boom)

    blocked = orch._run_merge_audit_preflight()

    assert blocked is None
    assert len(orch.coding_tool.calls) == 1, "回落就是照旧问模型"
    assert _events_of(orch, "merge_audit_agent_skipped_mechanical") == []


def test_the_mechanical_layer_answers_the_blobs_and_only_them(tmp_path):
    """The layer itself: a positive and a negative for each rule.

    This is the unit under the wiring: the three rules, each with the
    case it covers and the case it must stay quiet about.
    """
    repo = _repo_with_base(tmp_path)
    _theirs_side(repo, content="a\nb\nTHEIRS\n")
    _ours_side(repo, content="OURS\nb\nc\n")
    _merge(repo)
    merge = _finish_merge(repo, "OURS\nb\nTHEIRS\n")

    audit = merge_audit.audit_merge(repo, merge)
    findings = merge_audit.mechanical_review(audit, repo)

    assert [item.kind for item in findings] == [
        merge_audit.MECHANICAL_EXPLAINED_BY_MERGE,
    ]
    assert findings[0].verdict == "pass"

    # A third version: nothing to explain, so nothing is decided.
    repo2 = _repo_with_base(tmp_path, "repo2")
    _theirs_side(repo2, content="a\nb\nTHEIRS\n")
    _ours_side(repo2, content="OURS\nb\nc\n")
    _merge(repo2)
    merge2 = _finish_merge(repo2, "THIRD\nb\nc\n")
    audit2 = merge_audit.audit_merge(repo2, merge2)

    assert merge_audit.mechanical_review(audit2, repo2) == []
