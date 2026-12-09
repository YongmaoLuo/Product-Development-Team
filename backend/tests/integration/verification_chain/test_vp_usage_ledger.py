"""验证点（VP）自己的 token 用量必须落进计划的台账（2026-12-09）。

背景
----
2026-12-05 21:35 起，验证轮次改由**独立子进程**（``verification_worker``）
跑（commit 470bcad2）。那个子进程的环境里，计划的名字叫
``PDT_VERIFICATION_PLAN_ID`` / ``PDT_EXECUTOR_PLAN_ID``，而用量台账
（``usage_registry``）只认 ``PDT_PLAN_ID`` —— 于是
``current_plan_id()`` 在 worker 里解析不出计划，
``record_llm_call`` 在 ``if not plan_id ...: return False`` 处**静默**
把每一次分派丢掉。

后果是可查的：计划 ``20261202-perpetual-mock-1`` 的
``llm_sessions.jsonl`` 在 2026-12-05 21:35 之后 ``scene=verification``
的行数是 **0**，而此前（验证还在服务端进程里跑的时候）有 30 行、其中 26
行带着 ``vp_id``。token 花掉了，账本上什么都没有。

这一层钉住三件事
----------------
1. **一次 VP 分派 → 台账恰好多一行**，且 ``vp_id`` / ``round`` /
   ``model`` / ``provider`` / ``usage`` / ``cost_usd`` 都对；
2. **分派走到的是活路径** —— 用的是真的 ``ClaudeCodingTool``（只把
   「拉起 claude 子进程」那一步换掉），从 worker 的入口
   （``verification_worker.run_worker``）进去，经过执行器（绑轮次号）、
   子 agent（绑验证点号），一路走到台账；
3. **负控**：归因不上的时候，账丢得**看得见** —— 落在
   ``sink_failure_count()`` 里，而不是无声无息。

测试命令::

    pytest backend/tests/integration/verification_chain/test_vp_usage_ledger.py -v
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

# ``backend/`` 进 sys.path，``import verification.*`` 才成立 —— 与仓库里
# 其它测试文件同一套做法，从哪个目录起 pytest 都一样。
_BACKEND_DIR = Path(__file__).resolve().parents[3]
_REPO_ROOT = _BACKEND_DIR.parent
for _entry in (_BACKEND_DIR, _REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import usage_registry  # noqa: E402
import verification_worker  # noqa: E402
from coding_tool import ClaudeCodingTool  # noqa: E402
from verification_executor import VerificationExecutor  # noqa: E402
from verification_subagent import VerificationSubAgent  # noqa: E402

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 这个计划的名字 —— 台账按 plan id 分目录。
PLAN_ID = "vp-usage-ledger"

#: 这一轮的轮次号。执行器把它交给分派，行里必须原样出现。
ROUND_NO = 3

#: 这一轮的那条验证点。
VP_ID = "VP-042"

#: 分派用的会话 id（生产路径上由工具自己生成）。
SESSION_ID = "sess-vp-usage-ledger"

#: 这次分派真正的 provider / model —— 台账里的 ``model`` / ``provider``
#: 必须是从**本次分派**读出来的真值，不是写死的常量。
DISPATCH_PROVIDER = "MiniMax Token Plan Huawei"
DISPATCH_MODEL = "MiniMax-M4"

#: 工具在分派结束时交回来的元数据（生产路径上来自 stream-json 的
#: ``result`` 事件）。
DISPATCH_META: Dict[str, Any] = {
    "usage": {
        "input_tokens": 4242,
        "output_tokens": 777,
        "cache_read_input_tokens": 111,
        "cache_creation_input_tokens": 22,
    },
    "total_cost_usd": "0.4242",
    "num_turns": 9,
    "duration_ms": 12345,
    "is_error": False,
}

#: 子 agent 交回来的裁决。
_VERDICT_JSON = json.dumps(
    {"verdict": "PASSED", "reasons": ["ok"], "evidence": []},
    ensure_ascii=False,
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture
def plans_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把台账指到临时目录 —— 测试不许写进真的 ``plans/``。"""
    target = tmp_path / "plans"
    monkeypatch.setattr(usage_registry, "repo_plans_dir", lambda: target)
    return target


def _install_stub(
    monkeypatch: pytest.MonkeyPatch, meta: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """把「拉起 claude 子进程」那一步换成替身，其余全是生产代码。

    被换掉的是 :meth:`ClaudeCodingTool._run_claude_interactive` —— 生产
    路径上它负责真正起进程、解析 stream-json、把 provider / model 记到
    工具实例上（``current_call_provider`` / ``current_call_model``），并把
    用量装进 ``result_meta`` 返回。这个替身做同一件事，所以**分派之后的
    每一步都是真的**：``query_json`` → ``_query_json_internal`` →
    ``_resume_or_fresh_session`` → ``_run_interactive_resilient`` →
    ``_record_llm_call`` → ``record_llm_call`` → 台账。

    替身设在**类**上（不是实例上）：验证子 agent 会按自己的
    ``settings.json`` 克隆出一个新的 ``ClaudeCodingTool``，只在实例上换
    的话，克隆体就会去真的拉进程。

    ``meta`` 是这次分派交回来的元数据（生产路径上来自 stream-json 的
    ``result`` 事件）—— 少一个字段，台账里就该少一个值。
    """
    calls: List[Dict[str, Any]] = []

    def _stub(self, *args: Any, **kwargs: Any):
        # 真分派会把这三样记在工具实例上 —— 台账读的就是它们
        # （``coding_tool.py:6850`` 读 ``ANTHROPIC_MODEL``，
        # provider 在选路的那几行定下来）。
        self.current_call_provider = DISPATCH_PROVIDER
        self.current_call_model = DISPATCH_MODEL
        calls.append(
            {
                "session_id": kwargs.get("session_id"),
                "scene": kwargs.get("scene"),
                "resume": kwargs.get("resume"),
            }
        )
        return (_VERDICT_JSON, SESSION_ID, dict(meta))

    monkeypatch.setattr(ClaudeCodingTool, "_run_claude_interactive", _stub)
    return calls


@pytest.fixture
def fake_claude(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """正常的一次分派（替身见 :func:`_install_stub`）。"""
    return _install_stub(monkeypatch, DISPATCH_META)


# ---------------------------------------------------------------------------
# 生产形状
# ---------------------------------------------------------------------------


def _vp() -> Dict[str, Any]:
    """一条验证点（``code_review`` —— 没有确定性 runner，走 LLM 路径）。"""
    return {
        "id": VP_ID,
        "title": f"{VP_ID} 的标题",
        "verification_method": "code_review",
        "expected_result": f"{VP_ID} 的判据",
    }


def _real_tool(project_dir: Path) -> ClaudeCodingTool:
    """真的工具（只把子进程那一步换掉，见 ``fake_claude``）。"""
    return ClaudeCodingTool(cwd=str(project_dir), scene="verification")


def _dispatch_one_vp(
    tool: ClaudeCodingTool, log_dir: Path,
) -> Dict[str, Any]:
    """一次生产形状的 VP 分派。

    执行器 → 子 agent → 工具 → 台账。轮次号由执行器绑（``run()``），
    验证点号由子 agent 绑（``_session_attribution_scope``）—— 两层归因
    都得在这一条链上活着，行里的 ``vp_id`` / ``round`` 才不是 ``null``。

    返回那次分派产出的裁决 —— 分派「跑完了没有」是这条链自己的事实，
    不该靠台账来反推。
    """
    seen: List[Dict[str, Any]] = []

    async def _dispatch(vp_node: Dict[str, Any]) -> Dict[str, Any]:
        agent = VerificationSubAgent(
            method="code_review",
            max_retries=0,
            model_complexity="simple",
            scene="verification",
            plan_id=PLAN_ID,
            registry=None,
        )
        verdict = await agent.run(
            vp_node=vp_node,
            coding_tool=tool,
            log_dir=log_dir,
            project_dir=None,
            plan_id=PLAN_ID,
        )
        seen.append({"verdict": verdict.verdict, "reasons": list(verdict.reasons)})
        return {
            "status": verdict.verdict,
            "reasons": list(verdict.reasons),
            "evidence": {},
        }

    executor = VerificationExecutor(
        verification_plan={"vps": [_vp()]},
        plan_id=PLAN_ID,
        plan_dir=log_dir.parent,
        sub_agent_runner=_dispatch,
        round_no=ROUND_NO,
    )
    asyncio.run(executor.run(max_parallel=1))
    assert len(seen) == 1, f"分派没有跑完：{seen!r}"
    return seen[0]


def _run_round_in_worker(
    tmp_path: Path, tool: ClaudeCodingTool,
) -> int:
    """从 **worker 的入口** 跑一轮 —— 归因得由它绑上。

    生产上验证轮次跑在 ``verification_worker`` 这个子进程里；它自己的
    环境写着计划的名字，而用量台账只认 ``PDT_PLAN_ID``。这一条走的是
    worker 的真实入口（``run_worker``），所以「worker 能不能把计划绑
    上去」这件事是被真的测到的，而不是被假设的。
    """
    plan_dir = tmp_path / "plans" / PLAN_ID
    plan_dir.mkdir(parents=True, exist_ok=True)
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    config = verification_worker.WorkerConfig(
        plan_id=PLAN_ID,
        epoch=1,
        token="tok-vp-usage-ledger",
        plan_dir=plan_dir,
        project_dir=None,
        round=ROUND_NO,
        runner=verification_worker.ROUND_RUNNER,
        seq_start=0,
    )

    def _runner(context: Any) -> Dict[str, Any]:
        return _dispatch_one_vp(tool, log_dir)

    return verification_worker.run_worker(config, _runner)


def _rows() -> List[Dict[str, Any]]:
    """台账里的每一行。"""
    return usage_registry.read_llm_calls(PLAN_ID)


# ---------------------------------------------------------------------------
# 1. 一次 VP 分派 → 恰好一行
# ---------------------------------------------------------------------------


def test_vp_dispatch_writes_exactly_one_row(
    tmp_path: Path, plans_dir: Path, fake_claude: List[Dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一次分派，台账多**恰好一行**，且每个坐标都对。

    这是「下一次 VP dispatch 会不会出现在 ``llm_sessions.jsonl`` 里」那个
    问题的答案：会 —— 靠 worker 入口上的归因绑定 +
    ``coding_tool._record_llm_call`` 这条链。
    """
    monkeypatch.delenv("PDT_PLAN_ID", raising=False)
    tool = _real_tool(tmp_path / "project")
    (tmp_path / "project").mkdir(parents=True, exist_ok=True)

    _run_round_in_worker(tmp_path, tool)

    rows = _rows()
    assert len(rows) == 1, (
        "一次 VP 分派没有在台账里留下恰好一行 —— "
        f"行数是 {len(rows)}: {rows!r}"
    )
    row = rows[0]

    # 归因坐标：验证点号、轮次号 —— 空着的行等于没归因。
    assert row["vp_id"] == VP_ID, row
    assert row["round"] == ROUND_NO, row
    assert row["plan_id"] == PLAN_ID, row

    # 这次分派自己的真值，不是写死的常量。
    assert row["scene"] == "verification", row
    assert row["model"] == DISPATCH_MODEL, row
    assert row["provider"] == DISPATCH_PROVIDER, row
    assert row["session_id"] == SESSION_ID, row
    assert row["ok"] is True, row
    assert row["error"] is None, row

    # 用量与花费：取自分派交回来的元数据。
    assert row["usage"] == DISPATCH_META["usage"], row
    assert row["usage"]["input_tokens"] == 4242, row
    assert row["cost_usd"] == DISPATCH_META["total_cost_usd"], row
    assert row["num_turns"] == DISPATCH_META["num_turns"], row
    assert row["duration_ms"] == DISPATCH_META["duration_ms"], row


def test_vp_dispatch_survives_a_broken_attribution(
    tmp_path: Path, plans_dir: Path, fake_claude: List[Dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """归因坏掉时，分派本身**照跑不误** —— 台账是侧信道，不能反过来害了分派。

    这条钉住「台账坏了不许影响分派」：分派照常**拿到裁决**（子 agent
    把模型的答复解析成了 ``PASSED``），只是这一次没有归因可写。
    """
    monkeypatch.delenv("PDT_PLAN_ID", raising=False)
    tool = _real_tool(tmp_path / "project")
    (tmp_path / "project").mkdir(parents=True, exist_ok=True)

    # 不经过 worker 的入口 —— 模拟「worker 绑不上计划」的那一刻。
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    outcome = _dispatch_one_vp(tool, log_dir)

    # 分派跑完了，而且**解析出了裁决** —— 不是「没抛异常」那种弱断言。
    assert outcome["verdict"] == "PASSED", outcome
    assert fake_claude, "分派根本没发生 —— 这条测试什么也没钉住"


def test_vp_dispatch_records_a_missing_cost_as_null(
    tmp_path: Path, plans_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """分派没报出花费时，台账里写 ``null`` —— **不许编 0**。

    ``0`` 是一个断言：「这次分派没花钱」。而真实情况是「不知道花了多少」。
    两者在报表里长得一模一样，但只有前者会把「没花钱」当真。所以取不到
    就写 ``null``。
    """
    monkeypatch.delenv("PDT_PLAN_ID", raising=False)
    # 这次分派**没有**报出 total_cost_usd（生产上某些 provider 不报）。
    meta = {k: v for k, v in DISPATCH_META.items() if k != "total_cost_usd"}
    _install_stub(monkeypatch, meta)

    tool = _real_tool(tmp_path / "project")
    (tmp_path / "project").mkdir(parents=True, exist_ok=True)
    _run_round_in_worker(tmp_path, tool)

    rows = _rows()
    assert len(rows) == 1, rows
    assert rows[0]["cost_usd"] is None, (
        "取不到花费时写了一个假的 0 —— 报表里它会变成「这次分派没花钱」："
        f"{rows[0]!r}"
    )
    # 其余字段照样在：一次没报花费的分派，不该变成一次没发生的分派。
    assert rows[0]["usage"] == DISPATCH_META["usage"], rows[0]
    assert rows[0]["vp_id"] == VP_ID, rows[0]
    assert rows[0]["round"] == ROUND_NO, rows[0]


# ---------------------------------------------------------------------------
# 2. 负控：归因不上时，账丢得看得见
# ---------------------------------------------------------------------------


def test_unattributable_dispatch_is_counted_not_silently_dropped(
    tmp_path: Path, plans_dir: Path, fake_claude: List[Dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """计划解析不出来时，丢掉的那笔**要进失败计数**。

    2026-12-05..2026-12-09 就是这么瞎的四天：worker 解析不出计划，
    ``record_llm_call`` 静默丢掉每一次分派，而台账看上去和一个「没花过
    钱」的计划一模一样 —— 没有任何地方说「这里本来该有账」。

    所以负控不是「丢不丢」，是「丢得**看不看得见**」。
    """
    monkeypatch.delenv("PDT_PLAN_ID", raising=False)
    tool = _real_tool(tmp_path / "project")
    (tmp_path / "project").mkdir(parents=True, exist_ok=True)

    before = usage_registry.sink_failure_count()

    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    _dispatch_one_vp(tool, log_dir)

    # 确实分派出去了（替身被调用过）。
    assert fake_claude, "分派根本没发生 —— 这条测试什么也没钉住"

    # 台账里没有行（没有计划可写）。
    assert _rows() == [], _rows()

    # 但这一笔丢了**看得见**。
    after = usage_registry.sink_failure_count()
    assert after > before, (
        "归因不上的分派被静默丢掉了：失败计数没有动 "
        f"({before} -> {after})。这正是 2026-12-05..2026-12-09 那四天的"
        "形状 —— 台账看上去像一个没花过钱的计划。"
    )


def test_dispatch_without_session_id_is_counted_not_silently_dropped(
    plans_dir: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """会话号拿不到时，丢掉的那笔**要进失败计数**。

    台账里没有会话号的行对聚合没有意义（CC Switch 那边也匹配不上），
    所以这一笔进不了账本 —— 但它必须**进得了计数器**：看不见的丢账
    和没花过钱长得一模一样。
    """
    monkeypatch.delenv("PDT_PLAN_ID", raising=False)
    before = usage_registry.sink_failure_count()

    with usage_registry.plan_usage_context(plan_id=PLAN_ID, vp_id=VP_ID):
        ok = usage_registry.record_llm_call(session_id=None, scene="verification")

    assert ok is False
    assert _rows() == []
    assert usage_registry.sink_failure_count() > before, (
        "没有会话号的调用被静默丢掉了 —— 失败计数没有动。"
    )


# ---------------------------------------------------------------------------
# 3. worker 的环境：计划必须有一个台账认得的名字
# ---------------------------------------------------------------------------


def test_worker_environment_carries_the_registry_plan_variable() -> None:
    """worker 的环境必须带 ``PDT_PLAN_ID`` —— 台账只认这一个名字。

    2026-12-09 之前的 worker 环境里有 ``PDT_VERIFICATION_PLAN_ID`` 和
    ``PDT_EXECUTOR_PLAN_ID``，**没有** ``PDT_PLAN_ID``：worker 知道自己是
    哪个计划的，台账却读不到 —— 一次分派也没有落账。
    """
    from routes.verification import _verification_worker_env

    env = _verification_worker_env(
        PLAN_ID,
        Path("/tmp") / PLAN_ID,
        None,
        epoch=1,
        token="tok",
        round_number=ROUND_NO,
    )
    assert env.get("PDT_PLAN_ID") == PLAN_ID, (
        "worker 的环境里没有 PDT_PLAN_ID —— 台账在 worker 里读不到计划："
        f"{sorted(env)!r}"
    )
