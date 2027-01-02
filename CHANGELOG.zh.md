# 变更日志

本项目所有值得注意的变更，都记录在这里。

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

[English](CHANGELOG.md)

## [Unreleased]

### 新增

- **一份「这个验证计划已经知道的测试结果」的账本
  （`backend/verification_test_outcome_ledger.py`、
  `backend/pdt_test_outcome_plugin.py`）。**
  一个验证计划会把同一批测试跑不止一次：一条验证点查一个切片，另一条查整个
  模块，而「整个模块」里含着那个切片。每一次重跑都在为已经绿过的用例再付一次
  时间。
  **账本记下来，下一次直接复用。** 它住在计划目录下
  （`<plan>/verification_test_outcomes/`）—— 绝不写进被测树：被测树正是被测量
  的对象。一份只追加的 JSONL；每条记录点名 node、它在哪棵树上通过、结论和
  时刻。读写它的 pytest 插件也复制进同一个计划目录，靠 `PYTHONPATH` 找到 ——
  **被测树里什么都没装**，命令原文也不改写：留下来的用例，正是那些还没跑过的
  用例。
  **树是键的一部分。** 一条记录只对它当时那棵树有效：键 = HEAD commit +
  一切没提交的东西的摘要（status、对 HEAD 的 diff、每个未跟踪文件的内容）。
  新 commit、改了文件、新增未跟踪文件 —— 三者都换掉键，键不同就不复用。
  读不出键的树（不是 git 检出、还没有 commit、git 失败）根本没有键，这种树上
  一次都不复用。
  **只有 `call` 阶段的通过才算通过。** setup 失败、被跳过、teardown 失败的
  用例都不算通过；一次失败或跳过会把之前的通过作废。带 `time_sensitive`、
  `perf`、`observational`、`needs_real_process`、`real_model` 标记的用例一律
  不记不复用：它们的结论说的是跑它的那台主机，不是这棵树。
  **只在本机。** 本机跑 pytest 的地方只有两处 —— 验证子代理自己的 shell，
  和本地 runner 起的门禁 —— 也就只有这两处拿到账本的变量。远端门禁
  （`scripts/ci_gate.sh` → `scripts/ci_gha.sh`）原样未动：它推云端跑，云端
  没有本地 pytest 进程，也没有账本可读。

||||||| 3ccf7c87
- **执行期审计里确定性的那一半，写成了规则
  （`backend/execution_audit_gates.py`）。**
  执行期审计链里起模型的步骤只有两个 —— 内联 spec/code 审查与二次对抗式复审 ——
  而**这两个都是设计上的 fail-open**：网络错、空回复、verdict 解析不出来，任务都照放。
  但这两个步骤真正拦下来的，是一类形状很窄、重复率很高的缺陷，而这一类没有一个需要
  模型来看。
  **现在有九条规则把这一类写成了代码。** 变更集这一侧：改动的 `.py` 文件必须能解析，
  改动的测试文件还必须能被收集；改动的测试文件相对本次 attempt 的基线不得少了测试
  函数；改动的源码文件不得多出 unified-diff 标记；改动的二进制产物必须保住魔数，也
  不得塌缩成文本桩；答复里声称的 commit sha 必须真的在仓库里。答复这一侧：没有可运行
  `test_command` 的任务（以及 report 任务）的答复必须带上终端输出；答复必须指向一个
  真实存在的文件或 `path:line`；答复不得把验证推回给用户；声称的 commit 必须存在。
  **规则在问模型之前先跑，而且 fail-open。** 判不了的规则 —— 没有 git、没有基线、
  超时、文件读不到 —— 什么都不说就放行；只有确实命中的规则才拦。拦下的任务回到
  `pending`、不提交，处置方式与内联审查被拦时完全一致；事件是
  `mechanical_audit_gate_blocked`，带上命中的规则、理由与涉及的路径。
||||||| 37d7de7f
- **任务的中间成果留到「跑出来证明它没价值」为止
  （`backend/agent.py`、`backend/task_workspace.py`）。**
  PR #431 只给了执行器**一条**在制品（WIP）通路：硬超时把 attempt 的私有副本提交成
  WIP，同一个任务的下一个 attempt 接着那份副本干。别的出口全都把副本扔了 —— 而其中
  恰恰有一条是「测试失败、但后面还有一次 attempt」，那正是这份成果最值钱的时候。
  **判据现在是 owner 那一条。** 只要没被证明无效、没价值，中间成果就留着。测试失败
  且后面还有 attempt → 留着；测试失败且**没有**下一次机会 → 丢弃（下一步是
  generate repair task，一份被自己的测试判死的答案，它的上下文对谁都没价值）。
  配额等待耗尽、中途崩溃、超时、API 错误、inline review 拦截 —— 这些**什么都没证明**，
  它们说的是 attempt 被**打断**，不是成果错了 —— 这些副本提交成 WIP 并留下。
  **被续用的副本仍然可被续用。** 老代码在续用副本时把 `resumable` 清掉，于是
  一份副本只能被续用**一次**：那个「续上了但没产出新东西」的 attempt 自己没有 commit
  可以重新立起这个标记，于是下一个 attempt 又从项目的 HEAD 重来，第一个 attempt 的
  一小时白干。重试链是一条链。
  **计划侧的 sidecar 记着副本在哪，重启后找得到。** 认识副本的那个句柄活在进程里，
  而进程正是 stop 或崩溃带走的东西。sidecar ——
  `<plan>/.pdt-workspaces.json`，放在计划自己的运行时状态旁边，**绝不写进计划的
  数据库** —— 记着副本的路径、它从哪个 commit 起、是哪一次 attempt 做的，于是下一个
  进程能**认领**它（`task_workspace_reclaimed`），而不是把它丢在盘上从头再来。
  这条记录在副本**建出来时**就写，所以进程在 attempt 中途被杀，盘上仍然留着一个指向
  它那份成果的指针。
  **被拆出来的子任务继承父任务的副本。** refiner 把任务拆开时，第一个被派发的子任务
  在父任务留下的那份副本里接着干 —— 同一个目录、同一条基线 —— 并且被告知父任务最后
  说了什么。这条记录是**搬**给子任务的，不是复制：两个任务在同一个目录里干活，就是
  两个 attempt 往同一棵树里写。
  **清理跟着判据走。** 成果已经落地的副本是垃圾，删掉；跑下来没能证伪的副本提交、
  记录、留下；计划侧的 sidecar 会被扫一遍，回收那些再也不会跑的任务留下的副本。
||||||| 7fa24825
- **固定规则先行，模型只接固定代码判不了的那部分 —— 命令审计与合并审计两处。**
  依据是 2027-01-02 定下的那条：「写死固定的东西应该能解决 80% 甚至 90% 的问题
  ……最后再用 Agent 去做固定代码解决不了的审计问题」。两个审计步骤现在都先跑一层
  **确定性层**，只把剩下的交给模型。LLM 通道**原样保留**当兜底；而且**每一条新规则
  出错都静默回落** —— 一条规则出错绝不能变成新的阻断源。

  **P1-1 —— 命令审计（`backend/verification_agent.py`）。**
  两种形态现在由代码在语义审计之前判掉：*`exit_status_always_zero`* ——
  命令的退出码恒为 0（链尾落在 `|| echo` / `|| true` 这类恒成功的程序上），
  它永远报不出失败；*`scan_target_missing`* —— `grep` 扫的是树里不存在的
  路径，等于什么都没扫。现场就是 VP-017 的 `grep … frontend/ || echo CLEAN`：
  目录不存在，`||` 又把退出码吞掉了。命中的走**已有**的 `command_guard` 落法，
  **不进 LLM**。`bash -c "…"` 的外壳会先被剥掉 —— 外壳的退出码就是脚本的。

  **P1-2 —— 合并审计（`backend/merge_audit.py`、
  `backend/verification_agent.py`）。**
  三方比对本来就算出了每个文件的四个 blob，现在这四个 blob **也能判**它们判得了
  的那些文件：*`dropped_to_base`*（结果与 base **逐字节相同**，而两侧之一改了它
  —— 那一侧的改动一个字节都不在）与 *`dropped_by_deletion`*（路径在树上没了，
  而两侧都留着它）是 **fail**；*`explained_by_merge`*（结果**恰好**等于
  `git merge-file` 从两侧合出来的内容 —— 两边的改动都在，没有第三份内容）是
  **pass**。模型只被问**三个 blob 解释不了**的那些路径，它的裁决与固定判定合进
  **同一个结构**。记录里带上来源（`verdict_source`、`mechanical_findings`），
  轮次日志多一条 `merge_audit_agent_skipped_mechanical` 事件 —— 一次没花模型时间
  的合并，不能看起来像花过的。**判定方向没有变**：证明了的失败，正是模型本来
  就会判的失败；判不出来的审计照样阻断。

- **失败分诊只把 tier A 判不出来的失败交给模型（P1-3）。**
  读它的那一层是 `backend/verification/failure_triage.py`，判官是
  `backend/verification/triage_agent.py`。
  tier A 多了一批**纯规则**（只读已记录的失败文本）：provider 自己的配额 / 计费
  文案（402 / `insufficient_quota` / `exceeded your current quota`）、**自己报出
  名字**的超时（`deadline exceeded`、`ETIMEDOUT`、`timed out after 3600s`）、
  机器自己的话（`No space left on device`、外壳的 `<tool>: command not found`
  且那个 tool **不是路径**）、什么都没收集到的检查，以及框架自己的「越界」文案。
  规则判不出来时，判官才去问模型。这批「决定性规则」**另立一张表**是有道理的：
  通用文本表判的是**词**（`timeout` / `429` / `invalid json`），而一段**测试输出**
  里到处都是这些词 —— 一个叫 `test_timeout` 的用例、一条断言 `invalid json` 的
  测试。决定性规则必须**锚在环境自己写的那一行上**，测试自己的话永远不会被读成
  这次失败的性质。`criterion_defect` **故意**仍然交给模型：那份让回路继续走下去
  的替换判据，只有模型提得出来。
||||||| 461dcfad
- **一条把存量 `code_review` 判据改写成 `repo_check` 判据的转换通道
  （`backend/verification_mechanical_conversion.py`），外加一份对存量计划只读的
  dry-run 报告（`scripts/verification_mechanical_conversion_report.py`）。**
  `repo_check`（2027-01-01）把机械可判的判据写成**声明式检查**，由框架自己跑 ——
  没有 LLM，判定是 (树, 声明) 的纯函数。但它一条都没碰到**盘上已有的计划**：落地后
  48h 内，144 份存量计划里 `repo_check` 仍然是 **0** 条；窗内跑过验证轮的那 8 个
  计划，Phase-1 生成次数是 **0**（244 次入口全是 `Reusing on-disk plan`）——
  生成侧那条提示词够不到一份已经存在的计划。仓库自己的尺子量得出这个缺口：存量
  **2523** 条 `code_review` 里，**251** 条是「机械可判却写成散文」（全方法口径
  255 条违规：`code_review` 251、`e2e` 3、`ui_validation` 1）。
  **转换器读这句散文，写出声明 —— 或者拒绝。** `convert_vp_to_repo_check()` 在
  判据的断言能被完整抽出来时返回一条 `repo_check`，抽不出来时返回 `None`：抽不出
  那一行该包含什么的锚点、不知道属于哪个文件的摘要、少于三个 revision 的合并
  判据。它宁可拒绝也不猜 —— 一条断言错了的检查会给一棵没问题的树判 FAILED，
  比没有检查更坏。
  **它也拒绝丢掉半条判据。** 尺子命中的每个机械词族都必须有对应的 check；哪个族
  没有对应的 check，就意味着转过去之后那部分**从此没人查**，而判定照样是 PASSED。
  这条规则也正是 dry-run 量出来的东西：251 条被判违规的判据里，**1** 条整条转得
  过去，**84** 条只被「合并保留」这一族挡住（它机器可判的那一面要
  `base` / `ours` / `theirs` 三个 sha，散文里基本写不齐），**82** 条的机械那半
  是仓库**已经有的**混合判据通道（`code_review` 判据上的 `mechanical_checks`，
  子 agent 起来之前先跑）能接手的。

- **一份共享的 `pkill` / `killall` 守卫，装到每一个能跑 Bash 的 agent 面上
  （`backend/coding_tool_hooks/shell_guard.py`、`backend/shell_guard.py`）。**
  `pkill` 与 `killall` 是**按模式 / 按名字**选进程的：它们不问这个进程是谁起的，
  于是宿主上每个命中的进程都收到信号。最锋利的那一处是**结尾多出来的那个开关** ——
  `pkill` 接的是**若干个** pattern，所以 `pkill -f "<pattern>" -f` 里第二个 `-f`
  会被读成**第二个 pattern**，而 pattern `-f` 匹配的是所有命令行里含 "-f" 的东西
  —— 浏览器 helper、媒体工具，以及机器上别的每一个 CLI worker。
  **现在这条规则只有一份。** `backend/coding_tool_hooks/shell_guard.py` 装着唯一的
  拒绝逻辑：一个只依赖标准库的脚本，从 stdin 读钩子 payload，把 `pkill` /
  `killall` 当**词**匹配，命中就在 stderr 写一句可读的理由并 **exit 2**，不命中
  **exit 0**。`backend/shell_guard.py` 是唯一说明「这个脚本在哪、用什么命令跑」
  的地方。
  **四个面都指向它。** 执行子代理（`backend/agent.py`）—— 它原来**根本没有**
  守卫：那两个钩子脚本只记录子代理干了什么，不拒绝任何东西。验证子代理
  （`backend/verification_subagent.py`）—— 它内联的那份规则没有了，行为不变。
  coding tool 的交互会话（`backend/coding_tool.py`）：planner、refiner 与各类
  生成器，原来只有 `Edit|Write` 守卫，没有 `Bash` 守卫。还有用户级的
  `~/.claude/settings.json`，覆盖那些跑在本仓库之外的 Claude Code 会话。
  **执行子代理的钩子现在在任何目录下都找得到。** 那两个脚本原来用的是**相对**
  路径，而这个子代理的工作目录是任务自己的私有工作区 —— 于是路径落到一个里面
  没有 `backend/` 的目录上，钩子以 exit 127 死掉；而 Claude Code 把 exit 127
  报成**非阻断**错误：子代理接着跑，只是身上一个钩子都没有，而且没有任何东西
  会说出来。现在两个脚本都由绝对路径指名，从模块自己所在的目录解析，守卫在那个
  工作区里也照样拒绝 `pkill`。
  拒绝理由会说明该怎么做：先找出 PID，再 `kill <pid>`。

- **每个 LLM 子 agent 的 system 提示现在都带着同一份「效率要求」，仓库还能在
  它之上声明自己的规矩（`backend/agent_efficiency_rules.py`、
  `backend/pdt_requirements.py`、`docs/development/agent-shared-rules.md`）。**
  这些规矩原来是一份一份抄进各个子 agent 的 system 提示的：验证子代理
  （`backend/verification_subagent.py`）、计划翻译器
  （`backend/verification_plan_translator.py`）、拆分规划器
  （`backend/verification_split_llm.py`）、PRD / 架构 / 测试设计三个生成器、
  修复生成器、合并审计、预检评审、访谈器，以及 coding tool 的
  planner / executor / refiner 三段提示。抄 N 份就会漂：改了一处，别的十几处
  还写着另一套，而模型读到两套规矩时，行为就是两套。
  **现在文案只有一份，组装也只有一个地方。**
  `backend/agent_efficiency_rules.py` 装着唯一一份文案
  （`EFFICIENCY_REQUIREMENTS`）与唯一一处组装点（`apply`）；十四个模块只调
  组装点，自己不写文案 —— 一共 25 处调用点。这条要求追加在 system 提示的
  **末尾**：模型最后读到的指令权重更高（与 `backend/llm_prompts.py` 里 JSON
  输出契约放在末尾同一条理由），而且组装是幂等的 —— 已经带着这个标题的提示
  原样返回，组装两遍不会让规矩出现两份。空提示仍然是空提示：这条要求没有地方
  挂，组装点不会凭空造一个 system 提示来装它。
  **仓库现在也能声明自己的规矩，而且它排在梯子的最下面。**
  `backend/pdt_requirements.py` 多出第四层文件 —— **repo 共享层**：入库的
  `docs/development/agent-shared-rules.md`，从部署根目录读出来，注入在
  **system 提示的最前面** —— 与部署那三层同一个位置，只是在这一块里排在它们
  前面。层级顺序现在是

      框架默认 < repo 共享层 < 部署 PDT.md < PDT.<stage>.md < PDT.<scene>.md

  共享层是**最低**优先级：它写的是所有子 agent 都适用的通则，而部署那三层
  可以针对这台部署覆盖它。**文件缺失就是逐字节 no-op** —— 这一层直接不存在，
  注入退回只有部署三层。那份声明与代码里的常量不会漂：
  `backend/tests/unit/test_agent_efficiency_rules.py` 把两份文案钉在一起。

- **报告自报复用率
  （`backend/verification_reuse_preflight.py`、
  `backend/verification_persistence.py`、`backend/verification_report_md.py`）。**
  复用预检在每轮开工时判一次：这一轮复用上一轮的哪些结论、哪些重跑、为什么。判定的
  结果落在账本（`plan_verification.progress_state["reuse"]`）与轮次日志里 —— 但
  **报告自己一个字都不说**，于是「复用有没有生效」从纸上看不出来：一条都没复用的那一轮，
  与全都复用的那一轮，长得一模一样。
  **现在每份报告都带一个顶层 `reuse_preflight` 块** —— 这一轮自己的计数、复用率
  （`reused / (total - already_concluded)`，三位小数）、前五条理由，以及一个「复用率低于
  一半」的 `low_reuse` 标志。派生的 Markdown 视图多一节「复用预检」，同样的数，复用率低
  时**明说**。
  **一个字都不编。** 这一块就是账本那份判定，原样抄过来：计数照抄，复用率的分母为 0 时
  是 `null`，这一轮没有判定就**不带这一块** —— 编出来的 0 会被读成「这一轮一条都没复用」，
  而真相是「不知道」。属于**别的**一轮的判定也不是这一轮的，不报。
  复用的**语义**一个字都没改：判定还是执行器做的，这里只把**已经判好的**结果抄进报告。

- **两个卡片窗口都显示另一半的状态
  （`backend/notifications/cards.py`、`backend/notifications/feishu_notifier.py`）。**
  验证窗口带着执行侧 —— 任务进度条、最近完成的任务、失败的任务 —— 而执行窗口关于上一
  验证轮一个字都没有，于是每个窗口都只讲了一半。
  **执行窗口现在带着上一轮验证的结论**，折在一个「🔍 上一次验证」面板里：验证点的进度、
  最近判过的 / 失败的 / 跳过的验证点，以及复用判据。只在实时的那些块留在验证窗口，而
  历史那一块永远不说"有一轮在跑" —— 它是历史。

- **生成器起草之前先扫一遍整类问题
  （`backend/prompts.py`、`backend/prd_generator.py`、
  `backend/arch_generator.py`、`backend/test_design_generator.py`、
  `backend/tasks_generator.py`、`backend/repair_generator.py`、
  `backend/prd_refiner.py`）。**
  一个问题就是一类问题：只修了被报上来的那一个实例，这一类问题的其余部分还留在产品里。
  **提示词现在要求先做整类扫描再起草** —— 计划必须说清整一类是什么、这一遍扫覆盖了什
  么，而不只是说一个实例长什么样。
  每个会起草东西的生成器都带着同一条规矩 —— PRD、架构、测试设计、任务、修复任务和
  refiner —— 因为一条只有部分生成器有、邻居没有的规矩，会在下一次改动里回来。
  **扫描守着自己所在的那个 scope。** 一个任务的声明必须带上这一类问题落在该任务自己
  scope 内的全部出现点，出现点的清单要逐条点名；落在 scope 外的出现点写进 description
  并注明为什么在范围外，而且不许静默省略。一次不认 scope 的扫描会去改这个任务不许碰的
  文件；一次把范围外出现点丢掉的扫描，正好把"修了一处、其余同类没动"这件事重新引入。
  refiner 在重写一个决策点时保留并更新它已经拿着的那份出现点清单。
- **范围是一份文件清单，目录范围被展开成文件清单
  （`backend/verification_round_scope.py`、`backend/verification_executor.py`、
  `backend/verification_agent.py`、`backend/verification_plan_delta.py`）。**
  `covers_paths` 从来只接受具体文件（2026-12-28），但**存着的**计划里大量写的是
  目录 —— 现场一次有 53 条验证点里 44 条（2027-01-01）。读侧把目录当成
  「没有可用的范围」（`covers_missing:not_a_file`）并拒绝复用，于是那一轮把一切
  重跑了一遍：52 条重跑、1 条复用。
  现在目录范围被**展开成它下面的文件**，展开只有**一个地方**
  （`backend/verification_round_scope.py` 的 `expand_covers_to_files`）—— 于是读侧的
  范围也只有一种形状（文件清单）。展开是有上限的（一个目录超过 500 个文件就
  **不**展开：一份只覆盖了一部分、却看起来齐全的范围比没有范围更坏），并跳过
  构建产物与依赖目录。
  **生成侧仍然拒收目录** —— 新计划必须逐条写文件
  （`verification_agent._authored_covers_paths`）；展开是给**已经在盘上**的计划用的。

- **`repo_check`：判据由框架自己跑、判定里没有 LLM 的验证方法
  （`backend/verification_repo_check_runner.py`、
  `backend/verification_subagent.py`、`backend/verification_agent.py`、
  `backend/prompts.py`、`backend/verification_mechanical_criteria.py`）。**
  有一整类验证点问的是 git 与文件系统答得了的问题：「树里还留着冲突标记吗」
  「合并还留着两侧吗」「这个文件的哈希还等于钉住的值吗」「锚点还在那一行吗」
  「台账里两侧的条目都还在吗」。以前这些问题一律起一个完整的 Claude Code
  子 agent，采信它的自报。
  **这份自报的代价（2027-01-01，read-efficiency 计划，17:23–18:26）：** 37 条 `code_review` 并发，12 条撞 3600 秒墙钟上限被杀；
  其中一条用了 295 轮 / 70.4 万 output token / 137 次 Bash 调用，只为确认一个
  文件里没有 `<<<<<<<`。
  **判据现在写成声明式数据，由框架跑**，与 `api_test` 拿声明的请求去核声明的
  断言同构：verdict 是 (树, 声明的检查) 的纯函数，跨轮可复跑。支持五种检查：
  `no_conflict_markers`、`merge_keeps_both_sides`、`sha256_pin_equals`、
  `line_anchor_exists`、`ledger_union`。每一种判不了的（文件不存在、commit
  未知、树不是仓库）产出的是**FAILED**，并说清判不了的是什么 —— 绝不产出
  PASSED。
  **生成侧教这套词表，并对着它核对。** 计划提示词点名这个方法、这五种检查及
  各自的字段；一条 merge-preservation 判据若被留成散文（正文命中两个以上
  机械词族）而既没有 `repo_check` 也没有 `mechanical_checks`，护栏会把它报出来、
  喂回生成方（每一次重生成都带着它），重试额度用尽后作为 `mechanical_criteria_gap`
  标注在计划上。**标注，不阻断** —— 那条判据仍然跑得起来（`code_review` 答得了，
  只是贵），阻断计划等于把「一轮很慢」换成「一轮失败」；这与 `ci_entry` 形态护栏
  同一条规矩。标注买到的是：一份慢轮次说得清**为什么**慢。
  **混合判据先跑机械那半。** 带着 `mechanical_checks` 的验证点，那一半由框架在
  开会话**之前**跑：不过就直接判 FAILED（理由是机器写的，模型一次都没被问）；
  过了就把结果交给子 agent，它只判剩下模糊的那半。

- **base 合并类 repair 任务改回在项目目录里跑，合并提交因此活了下来
  （`backend/agent.py`、`backend/base_drift.py`）。**
  base 合并任务的交付物不是一批改过的文件，而是一个**合并提交** —— 有两个父提交、
  第二个是 base 的那种提交 —— 这一轮的探针问的是 base 是不是 HEAD 的**祖先**
  （`git merge-base --is-ancestor <base> HEAD`）。每个 attempt 各自一份的项目树私有
  副本承载不了这件事：副本的改动集是以 patch 的形式落回项目树的，而 patch 落到项目
  树上只会产生一个普通的单父提交 —— 探针要问的那条祖先关系就这么没了。探针于是永远
  不绿，这一轮又生成一条同标题的修复任务，运行撞上重复失败保护，计划被判失败
  （生产现场：base 合并落成 `ff1f898d` —— 一个单父提交，祖先核验为 false）。
  **base 合并任务现在在项目目录里跑**，它自己的 `git merge --no-ff` 会产出真正的双亲
  合并提交 —— 和每-attempt 副本出现之前一样。任务靠描述里本来就有的那行标记
  （`任务类型: base 合并`）认出来，跳过副本这件事也会明说
  （`task_workspace_skipped_base_merge`）。其它任务照旧用私有副本。

- **任务自己命令会产出的东西没被声明覆盖 —— 任务清单在生成期就被拒
  （`backend/task_declared_coverage.py`、`backend/tasks_generator.py`）。**
  任务的 `test_command` 不只是「怎么验」，它同时说明了任务**会写什么**：
  一条跑 render / build / export 的命令会重写它产出的那些文件；一条点名了
  checkout 里现在还没有的路径的命令，是在要求那个路径被写出来。执行器拿
  每次写入跟 `files_to_modify` 对账 —— 所以「声明了 5 个文件、命令却产出 11 个」
  的任务，执行期一定会被判 `undeclared_write` 并回滚，而这个发现来得太晚：
  活已经干完了（2026-12-30：某任务的命令重跑了一条流水线，把 3 张渲染 PNG
  写进了一个声明里从未提到的目录）。
  **提示词现在写清了声明必须带上什么** —— 命令产出的产物，或者产物所在的目录
  （带尾斜杠声明，`dir/`）；**新的机械校验负责盯这条**：命令里点名的、checkout
  里现在还没有的路径，都必须被该任务自己的 `files_to_modify` 覆盖，用的正是
  执行器那套覆盖规则（单文件声明，或覆盖整棵子树的目录声明）。有缺口就以
  `error_type="declared_coverage_gap"` 让整轮生成失败 —— 两条通道（生成通道与
  fast lane）都把它变成 422。
  这条规则刻意保持安静：磁盘上已经有的路径是**输入**，从不报；不是项目内相对路径的
  token（flag、URL、绝对路径、变量、`python -c` 的程序正文）根本不算候选；
  通配符按它点名的那个目录来判。

- **卡片现在带折叠箭头，而且整张卡片可以折叠
  （`backend/notifications/cards.py`）。**
  折叠起来的板块本来没有箭头，于是卡片看上去就是一行字：上面没有任何
  东西说明标题可以展开 —— 而没人发现的折叠等于没有折叠。现在每个面板的
  header 都带上飞书官方 Card JSON 2.0 示例用的那个图标
  （`down-small-ccm_outlined`），配上 `icon_position: "right"` 与
  `icon_expanded_angle: -180`；面板还画出可见边框
  （`{"color": "grey", "corner_radius": "5px"}`），让人知道标题后面
  藏着东西。
  **卡片本身现在可以折叠。** `body.elements` 里只剩**一个**元素 ——
  一个 `expanded: false` 的 `collapsible_panel`，它的 header 就是状态行
  （「📍 当前状态：…」）。进度条、各个明细面板和页脚都放进它里面，点开
  一步可达；状态行本身就是那个 header，所以它在卡片上只出现一次，也是
  折叠状态下不点就能看到的那一行。没有状态行的卡片（还没写过相位行的
  计划）照样折叠，用一个固定标题，并且不丢任何元素。
  内层板块保留自己的折叠：每一个仍然是它自己的 `collapsible_panel`，
  只是往里嵌了一层 —— 飞书允许容器嵌套五层，卡片用的是两层。卡片的文字
  没有变：每一段文字仍然按阅读顺序在卡片上出现一次，所以不会折叠的
  Telegram 镜像仍然看得到全部内容。

- **框架地图不再允许引用产品根本不会跑的模块
  （`scripts/generate_framework_map.py`、
  `docs/framework-map/annotations.json`）。**
  地图的 `ver-round` 节点把一轮验证讲成「first_pass + 至多一次
  recheck」，并指向 `backend/verification_orchestrator.py` —— 那个模块
  还在盘上、那一行还在、可是已经没有任何东西 import 它了。那个指针
  **是有效的**，所以生成器做的每一项检查都通过了；地图讲的是一个根本
  不存在的程序。
  **一条引用从此要过两关。** `citation` 仍然证明文件、行号与 anchor
  三者仍然对得上 —— 那是「漂移」这一关。第二关是独立的
  （`check_annotation_reachability`）：用 `ast` 读 `backend/` 的 import
  图 —— 它只解析源码，从不 import —— 然后问一句，这条引用指到的模块
  能不能从某个生产入口走到（`PRODUCTION_ENTRIES`：
  `backend/server.py`、`backend/verification/__init__.py`、
  `backend/cli.py`、`backend/file_lock_cli.py`、
  `backend/secret_launcher.py`、`backend/verification_api_runner.py`）。
  走不到的模块若没有显式标记就是失败，失败信息会点名是哪条引用、哪个
  模块。
  **生成路径与 `--check` 的失败完全一致**，因为两者跑的是 `build_graph`
  里同一项检查。
  确实是在讲「程序早就不这么做了」的条目，必须自己讲出来：带上
  `"status": "historical"`，再带上说明为什么的 `historical_note`。这个
  标记可以 grep、可以静态校验 —— 生成器拒绝任何别的 `status`，也拒绝
  不说为什么的历史条目 —— 生成器里没有藏着的文件名白名单。
  **今天没有任何条目被标为历史。** 那一条指向死模块的引用是被改正，
  不是被开脱：`ver-round` 现在指向 `backend/verification_loop.py` ——
  真正跑一轮的那个循环（租约 → 预检 → 轮次号 → 派发），并说清一轮
  现在是什么，而不是复述后端早已不用的形状。

- **一轮现在说得清自己花了多久 —— 一条命令一条命令地说，一条验证点一条
  验证点地说（`backend/verification_agent.py`、
  `backend/verification_worker.py`、`backend/executor_facts.py`）。**
  一轮只说**跑过**、**结论是什么**，从不说**每样东西花了多久**：事实通道里
  装的是裁决、进度和轮次报告，一轮的代价落到里面哪条命令身上，无人可说。
  两类新事实把这个缺口补在**已有的**通道上 —— `command_timed`（一条验证
  命令跑完：它花了多久、退出码是什么、有没有跑超预算、它是预算阶梯的第几次
  尝试、跑的是哪棵树）与 `vp_timed`（一条验证点有了结论：它花了多久、结论
  是什么状态、跑了多少条命令）。
  **事实只观察，不判决。** 裁决不变、判定标准不动、跨轮指标口径一字未改 ——
  父进程对这两类新事实的态度与对任何未知 kind 一样：序号照常推进，不写回
  任何状态。
  时钟是标准库的单调时钟，经 `executor_facts` 读取，所以「两个采样点算出
  一段时长」这件事全仓只有一处；没有新运行时依赖，也没有进程资源统计。
  `epoch` 与 `seq` 仍然由 emitter 独占 —— 事实自带这两个字段，就等于给
  重放要比较的两个字段找了第二个真相来源。写事实是**尽力而为**：写不进去
  的磁盘是关于磁盘的事实，验证点的结论不因它而改变。

- **进度卡片把长长的明细折起来 —— 并且改说 Card JSON 2.0
  （`backend/notifications/cards.py`、
  `backend/notifications/feishu_notifier.py`）。**
  2026-12-27 操作者说这张卡是一整块摊不开的，往回翻聊天记录翻得费劲：
  「卡片太长了，其实不太方便往回去翻历史，能不能够做到可折叠的卡片」。
  现在这张卡说的是同样的内容，只是换成了读者想看哪里才打开哪里的形状。
  **一眼能看完的部分还是一眼能看完**：状态行、**唯一那条**进度条与刷新时间
  照旧开在卡片最上面，位置一个字都没动。它们下面的东西 —— 正在跑的任务、
  等待中的任务、最近完成的、失败明细、被阻塞的、跳过的、验证明细 —— 全部折进
  `collapsible_panel`，**默认折起**，折叠面板的标题就是该区块**自己的名字**，
  所以卡片折起来时仍然说得出里面折了什么。
  面板标题用的是**区块自己的标题** —— 与调度页那块计划详情面板显示的是同一句
  字 —— 于是同一个计划的两个界面不会各说各话，标题里的个数也是卡片自己
  报的那个数。Telegram 那条镜像通道压根不会折叠，因此它仍然一字不落：
  折起来的内容照样全在。
  **卡片改说 Card JSON 2.0**（`backend/notifications/cards.py`、
  `backend/notifications/feishu_notifier.py`）：正文挪到了 `body.elements`，
  而 `note` 组件在 2.0 里已经没有了，于是页脚换成了官方文档给的那一套 ——
  一个辅助字号、灰色字体的普通文本组件。页脚上的字**一个字都没改**，换的
  只是组件。
  2.0 的两条规矩让这件事不只是换个皮：**2.0 碰到不认识的属性会直接报错**
  （1.0 是忽略掉的），所以推送时只发 2.0 卡片允许的那四个顶层字段 ——
  卡片自己的 `_heartbeat` 标记只留在内存里，绝不会发到 API；以及
  **2.0 没有 `note`**，于是页脚重新变成一个真正存在的组件。

- **卡片上的任务行说得出「它是什么时候结束的」—— 完成的与失败的都算
  （`backend/notifications/cards.py`、`frontend/app.js`）。**
  2026-12-27 操作者确认了「失败的验证点显示它属于哪一轮、是什么时候判出来的」
  那一项之后，提了同一个要求：「不管是失败任务还是成功任务，都在后面加一下
  具体的时间吧，这样也可以辅助用户去判断效率的问题」。
  一行任务没有时间，就说不出来这件事花了多久；而**失败**的那一行恰恰是最需要
  时间的。
  卡片上三个任务区块现在都在标题后面印上任务的结束时间 —— 「📜 最近完成活动」、
  「❌ 失败任务详情」与「⏭ 跳过的任务」—— 写成 `· MM-DD HH:MM`，时间是
  **操作者自己的本地时间**（线上传的是 UTC，卡片上显示的是读者钟面上的时间）。
  带上日期是因为一个计划常常跑过零点，只有 `HH:MM` 的话，昨天和今天分不开。
  「📜 最近完成的 VP」那一行带的是与失败验证点那一行**同款**的后缀
  （`round N · HH:MM 判`），而且是**同一个 helper** 算出来的 —— 两行于是
  明明白白是同一种事实：这条结论有多新。
  调度页面那块计划详情面板画的是同一份字段算出来的同一个时间；任务页上
  「失败的任务 / 跳过的任务」那块面板也说得清任务是什么时候结束的。
  **旧数据没有结束时间，而它们优雅降级**：没有 `end_ts` 的任务，那一行
  **逐字不变** —— 不为它编一个时间出来；解析不了的戳按原文显示，而不是显示
  一个**错的**时间。

- **失败的验证点说得出「哪一轮判的、什么时候判的」
  （`backend/verification_executor.py`、`backend/routes/verification.py`、
  `backend/verification_persistence.py`、`backend/notifications/cards.py`、
  `frontend/app.js`）。**
  2026-12-26 操作者看着 mcode 计划的验证卡片：卡片列了 5 个失败验证点，
  而现在正在跑的是 27 号、56 号、76 号 —— 所以这 5 个失败摆出来的是**陈旧**
  的信息还是实打实的信息？
  **轮次号答不了这个问题。** 那一轮被 18:30 的 :8000 重启打断后续跑，
  于是失败结论与正在跑的那一批**轮次号是同一个**（都是 round 1）。分得开
  的是**判定时间**：在打断之前判出来的失败，比它显示所在的那一轮更早。
  现在一条裁决会记下「它是什么时候判出来的」（`recorded_at`，UTC 的
  ISO-8601 时间戳），而且**两条写入路径都盖**：API 那条
  （`record_verdict`）与生产那条（`_record_result`，`BaseExecutor.run`
  走的那条）。只盖 API 那条的话，真跑出来的每一条结论都没有时间，卡片上
  永远显示不出来。**被复用**的结论沿用来源结论的时间：复用的结论是在上一段
  判出来的，把它重盖成「现在」，恰好抹掉了这个字段存在的意义。
  卡片上失败 VP 那一行现在写成
  `🔴 **VP-075** · <标题> · round 1 · 16:48 判`（时间是操作者自己的本地
  时间），`/api/verification/{id}/progress` 的每个验证点带
  `verdict_round` / `verdict_recorded_at`，
  `/api/verification/{id}/status` 的 `vp_results` 每条带 `recorded_at`。
  调度页面那块验证点明细面板显示的是同一份 `round N · HH:MM`。
  **旧结论没有判定时间，而它们优雅降级**：字段是**缺省**而不是 `None`
  （缺省是「不知道」，`None` 是「没有时间」），那一行与从前逐字相同。

- **被中断的验证 attempt 会接着自己的会话继续跑
  （`backend/verification_subagent.py`、`backend/plan_sessions.py`）。**
  一条验证点的 attempt 现在把「自己跑在哪个会话里」记在计划自己的侧车
  （`.pdt-sessions.json`）里，键是 `vp:{round}:{vp_id}`，而且这条记录是在
  派发**之前**写下的 —— 被切断的派发不会返回，派发之后的回写也就永远不会执行。
  2026-12-24 后端被 SIGTERM，三个验证子代理还在飞。重启之后那一轮是以
  `resumed=True` 重新进入的：已经出过结论的验证点被复用
  （`already_concluded_this_round`），而被打断的那几个却被**重新派发** ——
  一次新 attempt、一个新会话，于是那个子代理上一段对话里读过、跑过的东西全部
  白做。现在下一次派发会**重开**那段对话（`stage="resumed"`），而不是从头再问一遍。
  记录在 attempt **结束**时会被**清掉** —— 出了判决、解析失败耗尽了预算、
  或者失败 —— 所以「上一份答案不好用」的重试仍然开**新**会话，一如既往。
  侧车缺失或损坏只丢掉这条记录，不会连累验证点：全新会话，不报错。

- **任务页像飞书卡片那样显示「最近完成活动」（`backend/notifications/cards.py`、
  `frontend/app.js`、`frontend/index.html`）。**
  2026-12-25 操作者反馈：PDT 前端的任务区仍然没法像飞书卡片那样显示近期完成的
  执行任务 —— 卡片列出了计划刚做完的和正等着执行器领走的，任务列表两样都没列。
  卡片的执行区里有三段页面根本没有的东西 —— 📋 等待中的任务、📜 最近完成活动、
  ⏭ 跳过的任务 —— 任务列表三段一个都没画。
  **这三段现在是共用的，不是抄两份。** 卡片自己的措辞搬进了三个构造器
  （`_pending_tasks_block` / `_recent_completed_tasks_block` /
  `_skipped_tasks_block`），计划的详情文档把它们连同背后的行一起带出来，成为
  三个新 section（`pending` / `recent_completed` / `skipped`）。卡片自己的渲染
  一个字没动 —— 同样的行，逐字符相同。
  **任务列表页现在画的就是这些 section** ——「最近完成活动」与「等待中的任务」，
  用卡片自己的话，从计划的详情文档里读出来 —— 而不是自己另写一份列表。页面
  不自己挑任务：哪些任务算数由文档说了算，所以页面与卡片不可能列出两份不同的
  清单。
  跳过的任务不进任务页：那一页本来就有一块自己画的「跳过的任务」面板，同一批
  任务在同一屏上出现两次，看起来是 bug 而不是忠实照搬。调度卡片的详情面板照旧
  画出文档带的每一段，因此三段都在。
- **验证点的判据可以在 REST 上被改正（`backend/routes/phases.py`）。**
  `POST /api/verification-plan/{plan_id}/delta` 让操作者可以在机器验证计划
  （`verification_plan.json`）上**作废一条验证点、再加一条替代的** —— 与验证轮
  自动的增量评估本来就是同两个动作，只是由操作者说清「哪一条错了、正确的判据
  是什么」，不必等模型自己看出来。
  这里**不重写**语义：解析与应用都走 `verification_plan_delta` 既有的
  `parse_delta_payload` / `apply_delta_persisted` —— 与自动那条路**同一份**契约、
  同一份护栏、同一份发号账本。于是：只接受 `add` / `obsolete`；**修改已有验证点
  一律拒绝**并留痕（`rejected_modifications`）；新增缺 `reason` 被拒；作废是
  **标记**不删除（`obsolete` / `obsolete_reason` / `obsoleted_round`）；落盘是
  **原子**的 —— 计划在增量期间被改过就放弃这一轮，不覆盖别人的改动。
  新增的验证点同样要过**定义**护栏：`code_review` 的判据没点名仓库里的文件时，
  那一条被拒（`rejected_definitionless`），**连号都拿不到**。
  **验证轮正在跑的时候拒绝**（409 `verification_round_running`）：盘上那份计划是
  这一轮的验证对象，在它跑的时候换掉，这一轮与下一轮验的就不是同一批东西了。
  工作树拿不到时**放行**（只跑形状检查）：为一个操作者没配的 checkout 把整件事
  拒掉，是把「判据不全」变成「什么都做不了」。

- **验证计划可以在验证轮之前就生成好
  （`backend/routes/phases.py`、`backend/verification_agent.py`）。**
  `POST /api/tasks/{plan_id}/verification-plan/generate` 为**开发分支**的计划生成
  机器验证计划（`verification_plan.json`）—— 正是验证轮过去每次在轮次开始时才
  临时生成的那一份。它走的是**与验证轮完全相同**的那条路径
  （`VerificationAgent.generate_verification_plan()` → `_persist_verification_plan`）：
  计划的形状、护栏与范围（`covers_paths`）都由那条路径定，所以「机器计划该长成
  什么样」只有一份实现，不会有第二份慢慢漂走。范围也按验证轮那套口径派生 ——
  验证点自己声明的范围优先，否则从它 `source_task_ids` 对应任务的
  `files_to_modify` 派生，绝不凭空发明路径。
  **验证轮现在会复用预取好的那份，不再临时生成一次。** 盘上已经有计划时，验证轮
  那次 `generate_verification_plan()` 走 `MACHINE_ONLY` 复用路径，**不再问一次
  模型** —— 这正是「提前生成」的全部意义。
  这个入口有门禁，每一道都拒绝那种「看起来能跑」的请求：没有 `tasks.json` →
  409 `artifact_conflict`（这个入口服务开发分支；纯验证分支的机器计划是计划书的
  翻译，不是模型的产物）；盘上已有计划书 → 409 `verification_plan_reviewed`
  （那时真源是计划书，机器计划是它的翻译）；PRD 审核还有没解决的决策点 → 409
  `prd_review_incomplete`；盘上已有机器计划 → 409 `verification_plan_exists` ——
  **绝不静默覆盖**（`force=true` 是显式地说「我要重新生成」，而验证轮正在跑的
  时候连它也拒绝）；计划没有关联的 checkout → 400 `missing_project_dir`。
  provider 侧的三种失败各有各的答案，不会变成裸 500：provider 侧没有位子 → 503
  「稍后再来」；provider 拒绝了这次调用 → 502「这次没生成出来」；生成出来的
  `api_test` 验证点运行器判不了 → 422「这份计划没法验」。三者在盘上都不留东西。
  **它不改相位。** 生成验证计划是一个附加动作：生成与否，这条 plan 在开发流程
  里的位置都不动。

- **预取入口可以指定用哪棵 checkout（`backend/routes/phases.py`）。**
  `POST /api/tasks/{plan_id}/verification-plan/generate` 的请求体现在接受一个可选的
  `project_dir` —— 与 `GenerateArchRequest` / `GenerateTestDesignRequest` /
  `GenerateTasksRequest` 里的同名字段**同义**。显式给的 `project_dir` **优先于**
  `plan_execution.project_dir` 记着的那棵，而且它必须是**绝对路径**：相对路径会在
  server 进程的工作目录（主 checkout）上 resolve 成另一棵**合法**目录，说的就不是
  调用方指的那棵。
  为什么需要这条：`plan_execution.project_dir` 那一列只在
  `/api/execution/{id}/start`（带 project_dir）时写入，所以「任务刚生成完、还没
  start 过」的 plan 那一列是空的 —— 而它恰恰是最该提前生成验证计划的那一类
  （worktree 已经拉好、还没跑）。
  不合格的 `project_dir`（相对路径，或不存在的绝对路径）→ 400
  `invalid_project_dir`；既没有显式给的、库里也没有的 plan → 仍然是 400
  `missing_project_dir`。

- **调度页保留刚跑完的计划，操作者可以把它清掉（`backend/plan_visibility.py`、
  `backend/plan_scheduler/facts.py`、`backend/plan_scheduler/snapshot.py`、
  `backend/scheduler_finished.py`、`backend/routes/scheduler.py`、
  `frontend/app.js`、`frontend/index.html`、`frontend/style.css`）。**
  以前一个跑完的计划**立刻**就从调度页消失了。对一个工作队列来说这是对的，对一个
  还负责回答「刚跑成了什么」的页面来说这是错的 —— 同时跑着好几个计划的操作者，会
  忘记哪几个已经跑完，只能再去别处找。
  **现在调度页会画出「成功完成且还在最近」的这些计划**，单独成组（`finished`），
  排在 attention 组之后：先看在跑的，再看在等的，再看要人决定的，最后看刚跑成的。
  **窗口是 30 天，且是闭区间** —— 正好 30 天前跑完的还在页面上，30 天零 1 秒前跑完的
  就不在了；完成时间谁都读不出来的计划根本不画出来。最后这一条是保守方向：这个组
  最不该翻出来的是那些很久以前跑完的计划。
  完成时间取自 routing 行自己的最后保存时间戳 —— 对一个跑完的计划来说，那就是它
  跑完的那一刻，因为生产上每一条进 `completed` 的路都是一次 plan-state 保存。
  **「清除」是一次 UI 下架，而且是这个后端能写的最小的那一种**：不改 phase、不删
  任何数据、计划也不离开侧栏和计划列表 —— 只有调度页忘掉了它。这条记录是计划自己
  目录里的一个 JSON 文件（`scheduler_cleared.json`），原子写，所以刷新页面、重启
  后端之后都还在；数据库 schema 一个字节没动，因为一次 UI 下架不是工作流状态的变化。
  **没有用 `archived`**：工作流禁止把已完成的计划改写成 `archived` —— 那会把「它完成过」
  这个事实抹掉。
  `POST /api/scheduler/plan/{plan_id}/clear` 的答案：200（清一个已经清过的，答案一样）、
  404（没有这个计划）、409（这个计划没有成功完成 —— 清掉一个正在跑的计划等于把它弄丢）、
  403（请求没带 `X-PDT-Request` 头）。清除是单向的：没有恢复按钮。

### 修复

- **没答上来的 VP attempt 留住自己的会话，汇总器继承它
  （`backend/verification_subagent.py`）。**
  让 attempt 续自己那段对话的会话记录，原先在**每一个没产出判决**的 attempt
  结束时就被清掉 —— 判决 JSON 解析不了、watchdog 杀掉、传输层炸了、卡死。理由是
  「上一份答案不能用，所以重试不许再读一遍它」。但这四件事都不是"答案不能用"，
  它们是"**这一轮根本没答上来**"：压根没有答案可读，只有半段对话值得留着 ——
  已经跑过的测试、已经读过的文件。
  **现在只有「答案被证明不能用」才清记录。** 出了判决的 attempt 照旧清；没答上来的
  那些一律留着，下一个 attempt 续同一段对话（同一个 session id，`stage="resumed"`）。
  **卡死的 attempt 先重试，再谈汇总。** work-clock / 墙钟上限杀掉子代理
  （`StuckAgentError`）原来直接交给汇总器；现在先在**同一段对话**上重试一次，
  这次杀掉也写进 attempt 日志，有自己的事件名（`attempt_interrupted_by_work_clock`），
  带着 attempt 号、已用时长、阈值，以及在飞的 dispatch 是否真的被收掉。预算用完时
  汇总器仍然接手，而那条路由事件只在汇总器**真的被调用**时才记。
  **汇总器现在继承这次 attempt 自己的对话**（`query_json_in_session`），而不是新起
  一个无工具的 LLM 去重读 progress.log 的尾 200 行。owner 的原话：「汇总器是用于
  汇总结论，而不是审核。如果是审核，上下文肯定是要独立而干净的。但汇总器如果只是
  汇总结论的话，那你继承上下文不也是应该的吗，还省去了读的步骤啊。」
  请求只有一句话：那段对话正是答案的来源，重建一遍等于把它顶掉。没有可续的会话、
  或者继承调用失败时，旧退路**一字不改** —— 读日志尾、问一个新的 LLM、失败分类仍是
  `failure_class=infra`。陈旧输入守卫（VP-045）只跟着旧退路：继承那条路不读
  progress.log，因此没有陈旧输入可判，也不会因为它被判成 UNKNOWN。

- **被 wall cap 杀掉的 VP attempt 续自己那段对话
  （`backend/verification_subagent.py`）。**
  一个 dispatch 被 wall cap（5400s 挂钟，从外面 SIGKILL）杀掉的验证点，在现场计划里留下
  这样的轨迹：attempt 0 `pinned` 到一个全新会话，cap 把它杀掉，attempt 1 又 `pinned` 到
  **另一个**全新会话 —— 同一个验证点，付了两次钱。那个计划里，该后段 176 个 VP 会话中有
  48 个是同一个验证点的重复执行：占该段 VP 执行 token 的 33.2%。
  原因在会话记录上。attempt **结束**时记录会被清掉 —— 重试存在的理由是"上一份答案不能
  用"，而接上那段对话等于把不能用的话又读了一遍。可被 cap 杀掉的 dispatch **压根没产出
  答案**，这个理由在这里不成立：它和"服务被杀"（`asyncio.CancelledError`）是同一类，
  而那一类一直是留着记录的。
  **被 cap 杀掉现在算中断。** 记录留着，下一个 attempt 续同一段对话（同一个 session id，
  `stage="resumed"`），这次杀掉也写进 attempt 日志，有自己的事件名
  （`attempt_interrupted_by_cap`），和一直都在的 `attempt_exception` 并排。
  **重试本身没有变** —— 预算、自愈、判决合成全都照旧；变的只有下一个 attempt 用哪个会话。
  普通的传输失败仍然清掉记录、仍然开一段新对话，和从前一模一样。

- **启动时的终态审计把计划的历史读一遍，而不是每个 task 读一遍
  （`backend/agent.py`、`backend/retry_ledger.py`、
  `backend/execution_logger.py`、`backend/notifications/cards.py`）。**
  审计在每次 run 的开头跑，在第一个 task 派发之前，对计划声称「已完成」的每个 task
  问同一个问题：**这个 task 真的产出了它声称产出的东西吗？** 多数答案都出在计划自己的
  fact 文件里，而审计原来**每个 task 走一遍那个文件** —— 一份几百 MB 的历史，于是每次
  run 都要花好几分钟反复读同样的字节，而卡片只写「执行中」，什么也没点名。
  **fact 文件现在读一遍，按 task_id 建索引**（`build_facts_index`），crash 记录读一遍，
  仓库也**整个计划按 project 目录问一次**（`task_commits_present`），而不是每个 task
  问一次。
  **答案没有变。** 索引里装的就是文件里装的那份事实，而单条读者
  （`task_commit_exists`、`death_class_for_task`）对其它调用者来说仍然答得和从前一模一样。
  **审计现在会说自己正在跑。** 它在开始前发 `task_terminal_state_audit_started`，
  活动表（`backend/execution_logger.py`）给这个事件一个自己的 kind，卡片
  （`backend/notifications/cards.py`）把它渲染成「🔎 正在审计历史任务」并带上已用时。
  状态行不再在什么都没跑的时候写「正在跑 tasks」，也不再把被死掉的 executor 留下的
  `in_progress` 行当成「正在跑的 task」。

- **429 流停顿熔断器数的是 CLI 真正发出来的那个状态，而且默认武装全部场景
  （`backend/coding_tool.py`）。**
  熔断器原来数的是 **`api_error`** 事件，数到一串就跳闸。上游返回 429 时 CLI 发的不是
  `api_error`：它发的是 `system/api_retry`，带 `error_status=429`。于是熔断器数的是
  CLI 从不发出的那个状态，而它存在的意义 —— 那个流停顿 —— 从没发生过；一道从没跳过的
  闸门，和一道正在好好工作的闸门，长得一模一样。
  **带 429 的 `api_retry` 现在和错误事件一样计入**，而 `api_retry` 的其它状态既不计入、
  也不清零 —— 一个不是限流引起的重试，既不是"对方在限流我们"的证据，也不是"对方已经
  不限流了"的证据。
  **熔断器默认武装所有场景**（`PDT_429_BREAKER_SCENES` 为 `None` 表示全部）；这个环境
  变量仍然可以把它收窄到点名的场景。

- **live fact pump 不再吞掉 round report（`backend/routes/verification.py`）。**
  一轮验证在子进程里跑，子进程把结论写成 fact，父进程负责把 fact 应用到状态库。父进
  程有两个 pump：一个 **live** pump，每隔几秒读一次 fact；还有一个是子进程退出之后的
  最终 pump。
  live pump 拿到 round report 之后把它丢掉了，只推进了游标。它的 tick 如果落在"子进程
  写完 report"和"子进程退出"之间的窗口里，那份 report 就被它消费掉了 —— 最终 pump 读到
  的是空的，于是这一轮被判成"什么都没量过"，post-repair 的那一轮把计划带崩成失败，而
  验证 worker 那边明明记下了全部裁决。
  **live pump 现在把 report 留下来**（没有 report 的 tick 不会抹掉已经拿着的那一份），
  **最终 pump 回退到它**；两边都拿不到时，最后从 fact 文件里读本轮的最后一条
  `verification_round_report` —— 这一条覆盖父进程重启、handle 丢失的情况。游标说明的是
  哪些 fact **已被应用**，不是哪些 fact **已被写入**。
  有意没改的：每个 fact 仍然只应用一次；真的什么都没量到的空轮仍然被拦下。

- **诊断 hooks 跑在一个进程里，post 那个 hook 现在也留下心跳
  （`backend/coding_tool_hooks/pre_tool_use.sh`、
  `backend/coding_tool_hooks/post_tool_use.sh`）。**
  记录每一次工具调用的两个 hooks 原来是 shell 脚本。每一次调用都要 fork 好几个解释器
  再加若干工具程序 —— shell 自己、一个解析载荷的 Python 进程、一个格式化一行的 Python
  进程 —— 而这份 fan-out 在 subagent 沙箱里占掉了 hook 的绝大部分墙上时间，那个沙箱里
  hooks 是每一次工具调用都跑的。
  **它们现在是跑在一个进程里、不再起任何子进程的 Python 脚本。** 载荷在进程内解析，时间
  戳在进程内格式化，那一行在进程内写出；输出没变。
  post 那个 hook 还有第二个缺陷：它会拒掉缺少必填字段的载荷，**在写下活动日志那一行之前
  就退出了**，于是"这个 subagent 还活着"的心跳从来没有从这一侧写出来过 —— 而 hook 每次
  调用照样为整条路径付满时间。**即使载荷被拒，心跳那一行现在也照样写下来**，于是看门狗
  要读的存活信号总是被写出来。

- **纯 Python 项目重建成功后不再被误降级为失败（`backend/binary_rebuild_agent.py`）。**
  agent 输出的解析里有一条无条件的守卫：agent 说成功但没给 `binary_path` —— 降级为失败。
  这条守卫本意是给"有单一编译产物"的那几类用的。**纯 Python** 项目没有单一二进制路径
  —— 它的产物是 `__pycache__` 下的编译模块，而新鲜度检查对纯 Python 按设计就不报二进制
  路径（通过和失败两个分支都不报）。
  于是纯 Python 的计划只要 agent 的 JSON 里 `binary_path` 是 null，即使重建真的成功也会
  被降级为失败；新鲜度检查的结论被丢掉；本轮第二次检查命中了缓存里的过期结论；整轮被
  判 BLOCKED（`binary_freshness_preflight_failed`）—— 计划失败，而重建其实成功了、新鲜
  度检查其实通过了。
  **这条守卫现在只对有单一二进制路径的那几类生效。** kind 被传进解析器；kind 不知道的
  时候，行为和改动前逐字一致。

- **搬不动的端口搬移在起任何东西之前就失败，而这一轮自己那个改过名的子进程被认了出来
  （`backend/service_manager.py`）。**
  搬移的做法是改写启动命令里的端口字面量。命令里没写着端口的声明，改写不动，于是每次
  尝试都起了一个只能再绑一次那个声明端口的副本 —— 而错误里一个字都没说原因。
  **这个问题现在在起任何进程之前就问**：命令搬不动的时候，什么都不起，runtime 报不可
  用，detail 里点名原因和改法。
  另一半是归属。有的服务框架会给自己起的进程改名字，于是整个声明和程序 token 都没匹配
  上，占着那个声明端口的进程被当成陌生人 —— 那一轮于是绕开了一个自己起的进程去搬移。
  **账本本来就知道**：它记下了这一轮起的那个进程的 pid 和进程组，而那个组里的成员无论
  叫什么都是我们的后代。我们自己起的、还在服务的实例不动；凡是不能被正面认出来的，都
  不发信号、也不接管。

- **崩溃按它跌穿的栈帧归属，启动期崩溃路由到框架修复通道
  （`backend/crash_analysis.py`、`backend/crash_forensics.py`、
  `backend/provider_order.py`）。**
  一个 executor 进程在开跑两秒后死了，死在向 provider chain 提问时的一次瞬时超时上；
  那个计划在等人决策的状态上坐了好几天，因为终态审计怪罪的是一个早就干完的任务。这次
  崩溃是**框架**的过错，但流水线里没有任何东西能说出来，也没有任何东西能把它路由到那
  条专门修框架故障的通道。
  **判定来自 traceback 的栈帧**：在框架 checkout 之下的栈帧是框架代码，在计划自己的项
  目目录之下的栈帧是计划代码，别的忽略掉；栈帧从最里面往外走，第一个属于某一方说了算。
  没有活跃任务的崩溃是**启动期**崩溃。
  **分析与路由分开**：分析崩溃是纯的 —— 它读一份报告，什么都不改；而路由才会把分析写
  下来，并把框架代码里的启动期崩溃交给框架修复通道。对哪一方都什么都没说的 traceback
  给出 `unknown`，那是一个答案，不是失败。
  同一处改动的另一半是让崩溃不再发生：**provider chain 的读取会把它连不上的那条路多问
  几次**，因为那才是瞬时的那类失败。只重试那一条路 —— 状态行、坏掉的 body、和一份没有
  可用名称的清单，这些都是答案，而答案不会因为再问一遍就变成别的答案。

- **这个计划的逃逸进程不再被算成别的计划的 executor（`backend/process_reaper.py`）。**
  逃逸扫描原来是这样归属的：候选进程的某个祖先是拥有这个计划的那个进程，就算这个计划
  的。一个后端同时跑很多计划，它们每一个的 executor、验证 worker 和修复 executor 都是
  它的直接子进程，所以"祖先是主人"这句话对别的计划的进程同样成立。再加上形状上的其余
  几条，一个兄弟计划的 executor 被报成了这个计划的逃逸进程。
  于是只要另一个计划碰巧在跑，停掉一个计划总是答 `kill_incomplete`：执行行被恢复成
  running，验证轮没有收敛，暂停检查点也没有写下来。
  **主人不是计划。** 归属集合是这个计划自己的进程 —— 它的账本记着的那些、以及清理时处
  理过的那些 —— 所以候选进程只有沿着这些进程往下捋下来才算我们的。真正的逃逸进程（这
  个计划自己的某个进程的后代跑出了自己的进程组，或者它的孤儿）仍然会被报出来。

- **对话式访谈的 `continue` 现在会推进计划阶段（`backend/routes/phases.py`）。**
  `POST /api/interview/{id}/continue` 让访谈结束了 —— 访谈文件写着完成 —— 但从不推进
  计划的阶段，于是紧接着的那一次调用就死在一个非法状态迁移上。直接作答那条路本来就会
  推进计划；现在两条路都走同一个 helper，并且由当前阶段守着：一个已经往前走过的计划
  会被原样留下，而不是被推回后面。
  文档现在说清哪条门是默认的：澄清对话用 `/continue`；只有当任务本身已经清楚、而且用户
  明确要求直接生成 PRD 时，才用 `/answer`。

- **飞书卡片的标题颜色现在与调度页把该计划画进哪一组一致
  （`backend/notifications/cards.py`）。**
  调度页每个计划一张卡片，卡片所在的组就是它的颜色：running（蓝）、queued（黄）、
  attention（红）、finished（绿）。飞书进度卡片的头部用的是同一套颜色 —— 但两边在
  「计划正待在验证循环的自动修复半场」这一个形状上走散了。
  **自动修复半场不会因为一轮失败就停下来。** 循环自己回去干活：生成修复任务，把计划
  交给 `executing` 去跑，整个这个窗口里计划都待在 `verification_repairing` ——
  而验证状态列仍然写着 `failed`。页面先学会了这件事（下面那条）：循环没被停的修复
  计划画进工作组。卡片的头部却还在问验证状态列，而「终态裁决」那条分支排在「相位」
  分支**前面** —— 于是同一个计划，页面上是蓝的，卡片上是红的
  （「❌ 验证失败」），卡片一轮红一轮蓝（生产现场：同一个计划的四轮修复，四次红闪）。
  **现在卡片读的是相位。** 循环没被停的 `verification_repairing` 画成蓝的 ——
  「🔧 正在生成修复任务」，也就是「正在干活」的颜色；被停掉的循环（`loop_stopped`）
  仍然是红的，循环停止那套措辞照旧。要操作员处理的那两个相位 —— `stopped` 与
  `postprocess_failed` —— 也改成红的：页面把这两个都画进 attention 组，而橙色是在说
  「还在等」，可这两个计划不会再自己跑起来了。其余的都没动：`queued` 仍然是绿的，
  验证链与 `executing` 仍然是蓝的，失败的计划仍然是红的，完成的计划仍然是绿的。

- **验证循环正在自动修复的计划不再被画成「要操作员处理」的计划
  （`backend/plan_visibility.py`、`backend/plan_scheduler/facts.py`、
  `backend/plan_scheduler/snapshot.py`）。**
  调度页每个计划一张卡片，卡片所在的组就是它的颜色：running（蓝）、queued（黄）、
  attention（红）、finished（绿）。处于验证阶段、而验证轮已结束的计划会落进
  attention 组 —— 而刚判失败的那一轮确实已经结束了，因为 `failed` 是终态。
  **但验证循环不会因为一轮失败就停下来。** 它自己回去干活：生成修复任务，把计划
  交给 `executing` 去跑。整个这个窗口里计划都待在 `verification_repairing`，而卡片
  被画进 attention 组 —— 红的 —— 明明循环还在这个计划上继续干活（2027-01-01：
  一个 9 分 21 秒的修复窗口被画成了「需要决策」的计划）。
  **现在卡片问的是「循环有没有被停掉」。** `scheduler_span` 的规则 4 读的是这一轮
  自己的状态，而「停掉的循环」和「失败的轮次」都是终态 —— 光看状态分不出来。
  新事实 `verification_stopped` 说的是循环被停掉了（验证行状态是 `loop_stopped`：
  操作员停的，或循环自己放弃的）；`failed` / `passed` / `running` 以及没有验证行的
  计划都不算被停。于是循环自己续跑的那些相位（`AUTO_REPAIR_PHASES`：
  `verification_repairing`）在「没被停」时被放行，卡片画进工作组 —— 蓝的 ——
  循环还在干活的时候。被操作员停掉的修复仍然是红的，因为停掉的循环不会自己续跑。
  规则的其余部分没变：`verification`、`verify_first_pass`、`verify_recheck`、
  `verification_failed` 里结束的轮次仍然要操作员处理，`verification_failed`
  仍然不进侧栏。
- **还在跑的验证轮不再被画成「要操作员处理」的计划
  （`backend/plan_scheduler/facts.py`、`backend/plan_visibility.py`）。**
  调度页每个计划一张卡片，卡片所在的组就是它的颜色：running（蓝）、queued（黄）、
  attention（红）、finished（绿）。处于验证阶段、而验证轮已结束的计划会落进
  attention 组 —— 而「这一轮已结束」是按 `plan_verification` 的 `updated_at`
  距今超过 15 分钟来判的。
  **那一列不是心跳。** 它在裁决落账、轮次进度状态变化时才会被写，工作中的轮次
  不刷新它。于是「一个验证点要跑二十分钟」的轮次会留下一条很旧的行 —— 而它活得好好的
  —— 卡片就在工作进行到一半时变红了（2026-12-31：一轮已经跑了 18 分钟的验证被画成了
  「需要决策」的计划）。
  **现在卡片只听状态。** 轮次自己的 `verification_status` 就是权威：running 就是
  在跑，终态就是结束，其它词什么都不说。真正死掉的轮次由看门狗判死，它会写下终态
  —— 于是卡片从状态里听到「这轮死了」，和它听到「这轮跑完了」是同一条路。
  **新鲜度规则没被删掉，它换了岗位。** 容量账本问的是另一个问题 ——「这个计划还占着
  槽位吗？」—— 而一个没人能释放的槽位比早一个 tick 还回去的槽位更糟，所以
  `_verification_is_running` 留着这条规则，并且只留给自己。调度页给卡片分组的规则
  没有变：结束的轮次仍然要操作员处理，卡片仍然这么说。

- **本轮已经得出的结论，在树被换掉之后不再算数 —— 修好了真的会被验一遍
  （`backend/verification_executor.py`、`backend/verification_round_scope.py`）。**
  2026-12-30 现场：一个计划修了 `backend/verification_checkpoint.py` ——
  那正是 VP-015、VP-025、VP-077 负责的文件 —— 而那一轮**原样复用了旧的
  FAILED**（`reuse_preflight_judged`：`already_concluded=132` /
  `dispatched=0`）。那三条一次都没再跑，于是这次修复从头到尾没被验过。
  **为什么会这样。**「本轮已经答过它」此前只由两件事回答：这条结论在不在
  本轮的实例桶里、它的定义指纹还对不对得上。两件都说不出**树有没有换** ——
  于是一条关于旧树的结论一直冒充本轮的答案。
  **修法。** 每条结论现在都带着**它判的时候那棵树的 HEAD**（`head_sha`）
  与**它的证据引用到的文件**（`touched_paths`）：写侧盖戳
  （`record_verdict` / `_record_result`），并随结论一起落库。
  一条结论负责的范围 = 它声明的 `covers_paths` **∪** 它的证据里引用到的
  仓库文件 —— 读侧从自由文本里提取像路径的片段，再按树里的**真实存在性**
  裁决（`verification_round_scope.evidence_paths`）。
  当「它那棵树」到「现在这棵树」之间的变更集碰上了这个范围，那条结论就
  **失效**了。失效的结论不是「本轮已经答过」：它会重跑，预判用新的理由词
  `scope_invalidated` 把这件事说出来。回答「本轮答过它了吗」的四张嘴
  （`_current_round_entries`、`_current_round_conclusions`、
  `_dispatch_skip_ids`、`_reuse_decision`）共用**同一份**判断，所以预判的
  派发集与真的派发集仍然是同一个集合。
  **还在范围内的结论继续算数，哪怕它是 FAILED**：那批修复没碰它负责的代码，
  再跑一遍买不到任何新信息。**「答不出来」不是「什么都没变」**：读不到
  HEAD、读不到变更集、结论没有 `head_sha`（旧数据），一律算**失效** ——
  重跑是安全的那一侧。

- **一批修复若根本没改到失败验证点负责的那一片，就不再白烧一整轮验证
  （`backend/verification_loop.py`）。**
  此前即使这批修复一个文件都没碰到失败验证点负责的范围，循环照常跑下一轮
  验证 —— 于是那一轮又量出**同样的**失败，代价是全额的一轮。
  **判据。** 「上一次验证那一轮的 HEAD」到「现在这棵树」之间的变更集，与
  上一份报告里每一条 FAILED 验证点的范围（声明的 `covers_paths` ∪ 报告条目
  里引用到的文件）比一比。两者不相交时**不启动验证轮**：记一条告警
  （一行 `logger.error` + 一条 `repair_misses_failed_vps` 轮次事件），然后
  **回到「生成修复任务」的流程** —— 用的是**现有的**入口
  （`VerificationOrchestrator.check_cycle_conditions`）：它为同一批失败点
  重新生成任务，而这一次生成器看得见上一批修复做了什么。
  **连着两次打偏就交给人。** 连续计数挂在计划的 `executor_state` 上，
  于是它跨轮次边界、跨重启都还在。第二次打偏时循环发问
  （`hitl.service.create_decision` —— `plan_decisions` 的唯一写入口）并停下，
  停止理由是 `repair_misses_failed_vps`；它不再自己生成第三批。变更集算不
  出来时按「没有新消息」处理 —— 照常验证，因为「答不出来」不是「什么都没
  变」。
  **重判的那一轮不算又一次打偏。** 重判本身不推进那个计数：因为这批修复
  没碰到失败点而回到「生成修复任务」的这一轮，**它自己**不构成第二次打偏 ——
  第一次打偏回到修复生成，**连着第二次**才发问。
  **范围不可知的失败点按「有交集」处理。** 既没有声明 `covers_paths`、
  证据里也指不出仓库文件的失败点，判不出「没被碰过」，于是它留在比对的
  范围里：循环照常跑这一轮，而不是宣称这批修复打偏了。


- **生成的命令必须把「可调的那个端口」写在命令里，对大集合的检查必须能拆开
  （`backend/verification_agent.py`、`backend/verification_subagent.py`、
  `backend/prompts.py`、`backend/tasks_generator.py`、
  `backend/repair_generator.py`）。**
  两次事故，同一个缺口：框架生成的验证命令是不透明文本 —— 它既不要求把可调
  参数（端口）暴露在命令里，也不要求对大集合的检查被拆成能并发跑的分片。
  **把端口藏在命令之外的服务声明，让「让路」变成空操作。** 2026-12-30 有一个
  计划把服务声明成 `{"name": "web", "port": 3000, "start_cmd": "npm run dev"}`
  —— 端口字面量在前端项目的 `package.json` 里，命令里没有。而让路的唯一手段就是
  **对命令里的端口字面量做替换**：命令里没有字面量就没什么可替换，端口被占时
  起出来的还是原来那条命令，`EADDRINUSE` 打挂 preflight，整轮失败。
  计划提示词现在把这条规则写出来（它自己的示例也带上了端口字面量），
  `VerificationAgent._service_port_literal_report` 把「服务声明藏着端口」做成
  **生成期违规**，接进已有的重生成回路：规划 LLM 会被重新问一次，并拿到服务名、
  缺的那个端口和一条可以照抄的改法（`-p 3000` / `--port 3000`）。只影响**生成
  路径** —— 盘上已有的计划不会因为这一条被打挂。
  **对大集合的检查必须能拆开。** 有一个计划的三个任务把
  `bash scripts/scan_commit_range.sh --range origin/main..HEAD` 当判据：串行扫
  ~400 个提交，实测一个进程 39m54s。计划提示词、任务提示词和修复判据规则现在都
  要求这类检查写明分片边界与并发度（并汇总每一片的退出码），或者拆成多条有界
  的检查；验证子 agent 的时间预算块也多了第四条规则 —— 分片、并发跑、汇总退出
  码。一条要跑十几分钟以上的串行扫描是「设计没拆」，不是「长命令」。

- **裁决历史搬进自己的表了 —— 追加一条不再在写锁里把整份历史重写一遍
  （`backend/state_machine/db/schema.py`、
  `backend/state_machine/repositories/verification_repository.py`）。**
  `plan_verification.verdicts` 一直是每个计划一个 JSON 数组，只增不减：最忙的那个
  生产计划在这一个列里装着 24.35 MB（2 705 条裁决，只对应 133 个验证点）。每次追加
  都要把整列读出来、解码、追加一条、再把整份重新编码写回去，全程持着 SQLite 的写锁
  —— 而每一次读也要再付一次解码。
  **账本（`plan_verdict_ledger`）把同样的事实一行一条地存着。** 整条裁决原样留在
  `verdict_json` 里，读的时候要过滤的字段（`vp_id` / `status` / `round` /
  `recorded_at`）单独提出来做索引。schema v8 把每一列旧内容一次性搬进账本 ——
  列表形状和更早的 `{vp_id: 裁决}` 映射形状都接 —— 而且搬一次就好；`updated_at`
  一点不动。
  **换来的是什么。** `append_verdict` 变成一条 INSERT，而不是 24 MB 的重新编码；
  「每个验证点最新一条裁决」变成一次索引扫描，而不是解一遍整段历史。在生产快照的
  副本上实测：追加从 0.59–1.31 s 降到 0.005 s，`GET /api/verification/{id}/progress`
  从 0.40 s 降到 0.26 s。
  **响应一个字都没变** —— 字段一样，公开的 OpenAPI 形状一样。

- **一次「领养」了不响应的监听进程的 re-ensure，现在会把端口收回来并重新起一次服务
  （`backend/verification_agent.py`）。**
  2026-12-30，一个生产计划（2026-12-14 那个）连着四轮验证失败，
  `verification_stop_reason=service_preflight_failed`。每一轮的行日志写的是同一句：
  *the re-ensure of service 'api' was not adopted: the health URL
  http://127.0.0.1:8651/api/selection/strategies did not answer 200*。
  8651 端口上蹲着一个**卡死的孤儿** uvicorn —— `ppid=1`，起于 2026-12-27，
  49 个线程阻塞在 Python 的 `RLock` 等待里，事件循环停在 `select` 上。
  它接受 TCP 连接，却什么都不回。
  **框架为什么留着它。** `service_manager.ensure_services` 只按 mtime 判「陈旧」，
  而项目里最新的源文件比这个监听进程**更早** —— 于是 `stale` 是 `False`，
  走了**领养**分支：`origin="adopted"`、`ready=True`、detail 写着
  "adopted a live, fresh, matching listener"。领养问的是「是不是我们的程序」
  和「是不是新的」，从不问「它答不答」。
  **那个循环。** 轮次问健康地址 → 被拒 → 再 ensure 一次 → **又领养了同一个进程** →
  又被拒 → 轮次被拦下。只做「再 ensure」的 re-ensure，永远救不回一个
  「在，但不应答」的监听进程。
  **修法。** 当第一次 re-ensure 被拒、**且**被拒的那个 runtime 来自**领养**时，
  轮次现在会把那个监听进程收回来一次，并重新起一次服务：
  - 只对 `origin="adopted"` 生效 —— 轮次自己起的 runtime 是轮次自己的事，
    失败的 runtime 谁也收不回来；
  - **活着的轮次**拥有的监听进程绝不被信号到：计划的账本写着哪个轮次起了哪个 pid，
    owner 注册表写着那些轮次里哪些还在跑；
  - 信号只走唯一那条被认可的路径 `service_manager.kill_service`，
    `caller="verification_agent.reensure_preflight_service"`，理由写在记录上 ——
    SIGTERM、一小段宽限、再 SIGKILL，因为卡死的服务可以无视 SIGTERM（这次就是）；
  - 服务**只**重新起一次，结果走**同一套**闸门，所以只有新实例真的应答，
    轮次才算恢复；并且
  - 这次回收的决定写进轮次自己的 freshness 事件流，事件名
    `service_reensure_reclaimed_adopted`，带着服务名、端口、pid 与信号。
  最后仍然失败的 re-ensure，会同时说出第一次尝试说了什么、
  **和**第二次尝试说了什么。
- **快速通道导入现在也会估计文件范围，Python 自己的缓存不再算未声明写入
  （`backend/tasks_generator.py`、`backend/agent.py`）。**
  `POST /api/plan/import` 跳过了常规通道先跑的文件范围估计，于是快速通道的
  任务清单是在**没有范围图**的情况下写出来的：`files_to_modify` 没有任何东西去
  核对，模型也没被告知任务**生成**的文件（渲染图、导出的模型、报告、新测试文件）
  也该写进 `files_to_modify`。现在导入通道问同一道估计、带同一套规则；
  `scopes=None` 时 prompt 与原来逐字节相同。估计与约束文案都写明运行时产物要进
  `files_to_modify`（可以直接声明目录）。同时，未声明写入门禁把
  `__pycache__/`、`.pytest_cache/`、`.benchmarks/`、`.mypy_cache/`、
  `.ruff_cache/` 路径段与 `.pyc`/`.pyo` 后缀算作运行时产物 —— 跑测试不是任务在写文件。

- **调度面板不再自相矛盾
  （`backend/server.py`、`backend/routes/scheduler.py`、
  `backend/routes/verification.py`、`backend/notifications/cards.py`、
  `backend/plan_scheduler/fleet.py`）。**
  同一张卡片上有四处互相打架：
  - **判官在干活，面板却写「并行 Agent 0」。** 负载数的是任务与验证点，而
    轮内那些**由模型执行的步骤**（复核报告、合并审计、生成验证计划）两样都
    不是 —— 于是唯一真正在忙的那个子 agent，恰好是那个数看不见的。一轮处在
    模型步骤里时，现在算一份负载，而且**只在没有验证点在飞时**算（在飞的验证点
    已经数过了 —— 数两遍就是凭空造 agent）。这个数随行的单位标签也照实改了。
  - **一个计划两把钟。** 状态栏写的是 execution 块自己的时长（「2m 4s」），
    而旁边的 phase 行写的是计划时钟（「已运行 1 小时 19 分」）。现在两处读的都是
    计划状态里本来就带着的那把计划时钟（`progress_view.runtime`）—— 一个读数，
    两处显示，也就没有第二把钟可漂。
  - **「⚖️ 正在复核验证结论 `[-]`」。** 判定心跳属于**轮次**，轮次日志给它写的
    是 `"-"` —— 而 `"-"` 不是验证点的 id，于是那行标签点名了一条并不存在的验证点，
    操作者去找一条叫 `VP-` 的验证点。现在它读作「没有验证点」，标签只说它撑得住的话。
  - **「📜 最近完成的 VP」列的是最后三条，不是最近判出的三条。** 完成列表带着的是
    裁决表的**写入顺序**（那份顺序是别的消费者的契约，不动它），于是「最后 3 个」
    不是「最近判出的 3 个」（现场那一轮列的是 07:00、07:08、07:19，而它最近判出的
    是 08:26、08:31、09:45）。现在这三行是**最近判出的三条**（`verdict_recorded_at`），
    没有时间戳的条目排在最后，并保持它原来的次序。

- **结束的计划不是还在验证，而它的计时器会停
  （`backend/plan_state.py`、`backend/state_authority.py`、
  `backend/plan_status.py`、`backend/routes/verification.py`、
  `backend/routes/plans.py`）。**
  2026-12-27，两条线上计划带着同一个形状：相位写着 `failed` ——
  执行器的 provider 链在 18:52 挂了 —— 而 `plan_verification` 那一行
  还写着 `running`，来自早就没了的一轮。于是每个照抄那一行的读者都在
  报一轮并不存在的验证；而这条计划的时长只要有人轮询就一直涨，卡片上
  那个数字于是不再说明任何事。
  **写侧把那一行收掉，与相位在同一个事务里落地。** 所有写终态相位的
  路径都走同一扇门 —— 状态权威 —— 而那扇门现在会收掉一行仍在声称
  「有一轮活着」的验证行：裁决与相位要么一起落地、要么一起不落地，
  这正是阶段收尾一直承诺的事。以失败结束的计划把它那一轮收成
  `failed`；被停下或被收起来的计划收成 `loop_stopped`；停止原因说的是
  哪一种（`plan_failed`、`plan_stopped`、`plan_archived`）。这条规则在
  三个地方刻意关死：不是结局的转移（重新排队、进入验证子机器）什么也
  不收；已经带着裁决的行原封不动（那个裁决归验证自己的写者管）；还在
  飞的那一轮绝不由别人替它收尾。
  **读侧修好盘上已经陈旧的行，** 不写数据库：处于终态相位的计划报出
  它那一行本该带的裁决 —— 状态接口的顶层字段、嵌套的 `verification`
  段，以及摘要里的 `state.verification` 块。两侧用同一条规则，所以一次
  读与一次写不会对同一条计划说出两个答案。
  **而且计时器会停。** `progress_view.runtime.elapsed_sec` 现在是拿
  「计划结束的那一刻」量的 —— 路由行自己的最后写入戳，由快照以
  `terminal_at` 带出来 —— 于是两天前挂掉的计划报出的是它花掉的时长，
  而不是操作者上次看它之后过去了多久。还在进行中的计划照旧继续走表。
- **计划停下来或者跑完，改的是它已经有的那张卡；只有**重新启动**的计划才
  弹新卡（`backend/notifications/feishu_notifier.py`）。**
  2026-12-27 操作员看着聊天说：「如果说某个plan停止了，它也会弹个新卡片。
  但是我不太希望它弹个新卡片。但如果它重新启动了，我倒希望它弹个新卡片。
  这样的话就可以保证我在最下面就可以刷到正在运行的plan」—— 停掉的计划会
  弹一张**新卡**，操作员不要这个；而重新启动的计划就该弹一张，这样
  **正在跑**的那个计划正好在聊天最下面。
  终态相位以前会**旋转**卡片：把记下来的 message id 清掉，于是下一次推送
  走「还没有 message id」那条路，在聊天最下面发一张新的。
  **终态不再旋转任何东西。** 它只**记下**这次结束（`last_terminal_phase`），
  而聊天里已经有的那张卡被**就地改写**成终态（`update_message`；Telegram
  那面改的是它已经发出去的那条消息）。卡片留在原来的位置，聊天里不再多出
  第二张卡。
  **只有重新启动才配得上一张新卡。** 区分这两者的就是那份结束记录：执行
  巡检看到 `started_at` 变了，只有在上一轮**真的结束**时
  （`completed` / `failed` / `stopped` / `postprocess_failed` /
  `archived`）才旋转卡片 —— `verification_failed` 之后的修复轮是同一轮工作
  在继续，所以它留着那张卡。
  **终态卡不再被节流吞掉。** 旋转以前同时就是一次 bypass，现在不是了，
  所以落在 min_interval 窗口里的终态更新会被**延后**
  （`pending_kinds` / `pending_phase`），在后面的 tick 补推 —— 它不会
  凭空消失，而且补推的是**改旧卡**，不是再发一张。

- **合并审计在跑的时候，卡片就说合并审计在跑
  （`backend/verification_agent.py`、`backend/routes/verification.py`）。**
  2026-12-27，HITL 计划的一个验证轮在合并审计里待了十五分钟 ——
  十二个合并，一个一个送模型，每个两分钟到四十分钟 —— 而卡片从头到尾
  说的是「📋 正在编排本轮验证点」。操作者问「卡在编排验证点，已经停了很久
  了？」。它并没有停：它在做一轮里最费钱的一件事，而卡片说不出来。
  轮日志里记着合并审计**通过了**，却从来没记着它**开始了**，所以读日志的
  那一方没有东西可以命名，只能退回唯一有的那个标签 —— 而那个标签说的是
  这一轮正在编排验证点。
  **现在合并审计会说自己开始了**（`merge_audit_started`），而且是在**去问
  模型之前**就说 —— 问模型才是慢的那一段，事后再写的事件命名的窗口已经
  过去了。事件带上那个合并（`merge_sha`）和有多少个文件在等着复核
  （`flagged_count`），但不带文件清单：轮日志会轮转、会被轮询读，把每个
  路径都列进去，等于让每一个读者都去读一遍清单。
  进度接口是从它**本来就在做的那一遍**扫描里把这个事件读出来的 —— 不对
  那个动辄几十兆的日志做第二次解析 —— 并且给这一步命名：「🔎 正在合并
  审计」，带上那个合并的短 sha 和待审文件数。
  **只有真的要花模型时间的合并才会被报出来。** 合并结果就是它那两边之一
  的、在这个 HEAD 上已经复核过的、文件与上次结论相比没有变化的 —— 这些
  一个事件都不写：没有审计在跑，卡片就不能说有一个在跑。

- **执行结束了，不是「执行器暂时空闲」（`backend/execution_logger.py`、
  `backend/notifications/cards.py`）。**
  写着「⏸ 执行器暂时空闲（刚完成上一单元）」的卡片，说的是**两个工作单元
  之间**的那道缝 —— 精化器刚改完任务列表，执行器还没领下一个单元，而下一个
  单元是会来的。一次运行的终止事件不是那道缝：它后面什么都没有，直到下一轮
  运行开始。这两件事此前归在同一个 kind 里，于是跑完的运行也渲染成那道缝的
  说法，而跟着那道说法走的计时器是从终止事件起算、且永远不会停 —— 卡片于是
  宣称执行器在等它的下一个单元，等了卡片挂着的那么久。
  **终止事件现在有自己的 kind**（`ended`），跑完的运行不再渲染任何活动行：
  没有当前任务可以点名，而「任务执行状态」那条进度条已经说明这次运行结束了。
  交接那道缝原封不动 —— **一次运行内部**两个单元之间仍然是一道真的缝，卡片
  仍然说「暂时空闲」，也仍然带着那个告诉运维它等了多久的计时器。
  `current_activity` 的形状不变（`kind`、`started_at`、`task_id`、`event`、
  `detail`），所以状态端点读它的方式和以前一样；运行结束时通知器的监听指纹会
  动 —— 正是这一动，把那张写着错话术的卡片换掉。
- **验证点只有在当前这一轮里跑着的时候，才显示成「正在验证」
  （`backend/routes/verification.py`）。**
  2026-12-27 操作者发现一张卡片的「当前验证 VP」里列着一个好几天没跑过的
  验证点 —— 另一张卡片列着 21 个，而那时正在跑的那一轮**一个验证点都没开始**。
  那个「正在跑」的集合是从这个计划**历史上所有**轮次日志里扫出来的：只要某个
  验证点曾经写过一条 `vp_start`，而它当前的裁决又不是 PASSED / FAILED / SKIPPED，
  它就一直显示成正在跑。DEFERRED 的裁决不进任何终态桶，所以一个在早先那轮被
  延后的验证点，就是一个永远显示成正在跑的验证点。
  现在这个集合是**当前这一轮**的：最新一轮日志里有 `vp_start`、还没有
  `vp_complete` 的那些验证点 —— `_read_latest_round_state` 早就在读这个了。
  在早先那轮起过的验证点回到 pending，`counts.in_progress` 只数真正在飞的那些。
  陈旧的集合还有第二个后果：`_verification_round_activity` 拿到一个非空的
  「在跑」集合时回答「什么都没有」—— 于是一个陈旧的 id 就把这一轮的小步骤
  抹掉了，卡片退回到一句什么都不指的「验证中」。陈旧 id 没了，小步骤又说得出来
  了 —— 它就是同一份载荷里的 `activity` 字段。
  日志轮转照旧读得到：被轮转挪进副本里的 `vp_start`，仍然是一个正在跑的验证点。
- **调度面板的快照时间戳按操作者自己的钟读
  （`frontend/app.js`、
  `frontend-dom/tests/dom/scheduler-snapshot-clock.test.mjs`）。**
  2026-12-27 操作者指着调度视图右上角的「快照」：上面写的是
  `2026-12-27T09:48:55Z` —— 服务器那个 UTC 戳**原样**上了屏，比每一个
  在格林尼治以东读面板的人自己的钟**慢了八个小时**。服务器写的是 UTC
  （线上格式一律是 UTC），可读面板的人读的是**自己的**钟；戳要是原样印
  出来，就得由读者自己先做一遍减法，才敢信它。
  现在这个戳由 `schedulerLocalTime()` 画 —— 画「收尾」那一行时间的
  **同一个** helper —— 于是面板的这两个角落说的是同一类事实、用的也是
  同一种说法。线上那个值不变：`generated_at` 仍然是 UTC ISO-8601，
  只有显示这一层做了换算。
  **读不出来的戳是破折号，不是原串。** 解析不了的戳，它的原串是一个
  不属于任何时区的时间；破折号说的是「服务器没说」，而不是假装说过。
  这条契约被钉了两处。
  `frontend-dom/tests/dom/scheduler-snapshot-clock.test.mjs` 读的是面板画出来的那串
  时间，并把读者所在的时区钉死，所以在一台自己就是 UTC 的机器上也能证明换算真的
  发生了。
  `backend/tests/e2e/plan_scheduler/test_scheduler_operator_e2e.py` 此前是从面板自己的
  文字上取那一刻 —— 而那串文字现在是一段本地读数，不是它能解析的戳；它改为从
  「面板被喂到的那份模型」取那一刻 —— 也就是面板画过的那个戳，只不过是 UTC 的写法。

- **状态在动的时候，调度读模型与计划详情不再被每一个轮询请求同步重建
  （`backend/routes/scheduler.py`、`frontend/app.js`、
  `frontend/index.html`）。**
  2026-12-26 操作者点开正在跑的 plan 的详情页，十几秒才出来。读模型的缓存
  此前会在状态库的指纹一变就把文档丢掉 —— 而验证轮跑起来时那个指纹**每秒都在
  变**：状态库是整个安装共用的，验证轮写它的时候对**每个**计划都是「变了」。于是
  每个轮询都撞上「状态变了」，在**自己所在的请求线程**里同步重建整份读模型：六个
  标签页每 5 秒一轮，就是同时六次重建（机器负载高时每次 30–70 秒），40 个令牌的
  线程池被「算同一份文档」的请求占满，计划的 status、计划的 detail、连 `/health`
  都排在它们后面。
  **新鲜度现在只看文档的年龄。** TTL 内原样发出；超过 TTL 也是**立刻**发出旧文档，
  外加一个后台线程去重建 —— 也就是缓存本来就有的 stale-while-revalidate 答案。
  写后读不靠指纹：每条写路径都会把缓存丢掉，所以写之后的下一次读手上没有文档可
  发，只能重建 —— 写在下一次读里立刻可见。
  计划详情走同一条规则：状态变了的答案按它的**年龄**发出去，过了 TTL 就在请求背后
  重建。
  **前端的轮询也不再堆积。** `refreshScheduler()` 现在会跳过上一轮还没跑完时到达的
  那一次 tick：正在跑的那一轮落地时照样会画，再多一次读只是多一个请求，而它落地
  时更晚。

- **provider 拒绝续会话时，不再把会话扔掉（`backend/coding_tool.py`）。**
  2026-12-24，一个 repair 轮次正在续会话，provider 回了 `429`（套餐用量
  上限），机制**确实**切了 provider —— 但切过去的路上**开了新会话**：
  上下文被丢给了本来能接着干的那家 provider。
  根因是一个 catch-all：`_resume_or_fresh_session` 把**每一次**续会话失败
  都当成「续会话没成」，然后用新会话 + 重发整段 prompt 来回答。上层的
  provider 回退处理器其实早就有正确答案 —— 排除拒绝的那家、用**同一个
  session id** 重新派发 —— 只是 catch-all 抢先了。
  属于 **provider** 的失败（容量拒绝、配额拒绝、速率限制、5xx）不再用新
  会话回答：它被抛回上层，链上的下一家 provider 拿到的是对**失败那一次
  所用 id** 的 `--resume`。provider 连续拒绝时，链会继续往下走，始终是那
  一个会话；只有链上再没有 provider 可用时，拒绝才作为失败上报给调用方。
  属于**会话**的失败（transcript 没了、id 是 CLI 从没听过的、会话被 prune）
  仍然降级为新会话，并把任务书带过去 —— 没有哪家 provider 有那个会话。
  判断用的是仓库自己的分类（`is_capacity_error`、`_classify_provider_failure`，
  以及新增的 `_resume_failure_is_provider_side`），所以「这是不是 provider 的
  错」只有一个答案，不是两张表。

- **已经结束的计划不会再收到第二张写着「失败」的卡片
  （`backend/routes/plans.py`、`backend/plan_status.py`、
  `backend/notifications/cards.py`）。**
  2026-12-24，一个刚通过验证轮的计划被通报了两次：先是「✅ 验证通过」，
  几秒后又来一张「❌ 失败」—— 而那时计划早已结束、结论就是 PASSED。
  根因是卡片读的那份计数。`GET /api/plan/{id}/summary` 把任务分进五个桶
  —— `completed` / `failed` / `pending` / `in_progress` —— 而 `skipped`
  **不在其中**：一个被**有意跳过**的任务既不进任何桶，却仍然被算进 `total`。
  卡片的终态分支问的是「`completed + failed + skipped` 是否已经不小于
  `total`」，答案是「否」—— 那就是失败标签。
  **现在 `skipped` 是自己的桶**，`total` 则是被计入的任务数。
  同一个接口此前还把「这个计划永远不会跑」的行（`superseded`——活已经交给
  别的任务；`voided`——前提被撤销）当成工作来计数：它们不进任何桶，却仍然
  算在 `total` 里，于是计划显示成「149/150 完成」。现在这些行不再进
  `total`——这正是状态接口一直以来的口径——两个接口不会再对同一个计划给出
  不同答案。计数本身收拢成一个函数（`plan_status.count_task_statuses`），
  两个接口都调它。
  卡片丢弃死账本行的动作（`cards.drop_terminal_db_orphans`）也一并修正：
  计数里本来就没有的行不会被第二次从 `total` 里减掉 —— 那样会让 total
  低于计数所描述的行数。

- **一个结局现在只对应一张卡片
  （`backend/notifications/feishu_notifier.py`）。**
  一个通过验证轮、又没有收尾阶段的计划，会先被写成 `verification_passed`、
  再被写成 `completed`——而这两个都是终态相位，于是卡片旋转了两次，
  同一个结局让运维收到了两张新卡。`verification_passed` 是这一轮结束的
  **一个阶段**（这也是它被刻意排除在 `RUN_ENDED_PHASES` 之外的原因），
  `completed` 才是这一轮结束本身。当计划从一个直接走到另一个时，它们是
  **同一个结局**：消息 id 保留，聊天底部那张卡就地改写，而不是再发一张。
  **有**收尾阶段的计划不受影响——它会经过 `post_processing`，那不是终态、
  会清掉已记录的结局，所以它的 `completed` 是新结局，仍然会拿到自己那张卡。

- **已经收尾的计划不会再被恢复逻辑重新排队、也不会被误 reopen
  （`backend/verification_loop.py`、`backend/routes/verification.py`、
  `backend/server.py`）。**
  开机恢复在重新排队关机 checkpoint 前先读计划相位，相位读不出来时按失败关闭
  处理；只有 `verification_running` / `verification_repairing` /
  `verification_rerunning` / `queued` 允许重新排队，终态计划不再被当作恢复中的
  运行行加载。相位落到 `completed` 时，仍非终态的 `plan_verification` 行会按
  语义结论收尾，不再一直挂成运行中。`reset_rounds` 与 `start` 对 `completed` /
  `archived` 计划默认返回 409 `plan_completed`，只有在显式发送
  `reopen_completed=true` 时才放行；准入判断与路由 CAS 里那条无条件的
  `completed` 来源相位已移除。

- **跨轮交接不再把需要的轮次扔掉（`backend/routes/verification.py`）。**
  飞书卡片每一轮都显示「复用判断：复用 0 条」，每一轮验证点都被重新派了一遍。
  根因在**交接**这一侧，不在复用判据：`routes.verification._write_worker_resume_verdicts`
  把轮次号**大于**当前轮的结论全部丢掉，理由是「比当前轮晚就不是更早的结论」。
  轮次计数器一旦被重置，这个假设就不成立了：`reset_rounds` 把计数器拨回 1，
  而第 2、3、4 轮还在盘上 —— 那些结论**就是**更早跑出来的，轮号大只说明计数器
  被重置过。2026-12-24 的 content-hub 现场就是这个形状：`reuse_preflight_judged`
  报的是 `round=1, prev_round=0, counts={total: 50, reused: 0, rerun: 50}`，
  每一条都判成 `no_previous_round`；而 `plan_verification.verdicts` 里躺着 243 条
  历史结论（第 1–4 轮，第 3、4 轮各 42 条 PASSED）。交接在把第 2、3、4 轮交给
  worker 的路上就把它们丢了，worker 的跨轮历史于是是空的，执行器的轮次作用域表
  里只剩本轮那一个桶。
  执行器那一侧的候选轮次自 2026-12-23 起早就是「**除本轮之外的每一轮**」，
  按轮号从高到低扫；交接侧现在与它**同一口径**。轮次读不出来的仍然跳过（分不
  出它属于哪一轮），本轮自己的结论在 fresh 轮仍然不给（续跑仍然给），其余
  每一轮 —— 轮号比本轮小**或**比本轮大 —— 全部交出去，各自保留原来的轮次戳与
  同轮最新一条。

- **计划详情页的「验证进度」与飞书卡片说同一件事
  （`frontend/app.js`、`frontend/index.html`）。**
  2026-12-22 运营反馈：页面的进展不如飞书卡片完整 —— 页面只有三个 badge 的进度
  条，加九十一个图标全是同一个圆点的验证点；卡片却有当前轮次、正在验证的 VP、
  带计数的总进度条、当前并行验证列表、最近完成的 VP 和复用判断。
  **页面现在画的是卡片自己的那一块** —— 计划详情文档里的 `verification` 段，与
  飞书卡片出自同一个 builder —— 而不是自己另写一条进度条。「总进度」只有一份
  措辞，就是卡片那份。
  **每个验证点画的是它的轮次给它的图标**（completed → ✅、running → 🔄、
  failed → ❌、skipped → ⏭、pending → ⏳）：点清单是计划自己的定义，状态属于
  轮次，两者按 id 合起来。

- **末位是 0 的计数是计数，不是零
  （`backend/notifications/cards.py`）。**
  2026-12-22 运营反馈：飞书卡片与调度页在同一个验证轮上对不上 —— 页面说得出
  已经过了多少个验证点，卡片对这件事却什么都没说。卡片的进度条过滤掉了所有
  末位字符是 "0" 的计数：于是计数 70 **一个**完成计数都不渲染，在跑计数 30
  同样不渲染。过滤现在问的是**计数本身**：真正的零仍然隐藏（`⏭0`、`📋0` 不
  出现），只是末位是 0 的计数（10、20、30、70、80……）照常显示。
  **卡片与页面读的是同一个 builder**，所以这是一次**同源修正**：两个界面再也不会
  在计数上各说各话。

- **卡片跟住验证轮，而不是等五分钟
  （`backend/notifications/feishu_notifier.py`）。**
  2026-12-22 同一个验证轮暴露了另一半的差距：页面一个一个地数着验证点过去，
  卡片却要晚好几分钟才追上。通知器里唯一的进度 watch 看的是**执行器**的状态：
  验证轮跑起来的时候执行器是闲的（轮次在判 verdict、在跑验证点），那份状态不动，
  于是没有刷新被排上，卡片就一直停在轮次上一次画的内容，直到 stale watchdog
  五分钟后重画一遍。**新的 watch 盯的是轮次自己的进度**
  （`/api/verification/{id}/progress` —— 卡片就是拿它渲染的），它一动就排一次刷新：
  卡片的延迟由通知器的最小间隔（60 秒）兜底，而不是 watchdog 的五分钟。
  这同样是**同源修正**：watch 读的就是卡片渲染的那个端点，卡片不可能显示一个端点
  已经走过去的轮次。

- **调度读路径不再把同一份状态反复读一遍
  （`backend/process_ledger.py`、`backend/plan_scheduler/engine.py`、
  `backend/plan_scheduler/capacity.py`、`backend/routes/scheduler.py`、
  `backend/routes/verification.py`、
  `backend/state_machine/repositories/verification_repository.py`、
  `backend/server.py`）。**
  2026-12-19，面板的轮询跑赢了它等的那个答案：最大的几个计划的进程账本有
  45MB，而每次读都把整个文件逐行解一遍；一次快照要读三遍计划事实（队列里
  每多一个等待计划就再读一遍）；`/api/scheduler/state` 由「发现缓存过期的那
  个请求」自己重建（12–57s）；`/api/plans` 的缓存只有 2 秒，而侧栏每 30 秒
  轮询一次 —— 于是侧栏永远吃不到缓存。
  **账本的 fold 现在是往前带的**：只读上次之后追加的字节；被「改写」而不是
  「追加」的账本会从头再读一遍。**一次快照只读一遍计划事实**，把答案交给
  计数、运行视图和队列。**过期的读模型立刻发出去**，由它自己的线程重建；而
  **状态已经变了**的读模型仍由发现它的那次请求重建 —— 所以写之后的下一次读
  就能看到新值。**`/api/plans` 的缓存改成侧栏自己的轮询周期**，
  `/api/scheduler/plan/{id}/detail` 也加了缓存。**验证进度只读一遍那一行**，
  轮次日志的扫描在日志没动时就沿用上一次的结果。
  在 48MB 的账本上实测：整文件 fold 每次 1.22s；往前带的 fold 是 1.5ms，
  追加之后 2.4ms（读 490 字节，而不是 48MB）。

- **配额恢复只听 routing 表点名的 provider，配额判定也会记下各 provider 当时的读数
  （`backend/provider_routing.py`、`backend/quota_resume.py`、
  `backend/provider_order.py`、`backend/capacity_wait.py`、
  `backend/coding_tool.py`、`backend/verification_worker.py`、
  `backend/verification_loop.py`、`backend/routes/verification.py`、
  `backend/agent.py`、`backend/quota_watchdog.py`）。**
  2026-12-19，MiniMax 适配计划的验证轮整夜在「配额停驻 → 被复活 → 再撞墙」里
  转圈，大约每 25 秒一轮，直到窗口真的关上。
  **恢复判定问的是整台机器。** sweep 要回答的是「配额窗口重新开了吗」，而它拿
  **整张** quota_map 来判 —— 那正是 CC Switch 的 `/api/usage` 返回的东西，覆盖的
  是这台机器上的所有 provider，而不是本产品的机队。DeepSeek、Kimi、Zhipu 都在
  这份读数里，却不在 `provider_routing.yaml` 的**任何**一档里，所以它们永远
  「未耗尽」，于是窗口永远读作「已开」，于是刚停驻的计划被直接复活回它刚撞上
  的那堵墙。routing 表是一张白名单，表里没点名的 provider 本来就不该替我们的
  配额作证。`provider_routing.routed_provider_names()` 现在回答「表点名了谁」——
  取**所有**档的并集，而不是只有 scene 恰好引用到的那几档 —— 而
  `quota_resume.quota_recovered()` 只统计这些 provider 的读数。**没有** routing
  表的部署走的是不分档的 legacy 路径，整张表对它而言就是机队：那种情况下旧的
  整表判定照旧成立，而且 sweep 会把「我退回了整表判定」说出来。空答案绝不等于
  「永远不恢复」—— 那会把每一个停驻的计划永久吊死。
  **判定事后解释不了。** 配额耗尽事件只带 provider **名字**和等待时长，别的什么
  都没有：第二个 provider 是不是也空了，事实写下去之后就再也答不上来。
  `provider_order.quota_reading_snapshot()` 现在为每个 provider 生成一行 JSON-safe
  的读数 —— 是否耗尽、剩余百分比、是哪一档触发的闸门、什么时候重置、有没有表可
  读 —— 这些行跟着判定一起走：跟着类型化信号、跟着
  `verification_round_quota_exhausted` fact、跟着验证停驻日志行、跟着 agent 的
  `waiting_for_quota` marker，也跟着配额看门狗自己的探针事件 —— 在那里，判定还没
  把读数收窄之前，原始读数仍然看得见。这些读数还**跨过了进程边界**：子进程没法
  在父进程里抛异常，只能用一条 fact 把话说完，父进程再从那条 fact 把类型化信号
  重建出来 —— 而重建时把读数丢掉，就等于停驻时把证据扔了，那正是这次事故真正
  留下的缺口。
- **存活探针在 worker 都忙的时候也答得上，调度读模型只算一次
  （`backend/server.py`、`backend/routes/scheduler.py`）。**
  2026-12-18，`:8000` 上的后端有 1 小时 45 分钟答不上任何请求。操作者面板
  每 5 秒轮询一次 `GET /api/scheduler/state`，而每一次轮询都从头重算整份读
  模型 —— engine 的 snapshot 要走一遍计划表、读每个活计划的验证进度、还要
  解析 process ledger。一次快照比轮询周期还慢，于是轮询越堆越多：同一时刻
  有 37 个 worker 线程待在读模型里，每一个都在算**同一份**文档，而 Starlette
  交给同步 handler 的线程池 40 个 token 就此占满。`/health` 恰好是同步
  handler，于是它排在这些请求后面 —— 唯一能说明进程还活着的那个端点，在进程
  明摆着还活着的时候答不上来。
  两处改动终结了这件事。`/health` 与 `/api/health` 现在是 `async def`，它们
  根本不需要线程，所有 worker 都忙的时候也答得上；返回体一字未改。而
  `GET /api/scheduler/state` 会把读模型留 5 秒 —— 就是面板自己的轮询周期 ——
  过期之后**只有**一个请求会去重算：其余请求立刻拿到手上那份，不为新的那份
  排队；在重算进行期间到达的请求则等它算完，拿到**它**的结果，而不是自己再
  算一遍。读模型是状态的函数，状态住在状态库里，所以状态库是缓存键的一部分：
  改动了状态的写，下一次读立刻看得见；写路径自己（一次提升、一次相位迁移、
  一次被提出或被回答的决策）也会把缓存的读模型丢掉。答出来的还是同一份文档，
  键还是那些键，值还是那些值；变的只是它被算了几次。新增的
  `backend/tests/api/test_health_endpoint_async.py` 与
  `backend/tests/api/plan_scheduler/test_scheduler_state_cache.py` 把这些都钉住：
  线程池 token 全部占满时探针照样答、12 个并发请求只算一份读模型、过期文档
  不等新文档就发出去、以及写之后下一次读立刻看得见。
- **卡住的验证轮现在会说它卡在哪一步
  （`backend/verification_round_stage.py`、`backend/verification_loop.py`）。**
  父进程只要还在等这一轮，就一直持有 waiter claim；看门狗的 delegated 分支
  读到这个 claim 就当作「父进程正在判这一轮」，于是保持沉默 —— 这是设计，
  因为收尾的判定权属于父进程。后果是：父进程卡在轮次里时**没人看得见** ——
  没有东西说它停在哪一步，也没有东西说它那些线程的栈长什么样。
  新模块在轮次推进时记录它当前停在哪一步 —— 阶段名、进入这一步的时刻、
  所属 pid —— 落在计划目录旁边的 sidecar
  （`.verification_round_stage.json`，原子写）里，也落在一个内存注册表里。
  轮次的各个步骤在 `backend/routes/verification.py` 里打点（拉起 worker →
  等 worker 退出 → 记录退出码 → 泵事实 → 落 verdict → 落进度 → 落结果 →
  释放沙箱 → 释放 claim），派发之后的判定段在 `backend/verification_loop.py`
  里打点（各 blocked 检查 → 等开放决策 → 失败历史对账 → 轮次条件判定）。
  每落一条 verdict 都单独打点，所以「十条里第三条卡住」会被读成那一条 verdict
  卡住，而不是「循环慢」。心跳 tick（`backend/server.py`）现在会问注册表：
  有没有哪个阶段超过阈值（默认 900 秒，可用 `PDT_VERIFICATION_STAGE_STALL_SECONDS`
  覆盖）没动过；有的话就打一条告警，并把**所有**线程的栈 dump 到
  `<plan_dir>/logs/verification_stage_stuck_<时间戳>.txt`。「等人」那个阶段
  是豁免的 —— 那个等待本来就该久。这里**不判定任何东西**：看门狗的阶梯、waiter
  claim、轮次自己的结论都没动，而且打点**永不抛异常** —— 写不下去的 sidecar
  不会拖住它所描述的那一轮。新增的
  `backend/tests/unit/test_verification_round_stage.py` 钉住阶段顺序、
  逐条 verdict 的时钟、同一处卡死只报一次，以及线程栈 dump。
- **SIGTERM 现在以有界、有序的方式结束后端：排空有界、关闭检查点写在排空之前、
  取消之后等处理线程收尾（`backend/server.py`）。** 2026-12-16，`:8000` 上的
  一次重启停在 uvicorn 的 `INFO: Waiting for connections to close. (CTRL+C to
  force quit)`，始终没有走到 `[server_lifecycle] shutdown begin` —— lifespan 的
  `finally` 从未运行，关闭检查点没有落盘，最后由 supervisor 的 SIGKILL 收场。
  这个挂起由三件事叠成：`uvicorn.Config` 没有传
  `timeout_graceful_shutdown`，uvicorn 于是无限等待仍然打开的连接（飞书通知
  线程的 HTTP 自调用占着一条）；检查点原本由 lifespan 的 `finally` 写，而
  uvicorn 只有在排空之后才走到那里 —— 排空恰恰就是检查点的代价；并且所有路由
  handler 都是同步 `def`，FastAPI 在线程池里跑它，uvicorn 超时取消的是请求
  task，而 `CancelledError` 抛在等待方、线程里的 handler 仍在跑，所以清理
  曾经与一个还在写的 handler 并行。现在排空有界
  （`GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS`），检查点那一趟由新的 `_PdtServer`
  子类**先行**执行 —— 恢复点先落盘，再开始排空 —— 并且在途的 handler 线程在
  **工作线程里**计数，在关闭拆掉任何东西之前有界等待
  （`HANDLER_SETTLE_TIMEOUT_SECONDS`）。新增的
  `backend/tests/unit/test_shutdown_ordering.py` 把这三条都钉住，其中包括
  「取消请求 task 不会把它的 handler 记成已结束」。
- **通知线程不再通过 HTTP 调用本后端自己的 API
  （`backend/notifications/plan_dir_resolver.py`）。** 通知 worker 读取计划状态
  的四个 fetch —— `fetch_plan_status`、`fetch_summary`、
  `fetch_execution_progress`、`fetch_verification_progress` —— 过去是向
  `http://127.0.0.1:8000` 要答案，再从 socket 上把答案收回来：同一个守护进程
  调用自己，而这条请求会排在它正在汇报的那批工作后面。2026-12-16 的一次 :8000
  重启里，uvicorn 停在 `Waiting for connections to close.`，等的就是通知线程
  对自己进程发出的那几条请求。现在这四个 fetch **在同进程内**直接调用提供同一
  份响应的处理函数 —— 没有 socket、没有排队，重启时也没有任何请求需要等待。
  调用方看到的契约没有变（读得到计划就给处理函数返回的那份 dict；「计划不存在」、
  「验证还没开始」、任何非 200、任何失败一律给 `None`，且绝不抛异常）；`base_url`
  形参仍然保留，所以调用点一个都不用改。新增的
  `backend/tests/unit/notifications/test_plan_dir_resolver_in_process.py` 用真实
  处理函数钉住这些答案；`backend/tests/unit/test_notifier_satisfies_request_guard.py`
  原本钉的是相反的契约（通知线程是受守卫的 `/api/*` 面的客户端，所以必须带
  请求守卫头），现在钉的是「通知线程根本不开 socket」。

- **worker 线程的结果在回传途中丢失时，验证 attempt 不再挂住
  （`backend/verification_subagent.py`）。** `asyncio.to_thread` 通过
  `call_soon_threadsafe` 把 worker 的结果交回事件循环；这条唤醒一旦丢失，
  等待方就会一直坐到 work clock（约 13 分钟）耗尽，而不是失败 —— 这正是
  2026-12-14 那次 CI 在 `Unit tests (root-4)` 里被 pytest 的 60 秒超时杀掉
  的形状。现在结果先放进一个普通 future，由事件循环按自己的定时节拍来取，
  唤醒丢失只值一个轮询间隔，而不是整份预算；`StopIteration` /
  `GeneratorExit` 一律归一成 `RuntimeError`；worker 死了却没留下结果时，
  future 也会带着错误收尾而不是空转。新增的
  `backend/tests/unit/test_worker_result_delivery.py` 钉住这三条，并以
  `asyncio.to_thread` 作对照组：同样丢掉唤醒时它必须仍然超时。

- **看门狗不再收割父进程正在等待的验证轮次，被拒绝的修复派发也不再被读成终态
  （`backend/verification_loop.py`）。** 2026-12-16，一个计划最终停在
  `phase=completed`，而它的验证状态是 `failed`、两个修复任务还在排队。这条链
  上有两个环节：看门狗的 legacy 通道把父进程已经认领、并且还在睡着的委派轮次
  提前收割了 —— 写下的结束语来自一份没人评判过的报告；随后那次被判为 stale
  而遭拒的修复派发没有把 outcome 标成拒绝，outcome 仍是终态，于是调用方把
  这次拒绝读成了判决，把计划的 `executing` 阶段提升成了 `completed`。
  现在 `_lazy_check_verification` 在收割之前会先问一句「父进程是否在等这一轮」
  （与看门狗 tick 本来就有的那道守卫同一条规则），而 stale 拒绝会把 outcome
  标成 `refused` —— 拒绝既没有派发也没有下结论，就不该读成判决。新增的
  `backend/tests/unit/test_verification_reap_respects_waiter.py` 用看门狗自己的
  tick 与派发器的拒绝，把这两个决定都驱动了一遍。

- **同一次修复生成失败只问一条问题，而失败计划的复盘不再是一条要人确认的决策
  （`backend/verification_loop.py`、`backend/verification/orchestrator.py`、
  `backend/failure_review.py`）。**
  2026-12-22 实测：一轮修复任务生成回来的回复解析不了，于是针对**这一条**回复
  问了 **4** 个问题 —— orchestrator 的内容问题（按归属分组，所以一条既点名了某个
  点、又说了些无法归属的内容的回复会产生两个）、循环里的「修复不可用」问题、
  循环里的死胡同问题、循环里的预算用尽问题。四个问题给的是同一套四个答案，操作
  员在同一秒里被递了四遍同一个问题。这四个提问点是**同一个事件**（修复任务生成
  留下了没人能变成修复任务的内容）的四个视角，所以这个事件现在只问**一次**：
  那条问题还开着（`pending` / `paused`）时，其余视角不再建决策、也不再发消息。
  留下来的那一条把四者合起来的东西都留着：模型自己的话（每一段都留着 —— 无论能
  不能归属到某个点，一段都不丢）、还等着修的失败验证点清单，以及同样那四个答案。
  预算那条尾巴现在带着失败生成发生的那一轮，于是「同一轮」是事实而不是猜测。
  **失败计划的复盘不再是一条决策。** 它以前是一条 `strict`、只有一个 `ack` 选项、
  没有期限的待答决策：它不需要人做任何事，却在面板上留下一条
  「⏳ HITL 决策待处理 … 选项 1) ack」，把计划的调度挡在后面，而且 —— 因为回答
  一条非终局决策会把计划重新排队 —— 回答它还会把一个已经失败的计划重新跑起来。
  现在通告只写一条**记录**：`failure_review.json` 旁路文件照样带着问题与建议，
  计划详情页与只读端点照样看得到，库里没有决策行、没有消息、也没有答案可给。

### 判定语义变更
- **选中的用例全都已经在同一棵树上通过过的门禁，现在是成功而不是失败
  （`backend/pdt_test_outcome_plugin.py`、`backend/verification_ci_runner.py`）。**
  一次 pytest 什么都没收集到时，报的是「没收集到用例」，退出码 5。真的什么都没
  收集到时，这仍然是对的答案 —— 一个选不中任何用例的选择就是写错了，它仍然是写
  错了。**但一次「选中的用例全都早已在这棵树上通过过」的运行，是判出了东西的**：
  这些用例早先在这棵树上通过过，计划的账本记着这件事。这样的运行现在退出 0，
  读作 PASSED，而不是失败在一个「门禁什么都没判」的退出码上。
  **只改写这一个退出码。** 失败的运行仍然是失败，收集错误仍然是错误，一个用例
  都没选中的运行仍然退出 5 —— 所以门禁不可能靠「少选一点」变绿，红的门禁还是红。
||||||| 3ccf7c87

- **执行期审计现在自己判掉机械的那一半
  （`backend/execution_audit_gates.py`、`backend/agent.py`）。**
  执行期审计链里唯一起模型的就是这两个步骤，而它们都是 fail-open 的 —— 于是模型没
  看出来的缺陷，就直接进了仓库。现在跑在模型之前的规则是**判定，不是建议**：语法坏掉
  的文件、被掏空的测试文件、被文本桩顶替的二进制产物、答复里声称而仓库里根本没有的
  commit、以及只声称没展示、把验证推回给用户的答复，现在**根本不会去问模型**就被拒。
  **没变的是**：模型仍然判只有模型能判的那部分 —— 改动有没有做到 spec 要求的、答复
  有没有满足 spec。规则判的是形式（能不能解析、能不能收集、产物完不完整、声称存不
  存在），模型判的是意思。
  **失败方向是写下来的，不是暗示的。** 规则命中就拦 —— 任务回 `pending`、不写
  checkpoint commit。规则判不了就不拦：没有 git、没有基线、超时、文件读不到，任务
  照原样走下去。审计没有变成一堵墙，它只是变成了同一个答案、每次都以同样的方式被
  问一遍。
||||||| 307b493a
- **跨轮复用判据不再有「共享面」这一层
  （`backend/verification_round_scope.py`、`backend/verification_executor.py`）。**
  改到 `backend/prompts.py`、`backend/state_machine/`、CI 工作流或跑测试的脚本，
  以前会让**这一轮所有**结论都不复用 —— 不管那条结论判的是什么。那是范围判据
  **之外**另加的一条判据，而两套判据对「这条结论还成立吗」可能给出两个答案。
  一条与 `prompts.py` 毫无关系的验证点，凭什么被它作废？
  **现在判据只有范围这一份**：上一轮 PASSED、范围非空、变更集与那个范围不相交
  → 复用。共享面清单与 `shared_surface` 这个理由词全部删掉，替它传参的那一个入参
  也删了；`may_reuse` 与 `covers_missing_reason` 跟着少了这一个参数。
- **一条验证点的范围 = 它声明的 ∪ 它证据里点名的
  （`backend/verification_executor.py`）。**
  复用判据读的是**声明**的范围（`covers_paths`），而「这条结论还成立吗」那条判据
  读的是**并集**（声明 ∪ 证据引用到的路径）。一条结论，两种读法。现在两处都读
  `_verdict_scope_paths`，两个答案不会再分叉。
- **目录重新是合法范围，并且按这条验证点**点名**的文件收窄
  （`backend/verification_round_scope.py`、`backend/verification_agent.py`）。**
  2026-12-28 起 `covers_paths` 只接受具体文件：目录条目被读侧直接拒掉
  （`covers_missing:not_a_file`），生成端也判非法。于是目录范围**根本没法用** ——
  而「这条验证点管的是某个目录里的一部分」正是计划里最常见的那种范围。
  现在目录合法：它匹配它自己加上它下面的一切；新增的 `narrow_covers_paths` 会用
  这条验证点**自己写的文本**（`expected_result` / `title` / `description` /
  `evidence` / `reasons`）里**点名**的具体文件替换这条目录范围 —— 点得出就换，
  点不出说明它确实覆盖整个目录，目录条目原样保留。生成侧在落盘前先做这一次收窄。
- **验证子代理现在从更窄的一份阅读里作判定
  （`backend/verification_subagent.py`、`backend/verification_split_llm.py`、
  `backend/verification_plan_translator.py`）。**
  验证子代理的五个方法模板、计划翻译器与拆分规划器的提示，现在也带着与其它
  子 agent 同一份「效率要求」：只读当前判据需要的文件，只跑当前判据需要的
  测试，先跑确定性检查而不是花 token 通读。这条要求落到了**判决所依据的证据**
  是怎么被取出来的那一层，于是同一个判决现在可能建立在树上更窄的一片证据上。
  **被判定的东西一个字没改**：判据、判决形状，以及那些决定 PASS/FAIL 的函数
  都原样未动；这条要求自己也写着「精准优先于省」—— 判定仍然是判定器做的。
- **硬超时不再把这次尝试的活儿扔掉（`backend/agent.py`、`backend/task_workspace.py`）。**
  每次尝试都在项目树的**私有副本**里干活，而副本在尝试结束时就被删掉。于是撞上执行器
  一小时硬墙钟超时的任务，那一小时的活儿全部作废：同一 task 的下一次 attempt 又从项目
  HEAD 重做一遍同样的事。生产上两天里撞了 35 次硬超时，每一次在超时前都没有落过地。
  **现在重试之前先把副本提交掉，下一次 attempt 接着这份副本干。** 提交落在副本里 ——
  副本是独立的仓库 —— 所以项目树的历史一点没动，副本仍然在 task 结束时被删掉。副本的
  基线仍然是**第一次** attempt 的基线，于是被续上的那次 attempt 导出的改动集同时覆盖
  第一次和第二次的工作：超时那一小时花在哪儿，产物就到项目树里去，而不是被扔掉。
  副本里什么都没有时不提交 —— 空提交什么也不带 —— 也不续：下一次 attempt 拿一份
  「现在的项目」的新副本，那比一份过期的副本是更好的基线。副本提交失败但仍然留着这次
  attempt 的改动时，副本**会**被续上，并且这一轮会把它说出来。
- **执行器不再把「行号摘录形」的 `FILE:` 块当整份文件写回（`backend/agent.py`）。**
  `parse_files_from_response` 的正则把子 agent 最终回复里任何 `FILE: <path>` 围栏块当作
  整份文件内容，写盘前不做任何校验。一个修复子 agent 先用编辑工具把文件改对了，又在回复
  末尾按 executor 提示词输出 `FILE:` 块 —— 可块里不是整份文件，而是工具回显的
  `(line N) …` 行摘录（4 行 / 1 行）。框架把它原样覆写：`STATE.md` 278 行变 1 行、
  `critique.md` 490 行变 4 行，并随交付提交一路带下去。
  **现在遇到每一行非空白行都以 `(line N)` 开头的块就跳过**（`file_write_content_rejected`），
  正常整文件块与既有路径护栏都不动。
- **验证计划提示词补上「判据的写法」五条
  （`backend/prompts.py`、`backend/verification_plan_delta.py`）。**
  验证点的判据（`expected_result` 里逐条核对的那几句话）有三类写法在生产上
  反复咬人：一条 VP 已经照最新裁决改了口径（环门禁顶/左/右 gating、底弧只报告），
  同计划另一条 VP 还写着旧的四向 gating —— 两条判据互相矛盾；判据拿行号
  （`STATE.md:80`）当锚点，文件一改行号漂到 75-76，判据变成假缺陷；「与实现一致」
  既没有权威源也没有期望值，执行者无从判定。
  **提示词现在写死五条**：只写当前生效的口径（新裁决优先并注明出处，同一口径
  所有 VP 用同一种说法）、判据之间不得自相矛盾、gating 与信息项分开写、不用
  易漂的细节（行号 / docstring 措辞）作锚点、「与 X 一致」必须写出权威源 X 和
  期望值。生成计划（`VERIFICATION_PLAN_SYSTEM_PROMPT`）与增量新增判据
  （`DELTA_SYSTEM_PROMPT`）两处同步写进去。

- **跨轮复用现在由它覆盖的文件的内容支撑，不再只由提交区间支撑
  （`backend/verification_scope_fingerprint.py`、`backend/verification_executor.py`）。**
  「之前都校验过了，这一轮只是确认没改掉」 —— 旧判据用**提交区间**回答这句话
  （两个 commit 之间的 diff ∪ 脏文件）。那说的是*哪些文件被动过*，不是
  *字节是不是一样*。
  一条结论现在带着它覆盖的那些文件的**内容指纹**（`scope_digests`：每个文件一个
  sha256），在结论落账时盖上；复用判定拿**现在的树**去比那份指纹。文件没了 →
  不复用；字节变了 → 不复用；范围变了 → 不可比。每一次拒绝都带一个**具名理由**
  （`scope_fingerprint_missing` / `scope_fingerprint_not_comparable` /
  `scope_fingerprint_file_missing:<path>` / `scope_fingerprint_changed:<path>`），
  从 `VerificationExecutor.scope_fingerprint_reasons()` 读得出来。
  **定义也要查。** 跨轮复用原来**不查**定义指纹：计划改写了判据而 id 不变时，旧
  结论会被原样搬过来替新判据说话。现在查了（`definition_changed`）。
  **旧结论是被查的，不是被放行的。** 这个字段出现之前写的结论没有指纹 —— 但它
  带着判定时那棵树的 `head_sha`，那份树上的内容还读得到，于是指纹可以**重建**
  出来。既没有指纹又没有树的结论不可比，不复用。

- **框架答得了的判据，不再由模型来判
  （`backend/verification_repo_check_runner.py`、
  `backend/verification_subagent.py`、`backend/verification_agent.py`、
  `backend/prompts.py`、`backend/verification_mechanical_criteria.py`）。**
  一条验证点的 verdict 以前是「子 agent 关于这棵树说了什么」。而当判据的答案
  就在树里 —— 冲突标记、合并丢掉的一侧、钉住的哈希、行号锚点、台账条目 ——
  那个答案是被模型一轮一轮重新推导出来的，预算 3600 秒，最坏的一轮用了 295 轮
  （2027-01-01，read-efficiency 计划）。
  **verdict 现在是框架给的。** `repo_check` 验证点把判据写成声明式数据，框架跑
  它、判它：不开会话、不采信自报，跨轮可复跑 —— 因为它是 (树, 声明的检查) 的
  纯函数。
  **这份变化在「计划里能写什么」上是看得见的。** 一条被留成散文的
  merge-preservation 判据（正文命中两个以上机械词族：冲突标记 / 两侧 / 保留 /
  sha256 pin / 行号锚点 / 台账），现在在计划生成阶段被报出来、喂回生成方，并作为
  `mechanical_criteria_gap` 标注在计划上 —— 除非计划把它写成 `repo_check` 验证点，
  或写成 `mechanical_checks` 那半。它是**标注而不是拒收**：那条判据仍然跑得起来，
  阻断计划等于把「一轮很慢」换成「一轮失败」。混合判据的
  机械那半在**任何会话开始之前**就跑：不过就判 FAILED（理由是机器写的）；过了
  就把结果交给模型，模型只判剩下的判据。
  **没变的：** 每个既有方法的语义一个字没动，退役的 `automated_test` /
  `manual_check` 仍然退役。新方法是**增量**的 —— 一份既没有 `repo_check` 验证点
  也没有 `mechanical_checks` 的计划，判法与从前完全一样，只是命中机械词族的
  判据现在回到生成方，而不是被派给子 agent。

- **验证轮预算改由验证点（VP）数量推导
  （`backend/verification_round_budget.py`、`backend/verification_loop.py`、
  `backend/routes/verification.py`、`backend/server.py`）。**
  一个验证要跑多少轮，与这个计划有多少个验证点强相关：147 个历史计划的口径
  （跨 reset 的累计轮数）是 `cum = 0.537 × n_vps − 5.2`（R² = 0.67），任务数能
  解释的要少得多（R² = 0.53），代码行数几乎什么都解释不了（R² = 0.19）—— 而
  行数在 start 时根本不可知。固定 4 轮只覆盖 44% 的那些计划；剩下的计划在收敛
  之前就被砍断了。
  **预算改成推导，公式只有一个控制点。**
  `max(4, ceil(0.75 × n_vps))` 落在 `backend/verification_round_budget.py` 的
  `rounds_for_vp_count` 里 —— 那是个叶子模块（只用 json / pathlib / typing），
  只读计划自己的 `verification_plan.json`，只算不写。
  **启动按 VP 总数。** 从未被预算过的计划在启动时按 VP **总数**拿到预算：手动
  `/start` 路由（`backend/routes/verification.py`）在那里推导；自动入口
  `_run_auto_verification_loop`（`backend/verification_loop.py`）在调用方没有点名
  预算时由 `_resolve_verification_max_rounds` 推导 —— 生产上真正走的正是这个
  入口。已经带着预算的计划保留自己的预算：调用方明确点名的 `max_rounds` 原样
  使用，那是计划自己的约定。
  **reset 按剩下的工作量。** `/reset` 与 `/reset_rounds`
  （`backend/routes/verification.py`）按**还没 PASSED** 的验证点数量重新推导：
  只有 `status == "PASSED"` 算已解决，未解决的集合是计划 VP 清单与报告结果的
  并集。33 个 VP 里已通过 31 个的计划拿到 4 轮，而不是再来 25 轮它并不需要的工作。
  重新推导读的是硬重置删掉报告**之前**的那份报告。不变的是请求自己带的
  `new_max_rounds`：只有等于计划当前预算时才被接受。
  **推不出来就回落旧缺省。** VP 清单读不到（还没有 `verification_plan.json`、
  文件坏了）时，启动回落到 `DEFAULT_MAX_VERIFICATION_ROUNDS`
  （`backend/server.py`），reset 保留计划原有的预算。
- **python 解释器的 `-c` 载荷是代码，不是仓库路径
  （`backend/verification_ci_runner.py`）。**
  `e2e_kind: "command"` 的验证点若把 `entry_command` 写成 `python3 -c "<code>"`，
  会在跑之前就被拒掉：路径读取器（`_collect_referenced_paths`）把整段代码读成
  一个 token，因为里面带 `/` 就判定它像一条仓库相对路径，于是在仓库根底下找
  —— 那儿永远不会有它。结果是一条假的 `e2e_command_path_missing`，验证点因此在
  schema 阶段被判 FAILED，命令一行都没跑。
  **载荷现在整段跨过去。** 新增的 `_python_command_payload()` 认出解释器那个独立的
  `-c` flag，读取器改为跳过这段代码而不是去找它：载荷之后的参数照旧按路径读，
  解释器自身的路径照旧要查存在性，存在性检查本身也没有放宽。shell 的 `-c`
  载荷（那是**命令串**，要再切一次）与 `_looks_like_path` 一行未动。
  测试在 `backend/tests/unit/test_ci_runner_python_c_payload.py`（14 条，含负控）。
- **每个 task attempt 现在都有自己的项目树副本（`backend/agent.py`）。**
  同一个微层里的多个 task 以前共用同一个 worktree 并发跑：一个 task 未提交的改动
  对另一个可见，一份回滚补丁会把兄弟任务刚写的文件回滚掉，pre-flight 的
  `test_command` 还可能在脏树上通过、把一个根本没做过的任务直接跳过。现在每个
  attempt 拿到一份私有的项目树副本（`backend/task_workspace.py`，git-cow 可用时
  是写时复制克隆）；agent 的 cwd、未声明写入检查、attempt 基线、
  pre-flight 与 attempt 回滚都在副本里跑（`backend/coding_tool.py`、
  `backend/file_lock_cli.py`、`backend/git_manager.py`）。成功时把副本里的改动
  串行提交回项目树，保留 `[task-<id>]` 检查点提交与 `commit_sha` 回写；失败或
  超时则删掉副本、项目树不动、并停掉该 attempt 的进程。pre-flight 永远在干净
  副本上跑，脏树再也不能让它跳过没做过的任务。副本做不出来的时候 —— git-cow
  没装、拷贝失败、或那棵树不是 git 仓库 —— attempt 就照旧在项目树里跑，并记一条
  warning；一个可选的优化不该让整轮跑不起来。
- **task 的 `commit_sha` 又变回它自己的那个 commit（`backend/agent.py`）。**
  项目树的 HEAD 是共享状态：同一层里的两个 attempt 提交进同一棵树，
  在锁外读 HEAD 就可能读到兄弟任务的 commit，并把那个 SHA 写进本任务
  的行里。现在 SHA 与产生它的 commit 在同一把锁里读。而被仓库自己的
  commit-message 规则拒绝的检查点提交，也不再把它的改动集留在树里：
  落回会被撤销，项目树回到 attempt 之前的样子。这样的 attempt 现在报失败、
  不报完成 —— 这一行不会被留在 `completed`，也不会为它写下完成事实，
  attempt 返回失败 —— 于是没有任何一行宣称一种没有提交记录过的交付。
- **测试命令在执行器环境里跑不起来的任务清单，在生成期就被拒掉
  （`backend/task_command_probe.py`、`backend/tasks_generator.py`）。**
  一个任务的完成判决是子 agent 的 `TEST_RESULT` 声明与 `test_command` 退出码的
  交叉验证 —— 所以这个第二信号只有在命令**跑得起来**的时候才有意义。一份命令需要
  执行器解释器没有的模块的计划，结构上完美、环境上不可能 —— 而生成期的每一道门都
  问的是**结构**问题（形状对不对、工作区声明了没有、任务跑不跑得起来），于是没有人
  问那个操作性的问题 —— 直到执行器来问，一次重试一次。
  **探测在执行器之前回答它。** 每条命令在执行器自己的环境里、在任务自己的
  `project_dir` 里跑一次。判决说的是**环境**，不是工作本身：生成期功能还没写，所以
  普通非零退出、超时、以及计划还没写出来的产物，都是常态，没有一个会拒掉清单。
  只有点名环境的签名才会拒 —— 解释器找不到、而这份计划自己又不会创建的模块；shell
  找不到的二进制；跑不起来的文件 —— 理由随路由本来就会原样交出去的错误载荷一起走
  （`error_type`：`task_probe_env_failure`）。
  **签名是运行时报错的那一行，不是输出里出现的词组。** 没实现的功能，它的失败用例
  会把环境自己的话原样写进断言里 ——「Permission denied」「command not found」——
  而把那些词读成环境缺陷的探测，拒掉的恰恰是它本该放行的计划。所以：模块错误必须是
  解释器自己写下的那一行 —— traceback 的那一行，或者 `-m` 找不到模块时它写下的那
  一行（`/usr/bin/python3: No module named x`）—— `command not found` 必须出现在 shell
  那一行，`Permission denied` 必须是操作系统那个形状，而**跑成功**的命令无论打印了
  什么都不算发现。缺失的路径只有在它是绝对路径、或者是一个 shell 被要求执行的裸程序
  名时，才是环境的：计划还没产出的数据文件、计划还没写的脚本、仓库里的相对路径
  （仓库是计划自己的）、以及命令只交给别的程序去用的文件，都是计划自己的事。包装器
  不改变这件事 —— `env`、`nohup`、`timeout`、`xargs` 跑的都是程序，所以它们跑不
  起来的那个程序就是环境的。
  **三道门都吃得到。** 探测挂在共用流水线的末尾，所以普通生成通道、快速通道的导入与
  快速通道的 revise 全都覆盖到了；挂在某一个路由上只会让另外两道门仍然能发出一份
  命令跑不起来的计划。
  探测默认开启，用 `PDT_TASK_GEN_PROBE=0` 关掉；`PDT_TASK_GEN_PROBE_TIMEOUT`
  （每条命令 60 秒）与 `PDT_TASK_GEN_PROBE_BUDGET`（整个探测 180 秒）给它封顶，
  而预算用完只是一条 warning，永远不是一次拒绝。
- **自己提交了交付物的任务，不再被读成「什么都没产出」的任务
  （`backend/agent.py`）。**
  子代理自己提交交付物时，工作树是干净的，于是执行器跳过自己的 checkpoint
  commit —— 连同那个 commit 原本携带的 `commit_sha` 回写一起跳过。那条 SHA
  随后按 writeback 与空 diff 闸门共用的唯一判据从历史里读回：提交主题必须
  以 `[task-<id>]` **开头**。子代理不一定写得出那个主题 ——
  `implement the feature` 完全是个好主题，而它不带任何任务标签 —— 于是历史里
  没有这个任务能点名的提交，这一行的 `commit_sha` 留空，重启审计把一个已经
  交付的任务读成 `completed_empty`：什么都没产出，于是又派一次，每次重启一次。
  **完成路径现在会自己写一条 checkpoint commit。** 当本次 attempt 确实提交过
  东西、而历史里又没有 `[task-<id>]` 提交时，执行器写**一条**带标签的提交：
  它的 tree 与 HEAD 相同（它只**记录**这份工作，本身不改动任何东西），并在
  message 里点名它所代表的那条提交。子代理自己那条提交仍然不是这个任务的提交：
  它的 SHA 绝不会被当作该任务的 `commit_sha` 回写；判据本身（前缀、大小写不敏感、
  只认 subject）一个字没改。
  **而且它点名的必须是**这个任务**自己的产出。** 任务的 baseline 只记录一次、
  跨 attempt 与重启复用，所以它圈出的区间装着这个任务首次 attempt 之后仓库里
  的每一次提交 —— 也就装着**兄弟任务**的提交（同一微层里的任务是并发跑的）。
  打了别的任务标签的提交属于那个任务；没有碰到本任务自己改动集里任何路径的
  提交不是本任务的产出；上一次 attempt 留下的未打标签提交，只有碰过本任务
  **声明过**的路径才算数。于是一个自己什么都没提交的任务什么都不会记录 ——
  checkpoint commit 永远不会替别人的工作作证。
  **本次 attempt 什么都没提交时，什么都不写。** 没有产出的任务 `commit_sha`
  仍然为空，也不会被造出一条提交：一条什么都不记录的 checkpoint commit，等于
  给一行没有交付物的任务盖上「有产出」的章。
- **计划的验证 worktree 现在是写时复制克隆；stash 放不回去就是失败，不再是成功
  （`backend/verification_workspace.py`）。**
  每建一个 plan 都要把被验证的仓库整个检出一遍：`git worktree add` 把树里的每个
  文件重写一遍，大仓库的验证工作区一个 plan 就要几百 G。文件系统支持的地方 ——
  macOS 的 APFS、Linux 的 reflink —— 同一个 linked worktree 现在由 `git-cow`
  **克隆**出来，block 与源共享，直到有人写入为止。
  **结果还是同一个 worktree。** 同样的分支、同样的 commit、同样的注册方式，
  所以复用与陈旧注册的规则分辨不出两者的差别。`git-cow` 是第三方工具，仍然是
  可选的：没装、不能克隆、或者它拒绝这活儿的时候，一律回到 `git worktree add`，
  流程与从前一模一样。
  **源脏的时候先把它放到一边。** `git-cow` 克隆的是它所处 checkout 的文件，所以
  它拒绝「有未提交 tracked 改动」的 checkout —— 而被验证的仓库就是操作者自己的
  checkout，操作者干活时它多半是脏的。于是把 tracked 改动 stash 起来、用干净的
  源做克隆、事后把 stash 放回去；新 worktree 保持 base_sha 的干净检出，因为
  带着别人未提交工作的 worktree 不是审核批准过的那棵树。
  **而且放不回去现在就是失败。** stash 靠消息里的 token 认领，而不是靠它在列表里
  的位置，所以别人 push 的 stash 永远不会被弹出来。stash 放不回去、克隆超时，都
  改抛新的 `WorkspaceMaterialisationError` —— 刻意不是 `WorkspaceConflictError`：
  后者会被调用方「复用已注册的 worktree」地兜住。在一个还留着操作者未提交工作的
  checkout 上报成功，那本来就不是成功。

- **infra 终态属于写下它的那一轮；而落定的 `retry_more` 真的把预算还回来
  （`backend/verification_agent.py`、`backend/verification_loop.py`、
  `backend/verification/infra_retry.py`）。**
  2026-12-30 那一轮的报告（17:59 CST）把 VP-007、VP-027、VP-028 写成
  `status=BLOCKED`、`failure_class=infra`、`infrastructure_unresolved=true`
  —— 而通过的 `actual_result` 与 `evidence` 还挂在条目上。判断层判的是三个都
  通过，报告说的是环境根本没让它们被判过。接着问出三个问题（同样的三个点
  2026-12-25 已经问过一次），三十分钟没人答、全部落到 `retry_more`，下一轮原样
  再来一遍。
  **决定这个终态的是账本。** 跨轮账本回答的是「环境吃过这个点几次」，而标记器
  把账本点名的**每一条**都改写了一遍 —— 不管那条自己写着什么。于是本轮**判过
  通过**的点带着一个与本轮判决相反的判决出了报告，还有人去问一个已经被判过的点。
  **这个终态说的是这一轮。** 现在它要的是**本轮**结果里的一条：不是 `PASSED`，
  而且分类是 `infra`；读的是执行器自己的分类，所以真的缺陷仍然保留自己的判决。
  `PASSED` 的条目永远不被改写 —— 就算名单点了它也一样。账本自己的名单一个字没改
  —— 它仍然回答历史那个问题；改的是谁配得上这个终态。
  **而且答案现在到得了账本。** `retry_more` 是 infra 终态给出的三个出路之一，
  也是没人回答时钟回落到的那个选项 —— 但选项与默认值只写在一个模块里，别的
  地方没有人读。于是这个答案什么也没做：账本永远是「用完」的，下一轮又把同样
  的点标成终态、问同样的问题。现在落定的 `retry_more` 会把这个点的尝试从跨轮
  账本里清掉，于是下一轮带着新的预算、新的 provider 排除集再试它一次。另外两个
  答案（`skip_this_vp` 与 `defer`）是关于**问题**的，不是关于预算的，不动账本。
  **只有这一轮的答案算数。** 轮次号不是身份 —— 它可以被交还、可以被重用 ——
  所以写在这一轮开工**之前**的决策属于上一次尝试，不清这一轮的账本。这一轮
  什么时候开始，由这一轮自己的日志文件说。

- **被取消的那一轮不再拦住一份它从未开始过的任务清单的 dispatch
  （`backend/coding_tool.py`）。**
  操作者停掉一个计划，停掉的动作把「轮级取消标志」留在了盘上。这个标志只有
  `/start` 会清 —— 而快车道没有 `/start` —— 于是这个被停过的计划上，之后每一次
  `POST /api/plan/{id}/revise` 都会被答成 **422**
  （`verification cancelled for plan '…' while vp_dispatch`），一直持续到 server
  进程结束为止。想改一个停过的计划，唯一办法是重启 server，而那次重启顺手把
  别的计划的 executor 也全打断了。
  这个标志说的是「操作者停了这条计划的**验证轮**」；派发闸门把它读成了「这条
  计划不许派任何东西」，而任务清单的生成不属于任何一轮。于是标志的射程被收窄到
  它取消的那一轮的 dispatch：快车道自己的 `tasks_generation` scene 不再被它拦，
  **其余 scene 一律照旧被拦** —— 验证点、修复任务生成、命令审计都没动；而计划级
  的停止记录（`stop_state`）在停止进行中仍然拦住这条计划的**每一个** dispatch。
- **进度接口现在答的是「本轮最终的判定结论」，而不是执行器的原始裁决
  （`backend/verification_judged_results.py`、`backend/verification_agent.py`、
  `backend/routes/verification.py`）。**
  `GET /api/verification/{plan_id}/progress` 的三个终态桶是从
  `plan_verification.verdicts` 派生的 —— 那是 **Phase 2 执行器**的裁决 ——
  而操作者读的是建在它之上的 **Phase 3 判定**：判定会把一条 FAILED 翻成
  PASSED、把一条 PASSED 降成 PARTIAL、把一条 DEFERRED 说成 SKIPPED。两个
  来源于是漂开：判定说「失败 5 + 部分 3」的那一轮，进度接口仍然答「失败 12」，
  卡片上的数字与它所依据的那份判定自相矛盾。
  **判定结论从此有了自己的家。** 判定一落盘，它就被写进
  `plans/{plan_id}/verification_judged_results.json`
  （`backend/verification_judged_results.py`）—— 报告**不是**那个家：一轮被
  base-drift 拦下时报告会被改写成 `BLOCKED` + 空结果，新一轮开工时顶层的
  结果会被清空；两种覆盖都会让判定结论凭空消失，而裁决表还在照常回答。
  **三个桶跟着判定走。** PASSED 是完成；FAILED / PARTIAL / BLOCKED 是失败
  （PARTIAL 与失败同等 —— orchestrator 按失败种修复任务）；SKIPPED 是跳过；
  UNKNOWN 与 DEFERRED **不进任何终态桶**，留在 pending。共用规则
  `verification_buckets.bucket_for_status` **没有**被改：PARTIAL 只在这一层
  落地，写侧的含义一字未动。
  **闸门是轮次。** 判定只在它的轮次仍是行上的当前轮次时生效：新一轮回到裁决
  表派生；而一轮什么都没测就被拦下的那一轮**没有花掉轮次号**，于是最近一次
  判定仍然是最近一次判定。
  **只有真判定才算判定。** 降级报告与没合拢的判定都不是结论，它们什么都不写。

- **一次「领养」了不响应的监听进程的 re-ensure，现在会把它收回来并重新起一次服务
  （`backend/verification_agent.py`、`reensure_preflight_service`、
  `_reclaim_adopted_listener`、`service_manager.kill_service`、
  `origin="adopted"`、`service_reensure_reclaimed_adopted`）。**
  2026-12-30，一个生产计划（2026-12-14 那个）连着四轮验证失败，每一轮都是
  `verification_stop_reason=service_preflight_failed`，行日志里都是同一句：
  service 'api' 的 re-ensure 没被领养，因为健康地址没有回 200。
  **端口上蹲着的是什么**是我们自己程序的一个卡死孤儿：它跑着声明的命令，它是**新的**
  （比最新的源文件还新），而它什么都不回。
  `service_manager.ensure_services` 只按 mtime 判陈旧，所以一个「新的但卡死的」监听
  进程会被**领养** —— `origin="adopted"`、`ready=True` —— 而领养压根不问健康。
  轮次于是问了健康地址、被拒、再 ensure 一次、**又领养了同一个进程**、又被拒。
  **变的是哪条判定**：轮次对「服务不应答」这件事的答案。以前那个答案永远是
  「再 ensure 一次，领养回来的东西都认」；现在，当领回来的那个东西是**领养**来的
  而又不应答时，答案是「把端口收回来，重新起一次服务，只有它真的应答才认」。
  **没变的是什么。** 领养闸门还是那三道闸门，陈旧/新鲜的判法还是那一种，轮次每个服务
  仍然只花**一次** re-ensure，BLOCKED 的理由码仍然是 `service_unreachable`，
  re-ensure 的其它调用方一个都没改。
  **什么绝不会被信号到。** 轮次自己起的 runtime，以及**活着的轮次**拥有的监听进程 ——
  计划的账本写着哪个轮次起了哪个 pid，owner 注册表写着那些轮次里哪些还在跑。
  信号本身只走 `service_manager.kill_service` 这一条路，所以请求写在信号之前，
  并且会从 SIGTERM 升级到 SIGKILL —— 卡死的服务可以无视 SIGTERM。
  这次回收的决定落在轮次自己的事件流上，事件名是
  `service_reensure_reclaimed_adopted`。

- **每个子 agent 派出前先把它这次 dispatch 的会话落盘，重启后接着用它，而不是从零
  重来（`backend/dispatch_sessions.py`、`backend/restart_scan.py`、
  `backend/verification_agent.py`、`backend/plan_sessions.py`、
  `backend/repair_generator.py`、`backend/postprocess/conflict_resolve.py`）。**
  规划调用或审计被从回答中间打断时，盘上没有留下任何东西：下一次尝试只能把整个
  问题再问一遍。验证规划与合并审计的 dispatch 现在会先固定一个会话并**在派出之前**
  写下来，在回答被消费之前保留在飞记录，工作走到终点时清掉它 —— 重启时启动扫描
  能找到被打断的 agent 并续用同一段对话，已经做完的则不留记录。冲突解决按 merge
  分会话，repair 的「补验收命令」子 dispatch 也有自己的键。

- **恢复的同一轮不再重跑本轮已有的结论
  （`backend/verification_executor.py`、`backend/notifications/cards.py`）。**
  一轮验证被 `:8000` 重启打断，loop 恢复**同一轮** —— 同一个轮次实例、同一棵树
  （`head_sha` 没变）。恢复的那一轮把它**已经判过**的五条又派了一遍：4 条
  `FAILED` + 1 条 `UNKNOWN`。那几条什么都没变 —— 代码与验收口径一模一样 ——
  重跑出来的结论也就一模一样，白白花掉一次完整复核。
  把它们派过去的规则是给**下一轮**写的（「skip the green ones, re-run the red
  ones」），而恢复的这一轮也走了同一道：派发侧只跳过本轮**做成**的那些
  （`PASSED` / `SKIPPED` / `SPLIT`），于是本轮自己判过的 —— 红的那些 ——
  又被派了一遍。
  **本轮已有的结论就是这一轮的裁决。** 派发侧与预判侧现在读**同一份**判据
  （`VerificationExecutor._current_round_conclusions`）：本轮**已经有结论**的那些
  —— 绿的、红的、UNKNOWN、BLOCKED 一样 —— 不再派发。`DEFERRED` 照旧要派（它说的
  是「这一轮还没跑它」），**定义指纹变了**的那条也照旧要派（那条结论说的是另一件
  事）。**全新一轮**行为不变：上一轮的红结论照旧重跑 —— 它们在**上一个实例**的
  桶里，不是这一轮的裁决；旧周期那条结论也永远冒充不了本轮的。
  **「本轮」= 实例 + 轮次号。** 单靠实例号不算是身份：它是**按计划目录**单调递增
  的，那份轮次作用域记录不在了它就从 1 重新数，于是新一轮的号与上一轮撞上 ——
  修复后重新进入的那一轮因此**一条都没派**。所以轮次号与本轮**矛盾**的那条结论
  不是本轮的裁决，那条验证点照旧要跑。
  **「本轮」还要锚在它量过的那棵树上。** 当前实例必须带着自己的 `head_sha`
  （agent 层问「这一轮是不是续跑同一实例」用的是同一份口径）：记录不在、或者记录里
  没有 `head_sha`，说明这个实例号是**重新发过**的 —— 于是本轮桶当空、那条验证点
  照旧要跑（安全的一侧）。另有两条同源的判据：**验收命令变了**的那条结论出处过期
  （它答的是另一件事），**没有定义指纹**的那条证明不了自己是在哪条定义下挣来的 ——
  两条都重跑，与基类对缓存的那份规则一致。
  **预判的那些数跟着同一份判据走**，于是「本轮派发 N 条」又与那一轮真跑的数量
  对得上。卡片上那一格现在写「本轮已判」：它数的是本轮**已经有结论**的那些（原先
  写「本轮已做成」，数的是**做成**的，而那时数的是**有结论**的那些）。理由词表
  一个字没动：本轮没过的那条仍然带 `not_passed_this_round` —— 那个词说的是**结论**
  本身，不是它会不会再跑。
- **复核判定现在同时问好几块，而不是一块一块问
  （`backend/verification_agent.py`）。**
  判定层把一轮的结果切成**块**（每块几个验证点、一块一个回答），但切完之后
  那一圈循环是**串行**的：一块答完，再问下一块。
  **块与块之间本来就没有依赖** —— 每块是独立的问题、独立的会话、独立的答案、
  独立的缓存条目；一块坏了只坏那一块，其它块照常留着裁决。
  2026-12-29 的现场：129 个验证点的一轮切成了 129 块（单块的结果文本上限是
  6000 字符，而一个验证点的结果通常就超过它，于是每块只装得下一个验证点），
  一块约两分钟 —— 复核一个已经算完的结论要等三个半小时。
  **现在这些块是一起问的。** 并发度有上限（默认 4；
  `PDT_JUDGMENT_CHUNK_CONCURRENCY` 可以调，调成 1 就回到从前的一块一块问），
  真正决定"同时打到 provider 几个"的仍然是 provider 池
  （`dynamic_provider_concurrency`）：池按剩余额度给槽位，这个数字只是框架
  自己扇出的天花板。
  **每一块用自己那份 coding tool。** 一次 dispatch 把子进程句柄、provider 名、
  心跳 reporter 都写在**实例**上，一个实例同时只能描述一次 dispatch；两块
  共用一个实例会互相覆盖进程句柄，超时路径会去 kill 错的那个子进程，另一个
  变成没人认领的孤儿。所以每块拿一份拷贝：dispatch 状态各归各，而
  **provider 池是共享的**（池要继续统计这一阶段发出的每一次 dispatch）。
  **判定语义一个字没动。** 问出去的是同样的问题、同样多的验证点；答案的合同
  校验、只重问坏块、命中缓存不重问、整轮结论的派生，都没有变。变的只是这些
  块**什么时候**被问出去。

- **没跑起来的轮次不再留下轮次实例 —— 复用判定读到的是真的跑过的那一轮
  （`backend/verification_loop.py`、`backend/verification_round_scope.py`、
  `backend/verification_executor.py`、`backend/routes/verification.py`、
  `backend/verification_agent.py`）。**
  一轮的身份是它的**轮次实例** —— `verification_round_scope.json` 的
  `instances` 里那个单调递增的号，不是轮次号（计数器会被重置，同一个号指着
  两轮不同的轮次）。实例号是**轮次开始之前**发下去的：轮首预检要往实例记录上
  写标记，所以号不能排在检查之后再发。
  **被预检拒绝的一轮过去把这个号留住了。** 盘上留下的记录只有一个轮次号 ——
  没有 `head_sha`、没有 `prev_head_sha`、没有 `changed`、没有 `lineage`、
  没有结论 —— 一个**空壳**。2026-12-29 的现场正是如此：实例 19 是个空壳，
  之后每一轮问「上一轮是哪一轮」都问错了。
  **两个口径，两个答案。** 写侧（`record_round_scope`）问的是「最近一个知道自己
  commit 的实例」，它越过空壳回落到了真正跑过的那一轮（实例 18）；读侧 ——
  复用判定与交给 worker 的交接 —— 问的是「实例号紧挨在下面那个」，拿到的是
  空壳。从空壳里读出的是**空桶**，于是判据答「没有上一轮」：129 条结论被一个
  从没量过任何东西的空壳挡在后面重跑了一遍，而一个根本没碰共享面的变更集本该
  可以复用。
  **两侧现在说同一句话。** 写侧在轮次没跑起来时把号还回去
  （`release_round_instance`），而且**只还空壳**：带着 commit、变更集、血统状态
  或预检标记的实例一律不动 —— 续跑的那一轮保留被中断那一轮自己的实例与它已经
  得出的一切。号不浪费也不跳号：发号取 `max + 1`，还回去的号下一次再发出去。
  读侧问的是「最近一个**真的跑过**的实例」（`previous_scoped_instance`）：
  它必须知道自己的 commit，且血统不是 `foreign` —— 与基线那一侧同一份口径。
  交给 worker 的交接也用这一份读法，于是 worker 的「上一轮桶」就是真的跑过的那
  一轮。
  **同一套回收也用在另外三个发号点上。** 起不来的 worker 与没跑起来就炸掉的
  轮次（`backend/routes/verification.py`）各自攥着一个自己没用过的实例号；
  agent 内部被血统检查拒绝的那一轮（`backend/verification_agent.py`）也是 ——
  它同样没开始，只是被拒的理由与预检不同。
  **复用判据一个字没动。** 那四条（`may_reuse`）、共享面、范围，以及「默认重跑」
  的默认都还是原来那些；跑了却没落裁决的实例仍然读作 `prev_verdict_missing` ——
  「上一轮是哪一轮」这个问题不再替它回答。空壳也不是来源：它没有 commit、没有
  结论，既当不了基线也当不了裁决。
- **复用判断现在数的是这一轮**真的**会派发的那些
  （`backend/verification_executor.py`、`backend/notifications/cards.py`）。**
  `counts.dispatched` 与 `counts.already_concluded` 原本读的是「这一轮对这条验证点
  有没有**结论**」—— 而 `FAILED`、`UNKNOWN`、`BLOCKED` **就是**结论。派发侧跳过的却
  只是这一轮**做成**的那些（`PASSED` / `SKIPPED` / `SPLIT`）：
  `BaseExecutor._resumable_completed_ids` 的原话是「skip the green ones, re-run the
  red ones」。一个问题两个答案，于是预判与那一轮对不上：现场预判「本轮派发 4 条」，
  实际跑的却是**另外** 5 条 —— 两批完全不重叠。
  **现在这两个数用派发侧自己的判据**（`is_terminal_success`）：`dispatched` 是执行器
  真会派发的那个集合，`already_concluded` 是它真会跳过的那个。
  **本轮判过的那条不再被说成「已经答过」。** `decisions[].reason` 原先对每一条结论
  都写 `already_concluded_this_round` —— 读的人以为那条验证点做完了，而它马上就要
  再跑一遍。结论不是终态成功的那几条现在带的是 `not_passed_this_round` ——
  理由词表是跨模块的契约，所以这一条有自己的词。
  **本轮延后的那条两者都不是。** `DEFERRED` 说的是「这一轮它没跑」（上游的关卡挡着，
  等前提消失才在下一轮真跑），于是它现在单列成一个数 —— `counts.deferred` ——
  `reused + dispatched + already_concluded + deferred` 仍然等于 `total`。
  卡片上那一行把四个数都说出来（「复用 0 条 · 本轮派发 5 条 · 本轮已做成 120 条 ·
  本轮延后 4 条」），而原先数「结论」的那一格改叫「本轮已做成」—— 数的是**做成**的
  那些，不是「有结论」的那些。
  **派发本身一个字没改。** 哪些验证点会跑，仍由执行器自己的续跑过滤决定，队列与复用
  判断也没动：改的只是**计数与解释** —— 它们现在描述的是执行器真正据以工作的那个集合。

- **验证的预算阶梯不再把同样的秒数花两遍 —— 升档链也改成续跑，而不是从头再来
  （`backend/verify_budget.py`、`backend/agent.py`、
  `backend/verification_checkpoint.py`）。**
  `budget_ladder` 原本返回三档 —— 本通道自己的预算、重通道预算、以及重通道预算的
  两倍 —— 而全量套件通道自己的预算**就是**重通道预算，于是那条通道的阶梯是
  1800 → 1800 → 3600：第二档要的秒数，正是第一档已经花掉并被杀掉的那个数。现在
  相邻同额的档位被折叠成一档，于是这条通道升档 1800 → 3600，每一档都是还没花过的
  预算。自身预算与重通道预算不同的通道则一档不少。**预算本身没有挪动**：首档与末档
  仍是阶梯一直有的那两个，少掉的只是重复了其中一个的那一档。
  **升档链现在会续跑。** 下一档过去总是从零开始 —— 每条命令重跑一遍，每个已经通过
  的 pytest 节点也重跑一遍。现在有一份检查点记住前一档已经做完的事，键是
  `(command, tree_sha)`：已经跑完并通过的命令不再跑，已经通过的 pytest 节点被
  跳过，只补剩下的部分。检查点由 `VerificationCheckpoint` 写，逐节点结果由
  `record_pytest_report` 产出 —— 只有当 `PDT_VERIFICATION_CHECKPOINT_NODE_LOG`
  指名了一个文件时，pytest 才会产出它；没有指名文件时，这个 hook 一个字也不写。
  **判定口径一个字没改。** 结果是「检查点已完成」与「本次新增」的并集，用与全量
  运行完全相同的规则算：局部通过覆盖不了整体失败，超时仍然是 inconclusive。树 sha
  变了、命令变了、检查点读不出来 —— 任何一种都让整份检查点被丢弃、每条命令重跑：
  复用一律 fail closed。检查点落在计划目录下，只活一条升级链的时间，链结束即删除 ——
  下一条链、下一个轮次实例都读不到它。
  **命令从不被收窄。** 跳过已完成节点的那些参数只是追加在这一次运行上；检查点用来
  做键的命令、以及它记下来的命令，都还是原来那条 —— 而 attempt 的编号（第一档是
  1）也正是 `command_timed` 事实带的那套编号。这条路径把 attempt 记在检查点的
  `progress.jsonl` 里，而不是自己发那条事实。
  **检查点永远不弄坏一次验证。** 它写的一切都是尽力而为：磁盘不收，它就让验证照旧
  跑下去；而空的、或者相对的计划目录根本指不出一个放检查点的地方 —— 于是什么也
  不会写。

- **失败现在说得清这次尝试撞上了什么 —— 而一次 transport 失败不再买下修复
  任务（`backend/verification/failure_history.py`、
  `backend/verification_agent.py`、
  `backend/verification/orchestrator.py`）。**
  失败历史记的是**哪个点失败了**、**这次失败算谁的**，却从不记**这次尝试撞
  上了什么**：错误的原文与错误的种类在 attempt 的边界上被丢掉了，于是"请求
  根本没送到服务面前"与"交付物坏了"长得一模一样 —— 拿着一份没人问过的产物
  去买下了一条修复任务。
  每条失败记录因此多带三个 attempt 级字段：`failure_error_class`（受控词汇
  —— `transport` / `timeout` / `api_error` / `empty_response`）、
  `failure_error_excerpt`（错误原文，**落盘前先脱敏**，长度上限 2000 字符）、
  `failure_error_source`（事实从哪观测到的 —— 执行器自己的裁决）。词表外的
  类别按**缺字段**解读：没人观测到这次失败是哪种，而臆造一个就是一句没有
  依据的话。
  **规则只读类别，一个字都不读原文。** 原文是上游写的散文；拿散文去匹配，
  等于让上游改一次措辞就把结论翻一次。既有两条规则之后新增一条确定性规则：
  `failure_error_class` 是 `transport` 的失败读作 `infra` —— 请求根本没到，
  这次尝试对交付物什么也没证明，该做的是**再试一次**，不是重做产物。超时
  **不是**传输失败：服务可能是好的、只是太慢，而那可能是真的缺陷。
  **旧历史不被改写。** 不带这三个字段的 v1 记录读回来与改动前一模一样 ——
  每一条的 `classify_failure` 结论都相同，跑一次结算也不会给它补新键。版本
  号仍是 `1`：新字段是向后兼容的扩写，早于它们存在的文件就按"缺这些字段"
  读。历史上的 `defaulted` 记录仍然是 `defaulted` —— 不批量改判，因为 206
  条 defaulted 与 123 个 repair 任务从来就不是 1:1。
  **修复门不变。** 只有 `deliverable_defect` 买得到修复任务；这三个新字段不
  参与任何通过/失败判定 —— 另外三个 attempt 级类别是证据，不是判决。

- **attempt 级错误事实走哪条路都落得下盘 —— 而护着它们的脱敏现在是线性的
  （`backend/verification/failure_history.py`、`backend/verification_agent.py`）。**
  三个 attempt 级字段已经交付，但通往历史文件的路还留着两条口子，其中一条慢到
  能把一轮卡住：
  * **写入喉口够不到嵌套的那份旧裁决。** 一条被替换的记录会把它替换掉的那份
    裁决收在 `superseded_verdict` 下面，而那个嵌套 dict 自己带着
    `failure_error_excerpt` —— 于是随老文件进来的凭据以原文躺在文件里，就在
    下一层。喉口现在会递归：凡是落到盘上的 excerpt，都是先脱敏过的，不管它走
    的哪条路。
  * **脱敏在无界输入上是二次方的。** 契约是**先脱敏再截断**，所以脱敏跑的是
    **没截断的原文** —— 而上游的错误原文不受本仓库控制。凭据规则是一条名字无界
    的正则，于是每一个起始位置都要把整段回溯一遍：20KB 要 13 秒，验证 worker
    就那么站着等。这条规则现在是一次**线性扫描** —— 脱敏掉的片段一模一样，用一
    批语料与原来那条正则逐字对过 —— 而
    `Authorization: Bearer <short value>` 现在整段脱敏：请求头这个语境已经说明了它后面
    跟着的是凭据，不管多短。
  **这些事实是执行器的观测，而且只有执行器的。** 判定 LLM 从来没被要求填
  `failure_error_*`，但也没有东西拦着它自己填一个 —— 而 `transport` 恰恰就是
  历史规则读的那一个值：伪造一个就把一条 `deliverable_defect` 改判成
  `infra`，而 `infra` 不买修复任务：产品就这么坏着。条目自带的这三个键现在会先
  被丢掉，再写派生出来的；而观测不到的东西**不写字段**。
  **降级的那一轮现在也记下它撞上了什么。** 判定失败的一轮（LLM 叫不通、有一块
  始终没回来、合并被拒）退回到一份由执行器自己的条目搭成的报告 —— 而那条路
  **一个** attempt 级字段都不写，于是最可能是环境问题的那条路，恰恰是唯一什么
  都不记的那条。降级路径现在从同一批执行器条目、用同一条规则派生它们。
  **受控词汇只有一份。** agent 侧从 `verification.failure_history` 取那四个
  attempt 级类别名，不再自己留一份：两份迟早漂，而漂了的类别被**静默**丢掉 ——
  没有错误，也没有日志。裁决自带的 `reasons` 也读作错误原文，于是被执行器以
  schema 不合为由拒掉的那份裁决，仍然说得清出了什么事。
  **统计也读计划。** `failure_class_stats` 现在拿计划定义的验证点判记录，与写入
  喉口同一份口径 —— 计划没定义的那个点，在计数里与在盘上一样读作
  `criterion_defect`。它仍然是一个没有生产调用方的诊断入口，而且它**不报**修复
  计数：一条 defaulted 记录不是一条修复任务。

- **轮首预检现在跑在 loop 的决策点上：被预检拒绝的一轮不花轮次号、不起
  worker、也不发「本轮开始」的事实（`backend/verification_loop.py`、
  `backend/verification_agent.py`）。**
  预检 —— 那句「要验的这棵树是不是别人打算验的那棵树」的检查 —— 原来跑在
  worker 里面：loop 已经写了轮次号、已经起了 worker、已经说了本轮开始，
  才有人问这个问题。于是被预检拒绝的一轮照样留下了一个轮次号、一个 worker
  和一条 `verification_round_started` 事实 —— 一轮什么也没测的噪音。
  现在这次检查跑在 loop 的**决策点**上 —— 轮次租约之后、`init_round` 之前、
  worker 派发之前 —— 所以被拒绝的一轮什么都不花。租约仍然排在最前面：
  两轮同时做预检（一个合 base、一个写修复任务）正是 2026-10-24 那次事故
  的形状。这次检查现在是一个共享入口（`run_base_drift_preflight`），而且
  一轮只跑**一次**：loop 的决策点把标记留在该轮的作用域记录上，执行器那侧
  （子进程里）读到标记就不跑第二次 —— 两边都跑会把 base 合两次，第二次
  会在轮次脚下动树。被阻断时的那份报告仍是预检原本写好的那一份，结构一字
  未改：`stop_reason` `base_drift_conflicts`、整体状态 BLOCKED、执行档位
  `base_drift_blocked`。
  **被血统自检拒绝的一轮现在会停下计划**，而不是掉进判定段：要验的树不是
  从被审过的基线派生的，于是这一轮没有结论；而没有结论的一轮不能被判成
  失败送去修复。
  检查的副作用也跟着一起搬过来了。被拒绝的一轮写的那份报告现在从 loop
  这一侧也落到 `plan_dir/verification_report.json`（以及它的 Markdown 视图）——
  没人读得到的被阻断轮次，看起来就像从没发生过；而检查写下的 `base_drift_*`
  事件落到计划的**持久审计轨迹**（`logs/audit_events.jsonl`），它不依赖已打开
  的轮日志：检查跑在 loop 的决策点上，那里的轮次日志还不存在。「一轮只跑一次」
  这条在标记写不进去时照样成立：标记是**先占后跑**的，所以没有实例号的一轮
  —— 或者标记写不下去的一轮 —— 把检查交给执行器那侧自己跑一次，跑法和检查
  搬家之前一样。被检查拒绝的一轮不留标记，于是后面续跑同一实例的一轮会再跑
  一次检查，血统自检也在内。修复回调的重入轮现在在被预检拒绝时也不花轮次号，
  与其它被预检拒绝的轮一样。

- **编码 agent 与自检 agent 现在按「生命周期」而不是按「单行」来判断一次改动
  （`backend/agent.py`、`backend/framework/prompts.py`、
  `backend/config_registry.py`、`backend/configs/coding.yaml`）。**
  这次改动之前的几天里，框架里出现了三类「每行都对、整体错」的缺陷：合并审计
  把「已在 HEAD=<sha> 审过」记成依据，于是每换一次 HEAD 就把历史合并全部重审
  一遍；裁决落库时漏掉了 `instance` 字段，重启后全部重跑；判不出来的时候门禁
  选择了放行而不是阻断。每一处单看一行都是对的 —— 缺陷不在某一行写了什么，而在
  这段代码**随时间**做了什么。
  **编码 prompt 现在为「新增或修改了门禁 / 审计 / 检查 / 循环 / 缓存 / 持久化
  记录」的改动带上四条规矩**（`backend/configs/coding.yaml`、
  `backend/config_registry.py`）：「已做过」必须按被检查对象自身的不可变身份
  （commit SHA、记录 id、内容哈希）来记，绝不能按会因无关操作而变化的环境状态
  （当前 HEAD、时间戳、run id、mtime、「最新一条」）来记；同一输入不得重复付费
  （不得重复调模型、联网或全量扫描），每次事件 / 每轮 / 每个计划都要有明确的
  调用次数上限，去掉上限就必须写出替代的停止条件；给持久化记录新增的字段必须被
  **所有**写路径拷贝（逐个 sibling serializer 的字段白名单），测试必须走真实写
  入口；判不出来时必须 fail **closed**（阻断）。报告里还要写出这类改动的触发
  条件与再次触发条件。
  **对抗性自检 prompt 问的是同样这四个问题**（`backend/framework/prompts.py`）——
  只要本次改动新增或修改了这类记录就逐条过；命中即记为 `code_quality = "high"`
  （正是自检自己第 3 条规则允许 `should_block` 生效的那一档），`reason` 必须
  点名命中的那一条。JSON 契约没有变：四个字段与 high/medium/low 档位仍然正是
  `agent._inline_spec_code_review` 解析的那一份。
  **没有 `test_command` 的任务会被要求给出证据**：要么证明同一输入不会重复做
  昂贵工作，要么证明新字段真的落进了存储（`backend/agent.py`）。

- **验证点的范围是一份具体文件清单 —— 目录条目不再是范围，且裁决的证据会
  把它实际用到的文件补进范围（`backend/verification_round_scope.py`、
  `backend/verification_agent.py`、`backend/verification_covers_selfheal.py`、
  `backend/verification_scope_backfill.py`、`backend/prompts.py`、
  `backend/verification_plan_delta.py`）。**
  `covers_paths` 是规划时做出的估计；裁决记下的 citations / 证据才是它实际
  验过的文件。现在两者合起来用：一轮结束后，每条裁决的证据点名的仓库文件会
  补进它的范围（PASSED 与 FAILED 都补 —— 以前只补 FAILED），于是之后改到
  它的结论依赖的文件会重跑这条验证点，而不是复用旧结论。同时范围只能指向
  具体文件：目录条目在生成端被拒（`CoversPathsContractError`）、在读侧被拒
  复用（`covers_missing:not_a_file`）；任务派生改为返回 `files_to_modify`
  的文件本身（不再取父目录）；文本推断不再写它看到的目录；「不存在的路径
  放宽成最近祖先目录」的兜底与被它依赖的「目录吸收里面的文件条目」规则
  （#372）一并拆掉。
- **审过的合并不再审第二次（`backend/verification_agent.py`）。**
  某个计划的合并审计在**每一个**新 head 上，把分支上的**每一个**合并都问了一遍
  模型，preflight 跑了 2.5 小时还没跑完：20 个非基线合并里有 4 个在更早的那个
  head 上已经判过是对的，而新 head 改变了它们的 flagged 集合（分类读的是
  **当前 HEAD 的树**），digest 对不上，于是又问了一遍。
  合并 commit 自身不可变，审计问的那个问题（*这次合并有没有把两侧的意图留下
  来？*）也不会因为后面又多了一个合并而改变。所以 `review_passed` 的条目直接
  跳过：不重新 classify，不问模型。之后那棵树变成了什么样，那是**验证点**的
  事 —— 它们跑的就是此刻的树。
  另外几种状态维持原样：**failed** 的合并仍按当前 head 重审（所以修复提交改过
  flagged 文件之后仍然能重新判过）；结果等于某一侧的合并（`auto_passed`）在
  每个新 head 上重新 classify 一遍（纯 git plumbing，不调模型）；记录里没有
  条目的新合并照审。

- **验证点的范围不再允许「拿不准就写目录」；一条 FAILED 裁决会给声明过窄的
  范围补上漏掉的文件（`backend/verification_covers_selfheal.py`、
  `backend/verification_agent.py`、`backend/prompts.py`、
  `backend/verification_plan_delta.py`）。**
  两份提示词以前都写着「尽量只指定文件；拿不准就回退成目录」。这个回退口子
  正是模型没想清楚范围时会去抓的东西，于是两份提示词现在都要求逐条列出这条
  验证点真正负责的具体文件，目录条目只在验证点本身就是整目录关卡时才接受。
  提示词不可能百分之百，所以机制上再兜一层：一条验证点被判 FAILED 时，它的
  失败证据点名的仓库文件（裁决的 evidence 文本、code_review 的 citations 产物、
  修复任务的 `files_to_modify`）会与它声明的 `covers_paths` 比对；落不进范围
  的文件会补成文件级条目。只加不减，计划文件原子写回，报告里记下
  `covers_paths_widened`。范围宽最多多跑几条；范围窄会让不该复用的结论被复用。

- **验证点的范围可以点名文件，不必只点名目录；目录吸收它里面的文件
  （`backend/verification_round_scope.py`、`backend/verification_agent.py`、
  `backend/verification_executor.py`、`backend/verification_plan_delta.py`、
  `backend/verification_scope_backfill.py`、`backend/prompts.py`、
  `backend/verification/terminal_analysis.py`）。**
  一条验证点用 `covers_paths` 声明它负责的那一片仓库代码。以前每个条目都
  只能是目录：提示词这么写，文本推断把点名的文件降级成父目录，于是验证点
  带着的范围永远不可能比「一个文件夹」更细。
  **条目现在可以是文件**（`backend/prompts.py`）也可以是目录
  （`backend/verification/`）—— 不新增字段、不新增对象，列表条目本身就两者
  兼是。文件条目只覆盖那一个文件；目录条目覆盖该目录及其下面的所有文件。
  **目录吸收它里面的文件**：同一条验证点两个都写了时，那条文件条目不再
  单独生效 —— 目录已经包含里面所有文件。只有不被任何目录条目覆盖的文件
  条目才生效。判据是纯字符串比较（`f == d` 或 `f.startswith(d + "/")`），
  不读磁盘，于是报告里显示的范围与复用判定读到的范围是同一条规则。
  **提示词教的是两步**：先列能确定的文件，再把剩下的用目录补上 ——
  尽量只指定文件，实在判断不了才回退成目录。文件路径必须逐字来自提示词
  给出的材料；而旧口径（「找不到范围写 `[]`」）与落盘闸门是冲突的：闸门
  拒收没有范围的验证点。
  **点名了不存在的文件，是放宽，不是拒收。** 生成端以前会在作者声明的
  路径指向树里没有的文件时拒掉整份计划；现在把那条放宽成它最近的已存在
  祖先目录并记一条 warning：范围宽最多多跑几条，范围猜错会让不该复用的
  结论被复用。形状错与越界的判定仍然是 fail closed。
  **文本里点名的文件仍然是文件**：文本推断以前把点名的文件降级成父目录，
  现在保留成文件条目 —— 有明确证据时范围就该更细。增量提示词补上了同样
  的规则，增量新增验证点的范围落地时会被归一化并收缩，不再原样搬运。

- **落库的每一条裁决都带着它所属轮次的实例 —— 身份，不是轮次号
  （`backend/verification_executor.py`、`backend/verification_agent.py`、
  `backend/verification_round_scope.py`）。**
  轮次计数器会被重置，所以同一个轮次**号**指着两轮不同的轮次；
  **实例**才是说「这条结论属于哪一轮」的东西。交接的两侧都按它分桶：
  执行器的实例桶回答「本轮是否已经判过它」与「哪些可以复用」。
  两个写入点先把实例盖在结论上（`_stamp_round`），再把字段手抄进落库
  的 payload 时把它丢了：执行器的生产路径（`_record_result`）与重跑
  出来的结论（`_record_rerun_verdict`）。父 VP 的 `SPLIT` 裁决
  （`backend/vp_split.py`）连轮次号与实例都没有。
  没有实例的结论**归不了位**：轮次号被两轮共用之后它就答不出自己属
  于哪一轮，而归不了位的结论既不是复用来源，也不是本轮已判。安全的
  一侧是「重跑」—— 于是续跑的那一轮被交出**零条**结论，从第一个验证
  点起全量重跑。

- **处于终态相位的计划，报出它那一行本该带的裁决，以及一个已经停下的
  时长（`backend/plan_state.py`、`backend/state_authority.py`、
  `backend/plan_status.py`、`backend/routes/verification.py`、
  `backend/routes/plans.py`）。**
  这里改了两处判定，两处都是关于「读者被告知了一条已经结束的计划什么
  样子」。
  第一处是**验证裁决**。相位处于终态的计划已经结束，所以一行仍然写着
  `running` 的 `plan_verification` 是错的那一半。词表只有一张表
  （`plan_state.TERMINAL_VERIFICATION_CLOSURES`）：`completed` 挣到
  `passed`（计划走到了那里 —— 那正是通过的轮次挣来的东西，而仓储早
  就按这个说法收尾）；`failed`、`import_failed`、`postprocess_failed`
  挣到 `failed`；`stopped` 与 `archived` 挣到 `loop_stopped`（这一轮
  是被截断的，它没有在自己的账上失败）。停止原因说的是哪一种：
  `plan_completed`、`plan_failed`、`plan_import_failed`、
  `plan_postprocess_failed`、`plan_stopped`、`plan_archived`。那些
  **就是**验证自己的结局的相位（`verification_passed`、
  `verification_loop_stopped`），以及那些根本不是结局的相位
  （`verification_failed`、`executing`、重新排队）都不在那张表里：前两
  个写下自己的裁决，后面的什么也不收。
  第二处是**时长**。`progress_view.runtime.elapsed_sec` 此前对每一条
  计划都是 `now` 减 `started_at`，永远算下去，于是两天前挂掉的计划的
  时长一直涨，涨到不再说明任何事。处于终态相位的计划现在拿「它结束
  的那一刻」来量 —— `plan_status._frozen_now` 读路由行自己的最后写入
  戳（`terminal_at`），并拿它当量尺 —— 而还在进行中的计划照旧拿
  `now` 量，与从前一样。
  读不出「结束那一刻」的终态计划保持旧行为：冻结的时长是一个关于
  「计划何时结束」的说法，而没人能背书的说法，比一个还在走的计时器更
  糟。
- **两个没有共同祖先的 commit 是错误状态，不是「未知」
  （`backend/verification_round_scope.py`、`backend/verification_lineage.py`）。**
  一轮的变更集回答的是「相对上一轮改了什么」，而这件事只有两棵树同源时才
  说得出来。`git diff A B` 在 A、B 互不相干时**不会失败** —— 它把两棵整树
  比一遍，于是变更集变成「每个文件都改了」，每一条复用判定都被否决，而
  **没有任何东西说明为什么**。轮次账本跟着 plan 目录走，而 worktree 是可以
  被换掉的：一份对着别的仓库或别的历史写下的账本，于是持续记着一个与被测
  树**没有共同祖先**的 commit —— 而这个缺陷一直看不见，因为它的结果看上去
  就是一次普通的全量重跑。
  现在变更集从两个 commit 的**共同祖先**算起；一对**没有**共同祖先的
  commit 抛 `UnrelatedHistoryError`，而不是回一个空变更集：空变更集读成的是
  「不知道变了什么」，而正是这个读法让缺陷潜伏了下来。git 自己答不出来
  （没装、超时、仓库坏了）时保留「未知」的读法 —— 只在这一处，而且与
  「知道是错的」**不混同**。
  现在基线只在**同血统**的实例里取；账本为每一条基线记下血统状态
  （`verified` / `unverified` / `foreign`）；只有 `verified` 的基线能在重写时
  留下，所以从按轮次号记的旧账本搬过来的基线不再被一轮一轮钉死；轮首自检
  拒绝开始一轮「树不在基线历史上」的验证；账本指着另一棵树的轮次被**阻断并
  上报**，而不是安安静静地全量重跑。

- **合并修复任务的探针现在问的是审核的结论，而不是「合并进来了吗」
  （`backend/base_drift.py`）。**
  一次**内容**被合并结果审核否决的合并，走的是和普通冲突修复一样的通道，
  拿到的也是同一个探针：`git merge-base --is-ancestor <base> HEAD && test -z
  "$(git ls-files -u)"`。这个探针回答的是「合并做完了吗」，而对审核修复
  任务来说，合并在任务出生那一刻**就已经做完了**：base 合进来了，没有
  未解决的冲突。于是探针在**正要修的那棵树上**是绿的，preflight 读成
  「已经做完了」，跳过子代理，下一轮又建出同一条修复任务 —— 2026-12-27
  这么转了 123 轮（00:29 到 00:47）。
  审核修复任务现在带的是 `_merge_audit_probe_command`：上面那两条事实
  **加上**审核对当前 HEAD 自己的结论。结论从计划的 `merge_audit.json`
  里读：一条 `head` 等于当前 HEAD、`status` 是 `review_passed` 或
  `auto_passed` 的记录。它是 fail closed 的：没有记录、记录读不出来、
  没有这条 HEAD 的记录、或者记录是 `review_failed` / `inconclusive`，
  一律算「没做完」，preflight 因此没法再跳过这件活。冲突修复任务保留
  自己的探针（它的判据确实就是「合并进来了、没有未解决冲突」）；审核
  修复任务拿不到计划目录时**不带**任何探针 —— 没有 `test_command` 的
  任务永远不会被跳过。

- **合并审核的记录在「这一次通过」时就落盘，不等整轮循环结束
  （`backend/verification_agent.py`）。**
  记录以前只在审核循环走完时写一次，所以服务器在两个合并之间关停，
  已经得到的结论就丢了：下次开机找不到这条通过记录，于是把所有合并
  重审一遍。2026-12-27 的现场：02:29–02:45 审过并通过 5 个合并，03:23
  服务器重启，记录没了 —— 下次开机把 14 个合并重审一遍，约 115 分钟的
  LLM 调用，去换一个早就已经得到的结论。现在每一次通过都在它被得到
  的地方落盘（`review_passed`，以及 `auto_passed` 那一支），被打断的
  审核就从断点接着走。

- **重启之后，计划还停在关停时它所在的地方（`backend/shutdown_checkpoint.py`、
  `backend/pause_state.py`、`backend/verification_loop.py`）。**
  一个计划一份 checkpoint 文件，文件里只有一个 `kind`。关停同时带走了
  一个执行**和**一个验证轮次的计划，那个字段只装得下其中一个，而清扫
  以前是写下第一个、跳过第二个 —— 验证侧自己的恢复因此是瞎的，计划只能
  等人来手工 promote（2026-12-27：轮次 00:47 被带走，计划一直坐到
  02:27）。现在文件会列出它覆盖的 kinds，恢复按这个列表读。而且
  **recovered** 条目是个鬼 —— 跑那个轮次的进程已经没了 —— 所以 watchdog
  不再把它当成活着的轮次：以前它会把这样的计划按硬上限整小时按住
  （每 30 秒一条 stale hold），而不是让轮次回到队列。

- **续跑的那一轮保住它选中的那棵树；全新一轮照旧 sync
  （`backend/verification_agent.py`）。**
  上游每合进一个 PR，`origin/main` 就往前走一步，而重启后接着跑的那一轮
  会把 base 合进它正在验的那棵树 —— 于是一轮验了两棵树：作用域记录记的
  是合并**前**的 HEAD，这一轮已经得出的结论被当成本轮自己的结论，还没
  跑的验证点却跑在合并**后**的树上；每一次合并还带来一轮合并审核。
  现在**续跑**同一轮实例的那一轮就在它自己选中的树上跑完 —— 漂移交给
  **收口闸门**：闸门在轮次结束时把 base 一次性合进来，下一轮按现有范围
  复用判据只重跑被合并变更影响的验证点。「续跑」由**轮次实例**决定
  （已经跑过的实例才是被接着跑的那个），不由 `resume` 决定，也不由轮次号
  决定。全新一轮照旧 sync，而且这一轮的作用域记录改在**合并之后**写，
  所以它记的是这一轮真正验的那棵树。

- **被关停杀掉的只读任务，不是「没人声明的杀」（`backend/server.py`、
  `backend/retry_ledger.py`、`backend/agent.py`）。**
  2026-12-26 18:30 :8000 重启 SIGKILL 掉一个执行子进程。它留在盘上的崩溃报告写的是
  `killed_unexpected` —— 「没人声明的信号」 —— 而当时正在跑的那个只读修复任务被重新
  派发，一次审计一次，直到刹车踩住，框架去问一个人：刚才明明是服务器自己关停时带走
  的那个任务。两个框架缺陷造成了这件事，这里两个都修了。
  **关停没有声明它即将执行的那次停止。** `stop_intent` 是那份账本，它告诉崩溃报告
  「这个死亡是不是有人故意的」；别的每一条杀进程的路径都在信号发出去之前先写这份
  声明，只有关停没有。`_shutdown_all_executions` 现在对即将发信号的 pid、以及账本清扫
  即将收割的那些执行器，先调 `declare_stop_batch`，理由写 `server_shutdown` ——
  绝不写 `stalled`：那个词会被读成「卡死」，任务会以更短的超时重新派发。被声明过的
  死亡是 `stopped_expected`：任务等着被续跑。
  **被任务自己的完成事实盖过去的崩溃记录，仍然被当成了这个任务的结局。**
  `death_class_for_task` 过去只管返回「最新一条提到这个任务的崩溃记录」，不管之后发生
  了什么，于是 10:30 那条崩溃记录，判了 10:48、13:19、14:10 都已完成的那个任务。
  现在：记录的 `crashed_at` 早于同一任务在 `executor_facts.jsonl` 里的 `task_completed`
  事实时，它返回 `None`；时间戳读不出来时，行为与从前逐字相同。
  **只读任务没有产出证据，于是它永远无法被判为完成。** `TaskEvidence` 现在带一个
  `no_file_changes` 字段：当 `files_to_modify` 恰好是 `__NO_FILE_CHANGES__` 哨兵时填上
  它，`has_output_evidence` 把它算作产出 —— 这类任务交回来的是答案，不是 diff，
  所以「没有 commit」根本不能说明它没干活。空 diff 早就在读同一个哨兵的那道闸门那里
  被接受了。点了真实文件名的任务、以及声明「不知道会改什么」哨兵的任务，判定照旧。

- **合并修复提示词现在说清了「受影响测试」是什么意思，也说清了什么不算
  （`backend/base_drift.py`）。**
  修复任务的描述过去只有一句话，叫执行者只跑受影响的测试、不跑全仓。真正执行这些任务的
  agent 把这句话读成了「跑整个目录」：一个把整个 `backend/tests/static_gates` 目录跑了
  两遍（177 个文件、1500+ 用例，每遍 10–25 分钟），撞上 60 分钟硬超时，在一个五文件的
  冲突上总共耗了 130 分钟；另一个在第一次 attempt 里跑了 `backend/tests/static_gates`
  （1504 passed）**和**整个 `backend/tests/unit`（14756 passed）。
  一句口号没法让执行者枚举出「受影响」，所以这条判据现在住在一个列表里 ——
  `_AFFECTED_TEST_SCOPE_LINES` —— `_conflict_repair_description` 与
  `_merge_audit_repair_description` 都 extend 它。这两处过去是各抄一份同一句话，
  而两份步骤走样（互相漂移）正是这么来的。
  这个列表说的是：**只有三类算受影响** —— 冲突文件本身（测试文件直接跑，生成物跑它的
  生成器 `--check`，文档/账本文件跑引用它的门禁）；直接覆盖这些文件的测试，用
  `grep -rl <path> backend/tests/static_gates/` 找；以及本任务自己的 `test_command`。
  它**逐条点名**了禁止的命令 —— `backend/tests/static_gates`（整目录）、
  `backend/tests/unit`、`backend/tests/integration`、`backend/tests`、裸 `pytest`、
  `scripts/run_tests.sh`、完整 CI —— 并说清理由：1500+ / 14000+ 个用例，跟一次合并没有
  对应关系，一遍 10–25 分钟，会把任务拖到 60 分钟硬超时。它定了**单条命令的上限**：
  5 分钟、或收集到 50 条用例，就立刻停下，缩小到具体测试文件再跑。它禁止那种把「跑测试」
  变成「等整套跑完」的轮询循环。它还说别人合并留下的红灯怎么办：只在报告里写一句不在
  本次合并范围内，不为「证明它是既有问题」去扫目录 —— 真要证明，就只对**那一个测试
  文件**做 baseline。

- **一次增量里"只新增、不作废"时，新增必须点名它核对过的那条验证点
  （`backend/verification_plan_delta.py`）。**
  替换式新增（作废掉旧判据、再加一条对的那条）照旧允许。要收紧的是**纯新增**，
  而此前这两种情形分不出来：`parse_delta_payload` 只查新增的 `reason` 非空，
  那就是全部了。
  一次增量里没有任何作废时，它就是一次**纯新增**，其中每一条新增都必须点名它
  核对过的现有验证点：`reason` 里出现一个仍在计划里的 `VP-0NN` 编号。什么都没
  点名、点名了计划里没有的编号、或者只点名了一条已废弃的验证点，都会被拒，
  并记进 `rejected_additions`。一次增量里至少作废了一条，那是**替换式**，
  不受这道门槛约束 —— 它做的本身就是"替换掉哪条旧判据"这件事。
  提示词画的是同一条线：`DELTA_SYSTEM_PROMPT` 与 `build_delta_prompt` 现在说，
  替换旧判据再新增一条是允许的；纯新增是例外，必须点名它核对过的那条验证点，
  并说明它为什么覆盖不到。它们还多一句：同一个失败不要另起一条新验证点 ——
  那个失败就用它自己那条验证点去验。
  这条规则有一个**明写的例外**：由整仓门禁（`full_ci`）失败带出来的缺陷。整仓
  门禁没过、而它的失败指向**一个具体的、能单独验证**的缺陷时，为那个缺陷新增
  一条针对性的验证点是允许的 —— 即使这一轮没有任何 `obsolete`：重跑一次整仓门禁
  代价很大，而一条针对性的验证点跑一次就能立刻检验出修好没有。它的 `reason`
  必须点名那条门禁验证点的编号，并写清那个具体缺陷是什么。
  `apply_delta` 的摘要里多了一个 `pure_additions` 列表，于是
  `plan_delta_evaluated` 事件一眼就能看出这一轮是不是"只增不换"。
- **子 agent 自己提交了交付物的任务，现在也会回写 `commit_sha`
  （`backend/agent.py`）。**
  SHA 回写只存在于 `_commit_task_changes` 的末尾 —— `rev_parse("HEAD")` →
  `update_task_commit_sha(task.id, sha)` —— 全仓没有第二个调用点。而子 agent
  自己跑了 `git commit` 的任务根本走不到那里：工作树是干净的，完成路径因此
  **故意**跳过检查点提交（空提交只会在历史里多一条树相同的记录），跳过提交
  的同时也跳过了跟在它后面的那次回写。
  2026-12-26，一个计划的 27 条 repair 任务把这件事摆了出来：24 行
  `plan_tasks` 的 `commit_sha` 是 NULL，而历史里为每一条都躺着一一对应的
  `[task-<id>]` 提交（`repair-24` → `72bd2702`）。提交在，行却什么都没说。
  现在跳过检查点提交时会从**历史**里读 SHA：标题以 `[task-<id>]` **开头**的
  最新一条提交 —— 与空 diff 闸门同一套判据，同一个提交的两次回答因此不会
  打架。必须是首行的开头：只出现在正文里的标记、或者更长 id 里的子串，都不
  算。找不到匹配提交就什么都不写 —— HEAD 不是猜的，它是别人的提交。仓库读
  不了、`git log` 失败或超时、标题不是合法 UTF-8，都只意味着「没有这个提交」：
  回写是尽力而为，绝不把一个已经交付的任务变成失败的任务。`_commit_task_changes`
  本身、以及跳过检查点提交的那个触发条件，都没有动。

- **读任务的 commit SHA 时，不再为「不是仓库的目录」spawn git
  （`backend/agent.py`）。**
  从历史里读任务的 commit SHA 意味着要跑一次 `git log` —— 而这个查找此前在拿到的
  每个目录里都跑，包括根本不是仓库的那些。在那种目录里 `git log` 只会回一句
  「fatal: not a git repository」，这个回答被丢掉，唯一留下的效果是一个白跑的
  进程。
  2026-12-26，这件事在它该被看见的地方被看见了：capacity-wait 的集成测试会数
  一数重试循环启动了哪些进程，用来证明「provider 回来」这件事的代价只有一次等待
  和一次重问。那条 `git log` 出现在这个计数里，断言因此破了。
  现在查找先问文件系统 —— `(project_dir / ".git").exists()` —— 对不是仓库根的目录
  直接回答「没有这个提交」，什么也不启动。worktree 的 `.git` 是文件而不是目录，
  所以这个检查两者都认；真实的 PDT `project_dir` 总是仓库或 worktree 的根。
  答案和以前一样，区别只是那个进程没有了。

- **base drift 合并修复任务不再有次数上限：冲突或合并审计没解决，验证轮就继续写
  下一条修复任务（`backend/verification_agent.py`、`backend/merge_audit.py`、
  `backend/failure_review.py`）。**
  上限是每个计划十条合并任务。合并任务一直失败的计划就停在那儿：这一轮**没有**写
  修复任务，验证循环拿不到任务 id，计划卡在 `base_drift_conflicts`，而那个冲突从来
  没人被要求去解决 —— 停下来的原因是**次数用完**，不是冲突被解决了。2026-12-26 就
  有一个计划这样死的：合并审计没过，预算 10/10 用完，这一轮以 `base_drift_conflicts`
  结束。
  两条路的上限都去掉了。**失败**的合并任务会拿到一条新任务（新 id）；被审计**否决**
  的合并会拿到一条新的审计修复任务，标题带「第 K 次」，派发器才不会把它当成上一条
  的重复。计划已有的合并任务数仍然会被读 —— 它是那个标题的编号来源 —— 但它不再
  决定任何事。
  因此 `attempts_exhausted` 不再产生。改动之前写的报告还带着它，
  `backend/failure_review.py` 仍然读它：旧计划的报告必须还读得懂。

- **空 diff 闸门现在认「一开始就声明了自己不改任何文件」的任务
  （`backend/agent.py`）。**
  闸门在把空 diff 读成失败之前会先问「这是不是 audit 类任务」，而此前这个问题只有
  两个答案：`verification_only` —— 由任务生成器的后处理打上，且要求任务还带一条非空
  `test_command`；以及 `_looks_like_audit_task` —— 它对**每一个** repair 任务都直接
  短路成 `False`：改不动东西的 repair 会让失败集合字节不变，loop 于是误报收敛。
  这两个信号都传不出「这个任务不欠一个 diff」这条事实 —— 作者写下来了。
  `files_to_modify` = `__NO_FILE_CHANGES__` 是框架自己的只读哨兵：生成器的提示词要求
  只读任务这样声明，写保护对这类任务本来就拒绝每一次写入。
  2026-12-25，一个正好声明了该哨兵、又没有 `test_command`、也没有 `verification_only`
  的只读 repair 任务，被空 diff 闸门判成 `empty_diff_no_changes` 失败；依赖它的任务
  随后被挂起，计划 loop 无可调度而停下。
  现在闸门的 `is_audit` 也读这个哨兵 —— **在闸门这一处**，而不是去放宽分类器。
  `_looks_like_audit_task` 里的 repair 短路没动，另外两处计算 `is_audit` 的地方
  （pre-flight 跳过、audit 第二遍）也没动。`files_to_modify` **不是**哨兵的 repair
  任务仍然是非 audit，空 diff 仍然失败。

- **跨轮复用现在只从「上一轮」取结论，「本轮已有的结论」也改由这一轮的**身份**
  回答，而不是由它的轮次号回答（`backend/verification_executor.py`、
  `backend/verification_round_scope.py`、`backend/verification_worker.py`、
  `backend/verification_loop.py`、`backend/verification_agent.py`）。**
  轮次**号**不是身份：`reset_rounds` 会把计数器拨回 1，重置之后同一个轮次号
  指着**两轮**不同的轮次（旧周期的第 3 轮与新周期的第 3 轮）。凡是拿轮次号当
  身份的地方都在这里失灵：复用的候选轮次是「所有轮次号 ≠ 当前的那几轮」，
  「本轮已经判过」读的是当前**轮次号**那个桶，交给 worker 的交接件也按**轮次号**
  筛。2026-12-24 就这样漏掉了一条验证点：新周期第 2 轮里 **FAILED** 的那一条，
  被旧周期第 3 轮的 **PASSED** 盖住，于是这一轮根本没派发它，把它当成本轮自己的
  结论报出去，整轮通过。
  现在一轮带一个**实例**号 —— 单调递增，计数器重置不影响它。轮次作用域记录按实例
  落盘（`verification_round_scope.json` → `instances`），每条裁决都盖上它所属的
  实例号，worker 也从环境里拿到它（`PDT_VERIFICATION_ROUND_INSTANCE`）。于是
  「上一轮」= 执行顺序上紧挨着当前轮的那一个实例 —— **一个**候选，按执行顺序找，
  不按轮次号找。
  复用判据本身一个字没改：`may_reuse`、`covers_missing_reason`、共享面与变更集
  还是那四条判据。改的只是「去哪一轮找」。
  续跑被打断的那一轮沿用它已经有的实例号，于是它被打断前跑出来的那部分仍然是
  **它自己的**；交接给 worker 的东西也就只有两样：上一轮实例的结论（复用的输入），
  以及**真的在续跑**时本轮实例自己的结论。
  实例号之前写的旧裁决只带轮次号。它们通过旧数据映射表落到某个实例上，且**只在
  落得毫无歧义时**才落（那个轮次号恰好只对应一个已记录的实例）；落不上的裁决属于
  哪个实例都不算 —— 它既不是复用来源，也不是「本轮已有的结论」，于是重跑。

- **合并结果既不是任何一方时，验证轮会先交给一个独立 Agent 复核，再决定要不要验
  这一棵树（`backend/verification_agent.py`、`backend/merge_audit.py`、
  `backend/base_drift.py`）。**
  base drift 回答的是「分支落后 base 了吗」，回答不了「这次合并的结果是两边想要的吗」。
  它的接受条件（`git merge-base --is-ancestor <target> HEAD && test -z "$(git
  ls-files -u)"`）对**任何发生过**的合并都成立 —— 包括一个把冲突解成了两边都没写过的
  内容的合并。2026-12-24 就出了这样的事：一个计划把 `origin/main` 合进来，把
  `docs/judgment_points.json` 解成了**第三个版本** —— 既不是 base 的 985 条，也不是
  ours 的 985 条、theirs 的 986 条，而是 1261 条的普查机器输出，替换掉了两份人工策展
  的列表。树是绿的，13 个验证点在下一轮才炸。
  现在验证轮在 preflight 里跑一次**合并结果审计**：位置在 base drift 之后、二进制
  新鲜度之前。分类是**确定性**的（纯 git plumbing，不调模型）：对两侧都改过的每个
  路径，比对 base / ours / theirs / result 四个 blob —— 结果等于某一方就是平凡情况。
  结果**两边都不是**（`synthesized`），或者某一侧的改动被回退成了 base
  （`dropped_change`），交给一个**独立 Agent** 复核：给它合并本身、四个 blob、三份
  diff 和仓库本身（只读）。它的回答要过契约检查，不合规就带着具体原因再问一次。
  **fail-closed**：叫不到 Agent、或者反复不给合形状的回答，本轮**阻断**
  （`reason: "auditor_unavailable"`），绝不因为出错就放行。
  复核失败会阻断本轮，并经既有的 base-drift 修复通道变成一条**修复任务**：标题是
  自己的（`合并结果审计未通过 <base>：修正 N 个文件的合并结果（第 K 次）`），所以
  派单器不会把它当成同一个 base 的普通冲突修复的重复；说明里点名审计发现的问题，
  并写清要做什么：按 base/ours/theirs 的意图重新解这个合并、**两侧**的改动都要留，
  不要拿生成出来的内容替换人工策展的内容。
  审计只管 **first-parent** 链上的合并（`git rev-list --first-parent --merges HEAD`）
  —— base 仓库自己的 PR 合并历史不归本计划审。审计刚开始看时计划**已经带着**的合并
  记成**基线**（计划目录里的 `backend/merge_audit.json`），只记不审；被复核的文件没
  变的合并不再复核一遍：过了的不花第二遍钱，失败的按同一份结论再阻断一次。

- **被重启打断的验证轮现在由自动入口真正续跑，而且本轮已经答过的验证点不会
  再问一遍（`backend/verification_loop.py`、`backend/verification_executor.py`、
  `backend/routes/verification.py`）。**
  关机 checkpoint 开始覆盖委派轮（上一条改动）之后，重启恢复仍然没把这一轮跑起来：
  恢复出来的记录是个**幽灵**（`verification_status=running`、`recovered=True`、
  没有活线程），而自动入口的防重复守卫只看状态，于是跳过这一轮、轮子无人拥有，
  同时空转的执行器退出把计划推成 `completed`。手动 `/start` 路由自 2026-10-20
  起就把这种幽灵降级为 `pending`，自动入口现在也一样；而真正的**拒绝**（一个
  活着的轮确实拥有该计划）会置 `outcome.refused`，计划不会被推成 `completed`
  而压在拥有它的那一轮下面。手动路由算出的 `resumed` 答案现在随交接一起带过去、
  不再被丢掉，被打断的**第 1 轮**不会又被当成全新一轮派发。本轮已经记下的结论
  也在翻更早轮次之前先答 `already_concluded_this_round`（按定义指纹把关，改写
  过的验证点仍会重问），不再被说成 `prev_verdict_missing` / `changed_intersect`
  而被重派。

- **委派 worker 跑的验证轮现在也会在关机时写 checkpoint，判定块通过后的结论
  会落盘（`backend/verification_agent.py`、`backend/server.py`）。**
  两处让被打断的验证轮把已经付过的代价丢掉的地方。
  **关机 checkpoint 原先盖不住委派轮。** 写入方拿到的只有进程内 legacy 轮那张
  表，并按 `verification_status` 为 `running` 挑计划；委派轮的记录是 worker 的
  handle（process / role / epoch / token / plan_dir，没有状态字段），于是被跳过，
  拿不到 `pause_state.json`，下次 boot 的恢复扫描也就没有东西可重排队 —— 这一轮
  只能人工重起。`_shutdown_checkpoint_pass` 现在交给写入方的是合并视图：仍在跑的
  委派轮（其 handle 的进程仍在运行，合成 `verification_status=running`，轮次号取
  自记录或行），于是被 server 带走的这一轮会被写下来、下次 boot 自动续跑。
  **判定阶段的分块结论原先只在内存里。** 现在每个通过 `_validate_judgment_chunk`
  的块都即时落盘：计划目录下的 `judgment_chunk_cache/<sha256(prompt)>.json`，原子
  写，带版本、轮次与 chunk ids。同一轮再次进入判定时读回该条目、重新过一遍 chunk
  契约校验后直接使用，不再问一次模型；结果变了 prompt 哈希就变了，不会命中，别的
  轮的条目也不会被用。

- **判定块的那一次提问现在跑在一个能活过进程的会话里
  （`backend/verification_agent.py`）。**
  上面那条 chunk 缓存救的是**已经整块回来**的块；还在问的那一块它救不了 ——
  于是一块被问了一半被打断的块只能从头再问一遍，2026-12-23 就有一块在 SIGTERM
  到达时还在问。
  现在这一块的提问跑在一个会话里，会话 id 记在计划自己的 sidecar
  （`.pdt-sessions.json`）里，走的是执行阶段给每个任务用的那三步里的**后两步**
  （`agent._make_task_session`）：记着的 id 指向一个已经存在的会话，会被重开
  （`--resume`）；没有记录时 id 被**钉住**（由计划、轮次与这一块的 prompt 哈希
  推出来），并在**派发之前**就写下去，于是下一个进程找得到它。key 是
  `judgment:<round>:<sha256(prompt)[:16]>`：同一轮的两块是两个会话，别的轮次是
  另一个会话，结果变了的那块也是新的。裁决口径没变：整块回来的块仍然要先过
  `_validate_judgment_chunk` 才被采用。

- **post-repair 回调在 repair-task 生成失败时下一轮重试，不再当成「没有要修的」排空（`backend/verification_loop.py`）。** 修复任务生成器出故障（provider 调用超时或返回不可用内容）且仍有失败项时，orchestrator 会在结果里报 `repair_generation_error`、任务列表为空。主循环一直分得清「生成失败」与「没有要修的」—— 记 `repair_generation_failed`、`empty_parse` 时问人、下一轮重试 —— 但 post-repair 回调 `_on_repair_complete` 只读 `repair_tasks`，于是生成失败掉进「no repair tasks — routing to executing to drain」死路：执行器空转，回到回调，轮次预算用尽后以 `max_rounds_reached` 收尾。回调现在按与主循环相同的顺序（先合并 DB 里 pending 的 RP-* 修复任务）做同样的区分：记录失败、`empty_parse` 问人、预算用尽前先问人再写终态，否则重入下一轮重试生成。同一回调的死路也一并对齐：本轮确有失败项却没有任何修复任务（且不是生成失败）时，改为问人并以 `failures_without_repair_tasks` 收尾，不再路由去 executing 排空。

- **一条 `code_review` 验证点必须点名它审的文件，判定块的答案在检查之前先归一化
  （`backend/verification_plan_delta.py`、`backend/verification_agent.py`）。**
  判定面上两处契约漏洞，用同一种修法补上 —— 这件事得说清它**关于什么**，而一份
  形状不对的答案要在**被封存之前**就被拒掉。
  **审查对象是判据自己的事。** 对题检查从 `expected_result` 里读审查对象 ——
  判据点名了、且仓库里真实存在的那个文件。于是判据里只写了函数名、`<fake>/...`
  占位路径、或者括号里顺带提到的工具脚本时，那个**工具脚本**就被当成了审查对象，
  裁决没写它的名字就被改判 FAILED。`covers_paths` 是这条验证点的**范围**，不是
  「这次到底审了谁」的权威，所以修法在生成侧：一条 `code_review` 验证点**被新增**时，
  `vp_definition_gaps()` 现在拒掉
  `expected_result` 里一个仓库路径都没点名的 `code_review` 验证点
  （`vp_definition_gap_code_code_review_no_review_target`），并且在本轮改了哪些
  文件已知时，拒掉点名了**本轮根本没改**的文件的验证点。这条拒绝只作用在**生成侧**：
  分派护栏对计划里**既有**的验证点保持旧行为 —— 这条规则之前写下的判据不会被追溯否决。
  增量提示词与初始计划
  提示词都教这个形状（「审查对象：`tests/security/example.py` —— …」），增量提示词的任务清单
  现在还带上每条新任务的 `files_to_modify`，模型照着它就能点出自己要审的文件。
  点不出审查对象的验证点拿不到 id：它在**发号之前**就被拒掉 —— 与缺 `ci_entry`
  的 `full_ci` 同级。
  **换了个形状的答案是同一个答案。** 框架要的是 chunk 文档，但模型可能回一个裸
  verdict（`{"id": ..., "status": ...}`），或者把 verdict 们直接写成顶层数组。两者
  都被归一化成文档形状，之后的 id / status / 字段类型规则**一条都不改**；裸 verdict
  只在这一块**恰好问了一个 id**、且答的正是那个 id 时才被接受 —— 截断答案那个形状
  （一条 verdict 顶了好几个 id）照旧被拒。**一块始终没回来的判定，会把它最后那次
  回答留下来**：失败带着原始回答的截断片段（不超过 800 字符），于是日志里说的是
  **回来的是什么**，而不只是「有东西没回来」。

- **在飞词表与重排队词表去掉了两个持久列从来就没带过的词
  （`backend/verification_loop.py`、`backend/server.py`、
  `backend/shutdown_checkpoint.py`）。**
  `repairing` 与 `rerunning` 是更早一代设计里的在飞词。今天再没有代码把它们写进
  `verification_status` —— 修复相位保留那一轮自己的判词、下一轮说的是 `running`
  —— 库在持久列上强制的那套封闭词表（`_VERIFICATION_STATUSES`）里也没有
  这两个词。于是启动时（状态是从行上读下来的）重排队集合里的这两个成员永远不可能
  命中：它们是一个活集合里的死词。现在在飞集合只剩 `running`，重排队集合是
  `running` / `failed`，而**任何可达状态的答案都没有变**：说 `running` 的行与说
  `failed` 的行照旧被重排队。
  **形式化协议模型现在说的是代码真正在用的那套规则。** 模型逐词说着产品那套封闭
  的状态词表。启动扫描只在「有东西可恢复」的时候才把一轮的内存记录恢复出来 ——
  计划自己的 runtime state，或者那份证明这一轮被打断的关停检查点；两样都没有的
  `running` 行是被有意放过的，因为一行在计划正做别的事时还说着 `running`，它不是
  一轮活着的轮次。写终态的那一侧只认**持久**的证据 —— 盘上那份新鲜的验证关停检查点
  —— 而不认进程内的标记：标记随进程一起没了，它守着的那次写入却活得比它久。对拍
  那一份测试现在断言两侧**一致**（恢复与崩溃写手都是），而不是把两者之间的差异
  钉住。

- **被服务器一起带走的验证轮是「被中断」，不是「崩溃」—— 而把它放回队列的启动恢复
  现在真的跑起来了（`backend/verification_loop.py`、
  `backend/routes/verification.py`、`backend/server.py`）。**
  后端被 SIGTERM 时还在跑的验证轮是**被放下**，不是**坏了**：它对产品什么也没说，
  而崩溃终态（`failed` / `post_repair_verification_crashed`）是一个关于产品的
  终局回答。过去这个终态照样会被写下去 —— 因为 worker 的退出码只要不是**操作员**
  停的就被读成「failed」，而「服务器自己把它杀了」根本不在那个写终态的人认识的
  答案里。
  **worker 的退出码现在对着关停来分类。** 服务器正在关停时（或者计划带着一份新鲜
  的 `server_shutdown` 验证检查点时）的非零退出码是**一次中断**，这一轮不写任何
  终态就结束。操作员的停止保留自己的词，服务器的关停也有自己的词，两者往上走
  时仍然分得开。
  **写崩溃终态的那几处现在会先问「这一轮是不是被中断了」。** 修复后回调的兜底
  except、纯拆分链的兜底 except、主循环的兜底 except 都先问再写：真崩了的轮次
  仍然以 `failed` 收场、用它自己的原因 —— 这道闸是单向的，它只能放过它**能证明**
  的关停。
  **验证侧现在带着与执行侧（2026-09-23 起）一样的关停证据。**
  `server._begin_shutdown()` 会给每一个当时在飞的验证轮打上标记，计划自己的记录
  于是能回答「服务器是不是在这一轮底下走的」—— 那个判断死掉 worker 的人要用的
  就是这个答案。跨重启则由盘上的检查点作证。
  **启动恢复现在读计划自己那一行。** 过去它是通过一个读端读那一行的，而那个读端
  对每个 `runtime_state` 可选列为 NULL 的计划都答 `None` —— 生产上这一列对**每个**
  计划都是 NULL，因为正常验证路径上没有任何代码写它。于是扫描跳过了每一个计划，
  它承载的两条恢复（关停重排队，以及「把竞态写手留下的 `failed` 收回来」）在生产
  上一次都没跑过。现在这一行自己的状态与起始时间戳由一个**不依赖那一列**的读端
  读出，于是一份新鲜的 `server_shutdown` 检查点会把计划放回队列，并顺手收走那个
  错误的崩溃终态。既没有 runtime state 也没有检查点的计划**仍然不会被读进内存**
  —— 这一条行为没有变。

- **自动验证入口现在续跑它该跑的那一轮，而复用判断能看见**所有**更早的轮次 ——
  不只是紧挨着的那一轮（`backend/verification_loop.py`、
  `backend/verification_executor.py`、`backend/verification_round_scope.py`、
  `backend/verification_agent.py`）。**
  自动入口（「执行完了 → 去验证」那条交接）过去**永远**从第 1 轮开始：只有手动
  的 `POST /api/verification/{id}/start` 才会去问「该跑哪一轮」。于是被服务器
  自己的关停打断的第 3 轮回来时成了「第 1 轮」：`init_round(round_n=1)` 把
  `plan_verification.round` 覆写成 1（3 → 1），复用判断于是去找「第 0 轮」、
  什么也没找到，42 个验证点对着已经验过三遍的树全部重派。
  **两个入口现在用同一套办法问同一个问题。** 自动入口通过
  `routes.verification._resolve_start_round`（手动入口的那套判断）解析自己的
  轮次：被打断或被挂起的轮次（`running` / `loop_stopped` /
  `waiting_for_quota`）**原地**续跑，一份真实的检查点续跑它指名的那一轮，而真的
  跑完的轮次由下一轮接上。从没验过的计划仍然从第 1 轮开始，计划自己那一行的轮次
  也不再被覆写。
  **续跑的那一轮会拿回自己已经得出的结论。** 父侧把裁决交给 worker 的那份交接
  现在带着续跑这一轮自己的裁决，于是这一轮里已经有结论的验证点不会被重派。
  **复用的来源是本轮之外的**每一轮** —— 不只是 `current - 1`。** 候选轮次按轮号
  **从高到低**扫，每一轮对着**它自己**记下的 commit（那一轮记录里的 `head_sha`）
  到当前 HEAD 的变更集判；第一个通过判据的轮次就是来源，账本会写明它
  （`reused_from_round`）。不知道自己 commit 的候选轮次被跳过 —— 安全的一侧是重跑。
  判据本身一个字没改：PASSED、范围可用、与变更集不相交、不命中共享面。
  **一轮的基线回落到「轮号小于它、且知道自己 commit 的最近一轮」。** 基线过去只认
  N−1 那一轮，于是 N−1 没有记录时变更集就成了「不知道」（「什么都没变」与
  「不知道」不是一回事），读的人一律退回全量重跑。已经记在案的基线在重写时留着，
  变更集从它重新算一遍。

- **验证轮改成**一块一块**地判定，报告由框架拼装
  （`backend/verification_agent.py`、`backend/prompts.py`）。**
  这一轮 98 条结果过去被切成 3 批（48 / 39 / 11）发出去，每批都向模型要**一整份
  报告**。一份 37–59KB 字符的回答已经越过输出 token 上限：三次里有两次撞上了，
  CLI 自动续写，续写的那半截被拼在截断的那半截**后面**。解析器随后从这份坏掉
  的文档里切出了第一个**配对成功的内层对象**，于是这一轮收到的是一条
  `{"id", "status", "actual_result", "evidence"}`，而不是一份报告 —— 连续三轮都
  死在 `Missing required field: overall_status` 上，退回确定性报告。
  **现在模型每次只判一小块，JSON 由框架拼。** 这一轮的结果被切成每块最多 4 条
  验证点（`JUDGMENT_CHUNK_MAX_ITEMS`，旁边还有字符预算与重问预算 —— 三个都是
  具名常量），每块单独问、单独校验：顶层必须是这一块的文档、id 必须**恰好**是
  这一块的 id、每条判定的状态必须是框架认识的词。报告的外层 —— `overall_status`、
  `summary`、以及需求偏离的汇总 —— 现在**由框架**从条目算出来（与记账层用的是
  同一份派生，条目仍然是证据）；模型交的是逐条判定，不是对判定的判词。
  **坏块只坏这一块。** 截断的、坏掉的、少了 id 的、或者写了一个框架不认识的
  状态的块，会**只重问这一块**，第二次提问里带着上一次错在哪；已经完整回来的
  那些块保留自己的判定，整轮**不重来**。只有这一块自己的重试也耗尽时，这一轮
  才走既有的降级路径：由执行器自己的结果生成那份确定性报告 —— 完整的，且带着
  「哪些判决没回来」的证据。「截断 + 续写」两段拼接出来的回答不再被当成合法回答：
  它过不了这一块的形状校验，于是这一块被重问。
  **既有护栏语义不变**：`_drop_unasked_verdicts` 仍然把这一轮没问过的验证点摘掉
  （先重问这一块；反复出现的 id 会被摘掉，而不是连整轮一起扔掉），判决集合的
  完整性检查仍然拒绝一份短集合，`_seal_single_batch_judgment` /
  `_merge_judgment_parts` / `_derive_overall_status` /
  `_attach_failed_assertions` / `_persist_fallback_report` 都没有改。判定提示词的
  **判定规则与证据规范没有削弱**，只有「输出格式」一段按新协议改写。

- **验证轮的进度在轮**进行当中**就落进数据库，而跨轮复用判断成了一个独立的
  轮级阶段（`backend/routes/verification.py`、`backend/executor_facts.py`、
  `backend/verification_worker.py`、`backend/verification_executor.py`、
  `backend/verification_agent.py`、
  `backend/state_machine/repositories/verification_repository.py`、
  `backend/notifications/cards.py`）。**
  验证轮跑在子进程里。子进程把裁决与进度写成**事实**，由父进程落进
  `state.db`。过去父进程只在**子进程退出之后**落一次 —— 于是一个跑了九十分钟
  的轮次，整整九十分钟里 `plan_verification` 那一行都是空的，
  `/api/verification/{id}/progress` 答的是 404 `404 verification not started`，
  飞书卡片上什么都看不到。**在跑的轮次和死掉的轮次长得一模一样。**
  **现在父进程在轮次运行当中就 pump。** 每隔几秒它把新到的事实读进来落库，
  于是这一轮的裁决与进度在轮次**还在跑**的时候就进了数据库、上了接口、上了
  卡片。这次读是**增量的** —— 父进程记着自己读到的字节位置，所以长计划的
  事实文件（几十 MB）不会定时被整个重新解析一遍；写到一半的事实留给下一次读，
  而不是被丢掉。游标写在计划目录旁边的一个小 sidecar 里，所以丢了 handle 的
  父进程（重启）能接着上次的位置走，而不是把同一条裁决再追加一遍。
  **轮内的 pump 不判断任何事，也不推动任何一步。** 它不打轮次阶段（轮内跑的
  时候轮次仍然是「在等 worker」），pump 失败只记一条日志就过去 —— 子进程的退出码
  才是事实，pump 既不能打断等待，也不能推迟退出被看见的那一刻。
  **跨轮复用判断现在是一个归一化的轮级阶段**
  （`backend/verification_executor.py`、`backend/verification_worker.py`）。
  它在派发任何验证点之前跑，每条验证点产出一条记录 —— 复用还是重跑、归一化的
  原因（`reused_from_round`、`already_concluded_this_round`、
  `no_previous_round`、`prev_verdict_missing`、`prev_not_passed`、
  `no_round_scope`、`shared_surface`、`changed_intersect`，以及缺范围那条原因
  的原文）、以及结论来自哪一轮。这份判断由**框架**算出来 —— 不问模型 ——
  它把过去看不见的东西说出来了：这一轮到底真跑了多少条验证点，多少条是从上一轮
  拿来的。**哪些验证点被复用并没有变** —— 复用判据与 `reused_from_round` 的
  落账口径一个字都没动，变的只是这份判断被说出来了。
  **这份判断与其他一切走同一条道进状态**
  （`backend/state_machine/repositories/verification_repository.py`）：
  它落在 `progress_state` 的 `reuse` 键下，而实时的进度视图是**合并**进这一列
  而不是整列覆盖 —— 一次进度写入不再把判断抹掉（反之亦然）。`/progress` 会带上
  这份判断，卡片上多一行：复用了几条、本轮要跑几条。
- **base 漂移合并的额度改成 10 次，而拒绝建修复任务的那一轮会说清原因
  （`backend/verification_agent.py`、`backend/failure_review.py`）。**
  2026-12-22 实测：一个长期运行的 plan 因 base 漂移
  合并冲突（8 个文件）被拦，而守卫拒绝建修复任务 —— 该 plan 历史上已有 5 条
  base 漂移合并任务，额度当时是 3。那一轮被拦、计划失败，失败复盘的 suggestion
  是兜底句「建议重跑验证或人工排查」，没人看得到真正的原因是额度用尽。
  `MAX_BASE_DRIFT_MERGE_ATTEMPTS` 现在是 **10**：上限仍在（无上限重试正是这道守卫
  要挡的无尽任务流），但一个在多轮里反复撞上同一次漂移的计划，不再三轮就耗光
  额度。计数口径不变 —— completed 的合并照样计入，因为它本来就是这个 plan 做过
  的一次合并。
  **拒绝现在也是报告里的一条事实。** 没建出修复任务时，原因跟着被拦的报告一起
  走（`base_drift_conflicts.base_drift_repair_task_declined`）：额度用尽
  （`attempts_exhausted`，带上已用次数与上限）、任务建不出来、或者任务写不进去。
  被拦报告的 summary 也重写成能塞进失败复盘读取首段的 300 字 —— 过去它把冲突
  路径列全，被 300 字上限截在半截路径上，operator 读到的是半个文件名而不是原因。
  **失败复盘现在说清真正发生了什么**（`backend/failure_review.py`）：
  `base_drift_conflicts` 这一类停驻有自己的 suggestion —— 已有的修复任务、或者
  用尽的额度、或者「人工解冲突后重跑」—— 不再用那句兜底句（它让人去重跑一轮
  不可能通过的验证）。复盘还会在报告带有 `_metadata.round` 时优先用它，缺失时回退
  `_metadata.current_round`（验证写的是后者），复盘不再被记到第 0 轮上。
- **验证轮内的二进制新鲜度检查改为每轮 single-flight 共享一次
  （`backend/verification_agent.py`、`backend/binary_freshness.py`）。**
  过去一轮里每个验证点各自扫一遍全仓 —— 纯 Python 树上那是一次纯 Python 的
  `stat` 全量遍历，于是同时开扫的 N 个验证点不是在并行，而是在互抢 GIL
  （本仓实测：1 线程 2.8s、2 线程 5.8s、4 线程 15.6s、8 线程 148s、
  22 线程 >280s；61 个验证点的一轮在第一条 `binary_freshness_pass` 之前
  静默了 698 秒）。
  **现在一轮之内这棵树只扫一次**，轮首预检与每个验证点拿到的是**同一个**
  `FreshnessReport` 对象，由新增的 `_FreshnessCheckCoordinator` 负责。重建成功
  会作废这份共享判决一次，随后的重扫同样只有一次 —— 一轮最多两次真扫描
  （首查 + 重建后重扫），不再是每个验证点一次。
  **不变的是证据**：每个验证点仍各自记一条
  `binary_stale_detected` / `binary_stale_blocked` / `binary_freshness_pass`
  审计行，也仍各自拿到自己的裁决 —— 共享的是那次计算，不是那条记录。判为 stale
  的二进制仍会 BLOCK 每一个判到它的验证点，判为 fresh 的仍放行每一个。
  有一处后果要点名：**重建失败**之后，本轮的「再看一遍」复用首查判决而不再扫
  全仓 —— 树没变，两种做法给出的判决（stale）也一样。
- **empty-diff 闸门现在会数出子 agent 已经**提交**的交付物；已经提交过的任务
  可以带着空 diff 重跑（`backend/agent.py`）。**
  `git_manager.get_changed_files()` 报的是**工作区**（`index.diff(None)` 加上
  `untracked_files`），所以一个自己跑了 `git commit` 的子 agent 会把工作区留得
  干干净净，执行器于是得出「这个任务什么都没产出」的结论 —— 而交付物一直躺在
  历史里。因此改动集现在会**再数一遍**：从本次 attempt 的基线算起，提交也算它
  本该算的那一次改动。排除规则仍是闸门原本就有的那几条：运行时自己的账本
  （`plans/`、`tmp/`、`.pdt/`、`*.lock`、`*.log`）以及计划的
  `tasks.json` / `tasks.lock` 永远不算交付物。
  另外，已经有 `[task-id]` checkpoint commit 的任务可以带着空 diff 重跑 ——
  那是一次合法的 no-op 重跑，因为那个 commit **就是**「活已经干完」的持久记录，
  而且 reset 之后、换了新基线之后它依然成立。没有 prior commit 时行为一字不改：
  首次运行任务的空 diff 仍然是失败。
  **被拒写的 marker 现在归属于做出它的那一次 attempt。** Edit/Write 闸门把每一次
  被拒的路径记在一个**按任务**命名的文件里，执行器在给失败分类时再把它读回来；
  于是 attempt 1 留下的 marker 会被当成 attempt 2 自己的事实读回去，这个任务被
  报成一个它从未犯过的未声明写入 —— 重试提示还指向了另一次尝试的错误。现在这个
  marker 在每次 attempt 开始时、在子 agent 跑之前就被丢掉，所以分类能读到的只有
  当前这一次 attempt 的拒绝。
  新增测试：`backend/tests/unit/test_empty_diff_sees_committed_work.py`。
  `docs/framework-map/annotations.json` 与 `docs/framework-map/graph.json`
  同步更新了这次改动挪动的行号引用。
  **改动集现在只算这个任务自己的。** 别的任务明摆着拥有的路径 —— 同一个微层里
  用自己的 `[task-<id>]` 标签提交了它的兄弟任务 —— 会被排除掉，跟未声明写入
  闸门的排除方式一模一样；以前这种提交会让一个什么都没干的任务看起来有产出，
  空 diff 闸门就会把它放行。
  **已经提交过的交付物不再换来一个空 checkpoint commit。** 完成路径以前无条件
  要一个 checkpoint commit，而 `git add -A` + `index.commit` 在干净树上不会
  失败 —— 它会写出一个树同父的 commit，执行器还把这个 commit 的 sha 写回任务
  的 `commit_sha`。现在只有树里确实有东西要记录时才写这个 commit。
  **而且 `[task-<id>]` 标签必须出现在提交消息的开头。** `git log --grep` 匹配
  消息里的任意位置 —— 正文也算 —— 所以一条只是「提到」这个标签的提交以前就能
  满足「这个任务已经交付过」的检查；现在改成逐条手工比对消息开头。

- **验证/修复环的 7 个框架缺陷修复（`backend/verification_loop.py`、
  `backend/verification_agent.py`、`backend/verification_executor.py`、
  `backend/verification_worker.py`、`backend/verification_round_scope.py`、
  `backend/agent.py`、`backend/quota_resume.py`、`backend/routes/verification.py`）。**
  repair 重入从持久化的权威轮次续跑，不再重置回第 1 轮；配额恢复续跑被中断
  或停放的当前轮，不再跳过它；`released_rounds` 只是审计轨迹。repair 退出时
  写明 `stop_reason`（优雅关停为 `server_shutdown`），启动时清掉上一轮残留；
  启动对账识别 shutdown-parked 的 repair/verification 运行，把计划放回可自动
  启动的相位并释放 scheduler 槽位。配额恢复把 `unreadable` 读数按不可用处理，
  把 `wait_sec` 作为硬性最早恢复时间，全部 routed provider 持续不可读时以
  `quota_unreadable` 停驻。FAILED/DEFERRED 结果一律进入判定 —— 输入超过预算
  时拆成多次判定再合并 —— 判定合并门拒绝缺项、重复与未知 id。验证计划生成端
  为每条新验证点声明 `covers_paths`（fail-closed），worker 的复用播种读取
  上一轮的 verdict，使 `reused_from_round` 可统计。

- **`files_to_modify` 的条目可以写目录，并且被读作对该子树的声明
  （`backend/agent.py`、`backend/file_claims.py`、`backend/coding_tool.py`、
  `backend/file_lock_broker.py`、`backend/verification_rules.py`）。**
  以前每个条目都被读成一个文件名，目录条目直接被拒；于是要建一棵全新目录树
  （`backend/app/db/`）的任务没有合法写法，干完活之后被判成未声明写入。
  目录声明（以 `/` 结尾、或指向一个已存在目录的条目）现在按路径分隔符边界
  覆盖它下面所有路径 —— `backend/app/db/` 覆盖 `backend/app/db/schema.py`，
  不覆盖 `backend/app/db2/x.py`。写闸门、未声明写闸门、micro-layer 冲突
  规划器、锁 broker 与 VP-006 审计共用 `backend/file_claims.py` 里同一条
  覆盖/重叠规则；两份声明当且仅当一方覆盖另一方时冲突，因此目录声明会与
  碰它下面文件的任务串行，而同一目录下两个不同文件仍然并行。退化的目录声明
  （项目根、空串、绝对路径或含 `..`）在拿任何锁之前就被拒绝。

- **终局判官现在会说出本轮失败的验证点各自怎么办，框架照此执行
  （`backend/verification/terminal_analysis.py`、
  `backend/hitl/terminal_decision_port.py`、
  `backend/verification_plan_delta.py`，commit `bec57b75`）。**
  判官的答案以前只能说「判据要重写」，而重写留给别人 —— 这是整条链上唯一
  一条谁也执行不了的结论：必须写新判据的那一方，正是读懂了失败的那一方。
  现在答案带一份 `disposition`：`obsolete`（判据不成立、予以作废）、`keep`
  （判据仍然成立）与 `add`（补上的验证点，写成完整定义而不是标题）。这份处置
  是本轮失败点的一个**划分** —— 每个失败点恰好被判一次，两个列表各判一次 ——
  而 `revise_criterion` 的答案若不带处置就被**拒绝**：分析作废，本轮回落到
  事实问句，于是判据再也不会被留给「别人来重写」。
  执行端从决策的 sidecar 记录里读出处置，把它变成一份 **plan delta**：
  `obsolete` 的点被标作废，`add` 的点带着自己的定义落盘（连同它们自己的
  `covers_paths` —— `backend/verification_plan_delta.py` 现在会把它透传下去，
  而不是让它在写进计划文件的路上落地即丢），`keep` 的点原样不动 —— 仍然留在
  根因链上，因为它们仍然挡在计划与人之间。**任何验证点都不会被原地改写**：
  不成立的判据被作废并被替换，而不是被改字。处置出现之前记下的决策回落到旧
  行为（把本轮失败点全部作废），而什么也没改动的增量会被报成失败，而不是
  一次空成功。

- **验证子 agent 现在只按本验证点自己的判据判它，不按别的
  （`backend/verification_subagent.py`，commit `bec57b75`）。**
  verdict 只回答一个问题：本 VP 的 `Expected result` 里**每一条**判据在这棵树上
  是否成立。判 `FAILED` 必须点名是哪一条判据不成立，并引用它；每一条判据都
  成立时判 `PASSED` —— 哪怕子 agent 看到了别的问题，那些问题写进 `reasons`
  当观察，而不是写进 verdict。整树门禁红、别的测试红、别的 VP 失败、PRD 级
  全局验收标准（例如「整树门禁 0 failed」「PR CI 绿」）以及仓库级规则
  （`AGENTS.md`）**都不是**判本点失败的依据：一条 Phase 1 的局部点拿整棵树
  去判，报出的是一个它并不验证的失败。全量验收归 Phase 2 的 `full_ci` /
  `e2e` 验证点，或者归拥有那条判据的验证点。

- **生成、复用或由计划增量新增的验证点，现在会自动从文本里明确点名的仓库
  路径推断 `covers_paths`（`backend/verification_agent.py`、
  `backend/verification_scope_backfill.py`）。**
  `may_reuse` 要求非空范围，而既不自己声明、又无法从 `source_task_ids`
  派生的 VP 每轮都会重跑 —— 生成路径的 `create_empty=True` 给每条 VP 都建了
  这个键（常常是 `[]`），却从来没有东西把它补上。现在在
  `_attach_covers_paths` 之后，生成路径、磁盘计划复用路径，以及计划增量护栏
  （`_plan_delta_guard`，在增量落盘之前）都会对 `covers_paths` 缺失**或为空**
  的 VP 跑 `verification_scope_backfill` 的确定性文本推断。已有非空范围绝不
  被覆盖；新增的 `fill_empty=True` 开关保留存量回填的口径
  （`fill_empty=False`，已有键含空列表一律不动）。仓库根取 plan 的
  `tasks.json` 里的 `project_dir`、从计划目录向上找到的最近 `.git` 祖先，或
  agent 的 `project_dir`（作为最后兜底）；拿不到布局时什么都
  不写 —— 空范围意味着「每轮重跑」，这是安全的一侧。

- **存量验证计划现在可以回填 `covers_paths`，让跨轮 verdict 复用对它们生效
  （`backend/verification_scope_backfill.py`）。**
  在 `covers_paths` 出现之前生成的验证点没有范围，而 `may_reuse` 要求非空
  范围，于是那些计划每一轮都把验证点全量重跑 —— 有一个计划 round 1 有 49 条
  PASSED 结论，一条都没被复用。新模块只从 VP 文本里**明确点名**的路径推断
  目录前缀（解析依赖于仓库路径布局与计划的 `tasks.json`），写法与复用判据读到
  的 `covers_paths_for_files` / `normalise_prefix` 同一口径。歧义、解析不到或
  占位符提及一律不算：空范围意味着「每轮重跑」，这是安全的一侧。已有
  `covers_paths` 的 VP 一律不动，回填幂等且不写其它字段，每条推断出的范围都在
  CLI 的 JSON 输出（`--covers-out`；`--apply` 才写计划）里带一条可复核的
  `basis`。

- **恢复的验证轮沿用本轮已经落库的判定，不再把每个验证点重跑一遍
  （`backend/verification_worker.py`、`backend/routes/verification.py`）。**
  2026-12-19，有一个计划的验证轮被配额窗口打断，在新的 worker 进程里续跑。
  worker 内存里的 verdict 表从空开始，executor 水合时看不到任何 verdict，
  `completed_vps` 为空，`BaseExecutor.run` 就把这一轮的所有验证点全部重新
  派发了一遍 —— 连被打断的进程已经判过 PASSED 的也再跑一遍。现在 resume
  时父进程会从 worker 的 state.db 沙箱拷贝里读出本轮已落库的 verdict
  （同一 VP 取最新一条，只取本轮），写入沙箱数据库旁的 JSON sidecar 交给
  worker；`FactVerifRepo` 在 `resume=True` 时加载这个 sidecar，经 `summary()`
  返回这些 verdict，且不把它们再作为 fact 发出。fresh 轮（`resume=False`）
  照旧从空表开始、全量跑。

- **被包成单元素数组、或夹了一处 JSON 不认的转义的判定，按它本来的样子读
  （`backend/verification_subagent.py`、`backend/utils/json_repair.py`）。**
  2026-12-16，有一个计划的 VP-076 轮次两次被判成「verdict 无法解析」，
  最后落成 `UNKNOWN` —— 不是模型说了什么含糊的话，而是它的最终回复里，
  一段 JSON 字符串中夹了一个反斜杠加反引号（模型在引用一个 Markdown
  样本），而解析器最后认下来的又是数组而不是那个对象。现在
  `parse_llm_json` 会删掉 JSON 不认的那种转义的反斜杠 —— 被转义的字符
  留下，每一个合法转义单元（转义的反斜杠也算）原样保留 —— 于是真正的
  判定对象能解开，而不是回复正文里的那个数组替它冒充载荷。
  `parse_verdict_to_dataclass` 现在会把「恰好一个对象」的顶层数组拆开、
  当作那个对象读；其它数组形状（空数组、多元素、元素不是对象）照旧被拒，
  理由文本一字未改（「top-level JSON must be an object, got list」）。
  字段契约两头都没有放宽：`verdict` 词表与必填的 `evidence`，对包起来的
  对象和裸对象一样严。

- **执行器没判出来的验证点，不再被判定层重新判一遍
  （`backend/verification_agent.py`、`backend/prompts.py`）。** 2026-12-16，
  两个验证轮各带了一条验证点：执行器自己的裁决解析不出来，账本记的是
  `UNKNOWN`。而 Phase 3 判定层的词表里没有 UNKNOWN（只有 PASSED / FAILED /
  SKIPPED / PARTIAL），它只能猜：一条被写成 `FAILED`（还顺手登记了一条需求偏离），
  一条被写成 `PARTIAL`。两轮因此都走进了失败路径：生成了修复任务，还把「这个
  交付物坏了，怎么办」抛给了操作者 —— 而没人在这条上发现过任何毛病。账本是
  权威，现在它先说话：账本状态是 `UNKNOWN` 的条目一律还原成 `UNKNOWN` /
  `infra` / `deterministic`，判定层写什么都作废，它的那条需求偏离也一并摘掉 ——
  一条「偏离」是对交付物的判决，而这一条没有判决可下。读条目自己那句话的五步
  还原，对账本没有标 `UNKNOWN` 的条目一个字都不变。判定提示词现在把同一件事
  告诉模型：被标成 `UNKNOWN` 的验证点只能原样写成 `UNKNOWN` —— 不得写成交付物
  缺陷，也不得登记需求偏离。

- **计划仍然要求的判据全部通过的一轮，不再被作废判据的旧判词判成失败
  （`backend/verification_agent.py`、`backend/verification/orchestrator.py`、
  `backend/verification_loop.py`）。** 2026-12-15，一个验证轮 3 判了 56 个点、
  56 个全过，报告却写着 `FAILED` —— 报告里多了**这一轮根本没判过的 3 条**：
  计划在第 1 轮就作废的判据，其中一条还带着三天前的**旧**判词。这 3 条是
  Phase 3 判定层自己写出来的：它有工具权限，读了计划文件和**上一轮**的报告，
  就给没给过它的判据编了条目 —— 这一轮自己的账本里只有 56 条，轮次日志里这 3 条
  一条执行事件都没有。现在三层一起守住这条线。判定层可以**判**这一轮的结果，
  但不可以**加**判据：关于这一轮没问过的点的条目从报告里摘掉，判决按剩下的条目
  重推（条目才是证据）。判据层按**自己**的「扣掉作废点」的计数说话：判决**全部**
  落在作废（或从未定义）判据上的报告，说的是计划根本不再要求的事，这一轮判过；
  真的失败、需求偏离，以及「自称 FAILED 却一条失败条目都没有」的报告，行为一律
  保持原样。自动循环向判据层要同一份「扣掉作废点」的失败清单 —— 作废判据不再
  被报成一个失败项，也不再拿它去问操作员那句死胡同问题。

- **`full_ci` 判据不再用「脚本名匹配」来判
  （`backend/verification_plan_delta.py`、`backend/verification_agent.py`、
  `backend/vp_definition_audit.py`、`backend/prompts.py`）。** 「
  `expected_result` 点名的每个脚本都必须出现在 `ci_entry` 里」这条规则被删掉了，
  它的 gap code `VP_DEFINITION_GAP_CODE_CI_ENTRY_SCRIPT_MISMATCH` 一起消失；取代它
  的是 `VP_DEFINITION_GAP_CODE_CI_ENTRY_SEMANTIC_MISMATCH`。

  那条规则是**代理指标** —— 它比的是名字，不是入口到底在做什么 —— 于是入口把活儿
  转交给另一个脚本的判据被报成「缺那个脚本」（转交是真的：做出那个转交的就是入口
  脚本自己的正文），而点名的脚本是空的、压根没点名、或者只在注释里被提一句的判据
  却照样放行。取代它的是**读脚本正文**的语义审计：读入口脚本与它沿 `exec` /
  `source` 转交出去的脚本，判「这条入口真的在执行 `expected_result` 声称的那件事」，
  判「不」必须带一条 `file:line` 引用 —— 注释不算证据。

  审计是 **fail-open** 的：provider 失败、超时、判不出来，以及判「不」却给不出
  引用，一律**不拦**，判据照旧派发；只有明确判 `consistent: false` 且带引用才拦，
  且走与形式缺口**同一条** `criterion_defect` 的路。这条规则对**所有** `full_ci`
  判据生效，不只一条计划；审计走 `low` 档（`vp_definition_audit`）。
  `backend/tests/unit/test_vp_definition_semantic_audit.py` 钉住委托链抓取、判定处理
  与分派接线。
- **收尾阶段在合并之后会重验一次：交付的那棵树必须是被验证过的那棵。**
  （`backend/postprocess/reverify.py`、`backend/postprocess/orchestrator.py`、
  `backend/postprocess/executor.py`）合并条目跑完之后、push 条目跑之前，收尾阶段
  会比一次当前的头与最近一轮验证记下的头（`verification_round_scope.json` 最后一轮
  的 `head_sha`）。两个头相同 → **跳过重验**，证据里记下「无需重验（树未变）」；
  不同，或者根本不知道被验证过的头 → 跑一次计划自己声明的整仓门禁
  （`verification_plan.json` 里 `verification_method == "full_ci"` 的 `ci_entry`，
  走验证轮同一条执行路径与同一套预算）；门禁没绿 → 这一条判 FAIL，收尾阶段到此为止，
  后面的 squash / commit / push / PR **一项都不许跑**。计划没有声明门禁入口 → 跳过
  并把原因记进证据，**不是失败**。**判定确实变了**：过去收尾阶段只核验基准是否对齐
  （`git merge origin/main` 那一条早已被基准对齐核验取代），而要求书写的是别的基线
  时那一条合并是**真合并** —— 合完的树没有任何一步重新验证，就那么被推了出去。

- **配额停驻现在能穿过「provider → 停驻臂」之间的最后六条支路
  （`backend/verification_agent.py`、`backend/verification_subagent.py`、
  `backend/verification_executor.py`、`backend/verification_loop.py`、
  `backend/verification_plan_translator.py`、`backend/coding_tool.py`、
  `backend/routes/verification.py`）。** 上面那条停驻要成立，provider 的拒绝
  必须**原样**穿过中间每一层。有六条支路没让它过去，而每一条都把「等一会儿再
  来」变成了关于产品的一句判决：

  * 受阻验证点的**重跑**把所有异常都包成了一条 `FAILED` 信封 —— 类型化信号
    也不例外。那条信封会进轮次的结果表（`_merge_rerun_results` /
    `_record_rerun_verdict`），于是轮次读起来像**已下结论**，停驻臂根本没
    机会开火。现在信号原样离开重跑，重跑不给它压根没走到的验证点产出任何判决
    （`_dispatch_vps_again`）；
  * 场景门的拒绝（`SceneProviderUnavailable` —— 没有任何 HTTP 请求回答过它，
    所以它不是 `ApiError`）**根本没有被分类**：计划生成把它变成一份最小计划、
    报告生成把它变成一份兜底报告、验证点自己的派发把它变成一条 `FAILED`
    判决。两个容量理由（`all_candidates_skipped` / `no_capacity`）现在在验证侧
    问那**唯一**的分类器（`quota_exhaustion_signal`）的地方都并入类型化信号；
    两个配置理由（`no_tier_match` / `chain_unresolved`）不是等待，保持原来的
    处理。分类器的上下文解析（这条 scene 路由到哪些 provider、它们的实时读数
    怎么说）搬到了分类器自己旁边（`quota_exhaustion_signal_for_tool`），不再由
    每个调用方各抄一遍；
  * 延后关卡层的**重跑**用 `return_exceptions=True` 收集，而且从不看结果表，
    于是配额被丢在那里，而这一层照样被记成「已派发」—— 报告里出现一条**根本没
    跑过**的 `DEFERRED` 层。现在信号离开那次派发，这一层保持「还没跑」
    （`rerun_deferred_gate_layers`）；
  * 停驻把计划自己的 routing 相位搬进 `waiting_for_quota`，**哪怕仓库拒绝了这次
    停驻** —— `mark_parked` 对终态行（操作员自己的 `loop_stopped`）是静默拒绝
    的，只在日志里留一句 `verification_park_refused`。于是行说「已停止」、相位说
    「等配额」，而恢复路径只读**已停驻的行**（`select_parked_plans` 把终态行过滤
    掉），这样的计划永远恢复不了。现在停驻先写行、**再把行读回来**，行真的停在
    那里才搬相位；**被拒的**停驻什么都不写，并且把这件事说出来
    （`_park_verification_round_for_quota`、`_move_plan_to_quota_wait`）；
  * **记不下来**的停驻 —— 没有可停驻的验证行，或者数据库根本读写不了 —— 以前也
    什么都不写，于是这一轮的事实继续说「还在跑」：内存态与旁路快照要等行真的停在
    那里才被停驻。一个真的因为配额停下来的轮次于是被当成活着的轮次，而死亡闸门
    把它写成死轮次（2026-11-15 那次）。这两样事实是**本进程自己的文件**，不是
    数据库的，所以记不下来的停驻照样停驻它们；routing 相位仍然留在原处 ——
    承诺一次行撑不起来的恢复，就是承诺一次不会来的恢复
    （`_park_verification_round_for_quota`）；
  * 硬超时后的拆分把所有异常都当成「不拆」，而调用方把「不拆」记成一条
    `timeout` 判决 —— 一句关于验证点的话，由一个连说话都没位子的 provider 说出来
    （`_llm_split_vp_on_hard_timeout`）；
  * 计划翻译把拒绝包成 `TranslationError`，路由于是答
    `422 verification_plan_translation_failed` —— 一句关于**人审过的文档**的永久
    判决，而 provider 只是暂时没位子。现在拒绝原样离开翻译器（`_call_tool`），
    路由答「等」：计划停驻在 `waiting_for_quota`，调用方被告知稍后再来
    （`verification_waiting_for_quota`）。

- **停驻的验证轮次终于能被恢复，Phase 2 的配额耗尽也不再被写成失败判决
  （`backend/verification_loop.py`、`backend/verification_agent.py`、
  `backend/routes/verification.py`、`backend/coding_tool.py`、
  `backend/verification_executor.py`）。** 上面那条停驻把闭环留在半开状态，
  七处地方没能合上，其中两处让停驻**根本到不了**：

  * 停驻写了 `plan_verification` 行与旁路快照，但计划**自己的** routing 相位
    还停在 `verification_running` —— 而 `routes/verification.start_verification`
    只放行 routing 相位为 `waiting_for_quota` 的计划，其余一律拒绝
    （`verification_running` 只有在「那一轮可证已死」时才被放行）。于是每次
    恢复调用都得到 `409 STATE_NOT_ALLOWED`，连窗口都没轮到被问；重启也没用 ——
    相位在盘上。现在停驻把 routing 相位一起迁过去，走状态机、走执行器自己
    停驻用的同一条路（`routes/execution._enter_quota_wait`：先
    `PlanState.transition_to`，相位没有声明边时改用强制写）；
  * `run_full_verification` 把类型化配额信号
    （`capacity_wait.QuotaWaitExhausted`）接住后转成了一个 FAILED 信封 ——
    每个验证点被写成 FAILED，信封落进 `plan_verification.execution_results`。
    轮次随后照常走进 Phase 3，报出 `overall_status = FAILED` —— 一句供应商
    根本没说出口的、关于产品的断言；而且因为轮次看起来**已经结案**，
    orchestrator 的停驻臂根本到不了。现在信号以它自己的样子离开轮次。

  另外五处：收尸的配额分支没清 handle、没放连接，watchdog 于是每 30 秒把同一轮
  再收一次、把 verdict 从头重放；`_chain_quota_wait` 对「有一个成员读数缺失」
  的链给了 `manual_topup`，而执行器自己的规则要求**每个**成员都是硬顶 ——
  两侧现在对同一条链给出同一个答案；`verification_executor._run_single_vp`
  的配额臂是死代码（生产分派走的是 `_item_runner` 闭包），已删除，指向它的
  注释改为点名真正承重的臂（`verification_agent._run_single_vp_async` 与
  `base_executor` 的单项层与 gather）；停驻的轮次现在按**终态**收口，它起的
  服务被收掉，而不是在整段配额窗口里常驻。

- **验证轮次遇到配额耗尽，现在改成停驻，不再当成失败
  （`backend/verification_agent.py`、`backend/verification_loop.py`、
  `backend/coding_tool.py`、`backend/capacity_wait.py`、
  `backend/agent.py`）。** 执行器对「供应商额度用完」一直有一套完整的答案：
  等窗口过去、写 `waiting_for_quota` 标记、**不**把任务判失败，计划之后
  在同一轮次上续跑（`backend/agent.py` 的 `_stop_reason_for_quota_wait`）。
  验证侧一直没有这套答案：它的两条 LLM 错误路径重试三次后抛一个普通的
  `coding_tool.ApiError`，再被验证回路的兜底 except 记成
  `post_repair_verification_crashed` —— 一个**终态失败**。于是五个小时的
  配额窗口在操作员眼里变成了「你的计划坏了」。现在验证侧抛的是执行器
  等的那个**同一种类型化信号**（`capacity_wait.QuotaWaitExhausted`，由
  唯一的共享分类器 `coding_tool.quota_exhaustion_signal` 产出），验证回路
  把轮次停驻在执行侧同一个词上（`plan_status.QUOTA_WAIT_PHASE`）：轮次
  号与已判 verdict 原样保留，恢复（`quota_resume.resume_verification`）
  在原轮次上续跑。等待的**类别**以**实时配额读数**为准，绝不信厂商文案 ——
  拒绝原文写着「402 insufficient balance」，但读数说
  `exhausted_tier='five_hour'` 且带 `resets_at`，那它就是五小时窗口，
  等待长度就是窗口上剩下的时间；读数读不出来时用保守默认冷却
  （`PDT_QUOTA_UNREADABLE_COOLDOWN_SEC`，默认值与配额机制自身的默认一致），
  而且**不**宣称需要人工充值。决定「整队都在硬上限时能不能升级」的场景闸门
  现在也把验证场景列了进去（`coding_tool.QUOTA_PARK_SCENES`）—— 验证场景
  有能把它捡起来继续跑的读侧，这正是「停驻」在那儿才安全的原因；PRD、
  架构与 refine 仍然没有这样的读侧，行为不变。算作容量类拒绝的理由集合现在
  只有一份（`coding_tool.CAPACITY_WAIT_REASONS`），执行器与验证侧读的是同一份。

- **配额停驻现在在生产路径上**真的到得了**
  （`backend/verification/orchestrator.py`、`backend/verification_worker.py`、
  `backend/verification_subagent.py`、`backend/verification_executor.py`、
  `backend/base_executor.py`、`backend/routes/verification.py`、
  `backend/provider_routing.py`）。** 上一条让配额耗尽的验证轮次改成停驻 ——
  但有五处在「负责停驻的那一层」看到之前就把类型化信号换成了别的东西，所以
  在生产路径上停驻根本到不了，轮次仍然读作失败：

  * orchestrator 的兜底 except **先**把轮次写成终态
    （`verification_status='failed'`），而仓储层的非终态写入**拒绝**已经到达
    终态的行（「先到的结局算数」）—— 于是紧接着的停驻写不进去，
    `quota_resume.select_parked_plans` 又把终态行滤掉，轮次永远不会被恢复；
  * 默认的生产执行器是**子进程**，信号死在子进程里：worker 记成
    `FACT_ROUND_FAILED` 并以 `1` 退出，父进程读成 `status='failed'` 并抛一个
    普通的 `RuntimeError`，那些负责停驻的分支永远匹配不上。现在这个结局以
    **自己的退出码**（`verification_worker.EXIT_QUOTA_WAIT`）与**自己的事实**
    （`verification_worker.FACT_ROUND_QUOTA_EXHAUSTED`）跨过进程边界，事实里
    带着等待的类别与窗口给出的长度，父进程于是用子进程自己的答案来停驻；
  * per-VP 的子代理把信号变成了 `Verdict(FAILED, infra)` —— 那是关于
    **被测物**的断言，而作出这句话的供应商根本没有额度说话；执行器自己的
    几层也把它算成失败项。现在信号原样穿过 VP 层、执行器层与那一层 gather；
  * 手动单轮启动（`POST /api/verification/{id}/start` 带 `auto_fix=false`）
    之前写的是 `failed`，现在走**同一个**停驻 helper（与自动回路同一个）；
  * 分类只看**一个**供应商的读数 —— `current_call_provider` 在拒绝来自场景
    闸门时是 `None`，在拒绝点名的是套餐时是一个没人计量的标签 —— 于是答案是
    保守的 `WAIT_UNKNOWN`，而执行器的链式解析能给出 `manual_topup` 或指出
    真正的窗口。现在等待的类别按**整条场景链**判定，链由执行器用的那一个
    共享解析器解析（`provider_routing.provider_chain_for_scene`），两侧对同一次
    拒绝给出同一个答案。

  轮次自身的判定语义一个字没改：配额耗尽的轮次仍然没有对被测物作出任何
  断言，它已经收集到的 verdict 仍然原样保留。

- **失败复核在权威自己的相位写上退役，也在回退上退役
  （`backend/routes/execution.py`、`backend/plan_state.py`）。**
  权威在自己的事务里写相位（`state_authority.start_stage`），而 legacy 镜像
  是**读回来**的：于是镜像的迁移是空操作（`current == phase`），挂在迁移上的
  退役根本不跑 —— 一条从失败相位被重新启动的计划
  （`POST /api/execution/{id}/start`、`POST /api/plan/{id}/lifecycle/start`）
  那条复核一直 pending，而 pending 正是调度准入读的东西，计划一直停在
  `hitl_pending`。`PlanState.reset_to`（regenerate 那条路：
  `POST /api/prd/{id}/regenerate` 与 arch / test 的同族）也是一次相位写，
  过去同样不退役。两条路现在都在**写落库之后**调那一条共享规则
  （`failure_review.retire_failure_reviews_on_phase_change`）。
- **两个面板给**同一份**失败复核集合，而指向别的计划的决策不再是一行
  （`backend/routes/scheduler.py`、`backend/failure_review.py`、
  `backend/routes/failure_review.py`）。**
  「等待中」只列旁路记录指名的决策（一个计划一条），「待你审核」列全部 open
  的失败复核决策 —— 于是有两条 pending 复核的计划，在一个面板上一行、在另一个
  面板上两行，而那条**孤儿**（更老的问题，它还挡着计划的调度）只出现在其中一个
  面板上。现在选择集每次请求只算一次，两个面板拿同一份。属于**别的**计划的
  决策是事实而不是疑虑，所以它答 `foreign` 而不是 `unknown`：被复制的旁路
  记录不再在别的计划的面板上留下一行 —— 那一行既答不了，也永远不会陈旧。
- **四个读侧对「已经不是问题的复核」说法一致
  （`backend/failure_review.py`、`backend/routes/failure_review.py`、
  `backend/routes/scheduler.py`）。**
  旁路记录指向库里**不存在**的那一行（`missing`）时，两个面板把它藏起来，
  而详情页与只读端点照样把它连同 `decision_id` 交出去 —— 操作员手里拿着一个
  按下去是 404 的按钮。现在四个读侧说的是同一句话，而它们判据所用的词表是
  **导出的**（`failure_review.__all__`），调度器路由模块也不再 import 用不上的
  名字。
- **终态提问的答案会结算同一任务的其它问题，而状态是问题身份的一部分
  （`backend/agent.py`）。**
  重复项过去只在审计的 `hitl` 分支上结算 —— 可答案一旦落地，刹车读到的就是那个
  答案，动作是「等恢复」，那条分支根本不走：操作员答过了，剩下两条仍然 pending，
  任务永远被挡着（`hitl.service.blocked_task_ids`）。结算现在住在**答案落地**那条
  路上。而且问题由它问的那个状态标识：一条 `agent_aborted` 的 pending 问题不再被
  `crashed` 的事件复用 —— 答案是记在状态上的，刹车也按状态读答案，复用等于把答案
  记到错的状态上，同一份证据被一遍一遍地问。

- **失败复核由一条规则退役，走每一条相位写入路径，而且只在写落库之后
  （`backend/failure_review.py`、`backend/plan_state.py`、
  `backend/routes/verification.py`、`backend/plan_scheduler/engine.py`）。**
  退役过去只挂在状态机的迁移上，于是
  从**强制写**（`PlanState.force_set_phase` —— 崩溃恢复与修复分派）或从路由
  仓储的 CAS（`POST /api/verification/{id}/start`、调度器的重新接管）离开失败
  相位的计划，那条复核一直 pending —— 而 pending 正是调度准入读的东西，于是
  计划一直停在 `hitl_pending`，直到有人碰巧打开面板。现在规则只有一份
  （`failure_review.retire_failure_reviews_on_phase_change`），每一条相位写入
  都在**写落库之后**调它：写被吞掉时（数据库忙、CAS 被拒）库里还停在旧相位，
  而那时退役等于把一条「计划仍然在失败里」的问题藏起来。规则比较的两侧都走
  `is_failure_terminal_phase`，于是带空白的相位也算它本来的那个失败相位；计划
  的身份是它的**目录**，而不是 legacy `plan_state.json` 里可能写着的那个
  `plan_id` —— 按那个 id 退役，退役的是别的计划的问题。
- **退役的失败复核是**结算**，不是暂停：它不可回答，也不再被显示
  （`backend/failure_review.py`、`backend/routes/scheduler.py`、
  `backend/routes/failure_review.py`、`backend/routes/hitl.py`）。** 退役过去
  settle 成 `paused`，而那是**open** 的状态：它挡着调度闸门
  （`hitl.service.BLOCKING_STATUSES`），`answer_decision` 也接受对它的回答 ——
  而那个回答会走 `_submit_resume` 把计划恢复，于是通知里的旧按钮、旧 tab 就能
  把一个早已离开失败相位的计划重新排队。现在它结算成 `unroutable`：问题不再被
  问，不再挡调度，回答它是 `409`，`GET /api/hitl/{plan}/decisions` 不再列它，
  详情页不再渲染它，`GET /api/plan/{id}/failure-review` 也不再交出它。计划已经
  离开失败相位的复核**只有结算成功之后才被藏起来**：结算失败（数据库忙、磁盘
  满）时决策仍然 pending，而 pending 的问题**仍然是个问题** —— 藏起来藏掉的正是
  操作员还得处理的那个问题，而计划也不再被任何闸门挡着。
- **终态提问的答案被消费掉（`backend/retry_ledger.py`、`backend/agent.py`）。**
  框架问「这个任务该怎么办」的那条问题，答案过去**没有人读**：它躺在决策表里，
  `skip` 与 `relaunch` 的效果完全一样（都没有），同一份崩溃证据被一遍一遍地问。
  现在答案被记进任务的重拉账本条目里、记在它被给出的那个状态上，刹车从那里读
  它（`retry_ledger.apply_retry_brake`）：`skip`（以及 `abort_plan`）把任务
  **结掉** —— 不再重拉，也不再问人；`relaunch` 放行**恰好一次**额外尝试，而
  那次尝试给出之后答案就作废了，任务同样被结掉。于是同一份崩溃证据只被问一次。
- **失败复核的通告、显示与退役走同一条规则（`backend/failure_review.py`、
  `backend/routes/scheduler.py`、`backend/plan_state.py`）。** 通告的闸门与读侧
  过去用的是两份词表：通告在每一个终态相位上都发（`completed` 与
  `archived` 也在内），而读侧只在失败类相位上保留复核 —— 于是一次失败可能
  被通告出来，又被第一次读到它的轮询退役：操作员收到了失败通知，面板上却
  找不到任何可读的东西。现在两侧共用一份具名单（`FAILURE_TERMINAL_PHASES`），
  相位在判断之前先归一（`plan_state.normalize_phase` 加上 `plan_lifecycle`
  的旧相位别名），所以仍写着 `terminal_failed` 的行会按它当年的相位判。已退役
  （`unroutable`）的复核不再被同一轮的下一次通告复用 —— 新的失败拿到**新**的问题
  —— 也不再出现在「待你审核」队列里，于是两个面板给出的是同一批。退役现在也
  发生在**相位写入**上（`backend/plan_state.py`）：计划离开失败相位的那一刻
  就把自己的复核退役了，而不只是等谁打开面板 —— 于是计划不会再被一个没人回答
  的问题挡在调度之外。不属于这个计划的决策永远不会被退役，已经结掉的决策也
  不会被写第二次。
- **终态提问的历史重复项被结算掉，审计也只读一次决策表
  （`backend/agent.py`）。** 去重只挡住了**新的**重复项，而旧版本留下的那些行
  还在：同一个任务三条 pending，全都把这个任务挡在调度之外，于是回答其中一条
  什么也不会变。现在审计把同一个任务的其它 pending 问题结算成 `unroutable`
  —— 那些问题从来没有人被问过，而结掉的问题不再挡住调度（`paused` 挡：
  paused 也算 open）。审计把计划的决策读一次就往下传，而不是每个任务读一遍
  整张表；「哪些决策还 open」用的也是服务自己的词表
  （`hitl.service.OPEN_STATUSES`），不是它的第二份拷贝。
- **失败复核只在计划仍处于失败终态时才算等待中，同一个任务也只问一次
  （`backend/agent.py`）。** 失败复核问的是一个**失败**了的计划，但读模型过去
  只看那条决策是不是 `pending`，从不问计划后来到了哪儿 —— 于是重启过、做完了、
  进了收尾的计划，面板上照样挂着一行，「待你审核」里照样躺着一条关于一个它
  **已经不在的状态**的问题。现在算数的是相位的一份具名单
  （`backend/failure_review.py` 的 `FAILURE_TERMINAL_PHASES` ——
  `failed`、`stopped`、`verification_loop_stopped`），两个面板都按它过滤、
  并且走的是同一个调用，所以它们不可能对同一个问题给出不同的判断；计划已经
  离开这些相位的复核被 settle 成 `unroutable` —— 这个问题不再被问，不再挡住
  调度，也不再能被回答。另外，终态审计过去每次都无条件提问，于是一个反复崩溃
  的任务每崩一次就在面板上多一条一模一样的问题；现在同一个任务上还没结掉的
  问题会被复用，而**问题的答案被消费掉**，不再是一句没人读的话（见下面那条
  终态答案的条目）。
- **干净合并后的重新验证是同步跑的，只有「派出去还没回来」才算交出去
  （`backend/verification_loop.py`）。** 收口闸门是在**当前这一轮里**把
  下一轮起起来的（树变了，所以刚通过的那一轮说的不是将被交付的那棵树），
  而闸门从前把这一路的每一种结局都当成「交出去」。于是已经跑完的那一轮
  把计划的服务留在原地、相位永远停在 `executing`：没人收服务，相位也没
  人落定。现在被重新进入的那一轮会报告自己是哪一种结局 —— 它派了活出去，
  还是它自己结束了 —— 而那两条「没有判决就结束」的早退（这一轮的服务不
  可用；服务所有权被拒）现在把这一轮当成终态收尾，而不是把服务留给 nobody。
  kill 没落地的暂停也不再被读成「操作员停掉了这一轮」：执行器已经回到
  running，这一轮跑过了，它那次空转照旧计数。「连续空修复」的计数现在跟
  着**每一个**结束这段 base-drift episode 的出口一起清零 —— 工作树不干净、
  合并失败、冲突没变成任务、以及守卫自己那句「连续 3 次」—— 于是下一段
  episode 从它自己的头几次机会开始，而不是继承上一段的旧数。写不进去的
  计数现在会说出口（连计划、验证点与第几次尝试），不再是静悄悄地失败；
  本来就是 0 的计数也不再重复写一次；而「冲突变成一条任务」现在只有一份
  实现，不再有两个名字。

- **验证通过的出口现在会说清自己是哪一种出口，收口闸门的派发也和另外两处
  一样被计数，操作员停掉的轮次不再被算成一次空转
  （`backend/verification_loop.py`、`backend/task_status.py`、
  `backend/server.py`、`backend/routes/execution.py`、
  `backend/routes/plans.py`）。** 一轮验证通过之后离开验证回路只有三种
  可能：它结束了、它被拒绝了、或者它把活交出去了 —— 而从前从外面看，
  这三种长得一模一样。于是修复回调即使在收口闸门刚刚派发了合并执行器
  之后，也照样把这一轮标成终态，它的 `finally` 就会收掉计划的服务：
  合并正要用的恰恰是那些被从底下收走的服务 —— 正是本 PR 已经在
  auto-loop 路径上修掉的同一个缺陷。现在通过出口会返回自己是哪一种出口，
  回调据此决定终态标志。收口闸门的 base-drift 派发现在也和另外两处
  base-drift 派发一样被零进展守卫包住，所以「连续 3 次空派单就停」
  在这条入口上同样成立。操作员**暂停或停掉**的那一轮不再被算成一次空
  转：暂停不写验证状态，守卫因此以为这一轮还在跑，三次暂停就足以把
  计划停掉并去问一个人 —— 问的还是操作员自己杀掉的合并。
  「连续空转」的计数数的是**连续**的空转，所以它现在跟着它所属的那一段
  一起结束：基准重新对齐、或者计划通过，都把这段计数清零 —— 否则下一段
  的第一次空转就会落在 3 上并把计划停掉。而「这一行还会不会再跑」这份
  词表现在只有一个出处：终态任务状态在所有曾经又抄了一遍的地方都改成
  从 `backend/task_status.py` 读，其中一份多带的 `obsolete` 也去掉了 ——
  `obsolete` 是操作员的那个 delta 动作，不是任何一行能带的态。

- **base-drift 的零进展守卫现在数的是它真能读到的数，收口闸门的合并派发也
  变成了「交出去」（`backend/verification_loop.py`、
  `backend/verification_agent.py`、`backend/agent.py`、
  `backend/task_status.py`、
  `backend/state_machine/repositories/verification_repository.py`、
  `backend/state_machine/repositories/plan_task_repository.py`）。**
  「连续空转」的计数原先写在轮次行的 `plan_verification.results` 信封里，而
  `init_round` 每轮都会清掉那个信封 —— 于是每一轮读回来的计数都是 0，
  「连续 3 次」的界永远到不了，这个守卫只是个名字。现在计数住在计划的
  `executor_state` 那一个跨轮次不清的列里，写入走同一个「在事务里合并」的
  写者（`merge_executor_state`），因此不会踩掉别人的键。**因配额而停放**的
  那一轮不再被算成一次空转，它的停驻理由也不再被改写成
  `base_drift_conflicts`；`voided` / `superseded` 的合并任务（执行器根本不会
  跑）也不再被当成进展。收口闸门的 base-drift 派发现在把 loop 的 `outcome`
  一起交出去，于是它是「交出去」而不是「到此为止」：合并正要用的服务不再被
  从底下收掉，相位也不再在合并执行器还在跑的时候被盖成 `completed`。合并任务
  的写回检查现在读的是**执行器自己**的终态集合（单一真值源在
  `backend/task_status.py`），于是执行器永远不会再跑的那一行（`failed`、
  `superseded`）不会被当成任务交出去。base-drift 的人工问答换上自己的选项，
  默认项是代码在没人回复时真正会做的事 —— 计划停着等人 —— 而不是三轮之前就
  已经不再做的「重新生成」。另外，问题建不出来或提问本身抛异常时，终态判决
  现在照样会写下去：一个停住却没有判决的计划，是没人会捡起来的计划。

- **base-drift 的合并任务现在由父进程写入，没有进展的修复轮次现在会被计数
  （`backend/verification_loop.py`）。** 验证 worker 是子进程：它拿到的是一份
  状态库的临时拷贝，于是它写下的 base-drift 合并任务落在沙箱里，从来没有落在
  修复执行器读的那份库里 —— 执行器看不到 open 任务，退出 0，计划就这样转圈。
  现在由父进程自己写这条合并任务，走的是同一份「冲突变成任务」的实现
  （`backend/verification_agent.py`），写完把那一行读回来才交出任务 id：
  `persist_conflict_repair_task` 在读不回那一行、或那一行已是终态时返回
  `False`，而 `_persist_base_drift_repair_task` 在这种情况下根本不交出 id，
  于是「任务写进去了」和「执行器会捡起来它」不再长得一模一样。修复执行器返回
  时合并任务仍是 `pending` 的那一轮，说明执行器什么都没捡起来 —— 这一轮没有
  进展，现在会被计入；连续三次空转的修复轮次会让计划停下
  （`base_drift_never_progressed`）并开出人工出口，而不是再开下一轮。
- **要求偏离现在在**所有**出口上是同一件事
  （`backend/verification/orchestrator.py`、
  `backend/verification/verification_report_reader.py`、
  `backend/verification_agent.py`、
  `backend/hitl/terminal_decision_port.py`）。** 上一条改动让偏离在 reader 和
  判定主路径上有了统一定义，但仍有十来个出口各问各的 —— 「这一轮失败了
  吗？」—— 而且它们**只**读 FAILED 条目。于是同一份报告在每个出口上答案
  不同，而那些会吞掉偏离的出口是**静默**吞掉的：这一轮停下，修复任务没
  生成，要求仍然没被满足，而没有人被告知。这一轮收掉十三个后果：

  * **有偏离的轮次永远不是「本轮什么都没判」的轮次。**
    `DEFERRED` / `INCONCLUSIVE` / `UNKNOWN` / 环境阻塞说的都是「这个点没被
    问过」；偏离说的正相反 —— 这一轮**确实**对交付物下了结论，结论是
    「这个点没有做到要求说的那件事」。于是「没判定」出口
    （`loop_stopped` / `environment_blocked`）和「环境吞掉全部失败」出口
    （`infrastructure_unresolved`）现在都把**计入的**偏离算进去，偏离因此
    保住它的修复路径。infra 终态**仍然**要问人 —— 环境吃掉了一些点，那是
    操作者的事，与偏离无关。
  * **终局兜底卡和 CPEA 归档写的是偏离，不是该点自己的 `PASSED` / `ok`。**
    一个偏离点既然在失败清单里，写着它「通过了」的卡片就不能那么写。改成写
    偏离自己的类型、描述和严重级别，与终局分析读的是同一份来源。
  * **HITL 终局那条路保住偏离标记。** 终端记录 → failed-VP 记录的转换此前
    只拷 id、标题、优先级、verdict 和分类，装配器因此分不出「偏离的点」和
    「普通的点」，回退到该点**自己**的命令 —— 那个点**通过**的那条检查，
    而这正是偏离的定义 —— 执行侧的 pre-flight 读到这个绿命令，跳过了子
    agent。这条路直接写 `plan_tasks`，中间没有负控挡着。
  * **环境阻塞的点的偏离不是关于交付物的判决。** 这个点根本没被判过；其余
    两个还原路径（INCONCLUSIVE / UNKNOWN）早已把这类偏离一起摘掉，只有这一
    条没摘，于是只有阻塞点的一轮从 `SKIPPED` 升级成 `PARTIAL` —— 对一个没人
    问过的点声称有部分结论。
  * **说「判据本身坏了」的偏离是 `criterion_defect`，不生成修复任务。**
    规则是确定性的，只读偏离自己的描述：它点名了计划自己的字段
    （`ci_entry` / `evidence_command` / `test_command` / `expected_result` /
    `verification_method`），或说判据本身就是错的 → `criterion_defect` →
    修复闸门拒掉它（和同一个点的 FAILED 判决一样），改问人。否则它仍然是
    `deliverable_defect`，仍然有修复任务。规则刻意**窄**：规则分不出来的偏离
    仍然是交付物缺陷 —— 静默丢掉一条偏离的代价是整个要求，而分错类的代价是
    多修一轮。真实报告 `plans/20261101-80` 正是这么说的（VP-022：「ci_entry
    是仓库外绝对路径 … 本条是判据/命令缺陷」）。
  * **偏离的标签不再是空的。** 标签读的是导出记录上并不存在的 `type` 字段
    （它们带的是 `deviation_type`），于是修复 prompt 读的那一行失败证据什么
    也没说。
  * **终局失败清单不再回加「计划没定义」的点上的偏离。** 清单的 FAILED 那
    一侧减掉了作废的点，偏离那一侧没有，于是 `VP-999` 又回到了「要人来决
    定的失败点」清单里。
  * **两个 reader 说的是同一件事。** 内联 reader 给偏离记录盖上该点的绿命
    令，而 path 版的同类记录从不带可运行的命令 —— 负控要挡的那个洞，框架
    一旦切回内联 reader 就重新打开。
  * **triage payload 带上该点的**每一条**偏离**，不只是第一条。** 一个点可以
    有多条偏离，每条点名一件不同的事，而分诊被要求去分类一条它只读得见一
    半的失败。
  * **验证计划一轮只解析一次。** 此前每个问题都重读一遍 —— 分诊每个点问一
    次，失败集的问法又问一次，偏离导出再问一次。
  * **`confirmed_defects` 和 `failure_class_counts` 把偏离算进去。** 失败全是
    偏离的报告写出 `confirmed_defects: []` 和一张全零的表，读者分不出它和
    一份没有失败的报告。
  * 编排器不再导入 `SOURCE_DETERMINISTIC` —— 失败分类由 reader 的那一个导
    出决定，而一个没人用的导入让人以为编排器也在决定它。

- **「这一轮失败了」现在只有**一个**定义
  （`backend/verification/verification_report_reader.py`、
  `backend/verification/orchestrator.py`、`backend/verification_agent.py`、
  `backend/repair_generator.py`）。** 上一条改动让要求偏离进得了**修复候选**，
  但判定、终局清单、指纹、负控闸门、triage payload 各自还有自己的一份「什么
  算失败」，同一份报告于是有五个答案。这一轮收掉五个后果：

  * **有偏离的轮次不是通过的轮次。** `_derive_overall_status` 现在读报告里的
    `requirement_deviations`：所有点都过了检查、却偏离了要求的那一轮是
    `PARTIAL`，不是 `PASSED`。之前报告写着 `PASSED`，编排器的 PASSED 分支
    直接短路，修复路径根本不跑。报告落盘的 `overall_status` 也由同一份派生
    重算，所以文件不会再一边说「这轮没问题」、一边列着偏离。
  * **负控闸门不再拒掉偏离的修复任务。** 这个点自己的检查是**通过**的 ——
    这正是「偏离」的定义 —— 所以它的命令在修复前本来就是绿的。闸门把这个绿读
    成「这条任务不验证它要修的失败」，拒掉它（`rejected_unverifiable`），
    交回生成器，而生成器只能再拿出同一条绿命令：偏离**拿不到**修复任务，
    这一轮照样停在 `failures_without_repair_tasks`。偏离的失败由验证报告
    证明，所以闸门现在对这类任务**跳过**，并记下
    `negative_control_skipped_requirement_deviation` —— 既不算绿也不算红。
    偏离的修复任务也不再盖该 VP 自己的（绿的）命令，执行侧的 pre-flight 因此
    也不会把修复跳过。既 FAILED 又偏离的点：命令照旧、闸门照旧。
  * **计划没定义的点上的偏离不是修复候选。** `definition_missing` 与 FAILED
    路径同规则计算，于是这条偏离被判 `criterion_defect`、被修复闸门拒掉 ——
    和同一个点的 FAILED 判决一模一样。
  * **终局清单和 triage 看得见偏离。** 自己的检查过了却偏离的点会被写进终局
    的「失败点」清单（之前它因为最新条目写着 PASSED 被滤掉），并附上偏离的
    描述；triage payload 带上偏离的描述、类型和严重级别当本轮失败证据，而不
    再是 `status: PASSED, actual_result: ok`。
  * **偏离有指纹，所以同指纹上限碰得到它。** 同一个偏离跨轮重复时，现在会
    撞上 `_MAX_SAME_FINGERPRINT_REPAIRS` 并升级给人，而不是被无限返工。

  所有这些都通过**同一个**导出读偏离 ——
  `verification.verification_report_reader.requirement_deviation_entries` ——
  于是 reader、失败历史、指纹、终局清单、triage payload 不会再对「哪些点失败
  了」各说各话。

- **要求偏离现在和失败一样进修复路径
  （`backend/verification/verification_report_reader.py`、
  `backend/verification/orchestrator.py`）。** 判定面早就把
  `requirement_deviations` 算作失败了 —— `_extract_failed_ids` 一直读它 ——
  但**修复候选**只从 `verification_results` 里收，于是「失败全是偏离」的
  一轮**一个候选都没有**。那一轮报告说没什么可修的，自动循环写下终局判决
  `failures_without_repair_tasks`：框架看得见这些失败，却不去动它们，计划
  被交给人工。
  `extract_failed_vps_with_paths` 与它的内联兄弟
  `extract_failed_vps_from_report` 现在把偏离读成失败候选 —— 偏离就是
  `deliverable_defect`，它带着自己的描述当失败原文、带着报告指针当证据
  路径 —— `_extract_failed_vps_with_evidence` 也把偏离带进失败历史，
  下一轮的修复 prompt 读的就是它。既 FAILED 又偏离的点仍然只是**一个**
  失败，不是两个。`_judge_and_split` 不再拆偏离：拆分问的是「这个点是不是
  太大了一次查不完」，偏离说的是「这个点查过了，但交付物没有做到要求说的
  那件事」—— 判据是好的、产物是坏的，所以整个点被返工，而不是被拆开。
  这一轮现在会把它当成失败处理过的偏离点出来。
- **父任务依赖自己的 sibling 子任务时，调度器不再空转（`backend/agent.py`）。**
  `_build_layers` 会把 sibling 子任务压到父任务被调度之后，而父任务的入度只有
  在该 sibling 被发射之后才归零 —— 于是当父任务把自己的 sibling 写进
  `depends_on` 时，两个条件永远无法同时成立，图构建器 100% CPU 自旋：执行器
  起得来，却一个 `task_started` 都不发，永远推不动。现在这样的 sibling 按普通
  任务调度；零进展守卫也让 sibling 之间成环的图收敛而不是自旋。不含这种形状
  的任务图输出不变。
- **DOM 合同层与 decision-change 标记现在在每个 PR 上跑
  （`.github/workflows/ci.yml`）。** 前端有三个渲染器，它们的契约就是产出的
  标记本身 —— 侧栏、计划详情卡、进度条 —— 过去只能靠手工检查，于是改坏
  「给什么行就画什么行」也能绿着合入。新增的 `frontend-dom-tests` job 用
  `npm ci && npm test` 在 Node 22 上跑 `frontend-dom/tests/dom/*.test.mjs`；
  它单独成一个 job，是因为前端的工具链（npm、自己的 lockfile）不该出现在
  Python 的 lane 里。第二个 job `decision-change-marker` 对 PR 的 diff 跑
  `scripts/check_decision_change_marker.py`：改了 golden 快照或
  `backend/plan_visibility.py`，而提交区间或 PR 正文里没有
  `decision-change: <id>` 标记的，现在 CI 直接失败 —— 在此之前，这条要求
  只是文档里的一句话。两个 job 都进了合入门禁的 `needs`，任一为红时合入
  门禁不可能变绿。
- **e2e 这一层拆开了：PR 只跑四文件的冒烟子集，全量挪进 nightly
  （`.github/workflows/ci.yml`）。** PR 那条 lane（`e2e-on-demand`）过去是在整棵
  树上按 marker 选出所有标了 `e2e` 的文件，而当初把它放进合入门禁的那个数字
  ——「17 条用例、28 秒」—— 只对当时存在的那四个文件成立。这条 lane 按 marker
  选，所以每多一个标了 `e2e` 的文件它就多背一份；下次再量，它收的是 342 条
  用例、跑 17m18s —— 而它在合入门禁的 `needs` 里，于是每个 PR 都要付这一份。
  现在 PR 那条 lane 点名四个走完整链路的文件（其中一个驱动真的 Chromium，所以
  Chromium 仍然要装、浏览器缺失仍然是**失败**而不是跳过），全量则交给一个新的
  nightly job（`nightly-e2e`），它刻意不在合入门禁里，也绝不在 PR 上跑。
  这样拆开，只有在两半合起来仍然盖住整层时才安全，所以
  `tests/static_gates/test_ci_lanes_match_marker_contracts.py` 现在断言：每一个
  标了 `pytest.mark.e2e` 的文件，都被拥有这一层的某条 lane 认领 —— 冒烟子集、
  nightly 全量扫描、拥有自己那个目录的 verification 分片，或者是串行 lane
  （`time_sensitive` 那批）。删掉那个 nightly job，现在会有一条测试变红，
  而不是悄悄地把这层覆盖弄丢。
- **验证 worker 自己的 LLM 用量现在进得了计划的台账
  （`backend/verification_worker.py`）。** 验证轮次跑在一个子进程里，而那个
  子进程在环境里用 `PDT_VERIFICATION_PLAN_ID` / `PDT_EXECUTOR_PLAN_ID` 写
  计划的名字——用量台账却只从 ContextVar 或 `PDT_PLAN_ID` 解析计划。于是
  worker 里的 `current_plan_id()` 解析不出东西，`record_llm_call()` 在写行
  之前就 `return False`，这一轮派发的每一次分派都被丢掉了：token 花掉了，
  而计划的 `llm_sessions.jsonl` 上什么都没有——那和一个「没花过钱」的轮次
  长得一模一样。现在计划绑在 worker 自己的入口上，用
  `plan_usage_context(plan_id=config.plan_id)` 绑；父进程给子进程写的那份
  环境里也补上了 `PDT_PLAN_ID`，于是上下文到不了的地方计划照样解析得出。
  仍然归不了因的写入现在计入 `sink_failure_count()`，不再无声消失：分派
  本身不受影响，但一个瞎掉的台账至少留下痕迹。
- **生产路径写下的结论现在能活过一次重建，而延后理由再也点不名一个本轮早已
  盖棺定论的结论（`backend/verification_executor.py`）。**
  `VerificationExecutor._record_result` 是 `BaseExecutor.run` 记录每一个验证点时
  走的那条路径，它盖了定义指纹、轮次与范围戳 —— 却没有盖命令指纹，只有 API
  路径（`record_verdict`）盖了。`is_stale` 把「没有指纹的结论」判为失效
  （无法证明出处），而 `_backfill_index_lists_from_verdicts` 会把每一条失效的
  结论从裁决表**与**轮次表里都摘掉 —— 于是生产路径刚写下的结论，在执行器重建
  那一刻又被摘掉了。执行器于是看不见自己刚跑出来的结论，门禁重算也看不见阻塞
  者：被门禁延后的那一层既没有被派发，也没有拿到一句诚实的理由。
  `_record_result` 现在用 `record_verdict` 用的**同一个入口**盖上命令指纹，并把它
  一起带进落库的那一行，于是「命令没有变」的结论在重建之后仍然有效。判据本身
  没有动：没有指纹的结论、命令变过的结论，仍然失效。另外，
  `rerun_deferred_gate_layers` 以前在「重算得出的理由点不名任何结论」时会保留账本
  里的旧理由 —— 那条旧理由点的是**当时**的阻塞者，而它可能早已翻绿，于是报告在说
  这一轮是被一个同一份报告里列为通过的结论挡住的。现在理由一律改写成**当前事实**；
  派发没赶上的那一轮改说「前提已消失」，而不是点一个已经不成立的结论。闸门本身
  没有动：阻塞者仍然失败的层仍然被延后、仍然不派发。

- **零进展检测器现在能看见「真的完成了任务」的那一层
  （`backend/agent.py`）。** 检测器比较的是*可调度视图*的前后两份快照，而这份
  视图过去是「载入时非终态」的那个子集——由 `_filter_terminal_tasks` 在载入时
  定下来，之后再没有重新派生过。有两条路径会把一个已终态的任务放回可调度状态：
  终态审计会把「completed 这个说法没有证据支撑」的任务重置回 `pending`；inline-review
  拦截路径会把被驳回的任务退回 `pending`。两者改的都是调度器读的那同一个任务对象，
  所以任务确实跑了、确实到了 `completed`——可它在前后两份快照里**都不存在**，两份
  快照相等，一个真干了活的层被记成静默层；run 随后以 `zero_progress` 这个具名
  理由停下，而这个理由说错了事：活其实干了、也记下来了。现在视图在每次读时重新
  派生——`_get_active_tasks_for_scheduling` 从状态写入真正作用的那份任务列表重新
  派生 `_active_tasks`——所以「当下非终态」的任务，无论是哪条路径放回来的，都在
  视图里。闸门本身没有动：它仍然问「这一层有没有改变任务列表」，什么都没改的一层
  仍然两边相等、仍然计入上限，真的什么都没改的 run 仍然以 `zero_progress` 停下。
  哪些任务会被派发也没有变：派发层是从完整任务列表构建的，不是从这份视图。

- **「启动这个计划」现在按实时状态与当前相位分派，不再按检查点的 `kind`
  （`backend/plan_lifecycle_service.py`）。** 门面的 stop 那一半一直按「此刻
  谁在跑」分派，start 那一半却还在按磁盘上一份检查点的 `kind` 分派 —— 于是一
  份旧文件决定了一次**全新**启动的去向。现在 start 用的是同一套分派：验证轮
  次在飞就派验证侧，执行在飞就派执行侧，都不在飞就按这条计划当前的相位 ——
  验证子机器的那些相位派验证侧，其余派执行侧；落在**共用**的 `failed` 相位
  上的计划（验证失败与执行失败落在同一个相位上）则问那一侧自己的记录：谁的记
  录说「我到终态了、活没干完」。检查点现在只决定**恢复了什么**（恢复到哪一
  轮、哪些任务），不再决定**派给谁**。

- **验证到终态的那一轮不再是恢复点（`backend/pause_state.py`、
  `backend/routes/verification.py`）。** 一份检查点存在，是因为工作**被打断**
  了，它的 `reason` 说的是哪一种打断。而验证循环**结束**、计划的活没干完时
  也会留下一份检查点，它用一个自己的词说明这件事（`verification_terminal`）
  —— 但读的那一侧只看 `kind`，于是下一次启动把已经结束的那一轮捡起来继续
  跑，轮次永远往前走不了，计划就卡在一个早已结束的轮次上。
  `pause_state.is_resume_point` 现在是「这份检查点是不是恢复点」的唯一答案，
  门面与验证启动读的是同一个函数。

- **四条分侧的历史 start/stop 端点带弃用标记，门面成为「这个计划」调用方的
  入口（`backend/deprecation.py`、`backend/routes/execution.py`、
  `backend/routes/verification.py`）。**
  `/api/execution/{id}/start|stop` 与 `/api/verification/{id}/start|stop` 把
  分支写进了 URL，于是每个调用方都得先知道答案才选得出端点。它们仍然可用
  —— 外部可能还在用 —— 但每一条现在都带 `Deprecation: true` 响应头、OpenAPI
  的 `deprecated` 标记，以及一条点名继任者（`/api/plan/{id}/lifecycle/start|stop`）
  的日志。
  **界面上的分侧按钮仍然调用分侧端点**：一个写着「开始验证」的按钮说的是
  *验证那一轮*，不是「当前相位说该跑哪一侧」—— 把它指向门面，会让它在相位为
  `executing` 的计划上悄悄变成「开始执行」。门面是给「我就是要启动这个计划」
  的调用方用的门。

- **预检变绿现在是一个终态，而不是「去找一个提交」的理由
  （`backend/agent.py`、`backend/retry_ledger.py`）。** 执行器在拉起子 agent
  之前，会拿任务自己的 `test_command` 对当前这棵树跑一遍。这条命令退出 0，
  意味着这个任务该做的活已经在盘上且处于通过状态，于是这个任务**不经过子
  agent**、也**没有提交**就完成了——因为压根没什么可改的。终态审计却按读
  其它已完成任务的方式读这个形状：「已完成、无 `commit_sha`、仓库里没有
  `[task-<id>]` 提交、没有 deliverable」，而这恰恰是一次被砍断的尝试的样子，
  于是它把任务重新派发。任务被再次派发，预检再次变绿，任务再次在没有提交的
  情况下完成，审计再次重新派发——一个闭合的循环，永远排不空，plan 最后以
  `failed` 收场，任务还挂在 pending 上。现在预检会说明它**是怎么样**完成这个
  任务的：写在完成事实的同一行上（一次原子追加，决定与理由不会分开），审计
  把这条事实读回来当作产出证据——一个「自己的验收闸门在它将要动手的那棵树上
  通过了」的任务是 `completed`，**不会**被重新派发。这个标记是从记录里读出来
  的，绝不从历史的形状去推断：同一个形状有两种可能成因——预检跳过，以及
  `task_started` 事实写丢了——而只有前者才是「活已经在盘上」的证据。其余一概
  不动：`completed_empty` 仍然重新派发「跑过却什么都没留下」的任务；读不出来
  的记录仍然是 `completed_unverified` 而不是重新派发；预检的四道闸（没有
  `test_command`、审计型任务、没有 `project_dir`、命令报不了失败）仍然回答
  「不适用」而不是「已经做完了」。

- **验证循环结束时现在也会留下一份 pause 检查点
  （`backend/verification_loop.py`）。** 计划停下来有四条路，其中三条会留下
  检查点——操作员按下的 `stop`、服务器关停（`backend/shutdown_checkpoint.py`）、
  严格 HITL 问题等超时——唯独第四条（验证循环终止、计划被路由到 `failed`）
  什么都留：一个「活没干完就停了」的计划，它的目录里没有任何关于它停在哪
  一轮、哪些任务在飞、哪些根本没跑过的记录（2026-12-08 走通这条路的那个
  计划，`pause_state.json` 根本不存在）。现在终止路径写下与另外三条相同
  的文档，用同样那两份中断清单（`routes.execution._stop_interruption`
  ——操作员 stop 用的那个 helper）、它所属的轮次，以及一个专用的 reason：
  `verification_terminal`。reason 必须是新词：
  `shutdown_checkpoint.is_shutdown_interrupted` 正是靠 reason 区分「服务器把它
  带走了」和「活自己死了」，所以终止路径若借用关停那个词，一个失败的计划就会
  看起来像一次崩溃——而这两种情况要的恢复方式并不一样。判定为通过的计划不写
  检查点（没有轮次可续），链路中途的终止也不写（链子还在跑，计划并没有停下
  来），写检查点永远坏不了它搭车的那次终止（写失败只丢记录，别的不丢），同一
  进程里同一个计划只盖一次章。

- **被晚收口真正派发、真正跑过、真正红了的关卡，不再被一份陈旧的延后名单
  改回 `DEFERRED`（`backend/verification_agent.py`）。** 执行信封是在晚收口
  派发**之前**建好的，所以它的 `deferred_vp_ids` 是派发前算出来的答案。把派发
  层的真结论合并回来时原先只动条目：一个真的被派发并跑过的关卡仍然留在延后
  名单里，报告层随后把它的 `status` 改写成 `DEFERRED`（并顺手摘掉它的需求
  偏离），而专为这种情况写的负控又把它跳过了——因为它拿同一份名单当「这一轮
  没跑」的证据。账本里一条 `FAILED` 都不剩，`_derive_overall_status` 于是算出
  `SKIPPED`，编排器判「本轮什么都没判」→ `loop_stopped`、零条修复任务，后面
  几轮从未被尝试。合并现在同步刷新 `deferred_vp_ids`——只有「它被派发了**并且**
  合并进来的条目带着一条真结论」才摘掉（派发了却没拿到任何裁决的、或状态本身
  是 `DEFERRED` 的，仍然留在名单里）——而负控 `_restore_ran_gate_failures` 的
  判据也从那份名单换成「这个关卡本轮到底有没有真跑」（账本里那条 `FAILED`
  且不是从别的轮次复用来的，即没有 `reused_from_round`）。

- **一轮确认下来的缺陷现在会写进报告的 `confirmed_defects`
  （`backend/verification_agent.py`）。** 写边界**读**这份名单 ——
  `VerificationPersistenceManager._build_repair_records` 拿它的 `vp_id` 和
  `repair_task_id` 去和计划任务的 commit 对账 —— 而判定层从来不写它，于是
  写边界把它补成 `[]`。一份带着真失败的报告和一份没有失败的报告，在那个
  读者眼里长得一模一样。这份名单现在从条目自己派生，跑在每一层裁决还原
  **之后**：终态 `status` 是 `FAILED`、且 `failure_class` 不属于
  `verification.failure_history.SUPERSEDED_FAILURE_CLASSES`（`infra` 和
  `criterion_defect` —— 这两类框架明说不买修复任务）。`repair_task_id`
  留空：本轮的修复任务此刻还不存在，而读者本来就支持「修复任务还没写
  下来的缺陷」——它会退回按 `vp_id` 去对账。

- **重跑后转绿的验证点现在会进判定流与进度视图，而不只是进报告
  （`backend/verification_agent.py`）。** 本轮会把被环境挡住的验证点重跑一次，
  而重跑走的是执行器用的那个闭包——所以它按与首次尝试相同的规则判定。首次
  尝试拿到一条裁决后做的是**两**件事：把它折进报告所依据的执行信封，以及把它
  落库——判定流里多一条（`verif_repo.append_verdict`）并刷新进度视图
  （`verif_repo.update_progress_state`）。重跑只做了前一半，于是一条先被阻塞、
  重跑后通过的验证点，报告说 PASSED，而它最后一条落库的裁决仍然说 BLOCKED，
  进度视图也仍然把它列在失败里。现在 `_merge_rerun_results` 会为每一条**确实
  被它替换掉**的条目记录裁决，并把该点挪到它新状态所属的桶里；归属哪个桶由
  `verification_buckets.bucket_for_status` 决定——写侧与读侧共用的唯一一份规则，
  因此 DEFERRED 或 UNKNOWN 的重跑会让该点不进任何终态列表，与读侧的推导完全
  一致。重跑够不着的验证点保持原条目、什么都不记录；报告所依据的执行信封不受
  影响——记录是合并之外的第二次写入，从不改动合并本身。落库的那条裁决同时带上
  与首次尝试相同的出处：由本轮自己的执行器用它自己的盖章入口盖上命令指纹、定义
  指纹、范围、轮次与序号。少了这些戳，下一轮水合回来会把它判成「出处失效」摘掉、
  该验证点重新进 pending 再跑一遍——正是 `command_fingerprint` 当初要防的病。

- **任务的终态现在从证据读出，而背后什么都没有的 `completed` 行会被重新派发，
  不再被采信（`backend/agent.py`、`backend/retry_ledger.py`）。** 执行器是在
  一次尝试收尾时写下完成状态的，因此一个在任务中途被杀的执行器已经把它写下
  来了——`commit_sha` 为空，仓库里也没有任何 `[task-<id>]` 提交。之后每个读者
  都照单全收，于是一个 repair 任务在提交前被杀掉的 plan，会得出「自己的修复
  毫无进展」的结论。调度器现在会在每个 run 里、第一批 layer 派发之前，审计
  plan 声称已完成的任务，读证据而不是读状态：崩溃记录上的 `death_class`
  **只读、不重新推导**；而产出证据——`[task-<id>]` 提交、非空的
  `commit_sha`、或一个不产出提交的任务的 deliverable——是唯一能让任务成为
  `completed` 的东西。由此得到八类状态，每类一个动作：`completed` 继续；
  `completed_empty` 与 `never_started` 重新派发；`stopped_expected` 静默挂起
  等 resume，不重拉、不告警；`killed_unexpected` 与 `stalled` 重拉一次，stall
  带更短的 timeout；`crashed` 与 `agent_aborted` 不重拉，问人。缺少
  `task_started` 事实**永远不是**反对完成的证据——被预检 `test_command` 跳过
  的任务本来就没有这条事实，而那次跳过是合法的——所以 `never_started` 绝不
  由缺失的 `task_started` 判定。重拉由一个落盘的刹车管着，因为每个执行器都是
  新进程：窗口从**第一次**被杀起算，而不是从重拉起算（从重拉起算的话，
  「被杀→重拉→跑 40 分钟→又被杀」每次都会把计数重置），计数按同一个 task id
  且要求连续（中间成功过一次就清零），另有连续三次的绝对上限，堵住「每次都
  刚好超出窗口」的任务。刹车触发时打一条告警日志，并通过
  `hitl.models.DecisionRequest` 与 `hitl.service.create_decision` 问人——不新增
  任何通知通道——而被人回答过的问题会清零计数。重拉是续跑，不是重做：它不做
  stash、不 checkout、不 reset，对工作区跑的唯一 git 命令是
  `git status --porcelain`，用来记录本次重拉继承了多少个未提交改动。

- **修复轮次现在必须先自证证据，才会被采信（`backend/verification_persistence.py`、
  `backend/verification/orchestrator.py`、
  `backend/verification/evidence_gates.py`）。** 某条修复任务的
  `test_command` 通过了，而它要修的验证点在随后两轮里仍然 FAILED：执行器的
  pre-flight 跑了这条命令，发现是绿的，于是跳过 subagent，写下
  `status='completed'`，`commit_sha` 为空、历史里也没有任何对应提交——修复根本没
  跑。现在有三道闸门堵住这种假证据。**负控**：修复任务派发之前，先在修复前的
  树上跑它的 `test_command`；绿说明这条命令不覆盖要修的那个失败，任务被标为
  `rejected_unverifiable`、不派发，并带着理由交回修复生成那一步重新生成；红则照常
  派发；不确定（没有命令、没有目录、超时、环境起不来）两者都不是，照常派发并带上
  `negative_control_inconclusive` 标记——环境问题不是对任务的判断。修复前的树永远
  不会被 stash 或清理：未提交改动只记一个数量，不去动它。**终止闸门自证**：在以
  `same_failure_repeated_after_max_attempts` 终止之前，本轮先把支撑这个计数的原始
  证据（`round` / `vp_id` / `repair_task_id` / `task_status` / `commit_sha` /
  `end_reason`）列进终止记录与返回值；只要有任何一轮被计数的证据不是「真的修完」
  （`commit_sha` 为空、历史里没有对应的 `[task-<id>]` 提交、pre-flight 跳过、
  或崩溃记录点名了它），就不许这样终止，而是改判为「修复从未运行」并继续正常的
  修复循环。终止时 `repair_tasks: []` 那种整轮清空被收窄：只冻结命中上限的那几条，
  本轮其余失败项照常拿到修复任务。**报告矛盾自检**：镜像了 `status=completed`
  却 `commit_sha` 为空的修复记录会多一个 `contradiction:
  "completed_without_commit"`（镜像出来的 status 不改写），并且这个矛盾会被写进
  报告的 `summary` 和 `failure_class_counts`，不能被一眼读过去。

- **产出不了可用 repair 任务的验证轮次，现在会问人，而不是静默结束 plan
  （`backend/verification_loop.py`、`backend/verification/orchestrator.py`、
  `backend/repair_generator.py`）。** 失败项没有拿到 repair 任务的轮次，可能在
  写下终止状态、耗尽轮次预算或 repair 生成失败时**一条人工决策都没建过**：
  生成抛错、循环重试、plan 失败，而没有人被告知。现在有三条出口通过既有的
  决策通道到达操作者：模型**答了**但内容不可用，与模型**调用**本身失败被区分
  开来（前者是结构性的，立即问人；后者仍是瞬时的，保持今天「下一轮重试」的
  行为）；有失败项却没有 repair 任务的死路，在写下终止状态之前先问；凡是没能
  变成 repair 任务的模型内容——未知顶层键、解析器拒收的 `tasks` 行、
  escalation 形状的条目、根本不是 JSON 的回复——一律交给人，而不是记个日志
  就丢掉。能归属到某个失败验证点的内容变成该点的问题；指不到具体 VP 的内容
  合并成**一条** plan 级问题，并写明这一点。每个问题都引用模型原话，超过
  2000 字符截断并标注；原始回复文件只在它确实存在时才会被点名。回复 schema
  未变（仍然只有 `{"tasks": [...]}`，不为模型实际会给的东西新增键），人工决策
  的选项沿用既有词表、不另造一套；决策创建失败时保持既有的 fail-open 语义。
  同时，repair 回复在解析前后都会被记录（类型、长度、sha256、原文落盘），让
  下一次发生时可查；这一部分行为中性，解析与抛错的触发条件一字未变。

- **验证 worker 现在除 `backend/` 外也把仓库根放进 `sys.path`
  （`backend/verification_worker.py`）。** 父进程以 `cwd=backend/` 加
  `python -m verification_worker` 启动子进程，因此路径上只有 `backend/`，
  而 `backend/` 下有十五个模块用绝对前缀 `backend.` 导入同级模块——其中
  `backend/prompts.py` 是模块级导入。于是
  `verification_worker` → `verification.orchestrator` → `prompts` 这条链
  抛出
  `ModuleNotFoundError: No module named 'backend'`，
  子进程在轮次开始之前就退出：父进程只看到退出码，`verification_worker.log`
  是空的。仓库
  根以**最低优先级**追加在路径末尾，因此 `backend/` 仍然优先命中所有扁平
  顶层名，路径上已有的任何模块都不会被遮蔽；从仓库根启动的
  `python -m backend.verification_worker` 形式不受影响。此前该配置下子进程
  根本无法跑出结论，因此本次改动改变了哪些轮次能产出结论。

- **新增临时探针工作流，用于定位 `pull_request_target` 启动失败
  （`.github/workflows/prt-v1-min.yml`、
  `.github/workflows/prt-v2-types.yml`、
  `.github/workflows/prt-v3-closed.yml`、
  `.github/workflows/prt-v4-perms.yml`、
  `.github/workflows/prt-v5-original-shape.yml`）。** `pull_request_target`
  加载的是**默认分支**上的工作流，因此此前「任何 `pull_request_target`
  工作流都无法启动」的结论其实从未被验证过——被验证的只有原来那份
  `cla.yml`。这五个最小变体分别单独改变 activity types、`permissions`
  块与 `issue_comment` 组合，以便定位到底是哪一项导致启动失败。它们是
  诊断用的，将由随后恢复正确触发器的改动一并删除。不涉及运行时或判定
  行为变更。

- **五个临时 `pull_request_target` 探针工作流已删除
  （`.github/workflows/prt-v1-min.yml`、`.github/workflows/prt-v2-types.yml`、
  `.github/workflows/prt-v3-closed.yml`、`.github/workflows/prt-v4-perms.yml`、
  `.github/workflows/prt-v5-original-shape.yml`）。** 它们只为一个问题而存在：
  本仓库为什么没有任何 `pull_request_target` 工作流能启动？结论已拿到：五个
  变体、跨三个分支共 26 次运行，每一次都以 `startup_failure` 告终，连最小的
  那个（`run: echo`、没有 activity types、没有 `permissions` 块）也一样。因此
  「本仓库任何 `pull_request_target` 工作流都无法启动」现在是被证明的事实，
  而不是从单个工作流推断出来的结论；探针已无问题可答，故予删除。
  `.github/workflows/cla.yml` 未改动：触发器仍是 `pull_request`，关于该触发器
  的注释保持原样。不涉及运行时或判定行为变更。

- **CLA Assistant 工作流改用 `pull_request` 触发（原为
  `pull_request_target`）（`.github/workflows/cla.yml`）。** 本仓库任何
  `pull_request_target` 工作流都无法启动（`startup_failure`，连最小的
  `run: echo` 版也一样），导致必需检查 `cla-assistant` 从未上报，拦住
  了所有 PR——包括维护者自己的。`pull_request` 与 `issue_comment` 均正常
  启动。action 版本、allowlist 与签名分支均未改动，被豁免的账号仍然无需
  签署即可通过。不涉及运行时或判定行为变更。

- **CI 新增外部贡献 CLA 签署检查（`.github/workflows/cla.yml`）。**
  新增 CLA Assistant 工作流：未签署的贡献者会收到失败的检查状态与
  签署指引，在 PR 中回复
  `I have read the CLA Document and I hereby sign the CLA`
  即可完成签署；签署记录提交到 `cla-signatures` 分支的
  `signatures/version1/cla.json`；维护者账号与机器人在豁免名单中。
  协议文本见 `CLA.md`，中英双语签署说明见 `CONTRIBUTING.md`。
  运行时行为与判定语义不变。

- **refiner 可以停下来问人，而不是继续拆（`backend/agent.py`）。** 当 refiner
  判断「拆解解决不了这个失败」—— 问题在测试标准里、在任务被禁止改动的层里、
  或需求本身自相矛盾 —— 它现在回
  `{"verdict": "ESCALATE_TO_HUMAN", ...}`，而不是回任务列表。executor 把它变成
  一条绑定该任务的 HITL 决策（`source="executor_refiner"`），**不**把任务标
  失败；开放中的决策会把这个任务及其全部下游移出调度，直到人回答；回答后自动
  解闸。没有给理由（`why_split_wont_help` 为空）的升级、或决策创建失败，一律
  回落到旧行为（任务失败）—— 绝不让这次结局静默消失。正常拆分一字未变：
  能拆就拆。

- **执行阶段的拆分闸门不再要求「两次失败长得一样」
  （`backend/agent.py`、`backend/failure_classification.py`）。** 同一任务三次
  以**不同**原因失败 —— 硬超时、测试失败、子 agent 改了测试 —— 过去会 refine
  三次却始终不允许拆分，因为闸门要求同一指纹出现两次；任务于是死掉、下游全部
  阻塞。现在闸门是「**这一类**失败允许拆分（remedy 为 `retry_then_split`）**且**
  这一次额外尝试已经用掉」；指纹仍然用于计数与历史去重，但不再参与判定。refiner
  同时拿到整条 lineage 的失败历史（`[FAILURE HISTORY]`，按 fingerprint+kind
  去重，保留最新 5 条）而不是只看最后一条，于是它能看出「一个子 agent 不够」。
  `UNKNOWN` 由 `retry_then_split` 收紧为 `never_split` —— 没有错误文本就没有
  拆分依据；首次失败的那一次额外尝试照旧。

- **常设补记：`88d898f9` 的命令类豁免（`backend/verification_evidence.py`）。**
  `_ran_the_declared_entry` 命令豁免 —— 让 `verdict_subject_mismatch` 不再拿
  命令类验证点输出里的文件名做比对 —— 已随下面的 0.2.1 一节发布；这里同时再
  点名一次，好让本次未发布记录仍然指向它所补记的那个提交。

- **`pull_request` 触发器上方的那句注释原本是假的，现在改成实情
  （`.github/workflows/cla.yml`）。** 旧句子说本仓库私有、没有外部 fork。
  实际上本仓库是 public 且允许 fork，而 fork PR 的工作流审批策略已设为
  `all_external_contributors`：外部贡献者的 PR 工作流要等维护者点批准才运行，
  批准之前就能看到 diff。触发器本身没有改：`pull_request_target` 在本仓库里
  任何工作流都启动不了（连最小变体也一样，每一次都以 `startup_failure`
  告终），所以触发器仍然是 `pull_request`。这个选择的代价现在按实情写明：
  `pull_request` 跑的是 PR head 分支里的工作流，因此提 PR 的人理论上可以在
  自己的分支里放一个同名 job，把必需检查骗绿。触发器、permissions、jobs
  与 action 参数一律未动，只有注释文字改了。

- **任务不再能回滚掉兄弟任务已提交的工作（`backend/agent.py`）。** 越界写入闸门
  判断「这条路径是不是别的任务写的」靠比较*血缘*，而血缘一直取任务 id 的第一段。
  两个互相独立的修复任务——`repair-20` 与 `repair-21`——由修复任务生成器命名、
  共用这一段，于是兄弟任务已提交的路径被当成了本任务自己写的：变更集把它留下
  来，随后的回滚就把已经提交的工作擦掉了。现在闸门比较的是*任务家族*，按
  plan 里的任务行来解——只有当那个 id 真的存在一个任务时，前缀才算入同一家族。
  因此 `repair-20` 与 `repair-21` 是两个家族，而 `3` 与 `3-2`（refiner 拆出来
  的子任务）仍然是同一个。新规则落在 `_ownership_lineage_id`；失败计数那条血缘
  没有动，`_note_failure` 仍然通过 `_lineage_id` 按家族统计重复次数——那正是它
  被写出来时要回答的问题。

- **验证已通过的计划，补写要求书后可以直接启动收尾阶段
  （`backend/routes/verification.py`）。** 收尾阶段一直只有一个入口 ——
  `verification_loop._handle_passed_round` 里的验证出口 —— 而那个出口问的是
  「计划**此刻**有没有声明要求书」。当时没有要求书的计划径直走到 `completed`，
  收尾阶段从未运行过，之后也没有任何东西会再运行它。于是「要求书写在判决之后」
  的计划被搁浅了：它验证通过了，工作流认为它已经结束，而那本没人读过的要求书
  就摆在那里。新增的 `POST /api/verification/{plan_id}/postprocess/start` 正是
  这种计划缺的那条出口，而且它**什么都不重跑** —— 不重跑验证轮次、不碰验证报告、
  不碰修复队列、不消耗轮次预算；判决是被**读**出来的，不是被**产**出来的。
  凡是不能担保的事，它一律在写入与启动之前就拒绝：相位必须是 `completed` 或
  `verification_passed`（`postprocess_failed` 有自己的门
  `/postprocess/resume`，答复里指向它），`plan_verification.verification_status`
  必须恰好是 `passed` —— 因此没有验证行的旧 `completed` 计划会被拒绝，因为
  `completed` 也是执行结束时的落点 —— 而且 `plans/{id}/postprocess.json` 必须
  存在且是一本合法的要求书。

  「这个计划进入收尾阶段」这个认领是**一次原子的 CAS**
  （`RoutingRepository.try_mark_phase`）：同时到达的两个调用只有一个赢家，另一个
  被 409 拒绝 —— 相位的那次写**就是**闸门本身，因此不存在「两个调用都过了闸门」
  的窗口。端点答复的相位，是那次 CAS **确实写进去**的相位：并发落败的一方被 409
  `phase_mismatch` 拒绝，答复里报的是行上**现在**的相位，绝不会答复一个并不存在的
  `post_processing`；而认领本身写不下去（写抛了异常，或还回去也没成功）才是 500。
  若认领之后收尾阶段起不来，这个认领会被**还给**计划 —— 相位退回原处，
  端点答复 5xx —— 于是计划不会被留在
  「停在 `post_processing`、背后什么都没有、也回不去」的状态。另加两道闸门，
  两道都是拒绝：**落后于基准**的分支被 409 拒绝，而这道检查是**只读**的
  （`git merge-base --is-ancestor`）—— 它既不合基准也不重新验证，因为这个端点
  按契约什么都不重跑；已经带着终态 `postprocess_report.json` 的计划被 409
  拒绝，因为 `start()` 会把整本要求书从头重算一遍，把已经跑过的条目的对外动作
  （push、提 PR）再执行一次。

  第二轮评审又堵上了同一个端点上的五个口子（`backend/routes/verification.py`）。
  基准对齐闸门原来把**任何** git 失败都当成「这里没有树」而放行 ——
  `detected dubious ownership` 的仓库、缺失的 git、超时、消失的目录，全都会把
  这道闸门**静默关掉**。现在只有 git 自己说的「not a git repository」才算
  「这里没有树」；其它失败都是「问不出答案」，而问不出答案就**拒绝**（409
  `base_alignment_unknown`），而不是放行。两次只读 git 调用也带上了自己的短预算
  （10 秒）：这是同步请求线程，不是后台验证线程，挂死的目录不能占住请求线程两
  分钟。有目录但**没有 routing 行**的计划现在答 404 —— 工作流不认识这个计划 ——
  而不是答一个关于同样不存在的相位的 409。`verification_loop` 的 import 挪进了
  启动阶段那个 `try` 里面，于是 import 失败与启动失败走同一条路：把认领还给
  计划。而相位变化现在只**播报一次**：认领用的那次 CAS 自己就会播报它，路由自己
  那次多余的播报（一次相位变化发两条同义事件）已经删掉。

  第三轮评审又堵上了同一个端点上的四个口子（`backend/routes/verification.py`、
  `backend/postprocess/report.py`）。基准对齐闸门还剩两类 fail-open：仓库元数据
  **坏了**的目录（`.git/HEAD` 被删、`.git` 指向一个不存在的 gitdir）与「从来就不是
  仓库」的目录拿到的是 git 同一句「not a git repository」；而 **bare** 仓库 —— 或者
  把 `.git` 目录本身当成项目目录 —— 的 `rev-parse --is-inside-work-tree` 回答
  `false` 且退出码是 0。这两类原来都被放行。现在只有**根本没有** `.git` 的目录才算
  「这里没有树」；坏掉的仓库与没有工作树的仓库一律 409 `base_alignment_unknown`，
  答复里说清是哪一种。项目目录**读不出来**（状态库读不出）也不再被当成「这个计划
  没有项目目录」：前者是「问不出答案」（拒绝），后者是「没有树」（阶段照跑）。不是
  UTF-8 的终态报告原来会从读取器里逃出去变成 500（`UnicodeDecodeError` 是
  `ValueError`，不是 `OSError`），现在与「不是 JSON 的报告」一样被报成 409
  `postprocess_report_unreadable`。而把计划带进收尾阶段的那次认领，现在是一次
  **版本** CAS：闸门读到的那个版本随写一起走，而路由行的每一次写都会动它，所以
  认领成立就证明「读过之后没有任何人写过这行」—— 这正是回滚精确的前提：相位退回
  的是**认领出发时**的相位，而不是并发写者留下的相位。在读与认领之间被写过的计划
  现在被拒绝（409 `phase_mismatch`），而不是从一个没人读过的相位上认领。

  第四轮评审又堵上了同一个端点上的三个口子（`backend/routes/verification.py`）。
  基准对齐闸门原来问的是「**这里**有没有 `.git`」，并把「没有」读成「这里没有
  仓库」—— 但 clone 的元数据可能在树的**祖先**目录里，而 git 对「坏掉的 clone 的
  子目录」和对「从来就不是仓库的目录」说的是同一句话。现在闸门改问 base-drift
  模块自己的判定（`base_drift._belongs_to_repository`，正常进入收尾阶段用的就是
  它）：它向上遍历祖先，问有没有哪个目录带着仓库的标记 —— 于是坏掉的 clone 被
  拒绝（409 `base_alignment_unknown`），而不是被当成「没有仓库」。那条「项目目录
  读不出来」的拒绝分支在生产里**根本不可达**：它用的共享助手把状态库的失败吞掉、
  一律回答 `None`，而那与「这个计划没有项目目录」是同一个答案。于是路由自己解析
  项目目录，把两者分开 —— 执行行读不出来、状态库打不开，现在一律 409
  `base_alignment_unknown`；而真的没有项目目录的计划仍然照跑。审计轨迹现在也说得
  清是**谁**推进了相位：权威自己的审计行记录了「有一次强制相位迁移、迁到了哪里」，
  但它的 actor 是那次 CAS 本身，说不出「是**操作者**经本端点把一个已终态的计划
  推进了收尾阶段」—— 路由于是往计划自己的持久审计轨迹
  （`plans/{id}/logs/audit_events.jsonl`）里写一条记录：启动一条、回滚一条，写明
  端点、计划出发的相位与到达的相位。

  第五轮评审（约定的最后一轮）又堵上了同一个端点上的四个口子
  （`backend/routes/verification.py`）。**归档**计划（目录名在归档截止日之前）是
  只读的：所有写它的端点一律答 410，四张 `plan_*` 表不动 —— 而本端点原本不在那个
  集合里，于是归档计划可以被启动：相位被推进，一个要求书里可能带着 push 或提 PR
  的收尾阶段开始跑。现在它在写入任何东西之前答 410（并且在相位闸门之前，于是归档
  计划不会被读成一次普通的相位错误），并且加入了
  `backend/tests/integration/api/test_archived_plan_write_returns_410.py` 的参数化
  矩阵。基准对齐闸门不再读 git 的**措辞**：它找的是英文的「not a git repository」，
  而一个说别的语言的 git 会让闸门拒绝它本该放行的那一类 —— 一个**不属于任何仓库**
  的目录（那里没有分支也没有基准）。现在这个判断由 git 的退出码与文件系统（就是
  base-drift 模块自己的那个判定）决定，所以 git 说什么语言不影响结论。端点
  docstring 现在与实现一致；审计轨迹也把**被拒绝的**回滚叫成它本来的样子 —— 一条
  把被拒绝的回滚说成回滚的事件，与操作者正在读的 500 答复是矛盾的。
  第七轮评审又堵上了同一个端点上的三个口子（`backend/routes/verification.py`、
  `backend/verification_loop.py`、
  `backend/state_machine/repositories/routing_repository.py`）。**收尾阶段自己的线程
  里**出的错（惰性 import 失败、要求书读不出来、编排器建不起来）发生在请求已经答复
  200 之后，所以请求自己那个 `try`/`except` 看不见它，认领也就永远没有还回去 ——
  计划停在 `post_processing`、背后什么都没有、报告永远不写、每次重试都是 409，
  `/postprocess/resume` 也一样拒绝。现在收尾阶段多了一个**可选的**失败回调
  （`_start_postprocess(plan_id, on_failure=...)`），路由传进去的那个回调会把认领
  还回去、用与同步归还同样的两个事件名把它记进审计轨迹、并记日志；验证闸门自己
  那条调用路径不传回调，行为逐字节不变。关于**写**的冲突不再被当成关于**行**的
  冲突来答复：`ConflictError` 现在带着权威自己的 reason code，于是认领写不下去
  （锁没抢到、迁移被权威拒绝）就是 500 `postprocess_claim_failed`，答复里说的是
  「这一次写没有落库」，而不是一个谎称「相位被改了」的 409 `phase_mismatch`。树
  的判定也有了自己的预算：它是**文件系统**问题（base-drift 模块从目录往上走），
  挂死的挂载点让 `stat` 永远不答，而路由那 10 秒的 git 预算并不覆盖这段遍历 ——
  于是判定改在一个工作线程上跑、带着同样短的预算，预算内没答完就是**说不清**
  （409 `base_alignment_unknown`），而不是让请求线程被挂死的挂载点一直占住。

  第八轮评审又堵上了同一个端点上的十四个口子（`backend/routes/verification.py`、
  `backend/verification_loop.py`、`backend/postprocess/retry_budget.py`、
  `backend/state_machine/repositories/routing_repository.py`）。**归还认领**的那次写
  把相位账本也写了：账本是「计划**离开**过的相位」，而卡片靠它分辨「✅ 收尾成功」
  （收尾阶段关掉了这个计划）与「✅ 已完成」（从验证直接走到完）—— 于是收尾阶段根本没
  跑起来的计划，被报成了跑过的那个。现在**认领与归还都不再碰账本**
  （`keep_history=True`）：计划并没有真的离开它来的那个相位。「已经跑完」那道闸门
  只看报告，于是**只有进度文件、没有报告**的计划（阶段跑了一半就停了）还能再启动
  —— 而启动会从头重算第一轮：要求书改过就对不上任何旧判定，于是每一项都重跑一遍，
  连对外的 push/PR 也在内。现在它被拒绝（409 `postprocess_unfinished`），并说清
  该走哪扇门。失败回调**太宽**：任何异常都会触发它，于是已经自己结算了相位的阶段
  被归还、写下了一条假审计，而跑到一半崩掉的阶段被说成「压根没起来」。它现在**只在
  阶段还没接管计划时**才触发；已经接管了的阶段保留自己的结论，崩溃被写进计划自己的
  审计轨迹（`postprocess_stage_crashed`），**错误**是阶段自己的那个 —— 结算在自己的
  `try`/`except` 里跑，所以结算自己再失败也换不掉它要结算的那个崩溃。崩了却什么
  都没说出来的阶段会把计划**停放**下来，而不是把它留在 `post_processing`（那里它没
  有回路）。验证闸门与续跑端点**根本没有**失败接缝，阶段在接管计划之前死掉时，计划
  就被搁浅在 `post_processing`；现在两者共用同一个线程体与同一条接缝 —— 闸门把相位
  还回这一轮挣到的终态，续跑把计划重新停放、并把这次失败的尝试记进续跑额度。审计
  轨迹写在**起线程之前**，于是它按事情发生的顺序读。500 答复里报的相位改成**行上现
  在**的相位，而不是这次请求读到的那一个。项目目录**已经不在**时会被判成「不属于
  任何仓库」而放行，可要交付的那棵树其实没了 —— 现在是 409
  `base_alignment_unknown`。同时在跑的目录判定**有上限**，对着挂死的挂载点重试不再
  多留一个线程。路由冲突现在按它**带着的码**分类（`ConflictError.code`），不再按
  消息的措辞：关于**写**的冲突（锁没抢到）是带着那个码的 500，关于**行**的是 409。
  **写着但写坏了**的要求书不再被答成「没有要求书，请去写文件」：加载器点名是哪一项
  不对，答复把它带上（409 `postprocess_spec_invalid`）。路由只**开一次**状态库 ——
  项目目录也是用同一条连接读的 —— 而基准对齐闸门里画那条线的规则只写一遍，在实现它
  的那个 helper 里。

- **合并另一条分支带进来的上游改动，不再被算作本任务的未声明写
  （`backend/agent.py`）。**
  任务把另一条分支合并进来时，并没有写下合并改变的所有文件：自两条分支分叉以来，
  另一条分支自己的提交也跟着一起进来了。未声明写这道闸门拿的是「相对 attempt 的
  baseline 变过的所有文件」与「任务声明过的文件」对比，于是上游那些文件被判成了
  任务越界 —— 基准漂移的冲突修复任务因为一次它被要求做的合并而失败，回滚随后把
  上游的文件 checkout 回 baseline 的内容，而 `HEAD` 仍停在那个 merge commit 上，
  工作树与自己的历史脱节。
  **只有内容仍然等于合并提交自己产出的内容，才被免掉。** 一个路径离开变更集，要同时
  满足两件事：合并的上游一侧自分叉点以来确实改过它 —— 两侧是用
  `git merge-base --is-ancestor` 分开的，上游自己的改动是拿 merge base 当另一头
  收拢的 —— 并且它在工作树里的内容与合并提交产出的内容**完全一致**
  （`git diff --quiet`）。任务自己在合并之上做的任何编辑，内容都与合并提交不同，
  于是仍留在变更集里，照旧被判。

- **两边都改过的文件是合并自己的产出，不是任务的未声明写
  （`backend/agent.py`）。**
  合并继承的过滤器拿路径去对**上游父提交**，于是只免掉了上游自己的内容。而一个
  *两边都改过*的文件既不是上游父提交的，也不是本分支的：`git merge` 把两边的改动
  合成了一份内容，那是合并自己的产出。拿上游父提交一比，这份合成看起来就像任务
  越界 —— 任务因为一次它被要求做的合并而失败，回滚随后把文件 checkout 回合并前的
  内容，而 `HEAD` 仍停在那个 merge commit 上，工作树与自己的历史脱节。
  `_paths_inherited_from_merge` 现在拿工作树去对**合并提交自己**
  （`git diff --quiet`），于是合并产出的东西一律算继承：上游自己的改动、两边都改
  过时 git 合成的结果、以及合并解掉的冲突。
  `_undeclared_writes_this_attempt` 因此不再把两边都改过的文件报成任务的写。
  任务在合并**之后**写下的东西 —— 无论留在工作树里还是已经提交 —— 仍然与合并提交
  不同，于是仍留在变更集里，照旧被判。
- **复用判断现在数的是「真的会被派发的那些」（`backend/verification_executor.py`、
  `backend/notifications/cards.py`）。**
  判断里的 `rerun` 回答的是**另一个**问题：「有多少条**没复用**」。它把「本轮已经
  判过、不用再跑」的那些也算进去了 —— 它们同样是「没复用」。飞书卡片把这个数印成
  「本轮待派发 N 条」，于是操作者看见的数与它描述的那一轮对不上：卡片写着 63，
  那一轮实际派发的是 25。
  判断里现在多带一个 `dispatched` —— **真的会被派发**的条数，由派发侧用的**同一份**
  口径 `vps_requiring_dispatch` 数出来（所以只有一个答案，不是两个），外加
  `already_concluded`（`total - reused - dispatched`）。
  这四个数说的是**同一个集合**：派发的工作集（`_build_items_from_plan`）。计划自己
  作废的（`obsolete` / `superseded_by`）与被移除的验证点永远不会被派发，于是它们
  既不被判，也不被数。此前判断遍历的是整份计划 —— 作废的那条会被判、被算进
  `total`，还让 `dispatched` 比那一轮真正派发的多一条。于是 `total` 现在数的是
  工作集。
  `reused` 的含义一个字没改，`rerun` 也是：它仍然是 `total - reused`，即「没复用」，
  **永远**不是「待派发」。
  卡片现在写的是「本轮派发 N 条 · 本轮已判 M 条」。本次改动**之前**落库的判断不带
  `dispatched`，它仍然渲染旧句 —— 账本里的旧行照样读得出来。
  `_reuse_decision` 也不再把延后的那条说成 `already_concluded_this_round`：
  `DEFERRED` 不是结论（`is_round_conclusion`），那条验证点照样会被派发 —— 它现在
  是 `deferred_this_round`，一个**自己的**理由词。
- **进度 payload 说的是它自己那一轮的事
  （`backend/routes/verification.py`、`backend/verification_buckets.py`、
  `backend/notifications/cards.py`）。**
  卡片上印的两个事实，说的并不是卡片正在讲的那一轮。
  **复用判断**由执行器的 pre-flight 写出，也就是**开跑之后**才写 —— 在那之前
  `progress_state.reuse` 里还是**上一轮**的那份。于是刚开跑的一轮（或者被 reset 成
  1 的一轮）会在「🔄 当前轮次：round 1」下面印着「♻️ 复用判断：复用 1 条 …」：
  同一张卡片上两轮的数字，操作者没法分清那些数属于哪一轮。现在 payload 只在
  `reuse.round` 与它报出的 `verification_round` 相同时才给这份判断，否则一律回答
  `None` —— 卡片本来就不渲染缺失的复用判断这一行，所以还没判过的那一轮看起来与
  改动前一模一样。
  **作废的验证点**是第二个事实。一条 `obsolete` 的验证点永远不会被派发、也永远
  产生不了裁决，可它一直待在 `pending_vps`、`counts.pending` 和 `counts.total`
  里 —— 进度条永远到不了 100%，而且这个总数与同一张卡片上复用判断自己的工作集
  口径互相打架。一条 `obsolete` 验证点上的 `PASSED` 裁决还会被算成**已完成**
  （`bucket_for_status` 只认 `FAILED` 那条规则），于是同一条验证点同时又是完成
  又是未完成。现在 `obsolete` 的验证点整体离开展示集合：`vps`、`counts`、
  `pending_vps`、`completed_vps`、`failed_vps` 与 `skipped_vps` 说的都是**同一个**
  集合，而 `counts.total` 就是复用判断自己的 `counts.total`。
  `superseded_by` 的父验证点一个字没动 —— 它自己带着裁决，它的 `FAILED` 仍然进
  跳过桶，行为与此前完全一致。

- **卡片只说一个状态、只给一个窗口和一条进度条，也更短了
  （`backend/notifications/cards.py`）。**
  标题和正文以前在回答两个不同的问题。**任何**相位都由验证列来决定标题，于是一个
  相位是 `failed`、而 `verification_status` 列还停在 `running`（那一轮早就结束
  了）的计划，顶着蓝色的「🔄 验证中 · … round 1/4」标题，正文却写着
  「📍 当前状态：失败（failed）」。而一个任务全做完、相位却是 `failed` 的计划，
  顶着**绿色**的「⚠️ 已完成（N 个失败）」。
  相位是计划自己的结论，现在由它决定标题：终态的非验证相位（`failed` / `stopped`）
  永远不会被过期的 `verification_status` 改名 —— `phase=failed` 说红色的「❌ 失败」，
  `phase=stopped` 说「⏸ 已停止」，永远不是绿色。相位没有开口的地方，终态的验证
  裁决仍然开口（钉住的 2026-09-19 标签：「❌ 验证失败」/「⏹ 循环停止(round
  已达上限)」），而标题下面那行「📍 当前状态」带着同一个裁决 —— 两行说的是**一个**
  状态。「🔄 验证中」这个标题现在要求相位在验证链里：一个缓存的
  `verification_status=running` 不足以把计划放到那里；而当 `verification_in_flight`
  为假时，卡片**不再**给任何「像是在跑」的验证段：没有正在验证的验证点、没有最近
  完成的验证点、没有像在跑一轮的失败验证点。
  卡片也不再把同一件事说好几遍。独立的「🔍 verification 状态」小标题和
  「🔄 当前轮次：round N/M（status = …）」这一行都没了 —— 标题带结论，进度条带
  数字。一张卡片只给**一个**窗口（验证窗口给验证清单，执行窗口给任务清单），也只
  给**一条**进度条（验证窗口是「📊 验证进度」，执行窗口是「📋 任务执行状态」）；
  复用判断留在验证窗口里，并行验证点清单最多列 5 条，后面跟一句「… 另有 N 个」。
  清单现在有上限 —— 最近活动、最近完成的验证点、失败任务、失败验证点、跳过的任务
  各最多 3 行，理由截到 120 字、标题截到 60 字 —— 于是最差的那张卡片（196 条任务
  加一轮过期的验证）从 63 行 6387 字变成 18 行 1185 字。

- **失败或停止的计划说「❌ 失败」，没有在跑的轮次不摆任何证据
  （`backend/notifications/cards.py`）。**
  状态层把终局裁决归一之后，live 计划的形状变了，卡片对新的形状就是错的：相位是
  `failed`、验证列也是 `failed` 的计划顶着「❌ 验证失败」—— 操作者读成「验证失败」，
  而计划其实是**执行**停住了；轮次已经停了（`loop_stopped`、没有轮次在跑）的计划却摆着
  「📜 最近完成的 VP」和「❌ 失败 VP (3)」，说的都是没人在跑的那一轮。

  **相位**决定标题，裁决的细节改由「📍 当前状态」那一行承载：`phase=failed` 说红色的
  「❌ 失败」，`phase=stopped` 说橙色的「⏸ 已停止」，两者都不再被验证列改名 —— 无论
  那一列是陈旧的还是终态的。而**停了**的轮次不是**失败**的轮次，所以它说
  「⏹ 循环停止」，不说「❌ 验证失败」。

  **没有在跑**的验证轮次不摆任何证据：没有正在验证的验证点、没有最近完成的、没有失败
  的、没有跳过的、没有拆分。卡片留下的是这一轮的结论 —— 标题、进度条、♻️ 复用判断；
  卡住的计划还留下出路：停止原因和那两条命令。那段指引同时不再复述轮次（「📍 当前轮次
  round N/M 已结束」那一行）、失败验证点的标题和排队的修复任务 id（有一张 live 卡把
  150 个 id 印在一行里）—— 轮次是标题的事，验证点是轮次的事，任务清单是执行窗口的事。

  live 卡片回到预算之内：失败的那张 665 字，另一张 974 字，停止的那张 149 字，最忙的
  那张（一轮 21 个并行验证点）1317 字 / 20 行。

- **自动验证入口问的是「这一轮是不是真的在跑」，被 stop 打断的轮次记录在 stop
  边界收敛（`backend/verification_loop.py`、`backend/routes/execution.py`、
  `backend/server.py`、`backend/plan_lifecycle_service.py`）。**
  防重判据原来问的是记录而不是世界：轮次记录里的 `verification_status` 还写着
  `running`，就被当成「有一轮在跑」。而那个字符串是旧时刻的副本 —— 线程结束、修复执行器
  被杀掉之后没有人改它 —— 于是 stop 过去了，它还写着 running，而实际上没有任何东西在跑。
  同一个记录于是有了两个读者两个答案：入口说「在跑，别动」并跳过这一轮，watchdog 读线程
  说「死了」，把计划写成 failed。同一个进程里被 stop 之后又 start 的计划，最后是 failed；
  本该跑的那一轮根本没跑。

  **记录不是证据，世界才是。** 判据改成问世界。线程还活着、有 execution 在飞
  （hand-off）、被配额 park 的轮次仍然拥有这个计划，仍然拒绝第二次启动；recovered
  幽灵仍然照旧降级并续跑。一个线程已经不在、没有 in-flight、也不是 park 的旧记录降级为
  `pending` 并把这一轮跑起来，**保留轮次号与该轮已得出的结果** —— 于是续跑的这一轮接着
  自己已经做完的活往下做，不再把已经答过的验证点重问一遍。计划自己那一行不动：那一行是
  「哪一轮被打断了、它已经答出了什么」的持久真相。

  stop 边界在 stop 发生的地方收敛这条记录。停执行（`backend/routes/execution.py`）与
  取消修复（`backend/verification_loop.py` 的 `_on_repair_complete`）各自收敛被打断的
  那一轮；stop 写的 checkpoint 也保留验证侧的轮次号与 verdicts，不再把它们覆盖掉 ——
  verdicts 就是这一轮已经做完的活，丢了它，续跑就会把它们重问一遍。lifecycle 门面改问与
  状态端点、watchdog 同一个问题（`_plan_verification_in_flight`），于是 `lifecycle/stop`
  与执行侧的 stop 对同一个计划不再给出不同答案。轮次用的工具名也改走轮次记录所在的那条
  读法，于是这一轮不再拿着一个默认工具，去跑它本该跟的那一轮。

- **文件冲突图只对「还可能被调度」的任务建，已终态的任务不再把周围的任务串成一条链
  （`backend/agent.py`）。**
  微层切分回答的是一个问题：这些任务里哪几个可以同时跑？外层的依赖拓扑回答的是另一个问题，
  而它需要全量任务 —— 正是这一点让指向已完成任务的 `depends_on` 不至于悬空。可冲突图当时也
  是按全量任务建的，而已终态的任务在图里不是一个惰性节点：冲突边是无向的连线，于是一条
  已终态任务的 `files_to_modify` 声明把周围的任务**连了起来**。于是一条声明很宽的已终态
  任务就能把整个外层变成一个连通分量，而连通分量会被拆成每条任务一个的单任务微层。
  真实计划里的形状就是这样的：一条声明很宽的已完成任务把第一个外层连成了一个分量，于是每条
  repair 任务都被拆成单任务微层一条接一条地跑 —— 连那些改的文件跟谁都不相交的还是这样。
  **不会再被调度的任务不可能跟谁冲突。** 冲突图现在只对该层里可调度的任务建
  （`_build_micro_layers`），外层拓扑仍然按全量任务解析，于是规划器的两半各保留自己的答案：
  两条真共享一个文件的活跃任务照旧被串行，两条声明不同文件的任务照旧并进同一个微层，未知
  文件哨兵照旧跟什么都不冲突，目录声明照旧覆盖它命名的子树。

- **新的一轮不再因为旧一轮的日志旧而被判为 stale
  （`backend/verification_loop.py`、`backend/routes/verification.py`、
  `backend/server.py`）。**
  watchdog 原来拿「这个计划目录里最新的那个文件有多旧」当本轮的静默时长 —— 而计划
  目录是**这个计划跑过的每一轮**共用的。2026-12-30，一轮已经跑了 82 秒的验证被写成
  `verification_log_stale`，死亡序列顺手判死了八个验证点：读到的全是**上一轮**的日志，
  那是三天前的。

  **这条阶梯量的是这一轮，不是这个计划的目录。** 只有本轮开始之后写下的文件才算这一轮
  的产出；本轮还没写出任何一份时，就从本轮自己的开始时刻算（82 秒的静默，不是 63 小时
  的静默）。分诊用的「在飞的验证点」也只从本轮日志里读，于是上一轮那条没有配对的
  `vp_start` 不再被当成在飞的活，也不再被点名杀掉。轮次的起点改由一个 helper 读，启动
  宽限期这道守卫与 stale 阶梯从此不可能对「本轮从什么时候开始」各说各话；轮次活跃度
  的读者多了一个可选的下限，进度端点与卡片都不传这个下限，行为逐字节不变。

- **被判死的轮次不再起跑，它自己起的进程也跟着被收走
  （`backend/verification_loop.py`、`backend/routes/verification.py`、
  `backend/process_reaper.py`、`backend/sub_agent_registry.py`、
  `backend/verification_worker.py`）。**
  watchdog 判死一轮的时候写下一个持久的标记，死亡序列随后收走它够得着的那些东西：
  这一轮的编码工具子进程、服务端自己的 sub-agent 句柄、`/tmp` 里的孤儿。还有两样
  没收走。2026-12-30，一轮在 12:09:31 被判死，12:10:43 它的 worker 却带着那个已经
  作废的 token 又起了，跑了一轮十七分钟；而这一轮派出去的验证点是 **worker 自己
  进程**里的子进程 —— 它们的登记表在 worker 的内存里，服务端的进程表看不见，内存里
  的轮次账本也不记，于是比那十七分钟活得更久。

  **被写掉的轮次拒绝起跑。** 起跑前先问一句标记，答案是「这一轮已经结束」就以 409
  拒绝（`round_invalidated`）：计划自己的终态（watchdog 写下的那个判词）原样不动；
  而一轮没起来就什么都没量到，于是也不会替它写下任何结局。

  **这一轮被这一轮收走。** 账本的一条记录带着这一轮的 token，而 token 就是这一轮的
  身份 —— 租约、僵尸标记、执行器命令行身上带的是同一个。于是这一扫只瞄准这个 token，
  别的都不碰：别的轮次、别的计划的进程带的是别的 token（或者没有 token），而没有
  token 的记录不属于任何一轮。验证点自己起的帮手（`cp`、`rsync`）不在账本上，但它们
  是这一轮进程的**后代** —— 凭出身作保，这比逃逸扫描那句「同样的程序、同样的工作
  目录」强得多，而且是趁树还连着的时候读的。

### 临时产物回收

- **验证链路不再永远地堆临时产物（`backend/verification_tree_guard.py`、
  `backend/routes/verification.py`）。** 每一轮都会在磁盘上写下两样东西，而它们
  从不被取走：树护栏拍的快照（`<tree>/.pdt/verify/round-<n>/`），以及 worker
  写自己那份 state DB 副本的沙箱（`<temp>/pdt-verification-worker-*/`）。判定层
  读的是**账本**（`.pdt/vp_write_scope/mutations/`），不是这些快照 —— 一轮测完
  之后，它的证据对谁都没有价值；可它一直留在磁盘上，于是每一轮都在那堆上面再
  加一份完整的数据库副本。

  * 证据目录**只留最近的几轮** —— 默认两轮，由 `PDT_TREE_GUARD_KEEP_ROUNDS`
    覆盖，不能用的值回退到默认值。回收在某一轮的证据目录**第一次出现**时发生：
    正在写的那一轮、比它更新的轮次都不碰；删的时候输给别的进程不算失败。
  * worker 结束时它的沙箱被删掉 —— 轮次结束、轮次停驻、操作员叫停都放它走；
    进程压根没起来时，也不留下沙箱。
  * 新沙箱建起来之前，静止了一天的沙箱被清扫掉。里面的文件刚被写过的沙箱属于
    一个还在跑的轮次 —— 还在跑的轮次不是垃圾。

- **验证点自己的临时空间现在归框架所有
  （`backend/verification_subagent.py`、`backend/routes/verification.py`、
  `backend/verification_worker.py`）。** 验证点子代理要建自己的隔离拷贝、探针树、
  临时仓库 —— 而那些目录从来不受框架约束：名字是子代理起的，落在系统临时目录的
  **根**下，然后一直留在那里。框架里根本没有回收它们的代码，于是每跑一轮就往那个
  没人清过的目录上再加一堆。

  * 父进程在派出 worker 之前建**一个属于本轮的探针根**，经环境变量
    （`PDT_VP_SCRATCH_ROOT`）交出去。名字由 `mkdtemp` 给，所以会回退的轮号不会让
    两轮共用同一个目录。
  * 每份模板都要求子代理把隔离工作建在那个根**下面**
    （`<VP_SCRATCH_ROOT>/<vp-id>-XXXX`），并且不要在 `/tmp` 或 `/private/tmp` 的
    **根**下建目录。这个根随轮次一起删，所以它不是长期存储 —— 判定要用的东西必须
    先复制到框架指定的证据路径。
  * worker 的 handle 被释放时，这个根被删掉 —— 轮次结束、轮次停驻、操作员叫停都
    放它走；进程压根没起来时，也不留下根。
  * 新沙箱建起来之前，静止了一天的探针根被清扫掉，判据与沙箱那把一样：里面的文件
    刚被写过的根属于一个还在跑的轮次 —— 还在跑的轮次不是垃圾。

## [0.2.1] - 2026-12-02

**PDT 0.2.1 —— 状态只有一个写者，验证轮次前面有一道队列，框架有一张地图。**
本次补丁版覆盖 2026-11-30（0.2.0）到 2026-12-02 之间的 **36 个提交**，对应 PR
#230 到 #242。它不改 schema，也不改部署形态。它做的是：把计划状态的写入收敛到
一个权威，把调度队列放到纯验证轮次前面，provider 选不出来时直接拒绝，而不是
回落到子进程自己解析到的东西，并把十三阶段的框架旅程画成一张可交互的地图。

`docs/releases/v0.2.1.zh.md` 是同一件事按机制组织的版本，每个机制讲自己的问
题、做法与代价；本文件仍然是逐条变更的一页索引。

### 判定语义变更

- **被判死（写掉）的轮次不再把计划锁死在它自己的恢复之外
  （`backend/server.py`）。** 验证的 `/start` 问的是「有没有轮次在跑？」，答案
  取自轮次的句柄 —— 线程活着就是轮次在跑。可线程是杀不掉的：守护进程判死的时候，
  coding tool 把那次 kill 读成「空回复」，两秒后开始重试，线程于是还在那儿。而判死
  其实已经把计划**交回来**了（轮次的子进程被杀、计划的工作流租约被放开、轮次被
  写掉），于是此后每一次 `/start` 都被 `EXECUTOR_RUNNING` 挡掉 —— 挡它的是一个
  早已不再拥有这个计划的轮次：判死打开了恢复，残留线程又把它关上。现在判活问的是
  **这一轮**，不是那个线程：被守护进程写掉的轮次（`backend/zombie_rounds.py`）不
  再拥有这个计划，它留下的残留线程因此不再挡 start。那张写掉的标记是落在盘上的
  事实 —— 它点名这一轮、记下谁写的、为什么写，并写明这一轮不许再拿回这个计划 ——
  不是状态字符串。`backend/server.py` 还留着最近的状态事件（有界，由总线以订阅者
  的身份喂进来），`backend/routes/debug.py` 把它们暴露出来，于是「终态恰好发布了
  一次」成了总线答得上、端到端测试问得出的问题。

- **`_ran_the_declared_entry` 命令豁免（`88d898f9`）。** 命令类验证点只问
  一件事 —— 这条命令退出码是不是 0 —— 而裁决记录着同一条命令与框架读到的退出
  码，就已经回答了它。输出里的文件名是这次运行的日志，不是这道题的主语，于是
  `verdict_subject_mismatch` 不再拿它们做比对（`backend/verification_evidence.py`）。
  在此之前，一条声明入口刚退出 0 的命令类验证点，会因为「回答的是别的问题」被
  改判 FAILED —— 一次由框架自己的记账产生的假红。这条豁免随一个不相干的 PR
  合入，此前没有留下任何记录；这一条就是那次补记。

- **provider 选择失败即拒绝（`backend/coding_tool.py`、
  `backend/verification_agent.py`）。** 一次既没有选中 provider、也没有钉住
  端点的派发，过去会被交给子进程，由子进程从自己的
  `~/.claude/settings.json` 里解析端点 —— 本机跑的是 CC Switch 代理。父进程
  带来的模型属于一家 provider，子进程真正应答的端点却属于另一家，于是一轮验证
  可能由一个谁也没要求的模型来裁决。现在改为拒绝：既没有 provider 也没有
  `base_url` 是错误，不是回落。持有 scene 的调用方 ——
  `backend/verification_agent.py`、`backend/pipeline.py`、
  `backend/verification/orchestrator.py` —— 把 scene 报上来，由该 scene 的
  provider 链决定端点；只持有 settings 模板、没有 provider 链的调用方，则拿到
  合成出来的 `--settings` 文件，而不是子进程自己的那一份配置。

- **收尾续跑的两个缺陷修复（`backend/verification_loop.py`、
  `backend/postprocess/orchestrator.py`）。** ①续跑时，上一次失败终态报告里
  记为 `WAITING` 的条目（它只表示「上一轮没走到这一条」）曾被当成「人在等回答
  的等待项」永久跳过；报告不再提供 waiting 状态，真正的人工等待由 progress
  文件记录（该文件在两者都发声处优先）。②`_settle_postprocess_phase` 改以本轮
  运行自己的结果为准：本轮挂起（`terminal_status: None`）时什么都不写，不再因
  读到磁盘上旧的失败报告，把只是挂起的计划 park 成 `postprocess_failed`。

- **基准对齐挪到验证收口（`backend/verification_loop.py`、
  `backend/postprocess/executor.py`、`backend/postprocess/orchestrator.py`）。**
  一轮验证通过之后、进入收尾阶段之前，计划要再问一次：分支还跟上游对齐吗？
  落后就在这里把上游合进来 —— 合完树就变了，刚才那轮通过的结论是关于合之前
  那棵树的，对将被交付的树什么也没说，所以那一轮的结论不作数、不能把计划送进
  收尾阶段：闸门改为起下一轮重新验证（round+1，理由 `base_drift_reverify`）。
  这一轮占计划正常的轮次预算；预算用完就按现有语义结束（终态 `failed`，停止
  原因看得出是基准对齐导致的）。冲突走既有的阻塞轮那条路 —— 冲突变成一条
  修复任务、轮次被阻塞、执行器修完再验证一轮。工作树不干净或核验失败收不了
  口：验证以 failed 终止（`base_drift_dirty_tree` / `base_drift_failed`）。
  检查被禁用或核验不了时，记一条 WARNING 放行。收尾阶段也不再执行
  `git merge origin/main`：那一条改为只读核验（`git fetch origin` 加
  `git merge-base --is-ancestor origin/main HEAD`），已对齐判 PASS，落后判
  FAIL，并拦住后面的 squash / commit / push / PR —— 一项都不许跑。

- **计划的路由行只有一个写者，而快照在读之前先拒绝
  （`backend/state_machine/repositories/routing_repository.py`）。**
  `plan_routing` 行的每一个写者 —— 修复车道、spawner、调度引擎、阶段规则 ——
  现在都走 `state_authority.apply(...)`（`backend/state_authority.py`），
  代次守卫与阶段迁移规则就住在那里；路由仓储自己的写方法是那个权威的薄调用方
  （`backend/state_machine/repositories/routing_repository.py`），
  于是迟到的写入只有一个地方能拒绝它。计划状态快照
  （`backend/plan_status.py`）**先**判目录里的产物，**再**读行：
  同时放着两条分支产物的目录被以 `409 artifact_conflict` 拒绝，
  而不是被回答成 `PlanDataMissing` —— 这条计划真正问的是
  「这条 plan 走哪条分支」，不是「它现在什么阶段」。
  持有裁决规则的那一侧是唯一的调用方（`backend/routes/plans.py`）：
  共存按「任务优先」解决，并且把这个裁决随取快照的要求一起说出来；
  装配点本身仍然拒绝 —— 装配不替人裁决。

- **执行与验证状态机只有一条写路径、一份快照，判活只认进程事实
  （`backend/state_authority.py`、`backend/plan_state.py`、
  `backend/plan_status.py`、`backend/executor_facts.py`、
  `backend/executor_runtime.py`）。** 计划的相位过去由好几条车道各写各的，每条
  车道都带着自己的一份「什么算合法迁移」；读回去时又有好几个读侧，各自拿手头
  看到的东西拼一份状态出来。「现在有没有人在干这条计划？」这个问题，一处从路由行
  答、一处从进程表答、还有一处从线程句柄答，于是同一时刻两个答案可以不一样。
  现在写路径只有一道门 —— `state_authority.apply(...)` —— 读路径只有一份快照：
  执行与验证的状态机住在 `backend/plan_state.py`，关于执行者自身进程的事实住在
  `backend/executor_facts.py` 与 `backend/executor_runtime.py`，读侧用路由行加
  这些进程事实拼出自己的答案。被停止的计划在停止尚未走完时仍然占着槽位 ——
  `stop_state` 就是那一个答案，停止开始时写下、停止结束时清掉 —— 验证的入场门禁
  也只问一个名字，`_verification_branch_ready`，而不是同一个问题的两个名字
  （`_verification_branch and _review_ready` 对 `_review_ready`），于是准入链与
  路由 CAS 再也不会对「哪些相位可以起验证轮次」给出不同的答案。

- **审核完备的纯验证计划不再当场起验证轮次，而是先在调度队列里排队
  （`backend/plan_state.py`、`backend/routes/phases.py`、
  `backend/routes/verification.py`、`backend/plan_lifecycle_service.py`）。**
  验证计划书的审核过去以「当场开始一轮验证」结束：计划离开审核相位就立刻起了
  轮次，于是调度器的容量规则（一条计划占的槽位、整支机队同时能跑几条计划）是在
  轮次已经跑起来之后才被决定的。现在审核的终点是 `queued`：转移表多了一条
  `verification_plan_review → queued` 的边，完成审核的路由把纯验证计划推进
  `queued`，由调度器在有空槽位时准入并在那时起轮次。准入按分支派发 —— 走开发
  分支的计划逐字不变 —— 验证轮次的源相位集合对验证分支也纳入了 `queued`。
  队列调的是 `backend/plan_lifecycle_service.py` 里那个显式的 `start_verification`
  入口，它不依赖暂停检查点的分派。

### 新增

- **框架地图：十三个阶段、一个视图，以及代码给出的事实
  （`scripts/generate_framework_map.py`、`docs/framework-map/`、
  `docs/map.md`）。** 计划的生命周期此前散在散文与转移表里，两边会漂：一条计划
  实际走过的阶段图，只存在于正在排查它的那个人脑子里。现在这张图是生成出来的
  产物。`scripts/generate_framework_map.py` 用 `ast` 从 `backend/plan_state.py`
  等真源里读出相位词表与转移表 —— 读的是真源，不是抄一份手抄的清单 —— 再写出
  `docs/framework-map/graph.json`；取不到、或形状不认识的常量被跳过并打印原因，
  不猜值。`--check` 重新生成到内存里再与已提交的文件比对，于是「地图过期了」
  变成一处差异和一个退出码。各阶段的中文一行语义人工维护在
  `docs/framework-map/annotations.json`，生成器按 id 合并，缺项留空。
  `backend/tests/static_gates/test_framework_map_is_fresh.py` 跑 `--check` 并钉住
  图的形状（13 个阶段、37 个相位、35 条阶段边、9 条工作流），把「地图漂了」变成
  一次测试失败而不是一句提醒。页面本身（`docs/framework-map/index.html`）是一个
  自成一页的静态页面：暗色星图，十三个阶段排成一条从**开始**到**终态**的 Z 字
  旅程；只有一个视图，自动流转画成实线，操作者手动做的流转画成默认隐藏、等你
  开口要才出现的虚线；点一个阶段就在它旁边展开详情卡，写着这个阶段走的相位、
  代码给出的阶段事实、属于它的工作流与它占的并发行。前端依赖（cytoscape
  3.35.0、cytoscape-fcose 2.2.0 及其外置依赖）固化进仓库，确切版本、来源 URL 与
  sha256 记在 `docs/framework-map/vendor/README.md` —— 运行时不取 CDN。
  `docs/map.md` 用 iframe 把它嵌进站点，`mkdocs.yml` 的 nav 里也有它。

- **地图把收尾门控画成显式覆盖，而不是转移表的一行
  （`scripts/generate_framework_map.py`、`docs/map.zh.md`）。** 转移表故意不给
  `verification_passed` 出边 —— 那是安全边界，不是疏漏 —— 而生产路径确实会把
  计划从验证通过推进到收尾阶段，靠的是收尾门控的一次显式覆盖。地图此前没画这一
  步，于是画出来的旅程恰好在代码最明确的地方断了：读者看到验证与终态，中间
  什么都没有。现在这条边补上了，而且照它本来的样子画：收尾门控的显式覆盖，与
  `queue → verification` 同类，不是转移表的一行。

- **文档站、地图与仓库双向互链（`README.md`、`docs/index.md`、
  `docs/map.md`、`docs/framework-map/index.html`）。** 框架地图此前从站点能
  进去、站点从仓库也能进去，但地图本身哪儿也不指：读者在新标签页里打开它之后
  回不去解释它的那一页，从仓库进来的读者则要猜地图是否存在。现在这三者互链：仓库
  的 README 与站点首页指向地图，地图指回嵌入它的那一页。

### 变更

- **冲突解析 agent 不再接收 stdlib logger
  （`backend/postprocess/conflict_resolve.py`）。** 收尾阶段的合流冲突解析 agent
  一启动就崩：`create_coding_tool` 按事件日志接口调用
  `logger.info(event, msg, data=...)`，而 stdlib 的 `logging.Logger._log()` 不接受
  `data=` 这个关键字 —— 异常在子进程里抛出，agent 还没做任何事就死了
  （生产路径实测）。工厂不再传 logger，与其他调用方
  （`backend/routes/phases.py` 就在其中）保持一致；新增的回归测试钉住这个约定。

- **执行期子 agent 不得自行运行整仓 CI
  （`backend/config_registry.py`、`backend/configs/coding.yaml`）。** 执行者的
  提示词对整仓测试这件事什么都没划线：曾有一个任务子 agent 自己跑了
  `pytest tests/`、`tests/ci` 元测试与一次 band/分片全量跑，那条任务跑的时间远超
  它自己那条测试命令所需，整条计划的队列都堵在它后面 —— 而整仓门禁属于计划级的
  `full_ci` 验证点，它在每条任务都结束之后才跑一次。现在这条提示词说的是与从前
  相反的话：范围是本任务的 `test_command` 与它碰到的测试文件；整仓测试、CI 入口
  与 `tests/ci` 元测试属于计划级门禁。确实需要更大范围的子 agent 停下来并报
  `DONE_WITH_CONCERNS`，而不是自己跑，由编排器决定。规划者的提示词刻意不带这条
  规则：规划者不是那个会去跑门禁的角色。

### 移除

- **token 收敛验收账本退役
  （`docs/development/token-convergence-acceptance.md`、
  `backend/tests/static_gates/test_token_convergence_acceptance_doc.py`）。**
  token 收敛的六条验收条件原先还配着一份内部验收账本：一份记录着操作者复核项
  仍待本机复跑的文档，以及一个要求这份文档存在的静态门禁。那份账本是某次未完成
  复跑的快照，却被一个读起来像「已经审完」的门禁养着 —— 0.2.0 的发布说明里本
  来就写着它不是发布内容。这里把它连同那份门禁一起删掉，中英文两份都删。扫描
  一致性的判据随之改口径：提交扫描与树扫描现在比对的是待提交这一次提交写下的
  那棵树（`git write-tree`），而不是 `HEAD` —— 于是删除类的提交不再必然让两边
  对不上：`HEAD` 是上一个提交，一次暂存的删除恰恰是那种「因为你有未提交的改动而
  失败」的情形。

## [0.2.0] - 2026-11-30

**PDT 0.2 —— 可审计的一轮验证，与一等公民的收尾阶段。** 这个版本把验证轮
变成一本可以审计的账：收口时按本轮自己的最终结论重判被延后的门禁；答不上来
的门禁如实说「答不上来」，不再借用上一轮的 junit；输出不合约的判决不再被当成
代码缺陷。收尾阶段有了自己的生命周期——收尾中 / 收尾失败 / 收尾成功——在调度
面板与通知卡片上都看得见；收尾失败的计划还有一个有上限、由人触发的续跑入口。
调度页新增了收尾分区，并有了自己的地址（`#/scheduler`）。安全侧，钥匙串读取
搬离了处理请求的进程：启动器在启动时解析一次通知密钥，然后 `exec` 出服务端；
一个可选的签名读取器把每个条目的访问名单收窄成你自己构建的二进制。CI 门禁
同步生长：判定面统一入口、每个 PR 最多五个提交、判定变更必须带变更日志条目、
判红时点名失败的 lane。完整版见 docs/releases/v0.2.0.zh.md。

### 新增

- **预生成的验证计划书与任务列表共存，并按写好的内容被消费。** 同时携带
  `verification_plan.json` 与 `tasks.json` 的计划目录过去会丢掉其中一份；
  现在 `backend/plan_artifacts.py` 同时保存两份产物、计划路由同时提供两份，
  验证轮直接消费预生成的计划书，不再自行生成。

- **调度面板有了自己的「收尾」分区。** 正在收尾的计划不占槽位、不等容量，所以它既不
  在队列里也不在运行列表里，操作者根本看不到有计划走到了收尾阶段。调度器快照文档的
  `finishing_plans` 字段（`backend/routes/scheduler.py`）把这些计划点出来 —— 它们处在
  哪个阶段（收尾中 / 收尾失败），以及它们在等哪些问题，那些问题带着等待表格同样的
  延长 / 终止 / 回答三个操作；它和队列来自同一次读，面板不为它发第二次请求。面板把
  它画在 `frontend/index.html` 与 `frontend/app.js` 里。

- **调度视图有了自己的地址。** 点开面板会把 `#/scheduler` 写进 URL
  （`frontend/app.js`），于是刷新之后回到面板，而不是把面板弄丢；hash 变成别的值
  就回到计划列表。

- **`backend.secret_launcher`：读一次钥匙串，然后变成服务端。** 它解析每个通知 secret、
  把值写进匿名管道、在环境变量里指明描述符，最后 `exec` 出 `backend.server` ——
  PID 不变，所以 supervisor 对这条服务的观察不会变。服务端随后读的是自己继承来的
  描述符，因此 `credentials.read_secret` 报 `"inherited_fd"`，钥匙串那一条分支已经
  不存在了。开关关着的部署不受影响，仍然用 `python -m backend.server` 起。见
  [钥匙串迁移](docs/operations/keychain-migration.md)。

- **`tools/pdt-secret-reader/`：一个你自己签名的读取器，以及信任它的那次改写。**
  `security` 建的条目，访问控制名单里写的是 `/usr/bin/security` —— 一个机器上任何进程
  都能执行的 Apple 签名二进制；于是这份默认名单把 secret 交给了任何能跑一条命令的
  东西，而且是无提示的。`setup.sh build` 签发一张自签名证书和一个签名读取器，
  `adopt --widen` 把读取器加进每个条目的名单、同时保留已经信任的那些，
  `adopt --narrow` 再把名单改写成只有读取器一个。设了 `PDT_SECRET_READER_PATH` 时读取
  经由它进行，argv 与 `security` 完全相同，所以读取本身没有任何别的变化。流程、退出
  码，以及它**防不住**什么，都在它的 README 里。

### 变更

- **`secrets verify` 现在问的是机器，不是进程。** 这条命令直接读钥匙串，因为那才是
  操作者能据以行动的问题：不经启动器起的服务端会把一切都报成 `missing`，什么也解释
  不了。它照旧打印 `source=keychain`，但这个标签现在的意思是「这台机器的钥匙串里有」，
  而不是「服务端能解析出来」。

- **飞书卡片只在「一轮运行真正结束」之后才发新消息。** 修复轮对执行器的内部重新
  拉起沿用原卡片（旧判据只看 `started_at` 变了就旋转，于是一个正常运行的计划
  一天里因两次修复轮多弹两张卡）；重启搁浅扫描只覆盖最近 24 小时内被状态机写过
  的计划（`PDT_STRANDED_CARD_MAX_AGE_HOURS`，`0` 关闭）；历史计划的卡片自愈
  （旧消息已被删除）不再发新卡，只清掉失效的消息 id。

- **状态读侧自己裁决共存，不再降级。** 一个 plan 目录里同时躺着任务清单与计划书，
  是一条合法的 plan —— 任务清单是主人，计划书是附加产物 —— 所以描述它的读侧现在
  如实说出来。装配点（`backend/plan_status.py`）仍然拒绝它无法裁决的目录；带规则的
  读侧按同一条规则再问一次，而且都从同一扇门进
  （`plan_status.build_plan_status_for_reader`），于是没有任何两个出口能对同一条
  plan 给出两个答案。改之前，`GET /api/plan/{id}/state`、
  `GET /api/verification/{id}/status` 与 `GET /api/execution/{id}/status` 会把这样的
  plan 降级成空快照（没有相位、没有版本），而 `GET /api/plan/{id}/status` 却答得
  出来。涉及路线：`backend/routes/plans.py`、`backend/routes/phases.py`、
  `backend/routes/verification.py`、`backend/routes/execution.py`。

### 判定语义变更

- **静态门禁的冻结基线随已批准的设计前移。** 状态权威这一轮改动既改了 schema 长什么样，
  也改了写路径怎么做，于是
  `backend/tests/static_gates/test_verification_mode_scope_gates.py` 里的三处冻结基线，
  以及
  `backend/tests/static_gates/test_sqlite_schema_tables_exactly_four_plus_version.py`
  里的那份期望表集合，都被重新钉到本分支的批准态：schema 的 DDL 哈希、
  `backend/verification_loop.py` 的逐字节哈希、
  `backend/state_machine/db/schema.py` 的逐字节哈希，以及期望的 `sqlite_master` 表集合 ——
  后者恰好多出一个名字 `state_audit`，那是权威写在它自己那张表旁边的只追加审计表。
  DDL 哈希背后的增量就是这张表，加上加到 `plan_routing` 上的执行器身份列。
  **前移冻结不是放松门禁**：被比较的范围、被断言的集合、每一处逐字节比对的强度都没变，
  所以这些文件下一次未获批准的编辑照样把门禁打红。

*判定语义发生了变化。小节名在两种语言里保持一致，是刻意的：CI 门禁在两份变更
日志里读的是同一个字符串，而只存在于其中一份的小节，有一半读者看不到。*

- **状态快照的四个验证字段只有一个来源，而镜像列不是那个来源。**
  `GET /api/plan/{id}/status` 回答 `verification_status` /
  `verification_round` / `verification_max_rounds` / `verification_stop_reason`，
  而卡片头是这四个字段的纯函数。它们曾经有**两个**来源：权威表
  `plan_verification`，以及镜像列 `plan_routing.verification` —— 读路径过去会
  和解两者：一个「终态」的镜像判决压过陈旧的 `plan_verification` 值，并为此发
  一条限流告警。

  和解层没了，因为镜像列不再承载判决。它剩下的唯一写者是
  `backend/state_machine/repositories/routing_repository.py` 里的
  `RoutingRepository.write_verification_baseline`，它往这一列里冻结被审过的基线
  —— 以及基线所冻结自的那份文档的哈希。一个只装冻结基线的列回答不了「这条
  计划的判决是什么」，所以它没有可被和解的对象；而让它压过权威行，发布的就是
  一个没有任何写路径支持的判决。这一列本身**没有被删**：基线就住在那里，而且
  只住在那里。和解层与它的限流表已从 `backend/plan_status.py` 和
  `backend/routes/plans.py` 里删除；四个字段如今只来自 `plan_verification` 那一行。

  停止动作也不再把状态字符串写进委派轮次的句柄记录。`backend/routes/verification.py`
  带回 2026-11-13 的「process facts first」条件：只有背后没有进程的记录（legacy
  轮次的记录）才接收 `verification_status` / `stop_reason` / `updated_at`。
  持久的 `plan_verification` 写入不变。

  **本次合并的已知遗留。每一项都是只在一侧存活下来的 hunk；这里逐条点名，
  没有任何一项被当成已解决。下面把两种状态分开写，因为在本分支上它们分开了：
  *元素* —— 落败那一侧带过来、而这棵树至今没有的那个元素 —— 每一条都仍是
  未恢复的；挨着它的*门禁*则可能因为本分支的合同在合并中胜出而转绿、或者
  冻结基线被前移。那边的门禁转绿并不等于元素回来了。**

  - *本分支侧 ——* `backend/verification_loop.py:2212`
    （`_update_plan_state_to_terminal`）不在合并后的树里。它把轮次的终态判决
    写在状态权威之外的 `plan_routing.verification` 上。**不恢复**：恢复它等于
    在 `state_authority.apply` / `bootstrap_plan` 之外写 `plan_routing.verification`，
    这与单写路径门禁
    （`backend/tests/static_gates/test_authority_write_path_is_single.py`）以及
    「未声明的写入必须判失败、不得放宽」的守卫互斥，并且会把
    `backend/tests/static_gates/test_verification_mirror_write_removed.py` 打红
    —— 那道门禁钉的正是这台机器的消失。**元素仍未恢复**：这个函数在本树上
    不存在 —— 本分支侧的镜像用例拿到的仍是
    `AttributeError: module 'verification_loop' has no attribute '_update_plan_state_to_terminal'`
    —— 而钉住它消失的那道门禁
    `backend/tests/static_gates/test_verification_mirror_write_removed.py`
    今天是绿的，恰恰是因为机器没了。
    另一侧的语义落在轮次收尾那次对权威 `plan_verification` 行的写入上：
    `backend/verification_loop.py` 里的 `_persist_verification_terminal`
    把这个判决交给
    `backend/state_machine/repositories/verification_repository.py:619`
    （`complete_round`）—— 轮次终态就是在那里记到那一行上的，而那个文件的
    字节被下面的 pin 表逐字节冻结
    （`backend/tests/static_gates/test_verification_mode_scope_gates.py`），
    所以这个锚点不会因为循环被改写而漂移。
  - *本分支侧 ——* `backend/state_machine/repositories/verification_repository.py` 里的
    `_mirror_verification_to_routing` 同样不在合并后的树里：同一台镜像写机器，
    往下沉了一层，落在仓储自己身上。**不恢复**，理由同上。**元素仍未恢复**：
    这个名字在整棵树里没有定义，唯一提及是
    `backend/tests/unit/test_single_write_path.py:79` 的一处注释，该文件被冻结的
    字节也正是没有它的那些（见下面冻结基线那一条）。这一列剩下的唯一写者是
    `RoutingRepository.write_verification_baseline`
    （`backend/state_machine/repositories/routing_repository.py:862`），而它发出的
    那次写走的是权威路径（`backend/state_machine/repositories/routing_repository.py:909`）。
  - *上游侧 ——* `backend/state_machine/repositories/routing_repository.py` 里直写的
    `INSERT` / `UPDATE plan_routing ... verification` SQL 片段不在合并后的树里。
    **不恢复**：本分支上每一次 `plan_routing` 写都走状态权威，所以仓储内部的一句
    直写 SQL 正是单写路径门禁要禁的东西。**元素仍未恢复**：那个文件今天没有一句
    手写的路由 SQL。它的语义由权威路径承接 ——
    `backend/state_machine/repositories/routing_repository.py:862` 与 `:909`。
  - *上游侧 ——* `backend/routes/verification.py` 里 2026-11-04 那十行理由（解释
    相位重置为什么不能清 `verification` 列）没有以原文形态进树。**不逐字恢复**：
    合并后的注记（`backend/routes/verification.py:578-582`）陈述的是同一条规则
    —— 这一列装的是冻结基线，而相位重置并不作废它 —— 但想找上游那句话的读者
    找不到它。**元素仍未恢复**：树里没有上游那句原文，只有陈述同一条规则的
    合并后注记。
  - *base 侧 ——* `backend/tests/static_gates/test_plan_routing_verification_is_not_a_source.py`
    里的 `test_only_baseline_writer_touches_the_column` 在全树里扫描
    `plan_routing.verification` 的写者，并断言恰好有一个。base 的期望（仓储内部
    一句直写的 `UPDATE plan_routing`）与本分支的单写路径门禁互斥 —— 没有实现能
    同时满足两者。**不恢复**：那份期望不在本树上，
    `backend/state_machine/repositories/routing_repository.py` 里至今没有一句手写的
    该列 SQL。它的语义由权威路径承接 ——
    `backend/state_machine/repositories/routing_repository.py:862`（写者）与
    `:909`（它发出的那次写）。**挨着它的门禁已转绿，但这不等于元素回来**：扫描器
    现在把权威载荷 `{"plan_routing": {"verification": …}}` 也算作它写的那一次，
    于是 base 那句「恰好一个写者」的断言按权威的口径成立 ——
    `backend/tests/static_gates/test_plan_routing_verification_is_not_a_source.py`
    里的那条用例在本树上通过，而它原先失败在「扫描器一个写者都没找到……『没有
    违规』在这里什么也不说明」这句上。
  - *base 侧 ——* base 新增的若干测试文件直接写 `plan_routing` 行，与本分支
    「测试树里也只有权威 harness 能写」的规则冲突
    （`backend/tests/static_gates/test_authority_write_path_is_single.py`）。
    **不恢复**：base 那种手写路由行的写法不在本树上 —— 合并带进了 19 个上游测试
    模块，它们各自用 `INSERT INTO plan_routing (...)` 写自己的行，这些写点改为
    走 harness（`authority_harness.insert_plan_routing_row`，
    `backend/tests/fixtures/authority_harness.py:357`），所以 base 的直写写法
    没有被带回来。**挨着它的门禁已转绿，但这不等于元素回来**：
    `test_the_write_path_is_single` 断言测试树里恰好只有一个权威行的写者，
    扫描器报出的也只有 harness（`backend/tests/fixtures/authority_harness.py`）——
    而守住这一点的那道门禁
    `backend/tests/static_gates/test_authority_write_path_is_single.py`
    在本树上是绿的。
  - *本分支 ——* `backend/tests/unit/test_single_write_verification_repo.py` 里的
    五条用例当时是照着镜像机器写的，而且当时是红的：轮次重置与陈旧终态修复各要一次
    经权威写出的镜像写，另一个要一次恰好写一次的镜像写，还有一个要循环自己那台镜像
    写机器，最后一个要重放时不该被动的镜像写。**不恢复**：镜像语义取的是上游那一侧，
    这五条要找的那台镜像写机器已经没了 —— 让它们按写下来的样子转绿，就等于恢复上面
    头两条点名的那个元素。**元素仍未恢复**：那台机器今天仍然不在这棵树里 ——
    存活下来的契约把这份缺席钉在
    `backend/tests/unit/test_single_write_verification_repo.py:255`，把机器整个钉死
    的全树门禁在
    `backend/tests/static_gates/test_verification_mirror_write_removed.py:17`。
    这五条此后已按存活下来的契约改写（`bc1e786`），它们要找的语义如今落在存活的
    那几条用例上 ——
    `test_the_round_reset_writes_only_the_authoritative_row`
    （`backend/tests/unit/test_single_write_verification_repo.py:142`）、
    `test_the_repair_writes_only_the_authoritative_row`（`:174`）、
    `test_the_verification_loop_holds_no_mirror_writer`（`:255`）、
    `test_the_baseline_write_is_the_only_writer_and_it_goes_through_the_authority`
    （`:284`）与 `test_a_replayed_reset_writes_no_routing_row`（`:425`）——
    它们如今落脚的 `backend/tests/unit/test_single_write_verification_repo.py`
    今天是绿的 —— 那是被改写的用例，不是被恢复的镜像机器。
    `backend/tests/unit/test_single_write_routes.py` 里的五条同类用例 ——
    `test_the_reset_goes_through_the_authority`、
    `test_the_reset_carries_the_phase_and_version_it_read`、
    `test_a_reset_that_cannot_be_applied_does_not_happen`、
    `test_route_roll_uses_apply` 与 `test_a_refused_phase_roll_is_logged` ——
    过去都经由同一个共享辅助函数，那里有一次
    `RoutingRepository.write_plan_state(..., verification=...)` 调用 —— 而那个参数
    上游已经从签名里删掉了 —— 于是五条全都报
    `TypeError: ... got an unexpected keyword argument 'verification'`。那个辅助
    函数此后已按存活下来的契约改写（计划改由 harness 建立 ——
    `backend/tests/fixtures/authority_harness.py:639` —— 镜像列根本不再被写），
    该文件 `backend/tests/unit/test_single_write_routes.py` 今天是绿的 ——
    那是被改写的用例，不是被恢复的镜像机器。
  - *这次合并还留下了两条没跟着走的冻结基线。*
    `backend/tests/static_gates/test_verification_mode_scope_gates.py` 在两张表里
    分别钉住 `backend/state_machine/repositories/verification_repository.py` 的字节 ——
    `FROZEN_WRITE_PATH_SURFACE_SHA256` 与
    `FROZEN_VERIFICATION_REPOSITORY_SURFACE_SHA256`。**元素仍未恢复**：那个文件的
    内容本身就是上面那条已知遗留 —— 本分支侧的镜像写机器没有进合并树 ——
    而如今被钉住的字节正是没有它的那些。
    **冻结基线已前移，但这不等于元素回来**：两处 pin 现在钉住的是该文件当前的
    sha256（`c8acd284f0ee46ca0c9cb868a982f23e37bcd428b422f77bf555eb8e98235624`；
    本次合并落地时本分支批准态的值是
    `1ab0496a2b62d113bbf746cf092ce17831dbe88ccfcfeeae93f935b93ffb40ca`），位置在
    `backend/tests/static_gates/test_verification_mode_scope_gates.py:3709`
    —— `FROZEN_WRITE_PATH_SURFACE_SHA256` 表里
    `backend/state_machine/repositories/verification_repository.py` 那一项 ——
    以及
    `backend/tests/static_gates/test_verification_mode_scope_gates.py:3818`
    —— `FROZEN_VERIFICATION_REPOSITORY_SURFACE_SHA256` 表里同一文件那一项 ——
    于是 `test_write_path_surface_is_frozen` 与
    `test_verification_repository_surface_is_frozen` 今天是绿的 ——
    守住这两处 pin 的门禁
    `backend/tests/static_gates/test_verification_mode_scope_gates.py`
    每次改动都会跑。
    前移一条冻结不是把一条遗留说成已解决：被钉住的字节里依然没有那台镜像写机器。

- **卡片的标题改按收尾生命周期走，收完的计划不再说「验证通过」。**
  `backend/notifications/cards.py` 按收尾生命周期的顺序判定标题：收尾中（`post_processing`）
  的计划说「🧹 收尾中 · <plan_id>」（旧标题前面挂着「✅ 验证通过 · 」），停在收尾失败
  （`postprocess_failed`）的计划仍然说「⚠️ 收尾失败（待决定是否续跑）· <plan_id>」，
  被收尾阶段关掉的计划说
  「✅ 收尾成功 · <plan_id>」，从没进过收尾阶段的计划仍然是「✅ 已完成 · <plan_id>」。
  **判定确实变了**：「✅ 验证通过」现在只属于既没进过收尾阶段、也还没完成的计划 ——
  相位是 `completed` 的计划说自己是怎么完的，不说自己被验成了什么。这正是操作者要
  的：走到「收尾中」的计划要么「收尾失败」要么「收尾成功」，回不到「验证通过」。
  「这个计划跑过收尾阶段」这个事实**在快照里**（`plan_status.PlanStatus.post_processing_seen`，
  由 `backend/routes/plans.py` 从路由行的相位账本读出）—— 因为通知器给一个已完成的
  计划造卡片时手上没有计划摘要，只靠摘要的这个事实恰好在最需要它的那些卡片上缺席。
  **验证裁决没有被改动**：验证该报什么还报什么；改的只是卡片的标题。

- **飞书卡片不再漏掉「收尾失败」，被节流挡住的更新也不再凭空消失。**
  `backend/notifications/feishu_notifier.py` 把 `postprocess_failed` 收进终态相位集合
  （`backend/routes/plans.py` 同样收，两处相等由既有测试钉住）：收尾失败现在会旋转
  卡片并发出一张新卡，旋转同时就是一次 bypass，所以这张「收尾失败」的卡**立刻**推出，
  不再被 min_interval（60 s）挡在窗口里。2026-11-29 23:25 的一次收尾失败就是这样被吃
  掉的：相位事件 7 秒后到达，被节流跳过，而当时的跳过分支没有写任何 pending 状态，
  那一版卡片永远补不回来。同一处改动把跳过分支从「丢弃」改成「延后」：被挡住的更新
  连同相位记在计划的卡片状态上，worker 的每个 tick 都会在窗口到期后补推一次，不需要
  任何新事件。**判定确实变了**：终态相位集合多了一个相位，收尾失败的卡片从此会出现在
  聊天里。计划列表不受影响 —— 停在 `postprocess_failed` 的计划必然带验证行，由工作流
  终态相位判定，它仍在列表里。**验证裁决没有被改动**：验证该报什么还报什么。

- **一次合并被整体回滚。** 把代码执行后端接入主线的合并由一条回滚提交整体
  撤销；它触及的判定模块（如 `backend/verification_ci_runner.py`）恢复为
  合并前版本。

- **轮次收口的门禁重算，以本轮自己的最终结论为准。**
  `backend/verification_executor.py` 在收口时经 `backend/verification_agent.py`
  接收本轮执行信封，先读本轮账本、再退回跨轮裁决表——上一轮遗留的旧 `BLOCKED`
  不再把被延后的全量门禁挡在派发之外；两本账都没有终态成功时，逐字保留原行为。

- **被延后的全量门禁，在阻塞者翻绿后于轮次收口时真正补跑。**
  `backend/verification_executor.py` 在收口重算之前先按本轮账本把被延后的
  层找回来——执行器重建 / 续跑之后进程内的表已经忘了它，账本还记得；执行器
  读不到阻塞者结论时保留账本里的原理由。没被问过的门禁不再被报成跳过。

- **答不上来的门禁，不再拿上一轮的 junit 当证据。**
  `backend/verification_ci_runner.py` 按报告自身的时间戳判定新鲜度：本轮没产出
  junit 时，门禁判 INCONCLUSIVE，而不是把上一轮遗留的报告当作本轮证据；清理旧
  报告在前，清理失败会被记录而不是被吞掉。`backend/verification_plan_delta.py`
  认得出命令里引用的脚本名（含中文标点与绝对路径），只把命令改指到另一个脚本
  的改动不再被读成「没有变化」。**没有任何裁决被改动**：真正通过的门禁仍然通过，
  真正失败的门禁仍然失败。

- **被暂停的计划，只有它的进程真的停下才算停。** 修复轮里的暂停在停止动作之后读取
  该计划的进程台账（`backend/verification_loop.py`），只要计划还有任何一部分活着就报
  `pause_kill_incomplete`，而不是拿执行器的退出当作「已经停下」的证据 —— 计划绝不会
  在还有东西在跑的时候说「已停止」。**没有任何裁决被改动**：一轮对验证点报告什么
  结论还是什么结论。

- **整仓 CI 判红时点名失败的那条 lane。** `scripts/ci_gha.sh` 在发出 FAILED 之前把该
  run 的失败 job 打印出来（job 列表本来就在手上），于是一次判红带着可定位的证据，
  而不只是一个退出码。**没有任何裁决被改动**：门禁的通过/失败判定不变。

- **终态失败只宣布一次自己的复盘。** 执行或验证落到终态失败时，
  `backend/verification_loop.py` 在终态相位写入之后宣布一次失败复盘 —— 同 plan
  同轮只一次，通告失败不抛出。它创建的决策不设期限，也不会被超时窗口结算。
  **没有任何裁决被改动**：该轮报什么状态还是报什么状态。

- **一轮只按自己的台账认领它声明的服务。** `backend/verification_agent.py` 把本轮
  的 plan 目录与服务台账交给声明式服务回收，于是上一轮留下的监听者会被认成它本来
  就是的那个服务，而不是把整轮打成环境阻塞。**没有任何裁决被改动**：真正外来的
  服务仍会被拒绝。

- **调度卡片能把「收尾」和「验证在跑」分开了。** 收尾阶段在跑的那段时间，卡片以前
  一直显示「验证中」；收尾失败停下来的计划则**彻底不再推送** —— 卡片冻结在失败前的
  那一版，也没人知道这条计划正在等人决定。现在两个相位各有自己的标签与标题
  （「收尾中」/「收尾失败（待决定是否续跑）」），且两次相位转换各发一条状态事件，
  卡片在转换发生时就会刷新。**没有任何裁决被改动**：验证该报什么还报什么，收尾期间
  `verification_status` 仍是 `running`，计划照旧占着调度位。

- **`scripts/ci_judgment_surface.sh` 是判定面三项一致性检查的唯一入口，
  `.github/workflows/ci.yml` 把它接成一道门禁。** 判定面由三件允许彼此
  漂移的产物描述：裁决 PASS/FAIL 的函数清单、清单点名的决策表，以及按
  字节冻结的行为金标。三件各有各的检查器，而三个入口就是链子腐坏的三条
  路 —— 其中一条可能已经不再运行，另外两条却照样报绿，读 CI 日志的人还
  得先弄清该信哪一条。脚本现在按顺序把三件都跑一遍，只回一个数字：普查
  是 advisory 的 —— 清单与代码对不上时先报警；真正拦人的是「清单点名的
  表确实在」这道静态门禁与行为金标。工作流把它接到一个独立的
  `judgment-surface-consistency` job 上，合并门禁把这个 job 列进自己要等
  的那些 job，于是这三项检查不再是某个名字里没提判定面的泳道里的一个步骤。

- **`backend/verification_loop.py` 给收尾阶段加了一个有上限的续跑入口。**
  停在 `postprocess_failed` 的计划以前没有出口：相位存在，却没有人能触发
  续跑。现在由人显式调用续跑端点，它只继续进度文件里记录为未完成或失败的
  条目 —— 对外动作已经成功的条目不会被重复执行。没有任何自动续跑，续跑
  次数由一份固定预算（`backend/postprocess/retry_budget.py`）封顶：续跑会
  重复对外动作（开 PR、推送），而无人看着的无上限重跑，正是这道人审门
  要防的东西。

- **`.github/workflows/ci.yml` 现在把 PR 的提交数限制在 5 个以内。**
  这条门禁把「开 PR 前先压一下」从习惯变成检查：超过 5 个 commit，
  分支历史就不再像一个决定那样可读，而「每个 commit 都有 CI 记录」
  正是第一个丢掉的东西。这个 job 读的是 `pull_request.commits` ——
  也就是 PR 页面自己显示的数字 —— 并接入 merge gate 的 `needs`。

- **失败点只在双条件下阻塞。** `backend/framework_fix/classifier.py` 里的
  `decide()` 就是这条新规则的全部：只有「验收关键 **且**（已复现为框架缺陷
  （`framework_deterministic`、`framework_timeout`）或改动越界）」时才算
  `blocking`。两个合取项都要成立 —— 只成立其一，或只成立其二，都不是框架
  缺陷。非验收关键的失败点**永不阻塞**，别的条件成立与否都不改变这一点。
  复现结论是 `flake` 或 `not_reproducible` 的同样不阻塞，而且它**优先于**
  「改动越界」：刚被证明是 flaky 的这一轮，不会因为改动也越了界就被按住。
  「改动越界」这一半自己就能成立 —— 改动越出计划范围，无需先复现即可
  `blocking`。复现过却归不了类的失败点是 `unclassified`，登记为证据；连续
  两轮如此则是 `exhausted`，交给人看；还没复现的失败点是 `needs_repro`，
  本轮不阻塞。产出是一个 `FailureDecision`，它的 `blocking` 标志恰在处置
  为 `blocking` 时为真 —— 而非验收关键与 flaky 复现产出的都是
  `not_blocking`。

- **计划现在有了类型，执行器只在一处读它。** `plan_kind`
  （`backend/plan_state.py`）说明一个计划是什么：`normal` 是普通业务计划，
  `framework_fix` 是为了修框架本身而存在的计划。执行器
  （`backend/agent.py`）里只有一处判断缝隙 `plan_start_decision()`：
  `framework_fix` 计划不再等批量调度，直接开跑当前任务，因为这类计划的意义
  就在于现在就到那个任务。执行的其它一切都没变 —— 没有第二条执行路径，
  没有新的调度机制，没有第二处判断。没说自己是什么类型的计划按 `normal`
  处理，行为与现状逐字未变；而类型读不出来时**抛错**，不猜：猜成 `normal`
  会悄悄改掉这条计划正在做的事，而它自己永远不会知道。

- **验证结果按树追加，状态接口现在说得出结论出自哪棵树。** 结果行只写一次，
  永不更新：同一个验证点在另一棵树上再跑一次，就在只追加的表
  `plan_verification_result`（`backend/state_machine/db/schema.py`）里再追加
  一行 —— 于是「在什么代码上试过什么」被保留下来而不是被覆盖；一次失败若
  覆盖了自己先前那一行，账就少了一行。把这些行读回来是 `read_vp_results()`
  （`backend/verification_persistence.py`），而状态响应
  （`backend/routes/verification.py`）现在多带一个 `vp_results`：每个验证点
  一行，取最新那棵树上的那行，带上该验证点的 `tree_fingerprint`，以及它
  一共留下过几行（`history_count`）。还没有结论时是空列表，而不是缺字段 ——
  「还没有裁决」本身就是一条答案。被框架缺陷挂起的计划不许起验证、也不许
  重置：那一轮等的是框架被修好，而不是再一次尝试；拒绝是 `409`，带上
  `blocked_on_framework_fix` 与它被挂在哪个缺陷上。守卫读不到挂起状态时
  拒绝（`500`），**不放行**：把「读不到」当成「没挂起」的守卫等于没有
  守卫。

- **base drift 的基线改为每个 plan 自己声明（`backend/verification_agent.py`）。**
  分支该跟谁比，是**仓库**的属性，不是部署的属性：remote 可能叫 `origin`
  也可能叫 `github`，默认分支可能叫 `main` 也可能叫 `master`。一个环境变量
  装不下这些，而默认的 `origin/main` 在有些仓里根本解析不出来 —— 在那些仓里，
  这道检查每轮都报一次失败，一次真实漂移也没量到过，落在日志里跟「分支从来没
  落后过」长得一模一样。

  现在每个 plan 在 `plans/<plan_id>/base_drift.json` 里写自己的基线，没写的
  plan 仍走环境变量。优先级是 plan 文件 > 环境变量 > 默认值，所以**没有这个
  文件的 plan，行为与改动前完全一致** —— 同一个基线、同一个模式、同一个结果。
  这个文件永远不抛异常：文件缺失、JSON 坏掉、键类型不对，都逐键回落到下层，
  因为配置里的笔误不该悄悄关掉这道检查，也不该把读它的验证轮带崩。被它取代的
  恰恰是「猜一堆候选 remote 名」那种做法 —— 那会量错东西，或者什么都量不到，
  而看上去像是量到了。

- **编码工具现在必须被告知它是在哪棵树里干活，而失败指纹改由载荷决定。**
  `ClaudeCodingTool`（`backend/coding_tool.py`）把工作根变成必填的关键字
  参数，不给名字就不肯被造出来 —— 没有名字的根会让子进程落在服务端自己的
  目录里，而那不是这次调用关心的那棵树。现在每个构造点都点名了根：验证
  编排器把自己建出来的工具指向计划的 project directory
  （`backend/verification_agent.py`），而给卡住的那次尝试下裁决的
  summarizer 拿到的是同一个根（`backend/verification_subagent.py`）。
  终局裁决的判定者与 HITL 端口不再自己猜这个根：判定者在被告知的那棵树里
  调查，点不出树名就干脆不给工具（`backend/verification/terminal_analysis.py`），
  端口则先取计划登记的 project directory、其次才是计划自己的目录
  （`backend/hitl/terminal_decision_port.py`）。失败指纹遵守同一条「一个问题
  一个权威」：评分器自己的 `failed_assertions` 载荷在场时，由载荷决定指纹，
  报告的散文不再被一起哈希，于是同一个缺陷无论散文怎么改写都得到同一个
  指纹；散文（`first_error_line`）只在没有载荷可哈希时才参与
  （`backend/verification/failure_fingerprint.py`）。

- **声明的 squash 条目可以暂存产品代码 diff。**
  `backend/postprocess/executor.py` 认出声明的 squash 条目
  （`git reset --soft origin/main`，逐字匹配，且条目自己的 `target` 必须
  与之一致），让这一条跳过产品代码守卫的 porcelain 判据：把分支 diff
  放进暂存区正是这一条要做的事，产物由紧随其后的 commit 条目提交。
  **内容判据不变** —— `reset --soft` 不碰文件内容，产品代码路径下的
  sha256 比对照旧能抓到真正的内容改动；这一条执行期间真的改写了产品
  文件，照样判红。**其他条目的裁决没有任何变化**：压扁到别的基线、
  `git reset --mixed` / `--hard`，以及任何写下产品代码的条目，都还是
  原来那个判法。

- **被 Phase-1 结论延后的 Phase-2 门禁层，改按该结论的最终状态重判；阻塞者
  翻绿之后，这一层在同一轮里真正跑起来。**
  `backend/verification_executor.py` 把被延后的门禁层记在本轮裁决账本里 ——
  账本才是「这一轮有门禁层被延后、还没跑过」的真相 —— 于是当执行器被重建、
  进程被换掉时，某个在阻塞者还是 `BLOCKED` 时被延后的层依然能被找回来，
  延后理由也会改口成**当下**真正阻塞它的那一个：理由不会再继续点名一个
  已经转绿的阻塞者。`backend/verification_agent.py` 在轮次收口处重新判定并
  派发这些层 —— 位置在本轮最后一件能改写结论的事之后、报告生成之前 ——
  于是阻塞者在轮次后半程翻绿的，那一层仍在**同一轮**里跑起来。阻塞者仍然
  `FAILED` / `BLOCKED`、或者根本没有结论时，那一层照旧被延后。**这次改的
  是裁决本身**：过去一个门禁层因为过期的 Phase-1 结论而一直延后的轮次会被
  报成 `SKIPPED`，现在它带上关卡自己的结论。

- **整仓门禁只判当前树，不再判分支历史。**
  `scripts/ci_gha.sh` 以前把 HEAD 原样推到它的一次性探针分支上，而推一个 ref 会
  触发仓库的 pre-push 钩子 —— 钩子要扫「被推 ref 上尚未在远端的每一个提交」，
  于是分支历史里一个当前树早已不存在的旧提交，也能把门禁挡在推不动探针分支的
  地方，门禁于是判红，而没有任何一条 lane 真的跑过。现在探针分支指向一个由
  HEAD 的树构成、父提交为 `origin/main` 的单提交，钩子扫到的就只是当前树相对
  基线的净变更，分支历史不再进入扫描范围。历史检查并没有丢：pre-push 钩子守着
  分支的真实推送，ci.yml 的 `commit-range-privacy` 作业在 PR 上跑 —— 门禁走的是
  `workflow_dispatch`，本来就不跑那个作业。**没有任何裁决被改动**：门禁仍然是
  0 / 1 / 3 那三个退出码；变的只是它推什么。

- **不合规的判定输出不再被记成代码失败。** 子代理给出的答案不满足裁决契约时，
  关于交付物其实什么都没确立，于是现在它被记成 `UNKNOWN` 并带上 `infra` 失败
  类别，而不是 `FAILED`（`backend/verification_subagent.py`）；报告里那条判了
  失败、却从未自述交付物缺陷的条目会被还原成 `UNKNOWN`，而不是留下一条替没人
  验过的东西买下的修复任务（`backend/verification_agent.py`）；「没有结论」这个
  状态有了自己的桶，不再被折进失败计数里（`backend/verification_buckets.py`）。
  修复批次的结束由一个分类器判定，执行器的死亡被记在那个裁决旁边，而不是写在
  它上面 —— 于是「代码还是不对」与「还有活要干」不再被压成同一件事
  （`backend/verification_loop.py`）。收敛汇总读的是同一本账，把每个计划归进
  `passed`、`user_stopped`、`env_blocked`、`infra_flake`、`code_defect` 或
  `unclassified`（`backend/verification/convergence_metrics.py`、
  `backend/routes/verification.py`）。**这次改的是裁决本身**：一轮什么都没验出来的
  情况，过去被报成交付物的失败，现在被报成「没有结论」。

- **轮次收口的门禁重判，在环境受阻重跑之后再做一次。**
  `backend/verification_agent.py` 在环境受阻的验证点重跑之后，把本轮**最终**的
  执行信封再交给执行器一次，然后重新判定被延后的门禁层：只在那次重跑里才翻绿
  的阻塞者，现在也能让它那一层在同一轮真正跑起来，而不是带着一个已经不成立的
  理由被判延后。**这次改的是裁决本身**：阻塞者被重跑翻绿的那一层，不再被报成
  延后，而是带上关卡自己的结论。

- **调度面板自己的投影模块被钉上了覆盖率下限，跑不起来的浏览器从「跳过」变成
  「判红」。** `.github/workflows/ci.yml` 把决定面板展示内容的
  `plan_scheduler/fleet.py` 钉进新内核覆盖率门禁（95%）；打开
  `PDT_REQUIRE_PLAYWRIGHT`，共享浏览器门禁对跑不起来的用例判 FAILED 而不是
  skip；junit 报告与截图随日志一起落盘上传，红的 run 因此能点名是哪条用例；
  两条调度器负控与原有负控并列执行。**这次改的是 CI 判什么**：跑不起来的
  浏览器用例从此是一条红的 lane，不再是一个跳过。

- **收尾遇到上游合并冲突时，框架自己解，不再把半合入状态留给人。**
  `backend/verification_loop.py` 的两个收尾入口（启动与续跑）装上冲突解析器：
  `git merge origin/main` 留下未合入路径时，先收冲突清单（文件与冲突块数），
  再起一个范围受限的解析 agent（只动清单内文件、保留双方意图、跑最窄测试、
  `git commit --no-edit`），然后用三项机器事实验收（`MERGE_HEAD` 消失、无未合入
  路径、HEAD 是新的 merge 提交）；验收不成立就 `git merge --abort` 回到合并前
  状态，清单与解析回执写进该条目的证据。续跑与重试轮在跑任何条目之前清掉上一次
  被杀留下的 `MERGE_HEAD`。**判定确实变了**：过去冲突 = 收尾失败 + 工作树残局，
  现在冲突 = 一次有边界、可审计的自动解析，失败则干净回滚。

## [0.1.2] - 2026-10-07

**一轮运行能碰什么，一份绿灯报告证明了什么。** 这一版新增三项能力：通知密钥可以
存在 macOS 钥匙串里、子 agent 可以运行在操作系统沙箱里、验证阶段不能再对着一条
没有任何验证点的验收标准说通过。其余条目，是你在计划运行过程中看得见的东西的修复，
以及仓库自己的检查 —— 它们现在真的能拦住一次合并，而不只是报告。

### 新增

- **通知密钥可以不经过环境变量，改由 macOS 钥匙串供给。** 飞书 app secret 与
  Telegram bot token 可以存在本项目自己的钥匙串里（不是 login keychain —— 那里
  存着这个账号历来保存过的所有凭据），再由需要它的进程通过一个文件描述符拿到：
  值不进任何环境变量，`ps eew` 里看到的也只是描述符编号。默认关闭、仅限 macOS：
  什么都不改的部署照旧从 `backend/.env` 读；Linux 上钥匙串根本不会被查询。开启之后
  不做回退 —— 条目缺失就报缺失，不会悄悄降级去读明文变量，因为「降级成一个同机
  任何进程都能读到的值」比明确失败更糟。用
  `backend/.venv/bin/python3 -m backend.cli secrets verify` 看每条密钥实际来自
  哪里；在它给出 `source=keychain` 之前，迁移还不算完成。见
  [钥匙串迁移](docs/operations/keychain-migration.md)。
  （[#34](https://github.com/YongmaoLuo/Product-Development-Team/pull/34)）

- **子 agent 可以运行在操作系统沙箱里。** 子 agent 以关掉确认提示的方式启动 ——
  而那正是文件系统最需要一道「不是提示的边界」的时刻：把 `PDT_SANDBOX_PROFILE`
  指向一份 Seatbelt profile（模板见 `example/sandbox_profile.sb.example`），
  每个子 agent 就落在它里面跑。什么都不配，行为与从前完全一致；配了却装不上则
  **停止**，不会退回去无沙箱启动 —— 会自己悄悄关掉的沙箱比没有沙箱更糟，因为配置
  仍然声称它是开着的。见[配置](docs/operations/configuration.md)。
  （[#34](https://github.com/YongmaoLuo/Product-Development-Team/pull/34)）

- **验证不能再放过一条没有任何验证点的验收标准。** 在这之前，一条验收标准可能在
  测试设计阶段被整条漏掉而无人察觉：没有验证点去判它，报告照旧是 PASSED，这个遗漏
  从外面完全看不见。现在验证计划会对着 PRD 的验收标准做核对：有标准没有被任何
  验证点声明覆盖，就把规划送回去补上对应验证点；重试之后仍然缺的，记在计划本身上，
  而不是消失在一份报告里。匹配刻意保持保守 —— 只认带显式【标签】的标准，没有标签的
  句子跳过不猜：对一个本来健康的计划误报，比漏报更贵。
  （[#34](https://github.com/YongmaoLuo/Product-Development-Team/pull/34)）

### 变更

- **合并由「跑过的检查」拦住，不再由「被跳过的检查」放行。** GitHub 把被跳过的
  检查算作通过，所以把测试**下游**的检查设成必须通过，从来没有真正覆盖到测试；
  现在有一道检查会读取这个 PR 上每一个检查的结果，只要有一个不是成功就判失败。
  仓库的静态契约检查拆成单独一步、排在全部测试之前：一条坏掉的契约只烧一台机器，
  而不是二十台。守护合并的那道检查也不再出现在手动运行里 —— 在那里它按构造就是
  红的。`main` 也不再于合并之后重跑整套：PR 已经跑过，而且跑的就是将要落地的那棵树。
  （[#23](https://github.com/YongmaoLuo/Product-Development-Team/pull/23)、
  [#24](https://github.com/YongmaoLuo/Product-Development-Team/pull/24)、
  [#30](https://github.com/YongmaoLuo/Product-Development-Team/pull/30)、
  [#31](https://github.com/YongmaoLuo/Product-Development-Team/pull/31)）

- **隐私与密钥扫描现在覆盖历史，以及合并往历史里复制的东西。** 只读工作区的检查
  看不见「某次提交加了一个私有标识、后来某次提交把它删掉」这种形状：树是干净的，
  而那次提交仍然可以按 SHA 取到。扫描现在走遍一个区间里的每一次提交，并且覆盖
  GitHub 原样复制进 `main` 历史的那三个字段 —— 分支名、PR 标题、PR 正文。另有一个
  pre-push hook（`scripts/install_git_hooks.sh`）：让失败发生在推送之前，那时修它
  是改写，而不是一起历史事故。
  （[#2](https://github.com/YongmaoLuo/Product-Development-Team/pull/2)、
  [#30](https://github.com/YongmaoLuo/Product-Development-Team/pull/30)）

- **安装后端改为走一份钉死的依赖集合。** `uv sync --project backend` 取代原来的
  pip 步骤；`backend/pyproject.toml` 与 `backend/uv.lock` 钉住整棵传递依赖树 ——
  一份全新的 clone 装到的就是 CI 测过的那套版本。CI 用 `--locked` 安装：清单与锁
  一旦对不上就直接失败，而不是当天重新解析出别的版本。Python 3.11 也从「假设」
  变成结构性要求（`>=3.11,<3.12`）：uv 拒绝在这棵树从未测过的解释器上建环境。
  （[#35](https://github.com/YongmaoLuo/Product-Development-Team/pull/35)、
  [#36](https://github.com/YongmaoLuo/Product-Development-Team/pull/36)）

- **带 provider 密钥的私有文件有了固定住处。** 子 agent 的 settings 文件里是
  路由到的那家 provider 的 key；它一直是私有写入、进程退出后脱敏，但落在系统临时
  目录里 —— 每台机器路径不同，而且没有任何东西会回收它。现在统一落在
  `~/.pdt-scratch`：每个用户一个可预期的位置，私有权限，每一次派发留下的目录在
  30 天后被移除 —— 那是留给「脱敏后的副本还能回看」的时间窗。
  （[#11](https://github.com/YongmaoLuo/Product-Development-Team/pull/11)）

### 修复

- **计划进度卡片在任何时刻都说得清「现在在跑什么」。** 飞书卡片（以及伴随它的
  Telegram 消息）曾经会沉默 —— 验证轮在规划或判定时只剩一句没有名字的「验证中」；
  会长时间冻结在旧正文上；会在修复轮之后让表头与正文互相打架；会把时长按错误的
  时区算出来，于是一个十分钟的窗口显示成八小时；Telegram 还会为没变过的状态新开
  一条消息。现在，任务或验证点自己说不出名字时，当前活动从执行日志里推导；表头与
  正文对着同一份来源对账；内容没变的卡片是原地更新。
  （[#33](https://github.com/YongmaoLuo/Product-Development-Team/pull/33)）

- **被拆分的任务，不再作为一条空记录回来。** 执行器把一个任务拆成子任务之后，
  一次运行时的记账写入可能把已删除的父节点重新造出来 —— 没有状态、没有标题 ——
  调度器随即停在 `No schedulable micro-layer found`，而真实的子任务全部留在
  pending。现在，把已删除任务挡在外面的守卫覆盖每一条写入路径；被跳过的写入会记
  一条日志，而不是悄悄丢掉。
  （[#29](https://github.com/YongmaoLuo/Product-Development-Team/pull/29)）

- **任务不再因为「不是它自己的原因」而失败。** 子 agent 报告里的一段散文可能被当成
  文件路径写到磁盘（一次运行因此死在 `File name too long`）；捕获到的目标不是可用的
  项目内路径时，现在按散文跳过，而不是当作写入指令。一个自己声明的测试命令要求
  「工作树干净」的任务（恢复 / 回滚类任务，空 diff 正是它的成功条件）会被空 diff
  门禁判失败 —— 门禁拒绝的恰好是它被要求做出的结果；这类任务现在被识别。而一个被
  执行器拆分出子节点的任务，可能作为 failed 的父节点留在已经全部完成的子节点旁边；
  拆分不再保留父节点。
  （[#34](https://github.com/YongmaoLuo/Product-Development-Team/pull/34)）

- **停止一个服务，不再被报成失败；启动一个服务，只认自己拉起的那个进程。**
  「端口上有没有东西」这个问题，以前问的是哪个进程*提到*了这个端口，而不是哪个
  进程在*监听*它 —— 一条已经关闭的客户端连接足以让空端口看起来被占着，于是一次
  成功的停止被报成失败；启动也只要端口上有人应答就记为 started，哪怕应答的根本
  不是本工具拉起的进程。现在只认监听者，而且只有监听者就是被拉起的那个进程，
  启动才算数。
  （[#21](https://github.com/YongmaoLuo/Product-Development-Team/pull/21)）

- **一次清理，不会再变成一次广播。** 负责结束一个子进程连同它启动的一切的代码，
  会接受不是真实进程 id 的值；而 1 这个值在内核里不是「第一个进程组」，是对同一
  用户的所有进程发信号 —— 在你自己的机器上，那就是你开着的每一个进程。现在调用
  之前先检查值：0 和 1 被拒绝，各种以前能从类型检查下面溜过去的占位值同样被拒绝。
  （[#14](https://github.com/YongmaoLuo/Product-Development-Team/pull/14)、
  [#21](https://github.com/YongmaoLuo/Product-Development-Team/pull/21)）

- **一次全绿，说明的是代码，不是它碰巧跑在哪台机器、哪个顺序里。** 测试之间不再
  互相遗留运行态，一条断言不会因为自己在运行序列里的位置而对；每个并行测试集合按
  打乱的顺序执行自己的文件，并把种子打进日志，下一次可复现。这些测试集合也被切到
  能在所跑机器的时间预算内完成的规模。并发压力测试不会再报出「两个任务同时持有
  一把锁」—— 它测量重叠的窗口原本多算到了锁释放之后，那个违例是测量的产物，
  不是锁的。
  （[#7](https://github.com/YongmaoLuo/Product-Development-Team/pull/7)、
  [#24](https://github.com/YongmaoLuo/Product-Development-Team/pull/24)、
  [#32](https://github.com/YongmaoLuo/Product-Development-Team/pull/32)）

## [0.1.0] - 2026-09-29

首个发布，也是本仓库的根提交：前面没有可供比较的状态，这一节里的每一条都是新的。

### 新增

- **一个 spec 驱动的 agent harness：一名操作者，一句话想法，到经过验证的交付。**
  一个产品开发团队几十个人要做的事，它来做；而它跑的是一个循环，不是一条流水线 ——
  每一轮都对着前面几轮产出的产物被评判，每一步都踩在前一步做过的决策点上。这正是让
  工作收敛到对的答案、而不是漂到某个看起来合理的地方的原因，也正是它可审计的原因：
  你读到的是*为什么*，不只是*是什么*。

- **没评审过的东西，不会被建出来。** 七个阶段：需求澄清、PRD、可选的架构、可选的
  测试设计、任务生成、执行、验证。PRD、架构与测试设计共用同一套评审循环，每个决策点
  都是一条 **CPEA** 记录（Context / Problem / Evaluation / Action）—— 一个选择背后
  的证据，和这个选择写在同一页上。每条决策点都可以接受、拒绝（只重写那一条）、
  追问、搁置；在所有决策点被接受或搁置之前，不会开始执行。

- **执行阶段并发跑任务，边界按真正安全的东西划定。** 声明的依赖决定哪些任务可以
  同时开始；在一层内部，按每个任务声明的目标文件建一张冲突图 —— 碰同一个文件的任务
  串行，其余的并行。每个 provider 在飞的子 agent 数量有上限；而一个实际碰到了自己
  没有声明的文件的任务，由操作系统级文件锁兜底。

- **验证也并发跑，而且失败会生成工作，而不是结束这一轮。** 验收标准变成验证点，
  逐条对着**运行中的代码**核验 —— 一条测试命令、一次 HTTP 调用、一个真实浏览器、
  一次代码评审 —— 按方法分组，组与组内的验证点都并行，共用一个计划级的并发上限。
  失败变成修复任务，按同样的并发规则、同样的完成判据重新进入执行，没有第二条更弱的
  路；而一个任务，只有在 agent 的报告与它声明的测试命令一致时才算完成。循环在四种
  情况下停：通过、轮次预算耗尽、同一失败集合重复、操作者叫停。

- **进度是数据库里的状态机，不是产物文件里的字段。** 一个计划处在哪个阶段，是 schema
  的事实；阶段之间合法的移动是状态转移，而不是赋值。运行态住在一个 SQLite 数据库
  里；JSON 产物是种子和记录，任务列表是派生产物、从不重写 —— 于是一轮修复不会留下
  第二份任务图，被中断的一轮是继续，而不是重来。服务器也不会启动到一个写路径已坏的
  数据库上，而一次干净的关闭会留下一份可恢复的副本。

- **边界是写明的，不是留给读者推断的。** 这是一个单用户本机工具：没有账号、没有
  认证、没有用户隔离，子 agent 以操作者本人的权限运行 —— 边界是那台机器，而不是
  这个应用。在这个范围之内：你恰好开着的某个网页无法驱动这个实例，解析到回环的
  主机名会被拒，带 provider 凭据的文件私有写入、并在需要它的进程退出后脱敏。仓库
  对自己携带什么同样刻意：provider 容量与路由以 `example/` 下的模板交付，由你复制
  进一个被 gitignore 的目录 —— 于是没有任何一次部署的具体 provider 名字，被编译进
  别人的安装。见[安全](docs/security.md)。

[0.1.2]: https://github.com/YongmaoLuo/Product-Development-Team/compare/v0.1.0...v0.1.2
[0.1.0]: https://github.com/YongmaoLuo/Product-Development-Team/releases/tag/v0.1.0
