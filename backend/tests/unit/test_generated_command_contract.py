"""生成的验证命令要「可调 / 可拆 / 可诊断」（2026-12-30）。

两次真实事故，同一个缺口
------------------------

**事故 A —— 灵活性（2026-12-30 22:23，plan ``20261214-Perpetual-Selection``）**

``verification_plan.json`` 的 ``services[1]`` 是::

    {"name": "web", "port": 3000, "start_cmd": "npm run dev", ...}

端口字面量藏在前端子项目的 ``package.json`` 的 ``"dev": "next dev -p 3000"``
里 —— ``start_cmd`` 自己没有 3000。系统让路的唯一手段是**对命令里的端口
字面量做替换**（``service_manager.rewrite_port``），命令里没有字面量 →
替换是空操作 → 3000 被占时三次重定位（52409/52558/52654）起出来的还是
``next dev -p 3000`` → ``EADDRINUSE`` → ``service_preflight_failed`` →
整轮失败、plan failed。

**事故 B —— 并行性（2026-12-28，plan ``20261023-PDT-MiniMax-Code-CLI``）**

任务 ``repair-69`` / ``mcode-gap-12`` / ``repair-157`` 的 ``test_command`` 都是
``bash scripts/scan_commit_range.sh --range origin/main..HEAD`` —— gitleaks
串行扫 ~400 个提交（实测一个进程 39m54s / 392 commits）；VP-075 的
``expected_result`` 也钉了同一条整区间命令。

本模块钉的是**生成期**的两条契约：

* **R1（灵活性）**：服务声明的 ``start_cmd`` 必须**字面包含**它自己的
  ``port`` —— 提示词里写出来（``VERIFICATION_PLAN_SYSTEM_PROMPT``），并且由
  :meth:`VerificationAgent._service_port_literal_report` 在**生成期**判出来，
  接进已有的「违规 → 重生成回路」。
* **R2（并行性）**：大集合的检查必须**可拆 / 并行** —— 三处提示词
  （计划生成、任务生成、修复生成）加上验证子 agent 的 ``Rule 4``。

**语义边界（重要）**：R1 **只影响生成路径**。重试额度用尽后保留「最不坏」的
那一版（与其它 service 违规同待遇），**不是** parse 期拒收 —— 盘上已有的
存量计划不能被这一条打挂。

本模块全部是纯函数级别的断言：不碰网络、不起服务。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


from prompts import VERIFICATION_PLAN_SYSTEM_PROMPT  # noqa: E402
from repair_generator import NARROW_CRITERION_RULE  # noqa: E402
from tasks_generator import TASKS_SYSTEM_PROMPT  # noqa: E402
from verification_agent import VerificationAgent  # noqa: E402
from verification_subagent import _TIME_BUDGET_AND_PROGRESS_BLOCK  # noqa: E402


#: 事故 A 里那个服务声明的**逐字**形状（plan ``20261214-Perpetual-Selection``）。
#: 端口字面量藏在 ``package.json`` 里，命令本身没有 3000。
WEB_SERVICE_WITHOUT_PORT = {
    "name": "web",
    "port": 3000,
    "start_cmd": "npm run dev",
    "cwd": "web-ui",
    "health_url": "http://127.0.0.1:3000/stock-selection",
}

#: 同一个服务，但端口**写进了命令** —— 这是合规的形状。
WEB_SERVICE_WITH_PORT = {
    "name": "web",
    "port": 3000,
    "start_cmd": "./node_modules/.bin/next dev -p 3000",
    "cwd": "web-ui",
    "health_url": "http://127.0.0.1:3000/stock-selection",
}


def _make_agent(tmp_path: Path) -> VerificationAgent:
    """A VerificationAgent wired to a throwaway plan/project dir.

    ``_service_port_literal_report`` 是计划对象上的纯方法 —— 它只需要构造
    函数的表面。空目录就够。
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir(exist_ok=True)
    return VerificationAgent(
        plan_dir=plan_dir, project_dir=project_dir, coding_tool=None,
    )


def _plan(services: List[Dict[str, Any]]) -> dict:
    """A minimal plan carrying ``services`` and one scoped VP."""
    return {
        "services": services,
        "verification_points": [{
            "id": "VP-001",
            "title": "首页可达",
            "verification_method": "code_review",
            "covers_paths": ["app.js"],
            "expected_result": "审查对象：app.js —— 端口字面量在命令里",
        }],
    }


# ---------------------------------------------------------------------------
# 1. 提示词：端口字面量这条硬规则要写出来
# ---------------------------------------------------------------------------


def test_the_plan_prompt_states_the_port_literal_rule():
    """提示词必须把「start_cmd 里要有端口字面量」写出来。

    提示词不是闸门 —— 闸门是 :meth:`VerificationAgent._service_port_literal_report`。
    但闸门报出来的问题如果没有可执行的改法，重生成回路只会再吐一遍同样的
    命令（``npm run dev`` → 端口仍藏在 ``package.json`` 里）。
    """
    assert "字面量" in VERIFICATION_PLAN_SYSTEM_PROMPT, (
        "the plan prompt must state that the port has to appear as a "
        f"literal in start_cmd; got a prompt without it"
    )
    assert "start_cmd" in VERIFICATION_PLAN_SYSTEM_PROMPT, (
        "the plan prompt must name the field it constrains"
    )
    for shape in ("-p 3000", "--port 3000", "--port=3000"):
        assert shape in VERIFICATION_PLAN_SYSTEM_PROMPT, (
            f"the plan prompt must teach the literal shape {shape!r}; "
            f"the planner cannot guess it"
        )
    assert "npm run dev" in VERIFICATION_PLAN_SYSTEM_PROMPT, (
        "the plan prompt must show the counter-example it is forbidding "
        "(npm run dev hides the port inside package.json)"
    )


def test_the_plan_prompt_example_start_cmd_carries_its_port():
    """提示词自己的示例不能违反它刚写下的规则。

    事故 A 的形状就是从「示例长这样」学来的 —— 示例里
    ``python -m myapp.server`` 没有端口，规划 LLM 就会照着写一条没有端口
    的命令。
    """
    examples = re.findall(
        r'"start_cmd":\s*"([^"]*)"', VERIFICATION_PLAN_SYSTEM_PROMPT,
    )
    assert examples, (
        "the plan prompt must contain at least one start_cmd example"
    )
    for command in examples:
        assert re.search(r"(?<!\d)\d{2,5}(?!\d)", command), (
            f"the prompt's own start_cmd example must carry a port literal; "
            f"got {command!r}"
        )


def test_the_plan_prompt_explains_why_the_literal_is_required():
    """规则要写清**为什么** —— 让路靠的是对命令里端口字面量的替换。"""
    assert "让路" in VERIFICATION_PLAN_SYSTEM_PROMPT, (
        "the plan prompt must explain that the port-relocation mechanism "
        "depends on a literal in the command"
    )
    assert "EADDRINUSE" in VERIFICATION_PLAN_SYSTEM_PROMPT, (
        "the plan prompt must name the failure the missing literal causes"
    )


# ---------------------------------------------------------------------------
# 2. 生成期闸门：start_cmd 不写端口 → 违规
# ---------------------------------------------------------------------------


def test_the_gate_reports_a_service_whose_start_cmd_hides_its_port(tmp_path: Path):
    """事故 A 那个形状必须被报出来。"""
    agent = _make_agent(tmp_path)

    report = agent._service_port_literal_report(
        _plan([WEB_SERVICE_WITHOUT_PORT]),
    )

    assert [r["id"] for r in report] == ["web"], (
        f"the hidden-port service must be reported; got {report!r}"
    )
    assert "3000" in "".join(report[0]["issues"]), (
        f"the issue must name the port that is missing; got "
        f"{report[0]['issues']!r}"
    )


def test_the_gate_accepts_a_start_cmd_that_carries_the_port_literal(tmp_path: Path):
    """端口写进命令的形状**不得**被报 —— 否则重生成回路原地打转。"""
    agent = _make_agent(tmp_path)

    assert agent._service_port_literal_report(
        _plan([WEB_SERVICE_WITH_PORT]),
    ) == [], (
        "a start_cmd that carries the port literal must not be reported"
    )


def test_the_gate_does_not_match_a_port_inside_a_longer_number(tmp_path: Path):
    """端口 300 不许被 ``-p 3000`` 命中 —— 那不是同一个端口。

    少了边界就等于把「端口出现在命令里」降级成「命令里有几个数字」。
    ``3000`` 里的那三个 0 前面还有别的数字（``300`` 紧跟着 ``0``），所以它
    **不**满足端口 300 的字面量要求 → 这条服务仍要报出来。
    """
    agent = _make_agent(tmp_path)

    report = agent._service_port_literal_report(_plan([{
        "name": "web",
        "port": 300,
        "start_cmd": "./node_modules/.bin/next dev -p 3000",
    }]))

    assert [r["id"] for r in report] == ["web"], (
        f"port 300 must NOT be satisfied by the digits of 3000; got "
        f"{report!r}"
    )
    assert "port 300" == report[0]["title"], (
        f"the report must name the port it is about; got {report!r}"
    )


def test_the_gate_only_inspects_services_it_could_parse(tmp_path: Path):
    """没被接受的声明不归这条闸门管。

    名字非法 / 端口缺失 / ``start_cmd`` 为空 —— 这些由
    ``service_declaration`` 自己拒收（另一单的地盘）。这条闸门只管
    **被接受**的声明里端口字面量在不在。
    """
    agent = _make_agent(tmp_path)

    assert agent._service_port_literal_report(_plan([
        {"name": "web", "port": 3000},                       # no start_cmd
        {"name": "Web.API", "port": 3000, "start_cmd": "npm run dev"},
        {"port": 3000, "start_cmd": "npm run dev"},          # no name
    ])) == [], (
        "the gate must not report declarations the parser rejected anyway"
    )


def test_the_gate_survives_malformed_plans(tmp_path: Path):
    """计划是模型吐出来的 —— 闸门自己不能崩。"""
    agent = _make_agent(tmp_path)

    assert agent._service_port_literal_report(None) == []
    assert agent._service_port_literal_report({}) == []
    assert agent._service_port_literal_report({"services": "nope"}) == []
    assert agent._service_port_literal_report({"services": [None, 42]}) == []


def test_the_report_names_the_service_the_port_and_the_fix(tmp_path: Path):
    """R3：反馈要写明**哪条服务、缺什么、怎么改**。

    报告里只有一句「不合规」的重生成回路是学不会的 —— 它要拿到一条可以
    直接照抄的改法。
    """
    agent = _make_agent(tmp_path)

    report = agent._service_port_literal_report(
        _plan([WEB_SERVICE_WITHOUT_PORT]),
    )
    detail = "".join(report[0]["issues"])

    assert "web" in detail, (
        f"the report must name the service; got {detail!r}"
    )
    assert "3000" in detail, (
        f"the report must name the port; got {detail!r}"
    )
    assert "--port 3000" in detail or "-p 3000" in detail, (
        f"the report must give a copyable fix (the port as a literal "
        f"argument); got {detail!r}"
    )


# ---------------------------------------------------------------------------
# 3. 反馈：教法要能照做
# ---------------------------------------------------------------------------


def test_the_fix_guidance_teaches_the_port_literal_fix(tmp_path: Path):
    """违规要带着「怎么改」回到生成 LLM 那里。"""
    agent = _make_agent(tmp_path)

    text = agent._violation_fix_guidance(
        service_violations=[],
        api_schema_violations=[],
        gate_gaps=[],
        ci_entry_violations=[],
        service_port_violations=[{"id": "web", "title": "port 3000"}],
    )

    assert "start_cmd" in text, (
        f"the guidance must name the field it is about; got {text!r}"
    )
    assert "3000" in text, (
        f"the guidance must show the literal port to pass; got {text!r}"
    )
    assert "npm run dev" in text, (
        f"the guidance must name the indirect command it forbids; got {text!r}"
    )


def test_the_guidance_has_no_port_paragraph_without_port_violations(tmp_path: Path):
    """没有这一类违规时就不出现这一段话 —— 每类违规带自己的教法。"""
    agent = _make_agent(tmp_path)

    text = agent._violation_fix_guidance(
        service_violations=[],
        api_schema_violations=[{"id": "VP-007"}],
        gate_gaps=[],
    )

    assert "字面量" not in text, (
        f"the port-literal guidance must not leak into another violation "
        f"family's feedback; got {text!r}"
    )


# ---------------------------------------------------------------------------
# 4. 接线：闸门真的在重生成回路里
# ---------------------------------------------------------------------------
#
# 上面几条钉的是**零件**：报告函数、反馈教法。零件都在，接线没接，也是零
# 效果 —— 报告里那句「计划层无校验」正是这种情况。所以这一节**驱动真实的
# 生成回路**：给它一个只会吐坏服务的假 LLM，看它到底被问了几次、第二次的
# 提示词里有没有那条违规。


class _FakeCodingTool:
    """A coding tool that hands out canned plans and records its prompts."""

    def __init__(self, plans):
        self.plans = list(plans)
        self.prompts = []

    def query_json(self, prompt, system_instruction=None, **kwargs):
        self.prompts.append(prompt)
        index = min(len(self.prompts) - 1, len(self.plans) - 1)
        return self.plans[index]


def _project(tmp_path: Path) -> Path:
    """A project with one file the fixture VPs can point at."""
    project_dir = tmp_path / "project"
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "app.js").write_text("// fixture\n", encoding="utf-8")
    return project_dir


def test_the_generation_loop_rejects_a_hidden_port_service_and_re_asks(
    tmp_path: Path,
):
    """坏服务在**第 1 轮生成**就被打回，生成 LLM 被重新问一次。

    这就是 R1 的全部意义：同样的服务声明不再等到第 4 轮执行期才第一次被
    看见 —— 那一轮是整轮失败（EADDRINUSE → service_preflight_failed）。
    """
    _project(tmp_path)
    tool = _FakeCodingTool([
        _plan([WEB_SERVICE_WITHOUT_PORT]),      # 第 1 版：端口藏在配置里
        _plan([WEB_SERVICE_WITH_PORT]),         # 第 2 版：端口写进命令
    ])
    agent = VerificationAgent(
        plan_dir=tmp_path / "plan",
        project_dir=tmp_path / "project",
        coding_tool=tool,
    )

    agent.generate_verification_plan(retry_llm=3)

    assert len(tool.prompts) == 2, (
        f"the hidden-port service must be rejected on the first generation; "
        f"got {len(tool.prompts)} LLM call(s)"
    )
    second_prompt = tool.prompts[1]
    assert "服务 start_cmd 未写出端口" in second_prompt, (
        f"the re-ask must carry the service port-literal violation section; "
        f"got {second_prompt[-2000:]!r}"
    )
    assert "3000" in second_prompt, (
        f"the re-ask must name the missing port; got {second_prompt[-2000:]!r}"
    )
    assert "npm run dev" in second_prompt, (
        f"the re-ask must name the offending command; got "
        f"{second_prompt[-2000:]!r}"
    )


def test_a_conforming_service_is_accepted_on_the_first_generation(tmp_path: Path):
    """合规服务**一次**就过 —— 闸门不能给每一份计划都加一轮。"""
    _project(tmp_path)
    tool = _FakeCodingTool([_plan([WEB_SERVICE_WITH_PORT])])
    agent = VerificationAgent(
        plan_dir=tmp_path / "plan",
        project_dir=tmp_path / "project",
        coding_tool=tool,
    )

    agent.generate_verification_plan(retry_llm=3)

    assert len(tool.prompts) == 1, (
        f"a conforming service must not cost a regeneration; got "
        f"{len(tool.prompts)} LLM call(s)"
    )


def test_the_reused_plan_is_not_blocked_by_the_hidden_port_rule(tmp_path: Path):
    """存量计划不能被这一条打挂。

    语义边界：R1 **只影响生成路径**。盘上那份计划（端口藏在配置里）是历史
    事实 —— 复用路径不重新生成，也就不该由这条规则把它判成不可用。
    """
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir(exist_ok=True)
    _project(tmp_path)
    (plan_dir / "verification_plan.json").write_text(
        json.dumps(_plan([WEB_SERVICE_WITHOUT_PORT]), ensure_ascii=False),
        encoding="utf-8",
    )
    tool = _FakeCodingTool([])
    agent = VerificationAgent(
        plan_dir=plan_dir,
        project_dir=tmp_path / "project",
        coding_tool=tool,
    )

    plan = agent.generate_verification_plan(retry_llm=3)

    assert tool.prompts == [], (
        "the reuse path must not re-ask the model for a plan it already has"
    )
    assert plan.get("verification_points"), (
        f"the reused plan must survive; got {plan!r}"
    )


# ---------------------------------------------------------------------------
# 5. R2：大集合的检查必须可拆 / 并行
# ---------------------------------------------------------------------------


def test_the_plan_prompt_forbids_a_serial_full_sweep():
    """计划提示词必须禁止把大集合的检查钉成一条串行全量命令。

    事故 B 的形状（``--range origin/main..HEAD`` 串行扫 ~400 个提交，
    39m54s）就是这么来的。
    """
    assert "scan_commit_range.sh --range origin/main..HEAD" in (
        VERIFICATION_PLAN_SYSTEM_PROMPT
    ), (
        "the plan prompt must show the serial full-sweep counter-example"
    )
    assert "xargs -P" in VERIFICATION_PLAN_SYSTEM_PROMPT, (
        "the plan prompt must teach the parallel fan-out shape"
    )
    assert "split" in VERIFICATION_PLAN_SYSTEM_PROMPT, (
        "the plan prompt must teach the sharding shape"
    )
    assert "退出码" in VERIFICATION_PLAN_SYSTEM_PROMPT, (
        "the plan prompt must require the per-shard exit codes to be "
        "aggregated — a fan-out that ignores them proves nothing"
    )


def test_the_tasks_prompt_requires_a_splittable_parallel_sweep():
    """任务生成提示词（第 7 条 ``test_commands``）要写同一件事。

    事故 B 的三个任务（``repair-69`` / ``mcode-gap-12`` / ``repair-157``）的
    ``test_command`` 就是这条任务提示词写出来的。
    """
    assert "xargs -P" in TASKS_SYSTEM_PROMPT, (
        "the tasks prompt must teach the parallel fan-out shape for a large "
        "sweep"
    )
    assert "大遍历要可拆 / 并行" in TASKS_SYSTEM_PROMPT, (
        "the tasks prompt must name the large-sweep rule"
    )


def test_the_repair_prompt_requires_a_splittable_parallel_sweep():
    """修复提示词里等价的那条命令书写规则也要补上。

    ``NARROW_CRITERION_RULE`` 被**两个**会产出判据的提示词共用 —— 一条规则
    在两个提示词里读起来不一样，它就只在一个地方被遵守。
    """
    assert "xargs -P" in NARROW_CRITERION_RULE, (
        "the repair criterion rule must teach the parallel fan-out shape"
    )
    assert "可拆分 / 并行" in NARROW_CRITERION_RULE, (
        "the repair criterion rule must state that a wide criterion has to "
        "be splittable / parallel"
    )


def test_the_subagent_block_has_a_rule_four_about_sharding():
    """验证子 agent 必须拿到 ``Rule 4``：集合型检查要分片并发 + 汇总退出码。

    ``_TIME_BUDGET_AND_PROGRESS_BLOCK`` 原来教的是「熬过」长命令（tee 进度、
    后台跑、``timeout 900``）—— 没有一条说「大遍历要分片并发跑」。
    """
    assert "Rule 4" in _TIME_BUDGET_AND_PROGRESS_BLOCK, (
        "the sub-agent block must carry a fourth rule"
    )
    assert "xargs -P" in _TIME_BUDGET_AND_PROGRESS_BLOCK, (
        "Rule 4 must give a copyable parallel fan-out pattern"
    )
    assert "split" in _TIME_BUDGET_AND_PROGRESS_BLOCK, (
        "Rule 4 must give a copyable sharding pattern"
    )
    assert "exit code" in _TIME_BUDGET_AND_PROGRESS_BLOCK, (
        "Rule 4 must require the per-shard exit codes to be aggregated"
    )
    assert "Four rules" in _TIME_BUDGET_AND_PROGRESS_BLOCK, (
        "the block's lead-in must count the rules it now carries"
    )
