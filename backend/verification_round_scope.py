"""轮次作用域：本轮能不能复用上一轮 verdict 的纯函数判定。

为什么要有这个模块
------------------
验证点（VP）的 verdict 是一次复核的**结论**：它对"被复核的那份代码"负责，
不对"某一次运行"负责。历史实现把 verdict 存成一个不带轮次的列表，执行器按
``vp_id`` 去查 —— 于是上一轮 PASSED 的验证点在这一轮被当成"已经跑过"而直接
跳过：实测 27 个 VP 只跑了 7 个，却报出 27 条结果。

复用不是不能做，但**必须说得出凭什么**。本模块把"凭什么"写成四条可判定的
条件（:func:`may_reuse`），让执行器与编排器引用同一份口径：

1. 上一轮该 VP 的状态是 ``PASSED``；
2. 该 VP 声明了非空的 ``covers_paths``（它负责的范围）；
3. 本轮变更集与该范围**不相交**；
4. 本轮变更集不碰任何**共享面**。

四条全真才允许复用；任何一条为假 → 本轮真跑。默认是"真跑" —— 复用是例外，
例外必须能被这四条复核出来。

共享面
------
有些文件一改，几乎所有验证点的结论都可能失效（状态机、提示词、跑测试的脚本、
CI 工作流）。碰了它们就全量重跑，不再逐个判断范围。清单见
:data:`SHARED_SURFACE_PREFIXES`，逐字固定：目录项带尾斜杠（用 ``startswith``
匹配），文件项不带（用相等匹配）。

范围从哪来
----------
``covers_paths`` 是 VP 自己的属性，由它对应任务的 ``files_to_modify`` 派生
（见 :func:`covers_paths_for_files`），不允许模型自由发明路径 —— 否则"范围"
就成了模型说了算的事，复用判据随之失效。没有范围的 VP 每轮重跑。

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
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from utils.atomic_io import atomic_write_json

__all__ = [
    "COVERS_MISSING_REASON",
    "COVERS_PATH_NOT_FOUND_REASON",
    "SCOPE_FILE_NAME",
    "SCOPE_VERSION",
    "SHARED_SURFACE_PREFIXES",
    "changed_files",
    "covers_area_known",
    "covers_missing_reason",
    "covers_path_not_found",
    "covers_paths_for_files",
    "current_head_sha",
    "is_shared_surface",
    "load_round_scope",
    "load_round_scopes",
    "may_reuse",
    "merge_change_sets",
    "nearest_known_head",
    "normalise_prefix",
    "parse_porcelain",
    "record_round_scope",
    "scope_file_path",
]


#: 共享面清单（改动即全量重跑）。
#:
#: 目录项带尾斜杠、文件项不带 —— 匹配规则由这个约定决定：目录项用
#: ``startswith``，文件项用相等。清单逐字固定，改它需要一次显式的决定，
#: 不是"顺手补一条"。
SHARED_SURFACE_PREFIXES: Tuple[str, ...] = (
    "backend/state_machine/",
    "backend/phase_vocabulary.py",
    "backend/prompts.py",
    "scripts/run_tests.sh",
    "scripts/ci_gha.sh",
    ".github/workflows/",
)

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
    """
    if not prefix or not path:
        return False
    if path == prefix:
        return True
    return path.startswith(prefix + "/")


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
            if not (root / str(prefix)).exists():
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
        head = str(prefix).split("/", 1)[0].strip()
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


def covers_paths_for_files(files: Iterable[str]) -> Tuple[str, ...]:
    """从文件清单派生 ``covers_paths``：文件所在的目录，去重且保序。

    哨兵值（"这个任务不改文件" / "作者没能列出要改哪些文件"）不是路径，跳过。
    仓库根目录下的文件没有目录前缀 —— 它不属于任何子目录范围，因此不产生
    范围；没有范围的验证点每轮重跑，这是安全的一侧。
    """
    prefixes: List[str] = []
    for raw in files or ():
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text or text in _SENTINELS:
            continue
        path = _normalise_one(text)
        if not path:
            continue
        parent = path.rsplit("/", 1)[0] if "/" in path else ""
        if not parent:
            continue
        prefixes.append(parent)
    return _dedupe(prefixes)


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


def is_shared_surface(path: str) -> bool:
    """路径是否落在共享面上（改动即全量重跑）。

    清单里的目录项用 ``startswith`` 匹配、文件项用相等匹配。
    """
    text = _normalise_one(path) if isinstance(path, str) else ""
    if not text:
        return False
    for entry in SHARED_SURFACE_PREFIXES:
        if entry.endswith("/"):
            if text.startswith(entry):
                return True
        elif text == entry:
            return True
    return False


def may_reuse(
    prev_status: str,
    covers_paths: Sequence[str],
    changed: Sequence[str],
    shared_hit: bool,
    *,
    project_root: Any = None,
) -> bool:
    """本轮能否复用上一轮该 VP 的 verdict：四条判据全真才复用。

    :param prev_status: 上一轮该 VP 的状态。必须是 ``PASSED`` —— ``SKIPPED``
        只在本轮内有效，不参与跨轮复用。
    :param covers_paths: 该 VP 声明的范围（前缀）。为空 → 一律重跑；形状
        认不出来（数字、字典…）同样按"没有范围"处理，**不抛异常**。
    :param changed: 本轮变更集（相对上一轮）。形状认不出来 → 同样拒绝复用
        （"不知道变了什么"答不出"范围够不够小"）。
    :param shared_hit: 变更集是否命中共享面。调用方按
        ``any(is_shared_surface(p) for p in changed)`` 预算好传进来；本函数
        还会自己复核一遍 —— 参数传错时不会静默放行。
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
    """
    if shared_hit:
        return False
    if str(prev_status or "").strip() != "PASSED":
        return False

    covers = _effective_covers(covers_paths)
    if not covers:
        return False
    if _cover_path_not_found(covers, project_root) is not None:
        # 范围指向树内不存在的路径 → 没有可用的范围 → 不复用（fail closed）。
        return False

    changes = _safe_changes(changed)
    if changes is None:
        # 变更集读不出来 → 答不出"范围够不够小" → 不复用（安全的一侧）。
        return False
    if any(is_shared_surface(path) for path in changes):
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
    shared_hit: bool,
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
      变更集命中共享面或与范围相交、变更集读不出来）。

    范围形状认不出来（数字、字典、集合…）按**缺范围**处理，且**不抛异常**
    —— 畸形持久化输入必须走到"拒绝"这一侧，而不是把执行器带崩。

    其余三个入参（状态、变更集、共享面命中）不影响本函数的答案：它只回答
    "范围在不在"。它们留在签名里，是为了让调用方能把同一组实参同时交给
    :func:`may_reuse` 与本函数 —— 两边读到的必须是同一份事实。

    :param project_root: 项目树根（**可选**）。给了它就多判一条"路径存不
        存在"；不给 → 答不了这个问题，判据只到"范围齐不齐"。
    """
    covers = _effective_covers(covers_paths)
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
SCOPE_VERSION = 1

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


def changed_files(repo_root, prev_head_sha, head_sha) -> Tuple[str, ...]:
    """本轮变更集：两个 commit 之间的 diff ∪ 工作区的脏文件。

    diff 回答"这两轮之间提交了什么"，脏文件回答"还有哪些改动没提交"。
    两者都要：只看 diff 会漏掉没提交的工作区改动，只看脏文件会漏掉上一轮
    里已经提交过的改动。

    重命名按"删除 + 新增"记（``--no-renames``）：文件从 X 搬到 Y，X 的内容
    变了（少了）、Y 的内容变了（多了），两个路径都要进变更集 —— 只记新路径
    会让覆盖 X 的验证点以为"我没被碰过"。

    任一 sha 未知（``None`` 或空串）→ 变更集**未知**，返回空元组。空变更集
    在这里的含义是"不知道变了什么"，不是"什么都没变"。
    """
    if not prev_head_sha or not head_sha:
        return ()

    diff_output = _git_output(
        ["diff", "--no-renames", "--name-only", prev_head_sha, head_sha],
        repo_root,
    )
    diff_paths = _paths_from_lines(diff_output)

    # ``--no-optional-locks``:``git status`` 会去拿 index 的可选锁来刷新
    # stat 缓存。这棵树可能有别的进程在写，替它拿锁就是干扰 —— 而这个探测
    # 要回答的恰恰是"有没有人在改这棵树"。
    status_output = _git_output(
        ["--no-optional-locks", "status", "--porcelain"], repo_root
    )
    dirty_paths = parse_porcelain(status_output) if status_output is not None else ()

    return merge_change_sets(diff_paths, dirty_paths)


def _read_document(path: Path) -> Dict[str, Any]:
    """读回记录文件；读不出来或坏了就当空文档。

    写的时候会把整份文档重写一遍，所以"当空文档"意味着从这一轮重新记 ——
    旧的历史就此丢失，但那份历史本来就是坏文件，git 里的事实还在。
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {"version": SCOPE_VERSION, "rounds": {}}
    try:
        document = json.loads(raw)
    except (ValueError, TypeError):
        return {"version": SCOPE_VERSION, "rounds": {}}
    if not isinstance(document, dict):
        return {"version": SCOPE_VERSION, "rounds": {}}
    return document


def nearest_known_head(rounds: Mapping[Any, Any], number: int) -> Optional[str]:
    """The nearest round below ``number`` that knows its own commit.

    2026-12-23 (defect 4).  A round's baseline (``prev_head_sha``) used to
    come from round N-1 **only**.  When N-1 was missing (or knew no commit)
    the baseline was ``None`` — "unknown" — and the round's own record was
    written without one, which makes every later reader fall back to a
    full re-run.  But the commits of the rounds below are still on disk: the
    nearest round below N that knows its commit is just as good a baseline
    (it is the same tree, a few commits earlier), and it keeps the change
    set computable instead of throwing it away.

    ``rounds`` is the record table — either the raw ``{"<n>": {...}}`` shape
    the document holds or the decoded ``{n: {...}}`` shape
    :func:`load_round_scopes` returns.  Both are accepted: the key is the
    round number either way.

    Returns ``None`` when no round below N knows its commit — the baseline
    stays unknown, which is the safe side (a full re-run).
    """
    heads: Dict[int, str] = {}
    for key, record in (rounds or {}).items():
        try:
            round_no = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        head = record.get("head_sha")
        if isinstance(head, str) and head.strip():
            heads[round_no] = head.strip()
    for candidate in range(int(number) - 1, 0, -1):
        head = heads.get(candidate)
        if head:
            return head
    return None


def record_round_scope(
    plan_dir,
    round_number: int,
    *,
    head_sha: Optional[str],
    prev_head_sha: Optional[str] = None,
    changed: Iterable[str] = (),
) -> None:
    """记下某一轮的轮次作用域。

    :param plan_dir: plan 目录；记录文件写在它下面。
    :param round_number: 轮次号（1 起）。
    :param head_sha: 本轮的 commit。``None`` = 读不出来（见
        :func:`current_head_sha`）—— 记下来是"不知道"，不是"没有改动"。
    :param prev_head_sha: 上一轮的 commit。不给就从 ``rounds`` 里上一轮的
        记录取；那一轮不在记录里 → ``None``。
    :param changed: 本轮变更集（diff ∪ 脏文件，见 :func:`changed_files`）。

    **合并写入**：同一 plan 目录多次调用只往 ``rounds`` 里加/改那一轮，
    其它轮原样保留。

    **原子写**：整份文档写到临时文件再 ``os.replace`` 换过去（走
    :func:`utils.atomic_io.atomic_write_json`），所以读者要么看到旧文档，
    要么看到新文档，不会看到半截 JSON。

    2026-12-23（缺陷 4）：基线的来源有两条路。

    * **就近回落** —— 上一轮（N−1）不在记录里、或它没有 ``head_sha`` 时，
      基线取「轮号小于 N 的最近一个知道自己 commit 的轮次」（见
      :func:`nearest_known_head` 的说明）。一个都没有 → 基线保持未知
      （``None``），读侧因此全量重跑 —— 安全的一侧。
    * **幂等保留** —— 这一轮（N）的记录**已经带着基线**、而这次调用没给
      基线时，旧基线**留着**：一次重写不该把一份已经算好的基线抹成
      「没有基线」，那会让这一轮从「可算变更集」退回到「全量重跑」。
      明确给了 ``prev_head_sha`` 的调用照旧以调用方为准。
    """
    number = int(round_number)
    path = scope_file_path(plan_dir)

    document = _read_document(path)
    rounds = document.get("rounds")
    if not isinstance(rounds, dict):
        rounds = {}
        document["rounds"] = rounds

    if prev_head_sha is None:
        # 2026-12-23（缺陷 4）：这一轮自己的记录已经带着基线 → 留着它。
        # 「重写一次就把基线抹掉」会让这一轮退化成全量重跑，而调用方
        # 并没有要求换基线。
        existing = rounds.get(str(number))
        if isinstance(existing, dict):
            kept = existing.get("prev_head_sha")
            if isinstance(kept, str) and kept.strip():
                prev_head_sha = kept.strip()
    if prev_head_sha is None:
        # 上一轮的 head_sha 是这一轮 prev_head_sha 的唯一来源；上一轮不在
        # 记录里 → 就近回落（2026-12-23，缺陷 4）。
        previous = rounds.get(str(number - 1))
        if isinstance(previous, dict):
            candidate = previous.get("head_sha")
            if isinstance(candidate, str) and candidate.strip():
                prev_head_sha = candidate.strip()
        if prev_head_sha is None:
            prev_head_sha = nearest_known_head(rounds, number)

    entry: Dict[str, Any] = {"round": number, "head_sha": head_sha}
    if prev_head_sha is not None:
        entry["prev_head_sha"] = prev_head_sha
    change_list = list(merge_change_sets(changed))
    if change_list:
        entry["changed"] = change_list

    rounds[str(number)] = entry
    document["version"] = SCOPE_VERSION
    atomic_write_json(path, document, indent=2, ensure_ascii=False)


def load_round_scope(plan_dir, round_number: int) -> Optional[Dict[str, Any]]:
    """读回某一轮的轮次作用域；读不出来返回 ``None``。

    ``None`` 的四种情形：文件不存在、JSON 坏了、文件里没有 ``rounds`` 键、
    那一轮不在 ``rounds`` 里。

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
    rounds = document.get("rounds")
    if not isinstance(rounds, dict):
        return None
    entry = rounds.get(str(number))
    if not isinstance(entry, dict):
        return None
    return entry


def load_round_scopes(plan_dir) -> Dict[int, Dict[str, Any]]:
    """读回**每一轮**的轮次作用域（轮次号 → 那一轮的记录）。

    2026-12-23（缺陷 4）。:func:`load_round_scope` 一次问一轮，而复用判据
    现在要问的是「**哪些**轮次」—— 轮次计数器被重置之后（2026-12-23 的
    content-hub 现场：计数器回到 1，而 2、3 两轮都还在盘上），「本轮」这个
    数字不再是最新的那个轮次号，按数字区间扫就会漏掉真正的候选轮次。

    所以这里给出**整张表**：读的人自己决定哪些轮次是候选，顺序由读的人
    定（复用判据按轮号从高到低）。

    读不出来（文件不存在 / JSON 坏了 / 没有 ``rounds`` 键）→ 空字典：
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
    rounds = document.get("rounds")
    if not isinstance(rounds, dict):
        return {}
    out: Dict[int, Dict[str, Any]] = {}
    for key, entry in rounds.items():
        try:
            number = int(key)
        except (TypeError, ValueError):
            continue
        if number <= 0 or not isinstance(entry, dict):
            continue
        out[number] = entry
    return out