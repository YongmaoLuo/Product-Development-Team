"""收尾阶段的统一命令入口：白名单、逐字审计与待批准分流。

What this module owns
---------------------
架构决策点 4 把「可执行什么、执行了什么、对谁执行」从一句 prompt 变成
结构性约束，本模块就是那个约束的代码形态：

* :class:`CommandRunner` —— **唯一入口**。所有 ``git`` / ``gh`` 调用都从
  这里出去，且只放行冻结要求书里**逐字**声明过的那一条 argv；
* :class:`CommandRejected` —— 拒绝。没被放行的命令在 **spawn 之前** 就被
  拒，所以「拒绝」不留进程、不碰网络、不留半截副作用；
* :class:`NeedsApproval` —— 转待批准。合入 main、破坏性操作、花钱三类
  不由执行器执行，只转成一条「请求批准」的待办，等人当场拍板。

执行器只产出**证据**与**审计**，不产出结论（架构决策点 2）：它交出
:class:`~postprocess.models.EvidenceRecord`（命令的退出码与两路输出）与
:class:`~postprocess.models.AuditRecord`（动作、argv 原文、目标），PASS
与 FAIL 是判定器的事。

Why the whitelist is the frozen book itself
-------------------------------------------
白名单不是一份写死的命令表，而是**冻结要求书本身**：条目 id → 声明的
argv。放行一条命令要同时过三道闸：

1. **二进制**在 ``{git, gh}`` 内 —— ``curl``、``rm``、``python`` 一律不
   放行，哪怕它已经写进了要求书；
2. **条目**是 ``external=true`` —— 不对外的条目不携带命令；
3. **argv 与冻结要求书逐字相等** —— 顺序、参数、一个字符的差别都算
   不相等。这三道闸都过、且 argv 本身属于三类「必须由人批准」的动作
   时，才轮到真正 spawn。

第三道闸是关键：它把「执行方临时拼一条相近的命令」变成结构性不可能。
执行方改一个参数、换一个顺序、或者干脆换一个条目 id，都不再是被放行
的命令，而是被拒的命令 —— 而且拒绝发生在 spawn 之前。

Why ``shell=False`` is not negotiable
-------------------------------------
命令以 argv 数组的形式传给进程，**永远不经 shell**。所以 ``;``、
``$(...)``、反引号只是 argv 里的几个字符，不会被展开成第二条命令 ——
这一点由 ``test_shell_metachars_not_expanded`` 用真实子进程钉住（哨兵
文件必须不存在）。

Why the three gated categories become a question, not a refusal
---------------------------------------------------------------
合入 main、破坏性操作、花钱三类**不是**「非法命令」，而是「合法的命令
需要一个人当场点头」。所以它们返回 :class:`NeedsApproval`（带着要问的
问题和 argv 原文），而不是抛 :class:`CommandRejected`：调用方据此把该
条目转成一条等待批准的待办，而不是把整轮收尾判成失败。

三类动作的识别是**保守**的：宁可多问一次，也不放过一次。识别不出来
的（比如「花钱」只能从 argv 里的字样去猜）走 :data:`MONEY_MARKERS` 这
张短表 —— 猜错的方向是「多问一次」，不是「少问一次」。

Why the zero-diff check is a guard, not a prompt
------------------------------------------------
A5 要求「写入必须改代码才能满足的判据」时收尾停下、该条 FAIL、
``git diff`` 为空。一句 prompt 说「不许改产品代码」不可判定 —— 所以
这条判据落在代码里：:func:`product_diff_guard` 是一个上下文管理器，
每个条目套着它跑；条目跑完之后它读一次工作区（``git status
--porcelain`` 加产品代码文件的哈希），发现越界改动就抛
:class:`ProductCodeModified`。抛异常的时机在条目**跑完之后**，所以
「是哪个条目越界」是确定的事实，不是推断。

守卫只**抛**不**判**：PASS/FAIL 是 :mod:`postprocess.judge` 的事。
守卫抛出来的那一条由编排器判 FAIL、停止收尾、通知人工 —— 它自己不
修复、不临时放宽判据。

守卫读工作区用的 ``git status`` / ``git ls-files`` 是**只读勘查**，
不是对外动作：它们不改任何东西、不碰网络、不留下副作用。白名单管的是
「对外做了什么」，只读勘查不在其列 —— 但它同样不经 shell、同样是 argv
数组。

What this module does NOT do
----------------------------
它不判定 PASS/FAIL（那是 :mod:`postprocess.judge` 的事）；不自己回答
待批准的问题（那是等待生命周期的事）。它也不吞掉 spawn 的失败：进程起
不来时那个 OSError 会照常往上抛，因为那是环境坏了，不是命令没被放行。
"""

from __future__ import annotations

import hashlib
import logging
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from postprocess.conflict_resolve import (
    abort_pending_merge as _abort_pending_merge,
    pending_merge as _pending_merge,
)
from postprocess.models import AuditRecord, EvidenceRecord
from postprocess.reverify import (
    CI_ENTRY_FIELD,
    FULL_CI_METHOD,
    SKIPPED_NO_CI_ENTRY,
)


#: 本模块的 logger —— 缺省产品代码路径的 warning、声明文件里写坏的行，
#: 都记在这里。
logger = logging.getLogger(__name__)


__all__ = [
    "ALLOWED_BINARIES",
    "ALIGNMENT_CHECK_COMMAND",
    "ALIGNMENT_FETCH_COMMAND",
    "DECLARED_SQUASH_COMMAND",
    "DECLARED_SQUASH_TARGET",
    "FINISHING_ARTIFACT_ROOT",
    "MONEY_MARKERS",
    "PRODUCT_CODE_PATHS",
    "PROTECTED_BRANCHES",
    "UPSTREAM_MERGE_COMMAND",
    "UPSTREAM_REFRESH_COMMAND",
    "CommandRejected",
    "CommandRunner",
    "NeedsApproval",
    "ProductCodeModified",
    "execute",
    "product_diff_guard",
    "product_guard_root",
]


#: 唯一允许被执行的二进制。写死的名字，不是路径 —— ``/usr/bin/git`` 也
#: 不放行，因为「这个路径上是什么」不归这条白名单管。
ALLOWED_BINARIES: Tuple[str, ...] = ("git", "gh")

#: 受保护分支：推送到它们等同于合入 main，必须由人当场批准。
PROTECTED_BRANCHES: Tuple[str, ...] = ("main", "master")

#: 「花钱」的字样标记。命中即转待批准 —— 猜错的方向是多问一次。
MONEY_MARKERS: Tuple[str, ...] = (
    "billing",
    "payment",
    "purchase",
    "checkout",
    "invoice",
    "subscription",
    "spend",
    "charge",
)

#: 强制类 git 选项。
_FORCE_FLAGS: Tuple[str, ...] = ("-f", "--force", "--force-with-lease")

#: 产品代码路径的**缺省值** —— 仓库根下的相对路径。
#:
#: 守卫对产品代码路径下的每一个文件做 sha256 比对：新增、改动、删除都算
#: 越界。这条判据同时覆盖**已跟踪**与**未跟踪**的文件（``ls-files -co
#: --exclude-standard`` 把未跟踪的也列出来），所以条目新写一个源码文件也
#: 抓得到 —— 不依赖 porcelain 报不报得出它。
#:
#: 这是**缺省值**，不是真相：每个项目的源码目录叫什么名字不一样，框架不
#: 可能全知道，也不该猜。真正生效的清单由项目自己声明 ——
#: ``<repo>/.pdt/product_paths``，见 :func:`declared_product_paths`。
#: 项目声明了就用项目的，没声明才退回这张表（并打一条 warning）。
#:
#: 刻意**不含** ``tests``：e2e 截图之类的产物落在 ``tests/screenshots/``
#: 下，含进去会把产物误判成产品代码。
#:
#: 刻意**不含** ``reports`` / ``docs`` / ``data`` / ``coverage`` / ``projects``：
#: 那些是产物与数据，不是产品代码。
PRODUCT_CODE_PATHS: Tuple[str, ...] = (
    "api",
    "app",
    "backend",
    "components",
    "domain",
    "frontend",
    "infrastructure",
    "models",
    "scripts",
    "services",
    "src",
)

#: 项目声明产品代码路径的**文件**（仓库相对路径）—— 放在项目已有的、被
#: gitignore 的 ``.pdt/`` 目录下面（``.pdt/evidence``、``.pdt/service-locks``
#: 就在那儿）。
PRODUCT_PATHS_FILE: str = ".pdt/product_paths"

#: 收尾产物的根目录 —— 计划目录 ``plans/{id}/`` 下的产物允许写。
FINISHING_ARTIFACT_ROOT: str = "plans"

#: 收尾要求书里声明的**上游合并**命令 —— 逐字匹配，不做宽判据。
#:
#: 这一条命令（``git merge origin/main``）按定义就会把上游的改动带进
#: 工作区，而上游的改动里有产品代码 —— 所以「产品代码零改动」对它没有
#: 意义：这不是条目改了产品代码，是条目把上游合进来了。
#:
#: 刻意**逐字匹配**：``git merge feature/x``、``git merge origin/main
#: --no-ff``、``git -c x=y merge origin/main`` 都不算 —— 那些不是
#: 「合上游主干的这一条」。
UPSTREAM_MERGE_COMMAND: Tuple[str, ...] = ("git", "merge", "origin/main")

#: 收尾要求书里声明的**上游刷新**命令 —— 逐字匹配，不做宽判据。
#:
#: 这一条命令（``git fetch origin``）是**只读**的：它只把远端引用刷新到
#: 本地，不推送、不开 PR、不改动任何工作区文件。重跑它不会重复任何对外
#: 动作 —— 这正是它与「已 passed 的条目一律不重跑」这条规则的区别所在。
#:
#: 它的意义在于时间：收尾阶段可能在中途被杀掉，几小时甚至几天之后才
#: resume。此时若不刷新，merge 条目用的就是**过期的** ``origin/main``，
#: 开出的 PR 对最新 main 是 CONFLICTING 的 —— 而 spec 里 merge 条目的
#: 语义正是「把最新 origin/main 合入，避免以过期基线开 PR」。
UPSTREAM_REFRESH_COMMAND: Tuple[str, ...] = ("git", "fetch", "origin")

#: 收尾要求书里声明的 **squash（压扁）** 命令前缀 —— 逐字匹配，不做宽判据。
#:
#: 这一条命令（``git reset --soft {target}``）按定义就会把分支上的改动
#: 放进暂存区：暂存区一变，``git status --porcelain`` 就报出一批新的条目
#: —— 那正是这条压扁条目**要做的事**，不是越界。紧随其后的 commit 条目
#: 提交它们。
#:
#: 刻意**逐字匹配**：``--mixed`` / ``--hard``、别的 target、多余参数都
#: 不算 —— 那些不是「把分支 diff 放进暂存区」的那一条。
DECLARED_SQUASH_COMMAND: Tuple[str, ...] = ("git", "reset", "--soft")

#: 声明的 squash 条目压扁到的基线 —— 与声明的上游合并同形（那条也只认
#: ``origin/main``）。别的基线不是「声明的那一条」。
DECLARED_SQUASH_TARGET: str = "origin/main"

#: 2026-12-01（基准对齐归验证，收尾只交付不合并）：收尾阶段**不再执行**
#: :data:`UPSTREAM_MERGE_COMMAND`。这一条命令改为一次**核验**：先 fetch
#: 上游，再用 git 自己的祖先判据问「上游是不是已经在我的历史里了」。
#:
#: 事故的形状是：验证在分支树 A 上全绿，收尾阶段才把上游合进来，交付的
#: 树 B 从来没有被验证过。所以合入上游这件事被搬到了**验证收口**（那里
#: 合完会重新验证），收尾阶段只负责核验「基准已经对齐」这一事实。
#:
#: 两条命令都只读：``fetch`` 只更新远端跟踪引用，``merge-base`` 只问祖先
#: 关系。它们都不动工作树，也不产生提交。
ALIGNMENT_FETCH_COMMAND: Tuple[str, ...] = ("git", "fetch", "origin")

#: 基准对齐的判据命令 —— 退出码 0 表示「``origin/main`` 已经是 ``HEAD``
#: 的祖先」，也就是上游的内容已经在被验证过的那棵树里了。
ALIGNMENT_CHECK_COMMAND: Tuple[str, ...] = (
    "git", "merge-base", "--is-ancestor", "origin/main", "HEAD",
)


class CommandRejected(Exception):
    """一条命令没有被放行。

    抛出它的地方都在 spawn **之前**，所以命令一次都没有跑过。调用方
    （编排器）据此停下这一轮，后续条目不再执行。

    Args:
        reason: 为什么被拒 —— 一句能指回条目与命令的话。
        item_id: 被拒的条目 id，知道了才知道该改哪一条。
        command: 被拒的 argv 原文（拿不到时是 ``None``）。
    """

    def __init__(
        self,
        reason: str,
        *,
        item_id: Optional[str] = None,
        command: Any = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.item_id = item_id
        self.command = list(command) if isinstance(command, (list, tuple)) else command


@dataclass(frozen=True)
class NeedsApproval:
    """一条需要人当场批准的动作。

    执行器**不执行**它，只把它转成一条待办：问句是要问人的那句话，
    argv 是人批准之后真正要跑的那条命令（逐字，不拼字符串）。

    Args:
        question: 问人的那句话。
        command: 待批准的 argv 原文。
    """

    question: str
    command: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ReverifyOutcome:
    """一次「合并后重验」跑出来的结果。

    Attributes:
        ran: 门禁**真的跑了没有**。没跑（计划没有声明 full_ci、runner
            加载不了、跑崩了）时是 ``False``。
        exit_code: 门禁的退出码 —— 没跑时是 0（没跑不是失败；但"跑崩了"
            是 1：那一次重验没有结论，交付不能当作有结论）。
        stdout: 门禁的输出（头）。
        stderr: 门禁的错流（头）。
        status: 门禁自己的结论（``PASSED`` / ``FAILED`` / ``INCONCLUSIVE``）。
        reason: 一句话 —— 这条结果说明了什么。
    """

    ran: bool
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    status: str = ""
    reason: str = ""

    @property
    def passed(self) -> bool:
        """这一次重验有没有给出「绿」的结论。"""
        return self.ran and self.exit_code == 0


class CommandRunner:
    """收尾阶段执行命令的唯一入口。

    Args:
        frozen_spec: 冻结的要求书 —— 白名单就从它的条目里长出来。可以是
            ``FrozenSpec``（条目在 ``.spec.items`` 上）、``Spec``（条目在
            ``.items`` 上）、一个 ``{"items": [...]}`` 映射，或条目序列。
        workspace: 命令的工作目录 —— 被执行的进程在哪个仓里跑。
        run: 实际跑进程的可调用对象，默认 :func:`subprocess.run`。注入它
            是为了让「命令一次都没跑过」这种断言可以被数出来。
        conflict_resolver: 上游合并冲突的解析器；``None`` 表示不自动解析
            （测试与不装配收尾的调用方）。只有命令逐字等于
            :data:`UPSTREAM_MERGE_COMMAND` 且真的留下了未合入路径时才会
            用到它。
    """

    def __init__(
        self,
        frozen_spec: Any,
        *,
        workspace: Any,
        run: Optional[Callable[..., Any]] = subprocess.run,
        conflict_resolver: Any = None,
    ) -> None:
        self.frozen_spec = frozen_spec
        self.workspace = Path(workspace)
        self._run = run if run is not None else subprocess.run
        self._declared: Dict[str, Any] = _index_declared(frozen_spec)
        self._conflict_resolver = conflict_resolver

    # -- 入口 ---------------------------------------------------------

    def run_item(
        self,
        item: Any,
        *,
        approved_command: Optional[Sequence[str]] = None,
    ) -> Union[Tuple[EvidenceRecord, AuditRecord], NeedsApproval]:
        """跑一个要求书条目，产出证据与审计。

        Args:
            item: 要求书条目（``SpecItem`` 或同形状的映射）。
            approved_command: 人已经批准的那条 argv。给了它，这条命令
                就不再是要问人的问题 —— 三道闸照过，然后直接 spawn。
                没给（或者给的是空的），命令仍旧走「要不要问人」那一问。

        Returns:
            ``(EvidenceRecord, AuditRecord)`` —— 命令跑了，产出证据与审计
            三元组；或者一个 :class:`NeedsApproval` —— 命令合法但需要人
            当场批准，执行器没有 spawn。

        Raises:
            CommandRejected: 命令没被放行（形状不对、二进制不在白名单、
                条目不对外、argv 与冻结要求书不逐字相等、条目根本没被
                声明、批准的命令与声明的那条不是逐字相等）。拒绝发生在
                spawn 之前。
        """
        item_id = _text_field(item, "id")
        command = _field(item, "command")
        external = bool(_field(item, "external", False))
        declared_target = _text_field(item, "target")

        argv = self._checked_argv(item_id, command, external)

        if argv is None:
            # 没有声明命令的条目：什么都不跑，证据里也没有退出码。
            evidence = EvidenceRecord(item_id=item_id, command=[])
            audit = AuditRecord(
                action=_text_field(item, "action"),
                command=[],
                target=declared_target or item_id,
            )
            return evidence, audit

        self._check_declared(item_id, argv)

        # 2026-12-01（基准对齐归验证，收尾只交付不合并）：声明的那一条
        # 上游合并**不再执行**。收尾阶段把「合入上游」这件事交给验证
        # 收口（那里合完会重新验证一遍），这里只**核验**基准是不是已经
        # 对齐 —— 上游的内容是不是已经在被验证过的那棵树里。
        #
        # 这条分支在放行之后、spawn 之前：``git merge origin/main`` 一个
        # 字符都没有跑过，所以工作树、HEAD 与提交历史都没有被它动过。
        if _is_upstream_merge(item):
            return self._base_alignment_evidence(item_id, declared_target)

        if approved_command:
            # 人已经批准了这条动作：不再问第二次，直接进 spawn。
            argv = self._approved_argv(item_id, argv, approved_command)
        else:
            approval = _approval_needed(argv)
            if approval is not None:
                return approval

        # 「这条上游合并是不是在替一次被杀掉的合并收尾」必须在命令跑之前
        # 问：命令跑完之后的 MERGE_HEAD 是它自己造成的，还是来之前就有，
        # 分不出来。来之前就有时不做自动解析 —— 那条命令压根没执行合并，
        # 解析它等于替上一次的运行把过期状态提交掉；残局交给 resume/重试轮
        # 的 abort 清理。
        already_merging = (
            self._conflict_resolver is not None
            and _is_upstream_merge(item)
            and _pending_merge(self._run, self.workspace)
        )

        completed = self._run(
            argv,
            cwd=str(self.workspace),
            shell=False,
            capture_output=True,
            text=True,
        )

        exit_code = _returncode(completed)
        stdout = _stream_text(completed, "stdout")
        stderr = _stream_text(completed, "stderr")

        # 声明的上游合并撞上真实内容冲突：按 brief 起范围受限的解析 agent，
        # 再用 git 自己的三条事实验收。只有三条都成立才把证据的退出码改成
        # 0（判 PASS 的依据）；否则保持非零，并已 abort 回合并前状态。
        if (
            exit_code not in (None, 0)
            and self._conflict_resolver is not None
            and _is_upstream_merge(item)
            and not already_merging
        ):
            try:
                resolution = self._conflict_resolver.resolve(
                    item=item,
                    workspace=self.workspace,
                    run=self._run,
                    exit_code=exit_code,
                )
            except Exception as exc:  # noqa: BLE001 — 解析器坏了也不能吞掉合并失败
                logger.exception(
                    "[postprocess] item=%s: merge conflict resolution crashed",
                    item_id,
                )
                resolution = None
                stderr = _append_line(
                    stderr,
                    f"[postprocess] merge conflict auto-resolution crashed: {exc}",
                )
            if resolution is not None:
                receipt = resolution.evidence_text()
                if receipt:
                    # 放在最前面：判据的摘录只取前 500 字，回执必须在
                    # 那里，而不是排在 git 的冲突输出后面被截掉。
                    stdout = _append_line(receipt, stdout)
                if resolution.resolved:
                    exit_code = 0

        evidence = EvidenceRecord(
            item_id=item_id,
            command=list(argv),
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
        )
        audit = AuditRecord(
            action=_action_of(argv),
            command=list(argv),
            target=_target_of(declared_target, argv, item_id),
        )
        return evidence, audit

    def _base_alignment_evidence(
        self, item_id: str, declared_target: str,
    ) -> Tuple[EvidenceRecord, AuditRecord]:
        """核验基准是否已经对齐 —— 收尾阶段不再合并上游。

        2026-12-01（基准对齐归验证，收尾只交付不合并）：这一条是要求书
        里那一条 ``git merge origin/main`` 的**替代**。它做两件只读的事：

        1. ``git fetch origin`` —— 让远端跟踪引用是最新的；
        2. ``git merge-base --is-ancestor origin/main HEAD`` —— 用 git 自己
           的祖先判据问「上游是不是已经在我的历史里了」。

        对齐了（退出码 0）→ 判 PASS：基准对齐这件事已经在**验证收口**
        完成，收尾阶段只是核验它没有被人改掉。
        没对齐 → 判 FAIL：分支落后上游，而**基准对齐属于验证收口**，
        收尾阶段不替它合 —— 请重跑验证。证据里写明落后/领先多少。

        fetch 失败 → 判 FAIL：核验不了对齐，就不能说对齐了。

        产出的证据里带着两个 sha（``HEAD`` 与 ``origin/main``），所以
        「对齐」这一条是可以被第三方复核的事实，而不是一句承诺。

        Returns:
            ``(EvidenceRecord, AuditRecord)`` —— 证据的退出码 0 表示对齐，
            非 0 表示没对齐或核验不了；审计三元组记的是**真的跑过**的
            那条核验命令，不是被取代的那条合并命令。
        """

        def _git(argv: Sequence[str]) -> Any:
            """跑一条只读的 git 命令（不经 shell，argv 数组）。"""
            return self._run(
                list(argv),
                cwd=str(self.workspace),
                shell=False,
                capture_output=True,
                text=True,
            )

        def _out(completed: Any) -> str:
            """一条命令的 stdout（去掉首尾空白）。"""
            return _stream_text(completed, "stdout").strip()

        fetch = _git(ALIGNMENT_FETCH_COMMAND)
        fetch_code = _returncode(fetch)
        fetch_err = _stream_text(fetch, "stderr") or _stream_text(
            fetch, "stdout"
        )

        check = _git(ALIGNMENT_CHECK_COMMAND)
        check_code = _returncode(check)

        head = _out(_git(["git", "rev-parse", "HEAD"]))
        base = _out(_git(["git", "rev-parse", "origin/main"]))
        behind, ahead = _base_divergence(
            _out(_git(["git", "rev-list", "--left-right", "--count",
                       "origin/main...HEAD"]))
        )

        if fetch_code != 0:
            # 核验不了对齐 —— 不能说对齐了，也不能替它合。
            exit_code = 1
            stdout = (
                "无法核验基准对齐：git fetch origin 失败；"
                "基准对齐属于验证收口，请重跑验证\n"
                f"HEAD={head}\n"
                f"origin/main={base}"
            )
            stderr = fetch_err
        elif check_code == 0:
            exit_code = 0
            stdout = (
                "基准对齐已在验证收口完成，收尾阶段不合并\n"
                f"HEAD={head}\n"
                f"origin/main={base}"
            )
            stderr = ""
        else:
            exit_code = 1
            stdout = (
                f"分支落后 origin/main（behind={behind}, ahead={ahead}）；"
                "基准对齐属于验证收口，请重跑验证\n"
                f"HEAD={head}\n"
                f"origin/main={base}"
            )
            stderr = _stream_text(check, "stderr")

        evidence = EvidenceRecord(
            item_id=item_id,
            command=list(ALIGNMENT_CHECK_COMMAND),
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
        )
        audit = AuditRecord(
            action="base-alignment-check",
            command=list(ALIGNMENT_CHECK_COMMAND),
            target=declared_target or item_id,
        )
        return evidence, audit

    def current_head(self) -> str:
        """当前的头 —— ``git rev-parse HEAD`` 的结果。

        **只读**：这条命令只问 git 一个问题，不碰工作树、不碰历史。

        「合并后重验」要的就是这个数：收尾阶段把上游合进来之后，树是不是
        还停在被验证过的那个提交上。问不出来（不是仓库、没有 commit、git
        不可用）时是**空串** —— 「不知道」是一个合法答案，调用方据此知道
        无从判断，而不是拿到一个假的 sha。

        Returns:
            那个 sha；问不出来时是 ``""``。
        """
        try:
            completed = self._run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(self.workspace),
                shell=False,
                capture_output=True,
                text=True,
            )
        except Exception as exc:  # noqa: BLE001 — 问不出来就是问不出来
            logger.warning(
                "[postprocess] workspace=%s: git rev-parse HEAD failed: %s",
                self.workspace,
                exc,
            )
            return ""
        if _returncode(completed) != 0:
            return ""
        return _stream_text(completed, "stdout").strip()

    def run_reverify(
        self,
        entry: Any,
        *,
        plan_dir: Any = None,
    ) -> "ReverifyOutcome":
        """跑一次「合并后重验」—— 整仓门禁（``full_ci``）。

        收尾阶段唯一 spawn 的地方是这里（:mod:`postprocess.executor`），所以
        这一跑也走这里。跑法与**验证轮一致**：同一条
        ``verification_ci_runner.run_ci_verification``、同一份契约
        （``<plan_dir>/ci_contract.json``）、同一套预算口径，判定只看退出码。

        入口是**一条 shell 命令行**（真实计划里有 ``&&`` 与 ``source``），而
        验证轮就是把它交给 shell 跑的（``run_bounded(entry, shell=True)``）——
        这里复用同一条路径，所以两条链路的语义逐字相同。

        没有入口（计划没有声明 ``full_ci``）→ **不跑**，返回一条「没跑」的
        结果，理由写清楚：没有声明就没有可跑的门禁，这不是错误。

        Args:
            entry: 计划声明的那条门禁入口（:class:`postprocess.reverify.CiEntry`）。
            plan_dir: 计划自己的目录（契约与机器计划住在它下面）。

        Returns:
            :class:`ReverifyOutcome` —— 跑了就是退出码与两段输出，没跑就是
            ``ran=False`` 与一句理由。
        """
        if entry is None:
            return ReverifyOutcome(
                ran=False,
                exit_code=0,
                stdout="",
                stderr="",
                reason=SKIPPED_NO_CI_ENTRY,
            )

        # The import lives here, not at module level: the finishing stage
        # must not drag the whole verification runner in just to be able to
        # start — and a broken verification subsystem must not keep the
        # finishing stage from running at all.
        try:
            from verification_ci_runner import (  # noqa: PLC0415
                STATUS_PASSED,
                run_ci_verification,
            )
        except Exception as exc:  # noqa: BLE001 — 跑不起来也要有说法
            logger.exception(
                "[postprocess] the verification CI runner could not be loaded",
            )
            return ReverifyOutcome(
                ran=False,
                exit_code=1,
                stdout="",
                stderr=f"{type(exc).__name__}: {exc}",
                reason=f"重验跑不起来：{type(exc).__name__}: {exc}",
            )

        vp = dict(getattr(entry, "vp", {}) or {})
        vp.setdefault("verification_method", FULL_CI_METHOD)
        vp.setdefault(CI_ENTRY_FIELD, str(getattr(entry, "entry", "") or ""))
        vp.setdefault("id", str(getattr(entry, "vp_id", "") or "full-ci"))

        project_dir = Path(self.workspace)
        try:
            result = run_ci_verification(
                vp,
                project_dir=project_dir,
                # No artifact directory: the gate's own artifact belongs to
                # the verification round, and this run must not overwrite
                # the evidence that round left behind.
                artifact_dir=None,
                plan_dir=Path(plan_dir) if plan_dir is not None else None,
            )
        except Exception as exc:  # noqa: BLE001 — 崩了也是一条失败结果
            logger.exception("[postprocess] the post-merge re-verify crashed")
            return ReverifyOutcome(
                ran=False,
                exit_code=1,
                stdout="",
                stderr=f"{type(exc).__name__}: {exc}",
                reason=f"重验崩了：{type(exc).__name__}: {exc}",
            )

        evidence = dict(getattr(result, "evidence", {}) or {})
        passed = str(getattr(result, "status", "") or "") == STATUS_PASSED
        raw_exit = evidence.get("exit_code")
        try:
            exit_code = int(raw_exit)
        except (TypeError, ValueError):
            exit_code = 0 if passed else 1
        if passed:
            exit_code = 0
        stdout = str(evidence.get("stdout_head") or evidence.get("stdout_tail") or "")
        stderr = str(evidence.get("stderr_head") or evidence.get("stderr_tail") or "")
        reasons = list(getattr(result, "reasons", []) or [])
        reason = (
            "重验通过"
            if passed
            else ("重验失败：" + ("; ".join(reasons) if reasons else "门禁未通过"))
        )
        return ReverifyOutcome(
            ran=True,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            status=str(getattr(result, "status", "") or ""),
            reason=reason,
        )

    def abort_pending_merge(self) -> Optional[EvidenceRecord]:
        """清掉上一次被杀留下的合并残局，产出一条审计证据。

        续跑与重试轮在跑任何条目之前调用它：git 在 ``MERGE_HEAD`` 存在时
        会拒绝同一条 merge，不先清掉的话续跑入口事实上是死的。没有残局
        时返回 ``None`` —— 那是正常答案，不是失败。

        Returns:
            一条证据记录（命令、退出码、abort 后的两项核验）；没有残局时
            是 ``None``。abort 自己抛异常也折成一条失败证据，不往上抛 ——
            残局清不掉这件事必须留在证据里，而不是变成一次崩溃。
        """
        try:
            return _abort_pending_merge(run=self._run, workspace=self.workspace)
        except Exception as exc:  # noqa: BLE001 — 失败要进证据，不许吞
            logger.exception(
                "[postprocess] workspace=%s: git merge --abort crashed",
                self.workspace,
            )
            return EvidenceRecord(
                item_id="",
                command=["git", "merge", "--abort"],
                exit_code=1,
                stderr=f"git merge --abort failed: {exc}",
            )

    def execute(
        self,
        item: Any,
        context: Any = None,
    ) -> Union[Tuple[EvidenceRecord, AuditRecord], NeedsApproval]:
        """跑一个条目 —— 委托 :meth:`run_item`。

        Args:
            item: 要求书条目。
            context: 调用上下文。本方法用不上它（工作目录与冻结要求书都
                已经在 ``self`` 上了），但保留这个形参是为了让
                ``execute(item, context)`` 这个调用形状成立。

        Returns:
            与 :meth:`run_item` 相同。
        """
        return self.run_item(item)

    # -- 三道闸 -------------------------------------------------------

    def _checked_argv(
        self,
        item_id: str,
        command: Any,
        external: bool,
    ) -> Optional[List[str]]:
        """过形状闸与二进制闸、外部闸。

        Args:
            item_id: 条目 id，用于拒绝消息。
            command: 条目声明的 command，形态未经检查。
            external: 条目是否对外。

        Returns:
            校验过的 argv；条目没有声明命令时是 ``None``。

        Raises:
            CommandRejected: 形态不对、二进制不在白名单，或不对外的条目
                携带了命令。
        """
        if isinstance(command, str):
            raise CommandRejected(
                "command 必须是 argv 列表（list[str]），不能是字符串",
                item_id=item_id,
                command=command,
            )
        if command is None:
            return None
        if not isinstance(command, (list, tuple)):
            raise CommandRejected(
                f"command 必须是 argv 列表（list[str]），得到 "
                f"{type(command).__name__}",
                item_id=item_id,
            )

        argv: List[str] = []
        for argument in command:
            if not isinstance(argument, str) or not argument:
                raise CommandRejected(
                    "command 的每一项必须是非空字符串",
                    item_id=item_id,
                    command=list(command),
                )
            argv.append(argument)

        if not argv:
            raise CommandRejected("command 不能为空", item_id=item_id)

        if argv[0] not in ALLOWED_BINARIES:
            raise CommandRejected(
                f"命令 {argv[0]!r} 不在白名单 {ALLOWED_BINARIES} 内",
                item_id=item_id,
                command=argv,
            )

        if not external:
            raise CommandRejected(
                "external=false 的条目不得携带 command",
                item_id=item_id,
                command=argv,
            )

        return argv

    def _check_declared(self, item_id: str, argv: List[str]) -> None:
        """过冻结要求书这一道闸：条目被声明过，且 argv 逐字相等。

        Args:
            item_id: 条目 id。
            argv: 待放行的 argv。

        Raises:
            CommandRejected: 条目没被声明、没声明命令，或 argv 与声明的
                那条不逐字相等（顺序或参数有差别都算）。
        """
        declared = self._declared.get(item_id)
        if declared is None:
            raise CommandRejected(
                f"条目 {item_id!r} 未在冻结要求书中声明",
                item_id=item_id,
                command=argv,
            )

        declared_command = _field(declared, "command")
        if not isinstance(declared_command, (list, tuple)):
            raise CommandRejected(
                f"冻结要求书条目 {item_id!r} 未声明 command",
                item_id=item_id,
                command=argv,
            )

        if list(declared_command) != argv:
            raise CommandRejected(
                f"条目 {item_id!r} 的 argv 与冻结要求书声明的命令不逐字相等",
                item_id=item_id,
                command=argv,
            )

    def _approved_argv(
        self,
        item_id: str,
        declared: List[str],
        approved: Sequence[str],
    ) -> List[str]:
        """人批准的那条 argv —— 与声明的那条逐字对过才放行。

        批准是**许可**，不是另一条命令：跑起来的仍然是冻结要求书声明的
        那一条 argv，逐字相等。批准里写了别的命令，就在 spawn 之前拒
        绝 —— 和任何一条没被声明的命令一样。

        Args:
            item_id: 条目 id。
            declared: 冻结要求书声明的那条 argv（已过前面几道闸）。
            approved: 人批准的那条 argv。

        Returns:
            批准的那条 argv —— 与声明的那条逐字相等时。

        Raises:
            CommandRejected: 批准的不是一条 argv 列表，或者它与声明的
                那条不逐字相等。
        """
        if isinstance(approved, str):
            raise CommandRejected(
                "批准的 command 必须是 argv 列表（list[str]），不能是字符串",
                item_id=item_id,
                command=approved,
            )

        argv = [str(part) for part in approved]
        if argv != declared:
            raise CommandRejected(
                f"条目 {item_id!r} 批准的命令与冻结要求书声明的命令不逐字相等",
                item_id=item_id,
                command=argv,
            )
        return argv


def execute(
    item: Any,
    context: Any = None,
) -> Union[Tuple[EvidenceRecord, AuditRecord], NeedsApproval]:
    """跑一个要求书条目 —— 委托给 ``context`` 里的 :class:`CommandRunner`。

    Args:
        item: 要求书条目。
        context: 装着 runner 的上下文 —— 可以是 runner 本身、``{"runner":
            runner}`` 这样的映射，或带 ``runner`` 属性的对象。

    Returns:
        与 :meth:`CommandRunner.run_item` 相同：``(EvidenceRecord,
        AuditRecord)`` 或一个 :class:`NeedsApproval`。

    Raises:
        TypeError: context 里没有 runner。
        CommandRejected: 命令没被放行。
    """
    return _runner_from_context(context).run_item(item)


def _runner_from_context(context: Any) -> "CommandRunner":
    """从上下文里找出 runner。

    Args:
        context: runner 本身、``{"runner": runner}`` 这样的映射，或带
            ``runner`` 属性的对象。

    Returns:
        上下文里的 :class:`CommandRunner`。

    Raises:
        TypeError: 上下文里没有 runner。
    """
    if isinstance(context, CommandRunner):
        return context

    if isinstance(context, Mapping):
        for key in ("runner", "command_runner"):
            candidate = context.get(key)
            if isinstance(candidate, CommandRunner):
                return candidate

    for attribute in ("runner", "command_runner"):
        candidate = getattr(context, attribute, None)
        if isinstance(candidate, CommandRunner):
            return candidate

    raise TypeError("execute 需要 context 里的 CommandRunner")


# ---------------------------------------------------------------------
# 三类必须由人批准的动作
# ---------------------------------------------------------------------


def _approval_needed(argv: Sequence[str]) -> Optional[NeedsApproval]:
    """这条命令是不是「必须由人当场批准」的那三类之一。

    Args:
        argv: 待放行的 argv。

    Returns:
        一个 :class:`NeedsApproval`，或者 ``None``（这条命令可以直接跑）。
    """
    if _merges_into_main(argv):
        return NeedsApproval(question="批准合入 main？", command=list(argv))
    if _is_destructive(argv):
        return NeedsApproval(question="批准执行破坏性操作？", command=list(argv))
    if _spends_money(argv):
        return NeedsApproval(question="批准执行付费操作？", command=list(argv))
    return None


def _merges_into_main(argv: Sequence[str]) -> bool:
    """这条命令是不是把改动合进 main。

    Args:
        argv: 待放行的 argv。

    Returns:
        ``True`` 表示它合入 main —— ``gh pr merge``，或把内容推进受保护
        分支的 ``git push``。
    """
    binary = argv[0]
    rest = list(argv[1:])

    if binary == "gh":
        return len(rest) >= 2 and rest[0] == "pr" and rest[1] == "merge"

    if binary == "git" and rest[:1] == ["push"]:
        return _pushes_into_protected(rest[1:])

    return False


def _pushes_into_protected(args: Sequence[str]) -> bool:
    """``git push`` 的目标是不是受保护分支。

    Args:
        args: ``git push`` 之后的参数。

    Returns:
        ``True`` 表示这条 push 的目标是 ``main`` / ``master``。
    """
    positional = [token for token in args if not token.startswith("-")]
    if len(positional) < 2:
        # 只有 remote，没有 refspec —— 推的是当前分支，推不到 main。
        return False

    for token in positional[1:]:
        destination = token.split(":", 1)[1] if ":" in token else token
        destination = destination.lstrip("+")
        if destination.startswith("refs/heads/"):
            destination = destination[len("refs/heads/") :]
        if destination in PROTECTED_BRANCHES:
            return True
    return False


def _is_destructive(argv: Sequence[str]) -> bool:
    """这条命令是不是破坏性操作。

    Args:
        argv: 待放行的 argv。

    Returns:
        ``True`` 表示它会丢东西 —— 强制推送、硬重置、清理工作区、删分支
        或删远端对象。
    """
    binary = argv[0]
    rest = list(argv[1:])
    subcommand = rest[0] if rest else ""

    if binary == "git":
        if subcommand == "push":
            return any(flag in rest for flag in _FORCE_FLAGS)
        if subcommand == "reset":
            return "--hard" in rest
        if subcommand == "clean":
            return any(flag in rest for flag in ("-f", "--force"))
        if subcommand == "branch":
            return "-D" in rest or (
                "--delete" in rest and any(flag in rest for flag in _FORCE_FLAGS)
            )
        if subcommand in ("checkout", "switch"):
            return any(flag in rest for flag in _FORCE_FLAGS)
        if subcommand == "update-ref":
            return "-d" in rest
        return False

    if binary == "gh":
        if subcommand in (
            "repo",
            "release",
            "secret",
            "gist",
            "label",
            "cache",
            "ruleset",
            "variable",
        ):
            return "delete" in rest
        if subcommand == "api":
            return _gh_api_deletes(rest)
        return False

    return False


def _gh_api_deletes(args: Sequence[str]) -> bool:
    """``gh api`` 这次调用是不是个删除。

    Args:
        args: ``gh api`` 之后的参数。

    Returns:
        ``True`` 表示请求方法是 DELETE。
    """
    for index, token in enumerate(args):
        if token in ("-X", "--method") and index + 1 < len(args):
            if args[index + 1].upper() == "DELETE":
                return True
    return False


def _spends_money(argv: Sequence[str]) -> bool:
    """这条命令是不是在花钱。

    Args:
        argv: 待放行的 argv。

    Returns:
        ``True`` 表示 argv 里出现了花钱的字样。只有 ``gh`` 会花钱，所以
        只在 ``gh`` 上看 —— git 命令不会。
    """
    if argv[0] != "gh":
        return False
    return any(
        marker in token.lower()
        for token in argv[1:]
        for marker in MONEY_MARKERS
    )


# ---------------------------------------------------------------------
# 读取冻结要求书
# ---------------------------------------------------------------------


def _index_declared(frozen_spec: Any) -> Dict[str, Any]:
    """把冻结要求书的条目按 id 索引起来。

    Args:
        frozen_spec: 冻结的要求书。

    Returns:
        ``{条目 id: 条目}``。

    Raises:
        TypeError: 读不出条目。
    """
    index: Dict[str, Any] = {}
    for declared in _declared_items(frozen_spec):
        item_id = _text_field(declared, "id")
        if item_id and item_id not in index:
            index[item_id] = declared
    return index


def _declared_items(frozen_spec: Any) -> List[Any]:
    """从冻结要求书里读出条目列表。

    Args:
        frozen_spec: 冻结的要求书 —— ``FrozenSpec``（条目在 ``.spec.items``
            上）、``Spec``（条目在 ``.items`` 上）、``{"items": [...]}``
            映射，或条目序列本身。

    Returns:
        条目列表。

    Raises:
        TypeError: 这个形状里读不出条目。
    """
    if isinstance(frozen_spec, Mapping):
        raw = frozen_spec.get("items")
        if raw is None:
            raise TypeError("冻结要求书缺少 items")
        return list(raw)

    if isinstance(frozen_spec, (list, tuple)):
        return list(frozen_spec)

    items = getattr(frozen_spec, "items", None)
    if items is not None and not callable(items):
        return list(items)

    inner = getattr(frozen_spec, "spec", None)
    if inner is not None:
        return _declared_items(inner)

    raise TypeError(
        f"无法从 {type(frozen_spec).__name__} 读出冻结要求书的条目"
    )


# ---------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------


def _field(item: Any, name: str, default: Any = None) -> Any:
    """读条目的一个字段 —— 映射与对象都认。"""
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _text_field(item: Any, name: str) -> str:
    """读条目的一个文本字段，缺失时是空串。"""
    value = _field(item, name)
    if value is None:
        return ""
    return str(value)


def _action_of(argv: Sequence[str]) -> str:
    """这条命令的动作 —— 审计三元组的第一项。

    Args:
        argv: 已放行的 argv。

    Returns:
        动作名：``git push`` 是 ``"push"``，``gh pr create`` 是
        ``"pr create"``。
    """
    binary = argv[0]
    rest = [token for token in argv[1:] if not token.startswith("-")]
    if binary == "git":
        return rest[0] if rest else "git"
    if binary == "gh":
        return " ".join(rest[:2]) if rest else "gh"
    return binary


def _target_of(declared_target: str, argv: Sequence[str], item_id: str) -> str:
    """这条命令的目标 —— 审计三元组的第三项。

    Args:
        declared_target: 条目声明的 target（没有时是空串）。
        argv: 已放行的 argv。
        item_id: 条目 id —— 最后的兜底，让目标总能指回条目。

    Returns:
        目标：条目声明的 target 优先，其次是 ``git push`` 的 remote，
        最后是条目 id。
    """
    if declared_target:
        return declared_target
    if len(argv) > 2 and argv[0] == "git" and argv[1] == "push":
        positional = [token for token in argv[2:] if not token.startswith("-")]
        if positional:
            return positional[0]
    return item_id


def _base_divergence(raw: str) -> Tuple[int, int]:
    """``git rev-list --left-right --count`` 的两个数：落后多少、领先多少。

    左边的数是「只在 ``origin/main`` 里、不在 ``HEAD`` 里」的提交数 ——
    也就是**落后**；右边是「只在 ``HEAD`` 里」的提交数 —— 也就是**领先**。

    读不出来时两个数都是 0：数字读不出来不是「没有落后」，但证据里
    写着的两个 0 是一句「读不出来」，而不是一句谎话 —— 而判 PASS/FAIL
    靠的是祖先判据，不是这两个数。
    """
    parts = str(raw or "").split()
    if len(parts) < 2:
        return 0, 0
    try:
        return int(parts[0]), int(parts[1])
    except (TypeError, ValueError):
        return 0, 0


def _returncode(completed: Any) -> Optional[int]:
    """完成结果的退出码 —— 拿不到时是 ``None``（这本身也是事实）。"""
    return getattr(completed, "returncode", None)


def _stream_text(completed: Any, name: str) -> str:
    """完成结果的一路输出 —— 拿不到时是空串。"""
    value = getattr(completed, name, None)
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _append_line(first: str, rest: str) -> str:
    """把一段文本接在另一段前面，中间只隔一个换行。"""
    if not rest:
        return first
    if not first:
        return rest
    return first.rstrip("\n") + "\n" + rest


# ---------------------------------------------------------------------
# 产品代码零改动校验
# ---------------------------------------------------------------------


class ProductCodeModified(Exception):
    """收尾阶段的产品代码被改了。

    抛出它的地方在条目**执行完毕之后**：条目跑了，守卫比对了它跑前跑后
    的工作区，发现产品代码被动过 —— 于是这一条判 FAIL、收尾停下、通知
    人工。守卫自己不修复、不临时放宽判据。

    Args:
        message: 一句话，指回条目与被碰到的文件。
        item_id: 越界的条目 id —— 知道了才知道该看哪一条。
        paths: 被碰到的路径（仓库相对路径，已排序去重）。
        diff: 越界的**原文证据** —— ``git status --porcelain`` 与
            ``git diff --stat`` 两条只读命令的输出，以及被碰到的路径。
            判据（``models.EvidenceRecord.git_diff``）拿到的就是它，
            所以报告里那一段是人可以自己复核的原文，不是摘要。
    """

    def __init__(
        self,
        message: str,
        *,
        item_id: Optional[str] = None,
        paths: Sequence[str] = (),
        diff: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.item_id = item_id
        self.paths: Tuple[str, ...] = tuple(paths)
        self.diff: str = diff


@dataclass(frozen=True)
class _WorkingTree:
    """一个时刻的工作区状态。

    Attributes:
        changed: **跑完那一刻**的 ``git status --porcelain`` 全量路径
            （含未跟踪文件）—— 它是当时工作区的整个快照，不区分哪一条
            是这次跑出来的、哪一条是跑之前就有的。判「本次越界」时要用
            跑之前的那一份作差集。
        hashes: 产品代码路径下每个文件的 sha256 —— 路径 → 摘要。
        tracked: ``git ls-files`` 报出的**已跟踪**路径 —— 未跟踪的产物不在
            里面，所以守卫不会把「跑的时候新出现的临时文件」算成越界
            （``plans/`` 下别的计划目录另有判据，见 :meth:`touched`）。
    """

    changed: Tuple[str, ...] = ()
    hashes: Mapping[str, str] = field(default_factory=dict)
    tracked: Tuple[str, ...] = ()

    @classmethod
    def capture(cls, root: Path) -> "_WorkingTree":
        """读一次工作区状态。

        Args:
            root: 仓库根目录。

        Returns:
            工作区状态：porcelain 报出的路径，加上产品代码文件的哈希，
            加上已跟踪路径的全量清单。

        Raises:
            RuntimeError: git 读不出来（不是仓库、或 git 本身坏了）。
        """
        changed = _porcelain_paths(
            _git_text(
                root,
                "status",
                "--porcelain",
                "-z",
                # 不加这个，git 把未跟踪的**目录**折成一行（``?? backend/``），
                # 报出来的就不是被碰的那个文件，而是一个笼统的目录名。
                "--untracked-files=all",
            )
        )
        hashes: Dict[str, str] = {}
        tracked = tuple(
            p for p in _git_text(root, "ls-files", "-z").split("\0") if p
        )
        listing = _git_text(
            root,
            "--literal-pathspecs",
            "ls-files",
            "-co",
            "--exclude-standard",
            "-z",
            "--",
            # 前缀列表不会为空（项目没声明就用缺省值），所以这里传出去的
            # pathspec 一定是非空的 —— 空 pathspec 会列出全仓。
            *product_paths(root),
        )
        for relative in listing.split("\0"):
            if not relative:
                continue
            path = root / relative
            if path.is_file():
                hashes[relative] = _sha256(path)
        return cls(changed=tuple(changed), hashes=hashes, tracked=tracked)

    def touched(
        self,
        before: "_WorkingTree",
        allowed: Sequence[str],
        *,
        skip_product_hashes: bool = False,
        skip_porcelain: bool = False,
    ) -> List[str]:
        """这段时间里被碰到的越界路径。

        两条判据合起来看：

        1. porcelain 里**本次跑出来的、落在允许范围之外的**路径 —— 越界。
           其中两条入选条件满足其一即可：

           a. 该路径**是已跟踪的** —— 已跟踪的文件不许被条目改动，不管它在
              产品代码路径之内还是之外；
           b. 该路径**在收尾产物根目录（``plans/``）之下、但不在本计划的
              目录之下** —— **别的计划的收尾产物目录不许被写，新建也不行**。

           跑之前就已经存在的改动不算本次越界，那是进入收尾阶段之前的状态，
           不是条目干的。其余的未跟踪新文件也不算越界（那是产物，不是产品
           代码）；产品代码路径下的新文件由下面的哈希判据抓。理由：守卫对
           「仓库被改了什么」负责，不对「仓库里多了个临时产物」负责 ——
           条目只对**自己跑的那段时间**负责。
        2. 产品代码文件的哈希变了、消失了或新出现了 —— 越界。「产品代码
           文件」= 落在**项目声明的**产品代码路径下的文件（项目在
           ``.pdt/product_paths`` 里声明；没声明就用缺省值，见
           :func:`product_paths`）。这一条同时覆盖 git 自己不报的情形：被
           ``assume-unchanged`` / ``skip-worktree`` 藏起来的文件，改了它
           ``git status`` 仍然是空的；以及条目**新写**的源码文件（未跟踪，
           但落在产品代码路径下）。

        Args:
            before: 条目跑之前的状态。
            allowed: 允许改动的路径前缀（收尾产物目录）。
            skip_product_hashes: 跳过第 2 条判据（产品代码路径下文件的
                sha256 比对）。只给「声明的上游合并」用：干净完成的
                ``git merge origin/main`` 会把上游的内容带进产品代码路径
                下的文件 —— 那是上游的改动，不是条目自己改的。
                **第 1 条判据（porcelain 越界路径）不受影响**：一次干净
                完成的合并不留 porcelain 改动；合并冲突未完成、或合并
                之后又手工改了文件，都会留下 porcelain 改动，照样判红。
            skip_porcelain: 跳过第 1 条判据（porcelain 越界路径）。只给
                「声明的 squash 条目」用：``git reset --soft {target}``
                按定义就是把分支上的 diff 放进暂存区，于是 porcelain 报出
                一批新的条目 —— 那是这条条目**要做的事**，不是越界；紧随
                其后的 commit 条目提交它们。
                **第 2 条判据（产品代码哈希）不受影响**：``reset --soft``
                不碰文件内容，哈希判据照旧能抓到真正的内容改动 ——
                内容越界仍然判红。

        Returns:
            越界路径，已排序去重；没有越界时是空列表。
        """
        before_changed = set(before.changed)
        tracked_any = set(before.tracked) | set(self.tracked)
        out_of_scope: List[str] = []
        if not skip_porcelain:
            out_of_scope = [
                path
                for path in self.changed
                if path not in before_changed
                and not _within(path, allowed)
                and (path in tracked_any or _protected_new_path(path, allowed))
            ]
        if skip_product_hashes:
            return sorted(set(out_of_scope))
        rewritten = [
            path
            for path, digest in self.hashes.items()
            if before.hashes.get(path) != digest
        ]
        vanished = [path for path in before.hashes if path not in self.hashes]
        return sorted(set(out_of_scope) | set(rewritten) | set(vanished))


@contextmanager
def product_diff_guard(
    item: Any,
    *,
    repo: Any = None,
    plan_id: Optional[str] = None,
) -> Iterator[None]:
    """守住一个条目：产品代码被动过，这一抛。

    用法::

        with product_diff_guard(item, repo=workspace):
            runner.run_item(item)

    守卫在条目跑完之后读一次工作区：``git status --porcelain`` 报出来的
    路径、以及产品代码路径下每个文件的 sha256。落在允许范围之外的改动
    —— 包括未跟踪文件 —— 就是越界，于是抛 :class:`ProductCodeModified`，
    编排器据此判该条 FAIL、停止收尾、通知人工。剩下的条目不再执行。

    **窄豁免**：条目若正是 ``git merge origin/main``（逐字匹配，见
    :data:`UPSTREAM_MERGE_COMMAND`），则跳过产品代码 sha256 那一判据 ——
    合入上游必然会改动产品代码路径下的文件，那是上游的改动。porcelain
    那一判据原样保留：冲突未完成的合并、合并之后的手工改动照样判红。

    **另一条窄豁免**：条目若正是「声明的 squash 条目」（``git reset
    --soft {target}``，逐字匹配，见 :func:`_is_declared_squash`），则跳过
    porcelain 那一判据 —— 这一条按定义就是把分支 diff 放进暂存区，
    porcelain 报出的那批条目正是它要做的事，产物由紧随其后的 commit
    条目提交。**产品代码哈希判据原样保留** —— ``reset --soft`` 不碰文件
    内容，哈希判据照旧能抓到真正的内容改动：内容越界仍然判红。

    Args:
        item: 要求书条目 —— 它的 id 进异常消息，指得回是哪一条越界。
        repo: 被校验的仓库；不给就是当前工作目录。
        plan_id: 收尾产物所在的计划 id —— ``plans/{plan_id}/`` 下的产物
            （进度、报告、要求书引用）允许写，其余改动一律越界。不给就
            什么都不允许写。

    Yields:
        ``None`` —— 守卫自己不产出东西，它只负责在条目跑完之后比对。

    Raises:
        ProductCodeModified: 条目跑完之后工作区里出现了越界改动。
        RuntimeError: 给的不是一个 git 仓库 —— 校验不了就不当没看见。
    """
    item_id = _text_field(item, "id")
    root = _repository_root(repo)
    allowed = _allowed_prefixes(plan_id)
    before = _WorkingTree.capture(root)
    # 「声明的上游合并」豁免第 2 条判据（产品代码哈希）。豁免**只**针对
    # 一次干净完成的 ``git merge origin/main``：它把上游的内容带进工作区，
    # 那是上游的改动，不是条目改的。第 1 条判据（porcelain 越界路径）
    # 原样保留 —— 合并冲突未完成、或者合并之后又手工改了文件，都会留下
    # porcelain 改动，照样判红。
    skip_product_hashes = _is_upstream_merge(item)
    # 「声明的 squash 条目」豁免第 1 条判据（porcelain 越界路径）。
    # ``git reset --soft {target}`` 按定义就是把分支上的 diff 放进暂存区 ——
    # porcelain 报出的那批条目正是这条条目要做的事，产物由紧随其后的
    # commit 条目提交。第 2 条判据（产品代码哈希）**原样保留** ——
    # ``reset --soft`` 不碰文件内容，哈希判据照旧能抓到真正的内容改动，
    # 内容越界仍然判红。
    skip_porcelain = _is_declared_squash(item)

    try:
        yield
    except BaseException as failure:
        # 条目自己失败时，它自己的异常更有信息量 —— 但产品代码被改过这
        # 一事实不能丢，所以两条一起报：守卫的异常从条目那个异常派生。
        _raise_if_modified(
            root,
            before,
            allowed,
            item_id,
            cause=failure,
            skip_product_hashes=skip_product_hashes,
            skip_porcelain=skip_porcelain,
        )
        raise

    _raise_if_modified(
        root,
        before,
        allowed,
        item_id,
        skip_product_hashes=skip_product_hashes,
        skip_porcelain=skip_porcelain,
    )


def _is_upstream_merge(item: Any) -> bool:
    """这一条是不是「声明的上游合并」。

    判据是**精确 argv 匹配** :data:`UPSTREAM_MERGE_COMMAND`
    （``["git", "merge", "origin/main"]``）—— 不是「命令里含 merge 字样」。
    含 merge 字样的命令多得很（``git merge feature/x``、
    ``git merge origin/main --no-ff``），那些不是「合上游主干的这一条」。

    条目的形状可以是 dataclass（``SpecItem``）也可以是映射 —— 两种都认。

    Args:
        item: 要求书条目。

    Returns:
        ``True`` 表示这一条就是那一条上游合并命令。
    """
    command = _field(item, "command")
    if command is None or isinstance(command, (str, bytes)):
        return False
    try:
        argv = tuple(str(token) for token in command)
    except TypeError:
        return False
    return argv == UPSTREAM_MERGE_COMMAND


def _is_merge_command(item: Any) -> bool:
    """这一条是不是一条「合并」命令（``git merge <某处>``）。

    与 :func:`_is_upstream_merge` 分开，因为两件事问的不是同一个问题：

    * ``_is_upstream_merge`` 决定的是「这条命令被**基准对齐核验**取代了」
      —— 只对 ``origin/main`` 成立（收尾阶段只交付不合并）。
    * 这一条问的是「**树有没有被合并改动过**」—— 合并的是哪个基线与它无关：
      要求书里写 ``git merge github/master`` 的那一条，同样会把上游的内容
      合进工作树，同样会让「被验证过的那棵树」不再是交付的那棵。

    判据是 argv 的形状：``git merge`` 之后至少有一个**不是选项**的词
    （``git merge --abort`` 没有 —— 它不合并任何东西）。

    Args:
        item: 要求书条目。

    Returns:
        ``True`` 表示这一条是一条合并命令。
    """
    command = _field(item, "command")
    if command is None or isinstance(command, (str, bytes)):
        return False
    try:
        argv = tuple(str(token) for token in command)
    except TypeError:
        return False
    if len(argv) < 3 or argv[0] != "git" or argv[1] != "merge":
        return False
    return any(not token.startswith("-") for token in argv[2:])


def _is_origin_refresh(item: Any) -> bool:
    """这一条是不是「声明的上游刷新」。

    判据是**精确 argv 匹配** :data:`UPSTREAM_REFRESH_COMMAND`
    （``["git", "fetch", "origin"]``）—— 与 :func:`_is_upstream_merge`
    同一种写法：不是「命令里含 fetch 字样」。

    这一条是**只读**的（只把远端引用刷新到本地），重跑它不会重复任何
    对外动作 —— 所以收尾阶段 resume 时它允许被重跑，而别的已 passed
    条目仍然不可。

    条目的形状可以是 dataclass（``SpecItem``）也可以是映射 —— 两种都认。

    Args:
        item: 要求书条目。

    Returns:
        ``True`` 表示这一条就是那一条上游刷新命令。
    """
    command = _field(item, "command")
    if command is None or isinstance(command, (str, bytes)):
        return False
    try:
        argv = tuple(str(token) for token in command)
    except TypeError:
        return False
    return argv == UPSTREAM_REFRESH_COMMAND


def _is_declared_squash(item: Any) -> bool:
    """这一条是不是「声明的 squash 条目」。

    判据是**精确 argv 匹配**：四段 ``("git", "reset", "--soft", target)``，
    且第四段逐字等于条目自己的 ``target``（``target`` 非空）。

    这一条按定义就是把分支上的 diff 放进暂存区 —— porcelain 报出的那批
    条目正是它要做的事，所以它豁免 porcelain 判据（见
    :meth:`_WorkingTree.touched`）；产品代码哈希判据照旧。

    只认这一种形状：``--mixed`` / ``--hard``、别的 target、多余参数一律
    不算 —— 那些不是「把分支 diff 放进暂存区」的那一条（``--hard`` 甚至
    会动文件内容，哈希判据得留着）。

    认的基线只有 :data:`DECLARED_SQUASH_TARGET` 一个 —— 与「声明的上游
    合并」同形（那条也只认 ``origin/main``）。别的基线不是「声明的那
    一条」，压扁到那儿的人得自己把话说清楚。

    条目的形状可以是 dataclass（``SpecItem``）也可以是映射 —— 两种都认。

    Args:
        item: 要求书条目。

    Returns:
        ``True`` 表示这一条就是那一条声明的 squash 命令。
    """
    command = _field(item, "command")
    if command is None or isinstance(command, (str, bytes)):
        return False
    try:
        argv = tuple(str(token) for token in command)
    except TypeError:
        return False
    target = _text_field(item, "target")
    if not target.strip():
        return False
    if target != DECLARED_SQUASH_TARGET:
        return False
    return argv == DECLARED_SQUASH_COMMAND + (target,)


def _raise_if_modified(
    root: Path,
    before: _WorkingTree,
    allowed: Sequence[str],
    item_id: str,
    cause: Optional[BaseException] = None,
    *,
    skip_product_hashes: bool = False,
    skip_porcelain: bool = False,
) -> None:
    """条目跑完之后，工作区被改了就抛。

    Args:
        root: 仓库根目录。
        before: 条目跑之前的工作区状态。
        allowed: 允许改动的路径前缀。
        item_id: 条目 id —— 进异常消息。
        cause: 条目自己的异常（有的话，守卫的异常从它派生）。
        skip_product_hashes: 跳过产品代码哈希判据 —— 只给声明的上游合并
            用，语义见 :meth:`_WorkingTree.touched`。
        skip_porcelain: 跳过 porcelain 判据 —— 只给声明的 squash 条目用，
            语义见 :meth:`_WorkingTree.touched`。

    Raises:
        ProductCodeModified: 出现了越界改动。
    """
    after = _WorkingTree.capture(root)
    touched = after.touched(
        before,
        allowed,
        skip_product_hashes=skip_product_hashes,
        skip_porcelain=skip_porcelain,
    )
    if not touched:
        return
    message = f"item {item_id!r} touched {', '.join(touched)}"
    diff = _diff_evidence(root, touched)
    if cause is None:
        raise ProductCodeModified(
            message, item_id=item_id, paths=tuple(touched), diff=diff
        )
    raise ProductCodeModified(
        message, item_id=item_id, paths=tuple(touched), diff=diff
    ) from cause


def _diff_evidence(root: Path, touched: Sequence[str]) -> str:
    """越界的**原文证据** —— 人可以自己复核的那一段。

    两条只读命令（``git status --porcelain`` 与 ``git diff --stat``）
    的输出**逐字**写进来，再加上被碰到的路径。写摘要而不是原文，
    等于让读者只能相信这个模块对越界的描述 —— 而 A5 要的是「git diff
    为空」这句话本身可核对。

    Args:
        root: 仓库根目录。
        touched: 被碰到的越界路径。

    Returns:
        证据原文；没有越界时是空串 —— 没被碰过就没有 diff 可展示。
    """
    if not touched:
        return ""
    status = _git_text_quiet(root, "status", "--porcelain")
    stat = _git_text_quiet(root, "diff", "--stat")
    return (
        "git status --porcelain:\n"
        f"{status.rstrip()}\n"
        "git diff --stat:\n"
        f"{stat.rstrip()}\n"
        f"touched: {', '.join(touched)}\n"
    )


def _git_text_quiet(root: Path, *args: str) -> str:
    """一条只读 git 命令的输出 —— 命令失败时是空串，不是异常。

    Args:
        root: 仓库根目录。
        args: git 的参数（不含 ``git`` 本身）。

    Returns:
        命令的标准输出；命令失败时是空串。
    """
    try:
        return _git_text(root, *args)
    except RuntimeError:
        return ""


def product_guard_root(repo: Any) -> Optional[Path]:
    """守卫要守的那个仓库根目录 —— 不在仓库里就是 ``None``。

    调用方（编排器）用它先问一句「这里有没有产品代码要守」：没有
    仓库就没有产品代码，守卫无从谈起，所以这里返回 ``None`` 而不是
    抛异常。守卫本身仍然只对**真的**仓库负责。

    Args:
        repo: 仓库里的任意目录；``None`` 表示当前工作目录。

    Returns:
        仓库根目录；``repo`` 不在 git 仓库里时是 ``None``。
    """
    try:
        return _repository_root(repo)
    except RuntimeError:
        return None


def _repository_root(repo: Any) -> Path:
    """被校验仓库的根目录。

    Args:
        repo: 仓库里的任意目录；``None`` 表示当前工作目录。

    Returns:
        仓库根目录。

    Raises:
        RuntimeError: 这里不是一个 git 仓库 —— 校验不了就不当没看见。
    """
    start = Path(repo) if repo is not None else Path.cwd()
    completed = subprocess.run(
        ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        shell=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"{start} 不在 git 仓库里 —— 无法校验产品代码零改动"
        )
    return Path(completed.stdout.strip())


def _allowed_prefixes(plan_id: Optional[str]) -> Tuple[str, ...]:
    """允许改动的路径前缀 —— 收尾产物目录。

    Args:
        plan_id: 计划 id；``None`` 表示没有允许范围。

    Returns:
        路径前缀元组；没有允许范围时是空元组。
    """
    if not plan_id:
        return ()
    return (f"{FINISHING_ARTIFACT_ROOT}/{plan_id}",)


def _within(path: str, allowed: Sequence[str]) -> bool:
    """这个路径落在允许范围之内吗。

    Args:
        path: 仓库相对路径。
        allowed: 允许的路径前缀。

    Returns:
        ``True`` 表示落在允许范围之内。
    """
    for prefix in allowed:
        normalized = prefix.rstrip("/")
        if path == normalized or path.startswith(normalized + "/"):
            return True
    return False


def declared_product_paths(repo: Path) -> Optional[Tuple[str, ...]]:
    """读**项目自己声明**的产品代码路径清单。

    位置：``<repo>/.pdt/product_paths`` —— ``.pdt/`` 是框架已有的、被
    gitignore 的项目级定制目录（``.pdt/evidence``、``.pdt/service-locks``
    就在那儿），清单放那儿最自然。

    为什么由项目声明：每个项目的源码目录名不一样，框架不可能全知道，也不
    该猜 —— 猜出来的清单要么漏掉真正的产品代码，要么把产物误判成产品代码。

    格式：纯文本，一行一个仓库相对路径前缀（``src`` 或 ``frontend/components``
    都行）；``#`` 开头是注释；空行忽略；行首行尾空白去掉。绝对路径、``..``、
    ``~`` 一律**跳过该行**并记一条 warning —— 一份写坏的文件不该让收尾阶段
    整个瘫掉。

    Args:
        repo: 仓库根目录。

    Returns:
        声明的路径前缀（元组，保持文件里的顺序）；文件不存在或解析后为空时
        返回 ``None`` —— 表示「没声明」。
    """
    declaration = Path(repo) / PRODUCT_PATHS_FILE
    try:
        text = declaration.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as error:
        logger.warning(
            "读不到 %s（%s），按缺省产品代码路径判定", declaration, error
        )
        return None

    paths: List[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = line.rstrip("/")
        if not line:
            continue
        if not _is_repo_relative_prefix(line):
            logger.warning(
                "%s 第 %d 行不是仓库相对路径前缀（%r），跳过",
                declaration,
                number,
                line,
            )
            continue
        if line not in paths:
            paths.append(line)
    if not paths:
        return None
    return tuple(paths)


def _is_repo_relative_prefix(line: str) -> bool:
    """这一行是不是一个仓库相对路径前缀。

    Args:
        line: 已经去掉空白的一行。

    Returns:
        ``True`` 表示它是仓库相对路径前缀；绝对路径、``..``、``~`` 一律
        ``False``。
    """
    if line.startswith("/") or line.startswith("~"):
        return False
    parts = line.split("/")
    return ".." not in parts and "~" not in parts


def product_paths(repo: Path) -> Tuple[str, ...]:
    """这个仓的产品代码路径 —— 项目声明的优先，否则用缺省值。

    项目在 ``<repo>/.pdt/product_paths`` 里声明了就用项目的（**覆盖**缺省
    值，不是并集 —— 项目最清楚自己的源码在哪）；没声明才退回
    :data:`PRODUCT_CODE_PATHS`，并打一条 warning，让运维知道该去建那个文件。

    Args:
        repo: 仓库根目录。

    Returns:
        仓库相对路径前缀元组；不会为空。
    """
    declared = declared_product_paths(repo)
    if declared:
        return declared
    logger.warning(
        "项目没有声明 %s（%s），按缺省产品代码路径 %s 判定；"
        "建议在该项目里创建这个文件，一行一个产品代码目录。",
        PRODUCT_PATHS_FILE,
        Path(repo) / PRODUCT_PATHS_FILE,
        list(PRODUCT_CODE_PATHS),
    )
    return PRODUCT_CODE_PATHS


def _protected_new_path(path: str, allowed: Sequence[str]) -> bool:
    """未跟踪也要拦的路径：收尾产物根目录下、但不在本计划的目录里。

    **别的计划的收尾产物目录不许被写** —— 新建也不行。收尾阶段只允许写
    ``plans/{本 plan}/``；写到别的计划目录里，不管那个文件是新建的还是
    改动已跟踪的，都是越界。

    Args:
        path: 仓库相对路径。
        allowed: 允许改动的路径前缀（本计划的收尾产物目录）。

    Returns:
        ``True`` 表示这个路径落在收尾产物根目录下、但不在允许范围之内。
    """
    root = FINISHING_ARTIFACT_ROOT.rstrip("/")
    return _within(path, (root,)) and not _within(path, allowed)


def _porcelain_paths(text: str) -> List[str]:
    """``git status --porcelain -z`` 的输出 → 路径清单。

    ``-z`` 让 git 不做路径引用，所以这里切出来的就是仓库相对路径。
    重命名与复制会占两个字段：先是新路径，紧跟着原路径 —— 两个都算被
    碰过。

    Args:
        text: porcelain 的原始输出。

    Returns:
        路径清单。
    """
    fields = [field for field in text.split("\0") if field]
    paths: List[str] = []
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if len(field) < 4:
            continue
        status = field[:2]
        paths.append(field[3:])
        if "R" in status or "C" in status:
            if index < len(fields):
                paths.append(fields[index])
                index += 1
    return paths


def _git_text(root: Path, *args: str) -> str:
    """在仓库里跑一条只读的 git 命令，返回它的标准输出。

    Args:
        root: 仓库根目录。
        args: git 的参数（不含 ``git`` 本身）。

    Returns:
        命令的标准输出。

    Raises:
        RuntimeError: 命令失败了。
    """
    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        shell=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"git {' '.join(args)} 失败：{completed.stderr.strip()}"
        )
    return completed.stdout


def _sha256(path: Path) -> str:
    """一个文件的 sha256。

    Args:
        path: 文件路径。

    Returns:
        十六进制摘要。
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()
