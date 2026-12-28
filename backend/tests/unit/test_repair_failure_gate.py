"""修复门只放行 ``deliverable_defect`` —— 新字段来了，门也不许变宽。

背景
====

``select_repairable_failed_vps`` 是"这次失败要不要生成修复任务"的唯一
裁决点。它只放行一类：``deliverable_defect``。另外三类各要别的药
（``infra`` 该重试的是验证本身、``criterion_defect`` 该修判据、
``out_of_scope`` 没人要求建它），给它们生成修复任务是没人要的活。

2026-12-29：失败记录多带三个 attempt 级字段
（``failure_error_class`` / ``failure_error_excerpt`` /
``failure_error_source``），并且历史模块多了一条确定性规则 ——
``failure_error_class`` 是 ``transport`` 的失败归 ``infra``。

那条规则会让**一条 transport 失败不再买修复任务**：请求根本没送到
服务面前，这次尝试压根没问过产品，重做产物解决不了这件事。

本文件钉住的是这条规则**没有**把门改宽：

* 五种分类喂进去，只有 ``deliverable_defect`` 入列；
* transport 推出的 ``infra`` 不入列；
* 其余 attempt 级类别（``timeout`` / ``api_error`` /
  ``empty_response``）**不**影响分类 —— 它们没有规则，只作证据；
* 门本身没被改：没有分类的记录照旧入列（"没人说别的"历来就是
  "修它"）。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest


# Ensure backend/ is on sys.path so ``import verification`` works
# regardless of the test runner's entry point.
_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


def _gate():
    """The repair gate under test.

    Imported inside the test bodies on purpose: a module that does not
    exist (or does not export the contract) then shows up as a test
    FAILURE carrying the real reason, instead of a collection ERROR
    that hides which contract broke.
    """
    try:
        from repair_generator import select_repairable_failed_vps
    except ImportError as exc:  # pragma: no cover — the RED phase
        pytest.fail(f"repair_generator is not importable: {exc}")
    return select_repairable_failed_vps


#: 五种分类 —— 四类词汇表里的四类，加上新规则推出的 ``infra``。
#:
#: 第五条**不写** ``failure_class``：它带着 ``failure_error_class``，
#: 分类要由规则推出来。这才是新规则在生产路径上的样子。
_FIVE_CLASSES = [
    ("deliverable_defect", {"failure_class": "deliverable_defect"}),
    ("infra", {"failure_class": "infra"}),
    ("criterion_defect", {"failure_class": "criterion_defect"}),
    ("out_of_scope", {"failure_class": "out_of_scope"}),
    ("transport", {"failure_error_class": "transport"}),
]


def _record(vp_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": vp_id, **fields}


def test_only_deliverable_defect_enters_the_repair_gate():
    """五种分类喂进去，只有 ``deliverable_defect`` 入列。"""
    gate = _gate()
    failed_vps = [
        _record(f"VP-{index:03d}", fields)
        for index, (_label, fields) in enumerate(_FIVE_CLASSES, start=1)
    ]

    repairable, filtered = gate(failed_vps)

    assert [vp["id"] for vp in repairable] == ["VP-001"]
    assert {vp["id"] for vp in filtered} == {
        "VP-002", "VP-003", "VP-004", "VP-005",
    }


def test_a_transport_failure_is_refused_as_infra():
    """transport 的失败不进修复任务 —— 它读出来是 ``infra``。

    规则命中之后，这条记录和"分派在飞行中被取消"是同一类：这次尝试
    没跑成，该重试的是验证本身。
    """
    gate = _gate()
    repairable, filtered = gate([
        _record("VP-005", {
            "failure_error_class": "transport",
            "failure_error_excerpt": "connection refused",
            "failure_error_source": "executor_attempt",
        }),
    ])

    assert repairable == []
    assert len(filtered) == 1
    assert filtered[0]["id"] == "VP-005"
    assert filtered[0]["failure_class"] == "infra"
    # 理由说的是**人要做什么**，不是"再修一次"。
    assert filtered[0]["reason"]


@pytest.mark.parametrize("error_class", [
    "timeout",
    "api_error",
    "empty_response",
])
def test_the_other_attempt_error_classes_do_not_change_the_gate(error_class):
    """另外三个 attempt 级类别没有规则 —— 它们只是证据。

    只有 ``transport`` 参与规则判定（历史模块只读
    ``failure_error_class``，而且只认这一个值）。别的类别不该影响
    任何一条记录的分类。
    """
    gate = _gate()
    repairable, filtered = gate([
        _record("VP-001", {
            "failure_error_class": error_class,
            "failure_error_excerpt": "something went wrong",
            "failure_error_source": "executor_attempt",
        }),
    ])

    # 没有分类、规则也不命中 → 缺省就是那一档（"没人说别的"= 修它）。
    assert [vp["id"] for vp in repairable] == ["VP-001"]
    assert filtered == []


def test_a_record_without_any_class_still_enters_the_gate():
    """没有分类的记录照旧入列 —— 门没有被新字段改宽。

    分类比大多数裁决都新，"没人说别的"历来就是"修它"；一份早于分类
    存在的历史必须继续修它以前修的东西。
    """
    gate = _gate()
    repairable, filtered = gate([_record("VP-001", {})])

    assert [vp["id"] for vp in repairable] == ["VP-001"]
    assert filtered == []


def test_a_stated_class_still_beats_the_transport_rule():
    """自带 class 高于规则 —— 一个挣来的分类不能被规则改判。

    门只认记录自己说的分类。规则只对"没人说"的那部分有发言权。
    """
    gate = _gate()
    repairable, filtered = gate([
        _record("VP-001", {
            "failure_class": "deliverable_defect",
            "failure_class_source": "llm",
            "failure_error_class": "transport",
        }),
    ])

    assert [vp["id"] for vp in repairable] == ["VP-001"]
    assert filtered == []


def test_the_gate_still_refuses_a_point_the_plan_does_not_define():
    """计划没定义的点照旧被拒 —— 这条门没有被放松。"""
    gate = _gate()
    repairable, filtered = gate([
        _record("VP-404", {
            "failure_class": "deliverable_defect",
            "definition_missing": True,
        }),
    ])

    assert repairable == []
    assert len(filtered) == 1
    assert filtered[0]["failure_class"] == "criterion_defect"


def test_an_excerpt_alone_does_not_refuse_the_repair():
    """只有 excerpt 没有类别 → 不构成拒绝理由。

    excerpt 是上游写的散文，门不去读散文 —— 它读的是
    ``failure_error_class``，而且只认 ``transport`` 一个值。
    """
    gate = _gate()
    repairable, filtered = gate([
        _record("VP-001", {
            "failure_error_excerpt": "connection refused by the service",
            "failure_error_source": "executor_attempt",
        }),
    ])

    assert [vp["id"] for vp in repairable] == ["VP-001"]
    assert filtered == []
