"""全量 CI 门禁的框架执行器（2026-09-18，Phase 2 门禁补全）。

这个模块为什么存在
------------------
2026-09-16 用户定了两阶段验证：Phase 1 是子任务级验收，Phase 2 是
"**必须经过、但只能放在最后**"的全量关卡，一共两种 —— 先全量
Nightly CI，后全量 E2E。

2026-09-18 的 VP 判定重构把 ``test_command`` 从 VP 里整个删掉之后，
Phase 2 的这两种关卡里有一种**失去了表达方式**：

* 全量 E2E 还能落在 ``ui_validation`` 上（真开浏览器、真交互）；
* 全量 CI 门禁落在哪都别扭 —— ``api_test`` 要 request/assertions，
  ``code_review`` 要评审，``ui_validation`` 要浏览器，而
  ``evidence_command`` 按定义"不参与判定"。

结果是一次重新生成的计划里 Phase 2 的 Nightly CI 关卡凭空消失 ——
而那条正是 PRD 验收标准第 9 条。**这是删掉 test_command 时留下的洞，
不是规划模型没写好。** 本模块补回的是"整仓 CI 门禁"这个**验证种类**
的判定能力。

为什么不是 ``test_command`` 的回归
----------------------------------
``test_command`` 的病根有两条，这个模块一条都不沾：

* 它是一条**任意命令**，且**由它决定判定** —— 于是 10/28 条 VP 被
  ``echo 'Basic functionality check'`` 填充，退出 0 但什么都没证。
  这里的 ``ci_entry`` 被约束到"仓库的 CI 总入口"这一个形态上：
  :func:`validate_vp` 会拒绝点名单个测试文件 / 用 ``-k`` / ``::``
  收窄过的入口（见 :data:`NARROWING_MARKERS` 与
  :func:`looks_narrowed`），规划期还有护栏核对它是否引用了真实存在的
  入口脚本。
* 它的判定依赖执行者**自报**的退出码（C7 删掉的 cross-verify 就是
  栽在这里：同一个工件两轮判出相反结果）。这里的命令由**框架自己跑、
  自己读退出码**，没有任何自报环节，所以同一条命令在同一棵树上永远
  给同一个判定。

它也不是 ``automated_test`` 的回归：那个方法的罪名是在 **Phase 1**
把开发自测原样再跑一遍（重复且不黑盒），还要为此拉一个完整子 agent。
``full_ci`` 只允许出现在 Phase 2，且不启 LLM。

Schema
------
::

    {
      "id": "VP-017",
      "title": "【全量】Nightly CI：整仓 Rust workspace + 全量 pytest",
      "verification_method": "full_ci",
      "verification_phase": 2,
      "phase_order": 1,
      "priority": "high",
      "ci_entry": "python scripts/ci_local.py --provider vendor-a-pro",
      "ci_timeout_seconds": 7200,
      "expected_result": "整仓门禁与全部测试通过，退出码 0"
    }

判定
----
``ci_entry`` 退出 0 → PASSED；门禁自己的 summary 说它「判不了」（退出 3，
或预算用尽）→ INCONCLUSIVE；其余非 0 / 超时 / 入口不可执行 → FAILED，并把
stdout/stderr 的**头尾**附在 verdict 的 evidence 里、原始输出落盘
``plans/<id>/vp_artifacts/<vp_id>/ci_output.json``。**只有这一条判据。**

INCONCLUSIVE 不是「过了」，也不是「代码坏了」—— 门禁没有判，它只说明这次
运行没跑完。把它写成 FAILED 会让修复循环去改一个没被证明有缺陷的交付物。

一次**什么也没说**的退出 3（门禁没有打印 summary）仍然是 FAILED：没有
声明可读，历史判定不动 —— 两侧对这一条的判断一致。

e2e 的两个子类（2026-11-04，arch 决策点 7）
-------------------------------------------
``e2e`` 以前只有一种意思：「真开浏览器」。于是本地 CLI / 服务级的端到端
也得起一个 LLM 子会话去驱动一个它根本没有的浏览器 —— 判定落在子 agent 的
自报上，而自报不可复跑。现在按 ``e2e_kind`` 分流：

* ``e2e_kind: "command"`` —— 声明一条 ``entry_command``，**由框架直接
  执行**，判定是退出码的纯函数（与 ``full_ci`` 同一档，不起 LLM）：

  ::

      {
        "id": "VP-009",
        "verification_method": "e2e",
        "e2e_kind": "command",
        "entry_command": "python -m pytest tests/e2e/test_cli.py -q"
      }

* ``e2e_kind: "browser"``（**缺省**）—— 保留现状：由子 agent 驱动真实
  浏览器。**框架判不了它**，所以 :func:`validate_vp` 对它返回 issue，
  上层据此 ESCALATE 回 LLM 子 agent —— 浏览器走查本来就该在那儿。

两类的**判定依据**是同一件事：一条命令的退出码。所以它们共用这一个 runner
和同一份裁决契约，差别只在**谁来判**：command 类由框架判，browser 类由
子 agent 判。缺省是 browser，是为了让拆分之前写的计划（``target_url``
走浏览器）行为一个字没变。

整仓门禁必须由项目适配脚本执行（2026-11-05，arch 决策点 2）
-------------------------------------------------------
一条 ``ci_entry`` 必须是**对项目适配脚本的一次调用**，不能是内联复合命令
（``(test -e backend/.venv) && bash scripts/run_tests.sh``）。复合命令把
「跑不跑」「跑哪一段」「失败了算谁的」全写进了入口 —— 于是同一条门禁在不同
机器上跑的是**不同的东西**，退出码也不再是「整仓门禁」这一条判据。

这条规则是**规划期**的规则：:func:`validate_vp` 缺省就报 issue（生成阶段
退回重写）。**执行期不启用** —— 历史计划里的复合入口不重写，执行时仍然要
能跑，所以 :func:`run_ci_verification` 与分派器的 ``_runner_issues`` 都传
``require_single_entry=False``。

三态（2026-10-31，VP-020）
--------------------------
本仓的整仓门禁 ``scripts/run_tests.sh`` 有**三个**退出码，不是两个：

==================  ==========================================  ==========
退出码              含义                                        signal
==================  ==========================================  ==========
0                   绿                                          无
1                   某条 lane 红（代码的问题）                    ``gate_failed``
3                   机器答不了（宿主不可测，不是代码失败）          ``gate_inconclusive``
无（被预算杀掉）      没跑完                                      ``timeout``
==================  ==========================================  ==========

框架以前把「非 0」一律读成「交付物坏了」，于是**机器的问题被记成了交付
缺陷**：它被计入同因、升级成人，最后变成一份针对没坏过的东西的修复任务。
现在退出码与超时各自带一个机器可读的 signal，交给
:mod:`verification.failure_triage` 按规则分类 —— ``gate_inconclusive`` 与
``timeout`` 是 ``infra``（重试，不计入交付），``gate_failed`` 才是
``deliverable_defect``。

退出码集合来自契约（2026-11-02）
--------------------------------
上表的 3 是**框架的缺省**：本仓的门禁恰好用 3 表示「机器答不了」。每个 Plan
可以在自己的 ``<plan_dir>/ci_contract.json`` 里声明**哪些退出码表示「没能判
定」** —— 判定读的是那份契约（见 :mod:`ci_contract`），契约不存在或坏了就
回落框架默认，所以不写契约的 Plan 判定与引入契约之前逐字一致。

预算与摘要格式也来自契约（2026-11-02）
------------------------------------
同一份契约还回答另外两个问题，都是**本仓门禁的形状**而不是门禁的通例：

* ``budget_source`` / ``budget_seconds`` —— 预算从哪来。缺省是读门禁脚本
  自己声明的预算（``GATE_BUDGET_SECONDS_*``）；契约写
  ``budget_source: "contract"`` 时用契约写的 ``budget_seconds``，那是
  「门禁脚本不按本仓的形状发布预算」的项目自己的说法。预算的来源顺序是
  环境变量 ``GATE_BUDGET_SECONDS``（运维覆盖，两边读同一个变量）→ 契约
  → 门禁脚本 → VP 自己声明的 ``ci_timeout_seconds``。
* ``summary_format`` —— 门禁的输出是不是本仓的摘要格式。缺省是**不解析**
  （契约没声明格式，就不替它猜一个）；声明 ``"gate_v1"`` 才按本仓格式
  解析。契约说不解析时，证据里的 ``gate_summary`` 是空的、
  ``lane_summaries`` 是空的 —— 「什么都不知道」比「按错误的格式读出来的
  东西」诚实。

结构化判决（2026-11-22）
------------------------------------
退出码只说一件事：「过没过」。它说不出**哪一段**红了、有几条错、第一条错
是什么 —— 于是读判决的人只能去翻已经被截断的 stdout。

所以门禁可以写一份结构化判决：框架定的格式 ``pdt-gate/v1``，写在
:data:`GATE_RESULT_DIR_ENV` 指向的目录里（就是那个 per-VP 的产物目录，
和 junit 报告放在一起），文件名 :data:`GATE_RESULT_FILENAME`。契约用
``result_format: "pdt-gate/v1"`` 声明「我的门禁会写这份判决」；不声明就
**不读** —— 没答应过的文件不是判决。

读到了就按它判，退出码降级为**传输信号**（门禁跑没跑、怎么结束的）；判决
说没说的、判决和进程对不上的，一律 INCONCLUSIVE。判决读不到、解析不了、
字段不对 —— 完全走退出码那条老路，证据里记 ``gate_result_available`` 和
原因。**判决是证据的补充，不是让一个坏文件把门禁带崩的新办法。**

证据（2026-10-31，VP-020）
--------------------------
以前只保留 stdout 的**末尾** 4000 字符。被预算杀掉的那一刻，末尾是第二条
lane 的进度条，而**已经跑完**的第一条 lane 的汇总（``1 failed, 10530 passed
… in 822.48s``）早就滚出了这 4000 字符 —— 于是「已跑完的 lane 是红的」在
证据里读起来像「没发现失败」。现在 evidence 同时保留：

* ``stdout_head`` / ``stderr_head`` —— 开头 4000 字符；
* ``lane_summaries`` —— 承载各 lane 结论的行（pytest 汇总、``phase N/3``、
  ``gate:``、``host timing probe:``、``host measurability:``、失败的用例），
  外加框架自己写的那一行 lane 出处（见下）；
* ``timeout_seconds`` / ``budget_exceeded`` —— 实际生效的预算，以及它是否
  被这个预算杀掉。

被杀的运行因此仍然能回答「哪几条 lane 跑完了、结论是什么」。

lane 出处（2026-11-18，VP-022）
--------------------------------
命令类 e2e 的机器裁决以前只说「某条命令退出码 0」—— 没说**自己跑的是哪条
lane**，也没说那条 lane 的 marker 选择**由谁声明**。于是「跑的就是被问的那条
lane 吗」只能靠猜：读者无从核对，框架的主语门禁也只会看到一句与 lane 无关的
话，于是把一条真绿的裁决改判成「答非所问」。

所以裁决现在带一句出处：入口命令里声明的 marker 选择（``-m "<expr>"``）在
项目树里被逐行比对，找到**逐字声明同一个选择**的脚本，就把它连同**声明行的
行号**一起点名（``scripts/run_tests.sh:519`` —— 路径与行号之间不留空格，免得
路径被截断）。出处是**算出来**的：不得写死某个 VP、某个脚本名或某个行号；
树里没人声明这个选择时，**一个字都不加** —— 猜一个声明者比不声明更糟。

per-phase junit（2026-10-31）
--------------------------------
截尾的输出只留最后 :data:`MAX_OUTPUT_CHARS` 个字符，而门禁是三段串行跑的
—— 段 1 的失败在段 3 结束时早就被截掉了。所以门禁脚本在
:data:`GATE_JUNIT_DIR_ENV` 指向一个目录时，会**每段写一份 junit XML**
（``phase-<n>.xml``）；跑完后本模块把这份证据读回 verdict：

* ``junit_phases`` —— 每段的用例数 / 失败数 / 错误数 / 跳过数；
* ``junit_failures`` —— 每条失败的 node id 与首行消息。

这两条字段**只是证据**：判定仍然只看退出码。XML 缺失 → 两个字段为空；
XML 解析不了 → 记 ``junit_error`` 并继续，绝不抛异常、绝不影响判定。

结论绑在哪棵树上（2026-10-27）
--------------------------------
**整仓门禁的结论只对产生它的那份代码有效。** 而"整仓门禁通过"正是 PRD
验收④与测试设计决策点 12 的合入判据 —— 一份不自带出处的结论没法当合入
依据：上一棵树的 ``exit_code 0`` 会被当成本轮的门禁通过。

于是工件与裁决都必须**自证出处**：

* 工件（``ci_output.json``）的 ``verifier_source`` 记下判它的那个文件、它
  的 sha256 与它那棵树的 HEAD（``git_head``）—— 工件的字段集是**封闭**的
  （:mod:`ci_artifact` 把生产方 / 消费方 / 测试三边共用的一份契约列了出来），
  所以出处不再另起字段，而是写在契约里已有的那个字段上；
* 裁决带 ``judged_head``（开跑前取定的那次提交）；
* 判定前先读已有工件：它的出处缺失或与当前判它的那棵树不一致 →
  **旧结论不许沿用**，这一轮必须重跑，并把"旧结论已忽略
  （``old=<sha>``, ``current=<sha>``）"写进结果。

与 :mod:`verification_verdict_provenance` 的命令指纹同源同向：**没有出处
= 失效**。

证据必须是**本轮写的**（2026-11-08）
------------------------------------
一个 VP 的产物目录是**跨轮复用**的（审计副本 ``ci_output.json`` 也住在里面），
所以上一轮写的 ``phase-<n>.xml`` 在下一轮开始时还在那儿。它不是本轮的证据 ——
当成是，就会把「本轮根本没跑过的用例」算成失败，修复轮于是去修一个不存在的
缺陷（2026-11-08 那一轮就是这么修的：修完照样红，因为那些用例一次都没跑过）。

所以门禁启动**之前**先把目录里旧的 ``phase-<n>.xml`` 清掉；门禁跑完之后目录里
剩下的，就是本轮写的。

另一条路：本轮**一张都没有**。门禁把整仓的跑派到了别处（例如派给一个 CI
runner）时，报告留在那边，本机自然没有。这种情况下 evidence 记
``junit_available: False`` 并说明原因，**不去读**本机上的残留 ——
「本轮拿不到」和「本轮没有失败」是两件事。

这个判据是**观测**，不是猜的：框架不认识项目自己的门禁脚本叫什么，也不该
认识（入口由项目决定，框架不得硬编码项目脚本名）。「这次有没有产出报告」是
门禁跑完看一眼目录就知道的事实 —— 目录在跑之前已经清空过，所以里面剩下的
就是本轮写的。

取证副本按轮次另存（2026-11-09）
--------------------------------
一个 VP 的产物目录是**跨轮复用**的，所以 ``ci_output.json`` 里留下的永远
是**最后一轮**的结论 —— 后一轮把它覆盖掉，前一轮的取证就没了。于是同一束
证据自相矛盾：产物文件里记的是后一轮的退出码，同目录的 gate 日志里记的
是前一轮的结论，谁也说不清自己引用的是哪一轮。

所以每一次运行除了 ``ci_output.json``（路径与语义一个字不改，**仍然是
full_ci 的唯一判据**）还另存一份 ``ci_output.round-<n>.json``：

* 副本用**独占创建**落地（``os.link``），后一轮因此**不可能**覆盖前一轮
  已经留下的副本；
* 轮次号写进**副本的**载荷（``round`` / ``round_source``），所以「这份产物属于哪
  一轮」是可以核对的，而不是从文件名猜；``ci_output.json`` 本身**只带契约
  字段** —— 写入器不替调用方加键；
* 轮次由**调用方**给出（``run_ci_verification(..., round_no=…)`` —— agent
  知道自己是第几轮），取不到时退回计划的 context pack，再取不到就**不写
  副本** —— 不猜。

副本写不出来**不改变判决**：判决在写副本之前就定了，取证是事后追认的
东西，不是判定的输入。

同一个目录跨轮复用
------------------
这个目录是**按验证点命名**的，所以一轮又一轮跑的是同一个目录 —— 上一轮写
进去的报告不会被清掉，读的时候又"目录里有什么就读什么"，于是**上一轮的失败
被当成本轮的失败读回来**。所以门禁启动之前先把这个目录下遗留的
``phase-*.xml`` 删掉（只删这个模式，目录本身和旁边的审计副本不动），读的时候
也只认**本轮**写出来的报告 —— 判据是**写下来的时刻**而不是目录里的文件名：
比门禁启动早的，一律不算本轮的证据（删不掉的那几份同样如此：它们没有被改写，
所以比门禁启动早）。

两套证据互不越界
----------------
``stdout_head`` / ``stderr_head`` 与 ``stdout_tail`` / ``stderr_tail`` 是
**截断**出来的文本，``lane_summaries`` 是从文本里**筛**出来的结论行，
``junit_phases`` / ``junit_failures`` 是**读** XML 读出来的结构化证据。
它们并列写在同一份 evidence 里，但**没有一条参与判定**：verdict 只由
退出码（及其 signal）决定，junit 读不出来只记 ``junit_error``。

轮次副本（2026-11-09）
---------------------
VP 的证据目录是**跨轮复用**的：``<plan>/vp_artifacts/<vp_id>/`` 在第 1 轮
和第 2 轮是同一个目录。所以 runner 在第 2 轮写 ``ci_output.json`` 时，
**覆盖**掉了第 1 轮写的那一份 —— 而「第 1 轮的门禁当时说了什么」正是
两轮结论不一致时唯一能查的东西。

所以每轮写**两个**文件：

* ``ci_output.json`` —— runner 写出的产物本身。**不含**轮次字段：契约里
  没有 ``round``，产物就不能有。
* ``ci_output.round-<n>.json`` —— 同一份证据，外加 ``round``（第几轮）与
  ``round_source``（轮次号从哪来：调用方 ``parameter``，还是上下文包
  ``context_pack``）。

轮次号优先取调用方给的正整数；没给（或给了 0 / 负数）就从
``<plan>/context/round-<n>.json`` 里取**最大**的 n（``<plan>`` =
``Path(artifact_dir).resolve().parent``）；两处都没有就**不写副本** ——
「第 0 轮」不是一轮。

副本用**硬链接**落地而不是 replace：链接不会落在已经被占用的名字上，
所以前一轮的副本**原样保留**（这是副本存在的全部理由）。副本写失败
**不改判决** —— 判决在写副本之前就定了，磁盘的问题不是代码的问题；
``.tmp`` 一定回收（残留对孤儿扫描是不可见的，只会跨轮悄悄堆积）。

契约从**自己脚下**解析（2026-11-10）
----------------------------------
产物契约 (``ci_artifact``) 由 runner 在写产物之前校验。它**不是**平铺
import —— 解析建立在 **runner 自己所在目录**上。

原因在加载器：``verification_ci_runner_loader`` 加载的是**被测树那份**
runner（从它的路径加载，名字是自己的），而 ``sys.path`` 上只有 **harness 的**
``backend/``。平铺 import 于是向 harness 要一个它未必带着的模块 ——
2026-11-09 的整仓门禁就是这么判的：被测树那份 runner 加载不了，回落成
harness 自己那份（``fallback_reason="ModuleNotFoundError: No module named
'ci_artifact'"``），分支上的交付物**一次都没被执行过**。

所以「跟 runner 一起发布的那份契约」就是 runner 用的那份。找不到就报错，
不静默降级成「不校验」。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from bounded_subprocess import run_bounded
from credentials import _FD_ENV_PREFIX as _SECRET_FD_ENV_PREFIX


def _load_ci_contract() -> Tuple[Any, str]:
    """The ``ci_contract`` module that belongs to **this** runner.

    This runner is loaded **by path** — the tree under test's own copy,
    reloaded every round — so a flat ``from ci_contract import ...``
    resolves through ``sys.path``: the *harness'* copy sits there, and
    the tree's copy usually does not.  On 2026-11-06 that made the
    tree's runner un-loadable at all
    (``ModuleNotFoundError: No module named 'ci_contract'``); the
    loader fell back to the harness' copy, and the plan's contract was
    read by **nobody** — the feature was dark, and the verdict said so
    only in a field nobody was looking at.

    The module **next to this file** is the one that belongs to it, so
    it is loaded from this file's own directory.  A flat import is the
    fallback for a runner that travels without its sibling.

    Returns the module and the file it was read from ("" when the
    module does not say where it came from).
    """
    sibling = Path(__file__).resolve().parent / "ci_contract.py"
    if sibling.is_file():
        digest = hashlib.sha1(str(sibling).encode("utf-8")).hexdigest()[:12]
        name = f"pdt_project_ci_contract_{digest}"
        spec = importlib.util.spec_from_file_location(name, str(sibling))
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            finally:
                sys.modules.pop(name, None)
            return module, str(sibling)
    import ci_contract  # noqa: PLC0415 - the fallback, by the old spelling

    return ci_contract, str(getattr(ci_contract, "__file__", "") or "")


_ci_contract, ci_contract_module_path = _load_ci_contract()

BUDGET_SOURCE_CONTRACT = _ci_contract.BUDGET_SOURCE_CONTRACT
FRAMEWORK_INCONCLUSIVE_EXIT_CODES = _ci_contract.FRAMEWORK_INCONCLUSIVE_EXIT_CODES
CONTRACT_FILENAME = _ci_contract.CONTRACT_FILENAME
CiContract = _ci_contract.CiContract
load_ci_contract = _ci_contract.load_ci_contract

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# The contract for the CI artifact — resolved next to this file
# ---------------------------------------------------------------------------
#
# ``ci_artifact`` is the one copy of the contract for ``ci_output.json``
# (see :mod:`ci_artifact`), and the runner checks its payload against it
# before writing it down.
#
# It is resolved from **this file's own directory**, not by a flat import.
# The reason is the loader: ``verification_ci_runner_loader`` loads the
# **tree under test's** runner from its path, under a name of its own, and
# puts only the **harness'** ``backend/`` on ``sys.path``.  A flat
# ``from ci_artifact import ...`` therefore asks the harness for a module it
# need not carry — and 2026-11-09's whole-repository gate judged a round
# with the **harness'** runner, because the tree under test's runner could
# not be loaded at all:
# ``fallback_reason="ModuleNotFoundError: No module named 'ci_artifact'"``.
# The contract that ships with the runner is the contract the runner uses.


def _load_ci_artifact_validator() -> Callable[..., List[str]]:
    """The validator, taken from the file that ships next to this one.

    The module is loaded under a name of its own (the digest convention
    ``verification_agent._load_service_manager`` uses) and is **not** kept
    in ``sys.modules`` afterwards: a long-lived process must not judge a
    later round by a contract that has changed on disk since.

    Never degrades.  When the file is not next to the runner either, the
    flat import is tried once — and if that fails too, the ImportError
    propagates and the round does not judge at all.  A validator that
    cannot be found has to stop the round: a round that quietly stopped
    checking its artifact is worse than one that says it cannot.
    """
    module_path = Path(__file__).resolve().parent / "ci_artifact.py"
    if module_path.is_file():
        digest = hashlib.sha1(
            str(module_path).encode("utf-8"),
        ).hexdigest()[:12]
        module_name = f"pdt_ci_artifact_{digest}"
        spec = importlib.util.spec_from_file_location(
            module_name, str(module_path),
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"no loader for {module_path}")
        module = importlib.util.module_from_spec(spec)
        # Registered while it executes, so a module that looks itself up
        # by ``__name__`` finds itself; removed again afterwards, so the
        # registry keeps describing the modules that are really there.
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        finally:
            sys.modules.pop(module_name, None)
        validator = getattr(module, "validate_ci_artifact", None)
        if not callable(validator):
            raise ImportError(
                f"{module_path} does not offer validate_ci_artifact",
            )
        return validator

    from ci_artifact import validate_ci_artifact  # noqa: PLC0415

    return validate_ci_artifact


validate_ci_artifact = _load_ci_artifact_validator()

STATUS_PASSED = "PASSED"
STATUS_FAILED = "FAILED"

#: The gate could not decide: its budget ran out, or the host could not
#: be measured.  The gate has three exit codes (0 passed / 1 a phase
#: failed / 3 could not decide) and exit 3 says nothing about the code.
#:
#: It must not be reported as :data:`STATUS_FAILED`: a FAILED verdict is
#: what the repair loop turns into a fix task, and a machine that ran
#: out of time has not proven a deliverable defective.
STATUS_INCONCLUSIVE = "INCONCLUSIVE"

#: The one field a ``full_ci`` VP must declare.
CI_ENTRY_FIELD = "ci_entry"

#: 工件里"这是在哪棵树上跑出来的"的字段名（**只读，不写**）。
#:
#: 2026-10-27：工件不带出处就无法自证，于是上一轮的 ``exit_code`` 可以
#: 直接被当成本轮的结论（VP-029）。**结论只对产生它的那份代码有效** ——
#: 出处必须写在结论旁边。
#:
#: 2026-11-20（合并 base）：出处不再作为**工件自己的字段**写下去 ——
#: 工件的字段集是封闭的（:mod:`ci_artifact` 里那份契约，生产方 / 消费方 /
#: 测试三边共用），多写一个字段就是工件违反自己那份契约。出处写在契约里
#: 已经有了的 ``verifier_source.git_head`` 上（判它的那个文件、它的
#: sha256、它那棵树的 HEAD）；裁决上另有 ``judged_head``。
#:
#: 这个名字留在这里，是为了**读旧工件**：2026-11-20 之前写下的工件把出处
#: 记在 ``head_sha`` 里，判定前读它时认得。
HEAD_SHA_FIELD = "head_sha"

#: 裁决里"判它的是哪次提交"的字段名。
#:
#: 与 :data:`verification_agent.JUDGED_HEAD_FIELD` 是同一个字符串。那个
#: 模块 import 本模块，反向 import 会成环，所以这里各写一份 —— 由一条
#: 测试（``test_judged_head_field_name_is_shared_by_agent_and_executor``）
#: 钉住两者相同，不靠人记。
JUDGED_HEAD_FIELD = "judged_head"

#: The verification method that has **two sub-classes** (2026-11-04，arch
#: 决策点 7 —— e2e 与 UI 解耦）。
#:
#: ``e2e`` 以前只有一种意思：「真开浏览器」。于是本地 CLI / 服务级的端到端
#: 也得起一个 LLM 子会话去驱动一个它根本没有的浏览器，判定落在子 agent 的
#: 自报上。拆成两类之后：
#:
#: * :data:`E2E_KIND_BROWSER` —— 保留现状：子 agent 驱动真实浏览器。
#: * :data:`E2E_KIND_COMMAND` —— 声明一条入口命令，**框架直接执行**，
#:   判定是退出码的纯函数（与 ``full_ci`` 同一档，不起 LLM）。
E2E_METHOD = "e2e"

#: The field that names which sub-class an ``e2e`` VP is.
E2E_KIND_FIELD = "e2e_kind"

#: The browser sub-class —— the sub-agent's job, not the framework's.
E2E_KIND_BROWSER = "browser"

#: The command sub-class —— the framework runs the entry and reads the exit code.
E2E_KIND_COMMAND = "command"

#: The field a ``command`` sub-class declares its entry in.
ENTRY_COMMAND_FIELD = "entry_command"

#: The directory the per-round context packs live in, under the plan's
#: own directory (``<plan>/context/round-<n>.json``).
#:
#: The pack is written by :mod:`context_pack` and read by every
#: sub-agent of the round; it is the one file that says which round is
#: running.  The runner asks it for the round number when its caller
#: does not know it.
CONTEXT_PACK_DIRNAME = "context"

#: The file name one round's context pack has.  A file that does not
#: match is not a pack: it is somebody else's file.
_CONTEXT_PACK_FILENAME_RE = re.compile(r"^round-(\d+)\.json$")

#: The round number came from the caller.
ROUND_SOURCE_PARAMETER = "parameter"

#: The round number came from the plan's context pack.
ROUND_SOURCE_CONTEXT_PACK = "context_pack"

#: The round number came from the payload's own ``round`` key — what a
#: caller that already knew the round wrote into the evidence.
ROUND_SOURCE_PAYLOAD = "payload"

#: Ceiling for a full CI gate. A whole-repo nightly run is measured in
#: tens of minutes (a whole workspace build plus the full test suite), so
#: the default is deliberately far
#: above the Phase-1 evidence-command ceiling (600s). It is still a hard
#: cap: a hung gate is killed and reported, not left to eat the round.
#:
#: 2026-10-31 (VP-020): 3600 was **smaller than the gate's own cost**.
#: The three lanes measured 3457.67 s in total (unit 478.27 s, e2e
#: 2348.75 s, wallclock 630.65 s) — a margin of 142 s, 3.9 % — and the
#: host's load moves that number: the unit lane alone measured 822.48 s
#: on a busier host, so the whole gate passed 3600 s and was killed by
#: this budget **before it had finished**. The default is therefore
#: 7200 s, roughly twice the measured cost.
DEFAULT_CI_TIMEOUT_SECONDS = 7200

#: The floor a whole-repo gate's budget may not fall below.
#:
#: A plan declares its own ``ci_timeout_seconds``, but the plan cannot be
#: corrected from the outside: ``verification_plan_delta`` only knows
#: ``add`` / ``obsolete`` / ``replacement_for``, so a budget that was
#: written too small stays too small. The runner therefore reads a
#: declared budget as a **floor, not a ceiling** for ``full_ci`` — the
#: declared value is honoured when it is larger, and raised to this
#: floor when it is smaller. Other verification methods are untouched:
#: a 120 s api_test is not a whole-repo gate.
MIN_FULL_CI_TIMEOUT_SECONDS = 7200

#:
#: 2026-10-31: this default is the **fallback** for the case where
#: neither the gate nor the VP declares a budget.  When the gate
#: declares one of its own (``GATE_BUDGET_SECONDS_*`` in
#: ``scripts/run_tests.sh``), that declaration is the truth and the
#: watchdog is derived from it — see :func:`ci_timeout`.
#: The margin the watchdog adds to the budget the gate declares.
#:
#: The gate stops *itself* at its budget and prints a verdict; the
#: margin is the time it needs to finish that verdict, write its
#: summary and be reaped.  Without it the watchdog would fire in the
#: very second the gate is trying to report that it ran out of time.
GATE_BUDGET_MARGIN_SECONDS = 300

#: Where the gate lives inside a project, relative to the project root.
GATE_SCRIPT_RELATIVE_PATH = ("scripts", "run_tests.sh")

#: The declaration the gate publishes its budget with.  The gate is the
#: single source of truth — the watchdog reads the number out of the
#: gate's own script rather than keeping a second copy of it, which is
#: how the two budgets drifted apart in the first place.
_GATE_BUDGET_RE = re.compile(
    r"^GATE_BUDGET_SECONDS_([A-Z0-9]+)=([0-9]+)\s*$", re.MULTILINE
)

#: The lane a ``--lane`` argument names, in either spelling.
_LANE_ARGUMENT_RE = re.compile(r"(?:^|\s)--lane(?:=|\s+)([A-Za-z0-9_]+)")

#: The machine-readable lines of the gate's own summary.
_GATE_BUDGET_LINE_RE = re.compile(r"^gate budget:\s*(\d+)s\s*$", re.MULTILINE)
_GATE_ELAPSED_LINE_RE = re.compile(r"^gate elapsed:\s*(\d+)s\s*$", re.MULTILINE)
_GATE_EXHAUSTED_LINE_RE = re.compile(
    r"^gate budget exhausted in:\s*(.+?)\s*$", re.MULTILINE
)
_GATE_VERDICT_LINE_RE = re.compile(
    r"^gate:\s*([A-Z]+)\s*\(exit (\d+)\)", re.MULTILINE
)
_GATE_PHASE_HEADER_RE = re.compile(r"^=== phase (.+?) ===\s*$", re.MULTILINE)

#: The gate's own account of the host it ran on.  The gate measures the
#: host before it runs anything, and says what it found on this line;
#: a runner that does not read it throws away the one fact that
#: separates "the code is broken" from "the machine could not keep
#: time".
_GATE_HOST_MEASURABLE_LINE_RE = re.compile(
    r"^host measurability:\s*(.+?)\s*$", re.MULTILINE
)

#: Output kept per stream in the verdict evidence — head **and** tail.
MAX_OUTPUT_CHARS = 4000

#: The exit code the repository's gate uses for "the run could not
#: decide" (the host could not be measured, or a phase called itself
#: inconclusive). It is **not** a code failure, and it is not the same
#: thing as exit 1.
#:
#: This is the framework's **default**, not a fact about every gate:
#: a plan declares its own exit codes in ``<plan_dir>/ci_contract.json``
#: (see :mod:`ci_contract`), and the runner reads that declaration.  The
#: number here is what a plan that writes no contract gets.
GATE_INCONCLUSIVE_EXIT_CODE = FRAMEWORK_INCONCLUSIVE_EXIT_CODES[0]

#: The machine-readable signals this runner emits. They are the names
#: :mod:`verification.failure_triage` knows, so the four-class triage
#: decides them by rule instead of guessing from the text.
SIGNAL_GATE_FAILED = "gate_failed"
SIGNAL_GATE_INCONCLUSIVE = "gate_inconclusive"
SIGNAL_TIMEOUT = "timeout"
SIGNAL_GATE_NOT_EXECUTABLE = "gate_not_executable"

#: The evidence key that carries the **machine-written** identity of a
#: failure (2026-11-04, VP-012 round 4).
#:
#: The round's fingerprint falls back to the ``legacy-v2`` rule — which
#: hashes the judgment LLM's *prose* — whenever it is given no
#: machine-written ids.  Prose differs from round to round, so the same
#: defect fingerprinted differently every round and the loop read it as
#: "the root cause has evolved".  This key is the pipe that feeds the
#: ``identity-v1`` rule instead: a set of ids that describe **what
#: broke**, not how the run looked.
#:
#: 2026-11-14: the two places that **write** this key spell it out
#: literally (``"failure_identity"``) instead of using this constant,
#: because the CI artifact contract (:mod:`ci_artifact`) is **derived
#: from this file's own source** and a key built from a constant is
#: invisible to that derivation — an invisible key is a key the contract
#: does not allow, and the runner would then reject its own artifact.
#: The contract's own pinning test
#: (``tests/unit/test_ci_artifact_schema.py``) fails the moment the
#: runner and the contract drift apart.
FAILURE_IDENTITY_FIELD = "failure_identity"

#: 2026-11-14（合并 origin/main@ecc5d9ee 时留下的缺口）：CI artifact 的契约
#: （:mod:`ci_artifact` 的 ``CI_ARTIFACT_FIELDS``）是**从本文件的源码推导**
#: 出来的 —— 本文件写进 evidence 的每一个键都必须在契约的允许集合里，
#: 否则 runner 会拒绝自己的 artifact（见上面 ``FAILURE_IDENTITY_FIELD``
#: 的说明，以及 ``tests/unit/test_ci_artifact_schema.py`` 的钉住测试）。
#:
#: 本分支在 junit 证据上多写了三个键：``junit_fresh``（本轮是否产出了
#: junit）、``junit_note``（"本轮未产出 junit"）、``junit_stale_cleanup_error``
#: （上一轮遗留报告清理失败的原因）。**2026-11-20：契约的允许集合已经补上
#: 这三个键**（``ci_artifact.py`` 里以字面量写出），这个缺口到此关闭 ——
#: runner 写出的 artifact 现在能通过它自己的契约。
#:
#: 注意：这三个键在下面是**字面量**写的，不是从常量拼出来的 —— 契约的
#: 推导认不出用常量拼出来的键。

#: The lines that carry a lane's conclusion. A gate run that is killed
#: mid-way still has to answer "which lanes finished, and what did they
#: say" — and the answer is in these lines, not in the tail of the
#: progress bar.
#:
#: The shapes come from the two producers: pytest's own summary banner
#: (``= 1 failed, 10530 passed, … in 822.48s (0:13:42) =``) and the
#: gate script's summary block (``phase 1/3 (parallel): passed``,
#: ``gate: FAIL (exit 1) — a phase failed``). The failing cases are
#: included too: "which test failed" is the first question anybody asks
#: of a red gate.
_LANE_SUMMARY_RE = re.compile(
    r"^(?:=+\s.*\s=+$"                        # pytest's summary banner
    r"|\d+\s+(?:failed|passed|error|errors|xfailed|xpassed|skipped"
    r"|deselected)\b.*\bin\s+[\d.]+s"        # pytest's summary, undecorated
    r"|phase\s+\d+/\d+"                       # the gate's per-phase verdict
    r"|gate:"                                # the gate's own verdict
    r"|host (?:measurability|timing probe):"  # the host's own measurement
    r"|(?:FAILED|ERROR)\s+\S+"               # a failing case (short summary)
    r"|\S+::\S+.*\b(?:FAILED|ERROR)\b)"      # a failing case (verbose mode)
)

#: How an entry command declares the **marker selection** it runs: a
#: quoted expression behind the ``-m`` flag.
#:
#: The quotes are what tells a selection from the interpreter's own
#: ``-m module`` flag: ``python3 -m pytest … -m "e2e or integration"``
#: uses both, and only the quoted one says **which** tests the command
#: chose.  A selection nobody can read is not a selection.
_MARKER_SELECTION_RE = re.compile(r"-m\s+([\"'])(.+?)\1")

#: Directories the lane scan never walks: version control's own, the
#: vendored trees, the virtualenvs, the build output.  They are big,
#: they are not the project's own scripts, and a scan that reads them
#: buys nothing.
_LANE_SCAN_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".bzr",
    ".venv", "venv", "env", ".env",
    "node_modules", "bower_components", "vendor",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".tox", ".nox", ".idea", ".vscode",
    "dist", "build", "site-packages", ".eggs",
})

#: The ceiling on how many scripts one lane scan reads, and on how deep
#: it walks.  Both are here for the same reason: a verdict must not be
#: able to cost more than the gate it grades.  A scan that hits the
#: ceiling says **less**, never more — it stops looking, so a declarer
#: it did not reach is not named (a verdict that says nothing is
#: harmless; a verdict that names the wrong script is not).
_LANE_SCAN_MAX_FILES = 4000
_LANE_SCAN_MAX_DEPTH = 12

#: The environment variable that tells the gate script where to write one
#: junit report per phase.
#:
#: The gate runs three phases back to back, and the verdict keeps only
#: the last :data:`MAX_OUTPUT_CHARS` characters of the whole run's
#: output — so a failure in phase 1 is gone from the evidence by the
#: time phase 3 ends.  A junit report per phase is what makes the
#: failure locatable again: each phase writes its own report, and a
#: report *names* the cases that failed instead of leaving them in a
#: scrolled-off stream.
GATE_JUNIT_DIR_ENV = "PDT_GATE_JUNIT_DIR"

#: The environment variable that tells the gate script where to write its
#: **structured verdict**.
#:
#: The exit code of a gate says one thing: "did it pass".  It cannot say
#: which stage went red, how many things failed, or what the first error
#: was — so a reader of the verdict has to go and dig through a scrolled
#: off stdout to find out.  A gate that writes a verdict file says all
#: three in one machine-readable place, and the framework grades THAT.
#:
#: The directory is the same per-VP directory the junit reports go to,
#: because both are this round's evidence about this round.
GATE_RESULT_DIR_ENV = "PDT_GATE_RESULT_DIR"

#: The name of the structured verdict file inside that directory.
GATE_RESULT_FILENAME = "pdt-gate-result.json"

#: The schema the verdict file must declare.  A file that declares
#: anything else is not a verdict this framework knows how to read.
GATE_RESULT_SCHEMA = "pdt-gate/v1"

#: The verdicts a gate may declare for the run as a whole.
GATE_RESULT_STATUSES: Tuple[str, ...] = ("pass", "fail", "inconclusive")

#: The verdicts a single stage may declare.
GATE_STAGE_STATUSES: Tuple[str, ...] = (
    "pass", "fail", "skipped", "inconclusive",
)

#: Ceiling on the number of failures the evidence carries.  A gate that
#: fails five thousand cases says less with five thousand entries than
#: with the first fifty — and the total is in ``junit_phases`` either
#: way, so nothing is hidden by the ceiling.
MAX_JUNIT_FAILURES = 50

#: Ceiling on the length of a failure's first line.  The line is a
#: pointer ("assert 41 == 42"), not the traceback: the whole traceback
#: is in the junit file the evidence names.
MAX_JUNIT_MESSAGE_CHARS = 300

#: The name of the per-round copy of the audit artifact.
#:
#: The artifact directory of a VP is reused across rounds, so the live
#: audit copy (``ci_output.json``) holds the verdict of the **newest**
#: round, and the forensics of an earlier round are gone the moment the
#: next round writes.  A conclusion that quotes the file therefore
#: quotes whichever round wrote it last -- which is how a report ended
#: up claiming one exit code while the artifact next to it held
#: another.  The copy is named after the round, so the round a claim
#: belongs to is in the file name.
ROUND_ARTIFACT_TEMPLATE = "ci_output.round-{round_no}.json"

#: The directory of a plan's context packs, relative to the plan
#: directory.  One pack per round; the newest one names the round a
#: run belongs to.
CONTEXT_PACK_DIRNAME = "context"

#: How long the runner waits for a killed gate's owner to be *observed*
#: gone before it judges who may give a registered process back.
#:
#: The gate is killed from the outside, and the processes it started are
#: written down against *it* as their owner.  While that owner is still
#: there the reaper leaves them alone -- correctly: an owner that is
#: still there may want the process.  The runner is the process that
#: outlives the gate, so the runner is the process that waits for that
#: window to close.  The wait is bounded, because an owner that is
#: still there after it is somebody who is *not* going away.
REAP_OWNER_TIMEOUT_SECONDS = 5.0

#: How long one wait between two sweeps sleeps.
REAP_POLL_SECONDS = 0.25

#: How much slack a junit report's timestamp is given when it is checked
#: against the instant the gate started.
#:
#: A filesystem that stores an mtime with one-second resolution rounds
#: it **down**, so a report written a fraction of a second after the
#: gate started can carry a timestamp slightly *before* the gate
#: started.  One second of slack covers that rounding.
#:
#: The slack does not let an earlier round's report in: the runner
#: deletes those before the gate starts (see
#: :func:`_clear_stale_junit_reports`), and a report that survived the
#: deletion because it could not be removed is older than the gate
#: start all the same.
JUNIT_MTIME_SLACK_SECONDS = 1.0

#: How much slack a junit report gets before it counts as "not written
#: by this round".  The filesystem's timestamp granularity is not exact
#: and the runner's clock is not the gate's clock, so a report written a
#: fraction of a second before the runner took its timestamp is still
#: this round's report.  One second is wider than any of that.
#:
#: It is the **same width** as :data:`JUNIT_MTIME_SLACK_SECONDS` — one
#: rule, one number: the two names are the same bound seen from the
#: two sides that need it (the reader that filters and the writer that
#: clears), and two numbers that happen to be equal today would drift
#: apart tomorrow.
JUNIT_FRESHNESS_TOLERANCE_SECONDS = JUNIT_MTIME_SLACK_SECONDS

#: 结构性收窄标记 —— 一条 ``ci_entry`` 命中任何一个，说明它指的不是"整仓"，
#: 而是"某个测试子集"。``full_ci`` 的职责是整仓门禁，收窄过的入口属于
#: Phase 1（而且 Phase 1 不该跑命令，见模块 docstring）。
#:
#: 这些刻意只放**结构性**标记（选择器 / 单文件 / 节点 id），不做"命令里有没有
#: 出现某个词"的语义猜测 —— 2026-09-16 那次裸子串匹配（``re.compile("e2e")``
#: 命中的是路径 ``tests/e2e/tooltip.spec.ts``，把 5 条只跑单个 spec 的
#: 有界 VP 误提升成 Phase 2）就是栽在这种猜测上。
#:
#: ``::`` 是 pytest 的用例节点分隔符（``tests/test_x.py::TestY::test_z``）
#: —— 出现它就说明点名到了具体用例，不是跑整套。
NODE_ID_MARKER = "::"

#: pytest 的用例收窄选择器 —— 用了它就不是"跑整套"。
_PYTEST_NARROWING_FLAGS = ("-k", "--keyword", "-m", "--markexpr")

#: python 解释器的可执行文件名 —— ``python`` / ``python3`` / ``python3.11``
#: / ``python3.exe``（含 Windows 的 ``.exe`` 后缀）。
#:
#: 存在的理由：``-m`` 是唯一一个**拼写会撞车**的收窄选择器。
#: ``python3 -m pytest backend/tests`` 里的 ``-m`` 是**解释器**的"以模块
#: 方式运行"标志（``-m pytest``），后面的 ``pytest backend/tests`` 跑的是
#: 整个目录 —— 但旧判据只看 token 本身，把解释器的 ``-m`` 当成了 pytest 的
#: ``--markexpr`` 简写，于是把一条**整仓**入口判成"收窄了验证范围"，
#: 门禁一行都没跑（2026-10-24 的 VP-019）。
#:
#: 判据：``-m`` 紧跟在 python 解释器后面 → 它属于解释器，不算收窄；
#: 否则 → 它是 pytest 自己的选择器，照旧判为收窄。
_PYTHON_INTERPRETER_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$")

#: cargo test 的收窄选择器。
_CARGO_NARROWING_FLAGS = ("--test", "--lib", "--bins", "--examples", "--doc")

#: 单文件后缀：入口点名到一个测试文件就是收窄。
_TEST_FILE_SUFFIXES = (
    ".spec.ts", ".spec.js", ".spec.tsx",
    ".test.ts", ".test.js", ".test.tsx",
)

#: Shell executables whose ``-c`` flag takes a *command string*.
#:
#: The payload of such a flag is a whole command line, not an argument —
#: it has to be split again before the paths inside it can be read.
_SHELL_BINARIES = frozenset({"bash", "sh", "zsh", "dash", "ksh"})

#: Letters allowed in a shell flag cluster that carries a command string.
#: ``-c`` / ``-lc`` / ``-ic`` qualify; ``--norc`` does not (it contains a
#: ``c`` but is not a command-string flag).
_SHELL_COMMAND_FLAG_LETTERS = frozenset("cliev")

#: Shell options that take a value of their own (``bash -o pipefail -c …``).
_SHELL_OPTIONS_WITH_VALUE = frozenset({"-o", "+o"})

#: Characters that end a command inside a compound command line.
_COMMAND_SEPARATORS = ";&|"

#: Shell grouping punctuation: ``(`` opens a group, ``)`` closes one.
#:
#: A bracket is **not** part of the token it is glued to: ``(test`` is the
#: ``test`` builtin, and ``backend/.venv)`` is the path ``backend/.venv``
#: with the group's closing bracket stuck to it.  Reading the bracket as
#: part of the path made the pre-flight look up a path that can never
#: exist — and it hid the ``cd`` of ``(cd backend && …)``, so the paths
#: after it were resolved against the wrong directory (2026-11-05).
#:
#: 2026-11-04 (this branch): the brackets were **reserved words** of
#: their own — the reader tokenised them away instead of stripping them
#: off the edge of a word.  2026-11-06 (main) keeps the edge rule (see
#: :func:`_normalize_token`): it drops the same bracket without breaking
#: the ``)`` that closes a command substitution in the middle of a word.
_GROUPING_PREFIX = "("
_GROUPING_SUFFIX = ")"

#: Commands whose operands *create* a path.
#:
#: ``ln`` creates its last operand, ``mkdir`` / ``touch`` create all of
#: theirs, ``cp`` / ``mv`` create their last one (the destination).  An
#: entry is allowed to build the very path it goes on to read — that is
#: how a fresh worktree bootstraps its own virtualenv
#: (``ln -sfn … backend/.venv``), and the pre-flight must not call such
#: an entry "it reads a path that does not exist".
#:
#: Only the *producer* position is exempt.  The consumed side of the
#: same command (``cp missing.txt out.txt``) still has to exist.
#:
#: ``install`` is here too (2026-11-01, 本分支的 VP-018 自建路径修复):
#: ``install -m 755 src dst`` creates ``dst`` exactly like ``cp`` does.
_PATH_CREATING_COMMANDS = {
    "ln": "last",
    "mkdir": "all",
    "touch": "all",
    "cp": "last",
    "mv": "last",
    "install": "last",
}

#: An environment assignment in front of a command (``FOO=bar cmd``).
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: Shell 操作符 —— 一条 ``ci_entry`` 里出现任何一个，说明它是**内联复合命令**
#: （自己拼出来的命令链），而不是"对项目适配脚本的一次调用"。
#:
#: 2026-11-05（arch 决策点 2 —— VP 校验）：整仓门禁必须由**项目适配脚本**
#: 执行。内联复合命令（``(test -e backend/.venv) && bash scripts/run_tests.sh``）
#: 把「跑不跑」「跑哪一段」「失败了算谁的」全写进了 ``ci_entry`` —— 于是同一条
#: 门禁在不同机器上跑的是**不同的东西**，退出码也不再是「整仓门禁」这一条判据。
#:
#: 重定向（``2>&1``）同样算：它把 shell 的语义也塞进了入口。
_COMPOUND_ENTRY_OPERATORS = ("&&", "||", ";", "(", ")", "|", ">", "<")


@dataclass
class SchemaIssue:
    """One reason a ``full_ci`` VP cannot be executed as declared.

    ``kind`` says **which** reason it is, in machine-readable form.
    The dispatcher asks the runner "can you take this point?" and
    believes the answer — so it has to be able to tell the two kinds
    apart without re-deriving the rule:

    * ``"schema"`` — the point cannot be executed at all (no
      ``ci_entry``, a narrowed entry, …).  Nothing can judge it, so it
      belongs on the LLM path.
    * ``"path_missing"`` — the entry names a path that is not in the
      tree.  The gate **can** judge it: it runs, and it reports a
      machine-written failure (exit code, failing cases, artifact).
      That verdict is worth more than a model's opinion of it, so this
      kind does not send the point to the LLM path.
    """

    vp_id: str
    detail: str
    kind: str = "schema"
    #: The machine-written **rule** that fired — the identity of the
    #: defect.  ``detail`` is the human-readable explanation; this is
    #: the part that stays the same when the explanation is reworded.
    code: str = ""
    #: The machine-written **subject** of the rule: the offending path,
    #: the narrowed target.  Empty when the rule has no subject.
    subject: str = ""

    def to_dict(self) -> Dict[str, str]:
        return {
            "vp_id": self.vp_id,
            "detail": self.detail,
            "kind": self.kind,
            "code": self.code,
            "subject": self.subject,
        }

    def failure_id(self) -> str:
        """The machine-written identity of this defect.

        The failure identity has to be the same whenever the defect is
        the same — including when the round's report words it
        differently.  So it is built from the **rule** and its
        **subject**, never from ``detail``: the detail is prose, and
        prose is what the report rewords from round to round.

        On 2026-11-05 that difference cost a whole round: the same
        schema rejection produced three different failure fingerprints
        (``a61e387a…`` / ``be0a4e42…`` / ``db929c18…``) because the
        fingerprint hashed the report's first line of evidence, and the
        report reworded it every round.  Three narratives, one defect,
        two false "the root cause changed" signals.
        """
        code = str(self.code or "").strip() or "unknown"
        subject = str(self.subject or "").strip()
        if subject:
            return f"schema:{code}:{subject}"
        return f"schema:{code}"


@dataclass
class CiRunResult:
    """Everything one ``full_ci`` gate produced — verdict plus raw basis."""

    status: str = STATUS_FAILED
    reasons: List[str] = field(default_factory=list)
    evidence: Dict[str, Any] = field(default_factory=dict)
    #: 判它的那次提交（开跑前取定的 HEAD）。空串 = 不知道判在哪棵树上。
    judged_head: str = ""

    def to_verdict_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "status": self.status,
            "reasons": list(self.reasons),
            "evidence": dict(self.evidence),
        }
        if self.judged_head:
            out[JUDGED_HEAD_FIELD] = self.judged_head
        return out


# ---------------------------------------------------------------------------
# Schema + anti-narrowing validation (pure — reused by the plan guard)
# ---------------------------------------------------------------------------


def _belongs_to_python_interpreter(tokens: List[str], index: int) -> bool:
    """Is ``tokens[index]`` a ``-m`` that belongs to a python interpreter?

    True means the ``-m`` is the interpreter's "run this module" flag
    (``python3 -m pytest``), not pytest's ``--markexpr`` shorthand.

    The discriminator is the token in front of the ``-m``: when its
    basename is a python interpreter (``python`` / ``python3`` /
    ``python3.11`` / ``python3.exe``) the ``-m`` is the interpreter's.
    A ``-m`` with nothing in front of it — or with anything else in
    front of it — stays pytest's, and stays a narrowing signal.
    """
    if index == 0:
        return False
    previous = tokens[index - 1]
    if previous.startswith("-"):
        # A flag cannot be an interpreter path; ``-m`` after another
        # flag is pytest's own selector.
        return False
    return bool(_PYTHON_INTERPRETER_RE.match(os.path.basename(previous)))


def looks_narrowed(entry: str) -> Optional[str]:
    """Return why ``entry`` is a *scoped* command rather than a full gate.

    ``None`` means "no narrowing marker found" — which is not the same as
    "provably whole-repo". The plan-time guard (``verification_plan_completeness``)
    carries the positive check (does it reference a real repo entry
    point?); this function carries the negative one, which is the part
    that stops ``ci_entry`` from decaying back into a general-purpose
    ``test_command``.

    One marker has an exception: ``-m``. ``python3 -m pytest <dir>``
    puts a ``-m`` on the command line that belongs to the *interpreter*
    ("run this module"), not to pytest — the entry still runs the whole
    directory. See :func:`_belongs_to_python_interpreter` for how the
    two are told apart. Every other marker keeps its plain reading.
    """
    text = str(entry or "").strip()
    if not text:
        return None

    lowered = text.lower()
    for suffix in _TEST_FILE_SUFFIXES:
        if suffix in lowered:
            return f"入口点名到单个测试文件（`{suffix}`）"

    if NODE_ID_MARKER in text:
        return f"入口点名到具体用例（`{NODE_ID_MARKER}` 节点语法）"

    try:
        tokens = shlex.split(text)
    except ValueError:
        # Unbalanced quotes — the shell will decide at run time. Not a
        # narrowing signal, so don't claim it is one.
        tokens = text.split()

    for index, token in enumerate(tokens):
        if any(flag == token or token.startswith(flag + "=")
               for flag in _PYTEST_NARROWING_FLAGS):
            if token == "-m" and _belongs_to_python_interpreter(tokens, index):
                # ``python3 -m pytest …`` —— 这个 ``-m`` 是解释器的
                # "以模块方式运行"标志，不是 pytest 的 markexpr。入口
                # 跑的是 ``pytest`` 后面的整个目标，不是收窄过的用例集。
                continue
            return f"入口用了用例收窄选择器 `{token}`"
        if any(flag == token for flag in _CARGO_NARROWING_FLAGS):
            return f"入口用了收窄选择器 `{token}`"

    # ``pytest path/to/test_x.py`` (or a bare test file path) is a
    # narrowed run even without a flag.
    for token in tokens:
        if token.startswith("-"):
            continue
        base = os.path.basename(token)
        if base.startswith("test_") and base.endswith(".py"):
            return f"入口点名到单个测试文件（`{token}`）"
        if base.endswith("_test.rs"):
            return f"入口点名到单个测试文件（`{token}`）"

    return None


def compound_operators(entry: str) -> List[str]:
    """The shell operators ``entry`` contains, in a fixed order.

    An empty list means "one command" — the shape a ``ci_entry`` is
    supposed to have: **one call to the project's adapter script**.

    A non-empty list means the entry is an **inline compound command**:
    it decides for itself what to run, in what order, and what a failure
    means.  See :data:`_COMPOUND_ENTRY_OPERATORS` for why that is not
    an acceptable whole-repo gate.
    """
    text = str(entry or "")
    found: List[str] = []
    for op in _COMPOUND_ENTRY_OPERATORS:
        # ``||`` already covers ``|`` and ``&&`` already covers ``&`` — a
        # redundant entry in the message is noise, not information.
        if op in text and not any(op in seen for seen in found):
            found.append(op)
    return found


def _referenced_paths(entry: str, project_dir: Optional[Path] = None) -> List[str]:
    """Path-like tokens in ``entry`` that look repo-local.

    Heuristic on purpose, and only used for the *existence* check: a
    token with a ``/`` or a known script suffix that isn't an absolute
    path and isn't a URL.

    A ``ci_entry`` is a *shell* command line, so the reader has to
    understand compound commands — otherwise the entry is misread and the
    gate is rejected before it runs:

    * the payload of a shell's ``-c`` flag (``bash -c 'cd backend && …'``)
      is a command **string**, not an argument: it is split again, and
      the paths inside it are read as paths;
    * a ``cd <dir>`` moves the commands that follow it into ``<dir>``, so
      a relative path named after it is relative to that directory, not
      to the repository root (``state_machine/tests`` after
      ``cd backend`` is ``backend/state_machine/tests``);
    * the grouping parentheses of a compound command are reserved words
      (punctuation), not part of the word they are glued to: ``(test`` is
      the ``test`` builtin and ``backend/.venv)`` is the path
      ``backend/.venv``.

    The flag / absolute-path / URL skip rules are unchanged, and the
    existence check in :func:`validate_vp` is not relaxed: a path that
    cannot be found is still an issue — unless the entry itself creates
    it (see :func:`_missing_referenced_paths`).
    """
    referenced, _created = _collect_entry_paths(entry)
    return referenced


def _created_paths(entry: str) -> Set[str]:
    """Repo-relative paths ``entry`` brings into being itself.

    The counterpart of :func:`_referenced_paths`: the paths this entry
    **creates** (``ln -s src dst`` creates ``dst``) rather than merely
    reads.  Such a path is not an input the entry depends on, so the
    existence check in :func:`validate_vp` does not apply to it.

    Both halves are read from the same scan (:func:`_collect_entry_paths`),
    so the two views can never disagree about where a command ends.
    """
    _referenced, created = _collect_entry_paths(entry)
    return set(created)


def _split_command_text(text: str) -> List[str]:
    """Split one command line into tokens, tolerating unbalanced quotes.

    The split is plain ``shlex``: quoted text keeps its metacharacters
    (``'a;b'`` is one word, the way the shell reads it) and a command
    substitution stays readable — ``$(dirname "$0")/ci_gha.sh`` comes
    out as ``['$(dirname', '$0)/ci_gha.sh']``, so the path it names is
    ``$0)/ci_gha.sh`` and not a name the pre-flight could never look up.

    2026-11-04 (this branch): the grouping parentheses were reserved
    words of their own, so ``(test -e x || …) && cmd`` came out as
    separate tokens.  2026-11-06 (main) fixed the same defect — the
    closing bracket glued to a path — from the other end: the bracket is
    stripped from the **edge** of a token (:func:`_normalize_token`)
    instead of being tokenised away.  The edge rule keeps both readings:
    ``backend/.venv)`` still reads as ``backend/.venv`` (the defect this
    branch was fixing), and the ``)`` that closes a command substitution
    in the middle of a word stays where the shell put it.
    """
    try:
        return shlex.split(text)
    except ValueError:
        # Unbalanced quotes — the shell will decide at run time.
        return text.split()


def _normalize_token(token: str) -> str:
    """Strip the shell punctuation that is not part of a token's meaning.

    * the command separators (``&&`` / ``||`` / ``;`` / ``|``) at the end;
    * the grouping brackets at either end (``(`` … ``)``).

    A token that is *only* punctuation normalises to the empty string,
    which the reader takes as "a separator".
    """
    text = token.rstrip(_COMMAND_SEPARATORS)
    if not text:
        return ""
    return text.lstrip(_GROUPING_PREFIX).rstrip(_GROUPING_SUFFIX)


def _token_ends_command(token: str) -> bool:
    """Did this token carry the separator that ends its command?

    ``backend/.venv;`` — the path and the separator are **one** token, so
    the command ends there and the next token starts a new one.  A
    separator that stands on its own (``&&`` / ``||`` / ``;`` …) is a
    token of its own and is read as such; this is about the glued form.

    Without this, the operand scan of the command *before* the
    separator runs on into the next command and reads its words as its
    own operands — ``ln -s src dst; bash run.sh`` would make ``run.sh``
    the destination ``ln`` creates.
    """
    return len(token.rstrip(_COMMAND_SEPARATORS)) != len(token)


def _shell_command_payload(tokens: List[str], index: int) -> Optional[int]:
    """Index of the command string a shell invocation carries, if any.

    ``bash -c 'cd backend && …'`` — the payload is a whole command line,
    so it has to be split again before the paths inside it can be read.

    The flag has to belong to *this* invocation: the scan stops at the
    first word that is not a flag, so the ``-c`` of a *later* command in
    the chain is never mistaken for this one's payload.
    """
    if os.path.basename(_normalize_token(tokens[index])) not in _SHELL_BINARIES:
        return None
    offset = index + 1
    while offset < len(tokens):
        flag = _normalize_token(tokens[offset])
        if not flag.startswith("-"):
            # A command word — this shell invocation carries no -c.
            return None
        if flag in _SHELL_OPTIONS_WITH_VALUE:
            offset += 2  # skip the option and its value
            continue
        letters = flag[1:]
        if "c" in letters and set(letters) <= _SHELL_COMMAND_FLAG_LETTERS:
            return offset + 1 if offset + 1 < len(tokens) else None
        offset += 1
    return None


def _looks_like_path(token: str) -> bool:
    """Is this token a repo-local path the gate names?"""
    if token.startswith("-") or "://" in token or token.startswith("#"):
        return False
    if token.startswith("/") or token.startswith("~"):
        # Absolute paths are outside the repo's contract; the
        # project root is what a gate must be runnable from.
        return False
    return "/" in token or token.endswith((".py", ".sh", ".js", ".cjs", ".mjs", ".ts"))


def _resolve_cd_target(base: str, target: str) -> str:
    """The directory a ``cd <target>`` moves to, relative to the root."""
    if not target:
        return base
    if target.startswith("~"):
        target = os.path.expanduser(target)
    if os.path.isabs(target):
        return os.path.normpath(target)
    return os.path.normpath(os.path.join(base, target))


def _join_base(base: str, token: str) -> str:
    """The token resolved against the directory the command runs in."""
    if not base:
        return token
    return os.path.normpath(os.path.join(base, token))


def _command_operands(tokens: List[str], start: int) -> List[str]:
    """The non-option operands of the command that starts at ``start``.

    The scan stops at the first separator: the operands belong to *this*
    command only.  ``--`` ends the option parsing — everything after it
    is an operand.

    A separator **glued** to the end of a token (``backend/.venv;``)
    ends the command too: that token is the command's last operand, and
    the words after it belong to the next command.  Without this, ``ln
    -s src dst; bash run.sh`` would make ``run.sh`` the destination
    ``ln`` creates — and the created path would be wrong.
    """
    operands: List[str] = []
    options_done = False
    for token in tokens[start:]:
        text = _normalize_token(token)
        if not text:
            # A separator (``&&`` / ``||`` / ``;`` …) or a lone bracket
            # ends this command.
            break
        ends = _token_ends_command(token)
        if not options_done:
            if text == "--":
                options_done = True
                if ends:
                    break
                continue
            if text.startswith("-"):
                if ends:
                    break
                continue
        operands.append(text)
        if ends:
            break
    return operands


def _collect_created_paths(
    command: str,
    tokens: List[str],
    start: int,
    base: str,
    created: List[str],
) -> None:
    """Record the paths the command at ``start`` creates.

    ``ln`` creates its last operand, ``mkdir`` / ``touch`` create all of
    theirs, ``cp`` / ``mv`` create their last one (the destination).
    """
    rule = _PATH_CREATING_COMMANDS.get(os.path.basename(command))
    if rule is None:
        return
    operands = _command_operands(tokens, start)
    if not operands:
        return
    targets = operands if rule == "all" else operands[-1:]
    for target in targets:
        created.append(_join_base(base, target))


def _collect_referenced_paths(
    tokens: List[str],
    base: str,
    created: Optional[List[str]] = None,
) -> List[str]:
    """Repo-relative paths named by ``tokens``, given the current ``base``.

    ``base`` is the directory the commands run in — relative to the
    repository root (``""`` = the root itself), or absolute when a
    ``cd`` named an absolute directory.

    ``created`` collects the paths the command line *creates* itself
    (``ln -sfn … backend/.venv``); the caller exempts them from the
    existence check, because an entry that builds the path it then reads
    is runnable by definition.
    """
    out: List[str] = []
    if created is None:
        created = []
    index = 0
    at_command_start = True

    while index < len(tokens):
        raw = tokens[index]
        token = _normalize_token(raw)
        if not token:
            # A separator (``&&`` / ``||`` / ``;`` …): the next token
            # starts a new command.  A lone ``)`` lands here too — it is
            # a grouping symbol, not a path.
            at_command_start = True
            index += 1
            continue

        if at_command_start and _ENV_ASSIGNMENT_RE.match(token):
            # ``FOO=bar cmd`` — an assignment, not a command word.
            index += 1
            continue

        payload_index = _shell_command_payload(tokens, index)
        if payload_index is not None:
            # A shell command string: split it again and read the paths
            # inside it. The payload runs in a subshell, so a ``cd`` in
            # it does not change the directory of the outer chain.
            out.extend(_collect_referenced_paths(
                _split_command_text(tokens[payload_index]), base, created,
            ))
            index = payload_index + 1
            at_command_start = False
            continue

        if at_command_start and token == "cd" and index + 1 < len(tokens):
            target_raw = tokens[index + 1]
            base = _resolve_cd_target(
                base, _normalize_token(target_raw),
            )
            index += 2
            # ``cd backend;`` — the command ends with its target, so the
            # next token starts a new command.
            at_command_start = _token_ends_command(target_raw)
            continue

        if at_command_start:
            # The command word itself — it may be a producer (``ln`` …),
            # in which case its operand is a path this entry creates.
            _collect_created_paths(token, tokens, index + 1, base, created)

        if _looks_like_path(token):
            out.append(_join_base(base, token))

        # A token that carries the separator that ends its command
        # (``backend/.venv;``) is the last token of that command: the
        # next one starts a new one.
        at_command_start = _token_ends_command(raw)
        index += 1

    return out


def _collect_entry_paths(entry: str) -> Tuple[List[str], List[str]]:
    """The paths an entry reads, and the paths it creates itself."""
    created: List[str] = []
    referenced = _collect_referenced_paths(
        _split_command_text(entry), "", created,
    )
    return (
        [canonical_repo_path(path) for path in referenced],
        [canonical_repo_path(path) for path in created],
    )


def canonical_repo_path(rel: str) -> str:
    """The canonical spelling of a repo-relative path.

    ``./scripts/missing.sh`` and ``scripts/missing.sh`` name the **same**
    file.  The failure identity is built from the offending path, so
    leaving the spelling in would make the identity a property of the
    report's wording — and a reworded report would read as "the root
    cause evolved", which is the false signal this whole chain exists to
    kill (2026-11-05, VP-015).

    The canonical form is the one the repository itself uses: no ``./``
    prefix, no redundant separators, no ``..`` segments.  An absolute
    path keeps its shape — the rule never rewrites what it cannot
    resolve.

    The shell punctuation that **surrounds** a path in a command line is
    not part of the path either: ``backend/.venv)`` — the ``)`` closes
    the grouping the entry opened — names the same file as
    ``backend/.venv``.  The runner reads that punctuation off while it
    tokenizes; a path that arrives from **elsewhere** (an artifact an
    older runner wrote, a report that quoted the raw command line) can
    still carry it, and the identity must not depend on it.
    """
    text = _normalize_token(str(rel or "").strip())
    if not text:
        return text
    return posixpath.normpath(text)


def _missing_referenced_paths(entry: str, root: Path) -> List[str]:
    """The paths ``entry`` reads that do not exist under ``root``.

    A path the entry *creates* itself is not missing — the entry builds
    it before it reads it (``(test -e backend/.venv || ln -sfn … backend/.venv)``).
    Every other referenced path still has to exist: the exemption is for
    the producer position only, never for the consumed one.
    """
    referenced, created = _collect_entry_paths(entry)
    created_paths: Set[str] = set(created)
    missing: List[str] = []
    seen: Set[str] = set()
    for rel in referenced:
        if rel in seen:
            continue
        seen.add(rel)
        if rel in created_paths:
            continue
        if not (root / rel).exists():
            missing.append(rel)
    return missing


def e2e_kind(vp: Any) -> str:
    """Which sub-class is this ``e2e`` verification point?

    ``browser`` unless the VP says ``command``.  The default is what
    keeps the plans that were written before the split working the way
    they did: an ``e2e`` point that names a ``target_url`` is a browser
    flow, and a browser flow is the sub-agent's job.

    An unknown value is read as ``browser`` too: the framework cannot
    judge a browser flow, so the safe reading is the one that sends the
    point back to the sub-agent that can.
    """
    if not isinstance(vp, dict):
        return E2E_KIND_BROWSER
    kind = str(vp.get(E2E_KIND_FIELD) or "").strip().lower()
    if kind == E2E_KIND_COMMAND:
        return E2E_KIND_COMMAND
    return E2E_KIND_BROWSER


def _validate_e2e_vp(
    vp: Dict[str, Any], *, vp_id: str, project_dir: Optional[Path],
) -> List[SchemaIssue]:
    """The schema rules of the two ``e2e`` sub-classes.

    * **command** —— the framework runs the entry and grades the exit
      code.  The entry may name a single test file: that is what an
      end-to-end point *is*, so the anti-narrowing check does not apply
      here (it exists to stop a whole-repo gate from decaying into one
      test case).
    * **browser** —— the sub-agent drives the real browser.  **The
      framework cannot judge it**, so this returns an issue and the
      caller escalates back to the LLM path — which is exactly where a
      browser flow belongs.
    """
    if e2e_kind(vp) == E2E_KIND_COMMAND:
        return _validate_command_e2e_vp(
            vp, vp_id=vp_id, project_dir=project_dir,
        )
    return [SchemaIssue(
        vp_id,
        f"e2e({E2E_KIND_BROWSER}) 由子 agent 驱动真实浏览器，框架判不了："
        f"要由框架直接执行就声明 `e2e_kind: \"{E2E_KIND_COMMAND}\"` "
        f"和一条 `{ENTRY_COMMAND_FIELD}`。",
        code="e2e_browser_unsupported",
    )]


def _validate_command_e2e_vp(
    vp: Dict[str, Any], *, vp_id: str, project_dir: Optional[Path],
) -> List[SchemaIssue]:
    """The ``command`` sub-class: one entry command, graded on its exit code."""
    issues: List[SchemaIssue] = []
    entry = vp.get(ENTRY_COMMAND_FIELD)
    if not isinstance(entry, str) or not entry.strip():
        issues.append(SchemaIssue(
            vp_id,
            f"e2e({E2E_KIND_COMMAND}) 要求一条非空的 "
            f"'{ENTRY_COMMAND_FIELD}' 字符串 —— "
            f"判定依据就是这条入口的退出码",
            code="e2e_command_missing",
        ))
        return issues

    if project_dir is not None:
        root = Path(project_dir)
        for rel in _missing_referenced_paths(entry.strip(), root):
            issues.append(SchemaIssue(
                vp_id,
                f"{ENTRY_COMMAND_FIELD} 引用的路径不存在：{rel}",
                kind="path_missing",
                code="e2e_command_path_missing",
                subject=rel,
            ))

    return issues


def validate_vp(
    vp: Any,
    *,
    project_dir: Optional[Path] = None,
    require_single_entry: bool = True,
) -> List[SchemaIssue]:
    """Return every schema problem that makes this VP unrunnable.

    Called at plan-generation time (so a malformed ``full_ci`` plan is
    regenerated rather than run) **and** again by
    :func:`run_ci_verification` (so a hand-edited plan fails loudly at
    execution time instead of verifying nothing).

    ``project_dir`` switches on the existence check: a gate whose entry
    names a repo script that does not exist cannot pass, and finding that
    out at plan time is far cheaper than finding it out after a 40-minute
    round.

    ``require_single_entry`` is the **形态契约**（2026-11-05，arch 决策点 2）：
    一条 ``ci_entry`` 必须是对项目适配脚本的**一次调用**，不能是内联复合
    命令（``(test -e backend/.venv) && bash scripts/run_tests.sh``）。它
    缺省打开，所以规划期就会把不合形态的入口退回重写；**执行期显式关掉**
    （``require_single_entry=False``）—— 历史计划不重写，复合入口在执行时
    仍然要能跑。两个执行入口（:func:`run_ci_verification` 与分派器的
    ``_runner_issues``）都传的是关掉的那一个。

    **The two ``e2e`` sub-classes are judged by different rules** (the
    dispatch is on ``verification_method``).  See :func:`_validate_e2e_vp`
    for why a browser flow is an *issue* here rather than something this
    runner grades.
    """
    issues: List[SchemaIssue] = []
    if not isinstance(vp, dict):
        return [SchemaIssue(
            "unknown", f"VP is {type(vp).__name__}, expected an object",
            code="vp_not_an_object",
        )]
    vp_id = str(vp.get("id", "unknown"))

    if str(vp.get("verification_method") or "").strip() == E2E_METHOD:
        return _validate_e2e_vp(vp, vp_id=vp_id, project_dir=project_dir)

    entry = vp.get(CI_ENTRY_FIELD)
    if not isinstance(entry, str) or not entry.strip():
        issues.append(SchemaIssue(
            vp_id,
            f"full_ci requires a non-empty '{CI_ENTRY_FIELD}' string — "
            f"整仓门禁的判定依据就是这条入口的退出码",
            code="ci_entry_missing",
        ))
        return issues

    if require_single_entry:
        operators = compound_operators(entry)
        if operators:
            # 身份必须是**机器写的**：形态违规只有一条「detail」散文时，
            # 指纹分不出「哪种操作符」这一类缺陷与「哪一条入口」这一条缺陷
            # —— 循环于是把两者混成一次「根因演进」。
            issues.append(SchemaIssue(
                vp_id,
                f"{CI_ENTRY_FIELD} 含 shell 操作符（{', '.join(operators)}）："
                f"整仓门禁必须由项目适配脚本执行，不能是内联复合命令",
                code="ci_entry_compound",
                subject=",".join(operators),
            ))
            return issues

    narrowed = looks_narrowed(entry)
    if narrowed:
        issues.append(SchemaIssue(
            vp_id,
            f"{CI_ENTRY_FIELD} 收窄了验证范围（{narrowed}）："
            f"full_ci 的职责是整仓门禁；收窄到用例级的验证属于 Phase 1，"
            f"而 Phase 1 不跑命令。",
            code="ci_entry_narrowed",
            subject=narrowed,
        ))

    if project_dir is not None:
        root = Path(project_dir)
        for rel in _missing_referenced_paths(entry.strip(), root):
            issues.append(SchemaIssue(
                vp_id,
                f"{CI_ENTRY_FIELD} 引用的路径不存在：{rel}",
                kind="path_missing",
                code="ci_entry_path_missing",
                subject=rel,
            ))

    return issues


def _entry_of(vp: Dict[str, Any]) -> str:
    """The command this runner will run for ``vp``.

    ``full_ci`` runs ``ci_entry``; an ``e2e`` command point runs
    ``entry_command``.  The two are the same kind of thing — a command
    whose exit code *is* the verdict — so they share one runner and one
    verdict contract.
    """
    if str(vp.get("verification_method") or "").strip() == E2E_METHOD:
        return str(vp.get(ENTRY_COMMAND_FIELD) or "").strip()
    return str(vp.get(CI_ENTRY_FIELD) or "").strip()


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def gate_budget_seconds(
    project_dir: Optional[Path],
    entry: Optional[str] = None,
    contract: Optional[CiContract] = None,
) -> Optional[int]:
    """The budget the gate declares for the run *entry* asks for.

    The gate publishes its budget in its own script (``scripts/run_tests.sh``)
    and this reads that publication — the gate is the single source of
    truth, and the watchdog is a reader of it rather than a second copy
    of it.

    *entry* is the command the VP runs; it may name a lane
    (``--lane unit``), and a lane has a smaller budget than the whole
    gate.  An entry that names no lane asks for the whole gate.

    ``GATE_BUDGET_SECONDS`` in the environment overrides both — the gate
    reads the same variable, so an operator who raises the budget raises
    it on both sides of the fence.

    *contract* is the plan's own declaration about its gate (see
    :mod:`ci_contract`).  A contract that says ``budget_source:
    "contract"`` declares the budget itself — that is the case of a
    gate whose script does not publish a budget the way this
    repository's does.  The order of the sources is:

    1. ``GATE_BUDGET_SECONDS`` in the environment (the operator's
       override, read by the gate as well);
    2. the contract's ``budget_seconds`` (when the contract declares
       one);
    3. the budget the gate script publishes;
    4. nothing — the caller falls back to the VP's own declaration.

    ``None`` means "the gate declares no budget" — the caller falls back
    to the historical default.
    """
    override = os.environ.get("GATE_BUDGET_SECONDS", "").strip()
    if override.isdigit() and int(override) > 0:
        return int(override)
    declared = _contract_budget_seconds(contract)
    if declared is not None:
        return declared
    if project_dir is None:
        return None
    script = Path(project_dir).joinpath(*GATE_SCRIPT_RELATIVE_PATH)
    try:
        text = script.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    budgets = {
        lane.lower(): int(value)
        for lane, value in _GATE_BUDGET_RE.findall(text)
    }
    if not budgets:
        return None
    return budgets.get(_lane_of(entry), budgets.get("all"))


def _contract_budget_seconds(contract: Optional[CiContract]) -> Optional[int]:
    """The budget the contract declares, when it declares a usable one.

    ``None`` means "the contract declares no budget" — the caller falls
    back to the gate's own script, exactly as it did before contracts
    existed.  A contract that asks for the budget but does not give a
    usable number falls back the same way: a broken declaration must
    not raise, and must not invent a budget.
    """
    if contract is None:
        return None
    if contract.budget_source != BUDGET_SOURCE_CONTRACT:
        return None
    seconds = contract.budget_seconds
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds <= 0:
        return None
    return seconds


def _lane_of(entry: Optional[str]) -> str:
    """The lane an entry asks for; the whole gate when it names none."""
    if not entry:
        return "all"
    match = _LANE_ARGUMENT_RE.search(entry)
    if not match:
        return "all"
    return match.group(1).lower()


def parse_gate_summary(stdout: str) -> Dict[str, Any]:
    """What the gate's own summary says about the run it just did.

    The summary is the gate's account of itself: the budget it was
    given, the time it spent, the phase that ran out of budget, the
    verdict it reached — and **whether the host could measure
    wall-clock time at all** (``host_measurable``).

    The last one is a three-valued fact, not a boolean: ``True`` the
    host could measure, ``False`` it could not, ``None`` the gate
    never measured (or never said).  ``None`` is not ``False``: a run
    that said nothing about the host has not declared the host
    untrustworthy, and the historical verdict stands.

    Anything that is not a gate summary reads as "nothing is known",
    which is what it is: an entry that is not the gate has no summary.
    """
    summary: Dict[str, Any] = {
        "budget_seconds": None,
        "elapsed_seconds": None,
        "verdict": "",
        "exit_code": None,
        "budget_exhausted_in": "",
        "running_phase": "",
        "host_measurable": None,
    }
    if not stdout:
        return summary
    budget = _GATE_BUDGET_LINE_RE.search(stdout)
    if budget:
        summary["budget_seconds"] = int(budget.group(1))
    elapsed = _GATE_ELAPSED_LINE_RE.search(stdout)
    if elapsed:
        summary["elapsed_seconds"] = int(elapsed.group(1))
    exhausted = _GATE_EXHAUSTED_LINE_RE.search(stdout)
    if exhausted:
        summary["budget_exhausted_in"] = exhausted.group(1)
    verdict = _GATE_VERDICT_LINE_RE.search(stdout)
    if verdict:
        summary["verdict"] = verdict.group(1)
        summary["exit_code"] = int(verdict.group(2))
    phases = _GATE_PHASE_HEADER_RE.findall(stdout)
    if phases:
        # The last phase that started is the one that was running.
        summary["running_phase"] = phases[-1]
    measurable = _GATE_HOST_MEASURABLE_LINE_RE.search(stdout)
    if measurable:
        summary["host_measurable"] = _host_measurability(measurable.group(1))
    return summary


def _host_measurability(note: str) -> Optional[bool]:
    """Read the gate's host-measurability note into a three-valued fact.

    The gate writes one of three notes: ``OK (…)``, ``the host cannot
    measure wall-clock (…)`` or ``not measured (…)``.  Only the first
    two are declarations; the third says the gate never looked, which
    is not the same as "the host is untrustworthy".
    """
    text = str(note or "").strip()
    if not text:
        return None
    lowered = text.lower()
    if lowered.startswith("the host cannot measure"):
        return False
    if lowered.startswith("ok"):
        return True
    return None


def ci_timeout(
    vp: Dict[str, Any],
    *,
    project_dir: Optional[Path] = None,
    entry: Optional[str] = None,
    contract: Optional[CiContract] = None,
) -> int:
    """The watchdog's budget for this VP.

    The watchdog is **never shorter than the gate it watches**.  When the
    gate declares a budget of its own, the watchdog gets that budget
    plus a margin — a VP that declares a shorter timeout does not get
    one, because a watchdog shorter than the gate is the failure this
    whole mechanism exists to prevent: the gate is killed from the
    outside and reports nothing.

    When the gate declares nothing, the VP's own number stands: the gate
    has said that it needs no floor, and the historical default stands
    for a VP that declares nothing either.

    There is one case left — **there is no project to ask**.  A caller
    that does not say where the project is has told the runner nothing
    about what the gate costs, and a whole-repo gate then keeps the
    universal floor :data:`MIN_FULL_CI_TIMEOUT_SECONDS`: the measured
    cost of this repo's gate was 3457.67 s, so a declared 3600 s left a
    3.9 % margin, and the host's load took it away (the unit lane alone
    measured 822.48 s on a busier host).  A budget that is smaller than
    the thing it bounds kills the gate before the gate has finished,
    and the framework then has no verdict to report.

    The floor is a floor, not a new ceiling: a plan that declares
    *more* than the floor keeps its own number.

    *contract* is the plan's own declaration about its gate: a contract
    that declares the budget itself is read the same way as a budget
    the gate script publishes (see :func:`gate_budget_seconds`).
    """
    declared = _declared_ci_timeout(vp)
    value = DEFAULT_CI_TIMEOUT_SECONDS if declared is None else declared
    budget = gate_budget_seconds(project_dir, entry, contract=contract)
    if budget is not None:
        # The gate declares its own budget: the watchdog is that budget
        # plus a margin, never shorter than the gate.
        return max(value, budget + GATE_BUDGET_MARGIN_SECONDS)
    if project_dir is None and str(
        vp.get("verification_method") or ""
    ).strip().lower() == "full_ci":
        # Nothing is known about the gate: the measured cost is the floor.
        value = max(value, MIN_FULL_CI_TIMEOUT_SECONDS)
    return value


def _declared_ci_timeout(vp: Dict[str, Any]) -> Optional[int]:
    """The timeout the VP itself declares, or ``None`` when it declares none."""

    raw = vp.get("ci_timeout_seconds")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        # A budget that cannot be read is no budget: the caller
        # falls back to the default, or to the gate's own declaration.
        return None
    return max(1, value)


def _git_rev_parse(project_dir: Path, ref: str) -> str:
    """``git rev-parse <ref>`` 在 ``project_dir`` 里 —— 取不到就返回空串。

    空串意味着"不知道它是在哪棵树上跑的"：调用方据此走"无法证明出处"
    那一条路（与 :mod:`verification_verdict_provenance` 的"没有指纹 =
    失效"同一个方向）。只读 git，不写任何东西；git 不可用（不是仓库 /
    没有 git）时安静地返回空串 —— 记不出 HEAD 不该拦住一轮门禁。

    **不 shell out**：git 走 :class:`git_manager.GitManager`（GitPython 本来
    就是依赖），与 :func:`verification_agent._git_head` 同一个口径 —— 进程
    起点只有一处（``tests/static_gates/test_single_spawn_point.py`` 把这条
    规则钉死了：harness 层之外每多一个进程起点都要写明理由）。
    """
    try:
        from git_manager import GitManager

        return str(GitManager(str(project_dir)).rev_parse(ref) or "").strip()
    except Exception:  # noqa: BLE001 — 不是仓库 / 没有 git / 没有这个 ref
        return ""


def _read_artifact(
    artifact_dir: Optional[Path], vp_id: str,
) -> Optional[Dict[str, Any]]:
    """读上一轮落盘的工件；读不到 / 坏掉都当"没有旧工件"。"""
    if artifact_dir is None:
        return None
    path = Path(artifact_dir) / vp_id / "ci_output.json"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _artifact_head(artifact: Dict[str, Any]) -> str:
    """这份工件判在哪棵树上。

    出处写在 ``verifier_source.git_head`` 里 —— 判它的那个文件、它的
    sha256、它那棵树的 HEAD（base 的写法，2026-11-05）。2026-11-20 之前
    写下的工件把出处记在 ``head_sha`` 里，那个名字也认 —— 否则旧工件会被
    说成"无法证明出处"，而它其实证过。
    """
    source = artifact.get("verifier_source")
    if isinstance(source, dict):
        head = str(source.get("git_head") or "").strip()
        if head:
            return head
    return str(artifact.get(HEAD_SHA_FIELD) or "").strip()


def _superseded_artifact(
    artifact_dir: Optional[Path], vp_id: str, current_head: str,
) -> Optional[Dict[str, Any]]:
    """上一轮的工件能不能代表**当前这棵树**？不能就说明它被忽略了。

    返回 ``None`` = 没有旧工件（或旧工件就是当前这棵树上的，不必报作废）；
    返回 dict = 旧工件**被忽略**，dict 里带着 ``old_head_sha`` /
    ``current_head_sha`` 与一句人话（``old=<sha>``, ``current=<sha>``）。

    判据只有一条：**旧工件的出处缺失或与当前判它的那棵树不一致**。前者是
    "无法证明出处"，后者是"那是别的提交上的结论" —— 两者都不许沿用，
    这一轮必须真跑一遍门禁。
    """
    previous = _read_artifact(artifact_dir, vp_id)
    if previous is None:
        return None
    old_head = _artifact_head(previous)
    if old_head and current_head and old_head == current_head:
        return None
    return {
        "ignored": True,
        "old_head_sha": old_head,
        "current_head_sha": current_head,
        "reason": (
            f"上一轮的门禁工件判在 {old_head or '(没有出处)'} 上，"
            f"当前判它的是 {current_head or '(未知)'} —— 旧结论已忽略"
            f"（old={old_head or 'unknown'}, current={current_head or 'unknown'}），"
            f"本轮必须重跑。"
        ),
    }


def lane_summaries(stdout: str) -> List[str]:
    """The lines of ``stdout`` that carry a lane's conclusion.

    Kept in order, and kept whole: a killed run has to be able to say
    which lanes finished and what each of them concluded.  The order is
    the order the gate printed them in, and no line is dropped — the
    point of this list is to be the summary the tail cannot be.
    """
    out: List[str] = []
    for raw in str(stdout or "").splitlines():
        line = raw.rstrip()
        if not line:
            continue
        if _LANE_SUMMARY_RE.search(line):
            out.append(line)
    return out


def marker_selection(entry: str) -> Optional[str]:
    """The marker selection an entry command declares, if it declares one.

    ``-m "<expression>"`` — a **quoted** expression behind the ``-m``
    flag is a selection: it says which tests the command chose.  The
    interpreter's own ``-m module`` is not a selection, and an entry
    that names no selection selects no lane at all — so the answer is
    ``None`` rather than a guess.
    """
    match = _MARKER_SELECTION_RE.search(str(entry or ""))
    if match is None:
        return None
    selection = match.group(2).strip()
    return selection or None


def lane_declarations(project_dir: Path, selection: str) -> List[Tuple[str, int]]:
    """Every script line in the tree that declares ``selection``.

    A declaration is the **same selection, spelled the same way** — the
    same quoted expression behind the same ``-m`` flag.  A script that
    spells it differently declares a different lane, and a lane that
    only looks like the declared one is exactly what a reader must not
    be told about.

    Every hit is recorded, with the repo-relative path and the line the
    declaration is on, so the verdict can be checked by opening the
    file.  The scan is bounded (see :data:`_LANE_SCAN_MAX_FILES`): it
    reads a bounded number of scripts, walks a bounded depth, and never
    enters a vendored tree — and when it hits a ceiling it stops
    looking, so a declarer it did not reach is simply not named.
    """
    if not selection:
        return []
    root = Path(project_dir)
    needles = ('-m "%s"' % selection, "-m '%s'" % selection)
    found: List[Tuple[str, int]] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            name for name in dirnames if name not in _LANE_SCAN_SKIP_DIRS
        )
        relative = os.path.relpath(dirpath, root)
        depth = 0 if relative == os.curdir else relative.count(os.sep) + 1
        if depth >= _LANE_SCAN_MAX_DEPTH:
            dirnames[:] = []
            continue
        for name in sorted(filenames):
            if not name.endswith(".sh"):
                continue
            scanned += 1
            if scanned > _LANE_SCAN_MAX_FILES:
                return found
            path = Path(dirpath) / name
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if not any(needle in line for needle in needles):
                    continue
                found.append((path.relative_to(root).as_posix(), number))
    return found


def lane_provenance_note(project_dir: Path, entry: str) -> str:
    """Where the entry's lane selection was declared — or nothing at all.

    The note names every script that declares **this** selection, with
    the line it is declared on (``scripts/run_tests.sh:519``).  A
    selection nobody declares gets an empty note: the framework does
    not name a declarer it cannot read, and a note that names the wrong
    script is worse than no note at all.
    """
    selection = marker_selection(entry)
    if not selection:
        return ""
    declarations = lane_declarations(project_dir, selection)
    if not declarations:
        return ""
    where = "、".join("%s:%d" % (rel, number) for rel, number in declarations)
    return "该选择由 %s 声明" % where


def ci_subprocess_env() -> Dict[str, str]:
    """The environment a CI gate runs in, without the descriptor addresses.

    A ``PDT_SECRET_FD_*`` variable carries the *number* of a pipe the
    launcher published to the backend. That number is an address in the
    publisher's descriptor table, and it means nothing in any other
    process — but the variable itself is inherited by everything this
    backend starts, including the gate.

    The gate is not given those pipes: it is a plain subprocess, so it
    never receives the descriptors themselves. Forwarding the numbers
    therefore hands the gate an address that resolves to whatever
    happens to occupy that slot in *its* table — and a reader that
    trusted the number would block on a stranger's pipe or close a
    stranger's descriptor. The gate has no use for the variables, so
    they are dropped here rather than passed down.

    Everything else is inherited unchanged. The gate is the repository's
    own CI entry, and it is entitled to the environment it would have
    run in by hand.

    The one thing that is added is the **host's timing verdict** (see
    :func:`host_timing_env`): the gate measures the host it runs on and
    hands the answer to the code under test, and the runner hands the
    same answer to whatever it spawns, so the two never disagree about
    the machine the verdict was made on.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(_SECRET_FD_ENV_PREFIX)
    }
    env.update(host_timing_env())
    return env


# ---------------------------------------------------------------------------
# The host's timing verdict
# ---------------------------------------------------------------------------
#
# The gate measures the host it runs on (``scripts/run_tests.sh``: five
# 50 ms sleeps, the median against a threshold) and hands the answer to
# the code it runs, so a readiness budget is decided on the machine the
# code is actually running on.  This is the same measurement, made here,
# for anything the runner spawns itself — and the rule is the same one,
# so the two answers are the same answer.
#
# A host that cannot keep time is not a host whose budgets should be
# short: a budget written for an idle machine is a budget written for
# the wrong machine, and the round-4 gate is what showed it (a 50 ms
# sleep took 194 ms on the host that failed, and every service that came
# up "not ready" was measured against a clock that does not keep time).

#: The environment variable that carries the verdict: can this host
#: measure wall-clock time at all?  ``"1"`` yes, ``"0"`` no.
HOST_TIMING_MEASURABLE_ENV = "PDT_HOST_TIMING_MEASURABLE"

#: The environment variable that carries the factor a wall-clock budget
#: has to be multiplied by on this host.  ``1.00`` means the host keeps
#: time.
HOST_TIMING_SKEW_ENV = "PDT_HOST_TIMING_SKEW"

#: The sleep the host is measured against, in seconds — the same number
#: the gate's own probe measures.
HOST_TIMING_SAMPLE_SECONDS = 0.05

#: How long the measured sleep may take before the host is taken to be
#: unable to measure wall-clock time.
HOST_TIMING_MAX_SLEEP = 0.06

#: The ceiling on the factor.  A budget that grows without bound is a
#: budget that hangs.
HOST_TIMING_MAX_SKEW = 8.0

#: The measured verdict, once per process.  The measurement sleeps, and
#: every subprocess the runner starts asks for the environment.
_host_timing_cache: Optional[Dict[str, str]] = None


def host_timing_env() -> Dict[str, str]:
    """The host's timing verdict, in the form the code reads it in.

    An environment that already carries the verdict keeps it: the gate
    measures the host itself and hands the answer down, and the runner
    is often started *by* that gate — so the inherited answer is the
    fresher one, and a second measurement could only disagree with it.

    Measured once per process otherwise: five 50 ms sleeps, the median
    against the same threshold the gate uses.
    """
    global _host_timing_cache
    inherited = os.environ.get(HOST_TIMING_MEASURABLE_ENV, "").strip()
    if inherited:
        return {
            HOST_TIMING_MEASURABLE_ENV: inherited,
            HOST_TIMING_SKEW_ENV: os.environ.get(HOST_TIMING_SKEW_ENV, ""),
        }
    if _host_timing_cache is None:
        samples: List[float] = []
        for _ in range(5):
            started = time.monotonic()
            time.sleep(HOST_TIMING_SAMPLE_SECONDS)
            samples.append(time.monotonic() - started)
        samples.sort()
        median = samples[len(samples) // 2]
        measurable = median <= HOST_TIMING_MAX_SLEEP
        skew = max(1.0, min(median / HOST_TIMING_SAMPLE_SECONDS, HOST_TIMING_MAX_SKEW))
        _host_timing_cache = {
            HOST_TIMING_MEASURABLE_ENV: "1" if measurable else "0",
            # The factor is handed down whether or not the host can
            # measure time: the verdict says whether a wall-clock
            # *assertion* means anything here, the factor says how long
            # a second takes — and the budget needs the second one.
            HOST_TIMING_SKEW_ENV: f"{skew:.2f}",
        }
    return dict(_host_timing_cache)


def parse_host_timing(stdout: str) -> Dict[str, Any]:
    """What the gate said about the host it ran on.

    The gate measures the host before every phase and says what it
    found.  That answer is evidence: a verdict made on a host that
    cannot keep time is a verdict about a different machine than a
    verdict made on one that can, and the reader has to be able to tell
    them apart.
    """
    note = ""
    for line in (stdout or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("host timing probe:") and not note:
            note = stripped.split(":", 1)[1].strip()
    return {
        "measurable": "cannot measure" not in note,
        "note": note,
    }


def _resolution_of(module_path: Path, project_dir: Any) -> str:
    """Is this module the tree under test's own copy, or the harness'?

    The module knows which file it is, and it is told which tree it is
    judging — so it can answer that itself.  The answer has to travel
    **with the verdict**, because the verdict is what outlives the
    round: the artifact a reader finds on disk has to say not only
    "this file judged" but also "that file was the tree under test's
    own".

    ``""`` when the question cannot be asked (no project, no readable
    path): an unanswerable question is not a wrong answer.
    """
    try:
        expected = (
            Path(project_dir) / "backend" / "verification_ci_runner.py"
        ).resolve()
    except (OSError, TypeError):
        return ""
    try:
        from verification_ci_runner_loader import (
            RESOLUTION_HARNESS,
            RESOLUTION_PROJECT,
        )
    except Exception:  # noqa: BLE001 — the loader is optional here
        project, harness = "project", "harness"
    else:
        project, harness = RESOLUTION_PROJECT, RESOLUTION_HARNESS
    return project if module_path == expected else harness


def verifier_source(project_dir: Any = None) -> Dict[str, str]:
    """Which file is judging — this module's own path, hash and HEAD.

    2026-11-05: a round could not answer "was the code that judged me the
    code I fixed?".  The failure was byte-for-byte the same in two
    rounds while the file on disk was already fixed — because the round
    ran *another* copy of this module.  So every verdict now carries the
    answer, and this function is where the answer comes from.

    The path is this module's own file, resolved: the module is loaded
    from wherever the tree under test keeps it, and that is exactly the
    file that has to be named.

    ``project_dir`` is optional: without it the module cannot say which
    copy it is, and it says so rather than guessing.  The loader knows
    the answer anyway — it is the one that chose the file — so it
    reports its own resolution alongside this one.
    """
    module_path = Path(__file__).resolve()
    source = {
        "module_path": str(module_path),
        "sha256": "",
        "git_head": "",
        "resolution": "",
    }
    if project_dir is not None:
        source["resolution"] = _resolution_of(module_path, project_dir)
    try:
        from verification_ci_runner_loader import file_sha256, git_head_at

        source["sha256"] = file_sha256(module_path)
        source["git_head"] = git_head_at(module_path)
    except Exception:  # noqa: BLE001 — provenance never fails a round
        logger.debug(
            "[ci_runner] could not compute the provenance of %s",
            module_path, exc_info=True,
        )
    return source


def shared_venv_for(project_dir: Any) -> Optional[str]:
    """The venv a gate in ``project_dir`` may reuse when it has none.

    ``scripts/run_tests.sh`` hard-requires ``$PROJECT_ROOT/backend/.venv``.
    A tree under test that has none — a fresh worktree is the usual
    case — therefore needs one, and the cheapest deterministic answer is
    the harness' own: **offline**, and the same versions the harness
    itself runs.

    The tree under test's own venv wins: if it has one, that is the one
    its lockfile pinned.
    """
    candidates = []
    try:
        candidates.append(Path(project_dir) / "backend" / ".venv")
    except TypeError:
        pass
    try:
        from verification_ci_runner_loader import harness_shared_venv

        shared = harness_shared_venv()
        if shared:
            candidates.append(Path(shared))
    except Exception:  # noqa: BLE001 — a hint, never a failure
        logger.debug(
            "[ci_runner] no shared venv available", exc_info=True,
        )
    for candidate in candidates:
        try:
            if candidate.is_dir():
                return str(candidate)
        except OSError:
            continue
    return None


def _spawn_registry() -> Tuple[Path, Path]:
    """The registry of this run's detached processes, and its directory.

    The gate is about to start services, and a service is started
    detached: it leads its own session, so the watchdog that kills the
    gate's process group does not reach it.  The registry is how the
    runner finds those services afterwards — including when the gate
    was killed and never got to its own cleanup.
    """
    directory = Path(tempfile.mkdtemp(prefix="pdt-ci-spawn-registry-"))
    return directory, directory / "spawn_registry.jsonl"


def _reap_spawned(
    registry: Path, *, reason: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Give back the processes the registry names.  Never raises.

    Returns the entries that were given back and the entries that are
    still registered.  The second list is the proof that the run did
    not leave a service behind: an empty one means every process this
    run started is gone.

    A cleanup path that raises would take the verdict down with it, and
    the verdict is the thing this module exists to produce.
    """
    try:
        import orphan_reaper
    except Exception:  # pragma: no cover - the module is stdlib-only
        return [], []
    given_back: List[Dict[str, Any]] = []
    deadline = time.monotonic() + REAP_OWNER_TIMEOUT_SECONDS
    while True:
        try:
            given_back.extend(
                orphan_reaper.reap_spawned_processes(registry, reason=reason)
            )
        except Exception as exc:  # noqa: BLE001 - a cleanup never fails a verdict
            logger.warning(
                "[verification_ci_runner] could not give the spawned "
                "processes back: %s", exc,
            )
            break
        outstanding = _registered_processes(registry)
        if not outstanding:
            break
        if time.monotonic() >= deadline:
            logger.warning(
                "[verification_ci_runner] %d registered process(es) are "
                "still there after %.1fs; their owner(s) are still alive",
                len(outstanding), REAP_OWNER_TIMEOUT_SECONDS,
            )
            break
        # The gate is killed from the outside, and for a moment after
        # the kill the processes it started are still attributed to a
        # process that is on its way out.  A sweep that runs in that
        # window leaves them alone -- correctly, while that owner is
        # still there -- and nobody else is coming to give them back.
        # The runner is the process that outlives the gate, so the
        # runner is the process that waits for that window to close and
        # sweeps again.
        time.sleep(REAP_POLL_SECONDS)
    return given_back, _registered_processes(registry)


def _registered_processes(registry: Path) -> List[Dict[str, Any]]:
    """The processes the registry still names.  Never raises.

    An empty list is the answer the verdict needs: everything this run
    started has been given back.
    """
    try:
        import orphan_reaper
    except Exception:  # pragma: no cover - the module is stdlib-only
        return []
    try:
        return list(orphan_reaper.read_spawn_registry(registry))
    except Exception as exc:  # noqa: BLE001 - a cleanup never fails a verdict
        logger.warning(
            "[verification_ci_runner] could not read the spawn registry "
            "%s: %s", registry, exc,
        )
        return []


# ---------------------------------------------------------------------------
# The per-phase junit reports (evidence, never a verdict)
# ---------------------------------------------------------------------------
#
# The gate script writes one junit report per phase when
# :data:`GATE_JUNIT_DIR_ENV` names a directory.  Everything below reads
# those reports back into the verdict's evidence.
#
# The rule that governs this whole section: **the verdict is the exit
# code and nothing else.**  A missing report, an unreadable report and a
# malformed report all leave the verdict exactly where it was; they only
# decide what the evidence says.  A report that cannot be parsed is a
# broken report, not a broken gate — so it is recorded and the run goes
# on, exactly like the audit copy in :func:`_write_artifact`.

#: The junit file name carries the phase it belongs to.
_JUNIT_PHASE_RE = re.compile(r"^phase-(\d+)\.xml$")


def _junit_phase_number(path: Path) -> Optional[int]:
    """The phase a junit report belongs to (``phase-2.xml`` → ``2``).

    ``None`` for a file whose name does not follow the convention — the
    report is then not ours and is not read.
    """
    match = _JUNIT_PHASE_RE.match(path.name)
    return int(match.group(1)) if match else None


def _junit_node_id(case: ET.Element) -> str:
    """The node id a junit ``<testcase>`` stands for.

    The junit format does not carry pytest's node id — it carries the
    *class* part of it as a dotted path (``backend.tests.unit.test_foo``)
    and the test name beside it, so the id has to be rebuilt from what
    the format does carry:

    * a ``file`` attribute (the xunit1 family, and other producers) is
      the file path and is used verbatim;
    * otherwise the dotted class name is turned back into a path, and
      the components that name a *class* — they start with an upper-case
      letter — are kept as node-id segments instead of being folded
      into the file path.

    So a module-level test comes back as the id pytest itself prints
    (``backend/tests/unit/test_foo.py::test_bar``), and a class-based
    test keeps its class segment (``...::TestBar::test_baz``).  A class
    whose name does not follow the upper-case convention cannot be told
    apart from a package by the format itself, and comes back as part of
    the file path — the phase it failed in and the case's name are still
    exact.
    """
    name = (case.get("name") or "").strip()
    classname = (case.get("classname") or "").strip()
    file_attr = (case.get("file") or "").strip()

    if file_attr:
        module_dotted = file_attr.replace("\\", "/").replace("/", ".")
        if module_dotted.endswith(".py"):
            module_dotted = module_dotted[: -len(".py")]
        class_part = ""
        if classname.startswith(module_dotted):
            class_part = classname[len(module_dotted):].strip(".")
        segments = [file_attr]
        if class_part:
            segments.append(class_part)
        if name:
            segments.append(name)
        return "::".join(segments)

    if not classname:
        return name

    parts = classname.split(".")
    class_parts: List[str] = []
    while len(parts) > 1 and parts[-1][:1].isupper():
        class_parts.insert(0, parts.pop())
    segments = ["/".join(parts) + ".py"] + class_parts
    if name:
        segments.append(name)
    return "::".join(segments)


def _junit_first_line(node: ET.Element) -> str:
    """The first line of a failure's message, truncated.

    The ``message`` attribute is what pytest puts there — the exception's
    own message (``assert 41 == 42``), which is the line that says
    *what* broke.  The element's text is the whole traceback, and its
    first non-blank line is the source line; it is the fallback for a
    report that carries no message.
    """
    for source in (node.get("message") or "", node.text or ""):
        for line in source.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped[:MAX_JUNIT_MESSAGE_CHARS]
    return ""


def _junit_failure_text(node: ET.Element) -> str:
    """The whole text of a failure — its message and its traceback.

    The first line is what says *what* broke, but it is not always the
    whole of it: a driver that died prints its traceback inside the
    assertion that wrapped its exit code, so the error that matters
    can sit at the bottom of a message thousands of characters long.
    The first line is truncated to
    :data:`MAX_JUNIT_MESSAGE_CHARS`, so the whole text is what a
    shape that hides in a traceback can be read out of.
    """
    return "\n".join(
        part
        for part in (node.get("message") or "", node.text or "")
        if part
    )


def _junit_count(suite: ET.Element, attribute: str, fallback: int) -> int:
    """One count off a ``<testsuite>``, counted from its cases if absent.

    The attribute is what pytest wrote, and it is the authority; the
    count from the cases is the fallback for a report that does not
    carry it (and for one whose attribute is not a number).
    """
    raw = suite.get(attribute)
    if raw is None:
        return fallback
    try:
        return int(raw)
    except ValueError:
        return fallback


def clear_stale_junit_reports(junit_dir: Optional[Path]) -> Optional[str]:
    """Delete the per-phase junit reports a *previous* round left behind.

    The junit directory is reused across rounds — the runner only
    creates it (``mkdir(exist_ok=True)``) — so the reports a gate wrote
    a week ago are still lying in it.  The evidence reader globs
    ``phase-*.xml``, so a round whose gate died before writing a report
    of its own would read the old ones and judge the deliverable by
    them: on 2026-11-09 ``VP-025`` exited 3 after 0.04 s and the
    verdict still carried 11517 cases and 23 failures from seven days
    earlier.

    A report that belongs to an earlier round is not evidence about
    this one: read as if it were, it names cases this round never ran,
    and the repair loop then goes and fixes a failure that is not
    there (2026-11-08: a whole repair round was built out of reports
    six days old, and the gate it was meant to fix was green).  So the
    reports go before the gate runs — what is in the directory
    afterwards was written by this run.

    Only the ``phase-*.xml`` files are deleted: the audit copy
    (``ci_output.json``) and anything else in the directory are not
    ours to touch.

    ``None`` comes back when the directory was cleared (or when there
    was nothing to clear); the first error comes back otherwise.  The
    caller records it and carries on — a cleanup that failed must not
    change a verdict.
    """
    if junit_dir is None:
        return None
    directory = Path(junit_dir)
    try:
        reports = sorted(directory.glob("phase-*.xml"))
    except OSError as exc:  # noqa: BLE001 - a stuck directory is not a verdict
        logger.warning(
            "[ci_runner] could not list the stale junit reports in %s: %s",
            directory, exc,
        )
        return f"{type(exc).__name__}: {exc}"

    error: Optional[str] = None
    for report in reports:
        try:
            report.unlink()
        except OSError as exc:  # noqa: BLE001 - one stuck file, the rest go
            logger.warning(
                "[ci_runner] could not remove the stale junit report %s: %s",
                report, exc,
            )
            if error is None:
                error = f"{report.name}: {type(exc).__name__}: {exc}"
    return error


def _stale_junit_report_names(junit_dir: Optional[Path]) -> List[str]:
    """The names of the reports an earlier round left in the directory.

    The names are read **before** the cleanup, because afterwards there
    is nothing left to read: what is gone is what the cleanup took,
    and the difference between the two is what the reader is told
    (see :func:`_removed_junit_reports`).
    """
    if junit_dir is None:
        return []
    try:
        return sorted(
            path.name for path in Path(junit_dir).glob("phase-*.xml")
        )
    except OSError:  # noqa: BLE001 - evidence must not break a verdict
        return []


def _removed_junit_reports(
    junit_dir: Optional[Path], candidates: List[str],
) -> List[str]:
    """The candidates that are gone now — the ones the cleanup took.

    A candidate that is still there was **not** removed: either the
    cleanup could not unlink it, or it was never ours to take.  Either
    way it is not reported as removed — the evidence says what happened,
    not what was meant to happen.
    """
    if junit_dir is None:
        return []
    directory = Path(junit_dir)
    removed: List[str] = []
    for name in candidates:
        try:
            if not (directory / name).exists():
                removed.append(name)
        except OSError:  # noqa: BLE001 - evidence must not break a verdict
            continue
    return removed


def _clear_stale_gate_result(result_dir: Optional[Path]) -> Optional[str]:
    """Take the verdict file of an earlier round out of the way.

    The per-VP directory is reused across rounds, so the verdict the last
    round wrote is still there when the next round starts.  A verdict
    that belongs to an earlier round is not evidence about this one —
    grading this round by the last round's news would be exactly the
    kind of silent wrong answer this whole feature exists to remove.

    Returns the name of the file that was removed, or ``None``.
    """
    if result_dir is None:
        return None
    path = result_dir / GATE_RESULT_FILENAME
    try:
        path.unlink()
    except FileNotFoundError:
        return None
    except OSError as exc:  # noqa: BLE001 - a stale verdict is not fatal
        logger.warning(
            "[ci_runner] could not remove the stale gate result %s: %s",
            path, exc,
        )
        return None
    return path.name


def _junit_written_since(
    path: Path, since: float,
) -> Tuple[bool, Optional[str]]:
    """Whether *path* was written after the gate started.

    A report that predates the gate belongs to an earlier round: the
    directory is reused, so its presence says nothing about the run
    being graded.  The timestamp is read with
    :data:`JUNIT_MTIME_SLACK_SECONDS` of slack, because a filesystem
    that stores an mtime with one-second resolution rounds it **down**
    and would otherwise reject a report written a fraction of a second
    after the gate started.

    The second element of the answer is the reason when the answer is
    "no" **and** the reason is that the timestamp could not be read: a
    report that cannot be dated cannot be shown to be this round's, and
    the reader has to be able to say so out loud rather than drop the
    report silently.  Evidence must never raise.
    """
    try:
        mtime = path.stat().st_mtime
    except OSError as exc:  # noqa: BLE001 - a report that cannot be dated is not read
        return False, f"{path.name}: {type(exc).__name__}: {exc}"
    return mtime >= since - JUNIT_MTIME_SLACK_SECONDS, None


def _read_junit_evidence(
    junit_dir: Optional[Path],
    *,
    not_before: Optional[float] = None,
    since: Optional[float] = None,
) -> Dict[str, Any]:
    """The per-phase junit evidence a gate run left behind.

    Best-effort by construction: this function never raises.  A missing
    report, an unreadable one or a malformed one is recorded and the
    evidence comes back empty — the verdict has already been decided by
    the exit code, and a report that cannot be parsed must not be able
    to disturb it.

    ``not_before`` is the moment the gate started (wall clock).  The
    junit directory is reused across rounds, so a report that is older
    than that belongs to a round that has already ended — and a round
    that has already ended cannot say anything about this one.  Such a
    report is skipped: it is not this round's evidence, and reading it
    would turn "the machine could not decide" into "the deliverable is
    broken" (2026-11-09, ``VP-025``).  A report whose timestamp cannot
    be read is skipped the same way and named in ``junit_error`` — it
    cannot be shown to be this round's, and evidence must never raise.

    ``since`` is the same bound under the name the runner used before
    it: both are accepted, and ``not_before`` wins when both are
    given.  The bound is optional — a reader that does not know when
    the gate started reads what it finds.

    Whether the reports are **available** is an observed fact, not a
    guess about the entry: the directory was emptied before the gate
    started (:func:`clear_stale_junit_reports`), so what is in it
    afterwards is what this run wrote.  Reports in it → available; no
    reports in it → not available, with a reason.  A gate that ran the
    whole-repo gate somewhere else leaves its reports there, and this
    machine has none — reading whatever it happens to be carrying would
    attribute another round's failures to this one, so the evidence says
    "not available this run" instead.

    The framework does not know what the project's gate scripts are
    called: the entry is the project's to choose, and a name the
    framework recognises would be a name it would also mis-recognise
    somewhere else.
    """
    evidence: Dict[str, Any] = {
        "junit_phases": [],
        "junit_failures": [],
        # 2026-11-06: the machine-written failing set is present even
        # when there is no junit report to read — the key has to mean
        # the same thing on every path, or its absence reads as "the
        # machine did not say".
        "failed_cases": [],
        # Whether this run produced a junit report at all.
        # "the reports are not there" and "the reports were never going
        # to be here" are different facts, and a reader has to be able
        # to tell them apart: the first is a gap in the run, the second
        # is a property of the gate that was run.
        #
        # Spelled out rather than named by a constant (2026-11-10): the
        # contract's field set is **derived from this source** — the
        # allowed keys are read out of these evidence dictionaries — so
        # a key the derivation cannot see is a key the contract can
        # never allow.
        "junit_available": True,
    }
    if junit_dir is None:
        evidence["junit_available"] = False
        evidence["junit_unavailable_reason"] = (
            "the junit directory could not be created, so this run had "
            "nowhere to write a junit report"
        )
        return evidence

    try:
        reports = sorted(
            path for path in junit_dir.glob("phase-*.xml")
            if _junit_phase_number(path) is not None
        )
    except OSError as exc:  # noqa: BLE001 - evidence must not break a verdict
        evidence["junit_error"] = f"{type(exc).__name__}: {exc}"
        return evidence

    # The bound the reports are measured against: the moment the gate
    # started.  ``not_before`` is the name the reader knows it by;
    # ``since`` is the same bound under the name the runner used
    # before it.
    bound = not_before if not_before is not None else since
    errors: List[str] = []
    if bound is not None:
        # A report this round did not write is not this round's
        # evidence: the directory is reused across rounds, so what is
        # found there may belong to a run that has already been graded.
        # The filter runs **before** the availability decision below,
        # so "this run produced no report" is a statement about this
        # run even when a report of an earlier round survived the
        # deletion that precedes it.
        fresh: List[Path] = []
        for path in reports:
            written, reason = _junit_written_since(path, bound)
            if reason is not None:
                # A report whose timestamp cannot be read cannot be
                # shown to be this round's — and it says so, instead of
                # going missing without a word.
                errors.append(reason)
                continue
            if written:
                fresh.append(path)
        reports = fresh
        if errors:
            evidence["junit_error"] = "; ".join(errors)

    if not reports:
        # Nothing in the directory the run started from an empty one:
        # this run wrote no report.  A gate that ran the whole-repo
        # gate elsewhere leaves its reports there, and this machine has
        # none.
        evidence["junit_available"] = False
        evidence["junit_unavailable_reason"] = (
            "this run produced no junit report on this machine; a gate "
            "that runs elsewhere leaves its reports there"
        )
        return evidence

    phases: List[Dict[str, Any]] = []
    failures: List[Dict[str, Any]] = []

    for path in reports:
        phase = _junit_phase_number(path)
        # The report is not foreign input: only the reports **this
        # round** wrote are read (the filter above), and the pytest
        # that writes ``phase-<n>.xml`` is the one the gate script
        # (``scripts/run_tests.sh``) started on the repository's own
        # test suite.  The gate therefore already runs code that can
        # execute arbitrary commands on this machine, so parsing the
        # report it wrote grants no capability that was not there
        # before.
        #
        # The directory itself is *not* new — it is named after the
        # verification point and is reused across rounds — so "the
        # report is the gate's own" is established by the round the
        # report was written in, not by the directory it lives in.
        #
        # ``defusedxml`` is deliberately not introduced here: it is not
        # a declared dependency of this repository, and adding a
        # dependency for the sake of one static-scan finding is out of
        # scope for this change.
        try:
            root = ET.parse(path).getroot()  # nosec B314 - the gate's own pytest wrote it, see above
        except Exception as exc:  # noqa: BLE001 - a broken report is not a verdict
            errors.append(f"{path.name}: {type(exc).__name__}: {exc}")
            continue

        suites = (
            root.findall("testsuite") if root.tag == "testsuites" else [root]
        )
        tests = suite_failures = suite_errors = suite_skipped = 0
        for suite in suites:
            cases = suite.findall("testcase")
            tests += _junit_count(suite, "tests", len(cases))
            suite_failures += _junit_count(
                suite, "failures",
                sum(1 for case in cases if case.find("failure") is not None),
            )
            suite_errors += _junit_count(
                suite, "errors",
                sum(1 for case in cases if case.find("error") is not None),
            )
            suite_skipped += _junit_count(
                suite, "skipped",
                sum(1 for case in cases if case.find("skipped") is not None),
            )
            for case in cases:
                node_id = _junit_node_id(case)
                for kind in ("failure", "error"):
                    for node in case.findall(kind):
                        failures.append({
                            "phase": phase,
                            "node_id": node_id,
                            "kind": kind,
                            "first_line": _junit_first_line(node),
                            # The shape is taken with the whole message
                            # in hand, so it is recorded here rather
                            # than read off the truncated first line
                            # later.
                            "shape": _failure_shape(node),
                        })

        phases.append({
            "phase": phase,
            "tests": tests,
            "failures": suite_failures,
            "errors": suite_errors,
            "skipped": suite_skipped,
        })

    if len(failures) > MAX_JUNIT_FAILURES:
        failures = failures[:MAX_JUNIT_FAILURES]
        evidence["junit_failures_truncated"] = True

    evidence["junit_phases"] = phases
    evidence["junit_failures"] = failures
    # 2026-11-06: the machine-written identity of the failing set, under
    # the same key the schema path uses.  One key, one meaning: "which
    # cases failed, as the machine says it".  The fingerprint reads it
    # instead of the report's wording, so re-wording a round's report
    # can no longer look like a different defect.
    evidence["failed_cases"] = sorted({
        str(failure.get("node_id") or "").strip()
        for failure in failures
        if str(failure.get("node_id") or "").strip()
    })
    if errors:
        evidence["junit_error"] = "; ".join(errors)
    return evidence


def _failure_identity(evidence: Dict[str, Any], status: str) -> List[str]:
    """The machine-written identity of this run's failure (2026-11-04).

    What it is: the set of ids that say **what broke**, in words the
    machine wrote.  What it is not: a description of how the run
    looked — that is the judgment LLM's prose, and prose differs from
    round to round even when nothing about the defect did.

    Three sources, in order:

    1. **the failing junit node ids** — the gate's own record of which
       cases failed (the same ids :func:`_failed_case_ids_from_evidence`
       lifts into the verdict);
    2. **the machine's signal** — ``gate_failed`` / ``timeout`` /
       ``gate_not_executable`` — for a run that failed without naming a
       case;
    3. **the exit code** — for a run that failed without a signal.

    A run that passed has no failure, so it has no identity: the empty
    list is the honest answer, and the fingerprint of a passed point is
    never computed.
    """
    if status == STATUS_PASSED:
        return []

    failures = evidence.get("junit_failures")
    ids: List[str] = []
    if isinstance(failures, list):
        for failure in failures:
            if not isinstance(failure, dict):
                continue
            node_id = str(failure.get("node_id") or "").strip()
            if node_id:
                ids.append(node_id)
    if ids:
        return sorted(set(ids))

    parts: List[str] = []
    signal = str(evidence.get("signal") or "").strip()
    if signal:
        parts.append(f"signal:{signal}")
    exit_code = evidence.get("exit_code")
    if exit_code is not None:
        parts.append(f"exit_code:{exit_code}")
    if evidence.get("timed_out"):
        parts.append("timed_out:true")
    return parts


# ---------------------------------------------------------------------------
# The wall-clock shape of a failure
# ---------------------------------------------------------------------------
#
# One rule, two users.  The gate script asks it before it decides
# whether a failed phase is the code's fault or the machine's, and this
# module asks it again when the gate's own verdict says "inconclusive" —
# because a gate's exit code is not the only witness, and a phase that
# contains one deterministic failure is a code failure on any host.
#
# The rule is about the *shape* of the message, not about the case that
# produced it: the messages are written by the cases themselves, so the
# shape is what is left when the case's own name is gone.
#
# A wall-clock shape says the machine could not answer:
#
#   * it had no time -- a service that was not ready in time ("not ready
#     after 90s"), a run that did not settle in time ("did not settle
#     within 120.0s"), a subprocess the clock killed ("timed out after
#     120 seconds"), a budget that was exceeded ("took 2441.8 ms
#     (budget 200 ms)"), a wall-clock bound that was missed ("to finish
#     in < 2s, got 5.94s");
#   * or it could not be read at all -- a census the machine could not
#     answer ("the machine could not be read for this census").  An
#     answer nobody could read is the machine's answer and not a
#     statement about the code: recording it as a code failure is how a
#     machine that cannot be measured turns a delivery that did not
#     fail into a repair task.
#
# A transport shape says the connection broke under the client:
#
#   * a socket that was reset ("read ECONNRESET");
#   * a peer that went away mid-write ("socket hang up", "EPIPE").
#
# It is not a wall-clock shape — nothing timed out — but it is not the
# code's either, for the same reason the clock is not the code's: how
# long the window between "the server dropped the connection" and "the
# client noticed" lasts is a fact about the machine, not about the
# program.  A server that answers a request with an unhandled
# exception drops the connection, and the client only finds out when
# it hands the pooled socket to the next request; on a busy host that
# happens, on a quiet one it does not.
#
# Everything else is the code's: an assertion about behaviour, a wrong
# value, a refused start.  Those stay failures on every host, and a
# rule that treated them as the machine's would hide real regressions.

#: The shapes that mean "the machine could not answer".
_WALL_CLOCK_SHAPE_PATTERNS = (
    # a service that did not answer in time
    re.compile(r"\bnot ready (?:after|within)\b", re.IGNORECASE),
    re.compile(r"\bdid not become ready within\b", re.IGNORECASE),
    # a run that did not settle in time
    re.compile(r"\bdid not settle within\b", re.IGNORECASE),
    re.compile(r"\bdid not (?:finish|complete) within\b", re.IGNORECASE),
    # a subprocess the clock killed
    re.compile(r"\btimed out\b", re.IGNORECASE),
    re.compile(r"\btimeout", re.IGNORECASE),
    # a budget that was exceeded
    re.compile(r"\btook\b.*\bbudget\b", re.IGNORECASE),
    re.compile(r"\bwithin (?:the |its )?budget\b", re.IGNORECASE),
    re.compile(r"\bbudget (?:was )?exceeded\b", re.IGNORECASE),
    re.compile(r"\bwall-clock budget\b", re.IGNORECASE),
    # a wall-clock bound that was missed
    re.compile(r"\bfinish in\b.*\bgot\b", re.IGNORECASE),
    re.compile(r"\bexpected\b.*\bin <\s*[\d.]+s\b", re.IGNORECASE),
    # a machine that could not be read at all
    re.compile(r"\bthe machine could not be read\b", re.IGNORECASE),
)

#: The shapes that mean "the connection broke under the client".
_TRANSPORT_SHAPE_PATTERNS = (
    # a socket that was reset by the peer
    re.compile(r"\bECONNRESET\b"),
    re.compile(r"\bECONNABORTED\b"),
    re.compile(r"\bEPIPE\b"),
    # the same thing said in words
    re.compile(r"\bsocket hang ?up\b", re.IGNORECASE),
    re.compile(r"\bconnection reset by peer\b", re.IGNORECASE),
    re.compile(r"\bconnection aborted\b", re.IGNORECASE),
    re.compile(r"\bbroken pipe\b", re.IGNORECASE),
)


def is_wall_clock_shaped(message: str) -> bool:
    """Does this failure message describe a wall-clock failure?

    "Wall-clock" here is the machine's inability to answer: it ran out
    of time, or it could not be read at all.  A message that says the
    machine could not be read is one of those shapes.

    An empty message is **not** a wall-clock shape: a failure the
    evidence does not describe cannot be excused by the machine.
    """
    text = str(message or "")
    if not text.strip():
        return False
    return any(pattern.search(text) for pattern in _WALL_CLOCK_SHAPE_PATTERNS)


def is_transport_shaped(message: str) -> bool:
    """Does this failure message describe a broken connection?

    An empty message is **not** a transport shape, for the same reason
    an empty message is not a wall-clock shape: a failure the evidence
    does not describe cannot be excused by the machine.
    """
    text = str(message or "")
    if not text.strip():
        return False
    return any(pattern.search(text) for pattern in _TRANSPORT_SHAPE_PATTERNS)


def is_environment_shaped(message: str) -> bool:
    """Is this failure the machine's rather than the code's?

    Two shapes count: the wall-clock ones (the machine ran out of
    time) and the transport ones (the connection broke under the
    client).  Both are facts about the host rather than about the
    program, which is exactly what a host that cannot keep time is
    telling the reader.
    """
    text = str(message or "")
    if not text.strip():
        return False
    return is_wall_clock_shaped(text) or is_transport_shaped(text)


#: The shapes one failure can have.
SHAPE_WALL_CLOCK = "wall-clock"
SHAPE_TRANSPORT = "transport"
SHAPE_CODE = "code"


def _failure_shape(node: ET.Element) -> str:
    """What one failure is: the clock's, the network's, or the code's.

    The wall-clock shape is read off the **first line** of the message,
    the way it has always been read: the first line is what says what
    broke.

    The transport shape is read off the **whole** message, because a
    connection that broke is very often not what the first line says.
    The CI's own phase-2 report carried the browser-replay failure as
    "the browser driver failed (exit 1)" — an assertion that wraps the
    driver's exit code — with ``read ECONNRESET`` quoted 2378
    characters into the message, at the bottom of the traceback the
    assertion printed.  A first line never sees it.

    A failure that is neither is the code's.  That is the only answer
    that hides nothing: every other shape is a guess about the host.
    """
    if is_wall_clock_shaped(_junit_first_line(node)):
        return SHAPE_WALL_CLOCK
    if is_transport_shaped(_junit_failure_text(node)):
        return SHAPE_TRANSPORT
    return SHAPE_CODE


def _failure_is_the_machines(failure: Dict[str, Any]) -> bool:
    """Is this failure the machine's rather than the code's?

    The shape the evidence carries is the reader's answer, and it is
    the answer that counts — it was taken with the whole message in
    hand.  A record written by hand carries no shape, and then the
    first line of the message is all there is to read.
    """
    shape = str(failure.get("shape") or "")
    if shape:
        return shape in (SHAPE_WALL_CLOCK, SHAPE_TRANSPORT)
    return is_environment_shaped(str(failure.get("first_line") or ""))


def _blocking_failures(
    junit_evidence: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """The failures in the evidence that are **not** the machine's.

    These are the failures that keep a phase — and a whole gate run —
    FAILED even on a host that could not measure wall-clock time.
    A wall-clock shape is the machine's; so is a transport shape, for
    the same reason: the window between "the server dropped the
    connection" and "the client noticed" is a fact about the host.
    """
    failures = junit_evidence.get("junit_failures") or []
    return [
        failure for failure in failures
        if not _failure_is_the_machines(failure)
    ]


def phase_report_evidence(report_path: str) -> str:
    """What one phase's junit report says about its failures.

    Returns ``"<shape>|<skipped>"``, where ``shape`` is one of:

    * ``no-evidence`` — the report is missing, unreadable, malformed, or
      names no failure at all.  Nothing in it says the failure was the
      machine's, so the failure is the code's;
    * ``wall-clock`` — every failure in the report is a wall-clock shape;
    * ``environment`` — every failure in the report is a transport shape
      (a connection that broke), so the whole phase is the machine's;
    * ``code`` — anything else: at least one failure is not a wall-clock
      shape, or the phase mixes a wall-clock failure with another kind.

    The two shapes the machine owns are reported apart because the
    gate reads them apart: it calls a ``code`` phase FAILED and
    anything else INCONCLUSIVE on a host it could not measure.

    2026-11-14 (merging origin/main@12534b6a): main's model had two
    shapes -- ``wall-clock`` and ``code`` -- and this branch's model
    had three -- ``wall-clock``, ``environment`` and ``code`` -- with
    a phase excused whenever **every** failure was the machine's.  The
    two disagree on exactly one recorded failure, and it is the one
    both sides transcribed from the same CI run: the browser-replay
    failure, whose message wraps ``read ECONNRESET`` at the bottom of
    the traceback it prints.  Main has no transport shape, so it reads
    that failure as the code's; this branch reads the whole message
    and sees the broken connection, so it reads it as the machine's.

    Both readings are kept, and the phase is what tells them apart:
    a phase whose failures are **all** broken connections is
    ``environment`` (this branch's reading -- the connection broke, so
    the code is not what failed), while a phase that mixes a
    wall-clock failure with a transport one is ``code`` (main's
    reading -- one failure that is not a wall-clock shape is enough to
    keep the phase FAILED).  A single transport failure therefore
    reads as the machine's, exactly as this branch's recorded CI
    failure requires, and a phase that also carries a wall-clock
    failure keeps main's verdict.
    """
    try:
        root = ET.parse(Path(report_path)).getroot()  # nosec B314 - the gate's own pytest wrote it
    except Exception:  # noqa: BLE001 - a broken report names no failure
        return "no-evidence|?"
    suites = root.findall("testsuite") if root.tag == "testsuites" else [root]
    skipped = 0
    shapes: List[str] = []
    for suite in suites:
        cases = suite.findall("testcase")
        skipped += sum(1 for case in cases if case.find("skipped") is not None)
        for case in cases:
            for kind in ("failure", "error"):
                for node in case.findall(kind):
                    shapes.append(_failure_shape(node))
    if not shapes:
        return f"no-evidence|{skipped}"
    if all(shape == SHAPE_WALL_CLOCK for shape in shapes):
        return f"wall-clock|{skipped}"
    if all(shape == SHAPE_TRANSPORT for shape in shapes):
        return f"environment|{skipped}"
    return f"code|{skipped}"


def run_ci_verification(
    vp: Dict[str, Any],
    *,
    project_dir: Path,
    artifact_dir: Optional[Path] = None,
    plan_dir: Optional[Path] = None,
    round_no: Optional[int] = None,

) -> CiRunResult:
    """Run one ``full_ci`` gate (or one ``e2e`` command entry) and grade it
    on the exit code.

    Deterministic end to end — same tree, same entry, same verdict, every
    round. Never raises: a broken entry is a FAILED verdict carrying the
    reason, not an exception the round has to survive.

    2026-10-27：结论绑在树上。``head_sha`` / ``tree_sha`` 在**开跑前**取定
    （门禁跑的是哪棵树，必须是它开跑时的那棵），随工件与裁决一起落盘；
    已有工件若来自别的提交，旧结论一律作废并留下痕迹。

    The two kinds share this runner because they are the same kind of
    thing: **a command whose exit code is the verdict**.  A ``full_ci`` VP
    runs its ``ci_entry``; an ``e2e`` command point runs its
    ``entry_command`` — and neither of them opens an LLM session.

    *plan_dir* is where the plan's own CI contract lives
    (``<plan_dir>/ci_contract.json``): the plan declares which exit codes
    mean "the gate could not decide", where its gate's budget comes from
    and whether its gate's output is in the framework's summary format
    (see :mod:`ci_contract`).  A plan that writes no contract gets the
    framework's default, and its verdict is exactly the one it has always
    been.

    Whatever happens, the run leaves a **machine-written** identity
    behind (:data:`FAILURE_IDENTITY_FIELD`) and — when an artifact
    directory was given — an artifact that carries it.  A failure that
    leaves nothing machine-written behind is a failure the next round
    cannot recognise as the same failure.

    ``round_no`` names the round this run belongs to.  It is **evidence**,
    not a knob: the artifact directory of a VP is reused across rounds,
    so without it a later round silently replaces the forensic copy of an
    earlier one and nobody can say which round a conclusion is quoting
    (2026-11-08).  It is **not** part of the artifact the runner writes —
    the artifact stays exactly what the contract describes — but it names
    the **copy** the runner writes beside it
    (``ci_output.round-<n>.json``), because the evidence directory is
    reused across rounds and the next round would otherwise overwrite
    this round's evidence.  A caller that does not know its round gets it
    from the plan's context pack; see :func:`_resolve_round`.  ``None``
    means "the round is not known here" — the artifact then says so
    instead of inventing a number.
    """
    vp_id = str(vp.get("id", "unknown"))
    result = CiRunResult()
    project_dir = Path(project_dir)

    # 开跑前取定"判它的是哪次提交"。空串 = 不是 git 仓库 / git 不可用 ——
    # 那就承认不知道，而不是猜一个。
    head_sha = _git_rev_parse(project_dir, "HEAD")
    result.judged_head = head_sha

    # 2026-11-20（合并 base）：出处在**开跑前**取一次就够了 —— 工件里
    # 写的是它，判定前读旧工件比的是它，两边必须是同一份。它取自
    # ``verifier_source``（判它的那个文件、它的 sha256、它那棵树的 HEAD），
    # 所以取一次、两边共用。
    source = verifier_source(project_dir)
    judged_by = str(source.get("git_head") or "").strip()

    try:
        contract = load_ci_contract(plan_dir)
    except Exception as exc:
        # 契约是**输入**，不是判据。读契约的那个模块承诺自己绝不抛，但它
        # 的承诺不该由门禁的正确性来兜底：契约加载器因为任何原因炸了，
        # 门禁照样要跑，判定照样用框架默认。
        logger.warning(
            "verification_ci_runner: the CI contract could not be loaded "
            "(%s) — using framework defaults",
            exc,
        )
        contract = CiContract(error=f"the contract could not be loaded: {exc}")

    issues = validate_vp(
        vp, project_dir=project_dir, require_single_entry=False,
    )
    if issues:
        result.reasons = [f"schema: {i.detail}" for i in issues]
        result.evidence = {
            "vp_id": vp_id,
            "schema_issues": [i.to_dict() for i in issues],
            # 2026-11-20（合并 base）：这里**不再**另写 head_sha /
            # tree_sha / judged_head —— 工件的字段集是封闭的（那份契约由
            # 生产方 / 消费方 / 测试三边共用），多写一个字段就是工件违反
            # 自己那份契约。出处写在契约里已有的 ``verifier_source`` 上
            # （它带 git_head），裁决上另有 ``judged_head``（判它的提交）。
            # 2026-11-02: the declaration this verdict was based on —
            # which exit codes mean "could not decide", and whether that
            # declaration was usable at all.
            "ci_contract": contract.to_evidence(),
            # 2026-11-04: the schema's own words ARE the machine-written
            # identity — they are produced by the validator, not by a
            # model, and they are the same in every round that hits the
            # same defect.
            # 2026-11-14: the key is spelled out **literally** so the
            # artifact contract's derivation can see it (see
            # :data:`FAILURE_IDENTITY_FIELD`).
            "failure_identity": [i.detail for i in issues],
            # 2026-11-06: the machine-written identity of the defect.
            # This path never ran a single case, so there were no junit
            # node ids to name — and the failure identity fell back to
            # the report's **wording**, which is reworded every round.
            # That is what made the same rejection look like a new
            # root cause three rounds in a row (2026-11-05).
            "failed_cases": sorted({i.failure_id() for i in issues}),
            # 2026-11-05: this path used to carry no provenance at all
            # and wrote no artifact — so a round that never ran a single
            # case left **nothing** on disk, and the next round could
            # not tell "which file judged me" from "what did it say".
            "verifier_source": source,
            # 2026-11-09: the round is **not** part of this evidence:
            # ``ci_output.json`` carries the contract fields only, and
            # the round this artifact belongs to is named by the
            # per-round copy (``ci_output.round-<n>.json``) that
            # :func:`_write_artifact` writes next to it.
        }
        # 2026-11-04: the artifact is written **before** the return.  It
        # used to be written at the very end of the function, so a gate
        # that never started — rejected by the schema — left no artifact
        # at all, and the round had nothing machine-written to compare.
        # 2026-11-09: the write goes through :func:`_write_ci_artifacts`,
        # so the payload is checked against the contract on this path
        # too — and the round's own copy is written beside it.
        _write_ci_artifacts(
            artifact_dir, vp_id, result.evidence, round_no=round_no,
        )
        return result

    entry = _entry_of(vp)
    # The label and the evidence key name the kind of entry that ran, so
    # a reader is never told a command point ran a whole-repo gate.
    is_e2e = str(vp.get("verification_method") or "").strip() == E2E_METHOD
    label = E2E_METHOD if is_e2e else "full_ci"
    entry_key = ENTRY_COMMAND_FIELD if is_e2e else CI_ENTRY_FIELD
    project_dir = Path(project_dir)
    # 2026-11-18 (VP-022): "the command exited 0" answers "did it pass",
    # not "was this the lane the plan asked for" — and the second half of
    # that fact has an owner: the script in this tree that declares the
    # marker selection.  The verdict names it, so the answer can be read
    # against the point's own words.  A tree that declares the selection
    # nowhere gets no note: the framework does not name a script it
    # cannot read.
    lane_note = lane_provenance_note(project_dir, entry)
    timeout = ci_timeout(vp, project_dir=project_dir, entry=entry, contract=contract)
    declared_budget = gate_budget_seconds(project_dir, entry, contract=contract)
    # A contract that does not name a summary format has not promised that
    # its gate's output looks like this repository's gate — so nothing is
    # parsed.  Reading a foreign format with this repository's patterns
    # would put a wrong reading into the evidence, and "nothing is known"
    # is the true thing to say.
    parse_summary = contract.parses_summary()

    # 判定前先看上一轮的工件：它的结论**只对产生它的那棵树有效**。旧工件
    # 没有出处（无法证明出处）或它的出处不是当前判它的那棵树（那是别的提交
    # 上的结论）→ 旧结论作废，这一轮真跑，并把作废写进结果。
    superseded = _superseded_artifact(artifact_dir, vp_id, judged_by)

    started = time.monotonic()
    exit_code: Optional[int] = None
    stdout = stderr = ""
    timed_out = False
    error = ""
    gate_summary: Dict[str, Any] = {}
    reaped: List[Dict[str, Any]] = []
    outstanding: List[Dict[str, Any]] = []

    # The registry of the processes this run starts.  It is named in the
    # gate's environment, so the service, the reaper daemon the service
    # starts and the harness that spawns a server all write themselves
    # into the same file — and the runner can give them back when the
    # gate is gone.
    registry_dir, registry = _spawn_registry()
    gate_env = ci_subprocess_env()
    gate_env["PDT_SPAWN_REGISTRY"] = str(registry)
    # 2026-11-05: the gate entry used to have to create the venv
    # itself, and the way it did that was a ``ln -sfn`` shell hack
    # pointing at another checkout — which is what the path preflight
    # then had to guess about ("which operand does this command
    # *produce*?").  The venv the gate may reuse is named here instead,
    # so a new entry can be the plain ``CI=true bash scripts/run_tests.sh``.
    shared_venv = shared_venv_for(project_dir)
    if shared_venv:
        gate_env["PDT_SHARED_VENV"] = shared_venv

    # 2026-11-14：入口是人会在项目里敲的命令（python3 -m pytest …），而
    # 「在项目里跑」的既定含义是 scripts/run_tests.sh 那样先激活
    # $PROJECT_ROOT/backend/.venv。后端进程的 PATH 指向的是「某个」checkout
    # 的 venv（本机上另一个项目的，缺 filelock，让整条 e2e lane 变成 68 个
    # 收集错误），所以这里把 venv 的 bin 放到它前面。
    venv_bin = Path(shared_venv) / "bin" if shared_venv else None
    if venv_bin is not None and venv_bin.is_dir():
        path_entries = [
            p for p in gate_env.get("PATH", "").split(os.pathsep) if p
        ]
        if str(venv_bin) not in path_entries:
            gate_env["PATH"] = os.pathsep.join([str(venv_bin), *path_entries])

    # The junit reports of the phases land next to the audit copy of this
    # verdict — the same directory ``_write_artifact`` uses — so the two
    # pieces of evidence sit together and the report names the phase it
    # belongs to.  The gate environment already carries the spawn
    # registry above; the junit directory joins it on the same dict, so
    # the one subprocess sees both.
    junit_dir: Optional[Path] = None
    stale_junit_error: Optional[str] = None
    gate_result_dir: Optional[Path] = None
    if artifact_dir is not None:
        candidate = Path(artifact_dir) / vp_id
        try:
            candidate.mkdir(parents=True, exist_ok=True)
        except OSError as exc:  # noqa: BLE001 - evidence must not break a verdict
            # The directory could not be created, so pytest would fail to
            # write its report — and a gate that fails because its
            # *report* could not be written is a verdict about the
            # reporting, not about the code. Run without it.
            logger.warning(
                "[ci_runner] could not create the junit directory %s: %s",
                candidate, exc,
            )
        else:
            junit_dir = candidate
            # 2026-11-09: the directory is reused across rounds, so the
            # reports of a previous round are still in it.  The gate
            # writes its own reports on top, and a gate that dies before
            # writing any would leave the reader looking at the old ones
            # — which is how a gate that exited 3 after 0.04 s ended up
            # with a verdict read out of a week-old report.  Clear them
            # before the gate runs, so whatever is there afterwards is
            # this round's.
            #
            gate_result_dir = candidate
            # The directory is named after the verification point, so it
            # is the **same** directory round after round.  What an
            # earlier round wrote into it is not this round's evidence —
            # so it is deleted before the gate is started, below, and
            # the reader sees only what this round wrote.
            gate_env[GATE_JUNIT_DIR_ENV] = str(candidate)
            # The structured verdict lands in the SAME directory: both
            # are this round's account of this round, and a reader that
            # has to look in two places to find the two halves of one
            # verdict is a reader that will look in only one of them.
            gate_env[GATE_RESULT_DIR_ENV] = str(candidate)

    # The reports of an earlier round are still in that directory -- it
    # is reused across rounds -- and they are not evidence about this
    # run.  They go before the gate starts, so that whatever is in the
    # directory afterwards was written by this run.
    #
    # The names are read **before** the cleanup, because afterwards there
    # is nothing left to read: what is gone is what the cleanup took,
    # and the difference between the two is what the evidence says.
    stale_candidates = _stale_junit_report_names(junit_dir)
    stale_junit_error = clear_stale_junit_reports(junit_dir)
    stale_removed = _removed_junit_reports(junit_dir, stale_candidates)

    # Same reasoning for the verdict file: a verdict an earlier round
    # wrote there says nothing about this round, and reading it would
    # grade this round by the last round's news.
    stale_gate_result = _clear_stale_gate_result(gate_result_dir)
    if stale_gate_result:
        logger.info(
            "[ci_runner] removed the gate result %s left by an earlier "
            "round", stale_gate_result,
        )

    # The moment the gate starts, in wall clock.  Everything the gate
    # writes after this is this round's; everything older is a leftover
    # from a round that is over.  The cleanup above removes the leftovers
    # when it can — but it can fail (a directory that cannot be written
    # to, a file that cannot be unlinked), and then the reader has to be
    # able to tell the two apart on its own.
    gate_started_wall = time.time()

    try:
        try:
            completed = run_bounded(
                entry,
                cwd=str(project_dir),
                text=True,
                timeout=timeout,
                env=gate_env,
            )
            exit_code = completed.returncode
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            if parse_summary:
                gate_summary = parse_gate_summary(stdout)
            error = _timeout_reason(
                timeout,
                time.monotonic() - started,
                gate_summary,
                declared_budget,
            )
        except Exception as exc:  # noqa: BLE001 - a broken gate is FAILED
            error = f"{type(exc).__name__}: {exc}"
    finally:
        # The gate may have been killed before its own cleanup could
        # run — and a service is detached, so it outlives the gate that
        # started it.  The runner is the process that outlives the
        # gate, so the runner is the process that gives it back.
        reaped, outstanding = _reap_spawned(
            registry, reason="the CI gate ended",
        )
        shutil.rmtree(registry_dir, ignore_errors=True)

    duration = time.monotonic() - started
    stdout_head = stdout[:MAX_OUTPUT_CHARS]
    stdout_tail = stdout[-MAX_OUTPUT_CHARS:]
    stderr_head = stderr[:MAX_OUTPUT_CHARS]
    stderr_tail = stderr[-MAX_OUTPUT_CHARS:]
    if parse_summary and not gate_summary:
        gate_summary = parse_gate_summary(stdout)

    # 2026-11-22: the structured verdict.  It is read ONLY when the
    # plan's contract declared the format — a gate that never promised
    # a verdict file is not asked for one, and a file that happens to be
    # lying around is not read as if it were this round's verdict.
    gate_result: Optional[Dict[str, Any]] = None
    gate_result_error: Optional[str] = None
    if contract.reads_gate_result():
        gate_result, gate_result_error = _read_gate_result(gate_result_dir)

    # The gate's own account of itself, lifted to the top level of the
    # evidence so a reader does not have to dig into ``gate_summary``
    # for it.  ``gate_elapsed_seconds`` is what the gate reported; a
    # gate that reported nothing falls back to the time the runner
    # measured, which is the same number for a gate that ran to its end.
    exhausted_in = str(gate_summary.get("budget_exhausted_in") or "")
    gate_verdict = str(gate_summary.get("verdict") or "")
    gate_elapsed = gate_summary.get("elapsed_seconds")
    if gate_elapsed is None:
        gate_elapsed = int(duration)

    # The lines that carry a lane's conclusion — the gate's own, and
    # the framework's answer to the question the gate's output cannot
    # answer: **which** lane ran, and who declared it.  The note is
    # not a line of stdout, but it is a line about the lane, and it
    # belongs with the lane's other lines (2026-11-18, VP-022).
    lane_lines = list(lane_summaries(stdout)) if parse_summary else []
    if lane_note:
        lane_lines.append(lane_note)

    evidence: Dict[str, Any] = {
        "vp_id": vp_id,
        entry_key: entry,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_seconds": round(duration, 2),
        "timeout_seconds": timeout,
        "budget_exceeded": timed_out,
        "stdout_head": stdout_head,
        "stdout_tail": stdout_tail,
        "stderr_head": stderr_head,
        "stderr_tail": stderr_tail,
        # 2026-11-20（合并 base）：这里**不再**另写 head_sha / tree_sha /
        # started_at / project_dir / judged_head —— 工件的字段集是封闭的
        # （那份契约由生产方 / 消费方 / 测试三边共用），多写一个字段就是
        # 工件违反自己那份契约。出处写在契约里已有的 ``verifier_source``
        # 上（它带 git_head），裁决上另有 ``judged_head``（判它的提交）。
        #
        # 2026-12-01（合并 base）：``lane_summaries`` 这个**字段本身**在契约
        # 里，base 那边的 lane 出处说明（VP-022）就落在它里面（``lane_lines``
        # = 摘要行 + 出处说明）—— 那是往已有的槽里多写一行，不是多写一个
        # 字段，契约照样成立。
        "lane_summaries": lane_lines,
        "ci_timeout_seconds": timeout,
        "gate_budget_seconds": declared_budget,
        "gate_summary": gate_summary,
        "spawned_processes_reaped": reaped,
        # 2026-11-08: the proof that this run left nothing behind.  The
        # entries that are still registered are the processes this run
        # started and could not give back -- an empty list says every
        # one of them is gone.
        "spawned_processes_outstanding": outstanding,
        "spawned_processes_all_given_back": not outstanding,
        "budget_exhausted_in": exhausted_in,
        "gate_elapsed_seconds": gate_elapsed,
        # What the host the gate ran on could measure.  A verdict made
        # on a host that cannot keep time is a verdict about a
        # different machine than one made on a host that can, and the
        # reader has to be able to tell them apart.
        "host_timing": parse_host_timing(stdout),
        # The declaration this verdict was based on: which exit codes
        # mean "could not decide", and whether that declaration was
        # usable at all.
        "ci_contract": contract.to_evidence(),
        # 2026-11-05: the verdict says which file judged it — the same
        # question the schema-failure path answers, asked of the normal
        # path too.
        "verifier_source": source,
        # 2026-11-10: which round this run belongs to is **not** a field
        # of this evidence.  The artifact carries the contract fields
        # only — a round label in here would make the artifact a copy of
        # itself — and the round is named by the per-round copy
        # (``ci_output.round-<n>.json``) that sits next to it.
    }
    if error:
        evidence["error"] = error
    # 2026-11-20（合并 base）："旧结论已忽略"这件事**不写进工件** ——
    # 工件的字段集是封闭的（那份契约由生产方 / 消费方 / 测试三边共用），
    # 作废的审计写在**裁决的理由**里（见本函数末尾），那一份不属于契约。
    #
    # 2026-12-01（合并 base）：下面这几个键**在契约里**（``ci_artifact`` 的
    # ``CI_ARTIFACT_FIELDS`` —— ``junit_stale_cleanup_error`` 与
    # ``gate_result`` / ``gate_result_available`` / ``gate_result_error``
    # 都在），所以写它们不违反"字段集是封闭的"那条约定。
    if stale_junit_error:
        # 2026-11-09: the cleanup of the previous round's junit reports
        # failed.  That is a fact about the bookkeeping, not about the
        # deliverable — it is recorded here and the verdict stays what
        # the gate's exit code said it was.
        evidence["junit_stale_cleanup_error"] = stale_junit_error

    # The structured verdict, when the contract asked for one.  The
    # keys are there either way: a reader has to be able to tell "the
    # gate wrote no verdict" from "the framework did not look".
    if contract.reads_gate_result():
        evidence["gate_result_available"] = gate_result is not None
        if gate_result is not None:
            evidence["gate_result"] = gate_result
        if gate_result_error:
            evidence["gate_result_error"] = gate_result_error

    # The junit evidence is added to the evidence, and it never decides
    # the verdict on its own: the exit code alone decides PASSED /
    # FAILED.  The reports are read after the gate ran, and a report
    # that cannot be parsed changes nothing here — it only changes what
    # the evidence says.
    #
    # There is one exception, and it is the exception the whole
    # host-measurability work is about: a gate that says "the host
    # could not be measured" is asking to be believed, and the only way
    # to check that claim is to read the failures the gate already
    # wrote down.  A failure that is not the machine's shape — neither
    # a wall-clock one nor a transport one — is the code's, whatever
    # the machine was doing; so the gate's exit code is not allowed to
    # be the only witness.
    #
    # And only the reports **this round** wrote are read: the
    # directory is reused across rounds, so a report an earlier round
    # left there says nothing about the run being graded.
    junit_evidence = _read_junit_evidence(
        junit_dir, not_before=gate_started_wall,
    )
    evidence.update(junit_evidence)
    # Did this round produce a report at all?  The answer is what tells
    # "nothing failed" apart from "nothing was measured" — and it is
    # answered by the reports themselves, not by the cleanup having
    # succeeded.
    #
    # The answer is read out of the **phases the reader could read**,
    # not out of ``junit_available``: a report that exists but cannot be
    # parsed (a malformed one, a zero-byte one) is not a report this
    # round produced — the reader caught the error, recorded it in
    # ``junit_error`` and moved on, so the round has no phase at all.
    #
    # The two keys answer two different questions, and both can be true
    # at once: ``junit_available`` says a report **file** was there (the
    # upstream meaning, unchanged here), ``junit_fresh`` says this round
    # **read a phase** out of it.  A malformed report is exactly the case
    # where the file was there and it said nothing.
    junit_fresh = bool(junit_evidence.get("junit_phases"))
    evidence["junit_fresh"] = junit_fresh
    if stale_removed:
        # The reports of an earlier round that were in the way.  They
        # are named so a reader can see that this run started from a
        # clean directory rather than from somebody else's evidence.
        evidence["junit_stale_reports_removed"] = sorted(stale_removed)
    # The host's own account of itself, lifted to the top level of the
    # evidence: an operator reading the artifact has to be able to see
    # *why* this machine's verdict is worth less than a quiet one's.
    evidence["host_measurable"] = gate_summary.get("host_measurable")

    could_not_decide = (
        not timed_out
        and not error
        and _gate_could_not_decide(exit_code, gate_summary, contract)
    )
    blocking_failures = (
        _blocking_failures(junit_evidence) if could_not_decide else []
    )

    # 2026-11-22: the structured verdict decides, when there is one.
    # ``timed_out`` and ``error`` still come first — a gate that ran out
    # of time or could not be executed at all has no verdict to give —
    # and the exit code / junit logic below still decides when the
    # verdict is absent or unusable.
    _structured: Optional[Tuple[str, str, str]] = None
    if not timed_out and not error and gate_result is not None:
        _structured = _gate_result_verdict(gate_result, exit_code)

    if _structured is not None:
        _status, _reason, _signal = _structured
        result.status = _status
        if _signal:
            evidence["signal"] = _signal
        result.reasons = [
            f"[{label}] `{entry}` {_reason}（用时 {duration:.0f}s）"
            + (
                f"；{lane_note}"
                if (_status == STATUS_PASSED and lane_note)
                else ""
            )
        ]
        tail = stderr_tail.strip() or stdout_tail.strip()
        if tail:
            result.reasons.append(f"输出尾部：{tail[-600:]}")
    elif not timed_out and not error and exit_code == 0:
        result.status = STATUS_PASSED
        # 2026-11-18 (VP-022): the verdict now says **which** lane ran,
        # and who declared it — "the command exited 0" alone answers a
        # different question than the one the point asked, and the
        # framework read the difference as "answered another question".
        # The clause is added only when somebody declares the selection;
        # a lane nobody declared gets no clause at all.
        result.reasons = [
            f"[{label}] `{entry}` 退出码 0（用时 {duration:.0f}s）"
            + (f"；{lane_note}" if lane_note else "")
        ]
    elif could_not_decide and not blocking_failures:
        # The gate could not decide.  That is not a verdict about the
        # code, so it is not a FAILED verdict: a FAILED verdict is what
        # the repair loop turns into a fix task, and a machine that ran
        # out of time has not proven a deliverable defective.
        result.status = STATUS_INCONCLUSIVE
        # 2026-11-05: the machine could not answer — the gate ran out of
        # its budget, said it could not decide, or said the host was not
        # measurable.  That is a fact about the *run*, and it says so in
        # the same machine-readable vocabulary the FAILED branch uses.
        # Without it the triage layer sees "no signal", which it reads
        # as "nothing was determined about the deliverable" and files as
        # a ``deliverable_defect`` — a repair task against a delivery
        # nobody has proven defective.  The verdict already said
        # INCONCLUSIVE; the evidence now says *why* in the words the
        # classifier knows: ``gate_inconclusive`` is an infrastructure
        # problem.
        evidence["signal"] = SIGNAL_GATE_INCONCLUSIVE
        result.reasons = [
            f"[{label}] `{entry}` "
            + _inconclusive_reason(
                exit_code=exit_code,
                gate_verdict=gate_verdict,
                exhausted_in=exhausted_in,
                summary=gate_summary,
                declared_budget=declared_budget,
                elapsed=gate_elapsed,
                duration=evidence["duration_seconds"],
            )
        ]
        tail = stderr_tail.strip() or stdout_tail.strip()
        if tail:
            result.reasons.append(f"输出尾部：{tail[-600:]}")
    else:
        result.status = STATUS_FAILED
        signal = ""
        if timed_out:
            detail = error
            signal = SIGNAL_TIMEOUT
        elif error:
            detail = f"入口无法执行：{error}"
            signal = SIGNAL_GATE_NOT_EXECUTABLE
        elif blocking_failures:
            # The gate said the machine could not be measured, and the
            # evidence says otherwise: at least one failure is neither a
            # wall-clock shape nor a transport shape, so it is the
            # code's.  The reason names the case and its message — "the
            # host was busy" is not an explanation a reader can check.
            sample = blocking_failures[0]
            detail = (
                f"退出码 {exit_code}（门禁说机器答不了，但失败里有既不是墙钟"
                f"形状也不是传输中断形状的：{sample.get('node_id') or '未知用例'} — "
                f"{sample.get('first_line') or '（无消息）'}）"
            )
            signal = SIGNAL_GATE_FAILED
        elif exit_code in contract.inconclusive_exit_codes:
            detail = (
                f"退出码 {exit_code}（机器答不了：宿主不可测或某条 lane 自称"
                f"不确定，这不是代码失败）"
            )
            signal = SIGNAL_GATE_INCONCLUSIVE
        else:
            detail = f"退出码 {exit_code}（门禁报告某条 lane 红）"
            signal = SIGNAL_GATE_FAILED
        if signal:
            evidence["signal"] = signal
        result.reasons = [
            f"[{label}] `{entry}` {detail}（用时 {duration:.0f}s）"
        ]
        tail = stderr_tail.strip() or stdout_tail.strip()
        if tail:
            result.reasons.append(f"输出尾部：{tail[-600:]}")

    if superseded:
        result.reasons.append(superseded["reason"])
    # 2026-11-10: the verdict is decided; now the evidence is made to
    # match it.
    #
    # Two situations leave the junit evidence without a meaning, and in
    # both of them the evidence must not carry a failure:
    #
    # * **the round was not decided** — the gate could not tell whether
    #   the code is broken.  There is no failure to point at, so there is
    #   no failure fingerprint to leave behind.  A fingerprint here would
    #   make the repair loop treat an undecidable round as a defect it
    #   has already seen — and would make the *next* round's early stop
    #   fire on a verdict that was never made.
    # * **this round produced no report** — the failures in the evidence
    #   (if any) are not this round's failures, so they are not
    #   failures at all as far as this verdict is concerned.  The note
    #   says so out loud, because "no failures" and "nothing was
    #   measured" must not read the same.
    #
    # The note is the whole of the annotation the plan asked for: the
    # evidence says in words that the run measured nothing, so a reader
    # does not have to guess whether the empty list means "passed" or
    # "not measured".
    #
    # It runs **before** the failure identity is computed below, so the
    # identity is read out of the evidence that was made to match the
    # verdict — an undecidable round leaves no case-level identity
    # behind, which is the whole point of the annotation.
    if result.status == STATUS_INCONCLUSIVE or not junit_fresh:
        evidence["junit_phases"] = []
        evidence["junit_failures"] = []
        evidence["failed_cases"] = []
        evidence["junit_note"] = "本轮未产出 junit"

    # 2026-11-04: the machine-written identity of this run.  It is set
    # after the verdict, because only the verdict knows whether there
    # was a failure at all — a passed gate has none.
    # 2026-11-14: the key is spelled out **literally** so the artifact
    # contract's derivation can see it (see
    # :data:`FAILURE_IDENTITY_FIELD`).
    evidence["failure_identity"] = _failure_identity(
        evidence, result.status,
    )
    result.evidence = evidence
    _write_ci_artifacts(
        artifact_dir, vp_id, evidence, round_no=round_no,
    )
    return result


# ---------------------------------------------------------------------------
# The structured verdict (``pdt-gate/v1``)
# ---------------------------------------------------------------------------
#
# A gate that only exits with a code has told the framework exactly one
# thing.  The verdict the operator reads needs three more: which stage
# went red, how many things failed, and what the first error was.  The
# exit code cannot carry them, so the gate may write them down — in the
# format the framework defines, so that the framework can read them
# without guessing what a particular project's "tiers" mean.
#
# Everything here is **best-effort by construction**: a verdict that is
# missing, unparseable or malformed must never break the run and must
# never change the verdict the exit code would have produced.  The
# structured verdict is an *addition* to the evidence, not a new way for
# a broken file to take the gate down.


def _read_gate_result(
    result_dir: Optional[Path],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read the gate's structured verdict.

    Returns ``(verdict, reason)``: the parsed verdict, or ``None`` plus
    the reason it could not be used.  Never raises — a verdict that
    cannot be read is a verdict the framework does not have, and the run
    continues on the exit code it always had.
    """
    if result_dir is None:
        return None, "no verdict directory was given to the gate"

    path = result_dir / GATE_RESULT_FILENAME
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, f"the gate wrote no verdict file ({path.name})"
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"the verdict file could not be read: {exc}"
    except Exception as exc:  # noqa: BLE001 - a verdict is not a verdict
        return None, f"the verdict file could not be read: {exc}"

    try:
        data = json.loads(raw)
    except ValueError as exc:
        return None, f"the verdict file is not valid JSON: {exc}"
    except RecursionError as exc:
        return None, f"the verdict file is nested too deeply to parse: {exc}"
    except Exception as exc:  # noqa: BLE001 - a verdict is not a verdict
        return None, f"the verdict file could not be parsed: {exc}"

    problem = _validate_gate_result(data)
    if problem:
        return None, problem

    return data, None


def _validate_gate_result(data: Any) -> Optional[str]:
    """Check that *data* is a verdict this framework can grade.

    Returns the reason it cannot be graded, or ``None`` when it can.  A
    verdict is graded only when it says what it must say: the schema it
    follows, the verdict itself, the exit code it observed, and the
    stages it ran.  Anything else is not a verdict — it is a file — and
    the framework grades the exit code instead.
    """
    if not isinstance(data, dict):
        return (
            f"the verdict must be a JSON object, got {type(data).__name__}"
        )

    schema = data.get("schema")
    if schema != GATE_RESULT_SCHEMA:
        return (
            f"the verdict must declare schema {GATE_RESULT_SCHEMA!r}, "
            f"got {schema!r}"
        )

    status = data.get("status")
    if not isinstance(status, str) or status not in GATE_RESULT_STATUSES:
        return (
            f"the verdict's status must be one of "
            f"{list(GATE_RESULT_STATUSES)}, got {status!r}"
        )

    exit_code = data.get("exit_code")
    # ``True`` is an ``int`` in Python, but it is not an exit code.
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        return (
            f"the verdict's exit_code must be an int, got "
            f"{type(exit_code).__name__}"
        )

    stages = data.get("stages")
    if not isinstance(stages, dict):
        return (
            f"the verdict's stages must be an object, got "
            f"{type(stages).__name__}"
        )
    for name, stage in stages.items():
        if not isinstance(stage, dict):
            return (
                f"the verdict's stage {name!r} must be an object, got "
                f"{type(stage).__name__}"
            )
        stage_status = stage.get("status")
        if (
            not isinstance(stage_status, str)
            or stage_status not in GATE_STAGE_STATUSES
        ):
            return (
                f"the verdict's stage {name!r} must have a status of one "
                f"of {list(GATE_STAGE_STATUSES)}, got {stage_status!r}"
            )
        errors = stage.get("errors")
        if errors is None:
            continue
        if not isinstance(errors, list) or not all(
            isinstance(item, str) for item in errors
        ):
            return (
                f"the verdict's stage {name!r} must carry a list of "
                f"strings in 'errors'"
            )

    return None


def _gate_result_verdict(
    verdict: Dict[str, Any],
    exit_code: Optional[int],
) -> Optional[Tuple[str, str, str]]:
    """Grade a gate by the verdict it wrote.

    Returns ``(status, reason, signal)``, or ``None`` when the verdict
    cannot be graded and the exit code has to decide.

    The exit code is still the **transport signal**: it says the gate
    ran and how it ended, and a verdict that disagrees with it is
    self-contradictory — and a self-contradictory verdict is not
    evidence, it is noise, so it is INCONCLUSIVE rather than a verdict
    about the code.
    """
    reported_exit_code = verdict.get("exit_code")
    if reported_exit_code != exit_code:
        return (
            STATUS_INCONCLUSIVE,
            (
                f"判决与进程对不上：报告说退出码 {reported_exit_code}，"
                f"进程实际退出码 {exit_code}（判决自相矛盾，判不了）"
            ),
            SIGNAL_GATE_INCONCLUSIVE,
        )

    status = str(verdict.get("status") or "")

    if status == "pass":
        if exit_code == 0:
            return (
                STATUS_PASSED,
                "门禁判决通过（判决 status=pass，退出码 0）",
                "",
            )
        return (
            STATUS_INCONCLUSIVE,
            (
                f"门禁判决 status=pass，但进程退出码是 {exit_code} "
                f"（判决与进程自相矛盾，判不了）"
            ),
            SIGNAL_GATE_INCONCLUSIVE,
        )

    if status == "fail":
        return (
            STATUS_FAILED,
            _gate_result_failure_reason(verdict),
            SIGNAL_GATE_FAILED,
        )

    # ``inconclusive``: the gate itself says it could not decide.
    return (
        STATUS_INCONCLUSIVE,
        (
            f"门禁判决 status=inconclusive（门禁自报没能判定，"
            f"退出码 {exit_code}；这不是代码失败）"
        ),
        SIGNAL_GATE_INCONCLUSIVE,
    )


def _gate_result_failure_reason(verdict: Dict[str, Any]) -> str:
    """Say WHICH stage went red, and what its first error was.

    "门禁报告某条 lane 红" is the sentence this feature exists to
    replace: it names no stage and no error, so the reader has to go
    and find both.  The verdict already knows them.
    """
    stages = verdict.get("stages") or {}
    failing_stage = verdict.get("failing_stage")

    stage = stages.get(failing_stage) if isinstance(failing_stage, str) else None
    if not isinstance(stage, dict):
        # The verdict names no stage (or names one it does not
        # describe) — say that, rather than inventing a stage.
        stage_text = f"失败阶段：{failing_stage}" if failing_stage else "失败阶段：未指明"
        return f"门禁判决 status=fail（{stage_text}）"

    errors = stage.get("errors") or []
    first_error = errors[0] if errors else ""
    error_text = f"；第一条错误：{first_error}" if first_error else ""
    return (
        f"门禁判决 status=fail（失败阶段：{failing_stage}；"
        f"该阶段 {len(errors)} 条错误{error_text}）"
    )


def _gate_could_not_decide(
    exit_code: Optional[int],
    summary: Dict[str, Any],
    contract: CiContract,
) -> bool:
    """Did the gate stop without saying anything about the code?

    The gate's own summary is the evidence, and it is the only evidence
    that fits: a run that could not decide says so.  Four ways it says
    it:

    * it names the phase its budget ran out in
      (``gate budget exhausted in: …``);
    * it declares itself INCONCLUSIVE (``gate: INCONCLUSIVE (exit 3)``)
      — which stands on its own even when no phase could be parsed;
    * it exits with a code the plan declared inconclusive — the codes
      come from the plan's own contract (``<plan_dir>/ci_contract.json``),
      and the framework's default is the set in
      :data:`ci_contract.FRAMEWORK_INCONCLUSIVE_EXIT_CODES`
      (``scripts/run_tests.sh`` uses 0 for a pass, 1 for a failed phase,
      3 for a run that could not decide) — so a plan that writes no
      contract still gets the historical "exit 3" rule;
    * **it says the host could not be measured**
      (``host measurability: the host cannot measure wall-clock …``).
      That is a declaration about the machine, and it stands even when
      the gate's exit code was 1 — which is exactly what a gate that
      measured the host after judging the phase used to do.

    A **declared** code stands on its own: a plan that says "7 means my
    gate could not decide" has said it, whether or not the gate printed
    a summary.  Without a contract the historical rule applies: a run
    whose summary says nothing at all is not a gate that spoke, there is
    no declaration to read, and the FAILED verdict stands.
    """
    if contract.applied and exit_code in contract.inconclusive_exit_codes:
        # The plan declared this code.  Its word is the declaration the
        # framework was missing — a gate that cannot be measured must
        # not be filed as a broken deliverable.
        return True
    if not _summary_has_content(summary):
        return False
    if str(summary.get("budget_exhausted_in") or ""):
        return True
    if exit_code in contract.inconclusive_exit_codes:
        return True
    if str(summary.get("verdict") or "").upper() == STATUS_INCONCLUSIVE:
        return True
    return summary.get("host_measurable") is False


def _summary_has_content(summary: Dict[str, Any]) -> bool:
    """Did the gate print anything the runner could read back?"""
    if not summary:
        return False
    for key, value in summary.items():
        if key == "host_measurable":
            # ``False`` is a fact, not an absence: "the host cannot be
            # measured" is precisely what the gate said, and ``False
            # == 0`` would otherwise hide it behind the empty-value
            # test below.
            if value is not None:
                return True
            continue
        if value not in (None, "", 0):
            return True
    return False


def _inconclusive_reason(
    *,
    exit_code: Optional[int],
    gate_verdict: str,
    exhausted_in: str,
    summary: Dict[str, Any],
    declared_budget: Optional[int],
    elapsed: int,
    duration: float,
) -> str:
    """Why the run is inconclusive — in words that answer questions.

    "退出码 3" is a true sentence that answers no question: not which
    phase ran out of budget, not what the gate had budgeted for itself,
    not how long it had been running.  The reason carries all three,
    because the gate's own summary carries them and a verdict that
    drops them sends the reader to dig for a summary that was there
    all along.
    """
    budget = summary.get("budget_seconds") or declared_budget
    budget_text = f"{budget}s" if budget else "未声明"
    if exhausted_in:
        return (
            f"退出码 {exit_code}：门禁在 {exhausted_in} 用尽了它自己声明的 "
            f"{budget_text} 预算（预算用尽，不是代码失败；"
            f"budget_exhausted_in={exhausted_in}，duration={duration}s，"
            f"门禁自报用时 {elapsed}s）"
        )
    verdict_text = f"门禁自报 {gate_verdict}；" if gate_verdict else ""
    host_text = ""
    if summary.get("host_measurable") is False:
        host_text = "门禁自报宿主不可测墙钟；"
    return (
        f"退出码 {exit_code}：门禁没能给出结论（{verdict_text}{host_text}"
        f"预算用尽或主机不可测量，不是代码失败；duration={duration}s，"
        f"门禁自报用时 {elapsed}s）"
    )


def _timeout_reason(
    timeout: int,
    elapsed: float,
    summary: Dict[str, Any],
    declared_budget: Optional[int],
) -> str:
    """Why the watchdog fired — in words that answer questions.

    "超时：3600s 内没有跑完" was true and useless: it did not say
    whether the gate had run out of *its own* budget (the machine was
    too slow) or had been killed from the outside (something went wrong
    between the gate and the watchdog), it did not name the phase that
    was running, and it did not say how long the gate had been running
    or what it had budgeted for itself.

    The verdict has to carry those four things, because the round-2
    artifact carried none of them.
    """
    budget = summary.get("budget_seconds") or declared_budget
    budget_text = f"{budget}s" if budget else "未声明"
    phase = summary.get("running_phase") or "未知阶段"
    elapsed_seconds = summary.get("elapsed_seconds")
    if elapsed_seconds is None:
        elapsed_seconds = int(elapsed)
    exhausted_in = summary.get("budget_exhausted_in") or ""
    if exhausted_in:
        return (
            f"超时：门禁在 {exhausted_in} 用尽了它自己声明的 {budget_text} 预算"
            f"（预算用尽，不是被外部杀掉；看门狗给的是 {timeout}s，已用 "
            f"{elapsed_seconds}s）"
        )
    return (
        f"超时：{timeout}s 内没有跑完，门禁被外部杀掉（看门狗开的枪；"
        f"已用 {elapsed_seconds}s；被杀的时候正在跑 {phase}；"
        f"门禁声明的预算是 {budget_text}）"
    )


def _write_artifact(
    artifact_dir: Optional[Path], vp_id: str, payload: Dict[str, Any],
    round_no: Optional[int] = None,
) -> None:
    """Persist the raw basis of this verdict for post-hoc investigation.

    A failed write is logged and ignored: losing the audit copy must not
    change the verdict, which has already been computed.

    ``mkstemp`` allocates ``.tmp`` *before* the write — so when
    ``json.dump`` raises (unserialisable payload, mid-write disk
    full), the half-written tempfile is on disk and we have to
    ``os.unlink`` it explicitly.  Without that, ``.tmp`` files
    accumulate under ``plans/<id>/vp_artifacts/<vp>/`` across rounds,
    invisible to ``find_orphans`` (which only knows about non-``tmp``
    files), so the residue silently grows until the next operator
    sweep.

    Two files are written, and they have different jobs:

    * ``ci_output.json`` — the **live** verdict.  Its path and its
      meaning do not change: it is the verdict of the run that just
      happened, and the next round replaces it.  It is the payload
      the caller gave, byte for byte: this writer adds no key of its
      own, so the contract fields it carries are the caller's and
      only the caller's.
    * ``ci_output.round-<n>.json`` — this round's own copy of the
      same verdict.  The artifact directory of a VP is **reused**
      across rounds, so the live verdict of one round is the only
      thing that survives it; the copy is what a later round cannot
      take away.  No copy is ever overwritten (see
      :func:`_write_round_copy`).  **This** is the file that says
      which round it belongs to (``round`` / ``round_source``): the
      round label the writer resolves lives in the copy, never in the
      live verdict.

    ``round_no`` is the round this run belongs to, told by the caller
    (the agent knows which round it is in).  Without it the round is
    read off the plan's context packs — and when neither knows, **no
    round copy is written**: the writer does not guess a number.
    """
    if artifact_dir is None:
        return
    tmp_name: Optional[str] = None
    try:
        target_dir = Path(artifact_dir) / vp_id
        target_dir.mkdir(parents=True, exist_ok=True)
        resolved_round, round_source = _resolve_round(
            round_no, artifact_dir, payload,
        )
        target = target_dir / "ci_output.json"
        fd, tmp_name = tempfile.mkstemp(dir=str(target_dir), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
        os.replace(tmp_name, target)
        tmp_name = None  # ownership transferred; do not unlink on success
        if resolved_round is not None and round_source is not None:
            # The round label lives in the **copy**, not in the live
            # verdict: the live verdict is the payload the caller gave
            # (contract fields only), and the copy is the file that
            # names the round.
            #
            # The round copy is **evidence of a round that already
            # happened**: losing it must not change the verdict, so it
            # is written on its own terms and its failure is logged.
            try:
                _write_round_copy(
                    artifact_dir,
                    vp_id,
                    payload,
                    round_no=resolved_round,
                    round_source=round_source,
                )
            except Exception as exc:  # noqa: BLE001 - the copy is best-effort
                logger.warning(
                    "[ci_runner] could not write the round copy for %s: %s",
                    vp_id, exc,
                )
    except Exception as exc:  # noqa: BLE001 - audit copy is best-effort
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        logger.warning(
            "[ci_runner] could not write artifact for %s: %s", vp_id, exc,
        )


def _resolve_round(
    round_no: Optional[int],
    artifact_dir: Optional[Path],
    payload: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """Which round is this run, and where does the number come from?

    Three sources, in this order:

    * the **caller** knows the round — it is the orchestrator, and it
      counts the rounds.  A positive integer is taken as it is, and the
      number is reported as coming from the ``parameter``.
    * the **context pack** knows the round too: the plan writes one
      pack per round (``<plan>/context/round-<n>.json``) and the
      **largest** ``n`` is the round that is running now.
    * the **payload** says which round it is — what a caller that
      already knew the round wrote into the evidence.

    ``0``, a negative number, a ``bool`` and ``None`` all mean "not
    given" — round 0 is not a round, and ``bool`` is a subclass of
    ``int``, so ``True`` would otherwise be resolved as round 1 and
    would name a file no contract describes.  When none of the three
    knows, the answer is ``(None, None)`` and no copy is written at all.

    The plan directory is derived from the artifact directory's parent
    (``<plan>/vp_artifacts`` → ``<plan>``), because that is where the
    runner's caller puts the artifact directory.
    """
    if (
        isinstance(round_no, int)
        and not isinstance(round_no, bool)
        and round_no > 0
    ):
        return round_no, ROUND_SOURCE_PARAMETER

    from_pack = _round_from_context_pack(artifact_dir)
    if from_pack is not None:
        return from_pack, ROUND_SOURCE_CONTEXT_PACK

    if payload is not None:
        claimed = payload.get("round")
        if (
            isinstance(claimed, int)
            and not isinstance(claimed, bool)
            and claimed > 0
        ):
            return claimed, ROUND_SOURCE_PAYLOAD
    return None, None


def _round_copy_name(round_no: int, target_dir: Path) -> str:
    """The name of this round's copy — a name that is free.

    The first copy of a round takes the round's own name; a further run
    in the same round takes the next free number after it.
    """
    first = ROUND_ARTIFACT_TEMPLATE.format(round_no=round_no)
    if not (target_dir / first).exists():
        return first
    sequence = 1
    while True:
        name = f"ci_output.round-{round_no}.{sequence}.json"
        if not (target_dir / name).exists():
            return name
        sequence += 1


def _round_from_context_pack(artifact_dir: Optional[Path]) -> Optional[int]:
    """The largest round number the plan's context packs name.

    ``None`` when there is no pack to ask — no artifact directory, no
    context directory, or no file in it that is a pack.  A directory that
    cannot be read is not an error here: the round is a convenience, and
    a directory that cannot be listed simply leaves the question
    unanswered.
    """
    if artifact_dir is None:
        return None
    try:
        plan_dir = Path(artifact_dir).resolve().parent
        context_dir = plan_dir / CONTEXT_PACK_DIRNAME
        if not context_dir.is_dir():
            return None
        rounds = [
            int(match.group(1))
            for match in (
                _CONTEXT_PACK_FILENAME_RE.match(entry.name)
                for entry in context_dir.iterdir()
            )
            if match is not None
        ]
    except OSError:
        return None
    return max(rounds) if rounds else None


def _write_ci_artifacts(
    artifact_dir: Optional[Path],
    vp_id: str,
    payload: Dict[str, Any],
    *,
    round_no: Optional[int] = None,
) -> None:
    """Check the payload against the contract, then write it down.

    2026-11-09: the runner wrote the artifact straight from the
    evidence dictionary it had just built, and nobody looked at that
    payload again.  So the contract for ``ci_output.json`` was written
    down three times — once by the producer, once by the consumer, once
    by the tests — and when the producer's copy drifted (``round`` /
    ``round_source``), the drift was found by the whole-repository
    gate, long after the thing that drifted had been written.

    :func:`ci_artifact.validate_ci_artifact` is the one copy of the
    contract now, and **this** is where the producer asks it.  A
    payload that breaks the contract is reported **by name** at ERROR
    level, so the log says which key is wrong rather than that
    something is.

    The report changes nothing else: no exception, no different
    verdict, and the artifact is still written.  A broken contract is a
    fact about the producer, and losing the evidence because of it would
    make the incident impossible to investigate.  ``artifact_dir=None``
    means "no audit copy wanted" — the payload is still checked,
    because the report is about the payload, not about the disk.

    The writer underneath stays a pure writer: it does not know the
    contract exists, it does not add a key and it does not drop one.

    The **round copy** is a second file, written beside the artifact:
    the evidence directory is reused across rounds, so the next round
    would overwrite this round's artifact.  The copy carries the round
    bookkeeping; the artifact does not — see :func:`_write_round_copy`.
    """
    for issue in validate_ci_artifact(payload):
        logger.error("[ci_artifact] %s", issue)
    _write_artifact(artifact_dir, vp_id, payload, round_no=round_no)


def _round_copy_says_the_same(
    target: Path, copy_payload: Dict[str, Any],
) -> bool:
    """Whether the copy that is already there says what this run says.

    Two runs in one round are two runs — but they are not two **facts**.
    When the second run's evidence is the same as the copy that is
    already on disk, that copy already says it: writing a second file
    would say the same thing twice, and a reader looking for "the copy
    of round 2" would have to guess which of the two is the one.

    A copy that cannot be read is **not** "the same": the safe reading
    of a file nobody can parse is that it says something we cannot see,
    so the new evidence gets a file of its own.
    """
    try:
        existing = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return existing == copy_payload


def _write_round_copy(
    artifact_dir: Optional[Path],
    vp_id: str,
    payload: Dict[str, Any],
    *,
    round_no: int,
    round_source: str,
) -> None:
    """Write this round's copy of the artifact, beside the artifact.

    Why a copy at all: the evidence directory of a VP is **reused
    across rounds**, so ``ci_output.json`` of round 2 overwrites the one
    of round 1 — and the round-1 evidence is exactly what a reader needs
    when the rounds disagree.  So each round also writes
    ``ci_output.round-<n>.json``.

    The copy carries two bookkeeping keys on top of the evidence —
    ``round`` (which round it is) and ``round_source`` (where the number
    came from).  They are **not** part of the artifact the runner
    writes, so the copy is checked with ``allow_round_fields=True``.

    **No copy is ever overwritten.**  A copy that is already there is
    evidence of an earlier run, so it is kept exactly as it is.  What
    this run writes beside it depends on what it has to say: a run
    whose evidence is **the same** as the copy that is there has
    nothing new to say, so it writes no second file at all — two files
    saying the same thing is one file too many.  A run whose evidence
    **differs** writes its own copy under the next free name
    (``ci_output.round-<n>.1.json``), so both runs stay on disk.  The
    runner says at WARNING level that the earlier copy was kept,
    because a reader who wonders why the file did not change has to be
    able to find the answer.

    The copy is written with a **hard link**, not a replace: a link
    refuses to land on a name that is already taken, so a copy from an
    earlier round cannot be clobbered even if another process claims
    the name in between.

    A copy that cannot be written changes **nothing** about the verdict:
    the verdict was decided before this ran, and it is not about the
    disk.  The temp file is removed either way — a ``.tmp`` left behind
    is invisible to the orphan sweep and grows silently across rounds.
    """
    if artifact_dir is None:
        return

    copy_payload = {**payload, "round": round_no, "round_source": round_source}
    for issue in validate_ci_artifact(copy_payload, allow_round_fields=True):
        logger.error("[ci_artifact] %s", issue)

    tmp_name: Optional[str] = None
    try:
        target_dir = Path(artifact_dir) / vp_id
        target_dir.mkdir(parents=True, exist_ok=True)
        first = ROUND_ARTIFACT_TEMPLATE.format(round_no=round_no)
        target = target_dir / first
        if target.exists():
            # The copy of this round is already there.  It is evidence of
            # an earlier run of this round, so it is kept exactly as it
            # is — and the runner says so, because a reader who wonders
            # why the file did not change has to be able to find the
            # answer.
            logger.warning(
                "[ci_runner] round copy %s already exists; keeping it", target,
            )
            if _round_copy_says_the_same(target, copy_payload):
                # This run says what the copy that is there already
                # says: a second file would only say it twice.
                return
            # This run says something the copy that is there does not.
            # The earlier copy is evidence and is never touched; this
            # one is written beside it.
            target = target_dir / _round_copy_name(round_no, target_dir)
        fd, tmp_name = tempfile.mkstemp(dir=str(target_dir), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(copy_payload, handle, indent=2, ensure_ascii=False)
        try:
            os.link(tmp_name, target)
        except FileExistsError:
            logger.warning(
                "[ci_runner] round copy %s already exists; keeping it", target,
            )
    except Exception as exc:  # noqa: BLE001 - the copy is best-effort
        logger.warning(
            "[ci_runner] could not write round copy for %s: %s", vp_id, exc,
        )
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
