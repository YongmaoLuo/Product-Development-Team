"""范围的内容指纹 —— 「它负责的那一片**现在**还是不是它被验证过的那一片」。

跨轮复用要回答的是**同一个问题**的两版：

* 变更集那一版问「这一轮改到的东西落在我负责的范围里吗」；
* 内容指纹这一版问「我负责的那些文件**现在**的内容，还和我被验证时一样吗」。

第二版更贴切。用户要的是「**之前都校验过了，后面只是确认没改掉**」——
那说的正是**内容**没变，而不是「提交里没提到它」。变更集是**提交**粒度的
（而且只看已提交的那部分），内容指纹是**字节**粒度的：工作区里没提交的改动、
被重新格式化的文件、换行的文件，它都看得见。

指纹住在**裁决**上（:data:`SCOPE_DIGESTS_FIELD`）：它说的是「这条结论是在
哪一份内容上挣来的」，而结论就是那份内容的载体。写侧盖一次（``PASSED``
时），读侧比一次 —— 两条复用路径（播种 / 预判）读的是**同一份**事实。

**没有指纹 = 不可比 = 不复用**（fail closed）：一份没有指纹的结论「不能证明
它是在哪一份内容上挣来的」，拿它替这一轮说话就是在替一份身份不明的内容
背书。旧结论（指纹这个字段出现之前写的）走**重建**：它身上带着判定时那棵
树的 ``head_sha``，那份树上的同一批文件的内容指纹可以**重新算出来** ——
于是旧结论照样能被内容比对管住，而不是"没指纹就一律放行"。

这份模块只回答「内容变没变」，不回答「范围齐不齐」「定义变没变」——
那两条各有各的判据（:func:`verification_round_scope.covers_missing_reason`
与 :meth:`verification_executor.VerificationExecutor._definition_still_matches`）。
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Sequence, Tuple

#: 裁决里存「范围内容指纹」的字段名。
#:
#: 值是 ``{仓库相对路径: sha256}`` —— **逐个文件**记，而不是一个汇总摘要：
#: 逐个记才能在内容变了的时候**点名**是哪一条文件变了（理由读得出来），
#: 汇总摘要只能回答"变了"。
SCOPE_DIGESTS_FIELD = "scope_digests"

#: 复用被拒：这条结论**没有**内容指纹，也没有能重建它的树。
#:
#: 「不可比」不是「可以复用」—— 没有指纹就答不出「内容变没变」，
#: 答不出来的那一侧是**不复用**（fail closed）。
REUSE_REASON_SCOPE_FINGERPRINT_MISSING = "scope_fingerprint_missing"

#: 复用被拒：范围**变了**（这一轮的范围与当初记指纹的那份对不上）。
#:
#: 范围变了意味着「这条结论负责的那一片」已经是另一片了 —— 拿它替现在
#: 这片说话就是替另一件事背书。指纹按文件比，所以范围一变就说不出
#: 「哪些文件比过了」。
REUSE_REASON_SCOPE_FINGERPRINT_NOT_COMPARABLE = "scope_fingerprint_not_comparable"

#: 复用被拒：范围里的某个文件**现在读不出来**（没了 / 读不了）。
#:
#: 后面跟那条路径（``scope_fingerprint_file_missing:<path>``）。
REUSE_REASON_SCOPE_FINGERPRINT_FILE_MISSING = "scope_fingerprint_file_missing"

#: 复用被拒：范围里的某个文件**内容变了**。
#:
#: 后面跟那条路径（``scope_fingerprint_changed:<path>``）。
REUSE_REASON_SCOPE_FINGERPRINT_CHANGED = "scope_fingerprint_changed"

#: 问 git 的超时（秒）。问不出来就当"不知道"，不能让一轮验证卡在一个不响
#: 的 git 上。
_GIT_TIMEOUT_SECONDS = 20

#: 读一个文件时的分块大小（字节）。指纹按块读 —— 一次读进内存一整个仓库
#: 的文件不是这一层该干的事。
_CHUNK_BYTES = 1 << 20


def file_digest(path: str, project_root: Any) -> Optional[str]:
    """一个文件的 sha256（十六进制）。

    读不出来（不存在 / 不是文件 / 权限不足 / 是目录）→ ``None``：
    「读不出来」是一个合法答案 —— 调用方按"不可比"处理，不猜。

    :param path: 仓库相对路径（正斜杠）。
    :param project_root: 项目树根。
    """
    if not path or project_root is None:
        return None
    try:
        root = Path(str(project_root))
        target = root / str(path)
        if not target.is_file():
            return None
        digest = hashlib.sha256()
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_CHUNK_BYTES), b""):
                digest.update(chunk)
    except (OSError, ValueError):
        return None
    return digest.hexdigest()


def scope_digests(
    paths: Iterable[str], project_root: Any,
) -> Dict[str, str]:
    """一组路径 → ``{路径: sha256}``（只含**读得出来**的那些）。

    读不出来的路径**不进这张表** —— 表里有的就是"比过了"的，"比不了"的
    不在表里，调用方据此知道"有一条比不了"（不可比 → 不复用）。
    """
    digests: Dict[str, str] = {}
    for path in paths or ():
        if not isinstance(path, str) or not path:
            continue
        digest = file_digest(path, project_root)
        if digest is not None:
            digests[path] = digest
    return digests


def scope_digests_at_commit(
    project_root: Any, commit: str, paths: Iterable[str],
) -> Dict[str, str]:
    """某个 commit 上这些路径的**内容**指纹。

    这是**重建**旧结论指纹的手段：旧结论没有 ``scope_digests``，但它带着
    判定时那棵树的 ``head_sha`` —— 那棵树上同一批文件的内容可以重新算出来，
    于是旧结论照样能被内容比对管住。

    一次 ``git cat-file --batch`` 读多个 blob（一次进程、一次往返）——
    逐个 ``git show`` 在几十条验证点的范围面前太慢。

    问不出来（不是仓库 / 没有那个 commit / git 没装 / 超时）→ 空表：
    调用方按"没有指纹"处理（fail closed）。
    """
    wanted = [
        path for path in (paths or ())
        if isinstance(path, str) and path
    ]
    if not wanted or not commit or project_root is None:
        return {}
    request = "".join(f"{commit}:{path}\n" for path in wanted)
    try:
        proc = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=str(project_root),
            input=request.encode("utf-8"),
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    data = proc.stdout or b""
    digests: Dict[str, str] = {}
    offset = 0
    for path in wanted:
        newline = data.find(b"\n", offset)
        if newline < 0:
            break
        header = data[offset:newline].decode("utf-8", "replace").split()
        offset = newline + 1
        # "<oid> blob <size>" 是有的；"<input> missing" 与 "<oid> tree <size>"
        # （路径当时是个目录）都没有内容可读 —— 跳过。
        if len(header) < 3 or header[1] != "blob":
            continue
        try:
            size = int(header[2])
        except (TypeError, ValueError):
            continue
        content = data[offset:offset + size]
        offset += size + 1  # blob 后面还有一个换行
        digests[path] = hashlib.sha256(content).hexdigest()
    return digests


def compare_scope_digests(
    recorded: Any,
    covers: Sequence[str],
    project_root: Any,
    *,
    fallback_commit: str = "",
) -> Tuple[bool, Optional[str]]:
    """范围的内容**现在**还对得上吗？→ ``(对得上, 理由)``。

    对得上 → ``(True, None)``；对不上 → ``(False, 理由)``，理由是上面那
    几个 ``REUSE_REASON_SCOPE_FINGERPRINT_*`` 之一（后面可能跟一条路径）。

    判据（一条一条都要过）：

    0. **有树才判** —— 没有项目树根就答不出"内容是什么"，这条判据**不适用**
       （与范围存在性判定同一口径：内核答不出来时不替调用方猜）。生产上执行器
       一定带着项目树（``verification_agent`` 建它时传 ``project_dir``），所以
       这一条只影响"没有树可读"的执行器。
    1. **范围非空** —— 空范围由"缺范围"那条判据负责，这里不重复回答；
    2. **有指纹可比** —— 记着的指纹（``recorded``）优先；没有就用
       ``fallback_commit``（结论身上那棵判定时的树）**重建**一份；两者都
       没有 → **不可比** → 不复用；
    3. **指纹里的文件还在范围里** —— 范围缩小了（有一条当初验过的文件已经
       不归这条验证点管了）→ **不可比** → 不复用。范围**变大**不拦：多出来
       的文件要么是这一轮新加的（变更集看得见），要么是仓库不跟踪的构建产物
       （与结论无关）。
    4. **每个文件都还在** —— 现在读不出来 → 不复用（点名那条路径）；
    5. **每个文件的内容都没变** —— 变了 → 不复用（点名那条路径）。

    :param recorded: 裁决上记着的指纹（``{路径: sha256}``；没有 → 空）。
    :param covers: 当前的范围（仓库相对路径）。
    :param project_root: 项目树根。
    :param fallback_commit: 结论身上那棵**判定时**的树（``head_sha``）——
        指纹缺失时用它重建。
    """
    scope = tuple(
        path for path in (covers or ())
        if isinstance(path, str) and path
    )
    if not scope:
        # 没有范围 —— "缺范围"那条判据回答它，这里不越权。
        return True, None
    if project_root is None:
        # 没有树 → 答不出"内容是什么" → 这条判据**不适用**（与范围存在性
        # 判定同一口径：内核答不出来时不替调用方猜）。
        return True, None

    digests: Dict[str, str] = {}
    if isinstance(recorded, dict):
        digests = {
            str(path): str(value)
            for path, value in recorded.items()
            if isinstance(path, str) and path and isinstance(value, str) and value
        }
    if not digests:
        # 旧结论没有指纹：用它判定时那棵树重建一份。
        digests = scope_digests_at_commit(project_root, fallback_commit, scope)
        if not digests:
            return False, REUSE_REASON_SCOPE_FINGERPRINT_MISSING

    if not set(digests) <= set(scope):
        # 范围缩小了：当初验过的那条文件已经不归这条验证点管了 —— 比的不是
        # 同一件事。
        return False, REUSE_REASON_SCOPE_FINGERPRINT_NOT_COMPARABLE

    for path in sorted(digests):
        current = file_digest(path, project_root)
        if current is None:
            return False, f"{REUSE_REASON_SCOPE_FINGERPRINT_FILE_MISSING}:{path}"
        if current != digests[path]:
            return False, f"{REUSE_REASON_SCOPE_FINGERPRINT_CHANGED}:{path}"
    return True, None


__all__ = [
    "REUSE_REASON_SCOPE_FINGERPRINT_CHANGED",
    "REUSE_REASON_SCOPE_FINGERPRINT_FILE_MISSING",
    "REUSE_REASON_SCOPE_FINGERPRINT_MISSING",
    "REUSE_REASON_SCOPE_FINGERPRINT_NOT_COMPARABLE",
    "SCOPE_DIGESTS_FIELD",
    "compare_scope_digests",
    "file_digest",
    "scope_digests",
    "scope_digests_at_commit",
]
