"""跨轮复用按**内容指纹**判断 —— 「之前都校验过了，后面只是确认没改掉」。

这一份文件钉住两件事：

1. **范围只指文件** —— 存量计划里大量写的是目录（一次现场：53 条验证点里
   44 条写的是目录），读侧照旧按"不是文件"拒复用，于是跨轮复用几乎不成立
   （那一轮 53 条只复用了 1 条）。目录在**唯一控制点**
   （:func:`verification_round_scope.expand_covers_to_files`）展开成文件。

2. **复用判据是内容指纹** —— 上一轮 ``PASSED`` 时记下它覆盖的那些文件的
   sha256；这一轮的内容**逐字相同** → 直接复用，不派发；文件没了 / 内容
   变了 / 比不了 → **fail closed**，不复用。

每一条"不复用"的用例都钉住**具名理由**：静默的拒绝谁都看不见。

测试命令::

    cd backend && python3 -m pytest tests/unit/verification/test_scope_fingerprint_reuse.py -v
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_executor import (  # noqa: E402
    REUSE_REASON_DEFINITION_CHANGED,
    VerificationExecutor,
    definition_fingerprint_for_vp,
)
from verification_round_scope import (  # noqa: E402
    expand_covers_to_files,
    record_round_scope,
)
from verification_scope_fingerprint import (  # noqa: E402
    REUSE_REASON_SCOPE_FINGERPRINT_CHANGED,
    REUSE_REASON_SCOPE_FINGERPRINT_FILE_MISSING,
    REUSE_REASON_SCOPE_FINGERPRINT_MISSING,
    REUSE_REASON_SCOPE_FINGERPRINT_NOT_COMPARABLE,
    SCOPE_DIGESTS_FIELD,
    compare_scope_digests,
    scope_digests,
    scope_digests_at_commit,
)

pytestmark = pytest.mark.unit

#: The plan this file judges.  Not a date-shaped id: the privacy scan
#: rejects those in new files.
PLAN_ID = "scope-fingerprint-reuse"

#: The current round and the round before it.
CURRENT_ROUND = 2
PREV_ROUND = 1

#: The scope of the previous round's conclusion — **a directory**, the way
#: the legacy plans wrote it (2027-01-01: 53 of them, 44 of them a
#: directory).
LEGACY_COVERS = ("backend/feature",)

#: The files that directory holds.  ``notes.log`` is **ignored by git** (the
#: fixture writes a ``.gitignore``) — that is what makes it the file the
#: content fingerprint can catch and the change set cannot: a tracked file
#: that changed is already refused by the change-set criterion, one step
#: earlier.
FEATURE_FILES = (
    "backend/feature/kept.py",
    "backend/feature/notes.log",
    "backend/feature/other.py",
)

#: A file git does not track (the fixture ignores ``*.log``).
IGNORED_FILE = "backend/feature/notes.log"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


def _write(repo: Path, relative: str, text: str) -> None:
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _plan(
    *vp_ids: str,
    covers: Optional[Dict[str, List[str]]] = None,
    expected_result: str = "通过",
) -> Dict[str, Any]:
    """A plan that defines the given verification points."""
    scope = covers or {}
    return {
        "plan_id": PLAN_ID,
        "vps": [
            {
                "id": vp_id,
                "title": f"验证点 {vp_id}",
                "related_prd_criteria": ["AC-001"],
                "verification_method": "api_test",
                "verification_phase": 1,
                "priority": "medium",
                "expected_result": expected_result,
                "covers_paths": list(scope.get(vp_id, [])),
            }
            for vp_id in vp_ids
        ],
        "criteria": [{"id": "AC-001", "text": "系统可用"}],
    }


def _verdict(
    vp_id: str,
    *,
    status: str = "PASSED",
    round_no: int = PREV_ROUND,
    instance: int = PREV_ROUND,
    covers: Tuple[str, ...] = LEGACY_COVERS,
    plan: Optional[Dict[str, Any]] = None,
    digests: Optional[Dict[str, str]] = None,
    head_sha: str = "",
    definition_fingerprint: str = "",
) -> Dict[str, Any]:
    """A verdict as the ledger stores it.

    2027-01-01: production stamps the **definition fingerprint** and the
    **content fingerprint** on every conclusion it records
    (:meth:`verification_executor.VerificationExecutor.record_verdict`),
    and the reuse judgement asks for both.  A fixture without them measures
    a path production never takes — so the defaults here carry them.
    """
    point = (plan or _plan(vp_id))["vps"][0]
    return {
        "vp_id": vp_id,
        "status": status,
        "reasons": [f"{status} in round {round_no}"],
        "evidence": {},
        "round": round_no,
        "instance": instance,
        "covers_paths": list(covers),
        "definition_fingerprint": definition_fingerprint or (
            definition_fingerprint_for_vp(point)
        ),
        SCOPE_DIGESTS_FIELD: dict(digests or {}),
        "head_sha": head_sha,
    }


async def _runner(vp: Dict[str, Any]) -> Dict[str, Any]:
    """This file does not run verification points — the judgement is the subject."""
    return {"status": "PASSED", "reasons": ["ok"], "evidence": {}}


class _Ledger:
    """A ledger that only remembers what was written to it."""

    def __init__(self) -> None:
        self.payloads: List[Dict[str, Any]] = []

    def append_verdict(self, plan_id: str, payload: Dict[str, Any]) -> None:
        self.payloads.append(payload)

    def summary(self, plan_id: str) -> Optional[Dict[str, Any]]:
        return None

    def update_progress_state(self, *args: Any, **kwargs: Any) -> None:
        return None


@pytest.fixture
def tree(tmp_path):
    """A real git tree plus two rounds of scope records.

    The tree holds the files the previous round's conclusion is about.  Both
    rounds stand on the **same** commit: nothing changed between them, so
    the only thing that can refuse the reuse is the content fingerprint.
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "product"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "fingerprint@example.com")
    _git(repo, "config", "user.name", "Fingerprint Test")
    _write(repo, ".gitignore", "*.log\n")
    _write(repo, "backend/feature/kept.py", "kept\n")
    _write(repo, "backend/feature/other.py", "other\n")
    _write(repo, "backend/feature/notes.log", "notes\n")
    _write(repo, "backend/elsewhere/other.py", "elsewhere\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    head = _git(repo, "rev-parse", "HEAD")
    record_round_scope(
        plan_dir, PREV_ROUND, instance=PREV_ROUND,
        head_sha=head, prev_head_sha=head,
    )
    record_round_scope(
        plan_dir, CURRENT_ROUND, instance=CURRENT_ROUND,
        head_sha=head, prev_head_sha=head,
    )
    return SimpleNamespace(plan_dir=plan_dir, project_dir=repo, head=head)


def _executor(
    tree: Any,
    plan: Dict[str, Any],
    verdicts: List[Tuple[str, Dict[str, Any]]],
    *,
    ledger: Optional[_Ledger] = None,
) -> VerificationExecutor:
    ex = VerificationExecutor(
        verification_plan=plan,
        plan_id=PLAN_ID,
        plan_dir=tree.plan_dir,
        sub_agent_runner=_runner,
        verif_repo=ledger,
        round_no=CURRENT_ROUND,
        round_instance=CURRENT_ROUND,
        project_dir=tree.project_dir,
    )
    ex._adopt_loaded_verdicts(verdicts)
    return ex


def _reasons(ex: VerificationExecutor) -> Dict[str, str]:
    """The preflight's reasons, per verification point."""
    payload = ex._run_reuse_preflight()
    return {
        str(entry["vp_id"]): str(entry.get("reason") or "")
        for entry in payload["decisions"]
    }


# ---------------------------------------------------------------------------
# 1. The expansion — the single control point
# ---------------------------------------------------------------------------


def test_a_directory_cover_expands_to_the_files_under_it(tree):
    """A directory scope becomes the files it holds — the scope is files."""
    expanded = expand_covers_to_files(
        ["backend/feature"], project_root=tree.project_dir,
    )

    assert expanded == FEATURE_FILES, (
        f"a directory scope must expand to the files under it: {expanded!r}"
    )


def test_hidden_and_dependency_directories_are_skipped(tree):
    """``.git`` / ``node_modules`` / ``__pycache__`` are not scope."""
    _write(tree.project_dir, "backend/feature/node_modules/dep/index.js", "x\n")
    _write(tree.project_dir, "backend/feature/__pycache__/mod.pyc", "x\n")
    _write(tree.project_dir, "backend/feature/.hidden/secret.py", "x\n")

    expanded = expand_covers_to_files(
        ["backend/feature"], project_root=tree.project_dir,
    )

    assert expanded == FEATURE_FILES, (
        f"build artefacts and dependencies are not scope: {expanded!r}"
    )


def test_a_file_cover_stays_a_file(tree):
    """A file scope is already what a scope is."""
    expanded = expand_covers_to_files(
        ["backend/feature/kept.py"], project_root=tree.project_dir,
    )

    assert expanded == ("backend/feature/kept.py",)


def test_a_path_that_does_not_exist_stays_untouched(tree):
    """A path that is not in the tree is left alone — that verdict is the
    "path not found" one's business, not this one's."""
    expanded = expand_covers_to_files(
        ["backend/feature/never-written.py"], project_root=tree.project_dir,
    )

    assert expanded == ("backend/feature/never-written.py",)


def test_without_a_project_root_nothing_expands(tree):
    """No tree → cannot tell file from directory → nothing is expanded.

    The scope then stays what it was, and the reader refuses the reuse on
    the "not a file" ground — fail closed, not a guess.
    """
    expanded = expand_covers_to_files(["backend/feature"])

    assert expanded == ("backend/feature",)


def test_a_directory_over_the_cap_is_not_truncated(tree):
    """Too many files to be a scope → the directory stays a directory.

    Truncating would produce a scope that covers *part* of the area while
    looking complete — worse than refusing.
    """
    for index in range(5):
        _write(tree.project_dir, f"backend/feature/many/file{index}.py", "x\n")

    expanded = expand_covers_to_files(
        ["backend/feature"], project_root=tree.project_dir, max_files_per_entry=3,
    )

    assert expanded == ("backend/feature",), (
        f"an over-sized directory must not be truncated: {expanded!r}"
    )


# ---------------------------------------------------------------------------
# 2. The reuse judgement — content, not commits
# ---------------------------------------------------------------------------


def test_a_legacy_directory_cover_can_be_reused(tree):
    """The headline: a scope written as a directory is reusable again.

    2027-01-01: 44 of 53 verification points declared a directory, so the
    reader refused every one of them ("not a file") and the round re-ran
    everything.  The directory now expands into the files it holds.
    """
    plan = _plan("VP-001", covers={"VP-001": list(LEGACY_COVERS)})
    ex = _executor(
        tree,
        plan,
        [("VP-001", _verdict(
            "VP-001", covers=LEGACY_COVERS, plan=plan,
            digests=scope_digests(FEATURE_FILES, tree.project_dir),
        ))],
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == {"VP-001"}, (
        f"a directory scope must not block the reuse any more: {reused!r}"
    )


def test_unchanged_content_is_reused(tree):
    """Same bytes → the previous round's conclusion still stands."""
    plan = _plan("VP-001", covers={"VP-001": list(FEATURE_FILES)})
    ex = _executor(
        tree,
        plan,
        [("VP-001", _verdict(
            "VP-001", covers=FEATURE_FILES, plan=plan,
            digests=scope_digests(FEATURE_FILES, tree.project_dir),
        ))],
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == {"VP-001"}, f"{reused!r}"


def test_changed_content_is_not_reused(tree):
    """Different bytes → the conclusion is about something else now.

    The file is one git **ignores** (``*.log``): the change set — which is
    built from the commit diff plus the dirty files — cannot see it, and
    that is exactly the gap the content fingerprint closes.
    """
    plan = _plan("VP-001", covers={"VP-001": list(FEATURE_FILES)})
    ex = _executor(
        tree,
        plan,
        [("VP-001", _verdict(
            "VP-001", covers=FEATURE_FILES, plan=plan,
            digests=scope_digests(FEATURE_FILES, tree.project_dir),
        ))],
    )
    _write(tree.project_dir, IGNORED_FILE, "notes, but edited\n")

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == set(), (
        f"the covered content changed — the conclusion is stale: {reused!r}"
    )
    reason = ex.scope_fingerprint_reasons().get("VP-001", "")
    assert reason.startswith(REUSE_REASON_SCOPE_FINGERPRINT_CHANGED), (
        f"the refusal must name the file that changed: {reason!r}"
    )


def test_a_missing_covered_file_is_not_reused(tree):
    """A covered file that is gone → there is nothing to compare → refuse.

    The scope itself refuses it first ("path not found"), so the outcome is
    the same either way — what matters is that it is **not** reused.
    """
    plan = _plan("VP-001", covers={"VP-001": [IGNORED_FILE]})
    ex = _executor(
        tree,
        plan,
        [("VP-001", _verdict(
            "VP-001", covers=(IGNORED_FILE,), plan=plan,
            digests=scope_digests((IGNORED_FILE,), tree.project_dir),
        ))],
    )
    (tree.project_dir / IGNORED_FILE).unlink()

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == set(), f"{reused!r}"


def test_a_file_that_cannot_be_read_anymore_is_named(tree):
    """The comparison names the file it could not read."""
    recorded = scope_digests((IGNORED_FILE,), tree.project_dir)
    (tree.project_dir / IGNORED_FILE).unlink()

    ok, reason = compare_scope_digests(
        recorded, (IGNORED_FILE,), tree.project_dir,
    )

    assert ok is False, "a file that is gone cannot compare equal"
    assert reason == f"{REUSE_REASON_SCOPE_FINGERPRINT_FILE_MISSING}:{IGNORED_FILE}", (
        f"{reason!r}"
    )


def test_a_verdict_without_any_fingerprint_is_not_reused(tree):
    """No fingerprint and no tree to rebuild it from → not comparable → refuse."""
    plan = _plan("VP-001", covers={"VP-001": list(FEATURE_FILES)})
    verdict = _verdict("VP-001", covers=FEATURE_FILES, plan=plan)
    verdict[SCOPE_DIGESTS_FIELD] = {}
    verdict["head_sha"] = ""
    ex = _executor(tree, plan, [("VP-001", verdict)])

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == set(), f"{reused!r}"
    reason = ex.scope_fingerprint_reasons().get("VP-001", "")
    assert reason == REUSE_REASON_SCOPE_FINGERPRINT_MISSING, (
        f"the refusal must say the fingerprint is missing: {reason!r}"
    )


def test_a_legacy_verdict_is_checked_against_the_tree_it_was_judged_on(tree):
    """An old verdict (no fingerprint) is checked against **its** tree.

    Its ``head_sha`` says which tree it was earned on; the content of that
    tree can still be read, so the old verdict is content-checked instead of
    being waved through.
    """
    plan = _plan("VP-001", covers={"VP-001": list(FEATURE_FILES)})
    ex = _executor(
        tree,
        plan,
        [("VP-001", _verdict(
            "VP-001", covers=FEATURE_FILES, plan=plan,
            digests={}, head_sha=tree.head,
        ))],
    )

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == {"VP-001"}, (
        f"an old verdict is content-checked, not waved through: {reused!r}"
    )


def test_the_rebuilt_digest_is_the_content_of_that_tree(tree):
    """The rebuilt digest is the content of the tree the verdict names.

    Not the content of now — that is the whole point: the old verdict is
    compared against the bytes it was actually earned on.
    """
    _write(tree.project_dir, "backend/feature/kept.py", "edited\n")

    rebuilt = scope_digests_at_commit(
        tree.project_dir, tree.head, ("backend/feature/kept.py",),
    )
    now = scope_digests(("backend/feature/kept.py",), tree.project_dir)

    assert rebuilt != now, (
        "the rebuilt digest must describe the tree it was earned on"
    )
    assert rebuilt == scope_digests_at_commit(
        tree.project_dir, tree.head, ("backend/feature/kept.py",),
    )


def test_a_changed_definition_is_not_reused(tree):
    """The plan rewrote the criterion → the old conclusion answers another
    question → it must not stand in for this one."""
    plan = _plan("VP-001", covers={"VP-001": list(FEATURE_FILES)})
    verdict = _verdict(
        "VP-001", covers=FEATURE_FILES, plan=plan,
        digests=scope_digests(FEATURE_FILES, tree.project_dir),
        definition_fingerprint=definition_fingerprint_for_vp(
            _plan("VP-001", expected_result="另一个问题")["vps"][0],
        ),
    )
    ex = _executor(tree, plan, [("VP-001", verdict)])

    reused = ex._seed_reused_verdicts_for_current_round()

    assert reused == set(), f"{reused!r}"
    reason = ex.scope_fingerprint_reasons().get("VP-001", "")
    assert reason == REUSE_REASON_DEFINITION_CHANGED, f"{reason!r}"


def test_the_seeding_and_the_preflight_agree(tree):
    """The two reuse paths must give the same answer.

    The seeding path is what **happens**; the preflight is what is
    **reported**.  If they disagree, the round dispatches a different set
    than the report promised.
    """
    plan = _plan("VP-001", covers={"VP-001": list(FEATURE_FILES)})
    ex = _executor(
        tree,
        plan,
        [("VP-001", _verdict(
            "VP-001", covers=FEATURE_FILES, plan=plan,
            digests=scope_digests(FEATURE_FILES, tree.project_dir),
        ))],
    )
    _write(tree.project_dir, IGNORED_FILE, "edited\n")

    seeded = ex._seed_reused_verdicts_for_current_round()
    reasons = _reasons(ex)

    assert seeded == set(), f"{seeded!r}"
    assert reasons["VP-001"].startswith(
        REUSE_REASON_SCOPE_FINGERPRINT_CHANGED,
    ), f"{reasons!r}"


# ---------------------------------------------------------------------------
# 3. The write side — the fingerprint is recorded and persisted
# ---------------------------------------------------------------------------


def test_a_passed_verdict_carries_the_content_fingerprint(tree):
    """A conclusion says which content it was earned on."""
    plan = _plan("VP-001", covers={"VP-001": list(FEATURE_FILES)})
    ex = _executor(tree, plan, [])

    ex.record_verdict("VP-001", {
        "status": "PASSED", "reasons": ["ok"], "evidence": {},
    })

    stamped = ex._verdicts["VP-001"]
    assert stamped[SCOPE_DIGESTS_FIELD] == scope_digests(
        FEATURE_FILES, tree.project_dir,
    ), f"{stamped.get(SCOPE_DIGESTS_FIELD)!r}"


def test_a_failed_verdict_carries_no_content_fingerprint(tree):
    """Only a conclusion that was **earned** needs to say on what."""
    plan = _plan("VP-001", covers={"VP-001": list(FEATURE_FILES)})
    ex = _executor(tree, plan, [])

    ex.record_verdict("VP-001", {
        "status": "FAILED", "reasons": ["nope"], "evidence": {},
    })

    assert SCOPE_DIGESTS_FIELD not in ex._verdicts["VP-001"], (
        f"{ex._verdicts['VP-001']!r}"
    )


def test_the_content_fingerprint_reaches_the_ledger(tree):
    """It must be **persisted** — a verdict that only knows it in memory is
    a verdict the next round cannot check."""
    plan = _plan("VP-001", covers={"VP-001": list(FEATURE_FILES)})
    ledger = _Ledger()
    ex = _executor(tree, plan, [], ledger=ledger)

    ex.record_verdict("VP-001", {
        "status": "PASSED", "reasons": ["ok"], "evidence": {},
    })

    assert ledger.payloads, "the verdict must reach the ledger"
    payload = ledger.payloads[-1]
    assert payload[SCOPE_DIGESTS_FIELD] == scope_digests(
        FEATURE_FILES, tree.project_dir,
    ), f"{payload.get(SCOPE_DIGESTS_FIELD)!r}"


# ---------------------------------------------------------------------------
# 4. The comparison itself — one fact, two readers
# ---------------------------------------------------------------------------


def test_comparing_a_scope_that_shrank_is_not_comparable(tree):
    """A file the verdict covered is no longer in the scope → nothing to
    compare: the verdict is about something else now."""
    ok, reason = compare_scope_digests(
        scope_digests(FEATURE_FILES, tree.project_dir),
        ("backend/feature/kept.py",),
        tree.project_dir,
    )

    assert ok is False, "a shrunk scope must not compare equal"
    assert reason == REUSE_REASON_SCOPE_FINGERPRINT_NOT_COMPARABLE, f"{reason!r}"


def test_comparing_without_a_tree_is_not_applicable(tree):
    """No tree → the question cannot be answered → the criterion does not
    apply (the reader decides on the change set instead)."""
    ok, reason = compare_scope_digests({}, FEATURE_FILES, None)

    assert ok is True, "without a tree the criterion does not apply"
    assert reason is None, f"{reason!r}"
