"""``full_ci`` 判据的**语义**审计（2026-12-14）。

这条模块接替什么
----------------
2026-11-09（VP-025）在 :func:`verification_plan_delta.vp_definition_gaps`
里加过一条**名字匹配**规则：``expected_result`` 点名的每个 ``*.sh`` /
``*.py`` 脚本名，必须出现在 ``ci_entry`` 的脚本集合里；缺一个就报一条
``vp_definition_gap_code_ci_entry_script_mismatch`` 的 gap。

那是一条**代理指标** —— 它比的是**名字**，不是"入口真的在跑哪件事"，于是
两个方向都会出错：

* **误报**：入口经 ``exec`` / ``source`` 把活儿转交给另一个脚本时，那个脚本
  的名字**不在** ``ci_entry`` 里，转交却是真的。VP-013 就是这么被拦的：
  ``ci_entry`` 是 ``bash scripts/ci_gate.sh``，而
  ``scripts/ci_gate.sh`` 的正文第 24-25 行就是
  ``exec bash "${SCRIPT_DIR}/ci_gha.sh" "$@"`` —— 验收文本点名的
  ``scripts/ci_gha.sh`` 正是这条转交链的下游，却因为名字不在入口里而被判
  "缺脚本"。
* **漏报**：同名空脚本（文件在、内容空）、``expected_result`` 压根不写
  脚本名、或者只用注释提一句 —— 规则一个字都拦不住。

所以 2026-12-14 用户裁定：**删掉名字匹配，改成读脚本正文的语义审计**。

这个模块做什么
--------------
两件事，**纯逻辑与网络调用分开**：

* :func:`collect_ci_entry_scripts` —— **纯读盘**：从 ``ci_entry`` 找出
  repo-relative 的入口脚本，沿 ``exec`` / ``source`` 的委托链往下跟
  1-2 层，把每个脚本的正文（带行号）收集起来。不联网、不判对错。
* :func:`audit_full_ci_definition` —— **一次 LLM 调用**：把收集到的正文
  连同 ``title`` / ``expected_result`` 交给审计模型，判"这条入口真的在验
  它声称的事"。

判定口径
--------
* 只有**明确** ``consistent: false`` **且**带至少一条 ``file:line`` 引用
  才产出 gap（:func:`audit_gap`）。
* ``true`` / ``null`` / ``false`` 但没引用 / 调用失败 / 超时 —— 一律
  **fail-open**：不拦，只记日志。
* 注释**不是**证据（这一条写进了提示词，不靠代码保证）。

为什么 fail-open
----------------
这条审计跑在**每条** ``full_ci`` 判据的**分派**前面，一次 provider 调用。
它判错的方向不对称：

* 误报（把一条好判据拦下）会让一条本来能跑的验证变成 BLOCKED，整轮少一条
  证据 —— 代价是**丢证据**；
* 漏报（放过一条坏判据）只是少抓一个缺陷 —— 代价是**少一条**告警。

而这条审计读的是**脚本正文**：脚本改一个词、注释挪一行，判定都可能翻面。
所以它只在**有引用**时才敢下结论，其余一律放行 —— 拿不准的时候**不拦**，
比"自信地拦错"便宜得多。

用哪一档 provider
-----------------
走 **low 档**（scene ``vp_definition_audit``，见
``example/provider_routing.yaml.example``）：这是低风险审计，判据简单
（读几段脚本正文，比一句"它在不在跑那件事"），而它 **fail-open**，判错的
代价只是少一条告警。成本很低，所以每轮都跑得起。
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import os
import re
from collections import OrderedDict
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Sequence, Tuple

from prompts import VP_DEFINITION_CI_AUDIT_SYSTEM_PROMPT
from verification_plan_delta import (
    VP_DEFINITION_GAP_CODE_CI_ENTRY_SEMANTIC_MISMATCH,
)

logger = logging.getLogger(__name__)

#: 审计用的 provider 场景名 —— 在 ``provider_routing.yaml`` 里映射到 low 档。
SCENE = "vp_definition_audit"

#: 委托链最多往下跟几跳。
#:
#: 2 跳是"够用"与"不失控"之间的折中：入口脚本 → 转交的脚本 → 转交脚本
#: 转交的脚本。再往下通常已经进了框架自己的工具链（那不是判据的一部分），
#: 而每多一跳就多一份正文要读。
MAX_HOPS = 2

#: 一次审计最多读几个脚本。
MAX_FILES = 5

#: 一次审计最多读多少字符的正文。
MAX_CHARS = 60_000

#: ``.sh`` / ``.py`` —— 认脚本只看后缀。
_SCRIPT_SUFFIXES = (".sh", ".py")

#: 命令行里"看起来是脚本路径"的 token。
#:
#: 刻意**不**排除 ``$`` / ``{`` / ``}``：``${SCRIPT_DIR}/ci_gha.sh`` 里的
#: 路径部分要能原样取出来，后面再把它解析成"当前脚本所在目录"。
_SCRIPT_PATH_RE = re.compile(r"(?P<path>[^\s\"';&|<>()]*\.(?:sh|py)\b)")

#: 把活儿交给另一个脚本的**命令词**。
#:
#: 判定方式不是"扫一条正则"，而是**看路径前面那句话是什么** —— 因为
#: ``exec bash X`` 里 ``exec`` 与 ``bash`` 是两个词：一条正则会把 ``bash``
#: 当成"路径"吃掉，于是真正的引用反而看不见了。
#:
#: 顺序要紧：多词的写在前（``exec bash``），单词的靠后 —— 否则 ``sh`` 会
#: 抢在 ``exec sh`` 前面。
_DELEGATION_WORDS: Tuple[str, ...] = (
    "exec bash",
    "exec sh",
    "exec python3",
    "exec python",
    "bash",
    "sh",
    "source",
    "python3",
    "python",
    "exec",
    ".",
)

#: "当前脚本所在目录"的几种写法 —— 匹配前先换成占位符。
#:
#: ``${SCRIPT_DIR}`` / ``$SCRIPT_DIR`` 是脚本自己定义的变量；
#: ``$(dirname "$0")`` / ``$(dirname "${BASH_SOURCE[0]}")`` 是运行期算出来的
#: 目录。它们指向的是**同一个东西**：引用它的那个脚本自己所在的目录。
_SCRIPT_DIR_EXPR_RE = re.compile(
    r"""\$\(\s*dirname\s+"?\$\{?BASH_SOURCE\[0\]\}?"?\s*\)"""
    r"""|\$\(\s*dirname\s+"?\$0"?\s*\)"""
    r"""|\$\{BASH_SOURCE%/\*\}"""
    r"""|\$\{BASH_SOURCE\[0\]%/\*\}"""
    r"""|\$\{?SCRIPT_DIR\}?"""
)

#: 替换用的占位符（不含空白与引号，不会破坏正则的匹配）。
_SCRIPT_DIR_MARKER = "@@PDT_SCRIPT_DIR@@"

#: 审计结果的内存缓存：键 → 一次审计的原始返回。
#:
#: 同一轮里同一条判据可能被重审（重跑、分派表重建），而审计是一次
#: provider 调用 —— 缓存键把 ``title`` / ``expected_result`` /
#: ``ci_entry`` 与**脚本正文**一起算进去，所以脚本改了缓存自然失效，
#: 不会拿旧结论判新脚本。
_AUDIT_CACHE: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()

#: 缓存上限 —— 一次只跑几条判据，用不着更大；上限是为了不让长跑进程
#: 无限增长。
_AUDIT_CACHE_MAX = 64


# ---------------------------------------------------------------------------
# 纯读盘：入口脚本 + 委托链
# ---------------------------------------------------------------------------


def _strip_quotes(value: str) -> str:
    """去掉首尾成对的引号。"""
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _normalize_repo_path(raw: str) -> Optional[str]:
    """把一条路径规范化成 repo-relative 的 POSIX 路径。

    返回 ``None`` 的情形：绝对路径（含 ``~``）、带 ``..`` 的路径（可能逃出
    仓库）、不是脚本后缀的路径、含运行期变量（``$``）因而位置不定的路径。
    """
    text = raw.strip()
    if not text:
        return None
    if text.startswith(("/", "~")):
        return None
    if "$" in text or "{" in text:
        # 运行期才定下来的路径 —— 这时候我们**猜**不出它指向哪个文件。
        return None
    parts: List[str] = []
    for part in PurePosixPath(text).parts:
        if part in ("", "."):
            continue
        if part == "..":
            return None
        parts.append(part)
    if not parts:
        return None
    normalized = "/".join(parts)
    if not normalized.endswith(_SCRIPT_SUFFIXES):
        return None
    return normalized


def _resolve_reference(
    raw: str,
    current_dir: str,
) -> Optional[str]:
    """把一条**引用**解析成 repo-relative 路径。

    ``current_dir`` 是**引用它的那个脚本**所在的目录（repo-relative，入口
    脚本是 ``""``）。于是：

    * ``${SCRIPT_DIR}/x.sh`` → ``<current_dir>/x.sh``；
    * ``./x.sh`` → ``<current_dir>/x.sh``；
    * ``scripts/x.sh`` → ``scripts/x.sh``（仓库相对）。

    占位符（``@@PDT_SCRIPT_DIR@@``）在调用前已经被换成了 ``current_dir``。
    """
    text = _strip_quotes(raw)
    if not text:
        return None
    marker = _SCRIPT_DIR_MARKER
    if text.startswith(marker):
        rest = text[len(marker):].lstrip("/")
        candidate = f"{current_dir}/{rest}" if current_dir else rest
    elif text.startswith("./"):
        rest = text[2:]
        candidate = f"{current_dir}/{rest}" if current_dir else rest
    else:
        candidate = text
    return _normalize_repo_path(candidate)


def _script_dir_of(repo_path: str) -> str:
    """repo-relative 脚本所在目录（``scripts/x.sh`` → ``scripts``）。"""
    parent = PurePosixPath(repo_path).parent
    return "" if str(parent) == "." else str(parent)


def _read_script(project_dir: Path, repo_path: str) -> Optional[str]:
    """读一个 repo-relative 脚本的正文；读不到就返回 ``None``。

    **不报错**：文件不存在、不是普通文件、编码不是 UTF-8 —— 都只说明"这一
    条引用我们读不到"，不说明判据有问题。审计因此可能拿不到正文，那正是
    fail-open 要处理的情形。
    """
    root = Path(project_dir).resolve()
    candidate = (root / repo_path)
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    # 逃出仓库的路径（符号链接指向仓库外）不看。
    try:
        resolved.relative_to(root)
    except ValueError:
        return None
    if not resolved.is_file():
        return None
    try:
        return resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _entry_scripts(ci_entry: str) -> List[str]:
    """``ci_entry`` 里点名的 repo-relative 脚本（去重保序）。"""
    found: List[str] = []
    for match in _SCRIPT_PATH_RE.finditer(ci_entry or ""):
        normalized = _normalize_repo_path(match.group("path"))
        if normalized and normalized not in found:
            found.append(normalized)
    return found


def _is_delegation_prefix(prefix: str) -> bool:
    """这段前缀是不是"把活儿交出去"的命令词。

    判的是**前缀的结尾**：``exec bash "`` → 去掉引号与空白后是 ``exec bash``
    → 是委托；``# 注释里提到 bash `` → 前缀结尾是 ``# bash``，``bash`` 前面
    是空格 → 也是委托（注释里的转交是不是真的，由审计模型判断，采集器只
    负责把可能的脚本都摆出来）。

    单词边界也要看：``mybash`` 不算 ``bash``，``cd ..`` 里的 ``..`` 不算
    ``.``（source 内建）。
    """
    stripped = prefix.rstrip().rstrip("\"'").rstrip()
    if not stripped:
        return False
    for word in _DELEGATION_WORDS:
        if not stripped.endswith(word):
            continue
        head = stripped[: len(stripped) - len(word)]
        if not head:
            return True
        last = head[-1]
        if last in " \t;&|()":
            return True
        if last.isalnum() or last in "_-./":
            # 单词的一部分（``mybash`` / ``exec.sh``）—— 不算。
            continue
        return True
    return False


def _delegated_scripts(text: str) -> List[str]:
    """一段正文里**转交**出去的其他脚本（未解析路径）。

    只认"命令词 + 脚本路径"的形状（``exec bash`` / ``source`` / ``.`` /
    ``bash`` / ``sh`` / ``python``）。正文里随便提到一个文件名不算转交 ——
    注释里的名字更不算（注释是不是证据，是审计模型那一侧的判断）。
    """
    marked = _SCRIPT_DIR_EXPR_RE.sub(_SCRIPT_DIR_MARKER, text or "")
    found: List[str] = []
    for match in _SCRIPT_PATH_RE.finditer(marked):
        raw = match.group("path")
        if not _is_delegation_prefix(marked[: match.start()]):
            continue
        if raw not in found:
            found.append(raw)
    return found


def collect_ci_entry_script_chain(
    project_dir: Any,
    ci_entry: str,
    *,
    max_hops: int = MAX_HOPS,
    max_files: int = MAX_FILES,
    max_chars: int = MAX_CHARS,
) -> Dict[str, Any]:
    """收集入口脚本 + 委托链上的脚本正文（带行号）。

    返回::

        {
          "scripts": [{"path": ..., "text_lines": [{"line": n, "text": ...}],
                       "truncated": bool}, ...],
          "truncated": bool,        # 这次收集整体被截断过
          "missing": [path, ...],   # 被引用但读不到的脚本
          "dropped": int,          # 因为超过上限而没跟下去的引用数
        }

    上限是**有意的**：一次审计的正文进提示词，进太多会把它撑爆。三道
    上限各管一件事 —— 跳数管**深度**，文件数管**宽度**，字符数管**体积**。

    读不到的文件（不存在 / 不是普通文件 / 逃出仓库）只**跳过**，不报错：
    那说明"这一条引用我们看不到"，不说明判据有问题。
    """
    root = Path(project_dir)
    scripts: List[Dict[str, Any]] = []
    missing: List[str] = []
    dropped = 0
    budget = max_chars

    # 待跟进的引用：(原始引用, 引用它的脚本所在目录, 跳数)
    pending: List[Tuple[str, str, int]] = [
        (path, "", 0) for path in _entry_scripts(ci_entry)
    ]
    seen: set = set()

    while pending:
        raw, current_dir, hop = pending.pop(0)
        resolved = _resolve_reference(raw, current_dir)
        if resolved is None:
            dropped += 1
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if len(scripts) >= max_files:
            dropped += 1
            continue
        text = _read_script(root, resolved)
        if text is None:
            missing.append(resolved)
            continue
        truncated = False
        if len(text) > budget:
            text = text[:budget]
            truncated = True
            budget = 0
        else:
            budget -= len(text)
        scripts.append({
            "path": resolved,
            "text_lines": [
                {"line": number, "text": line}
                for number, line in enumerate(text.splitlines(), start=1)
            ],
            "truncated": truncated,
        })
        if hop >= max_hops:
            continue
        for reference in _delegated_scripts(text):
            pending.append((reference, _script_dir_of(resolved), hop + 1))

    return {
        "scripts": scripts,
        "truncated": any(entry["truncated"] for entry in scripts),
        "missing": missing,
        "dropped": dropped,
    }


def collect_ci_entry_scripts(
    project_dir: Any,
    ci_entry: str,
) -> List[Dict[str, Any]]:
    """入口脚本 + 委托链上的脚本正文（带行号）。

    这是 :func:`collect_ci_entry_script_chain` 的薄壳：只返回 ``scripts``
    那一段。想知道"有没有被截断 / 有哪些文件读不到"时用完整版。
    """
    return collect_ci_entry_script_chain(project_dir, ci_entry)["scripts"]


# ---------------------------------------------------------------------------
# 一次审计
# ---------------------------------------------------------------------------


def _audit_cache_key(
    vp: Dict[str, Any],
    chain: Dict[str, Any],
) -> str:
    """缓存键：判据文本 + **脚本正文**。

    正文进键，所以脚本改了一行缓存就失效 —— 拿旧结论判新脚本是最糟的
    一种缓存。
    """
    digest = hashlib.sha256()
    for part in (
        str(vp.get("title") or ""),
        str(vp.get("expected_result") or ""),
        str(vp.get("ci_entry") or ""),
    ):
        digest.update(part.encode("utf-8"))
        digest.update(b"\x00")
    for entry in chain.get("scripts") or []:
        digest.update(str(entry.get("path") or "").encode("utf-8"))
        for line in entry.get("text_lines") or []:
            digest.update(f"{line.get('line')}:{line.get('text')}".encode("utf-8"))
            digest.update(b"\n")
        digest.update(b"\x00")
    return digest.hexdigest()


def _query_json(coding_tool: Any, prompt: str) -> Any:
    """调一次 ``coding_tool.query_json``（能带 scene 就带）。

    有些 provider 的 ``query_json`` 签名**没有** ``scene`` 形参（基类就是
    那样）。带上它会抛 :class:`TypeError` —— 一次审计因为"参数不被接受"
    就整体失败，是最冤的一种失败。所以先看一眼签名。

    签名看不了的时候（有些对象没有可读的签名）就**带**上：多带一个
    形参而对方不认，会在 :func:`audit_full_ci_definition` 里被 try/except
    接住，fail-open。
    """
    kwargs: Dict[str, Any] = {
        "prompt": prompt,
        "system_instruction": VP_DEFINITION_CI_AUDIT_SYSTEM_PROMPT,
        "scene": SCENE,
    }
    try:
        signature = inspect.signature(coding_tool.query_json)
    except (TypeError, ValueError):
        return coding_tool.query_json(**kwargs)
    parameters = signature.parameters
    accepts_scene = "scene" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    if not accepts_scene:
        kwargs.pop("scene")
    return coding_tool.query_json(**kwargs)


def _normalize_audit_result(result: Any) -> Optional[Dict[str, Any]]:
    """把审计返回整成"一条判定的形状"。

    两种形状都认：扁平的 ``{"consistent": ...}``，以及包了一层的
    ``{"results": [{...}]}``（provider 的 ``query_json`` 有时会给后者）。
    认不出判定字段就返回 ``None`` —— 缺字段的返回**不构成判定**。
    """
    if not isinstance(result, dict):
        return None
    candidate: Any = result
    results = result.get("results")
    if isinstance(results, list) and results:
        first = results[0]
        if not isinstance(first, dict):
            return None
        candidate = first
    if "consistent" not in candidate:
        return None
    return candidate


def audit_full_ci_definition(
    vp: Dict[str, Any],
    project_dir: Any,
    coding_tool: Any,
) -> Optional[Dict[str, Any]]:
    """审计一条 ``full_ci`` 判据的入口是不是在验它声称的事。

    只有 ``verification_method == "full_ci"`` 的判据会走到这里；其他方法
    直接返回 ``None``（**不调用** provider —— 不是所有验证点都需要这次
    审计，api_test 的判据载荷在别处查）。

    **任何异常都变成 ``None``**：provider 不可用、超时、返回不是 dict、
    缺 ``consistent`` 字段 —— 一律不抛。这条审计是 fail-open 的辅助
    检查，不是闸门：它自己坏了不该拖垮整轮验证。

    返回值是 provider 给的**原始 dict**（原样交回，不加工），
    ``None`` 表示"没得出判定"。
    """
    if not isinstance(vp, dict):
        return None
    if str(vp.get("verification_method") or "").strip() != "full_ci":
        return None
    ci_entry = vp.get("ci_entry")
    if not isinstance(ci_entry, str) or not ci_entry.strip():
        return None

    chain = collect_ci_entry_script_chain(project_dir, ci_entry)
    scripts = chain.get("scripts") or []
    if not scripts:
        # 一个脚本都没读到（入口指向的文件不在 / 读不了）：这次审计没有
        # 正文可读，**判不了**。让它 fail-open，而不是拿一句 ``ci_entry``
        # 去猜。
        logger.info(
            "vp=%s semantic audit skipped: no ci_entry script could be "
            "read (entry=%r missing=%r)",
            vp.get("id"), ci_entry, chain.get("missing"),
        )
        return None

    payload = {
        "verification_points": [
            {
                "id": str(vp.get("id") or ""),
                "title": str(vp.get("title") or ""),
                "expected_result": str(vp.get("expected_result") or ""),
                "ci_entry": ci_entry,
                "scripts": scripts,
            }
        ],
    }
    if chain.get("truncated"):
        # 让模型知道正文被截断了 —— 否则它可能把"没看到"当成"没有"。
        payload["verification_points"][0]["scripts_truncated"] = True
    if chain.get("missing"):
        payload["verification_points"][0]["scripts_missing"] = list(
            chain["missing"]
        )

    key = _audit_cache_key(vp, chain)
    cached = _AUDIT_CACHE.get(key)
    if cached is not None:
        _AUDIT_CACHE.move_to_end(key)
        return dict(cached)

    try:
        raw = _query_json(
            coding_tool,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )
    except Exception as exc:  # noqa: BLE001 — 审计失败绝不阻断派发
        logger.warning(
            "vp=%s semantic audit skipped (%s: %s)",
            vp.get("id"), type(exc).__name__, exc,
        )
        return None

    if not isinstance(raw, dict):
        logger.warning(
            "vp=%s semantic audit returned %s, not a dict",
            vp.get("id"), type(raw).__name__,
        )
        return None
    if _normalize_audit_result(raw) is None:
        logger.warning(
            "vp=%s semantic audit returned no 'consistent' field; ignored",
            vp.get("id"),
        )
        return None

    _AUDIT_CACHE[key] = dict(raw)
    _AUDIT_CACHE.move_to_end(key)
    while len(_AUDIT_CACHE) > _AUDIT_CACHE_MAX:
        _AUDIT_CACHE.popitem(last=False)
    return dict(raw)


def audit_gap(result: Any) -> Optional[str]:
    """审计判定 → gap 字符串（没有 gap 就返回 ``None``）。

    只有**明确** ``consistent is False`` **且**带至少一条 ``file:line``
    引用时才产出 gap。其余一切（``true`` / ``null`` / ``false`` 但没引用 /
    形状不认识 / ``None``）都不产生 gap —— 这是 fail-open 的口径。
    """
    candidate = _normalize_audit_result(result)
    if candidate is None:
        return None
    if candidate.get("consistent") is not False:
        return None
    citations = candidate.get("citations")
    if not isinstance(citations, list):
        return None
    clean = [str(item).strip() for item in citations if str(item).strip()]
    if not clean:
        return None
    reason = str(candidate.get("reason") or "").strip()
    prose = (
        "full_ci 的 ci_entry 没有在执行 expected_result 声称的验证"
        f"（审计引用：{', '.join(clean)}）"
    )
    if reason:
        prose = f"{prose}：{reason}"
    return f"{VP_DEFINITION_GAP_CODE_CI_ENTRY_SEMANTIC_MISMATCH}: {prose}"
