"""plan 级统一生命周期门面：按实时状态分派（R11）。

背景
----
停一个计划要停哪一层，取决于**当下**谁在跑：执行轮次在跑就停执行，验证
轮次在跑就停验证。这两个判断都在 ``server`` 里（``_plan_execution_in_flight``
与 ``_is_verification_in_flight``），**进程外复制不了** —— 外部系统手上
没有那份进程内状态。于是每个调用方都自己写一遍分支，写漏一次就是
「停了执行，验证却接着跑」。

本模块把那次分支收进进程内：调用方只说「停这个计划」，门面按**实时
状态**决定派给谁。既有 stop 端点是同步 ``def``，直接调用即可。

分派顺序
--------
1. 验证在飞 → ``stop_verification(plan_id)``；
2. 否则执行在飞 → ``stop_execution(plan_id, discard=False)``；
3. 否则**执行行还说着「在跑」且那个 pid 还活着**（重启之后留下的孤儿，
   这个进程没有它的句柄）→ 把它停到 ``stopped``（不派发处理器），再按
   requeue 处理；
4. 否则什么都不派发（idle），相位保持原样。

验证优先于执行。一个计划同时被验证轮次与执行轮次占用是**异常态**
（``detail='both'``），但真到了那一步必须先停验证 —— 验证是外层循环，
它不停就会在执行被停之后又拉起新一轮。

三条硬约束
----------
* **进程内直接调用处理器**。禁止 httpx / requests：那会把「同进程按
  实时状态分派」退化成「同进程发 HTTP 请求」，状态判断又变成两套，
  而且 HTTP 调用会额外背上服务自身的重试与超时语义。
* **不捕获处理器异常**。处理器抛什么（``HTTPException`` / 409 / 400）
  就原样抛给调用方：调用方要的是真实的状态码，而不是被门面换成一个
  含糊的 500。
* **未知计划抛既有 ``PlanNotFoundError``**，不吞成「什么都没发生」——
  吞掉之后调用方会以为「停了」，而实际上什么都没停。

两个相位
--------
``stop_plan`` 返回两个相位，因为「停到哪儿」和「调用方最终看到什么」在
requeue 下会分叉：

* **停泊相位（``berth_phase``）** —— 停完之后计划停在哪儿。派发了处理器
  就是 ``'stopped'``（把相位停到那儿是处理器与后台层的事，门面不自己改
  相位）；idle 时是当前相位 —— 没有东西可停，相位原样不动。
* **最终相位（``final_phase``）** —— 调用方最终看到的相位。停了不迁回
  就是 ``'stopped'``；迁回成功是 ``'queued'``；迁移失败回落 ``'stopped'``；
  停止仍在进行（相位 ``user_stopping``）而 requeue 已经请求时，报的是
  **要交付的目标相位** ``'queued'`` —— 迁移由后台层在静默之后完成。

requeue
-------
``requeue=True`` 时，计划在停完之后要回到等待相位 ``queued``。那条
``stopped → queued`` 的边由状态机承担，门面只发起迁移。

**迁移发生在静默之后**（PRD G3 / T3）。停是一个过程：处理器把相位停在
``user_stopping``（停止仍在进行），后台监督者清扫完进程树之后才把它翻到
``stopped``。``user_stopping`` 没有指向 ``queued`` 的边，硬发只会撞上一条
**被吞掉**的 ``ValueError`` —— 意图静默消失，计划再也回不了队列。所以：

* 门面在**派发之前**把 requeue 意图记下（``stop_state.arm_requeue``），
  停完之后读一次相位：相位还在 ``user_stopping`` 时**不发起**迁移，把
  意图留给后台层（``routes/execution.py`` 的 ``_finalize_execution_stop``
  在静默窗口之后交付它），``final_phase`` 报的是**要交付的目标相位**；
* 相位已经是 ``stopped`` / ``failed``（旧路径：处理器同步把相位停好了）
  → 当场迁回，行为一字不变。

五条边界：

* **idle 忽略 requeue** —— 没有在跑的东西就没有可停的。把一个 idle 的
  计划塞进队列等于凭空多出一个待执行的计划。
* **只停验证时这一轮不交付** —— 验证侧的相位表里没有指向 ``queued`` 的
  边。记一条 WARNING 点名计划说没交付，``detail`` 里也不许出现
  ``'+requeue'``：迁移没发生却宣称迁回，是谎报。
* **迁移失败不外抛** —— ``transition_to`` 抛 ``ValueError`` 时记一条
  warning，最终相位回落 ``'stopped'``。stop 本身是成功的，「没进队列」
  不是 stop 的失败：让它冒泡会把一次成功的停变成 500。
* **checkpoint 只读回显** —— 读 ``read_pause_checkpoint(plan_dir)`` 把它
  带回来，但**不消费、不删除**：恢复是恢复路径的事。
* **迁回之后清掉执行行的终态裁决** —— 迁回只动了**路由相位**；执行行上
  那条 ``stopped`` 是 stop 写的，没有跟着清。计划列表的终态判定读**两个**
  裁决，于是两个裁决互相矛盾：相位是 ``queued``（非终态），执行裁决是
  ``stopped``（终态）—— 计划被列表过滤掉，用户点了「重新排队」，卡片却
  从页面上消失了。见 ``_clear_terminal_exec_verdict``。

门面不替处理器改相位：停到哪儿是处理器的事。

裁决：停到底有没有停成
----------------------
门面派发完处理器之后**不假设**停成了 —— 处理器知道进程到底死没死透
（``routes/execution.py`` 的 stop 响应里带着 ``status``；杀不掉时它是
``kill_incomplete``，并把幸存的 pid 一起带回来）。

* **``kill_incomplete`` → 不算停**：相位一个字节都不动，不写 checkpoint，
  不迁回队列。相位说「stopped」而进程还在跑，是同一个谎的高一级版本：
  slot 被提前释放，第二个执行器接手同一个计划。
* **幸存的 pid 写进一条 WARNING** —— 操作员要看得见「到底是谁没死」。
* **处理器没给结论（返回 ``None``）→ 照旧当成停成了**：结论缺失不是
  「没停成」—— 那会让每一次停止都变成一次谎报。

孤儿执行行
----------
进程重启之后，执行行还说着「在跑」，那个进程确实也还活着，但**这个进程
没有它的句柄**（句柄随进程一起没了）。门面原来走 idle 分支：相位一字节
不动，计划既没真停也没回队列 —— 一个还在跑的计划在队列里排着号，谁也
不知道它还在跑。

这一支的判据是**执行行 + pid 探针**：行上说 ``running`` 且行上的 pid 还
活着（``plan_scheduler.facts`` 的 ``_pid_is_alive``），才是孤儿。行不存
在、不是 ``running``、或者 pid 已经没了 → 不是孤儿，走 idle 原路径。

孤儿被停到 ``stopped``（``detail='orphan_stop'``），再按 requeue 处理；
停不下去（迁移被拒）时按 idle 返回 —— 相位原样不动。

start
-----
启动要回到**此刻该跑的那一侧**：谁在跑就派给谁，都不在跑就按当前相位
决定。这与 stop 用的是**同一套**判据 —— 门面存在的意义就是「外部只说
『启动 p1』，不需要知道此刻跑的是执行还是验证」。

检查点仍然参与，但只参与一件事：**恢复了什么**（恢复到哪一轮、哪些任务
被打断/没做完）。它**不决定派给谁**：一份磁盘上的旧检查点说的是「上次
停下来时在跑什么」，那不是「此刻该跑什么」。

分派顺序
--------
1. **验证在飞** → ``start_verification(plan_id, ...)``；
2. **执行在飞** → ``start_execution(plan_id, ...)``；
3. **都不在飞** → 按当前相位：验证子机器的相位
   （:data:`VERIFICATION_START_PHASES`）→ 验证侧，其余 → 执行侧；终态
   ``failed`` 这一格两边共用（验证失败与执行失败落在同一个相位上），
   问那一侧自己的记录；
4. 纯验证分支的计划（目录里只有验证计划书）→ 验证侧。

**绝不能把验证的检查点交给 ``start_execution``**：执行侧只认
``execution`` 那一种 kind，拿到验证的检查点会当成「没有检查点」—— 恢复
退化成全新执行，还会误判「缺 project_dir」（验证的恢复不需要它）。

**恢复 ≠ 终止。** 一份 ``reason='verification_terminal'`` 的检查点说的
是「验证这一轮**结束**了」，不是「这一轮被打断了」：下一次启动是**新的
一轮**，不是把已经结束的那一轮捡起来继续跑。判据只有一处
（``pause_state.is_resume_point``），门面与验证侧读的是同一个函数。

三条边界：

* **检查点在派发之前读** —— 被派发的那一侧启动成功后会把检查点退休掉
  （验证 / 执行各自 retire 自己写的那份），派发之后再读就只剩 ``None``。
* **门面不自己编错误** —— 缺 ``project_dir`` 那个 400 由
  ``start_execution`` 说，门面原样透传。
* **拒绝也要说出来** —— start 侧的处理器对冲突（409 / 410）是**返回**一个
  错误响应而不是抛异常；门面把它还原成异常，免得对外谎报「已派发」。

pause 与 requeue
----------------
调度器要的两件事也收在这个门面上，而它们走的都是**合法**的边 ——
不新增相位、不改 CAS 语义：

* ``pause_plan`` —— **在跑** → 既有 ``stop_plan(requeue=False)``；
  **排队中** → 既有合法边 ``queued → stopped``（``plan_state`` 的边表
  里那一行），并且把队列行删掉。
* ``requeue_plan`` —— **停住 / 失败** → 既有合法边 ``stopped → queued`` 与
  ``failed → queued``（复用 ``_requeue_to_queued``）。

**暂停意图先落库。** ``pause_plan`` 在动手停**之前**把意图写进
``plan_dir/pause_intent.json``（``reason='user_pause'``）：动手停的那个
进程可能紧接着就被杀掉，落库必须排在它前面 —— 否则修复轮读到的是空的
意图，把「用户暂停」与「崩溃」一律写成 failed。落库失败时**不动手停**
（``detail='pause_intent_write_failed'``）：停完之后没有证据的意图，等于
把一次崩溃说成一次暂停。``requeue_plan`` 成功后把意图清掉 —— 暂停已经
兑现，那份「有人要停它吗」的记录问完了。

两条边都由状态机承担，门面只发起迁移：合法性查的是状态机那两张边表，
门面不自己判断「这条边存不存在」——自己判断就是一份会漂移的边表副本。

**一处例外（2026-11-17）：``post_processing``。**
``requeue_plan`` 的入口相位集合额外接受 ``post_processing``，状态机那边
同步加了 ``post_processing → queued`` 那条边 —— 这是本模块**唯一**一处
「新增边」。

为什么它是例外而不是「又一条既有边」：收尾阶段是**后来新增**的相位，
而 ``stopped → queued`` / ``failed → queued`` 那两条边与门面的入口集合
都是在它之前写好的 —— 于是「收尾中的计划被人回答之后回到队列」这条出路
压根不存在。PRD A9 要求「等待期间不占执行槽位；**唤醒后重新排队**」：
等待中的计划不占槽位成立，但收尾中的计划被人工回答之后若回不到队列，
就永远拿不到槽位 —— 唤醒后重新排队就没有实现。回答走的正是这条既有唤醒
路径（普通回答 → ``submit_command("resume")`` → ``requeue_plan``），所以
入口相位集合必须认它。

集合只多这一个名字：``executing`` / ``completed`` /
``verification_running`` 等等仍然是冲突 —— 入口集合没有被放宽成「任何
相位都能 requeue」。

冲突
----
两件不同的事都叫「冲突」，这里把它们分开：

* **相位前提不成立**（这个操作对这个相位没有边）—— 是**返回**，不是抛
  异常：调用方要的是「没成」加上「它现在在哪儿」，而不是一个 500。
  结果的 ``detail`` 是 ``'conflict'``、``ok`` 是 ``False``，两个相位都
  还是计划原来所在的那个相位 —— 冲突不改相位。
* **CAS 冲突**（行在读与写之间被别的手改了）—— 照既有语义往外抛
  ``ConflictError``：调用方按既有说法报成 409，而且**不重试** —— 重试
  就是拿自己的写入盖掉别人的。

结果类型的形状是**冻住的**：``LifecycleResult`` 恰好六个字段，因为两个
生命周期端点原样拿它当响应体，仓库另一侧的消费者按那六个键解析
（``docs/development/cross-repo-contract.md`` §1.3）。``ok`` 与 ``phase``
是那六个字段的**只读视图**，不是两个新字段 —— 多一个字段就是响应体里
多一个别人没准备过的键。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

# 既有异常，不新造：未知计划沿用状态机里那一个（``plan_routing`` 层的
# ``PlanNotFoundError``），这样调用方要区分「计划不存在」与「CAS 前提
# 不成立」时不必认识本模块。
from state_machine.repositories.routing_repository import PlanNotFoundError

# 相位的唯一真相是状态机（``server.PlanState`` 就是这个类）。直接 import
# 它而不是绕道 ``server``：``server`` 是应用进程，``plan_state`` 是叶子
# 模块，门面读相位不需要把整个应用拖进来。
from plan_state import PlanState

# 「在等人」的相位只有一套说法（``queued``，``ready`` 是它的历史别名）。
# 读哪一行是等待相位由这个模块说了算 —— 门面不自己判一次「ready 算不算」。
from phase_vocabulary import is_waiting_phase

# 暂停意图（``pause_intent.json``）的写与清。门面在**动手停之前**先把
# 意图落库（见 ``pause_plan``）：动手停的那个进程可能紧接着就被杀掉，
# 落库必须排在它前面。
#
# 按模块取（``pause_state.write_pause_intent``）而不是按名字取，是为了让
# 「这两个名字来自哪一层」在代码里一眼看得出来。
import pause_state

# checkpoint 只读回显，不消费（见模块 docstring）。
from pause_state import read_pause_checkpoint

# 「这一份检查点是不是**恢复点**」的判据只有一处（``pause_state``）：
# 一份检查点说「工作被打断了」，一份说「工作到终态了」—— 后者不是可
# 恢复的东西。门面与验证侧读的是同一个函数，两边不会给出不同的答案。
from pause_state import is_resume_point

# 相位的归一化：历史别名（``verification_rerunning`` 之类）在读路径上
# 归到它现在的名字。门面读到的相位要跟状态机读到的是同一个相位，否则
# 一次历史数据的读取就会把一条计划派给错误的一侧。
from plan_state import normalize_phase

logger = logging.getLogger(__name__)

#: 冲突结果的 ``detail`` 取值：相位前提不成立，操作没有发生，相位原样
#: 不动。沿用既有结果里 ``'idle'`` 那一种形状 —— 不是动作，是「没做成
#: 什么」。
CONFLICT_DETAIL = "conflict"

#: 处理器说「没杀干净」时结果里的 ``detail``（处理器那边的
#: ``routes.execution.STOP_STATUS_KILL_INCOMPLETE`` 是同一个名字）。
#:
#: 进程还活着就不算停：相位一个字节都不动，也不迁回队列。
KILL_INCOMPLETE_DETAIL = "kill_incomplete"

#: 孤儿执行行被停到 ``stopped`` 时结果里的 ``detail``。请求了 requeue 时
#: 追加 ``'+requeue'``（与既有那几种 detail 同一个形状）。
ORPHAN_STOP_DETAIL = "orphan_stop"

#: 暂停意图落库失败时结果里的 ``detail``。
#:
#: 暂停没停成，而且**什么都没停**：执行器还在跑，只是没有人知道有人要
#: 停它。它不是冲突 —— 相位前提是成立的，是磁盘不配合 —— 所以它有自己
#: 的名字，而不是蹭 ``conflict`` 那一个。
PAUSE_INTENT_WRITE_FAILED_DETAIL = "pause_intent_write_failed"

#: 这些相位说明这条计划的活是**验证**的活 —— 下一轮该跑的是验证。
#:
#: 它们是验证子机器（``plan_state.VERIFICATION_PHASE_TRANSITIONS``）的那
#: 几个相位，外加验证分支自己的计划书评审门：
#:
#: * ``verification`` —— 在等验证；
#: * ``verification_running`` / ``verify_first_pass`` / ``verify_recheck``
#:   —— 一轮验证正在跑；
#: * ``verification_repairing``（历史别名 ``verification_rerunning``）——
#:   修复轮在跑；
#: * ``verification_plan_review`` —— 验证分支的计划书评审门；
#: * ``verification_failed`` / ``verification_loop_stopped`` —— 验证到
#:   终态、活没干完：欠的是**新的一轮验证**；
#: * ``verification_passed`` —— 验证已经过了：这条相位属于验证子机器，
#:   派给验证侧，验证侧自己的相位门禁会说了算。
#:
#: 其余相位（工作流相位、``queued``、``executing``、终态 ``failed`` /
#: ``stopped`` / ``completed``）是**执行**的活。
#:
#: 注意 ``failed`` 这一格：验证失败与执行失败共用一个相位，所以相位在
#: 这一格上**分不出**是哪一侧失败的。这一格问那一侧自己的记录
#: （:meth:`PlanLifecycleService._verification_ended`）：验证自己的状态说
#: 「我到终态了、活没干完」，欠的就是新的一轮验证；否则派给执行侧。
VERIFICATION_START_PHASES = frozenset({
    "verification",
    "verification_running",
    "verify_first_pass",
    "verify_recheck",
    "verification_repairing",
    "verification_rerunning",
    "verification_plan_review",
    "verification_passed",
    "verification_failed",
    "verification_loop_stopped",
})

__all__ = [
    "CONFLICT_DETAIL",
    "KILL_INCOMPLETE_DETAIL",
    "LifecycleResult",
    "ORPHAN_STOP_DETAIL",
    "PAUSE_INTENT_WRITE_FAILED_DETAIL",
    "PlanLifecycleService",
    "PlanNotFoundError",
    "StartPlanSpec",
]


@dataclass
class StartPlanSpec:
    """一次「启动这个计划」的参数。

    字段**全部可选**：缺什么由被派发的那一侧按它自己的规矩补。

    * ``project_dir`` —— 执行侧的工作目录。**全新执行必须带**（没有检查点
      时它没有别处可取）；恢复执行时检查点里的目录优先，请求体里的这份
      只是兜底。
    * ``tool`` —— 编码工具（``claude`` / ``opencode`` / ``vendor-c``）。
    * ``max_rounds`` —— 验证轮次预算（只对验证侧有意义）。
    * ``sync_targets`` —— 下游通知落点（只对执行侧有意义）。``None`` 是
      「用默认」，``[]`` 是「不推给任何落点」。
    * ``force`` —— 验证侧「已有报告也重跑」（只对验证侧有意义）。
    * ``auto_fix`` —— 验证侧「这一轮要不要自己修」（只对验证侧有意义）。
      门面带着它，是为了门面**不丢字段**：走门面的调用方能表达的，走了
      历史端点的调用方也能表达。
    """

    project_dir: Optional[str] = None
    tool: Optional[str] = None
    max_rounds: Optional[int] = None
    sync_targets: Optional[List[str]] = None
    force: bool = False
    auto_fix: Optional[bool] = None


@dataclass
class LifecycleResult:
    """一次生命周期操作的结果。

    字段与含义：

    * ``plan_id`` —— 被操作的计划。
    * ``dispatched`` —— 实际派给了谁（``'verification'`` / ``'execution'``），
      没有派发给任何人时是 ``None``（idle）。
    * ``berth_phase`` —— 停泊相位：这次操作之后计划停在哪儿。stop 派发了
      处理器就是 ``'stopped'``；idle 时是当前相位；start 派发执行是
      ``'queued'``（等待相位），派发验证是 ``'verification'``。
    * ``final_phase`` —— 最终相位：调用方最终看到的相位。``'queued'`` 只在
      requeue 成功时出现；迁移失败回落 ``'stopped'``；start 之后是
      ``'executing'`` / ``'verification_running'``（已经在跑）。
    * ``checkpoint`` —— 恢复点；本模块不消费它，只回显。idle 时是
      ``None`` —— 那个计划现在没有被打断过。start 侧回显的是**派发之前**
      读到的那一份（派发之后它已经被那一侧退休掉了）。
    * ``detail`` —— 这次分派的具体动作（``'stop_verification'`` /
      ``'stop_execution'`` / ``'both'`` / ``'idle'``；start 侧是
      ``'start_verification(resume)'`` / ``'start_execution(resume)'`` /
      ``'start_execution(fresh)'``；pause / requeue 侧是
      ``'pause_queued'`` / ``'requeue'`` / ``'conflict'``）。stop 侧还有
      两个**裁决**：``'kill_incomplete'``（进程还活着，不算停）与
      ``'orphan_stop'``（孤儿执行行被停到了 ``stopped``）。pause 侧还有
      一个**没做成**：``'pause_intent_write_failed'``（暂停意图没能落库，
      所以什么都没停）。请求了 requeue 时追加 ``'+requeue'``（如
      ``'stop_execution+requeue'``）—— 它说的是**动作**，最终相位落在
      哪儿看 ``final_phase``。

    **字段恰好六个**：两个生命周期端点原样拿这个 dataclass 当响应体，
    仓库另一侧的消费者按那六个键解析
    （``docs/development/cross-repo-contract.md`` §1.3）。多一个字段就是
    响应体里多一个别人没准备过的键。

    两个**只读视图**（不是字段，不进响应体）：

    * ``phase`` —— ``final_phase`` 的另一个名字。
    * ``ok`` —— 这次操作做成了没有。冲突（``detail`` 是 ``'conflict'``）
      与「暂停意图没能落库」（``detail`` 是
      ``'pause_intent_write_failed'``）时是 ``False``，其余是 ``True``。
    """

    plan_id: str
    dispatched: Optional[str]
    berth_phase: str
    final_phase: str
    checkpoint: Optional[Dict[str, Any]]
    detail: str

    @property
    def phase(self) -> str:
        """调用方最终看到的相位 —— ``final_phase`` 的另一个名字。

        两个名字说的是同一件事，所以这里给的是**只读别名**而不是第二个
        字段：两个可以各写各的字段，就是两份会漂移的真相。
        """
        return self.final_phase

    @property
    def ok(self) -> bool:
        """这次操作**做成了没有**。

        两种「没做成」：

        * **冲突**（相位前提不成立）—— 那时两个相位都还是计划原来所在的
          那个相位（冲突不改相位）。
        * **暂停意图落库失败**（``detail`` 是
          ``'pause_intent_write_failed'``）—— 暂停没停成，而且**什么都
          没停**：执行器还在跑，只是没有人知道有人要停它。它不是冲突
          （相位前提是成立的，是磁盘不配合），所以它有自己的名字。

        其余是 ``True``。

        这是**视图**不是字段：``detail`` 已经说了是不是失败，再加一个
        字段就是给响应体多加一个键。
        """
        if self.detail.startswith(CONFLICT_DETAIL):
            return False
        return self.detail != PAUSE_INTENT_WRITE_FAILED_DETAIL


class PlanLifecycleService:
    """plan 级生命周期门面（进程内，按实时状态分派）。

    两个方向：

    * ``stop_plan`` —— 按**实时状态**决定停执行还是停验证；
    * ``start_plan`` —— 按**实时状态**（谁在跑）加**当前相位**决定跑
      执行还是跑验证。

    门面本身**不持有状态**：它每次调用都重新读一次进程内的实时状态
    （谁在跑）或磁盘上的当前相位，所以「谁在跑」永远是调用那一刻的
    答案，而不是缓存下来的旧答案。检查点仍然参与 start，但它只决定
    **恢复了什么**，不决定派给谁。
    """

    # ------------------------------------------------------------------
    # stop
    # ------------------------------------------------------------------

    def stop_plan(self, plan_id: str, requeue: bool = False) -> LifecycleResult:
        """按实时状态把「停这个计划」派给验证或执行。

        两种「没停成」的答案：

        * ``detail='kill_incomplete'`` —— 处理器说进程还活着（幸存者的 pid
          写进一条 WARNING）。相位原样不动，不写 checkpoint，不迁回队列。
        * ``detail='orphan_stop'`` —— 这个进程没有那个执行的句柄，但执行行
          还说着「在跑」且那个 pid 还活着。相位被停到 ``stopped``，再按
          requeue 处理（停不下去时按 idle 返回）。

        :param plan_id: 目标计划。
        :param requeue: 停完之后是否把计划迁回等待相位（``queued``）。
            idle 时被忽略（没有东西可停，也就没有「停完之后」可言）；
            ``kill_incomplete`` 时也被忽略（进程还活着，迁回队列等于把
            一个还在跑的计划排进下一次执行）。
        :return: :class:`LifecycleResult`。
        :raises PlanNotFoundError: 计划不存在。
        :raises fastapi.HTTPException: 处理器抛出的异常原样透传。
        """
        import server as _server
        import stop_state

        plan_dir = _server._plan_dir(plan_id)
        if not plan_dir.exists():
            raise PlanNotFoundError(plan_id)

        verification_alive = self._verification_alive(plan_id)
        execution_alive = self._execution_alive(plan_id)
        # 处理器的**结论**。它是 ``None``（旧假实现）或一个 dict；只有
        # 结论说了「没杀干净」，门面才敢说「没停成」。
        verdict: Any = None

        if verification_alive:
            self._stop_verification(plan_id)
            dispatched = "verification"
            detail = "stop_verification"
            if execution_alive:
                # 异常态：两边都在飞。验证是外层循环，它不停就会在执行
                # 被停之后又拉起新一轮 —— 所以先停验证，再停执行。
                #
                # requeue 意图在**派发之前**记下：停是一个过程，迁移要
                # 等它真的结束（见下面那段）。
                if requeue:
                    stop_state.arm_requeue(plan_id)
                verdict = self._stop_execution(plan_id)
                detail = "both"
        elif execution_alive:
            if requeue:
                stop_state.arm_requeue(plan_id)
            verdict = self._stop_execution(plan_id)
            dispatched = "execution"
            detail = "stop_execution"
        elif self._persisted_execution_running(plan_id):
            # 孤儿：这个进程没有那个执行的句柄（重启之后留下的），但执行
            # 行还说着「在跑」，而行上的 pid 确实还活着。原来的 idle 分支
            # 让它既没停也没回队列 —— 一个还在跑的计划在队列里排着号。
            return self._stop_orphan(plan_id, plan_dir, requeue)
        else:
            # idle：没有在跑的东西可停，派发本身就是错的。相位保持原样，
            # requeue 也被忽略 —— 把一个 idle 的计划塞进队列等于凭空多出
            # 一个待执行的计划。
            phase = self._current_phase(plan_dir)
            return LifecycleResult(
                plan_id=plan_id,
                dispatched=None,
                berth_phase=phase,
                final_phase=phase,
                checkpoint=None,
                detail="idle",
            )

        if self._kill_incomplete(verdict):
            # 进程还活着 → 不算停。相位原样不动，不写 checkpoint，也不
            # 迁回队列：迁回队列等于把这个还在跑的计划排进下一次执行。
            # 记下的意图一并丢掉 —— 停没停成，就没有「停完之后」。
            stop_state.clear_requeue(plan_id)
            return self._kill_incomplete_result(plan_id, plan_dir, verdict,
                                                dispatched)

        # 停完了。**停泊是后台层的动作**：异步契约下处理器只把相位停在
        # ``user_stopping``（停止仍在进行），后台监督者清扫完进程树之后
        # 才把它翻到 ``stopped``（PRD G3）。门面不自己改相位 —— 它把
        # **要交付的目标相位**报出来。
        berth_phase = "stopped"
        final_phase = berth_phase
        # checkpoint 只读回显：处理器刚写下的那一份。恢复是恢复路径的事，
        # 门面不消费、也不删除它。
        checkpoint = read_pause_checkpoint(plan_dir)

        if requeue:
            if dispatched == "verification":
                # 只停到了验证：验证侧的相位表里没有指向 ``queued`` 的边，
                # 这一轮**不交付** queued。detail 里也不许出现 '+requeue'
                # —— 迁移根本没发生，宣称迁回是谎报。
                logger.warning(
                    "plan_lifecycle_requeue_not_delivered: plan=%s the stop "
                    "only reached the verification round and the "
                    "verification phases have no edge to the 'queued' "
                    "phase; the plan is not requeued",
                    plan_id,
                )
            else:
                # detail 说的是**动作**（停了，并请求了迁回）；迁回成没
                # 成功看 final_phase。
                detail = f"{detail}+requeue"
                phase = self._current_phase(plan_dir)
                if phase == "user_stopping":
                    # 停止仍在进行。``user_stopping`` 没有指向 ``queued``
                    # 的边（``plan_state.PHASE_TRANSITIONS``），硬发只会
                    # 撞上一条**被吞掉**的 ``ValueError``：意图静默消失，
                    # 计划再也回不了队列（用户点了「重新排队」，卡片却从
                    # 页面上消失）。所以这一轮**不发起**迁移 —— 意图留给
                    # 后台层，它在静默窗口之后交付。
                    final_phase = "queued"
                else:
                    # 旧路径：处理器同步把相位停好了 → 当场迁回。
                    if self._requeue_to_queued(plan_dir):
                        final_phase = "queued"
                        # 迁回队列之后，执行行上那条终态裁决必须一起清掉
                        # —— 否则两个裁决互相矛盾，计划会从列表里消失（见
                        # ``_clear_terminal_exec_verdict``）。
                        self._clear_terminal_exec_verdict(plan_id)
                        # 意图交付掉了 —— 不许留着让下一次停止再交付一遍。
                        stop_state.clear_requeue(plan_id)

        return LifecycleResult(
            plan_id=plan_id,
            dispatched=dispatched,
            berth_phase=berth_phase,
            final_phase=final_phase,
            checkpoint=checkpoint,
            detail=detail,
        )

    @staticmethod
    def _kill_incomplete(verdict: Any) -> bool:
        """处理器的结论是不是「没杀干净」。

        结论是 ``routes/execution.py`` 的 stop 响应（一个 dict），里面
        带着 ``status``；杀不掉时它是 ``kill_incomplete``，并把幸存的 pid
        放在 ``surviving_pids`` 里。

        **没有结论不算「没杀干净」**：处理器返回 ``None``（旧假实现的形状）
        或返回的不是 dict（归档计划的响应）时，这一支按「停成了」走 ——
        结论缺失不是「没停成」，那会让每一次停止都变成一次谎报。
        """
        if not isinstance(verdict, dict):
            return False
        return str(verdict.get("status") or "") == KILL_INCOMPLETE_DETAIL

    def _kill_incomplete_result(
        self, plan_id: str, plan_dir, verdict: Any, dispatched: Optional[str],
    ) -> LifecycleResult:
        """一个「没停成」的结果：相位原样不动，checkpoint 没有，队列不进。

        幸存的 pid 写进一条 WARNING：操作员要看得见「到底是谁没死」——
        一次静默的失败只会让操作员以为已经停了，然后看着 slot 被释放、
        第二个执行器接手同一个计划。

        ``checkpoint`` 是 ``None``：恢复点挨着一个还在跑的进程，就是一个
        二次执行的入口（真实 stop 在 ``kill_incomplete`` 那条路上也不写
        checkpoint —— 同一个理由，同一处）。
        """
        surviving = list(verdict.get("surviving_pids") or [])
        logger.warning(
            "plan_lifecycle_kill_incomplete: plan=%s the executor's tree "
            "survived the stop (pids=%s); the phase is left where it was, "
            "no checkpoint is written and the plan is not requeued",
            plan_id,
            surviving,
        )
        phase = self._current_phase(plan_dir)
        return LifecycleResult(
            plan_id=plan_id,
            dispatched=dispatched,
            berth_phase=phase,
            final_phase=phase,
            checkpoint=None,
            detail=KILL_INCOMPLETE_DETAIL,
        )

    def _stop_orphan(self, plan_id: str, plan_dir, requeue: bool) -> LifecycleResult:
        """孤儿执行行：进程还活着，但这个进程没有它的句柄。

        判据是执行行加上 pid 探针（见 :meth:`_persisted_execution_running`）：
        行上说 ``running`` 且那个 pid 还活着，才是孤儿。

        这一支**不派发处理器**：没有句柄可停（句柄随旧进程一起没了），
        门面能做的、也必须做的，是把相位停到 ``stopped`` —— 否则一个还
        在跑的计划既没停也没回队列，队列里排着号，谁也不知道它还在跑。

        停不下去（迁移被拒）时按 idle 返回：相位原样不动，操作没有发生。

        ``dispatched`` 报 ``'execution'``：确实有一个执行在飞（只是这个
        进程看不见它），说 idle 会让暂停路径以为「没有在跑的东西」。
        """
        phase = self._current_phase(plan_dir)
        if not self._transition_to_phase(plan_dir, "stopped",
                                         label=ORPHAN_STOP_DETAIL):
            # 迁移被拒（相位在读与写之间变了，或那条边不合法）：按 idle
            # 返回 —— 相位原样不动，操作没有发生。
            return LifecycleResult(
                plan_id=plan_id,
                dispatched=None,
                berth_phase=phase,
                final_phase=phase,
                checkpoint=None,
                detail="idle",
            )

        detail = ORPHAN_STOP_DETAIL
        final_phase = "stopped"
        if requeue:
            detail = f"{detail}+requeue"
            if self._requeue_to_queued(plan_dir):
                final_phase = "queued"
                # 迁回队列之后，执行行上那条终态裁决必须一起清掉 ——
                # 否则两个裁决互相矛盾，计划会从列表里消失（见
                # ``_clear_terminal_exec_verdict``）。
                self._clear_terminal_exec_verdict(plan_id)

        return LifecycleResult(
            plan_id=plan_id,
            dispatched="execution",
            berth_phase="stopped",
            final_phase=final_phase,
            checkpoint=None,
            detail=detail,
        )

    @staticmethod
    def _requeue_to_queued(plan_dir) -> bool:
        """把停住的计划迁回等待相位（``queued``）；返回迁移是否成功。

        ``stopped → queued`` 与 ``failed → queued`` 那两条边由状态机承担，
        门面只发起迁移。

        ``ValueError``（非法迁移）**不外抛**：stop 已经成功了，「没进队列」
        不是 stop 的失败 —— 让它冒泡会把一次成功的停变成 500。失败时记
        一条 warning，最终相位回落 ``'stopped'``。
        """
        return PlanLifecycleService._transition_to_phase(
            plan_dir, "queued", label="requeue",
        )

    @staticmethod
    def _transition_to_phase(plan_dir, phase: str, *, label: str) -> bool:
        """按状态机的边表把计划迁到 ``phase``；返回迁移是否成功。

        合法性**由状态机说了算**：``PlanState.transition_to`` 查的是
        ``PHASE_TRANSITIONS`` 与 ``VERIFICATION_PHASE_TRANSITIONS`` 那
        两张表。门面不自己判断哪条边存在 —— 自己判断就是一份会漂移的
        边表副本，而漂移的那一份正好是「多出一条状态机不认的边」。

        ``ValueError``（非法迁移）**不外抛**：迁移没成不是整个操作失败
        —— 调用方要的是「冲突」这个答案，不是 500。失败时记一条 warning。

        ``ConflictError``（CAS 冲突）**照旧往外抛**：那不是「这条边不
        合法」，而是「行在读与写之间被别的手改了」。调用方要按既有语义
        把它报成冲突，而且**不许重试** —— 重试就是拿自己的写入盖掉别人
        的。
        """
        try:
            state = PlanState(plan_dir)
            # 处理器刚刚改过相位；reload 拿最新的那份，免得拿缓存里的旧
            # 相位去迁移（plan_state 的 docstring 明确要求 transition 前
            # 先 reload）。
            state.reload()
            state.transition_to(phase)
        except ValueError as exc:
            logger.warning(
                "plan_lifecycle_%s_failed: plan=%s could not be moved to "
                "the phase %r (%s); it stays where it was",
                label,
                getattr(plan_dir, "name", plan_dir),
                phase,
                exc,
            )
            return False
        return True

    @staticmethod
    def _clear_terminal_exec_verdict(plan_id: str) -> None:
        """把执行行上的终态裁决清掉（requeue 迁回队列之后）。

        为什么必须清
        ------------
        计划列表的终态判定读**两个**裁决（``routes/plans.py`` 的
        ``_plan_is_terminal``）：路由相位不在终态相位里时，执行裁决
        ``stopped`` / ``failed`` **仍然是**终态，计划因此被列表过滤掉。

        两条裁决由两个写者分别落下：stop 把 ``stopped`` 写进执行行
        （``routes/execution.py`` 的 ``_stop_running_execution``），requeue
        只迁回路由相位（``stopped → queued``）—— 它没有碰执行行。于是被
        迁回队列的计划**不进列表**：用户点了「重新排队」，卡片却从页面
        上消失了（E2E ``test_plan_lifecycle_ui_e2e`` 的最后一步）。

        终态判据本身**不动**：它的第二个判据是为了兜住「进程崩了但路由
        相位没跟上」那条路径（崩溃只把 ``failed`` 写进执行行）。要修的是
        requeue 这条路径 —— 把执行行的终态裁决清掉，让两个裁决重新一致。

        写什么
        ------
        * ``exec_status='not_started'`` —— 计划在队列里等着下一次执行，
          此刻它确实「还没开始」。那是仓库里既有的 resting 状态（执行
          状态接口把读不到的状态就答成它，``routes/execution.py`` 的
          ``_row_has_verdict`` 也把它算成「没有裁决」）。
        * ``exec_pid=None`` —— 执行进程已经不在了，行上留着 pid 会让
          「这个执行还活着吗」的读者相信它还活着（accident B, 2026-10-23）。
        * ``stop_reason=None`` —— 那是上一轮运行的停止理由，不属于排队中
          的计划。

        只在**当前裁决是终态**时写：不是终态的裁决（``running`` /
        ``completed`` / ``not_started``）本来就不会把计划藏起来，动它只会
        毁掉别的东西。执行行不存在时无事可做；写失败只记一条 warning ——
        stop 与迁回都已经成功了，不该因为这一次附带写入变成 500。
        """
        import server as _server
        from routes.plans import TERMINAL_EXEC_STATUSES
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.execution_repository import (
            ExecutionRepository,
        )

        try:
            conn = open_db(_server._state_db_path())
            try:
                migrate(conn)
                repo = ExecutionRepository(conn)
                row = repo.summary(plan_id)
                if not row:
                    # 没有执行行 = 没有执行裁决 = 没有东西要清。
                    return
                current = str(row.get("exec_status") or "").strip()
                if current not in TERMINAL_EXEC_STATUSES:
                    return
                repo.update_fields(
                    plan_id,
                    exec_status="not_started",
                    stop_reason=None,
                    exec_pid=None,
                )
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 — 附带写入不该让 stop 变成 500
            logger.warning(
                "plan_lifecycle_requeue_verdict_clear_failed: plan=%s could "
                "not clear the terminal execution verdict; the plan is "
                "queued but the listing may hide it",
                plan_id,
                exc_info=True,
            )

    # ------------------------------------------------------------------
    # pause / requeue
    # ------------------------------------------------------------------

    def pause_plan(self, plan_id: str) -> LifecycleResult:
        """暂停一个计划 —— 在跑的停掉，排队的从队里摘出来停掉。

        两种来源，两条**既有**合法边（不新增相位、不新增边）：

        * **在跑**（执行轮次或验证轮次在飞）→ 既有
          :meth:`stop_plan`（``requeue=False``）。处理器负责停到
          ``stopped``、负责写检查点；门面不自己改相位。
        * **排队中**（相位 ``queued``）→ 既有合法边 ``queued → stopped``
          （``plan_state.PHASE_TRANSITIONS``），并且把队列行删掉 ——
          停住的计划不该还排在队里等着被启动。

        其余相位 → **冲突**：结果原样返回，相位一个字节都不动。

        暂停意图
        --------
        动手停之前，意图**先**落库（``plan_dir/pause_intent.json``），
        写的是 ``reason='user_pause'``。顺序是契约，不是偏好：动手停的
        那个进程（修复执行器）可能紧接着就被 SIGTERM / SIGKILL 掉，
        它没来得及写下的东西跟着它一起没了。意图落在停之后，落库就永远
        慢一步 —— 修复轮读到的是空的意图，于是把「用户暂停」与「崩溃」
        一律写成 failed。

        落库失败（磁盘不配合）时**不动手停**，答案带自己的名字
        （``'pause_intent_write_failed'``）：停完之后没有证据的意图，
        等于把一次崩溃说成一次暂停。

        :param plan_id: 目标计划。
        :return: :class:`LifecycleResult`；冲突时 ``ok`` 是 ``False``，
            两个相位都还是计划原来所在的那个相位。意图落库失败时同样
            ``ok`` 是 ``False``（``detail`` 是
            ``'pause_intent_write_failed'``），相位一个字节都没动。
        :raises PlanNotFoundError: 计划不存在。
        :raises ConflictError: CAS 冲突（行在读与写之间被别的手改了）——
            照既有语义往外抛，调用方按既有说法报成 409；**不重试**。
        """
        import server as _server

        plan_dir = _server._plan_dir(plan_id)
        if not plan_dir.exists():
            raise PlanNotFoundError(plan_id)

        # 暂停意图**先**落库，然后才动手停。
        #
        # 落库失败时不动手停：停完之后没有证据的意图，等于把一次崩溃
        # 说成一次暂停。答案带自己的名字，操作员看得见「有人要停它，
        # 但没停成」。
        try:
            pause_state.write_pause_intent(plan_dir, reason="user_pause")
        except OSError:
            logger.warning(
                "plan_lifecycle_pause_intent_write_failed: plan=%s the pause "
                "intent could not be written; nothing was stopped",
                plan_id, exc_info=True,
            )
            phase = self._current_phase(plan_dir)
            return LifecycleResult(
                plan_id=plan_id,
                dispatched=None,
                berth_phase=phase,
                final_phase=phase,
                checkpoint=None,
                detail=PAUSE_INTENT_WRITE_FAILED_DETAIL,
            )

        # 在跑 → 既有 stop 路径，而且明确**不**迁回队列：暂停不是恢复。
        # 这一步同时回答了「有没有在跑」——idle 时 ``dispatched`` 是 None。
        #
        # 意图已经落库了，所以这一句抛出去的时候意图**留在盘上**：停到
        # 哪一步算哪一步（修复轮就是靠这个意图把「暂停」与「崩溃」分开）。
        stopped = self.stop_plan(plan_id, requeue=False)
        if stopped.dispatched is not None:
            return stopped

        # idle：没有在跑的东西可停。相位决定这条边走不走得通。
        phase = self._current_phase(plan_dir)
        if not is_waiting_phase(phase):
            logger.info(
                "plan_lifecycle_pause_conflict: plan=%s cannot be paused "
                "from the phase %r", plan_id, phase,
            )
            return self._conflict(plan_id, phase)

        # 排队中 → 既有合法边 queued → stopped。
        #
        # 队列行**先**摘：摘完之后这个计划不再有资格被准入，所以相位迁移
        # 失败时它至多是一个「排队但没有队列行」的计划 —— 启动恢复会把
        # 这种计划按顺序补回队尾。反过来（先迁相位后摘行）留下的是
        # 「停了却还排在队里」：调度器捡起它，暂停就白做了。
        #
        # CAS 冲突（``ConflictError``）**不接**：它照既有语义往外抛，
        # 调用方按既有说法报成 409，而且不重试 —— 重试就是拿自己的写入
        # 盖掉别人的。那一刻队列行已经摘掉了：这个计划是「排队但没有队列
        # 行」，启动恢复会把它按顺序补回队尾。
        self._remove_from_queue(plan_id)
        if not self._transition_to_phase(plan_dir, "stopped", label="pause"):
            # 迁移被拒（相位在读与写之间变了，或那条边不合法）：冲突。
            # 相位原样不动。
            return self._conflict(plan_id, self._current_phase(plan_dir))

        return LifecycleResult(
            plan_id=plan_id,
            dispatched=None,
            berth_phase="stopped",
            final_phase="stopped",
            checkpoint=None,
            detail="pause_queued",
        )

    def requeue_plan(self, plan_id: str) -> LifecycleResult:
        """把一个停住、失败或收尾中的计划放回等待相位 —— 合法边
        ``stopped → queued``、``failed → queued`` 与
        ``post_processing → queued``。

        **接受 ``stopped`` 与 ``failed``**：这两个相位都放回等待相位
        ``queued``。状态机的边表里那两条边（``stopped → queued`` 与
        ``failed → queued``）本来就存在 —— 收窄只发生在门面：入口相位
        集合少写了一个名字，于是那条本来合法的边永远走不到。

        **接受 ``post_processing``**（2026-11-17 新增）：收尾阶段是**后来
        新增**的相位，而 ``stopped → queued`` / ``failed → queued`` 那两条
        边与门面的入口集合都是在它之前写好的。PRD A9 要求「等待期间不占
        执行槽位；**唤醒后重新排队**」：等待中的计划不占槽位成立，但收尾中
        的计划被人工回答之后若回不到队列，就永远拿不到槽位 —— 唤醒后重新
        排队就没有实现。回答走的正是这条既有唤醒路径（普通回答 →
        ``submit_command("resume")`` → ``requeue_plan``），所以入口相位
        集合必须认 ``post_processing``，状态机那边同步加上
        ``post_processing → queued`` 那条边。

        别的相位一律冲突（相位原样不动）。**``executing`` 仍然是冲突**：
        在跑的计划没有「放回等待相位」这回事 —— 那是一次停止加一次入队，
        两件事，不能用一个名字糊过去。

        迁回队列之后，暂停意图（``plan_dir/pause_intent.json``）被清掉：
        暂停已经兑现，那份「有人要停它」的记录问完了 —— 留着它，下一次
        崩溃会被读成「又是一次暂停」。

        :param plan_id: 目标计划。
        :return: :class:`LifecycleResult`；冲突时 ``ok`` 是 ``False``。
        :raises PlanNotFoundError: 计划不存在。
        :raises ConflictError: CAS 冲突 —— 照既有语义往外抛，**不重试**。
        """
        import server as _server

        plan_dir = _server._plan_dir(plan_id)
        if not plan_dir.exists():
            raise PlanNotFoundError(plan_id)

        phase = self._current_phase(plan_dir)
        # 入口相位集合：``stopped``、``failed`` 与 ``post_processing``。
        # 其余相位 —— 包括 ``executing`` —— 一律冲突。
        #
        # 2026-11-17: ``post_processing`` 是这次**唯一**的例外（见上面
        # docstring）：收尾中的计划被人工回答后必须回到队列，否则 PRD A9
        # 的「唤醒后重新排队」没有实现。集合只多这一个名字 —— 其余相位
        # （含 ``executing`` / ``completed`` / ``verification_running``）
        # 仍然是冲突。
        if phase not in ("stopped", "failed", "post_processing"):
            logger.info(
                "plan_lifecycle_requeue_conflict: plan=%s cannot be requeued "
                "from the phase %r", plan_id, phase,
            )
            return self._conflict(plan_id, phase)

        # ``stopped → queued`` / ``failed → queued`` / ``post_processing →
        # queued`` 那三条边由状态机承担，门面只发起迁移。
        # CAS 冲突（``ConflictError``）照既有语义往外抛，不重试。
        if not self._requeue_to_queued(plan_dir):
            # 迁移被拒（相位在读与写之间变了，或那条边不合法）：冲突。
            return self._conflict(plan_id, self._current_phase(plan_dir))

        # 迁回队列之后，执行行上那条终态裁决必须一起清掉 —— 否则两个裁决
        # 互相矛盾，计划会从列表里消失（见 ``_clear_terminal_exec_verdict``）。
        #
        # 这条路径与 stop 的 requeue 分支（``pause_plan(requeue=True)``，
        # 上面 341 行）是同一件事：迁回相位只动了一半的真相，另一半是执行
        # 行上的裁决。少清一次，用户点的「恢复」就会把计划从调度页上弄没
        # —— 计划回来了，却不见了。
        self._clear_terminal_exec_verdict(plan_id)

        # 迁回队列之后，暂停意图**退休**：暂停已经被兑现了，「有人要停
        # 它吗」这个问题问完了。留着它，下一次崩溃会被读成「又是一次
        # 暂停」（修复轮就是靠这个意图把两者分开的）。
        #
        # 清意图**不**判成败：清不掉只是留下一份陈旧的意图，而让一次
        # 已经成功的恢复变成失败更糟。``clear_pause_intent`` 自己也不
        # 抛（它把 ``OSError`` 记成一条 warning）。
        pause_state.clear_pause_intent(plan_dir)

        return LifecycleResult(
            plan_id=plan_id,
            dispatched=None,
            berth_phase="queued",
            final_phase="queued",
            checkpoint=None,
            detail="requeue",
        )

    @staticmethod
    def _conflict(plan_id: str, phase: str) -> LifecycleResult:
        """一个冲突结果：相位原样不动，操作没有发生。

        冲突**不是**一次成功的操作 —— ``ok`` 是 ``False``。两个相位都
        还是计划原来所在的那个相位：冲突不改相位，调用方拿到的就是
        「没成」加上「它现在在哪儿」。
        """
        return LifecycleResult(
            plan_id=plan_id,
            dispatched=None,
            berth_phase=phase,
            final_phase=phase,
            checkpoint=None,
            detail=CONFLICT_DETAIL,
        )

    @staticmethod
    def _remove_from_queue(plan_id: str) -> bool:
        """把这个计划从调度队列里摘出来；返回它本来在不在队列里。

        队列行是**调度事实**，相位是**plan 事实**：一个停住的计划留在
        队列里，调度器迟早会把它捡起来 —— 那就等于暂停没生效。

        队列行没有就是没有（``remove`` 对不存在的行静默返回），所以这不是一个会失败的操作：调用方不必为「这个计划本来就没排队」做
        任何判断。

        队列行摘不掉时（数据库打不开、锁着）异常照旧往外抛：那一刻相位
        还没动，调用方看到的是一次失败，而不是一个「停住了却还排在队
        里」的计划。
        """
        import server as _server
        from plan_scheduler.queue import remove as _queue_remove
        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate

        conn = _open_db(_server._state_db_path())
        try:
            _migrate(conn)
            return _queue_remove(conn, plan_id)
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # start
    # ------------------------------------------------------------------

    def start_verification(
        self, plan_id: str, spec: Optional[StartPlanSpec] = None,
    ) -> LifecycleResult:
        """显式启动验证轮次（**不**依赖 pause checkpoint）。

        :meth:`start_plan` 按 pause 检查点的 ``kind`` 分派：没有检查点时一律
        走执行侧。这对「恢复被打断的那一侧」是对的，但对**新**的验证计划不
        对 —— 一条刚从计划书审核走进队列的纯验证计划**没有**检查点（它不是
        被打断的，它是从没跑过），走 ``start_plan`` 会被派给执行侧，而它
        压根没有任务清单可执行。

        所以这里给一个**显式**入口：调用方已经知道要跑的是验证，就直接说
        「跑验证」，不再让检查点替它做决定。

        与 :meth:`start_plan` 的差别只有一处：检查点**不参与分派**。检查点
        仍然会被那一侧读到并退休（``routes/verification.py`` 自己管这件事），
        所以被打断的验证轮次从这里启动仍然是「恢复」。

        检查点仍然在派发**之前**读，为的是回显：门面回显的是「派发之前读到
        的那一份」（:meth:`start_plan` 的同一份约定），所以一条被打断的
        验证轮次从这里启动时，回显里带着它那份检查点，``detail`` 也说的是
        ``start_verification(resume)`` 而不是 ``fresh`` —— 回显说的是**这
        一次启动干了什么**，不是「有没有检查点文件」。

        :param plan_id: 目标计划。
        :param spec: 启动参数；``None`` 等价于一个全空的 :class:`StartPlanSpec`。
        :return: :class:`LifecycleResult`。
        :raises PlanNotFoundError: 计划不存在。
        :raises fastapi.HTTPException: 处理器抛出的异常原样透传；处理器用错误
            响应回答的拒绝（409 / 410）也会被还原成异常。
        """
        import server as _server

        spec = spec if spec is not None else StartPlanSpec()

        plan_dir = _server._plan_dir(plan_id)
        if not plan_dir.exists():
            raise PlanNotFoundError(plan_id)

        # 检查点在派发**之前**读：被派发的那一侧启动成功后会把检查点退休
        # 掉（验证侧自己 retire），派发之后再读就只剩 ``None``，回显里也就
        # 没有「恢复了什么」。
        checkpoint = read_pause_checkpoint(plan_dir)

        self._start_verification(plan_id, spec)
        return LifecycleResult(
            plan_id=plan_id,
            dispatched="verification",
            berth_phase="verification",
            final_phase="verification_running",
            checkpoint=checkpoint,
            detail=(
                "start_verification(resume)"
                if checkpoint
                else "start_verification(fresh)"
            ),
        )

    def start_plan(
        self, plan_id: str, spec: Optional[StartPlanSpec] = None,
    ) -> LifecycleResult:
        """按**实时状态**把「启动这个计划」派给验证或执行。

        派给谁，由「此刻谁在跑、这条计划现在在哪个相位」决定 —— 与
        :meth:`stop_plan` **同一套**判据。外部只需要说「启动 p1」，
        不需要知道此刻跑的是执行还是验证。

        检查点仍然参与，但只参与一件事：**恢复了什么**（恢复到哪一轮、
        哪些任务被打断/没做完）。它**不决定派给谁** —— 一份磁盘上的旧
        检查点说的是「上次停下来时在跑什么」，那不是「此刻该跑什么」。
        一条验证跑完、计划被路由到 ``failed`` 的计划，它的目录里躺着
        一份 ``kind="verification"`` 的检查点；按那份检查点分派就会
        把一次**全新**的启动变成「恢复一轮已经结束验证」—— 轮次永远
        往前走不了。

        分派顺序
        --------
        1. **验证在飞** → 验证侧（验证是外层循环，它不停就会在执行被
           停之后又拉起新一轮）；
        2. **执行在飞** → 执行侧；
        3. **都不在飞** → 按当前相位：验证子机器的相位
           （:data:`VERIFICATION_START_PHASES`）→ 验证侧，其余 → 执行侧；
        4. 纯验证分支的计划（目录里只有验证计划书，没有开发任务清单）
           → 验证侧：它压根没有开发任务可执行，它排的是验证轮次。这条
           判据与调度器准入用的是同一个（``server._is_verification_branch_plan``）。

        三条边界：

        * **检查点在派发之前读** —— 被派发的那一侧启动成功后会把检查点
          退休掉（验证 / 执行各自 retire 自己写的那份），派发之后再读就
          只剩 ``None``。
        * **门面不自己编错误** —— 缺 ``project_dir`` 那个 400 由
          ``start_execution`` 说，门面原样透传。
        * **拒绝也要说出来** —— start 侧的处理器对冲突（409 / 410）是**返回**一个
          错误响应而不是抛异常；门面把它还原成异常，免得对外谎报「已派发」。

        :param plan_id: 目标计划。
        :param spec: 启动参数；``None`` 等价于一个全空的 :class:`StartPlanSpec`。
        :return: :class:`LifecycleResult`。
        :raises PlanNotFoundError: 计划不存在。
        :raises fastapi.HTTPException: 处理器抛出的异常原样透传；处理器
            用错误响应回答的拒绝（409 / 410）也会被还原成异常。
        """
        import server as _server

        spec = spec if spec is not None else StartPlanSpec()

        plan_dir = _server._plan_dir(plan_id)
        if not plan_dir.exists():
            raise PlanNotFoundError(plan_id)

        # 检查点必须在派发**之前**读：被派发的那一侧启动成功后会把检查点
        # 退休掉（验证 / 执行各自 retire 自己写的那份），派发之后再读就
        # 只剩 None，回显里也就没有「恢复了什么」。
        checkpoint = read_pause_checkpoint(plan_dir)

        # --- 派给谁：实时状态 + 当前相位 -----------------------------
        target = self._start_target(plan_id, plan_dir)

        # --- 恢复了什么：检查点说的 ---------------------------------
        resumed = self._resumes(checkpoint, target)

        if target == "verification":
            self._start_verification(plan_id, spec)
            return LifecycleResult(
                plan_id=plan_id,
                dispatched="verification",
                berth_phase="verification",
                final_phase="verification_running",
                checkpoint=checkpoint,
                detail=(
                    "start_verification(resume)"
                    if resumed
                    else "start_verification(fresh)"
                ),
            )

        self._start_execution(plan_id, spec)
        return LifecycleResult(
            plan_id=plan_id,
            dispatched="execution",
            berth_phase="queued",
            final_phase="executing",
            checkpoint=checkpoint,
            detail=(
                "start_execution(resume)" if resumed else "start_execution(fresh)"
            ),
        )

    def _start_target(self, plan_id: str, plan_dir) -> str:
        """这一轮跑哪一侧：``'verification'`` 还是 ``'execution'``。

        判据与 :meth:`stop_plan` **同一套** —— 谁在跑，然后相位。检查点
        不在这里：一份磁盘上的旧检查点说的是「上次停下来时在跑什么」，
        不是「此刻该跑什么」。

        * **验证在飞 → 验证**：验证是外层循环，它不停就会在执行被停
          之后又拉起新一轮。
        * **执行在飞 → 执行**。
        * **都不在飞 → 当前相位**：验证子机器的相位说明这条计划的活是
          验证的活（:data:`VERIFICATION_START_PHASES`）；其余相位
          （工作流相位、``queued``、``executing``、终态 ``stopped`` /
          ``completed``）是执行的活。
        * **终态 ``failed`` → 问那一侧自己的记录**：验证失败与执行失败
          共用这一个相位（见 :meth:`_verification_ended`）。
        * **纯验证分支 → 验证**：目录里只有验证计划书、没有开发任务
          清单的计划，压根没有开发任务可执行 —— 它排的是验证轮次。
          判据与调度器准入用的是同一个函数，不在这里重写一份。
        """
        if self._verification_alive(plan_id):
            return "verification"
        if self._execution_alive(plan_id):
            return "execution"

        phase = normalize_phase(self._current_phase(plan_dir))
        if phase in VERIFICATION_START_PHASES:
            return "verification"
        if phase == "failed":
            # ``failed`` 是**两边共用**的终态相位：一条验证跑砸了的计划
            # 和一条执行跑砸了的计划都落在这儿，相位分不出是哪一边。
            # 问那一侧自己的记录 —— 验证自己的状态说「我到终态了、活没
            # 干完」，欠的就是**新的一轮验证**。
            if self._verification_ended(plan_id):
                return "verification"
            return "execution"

        if self._is_verification_branch_plan(plan_id):
            return "verification"

        return "execution"

    @staticmethod
    def _verification_ended(plan_id: str) -> bool:
        """这条计划的验证是不是**到终态了、活没干完**。

        问的是验证自己那一行的状态（``plan_verification``）：
        ``failed`` / ``loop_stopped`` 说的是「这一轮结束在终态上，而
        计划的活没干完」—— 欠的是**新的一轮验证**。其它状态（没有这一
        行、``not_started``、``passed``）说的不是这件事。

        读不出来时答 ``False``（按执行侧处理）：那是保守的方向 —— 派给
        执行侧最多是让开发任务再跑一遍，派给验证侧却可能让一条没有验证
        计划的计划去跑验证。
        """
        import server as _server

        try:
            from state_machine.db.connection import open as open_db
            from state_machine.db.schema import migrate
            from state_machine.repositories.verification_repository import (
                VerificationRepository,
            )

            conn = open_db(_server._state_db_path())
            try:
                migrate(conn)
                row = VerificationRepository(conn).current(plan_id) or {}
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 — 读不到 = 按执行侧处理
            logger.warning(
                "plan_lifecycle_verification_state_unreadable: plan=%s the "
                "verification row could not be read; the plan is treated as "
                "the execution side's",
                plan_id,
                exc_info=True,
            )
            return False

        status = str(row.get("verification_status") or "").strip().lower()
        return status in (
            "failed",
            "verification_failed",
            "loop_stopped",
            "verification_loop_stopped",
        )

    @staticmethod
    def _is_verification_branch_plan(plan_id: str) -> bool:
        """这条计划是不是**纯验证分支**（目录里只有验证计划书）。

        判据来自 ``server._is_verification_branch_plan`` —— 调度器准入
        用的就是它。复用那一个而不是在这里重写一份：两条路径对「这条
        计划有没有开发任务」的判断必须一致，两份拷贝迟早会对不上。
        """
        import server as _server

        try:
            return bool(_server._is_verification_branch_plan(plan_id))
        except Exception:  # noqa: BLE001 — 读不懂 = 按开发分支处理
            return False

    @staticmethod
    def _resumes(checkpoint: Optional[dict], target: str) -> bool:
        """这一轮是不是**恢复**（而不是全新开始）。

        三件事都要成立：

        * **检查点在** —— 没有检查点就没有可恢复的东西；
        * **它是恢复点** —— 它说的是「工作被打断了」，不是「工作到终态
          了」。一份 ``reason='verification_terminal'`` 的检查点说的是
          后者：那一轮已经结束，下一次启动是**新的一轮**
          （``pause_state.is_resume_point``）；
        * **它是这一侧的那一份** —— 执行侧只认 ``execution``（以及没有
          ``kind`` 的老检查点），验证侧只认 ``verification``。别的 kind
          交给它等于「没有检查点」。
        """
        if not isinstance(checkpoint, dict):
            return False
        if not is_resume_point(checkpoint):
            return False
        kind = checkpoint.get("kind")
        if target == "verification":
            return kind == "verification"
        return kind in (None, "execution")

    # ------------------------------------------------------------------
    # 实时状态探针
    # ------------------------------------------------------------------

    @staticmethod
    def _verification_alive(plan_id: str) -> bool:
        """验证轮次是不是正在跑。

        判定用 ``server`` 自己的谓词（``_plan_verification_in_flight``），
        不在这里重写一份 —— 那份状态只有进程内有，重写一份就多一个会
        漂移的真相来源。

        2026-12-29：问的是**整张表**，不是句柄表。``server`` 有两张表：
        句柄表 ``_verification_state``（委派轮次的进程句柄）和遗留表
        ``_verification_legacy_state``（进程内轮次：状态、轮次号、线程）。
        这里原来只读句柄表，于是**进程内的验证轮次对门面是不存在的** ——
        生命周期 stop 看不到它，``stop_plan`` 会派给执行侧，而直接调
        ``routes.execution.stop_execution`` 又是另一套判据：同一个计划，
        两套答案。

        ``_plan_verification_in_flight`` 是进程内**唯一**一个回答「这个
        计划有没有验证轮次在跑」的地方（状态端点、卡片渲染器、watchdog
        都问它），门面也问它 —— 于是 ``lifecycle/stop`` 与
        ``routes.execution.stop_execution`` 用的是同一套判据。
        """
        import server as _server

        return bool(_server._plan_verification_in_flight(plan_id))

    @staticmethod
    def _execution_alive(plan_id: str) -> bool:
        """执行轮次是不是正在跑（同样是 ``server`` 的谓词）。"""
        import server as _server

        return bool(_server._plan_execution_in_flight(plan_id))

    @staticmethod
    def _persisted_execution_running(plan_id: str) -> bool:
        """执行行是不是还说着「在跑」，而且那个 pid 还活着。

        这是**孤儿判定的唯一依据**：进程重启之后，进程内的执行表是空的
        （句柄随旧进程一起没了），但执行行还留着 ``running`` 与那个 pid，
        而那个 pid 确实还活着。内存表答不了这个问题 —— 它只知道自己这
        一个进程。

        两条都要满足：

        * ``exec_status == 'running'`` —— 行上记着的那一轮还在跑；
        * 行上的 pid 还活着（``plan_scheduler.facts`` 的
          ``_pid_is_alive``）。

        行不存在、不是 ``running``、或者 pid 已经没了 → ``False``：那不是
        孤儿，只是一个没有在跑的计划（走 idle 原路径）。

        **pid 探针用 ``plan_scheduler.facts`` 那一个**，不自己重写一份：
        两个「pid 是不是活着」的判据迟早对不上，而对不上的那一次就是
        一个被当成活着的死 pid（或者反过来）。

        读不到行时（数据库打不开）也答 ``False`` 并记一条 warning：这一支
        只是「有没有孤儿」的判断，判不出来时按 idle 走 —— 相位原样不动，
        比猜一个答案安全。
        """
        import server as _server
        from plan_scheduler.facts import _pid_is_alive
        from state_machine.db.connection import open as open_db
        from state_machine.db.schema import migrate
        from state_machine.repositories.execution_repository import (
            ExecutionRepository,
        )

        try:
            conn = open_db(_server._state_db_path())
            try:
                migrate(conn)
                row = ExecutionRepository(conn).summary(plan_id)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 — 判不出来就当没有孤儿
            logger.warning(
                "plan_lifecycle_orphan_check_failed: plan=%s the execution "
                "row could not be read; the plan is treated as idle",
                plan_id,
                exc_info=True,
            )
            return False

        if not row:
            return False
        status = str(row.get("exec_status") or "").strip().lower()
        if status != "running":
            return False
        return bool(_pid_is_alive(row.get("exec_pid")))

    @staticmethod
    def _current_phase(plan_dir) -> str:
        """读计划当前相位（idle 分支要如实回显「相位不变」）。"""
        return PlanState(plan_dir).get_current_phase()

    # ------------------------------------------------------------------
    # 处理器（进程内直接调用）
    # ------------------------------------------------------------------

    @staticmethod
    def _stop_verification(plan_id: str) -> None:
        """停验证轮次。异常不接：调用方要真实的状态码。"""
        from routes import verification as _routes_verification

        _routes_verification.stop_verification(plan_id)

    @staticmethod
    def _stop_execution(plan_id: str) -> Any:
        """停执行轮次（``discard=False``：停是暂停，不是丢弃）。

        **把处理器的结论带回来**：``routes/execution.py`` 的 stop 响应说
        了「进程到底死没死透」（杀不掉时是 ``kill_incomplete``，并带着
        幸存的 pid）。丢了它，门面就永远只能假设自己停成了 —— 那正是
        这个模块要回答的问题。
        """
        from routes import execution as _routes_execution

        return _routes_execution.stop_execution(plan_id, discard=False)

    @staticmethod
    def _start_verification(plan_id: str, spec: StartPlanSpec) -> None:
        """派发验证启动。异常不接：调用方要真实的状态码。"""
        import server as _server
        from routes import verification as _routes_verification

        req_fields: Dict[str, Any] = {
            "max_rounds": spec.max_rounds,
            "tool": spec.tool,
            "force": spec.force,
        }
        if spec.auto_fix is not None:
            # Only when the caller said something: the request's own
            # default (``True``) is the answer for "the caller said
            # nothing", and passing ``None`` would replace it with a
            # third thing.
            req_fields["auto_fix"] = spec.auto_fix
        req = _server.StartVerificationRequest(**req_fields)
        response = _routes_verification.start_verification(plan_id, req)
        PlanLifecycleService._raise_if_refused(response)

    @staticmethod
    def _start_execution(plan_id: str, spec: StartPlanSpec) -> None:
        """派发执行启动。异常不接：调用方要真实的状态码。

        ``project_dir`` 传 ``None`` 也照样传：缺目录那个 400 由执行侧说，
        门面不自己编错误。
        """
        import server as _server
        from routes import execution as _routes_execution

        req = _server.StartExecutionRequest(
            project_dir=spec.project_dir,
            tool=spec.tool,
            sync_targets=spec.sync_targets,
        )
        response = _routes_execution.start_execution(plan_id, req)
        PlanLifecycleService._raise_if_refused(response)

    @staticmethod
    def _raise_if_refused(response: Any) -> None:
        """处理器用「错误响应」回答时，把它还原成异常。

        stop 那侧的处理器抛 ``HTTPException``；start 这侧的处理器对冲突
        （409 / 410）**返回**一个错误响应而不是抛异常。门面若把它当成
        成功，就会对外谎报「已派发」——那比报一个错更坏。

        只认「真的像错误响应」的东西：状态码必须是 ``int`` 且 >= 400。
        处理器返回 ``None``（或任何别的东西）就是成功。
        """
        status = getattr(response, "status_code", None)
        if not isinstance(status, int) or status < 400:
            return
        detail = getattr(response, "body", None)
        if isinstance(detail, (bytes, bytearray)):
            try:
                detail = json.loads(detail.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                detail = detail.decode("utf-8", "replace")
        raise HTTPException(status, detail)