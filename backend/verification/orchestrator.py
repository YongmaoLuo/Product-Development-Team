"""
Verification Orchestrator — Manages Verification Cycles and State Transitions
============================================================================

Core responsibilities:
- Drive the verification loop via VerificationAgent
- Apply 3-layer loop control: round limits, same-failure detection, user intervention
- Coordinate RepairTaskGenerator when verification fails
- Persist all state transitions through PlanState
"""

import contextlib
import hashlib
import inspect
import io
import json
import logging
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any, Set, Tuple

from coding_tool import CodingTool, ClaudeCodingTool
from config_paths import resolve_state_db_path
# 2026-12-12: the typed "the provider chain ran out of budget" signal.
# The orchestrator has to recognise it BEFORE it writes the round's
# terminal status — see ``start_verification_cycle``'s catch arm.
from capacity_wait import QuotaWaitExhausted
from plan_state import PlanState
from verification_agent import (
    VerificationAgent,
    # 2026-10-27 (R5): "did the environment take this entry out of the
    # round?" — ONE rule, read by the report builder, by the verdict
    # derivation (``_derive_overall_status``) and, from here on, by the
    # criterion layer that decides whether a round judged anything at
    # all. The orchestrator does not get a second, looser copy of it.
    _entry_is_environment_blocked,
    # 2026-11-03: the same rule for the infra terminal — "did the
    # environment never let the round judge this entry?"  ONE rule, the
    # one the report builder wrote it with.
    _entry_is_infrastructure_unresolved,
    # 2026-10-31: the evidence travels as a JSON **string** on the
    # report's entries, so every reader has to parse it before it can
    # ask a question of it.  ONE rule for that, the same one the agent
    # uses — the orchestrator does not get a second, looser copy.
    _result_evidence,
)
# 2026-11-01: the verdict a gate writes when its answer could not be
# parsed and its retry budget ran out — the same word
# ``verification_subagent`` writes (``VERDICT_UNKNOWN``) and the same
# word ``verification_buckets`` keeps (``STATUS_UNKNOWN``).  It is
# imported rather than re-spelled: the verdict vocabulary has one home,
# and the orchestrator does not get a second, looser copy of it.
from verification_buckets import STATUS_UNKNOWN
from repair_generator import (
    RepairTaskGenerator,
    # 2026-10-23: the plan's own constraints. ``_plan_intent`` reads the
    # constraint sentences the plan states about itself, and
    # ``apply_intent_gate`` keeps a repair row that crosses one of them
    # from becoming a repair task.
    _plan_intent,
    apply_intent_gate,
    # 2026-11-02: one place formats the repair id, so the chain's tasks
    # and the plain rows' are written in the same shape.
    format_repair_task_id,
)
# 2026-10-22: the type a cancelled round raises. Dependency-free, so a
# top-level import carries no cycle risk.
from verification_cancel import VerificationCancelled
from verification.failure_triage import (
    CRITERION_DEFECT,
    DELIVERABLE_DEFECT,
    INFRA,
    Disposition,
    disposition_for,
    is_not_looser,
)
# 2026-10-27: the fingerprint of a failure — it says *whether* the root
# cause moved. It is a pure function: the loop's bookkeeping must be
# reproducible from the record alone.
from verification.failure_fingerprint import (
    advance_same_fingerprint_run,
    failure_fingerprint,
    fingerprint_rule,
)

#: 2026-12-13 (third review) — the sentinel that says "the verification
#: plan has not been parsed yet".  It is **not** ``None``: a missing
#: plan file caches as "no points", and that cache must be
#: distinguishable from "nothing has been read yet".
_PLAN_CACHE_UNSET = object()
# 2026-11-17: the wording, the options and the default for the question
# asked about a failed point that got no repair task — and for the
# question asked about a point the environment never let the round judge
# (the infra terminal).  The module is
# pure (it imports nothing from the backend), so it can be imported
# here without a cycle — and the orchestrator must not spell any of
# these out a second time: the same option table is read by the
# coverage check that decides *whether* to ask.
from verification.repair_coverage import (
    INFRA_TERMINAL_DEFAULT_OPTION,
    INFRA_TERMINAL_OPTIONS,
    MISSED_VP_DEFAULT_OPTION,
    MISSED_VP_OPTIONS,
    infra_terminal_question,
    missed_vp_question,
    recommended_default,
)
# 2026-11-01: the failing-file ownership table — "which task declares
# this file that just failed?". The table itself is a pure function in
# ``verification.scope_claims``; the orchestrator owns *when* it is
# computed, written down and handed to the refiner.
from verification.scope_claims import claim_failed_files, failed_files_from_output
from verification.triage_agent import VPTriageJudge
# 2026-11-06: the canonical spelling of a repo-relative path — the ONE
# rule, owned by the runner that mints the paths and read here, so the
# identity of a failure never depends on how the path was written.
from verification_ci_runner import canonical_repo_path
from verification_plan_delta import (
    OBSOLETE_FIELD,
    OBSOLETE_REASON_FIELD,
    OBSOLETE_ROUND_FIELD,
    PlanDelta,
    PlanDeltaPersistError,
    REPLACEMENT_FOR_FIELD,
    apply_delta_persisted,
)


#: The version of ``verification_loop_tracking.json`` this module writes.
#:
#: v1 stored the failed verification-point ids and one counter for the
#: whole set, so a point that kept failing for a *different* reason
#: still read as "the same failure" as the round before. v2 stores the
#: failed ``(point, failure class)`` pairs and counts each pair on its
#: own.
_LOOP_TRACKING_VERSION = 2

#: The separator between a point id and its failure class in a decision
#: key — the same spelling :func:`verification.failure_triage.decision_key`
#: uses, so a key reads the same in a log line as it does on disk.
_DECISION_KEY_SEPARATOR = "|"

#: The event name the "the same repair task id appeared twice in one
#: batch" warning carries. It is the name an operator greps for, so it
#: must not change with the wording of the message.
_REPAIR_TASK_DUPLICATE_EVENT = "verification_repair_task_duplicate_id"


def _decision_key_str(key: Tuple[str, str]) -> str:
    """The on-disk spelling of one ``(point, failure class)`` pair."""
    vp_id, failure_class = key
    return f"{vp_id}{_DECISION_KEY_SEPARATOR}{failure_class}"


def _parse_decision_key(text: Any) -> Optional[Tuple[str, str]]:
    """Read one decision key back, or ``None`` when it is malformed.

    A key without the separator names a point but not a class, and a
    class is not something this module may guess — so the entry is
    dropped rather than completed.
    """
    if not isinstance(text, str):
        return None
    vp_id, separator, failure_class = text.partition(_DECISION_KEY_SEPARATOR)
    if not separator or not vp_id:
        return None
    return (vp_id, failure_class)


def _parse_failure_fingerprints(raw: Any) -> Dict[str, List[Optional[str]]]:
    """The fingerprint pairs a payload carries, as ``{vp_id: [prev, curr]}``.

    The payload's ``failure_fingerprints`` key is **optional** — a
    payload written before the fingerprints existed simply does not have
    it, and that is not an error: the reader returns an empty map and
    the loop keeps its old behaviour.

    A pair is ``[fp_prev, fp_curr]``: the fingerprint of the point's
    failure in the previous round and in the current one. The previous
    slot may be ``None`` — a point that failed for the first time has no
    previous fingerprint, and "we do not know" must not be spelled as
    "it was the same" (nor as a KeyError further down).

    A malformed pair is dropped rather than repaired: a half-written
    fingerprint is not evidence about anything.
    """
    out: Dict[str, List[Optional[str]]] = {}
    if not isinstance(raw, dict):
        return out
    for vp_id, pair in raw.items():
        if not isinstance(vp_id, str) or not vp_id:
            continue
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        fp_prev, fp_curr = pair
        if fp_prev is not None and not isinstance(fp_prev, str):
            continue
        if not isinstance(fp_curr, str) or not fp_curr:
            continue
        out[vp_id] = [fp_prev, fp_curr]
    return out


def _parse_failure_fingerprint_rules(raw: Any) -> Dict[str, List[Optional[str]]]:
    """The rules the fingerprint pairs carry, as ``{vp_id: [prev, curr]}``.

    The payload's ``failure_fingerprint_rules`` key is **optional** — a
    payload written before the rules existed does not have it, and that
    is not an error: the reader returns an empty map and the loop keeps
    its old behaviour.

    A pair is ``[rule_prev, rule_curr]``: the rule the previous round's
    fingerprint was computed under, and the rule this round's was. A
    slot may be ``None`` — "we do not know which rule produced that
    side" — and that is not the same as "it was the same rule" (nor a
    ``KeyError`` further down).

    A malformed pair is dropped rather than repaired: half a rule is
    not evidence about anything. A rule that is not a non-empty string
    reads as unknown, so an unreadable rule degrades to "we do not
    know" instead of poisoning the comparison.
    """
    out: Dict[str, List[Optional[str]]] = {}
    if not isinstance(raw, dict):
        return out
    for vp_id, pair in raw.items():
        if not isinstance(vp_id, str) or not vp_id:
            continue
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        rule_prev, rule_curr = pair
        out[vp_id] = [_known_rule_id(rule_prev), _known_rule_id(rule_curr)]
    return out


def _known_rule_id(value: Any) -> Optional[str]:
    """A rule id a record carries, or ``None`` when it carries none."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _parse_same_fingerprint_runs(raw: Any) -> Dict[str, int]:
    """The consecutive-run counts a payload carries, as ``{vp_id: n}``.

    The payload's ``same_fingerprint_runs`` key is **optional** — a
    payload written before the counter existed simply does not have it,
    and that is not an error: the reader returns an empty map and the
    loop keeps its old behaviour.

    A count that cannot be read is dropped rather than repaired: a
    half-written counter is not evidence about anything. Only a
    non-negative ``int`` is a count — ``True`` is not a count (it is a
    bool, and ``bool`` is a subclass of ``int``), and a negative count
    never happened.
    """
    out: Dict[str, int] = {}
    if not isinstance(raw, dict):
        return out
    for vp_id, value in raw.items():
        if not isinstance(vp_id, str) or not vp_id:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        if value < 0:
            continue
        out[vp_id] = value
    return out


def _parse_unjudged_streak(raw: Any) -> int:
    """The unjudged-round streak a payload carries, as a count.

    2026-11-27.  The payload's ``unjudged_streak`` key is **optional** —
    a payload written before the counter existed simply does not have
    it, and that is not an error: the reader returns ``0`` and the round
    asks its question the way it always did.

    A count that cannot be read is **not** repaired: a half-written
    counter is not evidence about anything.  Only a non-negative ``int``
    is a count — ``True`` is not a count (it is a bool, and ``bool`` is
    a subclass of ``int``), and a negative count never happened.
    """
    if isinstance(raw, bool) or not isinstance(raw, int):
        return 0
    return max(0, raw)


#: The fence that carries a **declaration** in a report.
#:
#: Only a block whose info string is exactly ``json`` is read. A
#: ``python`` block, a ``bash`` block and a tilde fence are not
#: declarations, and prose is not a declaration either — the reader
#: reads what the author declared, and nothing else.
_JSON_FENCE_RE = re.compile(
    r"^[ \t]*```[ \t]*json(?![A-Za-z0-9_])[ \t]*\r?\n?(.*?)```",
    re.DOTALL | re.MULTILINE,
)


def _decision_status_value(decision: Any) -> str:
    """The status of a stored decision, as the plain string it is.

    The stored form is a string (``hitl.models.Decision.status``), but a
    decision handed around as an enum member carries its value inside
    ``.value`` — and ``str()`` on a ``str``-mixin enum is *not* its
    value on modern Python.  Both spellings are therefore read the same
    way, so a status is never mistaken for another one.
    """
    status = getattr(decision, "status", "")
    value = getattr(status, "value", status)
    return str(value or "")


#:
#: The chain outlives a single round: the diagnosis is dispatched in one
#: round and answered in the next, and every round runs in a **fresh**
#: orchestrator. So the stage the chain stands at cannot live in memory —
#: it is the plan's own history, and it goes next to the round payload
#: that already is (``verification_loop_tracking.json``).
_ROOT_CAUSE_CHAIN_FILENAME = "verification_root_cause_chain.json"

#: The chain's stages, per point:
#:
#: ``root_cause``
#:     The point's root cause moved. What it owes now is a **diagnosis**:
#:     a read-only task that delivers a root-cause report.
#: ``implementation``
#:     The diagnosis came back with a scope. What the point owes now is
#:     **exactly one** implementation task — the blind repairs are over.
#: ``MACHINE_EXHAUSTED``
#:     The machine's road on this point is walked out: one diagnosis, one
#:     implementation, and the point still fails. A human takes it from
#:     here.
#:
#: 2026-11-06. The stage used to be spelled ``BLOCKED_ON_USER``, which
#: said the same thing twice and meant two different things: the chain's
#: stage said it, and the round's payload said it about "a decision is
#: waiting for an answer".  The chain's stage says nothing about a
#: question: the machine can be exhausted **without** anybody having
#: been asked (the decision may even be ``unroutable``).  The stage is
#: therefore named after what it says — the machine is out of road.
_CHAIN_STAGE_ROOT_CAUSE = "root_cause"
_CHAIN_STAGE_IMPLEMENTATION = "implementation"
CHAIN_STAGE_MACHINE_EXHAUSTED = "MACHINE_EXHAUSTED"

#: The stage name the chain's record carried before 2026-11-06.
#:
#: Read-side only: a record written by an older build still says
#: ``BLOCKED_ON_USER``, and it must keep meaning "the machine is out of
#: road" — never "the point is not on the chain" and never "the stage is
#: unknown".  :func:`_normalise_chain_stage` maps it onto the current
#: name, so the next write lands the new one.
_CHAIN_STAGE_LEGACY_BLOCKED_ON_USER = "BLOCKED_ON_USER"

def _recorded_head_sha(value: Any) -> Optional[str]:
    """The commit sha a record carries — or ``None`` when it carries none.

    A record that does not say which commit it describes cannot be
    compared with the current HEAD, so it reads as "unknown" rather than
    as some sha. An empty string is the same answer: a sha is never
    empty.
    """
    if isinstance(value, str):
        sha = value.strip()
        if sha:
            return sha
    return None

def _normalise_chain_stage(stage: Any) -> str:
    """The stage a chain record names, in the current vocabulary.

    2026-11-06. A record written before the rename says
    ``BLOCKED_ON_USER``; it means exactly what ``MACHINE_EXHAUSTED``
    means now.  The mapping is **one-way and total**: an unknown stage
    keeps its own name (the chain's vocabulary is not policed here —
    an unfamiliar stage must not read as "no chain" or "off the
    chain"), and the legacy name never survives into memory.

    The next write of the record lands the new name, so a legacy record
    is rewritten once and never read as legacy again.
    """
    text = str(stage or "")
    if text == _CHAIN_STAGE_LEGACY_BLOCKED_ON_USER:
        return CHAIN_STAGE_MACHINE_EXHAUSTED
    return text

def load_root_cause_chain(plan_dir: Any) -> Dict[str, Any]:
    """The chain's record: ``{"version", "stage", "vps", "head_sha"}``.

    ``head_sha`` (2026-11-05) is the commit the chain describes —
    ``None`` when the record does not say (a record written before the
    chain carried one).

    A record that cannot be read is an **empty** chain, not an error:
    the worst a lost record can do is send the plan back to the
    repair path it came from, and a round must never die because a
    file is unreadable.

    This is the module-level form of
    :meth:`VerificationOrchestrator._load_root_cause_chain`, and the
    two read the same file the same way: the chain is read by more
    than one caller (the orchestrator itself, and the terminal
    decision port that takes a point off the chain), and two readers
    that disagree about the record's shape would be two truths about
    the same file.
    """
    empty = {
        "version": 1,
        "stage": "",
        "vps": {},
        "head_sha": None,
    }
    path = Path(plan_dir) / _ROOT_CAUSE_CHAIN_FILENAME
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(raw, dict):
        return empty
    vps = raw.get("vps")
    clean: Dict[str, Dict[str, Any]] = {}
    if isinstance(vps, dict):
        for vp_id, entry in vps.items():
            if not isinstance(vp_id, str) or not vp_id:
                continue
            if not isinstance(entry, dict):
                continue
            kept = dict(entry)
            # 2026-11-06: a record written before the stage rename
            # still says ``BLOCKED_ON_USER``.  It is normalised **in
            # memory** — the point stays on the chain and keeps
            # saying "the machine is out of road" — and the next
            # write of the record lands the current name.
            if "stage" in kept:
                kept["stage"] = _normalise_chain_stage(kept["stage"])
            clean[vp_id] = kept
    return {
        "version": 1,
        "stage": _normalise_chain_stage(raw.get("stage")),
        "vps": clean,
        # 2026-11-05: the commit the chain describes. A record
        # written before the chain carried one reads as "unknown"
        # (``None``) — not as an error, and not as some sha.
        "head_sha": _recorded_head_sha(raw.get("head_sha")),
    }


def save_root_cause_chain(plan_dir: Any, payload: Mapping[str, Any]) -> None:
    """Write the chain's record.

    Best-effort and atomic, like every other record the orchestrator
    keeps: a write failure must never abort a round that has already
    reached its verdict, and a reader must never see half a file.

    2026-11-05: the record always carries ``head_sha`` — the commit
    the chain describes, or ``None`` when it does not describe one.
    The field is nullable on purpose: a reader must be able to ask the
    question without guarding for its absence.

    This is the module-level form of
    :meth:`VerificationOrchestrator._save_root_cause_chain`; it writes
    the same file, in the same shape, as the method does.
    """
    record = dict(payload)
    record["head_sha"] = _recorded_head_sha(record.get("head_sha"))
    path = Path(plan_dir) / _ROOT_CAUSE_CHAIN_FILENAME
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
def _is_counted_failure(key: Tuple[str, str]) -> bool:
    """Whether this failure may move the same-cause counter.

    Only the failures a human should see move it: an infrastructure
    blip is not evidence that the work is wrong, and an out-of-scope
    check is not evidence of anything. Counting either would escalate a
    healthy run to a human and would make the counter report "same
    cause, twice" about two failures that have nothing in common.

    The rule is :func:`verification.failure_triage.is_counted` — the
    same one the failure-disposition chain uses — so the counter and
    the disposition never disagree about what counts.
    """
    from verification import failure_triage

    return failure_triage.is_counted(key[1])


#: The reason the loop stops when the triage could not name the failure.
#:
#: The loop knows it is stuck on a failure and knows the failure is not
#: one it can fix by itself — but it does not know *what* the failure
#: is, because the judge could not check its own answer. A human has
#: to look, and the reason says so in a shape a card can render.
STOP_REASON_NO_TRIAGE_CONCLUSION = "same_failure_no_triage_conclusion"

#: The reason a round carries when the triage itself could not deliver
#: an answer.
#:
#: The provider blew up, the payload was not a JSON object, or the
#: quote the answer carried could not be verified against the recorded
#: failure. None of those is a statement about the failure — they are
#: statements about the triage — so the round is *not* stopped on it:
#: the repair path gets its chance and the same-cause counter is left
#: alone. Stopping here would void a criterion over a triage that
#: never classified anything.
#:
#: 2026-10-23 (VP-019): before this reason existed the two failures
#: were indistinguishable — the shipped judge answers with a
#: conclusion instead of raising, so every technical failure landed in
#: the "no conclusion" branch and stopped the chain with an empty
#: ``repair_tasks``.
REASON_TRIAGE_UNAVAILABLE = "triage_unavailable"

#: The reason the loop stops when the triage named a broken criterion.
#:
#: A criterion defect cannot be repaired by reworking the deliverable:
#: the check itself is wrong, so the loop stops and a human fixes the
#: check.
#:
#: 2026-10-22: the loop stops here only when the triage named the broken
#: criterion **without saying what should replace it**. When the triage
#: does propose a replacement, the loop replaces the criterion itself
#: (see :meth:`VerificationOrchestrator._apply_criterion_replacement`)
#: and keeps going — see :data:`REASON_CRITERION_REPLACED`.
STOP_REASON_CRITERION_DEFECT = "same_failure_criterion_defect"

#: The reason a round carries when the triage's proposed replacement was
#: used: the broken criterion was obsoleted and a new one took its place
#: on disk, so the loop continues with the *new* criterion.
REASON_CRITERION_REPLACED = "criterion_replaced"

#: The reason a round carries when the repair budget is spent and the
#: failure is still there.
#:
#: 2026-11-06 (the root-cause chain is gone): the chain used to be the
#: thing that escalated a repeated failure, and it had its own stages.
#: With the chain deleted there is one ordinary repair loop, so the
#: repeat itself has to carry the verdict: the same failure repeated
#: after the budget was spent → a human has to look.
#:
#: The spelling is the state machine's own closed vocabulary
#: (``same_failure_repeated_after_max_attempts`` is in
#: ``plan_state.stop_verification_loop``'s valid reasons), so the code
#: the triage's verdict carries is the code the machine compares
#: against.
STOP_REASON_MAX_ATTEMPTS = "same_failure_repeated_after_max_attempts"

#: The reason a round's **terminal decision record** carries when the
#: round could not be judged at all.
#:
#: 2026-11-27.  The round produced no verdict about the deliverable: a
#: point's outcome could not be read (``UNKNOWN``) or a gate ran out of
#: budget (``INCONCLUSIVE``).  The round stops the chain and asks a human
#: what happens next — the sidecar next to the plan says **why** the
#: question was asked, and this is that sentence.
#:
#: This word lives in the **sidecar**, not in the chain's stop-reason
#: vocabulary: the round's own ``stop_reason`` stays ``None`` (the
#: verdict is the ``status``, and the state machine's vocabulary is
#: closed — see ``_judged_nothing_cycle_result``).
STOP_REASON_VERDICT_UNAVAILABLE = "verdict_unavailable"

#: How many times the **same** failure fingerprint may buy a repair task
#: before the point stops being handed to the repair model.
#:
#: 2026-11-09 (arch decision point 3): a point whose failure fingerprint
#: did not move has been reworked to no effect — VP-004 was repaired eight
#: times and VP-008/VP-009 seven times each, every round a new repair task
#: for a defect nobody re-read. The counter is the number of repairs that
#: already happened, so the budget is "two repair rounds with the same
#: fingerprint, then stop asking the model".
#:
#: The count comes from the same-fingerprint streak
#: (:attr:`VerificationOrchestrator._same_fingerprint_runs`), which the
#: round persists — so the budget survives the fresh orchestrator every
#: round is built with. A point whose fingerprint *changed* is a different
#: failure and starts the budget again.
_MAX_SAME_FINGERPRINT_REPAIRS = 2

#: The source a question asked from the verification side carries.
#:
#: The verification loop waits for the questions it recognises by this
#: name (``verification_loop.VERIFICATION_DECISION_SOURCE``), so a
#: question asked from here is one the round will wait for.
VERIFICATION_DECISION_SOURCE = "verification"

#: The answers an out-of-scope question offers.
#:
#: The check asked for something nobody scoped. The two answers are the
#: two things a human can do about it: drop the check, or agree to
#: build what it asked for. There is no third — the plan's scope is
#: the plan's scope.
OUT_OF_SCOPE_OPTIONS = ("skip_the_check", "bring_it_into_scope")

#: The answer an out-of-scope question falls back to when nobody replies.
#:
#: ``auto`` mode needs one, and this is the conservative reading: the
#: check asked for something the plan never agreed to build, so the
#: default is to leave the plan alone.
OUT_OF_SCOPE_DEFAULT_OPTION = "skip_the_check"

#: 2026-12-05 — the answers offered whenever repair generation left content
#: behind that nobody could turn into a repair task, whether that content
#: belongs to one verification point or to the plan as a whole.
#:
#: Deliberately ONE vocabulary for every such question. The human decision
#: already has its words; inventing a second set for "the model said
#: something we could not read" would make two questions that mean the same
#: thing read differently, and an operator comparing them would have to
#: learn which is which.
#:
#: The four answers are the four things that are actually different from
#: each other: ask the model again, have a person write the repair tasks,
#: accept that the verification point is mis-written (void it and add an
#: equivalent one), or stop the plan. A round that reached any of these
#: has real failures and no repair work, so "do nothing" is not on the
#: table.
REPAIR_UNUSABLE_OPTIONS = (
    "retry_generation",
    "human_supplies_repair_tasks",
    "void_vps_and_add_equivalent",
    "terminate_plan",
)

#: What an unusable-generation question falls back to when nobody replies.
#:
#: ``retry_generation`` — deliberately. The auto-loop's branch for this
#: round ``continue``s into another round; the default answer has to name
#: what the code actually does when the clock runs out, or an unanswered
#: question would promise one thing while the loop did another. A
#: structural failure does waste rounds, but it does so visibly (each
#: round raises the question again, and the round budget bounds it)
#; terminating a plan on an unanswered question is the one outcome that
#: cannot be undone by replying later.
REPAIR_UNUSABLE_DEFAULT_OPTION = "retry_generation"

#: 2026-12-22 — the **family** of the questions that are all about one
#: event: repair-task generation left content that nobody could turn
#: into a repair task.
#:
#: Four ask points offer :data:`REPAIR_UNUSABLE_OPTIONS` — the
#: orchestrator's content question, the loop's unusable-repair question,
#: the loop's dead-end question and the loop's budget-exhausted
#: question.  They are four **views** of one event, and on 2026-12-22
#: they fired **four** questions about a single model reply: the
#: operator was handed the same question four times, and three of the
#: four said nothing the first one had not already said.
#:
#: So the event is named here, and the guard that keeps it to one
#: question is :func:`has_open_repair_generation_question`.
REPAIR_UNUSABLE_QUESTION_FAMILY = "repair_generation_unusable"


def _same_repair_question_round(
    decision_round: Any, question_round: Any,
) -> bool:
    """Whether a stored question and a new one are about the same round.

    The budget-exhausted tail runs after the loop is over, so it does not
    know its own round: the question it asks belongs to the **nearest**
    round, and a stored question without a round belongs to the nearest
    round too.  Both therefore match any round.
    """
    if question_round is None or decision_round is None:
        return True
    try:
        return int(decision_round) == int(question_round)
    except (TypeError, ValueError):
        return False


def has_open_repair_generation_question(
    plan_id: str, round_number: Optional[int] = None,
) -> bool:
    """Whether this plan already has an open question about this event.

    "Open" is the pair of states the verification loop waits on
    (``pending`` / ``paused``): a question nobody answered yet.  A
    settled question — answered, defaulted, expired, unroutable — is not
    open, so a later round may ask again.

    A question belongs to this family when it was asked by the
    **verification** side (``source == "verification"``) and it offers
    exactly :data:`REPAIR_UNUSABLE_OPTIONS` — the one vocabulary this
    family speaks.  The vocabulary is the identity: the four ask points
    are four views of one event, and a question that offers these four
    answers is a question about that event.

    **A store that cannot be read answers ``False``.**  The doubt
    resolves towards *asking*: a duplicate question is noise, while a
    question nobody ever saw is a plan that failed in silence.
    """
    from hitl.models import DecisionStatus
    from hitl.service import list_decisions

    open_statuses = (
        DecisionStatus.PENDING.value,
        DecisionStatus.PAUSED.value,
    )
    wanted = list(REPAIR_UNUSABLE_OPTIONS)
    try:
        decisions = list_decisions(plan_id)
    except Exception as exc:  # noqa: BLE001 — the store may be gone
        logger.warning(
            "[verification] the open repair-generation questions of plan %s "
            "could not be read: %s: %s",
            plan_id, type(exc).__name__, exc,
        )
        return False
    for decision in decisions:
        if str(getattr(decision, "source", "") or "") != (
            VERIFICATION_DECISION_SOURCE
        ):
            continue
        if str(getattr(decision, "status", "") or "") not in open_statuses:
            continue
        if list(getattr(decision, "options", []) or []) != wanted:
            continue
        if not _same_repair_question_round(
            getattr(decision, "round", None), round_number,
        ):
            continue
        return True
    return False

#: 2026-12-12 — the answers offered when the base-drift merge task was
#: never picked up and the plan has stopped.
#:
#: This question is NOT the unusable-repair question, and the two must not
#: be confused.  There the model said something nobody could turn into a
#: repair task, and "ask the model again" was a real answer.  Here the
#: merge task was written, the executor never took it, and the chain has
#: already stopped (``loop_stopped`` / ``base_drift_never_progressed``) —
#: nothing is retried, so offering ``retry_generation`` was a lie about
#: what the code does.  An expired ``auto`` question recorded that lie as
#: the answer.
#:
#: The three answers are the three things that are actually different from
#: each other, and the default is the one the code really performs when
#: nobody replies: the plan stays stopped, waiting for a human to
#: reconcile the base by hand.
BASE_DRIFT_NEVER_PROGRESSED_OPTIONS = (
    "reconcile_base_by_hand",
    "stop_waiting_for_human",
    "terminate_plan",
)

#: What the base-drift question falls back to when nobody replies.
#:
#: The chain has already stopped on this branch: the plan is
#: ``loop_stopped`` with ``base_drift_never_progressed`` and no further
#: round is opened.  So the default has to name THAT — the plan waits for
#: a human and does nothing on its own.
BASE_DRIFT_NEVER_PROGRESSED_DEFAULT_OPTION = "stop_waiting_for_human"

#: The answers a terminal question offers.
#:
#: The chain's terminal branch stopped — the repair path could not get
#: the plan further — and a human has to say what happens next.  There
#: are two answers, and they are the two things that are actually
#: different from each other:
#:
#: * ``rerun_this_round`` — try the round again from the start, with
#:   the chain cleared so the round is not stopped by the same thing
#:   twice;
#: * ``revise_criterion`` — the criterion the round failed on is wrong,
#:   not the deliverable: the failed points are marked obsolete (the
#:   new criterion is written by the operator, outside the framework)
#:   and the round carries on without them.
#:
#: *Accepting* the failure and *generating repair tasks* used to be on
#: this list.  Neither was an option: accepting a failure is giving up
#: rather than choosing, and the repair-task answer differed from
#: *rerun this round* only by "with or without a task list".  The
#: decisions recorded before this change still name them, and they
#: still resolve — see :mod:`hitl.terminal_action`.
TERMINAL_OPTIONS = (
    "rerun_this_round",
    "revise_criterion",
)

#: The answer a terminal question falls back to when nobody replies.
#:
#: The default **follows the agent's advice**.  The judge read the
#: failure scene and said what it means, and a round nobody answered
#: should follow the judgement it was given rather than a constant
#: that ignores it.  So this constant is the fallback for the one case
#: where there is no advice to follow: a round whose analysis could
#: not be produced at all — the **fallback card** — which carries no
#: recommendation, because there was nothing to recommend.
#:
#: The conservative reading still holds for that case.  The fallback
#: must not change what the plan *is*.  *Revise the criterion*
#: obsoletes acceptance criteria — the plan would carry on with fewer
#: of them, and could then pass where it had failed — so it is not a
#: fallback for a question nobody was there to answer **and** nobody
#: analysed.  *Rerun this round* changes nothing about the plan: the
#: round runs again, and if it fails the same way the plan is asked
#: again (once per round attempt).
TERMINAL_DEFAULT_OPTION = "rerun_this_round"

#: The answers a same-fingerprint question offers.
#:
#: 2026-11-09 (arch decision point 3): a point whose **same** failure
#: fingerprint survived two repair rounds stops being handed to the
#: repair model.  The model is not making progress on it, so the only
#: thing left is a human's word — and there are exactly two words:
#:
#: * ``repair_again`` — the point is worth fixing after all; a human
#:   takes it on (or the operator reopens the budget);
#: * ``void_the_point`` — the point is retired: the defect it names is
#:   not the one worth fixing.
#:
#: There is no third answer on purpose: "keep repairing it with the
#: model" is the thing this question exists to stop.
SAME_FINGERPRINT_OPTIONS = ("repair_again", "void_the_point")

#: The answer a same-fingerprint question falls back to when nobody
#: replies.
#:
#: The conservative reading: a point the repair model could not move
#: after two rounds on the same fingerprint is *not* proof that the
#: deliverable is fine — but retiring it keeps the plan's own promise
#: (its acceptance criteria) intact, while re-repairing it burns the
#: rounds the points that can move are waiting for.
SAME_FINGERPRINT_DEFAULT_OPTION = "void_the_point"

#: The statuses that are **not** a failure.
#:
#: The terminal branch's failure list is the list of points a human has
#: to decide about, so a point that passed — or was never asked — does
#: not belong in it:
#:
#: * ``PASSED`` — the point was asked and it passed;
#: * ``SKIPPED`` — the point was done on purpose (a terminal success,
#:   ``verification_executor._TERMINAL_SUCCESS_STATUSES``);
#: * ``DEFERRED`` — the point did not run at all; it is counted on its
#:   own by :meth:`VerificationOrchestrator._terminal_deferred_count`.
#:
#: Everything else is a failure, ``SPLIT`` included: the executor calls
#: it a terminal success, but the failed-id collection has always
#: counted a split as a failure (it routes the point to repair), and
#: this list follows that definition rather than inventing a new one.
_TERMINAL_NON_FAILURE_STATUSES = frozenset({"PASSED", "SKIPPED", "DEFERRED"})

#: The marker that says "the point's own id is the point's id".
#:
#: :meth:`VerificationOrchestrator._ask_a_human_about` names the point a
#: question is about through ``vp_id``, and by default that is the id of
#: the point it was handed. A caller that asks about something that is
#: **not** a point — the chain's terminal branch asks about the plan —
#: passes ``vp_id=None`` instead. ``None`` is itself a legal value, so
#: "no point" and "not given" cannot be told apart without a marker of
#: their own; this is that marker, and it is the default so the two
#: readings stay distinguishable.
_VP_ID_FROM_POINT = object()


#: The module logger.
#:
#: The orchestrator's ``self.logger`` is injected by the callers that
#: have one — and nothing in the backend injects it, so every line
#: written through it alone was dropped on the floor. This logger is
#: always there, so an audit line that matters (a refused replacement,
#: a write that failed) is never silently lost.
logger = logging.getLogger(__name__)


#: The synthetic point id the plan-delta audit events are filed under.
#:
#: The event is about the **plan**, not about one verification point: a
#: refused replacement touches the plan file, so it cannot be filed
#: under the point whose criterion was to be replaced — that point's own
#: events say what happened to the check, not to the plan.
PLAN_DELTA_AUDIT_VP_ID = "__plan_delta__"

#: The synthetic point id the verifier-provenance audit events are filed
#: under (2026-11-05).
#:
#: The event is about the **round**, not about one verification point: it
#: says which file would grade the gate, and that is a fact about the
#: round before any point has run.
VERIFIER_PROVENANCE_AUDIT_VP_ID = "__preflight__"

#: The event written when the plan delta could not be written to disk.
EVENT_PLAN_DELTA_PERSIST_FAILED = "plan_delta_persist_failed"

#: The event written when the proposed replacement was refused on its
#: merits — it checks less than the criterion it replaces, or it is
#: unusable as it stands.
EVENT_PLAN_DELTA_REPLACEMENT_REJECTED = "plan_delta_replacement_rejected"

#: Why a proposed replacement was not used: the write did not land.
#:
#: The plan on disk still says what it said before, so the failure is
#: downgraded to a deliverable defect and the loop keeps repairing.
REPLACEMENT_REJECTED_PERSIST_FAILED = "persist_failed"

#: Why a proposed replacement was not used: it checks less than the
#: criterion it replaces (a rubber stamp is not a replacement).
REPLACEMENT_REJECTED_WEAKER_METHOD = "weaker_method"

#: Why a proposed replacement was not used: the proposal itself was
#: unusable (it carried no title, or the plan's own guard dropped it).
REPLACEMENT_REJECTED_INVALID_PROPOSAL = "invalid_proposal"

#: The audit event each rejection reason is filed under.
_REJECTION_EVENTS: Dict[str, str] = {
    REPLACEMENT_REJECTED_PERSIST_FAILED: EVENT_PLAN_DELTA_PERSIST_FAILED,
    REPLACEMENT_REJECTED_WEAKER_METHOD: EVENT_PLAN_DELTA_REPLACEMENT_REJECTED,
    REPLACEMENT_REJECTED_INVALID_PROPOSAL: (
        EVENT_PLAN_DELTA_REPLACEMENT_REJECTED
    ),
}


class TriageStopReason(str):
    """A stop reason that is a code to the machine and a verdict to a human.

    Two contracts meet at the stop reason, and neither fits into the
    other's value:

    * The **state machine's vocabulary** is a closed set of strings, and
      the whole verification stack compares a stop reason against it:
      the auto-loop's convergence guard, the terminal write's
      chain-ending decision, the ``plan_verification`` column, the API
      response model. A *mapping* that reached that stack would raise
      on the first membership test — ``dict`` is unhashable, so
      ``reason in frozenset`` is a ``TypeError`` — and the plan it
      belonged to would be stranded inside the verification family: a
      silent failure that looks like a plan that simply never finishes.
    * The **triage's verdict** is a mapping: which point failed, which
      failure class it was, and what the triage said about it. A bare
      string says only *that* the loop stopped, which is the very thing
      the triage was introduced to fix.

    So the reason *is* the code — a string, and therefore hashable,
    bindable, serialisable and comparable everywhere the vocabulary
    expects one — and the verdict travels with it. The verdict is read
    three ways, so every way a caller might reach for it works:
    through :attr:`verdict`, by subscript (``reason["vp_id"]``), and by
    comparison (``result["stop_reason"] == {...}``).
    """

    __slots__ = ("verdict",)

    def __new__(cls, code: str, verdict: Optional[Mapping] = None):
        obj = super().__new__(cls, code or "")
        obj.verdict = dict(verdict) if verdict else {}
        return obj

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, TriageStopReason):
            # Two reasons are the same reason when they say the same
            # thing: the same code *and* the same verdict. Comparing
            # the verdicts alone would let two different codes with
            # one verdict pass for each other.
            return (
                str.__eq__(self, other) is True
                and self.verdict == other.verdict
            )
        if isinstance(other, Mapping):
            return self.verdict == dict(other)
        return str.__eq__(self, other)

    def __ne__(self, other: Any) -> bool:
        verdict = self.__eq__(other)
        if verdict is NotImplemented:
            return verdict
        return not verdict

    def __getitem__(self, key: str) -> Any:
        """Read the verdict by key, the way a mapping would.

        The reason is a code with a verdict attached; when a caller
        writes ``reason["vp_id"]`` it means the verdict.
        """
        return self.verdict[key]

    def get(self, key: str, default: Any = None) -> Any:
        """The verdict's ``get`` — a key the verdict does not carry is
        not an error, it is the default."""
        return self.verdict.get(key, default)

    # Defining ``__eq__`` sets ``__hash__`` to None; the reason must
    # stay hashable — the vocabulary is a set.
    __hash__ = str.__hash__


def stop_reason_code(result: Mapping) -> str:
    """The machine-facing spelling of a round's stop reason.

    The orchestrator's stop reason carries the triage's verdict (see
    :class:`TriageStopReason`), and the state machine's vocabulary is a
    closed set of strings. This helper is the seam between the two: it
    always yields a string, so a verdict that reaches the vocabulary
    can never raise on it.

    A *string* reason wins over the code: the auto-loop rewrites the
    reason in a few branches (``pending_repair_tasks``), and that
    rewrite is the more specific statement of what happened.

    Args:
        result: A round's result payload.

    Returns:
        The code, or ``""`` when the payload carries no reason.
    """
    reason = result.get("stop_reason")
    if isinstance(reason, str) and reason:
        return str(reason)
    code = result.get("stop_reason_code")
    if isinstance(code, str) and code:
        return str(code)
    if isinstance(reason, Mapping):
        return str(reason.get("reason") or "")
    return ""


def _read_triage_conclusion(
    conclusion: Any,
) -> Optional[Tuple[bool, str, str, bool]]:
    """The ``(conclusive, failure_class, rationale, available)`` of a verdict.

    The judge answers with a
    :class:`verification.triage_agent.TriageConclusion`; a double that
    answers with a mapping carrying the same fields is read the same
    way. Anything else — ``None``, a string, an object without a
    ``conclusive`` field — is not a verdict at all, and ``None`` says
    so: the caller must not act on it.

    ``available`` is the difference between a triage that malfunctioned
    and a triage that ran without being able to characterise the
    failure — see :func:`_read_triage_availability`.

    Args:
        conclusion: Whatever the judge returned.

    Returns:
        The four fields, or ``None`` when the answer is not a verdict.
    """
    if isinstance(conclusion, Mapping):
        if "conclusive" not in conclusion:
            return None
        return (
            bool(conclusion.get("conclusive")),
            str(conclusion.get("failure_class") or ""),
            str(conclusion.get("rationale") or ""),
            _read_triage_availability(conclusion),
        )
    if not hasattr(conclusion, "conclusive"):
        return None
    return (
        bool(getattr(conclusion, "conclusive")),
        str(getattr(conclusion, "failure_class", "") or ""),
        str(getattr(conclusion, "rationale", "") or ""),
        _read_triage_availability(conclusion),
    )


def _read_triage_availability(conclusion: Any) -> bool:
    """Whether the triage itself delivered an answer at all.

    A verdict that does not say is taken at its word — *available* —
    because that is the shape every conclusion had before the
    distinction existed, and a conclusion nobody could act on is not
    evidence about the failure. Only an explicit ``False`` says the
    triage malfunctioned, and only then does the caller keep the loop
    running instead of stopping on it.

    Args:
        conclusion: Whatever the judge returned.

    Returns:
        ``True`` when the triage delivered an answer, ``False`` when it
        malfunctioned.
    """
    if isinstance(conclusion, Mapping):
        value = conclusion.get("available", True)
    else:
        value = getattr(conclusion, "available", True)
    if value is None:
        return True
    return bool(value)


def _read_triage_replacement(conclusion: Any) -> Optional[Dict[str, Any]]:
    """The proposed replacement criterion of a triage verdict, if any.

    A :class:`verification.triage_agent.TriageConclusion` carries the
    replacement the judge proposed for a broken criterion; a double that
    answers with a mapping carrying the same field is read the same way.
    A verdict without a replacement — or with one that is not a mapping
    — proposes nothing, and ``None`` says so: the caller must not act on
    it.

    Args:
        conclusion: Whatever the judge returned.

    Returns:
        The replacement as a plain dict, or ``None`` when the verdict
        proposes no replacement.
    """
    if isinstance(conclusion, Mapping):
        replacement = conclusion.get("replacement")
    else:
        replacement = getattr(conclusion, "replacement", None)
    if not isinstance(replacement, Mapping):
        return None
    return dict(replacement)


def _undefined_vp_operator_action(vp_ids: Any) -> Optional[str]:
    """What the operator has to do about the points the plan never defined.

    A point the plan never wrote down has no criterion: there is nothing
    to check it against, and no rework of the deliverable can satisfy it.
    The executor must not invent one — so the plan's **owner** has to void
    the point or express its criterion. That is the action this string
    names, and it is what the round hands to whoever reads the verdict.

    The wording is deliberately an action and not a verdict: the judge
    layer did not judge this point, so it must not dress the record up as
    a pass either — it says what it is and who has to act on it.

    Args:
        vp_ids: The points that are in the report but not in the plan.

    Returns:
        The action to take, or ``None`` when there is nothing to void.
    """
    ids = sorted({str(vp_id).strip() for vp_id in vp_ids or () if str(vp_id).strip()})
    if not ids:
        return None
    return (
        f"{', '.join(ids)} 在验证计划里没有定义，"
        "须由计划属主作废或重新表达它的判据"
    )


#: The verdict a gate writes when it could **not** decide — its budget
#: ran out (``verification_ci_runner.STATUS_INCONCLUSIVE`` writes it;
#: the orchestrator reads it).  Spelled here rather than imported so
#: reading a round does not drag the CI runner — and the subprocess
#: machinery behind it — into the orchestrator's import time.
STATUS_INCONCLUSIVE = "INCONCLUSIVE"

#: The verdict a point carries when its outcome could **not be read**.
#:
#: 2026-11-27.  The report layer writes it when a point's result has no
#: status of its own (``verification_agent``'s report builder falls back
#: to it), so the point was never actually looked at: the round has no
#: verdict about that point, and — like ``INCONCLUSIVE`` — no verdict
#: about the deliverable either.  The name itself is the one imported
#: from :mod:`verification_buckets` above.


#: The stop reason a round that judged nothing carries when a point's
#: outcome could not be read (``UNKNOWN``): **the verdict is
#: unavailable**.  It is neither a deferral (the plan's own business)
#: nor an environment block (the environment took a point out) — the
#: gate ran, and its answer could not be parsed.  Reporting that as an
#: environment block sends the operator looking at the environment for a
#: fault that is not there (arch decision point 3: 判定不可用有自己的
#: 停止理由，不伪装成延后或环境阻塞).
STOP_REASON_VERDICT_UNAVAILABLE = "verdict_unavailable"


def _round_judged_nothing(
    report: Mapping, failed_count: int, deviation_count: int = 0,
) -> bool:
    """Did this round judge anything at all?

    A round that could not judge what it set out to judge is **not** a
    failure of the deliverable.  The report says so in four places:

    * the round itself is flagged ``environment_blocked``;
    * a point the environment took out carries the reason code the
      environment owns (``service_data_plane_mismatch`` and friends);
    * a point that was not judged this round is ``DEFERRED``;
    * a gate that ran out of its budget is ``INCONCLUSIVE`` (since
      2026-10-31) — a gate that ran out of time did not prove the
      deliverable defective, it proved the *gate* ran out of time,
      which is a statement about the run, not about the product;
    * a point whose outcome could not be read at all is ``UNKNOWN``
      (since 2026-11-27) — the round never got to look at that point,
      so it has no verdict about it either.

    Before this question existed, such a round fell into the failure
    path: nothing was broken, so there was nothing to repair — but the
    round asked the repair model to rework the deliverable for a defect
    nobody found, and the plan was recorded as a failed verification.

    The question is asked **of the round's own entries**, never of the
    derived verdict: a round with no entry at all (``PASSED`` + an
    empty ``verification_results``) has no verdict to give, and it must
    keep saying so.

    A real failure wins over this one.  ``failed_count`` is checked
    first, so a round that did find a defect keeps its repair path —
    the environment-blocked exit only ever applies to a round with
    nothing to repair.

    2026-12-13 (third review): a **requirement deviation** is a real
    failure, and it wins over this exit too.

    The round that produced it *did* reach a verdict about the
    deliverable — the verdict it reached is "this point does not do what
    the requirement asked".  The predicate used to read the round's
    *statuses* only, so a round whose points were all ``DEFERRED`` (or
    ``INCONCLUSIVE``, or ``UNKNOWN``, or taken out by the environment)
    was declared "judged nothing" **even when the same report carried a
    deviation** — and the deviation was dropped on the floor: the round
    stopped with ``loop_stopped``, no repair task was built, and the
    plan parked with the requirement unmet and nobody told.

    Args:
        report: The round's report.
        failed_count: The round's failure count (already net of the
            points the plan voided).
        deviation_count: The round's **counted** deviation count — the
            deviations about points the plan still asks for (already net
            of the voided points, so the two counts speak about the same
            set of criteria).

    Returns:
        ``True`` when the round judged nothing.
    """
    if failed_count:
        return False
    if deviation_count:
        # The round reached a verdict about the deliverable — a
        # deviation **is** that verdict.  It is not a round that judged
        # nothing, so the repair path is the one that applies.
        return False
    if report.get("environment_blocked") is True:
        return True
    entries = report.get("verification_results")
    if not isinstance(entries, (list, tuple)):
        return False
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        status = str(entry.get("status") or "")
        if status == "DEFERRED":
            return True
        if status == STATUS_INCONCLUSIVE:
            return True
        if status == STATUS_UNKNOWN:
            return True
        if _entry_is_environment_blocked(entry):
            return True
    return False


def _round_has_unknown_verdict(report: Mapping) -> bool:
    """Did this round carry a point whose outcome could not be read?

    2026-11-27.  A point whose status is ``UNKNOWN`` was never looked
    at: the run produced no outcome for it, so the round has no verdict
    about that point -- and none about the deliverable either.  It is
    the same kind of "no verdict" an ``INCONCLUSIVE`` gate produces, and
    it is read the same way: **of the round's own entries**, never of the
    derived verdict, so a round with no entry at all keeps passing.

    Args:
        report: The round's report.

    Returns:
        ``True`` when the round carries an ``UNKNOWN`` point.
    """
    entries = report.get("verification_results")
    if not isinstance(entries, (list, tuple)):
        return False
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("status") or "") == STATUS_UNKNOWN:
            return True
    return False


def _round_needs_operator_decision(report: Mapping) -> bool:
    """Does this round have to be handed to a human?

    An ``INCONCLUSIVE`` point is a gate that could not decide — it ran
    out of budget, so it has no verdict about the deliverable.  Nobody
    but the operator can say what happens next: whether the gate gets a
    bigger budget, the point is dropped, or the plan moves on.  The loop
    therefore stops the round and says so instead of dispatching
    repairs for a defect nobody found.

    A ``DEFERRED`` point is **not** that: deferring is the plan's own
    business (the point waits for a later round), so a deferred round
    keeps asking nobody — the behaviour it has always had.

    Args:
        report: The round's report.

    Returns:
        ``True`` when the round carries an ``INCONCLUSIVE`` point.
    """
    entries = report.get("verification_results")
    if not isinstance(entries, (list, tuple)):
        return False
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("status") or "") == STATUS_INCONCLUSIVE:
            return True
    return False


def _round_unjudged_vp_ids(report: Mapping) -> List[str]:
    """The points of this round that produced **no verdict**.

    2026-11-27.  The two statuses that mean "nobody could read this
    point's outcome": ``UNKNOWN`` (the outcome could not be read at
    all) and ``INCONCLUSIVE`` (the gate ran out of budget).  They are
    the points the operator's answer is about, and they are the points
    the *revise the criterion* answer obsoletes — so they are handed to
    the terminal decision's record as the failed points of the round.

    The ids are read off the entries' own ``id`` (the report's spelling
    of a verification point's id), with ``vp_id`` as the fallback for a
    report that spells it that way.  An entry with no id at all names
    nothing, so it is skipped rather than given a made-up id.

    Args:
        report: The round's report.

    Returns:
        The ids, in the order the report lists them, without repeats.
    """
    entries = report.get("verification_results")
    ids: List[str] = []
    if not isinstance(entries, (list, tuple)):
        return ids
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        status = str(entry.get("status") or "")
        if status not in (STATUS_UNKNOWN, STATUS_INCONCLUSIVE):
            continue
        vp_id = str(entry.get("id") or entry.get("vp_id") or "").strip()
        if vp_id and vp_id not in ids:
            ids.append(vp_id)
    return ids


def _round_budget_exhausted_in(report: Mapping) -> Optional[str]:
    """Which phase ran out of budget, as the round recorded it.

    The CI runner writes the phase into the gate's evidence
    (``budget_exhausted_in``); the round's entries carry that evidence
    on.  The **first** inconclusive entry is the one that answers — a
    round that ran out of budget twice still has one answer to give.

    Args:
        report: The round's report.

    Returns:
        The phase's name, or ``None`` when the round has no inconclusive
        point or the point carried no such evidence.
    """
    entries = report.get("verification_results")
    if not isinstance(entries, (list, tuple)):
        return None
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("status") or "") != STATUS_INCONCLUSIVE:
            continue
        value = _result_evidence(entry).get("budget_exhausted_in")
        return str(value) if value else None
    return None


def _judged_nothing_cycle_result(report: Mapping) -> dict:
    """The exit a round that judged nothing takes.

    **Pure**: it reads the round's report and nothing else, so the exit
    can be reasoned about — and tested — without standing up an
    orchestrator and carrying its instance state around.
    :meth:`VerificationOrchestrator.check_cycle_conditions` returns it
    verbatim, so there is exactly one place where this exit is written
    down.

    Two kinds of round land here, and they do not say the same thing:

    * the environment took points out of the round, or the plan deferred
      them — the round is ``environment_blocked`` and carries no reason
      word; the verdict is the ``status``;
    * a point's outcome could not be read (``UNKNOWN``) — the round
      stops with ``stop_reason = "verdict_unavailable"`` and is **not**
      an environment block.  The gate ran and its answer could not be
      parsed: reporting that as an environment block would send the
      operator looking at the environment for a fault that is not there
      (arch decision point 3).

    Args:
        report: The round's report.

    Returns:
        The round's exit dict.
    """
    verdict_unavailable = _round_has_unknown_verdict(report)
    return {
        "should_continue": False,
        "should_stop": True,
        # The verdict is the ``status``; the reason vocabulary is
        # closed, so this stop carries no new word — unless a point's
        # outcome could not be read, which is a reason of its own.
        "stop_reason": (
            STOP_REASON_VERDICT_UNAVAILABLE if verdict_unavailable else None
        ),
        "repair_tasks": [],
        "waiting_for_user": False,
        "status": "loop_stopped",
        "intent_conflicts": [],
        # 2026-10-31: an inconclusive round is the operator's turn —
        # only a human can say whether the gate gets a bigger budget.
        "needs_operator_decision": _round_needs_operator_decision(report),
        # 2026-11-01: a round whose verdict was unavailable is not an
        # environment block — the environment did not take it out.
        "environment_blocked": not verdict_unavailable,
        # 2026-10-31: which phase ran out of budget — the evidence the
        # operator needs to decide what happens next.
        "budget_exhausted_in": _round_budget_exhausted_in(report),
    }


def _all_failed_are_exhausted_infra(
    report: Any, deviation_count: int = 0,
) -> bool:
    """Did the environment swallow **every** failure of this round?

    The infra terminal (2026-11-03) says a point was **never asked**:
    its environment kept breaking until the cross-round retry budget
    ran out, so the product was never judged.  Such a point carries no
    verdict about the deliverable, and a round whose failures are all
    of that kind has no verdict to give either.

    Two conditions, and **both** of them:

      * at least one entry carries the terminal
        (:func:`verification_agent._entry_is_infrastructure_unresolved`
        reads it off the marker, the terminal and the reason code), and
      * no entry is a ``FAILED`` failure without the terminal — a real
        defect is somebody's to fix, and it wins over this exit.

    The second condition is what keeps the predicate from being
    vacuously true: an all-``PASSED`` round and an empty round have no
    failure at all, and a round that judged nothing must keep saying
    so.  ``all()`` over an empty sequence would say "no real failure"
    for every round in the world, including the ones that never failed
    because they never ran.

    A report that is not a mapping, or that carries no
    ``verification_results``, is read as "no infra terminal" — the exit
    is the rare thing, and the rare thing has to be *proved*.

    2026-12-13 (third review): a **requirement deviation** is a real
    defect as well, so it wins over this exit the same way a ``FAILED``
    verdict does.  The predicate read the round's entries only, so a
    round whose deviations were its only failures was swallowed by the
    infra exit: the chain stopped with ``infrastructure_unresolved``
    and the deviation was never repaired.

    Args:
        report: The round's report.
        deviation_count: The round's **counted** deviation count — the
            deviations about points the plan still asks for.

    Returns:
        ``True`` when the round's failures are all exhausted infra
        terminals.
    """
    if not isinstance(report, Mapping):
        return False
    entries = report.get("verification_results")
    if not isinstance(entries, (list, tuple)):
        return False
    has_infra_terminal = False
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        if _entry_is_infrastructure_unresolved(entry):
            has_infra_terminal = True
            continue
        if str(entry.get("status") or "") == "FAILED":
            # A real defect: the chain has something to work on, so it
            # keeps its repair path.
            return False
    if deviation_count:
        # 2026-12-13 (third review): a **requirement deviation** is a
        # real defect too, and the predicate used to look at the round's
        # FAILED entries only.
        #
        # So a round that carried a deviation *and* an exhausted infra
        # terminal was declared "all failures are infra" — the
        # deviation was swallowed by the infra exit, the chain stopped
        # with ``infrastructure_unresolved``, and the requirement was
        # never met.  The environment ate some points; it did not
        # exonerate the ones it did not eat.
        return False
    return has_infra_terminal


def _infrastructure_unresolved_cycle_result(report: Mapping) -> dict:
    """The exit a round whose infra never resolved takes.

    **Pure**: it reads the round's report and nothing else, so the exit
    can be reasoned about — and tested — without standing up an
    orchestrator and carrying its instance state around.
    :meth:`VerificationOrchestrator.check_cycle_conditions` returns it
    verbatim, so there is exactly one place where this exit is written
    down.

    The shape is the sibling exit's
    (:func:`_judged_nothing_cycle_result`): both are rounds that judged
    nothing, and both stop the chain with the verdict in the ``status``
    and no new word in the closed reason vocabulary.

    The two are **mutually exclusive**.  ``environment_blocked`` says
    one outage took the round out; ``infrastructure_unresolved`` says
    the environment kept breaking until the retry budget ran out.  A
    consumer that reads one of them must never read both, so this exit
    says ``environment_blocked: False`` and the sibling does not mention
    the infra terminal at all.

    Args:
        report: The round's report.

    Returns:
        The round's exit dict.
    """
    if not isinstance(report, Mapping):
        report = {}
    return {
        "should_continue": False,
        "should_stop": True,
        # The verdict is the ``status``; the reason vocabulary is
        # closed, so this stop carries no new word.
        "stop_reason": None,
        "repair_tasks": [],
        "waiting_for_user": False,
        "status": "loop_stopped",
        "intent_conflicts": [],
        # 2026-10-31: an inconclusive round is the operator's turn —
        # only a human can say whether the gate gets a bigger budget.
        "needs_operator_decision": _round_needs_operator_decision(report),
        # 2026-11-03: NOT environment-blocked.  The round was not taken
        # out by one outage — the environment kept breaking until the
        # infra budget ran out.  The two flags are mutually exclusive.
        "environment_blocked": False,
        # 2026-10-31: which phase ran out of budget — the evidence the
        # operator needs to decide what happens next.
        "budget_exhausted_in": _round_budget_exhausted_in(report),
        # 2026-11-03: the round's own verdict — the environment never
        # let it judge the deliverable, so there is nothing to repair
        # and the chain does not iterate.
        "infrastructure_unresolved": True,
    }


def _state_db_path_for_orchestrator() -> Path:
    """Resolve the backend state-machine SQLite path.

    Kept as a named function rather than inlined because ``server.py``
    must not be imported here (circular dep: server → this module).
    :func:`config_paths.resolve_state_db_path` has no such constraint —
    it imports only the standard library — so this now delegates to it
    instead of re-deriving the path locally, which is what every other
    caller does too.

    **Why delegation, and not the previous local derivation.** This
    function used to resolve its default from its own ``__file__``, and
    for a while used ``.parent.parent``: that reached
    ``<repo>/backend/state.db`` — a stale 40 KB database from
    2026-08-27 with no ``plan_tasks`` table. Every ``add_task`` call
    therefore wrote to a DB no other process reads, silently losing the
    RP-* repair rows that the executor's Phase 2 reconcile needs. A
    third ``.parent`` made it correct *on that day*; delegating makes it
    correct on the next move as well, and that is the property worth
    having.
    """
    return resolve_state_db_path()


def _accepts_plan_intent(generator: Any) -> bool:
    """Whether ``generator.generate_repair_contents`` takes ``plan_intent``.

    The orchestrator hands the plan's own constraints to the repair
    generator so the model can *avoid* the conflict instead of being
    caught by it (2026-10-23). That is a courtesy to the model, not a
    precondition for the round: a collaborator whose signature predates
    the parameter still has to be callable, because a round that dies on
    a keyword argument produces no repair tasks at all — which the
    auto-loop reads as "nothing to repair", the exact failure this
    codebase has fought hardest against.

    A callable whose signature cannot be read is assumed to accept the
    parameter: the modern generator is the common case, and silently
    withholding the constraints would weaken the prompt for everybody.
    The deterministic intent gate downstream (``apply_intent_gate``) is
    what actually holds the line, so a generator that never saw the
    constraints loses the courtesy, not the protection.
    """
    try:
        parameters = inspect.signature(
            generator.generate_repair_contents
        ).parameters
    except (AttributeError, TypeError, ValueError):
        return True
    if "plan_intent" in parameters:
        return True
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in parameters.values()
    )


def _accepts_unclaimed_files(generator: Any) -> bool:
    """Whether ``generator.generate_repair_contents`` takes ``unclaimed_files``.

    Same courtesy as :func:`_accepts_plan_intent`: the unclaimed list is
    a courtesy to the model, not a precondition for the round. A
    collaborator whose signature predates the parameter still has to be
    callable — a round that dies on a keyword argument produces no
    repair tasks at all, which the auto-loop reads as "nothing to
    repair", the exact failure this codebase has fought hardest against.

    A callable whose signature cannot be read is assumed to accept the
    parameter: the modern generator is the common case, and silently
    withholding the list would weaken the prompt for everybody.
    """
    try:
        parameters = inspect.signature(
            generator.generate_repair_contents
        ).parameters
    except (AttributeError, TypeError, ValueError):
        return True
    if "unclaimed_files" in parameters:
        return True
    return any(
        param.kind is inspect.Parameter.VAR_KEYWORD
        for param in parameters.values()
    )


def _round_failed_run_output(
    round_evidence: Mapping[str, Mapping[str, Any]],
) -> str:
    """The round's own failing output, as one text.

    The failed verification points' ``actual_result`` / ``evidence`` is
    where the round's output survives (2026-10-29): the path-based
    failed-VP records carry summaries instead, on purpose, to keep the
    prompt bounded. Joining them here gives the ownership table the
    same text the repair prompt reads, so "the file that failed" means
    the same file on both sides.

    Returns ``""`` when the round named no failing output — the caller
    reads that as "there is nothing to own", not as a failure.
    """
    chunks: List[str] = []
    for entry in (round_evidence or {}).values():
        if not isinstance(entry, Mapping):
            continue
        text = "\n".join(
            str(entry.get(key) or "")
            for key in ("actual_result", "evidence")
            if entry.get(key)
        )
        if text.strip():
            chunks.append(text)
    return "\n".join(chunks)


def _plan_task_list(plan_dir: Path) -> List[Dict[str, Any]]:
    """The plan's task list, read from ``tasks.json``.

    Accepts both the ``{"tasks": [...]}`` envelope and a bare list,
    matching how the rest of the codebase reads this file.

    Returns ``[]`` when the file is missing or unreadable: a plan whose
    task list cannot be read declares no file, so every failing file is
    unclaimed — the honest reading, and the one the boundary condition
    asks for. A malformed ``tasks.json`` is the executor's problem to
    report, not a reason to abort the repair round.
    """
    path = Path(plan_dir) / "tasks.json"
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return []
    if isinstance(payload, dict):
        payload = payload.get("tasks")
    if not isinstance(payload, list):
        return []
    return [entry for entry in payload if isinstance(entry, dict)]


def _failing_case_lines(plan_dir: Optional[Path], vp_id: str) -> List[str]:
    """The failing node ids of one VP, as pytest-summary lines.

    2026-10-30 — the whole-repository gate writes the node ids of the
    cases that failed into
    ``plans/<plan_id>/vp_artifacts/<vp_id>/ci_output.json`` (the
    ``junit_failures`` list), but nothing read that file: the ids the
    repair prompt needs were on nobody's path. This turns them back into
    the shape the rest of the codebase already understands — pytest's
    short summary — so the ids reach
    :func:`test_command_quality.failing_case_ids` and the criterion can
    be narrowed to the cases that actually failed.

    The node id is copied **verbatim**: downstream narrows the repair
    command by matching it, so a rewritten id would silently narrow to
    nothing.

    Best-effort by contract: a missing artifact, an unreadable file, a
    malformed JSON, a payload without ``junit_failures`` — all of them
    yield no lines and change nothing. An artifact is an audit trail,
    never a precondition of a round.
    """
    if plan_dir is None:
        return []
    artifact = Path(plan_dir) / "vp_artifacts" / str(vp_id) / "ci_output.json"
    try:
        payload = json.loads(artifact.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a missing/broken artifact is not a verdict
        return []
    if not isinstance(payload, dict):
        return []
    failures = payload.get("junit_failures")
    if not isinstance(failures, list):
        return []
    lines: List[str] = []
    for item in failures:
        if not isinstance(item, dict):
            continue
        node_id = item.get("node_id")
        if not node_id:
            continue
        kind = str(item.get("kind") or "")
        marker = "ERROR" if kind == "error" else "FAILED"
        first_line = str(item.get("first_line") or kind or "")
        lines.append(f"{marker} {node_id} - {first_line}")
    return lines


def _attach_round_run_output(
    candidates: List[Dict[str, Any]],
    round_evidence: Mapping[str, Mapping[str, Any]],
    plan_dir: Optional[Path] = None,
) -> int:
    """Attach the round's own run output to the failed-VP records.

    Returns how many records got one.

    2026-10-29 — a repair task's criterion has to select the cases that
    failed, and the ids of those cases are only in the run output. The
    path-based failed-VP records deliberately carry summaries and
    pointers instead of the output (that is what keeps the prompt
    bounded), so the output is attached here — where the round's report
    still has it — and the generator reads the ids out of it. Without
    this the narrowing has nothing to narrow towards and every round
    keeps the wide command.

    It goes under ``run_output`` and not under ``actual_result`` /
    ``evidence``: those two are read by the file-derivation rule, and
    handing that rule the whole output would change which files a repair
    task is allowed to touch — a different change, with a different
    reason.

    2026-10-30 — for a ``full_ci`` VP the two fields above are
    summaries, and a summary names no case: the ids are in the gate's
    own artifact (``vp_artifacts/<vp_id>/ci_output.json``). When
    ``plan_dir`` is given, those ids are appended to the attached
    output as pytest-summary lines, so the ids that are already on disk
    reach the generator without changing how the round runs. Without
    ``plan_dir`` — or without the artifact — the attached output is
    byte-for-byte what it was before.
    """
    attached = 0
    for candidate in candidates or []:
        if not isinstance(candidate, dict):
            continue
        entry = round_evidence.get(str(candidate.get("id") or ""))
        if not isinstance(entry, Mapping):
            continue
        text = "\n".join(
            str(entry.get(key) or "")
            for key in ("actual_result", "evidence")
            if entry.get(key)
        )
        vp_id = str(candidate.get("id") or "")
        case_lines = _failing_case_lines(plan_dir, vp_id)
        if case_lines:
            sections = []
            if text.strip():
                sections.append(text)
            sections.append(
                f"--- failing cases (from vp_artifacts/{vp_id}/ci_output.json) ---"
            )
            sections.extend(case_lines)
            text = "\n".join(sections)
        if not text.strip():
            continue
        candidate["run_output"] = text
        attached += 1
    return attached


#: The gate's schema ids: ``schema:<code>:<subject>``.  The framework
#: mints them, and the subject of the path rules is a repo-relative
#: path.
_SCHEMA_CASE_ID_RE = re.compile(r"^schema:(?P<code>[^:]+):(?P<subject>.+)$")


def _canonical_case_id(case_id: Any) -> str:
    """One failing case's id, spelled the way the defect is.

    A pytest node id is left exactly as it is: it is an identifier, and
    two node ids differing in one letter are two different tests.

    The gate's schema ids are a different kind of thing — the framework
    mints them, and their subject is a **path**.  A path arrives with
    whatever spelling the command line gave it: ``backend/.venv`` and
    ``backend/.venv)`` (the ``)`` closes the grouping the entry opened)
    name the same file.  The identity of a failure must not depend on
    that: the same defect written two ways would fingerprint two ways,
    and the loop would read the second one as "the root cause evolved" —
    the exact false signal this chain exists to kill (2026-11-05, VP-015:
    three rounds, one defect, two identities).

    The rule is read from the ids wherever they come from — the report
    entry's own set, or the artifact an older runner wrote — because the
    spelling is a property of the **producer**, not of the defect.
    """
    text = str(case_id or "").strip()
    match = _SCHEMA_CASE_ID_RE.match(text)
    if not match:
        return text
    subject = match.group("subject").strip()
    if not subject:
        return text
    return "schema:{0}:{1}".format(
        match.group("code"), canonical_repo_path(subject),
    )


def _parse_utc_timestamp(text: Any) -> Optional[datetime]:
    """Parse an ISO-8601 stamp into an **aware UTC** datetime.

    2026-11-06（轮次实例起点）：要比较两个时刻，前提是**两边都是同一个
    时区下的 aware datetime**。直接比字符串会在两种 UTC 写法之间给出
    错误的答案 —— ``"2026-11-06T18:00:00Z" > "2026-11-06T17:00:00+00:00"``
    （字典序），可这两串写的是**不同时刻**（差一个小时），而反过来
    ``"2026-11-06T18:00:00+00:00" < "2026-11-06T17:30:00Z"`` 又是假的那边。

    两种写法都收：``...Z`` 与 ``...+00:00``（Python 3.11 以前的
    ``fromisoformat`` 不认 ``Z``，所以先把它换成 ``+00:00``）。没有时区的
    串按 UTC 算 —— 这份代码库里的时刻串都是 UTC。

    解析不了 → ``None``：调用方据此**保持原来的保守行为**，而不是猜一个
    时刻。猜出来的时刻会让一次比对悄悄变成另一种比对。
    """
    moment: Optional[datetime] = None
    if isinstance(text, datetime):
        moment = text
    elif isinstance(text, str):
        raw = text.strip()
        if not raw:
            return None
        if raw.endswith("Z") or raw.endswith("z"):
            raw = raw[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


class VerificationOrchestrator:
    """Manages the verification loop and state transitions."""

    #: This class's own copy of :data:`_VP_ID_FROM_POINT`.
    #:
    #: The module-level sentinel is what
    #: :meth:`_ask_a_human_about` binds its ``vp_id`` argument to, but
    #: the module can be reloaded — the test suite does exactly that —
    #: and a reload rebinds the module global while a class imported
    #: before it keeps the older sentinel as its default.  Comparing
    #: against the class's own copy keeps the two in step: the default
    #: and the thing it is compared with are always the same object,
    #: whoever imported the class and whenever.
    _VP_ID_FROM_POINT = _VP_ID_FROM_POINT

    #: 2026-11-27: the default of the terminal auto-answer streak.
    #:
    #: The instance attribute is set in :meth:`__init__` from the
    #: loop-tracking payload.  This class-level default is what an
    #: orchestrator that was hand-assembled without ``__init__`` (the
    #: test doubles that build one attribute by attribute) reads: the
    #: count of a plan the clock was never asked about is zero.
    _terminal_auto_streak: int = 0

    def __init__(
        self,
        plan_dir: Path,
        project_dir: Path,
        coding_tool: Optional[CodingTool] = None,
        verif_repo: Optional[Any] = None,
        triage_judge: Optional[Any] = None,
        terminal_judge: Optional[Any] = None,
    ):
        self.plan_dir = Path(plan_dir)
        self.project_dir = Path(project_dir)
        self.plan_state = PlanState(self.plan_dir)
        # 2026-10-29 — the tool names the tree under verification.  A
        # tool built without a working root runs its child in the
        # backend server's working directory, which is a different
        # checkout.
        self.coding_tool = coding_tool or ClaudeCodingTool(cwd=self.project_dir, scene="verification")
        # No ``max_parallel``. The round has no width to pass: the
        # provider slot pool decides how many verification points run at
        # once, per dispatch, so every orchestrator — including the fresh
        # one the post-repair callback builds in ``verification_loop`` —
        # runs the same way by construction rather than by remembering
        # what to pass.
        self.verification_agent = VerificationAgent(
            self.plan_dir, self.project_dir, self.coding_tool,
            verif_repo=verif_repo,
        )
        self.repair_generator = RepairTaskGenerator(
            self.coding_tool, self.plan_dir, self.project_dir
        )
        # 2026-09-14: kept so the VP-split path can persist each parent's
        # SPLIT verdict into ``plan_verification.verdicts`` (the row a
        # resumed round reads to skip the superseded parent).
        self.verif_repo = verif_repo
        self._current_vp_splits: List[Dict[str, Any]] = []
        # 2026-10-22 (v2): the same-cause state is per
        # ``(verification point, failure class)`` pair, not per failed
        # point. ``_previous_failed_keys`` holds the pairs that failed in
        # the last recorded round; ``_same_failure_counts`` holds how
        # many rounds each failure has repeated (one on the round it
        # first failed) — failures that do not count (``infra``,
        # ``out_of_scope``) are absent from it. The two legacy
        # attributes (``_previous_failed_ids`` /
        # ``_consecutive_same_failure_rounds``) are views over these two
        # — see the properties below.
        self._previous_failed_keys: set = set()
        self._same_failure_counts: Dict[str, int] = {}
        self._last_round: int = 0
        # 2026-09-12: terminating the chain after 1
        # same-failure repeat (old behaviour) is too violent — but
        # giving the agent unlimited retries without feedback lets it
        # repeat the same failing approach. The right design:
        #
        # 1. Don't terminate on the first repeat. Bump counter and
        #    keep generating repair_tasks so the executor gets
        #    another shot.
        # 2. Inject previous-round failure evidence into the
        #    repair-task-generation prompt so the LLM agent sees
        #    "上次方案完全无效" and is steered away from repeating
        #    it. We accumulate feedback per-VP across rounds (full
        #    history, not just last round) so the agent can see
        #    what each previous attempt observed.
        # 3. Hard cap ``_MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS`` as
        #    a safety net — enough chances for feedback to land, but
        #    not so many that a truly broken VP burns tokens forever.
        #
        # 2026-09-19（**推翻** 2026-09-12 的"第一次重复不终止"）：两轮失败
        # 集合相同就停。
        #
        # 2026-09-12 当时的理由是"第一次重复就终止太暴力，真 bug 一轮修不
        # 完"；2026-09-19 实测推翻了它：某一轮的 round 2 与 round 3 的失败
        # 集合完全相同仍继续跑，白白多烧一整轮，而且真正的上限在服务端
        # auto-loop（`for round_num in range(start_round, max_rounds+1)`），
        # 所以阈值 3 在 `max_rounds=3` 下**数学上不可达**——这条停止条件从来
        # 没生效过，每次都以 `max_rounds_reached` 收场。
        #
        # 2026-10-22 (v2): 比较粒度从"失败点集合"变成
        # `(vp_id, failure_class)`，计数也从"整集合"变成"逐 key"。文件里的
        # `same_failure_counts[key]` 是**该失败已经连续重复了几轮**（首次
        # 失败那轮记 1）。
        #
        # 2026-10-22 (triage): 阈值从 1 改成 2，而且**达到阈值不再直接终止**
        # ——先做一次语义分诊（`VPTriageJudge.judge()`，一次无工具的 LLM
        # 调用），由分诊结论决定"终止"还是"分流"：
        #
        # * `criterion_defect`（判据本身坏了）→ 终止：再怎么返工也满足不
        #   了这条判据，只能由人改判据；
        # * `deliverable_defect`（产物真的错了）→ 分流：继续修，并且给这个
        #   失败重新发一轮预算；
        # * 分诊给不出可核验的结论 → 终止，但终止原因是**结构化**的（点名
        #   哪个点、哪一类失败、分诊自己说了什么）；
        # * 分诊本身炸了 → 既不终止也不作废计数：坏的分诊不是关于失败的证据。
        #
        # 计数的单位：阈值 3 = **同一个 `(点, 失败类别)` 连续失败三轮**就
        # 触发分诊（首次失败那轮记 1，第二轮记 2，第三轮记 3）。这是"轮数"，
        # 不是"重复次数"——后者见 `_consecutive_same_failure_rounds` 的
        # docstring，两者相差一轮。
        #
        # 2026-11-06（删掉根因链之后）：阈值 2 → 3，也就是**最多两轮修复**。
        # 根因链整条删掉以后，回路只剩"VP 失败 → 生成修复任务 → 执行 →
        # 再验证"这一条普通修复回路，而普通回路需要一个绝对上限：分诊对
        # deliverable defect 会**清零计数**（见 `classify_cycle`），没有绝对
        # 上限就会无限重修下去。
        #
        # 阈值 3 的实际账：第 1 次同因失败记 1（生成第一批修复任务），第 2 次
        # 记 2（第二批修复任务），第 3 次记 3 命中阈值 → 分诊 → 停下并问人。
        # 所以**恰好两批**修复任务，第三批不再生成。
        self._MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS = 3
        # ``vp_id -> list of {round, actual_result, evidence}`` —
        # one entry per round where the VP failed. The list grows
        # monotonically and is cleared only when the VP passes.
        # 2026-09-14: the per-VP failure history
        # used to live ONLY in this instance's memory, but the
        # repair→execute→re-verify chain builds a FRESH orchestrator every
        # round (server.py ``_on_repair_complete``), so
        # ``previous_failure_feedback`` was always empty in production and
        # the "上次修复尝试未生效" steering never reached the repair
        # prompt. It is now loaded from
        # ``plans/{id}/verification_failure_history.json`` (see
        # ``verification.failure_history``), with a one-time seed from
        # state.db's accumulated verdicts so plans already mid-flight get
        # feedback without waiting a round.
        self._failure_history: Dict[str, List[Dict[str, Any]]] = (
            self._load_failure_history()
        )
        self._failure_history_seeded = False
        # 2026-12-13 (third review) — the verification plan is read
        # **once per plan state**, not once per question.
        #
        # The plan file was re-read on every call to
        # ``_verification_point_definitions``: the triage asks for the
        # definitions once per verification point, the failure-set
        # builders ask again, and the deviation export asks once more —
        # so a plan with eighty points was parsed dozens of times per
        # round, on a file that can be a megabyte.
        #
        # The cache is keyed on the plan file's own identity (its size and
        # its modification time in nanoseconds), so a plan that **changes**
        # is read again: the cache never serves a stale plan, it only
        # stops the same plan from being parsed again and again.
        self._plan_definitions_cache: Dict[str, Dict[str, Any]] = {}
        self._plan_definitions_cache_key: Any = _PLAN_CACHE_UNSET
        # 2026-09-19: the same-failure tracking used to live ONLY in this
        # instance's memory — precisely the hole the paragraph above
        # describes for the failure history, and it was never closed for
        # it. Because ``_on_repair_complete`` builds a FRESH orchestrator
        # for every post-repair round, the tracking reset to ``None`` /
        # ``0`` at the start of each round — the same-failure branch
        # could never fire at all: consecutive rounds fail the identical
        # VP set and the loop still ends with ``max_rounds_reached``.
        # Persisted next to the failure history so the stop decision
        # survives the rebuild.
        # 2026-10-22 (v2): the persisted state is per
        # ``(verification point, failure class)`` pair, so a point that
        # changed its failure class is not counted as the same cause.
        #
        # 2026-10-27: the payload is read **once** and handed to both
        # parsers — the counts and the fingerprints come from the same
        # read, so a round can never see the count of one write and the
        # fingerprint of another. A payload without the fingerprint key
        # is a legacy payload: it loads, and the fingerprints are simply
        # unknown.
        tracking_payload = self._read_loop_tracking_payload()
        (
            self._previous_failed_keys,
            self._same_failure_counts,
            self._last_round,
        ) = self._parse_loop_tracking(tracking_payload)
        # ``{vp_id: [fp_prev, fp_curr]}`` — the fingerprint of each
        # point's failure in the last two rounds. The pair is what tells
        # "the same failure again" (the count) apart from "a different
        # failure under the same name" (the count plus a changed
        # fingerprint).
        self._failure_fingerprints: Dict[str, List[Optional[str]]] = (
            _parse_failure_fingerprints(
                tracking_payload.get("failure_fingerprints")
            )
        )
        # ``{vp_id: [rule_prev, rule_curr]}`` — the rule each
        # fingerprint was computed under. Two fingerprints may only be
        # compared when the same rule produced them; without the rule,
        # a change of the measuring instrument reads as a change of the
        # defect, and the loop re-opens a root-cause task for a failure
        # nobody touched.
        self._failure_fingerprint_rules: Dict[str, List[Optional[str]]] = (
            _parse_failure_fingerprint_rules(
                tracking_payload.get("failure_fingerprint_rules")
            )
        )
        # 2026-11-09: ``{vp_id: n}`` — how many rounds in a row the SAME
        # fingerprint has repeated. The pair above can only say "the
        # root cause did not move between the last two rounds"; a
        # repair-retry ceiling needs the whole streak ("the same root
        # cause survived two rounds of repair"), and the streak has to
        # survive the fresh orchestrator every round builds — so it is
        # read from the same payload, in the same read, as everything
        # else. A payload without the key is a legacy payload: it
        # loads, and the streaks are simply unknown.
        self._same_fingerprint_runs: Dict[str, int] = (
            _parse_same_fingerprint_runs(
                tracking_payload.get("same_fingerprint_runs")
            )
        )
        # 2026-11-27: ``n`` — how many rounds in a row the chain could
        # not be judged at all (a point's outcome could not be read, or
        # a gate ran out of budget).  The streak has to survive the fresh
        # orchestrator every round builds — so it is read from the same
        # payload, in the same read, as everything else.  A payload
        # without the key is a legacy payload: it loads, and the streak
        # is simply zero.
        self._unjudged_streak: int = _parse_unjudged_streak(
            tracking_payload.get("unjudged_streak")
        )
        # 2026-11-27: ``terminal_auto_streak`` — how many times the clock
        # has been asked what happens to a plan that ended in the
        # terminal branch.  Same shape as the unjudged streak above, and
        # for the same reason: the count has to survive the fresh
        # orchestrator every round builds, and a reset (the *rerun this
        # round* answer) has to leave it alone — the count is a **safety
        # count**, not a verdict that a reset invalidates.
        #
        # It exists because the terminal question had no cap of its own:
        # a decision that fell back to its default answer did not stop
        # the plan from being asked again on the next round, so the
        # clock could answer for the plan for ever.  From the third
        # question on, only a person may answer it.
        self._terminal_auto_streak: int = _parse_unjudged_streak(
            tracking_payload.get("terminal_auto_streak")
        )
        self._current_repair_tasks: List[Dict] = []
        self._waiting_for_user = False
        # 2026-10-22 (triage): the semantic judge that names the nature of
        # a failure the loop is stuck on. Injected in tests; built on first
        # use in production (the judge is only needed once the same-cause
        # threshold is reached, so building it lazily keeps the common
        # path free of it).
        self._triage_judge = triage_judge
        # 2026-11-05: the judge that reads the terminal round's failure
        # scene and says what it means. Same shape as the triage judge:
        # injected in tests, built on first use in production — the
        # terminal round is rare, and the analysis costs one model call,
        # so the common path must not pay for it.
        self._terminal_judge = terminal_judge
        # 2026-11-05: the terminal round's analysis session and the
        # analysis itself — the two things the decision's sidecar file
        # carries (see ``_record_terminal_decision_session``).  Both
        # start empty: a round that has not analysed anything has no
        # session and no analysis, and saying so is better than
        # inheriting one.
        self._terminal_last_session_id: Optional[str] = None
        self._terminal_last_analysis: Optional[Dict[str, Any]] = None
        # 2026-11-08: why the terminal round has no analysis — the
        # reason the judge gives, carried over from it (see
        # :meth:`_terminal_analysis`).  A round that has not analysed
        # anything has no analysis either, so it starts by saying so.
        #
        # The import is local for the same reason the judge's is: the
        # analysis module is a module of its own and the orchestrator is
        # the one that reaches for it, so keeping the import inside the
        # method leaves the two modules unable to drift into an import
        # cycle.
        from verification.terminal_analysis import ANALYSIS_ERROR_EMPTY

        self._terminal_last_analysis_error: str = ANALYSIS_ERROR_EMPTY

    #: Loop-progress tracking that must outlive a single orchestrator (see
    #: the 2026-09-19 note in ``__init__``).
    _LOOP_TRACKING_FILENAME = "verification_loop_tracking.json"

    def _loop_tracking_path(self) -> Path:
        return Path(self.plan_dir) / self._LOOP_TRACKING_FILENAME

    # ------------------------------------------------------------------
    # The legacy views of the v2 state
    # ------------------------------------------------------------------
    @property
    def _previous_failed_ids(self) -> Optional[set]:
        """The points that failed in the last recorded round, ids only.

        A view over the v2 keys, for the callers that only care about
        *which* points failed (the failure-history prune, the audit
        surface). ``None`` means "no round with failures has been
        recorded" — the shape the pre-v2 code used.
        """
        if not self._previous_failed_keys:
            return None
        return {vp_id for vp_id, _ in self._previous_failed_keys}

    @_previous_failed_ids.setter
    def _previous_failed_ids(self, value) -> None:
        if value is None:
            self._previous_failed_keys = set()
            return
        # The ids carry no class. An empty class records exactly that —
        # "the class was not recorded" — and never matches a real class,
        # so a legacy assignment cannot be mistaken for a classified
        # failure.
        self._previous_failed_keys = {(str(vp_id), "") for vp_id in value}

    @property
    def _consecutive_same_failure_rounds(self) -> int:
        """How many consecutive rounds the most-repeated failure repeated.

        The v2 count is the number of rounds a failure has repeated (one
        on the round it first failed); this view reports the *repeats* —
        the rounds after the first — because that is what the pre-v2
        counter counted and what the loop-control threshold is still
        expressed in. The two differ by one round, so the stop point
        of the loop is unchanged by the v2 upgrade.

        Only the failures of the last recorded round are considered:
        a count left over from an earlier round describes a failure
        that is not being made again.
        """
        repeats = 0
        for key in self._previous_failed_keys:
            count = self._same_failure_counts.get(_decision_key_str(key), 0)
            repeats = max(repeats, count - 1)
        return max(0, repeats)

    @_consecutive_same_failure_rounds.setter
    def _consecutive_same_failure_rounds(self, value) -> None:
        count = (
            value
            if isinstance(value, int) and not isinstance(value, bool)
            else 0
        )
        count = max(0, count)
        if count == 0:
            self._same_failure_counts = {}
            return
        # The aggregate is spread over the keys of the last recorded
        # round — the only failures it can be about. The count is the
        # number of rounds the failure repeated, which is one more than
        # the repeats this attribute reports.
        self._same_failure_counts = {
            _decision_key_str(key): count + 1
            for key in self._previous_failed_keys
        }

    @property
    def _failure_fingerprints(self) -> Dict[str, List[Optional[str]]]:
        """The fingerprint pairs of the last two rounds, per point.

        Stored in the instance dictionary and read through this
        property, so an orchestrator built **without** ``__init__``
        reads an empty map instead of raising ``AttributeError``. The
        stub helpers in the test suite build their orchestrator that
        way (they set the attributes they need by hand), and a round
        must not die on a missing bookkeeping attribute — a missing
        fingerprint map means "no fingerprints known", which is exactly
        what a legacy payload says too.

        The map is **replaced**, never mutated in place: the round
        writes a fresh pair map every time it records a round.
        """
        fingerprints = self.__dict__.get("_failure_fingerprints")
        if fingerprints is None:
            fingerprints = {}
            self.__dict__["_failure_fingerprints"] = fingerprints
        return fingerprints

    @_failure_fingerprints.setter
    def _failure_fingerprints(self, value: Any) -> None:
        self.__dict__["_failure_fingerprints"] = dict(value or {})

    @property
    def _failure_fingerprint_rules(self) -> Dict[str, List[Optional[str]]]:
        """The rules the fingerprint pairs were computed under, per point.

        Stored in the instance dictionary and read through this
        property, for the same reason as :attr:`_failure_fingerprints`:
        an orchestrator built **without** ``__init__`` reads an empty
        map instead of raising ``AttributeError``. A round must not die
        on a missing bookkeeping attribute — missing rules mean "we do
        not know which rule produced that fingerprint", which is
        exactly what a legacy payload says too.

        The map is **replaced**, never mutated in place: the round
        writes a fresh pair map every time it records a round.
        """
        rules = self.__dict__.get("_failure_fingerprint_rules")
        if rules is None:
            rules = {}
            self.__dict__["_failure_fingerprint_rules"] = rules
        return rules

    @_failure_fingerprint_rules.setter
    def _failure_fingerprint_rules(self, value: Any) -> None:
        self.__dict__["_failure_fingerprint_rules"] = dict(value or {})

    @property
    def _same_fingerprint_runs(self) -> Dict[str, int]:
        """The consecutive same-fingerprint streak of each point.

        Stored in the instance dictionary and read through this
        property, for the same reason as :attr:`_failure_fingerprints`:
        an orchestrator built **without** ``__init__`` reads an empty
        map instead of raising ``AttributeError``. A round must not die
        on a missing bookkeeping attribute — a missing streak means "we
        do not know how long this has repeated", which is exactly what
        a legacy payload says too.

        The map is **replaced**, never mutated in place: the round
        writes a fresh map every time it records a round.
        """
        runs = self.__dict__.get("_same_fingerprint_runs")
        if runs is None:
            runs = {}
            self.__dict__["_same_fingerprint_runs"] = runs
        return runs

    @_same_fingerprint_runs.setter
    def _same_fingerprint_runs(self, value: Any) -> None:
        self.__dict__["_same_fingerprint_runs"] = dict(value or {})

    def _read_loop_tracking_payload(self) -> Dict[str, Any]:
        """The tracking file's raw payload — ``{}`` when it is not there.

        One read, one payload: the counts and the fingerprints live in
        the same file and are read together, so a round cannot see the
        count of one write and the fingerprint of another.
        """
        try:
            with self._loop_tracking_path().open("r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}

    def _load_loop_tracking(self) -> Tuple[set, Dict[str, int], int]:
        """Return ``(failed_keys, same_failure_counts, last_round)``.

        v2 (2026-10-22): the tracking file counts failures per
        ``(verification point, failure class)`` pair, so a point that
        keeps failing for a *different* reason is a different failure
        and no longer counts as the same cause. The file shapes:

        * v2 — ``{"version": 2, "previous_failed_keys": [...],
          "same_failure_counts": {...}, "last_round": N}``
        * v1 — ``{"previous_failed_ids": [...],
          "consecutive_same_failure_rounds": N}``

        ``same_failure_counts`` holds, per decision key, the number of
        rounds that failure has repeated — one on the round it first
        failed. Failures that do not count (``infra``,
        ``out_of_scope``) have no entry at all.

        2026-10-27: the same payload also carries
        ``failure_fingerprints`` — ``{vp_id: [fp_prev, fp_curr]}`` — the
        fingerprint of each point's failure in the last two rounds. It
        is read by :meth:`_parse_failure_fingerprints`, from the same
        read, and it is **optional**: a payload without it is a legacy
        payload and reads as "no fingerprints known", never as an error.

        A v1 file is read as an empty state. It names the points that
        failed but not *why*, and inventing a class for them would
        fabricate the very distinction v2 exists to make — a v1 file
        therefore contributes no keys and no counts, and the next write
        upgrades the file to v2.

        Missing / unreadable / malformed file → ``(set(), {}, 0)``, i.e.
        the old in-memory behaviour. A file left over from a previous
        plan generation is not a correctness problem: the first
        comparison would simply be against a set of keys that no longer
        matches, which resets the counter instead of stopping the loop.

        ``verification/reset`` deletes this file, so an operator restart
        starts the counting from scratch rather than inheriting a
        verdict set from the run that was just discarded.
        """
        return self._parse_loop_tracking(self._read_loop_tracking_payload())

    def _parse_loop_tracking(
        self, payload: Dict[str, Any]
    ) -> Tuple[set, Dict[str, int], int]:
        """The counts a tracking payload carries.

        Split out of :meth:`_load_loop_tracking` so the constructor can
        read the payload **once** and hand the same read to the count
        parser and to the fingerprint parser.
        """
        if not isinstance(payload, dict):
            return set(), {}, 0

        failed_keys: set = set()
        raw_keys = payload.get("previous_failed_keys")
        if isinstance(raw_keys, list):
            for item in raw_keys:
                parsed = _parse_decision_key(item)
                if parsed is not None:
                    failed_keys.add(parsed)

        counts: Dict[str, int] = {}
        raw_counts = payload.get("same_failure_counts")
        if isinstance(raw_counts, dict):
            for name, value in raw_counts.items():
                if not isinstance(name, str):
                    continue
                if isinstance(value, bool) or not isinstance(value, int):
                    continue
                counts[name] = max(0, value)

        raw_round = payload.get("last_round")
        last_round = (
            raw_round
            if isinstance(raw_round, int) and not isinstance(raw_round, bool)
            else 0
        )
        return failed_keys, counts, max(0, last_round)

    def _save_loop_tracking(self) -> None:
        """Persist the loop-progress tracking (v2).

        The payload names the decision keys of the last recorded round
        and, per key, how many rounds that failure has repeated — the
        tally the next round's fresh orchestrator continues from.

        The write is atomic: the payload goes to a temporary file next
        to the target and is then moved into place with ``os.replace``.
        A failure therefore leaves the previous file whole — a
        half-written JSON would be read as a corrupt file, which resets
        the counter and lets the loop run on forever.

        Best-effort: a write failure must never abort a verification
        round — the worst case is that the next (fresh) orchestrator
        behaves as it did before 2026-09-19.
        """
        payload = {
            "version": _LOOP_TRACKING_VERSION,
            "previous_failed_keys": sorted(
                _decision_key_str(key) for key in self._previous_failed_keys
            ),
            "same_failure_counts": {
                name: count
                for name, count in sorted(self._same_failure_counts.items())
                if count > 0
            },
            "last_round": int(self._last_round),
        }
        # 2026-11-27: how many rounds in a row the chain could not be
        # judged at all. It rides along with the counts — the same file,
        # the same write, the same read — because the streak has to
        # survive the fresh orchestrator every round builds.
        #
        # The key is written only when there is a streak to record, for
        # the same reason the fingerprint key is: an empty (zero) count
        # carries no information, and a payload without the key is
        # exactly the legacy shape — which the reader already tolerates.
        # So a plan that has never had an unjudged round writes the file
        # it has always written.
        if self._unjudged_streak:
            payload["unjudged_streak"] = int(self._unjudged_streak)
        # 2026-11-27: how many times the clock has been asked what
        # happens to this plan at the terminal branch.  Same file, same
        # write, same read — and the same "only when there is a count
        # to record" rule: a zero count carries no information, and a
        # payload without the key is exactly the legacy shape, which the
        # reader already tolerates.
        if self._terminal_auto_streak:
            payload["terminal_auto_streak"] = int(self._terminal_auto_streak)
        # 2026-10-27: the fingerprints ride along with the counts — the
        # same file, the same write, the same read. They are what tells
        # "the same failure again" (the count) apart from "a different
        # failure under the same name" (the count plus a changed
        # fingerprint).
        #
        # The key is written only when there is a fingerprint to record.
        # An empty map carries no information, and a payload without the
        # key is exactly the legacy shape — which the reader already
        # tolerates. So a run that has not seen a failure yet writes the
        # file it has always written.
        if self._failure_fingerprints:
            payload["failure_fingerprints"] = {
                vp_id: list(pair)
                for vp_id, pair in sorted(self._failure_fingerprints.items())
            }
        # 2026-11-03: the rule that hashed each fingerprint rides along
        # with it. Two hashes computed under different rules are not two
        # different failures — they are two values that cannot be
        # compared at all, so the reader needs to know which rule
        # produced each side of the pair. The key is written only when
        # there is a rule to record, for the same reason the fingerprint
        # key is: an empty map carries no information.
        if self._failure_fingerprint_rules:
            payload["failure_fingerprint_rules"] = {
                vp_id: list(pair)
                for vp_id, pair in sorted(self._failure_fingerprint_rules.items())
            }
        # 2026-11-09: the consecutive same-fingerprint streak rides along
        # with them — how many rounds in a row one exact root cause has
        # survived. The pair can only compare two adjacent rounds; a
        # repair-retry ceiling needs the whole streak, and the next
        # round's fresh orchestrator can only continue it if it is on
        # disk. The key is written only when there is a streak to
        # record, for the same reason the fingerprint key is: an empty
        # map carries no information, and a payload without the key is
        # exactly the legacy shape — which the reader already
        # tolerates.
        if self._same_fingerprint_runs:
            payload["same_fingerprint_runs"] = {
                vp_id: int(count)
                for vp_id, count in sorted(self._same_fingerprint_runs.items())
            }
        path = self._loop_tracking_path()
        tmp = path.with_name(path.name + ".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            # The target is untouched; drop the half-written temporary
            # file so it cannot be mistaken for the tracking file.
            try:
                tmp.unlink()
            except OSError:
                pass

    def _clear_terminal_auto_streak(self) -> None:
        """End the terminal auto-answer streak — the plan concluded.

        2026-11-27.  ``terminal_auto_streak`` counts how many times the
        clock has been asked what happens to a plan that ended in the
        terminal branch.  It has to **survive** the rounds in between —
        the repair rounds that walk back into the same terminal question
        — or the count would never reach three and the hard cap would
        never bite.  So it is not ended by "the round judged something":
        it ends where the plan itself concluded **without** the terminal
        question — the round passed, or the environment took the round
        out.

        The write is the caller's: every caller saves the rest of the
        loop-tracking payload anyway, and this method is called before
        that save, so the streak ends in the same write.
        """
        self._terminal_auto_streak = 0

    # ------------------------------------------------------------------
    # The failure fingerprints
    # ------------------------------------------------------------------
    #
    # 2026-10-27. The same-cause counter answers "did this failure happen
    # again?". It cannot answer "is it the SAME failure?" — two failures
    # can share a classification and differ in everything that matters.
    # So the loop keeps generating repair tasks for a failure whose root
    # cause has moved on.
    #
    # The fingerprint is that missing key: two failures of the same point
    # with the same fingerprint are the same failure; different
    # fingerprints mean the root cause evolved. The pair
    # ``[fp_prev, fp_curr]`` rides in the round payload next to the
    # counts, so the next round's fresh orchestrator can compare.

    def _failure_class_of_entry(
        self, vp_id: str, entry: Dict[str, Any]
    ) -> str:
        """The failure class a report entry carries.

        The same rule :meth:`_extract_failed_keys` reads: a report that
        names no class reads as ``deliverable_defect``, because that is
        the only class whose verdict is safe to act on when nobody has
        said otherwise. The fingerprint has to be built from the same
        class the decision key uses — otherwise the fingerprint would
        say "the class changed" about a class that did not.
        """
        from verification import failure_triage

        key = failure_triage.decision_key(vp_id, entry.get("failure_class"))
        if not key:
            return ""
        _, _, failure_class = key.partition(_DECISION_KEY_SEPARATOR)
        return failure_class

    def _failed_case_ids(
        self, vp_id: str, entry: Dict[str, Any],
    ) -> List[str]:
        """The ids of the cases that failed for this point.

        Where the set comes from, in order:

        1. **the report entry's own ``failed_assertions``** — the executor
           lifts the gate's node ids into it, so the report entry, the
           event log and the artifact all say the same thing;
        2. **this round's CI artifact** —
           ``vp_artifacts/<vp>/ci_output.json``'s ``junit_failures``,
           which the gate itself wrote;
        3. **the machine-written failure record** —
           ``vp_artifacts/<vp>/failure.json``'s ``failed_cases``, or the
           ids of the ``checkpoints.json`` entries whose ``passed`` is
           ``false`` (2026-11-06, VP-015 根因 · 层六).

        The third source is what a **browser leg** has and the first two
        do not: it writes no CI artifact, and before this layer its
        report entry carried no failing set either.  Without it the
        fingerprint had nothing but the run's prose to hash, and the same
        defect reworded itself into a new fingerprint — which is how one
        defect was reported as two root causes
        (``e38fbf818e94c8ed`` → ``0c75226e955636eb``).

        The prose in the report (``evidence`` / ``actual_result``) is NOT
        a source: that is the run's summary, and the fingerprint has to
        be the identity of the defect, not of the run. Reading it is
        exactly what made every round look like a new root cause.

        The ids are **canonically spelled** before they leave here: the
        identity of a defect must not depend on how the producer wrote
        the path (see :func:`_canonical_case_id`).
        """
        carried = entry.get("failed_assertions")
        if isinstance(carried, str):
            carried = [carried]
        if carried:
            ids = [str(item).strip() for item in carried if str(item).strip()]
            if ids:
                return sorted({_canonical_case_id(item) for item in ids})

        artifact_ids = self._artifact_failed_case_ids(vp_id)
        if not artifact_ids:
            artifact_ids = self._machine_written_failed_case_ids(vp_id)
        return sorted({
            _canonical_case_id(item)
            for item in artifact_ids
        })

    def _machine_written_failed_case_ids(self, vp_id: str) -> List[str]:
        """The failing set the framework itself wrote down.

        Two files carry it, and both are machine-written:

        * ``vp_artifacts/<vp>/failure.json`` — the failure record the
          framework writes when it decides a verification point failed
          (``failed_cases``);
        * ``vp_artifacts/<vp>/checkpoints.json`` — the checkpoints a
          browser leg wrote; the ones whose ``passed`` is not ``true``
          are the failing set.

        A missing or unreadable file yields no ids — the caller then
        falls back to the legacy fingerprint, which is worse but never
        wrong.
        """
        if not vp_id:
            return []
        directory = Path(self.plan_dir) / "vp_artifacts" / str(vp_id)

        record = self._read_json_payload(
            directory / "failure.json"
        )
        if isinstance(record, dict):
            failed = record.get("failed_cases")
            if isinstance(failed, (list, tuple)):
                ids = {
                    str(item).strip() for item in failed
                    if str(item).strip()
                }
                if ids:
                    return sorted(ids)

        checkpoints = self._read_json_payload(
            directory / "checkpoints.json"
        )
        if isinstance(checkpoints, dict):
            entries = checkpoints.get("checkpoints")
        else:
            entries = checkpoints
        if not isinstance(entries, list):
            return []
        ids = []
        for index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            if entry.get("passed") is True:
                continue
            identity = ""
            for key in ("id", "name", "label"):
                identity = str(entry.get(key) or "").strip()
                if identity:
                    break
            if not identity:
                identity = "checkpoint[{0}]".format(index)
            ids.append(identity)
        return sorted(set(ids))

    @staticmethod
    def _read_json_payload(path: Path) -> Any:
        """Read a JSON file, or ``None`` when it is missing or unreadable."""
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _artifact_failed_case_ids(self, vp_id: str) -> List[str]:
        """The failing node ids the gate recorded in this round's artifact.

        The artifact is the machine-written record of the run. A missing
        or unreadable artifact yields no ids — the caller then falls back
        to the legacy fingerprint, which is worse but never wrong.

        Two machine-written keys are read before the junit node ids, and
        both mean the same thing — "what broke, as the machine says it":

        * ``failed_cases`` is read **first** (2026-11-06).  It is the key
          that means the same thing whether the gate ran (node ids) or
          never ran because the entry was rejected (the schema rule that
          fired).  Without it a rejected entry had **no** machine-written
          identity at all, so the fingerprint fell back to the report's
          wording — and every round that reworded its report looked like
          a new defect (2026-11-05, VP-015: three fingerprints for one
          defect).
        * ``failure_identity`` (2026-11-04) is the runner's own statement
          of what broke, and it exists for the failure that has no junit
          report at all — the gate that was rejected by the schema before
          it ever ran.

        The junit node ids are the fallback, so artifacts written by
        earlier rounds (which have neither key) keep working.
        """
        if not vp_id:
            return []
        path = (
            Path(self.plan_dir) / "vp_artifacts" / str(vp_id) / "ci_output.json"
        )
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(payload, dict):
            return []
        machine_written = payload.get("failed_cases")
        if isinstance(machine_written, (list, tuple)):
            ids = {
                str(item).strip() for item in machine_written
                if str(item).strip()
            }
            if ids:
                return sorted(ids)
        identity = payload.get("failure_identity")
        if isinstance(identity, list):
            ids = []
            for item in identity:
                text = str(item or "").strip()
                if text:
                    ids.append(text)
            if ids:
                return sorted(set(ids))
        failures = payload.get("junit_failures")
        if not isinstance(failures, list):
            return []
        ids = []
        for failure in failures:
            if not isinstance(failure, dict):
                continue
            node_id = str(failure.get("node_id") or "").strip()
            if node_id:
                ids.append(node_id)
        return sorted(set(ids))

    def _artifact_first_error_line(self, vp_id: str) -> Optional[str]:
        """The first error line the gate recorded in this round's artifact.

        The gate's own first line says what broke; the report entry's
        ``evidence`` says how the run looked. The fingerprint's text
        field wants the former.

        Two machine-written sources, in the order the gate writes them:

        1. ``schema_issues`` — the entry was **rejected** and never ran.
           The detail says which rule fired; that is the defect.
        2. ``junit_failures`` — the gate ran and some case failed; the
           case's first line says why.

        Reading only ``junit_failures`` used to mean that a rejected
        entry produced **no** machine-written first line at all, so the
        text field fell back to the report's wording — and the wording is
        rewritten every round (2026-11-05, VP-022).
        """
        if not vp_id:
            return None
        path = (
            Path(self.plan_dir) / "vp_artifacts" / str(vp_id) / "ci_output.json"
        )
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        schema_issues = payload.get("schema_issues")
        if isinstance(schema_issues, list):
            for issue in schema_issues:
                if not isinstance(issue, dict):
                    continue
                detail = str(issue.get("detail") or "").strip()
                if detail:
                    return detail.splitlines()[0].strip()
        failures = payload.get("junit_failures")
        if not isinstance(failures, list):
            return None
        for failure in failures:
            if not isinstance(failure, dict):
                continue
            first_line = str(failure.get("first_line") or "").strip()
            if first_line:
                return first_line.splitlines()[0].strip()
        return None

    def _first_error_line(self, entry: Dict[str, Any]) -> Optional[str]:
        """The failure's first line of output — the fingerprint's text field.

        The report does not always name it, so it is derived: an explicit
        ``first_error_line`` wins; otherwise the **gate's** first error
        line from this round's artifact (the machine-written one); then
        the first line of the evidence (the recorded output); otherwise
        the LAST line of ``actual_result`` — the reasons are ordered
        "satisfied criteria first, the failing one last", so the last
        line is the one that says what went wrong.
        """
        explicit = entry.get("first_error_line")
        if isinstance(explicit, str) and explicit.strip():
            return explicit
        vp_id = str(entry.get("id") or "").strip()
        from_artifact = self._artifact_first_error_line(vp_id)
        if from_artifact:
            return from_artifact
        for line in str(entry.get("evidence") or "").splitlines():
            if line.strip():
                return line
        reasons = [
            line for line in str(entry.get("actual_result") or "").splitlines()
            if line.strip()
        ]
        if reasons:
            return reasons[-1]
        return None

    def _round_fingerprint_records(
        self, report: Dict[str, Any],
    ) -> Dict[str, Dict[str, Any]]:
        """The fingerprint **and the rule** of every point that failed.

        One record per point — the point is the unit the payload
        stores, and the fingerprint itself carries the failure class, so
        two failures of one point under different classes do not share
        a fingerprint.

        When the failing set is known, the fingerprint is the **identity
        of the defect**: the same nine cases failing for the same reason
        fingerprint the same however long the run took and however busy
        the machine was. Only when no set is available does the legacy
        text-based fingerprint apply.

        The rule rides with the fingerprint because the two are only
        comparable when the rule is the same: the identity rule and the
        legacy rule give the same failure two different values, and
        comparing those reads a change of instrument as a change of
        defect.

        2026-12-12 (second review): a **requirement deviation** is a
        failure like any other, so it gets a fingerprint like any other.
        Before this it had none — the same-fingerprint cap
        (:data:`_MAX_SAME_FINGERPRINT_REPAIRS`) could therefore never
        reach a deviating point, and a deviation the repair model kept
        failing to fix was repaired for ever.

        The deviation's fingerprint is built from its **structured
        identity** — the report's own ``type`` / ``severity`` — and from
        its description only when the report carries neither.  The
        description is prose the judgment layer rewrites from round to
        round, and a fingerprint that tracks the wording is the exact
        bug the identity rule was written to fix (2026-10-27): "the root
        cause moved" would mean "the report was worded differently".
        The deviation's full text still travels on the record
        (``deviation``) and in the failure history.
        """
        out: Dict[str, Dict[str, Any]] = {}
        for entry in self._report_failure_entries(report):
            if not isinstance(entry, dict):
                continue
            if entry.get("status") not in (
                "FAILED", "timeout", "SPLIT", "hard_timeout",
            ):
                continue
            vp_id = str(entry.get("id") or "").strip()
            if not vp_id or vp_id in out:
                # The first occurrence wins — the top-level list is the
                # freshest, exactly as in ``_extract_failed_keys``.
                continue
            case_ids = self._failed_case_ids(vp_id, entry)
            out[vp_id] = {
                "fingerprint": failure_fingerprint(
                    vp_id=vp_id,
                    failure_class=self._failure_class_of_entry(vp_id, entry),
                    failed_assertions=entry.get("failed_assertions"),
                    command=entry.get("test_command") or entry.get("command"),
                    first_error_line=self._first_error_line(entry),
                    failed_cases=case_ids,
                ),
                "rule": fingerprint_rule(failed_cases=case_ids),
            }
        # 2026-12-12 (second review): the deviations, through the one
        # export (:meth:`_deviation_entries`).  A point that is both
        # FAILED and deviant keeps the verdict's fingerprint — the
        # verdict is the fresher reading, exactly as in the loop above.
        for dev in self._deviation_entries(report):
            vp_id = str(dev.get("vp_id") or "").strip()
            if not vp_id or vp_id in out:
                continue
            label = ": ".join(
                part for part in (
                    str(dev.get("deviation_type") or "").strip(),
                    str(dev.get("severity") or "").strip(),
                ) if part
            )
            description = str(dev.get("description") or "")
            out[vp_id] = {
                "fingerprint": failure_fingerprint(
                    vp_id=vp_id,
                    failure_class=str(dev.get("failure_class") or ""),
                    failed_assertions=None,
                    command=None,
                    first_error_line=label or description or None,
                    failed_cases=None,
                ),
                "rule": fingerprint_rule(failed_cases=None),
                # The marker and the deviation's own words travel with
                # the record, so a reader can see *what* deviated
                # without opening the report.
                "requirement_deviation": True,
                "deviation": description,
            }
        return out

    def _round_fingerprints(self, report: Dict[str, Any]) -> Dict[str, str]:
        """The fingerprint of every point that failed in this round.

        The fingerprint view of :meth:`_round_fingerprint_records` —
        the same values, without the rule that says how they were
        computed.
        """
        return {
            vp_id: record["fingerprint"]
            for vp_id, record in self._round_fingerprint_records(report).items()
        }

    def _record_round_fingerprints(
        self, report: Dict[str, Any], void_vp_ids: Set[str],
    ) -> Dict[str, List[Optional[str]]]:
        """Pair this round's fingerprints with the previous round's.

        The pair is ``[fp_prev, fp_curr]``: the fingerprint of the
        point's failure in the round before this one, and in this one.
        A point that failed for the first time has no previous
        fingerprint — ``None`` says "we do not know", which is not the
        same as "it was the same".

        The rule pair rides along: ``[rule_prev, rule_curr]`` says which
        rule produced each of the two fingerprints. It is carried the
        same way the fingerprint is — the previous round's *current*
        rule is this round's *previous* rule — so a point's history
        stays comparable across the whole chain.

        The map is replaced, not merged: a point that is not failing any
        more has no fingerprint to carry, and a stale one would make the
        next round compare against a failure that has already been
        fixed.

        The same replacement rule applies to the consecutive-run count
        (``{vp_id: n}``): a point that stopped failing has no streak to
        carry, so the streak map is rebuilt from this round's points
        only. The count itself comes from the previous round's *current*
        fingerprint slot — the same slot the pair carries — so the two
        views can never disagree about which round is which.
        """
        previous = self._failure_fingerprints
        previous_rules = self._failure_fingerprint_rules
        previous_runs = dict(self._same_fingerprint_runs)
        current = self._round_fingerprint_records(report)
        pairs: Dict[str, List[Optional[str]]] = {}
        rule_pairs: Dict[str, List[Optional[str]]] = {}
        runs: Dict[str, int] = {}
        for vp_id, record in current.items():
            if vp_id in void_vp_ids:
                # A voided point is not a failure of the deliverable —
                # its criterion is gone, so it has no root cause to
                # evolve.
                continue
            prior = previous.get(vp_id) or []
            fp_prev = prior[1] if len(prior) == 2 else None
            fp_curr = record["fingerprint"]
            pairs[vp_id] = [fp_prev, fp_curr]
            prior_rules = previous_rules.get(vp_id) or []
            rule_prev = prior_rules[1] if len(prior_rules) == 2 else None
            rule_pairs[vp_id] = [rule_prev, record["rule"]]
            # How many rounds in a row this exact fingerprint has
            # repeated. A point that failed for the first time starts
            # at 1; a changed fingerprint starts a new streak at 1; a
            # point with no fingerprint this round counts 0 (we cannot
            # judge, so we do not judge).
            runs[vp_id] = advance_same_fingerprint_run(
                previous_runs.get(vp_id, 0), fp_prev, fp_curr,
            )
        self._failure_fingerprints = pairs
        self._failure_fingerprint_rules = rule_pairs
        self._same_fingerprint_runs = runs
        return pairs

    # ------------------------------------------------------------------
    # The verifier provenance check
    # ------------------------------------------------------------------
    #
    # 2026-11-06. Which copy of ``verification_ci_runner`` judges this
    # round is a fact about the **round**, not about the root-cause
    # chain: a point can fail twice in a row, byte for byte the same
    # way, while the file on disk is already fixed — because the round
    # was graded by another copy of the runner.  The check therefore runs
    # at the start of every round (see :meth:`start_verification_cycle`),
    # where a mismatch can still be said out loud.

    def _verifier_provenance_preflight(self) -> Dict[str, Any]:
        """Which ``verification_ci_runner`` would judge this round?

        2026-11-05: a point failed two rounds in a row, byte for byte
        the same way, while the file on disk was already fixed — because
        the round was graded by **another copy** of the runner (the
        harness' own, resolved through ``sys.path``).  The framework
        could not answer "was this graded by the code I fixed?", so the
        failure looked like a new root cause every time.

        The answer is asked here, before the round is spent:

        * the tree under test **is** a checkout of this framework (it
          carries ``backend/verification_ci_runner.py`` **and**
          ``backend/pyproject.toml``) → its own copy must judge it;
        * the loader fell back to the harness' copy anyway → that is an
          **issue**, and it is loud: the round would be graded by code
          the tree under test does not even carry.

        Never raises: the answer is a fact about the round, and a
        preflight that cannot answer it says so instead of failing.
        """
        provenance: Dict[str, Any] = {
            "resolution": "",
            "module_path": "",
            "sha256": "",
            "git_head": "",
            "fallback_reason": "",
            "project_is_framework_checkout": False,
            "issues": [],
        }
        try:
            from verification_ci_runner_loader import (
                RESOLUTION_HARNESS,
                is_framework_checkout,
                load_ci_runner,
            )

            project_is_framework = bool(
                is_framework_checkout(self.project_dir)
            )
            loaded = load_ci_runner(self.project_dir)
            provenance.update({
                "resolution": str(loaded.provenance.get("resolution") or ""),
                "module_path": str(
                    loaded.provenance.get("module_path") or ""
                ),
                "sha256": str(loaded.provenance.get("sha256") or ""),
                "git_head": str(loaded.provenance.get("git_head") or ""),
                "fallback_reason": str(
                    loaded.provenance.get("fallback_reason") or ""
                ),
                "project_is_framework_checkout": project_is_framework,
            })
        except Exception as exc:  # noqa: BLE001
            provenance["fallback_reason"] = f"{type(exc).__name__}: {exc}"
            provenance["issues"].append({
                "code": "verifier_provenance_unknown",
                "detail": (
                    "问不出这次判定会用哪份评分器："
                    f"{type(exc).__name__}: {exc}"
                ),
            })
            return provenance

        if (
            provenance["project_is_framework_checkout"]
            and provenance["resolution"] == RESOLUTION_HARNESS
        ):
            expected = (
                Path(self.project_dir) / "backend" / "verification_ci_runner.py"
            )
            provenance["issues"].append({
                "code": "verifier_provenance_mismatch",
                "detail": (
                    f"被测树就是框架仓（{expected}），但这次判定用的是 "
                    f"harness 副本 {provenance['module_path']}"
                    f"（回落原因：{provenance['fallback_reason']}）—— "
                    f"该用 {expected}。"
                ),
            })
        return provenance

    def _audit_verifier_provenance(self, provenance: Dict[str, Any]) -> None:
        """Say the provenance mismatch out loud, where it cannot be lost.

        A mismatch is not a warning in a log file nobody reads: it means
        the round is about to be graded by code the tree under test does
        not carry — so it goes to the plan's durable audit file (which
        does not depend on a round log being open) and to the structured
        log.
        """
        issues = list((provenance or {}).get("issues") or [])
        if not issues:
            return
        payload = {
            "plan_id": getattr(self.plan_dir, "name", "?"),
            "event": "verifier_provenance_mismatch",
            "resolution": (provenance or {}).get("resolution", ""),
            "module_path": (provenance or {}).get("module_path", ""),
            "sha256": (provenance or {}).get("sha256", ""),
            "git_head": (provenance or {}).get("git_head", ""),
            "fallback_reason": (provenance or {}).get("fallback_reason", ""),
            "project_is_framework_checkout": (provenance or {}).get(
                "project_is_framework_checkout", False,
            ),
            "issues": issues,
        }
        try:
            from verification_persistence import write_audit_event

            write_audit_event(
                self.plan_dir,
                VERIFIER_PROVENANCE_AUDIT_VP_ID,
                "verifier_provenance_mismatch",
                dict(payload),
            )
        except Exception:  # noqa: BLE001
            pass
        logger.warning(
            "[verification] the verifier provenance does not match the tree "
            "under test: %s", payload,
        )

    # ------------------------------------------------------------------
    # The same-failure triage
    # ------------------------------------------------------------------
    #
    # The loop control used to end the chain the moment the same failure
    # repeated, with a bare string as the reason and no repair tasks. The
    # triage replaced that: reaching the threshold buys ONE semantic
    # triage call, and the triage's verdict decides whether the loop
    # stops (a human has to look) or diverts into the repair path.

    #: The file the triage's verdict is written to.
    #:
    #: The verdict answers *why* the chain stopped, and the chain stops
    #: in a process that ends right there — the in-memory verdict dies
    #: with the round. The plan's own directory is where the other
    #: round-scoped records live (``verification_loop_tracking.json``,
    #: ``verification_failure_history.json``), so the verdict goes
    #: there too: the human who opens the plan can read what the
    #: triage said, instead of a bare code that says only that the
    #: chain gave up.
    _TRIAGE_VERDICT_FILENAME = "verification_triage_verdict.json"

    def _triage_verdict_path(self) -> Path:
        return Path(self.plan_dir) / self._TRIAGE_VERDICT_FILENAME

    def _save_triage_verdict(
        self,
        verdict: Mapping,
        round_number: int,
        *,
        stuck_evidence: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> None:
        """Write the triage's verdict to the plan's directory.

        Best-effort, like every other record the orchestrator keeps: a
        write failure must never abort a round that has already reached
        its verdict. The write is atomic (a temporary file next to the
        target, moved into place) so a reader never sees half a file.

        2026-12-06: the verdict is written next to the **evidence** the
        same-cause counter was counting.  A verdict that says "the same
        failure repeated three times" without the three attempts beside
        it is a sentence a reader cannot audit.
        """
        payload = {
            "round": int(round_number),
            "verdict": dict(verdict),
            "stuck_evidence": [dict(item) for item in stuck_evidence or []],
        }
        path = self._triage_verdict_path()
        tmp = path.with_name(path.name + ".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _stuck_failure_keys(self) -> List[Tuple[str, str]]:
        """The decision keys whose same-cause count has reached the cap.

        A key is a ``(verification point, failure class)`` pair, and its
        count is the number of rounds that failure has repeated — one on
        the round it first failed. The cap is
        ``_MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS`` **rounds**, so a cap of
        3 fires on the round the same failure repeats for the third
        time — that is, after **two** repair rounds have already been
        spent on it.

        Only the current round's keys are considered: a count left over
        from an earlier round describes a failure that is not being made
        again. And a failure that does not count (``infra``,
        ``out_of_scope``) has no count at all, so it can never be here —
        two rounds of an environment blip buy no triage call.
        """
        cap = self._MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS
        return sorted(
            key
            for key in self._previous_failed_keys
            if self._same_failure_counts.get(_decision_key_str(key), 0) >= cap
        )

    # ------------------------------------------------------------------
    # 2026-12-06 — the termination gate's evidence
    # ------------------------------------------------------------------

    def _collect_stuck_evidence(
        self, stuck_keys: Sequence[Tuple[str, str]],
    ) -> List[Dict[str, Any]]:
        """The raw evidence behind "this failure repeated N times".

        The same-cause counter is a number.  This is what the number is
        counting: for every point whose count reached the cap, one item
        per round it failed in, carrying the repair task that round
        wrote, that row's ``status`` and ``commit_sha``, and why the
        round ended the way it did.

        Three sources are read, all of them read-only:

        * ``plan_tasks`` — the only place a repair task's ``status`` and
          ``commit_sha`` are both recorded;
        * the plan's executor logs — the line that says a passing
          pre-flight skipped the subagent;
        * the plan's crash reports — the task a crash names.

        and one git query, for which tasks have a ``[task-<id>]`` commit
        in history at all.

        A source that cannot be read contributes nothing and never
        raises.  A missing piece of evidence makes the round **not
        genuine**, which refuses the termination — the safe direction,
        since a loop that stops on evidence it does not have is the bug
        this gate exists to close.
        """
        from verification import evidence_gates

        vp_ids = sorted({str(vp_id) for vp_id, _ in stuck_keys or ()})
        if not vp_ids:
            return []

        try:
            from verification.failure_history import _load_plan_tasks

            plan_tasks = _load_plan_tasks(
                _state_db_path_for_orchestrator(), self.plan_dir.name,
            )
        except Exception as exc:  # noqa: BLE001 — no rows is not an error
            print(
                f"[Verification] stuck-evidence: plan_tasks could not be "
                f"read ({type(exc).__name__}: {exc}) — the termination will "
                f"not be allowed to rest on it"
            )
            plan_tasks = {}

        rounds_by_vp: Dict[str, Set[int]] = {vp_id: set() for vp_id in vp_ids}
        for vp_id in vp_ids:
            for entry in self._failure_history.get(vp_id) or []:
                if not isinstance(entry, Mapping):
                    continue
                try:
                    rounds_by_vp[vp_id].add(int(entry.get("round") or 0))
                except (TypeError, ValueError):
                    continue
            rounds_by_vp[vp_id].discard(0)
        for row in plan_tasks.values():
            if not isinstance(row, Mapping):
                continue
            vp_id = str(row.get("failed_vp_id") or row.get("vp_id") or "")
            if vp_id not in rounds_by_vp:
                continue
            try:
                round_number = int(row.get("round") or 0)
            except (TypeError, ValueError):
                continue
            if round_number:
                rounds_by_vp[vp_id].add(round_number)

        preflight = evidence_gates.preflight_skipped_task_ids(self.plan_dir)
        crashed = evidence_gates.crashed_task_ids(self.plan_dir)
        committed = evidence_gates.committed_task_ids(
            plan_tasks.keys(), self.project_dir,
        )
        return evidence_gates.build_stuck_evidence(
            vp_ids,
            plan_tasks,
            rounds_by_vp,
            preflight_skipped_task_ids=preflight,
            crashed_task_ids=crashed,
            committed_task_ids=committed,
        )

    @staticmethod
    def _stuck_evidence_is_genuine(
        evidence: Sequence[Mapping[str, Any]],
    ) -> bool:
        """Whether every round the counter counted really spent a repair.

        One round that did not is enough to refuse: the counter's
        sentence is "we tried N times", and a round whose repair task was
        completed by a pre-flight skip is not a try.
        """
        from verification import evidence_gates

        return evidence_gates.stuck_evidence_is_genuine(evidence)

    @staticmethod
    def _stuck_refusal_reason(
        evidence: Sequence[Mapping[str, Any]],
    ) -> str:
        """One sentence saying which round was not a genuine repair."""
        offenders = [
            item for item in evidence or ()
            if isinstance(item, Mapping) and not item.get("genuine")
        ]
        if not offenders:
            return (
                "no round in the counter's evidence could be read, so the "
                "count has nothing behind it"
            )
        first = offenders[0]
        reasons = "; ".join(first.get("not_genuine_reasons") or [])
        return (
            f"round {first.get('round')} of {first.get('vp_id')} "
            f"(task {first.get('repair_task_id') or '(none)'}, "
            f"status={first.get('task_status') or '(none)'}, "
            f"commit_sha={first.get('commit_sha') or '(empty)'}) — {reasons}"
        )

    # ------------------------------------------------------------------
    # 2026-12-06 — the negative control before a repair task is dispatched
    # ------------------------------------------------------------------

    #: How long one negative control may run.  A command that needs
    #: longer than this on the pre-repair tree is not a command this
    #: gate can judge, so it is ``inconclusive`` rather than a guess.
    _NEGATIVE_CONTROL_TIMEOUT_SEC = 120.0

    def _negative_control_cwd(self, task: Mapping[str, Any]) -> Path:
        """The tree a repair task's negative control runs in."""
        stamped = str(task.get("project_dir") or "").strip()
        return Path(stamped) if stamped else Path(self.project_dir)

    def _apply_negative_control(
        self,
        repair_tasks: List[Dict[str, Any]],
        round_number: int,
        *,
        repair_candidates: Optional[List[Dict[str, Any]]] = None,
        failed_vps: Optional[List[Dict[str, Any]]] = None,
        vp_test_commands: Optional[Dict[str, str]] = None,
        plan_file: Any = None,
        existing_repair_ids: Optional[Set[str]] = None,
        generator_kwargs: Optional[Dict[str, Any]] = None,
        plan_intent: Optional[List[str]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Run every repair task's ``test_command`` on the pre-repair tree.

        The executor's pre-flight runs a task's ``test_command`` and
        skips the subagent when it is green — so a task whose command is
        already green before the repair can never verify the defect it
        claims to fix.  It will be recorded ``completed`` with no commit,
        the defect will still be there next round, and the loop will
        eventually conclude "the same failure repeated three times" over
        a repair that never ran.

        So the command is run **now**, on the tree as it stands, before
        anything is dispatched:

        ``red``
            The command fails on the pre-repair tree.  It reproduces the
            failure the task claims to fix, so the task is credible and
            is dispatched.
        ``green``
            The command already passes (or cannot report a failure at
            all).  The task does not verify the defect, so it is marked
            ``rejected_unverifiable``, is **not** dispatched, and is
            handed back to the repair generator with the reason.
        ``inconclusive``
            The command never got to answer — no command, no tree, a
            timeout, an environment that could not start it.  This is
            neither red nor green: the task is dispatched anyway and
            carries ``negative_control_inconclusive``, because an
            environment problem is not a statement about the task.

        2026-12-12 (second review): a **requirement deviation** is
        neither red nor green, and it is not judged at all.  A
        deviation says "this point does not do what the requirement
        asked" — the point's own check **passed**, which is what makes
        it a deviation.  So the VP's command is green on the pre-repair
        tree by construction, and the gate read that green as "this
        task does not verify the defect it claims to fix": the task was
        refused (``rejected_unverifiable``), handed back to the
        generator, which could only produce the same green command
        again — so the deviation bought **no** repair task, and the
        round parked on ``failures_without_repair_tasks`` with the
        deviation still there.

        The deviation's failure is proved by the verification report —
        the deviation itself — so the gate skips such a task and says
        so (``negative_control_skipped_requirement_deviation``).  It is
        neither a green nor a red: the command was never run, and no
        verdict about the task was reached.  The repair task for a
        deviation does not carry the VP's own (green) command at all —
        see ``repair_generator.RepairTaskAssembler._resolve_test_command``
        — so nothing here is left unverified.

        Only repair tasks are judged — a row with no ``failed_vp_id`` is
        not a repair and is left alone.

        The tree is **never touched**: no stash, no checkout, no clean.
        A half-finished repair left in the working directory is the
        operator's to deal with, and tidying it up here would measure a
        tree the repair round never sees.  How many uncommitted changes
        were present is recorded on each record instead.

        Returns
        -------
        ``(tasks_to_dispatch, records)``.  ``records`` has one entry per
        task the gate ran, whatever its verdict.
        """
        from verification import evidence_gates

        if not repair_tasks:
            return [], []

        kept: List[Dict[str, Any]] = []
        records: List[Dict[str, Any]] = []
        rejected: List[Dict[str, Any]] = []
        # 2026-12-12 (second review): the points whose failure is a
        # **requirement deviation** and nothing else.  Read from the
        # round's own candidates, so a task the assembler built for one
        # of them is recognised even when the task dict itself carries
        # no marker.
        #
        # A point that both FAILED *and* deviated is **not** in this
        # set: its failure is proved by the verdict, its command is red,
        # and its gate stays exactly as it was.  Only a point whose own
        # check passed (or was never judged) is skipped — there the
        # command is green by construction and proves nothing.
        deviation_only_vp_ids = {
            str(vp.get("id") or "").strip()
            for vp in (failed_vps or [])
            if isinstance(vp, dict) and vp.get("requirement_deviation_only")
        }
        for task in repair_tasks:
            if not isinstance(task, dict):
                kept.append(task)
                continue
            vp_id = str(task.get("failed_vp_id") or "").strip()
            if not vp_id:
                # Not a repair task — the negative control does not apply.
                kept.append(task)
                continue
            task_id = str(task.get("id") or "")
            if task.get("requirement_deviation_only") or (
                vp_id in deviation_only_vp_ids
            ):
                # 2026-12-12 (second review): a deviation's failure is
                # proved by the verification report, not by a command
                # that has to be red first.  The point's own check
                # passed — that is what a deviation *is* — so the command
                # the task would carry is green by construction, and
                # judging it green refused the repair (and the
                # regeneration could only produce the same green
                # command again, so the deviation bought no task at
                # all).
                #
                # The gate is skipped, and the skip is **recorded**: it
                # is neither green nor red, and an operator reading the
                # round has to be able to tell "this task was not
                # judged" from "this task was judged and passed".
                record = {
                    "task_id": task_id,
                    "vp_id": vp_id,
                    "verdict": "skipped",
                    "exit_code": None,
                    "reason": (
                        "the failure is a requirement deviation — it is "
                        "proved by the verification report, not by a "
                        "command that has to be red before the repair"
                    ),
                    "test_command": str(task.get("test_command") or ""),
                    "cwd": str(self._negative_control_cwd(task)),
                    "uncommitted_changes": None,
                    "round": int(round_number),
                    "status": "negative_control_skipped_requirement_deviation",
                    "dispatched": True,
                }
                records.append(record)
                kept.append(task)
                print(
                    f"[Repair] round {round_number}: negative control "
                    f"SKIPPED {task_id or '(unnamed)'} for {vp_id} — the "
                    f"failure is a requirement deviation, so the report "
                    f"proves it and no pre-red command can. Dispatching."
                )
                self._log_audit(
                    "repair_task_negative_control_skipped_requirement_deviation",
                    f"the task repairs a requirement deviation, whose "
                    f"failure is proved by the verification report — the "
                    f"negative control does not judge it (round "
                    f"{round_number})",
                    data={
                        "plan_id": self.plan_dir.name,
                        "round": round_number,
                        **record,
                    },
                )
                continue
            command = str(task.get("test_command") or "")
            cwd = self._negative_control_cwd(task)
            result = evidence_gates.run_negative_control(
                command, cwd,
                timeout=self._NEGATIVE_CONTROL_TIMEOUT_SEC,
            )
            record = {
                "task_id": task_id,
                "vp_id": vp_id,
                "verdict": result.verdict,
                "exit_code": result.exit_code,
                "reason": result.reason,
                "test_command": command,
                "cwd": str(cwd),
                "uncommitted_changes": result.uncommitted_changes,
                "round": int(round_number),
            }
            if result.verdict == evidence_gates.NEGATIVE_CONTROL_GREEN:
                record["status"] = (
                    evidence_gates.STATUS_REJECTED_UNVERIFIABLE
                )
                record["rejection_reason"] = (
                    f"你的 test_command 在修复前就是绿的，它不验证 "
                    f"{vp_id} 要修的那个失败（{result.reason}）"
                )
                rejected.append(task)
                records.append(record)
                print(
                    f"[Repair] round {round_number}: negative control "
                    f"REJECTED {task_id or '(unnamed)'} for {vp_id} — "
                    f"{result.reason}. Not dispatched; handed back to the "
                    f"repair generator."
                )
                self._log_audit(
                    "repair_task_negative_control_rejected",
                    f"the task's test_command was already green before the "
                    f"repair, so it does not verify the failure it claims "
                    f"to fix — not dispatched (round {round_number})",
                    data={
                        "plan_id": self.plan_dir.name,
                        "round": round_number,
                        **record,
                    },
                )
                continue
            if result.verdict == evidence_gates.NEGATIVE_CONTROL_INCONCLUSIVE:
                # Dispatched anyway, with the marker: an environment that
                # could not answer is not a statement about the task, and
                # swallowing the task over it would be a worse bug than
                # the one this gate closes.
                task = dict(task)
                task[evidence_gates.MARKER_NEGATIVE_CONTROL_INCONCLUSIVE] = True
                record["marker"] = (
                    evidence_gates.MARKER_NEGATIVE_CONTROL_INCONCLUSIVE
                )
                print(
                    f"[Repair] round {round_number}: negative control "
                    f"INCONCLUSIVE for {task_id or '(unnamed)'} ({vp_id}) — "
                    f"{result.reason}. Dispatched anyway, marked."
                )
            else:
                print(
                    f"[Repair] round {round_number}: negative control red "
                    f"for {task_id or '(unnamed)'} ({vp_id}) — the command "
                    f"reproduces the failure; dispatching."
                )
            record["dispatched"] = True
            records.append(record)
            kept.append(task)

        if rejected:
            regenerated = self._regenerate_rejected_repair_tasks(
                rejected,
                round_number,
                repair_candidates=repair_candidates or [],
                failed_vps=failed_vps or [],
                vp_test_commands=vp_test_commands or {},
                plan_file=plan_file,
                existing_repair_ids=existing_repair_ids or set(),
                generator_kwargs=generator_kwargs or {},
                plan_intent=plan_intent,
                records=records,
            )
            kept.extend(regenerated)
        return kept, records

    def _regenerate_rejected_repair_tasks(
        self,
        rejected: List[Dict[str, Any]],
        round_number: int,
        *,
        repair_candidates: List[Dict[str, Any]],
        failed_vps: List[Dict[str, Any]],
        vp_test_commands: Dict[str, str],
        plan_file: Any,
        existing_repair_ids: Set[str],
        generator_kwargs: Dict[str, Any],
        plan_intent: Optional[List[str]],
        records: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Ask the repair generator again for the points the gate refused.

        The rejection is handed back through the channel the generator
        already reads — ``previous_failure_feedback`` — as a prior attempt
        whose approach did not work.  That is exactly what it is: the
        command the generator wrote did not reproduce the failure, so
        writing the same command again would be repeating a failed
        approach.

        **One attempt, and the answer goes through the gate again.**  A
        regenerated task that is still green is rejected too and is not
        dispatched: an unbounded regeneration loop would turn one bad
        task definition into an unbounded spend, and dispatching a task
        the gate already refused would make the gate decorative.
        """
        from repair_generator import RepairTaskAssembler
        from verification import evidence_gates

        rejected_vp_ids = {
            str(task.get("failed_vp_id") or "") for task in rejected
        } - {""}
        candidates = [
            vp for vp in repair_candidates
            if isinstance(vp, dict)
            and str(vp.get("id") or vp.get("vp_id") or "") in rejected_vp_ids
        ]
        if not candidates:
            candidates = [
                vp for vp in failed_vps
                if isinstance(vp, dict)
                and str(vp.get("id") or vp.get("vp_id") or "") in rejected_vp_ids
            ]
        if not candidates:
            return []

        feedback: Dict[str, List[Dict[str, Any]]] = dict(
            generator_kwargs.get("previous_failure_feedback") or {}
        )
        for record in records:
            if record.get("verdict") != evidence_gates.NEGATIVE_CONTROL_GREEN:
                continue
            vp_id = str(record.get("vp_id") or "")
            if not vp_id:
                continue
            feedback.setdefault(vp_id, []).append({
                "round": int(round_number),
                "actual_result": (
                    f"上一轮为这个验证点生成的修复任务被负控拦下："
                    f"{record.get('rejection_reason')}"
                ),
                "evidence": (
                    f"test_command: {record.get('test_command')}\n"
                    f"负控结论: {record.get('reason')}\n"
                    f"重新生成时必须给出一个在修复前**就是红的** "
                    f"test_command —— 它要能复现 {vp_id} 要修的那个失败。"
                ),
            })

        kwargs = dict(generator_kwargs)
        kwargs["previous_failure_feedback"] = feedback
        try:
            contents = self.repair_generator.generate_repair_contents(
                candidates, round_number, **kwargs,
            )
        except Exception as exc:  # noqa: BLE001 — the refusal stands
            print(
                f"[Repair] round {round_number}: regeneration for the "
                f"rejected task(s) failed ({type(exc).__name__}: {exc}) — "
                f"the points stay rejected this round"
            )
            return []

        try:
            tasks = RepairTaskAssembler(
                round_number=round_number,
                failed_vps=failed_vps,
                vp_test_commands=vp_test_commands,
                plan_path=str(plan_file) if plan_file else "",
                seq_base=1,
                existing_task_ids=set(existing_repair_ids) | {
                    str(task.get("id") or "") for task in rejected
                },
            ).assemble(contents)
        except Exception as exc:  # noqa: BLE001 — the refusal stands
            print(
                f"[Repair] round {round_number}: the regenerated rows could "
                f"not be assembled ({type(exc).__name__}: {exc}) — the points "
                f"stay rejected this round"
            )
            return []

        kept: List[Dict[str, Any]] = []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            vp_id = str(task.get("failed_vp_id") or "").strip()
            if not vp_id:
                continue
            task_id = str(task.get("id") or "")
            command = str(task.get("test_command") or "")
            cwd = self._negative_control_cwd(task)
            result = evidence_gates.run_negative_control(
                command, cwd,
                timeout=self._NEGATIVE_CONTROL_TIMEOUT_SEC,
            )
            record = {
                "task_id": task_id,
                "vp_id": vp_id,
                "verdict": result.verdict,
                "exit_code": result.exit_code,
                "reason": result.reason,
                "test_command": command,
                "cwd": str(cwd),
                "uncommitted_changes": result.uncommitted_changes,
                "round": int(round_number),
                "regenerated": True,
            }
            if result.verdict == evidence_gates.NEGATIVE_CONTROL_GREEN:
                record["status"] = (
                    evidence_gates.STATUS_REJECTED_UNVERIFIABLE
                )
                record["rejection_reason"] = (
                    f"重新生成的 test_command 在修复前仍然是绿的，它不验证 "
                    f"{vp_id} 要修的那个失败（{result.reason}）"
                )
                record["dispatched"] = False
                records.append(record)
                print(
                    f"[Repair] round {round_number}: the regenerated task "
                    f"{task_id or '(unnamed)'} for {vp_id} is still green "
                    f"before the repair — not dispatched."
                )
                continue
            if result.verdict == evidence_gates.NEGATIVE_CONTROL_INCONCLUSIVE:
                task = dict(task)
                task[evidence_gates.MARKER_NEGATIVE_CONTROL_INCONCLUSIVE] = True
                record["marker"] = (
                    evidence_gates.MARKER_NEGATIVE_CONTROL_INCONCLUSIVE
                )
            record["dispatched"] = True
            records.append(record)
            kept.append(task)
        return kept

    def _triage_judge_for(self) -> Any:
        """The judge to ask — the injected one, or one built on first use.

        The judge makes one tool-less LLM call, so it is built only when
        a failure is actually stuck; the common path never pays for it.
        """
        if self._triage_judge is None:
            self._triage_judge = VPTriageJudge(coding_tool=self.coding_tool)
        return self._triage_judge

    def _deviation_entries(
        self, report: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """The report's requirement deviations — through the **one** export.

        2026-12-12 (second review).  "What failed" used to be computed
        five times over: the reader walked ``requirement_deviations``,
        the history builder walked it again, the fingerprint builder
        walked the *results* only, the terminal list walked the results,
        and the triage payload read whatever the results said.  Five
        readings of one report, four answers — and the round that
        mattered (a point that passed its check but deviates from the
        requirement) was invisible to three of them.

        :func:`verification.verification_report_reader.requirement_deviation_entries`
        is the single reading.  This method is the orchestrator's way
        of asking it: it hands over the plan's own points so the export
        can answer "is this point still defined?" by the same rule the
        FAILED path uses, and it points the export at the plan's report
        file so every record carries the JSON pointer that locates the
        deviation in it.
        """
        from verification.verification_report_reader import (
            requirement_deviation_entries,
        )

        # Defensive by contract: an orchestrator that was built without
        # a plan directory knows nothing about which points are defined,
        # and an unknown plan has no say in that question.
        plan_dir = getattr(self, "plan_dir", None)
        definitions: Dict[str, Dict[str, Any]] = {}
        report_path = None
        if plan_dir is not None:
            definitions = self._verification_point_definitions()
            report_path = Path(plan_dir) / "verification_report.json"
        return requirement_deviation_entries(
            report, definitions,
            plan_known=bool(definitions),
            report_path=report_path,
        )

    def _counted_deviation_entries(
        self, report: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """The deviations that count as failures of **this** round.

        2026-12-13 (third review).  A deviation is a failure of the
        deliverable — but not of a criterion the plan no longer asks
        for.  The FAILED path already took the voided points out of its
        failure set (the plan retired them, or never defined them); the
        deviation path did not, so a deviation about ``VP-999`` — a point
        no plan ever wrote down — landed in the terminal card's list of
        failed points and in the round's failure count.

        This is the **one** place that answers "which deviations count",
        so the round's failure count, the terminal list and the judged-
        nothing exit cannot disagree about it.

        Args:
            report: The round's report.

        Returns:
            The counted deviations, in the report's order.
        """
        deviations = self._deviation_entries(report)
        void = self._obsolete_vp_ids() | self._undefined_vp_ids(report)
        if not void:
            return list(deviations)
        return [
            dev for dev in deviations
            if str(dev.get("vp_id") or "").strip() not in void
        ]

    def _report_failure_entries(self, report: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Every result entry of the report, the freshest first.

        The same two lists :meth:`_extract_failed_ids` walks: the
        top-level results and the last round's snapshot.
        """
        entries: List[Dict[str, Any]] = []
        top_level = report.get("verification_results") or []
        if isinstance(top_level, list):
            entries.extend(e for e in top_level if isinstance(e, dict))
        rounds_field = report.get("rounds") or []
        if isinstance(rounds_field, list) and rounds_field:
            last_round = (
                rounds_field[-1] if isinstance(rounds_field[-1], dict) else {}
            )
            last_results = last_round.get("results") or []
            if isinstance(last_results, list):
                entries.extend(e for e in last_results if isinstance(e, dict))
        return entries

    def _route_failed_vps(
        self, failed_vps: List[Dict[str, Any]], round_number: int,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Split the failed VPs by the remedy their failure class buys.

        The four classes are not four flavours of "the deliverable is
        wrong" — each one wants a different remedy, and the table that
        says which is :func:`verification.failure_triage.disposition_for`
        (the same table the same-cause counter reads, so the two can
        never disagree about what a failure is):

        * ``deliverable_defect`` → the deliverable is wrong: a repair
          task. This is the only class that reaches the repair model.
        * ``infra`` → the attempt malfunctioned: **no** repair task.
          Reworking a deliverable does not fix a rate limit, and the
          attempt is worth another try — the next round runs it again.
        * ``criterion_defect`` → the check itself is broken: **no**
          repair task. The criterion is retired by the triage
          (:meth:`_apply_criterion_replacement`), not by a rework.
        * ``out_of_scope`` → the check asks for something nobody scoped:
          **no** repair task and **no** criterion delta — the question
          goes to a human (:meth:`_ask_a_human_about`).

        2026-11-03: the infra terminal (``infrastructure_unresolved``) is
        the environment's own verdict, and it wins over the class the
        entry names: the point was never judged, so it buys **no** repair
        task either.

        The split happens *before* the repair model is asked anything,
        so a failure that must not be repaired never reaches the model
        at all — not even as a row the parser has to drop.

        A record that names no class reads as ``deliverable_defect``:
        the classification is newer than most verdicts, and "nobody said
        otherwise" has always meant "repair it".

        2026-11-09 (arch decision point 3): even the class that buys a
        repair task stops buying one once the **same** failure
        fingerprint has been repaired
        :data:`_MAX_SAME_FINGERPRINT_REPAIRS` times.  Such a point is
        recorded in ``deferred`` as ``blocked`` — it reaches no repair
        model, and a human is asked to decide whether the point is
        repaired by hand or voided.

        Returns:
            ``(repairable, deferred)``. ``repairable`` holds the
            records that may become repair tasks; ``deferred`` holds
            one entry per failure that got none, naming the point, its
            class, the disposition and — for an out-of-scope check — the
            question that was put to a human.
        """
        from verification.failure_history import failure_class_of

        repairable: List[Dict[str, Any]] = []
        deferred: List[Dict[str, Any]] = []
        for vp in failed_vps or []:
            if not isinstance(vp, dict):
                continue
            failure_class = failure_class_of(vp)
            disposition = disposition_for(failure_class)
            if _entry_is_infrastructure_unresolved(vp):
                # 2026-11-03 (arch decision point 3): the infra terminal
                # is not a verdict about the deliverable — the point was
                # **never asked**, because its environment kept breaking
                # until the retry budget ran out.  It must not buy a
                # repair task, whatever class the entry names: a rework
                # cannot fix an environment that never let the round
                # look, and a stale ``deliverable_defect`` sitting next
                # to the terminal is exactly the ambiguity the terminal
                # exists to remove.
                #
                # The record is still written down — the operator reads
                # it to see which point the environment ate.
                record = {
                    "id": str(vp.get("id") or ""),
                    "failure_class": INFRA,
                    "disposition": Disposition.RETRY_NOT_COUNTED,
                }
                # 2026-11-17 (arch decision point 4 — R4): a terminal is
                # a verdict about the **environment**, not about the
                # deliverable, and a verdict nobody is asked about is a
                # dead end — the point was never judged, so it buys no
                # repair task, and now it also buys no question.  Ask:
                # the operator decides whether the round gets another
                # try, whether the point is skipped, or whether it waits.
                record["decision_id"] = self._ask_human_about_infra_terminal(
                    vp, round_number,
                )
                deferred.append(record)
                continue
            if disposition == Disposition.RETRY_COUNTED:
                # 2026-11-09 (arch decision point 3): the same failure
                # fingerprint may only buy so many repair tasks.  A
                # fingerprint that has not moved across two repair
                # rounds is a defect the repair model is not making
                # progress on — handing it to the model again is how
                # VP-004 was repaired eight times.  The point is
                # recorded as **blocked** and left to a human; it is
                # not repaired and it is not silently dropped.
                vp_id = str(vp.get("id") or "")
                try:
                    run = int(self._same_fingerprint_runs.get(vp_id, 0) or 0)
                except (TypeError, ValueError):
                    # A counter nobody can read is a counter nobody
                    # can judge on: fall back to the old behaviour
                    # rather than blocking a point on a bad number.
                    run = 0
                if run - 1 >= _MAX_SAME_FINGERPRINT_REPAIRS:
                    blocked_record: Dict[str, Any] = {
                        "id": vp_id,
                        "failure_class": failure_class,
                        "disposition": Disposition.ESCALATE_COUNTED,
                        "reason": (
                            f"同一指纹已修 {run - 1} 次，仍以同一指纹失败："
                            f"不再派修复实现任务（BLOCKED，需人决策）"
                        ),
                        "operator_action": "decide_repair_or_void",
                        "same_fingerprint_runs": run,
                        "blocked": True,
                    }
                    # 2026-11-09 (arch decision point 3): a blocked
                    # point that nobody is asked about is a point that
                    # nobody decides about — the record says "needs a
                    # human" and the round carries on regardless.  The
                    # question goes through the one path that writes
                    # decisions (``hitl.service.create_decision``), so
                    # the auto-loop's wait
                    # (``verification_loop._wait_for_open_verification_decisions``)
                    # actually stops at the next round's entrance.
                    blocked_record["decision_id"] = self._ask_a_human_about(
                        vp, failure_class, round_number,
                        question=(
                            f"验证点 {vp_id} 的失败指纹连续 {run} 轮未变，"
                            f"同一指纹已修 {run - 1} 次；"
                            f"不再自动派修复实现任务，请决定下一步"
                        ),
                        options=list(SAME_FINGERPRINT_OPTIONS),
                        default_option=SAME_FINGERPRINT_DEFAULT_OPTION,
                        audit_event=(
                            "verification_same_fingerprint_decision_failed"
                        ),
                    )
                    deferred.append(blocked_record)
                    logger.warning(
                        "[Repair] round %s: %s blocked on the same "
                        "fingerprint after %s repairs",
                        round_number, vp_id, run - 1,
                    )
                    continue
                repairable.append(vp)
                continue
            record: Dict[str, Any] = {
                "id": str(vp.get("id") or ""),
                "failure_class": failure_class,
                "disposition": disposition,
            }
            if disposition == Disposition.SKIP_NOT_COUNTED:
                # The check asks for something nobody scoped: the only
                # remedy is a human's answer, so the question is asked
                # here and now — not after the repair path has run.
                record["decision_id"] = self._ask_a_human_about(
                    vp, failure_class, round_number,
                )
            deferred.append(record)
        return repairable, deferred

    def _ask_the_operator_about_the_unjudged_round(
        self,
        *,
        report: Dict[str, Any],
        round_number: int,
        unjudged_unknown: bool,
        unjudged_inconclusive: bool,
        result: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Ask the operator what happens after a round that could not be judged.

        2026-11-27.  A round that could not be judged stopped the chain
        and asked **nobody**: the plan sat there with a verdict nobody
        could produce, and the only trace of it was a status.  This is
        the question that closes that hole — the same two answers the
        terminal branch offers (``rerun this round`` / ``revise the
        criterion``), because they are the two things a person can
        decide about a round that produced no verdict.

        **How often it is asked.**  The first two unjudged rounds are
        asked with the ordinary ``auto`` mode: the question carries a
        default answer, so a round nobody answers falls back to
        *rerun this round* — the plan carries on by itself.  From the
        third unjudged round on the question is asked **strictly**: no
        default answer and no deadline, so only a person can settle it.
        The chain has been stuck for three rounds by then; letting the
        clock answer for the fourth would be the system answering on
        the operator's behalf.

        **One question at a time.**  A question that is already waiting
        for an answer is not asked again — the person in front of it has
        one question to answer, not two.

        **A question that cannot be asked is not a failed round.**  The
        decision may not be created (the store may be gone, the request
        may be refused); the round then keeps the exit it had, and the
        chain stops as it did before.

        Parameters
        ----------
        report:
            The round's report — read for the points that produced no
            verdict.
        round_number:
            Which round raised the question.
        unjudged_unknown:
            Whether the round carried a point whose outcome could not
            be read.
        unjudged_inconclusive:
            Whether the round carried a gate that ran out of budget.
        result:
            The round's exit — returned with the two flags the question
            sets.

        Returns:
            The round's exit, with ``waiting_for_user`` and
            ``needs_operator_decision`` set when a question is waiting.
        """
        if self._waiting_for_a_human_answer():
            # Somebody is already in front of a question of this plan's.
            result["waiting_for_user"] = True
            return result

        # The third unjudged round in a row waits for a person.
        strict = self._unjudged_streak > 2
        budget = _round_budget_exhausted_in(report)
        sentences: List[str] = []
        if unjudged_unknown:
            sentences.append(
                f"verification round {round_number} could not be judged: "
                "at least one point's outcome could not be read (UNKNOWN)."
            )
        if unjudged_inconclusive:
            sentences.append(
                f"verification round {round_number} could not be judged: a "
                f"gate ran out of budget in {budget or 'an unnamed phase'}."
            )
        question = " ".join(sentences) + " Choose how to proceed."

        try:
            decision_id = self._ask_a_human_about(
                round_number=round_number,
                question=question,
                options=list(TERMINAL_OPTIONS),
                default_option=None if strict else TERMINAL_DEFAULT_OPTION,
                vp_id=None,
                check_open_question=False,
                require_answer=strict,
                audit_event="verification_unjudged_decision_failed",
            )
        except Exception as exc:  # noqa: BLE001 — a question is not a verdict
            print(
                f"[Verification] round {round_number}: the operator could "
                f"not be asked about the unjudged round "
                f"({type(exc).__name__}: {exc}) — the round stops as before"
            )
            return result

        if not decision_id:
            # No question was created (the store may be gone, the
            # request may be refused).  The round keeps the exit it had.
            return result

        # The decision is the row the loop waits on; the sidecar is what
        # the answer's execution reads (the points to revise, the reason
        # the round stopped).  The analysis is ``None``: this question
        # carries no judge's reading of a failure scene — there was no
        # failure scene, there was no verdict.
        self._record_terminal_decision_session(
            decision_id=decision_id,
            analysis=None,
            report=report,
            round_number=round_number,
            failed_vp_ids=_round_unjudged_vp_ids(report),
            stop_reason=(
                STOP_REASON_VERDICT_UNAVAILABLE if unjudged_unknown else ""
            ),
        )
        result["waiting_for_user"] = True
        result["needs_operator_decision"] = True
        return result

    def _ask_a_human_about(
        self, vp=None, failure_class=None, round_number=0, *,
        question=None, options=None, default_option=None,
        vp_id=_VP_ID_FROM_POINT, check_open_question=True,
        require_answer=False,
        question_family=None,
        audit_event="verification_out_of_scope_decision_failed",
    ) -> str:
        """Put a check to a human, and report the question.

        The question is asked through :func:`hitl.service.create_decision`
        — the only writer of ``plan_decisions`` — so it lands in the
        table the verification loop waits on
        (``verification_loop._open_verification_decisions``) and in the
        audit mirror every other question lands in.

        One question per point: a failure that repeats while the first
        question is still open does not pile up questions nobody can
        answer.

        The question itself is the caller's to write. Left alone, this
        asks the out-of-scope question — the check asked for something
        nobody scoped — with the two answers and the default the
        operator already knows. A caller asking about something else
        (the chain's terminal branch asks about the plan, not about one
        point) supplies its own ``question`` / ``options`` /
        ``default_option``.

        Parameters
        ----------
        vp:
            The verification point the question is about, when there is
            one. Its ``id`` is the default for ``vp_id``.
        failure_class:
            The class of the failure that raised the question.
        round_number:
            Which round of the verification loop raised it.
        question:
            The question, in the words shown to the human. ``None``
            asks the out-of-scope question.
        options:
            The answers on the table. ``None`` offers the out-of-scope
            pair.
        default_option:
            The answer to fall back to when nobody replies. ``None``
            falls back to :data:`OUT_OF_SCOPE_DEFAULT_OPTION`.
        vp_id:
            The point the question is about. The default takes it from
            ``vp``; ``None`` says the question is not about a point.
        check_open_question:
            Whether an open question about the point suppresses a
            second one. ``False`` asks regardless.
        require_answer:
            Whether the question waits for a **person** or for the clock.
            ``False`` — the default — is the behaviour every caller had
            before this argument existed: the plan's configuration
            decides the mode and the timeout, and an ``auto`` question
            nobody answered in time falls back to its default answer.

            ``True`` says the question has to be answered **explicitly**:
            the decision is built ``strict`` (no fallback answer) and
            without a deadline, so the expiry sweep never settles it on
            the clock's behalf — only a human answering it does.  A
            strict question has no default answer, so ``default_option``
            is left as the caller gave it (``None``).
        question_family:
            The family this question belongs to, when it belongs to
            one.  A family is a set of ask points that are **views of
            the same event**: the first one to reach a human asks, and
            the others do not ask again while that question is still
            open.  ``None`` — the default — asks every time, which is
            what every question outside a family has always done.

            The one family today is
            :data:`REPAIR_UNUSABLE_QUESTION_FAMILY`: the four ask
            points that offer :data:`REPAIR_UNUSABLE_OPTIONS` are four
            views of one repair-generation event, and on 2026-12-22 they
            asked the operator four times about the same model reply.
        audit_event:
            The audit event written when the question could not be
            created.

        Returns:
            The decision id, or ``""`` when no question was asked (one
            was already open, or the question could not be created).
        """
        from hitl.models import DecisionRequest
        from hitl.service import create_decision

        plan_id = self.plan_dir.name
        point = vp or {}
        # "The caller did not name a point" is read off the sentinel
        # itself — the class's own copy first, so a class imported
        # before the module was reloaded still recognises its own
        # default, and the module's current copy second, so a caller
        # that names the sentinel outright is understood too.
        from_the_point = (
            vp_id is self._VP_ID_FROM_POINT or vp_id is _VP_ID_FROM_POINT
        )
        resolved_vp_id = (
            str(point.get("id") or "") if from_the_point else vp_id
        )
        if question_family == REPAIR_UNUSABLE_QUESTION_FAMILY:
            # 2026-12-22 — one event, one question.  This ask point and
            # the three others that offer the same vocabulary are four
            # views of the same repair-generation event, so the first one
            # to reach a human asks and the others do not ask again.
            # The point-keyed check below cannot see this: the event's
            # question may be about no point at all.
            if has_open_repair_generation_question(plan_id, round_number):
                self._log_audit(
                    "verification_repair_unusable_question_suppressed",
                    "the repair-generation question for this round was "
                    "already asked and is still open — no second question "
                    "is asked",
                    data={
                        "plan_id": plan_id,
                        "vp_id": resolved_vp_id,
                        "round": round_number,
                    },
                )
                return ""
        if (
            check_open_question
            and resolved_vp_id
            and self._open_decision_for(plan_id, resolved_vp_id)
        ):
            return ""

        summary = str(
            point.get("actual_result_summary") or point.get("evidence_summary") or ""
        )
        if question is None:
            question = (
                f"the verification check {resolved_vp_id} asks for something this "
                f"plan never scoped: {summary}"
            )
        if options is None:
            options = list(OUT_OF_SCOPE_OPTIONS)
        if default_option is None and not require_answer:
            # The out-of-scope fallback answer is the default of the
            # *out-of-scope* question, so it is only ever filled in for
            # that question.  A strict question (``require_answer``) has
            # no fallback answer at all: ``None`` stays ``None``.
            default_option = OUT_OF_SCOPE_DEFAULT_OPTION

        request = DecisionRequest(
            plan_id=plan_id,
            source=VERIFICATION_DECISION_SOURCE,
            vp_id=resolved_vp_id,
            failure_class=failure_class,
            round=round_number,
            question=question,
            options=list(options),
            default_option=default_option,
        )
        try:
            decision = create_decision(
                request, self.plan_dir, require_answer=require_answer,
            )
        except Exception as exc:  # noqa: BLE001 — a question is not a verdict
            # A decision that could not be created must not take the
            # round down with it: the failure is still recorded, still
            # not repaired, and the operator sees why in the audit.
            label = resolved_vp_id or f"round {round_number}"
            self._log_audit(
                audit_event,
                f"the out-of-scope question for {label} could not be asked: "
                f"{type(exc).__name__}: {exc}",
                data={
                    "plan_id": plan_id,
                    "vp_id": resolved_vp_id,
                    "failure_class": failure_class,
                    "round": round_number,
                },
            )
            return ""
        return str(getattr(decision, "decision_id", "") or "")

    def _ask_human_about_unusable_repair_content(
        self, items=None, round_number=0, failed_vp_ids=None,
    ) -> List[str]:
        """Ask a human about model content that never became a repair task.

        2026-12-05 (the 4-VP incident). The repair prompt asks for exactly
        one thing — ``{"tasks": [...]}``. A model that answers with an
        unknown top-level key, an escalation shape we do not recognise, or a
        statement that names no verification point has said something we
        cannot act on. Nothing read it, so a plan could fail with four
        verification points and never ask anybody anything.

        There is no "warn and skip" exit here. Content that did not become
        a repair task is content a human has to see, because the alternative
        is dropping it on the floor and letting the round fail in silence.
        This is a rare event, and the whole point of the path is that the
        rare event is handled rather than logged.

        2026-12-22 — **one reply, one question.**  Every entry in
        ``items`` came out of the **same** model reply, so they are one
        event, not several.  The question used to be split by
        attribution — one question for the point a fragment named, one
        plan-level question for the rest — and on 2026-12-22 that split
        was what put four questions about one reply in front of the
        operator: this point's question, the plan-level one, the loop's
        unusable-repair question and the loop's budget-exhausted
        question.

        So the whole reply is asked **once**, and it keeps everything the
        split used to keep:

        * **the model's own words** — every fragment, attributed ones
          and unattributed ones alike.  A fragment that is dropped would
          be the "warn and skip" exit this path does not have;
        * **the attribution** — the question is filed against the one
          point every fragment names, when there is exactly one such
          point.  A reply that names several points, or that mixes
          attributed and unattributed fragments, is a question about the
          plan (``vp_id`` empty), because it is not about one point.

        The question also names the **failed verification points** that
        are pending repair, so the one question says what is at stake
        even when the operator never sees the loop's own question about
        the same event.

        Everything goes through :meth:`_ask_a_human_about`: the same
        writer, the same table, the same push as every other verification
        question, and the same fail-open behaviour when a decision cannot
        be created.  The question belongs to the
        :data:`REPAIR_UNUSABLE_QUESTION_FAMILY` family, so it is asked
        at most once per round while it is still open.

        Parameters
        ----------
        items:
            The ``{"vp_id", "text", "kind"}`` entries
            :func:`repair_generator._unusable_repair_content` collected.
            Anything else — ``None``, a non-list — yields no question.
        round_number:
            Which round of the verification loop raised it.
        failed_vp_ids:
            The verification points that are pending repair, so the
            question says what is at stake.  ``None`` names none.

        Returns:
            The decision ids created, in order. Empty when there was
            nothing to ask about, when the question was already asked for
            this round, or when no decision could be created.
        """
        if not isinstance(items, (list, tuple)):
            return []

        entries: List[Dict[str, Any]] = []
        named_vps: List[str] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            entries.append(item)
            vp_id = str(item.get("vp_id") or "").strip()
            if vp_id and vp_id not in named_vps:
                named_vps.append(vp_id)
        if not entries:
            return []

        # The question is filed against a point only when the whole reply
        # is about that one point.  A reply that names several points —
        # or that mixes attributed and unattributed fragments — is about
        # the plan, and a question filed against one point would hide the
        # rest of the reply from that point's own history.
        vp_id = named_vps[0] if len(named_vps) == 1 else ""
        has_unattributed = any(
            not str(entry.get("vp_id") or "").strip() for entry in entries
        )
        if len(named_vps) == 1 and has_unattributed:
            vp_id = ""

        question = self._unusable_repair_content_question(
            entries, vp_id=vp_id, round_number=round_number,
            failed_vp_ids=failed_vp_ids,
        )
        created: List[str] = []
        decision_id = self._ask_a_human_about(
            None,
            DELIVERABLE_DEFECT,
            round_number,
            question=question,
            options=list(REPAIR_UNUSABLE_OPTIONS),
            default_option=REPAIR_UNUSABLE_DEFAULT_OPTION,
            vp_id=vp_id or None,
            question_family=REPAIR_UNUSABLE_QUESTION_FAMILY,
            audit_event="verification_repair_unusable_content_decision_failed",
        )
        if decision_id:
            created.append(decision_id)
        if created:
            print(
                f"[Repair] round {round_number}: "
                f"repair_unusable_content_hitl_raised={created}"
            )
        return created

    def _unusable_repair_content_question(
        self, items, *, vp_id="", round_number=0, failed_vp_ids=(),
    ) -> str:
        """Build the question for the unusable model content of one reply.

        Split out from :meth:`_ask_human_about_unusable_repair_content` so
        the wording can be asserted directly in a test, without standing
        up a decision store.

        The question says which point it is about (or says plainly that the
        content could not all be attributed to one), names the failed
        verification points that are pending repair, quotes the model's
        own words — and — only when the file is really there — points at the
        raw response the round wrote. A path that is printed when no such
        file exists sends the operator looking for something that was never
        written, so the check is for the file, not for the instrumentation
        that may or may not have produced it.
        """
        from repair_generator import MAX_UNUSABLE_CONTENT_CHARS

        entries = [entry for entry in (items or ()) if isinstance(entry, dict)]
        unattributed = [
            entry for entry in entries
            if not str(entry.get("vp_id") or "").strip()
        ]

        if vp_id:
            lead = (
                f"the repair model returned content about {vp_id} that could "
                f"not be turned into a repair task."
            )
        elif unattributed and len(entries) == len(unattributed):
            lead = (
                "模型返回了无法归属到具体 VP 的内容"
                "（the repair model returned content that could not be "
                "attributed to a specific verification point），"
                "and none of it could be turned into a repair task."
            )
        else:
            lead = (
                "the repair model answered, and none of its reply could be "
                "turned into a repair task; 其中一部分模型返回了无法归属到具体 "
                "VP 的内容（the repair model returned content that could not "
                "be attributed to a specific verification point）."
            )

        failed = [
            str(vp_id).strip()
            for vp_id in (failed_vp_ids or ())
            if str(vp_id or "").strip()
        ]
        if failed:
            lead += (
                " The failed verification points pending repair are: "
                f"{', '.join(failed)}."
            )

        quoted: List[str] = []
        for item in entries:
            text = str(item.get("text") or "")
            if len(text) > MAX_UNUSABLE_CONTENT_CHARS:
                text = (
                    text[:MAX_UNUSABLE_CONTENT_CHARS]
                    + f"…（已截断，原文 {len(text)} 字符）"
                )
            kind = str(item.get("kind") or "")
            quoted.append(f"  [{kind}] {text}" if kind else f"  {text}")

        parts = [lead, "", "模型原文（the model's own words）：", *quoted]

        raw_path = self.plan_dir / f"verification_repair_raw_round{round_number}.json"
        try:
            exists = raw_path.exists()
        except OSError:
            exists = False
        if exists:
            parts += ["", f"本轮原始响应（raw response）：{raw_path}"]
        return "\n".join(parts)

    def _ask_human_about_missing_repair(
        self, vp=None, reason=None, round_number=0,
    ) -> str:
        """Ask a human about a failed point that got no repair task.

        2026-11-17 (arch decision point 3).  The repair content is
        generated **once** for the whole round, so a point can fail and
        then quietly vanish: the generator never mentioned it, or the
        assembler dropped its row because ``files_to_modify`` was
        empty.  A vanished point has no repair task **and** no
        question — nobody knows it failed until it fails again.

        This is the thin wrapper that gives that point a way out
        (arch decision point 3).  The wording, the options and the
        default all come from :mod:`verification.repair_coverage`, so
        the module that decides *which* points are missing and the
        module that decides *what to ask* cannot disagree; and the
        question is written through :meth:`_ask_a_human_about`, the
        only writer of ``plan_decisions``, which already keeps one
        open question per point (arch decision point 6).

        Parameters
        ----------
        vp:
            The verification point that got no repair task.  Its ``id``
            names the point, and its ``recommendation`` decides the
            default answer.
        reason:
            Why the point got no task — one of the reason tokens of
            :mod:`verification.repair_coverage`.
        round_number:
            Which round of the verification loop raised it.

        Returns:
            The decision id, or ``""`` when no question was asked (one
            was already open, or the question could not be created).
        """
        point = vp if isinstance(vp, dict) else {}
        vp_id = str(point.get("id") or "")
        question = missed_vp_question(vp_id, reason, round_number)
        default_option = recommended_default(
            point, MISSED_VP_OPTIONS, MISSED_VP_DEFAULT_OPTION,
        )
        return self._ask_a_human_about(
            point,
            DELIVERABLE_DEFECT,
            round_number,
            question=question,
            options=list(MISSED_VP_OPTIONS),
            default_option=default_option,
            audit_event="verification_repair_coverage_decision_failed",
        )

    def _ask_human_about_infra_terminal(
        self, vp=None, round_number=0,
    ) -> str:
        """Ask a human about a point whose infra retry budget ran out.

        2026-11-17 (arch decision point 4 — R4).  The infra terminal
        says the point was **never asked**: its environment kept
        breaking until the cross-round retry budget ran out, so the
        product was never judged.  That verdict used to have no way
        out — a mixed round only wrote the point down as deferred, and
        an all-infra round stopped the chain outright.  Neither asked
        anybody, so ``infrastructure_unresolved`` was a dead end.

        This is the thin wrapper that gives it one: the wording, the
        options and the default all come from
        :mod:`verification.repair_coverage`, so the module that decides
        *what to ask* and the module that decides *when to ask* cannot
        disagree; and the question is written through
        :meth:`_ask_a_human_about`, the only writer of
        ``plan_decisions``, which already keeps one open question per
        point (arch decision point 6 — R6).

        Parameters
        ----------
        vp:
            The verification point whose budget ran out.  Its ``id``
            names the point, and its ``recommendation`` decides the
            default answer.
        round_number:
            Which round of the verification loop raised it.

        Returns
        -------
        The decision id, or ``""`` when no question was asked (one was
        already open, or the question could not be created).
        """
        point = vp if isinstance(vp, dict) else {}
        vp_id = str(point.get("id") or "")
        question = infra_terminal_question(vp_id, round_number)
        default_option = recommended_default(
            point, INFRA_TERMINAL_OPTIONS, INFRA_TERMINAL_DEFAULT_OPTION,
        )
        return self._ask_a_human_about(
            point,
            INFRA,
            round_number,
            question=question,
            options=list(INFRA_TERMINAL_OPTIONS),
            default_option=default_option,
            audit_event="verification_infra_terminal_decision_failed",
        )

    def _ask_humans_about_infra_terminals(
        self, entries: Any, round_number: int = 0,
    ) -> List[str]:
        """Ask a human about every terminal point among these entries.

        The all-infra round stops the chain before anybody is asked, so
        the question has to be raised here — at the exit — or the point
        that was never judged stays unanswered forever.

        The entries are filtered and de-duplicated **here**, so the
        caller can hand over everything it has: the report's top-level
        results and the last round's snapshot carry the same point
        twice, and a point is asked about once (arch decision point 6 —
        R6).  Only the terminal entries are asked about: a point that
        was judged (passed or failed) is not this method's business.

        Parameters
        ----------
        entries:
            The report entries to look at.
        round_number:
            Which round of the verification loop raised them.

        Returns
        -------
        The ids of the points a question was actually raised about — a
        point whose question was already open, or could not be created,
        is not in the list, because nothing was asked of anybody.
        """
        asked: List[str] = []
        seen: Set[str] = set()
        for entry in entries or []:
            if not isinstance(entry, dict):
                continue
            if not _entry_is_infrastructure_unresolved(entry):
                continue
            vp_id = str(entry.get("id") or "")
            # A terminal entry without an id names no point: there is
            # nobody to ask about.
            if not vp_id or vp_id in seen:
                continue
            seen.add(vp_id)
            if self._ask_human_about_infra_terminal(entry, round_number):
                asked.append(vp_id)
        return asked

    def _ensure_repair_coverage(
        self,
        repair_tasks: List[Dict[str, Any]],
        repair_candidates: List[Dict[str, Any]],
        repair_contents: List[Dict[str, Any]],
        round_number: int,
        *,
        failed_vps: List[Dict[str, Any]],
        vp_test_commands: Optional[Dict[str, str]],
        plan_file: Any,
        existing_repair_ids: Set[str],
        generator_kwargs: Dict[str, Any],
        repair_generation_error: Optional[str] = None,
        plan_intent: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """R1/R2 —— 这一批 repair 任务真的覆盖了本轮每一个失败的 VP 吗？

        2026-11-17 (arch 决策点 1/2/5/7)。repair 内容是**一次**生成的：
        生成器拿到本轮所有候选 VP，产出若干条内容，
        ``RepairTaskAssembler.assemble`` 再把它们变成任务行。于是有两条路
        可以让一个候选 VP 悄悄消失 ——

        * 生成器压根没为它产出内容（模型漏了一条）；
        * 生成器产出了，但 ``assemble`` 把它那行 ``files_to_modify`` 为空
          的行丢掉了（模型说了「要返工」，却没说改哪个文件）。

        消失的那条 VP 既没有 repair 任务，也没有 HITL：没有人知道它失败
        过，直到下一轮它再次失败。2026-11-17 的一轮就是这样丢了一个
        VP-023。

        所以在 assemble 之后、持久化之前做一次核对：缺的那几条补生成
        **一次**（最多一次 —— 允许循环的补生成会把模型的预算花在整份
        计划的每一个候选上），补不上的逐个开 HITL。

        覆盖目标 是 ``repair_candidates``（分流之后）：被判 split 的父 VP
        不参与 —— 它已经有子 VP 这条出路了（R5）。

        Parameters
        ----------
        repair_tasks:
            刚装配出来的那一批任务。
        repair_candidates:
            本轮分流之后仍然需要 repair 任务的 VP。
        repair_contents:
            首批生成出来的 repair 内容（生成器提到过哪些 VP 从这里读）。
        round_number:
            这一轮验证的轮次。
        failed_vps:
            本轮全部失败的 VP 记录 —— 提问时要用的 ``recommendation``
            从这里读。
        vp_test_commands:
            首批装配用的 ``{vp_id: command}``，补装配沿用同一份。
        plan_file:
            ``verification_plan.json`` 的路径，补装配沿用同一份。
        existing_repair_ids:
            这个 plan 已经占用的 repair id（两个 store 合起来的）。
        generator_kwargs:
            首批生成用的 kwargs，补生成沿用同一份。
        repair_generation_error:
            首批生成失败时的原因。非空说明这一轮要按 2026-09-14 的
            park 语义挂起 —— 那不是「没有修复任务」，所以这一轮不做
            覆盖校验，也不提问。
        plan_intent:
            计划自己声明的约束（2026-10-23 的意图门禁）。补生成出来
            的那批内容也要过这道门禁 —— 首批过了，补出来的那批不能
            不过，否则门禁被绕开了一次。

        Returns
        -------
        The task table: the batch as it was, plus the tasks the
        regeneration produced.  A failure inside the check never
        strands the round — the batch is returned unchanged.
        """
        from repair_generator import (
            RepairGenerationError,
            RepairTaskAssembler,
            next_repair_seq_base,
        )
        from verification.repair_coverage import (
            ensure_repair_coverage,
            missing_repair_targets,
        )

        tasks = list(repair_tasks or [])

        # 2026-09-14 的 park 语义：生成失败的一轮由 auto-loop 挂起等待
        # （而不是被记成「没有修复任务」的终局）。这一轮不做覆盖校验，
        # 也不提问 —— 「生成器坏了」和「这个 VP 没有出路」是两件事，
        # 把前者说成后者会把操作员引到错的地方去。
        if repair_generation_error:
            print(
                f"[Repair] round {round_number}: "
                f"repair_coverage_checked skipped=generation_error"
            )
            print(
                f"[Repair] round {round_number}: "
                f"repair_coverage_hitl_raised=[]"
            )
            return tasks

        candidate_ids: List[str] = []
        for candidate in repair_candidates or ():
            if not isinstance(candidate, dict):
                continue
            raw = candidate.get("id") or candidate.get("vp_id")
            text = str(raw or "").strip()
            if text:
                candidate_ids.append(text)

        if not candidate_ids:
            # 本轮没有需要 repair 任务的 VP（失败都被分流/作废/另寻出路
            # 了）—— 没有覆盖目标，就没有可校验的东西。
            print(
                f"[Repair] round {round_number}: "
                f"repair_coverage_checked missing=[]"
            )
            print(
                f"[Repair] round {round_number}: "
                f"repair_coverage_hitl_raised=[]"
            )
            return tasks

        if not repair_contents:
            # 生成器这一轮什么内容都没产出。这在生产里等于「生成失败」：
            # ``generate_repair_contents`` 解析不出可用内容时会抛
            # ``RepairGenerationError``（上面那条 park 语义已经接住它）。
            # 一个**成功**却空手的生成器，是同一场失败的另一种穿法：这一
            # 轮压根没有批次，覆盖无从谈起 —— 拿一个空批次去问「谁没被覆
            # 盖」，问出来的答案是「谁都没被覆盖」，那不是缺失，是这一轮
            # 没有内容。
            print(
                f"[Repair] round {round_number}: "
                f"repair_coverage_checked skipped=no_content"
            )
            print(
                f"[Repair] round {round_number}: "
                f"repair_coverage_hitl_raised=[]"
            )
            return tasks

        if tasks and not any(
            isinstance(task, dict) and task.get("failed_vp_id")
            for task in tasks
        ):
            # 装配出来的行没有一行说得出它修的是哪个点。覆盖判定是
            # 「哪个候选 VP 没有任务指向它」，而这批行没有名字可比 ——
            # 判定的输入不完整，硬判就是猜。
            #
            # 生产里不会走到这里：``RepairTaskAssembler`` 只会发出
            # ``failed_vp_id`` 在失败点集合里的行（它自己把不认识的 id
            # 丢掉），所以每一行都带着它修的那个点。这条是给「行不完整」
            # 的批次兜底的 —— 遇到就说一声，不猜。
            print(
                f"[Repair] round {round_number}: "
                f"repair_coverage_checked skipped=unattributable_batch"
            )
            print(
                f"[Repair] round {round_number}: "
                f"repair_coverage_hitl_raised=[]"
            )
            return tasks

        # 首批提到的 VP —— 「生成器漏了」和「被 assemble 丢了」要靠它
        # 区分开：两者的修法完全不同。
        generated_vp_ids = [
            str(content.get("failed_vp_id") or "")
            for content in (repair_contents or [])
            if isinstance(content, dict) and content.get("failed_vp_id")
        ]

        # 提问要用的 VP 记录（``id`` 与 ``recommendation``）。补生成与
        # 补装配也要用它 —— 生成器要的是记录，不是 id。
        vp_records: Dict[str, Dict[str, Any]] = {}
        for vp in list(failed_vps or ()) + list(repair_candidates or ()):
            if not isinstance(vp, dict):
                continue
            vp_id = str(vp.get("id") or "").strip()
            if vp_id:
                vp_records.setdefault(vp_id, vp)

        def _record(vp_id: Any) -> Dict[str, Any]:
            """The failed-VP record for ``vp_id`` (a stub if unknown)."""
            key = str(vp_id or "").strip()
            return vp_records.get(key) or {"id": key}

        def regenerate(missed_vps: List[str]) -> List[Dict[str, Any]]:
            """补生成一次 —— 只为缺的那几条 VP。"""
            try:
                contents = list(self.repair_generator.generate_repair_contents(
                    [_record(vp_id) for vp_id in missed_vps],
                    round_number,
                    **generator_kwargs,
                ) or [])
            except VerificationCancelled:
                # 操作员叫停了这一轮 —— 这不是生成失败，原样抛出去。
                raise
            except RepairGenerationError as exc:
                # 生成器又坏了：当作「没有内容」，继续往下走（仍然缺失的
                # VP 会被提问）。让这一轮因为生成器的问题整个搁浅，比
                # 让一个 VP 静默消失更糟。
                print(
                    f"[Repair] round {round_number}: repair-coverage "
                    f"regeneration failed ({exc})"
                )
                return []
            # 2026-10-23 的意图门禁同样管补出来的那一批。首批过了门禁，
            # 补出来的那批不能不过 —— 门禁被绕开一次，就等于这一轮的
            # 约束对补生成的那几条不生效，而补生成的那几条照样会变成
            # 修复任务被执行。被门禁拦下的行不成为任务：那个 VP 还有
            # HITL 这条出路（问的是人为什么没有出路）。
            kept = self._gate_regenerated_contents(
                contents, round_number, plan_intent,
            )
            return kept

        def assemble(
            contents: List[Dict[str, Any]], missed_vps: List[str],
        ) -> List[Dict[str, Any]]:
            """补装配 —— id 从「本批 id ∪ 已有 id」续号，不复用。"""
            batch_ids = {
                str(task.get("id") or "")
                for task in tasks
                if isinstance(task, dict) and task.get("id")
            }
            allocated = batch_ids | set(existing_repair_ids or ())
            assembled = RepairTaskAssembler(
                round_number=round_number,
                failed_vps=[_record(vp_id) for vp_id in missed_vps],
                vp_test_commands=vp_test_commands,
                plan_path=str(plan_file or ""),
                seq_base=next_repair_seq_base(allocated, round_number),
                existing_task_ids=allocated,
            ).assemble(list(contents or []))
            # 装配器拿到的池子里已经有本批的 id，所以它不会再发一个出来 ——
            # 但这一层不依赖这个承诺：同名的两行会在 ``plan_tasks`` 里互相
            # 覆盖（那一行的 key 是 ``(plan_id, task_id)``），2026-09-20 的
            # 事故就是这么来的。宁可这一条被丢掉（那个 VP 还有 HITL 这条
            # 出路），也不能让两行共用一个 id。
            return [
                task
                for task in assembled
                if isinstance(task, dict)
                and str(task.get("id") or "") not in allocated
            ]

        def ask_human(vp_id: str, reason: str) -> str:
            """把这个 VP 的问题开出去（幂等由 ``_ask_a_human_about`` 管）。"""
            return self._ask_human_about_missing_repair(
                _record(vp_id), reason, round_number,
            )

        missing = missing_repair_targets(candidate_ids, tasks)
        print(
            f"[Repair] round {round_number}: "
            f"repair_coverage_checked missing={missing}"
        )

        #: R7 的三个标记 —— 本方法是它们唯一的主人。模块里那三条同名
        #: 的日志被收进一个缓冲再丢掉（否则一轮里同一个标记会出现两次，
        #: 而读日志的人会以为这一轮跑了两次覆盖校验），而**不是**标记
        #: 的行原样写回：装配器自己的记录（``repair_task_dropped_*``）
        #: 与提问那一侧的日志都在那个缓冲里，它们是操作员 grep 得到
        #: 的东西，不能被这次「统一标记」吞掉。
        coverage_markers = (
            "repair_coverage_checked",
            "repair_coverage_regenerated",
            "repair_coverage_hitl_raised",
        )

        def _write_back_other_logs(buffer: io.StringIO) -> None:
            """把模块调用期间打的、与覆盖标记无关的行原样写回。"""
            for line in buffer.getvalue().splitlines():
                if any(marker in line for marker in coverage_markers):
                    continue
                print(line)

        buffer = io.StringIO()
        try:
            with contextlib.redirect_stdout(buffer):
                outcome = ensure_repair_coverage(
                    candidates=list(repair_candidates or []),
                    repair_tasks=tasks,
                    generated_vp_ids=generated_vp_ids,
                    regenerate=regenerate,
                    assemble=assemble,
                    ask_human=ask_human,
                    round_number=round_number,
                )
        except VerificationCancelled:
            _write_back_other_logs(buffer)
            raise
        except Exception as exc:  # noqa: BLE001
            # 覆盖校验自己坏了，不能让这一轮搁浅：原来的任务表照用，
            # 原因写进日志。
            _write_back_other_logs(buffer)
            print(
                f"[Repair] round {round_number}: "
                f"repair_coverage_check_failed ({exc})"
            )
            return tasks
        _write_back_other_logs(buffer)

        added = [
            str(task_id) for task_id in outcome.regenerated_task_ids
        ]
        if added:
            print(
                f"[Repair] round {round_number}: "
                f"repair_coverage_regenerated added={added}"
            )
        print(
            f"[Repair] round {round_number}: "
            f"repair_coverage_hitl_raised={list(outcome.hitl_raised)}"
        )
        return list(outcome.repair_tasks)

    def _gate_regenerated_contents(
        self,
        contents: List[Dict[str, Any]],
        round_number: int,
        plan_intent: Optional[List[str]],
    ) -> List[Dict[str, Any]]:
        """The regenerated rows that may become repair tasks.

        2026-10-23 的意图门禁（``apply_intent_gate``）对**补生成**出来
        的那批内容同样成立：首批的行过了门禁，补出来的那批不能不过 ——
        否则门禁被绕开一次，而补出来的那批照样会变成修复任务被执行。

        The gate is best-effort by contract, exactly as it is for the
        first batch: a broken gate keeps every row rather than losing the
        round's repair work, and a conflict is a WARNING — never an
        error.

        Parameters
        ----------
        contents:
            The rows the regeneration produced.
        round_number:
            The round they belong to — it names the conflict in the log.
        plan_intent:
            The plan's own constraints.  ``None`` means the plan states
            none, which is not the same as "every path is forbidden".

        Returns
        -------
        The rows that survived the gate, in their original order.
        """
        if not contents:
            return []
        try:
            kept, conflicts = apply_intent_gate(
                contents, list(plan_intent or []),
            )
        except Exception as gate_exc:  # noqa: BLE001
            # Same contract as the first batch: a broken gate keeps every
            # row.  Losing the round's repair work over a broken check is
            # the outcome this codebase has fought hardest against.
            print(
                f"[Repair] round {round_number}: intent gate failed on the "
                f"regenerated rows, keeping every one of them ({gate_exc})"
            )
            return list(contents)
        for conflict in conflicts:
            vp_id = str(conflict.get("vp_id") or "")
            constraint = str(conflict.get("constraint") or "")
            reason = str(conflict.get("reason") or "")
            logged = False
            logger = getattr(self, "logger", None)
            if logger is not None:
                try:
                    logger.warning(
                        "repair_intent_conflict",
                        f"regenerated repair content for "
                        f"{vp_id or '(unknown VP)'} crosses the plan's own "
                        f"constraint ({constraint}) — dropped "
                        f"(round {round_number})",
                        data={
                            "plan_id": self.plan_dir.name,
                            "round": round_number,
                            "vp_id": vp_id,
                            "constraint": constraint,
                            "reason": reason,
                        },
                    )
                    logged = True
                except Exception as log_exc:  # noqa: BLE001
                    print(
                        f"[Repair] WARNING: repair_intent_conflict could "
                        f"not be logged ({log_exc})"
                    )
            if not logged:
                print(
                    f"[Repair] WARNING: repair_intent_conflict — "
                    f"{vp_id or '(unknown VP)'} 被意图门禁拦下（补生成） — "
                    f"{reason or constraint}"
                )
        return list(kept)

    def _open_decision_for(self, plan_id: str, vp_id: str) -> bool:
        """Whether an open question about this point is already waiting.

        "Open" is the pair of states the verification loop waits on
        (``pending`` / ``paused``): a question nobody answered yet.
        A settled question — answered, defaulted, expired, unroutable —
        is not open, so the next round may ask again.
        """
        from hitl.models import DecisionStatus
        from hitl.service import list_decisions

        open_statuses = (
            DecisionStatus.PENDING.value,
            DecisionStatus.PAUSED.value,
        )
        try:
            decisions = list_decisions(plan_id)
        except Exception as exc:  # noqa: BLE001 — the store may be gone
            self._log_audit(
                "verification_out_of_scope_decision_lookup_failed",
                f"the open questions about {vp_id} could not be read: "
                f"{type(exc).__name__}: {exc}",
                data={"plan_id": plan_id, "vp_id": vp_id},
            )
            return False
        return any(
            decision.status in open_statuses
            and str(getattr(decision, "vp_id", "") or "") == vp_id
            for decision in decisions
        )

    def _waiting_for_a_human_answer(self) -> bool:
        """Whether this plan has a question that is still waiting.

        2026-11-06. "Waiting for a human" is a fact about the
        **questions**, not about the machine's road: the repair budget can
        be spent without a single question having reached anybody — the
        question may even have been settled ``unroutable``, because the
        plan's outlet names nobody who can be asked.

        So the answer is read from the store: a decision in one of the
        two states the verification loop waits on (``pending`` /
        ``paused``) means somebody has a question in front of them.  A
        settled question — answered, defaulted, unroutable — is nobody's
        problem any more.

        A store that cannot be read answers **False** and says so in a
        warning: the round must not claim that somebody is waiting for
        an answer it cannot see.
        """
        from hitl.models import DecisionStatus
        from hitl.service import list_decisions

        waiting_statuses = (
            DecisionStatus.PENDING.value,
            DecisionStatus.PAUSED.value,
        )
        try:
            decisions = list_decisions(self.plan_dir.name)
        except Exception as exc:  # noqa: BLE001 — the store may be gone
            logger.warning(
                "[verification] the waiting questions of plan %s could not "
                "be read: %s: %s",
                self.plan_dir.name, type(exc).__name__, exc,
            )
            try:
                self._log_audit(
                    "verification_waiting_decision_lookup_failed",
                    f"the waiting questions could not be read: "
                    f"{type(exc).__name__}: {exc}",
                    data={"plan_id": self.plan_dir.name},
                )
            except Exception:  # noqa: BLE001
                pass
            return False
        return any(
            _decision_status_value(decision) in waiting_statuses
            for decision in decisions
        )

    def _plan_has_terminal_decision(
        self, plan_id: str, round_number: int,
    ) -> bool:
        """Whether this plan has already been asked what happens next.

        The terminal question is about the **plan**, not about one point
        (``vp_id=None``), so the point-keyed check
        (:meth:`_open_decision_for`) cannot see it: with that check
        alone, every entry into the terminal branch wrote a new row and
        the person who answers it got the same question once per round.
        The point-keyed check is not turned on for this question — it
        would read every point-less question as one question and swallow
        the ones that are not this one. This is the plan-level check
        the terminal branch needs, and it looks for a question the
        verification side asked **about the plan**: ``source ==
        "verification"`` and no point attached.

        A plan may not be asked again when

        * the question is still **open** (``pending`` / ``paused``) —
          somebody may still be answering it, and a second copy of the
          same question is a second thing to answer; or
        * the question was already recorded **for this round** — one
          round asks the plan once, whatever became of the first one.

        A question that was answered, or that fell back to its default,
        is a question the plan already has the answer to: a later round
        that walks the machine's road out again asks a new one. A
        question that was ``unroutable`` is one nobody was ever asked
        (``verification_loop._wait_for_open_verification_decisions``
        calls it "one nobody was ever asked, and it blocks nothing"), so
        a later round asks again — the same rule the point-keyed check
        follows.

        2026-11-06（轮次号 ≠ 轮次实例）："这一轮已经问过了"里的**这一轮**，
        指的是**这一次尝试**（轮次实例），不是**这个轮次号**。轮次号可以
        退回（``reset_rounds`` 把计数拨回 1），而决策行留在表里不动 ——
        于是上一次尝试留下的 round-1 决策会**永久**挡住新的 round-1 终局
        问题（实证：2026-11-06 17:42:37 ``pdt-backend.log`` 的
        ``verification_terminal_decision_already_asked: … the round 1 asks
        once``）。

        判据因此从"轮次号相等"改成**时刻**：同号的那条决策，只有
        ``created_at`` **晚于本轮起点**（:meth:`_round_instance_started_at`）
        才算"这一轮问的"。早于起点 → 它是上一次尝试留下的，不挡这一轮。
        起点拿不到（文件缺失/坏了，内存里也没有）→ 保守：**照旧挡住**。
        决策自己的 ``created_at`` 缺失/坏了 → 同样保守：照旧挡住。
        """
        from hitl.models import DecisionStatus
        from hitl.service import list_decisions

        open_statuses = (
            DecisionStatus.PENDING.value,
            DecisionStatus.PAUSED.value,
        )
        try:
            decisions = list_decisions(plan_id)
        except Exception as exc:  # noqa: BLE001 — the store may be gone
            self._log_audit(
                "verification_terminal_decision_lookup_failed",
                f"the plan's terminal questions could not be read: "
                f"{type(exc).__name__}: {exc}",
                data={"plan_id": plan_id, "round": round_number},
            )
            return False
        # 2026-11-06: 本轮起点只在**真的要比时刻**时才需要，所以它在
        # 第一次遇到同号决策时才读 —— 一次读盘，读不到就是 ``None``
        # （保守）。
        round_started_at: Optional[datetime] = None
        round_started_at_read = False
        for decision in decisions:
            if str(getattr(decision, "source", "") or "") != (
                VERIFICATION_DECISION_SOURCE
            ):
                continue
            if str(getattr(decision, "vp_id", "") or ""):
                # A question about a point is not this question.
                continue
            if str(getattr(decision, "status", "") or "") in open_statuses:
                return True
            decision_round = getattr(decision, "round", None)
            if decision_round is None:
                continue
            try:
                same_round = int(decision_round) == int(round_number)
            except (TypeError, ValueError):
                same_round = False
            if same_round:
                if not round_started_at_read:
                    round_started_at = self._round_instance_started_at(
                        round_number,
                    )
                    round_started_at_read = True
                if round_started_at is not None:
                    created_at = _parse_utc_timestamp(
                        getattr(decision, "created_at", None)
                    )
                    if created_at is not None and created_at < round_started_at:
                        # 这条决策是**本轮开工之前**写的 → 它属于上一次
                        # 尝试（同一个轮次号），不挡这一轮。
                        continue
                return True
        return False

    def _round_instance_started_at(
        self, round_number: Any,
    ) -> Optional[datetime]:
        """When this **round instance** started — aware UTC, or ``None``.

        2026-11-06（轮次号 ≠ 轮次实例）：轮次号可以退回
        （``reset_rounds`` 把计数拨回 1），而"第几轮"要区分的是**这一次
        尝试**。判据是**时刻**：上一次尝试留下的东西不该算到这一次头上。

        起点是**现成的**，本方法不另造一套：

        * ``verification_agent.Orchestrator._record_round_started_at``
          在轮次开工时把它写到
          ``<plan_dir>/vp_write_scope/rounds/round-<n>.started``（中途重启
          后端时文件还在 → 起点沿用原来那个）；
        * ``verification_agent.Orchestrator._clear_round_started_at`` 在轮次
          收尾时把那个文件删掉 —— 于是同一个轮次号的**下一次尝试**会拿到
          **新的**起点。

        两条路读**同一个**值（``_record_round_started_at`` 返回的就是它写
        下去的那一串）：

        * **盘上的标记文件** —— 轮次还在跑的时候它在那儿；
        * **agent 内存里的起点** —— 轮次方法返回时标记文件**已经被删掉**
          （``run_full_verification`` 的 ``finally``），而终局决策是在轮次
          **之后**判的：只读文件的话，这条判读永远拿不到起点，于是永远
          保守阻断 —— 那个修复就等于没修。内存里那份是同一个值，轮次号
          对得上才认（不是这一轮的那份不算）。

        两条都拿不到 → ``None``，调用方保持**保守**的老行为。
        """
        try:
            number = int(round_number)
        except (TypeError, ValueError):
            return None

        marker = Path(self.plan_dir) / "vp_write_scope" / "rounds" / (
            f"round-{number}.started"
        )
        try:
            raw = marker.read_text(encoding="utf-8").strip()
        except Exception:  # noqa: BLE001 — 缺失/读不动/坏编码都不致命
            raw = ""
        started = _parse_utc_timestamp(raw)
        if started is not None:
            return started

        # 文件已经没了（轮次收尾把它删了）→ 读内存里那一份。
        agent = getattr(self, "verification_agent", None)
        if agent is None:
            return None
        try:
            agent_round = int(getattr(agent, "_current_round", 0) or 0)
        except (TypeError, ValueError):
            return None
        if agent_round != number:
            # 不是这一轮的那份起点 —— 不认（认了就是拿上一轮的起点当这一轮
            # 的，比没有起点更坏）。
            return None
        return _parse_utc_timestamp(
            getattr(agent, "_round_started_at", None)
        )

    def _terminal_decision_question(
        self, report, round_number, failed_vp_ids, repair_task_count=0,
        stop_reason: str = "repair_execution_failed",
        archive_moment: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """The question the terminal branch puts to a human.

        A terminal branch that cannot repair its way out stops and asks
        a human how to proceed.  The question carries **facts**, not an
        adjective: which round stopped, that it stopped for
        ``stop_reason``, how many repair tasks were produced, and which
        verification points failed with which verdict.  A human asked
        "the plan failed, what now?" cannot answer without going and
        reading the report; a human asked this can.

        ``stop_reason`` is the **real** reason the round stopped
        (2026-11-06).  It used to be the hard-coded
        ``repair_execution_failed``, which was the root-cause chain's
        own reason; with the chain deleted the round stops for other
        reasons (the same failure repeated after the repair budget was
        spent), and a question that names the wrong reason is a
        question about something that did not happen.

        When the failure scene has been **analysed** — the judge read
        it and said what it means — the question is the **decision
        card**: what has to be decided, the options on the table, the
        advice and where the full report lives.  The card is bounded by
        :data:`verification.terminal_analysis.TERMINAL_BRIEF_MAX_CHARS`
        characters and
        :data:`verification.terminal_analysis.TERMINAL_BRIEF_MAX_LINES`
        lines: a person **answers** the question, and nobody answers a
        document.  The facts say what happened; the card says what to
        decide about it.  The recommendation is written **in the
        question** — and it is also the answer the question falls back
        to when nobody replies: a round nobody answered follows the
        judgement the agent was given.  The **options** stay the
        orchestrator's: the judge recommends one of them, it does not
        get to invent a third.

        The analysis is optional, and its absence is **not** invisible.
        The judge is a model call, and a model call that fails must not
        stop a human from being asked something they can answer — so
        when there is no analysis the question is the **fallback
        card**: the same decision shape as the analysis card, with the
        failed points written out by hand instead of by a model.

        The bare sentence of facts it used to be is not good enough
        (2026-11-08): it named the failed checks and nothing else —
        not which point, not what it was checking, not what came
        back — and it did not say that the analysis was missing, so a
        reader could not tell "nothing is known" from "the analysis is
        on its way".  The fallback card names every failed point and
        says **why** there is no analysis.

        Why there is no analysis is one of two things, and the two ask
        the reader different questions:

        * ``analysis_empty`` — there was no answer to judge at all (the
          call raised, or the answer was not JSON);
        * ``analysis_rejected:<reason>`` — there was an answer and it
          did not hold the contract; ``<reason>`` names the check that
          refused it.

        The reason travels in the payload (:attr:`analysis_error`) as
        well as on the card, so the round's own record says why it has
        no analysis to read.

        Parameters
        ----------
        report:
            The verification report the round produced.  Read through
            :meth:`_report_failure_entries`, so the same two result
            lists the failed-id collection walks are the ones read here.
        round_number:
            Which round of the verification loop stopped.
        failed_vp_ids:
            The verification points that failed.
        repair_task_count:
            How many repair tasks the round produced.  The terminal
            branch builds none by construction, so ``0`` is the factual
            value and not a placeholder; the parameter exists so a
            caller whose branch does produce tasks can pass the real
            count.
        stop_reason:
            Why the round stopped — the machine-facing code the state
            machine's vocabulary knows.  It is what the question says
            the round stopped *for*, and what the archive and the
            analysis are recorded under.
        archive_moment:
            The clock reading the round's archive is stamped with.
            ``None`` means "now".  The card quotes the path of the
            archive **before** the archive is written, so a caller that
            writes the archive itself hands the same reading to
            :func:`verification.terminal_decision_session.save_round_archive`
            and the path on the card is the path the archive lands on.

        Returns:
            The question, the answers on the table, the answer to fall
            back to, the path of the round's archive and the reason
            there is no analysis — the five things the caller reads.
            Never ``None``: the decision is created either way.
        """
        # The imports are local on purpose, for the same reason
        # :meth:`_terminal_judge_for`'s is: ``verification.terminal_analysis``
        # is a module of its own and the orchestrator is the one that
        # reaches for it, so keeping the import inside the method leaves
        # the two modules unable to drift into an import cycle.  The
        # session module is reached for the same reason: the card names
        # the archive's path, and the archive module owns that path.
        from verification import terminal_decision_session as session_file
        from verification.terminal_analysis import (
            ANALYSIS_ERROR_EMPTY,
            ANALYSIS_ERROR_REJECTED,
            render_brief,
            render_fallback_brief,
            validate_analysis_with_reason,
        )

        verdicts: Dict[str, str] = {}
        for entry in self._report_failure_entries(report):
            vp_id = str(entry.get("id") or "")
            if not vp_id:
                continue
            # ``_report_failure_entries`` 的契约是「最新在前」：top-level 结果
            # 在前，上一轮快照在后。setdefault 保住第一份，别让旧快照覆盖
            # 本轮已经给出的 verdict。
            verdicts.setdefault(
                vp_id,
                str(entry.get("status") or entry.get("verdict") or "unknown"),
            )
        ordered = sorted({str(v) for v in failed_vp_ids})
        reported = ", ".join(
            f"{v}={verdicts.get(v, 'unknown')}" for v in ordered
        ) or "none"
        question = (
            f"verification round {int(round_number)} stopped with "
            f"{str(stop_reason)}: {int(repair_task_count)} repair task(s) "
            f"were generated; failed checks: {reported}. Choose how to proceed."
        )
        # The card quotes the archive's path, and the card is put to the
        # human **before** the archive is written — so the path cannot
        # be read back from the write.  It is computed instead, from the
        # same round number and the same clock reading the write will
        # use.  Nothing is written here: the path is a fact about the
        # round, not a side effect of asking.
        report_path = session_file.round_archive_path(
            self.plan_dir, round_number, now=archive_moment,
        )
        # The analysis is what the failure scene **means**, read by the
        # judge; the sentence above is what **happened**.  When the
        # analysis is there it is the question; when it is not, the
        # fallback card is — the same decision shape, with the failed
        # points written out by hand.
        analysis = self._terminal_analysis(
            report, round_number, failed_vp_ids, repair_task_count,
            stop_reason=stop_reason,
        )
        # ``analysis_error`` is why there is no analysis to read.  It
        # stays empty for a round that has one, and says which of the
        # two ways of having none this round had otherwise.
        analysis_error = ""
        card = ""
        if isinstance(analysis, Mapping):
            card = render_brief(
                analysis,
                plan_id=self.plan_dir.name,
                round_number=int(round_number),
                failed_point_ids=ordered,
                report_path=str(report_path),
            )
            if not card:
                # The answer is not one the analysis card can render.
                # The reason is the check that refused it — the judge's
                # own reason says nothing here, because an answer that
                # never held the contract was never judged.
                _, reason = validate_analysis_with_reason(analysis)
                analysis_error = (
                    ANALYSIS_ERROR_REJECTED + reason
                    if reason else ANALYSIS_ERROR_EMPTY
                )
                # The orchestrator's own record of the round says the
                # same thing the card says: an answer that does not
                # hold the contract was **refused**, and the reason it
                # was refused is the check that refused it.
                self._terminal_last_analysis_error = analysis_error
        else:
            # There was no answer at all.  The judge says which way it
            # was none — the call raised, or the answer was not JSON.
            analysis_error = (
                self._terminal_last_analysis_error or ANALYSIS_ERROR_EMPTY
            )
        # The answer the question falls back to when nobody replies is
        # the judge's own recommendation whenever the round has one:
        # the agent read the failure scene and said what it means, and
        # an unattended round follows the judgement it was given rather
        # than a constant that ignores it.
        #
        # The condition is "there is an analysis **and** it rendered":
        # ``card`` is still the **analysis** card at this point — it is
        # replaced by the fallback card further down — so a truthy
        # ``card`` means the judge produced a reading that held the
        # contract.  A round with no analysis at all (the fallback
        # card) carries no recommendation to follow, so it falls back
        # to the conservative constant.
        default_option = TERMINAL_DEFAULT_OPTION
        if isinstance(analysis, Mapping) and card:
            recommendation = analysis.get("recommendation")
            if recommendation in TERMINAL_OPTIONS:
                default_option = recommendation
        if not card:
            card = render_fallback_brief(
                plan_id=self.plan_dir.name,
                round_number=int(round_number),
                stop_reason=str(stop_reason),
                points=self._terminal_fallback_points(report, ordered),
                report_path=str(report_path),
                analysis_error=analysis_error,
            )
        if card:
            question = card
        return {
            "question": question,
            "options": list(TERMINAL_OPTIONS),
            "default_option": default_option,
            "report_path": str(report_path),
            "analysis_error": analysis_error,
        }

    def _terminal_fallback_points(
        self, report: Dict[str, Any], failed_vp_ids: Any,
    ) -> List[Dict[str, str]]:
        """The failed points as the fallback card reads them.

        One record per failed point, carrying exactly four keys: the
        point's ``id``, its ``status``, its ``title`` and the
        ``actual_result`` — what actually came back.

        The **status** is read the way
        :meth:`_terminal_entry_status` reads it: the entry's own
        status, its verdict when it carries no status of its own,
        upper-cased and stripped.  The card writes it next to the id,
        and a card that said ``VP-3 failed`` in one place and
        ``VP-3 FAILED`` in another would hold two vocabularies.

        The **title** comes from the plan when the plan knows it and
        from the report when it does not — the order
        :meth:`_terminal_failed_points` uses, for the same reason: the
        plan is where the criterion was written down, and the report
        only knows how the run went.

        A point the report says nothing about still gets a record: the
        id and an empty status say that a point failed and that nothing
        is known about it, which is a fact about the record rather
        than a guess.

        A point with no title or no actual result leaves that part of
        the line empty — the rest of the line is still worth reading,
        and nothing here raises.
        """
        if not failed_vp_ids:
            return []
        entries = self._terminal_entries_by_id(report)
        definitions = self._verification_point_definitions()
        # 2026-12-13 (third review): a deviating point's own entry says
        # ``PASSED`` and carries ``actual_result: ok`` — so the card and
        # the CPEA archive read "VP-022 PASSED … ok" for a point that is
        # in the **failure** list.  The list was right (the deviation is
        # a failure) and the text was wrong.
        #
        # So the deviation's own words are used for a deviating point —
        # its type as the status, its description (and severity) as the
        # result — from the same source
        # (:meth:`_terminal_failed_points` reads the same records).
        deviations: Dict[str, List[Dict[str, Any]]] = {}
        for dev in self._deviation_entries(report):
            vp_id = str(dev.get("vp_id") or "").strip()
            if vp_id:
                deviations.setdefault(vp_id, []).append(dev)
        points: List[Dict[str, str]] = []
        for raw_id in failed_vp_ids:
            vp_id = str(raw_id or "").strip()
            if not vp_id:
                continue
            entry = entries.get(vp_id) or {}
            definition = definitions.get(vp_id) or {}
            devs = deviations.get(vp_id) or []
            status = self._terminal_entry_status(entry)
            actual_result = entry.get("actual_result")
            if devs:
                deviation_type = str(devs[0].get("deviation_type") or "").strip()
                if deviation_type:
                    status = deviation_type.upper()
                severity = str(devs[0].get("severity") or "").strip()
                description = " | ".join(
                    str(dev.get("description") or "").strip()
                    for dev in devs
                    if str(dev.get("description") or "").strip()
                )
                actual_result = (
                    f"{severity}: {description}" if severity else description
                )
            points.append({
                "id": vp_id,
                "status": status,
                "title": self._terminal_fallback_text(
                    definition.get("title") or entry.get("title"),
                ),
                "actual_result": self._terminal_fallback_text(actual_result),
            })
        return points

    @staticmethod
    def _terminal_fallback_text(value: Any) -> str:
        """One field of a fallback point, as the card writes it.

        A missing field is the empty string — the card leaves that part
        of the line out rather than writing ``None`` on a card a human
        reads.  A field that carries a list contributes its items joined
        by ``" | "``: one string, so the card reads it as prose rather
        than as a Python repr.
        """
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            parts: List[str] = []
            for item in value:
                if item is None:
                    continue
                text = str(item).strip()
                if text:
                    parts.append(text)
            return " | ".join(parts)
        if isinstance(value, str):
            return value.strip()
        return str(value).strip()

    def _terminal_entries_by_id(
        self, report: Dict[str, Any],
    ) -> Dict[str, Dict[str, Any]]:
        """The report's result entries, by verification point id.

        The **freshest** entry for a point wins.
        :meth:`_report_failure_entries` walks the top-level results
        before the last round's snapshot, so the first entry seen for an
        id is the newest reading of it — the same "最新在前" contract the
        verdict collection in :meth:`_terminal_decision_question` relies
        on.  A point that only appears in the snapshot is still found.

        A point whose entry carries no id is skipped: an entry without an
        id names nothing, and inventing a key for it would let two
        nameless entries collide.
        """
        entries: Dict[str, Dict[str, Any]] = {}
        for entry in self._report_failure_entries(report):
            vp_id = str(entry.get("id") or "").strip()
            if not vp_id:
                continue
            entries.setdefault(vp_id, entry)
        return entries

    @staticmethod
    def _terminal_entry_status(entry: Mapping[str, Any]) -> str:
        """The status one report entry reads as — the empty string if none.

        The reading order is the one
        :meth:`_terminal_decision_question` uses: the entry's ``status``
        first, and its ``verdict`` when it carries no status of its own.
        An entry that carries neither reads as ``""`` — a fact about the
        report rather than a guess, and a reading that counts as a
        failure (an empty status is not one of the non-failure
        statuses).

        The result is upper-cased and stripped, so ``"passed"`` and
        ``"PASSED "`` are the same reading.
        """
        if not isinstance(entry, Mapping):
            return ""
        status = entry.get("status")
        if isinstance(status, str) and status.strip():
            return status.strip().upper()
        verdict = entry.get("verdict")
        if isinstance(verdict, str) and verdict.strip():
            return verdict.strip().upper()
        return ""

    def _terminal_failed_vp_ids(
        self,
        report: Dict[str, Any],
        current_failed_ids: Any,
    ) -> List[str]:
        """The points the terminal branch calls failed.

        One source names the points, and it can name a point that has
        since passed:

        * ``current_failed_ids`` — the round's failed-id set, which
          :meth:`_extract_failed_ids` builds as the **union** of the
          top-level results and the last round's snapshot.  The
          snapshot is the older reading, so a point that failed last
          round and passed this round is still in it.

        The 2026-11-05 terminal decision is what this is about: its
        question read ``failed checks: VP-002=FAILED, ... VP-020=PASSED,
        VP-021=PASSED, ...`` — two points that had passed were listed
        as failures.

        So the set goes through **one gate**: a point whose newest
        reading (:meth:`_terminal_entries_by_id` — the freshest entry
        wins) is one of the non-failure statuses
        (:data:`_TERMINAL_NON_FAILURE_STATUSES`) is not a failure.
        Filtering only some of the sources would let a stale snapshot
        leak a passed point in through the failed-ids side.

        2026-11-06 (the root-cause chain is gone): the chain's own
        "blocked" points were a second source here.  The chain is
        deleted, so there is no second source: the round's own failed
        set is the whole list of what a human has to decide about.

        A point the report says nothing about is **kept**: no evidence
        of a pass is no reason to take it out of the list of what a
        human has to decide about.

        Returns the ids, sorted and without duplicates.
        """
        merged: Set[str] = set()
        for source in (current_failed_ids,):
            if not source:
                continue
            for raw_id in source:
                vp_id = str(raw_id or "").strip()
                if vp_id:
                    merged.add(vp_id)
        # 2026-12-12 (second review): the terminal list and the
        # orchestrator's own failure set must be the **same** set, so the
        # deviations are read through the one export
        # (:meth:`_deviation_entries`) and added here as well.  A
        # deviation is a failure of the deliverable even when the point's
        # own check passed — and a list that says "nothing failed" while
        # the round parked the plan is exactly the dead end this closes.
        #
        # 2026-12-13 (third review): the **counted** deviations
        # (:meth:`_counted_deviation_entries`) — a deviation about a
        # point the plan retired, or never defined, is not a failure of
        # the deliverable.  The FAILED side of this list already
        # subtracted the voided points; the deviation side did not, so
        # ``VP-999`` (a point no plan ever wrote down) landed in the
        # terminal card's list of failed points.
        deviation_ids: Set[str] = set()
        for dev in self._counted_deviation_entries(report):
            vp_id = str(dev.get("vp_id") or "").strip()
            if vp_id:
                deviation_ids.add(vp_id)
                merged.add(vp_id)
        if not merged:
            return []
        entries = (
            self._terminal_entries_by_id(report)
            if isinstance(report, dict) else {}
        )
        failed: List[str] = []
        for vp_id in sorted(merged):
            entry = entries.get(vp_id)
            if entry is None:
                # The report says nothing about this point: there is no
                # evidence that it passed, so it stays in the list.
                failed.append(vp_id)
                continue
            if vp_id in deviation_ids:
                # 2026-12-12 (second review): the point's newest entry
                # says PASSED, but the round found a requirement
                # deviation on it — so it IS a failure of the
                # deliverable, and the list must name it.  Filtering it
                # out here is what made the terminal question ask about
                # "no failed points" while the plan was parked for a
                # deviation.
                failed.append(vp_id)
                continue
            if self._terminal_entry_status(entry) in (
                _TERMINAL_NON_FAILURE_STATUSES
            ):
                continue
            failed.append(vp_id)
        return failed

    @staticmethod
    def _terminal_reason_text(entry: Dict[str, Any]) -> str:
        """The verdict text of one report entry — the first thing it said.

        The report spreads the failure's own prose over several fields,
        and the order below is the order of how much each field says
        about the failure:

        * ``reason`` — the executor's own summary of the failure;
        * ``failure_reason`` / ``repair_failure_reason`` — what the
          failure was, and what a repair attempt could not fix;
        * ``actual_result`` / ``evidence`` — the run's own output;
        * ``message`` — the last resort.

        The **first** non-empty one wins: a point that says both
        ``reason`` and ``evidence`` said the reason first, and quoting
        the evidence instead would quote the run rather than the
        failure.

        A field that carries a list (the verdicts carry ``reasons``)
        contributes its items joined by ``" | "`` — one string, so the
        analysis prompt reads it as prose rather than as a Python repr.
        """
        if not isinstance(entry, dict):
            return ""
        for field in (
            "reason",
            "failure_reason",
            "repair_failure_reason",
            "actual_result",
            "evidence",
            "message",
        ):
            value = entry.get(field)
            if isinstance(value, (list, tuple)):
                parts: List[str] = []
                for item in value:
                    if item is None:
                        continue
                    text = str(item).strip()
                    if text:
                        parts.append(text)
                text = " | ".join(parts)
            elif value is None:
                text = ""
            else:
                text = str(value).strip()
            if text:
                return text
        return ""

    def _terminal_repeat_counts(
        self, report: Dict[str, Any], failed_vp_ids: List[str],
    ) -> Dict[str, int]:
        """How many rounds in a row each failed point failed this very way.

        The count comes from the loop's own same-cause counter
        (:attr:`_same_failure_counts`), keyed by the point **and** the
        failure class — the very key the counter itself uses, spelled by
        :func:`_decision_key_str`, so the analysis can never quote a
        count that belongs to a different failure than the one that
        repeated.

        A point the counter does not know reads ``0``, and so does a
        counter holding something that is not a number: the analysis must
        not quote a count it cannot vouch for.
        """
        entries = self._terminal_entries_by_id(report)
        counts: Dict[str, int] = {}
        for raw_id in failed_vp_ids or []:
            vp_id = str(raw_id).strip()
            if not vp_id:
                continue
            entry = entries.get(vp_id) or {}
            failure_class = self._failure_class_of_entry(vp_id, entry)
            recorded = self._same_failure_counts.get(
                _decision_key_str((vp_id, failure_class)), 0,
            )
            try:
                counts[vp_id] = int(recorded)
            except (TypeError, ValueError):
                counts[vp_id] = 0
        return counts

    def _terminal_failed_points(
        self, report: Dict[str, Any], failed_vp_ids: List[str],
    ) -> List[Dict[str, Any]]:
        """The facts the terminal analysis needs about every failed point.

        One record per failed point, carrying exactly six keys: what the
        point **asked for** (``title`` / ``expected_result``), how it
        **failed** (``failure_class`` / ``verdict``) and how long the
        same failure has been **repeating** (``consecutive_rounds``) —
        plus, since 2026-12-13, the **deviation marker**
        (``requirement_deviation`` / ``requirement_deviation_only`` /
        ``deviation_type`` / ``deviation_severity``), which the HITL
        terminal path reads back to build the repair tasks.

        The plan file wins over the report for the two fields that say
        what the point asked for: the plan is where the criterion was
        written down, and the report only knows how the run went.  When
        the plan cannot be read the report's own copy of the fields is
        used; when neither has one the field is the empty string — a
        fact about the record rather than a guess.

        A point the report says nothing about still gets a record: it
        is a point that failed, and the fact that nothing is known about
        it is part of what the analysis has to explain.
        """
        if not failed_vp_ids:
            return []
        entries = self._terminal_entries_by_id(report)
        definitions = self._verification_point_definitions()
        counts = self._terminal_repeat_counts(report, failed_vp_ids)
        # 2026-12-12 (second review): a deviating point's verdict text
        # is its **deviation**.  Its own entry says PASSED and carries
        # "ok", so the terminal analysis was told the point passed while
        # the plan was parked for it.
        deviations: Dict[str, Dict[str, Any]] = {}
        for dev in self._deviation_entries(report):
            vp_id = str(dev.get("vp_id") or "").strip()
            if vp_id and vp_id not in deviations:
                deviations[vp_id] = dev
        points: List[Dict[str, Any]] = []
        for raw_id in failed_vp_ids:
            vp_id = str(raw_id).strip()
            if not vp_id:
                continue
            entry = entries.get(vp_id) or {}
            definition = definitions.get(vp_id) or {}
            verdict = self._terminal_reason_text(entry)
            dev = deviations.get(vp_id)
            if dev is not None:
                description = str(dev.get("description") or "")
                if description and description not in verdict:
                    verdict = (
                        f"{verdict} | requirement deviation: {description}"
                        if verdict
                        else description
                    )
            # The entry's **own** class wins: a point the environment
            # gave up on is an ``infra`` failure even when it also
            # deviated.  Only when the entry names no class does the
            # deviation's class (deliverable_defect — or
            # criterion_defect for a point the plan never defined) take
            # over.
            failure_class = self._failure_class_of_entry(vp_id, entry)
            if dev is not None and not str(entry.get("failure_class") or ""):
                failure_class = str(dev.get("failure_class") or failure_class)
            points.append({
                "id": vp_id,
                "title": str(
                    definition.get("title") or entry.get("title") or ""
                ),
                "expected_result": str(
                    definition.get("expected_result")
                    or entry.get("expected_result")
                    or ""
                ),
                "failure_class": failure_class,
                "consecutive_rounds": counts.get(vp_id, 0),
                "verdict": verdict,
                # 2026-12-13 (third review): the deviation **marker**
                # travels with the point.
                #
                # This record is what the terminal decision writes to
                # disk, and the HITL terminal path reads it back to
                # build the repair tasks
                # (:func:`hitl.terminal_decision_port.failed_vps_from_record`).
                # The conversion used to copy only the id, the title,
                # the priority, the verdict and the class — so the
                # assembler could not tell a deviating point from an
                # ordinary one, fell back to the point's **own** (green)
                # command, and the task was skipped by the executor's
                # pre-flight: the deviation was never repaired.
                "requirement_deviation": dev is not None,
                # The deviation is the **only** reason this point is a
                # failure when its own verdict says so (a point whose
                # entry says FAILED failed on its own account — its
                # command is red and its gate stays exactly as it was).
                "requirement_deviation_only": (
                    dev is not None
                    and self._terminal_entry_status(entry) != "FAILED"
                ),
                "deviation_type": (
                    str(dev.get("deviation_type") or "") if dev is not None else ""
                ),
                "deviation_severity": (
                    str(dev.get("severity") or "") if dev is not None else ""
                ),
            })
        return points

    def _terminal_judge_for(self) -> Any:
        """The judge that reads the terminal round's failure scene.

        The judge is built on **first use**: it costs one model call and
        the terminal round is the rare case, so the common path must not
        pay for it.  When it is built it is built on the orchestrator's
        own coding tool — the same tool the verification path runs on.

        The import is local on purpose.  ``verification.terminal_analysis``
        is a module of its own and the orchestrator is the one that
        reaches for it; keeping the import inside the method leaves the
        two modules unable to drift into an import cycle.
        """
        if self._terminal_judge is None:
            from verification.terminal_analysis import TerminalDecisionJudge

            self._terminal_judge = TerminalDecisionJudge(
                coding_tool=self.coding_tool,
                # The working root travels with the judge: the tool
                # takes it as a required keyword, and the judge reads
                # the tree this round ran in.
                cwd=str(self.project_dir),
            )
        return self._terminal_judge

    def _terminal_deferred_count(self, report: Dict[str, Any]) -> int:
        """How many verification points this round did not run.

        **Only** ``DEFERRED`` is "not executed": the gate deferred the
        point, so it neither passed nor failed.  The other terminal
        statuses are not "did not run":

        * ``SKIPPED`` and ``SPLIT`` are terminal **successes**
          (``verification_executor._TERMINAL_SUCCESS_STATUSES``) — the
          point is done and counts as done;
        * ``BLOCKED`` is a **failure** (``bucket_for_status`` puts it in
          the failed bucket) — the point could not be judged, which is
          exactly what the analysis has to explain.

        The count is per verification point: the same point recorded in
        two of the report's result lists counts once.
        """
        if not isinstance(report, dict):
            return 0
        entries: List[Dict[str, Any]] = list(
            self._report_failure_entries(report)
        )
        for field in ("results", "verification_points"):
            container = report.get(field)
            if isinstance(container, (list, tuple)):
                entries.extend(e for e in container if isinstance(e, dict))
        deferred: Set[str] = set()
        for entry in entries:
            status = str(entry.get("status") or "").strip().upper()
            if status != "DEFERRED":
                continue
            vp_id = str(entry.get("id") or "").strip()
            if not vp_id:
                # An entry without an id names no point; counting it
                # would count something nobody can name.
                continue
            deferred.add(vp_id)
        return len(deferred)

    def _terminal_analysis(
        self,
        report: Dict[str, Any],
        round_number: int,
        failed_vp_ids: List[str],
        repair_task_count: int = 0,
        stop_reason: str = "repair_execution_failed",
    ) -> Optional[Dict[str, Any]]:
        """What the terminal round's failure scene means — or ``None``.

        The terminal branch asks a human what happens next.  The question
        carries the facts; this is the **reading** of them: the judge is
        handed the whole scene — the plan, the round, why the round
        stopped, how many repair tasks it produced, how many points were
        deferred, and which points failed with which facts — and answers
        with what the failure means and which of the three actions it
        recommends.

        The judge is also handed **where to look** (``plan_dir`` and
        ``project_dir``, 2026-11-06): it may read the chain record, the
        root-cause reports, the repair tasks and the code itself, so the
        answer can say *why* the framework could not iterate instead of
        repeating the summary back.

        The answer is **optional by construction**.  The judge is a model
        call: it may raise, or answer with something that is not an
        answer.  Neither may keep the human from being asked — a missing
        analysis is a question without an analysis attached, while an
        exception raised here would swallow the question itself.  So
        both degrade to ``None``.

        What the call produced **besides** the answer is kept too: the
        session the answer came out of
        (:attr:`_terminal_last_session_id`) and the answer itself
        (:attr:`_terminal_last_analysis`).  The decision's sidecar file
        carries both (see :meth:`_record_terminal_decision_session`), so
        without them the round's reading of its own failure is lost the
        moment the round ends.  Both start empty on every call: a
        session id left over from an earlier analysis names a
        *previous* conversation, and writing that next to this round's
        decision would point at the wrong session.

        **Why** the answer is missing is kept as well
        (:attr:`_terminal_last_analysis_error`), 2026-11-08: the judge
        names the reason — ``analysis_empty`` when there was no answer to
        judge, ``analysis_rejected:<reason>`` when the answer was
        refused — and the orchestrator carries it over.  A card that
        replaces the analysis has to say *why* there is nothing to read;
        without the reason the human is asked a question whose silence
        they cannot interpret.
        """
        self._terminal_last_session_id = None
        self._terminal_last_analysis = None
        from verification.terminal_analysis import ANALYSIS_ERROR_EMPTY

        self._terminal_last_analysis_error = ANALYSIS_ERROR_EMPTY
        judge = None
        try:
            judge = self._terminal_judge_for()
            answer = judge.analyze(
                plan_id=self.plan_dir.name,
                round_number=int(round_number),
                stop_reason=str(stop_reason),
                repair_task_count=int(repair_task_count),
                deferred_count=self._terminal_deferred_count(report),
                failed_points=self._terminal_failed_points(
                    report, failed_vp_ids,
                ),
                # 2026-11-06: the judge investigates on its own now, so
                # it is told where the records are.  Without these two
                # paths its only source is the summary above, and the
                # summary cannot answer "why did the chain stop here?".
                plan_dir=str(self.plan_dir),
                project_dir=str(self.project_dir),
            )
        except Exception as exc:  # noqa: BLE001 — the question still goes out
            self._log_audit(
                "verification_terminal_analysis_failed",
                f"the terminal round's failure scene could not be "
                f"analysed: {type(exc).__name__}: {exc}",
                data={
                    "plan_id": self.plan_dir.name,
                    "round": round_number,
                },
            )
            self._terminal_last_session_id = self._terminal_session_id_of(judge)
            return None
        # The session the answer came out of is kept even when the
        # answer is unusable: it was produced inside a session, and
        # re-asking inside that session is what makes sense.
        self._terminal_last_session_id = self._terminal_session_id_of(judge)
        # 2026-11-08: so is the reason the answer is missing — the
        # judge names it, the orchestrator carries it over, and the card
        # that replaces the analysis can say *why* there is nothing to
        # read.  A judge that cannot be asked (an old one, a fake in a
        # test) has no reason to give, so it reads as "no analysis".
        reason = self._terminal_analysis_error_of(judge)
        if not isinstance(answer, Mapping):
            self._terminal_last_analysis_error = (
                reason or ANALYSIS_ERROR_EMPTY
            )
            self._log_audit(
                "verification_terminal_analysis_unusable",
                "the terminal round's analysis was not an answer — "
                "the question goes out without it",
                data={
                    "plan_id": self.plan_dir.name,
                    "round": round_number,
                },
            )
            return None
        analysis = dict(answer)
        self._terminal_last_analysis = analysis
        self._terminal_last_analysis_error = reason
        return analysis

    @staticmethod
    def _terminal_analysis_error_of(judge: Any) -> str:
        """Why the judge's answer is missing — as the judge says it.

        The judge keeps the reason on itself
        (:attr:`TerminalDecisionJudge.last_analysis_error`): ``""``
        when the answer holds the contract, ``analysis_empty`` when there
        was no answer to judge, and ``analysis_rejected:<reason>`` when
        the answer was refused.

        A judge that does not keep a reason — an old one, a fake in a
        test — simply has none to report: nothing here raises, and the
        reason reads as "there was no analysis", which is what a round
        that produced no analysis can honestly say.
        """
        from verification.terminal_analysis import ANALYSIS_ERROR_EMPTY

        if judge is None:
            return ANALYSIS_ERROR_EMPTY
        value = getattr(judge, "last_analysis_error", None)
        if not isinstance(value, str):
            return ANALYSIS_ERROR_EMPTY
        return value.strip()

    @staticmethod
    def _terminal_session_id_of(judge: Any) -> Optional[str]:
        """The session the judge's last call ran in — ``None`` when unknown.

        A judge that does not keep sessions (an old one, a fake in a
        test) simply has no id to report; nothing here raises.  An empty
        id reads as no id: a session named by nothing is not a session.
        """
        if judge is None:
            return None
        value = getattr(judge, "last_session_id", None)
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _record_terminal_decision_session(
        self,
        *,
        decision_id: str,
        analysis: Optional[Dict[str, Any]],
        report: Dict[str, Any],
        round_number: int,
        failed_vp_ids: List[str],
        stop_reason: str = "repair_execution_failed",
        stuck_evidence: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Optional[Path]:
        """Write the terminal decision's session and analysis to the sidecar.

        The decision itself lives in the state database — it is the row
        the verification loop waits on and the answer lands in.  What the
        row cannot hold is the **session** the analysis came out of and
        the **analysis** itself: neither is a decision field, and giving
        them columns would change the decision storage schema, which
        this work does not do (arch decision point 8).  So they travel
        in a sidecar file next to the plan
        (``verification.terminal_decision_session``), together with the
        failed points the analysis was read against (arch decision
        point 2 — the failure scene belongs with the analysis).

        Three boundaries, all of them about not losing the round:

        * **No decision, no record.**  A decision id of ``""`` means no
          question was created, and a record that names no decision
          belongs to nothing.  Nothing is written.
        * **No session is not no analysis.**  A round whose judge
          produced no session id still writes the analysis in full: the
          context is worth having even when the conversation cannot be
          resumed.
        * **A write that fails is a fact, not a failed round** (arch
          decision point 5).  The decision was created and the question
          went out before this is called; a sidecar that could not be
          written is reported and the round carries on.

        Only the sidecar is written: nothing here touches ``state.db``
        and nothing here changes the ``plan_decisions`` table.

        Parameters
        ----------
        decision_id:
            The decision the question was created as.
        analysis:
            The analysis the question carries, or ``None`` when there
            was none.
        report:
            The round's report — read for the failed points.
        round_number:
            Which round stopped.
        failed_vp_ids:
            The verification points that failed.

        Returns
        -------
        The path the record was written to, or ``None`` when there was
        no decision to record or the write failed.
        """
        # The import is local on purpose, for the same reason
        # :meth:`_terminal_analysis`'s is: the sidecar is a module of
        # its own and the orchestrator is the one that reaches for it,
        # so keeping the import inside the method leaves the two
        # modules unable to drift into an import cycle.
        from verification import terminal_decision_session as session_file

        decision = str(decision_id or "").strip()
        if not decision:
            # No question was created — there is nothing to attach a
            # session to, so nothing is written.
            return None

        try:
            record = session_file.build_record(
                decision_id=decision,
                plan_id=self.plan_dir.name,
                analysis=analysis,
                session_id=self._terminal_last_session_id,
                failed_points=self._terminal_failed_points(
                    report, failed_vp_ids,
                ),
                stop_reason=str(stop_reason),
                round_number=int(round_number),
            )
            # ``build_record`` normalises a missing analysis to an empty
            # context so the key's type never changes.  The record this
            # orchestrator writes keeps the analysis **as it was given**:
            # "there was no analysis" is ``null``, not an empty context
            # that reads like "the analysis found nothing".
            record["analysis"] = analysis
            # 2026-12-06: the termination's own evidence travels with the
            # record.  ``build_record`` keeps a fixed key set, so the
            # evidence is added here rather than by changing that
            # module's contract.
            record["stuck_evidence"] = [
                dict(item) for item in stuck_evidence or []
            ]
            return session_file.save(self.plan_dir, record)
        except Exception as exc:  # noqa: BLE001 — the decision stands
            print(
                f"[Verification] the terminal decision's session record "
                f"could not be written ({type(exc).__name__}: {exc}) — "
                f"the decision itself still stands"
            )
            return None

    def _save_terminal_cpea_archive(
        self,
        *,
        round_number: int,
        stop_reason: str,
        question: str,
        options: List[str],
        default_option: str,
        analysis: Optional[Dict[str, Any]],
        decision_id: str,
        failed_vp_ids: List[str],
        failed_point_details: Optional[List[Dict[str, str]]] = None,
        analysis_error: str = "",
        now: Optional[datetime] = None,
        stuck_evidence: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Optional[Path]:
        """Archive this round's terminal analysis — best effort.

        The analysis is a model call that already happened: it cannot be
        reproduced later, and two rounds of the same plan each have their
        own.  The sidecar next to the plan cannot keep them (one file
        per plan, the next round overwrites it), and the "already asked"
        branch wrote the analysis nowhere at all — so every terminal
        round writes its **own** pair of files under
        ``<plan_dir>/reports/``.

        **A write that fails is not a failed round** (arch decision
        point 5).  The decision was created and the question went out
        before this is called; an archive that could not be written is
        reported in the audit and the round carries on.

        Only files are written: nothing here touches ``state.db``,
        changes a table or a column, and nothing here changes who was
        asked, what was asked or what the round concluded.

        The ``.md`` half is drawn by the **question's own** renderer, so
        the archive and the question say the same thing about the same
        round — and an analysis the renderer refuses (one that is not
        one) is refused here too: the archive keeps the question's
        factual sentence instead of five sections the human was never
        shown.  The renderer lives in a module the archive module may
        not import, so it is drawn here and handed over.

        Parameters
        ----------
        round_number:
            Which round stopped.
        stop_reason:
            Why the round stopped.
        question:
            The question the round put to a human.
        options:
            The answers the question offered.
        default_option:
            The answer the question falls back to when nobody replies.
        analysis:
            The analysis the round produced, or ``None``.
        decision_id:
            The decision the question became — empty when nobody was
            asked.
        failed_vp_ids:
            The verification points that failed.
        failed_point_details:
            The failed points' **detail** — one record per failed point,
            carrying its ``id``, ``status``, ``title`` and
            ``actual_result``.

            The ids say *which* points failed and nothing about *what*
            they were.  The card the human was shown names a few of them
            and sends the reader to the report for the rest (arch
            decision point 2), so the report keeps the whole failure
            scene — one line per point in the ``.md``, one record per
            point in the ``.json``.
        analysis_error:
            **Why there is no analysis** — ``analysis_empty``, or
            ``analysis_rejected:<reason>``; empty when the round had
            one.  The card said this already; the archive says it too,
            because the card is a chat message and the archive is the
            round's own record.
        now:
            The clock reading the archive's file names are stamped with.
            ``None`` means "now".  The card quotes the archive's path
            **before** the archive is written, so the branch hands the
            same reading to the question and to this method: the path on
            the card is then the path the archive lands on, even when
            the two straddle a second boundary.

        Returns
        -------
        The path of the archive's ``.md`` file, or ``None`` when
        nothing could be written.
        """
        # The imports are local on purpose, for the same reason
        # :meth:`_record_terminal_decision_session`'s is: the archive
        # is a module of its own and the orchestrator is the one that
        # reaches for it, so keeping the import inside the method
        # leaves the two modules unable to drift into an import cycle.
        from verification import terminal_decision_session as session_file
        from verification.terminal_analysis import render_analysis

        # The archive's body is drawn by the **question's own**
        # renderer, so the archive and the question say the same thing
        # about the same round — and an analysis the renderer refuses
        # (one that is not one) is refused here too: the archive keeps
        # the question's factual sentence instead of five sections the
        # human was never shown.  The renderer lives in a module the
        # archive module may not import (it imports the standard
        # library only, a pinned property), so it is drawn here and
        # handed over.
        rendered = render_analysis(analysis) if isinstance(analysis, Mapping) else ""

        try:
            written = session_file.save_round_archive(
                self.plan_dir,
                round_number=round_number,
                stop_reason=stop_reason,
                question=question,
                options=list(options or []),
                default_option=default_option,
                analysis=analysis,
                decision_id=str(decision_id or ""),
                failed_vp_ids=list(failed_vp_ids or []),
                rendered=rendered,
                analysis_error=str(analysis_error or ""),
                failed_point_details=failed_point_details,
                now=now,
                stuck_evidence=stuck_evidence,
            )
        except Exception as exc:  # noqa: BLE001 — the round stands
            self._log_audit(
                "verification_terminal_cpea_archive_failed",
                f"the terminal round's analysis could not be archived "
                f"({type(exc).__name__}: {exc}) — the round carries on",
                data={
                    "plan_id": self.plan_dir.name,
                    "round": round_number,
                },
            )
            return None
        if written is None:
            self._log_audit(
                "verification_terminal_cpea_archive_failed",
                f"the terminal round's analysis could not be archived — "
                f"the round carries on",
                data={
                    "plan_id": self.plan_dir.name,
                    "round": round_number,
                },
            )
        return written

    def _read_verification_plan(self) -> Optional[Dict[str, Any]]:
        """The verification plan file's payload — ``None`` when it cannot be read.

        Two facts a caller must not confuse:

        * ``None`` — the file is missing, unreadable, malformed, or does
          not hold a plan object. The plan's wishes are **unknown**.
        * a payload that declares no verification point — the plan is
          readable but asks for nothing.

        The distinction matters wherever the *report* is compared against
        the *plan* (2026-10-25, VP-031): an unreadable plan must never be
        read as "the plan asks for nothing", and a plan that declares no
        point must never be read as "every point in the report is
        undefined" — that reading would void a whole round's failures and
        pass a plan whose criteria were never written down (the boundary
        ``e394a52`` established).
        """
        path = Path(self.plan_dir) / "verification_plan.json"
        try:
            with path.open("r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        return payload

    def _verification_point_definitions(self) -> Dict[str, Dict[str, Any]]:
        """The verification plan's points, by id.

        The plan is the only place that knows what a point *asked for*
        (its title, expected result, verification method and test
        command) — the report only knows how it went.

        2026-12-13 (third review): the plan is parsed **once per plan
        state**.  The file was re-read on every call — the triage asks
        once per verification point, the failure-set builders ask again,
        the deviation export asks once more — so a big plan was parsed
        dozens of times per round.

        The cache key is the plan file's own identity (size + mtime in
        nanoseconds), so a plan that changes is read again.  A missing or
        unreadable plan caches as "no points", and is re-read when the
        file appears.
        """
        key = self._verification_plan_cache_key()
        # ``getattr`` with the sentinel: an orchestrator that was built
        # without ``__init__`` (the tests do that) has no cache yet, and
        # must not be asked for one.
        if key == getattr(self, "_plan_definitions_cache_key", _PLAN_CACHE_UNSET):
            return dict(getattr(self, "_plan_definitions_cache", {}))
        payload = self._read_verification_plan()
        definitions = (
            {} if payload is None else self._verification_points_of(payload)
        )
        self._plan_definitions_cache = definitions
        self._plan_definitions_cache_key = key
        return dict(definitions)

    def _verification_plan_cache_key(self) -> Any:
        """The plan file's identity — what makes the parsed plan stale.

        ``None`` when the file cannot be stat'ed at all (no plan yet):
        the caller then re-reads every time, which is correct — there is
        nothing to be stale about.
        """
        try:
            stat = (Path(self.plan_dir) / "verification_plan.json").stat()
        except (OSError, TypeError, ValueError):
            return None
        return (stat.st_size, stat.st_mtime_ns)

    def _verification_points_of(
        self, payload: Dict[str, Any],
    ) -> Dict[str, Dict[str, Any]]:
        """The plan payload's points, by id."""
        points = payload.get("verification_points") or []
        definitions: Dict[str, Dict[str, Any]] = {}
        for point in points:
            if not isinstance(point, dict):
                continue
            vp_id = str(point.get("id") or "").strip()
            if vp_id:
                definitions[vp_id] = point
        return definitions

    def _obsolete_vp_ids(self) -> Set[str]:
        """The points the plan itself retired.

        A point the plan marked ``obsolete`` — or gave an
        ``obsolete_reason`` — is a criterion the plan no longer
        requires: the executor skips such a point
        (:meth:`verification_executor.VerificationExecutor._build_items_from_plan`),
        because running a check the plan dropped would manufacture a
        failure for something nobody asked for.

        The only trace left of such a point in a round is the
        **report** entry that still lists it as FAILED — the round that
        retired it is the round that saw it fail. Left alone, that
        entry produces a repair task for a judgement nobody can
        satisfy, and it feeds the same-cause counter, so a criterion
        that is already gone ends the chain with "the same failure,
        again".

        The predicate reads the **plan file's** points
        (``verification_points`` — the agent schema), not the
        executor's converted list: the conversion
        (:meth:`verification_agent.VerificationAgent._convert_plan_to_executor_schema`)
        forwards ``obsolete`` but drops ``obsolete_reason``, and a
        reason alone is enough to retire a point.
        """
        retired: Set[str] = set()
        for vp_id, point in self._verification_point_definitions().items():
            reason = str(point.get(OBSOLETE_REASON_FIELD) or "").strip()
            if point.get(OBSOLETE_FIELD) or reason:
                retired.add(vp_id)
        return retired

    def _undefined_vp_ids(self, report: Dict[str, Any]) -> Set[str]:
        """The points the report failed but the plan never defined.

        The twin of :meth:`_obsolete_vp_ids`, for the other way a
        criterion can be gone: the plan **retired** a point (it says so
        with ``obsolete`` / ``obsolete_reason``), or the plan **never
        wrote the point down at all**. The retired-point rule can only
        reach the first — a point the plan never defined cannot be marked
        retired, so the report's FAILED entry for it survives every round,
        is counted as a failure every round, and produces a repair task
        for a judgement nobody can satisfy (``VP-031``, 2026-10-25).

        A point with an id but no criterion is a broken *criterion*, not a
        broken deliverable: nothing in the plan says what "passing" would
        mean, so no rework of the deliverable can satisfy it. The
        executor must not invent one, and the plan's owner has to void it
        or write its criterion down.

        **The two ways of not knowing are kept apart** — and both void
        nothing:

        * the plan file is missing / unreadable / malformed → the plan's
          wishes are unknown, and an unknown plan cannot say that a point
          is undefined. "The plan does not ask for it" and "we could not
          read what the plan asks for" are different facts.
        * the plan is readable but declares no verification point → a
          plan that never wrote a criterion down cannot have one voided
          by the judge, and the round must not pass on the strength of an
          empty plan (the boundary ``e394a52`` established).

        The classification is not invented here: an undefined point is
        ``criterion_defect`` by the explicit mapping in
        :data:`verification.failure_triage.SIGNAL_CLASSES`
        (``vp_definition_missing``) — the same criterion the dispatch
        guard (:func:`verification_agent.vp_dispatch_gaps`) and the repair
        gate use.
        """
        # 2026-12-13 (third review): the plan is read through the **cached**
        # accessor, so the round reads it once and not once per question.
        # The two answers are the same by construction: an unreadable
        # plan and a plan that declares no point both void nothing.
        definitions = self._verification_point_definitions()
        if not definitions:
            # The plan could not be read, or it declares no point at
            # all: nothing is voided.
            return set()
        failed_ids = self._extract_failed_ids(report)
        # The ids are compared as the plan spells them (``str`` + stripped)
        # — the same spelling :meth:`_obsolete_vp_ids` uses for the plan's
        # own ids, so the void sets and the failure count talk about the
        # same points.
        return {
            str(vp_id).strip() for vp_id in failed_ids
            if str(vp_id).strip() and str(vp_id).strip() not in definitions
        }

    def _deviations_for(
        self, vp_id: str, report: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """**Every** requirement deviation of this point in this round.

        2026-12-12 (second review).  The one export's per-point view:
        :meth:`_deviation_entries` reads the report, this picks the
        point's deviations out of it.

        2026-12-13 (third review): **all** of them, not the first one.
        The per-point view used to stop at the first match, so a point
        with two deviations was classified on one of them: the triage
        judge was handed the first deviation's text and nothing about
        the second, and the failure history recorded one failure where
        the report held two.  A point can carry several deviations —
        the report says "this point deviates from the requirement" once
        per deviation, and each one names a different thing the
        deliverable got wrong.
        """
        target = str(vp_id or "").strip()
        if not target:
            return []
        return [
            dev for dev in self._deviation_entries(report)
            if str(dev.get("vp_id") or "").strip() == target
        ]

    def _deviation_for(
        self, vp_id: str, report: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """This point's **first** requirement deviation — or ``None``.

        Kept for the callers that want one record (the class of the
        point's failure).  The triage payload and the failure history
        read :meth:`_deviations_for` instead, because they must see
        every deviation of the point.
        """
        deviations = self._deviations_for(vp_id, report)
        return deviations[0] if deviations else None

    def _triage_vp_payload(self, vp_id: str, report: Dict[str, Any]) -> Dict[str, Any]:
        """The verification point as the judge should see it.

        The judge's prompt reads the point's *definition* (title,
        expected result, verification method, test command) and may only
        quote from its *recorded failure* (actual result, evidence). The
        definition comes from ``verification_plan.json`` and the
        recorded failure from the report — the two halves of what the
        judge is allowed to know.

        2026-12-12 (second review): a **requirement deviation** is the
        recorded failure of a point whose own check passed, so the
        payload has to carry it.  Before this, the judge was handed
        ``status: PASSED, actual_result: ok`` — the point's own passing
        verdict — and the deviation's text nowhere at all.  The judge
        was asked to classify a failure it could not read, and every
        quote it produced had to come from the word "ok".

        So for a deviating point the payload says so explicitly:
        ``requirement_deviation`` is ``True``, the deviation's
        ``description`` / ``type`` / ``severity`` travel under their own
        names, and the description is folded into ``actual_result`` —
        the field the judge is allowed to quote from.
        """
        payload: Dict[str, Any] = {"id": vp_id}
        definition = self._verification_point_definitions().get(vp_id)
        if definition:
            payload.update(definition)
        for entry in self._report_failure_entries(report):
            if str(entry.get("id") or "").strip() != vp_id:
                continue
            payload.update(entry)
            break
        devs = self._deviations_for(vp_id, report)
        if not devs:
            return payload
        descriptions = [
            str(dev.get("description") or "").strip() for dev in devs
        ]
        descriptions = [text for text in descriptions if text]
        evidences = [
            str(dev.get("evidence") or "").strip() for dev in devs
        ]
        evidences = [text for text in evidences if text]
        payload["requirement_deviation"] = True
        # 2026-12-13 (third review): **every** deviation of the point
        # travels in the payload.  The per-point view used to stop at
        # the first one, so the judge was asked to classify a failure
        # it could only read half of.
        payload["deviation"] = " | ".join(descriptions)
        payload["deviation_type"] = " | ".join(
            str(dev.get("deviation_type") or "").strip() for dev in devs
        )
        payload["deviation_severity"] = " | ".join(
            str(dev.get("severity") or "").strip() for dev in devs
        )
        payload["deviation_evidence"] = " | ".join(evidences)
        for description in descriptions:
            current = str(payload.get("actual_result") or "")
            if description not in current:
                payload["actual_result"] = (
                    f"{current} | requirement deviation: {description}"
                    if current
                    else description
                )
        for deviation_evidence in evidences:
            current_evidence = str(payload.get("evidence") or "")
            if deviation_evidence not in current_evidence:
                payload["evidence"] = (
                    f"{current_evidence} | requirement deviation: "
                    f"{deviation_evidence}"
                    if current_evidence
                    else deviation_evidence
                )
        failure_class = str(devs[0].get("failure_class") or "")
        if failure_class and not str(payload.get("failure_class") or ""):
            # The entry's **own** class wins: a point the environment
            # gave up on is an ``infra`` failure even when it also
            # deviated.  Only when the entry names no class does the
            # deviation's class take over.
            payload["failure_class"] = failure_class
        return payload

    def _triage_failure_history(
        self, vp_id: str, report: Dict[str, Any], round_number: int,
    ) -> List[Dict[str, Any]]:
        """The recorded failures of one point — this round included.

        The stored history holds the *previous* rounds (this round's
        entries are merged further down, after the loop-control
        decision), so the current round's record is appended here: the
        judge has to see the failure it is asked to classify.

        2026-12-12 (second review): a deviating point's recorded
        failure is the **deviation**.  Its own entry says ``PASSED``
        and carries ``actual_result: ok``, so appending that verbatim
        gave the judge a "failure" whose whole text was the word "ok" —
        and the judge's quote had to be copied from it.  The deviation's
        description (and its evidence) is therefore the text that goes
        in, for a point that deviated.
        """
        history: List[Dict[str, Any]] = [
            dict(entry)
            for entry in (self._failure_history.get(vp_id) or [])
            if isinstance(entry, dict)
        ]
        devs = self._deviations_for(vp_id, report)
        for entry in self._report_failure_entries(report):
            if str(entry.get("id") or "").strip() != vp_id:
                continue
            record = {
                "round": round_number,
                "actual_result": str(entry.get("actual_result", "") or ""),
                "evidence": str(entry.get("evidence", "") or ""),
                "failure_class": str(entry.get("failure_class", "") or ""),
            }
            # 2026-12-13 (third review): **every** deviation of the point
            # goes in, not only the first one — the history is what the
            # next round's judge reads about this point's failures.
            for dev in devs:
                description = str(dev.get("description") or "")
                deviation_evidence = str(dev.get("evidence") or "")
                if description and description not in record["actual_result"]:
                    record["actual_result"] = (
                        f"{record['actual_result']} | requirement deviation: "
                        f"{description}"
                        if record["actual_result"]
                        else description
                    )
                if deviation_evidence and (
                    deviation_evidence not in record["evidence"]
                ):
                    record["evidence"] = (
                        f"{record['evidence']} | requirement deviation: "
                        f"{deviation_evidence}"
                        if record["evidence"]
                        else deviation_evidence
                    )
            if devs:
                failure_class = str(devs[0].get("failure_class") or "")
                if failure_class and not record["failure_class"]:
                    # The entry's own class wins (see
                    # :meth:`_triage_vp_payload`).
                    record["failure_class"] = failure_class
            history.append(record)
            break
        return history

    def _log_audit(
        self, event: str, message: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """One structured line about the audit — never a reason to fail a round.

        Two loggers may be reachable: the injected ``self.logger`` (a
        structured logger that takes the event name and the payload as
        separate arguments) and the module logger (always present, but
        a plain :mod:`logging` logger that takes one format string).
        They are called in their own dialect, because the structured
        one cannot be called the stdlib way without losing the payload.

        Before this existed the orchestrator wrote its audit lines
        through ``self.logger`` only — an attribute nothing ever
        assigns — so every one of those lines was dropped on the floor.
        The module logger is the floor that is never missing.
        """
        payload = dict(data or {})
        for target in (getattr(self, "logger", None), logger):
            if target is None:
                continue
            try:
                if isinstance(target, logging.Logger):
                    target.warning(
                        "%s: %s", event, message,
                        extra={"event": event, "data": payload},
                    )
                else:
                    target.warning(event, message, data=payload)
                return
            except Exception:
                continue

    def _log_triage(self, vp_id: str, failure_class: str, message: str) -> None:
        """One log line about the triage — never a reason to fail a round."""
        self._log_audit(
            "verification_same_failure_triage",
            f"same-failure triage for {vp_id}: {message}",
            data={
                "plan_id": getattr(self.plan_dir, "name", "?"),
                "vp_id": vp_id,
                "failure_class": failure_class,
            },
        )

    def classify_cycle(
        self,
        key: Tuple[str, str],
        report: Dict[str, Any],
        round_number: int,
    ) -> Dict[str, Any]:
        """Ask the judge what the stuck failure *is*, and decide.

        One call, one answer, and the answer decides:

        * **A criterion defect with a usable replacement** → the
          criterion is replaced on disk (the broken one is obsoleted, a
          new one is added) and the loop continues with the new
          criterion. The replacement is only used when it checks at
          least as much as the criterion it replaces. The counter for
          that failure is voided: the criterion is new, so the failure
          is new too.
        * **A criterion defect without a replacement** → the loop
          stops: no amount of rework can satisfy a broken check, and
          nobody said what the check should be, so a human has to fix
          the criterion.
        * **A criterion defect whose replacement was refused** → the
          criterion stays broken, so the loop stops too (2026-11-06).
        * **Anything else** → the loop stops (2026-11-06). The triage
          only runs **at** the cap, so this branch already means the
          repair budget is spent; the root-cause chain that used to
          escalate a repeated failure is gone, and voiding the
          same-cause counter here is how the same failure would be
          repaired over and over.
        * **A triage that malfunctioned** → the loop does *not* stop:
          the provider blew up, the answer was unreadable, or the quote
          it carried could not be verified. None of that is a
          statement about the failure, so the repair path gets its
          chance and the counter is left alone.
        * **A triage that ran and could not characterise the failure**
          → the loop stops with a structured reason: the loop cannot
          tell what to do with the failure, so a human has to look.

        The verdict it returns is *structured* — it names the point, the
        failure class and the triage's own words — because a human is
        the one who has to act on it. The machine-facing code travels
        with it (see :class:`TriageStopReason`): the state machine's
        vocabulary is a closed set of strings, and the chain-ending
        decision turns on the code, not on the verdict.

        Returns:
            ``{"should_stop": bool, "stop_reason": dict | None,
            "reason": str, "void_counter": bool}``. ``reason`` is the
            precise code of this verdict (the triage's own conclusion);
            the *coarse* one — "the chain converged" — is the code the
            reason carries to the state machine.
        """
        vp_id, failure_class = key
        try:
            judge = self._triage_judge_for()
            conclusion = judge.judge(
                vp=self._triage_vp_payload(vp_id, report),
                failure_history=self._triage_failure_history(
                    vp_id, report, round_number,
                ),
                round_number=round_number,
            )
        except Exception as exc:  # noqa: BLE001 — a broken judge is not a verdict
            self._log_triage(
                vp_id, failure_class, f"judge failed: {type(exc).__name__}: {exc}",
            )
            return {
                "should_stop": False,
                "stop_reason": None,
                "reason": REASON_TRIAGE_UNAVAILABLE,
                "void_counter": False,
            }

        parsed = _read_triage_conclusion(conclusion)
        if parsed is None:
            self._log_triage(
                vp_id, failure_class, "judge returned no usable conclusion",
            )
            return {
                "should_stop": False,
                "stop_reason": None,
                "reason": REASON_TRIAGE_UNAVAILABLE,
                "void_counter": False,
            }

        conclusive, concluded_class, rationale, available = parsed
        if not available:
            # 2026-10-23 (VP-019): the triage itself malfunctioned — the
            # provider blew up, the answer was unreadable, or the quote
            # it carried could not be verified against the recorded
            # failure. That is a statement about the triage, not about
            # the failure, so the loop must not stop on it: the repair
            # path gets its chance and the same-cause counter is left
            # alone. Stopping here would void a criterion over a triage
            # that never classified anything.
            self._log_triage(
                vp_id, failure_class, f"triage unavailable — {rationale}",
            )
            return {
                "should_stop": False,
                "stop_reason": None,
                "reason": REASON_TRIAGE_UNAVAILABLE,
                "void_counter": False,
            }

        if not conclusive:
            self._log_triage(vp_id, failure_class, "no conclusion — stopping")
            return {
                "should_stop": True,
                "stop_reason": {
                    "reason": STOP_REASON_NO_TRIAGE_CONCLUSION,
                    "vp_id": vp_id,
                    "failure_class": failure_class,
                    "triage_rationale": rationale,
                },
                "reason": STOP_REASON_NO_TRIAGE_CONCLUSION,
                "void_counter": False,
            }

        if concluded_class == CRITERION_DEFECT:
            # 2026-10-22 (criterion replacement): a broken criterion is
            # only a dead end when nobody knows what should replace it.
            # The judge is asked for exactly that, so the branch has
            # three outcomes, in this order:
            #
            # * the proposal was usable → the criterion is replaced on
            #   disk (the old one obsoleted, a new one added) and the
            #   loop continues with the new criterion;
            # * the proposal existed but could not be used (a weaker
            #   method, a write that failed) → the criterion stays, and
            #   the loop **stops** (2026-11-06: with the root-cause
            #   chain gone there is no other loop control for the
            #   point, so diverting here would repair the same failure
            #   over and over);
            # * no proposal at all → a human has to decide what the
            #   criterion should be, so the loop stops.
            outcome = self._apply_criterion_replacement(
                vp_id, conclusion, round_number=round_number,
            )
            if outcome.get("applied"):
                record = dict(outcome.get("record") or {})
                self._log_triage(
                    vp_id, failure_class,
                    f"criterion defect — replaced by {record['replaced_by']}",
                )
                return {
                    "should_stop": False,
                    "stop_reason": None,
                    "reason": REASON_CRITERION_REPLACED,
                    "void_counter": True,
                    "obsoleted_vp_ids": [str(vp_id)],
                    "criterion_replacement": record,
                }
            if _read_triage_replacement(conclusion) is None:
                self._log_triage(
                    vp_id, failure_class,
                    "criterion defect — no replacement proposed, stopping "
                    "for a human",
                )
                return {
                    "should_stop": True,
                    "stop_reason": {
                        "reason": STOP_REASON_CRITERION_DEFECT,
                        "vp_id": vp_id,
                        "failure_class": failure_class,
                        "triage_rationale": rationale,
                    },
                    "reason": STOP_REASON_CRITERION_DEFECT,
                    "void_counter": False,
                }
            # A proposal that could not be used: the criterion stays as
            # it is, and the failure is treated as a deliverable defect.
            #
            # 2026-10-23 (VP-020): the refusal is recorded, not just
            # survived. The reason travels with the round's decision, so
            # the operator can tell "the write failed" from "the
            # proposal checked less than the criterion it replaces" —
            # and the criterion is *not* treated as obsoleted, because
            # the plan on disk still says it is there.
            #
            # 2026-11-06 (the root-cause chain is gone): this branch used
            # to divert the failure into the repair path **and void the
            # same-cause counter** — a fresh budget for a failure that
            # had already spent its budget. With the chain deleted there
            # is no other loop control left for the point, so voiding
            # the counter here is how the loop repairs the same failure
            # forever. The branch now stops instead: the criterion stays
            # broken, the deliverable may be fine, and only a human can
            # say which of the two it is.
            rejected_reason = str(
                outcome.get("replacement_rejected_reason") or ""
            )
            self._log_triage(
                vp_id, failure_class,
                "criterion defect — replacement refused, the repair "
                "budget is spent — stopping for a human",
            )
            return {
                "should_stop": True,
                "stop_reason": {
                    "reason": STOP_REASON_MAX_ATTEMPTS,
                    "vp_id": vp_id,
                    "failure_class": failure_class,
                    "triage_rationale": rationale,
                    "criterion_replacement_refused": True,
                    "replacement_rejected_reason": rejected_reason,
                    "replacement_rejected_error": str(outcome.get("error") or ""),
                },
                "reason": DELIVERABLE_DEFECT,
                "void_counter": False,
                "replacement_rejected_reason": rejected_reason,
                "replacement_rejected_error": str(outcome.get("error") or ""),
            }

        # A deliverable defect (or a class the loop may retry / skip):
        # the failure is the work's own, and the work has already been
        # repaired twice.
        #
        # 2026-11-06 (the root-cause chain is gone): this branch used to
        # divert the failure into the repair path **and void the
        # same-cause counter** — the triage "decided what the failure
        # is", so the failure got a fresh budget. That was safe while
        # the root-cause chain was the thing that escalated a failure
        # that kept repeating; with the chain deleted there is no other
        # loop control, so voiding the counter is how the same failure
        # gets repaired over and over. The triage only runs **at** the
        # cap, so reaching this branch already means the budget is
        # spent: the loop stops here and a human is asked what happens
        # next.
        self._log_triage(
            vp_id, failure_class,
            f"{concluded_class} — the repair budget is spent, stopping "
            f"for a human",
        )
        return {
            "should_stop": True,
            "stop_reason": {
                "reason": STOP_REASON_MAX_ATTEMPTS,
                "vp_id": vp_id,
                "failure_class": failure_class,
                "triage_rationale": rationale,
            },
            "reason": concluded_class,
            "void_counter": False,
        }

    def _criterion_replacement_guard(
        self, candidate: Dict[str, Any], summary: Dict[str, Any],
    ) -> None:
        """The guard that runs on the candidate plan **before** it lands.

        Two rules, and both of them are about the plan not losing a
        criterion:

        1. **The replacement must be runnable.** A method the runner
           does not know produces a point that can never produce a
           verdict — a criterion that is checked by nobody. Such a
           replacement is dropped.
        2. **A dropped replacement revives the original.** The obsolete
           mark is withdrawn, because "the old criterion died" and "the
           new criterion was refused" cannot both be true: the plan has
           to keep the criterion it had rather than lose it.

        The summary is left describing what will actually be on disk —
        :func:`verification_plan_delta._prune_summary` prunes it further
        against the candidate, so an emptied summary means "nothing to
        write" and the plan file is not touched at all.
        """
        added = [
            entry for entry in summary.get("added") or []
            if isinstance(entry, dict)
        ]
        obsoleted = [
            entry for entry in summary.get("obsoleted") or []
            if isinstance(entry, dict)
        ]
        by_id = {
            str(vp.get("id")): vp
            for vp in candidate.get("verification_points") or []
            if isinstance(vp, dict)
        }

        if not added:
            # Nothing to add: the criterion must not die either.
            self._withdraw_obsolete_marks(candidate, obsoleted)
            summary["obsoleted"] = []
            return

        from verification_subagent import SUPPORTED_METHODS

        rejected = set()
        for entry in added:
            vp = by_id.get(str(entry.get("id")))
            if vp is None:
                continue
            method = str(vp.get("verification_method") or "")
            if method not in SUPPORTED_METHODS:
                rejected.add(str(entry.get("id")))
        if rejected:
            candidate["verification_points"] = [
                vp for vp in candidate.get("verification_points") or []
                if str(vp.get("id")) not in rejected
            ]
            summary["added"] = [
                entry for entry in summary.get("added") or []
                if str(entry.get("id")) not in rejected
            ]
            summary["rejected_by_guard"] = sorted(rejected)
            # The replacement is gone → the original criterion stays.
            self._withdraw_obsolete_marks(candidate, obsoleted)
            summary["obsoleted"] = []
            return

        # The replacement landed: name it in the obsolete reason, so the
        # plan alone answers "this criterion is gone — that one took its
        # place" (the audit chain the delta module asks for).
        replacement_id = str(added[0].get("id"))
        for entry in obsoleted:
            old = by_id.get(str(entry.get("id")))
            if old is None:
                continue
            reason = str(old.get(OBSOLETE_REASON_FIELD) or "").strip()
            old[OBSOLETE_REASON_FIELD] = (
                f"{reason} (replaced by {replacement_id})".strip()
            )

    @staticmethod
    def _withdraw_obsolete_marks(
        candidate: Dict[str, Any], obsoleted: List[Dict[str, Any]],
    ) -> None:
        """Take the obsolete mark back off the points a delta wanted to retire.

        The mark is what makes the executor skip a point, so a mark that
        survives without a replacement does not retire anything — it
        just hides a criterion that is still there and still failing.
        """
        ids = {str(entry.get("id")) for entry in obsoleted or []}
        if not ids:
            return
        for vp in candidate.get("verification_points") or []:
            if not isinstance(vp, dict):
                continue
            if str(vp.get("id")) not in ids:
                continue
            vp.pop(OBSOLETE_FIELD, None)
            vp.pop(OBSOLETE_REASON_FIELD, None)
            vp.pop(OBSOLETE_ROUND_FIELD, None)

    def _audit_plan_delta(
        self, event: str, vp_id: str, error: str,
        replacement_rejected_reason: str,
    ) -> None:
        """Write one plan-delta audit event where it cannot be lost.

        The decision this event records is one the operator has to be
        able to read afterwards: the criterion was **not** replaced, and
        why. It therefore goes to disk — the round's own audit trail
        (the verification agent's persistence, the same
        ``write_verification_point_log`` shape every other per-point
        event uses) and the plan's durable audit file, which does not
        depend on a round log being open.

        The event is filed under :data:`PLAN_DELTA_AUDIT_VP_ID`: it is
        about the plan, not about one check. The point whose criterion
        was to be replaced travels in the payload.

        Args:
            event: The event name (e.g. ``plan_delta_persist_failed``).
            vp_id: The point whose criterion was to be replaced.
            error: What went wrong, in words.
            replacement_rejected_reason: The machine-readable reason
                (e.g. ``persist_failed``).
        """
        payload = {
            "plan_id": getattr(self.plan_dir, "name", "?"),
            "replaced_vp_id": str(vp_id),
            "event": event,
            "error": error,
            "replacement_rejected_reason": replacement_rejected_reason,
        }
        # (1) The round's own audit trail — the same per-point event
        #     shape every other verification event uses.
        agent = getattr(self, "verification_agent", None)
        writer = getattr(agent, "_safe_log_freshness_event", None)
        if callable(writer):
            try:
                writer(PLAN_DELTA_AUDIT_VP_ID, event, dict(payload))
            except Exception:
                pass
        # (2) The plan's durable audit file — independent of an open
        #     round log, so the event cannot be lost because the round
        #     was not running.
        try:
            from verification_persistence import write_audit_event

            write_audit_event(
                self.plan_dir, PLAN_DELTA_AUDIT_VP_ID, event, dict(payload),
            )
        except Exception:
            pass
        # (3) The structured log line.
        self._log_audit(event, error, data=payload)

    def _refuse_replacement(
        self, vp_id: str, reason: str, error: str,
    ) -> Dict[str, Any]:
        """Record a refused replacement and say what it cost.

        A refusal is not a no-op: the criterion was supposed to be
        replaced and was not, so the refusal leaves an audit event on
        disk and a reason in the round's record. The plan itself is
        untouched — the refusal never claims a change that did not
        happen.

        Args:
            vp_id: The point whose criterion was to be replaced.
            reason: The machine-readable reason (see
                :data:`_REJECTION_EVENTS`).
            error: What went wrong, in words.

        Returns:
            The outcome the caller reads: nothing was written, and
            this is why.
        """
        event = _REJECTION_EVENTS.get(
            reason, EVENT_PLAN_DELTA_REPLACEMENT_REJECTED,
        )
        self._audit_plan_delta(event, vp_id, error, reason)
        self._log_triage(vp_id, CRITERION_DEFECT, f"replacement refused — {error}")
        return {
            "applied": False,
            "record": None,
            "replacement_rejected_reason": reason,
            "error": error,
        }

    def _apply_criterion_replacement(
        self,
        vp_id: str,
        conclusion: Any,
        expected_digest: Optional[str] = None,
        round_number: int = 0,
    ) -> Dict[str, Any]:
        """Replace a broken criterion with the one the triage proposed.

        The whole branch is one promise: **the disk and the verdict
        store must agree**. The plan file says the old criterion is
        obsolete and the new one replaced it; the verdict store records
        the same fact. Neither may claim something the other does not.

        The order is what makes that promise hold:

        1. the proposal is read and checked — a replacement that checks
           less than the criterion it replaces
           (:func:`verification.failure_triage.is_not_looser`) is
           refused, and a refused replacement touches **nothing**;
        2. the delta is applied to a copy and persisted atomically
           (:func:`verification_plan_delta.apply_delta_persisted`), so a
           failed write leaves the plan exactly as it was;
        3. only **after** the write succeeded is the OBSOLETE verdict
           appended — a verdict that outlives the change it describes
           would be worse than no verdict at all.

        A refusal at any step writes **nothing** and says why: the
        outcome carries ``replacement_rejected_reason`` and an audit
        event has landed on disk (see :meth:`_refuse_replacement`). The
        caller must then treat the failure as something else (see
        :meth:`classify_cycle`).

        Args:
            vp_id: The point whose criterion is broken.
            conclusion: The triage verdict (a
                :class:`verification.triage_agent.TriageConclusion` or a
                mapping carrying the same fields). Its ``replacement``
                is the proposal.
            expected_digest: The sha256 of the plan file the caller
                based its decision on. When it does not match the file
                on disk, the plan changed underneath and the
                replacement is refused rather than overwriting whoever
                wrote it.
            round_number: The round the replacement belongs to (written
                into the plan as ``obsoleted_round`` / ``added_round``).

        Returns:
            The outcome of the attempt: ``{"applied": bool, "record":
            dict | None, "replacement_rejected_reason": str, "error":
            str}``. On success ``record`` is the replacement's record
            — ``{"vp_id", "failure_class", "replaced_by"}`` — and the
            reason is empty; on a refusal ``record`` is ``None`` and
            the reason says why nothing was written.
        """
        replacement = _read_triage_replacement(conclusion)
        if not replacement:
            # Nothing was proposed, so nothing was refused: a human
            # has to say what the criterion should be.
            return {
                "applied": False,
                "record": None,
                "replacement_rejected_reason": "",
                "error": "the triage proposed no replacement",
            }

        plan_file = Path(self.plan_dir) / "verification_plan.json"
        try:
            raw = plan_file.read_bytes()
        except OSError as exc:
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_PERSIST_FAILED,
                f"the plan file could not be read: {exc}",
            )
        digest = hashlib.sha256(raw).hexdigest()
        if expected_digest is not None and expected_digest != digest:
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_PERSIST_FAILED,
                "the plan changed underneath the replacement",
            )
        try:
            plan_data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_PERSIST_FAILED,
                f"the plan file is not readable JSON: {exc}",
            )
        if not isinstance(plan_data, dict):
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_PERSIST_FAILED,
                "the plan file does not hold a plan object",
            )

        original = None
        for vp in plan_data.get("verification_points") or []:
            if isinstance(vp, dict) and str(vp.get("id")) == str(vp_id):
                original = vp
                break
        if original is None:
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_PERSIST_FAILED,
                "the point is not in the plan",
            )

        original_method = str(original.get("verification_method") or "")
        replacement_method = str(replacement.get("verification_method") or "")
        if not is_not_looser(original_method, replacement_method):
            # A weaker check is a rubber stamp. Refuse it and touch
            # nothing — the plan stays byte-for-byte what it was.
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_WEAKER_METHOD,
                f"{replacement_method!r} is not at least as strong as "
                f"{original_method!r}",
            )

        title = str(replacement.get("title") or "").strip()
        if not title:
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_INVALID_PROPOSAL,
                "the proposal carries no title",
            )

        rationale = ""
        if isinstance(conclusion, Mapping):
            rationale = str(conclusion.get("rationale") or "")
        else:
            rationale = str(getattr(conclusion, "rationale", "") or "")

        added_item: Dict[str, Any] = {
            "title": title,
            "verification_method": replacement_method,
            "reason": (
                f"replaces {vp_id} — the triage named the criterion broken"
                + (f": {rationale}" if rationale else "")
            ),
            REPLACEMENT_FOR_FIELD: str(vp_id),
        }
        # The replacement stands in for the same criterion, so it keeps
        # the criterion's place in the plan: the PRD criterion it
        # answers for, the phase it runs in, and the payload the runner
        # needs. Anything the proposal states wins; anything it leaves
        # out is inherited rather than invented.
        for key in ("related_prd_criteria", "verification_phase"):
            if key in replacement:
                added_item[key] = replacement[key]
            elif original.get(key) is not None:
                added_item[key] = original[key]
        for key in (
            "request", "assertions", "target_url", "timeout_seconds",
            "execution_group",
        ):
            if key in replacement:
                added_item[key] = replacement[key]

        delta = PlanDelta(
            added=[added_item],
            obsoleted=[{
                "id": str(vp_id),
                "reason": (
                    "criterion defect — the triage named this criterion "
                    "broken and proposed a replacement"
                ),
            }],
        )
        try:
            summary = apply_delta_persisted(
                plan_file, plan_data, delta, round_number,
                post_apply=self._criterion_replacement_guard,
                expected_digest=digest,
            )
        except PlanDeltaPersistError as exc:
            # The plan on disk is untouched; nothing may be claimed.
            # The failure is audited, because "the plan is unchanged"
            # is not the same as "nothing happened".
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_PERSIST_FAILED,
                f"the delta did not land: {exc}",
            )
        except Exception as exc:  # noqa: BLE001 — a failed delta is a refusal
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_PERSIST_FAILED,
                f"{type(exc).__name__}: {exc}",
            )

        if not summary.get("added") or not summary.get("obsoleted"):
            # The guard refused the replacement: the plan was not
            # written, so nothing may be claimed about it.
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_INVALID_PROPOSAL,
                "the guard rejected the new criterion",
            )
        obsoleted_id = str(summary["obsoleted"][0].get("id"))
        if obsoleted_id != str(vp_id):
            return self._refuse_replacement(
                vp_id, REPLACEMENT_REJECTED_PERSIST_FAILED,
                f"the delta obsoleted {obsoleted_id!r} instead of {vp_id!r}",
            )
        replaced_by = str(summary["added"][0].get("id"))

        # The plan file says it. Only now may the verdict store say it
        # too.
        verdict = {
            "vp_id": str(vp_id),
            "failure_class": CRITERION_DEFECT,
            "replaced_by": replaced_by,
        }
        if self.verif_repo is not None:
            try:
                self.verif_repo.append_verdict(self.plan_dir.name, verdict)
            except Exception as exc:  # noqa: BLE001 — best-effort record
                self._log_triage(
                    vp_id, CRITERION_DEFECT,
                    f"replacement landed but the verdict was not recorded: {exc}",
                )
        else:
            self._log_triage(
                vp_id, CRITERION_DEFECT,
                "replacement landed but there is no verdict store to "
                "record it in",
            )
        return {
            "applied": True,
            "record": dict(verdict),
            "replacement_rejected_reason": "",
            "error": "",
        }

    def _load_failure_history(self) -> Dict[str, List[Dict[str, Any]]]:
        """Per-VP failure history for this plan.

        Disk file (``verification_failure_history.json``) is
        authoritative once written — that is what makes the history
        survive the fresh orchestrator the auto-loop builds for every
        post-repair round. When the file is absent (a plan already
        mid-flight when this feature shipped), seed once from the
        accumulated ``plan_verification.verdicts`` list so the very next
        repair generation already knows how each VP failed before.
        """
        from verification import failure_history as _fh

        history = _fh.load(self.plan_dir)
        if history:
            return history
        verdicts = None
        try:
            if self.verif_repo is not None:
                # 2026-12-30: 账本（``verdicts()``）优先 —— 状态库的
                # ``verdicts`` 列从 v8 起是空的，只读它就种不出历史了。
                # 没有这个方法的仓库（worker 侧）退回 ``summary()``。
                ledger = getattr(self.verif_repo, "verdicts", None)
                if callable(ledger):
                    verdicts = ledger(self.plan_dir.name)
                if not verdicts:
                    summary = self.verif_repo.summary(self.plan_dir.name)
                    if isinstance(summary, dict):
                        verdicts = summary.get("verdicts")
        except Exception:
            verdicts = None
        if not verdicts:
            return {}
        seeded = _fh.seed_from_verdicts(verdicts)
        if seeded:
            print(
                f"[Orchestrator] seeded failure history from verdicts for "
                f"{len(seeded)} VP(s)"
            )
        return seeded

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start_verification_cycle(
        self,
        round_number: int = 1,
        force: bool = False,
        resume: bool = False,
        round_instance: int = 0,
    ) -> dict:
        """
        Start a new verification cycle.

        Args:
            round_number: Current verification round number (default: 1)
            force: If True, always re-run verification even if a report exists.
            resume: If True, skip the verdict-cache clear so already-PASSED
                VPs (per the on-disk ``verification-executor sidecar``
                verdict map) are filtered out by
                :meth:`BaseExecutor.run`'s ``completed_set`` check. The
                default ``False`` keeps the historic "always start from
                a clean slate" behaviour that protects against stale
                verdicts from a previous ``verification_plan.json``.
            round_instance: The round **instance** — this round's identity.
                The round number is not an identity (the counter can be
                reset back to 1, so the same number names two different
                rounds), so the caller hands the instance down and the
                round's own scope record, its verdicts and the reuse
                judgement all speak in it.
        """
        # 2026-11-06: the verifier provenance check is **not** the
        # root-cause chain's business — it answers "which copy of
        # ``verification_ci_runner`` would judge this round?".  It used
        # to hang off the chain's preflight; the chain is gone, so the
        # check moves here: the round's very first step, before the plan
        # enters ``verification_running`` and before a single
        # verification point runs.
        #
        # It never raises and never decides on its own: it only says
        # (out loud, in the plan's audit) that this round would be
        # graded by a copy of the runner the tree under test does not
        # carry.
        self._audit_verifier_provenance(
            self._verifier_provenance_preflight(),
        )

        # 2026-08-19 audit: the orchestrator's ``PlanState`` instance
        # is long-lived but its in-memory ``_state`` cache can drift
        # from the SQLite row whenever another writer (the ``/start``
        # handler, the auto-loop, ``begin_verification``) updates the
        # plan. Reload BEFORE every cycle so the cycle's
        # ``transition_to`` calls see the latest persisted phase and
        # do not raise ``Illegal transition`` (which the callers
        # silently swallow, leaving the plan stuck in
        # ``verification_running``).
        self.plan_state.reload()
        self._waiting_for_user = False
        current = self.plan_state.get_current_phase()
        if current in ("executing", "ready", "completed", "verification_repairing"):
            self.plan_state.transition_to("verification")
        # After a closed-out cycle (``verification_passed`` /
        # ``verification_failed`` / ``verification_loop_stopped`` /
        # the top-level ``failed`` / ``stopped`` / ``completed``
        # terminals) the orchestrator may want to re-run verification
        # from scratch — the user just confirmed a repair, hit
        # ``POST /api/verification/{id}/start`` after a previous run
        # crashed mid-round, or a manual force-verify is in flight.
        # ``transition_to`` refuses terminals by design (they are the
        # canonical end states), so we call ``force_set_phase`` to
        # drop back to ``verification`` and let the next line advance
        # into ``verification_running``.
        #
        # The security boundary is preserved at the plan_state layer
        # (no edge from ``verification_passed`` to ``completed``); the
        # orchestrator simply chooses to leave the terminal before
        # crossing that boundary. The dispatcher only treats a plan
        # as truly closed when the orchestrator writes a fresh
        # ``verification_passed`` afterwards; an intermediate
        # ``force_set_phase("verification")`` round-trip is fine.
        #
        # 2026-09-07 fix: previously only the three ``verification_*``
        # terminals were force_set back to ``verification``. A plan
        # whose previous run crashed mid-round and left
        # ``current_phase=failed`` (the general-purpose terminal, not
        # the verification-specific one) would then hit the direct
        # ``transition_to("verification_running")`` below and raise
        # ``Illegal transition from 'failed' to 'verification_running'``,
        # which the caller silently swallows and strands the plan.
        # Widening the catch-all to all terminal phases here is safe
        # because the routing CAS at the ``/start`` HTTP entry already
        # vetted that this call is a legitimate re-entry (source
        # stages include ``terminal_failed``, ``terminal_done``,
        # ``verification_idle``, ``verification_passed``,
        # ``verification_failed``, ``verification_loop_stopped``).
        if current in (
            "verification_passed",
            "verification_failed",
            "verification_loop_stopped",
            "completed",
            "failed",
            "stopped",
        ):
            self.plan_state.force_set_phase("verification")
        # verification_rerunning -> verification_running directly (skip verification phase)
        self.plan_state.transition_to("verification_running")

        # 2026-12-21 (PRD decision point 0 / VP-027 migration): the round
        # has ONE authority -- ``plan_verification.round`` -- and the
        # caller that NAMES the round is the one that writes it.  This
        # cycle runs the round the caller named, so that round is what
        # the authority must carry while it runs.
        #
        # It used to be written by nobody on this path: the counter was
        # advanced by the REPAIR path (``start_repair_execution``), so
        # while round 2 ran, the authority still described round 1.  Every
        # derivation that reads the counter (``_resolve_start_round``:
        # "the next round is the counter plus one") then answered about
        # the round BEFORE the one in flight, and the round a caller
        # named was a round the authority had never heard of.
        #
        # The write is MONOTONIC: a placeholder round -- the signature's
        # default of 1 -- must not write a higher counter down.  Lowering
        # it would erase rounds the plan has already spent, which is the
        # very defect this authority was introduced to end.
        _current_round = int(self.plan_state.get_verification_round() or 0)
        if int(round_number) > _current_round:
            self.plan_state.set_verification_round(int(round_number))

        # Short-circuit: if the plan has no actionable tasks, there is
        # nothing to verify. Returning a passed report immediately prevents
        # the verification pipeline from burning LLM tokens / hanging on VPs
        # that only make sense when real tasks exist. This keeps empty-task
        # boundary tests fast and deterministic.
        tasks_file = self.plan_dir / "tasks.json"
        if tasks_file.exists():
            try:
                tasks_data = json.loads(tasks_file.read_text(encoding="utf-8"))
                tasks = tasks_data.get("tasks") if isinstance(tasks_data, dict) else tasks_data
                if not tasks:
                    self.plan_state.verification_passed()
                    return {
                        "overall_status": "PASSED",
                        "verification_results": [],
                        "requirement_deviations": [],
                        "summary": "tasks.json is empty; no tasks to verify.",
                        "execution_profile": {"mode": "short_circuit_empty_tasks"},
                    }
            except Exception:
                # Corrupt tasks.json is not fatal; fall through to normal
                # verification so any issues are surfaced as verification failures.
                pass

        try:
            # NOTE: run_full_verification() doesn't accept a force kwarg in this version.
            # The "force" semantics is already handled at the API layer (manual-verification
            # loop always runs all 3 rounds when force=True). Drop the kwarg here.
            #
            # 2026-07-19: ``resume`` plumbs through to the agent which
            # then skips the "clear verdict cache" guard. That lets
            # :meth:`BaseExecutor.run` filter out VPs whose
            # ``_completed_items`` is already populated from the
            # verdict cache (see base_executor.py:344). The default
            # False preserves the historic "always re-run" safety
            # net for first-time starts; the orchestrator flips it to
            # True when resuming a mid-run cycle so we don't burn
            # LLM tokens re-running VPs whose verdicts are already
            # cached on disk.
            #
            # 2026-09-08: snapshot the previous round's
            # ``verification_results`` into ``rounds[N-1]`` and clear
            # the top-level ``verification_results`` so the Feishu
            # card doesn't show stale FAILED entries from a prior
            # round while round N is running. This is the single-line
            # fix for the VP-034 stale-data bug (round 1 showed
            # round 0's FAILED entry in the card even though round 1
            # was actively re-running VP-034).
            from verification.verification_report_reader import (
                snapshot_round_results,
                clear_round_results,
            )
            report_path = self.plan_dir / "verification_report.json"
            if report_path.exists() and not resume:
                try:
                    snapshot_round_results(report_path, round_number)
                    clear_round_results(report_path)
                except Exception as snapshot_exc:
                    # Best-effort — never crash round start over a
                    # snapshot/clear failure. The card may show stale
                    # entries but the round still runs.
                    if self.logger:
                        self.logger.warning(
                            "round_start_snapshot_failed",
                            f"could not snapshot/clear verification_results "
                            f"at round {round_number} start: {snapshot_exc}",
                        )

            report = self.verification_agent.run_full_verification(
                round_number, resume=resume, round_instance=round_instance,
            )
            return report
        except QuotaWaitExhausted:
            # 2026-12-12 — a provider chain that ran out of budget is
            # NOT a failed round.  The round is stopping and coming
            # back, and the answer to that is the park
            # (``verification_loop._park_round_for_quota_exhaustion``),
            # not a verdict.
            #
            # THIS ARM HAS TO COME FIRST, and it has to come before
            # ``plan_state.verification_failed()``: that call writes
            # ``plan_verification.verification_status = 'failed'``, and
            # ``failed`` is a TERMINAL status.  The repository's
            # non-terminal write (``mark_parked``) refuses a row that
            # already reached a terminal status — "the first ending
            # wins" — so a terminal write here makes the park that
            # follows a no-op.  The row would keep saying ``failed``,
            # ``quota_resume.select_parked_plans`` filters terminal rows
            # out, and the round would never be resumed: the five-hour
            # window would come and go and the plan would stay broken.
            #
            # So the quota signal travels UP unchanged, and the row is
            # left exactly as it was — non-terminal — for the park to
            # write.
            raise
        except Exception:
            self.plan_state.verification_failed()
            raise

    def _persist_repair_tasks(
        self,
        repair_tasks: List[Dict[str, Any]],
        round_number: int,
    ) -> List[str]:
        """Write a round's repair rows into ``state.db``.

        This is **the** write path for repair tasks (2026-11-05): the
        failure path (:meth:`check_cycle_conditions`) and the root-cause
        preflight both go through it, so the two cannot drift apart — a
        preflight row missing one field is a row the executor's orphan
        reconcile does not recognise.

        Returns the ids that were written, in the order they were
        written.  A row that was **not** written is not in the list.

        Boundaries:

        * An empty batch writes nothing at all — the database is not
          even opened.
        * The same id twice in one batch is written **once** (the first
          occurrence wins) and the second is skipped with a warning.
          ``plan_tasks`` is keyed by ``(plan_id, task_id)``, so writing
          the same id twice edits the same row twice — and the second
          payload would silently replace the first.
        * A write failure **raises**.  Swallowing it is the caller's
          decision, not this method's: the failure path wants to keep
          the round alive, the preflight wants to know that nothing
          landed.
        """
        if not repair_tasks:
            return []

        from state_machine.db.connection import open as _open_db
        from state_machine.db.schema import migrate as _migrate
        from state_machine.repositories.plan_task_repository import (
            ALLOWED_STATIC_TASK_FIELDS,
            PlanTaskRepository,
        )

        plan_id = self.plan_dir.name
        written_ids: List[str] = []
        seen_ids: Set[str] = set()
        conn = _open_db(_state_db_path_for_orchestrator())
        try:
            _migrate(conn)
            repo = PlanTaskRepository(conn)
            for rt in repair_tasks:
                if not isinstance(rt, dict):
                    continue
                task_id = rt.get("id")
                if not task_id:
                    continue
                if task_id in seen_ids:
                    print(
                        f"[Repair] round {round_number}: skipped duplicate "
                        f"repair task id {task_id}"
                    )
                    self._log_audit(
                        _REPAIR_TASK_DUPLICATE_EVENT,
                        f"duplicate repair task id in round "
                        f"{round_number}, skipped: {task_id}",
                        data={
                            "plan_id": plan_id,
                            "round": round_number,
                            "task_id": task_id,
                        },
                    )
                    continue
                seen_ids.add(task_id)
                # ``add_task`` **rejects** a payload that carries a
                # field it does not know (``TaskProgressValidationError``)
                # — it does not filter it out. So the payload is
                # narrowed to the table's own allow-list here.
                #
                # The repair fields (task_group / execution_group
                # / priority / acceptance_criteria / failed_vp_id
                # / round) are all on the allow-list as of
                # 2026-09-08, so they pass through verbatim.
                # ``status`` is NOT on the allow-list — it
                # belongs to ``update_task``'s runtime mirror.
                # :class:`RepairTaskAssembler.assemble` stamps
                # ``status='pending'`` on every output dict,
                # which would cause ``add_task`` to raise
                # ``TaskProgressValidationError``. Strip the
                # key here so ``add_task`` can apply its own
                # default (also ``status='pending'`` — same
                # outcome, single source of truth).
                #
                # 2026-10-27 (root-cause chain): the chain's
                # tasks carry fields the repair rows never had
                # (``kind`` / ``read_only`` / ``evidence``).
                # They are taken out by the same narrowing — a
                # task that cannot be written is a task the
                # executor never runs, and one of them aborting
                # the write would take the round's plain repair
                # rows down with it.  What the table cannot hold
                # stays in the fields it can: the path a
                # diagnosis must write is in the task's
                # description.
                #
                # 2026-11-03: ``deliverable`` / ``report_path``
                # ARE on the allow-list now, and they are what
                # makes the chain's report task dispatchable at
                # all: without them the row rehydrates as a code
                # task and the executor's empty-diff gate reads
                # the delivered report as "nothing was produced".
                #
                # 2026-11-02: the report contract ALSO rides the
                # **description** — the root-cause task's
                # description carries a machine-readable marker
                # line (see ``orphan_rules.
                # report_deliverable_marker``), the description
                # is stored verbatim, and the executor's orphan
                # reconcile reads the pair back out of it.  The
                # marker is the channel that works on a table
                # without the two columns, so it stays even now
                # that the columns exist.  So the task still
                # reaches the executor as a report task —
                # ``is_report_task()`` is true,
                # ``PDT_REPORT_PATH`` gets stamped, and the fence
                # lets the diagnosis write exactly that one
                # file.  What the table cannot hold at all
                # (``kind`` / ``read_only`` / ``evidence``)
                # stays where it was: dropped.
                static_payload = {
                    k: v
                    for k, v in rt.items()
                    if k in ALLOWED_STATIC_TASK_FIELDS
                }
                repo.add_task(plan_id, static_payload)
                written_ids.append(task_id)
            _logger = getattr(self, "logger", None)
            if _logger is not None:
                try:
                    _logger.info(
                        "verification_repair_tasks_persisted",
                        f"Wrote {len(written_ids)} repair tasks to state.db "
                        f"for round {round_number}",
                        data={
                            "plan_id": plan_id,
                            "round": round_number,
                            "written": len(written_ids),
                            "task_ids": [
                                rt.get("id") for rt in repair_tasks
                                if isinstance(rt, dict)
                            ],
                        },
                    )
                except Exception:
                    pass
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return written_ids

    def check_cycle_conditions(
        self,
        report: dict,
        round_number: int = 1,
        *,
        advance_failure_counters: bool = True,
    ) -> dict:
        """
        Evaluate the verification report and decide the next step.

        ``advance_failure_counters`` says whether this judgement counts as
        **another round** for the same-cause counter.

        It is ``False`` for a **re-judgement of a round that already
        happened** — the post-repair callback going back to repair
        generation re-reads the *previous* round's report to regenerate
        its repair tasks.  No round ran in between, so the counter must
        not move: a counter that advanced there would report "this
        failure repeated for N rounds" for a round that was counted
        twice, and the same-cause cap would fire (triage, a terminal
        verdict, ``repair_tasks: []``) on the **first** such
        re-judgement — before the chain ever got its second repair
        attempt.

        The flag guards the counter **and** the cap check that reads it,
        because the cap is read immediately after the counter is written,
        inside this same method.  Restoring the counter afterwards was
        too late: the cap had already fired.

        Returns a dict with keys:
        - should_continue: bool
        - should_stop: bool
        - stop_reason: Optional[str]
        - repair_tasks: List[Dict]
        - waiting_for_user: bool
        - status: str   # passed | loop_stopped | verification_failed
        - intent_conflicts: List[Dict]   # 2026-10-23: the repair rows
          that crossed the plan's own constraints and were dropped
        - needs_operator_decision: bool   # 2026-10-23: True when
          ``intent_conflicts`` is non-empty — only an operator can say
          whether the constraint or the requirement gives way.  2026-10-31:
          also True when the round was unjudged because a gate ran out
          of budget (``INCONCLUSIVE``) — only an operator can say whether
          the gate gets a bigger budget
        - budget_exhausted_in: Optional[str]   # 2026-10-31: which phase
          ran out of budget, as the gate's evidence recorded it
        - failure_fingerprints: Dict[str, List[Optional[str]]]   2026-10-27:
          the round's fingerprint pairs, as they were persisted
        - infrastructure_unresolved: bool   2026-11-03: True when the
          round's failures are all exhausted infra terminals — the
          environment never let the round judge the deliverable, so the
          chain stops instead of iterating.  Mutually exclusive with
          ``environment_blocked``
        - blocked_on_user: bool   # 2026-11-06: True when a question is
          actually **waiting for an answer** — a decision in the store
          is ``pending`` or ``paused``.  Read from the store, so a
          question that never reached anybody (``unroutable``) does not
          count, and an unreadable store answers ``False`` (with a
          warning) rather than claiming a human is waiting.
        """
        overall_status = report.get("overall_status", "FAILED")

        # 2026-08-19 audit: reload BEFORE classifying the cycle so the
        # subsequent ``transition_to`` reflects the latest SQLite state.
        # Without this, a Phase 3 LLM verdict that takes >30s can race
        # with a parallel writer and the orchestrator's cached
        # ``current_phase`` is stale, causing ``transition_to`` to
        # raise ``Illegal transition`` that the caller silently
        # swallows — the plan then stays in ``verification_running``
        # even though the verdict was ``PASSED``.
        self.plan_state.reload()

        # 2026-10-25 (VP-031): a criterion that is **gone** must not pin
        # the plan at FAILED. There are two ways a criterion can be gone:
        # the plan retired the point (``obsolete`` / ``obsolete_reason``),
        # or the plan never wrote the point down at all. The retired-point
        # rule could only reach the first — a point the plan never defined
        # cannot be marked retired, so its FAILED entry survived every
        # round, was counted as a failure every round, and produced a
        # repair task for a judgement nobody can satisfy.
        #
        # Both sets are taken out **before** the failure count is read, so
        # the round's verdict is decided by the criteria the plan actually
        # asks for. The report keeps its entries — they are the evidence,
        # and the operator needs to see them.
        obsolete_vp_ids = self._obsolete_vp_ids()
        undefined_vp_ids = self._undefined_vp_ids(report)
        void_vp_ids = obsolete_vp_ids | undefined_vp_ids
        # What the operator has to do about the points the plan never
        # defined — void them, or express their criterion. The judge layer
        # did not judge those points, so it says so rather than dressing
        # the record up as a pass.
        operator_action = _undefined_vp_operator_action(undefined_vp_ids)
        if operator_action:
            print(f"[Verification] round {round_number}: {operator_action}")

        # Count actual failures (excluding SKIPPED/manual_check)
        # The voided points are compared with the ids as the plan spells
        # them (stripped) — the same spelling the void sets hold.
        failed_count = sum(
            1 for r in report.get("verification_results", [])
            if r.get("status") == "FAILED"
            and str(r.get("id") or "").strip() not in void_vp_ids
        )
        # 2026-12-15 (the void-VP false failure): the entries the report
        # failed on.  The count above says how many of them are about a
        # criterion the plan still asks for; this says whether the
        # report's FAILED verdict is about *anything* at all — a report
        # that says FAILED without a single FAILED entry is not a failed
        # round, it is a report whose verdict nothing backs.
        failed_entries = [
            r for r in report.get("verification_results", [])
            if str(r.get("status") or "") == "FAILED"
        ]
        # 2026-12-12 (second review): the round's deviations are read
        # through the one export (:meth:`_deviation_entries`), so this
        # count and the reader's candidate list cannot disagree.
        #
        # 2026-12-13 (third review): the count is the **counted** one
        # (:meth:`_counted_deviation_entries`) — the deviations about
        # points the plan still asks for.  A deviation about a point the
        # plan retired (or never defined) is not a failure of the
        # deliverable, exactly as a FAILED verdict about that point is
        # not; the two counts have to speak about the same criteria.
        deviation_count = len(self._counted_deviation_entries(report))

        # 2026-10-27 (R5): a round that judged **nothing** is not a
        # failure of the deliverable.
        #
        # The environment took some of the points out of this round (the
        # round is flagged ``environment_blocked``, the points it took
        # carry its reason code) and the rest were deferred — so the
        # round produced no verdict about the product at all.  Nothing
        # was broken, so there is nothing to repair: the repair model
        # must not be asked to rework a deliverable for a defect nobody
        # found, and the plan must not be recorded as a failed
        # verification.
        #
        # The round therefore stops the chain, and says what kind of
        # round it was: ``loop_stopped`` with ``environment_blocked``.
        # ``stop_reason`` stays ``None`` — the verdict is the status,
        # and a new reason string would have to enter the state
        # machine's closed vocabulary.  The caller closes the plan the
        # way it closes every other terminal round
        # (``_record_terminal("loop_stopped", ...)``); this branch
        # writes no failure phase and no repair task.
        #
        # 2026-11-01: one round in here says something else.  A point
        # whose outcome could not be read (``UNKNOWN``) is not a
        # deferral and not an environment block — the gate ran and its
        # answer could not be parsed.  That round carries
        # ``stop_reason = "verdict_unavailable"`` and is **not**
        # ``environment_blocked``: reporting it as one would send the
        # operator looking at the environment for a fault that is not
        # there.
        #
        # The check reads the round's own entries, never the derived
        # verdict: a round with no entry at all (``PASSED`` + an empty
        # ``verification_results``) has no verdict to give and must keep
        # passing.
        if _round_judged_nothing(report, failed_count, deviation_count):
            # This round recorded no failure, so it must not leave the
            # same-cause counter pointing at the previous round's
            # failures — same bookkeeping as a passing round.
            self._previous_failed_ids = None
            self._consecutive_same_failure_rounds = 0
            self._last_round = round_number
            # 2026-11-27: the round could not be judged, and two of the
            # ways it could not be judged are the ones only a person can
            # answer: a point's outcome could not be read (``UNKNOWN``)
            # or a gate ran out of budget (``INCONCLUSIVE``).  The
            # streak counts how many rounds in a row the chain has been
            # in that state; it rides along with the rest of the loop
            # tracking, so it survives the fresh orchestrator every
            # round builds.
            unjudged_unknown = _round_has_unknown_verdict(report)
            unjudged_inconclusive = _round_needs_operator_decision(report)
            if unjudged_unknown or unjudged_inconclusive:
                self._unjudged_streak += 1
            self._save_loop_tracking()
            budget_exhausted_in = _round_budget_exhausted_in(report)
            if budget_exhausted_in:
                print(
                    f"[Verification] round {round_number}: the gate ran out "
                    f"of budget in {budget_exhausted_in} — no verdict, an "
                    f"operator has to decide"
                )
            elif _round_has_unknown_verdict(report):
                print(
                    f"[Verification] round {round_number}: a point's outcome "
                    f"could not be read — the verdict is unavailable, "
                    f"nothing to repair"
                )
            else:
                print(
                    f"[Verification] round {round_number}: the environment "
                    f"took this round out — no verdict, nothing to repair"
                )
            result = _judged_nothing_cycle_result(report)
            if unjudged_unknown or unjudged_inconclusive:
                # 2026-11-27: the round asks the operator what happens
                # next.  Before this, an unjudged round stopped the
                # chain and asked **nobody** — the plan sat there with a
                # verdict nobody could produce and nobody was asked
                # about.
                result = self._ask_the_operator_about_the_unjudged_round(
                    report=report,
                    round_number=round_number,
                    unjudged_unknown=unjudged_unknown,
                    unjudged_inconclusive=unjudged_inconclusive,
                    result=result,
                )
            return result

        # 2026-11-27: the round is not one of the unjudged rounds above,
        # so the unjudged streak ends here: the chain is back on its
        # feet, and the next unjudged round starts counting again.  The
        # write happens only when the streak actually changes.
        #
        # The **terminal** streak is deliberately NOT ended here: the
        # terminal branch is one of the rounds that reach this line, and
        # the rounds that lead back to it (the repair rounds) reach it
        # too.  Zeroing it here would leave it at one for ever, and the
        # hard cap would never bite.  It ends where the plan concluded
        # without the terminal question — see
        # :meth:`_clear_terminal_auto_streak`.
        if self._unjudged_streak:
            self._unjudged_streak = 0
            self._save_loop_tracking()

        # 2026-11-03 (arch decision point 3 — 基础设施未解决就停，不进迭代):
        # a round whose failures are all **exhausted infra terminals**.
        #
        # The point was never asked: its environment kept breaking until
        # the cross-round retry budget ran out, so the product was never
        # judged.  A round like that has no verdict about the deliverable
        # — exactly like the environment-blocked round above — so it must
        # not fall into the failure path.  There, the round asked the
        # repair model to rework a deliverable for a defect nobody found,
        # and the round after it asked the same question again, until the
        # chain ran out of rounds and ended as ``max_rounds_reached``.
        # That ending says "the deliverable never got through N tries";
        # this round says "the environment never let us look".  Only the
        # second one is true, and the chain has to stop on it.
        #
        # The exit is the sibling's: ``loop_stopped``, no repair task, no
        # new word in the closed reason vocabulary — the verdict is the
        # ``status`` and the flag beside it.  A real defect still wins:
        # the predicate is false while any failure without the terminal
        # is left, so a mixed round keeps its repair path.
        if _all_failed_are_exhausted_infra(report, deviation_count):
            # This round recorded no verdict, so it must not leave the
            # same-cause counter pointing at the previous round's
            # failures — same bookkeeping as a passing round.
            self._previous_failed_ids = None
            self._consecutive_same_failure_rounds = 0
            self._last_round = round_number
            # 2026-11-27: the plan concluded — the environment took the
            # round out, and the terminal question was not asked.  The
            # terminal auto-answer streak ends with the conclusion (it
            # survives the repair rounds on purpose).
            self._clear_terminal_auto_streak()
            self._save_loop_tracking()
            print(
                f"[Verification] round {round_number}: the environment "
                f"never let this round judge the deliverable — no verdict, "
                f"nothing to repair"
            )
            # 2026-11-17 (arch decision point 4 — R4): the exit stops the
            # chain, so the question has to be raised **here** — otherwise
            # the points the environment ate end the round without
            # anybody ever being told, and ``infrastructure_unresolved``
            # is a dead end rather than a question.
            self._ask_humans_about_infra_terminals(
                self._report_failure_entries(report), round_number,
            )
            return _infrastructure_unresolved_cycle_result(report)

        # PASSED or PARTIAL with no real failures → treat as passed
        #
        # 2026-12-12 (second review): a round that carries **requirement
        # deviations** is not a passed round.  A deviation says "this
        # point does not do what the requirement asked" — it is a
        # failure of the deliverable, and the orchestrator's own failure
        # set has counted it as one since 2026-09-08.  The old condition
        # looked at the deviations only on its second disjunct, so a
        # report whose ``overall_status`` said PASSED short-circuited
        # here and the repair path never ran at all.
        #
        # The report's own verdict now agrees: the derivation
        # (:func:`verification_agent._derive_overall_status`) reads the
        # deviations and calls such a round PARTIAL.  The check below
        # stands on its own as well, so a report written before that
        # change — or by hand — cannot buy its way past the repair path
        # on its ``overall_status`` alone.
        #
        # 2026-12-15 (the void-VP false failure): the third disjunct is
        # the same rule for a report that says **FAILED**.  The report's
        # verdict is derived from its entries, and its entries may hold
        # a verdict about a criterion the plan no longer requires — a
        # retired point's stale failure, carried into the report from an
        # older round's file.  On 2026-12-15 that is exactly what
        # happened: 56 points judged, 56 passed, and one retired
        # criterion's verdict from three days earlier made the report
        # say FAILED, so a green round went down the failure path, bought
        # no repair task (there was nothing to repair), and ended in a
        # dead-end question to the operator.
        #
        # So the rule the failure count already follows is applied to the
        # verdict as well: a report whose FAILED verdict is **entirely**
        # about voided criteria is a report about nothing the plan asks
        # for.  ``failed_count == 0`` says every FAILED entry is voided;
        # ``failed_entries`` says the verdict is about something (a
        # report that says FAILED without a single FAILED entry is not
        # this case, and keeps its old behaviour).
        #
        # A **live** failure is untouched: it is in ``failed_count``, so
        # the round still goes down the failure path and still buys its
        # repair task.
        if deviation_count == 0 and (
            overall_status == "PASSED"
            or (overall_status == "PARTIAL" and failed_count == 0)
            or (
                overall_status == "FAILED"
                and failed_count == 0
                and bool(failed_entries)
            )
        ):
            self._previous_failed_ids = None
            self._consecutive_same_failure_rounds = 0
            self._last_round = round_number
            # The failures are over: no fingerprint to carry forward.
            # A stale one would make the next round compare against a
            # failure that has already been fixed.
            self._failure_fingerprints = {}
            self._failure_fingerprint_rules = {}
            # 2026-11-27: the plan concluded — it passed.  Both
            # auto-answer streaks end here: the unjudged one was ended
            # above (the round judged something), and the terminal one
            # ends with the conclusion itself.
            self._clear_terminal_auto_streak()
            self._save_loop_tracking()
            # All failures resolved — drop the per-VP feedback history
            # so the next plan (if this orchestrator is reused) starts
            # with a clean slate. Persist the empty state too: a later
            # post-repair round builds a fresh orchestrator that would
            # otherwise resurrect the pre-pass history from disk.
            self._failure_history.clear()
            try:
                from verification import failure_history as _fh_clear
                _fh_clear.save(self.plan_dir, {})
            except Exception:
                pass
            self.plan_state.verification_passed()
            return {
                "should_continue": False,
                "should_stop": False,
                "stop_reason": None,
                "repair_tasks": [],
                # 2026-10-23 — the gate never ran on a passing round, so
                # there is nothing to report. The fields are present on
                # every return path so a consumer can read them without
                # guarding for their absence.
                "intent_conflicts": [],
                "needs_operator_decision": False,
                "waiting_for_user": False,
                "status": "passed",
                # 2026-10-25 (VP-031): the points this round voided. A
                # round that passes while a point the plan never defined
                # is still in the report must say so — the pass is not a
                # judgement about that point, and the operator has to void
                # it or express its criterion.
                "void_vp_ids": sorted(void_vp_ids),
                "undefined_vp_ids": sorted(undefined_vp_ids),
                "operator_action": operator_action,
                "failure_fingerprints": {},
            }

        # --- Failure path ---
        # 2026-12-13 (third review): the round reached this path with a
        # **requirement deviation** in it.  The environment may have
        # eaten some of the round's points as well — those are still the
        # operator's business, and the question about them used to be
        # raised by the infra exit, which this round does not take (a
        # deviation is a real failure, so the chain keeps going).
        #
        # So the question is raised **here**: the infra terminals are
        # asked about exactly as the infra exit asks about them, and the
        # deviation keeps its repair path.  Neither half is lost.
        if deviation_count:
            self._ask_humans_about_infra_terminals(
                self._report_failure_entries(report), round_number,
            )
        # 2026-10-22 (retired criteria): a point the plan retired is
        # not a failure any more. The report still lists it — the round
        # that retired it is the round that saw it fail — so the
        # retired points are taken out of the failure set *here*, before
        # the same-cause counter reads it and before the repair path
        # builds tasks from it. Otherwise a criterion that no longer
        # exists keeps the counter moving (and ends the chain on "the
        # same failure, again") and keeps producing repair tasks for a
        # judgement nobody can satisfy.
        #
        # 2026-10-25 (VP-031): the same holds for a point the plan never
        # defined (``_undefined_vp_ids``) — it is taken out of the
        # failure set here too, so the same-cause counter is not moved by
        # a criterion that does not exist and the repair path never sees
        # it.
        #
        # 2026-12-15: the subtraction goes through the one reader
        # (:meth:`_live_failed_ids`) — the same set the auto-loop asks
        # for, so the two cannot drift apart.
        current_failed_ids = (
            self._live_failed_ids(report, void_vp_ids)
        )
        # 2026-10-22 (v2): the same-cause comparison is per
        # ``(verification point, failure class)`` pair. The pre-v2 code
        # compared the whole failed-point set, so a point that kept
        # failing for a *different* reason counted as the same cause —
        # the very distinction this file exists to make.
        current_failed_keys = {
            key for key in self._extract_failed_keys(report)
            if key[0] not in void_vp_ids
        }

        # (2) Same-failure detection — 2026-09-12 fix: don't terminate
        # the chain on the first repeat. Real bugs (e.g. VP-006
        # needs an actual code change to remove VP-013 instrumentation;
        # VP-023 needs docker compose setup; VP-027 needs coverage work)
        # can't be fixed in one round. The chain is meant to run: if a VP
        # fails, generate repair tasks, route to executor, keep
        # iterating.
        #
        # Old behaviour: same failures on two consecutive rounds →
        # return empty repair_tasks → auto-loop records
        # ``no_repair_tasks`` terminal → chain dies (this is the bug
        # we are fixing right now).
        #
        # New behaviour: bump ``_consecutive_same_failure_rounds``;
        # only terminate after ``_MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS``
        # rounds with the same failure set AND no executor pass
        # intervened. Otherwise still generate repair_tasks so the
        # executor gets another shot.
        #
        # 2026-10-22 (v2): the count is per decision key, so a key that
        # failed in the previous round *and* in this one repeated, while
        # a key that failed for the first time (or that changed its
        # failure class) starts over.
        #
        # The count is the number of rounds the failure has repeated —
        # one on the round it first failed. The counts of the failures
        # that stopped are kept: the file is a tally of what each
        # failure has cost, not just of what failed last.
        #
        # 2026-12-31: the count only moves for a judgement that **is**
        # a round.  A re-judgement of a round that already happened (the
        # post-repair callback going back to repair generation re-reads
        # the previous round's report) leaves it exactly where it was:
        # no round ran in between, so counting it again would make the
        # cap fire on a round that was counted twice — and the cap is
        # read immediately below, so restoring the counter *after* this
        # method returns was too late.
        if advance_failure_counters:
            previous_failed_keys = self._previous_failed_keys
            counts = dict(self._same_failure_counts)
            for key in current_failed_keys:
                name = _decision_key_str(key)
                if not _is_counted_failure(key):
                    # An infrastructure blip (or an out-of-scope check) is
                    # not evidence that the work is wrong — it must not
                    # move the same-cause counter.
                    continue
                counts[name] = (
                    self._same_failure_counts.get(name, 0) + 1
                    if key in previous_failed_keys
                    else 1
                )
            self._same_failure_counts = counts
            # The keys of *this* round — the counts above are now the
            # current round's view of what repeated.
            self._previous_failed_keys = current_failed_keys

        # 2026-10-27: the fingerprint of each
        # failure, paired with the previous round's. The count says
        # "it failed again"; the fingerprint says whether it is the SAME
        # failure — and that is the question the old key cannot answer.
        #
        # The pair is recorded here, before the triage runs, because the
        # triage may reset the count (a diverting verdict gives the
        # failure a fresh budget) — and the transition this branch owns
        # is exactly the one the triage is asked about.
        self._record_round_fingerprints(report, void_vp_ids)

        # 2026-10-22 (triage): reaching the cap no longer terminates the
        # chain on its own. It buys ONE semantic triage call, and the
        # triage's verdict decides between stopping (a human has to
        # look) and diverting into the repair path.
        #
        # 2026-10-22 (criterion replacement): a third outcome — the
        # triage's proposal was used, and the criterion was replaced on
        # disk. The points that were obsoleted this round are recorded
        # here, because the report still lists them as failed: their
        # criterion no longer exists, so reworking the deliverable for
        # them is work nobody asked for.
        obsoleted_vp_ids: List[str] = []
        criterion_replacements: List[Dict[str, Any]] = []
        # 2026-10-23 (VP-020): why a proposed replacement was not used
        # (a write that failed, a proposal that checked less). The
        # round's record carries it, so the operator can read *why* the
        # criterion was not replaced instead of finding no replacement
        # and no explanation.
        replacement_rejected_reason: Optional[str] = None
        # 2026-12-06 — the termination gate must prove its own premise.
        #
        # The counter says "this failure has repeated for the cap's worth
        # of rounds", and the round used to stop on that sentence alone.
        # But a round whose repair task was completed by a passing
        # pre-flight never repaired anything: the row is
        # ``status='completed'`` with an empty ``commit_sha``, and no
        # ``[task-<id>]`` commit exists.  Counting it as a spent attempt
        # makes "we tried three times" false — and a loop that stops on a
        # false premise stops on a defect that was never worked on.
        #
        # So the raw evidence is collected **before** the verdict, and the
        # verdict is refused when any round in it was not a genuine
        # repair.  ``stuck_evidence`` travels with the terminal record and
        # the return payload either way, so a reader never has to take
        # the counter's word for it.
        stuck_evidence: List[Dict[str, Any]] = []
        stuck_evidence_genuine = True
        stuck_evidence_refusal_reason = ""
        #: The points this round **freezes** instead of repairing.  Only
        #: ever the ones whose same-cause count reached the cap — the
        #: rest of the round's failures are repaired as usual, because
        #: one stuck point says nothing about the points beside it.
        frozen_vp_ids: Set[str] = set()
        #: The terminal verdict, when the round stops.  Set here and
        #: returned at the end, so the repair path below still runs for
        #: the failures that are not frozen.
        terminal_stop_payload: Optional[Dict[str, Any]] = None
        stuck_keys = self._stuck_failure_keys()
        if stuck_keys:
            stuck_evidence = self._collect_stuck_evidence(stuck_keys)
            stuck_evidence_genuine = self._stuck_evidence_is_genuine(
                stuck_evidence,
            )
            if not stuck_evidence_genuine:
                stuck_evidence_refusal_reason = self._stuck_refusal_reason(
                    stuck_evidence,
                )
                print(
                    f"[Verification] round {round_number}: the same-cause "
                    f"counter reached its cap for "
                    f"{', '.join(sorted({vp for vp, _ in stuck_keys}))}, but "
                    f"the evidence does not show the repairs ran — "
                    f"{stuck_evidence_refusal_reason}. Not stopping on "
                    f"same_failure_repeated_after_max_attempts; the repair "
                    f"loop continues."
                )
                self._log_audit(
                    "verification_stuck_evidence_not_genuine",
                    f"the cap was reached but at least one counted round "
                    f"did not really repair anything — the termination is "
                    f"refused and the repair loop continues "
                    f"(round {round_number})",
                    data={
                        "plan_id": self.plan_dir.name,
                        "round": round_number,
                        "stuck_keys": [
                            list(key) for key in stuck_keys
                        ],
                        "stuck_evidence": stuck_evidence,
                        "refusal_reason": stuck_evidence_refusal_reason,
                    },
                )
                stuck_keys = []
            decision = self.classify_cycle(
                stuck_keys[0], report, round_number,
            ) if stuck_keys else {}
            obsoleted_vp_ids = [
                str(vp_id) for vp_id in decision.get("obsoleted_vp_ids") or []
            ]
            if decision.get("criterion_replacement"):
                criterion_replacements.append(
                    dict(decision["criterion_replacement"]),
                )
            if decision.get("replacement_rejected_reason"):
                replacement_rejected_reason = str(
                    decision["replacement_rejected_reason"]
                )
            if decision.get("should_stop"):
                # Genuinely stuck, and the triage said why. The
                # machine-facing code (the state machine's vocabulary is
                # closed) is the convergence verdict; the structured
                # triage verdict below is what the caller — and the
                # human reading the card — needs.
                self._safe_phase_call(
                    "verification_failed", "verification_failed",
                )
                stop_payload = {
                    "should_continue": False,
                    "should_stop": True,
                    # The machine-facing code, spelled out as a literal
                    # on purpose: the vocabulary guard in
                    # ``tests/unit/test_verification_terminal_state_machine.py``
                    # reads this function's return literals to prove that
                    # every reason it can return is classified as
                    # chain-ending. It is the one spelling of this code
                    # in the function — the reason below is built from
                    # it. The *precise* reason — a broken criterion, or a
                    # triage that could not conclude — is the verdict
                    # the reason carries.
                    "stop_reason": "same_failure_repeated_after_max_attempts",
                    # 2026-12-06: the verdict's own evidence.  The
                    # counter reached the cap; these are the rounds it
                    # counted, and what each of them actually did.  A
                    # reader who has to act on "we tried three times"
                    # gets the three attempts, not the sentence.
                    "stuck_evidence": stuck_evidence,
                    "stuck_evidence_genuine": stuck_evidence_genuine,
                    # 2026-12-06: **only** the points whose count
                    # reached the cap are frozen.  This used to be an
                    # empty list, which cleared the whole round: one
                    # stuck point took every other failure in the round
                    # down with it — including points that had just
                    # turned red for the first time.  The rest of the
                    # round's failures are repaired below and land here.
                    "repair_tasks": [],
                    "frozen_vp_ids": sorted(
                        {vp_id for vp_id, _ in stuck_keys}
                    ),
                    # 2026-10-23 — the gate never ran on this path.
                    "intent_conflicts": [],
                    "needs_operator_decision": False,
                    "waiting_for_user": False,
                    "status": "loop_stopped",
                    # 2026-10-25 (VP-031): the points this round voided —
                    # the operator still has to act on them, and the
                    # terminal verdict has to say which ones.
                    "void_vp_ids": sorted(void_vp_ids),
                    "undefined_vp_ids": sorted(undefined_vp_ids),
                    "operator_action": operator_action,
                    # 2026-11-06: the round stopped **after** the triage
                    # read the criterion, so the two facts the triage
                    # produced travel with the verdict — a replacement
                    # that was refused (and why) and the replacements
                    # that were used.  Before, only the round that kept
                    # going carried them, so a round that stopped on a
                    # refused replacement lost the reason.
                    "criterion_replacements": criterion_replacements,
                    "replacement_rejected_reason": replacement_rejected_reason,
                    "failure_fingerprints": {
                        vp_id: list(pair)
                        for vp_id, pair in sorted(
                            self._failure_fingerprints.items()
                        )
                    },
                }
                # The reason is the code *and* the verdict: a string to
                # every consumer that compares a stop reason against the
                # state machine's vocabulary, and the triage's own
                # words to the human who has to act on it.
                stop_payload["stop_reason"] = TriageStopReason(
                    stop_payload["stop_reason"],
                    decision.get("stop_reason") or {},
                )
                self.plan_state.stop_verification_loop(
                    stop_reason_code(stop_payload)
                )
                self._save_triage_verdict(
                    decision.get("stop_reason") or {}, round_number,
                    stuck_evidence=stuck_evidence,
                )
                # 2026-11-06 (the root-cause chain is gone): the round
                # that stops **asks** what happens next.
                #
                # The chain's terminal branch used to own this: the
                # machine's road on the chain's points was walked out, so
                # the round raised two flags and asked nothing — a sign
                # saying "a hand is needed" with nothing on the table to
                # decide on.  With the chain deleted this branch is the
                # only terminal path the ordinary repair loop has, so
                # the whole terminal-decision apparatus moves here: the
                # question, the decision, the session, the archive.
                #
                # The question is about the **plan**, not about one point
                # (``vp_id=None``): the person who decides what happens
                # to the plan is not one point's owner.
                stop_reason = stop_reason_code(stop_payload)
                terminal_failed_ids = self._terminal_failed_vp_ids(
                    report, current_failed_ids,
                )
                # 2026-11-08: the clock is read **once** for the round.
                # The card quotes the archive's path before the archive
                # is written, so the path is computed from a clock
                # reading — and the write takes its own reading.  Two
                # readings can straddle a second boundary, and then the
                # card points at a file that was never written.  One
                # reading, handed to both, makes the card's path the
                # path the archive lands on.
                archive_moment = datetime.now(timezone.utc)
                terminal_question = self._terminal_decision_question(
                    report, round_number, terminal_failed_ids,
                    stop_reason=stop_reason,
                    archive_moment=archive_moment,
                )
                # 2026-11-06: the round's **analysis** is a fact about
                # this round, and it is computed whether or not the plan
                # is asked again — ``_terminal_decision_question`` runs
                # the judge before the check below.  So the decision id
                # starts empty: the branch that asks nobody leaves it
                # empty on purpose.
                decision_id = ""
                # 2026-11-04: the plan is asked **once**.  The question
                # is about the plan, so the point-keyed check cannot see
                # it, and without a plan-level check every entry into
                # this branch wrote a new row: the person who answers it
                # got the same question once per round.
                if self._plan_has_terminal_decision(
                    self.plan_dir.name, round_number,
                ):
                    self._log_audit(
                        "verification_terminal_decision_already_asked",
                        f"the plan was already asked what happens next — "
                        f"the round {round_number} asks once",
                        data={
                            "plan_id": self.plan_dir.name,
                            "round": round_number,
                        },
                    )
                else:
                    # 2026-11-27: the clock must not answer for this
                    # plan for ever.  The terminal question is the
                    # plan-level question, and a decision that fell back
                    # to its default answer did **not** stop the plan
                    # from being asked again on the next round (see
                    # :meth:`_plan_has_terminal_decision`) — so before
                    # this, the clock could answer the same question
                    # round after round.
                    #
                    # The streak counts how many times the terminal
                    # question has been put to the clock for this plan.
                    # It is counted **before** the question is asked
                    # (so the question that is being asked is counted
                    # too) and it survives the reset that the *rerun this
                    # round* answer performs — the count is a safety
                    # count, not a verdict a reset invalidates.
                    #
                    # From the third question on, the question waits for
                    # a person: no default answer, no deadline.  The
                    # clock does not get to decide what happens to a
                    # plan that has already fallen back to the clock
                    # twice.
                    self._terminal_auto_streak += 1
                    self._save_loop_tracking()
                    strict_terminal = self._terminal_auto_streak > 2
                    decision_id = self._ask_a_human_about(
                        round_number=round_number,
                        question=terminal_question["question"],
                        options=terminal_question["options"],
                        default_option=(
                            None if strict_terminal
                            else terminal_question["default_option"]
                        ),
                        vp_id=None,
                        check_open_question=False,
                        require_answer=strict_terminal,
                    )
                    # 2026-11-05: the decision now exists, so the
                    # round's analysis session and the analysis itself
                    # have something to belong to.
                    self._record_terminal_decision_session(
                        decision_id=decision_id,
                        analysis=self._terminal_last_analysis,
                        report=report,
                        round_number=round_number,
                        failed_vp_ids=terminal_failed_ids,
                        stop_reason=stop_reason,
                        stuck_evidence=stuck_evidence,
                    )
                # 2026-11-06: the analysis is archived **whatever** the
                # branch above did — a model call that already happened
                # must not be thrown away.
                # 2026-11-08: and so is **why** there is none: the card
                # the human was asked says it, and the archive is the
                # round's own record — a file that outlives the chat.
                # 2026-11-08: and so is the **detail of every failed
                # point** — the card names a few of them and sends the
                # reader to this file for the rest, so the file has to
                # hold all of them.
                self._save_terminal_cpea_archive(
                    round_number=round_number,
                    stop_reason=stop_reason,
                    question=terminal_question["question"],
                    options=terminal_question["options"],
                    default_option=terminal_question["default_option"],
                    analysis=self._terminal_last_analysis,
                    decision_id=decision_id,
                    failed_vp_ids=terminal_failed_ids,
                    failed_point_details=self._terminal_fallback_points(
                        report, terminal_failed_ids,
                    ),
                    analysis_error=terminal_question.get("analysis_error", ""),
                    now=archive_moment,
                    stuck_evidence=stuck_evidence,
                )
                # The two flags the round carries are **read**, not
                # asserted: a question that reached nobody (it may have
                # been settled ``unroutable``) leaves nobody waiting.
                waiting = self._waiting_for_a_human_answer()
                stop_payload["needs_operator_decision"] = (
                    bool(decision_id) or waiting
                )
                stop_payload["waiting_for_user"] = waiting
                stop_payload["blocked_on_user"] = waiting
                # 2026-12-06 — the round no longer returns here.
                #
                # ``repair_tasks: []`` used to clear the **whole** round:
                # one point reaching the cap took every other failure
                # down with it, including points that had just turned red
                # for the first time and had never been repaired at all.
                # The verdict stands for the capped points — they are
                # frozen — and the rest of the round is repaired below,
                # so the payload is finished at the end of the function
                # with the repair tasks it actually produced.
                terminal_stop_payload = stop_payload
                frozen_vp_ids = {vp_id for vp_id, _ in stuck_keys}
            if decision.get("void_counter"):
                # The triage decided what this failure is, so the
                # same-cause counter starts over for it: the loop has
                # earned a fresh budget instead of a stop.
                self._same_failure_counts[
                    _decision_key_str(stuck_keys[0])
                ] = 0
        # Not yet at the cap — log and continue, generating
        # repair tasks again so the executor can try once more.
        _logger = getattr(self, "logger", None)
        if _logger is not None and self._consecutive_same_failure_rounds > 0:
            try:
                _logger.warning(
                    "verification_same_failures_persisting",
                    f"Same failures persisted for "
                    f"{self._consecutive_same_failure_rounds}/"
                    f"{self._MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS} rounds — "
                    f"regenerating repair tasks",
                    data={
                        "plan_id": getattr(self.plan_dir, "name", "?"),
                        "failed_vps": sorted(current_failed_ids),
                        "repeated_keys": sorted(
                            _decision_key_str(key)
                            for key in current_failed_keys
                            if self._same_failure_counts.get(
                                _decision_key_str(key), 0
                            ) > 1
                        ),
                        "consecutive_rounds": self._consecutive_same_failure_rounds,
                        "max_consecutive_rounds": self._MAX_CONSECUTIVE_SAME_FAILURE_ROUNDS,
                    },
                )
            except Exception:
                pass

        # (1) Round limit — soft only. Verification must keep
        # iterating until all failures are fixed (or same-failure-repeated
        # termination above fires). max_rounds is now a *soft* limit used
        # only for logging/observability, not for stopping the loop.
        current_round = self.plan_state.get_verification_round()
        max_rounds = self.plan_state.get_verification_max_rounds()
        if current_round >= max_rounds:
            # Soft cap: log a warning but keep going. Only same-failure-repeated
            # above (and explicit user_stop_verification) actually terminate.
            print(
                f"[Verification] WARNING: reached max_rounds={max_rounds}, "
                f"but continuing — all failures must be fixed)."
            )

        # Can continue — enter repair phase and generate repair tasks
        # for the executor to attempt a fix.
        #
        # 2026-09-14 (live post-mortem, round 3): this call used to be
        # FATAL. The watchdog had already force-stamped the plan to
        # ``failed`` (a false ``verification_log_stale``), so
        # ``transition_to("verification_failed")`` raised
        # ``Illegal transition from 'failed' to 'verification_failed'`` —
        # the exception unwound the whole auto-loop, and a round whose
        # judgment had COMPLETED (report written, 5 failed VPs) produced
        # no repair tasks and no split decision at all. Phase bookkeeping
        # must never be able to destroy the round's actual work, so it is
        # now best-effort with a force-set fallback.
        # 2026-12-06: a round that already took its terminal verdict must
        # not be walked back into a running phase by the repair path
        # below.  The plan stays stopped; the auto-loop's
        # ``ensure_verification_repairing`` re-opens it when it picks up
        # the repair tasks this round wrote.
        if terminal_stop_payload is None:
            self._safe_phase_call("verification_failed", "verification_failed")
        # 2026-10-22 (v2): the recorded state is the round's decision
        # keys (point + failure class), not the bare point ids — those
        # were already set above, where the counts were computed.
        self._last_round = round_number
        # 2026-09-19: record the round's failure set (and the repeat
        # counter that was bumped / reset just above) on disk. This is
        # the only write the comparison at the top of the next round
        # reads, and the next round runs in a FRESH orchestrator — see
        # the ``__init__`` note.
        self._save_loop_tracking()

        # 2026-09-12: track failure history per
        # VP across rounds. When the same VP fails again, the next
        # round's repair-task-generation prompt includes the previous
        # attempts' actual_result + evidence so the LLM agent knows
        # "上次方案完全无效" and is steered away from repeating it.
        # A hard "auto-cap at 3 rounds" was rejected in favour of this —
        # feedback gives the agent more information to learn from, while
        # still capping the chain so a truly stuck situation eventually
        # terminates.
        round_failed_vps = self._extract_failed_vps_with_evidence(report)
        from verification import failure_history as _failure_history_mod

        _failure_history_mod.merge_round(
            self._failure_history, round_failed_vps, round_number,
        )
        # Drop history entries for VPs that have now passed (so the
        # next round's prompt isn't polluted with stale failures), then
        # persist so a freshly-constructed orchestrator (the auto-loop
        # builds one per post-repair round) reads the same history back.
        # 2026-10-25 (VP-031): a point the plan never defined is **not**
        # a failure of the deliverable, but it is still an open item — the
        # plan's owner has to void it or express its criterion. Pruning it
        # away would erase the audit trail of a record nobody may repair,
        # so it stays in the history: ``save`` settles it to
        # ``criterion_defect`` and marks it reconciled, and the file keeps
        # it for the operator to look at.
        _failure_history_mod.prune(
            self._failure_history, current_failed_ids | undefined_vp_ids,
        )

        _failure_history_mod.save(self.plan_dir, self._failure_history)

        # Build feedback dict: vp_id -> previous attempts (excluding
        # the current round). Empty dict on first occurrence.
        previous_failure_feedback: Dict[str, List[Dict[str, Any]]] = {}
        for vp_id, history in self._failure_history.items():
            prior = [h for h in history if h.get("round") != round_number]
            if prior:
                previous_failure_feedback[vp_id] = prior

        # Phase bookkeeping only — see ``_safe_phase_call`` (2026-09-14:
        # a watchdog force-stamp must not be able to abort the repair /
        # split decision).
        # 2026-12-06: skipped when the round already stopped — see the
        # note on the ``verification_failed`` call above.
        if terminal_stop_payload is None:
            self._safe_phase_call("start_verification_repair", "verification_repairing")
        # 2026-09-07: switch from the legacy three-step LLM chain
        # (``generate_verification_tasks`` →
        # ``understand_requirements`` + ``collect_failure_evidence`` +
        # ``_generate_repair_tasks``) to the single-call content flow
        # + :class:`RepairTaskAssembler` split. The legacy chain
        # produced zero tasks for any plan whose evidence didn't
        # perfectly align with PRD criteria, leaving the auto-loop
        # stuck in ``verification_failed`` with no path forward. The
        # new flow reads ``verification_report.json`` directly via
        # :func:`extract_failed_vps_with_paths` and stamps
        # ``id / priority / depends_on`` locally so the state machine
        # can recognise the tasks regardless of LLM behaviour.
        #
        # 2026-09-13: switched from ``extract_failed_vps_from_report`` to
        # the path-based sibling. The inlining reader truncated each VP's
        # ``actual_result`` / ``evidence`` to 1000 chars — for a VP whose
        # whole point is "which of the 245 failing tests", that dropped
        # exactly the actionable part. The path-based shape carries a
        # bounded summary plus the file paths the repair agent Reads on
        # demand, so the prompt stays bounded and nothing is lost.
        from verification.verification_report_reader import (
            extract_failed_vps_with_paths,
            extract_vp_test_commands,
        )
        from repair_generator import RepairGenerationError, RepairTaskAssembler

        failed_vps = extract_failed_vps_with_paths(
            self.plan_dir / "verification_report.json",
            self.plan_dir / "verification_plan.json",
        )
        # 2026-10-22 (retired criteria): the same filter the failure
        # set got above — a point the plan retired produces no repair
        # task. Its criterion is gone, so reworking the deliverable for
        # it is work nobody asked for.
        retired_failed_vps = [
            vp for vp in failed_vps
            if str(vp.get("id") or "") in obsolete_vp_ids
        ]
        if retired_failed_vps:
            failed_vps = [
                vp for vp in failed_vps
                if str(vp.get("id") or "") not in obsolete_vp_ids
            ]
        # 2026-10-22 (criterion replacement): a point whose criterion was
        # replaced this round is gone — the criterion it failed against
        # does not exist any more, so a repair task for it would be work
        # nobody asked for. The report still lists it (the round that
        # replaced it is the round that saw it fail), so it has to be
        # dropped here, before the split and repair paths see it.
        if obsoleted_vp_ids:
            failed_vps = [
                vp for vp in failed_vps
                if str(vp.get("id") or "") not in obsoleted_vp_ids
            ]
        # 2026-12-06 — freeze **only** the points whose same-cause count
        # reached the cap.  The terminal verdict above names them; every
        # other failure in the round is repaired exactly as it would have
        # been on a round that never reached the cap.  Before, the whole
        # round was cleared, so a point that had just turned red for the
        # first time got no repair task at all because an unrelated point
        # had repeated three times.
        if frozen_vp_ids:
            frozen_failed_vps = [
                vp for vp in failed_vps
                if str(vp.get("id") or "") in frozen_vp_ids
            ]
            if frozen_failed_vps:
                print(
                    f"[Repair] round {round_number}: "
                    f"{len(frozen_failed_vps)} failed VP(s) reached the "
                    f"same-failure cap and are frozen — "
                    f"{', '.join(sorted(frozen_vp_ids))}"
                )
            failed_vps = [
                vp for vp in failed_vps
                if str(vp.get("id") or "") not in frozen_vp_ids
            ]
        # 2026-09-14 — repair vs split 判断.
        #
        # 修复任务生成器同时充当判断者：对一个失败的 VP，决定是生成
        # 新的修复任务，还是拆分它。有些失败并不是产品缺陷，只是当前
        # 的 VP 太大 —— 容易超时，拆开就好。
        #
        # 在生成修复内容之前先分流: 判 split 的失败 VP 不生成修复任务，
        # 而是拆成子 VP 写入 verification_plan.json + SPLIT verdict 写
        # 入 state.db，下一轮验证跑子 VP。判 repair 的走原有流程。
        # 任何异常都回退"全部走 repair" —— 拆分是优化路径，绝不能成为
        # 新的搁浅原因。
        # 2026-10-23 (VP-026): the four failure classes each buy a
        # different remedy, and the table that says which is
        # ``verification.failure_triage.disposition_for`` — the same
        # table the same-cause counter reads, so the two can never
        # disagree about what a failure is.
        #
        # The split happens here, before the repair model is asked
        # anything: only a broken deliverable is reworked. An infra
        # failure is retried (another attempt, not another rework), a
        # broken criterion is retired by the triage, and an out-of-scope
        # check is put to a human — the question is asked on the spot,
        # by the product, not by whoever reads the log afterwards.
        repair_candidates, deferred_vps = self._route_failed_vps(
            failed_vps, round_number,
        )
        if deferred_vps:
            print(
                f"[Repair] round {round_number}: "
                f"{len(deferred_vps)} failed VP(s) are not broken "
                f"deliverables — no repair task generated for "
                f"{', '.join(item['id'] for item in deferred_vps)}"
            )
            for item in deferred_vps:
                print(
                    f"[Repair]   {item['id'] or '<unnamed VP>'}: "
                    f"{item['failure_class']} — {item['disposition']}"
                )
        vp_splits: List[Dict[str, Any]] = []
        # ``_apply_vp_split_decisions`` never raises — any failure inside
        # the judge/splitter degrades to "repair everything", so the
        # split path can't become a new stranding cause.
        repair_candidates, vp_splits = self._apply_vp_split_decisions(
            repair_candidates, round_number,
        )
        # 2026-12-12 (second review): the round says out loud which
        # requirement deviations it is treating as failures — and it
        # says it **after** the routing, so the line names the points
        # that are actually going to be worked on.
        #
        # Before, the line was printed before the routing and counted
        # every deviant point in the candidate set: a point whose
        # environment had already given up (an infra terminal) was
        # announced as "treated as failures" and then deferred a few
        # lines later, so the log said two different things about the
        # same point.
        deviation_vp_ids = [
            str(vp.get("id") or "")
            for vp in repair_candidates
            if vp.get("requirement_deviation")
        ]
        if deviation_vp_ids:
            print(
                f"[Repair] round {round_number}: "
                f"{len(deviation_vp_ids)} requirement deviation(s) "
                f"treated as failures: {', '.join(deviation_vp_ids)}"
            )

        # 2026-11-01 — 谁认领了这个失败文件？
        #
        # §1: 门禁失败时，把「失败文件 → 是否有任务声明它」做成一张表；
        # 无人认领的文件清单**必须喂给 refiner**，由它产出新任务（或扩大
        # 现有任务的 files_to_modify），让回路继续迭代，而不是把整轮判死。
        #
        # 表由 ``verification.scope_claims`` 计算（纯函数），这里只负责取
        # 数据、落盘、把 unclaimed 传下去。没有失败文件就没有表：不落盘、
        # 不传参 —— 一张空表会被读成「本轮没有任何人认领任何东西」这个
        # 结论，而一份没有失败用例的输出并不是这个意思。
        scope_claims = self._scope_claims(round_failed_vps)
        unclaimed_files: Optional[List[str]] = None
        if scope_claims is not None:
            unclaimed_files = list(scope_claims.get("unclaimed") or [])
            self._write_scope_claims_artifact(scope_claims, round_number)
            if unclaimed_files:
                print(
                    f"[Repair] round {round_number}: {len(unclaimed_files)} "
                    f"failing file(s) are declared by no task — handed to "
                    f"the refiner: {', '.join(unclaimed_files)}"
                )

        # 2026-09-14 — a FAILED generation must not masquerade as "no
        # repair tasks needed". ``generate_repair_contents`` now raises
        # ``RepairGenerationError`` when the LLM call dies or returns
        # nothing usable while failures are pending; we catch it here
        # and surface it on the result payload so the auto-loop parks
        # the plan resumable instead of recording a terminal
        # ``no_repair_tasks`` verdict over real failures.
        repair_generation_error: Optional[str] = None
        # 2026-12-05 — *why* generation failed, when it did. ``call_failed``
        # (transient — retry) vs ``empty_parse`` (structural — ask a human).
        # Defaults to the transient reading so an older generator that does
        # not set the attribute keeps today's retry behaviour.
        repair_generation_error_kind: Optional[str] = None
        repair_contents: List[Dict[str, Any]] = []
        # 2026-09-14: 上一轮为该 VP 生成的修复任务**执行后**是什么结果
        # (状态/命令/失败原因) 也要进 prompt —— 只看验证报告只能说
        # "这个 VP 又失败了", 说不了"上轮那个修复任务跑了什么、为什么
        # 没生效"。数据在 state.db 的 plan_tasks (修复任务不在
        # tasks.json 里)。
        repair_outcomes: Dict[str, Dict[str, Any]] = {}
        try:
            from verification.failure_history import load_repair_outcomes
            repair_outcomes = load_repair_outcomes(
                _state_db_path_for_orchestrator(), self.plan_dir.name,
            )
        except Exception as outcomes_exc:  # noqa: BLE001
            print(
                f"[Repair] round {round_number}: repair-outcome lookup "
                f"skipped ({outcomes_exc})"
            )
            repair_outcomes = {}
        # 2026-10-23 — the plan's own constraints, read once and used
        # twice: they go into the prompt (so the model can avoid the
        # conflict rather than be caught by it) and they gate the rows
        # the model produced (so a conflict the model missed still
        # cannot become a repair task). ``_plan_intent`` is
        # best-effort by contract — a plan directory it cannot read
        # contributes no constraints, it is never an error.
        plan_intent = _plan_intent(self.plan_dir)
        # 2026-11-17 — the coverage check below re-generates for the VPs
        # the first batch missed, and it has to ask the generator the same
        # question the first batch asked. The kwargs are therefore built
        # even when this round has no candidate at all (the dict is then
        # simply never handed to the generator).
        generator_kwargs: Dict[str, Any] = {}
        if repair_candidates:
            # 2026-10-29 — the round's own run output goes to the
            # generator. The narrowing of a repair task's criterion needs
            # the ids of the cases that failed, and those are in the
            # output; the path-based failed-VP records carry summaries
            # instead (that is what keeps the prompt bounded), so the
            # output is attached here. Only the ids reach the prompt.
            attached_output = _attach_round_run_output(
                repair_candidates, round_failed_vps, plan_dir=self.plan_dir,
            )
            if attached_output:
                print(
                    f"[Repair] round {round_number}: run output attached for "
                    f"{attached_output}/{len(repair_candidates)} failed VP(s) "
                    f"— the criterion will be narrowed to the cases that "
                    f"failed"
                )
            # 2026-10-23 — the plan's constraints go into the prompt so
            # the model can steer clear of the conflict. A generator
            # that predates the parameter is called without it: the
            # round continues, and the intent gate below still refuses
            # the rows that cross a constraint.
            generator_kwargs = {
                "previous_failure_feedback": previous_failure_feedback,
                "repair_outcomes": repair_outcomes,
            }
            if _accepts_plan_intent(self.repair_generator):
                generator_kwargs["plan_intent"] = plan_intent
            # 2026-11-01 — 无人认领的失败文件清单喂给 refiner。清单为空
            # 也要传：本轮确实有失败文件（只是都有人认领），refiner 看到
            # 空清单和不看到清单是同一件事，但「本轮有失败文件」这个事实
            # 不该由参数的有无来表达。没有失败文件时一个参数都不传。
            if (
                unclaimed_files is not None
                and _accepts_unclaimed_files(self.repair_generator)
            ):
                generator_kwargs["unclaimed_files"] = unclaimed_files
            try:
                repair_contents = self.repair_generator.generate_repair_contents(
                    repair_candidates, round_number,
                    **generator_kwargs,
                )
            except VerificationCancelled:
                # 2026-10-22 — the operator stopped this plan while the
                # repair-content call was in flight. This is NOT a
                # generation failure: the arm below would record it as
                # one, and the auto-loop would then park the plan on a
                # "the generator broke" verdict for a round the
                # operator paused on purpose. Let it out untouched — no
                # repair tasks, no failure record, no retry.
                raise
            except RepairGenerationError as gen_exc:
                repair_generation_error = str(gen_exc)
                repair_generation_error_kind = str(
                    getattr(gen_exc, "kind", "call_failed") or "call_failed"
                )
                print(
                    f"[Repair] round {round_number}: repair-task generation "
                    f"FAILED ({len(repair_candidates)} failed VP(s) pending) — "
                    f"{gen_exc} [kind={repair_generation_error_kind}]"
                )
            # 2026-12-05 — ask about model content that never became a
            # repair task, on BOTH outcomes of the call above. The
            # generator collects it off the raw reply before parsing, so
            # an ``empty_parse`` round — the one where the model answered
            # with something other than tasks — still carries it here;
            # that is precisely the round where the human is most needed.
            # On a ``call_failed`` round there was no reply, so the
            # attribute is empty and this is a no-op.
            # 2026-12-22 — the failed points that are pending repair are
            # named in the question: this question may be the **only** one
            # the operator gets about this event (the loop's own
            # questions about the same event are suppressed while it is
            # open), and "the model said something we could not read" on
            # its own does not say what is at stake.
            self._ask_human_about_unusable_repair_content(
                getattr(self.repair_generator, "last_unusable_content", None),
                round_number,
                failed_vp_ids=[
                    str(candidate.get("id") or "")
                    for candidate in repair_candidates
                ],
            )
        else:
            # Every failure was either routed to a split, retired by the
            # plan, or bought a different remedy — there is nothing for
            # the repair LLM to do. Skipping the call (instead of asking
            # for an empty list) keeps the "no repair tasks" outcome
            # unambiguous for the auto-loop's split branch.
            #
            # 2026-10-22 (retired criteria): the two are told apart in
            # the log. "all N routed to split" is a lie about a round
            # whose failures were retired — nothing was split there,
            # and an operator reading the log would go looking for a
            # split that never happened.
            #
            # 2026-10-23 (VP-026): the same is true of a failure that
            # bought another remedy — an out-of-scope check is a
            # question for a human, not a split and not a repair.
            if retired_failed_vps:
                print(
                    f"[Repair] round {round_number}: "
                    f"{len(retired_failed_vps)} failed VP(s) retired by "
                    f"the plan, {len(failed_vps)} routed to split — no "
                    f"repair tasks generated"
                )
            elif deferred_vps:
                print(
                    f"[Repair] round {round_number}: no broken deliverable "
                    f"among the {len(failed_vps)} failed VP(s) — no repair "
                    f"tasks generated"
                )
            else:
                print(
                    f"[Repair] round {round_number}: all "
                    f"{len(failed_vps)} failed VP(s) routed to split — no "
                    f"repair tasks generated"
                )
        # 2026-10-23 — the intent gate (R4). The model was *asked* whether
        # its fix crosses the plan's own constraint, and the answer is
        # only as good as the model's reading of it; the gate re-checks
        # the rows deterministically and drops the ones that must not be
        # executed.
        #
        # A dropped row is a fact about the plan, not an error in the
        # repair path: the round continues with the rows that survived
        # (one conflict does not abort the round), and the conflicts are
        # reported on the result so an operator can decide whether the
        # constraint or the requirement gives way.
        intent_conflicts: List[Dict[str, Any]] = []
        if repair_contents:
            try:
                kept_contents, intent_conflicts = apply_intent_gate(
                    repair_contents, plan_intent,
                )
            except Exception as gate_exc:  # noqa: BLE001
                # The gate is best-effort by contract and is not allowed
                # to strand the round. A broken gate keeps every row (the
                # executor still has the constraint in its prompt) rather
                # than dropping the round's whole repair work — the
                # failure the auto-loop would read as "no repair tasks
                # needed" is the one this codebase has fought hardest
                # against.
                print(
                    f"[Repair] round {round_number}: intent gate failed, "
                    f"keeping every generated row ({gate_exc})"
                )
                kept_contents = list(repair_contents)
                intent_conflicts = []
            repair_contents = kept_contents
        # 2026-10-23 — every conflict is a WARNING: the plan states a
        # constraint, the repair crossed it, and an operator has to look
        # at it. The log is where they look. A missing logger is not a
        # reason to lose the event, so the print is the fallback — and it
        # never raises.
        for conflict in intent_conflicts:
            vp_id = str(conflict.get("vp_id") or "")
            constraint = str(conflict.get("constraint") or "")
            reason = str(conflict.get("reason") or "")
            logged = False
            logger = getattr(self, "logger", None)
            if logger is not None:
                try:
                    logger.warning(
                        "repair_intent_conflict",
                        f"repair content for {vp_id or '(unknown VP)'} "
                        f"crosses the plan's own constraint "
                        f"({constraint}) — dropped (round {round_number})",
                        data={
                            "plan_id": self.plan_dir.name,
                            "round": round_number,
                            "vp_id": vp_id,
                            "constraint": constraint,
                            "reason": reason,
                        },
                    )
                    logged = True
                except Exception as log_exc:  # noqa: BLE001
                    print(
                        f"[Repair] WARNING: repair_intent_conflict could "
                        f"not be logged ({log_exc})"
                    )
            if not logged:
                print(
                    f"[Repair] WARNING: repair_intent_conflict — "
                    f"{vp_id or '(unknown VP)'} 被意图门禁拦下 — "
                    f"{reason or constraint}"
                )
        # 2026-09-14: the repair task's ``test_command`` must be the failed
        # VP's *raw* command from ``verification_plan.json``. The path-based
        # reader above deliberately returns only a bounded summary + a
        # JSON-pointer path, so the runnable string has to be read
        # separately and handed to the assembler. Without it every repair
        # task reached the executor with no command at all and the
        # dual-criterion completion rule silently fell back to the AI's
        # own claim (``test_cross_verify_unverified``).
        _plan_file = self.plan_dir / "verification_plan.json"
        # 2026-09-20 (post-mortem): repair ids must be unique for the
        # life of the plan, not merely within the batch. A counter reset
        # hands the plan a fresh round 1, so the next batch reproduced
        # ``repair-r1-01`` … verbatim and ``plan_tasks`` — keyed on
        # ``(plan_id, task_id)`` — overwrote the previous batch's rows
        # instead of adding to them. Three batches in that run all numbered
        # from ``repair-r1-01``; ``repair-r1-06``'s 2026-09-18 breakdown
        # children are still on disk pointing at the 2026-09-20 task that
        # took its id.
        #
        # So: read what has already been allocated for this **plan** from
        # both stores, start above it, and report it if the two stores
        # disagree about what an existing id means.
        #
        # 2026-11-02: the sequence is plan-global, not round-scoped.  The
        # round counter resets (it did, twice, on live plans), and a reset
        # round re-issued the ids the plan already owned; the upsert keeps
        # a row's runtime state, so the fresh task was born ``completed``
        # and the round idled.  The ids no longer carry the round, and the
        # allocation therefore no longer filters by it either.
        seq_base = 1
        #: Every repair id the plan already owns, in either shape.  The
        #: plain rows allocate from this pool, so every writer of the
        #: repair chain shares one counter.
        existing_repair_ids: Set[str] = set()
        try:
            from repair_generator import (
                cross_store_task_conflicts,
                next_repair_seq_base,
            )
            from verification.failure_history import load_task_titles

            # ``getattr``, not ``self.logger``: the attribute is not set in
            # ``__init__``, and an AttributeError here would be swallowed by
            # the ``except`` below — silently reverting to seq_base=1, i.e.
            # to the bug this whole block exists to fix.
            logger = getattr(self, "logger", None)
            db_titles = load_task_titles(
                _state_db_path_for_orchestrator(), self.plan_dir.name,
            )
            disk_titles = self._load_disk_task_titles()
            conflicts = cross_store_task_conflicts(disk_titles, db_titles)
            if conflicts:
                sample = list(conflicts.items())[:3]
                print(
                    f"[Repair] round {round_number}: {len(conflicts)} task "
                    f"id(s) disagree between tasks.json and plan_tasks — "
                    f"{sample}"
                )
                if logger is not None:
                    logger.warning(
                        "repair_task_id_store_conflict",
                        f"{len(conflicts)} task id(s) describe different "
                        f"tasks in tasks.json vs plan_tasks "
                        f"(round {round_number})",
                        data={"conflicts": {k: list(v) for k, v in sample}},
                    )
            existing_repair_ids = set(disk_titles) | set(db_titles)
            seq_base = next_repair_seq_base(existing_repair_ids, round_number)
            if seq_base > 1:
                print(
                    f"[Repair] round {round_number}: {len(db_titles)} prior "
                    f"task row(s) already allocated; starting at seq "
                    f"{seq_base} so no existing id is reused"
                )
        except Exception as id_exc:  # noqa: BLE001
            # Id allocation is an integrity improvement, never a
            # precondition for the repair round. Falling back to seq_base
            # = 1 reproduces the pre-2026-09-20 behaviour exactly.
            print(
                f"[Repair] round {round_number}: repair-id allocation "
                f"check skipped ({id_exc})"
            )
            seq_base = 1
            existing_repair_ids = set()
        vp_test_commands = extract_vp_test_commands(_plan_file)
        repair_tasks = RepairTaskAssembler(
            round_number=round_number,
            failed_vps=failed_vps,
            vp_test_commands=vp_test_commands,
            plan_path=str(_plan_file),
            seq_base=seq_base,
            # 2026-11-02: the assembler allocates from the plan's own id
            # pool — the ids both stores know about.  One counter for the
            # whole repair chain; the local ``seq_base`` above is only
            # what that counter reads out.
            existing_task_ids=existing_repair_ids,
        ).assemble(repair_contents)
        # 2026-11-17 (R1/R2/R7) — 覆盖校验。repair 内容是一次生成的，
        # 所以生成器漏掉一条、或者 assemble 把它那行 files_to_modify 为空
        # 的行丢掉，都会让一个失败的 VP 既没有任务也没有问题：没有人知道
        # 它失败过，直到下一轮它再次失败（2026-11-17 丢过一个 VP-023）。
        #
        # 校验必须在**装配之后、持久化之前**：任务表一旦写下去，补出来
        # 的那几条就追不上了。缺的那几条在这里补生成一次（最多一次），
        # 补不上的逐个开 HITL —— 两条出路，至少有一条。
        repair_tasks = self._ensure_repair_coverage(
            repair_tasks,
            repair_candidates,
            repair_contents,
            round_number,
            failed_vps=failed_vps,
            vp_test_commands=vp_test_commands,
            plan_file=_plan_file,
            existing_repair_ids=existing_repair_ids,
            generator_kwargs=generator_kwargs,
            repair_generation_error=repair_generation_error,
            plan_intent=plan_intent,
        )
        # 2026-12-06 — the freeze has to hold at the point the tasks
        # exist, not only where the failures are filtered.  The generator
        # answers from its own view of the round, and the coverage pass
        # synthesises rows for anything it thinks is uncovered, so a
        # frozen point can come back as a task after ``failed_vps`` was
        # filtered.  A frozen point gets **no** repair task, whichever
        # path produced it.
        if frozen_vp_ids:
            before = len(repair_tasks)
            repair_tasks = [
                task for task in repair_tasks
                if str(task.get("failed_vp_id") or "") not in frozen_vp_ids
            ]
            dropped = before - len(repair_tasks)
            if dropped:
                print(
                    f"[Repair] round {round_number}: dropped {dropped} repair "
                    f"task(s) for frozen VP(s) — "
                    f"{', '.join(sorted(frozen_vp_ids))}"
                )
        # 2026-12-06 — the negative control, **before** anything is
        # dispatched.
        #
        # The executor's own pre-flight runs a task's ``test_command``
        # and skips the subagent when it is green.  So a repair task
        # whose command is already green on the pre-repair tree can
        # never verify the defect it claims to fix: it will be "completed"
        # with no commit, and the defect will still be there next round —
        # which is exactly how a loop concludes "we tried three times"
        # over a repair that never ran.
        #
        # The gate runs the command now, on the tree as it stands (the
        # repair this task describes has not happened yet).  Red means
        # the command reproduces the failure and the task is credible;
        # green means the task definition is wrong and it is handed back
        # to the generator; inconclusive means the environment could not
        # answer, and the task is dispatched anyway with the marker.
        #
        # The tree is never touched — no stash, no checkout, no clean.
        # A half-finished repair left in the working directory is the
        # operator's to deal with, and tidying it up here would measure a
        # tree the repair round never sees.  The control records how many
        # uncommitted changes were present instead.
        repair_tasks, negative_control_records = self._apply_negative_control(
            repair_tasks,
            round_number,
            repair_candidates=repair_candidates,
            failed_vps=failed_vps,
            vp_test_commands=vp_test_commands,
            plan_file=_plan_file,
            existing_repair_ids=existing_repair_ids,
            generator_kwargs=generator_kwargs,
            plan_intent=plan_intent,
        )
        self._current_repair_tasks = repair_tasks

        # 2026-10-11 (W5): retire earlier rounds' duplicate repair rows
        # for the VPs this round just re-queued. Without this, the
        # executor's queue (``_get_pending_repair_tasks``) carries both
        # the stale row and its replacement and runs the same fix twice.
        # Best-effort and non-fatal — the round must proceed even if the
        # bookkeeping fails; a missed supersede costs one duplicated
        # repair, whereas a raised exception here would cost the whole
        # round. Deferred import: ``verification_loop`` reaches this
        # module through ``server``, so importing it at module scope
        # here would be circular.
        if repair_tasks:
            try:
                from verification_loop import (
                    _supersede_prior_round_repairs,
                )
                _retired = _supersede_prior_round_repairs(
                    self.plan_dir.name,
                    round_number,
                    [rt.get("failed_vp_id") for rt in repair_tasks],
                )
                if _retired:
                    print(
                        f"[Repair] round {round_number}: retired "
                        f"{len(_retired)} pending repair task(s) from "
                        f"earlier rounds as superseded: "
                        f"{', '.join(sorted(_retired))}"
                    )
            except Exception as supersede_exc:  # noqa: BLE001
                print(
                    f"[Repair] round {round_number}: supersede check "
                    f"skipped ({supersede_exc})"
                )

        # 2026-09-08: single-writer refactor (mirrors the refiner
        # cleanup in agent.py). Previously the auto-loop wrote a
        # ``verification_tasks_round_N.json`` snapshot and the executor
        # spawned by ``_run_repair_execution`` merged it into a sibling
        # ``tasks_with_repair_round_N.json`` via ``_merge_repair_tasks_into_plan``
        # — a second writer that violated ``tasks.json`` being the only
        # canonical seed. The 2026-09-08 single-writer path writes the
        # repair tasks straight to ``state.db`` via
        # :class:`PlanTaskRepository.add_task`; the executor's
        # :meth:`AutonomousAgent._load_tasks` Phase-2 reconcile step then
        # picks them up as state.db orphans and injects them into the
        # DAG without ever touching ``tasks.json``.
        #
        # This block is best-effort: a SQLite error here is logged and
        # the orchestrator still returns ``repair_tasks`` for any caller
        # that wants to inspect them in-memory. The
        # ``_run_auto_verification_loop`` server-side branch reads
        # ``self._current_repair_tasks`` so the legacy in-memory contract
        # is preserved.
        #
        # 2026-11-05: the write itself moved into
        # ``_persist_repair_tasks`` so the root-cause preflight writes
        # through the same path; what stays here is the **handling** —
        # this round swallows the failure, the preflight does not.
        #
        # Note: ``RepairTaskAssembler.assemble`` stamps ``status='pending'``
        # on every output dict. ``add_task`` rejects ``status`` (it is a
        # runtime mirror field owned by ``update_task``), so the write
        # path strips it before calling — ``add_task`` defaults the new
        # entry to ``status='pending'`` internally, so the end state is
        # the same with a single source of truth.
        if repair_tasks:
            try:
                self._persist_repair_tasks(repair_tasks, round_number)
            except Exception as persist_exc:
                # Non-fatal: the in-memory ``repair_tasks`` list is
                # still returned for any caller that consumes it.
                # ``_run_repair_execution`` no longer reads
                # ``verification_tasks_round_N.json`` so a state.db
                # write failure leaves no disk artifact. Operators
                # can recover by re-triggering ``check_cycle_conditions``
                # (the next round will re-emit and re-attempt the write).
                #
                # The write itself lives in ``_persist_repair_tasks``
                # (2026-11-05) — the root-cause preflight goes through
                # the same path.  The method **raises** on a write
                # failure; swallowing it is *this* caller's decision,
                # because the preflight has to know that nothing landed
                # while this round must not die over it.
                _logger = getattr(self, "logger", None)
                if _logger is not None:
                    try:
                        _logger.warning(
                            "verification_repair_tasks_persist_failed",
                            f"Could not persist repair tasks to state.db "
                            f"for round {round_number}: {persist_exc}",
                            data={
                                "plan_id": self.plan_dir.name,
                                "round": round_number,
                                "task_count": len(repair_tasks),
                                "error": str(persist_exc)[:500],
                            },
                        )
                    except Exception:
                        pass
        # The auto-loop never reads ``waiting_for_user`` (verified
        # by grep — only tests assert on it). Keep the field
        # contract intact for backwards compat but default to False
        # so any future dashboard reader doesn't wait on a flag the
        # orchestrator's auto-confirm path will never raise.
        self._waiting_for_user = False

        # 2026-12-06 — the round's own verdict, finished with the repair
        # work it actually produced.  The terminal payload was built
        # above and left open so the failures that are **not** frozen
        # could be repaired; this is where it is closed.
        if terminal_stop_payload is not None:
            terminal_stop_payload["repair_tasks"] = repair_tasks
            terminal_stop_payload["repair_generation_error"] = (
                repair_generation_error
            )
            terminal_stop_payload["repair_generation_error_kind"] = (
                repair_generation_error_kind
            )
            terminal_stop_payload["vp_splits"] = vp_splits
            terminal_stop_payload["negative_control_records"] = (
                negative_control_records
            )
            terminal_stop_payload["rejected_unverifiable_tasks"] = [
                record for record in negative_control_records
                if record.get("verdict") == "green"
            ]
            terminal_stop_payload["deferred_vps"] = deferred_vps
            return terminal_stop_payload

        return {
            "should_continue": False,
            "should_stop": False,
            "stop_reason": None,
            "repair_tasks": repair_tasks,
            # 2026-12-06 — the negative control's answers, one per repair
            # task the gate ran.  ``verdict`` is ``red`` (the command
            # reproduces the failure — credible), ``green`` (the command
            # was already green before the repair, so the task does not
            # verify the defect and was **not** dispatched) or
            # ``inconclusive`` (the environment could not answer — the
            # task was dispatched with the marker).
            "negative_control_records": negative_control_records,
            # 2026-12-06 — the tasks the gate refused to dispatch,
            # handed back to the repair generator with the reason.
            "rejected_unverifiable_tasks": [
                record for record in negative_control_records
                if record.get("verdict") == "green"
            ],
            # 2026-12-06 — the same-cause counter's evidence, so a
            # reader can see the rounds the counter is counting even on
            # a round that kept going.
            "stuck_evidence": stuck_evidence,
            "stuck_evidence_genuine": stuck_evidence_genuine,
            "stuck_evidence_refusal_reason": stuck_evidence_refusal_reason,
            "frozen_vp_ids": sorted(frozen_vp_ids),
            # 2026-09-14 — non-None when repair-task generation itself
            # failed (LLM error / unusable reply) with failures pending.
            # Consumers must treat this as "the generator broke", NOT as
            # "the chain converged": ``repair_tasks`` is empty in both
            # cases, but only the latter justifies a terminal
            # ``no_repair_tasks`` verdict.
            "repair_generation_error": repair_generation_error,
            # 2026-12-05 — why generation failed, when it did.
            # ``call_failed`` is transient and the auto-loop retries it;
            # ``empty_parse`` means the model answered with nothing usable,
            # which no retry fixes — that round needs a human. ``None``
            # alongside a ``None`` error means generation did not fail.
            "repair_generation_error_kind": repair_generation_error_kind,
            # 2026-09-14 — 本轮因"VP 过大"而被拆分的父 VP 记录。每条:
            # ``{vp_id, child_vp_ids, hint, reason, persisted}``。
            # 非空表示下一轮验证要跑子 VP（父 VP 已 superseded），
            # 且本轮可能因此没有修复任务可执行 —— auto-loop 依据它
            # 跳过执行器、直接进入下一轮验证。
            "vp_splits": vp_splits,
            # 2026-10-23 — the repair rows that crossed the plan's own
            # constraints and were dropped by the intent gate. Each one
            # is ``{vp_id, constraint, reason}``. Non-empty means the
            # plan has a failure this round deliberately did not repair,
            # and only an operator can say whether the constraint or the
            # requirement gives way.
            "intent_conflicts": intent_conflicts,
            "needs_operator_decision": bool(intent_conflicts),
            # 2026-10-23 (VP-026): the failures that got no repair task
            # because their class buys a different remedy. Each entry is
            # ``{"id", "failure_class", "disposition"}`` — plus the
            # ``decision_id`` of the question an out-of-scope check was
            # put to. A failure that got no task is exactly what an
            # operator asks about, so the round says which one it was
            # and why.
            "deferred_vps": deferred_vps,
            # 2026-10-22 (criterion replacement): the criteria this
            # round replaced. Each entry is
            # ``{"vp_id", "failure_class", "replaced_by"}`` — the same
            # shape as the OBSOLETE verdict written to the state
            # machine, so a caller can read the round's decision from
            # either side.
            "criterion_replacements": criterion_replacements,
            # 2026-10-23 (VP-020): why the proposed replacement was not
            # used — ``persist_failed`` (the write did not land),
            # ``weaker_method`` (the proposal checked less than the
            # criterion it replaces) or ``invalid_proposal``. ``None``
            # when no replacement was proposed or the replacement landed.
            "replacement_rejected_reason": replacement_rejected_reason,
            "waiting_for_user": False,
            "status": "verification_failed",
            # 2026-10-25 (VP-031): the points this round voided — the
            # ones the plan never defined. They are not failures of the
            # deliverable, so they got no repair task; the operator still
            # has to void them or express their criterion, and the exit
            # says which ones and what to do about them.
            "void_vp_ids": sorted(void_vp_ids),
            "undefined_vp_ids": sorted(undefined_vp_ids),
            "operator_action": operator_action,
            "blocked_on_user": self._waiting_for_a_human_answer(),
            # 2026-10-27: the round's fingerprint pairs, exactly as they
            # were persisted. The payload on disk is the record; this is
            # the same record, handed to the caller.
            "failure_fingerprints": {
                vp_id: list(pair)
                for vp_id, pair in sorted(self._failure_fingerprints.items())
            },
        }

    def _load_disk_task_titles(self) -> Dict[str, str]:
        """``task_id -> title`` from this plan's ``tasks.json``.

        Half of the cross-store consistency check (the other half is
        ``plan_tasks`` via ``verification.failure_history.load_task_titles``).
        Repair ids get folded into ``tasks.json`` by the executor's
        load-time reconcile, so the same id can appear in both stores —
        and after an id collision it shows up describing two different
        tasks.

        Accepts both the ``{"tasks": [...]}`` envelope and a bare list,
        matching how the rest of the codebase reads this file. Returns
        ``{}`` when the file is missing or unreadable — a malformed
        ``tasks.json`` is the executor's problem to report, not a reason
        to abort repair generation.
        """
        path = self.plan_dir / "tasks.json"
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return {}
        if isinstance(payload, dict):
            tasks = payload.get("tasks") or []
        else:
            tasks = payload
        if not isinstance(tasks, list):
            return {}
        titles: Dict[str, str] = {}
        for task in tasks:
            if not isinstance(task, dict):
                continue
            task_id = str(task.get("id") or "")
            if not task_id:
                continue
            titles[task_id] = str(task.get("title") or "")
        return titles

    def _scope_claims(
        self, round_failed_vps: Mapping[str, Mapping[str, Any]],
    ) -> Optional[Dict[str, Any]]:
        """The failing-file ownership table for this round.

        2026-11-01 — section 1 of the plan: when the gate fails on a
        file **no task declared**, the round must not be judged dead.
        The missing piece was the mapping "failing file -> the task that
        declares it"; without it there is no way to tell "task 3 broke"
        from "nobody owns this file", and the second case is the one
        that has to reach the refiner as work to do.

        The table itself comes from
        :func:`verification.scope_claims.claim_failed_files` — a pure
        function, so the same round always yields the same table.

        Returns ``None`` when the round named no failing file: there is
        nothing to own, so no table is computed, nothing is written and
        the generator is handed no list. An empty table would read as a
        conclusion ("nobody owns anything"), which an output without a
        failing case does not say.
        """
        run_output = _round_failed_run_output(round_failed_vps)
        failed_files = failed_files_from_output(run_output)
        if not failed_files:
            return None
        return claim_failed_files(
            failed_files,
            _plan_task_list(self.plan_dir),
            self.project_dir,
        )

    def _write_scope_claims_artifact(
        self, claims: Mapping[str, Any], round_number: int,
    ) -> bool:
        """Write the ownership table into the plan directory.

        Returns whether it landed. A table that cannot be written (a
        full disk, a read-only plan directory) is a **warning**, never
        a reason to end the round: the unclaimed list still has to
        reach the refiner, and losing the file on disk is a nuisance
        while losing it in the prompt is the bug this whole table
        exists to fix.
        """
        path = self.plan_dir / "verification_scope_claims.json"
        payload = {
            "claims": dict(claims.get("claims") or {}),
            "unclaimed": list(claims.get("unclaimed") or []),
            "out_of_project": list(claims.get("out_of_project") or []),
        }
        try:
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
        except (OSError, TypeError, ValueError) as exc:
            print(
                f"[Repair] round {round_number}: the scope-claims table was "
                f"not written to {path.name} ({exc}) — the round continues"
            )
            self._log_audit(
                "verification_scope_claims_write_failed",
                f"the scope-claims table could not be written: "
                f"{type(exc).__name__}: {exc}",
                data={
                    "plan_id": getattr(self.plan_dir, "name", "?"),
                    "round": round_number,
                    "artifact": path.name,
                    "error": str(exc)[:500],
                },
            )
            return False
        return True

    def _apply_vp_split_decisions(
        self, failed_vps: List[Dict[str, Any]], round_number: int,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Split the failed VPs that the judge routes to ``split``.

        Never raises: an exception anywhere in the judge / splitter /
        persistence degrades to ``(failed_vps, [])`` — "repair
        everything", the pre-2026-09-14 behaviour. Splitting is an
        optimisation; it must not be able to strand a round.
        """
        try:
            return self._judge_and_split(failed_vps, round_number)
        except Exception as exc:  # noqa: BLE001 — conservative fallback
            print(
                f"[Repair] round {round_number}: vp-split judging failed, "
                f"falling back to repair for all {len(failed_vps)} VP(s): "
                f"{exc}"
            )
            return list(failed_vps), []

    def _safe_phase_call(self, method_name: str, force_phase: str = "") -> None:
        """Call a ``PlanState`` phase helper without letting a phase
        conflict abort the round's real work.

        2026-09-14 (live post-mortem, round 3): phase transitions are
        *bookkeeping* — the round's actual products are the report, the
        repair tasks and the split decisions. When the watchdog had
        force-stamped the plan to ``failed`` mid-round, the transition to
        ``verification_failed`` raised ``Illegal transition`` and the
        exception unwound the auto-loop, discarding a completed
        judgment. Any phase conflict here is now logged and
        force-corrected instead of propagated.
        """
        try:
            getattr(self.plan_state, method_name)()
        except Exception as exc:  # noqa: BLE001
            print(
                f"[Verification] phase bookkeeping {method_name}() failed "
                f"({exc}) — forcing phase={force_phase or method_name} and "
                f"continuing"
            )
            if force_phase:
                try:
                    self.plan_state.force_set_phase(force_phase)
                except Exception:
                    pass

    def _judge_and_split(
        self, failed_vps: List[Dict[str, Any]], round_number: int,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Split the failed VPs that the judge routes to ``split``.

        Returns ``(repair_candidates, vp_splits)``:

          * ``repair_candidates`` — the original ``failed_vps`` entries
            that still need a repair task (every entry, when nothing was
            split);
          * ``vp_splits`` — one record per SPLIT parent:
            ``{vp_id, child_vp_ids, hint, reason, persisted}``.

        The split itself is two writes: children + ``superseded_by`` in
        ``verification_plan.json`` (so the next round's VP universe
        contains the children and not the parent) and the parent's
        ``SPLIT`` verdict in state.db (so a resumed round skips the
        parent even when it re-reads a stale plan). A parent whose split
        is declined by the splitter (too few groups, unreadable plan)
        stays in the repair set — declining is always safe.
        """
        from vp_split import ACTION_SPLIT, VpSplitJudge, VpSplitter
        from verification_round_scope import current_head_sha, instance_of_round

        judge = VpSplitJudge(self.coding_tool, self.plan_dir)
        candidates: List[Dict[str, Any]] = []
        originals: Dict[str, Dict[str, Any]] = {}
        for vp in failed_vps:
            vp_id = str(vp.get("id", "") or "")
            if not vp_id:
                continue
            entry = judge.plan_entry(vp_id) or {}
            originals[vp_id] = vp
            candidates.append({
                **vp,
                # The report reader's failed-VP dicts carry bounded
                # summaries, not the raw method/command — both live in
                # the plan entry (the judge's gate reads them).
                "method": entry.get("verification_method")
                or vp.get("method")
                or vp.get("verification_method")
                or "",
                "test_command": entry.get("test_command") or "",
                # 2026-09-14: how many times this VP has failed BEFORE this
                # round, from the same persisted history the repair prompt
                # uses. A VP that keeps failing the same way is evidence
                # it is too big (or too entangled) to fix in one piece —
                # a signal the repair-vs-split judge scores.
                "prior_failure_rounds": len([
                    h for h in self._failure_history.get(vp_id, [])
                    if h.get("round") != round_number
                ]),
            })
        if not candidates:
            return list(failed_vps), []

        decisions = judge.decide(candidates)
        splitter = VpSplitter(self.plan_dir, self.project_dir)
        repair_candidates: List[Dict[str, Any]] = []
        vp_splits: List[Dict[str, Any]] = []
        for candidate in candidates:
            vp_id = str(candidate.get("id"))
            # 2026-12-12 — a requirement deviation is never split.
            #
            # Splitting answers "this verification point is too big to
            # check in one piece". A deviation answers a different
            # question: "this point checks out, but the deliverable does
            # not do what the requirement asked". There is nothing to
            # break down — the criterion is fine, the product is wrong
            # — so the point goes to the repair path whole.
            #
            # The check comes before the judge's answer is read, so a
            # judge that says "split" cannot split it.
            if candidate.get("requirement_deviation"):
                repair_candidates.append(originals[vp_id])
                continue
            decision = decisions.get(vp_id) or {}
            if decision.get("action") != ACTION_SPLIT:
                repair_candidates.append(originals[vp_id])
                continue
            reason = str(decision.get("reason", "") or "")
            hint = str(decision.get("split_hint", "") or "by_directory")
            children = splitter.split(vp_id, hint, reason=reason)
            if not children:
                # Declined (no useful grouping / unreadable plan) — the
                # VP still needs a repair task.
                repair_candidates.append(originals[vp_id])
                continue
            child_ids = [c["id"] for c in children]
            persisted = VpSplitter.persist_split(
                self.verif_repo, self.plan_dir.name, vp_id, children,
                reason=reason,
                # 这一轮是哪一轮 —— 落库的裁决按**实例**分桶，父 VP 的
                # SPLIT 结论归不了位就进不了下一轮的交接，父 VP 会被重跑。
                # 口径与执行器问「本轮实例」的那一份**同一处**。
                round_no=round_number,
                instance=instance_of_round(self.plan_dir, round_number),
                # 2026-12-31：拆分发生的那棵树。没有它，这条结论「不可判定」
                # —— 恢复同一轮时它被当作范围失效，父 VP 会被重跑一遍。
                head_sha=current_head_sha(self.project_dir) or "",
            )
            print(
                f"[Repair] round {round_number}: split {vp_id} into "
                f"{len(child_ids)} sub-VP(s) ({', '.join(child_ids)}) — "
                f"hint={hint} db_persisted={persisted}"
            )
            vp_splits.append({
                "vp_id": vp_id,
                "child_vp_ids": child_ids,
                "hint": hint,
                "reason": reason,
                "persisted": persisted,
            })
        self._current_vp_splits = vp_splits
        return repair_candidates, vp_splits

    def confirm_repair_and_rerun(self):
        """User has confirmed repair tasks — advance to ``executing`` phase.

        2026-09-07 fix: ``_waiting_for_user=False`` is now stamped by
        :meth:`check_cycle_conditions` because the auto-loop never reads
        it (and historically the field was a no-op signal that confused
        manual dashboards). But ``confirm_repair_and_rerun`` historically
        gated the ``start_verification_rerun`` call on
        ``self._waiting_for_user`` being True — with that flag now
        False, this method would return early and the plan's phase
        would stay stuck in ``verification_repairing``. Without the
        ``verification_repairing → verification_rerunning`` transition
        the auto-loop's later call to
        ``ps.stop_verification_loop(\"repair_execution_failed\")`` would
        raise ``Illegal transition from 'verification_repairing' to
        'verification_loop_stopped'`` (or — depending on whether the
        executor subprocess flipped the phase to ``executing`` first —
        ``Illegal transition from 'executing' to
        'verification_loop_stopped'``). The auto-loop's blanket
        ``except Exception`` swallowed that error and the plan was
        stranded in ``verification_repairing`` until the watchdog
        noticed.

        The fix: treat this method as the unconditional advance
        trigger. ``check_cycle_conditions`` has already produced the
        repair tasks, so the next round can begin regardless of the
        manual-confirm flag's value.

        2026-09-17: the sentence that used to be here credited the
        manual ``/api/verification/{id}/confirm-repairs`` endpoint as a
        second caller of this path. That endpoint was removed — it never
        called this method, only flipped in-memory flags and left the
        round unstarted (so ``/start`` answered 409 "already running"
        forever after). The auto-loop is the only caller.

        2026-09-12 (state machine closed-loop fix): replace
        ``start_verification_rerun()`` (which routes
        ``verification_repairing → verification_rerunning`` and stays
        inside the verification sub-machine) with
        ``start_repair_execution()`` which routes
        ``verification_repairing → executing``. The executor
        subprocess spawned by ``_run_repair_execution_async`` IS
        genuinely running tasks — the state vocabulary should reflect
        that. The corresponding edge is already declared in
        ``VERIFICATION_PHASE_TRANSITIONS`` at plan_state.py:177.

        2026-11-08: this is no longer a pure re-routing. The auto-loop
        may ask for repairs from the ``verification_passed`` and
        ``verification_loop_stopped`` exits — a round can PASS (or stop)
        while RP-* tasks are still pending — and neither of those phases
        has a forward edge into ``verification_repairing``. The phase is
        therefore established first, by
        :meth:`plan_state.PlanState.ensure_verification_repairing`:
        it walks the legal edge out of ``verification_failed``, forces the
        two terminal phases back into the repair phase (loudly), and
        raises for any other phase. So a repair dispatch from a phase
        that cannot host it fails loudly at the phase boundary instead
        of crashing the round inside ``start_repair_execution``.
        """
        self._waiting_for_user = False
        self.plan_state.ensure_verification_repairing()
        self.plan_state.start_repair_execution()

    def stop_verification(self):
        """Handle a manual stop request from the user."""
        self._waiting_for_user = False
        current = self.plan_state.get_current_phase()
        if current in ("executing", "ready"):
            self.plan_state.transition_to("verification")
        elif current == "verification_running":
            self.plan_state.verification_failed()
        self.plan_state.stop_verification_loop("user_stopped")

    def is_waiting_for_user(self) -> bool:
        return self._waiting_for_user

    def get_current_repair_tasks(self) -> List[Dict]:
        return list(self._current_repair_tasks)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _extract_failed_ids(self, report: dict) -> set:
        """Collect all failed verification-point IDs from the report.

        2026-09-08: include ``timeout`` and ``SPLIT`` statuses in
        the failed set so the auto-loop routes them to repair instead
        of silently dropping them. Previously only ``FAILED`` was
        collected, which meant hard-timeout-split VPs disappeared
        from the repair pipeline.

        2026-09-12: the previous code only read the top-level ``verification_results``
        array. After ``snapshot_round_results`` + ``clear_round_results``
        runs at round start, the top-level array is emptied and the data
        lives in ``rounds[N-1].results``. When the new round ends with
        FAILED VPs the orchestrator may have already snapshotted the
        previous round's results — without falling back to
        ``rounds[-1].results`` the failed-IDs set is empty and the
        same-failure-repeated branch never fires — a stuck terminal can
        show FAILED VPs in ``rounds[0]`` while reporting
        ``no_repair_tasks``.

        Fall back to ``rounds[-1].results`` when ``verification_results``
        is empty so the same-failure detection still works.
        """
        failed_ids: set = set()
        # Union of all result lists we should inspect: top-level + last
        # round snapshot. ``failed_ids`` is a set so dedupe is automatic
        # when the same VP appears in both (during the brief window
        # between generate_verification_report writing top-level and
        # clear_round_results running).
        results_lists: List[List[Dict[str, Any]]] = []
        top_level = report.get("verification_results") or []
        if top_level:
            results_lists.append(top_level)
        rounds_field = report.get("rounds") or []
        if isinstance(rounds_field, list) and rounds_field:
            last_round = rounds_field[-1] if isinstance(rounds_field[-1], dict) else {}
            last_results = last_round.get("results") or []
            if isinstance(last_results, list) and last_results:
                # Always include the last round snapshot — dedupe happens
                # via the failed_ids set below, so even when top-level
                # and rounds[-1].results share VPs the same-failure
                # detection still works.
                results_lists.append(last_results)

        for results_list in results_lists:
            for r in results_list:
                if not isinstance(r, dict):
                    continue
                # FAILED is the legacy failure; timeout / SPLIT are the
                # 2026-09-08 hard-timeout-auto-split additions.
                if r.get("status") in ("FAILED", "timeout", "SPLIT", "hard_timeout"):
                    vp_id = r.get("id", "")
                    if vp_id:
                        failed_ids.add(vp_id)
        # 2026-12-12 (second review): the deviations are read through
        # the one export (:meth:`_deviation_entries`), so this set and
        # the reader's candidate list cannot disagree about which
        # points deviated.
        for dev in self._deviation_entries(report):
            failed_ids.add(str(dev.get("vp_id") or ""))
        return {fid for fid in failed_ids if fid}

    def _void_vp_ids(self, report: Dict[str, Any]) -> Set[str]:
        """The criteria this round does not judge.

        Two ways for a criterion to be gone, and they are the same thing
        to the failure set: the plan **retired** it (``obsolete`` /
        ``obsolete_reason``), or the plan **never wrote it down**
        (:meth:`_undefined_vp_ids`).  A criterion that is not asked for
        cannot be failed — so it is not a failure of the deliverable, it
        is not a repair task, and it is not something the same-cause
        counter may count.

        The union is the one :meth:`check_cycle_conditions` builds for its
        own exit payload; it is spelled once here so the two readers
        cannot drift apart.

        A plan we cannot read voids **nothing**: "the plan does not ask
        for it" and "we could not read what the plan asks for" are
        different facts (the same boundary
        :meth:`_undefined_vp_ids` holds).

        Returns:
            The void criteria, as the plan spells them (stripped).
        """
        try:
            return self._obsolete_vp_ids() | self._undefined_vp_ids(report)
        except Exception:  # noqa: BLE001
            logger.warning(
                "[Verification] the void criteria could not be read — "
                "nothing is voided (an unknown plan cannot excuse a "
                "failure)",
            )
            return set()

    def _live_failed_ids(
        self, report: Dict[str, Any], void_vp_ids: Optional[Set[str]] = None,
    ) -> set:
        """The round's failure set, net of the criteria the plan voided.

        2026-12-15.  :meth:`_extract_failed_ids` is the raw reading of
        the report — it knows about ``timeout`` / ``SPLIT`` /
        ``hard_timeout`` and about the ``rounds[-1].results`` fallback,
        and it reads **no** instance state, so it works on a bare
        orchestrator.  What it cannot know is which of the points it
        found are still asked for: a criterion the plan retired (or
        never defined) is not a failure of the deliverable, and one such
        criterion is enough to send a whole green round down the failure
        path.

        This is the one reading of "this round's failures" that both the
        criteria layer and the auto-loop use — the loop's
        ``_round_failed_vp_ids`` asks the orchestrator for it rather
        than re-deriving "failed" a second time.

        Args:
            report: The round's report.
            void_vp_ids: The void criteria, when the caller already has
                them (the criteria layer does).  Read from the plan when
                not given.

        Returns:
            The ids that failed and are still asked for.
        """
        failed = self._extract_failed_ids(report)
        if void_vp_ids is None:
            void_vp_ids = self._void_vp_ids(report)
        return {
            fid for fid in failed
            if str(fid).strip() not in void_vp_ids
        }

    def _extract_failed_keys(self, report: dict) -> set:
        """The ``(verification point, failure class)`` pairs that failed.

        2026-10-22 (v2): the same-cause counter is per pair, so the
        class is part of the identity of a failure. A point that fails
        again for a *different* reason is a different failure and must
        not be counted as the same cause.

        The class is the one the verdict carries. A report that names
        none reads as ``deliverable_defect`` — the only class whose
        verdict is safe to act on when nobody has said otherwise (the
        other three either do not count or demand a human). That
        defaulting is :func:`verification.failure_triage.decision_key`'s,
        and this method goes through it rather than re-deriving the
        rule.

        The points walked are the ones :meth:`_extract_failed_ids`
        walks — the top-level results plus the last round's snapshot —
        and the first occurrence of a point wins, because the top-level
        list is the freshest.

        2026-10-27: the class is read through
        :meth:`_failure_class_of_entry` — the same helper the
        fingerprint is built from, so the counter and the fingerprint
        can never disagree about which class a failure had.
        """
        classes: Dict[str, str] = {}

        def _class_of(vp_id: str, entry: Dict[str, Any]) -> str:
            return self._failure_class_of_entry(vp_id, entry)

        results_lists: List[List[Dict[str, Any]]] = []
        top_level = report.get("verification_results") or []
        if top_level:
            results_lists.append(top_level)
        rounds_field = report.get("rounds") or []
        if isinstance(rounds_field, list) and rounds_field:
            last_round = rounds_field[-1] if isinstance(rounds_field[-1], dict) else {}
            last_results = last_round.get("results") or []
            if isinstance(last_results, list) and last_results:
                results_lists.append(last_results)

        for results_list in results_lists:
            for r in results_list:
                if not isinstance(r, dict):
                    continue
                if r.get("status") not in ("FAILED", "timeout", "SPLIT", "hard_timeout"):
                    continue
                vp_id = str(r.get("id") or "").strip()
                if not vp_id or vp_id in classes:
                    continue
                failure_class = _class_of(vp_id, r)
                if failure_class:
                    classes[vp_id] = failure_class

        for dev in self._deviation_entries(report):
            vp_id = str(dev.get("vp_id") or "").strip()
            if not vp_id or vp_id in classes:
                continue
            failure_class = str(dev.get("failure_class") or "")
            if failure_class:
                classes[vp_id] = failure_class

        return {(vp_id, failure_class) for vp_id, failure_class in classes.items()}

    def _extract_failed_vps_with_evidence(self, report: dict) -> Dict[str, Dict[str, Any]]:
        """Like :meth:`_extract_failed_ids` but returns the full
        ``actual_result`` / ``evidence`` text per VP.

        2026-09-12: giving the agent unlimited retries without feedback
        lets it repeat the same failing approach. We collect each round's
        actual evidence so the next round's repair-task-generation
        prompt can show "上次方案完全无效" with the prior round's
        actual_result / evidence verbatim.

        Returns ``{vp_id: {"actual_result": str, "evidence": str}}``.
        When a VP appears in multiple result lists (top-level +
        rounds[-1]), the FIRST occurrence wins so the freshest
        verdict is preferred (top-level is appended first by the
        verifier before snapshot+clear runs).
        """
        out: Dict[str, Dict[str, Any]] = {}
        results_lists: List[List[Dict[str, Any]]] = []
        top_level = report.get("verification_results") or []
        if top_level:
            results_lists.append(top_level)
        rounds_field = report.get("rounds") or []
        if isinstance(rounds_field, list) and rounds_field:
            last_round = rounds_field[-1] if isinstance(rounds_field[-1], dict) else {}
            last_results = last_round.get("results") or []
            if isinstance(last_results, list) and last_results:
                results_lists.append(last_results)
        for results_list in results_lists:
            for r in results_list:
                if not isinstance(r, dict):
                    continue
                if r.get("status") not in ("FAILED", "timeout", "SPLIT", "hard_timeout"):
                    continue
                vp_id = str(r.get("id", ""))
                if not vp_id:
                    continue
                # First occurrence wins (top-level is freshest)
                if vp_id in out:
                    continue
                out[vp_id] = {
                    "actual_result": str(r.get("actual_result", "") or ""),
                    "evidence": str(r.get("evidence", "") or ""),
                    # 2026-10-23 (VP-026): the class the verdict recorded.
                    # Without it the history records every failure as
                    # ``deliverable_defect`` — the class that counts —
                    # and the triage reads a history that says every
                    # failure was a broken deliverable.
                    "failure_class": str(r.get("failure_class", "") or ""),
                    "failure_class_source": str(
                        r.get("failure_class_source", "") or ""
                    ),
                    # 2026-12-29: the attempt-level error facts — what
                    # this attempt hit, as the executor observed it.
                    # The history's ``transport`` rule reads
                    # ``failure_error_class`` and nothing else, so this
                    # is the field that lets the history tell "the
                    # request never arrived" from "the deliverable is
                    # broken".  The excerpt travels with it as the
                    # evidence for that class; it is already redacted
                    # and capped, and the history clamps it again on the
                    # way to disk.
                    "failure_error_class": str(
                        r.get("failure_error_class", "") or ""
                    ),
                    "failure_error_excerpt": str(
                        r.get("failure_error_excerpt", "") or ""
                    ),
                    "failure_error_source": str(
                        r.get("failure_error_source", "") or ""
                    ),
                }

        # 2026-12-12 — a requirement deviation is a failure like any
        # other, so it belongs in the failure history too.
        #
        # The history is what the next round's repair prompt reads as
        # "上次方案完全无效": it shows the model what the previous
        # attempt said. A deviation that never reached the history was
        # invisible to that prompt — the model was asked to fix a
        # deviation it could not read.
        #
        # 2026-12-12 (second review): the deviations are read through
        # the one export (:meth:`_deviation_entries`), and the
        # deviation's **own evidence** travels with the record — the
        # failure output the split sub-point carried used to be dropped
        # on the way in, so the next round's prompt had the description
        # but not the output.
        #
        # A point that is both FAILED and deviant is ONE failure: the
        # description is appended to the record that already exists
        # (first occurrence wins, same rule as the result lists above),
        # and a point that is only deviant gets a record of its own.
        for dev in self._deviation_entries(report):
            vp_id = str(dev.get("vp_id") or "").strip()
            if not vp_id:
                continue
            description = str(dev.get("description") or "")
            dev_evidence = str(dev.get("evidence") or "")
            existing = out.get(vp_id)
            if existing is not None:
                current = str(existing.get("actual_result") or "")
                if description and description not in current:
                    existing["actual_result"] = (
                        f"{current} | requirement deviation: {description}"
                        if current
                        else description
                    )
                current_evidence = str(existing.get("evidence") or "")
                if dev_evidence and dev_evidence not in current_evidence:
                    existing["evidence"] = (
                        f"{current_evidence} | requirement deviation: "
                        f"{dev_evidence}"
                        if current_evidence
                        else dev_evidence
                    )
                existing["requirement_deviation"] = True
                continue
            out[vp_id] = {
                "actual_result": description,
                "evidence": dev_evidence,
                # A deviation says the deliverable does not do what was
                # asked — a broken deliverable, stated (not assumed).
                "failure_class": str(dev.get("failure_class") or ""),
                "failure_class_source": str(
                    dev.get("failure_class_source") or ""
                ),
                "requirement_deviation": True,
            }
        return out
