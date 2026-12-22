"""The three exits that used to end a plan without asking anybody.

2026-12-05 — the 4-VP incident. Four verification points failed. The repair
model answered with 2 ``tasks`` + 2 ``escalations``; the framework parsed
that as zero usable tasks, raised ``RepairGenerationError``, retried the
next round, the subprocess crashed, and the plan failed. **Not one HITL
decision was created at any point.**

The gaps closed here, and what each test pins:

1. A repair generation that ANSWERED with nothing usable
   (``kind="empty_parse"``) asks a human immediately. A generation whose
   CALL broke (``kind="call_failed"``) keeps today's retry behaviour —
   that one is transient and another round may well succeed.
2. The ``failures_without_repair_tasks`` dead end — documented as "handed
   to a human", implemented as a bare ``loop_stopped`` write — asks.
3. Model content that never became a repair task is put to a human. The
   prompt's schema is ``{"tasks": [...]}`` and nothing else, so a reply can
   carry content the framework has no word for — an invented ``escalations``
   list, an unknown top-level key, a ``tasks`` row the parser refuses, a
   reply that is not JSON. **None of it is dropped**: content naming one
   failed point becomes that point's question, content naming none becomes
   one plan-level question, and every question quotes the model's own words.

Plus the budget-exhausted tail, and fail-open everywhere: a decision that
cannot be created must not take the plan down.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from repair_generator import (  # noqa: E402
    MAX_UNUSABLE_CONTENT_CHARS,
    RepairGenerationError,
    RepairTaskGenerator,
    _unusable_repair_content,
)
from verification.orchestrator import (  # noqa: E402
    REPAIR_UNUSABLE_DEFAULT_OPTION,
    REPAIR_UNUSABLE_OPTIONS,
    VERIFICATION_DECISION_SOURCE,
    VerificationOrchestrator,
)
import server  # noqa: E402,F401  — imported first: verification_loop
# reaches back into server at import time, so importing it directly first
# trips a circular import.
import verification_loop  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def orchestrator(tmp_path, monkeypatch):
    """A verification orchestrator with its two heavy deps replaced."""
    plan_dir = tmp_path / "plan-20261205"
    plan_dir.mkdir()
    monkeypatch.setattr(
        "verification.orchestrator.VerificationAgent",
        lambda *args, **kwargs: Mock(),
    )
    monkeypatch.setattr(
        "verification.orchestrator.RepairTaskGenerator",
        lambda *args, **kwargs: Mock(),
    )
    return VerificationOrchestrator(plan_dir=plan_dir, project_dir=tmp_path)


class _DecisionSpy:
    """Stand-in for ``hitl.service.create_decision``.

    Records every request handed to it and answers a known id, so a test
    can assert both "a question was asked" and "what exactly it asked".
    """

    def __init__(self, decision_id="DEC-EXIT"):
        self.requests = []
        self._decision_id = decision_id

    def __call__(self, request, plan_dir, *args, **kwargs):
        self.requests.append(request)
        return SimpleNamespace(decision_id=self._decision_id)


@pytest.fixture
def spy(monkeypatch):
    _spy = _DecisionSpy()
    monkeypatch.setattr("hitl.service.create_decision", _spy)
    return _spy


class _ScriptedTool:
    def __init__(self, exc=None, reply=None):
        self.calls = 0
        self._exc = exc
        self._reply = reply

    def query_json(self, **kwargs):
        self.calls += 1
        if self._exc is not None:
            raise self._exc
        return self._reply


def _failed_vp(vp_id):
    return {
        "id": vp_id,
        "title": f"failure {vp_id}",
        "priority": "high",
        "actual_result": "assert 0 == 1",
        "evidence": "tests/test_x.py::test_y",
    }


def _generator(tmp_path, tool):
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    return RepairTaskGenerator(tool, plan_dir, project_dir)


# ---------------------------------------------------------------------------
# 1 — the two failure shapes must be told apart
# ---------------------------------------------------------------------------


def test_empty_parse_is_marked_as_structural(tmp_path):
    """The model ANSWERED and the answer held nothing usable.

    That is not a transient fault, so the error has to say so — the caller
    keys the whole "ask a human now" decision off this one field.
    """
    gen = _generator(tmp_path, _ScriptedTool(reply={"tasks": []}))

    with pytest.raises(RepairGenerationError) as excinfo:
        gen.generate_repair_contents([_failed_vp("VP-036")], round_number=2)

    assert excinfo.value.kind == "empty_parse"
    assert excinfo.value.failed_vp_ids == ["VP-036"]


def test_call_failure_stays_transient(tmp_path):
    """The LLM call itself broke — keep the retry semantics unchanged."""
    gen = _generator(tmp_path, _ScriptedTool(exc=TimeoutError("hard timeout")))

    with pytest.raises(RepairGenerationError) as excinfo:
        gen.generate_repair_contents([_failed_vp("VP-021")], round_number=1)

    assert excinfo.value.kind == "call_failed"


def test_usable_reply_raises_nothing(tmp_path):
    """Negative control: the happy path still returns content."""
    gen = _generator(tmp_path, _ScriptedTool(reply={"tasks": [{
        "failed_vp_id": "VP-021",
        "title": "fix it",
        "description": "do the thing",
        "acceptance_criteria": "test_x passes",
    }]}))

    contents = gen.generate_repair_contents([_failed_vp("VP-021")], 1)
    assert [c["failed_vp_id"] for c in contents] == ["VP-021"]


# ---------------------------------------------------------------------------
# 1 — the unusable-repair question
# ---------------------------------------------------------------------------


def test_unusable_repair_asks_a_human(orchestrator, spy):
    """A structural generation failure must reach the operator."""
    report = {"verification_results": [
        {"id": "VP-021", "status": "FAILED"},
        {"id": "VP-034", "status": "FAILED"},
    ]}

    decision_id = verification_loop._ask_human_about_unusable_repair(
        orchestrator, orchestrator.plan_dir, 3,
        {"repair_generation_error": "no usable task"}, report,
    )

    assert decision_id == "DEC-EXIT"
    assert len(spy.requests) == 1
    request = spy.requests[0]

    assert request.plan_id == orchestrator.plan_dir.name
    assert request.source == VERIFICATION_DECISION_SOURCE
    assert request.round == 3
    # The question has to name the failed points — "generation failed" on
    # its own tells the operator nothing about what is at stake.
    assert "VP-021" in request.question and "VP-034" in request.question
    # All four ways out are on the table.
    assert request.options == list(REPAIR_UNUSABLE_OPTIONS)
    assert set(request.options) >= {
        "retry_generation", "human_supplies_repair_tasks",
        "void_vps_and_add_equivalent", "terminate_plan",
    }
    assert request.default_option == REPAIR_UNUSABLE_DEFAULT_OPTION
    assert request.default_option in request.options


def test_unusable_repair_question_invents_no_raw_reply_path(orchestrator, spy):
    """The reply is not persisted anywhere, so no path may be named.

    Pointing an operator at a file that was never written sends them
    looking for evidence that does not exist.
    """
    verification_loop._ask_human_about_unusable_repair(
        orchestrator, orchestrator.plan_dir, 1, {}, None,
    )
    question = spy.requests[0].question
    assert ".json" not in question
    assert "/" not in question


def test_unusable_repair_is_fail_open(orchestrator, monkeypatch):
    """A decision that cannot be created must not take the round down."""
    def _boom(*args, **kwargs):
        raise RuntimeError("decision store is down")

    monkeypatch.setattr("hitl.service.create_decision", _boom)

    assert verification_loop._ask_human_about_unusable_repair(
        orchestrator, orchestrator.plan_dir, 1, {}, None,
    ) == ""


def test_unusable_repair_without_orchestrator_asks_nothing():
    """No asker, no crash — and the loop keeps its old behaviour."""
    assert verification_loop._ask_human_about_unusable_repair(
        SimpleNamespace(), Path("/tmp/nope"), 1, {}, None,
    ) == ""


# ---------------------------------------------------------------------------
# 2 — the dead end that has failures and no repair tasks
# ---------------------------------------------------------------------------


def test_dead_end_asks_a_human(orchestrator, spy):
    """``failures_without_repair_tasks`` has to actually reach a human."""
    decision_id = verification_loop._ask_human_about_dead_end_without_repair(
        orchestrator, orchestrator.plan_dir, 4, "2 个失败项",
    )

    assert decision_id == "DEC-EXIT"
    assert len(spy.requests) == 1
    request = spy.requests[0]

    assert request.plan_id == orchestrator.plan_dir.name
    assert request.source == VERIFICATION_DECISION_SOURCE
    assert request.round == 4
    assert "no repair task" in request.question
    assert request.options == list(REPAIR_UNUSABLE_OPTIONS)
    # This branch ENDS the chain, so the default names what the code
    # actually does when nobody answers.
    assert request.default_option == "terminate_plan"
    assert request.default_option in request.options


def test_dead_end_is_fail_open(orchestrator, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("decision store is down")

    monkeypatch.setattr("hitl.service.create_decision", _boom)

    assert verification_loop._ask_human_about_dead_end_without_repair(
        orchestrator, orchestrator.plan_dir, 4, "2 个失败项",
    ) == ""


def test_dead_end_without_orchestrator_asks_nothing():
    assert verification_loop._ask_human_about_dead_end_without_repair(
        SimpleNamespace(), Path("/tmp/nope"), 1, "x",
    ) == ""


# ---------------------------------------------------------------------------
# 3 — model content that never became a repair task
# ---------------------------------------------------------------------------


def test_unusable_content_reads_the_models_own_words():
    """The incident's shape: tasks AND escalations in one reply."""
    reply = {
        "tasks": [{"failed_vp_id": "VP-021", "title": "t", "description": "d"}],
        "escalations": [
            {"vp_id": "VP-034", "reason": "这个 VP 的判据本身写错了"},
            {"failed_vp_id": "VP-036", "reason": "目标 URL 不存在"},
        ],
    }

    got = _unusable_repair_content(
        reply,
        [_failed_vp("VP-021"), _failed_vp("VP-034"), _failed_vp("VP-036")],
    )

    assert [e["vp_id"] for e in got] == ["VP-034", "VP-036"]
    assert "这个 VP 的判据本身写错了" in got[0]["text"]
    assert "目标 URL 不存在" in got[1]["text"]
    assert all(e["kind"] == "unknown_key:escalations" for e in got)


def test_unusable_content_is_empty_on_the_ordinary_reply():
    """Negative control: a reply that is all usable tasks yields nothing."""
    assert _unusable_repair_content(
        {"tasks": [{
            "failed_vp_id": "VP-021", "title": "t", "description": "d",
        }]},
        [_failed_vp("VP-021")],
    ) == []
    assert _unusable_repair_content({"tasks": []}, [_failed_vp("VP-021")]) == []
    assert _unusable_repair_content(None, [_failed_vp("VP-021")]) == []


@pytest.mark.parametrize("entry", [
    "not an object",
    {"reason": "no vp named"},
    {"vp_id": "VP-999", "reason": "a VP this round never failed"},
    {"vp_id": "VP-021"},
    {"vp_id": "VP-021", "reason": "   "},
    42,
    None,
])
def test_unknown_shapes_are_never_dropped(entry):
    """2026-12-05 ruling: there is no "warn and skip" exit any more.

    Whatever the shape, the content comes back — attributed to a VP when it
    names one this round actually failed, otherwise unattributed and headed
    for the plan-level question. Dropping it here is exactly how the 4-VP
    incident ended with a failed plan and not one decision.
    """
    got = _unusable_repair_content(
        {"escalations": [entry]}, [_failed_vp("VP-021")],
    )

    assert len(got) == 1, "no piece of unusable content may be dropped"
    item = got[0]
    assert item["kind"] == "unknown_key:escalations"
    # The model's own words survive in some readable form.
    assert item["text"]
    # Only a VP this round actually failed counts as attribution.
    assert item["vp_id"] in (None, "VP-021")


def test_rejected_task_rows_are_kept_for_a_human():
    """A ``tasks`` row the parser refuses must not vanish silently."""
    got = _unusable_repair_content(
        {"tasks": [
            {"failed_vp_id": "VP-021", "title": "t", "description": "d"},
            {"failed_vp_id": "VP-021", "title": "", "description": "d"},
            {"failed_vp_id": "VP-999", "title": "t", "description": "d"},
            "not an object",
        ]},
        [_failed_vp("VP-021")],
    )

    assert [e["kind"] for e in got] == ["rejected_task"] * 3


def test_a_reply_that_is_not_json_is_kept_for_a_human():
    got = _unusable_repair_content("I cannot help with that.", [_failed_vp("VP-021")])

    assert len(got) == 1
    assert got[0]["kind"] == "non_dict_response"
    assert got[0]["vp_id"] is None
    assert "I cannot help with that." in got[0]["text"]


def test_unusable_content_becomes_one_decision(orchestrator, spy):
    """One reply, one decision — carrying every fragment's own words.

    2026-12-22 (behaviour change, required by the fix): the reply used to
    be split by attribution — one question per point, one plan-level
    question for the rest — and that split is what put four questions
    about one model reply in front of the operator on 2026-12-22. The
    reply is asked **once** now, and nothing is dropped: every fragment
    is quoted.
    """
    ids = orchestrator._ask_human_about_unusable_repair_content(
        [
            {"vp_id": "VP-034", "text": "判据写错了，应作废", "kind": "unknown_key:escalations"},
            {"vp_id": "VP-036", "text": "目标 URL 不存在", "kind": "unknown_key:escalations"},
        ],
        3,
    )

    assert ids == ["DEC-EXIT"]
    assert len(spy.requests) == 1

    request = spy.requests[0]
    # The reply names two points, so the question is about the plan.
    assert request.vp_id is None
    assert request.source == VERIFICATION_DECISION_SOURCE
    assert request.round == 3
    # Every fragment's own words, not a paraphrase — and none of them
    # dropped on the floor.
    assert "判据写错了，应作废" in request.question
    assert "目标 URL 不存在" in request.question
    # One vocabulary for every human decision on this path.
    assert request.options == list(REPAIR_UNUSABLE_OPTIONS)
    assert request.default_option == REPAIR_UNUSABLE_DEFAULT_OPTION
    assert request.default_option in request.options


def test_unknown_shape_always_asks_and_quotes_the_model(orchestrator, spy):
    """The reversed test: an unrecognised shape is not a warning any more.

    Previously a malformed entry produced a warning and no decision. The
    ruling deletes that exit: the content reaches a human, in the model's
    own words, on a plan-level question.
    """
    ids = orchestrator._ask_human_about_unusable_repair_content(
        [{"vp_id": None, "text": "这个我修不了，判据有问题", "kind": "unknown_key:escalations"}],
        2,
    )

    assert ids == ["DEC-EXIT"]
    assert len(spy.requests) == 1
    request = spy.requests[0]
    assert request.vp_id is None
    assert "这个我修不了，判据有问题" in request.question
    assert "模型返回了无法归属到具体 VP 的内容" in request.question
    assert request.options == list(REPAIR_UNUSABLE_OPTIONS)


def test_unattributed_content_is_one_plan_level_question(orchestrator, spy):
    """Several unattributed fragments collapse into ONE question.

    One question per fragment would bury the operator in noise about a
    single model response — and, since 2026-12-22, the whole reply is
    asked once anyway: the fragments that name a point and the fragments
    that name none are **one** question.
    """
    ids = orchestrator._ask_human_about_unusable_repair_content(
        [
            {"vp_id": None, "text": "fragment one", "kind": "unknown_key:notes"},
            {"vp_id": None, "text": "fragment two", "kind": "unknown_key:notes"},
            {"vp_id": "VP-034", "text": "about a point", "kind": "rejected_task"},
        ],
        2,
    )

    assert ids == ["DEC-EXIT"]
    assert len(spy.requests) == 1
    request = spy.requests[0]
    # The reply mixes an attributed fragment with unattributed ones, so
    # the question is about the plan.
    assert request.vp_id is None
    assert "fragment one" in request.question
    assert "fragment two" in request.question
    assert "about a point" in request.question
    assert "模型返回了无法归属到具体 VP 的内容" in request.question


def test_long_content_is_truncated_and_says_so(orchestrator, spy):
    """A huge reply must not become a question nobody can read."""
    long_text = "x" * (MAX_UNUSABLE_CONTENT_CHARS + 500)
    orchestrator._ask_human_about_unusable_repair_content(
        [{"vp_id": None, "text": long_text, "kind": "unknown_key:blob"}], 1,
    )

    question = spy.requests[0].question
    assert "已截断" in question
    assert "x" * MAX_UNUSABLE_CONTENT_CHARS in question
    assert "x" * (MAX_UNUSABLE_CONTENT_CHARS + 1) not in question


def test_raw_response_path_is_named_only_when_the_file_exists(orchestrator, spy):
    """A path printed for a file that was never written sends the operator
    looking for evidence that does not exist."""
    orchestrator._ask_human_about_unusable_repair_content(
        [{"vp_id": None, "text": "t", "kind": "unknown_key:notes"}], 4,
    )
    assert "verification_repair_raw_round4.json" not in spy.requests[0].question

    spy.requests.clear()
    raw = orchestrator.plan_dir / "verification_repair_raw_round4.json"
    raw.write_text("{}", encoding="utf-8")

    orchestrator._ask_human_about_unusable_repair_content(
        [{"vp_id": None, "text": "t", "kind": "unknown_key:notes"}], 4,
    )
    assert "verification_repair_raw_round4.json" in spy.requests[0].question


def test_no_unusable_content_asks_nothing(orchestrator, spy):
    """Negative control: the normal round creates no decision."""
    assert orchestrator._ask_human_about_unusable_repair_content(None, 1) == []
    assert orchestrator._ask_human_about_unusable_repair_content([], 1) == []
    assert spy.requests == []


def test_unusable_content_is_fail_open(orchestrator, monkeypatch):
    """A decision that cannot be created must not take the round down."""
    def _boom(*args, **kwargs):
        raise RuntimeError("decision store is down")

    monkeypatch.setattr("hitl.service.create_decision", _boom)

    assert orchestrator._ask_human_about_unusable_repair_content(
        [{"vp_id": "VP-021", "text": "t", "kind": "rejected_task"}], 1,
    ) == []


def test_generator_records_unusable_content_from_a_reply_that_also_has_tasks(tmp_path):
    """The incident's exact shape: 2 usable tasks + 2 escalations."""
    gen = _generator(tmp_path, _ScriptedTool(reply={
        "tasks": [
            {"failed_vp_id": "VP-021", "title": "a", "description": "d"},
            {"failed_vp_id": "VP-022", "title": "b", "description": "d"},
        ],
        "escalations": [
            {"vp_id": "VP-034", "reason": "判据写错了"},
            {"vp_id": "VP-036", "reason": "URL 不存在"},
        ],
    }))

    contents = gen.generate_repair_contents(
        [_failed_vp("VP-021"), _failed_vp("VP-022"),
         _failed_vp("VP-034"), _failed_vp("VP-036")],
        round_number=1,
    )

    # The tasks still come through untouched...
    assert [c["failed_vp_id"] for c in contents] == ["VP-021", "VP-022"]
    # ...and the escalations are no longer dropped on the floor.
    assert [e["vp_id"] for e in gen.last_unusable_content] == ["VP-034", "VP-036"]


def test_unusable_content_survives_an_empty_parse(tmp_path):
    """The round that needs a human most is the one with no usable tasks."""
    gen = _generator(tmp_path, _ScriptedTool(reply={
        "tasks": [],
        "escalations": [{"vp_id": "VP-034", "reason": "判据写错了"}],
    }))

    with pytest.raises(RepairGenerationError) as excinfo:
        gen.generate_repair_contents([_failed_vp("VP-034")], round_number=1)

    assert excinfo.value.kind == "empty_parse"
    assert [e["vp_id"] for e in gen.last_unusable_content] == ["VP-034"]
    assert "判据写错了" in gen.last_unusable_content[0]["text"]


def test_unusable_content_is_cleared_between_calls(tmp_path):
    """A call that never reaches the LLM must not leak the last one's."""
    gen = _generator(tmp_path, _ScriptedTool(reply={
        "tasks": [{"failed_vp_id": "VP-021", "title": "a", "description": "d"}],
        "escalations": [{"vp_id": "VP-021", "reason": "r"}],
    }))
    gen.generate_repair_contents([_failed_vp("VP-021")], 1)
    assert gen.last_unusable_content

    # Empty input short-circuits before the call.
    assert gen.generate_repair_contents([], 2) == []
    assert gen.last_unusable_content == []


# ---------------------------------------------------------------------------
# The budget-exhausted tail
# ---------------------------------------------------------------------------


def test_budget_exhausted_asks_a_human(tmp_path, spy):
    plan_dir = tmp_path / "plan-budget"
    plan_dir.mkdir()

    decision_id = verification_loop._ask_human_about_repair_budget_exhausted(
        plan_dir, 5, "no usable task", "empty_parse",
    )

    assert decision_id == "DEC-EXIT"
    request = spy.requests[0]
    assert request.plan_id == "plan-budget"
    assert request.source == VERIFICATION_DECISION_SOURCE
    assert "5" in request.question
    assert "no usable task" in request.question
    assert request.options == list(REPAIR_UNUSABLE_OPTIONS)
    assert request.default_option in request.options


def test_budget_exhausted_is_fail_open(tmp_path, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("decision store is down")

    monkeypatch.setattr("hitl.service.create_decision", _boom)
    plan_dir = tmp_path / "plan-budget"
    plan_dir.mkdir()

    assert verification_loop._ask_human_about_repair_budget_exhausted(
        plan_dir, 5, "boom", "call_failed",
    ) == ""


# ---------------------------------------------------------------------------
# Wiring — the branches have to actually call these
# ---------------------------------------------------------------------------


def test_auto_loop_asks_on_empty_parse_and_not_on_call_failure():
    """Source-level pin: only ``empty_parse`` asks, and it asks before the
    bookkeeping call whose following statement is pinned to ``continue``."""
    import inspect

    src = inspect.getsource(verification_loop._run_auto_verification_loop_inner)
    branch = src.index("if not repair_tasks and not _pure_split:")
    gate = src.index('== "empty_parse"', branch)
    ask = src.index("_ask_human_about_unusable_repair(", branch)
    park = src.index("_repair_generation_failed(plan_id, _gen_error)", branch)

    assert gate < ask < park, (
        "the unusable-repair question must be gated on empty_parse and "
        "asked BEFORE _repair_generation_failed, whose following "
        "statement is pinned to `continue`"
    )


def test_auto_loop_asks_before_the_dead_end_terminal_write():
    """The dead end asks before it writes ``loop_stopped``."""
    import inspect

    src = inspect.getsource(verification_loop._run_auto_verification_loop_inner)
    ask = src.index("_ask_human_about_dead_end_without_repair(")
    reason = src.index("FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON", ask)

    assert ask < reason, (
        "the dead-end question must be asked before the terminal write"
    )


def test_auto_loop_asks_before_the_budget_tail():
    """The tail asks before closing the plan."""
    import inspect

    src = inspect.getsource(verification_loop._run_auto_verification_loop_inner)
    ask = src.index("_ask_human_about_repair_budget_exhausted(")
    tail = src.rindex('_record_terminal("loop_stopped", "max_rounds_reached")')

    assert ask < tail
    # The pinned tail statement must stay last.
    assert src.rstrip().endswith('_record_terminal("loop_stopped", "max_rounds_reached")')
