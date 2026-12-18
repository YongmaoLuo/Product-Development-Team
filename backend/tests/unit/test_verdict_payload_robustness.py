"""Verdict payloads that arrive wrapped, garbled, or both.

Two shapes are pinned here, both taken from a real verification round
(the VP-076 round of plan ``20261202-perpetual-mock-1``):

1. the verdict JSON carries one escape sequence JSON does not define —
   a backslash in front of a backtick, written by a model that answers
   in Markdown — so the document does not decode at all, and the round
   records "verdict unparseable" for a verdict the model did give;
2. the verdict JSON arrives wrapped in a one-element array, which the
   parse layer used to refuse with "top-level JSON must be an object,
   got list".

The fixture below is the sub-agent's final message, archived
verbatim. Two edits are made to it, and they touch nothing the parser
sees: the local home path in the last evidence item, and the name of
the project the reply talks about — one names no machine here, the
other is on the operator's list of names this repository does not
publish.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from utils.json_repair import parse_llm_json  # noqa: E402
from verification_subagent import (  # noqa: E402
    VERDICT_UNKNOWN,
    VerificationSubAgent,
    VerdictParseError,
    parse_verdict_to_dataclass,
)


#: The verification point the round ran. Its own text is this file's
#: — the payload under test is the reply, not the point.
VP_NODE = {
    "id": "VP-076",
    "title": "the write-method guard is neither vacuous nor narrow",
    "verification_method": "code_review",
    "expected_result": "the guard fails when a write method is dropped",
}


#: The final message of the sub-agent that ran the VP-076 round: a line
#: of prose, a ```json fence, and the verdict object — whose ``reasons``
#: carry one escape sequence JSON does not define (a backslash in front
#: of a backtick, inside the sample string the model quoted).
#:
#: The literal ends on the closing fence, so the text here is the
#: archived reply apart from the two redactions named above.
VP076_REPLY = r"""All checks complete. The repository tree is unmodified (only the pre-existing `tsconfig.json` change remains), all 23 citations resolve, and every acceptance criterion is backed by a live — not vacuous — assertion.

```json
{"verdict": "PASSED", "reasons": ["判据① 满足：`test_guard_covers_every_write_method` 存在于 the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:1029，两条非空转断言都在位 —— 第 1051 行 `).toBeGreaterThanOrEqual(1);`（一个导出写方法都没解析出来 = 守卫空转 → 判红）与第 1056 行 `).toBe(declared);`（声明 N 个只判定 M 个 = 解析漏一个 → 判红），配套注释在 1047 行（守卫在空转）与 1052 行（解析漏了一个）。两条断言均为**活断言**：突变体 M2（exportedWriteMethods 恒返回 []）让 >=1 断言变红，报 `expected 0 to be greater than or equal to 1`；突变体 M3（解析器丢掉 DELETE、只留 POST）让 toBe(declared) 变红，报 `声明了 2 个导出写方法，只判定到 1 个：.../runs/route.ts:POST: expected 1 to be 2`。declared 由 1040 行 `declared += writeMethods(maskLiterals(source)).length` 独立统计，与 analyzed 走的 exportedWriteMethods 解析器（561 行）互为对照，M3 证明两者不是同一路径。", "判据② 满足：两个负控用例都还在，未被摘掉 —— `test_marker_detector_catches_fabrication` 在第 780 行、`test_guard_detectors_flag_fabricated_routes` 在第 900 行。喂给检测器的是 spec 内嵌的伪造样本字符串而非真实路由源码：负控 1 的样本是 783 行的模板字面量 `const fabricated = \``（内容见 784 行 `function nextRand() { return Math.random(); }`），负控 2 的 6 处 `analyzeWriteMethods(...)`（903 / 927 / 948 / 960 / 982 / 1003 行）全部喂内嵌模板字面量；对 780–806 与 900–1027 两段函数体做 grep，`readFileSync` / `APP_DIR` / `collectTsFiles` / `LIB_CLIENT` 零命中。负控仍然可证伪：M1（fabricatedMarkers 恒返回 []）让负控 1 变红，报 `expected [] to deeply equal [ 'demo_', 'math.random', …(3) ]`；M4（hardcodedSuccessStatus 恒 false）让负控 2 变红，报 `expected false to be true`。marker 扫描范围未扩大到 tests/：813 行 `const targets = [...collectTsFiles(APP_DIR), LIB_CLIENT];` 的两个根分别是 52 行 `app/api/backtest` 与 55 行 `lib/api/backtest.ts`，运行时探针实测 `markerTargets=13 markerTargetsUnderTests=0`；M5（人为把扫描范围扩到 tests/）证实一旦扩大 spec 内嵌样例就自红，报 `expected [ 'mulberry32', 'nextrand', …(4) ] to deeply equal []`。", "判据③ 满足（仓库实测）：app/api/backtest/** 下恰好 9 个 route.ts（find 列出 batches/reports/[id]/reports/runs/[id]/results/runs/[id]/trades/runs/strategies/[name]/strategies 共 9 个）；全树 grep `export\\s+(async\\s+)?(function|const)\\s+(POST|PATCH|PUT|DELETE)\\b` 只命中 2 处，正是 VP 点名的两个 —— the-frontend-repo/app/api/backtest/runs/route.ts:169 `export async function POST(request: NextRequest): Promise<NextResponse> {` 与 the-frontend-repo/app/api/backtest/strategies/[name]/route.ts:111 `export async function DELETE(`。运行时探针实测 `routeFiles=9 declared=2 analyzed=2`，covered 恰为这两处（runs/route.ts:POST 与 strategies/[name]/route.ts:DELETE），即 analyzed = declared = 2，两者都被判定到；且两者的判定内容是实质性的（POST：proxies=true / upstreamVars=[upstream] / readsUpstreamBody=true / usesUpstreamStatus=true / hardcodedSuccessStatus=false / localSuccessEnvelope=false / metricMarkers=[]；DELETE 同理，upstreamVars=[upstreamResp]），不是空过。", "对抗性自检 — 假设 1「两条断言在位但空转，是摆设」：被 M2（解析器恒空 → >=1 断言红，expected 0 to be greater than or equal to 1）与 M3（解析器漏掉 DELETE → toBe(declared) 红，expected 1 to be 2）分别反驳。假设 2「负控被摘掉或只剩 it() 空壳」：被两个 it() 标题仍在 780/900 行 + M1 让负控 1 红 + M4 让负控 2 红 + M2 让负控 2 的 `expect(directPost).toBeDefined()` 红（expected undefined to be defined）反驳。假设 3「负控其实喂的是真实路由源码，退化成『真实仓库恰好干净』的空转检查」：被 780–806 与 900–1027 段内 readFileSync/APP_DIR/collectTsFiles/LIB_CLIENT 零命中、6 处 analyzeWriteMethods 全部为内嵌模板字面量反驳。假设 4「marker 扫描范围已被扩大到 tests/，spec 内嵌违规样例会自红」：被 spec:813/52/55 静态读取 + 运行时 markerTargetsUnderTests=0 + M5 实测自红反驳。假设 5「真正被 CI 执行的是同名另一个 spec（诱饵文件）」：被全仓 find（排除 node_modules）只命中 1 个 backtest-no-fabricated-results* 文件反驳。假设 6「9 个 route.ts 里有第 3 个写方法而守卫漏判」：被全树 grep 只命中 2 处 + declared=2/analyzed=2/covered 恰为该 2 处反驳。假设 7「测试被 skip / only / xit / todo 空转」：被对 `.skip|.only|xit(|xdescribe|.todo` 的 grep 退出码 1（零命中）+ 基线 8 passed 全绿（Test Files 1 passed / Tests 8 passed）反驳。", "写入边界遵守：所有探针、突变体、日志均建在 scratch 根 /var/folders/4w/nt19ql0d1y731n4zz_9pv60m0000gn/T/pdt-vp-scratch-cxz8f80_/VP-076-probe/（app / lib / node_modules 以符号链接指向真实目录，spec 为副本并追加 probe 用例），仓库内零写入 —— 验证后 git status --porcelain 仍只有会话开始时即存在的 ` M the-frontend-repo/tsconfig.json`，对 spec 文件的 git diff 为空。证据落盘：plan 目录 vp_artifacts/VP-076/citations.json（23 条，全部经「读文件 + 归一化空白 + 单行比对」校验可解析，0 条不可解析）与 evidence-summary.md；副本同步到 .pdt/evidence/20261202-perpetual-mock-1/vp_artifacts/VP-076/（baseline_vitest_run.txt、probe_runtime_values.txt、mutant_M1..M5.txt、probe.spec.ts）。"], "evidence": ["the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:1029 → `  it('test_guard_covers_every_write_method: 守卫覆盖到每一个导出的写方法', () => {`", "the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:1051 → `    ).toBeGreaterThanOrEqual(1);`", "the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:1056 → `    ).toBe(declared);`", "the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:1040 → `      declared += writeMethods(maskLiterals(source)).length;`", "the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:561 → `function exportedWriteMethods(`", "the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:780 → `  it('test_marker_detector_catches_fabrication: 检测器本身能命中伪造样本', () => {`", "the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:790 → `    expect(fabricatedMarkers(fabricated).sort()).toEqual([`", "the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:900 → `  it('test_guard_detectors_flag_fabricated_routes: 检测器能抓住在进程内造结果的写路由（负控）', () => {`", "the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:948 → `      analyzeWriteMethods('export const POST = 42;', '负控 3'),`", "the-frontend-repo/tests/unit/backtest-no-fabricated-results.spec.ts:813 → `    const targets = [...collectTsFiles(APP_DIR), LIB_CLIENT];`", "the-frontend-repo/app/api/backtest/runs/route.ts:169 → `export async function POST(request: NextRequest): Promise<NextResponse> {`", "the-frontend-repo/app/api/backtest/strategies/[name]/route.ts:111 → `export async function DELETE(`", "基线实跑（未改动真实仓库）：`cd the-frontend-repo && npx vitest run tests/unit/backtest-no-fabricated-results.spec.ts --reporter=verbose` → Test Files 1 passed (1) / Tests 8 passed (8)，全部 8 个 it() 均 ✓（含两个负控与 test_guard_covers_every_write_method）", "运行时探针（scratch 镜像树 + 追加 probe 用例）：`PROBE routeFiles=9 declared=2 analyzed=2 covered=[\"fe/app/api/backtest/runs/route.ts:POST\",\"fe/app/api/backtest/strategies/[name]/route.ts:DELETE\"] markerTargets=13 markerTargetsUnderTests=0`", "运行时探针逐条判定：POST 与 DELETE 两个真实写方法 verdicts 均为 proxies=true / readsUpstreamBody=true / usesUpstreamStatus=true / hardcodedSuccessStatus=false / localSuccessEnvelope=false / metricMarkers=[]", "突变负控 M1（fabricatedMarkers 恒 []）：`× test_marker_detector_catches_fabrication` → AssertionError: expected [] to deeply equal [ 'demo_', 'math.random', …(3) ]（Tests 1 failed | 8 passed）", "突变负控 M2（exportedWriteMethods 恒 []）：`× test_guard_covers_every_write_method` → expected 0 to be greater than or equal to 1；同批 `× test_guard_detectors_flag_fabricated_routes` → expected undefined to be defined（Tests 2 failed | 7 passed）", "突变负控 M3（解析器漏掉 DELETE）：`× test_guard_covers_every_write_method` → 声明了 2 个导出写方法，只判定到 1 个：fe/app/api/backtest/runs/route.ts:POST: expected 1 to be 2（Tests 1 failed | 8 passed）", "突变负控 M4（hardcodedSuccessStatus 恒 false）：`× test_guard_detectors_flag_fabricated_routes` → expected false to be true（Tests 1 failed | 8 passed）", "突变负控 M5（marker 扫描范围扩到 tests/）：`× test_no_fabricated_markers_in_backtest_sources` → expected [ 'mulberry32', 'nextrand', …(4) ] to deeply equal []", "证据文件（staged）：.pdt/evidence/20261202-perpetual-mock-1/vp_artifacts/VP-076/{baseline_vitest_run.txt, probe_runtime_values.txt, mutant_M1.txt … mutant_M5.txt, probe.spec.ts, citations.json, evidence-summary.md}", "citations.json 自校验：23 条引用全部通过「读取文件 → 归一化空白 → 单行精确比对」，unresolvable=0，且 file 路径全部相对项目根 /Users/example/Documents/1-Gitee/perpetual-worktrees/backtest-strategy"]}
```"""


# ---------------------------------------------------------------------------
# 1. 非法转义：文档整体解不开（判定被记成「无法解析」）
# ---------------------------------------------------------------------------


def test_the_vp076_reply_parses_to_the_verdict_object():
    """The reply decodes to the verdict object, not to a prose array.

    Before the repair the document carried one illegal escape, so no
    ``{`` position decoded and the locator fell through to the literal
    ``[]`` in the prose — the round then recorded "verdict unparseable"
    for a verdict the model had answered.
    """
    parsed = parse_llm_json(VP076_REPLY)

    assert isinstance(parsed, dict), (
        f"the reply must decode to the verdict object; got {type(parsed).__name__}"
    )
    assert parsed["verdict"] == "PASSED"
    assert isinstance(parsed["reasons"], list)
    assert isinstance(parsed["evidence"], list)


def test_the_vp076_reply_reaches_the_verdict_dataclass():
    """The production path: parse the reply, re-serialise it, read it.

    This is the chain the sub-agent runs — the coding tool parses the
    reply, the sub-agent re-serialises what it got, and the verdict
    parser reads that string.
    """
    parsed = parse_llm_json(VP076_REPLY)

    verdict = parse_verdict_to_dataclass(json.dumps(parsed))

    assert verdict.verdict == "PASSED"
    assert verdict.evidence
    assert verdict.failure_class == "", (
        "a passed verdict has no failure to classify"
    )


def test_only_the_illegal_escape_is_dropped():
    """The backtick survives; the backslash in front of it does not.

    Everything else the model wrote is carried through unchanged —
    including the escaped backslashes and escaped quotes the reply
    also holds.
    """
    parsed = parse_llm_json(VP076_REPLY)

    joined = " ".join(parsed["reasons"])
    assert "`const fabricated = `" in joined, (
        f"the quoted sample must survive the cleaning; got {joined!r}"
    )
    assert "\\`" not in joined, (
        "the backslash of the illegal escape must be gone; got "
        f"{joined!r}"
    )
    # The legal escapes are untouched: an escaped backslash stays one
    # backslash, and an escaped quote stays a quote inside the string.
    assert "\\s" in joined, (
        f"an escaped backslash must survive as one backslash; got {joined!r}"
    )


# ---------------------------------------------------------------------------
# 2. 活路径：子 agent 自己的 attempt 循环
# ---------------------------------------------------------------------------


class _ScriptedCodingTool:
    """A coding tool that answers with the archived reply.

    ``query_json`` is where the real tool parses the model's text —
    ``coding_tool`` hands the reply to ``parse_llm_json`` — so the
    scripted tool parses it the same way. A tool that handed the
    parsed verdict in directly would skip the very step that failed.
    """

    def __init__(self, reply: str) -> None:
        self._reply = reply
        self.calls = 0

    def query_json(self, prompt=None, system_instruction=None, timeout=None):
        self.calls += 1
        return parse_llm_json(self._reply)


@pytest.mark.asyncio
async def test_the_vp076_reply_reaches_the_live_subagent_path(tmp_path):
    """The sub-agent's own attempt loop reads the reply as a verdict.

    This is the path the incident took: the tool parses the reply,
    the sub-agent re-serialises what it got, and the verdict parser
    reads that string. Before the repair the reply parsed to the
    prose array, the attempt was retried, the budget ran out and the
    round recorded ``UNKNOWN`` — for a verdict the model had given.
    """
    tool = _ScriptedCodingTool(VP076_REPLY)
    sub = VerificationSubAgent(method="code_review", max_retries=1)

    verdict = await sub._self_heal_loop(
        vp_node=VP_NODE,
        coding_tool=tool,
        settings_path=str(tmp_path / "settings.json"),
        log_path=str(tmp_path / "vp.log"),
        project_dir=None,
    )

    assert tool.calls == 1, (
        f"the reply is readable, so the attempt must not be spent twice; "
        f"the tool was called {tool.calls} times"
    )
    assert verdict.verdict == "PASSED", (
        f"the round must record the verdict the model gave; got "
        f"{verdict.verdict!r}"
    )
    assert verdict.verdict != VERDICT_UNKNOWN, (
        "a readable verdict must not be recorded as 'verdict unavailable'"
    )
    assert verdict.evidence, "the verdict must carry its evidence"


# ---------------------------------------------------------------------------
# 3. 顶层数组：包了一层也认
# ---------------------------------------------------------------------------


def test_a_one_element_array_is_read_as_the_object_it_wraps():
    """A wrapped verdict is the verdict: the wrapper says nothing."""
    payload = json.dumps(
        [
            {
                "verdict": "PASSED",
                "reasons": ["the public API is reachable"],
                "evidence": ["src/pkg/__init__.py:12"],
            }
        ]
    )

    verdict = parse_verdict_to_dataclass(payload)

    assert verdict.verdict == "PASSED"
    assert verdict.reasons == ["the public API is reachable"]
    assert verdict.evidence == ["src/pkg/__init__.py:12"]


def test_a_wrapped_failed_verdict_keeps_its_failure_class():
    """The wrapper does not change what the payload says about itself."""
    payload = json.dumps(
        [
            {
                "verdict": "FAILED",
                "reasons": ["the module does not export the writer"],
                "evidence": ["src/pkg/writer.py:40"],
                "failure_class": "deliverable",
                "failure_class_source": "claimed",
            }
        ]
    )

    verdict = parse_verdict_to_dataclass(payload)

    assert verdict.verdict == "FAILED"
    assert verdict.failure_class == "deliverable"
    assert verdict.failure_class_source == "claimed"


def test_an_empty_array_is_still_refused():
    """An empty array says nothing — there is no verdict in it."""
    with pytest.raises(VerdictParseError) as excinfo:
        parse_verdict_to_dataclass("[]")

    assert "top-level JSON must be an object, got list" in str(excinfo.value)


def test_several_objects_are_still_refused():
    """Which one to believe is not ours to guess."""
    payload = json.dumps(
        [
            {"verdict": "PASSED", "reasons": [], "evidence": []},
            {"verdict": "FAILED", "reasons": [], "evidence": []},
        ]
    )

    with pytest.raises(VerdictParseError) as excinfo:
        parse_verdict_to_dataclass(payload)

    assert "top-level JSON must be an object, got list" in str(excinfo.value)


def test_an_array_of_scalars_is_still_refused():
    """An array whose element is not an object is not a verdict."""
    with pytest.raises(VerdictParseError) as excinfo:
        parse_verdict_to_dataclass('["PASSED"]')

    assert "top-level JSON must be an object, got list" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 4. 包一层不等于放宽：字段校验原样
# ---------------------------------------------------------------------------


def test_the_unwrapped_object_still_needs_its_evidence():
    """``evidence`` is still required — the wrapper buys nothing."""
    with pytest.raises(VerdictParseError) as excinfo:
        parse_verdict_to_dataclass(json.dumps([{"verdict": "PASSED"}]))

    assert "missing required field: 'evidence'" in str(excinfo.value)


def test_the_unwrapped_object_still_meets_the_verdict_vocabulary():
    """The closed vocabulary is not widened by the wrapper."""
    with pytest.raises(VerdictParseError) as excinfo:
        parse_verdict_to_dataclass(
            json.dumps([{"verdict": "MAYBE", "reasons": [], "evidence": []}])
        )

    assert "verdict must be 'PASSED' or 'FAILED'" in str(excinfo.value)


def test_the_unwrapped_object_still_needs_a_reasons_list():
    """A ``reasons`` field of the wrong type is still a rejection."""
    with pytest.raises(VerdictParseError) as excinfo:
        parse_verdict_to_dataclass(
            json.dumps([{"verdict": "PASSED", "reasons": "none", "evidence": []}])
        )

    assert "'reasons' must be a list" in str(excinfo.value)
