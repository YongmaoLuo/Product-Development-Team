"""给存量验证点补 ``covers_paths``：从 VP 文本里**明确点名的仓库路径**推断范围。

为什么要有这个模块
------------------
``verification_round_scope.may_reuse`` 的四条判据里，第二条要求验证点声明
**非空** 的 ``covers_paths``。2026-10-23 生成的计划（mcode 适配，84 个 VP）没有
这个字段，于是每个新 round 都全量重跑——round 1 的 49 条 PASSED 一条都没被
复用。计划本身不该由人手改；这里提供一次**可复跑**的回填能力。

推断口径
--------
**确定性抽取，不调模型**：只认 VP 文本（``title`` / ``expected_result`` /
``assertions`` / ``related_prd_criteria``）里明确出现的仓库路径或文件名，把它
解析到 **repo 路径布局**里的真实文件/目录；布局来自 ``--repo-root`` 下的文件
树，并并入该 plan 的 ``tasks.json`` 里 ``files_to_modify`` 声明的路径。
解析只接受**唯一命中**（精确路径，或全布局里唯一的后缀/裸文件名命中）——
有歧义、解析不到、或带 ``<id>`` / ``{{...}}`` 这类占位符的提及一律不算。

范围写法与 :func:`verification_round_scope.covers_paths_for_files` 同一口径：
文件 → 所在目录前缀，目录 → 目录自身，统一过 :func:`normalise_prefix`。
口径是 **宁宽勿窄**：偏宽只是多跑几条；偏窄会让本不该复用的结论被复用。
拿不准就不写（返回空范围）→ 该 VP 每轮重跑，这是安全的一侧。

每条 VP 都带一条可复核的 ``basis``：列出「文本里的哪个提及 → 解析到哪个仓库
路径 → 推出哪个前缀」。真正的计划写入只新增 ``covers_paths`` 字段：
**已有 ``covers_paths`` 的 VP 一律不动**（包括已有空列表），幂等，不改其它
字段。``basis`` 不写进计划，只出现在 ``--covers-out`` 的输出里。

CLI::

    python backend/verification_scope_backfill.py \\
        --plan-dir plans/<id> [--repo-root <dir>] \\
        [--covers-out /tmp/covers.json] [--apply]

默认 dry-run（只算不写计划）；``--apply`` 才原子改写 ``verification_plan.json``。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from utils.atomic_io import atomic_write_json
from verification_round_scope import covers_paths_for_files, normalise_prefix

__all__ = [
    "VP_TEXT_FIELDS",
    "backfill_plan_covers",
    "discover_repo_paths",
    "infer_covers_for_vp",
    "infer_plan_covers",
    "main",
    "plan_default_repo_root",
    "resolve_plan_repo_root",
]

#: VP 定义里参与抽取的文本字段（brief 列出的四个）。
VP_TEXT_FIELDS: Tuple[str, ...] = (
    "title",
    "expected_result",
    "assertions",
    "related_prd_criteria",
)

#: 与 ``verification_round_scope`` 同值的哨兵：不是路径，跳过。
_SENTINELS = frozenset({
    "__UNKNOWN_MODIFICATIONS__",
    "__NO_FILE_CHANGES__",
})

#: 目录发现时跳过的重目录。
_SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".next",
    "dist",
    "build",
})

#: 一段路径/文件名候选：字母数字下划线点横线，可带斜杠段。
_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)*")
_URL_RE = re.compile(r"https?://\S+")
_PLACEHOLDER_DOUBLE_BRACE_RE = re.compile(r"\{\{[^}]*\}\}")
_PLACEHOLDER_ANGLE_RE = re.compile(r"\S*<[^<>\s]+>\S*")
_PLACEHOLDER_BRACE_RE = re.compile(r"\S*\{[^{}\s]+\}\S*")
_HOME_TOKEN_RE = re.compile(r"~\S+")
_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")
_PATH_EXT_RE = re.compile(
    r"\.(?:py|sh|ya?ml|jsonl?|md|txt|toml|tsx?|jsx?|html|sql|db|cfg|ini)$",
    re.IGNORECASE,
)

#: 看起来像路径、但解析不到时的依据里最多列几个，避免 basis 无限膨胀。
_MAX_IGNORED_IN_BASIS = 12


# ---------------------------------------------------------------------------
# 布局：repo 里有哪些文件 / 目录
# ---------------------------------------------------------------------------


def _clean_rel_path(raw: Any) -> str:
    """把一条布局/任务路径归一化成 posix 相对路径；不合法返回空串。"""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text or text in _SENTINELS:
        return ""
    normalised = normalise_prefix(text)
    if not isinstance(normalised, str):
        return ""
    if normalised.startswith("/") or normalised.startswith("~") or normalised.startswith(".."):
        return ""
    return normalised


def _record_file(path: str, files: Set[str], dirs: Set[str]) -> None:
    """把一条路径记进 files/dirs（目录由文件父路径派生）。"""
    if not path:
        return
    files.add(path)
    parts = path.split("/")
    for index in range(1, len(parts)):
        dirs.add("/".join(parts[:index]))


def _record_dir(path: str, dirs: Set[str]) -> None:
    if not path:
        return
    dirs.add(path)
    parts = path.split("/")
    for index in range(1, len(parts)):
        dirs.add("/".join(parts[:index]))


def _build_layout(
    repo_paths: Iterable[str],
    task_rows: Optional[Iterable[Mapping[str, Any]]],
) -> Tuple[Set[str], Set[str]]:
    """从 repo 路径清单 + 任务行的 ``files_to_modify`` 建 files/dirs 集合。"""
    files: Set[str] = set()
    dirs: Set[str] = set()
    for raw in repo_paths or ():
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text:
            continue
        ends_with_slash = text.endswith("/") or text.endswith("\\")
        clean = _clean_rel_path(text)
        if not clean:
            continue
        if ends_with_slash:
            _record_dir(clean, dirs)
        else:
            _record_file(clean, files, dirs)
    for row in task_rows or ():
        if not isinstance(row, Mapping):
            continue
        declared = row.get("files_to_modify")
        if not isinstance(declared, (list, tuple)):
            continue
        for raw in declared:
            clean = _clean_rel_path(raw)
            if clean:
                _record_file(clean, files, dirs)
    return files, dirs


def discover_repo_paths(repo_root: Any) -> Tuple[str, ...]:
    """列出一个仓库的文件路径（posix 相对路径，已排序去重）。

    优先问 git（``git ls-files``，只列被跟踪的文件，快且准）；目录不是 git
    仓库 / git 不可用 / 超时 → 退回遍历文件树（跳过 :data:`_SKIP_DIRS`）。
    读不出来返回空元组——没有布局就推不出范围，安全侧。
    """
    root = Path(repo_root)
    if not root.is_dir():
        return ()
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        proc = None
    if proc is not None and proc.returncode == 0:
        tracked = [item for item in proc.stdout.split("\0") if item]
        if tracked:
            return tuple(sorted({p.replace("\\", "/") for p in tracked}))
    walked: List[str] = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
            rel_dir = os.path.relpath(dirpath, root)
            for filename in filenames:
                rel = filename if rel_dir == "." else f"{rel_dir}/{filename}"
                walked.append(rel.replace(os.sep, "/"))
    except OSError:
        return ()
    return tuple(sorted(set(walked)))


def plan_default_repo_root(plan_dir: Any) -> Path:
    """plan 默认对应的仓库根。

    先看 ``tasks.json`` 里所有任务的 ``project_dir``：唯一且存在 → 用它
    （存量计划跑在独立 worktree 上，那里才是被验证的代码树）。否则从
    ``plan_dir`` 往上看找到带 ``.git`` 的祖先；再不行退回当前目录。
    """
    from verification_plan_delta import load_tasks

    try:
        rows = load_tasks(Path(plan_dir))
    except Exception:  # noqa: BLE001 — 读不到任务就继续兜底
        rows = []
    project_dirs = {
        str(row.get("project_dir")).strip()
        for row in rows
        if isinstance(row, Mapping)
        and isinstance(row.get("project_dir"), str)
        and str(row.get("project_dir")).strip()
    }
    if len(project_dirs) == 1:
        candidate = Path(next(iter(project_dirs)))
        if candidate.is_dir():
            return candidate
    plan_path = Path(plan_dir).resolve()
    for parent in (plan_path, *plan_path.parents):
        if (parent / ".git").exists():
            return parent
    return Path.cwd()


def resolve_plan_repo_root(
    plan_dir: Any, *, project_dir: Any = None,
) -> Optional[Path]:
    """解析 plan 对应的仓库根；**没有已知的树就返回 ``None``**。

    与 :func:`plan_default_repo_root` 的差别是**不退回当前目录**：调用方
    （生成 / 复用 / 增量路径上的自动补范围）必须区分「知道被验证的树」与
    「不知道」。拿不到仓库根 → 没有布局 → 推不出范围 → 不写（安全侧）。

    候选顺序（第一个存在的目录胜出）：

    1. plan 的 ``tasks.json`` 里唯一且存在的 ``project_dir``；
    2. plan 的 ``execution.json`` 里的 ``project_dir``；
    3. 从 ``plan_dir`` 往上的最近一个带 ``.git`` 的祖先（目录或 worktree
       的 ``.git`` 文件都算）；
    4. 调用方显式传入的 ``project_dir``（``VerificationAgent.project_dir``）
       作为最后兜底。
    """
    plan_path = Path(plan_dir)
    candidates: List[Path] = []

    try:
        from verification_plan_delta import load_tasks

        rows = load_tasks(plan_path)
    except Exception:  # noqa: BLE001 — 读不到任务就继续兜底
        rows = []
    task_dirs = {
        str(row.get("project_dir")).strip()
        for row in rows
        if isinstance(row, Mapping)
        and isinstance(row.get("project_dir"), str)
        and str(row.get("project_dir")).strip()
    }
    if len(task_dirs) == 1:
        candidates.append(Path(next(iter(task_dirs))))

    try:
        execution = json.loads(
            (plan_path / "execution.json").read_text(encoding="utf-8")
        )
    except (OSError, TypeError, ValueError):
        execution = None
    if isinstance(execution, Mapping):
        raw = execution.get("project_dir")
        if isinstance(raw, str) and raw.strip():
            candidates.append(Path(raw.strip()))

    for candidate in candidates:
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue

    try:
        resolved = plan_path.resolve()
    except OSError:
        resolved = plan_path
    for parent in (resolved, *resolved.parents):
        if (parent / ".git").exists():
            return parent

    if project_dir is not None:
        try:
            explicit = Path(project_dir)
        except TypeError:
            explicit = None
        if explicit is not None:
            try:
                if explicit.is_dir():
                    return explicit
            except OSError:
                pass
    return None


# ---------------------------------------------------------------------------
# 抽取：从 VP 文本到 covers_paths + basis
# ---------------------------------------------------------------------------


def _vp_strings(vp: Mapping[str, Any]) -> Iterable[str]:
    """VP 参与抽取的文本字段里的所有字符串（递归）。"""

    def walk(value: Any) -> Iterable[str]:
        if isinstance(value, str):
            yield value
        elif isinstance(value, Mapping):
            for item in value.values():
                yield from walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                yield from walk(item)

    for key in VP_TEXT_FIELDS:
        yield from walk(vp.get(key))


def _strip_placeholders(text: str) -> str:
    """去掉 URL、占位符、家目录 token —— 它们不是可解析的仓库路径。"""
    cleaned = _URL_RE.sub(" ", text)
    cleaned = _PLACEHOLDER_DOUBLE_BRACE_RE.sub(" ", cleaned)
    cleaned = _PLACEHOLDER_ANGLE_RE.sub(" ", cleaned)
    cleaned = _PLACEHOLDER_BRACE_RE.sub(" ", cleaned)
    cleaned = _HOME_TOKEN_RE.sub(" ", cleaned)
    return cleaned


def _candidate_tokens(text: str) -> Iterable[str]:
    """从一段文本里取候选 token（路径段或带扩展名的文件名）。"""
    for raw in _TOKEN_RE.findall(text):
        # 只去尾部句点：前导点属于 ``.github`` / ``.gitleaks.toml`` 这类真实路径。
        token = raw.rstrip(".")
        if not token or token == ".":
            continue
        if "/" not in token and not _PATH_EXT_RE.search(token):
            continue
        yield token


def _looks_like_path_candidate(token: str) -> bool:
    return "/" in token or bool(_PATH_EXT_RE.search(token))


def _resolve_token(
    token: str, files: Set[str], dirs: Set[str],
) -> Optional[Tuple[str, str]]:
    """把一个提及解析到布局里**唯一**的一个文件或目录。

    先试精确命中（文件 / 目录）；否则试后缀命中（``tests/x.py`` →
    ``backend/tests/x.py``、``server.py`` → 唯一的 ``backend/server.py``），
    只有唯一解才接受；有歧义或零命中 → ``None``。
    """
    text = token.strip().strip("`'\"()[]{}，。；：、,;!?")
    text = _LINE_SUFFIX_RE.sub("", text)
    if not text or text.startswith("/"):
        return None
    if any(ch in text for ch in ("<", ">", "*", "$", "{", "}", "?", "=", "~")):
        return None
    if text.startswith("./"):
        text = text[2:]
    text = text.replace("\\", "/").rstrip("/")
    if not text or text in (".", "..") or text.startswith("../"):
        return None
    normalised = normalise_prefix(text)
    if not isinstance(normalised, str) or not normalised:
        return None

    candidates: List[Tuple[str, str]] = []
    if normalised in files:
        candidates.append(("file", normalised))
    if normalised in dirs:
        candidates.append(("dir", normalised))
    if not candidates:
        suffix = "/" + normalised
        candidates.extend(("file", path) for path in files if path.endswith(suffix))
        candidates.extend(("dir", path) for path in dirs if path.endswith(suffix))
    if len(candidates) != 1:
        return None
    return candidates[0]


def _infer_with_layout(
    vp: Mapping[str, Any], files: Set[str], dirs: Set[str],
) -> Dict[str, Any]:
    """核心推断：返回 ``{"covers_paths": [...], "basis": "..."}``。"""
    mentions: Dict[str, Dict[str, Any]] = {}
    unresolved: Set[str] = set()
    for raw_text in _vp_strings(vp):
        for token in _candidate_tokens(_strip_placeholders(raw_text)):
            resolved = _resolve_token(token, files, dirs)
            if resolved is None:
                if _looks_like_path_candidate(token):
                    unresolved.add(token)
                continue
            kind, path = resolved
            record = mentions.setdefault(path, {"kind": kind, "tokens": []})
            if token not in record["tokens"]:
                record["tokens"].append(token)

    prefixes: List[str] = []
    basis_parts: List[str] = []
    for path in sorted(mentions):
        record = mentions[path]
        if record["kind"] == "dir":
            prefix = normalise_prefix(path)
        else:
            derived = covers_paths_for_files([path])
            prefix = derived[0] if derived else ""
        if not isinstance(prefix, str) or not prefix:
            continue
        prefixes.append(prefix)
        tokens = ", ".join(sorted(record["tokens"]))
        if record["kind"] == "dir":
            basis_parts.append(f"{path} (directory; mentioned as {tokens}) -> {prefix}")
        else:
            basis_parts.append(f"{path} (file; mentioned as {tokens}) -> {prefix}")

    normalised = normalise_prefix(prefixes)
    covers = list(normalised) if isinstance(normalised, tuple) else ([normalised] if normalised else [])

    ignored_note = ""
    if unresolved:
        shown = sorted(unresolved)[:_MAX_IGNORED_IN_BASIS]
        ignored_note = "; unresolved/ambiguous mentions ignored: " + ", ".join(shown)

    if covers:
        basis = "explicit repo paths in VP text: " + "; ".join(basis_parts) + ignored_note
    else:
        basis = (
            "no unambiguous explicit repo path in VP text "
            "(title/expected_result/assertions/related_prd_criteria); left empty "
            "so the VP re-runs every round (safe side)" + ignored_note
        )
    return {"covers_paths": covers, "basis": basis}


def infer_covers_for_vp(
    vp: Mapping[str, Any],
    repo_paths: Iterable[str],
    *,
    task_rows: Optional[Iterable[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """给一条 VP 推断 ``{"covers_paths": [...], "basis": "..."}``。"""
    files, dirs = _build_layout(repo_paths, task_rows)
    return _infer_with_layout(vp, files, dirs)


def _iter_vps(plan: Any) -> List[Mapping[str, Any]]:
    """支持的两种计划形状里的 VP 列表（``verification_points`` 或 ``vps``）。"""
    points: Any = None
    if isinstance(plan, Mapping):
        points = plan.get("verification_points")
        if not isinstance(points, list):
            points = plan.get("vps")
    elif isinstance(plan, list):
        points = plan
    if not isinstance(points, list):
        return []
    return [item for item in points if isinstance(item, Mapping)]


def _has_nonempty_covers(value: Any) -> bool:
    """``covers_paths`` 的值是否已经声明了至少一条非空范围。"""
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return any(isinstance(item, str) and item.strip() for item in value)
    return False


def _needs_covers(vp: Mapping[str, Any], *, fill_empty: bool) -> bool:
    """这条 VP 是否属于本次推断/回填的目标。

    ``fill_empty=False``（存量回填口径）：只有**没有键**的 VP 才算缺；
    已有键（含空列表）一概不动。
    ``fill_empty=True``（生成 / 复用 / 增量路径口径）：缺键**或**键在但
    值为空（如 ``create_empty=True`` 造出的 ``[]``）都算缺；**非空**的
    已有范围仍然不动。
    """
    if "covers_paths" not in vp:
        return True
    if not fill_empty:
        return False
    return not _has_nonempty_covers(vp.get("covers_paths"))


def infer_plan_covers(
    verification_plan: Any,
    repo_paths: Iterable[str],
    *,
    task_rows: Optional[Iterable[Mapping[str, Any]]] = None,
    fill_empty: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """对缺 ``covers_paths`` 的每条 VP 产出推断条目。

    返回 ``{vp_id: {"covers_paths": [...], "basis": "..."}}``。
    ``fill_empty=False``（默认，存量回填口径）：键已存在（即使是空列表）
    的 VP 不属于「没有 covers_paths」，不出现在结果里。
    ``fill_empty=True``：键缺失**或**值为空（空列表 / ``None`` / 空串）的
    VP 都出现在结果里；已有非空范围的 VP 仍然不出现。
    """
    files, dirs = _build_layout(repo_paths, task_rows)
    entries: Dict[str, Dict[str, Any]] = {}
    for vp in _iter_vps(verification_plan):
        if not _needs_covers(vp, fill_empty=fill_empty):
            continue
        vp_id = str(vp.get("id") or "").strip()
        if not vp_id:
            continue
        entries[vp_id] = _infer_with_layout(vp, files, dirs)
    return entries


def backfill_plan_covers(
    verification_plan: Any,
    repo_paths: Iterable[str],
    *,
    task_rows: Optional[Iterable[Mapping[str, Any]]] = None,
    fill_empty: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """就地给缺 ``covers_paths`` 的 VP 补范围；返回本次实际写入的条目。

    规则（宁宽勿窄 / 不动已有）：
    * ``fill_empty=False``（默认）：已有 ``covers_paths`` 键的 VP 一律不改
      （含已有空列表）—— PR #305 的存量回填口径；
    * ``fill_empty=True``：缺键或值为空的 VP 可以补上；已有**非空**
      ``covers_paths`` 的 VP 仍然一律不改；
    * 推断为空 → 不写（缺键时也不新建空键；空保持空，每轮重跑）；
    * 只新增 / 填充 ``covers_paths`` 一个字段，不改其它字段；
    * 幂等：补过之后再跑一次，键已有非空值 → 不会改动。
    """
    entries = infer_plan_covers(
        verification_plan, repo_paths,
        task_rows=task_rows, fill_empty=fill_empty,
    )
    written: Dict[str, Dict[str, Any]] = {}
    for vp in _iter_vps(verification_plan):
        if not isinstance(vp, dict) or not _needs_covers(vp, fill_empty=fill_empty):
            continue
        vp_id = str(vp.get("id") or "").strip()
        entry = entries.get(vp_id)
        if not entry or not entry.get("covers_paths"):
            continue
        vp["covers_paths"] = list(entry["covers_paths"])
        written[vp_id] = entry
    return written


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_tasks(plan_dir: Path) -> List[Dict[str, Any]]:
    try:
        from verification_plan_delta import load_tasks

        return list(load_tasks(plan_dir))
    except Exception:  # noqa: BLE001 — 任务读不到时仍可用 repo 布局推断
        return []


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Backfill covers_paths for verification points that lack it.",
    )
    parser.add_argument("--plan-dir", required=True, help="plan directory")
    parser.add_argument(
        "--repo-root", default=None,
        help="repository/worktree root whose layout resolves path mentions "
             "(default: the plan's tasks.json project_dir, else the plan's repo)",
    )
    parser.add_argument(
        "--covers-out", default=None,
        help="write {vp_id: {covers_paths, basis}} JSON to this path",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="atomically rewrite verification_plan.json with inferred covers_paths",
    )
    parser.add_argument(
        "--fill-empty", action="store_true",
        help="also fill VPs whose covers_paths key exists but is empty "
             "(generation-time semantics; default leaves existing keys untouched)",
    )
    args = parser.parse_args(argv)

    plan_dir = Path(args.plan_dir)
    plan_path = plan_dir / "verification_plan.json"
    with open(plan_path, "r", encoding="utf-8") as handle:
        plan = json.load(handle)

    task_rows = _load_tasks(plan_dir)
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else plan_default_repo_root(plan_dir)
    )
    repo_paths = discover_repo_paths(repo_root)
    entries = infer_plan_covers(
        plan, repo_paths, task_rows=task_rows, fill_empty=args.fill_empty,
    )

    if args.covers_out:
        atomic_write_json(Path(args.covers_out), entries, indent=2, ensure_ascii=False)

    applied = 0
    if args.apply:
        for vp in _iter_vps(plan):
            if not isinstance(vp, dict) or not _needs_covers(
                vp, fill_empty=args.fill_empty,
            ):
                continue
            vp_id = str(vp.get("id") or "").strip()
            entry = entries.get(vp_id)
            if not entry or not entry.get("covers_paths"):
                continue
            vp["covers_paths"] = list(entry["covers_paths"])
            applied += 1
        atomic_write_json(plan_path, plan, indent=2, ensure_ascii=False)

    nonempty = sum(1 for entry in entries.values() if entry.get("covers_paths"))
    print(
        f"plan={plan_dir} repo={repo_root} vps_missing={len(entries)} "
        f"inferred_nonempty={nonempty} applied={applied}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
