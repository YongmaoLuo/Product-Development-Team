"""轮次血统：两个 commit 是不是同一条血统，以及血统断了以后怎么办。

为什么要有这个模块
------------------
"这一轮相对上一轮改了什么" 只有在两棵树**同源**时才算得出来。
``git diff A B`` 在 A、B 互不相干时**不会失败** —— 它把两棵树整个比一遍，
于是变更集变成整棵树（每个文件都算"改了"）。空变更集与巨大变更集因此
都不是数据，是**故障**：框架拿错了基线。

血统判定必须只有**一份**口径。问血统的地方此前散在
:mod:`verification_workspace`（私有一份）、:mod:`verification_round_scope`
（一份都不问）与 :mod:`base_drift`（问 base ref）三处，语义各不相同 ——
口径分叉正是这类缺陷的成因。这个模块是**唯一**问 git 血统的地方。

三种回答，三种不同的后果
------------------------
* **有共同祖先** → 同一条血统。正常路径。
* **没有共同祖先** → :class:`UnrelatedHistoryError`。这是**错误状态**，
  不是"不知道"：理论上分支都有共同祖先，没有共同祖先只有两种可能 ——
  (a) 账本里的基线记的是**另一条血统**的 commit；(b) worktree 本身的
  起点就不对。两者都是框架故障，必须**当场发现、当场诊断、当场自愈**，
  修不好就**立即上报**。
* **git 自己问不出来**（没装 git / 超时 / 仓库坏了）→
  :class:`GitUnavailableError`。这是**唯一**保留"不知道"语义的地方，
  且它与上面两种**不混同**：把"不知道"说成"知道是错的"会让一次 git
  故障变成一次升级上报，把"知道是错的"说成"不知道"会让缺陷继续潜伏。

词表
----
``reason``、``lineage``、诊断的 ``kind`` 与审计事件的 ``event_type``
都是**词表成员**，不是自由字符串。它们集中定义在这里，由测试钉住 ——
"按状态值判定，不按字符串判定"是这套框架的契约。
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

from base_drift import DEFAULT_BASE_REF

__all__ = [
    "DEFAULT_BASE_REF",
    "DIAGNOSIS_KINDS",
    "EVENT_LINEAGE_FOREIGN",
    "EVENT_LINEAGE_REPAIRED",
    "EVENT_LINEAGE_UNREPAIRABLE",
    "EVENT_WORKSPACE_REBUILT",
    "GitUnavailableError",
    "LINEAGE_FOREIGN",
    "LINEAGE_STATUSES",
    "LINEAGE_UNVERIFIED",
    "LINEAGE_VERIFIED",
    "LineageUnrepairableError",
    "REASON_GIT_UNAVAILABLE",
    "REASON_LEDGER_PREV_WRONG",
    "REASON_NO_SAME_LINEAGE_BASELINE",
    "REASON_UNRELATED_HISTORY",
    "REASON_UNKNOWN",
    "REASON_WORKTREE_ORIGIN_WRONG",
    "UnrelatedHistoryError",
    "backfill_lineage_status",
    "diagnose_lineage",
    "has_common_ancestor",
    "merge_base",
    "repair_lineage",
    "select_baseline",
]


# ---------------------------------------------------------------------------
# 词表
# ---------------------------------------------------------------------------

#: 账本里一个实例的**血统状态**。
#:
#: * ``verified`` —— 基线与本轮 HEAD **有**共同祖先，算过了。
#: * ``unverified`` —— 没算过（没有仓库可问、或没人问过）。
#: * ``foreign`` —— 算过了，**没有**共同祖先：这条记录来自另一条血统，
#:   保留作审计留痕，但**不得**再作为基线来源。
LINEAGE_VERIFIED = "verified"
LINEAGE_UNVERIFIED = "unverified"
LINEAGE_FOREIGN = "foreign"
LINEAGE_STATUSES: Tuple[str, ...] = (
    LINEAGE_VERIFIED,
    LINEAGE_UNVERIFIED,
    LINEAGE_FOREIGN,
)

#: 血统错误态的 ``reason``。
#:
#: * ``unrelated_history`` —— 两个 commit 没有共同祖先（算出来的）。
#: * ``no_same_lineage_baseline`` —— 一个同血统的基线都找不到。
#:
#: 这两个**不是**"git_unavailable"：git 问不出来是另一回事，见
#: :class:`GitUnavailableError`。
REASON_UNRELATED_HISTORY = "unrelated_history"
REASON_NO_SAME_LINEAGE_BASELINE = "no_same_lineage_baseline"

#: 诊断的 ``kind``：两种故障形态，加上两种"说不出"。
REASON_LEDGER_PREV_WRONG = "ledger_prev_wrong"
REASON_WORKTREE_ORIGIN_WRONG = "worktree_origin_wrong"
REASON_GIT_UNAVAILABLE = "git_unavailable"
REASON_UNKNOWN = "unknown"

DIAGNOSIS_KINDS: Tuple[str, ...] = (
    REASON_LEDGER_PREV_WRONG,
    REASON_WORKTREE_ORIGIN_WRONG,
    REASON_GIT_UNAVAILABLE,
    REASON_UNKNOWN,
)

#: 审计事件的 ``event_type``。走既有的审计写入器，不新造通知通道。
EVENT_LINEAGE_FOREIGN = "round_scope_lineage_foreign"
EVENT_LINEAGE_REPAIRED = "round_scope_lineage_repaired"
EVENT_LINEAGE_UNREPAIRABLE = "round_scope_lineage_unrepairable"
#: worktree 被重建时的事件 —— 重建目前**没有**自动发生（搬树要搬提交、
#: 搬未提交改动、改 ``project_dir``），所以这一条还不会被写出来：工作区
#: 起点不对的轮次走的是 ``round_scope_lineage_unrepairable``（阻断并上报）。
EVENT_WORKSPACE_REBUILT = "workspace_lineage_rebuilt"

#: git 探测的超时（秒）。问 git 的代价必须封顶。
_GIT_TIMEOUT_SECONDS = 10


# ---------------------------------------------------------------------------
# 错误态
# ---------------------------------------------------------------------------


class GitUnavailableError(RuntimeError):
    """git 自己问不出来 —— 与"知道是错的"**不是**一回事。

    git 没装、命令超时、目录不是仓库、仓库坏了：这些是"不知道"。
    它们必须与 :class:`UnrelatedHistoryError` 分开 —— 把"不知道"报成
    "知道是错的"会把一次环境故障变成一次升级上报。
    """

    def __init__(
        self,
        message: str,
        *,
        repo_root: Optional[str] = None,
        command: Optional[Sequence[str]] = None,
    ) -> None:
        super().__init__(message)
        self.repo_root = repo_root
        self.command = tuple(command) if command else None


class UnrelatedHistoryError(RuntimeError):
    """两个 commit 没有共同祖先 —— **错误态**，不是"未知"。

    携带的每一个字段都是可复跑的证据：谁（``prev_head_sha``）、跟谁
    （``head_sha``）、在哪个仓库（``repo_root``）、对着哪个基线
    （``base_ref``），以及共同祖先是什么 —— 没有共同祖先时
    ``merge_base`` 明确写成 ``None``（"没有"），而不是省略这个字段
    （"没查"）。
    """

    def __init__(
        self,
        *,
        reason: str,
        prev_head_sha: Optional[str],
        head_sha: Optional[str],
        merge_base: Optional[str] = None,
        repo_root: Optional[str] = None,
        base_ref: str = DEFAULT_BASE_REF,
        detail: Optional[str] = None,
    ) -> None:
        super().__init__(
            f"{reason}: {prev_head_sha} and {head_sha} share no common "
            f"ancestor in {repo_root} (base {base_ref})"
        )
        self.reason = reason
        self.prev_head_sha = prev_head_sha
        self.head_sha = head_sha
        self.merge_base = merge_base
        self.repo_root = repo_root
        self.base_ref = base_ref
        self.detail = detail

    def evidence(self) -> Dict[str, Any]:
        """The fields a reader needs to reproduce the finding."""
        return {
            "reason": self.reason,
            "prev_head_sha": self.prev_head_sha,
            "head_sha": self.head_sha,
            "merge_base": self.merge_base,
            "repo_root": self.repo_root,
            "base_ref": self.base_ref,
            "detail": self.detail,
        }


class LineageUnrepairableError(RuntimeError):
    """血统断了，而且**修不好** —— 这一轮不得开始。

    带着一份"这一轮为什么没跑"的报告（``blocked_report``）与修复过程的
    记录（``repair``）。轮次编排器读它，把这一轮标成 BLOCKED 并上报。
    """

    def __init__(
        self,
        message: str,
        *,
        blocked_report: Optional[Dict[str, Any]] = None,
        repair: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.blocked_report = dict(blocked_report or {})
        self.repair = dict(repair or {})


# ---------------------------------------------------------------------------
# 问 git：血统
# ---------------------------------------------------------------------------


def _git(args: Sequence[str], cwd) -> Tuple[int, str, str]:
    """跑一条 git 命令，返回 ``(returncode, stdout, stderr)``。

    问不出来（git 没装、超时）抛 :class:`GitUnavailableError` —— 那是
    "不知道"，不是"没有"。
    """
    command = ["git", *args]
    try:
        proc = subprocess.run(
            command,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitUnavailableError(
            f"git could not be run in {cwd}: {exc}",
            repo_root=str(cwd),
            command=command,
        ) from exc
    return proc.returncode, proc.stdout, proc.stderr


def _commit_is_known(repo, sha: str) -> bool:
    """这个仓库认不认 ``sha`` 这个 commit。

    ``True`` / ``False`` 都是**事实**；git 自己坏了才抛
    :class:`GitUnavailableError`。
    """
    code, out, err = _git(
        ["rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"], repo,
    )
    if code == 0:
        return True
    if code == 1:
        return False
    raise GitUnavailableError(
        f"git could not resolve {sha} in {repo}: {err.strip()}",
        repo_root=str(repo),
        command=["rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"],
    )


def merge_base(repo, a: str, b: str) -> Optional[str]:
    """两个 commit 的共同祖先；没有共同祖先时是 ``None``。

    ``None`` 的含义是**"确知没有"**，不是"不知道"：要么 git 明说没有，
    要么其中一个 commit **根本不在这个仓库里** —— 一个别的仓库/别的历史
    的 commit，与这里的任何东西都不可能有共同祖先。

    :raises GitUnavailableError: git 自己问不出来（没装 / 超时 / 仓库坏）。
    """
    if not a or not b:
        return None
    if not _commit_is_known(repo, a) or not _commit_is_known(repo, b):
        return None
    code, out, err = _git(["merge-base", a, b], repo)
    if code == 0:
        sha = out.strip()
        return sha or None
    if code == 1:
        # git 的说法是"没有共同祖先"。
        return None
    raise GitUnavailableError(
        f"git could not compute the merge base of {a} and {b} in {repo}: "
        f"{err.strip()}",
        repo_root=str(repo),
        command=["merge-base", a, b],
    )


def has_common_ancestor(repo, a: str, b: str) -> bool:
    """两个 commit 是否有共同祖先。

    :raises GitUnavailableError: git 自己问不出来。
    """
    return merge_base(repo, a, b) is not None


def resolve_base_commit(repo, base_ref: str = DEFAULT_BASE_REF) -> str:
    """基线 ref 指向的 commit。

    基线 ref **不存在**（没有 fetch 过、ref 拼错）是"不知道"而不是
    "起点错了" —— 所以它抛 :class:`GitUnavailableError`，让诊断落在
    ``git_unavailable`` 上，而不是 ``worktree_origin_wrong``。
    """
    code, out, err = _git(
        ["rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"], repo,
    )
    if code == 0:
        sha = out.strip()
        if sha:
            return sha
    if code == 1:
        raise GitUnavailableError(
            f"the base ref {base_ref} is not in {repo}",
            repo_root=str(repo),
            command=["rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"],
        )
    raise GitUnavailableError(
        f"git could not resolve the base ref {base_ref} in {repo}: {err.strip()}",
        repo_root=str(repo),
        command=["rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}"],
    )


# ---------------------------------------------------------------------------
# 诊断
# ---------------------------------------------------------------------------


def diagnose_lineage(
    repo_root,
    prev: Optional[str],
    head: Optional[str],
    base_ref: str = DEFAULT_BASE_REF,
) -> Dict[str, Any]:
    """这次血统断裂是**哪一种**。

    判据是「**当前** HEAD 与 ``base_ref`` 有没有共同祖先」，**不是**
    「与 prev 的共同祖先」—— 后者正是变更集计算用的判据，它把"两个
    commit 互不相干"与"worktree 起点错了"混成同一件事。

    * ``ledger_prev_wrong`` —— HEAD 在基线的历史上 → worktree 本身是好的，
      账本里的基线记错了。
    * ``worktree_origin_wrong`` —— HEAD 与基线**没有**共同祖先 →
      worktree 起点就不对。
    * ``git_unavailable`` —— git 问不出来。**唯一**保留"未知"的地方。
    * ``unknown`` —— 什么都说不出来。
    """
    result: Dict[str, Any] = {
        "kind": REASON_UNKNOWN,
        "repo_root": str(repo_root) if repo_root is not None else None,
        "base_ref": base_ref,
        "prev_head_sha": prev,
        "head_sha": head,
        "merge_base": None,
    }
    try:
        base_commit = resolve_base_commit(repo_root, base_ref)
    except GitUnavailableError as exc:
        result["kind"] = REASON_GIT_UNAVAILABLE
        result["detail"] = str(exc)
        return result
    try:
        ancestor = merge_base(repo_root, head, base_commit)
    except GitUnavailableError as exc:
        result["kind"] = REASON_GIT_UNAVAILABLE
        result["detail"] = str(exc)
        return result
    result["merge_base"] = ancestor
    result["base_commit"] = base_commit
    result["kind"] = (
        REASON_WORKTREE_ORIGIN_WRONG
        if ancestor is None
        else REASON_LEDGER_PREV_WRONG
    )
    return result


# ---------------------------------------------------------------------------
# 基线选择
# ---------------------------------------------------------------------------


def select_baseline(
    candidates: Sequence[Tuple[Any, str]],
    current_head: str,
    ancestry: Mapping[Any, bool],
) -> Tuple[int, str]:
    """在候选里挑一个**同血统**的基线。

    ``candidates`` 是 ``(实例号, head_sha)`` 的序列；``ancestry`` 把实例号
    映到"这个候选的 commit 与 ``current_head`` 有没有共同祖先"（由调用方
    问 git —— 这个函数不问，所以它是纯的）。

    候选按**实例号降序**看：时间上最近的那个优先，但**只在同血统之内**
    最近。

    :raises UnrelatedHistoryError: ``reason=no_same_lineage_baseline`` ——
        一个合格的候选都没有时。**它不返回** ``None``：空答案在下游读成
        "基线未知 → 安全侧 → 全量重跑"，而那正是让这个缺陷潜伏下去的
        读法。基线选不出来是**错误态**，得有人看见。
    :raises GitUnavailableError: ``current_head`` 为空 —— 没有 HEAD 就
        说不出同不同血统。
    """
    if not current_head:
        raise GitUnavailableError(
            "the current HEAD is unknown, so the lineage cannot be checked"
        )
    ordered = sorted(
        ((int(instance), str(head)) for instance, head in candidates),
        key=lambda item: item[0],
        reverse=True,
    )
    for instance, head in ordered:
        if ancestry.get(instance):
            return instance, head
    raise UnrelatedHistoryError(
        reason=REASON_NO_SAME_LINEAGE_BASELINE,
        prev_head_sha=None,
        head_sha=current_head,
        merge_base=None,
        detail=(
            "no candidate baseline shares a common ancestor with the current "
            f"HEAD; candidates: {ordered!r}"
        ),
    )


def ancestry_map(
    repo,
    candidates: Sequence[Tuple[Any, str]],
    current_head: str,
) -> Dict[int, bool]:
    """候选 → 与 ``current_head`` 是否有共同祖先。

    git 问不出来时，该候选记 ``False``（**不**是同血统）：这不是"确认
    不同源"，但把它当成同血统更危险 —— 那会让一条异血统的基线重新被
    钉进账本。
    """
    out: Dict[int, bool] = {}
    for instance, head in candidates:
        try:
            out[int(instance)] = has_common_ancestor(repo, head, current_head)
        except GitUnavailableError:
            out[int(instance)] = False
    return out


# ---------------------------------------------------------------------------
# 自愈
# ---------------------------------------------------------------------------


def repair_lineage(
    repo_root,
    *,
    prev_head_sha: Optional[str] = None,
    head_sha: Optional[str] = None,
    plan_dir=None,
    instance: Optional[int] = None,
    base_ref: str = DEFAULT_BASE_REF,
    rebuild_worktree: Optional[Callable[[], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """把断了的血统接回去；接不回去就明说接不回去。

    两种形态，由 :func:`diagnose_lineage` 分开：

    * **账本记错了基线**（``ledger_prev_wrong``）：在账本自己的实例里
      重新找一个基线 —— 只接受与 ``head_sha`` 有共同祖先的那些，按实例号
      降序取最近的一个。旧基线**留在记录里**并标成 ``foreign``
      （审计留痕），从此不再作基线来源。
    * **worktree 起点错了**（``worktree_origin_wrong``）：要把树搬回基线
      之上。搬树是工作区层的活（重放提交、搬未提交改动、更新
      ``project_dir``），所以它由调用方给的 ``rebuild_worktree`` 做；没有
      它就**不假装修好了** —— 返回 ``repaired=False``，由调用方上报。

    返回的是一份**修复记录**：修没修、修了什么、依据是什么。它是审计
    事件的载荷，也是"修好了"这句话的证据 —— 修好了不能只是一句主张。
    """
    record: Dict[str, Any] = {
        "repaired": False,
        "kind": REASON_UNKNOWN,
        "repair": None,
        "old_prev_head_sha": prev_head_sha,
        "new_prev_head_sha": None,
        "instance": instance,
        "evidence": {},
    }
    diagnosis = diagnose_lineage(repo_root, prev_head_sha, head_sha, base_ref)
    record["kind"] = diagnosis.get("kind")
    record["evidence"] = dict(diagnosis)

    if diagnosis.get("kind") == REASON_WORKTREE_ORIGIN_WRONG:
        if rebuild_worktree is None:
            record["repair"] = "worktree_rebuild_required"
            record["detail"] = (
                "the worktree itself is not on the base's history; moving a "
                "tree is the workspace layer's job and no rebuild was "
                "supplied, so nothing was changed"
            )
            return record
        outcome = rebuild_worktree()
        record["repaired"] = bool(outcome.get("repaired"))
        record["repair"] = outcome.get("repair") or "worktree_rebuilt"
        record["evidence"].update(outcome.get("evidence") or {})
        return record

    if diagnosis.get("kind") != REASON_LEDGER_PREV_WRONG:
        record["repair"] = "no_repair_available"
        record["detail"] = (
            f"the lineage could not be diagnosed as a ledger mistake "
            f"(kind={diagnosis.get('kind')!r})"
        )
        return record

    if plan_dir is None or not head_sha:
        record["repair"] = "no_repair_available"
        record["detail"] = (
            "the ledger's baseline is wrong, but there is no ledger to look "
            "the right baseline up in"
        )
        return record

    from verification_round_scope import (  # noqa: PLC0415 — deferred on purpose
        load_round_instances,
        write_scope_document,
        read_scope_document,
    )

    instances = load_round_instances(plan_dir)
    candidates = [
        (known, str(rec.get("head_sha")))
        for known, rec in instances.items()
        if isinstance(rec, Mapping)
        and isinstance(rec.get("head_sha"), str)
        and rec.get("head_sha").strip()
        and (instance is None or int(known) < int(instance))
    ]
    ancestry = ancestry_map(repo_root, candidates, head_sha)
    try:
        found_instance, found_head = select_baseline(
            candidates, head_sha, ancestry,
        )
    except UnrelatedHistoryError as exc:
        record["repair"] = "no_same_lineage_baseline"
        record["detail"] = exc.detail
        return record

    document = read_scope_document(plan_dir)
    stored = document.get("instances")
    if not isinstance(stored, dict):
        stored = {}
        document["instances"] = stored

    # 旧基线所在的实例：标成 foreign（审计留痕），不再作基线来源。
    for known, rec in stored.items():
        if not isinstance(rec, dict):
            continue
        if str(rec.get("head_sha") or "").strip() == str(prev_head_sha or "").strip():
            rec["lineage"] = LINEAGE_FOREIGN

    target = str(int(instance)) if instance is not None else None
    if target is None or target not in stored:
        # 没有明确的目标实例就**不改账本**：写回去必须有明确的落点。
        record["repair"] = "no_same_lineage_baseline"
        record["detail"] = "no instance to write the recovered baseline back to"
        return record
    entry = stored[target]
    if not isinstance(entry, dict):
        entry = {}
        stored[target] = entry
    entry["prev_head_sha"] = found_head
    entry["lineage"] = LINEAGE_VERIFIED
    # 旧视图（按轮次号的镜像）跟着改，否则读旧文件的人看到的是改之前的
    # 那条记录。
    rounds = document.get("rounds")
    if isinstance(rounds, dict):
        for known, rec in stored.items():
            if not isinstance(rec, dict):
                continue
            number = rec.get("round")
            mirror = rounds.get(str(number))
            if isinstance(mirror, dict):
                rounds[str(number)] = dict(rec)
    write_scope_document(plan_dir, document)

    record["repaired"] = True
    record["repair"] = "recovered_same_lineage_baseline"
    record["new_prev_head_sha"] = found_head
    record["recovered_from_instance"] = int(found_instance)
    return record


# ---------------------------------------------------------------------------
# 存量账本
# ---------------------------------------------------------------------------


def backfill_lineage_status(plan_dir, repo_root) -> Dict[str, Any]:
    """把账本里与当前仓库不同血统的实例标成 ``foreign``。

    一个实例的 ``head_sha`` 与当前 ``repo_root`` 的 HEAD **没有**共同
    祖先，说明它测的是**另一条血统**（别的仓库，或别的历史）。它的记录
    **保留**（审计留痕是重点），但标成 ``foreign``，从此**不再**作基线
    来源。

    git 问不出来时**不动**账本：说不出来不等于判成了异血统。
    """
    from verification_round_scope import (  # noqa: PLC0415 — deferred on purpose
        load_round_instances,
        read_scope_document,
        write_scope_document,
    )

    summary: Dict[str, Any] = {
        "inspected": 0,
        "marked_foreign": [],
        "already_foreign": [],
        "repo_root": str(repo_root) if repo_root is not None else None,
        "git_unavailable": False,
    }
    instances = load_round_instances(plan_dir)
    if not instances:
        return summary

    head = current_head(repo_root)
    if not head:
        summary["git_unavailable"] = True
        return summary

    document = read_scope_document(plan_dir)
    stored = document.get("instances")
    if not isinstance(stored, dict):
        return summary

    changed = False
    for known, rec in sorted(stored.items(), key=lambda item: str(item[0])):
        if not isinstance(rec, dict):
            continue
        summary["inspected"] += 1
        rec_head = rec.get("head_sha")
        if not isinstance(rec_head, str) or not rec_head.strip():
            continue
        try:
            same = has_common_ancestor(repo_root, rec_head.strip(), head)
        except GitUnavailableError:
            summary["git_unavailable"] = True
            return summary
        if same:
            continue
        if rec.get("lineage") == LINEAGE_FOREIGN:
            summary["already_foreign"].append(int(known))
            continue
        rec["lineage"] = LINEAGE_FOREIGN
        summary["marked_foreign"].append(int(known))
        changed = True

    if changed:
        write_scope_document(plan_dir, document)
    return summary


def current_head(repo_root) -> Optional[str]:
    """``repo_root`` 的 HEAD；读不出来是 ``None``（"不知道"）。"""
    try:
        code, out, err = _git(["rev-parse", "HEAD"], repo_root)
    except GitUnavailableError:
        return None
    if code != 0:
        return None
    sha = out.strip()
    return sha or None
