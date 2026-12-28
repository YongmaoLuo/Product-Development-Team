"""The prompts teach the lifecycle / trigger / cost rules.

Background
----------
Three defects of the "every line is right, the whole thing is wrong" family
reached the framework in the days before this file existed:

  * a merge audit recorded "reviewed at HEAD=<sha>", so every new merge
    moved HEAD and every historical merge was re-audited (and re-asked to
    the model) — the "already done" mark was keyed by ambient state
    instead of by the identity of the thing being checked;
  * a verdict was persisted without its ``instance`` field, so a restart
    re-ran everything — the new field was not copied by every write path;
  * a gate that could not tell passed instead of blocking — fail open
    where it should fail closed.

The fix is not a mechanism, it is three prompts: the executor's system
prompt (which decides how the code is written), the inline adversarial
self-check (which decides whether the code is allowed to land), and the
"no test_command" self-verification instruction (which decides what
evidence the executor has to paste).

What this module pins
---------------------
1. The **live** executor prompt — the object ``agent._execute_task_with_retry``
   actually sends (``ConfigRegistry.get('coding').executor_system_prompt``) —
   carries the four lifecycle rules.  The registry fallback
   (``DEFAULT_CODING_CONFIG``) carries them too: it is what runs when the
   YAML cannot be loaded, so a rule that lives in only one of the two
   places is a rule the model sees half the time.
2. The inline self-check prompt carries the four extra checks and maps a
   hit onto the value the judgement rules can act on.
3. The self-check prompt's JSON envelope is **unchanged** — the four
   fields, the ``high``/``medium``/``low`` enum — because
   ``agent._inline_spec_code_review`` parses exactly that shape.
4. A commandless task is asked for lifecycle evidence, and the question
   reaches the subagent through the real dispatch path.

The severity scale is inverted with respect to the field names: ``high``
means "severe deviation", ``low`` means "no deviation".  A lifecycle hit
is therefore recorded as ``code_quality = "high"`` — the value the
prompt's own rule 3 lets ``should_block`` act on.
"""

from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock


BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


#: The four lifecycle rules, as the markers that only the new rule can
#: produce.  Each one is a fact the prompt has to teach, not a wording:
#: the trigger key, the ambient state it must NOT be keyed by, the cost
#: bound, the replacement stop condition, every write path, the real
#: writer entry point, the fail direction, and the trigger/re-trigger
#: pair the report has to state.
EXECUTOR_MARKERS = (
    "immutable identity",          # the trigger key
    "current HEAD",                # the ambient state that must not key it
    "call cap",                    # the cost bound
    "stop condition",              # what replaces a removed cap
    "serializer",                  # every write path
    "real writer entry point",     # the test has to use it
    "fail CLOSED",                 # the fail direction
    "re-trigger condition",        # what the report has to state
)

#: The same four rules, in the self-check prompt's own words.
REVIEW_MARKERS = (
    "额外检查",       # the extra-checks section
    "触发键",         # the trigger key
    "幂等与成本",     # idempotence and cost
    "落库完整性",     # persistence completeness
    "fail closed",    # the fail direction
)


# ---------------------------------------------------------------------------
# 1. The executor prompt — both places that carry it
# ---------------------------------------------------------------------------


def _live_executor_prompt() -> str:
    """The prompt the executor actually runs.

    ``agent._execute_task_with_retry`` reads
    ``self.config.executor_system_prompt``, and ``self.config`` is
    ``ConfigRegistry.get('coding')`` — the YAML-assembled config, because
    ``config_registry._register_yaml_config()`` re-registers it at import
    time.  The registry fallback is the second place.
    """
    from config_registry import ConfigRegistry

    config = ConfigRegistry.get("coding")
    assert config is not None, "the 'coding' config must be registered"
    return config.executor_system_prompt


def _fallback_executor_prompt() -> str:
    """The prompt used when no domain config could be loaded."""
    from config_registry import DEFAULT_CODING_CONFIG

    return DEFAULT_CODING_CONFIG.executor_system_prompt


def test_live_executor_prompt_carries_the_lifecycle_rules():
    """The prompt the executor runs teaches the four lifecycle rules."""
    prompt = _live_executor_prompt()
    for marker in EXECUTOR_MARKERS:
        assert marker in prompt, (
            f"the live executor prompt must teach {marker!r} — the "
            "executor writes the gate / audit / cache / persisted record, "
            "so it is the only place that can get this right the first time"
        )


def test_registry_fallback_executor_prompt_carries_the_lifecycle_rules():
    """The fallback teaches them too.

    The fallback is what runs when the YAML cannot be loaded.  A rule that
    lives in only one of the two places is a rule the model sees half the
    time — and the half it does not see is the half where the gate is
    written.
    """
    prompt = _fallback_executor_prompt()
    for marker in EXECUTOR_MARKERS:
        assert marker in prompt, (
            f"the registry fallback executor prompt must teach {marker!r} "
            "as well — it is the prompt that runs when the YAML config "
            "cannot be loaded"
        )


def test_both_executor_prompts_agree_on_the_lifecycle_rules():
    """The two places carry the same rules — a drift guard.

    The existing scope rule is pinned the same way in
    ``test_executor_prompt_verification_scope.py``: the YAML prompt is the
    live one, the registry literal is the fallback, and an edit to only
    one of them is the silent way to ship a contract the model never sees.
    """
    live = _live_executor_prompt()
    fallback = _fallback_executor_prompt()
    for marker in EXECUTOR_MARKERS:
        assert (marker in live) == (marker in fallback), (
            f"{marker!r} is in one executor prompt but not the other — "
            "the live prompt and the fallback must teach the same rules"
        )


# ---------------------------------------------------------------------------
# 2. The inline adversarial self-check
# ---------------------------------------------------------------------------


def test_inline_review_prompt_carries_the_lifecycle_checks():
    """The self-check asks the four questions when the change touches one."""
    from framework.prompts import INLINE_SPEC_CODE_REVIEW_PROMPT

    prompt = INLINE_SPEC_CODE_REVIEW_PROMPT
    for marker in REVIEW_MARKERS:
        assert marker in prompt, (
            f"the inline self-check prompt must carry {marker!r} — this "
            "prompt is the adversarial pass that decides whether the change "
            "lands, so it is where a lifecycle defect has to be caught"
        )


def test_inline_review_prompt_maps_a_lifecycle_hit_onto_the_blocking_value():
    """A hit is recorded as ``code_quality = "high"``.

    The prompt's own rule 3 allows ``should_block = true`` only when
    ``spec_compliance`` or ``code_quality`` is ``high``, and rule 4 forces
    ``should_block = false`` otherwise.  ``high`` is therefore the value
    that lets a lifecycle hit block the commit, and the prompt says so
    out loud — including that ``low`` means "no deviation", so the
    direction cannot be read the other way round.
    """
    from framework.prompts import INLINE_SPEC_CODE_REVIEW_PROMPT

    prompt = INLINE_SPEC_CODE_REVIEW_PROMPT
    assert 'code_quality 记为 "high"' in prompt, (
        "a lifecycle hit must be recorded as code_quality == 'high' — that "
        "is the value the prompt's rule 3 lets should_block act on"
    )
    assert "high = 严重偏离、low = 无偏离" in prompt, (
        "the prompt must spell out that high = severe deviation and low = "
        "no deviation, otherwise the severity direction is ambiguous"
    )
    assert "reason 必须点名命中的那一条" in prompt, (
        "the prompt must require the reason to name the check that hit, so "
        "the failure a reader sees points at the defect"
    )


def test_inline_review_prompt_keeps_the_json_envelope():
    """The envelope the parser reads is unchanged.

    ``agent._inline_spec_code_review`` parses exactly four keys with a
    three-value severity scale.  Adding checks to the prompt must not
    touch that shape.
    """
    from framework.prompts import INLINE_SPEC_CODE_REVIEW_PROMPT

    prompt = INLINE_SPEC_CODE_REVIEW_PROMPT
    start = prompt.index("{{")
    end = prompt.index("}}", start)
    schema = prompt[start + 2 : end]
    keys = set(re.findall(r'"([a-z_]+)":', schema))
    assert keys == {
        "spec_compliance",
        "code_quality",
        "should_block",
        "reason",
    }, f"the JSON envelope changed: {sorted(keys)}"
    assert schema.count('"high" | "medium" | "low"') == 2, (
        "both severity fields keep the high/medium/low scale"
    )
    rendered = prompt.format(task_desc="TASK", git_diff_stat="STAT")
    assert "{task_desc}" not in rendered
    assert "{git_diff_stat}" not in rendered


def test_agent_sends_the_prompt_that_was_pinned():
    """The agent sends the constant this module pins.

    A copy of the prompt inside ``agent.py`` would drift, and the drift
    would be invisible: the review would ask the old questions.
    """
    import agent
    from framework.prompts import INLINE_SPEC_CODE_REVIEW_PROMPT

    assert (
        agent.INLINE_SPEC_CODE_REVIEW_PROMPT == INLINE_SPEC_CODE_REVIEW_PROMPT
    ), "agent must send the very prompt the contract pins"


# ---------------------------------------------------------------------------
# 3. The commandless task's self-verification instruction
# ---------------------------------------------------------------------------


def _make_agent():
    """An ``AutonomousAgent`` skeleton wired so the dispatch happens.

    Mirrors the harness in ``test_audit_veto_gates_completion.py``: the
    gates around the dispatch are neutralised, so the only thing left to
    observe is the prompt the executor actually sent.
    """
    from agent import AutonomousAgent

    agent = AutonomousAgent.__new__(AutonomousAgent)
    agent.project_dir = Path("/tmp")
    agent.subagent_cfg = None
    agent.logger = MagicMock()
    agent.config = MagicMock()
    agent.config.executor_system_prompt = "fake prompt"
    agent.executor = MagicMock()
    agent.executor.had_previous_timeout.return_value = False
    agent.retry_manager = MagicMock()
    agent.retry_manager.get_retry_prompt_modifier.return_value = ""
    agent.task_manager = MagicMock()
    agent.task_manager.tasks_file = (
        Path(tempfile.mkdtemp(prefix="pdt-lifecycle-prompt-")) / "tasks.json"
    )
    agent.plan_id = "pdt-lifecycle-prompt"
    agent.rollback_manager = MagicMock()
    agent._session_task_completed_counts = {}
    agent.git_manager = MagicMock()
    agent.git_manager.get_changed_files.return_value = []
    agent.git_manager.get_diff.return_value = ""
    agent.coding_tool = MagicMock()
    agent.coding_tool.query.return_value = (
        "Inspected the workspace.\nTEST_RESULT: PASSED"
    )
    agent._preflight_test_command_skip = MagicMock(return_value=False)
    agent._parse_test_result = MagicMock(return_value=(True, ""))
    agent._cross_verify_test_result = MagicMock(return_value=(True, ""))
    agent._task_declared_files_exist = MagicMock(return_value=True)
    agent._get_git_diff_stat_for_review = MagicMock(return_value="")
    agent._refine_after_failure = MagicMock()
    agent._persist_task_status = MagicMock()
    agent._commit_task_changes = MagicMock()
    agent._audit_task_second_pass = MagicMock(return_value=(True, ""))
    return agent


def _make_task(test_command: str = ""):
    from task import SubTask

    return SubTask(
        id="repair-r1-07",
        title="修复：门禁按 HEAD 判定已做过",
        description="【失败证据】每次换 HEAD 都会重跑全量审计。",
        test_command=test_command,
        files_to_modify=[],
        verification_only=True,
    )


def _execution_prompts(agent) -> list[str]:
    """Every prompt the executor sent on the ``execution`` scene."""
    return [
        call.args[0]
        for call in agent.coding_tool.query.call_args_list
        if call.kwargs.get("scene") == "execution"
    ]


def test_commandless_task_must_prove_the_lifecycle_claim():
    """A task with no ``test_command`` is asked for lifecycle evidence.

    The self-verification branch is the only place where a commandless
    task can be made to prove anything, so the lifecycle question has to
    live in it: a change to a gate / cache / persisted field has to come
    with evidence that the same input does not repeat the expensive work
    or that the field really lands in the store.
    """
    agent = _make_agent()
    task = _make_task(test_command="")

    agent._execute_task_with_retry(task, max_retries=1)

    prompts = _execution_prompts(agent)
    assert prompts, "the executor never dispatched a subagent"
    prompt = prompts[0]
    assert "This task has NO test_command" in prompt
    assert "gate / audit / loop / cache / persisted" in prompt, (
        "the self-verification list must ask for lifecycle evidence when "
        "the change touches a gate / audit / loop / cache / persisted field"
    )
    assert "no second model call" in prompt, (
        "the evidence asked for must be the 'the same input does not "
        "repeat the expensive work' half"
    )
    assert "real write path" in prompt, (
        "the evidence asked for must be the 'the field really lands in the "
        "store' half"
    )
