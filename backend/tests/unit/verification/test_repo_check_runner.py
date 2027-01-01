"""``repo_check`` —— 机械可判的仓库判据由框架自己跑（2027-01-01）。

为什么要有这个方法
------------------
现场（20261219-pdt-read-efficiency，17:23–18:26）：37 条 ``code_review``
并发派发，12 条撞 3600 秒墙钟上限被杀。逐条读 transcript，那些判据**全都
是机械可判**的：

* 树里不得有冲突标记，且索引里没有未合并条目；
* 合并必须两侧都保留；
* 文件的 sha256 必须等于钉住的值；
* 行号锚点必须存在且落在对应条目上；
* 台账条目是两侧的并集。

一条「确认某个文件里没有 ``<<<<<<<``」的判据花掉了 295 轮 / 70.4 万
output token / 137 次 Bash 调用。判据答得出来，只是答的人是子 agent。

于是判据改成**声明式检查**，由框架跑（:mod:`verification_repo_check_runner`）。
判定是 (树, 声明的检查) 的纯函数 —— 跨轮可复跑，也不占墙钟。

这份文件钉住的行为
--------------------
* **每种 kind 各有一条负控**：违反时必须 FAILED，且 reason 要说清「哪条
  断言 + 期望 vs 实测」。一条只会通过的检查等于没有检查。
* **判不了的必须 FAILED**（缺文件 / 未知 commit / 树里没有 git）—— fail
  closed。悄悄跳过的检查正是这次要消灭的那类「绿着但什么也没发生」。
* **标记扫描锚在行首**：``=======`` 也是 Markdown 的 setext 下划线，裸
  子串扫描会把每个文档文件都判红。
* **分派表**：``repo_check`` 走确定性 runner，一次 LLM 会话都不开。
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import verification_repo_check_runner  # noqa: E402
from verification_repo_check_runner import (  # noqa: E402
    CHECK_KINDS,
    STATUS_FAILED,
    STATUS_PASSED,
    run_repo_check_verification,
    validate_vp,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


def _run(vp: dict, repo: Path) -> dict:
    result = run_repo_check_verification(vp, project_dir=repo)
    return result.to_verdict_dict()


# ---------------------------------------------------------------------------
# the vocabulary
# ---------------------------------------------------------------------------


def test_the_five_kinds_are_declared():
    assert set(CHECK_KINDS) == {
        "no_conflict_markers",
        "merge_keeps_both_sides",
        "sha256_pin_equals",
        "line_anchor_exists",
        "ledger_union",
    }


# ---------------------------------------------------------------------------
# validate_vp — a typo must fail loudly rather than verify nothing
# ---------------------------------------------------------------------------


def test_a_valid_vp_passes_validation():
    assert validate_vp({
        "id": "VP-1",
        "verification_method": "repo_check",
        "checks": [{"kind": "sha256_pin_equals", "path": "a.py", "sha256": "a" * 64}],
    }) == []


@pytest.mark.parametrize(
    "vp, fragment",
    [
        ({"id": "VP-1"}, "checks"),
        ({"id": "VP-1", "checks": []}, "checks"),
        ({"id": "VP-1", "checks": [{"kind": "no_such_kind"}]}, "kind"),
        ({"id": "VP-1", "checks": [{"path": "a.py"}]}, "kind"),
        (
            {"id": "VP-1", "checks": [
                {"kind": "sha256_pin_equals", "path": "a.py", "sha256": "short"},
            ]},
            "64 hex",
        ),
        (
            {"id": "VP-1", "checks": [
                {"kind": "line_anchor_exists", "path": "a.py", "line": 0,
                 "contains": "x"},
            ]},
            "line",
        ),
        (
            {"id": "VP-1", "checks": [
                {"kind": "line_anchor_exists", "path": "a.py", "line": 3,
                 "contains": ""},
            ]},
            "contains",
        ),
        (
            {"id": "VP-1", "checks": [
                {"kind": "merge_keeps_both_sides", "base": "a", "ours": "b",
                 "theirs": "c"},
            ]},
            "paths",
        ),
        (
            {"id": "VP-1", "checks": [
                {"kind": "ledger_union", "path": "ledger.md"},
            ]},
            "entries",
        ),
    ],
)
def test_a_malformed_check_is_rejected(vp, fragment):
    issues = validate_vp(vp)
    assert issues, f"expected an issue for {vp!r}"
    assert any(fragment in issue.detail for issue in issues), issues


def test_a_malformed_check_never_reaches_the_tree(tmp_path):
    """A schema error is reported before anything is read."""
    verdict = _run(
        {"id": "VP-1", "checks": [{"kind": "sha256_pin_equals"}]}, tmp_path,
    )
    assert verdict["status"] == STATUS_FAILED
    assert any("schema" in reason for reason in verdict["reasons"])


# ---------------------------------------------------------------------------
# no_conflict_markers
# ---------------------------------------------------------------------------


def test_no_conflict_markers_passes_on_a_clean_tree(tmp_path):
    (tmp_path / "a.py").write_text("print('hi')\n", encoding="utf-8")
    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "no_conflict_markers", "paths": ["a.py"]}],
    }, tmp_path)
    assert verdict["status"] == STATUS_PASSED


def test_no_conflict_markers_fails_on_a_marker(tmp_path):
    """Negative control: the marker must be found, and the reason must name it."""
    (tmp_path / "a.py").write_text(
        "print('hi')\n<<<<<<< HEAD\nprint('theirs')\n=======\n"
        "print('ours')\n>>>>>>> branch\n",
        encoding="utf-8",
    )
    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "no_conflict_markers", "paths": ["a.py"]}],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    reason = " ".join(verdict["reasons"])
    assert "a.py:2" in reason
    assert "<<<<<<<" in reason


def test_no_conflict_markers_ignores_a_markdown_setext_heading(tmp_path):
    """``=======`` is also a Markdown setext underline — not a conflict."""
    (tmp_path / "doc.md").write_text(
        "Title\n=======\n\nbody\n", encoding="utf-8",
    )
    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "no_conflict_markers", "paths": ["doc.md"]}],
    }, tmp_path)
    assert verdict["status"] == STATUS_PASSED


def test_no_conflict_markers_fails_when_the_file_is_missing(tmp_path):
    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "no_conflict_markers", "paths": ["nope.py"]}],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    assert "cannot judge" in " ".join(verdict["reasons"])


def test_no_conflict_markers_fails_on_an_unmerged_index(tmp_path):
    """A conflicted file is unmerged whether or not the check named it.

    The working-tree copy is resolved (so no marker is left in it) while
    the index keeps its unmerged stages — that isolates the unmerged half
    of the criterion.
    """
    _init_repo(tmp_path)
    (tmp_path / "a.py").write_text("one\n", encoding="utf-8")
    base = _commit(tmp_path, "base")
    _git(tmp_path, "checkout", "-q", "-b", "other")
    (tmp_path / "a.py").write_text("two\n", encoding="utf-8")
    _commit(tmp_path, "other")
    _git(tmp_path, "checkout", "-q", base)
    _git(tmp_path, "checkout", "-q", "-b", "mine")
    (tmp_path / "a.py").write_text("three\n", encoding="utf-8")
    _commit(tmp_path, "mine")
    merge = subprocess.run(
        ["git", "merge", "other"], cwd=str(tmp_path), capture_output=True,
    )
    assert merge.returncode != 0, "the merge was supposed to conflict"
    # Resolve the working-tree copy only — the index stays unmerged.
    _git(tmp_path, "checkout", "--ours", "a.py")
    assert "<<<<<<<" not in (tmp_path / "a.py").read_text(encoding="utf-8")

    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "no_conflict_markers", "paths": ["a.py"]}],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    assert "unmerged" in " ".join(verdict["reasons"]).lower()


def test_no_conflict_markers_without_paths_scans_the_whole_tracked_tree(tmp_path):
    _init_repo(tmp_path)
    (tmp_path / "a.py").write_text("clean\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("also clean\n", encoding="utf-8")
    _commit(tmp_path, "add files")
    (tmp_path / "b.py").write_text("<<<<<<< HEAD\n", encoding="utf-8")

    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "no_conflict_markers"}],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    assert "b.py" in " ".join(verdict["reasons"])


def test_no_conflict_markers_on_a_git_repo_says_the_index_is_empty(tmp_path):
    """A real repository is a repository — the evidence must not claim otherwise.

    ``_is_git_repo`` used to compare the bytes ``b"true"`` against the
    string ``"true"``, so it answered "not a git repository" for every
    repository on earth. The verdict was still PASSED, but the reason and
    the artifact carried a falsehood, and the fail-closed branch for a
    broken git became unreachable.
    """
    _init_repo(tmp_path)
    (tmp_path / "a.py").write_text("print('hi')\n", encoding="utf-8")
    _commit(tmp_path, "add a.py")

    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "no_conflict_markers"}],
    }, tmp_path)

    assert verdict["status"] == STATUS_PASSED
    reasons = " ".join(verdict["reasons"])
    assert "unmerged index empty" in reasons
    assert "not a git repository" not in reasons
    assert "not_a_git_repository" not in repr(verdict["evidence"])


def test_no_conflict_markers_fails_closed_when_git_cannot_answer_the_index(
    tmp_path, monkeypatch,
):
    """A git that is present but broken fails closed — it is not a pass.

    The unmerged-index half could not be judged, so the check cannot say
    the condition holds. ``_is_git_repo`` still has to recognise the tree
    as a repository: otherwise this collapses into "not applicable" and the
    check passes without having judged anything.
    """
    _init_repo(tmp_path)
    (tmp_path / "a.py").write_text("print('hi')\n", encoding="utf-8")
    _commit(tmp_path, "add a.py")

    real_git_text = verification_repo_check_runner._git_text

    def fake_git_text(project_dir, args):
        if list(args) == ["ls-files", "-u"]:
            return False, "", "git ls-files -u failed (simulated)"
        return real_git_text(project_dir, args)

    monkeypatch.setattr(
        verification_repo_check_runner, "_git_text", fake_git_text,
    )

    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "no_conflict_markers"}],
    }, tmp_path)

    assert verdict["status"] == STATUS_FAILED
    assert "cannot judge" in " ".join(verdict["reasons"])


# ---------------------------------------------------------------------------
# merge_keeps_both_sides
# ---------------------------------------------------------------------------


def _three_sided_repo(tmp_path: Path) -> tuple:
    """base / ours / theirs, each adding a different line to ``a.py``.

    The two sides add their line at **different** places, so the merge
    resolves by itself — the criterion under test is "did the merge keep
    both sides", not "can git merge two branches".
    """
    _init_repo(tmp_path)
    (tmp_path / "a.py").write_text("shared\n", encoding="utf-8")
    base = _commit(tmp_path, "base")

    _git(tmp_path, "checkout", "-q", "-b", "ours")
    (tmp_path / "a.py").write_text("shared\nOURS\n", encoding="utf-8")
    ours = _commit(tmp_path, "ours")

    _git(tmp_path, "checkout", "-q", "-b", "theirs", base)
    (tmp_path / "a.py").write_text("THEIRS\nshared\n", encoding="utf-8")
    theirs = _commit(tmp_path, "theirs")
    return base, ours, theirs


def test_merge_keeps_both_sides_passes_when_both_survived(tmp_path):
    base, ours, theirs = _three_sided_repo(tmp_path)
    _git(tmp_path, "checkout", "-q", "ours")
    _git(tmp_path, "merge", "-q", "--no-edit", "theirs")
    assert "OURS" in (tmp_path / "a.py").read_text(encoding="utf-8")
    assert "THEIRS" in (tmp_path / "a.py").read_text(encoding="utf-8")

    verdict = _run({
        "id": "VP-1",
        "checks": [{
            "kind": "merge_keeps_both_sides",
            "base": base, "ours": ours, "theirs": theirs,
            "paths": ["a.py"],
        }],
    }, tmp_path)
    assert verdict["status"] == STATUS_PASSED


def test_merge_keeps_both_sides_fails_when_a_side_was_dropped(tmp_path):
    """Negative control: the dropped line must be named."""
    base, ours, theirs = _three_sided_repo(tmp_path)
    _git(tmp_path, "checkout", "-q", "ours")
    _git(tmp_path, "merge", "-q", "--no-edit", "theirs")
    # The merge kept ours but lost theirs.
    (tmp_path / "a.py").write_text("shared\nOURS\n", encoding="utf-8")

    verdict = _run({
        "id": "VP-1",
        "checks": [{
            "kind": "merge_keeps_both_sides",
            "base": base, "ours": ours, "theirs": theirs,
            "paths": ["a.py"],
        }],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    reason = " ".join(verdict["reasons"])
    assert "THEIRS" in reason
    assert "theirs" in reason


def test_merge_keeps_both_sides_fails_on_an_unknown_revision(tmp_path):
    _three_sided_repo(tmp_path)
    verdict = _run({
        "id": "VP-1",
        "checks": [{
            "kind": "merge_keeps_both_sides",
            "base": "deadbeef", "ours": "deadbeef", "theirs": "deadbeef",
            "paths": ["a.py"],
        }],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    assert "cannot judge" in " ".join(verdict["reasons"])


# ---------------------------------------------------------------------------
# sha256_pin_equals
# ---------------------------------------------------------------------------


def test_sha256_pin_equals_passes_on_the_pinned_digest(tmp_path):
    payload = b"print('hi')\n"
    (tmp_path / "a.py").write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "sha256_pin_equals", "path": "a.py", "sha256": digest}],
    }, tmp_path)
    assert verdict["status"] == STATUS_PASSED


def test_sha256_pin_equals_fails_on_a_different_digest(tmp_path):
    """Negative control: expected vs actual must both be in the reason."""
    (tmp_path / "a.py").write_bytes(b"print('hi')\n")
    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "sha256_pin_equals", "path": "a.py", "sha256": "b" * 64}],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    reason = " ".join(verdict["reasons"])
    assert "b" * 64 in reason
    assert hashlib.sha256(b"print('hi')\n").hexdigest() in reason


def test_sha256_pin_equals_fails_when_the_file_is_missing(tmp_path):
    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "sha256_pin_equals", "path": "nope.py", "sha256": "a" * 64}],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    assert "cannot judge" in " ".join(verdict["reasons"])


# ---------------------------------------------------------------------------
# line_anchor_exists
# ---------------------------------------------------------------------------


def test_line_anchor_exists_passes_on_the_right_line(tmp_path):
    (tmp_path / "a.py").write_text(
        "first\nsecond\ndef target():\n    pass\n", encoding="utf-8",
    )
    verdict = _run({
        "id": "VP-1",
        "checks": [{
            "kind": "line_anchor_exists", "path": "a.py", "line": 3,
            "contains": "def target",
        }],
    }, tmp_path)
    assert verdict["status"] == STATUS_PASSED


def test_line_anchor_exists_fails_when_the_line_moved(tmp_path):
    """Negative control: the anchor moved to another line."""
    (tmp_path / "a.py").write_text(
        "first\nsecond\ndef target():\n    pass\n", encoding="utf-8",
    )
    verdict = _run({
        "id": "VP-1",
        "checks": [{
            "kind": "line_anchor_exists", "path": "a.py", "line": 2,
            "contains": "def target",
        }],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    reason = " ".join(verdict["reasons"])
    assert "expected to contain" in reason
    assert "def target" in reason


def test_line_anchor_exists_fails_when_the_line_is_past_the_end(tmp_path):
    (tmp_path / "a.py").write_text("only one line\n", encoding="utf-8")
    verdict = _run({
        "id": "VP-1",
        "checks": [{
            "kind": "line_anchor_exists", "path": "a.py", "line": 99,
            "contains": "anything",
        }],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    assert "line 99" in " ".join(verdict["reasons"])


# ---------------------------------------------------------------------------
# ledger_union
# ---------------------------------------------------------------------------


def test_ledger_union_passes_when_every_entry_is_present(tmp_path):
    (tmp_path / "ledger.md").write_text(
        "- VP-001\n- VP-002\n- VP-003\n", encoding="utf-8",
    )
    verdict = _run({
        "id": "VP-1",
        "checks": [{
            "kind": "ledger_union", "path": "ledger.md",
            "entries": ["VP-001", "VP-003"],
        }],
    }, tmp_path)
    assert verdict["status"] == STATUS_PASSED


def test_ledger_union_fails_when_an_entry_is_missing(tmp_path):
    """Negative control: the missing entry must be named."""
    (tmp_path / "ledger.md").write_text("- VP-001\n", encoding="utf-8")
    verdict = _run({
        "id": "VP-1",
        "checks": [{
            "kind": "ledger_union", "path": "ledger.md",
            "entries": ["VP-001", "VP-002"],
        }],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    reason = " ".join(verdict["reasons"])
    assert "VP-002" in reason


def test_ledger_union_takes_the_union_of_both_sides(tmp_path):
    """The union form: each side's entries must survive in the tree."""
    _init_repo(tmp_path)
    (tmp_path / "ledger.md").write_text("- VP-001\n", encoding="utf-8")
    base = _commit(tmp_path, "base")

    _git(tmp_path, "checkout", "-q", "-b", "ours", base)
    (tmp_path / "ledger.md").write_text("- VP-001\n- VP-OURS\n", encoding="utf-8")
    ours = _commit(tmp_path, "ours")

    _git(tmp_path, "checkout", "-q", "-b", "theirs", base)
    (tmp_path / "ledger.md").write_text("- VP-001\n- VP-THEIRS\n", encoding="utf-8")
    theirs = _commit(tmp_path, "theirs")

    (tmp_path / "ledger.md").write_text(
        "- VP-001\n- VP-OURS\n- VP-THEIRS\n", encoding="utf-8",
    )
    verdict = _run({
        "id": "VP-1",
        "checks": [{
            "kind": "ledger_union", "path": "ledger.md",
            "sides": [
                {"commit": ours, "path": "ledger.md"},
                {"commit": theirs, "path": "ledger.md"},
            ],
        }],
    }, tmp_path)
    assert verdict["status"] == STATUS_PASSED


def test_ledger_union_fails_when_one_side_entry_is_missing(tmp_path):
    """Negative control on the union form: the dropped entry is named."""
    _init_repo(tmp_path)
    (tmp_path / "ledger.md").write_text("- VP-001\n", encoding="utf-8")
    base = _commit(tmp_path, "base")
    _git(tmp_path, "checkout", "-q", "-b", "theirs", base)
    (tmp_path / "ledger.md").write_text("- VP-001\n- VP-THEIRS\n", encoding="utf-8")
    theirs = _commit(tmp_path, "theirs")

    (tmp_path / "ledger.md").write_text("- VP-001\n", encoding="utf-8")
    verdict = _run({
        "id": "VP-1",
        "checks": [{
            "kind": "ledger_union", "path": "ledger.md",
            "sides": [{"commit": theirs, "path": "ledger.md"}],
        }],
    }, tmp_path)
    assert verdict["status"] == STATUS_FAILED
    assert "VP-THEIRS" in " ".join(verdict["reasons"])


# ---------------------------------------------------------------------------
# the dispatch: no LLM session on this path
# ---------------------------------------------------------------------------


def test_a_repo_check_vp_is_dispatched_to_its_runner():
    from verification_subagent import (
        DETERMINISTIC_MODE,
        LLM_ROUTE,
        resolve,
    )

    vp = {
        "id": "VP-1",
        "verification_method": "repo_check",
        "checks": [{"kind": "sha256_pin_equals", "path": "a.py", "sha256": "a" * 64}],
    }
    assert resolve(vp) == ("verification_repo_check_runner", DETERMINISTIC_MODE)

    broken = {"id": "VP-1", "verification_method": "repo_check"}
    assert resolve(broken) == (LLM_ROUTE, "escalate_path")


def test_the_deterministic_path_opens_no_llm_session(tmp_path, monkeypatch):
    import coding_tool

    from verification_subagent import OUTCOME_PASS, run_deterministic

    def _no_llm(*args, **kwargs):
        raise AssertionError("the deterministic path must not open an LLM session")

    monkeypatch.setattr(coding_tool, "ClaudeCodingTool", _no_llm)
    (tmp_path / "a.py").write_bytes(b"x\n")
    digest = hashlib.sha256(b"x\n").hexdigest()

    outcome = run_deterministic(
        {
            "id": "VP-1",
            "verification_method": "repo_check",
            "checks": [{"kind": "sha256_pin_equals", "path": "a.py", "sha256": digest}],
        },
        project_dir=tmp_path,
    )
    assert outcome.status == OUTCOME_PASS
    assert outcome.verdict["status"] == STATUS_PASSED


def test_the_runner_is_the_only_judge(tmp_path):
    """The verdict is the runner's, byte for byte — not a rewritten copy."""
    (tmp_path / "a.py").write_bytes(b"x\n")
    digest = hashlib.sha256(b"x\n").hexdigest()
    verdict = _run({
        "id": "VP-1",
        "checks": [{"kind": "sha256_pin_equals", "path": "a.py", "sha256": digest}],
    }, tmp_path)
    assert set(verdict) == {"status", "reasons", "evidence"}
    assert verdict["status"] == STATUS_PASSED
    assert verdict["evidence"]["vp_id"] == "VP-1"


def test_the_artifact_records_the_raw_basis(tmp_path):
    (tmp_path / "a.py").write_bytes(b"x\n")
    digest = hashlib.sha256(b"x\n").hexdigest()
    run_repo_check_verification(
        {
            "id": "VP-1",
            "checks": [{"kind": "sha256_pin_equals", "path": "a.py", "sha256": digest}],
        },
        project_dir=tmp_path,
        artifact_dir=tmp_path / "artifacts",
    )
    artifact = tmp_path / "artifacts" / "VP-1" / "repo_check.json"
    assert artifact.exists()
