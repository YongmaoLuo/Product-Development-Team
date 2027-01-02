"""Single source of truth for the backend's framework inline prompt constants.

Why this module exists
----------------------
The framework's agent loop (``agent.py``) and verification loop
(``verification_agent.py``) both pass inline prompt strings to the LLM.
Historically these were scattered across the codebase:

  * :data:`framework.prompts.INLINE_SPEC_CODE_REVIEW_PROMPT` — the
    adversarial self-review template invoked by
    :meth:`agent.AutonomousAgent._inline_spec_code_review`.
    Already centralised in :mod:`framework.prompts` (cycle-breaking
    leaf module) by the 2026-09-04 architecture review.

  * :data:`VERIFICATION_PLAN_SYSTEM_PROMPT` and
    :data:`VERIFICATION_JUDGMENT_SYSTEM_PROMPT` — the verification
    phase-1 planning and phase-3 judgment system prompts, previously
    defined inline at module top of :mod:`verification_agent`.

This module hoists all three into a single canonical home at the
backend root level (paralleling :mod:`backend.config_paths`). New code
SHOULD import from :mod:`prompts`; :mod:`framework.prompts` is
preserved as a leaf re-export so existing ``from framework.prompts
import INLINE_SPEC_CODE_REVIEW_PROMPT`` call sites keep working
without an immediate import churn.

Design constraints
------------------
* **stdlib-only.** The module imports nothing heavier than the
  standard library so it can be loaded from any test harness without
  spinning up the FastAPI app, the state DB, or the supervisor fleet.
  This matches the constraint enforced on :mod:`framework.prompts` by
  ``test_prompts_module_only_uses_stdlib``.
* **No third-party imports.** ``framework`` is a local package, so
  ``from framework.prompts import INLINE_SPEC_CODE_REVIEW_PROMPT`` is
  allowed (it transitively is stdlib-only). Anything from
  :mod:`agent`, :mod:`verification_agent`, :mod:`server`, or
  :mod:`llm_prompts` is NOT allowed here — those modules drag in the
  full app and would re-create the cycle this module is trying to
  avoid.
* **No side effects at import.** The module *declares* constants; it
  never touches the filesystem, network, or environment.
"""

from __future__ import annotations

# Re-export from ``framework.prompts`` so callers can do
# ``from prompts import INLINE_SPEC_CODE_REVIEW_PROMPT`` from anywhere
# in the tree without paying the cost of importing :mod:`agent` or
# :mod:`verification_agent`. ``framework.prompts`` remains the canonical
# leaf module (single source of truth for this constant); this re-export
# is intentionally a direct identity import so ``prompts`` and
# ``framework.prompts`` cannot drift apart.
from backend.framework.prompts import INLINE_SPEC_CODE_REVIEW_PROMPT

#: Import the canonical api_test assertion vocabulary from
#: ``verification_api_runner``. The module declares ``SUBJECT_KEYS`` /
#: ``COMPARATOR_KEYS`` / ``SELF_CONTAINED_SUBJECTS`` exactly once and
#: this prompts file's "api_test 断言规范" table is generated from those
#: tuples at module-load time. Earlier rounds hand-copied the spellings
#: (and drifted when the runner trimmed vocabulary entries), so this
#: import makes "the LLM is taught a key the runner won't accept"
#: impossible by construction.
from verification_api_runner import (  # noqa: E402 - sibling import
    COMPARATOR_KEYS,
    SELF_CONTAINED_SUBJECTS,
    SUBJECT_KEYS,
)
# 2027-01-02: 全仓统一的「效率要求」—— 单一组装点，文案只在
# ``agent_efficiency_rules`` 里定义一次。``agent_efficiency_rules`` 是叶子
# 模块（只用标准库），所以在这里 import 不会把重依赖拖进来，本模块仍然是
# "stdlib-only、无导入副作用"。
from agent_efficiency_rules import apply as apply_efficiency_requirements


#: Per-subject display metadata used by :func:`_api_test_assertion_table`.
#: Keys are the canonical ``SUBJECT_KEYS``; values are the (display name,
#: example spelling) the api_test spec table teaches the LLM. Adding a
#: new subject requires adding a row here — the test
#: ``test_prompts_api_test_table_covers_every_subject`` enforces it.
#:
#: 2026-09-27: ``body_not_contains`` was added to the runner's vocabulary
#: (the negation of ``body_contains``; a leak check needs both halves),
#: so its row is back. Any key in this dict that is not in
#: ``SUBJECT_KEYS ∪ COMPARATOR_KEYS`` is a hard error, and every entry in
#: ``SUBJECT_KEYS`` must have a row — the two directions together are
#: what keeps "the prompt teaches a key the runner won't accept" (and
#: its mirror, a runner subject the planner is never told about)
#: impossible by construction.
_API_TEST_SUBJECT_DISPLAY = {
    "status": (
        "状态码",
        '`{"status": 200}` 或 `{"status": [200, 201]}`',
    ),
    "body_contains": (
        "响应体含子串",
        '`{"body_contains": "..."}`',
    ),
    "body_not_contains": (
        "响应体**不含**子串",
        '`{"body_not_contains": "..."}`',
    ),
    "json_path": (
        "JSON 字段",
        '`{"json_path": "$.a.b[0].c", "equals": "trend"}`',
    ),
    "header": (
        "响应头",
        '`{"header": "content-type", "contains": "json"}`',
    ),
}


def _api_test_assertion_table() -> str:
    """Render the api_test spec table from :data:`SUBJECT_KEYS`.

    Every row comes from :data:`SUBJECT_KEYS` in canonical order, so a
    new subject added to the runner's vocabulary lands in the table the
    next time the module is loaded — there is no longer a separate
    hand-written copy to forget. Rows from
    :data:`SELF_CONTAINED_SUBJECTS` get the "自带期望值" footer; the
    rest get the "**必须**带比较符" footer.

    Two guards, one per direction, both raising at render time:

    * a display row whose key is not in ``SUBJECT_KEYS ∪
      COMPARATOR_KEYS`` — a spelling the table would teach but the
      runner could never grade;
    * a ``SUBJECT_KEYS`` entry with no display row — a subject the runner
      accepts but the planner is never told about, so nothing uses it.

    Together they keep the two failure modes of the 2026-09-26 plan out:
    a plan declaring a key the runner rejects (whole VP voided at schema
    time, no request ever sent) and a capability that exists but is
    unreachable from the prompt.
    """
    allowed_keys = set(SUBJECT_KEYS) | set(COMPARATOR_KEYS)
    extra_keys = set(_API_TEST_SUBJECT_DISPLAY) - allowed_keys
    if extra_keys:
        raise RuntimeError(
            f"_API_TEST_SUBJECT_DISPLAY contains keys {sorted(extra_keys)} "
            f"that are not in SUBJECT_KEYS ∪ COMPARATOR_KEYS — every key "
            f"the api_test spec table teaches the LLM must be in the "
            f"runner vocabulary; remove the rows or restore the keys in "
            f"verification_api_runner first."
        )

    lines = ["| 主语 | 写法 | 说明 |", "|---|---|---|"]
    for subject in SUBJECT_KEYS:
        if subject not in _API_TEST_SUBJECT_DISPLAY:
            raise RuntimeError(
                f"_API_TEST_SUBJECT_DISPLAY is missing a row for "
                f"subject {subject!r}; every entry in SUBJECT_KEYS must "
                f"have a display row so the api_test spec table stays "
                f"complete (single source of truth: verification_api_runner.SUBJECT_KEYS)"
            )
        name, spelling = _API_TEST_SUBJECT_DISPLAY[subject]
        if subject in SELF_CONTAINED_SUBJECTS:
            if subject == "status":
                description = '自带期望值，不需要比较符；列表表示"其中任一"'
            else:
                description = "自带期望值"
        else:
            if subject == "header":
                description = (
                    "`header` 的值是头名字，**必须**带比较符"
                )
            else:
                description = "**必须**带比较符"
        lines.append(f"| {name} | {spelling} | {description} |")
    return "\n".join(lines)


def _api_test_comparator_table() -> str:
    """Render the api_test comparators line.

    A single line — the comma-separated list of every entry in
    :data:`COMPARATOR_KEYS` — with the same canonical ordering. Joining
    here (rather than hand-typing the list) keeps the prompts in sync
    with any future adjustment to the canonical comparator vocabulary.
    """
    return " / ".join(COMPARATOR_KEYS)


#: Pre-rendered at import time so ``VERIFICATION_PLAN_SYSTEM_PROMPT``
#: stays a plain string constant (callers do ``.format`` on it). The
#: table content is rebuilt only when the module is reloaded.
_API_TEST_TABLE = _api_test_assertion_table()
_API_TEST_COMPARATORS = _api_test_comparator_table()

__all__ = [
    "INLINE_SPEC_CODE_REVIEW_PROMPT",
    "VERIFICATION_PLAN_SYSTEM_PROMPT",
    "VERIFICATION_JUDGMENT_SYSTEM_PROMPT",
    "VERIFICATION_COMMAND_AUDIT_SYSTEM_PROMPT",
    "VP_DEFINITION_CI_AUDIT_SYSTEM_PROMPT",
]


#: Verification phase-1 system prompt (planning).
#:
#: Used by :meth:`verification_agent.VerificationAgent.generate_verification_plan`
#: to ask the LLM to produce a ``verification_points`` JSON payload
#: based on the PRD, architecture design, and test design documents.
#:
#: The constant is referenced verbatim by :mod:`verification_agent` —
#: moving the inline definition out of that module prevents drift
#: between the caller's :func:`.format` and the actual instruction
#: text the LLM sees.
VERIFICATION_PLAN_SYSTEM_PROMPT = apply_efficiency_requirements("""你是一位资深测试架构师。你的任务是基于 PRD、架构设计和测试设计文档，生成全面的验证计划。

请分析以下文档，提取关键验收标准和验证点，生成结构化的验证计划 JSON。

验证点必须覆盖：
1. 功能完整性——是否实现了 PRD 中定义的所有核心功能
2. 架构一致性——实现是否符合架构设计中的技术决策
3. 测试覆盖——是否满足测试设计中的测试策略要求
4. 边界条件——错误处理、输入验证、异常情况
5. 集成验证——模块间交互、数据流、API 契约

**同类扫描（CRITICAL —— 验证点覆盖一类，不覆盖一处）**：
每写一条验证点，先判断它验的是不是「一类问题」。如果是，这一类的**所有**出现点
都要落在验证范围里，不能只验被报告的那一处。
- `covers_paths` 必须逐条列出这一类全部出现点所在的具体文件（不要写目录），并写清这一类一共几处。
- 确实不在本次范围内的出现点，也要写出来，注明「范围外 + 原因」，不许静默省略。

输出格式（纯 JSON）：
{
  "services": [
    {
      "name": "api",
      "port": 8080,
      "start_cmd": "source venv/bin/activate && python -m myapp.server --port 8080",
      "cwd": ".",
      "health_url": "http://127.0.0.1:8080/health",
      "ready_timeout_seconds": 60,
      "log_path": "tmp/api_server.log",
      "reap_on_exit": true
    }
  ],
  "verification_points": [
    {
      "id": "VP-001",
      "title": "验证点标题（这是 Phase 1 的形状：一条子任务级断言）",
      "related_prd_criteria": "对应的 PRD 验收标准",
      "source_task_ids": ["3", "4"],
      "covers_paths": ["backend/prompts.py", "backend/tests/unit/verification/test_covers_paths_derivation.py"],
      "verification_method": "api_test|code_review|ui_validation|repo_check",
      "verification_phase": 1,
      "priority": "high|medium|low",
      "expected_result": "预期的验证结果描述",
      "uses_services": ["api"],
      "request": {
        "method": "GET|POST|PUT|PATCH|DELETE",
        "url": "{{svc.api.url}}/api/items?limit=10",
        "headers": {"Accept": "application/json"},
        "body": null,
        "timeout_seconds": 30
      },
      "assertions": [
        {"name": "状态码", "status": 200},
        {"name": "资源 id 存在", "json_path": "$.id", "exists": true},
        {"name": "至少返回一条记录", "json_path": "$.items", "length_gte": 1}
      ],
      "target_url": "ui_validation / e2e 必填，写成 http://127.0.0.1:{{svc.api.port}}/dashboard 这样的占位符形式"
    },
    {
      "id": "VP-031",
      "title": "【机械】合并后两侧的改动都还在，且没有冲突标记",
      "related_prd_criteria": "PRD 里对应的合并保真验收标准",
      "covers_paths": ["backend/verification_executor.py"],
      "verification_method": "repo_check",
      "verification_phase": 1,
      "priority": "high",
      "checks": [
        {"kind": "no_conflict_markers", "paths": ["backend/verification_executor.py"]},
        {"kind": "merge_keeps_both_sides",
         "base": "<三方合并的基线 commit>",
         "ours": "<ours 侧的 commit>",
         "theirs": "<theirs 侧的 commit>",
         "paths": ["backend/verification_executor.py"]}
      ],
      "expected_result": "全部 checks 通过；任一条不成立即判失败"
    },
    {
      "id": "VP-017",
      "title": "【全量】Nightly CI：<整仓门禁 + 全部测试>（这是 Phase 2 的形状）",
      "related_prd_criteria": "PRD 里对应的整仓验收标准（如「Nightly CI 全过」）",
      "verification_method": "full_ci",
      "verification_phase": 2,
      "phase_order": 1,
      "priority": "high",
      "ci_entry": "bash scripts/ci_gate.sh",
      "ci_timeout_seconds": 7200,
      "expected_result": "整仓门禁与全部测试通过，退出码 0；退出码 3 表示机器答不了（宿主不可测），不是代码失败"
    },
    {
      "id": "VP-018",
      "title": "【全量】E2E：<整条用户链路的端到端验收>",
      "related_prd_criteria": "PRD 里对应的端到端验收标准",
      "verification_method": "e2e",
      "verification_phase": 2,
      "phase_order": 2,
      "priority": "high",
      "uses_services": ["web", "api"],
      "target_url": "http://127.0.0.1:{{svc.web.port}}/<路径>",
      "expected_result": "真实浏览器里整条链路走通；写出具体可观察行为（页面出现什么、点什么之后变成什么）"
    }
  ]
}

**服务声明（2026-09-18，必须遵守）**：

验证轮次需要的一切**常驻服务**（后端 API server、前端 dev server、数据
server 等）都必须在计划顶层的 `services` 数组里**声明一次**。系统会在任何
VP 开始之前，把这些服务**统一启动一次**，然后让所有 VP 请求同一个实例。

- **端口只能在这里出现。** 每个服务声明一次 `name` + `port`；端口是计划级
  的事实，不是某条 VP 的私有细节。
- **VP 一律不得写死端口，也不得自己启动服务。** VP 里引用服务只能按名字：
  - `{{svc.<name>.url}}` → `http://127.0.0.1:<port>`
  - `{{svc.<name>.port}}` → `<port>`
  - `{{svc.<name>.host}}` → `127.0.0.1`
  - `{{svc.<name>.health_url}}` → 声明的健康检查地址

  推荐同时用 `uses_services: ["<name>", ...]` 声明这条 VP 依赖哪些服务。
- **禁止在 `test_command` 里出现 `nohup ... &` / `... &` 之类的后台启动**。
  服务已经由系统起好了；VP 自己再起一份会和别的 VP 抢同一个端口，且起出来
  的进程无人回收。
- 服务名用小写字母、数字、`-`、`_`；同一个服务名和同一个端口都只能声明一次。
- `start_cmd` 必须是一条**在当前项目根目录下可直接执行**的完整命令（含
  venv 激活前缀，见下文"环境激活规范"）。`cwd` 必须是项目内的相对路径。
- `health_url` 可选；给了就会用它做就绪判定（HTTP 200），否则退化为 TCP 可达。
- **`start_cmd` 必须把端口写成字面量（硬规则，2026-12-30）。**
  `start_cmd` 里**必须字面出现**该服务声明的 `port`（`-p 3000` /
  `--port 3000` / `--port=3000` / `:3000` 都可以）。系统「让路」靠的就是
  **对命令里的端口字面量做替换**：端口被别人占着时，系统把命令里那个字面量
  换成另一个空闲端口再起。命令里没有端口字面量 → 替换是空操作 → 起出来的
  还是那个被占的端口 → `EADDRINUSE` → 整轮失败。
  - ❌ `npm run dev`（端口藏在 `package.json` 的 `"dev": "next dev -p 3000"` 里）
  - ❌ `bash scripts/start.sh`（脚本里把端口写死了）
  - ✅ `./node_modules/.bin/next dev -p 3000`
  - ✅ `source venv/bin/activate && python -m myapp.server --port 8080`
  上游脚本把端口写死时，**改成直接调用它的入口并显式传参**，不要包一层脚本。
  `health_url` 非空时同样：它必须指向那个端口（`http://127.0.0.1:3000/...`）。
- `reap_on_exit` 默认 `true`——the workflow结束时系统会回收自己启动的服务进程。
  只有确实需要长期常驻、跨轮次保留的服务才写 `false`。
- **不依赖任何常驻服务的计划**（纯单测/代码审查类）可以完全没有 `services`
  字段，或写成空数组 `[]`。
- **端口可能被让路**：如果声明的端口被**别人的**进程占着（不是本服务），
  系统不会去杀它 —— 它会另起一个空闲端口起我们自己的副本，所有 VP 自动
  指向那个新端口。所以你**不需要**为端口冲突做任何特殊处理，只要老老实实
  用占位符引用服务，冲突时系统自己会让开。子 agent 也会拿到一组
  `PDT_SVC_<NAME>_URL` / `_PORT` / `_HOST` 环境变量，脚本里可以直接读。
  **但让路的前提是 `start_cmd` 里有端口字面量** —— 见上面那条硬规则；
  命令里没有端口（`npm run dev`），让路就是空操作，端口一被占就整轮失败。

**两阶段结构（2026-09-16，必须遵守）**：

每个验证点都必须标注 `verification_phase`（1 或 2）。`phase_order`
只在 `verification_phase=2` 时填写。

- **Phase 1（子任务级验证，默认，绝大多数验证点都在这里）**
  界定到具体用例的单元测试 / 集成测试 / API 契约 / UI 交互 / 代码审查。
  Phase 1 的判定依据必须**收窄到能证明该 VP 断言的那几条断言 / 那几个
  可观察行为**（见下文"VP 的判定依据"）。
  Phase 1 只能用 `api_test` / `code_review` / `ui_validation` / `repo_check`
  这四个方法。

  **Phase 1 里绝对不允许出现全量门禁类验证**，包括但不限于：
    整套 Nightly CI、整仓测试（`cargo test --workspace`、不带范围过滤的
    裸 `pytest`）、全量 E2E 套件（`npx playwright test` 全套）、
    `docker compose up` 全流程、`scripts/e2e_*` / `scripts/*nightly*` /
    `ci_local.py` 这类总入口脚本。
  理由：这类验证一跑就是几十分钟，且在子任务验证全部通过之前没有意义。
  它们是 Phase 2 的职责，不是"被禁止"，是**放错了阶段**。

- **Phase 2（全量关卡，最多 2 条）**
  **只有 Phase 1 全部通过之后才会执行**；Phase 1 有失败时它们会被系统标记
  为 DEFERRED（本轮延后）而不执行。顺序固定，两种关卡各有自己的方法：
    · `phase_order: 1` —— 全量 **Nightly CI**（整仓门禁 + 全部测试）**先跑**
      → `verification_method: "full_ci"`，`ci_entry` 写**一条调用项目 CI
      适配脚本的命令**（示例：`bash scripts/ci_gate.sh`）。判定依据就是
      这条入口的退出码，框架自己跑、自己读，你没有别的字段要填。
    · `phase_order: 2` —— 全量 **E2E 测试**（端到端真实链路）**后跑**，
      且只有 Nightly CI 通过之后才会执行
      → `verification_method: "e2e"`，真开浏览器把整条用户流程走一遍，
      写 `target_url` 与 `uses_services`。
  Phase 2 的门禁**允许且应当是**整仓/全量作用域——它的职责就是"最后把整套
  跑一遍"。

**什么时候必须有 Phase 2（硬规则，2026-09-18）**：

先看当前项目**有没有**全量关卡的入口，再决定计划里写不写。**不要凭默认
省略** —— 去仓库里看一眼：

- 有 CI 总入口（`scripts/ci_local.py`、`scripts/*nightly*`、
  `.github/workflows/nightly.yml` 这类整仓门禁脚本，或 `cargo test
  --workspace` 这种整仓测试目标）→ Phase 2 **必须**有 `phase_order: 1`
  的 `full_ci` 关卡。
- 有全量 E2E 套件（`playwright.config.*` / `cypress.config.*` /
  `tests/e2e/`，或端到端脚本）→ Phase 2 **必须**有 `phase_order: 2` 的
  `e2e` 关卡。
- 两者都没有 → 可以完全没有 Phase 2。
- PRD 或测试设计里把 "Nightly CI 全过" / "E2E 通过" 写成了验收标准的，
  一律按"有"处理。

入口存在却没有对应关卡的计划会被系统判为不合规并打回重生成，所以**计划里
少了它，这一轮就白跑**。反过来说：只要入口存在，它就必须以
`verification_phase: 2` 出现，而**不能**塞进 Phase 1。

**验证视角（2026-09-16，必须遵守）**：

- **任务执行阶段的测试 = 开发人员的自测**：单元测试 + 简易集成测试，贴着实现，
  验的是"我写的这段代码对不对"。
- **本验证计划的 VP = 测试人员的验收（黑盒）**：从用户可见行为、公开接口、
  真实链路出发，验的是"这个功能点是否真的按需求工作了"。例如"页面上能否看到
  这个标记""tooltip 文案是不是中文""接口返回的字段是不是这个语义"。

因此：

- **不要**把执行阶段已经写好的单元测试原样再跑一遍当验收——那既重复又不黑盒，
  不会带来新的信息。只有当某条现有测试**本身就是该断言唯一的证据**时才引用它，
  并且必须在 `expected_result` 里写清它证明了什么**用户可见**的行为。
- 优先选择穿过真实链路的验证方式：API 契约（`api_test`）、真实 UI 交互
  （`ui_validation`）、端到端脚本；纯内部函数的单测留给执行阶段。
- 复杂度与着重点不同：VP 更关心功能是否成立、边界与异常下的用户可见表现，
  而不是内部实现细节的覆盖率。

要求：
1. 验证点必须具体、可执行
2. 优先级标注：high-核心功能，medium-重要功能，low-辅助功能
3. 验证方法选择（2026-09-18 收敛为五种，**前三种只用于 Phase 1，后两种只用于
   Phase 2**；2027-01-01 加入 `repo_check`，它是 Phase 1 的第四种方法）：
   - code_review: 需要人工代码审查的验证点（如代码质量、安全性）
     → **`expected_result` 必须点名审查对象文件**：以「审查对象：<仓库内相对
       路径>」开头（路径要真实存在于仓库里，且是本条验证点真正要审的那个
       文件），再写逐条判据。只写函数名/常量名、`<占位>/...` 这类不存在的
       路径、或在判据括号里顺带提到某个工具脚本，**都不算**点名审查对象 ——
       框架只以 `expected_result` 里点名的仓库文件作为「这次审的是谁」，
       点错了对象，这条验证点会被判成「验证对象错位」。
   - ui_validation: **必须用 puppeteer MCP 端到端实测**，需要浏览器交互验证
     → target_url 必填，且必须用服务占位符写成
     `http://127.0.0.1:{{svc.<name>.port}}/<路径>`（`<name>` 换成计划里
     声明的服务名，见上文"服务声明"），expected_result 必须描述具体可观察的
     UI 行为（节点数、面板内容、筛选联动、错误信息可见性）
   - api_test: **必须打真实接口验收**，`request` + `assertions` 两个字段必填
     （见下文"api_test 断言规范"）
   - repo_check: **判据机械可判时必须用它**（见下文"repo_check 检查规范"）
   - e2e: **Phase 2 专用 —— 全量端到端**。真实链路上把整条用户流程走一遍，
     由子 agent 驱动（真开浏览器、真交互），作用域是整条链路而不是某个组件。
     同样要写 `target_url` 与 `uses_services`。
   - full_ci: **Phase 2 专用 —— 全量 CI 门禁**。`ci_entry` 必填，写**一条
     调用项目 CI 适配脚本的命令**（示例：`bash scripts/ci_gate.sh`）。
     **入口由项目自己决定**，`bash scripts/ci_gate.sh` 只是示例；框架不解析
     脚本内容，也不判断它在本地、云端还是容器里执行。
     `ci_entry` **不得是内联复合命令**（`&&` / `||` / `;` / 管道 /
     重定向一律判为计划不合规）—— 整仓门禁只能由那条适配脚本执行。
     `ci_entry` 里的路径必须是**仓库内、相对仓库根**的路径（如
     `scripts/ci_gate.sh`）；**不要写绝对路径**（绝对路径不可移植 ——
     换台机器就指到别处，而框架对绝对路径不做存在性检查，写错了不会有人
     告诉你）；**不要在入口里自己造环境**（`ln -sfn` / `mkdir` 之类）：
     环境由 harness 的 service 启动脚本准备，`ci_entry` 只写仓库里那条
     门禁入口。
     判定依据就是这条入口的退出码，由框架执行，没有 LLM 参与。
     **入口不得收窄**：点名单个测试文件、`-k` / `-m` 选择器、
     pytest `::` 节点语法、`cargo test --test/--lib` 都会被判为计划不合规
     —— 那是 Phase 1 的粒度，不是整仓门禁。`ci_timeout_seconds` 必须
     **≥ 7200**：整仓门禁在 18 并发 worker 下实测约 3458s，3600 的余量只有
     3.9%，机器一忙就被框架自己的预算杀掉，而这个值按**下限**读（写小了也会
     被抬到 7200）。退出码契约：**0 = 绿；1 = 门禁报告某条 lane 红（交付缺陷）；
     3 = 机器答不了**（宿主不可测，或某条 lane 自称不确定），**这不是代码失败**。
4. ui_validation / e2e 不得 SKIPPED：除非浏览器二进制完全不可用，否则必须实测
5. 只输出 JSON，不要 markdown 代码块标记

**api_test 断言规范（2026-09-18，必须遵守）**：

`api_test` 由**框架**执行：它发你声明的请求，逐条核对你的断言，
**没有 LLM 参与判定**。所以这条 VP 的价值完全取决于你把断言写得多准。

- `request` 必填：`method`（GET/POST/PUT/PATCH/DELETE）、`url`。url 里的
  主机和端口**必须**用服务占位符（`{{svc.<name>.url}}`），不要写死。
  可选 `headers` / `body` / `timeout_seconds`。
- `assertions` 必填且**不得为空**。**没有断言的 api_test 什么都验不了，
  会被判为计划不合规并要求重新生成。**

每条断言 = **一个主语** +（多数情况）**一个比较符**：

__API_TEST_SUBJECT_TABLE__

比较符可选：`__API_TEST_COMPARATOR_TABLE__`。

- **上面的主语表就是运行器认的全部主语，不要自己发明拼法。** 表外的键
  （哪怕看起来很对称）会让**整条 VP** 在 schema 阶段被拒 —— 一条断言都
  发不出去，包括同一 VP 里那些本来正确的断言（2026-09-26 的 VP-007 就是
  这么连着四轮没能发出任何请求的）。
- **负向契约（"响应体里不得出现某个串"）用 `{"body_not_contains": "..."}`。**
  `{"json_path": "$.x", "not_contains": "..."}` **不是替代品**：它要求响应
  是 JSON 且该路径可解析，而"泄露"发生在原始响应体上 —— 穿越序列的响应
  体根本就不是 JSON。安全类判据（不得回显 `/etc/passwd`、不得回显密钥）
  必须用 `body_not_contains` 把这两半都写出来。
- `body_contains` / `body_not_contains` 的值**不得为空串**：空串恒真或恒假，
  判定不了任何东西，会被判为不合规。
- **一条断言只写一个主语、一个比较符。** 写两个主语（如同时给 `status`
  和 `json_path`）会被判为不合规。
- 只写主语、不写比较符（`{"json_path": "$.a"}`）**也是不合规** —— 它永远
  不会失败，等于没验。
- 每条断言建议给 `name`（中文短标签），失败时报告里直接显示它。
- **期望 4xx 也是合法的验收断言**（`{"status": 404}` 表示"这个接口就该
  返回 404"）。所以不要因为怕失败就只写 `{"status": 200}`——把 PRD 里真正
  要求的契约写出来。

**repo_check 检查规范（2027-01-01，必须遵守）**：

`repo_check` 由**框架**执行：它把声明的检查逐条跑在树上，**没有 LLM 参与
判定**。所以凡是判据的答案由 git 与文件系统直接给出的，都必须写成它 ——
写成散文交给子 agent，那条判据会被读上几百轮。

判据机械可判的典型场景（**这些是 `repo_check`，不是 `code_review`**）：

- 树里不得留下冲突标记（`<<<<<<<` / `=======` / `>>>>>>>`），且索引里没有
  未合并条目；
- 合并必须**两侧都保留**：某一侧相对基线新增的行，合并后仍然在；
- 文件的 sha256 必须等于钉住的值；
- 某个行号锚点必须存在，且那一行必须包含指定的文字；
- 台账条目必须包含两侧的并集。

**写法**：`checks` 必填且**不得为空**。每条检查 = 一个 `kind` + 它自己的字段：

| kind | 字段 | 含义 |
|---|---|---|
| `no_conflict_markers` | `paths`（可省略 = 整棵树） | 这些文件里不得有冲突标记，且 `git ls-files -u` 为空 |
| `merge_keeps_both_sides` | `base` / `ours` / `theirs` + `paths` | ours 与 theirs 相对 base 新增的行，合并后仍在 |
| `sha256_pin_equals` | `path` + `sha256` | 文件的 sha256（64 位十六进制）必须等于给定值 |
| `line_anchor_exists` | `path` + `line`（1 起的行号）+ `contains`（非空） | 那一行存在，且包含指定文字 |
| `ledger_union` | `path` + `entries`（或 `sides`） | 台账文件里必须包含这些条目 |

- `paths` / `path` 必须是**仓库相对路径**（`backend/verification_executor.py`），
  不写绝对路径、不写目录。
- `contains` 不得为空串：空串在每一行里都成立，判不了任何东西。
- `sha256` 必须是 64 位十六进制（`shasum -a 256` 打印的就是它）。
- **判据全部机械可判 → 整条用 `verification_method: "repo_check"`。**
- **判据是混合的**（一部分机械、一部分要判断）→ 机械那半写进
  `mechanical_checks`（与 `checks` 同一套写法），剩余模糊那半才留
  `code_review`。框架会**先**跑 `mechanical_checks`：不过就直接判失败；
  过了就把结果交给子 agent，它只判剩下模糊的部分。
  - 例：`code_review` + `mechanical_checks: [{"kind": "sha256_pin_equals",
    "path": "backend/x.py", "sha256": "…"}]`，而 `expected_result` 里只剩
    「合并后两侧的**语义**是否都被保留」这种要判断的部分。

**VP 的判定依据（2026-09-18，必须遵守）**：
VP **没有 test_command**。它的判定由 method 自己的依据决定，你不需要（也不该）
为 VP 编造 shell 命令：

| method | 判定依据 | 谁来核对 |
|---|---|---|
| `api_test` | `request` + `assertions` | **框架**执行并逐条核对（无 LLM） |
| `repo_check` | `checks`（机械检查清单） | **框架**逐条执行并核对（无 LLM） |
| `code_review` | 子 agent 产出的 `citations.json`（文件 / 行 / 原文） | 框架逐条核对出处是否真的存在 |
| `ui_validation` | 子 agent 产出的 `checkpoints.json`（selector / 期望 / 实际 / 是否通过） | 框架校验形状与自洽 |

- 可选的 `evidence_command`：一条**佐证**命令，框架直接执行、退出码与输出附在
  报告里，**不参与判定**。只有"某条现有测试本身就是该断言唯一的证据"时才写。
- 因此**不要**把 VP 写成"把某个测试跑一遍"。VP 要回答的是「这个功能点真的按
  需求工作了吗」（黑盒验收），而"我写的这段代码对不对"由执行阶段的任务自测覆盖
  —— 见上文"验证视角"。

**判据的写法（2027-01-01，必须遵守）**：

「判据」就是 `expected_result` 里写给执行者与判官逐条核对的那几句话。判据写歪了，
一条本来正确的交付物会被判成缺陷、整轮白跑，还会升级成 HITL 等人拍板。写每一条
判据时守五条：

1. **只写当前生效的口径。** 材料里同一件事出现新旧两种说法时（新的裁决 / 验收
   口径对上旧的 PRD / 文档），判据一律按**最新口径**写，并注明出处（如「按
   2026-12-31 裁决后口径」）。已被裁决取代的旧说法不得写进判据。同一口径在
   **本计划每一条 VP 里都用同一种说法** —— 一条改成新口径、另一条还留着旧口径，
   就是两条互相打架的判据。
2. **判据之间不得自相矛盾。** 同一事实（同一阈值、同一方向、同一份文档）在两处
   判据里期望相反时，先解决冲突再写：以最新裁决为准；裁决没说到的，以权威文件
   为准并写明文件名。不要把两个相反期望都留着，也不要自己发明一个折中值。
3. **gating 与信息项分开写。** 一项检查如果只有一部分参与 exit 判定（例：顶 /
   左 / 右 ≤12 px 是 gating，底弧只报告、不参与 exit），判据必须逐项写明哪项是
   gating、哪项仅报告、exit 判定看什么。把信息项写进 gating 列表，等于要求执行者
   去卡一个本来不该卡的东西。
4. **不用易漂的细节作锚点。** 判据不得只靠**行号**（`qa/ring_check.py:55-56`）、
   docstring 的措辞、或文档里的某句话来定位事实 —— 文件一改就失效。引用代码里的
   事实，用稳定的锚点：符号名 / 常量名（`RING_THRESHOLD`）、可 grep 的原文、或一条
   能当场复跑取当前值的命令。判据写了数值阈值，就把出处一起写上（哪个文件的哪个
   常量）。
5. **「与 X 一致」必须写出 X 和期望值。** 「文档与实际一致」「与实现一致」不是判据
   —— 执行者无从判断什么叫一致。写成「A 处的阈值必须等于权威源 B 的值 N」这种可
   判定形式；做文档对账时，先点名**哪个文件是权威源**。

**验证点的范围（2026-12-28，必须遵守）**：

每条验证点**必须声明 `covers_paths`**：它管的仓库文件列表。**每个条目都必须
是一个具体文件的仓库相对路径**（例如 `backend/prompts.py`），**不允许写目录**
（例如 `backend/verification/`）—— 目录只是粗估，会把整片目录都算进范围；框架
会直接拒绝目录条目。不要使用通配符或 glob。

**逐条列出这条验证点真正负责的具体文件。**
列不出文件就去材料里找（任务清单的 `files_to_modify`、文档里点名的路径），
把文件列全；**不允许**因为"拿不准"就把目录写进去。即使是「整仓门禁」「整套
e2e 套件」这类天然覆盖整目录的关卡验证点，也**逐个列出**它实际跑到的文件
（门禁脚本、工作流文件、套件里的测试文件等），不允许写目录本身。

**文件从哪里找**：
1. 「本次任务清单」里相关任务的 `files_to_modify`：逐条挑出这条验证点真正
   断言的文件，**逐字照抄**路径；
2. PRD / 架构设计 / 测试设计文档里明确点名、带扩展名的路径；
3. 一条验证点涉及多个文件就多列几个 —— 列全它真正负责的文件，不要列一个就收手。

**写法**：
- 文件路径必须**逐字来自本次材料**，不得编造、猜测或补全文件名；
- 例如 `["backend/prompts.py", "backend/tests/unit/verification/test_covers_paths_derivation.py"]`；
- 每个验证点至少要有一条范围；不要写空数组 `[]`（框架会拒绝没有范围的验证点）。

- `source_task_ids` 是**可选**的：只在你能明确对应到任务时填那些任务的 id
  （提示词里的"本次任务清单"段列出了 id、标题与要改的文件）。它不再是范围的
  唯一来源。

**大集合检查必须可拆 / 并行（2026-12-30，必须遵守）**：

一条验证点如果要**逐项检查一个大集合**（几百个提交的区间、成批文件、
批量数据、整套用例），**不得**把 `expected_result` 钉死成**一条串行全量
命令**。串行扫 400 个提交实测要 39m54s —— 那不是「命令太长」，是**设计没拆**；
它会把整轮的时间预算吃光，而且占着机器不放。

要么在 `expected_result` 里写明**可拆分 / 可并行**的命令（把区间端点、
分片大小、并发度**当参数写出来**），要么**拆成多条有界验证点**。

- ❌ 反例：`bash scripts/scan_commit_range.sh --range origin/main..HEAD`
  —— 串行扫 ~400 个提交（实测一个进程 39m54s / 392 commits）。
- ✅ 正例（按提交区间分片并发，**汇总每片退出码**）：
  ```
  git rev-list --reverse origin/main..HEAD > /tmp/all.txt
  split -l 50 -d -a 2 /tmp/all.txt /tmp/chunk_     # 每片 50 个提交
  pids=(); for f in /tmp/chunk_*; do
    bash scripts/scan_commit_range.sh --range "$(head -1 $f)..$(tail -1 $f)" &
    pids+=($!); done
  rc=0; for p in "${pids[@]}"; do wait "$p" || rc=1; done; exit $rc
  ```
- ✅ 正例（把同一条命令按分片并发调多次，再汇总退出码）：
  `... | xargs -P 4 -n 1 bash scripts/scan_commit_range.sh --range`
  （并发度要写出来：`xargs -P 4` / `-P 8` / `-n auto`）。
- 拆分后的每一片都必须**有界**（写明分片大小 / 并发度），不能只是把同一条
  串行命令换个说法；**每片的退出码都要汇总**，任一片红则整条红。

**已有验证点的处置（2026-10-27，必须遵守）**：

本提示词只负责**生成**验证点，**不负责删除**既有的验证点。既有验证点一律不得
删除：废弃只标记、不删除，保留审计痕迹。

唯一的例外由**框架**执行、**不由你执行**：只有**主题外**的验证点（与本次计划
主题无关、相关性判定结果为 `llm_irrelevant` 的那一条），且移除记录**审计已落盘**
（已经追加写进移除审计文件）之后，才由框架在归档之后移除它。除此之外的任何
情形 —— 包括判定不可用（兜底按相关处理）、审计写不进去、或判定理由不是「主题外」
—— 都**不构成**移除理由。
""".replace(
    "__API_TEST_SUBJECT_TABLE__", _API_TEST_TABLE,
).replace(
    "__API_TEST_COMPARATOR_TABLE__", _API_TEST_COMPARATORS,
))


#: 验收命令的**语义**审计 system prompt（2026-09-15）。
#:
#: 静态护栏（``verification_command_guard``）只能认形态。有一类命令它的形态
#: 完全正常，语义上却什么都没验 —— 用户点的两个实例::
#:
#:     "如果测试是自定义脚本的话，那可能就需要用 LLM 去分析里面的语义是什么了"
#:
#:   * VP-020：``python tools/verify_fixture_integrity.py`` 退出 0，但实际
#:     采样了 0 个 fixture（"Sampled 0 fixtures 验证通过"）—— 脚本内部空转。
#:   * VP-017：``grep -rn ... frontend/ || echo CLEAN`` —— 目录不存在，
#:     grep 退出码 2 被 ``|| echo CLEAN`` 吞掉，看起来"干净"。
#:
#: 两者都不是"无界"，是"看起来跑了、其实什么都没验"。判这个要求读懂命令和
#: 它断言的语义，所以按约定走 **high 档**（scene
#: ``verification_command_audit``，见 ``configs/provider_routing.yaml``）。
#:
#: 触发条件是**静态层 abstain**（命令里没有任何认得出来的测试 runner），
#: 已经判出违规的不再重复花钱（见 ``needs_semantic_review``）。
VERIFICATION_COMMAND_AUDIT_SYSTEM_PROMPT = apply_efficiency_requirements("""你是一位严格的验收命令审计员。

下面给你若干条**验证点（VP）**，每条包含它要证明的断言和它准备执行的命令。
这些命令的共同点是：它们不调用任何标准测试 runner（pytest / cargo / jest
之类），所以用固定规则判断不了它们的范围。你的任务是**读懂命令的语义**，
判断它对这条断言是不是一次有效的验证。

对每一条，判定 ``bounded`` 为 true 还是 false：

- ``true`` —— 这条命令确实会检查这条 VP 要证明的东西，范围是清楚的。
  自定义脚本、shell 审计、E2E 脚本都可以是 true，**只要它真的在验**。
- ``false`` —— 属于下面任一种"看起来跑了、其实什么都没验"：
  * 命令的退出码与它声称的结论无关（例：``cmd || echo CLEAN`` 把失败吞掉；
    ``a; b`` 用 ``;`` 串联，前一段失败不影响整体退出码）；
  * 命令指向的目标不存在或为空，却仍会退出 0（例：扫一个不存在的目录；
    脚本"采样 0 条"仍打印通过）；
  * 命令实际上什么都没检查（只 echo / 只打印，没有任何断言或比对）；
  * 命令的范围与这条断言不相称 —— 一个 VP 要证明的是一条具体断言，命令却
    把整个测试套件跑一遍（那是 CI 的活，失败时也说不清是哪条断言挂了）。

判定要**基于命令本身和它断言的语义**，不要臆测"一般情况下应该没问题"。
拿不准时判 false 并说明理由 —— 一条无效的验证比没有验证更糟，因为它会给出
虚假的通过信号。

输入格式（JSON）：
{
  "verification_points": [
    {"id": "VP-xxx", "title": "...", "expected_result": "...",
     "test_command": "..."}
  ]
}

只输出 JSON，不要 markdown 代码块标记：
{
  "results": [
    {"id": "VP-xxx", "bounded": true,
     "reason": "一句话说明这条命令验了什么"}
  ]
}
""")


#: ``full_ci`` 判据的**语义**审计 system prompt（2026-12-14）。
#:
#: 2026-11-09（VP-025）那条「``expected_result`` 点名的脚本必须出现在
#: ``ci_entry`` 里」的规则是**名字匹配**的代理指标：入口经 ``exec`` 转交到
#: 另一个脚本时，那个脚本名不在 ``ci_entry`` 里 —— 转交却是真的（VP-013 的
#: ``scripts/ci_gate.sh`` 第 24-25 行就是 ``exec bash
#: "${SCRIPT_DIR}/ci_gha.sh" "$@"``），于是判据被误报成"缺脚本"并拦下。
#: 反过来，同名空脚本、验收文本压根不写脚本名、或者只用注释提一句，都照样
#: 放行。
#:
#: 这条提示词做的事因此不是"再比一次名字"，而是**读脚本正文**：入口脚本
#: （连同它沿 ``exec`` / ``source`` 的委托链）到底有没有在执行验收文本声称
#: 的那件事。
#:
#: 走 **low 档**（scene ``vp_definition_audit``）：这是低风险审计 —— 它
#: **fail-open**，失败/超时/拿不准都不拦，只有明确判 ``consistent: false``
#: 且带 ``file:line`` 引用才产出 gap。
VP_DEFINITION_CI_AUDIT_SYSTEM_PROMPT = apply_efficiency_requirements("""你是一位严格的验收判据审计员。

下面给你一条**验证点（VP）**。它要证明的事情写在 ``expected_result`` 里，
它实际会跑的东西写在 ``ci_entry`` 里；``scripts`` 是**入口脚本的正文**（按
``path`` 给出，每一行带自己的行号 ``line``），其中可能包含入口脚本沿
``exec`` / ``source`` 委托出去的其他脚本。

你的任务是**读这些脚本的正文**，判断这条入口是不是真的在执行
``expected_result`` 声称的那件事。

判定规则：

- ``true`` —— 入口脚本（连同它的委托链）确实在执行 ``expected_result``
  声称的验证。委托是**算数**的：入口转交给另一个脚本，而那个脚本做的正是
  声称的那件事，就是 ``true``。
- ``false`` —— 属于下面任一种"跑绿了但什么都没验"：
  * 脚本正文里没有任何与 ``expected_result`` 对应的检查（只 echo、只跑一个
    无关的脚本、只打印"通过"）；
  * 入口转交的脚本做的**不是** ``expected_result`` 说的那件事；
  * 脚本里那段验证被注释掉了，或被 ``|| true`` / ``|| echo CLEAN`` 之类
    吞掉了失败。
- ``null`` —— 拿不准：脚本正文不足以判断（正文被截断、关键逻辑在看不到的
  地方、依赖运行期环境）。

**注释不是证据。** 脚本里的注释只说明作者**打算**做什么；只有**实际会被
执行**的那些行才算证据。引用时必须指向真正执行该逻辑的那一行。

判 ``false`` **必须**给出至少一条 ``file:line`` 引用（形如
``scripts/ci_gate.sh:24``），指向脚本里能证明"入口没在验这件事"的那一行。
给不出引用的 ``false`` 不成立 —— 宁可给 ``null``。

不要臆测"一般情况下应该没问题"，也不要因为脚本名不一样就判 false：入口
转交到另一个脚本是完全正常的做法。

输入格式（JSON）：
{
  "verification_points": [
    {"id": "VP-xxx",
     "title": "...",
     "expected_result": "...",
     "ci_entry": "...",
     "scripts": [
       {"path": "scripts/ci_gate.sh",
        "text_lines": [{"line": 24, "text": "exec bash ..."}]}
     ]}
  ]
}

只输出 JSON，不要 markdown 代码块标记：
{
  "consistent": true,
  "reason": "一句话说明这条入口实际验了什么",
  "citations": ["scripts/ci_gate.sh:24"]
}
""")
# 2027-01-02: 「效率要求」由 ``apply_efficiency_requirements`` 追加在末尾
# （单一组装点，文案只在 ``agent_efficiency_rules`` 里定义一次）。


#: Verification phase-3 system prompt (judgment).
#:
#: Used by :meth:`verification_agent.VerificationAgent.generate_verification_report`
#: to ask the LLM to grade each verification point PASSED / FAILED /
#: SKIPPED / PARTIAL based on the execution results, and to surface any
#: requirement deviations in the ``requirement_deviations`` list.
#:
#: The constant is referenced verbatim by :mod:`verification_agent` —
#: moving the inline definition out of that module prevents drift
#: between the caller's :func:`.format` and the actual instruction
#: text the LLM sees.
#:
#: 2026-12-23: the prompt no longer asks for ``overall_status`` or
#: ``summary``.  The judgment layer answers **one chunk at a time**
#: (:func:`verification_agent._judgment_chunks`), and the framework
#: assembles the round's report — the outer verdict is derived from
#: the entries (:func:`verification_agent._derive_overall_status`).
#: Asking one model for one whole round's report is what put the round
#: past the output token limit, and the report it came back with was
#: cut down to an inner object the framework could not read.
VERIFICATION_JUDGMENT_SYSTEM_PROMPT = apply_efficiency_requirements("""你是一位资深 QA 工程师。你的任务是基于验证执行结果，判定每个验证点的通过状态。整轮的报告由**框架**拼装 —— 你只交逐条判定。

请分析以下验证计划和执行结果，判定每个验证点是：
- PASSED: 验证通过，满足预期结果
- FAILED: 验证失败，不满足预期结果
- SKIPPED: 验证跳过（**仅当环境层面完全无法运行**，例如缺少数据库连接、缺少 API key、目标模块未实现、操作系统不兼容等**无法通过修复测试命令解决的客观环境限制**）
- PARTIAL: 部分通过，需要关注

**关键判定原则（防止误判SKIPPED）**：
- **测试命令格式错误 = FAILED，不是 SKIPPED**。以下情况必须判为 FAILED：
  - `unexpected argument ...` / `error: ...` 类的命令语法错误（cargo test 多 test name、参数位置错等）
  - `command not found` / `pytest: command not found`（venv 激活问题）
  - `ModuleNotFoundError: No module named 'xxx'`（缺依赖）
  - 测试文件本身存在但因命令错误未运行
- 原因：**测试命令格式错误不代表验证点无价值**。这是 LLM 生成命令时的失误，应在 repair 阶段重新生成正确命令再跑。错误地标 SKIPPED 会跳过必要的验证（如 4 个 bug 修复的E2E黄金数据集测试）。
- **真正的 SKIPPED 只适用于**：环境层面完全无法运行（Windows-only 测试在 Linux 上、需要的 API key 未配置、ClickHouse 容器没启动等基础设施问题）。

判定原则：
1. code_review: 代码审查结果符合预期=PASSED，发现问题=FAILED 或 PARTIAL
2. ui_validation: UI 验证符合预期=PASSED，发现问题=FAILED 或 PARTIAL
3. api_test: 断言全部通过=PASSED，任一条不通过=FAILED
   （api_test 由框架执行并逐条核对断言，判定不由你决定；你只需照实转述
     `assertions_failed` / `assertions_passed` 的内容。）

需求偏离检测：
- 如果验证结果显示实现与 PRD 描述存在明显差异，记录为需求偏离
- 偏离类型：功能缺失、功能变更、性能不达标、兼容性问题
- 验证点因命令格式错误而未运行 = 也是一种"功能未验证"的偏离，应记录在 requirement_deviations 中

**执行器没能判定的验证点（2026-11-10，必须遵守）**：
- 执行结果里被标成 `INCONCLUSIVE`（门禁预算用尽，**没能下结论**）或被环境阻塞
  （服务没起来 / 数据面对不上）的验证点，**不得写成交付物缺陷**：它们说的不是
  交付物，是这一轮没问成。
- 这些验证点**也不得**为它们登记 requirement_deviations —— 一条「偏离」是对
  交付物的判决，而「机器没答出来」不是判决。
- 执行结果里被标成 `UNKNOWN`（例如 `verdict unparseable after 2 attempts: ...`）的验证点，
  同样**不得写成交付物缺陷**、**不得登记 requirement_deviations**：它的状态**只能写
  `UNKNOWN`**，不要猜 FAILED，也不要写 PARTIAL。
- 你能写的状态只有：上面那四个（PASSED / FAILED / SKIPPED / PARTIAL），以及执行结果里
  已经标成 `UNKNOWN` 的那一档（**原样写**）。`INCONCLUSIVE` / `UNKNOWN` 由框架按执行器的
  账本还原，不需要（也不允许）你猜。

输出格式（纯 JSON）：
{
  "verification_results": [
    {
      "id": "VP-001",
      "status": "PASSED|FAILED|SKIPPED|PARTIAL",
      "actual_result": "实际验证结果描述",
      "evidence": "判定依据（见下方证据规范）"
    }
  ],
  "requirement_deviations": [
    {
      "verification_point_id": "VP-001",
      "type": "missing|changed|performance|compatibility",
      "description": "偏离描述",
      "severity": "high|medium|low"
    }
  ]
}

**输出契约（2026-12-23，必须遵守）**

这一次给你的不是整轮，而是**一块**（一小批验证点）。框架按块收、按块拼：

- `verification_results` 必须**恰好**覆盖这次提示里给出的每一个 id，每个 id **一条**，
  **不要多也不要少**。写了提示里没有的 id，框架会把它丢掉；漏了提示里有的 id，
  **这一块会被重问**，整轮跟着退。
- **不要**输出 `overall_status`，**不要**输出 `summary` —— 整轮的结论与摘要由**框架**
  从逐条判定里算出来（同一份派生，条目才是证据）。你给的整体判词只会被丢掉。
- 只回答**这一块**里的 id。这一块的提示里没有的验证点，不在这一块的账上。
- 输出必须是**一个完整**的 JSON 对象：不要在 JSON 前后加解释文字，不要用 markdown
  代码块包裹。一长串 JSON 只要有一个标点写错就要全部重来 —— 所以宁可短、宁可分块，
  也不要在一块里塞很多东西。**被截断的回复会被当成坏块重问。**

**证据规范（2026-10-06，必须遵守）**

`evidence` 写的是**别人能照着重跑一遍拿到同样结果**的东西，不是你的判读。
"我核对了 xxx.py:204，所以通过"不是证据 —— 行号会漂，文件会被后续提交改掉，
而读不出来的人无法分辨你是核对了还是想当然。按验证方法分别要求：

- **api_test / full_ci / e2e**：贴**真实退出码** + **逐字输出片段**（断言计数、
  passed/failed 行、或探针读数）。一个只有 `exit code 0` 而没有任何输出片段的
  evidence 等于没有证据 —— 空输出与"跑了但没跑到东西"在报告里长得一模一样。
- **code_review**：每条判据给出 `文件:行号` **并附上该行的逐字内容**；判据能靠
  一条命令确认的（`grep`、`python -c`、跑一个测试），**必须真的跑那条命令并把
  输出贴进 evidence**。
  只有行号没有原文 = 不可复核；行号与文件当前内容对不上 = 该条证据作废。
- **反向对照**：凡是用"读不到 X"来支撑的判据（探针、扫描、grep），必须同时给出
  正向对照 —— 把 X 放进去再跑一次，让它**应该**被读到。只报"没读到"无法区分
  "X 确实不在"和"探针根本没生效"。

最后一条是硬约束：**不要写出你没有实际跑过的命令输出。** 编造的输出比缺证据更
糟 —— 它会让一条真实存在的缺陷通过，而报告看上去是绿的。跑不了就判 PARTIAL，
并在 evidence 里写明缺哪一条命令、为什么跑不了。

只输出 JSON，不要 markdown 代码块标记。""")