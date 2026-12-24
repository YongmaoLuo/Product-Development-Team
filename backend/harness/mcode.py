"""The MiniMax Code (``mcode``) adapter for the harness layer.

Why this module exists
======================

The claude backend and the MiniMax Code backend are driven the same way
— build a command line, spawn it, read a stream of events out of it —
but their command lines are not the same command line. ``claude`` takes
``--session-id`` to create a conversation under a chosen id,
``--mcp-config`` to hand it MCP servers, ``--allowedTools`` to narrow
what it may touch, ``--permission-mode`` to say how it asks for
permission and ``--settings`` to load a settings file. ``mcode exec``
knows none of them: passing any one of them makes the command line
unrunnable, and the failure arrives as a usage error long after the
run was supposed to have started.

The same holds for the output. The layer above the harness reads one
vocabulary — claude's stream-json — and ``mcode exec --output-format
stream-json`` does not speak it. What mcode says was measured on the
CLI:

===========================  =========================================
mcode event                  what it carries
===========================  =========================================
``exec.started``             the run and the session
``session.started``          the session
``turn.started``             the turn
``item.started``             the beginning of an item
``item.completed``           a finished item — the agent's message
``turn.completed``           the model, the usage, the duration
``exec.completed``           the result: status, output, model, usage
===========================  =========================================

The usage block mcode reports names ``inputTokens``, ``outputTokens``,
``cacheReadTokens`` and ``totalTokens``. It has no cache *creation*
field, and it never will: the number was never counted.

This module owns the spelling of the mcode command line and the
translation of the mcode event stream, so that the runner above it
never has to know that ``mcode exec`` is not ``claude`` wearing a
different binary. It answers seven questions:

* :meth:`McodeHarness.capabilities` — what this backend can do.
* :meth:`McodeHarness.build_invocation` — the command line for a
  request.
* :meth:`McodeHarness._profile_env` — the environment the resolved
  MiniMax profile contributes.
* :meth:`McodeHarness.parse_stream` — the events the child's output
  turns into, in the vocabulary the layer above already speaks.
* :meth:`McodeHarness.classify_exit` — what an exit code meant.
* :meth:`McodeHarness.mcp_prepare` — the MCP servers a run gets, and
  the workspace that gets them.
* :meth:`McodeHarness.repo_instructions` — what the runtime did with
  the workspace's own instruction files.
* :meth:`McodeHarness.context_ceiling` — the context window this
  backend has, and what it does at the edge.
* :class:`SessionMap` — which real mcode conversation the id the
  caller pinned stands for. It is re-exported from
  :mod:`harness.session_map`, where it lives: the mapping is used by
  the layer *above* the adapters, and the claude path must not have to
  import this module to get there.

Three declarations live here as well, because a dispatch has to be
able to *ask* about them rather than assume them: the repository's own
instruction files (:data:`MCODE_REPO_INSTRUCTIONS`), the context window
(:data:`MCODE_CONTEXT_CEILING`), and the skills and slash commands the
workflow names (:data:`MCODE_SKILL_EQUIVALENTS` and
:data:`MCODE_SLASH_COMMAND_EQUIVALENTS`).

The rules this module holds to
------------------------------

1. **No claude-only flag is ever passed.** The five flags claude
   accepts are not options here; they are mistakes. The mcode command
   line is built from what ``mcode exec`` documents and nothing else.
2. **A model names its provider.** ``mcode`` spells a model as
   ``<provider>/<model>``. A bare model name is refused here, loudly,
   rather than handed over — mcode would fall back to some default and
   the run would answer as a different model than the one that was
   asked for, which is the kind of mistake nobody notices until the
   bill arrives.
3. **A created session names no id; a resumed one names a real one.**
   mcode cannot be asked to create a conversation under a chosen id,
   so the id a caller pins is not passed at creation. Resuming is the
   other way round: it needs the id of a conversation that exists, and
   those ids look like ``mvs_...``. A resume that cannot name such an
   id is a configuration error, because the alternative — running
   without ``--session`` — would answer in a brand-new conversation
   while the caller believed it continued the old one.
4. **The environment says MiniMax, not Anthropic.** The profile
   contributes ``MCODE_PROFILE``, ``HOME`` and ``MINIMAX_DATA_DIR``
   and nothing else. An ``ANTHROPIC_*`` variable left in the
   environment would point the run back at the provider this backend
   is meant to have left.
5. **The event stream is translated, not reinterpreted.** A message
   becomes an ``assistant`` event, a finished run becomes exactly one
   ``result`` event, and the result is the last event of the stream.
   An event the adapter does not know is kept rather than dropped.
6. **A number that was not reported stays missing.** mcode does not
   report cache creation tokens; the canonical usage says ``None``
   where a number would be a guess, and marks the count partial. Zero
   is a number that was counted. ``None`` is a number that was not.
7. **A pinned id is a key, not a session id.** The caller pins an id
   it can compute again (a uuid5 of the plan and the task); the CLI
   owns the id of the conversation that was really created, and only
   the CLI knows it. The mapping between the two is written down
   before the observed id is handed back — so a crash can only orphan
   a conversation, never strand an id nobody can resolve — and a
   mapping that cannot be written fails the call rather than losing
   the id. A mapping that is not there is a miss, not another
   session.
8. **MCP servers arrive through the workspace and leave no trace.**
   ``mcode exec`` has no ``--mcp-config`` — that is one of the five
   claude-only flags — so the only channel it reads is the workspace
   root's ``.mcp.json``. The adapter writes that file for the run and
   puts the workspace back exactly as it found it: the original bytes
   and the original mode, or no file at all when there was none. The
   file never leaves the workspace, is never larger than a mebibyte,
   and is handed over as it was given — ``${VAR}`` stays ``${VAR}``.
   A run that is *killed* cannot put the workspace back, so the
   adapter writes down what it is about to overwrite — in a recovery
   journal outside the workspace, holding the user's own file and not
   the credential — and the next start of any product entry point
   replays it.
9. **An exit code means the same thing here as anywhere else.** The
   verdict on an exit comes out of the table every adapter reads (see
   :mod:`harness.exit_codes`), because the layer above branches on the
   verdict and does not know which CLI produced the run. A code nothing
   describes is ``unknown``, and the verdict keeps the envelope — the
   ``exec.completed`` payload the run ended with — rather than throwing
   away the only thing that says what happened.

The external process is stubbed at the function boundary (test
decision point 2): building an invocation spawns nothing and reads
nothing, so the whole of this module is observable from the command
line it produces and from the events a recorded stream turns into.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import threading
import uuid
from collections.abc import Mapping
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, field, make_dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from harness.contract import (
    CONTEXT_OVERFLOW_COMPACT,
    CONTEXT_OVERFLOW_FAIL,
    HOOK_CHANNEL_PLUGIN,
    HOOK_CHANNEL_STREAM_EQUIVALENT,
    OUTCOME_MODEL_ERROR,
    EquivalenceLevel,
    HarnessCapabilities,
    HarnessConfigError,
    HarnessEvent,
    HarnessInvocation,
    HarnessOutcome,
    REPO_INSTRUCTIONS_LOADED,
    REPO_INSTRUCTIONS_LOADED_TRUNCATED,
    REPO_INSTRUCTIONS_NOT_LOADED,
    SKILL_KIND_SKILL,
    SKILL_KIND_SLASH_COMMAND,
    SKILL_SUPPORT_NATIVE,
    SKILL_SUPPORT_NONE,
    ContextCeiling,
    RepoInstructionFile,
    RepoInstructions,
    SessionMode,
    SkillEquivalent,
    TaskInvocation,
    assert_hook_channels,
    capability_missing_error,
    check_context_ceiling,
    estimate_tokens,
    resolve_permission_mode,
    unknown_tools,
    validate_advisor,
    validate_effort,
)
from harness.exit_codes import classify_exit as _classify_exit
from harness import session_map as _session_map
from harness.session_map import (
    MCODE_SESSION_ID_RE,
    SessionIdNotResumable,
    SessionMap,
    _write_mapping,
)
from config_paths import STATE_DIR
from capacity_wait import (
    MCODE_QUOTA_KIND,
    WAIT_UNKNOWN,
    classify_mcode_capacity_failure,
)
from file_lock_protocol import socket_path
from mcode_profiles import MCODE_HARNESS, ProfileBinding, profile_env

__all__ = [
    "MCODE_BINARY",
    "MCODE_SESSION_PREFIX",
    "MCODE_SESSION_ID_RE",
    "CLAUDE_ONLY_FLAGS",
    "CONTEXT_FILE_NAME",
    "DEFAULT_ADVISOR",
    "HOOK_BUDGET_S",
    "HOOK_SCRIPT_NAME",
    "HOOK_TIMEOUT_S",
    "LOCK_WAIT_S",
    "MCP_RESTORE_DIR_ENV",
    "MCP_RESTORE_EVENT",
    "MCODE_CONTEXT_CEILING",
    "MCODE_CONTEXT_HEADROOM_TOKENS",
    "MCODE_CONTEXT_MAX_TOKENS",
    "MCODE_REPO_INSTRUCTIONS",
    "MCODE_REPO_INSTRUCTION_FILES",
    "MCODE_REPO_INSTRUCTION_MAX_BYTES",
    "MCODE_REPO_SKILLS",
    "MCODE_SKILL_ENTRY_POINT",
    "MCODE_SKILL_EQUIVALENTS",
    "MCODE_SLASH_COMMAND_EQUIVALENTS",
    "MCODE_WORKFLOW_SKILLS",
    "MCODE_WORKFLOW_SKILL_BY_PHASE",
    "NATIVE_PATH_KEYS",
    "NATIVE_PRIMARY_PATH_KEY",
    "NATIVE_WRITE_TOOLS",
    "PARSE_ERROR_TYPE",
    "PLUGIN_NAME",
    "UNKNOWN_EVENT_TYPE",
    "GuardPlan",
    "McodeHarness",
    "McodeProfileExhausted",
    "McodeQuotaFailure",
    "SessionIdNotResumable",
    "SessionMap",
    "classify_mcode_quota_failure",
    "guard_env",
    "hook_script_source",
    "hooks_document",
    "install_plugin",
    "is_native_write",
    "map_native_payload",
    "mcode_check_context_window",
    "mcode_conversation_keys",
    "mcode_conversation_of",
    "mcode_context_overflow",
    "mcode_effective_overflow",
    "mcode_injected_repo_instructions",
    "mcode_failure_text",
    "mcode_harness_skill_root",
    "mcode_link_conversation",
    "mcode_missing_skills",
    "mcode_repo_instructions",
    "mcode_record_reported_context",
    "mcode_record_session_context",
    "mcode_reset_session_context",
    "mcode_session_context",
    "mcode_start_session_context",
    "mcode_skill_equivalents",
    "mcode_skill_material",
    "mcode_skill_source",
    "mcode_truncated_repo_instructions",
    "mcode_unreachable_skills",
    "native_path_keys",
    "native_target_path",
    "parse_stream",
    "pending_mcp_files",
    "resolve_advisor",
    "resolve_effort",
    "rotate_mcode_profile",
    "guard_plan",
    "guard_prepare",
    "plugin_manifest",
    "plugin_root",
    "recover_pending_mcp_restores",
    "restore_pending_mcp_files",
]

logger = logging.getLogger(__name__)

#: A path, spelled the way a caller spells it.
PathLike = Union[str, Path]

#: The MiniMax Code binary, as it is spelled on ``PATH``.
MCODE_BINARY = "mcode"


#: The advisor a run consults when the caller names none.
#:
#: It is named here rather than left to the CLI so that the decision is
#: on the record: the command line says which model was asked for a
#: second opinion, and a run whose bill nobody can explain is a run
#: whose settings nobody can reproduce.
DEFAULT_ADVISOR = "minimax/MiniMax-M4"


def resolve_advisor(advisor: Optional[str]) -> str:
    """The advisor a run should consult.

    ``None`` means the caller named none, and the default advisor is
    the answer. ``off`` means "consult nobody", and is a decision like
    any other: it is passed on rather than dropped, so the command
    line says what the run did.

    Args:
        advisor: The advisor the caller named, or ``None``.

    Returns:
        The advisor to consult: ``provider/model``, or ``off``.

    Raises:
        HarnessConfigError: The advisor is neither ``off`` nor a
            ``provider/model`` pair. The refusal happens here, before
            a command line exists, so nothing is spawned under a
            setting the caller did not ask for.
    """
    if advisor is None:
        return DEFAULT_ADVISOR
    return validate_advisor(advisor)


def resolve_effort(effort: Optional[str]) -> Optional[str]:
    """The reasoning effort a run should use.

    Args:
        effort: The effort the caller named, or ``None``.

    Returns:
        The effort, or ``None`` when the caller named none. A request
        that names no effort gets no flag: the backend's own default
        then applies, and that default is the CLI's business.

    Raises:
        HarnessConfigError: The effort is not one of the five levels the
            vocabulary has. The refusal happens here, before a command
            line exists.
    """
    if effort is None:
        return None
    return validate_effort(effort)


#: The prefix every MiniMax Code session id carries. The CLI mints
#: them as ``mvs_`` followed by a uuid without its dashes.
MCODE_SESSION_PREFIX = "mvs_"

#: The shape of a real MiniMax Code session id — ``MCODE_SESSION_ID_RE``
#: — is imported from :mod:`harness.session_map`, where the mapping
#: that stores such ids lives. It is re-exported here so the name
#: keeps resolving where it always did.

#: The flags claude accepts and ``mcode exec`` does not. None of them
#: may appear on an mcode command line.
CLAUDE_ONLY_FLAGS: Tuple[str, ...] = (
    "--session-id",
    "--mcp-config",
    "--allowedTools",
    "--permission-mode",
    "--settings",
)

#: The permission policies ``mcode exec --permission`` accepts.
#:
#: Its own help says so: "permission policy: smart, full, or off (ask
#: requires TUI/ACP) (default: "smart")".  A value outside this list is
#: a command line the CLI refuses, so the table below may only name
#: these three.
MCODE_PERMISSION_VALUES: Tuple[str, ...] = ("smart", "full", "off")

#: Whether this backend can load a skill by name.
#:
#: MiniMax Code ships a ``skill`` tool, and it discovers the
#: workspace's own ``.claude/skills`` on its own: the front-matter name
#: and description of every skill it finds reach the model, and the
#: model loads one by name with that tool.  A task that needs a skill
#: can therefore be run by it.
SKILL_SUPPORT = SKILL_SUPPORT_NATIVE

#: What each permission mode a request may name means on this backend.
#:
#: The two CLIs do not share a permission model.  claude has four
#: modes and mcode has three policies, and they line up for exactly
#: one of them.  The table says so, per mode, with a level and a note:
#:
#: * ``mcode_value`` -- what ``--permission`` is set to, or ``None``
#:   when the mode has no counterpart here;
#: * ``level`` -- how close the answer is (see
#:   :class:`harness.contract.EquivalenceLevel`);
#: * ``note`` -- what the difference actually is, in words.
#:
#: The note is not decoration.  A mode with no counterpart is refused,
#: and the refusal quotes the note: the caller is told what the two
#: backends do differently instead of being told only that they do.
PERMISSION_MODE_EQUIVALENTS: Dict[str, Dict[str, Any]] = {
    "default": {
        "mcode_value": "smart",
        "level": EquivalenceLevel.PARTIAL,
        "note": (
            "claude's default asks a person before it acts; mcode's "
            "smart applies a policy of its own, because its 'ask' "
            "policy needs a TUI or an ACP session and an exec run is "
            "neither. The same job, different authority: the run "
            "proceeds where claude's would have stopped."
        ),
    },
    "acceptEdits": {
        "mcode_value": None,
        "level": EquivalenceLevel.MISSING,
        "note": (
            "claude's acceptEdits accepts file edits and asks about "
            "everything else. mcode's three policies have no such "
            "split: 'smart' decides for itself and 'full' stops asking "
            "about anything, so no policy here accepts edits and asks "
            "about the rest."
        ),
    },
    "plan": {
        "mcode_value": None,
        "level": EquivalenceLevel.MISSING,
        "note": (
            "claude's plan reads and plans and does not act. mcode has "
            "no read-only policy: 'off' is the opposite of 'full' "
            "rather than a plan mode, and a run under 'smart' or "
            "'full' may write."
        ),
    },
    "bypassPermissions": {
        "mcode_value": "full",
        "level": EquivalenceLevel.EQUIVALENT,
        "note": (
            "the same permission under another name: the run asks for "
            "nothing and is stopped by nothing. Neither CLI has a "
            "person to ask, which is why an unattended dispatch runs "
            "under this one on both."
        ),
    },
}

#: What each tool a request may name is on this backend.
#:
#: The rows are read off the MiniMax Code tool schemas themselves --
#: the arguments each tool takes, not a description of what it is for.
#: The three keys are:
#:
#: * ``mcode_tool`` -- the tool that takes the call here, or ``None``
#:   when this backend has no counterpart;
#: * ``level`` -- how close the answer is;
#: * ``note`` -- the difference, in words.
#:
#: A tool that is only partly the same is not a missing tool: the
#: difference is written down here, and a task that needs the tool can
#: still be run.  A tool with no counterpart at all is a task that
#: cannot be run by this backend, and the request is refused by name.
TOOL_EQUIVALENCE: Dict[str, Dict[str, Any]] = {
    "Bash": {
        "mcode_tool": "bash",
        "level": EquivalenceLevel.PARTIAL,
        "note": (
            "mcode's bash takes {command, timeout}; claude's also takes "
            "a description and a run_in_background flag. Every call is "
            "stateless as to the working directory: it starts from the "
            "same fixed default directory in a fresh shell, so a `cd` "
            "only affects that one call."
        ),
    },
    "Read": {
        "mcode_tool": "read",
        "level": EquivalenceLevel.PARTIAL,
        "note": (
            "mcode's read takes {path, offset, limit} where claude's "
            "takes {file_path, offset, limit}; the local-filesystem and "
            "cloud-sandbox hosts also take a pages range for PDFs and "
            "read a .ipynb as cells."
        ),
    },
    "Edit": {
        "mcode_tool": "edit",
        "level": EquivalenceLevel.EQUIVALENT,
        "note": (
            "the same {file_path, old_string, new_string, replace_all} "
            "arguments, and the same rule: read the file before editing "
            "it."
        ),
    },
    "Write": {
        "mcode_tool": "write",
        "level": EquivalenceLevel.PARTIAL,
        "note": (
            "mcode's write takes {path, content} where claude's takes "
            "{file_path, content}; the file is created when it is "
            "missing and overwritten when it is not."
        ),
    },
    "Grep": {
        "mcode_tool": "grep",
        "level": EquivalenceLevel.PARTIAL,
        "note": (
            "mcode's grep takes {pattern, path, glob, ignoreCase, "
            "literal, context, limit}; claude's also has an output_mode "
            "and a multiline flag, and mcode's pattern is a regular "
            "expression that literal=true turns into plain text."
        ),
    },
    "Glob": {
        "mcode_tool": "glob",
        "level": EquivalenceLevel.EQUIVALENT,
        "note": (
            "the same {pattern, path} arguments -- mcode's adds a limit "
            "on how many paths come back -- and its local hosts leave "
            "the files .gitignore excludes out of the result."
        ),
    },
    "WebFetch": {
        "mcode_tool": "web_fetch",
        "level": EquivalenceLevel.EQUIVALENT,
        "note": (
            "the same {url, prompt} arguments, though mcode's prompt is "
            "ignored locally, and it adds an HTTP method."
        ),
    },
    "WebSearch": {
        "mcode_tool": "web_search",
        "level": EquivalenceLevel.EQUIVALENT,
        "note": (
            "the same {query} argument; mcode's also takes a result "
            "count, a freshness window and a search type."
        ),
    },
    "Task": {
        "mcode_tool": "task",
        "level": EquivalenceLevel.PARTIAL,
        "note": (
            "the same {description, prompt, subagent_type} arguments, "
            "but the subagent types are this backend's own -- mavis, "
            "bunny, explore, worker, verifier -- and not claude's."
        ),
    },
    "NotebookEdit": {
        "mcode_tool": None,
        "level": EquivalenceLevel.MISSING,
        "note": (
            "this backend has file tools -- write, edit, apply_patch -- "
            "and its read renders a notebook as cells, but nothing here "
            "edits a notebook cell, so a task that needs one cannot be "
            "run by it."
        ),
    },
    "TodoWrite": {
        "mcode_tool": "todowrite",
        "level": EquivalenceLevel.PARTIAL,
        "note": (
            "mcode's todowrite takes {todos: [{content, status, "
            "priority}]}; claude's takes {todos: [{content, status, "
            "activeForm}]}, so the label of the item in progress is a "
            "priority here rather than a second spelling of the item."
        ),
    },
}

# ---------------------------------------------------------------------------
# The repository's own instruction files
# ---------------------------------------------------------------------------

#: The instruction files the MiniMax Code runtime looks for, in the
#: order it looks for them.
#:
#: The runtime reads a workspace's rules by itself: it walks from the
#: project root down to the working directory and, in each of those
#: directories, reads ``CLAUDE.md`` first and ``AGENTS.md`` second,
#: keeping the first file that carries rules. The rules therefore reach
#: the model whether or not this adapter knows about them -- which is
#: exactly why the adapter must not paste them in as well.
#:
#: The table names the two files of one directory; the observation
#: below reports the directory the run happens in, which is the
#: workspace root of a normal dispatch.
MCODE_REPO_INSTRUCTION_FILES: Tuple[str, ...] = ("CLAUDE.md", "AGENTS.md")

#: The largest project-instruction file the runtime reads, in bytes.
#:
#: The runtime reads a file of at most this size whole. A bigger one is
#: read up to the ceiling and marked as truncated, so that an operator
#: can tell "the rules are in" from "half the rules are in".
MCODE_REPO_INSTRUCTION_MAX_BYTES = 32 * 1024

#: What this backend does with the workspace's own instruction files.
#:
#: ``auto_loaded`` is the fact that matters: the runtime reads them
#: itself, so ``inject`` is ``False`` -- the adapter must not put them
#: in the system prompt as well, because a model that reads the same
#: rules twice cannot be told apart from a model that read them once
#: and obeyed them differently.
MCODE_REPO_INSTRUCTIONS = RepoInstructions(
    files=(),
    max_bytes=MCODE_REPO_INSTRUCTION_MAX_BYTES,
    auto_loaded=True,
    inject=False,
)

# ---------------------------------------------------------------------------
# The context window
# ---------------------------------------------------------------------------

#: The context window of the model this backend runs by default, in
#: tokens.
#:
#: The number is the configured model's ``limit.context`` -- 512000 for
#: ``minimax/MiniMax-M3.1-Flash``. The runtime offers a larger window
#: as an option, but it is not turned on here, so the window a run
#: actually has is this one.
MCODE_CONTEXT_MAX_TOKENS = 512_000

#: What this backend does with a conversation that outgrows its window.
#:
#: It refuses, and the refusal happens before the spawn.  The runtime
#: does compact a conversation that outgrows the window -- it picks the
#: point itself -- but what it does *not* do is say so: the ``mcode
#: exec`` stream carries ``exec.started``, ``exec.completed``,
#: ``item.started``, ``item.completed``, ``session.started``,
#: ``turn.started`` and ``turn.completed``, and no event of that
#: vocabulary says that a compaction happened.  A compaction nobody can
#: see is not a capability to declare: the run would go on with its
#: earlier turns gone, and the answer would look like an answer.  So
#: the overflow is declared as the failure it is, and the dispatch is
#: refused by name instead.
#:
#: The refusal is measured with the shared ruler --
#: :func:`harness.contract.check_context_ceiling` and
#: :func:`harness.contract.estimate_tokens` -- the same estimate the
#: claude path uses for its own prompt budget, so the two backends are
#: measured with one ruler instead of two that happen to look alike.
#:
#: If a compaction event ever reaches the canonical stream, this
#: declaration can become ``compact`` -- but only together with that
#: event and with a test that asserts the evidence exists.  One of the
#: two, never both: a declared compaction without evidence behind it
#: is a compaction nobody can rely on having happened.
MCODE_CONTEXT_CEILING = ContextCeiling(
    max_tokens=MCODE_CONTEXT_MAX_TOKENS,
    on_overflow=CONTEXT_OVERFLOW_FAIL,
    compact_threshold_tokens=0,
    observable=False,
    note=(
        "the MiniMax runtime compacts a conversation that outgrows the "
        "window and picks the point itself, but mcode exec writes no "
        "event for the compaction -- its event vocabulary carries none "
        "that says a compaction happened -- so the compaction cannot be "
        "observed from here, and an unobservable compaction is not "
        "declared as a capability: the overflow is declared as a "
        "failure and the dispatch is refused by name before the spawn; "
        "the claude path is measured with the same estimate "
        "(contract.estimate_tokens) and the same check "
        "(contract.check_context_ceiling), so the two backends are "
        "measured with one ruler"
    ),
)

# ---------------------------------------------------------------------------
# The context a conversation has already accumulated
# ---------------------------------------------------------------------------

#: The room left inside the window for the part of a conversation the
#: adapter cannot count.
#:
#: What the adapter hands over is only half of a conversation: the
#: model's own answers and the tool output that came back sit in the
#: window too, and neither of them is in a number the adapter can
#: measure.  A conversation that already holds turns is therefore
#: measured against a window this much smaller -- one eighth of the
#: window the model has -- so the dispatch is refused while there is
#: still room for what the adapter cannot see.  A conversation that
#: holds nothing yet is measured against the whole window, exactly as
#: it was before: a first turn has nothing to compact.
MCODE_CONTEXT_HEADROOM_TOKENS = 64_000

#: What each conversation holds already, in tokens, as the adapter
#: measured it.
#:
#: This is an estimate: it counts the prompt and the system
#: instruction the adapter handed over, and nothing else.  The model's
#: own answers, the tool output that came back and the earlier turns of
#: the conversation are in the window too, and none of them is in a
#: number this adapter can measure.  What the runtime reported is in
#: :data:`_REPORTED_CONTEXT`, and that is the number a conversation is
#: measured with as soon as the runtime has answered for it.
#:
#: Keyed by the conversation, not by the name a request happened to
#: carry: the id the CLI minted and the id the caller pinned on it are
#: two names for one conversation, and the count belongs to the
#: conversation.  A turn is written under the names it carried, and a
#: later turn is charged the larger of what it finds -- never the sum,
#: which would count one conversation twice.
#:
#: The ledger is process-wide because a conversation outlives the
#: adapter that started it: the same conversation is continued by a
#: later dispatch, in the same process, and the context it holds
#: belongs to the conversation rather than to the adapter.
_SESSION_CONTEXT: Dict[str, int] = {}

#: What each conversation holds, as the runtime reported it.
#:
#: The runtime counted the tokens it really read -- the prompt, the
#: tool output and the earlier turns of the conversation -- and that
#: count is the authority on what the conversation holds.  The
#: adapter's own estimate is a guess about one part of it, so a
#: conversation the runtime has answered for is measured with what it
#: reported and not with the estimate.
#:
#: Keyed by the conversation, like the estimate it outranks.
_REPORTED_CONTEXT: Dict[str, int] = {}

#: The conversation a name stands for, when it is not the conversation
#: itself.
#:
#: A create turn is dispatched under the id the caller pinned, and the
#: turn that continues it carries the id the CLI minted.  The plan
#: records the two as one conversation; this is where the adapter
#: learns that, so a continuation is charged for the turns it inherits
#: instead of being measured as if the conversation held nothing.
_SESSION_CONVERSATION: Dict[str, str] = {}

#: The lock that guards the ledger.
_SESSION_CONTEXT_LOCK = threading.Lock()


def mcode_conversation_keys(req: TaskInvocation) -> Tuple[str, ...]:
    """The ids one request's conversation is known by.

    A conversation is known by two ids: the one the CLI minted for it
    and the one the caller pinned on it.  A request carries either of
    them, or both.

    Args:
        req: The request to read.

    Returns:
        The ids, in the order the reference holds them; empty when the
        request names no conversation at all.
    """
    session = req.session
    if session is None:
        return ()
    return tuple(
        key
        for key in (session.session_id, session.pinned_session_id)
        if key
    )


def mcode_conversation_of(key: str) -> str:
    """The conversation a name stands for.

    Args:
        key: The name a request carried.

    Returns:
        The conversation it names.  A name the plan has not recorded
        against a conversation is the conversation itself.
    """
    return _SESSION_CONVERSATION.get(key, key)


def mcode_link_conversation(pinned: str, observed: str) -> None:
    """Record that the pinned key names the conversation the CLI minted.

    Two ids answer the same question -- "which conversation is this?"
    -- and the plan's own record says which is which.  The ledger that
    holds what a conversation has accumulated is written under the name
    the request carried, and a continuation that carries the other
    name has to find it there.

    A key recorded against a second conversation names *that* one: what
    the first conversation held is not what the second one holds, so
    the second one starts empty.

    Args:
        pinned: The key the caller pinned.
        observed: The id the CLI minted for the conversation.

    Returns:
        Nothing.
    """
    if not pinned or not observed or pinned == observed:
        return
    with _SESSION_CONTEXT_LOCK:
        if _SESSION_CONVERSATION.get(pinned) == observed:
            return
        carried = _SESSION_CONTEXT.pop(pinned, 0)
        carried_reported = _REPORTED_CONTEXT.pop(pinned, 0)
        _SESSION_CONVERSATION[pinned] = observed
        _SESSION_CONTEXT[observed] = max(
            _SESSION_CONTEXT.get(observed, 0), carried
        )
        _REPORTED_CONTEXT[observed] = max(
            _REPORTED_CONTEXT.get(observed, 0), carried_reported
        )


def mcode_session_context(keys: Iterable[str]) -> int:
    """The context a conversation holds already, in tokens.

    What the runtime reported is the authority: it counted the tokens
    it really read.  The adapter's own estimate is what a conversation
    the runtime has not answered for yet is measured with -- a
    conversation that started somewhere else is measured from the turn
    that arrives here.

    Args:
        keys: The ids the conversation is known by.

    Returns:
        The number of tokens the conversation holds.  Zero when this
        adapter has handed the conversation nothing and the runtime has
        reported nothing about it either.
    """
    known = [key for key in keys if key]
    if not known:
        return 0
    with _SESSION_CONTEXT_LOCK:
        reported = max(
            (
                _REPORTED_CONTEXT.get(mcode_conversation_of(key), 0)
                for key in known
            ),
            default=0,
        )
        if reported:
            return reported
        return max(
            (
                _SESSION_CONTEXT.get(mcode_conversation_of(key), 0)
                for key in known
            ),
            default=0,
        )


def mcode_record_session_context(keys: Iterable[str], tokens: int) -> None:
    """Remember what a conversation holds after this turn.

    This is the adapter's own estimate of the part it handed over.  It
    is what a conversation is measured with until the runtime reports
    what the conversation really holds -- see
    :func:`mcode_record_reported_context`.

    Args:
        keys: The ids the conversation is known by.
        tokens: The estimate the conversation holds now.
    """
    known = [key for key in keys if key]
    if not known:
        return
    with _SESSION_CONTEXT_LOCK:
        for key in known:
            _SESSION_CONTEXT[mcode_conversation_of(key)] = tokens


def mcode_record_reported_context(keys: Iterable[str], tokens: int) -> None:
    """Remember what a conversation holds, as the runtime reported it.

    The runtime counted the tokens it really read -- the prompt, the
    tool output and the earlier turns of the conversation -- so its
    count is the authority on what the conversation holds.  It replaces
    the adapter's estimate of the part it handed over: a conversation
    measured against a guess is measured against a number nobody can
    check, and the next turn of that conversation is the one that goes
    on with the earlier turns gone.

    Args:
        keys: The ids the conversation is known by.
        tokens: The number of input tokens the runtime reported.
    """
    known = [key for key in keys if key]
    if not known:
        return
    with _SESSION_CONTEXT_LOCK:
        for key in known:
            _REPORTED_CONTEXT[mcode_conversation_of(key)] = tokens


def mcode_reset_session_context() -> None:
    """Forget every conversation's context.

    The ledger is process-wide, so a test that measures a conversation
    asks for an empty one first.

    Returns:
        Nothing.
    """
    with _SESSION_CONTEXT_LOCK:
        _SESSION_CONTEXT.clear()
        _REPORTED_CONTEXT.clear()
        _SESSION_CONVERSATION.clear()


def mcode_start_session_context(keys: Iterable[str]) -> None:
    """Start a new conversation under the names a request carried.

    A create opens a new conversation: what those names held before
    belonged to the conversation they used to name, and the new one
    starts empty.  The names stop pointing at the old conversation as
    well -- until the plan records the new one, the key names itself.

    Args:
        keys: The ids the conversation is known by.

    Returns:
        Nothing.
    """
    known = [key for key in keys if key]
    if not known:
        return
    with _SESSION_CONTEXT_LOCK:
        for key in known:
            conversation = mcode_conversation_of(key)
            _SESSION_CONTEXT.pop(conversation, None)
            _REPORTED_CONTEXT.pop(conversation, None)
            _SESSION_CONVERSATION.pop(key, None)


def mcode_effective_overflow(ceiling: ContextCeiling) -> str:
    """What the runtime path really does when the context runs out.

    A backend that compacts without saying so has a compaction nobody
    can rely on having happened: the run goes on, the earlier turns are
    gone, and the answer looks like an answer.  The MiniMax runtime
    compacts exactly like that -- ``mcode exec`` writes no event for a
    compaction -- so the runtime path treats the overflow as what it
    is, a failure: the dispatch is refused before the spawn instead of
    running on with a conversation that lost its earlier turns.

    Args:
        ceiling: The declared window and behaviour.

    Returns:
        :data:`harness.contract.CONTEXT_OVERFLOW_FAIL` when the
        declared compaction has no evidence to show for it, and the
        declared behaviour otherwise.
    """
    if (
        ceiling.on_overflow == CONTEXT_OVERFLOW_COMPACT
        and not ceiling.observable
    ):
        return CONTEXT_OVERFLOW_FAIL
    return ceiling.on_overflow


def mcode_check_context_window(
    ceiling: ContextCeiling,
    accumulated: int,
    *texts: Optional[str],
) -> int:
    """Refuse a dispatch whose conversation does not fit the window.

    The whole conversation is measured, not this turn alone: what it
    holds already plus what this turn adds.  The ruler is the one the
    claude path uses (:func:`harness.contract.estimate_tokens`), so the
    two backends are measured the same way.

    A conversation that holds nothing yet is measured the way the
    contract measures a first turn -- through
    :func:`harness.contract.check_context_ceiling` -- because a first
    turn has nothing to compact and is refused exactly as it was
    before.

    A conversation that already holds turns is refused while there is
    still room for what the adapter cannot measure, and only when the
    declared overflow has no evidence to show for it: a compaction that
    says so is the runtime's business, and a compaction nobody can see
    is handled as the failure it is.

    Args:
        ceiling: The window to measure against.
        accumulated: The context the conversation holds already, in
            tokens.
        texts: The texts this turn adds.

    Returns:
        The estimate of the whole conversation, in tokens.

    Raises:
        HarnessConfigError: The conversation does not fit the window.
    """
    if accumulated <= 0:
        # Nothing has been accumulated yet: the contract's own check,
        # so a first turn is measured and refused exactly as before.
        return check_context_ceiling(ceiling, *texts)

    turn = sum(estimate_tokens(text) for text in texts)
    total = accumulated + turn
    if not ceiling.max_tokens:
        return total
    if mcode_effective_overflow(ceiling) != CONTEXT_OVERFLOW_FAIL:
        # The runtime compacts and says so: the conversation goes on,
        # and the operator can see that it did.
        return total

    limit = max(0, ceiling.max_tokens - MCODE_CONTEXT_HEADROOM_TOKENS)
    if total > limit:
        raise HarnessConfigError(
            f"this conversation does not fit the context window: it "
            f"holds about {accumulated} tokens already and this turn "
            f"adds about {turn}, so it needs about {total} tokens, and "
            f"the context window of this backend is {ceiling.max_tokens} "
            f"tokens (a conversation that already holds turns is refused "
            f"at {limit} tokens, which leaves room for the model's own "
            f"answers and the tool output that the adapter cannot "
            f"count). {ceiling.note}"
        )
    return total


def mcode_context_overflow(usage: Optional[Dict[str, Any]]) -> Optional[str]:
    """The failure a run that went past the window is.

    The runtime reports what it read, and that number is the only one
    that says how much of the window the run really used: the adapter
    can only estimate the prompt it handed over.  A run whose reported
    input tokens are past the window this backend declares has run out
    of window, and the MiniMax runtime compacts a conversation that
    outgrows its window -- silently, because ``mcode exec`` writes no
    event for a compaction.  So the earlier turns of that conversation
    may be gone and the answer cannot be trusted: the run is reported
    as the failure it is, and the failure names the window and the
    number that went past it.

    Args:
        usage: The canonical usage block the run reported, or ``None``.

    Returns:
        The failure, naming the window and the reported count, or
        ``None`` when the run stayed inside the window.
    """
    if not isinstance(usage, dict):
        return None
    reported = _count(usage.get("input_tokens"))
    if reported is None or reported < 0:
        return None
    limit = MCODE_CONTEXT_CEILING.max_tokens
    if not limit or reported <= limit:
        return None
    return (
        f"the runtime reported {reported} input tokens for this run, and "
        f"the context window this backend declares is {limit} tokens: "
        f"the run went past the window it declared. The MiniMax runtime "
        f"compacts a conversation that outgrows its window and writes no "
        f"event for the compaction, so the earlier turns of this "
        f"conversation may be gone and this answer cannot be trusted. "
        f"The run is reported as a failure."
    )


def _apply_context_ceiling(result: Dict[str, Any]) -> Dict[str, Any]:
    """Fail a run that reported more context than the window holds.

    The run's own status says whether the model answered; this says
    whether the answer could be trusted at all.  A run whose reported
    input tokens are past the window has already lost part of its
    conversation, so it is not a successful run -- and the failure
    travels with the result, so a reader of the run cannot mistake it
    for an answer.

    Args:
        result: The canonical result event of the run.

    Returns:
        The result event, failed when the run went past the window.
    """
    overflow = mcode_context_overflow(result.get("usage"))
    if overflow is None:
        return result

    result["is_error"] = True
    answered = result.get("result")
    result["result"] = (
        f"{answered}\n\n{overflow}"
        if isinstance(answered, str) and answered
        else overflow
    )
    return result


# ---------------------------------------------------------------------------
# The skills and slash commands the workflow names
# ---------------------------------------------------------------------------

#: Every skill this repository ships.
#:
#: The list is a declaration, not a discovery: a skill directory that
#: is not in this table is a skill nobody has written down how to
#: reach, and the test that checks this table against the repository
#: is what turns that into a failure instead of a silence.
MCODE_REPO_SKILLS: Tuple[str, ...] = (
    "arch-design",
    "frontend-feature-map",
    "req-clarification",
    "test-design",
)

#: The skills the PDT workflow itself invokes by name, in the order
#: the workflow's phases use them.
#:
#: These are the ones a dispatch has to have an entry point for: phase
#: 1 is req-clarification, phase 3 is arch-design and phase 4 is
#: test-design.
#:
#: The names are written down once, in
#: :data:`MCODE_WORKFLOW_SKILL_BY_PHASE`, and this table is derived from
#: it -- so the phases that depend on a skill quote that map instead of
#: carrying a second list of names.
MCODE_WORKFLOW_SKILL_BY_PHASE: Dict[str, str] = {
    "interview": "req-clarification",
    "architecture": "arch-design",
    "test_design": "test-design",
}

MCODE_WORKFLOW_SKILLS: Tuple[str, ...] = tuple(
    MCODE_WORKFLOW_SKILL_BY_PHASE.values()
)

#: How the material of a repository skill reaches the model when this
#: backend loads skills natively.
#:
#: mcode 0.8.0 discovers ``<workspace>/.claude/skills/<name>/SKILL.md``
#: on its own, puts the front-matter name and description into the
#: model's ``<available_skills>`` block, and loads the skill when the
#: model asks for it by name with the native skill tool.  The name is
#: the calling method, so the declaration says the name.
MCODE_SKILL_ENTRY_POINT = "native skill tool: load the skill by name"

#: How the material of a repository skill reaches the model when this
#: backend has no skill support at all.
MCODE_SKILL_ENTRY_POINT_NONE = "none"


def _skill_entry_point(skill_support: str) -> str:
    """The entry point of the skill rows, for one skill capability.

    Args:
        skill_support: The capability the rows are declared for.

    Returns:
        The entry point, in this backend's own vocabulary.
    """
    if skill_support == SKILL_SUPPORT_NATIVE:
        return MCODE_SKILL_ENTRY_POINT
    return MCODE_SKILL_ENTRY_POINT_NONE


def _skill_equivalence_note(skill_support: str) -> str:
    """What the skill rows say, said once for every row.

    The note is the part of the declaration a caller reads to learn
    what this backend really does, so it is written from what the
    runtime was observed to do -- not from what an earlier guess said
    it did.

    Args:
        skill_support: The capability the rows are declared for.

    Returns:
        The note every skill row carries.
    """
    if skill_support == SKILL_SUPPORT_NATIVE:
        return (
            "mcode discovers <workspace>/.claude/skills/<name>/SKILL.md "
            "itself, puts the front-matter name and description into the "
            "model's <available_skills> block, and the model loads the "
            "skill by name with the native skill tool; the same SKILL.md "
            "is also injected verbatim through --append-system-prompt, "
            "so the material arrives byte for byte as well -- a second "
            "copy the claude path does not add"
        )
    return (
        "this backend declares no skill support: there is no entry point "
        "for the material, and a dispatch that requires the skill is "
        "refused by name before a command line exists"
    )


def _slash_equivalence_note(skill_support: str) -> str:
    """What the slash-command rows say, said once for every row.

    The gap is the ``/name`` invocation surface, which ``mcode exec``
    does not expose.  It is not a claim about mcode's slash commands
    in general: the material still reaches the model by name, through
    the native skill tool.

    Args:
        skill_support: The capability the rows are declared for.

    Returns:
        The note every slash-command row carries.
    """
    if skill_support == SKILL_SUPPORT_NATIVE:
        return (
            "claude runs this as a slash command; mcode exec exposes no "
            "/name invocation surface, so the slash spelling itself is "
            "not reachable here, but the material is reachable by name "
            "through the native skill tool and is also injected verbatim "
            "through --append-system-prompt"
        )
    return (
        "this backend declares no skill support: there is no entry point "
        "for the material, and a dispatch that requires the command is "
        "refused by name before a command line exists"
    )


def _skill_level(skill_support: str) -> str:
    """How close this backend's answer to a skill request is.

    A backend that loads the skill natively answers the request as
    asked; the difference that is written down is the second, verbatim
    copy of the material.  A backend with no skill support has no
    answer at all, and the dispatch is refused by name.

    Args:
        skill_support: The capability the rows are declared for.

    Returns:
        One of :class:`harness.contract.EquivalenceLevel`.
    """
    if skill_support == SKILL_SUPPORT_NATIVE:
        return EquivalenceLevel.PARTIAL
    return EquivalenceLevel.MISSING


def _skill_equivalents(skill_support: str) -> Dict[str, SkillEquivalent]:
    """Every skill this repository ships, and how this backend reaches it.

    The rows are derived from the backend's skill capability, so the
    declaration and the capability cannot say two different things: a
    backend that loads skills natively declares the native skill tool,
    and a backend with no skill support declares no entry point at
    all.

    Args:
        skill_support: The capability the rows are declared for.

    Returns:
        One row per repository skill, keyed by the skill's name.
    """
    note = _skill_equivalence_note(skill_support)
    entry_point = _skill_entry_point(skill_support)
    level = _skill_level(skill_support)
    return {
        name: SkillEquivalent(
            name=name,
            kind=SKILL_KIND_SKILL,
            level=level,
            entry_point=entry_point,
            source=f".claude/skills/{name}/SKILL.md",
            note=note,
        )
        for name in MCODE_REPO_SKILLS
    }


def _slash_command_equivalents(
    skill_support: str,
) -> Dict[str, SkillEquivalent]:
    """The same skills under the slash-command spelling.

    Args:
        skill_support: The capability the rows are declared for.

    Returns:
        One row per repository skill, keyed by its slash spelling.
    """
    note = _slash_equivalence_note(skill_support)
    entry_point = _skill_entry_point(skill_support)
    level = _skill_level(skill_support)
    return {
        f"/{name}": SkillEquivalent(
            name=f"/{name}",
            kind=SKILL_KIND_SLASH_COMMAND,
            level=level,
            entry_point=entry_point,
            source=f".claude/skills/{name}/SKILL.md",
            note=note,
        )
        for name in MCODE_REPO_SKILLS
    }


#: Every skill this repository ships, and how this backend reaches it.
#:
#: This is the table as it stands when the module is loaded.  The
#: accessor :func:`mcode_skill_equivalents` recomputes the rows from
#: the capability the backend has *now*, so a declaration can never
#: say something the capability does not support.
MCODE_SKILL_EQUIVALENTS: Dict[str, SkillEquivalent] = _skill_equivalents(
    SKILL_SUPPORT
)

#: The same skills under the slash-command spelling, which is how a
#: workflow names one of them interactively.
MCODE_SLASH_COMMAND_EQUIVALENTS: Dict[str, SkillEquivalent] = (
    _slash_command_equivalents(SKILL_SUPPORT)
)

#: The event type a line that could not be read is reported under. It
#: is deliberately not one of mcode's own types: it says the *parser*
#: had something to say, and mcode never said it.
PARSE_ERROR_TYPE = "parse_error"

#: The event type an event this adapter does not know is reported
#: under. It is deliberately not one of the canonical types either: an
#: event the adapter cannot read is not the agent's turn, and calling
#: it one would let a run that never streamed pass for a conversation
#: that happened. The payload the CLI wrote rides along under ``raw``,
#: so nothing the CLI said is thrown away — it is only kept from
#: standing in for a turn.
UNKNOWN_EVENT_TYPE = "unknown"

#: The mcode events that carry the agent's items. Both spellings of
#: the same item — the one that starts it and the one that finishes
#: it — become ``assistant`` events.
ITEM_EVENT_TYPES: Tuple[str, ...] = ("item.started", "item.completed")

#: The mcode events that open a run. They carry bookkeeping, not
#: content, and become ``system`` events.
LIFECYCLE_EVENT_TYPES: Tuple[str, ...] = (
    "exec.started",
    "session.started",
    "turn.started",
)

#: The status an ``exec.completed`` reports for a run that worked.
SUCCEEDED_STATUS = "succeeded"

#: The four fields of the canonical usage block, and nothing else.
#:
#: A count that carries all four is complete; a count that is missing
#: one of them is partial, whatever the missing one is. The list is
#: written down once so that the reader of the count and the writer of
#: it cannot drift apart.
USAGE_FIELDS: Tuple[str, ...] = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)

#: The file mcode reads MCP servers from. ``mcode exec`` has no
#: ``--mcp-config`` flag — that is one of the five claude-only flags —
#: so the workspace root's ``.mcp.json`` is the only channel there is.
_MCP_FILENAME = ".mcp.json"

#: The largest MCP configuration this adapter will write, and the
#: largest existing file it will snapshot: one mebibyte. A bigger one
#: is refused outright rather than truncated. A truncated configuration
#: is a configuration that means something else, and that is worse than
#: no configuration at all.
_SNAPSHOT_MAX_BYTES = 1024 * 1024

# ---------------------------------------------------------------------------
# The recovery journal — what a run that was killed leaves behind
# ---------------------------------------------------------------------------

#: The name of the recovery-journal directory, inside the checkout's
#: own runtime state directory.
#:
#: The journals are the framework's state, not the workspace's: a
#: workspace is somebody's working tree, and a file left in it is a
#: file the next ``git add -A`` picks up. The copy of the user's own
#: ``.mcp.json`` is exactly the kind of file that must never be
#: staged, so it is kept somewhere else entirely.
MCP_RESTORE_DIRNAME = "mcp-restore"

#: The environment variable that redirects the recovery-journal
#: directory. It exists for the same reason ``PDT_PLANS_DIR`` exists:
#: a test — or an operator with more than one checkout — needs the
#: journals somewhere of its own choosing.
MCP_RESTORE_DIR_ENV = "PDT_MCP_RESTORE_DIR"

#: The event type recorded when a pending restore was replayed.
#:
#: The same string is written to the log, so one grep finds both the
#: line and the event that says a killed run's workspace was put back.
MCP_RESTORE_EVENT = "mcp_restore_replayed"

#: The suffix of the journal file: the record of what was in the
#: workspace before the adapter overwrote it.
_MCP_JOURNAL_SUFFIX = ".json"

#: The suffix of the private copy of the file the adapter replaced.
_MCP_COPY_SUFFIX = ".bin"


# ---------------------------------------------------------------------------
# What this backend can do with a request
# ---------------------------------------------------------------------------


def mcode_permission_value(mode: Any) -> str:
    """The ``--permission`` value that answers a requested permission mode.

    The four modes a request may name are claude's, and this backend's
    policies are its own.  Where the two line up, the mode is answered
    with the policy that matches it.  Where they do not, the request is
    refused -- there is no value to return, and returning the closest
    one would run the task under a permission nobody asked for.

    Args:
        mode: The requested mode, in claude's vocabulary.

    Returns:
        The value for ``mcode exec --permission``: one of
        :data:`MCODE_PERMISSION_VALUES`.

    Raises:
        HarnessConfigError: The mode is not one this harness knows, or
            it is one that has no counterpart on this backend.
    """
    resolved = resolve_permission_mode(mode)
    row = PERMISSION_MODE_EQUIVALENTS[resolved.value]
    value = row["mcode_value"]

    if value is None:
        # The refusal names the mode, says what is missing, quotes the
        # difference, and names the mode that would have worked.  It
        # does not offer a command line: offering one is how a request
        # ends up running under a permission the caller did not ask
        # for.
        raise HarnessConfigError(
            f"this backend cannot run a task that asks for the "
            f"{resolved.value!r} permission mode: there is no equivalent "
            f"for it here, so it is missing. {row['note']} The mode this "
            f"backend can run is 'bypassPermissions', which is the same "
            f"permission under the name {PERMISSION_MODE_EQUIVALENTS['bypassPermissions']['mcode_value']!r}."
        )

    return str(value)


def mcode_missing_tools(required_tools: Sequence[str]) -> Tuple[str, ...]:
    """The required tools this backend does not have at all.

    A tool that is only partly the same is not missing: the difference
    is written down in :data:`TOOL_EQUIVALENCE`, and the task can still
    be run.  A tool with no counterpart at all cannot.

    Args:
        required_tools: The tools the task cannot be done without.

    Returns:
        The names of the tools this backend does not have, in the order
        they were asked for.
    """
    missing: List[str] = []
    for tool in required_tools:
        row = TOOL_EQUIVALENCE.get(tool)
        if row is None:
            missing.append(tool)
        elif row["level"] == EquivalenceLevel.MISSING:
            missing.append(tool)
    return tuple(missing)


def mcode_unknown_tools(required_tools: Sequence[str]) -> Tuple[str, ...]:
    """The required tools that are not part of the vocabulary at all.

    Args:
        required_tools: The tools the task cannot be done without.

    Returns:
        The names of the tools nobody has.
    """
    return unknown_tools(required_tools)


def mcode_missing_skills(required_skills: Sequence[str]) -> Tuple[str, ...]:
    """The required skills this backend cannot load.

    Args:
        required_skills: The skills the task cannot be done without.

    Returns:
        The names of the skills this backend cannot load, in the order
        they were asked for.
    """
    if SKILL_SUPPORT == SKILL_SUPPORT_NONE:
        return tuple(required_skills)
    missing: List[str] = []
    for skill in required_skills:
        row = _skill_row(skill)
        if row is not None and row.level == EquivalenceLevel.MISSING:
            missing.append(skill)
    return tuple(missing)


def mcode_skill_equivalents() -> Tuple[SkillEquivalent, ...]:
    """Every skill and slash command this backend declares an entry for.

    The rows are the declaration: each one names the material, the way
    that material reaches the model, and what is missing from the
    answer. A caller reads them instead of guessing, and a test can
    check them against the repository.

    The rows are computed from the capability the backend has now, so
    the declaration cannot describe a backend the capability does not
    describe.

    Returns:
        One row per declared skill, then one per declared slash
        command.
    """
    rows: List[SkillEquivalent] = list(
        _skill_equivalents(SKILL_SUPPORT).values()
    )
    rows.extend(_slash_command_equivalents(SKILL_SUPPORT).values())
    return tuple(rows)


def _skill_row(name: str) -> Optional[SkillEquivalent]:
    """The declared row for a skill name, in either spelling.

    A name the table does not know is not a repository skill: it is
    either the backend's own skill or a mistake, and the backend's own
    skills are its business.

    Args:
        name: The name the caller asked for.

    Returns:
        The row, or ``None`` when the table does not know the name.
    """
    row = _skill_equivalents(SKILL_SUPPORT).get(name)
    if row is not None:
        return row
    return _slash_command_equivalents(SKILL_SUPPORT).get(name)


def _git_root_above(root: Path) -> Optional[Path]:
    """The nearest directory above the workspace that holds a git root.

    Args:
        root: The workspace the run happens in.

    Returns:
        The git root, or ``None`` when there is none above the
        workspace.
    """
    current = root
    while True:
        if (current / ".git").exists():
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _workspace_skill_roots(root: Path) -> List[Path]:
    """The directories a repository skill may live in, nearest first.

    The runtime finds a repository skill by walking up from the
    workspace to the git root, so a dispatch that runs in a
    sub-directory of a repository finds the skill the repository
    holds.  The harness looks in the same places, so it never refuses
    a skill the runtime would have loaded -- and never injects a
    material the runtime would not have found.

    Args:
        root: The workspace the run happens in.

    Returns:
        The workspace itself, then each directory above it, up to and
        including the git root.  When there is no git root above the
        workspace, the workspace is the only place looked at.
    """
    roots: List[Path] = [root]
    git_root = _git_root_above(root)
    if git_root is None:
        return roots
    current = root
    while current != git_root:
        current = current.parent
        roots.append(current)
    return roots


def mcode_harness_skill_root() -> Optional[Path]:
    """The repository the harness ships in, when it holds the skills.

    The harness is installed with the repository it belongs to, and
    that repository holds the repository skills under
    ``.claude/skills``.  A dispatch that runs somewhere else -- a
    plan's own directory, a temporary directory that is not a
    checkout -- finds nothing there, and the same material is still
    there, in the repository the harness came with.

    This is what keeps "the skill is missing" from becoming the
    everyday answer: the requirement is real, and it is satisfiable on
    a machine where the harness is installed, so a phase that depends
    on a skill is not refused for the sake of where it runs.

    Returns:
        The directory that holds ``.claude/skills``, or ``None`` when
        the harness is installed where no repository skills are -- which
        is the case where the material really is nowhere to be found.
    """
    current = Path(__file__).resolve().parent
    while True:
        if (current / ".claude" / "skills").is_dir():
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def mcode_skill_source(root: Optional[PathLike], name: str) -> Optional[Path]:
    """Where the material of a named skill lives.

    The runtime walks up from the workspace to the git root to find a
    repository skill, so the harness looks in the same directories:
    the workspace first, then the directories above it up to the git
    root.  A dispatch that runs in a sub-directory of a repository
    therefore finds the skill the repository holds -- the one the
    runtime would have loaded.

    When the workspace holds no copy of it, the repository the
    harness ships in is looked in: the same material, in the place
    the harness was installed from.  Only when neither of them has it
    is there no way to reach the skill at all.

    Args:
        root: The workspace the run happens in.
        name: The skill name, in either spelling.

    Returns:
        The path of the material, or ``None`` when the table does not
        know the name or there is no workspace to look in.  When no
        copy of the material is there to be found, the path the
        workspace would hold it at is returned, so a caller can say
        where it looked.
    """
    row = _skill_row(name)
    if row is None or root is None:
        return None
    workspace = Path(root).resolve()
    for candidate in _workspace_skill_roots(workspace):
        path = candidate / row.source
        if path.is_file():
            return path
    # The workspace holds no copy of it.  The repository the harness
    # ships in holds the same material, and a dispatch that runs
    # outside a checkout can still reach the skill through it.
    harness_root = mcode_harness_skill_root()
    if harness_root is not None:
        path = harness_root / row.source
        if path.is_file():
            return path
    return workspace / row.source


def mcode_unreachable_skills(
    required_skills: Sequence[str], root: Optional[PathLike]
) -> Tuple[str, ...]:
    """The named skills whose material is nowhere to be found.

    A repository skill reaches the model through its ``SKILL.md``,
    which the runtime finds in the workspace -- walking up to the git
    root, the way the runtime does -- and the harness falls back to
    the repository it ships in.  When neither of them holds a copy of
    the file there is no way to reach the skill at all. That is a
    refusal, not a run with the skill quietly absent.

    Args:
        required_skills: The skills the task cannot be done without.
        root: The workspace the run happens in.

    Returns:
        The names of the skills that cannot be reached, in the order
        they were asked for.
    """
    if SKILL_SUPPORT == SKILL_SUPPORT_NONE:
        return tuple(required_skills)
    unreachable: List[str] = []
    for skill in required_skills:
        if _skill_row(skill) is None:
            # Not a repository skill: the backend's own skill support
            # answers for it.
            continue
        source = mcode_skill_source(root, skill)
        if source is None or not source.is_file():
            unreachable.append(skill)
    return tuple(unreachable)


def mcode_skill_material(
    root: Optional[PathLike], required_skills: Sequence[str]
) -> Tuple[str, ...]:
    """The material to inject for the named skills, verbatim.

    The text is the file's own text, byte for byte: a skill that is
    reworded on the way in is a different skill, and the model cannot
    tell the difference between a rule that was paraphrased and a rule
    that was dropped.

    Args:
        root: The workspace the run happens in.
        required_skills: The skills the task cannot be done without.

    Returns:
        One text per skill whose material was found.
    """
    materials: List[str] = []
    for skill in required_skills:
        source = mcode_skill_source(root, skill)
        if source is None or not source.is_file():
            continue
        materials.append(source.read_text(encoding="utf-8"))
    return tuple(materials)


def _read_instruction_candidate(
    root: Optional[Path], name: str
) -> Tuple[str, int, int, str, bool]:
    """The state of one candidate instruction file, before precedence.

    Args:
        root: The workspace to look in.
        name: The file name.

    Returns:
        The status, the bytes that would reach the model, the bytes
        the file has, the reason it is not loaded, and whether the
        file carries rules at all.
    """
    if root is None:
        return (
            REPO_INSTRUCTIONS_NOT_LOADED,
            0,
            0,
            "the run names no working directory, so there is no workspace "
            "to read the instructions from",
            False,
        )
    path = root / name
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return (
            REPO_INSTRUCTIONS_NOT_LOADED,
            0,
            0,
            "the file is not in the workspace",
            False,
        )
    except OSError as exc:
        return (
            REPO_INSTRUCTIONS_NOT_LOADED,
            0,
            0,
            f"the file could not be read: {exc}",
            False,
        )

    total = len(raw)
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return (
            REPO_INSTRUCTIONS_NOT_LOADED,
            0,
            total,
            "the file carries no rules",
            False,
        )
    if len(text.encode("utf-8")) > MCODE_REPO_INSTRUCTION_MAX_BYTES:
        return (
            REPO_INSTRUCTIONS_LOADED_TRUNCATED,
            MCODE_REPO_INSTRUCTION_MAX_BYTES,
            total,
            f"the file is over the {MCODE_REPO_INSTRUCTION_MAX_BYTES}-byte "
            f"read ceiling, so only the first "
            f"{MCODE_REPO_INSTRUCTION_MAX_BYTES} bytes of it were read",
            True,
        )
    return REPO_INSTRUCTIONS_LOADED, total, total, "", True


def mcode_repo_instructions(cwd: Optional[PathLike]) -> RepoInstructions:
    """What the runtime does with one directory's own instruction files.

    The runtime reads the first file that carries rules and stops
    there, so the loser of that contest is not read at all -- and the
    reason it was not read is worth saying, because "the rules are in"
    and "the rules are in a file you were not looking at" are different
    answers.

    Args:
        cwd: The directory the run happens in -- the workspace root of
            a normal dispatch.

    Returns:
        One row per file the runtime looks for, and the ceiling it
        reads them under.
    """
    root = Path(cwd) if cwd is not None else None
    candidates = [
        (name,) + _read_instruction_candidate(root, name)
        for name in MCODE_REPO_INSTRUCTION_FILES
    ]

    winner: Optional[Tuple[str, ...]] = None
    for candidate in candidates:
        if candidate[1] != REPO_INSTRUCTIONS_NOT_LOADED:
            winner = candidate
            break

    rows: List[RepoInstructionFile] = []
    for candidate in candidates:
        name, status, read, total, reason, carries = candidate
        if (
            winner is not None
            and candidate is not winner
            and carries
            and status != REPO_INSTRUCTIONS_NOT_LOADED
        ):
            status = REPO_INSTRUCTIONS_NOT_LOADED
            reason = (
                f"{winner[0]} in this directory carries rules and took "
                f"precedence, so this file was not read"
            )
        rows.append(
            RepoInstructionFile(
                name=name,
                status=status,
                bytes_read=read,
                bytes_total=total,
                reason=reason,
            )
        )

    return RepoInstructions(
        files=tuple(rows),
        max_bytes=MCODE_REPO_INSTRUCTION_MAX_BYTES,
        auto_loaded=True,
        inject=False,
    )


def mcode_truncated_repo_instructions(
    cwd: Optional[PathLike],
) -> Tuple[RepoInstructionFile, ...]:
    """The workspace's own instruction files the runtime cannot read whole.

    The runtime reads the first file that carries rules, under a
    ceiling.  A file over that ceiling reaches the model only in part,
    so the rules that were cut off are dropped -- and the runtime
    writes no event when it truncates, so nothing on the outside says
    that the rules are half a rule set.

    This is the same measure the declaration uses, so the two cannot
    disagree: what the declaration calls ``loaded_truncated`` is
    exactly what this lists.

    Args:
        cwd: The directory the run happens in -- the workspace root of
            a normal dispatch.

    Returns:
        One row per instruction file that was read only in part. Empty
        when every instruction file was read whole.
    """
    observed = mcode_repo_instructions(cwd)
    return tuple(
        row
        for row in observed.files
        if row.status == REPO_INSTRUCTIONS_LOADED_TRUNCATED
    )


def mcode_injected_repo_instructions(
    cwd: Optional[PathLike], system_instruction: Optional[str]
) -> Tuple[Tuple[str, str], ...]:
    """The instruction files the caller's system prompt already carries.

    The runtime reads the workspace's rules itself. A caller that also
    puts them in the system prompt hands the model the same rules
    twice -- and from the outside that is indistinguishable from a
    backend that never loaded them at all.

    Args:
        cwd: The workspace the run happens in.
        system_instruction: The text the caller asked to append.

    Returns:
        One ``(name, text)`` pair per instruction file whose text is
        already in the system prompt.
    """
    if not system_instruction:
        return ()
    root = Path(cwd) if cwd is not None else None
    repeated: List[Tuple[str, str]] = []
    if root is None:
        return ()
    for name in MCODE_REPO_INSTRUCTION_FILES:
        path = root / name
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text and text in system_instruction:
            repeated.append((name, text))
    return tuple(repeated)


def _combine_system_instruction(
    system_instruction: Optional[str], materials: Sequence[str]
) -> Optional[str]:
    """The caller's own text, with the skill material added once.

    The caller's text is kept as it was -- it is not reworded and not
    wrapped -- and the material is added after it. A material the
    caller already put in is not added again.

    Args:
        system_instruction: The text the caller asked to append.
        materials: The skill material to add.

    Returns:
        The text to append, or ``None`` when there is nothing to
        append.
    """
    parts: List[str] = []
    if system_instruction:
        parts.append(system_instruction)
    for material in materials:
        text = material.strip()
        if system_instruction and text and text in system_instruction:
            continue
        parts.append(material)
    if not parts:
        return None
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Reading the child's output
# ---------------------------------------------------------------------------


def parse_stream(lines: Iterable[Any]) -> Iterator[HarnessEvent]:
    """Turn the child's output lines into canonical events.

    The events come out in the vocabulary the layer above already
    speaks, so that a reader written against the claude stream reads
    an mcode run without knowing which CLI produced it:

    * an ``assistant`` event for every message the agent produced;
    * a ``system`` event for the bookkeeping of the run;
    * exactly one ``result`` event, and it is the last event of the
      stream.

    The result is the last event because it is the summary of the
    run: a reader takes the last ``result`` as the answer, so a
    second one would overwrite the first, and an event after it would
    look like part of an answer that was already given. The event
    that carries it (``exec.completed``) therefore waits until the
    stream has ended.

    A stream that never reaches ``exec.completed`` still ends in one
    result: it is synthesized from the terminal envelope the CLI
    wrote, or from the ``turn.completed`` that closed the turn, so a
    run that was cut short after its turn finished still says what it
    spent.

    A line that cannot be read becomes a
    :data:`PARSE_ERROR_TYPE` event rather than nothing: a dropped
    line is a failure that leaves no trace.

    The run's advisor is part of the run's cost, so its tokens are
    part of the run's usage: the result event the stream ends with
    carries what the main model spent *and* what the advisor spent.
    The two are not reported separately -- the canonical usage block
    has exactly four fields -- but neither is left out.

    Args:
        lines: The child's output, one line at a time. Bytes are
            decoded as UTF-8 with ``errors="replace"``.

    Yields:
        One event per line that carries one, and — last — the run's
        result.
    """
    exec_result: Optional[Dict[str, Any]] = None
    turn: Optional[Dict[str, Any]] = None
    envelope: Optional[Dict[str, Any]] = None
    last_text = ""
    carried_turn = False
    # The consultations the stream described, filed by their own id so
    # that a call the CLI wrote down three times is counted once.
    advisor_calls: Dict[str, Dict[str, Any]] = {}

    for line_no, line in enumerate(lines, start=1):
        text = _as_text(line)
        if not text:
            continue

        try:
            payload = json.loads(text)
        except ValueError:
            # A truncated or otherwise broken line.
            yield _parse_error(line_no, text)
            continue

        if not isinstance(payload, dict):
            # Valid JSON, but not an event.
            yield _parse_error(line_no, text)
            continue

        _collect_advisor_call(payload, advisor_calls)

        canonical = _to_canonical(payload)
        kind = canonical.get("type")

        if kind == "result":
            # Held back: the stream is not over yet, and the result
            # has to be its last event.
            exec_result = canonical
            continue

        if payload.get("type") == "turn.completed":
            turn = canonical

        if kind == UNKNOWN_EVENT_TYPE and _is_terminal_envelope(payload):
            # The CLI wrote its terminal envelope and nothing else
            # around it. It is kept as an event of its own type, and
            # it is also what the run's result is built from.
            envelope = payload

        if kind == "assistant":
            spoken = _canonical_text(canonical)
            if spoken:
                last_text = spoken
            if spoken or _carries_tool_use(canonical):
                carried_turn = True

        yield _event(canonical)

    # The advisor's tokens are the run's tokens: they are folded into
    # the usage of the result the stream ends with, so that the count
    # the caller reads is the count the run really cost.
    #
    # And the window is checked against that same count: a run that
    # reported more input tokens than the window holds has run out of
    # window, and it is reported as the failure it is -- see
    # :func:`_apply_context_ceiling`.
    yield _event(
        _apply_context_ceiling(
            _with_advisor_usage(
                _final_result(exec_result, turn, last_text, envelope, carried_turn),
                _advisor_usage(exec_result, advisor_calls),
            )
        )
    )


def _collect_advisor_call(
    payload: Dict[str, Any],
    calls: Dict[str, Dict[str, Any]],
) -> None:
    """The advisor detail one item event carries, filed under its own id.

    A tool call is written down three times over -- when it starts, when
    it is updated, when it finishes -- and it is the *same* call each
    time.  Filing it under its own id therefore counts a consultation
    once, however many times the CLI wrote it down.

    Args:
        payload: The event the CLI wrote.
        calls: The consultations filed so far, by call id.
    """
    item = payload.get("item")
    if not isinstance(item, dict):
        return
    if item.get("type") != "tool_call":
        return
    tool_call = item.get("toolCall")
    if not isinstance(tool_call, dict):
        return
    advisor = tool_call.get("advisor")
    if not isinstance(advisor, dict):
        return
    key = item.get("id")
    if not isinstance(key, str) or not key:
        key = tool_call.get("id")
    if not isinstance(key, str) or not key:
        return
    calls[key] = advisor


def _advisor_summary(exec_result: Optional[Dict[str, Any]]) -> Any:
    """The advisor's own summary of the run, when the CLI wrote one.

    The summary is what the CLI says about the advisor as a whole: how
    many steps it took, how many consultations it made, and what each
    of them cost.  It is the authoritative account, so it is preferred
    over anything assembled out of the individual tool calls.

    Args:
        exec_result: The canonical result of the finished run.

    Returns:
        The summary, or ``None`` when the run wrote none.
    """
    if not isinstance(exec_result, dict):
        return None
    raw = exec_result.get("raw")
    if not isinstance(raw, dict):
        return None
    result = raw.get("result")
    if not isinstance(result, dict):
        return None
    return result.get("advisor")


def _advisor_usage(
    exec_result: Optional[Dict[str, Any]],
    calls: Mapping[str, Dict[str, Any]],
) -> Optional[Dict[str, int]]:
    """The tokens the advisor spent, in the canonical counts.

    The summary is used when the run wrote one; the individual tool
    calls are the fallback for a run whose summary never arrived.  The
    two are not added together: the summary already counts every
    consultation the tool calls describe, and counting them twice would
    bill the same tokens twice.

    Args:
        exec_result: The canonical result of the finished run.
        calls: The consultations the stream described, by call id.

    Returns:
        The input and output tokens the advisor spent, or ``None`` when
        it spent nothing this adapter could see.
    """
    counted: List[Dict[str, Any]] = []
    summary = _advisor_summary(exec_result)
    if isinstance(summary, dict):
        raw_calls = summary.get("calls")
        if isinstance(raw_calls, list):
            counted = [call for call in raw_calls if isinstance(call, dict)]
    if not counted:
        counted = list(calls.values())

    input_tokens = 0
    output_tokens = 0
    seen = False
    for call in counted:
        spent_input = _count(call.get("inputTokens"))
        spent_output = _count(call.get("outputTokens"))
        if spent_input is None and spent_output is None:
            continue
        seen = True
        input_tokens += spent_input or 0
        output_tokens += spent_output or 0
    if not seen:
        return None
    return {"input_tokens": input_tokens, "output_tokens": output_tokens}


def _with_advisor_usage(
    result: Dict[str, Any],
    advisor: Optional[Dict[str, int]],
) -> Dict[str, Any]:
    """The result event with the advisor's tokens folded into its usage.

    The advisor's tokens are the run's tokens: they join the input and
    output counts the main model reported.  They do not become a field
    of their own -- the canonical usage block has exactly four fields,
    and a number in a fifth one is a number the plan's usage report
    never reads.

    The partial marker is not touched: it describes the *main model's*
    count, and a run whose main count was never reported is still a
    run whose count is partial, however many tokens the advisor spent.

    Args:
        result: The canonical result event.
        advisor: The tokens the advisor spent.

    Returns:
        The result event, with the advisor's tokens in its usage.
    """
    if not advisor:
        return result
    usage = result.get("usage")
    if not isinstance(usage, dict):
        usage = {
            "input_tokens": None,
            "output_tokens": None,
            "cache_read_input_tokens": None,
            "cache_creation_input_tokens": None,
        }
    folded = dict(usage)
    folded["input_tokens"] = (
        (usage.get("input_tokens") or 0) + advisor["input_tokens"]
    )
    folded["output_tokens"] = (
        (usage.get("output_tokens") or 0) + advisor["output_tokens"]
    )
    result["usage"] = folded
    return result


def _to_canonical(event: Dict[str, Any]) -> Dict[str, Any]:
    """The canonical event one mcode event becomes.

    The translation is by event type, and the type decides:

    * ``item.started`` / ``item.completed`` become ``assistant``
      events carrying the item's text;
    * ``turn.completed`` becomes a ``system`` event carrying the model
      and the usage of the turn;
    * ``exec.started`` / ``session.started`` / ``turn.started`` become
      ``system`` events carrying the bookkeeping of the run;
    * ``exec.completed`` becomes the run's ``result``;
    * anything else becomes an event of type
      :data:`UNKNOWN_EVENT_TYPE` that keeps the untouched payload
      under ``raw`` — an event this adapter does not know is kept, not
      dropped, and it is not renamed into a turn of the conversation
      either.

    Args:
        event: One mcode event, as the CLI wrote it.

    Returns:
        The canonical event, in the claude stream-json shape.
    """
    event_type = event.get("type")

    if event_type in ITEM_EVENT_TYPES:
        return _assistant_from_item(event)
    if event_type == "turn.completed":
        return _turn_event(event)
    if event_type == "exec.completed":
        return _result_from_exec(event)
    if event_type in LIFECYCLE_EVENT_TYPES:
        return _lifecycle_event(event, str(event_type))

    # An event this adapter does not know. It keeps its own type and
    # rides along in ``raw``: nothing the CLI said is thrown away, and
    # nothing is renamed either. Renaming it ``assistant`` would make
    # it stand in for a turn of a conversation — and the run that
    # produced it never had one.
    return {
        "type": UNKNOWN_EVENT_TYPE,
        "session_id": _session_id_of(event),
        "raw": event,
    }


def _is_terminal_envelope(payload: Dict[str, Any]) -> bool:
    """Whether a payload is the terminal envelope the CLI wrote.

    mcode ends a run with ``exec.completed``, whose ``result`` is the
    envelope. A CLI that writes the envelope on its own — without the
    event around it — writes it as an event of a type this adapter
    does not know, and the envelope is then the only thing the run
    said about itself.

    It is recognised by what it carries: a ``status``, and with it the
    answer of the run or what it spent. A payload that carries a
    ``status`` and nothing else is not an envelope — it is some other
    event that happens to report one.

    Args:
        payload: The payload of an event this adapter did not know.

    Returns:
        ``True`` when the payload is the terminal envelope.
    """
    status = payload.get("status")
    if not isinstance(status, str) or not status:
        return False
    return any(
        key in payload for key in ("output", "error", "message", "usage")
    )


def _usage_from(usage: Any) -> Optional[Dict[str, Any]]:
    """The canonical usage block of an mcode usage payload.

    Four fields, and no fifth. mcode reports the input tokens, the
    output tokens and the tokens it read back out of the cache; it
    never reports the tokens it *created* in the cache, because that
    number was never counted. The fourth field therefore stays
    ``None``. It is not zero: zero is a count that came back, and a
    report that says zero cannot be told apart from a report of a run
    that really did not touch the cache.

    Args:
        usage: The usage payload the CLI reported, or ``None``.

    Returns:
        The canonical usage block, or ``None`` when the CLI reported
        no usage at all.
    """
    if not isinstance(usage, dict):
        return None

    return {
        "input_tokens": _count(usage.get("inputTokens")),
        "output_tokens": _count(usage.get("outputTokens")),
        "cache_read_input_tokens": _count(usage.get("cacheReadTokens")),
        "cache_creation_input_tokens": _count(usage.get("cacheCreationTokens")),
    }


def _assistant_from_item(event: Dict[str, Any]) -> Dict[str, Any]:
    """The ``assistant`` event one item event becomes.

    An agent message is text, and text is what the canonical shape
    carries. A tool call is a ``tool_use`` block — the shape the
    claude stream uses for it, and the one the layer above reads. An
    item of any other kind has no place in that shape, so the
    untouched payload rides along under ``raw`` instead of being
    thrown away.

    Args:
        event: The ``item.started`` or ``item.completed`` event.

    Returns:
        The canonical ``assistant`` event.
    """
    item = event.get("item")
    if not isinstance(item, dict):
        item = {}

    text = _item_text(item)
    content: List[Dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})

    tool_use = _tool_use_from_item(item)
    if tool_use is not None:
        content.append(tool_use)

    canonical: Dict[str, Any] = {
        "type": "assistant",
        "message": {"content": content},
    }
    if item.get("type") != "agent_message":
        canonical["raw"] = event
    return canonical


def _tool_use_from_item(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The ``tool_use`` block one item becomes, when the item is a call.

    mcode reports a tool call as an item of its own kind. The claude
    shape this adapter translates into has no place for the item
    itself, but it has a place for the call, and the layer above reads
    a conversation through it: a turn that made a tool call is a turn
    of the conversation, and it must not be mistaken for a run that
    never streamed.

    The item's own payload rides along under ``raw`` as well, so
    nothing the CLI said is lost even if the item names its tool in a
    way this adapter does not know.

    An item that names no tool is not a tool call, and nothing is
    invented for it.

    Args:
        item: The item the event carried.

    Returns:
        The ``tool_use`` block, or ``None`` when the item names no
        tool.
    """
    name = _tool_name(item)
    if name is None:
        return None

    arguments = item.get("input")
    if not isinstance(arguments, dict):
        arguments = item.get("arguments")
    if not isinstance(arguments, dict):
        arguments = item.get("parameters")
    if not isinstance(arguments, dict):
        arguments = {}

    tool_id = item.get("id")
    return {
        "type": "tool_use",
        "id": tool_id if isinstance(tool_id, str) else "",
        "name": name,
        "input": arguments,
    }


def _tool_name(item: Dict[str, Any]) -> Optional[str]:
    """The name of the tool one item calls, when it names one."""
    for key in ("name", "toolName", "tool_name", "tool"):
        value = item.get(key)
        if isinstance(value, str) and value:
            return value
    for key in ("tool", "function"):
        value = item.get(key)
        if isinstance(value, dict):
            name = value.get("name")
            if isinstance(name, str) and name:
                return name
    return None


def _carries_tool_use(canonical: Dict[str, Any]) -> bool:
    """Whether a canonical event carries a ``tool_use`` content block."""
    message = canonical.get("message")
    if not isinstance(message, dict):
        return False
    content = message.get("content")
    if not isinstance(content, list):
        return False
    return any(
        isinstance(block, dict) and block.get("type") == "tool_use"
        for block in content
    )


def _item_text(item: Dict[str, Any]) -> str:
    """The text one item carries.

    A finished item carries ``content``; an item that is still being
    written carries the same text as ``contentDelta``. Both are read,
    so the streamed text is not lost. An item that is a plain piece of
    text carries it under ``text``.

    Args:
        item: The item the event carried.

    Returns:
        The item's text, or the empty string when it carries none.
    """
    for key in ("content", "contentDelta", "text"):
        value = item.get(key)
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            parts = [
                block["text"]
                for block in value
                if isinstance(block, dict) and isinstance(block.get("text"), str)
            ]
            if parts:
                return "".join(parts)
    return ""


def _turn_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """The ``system`` event a finished turn becomes.

    Args:
        event: The ``turn.completed`` event.

    Returns:
        The canonical ``system`` event, carrying the turn's model and
        usage.
    """
    return {
        "type": "system",
        "subtype": "turn.completed",
        "session_id": _session_id_of(event),
        "model": _model_name(event.get("model")),
        "usage": _usage_from(event.get("usage")),
        "raw": event,
    }


def _lifecycle_event(event: Dict[str, Any], subtype: str) -> Dict[str, Any]:
    """The ``system`` event one lifecycle event becomes.

    Args:
        event: The lifecycle event.
        subtype: The mcode event type it came from.

    Returns:
        The canonical ``system`` event.
    """
    return {
        "type": "system",
        "subtype": subtype,
        "session_id": _session_id_of(event),
        "raw": event,
    }


def _result_from_exec(event: Dict[str, Any]) -> Dict[str, Any]:
    """The ``result`` event a finished run becomes.

    The status decides whether the run worked. mcode reports
    ``succeeded`` for a run that did; anything else — including a
    status that is not there at all — means it did not, because the
    claude CLI exits zero on a failed answer, so the exit code alone
    would call the run a success.

    The event the run ended with rides along under ``raw``, the way
    every other mcode event keeps the payload it was built from. It
    is what the verdict on an exit code nothing describes quotes: the
    exit code is the only thing left that says what happened, and the
    payload is the only thing that says what the run did.

    Args:
        event: The ``exec.completed`` event.

    Returns:
        The canonical ``result`` event.
    """
    result = event.get("result")
    if not isinstance(result, dict):
        result = {}

    usage = _usage_from(result.get("usage"))
    return {
        "type": "result",
        "session_id": _session_id_of(result) or _session_id_of(event),
        "result": _result_text(result),
        "is_error": result.get("status") != SUCCEEDED_STATUS,
        "model": _model_name(result.get("model")),
        "usage": usage,
        "usage_partial": _is_partial(usage),
        "raw": event,
    }


def _final_result(
    exec_result: Optional[Dict[str, Any]],
    turn: Optional[Dict[str, Any]],
    last_text: str,
    envelope: Optional[Dict[str, Any]] = None,
    carried_turn: bool = False,
) -> Dict[str, Any]:
    """The one result event the stream ends with.

    The run's own ``exec.completed`` is the result when there is one.
    A stream that ended without one — a run that was cut short, or a
    CLI that did not report it — gets a result synthesized from what
    the run did say: the terminal envelope it wrote, or the turn that
    did finish. The stream still ends in exactly one result that says
    what the run spent and what it answered.

    A synthesized result says so. ``synthesized`` tells a consumer
    that this result was built by this adapter rather than written by
    the CLI, and ``envelope_only`` tells it that the run produced no
    turn of a conversation — what the run produced was its envelope.
    A consumer that cannot tell the two apart would read a receipt as
    a conversation.

    Args:
        exec_result: The canonical result of ``exec.completed``, or
            ``None`` when the stream never carried one.
        turn: The canonical event of ``turn.completed``, or ``None``.
        last_text: The text of the last message the agent produced.
        envelope: The terminal envelope the CLI wrote on its own, or
            ``None`` when the stream carried none.
        carried_turn: Whether the stream carried a turn of the
            conversation — an assistant event with text or with a tool
            call behind it.

    Returns:
        The canonical ``result`` event.
    """
    if exec_result is not None:
        result = dict(exec_result)
        if result.get("model") is None and turn is not None:
            result["model"] = turn.get("model")
        if result.get("usage") is None and turn is not None:
            result["usage"] = turn.get("usage")
        result["usage_partial"] = _is_partial(result.get("usage"))
        result["synthesized"] = False
        result["envelope_only"] = not carried_turn
        return result

    if envelope is not None:
        # The CLI's own account of the run: its answer, its status,
        # its session and what it spent. The status decides whether
        # the run worked — the CLI exits zero on a run whose answer
        # was a failure, so a result that reported success here would
        # call a failed run a success.
        usage = _usage_from(envelope.get("usage"))
        return {
            "type": "result",
            "session_id": _session_id_of(envelope),
            "result": _result_text(envelope),
            "is_error": envelope.get("status") != SUCCEEDED_STATUS,
            "model": _model_name(envelope.get("model")),
            "usage": usage,
            "usage_partial": _is_partial(usage),
            "synthesized": True,
            "envelope_only": not carried_turn,
            "raw": envelope,
        }

    usage = turn.get("usage") if turn is not None else None
    return {
        "type": "result",
        "session_id": turn.get("session_id") if turn is not None else None,
        "result": last_text,
        "is_error": False,
        "model": turn.get("model") if turn is not None else None,
        "usage": usage,
        "usage_partial": _is_partial(usage),
        "synthesized": True,
        "envelope_only": not carried_turn,
        "raw": turn.get("raw") if turn is not None else None,
    }


def _is_partial(usage: Optional[Dict[str, Any]]) -> bool:
    """Whether a usage count is a partial count.

    A count that is missing a field understates what the run cost,
    and a reader that believes it is complete will believe a number
    that is too low. So *every* field has to be there: a count with
    one field missing is as partial as a count with all four missing,
    and a count that was never reported at all is the most partial
    count there is.

    The rule is deliberately about the four canonical fields and not
    about one of them in particular. mcode never reports cache
    creation tokens, so a rule that only looked at that field would
    call a count complete while its output tokens or its cache read
    tokens were missing -- and a number that understates the cost is
    exactly what the marker exists to prevent.

    A field that was not reported stays ``None``. It is never turned
    into a zero: zero is a count that came back, and a report of zero
    cannot be told apart from a report of a run that really did not
    spend it.

    Args:
        usage: The canonical usage block, or ``None``.

    Returns:
        ``True`` when the count is missing a field — or when there is
        no count at all.
    """
    if not isinstance(usage, dict):
        return True
    for key in USAGE_FIELDS:
        if usage.get(key) is None:
            return True
    return False


def _last_result_event(
    events: Sequence[HarnessEvent],
) -> Optional[HarnessEvent]:
    """The run's terminal ``result`` event, when the stream carried one.

    Args:
        events: The events of one run, in the order they arrived.

    Returns:
        The last ``result`` event, or ``None`` when the stream never
        reached one.
    """
    for event in reversed(list(events)):
        if event.type == "result":
            return event
    return None


def _record_reported_context(result: Optional[HarnessEvent]) -> None:
    """Remember what the runtime said the conversation holds.

    The run is over, and the number the runtime reported is the only
    one that says how much of the window this conversation really
    uses: it counted the tokens it read.  The number goes into the
    ledger under the conversation the run happened in, so that the next
    turn of that conversation is measured against it instead of against
    the adapter's estimate of its own prompt.

    A run that reported no usage, or reported no conversation, says
    nothing about what the conversation holds -- and nothing is
    written, because a number nobody reported is not a number anybody
    can check.

    Args:
        result: The run's terminal ``result`` event, or ``None``.

    Returns:
        Nothing.
    """
    if result is None:
        return
    session = result.session_id
    if not session:
        return
    usage = result.usage
    if not isinstance(usage, dict):
        return
    reported = _count(usage.get("input_tokens"))
    if reported is None or reported < 0:
        return
    mcode_record_reported_context([session], reported)


def _session_id_of(payload: Dict[str, Any]) -> Optional[str]:
    """The conversation a payload belongs to, when it names one."""
    for key in ("session_id", "sessionId"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _model_name(model: Any) -> Optional[str]:
    """The model as ``provider/model``.

    mcode names the model the way it takes it on the command line:
    the provider first, the model second.

    Args:
        model: The model block the CLI reported, or a model name.

    Returns:
        The model name, or ``None`` when the payload named none.
    """
    if isinstance(model, str):
        return model or None
    if not isinstance(model, dict):
        return None

    provider = model.get("providerId") or model.get("provider")
    model_id = model.get("modelId") or model.get("id")
    if isinstance(provider, str) and provider and isinstance(model_id, str) and model_id:
        return f"{provider}/{model_id}"
    if isinstance(model_id, str) and model_id:
        return model_id
    return None


def _result_text(result: Dict[str, Any]) -> str:
    """The answer the run gave, as text."""
    for key in ("output", "error", "message"):
        value = result.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _count(value: Any) -> Optional[int]:
    """A token count the CLI reported, or ``None`` when it reported none."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
    return None


def _canonical_text(canonical: Dict[str, Any]) -> str:
    """The text a canonical event carries.

    A ``result`` event carries its answer in ``result``; an
    ``assistant`` event carries it in the text blocks of its message
    content. Nothing else carries text.

    Args:
        canonical: The canonical event.

    Returns:
        The text the event carries, or the empty string.
    """
    if canonical.get("type") == "result":
        text = canonical.get("result")
        return text if isinstance(text, str) else ""

    message = canonical.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if not isinstance(content, list):
        return ""

    parts: List[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def _event(canonical: Dict[str, Any]) -> HarnessEvent:
    """The event one canonical event becomes.

    Args:
        canonical: The canonical event.

    Returns:
        The event, reading the fields the contract has out of the
        canonical payload.
    """
    session_id = canonical.get("session_id")
    usage = canonical.get("usage")
    return HarnessEvent(
        type=str(canonical.get("type", "")),
        raw=canonical,
        text=_canonical_text(canonical),
        session_id=session_id if isinstance(session_id, str) else None,
        usage=usage if isinstance(usage, dict) else None,
        usage_partial=bool(canonical.get("usage_partial")),
        is_error=bool(canonical.get("is_error")),
    )


def _as_text(line: Any) -> str:
    """The text of one output line.

    Bytes are decoded as UTF-8 with ``errors="replace"``: a line that
    is not valid UTF-8 is read with replacement characters rather than
    ending the stream, because a stream that stops being read is a run
    whose remaining output is lost.

    Args:
        line: One line of the child's output.

    Returns:
        The line's text, without its surrounding whitespace.
    """
    if isinstance(line, (bytes, bytearray)):
        return bytes(line).decode("utf-8", errors="replace").strip()
    if isinstance(line, str):
        return line.strip()
    return str(line).strip()


def _parse_error(line_no: int, text: str) -> HarnessEvent:
    """The event that reports a line the parser could not read.

    Args:
        line_no: The line the text came from, counted from one.
        text: The text of the line.

    Returns:
        An event of type :data:`PARSE_ERROR_TYPE` carrying the line
        number and the offending text.
    """
    return HarnessEvent(
        type=PARSE_ERROR_TYPE,
        raw={"type": PARSE_ERROR_TYPE, "line_no": line_no, "raw": text},
        text=text,
        is_error=True,
    )


# ---------------------------------------------------------------------------
# MCP servers: the workspace's ``.mcp.json``
# ---------------------------------------------------------------------------


def _assert_scope(path: Path, workspace: Path) -> None:
    """Refuse a target that does not stay inside the workspace.

    Both sides are resolved first — symlinks included — and the
    resolved path has to be inside the resolved workspace. A ``..``
    that climbs out and a symlink that points out are the same escape,
    and both are refused before a single byte is written.

    Args:
        path: The file that is about to be written.
        workspace: The root the file has to stay inside.

    Raises:
        HarnessConfigError: The path resolves outside the workspace, or
            is the workspace root itself.
    """
    try:
        root = Path(workspace).resolve()
        target = Path(path).resolve()
    except OSError as exc:
        raise HarnessConfigError(
            f"mcode could not resolve {path!s} inside {workspace!s}: {exc}"
        ) from exc

    if target == root:
        raise HarnessConfigError(
            f"mcode refused to write {target!s}: it is the workspace root "
            f"itself"
        )

    try:
        target.relative_to(root)
    except ValueError:
        raise HarnessConfigError(
            f"mcode refused to write {target!s}: it resolves outside the "
            f"workspace {root!s}"
        ) from None


@dataclass(frozen=True)
class _McpSnapshot:
    """What was in the workspace before the adapter wrote its own file.

    Attributes:
        resolved: The file the write lands on — the workspace root's
            ``.mcp.json``, resolved. It differs from the path the
            adapter was given only when that path is a symlink; the
            symlink is never replaced, so the link the child reads
            keeps pointing where it pointed.
        payload: The bytes to write.
        existed: Whether there was a file to put back.
        original: The bytes that were there.
        mode: The mode that was there.
    """

    resolved: Path
    payload: bytes
    existed: bool
    original: bytes
    mode: int


def _mcp_payload(config: Mapping[str, Any]) -> bytes:
    """Serialize the configuration exactly as it was handed over.

    Nothing is expanded on the way: a ``${VAR}`` in the configuration
    stays a ``${VAR}`` in the file. Whatever the shell would have made
    of it is the child's business, not the adapter's.

    Args:
        config: The configuration, as a mapping.

    Returns:
        The bytes to write — one line of JSON.

    Raises:
        HarnessConfigError: The configuration is not JSON-serialisable.
    """
    try:
        text = json.dumps(
            config if isinstance(config, dict) else dict(config),
            ensure_ascii=False,
        )
    except (TypeError, ValueError) as exc:
        raise HarnessConfigError(
            f"mcode MCP configuration is not JSON: {exc}"
        ) from exc
    return text.encode("utf-8")


def _write_mcp_config(snapshot: _McpSnapshot) -> None:
    """Write the configuration, privately.

    The file is written in place rather than moved into place: the
    file may be a symlink the workspace already had, and replacing the
    link would change what the workspace looked like before the run.

    The recovery journal comes first, and it is not optional. A write
    that cannot be undone is a write that may cost somebody their
    file: a run that is killed between this write and the restore
    leaves the workspace holding the adapter's payload — a credential
    — and the user's own file is gone. So the journal is written
    before the target is opened, and a journal that cannot be written
    aborts the write: there is no such thing as an overwrite this
    adapter cannot undo.

    Args:
        snapshot: What to write and where.

    Raises:
        HarnessConfigError: The file could not be written, or the
            recovery journal that makes the write undoable could not
            be written either.
    """
    _write_restore_journal(snapshot)

    try:
        handle = os.open(
            str(snapshot.resolved),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
    except OSError as exc:
        raise HarnessConfigError(
            f"mcode could not write {snapshot.resolved!s}: {exc}"
        ) from exc

    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(snapshot.payload)
            stream.flush()
            os.fsync(stream.fileno())
        # The mode is set after the fact as well: the mode a file is
        # created with is the mode it would have had without the
        # umask, and a configuration can carry a token.
        os.chmod(snapshot.resolved, 0o600)
    except OSError as exc:
        raise HarnessConfigError(
            f"mcode could not write {snapshot.resolved!s}: {exc}"
        ) from exc


def _restore_mcp_config(snapshot: _McpSnapshot) -> bool:
    """Put the workspace back exactly as it was found.

    A file that was there is written back with the bytes and the mode
    it had; a file that was not there is removed. The write is in place
    for the same reason the write was: the workspace may have had a
    symlink there, and the symlink has to survive the run.

    A file that already says what it said and carries the mode it
    carried is not written at all: the restore then leaves a file the
    adapter never managed to change exactly as it found it.

    Args:
        snapshot: What to put back.

    Returns:
        Whether the workspace is back as it was found — the same bytes
        and the same mode, or no file at all. The answer is what tells
        the caller whether the restore is settled or whether the user
        is still owed their file.
    """
    try:
        if snapshot.existed:
            try:
                current = snapshot.resolved.read_bytes()
            except OSError:
                current = None
            if current != snapshot.original:
                with open(snapshot.resolved, "wb") as stream:
                    stream.write(snapshot.original)
                    stream.flush()
                    os.fsync(stream.fileno())
            try:
                mode = stat.S_IMODE(snapshot.resolved.stat().st_mode)
            except OSError:
                mode = None
            if mode is not None and mode != snapshot.mode:
                os.chmod(snapshot.resolved, snapshot.mode)
        else:
            try:
                os.unlink(snapshot.resolved)
            except FileNotFoundError:
                pass
    except OSError as exc:
        # The outcome of the run matters more than this: a restore that
        # fails must not mask the exception the run raised.
        logger.error(
            "mcode could not restore %s: %s", snapshot.resolved, exc
        )
        return False
    return _snapshot_restored(snapshot)


def _snapshot_restored(snapshot: _McpSnapshot) -> bool:
    """Whether the workspace holds what the snapshot says it should.

    Args:
        snapshot: What was written and what was put back.

    Returns:
        ``True`` when the file is back with its original bytes and its
        original mode — or is gone again, when there was no file.
    """
    if not snapshot.existed:
        return not snapshot.resolved.exists()
    try:
        data = snapshot.resolved.read_bytes()
        mode = stat.S_IMODE(snapshot.resolved.stat().st_mode)
    except OSError:
        return False
    return data == snapshot.original and mode == snapshot.mode


@contextmanager
def _mcp_context(snapshot: _McpSnapshot) -> Iterator[None]:
    """Hold the configuration in place for the length of the run.

    The file is put back on every way out of the block — a normal
    return, an exception, or a cancellation.

    The write is registered on the process's pending list as soon as it
    has happened, and taken off it as soon as the workspace is back as
    it was found. The list is what a run that the *process* ends — a
    SIGTERM the stop sequence handles, a stop the process asks for
    itself — leaves behind: ``os._exit`` runs no ``finally``, so the
    block above never comes back. See
    :func:`restore_pending_mcp_files`.

    The recovery journal is taken away only when the workspace really
    is back as it was found. A restore that did not put the file back
    leaves the journal in place, because the next start still owes the
    user that file.

    Args:
        snapshot: What to write and what to put back.

    Yields:
        Nothing. The block is the length of the run.
    """
    try:
        _write_mcp_config(snapshot)
        _register_pending_restore(snapshot)
        yield
    finally:
        restored = _restore_mcp_config(snapshot)
        _discard_journal_if_settled(snapshot)
        if restored:
            _unregister_pending_restore(snapshot)


# ---------------------------------------------------------------------------
# The recovery journal
# ---------------------------------------------------------------------------
#
# The adapter writes the workspace's ``.mcp.json`` for the length of a
# run and puts the workspace back afterwards. Every way out of a run
# that the framework controls ends in that restore — a normal return,
# an exception, a SIGTERM turned into an interruption.
#
# One way is not the framework's to control: a SIGKILL, or a crash, or
# the machine going away. The process is gone between the write and
# the restore, and nothing this code can do in that process will ever
# run again. What is left behind is a workspace holding the adapter's
# payload — a credential — in place of the user's own file, and the
# user's own file is gone.
#
# The journal is the answer to that. Before the adapter opens the
# target, it writes down what the target held: the path, whether it
# existed, the bytes themselves in a private copy beside the record,
# their hash, the mode, the process that owns the write, and when it
# happened. A later start reads the journals it finds, puts the
# workspaces back, and takes the journals away.
#
# Two rules hold the whole thing together:
#
# * **The journal is written before the target is opened.** A journal
#   that cannot be written aborts the write. There is no overwrite
#   this adapter cannot undo.
# * **The journal never carries the credential.** It names the file
#   and what was in it; the adapter's own payload is not written down
#   anywhere. The copy holds the *user's* file — the thing that has
#   to be given back — and it is written private, outside the
#   workspace, where no ``git add -A`` can reach it.


def _mcp_restore_dir() -> Path:
    """Where the recovery journals and their copies live.

    The journals are the framework's own runtime state, so they live
    beside the rest of it — in the checkout's state directory, which
    is gitignored — and never in the workspace the run happens in.

    Args:
        None.

    Returns:
        The directory the journals live in. It need not exist yet.
    """
    override = os.environ.get(MCP_RESTORE_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return STATE_DIR / MCP_RESTORE_DIRNAME


def _journal_paths(resolved: Path) -> Tuple[Path, Path]:
    """The journal and the copy that belong to one workspace file.

    The name is derived from the path the adapter writes to, so one
    workspace has one journal — and two workspaces never share one.

    Args:
        resolved: The file the adapter writes to.

    Returns:
        The journal's path and the copy's path.
    """
    key = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:32]
    directory = _mcp_restore_dir()
    return (
        directory / f"{key}{_MCP_JOURNAL_SUFFIX}",
        directory / f"{key}{_MCP_COPY_SUFFIX}",
    )


def _fsync_dir(directory: Path) -> None:
    """Flush a directory so a rename inside it survives a crash.

    Args:
        directory: The directory to flush.

    Returns:
        Nothing. A directory that cannot be flushed is not a reason to
        fail the write that was already made.
    """
    try:
        handle = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(handle)
    except OSError:
        pass
    finally:
        os.close(handle)


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    """Write ``data`` to ``path`` atomically, and privately.

    The write goes to a temporary file beside the target and is moved
    into place with ``os.replace``, so a reader never sees half a
    journal and a crash never leaves a torn one. The temporary file is
    created with the mode the file is to keep — a journal names the
    user's file and the copy holds its bytes, and neither is a file to
    share.

    Args:
        path: Where to write.
        data: What to write.
        mode: The mode the file is to carry.

    Raises:
        OSError: The file could not be written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        handle = os.open(
            str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode
        )
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


def _read_journal(path: Path) -> Optional[Dict[str, Any]]:
    """Read one journal.

    Args:
        path: The journal's path.

    Returns:
        The record, or ``None`` when the file cannot be read or does
        not hold a record. A journal that cannot be read is kept: the
        copy beside it may still hold the user's file.
    """
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    return record


def _journal_bytes(record: Dict[str, Any]) -> bytes:
    """The bytes one journal is written as."""
    return json.dumps(
        record, ensure_ascii=False, sort_keys=True
    ).encode("utf-8")


def _write_restore_journal(snapshot: _McpSnapshot) -> None:
    """Record what was in the workspace before the adapter overwrote it.

    The record names the file, says whether it was there, and says
    what was in it — the hash of the original bytes, the mode it
    carried, the process that owns the write, and when it happened.
    The bytes themselves are kept in a private copy beside the record,
    not in the record: the journal is read by whoever starts the next
    process, and the payload the adapter is about to write — which is
    where the credential is — is not written down anywhere at all.

    A journal that is already there for this file is not overwritten
    with a worse answer. That is what a run that was killed looks
    like: the adapter's own payload is sitting where the user's file
    was, and the journal beside it holds the file the user actually
    had. The recorded original is the truer of the two, so it is
    kept, and only the ownership moves to this process.

    Args:
        snapshot: What is about to be written over.

    Raises:
        HarnessConfigError: The journal could not be written. The
            write it was written for does not happen: an overwrite
            that cannot be undone is refused.
    """
    journal_path, copy_path = _journal_paths(snapshot.resolved)
    directory = journal_path.parent
    current_sha = hashlib.sha256(snapshot.original).hexdigest()

    try:
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
    except OSError as exc:
        raise HarnessConfigError(
            f"mcode could not open the restore journal directory "
            f"{directory!s}: {exc}"
        ) from exc

    existing = _read_journal(journal_path)
    if existing is not None and existing.get("original_sha256") != current_sha:
        # The file on disk is not what the journal recorded — the
        # adapter's payload is sitting where the user's file was. The
        # recorded original is kept; only the owner changes.
        record = dict(existing)
        record["pid"] = os.getpid()
        record["created_at"] = datetime.now(timezone.utc).isoformat()
        try:
            _atomic_write(journal_path, _journal_bytes(record))
        except OSError as exc:
            raise HarnessConfigError(
                f"mcode could not take over the restore journal for "
                f"{snapshot.resolved!s}: {exc}"
            ) from exc
        return

    try:
        if snapshot.existed:
            _atomic_write(copy_path, snapshot.original)
        record = {
            "version": 1,
            "target": str(snapshot.resolved),
            "existed": bool(snapshot.existed),
            "original_sha256": current_sha,
            "mode": int(snapshot.mode),
            "pid": os.getpid(),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "copy": copy_path.name if snapshot.existed else None,
        }
        _atomic_write(journal_path, _journal_bytes(record))
    except OSError as exc:
        raise HarnessConfigError(
            f"mcode could not record the restore journal for "
            f"{snapshot.resolved!s}: {exc}"
        ) from exc


def _matches_record(target: Path, record: Dict[str, Any]) -> bool:
    """Whether ``target`` holds what the journal says it should hold.

    Args:
        target: The file the journal is about.
        record: The journal's record.

    Returns:
        ``True`` when the file is in the state the journal recorded —
        the bytes and the mode, or the absence of the file.
    """
    if not record.get("existed"):
        return not target.exists()
    try:
        data = target.read_bytes()
        mode = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        return False
    if hashlib.sha256(data).hexdigest() != record.get("original_sha256"):
        return False
    return mode == int(record.get("mode", 0o600))


def _discard_journal(journal_path: Path, copy_path: Optional[Path]) -> None:
    """Take the journal and its copy away: the restore is done.

    Args:
        journal_path: The journal's path.
        copy_path: The copy's path, or ``None`` when there was no copy.

    Returns:
        Nothing. A file that cannot be removed is logged and left: it
        is stale, not dangerous, and the next replay will simply find
        nothing to do.
    """
    for path in (journal_path, copy_path):
        if path is None:
            continue
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.error("mcode could not remove %s: %s", path, exc)


def _discard_journal_if_settled(snapshot: _McpSnapshot) -> None:
    """Take the journal away when the workspace is back as it was found.

    A restore that did not put the file back leaves the journal where
    it is: the next start still owes the user that file, and the copy
    beside the journal is still the only place it exists.

    Args:
        snapshot: What was written and what was put back.

    Returns:
        Nothing.
    """
    journal_path, copy_path = _journal_paths(snapshot.resolved)
    record = _read_journal(journal_path)
    if record is None:
        return
    if _matches_record(snapshot.resolved, record):
        _discard_journal(journal_path, copy_path)


def _process_alive(pid: Any) -> bool:
    """Whether the process that wrote a journal is still running.

    A journal whose owner is still alive belongs to a run that is still
    going: the workspace is being used right now, and putting it back
    under it would take the file away from a live run.

    Args:
        pid: The pid the journal recorded.

    Returns:
        ``True`` when that process is still there.
    """
    try:
        number = int(pid)
    except (TypeError, ValueError):
        return False
    if number <= 0:
        return False
    try:
        os.kill(number, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # It is there; it simply is not ours to signal.
        return True
    except OSError:
        return False
    return True


def _replay_one(journal_path: Path) -> Optional[HarnessEvent]:
    """Replay one journal, and report what happened.

    Args:
        journal_path: The journal's path.

    Returns:
        The event that says the workspace was put back, or ``None``
        when there was nothing to do — the journal belongs to a live
        run, it could not be read, or the workspace could not be put
        back. In every one of those cases the journal stays where it
        is, so the next start tries again.
    """
    record = _read_journal(journal_path)
    if record is None:
        logger.error(
            "%s: the restore journal %s could not be read; it stays in "
            "place", MCP_RESTORE_EVENT, journal_path,
        )
        return None

    owner = record.get("pid")
    if _process_alive(owner):
        logger.info(
            "%s: skipped %s — the run that wrote the journal (pid %s) is "
            "still alive", MCP_RESTORE_EVENT, record.get("target"), owner,
        )
        return None

    target_text = str(record.get("target") or "")
    if not target_text:
        logger.error(
            "%s: the restore journal %s names no file", MCP_RESTORE_EVENT,
            journal_path,
        )
        return None
    target = Path(target_text)

    copy_name = record.get("copy")
    copy_path: Optional[Path] = None
    if copy_name:
        copy_path = journal_path.parent / str(copy_name)

    if not target.parent.is_dir():
        # The workspace this journal belongs to is gone — the task's
        # directory was removed after the run was killed. There is
        # nothing left to put anything back into, and a journal that
        # stays behind is retried on every start and says the same
        # thing every time. So it goes away with the copy beside it.
        logger.info(
            "%s: the workspace of %s is gone; the stale journal is taken "
            "away", MCP_RESTORE_EVENT, target,
        )
        _discard_journal(journal_path, copy_path)
        return None

    existed = bool(record.get("existed"))
    mode = int(record.get("mode", 0o600))
    original = b""
    if existed:
        if copy_path is None:
            logger.error(
                "%s: the restore journal for %s names no copy of the "
                "original file", MCP_RESTORE_EVENT, target,
            )
            return None
        try:
            original = copy_path.read_bytes()
        except OSError as exc:
            logger.error(
                "%s: could not read the copy of %s: %s", MCP_RESTORE_EVENT,
                target, exc,
            )
            return None
        if hashlib.sha256(original).hexdigest() != record.get(
            "original_sha256"
        ):
            logger.error(
                "%s: the copy of %s does not match the journal; it is not "
                "used", MCP_RESTORE_EVENT, target,
            )
            return None

    # The restore itself is the one this module has always done: the
    # same bytes, the same mode, and a symlink left as a symlink.
    _restore_mcp_config(
        _McpSnapshot(
            resolved=target,
            payload=b"",
            existed=existed,
            original=original,
            mode=mode,
        )
    )

    if not _matches_record(target, record):
        logger.error(
            "%s: could not put %s back; the journal stays in place",
            MCP_RESTORE_EVENT, target,
        )
        return None

    _discard_journal(journal_path, copy_path)
    logger.info(
        "%s: %s was put back (existed=%s mode=%s)", MCP_RESTORE_EVENT,
        target, existed, mode,
    )
    return HarnessEvent(
        type=MCP_RESTORE_EVENT,
        raw={
            "event": MCP_RESTORE_EVENT,
            "target": str(target),
            "existed": existed,
            "mode": mode,
        },
        text=f"the workspace {target} was put back",
    )


def recover_pending_mcp_restores() -> List[HarnessEvent]:
    """Put back the workspaces a run that was killed left dirty.

    A run that ended cleanly put the workspace back itself. A run that
    was killed could not: the process is gone between the write and
    the restore, and the workspace keeps the adapter's payload — a
    credential — where the user's own file was.

    This is what puts it back. Every product entry point calls it
    before it starts anything of its own — the CLI, the server's
    start-up, and the construction of this adapter — so the workspace
    of a killed run is repaired by the next start of anything.

    A journal whose owner is still alive is left alone: that run is
    still going, and the workspace is in use.

    Returns:
        One event per workspace that was put back. The event's type is
        :data:`MCP_RESTORE_EVENT`, which is also what the log says, so
        one grep finds the evidence of either.
    """
    directory = _mcp_restore_dir()
    try:
        journals = sorted(directory.glob(f"*{_MCP_JOURNAL_SUFFIX}"))
    except OSError:
        return []

    events: List[HarnessEvent] = []
    for journal_path in journals:
        event = _replay_one(journal_path)
        if event is not None:
            events.append(event)
    return events


# ---------------------------------------------------------------------------
# The pending list
# ---------------------------------------------------------------------------
#
# The journal is the answer to a process that died. The pending list is
# the answer to a process that is *leaving*: one that answers a
# termination signal by ending itself.
#
# The shape of the production run is what makes this necessary. The run
# happens on a worker thread — the dispatch owns it, and the dispatch is
# not the main thread — and Python only lets the main thread own a
# signal handler. So the run's own guard (see
# :func:`harness.runner._interrupt_guard`) installs nothing, and a
# SIGTERM to the process ends it the way the platform ends it. The
# process's stop path answers that signal with ``os._exit``: no
# ``finally`` runs, no context manager comes back, and the file the
# adapter wrote for the run is still sitting in the workspace where the
# user's own file was.
#
# The list closes that gap. The write registers itself on it, the
# restore takes itself off it, and the process's stop path runs what is
# on it before it leaves. The journal is still what covers the case
# where the process dies outright — a SIGKILL, a crash — because the
# list lives in the memory of a process that is gone.
#
# The two are kept apart on purpose. The list holds the user's file in
# the memory of the process that overwrote it; the journal holds it in
# a private copy outside the workspace, where no ``git add -A`` can
# reach it and where the next start can find it.

#: The restores this process still owes, keyed by the file they are about.
_PENDING_RESTORES: Dict[str, _McpSnapshot] = {}

#: The lock that guards the pending list.
#:
#: The list is written by the thread that holds the run and read by the
#: thread that handles the signal, so it is guarded rather than left
#: to the GIL.
_PENDING_RESTORES_LOCK = threading.Lock()


def _register_pending_restore(snapshot: _McpSnapshot) -> None:
    """Record that this process owes the workspace a restore.

    The registration happens right after the write, so the window
    between "the file is the adapter's" and "the process knows it owes
    the user their file back" is as short as it can be.

    Args:
        snapshot: What was written, and what has to be put back.

    Returns:
        Nothing.
    """
    with _PENDING_RESTORES_LOCK:
        _PENDING_RESTORES[str(snapshot.resolved)] = snapshot


def _unregister_pending_restore(snapshot: _McpSnapshot) -> None:
    """Take the restore away: the workspace is back as it was found.

    Only the entry this snapshot registered is taken away. A later run
    on the same file registered its own entry, and that one is still
    owed.

    Args:
        snapshot: The entry to take away.

    Returns:
        Nothing.
    """
    with _PENDING_RESTORES_LOCK:
        key = str(snapshot.resolved)
        if _PENDING_RESTORES.get(key) is snapshot:
            del _PENDING_RESTORES[key]


def pending_mcp_files() -> List[str]:
    """The workspaces this process still owes a restore to.

    Returns:
        The files, sorted. The list is empty when every run has given
        its workspace back.
    """
    with _PENDING_RESTORES_LOCK:
        return sorted(_PENDING_RESTORES)


def restore_pending_mcp_files() -> List[str]:
    """Put back every workspace this process still owes.

    This is what the process's own stop path calls before it leaves.
    It runs *before* the ``os._exit``, because after it nothing runs at
    all: the workspace is already as it was found when the next
    ``git add -A`` happens, and the file the adapter wrote — a
    credential — is not in the tree that gets committed.

    A restore that fails is not swallowed. It is logged, the recovery
    journal stays where it is, and the entry stays on the list, so the
    next start of any product entry point replays it. A workspace that
    could not be put back is a workspace the user is still owed.

    Returns:
        The files that were put back.
    """
    with _PENDING_RESTORES_LOCK:
        pending = list(_PENDING_RESTORES.items())

    restored: List[str] = []
    for _key, snapshot in pending:
        if _restore_mcp_config(snapshot):
            _discard_journal_if_settled(snapshot)
            _unregister_pending_restore(snapshot)
            restored.append(str(snapshot.resolved))
        else:
            logger.error(
                "mcode could not put %s back; the recovery journal stays "
                "in place and the next start replays it",
                snapshot.resolved,
            )
    return restored


# ---------------------------------------------------------------------------
# The account that ran out
# ---------------------------------------------------------------------------


class McodeQuotaFailure(RuntimeError):
    """A MiniMax account refused because its budget is gone.

    The refusal is a fact about an *account*: this account's budget is
    spent, or this account was told to slow down. It is deliberately
    **not** a :class:`coding_tool.ApiError`. The agent catches
    ``ApiError`` and reads a capacity failure as "this provider is
    busy, wait for it" — a wait that is measured in minutes, on a
    provider that was never involved. The answer to an account whose
    budget is gone is another account, and the failure has to reach
    the layer that can make that decision.

    Attributes:
        kind: What kind of refusal this was — the capacity policy's
            own categories (``rate_limited``, ``quota``, ``window``).
        text: The refusal, as the runtime printed it.
        profile: The account that refused, when the run named one.
    """

    def __init__(
        self,
        kind: str,
        text: str = "",
        profile: Optional[str] = None,
    ) -> None:
        self.kind = str(kind)
        self.text = text
        self.profile = profile
        super().__init__(self._message())

    def _message(self) -> str:
        """The message that explains the refusal."""
        account = self.profile or "<default>"
        detail = f" ({self.text})" if self.text else ""
        return (
            f"the MiniMax account {account} refused: {self.kind}{detail}"
        )


class McodeProfileExhausted(RuntimeError):
    """There is no MiniMax account left to run on.

    A rotation that has nowhere to go says so. It does not fall back
    into a wait that will never end, and it does not fall back into
    the claude capacity path — that path is the one this whole
    rotation exists to avoid.

    It derives from :class:`RuntimeError` and deliberately **not** from
    :class:`coding_tool.ApiError`, for the same reason
    :class:`McodeQuotaFailure` does.

    Attributes:
        tried: The accounts the rotation was allowed to use.
        current: The account that was in use when the list ran out.
    """

    def __init__(
        self,
        tried: Optional[Sequence[str]] = None,
        current: Optional[str] = None,
    ) -> None:
        self.tried: List[str] = [str(name) for name in (tried or [])]
        self.current = current
        names = ", ".join(self.tried) if self.tried else "<none>"
        last = f" (the last one was {current})" if current else ""
        super().__init__(
            f"there is no MiniMax account left to run on: tried {names}{last}"
        )


def classify_mcode_quota_failure(
    text: str,
    status: str = "",
    *,
    profile: Optional[str] = None,
) -> Optional[McodeQuotaFailure]:
    """The failure a MiniMax refusal is — when it is a capacity one.

    A refusal that is not about capacity is **not** a failure of this
    kind: it travels on as itself. An authentication refusal turned
    into "the account is empty" would rotate to the next account and
    fail there too, for a reason nobody could see.

    Args:
        text: The refusal, as the runtime printed it.
        status: The status the refusal carries, when it carries one.
        profile: The account that refused, when the run named one.

    Returns:
        The failure, or ``None`` when the refusal is not about
        capacity.
    """
    category = classify_mcode_capacity_failure(text, status)
    if category == WAIT_UNKNOWN:
        return None
    return McodeQuotaFailure(category, text=text, profile=profile)


def mcode_failure_text(payload: Any) -> str:
    """The refusal a finished MiniMax run ended with, as text.

    The canonical result event carries the run's *answer*, not its
    refusal: a failed run has no answer, so the message the runtime
    printed lives in the envelope the event was built from. The
    envelope is read first, and the answer is only the fallback — a
    run that answered with something is not a run that refused.

    Args:
        payload: The canonical payload of a result event.

    Returns:
        The refusal's text, or the empty string when the payload
        carries none.
    """
    if not isinstance(payload, Mapping):
        return ""

    envelope = payload.get("raw")
    if isinstance(envelope, Mapping):
        result = envelope.get("result")
        if isinstance(result, Mapping):
            error = result.get("error")
            if isinstance(error, Mapping):
                message = error.get("message")
                if isinstance(message, str) and message:
                    return message
            if isinstance(error, str) and error:
                return error
            message = result.get("message")
            if isinstance(message, str) and message:
                return message
            output = result.get("output")
            if isinstance(output, str) and output:
                return output

    text = payload.get("result")
    if isinstance(text, str) and text:
        return text
    return ""


def _rotation_candidates(
    profiles: Sequence[ProfileBinding],
    mapping: Optional[Mapping[str, str]],
) -> List[ProfileBinding]:
    """The accounts a rotation may use, in the order it may use them.

    The mapping says which accounts the run may use and in what order:
    it is the provider-to-account translation the dispatch already
    resolves through, and rotating onto an account no provider is
    routed to would spend a budget nobody chose. A run with no mapping
    may use every account this machine has, in the order it has them.

    Args:
        profiles: The accounts this machine has.
        mapping: The provider-to-account mapping, when there is one.

    Returns:
        The accounts a rotation may use, in order.
    """
    known = list(profiles or [])
    if not mapping:
        return known

    by_name = {binding.name: binding for binding in known}
    ordered: List[ProfileBinding] = []
    for account in mapping.values():
        binding = by_name.get(account)
        if binding is not None and binding not in ordered:
            ordered.append(binding)
    return ordered


def rotate_mcode_profile(
    current: Optional[str],
    profiles: Sequence[ProfileBinding],
    mapping: Optional[Mapping[str, str]] = None,
    *,
    reason: str = "",
) -> ProfileBinding:
    """The account a run should use after the one it used refused.

    The next account is the one after the current one, in the order
    the mapping names them. There is no wrap-around: a rotation that
    came back to the account that just refused would refuse again, and
    a refusal that repeats is not a rotation. A run that named no
    account starts at the first one.

    The rotation is recorded, so "which account ran this" is
    answerable after the fact.

    Args:
        current: The account the run used, or ``None`` when it named
            none.
        profiles: The accounts this machine has.
        mapping: The provider-to-account mapping, when there is one.
        reason: Why the rotation happened, for the record.

    Returns:
        The account to run on next.

    Raises:
        McodeProfileExhausted: There is no account left to rotate
            onto.
    """
    candidates = _rotation_candidates(profiles, mapping)

    if not candidates:
        raise McodeProfileExhausted(tried=[], current=current)

    if current is None:
        rotated = candidates[0]
    else:
        index = next(
            (
                position
                for position, binding in enumerate(candidates)
                if binding.name == current
            ),
            None,
        )
        if index is None:
            # The account that refused is not one the mapping routes
            # to, so the order starts at the top.
            rotated = candidates[0]
        elif index + 1 >= len(candidates):
            raise McodeProfileExhausted(
                tried=[binding.name for binding in candidates], current=current
            )
        else:
            rotated = candidates[index + 1]

    logger.info(
        "mcode profile rotation",
        extra={
            "data": {
                "harness": MCODE_HARNESS,
                "from_profile": current,
                "to_profile": rotated.name,
                "reason": reason,
            }
        },
    )
    return rotated


# ---------------------------------------------------------------------------
# The sub agent question
# ---------------------------------------------------------------------------
#
# A task can ask for a sub agent of its own: a conversation with a
# context separate from the caller's, run under the caller's prompt.
# The mcode CLI has a ``task`` tool, and :data:`TOOL_EQUIVALENCE` maps
# claude's ``Task`` onto it at ``partial`` -- it takes the same
# {description, prompt, subagent_type} arguments, but the sub agent
# kinds are this backend's own (mavis, bunny, explore, worker,
# verifier) and not claude's.
#
# That mapping is a claim about a vocabulary. It says what such a
# request would be called here; it does not show a call creating a
# conversation with a context of its own. This tree holds no run that
# shows one being created, so the answer to "can this backend create a
# sub agent?" is False -- and a task that needs one is refused by name
# rather than run in the caller's own context, which is the
# degradation the contract forbids.
#
# The answer changes on evidence, not on a mapping table: a run that
# shows a sub agent being created with a context of its own. Until then
# the declaration stays False.

#: The name of the capability that says whether a backend can run a
#: task that needs a sub agent of its own.
SUBAGENTS_CAPABILITY = "subagents"

#: Whether the MiniMax Code backend can run a task that needs a sub
#: agent of its own.
#:
#: False, for the reason spelled out above: a mapping table and no run.
MCODE_SUBAGENTS_SUPPORTED = False

#: The capability that says which channel a backend's post-tool-use
#: accounting travels on.
POST_TOOL_USE_CAPABILITY = "hooks_post_tool_use"

#: The capability that says which channel a backend's pre-tool-use hook
#: travels on.
PRE_TOOL_USE_CAPABILITY = "hooks_pre_tool_use"

#: The channel this backend's post-tool-use accounting travels on.
#:
#: The MiniMax Code CLI runs no PostToolUse hook of its own, so
#: nothing writes the sub-agent ledger row for a MiniMax run -- and a
#: missing row is a run whose cost nobody can reconcile. The same
#: accounting arrives on the run's own stream instead, in the
#: canonical result event, which carries the usage the row is written
#: from. That is the channel this backend declares: the dispatch
#: writes the row, from the run's real usage.
MCODE_POST_TOOL_USE_CHANNEL = HOOK_CHANNEL_STREAM_EQUIVALENT

#: The channel this backend's pre-tool-use hook travels on.
#:
#: The MiniMax Code CLI does not run a PreToolUse hook the way the
#: claude CLI does: it loads a *plugin* package, and the hook inside
#: that package is what applies PDT's write guard (see
#: :data:`PLUGIN_NAME` and :data:`_HOOK_SCRIPT`). The guard therefore
#: reaches the run through the plugin's hook, and that is what this
#: backend declares -- ``plugin``, and not ``native``: the CLI runs
#: the hook, but the hook belongs to the plugin PDT installs.
MCODE_PRE_TOOL_USE_CHANNEL = HOOK_CHANNEL_PLUGIN


def _install_subagent_request_field() -> None:
    """Let a request say that it needs a sub agent of its own.

    ``TaskInvocation.requires_subagents`` belongs to
    ``backend/harness/contract.py``; the repair that owns that file
    grows it. This adapter cannot wait for it: the mcode backend has to
    be able to refuse a sub agent request today, and a request that
    cannot say what it needs is a request the adapter cannot refuse.

    So the field is installed here, on the contract's own class, and it
    is installed the way the contract will install it -- a real
    dataclass field, defaulted to ``False``, because a request that
    says nothing about sub agents does not need one.

    The install is a no-op the moment the contract carries the field,
    so the two answers can never disagree: there is one field, and the
    contract owns it the moment it exists.

    Returns:
        Nothing.
    """
    if "requires_subagents" in TaskInvocation.__dataclass_fields__:
        return

    extended = make_dataclass(
        "TaskInvocation",
        [("requires_subagents", bool, field(default=False))],
        bases=(TaskInvocation,),
        frozen=True,
    )
    for attribute in (
        "__init__",
        "__repr__",
        "__eq__",
        "__hash__",
        "__dataclass_fields__",
    ):
        setattr(TaskInvocation, attribute, getattr(extended, attribute))


_install_subagent_request_field()


def mcode_subagent_refusal() -> HarnessConfigError:
    """The refusal a task that needs a sub agent gets here.

    The payload carries the reason the dispatch was refused and the
    capability that is missing, and the message says both in words as
    well, so a reader that only has the text still sees them.

    Returns:
        The error to raise.
    """
    error = HarnessConfigError(
        f"reason=capability_missing, capability={SUBAGENTS_CAPABILITY}: "
        f"the {MCODE_HARNESS!r} backend has no sub agent of its own. A "
        f"task that needs one (requires_subagents) cannot be run here: "
        f"the only thing this tree holds for claude's 'Task' tool is the "
        f"mapping table in TOOL_EQUIVALENCE, and no run in this tree "
        f"shows a sub agent being created with a context of its own. "
        f"Running the task in the caller's own context instead would be "
        f"the degradation the contract forbids, so the dispatch is "
        f"refused before a command line exists, so no child is spawned."
    )
    # The payload the refusals in this layer carry: the reason the
    # dispatch was refused, and the capability that is missing.
    error.reason = "capability_missing"
    error.capability = SUBAGENTS_CAPABILITY
    return error


class McodeHarness:
    """The MiniMax Code backend.

    Attributes:
        binding: The MiniMax profile this backend runs under, or
            ``None`` to run on the default profile. A profile is
            resolved by :mod:`mcode_profiles` before the adapter is
            built — this adapter never enumerates profiles itself, so
            it can be constructed without touching the machine.
    """

    #: The backend this adapter runs.
    name = "mcode"

    def __init__(self, binding: Optional[ProfileBinding] = None) -> None:
        self._binding = binding
        # A workspace a run that was killed left holding the adapter's
        # MCP configuration is put back here, before this adapter runs
        # anything: the run that wrote the file is gone, and this is
        # the first moment anybody is looking.
        self._recovered_restores: Tuple[HarnessEvent, ...] = tuple(
            recover_pending_mcp_restores()
        )

    @property
    def recovered_restores(self) -> Tuple[HarnessEvent, ...]:
        """The restores this adapter replayed when it was built.

        One event per workspace that was put back, each of the type
        :data:`MCP_RESTORE_EVENT`.
        """
        return self._recovered_restores

    @property
    def profile(self) -> Optional[str]:
        """The account this backend runs under, when it runs under one.

        The account is part of the run's environment (``MCODE_PROFILE``
        and the home that goes with it), so it is a fact about the
        backend rather than about one invocation — and a rotation that
        did not move it would run the next attempt on the account that
        just refused.
        """
        return self._binding.name if self._binding is not None else None

    def use_profile(self, binding: Optional[ProfileBinding]) -> None:
        """Run under another account.

        The binding becomes the account the next invocation runs under.
        ``None`` puts the backend back on the default profile.

        Args:
            binding: The account to run under, or ``None`` for the
                default profile.
        """
        self._binding = binding

    def capabilities(self) -> HarnessCapabilities:
        """Describe what the MiniMax Code backend supports.

        Everything except the tool whitelist is on: the CLI appends a
        system prompt, reports a stream of events and their usage,
        and can create and resume conversations.

        The sub agent answer is False, and the reason is in
        :data:`MCODE_SUBAGENTS_SUPPORTED`: this tree holds a mapping
        table for claude's ``Task`` tool and no run that shows a sub
        agent being created with a context of its own.

        The set also says which channel each hook travels on. The
        pre-tool-use hook runs inside the plugin this backend loads
        (see :data:`MCODE_PRE_TOOL_USE_CHANNEL`), so the write guard
        does reach the run -- through the plugin, not through a hook of
        the CLI's own. The post-tool-use accounting has no such
        channel: this CLI runs no hook of its own, so the same
        accounting arrives on the run's own stream, in the canonical
        result event. See :data:`MCODE_POST_TOOL_USE_CHANNEL`.
        """
        declared = {
            "append_system_prompt": True,
            "mcp_injection": True,
            "tool_whitelist": False,
            "stream_events": True,
            "usage": True,
            "session_create": True,
            "session_resume": True,
            "subagents": MCODE_SUBAGENTS_SUPPORTED,
            PRE_TOOL_USE_CAPABILITY: MCODE_PRE_TOOL_USE_CHANNEL,
            POST_TOOL_USE_CAPABILITY: MCODE_POST_TOOL_USE_CHANNEL,
        }
        return HarnessCapabilities(**declared)

    def tool_equivalence(self) -> Mapping[str, Mapping[str, Any]]:
        """What each tool a request may name is on this backend.

        The table is the backend's own answer, and it is what the
        layer above a backend reads when it decides whether a task
        that names a tool can be run here: a tool that is only partly
        the same is not missing -- the difference is written down in
        the row -- and a tool with no counterpart at all is.

        The declaration is the backend's, not the caller's, for the
        same reason the capability declaration is: the table is a
        property of the CLI that runs, and a caller that guessed at it
        would be guessing at whether its task can be run at all.

        Returns:
            The table, as declared in :data:`TOOL_EQUIVALENCE`.
        """
        return TOOL_EQUIVALENCE

    def context_ceiling(self) -> ContextCeiling:
        """The context window this backend has, and what it does at its edge.

        The declaration is the backend's, not the caller's: the window
        is a property of the model that runs, and the behaviour at the
        edge is a property of the runtime. A dispatch asks for it so
        that it can refuse a request that cannot fit before the spawn.

        Returns:
            The ceiling, as declared in :data:`MCODE_CONTEXT_CEILING`.
        """
        return MCODE_CONTEXT_CEILING

    def repo_instructions(
        self, cwd: Optional[PathLike] = None
    ) -> RepoInstructions:
        """What the runtime does with a workspace's own instruction files.

        Args:
            cwd: The workspace the run happens in.

        Returns:
            One row per file the runtime looks for, and the ceiling it
            reads them under.
        """
        return mcode_repo_instructions(cwd)

    def _profile_env(self, binding: Optional[ProfileBinding]) -> Dict[str, str]:
        """The environment a resolved profile contributes.

        The MiniMax launcher reads exactly three variables:
        ``MCODE_PROFILE`` selects the account, ``HOME`` isolates the
        account's files and ``MINIMAX_DATA_DIR`` isolates the account's
        data directory inside that home. Nothing else is contributed —
        in particular nothing Anthropic, which would point the run
        back at the claude provider.

        Args:
            binding: The resolved profile, or ``None`` when nothing was
                mapped.

        Returns:
            The environment delta, empty when there is no binding.
        """
        return profile_env(binding)

    def build_invocation(self, req: TaskInvocation) -> HarnessInvocation:
        """Turn a request into the command line that runs it.

        The prompt is handed over on standard input (``--input -``),
        so it never appears in the command line and never lands in a
        process listing.

        A request that carries MCP servers gets a prepare hook as
        well: ``mcode exec`` cannot be handed a configuration file on
        the command line, so the configuration travels through the
        workspace instead.

        The context window is measured for the whole conversation, not
        for this turn alone: what the conversation holds already is
        part of it, and a turn dispatched on top of a conversation that
        no longer fits would run on with the earlier turns gone --
        silently, because this runtime compacts without writing an
        event.  So the dispatch is refused, by name, before a command
        line exists, whenever the conversation does not fit.

        Args:
            req: The request to run.

        Returns:
            The invocation: the command line, the environment the
            profile contributes, the working directory, and the hook
            that holds the MCP configuration in place while the child
            runs.

        Raises:
            HarnessConfigError: The request cannot be run as asked —
                a hook channel this backend cannot name, a request that
                needs a sub agent of its own, a permission mode this
                backend has no equivalent for, a required tool it does
                not have, a required skill it cannot load or whose
                material the workspace does not have, a workspace
                instruction file over the read ceiling, a system prompt
                that already carries the workspace's own instruction
                files, a request whose conversation does not fit the
                context window, a model that does not name its
                provider, an advisor or an effort nobody knows, a
                resume that names no real MiniMax Code session, or an
                MCP configuration that is not a JSON object.
        """
        # The hook channels are checked first: a run whose pre-tool-use
        # channel this backend cannot name would carry PDT's write
        # guard on a channel nobody can check, and the guard would
        # then be absent in silence. The refusal happens here -- before
        # a command line exists -- so no child is spawned.
        assert_hook_channels(self.capabilities(), backend=self.name)

        # A task that needs a sub agent of its own cannot be run by
        # this backend: there is no equivalent mechanism here (see
        # MCODE_SUBAGENTS_SUPPORTED), and running the task in the
        # caller's own context instead would be a different task than
        # the one that was asked for. The refusal happens here --
        # before a command line exists -- so no child is spawned.
        if getattr(req, "requires_subagents", False):
            raise mcode_subagent_refusal()

        # The permission comes out of the table, and a mode the table
        # cannot answer stops the request here -- before a command
        # line exists, so there is nothing to run under a permission
        # the caller did not ask for.
        permission = mcode_permission_value(req.permission_mode)

        unknown = mcode_unknown_tools(req.required_tools)
        if unknown:
            raise HarnessConfigError(
                f"this backend cannot run a task that requires the tool(s) "
                f"{list(unknown)!r}: they are not part of the tool "
                f"vocabulary this harness speaks, so the request cannot be "
                f"honoured"
            )

        missing_tools = mcode_missing_tools(req.required_tools)
        if missing_tools:
            rows = "; ".join(
                f"{tool}: {TOOL_EQUIVALENCE[tool]['note']}"
                for tool in missing_tools
            )
            # The refusal carries the payload the layer above reads --
            # the reason it was refused, and the tool that is missing --
            # and the text says both as well, so a reader that only has
            # the log still sees them. It happens here, before a command
            # line exists, so no child is spawned.
            raise capability_missing_error(
                missing_tools[0]
                if len(missing_tools) == 1
                else tuple(missing_tools),
                f"this backend cannot run a task that requires the tool(s) "
                f"{list(missing_tools)!r}: they are missing here. {rows}. "
                f"The dispatch is refused before a command line exists and "
                f"no child is spawned.",
            )

        missing_skills = mcode_missing_skills(req.required_skills)
        if missing_skills:
            raise HarnessConfigError(
                f"this backend cannot run a task that requires the skill(s) "
                f"{list(missing_skills)!r}: it declares no skill support, "
                f"so there is no entry point for them here and they are "
                f"missing"
            )

        # A repository skill reaches the model through its own
        # SKILL.md, which the runtime finds in the workspace -- walking
        # up to the git root, the way the runtime does.  When no copy
        # of the material is there to be found there is no way to
        # reach the skill, so the request is refused here -- by name,
        # before a command line exists.
        unreachable = mcode_unreachable_skills(req.required_skills, req.cwd)
        if unreachable:
            rows = "; ".join(
                f"{skill}: the material is {_skill_row(skill).source}"
                for skill in unreachable
            )
            raise HarnessConfigError(
                f"this backend cannot run a task that requires the skill(s) "
                f"{list(unreachable)!r}: the material is the SKILL.md of "
                f"the repository skill, and no copy of it is in the "
                f"workspace -- the runtime looks for it in the workspace "
                f"and in the directories above it, up to the git root. "
                f"{rows}"
            )

        # The runtime reads the workspace's own instruction files by
        # itself, under a ceiling.  A file over that ceiling reaches
        # the model only in part, and the runtime writes no event when
        # it truncates -- so the rules that were cut off would be
        # dropped without a word, leaving a run whose rules are half a
        # rule set and whose operator has no way to tell.  Configured
        # but not in effect is refused here, by name, before a command
        # line exists, so no child is spawned.
        truncated = mcode_truncated_repo_instructions(req.cwd)
        if truncated:
            row = truncated[0]
            path = Path(req.cwd) / row.name
            raise HarnessConfigError(
                f"repo_instructions_truncated (loaded_truncated): the "
                f"workspace's own instruction file {path} is over the "
                f"{MCODE_REPO_INSTRUCTION_MAX_BYTES}-byte read ceiling, so "
                f"only the first {row.bytes_read} bytes of its "
                f"{row.bytes_total} bytes reach the model and the rest of "
                f"the rules are dropped without a word. The dispatch is "
                f"refused by name before a command line exists and no "
                f"child is spawned."
            )

        # The runtime reads the workspace's own instruction files by
        # itself.  A caller that also puts them in the system prompt
        # hands the model the same rules twice, and there is no way to
        # tell that run apart from one that read them once.
        repeated = mcode_injected_repo_instructions(
            req.cwd, req.system_instruction
        )
        if repeated:
            names = [name for name, _ in repeated]
            excerpt = repeated[0][1][:200]
            raise HarnessConfigError(
                f"the system instruction already carries the text of "
                f"{names!r}, which this backend reads from the workspace "
                f"itself: injecting it a second time would give the model "
                f"the same rules twice, so the request is refused rather "
                f"than run with them doubled. The text that was already "
                f"there: {excerpt!r}"
            )

        # The skill material goes in through the system prompt, once.
        system_instruction = _combine_system_instruction(
            req.system_instruction,
            mcode_skill_material(req.cwd, req.required_skills),
        )

        # The window is measured for the whole conversation, not for
        # this turn alone: what the conversation holds already is part
        # of it.  A first turn that is already longer than the window
        # has nothing to compact, so it is refused here rather than run
        # with part of it missing; a turn that continues a
        # conversation is refused when the conversation itself no
        # longer fits -- the runtime would compact it, silently, and
        # the run would go on with its earlier turns gone.  The check
        # runs here, before a command line exists, so a request that
        # does not fit never reaches a subprocess.
        conversation = mcode_conversation_keys(req)
        # A create opens a new conversation, and a new conversation
        # holds nothing yet: what this name held before belonged to the
        # conversation it used to name.  A continuation is measured
        # against what the conversation holds.
        context = mcode_check_context_window(
            MCODE_CONTEXT_CEILING,
            0
            if req.mode == SessionMode.CREATE
            else mcode_session_context(conversation),
            req.prompt,
            system_instruction,
        )

        argv: List[str] = [
            MCODE_BINARY,
            "exec",
            # Events, not a final answer: the runner above this layer
            # reads a stream and decides what it meant.
            "--output-format",
            "stream-json",
            # The permission the request asked for, in this backend's
            # vocabulary.  There is nobody to ask, so the request that
            # names a mode with no counterpart here is refused rather
            # than answered with the nearest policy.
            "--permission",
            permission,
            # The coding prompt mode is the one that behaves like the
            # coding agent this backend stands in for.
            "--prompt-mode",
            "coding",
            "--input",
            "-",
        ]

        if req.cwd:
            argv += ["--cwd", req.cwd]

        if system_instruction:
            argv += ["--append-system-prompt", system_instruction]

        if req.model:
            argv += ["--model", self._model(req.model)]

        # The effort and the advisor: the two knobs this backend takes
        # on the command line.  Both are refused here -- before a
        # command line exists -- when the request names a value this
        # backend does not know, so a run never starts under a setting
        # nobody asked for.
        effort = resolve_effort(req.effort)
        if effort is not None:
            argv += ["--effort", effort]

        # A request that names no advisor gets no flag: the adapter does
        # not pick the default, because the default is a decision the
        # dispatch makes and puts on the record.  What the CLI would do
        # on its own is the CLI's business.
        if req.advisor is not None:
            argv += ["--advisor", resolve_advisor(req.advisor)]

        session_id = self._session_id(req)
        if session_id:
            argv += ["--session", session_id]

        profile = self._profile_env(self._binding)
        env_delta = dict(profile)
        hooks: List[Callable[[], AbstractContextManager[None]]] = []
        mcp_hook = self._prepare(req)
        if mcp_hook is not None:
            hooks.append(mcp_hook)
        if guard_armed():
            guard = guard_plan(req.cwd, self._data_dir(profile))
            env_delta.update(guard.env)
            # The mcode process's TMPDIR is the per-dispatch scratch
            # directory.  It is where the dispatch context lives, and
            # it is one of the few variables the hook's sanitised
            # environment keeps -- so it is how the guard's inputs
            # reach the hook at all.  The guard's OWN TMPDIR (the
            # ambient temp root, which is what decides what counts as
            # scratch space) stays in the dispatch context.
            env_delta["TMPDIR"] = str(guard.scratch)
            hooks.append(functools.partial(guard_prepare, guard))

        # The conversation holds this turn now.  It is remembered under
        # every id it is known by, so that the turn which continues it
        # is measured against what it holds -- the check above would
        # otherwise see an empty conversation and let a run go on with
        # its earlier turns gone.  A create starts a new conversation,
        # so what these names held before is dropped with it.
        if req.mode == SessionMode.CREATE:
            mcode_start_session_context(conversation)
        mcode_record_session_context(conversation, context)

        return HarnessInvocation(
            argv=tuple(argv),
            env_delta=env_delta,
            cwd=req.cwd,
            prepare=_combined_prepare(*hooks) if hooks else None,
            # The adapter is the author of the command line, so it is
            # the one that says whether the run has to produce a
            # stream. The runner only reads the fact.
            multi_turn=req.multi_turn,
        )

    def _data_dir(self, profile: Mapping[str, str]) -> Path:
        """The MiniMax data directory this run's plugin lives in.

        MiniMax Code reads ``MINIMAX_DATA_DIR`` when it resolves its
        own data directory, and falls back to ``<home>/.minimax`` when
        the variable is not set.  The adapter has to agree with it,
        because a plugin installed anywhere else is a plugin that was
        never loaded.

        Args:
            profile: The environment the resolved profile contributes.

        Returns:
            The data directory.
        """
        raw = profile.get("MINIMAX_DATA_DIR") or os.environ.get(
            "MINIMAX_DATA_DIR"
        ) or ""
        if raw:
            return Path(raw).expanduser()
        home = profile.get("HOME") or os.environ.get("HOME") or ""
        return Path(home).expanduser() / ".minimax" if home else Path.home() / ".minimax"

    def _prepare(
        self, req: TaskInvocation
    ) -> Optional[Callable[[], AbstractContextManager[None]]]:
        """The hook that gives the run its MCP servers, if it asked for any.

        ``mcode exec`` has no ``--mcp-config``, so the configuration
        cannot travel on the command line: it travels through the
        workspace. The hook writes the workspace's ``.mcp.json`` for
        the length of the run and puts the workspace back afterwards.

        The hook is built here and entered by the runner, so nothing is
        written — and nothing is read — until the child is about to be
        spawned.

        Args:
            req: The request to run.

        Returns:
            The hook, or ``None`` when the request carries no MCP
            configuration — a run without MCP servers has nothing to
            prepare.
        """
        raw = req.mcp_config_path or req.mcp_config
        if not raw:
            return None

        workspace = Path(req.cwd) if req.cwd else Path.cwd()
        return functools.partial(self._mcp_prepare_for, workspace, raw)

    def _mcp_prepare_for(
        self, workspace: Path, raw: Any
    ) -> AbstractContextManager[None]:
        """The hook, with the configuration read at the moment it is needed.

        Args:
            workspace: The workspace the run happens in.
            raw: The configuration, as the request carries it.

        Returns:
            The context manager that holds the configuration in place.

        Raises:
            HarnessConfigError: The configuration is not a JSON object,
                or names a file that cannot be read.
        """
        return self.mcp_prepare(workspace, self._mcp_config(raw))

    def _mcp_config(self, raw: Any) -> Dict[str, Any]:
        """The MCP configuration, parsed.

        A configuration reaches the harness in either of the two forms
        the claude side accepts: a JSON object in text form, or the
        path of a file that holds one. Both are read here, so the
        adapter does not have to guess which one it was handed.

        Args:
            raw: The configuration, as the request carries it.

        Returns:
            The configuration, as a mapping.

        Raises:
            HarnessConfigError: The configuration is not a JSON object,
                or names a file that cannot be read.
        """
        parsed: Any = None

        if isinstance(raw, Mapping):
            parsed = dict(raw)
        elif isinstance(raw, str):
            text = raw.strip()
            if text.startswith(("{", "[")):
                try:
                    parsed = json.loads(text)
                except ValueError:
                    parsed = None
            if parsed is None:
                path = Path(text)
                try:
                    content = path.read_text(encoding="utf-8")
                except OSError as exc:
                    raise HarnessConfigError(
                        f"mcode MCP configuration is neither a JSON object "
                        f"nor a readable file ({raw!r}): {exc}"
                    ) from exc
                try:
                    parsed = json.loads(content)
                except ValueError as exc:
                    raise HarnessConfigError(
                        f"mcode MCP configuration file {path!s} is not JSON: "
                        f"{exc}"
                    ) from exc
        else:
            raise HarnessConfigError(
                f"mcode MCP configuration must be a JSON object or a path, "
                f"got {type(raw).__name__}"
            )

        if not isinstance(parsed, dict):
            raise HarnessConfigError(
                f"mcode MCP configuration must be a JSON object, got "
                f"{type(parsed).__name__}"
            )
        return parsed

    def _model(self, model: str) -> str:
        """The model as ``mcode`` spells it: ``<provider>/<model>``.

        Args:
            model: The model the request asked for.

        Returns:
            The model, unchanged.

        Raises:
            HarnessConfigError: The model does not name a provider.
                The message names the form that is needed, because the
                caller is the only one who can supply it.
        """
        if "/" not in model:
            raise HarnessConfigError(
                f"mcode model {model!r} does not name a provider; mcode "
                f"needs the provider/model form, e.g. "
                f"'minimax/MiniMax-M3.1-Flash'"
            )
        return model

    def parse_stream(self, lines: Iterable[Any]) -> Iterator[HarnessEvent]:
        """Turn the child's output lines into canonical events.

        The mcode stream is translated into the vocabulary the layer
        above already speaks — ``assistant`` for the agent's messages,
        ``system`` for the bookkeeping of the run, and exactly one
        ``result``, last, for the summary of the run. See
        :func:`parse_stream` for what the translation does with the
        parts of the stream that have no claude counterpart.

        Args:
            lines: The child's output, one line at a time.

        Returns:
            An iterator over the canonical events.
        """
        return parse_stream(lines)

    def classify_exit(
        self, code: int, events: Sequence[HarnessEvent]
    ) -> HarnessOutcome:
        """Say what an exit code meant.

        The table is the one every adapter reads -- see
        :mod:`harness.exit_codes` -- so that the same exit code means
        the same thing whichever CLI produced the run. The layer above
        branches on the verdict and does not know which CLI that was.

        One event overrides one code. ``mcode exec`` exits zero on a
        run whose answer was a failure, so the ``exec.completed`` event
        that ended the run has the last word on a zero exit: a result
        whose status is not ``succeeded`` is a model error.

        The run is also over at this point, and what it reported about
        the context is what its conversation holds: the runtime counted
        the tokens it really read, so that number goes into the ledger
        the next turn of that conversation is measured against.

        A run that went past the window it declared is not a
        successful run, whatever its exit code says: the runtime
        compacts a conversation that outgrows its window without
        writing an event for it, so the earlier turns may be gone and
        the answer cannot be trusted. The verdict names the window and
        the number that went past it.

        A code nothing describes is ``unknown``, and the verdict keeps
        the envelope: the payload of the ``exec.completed`` event the
        run ended with is quoted in the message, because it is the only
        thing left that says what happened.

        Args:
            code: The process's exit code.
            events: The events the run produced.

        Returns:
            The verdict on what the run meant.
        """
        result = _last_result_event(events)
        envelope = result.raw if result is not None else None

        failed = bool(result is not None and result.is_error)
        if not failed and isinstance(envelope, dict):
            failed = bool(envelope.get("is_error"))

        _record_reported_context(result)

        overflow = mcode_context_overflow(
            result.usage if result is not None else None
        )
        if overflow is not None:
            return HarnessOutcome(kind=OUTCOME_MODEL_ERROR, message=overflow)

        return _classify_exit(
            code,
            backend="mcode",
            envelope=envelope,
            failed_result=failed,
        )

    def accounting_usage(
        self, usage: Optional[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """The usage block as the ledger records it.

        The MiniMax CLI never counts the tokens it creates in the
        cache, so that count never comes back. The adapter says so --
        ``None`` and a partial marker -- and keeps saying so: that is
        the truth about the *telemetry*, and correcting it here would
        make the telemetry lie.

        The bill is a different question. A count the CLI cannot
        produce is a count of zero, and a bill with a hole in it is a
        bill nobody can add up. So the recorded count reads zero where
        the CLI reported nothing, and keeps the number where the CLI
        reported one.

        Args:
            usage: The usage block the adapter reported.

        Returns:
            The usage block as the ledger records it.
        """
        if not isinstance(usage, dict):
            return usage
        if usage.get("cache_creation_input_tokens") is not None:
            return usage
        corrected = dict(usage)
        corrected["cache_creation_input_tokens"] = 0
        return corrected

    def record_subagent_usage(
        self,
        *,
        usage: Optional[Dict[str, Any]],
        task_type: str,
        task_summary: str,
        started_at: str,
        ended_at: str,
    ) -> None:
        """Write the sub-agent ledger row this backend owes.

        The claude CLI writes that row itself, from the PostToolUse
        hook its own settings file installs. This CLI runs no such
        hook, so nothing wrote the row: a MiniMax sub-agent run used
        to leave no row in the legacy sub-agent ledger at all --
        and a missing row is a run whose cost nobody can reconcile
        against the proxy's own ledger.

        The values come from the run's own usage. Nothing is invented
        and nothing is zeroed: a run that reported no usage is refused
        by name, because a row of zeros says the run was free, and
        that is a different claim.

        Args:
            usage: The usage the run reported.
            task_type: The kind of task the run was.
            task_summary: What the run was asked to do.
            started_at: When the run started, in UTC.
            ended_at: When the run ended, in UTC.

        Raises:
            usage_registry.SubagentUsageError: When the run reported
                no usage, or a count the ledger cannot store.
        """
        # The import is deferred for the reason the dispatch's own
        # import of this module is: the ledger belongs to the backend,
        # and the adapter does not reach for it until a run actually
        # has a bill to write.
        from usage_registry import record_subagent_usage_row

        record_subagent_usage_row(
            usage=usage,
            task_type=task_type,
            task_summary=task_summary,
            started_at=started_at,
            ended_at=ended_at,
        )

    def _session_id(self, req: TaskInvocation) -> Optional[str]:
        """The session a resumed run continues, if there is one.

        A created session names nothing: ``mcode`` cannot be asked to
        create a conversation under a chosen id, so an id pinned by the
        caller is not one mcode can honour.

        A resumed session names the id of a conversation that exists.
        Those ids are minted by the CLI and carry the ``mvs_`` prefix,
        which is how the real one is told apart from the id a caller
        pinned.

        Args:
            req: The request to run.

        Returns:
            The session id to resume, or ``None`` when the request does
            not resume one.

        Raises:
            SessionIdNotResumable: A resume that names no real MiniMax
                Code session. Running without ``--session`` instead
                would answer in a new conversation, which is not what
                the caller asked for.
        """
        if req.mode is not SessionMode.RESUME:
            return None

        session = req.session
        candidates = ()
        if session is not None:
            candidates = (session.session_id, session.pinned_session_id)

        for candidate in candidates:
            if candidate and candidate.startswith(MCODE_SESSION_PREFIX):
                return candidate

        named = [candidate for candidate in candidates if candidate]
        raise SessionIdNotResumable(
            f"mcode resume needs a real session id (one starting with "
            f"{MCODE_SESSION_PREFIX!r}), got {named or 'no session id'}"
        )

    def mcp_prepare(
        self, workspace: Path, config: Mapping[str, Any]
    ) -> AbstractContextManager[None]:
        """Prepare the workspace's ``.mcp.json`` for a run.

        ``mcode exec`` has no ``--mcp-config`` — the workspace root's
        ``.mcp.json`` is the only place it reads MCP servers from — so
        the adapter writes that file itself and takes it back when the
        run is over.

        The workspace is put back exactly as it was found: a file that
        was there comes back with its bytes and its mode, a file that
        was not there is gone again. The file therefore exists for the
        length of the run only — it is gone before the run returns, and
        the framework's own checkpoint commit (``git add -A``) happens
        after that — so it cannot end up in a commit.

        Everything that could go wrong is refused *before* anything is
        written: a target that leaves the workspace, a target inside
        the account's own data directory, and a configuration over
        :data:`_SNAPSHOT_MAX_BYTES`. A configuration that is too large
        is refused rather than truncated.

        Args:
            workspace: The workspace the run happens in.
            config: The MCP configuration, as a mapping. It is handed
                over as it was given: a ``${VAR}`` in it stays a
                ``${VAR}``.

        Returns:
            The context manager that holds the configuration in place.
            Entering it writes the file; leaving it puts the workspace
            back.

        Raises:
            HarnessConfigError: The configuration cannot be written
                where it was asked for — it escapes the workspace, it
                is in the account's data directory, it is over the
                size limit, or it is not JSON at all.
        """
        # A configuration that arrives as text is read as one; the
        # request carries it in either shape.
        if isinstance(config, str):
            config = self._mcp_config(config)
        return _mcp_context(self._plan_mcp(workspace, config))

    def _plan_mcp(
        self, workspace: Path, config: Mapping[str, Any]
    ) -> _McpSnapshot:
        """Work out what to write into the workspace, and what to put back.

        Args:
            workspace: The workspace the run happens in.
            config: The MCP configuration, as a mapping.

        Returns:
            The snapshot: the file, the bytes, and what was there.

        Raises:
            HarnessConfigError: The configuration cannot be written
                where it was asked for.
        """
        root = Path(workspace)
        target = root / _MCP_FILENAME

        # The escape checks come first: a target that leaves the
        # workspace, or that sits in the account's own data directory,
        # is refused before anything is read and before anything is
        # written.
        _assert_scope(target, root)
        self._assert_not_data_dir(target)

        payload = _mcp_payload(config)
        if len(payload) > _SNAPSHOT_MAX_BYTES:
            raise HarnessConfigError(
                f"mcode MCP configuration is {len(payload)} bytes, over the "
                f"{_SNAPSHOT_MAX_BYTES} byte limit; it is refused rather "
                f"than truncated"
            )

        resolved = target.resolve()
        existed = resolved.exists()
        original = b""
        mode = 0o600
        if existed:
            try:
                original = resolved.read_bytes()
                mode = stat.S_IMODE(resolved.stat().st_mode)
            except OSError as exc:
                raise HarnessConfigError(
                    f"mcode could not read {resolved!s}: {exc}"
                ) from exc
            if len(original) > _SNAPSHOT_MAX_BYTES:
                raise HarnessConfigError(
                    f"mcode refused to overwrite {resolved!s}: it is "
                    f"{len(original)} bytes, over the {_SNAPSHOT_MAX_BYTES} "
                    f"byte limit, and truncating it would change what the "
                    f"file says"
                )

        return _McpSnapshot(
            resolved=resolved,
            payload=payload,
            existed=existed,
            original=original,
            mode=mode,
        )

    def _protected_data_dirs(self) -> List[Path]:
        """The account directories that are never written to.

        mcode keeps the account's own files under ``<home>/.minimax``:
        the profile's persistent MCP registry (``<dataDir>/mcp.json``)
        among them. A workspace that *is* that directory is a
        configuration mistake, and writing there would overwrite the
        user's own MCP servers.

        Returns:
            The directories, resolved.
        """
        candidates: List[Path] = []

        home = self._binding.home if self._binding is not None else ""
        if home:
            candidates.append(Path(home) / ".minimax")

        env_home = os.environ.get("HOME")
        if env_home:
            candidates.append(Path(env_home) / ".minimax")

        env_data = os.environ.get("MINIMAX_DATA_DIR")
        if env_data:
            candidates.append(Path(env_data))

        protected: List[Path] = []
        for candidate in candidates:
            try:
                protected.append(candidate.resolve())
            except OSError:
                continue
        return protected

    def _assert_not_data_dir(self, target: Path) -> None:
        """Refuse a target that is the account's own data directory.

        Args:
            target: The file that is about to be written.

        Raises:
            HarnessConfigError: The target is in the account's data
                directory.
        """
        try:
            resolved = target.resolve()
        except OSError:
            return

        for data_dir in self._protected_data_dirs():
            if resolved.parent == data_dir:
                raise HarnessConfigError(
                    f"mcode refused to write {resolved!s}: it is in the "
                    f"account data directory {data_dir!s}, where mcode "
                    f"keeps the account's own MCP registry "
                    f"(<dataDir>/mcp.json)"
                )


# ---------------------------------------------------------------------------
# The write the mapping goes through
# ---------------------------------------------------------------------------

# The mapping itself lives in :mod:`harness.session_map`, which imports
# no adapter — the claude path must be able to reach it without this
# module being loaded. The *write* is installed here instead: it goes
# out under this module's name, and the name is resolved when the write
# happens rather than when this module is imported, so a caller that
# replaces ``mcode._write_mapping`` sees its own function called.
#
# There is one implementation of the write itself — the neutral module's
# — and this is the alias for it.
#
# The write is also where the adapter learns that two names stand for
# one conversation: the mapping is the plan's own record of the pinned
# key and the id the CLI minted, and the ledger that holds what a
# conversation has accumulated is written under one of those names.
def _write_mapping_and_link(path: Path, mapping: Dict[str, str]) -> None:
    """Write the mapping, and learn from it which names one conversation.

    Args:
        path: Where the mapping goes.
        mapping: The mapping itself, pinned key to observed id.

    Returns:
        Nothing.
    """
    _write_mapping(path, mapping)
    for pinned, observed in mapping.items():
        mcode_link_conversation(pinned, observed)


_session_map.SessionMap._write = (
    lambda self, mapping: _write_mapping_and_link(self.path, mapping)
)


def _combined_prepare(
    *hooks: Optional[Callable[[], AbstractContextManager[None]]],
) -> Callable[[], AbstractContextManager[None]]:
    """One prepare hook out of several.

    A run needs more than one thing held in place while it is in
    flight -- the MCP configuration in the workspace, the write guard's
    dispatch context -- and the runner enters exactly one context
    manager.  This is the one manager that enters all of them, in
    order, and unwinds them in reverse.

    Args:
        hooks: The hooks to enter.  ``None`` is skipped, so a hook that
            has nothing to prepare does not have to be special-cased
            by its caller.

    Returns:
        The combined hook.
    """

    @contextmanager
    def _manager() -> Iterator[None]:
        with ExitStack() as stack:
            for hook in hooks:
                if hook is None:
                    continue
                manager = hook()
                if manager is not None:
                    stack.enter_context(manager)
            yield

    return _manager


# ---------------------------------------------------------------------------
# The write guard
# ---------------------------------------------------------------------------
#
# The claude backend refuses four kinds of write, and it refuses them
# with one hook: a write that leaves the project directory, a write by
# a task that declared no files at all, a write to a file the task did
# not declare, and a write to a file another task holds the lock on.
# The verdict is an exit code -- 0 to allow, 2 to refuse -- and the
# refusal carries a reason the sub-agent can act on.
#
# The MiniMax Code backend had no such hook, so every one of those
# writes went through.  This section gives the MiniMax Code backend
# the SAME verdict: it runs the very module that decides a write
# (``backend/verification_write_guard.py`` -- the claude backend's hook
# asks the same module) against the very broker the claude backend
# locks against, so the two backends cannot drift apart and the guard
# cannot mean one thing on one backend and another thing on the other.
#
# What is different is the plumbing, and the plumbing is the whole
# difficulty.
#
# MiniMax Code loads a **plugin**, not a settings file.  Its plugin
# hooks match on the NATIVE tool names -- ``write`` and ``edit`` --
# where claude's are ``Write`` and ``Edit``.  A matcher that names
# tools the backend does not call never fires, and a guard that never
# fires is indistinguishable from no guard at all.
#
# The bigger difference is the environment.  MiniMax Code hands a hook
# child a **sanitised** environment: PATH, HOME, LANG, TERM, SHELL, USER,
# TMPDIR and a handful of platform variables, and nothing else.  The
# ``PDT_*`` variables the guard reads -- the project directory, the task
# id, the task's declaration, the broker socket -- therefore do NOT reach
# the hook by inheritance, no matter what the adapter puts in the mcode
# process's own environment.  Passing them through the environment would
# produce a guard that silently allows everything, which is the failure
# mode that is hardest to notice and the one that matters most.
#
# So the context travels in a FILE.  The adapter writes the dispatch
# context into a per-dispatch scratch directory and points the mcode
# process's ``TMPDIR`` at it; ``TMPDIR`` is one of the few variables the
# sanitiser preserves, and the hook reads the context from there.  The
# context is per-dispatch rather than per-plugin for the same reason the
# claude backend's settings are rebuilt per dispatch: two tasks running
# at once must not read each other's declaration.
#
# The third difference is the budget.  A hook that runs out of time is
# IGNORED by MiniMax Code -- the write would go through unguarded.  So
# the wait for the lock has to fit inside the handler's own timeout, and
# a wait that did not fit has to end in a refusal rather than in
# silence.  The handler's timeout is the largest MiniMax Code accepts
# (ten seconds); the guard's own budget is smaller than that, and the
# lock wait inside it is smaller again -- long enough for a lock that is
# about to be released, short enough that a lock that is not going to be
# released turns into a refusal the agent can retry.
#
# Two failure modes are deliberately asymmetric, and the asymmetry is the
# same one the claude backend's guard uses:
#
# * **no dispatch context** -- the plugin is installed in the user's own
#   data directory, so a MiniMax Code run that PDT did not start loads
#   it too.  That run has no task, no declaration and no broker, so
#   there is nothing to refuse it by; refusing every write there would
#   brick the user's own use of the CLI.  It is allowed.
# * **a context that names a guard that is not there** -- a broken
#   install.  That is refused: a guard that cannot answer must not
#   answer "yes".

#: The name of the plugin package MiniMax Code loads.
PLUGIN_NAME = "pdt-write-guard"

#: The file the dispatch context travels in, inside the per-dispatch
#: scratch directory.
CONTEXT_FILE_NAME = "pdt-guard-context.json"

#: The hook script, inside the plugin package.
HOOK_SCRIPT_NAME = "pdt_guard_hook.py"

#: How long MiniMax Code waits for the hook.  Ten seconds is the largest
#: value it accepts; anything else is silently clamped.
HOOK_TIMEOUT_S = 10

#: How long the hook waits for the guard script it runs.  It has to be
#: SMALLER than :data:`HOOK_TIMEOUT_S`: a hook that is killed at the
#: handler's timeout is ignored by MiniMax Code, and an ignored hook
#: lets the write through.
HOOK_BUDGET_S = 8

#: How long the guard waits for a lock that another task holds.  It has
#: to fit inside :data:`HOOK_BUDGET_S` with room for the two process
#: spawns around it, so that "the lock is busy" becomes a refusal the
#: agent can retry rather than a timeout that lets the write through.
LOCK_WAIT_S = 3

#: The native tool names MiniMax Code calls when it writes a file.  The
#: matcher in the hook document names these and nothing else.
NATIVE_WRITE_TOOLS = ("write", "edit")

#: The key each native write tool names the target path with.
#:
#: MiniMax Code's own ``write`` takes ``{path, content}`` and its own
#: ``edit`` takes ``{file_path, old_string, new_string, replace_all}``
#: -- the repository's tool equivalence table says so, and the plugin
#: receives the native payload unchanged.  A guard that reads only one
#: of the two spellings judges the OTHER tool against an empty path,
#: and an empty path is a write the guard allows.
NATIVE_PRIMARY_PATH_KEY = {"write": "path", "edit": "file_path"}

#: Every spelling a native write payload may name the path with.  Both
#: are accepted for either tool: which one arrives is MiniMax Code's
#: business, and the guard has to judge the write either way.
NATIVE_PATH_KEYS = ("file_path", "path")

#: A one-pixel PNG, embedded so the package can be installed without
#: carrying a binary file in the repository.  MiniMax Code reads the
#: icon while it validates the manifest, so the file has to EXIST -- it
#: is written at install time rather than committed.
_ICON_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)


def plugin_root(data_dir) -> Path:
    """Where MiniMax Code looks for a local plugin package.

    Args:
        data_dir: The MiniMax data directory.

    Returns:
        The package root: ``<data dir>/plugins/<plugin name>``.
    """
    return Path(data_dir).expanduser() / "plugins" / PLUGIN_NAME


def plugin_manifest() -> Dict[str, Any]:
    """The manifest MiniMax Code reads to load the package.

    The fields are the ones MiniMax Code's own manifest schema names,
    spelled the way it spells them.  A manifest it rejects is a guard
    that never runs, and it rejects a package for a missing icon file
    as readily as for a malformed name.

    Returns:
        The manifest, as a mapping ready to be written as JSON.
    """
    return {
        "schemaVersion": 1,
        "name": PLUGIN_NAME,
        "displayName": "PDT write guard",
        "version": "1.0.0",
        "description": (
            "Refuses the writes PDT refuses: outside the project "
            "directory, by a read-only task, to a file the task did not "
            "declare, or to a file another task holds the lock on."
        ),
        "author": "PDT",
        "icon": "icon.png",
        "category": "Code",
        "exampleQueries": [],
        "apps": [],
        "mcpServers": [],
        "skills": [],
        "hooks": ["hooks/hooks.json"],
    }


def hooks_document(python: str) -> Dict[str, Any]:
    """The hook document the manifest points at.

    The matcher names the NATIVE tool names (``write`` / ``edit``) --
    MiniMax Code matches a plugin hook on the tool names it shows the
    model, and claude's ``Write`` / ``Edit`` are not among them.

    The command reaches the hook script through ``${PLUGIN_ROOT}``,
    which MiniMax Code substitutes with the package's own directory.
    The interpreter is the one this process runs under, written out
    because a hook cannot be assumed to have a particular ``python3`` on
    the PATH of a sanitised environment.

    Args:
        python: The interpreter that runs the hook script.

    Returns:
        The document, as a mapping ready to be written as JSON.
    """
    return {
        "enabled": True,
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "|".join(NATIVE_WRITE_TOOLS),
                    "hooks": [
                        {
                            "type": "command",
                            "name": "PDT write guard",
                            "command": (
                                f'"{python}" "${{PLUGIN_ROOT}}/{HOOK_SCRIPT_NAME}"'
                            ),
                            "timeout": HOOK_TIMEOUT_S,
                        }
                    ],
                }
            ]
        },
    }


def hook_script_source() -> str:
    """The source of the hook MiniMax Code runs.

    The script is standard library only and reads nothing but its
    standard input, the dispatch context and the guard script it is
    told to run.  It is written as a separate file rather than inlined
    into the command so that the command stays short enough to read in
    a settings screen.

    Returns:
        The source, as text.
    """
    return _HOOK_SCRIPT


def _write_if_changed(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path``, but only when it is not there already.

    The install runs on every dispatch, so it has to converge: a
    package that is rewritten on every run churns the data directory
    for nothing, and a package that is half-written is a package
    MiniMax Code refuses to load.

    The temporary name carries the pid and a nonce, because two
    dispatches may install into the same data directory at the same
    time: a shared name would let one dispatch rename the other's
    half-written file out from under it.

    Args:
        path: The file to write.
        data: The bytes it should hold.
    """
    try:
        if path.read_bytes() == data:
            return
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def install_plugin(data_dir, python: Optional[str] = None) -> Path:
    """Install (or refresh) the guard plugin in a MiniMax data directory.

    Idempotent: a second call with the same inputs writes nothing, so
    the files keep their bytes AND their modification times.

    Args:
        data_dir: The MiniMax data directory -- the one the mcode
            process runs with.
        python: The interpreter the hook runs under. Defaults to the
            interpreter this process runs under.

    Returns:
        The package root that was installed.
    """
    root = plugin_root(data_dir)
    (root / ".minimax-plugin").mkdir(parents=True, exist_ok=True)
    (root / "hooks").mkdir(parents=True, exist_ok=True)
    interpreter = python or sys.executable

    _write_if_changed(
        root / ".minimax-plugin" / "plugin.json",
        json.dumps(plugin_manifest(), indent=2, ensure_ascii=False).encode("utf-8"),
    )
    _write_if_changed(
        root / "hooks" / "hooks.json",
        json.dumps(hooks_document(interpreter), indent=2, ensure_ascii=False).encode(
            "utf-8"
        ),
    )
    _write_if_changed(
        root / HOOK_SCRIPT_NAME, hook_script_source().encode("utf-8")
    )
    _write_if_changed(root / "icon.png", base64.b64decode(_ICON_PNG_B64))
    return root


def is_native_write(payload: Any) -> bool:
    """Whether the payload asks for one of the native write tools.

    Args:
        payload: The payload MiniMax Code wrote to the hook's standard
            input.

    Returns:
        ``True`` when the payload names a tool that writes a file.
    """
    if not isinstance(payload, Mapping):
        return False
    return str(payload.get("tool_name") or "") in NATIVE_WRITE_TOOLS


def native_path_keys(tool_name: str) -> Tuple[str, ...]:
    """The keys to look a native write's path up under, in order.

    The tool's own spelling comes first -- ``path`` for ``write``,
    ``file_path`` for ``edit`` -- and the other one after it, so a
    payload that names the path either way is found.

    Args:
        tool_name: The native tool the payload asks for.

    Returns:
        The keys to look under, most likely first.
    """
    primary = NATIVE_PRIMARY_PATH_KEY.get(tool_name)
    if primary is None:
        return NATIVE_PATH_KEYS
    return (primary,) + tuple(
        key for key in NATIVE_PATH_KEYS if key != primary
    )


def native_target_path(payload: Any) -> Optional[str]:
    """The file a native write payload is about.

    Args:
        payload: The payload MiniMax Code wrote to the hook's standard
            input.

    Returns:
        The path the write is about, or ``None`` when the payload names
        no path at all.  A write with no path is a write the guard
        cannot judge, so the caller has to REFUSE it rather than let it
        through.
    """
    if not isinstance(payload, Mapping):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return None
    tool_name = str(payload.get("tool_name") or "")
    for key in native_path_keys(tool_name):
        value = tool_input.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def map_native_payload(payload: Any) -> Optional[Dict[str, Any]]:
    """Translate a MiniMax Code hook payload into the guard's shape.

    The guard reads ``tool_input.file_path`` -- that is the shape the
    claude backend's hook has always used, and reusing it is what makes
    the SAME guard script answer for both backends.

    The native tools do not all spell the path that way: mcode's own
    ``write`` takes ``path`` and its own ``edit`` takes ``file_path``.
    Both spellings are accepted, so the payload either tool sends is
    translated into the one the guard reads.

    Args:
        payload: The payload MiniMax Code wrote to the hook's standard
            input.

    Returns:
        The payload the guard reads, or ``None`` when there is nothing
        to translate: the call is not a write, or it is a write whose
        target the payload does not name.  The second case is a write
        the guard cannot judge -- the hook refuses it rather than
        letting it through.
    """
    if not is_native_write(payload):
        return None
    target = native_target_path(payload)
    if not target:
        return None
    return {"tool_input": {"file_path": target}}


def _guard_script_path() -> Path:
    """Where the guard that decides a write lives.

    It is this repository's own ``backend/verification_write_guard.py``
    -- not the copy the claude backend materialises into a temp
    directory.  A copy of the rules is a second set of verdicts: the
    two backends drift apart, and the guard stops being a guard.

    Returns:
        The path of the guard module.
    """
    return Path(__file__).resolve().parents[1] / "verification_write_guard.py"


def _formal_repo_path() -> Path:
    """The checkout the backend runs from -- the guard's legacy fallback."""
    raw = os.environ.get("PDT_FORMAL_REPO_PATH")
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def _plans_dir() -> Optional[Path]:
    """The plans root, as the environment names it."""
    try:
        from plan_env import plans_dir

        return plans_dir()
    except Exception:
        return None


def _declared_manifest_hash(allowed: List[Any]) -> str:
    """The identity of a declaration, so a refusal can name it.

    Sorted, because a declaration is a SET of files and the order the
    planner happened to emit them in must not read as a different
    declaration.
    """
    manifest = "\n".join(sorted(str(x) for x in allowed))
    return hashlib.sha256(manifest.encode()).hexdigest()[:16]


def guard_env(cwd) -> Dict[str, str]:
    """The environment the guard is run with.

    This is the guard's OWN environment -- the one the guard script
    reads when it decides a write -- and not the mcode process's.  The
    two are different on purpose: the mcode process's environment is
    sanitised before it reaches the hook, so the values that decide a
    verdict have to travel in the dispatch context instead.

    The rules themselves are the claude backend's rules, read from the
    same places: the project directory is the run's working directory,
    the broker socket is derived from it, the task's facts come from
    the usage registry, and the declaration is stamped only when there
    is a task to stamp it for.

    Args:
        cwd: The working directory of the run.

    Returns:
        The environment, as a mapping of names to values.
    """
    project = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    env: Dict[str, str] = {
        "PDT_PROJECT_DIR": str(project),
        "PDT_LOCK_BROKER": str(socket_path(project)),
        "PDT_LOCK_CLI": str(Path(__file__).resolve().parents[1] / "file_lock_cli.py"),
        # Where the guard records refused undeclared paths.  Best effort
        # by design: the marker is a second, machine-readable channel
        # for a message that otherwise only reaches the agent.
        "PDT_UNDECLARED_WRITE_DIR": str(
            Path(tempfile.gettempdir()) / "pdt-undeclared-writes"
        ),
        # The wait for a lock another task holds.  It has to fit inside
        # the hook's budget, so that "busy" becomes a refusal the agent
        # can retry rather than a timeout that lets the write through.
        "PDT_LOCK_TIMEOUT": str(LOCK_WAIT_S),
        # The guard decides what counts as scratch space with
        # ``tempfile.gettempdir()`` in ITS OWN process, so this is the
        # ambient temp root -- not the per-dispatch scratch directory
        # the mcode process runs with.
        "TMPDIR": tempfile.gettempdir(),
        "PDT_FORMAL_REPO_PATH": str(_formal_repo_path()),
    }
    plans = _plans_dir()
    if plans is not None:
        env["PDT_PLANS_DIR"] = str(plans)

    try:
        from usage_registry import (
            current_task_allowed_files,
            current_task_id,
            current_task_is_readonly,
            current_task_report_path,
        )
    except Exception:
        return env

    task_id = current_task_id()
    if not task_id:
        # A run without a task has no declaration, no lock identity and
        # no read-only verdict.  Nothing is stamped: the guard's own
        # no-task case fails open, exactly as it does on the claude
        # backend.
        return env
    env["PDT_LOCK_TASK_ID"] = str(task_id)
    if current_task_is_readonly():
        env["PDT_READONLY_TASK"] = "1"
    allowed = current_task_allowed_files()
    if allowed is not None:
        env["PDT_ALLOWED_WRITE_FILES"] = json.dumps(allowed)
        env["PDT_DECLARED_MANIFEST_HASH"] = _declared_manifest_hash(allowed)
    report = current_task_report_path()
    if report:
        env["PDT_REPORT_PATH"] = report
    return env


@dataclass(frozen=True)
class GuardPlan:
    """What one dispatch needs, decided before the run starts.

    Attributes:
        data_dir: The MiniMax data directory the plugin is installed in.
        scratch: The per-dispatch scratch directory.  It holds the
            dispatch context, and it is the mcode process's ``TMPDIR``.
        python: The interpreter the hook runs under.
        env: The environment the guard is run with.
        guard_script: The guard script the hook runs.
    """

    data_dir: Path
    scratch: Path
    python: str
    env: Dict[str, str] = field(default_factory=dict)
    guard_script: str = ""


def guard_armed() -> bool:
    """Whether this run is one PDT dispatched for a task.

    The guard's rules are a TASK's rules: the declaration, the
    read-only verdict and the lock identity exist for a task and for
    nothing else.  A run without a task has none of them to enforce,
    and arming the guard for it would mean writing into the account's
    own data directory for a run that has no permission slip to
    protect.  The account's directory is not PDT's to take over.

    This is the same asymmetry the claude backend's guard uses: a
    call made outside a task scope is never marked, and the no-task
    case fails open.

    Returns:
        Whether the guard applies to the run in scope.
    """
    try:
        from usage_registry import current_task_id

        return bool(current_task_id())
    except Exception:
        return False


def guard_plan(cwd, data_dir) -> GuardPlan:
    """Decide what one dispatch of the guard needs.

    Nothing is written here: the plugin is installed and the context is
    written when the run is about to start, because MiniMax Code loads
    its plugins when it starts.

    Args:
        cwd: The working directory of the run.
        data_dir: The MiniMax data directory.

    Returns:
        The plan.
    """
    scratch = (
        Path(tempfile.gettempdir())
        / f"pdt-mcode-guard-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    )
    return GuardPlan(
        data_dir=Path(data_dir).expanduser(),
        scratch=scratch,
        python=sys.executable,
        env=guard_env(cwd),
        guard_script=str(_guard_script_path()),
    )


def _guard_context(plan: GuardPlan) -> Dict[str, Any]:
    """The dispatch context, as the hook reads it."""
    return {
        "guard_script": plan.guard_script,
        "backend_dir": str(Path(__file__).resolve().parents[1]),
        "python": plan.python,
        "env": dict(plan.env),
    }


@contextmanager
def guard_prepare(plan: GuardPlan) -> Iterator[None]:
    """Hold the guard in place for the length of one run.

    The plugin is installed (so MiniMax Code finds it when it starts)
    and the dispatch context is written (so the hook finds the task it
    is guarding).  Both are undone afterwards: the scratch directory
    goes away entirely, so the next run cannot read this run's task
    context.

    Args:
        plan: The plan for this dispatch.

    Yields:
        While the run is in flight.
    """
    plan.scratch.mkdir(parents=True, exist_ok=True)
    try:
        install_plugin(plan.data_dir, plan.python)
        (plan.scratch / CONTEXT_FILE_NAME).write_text(
            json.dumps(_guard_context(plan), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        yield
    finally:
        shutil.rmtree(plan.scratch, ignore_errors=True)


#: The hook MiniMax Code runs.  Standard library only, and it reads
#: nothing but its standard input, the dispatch context and the guard
#: script it is told to run.
_HOOK_SCRIPT = '''\
"""The MiniMax Code plugin hook that applies PDT's write guard.

MiniMax Code runs this before every ``write`` and every ``edit``.  The
verdict is the exit code: 0 allows the call, 2 refuses it and the
refusal reason is written to standard error, where the agent sees it.

Two things this script cannot do
--------------------------------

It cannot read the ``PDT_*`` environment.  MiniMax Code hands a hook
child a sanitised environment -- PATH, HOME, LANG, TERM, SHELL, USER,
TMPDIR and a handful of platform variables -- so the project directory,
the task id, the declaration and the broker socket do not reach it by
inheritance.  They travel in the dispatch context instead, which the
adapter writes into the per-dispatch scratch directory and addresses
through ``TMPDIR`` -- one of the few variables the sanitiser keeps.

It cannot wait for long.  A hook that runs out of time is IGNORED by
MiniMax Code, and an ignored hook lets the write through.  So the guard
runs under a budget that is smaller than the handler's own timeout, and
a guard that did not answer inside it is a REFUSAL rather than a
silence.

The three failure modes are deliberately different from each other: a
run with no dispatch context is allowed (it is somebody's own use of
the CLI, not a task), a context that names a guard that is not there is
refused (a broken install must not answer "yes"), and a write whose
target the payload does not name is refused (a guard that cannot judge
a write must not answer "yes" either).
"""

import json
import os
import pathlib
import subprocess
import sys

#: The file the dispatch context travels in, inside ``TMPDIR``.
CONTEXT_FILE_NAME = "pdt-guard-context.json"

#: The native tool names that write a file.
WRITE_TOOLS = ("write", "edit")

#: The key each native write tool names the target path with: mcode's
#: own ``write`` takes ``path``, its own ``edit`` takes ``file_path``.
PRIMARY_PATH_KEY = {"write": "path", "edit": "file_path"}

#: Every spelling a native write payload may name the path with.  Both
#: are accepted for either tool -- which one arrives is MiniMax Code's
#: business, and the guard has to judge the write either way.
PATH_KEYS = ("file_path", "path")

#: How long the guard script is given.  It has to be SMALLER than the
#: handler's timeout in the hook document: a hook that is killed at the
#: handler's timeout is ignored, and an ignored hook lets the write
#: through.
BUDGET_S = 8


def _context():
    """The dispatch context, or ``None`` when this is not a PDT run."""
    tmpdir = os.environ.get("TMPDIR") or ""
    if not tmpdir:
        return None
    path = pathlib.Path(tmpdir) / CONTEXT_FILE_NAME
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _target(payload, tool):
    """The file the write is about, under either spelling.

    MiniMax Code's own ``write`` names the path ``path`` and its own
    ``edit`` names it ``file_path``; the other spelling is accepted as
    well, so a payload that arrives under either name is judged by the
    guard instead of being handed to it as a write with no target.

    Returns an empty string when the payload names no file: the guard
    judges a file, so a write it cannot be told about is a write the
    hook has to refuse rather than pass on.
    """
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return ""
    primary = PRIMARY_PATH_KEY.get(tool)
    keys = [primary] if primary else []
    keys += [key for key in PATH_KEYS if key != primary]
    for key in keys:
        value = tool_input.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def main():
    try:
        raw = sys.stdin.read()
    except Exception:
        raw = ""
    try:
        payload = json.loads(raw or "{}")
    except Exception:
        payload = {}

    tool = str(payload.get("tool_name") or "")
    if tool not in WRITE_TOOLS:
        sys.exit(0)
    target = _target(payload, tool)
    if not target:
        # A write the guard cannot be told about is a write the guard
        # cannot judge.  Allowing it would make the guard a no-op for
        # this shape of call -- configured, running, and answering
        # "yes" to a write it never looked at.  So it is refused.
        print("[pdt] the write guard could not tell which file the write "
              "is about (the payload named neither path nor file_path); "
              "refusing the write.", file=sys.stderr)
        sys.exit(2)

    context = _context()
    if context is None:
        # Not a PDT dispatch: no task, no declaration, no broker.  There
        # is nothing to refuse this by, and refusing every write in the
        # user's own CLI would be worse than not guarding.
        sys.exit(0)

    guard = str(context.get("guard_script") or "")
    if not guard or not os.path.exists(guard):
        print("[pdt] the write guard is not installed; refusing the write "
              "to " + str(target) + ".", file=sys.stderr)
        sys.exit(2)

    env = dict(context.get("env") or {})
    for key in ("PATH", "HOME"):
        value = os.environ.get(key)
        if value and key not in env:
            env[key] = value

    python = str(context.get("python") or "") or sys.executable
    try:
        proc = subprocess.run(
            # "--mode write" names the guard's WRITE branch: the guard
            # module also carries the verification sub-agent's scope
            # rule, and that one is off unless its own switch is set.
            [python, guard, "--mode", "write"],
            input=json.dumps({"tool_input": {"file_path": str(target)}}),
            capture_output=True,
            text=True,
            env=env,
            timeout=BUDGET_S,
        )
    except subprocess.TimeoutExpired:
        print("[pdt] the write guard did not answer within " + str(BUDGET_S)
              + " seconds; refusing the write to " + str(target) + ". This "
              "is a refusal, not a permission: if the file is free, retry "
              "the edit.", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        print("[pdt] the write guard failed (" + type(exc).__name__ + "); "
              "refusing the write to " + str(target) + ".", file=sys.stderr)
        sys.exit(2)

    if proc.stderr:
        sys.stderr.write(proc.stderr)
    # The guard answers 0 or 2.  Anything else is a guard that did not
    # answer, and a guard that did not answer must not answer "yes".
    sys.exit(0 if proc.returncode == 0 else 2)


if __name__ == "__main__":
    main()
'''
