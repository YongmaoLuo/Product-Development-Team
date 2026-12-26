"""failure_review 的 suggestion 提炼：三级优先级与 200 字截断。

本文件钉住 R1 的**建议面**。提炼是确定性的（不新增 LLM 调用），
所以同一个输入必须永远得到同一句 suggestion：

* 报告里**未完成**的修复任务标题优先（最多 3 条）；
* 没有可用的修复任务时，用报告 ``human_decisions`` / ``unresolved``
  的前 3 条；
* 再没有，给固定兜底句；
* 结果不得长过 200 字。

「未完成」= 条目没有带 ``status``，或者 ``status`` 不是
``completed`` / ``done`` / ``skipped``。
"""

from __future__ import annotations

from failure_review import (
    FALLBACK_SUGGESTION,
    FailureSources,
    MAX_SUGGESTION_CHARS,
    extract_suggestion,
)


def _sources(**kwargs) -> FailureSources:
    """Build a :class:`FailureSources` with the irrelevant fields defaulted."""
    defaults = {
        "report": None,
        "verification_plan": None,
        "repair_tasks": None,
        "stop_reason": None,
        "failed_tasks": [],
        "round": 1,
    }
    defaults.update(kwargs)
    return FailureSources(**defaults)


def test_repair_task_titles():
    """两条修复任务 → '建议修复：标题；标题'。"""
    sources = _sources(
        repair_tasks={
            "tasks": [
                {"id": "R-1", "title": "修复登录接口"},
                {"id": "R-2", "title": "补鉴权用例"},
            ]
        }
    )

    assert extract_suggestion(sources) == "建议修复：修复登录接口；补鉴权用例"


def test_human_decisions_fallback():
    """无修复任务 → 取 human_decisions 前 3 条。"""
    sources = _sources(
        report={
            "human_decisions": ["确认是否回滚", "决定是否继续", "批准修复", "第四条不该出现"],
            "unresolved": [],
        }
    )

    result = extract_suggestion(sources)

    assert result == "待人工确认：确认是否回滚；决定是否继续；批准修复"
    assert "第四条不该出现" not in result


def test_fixed_sentence_when_empty():
    """全部分支都无内容 → 固定兜底句。"""
    sources = _sources()

    assert extract_suggestion(sources) == FALLBACK_SUGGESTION
    assert extract_suggestion(sources) == "建议重跑验证或人工排查（详见 verification_report.json）"


def test_skips_completed_repair_tasks():
    """status=completed 的条目不计入；未完成的照常计入。"""
    sources = _sources(
        repair_tasks={
            "tasks": [
                {"id": "R-1", "title": "已完成的修复", "status": "completed"},
                {"id": "R-2", "title": "还在做的修复", "status": "pending"},
                {"id": "R-3", "title": "跳过的修复", "status": "skipped"},
            ]
        }
    )

    assert extract_suggestion(sources) == "建议修复：还在做的修复"


def test_done_status_is_also_skipped():
    """status=done 与 skipped 一样算「已完成」。"""
    sources = _sources(
        repair_tasks={
            "tasks": [
                {"id": "R-1", "title": "跑完了", "status": "done"},
                {"id": "R-2", "title": "还在做", "status": "in_progress"},
            ]
        }
    )

    assert extract_suggestion(sources) == "建议修复：还在做"


def test_repair_tasks_capped_at_three():
    """修复任务最多取 3 条。"""
    sources = _sources(
        repair_tasks={
            "tasks": [
                {"id": "R-1", "title": "一"},
                {"id": "R-2", "title": "二"},
                {"id": "R-3", "title": "三"},
                {"id": "R-4", "title": "四"},
            ]
        }
    )

    assert extract_suggestion(sources) == "建议修复：一；二；三"


def test_all_completed_repair_tasks_fall_through():
    """修复任务全部完成 → 落到报告的待确认项。"""
    sources = _sources(
        repair_tasks={"tasks": [{"id": "R-1", "title": "做完了", "status": "completed"}]},
        report={"human_decisions": ["确认是否回滚"], "unresolved": []},
    )

    assert extract_suggestion(sources) == "待人工确认：确认是否回滚"


def test_repair_tasks_without_tasks_key_falls_through():
    """repair_tasks 没有 tasks 键 → 落到下一级。"""
    sources = _sources(
        repair_tasks={"rounds": [{"round": 1, "tasks": []}]},
        report={"human_decisions": ["确认是否回滚"], "unresolved": []},
    )

    assert extract_suggestion(sources) == "待人工确认：确认是否回滚"


def test_empty_task_list_falls_through():
    """repair_tasks 的 tasks 是空列表 → 落到下一级。"""
    sources = _sources(
        repair_tasks={"tasks": []},
        report={"human_decisions": ["确认是否回滚"], "unresolved": []},
    )

    assert extract_suggestion(sources) == "待人工确认：确认是否回滚"


def test_description_used_when_no_title():
    """条目没有 title → 用 description。"""
    sources = _sources(
        repair_tasks={"tasks": [{"id": "R-1", "description": "补充登录用例"}]}
    )

    assert extract_suggestion(sources) == "建议修复：补充登录用例"


def test_dict_entry_without_title_or_description_is_dumped_as_json():
    """字典条目既无 title 也无 description → json.dumps（不丢中文）。"""
    sources = _sources(
        repair_tasks={"tasks": [{"id": "R-1", "note": "手工处理"}]}
    )

    assert extract_suggestion(sources) == '建议修复：{"id": "R-1", "note": "手工处理"}'


def test_unresolved_items_used_when_no_human_decisions():
    """human_decisions 为空 → 用 unresolved。"""
    sources = _sources(report={"human_decisions": [], "unresolved": ["超时未复现"]})

    assert extract_suggestion(sources) == "待人工确认：超时未复现"


def test_never_exceeds_200_chars():
    """超长标题 → 长度 200 且以 '…' 结尾。"""
    sources = _sources(repair_tasks={"tasks": [{"id": "R-1", "title": "长" * 500}]})

    result = extract_suggestion(sources)

    assert len(result) == MAX_SUGGESTION_CHARS
    assert len(result) <= 200
    assert result.endswith("…")


# ---------------------------------------------------------------------------
# base 漂移合并冲突（2026-12-22）
# ---------------------------------------------------------------------------
#
# base 漂移冲突既不是产品缺陷，也不是执行器能跑的修复任务：要么**分支**
# 得跟 base 对齐，要么合并尝试的额度已经用完。兜底句「建议重跑验证或人工
# 排查」两样都没说——实测那条失败复盘就是这么写的：让人去重跑一轮不可能
# 通过的验证。


def test_base_drift_with_task_id_names_the_task():
    """有修复任务 → 说出 base_ref、文件数与任务 id。"""
    sources = _sources(
        stop_reason="base_drift_conflicts",
        report={
            "base_drift_repair_task_id": "repair-42",
            "base_drift_conflicts": {
                "base_ref": "origin/main",
                "conflict_files": [{"path": "a.py"}, {"path": "b.py"}],
            },
        },
    )

    assert extract_suggestion(sources) == (
        "建议修复：合并 origin/main 冲突（2 个文件，任务 repair-42）"
    )


def test_base_drift_with_exhausted_budget_says_so():
    """历史报告兼容：旧报告里的「额度用尽」仍要读得懂。

    2026-12-26 起 base-drift 合并修复任务不再有次数上限，新代码不再产生
    这个 reason；但旧计划的报告还在盘上，那份报告说的是「没自动建任务，
    因为次数用完了」，失败复盘必须照旧读得懂它。
    """
    sources = _sources(
        stop_reason="base_drift_conflicts",
        report={
            "base_drift_conflicts": {
                "base_ref": "origin/main",
                "conflict_files": [{"path": "a.py"}] * 8,
                "base_drift_repair_task_declined": {
                    "reason": "attempts_exhausted",
                    "attempts": 10,
                    "limit": 10,
                },
            },
        },
    )

    result = extract_suggestion(sources)

    assert result == (
        "base 漂移合并冲突：origin/main 冲突 8 个文件；"
        "未自动建修复任务（已尝试 10 次，上限 10）"
        "——需人工解冲突后重跑，或提高上限"
    )
    assert len(result) <= MAX_SUGGESTION_CHARS


def test_base_drift_without_task_or_reason_asks_for_a_human():
    """既没有任务也没有拒绝原因 → 说清要人工解冲突。"""
    sources = _sources(
        stop_reason="base_drift_conflicts",
        report={
            "base_drift_conflicts": {
                "base_ref": "origin/main",
                "conflict_files": [{"path": "a.py"}, {"path": "b.py"}],
            },
        },
    )

    assert extract_suggestion(sources) == (
        "合并 origin/main 冲突（2 个文件）：需人工解冲突后重跑验证"
    )


def test_base_drift_triggered_by_the_report_alone():
    """报告里带 base_drift_conflicts 就触发，不看 stop_reason。"""
    sources = _sources(
        stop_reason="verification_loop_stopped",
        report={
            "base_drift_conflicts": {
                "base_ref": "origin/main",
                "conflict_files": [],
            },
        },
    )

    assert extract_suggestion(sources) == (
        "合并 origin/main 冲突（0 个文件）：需人工解冲突后重跑验证"
    )


def test_other_stop_reasons_keep_the_fallback():
    """非 base_drift 场景 → 三级优先级不变，仍是兜底句。"""
    sources = _sources(
        stop_reason="verification_loop_stopped",
        report={"summary": "验证失败"},
    )

    assert extract_suggestion(sources) == FALLBACK_SUGGESTION


def test_repair_tasks_still_outrank_the_base_drift_case():
    """修复任务仍在 base-drift 之前 —— 新分支不夺权。"""
    sources = _sources(
        stop_reason="base_drift_conflicts",
        repair_tasks={"tasks": [{"id": "R-1", "title": "修复登录接口"}]},
        report={
            "base_drift_conflicts": {
                "base_ref": "origin/main",
                "conflict_files": [{"path": "a.py"}],
            },
        },
    )

    assert extract_suggestion(sources) == "建议修复：修复登录接口"
