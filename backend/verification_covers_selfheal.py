"""``covers_paths`` 的证据自愈：证据点名、却不在范围里的文件 → 补进范围。

背景
----
``covers_paths`` 是一条验证点自报的「它管哪一片代码」。上一轮 PASSED 的结论
能不能复用，看的是本轮变更路径是否**全部落在范围之外** —— 范围声明窄了
（漏掉一个真正参与判定的文件），那个文件上的改动就会被判成「与这条验证点
无关」，旧结论被复用，本该重跑的验证点被跳过。

生成期提示词要求逐条列出具体文件（``prompts.py`` / ``verification_plan_delta``），
但提示词不可能兜住百分之百：模型可能漏列、材料可能没点名。所以机制上再兜
一层 —— **一条验证点的证据点名的仓库文件，就应该是它的范围**：证据里出现、
却不在 ``covers_paths`` 里的文件 → 声明过窄 → 补上。

2026-12-28：从「只对 FAILED 补」扩成**对所有裁决补**（PASSED 也补）。
一轮验证跑完，每条 VP 的 citations / 证据就是它**实际验证了什么**的事后
事实 —— 它与规划期声明的 ``covers_paths`` 并起来，才是一份完整的范围。

哪些算「证据」
--------------
* 裁决条目里的证据文本（``evidence`` / ``actual_result``，JSON 字符串或字典
  都认）—— 证据里的 ``path:line`` 引用逐条扫出来；
* ``vp_artifacts/<vp_id>/citations.json`` 里每条引用的 ``file``（code_review
  的结构化出处）；
* ``verification_repair_tasks.json`` 里 ``failed_vp_id`` 对应那几条修复任务的
  ``files_to_modify``（修复要动的文件就是失败牵涉的文件）。

原则
----
* **只加不减**：已有条目一条不动；补的是**文件级条目**（证据点名哪个文件补
  哪个文件）。范围变宽只会多跑几条（安全侧）。
* **只认仓库里真实存在的文件**（``discover_repo_paths`` 列出的仓库相对路径）；
  证据里提到的绝对路径、沙箱路径、``.pdt`` 证据文件一律不算。
* **不静默**：补了哪些文件写进日志、带进报告（``covers_paths_widened``）。
* 任何一步失败都不阻断报告落盘（自愈是辅助事实）。

测试命令::

    pytest backend/tests/unit/verification/test_covers_selfheal.py -v
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set

from verification_round_scope import effective_covers_paths

logger = logging.getLogger(__name__)

COVERS_PATHS_FIELD = "covers_paths"
PLAN_FILENAME = "verification_plan.json"
REPAIR_TASKS_FILENAME = "verification_repair_tasks.json"
#: 报告里记录「这一轮给哪些验证点补过范围」的字段名（没有补就不出现）。
REPORT_WIDENED_FIELD = "covers_paths_widened"

# 路径候选：字母数字 + `_ . - /`（大小写都算）。冒号不进来 ——
# `path:line` 会被切成 `path`，行号自然丢掉。
_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-/]+")


def _repo_paths(project_root: Any) -> Set[str]:
    """项目树里真实存在的文件（仓库相对路径）—— 候选路径的过滤器。

    读不到（导入失败 / 目录不存在）→ 空集 —— 空集时整条自愈退化成 no-op，
    绝不会凭空补一个不存在的路径。
    """
    try:
        from verification_scope_backfill import discover_repo_paths

        return set(discover_repo_paths(project_root))
    except Exception:  # noqa: BLE001 — 自愈是辅助事实，读不到就算了
        return set()


def _normalise_candidate(
    token: Any, root: Path, repo_paths: Set[str],
) -> Optional[str]:
    """候选 token → 仓库相对路径；不是本仓库里真实存在的文件 → ``None``。"""
    if not isinstance(token, str):
        return None
    text = token.strip().strip("\"'`").replace("\\", "/")
    if not text:
        return None
    root_text = str(root).rstrip("/")
    if text.startswith(root_text + "/"):
        text = text[len(root_text) + 1:]
    if text.startswith("/") or text.startswith("~"):
        return None
    if text.startswith("./"):
        text = text[2:]
    if ".." in text.split("/"):
        return None
    text = text.strip("/")
    if not text:
        return None
    if text not in repo_paths:
        return None
    return text


def _iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)


def _entry_evidence_strings(entry: Dict[str, Any]) -> List[str]:
    """把一条裁决条目里的证据文本摊平。

    ``evidence`` 在报告里可能是 JSON 字符串（``execution_results`` 的原始
    形状），也可能是已经解析过的字典；``actual_result`` 里同样会写路径。
    两处都扫。
    """
    strings: List[str] = []
    actual = entry.get("actual_result")
    if isinstance(actual, str) and actual:
        strings.append(actual)
    evidence = entry.get("evidence")
    if isinstance(evidence, str) and evidence:
        try:
            evidence = json.loads(evidence)
        except (TypeError, ValueError):
            strings.append(evidence)
            evidence = None
    if evidence is not None:
        strings.extend(_iter_strings(evidence))
    return strings


def _files_from_evidence(
    entry: Dict[str, Any], root: Path, repo_paths: Set[str],
) -> List[str]:
    found: List[str] = []
    for text in _entry_evidence_strings(entry):
        for match in _PATH_TOKEN_RE.finditer(text):
            cand = _normalise_candidate(match.group(0), root, repo_paths)
            if cand and cand not in found:
                found.append(cand)
    return found


def _files_from_citations(
    plan_dir: Path, vp_id: str, root: Path, repo_paths: Set[str],
) -> List[str]:
    """``vp_artifacts/<vp_id>/citations.json`` 里每条引用的 ``file``。"""
    path = plan_dir / "vp_artifacts" / str(vp_id) / "citations.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    items = data.get("citations") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    out: List[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        cand = _normalise_candidate(item.get("file"), root, repo_paths)
        if cand and cand not in out:
            out.append(cand)
    return out


def _files_from_repair_tasks(
    plan_dir: Path, root: Path, repo_paths: Set[str],
) -> Dict[str, List[str]]:
    """修复任务快照里的 ``files_to_modify``，按 ``failed_vp_id`` 归到验证点。

    读不到 / 形状认不出 → 空表（自愈少一个来源，不报错）。
    """
    path = plan_dir / REPAIR_TASKS_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    tasks: List[Any] = []
    if isinstance(data, dict):
        rounds = data.get("rounds")
        if isinstance(rounds, list):
            for round_entry in rounds:
                if isinstance(round_entry, dict) and isinstance(
                    round_entry.get("tasks"), list
                ):
                    tasks.extend(round_entry["tasks"])
    elif isinstance(data, list):
        tasks = data
    by_vp: Dict[str, List[str]] = {}
    for task in tasks:
        if not isinstance(task, dict):
            continue
        vp_id = str(task.get("failed_vp_id") or "").strip()
        if not vp_id:
            continue
        files = task.get("files_to_modify")
        if not isinstance(files, (list, tuple)):
            continue
        for item in files:
            cand = _normalise_candidate(item, root, repo_paths)
            if cand and cand not in by_vp.setdefault(vp_id, []):
                by_vp[vp_id].append(cand)
    return by_vp


def _covered_by(path: str, covers: Sequence[str]) -> bool:
    """``path`` 落在 ``covers`` 的某一条里吗（文件相等，或位于某目录条目下）。"""
    for entry in covers:
        prefix = str(entry).rstrip("/")
        if not prefix:
            continue
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


#: 哪些裁决的状态参与证据自愈（2026-12-28：PASSED 也补 —— 它的证据同样
#: 说明了它实际验证了哪些文件）。DEFERRED / UNKNOWN / SKIPPED 不补：它们
#: 本身不参与复用，补了没有意义。
_WIDEN_STATUSES = frozenset({"PASSED", "FAILED"})


def widen_covers_from_results(
    plan_file: Any,
    results: Sequence[Dict[str, Any]],
    *,
    plan_dir: Any,
    project_root: Any,
) -> List[Dict[str, Any]]:
    """把验证点证据点名、却不在范围里的仓库文件补进它的 ``covers_paths``。

    :param plan_file: ``verification_plan.json`` 的路径。
    :param results: 本轮报告的 ``verification_results``（每项 ``id`` /
        ``status`` / ``evidence`` / ``actual_result``）。
    :param plan_dir: 计划目录（``vp_artifacts`` 与修复任务快照在它下面）。
    :param project_root: 项目树根 —— 候选文件必须真实存在于这里。
    :returns: 被补过范围的验证点记录 ``[{"vp_id", "added"}]``；没有补 → ``[]``。

    PASSED 与 FAILED 的裁决都补（2026-12-28：以前只补 FAILED）；没有声明
    范围（空 ``covers_paths``）的验证点是另一类问题（每轮重跑，安全侧），
    这里不碰。补完把计划文件原子写回；写不进去时返回 ``[]``（报告不声称
    补过）。
    """
    try:
        root = Path(str(project_root))
        repo_paths = _repo_paths(project_root)
        if not repo_paths:
            return []
        plan_path = Path(str(plan_file))
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return []
        points = plan.get("verification_points") if isinstance(plan, dict) else None
        if not isinstance(points, list):
            return []
        by_id = {
            str(p.get("id") or ""): p
            for p in points
            if isinstance(p, dict)
        }
        plan_dir_path = Path(str(plan_dir))
        repair_files = _files_from_repair_tasks(plan_dir_path, root, repo_paths)

        widened: List[Dict[str, Any]] = []
        for entry in results or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("status") or "").upper() not in _WIDEN_STATUSES:
                continue
            vp_id = str(entry.get("id") or entry.get("vp_id") or "").strip()
            vp = by_id.get(vp_id)
            if vp is None:
                continue
            covers = [
                item for item in (vp.get(COVERS_PATHS_FIELD) or [])
                if isinstance(item, str) and item.strip()
            ]
            if not covers:
                continue
            effective = effective_covers_paths(covers)
            candidates: List[str] = []
            for source in (
                _files_from_citations(plan_dir_path, vp_id, root, repo_paths),
                _files_from_evidence(entry, root, repo_paths),
                repair_files.get(vp_id, []),
            ):
                for path in source:
                    if path not in candidates:
                        candidates.append(path)
            added = [path for path in candidates if not _covered_by(path, effective)]
            if not added:
                continue
            vp[COVERS_PATHS_FIELD] = list(covers) + added
            widened.append({"vp_id": vp_id, "added": added})

        if not widened:
            return []

        try:
            from utils.atomic_io import atomic_write_json

            atomic_write_json(
                plan_path,
                plan,
                indent=2,
                ensure_ascii=False,
                reraise=True,
                logger=logger,
            )
        except Exception as write_exc:  # noqa: BLE001 — 写不进去就不声称补过
            logger.warning(
                "[verification_covers_selfheal] could not persist widened "
                "covers_paths: %s", write_exc,
            )
            return []

        for record in widened:
            logger.info(
                "[verification_covers_selfheal] VP %s covers_paths widened by "
                "evidence: %s",
                record["vp_id"],
                ", ".join(record["added"]),
            )
        return widened
    except Exception as exc:  # noqa: BLE001 — 自愈失败绝不阻断报告
        logger.warning("[verification_covers_selfheal] widening skipped: %s", exc)
        return []
