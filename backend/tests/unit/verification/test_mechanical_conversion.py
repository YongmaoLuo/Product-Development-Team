"""存量 ``code_review`` 判据 → ``repo_check`` 的转换通道（2027-01-02）。

为什么要有这条通道
------------------
``repo_check``（:mod:`verification_repo_check_runner`）把机械可判的判据写成
**声明式检查**，由框架自己跑 —— 没有 LLM，判定是 (树, 声明) 的纯函数。
但 2027-01-01 之后的 48h 窗里它一条都没生效：盘上 144 份计划里
``repo_check`` 是 0 条，而仓库自己的尺子量出 251 条 ``code_review`` 判据
「机械可判却写成散文」。存量计划没人改写 —— 生成侧那条提示词对它们
永远用不上。

这个模块提供那条转换通道。这份文件钉住的行为：

* **每种 kind 各有一正一反** —— 抽得出就转，抽不出就 ``None``，不猜。
* **抽不出的代价是硬的** —— 抽不出的那条判据**整条**不转（半个 check
  比没有 check 更坏：坏声明会被运行器判成 schema 错误）。
* **不能静默丢判据** —— 判据命中的每个机械词族都必须有对应的 check，
  否则转过去的 ``repo_check`` 会 PASS，而原判据要的另一半从此没人查。
* **转出来的声明必须能被运行器接受**（``validate_vp``），并���真树跑一次。
* **dry-run 脚本只读** —— 计数函数对一份小样例目录给出正确的数字，且
  跑完不动任何计划文件。

这份文件钉住的**不做**的事：

* **不把散文里的路径当成判据主体** —— ``covers_paths`` 之外的路径不进来
  （判据在散文里点名了文件、而 ``covers_paths`` 是空的 → 不转）。
* **不造半个 check** —— ``line_anchor_exists`` 抽不出 ``contains`` 就是
  不转（运行器拒绝空的 ``contains``：空串在任何一行里都成立）。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from verification_mechanical_conversion import (  # noqa: E402
    CONVERSION_NOTES_FIELD,
    convert_vp_to_repo_check,
    describe_conversion,
    extract_mechanical_checks,
)
from verification_repo_check_runner import (  # noqa: E402
    STATUS_FAILED,
    STATUS_PASSED,
    run_repo_check_verification,
    validate_vp,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _vp(**overrides) -> Dict[str, Any]:
    """One ``code_review`` verification point."""
    vp: Dict[str, Any] = {
        "id": "VP-001",
        "title": "一条判据",
        "verification_method": "code_review",
        "expected_result": "判据正文",
    }
    vp.update(overrides)
    return vp


def _load_report_module():
    """Load the dry-run script as a module (it lives outside the package)."""
    script = _REPO_ROOT / "scripts" / "verification_mechanical_conversion_report.py"
    name = "verification_mechanical_conversion_report"
    spec = importlib.util.spec_from_file_location(name, script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # A dataclass resolves its own module through sys.modules — so the
    # module has to be registered before it is executed.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def tree(tmp_path: Path) -> Path:
    """A small tree to judge checks against."""
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "x.py").write_text(
        "def _symbol():\n    return 1\n", encoding="utf-8",
    )
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "verification_ledger.md").write_text(
        "- VP-031\n- VP-032\n", encoding="utf-8",
    )
    return tmp_path


def _digest_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# no_conflict_markers
# ---------------------------------------------------------------------------


def test_conflict_marker_criterion_converts(tree: Path) -> None:
    """A criterion that says "no conflict marker in these files" converts."""
    vp = _vp(
        title="合并结果里不得有冲突标记",
        expected_result=(
            "backend/x.py 不得有冲突标记（<<<<<<< / ======= / >>>>>>>），"
            "且 backend/x.py 的 sha256 必须等于 "
            + _digest_of(tree / "backend" / "x.py")
        ),
        covers_paths=["backend/x.py"],
    )
    converted = convert_vp_to_repo_check(vp, project_root=tree)
    assert converted is not None
    assert converted["verification_method"] == "repo_check"
    kinds = [check["kind"] for check in converted["checks"]]
    assert "no_conflict_markers" in kinds
    conflict = next(
        check for check in converted["checks"]
        if check["kind"] == "no_conflict_markers"
    )
    assert conflict["paths"] == ["backend/x.py"]


def test_conflict_marker_as_a_topic_is_not_a_claim(tree: Path) -> None:
    """Talking *about* marker scanning is a code review, not a repo check."""
    vp = _vp(
        title="冲突标记扫描器把 ======= 当成 Markdown 下划线",
        expected_result=(
            "冲突标记扫描的实现把 ======= 当成 setext 下划线处理，"
            "只有同一文件带 <<<<<<< 时才算冲突；"
            "backend/x.py 的 sha256 必须等于 "
            + _digest_of(tree / "backend" / "x.py")
        ),
        covers_paths=["backend/x.py"],
    )
    assert convert_vp_to_repo_check(vp, project_root=tree) is None


def test_conflict_criterion_without_a_real_file_is_refused(tree: Path) -> None:
    """A path that is not in the tree cannot be judged — so no conversion."""
    vp = _vp(
        title="合并结果里不得有冲突标记",
        expected_result=(
            "backend/gone.py 不得有冲突标记（<<<<<<<），"
            "且 backend/x.py 的 sha256 必须等于 "
            + _digest_of(tree / "backend" / "x.py")
        ),
        covers_paths=["backend/gone.py"],
    )
    assert convert_vp_to_repo_check(vp, project_root=tree) is None


def test_directory_scope_expands_into_files(tree: Path) -> None:
    """A directory in ``covers_paths`` expands into the files under it."""
    (tree / "backend" / "sub").mkdir()
    (tree / "backend" / "sub" / "y.py").write_text("x = 1\n", encoding="utf-8")
    vp = _vp(
        title="合并结果里不得有冲突标记",
        expected_result=(
            "backend 目录下的文件不得有冲突标记（<<<<<<<），"
            "且 backend/x.py 的 sha256 必须等于 "
            + _digest_of(tree / "backend" / "x.py")
        ),
        covers_paths=["backend"],
    )
    converted = convert_vp_to_repo_check(vp, project_root=tree)
    assert converted is not None
    conflict = next(
        check for check in converted["checks"]
        if check["kind"] == "no_conflict_markers"
    )
    assert "backend/x.py" in conflict["paths"]
    assert "backend/sub/y.py" in conflict["paths"]


# ---------------------------------------------------------------------------
# sha256_pin_equals
# ---------------------------------------------------------------------------


def test_sha256_pin_converts(tree: Path) -> None:
    digest = _digest_of(tree / "backend" / "x.py")
    vp = _vp(
        title="钉住的文件指纹没有变",
        expected_result=(
            "backend/x.py 的 sha256 必须等于 " + digest
            + "，且 backend/x.py 不得有冲突标记（<<<<<<<）"
        ),
        covers_paths=["backend/x.py"],
    )
    converted = convert_vp_to_repo_check(vp, project_root=tree)
    assert converted is not None
    pin = next(
        check for check in converted["checks"]
        if check["kind"] == "sha256_pin_equals"
    )
    assert pin == {
        "kind": "sha256_pin_equals",
        "path": "backend/x.py",
        "sha256": digest,
    }


def test_sha256_without_a_path_is_refused(tree: Path) -> None:
    """A digest that belongs to no file says nothing about which file."""
    digest = "a" * 64
    vp = _vp(
        title="钉住的文件指纹没有变",
        expected_result=(
            "本次冻结基线的 sha256 是 " + digest
            + "，且 backend/x.py 不得有冲突标记（<<<<<<<）"
        ),
        covers_paths=["backend/x.py"],
    )
    assert convert_vp_to_repo_check(vp, project_root=tree) is None


# ---------------------------------------------------------------------------
# line_anchor_exists
# ---------------------------------------------------------------------------


def test_line_anchor_converts(tree: Path) -> None:
    vp = _vp(
        title="锚点还在",
        expected_result=(
            "`_symbol`（backend/x.py:1）这一行仍然存在，"
            "且 backend/x.py 的 sha256 必须等于 "
            + _digest_of(tree / "backend" / "x.py")
        ),
        covers_paths=["backend/x.py"],
    )
    converted = convert_vp_to_repo_check(vp, project_root=tree)
    assert converted is not None
    anchor = next(
        check for check in converted["checks"]
        if check["kind"] == "line_anchor_exists"
    )
    assert anchor == {
        "kind": "line_anchor_exists",
        "path": "backend/x.py",
        "line": 1,
        "contains": "_symbol",
    }


def test_line_anchor_without_a_needle_is_refused(tree: Path) -> None:
    """An anchor that states no content is not a check — the runner would
    reject an empty ``contains`` (it matches every line)."""
    vp = _vp(
        title="锚点还在",
        expected_result=(
            "backend/x.py:1 这一行仍然存在，"
            "且 backend/x.py 的 sha256 必须等于 "
            + _digest_of(tree / "backend" / "x.py")
        ),
        covers_paths=["backend/x.py"],
    )
    assert convert_vp_to_repo_check(vp, project_root=tree) is None
    for check in extract_mechanical_checks(vp, project_root=tree):
        assert check.get("contains") != ""


def test_line_anchor_does_not_borrow_a_nearby_word(tree: Path) -> None:
    """A word that merely sits near the anchor is not what the line holds."""
    vp = _vp(
        title="锚点还在",
        expected_result=(
            "backend/x.py:1 这一行返回的是 `pid` 这个值，"
            "且 backend/x.py 的 sha256 必须等于 "
            + _digest_of(tree / "backend" / "x.py")
        ),
        covers_paths=["backend/x.py"],
    )
    assert convert_vp_to_repo_check(vp, project_root=tree) is None


def test_a_second_unextractable_anchor_is_not_dropped(tree: Path) -> None:
    """One good anchor does not excuse a second one that cannot be read.

    The converted ``repo_check`` would carry the first anchor and quietly
    drop the second — the criterion's half would never be checked, and
    the verdict would still be PASSED.
    """
    vp = _vp(
        title="锚点还在",
        expected_result=(
            "`_symbol`（backend/x.py:1）仍然存在，"
            "而 backend/x.py:2 这一行不写明它应当包含什么，"
            "且 backend/x.py 的 sha256 必须等于 "
            + _digest_of(tree / "backend" / "x.py")
        ),
        covers_paths=["backend/x.py"],
    )
    outcome = describe_conversion(vp, project_root=tree)
    assert outcome.converted is False
    assert convert_vp_to_repo_check(vp, project_root=tree) is None
    # The good anchor is still extractable for the mixed channel.
    anchors = [
        check for check in extract_mechanical_checks(vp, project_root=tree)
        if check["kind"] == "line_anchor_exists"
    ]
    assert len(anchors) == 1
    assert anchors[0]["contains"] == "_symbol"


# ---------------------------------------------------------------------------
# ledger_union
# ---------------------------------------------------------------------------


def test_ledger_converts(tree: Path) -> None:
    vp = _vp(
        title="台账收了这一轮的两条",
        expected_result=(
            "台账 docs/verification_ledger.md 必须包含 VP-031 与 VP-032，"
            "且 backend/x.py 不得有冲突标记（<<<<<<<）"
        ),
        covers_paths=["backend/x.py"],
    )
    converted = convert_vp_to_repo_check(vp, project_root=tree)
    assert converted is not None
    ledger = next(
        check for check in converted["checks"]
        if check["kind"] == "ledger_union"
    )
    assert ledger == {
        "kind": "ledger_union",
        "path": "docs/verification_ledger.md",
        "entries": ["VP-031", "VP-032"],
    }


def test_ledger_as_a_topic_is_not_a_claim(tree: Path) -> None:
    """Mentioning a ledger is not claiming what it holds."""
    vp = _vp(
        title="租约与运行时账本一致",
        expected_result=(
            "服务身份与租约（managed_services.json / 运行时账本）不一致时，"
            "事件显式标记未确认，backend/x.py 不得有冲突标记（<<<<<<<）"
        ),
        covers_paths=["backend/x.py"],
    )
    assert convert_vp_to_repo_check(vp, project_root=tree) is None


# ---------------------------------------------------------------------------
# merge_keeps_both_sides
# ---------------------------------------------------------------------------


def test_merge_keeps_both_sides_converts(tree: Path) -> None:
    vp = _vp(
        title="合并保留两侧",
        expected_result=(
            "base=1111111111111111111111111111111111111111 "
            "ours=2222222222222222222222222222222222222222 "
            "theirs=3333333333333333333333333333333333333333，"
            "backend/x.py 不得有冲突标记（<<<<<<<）"
        ),
        covers_paths=["backend/x.py"],
    )
    converted = convert_vp_to_repo_check(vp, project_root=tree)
    assert converted is not None
    merge = next(
        check for check in converted["checks"]
        if check["kind"] == "merge_keeps_both_sides"
    )
    assert merge["base"].startswith("1111")
    assert merge["ours"].startswith("2222")
    assert merge["theirs"].startswith("3333")
    assert merge["paths"] == ["backend/x.py"]


def test_merge_without_three_revisions_is_refused(tree: Path) -> None:
    """Two revisions are not enough — the third one must not be guessed."""
    vp = _vp(
        title="合并保留两侧",
        expected_result=(
            "base=1111111111111111111111111111111111111111 "
            "ours=2222222222222222222222222222222222222222，"
            "backend/x.py 不得有冲突标记（<<<<<<<）"
        ),
        covers_paths=["backend/x.py"],
    )
    assert convert_vp_to_repo_check(vp, project_root=tree) is None


# ---------------------------------------------------------------------------
# the conversion as a whole
# ---------------------------------------------------------------------------


def test_converted_point_keeps_its_other_fields(tree: Path) -> None:
    vp = _vp(
        title="钉住的文件指纹没有变",
        expected_result=(
            "backend/x.py 的 sha256 必须等于 "
            + _digest_of(tree / "backend" / "x.py")
            + "，且 backend/x.py 不得有冲突标记（<<<<<<<）"
        ),
        covers_paths=["backend/x.py"],
        priority="high",
        timeout_seconds=3600,
    )
    converted = convert_vp_to_repo_check(vp, project_root=tree)
    assert converted is not None
    assert converted["id"] == vp["id"]
    assert converted["title"] == vp["title"]
    assert converted["priority"] == "high"
    assert converted["timeout_seconds"] == 3600
    assert CONVERSION_NOTES_FIELD in converted


def test_criterion_that_is_not_mechanical_is_refused(tree: Path) -> None:
    """An ordinary code-review criterion is not a repo_check."""
    vp = _vp(
        title="错误信息是否可读",
        expected_result="解析失败时给出的错误信息指出具体的行号",
        covers_paths=["backend/x.py"],
    )
    assert convert_vp_to_repo_check(vp, project_root=tree) is None


def test_a_family_without_a_check_is_not_dropped(tree: Path) -> None:
    """A criterion whose mechanical half cannot be expressed is not converted.

    Converting it would produce a ``repo_check`` that PASSES while the
    criterion's other half is never checked — the failure mode this whole
    rework exists to remove.
    """
    vp = _vp(
        title="合并保留两侧",
        expected_result=(
            "合并结果里两侧的改动都保留，"
            "backend/x.py 不得有冲突标记（<<<<<<<）"
        ),
        covers_paths=["backend/x.py"],
    )
    outcome = describe_conversion(vp, project_root=tree)
    assert outcome.converted is False
    assert convert_vp_to_repo_check(vp, project_root=tree) is None
    # The mechanical part is still extractable for the mixed channel.
    kinds = {
        check["kind"] for check in extract_mechanical_checks(vp, project_root=tree)
    }
    assert "no_conflict_markers" in kinds


def test_converted_checks_are_accepted_by_the_runner(tree: Path) -> None:
    """Every converted declaration passes the runner's own validator."""
    digest = _digest_of(tree / "backend" / "x.py")
    criteria = [
        "backend/x.py 不得有冲突标记（<<<<<<<），"
        "且 backend/x.py 的 sha256 必须等于 " + digest,
        "行号锚点 `_symbol`（backend/x.py:1）仍然存在，"
        "且 backend/x.py 的 sha256 必须等于 " + digest,
        "台账 docs/verification_ledger.md 必须包含 VP-031 与 VP-032，"
        "且 backend/x.py 不得有冲突标记（<<<<<<<）",
        "base=1111111111111111111111111111111111111111 "
        "ours=2222222222222222222222222222222222222222 "
        "theirs=3333333333333333333333333333333333333333，"
        "backend/x.py 不得有冲突标记（<<<<<<<）",
    ]
    for text in criteria:
        vp = _vp(expected_result=text, covers_paths=["backend/x.py"])
        converted = convert_vp_to_repo_check(vp, project_root=tree)
        assert converted is not None, text
        assert validate_vp(converted) == [], text


def test_converted_checks_run_against_a_real_tree(tree: Path) -> None:
    """The converted declaration is executed by the runner, not just shaped."""
    digest = _digest_of(tree / "backend" / "x.py")
    vp = _vp(
        expected_result=(
            "backend/x.py 不得有冲突标记（<<<<<<<），"
            "且 backend/x.py 的 sha256 必须等于 " + digest
        ),
        covers_paths=["backend/x.py"],
    )
    converted = convert_vp_to_repo_check(vp, project_root=tree)
    assert converted is not None
    result = run_repo_check_verification(converted, project_dir=tree)
    assert result.status == STATUS_PASSED, result.reasons


def test_converted_check_fails_when_the_tree_drifted(tree: Path) -> None:
    """A mechanical check that always passes decides nothing."""
    digest = _digest_of(tree / "backend" / "x.py")
    vp = _vp(
        expected_result=(
            "backend/x.py 不得有冲突标记（<<<<<<<），"
            "且 backend/x.py 的 sha256 必须等于 " + digest
        ),
        covers_paths=["backend/x.py"],
    )
    converted = convert_vp_to_repo_check(vp, project_root=tree)
    assert converted is not None
    (tree / "backend" / "x.py").write_text("def _symbol():\n    return 2\n",
                                           encoding="utf-8")
    result = run_repo_check_verification(converted, project_dir=tree)
    assert result.status == STATUS_FAILED


# ---------------------------------------------------------------------------
# the dry-run report
# ---------------------------------------------------------------------------


def _write_plan(plans_root: Path, plan_id: str, points) -> Path:
    plan_dir = plans_root / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    path = plan_dir / "verification_plan.json"
    path.write_text(
        json.dumps({"verification_points": points}, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def test_report_counts_a_small_sample(tmp_path: Path, tree: Path) -> None:
    """The dry-run counting function answers the right numbers."""
    module = _load_report_module()
    plans_root = tmp_path / "plans"
    digest = _digest_of(tree / "backend" / "x.py")
    convertible = _vp(
        id="VP-001",
        expected_result=(
            "backend/x.py 不得有冲突标记（<<<<<<<），"
            "且 backend/x.py 的 sha256 必须等于 " + digest
        ),
        covers_paths=["backend/x.py"],
    )
    flagged_but_not_convertible = _vp(
        id="VP-002",
        expected_result=(
            "合并结果里两侧的改动都保留，"
            "backend/x.py 不得有冲突标记（<<<<<<<）"
        ),
        covers_paths=["backend/x.py"],
    )
    ordinary = _vp(
        id="VP-003",
        expected_result="解析失败时给出的错误信息指出具体的行号",
    )
    api_point = {
        "id": "VP-004",
        "verification_method": "api_test",
        "expected_result": "无关",
    }
    _write_plan(plans_root, "plan-a", [convertible, flagged_but_not_convertible,
                                        ordinary, api_point])
    _write_plan(plans_root, "plan-b", [ordinary])

    report = module.summarise(plans_root, project_root=tree)
    assert report.total_code_review == 4
    assert report.flagged == 2
    assert report.converted == 1
    assert report.unconverted == 1
    assert report.expressible_half == 1
    assert report.converted_by_kind["sha256_pin_equals"] == 1
    assert report.converted_by_kind["no_conflict_markers"] == 1
    assert report.plans_without_flagged == 1


def test_report_does_not_write_to_the_plans(tmp_path: Path, tree: Path) -> None:
    """The dry run is read-only: the plans come out byte-identical."""
    module = _load_report_module()
    plans_root = tmp_path / "plans"
    digest = _digest_of(tree / "backend" / "x.py")
    path = _write_plan(plans_root, "plan-a", [_vp(
        expected_result=(
            "backend/x.py 不得有冲突标记（<<<<<<<），"
            "且 backend/x.py 的 sha256 必须等于 " + digest
        ),
        covers_paths=["backend/x.py"],
    )])
    before = path.read_bytes()
    module.summarise(plans_root, project_root=tree)
    assert path.read_bytes() == before
