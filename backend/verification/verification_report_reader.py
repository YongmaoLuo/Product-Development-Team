"""从 verification_report.json 提取 failed VPs 的本地代码 reader。

Why this module exists
----------------------
The repair generator (``backend/repair_generator.py``) previously
contained a three-step LLM chain that *never* read the on-disk
``verification_report.json`` to find failed VPs. Instead it asked the
LLM to re-derive the failures from PRD context, evidence, and
requirement deviations — which round-trips the LLM without ever giving
it the actual ``actual_result`` / ``evidence`` text that the
verification agent already produced.

That bug meant the repair loop silently produced zero repair tasks (the
LLM had no concrete failure to anchor on), so the plan got stuck at
"verification_failed → no repair → stuck".

This module is the local-code reader that closes the gap. It is
deliberately:

  * **LLM-free** — pure disk I/O + JSON parse. The state machine can
    rely on the returned list being byte-stable: same report on disk
    always yields the same list of failed VPs.
  * **Schema-aware** — the verified schema for
    ``verification_report.json`` uses ``verification_results`` (not
    ``verification_points``; that key is for
    ``verification_plan.json``). The two are different files and have
    different keys — see the cross-references in
    ``repair_generator.collect_failure_evidence`` and
    ``orchestrator._extract_failed_ids`` which both read
    ``verification_results``.
  * **Defensive** — every I/O is in its own try/except so a missing or
    corrupt file degrades to an empty list, never a crash. Callers
    decide how to react.

The reader is consumed by
:meth:`verification.orchestrator.VerificationOrchestrator.check_cycle_conditions`
which feeds the failed-VP list into the LLM as evidence so the LLM
can produce concrete ``title / description / acceptance_criteria``
without having to guess what failed.
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple


def _entry_is_infrastructure_unresolved(entry: Any) -> bool:
    """Is this report entry a point the environment never let the round judge?

    2026-11-17 (VP-007).  The infra
    terminal (``infrastructure_unresolved``) says the point was **never
    asked**: its environment kept breaking until the cross-round retry
    budget ran out.  It is read from the entry's own fields, the same way
    ``verification_agent._entry_is_infrastructure_unresolved`` reads it:
    the marker itself, the terminal it names, or the reason code it
    writes.  The **status is not consulted** — the status says
    ``BLOCKED``, which on its own says nothing about *why*.

    The constant comes from :mod:`verification.failure_triage`, so the
    reader and the agent cannot drift apart over the spelling.  The agent
    itself is far too heavy to import here (it drags the whole
    verification phase machinery in), which is why the rule is spelled
    out a second time rather than imported — the same reason
    ``verification.failure_history`` is imported lazily inside the
    functions below.
    """
    if not isinstance(entry, dict):
        return False
    from verification.failure_triage import INFRA_UNRESOLVED_TERMINAL

    if entry.get("infrastructure_unresolved") is True:
        return True
    if str(entry.get("failure_terminal") or "") == INFRA_UNRESOLVED_TERMINAL:
        return True
    return str(entry.get("reason_code") or "") == INFRA_UNRESOLVED_TERMINAL


def _vp_runnable_command(vp_plan: Dict[str, Any]) -> str:
    """Return the VP's runnable shell command, or ``""`` if it has none.

    2026-10-11. ``verification_plan.json`` names the field
    ``evidence_command``; ``test_command`` is the legacy spelling this
    module used to read. All three read sites here checked only
    ``test_command``, a key the plan format does not emit — so every
    one of them was vacuous and the plan's own command was never seen.
    The consequence was silent and total: ``extract_vp_test_commands``
    returned ``{}``, so every repair task reached the executor with
    ``test_command=""`` and its verdict rested on the sub-agent's own
    say-so (``agent._cross_verify`` → ``test_cross_verify_unverified``).

    Resolution order is ``evidence_command`` first, ``test_command`` as
    the compatibility fallback, so a plan written by either writer is
    read. Returns the stripped string, or ``""`` when neither key holds
    a usable non-empty string.

    Note this changes nothing about what ``evidence_command`` *means*
    on the verification side — there it is the corroboration command
    (``verification_ci_runner.py``, ``prompts.py``). This reader is
    choosing to reuse it as the repair round's objective criterion,
    because the thing it replaces is "no command at all, so trust the
    AI", and running the command that exercises the VP's subject is
    the closest objective signal available.
    """
    for key in ("evidence_command", "test_command"):
        value = vp_plan.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


# ---------------------------------------------------------------------------
# 2026-12-13 (third review) — is the deviation a broken deliverable, or a
# broken criterion?
# ---------------------------------------------------------------------------

#: The verification plan's own fields and mechanisms.  A deviation that
#: names one of them **as the thing that is wrong** is talking about the
#: criterion, not about the deliverable — so it buys no repair task.
_PLAN_FIELD_MARKERS: Sequence[str] = (
    "ci_entry",
    "evidence_command",
    "test_command",
    "expected_result",
    "verification_method",
)

#: Phrases that say, in the report's own words, that the criterion or the
#: command is what is broken.  This is the **explicit** self-declaration:
#: the report itself names the defect as one of the criterion's.
_CRITERION_DEFECT_PHRASES: Sequence[str] = (
    "判据缺陷",
    "命令缺陷",
    "判据/命令缺陷",
    "验证点定义",
    "验证计划本身",
    "判定标准本身",
    "criterion defect",
    "command defect",
)

#: Markers that tie a named plan field to the criterion itself: they say
#: the field **should be** something else, or that it **was written**
#: wrong.  A field name alone is not enough — "the implementation does
#: not match ``expected_result``" is a broken deliverable that merely
#: quotes the criterion.
_CRITERION_SELF_REFERENCE_MARKERS: Sequence[str] = (
    "必须是",
    "应为",
    "写成",
    "改成",
    "配置",
    "字段",
    "入口",
    "绝对路径",
    "相对路径",
)

#: "判据" / "判定标准" — the word for the criterion itself.  It only
#: counts when the description also says the criterion is **broken**;
#: "the deliverable does not meet the criterion" is the opposite.
_CRITERION_TERM_MARKERS: Sequence[str] = ("判据", "判定标准")

#: …and the words that say it is broken.
_CRITERION_TERM_DEFECT_MARKERS: Sequence[str] = (
    "缺陷",
    "错误",
    "写错",
    "有问题",
    "本身",
    "不合理",
    "不成立",
    "需要重写",
    "需要修正",
    "须重写",
    "应重写",
    "有误",
)


def deviation_is_criterion_defect(description: Any) -> Tuple[bool, str]:
    """Does this deviation say the **criterion** is what is broken?

    2026-12-13 (third review).  A requirement deviation was read as a
    broken deliverable, always: the report said "this point deviates from
    the requirement" and the framework handed it to the repair model as a
    deliverable to rework.  But some deviations are not about the
    deliverable at all — they are about the **criterion**: the plan's own
    ``ci_entry`` points outside the repository, the plan's command is not
    runnable, the plan defines the point in a way nothing can satisfy.

    The real report of plan ``20261101-80`` says exactly that about
    VP-022, in the report's own words::

        「VP-022 的 ci_entry 被写成仓库外绝对路径 … 本条是判据/命令缺陷，
        不是交付物「有缺陷」的认定。」

    Rewriting the deliverable cannot fix a criterion that was written
    wrong; the framework's own answer for that is
    ``criterion_defect`` — the class that buys **no** repair task and
    goes to the operator instead.

    The rule is **deterministic** and reads only the deviation's own
    description.  It fires when either:

    * the description **declares** it — it names the criterion/command
      defect outright (``判据缺陷`` / ``命令缺陷`` / ``criterion
      defect`` / …); or
    * the description names one of the plan's **own fields**
      (``ci_entry`` / ``evidence_command`` / ``test_command`` /
      ``expected_result`` / ``verification_method``) **and** says the
      field itself is what is wrong (``必须是`` / ``被写成`` / ``入口`` /
      ``绝对路径`` / …); or
    * the description says the criterion itself is broken (``判据`` /
      ``判定标准`` together with a word that says it is broken).

    The rule is deliberately **narrow**, and its bias is fixed: a
    deviation the rule cannot place stays a ``deliverable_defect`` and
    keeps its repair task.  Silently dropping a deviation because the
    wording was unusual would be the far more expensive mistake — the
    plan would be published as fixed while the requirement is still not
    met.  A mis-classified deviation costs one extra repair round; a
    dropped one costs the whole requirement.

    Args:
        description: The deviation's own ``description`` text.

    Returns:
        ``(is_criterion_defect, reason)``.  The reason says **which**
        marker fired, so the classification can be explained to whoever
        reads the record — it is empty when the deviation is not a
        criterion defect.
    """
    text = str(description or "").strip()
    if not text:
        return False, ""
    lowered = text.lower()
    for phrase in _CRITERION_DEFECT_PHRASES:
        if phrase.lower() in lowered:
            return True, (
                f"the deviation declares the criterion itself broken "
                f"({phrase!r})"
            )
    named = [field for field in _PLAN_FIELD_MARKERS if field in lowered]
    if named:
        refs = [marker for marker in _CRITERION_SELF_REFERENCE_MARKERS
                if marker in text]
        if refs:
            return True, (
                f"the deviation names the plan's own field(s) "
                f"{', '.join(named)} as what is wrong"
            )
    for term in _CRITERION_TERM_MARKERS:
        if term in text:
            broken = [marker for marker in _CRITERION_TERM_DEFECT_MARKERS
                      if marker in text]
            if broken:
                return True, (
                    f"the deviation says the criterion itself is broken "
                    f"({term!r} + {broken[0]!r})"
                )
    return False, ""


def deviation_failure_class(
    deviation: Mapping[str, Any],
    defined_vp_ids: Optional[Any] = None,
) -> Tuple[str, str]:
    """The failure class of one deviation — ``(class, reason)``.

    2026-12-13 (third review).  Two facts decide it, and both are
    decided **here** so the reader, the orchestrator and the report
    writer cannot disagree:

    * the point the deviation names is not in the plan (``defined_vp_ids``
      is a set of the plan's ids) → ``criterion_defect``: the criterion
      was never written down, so nothing a rework could do would satisfy
      it.  ``None`` means "the plan is unknown" — an unknown plan has no
      say in the question;
    * the deviation's own description says the criterion is what is
      broken (:func:`deviation_is_criterion_defect`) →
      ``criterion_defect``.

    Anything else is a ``deliverable_defect`` — a failure of the
    deliverable, and the only class that buys a repair task.
    """
    from verification.failure_triage import (
        CRITERION_DEFECT,
        DELIVERABLE_DEFECT,
    )

    vp_id = str(deviation.get("verification_point_id") or "").strip()
    if defined_vp_ids is not None and vp_id and vp_id not in defined_vp_ids:
        return CRITERION_DEFECT, (
            f"the plan does not define {vp_id} — the criterion was never "
            f"written down"
        )
    is_criterion, reason = deviation_is_criterion_defect(
        deviation.get("description"),
    )
    if is_criterion:
        return CRITERION_DEFECT, reason
    return DELIVERABLE_DEFECT, ""


def requirement_deviation_entries(
    report: Any,
    plan: Optional[Mapping[str, Any]] = None,
    *,
    plan_known: Optional[bool] = None,
    report_path: Optional[Any] = None,
    log_paths: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """The report's requirement deviations — **the one** failure-set export.

    2026-12-12 (second review).  A requirement deviation says "this
    point does not do what the requirement asked".  It is a failure of
    the deliverable, and the orchestrator's own failure set has counted
    it as one since 2026-09-08.  But every consumer grew its own copy of
    "what counts as a failure": the reader walked
    ``requirement_deviations`` itself, the history builder walked it
    again, the fingerprint builder walked the *results* only, the
    terminal list walked the results, and the triage payload read
    whatever the results said.  Five readings of one report, four
    answers.

    This function is the single reading.  Every consumer asks it what
    the report's deviations are, and gets the same records: the point,
    the description, the report's own words about it (``type`` /
    ``severity``), its evidence, where in the report it lives, and
    whether the plan still defines the point.

    Two facts are decided **here** and nowhere else:

    * ``definition_missing`` — computed by the same rule the FAILED
      path uses (:func:`verification.failure_history.failure_class_of`
      with the plan's ids), so a deviation naming a point the plan
      never defined is judged exactly like a FAILED verdict naming it:
      a broken *criterion*, not a broken deliverable, and therefore no
      repair task.
    * ``failure_class`` — a deviation is a broken deliverable
      (``deliverable_defect``, ``deterministic``) — unless the point
      is undefined **or the deviation's own description says the
      criterion is what is broken** (2026-12-13, third review), in
      which case the class is ``criterion_defect``, the same class
      the FAILED path gives it.  The rule lives in
      :func:`deviation_failure_class`, so the reader, the orchestrator
      and the report writer cannot drift apart over it.

    Args:
        report: The parsed ``verification_report.json``.
        plan: The plan's points, by id.  ``None`` when the plan is
            unknown.
        plan_known: Whether the plan is authoritative about which
            points exist.  A plan that cannot be read, or that declares
            no point at all, says nothing about "is this point
            defined?" — so ``definition_missing`` stays ``False`` and
            the record keeps the class the report earned.  ``None``
            means "derive it from ``plan``": authoritative iff ``plan``
            is non-empty.
        report_path: The report's own path, used to build the JSON
            pointer that locates each deviation in the file.
        log_paths: Extra evidence paths (the plan's ``logs/*.log``).

    Returns:
        One record per deviation, in the report's order.  Each record
        carries ``vp_id`` / ``id``, ``description``, ``deviation_type``,
        ``severity``, ``evidence``, ``index``, ``pointer``,
        ``evidence_pointer``, ``definition_missing``, ``failure_class``,
        ``failure_class_source`` and ``requirement_deviation`` (always
        ``True``).
    """
    from verification.failure_triage import (
        CRITERION_DEFECT,
        SOURCE_DETERMINISTIC,
    )

    if not isinstance(report, Mapping):
        return []
    deviations = report.get("requirement_deviations") or []
    if not isinstance(deviations, list):
        return []

    defined: Dict[str, Any] = dict(plan or {})
    if plan_known is None:
        plan_known = bool(defined)
    # The plan's ids, as the classifier reads them: ``None`` when the plan
    # is unknown, because an unknown plan has no say in the question
    # "is this point defined?".
    defined_ids = set(defined) if plan_known else None

    report_abs = ""
    if report_path is not None:
        try:
            report_abs = str(Path(report_path).resolve())
        except (OSError, TypeError, ValueError):
            report_abs = str(report_path)

    out: List[Dict[str, Any]] = []
    for idx, dev in enumerate(deviations):
        if not isinstance(dev, Mapping):
            continue
        vp_id = str(dev.get("verification_point_id") or "").strip()
        if not vp_id:
            continue
        # 2026-12-12 (second review): the same rule the FAILED path
        # uses, on the same inputs — a point the plan does not define
        # is a broken *criterion*, not a broken deliverable.
        definition_missing = bool(plan_known and vp_id not in defined)
        # 2026-12-13 (third review): the class is **one** decision, made
        # in one place — :func:`deviation_failure_class`.  It reads the
        # same two facts the FAILED path reads (is the point still
        # defined? and what does the record itself say is wrong?), and
        # adds the third one this round found: a deviation whose own
        # description says the criterion is what is broken is a broken
        # criterion, not a broken deliverable.
        failure_class, class_reason = deviation_failure_class(
            dev, defined_ids,
        )
        entry: Dict[str, Any] = {
            "vp_id": vp_id,
            "id": vp_id,
            "index": idx,
            "description": str(dev.get("description") or ""),
            "deviation_type": str(dev.get("type") or ""),
            "severity": str(dev.get("severity") or ""),
            "evidence": str(dev.get("evidence") or ""),
            "pointer": (
                f"{report_abs}#/requirement_deviations/{idx}/description"
                if report_abs
                else f"#/requirement_deviations/{idx}/description"
            ),
            "evidence_pointer": (
                f"{report_abs}#/requirement_deviations/{idx}/evidence"
                if report_abs
                else f"#/requirement_deviations/{idx}/evidence"
            ),
            "definition_missing": definition_missing,
            "failure_class": failure_class,
            "failure_class_source": SOURCE_DETERMINISTIC,
            # 2026-12-13 (third review): the class and **why** it is that
            # class, said out loud — a record that carries the class
            # without its reason cannot be argued with.
            "criterion_defect": failure_class == CRITERION_DEFECT,
            "criterion_defect_reason": class_reason,
            "requirement_deviation": True,
        }
        out.append(entry)
    return out


def extract_failed_vps_from_report(
    report_path: Path,
    plan_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Read ``verification_report.json`` and return all failed VPs.

    2026-12-12: a **requirement deviation** counts as a failure. The
    report's ``requirement_deviations`` list says "this point does not
    do what the requirement asked", and the orchestrator's own failure
    set has counted those points as failures since 2026-09-08 — but this
    reader walked only ``verification_results``, so the repair path saw
    a round whose failures were all deviations as a round with **no**
    failures. The two readers now answer the same question the same
    way.

    Args:
        report_path: Path to ``verification_report.json`` written by
            :meth:`verification_agent.VerificationAgent.generate_verification_report`.
        plan_path: Optional path to ``verification_plan.json``. When
            provided the reader overlays ``priority`` / ``title`` /
            ``expected_result`` / ``test_command`` from the plan onto
            each failed VP — the report schema only carries the LLM
            judgment (``actual_result`` / ``evidence``), not the test
            command that should be re-run. The orchestrator passes
            this so downstream repair tasks know which command to fix.

    Returns:
        A list of dicts, one per failed VP, each containing:

        * ``id`` — VP ID like ``"VP-034"``.
        * ``title`` — copied from the plan when available, else from
          the report. Empty string when neither file has it.
        * ``priority`` — ``"high"`` / ``"medium"`` / ``"low"`` from
          the plan; defaults to ``"medium"``.
        * ``actual_result`` — what the verification observed.
        * ``evidence`` — concrete evidence the verdict was based on
          (test output, screenshot path, etc.).
        * ``requirement_deviation`` — present and ``True`` when the
          point was selected because of a requirement deviation (and
          the record also carries the deviation's description in
          ``actual_result``).
        * ``test_command`` — only present when ``plan_path`` is given
          and the plan has it.
        * ``expected_result`` — only present when ``plan_path`` is
          given and the plan has it.

        Returns an empty list when the report is missing, unreadable,
        or contains no FAILED entries and no requirement deviations.
        Callers MUST handle the empty case explicitly (e.g. abort the
        repair round with a clear log line, not crash).

    Note:
        ``verification_report.json`` uses ``verification_results`` as
        its per-VP key — NOT ``verification_points``. That key belongs
        to ``verification_plan.json``. Confirmed by reading the actual
        production report at
        ``plans/2026-09-04/verification_report.json``
        on 2026-09-07.
    """
    if not report_path.exists():
        return []

    try:
        with open(report_path, "r", encoding="utf-8") as f:
            report = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []

    plan: Dict[str, Dict[str, Any]] = {}
    if plan_path is not None and plan_path.exists():
        try:
            with open(plan_path, "r", encoding="utf-8") as f:
                plan_data = json.load(f)
            plan = {
                str(vp.get("id", "")): vp
                for vp in (plan_data.get("verification_points") or [])
                if vp.get("id")
            }
        except (OSError, json.JSONDecodeError):
            # Plan overlay is best-effort; an unreadable plan still
            # produces a usable report-derived list.
            plan = {}
    # 2026-12-12 (second review): a plan is authoritative about which
    # points exist only when it **defines** some — the same rule the
    # path-based reader applies (2026-10-25, VP-031).  A plan that
    # cannot be read, or that declares no point, has no say in the
    # question "is this point defined?".
    plan_known = bool(plan)

    # Build the union of result lists: top-level field + last round
    # snapshot. The list of failed-VP entries is appended with a
    # ``id`` dedupe check so the same VP appearing in both (during
    # the snapshot+clear race) doesn't double-count.
    results_lists: List[List[Dict[str, Any]]] = []
    top_level = report.get("verification_results") or []
    if top_level:
        results_lists.append(top_level)
    rounds_field = report.get("rounds") or []
    if isinstance(rounds_field, list) and rounds_field:
        # Take the LAST round snapshot — that holds the most recent
        # failed set after a round_start snapshot+clear.
        last_round = rounds_field[-1] if isinstance(rounds_field[-1], dict) else {}
        last_results = last_round.get("results") or []
        if isinstance(last_results, list) and last_results:
            # Always include the last round snapshot — the ``id``
            # dedupe below handles the case where top-level and
            # rounds[-1].results overlap.
            results_lists.append(last_results)

    failed: List[Dict[str, Any]] = []
    for results_list in results_lists:
        for r in results_list:
            if not isinstance(r, dict):
                continue
            if r.get("status") != "FAILED":
                continue
            vp_id = str(r.get("id", ""))
            if not vp_id:
                continue
            # Dedupe across top-level + rounds[-1].results. Top-level
            # wins as the most recent verdict (it's appended first so
            # its entry is preserved).
            if any(f.get("id") == vp_id for f in failed):
                continue
            vp_plan = plan.get(vp_id, {})
            entry: Dict[str, Any] = {
                "id": vp_id,
                "title": str(
                    r.get("title") or vp_plan.get("title", "") or ""
                ),
                "priority": str(
                    vp_plan.get("priority", "medium") or "medium"
                ),
                "actual_result": str(r.get("actual_result", "") or ""),
                "evidence": str(r.get("evidence", "") or ""),
            }
            # Plan-only fields — only included when the plan exists so the
            # caller can rely on ``"test_command" in entry`` to mean "the
            # plan had a runnable command".
            #
            # 2026-10-11: ``evidence_command`` is the field
            # ``verification_plan.json`` actually carries; ``test_command``
            # is the legacy spelling kept as a fallback alias. Reading only
            # ``test_command`` made every read below vacuous, because that
            # is not the key the plan emits. See ``_vp_runnable_command``.
            if vp_plan:
                _cmd = _vp_runnable_command(vp_plan)
                if _cmd:
                    entry["test_command"] = _cmd
                if vp_plan.get("expected_result"):
                    entry["expected_result"] = str(vp_plan["expected_result"])
            failed.append(entry)

    # The records already collected, by point id — the map the
    # deviation pass folds into, so a point that is both FAILED and
    # deviant stays ONE failure.
    by_id: Dict[str, Dict[str, Any]] = {
        str(f.get("id") or ""): f for f in failed
    }

    # 2026-12-12 — a requirement deviation is a failure like any other.
    #
    # The report's ``requirement_deviations`` list says "this point does
    # not do what the requirement asked".  This reader walked only
    # ``verification_results``, so a round whose failures were all
    # deviations produced an **empty** list — while the orchestrator's
    # own failure set (``_extract_failed_ids``) already counted the same
    # deviations.  The two readers disagreed about the same report, and
    # the repair path followed the one that saw nothing.
    #
    # 2026-12-12 (second review): the deviations are read through the
    # **one** export — :func:`requirement_deviation_entries` — so this
    # reader, the path-based sibling, the history builder, the
    # fingerprint builder, the terminal list and the triage payload all
    # answer "what failed" the same way.
    #
    # The lists are now read as one.  A deviation buys a repair task
    # exactly like a FAILED verdict does; a point that is both FAILED
    # and deviant is ONE failure, not two.
    for dev in requirement_deviation_entries(
        report, plan, plan_known=plan_known, report_path=report_path,
    ):
        vp_id = str(dev.get("vp_id") or "")
        description = str(dev.get("description") or "")
        dev_evidence = str(dev.get("evidence") or "")
        existing = by_id.get(vp_id)
        if existing is not None:
            # Already a failure (a FAILED verdict, or an earlier
            # deviation) — fold the description into that record
            # instead of counting the point twice.
            _fold_deviation_into(existing, "actual_result", description)
            _fold_deviation_into(existing, "evidence", dev_evidence)
            existing["requirement_deviation"] = True
            if not existing.get("evidence_path"):
                existing["evidence_path"] = dev.get("evidence_pointer")
            continue
        vp_plan = plan.get(vp_id, {})
        entry = {
            "id": vp_id,
            "title": str(vp_plan.get("title", "") or ""),
            "priority": str(vp_plan.get("priority", "medium") or "medium"),
            "actual_result": description,
            # 2026-12-12 (second review): the deviation's **own**
            # evidence — the failure output the split sub-point carried.
            # It used to be dropped, so the repair prompt read a
            # deviation with no output to work from.
            "evidence": dev_evidence,
            # Where in the report the evidence lives, so a reader that
            # wants the full text can open exactly that place.
            "evidence_path": dev.get("evidence_pointer"),
            # The point may have no definition in the plan — the same
            # fact the FAILED path computes, from the same rule.  A
            # deviation about a point nobody defined is a broken
            # criterion, not a broken deliverable, and buys no repair
            # task.
            "definition_missing": bool(dev.get("definition_missing")),
            "failure_class": str(dev.get("failure_class") or ""),
            "failure_class_source": str(dev.get("failure_class_source") or ""),
            # The marker the split judge reads to know that this
            # point must not be split.
            "requirement_deviation": True,
            # 2026-12-12 (second review): the deviation is the **only**
            # reason this point is a failure — its own verdict was not
            # a failure (it passed, or it was never judged).  The
            # negative control has to be able to tell this from a point
            # that both FAILED and deviated: the latter's failure is
            # proved by the verdict and its command is red, so its gate
            # stays exactly as it was.
            "requirement_deviation_only": True,
        }
        if vp_plan:
            # 2026-12-13 (third review): a **deviation-only** record
            # carries no runnable command.
            #
            # The VP's command is the check the point **passed** — that is
            # what a deviation *is*.  Stamping it on the record handed
            # the repair path a green command: the orchestrator's negative
            # control read it as green and refused the task, and the
            # executor's pre-flight read it as green and skipped the
            # sub-agent.  The path-based sibling
            # (:func:`extract_failed_vps_with_paths`) never carried a
            # runnable command for a deviation either — it carried a
            # *pointer* to the plan's own field, which is evidence and not
            # an acceptance criterion — so this reader was the odd one
            # out, and the hole reopened the moment the framework went
            # back to it.
            #
            # ``expected_result`` stays: it is the criterion, not a
            # command, and the repair prompt reads it.
            if vp_plan.get("expected_result"):
                entry["expected_result"] = str(vp_plan["expected_result"])
        failed.append(entry)
        by_id[vp_id] = entry

    return failed


# ---------------------------------------------------------------------------
# Path-based variant (2026-09-10 plan — repair evidence without inlining)
# ---------------------------------------------------------------------------


# Long-form fields are summarised, never inlined, so the repair prompt
# stays bounded no matter how big the pytest dump is. 200 chars is enough
# to tell "245 failed, 2935 passed" apart from "connection refused" while
# costing ~1/25 of a 5 KB traceback. The full text stays reachable through
# ``evidence_paths`` — the LLM Reads the file when it needs the detail.
_SUMMARY_LIMIT = 200


def _summarize(text: Any, limit: int = _SUMMARY_LIMIT) -> str:
    """Collapse ``text`` to a single-line summary of at most ``limit`` chars."""
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def _deviation_label(deviation: Dict[str, Any]) -> str:
    """``"<type>: <severity>"`` for a requirement deviation.

    ``""`` when the record names neither field — the deviation still
    counts as a failure, it just has no one-line label to show.

    2026-12-12. The type and the severity are the report's own words
    about the deviation; the label is what the repair prompt reads as
    the failure's evidence line.

    2026-12-13 (third review): the field is read as ``deviation_type``,
    with ``type`` as the compatibility fallback.  The record this is
    called with comes from
    :func:`requirement_deviation_entries`, which names the field
    ``deviation_type`` — the old code read ``type``, a key that record
    does not carry, so the label was **always** the empty string and the
    evidence line said nothing at all.
    """
    dev_type = str(
        deviation.get("deviation_type") or deviation.get("type") or ""
    ).strip()
    severity = str(deviation.get("severity") or "").strip()
    if not dev_type or not severity:
        return ""
    return f"{dev_type}: {severity}"


def _fold_deviation_into(
    entry: Dict[str, Any], field: str, description: str,
) -> None:
    """Fold a deviation's description into a record that is already a failure.

    A point that both FAILED **and** carries a deviation is not two
    failures — it is one failure seen from two angles, and the repair
    task may only be counted once. So the description is **appended** to
    what the record already says rather than replacing it, and the
    append is idempotent: a description that is already in the record
    is not added a second time.

    2026-12-12.
    """
    if not description:
        return
    summary = _summarize(description)
    if not summary:
        return
    current = str(entry.get(field) or "")
    if summary in current:
        return
    entry[field] = (
        f"{current} | requirement deviation: {summary}"
        if current
        else summary
    )


def _collect_log_paths(plan_dir: Path) -> List[str]:
    """Absolute paths of every ``logs/*.log`` under ``plan_dir``."""
    logs_dir = plan_dir / "logs"
    if not logs_dir.is_dir():
        return []
    try:
        return [
            str(p.resolve())
            for p in sorted(logs_dir.glob("*.log"))
            if p.is_file()
        ]
    except OSError:
        return []


def extract_vp_test_commands(plan_path: Path) -> Dict[str, str]:
    """Return ``{vp_id: command}`` for every VP in the plan.

    The returned mapping is still *named* ``test_command`` downstream —
    it is what :class:`~repair_generator.RepairTaskAssembler` stamps
    onto the repair task — but the field it is read from is
    ``evidence_command``, with ``test_command`` as the legacy fallback.
    See :func:`_vp_runnable_command` for why, and for what reading the
    wrong key cost.

    :func:`extract_failed_vps_with_paths` deliberately redacts the
    command into a bounded ``test_command_summary`` (and a
    ``test_command_path`` pointer) so an LLM prompt built from a failed
    VP stays bounded. That is the right shape for *reading*, but the
    repair round needs the **raw** command: it becomes the repair
    task's own ``test_command`` (see ``RepairTaskAssembler.assemble``),
    and the executor's dual-criterion completion rule needs a command
    it can actually run — a truncated summary or a JSON-pointer string
    would just fail with a shell error.

    Only non-empty string values are returned. Returns ``{}`` when the
    plan is missing or malformed — callers treat that as "no command
    available", not as an error.
    """
    if plan_path is None or not Path(plan_path).exists():
        return {}
    try:
        with open(plan_path, "r", encoding="utf-8") as f:
            plan_data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(plan_data, dict):
        return {}

    commands: Dict[str, str] = {}
    for vp in plan_data.get("verification_points") or []:
        if not isinstance(vp, dict):
            continue
        vp_id = str(vp.get("id", "") or "").strip()
        command = _vp_runnable_command(vp)
        if vp_id and command:
            commands[vp_id] = command
    return commands


def extract_failed_vps_with_paths(
    report_path: Path,
    plan_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Path-based sibling of :func:`extract_failed_vps_from_report`.

    The same plan overlay and the same evidence shape, but the long-form
    fields are **not** copied into the returned dicts. (The *selection*
    is slightly wider than the sibling's — see "What is selected"
    below.) Instead each entry carries:

    * ``actual_result_summary`` / ``evidence_summary`` — collapsed to at
      most :data:`_SUMMARY_LIMIT` characters, so an LLM prompt built from
      the whole list stays bounded even when a VP's evidence is a 5 KB
      pytest dump.
    * ``evidence_paths`` — absolute paths the caller (an agent with a
      Read tool) can open for the full text. Report fields are addressed
      with a JSON pointer fragment
      (``<report>#/verification_results/<idx>/actual_result``), plus
      every ``logs/*.log`` under the plan directory.
    * ``test_command_path`` / ``test_command_summary`` /
      ``expected_result_summary`` — the plan overlay, same shape rule.
    * ``failure_class`` / ``failure_class_source`` — the class the report
      recorded for the failure, and where that class came from. The
      repair gate reads the class off the record
      (:func:`repair_generator.select_repairable_failed_vps`), so a
      reader that dropped it would turn every failure into a broken
      deliverable — and hand an out-of-scope check to the repair model.
    * ``definition_missing`` — whether the point still has a definition
      in the plan (2026-10-25, VP-031). A FAILED entry for a point the
      plan does not define is not a broken deliverable: the criterion
      was never written down, so there is nothing a rework could
      satisfy. The record is **kept** — the evidence paths are what an
      operator reads — but the gate refuses it.
    * ``infrastructure_unresolved`` / ``failure_terminal`` /
      ``reason_code`` / ``recommendation`` — the terminal markers and the
      point's own recommendation, copied when the report carries them
      (2026-11-17, VP-007). The router reads the markers to recognise a
      point the environment never judged; the recommendation decides the
      default answer of the question about it.

    Why this exists: ``extract_failed_vps_from_report`` inlines
    ``actual_result`` / ``evidence`` and the repair prompt truncates each
    to 1000 chars. For a VP whose whole point is "which of the 245 failing
    tests", that truncation throws away the actionable part. Returning
    paths instead lets the agent pull exactly the slice it needs.

    The keys ``actual_result`` and ``evidence`` are deliberately ABSENT —
    callers that want the old shape should keep using
    :func:`extract_failed_vps_from_report`.

    **What is selected** (2026-11-17, VP-007): the FAILED verdicts
    **plus** the infra-terminal entries — the points whose environment
    kept breaking until the retry budget ran out, so they were never
    judged.  A terminal entry's status is ``BLOCKED`` (it is not a
    verdict about the deliverable), so a selection rule that read the
    status alone dropped it: the point bought no repair task (correct)
    but also no question and no ``deferred`` record — it vanished.  The
    terminal markers travel with the rebuilt entry so the router can
    recognise it.

    The terminal is recognised by its markers, never by the status: an
    ``environment_blocked`` entry is blocked too, and it has a
    round-level path of its own.

    **What is selected** (2026-12-12): the FAILED verdicts, the
    infra-terminal entries, **and the requirement deviations**. A
    deviation says "this point does not do what the requirement asked";
    it is a failure of the deliverable, and the orchestrator's own
    failure set has counted it as one since 2026-09-08. Selecting it
    here is what makes the round repair it instead of parking on
    ``failures_without_repair_tasks`` with nothing to show for it. The
    entries carry ``requirement_deviation: True``, the deviation's
    description in ``actual_result_summary``, and the report pointer
    ``<report>#/requirement_deviations/<idx>/description`` in
    ``evidence_paths``. A point that is both FAILED and deviant is ONE
    failure: the description is folded into the record that already
    exists, never counted twice.

    Returns an empty list when the report is missing, unreadable, or
    contains neither a FAILED entry, nor an infra-terminal entry, nor a
    requirement deviation.
    """
    # The class rule lives in ``verification.failure_history`` — the
    # module the history records and the repair gate read it from — so
    # the reader, the history and the gate cannot drift apart. The
    # import is inside the function for the same reason
    # ``repair_generator`` keeps its copy there: ``verification``'s
    # ``__init__`` imports the orchestrator, and the orchestrator
    # imports this module.
    from verification.failure_history import (
        failure_class_of,
        failure_class_source_of,
    )

    if not report_path.exists():
        return []

    try:
        with open(report_path, "r", encoding="utf-8") as f:
            report = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []

    plan: Dict[str, Dict[str, Any]] = {}
    plan_known = False
    if plan_path is not None and plan_path.exists():
        try:
            with open(plan_path, "r", encoding="utf-8") as f:
                plan_data = json.load(f)
            points = plan_data.get("verification_points")
            if isinstance(points, list):
                plan = {
                    str(vp.get("id", "")): vp
                    for vp in points
                    if isinstance(vp, dict) and vp.get("id")
                }
                # 2026-10-25 (VP-031, second pass): a plan is
                # authoritative about which points exist only when it
                # **defines** some. A plan that parses but carries no
                # ``verification_points`` (absent key, or an empty list)
                # has no say in the question "is this point defined?" —
                # reading it as "it defines none" turns **every** failure
                # in the report into ``criterion_defect``, which is a
                # conclusion about the criterion that nothing supports.
                #
                # So: unknown stays unknown, and the record keeps the
                # class it states (or the default).
                plan_known = bool(plan)
        except (OSError, json.JSONDecodeError):
            plan = {}

    # ``(results_list, json_pointer_prefix)`` pairs. The prefix is what
    # makes an ``evidence_paths`` entry resolvable: it points at the exact
    # array element the summary was derived from. Top-level results and
    # the last round snapshot are both walked, mirroring
    # :func:`extract_failed_vps_from_report`.
    sources: List[Any] = []
    top_level = report.get("verification_results") or []
    if isinstance(top_level, list) and top_level:
        sources.append((top_level, "/verification_results"))
    rounds_field = report.get("rounds") or []
    if isinstance(rounds_field, list) and rounds_field:
        last_round = rounds_field[-1] if isinstance(rounds_field[-1], dict) else {}
        last_results = last_round.get("results") or []
        if isinstance(last_results, list) and last_results:
            sources.append(
                (last_results, f"/rounds/{len(rounds_field) - 1}/results")
            )

    report_abs = str(report_path.resolve())
    plan_abs = str(plan_path.resolve()) if plan_path is not None else ""
    log_paths = _collect_log_paths(report_path.parent)

    failed: List[Dict[str, Any]] = []
    seen_ids: set = set()
    for results_list, pointer_prefix in sources:
        for idx, r in enumerate(results_list):
            if not isinstance(r, dict):
                continue
            # 2026-11-17 (VP-007): the selection is "a FAILED verdict
            # **or** an infra terminal" — not "a FAILED verdict" alone.
            #
            # A terminal entry's status is ``BLOCKED``, because it is
            # **not** a verdict about the deliverable: the point was
            # never asked.  A rule that read the status alone therefore
            # dropped it, and the point never reached the router — no
            # repair task (right), but also no question and no
            # ``deferred`` record (the silent gap this closes).
            #
            # The status is still not the rule: an ``environment_blocked``
            # entry is blocked too, and it has a round-level path of its
            # own.  Only the terminal markers decide.
            if (
                r.get("status") != "FAILED"
                and not _entry_is_infrastructure_unresolved(r)
            ):
                continue
            vp_id = str(r.get("id", ""))
            # Same dedupe rule as the inlining reader: the top-level
            # array is the most recent verdict and wins.
            if not vp_id or vp_id in seen_ids:
                continue
            seen_ids.add(vp_id)

            vp_plan = plan.get(vp_id, {})
            actual = str(r.get("actual_result", "") or "")
            verdict_evidence = str(r.get("evidence", "") or "")

            # 2026-10-25 (VP-031): 这个 id 在验证计划里还有没有定义？
            #
            # 报告里的一条 FAILED 不等于"交付物坏了"。round 3 的
            # VP-031 从来没有判据 —— 它不在 ``verification_plan.json``
            # 里，所以报告里那条 FAILED 说的不是"产物不对"，而是
            # "这条判据根本没有"。核对定义这件事只能在这里做：reader
            # 是唯一同时拿着报告和计划的地方。
            #
            # 记录**不删**：证据路径留着，操作者要看的正是这条失败说了
            # 什么。判据层拿到的是"没有定义"这个事实，修复层据此不放行。
            definition_missing = bool(plan_known and vp_id not in plan)
            defined_vp_ids = set(plan) if plan_known else None

            evidence_paths: List[str] = []
            if actual:
                evidence_paths.append(
                    f"{report_abs}#{pointer_prefix}/{idx}/actual_result"
                )
            if verdict_evidence:
                evidence_paths.append(
                    f"{report_abs}#{pointer_prefix}/{idx}/evidence"
                )
            evidence_paths.extend(log_paths)

            entry: Dict[str, Any] = {
                "id": vp_id,
                "title": str(r.get("title") or vp_plan.get("title", "") or ""),
                "priority": str(vp_plan.get("priority", "medium") or "medium"),
                "actual_result_summary": _summarize(actual),
                "evidence_summary": _summarize(verdict_evidence),
                "evidence_paths": evidence_paths,
                # 2026-10-23 (VP-026): the class the verdict recorded, so
                # the repair gate can tell a broken deliverable from an
                # out-of-scope check. A report that names no class reads
                # as ``deliverable_defect`` — the class that counts —
                # and the source says the class was assumed, not earned.
                #
                # 2026-10-25 (VP-031): the class is judged against the
                # plan, so a FAILED entry for a point that has no
                # definition reads as ``criterion_defect`` — it is not a
                # broken deliverable, it is a missing criterion.
                "failure_class": failure_class_of(
                    r, defined_vp_ids=defined_vp_ids, vp_id=vp_id,
                ),
                "failure_class_source": failure_class_source_of(
                    r, defined_vp_ids=defined_vp_ids, vp_id=vp_id,
                ),
                # 2026-10-25 (VP-031): the fact the class was derived
                # from, said out loud — a record that carries no class
                # can still carry this one.
                "definition_missing": definition_missing,
            }
            # 2026-11-17 (VP-007): the terminal markers travel with the
            # entry.  The router
            # (``orchestrator._route_failed_vps``) reads them to tell a
            # terminal from a broken deliverable: without them the entry
            # would look like an ordinary failure and buy a repair task
            # — or, with an ``infra`` class, land in ``deferred``
            # without anybody ever being asked.
            for _marker in (
                "infrastructure_unresolved",
                "failure_terminal",
                "reason_code",
            ):
                if _marker in r:
                    entry[_marker] = r[_marker]
            # The recommendation travels too: the HITL question's
            # default answer follows the point's own recommendation.
            if r.get("recommendation"):
                entry["recommendation"] = r["recommendation"]
            if vp_plan:
                # 2026-10-11: point at whichever key actually carries the
                # command. The pointer is handed to the repair agent as
                # "read exactly this location", so a pointer naming a key
                # the plan does not have is worse than emitting none.
                for _cmd_key in ("evidence_command", "test_command"):
                    _raw_cmd = vp_plan.get(_cmd_key)
                    if isinstance(_raw_cmd, str) and _raw_cmd.strip():
                        entry["test_command_path"] = (
                            f"{plan_abs}#/{vp_id}/{_cmd_key}"
                        )
                        entry["test_command_summary"] = _summarize(_raw_cmd)
                        break
                if vp_plan.get("expected_result"):
                    entry["expected_result_summary"] = _summarize(
                        vp_plan["expected_result"]
                    )
            failed.append(entry)

    # The records already collected, by point id — the map the
    # deviation pass folds into, so a point that is both FAILED and
    # deviant stays ONE failure.
    by_id: Dict[str, Dict[str, Any]] = {
        str(f.get("id") or ""): f for f in failed
    }

    # 2026-12-12 — a requirement deviation is a failure like any other.
    #
    # This reader is the one the repair path reads, and until now it
    # walked only ``verification_results``: a round whose failures were
    # all deviations produced an **empty** candidate list, so
    # ``check_cycle_conditions`` took the "no candidates" branch, logged
    # "all 0 failed VP(s) routed to split — no repair tasks generated",
    # and the plan parked on ``failures_without_repair_tasks`` — while
    # ``_extract_failed_ids`` had already counted the very same
    # deviations as failures for the terminal verdict.  One report, two
    # readers, two different answers.
    #
    # 2026-12-12 (second review): the deviations are read through the
    # **one** export — :func:`requirement_deviation_entries` — so this
    # reader, the inlining sibling, the history builder, the fingerprint
    # builder, the terminal list and the triage payload all answer
    # "what failed" the same way.
    #
    # The lists are now read as one.  A deviation buys a repair task
    # exactly like a FAILED verdict does; a point that is both FAILED
    # and deviant is ONE failure, not two.
    for dev in requirement_deviation_entries(
        report, plan, plan_known=plan_known, report_path=report_path,
    ):
        vp_id = str(dev.get("vp_id") or "")
        description = str(dev.get("description") or "")
        dev_evidence = str(dev.get("evidence") or "")
        pointer = str(dev.get("pointer") or "")
        evidence_pointer = str(dev.get("evidence_pointer") or "")
        existing = by_id.get(vp_id)
        if existing is not None:
            # Already a failure (a FAILED verdict, an infra terminal,
            # or an earlier deviation) — fold the description into
            # that record instead of counting the point twice.
            _fold_deviation_into(
                existing, "actual_result_summary", description,
            )
            paths = existing.setdefault("evidence_paths", [])
            for _pointer in (pointer, evidence_pointer):
                if _pointer and _pointer not in paths:
                    paths.append(_pointer)
            existing["requirement_deviation"] = True
            continue
        vp_plan = plan.get(vp_id, {})
        # 2026-12-12 (second review): the deviation's **own** evidence
        # is the failure output.  It used to be dropped in favour of a
        # ``type: severity`` label, so the repair prompt read a
        # deviation with no output to work from.
        evidence_text = dev_evidence or _deviation_label(dev)
        entry = {
            "id": vp_id,
            "title": str(vp_plan.get("title", "") or ""),
            "priority": str(vp_plan.get("priority", "medium") or "medium"),
            "actual_result_summary": _summarize(description),
            "evidence_summary": _summarize(evidence_text),
            "evidence_paths": (
                [p for p in (pointer, evidence_pointer) if p] + list(log_paths)
            ),
            # A deviation says the deliverable does not do what was
            # asked — that is a broken deliverable, and it is the
            # only class that buys a repair task. The class is
            # stated (not assumed) and the source says where it came
            # from, so the repair gate reads it exactly as it reads
            # a verdict's own class.
            #
            # 2026-12-12 (second review): the class comes from the one
            # export, which judges it against the plan the same way the
            # FAILED path does — a point the plan never defines is a
            # broken *criterion*, and buys no repair task.
            "failure_class": str(dev.get("failure_class") or ""),
            "failure_class_source": str(dev.get("failure_class_source") or ""),
            # The fact the class was derived from, said out loud: a
            # record that carries no class can still carry this one.
            "definition_missing": bool(dev.get("definition_missing")),
            # The marker the split judge reads to know that this
            # point must not be split.
            "requirement_deviation": True,
            # 2026-12-12 (second review): the deviation is the **only**
            # reason this point is a failure — its own verdict was not
            # a failure (it passed, or it was never judged).  The
            # negative control has to be able to tell this from a point
            # that both FAILED and deviated: the latter's failure is
            # proved by the verdict and its command is red, so its gate
            # stays exactly as it was.
            "requirement_deviation_only": True,
        }
        if vp_plan:
            for _cmd_key in ("evidence_command", "test_command"):
                _raw_cmd = vp_plan.get(_cmd_key)
                if isinstance(_raw_cmd, str) and _raw_cmd.strip():
                    entry["test_command_path"] = (
                        f"{plan_abs}#/{vp_id}/{_cmd_key}"
                    )
                    entry["test_command_summary"] = _summarize(_raw_cmd)
                    break
            if vp_plan.get("expected_result"):
                entry["expected_result_summary"] = _summarize(
                    vp_plan["expected_result"]
                )
        failed.append(entry)
        by_id[vp_id] = entry
        seen_ids.add(vp_id)

    return failed


# ---------------------------------------------------------------------------
# Round-snapshot helpers (2026-09-08 plan — fix stale Feishu card bug)
# ---------------------------------------------------------------------------


def snapshot_round_results(report_path: Path, round_number: int) -> None:
    """Move the current ``verification_results`` into ``rounds[N-1]``
    so a new round can start with a clean slate.

    Idempotent: if ``rounds[round_number-1]`` already exists, skip.
    The caller is responsible for not double-snapshotting (typically
    the orchestrator only calls this once per round start).

    Why: the Feishu card reads ``verification_results`` directly. If
    round 0 leaves a VP-034=FAILED entry there and round 1 starts
    re-running VP-034, the card shows round 0's stale verdict until
    round 1 finishes its first VP. Snapshotting into ``rounds[N-1]``
    preserves the historical data for audit while clearing the
    top-level array so the card reflects only the current round.
    """
    if not report_path.exists():
        return
    try:
        with open(report_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return
    rounds = data.setdefault("rounds", [])
    if any(r.get("round") == round_number - 1 for r in rounds):
        return  # already snapshotted this round
    prev_results = data.get("verification_results", []) or []
    if not prev_results:
        return  # nothing to snapshot (clean slate already)
    rounds.append({
        "round": round_number - 1,
        "results": prev_results,
        "snapshot_at": datetime.utcnow().isoformat() + "Z",
    })
    data["rounds"] = rounds
    try:
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except OSError:
        pass


def clear_round_results(report_path: Path) -> None:
    """Reset ``verification_results`` so the next round's VPs start fresh.

    The previous round's results remain in ``rounds`` for audit (see
    :func:`snapshot_round_results`). This is the second half of the
    stale-Feishu-card fix — after snapshotting, clearing the
    top-level array makes the next ``vp_complete`` event write the
    new round's results cleanly.
    """
    if not report_path.exists():
        return
    try:
        with open(report_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return
    data["verification_results"] = []
    try:
        with open(report_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except OSError:
        pass