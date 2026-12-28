"""失败历史里的失败性质 —— 分诊要区分的是"性质漂移"，不是"又失败了"。

背景
====

``verification/failure_history.py`` 记录的是**事实**：哪个 VP、哪一轮、
实际结果是什么、证据是什么。它回答的是"又失败了"，不回答"怎么失败的"。

分诊要的恰恰是后者。同一个 VP 连着三轮失败，可能是第三轮才第一次变成
``criterion_defect``（判据本身有问题，repair 再修一万次也没用），也可能
一直是 ``deliverable_defect``（产物确实错了，repair 值得再试）。这两种
情况在旧的历史记录里长得一模一样 —— 都是"VP-007 第 4 轮失败"。分诊因此
读不出性质漂移，只能按"又失败了"处理。

本文件钉住的行为：

* 每条失败记录携带 ``failure_class`` 与 ``failure_class_source``；
* 缺字段 → 写 ``deliverable_defect`` 与 ``defaulted``（保守的那一档：
  它计数、它会被重做、它是人该看到的那一档）；
* 旧的历史文件（没有这两个键）读回来不崩，且按 ``deliverable_defect``
  解读 —— 老记录不许被当成"不是失败"。

不改变既有键（``round`` / ``actual_result`` / ``evidence`` / ``repair_*``）
与截断规则（``MAX_ENTRIES_PER_VP`` / ``MAX_HISTORY_TEXT_CHARS``）。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import pytest


# Ensure backend/ is on sys.path so ``import verification`` works
# regardless of the test runner's entry point.
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


def _fh():
    """The module under test.

    Imported inside the test bodies on purpose: a module that does not
    exist (or does not export the contract) then shows up as a test
    FAILURE carrying the real reason, instead of a collection ERROR
    that hides which contract broke.
    """
    try:
        from verification import failure_history
    except ImportError as exc:  # pragma: no cover — the RED phase
        pytest.fail(f"verification.failure_history is not importable: {exc}")
    return failure_history


# ---------------------------------------------------------------------------
# the contract
# ---------------------------------------------------------------------------

def test_records_failure_class():
    """写入并读回：分类与来源跟着这一轮失败落盘，读回来还在。

    The list form is the shape the verdict records arrive in
    (``{"id": ..., "failure_class": ..., "failure_class_source": ...}``).
    """
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=4,
        failures=[{
            "id": "VP-007",
            "failure_class": "criterion_defect",
            "failure_class_source": "llm",
        }],
    )

    assert history["VP-007"][-1]["failure_class"] == "criterion_defect"
    assert history["VP-007"][-1]["failure_class_source"] == "llm"

    # 读回：落盘再读出来，两个键都还在。
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        fh.save(plan_dir, history)
        reloaded = fh.load(plan_dir)
    assert reloaded["VP-007"][-1]["failure_class"] == "criterion_defect"
    assert reloaded["VP-007"][-1]["failure_class_source"] == "llm"


def test_legacy_record_defaults():
    """旧记录按 deliverable_defect 读：缺字段的老历史不崩，也不被当成"不是失败"。

    A history file written before the class existed carries no
    ``failure_class`` / ``failure_class_source`` at all. Reading it must
    not raise, and the record must read as ``deliverable_defect`` — the
    class that counts, so a legacy history is triaged as conservatively
    as a fresh one.
    """
    fh = _fh()
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        # A legacy file, written by hand: no class, no source.
        (plan_dir / fh.HISTORY_FILENAME).write_text(
            json.dumps({
                "version": 1,
                "plan_id": plan_dir.name,
                "vp_history": {
                    "VP-007": [{
                        "round": 2,
                        "actual_result": "124 failed",
                        "evidence": "pytest tail",
                    }],
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        history = fh.load(plan_dir)      # must not raise
        entry = history["VP-007"][-1]

    assert "failure_class" not in entry
    assert "failure_class_source" not in entry
    assert fh.failure_class_of(entry) == "deliverable_defect"
    assert fh.failure_class_source_of(entry) == "defaulted"


# ---------------------------------------------------------------------------
# 缺字段 → 保守的那一档
# ---------------------------------------------------------------------------

def test_missing_class_defaults_to_deliverable_defect():
    """调用方没给分类 → 写 deliverable_defect / defaulted。"""
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=1,
        failures=[{"id": "VP-001"}],
    )
    entry = history["VP-001"][-1]
    assert entry["failure_class"] == "deliverable_defect"
    assert entry["failure_class_source"] == "defaulted"


def test_missing_class_in_dict_form_defaults_too():
    """dict 形式（orchestrator 一直用的那个）同样吃默认值。"""
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        {"VP-002": {"actual_result": "boom", "evidence": "log"}},
        2,
    )
    entry = history["VP-002"][-1]
    assert entry["failure_class"] == "deliverable_defect"
    assert entry["failure_class_source"] == "defaulted"


def test_unknown_class_reads_as_deliverable_defect():
    """词汇表之外的分类不留在历史里 —— 分诊只认那四类。"""
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=1,
        failures=[{"id": "VP-003", "failure_class": "cosmic_rays"}],
    )
    assert history["VP-003"][-1]["failure_class"] == "deliverable_defect"


# ---------------------------------------------------------------------------
# 不改变既有键与截断规则
# ---------------------------------------------------------------------------

def test_existing_keys_and_truncation_are_unchanged():
    """既有键一个不少，截断规则一条没动。"""
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        {"VP-023": {
            "actual_result": "boom",
            "evidence": "log",
            "repair_task_id": "repair-r3-01",
            "repair_test_command": "pytest tests/ -v",
            "repair_status": "failed",
            "repair_failure_reason": "still red",
        }},
        3,
    )
    entry = history["VP-023"][-1]
    assert entry["round"] == 3
    assert entry["actual_result"] == "boom"
    assert entry["evidence"] == "log"
    assert entry["repair_task_id"] == "repair-r3-01"
    assert entry["repair_test_command"] == "pytest tests/ -v"
    assert entry["repair_status"] == "failed"
    assert entry["repair_failure_reason"] == "still red"

    # 每 VP 最多留 MAX_ENTRIES_PER_VP 条 —— 加了分类也不变。
    for round_number in range(1, fh.MAX_ENTRIES_PER_VP + 3):
        fh.merge_round(
            history,
            {"VP-023": {"actual_result": "x", "evidence": "y"}},
            round_number,
        )
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        fh.save(plan_dir, history)
        stored = fh.load(plan_dir)["VP-023"]
    assert len(stored) == fh.MAX_ENTRIES_PER_VP


def test_same_round_replaces_the_entry_and_keeps_the_class():
    """同轮重跑覆盖旧记录：分类也跟着换成新的那一版。"""
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=2,
        failures=[{
            "id": "VP-004",
            "failure_class": "deliverable_defect",
            "failure_class_source": "llm",
        }],
    )
    fh.merge_round(
        history,
        round_number=2,
        failures=[{
            "id": "VP-004",
            "failure_class": "criterion_defect",
            "failure_class_source": "llm",
        }],
    )
    assert len(history["VP-004"]) == 1
    assert history["VP-004"][-1]["failure_class"] == "criterion_defect"


# ---------------------------------------------------------------------------
# 字面量不许漂移
# ---------------------------------------------------------------------------

def test_default_literals_match_the_triage_vocabulary():
    """历史里的默认值必须和分诊模块说的是同一件事。"""
    fh = _fh()
    from verification import failure_triage

    assert fh.DEFAULT_FAILURE_CLASS == failure_triage.DELIVERABLE_DEFECT
    assert fh.DEFAULT_FAILURE_CLASS_SOURCE == failure_triage.SOURCE_DEFAULTED
    assert fh.DEFAULT_FAILURE_CLASS == "deliverable_defect"
    assert fh.DEFAULT_FAILURE_CLASS_SOURCE == "defaulted"


# ---------------------------------------------------------------------------
# attempt 级错误字段（2026-12-29）
# ---------------------------------------------------------------------------
#
# 三个新字段：``failure_error_class``（受控词汇）、``failure_error_excerpt``
# （错误原文，先脱敏再截断）、``failure_error_source``（采集来源）。
#
# 下面这几组用例钉住的是**不许发生的事**：
#
# * 旧记录读回来一个样（``classify_failure`` 逐项相等）；
# * 旧记录跑完 ``_settle_record`` 键集合不变（不许给旧记录补键）；
# * 规则优先级不变（自带 class > 判据缺陷 > 分派取消 > transport > 默认）；
# * 历史 defaulted 不被批量改判（206 条 defaulted 不是 123 条 repair，
#   两者从来不是 1:1）；
# * 落盘的 excerpt 里没有凭据，长度不超上限。

#: 旧记录（没有新字段）在 ``classify_failure`` 下的**基线输出**。
#:
#: 这是差分基线：新增的 transport 规则一旦动了其中任何一项，这条用例
#: 就转红。基线是照着改动前的行为逐条写下来的，不是照着新代码写的。
_LEGACY_BASELINE = [
    (
        {"round": 1, "actual_result": "boom", "evidence": "log"},
        ("deliverable_defect", "defaulted"),
    ),
    (
        {
            "round": 1,
            "actual_result": "boom",
            "evidence": "log",
            "failure_class": "criterion_defect",
            "failure_class_source": "llm",
        },
        ("criterion_defect", "llm"),
    ),
    (
        {
            "round": 2,
            "actual_result": "verification cancelled",
            "evidence": "dispatch was in flight",
        },
        ("infra", "deterministic"),
    ),
    (
        {
            "round": 3,
            "actual_result": "boom",
            "evidence": "log",
            "failure_class": "cosmic_rays",
        },
        ("deliverable_defect", "defaulted"),
    ),
    (
        {
            "round": 4,
            "actual_result": "boom",
            "evidence": "log",
            "failure_class": "deliverable_defect",
            "failure_class_source": "defaulted",
        },
        ("deliverable_defect", "defaulted"),
    ),
]


@pytest.mark.parametrize("entry,expected", _LEGACY_BASELINE)
def test_legacy_records_classify_exactly_as_before(entry, expected):
    """旧 v1 记录读回来，分类逐项与改动前相等。

    旧记录没有 attempt 级字段，所以新规则对它们**没有**发言权 ——
    除非新规则去读一个它不读的东西。
    """
    fh = _fh()
    assert fh.classify_failure(entry, defined_vp_ids={"VP-001"}) == expected


@pytest.mark.parametrize("entry,expected", _LEGACY_BASELINE)
def test_settle_record_does_not_add_keys_to_a_legacy_record(entry, expected):
    """旧记录跑完 ``_settle_record``，**新键**一个都不许补。

    既有契约允许补的只有分类那两个 —— 规则命中时它本来就补（改动前
    也是这样：一条没写分类的记录被规则判成 ``infra``，分类是要写上去
    的）。新字段不在那个允许名单里：补上去的话，"这条记录没被观测过"
    就变成了"这条记录被观测过，什么也没撞上"。
    """
    fh = _fh()
    row = dict(entry)
    before = set(row)
    fh._settle_record(row, "VP-001", {"VP-001"})
    added = set(row) - before
    assert not added & {
        "failure_error_class",
        "failure_error_excerpt",
        "failure_error_source",
    }
    # 既有契约允许补的，就只有分类与对账那几个（改动前也是这些）。
    assert added <= {
        "failure_class",
        "failure_class_source",
        "superseded_by",
        "superseded_reason",
    }
    # 分类照旧。
    assert fh.classify_failure(row, defined_vp_ids={"VP-001"}) == expected


@pytest.mark.parametrize("entry", [
    # 什么都没有、规则也没意见的旧记录。
    {"round": 1, "actual_result": "boom", "evidence": "log"},
    # 已经挣到了分类的旧记录（triage 判过的）。
    {
        "round": 1,
        "actual_result": "boom",
        "evidence": "log",
        "failure_class": "criterion_defect",
        "failure_class_source": "llm",
    },
    # 分类是默认的那一档、规则也没意见的旧记录。
    {
        "round": 4,
        "actual_result": "boom",
        "evidence": "log",
        "failure_class": "deliverable_defect",
        "failure_class_source": "defaulted",
    },
])
def test_settle_record_leaves_an_unjudged_legacy_record_alone(entry):
    """规则没意见的旧记录：一个键都不动。

    这条比上面那条更严 —— 规则没命中时，``_settle_record`` 连
    ``failure_class`` 都不该写。
    """
    fh = _fh()
    row = dict(entry)
    before = set(row)
    fh._settle_record(row, "VP-001", {"VP-001"})
    assert set(row) == before


def test_a_legacy_history_file_is_not_rewritten_with_new_keys():
    """旧历史文件读回来 → 落盘 → 旧记录仍然是旧记录。

    新字段是**向后兼容的扩写**：旧文件按缺字段读，落盘时也不给它补上
    新键 —— 补上的话，"这条记录没被观测过" 就变成了"这条记录被观测过，
    什么也没撞上"。
    """
    fh = _fh()
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / fh.HISTORY_FILENAME).write_text(
            json.dumps({
                "version": 1,
                "plan_id": plan_dir.name,
                "vp_history": {
                    "VP-007": [{
                        "round": 2,
                        "actual_result": "124 failed",
                        "evidence": "pytest tail",
                    }],
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        history = fh.load(plan_dir)
        fh.save(plan_dir, history)
        stored = fh.load(plan_dir)["VP-007"][-1]

    assert "failure_error_class" not in stored
    assert "failure_error_excerpt" not in stored
    assert "failure_error_source" not in stored


# ---------------------------------------------------------------------------
# 优先级矩阵
# ---------------------------------------------------------------------------
#
# 顺序是：自带 class > 规则（判据缺陷 > 分派取消 > transport）> 默认。
#
# 其中"分派取消"与"transport"两条规则的结论都是 ``infra``，所以它们
# 之间的先后在**结果**上看不出来 —— 这不意味着顺序是随意的：规则序列
# 是"持久事实优先、attempt 属性其次"，两条规则读的是不同的东西。

_PRIORITY_MATRIX = [
    # 自带 class 高于**所有**规则：既高于判据缺陷，也高于 transport。
    (
        {
            "id": "VP-404",
            "failure_class": "deliverable_defect",
            "failure_class_source": "llm",
            "failure_error_class": "transport",
        },
        ("deliverable_defect", "llm"),
    ),
    # 判据缺陷（计划没定义这个点）高于 transport。
    (
        {"id": "VP-404", "failure_error_class": "transport"},
        ("criterion_defect", "deterministic"),
    ),
    # 分派在飞行中被取消 → infra（结论与 transport 相同，但走的是前一条规则）。
    (
        {
            "actual_result": "verification cancelled",
            "evidence": "dispatch was in flight",
            "failure_error_class": "transport",
        },
        ("infra", "deterministic"),
    ),
    # transport 规则本身。
    (
        {"id": "VP-001", "failure_error_class": "transport"},
        ("infra", "deterministic"),
    ),
    # 规则只认 transport：timeout 不是 transport。
    (
        {"id": "VP-001", "failure_error_class": "timeout"},
        ("deliverable_defect", "defaulted"),
    ),
    # 词表外的类别按**缺字段**处理，不臆造。
    (
        {"id": "VP-001", "failure_error_class": "cosmic_rays"},
        ("deliverable_defect", "defaulted"),
    ),
    # 什么都没有 → 默认那一档。
    (
        {"id": "VP-001", "actual_result": "boom", "evidence": "log"},
        ("deliverable_defect", "defaulted"),
    ),
]


@pytest.mark.parametrize("entry,expected", _PRIORITY_MATRIX)
def test_priority_matrix(entry, expected):
    """优先级矩阵：自带 class > 判据缺陷 > 分派取消 > transport > 默认。"""
    fh = _fh()
    assert fh.classify_failure(entry, defined_vp_ids={"VP-001"}) == expected


def test_the_transport_rule_is_deterministic():
    """同一输入重复调用，结论一致。

    规则不读时钟、不读顺序、不读随机数 —— 它读的是一个字段。
    """
    fh = _fh()
    entry = {
        "id": "VP-001",
        "failure_error_class": "transport",
        "failure_error_excerpt": "connection refused",
    }
    first = fh.classify_failure(entry, defined_vp_ids={"VP-001"})
    second = fh.classify_failure(entry, defined_vp_ids={"VP-001"})
    assert first == second == ("infra", "deterministic")


def test_the_excerpt_does_not_decide_the_class():
    """规则只认 ``failure_error_class`` —— excerpt 怎么改都不改判。

    excerpt 是上游写的散文；规则去匹配散文，就等于让上游改一次措辞
    就把结论翻一次。
    """
    fh = _fh()
    for excerpt in (
        "connection refused",
        "totally different prose",
        "no error at all",
        "",
    ):
        entry = {
            "id": "VP-001",
            "failure_error_class": "transport",
            "failure_error_excerpt": excerpt,
        }
        assert fh.classify_failure(
            entry, defined_vp_ids={"VP-001"}
        ) == ("infra", "deterministic")

    # 只有 excerpt、一个类别都没有 → 什么都不触发。
    entry = {"id": "VP-001", "failure_error_excerpt": "connection refused"}
    assert fh.classify_failure(
        entry, defined_vp_ids={"VP-001"}
    ) == ("deliverable_defect", "defaulted")


def test_the_error_class_is_normalised_before_it_is_matched():
    """大小写与空白归一化后再比较；归一化不了的值按缺字段处理。"""
    fh = _fh()
    for spelling in ("transport", "Transport", "  TRANSPORT  ", "TRANSPORT"):
        entry = {"id": "VP-001", "failure_error_class": spelling}
        assert fh.classify_failure(
            entry, defined_vp_ids={"VP-001"}
        ) == ("infra", "deterministic")
    assert fh._normalize_failure_error_class("  API Error ") == "api_error"
    assert fh._normalize_failure_error_class("cosmic_rays") is None
    assert fh._normalize_failure_error_class(None) is None


# ---------------------------------------------------------------------------
# 三个新字段跟着记录落盘
# ---------------------------------------------------------------------------

def test_merge_round_carries_the_error_fields():
    """失败条目带的三个字段跟着记录落盘，读回来还在。"""
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=3,
        failures=[{
            "id": "VP-007",
            "failure_class": "deliverable_defect",
            "failure_class_source": "llm",
            "failure_error_class": "api_error",
            "failure_error_excerpt": "500 Internal Server Error",
            "failure_error_source": "executor_attempt",
        }],
    )

    entry = history["VP-007"][-1]
    assert entry["failure_error_class"] == "api_error"
    assert entry["failure_error_excerpt"] == "500 Internal Server Error"
    assert entry["failure_error_source"] == "executor_attempt"

    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        fh.save(plan_dir, history)
        reloaded = fh.load(plan_dir)["VP-007"][-1]
    assert reloaded["failure_error_class"] == "api_error"
    assert reloaded["failure_error_excerpt"] == "500 Internal Server Error"
    assert reloaded["failure_error_source"] == "executor_attempt"


def test_merge_round_writes_no_error_fields_when_the_caller_has_none():
    """调用方没有的字段，记录里就**没有**这个键。

    缺字段是"没人观测过"；写一个空串就是"观测过，什么也没撞上"。
    """
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=1,
        failures=[{"id": "VP-001", "actual_result": "boom"}],
    )
    entry = history["VP-001"][-1]
    assert "failure_error_class" not in entry
    assert "failure_error_excerpt" not in entry
    assert "failure_error_source" not in entry


def test_a_superseded_verdict_keeps_the_error_fields():
    """被覆盖的裁决带着 attempt 级字段走 —— 它们描述的是那次失败本身。"""
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=2,
        failures=[{
            "id": "VP-007",
            "actual_result": "first",
            "evidence": "first log",
            "failure_error_class": "transport",
            "failure_error_excerpt": "connection refused",
            "failure_error_source": "executor_attempt",
        }],
    )
    fh.merge_round(
        history,
        round_number=2,
        failures=[{
            "id": "VP-007",
            "actual_result": "second",
            "evidence": "second log",
            "failure_error_class": "timeout",
            "failure_error_excerpt": "timed out",
            "failure_error_source": "executor_attempt",
        }],
    )
    entry = history["VP-007"][-1]
    assert entry["failure_error_class"] == "timeout"
    superseded = entry["superseded_verdict"]
    assert superseded["failure_error_class"] == "transport"
    assert superseded["failure_error_excerpt"] == "connection refused"
    assert superseded["failure_error_source"] == "executor_attempt"


# ---------------------------------------------------------------------------
# 截断与脱敏
# ---------------------------------------------------------------------------

def test_a_long_excerpt_is_truncated_to_the_cap_with_a_marker():
    """超长的 excerpt 被截到上限，并声明截断了。"""
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=1,
        failures=[{
            "id": "VP-001",
            "failure_error_class": "api_error",
            "failure_error_excerpt": "x" * (fh.FAILURE_ERROR_EXCERPT_MAX_CHARS * 3),
            "failure_error_source": "executor_attempt",
        }],
    )
    entry = history["VP-001"][-1]
    excerpt = entry["failure_error_excerpt"]
    assert len(excerpt) <= fh.FAILURE_ERROR_EXCERPT_MAX_CHARS
    assert excerpt.endswith(fh.FAILURE_ERROR_EXCERPT_TRUNCATION_MARKER)

    # 落盘的那一份也在上限之内（save 是写入喉口）。
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        fh.save(plan_dir, history)
        stored = fh.load(plan_dir)["VP-001"][-1]["failure_error_excerpt"]
    assert len(stored) <= fh.FAILURE_ERROR_EXCERPT_MAX_CHARS
    assert stored.endswith(fh.FAILURE_ERROR_EXCERPT_TRUNCATION_MARKER)


def test_credentials_are_redacted_before_the_excerpt_lands():
    """落盘的 excerpt 里没有凭据原文，有脱敏标记，普通文本留得住。

    脱敏在**落盘**这一侧发生：调用方给的原文可以是带凭据的，落到
    文件里的那份不行。
    """
    fh = _fh()
    api_key = "sk-" + "A" * 24
    bearer_value = "b" * 32
    token_value = "c" * 20
    excerpt = (
        f"request failed: Authorization: Bearer {bearer_value}; "
        f"access_token={token_value}; key {api_key}; "
        f"connection refused by the service"
    )
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=1,
        failures=[{
            "id": "VP-001",
            "failure_error_class": "api_error",
            "failure_error_excerpt": excerpt,
            "failure_error_source": "executor_attempt",
        }],
    )

    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        fh.save(plan_dir, history)
        raw = (plan_dir / fh.HISTORY_FILENAME).read_text(encoding="utf-8")
        stored = fh.load(plan_dir)["VP-001"][-1]["failure_error_excerpt"]

    for secret in (api_key, bearer_value, token_value):
        assert secret not in raw
        assert secret not in stored
    assert "[redacted]" in stored
    # 普通错误文本留得住 —— 脱敏不是把整段吃掉。
    assert "connection refused by the service" in stored


def test_redaction_happens_before_the_cut():
    """先脱敏再截断：切在凭据中间也不会留下它的头。

    反过来（先切后脱敏）的话，切口会把凭据劈成两半，两半都认不出来
    是凭据，两半也都还在。
    """
    fh = _fh()
    api_key = "sk-" + "S" * 40
    filler = "a" * (fh.FAILURE_ERROR_EXCERPT_MAX_CHARS - 20)
    excerpt = f"{filler} {api_key} " + ("b" * 5000)

    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=1,
        failures=[{
            "id": "VP-001",
            "failure_error_class": "api_error",
            "failure_error_excerpt": excerpt,
            "failure_error_source": "executor_attempt",
        }],
    )
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        fh.save(plan_dir, history)
        raw = (plan_dir / fh.HISTORY_FILENAME).read_text(encoding="utf-8")
        stored = fh.load(plan_dir)["VP-001"][-1]["failure_error_excerpt"]

    assert api_key not in raw
    assert "sk-S" not in stored
    assert len(stored) <= fh.FAILURE_ERROR_EXCERPT_MAX_CHARS


def test_the_write_throat_redacts_even_a_hand_written_record():
    """``save`` 是写入喉口：任何进到记录里的 excerpt 都过脱敏。

    这一条堵的是"绕过 merge_round 直接落盘"的路 —— 手写的历史文件、
    别的模块塞进来的记录。落盘那一侧必须是唯一的一道闸。
    """
    fh = _fh()
    api_key = "sk-" + "Z" * 30
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        fh.save(plan_dir, {
            "VP-001": [{
                "id": "VP-001",
                "round": 1,
                "actual_result": "boom",
                "evidence": "log",
                "failure_error_class": "api_error",
                "failure_error_excerpt": f"boom {api_key}",
                "failure_error_source": "executor_attempt",
            }],
        })
        raw = (plan_dir / fh.HISTORY_FILENAME).read_text(encoding="utf-8")
        stored = fh.load(plan_dir)["VP-001"][-1]["failure_error_excerpt"]

    assert api_key not in raw
    assert api_key not in stored
    assert "[redacted]" in stored


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_empty_and_missing_inputs_do_not_raise(empty):
    """空值/None 不报错，也不写出一个空的类别。"""
    fh = _fh()
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(
        history,
        round_number=1,
        failures=[{
            "id": "VP-001",
            "failure_error_class": empty,
            "failure_error_excerpt": empty,
            "failure_error_source": empty,
        }],
    )
    entry = history["VP-001"][-1]
    assert "failure_error_class" not in entry
    assert "failure_error_excerpt" not in entry
    assert "failure_error_source" not in entry
    assert fh.classify_failure(entry) == ("deliverable_defect", "defaulted")


# ---------------------------------------------------------------------------
# 不批量改写历史
# ---------------------------------------------------------------------------

def test_history_defaulted_records_are_not_rewritten_as_infra():
    """历史里的 defaulted 记录保持 defaulted。

    PRD 复核数据：236 条失败 VP 记录里 defaulted 206 条，hitl 计划的
    179 个任务里 repair 123 个 —— 两者从来不是 1:1。所以"把 defaulted
    改判成 infra"这种做法会把真实缺陷藏起来，而"defaulted 就是待修复"
    这种读法会把两者混为一谈。
    """
    fh = _fh()
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / fh.HISTORY_FILENAME).write_text(
            json.dumps({
                "version": 1,
                "plan_id": plan_dir.name,
                "vp_history": {
                    "VP-001": [{
                        "round": 1,
                        "actual_result": "124 failed",
                        "evidence": "pytest tail",
                        "failure_class": "deliverable_defect",
                        "failure_class_source": "defaulted",
                    }],
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        history = fh.load(plan_dir)
        fh.save(plan_dir, history)
        stored = fh.load(plan_dir)["VP-001"][-1]

    assert stored["failure_class"] == "deliverable_defect"
    assert stored["failure_class_source"] == "defaulted"
    assert fh.classify_failure(stored) == ("deliverable_defect", "defaulted")


def test_the_stats_entry_point_is_read_only():
    """统计复算入口只读：文件一个字节都不动。

    它数的是"历史**说了**什么"，不是"待修复的有几个" —— defaulted
    不是 repair 任务，两者是两个问题。
    """
    fh = _fh()
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        history: Dict[str, List[Dict[str, Any]]] = {}
        fh.merge_round(history, round_number=1, failures=[
            {"id": "VP-001", "actual_result": "boom", "evidence": "log"},
            {
                "id": "VP-002",
                "actual_result": "boom",
                "evidence": "log",
                "failure_error_class": "transport",
            },
        ])
        fh.save(plan_dir, history)
        path = plan_dir / fh.HISTORY_FILENAME
        before = path.read_bytes()
        stats = fh.failure_class_stats(plan_dir)
        after = path.read_bytes()

    assert before == after
    assert stats["records"] == 2
    assert stats["defaulted"] == 1
    assert stats["by_class"]["deliverable_defect"] == 1
    assert stats["by_class"]["infra"] == 1
    # transport 的那条读出来是 infra —— 规则命中了。
    assert stats["attempt_error_records"] == 1


# ---------------------------------------------------------------------------
# 采集点：执行器观测到的东西怎么变成历史里的三个字段
# ---------------------------------------------------------------------------
#
# 上面那些用例直接喂记录；这一组喂**执行器的裁决**，走一遍活路径：
#
#   执行器裁决 → 报告条目（回填）→ orchestrator 抽取 → merge_round
#   → save → verification_failure_history.json
#
# 少一环，这条规则就只是纸上的。

def _backfill(report, execution_results):
    """The report-side backfill, called the way the report path calls it."""
    from verification_agent import Orchestrator
    return Orchestrator._backfill_failure_classes(report, execution_results)


def _orchestrator():
    """An orchestrator with only the failure-history state it needs.

    ``__init__`` wires up DB-backed plan state; this path does not touch
    it. The same trick the existing repair-prompt test uses.
    """
    from verification.orchestrator import VerificationOrchestrator
    orch = VerificationOrchestrator.__new__(VerificationOrchestrator)
    orch._failure_history = {}
    return orch


def test_the_backfill_derives_the_error_facts_from_the_executor():
    """执行器观测到 transport 信号 → 报告条目带上三个字段。"""
    report = {"verification_results": [{"id": "VP-006", "status": "FAILED"}]}
    execs = {
        "execution_results": [{
            "id": "VP-006",
            "status": "FAILED",
            "actual_result": "the request never reached the service",
            "evidence": json.dumps({
                "signal": "connection_refused",
                "error": "URLError: [Errno 61] Connection refused",
            }),
        }],
    }

    out = _backfill(report, execs)
    entry = out["verification_results"][0]

    assert entry["failure_error_class"] == "transport"
    assert "Connection refused" in entry["failure_error_excerpt"]
    assert entry["failure_error_source"] == "executor_attempt"


def test_the_backfill_writes_no_error_facts_for_a_passed_point():
    """通过的验证点永远不写这些字段。

    一个通过的点没有失败可分类；给它写一个 attempt 级类别，等于说
    "它撞上了什么"，而它什么也没撞上。
    """
    report = {"verification_results": [{"id": "VP-006", "status": "PASSED"}]}
    execs = {
        "execution_results": [{
            "id": "VP-006",
            "status": "PASSED",
            "evidence": json.dumps({
                "signal": "connection_refused",
                "error": "URLError: [Errno 61] Connection refused",
            }),
        }],
    }

    out = _backfill(report, execs)
    entry = out["verification_results"][0]

    assert "failure_error_class" not in entry
    assert "failure_error_excerpt" not in entry
    assert "failure_error_source" not in entry


def test_the_backfill_writes_no_error_class_it_cannot_derive():
    """推导不出来就不写 —— 不臆造一个类别。"""
    report = {"verification_results": [{"id": "VP-006", "status": "FAILED"}]}
    execs = {
        "execution_results": [{
            "id": "VP-006",
            "status": "FAILED",
            "actual_result": "expected 200, got 500",
            "evidence": json.dumps({"assertions_failed": ["status is 500"]}),
        }],
    }

    out = _backfill(report, execs)
    entry = out["verification_results"][0]

    assert "failure_error_class" not in entry


def test_the_backfill_redacts_the_excerpt_it_writes():
    """回填写进报告条目的 excerpt 也是脱敏过的。

    这一条堵的是"报告条目上留着一份带凭据的原文"：excerpt 会先落在
    报告条目上，再落进历史文件。脱敏在**两处**生效，用的是同一个实现
    （``verification.failure_history`` 的那个），所以两处不会漂。
    """
    api_key = "sk-" + "K" * 24
    report = {"verification_results": [{"id": "VP-006", "status": "FAILED"}]}
    execs = {
        "execution_results": [{
            "id": "VP-006",
            "status": "FAILED",
            "actual_result": f"request failed with key {api_key}",
            "evidence": json.dumps({
                "signal": "connection_refused",
                "error": f"URLError: refused, key {api_key}",
            }),
        }],
    }

    out = _backfill(report, execs)
    excerpt = out["verification_results"][0]["failure_error_excerpt"]

    assert api_key not in excerpt
    assert "[redacted]" in excerpt


def test_a_class_without_an_excerpt_still_carries_its_source():
    """有类别就有来源 —— 来源说的是"事实从哪观测到的"。

    一个没有来源的类别是一句没人知道来历的话。
    """
    report = {"verification_results": [{"id": "VP-006", "status": "FAILED"}]}
    execs = {
        "execution_results": [{
            "id": "VP-006",
            "status": "FAILED",
            "actual_result": "",
            "evidence": json.dumps({"signal": "connection_refused"}),
        }],
    }

    out = _backfill(report, execs)
    entry = out["verification_results"][0]

    assert entry["failure_error_class"] == "transport"
    assert entry["failure_error_source"] == "executor_attempt"
    assert "failure_error_excerpt" not in entry


def test_the_error_facts_reach_the_history_file_through_the_live_path():
    """活路径：执行器 → 报告 → orchestrator 抽取 → merge_round → 文件。

    这条用例是整件事的接线证明：三个字段要真能落到
    ``verification_failure_history.json`` 里，而且那条记录读出来是
    ``infra``。
    """
    fh = _fh()
    report = {"verification_results": [{
        "id": "VP-006",
        "status": "FAILED",
        "actual_result": "the request never reached the service",
        "evidence": json.dumps({
            "signal": "connection_refused",
            "error": "URLError: [Errno 61] Connection refused",
        }),
    }]}
    execs = {
        "execution_results": [{
            "id": "VP-006",
            "status": "FAILED",
            "actual_result": "the request never reached the service",
            "evidence": json.dumps({
                "signal": "connection_refused",
                "error": "URLError: [Errno 61] Connection refused",
            }),
        }],
    }

    # 1. 报告条目带上三个字段。
    report = _backfill(report, execs)
    entry = report["verification_results"][0]
    assert entry["failure_error_class"] == "transport"

    # 2. orchestrator 把它们透传进历史。
    orch = _orchestrator()
    extracted = orch._extract_failed_vps_with_evidence(report)
    assert extracted["VP-006"]["failure_error_class"] == "transport"
    assert extracted["VP-006"]["failure_error_source"] == "executor_attempt"

    # 3. merge_round → save → 文件。
    history: Dict[str, List[Dict[str, Any]]] = {}
    fh.merge_round(history, extracted, 1)
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        fh.save(plan_dir, history)
        raw = (plan_dir / fh.HISTORY_FILENAME).read_text(encoding="utf-8")
        stored = fh.load(plan_dir)["VP-006"][-1]

    assert "transport" in raw
    assert stored["failure_error_class"] == "transport"
    assert stored["failure_error_source"] == "executor_attempt"
    # 规则命中：这条失败读出来是 infra，不是缺省那一档。
    assert fh.classify_failure(stored) == ("infra", "deterministic")


# ---------------------------------------------------------------------------
# 第二轮修复：F1–F8
# ---------------------------------------------------------------------------
#
# 上一轮的实现过了功能验收，但独立审查在两处判了 FAIL（脱敏的正则在
# 无界输入上是 O(n²)，写入喉口不脱敏嵌套的 superseded_verdict），另有
# 六处 P2。这一组把每一处钉住：
#
#   F1 脱敏必须是**线性**的（≥200KB 的输入 1 秒内完成）；
#   F2 写入喉口必须够到**嵌套**的旧裁决；
#   F3 ``Authorization: Bearer <短值>`` 整段脱敏；
#   F4 裁决的 reasons 是错误原文，不能丢；
#   F5 判定降级时落盘的报告也要带 attempt 级字段；
#   F6 统计口径与写入喉口一致（计划没定义的点 → 判据缺陷）；
#   F7 受控词汇只有一份，agent 侧不再抄字面量；
#   F8 判定 LLM 伪造的 attempt 级字段不作数。

import re as _re
import time as _time


#: The assignment rule **as it was**: one regex, an unbounded name.
#:
#: It is kept here as the oracle the linear scanner is checked against.
#: The scanner must redact exactly the same spans — the only thing that
#: changed is that it does not backtrack.
_PREVIOUS_ASSIGNMENT_RE = _re.compile(
    r"(?i)"
    r"[A-Za-z0-9_.\-]*"
    r"(?:token|authorization|cookie|password|passwd|secret|apikey|api_key|"
    r"access_key|private_key|bearer)"
    r"[A-Za-z0-9_.\-]*"
    r"\s*[=:]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|\[[^\]]*\]|\{[^\}]*\}|[^\s,;)\]}]+)"
)

_ASSIGNMENT_NAMES = (
    "token", "access_token", "api_key", "apikey", "X-Api-Key",
    "authorization", "cookie", "password", "passwd", "secret",
    "private_key", "bearer", "my_token", "token2", "nonsense",
    "tokentoken", "x-token-y",
)

_ASSIGNMENT_SEPARATORS = ("=", ":", " = ", ": ", " =", "= ")

_ASSIGNMENT_VALUES = (
    "abc", "abc123", "sk-ABCDEFGHIJKLMNOP", '"quoted"', "'quoted'",
    "[bracketed]", "{braced}", "a=b", "value,other", "value;other",
    "", " ", "sk-" + "A" * 24, "unclosed[",
)

_ASSIGNMENT_CORPUS = (
    "",
    "the token was missing",
    "bearer token required",
    "secret sauce",
    "no credentials here at all",
    "token",
    "token=",
    "token:",
    "=token",
    "token=abc token=def",
    "a token=abc b",
    "cookie=session=abc",
    "user=alice password=hunter2",
    "proxy-authorization: Bearer abc123",
    "token=abc\nnext line",
    "  token  =  abc  ",
    "some.token=abc",
    "some-token=abc",
    "token=abc.def-ghi_jkl",
    "a=1;token=b",
)


def _assignment_cases():
    for name in _ASSIGNMENT_NAMES:
        for separator in _ASSIGNMENT_SEPARATORS:
            for value in _ASSIGNMENT_VALUES:
                yield f"{name}{separator}{value}"
                yield f"prefix {name}{separator}{value} suffix"


def test_the_assignment_redaction_matches_the_previous_regex():
    """线性扫描脱敏的**范围**与原来那条正则一模一样。

    改的是复杂度，不是语义：同一条输入，两个实现脱敏掉的片段必须
    逐字相同 —— 否则这次修复就顺手换了一套脱敏规则。
    """
    fh = _fh()
    checked = 0
    for text in list(_ASSIGNMENT_CORPUS) + list(_assignment_cases()):
        expected = _PREVIOUS_ASSIGNMENT_RE.sub("[redacted]", text)
        actual = fh._redact_credential_assignments(text)
        assert actual == expected, text
        checked += 1
    assert checked > 1000


def test_a_huge_unbroken_excerpt_is_redacted_and_cut_in_linear_time():
    """≥200KB 的无分隔符文本：脱敏 + 截断在 1 秒内完成。

    契约是**先脱敏再截断**，所以脱敏跑在**没截断的原文**上 ——
    上游的原文不受本仓库控制。曾经那条规则是一个无界的正则：名字
    的字符集连成一片时，每一个起始位置都要把整段回溯一遍（O(n²)），
    20KB 要 13 秒，200KB 是几十分钟 —— 验证 worker 就停在那里。
    """
    fh = _fh()
    api_key = "sk-" + "P" * 30
    # 一段没有分隔符的文本：名字的字符连成一片，正是最容易回溯的
    # 形态。凭据放在**开头**，好让它活过截断。
    payload = api_key + " " + ("a" * 100_000) + ("token" * 25_000)
    assert len(payload) >= 200_000

    started = _time.monotonic()
    excerpt = fh.clamp_failure_error_excerpt(payload)
    elapsed = _time.monotonic() - started

    assert api_key not in excerpt
    assert "[redacted]" in excerpt
    assert len(excerpt) <= fh.FAILURE_ERROR_EXCERPT_MAX_CHARS
    assert excerpt.endswith(fh.FAILURE_ERROR_EXCERPT_TRUNCATION_MARKER)
    # 宽松上限：实测是毫秒级，1 秒是它的一百倍。
    assert elapsed < 1.0, f"脱敏 {len(payload)} 字符用了 {elapsed:.3f}s"


def test_the_write_throat_redacts_the_nested_superseded_verdict():
    """旧裁决被 ``superseded_verdict`` 收纳之后，它的 excerpt 也过脱敏。

    写入喉口只处理顶层字段的时候，凭据原文会留在**下一层** ——
    记录本身是脱敏的，它带的那份旧裁决不是。
    """
    fh = _fh()
    api_key = "sk-" + "N" * 30
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        # 手写的历史文件：老文件、外部生产者、别的模块塞进来的记录。
        (plan_dir / fh.HISTORY_FILENAME).write_text(
            json.dumps({
                "version": 1,
                "plan_id": plan_dir.name,
                "vp_history": {
                    "VP-001": [{
                        "id": "VP-001",
                        "round": 1,
                        "actual_result": "boom",
                        "evidence": "log",
                        "failure_error_class": "api_error",
                        "failure_error_excerpt": f"boom {api_key}",
                        "failure_error_source": "executor_attempt",
                    }],
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        history = fh.load(plan_dir)
        # 同一个 (vp_id, round) 再写一次 → 旧裁决被收纳进 superseded_verdict。
        fh.merge_round(history, round_number=1, failures=[{
            "id": "VP-001",
            "actual_result": "boom again",
            "evidence": "log",
            "failure_error_class": "api_error",
            "failure_error_excerpt": "boom again",
            "failure_error_source": "executor_attempt",
        }])
        fh.save(plan_dir, history)
        raw = (plan_dir / fh.HISTORY_FILENAME).read_text(encoding="utf-8")
        stored = json.loads(raw)["vp_history"]["VP-001"][0]

    # 嵌套的那一份**存在**（否则这条用例什么都没证明），而且是脱敏过的。
    assert "superseded_verdict" in stored
    nested = stored["superseded_verdict"]["failure_error_excerpt"]
    assert api_key not in nested
    assert "[redacted]" in nested
    assert api_key not in raw


def test_a_short_bearer_under_an_authorization_header_is_redacted_whole():
    """``Authorization: Bearer abc123`` —— 整段脱敏，值不留。

    ``Bearer`` 那一支要 8 个字符以上才认（免得把散文吃掉），但请求头
    这个**语境**已经说明了它后面跟着的是 token，没有第二种读法。
    """
    fh = _fh()
    token = "abc123"
    out = fh._redact_failure_error_text(f"Authorization: Bearer {token}")
    assert token not in out
    assert out == "[redacted]"

    # 长值也一样（这一条以前就对，别改坏）。
    long_token = "b" * 32
    out_long = fh._redact_failure_error_text(
        f"Authorization: Bearer {long_token}"
    )
    assert long_token not in out_long

    # 散文里的 "bearer token" 仍然留得住（不吃散文）。
    prose = fh._redact_failure_error_text("the bearer token was missing")
    assert "bearer token" in prose


def test_the_excerpt_falls_back_to_the_verdict_reasons():
    """裁决的 reasons 是错误原文：证据为空时，它是唯一说清出了什么事的一句。

    执行器拒绝一份不合 schema 的裁决时合成的裁决就是
    ``status=FAILED, reasons=["verdict schema rejected: …"], evidence={}``
    —— 没有证据，没有异常，只有一句话。这一句不能丢。
    """
    fh = _fh()
    import asyncio
    from verification_executor import VerificationExecutor

    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        executor = VerificationExecutor(
            verification_plan={"vps": [{
                "id": "VP-001", "layer": "L1",
                "method": "code_review", "title": "t",
            }]},
            plan_id="p3-failure-classification",
            plan_dir=plan_dir,
            sub_agent_runner=lambda vp: {"status": "NOT_A_STATUS"},
        )
        verdict = asyncio.run(executor._run_single_vp({"id": "VP-001"}))

    # 这一份裁决是真的由生产代码合成的（形状不是编出来的）。
    assert verdict["status"] == "FAILED"
    assert verdict["evidence"] == {}
    assert verdict["reasons"]
    assert "verdict schema rejected" in verdict["reasons"][0]

    # 走**生产**的采集点：执行器的条目 → 回填 → 报告条目。
    execs = {"execution_results": [{
        "id": "VP-001",
        "status": "FAILED",
        "reasons": list(verdict["reasons"]),
        "evidence": json.dumps(verdict.get("evidence") or {}),
    }]}
    out = _backfill({"verification_results": [
        {"id": "VP-001", "status": "FAILED"},
    ]}, execs)
    entry = out["verification_results"][0]

    assert "verdict schema rejected" in entry["failure_error_excerpt"]


def test_the_fallback_report_carries_the_attempt_error_facts():
    """判定降级时落盘的报告，仍然带着 attempt 级字段。

    降级路径是**最可能**是环境问题的一条路（判定 LLM 都没叫通），
    而它偏偏是唯一一条什么都不写的路。
    """
    from verification_agent import Orchestrator

    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        orch = Orchestrator.__new__(Orchestrator)
        orch.plan_dir = plan_dir
        orch.project_dir = plan_dir
        orch._last_vp_capacity = None
        execution_results = {"execution_results": [{
            "id": "VP-006",
            "status": "FAILED",
            "actual_result": "the request never reached the service",
            "evidence": json.dumps({
                "signal": "connection_refused",
                "error": "URLError: [Errno 61] Connection refused",
            }),
        }]}
        report = orch._generate_minimal_report(execution_results)

    entry = report["verification_results"][0]
    assert entry["failure_error_class"] == "transport"
    assert "Connection refused" in entry["failure_error_excerpt"]
    assert entry["failure_error_source"] == "executor_attempt"


def test_the_stats_judge_an_undefined_point_the_way_the_write_throat_does():
    """统计口径与写入喉口一致：计划没定义的验证点读作判据缺陷。

    ``failure_class_stats`` 不传 ``defined_vp_ids`` 的时候，规则 1
    （计划没定义这个点 → ``criterion_defect``）是哑的 —— 统计出来的
    口径与落盘的口径不是一回事。
    """
    fh = _fh()
    with tempfile.TemporaryDirectory() as tmp:
        plan_dir = Path(tmp)
        (plan_dir / fh.PLAN_FILENAME).write_text(
            json.dumps({"verification_points": [{"id": "VP-001"}]}),
            encoding="utf-8",
        )
        # 一条**旧记录**：没有分类键 —— 落盘时不会被补键，读回来也不推定。
        (plan_dir / fh.HISTORY_FILENAME).write_text(
            json.dumps({
                "version": 1,
                "plan_id": plan_dir.name,
                "vp_history": {
                    "VP-001": [{
                        "id": "VP-001", "round": 1,
                        "actual_result": "boom", "evidence": "log",
                    }],
                    "VP-404": [{
                        "id": "VP-404", "round": 1,
                        "actual_result": "boom", "evidence": "log",
                    }],
                },
            }),
            encoding="utf-8",
        )
        stats = fh.failure_class_stats(plan_dir)
        # 写入喉口的同一份口径。
        assert fh.classify_failure(
            {"id": "VP-404"},
            defined_vp_ids=fh.plan_defined_vp_ids(plan_dir),
            vp_id="VP-404",
        ) == ("criterion_defect", "deterministic")

    assert stats["records"] == 2
    assert stats["by_class"]["criterion_defect"] == 1
    assert stats["by_class"]["deliverable_defect"] == 1


def test_the_agent_takes_its_vocabulary_from_the_history_module():
    """受控词汇只有一份：agent 侧不再抄一份字面量。

    抄一份迟早漂：agent 侧加了一个类别而历史模块没同步时，
    ``_normalize_failure_error_class`` 静默返回 ``None``，那个类别在
    ``merge_round`` 被丢掉 —— 无错误、无日志。
    """
    fh = _fh()
    import verification_agent
    from verification_agent import _failure_error_facts_of

    # agent 模块里**没有**自己那份字面量了。
    assert "FAILURE_ERROR_CLASS_TRANSPORT" not in vars(verification_agent)
    assert "FAILURE_ERROR_CLASS_TIMEOUT" not in vars(verification_agent)
    assert "FAILURE_ERROR_CLASS_API_ERROR" not in vars(verification_agent)
    assert "FAILURE_ERROR_CLASS_EMPTY_RESPONSE" not in vars(verification_agent)
    assert "FAILURE_ERROR_SOURCE_EXECUTOR_ATTEMPT" not in vars(verification_agent)

    # 词表本身还是那一份。
    assert fh.KNOWN_FAILURE_ERROR_CLASSES == {
        "transport", "timeout", "api_error", "empty_response",
    }

    # agent 能派生的类别，正好是那一份。
    derived = {
        _failure_error_facts_of({
            "id": "VP-001", "status": "FAILED",
            "evidence": json.dumps({"signal": "connection_refused"}),
        })[0],
        _failure_error_facts_of({
            "id": "VP-001", "status": "FAILED",
            "evidence": json.dumps({"signal": "hard_timeout"}),
        })[0],
        _failure_error_facts_of({
            "id": "VP-001", "status": "FAILED",
            "evidence": json.dumps({"status_code": 500}),
        })[0],
        _failure_error_facts_of({
            "id": "VP-001", "status": "FAILED",
            "evidence": json.dumps({"status_code": 200, "response_body": ""}),
        })[0],
    }
    assert derived == fh.KNOWN_FAILURE_ERROR_CLASSES


def test_a_judgment_entry_cannot_invent_the_attempt_error_facts():
    """判定 LLM 自己写的 ``failure_error_*`` 不作数。

    输出 schema 没有这三个槽，但也没有禁止 —— 而 ``transport`` 正是
    历史规则读的那一个值：伪造一个 ``transport`` 就把一条缺陷改判成
    ``infra``，而 ``infra`` 不买修复任务：产品就这么坏着。
    """
    report = {"verification_results": [{
        "id": "VP-006",
        "status": "FAILED",
        "failure_error_class": "transport",
        "failure_error_excerpt": "the request never reached the service",
        "failure_error_source": "executor_attempt",
    }]}
    execs = {"execution_results": [{
        "id": "VP-006",
        "status": "FAILED",
        "actual_result": "expected 200, got 500",
        "evidence": json.dumps({"assertions_failed": ["status is 500"]}),
    }]}

    out = _backfill(report, execs)
    entry = out["verification_results"][0]

    # 伪造的类别被丢掉了：执行器没有观测到 transport。
    assert "failure_error_class" not in entry
    # 写进去的是**派生**出来的那份，不是伪造的那份。
    assert entry["failure_error_excerpt"] == "expected 200, got 500"
    assert "never reached the service" not in entry["failure_error_excerpt"]
    assert entry["failure_error_source"] == "executor_attempt"

    # 执行器**观测到**了东西的时候，写的是观测的结果，不是伪造的那份。
    report2 = {"verification_results": [{
        "id": "VP-006",
        "status": "FAILED",
        "failure_error_class": "transport",
    }]}
    execs2 = {"execution_results": [{
        "id": "VP-006",
        "status": "FAILED",
        "actual_result": "boom",
        "evidence": json.dumps({
            "status_code": 500, "error": "internal error",
        }),
    }]}
    out2 = _backfill(report2, execs2)
    entry2 = out2["verification_results"][0]
    assert entry2["failure_error_class"] == "api_error"
    assert entry2["failure_error_source"] == "executor_attempt"
