"""轮次作用域：本轮能不能复用上一轮 verdict 的纯函数判定。

为什么要有这个模块
------------------
验证点（VP）的 verdict 是一次复核的**结论**：它对"被复核的那份代码"负责，
不对"某一次运行"负责。历史实现把 verdict 存成一个不带轮次的列表，执行器按
``vp_id`` 去查 —— 于是上一轮 PASSED 的验证点在这一轮被当成"已经跑过"而直接
跳过：实测 27 个 VP 只跑了 7 个，却报出 27 条结果。

复用不是不能做，但**必须说得出凭什么**。本模块把"凭什么"写成三条可判定的
条件（:func:`may_reuse`），让执行器与编排器引用同一份口径：

1. 上一轮该 VP 的状态是 ``PASSED``；
2. 该 VP 有一份非空的范围（声明的 ``covers_paths`` ∪ 证据里引用到的路径）；
3. 本轮变更集与那个范围**不相交**。

三条全真才允许复用；任何一条为假 → 本轮真跑。默认是"真跑" —— 复用是例外，
例外必须能被这三条复核出来。

没有"共享面"
------------
2027-01-02 起，"改了这个文件就全量重跑"这条一刀切被**删掉**了：某个验证点
判的东西与 ``prompts.py`` 无关，那它就**不是**共享面的一部分 —— "共享面"是
范围之外另加的一层，与范围口径分叉（判据有两套，答案就可能有两套）。

判据只剩**一份**：改到的文件落在谁的范围内，谁的结论就失效；落在谁的范围之
外，谁的结论就还有效。范围 = 声明的 ``covers_paths`` ∪ 证据里引用到的路径
（见 :func:`evidence_paths`）。

范围从哪来
----------
``covers_paths`` 是 VP 自己的属性，由它对应任务的 ``files_to_modify`` 派生
（见 :func:`covers_paths_for_files`），不允许模型自由发明路径 —— 否则"范围"
就成了模型说了算的事，复用判据随之失效。没有范围的 VP 每轮重跑。

范围可以是**目录**
-----------------

2026-12-28 起范围一度只接受**具体文件**：目录条目被判非法（读侧拒复用、
生成端抛 :class:`~verification_agent.CoversPathsContractError`）。那条一刀切
把**整个目录**当成一条范围，于是"这条验证点只管目录里的一个文件"这件事说
不清 —— 范围永远比实际大。

2027-01-02 改口径：**目录是合法范围**。目录按前缀语义参与相交判定（它自己
+ 它下面的一切，见 :func:`_prefix_covers`），并且**能被缩小**：

* :func:`narrow_covers_paths` —— 验证点自己的文本（``expected_result`` /
  ``title`` / ``description`` / ``evidence`` / ``reasons``）里**点名了**这个
  目录下的哪些具体文件，就用那些文件替换这条目录范围；点不出具体文件 →
  它确实覆盖整个目录，目录条目**原样保留**。

缩小的方向是**保守**的：点不出就保留目录（范围大一点，只是多跑几条）；点出
了就收窄（范围准一点，才敢复用）。

缺范围时读得出原因
------------------
"没复用"这句话本身说不清是**作者没声明范围**还是**改到了它负责的那一片**。
:func:`covers_missing_reason` 把前者单独答出来（:data:`COVERS_MISSING_REASON`
= ``covers_missing``），执行器与日志据此把它暴露成计划缺陷，而不是让它混进
"每轮重跑"里一起消失。

范围的第三种形态：指向**树内不存在**的路径
------------------------------------------
范围不空、形状也认得出来，但它指向的路径在项目树里不存在 —— 这样的范围
永远匹配不上任何变更路径，等于"没有范围"，只是**看起来像**声明过。给了
项目根（``project_root``）时，:func:`may_reuse` 与
:func:`covers_missing_reason` 都把它读成"没有可用的范围"（原因
``covers_missing:path_not_found:<path>``），复用因此被拒。没有项目根就
答不了这个问题 → 不做存在性判定（内核不替调用方猜树长什么样）。

本仓库没有独立的 migrations 目录：DDL 在 ``backend/state_machine/db/``，
已经被 ``backend/state_machine/`` 这条前缀覆盖。不要凭想象往清单里加路径。

这个模块有两半。

**判定内核**（:func:`may_reuse` 等）是纯函数：不读环境变量、不发网络请求、
不调模型、不读文件、不看时钟。它被执行器（编排层）与编排器同时引用，所以
两侧的口径必然一致 —— 口径分叉正是这个缺陷的成因。

**轮次记录**（:func:`record_round_scope` / :func:`load_round_scope` /
:func:`current_head_sha` / :func:`changed_files`）要落盘、要问 git：它把
"这一轮相对上一轮改了什么"记下来。判定内核吃的就是它算出来的 ``changed``，
所以变更集怎么算只有这一处说了算 —— 复用判据与变更集口径不会分叉。

变更集的两种"空"
-----------------
``changed`` 是空元组时，含义是**"不知道变了什么"**，不是"什么都没变"：
两个 sha 有一个读不出来（不是仓库、没装 git、git 太久）时，变更集就是未知
的。读记录的人必须按"未知"处理 —— 未知的一律全量重跑。同理，一轮的
``head_sha`` 或 ``prev_head_sha`` 为 ``None`` 时，那一轮的变更集不可信。

"不知道"只剩一处
----------------
两个 commit **没有共同祖先**时，变更集不是"未知"，是**错误**：理论上分支
都有共同祖先，没有共同祖先只有两种可能 —— 账本里的基线记的是另一条血统的
commit，或者 worktree 本身起点就不对。两者都是框架故障，所以
:func:`changed_files` **抛** :class:`~verification_lineage.UnrelatedHistoryError`，
不返回空元组。返回空元组的话，每个调用方都会把它读成"安全侧 → 全量重跑"，
于是同一个错误可以潜伏好几天 —— 那正是这套判定要消灭的事。

唯一保留"未知"语义的地方是 **git 自己问不出来**（没装 git / 超时 / 仓库
坏了）：那是环境故障，不是"知道是错的"，而且它与上面那个错误**不混同**。
血统判定只有一份口径，全部在 :mod:`verification_lineage` 里。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple, Union

from utils.atomic_io import atomic_write_json
from verification_lineage import (
    DEFAULT_BASE_REF,
    LINEAGE_FOREIGN,
    LINEAGE_UNVERIFIED,
    LINEAGE_VERIFIED,
    REASON_UNRELATED_HISTORY,
    GitUnavailableError,
    UnrelatedHistoryError,
    current_head as lineage_current_head,
    has_common_ancestor,
    merge_base,
)

__all__ = [
    "COVERS_MISSING_REASON",
    "COVERS_PATH_NOT_A_FILE_REASON",
    "COVERS_PATH_NOT_FOUND_REASON",
    "LINEAGE_FOREIGN",
    "LINEAGE_UNVERIFIED",
    "LINEAGE_VERIFIED",
    "ROUND_INSTANCE_FIELD",
    "ROUND_PREFLIGHT_MARKER_KEY",
    "SCOPE_FILE_NAME",
    "SCOPE_VERSION",
    "allocate_round_instance",
    "changed_files",
    "covers_area_known",
    "covers_missing_reason",
    "covers_path_not_found",
    "covers_path_not_a_file",
    "covers_paths_for_files",
    "current_head_sha",
    "evidence_paths",
    "expand_covers_to_files",
    "instance_of_round",
    "instance_of_verdict",
    "legacy_round_instances",
    "load_round_instances",
    "load_round_scope",
    "load_round_scopes",
    "may_reuse",
    "merge_change_sets",
    "narrow_covers_paths",
    "normalise_prefix",
    "parse_porcelain",
    "previous_round_instance",
    "previous_scoped_instance",
    "read_scope_document",
    "record_round_scope",
    "release_round_instance",
    "scope_change_set",
    "scope_file_path",
    "scope_intersects_changes",
    "write_scope_document",
]


#: "这不是文件路径"的哨兵值（与 ``backend/change_surface.py`` 的同名常量
#: 同值）。这里不 import 那个模块：本模块是纯判定内核，不该为一个常量拖进
#: 一个会读盘的模块。
_SENTINELS: Tuple[str, ...] = (
    "__UNKNOWN_MODIFICATIONS__",
    "__NO_FILE_CHANGES__",
)

#: 缺范围时的原因标识（``covers_missing``）。
#:
#: 2026-12-20（缺陷 3）：缺 ``covers_paths`` 的验证点此前被**静默降级**成
#: "每轮重跑" —— 读侧只看得见"没复用"，看不见"为什么没复用"，于是"作者没
#: 声明范围"这个计划缺陷被掩盖了。这个标识就是那个"为什么"：判定内核
#: （:func:`covers_missing_reason`）给出，执行器与日志把它读出来。
#:
#: 逐字固定：它是跨模块的契约（执行器、报告、日志都按它认）。
COVERS_MISSING_REASON = "covers_missing"

#: 范围指向**树内不存在**的路径时的原因标识。
#:
#: 2026-12-21（缺陷 3 · 第三种形态）：范围不空、形状也认得出来，但它指向
#: 的路径在项目树里**不存在** —— 这样的范围永远匹配不上任何变更路径，等
#: 于"没有范围"，只是**看起来像**声明过。此前它被判为"范围齐全"，于是
#: 上一轮的 PASSED 被复用，复用判据就建立在一个空范围上。
#:
#: 口径与 :data:`COVERS_MISSING_REASON` 同源：**以 ``covers_missing`` 开头**
#: （读侧按它认"这条验证点没有可用的范围"），后面跟可读细节
#: ``path_not_found`` 与那条路径。既有匹配口径不变，细节是新加的。
COVERS_PATH_NOT_FOUND_REASON = "covers_missing:path_not_found"

#: 范围指向**目录**时的原因标识（2026-12-28）。
#:
#: 2026-12-28 的口径：``covers_paths`` 只接受**具体文件** —— 目录条目不构成
#: 范围，读侧据此拒绝复用（原因 ``covers_missing:not_a_file:<path>``），生成
#: 端把它判非法。
#:
#: **2027-01-02 已改口径**：目录**是**合法范围（它按前缀语义参与相交判定，
#: 并且能按验证点自己点名的文件缩小，见 :func:`narrow_covers_paths`）。于是这个
#: 标识**不再被产生** —— 目录条目不再让复用被拒。常量留着：它是跨模块的契约，
#: 读侧按它认"这条验证点没有可用的范围"，删掉它会让旧数据里的那条原因读不
#: 出形状。
COVERS_PATH_NOT_A_FILE_REASON = "covers_missing:not_a_file"


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _normalise_one(value: str) -> str:
    """归一化单个路径 / 前缀。

    做三件事：反斜杠转正斜杠、去掉尾部的 ``/``、去掉开头的 ``./``。
    """
    text = str(value).strip().replace("\\", "/")
    while text.endswith("/"):
        text = text[:-1]
    if text.startswith("./"):
        text = text[2:]
    return text


def _dedupe(values: Iterable[str]) -> Tuple[str, ...]:
    """去重且保序（按首次出现的顺序）。"""
    seen = set()
    kept: List[str] = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        kept.append(value)
    return tuple(kept)


def _as_tuple(value: Union[str, Iterable[str], None]) -> Tuple[str, ...]:
    """把入参收成元组：``None`` → 空元组，裸字符串 → 单元素元组。"""
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


def _effective_covers(value: Any) -> Tuple[str, ...]:
    """一条验证点声明的范围（归一化 + 去重后）。

    形状**认不出来**（数字、字典、集合…）→ 空元组，也就是"没有范围"：
    范围只用来**缩小**复用的可能，认不出来时一律按"没有范围"处理 ——
    那是安全的一侧（fail closed）。

    认不出来与"没声明"在这里是**同一件事**：两者都让复用被拒绝，区别只在
    诊断口径（缺键、空列表、畸形），不在判定结果。
    """
    if value is None:
        return ()
    if isinstance(value, str):
        raw: Iterable[Any] = (value,)
    elif isinstance(value, (list, tuple)):
        raw = value
    else:
        return ()
    return _dedupe(
        _normalise_one(item) for item in raw if isinstance(item, str)
    )


def _safe_changes(value: Any) -> Optional[Tuple[str, ...]]:
    """变更集；形状认不出来 → ``None``（**不知道变了什么**）。

    ``None``（读不出）与空元组（什么都没变）是两件事：前者答不出"范围够不
    够小"，必须拒绝复用；后者答得出，可以复用。判据内核不替调用方猜。
    """
    if value is None:
        return ()
    if isinstance(value, str):
        raw: Iterable[Any] = (value,)
    elif isinstance(value, (list, tuple)):
        raw = value
    else:
        return None
    return merge_change_sets(raw)


def _unquote(value: str) -> str:
    """去掉 git 给"含特殊字符的路径"加的引号。"""
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        inner = value[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\")
    return value


def _prefix_covers(prefix: str, path: str) -> bool:
    """``path`` 是否落在 ``prefix`` 覆盖的范围内。

    ``prefix`` 既可以是目录（``backend/verification``）也可以是文件
    （``backend/prompts.py``）。目录只匹配它自己加上它下面的东西 ——
    ``backend/verification_extra/x.py`` 不在 ``backend/verification`` 里。

    ``prefix`` 的**尾斜杠不影响**判定：``backend/`` 与 ``backend`` 指的是
    同一片范围。范围条目带着尾斜杠存着（作者的原样写法），判定时把它
    归一化掉 —— 否则 ``backend/`` 永远匹配不上任何路径（``backend/`` 加上
    ``/`` 成了 ``backend//``）。
    """
    if not prefix or not path:
        return False
    scope = _normalise_one(prefix)
    if not scope:
        return False
    if path == scope:
        return True
    return path.startswith(scope + "/")


def _prefix_escapes_tree(prefix: str) -> bool:
    """这条范围是否**越出**项目树（绝对路径 / ``..``）。

    越出的范围不是范围：它要么不在树里，要么会越出树。生成端已经拒
    （见 ``verification_agent._prefix_outside_tree``），读侧遇到它一律
    当"没有范围"（fail closed）—— 不能因为它"碰巧存在"就放行。
    """
    text = str(prefix or "").strip().replace("\\", "/")
    if not text:
        return False
    if text.startswith("/") or text.startswith("~"):
        return True
    if re.match(r"^[A-Za-z]:", text):
        return True
    return any(part == ".." for part in text.split("/"))


def _cover_path_not_found(
    covers: Sequence[str], project_root: Any = None,
) -> Optional[str]:
    """范围里指向**树内不存在**路径的那一条（没有就 ``None``）。

    没有项目根就**答不了**这个问题 → ``None``（不判、不拦）：判定内核不
    替调用方猜树长什么样 —— 项目根由调用方给，给不出就不做存在性判定。

    给了项目根却答不出"路径在不在"（读不了盘）时按**不存在**处理：那是
    安全的一侧（fail closed）。
    """
    if not covers or project_root is None:
        return None
    try:
        root = Path(str(project_root))
    except (TypeError, ValueError):
        return None
    try:
        if not root.is_dir():
            # 没有项目树 → 答不出"路径在不在" → 不判（与"没有项目根"同义）。
            return None
    except OSError:
        return None
    for prefix in covers:
        if _prefix_escapes_tree(prefix):
            return str(prefix)
        try:
            if not (root / _normalise_one(str(prefix))).exists():
                return str(prefix)
        except OSError:
            return str(prefix)
    return None


def covers_path_not_found(
    covers_paths: Sequence[str],
    *,
    project_root: Any = None,
) -> Optional[str]:
    """范围里有指向**树内不存在**路径的那一条（没有 → ``None``）。

    这条判定是**一份事实、两个读者**：读侧（:func:`may_reuse` /
    :func:`covers_missing_reason`）用它拒绝复用并给出原因；生成端
    （``verification_agent._authored_covers_paths``）用它把"指向不存在路
    径"的声明判为非法 —— 两边读的是同一个函数，不各写一套。

    没有项目根 → 答不了这个问题 → ``None``（不判、不拦）。
    """
    covers = _effective_covers(covers_paths)
    if not covers:
        return None
    return _cover_path_not_found(covers, project_root)


def covers_path_not_a_file(
    covers_paths: Sequence[str],
    *,
    project_root: Any = None,
) -> Optional[str]:
    """范围里指向**目录**的那一条（没有 → ``None``）。

    2026-12-28：``covers_paths`` 只接受**具体文件**，本函数是"这条范围里有
    目录"这件事的**唯一**读法 —— 读侧据此拒绝复用、生成端据此判非法。

    **2027-01-02 已改口径**：目录**是**合法范围（见 :func:`narrow_covers_paths`
    与 :func:`may_reuse`），于是本函数**不再参与复用判定**：目录条目按前缀
    语义参与相交判定，不再让复用被拒。

    函数**留着**：它仍是"这条范围里有没有目录"这个问题的答案（缩小范围时要
    问它：只有目录条目能被缩小成具体文件），只是答案不再通向"拒绝复用"。

    没有项目根 → 答不了"这条是文件还是目录" → ``None``（不判）。
    """
    covers = _effective_covers(covers_paths)
    if not covers or project_root is None:
        return None
    try:
        root = Path(str(project_root))
    except (TypeError, ValueError):
        return None
    try:
        if not root.is_dir():
            return None
    except OSError:
        return None
    for prefix in covers:
        if _prefix_escapes_tree(str(prefix)):
            continue
        try:
            if (root / _normalise_one(str(prefix))).is_dir():
                return str(prefix)
        except OSError:
            continue
    return None


def covers_area_known(
    covers_paths: Sequence[str],
    *,
    project_root: Any = None,
) -> bool:
    """范围指向的**一级区域**在项目树里存在吗（存在 → ``True``）。

    这是"这条范围指着树里的哪一片"这个问题：路径的第一段（``backend``、
    ``frontend``…）在树根下有没有对应的目录或文件。

    为什么要有这条判定
    ------------------
    "路径在不在树里"这个问题，只有当树**认识这个区域**时答得出来。指向一
    个树里根本没有的区域（``frontend/src`` 而树里没有 ``frontend/``）时，
    说它"不存在"是在替树猜：那个区域可能正是这次要新建的模块。生成端因此
    只在**区域已知**时才判非法（见
    ``verification_agent._authored_covers_paths``）；读侧不依赖这条判定 ——
    读侧只要"路径不在树里"就 fail closed（宁可重跑，不可复用空转的范围）。

    没有项目根 / 树根读不出来 → ``False``（答不出 = 不判）。
    """
    covers = _effective_covers(covers_paths)
    if not covers or project_root is None:
        return False
    try:
        root = Path(str(project_root))
    except (TypeError, ValueError):
        return False
    try:
        if not root.is_dir():
            return False
    except OSError:
        return False
    for prefix in covers:
        head = _normalise_one(str(prefix)).split("/", 1)[0].strip()
        if not head:
            return False
        try:
            if not (root / head).exists():
                return False
        except OSError:
            return False
    return True


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------


def normalise_prefix(prefix: Union[str, Iterable[str]]) -> Union[str, Tuple[str, ...]]:
    """归一化前缀。

    单个前缀 → 归一化后的字符串；一组前缀 → 归一化后**去重且保序**的元组。

    归一化做三件事：反斜杠转正斜杠、去掉尾部的 ``/``、去掉开头的 ``./``。
    去掉尾斜杠是为了让同一个范围只有一种写法 —— 否则
    ``backend/verification`` 与 ``backend/verification/`` 会被当成两个范围，
    去重也就无从谈起。
    """
    if isinstance(prefix, str):
        return _normalise_one(prefix)
    return _dedupe(_normalise_one(item) for item in prefix if isinstance(item, str))


def effective_covers_paths(entries: Any) -> Tuple[str, ...]:
    """范围条目里**实际生效**的那些 —— 归一化、去重、保序。

    2026-12-28：``covers_paths`` 只接受**具体文件**（见
    :func:`covers_paths_for_files` 与 ``verification_agent._authored_covers_paths``）。
    以前这里还有一条「目录优先：目录条目吸收落在它里面的文件条目」的规则
    —— 那条规则已拆：一份范围就是一份清单，没有"目录条目吸收文件条目"这种
    写法了。

    2027-01-02：目录条目**重新合法**（见 :func:`narrow_covers_paths`）—— 它是
    一条范围，按前缀语义参与相交判定。目录与文件条目并存时**互不吸收**：并集
    里的每一条各管各的。

    归一化口径与 :func:`normalise_prefix` 一致（反斜杠转正斜杠、去掉尾斜杠、
    去掉开头的 ``./``）；去重按归一化形式比较，返回的是每条的**原样写法**
    （声明时怎么写，报告与证据里就怎么显示）。

    形状认不出来（数字、字典…）→ 空元组，也就是"没有范围"：范围只用来
    **缩小**复用的可能，认不出来时一律按"没有范围"处理 —— 那是安全的一侧
    （与 :func:`_effective_covers` 同口径）。
    """
    if entries is None:
        return ()
    if isinstance(entries, str):
        raw: Iterable[Any] = (entries,)
    elif isinstance(entries, (list, tuple)):
        raw = entries
    else:
        return ()

    # 归一化后去重保序，同时记住每条归一化形式对应的**原样写法**。
    pairs: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text:
            continue
        scope = _normalise_one(text)
        if not scope or scope in seen:
            continue
        seen.add(scope)
        pairs.append((scope, text))
    if not pairs:
        return ()
    return tuple(text for _scope, text in pairs)


def covers_paths_for_files(files: Iterable[str]) -> Tuple[str, ...]:
    """从文件清单派生 ``covers_paths``：**文件本身**，去重且保序。

    2026-12-28：``covers_paths`` 只指向具体文件 —— 这里以前返回每个文件所在
    的**父目录**（``backend/a.py`` → ``backend``），一条范围于是放大成整片
    目录。现在逐条返回文件本身。

    哨兵值（"这个任务不改文件" / "作者没能列出要改哪些文件"）不是路径，跳过。
    绝对路径 / 越出树（``..``）的条目跳过 —— 留着它们等于写一条永远匹配
    不上的范围。
    """
    paths: List[str] = []
    for raw in files or ():
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text or text in _SENTINELS:
            continue
        path = _normalise_one(text)
        if not path:
            continue
        if path.startswith("/") or path.startswith("~"):
            continue
        if any(part == ".." for part in path.split("/")):
            continue
        paths.append(path)
    return _dedupe(paths)


#: 展开**一个**目录条目时最多认多少个文件。
#:
#: 超过上限就**不展开**：那条目录条目原样留着，于是读侧照旧按"不是文件"
#: 拒复用（fail closed）。悄悄截断出一个"看起来更小"的范围比不展开更坏 ——
#: 那会让一条范围只覆盖了一部分，却以"范围齐全"的样子去参与复用判断。
#:
#: 上限的意义是"一条范围有多大才算范围"：几百个文件的目录已经是一大片
#: 树而不是一个范围了（现场那次 53 条里写目录的那些，写的是
#: ``backend/routes``、``backend/utils`` 这样的**子目录**）。
MAX_EXPANDED_FILES_PER_ENTRY = 500

#: 展开时**跳过的目录名**：依赖目录与构建产物 —— 里面的文件不是"范围"，
#: 而且它们随时会变（装一次依赖就换一批文件）。
#:
#: 隐藏目录（名字以 ``.`` 开头）也跳过：``.git``、``.venv``、``.pytest_cache``
#: 这些同样不是范围。
_EXPANSION_SKIP_DIRS = frozenset({"node_modules", "__pycache__"})


def _files_under(root: Path, relative: str) -> List[str]:
    """``root/relative`` 这个目录下面的文件（仓库相对路径，排序）。

    隐藏目录与依赖 / 构建目录整个跳过（见 :data:`_EXPANSION_SKIP_DIRS`）。
    """
    found: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root / relative):
        dirnames[:] = sorted(
            name for name in dirnames
            if not name.startswith(".") and name not in _EXPANSION_SKIP_DIRS
        )
        for name in sorted(filenames):
            try:
                found.append(
                    str(Path(dirpath, name).relative_to(root)).replace(os.sep, "/")
                )
            except ValueError:  # pragma: no cover — 理论上走不到
                continue
    return sorted(found)


def expand_covers_to_files(
    covers_paths: Sequence[str],
    *,
    project_root: Any = None,
    max_files_per_entry: int = MAX_EXPANDED_FILES_PER_ENTRY,
) -> Tuple[str, ...]:
    """范围条目里的**目录** → 它下面的文件（其它条目原样保留）。

    2027-01-01：``covers_paths`` 只接受**具体文件**（见
    :func:`covers_paths_for_files`），但**存量计划**里还留着大量目录条目
    （一次现场：53 条验证点里 44 条写的是目录）。读侧照旧按"不是文件"拒
    复用（:func:`covers_path_not_a_file`）—— 于是跨轮复用几乎不成立。

    2027-01-02：**目录已经是合法范围**（见 :func:`narrow_covers_paths`），于是
    展开**不再是"救存量"的唯一手段**，只是把目录换算成等价文件清单，让内容
    指纹（:mod:`verification_scope_fingerprint`）有得比。展开后的文件集合与
    目录本身的前缀语义**等价**（目录覆盖它自己 + 它下面的一切，展开覆盖的
    就是那些文件），除了两种例外：

    * **超过上限**（:data:`MAX_EXPANDED_FILES_PER_ENTRY`）→ 那条目录**原样
      保留**（不截断：截出"看起来更小"的范围比不展开更坏）；
    * **本轮新建的文件** —— 展开按**当下这棵树**算，所以本轮新建的文件已经
      在里面；**本轮删掉的文件**不在里面（它已经不在树里了），此时目录条目
      本身仍然覆盖它（未被展开的目录按前缀语义参与相交判定）。

    * **给了项目树根** → 目录展开成它下面的文件（递归，跳过去噪目录）；
      展开出来的文件超过上限 → 那条目录**原样保留**（不截断，见
      :data:`MAX_EXPANDED_FILES_PER_ENTRY`）。
    * **没给项目树根** → 答不出"这条是文件还是目录" → 条目原样保留。
    * 条目指向**树内不存在的路径** → 原样保留（"路径不存在"那条判据照旧
      回答它）。
    """
    covers = effective_covers_paths(covers_paths)
    if not covers:
        return ()
    if project_root is None:
        return covers
    try:
        root = Path(str(project_root))
        if not root.is_dir():
            return covers
    except (OSError, TypeError, ValueError):
        return covers

    expanded: List[str] = []
    for entry in covers:
        try:
            target = root / entry
            if target.is_dir():
                files = _files_under(root, entry)
                if len(files) > max_files_per_entry:
                    # 太大了 → 不展开（见上限那条注释）：这条范围宁可
                    # "没有"，也不要"只有一半"。
                    expanded.append(entry)
                    continue
                expanded.extend(files)
                continue
        except OSError:
            pass
        expanded.append(entry)
    return effective_covers_paths(expanded)


#: 一段自由文本里**像仓库相对路径**的片段。
#:
#: 两种写法都收：带斜杠的（``backend/verification.py``）与带常见扩展名的
#: （``prompts.py``）。收进来的只是**候选** —— 真假由树的存在性判定
#: （:func:`evidence_paths`）裁决，所以误收没有代价：树里没有这个文件就丢掉。
_PATH_LIKE_RE = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_.\-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.\-]*)+"
    r"|[A-Za-z0-9_][A-Za-z0-9_\-]*\.[A-Za-z0-9]+"
)


def _iter_strings(value: Any) -> Iterable[str]:
    """把任意形状的证据摊平成一串字符串。"""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _iter_strings(item)


def evidence_paths(
    evidence: Any,
    reasons: Any = None,
    project_root=None,
) -> Tuple[str, ...]:
    """证据与理由里**引用到的仓库文件** —— 裁决"它负责哪一片"的另一半。

    一条裁决的覆盖范围 = 它声明的 ``covers_paths`` ∪ **证据里引用到的路径**。
    只看声明的那一半会漏掉一类真实情况：验证点没有声明范围（或声明得不
    全），但它的证据里明明白白写着它读的是哪个文件 —— 那一条结论就是关于
    那个文件的。

    证据是**自由文本**（命令输出、失败摘要、模型写下的理由），所以这里做
    的是**提取**，不是解析：找出看起来像仓库相对路径的片段，再按**树里的
    真实存在性**裁决。没有真实性的裁决会把 ``e.g``、``AC-2.1``、``/tmp/x``
    之类的东西当成路径，于是范围虚胖、变更集一碰就"相交"、永远不肯复用。

    没有项目根（``project_root``）→ 答不了"这个文件在不在树里" → 返回空
    元组（内核不替调用方猜树长什么样）。

    :param evidence: 裁决的 ``evidence``（任何形状）。
    :param reasons: 裁决的 ``reasons``（任何形状）。
    :param project_root: 项目树根。**给了它**才做存在性判定。
    """
    if project_root is None:
        return ()
    try:
        root = Path(str(project_root))
    except (TypeError, ValueError):
        return ()
    try:
        if not root.is_dir():
            return ()
    except OSError:
        return ()

    found: List[str] = []
    seen: Set[str] = set()
    for text in _iter_strings(evidence):
        for candidate in _PATH_LIKE_RE.findall(text):
            path = _normalise_one(candidate)
            if not path or path in seen:
                continue
            if path.startswith("/") or path.startswith("~"):
                continue
            parts = path.split("/")
            if any(part == ".." for part in parts):
                continue
            try:
                if not (root / path).is_file():
                    continue
            except OSError:
                continue
            seen.add(path)
            found.append(path)
    return tuple(found)


def narrow_covers_paths(
    covers_paths: Sequence[str],
    *texts: Any,
    project_root: Any = None,
) -> Tuple[str, ...]:
    """范围里的**目录**条目 → 它下面被点名的那些**具体文件**。

    2027-01-02：目录是**合法范围**，但一条目录范围往往比实际大 —— 验证点只
    管目录里的一个文件，却把整个目录写进了 ``covers_paths``。owner 的口径：
    **按验证点自己点名的文件缩小**；确实覆盖整个目录的，才保留目录。

    怎么算"点名"
    ------------
    从调用方传入的**文本**里抽出看起来像仓库相对路径的片段，再按**树里的
    真实存在性**裁决（与 :func:`evidence_paths` 同一份口径 —— 抽出来的只是
    候选，树里没有这个文件就丢掉）。点名的来源是这条验证点自己的文本
    （``expected_result`` / ``title`` / ``description`` / ``evidence`` /
    ``reasons``）。

    对每条**目录**条目：

    * 抽到 ≥1 个**在该目录下面**的真实文件 → **用那些文件替换这条目录**
      （这就是"缩小范围"）；
    * 抽不到（验证点的文本没点名具体文件 → 它确实覆盖整个目录）→ **目录条目
      原样保留**；
    * 点名了目录**外面**的文件 → 不算（那条文件不属于这条目录的范围）。

    非目录条目原样保留；结果去重保序。

    没有项目根（``project_root``）→ 答不出"这条是目录吗 / 那个文件在不在
    树里" → 条目**原样保留**（内核不替调用方猜树长什么样）。

    :param covers_paths: 一条验证点声明的范围。
    :param texts: 这条验证点自己的文本（任意形状：字符串、字符串列表、
        字典…）。每一段都参与抽路径。
    :param project_root: 项目树根。**给了它**才做存在性判定。
    """
    covers = effective_covers_paths(covers_paths)
    if not covers:
        return ()
    if project_root is None:
        return covers
    try:
        root = Path(str(project_root))
        if not root.is_dir():
            return covers
    except (OSError, TypeError, ValueError):
        return covers

    # 点名的文件（树里真实存在的那些）—— 与 :func:`evidence_paths` 同一份
    # 提取口径：候选只是候选，存在性由树裁决。
    named = evidence_paths(texts, None, project_root=root)
    if not named:
        return covers

    narrowed: List[str] = []
    for entry in covers:
        scope = _normalise_one(entry)
        if not scope:
            continue
        try:
            is_directory = (root / scope).is_dir()
        except OSError:
            is_directory = False
        if not is_directory:
            # 非目录条目原样保留（归一化后的写法由下面统一处理）。
            narrowed.append(entry)
            continue
        under = [
            path for path in named
            if path != scope and _prefix_covers(scope, path)
        ]
        if under:
            # 点名了 → 用这些文件替换这条目录范围（缩小范围）。
            narrowed.extend(under)
        else:
            # 点不出 → 它确实覆盖整个目录 → 原样保留。
            narrowed.append(entry)
    return effective_covers_paths(narrowed)


def parse_porcelain(text: str) -> Tuple[str, ...]:
    """解析 ``git status --porcelain`` 的输出，取出其中的文件路径。

    porcelain 每行的格式是 ``XY <path>``（``XY`` 是两位状态码）。重命名 / 复制
    写成 ``XY <old> -> <new>`` —— 两边都算改动：旧路径消失本身就是一次改动，
    只认新路径会漏掉"某个范围内的文件被搬走了"。
    """
    paths: List[str] = []
    for line in (text or "").splitlines():
        if len(line) < 4:
            continue
        rest = line[3:].strip()
        if not rest:
            continue
        if " -> " in rest:
            old, _, new = rest.partition(" -> ")
            paths.append(_unquote(old.strip()))
            paths.append(_unquote(new.strip()))
        else:
            paths.append(_unquote(rest))
    return _dedupe(_normalise_one(path) for path in paths)


def merge_change_sets(*groups: Iterable[str]) -> Tuple[str, ...]:
    """把多组变更集（diff 结果 ∪ 脏文件）合并成一个去重且保序的元组。"""
    merged: List[str] = []
    for group in groups:
        for raw in group or ():
            if not isinstance(raw, str):
                continue
            path = _normalise_one(raw)
            if path:
                merged.append(path)
    return _dedupe(merged)


def scope_intersects_changes(
    covers_paths: Sequence[str],
    changed: Sequence[str],
) -> bool:
    """变更集与范围**相交**吗？

    与 :func:`may_reuse` 内部那条判定**同一份**（:func:`_prefix_covers`）——
    范围条目可以是目录也可以是文件，目录只匹配它自己加上它下面的东西。

    写侧与读侧都要问"改到的这条路径落在谁的范围里"，所以这条判定只有
    一份：问两次得到两个答案，复用判据就会与失效判据分叉。

    :param covers_paths: 范围条目（目录或文件）。
    :param changed: 变更路径。
    """
    covers = effective_covers_paths(covers_paths)
    if not covers:
        return False
    for prefix in covers:
        for path in changed or ():
            if not isinstance(path, str):
                continue
            if _prefix_covers(prefix, path):
                return True
    return False


def may_reuse(
    prev_status: str,
    covers_paths: Sequence[str],
    changed: Sequence[str],
    *,
    project_root: Any = None,
) -> bool:
    """本轮能否复用上一轮该 VP 的 verdict：三条判据全真才复用。

    :param prev_status: 上一轮该 VP 的状态。必须是 ``PASSED`` —— ``SKIPPED``
        只在本轮内有效，不参与跨轮复用。
    :param covers_paths: 该 VP 负责的范围。为空 → 一律重跑；形状
        认不出来（数字、字典…）同样按"没有范围"处理，**不抛异常**。
        条目既可以是目录也可以是文件（2027-01-02 起目录是**合法范围**）：
        目录按前缀语义匹配它自己加上它下面的一切（见 :func:`_prefix_covers`）。
    :param changed: 本轮变更集（相对上一轮）。形状认不出来 → 同样拒绝复用
        （"不知道变了什么"答不出"范围够不够小"）。
    :param project_root: 项目树根（**可选**）。给了它就多判一条：范围指
        向的路径在树里**不存在** → 拒绝复用（fail closed）。不给 → 不做
        存在性判定（内核答不出"路径在不在"，不替调用方猜）。
    :return: True 表示本轮可以复用上一轮的结论。

    2026-12-20（缺陷 3）：本函数**仍然是布尔判据** —— 缺范围 → ``False``。
    "为什么不可复用"由 :func:`covers_missing_reason` 回答（缺范围 →
    ``covers_missing``），两者分开，缺范围就不再被静默降级成"普通重跑"。

    2026-12-21（缺陷 3 · 第三种形态）：范围指向树内**不存在**的路径时，
    同样 ``False`` —— 那条范围永远匹配不上任何变更路径，等于"没有范围"。
    原因（``covers_missing:path_not_found:…``）由
    :func:`covers_missing_reason` 回答，两边读的是**同一份事实**
    （同一个 ``project_root``、同一份范围）。

    2027-01-02：**没有"共享面"了**。原来还有第四条（变更集碰到共享面就
    全量重跑）与第三条（范围与变更集相交）并列 —— 两条判据各答一次"要不要
    重跑"，答案可能不一致，而"共享面"那一层与范围口径分叉。现在只剩这一份：
    范围与变更集相交 → 失效；不相交 → 复用。范围里出现**目录**条目**不再**
    拒复用（目录是合法范围，见 :func:`narrow_covers_paths`）。
    """
    if str(prev_status or "").strip() != "PASSED":
        return False

    covers = effective_covers_paths(covers_paths)
    if not covers:
        return False
    if _cover_path_not_found(covers, project_root) is not None:
        # 范围指向树内不存在的路径 → 没有可用的范围 → 不复用（fail closed）。
        return False

    changes = _safe_changes(changed)
    if changes is None:
        # 变更集读不出来 → 答不出"范围够不够小" → 不复用（安全的一侧）。
        return False
    for prefix in covers:
        for path in changes:
            if _prefix_covers(prefix, path):
                return False
    return True


def covers_missing_reason(
    prev_status: str,
    covers_paths: Sequence[str],
    changed: Sequence[str],
    *,
    project_root: Any = None,
) -> Optional[str]:
    """这条验证点**缺范围**吗？缺 → ``"covers_missing"``；不缺 → ``None``。

    签名与 :func:`may_reuse` 一致（同一组入参、同一个调用点），但回答的是
    另一个问题：``may_reuse`` 答"能不能复用"，本函数答"是不是因为没声明
    范围，所以不能复用"。

    * 缺范围 / 空范围 / 范围形状认不出来 → :data:`COVERS_MISSING_REASON`；
    * 范围指向**树内不存在**的路径 → :data:`COVERS_PATH_NOT_FOUND_REASON`
      加那条路径（``covers_missing:path_not_found:<path>``）—— 口径与缺
      范围同源（都以 ``covers_missing`` 开头），细节可读；
    * 范围齐全 → ``None``（此时的不可复用另有原因：状态不是 ``PASSED``、
      范围与变更集相交、变更集读不出来）。

    范围形状认不出来（数字、字典、集合…）按**缺范围**处理，且**不抛异常**
    —— 畸形持久化输入必须走到"拒绝"这一侧，而不是把执行器带崩。

    其余两个入参（状态、变更集）不影响本函数的答案：它只回答"范围在不
    在"。它们留在签名里，是为了让调用方能把同一组实参同时交给
    :func:`may_reuse` 与本函数 —— 两边读到的必须是同一份事实。

    2027-01-02：**范围指向目录不再算缺范围**（:data:`COVERS_PATH_NOT_A_FILE_REASON`
    不再被产生）—— 目录是合法范围。

    :param project_root: 项目树根（**可选**）。给了它就多判一条"路径存不
        存在"；不给 → 答不了这个问题，判据只到"范围齐不齐"。
    """
    covers = effective_covers_paths(covers_paths)
    if not covers:
        return COVERS_MISSING_REASON
    missing_path = _cover_path_not_found(covers, project_root)
    if missing_path is not None:
        return f"{COVERS_PATH_NOT_FOUND_REASON}:{missing_path}"
    return None


# ---------------------------------------------------------------------------
# 轮次记录：本轮 HEAD、上一轮 HEAD、本轮变更集
# ---------------------------------------------------------------------------

#: 记录文件落在 plan 目录下，名字逐字固定。
#:
#: 它是**派生数据**，不是状态机的真相来源：真相在 SQLite 里，这里只是把
#: "这一轮相对上一轮改了什么"留在盘上，供复用判定读。丢了可以从 git 重算，
#: 所以它不需要进状态机。
SCOPE_FILE_NAME = "verification_round_scope.json"

#: 记录文件的结构版本。改结构就改这里 —— 读的时候按版本认。
SCOPE_VERSION = 2

#: 轮次**实例**的字段名：一条记录 / 一条裁决身上的 ``instance``。
#:
#: 轮次号**不是**身份 —— 它会被 ``reset_rounds`` 归零，于是旧周期的第 3 轮
#: 与新周期的第 3 轮**不是**同一轮。实例号才是身份：它单调递增，重置计数器
#: 不会把它归零，所以「上一轮」可以指着**执行顺序上紧挨着当前轮的那一个
#: 实例**说话，而不必问它的轮次号是几。
ROUND_INSTANCE_FIELD = "instance"

#: 轮次记录里「这一轮的轮首预检已经跑过」这个标记的键名。
#:
#: 它住在**轮次实例**的记录里（不是记录旁边），因为两边都要按轮次的**身份**
#: 找它：父侧（loop 的决策点）写进去，子进程（worker）读回来 —— 而轮次号会
#: 重复，实例号不会。
#:
#: 常量住在**记录层**（这个模块），因为键名是记录结构的一部分：谁写这条
#: 记录，谁就得认这个键。``verification_agent`` 从这里 import 它，
#: 两个模块因此不会各说各的。
ROUND_PREFLIGHT_MARKER_KEY = "base_drift_preflight"

#: 一条**空壳**轮次记录允许带的字段：只有轮次号。
#:
#: 空壳 = 这个实例号发出去了，而这一轮**一条结论也没有**：没有 ``head_sha``
#: （这一轮从没站到任何一棵树上）、没有 ``prev_head_sha``、没有 ``changed``、
#: 没有 ``lineage``，也没有轮首预检的标记残留（:data:`ROUND_PREFLIGHT_MARKER_KEY`）。
#: 带着其中任何一项的实例都**不是**空壳 —— 它跑过，收回它会抹掉真东西。
_SHELL_INSTANCE_FIELDS = frozenset({"round"})

#: 作用域记录层写进一条实例记录的字段。
#:
#: :func:`record_round_scope` 是唯一写它们的人，而它写的时候这一轮**已经
#: 开始**了。于是「这条记录里有没有它们」= 「这一轮开始过没有」—— 这正是
#: 「上一轮」要问的事（见 :func:`previous_scoped_instance`）：只有轮次号的
#: 记录是**空壳**，是一个发出去却没人用的号。
_SCOPE_INSTANCE_FIELDS = frozenset({
    "head_sha",
    "prev_head_sha",
    "changed",
    "lineage",
})

#: git 探测的超时（秒）。问 git 的代价必须封顶：问不出来就当"不知道"，
#: 不能让一轮验证卡在一个不响的 git 上。
_GIT_TIMEOUT_SECONDS = 10


def scope_file_path(plan_dir) -> Path:
    """记录文件的路径：``<plan_dir>/verification_round_scope.json``。"""
    return Path(plan_dir) / SCOPE_FILE_NAME


def _git_output(args: Sequence[str], cwd) -> Optional[str]:
    """跑一条 git 命令并返回 stdout；问不出来返回 ``None``。从不抛。

    问不出来有四种：git 没装、目录不是仓库、命令超时、命令非零退出。
    对调用方来说这四种是同一件事 —— "不知道"，而不是"轮次起不来"。
    """
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _paths_from_lines(output: Optional[str]) -> Tuple[str, ...]:
    """把"一行一个路径"的 git 输出拆成路径元组。

    ``git diff --name-only`` 输出的是裸路径（不是 porcelain 的 ``XY 路径``），
    所以不能拿 :func:`parse_porcelain` 解析 —— 那个函数会砍掉路径的前三个
    字符。
    """
    paths: List[str] = []
    for line in (output or "").splitlines():
        text = line.strip()
        if not text:
            continue
        paths.append(_unquote(text))
    return _dedupe(_normalise_one(path) for path in paths)


def current_head_sha(repo_root) -> Optional[str]:
    """``repo_root`` 的 HEAD 指向的 commit。

    ``None`` = 问不出来：不是仓库、还没有 commit、git 没装、git 太慢。
    不抛 —— "不知道"是一个合法答案，抛异常不是。
    """
    output = _git_output(["rev-parse", "HEAD"], repo_root)
    if output is None:
        return None
    sha = output.strip()
    return sha or None


def _scope_change_set(
    repo_root, prev_head_sha, head_sha,
) -> Tuple[Tuple[str, ...], bool]:
    """变更集，与「**问不出来了没有**」一起回答。

    返回 ``(paths, known)``：

    * ``known=False`` —— git 问不出来（没装 git / 不是仓库 / 超时 / 两个
      sha 有一个是空的）：变更集**未知**；
    * ``known=True`` —— 变更集是真的（可能是空的）。

    为什么把「未知」单独拎出来：:func:`changed_files` 的空元组**只**表示
    「什么都没变」还是「不知道变了什么」对它来说是同一件事 —— 它的调用方
    一律按"安全侧 → 重跑"处理，所以两种读法不冲突。但**失效判定**要区分
    它们：读不出来 → **失效**（重跑），读得出且为空 → **没失效**（复用）。
    两种读法不能共用一个空元组，所以口径写在这里，两边各自取自己要的。

    2026-12-31：这条判据是为了治「旧 FAILED 被原样复用、修好了也不重跑」
    那个现场加的（见 :func:`scope_change_set`）。
    """
    if not prev_head_sha or not head_sha:
        return (), False
    try:
        base = merge_base(repo_root, prev_head_sha, head_sha)
    except GitUnavailableError:
        # git 自己问不出来 → "不知道变了什么"。这是**唯一**保留"未知"语义
        # 的地方；它与"知道是错的"（下面的 UnrelatedHistoryError）不混同。
        return (), False
    if base is None:
        raise UnrelatedHistoryError(
            reason=REASON_UNRELATED_HISTORY,
            prev_head_sha=prev_head_sha,
            head_sha=head_sha,
            merge_base=None,
            repo_root=str(repo_root),
            base_ref=DEFAULT_BASE_REF,
        )
    diff_output = _git_output(
        ["diff", "--no-renames", "--name-only", base, head_sha],
        repo_root,
    )
    # git 问不出来 → "不知道变了什么"（**不是**"什么都没变"）。脏文件那一半
    # 仍读得出来，所以照旧收集 —— :func:`changed_files` 的行为一个字不动
    # （它把"问不出来"那一维自己收起来），而"不知道"这一维由 ``known``
    # 带着走，需要区分的调用方（:func:`scope_change_set`）才看得到。
    known = diff_output is not None
    diff_paths = _paths_from_lines(diff_output)

    # ``--no-optional-locks``：``git status`` 会去拿 index 的可选锁来刷新
    # stat 缓存。这棵树可能有别的进程在写，替它拿锁就是干扰 —— 而这个探测
    # 要回答的恰恰是"有没有人在改这棵树"。
    status_output = _git_output(
        ["--no-optional-locks", "status", "--porcelain"], repo_root
    )
    dirty_paths = parse_porcelain(status_output) if status_output is not None else ()

    return merge_change_sets(diff_paths, dirty_paths), known


def scope_change_set(
    repo_root, prev_head_sha, head_sha,
) -> Optional[Tuple[str, ...]]:
    """变更集 —— **答不出来时是 ``None``**（"不知道"），答得出但没变时是空元组。

    与 :func:`changed_files` 的差别只有一处，但那一处是**判据**：

    * ``changed_files`` 答不出来时返回空元组，它的调用方一律按"安全侧 →
      重跑"处理 —— 两种读法不冲突；
    * 这里答不出来时返回 ``None``，因为**失效判定**要区分"什么都没变"
      （→ 结论还有效，继续复用）与"不知道变了什么"（→ **失效**，重跑）。

    两种 commit **没有共同祖先**时抛 :class:`UnrelatedHistoryError` ——
    与 :func:`changed_files` 同一份口径（血统不对不是"不知道"，是**错误**）。
    """
    changed, known = _scope_change_set(repo_root, prev_head_sha, head_sha)
    return changed if known else None


def changed_files(repo_root, prev_head_sha, head_sha) -> Tuple[str, ...]:
    """本轮变更集：两个 commit 之间的 diff ∪ 工作区的脏文件。

    diff 回答"这两轮之间提交了什么"，脏文件回答"还有哪些改动没提交"。
    两者都要：只看 diff 会漏掉没提交的工作区改动，只看脏文件会漏掉上一轮
    里已经提交过的改动。

    重命名按"删除 + 新增"记（``--no-renames``）：文件从 X 搬到 Y，X 的内容
    变了（少了）、Y 的内容变了（多了），两个路径都要进变更集 —— 只记新路径
    会让覆盖 X 的验证点以为"我没被碰过"。

    diff 用**三点语义**：先求两个 commit 的共同祖先，再比
    ``共同祖先 → head``。两点 diff 在分叉时会把基线自身的改动算进来。

    任一 sha 未知（``None`` 或空串）→ 变更集**未知**，返回空元组。空变更集
    在这里的含义是"不知道变了什么"，不是"什么都没变"。

    :raises UnrelatedHistoryError: 两个 commit **没有共同祖先**。这不是
        "未知"，是**错误状态**：``git diff`` 在互不相干的两棵树之间不会
        失败，它会把整棵树比一遍，于是变更集变成"每个文件都改了"。返回
        空元组的话，每个调用方都会把它读成"安全侧 → 全量重跑"，错误就
        这样潜伏下去。所以这里抛，强制每个调用点做选择。

    2026-12-31：这个函数现在只是 :func:`_scope_change_set` 的一份包装 ——
    变更集怎么算**只有那一份**，这里只是把它丢掉的"问不出来"那一维收起来
    （空元组 = 不知道），好让需要区分"没变"与"不知道"的调用方去用
    :func:`scope_change_set`。
    """
    changed, _known = _scope_change_set(repo_root, prev_head_sha, head_sha)
    return changed


def _read_document(path: Path) -> Dict[str, Any]:
    """读回记录文件；读不出来或坏了就当空文档。

    写的时候会把整份文档重写一遍，所以"当空文档"意味着从这一轮重新记 ——
    旧的历史就此丢失，但那份历史本来就是坏文件，git 里的事实还在。
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return _empty_document()
    try:
        document = json.loads(raw)
    except (ValueError, TypeError):
        return _empty_document()
    if not isinstance(document, dict):
        return _empty_document()
    return document


def _empty_document() -> Dict[str, Any]:
    """A document with nothing in it — the shape every reader expects."""
    return {
        "version": SCOPE_VERSION,
        "rounds": {},
        "instances": {},
        "legacy_round_instances": {},
    }


def read_scope_document(plan_dir) -> Dict[str, Any]:
    """读回记录文件**整份**文档（读侧的公开入口）。

    与 :func:`load_round_instances` 的区别：那个只给实例表，这个给整份
    文档 —— 要改文档（标血统、搬基线）的人需要整份。读不出来或坏了就当
    空文档，形状与写出去的一致。
    """
    return _read_document(scope_file_path(plan_dir))


def write_scope_document(plan_dir, document: Dict[str, Any]) -> None:
    """把整份文档原子写回记录文件。

    版本号由这里统一盖章：调用方改的是内容，版本是格式的事。
    """
    path = scope_file_path(plan_dir)
    payload = dict(document or {})
    payload["version"] = SCOPE_VERSION
    atomic_write_json(path, payload, indent=2, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 轮次**实例**
# ---------------------------------------------------------------------------
#
# 轮次号会被 ``reset_rounds`` 归零：计数器回到 1 之后，盘上同时留着旧周期的
# 第 1、2、3 轮与新周期的第 1、2、3 轮 —— **同一个轮次号，两轮不同的实例**。
# 于是「上一轮」不能靠轮次号回答：轮号 3 既可能是旧周期跑出来的，也可能是
# 新周期跑出来的，两者的结论不是同一件事。
#
# 实例号（:data:`ROUND_INSTANCE_FIELD`）是身份：单调递增，计数器重置不影响它。
# 记录文件按实例存（``instances``），轮次号退化成记录里的一个**属性**
# （``round``），读的人要「上一轮」时按实例号取，不再做轮号算术。


def _instances_of(document: Mapping[str, Any]) -> Dict[int, Dict[str, Any]]:
    """The instance records a document holds (instance id → that instance)."""
    raw = document.get("instances")
    if not isinstance(raw, Mapping):
        return {}
    out: Dict[int, Dict[str, Any]] = {}
    for key, record in raw.items():
        try:
            instance = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(record, Mapping):
            continue
        out[instance] = dict(record)
    return out


def _classify_baseline(
    repo_root,
    prev_head_sha: Optional[str],
    head_sha: Optional[str],
) -> str:
    """一条基线的血统状态（:data:`LINEAGE_VERIFIED` 等三个词表成员之一）。

    问不出来的时候是 ``unverified`` —— 不是 ``foreign``：把"不知道"说成
    "知道是错的"会把一次 git 故障变成一次误报。
    """
    if not prev_head_sha or not head_sha:
        return LINEAGE_UNVERIFIED
    if repo_root is None:
        return LINEAGE_UNVERIFIED
    try:
        same = has_common_ancestor(repo_root, prev_head_sha, head_sha)
    except GitUnavailableError:
        return LINEAGE_UNVERIFIED
    return LINEAGE_VERIFIED if same else LINEAGE_FOREIGN


def _apply_legacy_lineage(
    entry: Dict[str, Any],
    repo_root,
) -> None:
    """校验一条**迁移过来**的记录带着的基线；不符就不搬它。

    v1 的账本按轮次号记 ``prev_head_sha``，而轮次号不是身份 —— 搬家之后
    同号轮次会查到旧记录，那条记录里的基线于是是**另一条血统**的 commit。
    把它原样搬进 v2 的实例表，就等于把它**钉死**：之后的"已带基线就保留"
    会让每一轮都拿它当基线算变更集，于是变更集变成整棵树。

    所以搬之前先问血统：这条基线与**目标 worktree 的 HEAD** 有没有共同
    祖先？没有 → **不搬这个基线**，并把该实例记成 ``foreign``（审计留痕，
    但它不再作基线来源）。
    """
    prev = entry.get("prev_head_sha")
    if not isinstance(prev, str) or not prev.strip():
        entry["lineage"] = LINEAGE_UNVERIFIED
        return
    prev = prev.strip()
    head = lineage_current_head(repo_root) if repo_root is not None else None
    status = _classify_baseline(repo_root, prev, head)
    if status == LINEAGE_FOREIGN:
        entry.pop("prev_head_sha", None)
    else:
        entry["prev_head_sha"] = prev
    entry["lineage"] = status


def _migrate_legacy_rounds(
    document: Dict[str, Any],
    repo_root=None,
) -> Dict[str, Any]:
    """Give a legacy document's round-numbered records an instance identity.

    A document written before instances existed holds ``rounds`` — one record
    per **round number**.  The round number is not an identity: the same
    number can name two different rounds once the counter has been reset.
    So the legacy records are migrated into instances, **in ascending round
    number order** (the only order the legacy document still carries), and
    the mapping is frozen in ``legacy_round_instances`` so it stays stable
    even after new rounds are written.

    The migration is idempotent: a document that already has ``instances``
    is left exactly as it is.

    ``repo_root`` 给了就**先校验血统**再搬基线：一条与目标 worktree 的
    HEAD 没有共同祖先的基线**不搬**（那正是把错误钉死的那一步），该实例
    记成 ``foreign``。没有 ``repo_root`` 就问不了血统 —— 基线照搬，状态
    记成 ``unverified``。

    Returns the same document (mutated in place).
    """
    if _instances_of(document):
        return document
    rounds = document.get("rounds")
    if not isinstance(rounds, Mapping) or not rounds:
        document.setdefault("instances", {})
        document.setdefault("legacy_round_instances", {})
        return document
    numbers: List[int] = []
    for key in rounds:
        try:
            numbers.append(int(key))
        except (TypeError, ValueError):
            continue
    numbers.sort()
    instances: Dict[str, Any] = {}
    legacy: Dict[str, Any] = {}
    for index, number in enumerate(numbers, start=1):
        record = rounds.get(str(number))
        if not isinstance(record, Mapping):
            continue
        entry = dict(record)
        entry.setdefault("round", number)
        _apply_legacy_lineage(entry, repo_root)
        instances[str(index)] = entry
        legacy[str(number)] = index
    document["instances"] = instances
    document["legacy_round_instances"] = legacy
    return document


def load_round_instances(plan_dir, repo_root=None) -> Dict[int, Dict[str, Any]]:
    """Every round **instance** on disk (instance id → that instance's record).

    The instances are the authority: the round-numbered ``rounds`` map cannot
    hold two rounds that share a number, so it is not what "which round was
    that?" is answered from any more.

    A legacy document (one written before instances existed) is migrated in
    memory on the way out — the same migration the writer persists, so both
    sides name the same instance.

    ``repo_root`` 给了就**问血统**：一条与它没有共同祖先的基线不搬（见
    :func:`_migrate_legacy_rounds`）。
    """
    document = _read_document(scope_file_path(plan_dir))
    return _instances_of(_migrate_legacy_rounds(document, repo_root))


def legacy_round_instances(plan_dir, repo_root=None) -> Dict[int, int]:
    """Legacy round number → the instance id it was migrated to.

    A verdict written before instances existed carries only its round number.
    This map is the one way to say which **instance** such a verdict belongs
    to — and therefore whether it may be reused or counted as "this round's
    own conclusion".

    Verdicts whose round number is not in the map belong to **no** known
    instance: they are neither a reuse source nor a current-round conclusion
    (the safe side is to re-run).
    """
    document = _read_document(scope_file_path(plan_dir))
    _migrate_legacy_rounds(document, repo_root)
    raw = document.get("legacy_round_instances")
    if not isinstance(raw, Mapping):
        return {}
    out: Dict[int, int] = {}
    for key, value in raw.items():
        try:
            out[int(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return out


def previous_round_instance(
    instances: Mapping[Any, Any],
    instance: int,
    *,
    ancestry: Optional[Mapping[Any, bool]] = None,
) -> Optional[int]:
    """The instance that ran immediately before ``instance``.

    "The previous round" is a question about **execution order**, not about
    round numbers: it is the instance right before this one in the order the
    rounds ran.  The instance ids are monotonic and each round takes the
    next one, so that neighbour is the greatest id below ``instance``.

    **Lineage, not sequence.**  ``ancestry`` maps an instance id to
    whether that instance's commit shares a common ancestor with the tree
    the caller is asking about.  When it is given, only instances on the
    **same lineage** qualify — the neighbour is then "the previous
    instance *of this lineage*", which is the only neighbour whose change
    set means anything.  A neighbour from another lineage is not a
    baseline: diffing against it yields the whole tree.

    The map is **injected**, not asked for here: this function stays a
    pure function (it reads no environment, no file, no clock and asks no
    git), and the record layer does the asking.

    ``ancestry`` is ``None`` when the caller could not establish the
    lineage at all (git unavailable).  Then the answer is the execution
    order again — the lineage is enforced where the change set is
    computed, and :func:`changed_files` refuses a baseline that has no
    common ancestor with the head.

    ``None`` when there is none — the first instance ever, or an unknown
    instance.  "No previous round" is the safe side: nothing is reused and
    the round re-runs everything.
    """
    try:
        current = int(instance)
    except (TypeError, ValueError):
        return None
    if current <= 0:
        return None
    below = [
        int(key)
        for key in (instances or {})
        if str(key).lstrip("-").isdigit() and 0 < int(key) < current
    ]
    if not below:
        return None
    if ancestry is None:
        return max(below)
    same = [known for known in below if ancestry.get(known)]
    return max(same) if same else None


def nearest_known_instance_head(
    instances: Mapping[Any, Any],
    instance: int,
    *,
    ancestry: Optional[Mapping[Any, bool]] = None,
) -> Optional[str]:
    """The nearest instance below ``instance`` that knows its own commit.

    The instance-ordered twin of the round-numbered reader: the commits of
    the instances below are still on disk, and the nearest one that knows its
    commit is just as good a baseline as the immediate predecessor would be.

    **Same lineage only.**  ``ancestry`` maps an instance id to whether that
    instance's commit shares a common ancestor with the tree the caller is
    asking about; when it is given, only the instances on that lineage are
    considered, and the nearest of those wins.  The map is injected by the
    caller so this function stays pure.

    Returns ``None`` when no instance below knows its commit — or when
    none of them is on the caller's lineage.  The baseline stays unknown,
    which is the safe side (a full re-run).
    """
    try:
        current = int(instance)
    except (TypeError, ValueError):
        return None
    heads: Dict[int, str] = {}
    for key, record in (instances or {}).items():
        try:
            number = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(record, Mapping):
            continue
        head = record.get("head_sha")
        if isinstance(head, str) and head.strip():
            heads[number] = head.strip()
    for candidate in sorted(heads, reverse=True):
        if candidate >= current:
            continue
        record = instances.get(candidate)
        if isinstance(record, Mapping) and record.get("lineage") == LINEAGE_FOREIGN:
            # 标成 foreign 的实例**不得**再作基线来源（它是另一条血统的记录，
            # 留着只为审计留痕）。
            continue
        if ancestry is not None and not ancestry.get(candidate):
            continue
        return heads[candidate]
    return None


def previous_scoped_instance(
    instances: Mapping[Any, Any],
    instance: int,
    *,
    ancestry: Optional[Mapping[Any, bool]] = None,
) -> Optional[int]:
    """The nearest instance below ``instance`` that **really ran** a round.

    "The previous round" asked twice gets two different answers, and the
    second one is the one that decides whether a conclusion may be
    reused:

    * the **execution order** answers "which instance number came
      before this one" (:func:`previous_round_instance`);
    * this function answers "which instance before this one actually
      measured something".

    They differ whenever an instance number was handed out to a round
    that **never ran** — a round the preflight refused, a worker that
    could not be started.  Such an instance sits on disk with nothing
    but a round number (and possibly the preflight's marker): a
    **placeholder**.  The execution-order answer points at it, the reuse
    judgement then reads an empty bucket out of it and says "there is
    no previous round", so the round that really ran is invisible and
    every conclusion it reached is thrown away.  That is the 2026-12-29
    incident: instance 19 was a placeholder, and 129 verdicts were
    re-run behind it.

    **The qualification: this instance ran.**  The scope writer
    (:func:`record_round_scope`) is the only thing that puts a scope
    field into an instance's record, and it does that when the round
    starts — so a record carrying none of them is a number that was
    handed out and never used.  A record that does carry them is a
    round that began, and its **own** conclusions are the most recent
    ones on disk.

    A round that began but whose commit could **not** be read is still
    that round: it is the previous round, and the fact that its change
    set cannot be computed is reported by the reuse judgement itself
    (``no_round_scope`` — "we do not know what changed"), which is the
    safe side.  Substituting an older round's conclusions for it would
    answer a question nobody asked.

    ``lineage`` must not be ``foreign`` (another lineage's record is
    kept for the audit trail only), and ``ancestry`` filters by
    lineage the same way the baseline reader does.

    A verdict is **not** part of the qualification: a round that ran and
    landed no verdict is still a round that ran, and its absence of a
    verdict is reported by the reuse judgement itself
    (``prev_verdict_missing``), not by pretending the round never
    happened.

    Pure function: the map is injected, no file, no git, no clock.
    ``None`` when nothing below qualifies — the safe side (no reuse).
    """
    try:
        current = int(instance)
    except (TypeError, ValueError):
        return None
    if current <= 0:
        return None
    qualified: List[int] = []
    for key, record in (instances or {}).items():
        try:
            number = int(key)
        except (TypeError, ValueError):
            continue
        if number <= 0 or number >= current:
            continue
        if not isinstance(record, Mapping):
            continue
        if not _SCOPE_INSTANCE_FIELDS.intersection(record):
            # 作用域记录层**从没写过**这一条 —— 实例号发出去了，别的什么
            # 都没写：这一轮没开始。它不是「上一轮」。
            continue
        if record.get("lineage") == LINEAGE_FOREIGN:
            # 另一条血统的记录：留着只为审计留痕，它不作「上一轮」。
            continue
        if ancestry is not None and not ancestry.get(number):
            continue
        qualified.append(number)
    return max(qualified) if qualified else None


def instance_of_verdict(
    verdict: Any,
    legacy_map: Optional[Mapping[int, int]] = None,
    instances: Optional[Mapping[int, Any]] = None,
) -> int:
    """Which round **INSTANCE** a verdict belongs to — 0 when it cannot be told.

    The order is the same on both sides of the handover (the parent that
    writes the sidecar and the worker that reads it), so the two never
    disagree about which round a conclusion belongs to:

    1. the instance the verdict carries itself;
    2. the frozen legacy map — a verdict written before instances existed
       carries only its round number, and the map says which instance that
       round became;
    3. the **one** instance that ran that round number — only when there
       is exactly one, because the same round number can name two
       different rounds once the counter has been reset;
    4. otherwise **0**: the verdict belongs to no known instance, so it is
       neither a reuse source nor a current-round conclusion.  That is the
       safe side: an unplaceable conclusion re-runs rather than speaks.
    """
    if not isinstance(verdict, Mapping):
        return 0
    raw = verdict.get(ROUND_INSTANCE_FIELD)
    if raw is not None:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value
    try:
        round_no = int(verdict.get("round"))
    except (TypeError, ValueError):
        return 0
    if round_no <= 0:
        return 0
    mapped = (legacy_map or {}).get(round_no)
    if mapped:
        try:
            return int(mapped)
        except (TypeError, ValueError):
            return 0
    candidates = [
        int(key)
        for key, record in (instances or {}).items()
        if str(key).lstrip("-").isdigit()
        and isinstance(record, Mapping)
        and record.get("round") == round_no
    ]
    if len(candidates) != 1:
        return 0
    return candidates[0]


def instance_of_round(
    plan_dir, round_number: int, repo_root=None,
) -> int:
    """The instance that ran ``round_number`` — the most recent one, 0 if none.

    The round **number** is not an identity (the counter is reset, so the
    same number names two rounds), but it does say *which* rounds ran.
    The instance ids are monotonic and every round takes the next one, so
    the **most recent** instance recorded for that number is the one that
    ran it last — the same answer :func:`load_round_scope` gives for that
    round's scope record.

    0 when nothing on record ran that round number: the identity is
    unknown, and the safe side is "unknown" (nothing may claim to be that
    round).
    """
    number = int(round_number)
    if number <= 0:
        return 0
    try:
        instances = load_round_instances(plan_dir, repo_root=repo_root)
    except Exception:  # noqa: BLE001 — an unreadable record is "unknown"
        return 0
    candidates = [
        known
        for known, record in instances.items()
        if isinstance(record, Mapping) and record.get("round") == number
    ]
    return max(candidates) if candidates else 0


def allocate_round_instance(
    plan_dir,
    round_number: int,
    *,
    resume: bool = False,
    repo_root=None,
) -> int:
    """The instance id for the round that is about to run.

    Monotonic, and **not** reset by ``reset_rounds``: the counter going back
    to 1 does not make the new round 1 the same round as the old round 1.
    Each round takes the next free id, so the ids double as the execution
    order — which is what "the previous round" is read from.

    ``resume=True`` means "this round continues an interrupted one": the
    instance that round already had is taken again, so the conclusions it
    reached before the interruption stay **its own** and go back to it.

    Returns the instance id (always positive).  The record it writes carries
    the round number as an attribute — the number is *not* the identity.
    """
    number = int(round_number or 0)
    path = scope_file_path(plan_dir)
    document = _read_document(path)
    _migrate_legacy_rounds(document, repo_root)
    instances = _instances_of(document)
    stored = document.setdefault("instances", {})

    if resume:
        # Continuing an interrupted round: the same instance, not a new one.
        candidates = [
            instance
            for instance, record in instances.items()
            if record.get("round") == number
        ]
        if candidates:
            instance = max(candidates)
            stored.setdefault(str(instance), dict(instances[instance]))
            document["version"] = SCOPE_VERSION
            atomic_write_json(path, document, indent=2, ensure_ascii=False)
            return instance

    instance = (max(instances) if instances else 0) + 1
    stored[str(instance)] = {"round": number}
    document["version"] = SCOPE_VERSION
    atomic_write_json(path, document, indent=2, ensure_ascii=False)
    return instance


def release_round_instance(plan_dir, instance: int) -> bool:
    """Give back an instance number that was handed out but never used.

    A round that never ran — the preflight refused it, the worker could
    not be started — still holds an instance number on disk, and the
    record of that instance carries **nothing but a round number**.  That
    record is a **placeholder**: it has no commit, no change set, no
    conclusion.  Left on disk it becomes the next round's "previous
    round" (the execution-order reading of that question), the reuse
    judgement then reads an empty bucket out of it and answers "there is
    no previous round" — so the round that really ran is invisible and
    every conclusion it reached is thrown away.  That is the 2026-12-29
    incident: instance 19 was a placeholder, and 129 verdicts were re-run
    for nothing.

    **Only a placeholder is released.**  An instance that carries any
    other field — ``head_sha`` (the round stood on a tree),
    ``prev_head_sha``, ``changed``, ``lineage``, or the round-start
    preflight's marker (:data:`ROUND_PREFLIGHT_MARKER_KEY`) — is left
    alone and the answer is ``False``.  That matters for a **resumed**
    round: ``resume=True`` hands back the instance the interrupted round
    already had, and a refusal must not erase what that round reached.

    The number is not wasted and no id is skipped: the next
    :func:`allocate_round_instance` takes ``max + 1`` again, so the
    released number is handed out once more.

    Best effort, like every other write in this module: a release that
    cannot land is a warning for the caller, never an exception.
    Returns ``True`` when the placeholder was removed.
    """
    try:
        number = int(instance)
    except (TypeError, ValueError):
        return False
    if number <= 0:
        return False
    path = scope_file_path(plan_dir)
    try:
        document = _read_document(path)
    except Exception:  # noqa: BLE001 — 读不出来就不动它
        return False
    stored = document.get("instances")
    if not isinstance(stored, Mapping):
        return False
    key = str(number)
    record = stored.get(key)
    if not isinstance(record, Mapping):
        return False
    if not _is_placeholder_instance(record):
        # 这一轮跑过（或者还带着预检的标记）—— 它不是空壳，不动它。
        return False

    # 删掉它。``stored`` 是文档里的那一份映射，删键就是删记录。
    del stored[key]
    # 旧视图（按**轮次号**的那份镜像）里若也只躺着同一个空壳，一并拿走 ——
    # 否则实例表空下来时，迁移会把这份镜像当成旧账本搬回实例表（见
    # ``_migrate_legacy_rounds``），空壳就又回来了。镜像里若是一条**跑过**
    # 的记录，那是别的实例的旧视图，不动。
    rounds = document.get("rounds")
    if isinstance(rounds, dict):
        mirror = rounds.get(str(record.get("round")))
        if isinstance(mirror, Mapping) and _is_placeholder_instance(mirror):
            rounds.pop(str(record.get("round")), None)
    document["version"] = SCOPE_VERSION
    try:
        atomic_write_json(path, document, indent=2, ensure_ascii=False)
    except Exception:  # noqa: BLE001 — 写不下去就不算数
        return False
    return True


def _is_placeholder_instance(record: Mapping[Any, Any]) -> bool:
    """Whether a record is a **placeholder** — an instance that never ran.

    A placeholder carries nothing but the round number.  Any other field
    means the round left something behind: its commit (``head_sha``),
    its baseline (``prev_head_sha``), its change set (``changed``), its
    lineage status, or the round-start preflight's marker.  The marker
    is called out on purpose: a round the preflight refused clears its
    marker, but a marker that could **not** be cleared is still there,
    and a record that still carries it must not be taken back.
    """
    if not isinstance(record, Mapping):
        return False
    for field in record:
        if field in _SHELL_INSTANCE_FIELDS:
            continue
        # 任何别的字段都说明这一轮**留下了东西**：它的 commit、它的基线、
        # 它的变更集、它的血统状态，或者轮首预检的标记残留
        # （:data:`ROUND_PREFLIGHT_MARKER_KEY` —— 被拒绝的一轮会撤掉那个
        # 标记，但撤不掉时它还在，那种记录不能收回）。
        return False
    return True


def record_round_scope(
    plan_dir,
    round_number: int,
    *,
    instance: Optional[int] = None,
    head_sha: Optional[str] = None,
    prev_head_sha: Optional[str] = None,
    changed: Iterable[str] = (),
    lineage: Optional[str] = None,
    repo_root=None,
    ancestry: Optional[Mapping[Any, bool]] = None,
) -> None:
    """记下某一轮**实例**的轮次作用域。

    :param plan_dir: plan 目录；记录文件写在它下面。
    :param round_number: 轮次号（1 起）。它只是记录里的一个**属性** ——
        身份是 ``instance``。
    :param instance: 这一轮**实例**的号。不给就从实例号里找：这一轮已经
        有过实例（同一轮重写记录）就用它，否则发一个新的（单调递增，
        计数器重置不影响它）。
    :param head_sha: 本轮的 commit。``None`` = 读不出来（见
        :func:`current_head_sha`）—— 记下来是"不知道"，不是"没有改动"。
    :param prev_head_sha: **上一个实例**的 commit。不给就从记录里上一个
        实例取；那个实例不在记录里 → 就近回落 → 仍没有 → ``None``。
    :param changed: 本轮变更集（diff ∪ 脏文件，见 :func:`changed_files`）。
    :param lineage: 这条基线的**血统状态**（:data:`LINEAGE_VERIFIED` 等
        三个词表成员之一）。不给就由 ``repo_root`` 与 ``head_sha`` 判定。
    :param repo_root: 判定血统与迁移时问的仓库。给了就能问出基线是不是
        同血统；不给就只能记"未验证"。
    :param ancestry: 实例号 → 与本轮是不是同血统。由调用方问 git 后注入
        （这个模块的判定内核不碰 git）；给了就只接受同血统的候选。

    **按实例合并写入**：同一 plan 目录多次调用只改那一个实例的记录，
    其它实例原样保留。轮次号重复不再互相覆盖 —— 旧周期的第 3 轮与新周期
    的第 3 轮是**两条**记录。

    **原子写**：整份文档写到临时文件再 ``os.replace`` 换过去（走
    :func:`utils.atomic_io.atomic_write_json`），所以读者要么看到旧文档，
    要么看到新文档，不会看到半截 JSON。

    基线的来源有两条路：

    * **就近回落** —— 上一个实例不在记录里、或它没有 ``head_sha`` 时，
      基线取「实例号小于它的最近一个知道自己 commit 的实例」（见
      :func:`nearest_known_instance_head`）。**只在同血统内就近** ——
      ``ancestry`` 给了就只认同血统的候选。一个都没有 → 基线保持未知
      （``None``），读侧因此全量重跑 —— 安全的一侧。
    * **幂等保留** —— 这一实例的记录**已经带着基线**、而这次调用没给
      基线时，旧基线**留着**：一次重写不该把一份已经算好的基线抹成
      「没有基线」，那会让这一轮从「可算变更集」退回到「全量重跑」。
      **但只对 ``lineage="verified"`` 的基线保留**：一份没验过血统的基线
      （比如从 v1 账本搬过来的）正是把错误钉死的东西，保留它等于让同一
      个错误一直传下去。明确给了 ``prev_head_sha`` 的调用照旧以调用方
      为准。
    """
    number = int(round_number)
    path = scope_file_path(plan_dir)

    document = _read_document(path)
    _migrate_legacy_rounds(document, repo_root)
    instances = _instances_of(document)
    stored = document.setdefault("instances", {})

    if instance is None:
        # 同一轮重写记录 → 沿用它已经有的实例；否则发一个新的。
        existing = [
            known
            for known, record in instances.items()
            if record.get("round") == number
        ]
        instance = max(existing) if existing else (
            (max(instances) if instances else 0) + 1
        )
    instance = int(instance)

    entry = dict(instances.get(instance) or {})
    entry["round"] = number
    entry["head_sha"] = head_sha

    if prev_head_sha is None:
        # 这一实例自己的记录已经带着基线 → 留着它，**但只留已验过血统的**。
        kept = entry.get("prev_head_sha")
        if (
            isinstance(kept, str)
            and kept.strip()
            and entry.get("lineage") == LINEAGE_VERIFIED
        ):
            prev_head_sha = kept.strip()
    if prev_head_sha is None:
        # 上一个**实例**的 head_sha 是这一轮基线的来源；上一个实例不在
        # 记录里 → 就近回落（只在同血统内就近）。
        previous = previous_round_instance(instances, instance, ancestry=ancestry)
        if previous is not None:
            previous_record = instances.get(previous) or {}
            candidate = previous_record.get("head_sha")
            if (
                isinstance(candidate, str)
                and candidate.strip()
                and previous_record.get("lineage") != LINEAGE_FOREIGN
            ):
                prev_head_sha = candidate.strip()
        if prev_head_sha is None:
            prev_head_sha = nearest_known_instance_head(
                instances, instance, ancestry=ancestry,
            )

    status = lineage
    if status is None:
        status = _classify_baseline(repo_root, prev_head_sha, head_sha)
    if status not in (LINEAGE_VERIFIED, LINEAGE_UNVERIFIED, LINEAGE_FOREIGN):
        status = LINEAGE_UNVERIFIED

    if prev_head_sha is not None:
        entry["prev_head_sha"] = prev_head_sha
    else:
        entry.pop("prev_head_sha", None)
    entry["lineage"] = status
    change_list = list(merge_change_sets(changed))
    if change_list:
        entry["changed"] = change_list
    else:
        entry.pop("changed", None)

    stored[str(instance)] = entry
    # 旧视图：按**轮次号**的一份镜像。轮次号会重复，所以它不是权威 ——
    # 权威是 ``instances``。留着它是为了读旧文件的人还能认得这份记录。
    rounds = document.get("rounds")
    if not isinstance(rounds, dict):
        rounds = {}
        document["rounds"] = rounds
    rounds[str(number)] = dict(entry)
    document["version"] = SCOPE_VERSION
    atomic_write_json(path, document, indent=2, ensure_ascii=False)


def load_round_scope(
    plan_dir, round_number: int, repo_root=None,
) -> Optional[Dict[str, Any]]:
    """读回某一轮的轮次作用域；读不出来返回 ``None``。

    按**轮次号**问，按**实例**存：同一个轮次号可能有两轮（计数器重置过），
    这里返回**最近的那一个实例**（实例号最大的那个）—— 它才是最近跑过
    那一轮的那一轮。

    ``None`` 的四种情形：文件不存在、JSON 坏了、文件里没有记录、那一轮
    没有记录。

    **不做跨轮回落**：问第 3 轮却拿第 2 轮顶替，等于凭空造出一个变更集 ——
    那比"没有"危险得多（"没有"会被读成"这轮全量跑"，凭空造的会被读成
    "只改了这些"）。
    """
    number = int(round_number)
    path = scope_file_path(plan_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        document = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(document, dict):
        return None
    instances = _instances_of(_migrate_legacy_rounds(document, repo_root))
    if instances:
        candidates = [
            known
            for known, record in instances.items()
            if record.get("round") == number
        ]
        if not candidates:
            return None
        return dict(instances[max(candidates)])
    rounds = document.get("rounds")
    if not isinstance(rounds, dict):
        return None
    entry = rounds.get(str(number))
    if not isinstance(entry, dict):
        return None
    return entry


def load_round_scopes(plan_dir, repo_root=None) -> Dict[int, Dict[str, Any]]:
    """读回**每一轮**的轮次作用域（轮次号 → 那一轮**最近**的记录）。

    这是按**轮次号**问的视图。轮次号会重复（计数器被重置过），所以同一个
    轮次号可能有两轮 —— 这里返回**最近跑过的那一个**（实例号最大的那个）。
    要按**身份**问，用 :func:`load_round_instances`。

    读不出来（文件不存在 / JSON 坏了 / 没有记录）→ 空字典：
    「一条记录都没有」和「记录坏了」在复用判据那里是同一件事 —— 没有基线，
    一律不复用。

    与 :func:`load_round_scope` 一样**不做跨轮回落**：表里没有的那一轮就是
    没有，别的轮次不顶替它。
    """
    path = scope_file_path(plan_dir)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    try:
        document = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(document, dict):
        return {}
    instances = _instances_of(_migrate_legacy_rounds(document, repo_root))
    if instances:
        out: Dict[int, Dict[str, Any]] = {}
        for instance in sorted(instances):
            record = instances[instance]
            try:
                number = int(record.get("round"))
            except (TypeError, ValueError):
                continue
            if number <= 0:
                continue
            out[number] = dict(record)
        return out
    rounds = document.get("rounds")
    if not isinstance(rounds, dict):
        return {}
    out = {}
    for key, entry in rounds.items():
        try:
            number = int(key)
        except (TypeError, ValueError):
            continue
        if number <= 0 or not isinstance(entry, dict):
            continue
        out[number] = entry
    return out