"""存量 ``code_review`` 判据 → ``repo_check`` 判据的转换通道（2027-01-02）。

这个模块解决什么
----------------
``repo_check``（:mod:`verification_repo_check_runner`）把机械可判的判据写成
**声明式检查**，由框架自己跑 —— 没有 LLM，判定是 (树, 声明) 的纯函数。
但 2027-01-01 之后的 48h 窗里它的生效面是 **0**：盘上 144 份
``verification_plan.json`` 里 ``repo_check`` 一条都没有（那是
``code_review`` 2523 / ``api_test`` 959 / ``ui_validation`` 195 /
``e2e`` 174 / ``full_ci`` 152）。原因不是没生成，而是**存量判据没人改写**：
窗内跑验证的 8 个计划，Phase-1 生成次数是 0（244 次入口全是
``Reusing on-disk plan``）—— 生成侧那条提示词（``backend/prompts.py``）
对存量计划永远用不上。

仓库自己的尺子量出：**2523 条 ``code_review`` 里有 251 条**被
:func:`verification_mechanical_criteria.detect_mechanical_criteria_violations`
判成「机械可判却写成散文」（全计划口径 255 条，含 3 条 ``e2e`` 与
1 条 ``ui_validation``）。这些判据本来可以由框架跑，却各自要起一个子
agent 去读几百轮。

这个模块提供那条**转换通道**：把一条 ``code_review`` 的判据读成声明式
检查。读得出来就转，读不出来就**不转**。

判定口径（为什么不猜）
----------------------
一条判据要转成 ``repo_check``，必须同时满足三件事：

1. **仓库的尺子说它机械可判** —— :func:`looks_mechanical`
   （:mod:`verification_mechanical_criteria`，命中 ≥2 个词族）。这不是
   本模块自己发明的口径，是仓库已经用来打回重生成的那把尺子。
2. **每一条机械断言都抽得完整** —— 每种 check kind 有自己的**抽取器**，
   抽不全就**整条不转**。宁可不算，也不要造出跑不动的检查：一个
   ``line_anchor_exists`` 少了 ``contains`` 会被运行器判成 schema 错误，
   一个 ``sha256_pin_equals`` 配错了路径会判 FAILED —— 两者都比"没转"
   更坏（前者是坏声明，后者是错断言）。
3. **尺子命中的每个词族都有对应的 check** —— 词族 → check kind 的映射
   写在 :data:`_FAMILY_TO_KIND`。少一个词族就意味着判据里有一半机械内容
   被**静默丢掉**：转出来的 ``repo_check`` 会 PASS，而原判据要的另一半
   从此没有人查。这是这套通道最危险的失败模式，所以它是硬门槛。

第 3 条在存量数据上的代价很大：``both_sides`` / ``preserved`` 两个词族
只能由 ``merge_keeps_both_sides`` 回答，而它要 base / ours / theirs 三个
sha —— 散文判据里基本抽不出来。所以绝大多数存量判据转不成整条
``repo_check``，只能转出**机械的那一半**。

这就是本模块为什么同时导出两个函数：

* :func:`convert_vp_to_repo_check` —— **整条**转（门槛全过）。给"判据
  全部机械可判"的计划用。
* :func:`extract_mechanical_checks` —— 只抽**机械的那一半**。这正是
  仓库已有的混合判据通道要的东西：``mechanical_checks`` 挂在
  ``code_review`` 判据上，框架先跑机械那半（失败就整条 FAILED，不起
  会话），过了再把结果交给子 agent 去判剩下那半
  （``backend/verification_subagent.py`` 的 ``_run_mechanical_precheck``）。

本模块是**纯函数**：给定 (判据, 树) 的输出是确定的，不写盘、不起进程
（只读一次 ``git ls-files``），不改任何计划文件。
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from verification_mechanical_criteria import (
    MECHANICAL_CRITERION_FAMILIES,
    looks_mechanical,
    matched_families,
)
from verification_repo_check_runner import validate_vp

logger = logging.getLogger(__name__)

#: The method a converted verification point uses.
REPO_CHECK_METHOD = "repo_check"

#: The field a converted VP carries: what was converted, and what stayed prose.
#:
#: It exists so a reader of the plan can tell the difference between "this
#: repo_check covers the whole original criterion" and "this repo_check
#: covers the mechanical part of it". The framework never reads it; it is
#: there for whoever looks at the plan next.
CONVERSION_NOTES_FIELD = "conversion_notes"

#: Which check kind answers which word family.
#:
#: The vocabulary lives in :mod:`verification_mechanical_criteria` (the ruler)
#: and in :mod:`verification_repo_check_runner` (the runner). This table is
#: only the **mapping** between them — it names no word and no check of its
#: own, so it cannot drift away from either side.
_FAMILY_TO_KIND: Dict[str, str] = {
    "conflict_marker": "no_conflict_markers",
    "both_sides": "merge_keeps_both_sides",
    "preserved": "merge_keeps_both_sides",
    "sha256_pin": "sha256_pin_equals",
    "line_anchor": "line_anchor_exists",
    "ledger": "ledger_union",
}

#: A 64-hex digest, not part of a longer hex run.
_DIGEST_RE = re.compile(r"(?<![0-9A-Za-z])([0-9a-fA-F]{64})(?![0-9A-Za-z])")

#: A repository path that carries a file extension.
_PATH_RE = re.compile(
    r"(?P<path>[A-Za-z0-9_./-]+"
    r"\.(?:py|md|json|js|jsx|ts|tsx|css|html|sh|yml|yaml|toml|cfg|ini|txt|csv|sql|lock))"
)

#: A ``path:line`` anchor — the path must carry an extension, otherwise
#: ``:3735`` (a bare line number) would be read as an anchor without a file.
_ANCHOR_RE = re.compile(
    r"(?P<path>[A-Za-z0-9_./-]+"
    r"\.(?:py|md|json|js|jsx|ts|tsx|css|html|sh|yml|yaml|toml|cfg|ini|txt|csv|sql|lock))"
    r":(?P<line>\d{1,6})"
)

#: A quoted token — the needle of a line anchor, or a ledger entry.
_QUOTED_RE = re.compile(r"[`\"']([^`\"'\n]{2,120})[`\"']|「([^「」\n]{2,120})」")

#: A verification-point id — the most common ledger entry.
_VP_ID_RE = re.compile(r"\bVP-\d{2,4}\b")

#: The sentence delimiters — a claim is read inside one sentence.
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")

#: ``path:line 的 symbol`` — the symbol named right after an anchor.
_AFTER_ANCHOR_RE = re.compile(
    r"^\s*(?:的|处|行|里的|中的|里的)\s*([A-Za-z_][A-Za-z0-9_]{2,60})"
)

#: A revision-ish token: 7 to 40 hex characters.
_REV_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-fA-F]{7,40})(?![0-9a-fA-F])")

#: Words that turn "conflict marker" from a topic into a **claim about the
#: tree**: the tree must not carry one.
_ABSENCE_WORDS: Tuple[str, ...] = (
    "无", "不得", "不能", "没有", "不存在", "不含", "不带", "未", "干净",
    "残留", "清除", "清掉", "free of", "no ", "not ", "must not", "absent",
    "empty",
)

#: Words that turn "conflict marker" into a **topic about code** (the
#: scanner, the implementation, the parser) rather than a claim about the
#: tree. A criterion that talks about the *implementation* of marker scanning
#: is a code-review criterion, not a repo_check.
_IMPLEMENTATION_WORDS: Tuple[str, ...] = (
    "扫描", "实现", "函数", "逻辑", "识别", "处理", "解析", "检测函数",
    "判据逻辑", "写法",
)

#: Words that say the claim is about **the whole tree**.
_WHOLE_TREE_WORDS: Tuple[str, ...] = (
    "整个跟踪树", "整个仓库", "整个树", "整棵树", "全仓", "全树", "全仓库",
    "跟踪树", "整个代码库", "整个 codebase",
)

#: Words that name a ledger / 台账.
_LEDGER_WORDS: Tuple[str, ...] = MECHANICAL_CRITERION_FAMILIES["ledger"]

#: Words that turn "ledger" from a topic into a **claim about what the
#: ledger holds**.
_INCLUSION_WORDS: Tuple[str, ...] = (
    "包含", "包括", "收录", "含有", "列全", "必须有", "应含", "并集", "都有",
    "contain", "include", "union", "holds",
)

#: Directories that never hold the files a plan is about — walking them
#: would drown the check in thousands of paths.
_TREE_NOISE_DIRS: Tuple[str, ...] = (
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", "dist", "build", ".next", ".tox",
    ".idea", ".vscode", "htmlcov", ".coverage", "target", ".gradle",
)

#: Git timeout — asking git must be bounded.
_GIT_TIMEOUT_SECONDS = 30


def _required_kind(family: str, families: Sequence[str]) -> str:
    """The check kind that answers a word family.

    One exception, and it is the repository's own wording:
    ``preserved`` on its own ("保留") is ordinary phrasing — the ruler says
    so itself ("``保留`` 单独出现是普通措辞"). It only asks for a
    ``merge_keeps_both_sides`` check when ``both_sides`` is there too; and
    when it is, the merge claim is detected and extracted (or the whole
    conversion is refused), so nothing is dropped.
    """
    if family == "preserved" and "both_sides" not in families:
        return ""
    return _FAMILY_TO_KIND.get(family, "")


# ---------------------------------------------------------------------------
# The tree a converted check is judged against
# ---------------------------------------------------------------------------


def _run_git(root: Path, args: Sequence[str]) -> Tuple[int, str]:
    """Run one git command in ``root``; never raises."""
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return 127, ""
    return completed.returncode, completed.stdout.decode("utf-8", errors="replace")


class _Tree:
    """The tree the converted checks will be judged against.

    Read-only: it enumerates files and answers "does this path exist".
    """

    def __init__(self, root: Optional[Path]) -> None:
        self.root: Optional[Path] = None
        if root is not None:
            try:
                self.root = Path(root).resolve()
            except OSError:
                self.root = None
        self._tracked: Optional[List[str]] = None

    @property
    def usable(self) -> bool:
        """Is there a tree to look at?"""
        return self.root is not None and self.root.is_dir()

    def tracked_files(self) -> List[str]:
        """Every tracked file (repo-relative, POSIX paths).

        ``git ls-files`` first — it is the same enumeration the runner uses
        for its whole-tree scan, and it skips the noise (venv, caches) that
        a filesystem walk would walk into. A tree that is not a git
        repository falls back to a filtered walk.
        """
        if self._tracked is not None:
            return self._tracked
        files: List[str] = []
        if self.root is not None:
            code, out = _run_git(self.root, ["ls-files", "-z"])
            if code == 0:
                files = [item for item in out.split("\0") if item]
            else:
                files = _walk_files(self.root)
        self._tracked = files
        return files

    def is_file(self, relative: str) -> bool:
        """Is ``relative`` a regular file inside the tree?"""
        if self.root is None or not relative:
            return False
        try:
            return (self.root / relative).is_file()
        except OSError:
            return False

    def is_dir(self, relative: str) -> bool:
        """Is ``relative`` a directory inside the tree?"""
        if self.root is None or not relative:
            return False
        try:
            return (self.root / relative).is_dir()
        except OSError:
            return False

    def expand(self, prefix: str) -> List[str]:
        """The files ``prefix`` covers.

        A file covers itself; a directory covers the files under it. The
        directory semantics are the scope semantics of
        :func:`verification_round_scope._prefix_covers`: a directory covers
        itself and what is under it, and nothing that merely shares its
        name prefix (``backend/verification_extra`` is not under
        ``backend/verification``).
        """
        normalised = _normalise_one(prefix)
        if not normalised:
            return []
        if self.is_file(normalised):
            return [normalised]
        if not self.is_dir(normalised):
            return []
        return [
            path for path in self.tracked_files()
            if _prefix_covers(normalised, path)
        ]


def _walk_files(root: Path) -> List[str]:
    """Every file under ``root``, minus the noise directories."""
    found: List[str] = []
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = [
            name for name in dirnames if name not in _TREE_NOISE_DIRS
        ]
        for name in filenames:
            absolute = Path(dirpath) / name
            try:
                relative = absolute.relative_to(root)
            except ValueError:  # pragma: no cover - defensive
                continue
            found.append(relative.as_posix())
    return sorted(found)


def _normalise_one(value: str) -> str:
    """Normalise one path / prefix.

    The same three steps as
    :func:`verification_round_scope._normalise_one`: backslashes become
    forward slashes, the trailing ``/`` goes, the leading ``./`` goes.
    """
    text = str(value or "").strip().replace("\\", "/")
    while text.endswith("/"):
        text = text[:-1]
    if text.startswith("./"):
        text = text[2:]
    return text


def _prefix_covers(prefix: str, path: str) -> bool:
    """Is ``path`` inside what ``prefix`` covers?

    Same semantics as :func:`verification_round_scope._prefix_covers`:
    a prefix is either a file or a directory, and a directory covers
    itself plus what is under it.
    """
    if not prefix or not path:
        return False
    scope = _normalise_one(prefix)
    if not scope:
        return False
    if path == scope:
        return True
    return path.startswith(scope + "/")


# ---------------------------------------------------------------------------
# Claims
# ---------------------------------------------------------------------------


@dataclass
class _Claim:
    """One mechanical claim found in a criterion, and what it turns into."""

    kind: str
    check: Optional[Dict[str, Any]] = None
    reason: str = ""
    category: str = ""


@dataclass
class ConversionOutcome:
    """What the converter made of one verification point.

    ``converted`` is the strict answer: the whole criterion became a
    ``repo_check``. ``checks`` holds the mechanical checks that were
    extracted — even when ``converted`` is ``False``, those checks are the
    part that *can* be decided by the framework, which is what the mixed
    ``mechanical_checks`` channel wants.

    ``reasons`` says why the conversion did not happen, one line per
    reason; ``categories`` groups those lines so a report can count them
    (the same reason with a different path in it is the same reason).
    """

    converted: bool = False
    checks: List[Dict[str, Any]] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    categories: List[str] = field(default_factory=list)
    families: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "converted": self.converted,
            "checks": [dict(check) for check in self.checks],
            "reasons": list(self.reasons),
            "categories": list(self.categories),
            "families": list(self.families),
        }


def _criterion_text(vp: Dict[str, Any]) -> str:
    """The prose a criterion is written in.

    The same three fields the ruler reads
    (:func:`verification_mechanical_criteria._text_of`) — but **not**
    lower-cased: a needle has to keep its case, because the runner
    compares it against the line as it is written.
    """
    parts = [
        str(vp.get("title") or ""),
        str(vp.get("expected_result") or ""),
        str(vp.get("related_prd_criteria") or ""),
    ]
    return "\n".join(parts)


def _quoted_tokens(text: str) -> List[Tuple[int, int, str]]:
    """Every quoted / back-ticked token, with the span it occupies."""
    found: List[Tuple[int, int, str]] = []
    for match in _QUOTED_RE.finditer(text):
        token = match.group(1) if match.group(1) is not None else match.group(2)
        if token:
            found.append((match.start(), match.end(), token))
    return found


def _looks_like_path(token: str) -> bool:
    """Is this token a file path rather than a symbol?"""
    text = token.strip()
    if not text or "/" in text or "\\" in text:
        return True
    return bool(_PATH_RE.fullmatch(text))


def _is_needle_candidate(token: str) -> bool:
    """Could this token be the text expected on a line?

    A needle has to be something the criterion literally says is *on that
    line*. A path is not (the path is the anchor, not the content); a bare
    number is not (a line number is not what the line contains).
    """
    text = token.strip()
    if len(text) < 3 or len(text) > 120:
        return False
    if _looks_like_path(text):
        return False
    if text.isdigit():
        return False
    if text.startswith("http://") or text.startswith("https://"):
        return False
    return True


def _resolved_covers(vp: Dict[str, Any], tree: _Tree) -> List[str]:
    """The files the VP covers, as they exist in the tree.

    ``covers_paths`` may name a directory; the directory is expanded into
    the files under it (the scope semantics of
    :func:`verification_round_scope._prefix_covers`). A path that is not in
    the tree is dropped — a check on a file that is not there would only
    produce a "cannot judge" verdict.
    """
    covers = vp.get("covers_paths")
    if not isinstance(covers, list):
        return []
    resolved: List[str] = []
    for item in covers:
        if not isinstance(item, str) or not item.strip():
            continue
        for path in tree.expand(item):
            if path not in resolved:
                resolved.append(path)
    return resolved


# ---------------------------------------------------------------------------
# Per-kind extraction
# ---------------------------------------------------------------------------


def _extract_conflict_claim(
    text: str, vp: Dict[str, Any], tree: _Tree,
) -> Optional[_Claim]:
    """The claim "these files carry no conflict marker"."""
    needles = MECHANICAL_CRITERION_FAMILIES["conflict_marker"]
    lowered = text.lower()
    if not any(needle.lower() in lowered for needle in needles):
        return None

    window = _claim_window(text, needles)
    if window is None:
        # The criterion talks *about* marker scanning rather than *about
        # the tree* — a code-review criterion, not a repo_check.
        return None

    paths = _resolved_covers(vp, tree)
    if paths:
        return _Claim("no_conflict_markers", {
            "kind": "no_conflict_markers",
            "paths": paths,
        })
    if any(word in window for word in _WHOLE_TREE_WORDS):
        # "the whole tracked tree carries no marker" — the runner scans
        # every tracked file when no path is named.
        return _Claim("no_conflict_markers", {"kind": "no_conflict_markers"})
    return _Claim(
        "no_conflict_markers", None,
        "判据说不得有冲突标记，但 covers_paths 里没有一个文件在树里存在，"
        "抽不出可判的文件",
        "冲突标记：判据覆盖的文件在树里不存在",
    )


def _claim_window(text: str, needles: Sequence[str]) -> Optional[str]:
    """The part of the text that makes a claim — or ``None`` if it is a topic.

    A claim needs an **absence** word near the marker word ("no conflict
    marker in the tree"). A criterion that only talks about the marker
    *scanner* ("the scanner must treat ``=======`` as a setext underline")
    is a code-review criterion: the tree may well carry markers, and the
    thing to review is the code.
    """
    lowered = text.lower()
    for needle in needles:
        start = 0
        while True:
            index = lowered.find(needle.lower(), start)
            if index < 0:
                break
            left = max(0, index - 60)
            right = min(len(text), index + len(needle) + 60)
            window = text[left:right]
            if any(word in window for word in _IMPLEMENTATION_WORDS):
                # Implementation talk nearby — look for an absence word
                # further away before giving up on this occurrence.
                outer = text[max(0, index - 160):min(len(text), index + 160)]
                if not any(word in outer for word in _ABSENCE_WORDS):
                    start = index + len(needle)
                    continue
            if any(word in window for word in _ABSENCE_WORDS):
                return window
            start = index + len(needle)
    return None


def _extract_sha256_claim(
    text: str, vp: Dict[str, Any], tree: _Tree,
) -> List[_Claim]:
    """The claims "this file's digest is pinned to this value"."""
    claims: List[_Claim] = []
    used_paths: Dict[str, int] = {}
    for match in _DIGEST_RE.finditer(text):
        digest = match.group(1).lower()
        path = _path_bound_to_digest(text, match.start(), digest)
        if not path:
            claims.append(_Claim(
                "sha256_pin_equals", None,
                f"判据里有一个 sha256 摘要（{digest[:12]}…），"
                "但它没有绑定到一个具体路径",
                "sha256：摘要没有绑定到路径",
            ))
            continue
        if path in used_paths:
            claims.append(_Claim(
                "sha256_pin_equals", None,
                f"同一个路径 {path} 绑了两个 sha256 摘要，"
                "判据自相矛盾，不猜哪个是真的",
                "sha256：同一路径绑了两个摘要",
            ))
            continue
        used_paths[path] = 1
        claims.append(_Claim("sha256_pin_equals", {
            "kind": "sha256_pin_equals",
            "path": path,
            "sha256": digest,
        }))
    return claims


def _path_bound_to_digest(text: str, digest_at: int, digest: str) -> str:
    """The path a digest is pinned to.

    A digest on its own says nothing — ``sha256`` of *what*? The path has
    to be **bound** to it: either the text between them says so
    (``"frontend/app.js" = <digest>``, ``… 等于 <digest>``), or the path is
    quoted or bracketed right before it
    (``frozen_sha256['backend/x.py'] … （当前为 <digest>）``).
    """
    left = max(0, digest_at - 160)
    best: Optional[Tuple[int, str]] = None
    for match in _PATH_RE.finditer(text, left, digest_at):
        path = match.group("path")
        between = text[match.end():digest_at]
        linked = any(token in between for token in ("==", "=", "等于", "为", "：", ":"))
        quoted = text[max(0, match.start() - 1):match.end() + 1]
        bracketed = (
            quoted.startswith("'") or quoted.startswith('"')
            or quoted.startswith("[")
            or text[match.end():match.end() + 2] in ("']", '"]')
        )
        if not (linked or bracketed):
            continue
        distance = digest_at - match.end()
        if best is None or distance < best[0]:
            best = (distance, path)
    return best[1] if best else ""


def _extract_anchor_claims(
    text: str, vp: Dict[str, Any], tree: _Tree,
) -> List[_Claim]:
    """The claims "this symbol sits on this line of this file"."""
    claims: List[_Claim] = []
    seen: set = set()
    for match in _ANCHOR_RE.finditer(text):
        path = match.group("path")
        line = int(match.group("line"))
        if (path, line) in seen:
            continue
        seen.add((path, line))
        needle = _needle_for_anchor(text, match.start(), match.end())
        if not needle:
            claims.append(_Claim(
                "line_anchor_exists", None,
                f"判据里有锚点 {path}:{line}，但抽不出那一行应当包含什么文本"
                "（运行器拒绝空的 contains —— 空串在任何一行里都成立，"
                "等于什么都没判）",
                "行号锚点：抽不出该行应当包含的文本",
            ))
            continue
        claims.append(_Claim("line_anchor_exists", {
            "kind": "line_anchor_exists",
            "path": path,
            "line": line,
            "contains": needle,
        }))
    return claims


def _needle_for_anchor(text: str, anchor_start: int, anchor_end: int) -> str:
    """The text the anchored line is expected to carry.

    Only two forms count, and both name the symbol **on that line**:

    * `` `symbol`（path:line） `` — the symbol is written right before the
      anchor;
    * ``path:line 的 symbol`` — the symbol is written right after it.

    A token that merely appears *near* the anchor is not the content of
    that line: ``backend/x.py:4416）：它返回的 `pid` 是…`` talks *about*
    line 4416, it does not say what line 4416 contains. Reading a needle
    out of that would produce a check that asserts the wrong thing — and a
    check that asserts the wrong thing is worse than no check, because it
    answers "FAILED" for a tree that is fine.
    """
    # Form A — the symbol right before the anchor.
    for start, end, token in _quoted_tokens(text):
        if end > anchor_start:
            continue
        between = text[end:anchor_start]
        if len(between) > 15 or _quoted_or_symbol_between(text, between):
            continue
        if not _is_needle_candidate(token):
            continue
        return _clean_needle(token)

    # Form B — ``path:line 的 symbol``.
    tail = text[anchor_end:]
    match = _AFTER_ANCHOR_RE.match(tail)
    if match and _looks_like_symbol(match.group(1)):
        return _clean_needle(match.group(1))
    quoted = _QUOTED_RE.match(tail.lstrip())
    if quoted:
        token = quoted.group(1) if quoted.group(1) is not None else quoted.group(2)
        if token and _is_needle_candidate(token):
            return _clean_needle(token)
    return ""


def _quoted_or_symbol_between(text: str, between: str) -> bool:
    """Does the gap between a token and an anchor hold another name?"""
    return bool(_QUOTED_RE.search(between)) or bool(
        re.search(r"[A-Za-z_][A-Za-z0-9_]*", between)
    )


def _clean_needle(token: str) -> str:
    """The symbol without its call syntax — ``f()`` → ``f``."""
    text = token.strip()
    if text.endswith("()"):
        text = text[:-2]
    return text.strip()


def _looks_like_symbol(token: str) -> bool:
    """Is this bare token a symbol rather than an English word?

    ``create_coding_tool`` and ``BASELINE_FINGERPRINT`` are symbols;
    ``the`` and ``is`` are words. The distinction that holds across the
    stored plans: a symbol carries an underscore or an internal capital.
    """
    text = token.strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", text):
        return False
    if len(text) < 4:
        return False
    return "_" in text or bool(re.search(r"[a-z][A-Z]", text))


def _extract_ledger_claim(
    text: str, vp: Dict[str, Any], tree: _Tree,
) -> Optional[_Claim]:
    """The claim "the ledger holds these entries"."""
    incomplete: Optional[_Claim] = None
    for start, end in _segments(text):
        segment = text[start:end]
        lowered = segment.lower()
        if not any(word.lower() in lowered for word in _LEDGER_WORDS):
            continue
        if not any(signal in segment for signal in _INCLUSION_WORDS):
            # The criterion talks *about* a ledger (「运行时账本」as a
            # topic), it does not claim the ledger holds something.
            continue
        path = _ledger_path(segment, vp, tree)
        if not path:
            incomplete = incomplete or _Claim(
                "ledger_union", None,
                "判据提到台账 / ledger，但抽不出它是哪个文件",
                "台账：抽不出台账是哪个文件",
            )
            continue
        entries = _ledger_entries(segment, path)
        if not entries:
            incomplete = incomplete or _Claim(
                "ledger_union", None,
                f"判据提到台账 {path}，但抽不出它必须包含哪些条目",
                "台账：抽不出它必须包含哪些条目",
            )
            continue
        return _Claim("ledger_union", {
            "kind": "ledger_union",
            "path": path,
            "entries": entries,
        })
    return incomplete


def _segments(text: str) -> List[Tuple[int, int]]:
    """The sentence-sized stretches of the criterion.

    A ledger claim is read inside **one sentence**: the file and the
    entries it must hold belong to the same statement. Reading them out
    of the whole paragraph would let a verification-point id from another
    sentence become an "entry" of this ledger.
    """
    spans: List[Tuple[int, int]] = []
    start = 0
    for match in _SENTENCE_SPLIT_RE.finditer(text):
        if match.start() > start:
            spans.append((start, match.start()))
        start = match.end()
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def _ledger_path(window: str, vp: Dict[str, Any], tree: _Tree) -> str:
    """The ledger file named in this stretch of text.

    A ledger is a file whose name says so (``docs/verification_ledger.md``)
    or a file written right next to the word that names it. A file that
    merely sits in the same paragraph is not the ledger.
    """
    paths = [match.group("path") for match in _PATH_RE.finditer(window)]
    for path in paths:
        name = path.rsplit("/", 1)[-1].lower()
        if "ledger" in name or "台账" in path or "账本" in path:
            return path
    if len(paths) == 1:
        return paths[0]
    # The VP's own scope names the ledger.
    for item in vp.get("covers_paths") or []:
        if not isinstance(item, str):
            continue
        name = item.rsplit("/", 1)[-1].lower()
        if "ledger" in name or "台账" in item or "账本" in item:
            return item
    return ""


def _ledger_entries(window: str, path: str) -> List[str]:
    """The entries the ledger must hold, as the criterion states them.

    Only the entries written **next to the ledger claim** count — a
    verification-point id from another sentence is not an entry of this
    ledger.
    """
    entries: List[str] = []
    for match in _VP_ID_RE.finditer(window):
        value = match.group(0)
        if value not in entries:
            entries.append(value)
    if entries:
        return entries
    for _start, _end, token in _quoted_tokens(window):
        value = token.strip()
        if not value or _looks_like_path(value) or value == path:
            continue
        if len(value) > 80:
            continue
        if value not in entries:
            entries.append(value)
    return entries


def _extract_merge_claim(
    text: str, vp: Dict[str, Any], tree: _Tree,
) -> Optional[_Claim]:
    """The claim "the merge kept both sides"."""
    if not _mentions_both_sides(text):
        # "the merge result carries no conflict marker" is a conflict
        # claim, not a merge-preservation claim: it says nothing about
        # the two sides.
        return None
    base = _labelled_revision(text, ("base", "基线", "共同祖先"))
    ours = _labelled_revision(text, ("ours", "本分支侧", "分支侧", "我们侧", "我方"))
    theirs = _labelled_revision(text, ("theirs", "对方侧", "对侧", "对方分支"))
    if not (base and ours and theirs):
        return _Claim(
            "merge_keeps_both_sides", None,
            "判据提到合并保留两侧，但抽不出 base / ours / theirs 三个 sha "
            "（散文里通常只写得出一两个）",
            "合并保留：抽不出 base/ours/theirs 三个 sha",
        )
    paths = _resolved_covers(vp, tree)
    if not paths:
        return _Claim(
            "merge_keeps_both_sides", None,
            "判据提到合并保留两侧，但 covers_paths 里没有树里真实存在的文件",
            "合并保留：判据覆盖的文件在树里不存在",
        )
    return _Claim("merge_keeps_both_sides", {
        "kind": "merge_keeps_both_sides",
        "base": base,
        "ours": ours,
        "theirs": theirs,
        "paths": paths,
    })


def _mentions_both_sides(text: str) -> bool:
    """Does the criterion claim that **both sides** survived?

    The ruler's own ``both_sides`` vocabulary is the signal, plus the
    "merge … kept" phrasing. The word "merge" alone is not enough: "the
    merge result carries no conflict marker" says nothing about the two
    sides, and treating it as a merge-preservation claim would refuse a
    conversion that loses nothing.
    """
    lowered = text.lower()
    for needle in MECHANICAL_CRITERION_FAMILIES["both_sides"]:
        if needle.lower() in lowered:
            return True
    merge_words = ("合并", "merge", "rebase")
    preserved_words = MECHANICAL_CRITERION_FAMILIES["preserved"]
    if any(word.lower() in lowered for word in merge_words):
        return any(word.lower() in lowered for word in preserved_words)
    return False


def _labelled_revision(text: str, labels: Sequence[str]) -> str:
    """The revision a label points at — ``base=abc123`` / ``base 侧（abc123）``."""
    for label in labels:
        pattern = re.compile(
            re.escape(label)
            + r"[^\n]{0,12}?[\(\[（]?([0-9a-fA-F]{7,40})",
        )
        for match in pattern.finditer(text):
            value = match.group(1)
            if _REV_RE.fullmatch(value):
                return value.lower()
    return ""


# ---------------------------------------------------------------------------
# The conversion
# ---------------------------------------------------------------------------


def _extract_claims(
    vp: Dict[str, Any], tree: _Tree,
) -> List[_Claim]:
    """Every mechanical claim the criterion states."""
    text = _criterion_text(vp)
    claims: List[_Claim] = []
    conflict = _extract_conflict_claim(text, vp, tree)
    if conflict is not None:
        claims.append(conflict)
    claims.extend(_extract_sha256_claim(text, vp, tree))
    claims.extend(_extract_anchor_claims(text, vp, tree))
    ledger = _extract_ledger_claim(text, vp, tree)
    if ledger is not None:
        claims.append(ledger)
    merge = _extract_merge_claim(text, vp, tree)
    if merge is not None:
        claims.append(merge)
    return claims


def _dedupe_checks(checks: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Checks without duplicates, order kept."""
    seen: List[str] = []
    unique: List[Dict[str, Any]] = []
    for check in checks:
        key = repr(sorted(check.items()))
        if key in seen:
            continue
        seen.append(key)
        unique.append(dict(check))
    return unique


def describe_conversion(
    vp: Dict[str, Any], *, project_root: Optional[Any] = None,
) -> ConversionOutcome:
    """What the converter makes of one verification point.

    Read-only and deterministic: the same point and the same tree always
    produce the same outcome.

    :param vp: one verification point.
    :param project_root: the tree the checks would be judged against.
        ``None`` → the paths cannot be resolved, so nothing converts.
    """
    outcome = ConversionOutcome()
    if not isinstance(vp, dict):
        outcome.reasons.append("VP is not an object")
        return outcome

    text = _criterion_text(vp)
    outcome.families = matched_families(text)

    if not looks_mechanical(vp):
        outcome.reasons.append(
            "判据没命中仓库的机械词族（至少两个族才算机械可判），"
            "它本来就不是一条 repo_check",
        )
        outcome.categories.append("判据没命中机械词族")
        return outcome

    tree = _Tree(Path(project_root) if project_root is not None else None)
    claims = _extract_claims(vp, tree)

    for claim in claims:
        if claim.check is None:
            outcome.reasons.append(f"[{claim.kind}] {claim.reason}")
            outcome.categories.append(claim.category or claim.kind)
        else:
            outcome.checks.append(claim.check)

    # The checks the point already declared stay in the conversion.
    declared = vp.get("mechanical_checks")
    if isinstance(declared, list):
        for check in declared:
            if isinstance(check, dict):
                outcome.checks.append(check)
    outcome.checks = _dedupe_checks(outcome.checks)

    if outcome.reasons:
        # A claim that could not be extracted completely blocks the whole
        # conversion — half a check is worse than no check.
        return outcome

    if not outcome.checks:
        outcome.reasons.append(
            "判据命中了机械词族，但一条具体的机械断言都抽不出来",
        )
        outcome.categories.append("词族命中但抽不出具体断言")
        return outcome

    # Every word family the ruler found has to be answered by a check —
    # otherwise the conversion silently drops that part of the criterion.
    emitted = {str(check.get("kind")) for check in outcome.checks}
    missing = [
        family for family in outcome.families
        if _required_kind(family, outcome.families)
        and _required_kind(family, outcome.families) not in emitted
    ]
    if missing:
        outcome.reasons.append(
            "判据里这几族机械内容没有对应的检查（转过去会被丢掉）："
            + "、".join(missing),
        )
        outcome.categories.append(
            "词族没有对应的检查（转过去会被丢掉）：" + "、".join(missing)
        )
        return outcome

    outcome.converted = True
    return outcome


def extract_mechanical_checks(
    vp: Dict[str, Any], *, project_root: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """The mechanical half of a criterion — the checks that *can* be made.

    This is what the mixed criterion channel wants: the mechanical part
    goes into ``mechanical_checks`` on a ``code_review`` point, the
    framework runs it first, and the model judges only what is left
    (``backend/verification_subagent.py``'s ``_run_mechanical_precheck``).

    Unlike :func:`convert_vp_to_repo_check` this does **not** require the
    criterion to be fully mechanical — that is the point: it is the part
    that is mechanical.
    """
    outcome = describe_conversion(vp, project_root=project_root)
    return [dict(check) for check in outcome.checks]


def convert_vp_to_repo_check(
    vp: Dict[str, Any], *, project_root: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """Rewrite one ``code_review`` verification point as a ``repo_check``.

    Returns the new point, or ``None`` when the criterion cannot be
    converted **completely** — when a claim cannot be extracted, when the
    point's word families are not all answered by a check, or when the
    runner's own validator rejects the result.

    The other fields of the point are carried over as they are; only
    ``verification_method`` changes and ``checks`` is added. A
    ``conversion_notes`` field records what was converted and what stayed
    prose.

    :param vp: one verification point.
    :param project_root: the tree the checks would be judged against.
    """
    outcome = describe_conversion(vp, project_root=project_root)
    if not outcome.converted or not outcome.checks:
        return None

    converted = dict(vp)
    converted["verification_method"] = REPO_CHECK_METHOD
    converted["checks"] = [dict(check) for check in outcome.checks]
    notes = [
        f"由 {vp.get('verification_method', 'code_review')} 判据机械转换而来"
        f"（{len(outcome.checks)} 条声明式检查："
        + "、".join(str(check.get("kind")) for check in outcome.checks)
        + "）；判据里剩下的散文部分不在这些检查的判定范围内。",
    ]
    existing = vp.get(CONVERSION_NOTES_FIELD)
    if isinstance(existing, list):
        notes.extend(str(item) for item in existing)
    converted[CONVERSION_NOTES_FIELD] = notes

    # The runner's validator is the gate: a conversion that the runner
    # would reject is not a conversion.
    issues = validate_vp(converted)
    if issues:
        logger.info(
            "[mechanical_conversion] %s converted but the runner rejects it: %s",
            vp.get("id"), "; ".join(issue.detail for issue in issues),
        )
        return None
    return converted
