"""TDD spec for the three declarations a dispatch needs to be honest.

What is pinned here
-------------------

A dispatch hands a task to a backend and gets an answer back. Three
things about that handoff are easy to *assume* and impossible to see:

1. **The repository's own rules.** The workspace carries a
   ``CLAUDE.md`` and an ``AGENTS.md``. The claude CLI reads them; the
   MiniMax Code CLI reads them too -- and reads them *itself*. That
   last part is the trap: a harness that also pastes them into the
   system prompt hands the model the same rules twice, and a harness
   that pastes them when the backend did not read them hands the model
   rules it was never given. Either way the operator cannot tell which
   happened, so the state has to be *recorded*: ``loaded``,
   ``loaded_truncated`` or ``not_loaded``, per file, with the read
   ceiling that decides the middle one.

2. **The context window.** A long task that outgrows the window is
   compacted, truncated or refused, and the three outcomes are not
   interchangeable: a compacted run keeps going, a truncated one
   quietly forgets, a refused one says so. The declaration says which
   of them this backend does, and the check that runs *before* the
   spawn refuses a request that cannot fit at all -- because a first
   turn that is already too long has nothing to compact. A
   *continuation* is measured against the whole conversation: what the
   earlier turns hold is part of the window, and a dispatch that
   ignored it would run on with those turns gone -- silently, because
   this runtime compacts without writing an event. So the overflow
   this backend declares without evidence behind it is handled as the
   failure it is: the dispatch is refused, by name, before a command
   line exists.

3. **The skills and slash commands the workflow names.** The PDT
   workflow calls ``arch-design``, ``req-clarification`` and
   ``test-design`` by name. The MiniMax CLI discovers the workspace's
   ``.claude/skills`` itself and loads one by name with its native
   skill tool, so those names mean something there -- but the entry
   point still has to be written down, and it has to be the one the
   runtime really has: the native skill tool, by name. The ``SKILL.md``
   text is injected verbatim through ``--append-system-prompt`` as
   well, so the material arrives byte for byte. A skill with no entry
   point is *missing*, and a dispatch that needs it is refused before
   the spawn, by name.

The estimate is the same one the claude path has always used
(``contract.estimate_tokens``), so the two backends are measured with
one ruler instead of two that happen to look alike.

No process is spawned and no ``Popen`` is mocked (test decision point
2): the command line is the whole observable.
"""

from __future__ import annotations

import importlib
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from harness import contract  # noqa: E402
from harness.contract import (  # noqa: E402
    CONTEXT_OVERFLOW_COMPACT,
    CONTEXT_OVERFLOW_FAIL,
    EquivalenceLevel,
    HarnessConfigError,
    REPO_INSTRUCTIONS_LOADED,
    REPO_INSTRUCTIONS_LOADED_TRUNCATED,
    REPO_INSTRUCTIONS_NOT_LOADED,
    SessionMode,
    SessionRef,
    TaskInvocation,
)
from harness import mcode  # noqa: E402
from harness.mcode import McodeHarness  # noqa: E402
from harness.session_map import SessionMap  # noqa: E402

pytestmark = pytest.mark.unit


#: The checkout these tests run in. Four levels up: this file is in
#: ``backend/tests/unit/harness``.
REPO_ROOT = Path(__file__).resolve().parents[4]

#: The skills the PDT workflow invokes by name, and the slash command
#: each of them is spelled as under claude.
WORKFLOW_SKILLS: Tuple[str, ...] = (
    "arch-design",
    "req-clarification",
    "test-design",
)

#: The phrases a declaration must not use to deny what the runtime can
#: do.  mcode 0.8.0 discovers the workspace's ``.claude/skills`` and
#: loads a skill by name with its native skill tool, so a declaration
#: that says the model cannot load a skill by name is a declaration of
#: the opposite of what happens.
BY_NAME_DENIALS: Tuple[str, ...] = (
    "cannot load the skill by name",
    "can not load the skill by name",
    "cannot be loaded by name",
)


def _write(path: Path, text: str) -> Path:
    """Write a file, creating the directories above it.

    Args:
        path: Where the file goes.
        text: What goes in it.

    Returns:
        The path, so a test can keep reading from it.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _rows(
    observed: contract.RepoInstructions,
) -> Dict[str, contract.RepoInstructionFile]:
    """The observation, keyed by file name.

    Args:
        observed: What the backend found.

    Returns:
        One row per file name.
    """
    return {row.name: row for row in observed.files}


def _system_prompt(argv: Tuple[str, ...]) -> str:
    """The text the command line appends to the system prompt.

    Args:
        argv: The command line.

    Returns:
        The appended text, or the empty string when the command line
        appends none.
    """
    if "--append-system-prompt" not in argv:
        return ""
    return argv[argv.index("--append-system-prompt") + 1]


# ---------------------------------------------------------------------------
# 1. The repository's own instruction files
# ---------------------------------------------------------------------------


def test_the_instruction_files_are_declared_in_the_order_the_backend_reads_them():
    """The order is part of the declaration: the first one wins."""
    assert mcode.MCODE_REPO_INSTRUCTION_FILES == ("CLAUDE.md", "AGENTS.md")


def test_the_read_ceiling_is_declared():
    """The ceiling is what decides ``loaded`` from ``loaded_truncated``."""
    assert mcode.MCODE_REPO_INSTRUCTION_MAX_BYTES == 32 * 1024


def test_an_instruction_file_that_is_there_is_reported_as_loaded(tmp_path):
    _write(tmp_path / "AGENTS.md", "rules\n")

    observed = mcode.mcode_repo_instructions(tmp_path)

    row = _rows(observed)["AGENTS.md"]
    assert row.status == REPO_INSTRUCTIONS_LOADED
    assert row.bytes_read == len("rules\n")
    assert row.bytes_total == len("rules\n")
    assert observed.status == REPO_INSTRUCTIONS_LOADED


def test_an_instruction_file_over_the_ceiling_is_reported_as_truncated(tmp_path):
    """The ceiling is a ceiling: the file is read, and part of it is kept."""
    oversized = "x" * (mcode.MCODE_REPO_INSTRUCTION_MAX_BYTES + 1)
    _write(tmp_path / "AGENTS.md", oversized)

    observed = mcode.mcode_repo_instructions(tmp_path)

    row = _rows(observed)["AGENTS.md"]
    assert row.status == REPO_INSTRUCTIONS_LOADED_TRUNCATED
    assert row.bytes_read == mcode.MCODE_REPO_INSTRUCTION_MAX_BYTES
    assert row.bytes_total == len(oversized)
    assert observed.status == REPO_INSTRUCTIONS_LOADED_TRUNCATED


def test_an_instruction_file_that_is_absent_is_reported_as_not_loaded(tmp_path):
    observed = mcode.mcode_repo_instructions(tmp_path)

    assert observed.status == REPO_INSTRUCTIONS_NOT_LOADED
    for row in observed.files:
        assert row.status == REPO_INSTRUCTIONS_NOT_LOADED
        assert row.reason, row.name


def test_an_empty_instruction_file_does_not_count_as_loaded(tmp_path):
    """An empty file carries no rules, so the next candidate gets its turn."""
    _write(tmp_path / "CLAUDE.md", "   \n")
    _write(tmp_path / "AGENTS.md", "the real rules\n")

    observed = mcode.mcode_repo_instructions(tmp_path)

    rows = _rows(observed)
    assert rows["CLAUDE.md"].status == REPO_INSTRUCTIONS_NOT_LOADED
    assert rows["AGENTS.md"].status == REPO_INSTRUCTIONS_LOADED


def test_the_first_candidate_that_carries_rules_wins(tmp_path):
    _write(tmp_path / "CLAUDE.md", "claude rules\n")
    _write(tmp_path / "AGENTS.md", "agents rules\n")

    observed = mcode.mcode_repo_instructions(tmp_path)

    rows = _rows(observed)
    assert rows["CLAUDE.md"].status == REPO_INSTRUCTIONS_LOADED
    assert rows["AGENTS.md"].status == REPO_INSTRUCTIONS_NOT_LOADED
    assert "CLAUDE.md" in rows["AGENTS.md"].reason


def test_the_backend_reads_the_instructions_itself():
    """It loads them, so the adapter must not load them a second time."""
    assert mcode.MCODE_REPO_INSTRUCTIONS.auto_loaded is True
    assert mcode.MCODE_REPO_INSTRUCTIONS.inject is False
    assert mcode.MCODE_REPO_INSTRUCTIONS.max_bytes == (
        mcode.MCODE_REPO_INSTRUCTION_MAX_BYTES
    )


def test_the_adapter_does_not_inject_the_instructions_again(tmp_path):
    """The rules reach the model once: through the backend's own read."""
    _write(tmp_path / "AGENTS.md", "AGENTS-RULES-MARKER\n")

    invocation = McodeHarness().build_invocation(
        TaskInvocation(prompt="p", cwd=str(tmp_path))
    )

    assert "AGENTS-RULES-MARKER" not in " ".join(invocation.argv)


def test_a_caller_that_injects_the_instructions_again_is_refused(tmp_path):
    """The double injection is caught where it happens: before the spawn."""
    _write(tmp_path / "AGENTS.md", "AGENTS-RULES-MARKER\n")

    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(
            TaskInvocation(
                prompt="p",
                cwd=str(tmp_path),
                system_instruction="AGENTS-RULES-MARKER",
            )
        )

    message = str(excinfo.value)
    assert "AGENTS.md" in message
    assert "AGENTS-RULES-MARKER" in message


def test_the_observation_is_reachable_from_the_adapter(tmp_path):
    """The adapter can be asked what it found, without running anything."""
    _write(tmp_path / "CLAUDE.md", "rules\n")

    observed = McodeHarness().repo_instructions(tmp_path)

    assert observed.status == REPO_INSTRUCTIONS_LOADED
    assert _rows(observed)["CLAUDE.md"].status == REPO_INSTRUCTIONS_LOADED


def test_an_instruction_file_over_the_ceiling_stops_the_dispatch(tmp_path):
    """The rules the runtime cut off never reach the model.

    The runtime reads the workspace's own instruction files under a
    ceiling, and a file over that ceiling reaches the model only in
    part.  Running the task anyway would drop the rules that were cut
    off without saying so -- configured, but not in effect -- so the
    dispatch is refused by name, before a command line exists.
    """
    _write(
        tmp_path / "CLAUDE.md",
        "x" * (mcode.MCODE_REPO_INSTRUCTION_MAX_BYTES + 64),
    )

    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(
            TaskInvocation(prompt="p", cwd=str(tmp_path))
        )

    message = str(excinfo.value)
    assert "repo_instructions_truncated" in message
    assert "CLAUDE.md" in message
    assert str(mcode.MCODE_REPO_INSTRUCTION_MAX_BYTES) in message


def test_the_refusal_names_the_file_it_refused(tmp_path):
    """The operator has to be able to find the file that was cut off."""
    _write(
        tmp_path / "AGENTS.md",
        "x" * (mcode.MCODE_REPO_INSTRUCTION_MAX_BYTES + 1),
    )

    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(
            TaskInvocation(prompt="p", cwd=str(tmp_path))
        )

    assert str(tmp_path / "AGENTS.md") in str(excinfo.value)


def test_the_refusal_and_the_declaration_agree_on_the_state(tmp_path):
    """One measure decides both: what was cut off is what is refused."""
    _write(
        tmp_path / "CLAUDE.md",
        "x" * (mcode.MCODE_REPO_INSTRUCTION_MAX_BYTES + 1),
    )

    observed = McodeHarness().repo_instructions(tmp_path)
    assert observed.status == REPO_INSTRUCTIONS_LOADED_TRUNCATED

    with pytest.raises(HarnessConfigError):
        McodeHarness().build_invocation(
            TaskInvocation(prompt="p", cwd=str(tmp_path))
        )


def test_an_instruction_file_that_fits_the_ceiling_is_dispatched(tmp_path):
    """Under the ceiling the rules are in, so the dispatch goes through."""
    _write(tmp_path / "CLAUDE.md", "# rules\n")

    observed = McodeHarness().repo_instructions(tmp_path)
    assert observed.status == REPO_INSTRUCTIONS_LOADED

    invocation = McodeHarness().build_invocation(
        TaskInvocation(prompt="p", cwd=str(tmp_path))
    )

    assert invocation.argv


# ---------------------------------------------------------------------------
# 2. The context ceiling
# ---------------------------------------------------------------------------


def test_the_context_ceiling_is_declared():
    """The window, and what happens at its edge, are both written down.

    The behaviour at the edge is ``fail``.  The MiniMax runtime does
    compact a conversation that outgrows the window -- but ``mcode
    exec`` writes no event for the compaction, so from out here the
    compaction cannot be observed: the run goes on, the earlier turns
    are gone, and the answer looks like an answer.  A compaction nobody
    can see is not a capability to declare, so the declaration says
    ``fail`` and the dispatch is refused by name instead.
    """
    ceiling = mcode.MCODE_CONTEXT_CEILING

    assert ceiling.max_tokens == 512_000
    assert ceiling.on_overflow == CONTEXT_OVERFLOW_FAIL
    assert ceiling.note


def test_the_ceiling_agrees_with_the_event_vocabulary():
    """The declaration and the evidence behind it cannot drift apart.

    ``compact`` is honest only when the canonical stream carries an
    event that says a compaction happened.  ``fail`` is honest when it
    carries none.  One of the two is declared, and the vocabulary
    decides which -- so a declaration that outruns the evidence is a
    failure here, not a matter of taste.
    """
    ceiling = mcode.MCODE_CONTEXT_CEILING

    vocabularies = [
        value
        for name, value in vars(mcode).items()
        if name.endswith("_EVENT_TYPES") and isinstance(value, tuple)
    ]
    assert vocabularies, "the adapter declares no event vocabulary"

    carries_a_compaction = any(
        "compact" in str(event).lower()
        for vocabulary in vocabularies
        for event in vocabulary
    )

    if ceiling.on_overflow == CONTEXT_OVERFLOW_COMPACT:
        assert carries_a_compaction, (
            "the ceiling declares a compaction that the canonical stream "
            "never reports, so the compaction cannot be observed from out "
            "here and must not be declared as a capability"
        )
    else:
        assert ceiling.on_overflow == CONTEXT_OVERFLOW_FAIL
        assert not carries_a_compaction


def test_the_ceiling_says_why_it_refuses_instead_of_compacting():
    """An operator can read why this backend refuses at the edge."""
    note = mcode.MCODE_CONTEXT_CEILING.note.lower()

    assert "compact" in note
    assert "event" in note


def test_the_harness_answers_the_ceiling_it_declares():
    assert McodeHarness().context_ceiling() is mcode.MCODE_CONTEXT_CEILING


def test_the_token_estimate_is_the_one_the_claude_path_uses():
    """One ruler, two backends."""
    from coding_tool import CodingTool

    for text in ("", "abc", "x" * 300, "中文字符" * 40):
        assert CodingTool._estimate_tokens(text) == contract.estimate_tokens(text)


def test_a_request_that_cannot_fit_is_refused_before_the_spawn():
    """Nothing is compactable yet on the first turn, so it is refused."""
    ceiling = mcode.MCODE_CONTEXT_CEILING

    with pytest.raises(HarnessConfigError) as excinfo:
        contract.check_context_ceiling(
            ceiling, "x" * (3 * (ceiling.max_tokens + 1))
        )

    message = str(excinfo.value)
    assert str(ceiling.max_tokens) in message
    assert "context" in message.lower()


def test_a_request_that_fits_is_accepted():
    ceiling = mcode.MCODE_CONTEXT_CEILING

    estimate = contract.check_context_ceiling(ceiling, "x" * 300)

    assert estimate == 100


def test_the_adapter_refuses_a_request_that_cannot_fit():
    """The check the adapter runs is the one the contract offers."""
    with pytest.raises(HarnessConfigError):
        McodeHarness().build_invocation(
            TaskInvocation(prompt="x" * (3 * (mcode.MCODE_CONTEXT_MAX_TOKENS + 1)))
        )


def test_a_dispatch_that_does_not_fit_is_refused_by_name(tmp_path):
    """The refusal names the window and the estimate it measured."""
    ceiling = mcode.MCODE_CONTEXT_CEILING
    oversized = "x" * (3 * (ceiling.max_tokens + 1))

    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(
            TaskInvocation(prompt=oversized, cwd=str(tmp_path))
        )

    message = str(excinfo.value).replace(",", "")
    assert str(ceiling.max_tokens) in message
    assert str(contract.estimate_tokens(oversized)) in message


def test_the_prompt_and_the_system_instruction_are_measured_together(tmp_path):
    """The window holds them together, so they are measured together.

    Neither half fits on its own; together they do not fit either, and
    the refusal has to say so before the spawn.
    """
    ceiling = mcode.MCODE_CONTEXT_CEILING
    half = "y" * (3 * (ceiling.max_tokens // 2 + 10))

    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(
            TaskInvocation(
                prompt=half,
                system_instruction=half,
                cwd=str(tmp_path),
            )
        )

    numbers = [int(number) for number in re.findall(r"\d+", str(excinfo.value))]
    assert any(number > ceiling.max_tokens for number in numbers)


def test_a_dispatch_that_fits_still_goes_out(tmp_path):
    """Declaring ``fail`` does not change the ordinary path."""
    invocation = McodeHarness().build_invocation(
        TaskInvocation(prompt="a short task", cwd=str(tmp_path))
    )

    assert invocation.argv
    assert "mcode" in invocation.argv[0]


def test_the_dispatch_checks_the_ceiling_before_it_spawns():
    """The check sits in the dispatch, above the provider walk."""
    from coding_tool import _check_context_ceiling

    class _WithCeiling:
        def context_ceiling(self):
            return mcode.MCODE_CONTEXT_CEILING

    class _WithoutCeiling:
        pass

    with pytest.raises(HarnessConfigError):
        _check_context_ceiling(
            _WithCeiling(), "x" * (3 * (mcode.MCODE_CONTEXT_MAX_TOKENS + 1)), ""
        )

    # A backend that declares no ceiling is not asked about one.
    assert _check_context_ceiling(_WithoutCeiling(), "x" * 10, "") is None


# ---------------------------------------------------------------------------
# 2b. The context a conversation has already accumulated
# ---------------------------------------------------------------------------

#: A first turn of roughly 200k tokens.  It fits the window on its own.
FIRST_TURN = "f" * 600_000

#: A turn of roughly 400k tokens.  It fits the window on its own too --
#: but not next to what the conversation holds already.
SECOND_TURN = "s" * 1_200_000

#: A session id the CLI could have minted.
OBSERVED_SESSION = "mvs_" + "0123456789abcdef" * 2


@pytest.fixture
def _empty_session_context():
    """A ledger nobody has written to.

    The ledger is process-wide -- a conversation outlives the adapter
    that started it -- so a test that measures a conversation asks for
    an empty one first.
    """
    mcode.mcode_reset_session_context()
    yield
    mcode.mcode_reset_session_context()


def _conversation(pinned: str, observed: Optional[str] = None) -> SessionRef:
    """The ids one conversation is known by.

    Args:
        pinned: The id the caller pinned on the conversation.
        observed: The id the CLI minted for it, when it is known.

    Returns:
        The reference the request carries.
    """
    return SessionRef(session_id=observed, pinned_session_id=pinned)


def test_a_resumed_dispatch_is_measured_with_what_the_conversation_holds(
    tmp_path, _empty_session_context
):
    """The context of the earlier turns is part of the window.

    The turn itself fits the window -- but not next to what the
    conversation already holds, so the dispatch is refused by name,
    before a command line exists and before any process is started.
    """
    harness = McodeHarness()

    first = harness.build_invocation(
        TaskInvocation(
            prompt=FIRST_TURN,
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-1"),
            mode=SessionMode.CREATE,
        )
    )
    assert first.argv, "the first turn of the conversation builds no command line"

    with pytest.raises(HarnessConfigError) as excinfo:
        harness.build_invocation(
            TaskInvocation(
                prompt=SECOND_TURN,
                cwd=str(tmp_path),
                session=_conversation("ctx-pinned-1", OBSERVED_SESSION),
                mode=SessionMode.RESUME,
            )
        )

    message = str(excinfo.value)
    assert str(mcode.MCODE_CONTEXT_CEILING.max_tokens) in message, message
    expected = contract.estimate_tokens(FIRST_TURN) + contract.estimate_tokens(
        SECOND_TURN
    )
    assert str(expected) in message, message
    assert expected > mcode.MCODE_CONTEXT_CEILING.max_tokens


def test_the_refusal_names_the_estimate_the_shared_ruler_gives(
    tmp_path, _empty_session_context
):
    """One ruler, two backends -- the estimate is the contract's."""
    harness = McodeHarness()

    harness.build_invocation(
        TaskInvocation(
            prompt=FIRST_TURN,
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-2"),
            mode=SessionMode.CREATE,
        )
    )

    with pytest.raises(HarnessConfigError) as excinfo:
        harness.build_invocation(
            TaskInvocation(
                prompt=SECOND_TURN,
                cwd=str(tmp_path),
                session=_conversation("ctx-pinned-2", OBSERVED_SESSION),
                mode=SessionMode.RESUME,
            )
        )

    message = str(excinfo.value)
    assert str(contract.estimate_tokens(FIRST_TURN)) in message, message
    assert str(contract.estimate_tokens(SECOND_TURN)) in message, message


def test_a_resumed_dispatch_that_fits_is_let_through(
    tmp_path, _empty_session_context
):
    """A conversation that still fits runs, as it did before."""
    harness = McodeHarness()

    harness.build_invocation(
        TaskInvocation(
            prompt=FIRST_TURN,
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-3"),
            mode=SessionMode.CREATE,
        )
    )

    resumed = harness.build_invocation(
        TaskInvocation(
            prompt=FIRST_TURN,
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-3", OBSERVED_SESSION),
            mode=SessionMode.RESUME,
        )
    )

    assert resumed.argv, "a resumed turn that fits builds no command line"
    assert "--session" in resumed.argv


def test_a_first_turn_that_fits_is_let_through(
    tmp_path, _empty_session_context
):
    """The first turn has nothing to compact, and it fits."""
    invocation = McodeHarness().build_invocation(
        TaskInvocation(
            prompt="a short task",
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-4"),
            mode=SessionMode.CREATE,
        )
    )

    assert invocation.argv, "a request that fits the window builds no command line"


def test_another_conversation_is_not_charged_for_this_one(
    tmp_path, _empty_session_context
):
    """The context belongs to the conversation that holds it."""
    harness = McodeHarness()

    harness.build_invocation(
        TaskInvocation(
            prompt=FIRST_TURN,
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-5"),
            mode=SessionMode.CREATE,
        )
    )

    other = harness.build_invocation(
        TaskInvocation(
            prompt=SECOND_TURN,
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-6", OBSERVED_SESSION),
            mode=SessionMode.RESUME,
        )
    )

    assert other.argv, "another conversation is charged for this one"


def test_the_conversation_the_cli_minted_is_the_one_the_caller_pinned(
    tmp_path, _empty_session_context
):
    """The plan's own record of the conversation links its two names.

    A create turn is dispatched under the id the caller pinned; the
    turn that continues it carries the id the CLI minted -- that one
    and not the other.  The plan records the two as one conversation,
    and the ledger that holds what a conversation has accumulated has
    to read that record: a continuation measured as if the conversation
    held nothing is exactly the silent loss this repair is about.
    """
    harness = McodeHarness()

    harness.build_invocation(
        TaskInvocation(
            prompt=FIRST_TURN,
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-7"),
            mode=SessionMode.CREATE,
        )
    )

    # The plan records the conversation the CLI really opened.
    SessionMap(tmp_path / "session_map.json").register(
        "ctx-pinned-7", OBSERVED_SESSION
    )

    with pytest.raises(HarnessConfigError) as excinfo:
        harness.build_invocation(
            TaskInvocation(
                prompt=SECOND_TURN,
                cwd=str(tmp_path),
                session=SessionRef(pinned_session_id=OBSERVED_SESSION),
                mode=SessionMode.RESUME,
            )
        )

    message = str(excinfo.value)
    assert str(mcode.MCODE_CONTEXT_CEILING.max_tokens) in message, message


def test_a_replacement_conversation_is_not_charged_for_the_one_it_replaced(
    tmp_path, _empty_session_context
):
    """A key that names a new conversation names an empty one.

    The plan's record is overwritten when the same key opens a second
    conversation -- a retry after an account rotation, say.  What the
    first conversation held is not what the second one holds, so the
    second one starts empty and is not refused for turns it never saw.
    """
    harness = McodeHarness()
    mapping = SessionMap(tmp_path / "session_map.json")

    harness.build_invocation(
        TaskInvocation(
            prompt=FIRST_TURN,
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-8"),
            mode=SessionMode.CREATE,
        )
    )
    mapping.register("ctx-pinned-8", OBSERVED_SESSION)
    replacement = "mvs_" + "fedcba9876543210" * 2
    mapping.register("ctx-pinned-8", replacement)

    invocation = harness.build_invocation(
        TaskInvocation(
            prompt=SECOND_TURN,
            cwd=str(tmp_path),
            session=SessionRef(pinned_session_id=replacement),
            mode=SessionMode.RESUME,
        )
    )

    assert invocation.argv, (
        "a replacement conversation is charged for the one it replaced"
    )


def test_a_create_starts_a_conversation_that_holds_nothing(
    tmp_path, _empty_session_context
):
    """A create opens a conversation that starts empty.

    The same key opens a second conversation when a run is retried on
    another account.  What the first conversation held is not what the
    second one holds, so the second one is measured from empty and is
    not refused for turns it never saw.
    """
    harness = McodeHarness()

    harness.build_invocation(
        TaskInvocation(
            prompt=FIRST_TURN,
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-9"),
            mode=SessionMode.CREATE,
        )
    )

    invocation = harness.build_invocation(
        TaskInvocation(
            prompt=SECOND_TURN,
            cwd=str(tmp_path),
            session=_conversation("ctx-pinned-9"),
            mode=SessionMode.CREATE,
        )
    )

    assert invocation.argv, (
        "a new conversation is charged for the one it replaced"
    )


def test_a_compaction_without_evidence_is_handled_as_a_failure():
    """A compaction nobody can see is not a compaction to rely on.

    The MiniMax runtime compacts a conversation that outgrows the
    window, but ``mcode exec`` writes no event for it.  A run that
    relied on it would go on with its earlier turns gone and would
    look like a run that answered.
    """
    assert mcode.mcode_effective_overflow(mcode.MCODE_CONTEXT_CEILING) == (
        CONTEXT_OVERFLOW_FAIL
    )


def test_a_compaction_that_says_so_is_left_to_the_runtime():
    """A compaction with evidence behind it is the runtime's business."""
    ceiling = contract.ContextCeiling(
        max_tokens=1000,
        on_overflow=CONTEXT_OVERFLOW_COMPACT,
        observable=True,
    )

    assert mcode.mcode_effective_overflow(ceiling) == CONTEXT_OVERFLOW_COMPACT


def test_a_conversation_with_no_evidence_is_refused_before_the_window():
    """The refusal comes while there is still room, not after it."""
    ceiling = contract.ContextCeiling(
        max_tokens=1000,
        on_overflow=CONTEXT_OVERFLOW_COMPACT,
        observable=False,
    )

    with pytest.raises(HarnessConfigError):
        mcode.mcode_check_context_window(
            ceiling, 900, "x" * (3 * 200)
        )


def test_a_conversation_that_still_fits_is_accepted():
    """The ordinary path is unchanged: a conversation that fits runs."""
    ceiling = mcode.MCODE_CONTEXT_CEILING

    total = mcode.mcode_check_context_window(
        ceiling, 0, "x" * 300
    )

    assert total == contract.estimate_tokens("x" * 300)


# ---------------------------------------------------------------------------
# 2c. The size the runtime reports
# ---------------------------------------------------------------------------

#: What the runtime reported for a run that went past the window.
OVERFLOW_REPORT = 632_000

#: What the runtime reported for a run that fits the window.
SMALL_REPORT = 5

#: What the runtime reported for a run that went far past the window.
FAR_OVERFLOW_REPORT = 5_000_000


def _mcode_stream(session_id: str, input_tokens: int) -> List[str]:
    """The lines a finished MiniMax run writes.

    Args:
        session_id: The conversation the run happened in.
        input_tokens: The input tokens the runtime reported.

    Returns:
        The stream, one JSON payload per line.
    """
    model = {"providerId": "minimax", "modelId": "MiniMax-M3.1-Flash"}
    result = {
        "status": "succeeded",
        "output": "DONE",
        "sessionId": session_id,
        "model": model,
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": 10,
            "cacheReadTokens": 0,
        },
    }
    return [
        json.dumps({"type": "session.started", "sessionId": session_id}),
        json.dumps(
            {
                "type": "item.completed",
                "sessionId": session_id,
                "item": {"type": "agent_message", "content": "DONE"},
            }
        ),
        json.dumps(
            {
                "type": "turn.completed",
                "sessionId": session_id,
                "status": "succeeded",
                "model": model,
            }
        ),
        json.dumps(
            {
                "type": "exec.completed",
                "sessionId": session_id,
                "result": result,
            }
        ),
    ]


def _run(session_id: str, input_tokens: int):
    """One mcode run, from its stream to the verdict on it.

    Args:
        session_id: The conversation the run happened in.
        input_tokens: The input tokens the runtime reported.

    Returns:
        The events of the run and the verdict on it.
    """
    harness = McodeHarness()
    events = list(mcode.parse_stream(_mcode_stream(session_id, input_tokens)))
    return events, harness.classify_exit(0, events)


def test_a_run_that_reports_more_than_the_window_is_not_a_success():
    """The size the runtime reports decides whether the run worked.

    The runtime compacts a conversation that outgrows the window and
    writes no event for the compaction, so a run that went past the
    window may have lost its earlier turns -- and its answer would look
    like an answer.  Such a run is reported as the failure it is, and
    the failure names the window and the number that went past it.
    """
    events, outcome = _run(OBSERVED_SESSION, OVERFLOW_REPORT)
    result = events[-1]

    assert result.type == "result"
    assert result.is_error is True, (
        "the runtime reported %d tokens for a run in a %d-token window, "
        "and the run was still reported as a success" % (
            OVERFLOW_REPORT,
            mcode.MCODE_CONTEXT_MAX_TOKENS,
        )
    )
    assert str(mcode.MCODE_CONTEXT_MAX_TOKENS) in result.text
    assert str(OVERFLOW_REPORT) in result.text
    assert outcome.kind != contract.OUTCOME_OK
    assert str(mcode.MCODE_CONTEXT_MAX_TOKENS) in outcome.message
    assert str(OVERFLOW_REPORT) in outcome.message


def test_a_run_that_reports_inside_the_window_still_succeeds():
    """The ordinary path is unchanged: a run that fits is a success."""
    events, outcome = _run(OBSERVED_SESSION, SMALL_REPORT)
    result = events[-1]

    assert result.is_error is False
    assert outcome.kind == contract.OUTCOME_OK


def test_the_reported_size_decides_the_outcome(_empty_session_context):
    """Three reports, three different answers.

    Before the repair every one of them was answered the same way --
    a success -- which is what makes a number nobody reads a number
    that decides nothing.
    """
    outcomes = {}
    for reported in (SMALL_REPORT, OVERFLOW_REPORT, FAR_OVERFLOW_REPORT):
        _, outcome = _run(OBSERVED_SESSION, reported)
        outcomes[reported] = outcome

    assert outcomes[SMALL_REPORT].kind == contract.OUTCOME_OK
    assert outcomes[OVERFLOW_REPORT].kind != contract.OUTCOME_OK
    assert outcomes[FAR_OVERFLOW_REPORT].kind != contract.OUTCOME_OK
    assert outcomes[OVERFLOW_REPORT].message != outcomes[FAR_OVERFLOW_REPORT].message
    assert str(OVERFLOW_REPORT) in outcomes[OVERFLOW_REPORT].message
    assert str(FAR_OVERFLOW_REPORT) in outcomes[FAR_OVERFLOW_REPORT].message


def test_the_reported_size_is_what_the_conversation_holds(_empty_session_context):
    """The runtime's count is the authority on what a conversation holds.

    The adapter can only estimate the prompt it handed over; the
    runtime counted the tokens it really read -- the prompt, the tool
    output and the earlier turns of the conversation.  A conversation
    the runtime has answered for is measured with what it reported.
    """
    _run(OBSERVED_SESSION, OVERFLOW_REPORT)

    held = mcode.mcode_session_context([OBSERVED_SESSION])

    assert held >= OVERFLOW_REPORT, (
        "the runtime reported %d tokens for the conversation %r, and the "
        "ledger holds %d: the size the runtime reports is dropped, so "
        "the window is measured against the adapter's own estimate of "
        "the prompt instead" % (
            OVERFLOW_REPORT,
            OBSERVED_SESSION,
            held,
        )
    )


def test_the_next_turn_of_a_conversation_that_outgrew_the_window_is_refused(
    tmp_path, _empty_session_context
):
    """The turn after the overflow is refused, by name.

    A conversation that already holds more than the window fits cannot
    take another turn: the runtime would compact it, silently, and the
    run would go on with its earlier turns gone.
    """
    harness = McodeHarness()
    _run(OBSERVED_SESSION, OVERFLOW_REPORT)

    with pytest.raises(HarnessConfigError) as excinfo:
        harness.build_invocation(
            TaskInvocation(
                prompt="the next turn",
                cwd=str(tmp_path),
                session=SessionRef(pinned_session_id=OBSERVED_SESSION),
                mode=SessionMode.RESUME,
            )
        )

    message = str(excinfo.value)
    assert str(mcode.MCODE_CONTEXT_MAX_TOKENS) in message
    assert str(OVERFLOW_REPORT) in message


def test_a_conversation_that_the_runtime_answered_for_still_runs(
    tmp_path, _empty_session_context
):
    """A run that fits leaves a conversation that fits."""
    harness = McodeHarness()
    _run(OBSERVED_SESSION, SMALL_REPORT)

    invocation = harness.build_invocation(
        TaskInvocation(
            prompt="the next turn",
            cwd=str(tmp_path),
            session=SessionRef(pinned_session_id=OBSERVED_SESSION),
            mode=SessionMode.RESUME,
        )
    )

    assert invocation.argv, (
        "a conversation the runtime answered for inside the window is "
        "refused for the next turn"
    )


# ---------------------------------------------------------------------------
# 3. The skills and slash commands the workflow names
# ---------------------------------------------------------------------------


def test_the_workflow_skills_are_declared_one_by_one():
    """The list is the declaration: it names every skill the workflow uses."""
    for name in WORKFLOW_SKILLS:
        assert name in mcode.MCODE_SKILL_EQUIVALENTS, name
        assert f"/{name}" in mcode.MCODE_SLASH_COMMAND_EQUIVALENTS, name


def test_every_skill_in_the_repository_has_a_row():
    """A skill directory without a row is a skill nobody declared."""
    skills_dir = REPO_ROOT / ".claude" / "skills"

    for directory in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
        assert directory.name in mcode.MCODE_SKILL_EQUIVALENTS, directory.name


def test_every_row_says_how_the_backend_reaches_it():
    """A row without an entry point is a row that cannot be checked."""
    for row in mcode.mcode_skill_equivalents():
        assert row.level in (
            EquivalenceLevel.EQUIVALENT,
            EquivalenceLevel.PARTIAL,
            EquivalenceLevel.MISSING,
        ), row.name
        assert row.entry_point, row.name
        assert row.note, row.name
        assert row.source, row.name


def test_every_row_points_at_a_file_that_exists():
    """The entry point is a path, and the path is there."""
    for row in mcode.mcode_skill_equivalents():
        assert (REPO_ROOT / row.source).is_file(), row.source


def test_the_slash_commands_mirror_the_skills():
    """A slash command is the same material under another name."""
    for name in WORKFLOW_SKILLS:
        skill = mcode.MCODE_SKILL_EQUIVALENTS[name]
        command = mcode.MCODE_SLASH_COMMAND_EQUIVALENTS[f"/{name}"]
        assert command.source == skill.source
        assert command.level == skill.level


def test_a_repository_skill_is_found_from_a_sub_directory_of_the_workspace(
    tmp_path,
):
    """The runtime walks up to the git root; so does the harness.

    mcode finds a repository skill by walking up from the workspace to
    the git root, so a dispatch that runs in a sub-directory of a
    repository gets the skill the repository holds.  A harness that
    looks only in the workspace refuses a skill the runtime would have
    loaded -- and the refusal is the wrong answer twice over: it stops
    a task that could have run, and it says the skill is missing when
    the repository has it.
    """
    _write(tmp_path / ".git" / "HEAD", "ref: refs/heads/main\n")
    material = "ARCH-SKILL-MARKER\n"
    _write(
        tmp_path / ".claude" / "skills" / "arch-design" / "SKILL.md", material
    )
    cwd = tmp_path / "backend" / "sub"
    cwd.mkdir(parents=True)

    invocation = McodeHarness().build_invocation(
        TaskInvocation(
            prompt="p",
            cwd=str(cwd),
            required_skills=("arch-design",),
        )
    )

    assert material in _system_prompt(invocation.argv)


def test_the_skill_rows_name_the_entry_point_the_runtime_has():
    """The row says how the skill is loaded, not that it cannot be.

    mcode 0.8.0 discovers the workspace's ``.claude/skills`` itself,
    puts the front-matter name and description into the model's
    ``<available_skills>`` block, and the model loads the skill by
    name with the native skill tool.  A declaration that denies that
    is a declaration of the opposite of what happens.
    """
    rows = [
        row
        for row in mcode.mcode_skill_equivalents()
        if row.kind == contract.SKILL_KIND_SKILL
    ]
    assert rows, "the backend declares no skill row at all"

    for row in rows:
        note = row.note.lower()
        assert not any(phrase in note for phrase in BY_NAME_DENIALS), row.name
        assert "skill tool" in row.entry_point, row.name
        assert ".claude/skills" in note, row.name
        assert row.level != EquivalenceLevel.MISSING, row.name


def test_the_declaration_follows_the_capability_constant(monkeypatch):
    """The rows are derived from the capability, not written twice.

    A backend with no skill support declares no entry point and the
    dispatch is refused by name; a backend that loads skills natively
    declares the native skill tool.  The two cannot say different
    things, because one is computed from the other.
    """
    monkeypatch.setattr(mcode, "SKILL_SUPPORT", contract.SKILL_SUPPORT_NONE)

    rows = [
        row
        for row in mcode.mcode_skill_equivalents()
        if row.kind == contract.SKILL_KIND_SKILL
    ]
    assert rows

    for row in rows:
        assert row.level == EquivalenceLevel.MISSING, row.name
        assert "no skill support" in row.note, row.name


def test_the_slash_rows_name_the_surface_that_is_missing():
    """What is missing is the ``/name`` surface, not mcode itself.

    ``mcode exec`` exposes no slash-command invocation surface; that
    is what the row has to say.  The material still reaches the model
    by name through the native skill tool, so a row that claims mcode
    has no slash commands at all is writing down a gap that was never
    observed.
    """
    rows = [
        row
        for row in mcode.mcode_skill_equivalents()
        if row.kind == contract.SKILL_KIND_SLASH_COMMAND
    ]
    assert rows, "the backend declares no slash command row at all"

    for row in rows:
        note = row.note.lower()
        assert "no slash commands at all" not in note, row.name
        assert "/name" in note, row.name
        assert "skill tool" in note, row.name


def test_a_required_skill_is_injected_verbatim(tmp_path):
    """The entry point is the material, byte for byte."""
    material = "ARCH-SKILL-MARKER\nsecond line\n"
    _write(
        tmp_path / ".claude" / "skills" / "arch-design" / "SKILL.md", material
    )

    invocation = McodeHarness().build_invocation(
        TaskInvocation(
            prompt="p",
            cwd=str(tmp_path),
            required_skills=("arch-design",),
        )
    )

    assert material in _system_prompt(invocation.argv)


def test_a_required_skill_whose_material_is_absent_is_refused_by_name(
    tmp_path, monkeypatch
):
    """No entry point means the task cannot be run, and it says which one.

    The material is looked for in two places: the workspace -- the way
    the runtime finds it -- and the repository the harness ships in.
    Neither of them holds it here, so the dispatch is refused by name.
    The refusal happens where the command line is built, so no command
    line exists and no child is spawned.
    """
    monkeypatch.setattr(mcode, "mcode_harness_skill_root", lambda: None)

    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(
            TaskInvocation(
                prompt="p",
                cwd=str(tmp_path),
                required_skills=("arch-design",),
            )
        )

    message = str(excinfo.value)
    assert "arch-design" in message
    assert "SKILL.md" in message


def test_a_required_slash_command_is_injected_too(tmp_path):
    """The command spelling reaches the same material."""
    material = "REQ-SKILL-MARKER\n"
    _write(
        tmp_path / ".claude" / "skills" / "req-clarification" / "SKILL.md",
        material,
    )

    invocation = McodeHarness().build_invocation(
        TaskInvocation(
            prompt="p",
            cwd=str(tmp_path),
            required_skills=("/req-clarification",),
        )
    )

    assert material in _system_prompt(invocation.argv)


def test_a_skill_the_workflow_does_not_use_is_left_to_the_backend(tmp_path):
    """A name the table does not know is the backend's own business."""
    invocation = McodeHarness().build_invocation(
        TaskInvocation(
            prompt="p", cwd=str(tmp_path), required_skills=("code-review",)
        )
    )

    assert invocation.argv


def test_a_skill_the_backend_cannot_load_at_all_is_refused(monkeypatch, tmp_path):
    """The old rule still holds: no skill support means no skill."""
    monkeypatch.setattr(mcode, "SKILL_SUPPORT", "none")

    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(
            TaskInvocation(
                prompt="p", cwd=str(tmp_path), required_skills=("code-review",)
            )
        )

    assert "code-review" in str(excinfo.value)


def test_the_material_is_not_injected_twice(tmp_path):
    """A caller that already put the material in is not given it again."""
    material = "ARCH-SKILL-MARKER\n"
    _write(
        tmp_path / ".claude" / "skills" / "arch-design" / "SKILL.md", material
    )

    invocation = McodeHarness().build_invocation(
        TaskInvocation(
            prompt="p",
            cwd=str(tmp_path),
            system_instruction=material,
            required_skills=("arch-design",),
        )
    )

    assert _system_prompt(invocation.argv).count("ARCH-SKILL-MARKER") == 1


def test_the_callers_system_instruction_survives_verbatim(tmp_path):
    """The skill material is added; the caller's own text is not touched."""
    _write(
        tmp_path / ".claude" / "skills" / "arch-design" / "SKILL.md",
        "ARCH-SKILL-MARKER\n",
    )

    invocation = McodeHarness().build_invocation(
        TaskInvocation(
            prompt="p",
            cwd=str(tmp_path),
            system_instruction="CALLER-TEXT",
            required_skills=("arch-design",),
        )
    )

    value = _system_prompt(invocation.argv)
    assert value.startswith("CALLER-TEXT")
    assert "ARCH-SKILL-MARKER" in value


# ---------------------------------------------------------------------------
# 4. The skill a workflow phase depends on
# ---------------------------------------------------------------------------

#: The production modules that run one workflow phase, and the
#: repository skill each of them cannot be done without.
PHASE_SKILLS: Tuple[Tuple[str, str], ...] = (
    ("interviewer", "req-clarification"),
    ("arch_generator", "arch-design"),
    ("test_design_generator", "test-design"),
)


class _RequirementRecorder:
    """A coding tool that records what the dispatch in flight requires.

    The requirement travels with the dispatch rather than with one
    call, so what a double sees is the requirement itself -- and an
    empty one would mean the phase declared nothing.
    """

    def __init__(self) -> None:
        self.required: List[Tuple[str, ...]] = []

    def _record(self) -> None:
        from coding_tool import current_required_skills

        self.required.append(current_required_skills())

    def query(self, prompt, system_instruction=None, **kwargs) -> str:
        self._record()
        return "RECORDED"

    def query_json(self, prompt, system_instruction=None, **kwargs) -> dict:
        self._record()
        return {}


def test_every_workflow_phase_names_the_skill_it_depends_on():
    """A dependency nobody wrote down is a dependency nobody checks.

    The name is one the workflow's own skill list holds -- so a phase
    cannot depend on a skill the workflow does not invoke -- and the
    repository holds the material for it.
    """
    for module_name, skill in PHASE_SKILLS:
        module = importlib.import_module(module_name)

        declared = tuple(getattr(module, "REQUIRED_SKILLS", ()))
        assert declared, f"{module_name} declares no skill"
        assert skill in declared, f"{module_name} does not name {skill}"
        assert skill in mcode.MCODE_WORKFLOW_SKILLS, skill
        assert (
            REPO_ROOT / ".claude" / "skills" / skill / "SKILL.md"
        ).is_file(), skill


def test_the_interview_dispatch_carries_the_skill_it_depends_on(tmp_path):
    """The declaration reaches the dispatch, not only the module."""
    from interviewer import Interviewer

    tool = _RequirementRecorder()
    Interviewer(tool, tmp_path).scope_precheck("build a small tool")

    assert tool.required == [("req-clarification",)]


def test_the_architecture_dispatch_carries_the_skill_it_depends_on(tmp_path):
    """The declaration reaches the dispatch, not only the module."""
    from arch_generator import ArchGenerator

    tool = _RequirementRecorder()
    ArchGenerator(tool, tmp_path)._regenerate_chapter("Design Principles", "")

    assert tool.required == [("arch-design",)]


def test_the_test_design_dispatch_carries_the_skill_it_depends_on(tmp_path):
    """The declaration reaches the dispatch, not only the module."""
    from test_design_generator import TestDesignGenerator

    tool = _RequirementRecorder()
    try:
        TestDesignGenerator(tool, tmp_path).generate()
    except Exception:
        # What the phase does with the answer is not what this test is
        # about; the dispatch that carried the requirement is.
        pass

    assert tool.required, "the test design phase dispatched nothing"
    assert set(tool.required) == {("test-design",)}


def test_a_skill_is_found_in_the_repository_the_harness_ships_in(tmp_path):
    """The harness carries the material even when the workspace has none.

    A phase that depends on a skill runs in the plan's own directory,
    and the runtime finds the material by walking up from there.  A
    dispatch that runs somewhere else -- a temporary directory, a
    directory that is not a checkout -- finds nothing there, and the
    repository the harness ships in holds the same material.
    """
    source = mcode.mcode_skill_source(tmp_path, "arch-design")

    assert source is not None
    assert source.is_file()
    assert source.name == "SKILL.md"
    assert ".claude" in source.parts


def test_the_material_of_the_harness_repository_is_injected_verbatim(
    tmp_path, monkeypatch
):
    """The material that is found is the material that is injected.

    Byte for byte: a skill that is reworded on the way in is a
    different skill, and the model cannot tell a rule that was
    paraphrased from a rule that was dropped.
    """
    harness_repo = tmp_path / "harness-repo"
    material = "HARNESS-REPO-SKILL-MARKER\n"
    _write(
        harness_repo / ".claude" / "skills" / "arch-design" / "SKILL.md",
        material,
    )
    monkeypatch.setattr(mcode, "mcode_harness_skill_root", lambda: harness_repo)

    invocation = McodeHarness().build_invocation(
        TaskInvocation(
            prompt="p",
            cwd=str(tmp_path / "elsewhere"),
            required_skills=("arch-design",),
        )
    )

    assert material in _system_prompt(invocation.argv)


def test_the_workspace_wins_over_the_harness_repository(tmp_path, monkeypatch):
    """The runtime reads the workspace's own copy, so the harness uses it.

    Two copies of the same skill are two different skills, and the one
    the model actually read is the one in the workspace.
    """
    harness_repo = tmp_path / "harness-repo"
    _write(
        harness_repo / ".claude" / "skills" / "arch-design" / "SKILL.md",
        "HARNESS-REPO-MARKER\n",
    )
    monkeypatch.setattr(mcode, "mcode_harness_skill_root", lambda: harness_repo)

    workspace_material = "WORKSPACE-MARKER\n"
    _write(
        tmp_path / ".claude" / "skills" / "arch-design" / "SKILL.md",
        workspace_material,
    )

    invocation = McodeHarness().build_invocation(
        TaskInvocation(
            prompt="p",
            cwd=str(tmp_path),
            required_skills=("arch-design",),
        )
    )

    value = _system_prompt(invocation.argv)
    assert workspace_material in value
    assert "HARNESS-REPO-MARKER" not in value


def test_the_harness_repository_is_the_one_the_harness_ships_in():
    """The repository the harness ships in holds the repository skills."""
    root = mcode.mcode_harness_skill_root()

    assert root is not None
    assert (root / ".claude" / "skills").is_dir()
    assert (root / ".claude" / "skills" / "arch-design" / "SKILL.md").is_file()


def test_a_skill_that_is_nowhere_to_be_found_is_refused_by_name(
    tmp_path, monkeypatch
):
    """Neither the workspace nor the harness's repository has it.

    Then there is no way to reach the skill at all, and the dispatch is
    refused by name -- where the command line is built, so no command
    line exists and no child is spawned.
    """
    monkeypatch.setattr(mcode, "mcode_harness_skill_root", lambda: None)

    with pytest.raises(HarnessConfigError) as excinfo:
        McodeHarness().build_invocation(
            TaskInvocation(
                prompt="p",
                cwd=str(tmp_path),
                required_skills=("arch-design",),
            )
        )

    message = str(excinfo.value)
    assert "arch-design" in message
    assert "SKILL.md" in message


def test_the_dispatch_carries_the_requirement_into_the_invocation(
    tmp_path, monkeypatch
):
    """The requirement reaches the dispatch, not only the phase.

    ``_run_claude_interactive`` is the last step before the command
    line is built, so what it is handed is what the invocation carries
    -- and the invocation is where a backend reads the requirement.
    """
    from coding_tool import ClaudeCodingTool, require_skills

    captured = {}

    def _capture(self, prompt, system_instruction=None, **kwargs):
        captured["required_skills"] = kwargs.get("required_skills")
        return "ANSWER", "session-id", {}

    monkeypatch.setattr(
        ClaudeCodingTool, "_run_claude_interactive", _capture,
    )

    tool = ClaudeCodingTool(
        model="claude-3-5-haiku-20241022", cwd=str(tmp_path),
    )
    with require_skills(required_skills=("arch-design",)):
        answer = tool.query("p")

    assert answer == "ANSWER"
    assert captured["required_skills"] == ("arch-design",)
