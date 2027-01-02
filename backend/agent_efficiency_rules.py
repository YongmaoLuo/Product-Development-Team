"""LLM 子 agent 的「效率要求」：全仓唯一文案 + 唯一组装点。

为什么是**一个模块**
------------------
每个子 agent 的 system prompt 散落在十几个模块里（验证子代理、计划/执行/精修
三段提示词、修复生成、合并审计、预检评审、访谈器……）。如果「效率要求」在每个
地方各写一遍，它就会以 N 份互相漂移的副本存在：改了一处，忘了另一处，模型看到
的规则就不一致 —— 而模型看到不一致的规则时，行为也是不一致的。

所以这里只放两样东西：

* :data:`EFFICIENCY_REQUIREMENTS` —— **唯一**一份文案；
* :func:`apply` —— **唯一**一个组装点。

各 assembly 点只调 :func:`apply`，自己不写文案。

这个模块是**叶子模块**
--------------------
它不 import 仓里任何其它模块（只用标准库），所以任何模块都能在模块作用域里
import 它 —— 包括那些明确要求"不许拖进重依赖"的模块（例如 ``backend/prompts.py``）。
它也不碰文件系统、网络与环境：只有两个常量和两个纯函数。

幂等
----
:func:`apply` 追加一次之后再调一次，结果不变（:func:`apply` 里用标题行做存在性
判定）。这样"组装点被调用两遍"不会让规则在提示里出现两份。

入库的共享声明
--------------
同一份要求另有一份**文档**形态：英文原文 ``docs/development/agent-shared-rules.md``，
中文版 ``docs/development/agent-shared-rules.zh.md``。英文那份由
:mod:`backend.pdt_requirements` 当作"repo 共享层"读进来（最低优先级），是给人和
部署者看、可直接编辑的**声明**；本模块是代码侧的**保证** —— 即使部署根目录不是
本仓、共享声明文件不在，规则仍然出现在每一个子 agent 的 system 提示里。
中文版与代码侧文案**逐字一致**，由一条测试钉住（``tests/unit/test_agent_efficiency_rules.py``），
不会悄悄漂移。
"""

from __future__ import annotations


#: 「效率要求」的唯一文案。全仓只有这一处定义它。
#:
#: 措辞改动只改这里一处：所有 assembly 点都会跟着变。
EFFICIENCY_REQUIREMENTS = """## 效率要求

用最少时间 + 最少 token 给出最精准的结果。

1. **确定性检查优先**：能用命令/脚本确定性验证的（pytest、grep、git、编译器、静态门禁），先跑确定性检查，而不是花 token 通读或猜测。
2. **不做无关通读/全量测试**：只读与当前判据/任务相关的文件与代码；只跑与当前判据/任务相关的测试或门禁，不跑全量套件。
3. **精准优先于省**：省 token 不得以漏判为代价——判据需要的证据一条不少；不确定的地方去验证，不要臆断。
4. **少说废话**：输出直接给判定与证据（file:line / 命令原文 / 输出），不复述提示词、不铺垫。"""


#: 幂等判定用的标记 —— 文案的第一行标题。
#:
#: 用标题行而不是整段文案做判定：调用方可能只带了标题（比如从别处搬过来的
#: 片段），用整段比对会判成"没带过"而叠加第二份。
_MARKER = "## 效率要求"


def apply(system_prompt: str | None) -> str | None:
    """把「效率要求」追加到 system prompt 末尾。

    * 空提示（``None`` / ``""``）**原样返回** —— 没有提示就没有地方可挂这条
      要求，本函数不去凭空造一个 system 提示出来；
    * 已经带过这条要求（标题行在提示里）→ **原样返回**，不叠加第二份；
    * 其余情况 → ``原提示 + 空行 + 效率要求``。规则落在**末尾**，因为模型
      对它最后读到的指令权重更高（与 ``backend/llm_prompts.py`` 里 JSON 输出
      契约放在末尾是同一条理由）。

    Args:
        system_prompt: 原始 system 提示；可以是 ``None``。

    Returns:
        带上了「效率要求」的 system 提示；空提示原样返回。
    """
    if not system_prompt:
        return system_prompt
    if _MARKER in system_prompt:
        return system_prompt
    return system_prompt.rstrip("\n") + "\n\n" + EFFICIENCY_REQUIREMENTS
