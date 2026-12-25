"""Two model abstractions the protocol model does not have: the round a
start runs, and the baseline a round's change set is computed against.

Why these two live here
-----------------------
The protocol model (``_verification_protocol_model.py``) states the
lifecycle of a verification ROUND: which phase it is in, what its status
is, what the shutdown checkpoint on disk says.  It has no round COUNTER
and no round SCOPE, because F1-F6 never needed one: the incident they
were written for was about a round 3 that came back as a round 1, and the
counter is the fact that decides it.

F7 confronts the model with the real functions, and two of those
functions answer questions the model cannot answer at all:

* ``routes.verification._resolve_start_round`` -- "which round does this
  start run, and is it a resumed one?";
* ``verification_round_scope.record_round_scope`` /
  ``nearest_known_head`` -- "which commit is this round's change set
  computed against?".

So the two abstractions are stated HERE, as models, and
``test_verification_protocol_conformance.py`` confronts them with the real
functions.

How they are written
--------------------
Both are written from the **contract the product states for itself** --
the criteria ``routes.verification._resolve_start_round``'s docstring
enumerates ("(1) an interrupted / parked state is answered FIRST ...
(2) otherwise the round this start runs is derived from the authoritative
counter ... (3) ``released_rounds`` is an AUDIT trail: it never votes ...
(4) a ledger that is missing, empty, ... never raises and never makes the
start skip a round") and the two rules
``verification_round_scope.record_round_scope``'s docstring gives for a
baseline ("就近回落" -- fall back to the nearest round that knows its
commit -- and "幂等保留" -- keep a baseline that is already there).

They are **models**, not copies: a frozen statement of the contract, so
that the real implementation drifting away from it shows up as a
disagreement rather than as a silent change of meaning.  Nothing here is
imported by the production code, and nothing here is derived from the
implementation's control flow.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

#: The statuses that name a round that never finished.
#:
#: A round that is still running, a round the loop stopped, and a round
#: parked for capacity all keep their number and the verdicts they had
#: already collected -- so the start that follows has to pick THAT round
#: back up.  Answering "round + 1" for any of them would relabel
#: half-done work under a round that never ran.
INTERRUPTED_STATUSES: Tuple[str, ...] = ("running", "loop_stopped", "waiting_for_quota")


def released_round_numbers(row: Optional[Mapping[str, Any]]) -> frozenset:
    """The round numbers this row has handed back.

    A round that was blocked before it dispatched anything did not measure
    anything, so it must not consume a round number; the release is
    recorded as ``executor_state["released_rounds"]``.

    The result is a SET: the same round handed back twice is ONE
    hand-back, not two.  An audit record that cannot be read reads as
    "nothing was handed back" -- a start must not die because an audit
    record is odd.
    """
    state = (row or {}).get("executor_state")
    if isinstance(state, (bytes, bytearray)):
        state = state.decode("utf-8", errors="replace")
    if isinstance(state, str):
        import json

        try:
            state = json.loads(state)
        except (TypeError, ValueError):
            return frozenset()
    if not isinstance(state, dict):
        return frozenset()
    released = state.get("released_rounds")
    if not isinstance(released, list):
        return frozenset()
    numbers = set()
    for entry in released:
        if not isinstance(entry, dict):
            continue
        try:
            number = int(entry.get("round"))
        except (TypeError, ValueError):
            continue
        if number > 0:
            numbers.add(number)
    return frozenset(numbers)


def resolve_start_round(
    row: Optional[Mapping[str, Any]],
    checkpoint: Optional[Mapping[str, Any]] = None,
) -> Tuple[int, bool]:
    """The round this start runs, and whether it resumes an interrupted one.

    The four criteria, in the order the contract gives them:

    (1) an interrupted / parked state is answered FIRST -- the stopped or
        parked state wins, and the release ledger is not consulted for it;
    (2) otherwise the round this start runs is derived from the
        authoritative counter and from nothing else;
    (3) the release ledger never votes -- it is asked exactly one
        question: "does the checkpoint name a round that was handed back?";
    (4) a ledger that is missing, empty or malformed never raises and
        never makes the start skip a round.

    A checkpoint that names a HANDED-BACK round claims no round: the
    attempt it describes was thrown away, so it neither reopens that
    number nor moves the start.  A checkpoint that names NO round is an
    interruption trace of its own right.
    """
    row = row or {}
    has_checkpoint = checkpoint is not None
    checkpoint = checkpoint or {}
    current_round = int(row.get("round") or 0)
    status = str(row.get("verification_status") or "").lower()
    checkpoint_round = int(checkpoint.get("verification_round") or 0)

    # (1) the interrupted / parked state wins.
    if status in INTERRUPTED_STATUSES and current_round > 0:
        return current_round, True

    # (3) the ledger is asked one question only, and only when a
    #     checkpoint names a round at all.
    released = (
        released_round_numbers(row) if checkpoint_round > 0 else frozenset()
    )
    if checkpoint_round > 0 and checkpoint_round not in released:
        resume_round = current_round or checkpoint_round
        if resume_round > 0:
            return resume_round, True

    # A checkpoint that names no round is an interruption trace of its own.
    if has_checkpoint and checkpoint_round == 0:
        resume_round = current_round or checkpoint_round
        if resume_round > 0:
            return resume_round, True

    # (2) the counter alone.
    return current_round + 1, False


# ---------------------------------------------------------------------------
# The round scope: which commit a round's change set is computed against
# ---------------------------------------------------------------------------


def known_heads(rounds: Optional[Mapping[Any, Any]]) -> Dict[int, str]:
    """The rounds that know their own commit."""
    heads: Dict[int, str] = {}
    for key, record in (rounds or {}).items():
        try:
            number = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        head = record.get("head_sha")
        if isinstance(head, str) and head.strip():
            heads[number] = head.strip()
    return heads


def nearest_known_head(
    rounds: Optional[Mapping[Any, Any]], number: int
) -> Optional[str]:
    """The nearest round below ``number`` that knows its own commit.

    The baseline of round N used to come from round N-1 only.  When N-1
    was missing (or knew no commit) the baseline was unknown, which makes
    every later reader fall back to a full re-run -- even though the
    commits of the rounds below are still on disk.  The nearest round
    below N that knows its commit is just as good a baseline (the same
    tree, a few commits earlier) and it keeps the change set computable.

    ``None`` when no round below N knows its commit: the baseline stays
    unknown, which is the safe side.

    This is the ROUND-NUMBERED table's rule.  It stays for the tables that
    are keyed by round number; the recorder itself works on instances (see
    :func:`baseline_for_instance`), because a round number is not an
    identity -- the counter can be reset and the same number can then name
    two different rounds.
    """
    heads = known_heads(rounds)
    for candidate in range(int(number) - 1, 0, -1):
        head = heads.get(candidate)
        if head:
            return head
    return None


# ---------------------------------------------------------------------------
# The same contract, stated over round INSTANCES
# ---------------------------------------------------------------------------


def known_instance_heads(
    instances: Optional[Mapping[Any, Any]],
) -> Dict[int, str]:
    """The instances that know their own commit."""
    heads: Dict[int, str] = {}
    for key, record in (instances or {}).items():
        try:
            instance = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        head = record.get("head_sha")
        if isinstance(head, str) and head.strip():
            heads[instance] = head.strip()
    return heads


def nearest_known_instance_head(
    instances: Optional[Mapping[Any, Any]], instance: int
) -> Optional[str]:
    """The nearest instance below ``instance`` that knows its own commit.

    "Below" means **earlier in execution order**, not "with a smaller
    round number": the instance ids are handed out in the order the rounds
    ran, so the neighbour of an instance is the one right before it.

    ``None`` when no instance below knows its commit: the baseline stays
    unknown, which is the safe side.
    """
    heads = known_instance_heads(instances)
    for candidate in sorted(heads, reverse=True):
        if candidate < int(instance):
            return heads[candidate]
    return None


def previous_instance(
    instances: Optional[Mapping[Any, Any]], instance: int
) -> Optional[int]:
    """The instance that ran immediately before ``instance``.

    The round number is not an identity, so "the previous round" is a
    question about execution order: the instance right before this one.
    """
    below = [
        int(key)
        for key in (instances or {})
        if str(key).lstrip("-").isdigit() and 0 < int(key) < int(instance)
    ]
    return max(below) if below else None


def baseline_for_instance(
    instances: Optional[Mapping[Any, Any]],
    instance: int,
    prev_head_sha: Optional[str] = None,
) -> Optional[str]:
    """The baseline an instance's change set is computed against.

    Four rules, in this order:

    * an explicitly given baseline wins -- the caller said which commit;
    * a baseline this instance ALREADY carries is kept -- a rewrite must not
      turn a computable change set back into "unknown", and the caller
      did not ask for a different baseline;
    * otherwise the commit of the **previous instance** -- the round that
      ran immediately before this one, whatever its round number is;
    * otherwise the nearest instance below (in execution order) that knows
      its commit -- the same tree, a few commits earlier.

    ``None`` when nothing is known: the baseline stays unknown and the
    round re-runs in full.
    """
    if prev_head_sha is not None:
        return prev_head_sha
    instances = instances or {}
    existing = instances.get(str(instance))
    if isinstance(existing, dict):
        kept = existing.get("prev_head_sha")
        if isinstance(kept, str) and kept.strip():
            return kept.strip()
    previous = previous_instance(instances, instance)
    if previous is not None:
        candidate = instances.get(str(previous), {}).get("head_sha")
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return nearest_known_instance_head(instances, instance)


def baseline_for(
    rounds: Optional[Mapping[Any, Any]],
    number: int,
    prev_head_sha: Optional[str] = None,
) -> Optional[str]:
    """The baseline round ``number``'s change set is computed against.

    Three rules, in this order:

    * an explicitly given baseline wins -- the caller said which commit;
    * a baseline this round ALREADY carries is kept -- a rewrite must not
      turn a computable change set back into "unknown", and the caller
      did not ask for a different baseline;
    * otherwise the nearest round below this one that knows its commit
      is the baseline -- the same tree, a few commits earlier.

    ``None`` when nothing is known: the baseline stays unknown and the
    round re-runs in full.
    """
    if prev_head_sha is not None:
        return prev_head_sha
    rounds = rounds or {}
    existing = rounds.get(str(number))
    if isinstance(existing, dict):
        kept = existing.get("prev_head_sha")
        if isinstance(kept, str) and kept.strip():
            return kept.strip()
    previous = rounds.get(str(number - 1))
    if isinstance(previous, dict):
        candidate = previous.get("head_sha")
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return nearest_known_head(rounds, number)


def round_entry(
    number: int,
    head_sha: Optional[str],
    prev_head_sha: Optional[str],
    changed: Iterable[str] = (),
) -> Dict[str, Any]:
    """The record one round carries.

    The baseline is part of the record only when it is known: an unknown
    baseline and no baseline have to read the same, or a reader cannot
    tell "this round had no baseline" from "this round's baseline was
    lost".
    """
    entry: Dict[str, Any] = {"round": int(number), "head_sha": head_sha}
    if prev_head_sha is not None:
        entry["prev_head_sha"] = prev_head_sha
    change_list = list(changed)
    if change_list:
        entry["changed"] = change_list
    return entry
