"""A parsed ``FILE:`` body must look like a whole file before it is written.

2027-01-01: a repair subagent edited the repository correctly with its
edit tool (``git diff --stat`` on the attempt tree: +5/−5), then
followed the executor prompt — *"Provide a list of files ... with their
FULL content. Format: FILE: path ..."* — and emitted two ``FILE:``
fenced blocks in its final reply. The blocks were **not** the files:
their bodies were the tool's own ``(line N) …`` line-numbered excerpt
view — 4 lines for ``rounds/round36/critique.md`` and 1 line for
``STATE.md``.

``parse_files_from_response``'s regex —

    FILE:\\s*(.*?)\\n```(?:\\w+)?\\n(.*?)\\n```

— captured those bodies, checked nothing about them, and the executor
wrote them over the files: ``STATE.md`` went from 278 lines to 1
(125 B), ``critique.md`` from 490 lines to 4 (1029 B), and the
truncation rode along in the delivery commit ``055d4b2`` — where the
same round's three code_review VPs judged FAILED.

The path guard (``test_parse_files_path_guard.py``) cannot catch this:
the target *was* a plausible in-project path. The damage was in the
body.

Three things are pinned here:

1. a body whose every non-blank line starts with ``(line N)`` is
   skipped, not written;
2. the incident as it happened — both blocks, together — writes
   nothing;
3. the guard is narrow: an ordinary whole-file block still goes
   through, and a block that only *partly* looks like an excerpt is
   not mistaken for one.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, List

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from agent import AutonomousAgent  # noqa: E402


class _LogRecorder:
    def __init__(self) -> None:
        self.warnings: List[str] = []

    def warning(self, event: str, message: str, **kwargs: Any) -> None:
        self.warnings.append(event)

    def info(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover
        pass

    def error(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover
        pass

    def debug(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover
        pass


def _agent(project_dir: Path) -> AutonomousAgent:
    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = project_dir
    agent.logger = _LogRecorder()
    return agent


def _block(target: str, body: str = "x = 1") -> str:
    return f"FILE: {target}\n```python\n{body}\n```"


# ---------------------------------------------------------------------------
# The incident
# ---------------------------------------------------------------------------


def test_line_numbered_excerpt_block_is_skipped(tmp_path):
    """The 2027-01-01 shape: the body is a view, not the file.

    Before the fix this body was written over ``STATE.md`` as-is,
    turning a 278-line file into a 1-line file.
    """
    agent = _agent(tmp_path)
    body = (
        "(line 227) （`harness/render_views.py` 的 `fit_camera`，"
        "`FILL = 0.90`）。模型一改（round36 压薄头罩 3.35%），"
    )
    response = _block("STATE.md", body)

    assert agent.parse_files_from_response(response) == {}
    assert "file_write_content_rejected" in agent.logger.warnings


def test_incident_response_writes_nothing(tmp_path):
    """Both blocks of the original reply, together.

    ``rounds/round36/critique.md`` (490 lines) and ``STATE.md``
    (278 lines) were truncated to 4 and 1 lines respectively.
    """
    agent = _agent(tmp_path)
    critique = _block(
        "rounds/round36/critique.md",
        "\n".join(
            [
                "(line 6)   1. **冰壳穹顶压薄**：……（−3.35%）；",
                "(line 33)  | 轮廓比例 | **5** | ……",
                "(line 62)  | ⑦ 环内脸干净：…… |",
                "(line 107) round36 的头罩压薄 3.35% 之后取景就变了，……",
            ]
        ),
    )
    state = _block(
        "STATE.md",
        "(line 227) （`harness/render_views.py` 的 `fit_camera`，"
        "`FILL = 0.90`）。模型一改（round36 压薄头罩 3.35%），",
    )
    response = critique + "\n" + state

    assert agent.parse_files_from_response(response) == {}
    assert agent.logger.warnings.count("file_write_content_rejected") == 2


# ---------------------------------------------------------------------------
# Ordinary writes still work
# ---------------------------------------------------------------------------


def test_full_file_block_is_unaffected(tmp_path):
    agent = _agent(tmp_path)
    response = _block("backend/a.py", "x = 1\ny = 2")

    assert agent.parse_files_from_response(response) == {
        "backend/a.py": "x = 1\ny = 2",
    }
    assert "file_write_content_rejected" not in agent.logger.warnings


def test_partially_prefixed_block_is_not_an_excerpt(tmp_path):
    """The guard must stay narrow.

    Only *some* of the lines carry a ``(line N)`` prefix, so this is an
    ordinary file body that happens to mention a line number — it must
    still be written.
    """
    agent = _agent(tmp_path)
    response = _block("backend/a.py", "(line 1) first\nx = 1")

    parsed = agent.parse_files_from_response(response)

    assert parsed == {"backend/a.py": "(line 1) first\nx = 1"}
    assert "file_write_content_rejected" not in agent.logger.warnings


# ---------------------------------------------------------------------------
# The guard itself
# ---------------------------------------------------------------------------


def test_excerpt_detection_is_all_lines_not_any(tmp_path):
    """The predicate, directly: every non-blank line must be prefixed."""
    agent = _agent(tmp_path)

    assert agent._looks_like_line_numbered_excerpt("(line 1) a\n(line 2) b")
    assert not agent._looks_like_line_numbered_excerpt("(line 1) a\nplain")
    assert not agent._looks_like_line_numbered_excerpt("x = 1")
    # An empty (or blank-only) body is not this shape — leave it alone.
    assert not agent._looks_like_line_numbered_excerpt("")
    assert not agent._looks_like_line_numbered_excerpt("   \n\t\n")
    # Blank lines inside an excerpt do not break the shape.
    assert agent._looks_like_line_numbered_excerpt("(line 1) a\n\n(line 2) b")
