"""收尾阶段的「合并后重验」：交付之前，核验交付的那棵树是不是被验证过的那棵。

这个模块回答两个问题，都只读盘上的文件：

1. **被验证过的那棵树是哪个提交？** —— 计划目录下的
   ``verification_round_scope.json``：它的 ``rounds`` 是一个**字典**（键是轮次
   号的字符串 ``"1"`` … ``"N"``），每一轮记着自己的 ``head_sha``。**最后一轮**
   的那个 sha 就是最近一次验证跑过的提交。读不到就记「未知」，不猜。
2. **重验要跑哪条入口？** —— ``verification_plan.json`` 里
   ``verification_method == "full_ci"`` 的那条 VP 声明的 ``ci_entry``。没有
   声明就**没有入口**（返回 ``None``）—— 收尾阶段因此**记下原因**，而不是
   自己找一条命令来跑。

真实数据的形状（在本机 139 份 ``verification_plan.json`` 上核对过）
----------------------------------------------------------------

* ``verification_round_scope.json`` 的 ``rounds`` **是字典**，不是列表 ——
  读成列表就永远读不到最后一轮。
* ``ci_entry`` 是一条**shell 命令行**，不是 argv：真实计划里 31 份含字面
  ``&&``、4 份首词是 ``source``（venv 激活）。所以 :func:`split_entry`
  把需要 shell 的入口交给 ``bash -c``，其余的照旧拆成 argv。
* 门禁入口的**预算**是 VP 自己声明的 ``ci_timeout_seconds``（验证轮读的是
  同一个键），不是 ``timeout_seconds``。

What this module does NOT do
----------------------------
它**不跑命令**。判断与执行的分工是现成的：收尾阶段唯一允许 spawn 的地方是
:mod:`postprocess.executor` 的 ``CommandRunner``，而**门禁入口不是收尾阶段
该跑的东西** —— 收尾阶段的白名单只有 ``git`` 与 ``gh``，跑整仓门禁是验证层
的活（验证收口合并基准之后会**重跑一整轮验证**，那一轮里就带着 ``full_ci``）。
所以这个模块给出的是**判据**（树变了没有）与**证据**（入口原文、拆好的
argv、预算），由 :mod:`postprocess.orchestrator` 按收尾阶段已有的失败语义
把它变成一次阻断。
"""

from __future__ import annotations

import json
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple


__all__ = [
    "CI_ENTRY_FIELD",
    "DEFAULT_CI_TIMEOUT_SECONDS",
    "FULL_CI_METHOD",
    "MACHINE_PLAN_FILENAME",
    "OUTCOME_CHANGED",
    "OUTCOME_UNCHANGED",
    "OUTCOME_UNKNOWN",
    "REVERIFY_ITEM_ID",
    "ROUND_SCOPE_FILENAME",
    "SKIPPED_NO_CI_ENTRY",
    "TREE_CHANGED_REASON",
    "TREE_UNCHANGED_REASON",
    "UNKNOWN_GIT_HEAD",
    "VERIFICATION_REPORT_FILENAME",
    "CiEntry",
    "ReverifyDecision",
    "decide_reverify",
    "load_ci_entry",
    "split_entry",
    "verification_git_head",
]


#: 收尾进度 / 收尾报告里那条重验条目的 id。
REVERIFY_ITEM_ID: str = "post-merge-reverify"

#: 机器计划的文件名 —— 计划目录下那一份 ``verification_plan.json``。
MACHINE_PLAN_FILENAME: str = "verification_plan.json"

#: 轮次作用域的文件名 —— 计划目录下那一份 ``verification_round_scope.json``。
ROUND_SCOPE_FILENAME: str = "verification_round_scope.json"

#: 验证报告的文件名 —— 计划目录下那一份 ``verification_report.json``。
VERIFICATION_REPORT_FILENAME: str = "verification_report.json"

#: 声明整仓门禁的验证方法。
FULL_CI_METHOD: str = "full_ci"

#: 门禁入口所在的字段名。
CI_ENTRY_FIELD: str = "ci_entry"

#: 门禁预算的缺省值（秒）。计划没有声明预算时用它 —— 与验证轮的缺省值一样。
DEFAULT_CI_TIMEOUT_SECONDS: int = 3600

#: 没有声明门禁入口时，写进证据里的那句话。
SKIPPED_NO_CI_ENTRY: str = "未声明 CI 入口，post-merge 重验跳过"

#: 验证头找不到时写下的那句话 —— 如实说「不知道」，不猜。
UNKNOWN_GIT_HEAD: str = "未知"

#: 树没变时写进证据里的那句话 —— **重验被跳过**的原因。
TREE_UNCHANGED_REASON: str = "无需重验（树未变）"

#: 树变了时写进证据里的那句话 —— 交付的树不是被验证过的那棵。
TREE_CHANGED_REASON: str = "树在验证之后变了：交付的树不是被验证过的那棵"

#: 判据的三个结论。
OUTCOME_UNCHANGED: str = "unchanged"
OUTCOME_CHANGED: str = "changed"
OUTCOME_UNKNOWN: str = "unknown"

#: 需要 shell 的入口里出现的算符 —— 出现任何一个，入口就不是一条 argv。
_SHELL_OPERATORS: Tuple[str, ...] = (
    "&&", "||", ";", "|", ">", "<", "(", ")", "`", "$(", "\n",
)

#: 以这两个词开头的入口要的是 shell 的内建（venv 激活）。
_SHELL_BUILTIN_PREFIXES: Tuple[str, ...] = ("source", ".")


@dataclass(frozen=True)
class CiEntry:
    """计划声明的那条门禁入口。

    Attributes:
        entry: 入口的原文（逐字，报告里引用的就是它）。
        argv: 入口拆成的 argv —— 需要 shell 时是 ``bash -c <入口>``。
        env: 入口开头那几个 ``VAR=value`` 读成的环境变量赋值（仅在不需要
            shell 时才拆；交给 shell 的入口由 shell 自己处理这些前缀）。
        timeout_seconds: 这条入口的预算（秒）。
        vp_id: 声明这条入口的验证点 id。
        vp: 那条验证点的**原文**（映射）—— 重验要按它声明的样子跑，
            所以整条留着，不重新拼一个。
    """

    entry: str
    argv: Tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: int = DEFAULT_CI_TIMEOUT_SECONDS
    vp_id: str = ""
    vp: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReverifyDecision:
    """「合并后重验」的判据。

    Attributes:
        outcome: :data:`OUTCOME_UNCHANGED` / :data:`OUTCOME_CHANGED` /
            :data:`OUTCOME_UNKNOWN`。
        verified_head: 被验证过的那个提交（「未知」时是
            :data:`UNKNOWN_GIT_HEAD`）。
        current_head: 当前的头。
        reason: 写进证据里的那句话。
        entry: 重验要跑的那条入口（没有声明时是 ``None``）。
    """

    outcome: str
    verified_head: str = UNKNOWN_GIT_HEAD
    current_head: str = ""
    reason: str = ""
    entry: Optional[CiEntry] = None

    @property
    def changed(self) -> bool:
        """树是不是变了 —— 只有这一个结论会让收尾阶段停下来。"""
        return self.outcome == OUTCOME_CHANGED

    @property
    def should_run(self) -> bool:
        """要不要跑这一次重验。

        只有「树没变」才不跑：「不同」要跑（「未知」也要跑 —— 无从判断
        不等于没事）。
        """
        return self.outcome != OUTCOME_UNCHANGED


def split_entry(text: str) -> Tuple[List[str], Dict[str, str]]:
    """把一条门禁入口拆成 argv 与环境变量赋值。

    真实计划里的入口是**一条 shell 命令行**，不是 argv：``bash
    scripts/grep_guard.sh && bash scripts/run_tests.sh``、``source
    venv1/bin/activate && python scripts/ci_local.py``、``CI=true bash
    scripts/run_tests.sh``。所以：

    * 入口**需要 shell**（含 :data:`_SHELL_OPERATORS` 里的算符，或以
      ``source`` / ``.`` 开头）→ argv 是 ``["bash", "-c", <入口原文>]``，
      环境变量为空：``&&`` 的短路、``source`` 的激活、``VAR=value`` 的前缀
      全都交给 shell 自己去解释 —— 拆成 argv 再执行，这些语义就没了。
    * 其余的入口照旧用 ``shlex`` 拆词，开头那几个 ``VAR=value`` 读成**环境
      变量赋值**（``CI=true bash scripts/run_tests.sh`` 是计划里最常见的
      写法），其余的词就是 argv。

    Args:
        text: 入口原文。

    Returns:
        ``(argv, env)``。入口为空时 argv 为空。
    """
    raw = str(text or "").strip()
    if not raw:
        return [], {}

    if _needs_shell(raw):
        return ["bash", "-c", raw], {}

    try:
        tokens = shlex.split(raw)
    except ValueError:
        # 引号不配对 —— 让它失败在运行的时候，而不是在这里猜。
        tokens = raw.split()

    env: Dict[str, str] = {}
    argv: List[str] = []
    for token in tokens:
        name, separator, value = token.partition("=")
        if separator and name and not name[0].isdigit() and "=" not in name:
            env[name] = value
            continue
        argv.append(token)
    return argv, env


def _needs_shell(raw: str) -> bool:
    """这条入口是不是只有 shell 才说得清。

    判据是**入口原文**里有没有 shell 的语义：链式算符、重定向、命令替换，
    或者开头就是要 shell 内建（``source`` / ``.``）。
    """
    if any(operator in raw for operator in _SHELL_OPERATORS):
        return True
    first = raw.split()[0] if raw.split() else ""
    return first in _SHELL_BUILTIN_PREFIXES


def load_ci_entry(plan_dir: Any) -> Optional[CiEntry]:
    """读计划声明的那条门禁入口。

    只认 ``verification_points`` 里 ``verification_method == "full_ci"``
    的那条 VP 的 ``ci_entry``；没有 full_ci 的 VP，或者它没有声明
    ``ci_entry``，都**没有入口**（返回 ``None``）。

    Args:
        plan_dir: 计划自己的目录。

    Returns:
        :class:`CiEntry`；没有声明入口时是 ``None``。
    """
    plan = _read_json(Path(plan_dir) / MACHINE_PLAN_FILENAME)
    if plan is None:
        return None
    points = plan.get("verification_points")
    if not isinstance(points, list):
        return None

    for point in points:
        if not isinstance(point, Mapping):
            continue
        if str(point.get("verification_method") or "").strip() != FULL_CI_METHOD:
            continue
        entry = str(point.get(CI_ENTRY_FIELD) or "").strip()
        if not entry:
            continue
        argv, env = split_entry(entry)
        if not argv:
            continue
        return CiEntry(
            entry=entry,
            argv=tuple(argv),
            env=dict(env),
            timeout_seconds=_timeout_of(point),
            vp_id=str(point.get("id") or ""),
            vp=dict(point),
        )
    return None


def _timeout_of(point: Mapping[str, Any]) -> int:
    """这条 VP 声明的预算（秒）。

    先看 ``ci_timeout_seconds`` —— **验证轮读的就是这个键**
    （见 ``verification_ci_runner._declared_ci_timeout``），再退回
    ``timeout_seconds``，都没有就用缺省值。
    """
    for key in ("ci_timeout_seconds", "timeout_seconds"):
        value = point.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            return seconds
    return DEFAULT_CI_TIMEOUT_SECONDS


def verification_git_head(plan_dir: Any) -> str:
    """最近一轮验证跑过的那个提交。

    主来源是 ``verification_round_scope.json``：它的 ``rounds`` 是一个
    **字典**（键是轮次号的字符串），**轮次号最大的那一项**的 ``head_sha``
    就是答案。读不到就往下退：

    * ``vp_artifacts/<vp_id>/ci_output.round-<n>.json`` 里记的 ``git_head``
      （验证轮留下的取证副本，取轮次号最大的那一份）；
    * ``verification_report.json`` 的旧形状（``evidence.verifier_source.git_head``）。

    **都读不到就如实记「未知」** —— 报告里一个假的 sha 比「未知」更糟。

    Args:
        plan_dir: 计划自己的目录。

    Returns:
        那个 sha，或者 :data:`UNKNOWN_GIT_HEAD`。
    """
    head = _head_from_round_scope(Path(plan_dir) / ROUND_SCOPE_FILENAME)
    if head:
        return head

    head = _head_from_artifacts(Path(plan_dir))
    if head:
        return head

    head = _head_from_report(Path(plan_dir) / VERIFICATION_REPORT_FILENAME)
    if head:
        return head

    return UNKNOWN_GIT_HEAD


def _head_from_round_scope(path: Path) -> str:
    """轮次作用域里**最后一轮**的 ``head_sha``。

    ``rounds`` 是字典：键是轮次号的字符串（``"1"`` … ``"N"``）。按轮次号
    取最大的那一项 —— 列表的位置**不是**轮次顺序的保证，字典的键才是。
    """
    document = _read_json(path)
    if document is None:
        return ""
    rounds = document.get("rounds")
    if not isinstance(rounds, Mapping):
        return ""
    best_number = -1
    best_head = ""
    for key, entry in rounds.items():
        if not isinstance(entry, Mapping):
            continue
        try:
            number = int(str(key))
        except (TypeError, ValueError):
            continue
        head = entry.get("head_sha")
        if not isinstance(head, str) or not head.strip():
            continue
        if number > best_number:
            best_number = number
            best_head = head.strip()
    return best_head


def _head_from_artifacts(plan_dir: Path) -> str:
    """取证副本里记的 ``git_head``（轮次号最大的那一份）。"""
    artifacts = plan_dir / "vp_artifacts"
    if not artifacts.is_dir():
        return ""
    best_number = -1
    best_head = ""
    try:
        candidates = sorted(artifacts.glob("*/ci_output.round-*.json"))
    except OSError:
        return ""
    for candidate in candidates:
        number = _round_number_of(candidate.name)
        if number < 0:
            continue
        document = _read_json(candidate)
        if document is None:
            continue
        head = document.get("git_head")
        if not isinstance(head, str) or not head.strip():
            continue
        if number > best_number:
            best_number = number
            best_head = head.strip()
    return best_head


def _round_number_of(filename: str) -> int:
    """``ci_output.round-<n>.json`` 里的那个 ``<n>``；读不出来是 ``-1``。"""
    marker = "ci_output.round-"
    if not filename.startswith(marker) or not filename.endswith(".json"):
        return -1
    middle = filename[len(marker):-len(".json")]
    try:
        return int(middle)
    except (TypeError, ValueError):
        return -1


def _head_from_report(path: Path) -> str:
    """验证报告的旧形状里的那个 sha（兼容历史计划）。"""
    report = _read_json(path)
    if report is None:
        return ""

    points = report.get("verification_points")
    if isinstance(points, list):
        for point in points:
            if not isinstance(point, Mapping):
                continue
            head = _head_in(point.get("evidence"))
            if head:
                return head

    head = _head_in(report.get("evidence"))
    if head:
        return head
    direct = report.get("git_head")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    return ""


def _head_in(evidence: Any) -> str:
    """证据里那个 ``verifier_source.git_head``。"""
    if not isinstance(evidence, Mapping):
        return ""
    source = evidence.get("verifier_source")
    if not isinstance(source, Mapping):
        return ""
    head = source.get("git_head")
    if isinstance(head, str) and head.strip():
        return head.strip()
    return ""


def decide_reverify(
    plan_dir: Any, current_head: str, *, head_before: str = "",
) -> ReverifyDecision:
    """「合并后重验」的判据：交付的那棵树是不是被验证过的那棵。

    两条判据，先看第一条：

    1. **合并改没改动那棵树** —— 合并条目跑之前的头（``head_before``）与
       跑之后的头（``current_head``）不是同一个 → 树变了。这条判据**不依赖
       计划目录里的任何文件**：合并真的改了树，这件事本身就是事实。
    2. **当前的头是不是被验证过的那个提交** —— 计划目录的
       ``verification_round_scope.json`` 里最后一轮的 ``head_sha``。

    结论有三种：

    * :data:`OUTCOME_UNCHANGED` —— 树没变（两个头是同一个提交）→
      **重验跳过**，证据里记「无需重验（树未变）」；
    * :data:`OUTCOME_CHANGED` —— 树变了 → **要重验**；
    * :data:`OUTCOME_UNKNOWN` —— 无从判断（不知道被验证过的头，或读不出
      当前的头）→ **也要重验**：无从判断不等于没事。

    Args:
        plan_dir: 计划自己的目录。
        current_head: 当前的头（``git rev-parse HEAD`` 的结果）；读不出来
            时是空串。
        head_before: 合并条目跑之前的头；空串表示「没量到」。

    Returns:
        :class:`ReverifyDecision`。
    """
    verified = verification_git_head(plan_dir)
    entry = load_ci_entry(plan_dir)
    current = str(current_head or "").strip()
    before = str(head_before or "").strip()

    if before and current and before != current:
        reason = (
            f"{TREE_CHANGED_REASON}：合并把头从 {before} 改成了 {current}"
        )
        return ReverifyDecision(
            outcome=OUTCOME_CHANGED,
            verified_head=verified,
            current_head=current,
            reason=_with_entry(reason, entry),
            entry=entry,
        )

    if verified == UNKNOWN_GIT_HEAD or not current:
        reason = (
            f"无从判断树是否变过：已验证头={verified}，当前头="
            f"{current or '读不出来'}；按「不知道就重验」的规矩要重验一次"
        )
        return ReverifyDecision(
            outcome=OUTCOME_UNKNOWN,
            verified_head=verified,
            current_head=current,
            reason=_with_entry(reason, entry),
            entry=entry,
        )

    if verified == current:
        return ReverifyDecision(
            outcome=OUTCOME_UNCHANGED,
            verified_head=verified,
            current_head=current,
            reason=f"{TREE_UNCHANGED_REASON}（{verified}）",
            entry=entry,
        )

    reason = (
        f"{TREE_CHANGED_REASON}：已验证头={verified}，当前头={current}"
    )
    return ReverifyDecision(
        outcome=OUTCOME_CHANGED,
        verified_head=verified,
        current_head=current,
        reason=_with_entry(reason, entry),
        entry=entry,
    )


def _with_entry(reason: str, entry: Optional[CiEntry]) -> str:
    """把「重验要跑哪条入口」补进那句话里。"""
    if entry is None:
        return f"{reason}；{SKIPPED_NO_CI_ENTRY}"
    return f"{reason}；重验入口={entry.entry}（预算 {entry.timeout_seconds}s）"


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    """读一个 JSON 文件；读不到就当它不在。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw
