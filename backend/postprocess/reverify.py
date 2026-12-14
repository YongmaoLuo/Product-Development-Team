"""收尾阶段的 post-merge 重验：合并之后，把交付的那棵树再验一遍。

事故背景
--------
验证轮在分支树 A 上跑 ``full_ci`` 全绿；收尾阶段 ``git merge origin/main``
之后交付树变成 B，而 B 上仓库自己的静态门禁 9 条红 —— 框架在合并后、
push 前**没有任何一步重验**，把一棵从未验证过的树推了出去并开了 PR。

这个模块回答两个问题，都只读盘上的文件：

1. **门禁入口是什么？** —— 计划目录下的 ``verification_plan.json`` 里，
   ``verification_points`` 中 ``verification_method == "full_ci"`` 的那条
   VP 声明的 ``ci_entry``（示例值 ``"bash scripts/ci_gate.sh"``）。没有
   声明就**跳过**，并在收尾报告里如实记下「未声明 CI 入口，post-merge
   重验跳过」。
2. **验证头是哪个提交？** —— ``plans/<id>/verification_report.json`` 里
   记着的验证 git_head（``evidence.verifier_source.git_head``，或等价
   字段）。找不到就记「未知」，不猜。

What this module does NOT do
----------------------------
它**不跑命令**：入口的 argv 是给 :mod:`postprocess.executor` 的
（唯一入口），这里只把声明读出来、拆成 argv。也不判定 PASS/FAIL ——
那是 :mod:`postprocess.judge` 的事。

为什么入口不经 shell
--------------------
门禁入口在验证轮里是**一条 shell 命令行**，但收尾阶段不经 shell：
``shlex`` 把它拆成 argv 数组，子进程拿到的就是这些字面量。开头的
``VAR=value`` 形式（``CI=true bash scripts/run_tests.sh``）被读成**环境
变量赋值**而不是命令 —— 没有 shell，就没有 shell 的展开。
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
    "REVERIFY_ITEM_ID",
    "SKIPPED_NO_CI_ENTRY",
    "UNKNOWN_GIT_HEAD",
    "VERIFICATION_REPORT_FILENAME",
    "CiEntry",
    "load_ci_entry",
    "split_entry",
    "verification_git_head",
]


#: 收尾进度 / 收尾报告里那条重验条目的 id。
REVERIFY_ITEM_ID: str = "post-merge-reverify"

#: 机器计划的文件名 —— 计划目录下那一份 ``verification_plan.json``。
MACHINE_PLAN_FILENAME: str = "verification_plan.json"

#: 验证报告的文件名 —— 计划目录下那一份 ``verification_report.json``。
VERIFICATION_REPORT_FILENAME: str = "verification_report.json"

#: 声明整仓门禁的验证方法。
FULL_CI_METHOD: str = "full_ci"

#: 门禁入口所在的字段名。
CI_ENTRY_FIELD: str = "ci_entry"

#: 门禁预算的缺省值（秒）。计划没有声明预算时用它。
DEFAULT_CI_TIMEOUT_SECONDS: int = 3600

#: 没有声明门禁入口时，写进收尾报告的那句话。
SKIPPED_NO_CI_ENTRY: str = "未声明 CI 入口，post-merge 重验跳过"

#: 验证头找不到时，写进收尾报告的那句话 —— 如实说「不知道」，不猜。
UNKNOWN_GIT_HEAD: str = "未知"


@dataclass(frozen=True)
class CiEntry:
    """计划声明的那条门禁入口。

    Attributes:
        entry: 入口的原文（逐字，报告里引用的就是它）。
        argv: 入口拆成的 argv —— 不经 shell。
        env: 入口开头那几个 ``VAR=value`` 读成的环境变量赋值。
        timeout_seconds: 这条入口的预算（秒）。
    """

    entry: str
    argv: Tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_seconds: int = DEFAULT_CI_TIMEOUT_SECONDS


def split_entry(text: str) -> Tuple[List[str], Dict[str, str]]:
    """把一条门禁入口拆成 argv 与环境变量赋值。

    刻意**不经 shell**：``shlex`` 只做词法拆分，``;`` / ``&&`` / ``$(...)``
    留在字面量里，不会展开成第二条命令。开头那几个 ``VAR=value`` 形式的
    词被读成**环境变量赋值**（``CI=true bash scripts/run_tests.sh`` 是
    计划里最常见的写法），其余的词就是 argv。

    Args:
        text: 入口原文。

    Returns:
        ``(argv, env)``。入口为空时 argv 为空。
    """
    raw = str(text or "").strip()
    if not raw:
        return [], {}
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


def load_ci_entry(plan_dir: Any) -> Optional[CiEntry]:
    """读计划声明的那条门禁入口。

    只认 ``verification_points`` 里 ``verification_method == "full_ci"``
    的那条 VP 的 ``ci_entry``；没有 full_ci 的 VP，或者它没有声明
    ``ci_entry``，都**没有入口**（返回 ``None``）—— 收尾阶段因此**跳过**
    重验，而不是自己找一条命令来跑。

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
        )
    return None


def _timeout_of(point: Mapping[str, Any]) -> int:
    """这条 VP 声明的预算（秒）。

    先看 ``timeout_seconds``（VP 自己的预算），再看
    ``ci_timeout_seconds``（整仓门禁那条预算），都没有就用缺省值。
    计划里写了多小的预算都按它自己的来 —— 计划改不了的时候，框架
    也不替它猜。
    """
    for key in ("timeout_seconds", "ci_timeout_seconds"):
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
    """验证报告里记着的那个验证 git_head。

    找的是 ``evidence.verifier_source.git_head``（验证轮的判定器自己
    写下的出处），找不到就找等价的顶层 ``git_head``。**都找不到就如实
    记「未知」** —— 报告里一个假的 sha 比「未知」更糟。

    Args:
        plan_dir: 计划自己的目录。

    Returns:
        那个 sha，或者 :data:`UNKNOWN_GIT_HEAD`。
    """
    report = _read_json(Path(plan_dir) / VERIFICATION_REPORT_FILENAME)
    if report is None:
        return UNKNOWN_GIT_HEAD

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
    return UNKNOWN_GIT_HEAD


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


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    """读一个 JSON 文件；读不到就当它不在。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw
