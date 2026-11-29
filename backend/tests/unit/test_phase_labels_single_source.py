"""相位标签的唯一真源（架构决策点 2 / 测试决策点 3）。

背景
----
同一个相位今天有四份说法：``plan_state.PHASE_LABELS`` 只登记两项，
``notifications/cards.py`` 有 ``_PHASE_LABEL`` 与 ``_EXECUTION_PHASE_LABEL``
两张全量表，``frontend/app.js`` 有 ``phaseLabel()`` 与模板内联的两张互相矛盾
的五项映射；哪一处没命中，接口就回退英文原值。操作者看到的是「同一个相位、
四种说法」。

本任务先把**服务端**的那一张立起来：``PHASE_LABELS`` 覆盖全部
``VALID_PHASES``，``phase_label()`` 是唯一的读取入口，未命中返回「未知阶段」。
后续的接口（任务 13）、飞书卡片（任务 16）、前端（任务 17）都从这张表收敛。

钉死的性质
----------
* **L-U01** ``VALID_PHASES`` 里每个相位在 ``PHASE_LABELS`` 都有非空的中文标签；
* **L-U02** ``assert_phase_labels_complete()`` 在导入期不抛；给它一份缺项的
  副本则抛 ``AssertionError``（证明这个校验不是空转）；
* **L-U03** 已知相位返回中文标签；未知相位返回「未知阶段」，且返回值里
  不含裸英文原值；
* **L-U04** 标签值不得等于相位键（防止把英文原值抄进表里）；
* **L-U05** ``None`` / 空串 / 非字符串输入返回「未知阶段」，不抛异常；
* **L-U06** 补全标签表**不得**改列表的桶 —— 标签表是**展示**词汇，
  列表的 ``status`` 是**列表**词汇（桶）；两套词汇绑在一起，一次标签表补全
  就变成一次静默的列表词汇迁移。

边界
----
* ``phase_label`` **不**拼原始值 —— 「中文标签（原始相位）」是展示层
  ``formatPhase`` 的活，服务端只给标签；提前拼接会让接口里同时出现两套
  拼法（标签里带括号、标签里不带括号）。
* ``CREATION_PHASES`` 是调度视野过滤用的**创建相位集合**，与标签表是两件
  事：它回答「这个相位算不算还没开始做事」，不回答「这个相位叫什么」。
* 标签表**不**决定列表的桶：桶是列表自己的词汇（``plan_status`` 的
  ``listing_status_bucket()`` 按相位派生，``routes/plans.py`` 的
  ``_EXPLICIT_BUCKET_PHASES`` 只作兜底）。把「这个相位有没有标签」当成
  「该不该起同名桶」，标签表补全就会变成一次静默的列表词汇迁移。

写法
----
本文件全程用 ``plan_state.<名字>`` 取值，而不是在模块头 ``from plan_state
import ...``：模块头导入在符号还不存在时会让整个文件**收集期报错**，那样
「测试是红的」这件事就看不出是缺哪个性质；逐个属性访问则让每个用例各自
报出自己的失败原因。
"""

from __future__ import annotations

import re

import pytest

import plan_state

#: 一个标签必须含至少一个汉字 —— 「中文标签」是这个契约的一部分，
#: 英文标签会让页面把英文原值显示出来（那正是要消灭的失败形态）。
_HAS_HAN = re.compile(r"[一-鿿]")


def test_every_valid_phase_has_label():
    """L-U01：``VALID_PHASES`` 的每一项都有非空中文标签。

    漏掉一项的后果不是「这一项没标签」，而是「这一项在某一处显示成了英文
    原值」—— 而显示成什么取决于哪张表先被问到，于是同一个相位在不同页面
    有不同的说法。这条不变量把那种漏项挡在导入期。
    """
    labels = plan_state.PHASE_LABELS
    valid_phases = plan_state.VALID_PHASES

    missing = [
        phase for phase in valid_phases if not str(labels.get(phase) or "").strip()
    ]
    assert not missing, (
        f"这些相位没有中文标签：{missing}；新增相位必须同时在 PHASE_LABELS 里登记"
    )

    for phase in valid_phases:
        label = labels[phase]
        assert _HAS_HAN.search(label), (
            f"相位 {phase!r} 的标签必须含中文；实际是 {label!r}"
        )


def test_unknown_phase_returns_chinese_fallback():
    """L-U03 / L-U05：未命中返回「未知阶段」，且不拼原始值、不抛异常。

    「中文标签（原始相位）」的括号是**展示层**的活：服务端只给标签，原始
    值由 ``formatPhase`` 拼进去。服务端提前拼，两处就会各拼一次。
    """
    unknown_label = plan_state.UNKNOWN_PHASE_LABEL
    phase_label = plan_state.phase_label

    assert unknown_label == "未知阶段", (
        f"兜底标签必须是「未知阶段」；实际是 {unknown_label!r}"
    )

    assert phase_label("no_such_phase") == unknown_label, (
        "未知相位必须返回「未知阶段」"
    )
    assert "no_such_phase" not in phase_label("no_such_phase"), (
        "返回值里不得拼进原始相位值 —— 那是展示层 formatPhase 的活"
    )

    # 已知相位返回它的中文标签，不返回英文原值。
    assert phase_label("verification_running") == "验证中", (
        "verification_running 的标签必须是「验证中」；实际是 "
        f"{phase_label('verification_running')!r}"
    )

    # 非字符串、空串、None：返回兜底标签，不抛未捕获异常。
    for bad in (None, "", 0, 123, [], {}, object()):
        assert phase_label(bad) == unknown_label, (
            f"输入 {bad!r} 必须返回「未知阶段」"
        )


def test_assert_detects_missing_label(monkeypatch):
    """L-U02：完整性校验对缺项必须失败 —— 证明它不是空转。

    两种传法都要成立：把缺项的副本直接传进去，或者把模块里的表换成那份
    副本再调用。前者证明「这份表不完整」，后者证明「校验读的是模块里那张
    表」—— 导入期真正执行的就是后者。
    """
    # 当前这张表是完整的：不抛。
    plan_state.assert_phase_labels_complete()

    incomplete = dict(plan_state.PHASE_LABELS)
    victim = plan_state.VALID_PHASES[0]
    incomplete.pop(victim)

    with pytest.raises(AssertionError):
        plan_state.assert_phase_labels_complete(incomplete)

    monkeypatch.setattr(plan_state, "PHASE_LABELS", incomplete)
    with pytest.raises(AssertionError):
        plan_state.assert_phase_labels_complete()


def test_creation_phases_are_subset():
    """创建相位集合必须是相位词汇的子集，且是显式枚举的 16 项。

    它回答的是「这个相位算不算还没开始做事」，与标签表是两件事：一个相位
    有标签不代表它是创建阶段（``queued`` 有标签，也是调度器的收件箱）。
    """
    creation_phases = plan_state.CREATION_PHASES
    valid_phases = plan_state.VALID_PHASES

    assert isinstance(creation_phases, frozenset), (
        f"创建相位集合必须是 frozenset；实际是 {type(creation_phases).__name__}"
    )
    assert creation_phases <= set(valid_phases), (
        "创建相位集合里出现了 VALID_PHASES 之外的相位："
        f"{sorted(creation_phases - set(valid_phases))}"
    )
    assert len(creation_phases) == 16, (
        f"创建相位集合必须是 16 项；实际是 {len(creation_phases)} 项："
        f"{sorted(creation_phases)}"
    )


def test_label_value_never_equals_key():
    """L-U04：标签值不得等于相位键。

    值等于键等于把英文原值抄进表里 —— 那这张表等于没建，页面照样显示
    ``verification_running``。
    """
    offenders = [
        (phase, label)
        for phase, label in plan_state.PHASE_LABELS.items()
        if label == phase
    ]
    assert not offenders, (
        f"这些相位的标签等于它自己的相位码：{offenders}"
    )


# ---------------------------------------------------------------------------
# L-U06：唯一真源的表是**展示**词汇；列表的桶是**列表**词汇
# ---------------------------------------------------------------------------


def _seed_routing_phase(plan_id: str, phase: str) -> None:
    """Write the routing row the production route reads as the phase authority."""
    from server import _state_db_path
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate
    from state_machine.repositories.routing_repository import RoutingRepository

    conn = open_db(_state_db_path(None))
    try:
        migrate(conn)
        repo = RoutingRepository(conn)
        if repo.find(plan_id) is None:
            repo.insert(plan_id, phase)
    finally:
        conn.close()


def _drop_routing_phase(plan_id: str) -> None:
    """Remove the routing row again — it lives in the session database."""
    from server import _state_db_path
    from state_machine.db.connection import open as open_db
    from state_machine.db.schema import migrate

    conn = open_db(_state_db_path(None))
    try:
        migrate(conn)
        conn.execute(
            "DELETE FROM plan_routing WHERE plan_id = ?", (plan_id,)
        )
        conn.commit()
    finally:
        conn.close()


def test_label_table_completion_does_not_move_the_listing_buckets(
    monkeypatch, tmp_path
):
    """L-U06：补全标签表不得改列表的桶。

    唯一真源的那张表是**展示**词汇（覆盖全部相位）；列表的 ``status`` 是
    **列表**词汇（桶）。这两套词汇一旦绑在一起，每给一个相位补一个标签，
    所有既有计划的桶就跟着换词 —— 一次标签表补全变成一次静默的列表词汇
    迁移。

    这里的相位**有**稳定标签（``verification_running`` → 「验证中」），但桶
    不是从标签推出来的：桶由**相位**推出（``plan_status`` 的
    ``listing_status_bucket()``：``verification_running`` → ``running``），
    显示标签走唯一真源的新表。同一行里两个字段各说各的话 —— 桶说「这条计划
    现在是什么」，标签说「这个相位叫什么」。

    这条性质钉的是**读路径**：``GET /api/plans`` 走生产路由，不是直接调
    内部函数。
    """
    from fastapi.testclient import TestClient

    from server import app, invalidate_plans_cache

    plan_id = "phase-label-bucket-decoupling"
    monkeypatch.setattr("server.PLANS_DIR", tmp_path / "plans")
    (tmp_path / "plans").mkdir(parents=True, exist_ok=True)
    invalidate_plans_cache()

    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text("[]", encoding="utf-8")
    _seed_routing_phase(plan_id, "verification_running")

    try:
        response = TestClient(app).get("/api/plans")
        assert response.status_code == 200, response.text
        entries = {e["id"]: e for e in response.json()}
        assert plan_id in entries, entries
        entry = entries[plan_id]

        # 展示面走唯一真源：标签是「验证中」，不再是英文原值。
        assert entry["current_phase_label"] == "验证中", entry
        # 桶跟相位走，不跟标签走：桶是列表词汇（「running」），
        # 标签是展示词汇（「验证中」）—— 补一次标签表不该挪动桶。
        assert entry["status"] == "running", (
            "补全标签表不得改列表的桶 —— 桶由相位推出"
            "（``verification_running`` → ``running``），不由「这个相位有没有"
            f"展示标签」决定；实际是 {entry.get('status')!r}"
        )
        # 相位列照旧说相位自己的话。
        assert entry["current_phase"] == "verification_running", entry
    finally:
        _drop_routing_phase(plan_id)
        invalidate_plans_cache()


def test_a_labelled_runtime_phase_is_not_bucketed_by_its_own_name(
    monkeypatch, tmp_path
):
    """L-U06 的另一半：**有标签 ≠ 有同名桶**。

    ``executing`` 是**运行相位** —— 它描述的是「执行器此刻在跑这条计划」这个
    **过程**，不是计划留下的产物。一条没有执行记录的计划不可能正在执行，
    读路径会用产物启发式把它判回 ``queued``（既有契约见
    ``tests/unit/test_plans_listing_run_state.py``）。桶必须跟着那个判定走。

    标签表补全之后 ``executing`` 也有了稳定标签（「执行中」）。若桶的判据
    是「这个相位有没有标签」，这条计划就会开始自称 ``executing`` ——
    桶与相位列说的不是同一件事，而相位列刚刚才把它从 ``executing`` 判回来。
    """
    from fastapi.testclient import TestClient

    from server import app, invalidate_plans_cache

    plan_id = "phase-label-runtime-bucket"
    monkeypatch.setattr("server.PLANS_DIR", tmp_path / "plans")
    (tmp_path / "plans").mkdir(parents=True, exist_ok=True)
    invalidate_plans_cache()

    plan_dir = tmp_path / "plans" / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / "tasks.json").write_text("[]", encoding="utf-8")
    _seed_routing_phase(plan_id, "executing")

    try:
        response = TestClient(app).get("/api/plans")
        assert response.status_code == 200, response.text
        entries = {e["id"]: e for e in response.json()}
        assert plan_id in entries, entries
        entry = entries[plan_id]

        # 桶跟着产物启发式走，不跟着标签表走。
        assert entry["status"] == "queued", (
            "有标签不等于有同名桶 —— 桶是列表词汇；实际是 "
            f"{entry.get('status')!r}"
        )
        # 相位列同样不自称执行中：没有执行记录的计划不在执行中。
        assert entry["current_phase"] != "executing", entry
        # 两个字段说的是同一件事。
        assert entry["current_phase"] == entry["status"], entry
    finally:
        _drop_routing_phase(plan_id)
        invalidate_plans_cache()
