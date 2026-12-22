"""The vLoop contract cases have to stay inside the e2e+integration lane.

What this file is
-----------------
VP-026's criterion is "the whole e2e+integration lane exits 0".  That
criterion cannot check itself.  The lane picks its cases with a MARKER
expression -- ``scripts/run_tests.sh`` runs phase 2 as
``-m "(e2e or integration) and not time_sensitive"`` -- so a case that
loses its ``e2e``/``integration`` marker is not run and not failed: it
is DESELECTED, the lane still exits 0, and nothing turns red.

That is not a hypothetical.  The failure set VP-026 reported was
written against a tree that had already moved on: by the time the
report's eighteen node ids were read, most of them had been migrated
to the current contract, and the one thing the report could not say
was whether the lane still *runs* them.  A lane that has stopped
covering a case looks exactly like a lane that is green.

So the contract is pinned here, as data in the tree:

* ``LANE_CONTRACT_NODE_IDS`` -- the eighteen node ids the failing lane
  run reported (``vp_artifacts/VP-026/ci_output.json``).
* Every one of them must still resolve to a real case in this tree.
  A renamed or deleted case is drift, and drift is red.
* Every one of them must be selected by the lane's own marker
  expression.  A case that lost its marker is deselected, and
  deselected is red.
* None of them may be taken out of the lane by a static skip.  Being
  selected is necessary but not sufficient: a skipped case is
  collected, skipped and never run, and the lane still exits 0.
* The list itself is pinned -- its size and its content.  A manifest
  that quietly loses a case leaves every check above green while the
  lane covers one case less than it did: the same hole, one level up.

Why the selection is measured and not assumed
---------------------------------------------
The marker is read with ``pytest --collect-only`` under the SAME
expression and the SAME ini the lane uses (``backend/pytest.ini``,
rootdir ``backend/``), because the lane's selection IS pytest's
selection.  Reading the source with ``ast`` would answer a different
question -- which modules *mention* ``pytest.mark.e2e`` -- not which
cases pytest *runs*.

The negative controls at the bottom exist so the checks above cannot
be vacuous: one hands the checker a manifest with a node id that does
not exist, one collects under an expression that selects nothing, one
collects under the OTHER lane's expression, one hands the skip
checker a module whose case carries a skip, and one hands the
manifest checker a list that lost a case.  Every one of them has to
come back red.
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.e2e]

#: The repository root -- this file is ``backend/tests/e2e/<file>.py``.
REPO_ROOT = Path(__file__).resolve().parents[3]

#: The backend directory, which is pytest's rootdir for every path under
#: ``backend/tests/`` (see ``backend/pytest.ini``).
BACKEND_DIR = REPO_ROOT / "backend"

#: This file's own path, relative to the rootdir the lane collects in.
GATE_FILE = "tests/e2e/test_vloop_fixes_lane_contract.py"

#: The lane's selection expression, copied from ``scripts/run_tests.sh``
#: (``PHASE2_ARGS``).  ``test_the_lane_expression_is_the_one_the_script_runs``
#: checks the copy against the script, so the two cannot drift apart
#: silently.
LANE_MARKER_EXPRESSION = "(e2e or integration) and not time_sensitive"

#: An expression that selects nothing.  It is the negative control for
#: the marker branch: collected under it, every contract case has to be
#: reported as NOT selected.
SELECTS_NOTHING_EXPRESSION = "no_such_marker_vloop_lane_contract"

#: The OTHER lane's expression -- the integration cases only.  The
#: contract is split across the two lanes (the files under
#: ``tests/e2e/`` carry ``pytest.mark.e2e``, the ones under
#: ``tests/integration/`` and ``tests/test_verification_api.py`` carry
#: ``pytest.mark.integration``), so this expression has to select a
#: DIFFERENT subset of the contract than the lane's own expression
#: does.  It is the negative control for the marker branch on the real
#: cases: if the two collections came back the same, "the lane selects
#: them all" would be true for reasons that have nothing to do with
#: the markers.
OTHER_LANE_EXPRESSION = "integration and not time_sensitive"

#: The eighteen node ids the failing e2e+integration lane run reported.
#: They are written the way the lane writes them -- relative to the
#: rootdir the lane collects in (``backend/``) -- so that this list is
#: the report's own failure set, not a paraphrase of it.
LANE_CONTRACT_NODE_IDS = (
    "tests/e2e/plan_scheduler/test_failed_plan_actions_browser_e2e.py::test_panel_offers_two_distinct_actions",
    "tests/e2e/plan_scheduler/test_scheduler_card_collapse_e2e.py::test_card_collapse_flow",
    "tests/e2e/plan_scheduler/test_scheduler_card_collapse_e2e.py::test_collapse_does_not_change_state",
    "tests/e2e/plan_scheduler/test_scheduler_card_interaction_e2e.py::test_click_expands_one_detail_request",
    "tests/e2e/plan_scheduler/test_scheduler_card_live_update_e2e.py::test_detail_updates_in_place_after_state_change",
    "tests/e2e/plan_scheduler/test_scheduler_page_truth_acceptance_e2e.py::test_expand_shows_progress_view_summary",
    "tests/e2e/test_failure_review_hitl_e2e.py::test_failure_review_hitl_end_to_end",
    "tests/e2e/test_quota_park_auto_resume.py::test_park_then_recovery_resumes_execution",
    "tests/e2e/test_quota_park_auto_resume.py::test_stopped_plan_is_not_resumed",
    "tests/e2e/test_quota_park_auto_resume.py::test_two_ticks_dispatch_once",
    "tests/e2e/test_stop_resume_ui_e2e.py::test_stop_then_start_resumes_the_same_session",
    "tests/e2e/test_verification_plan_coexist_companions.py::test_e2e_without_pre_generated_plan_uses_llm_stub",
    "tests/e2e/test_vloop_fixes_e2e.py::test_e2e_3_cross_round_reuse_and_covers_fail_closed",
    "tests/integration/test_judgment_surface_end_to_end.py::test_ci_judgment_surface_entrypoint_end_to_end",
    "tests/integration/test_verification_worker_cli.py::test_cli_emits_facts_and_exits_zero",
    "tests/integration/test_verification_worker_cli.py::test_cli_runs_a_round_and_reports_it_with_the_finished_code",
    "tests/integration/test_vloop_fixes_security.py::test_log_reason_whitelist_has_no_secret_sentinels",
    "tests/test_verification_api.py::TestEndpointContractRegression::test_plan_json_includes_per_vp_timeout",
)

#: How many node ids the contract names.  The count is pinned on its
#: own so that a manifest that quietly lost a case is reported as a
#: count and not only as a digest mismatch.
EXPECTED_CONTRACT_CASE_COUNT = 18

#: The sha256 of the manifest's canonical form -- the node ids sorted,
#: joined by newlines, with a trailing newline.  The manifest above is a
#: hand-maintained list, and a hand-maintained list can be edited by
#: accident: drop one entry and every check above still passes (the
#: dropped case is simply no longer checked) while the lane covers one
#: case less than it did.  Pinning the manifest closes that hole one
#: level up.  Changing the contract deliberately means changing this
#: digest in the same commit.
EXPECTED_CONTRACT_MANIFEST_SHA256 = (
    "5b742a95c69a7c82f13e38ce1abc8d53fff99cfca6aa24c938383047ee79ce8d"
)

#: A collected node id, as ``--collect-only -q`` prints it: the path of
#: the module relative to the rootdir, then the case.
_NODE_ID_LINE = re.compile(r"^tests/\S+\.py::.+$")

#: The lane's expression, as it is written in the gate script.
_LANE_EXPRESSION_IN_SCRIPT = re.compile(r"PHASE2_ARGS=\(-m\s+\"([^\"]+)\"")

#: The script the lane entry point lives in.
_LANE_SCRIPT = REPO_ROOT / "scripts" / "run_tests.sh"

#: How long a collection run may take before the gate gives up on it.
_COLLECT_TIMEOUT_SECONDS = 300


def _target_files(node_ids: tuple[str, ...]) -> list[str]:
    """The module paths the given node ids live in, in first-seen order."""
    files: list[str] = []
    for node_id in node_ids:
        path = node_id.split("::", 1)[0]
        if path not in files:
            files.append(path)
    return files


def _collect_node_ids(targets: list[str], marker_expression: str | None) -> set[str]:
    """The node ids pytest selects for ``targets`` under the expression.

    The run is a real ``pytest --collect-only`` in this checkout, under
    ``backend/pytest.ini`` (the ini the lane resolves) and with the
    lane's own ``--strict-markers``.  The ini's ``addopts`` are dropped
    on purpose: they carry the verbosity, the traceback style and a
    ``-m "not time_sensitive"`` default, and the last one would filter
    the unfiltered collection this function is also asked for.  The
    marker list, the strictness and the rootdir -- the parts that
    decide which cases exist and which of them the lane picks -- are the
    ini's, and they are kept.
    """
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-o",
        "addopts=",
        "-p",
        "no:cacheprovider",
        "--strict-markers",
        "--collect-only",
        "-q",
    ]
    if marker_expression is not None:
        command += ["-m", marker_expression]
    command += list(targets)

    environment = dict(os.environ)
    # The caller's own pytest flags must not decide what is collected.
    environment.pop("PYTEST_ADDOPTS", None)

    completed = subprocess.run(
        command,
        cwd=BACKEND_DIR,
        env=environment,
        capture_output=True,
        text=True,
        timeout=_COLLECT_TIMEOUT_SECONDS,
    )
    # 0 = collected, 5 = collected nothing (every case deselected).  Any
    # other code is a collection error, and an error has to be red
    # rather than an empty set that merely looks like a deselection.
    if completed.returncode not in (0, 5):
        raise AssertionError(
            f"collecting {targets} under {marker_expression!r} failed with "
            f"exit code {completed.returncode}\n"
            f"--- stdout ---\n{completed.stdout}\n"
            f"--- stderr ---\n{completed.stderr}"
        )

    collected: set[str] = set()
    for line in completed.stdout.splitlines():
        candidate = line.strip()
        if not _NODE_ID_LINE.match(candidate):
            continue
        if not (BACKEND_DIR / candidate.split("::", 1)[0]).is_file():
            continue
        collected.add(candidate)
    return collected


def _missing(manifest: tuple[str, ...], collected: set[str]) -> list[str]:
    """The manifest entries the collection does not carry."""
    return [node_id for node_id in manifest if node_id not in collected]


def _manifest_digest(manifest: tuple[str, ...]) -> str:
    """The sha256 of the manifest's canonical form.

    The canonical form is the node ids sorted, joined by newlines, with
    a trailing newline -- so the digest does not depend on the order the
    entries happen to be written in.
    """
    canonical = "\n".join(sorted(manifest)) + "\n"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _manifest_shortfall(manifest: tuple[str, ...]) -> list[str]:
    """The ways the given manifest falls short of the frozen contract.

    An empty list means the manifest is the pinned one.  Every entry of
    a non-empty list names one way it is not.
    """
    problems: list[str] = []
    if len(manifest) != EXPECTED_CONTRACT_CASE_COUNT:
        problems.append(
            f"the manifest names {len(manifest)} cases, not "
            f"{EXPECTED_CONTRACT_CASE_COUNT}"
        )
    duplicates = sorted(
        node_id for node_id in set(manifest) if manifest.count(node_id) > 1
    )
    if duplicates:
        problems.append(
            "the manifest names the same case more than once: "
            + ", ".join(duplicates)
        )
    digest = _manifest_digest(manifest)
    if digest != EXPECTED_CONTRACT_MANIFEST_SHA256:
        problems.append(
            f"the manifest's digest is {digest}, not the pinned "
            f"{EXPECTED_CONTRACT_MANIFEST_SHA256}"
        )
    return problems


def _is_skip_marker(node: ast.AST) -> bool:
    """Is this node a ``pytest.mark.skip`` / ``pytest.mark.skipif``?"""
    target = node.func if isinstance(node, ast.Call) else node
    if not isinstance(target, ast.Attribute):
        return False
    if target.attr not in ("skip", "skipif"):
        return False
    owner = target.value
    # ``pytest.mark.skip`` and a directly imported ``mark.skip`` both
    # count, and so does the called form ``pytest.mark.skipif(cond)``.
    if isinstance(owner, ast.Attribute):
        return owner.attr == "mark"
    if isinstance(owner, ast.Name):
        return owner.id == "mark"
    return False


def _is_skip_call(node: ast.AST) -> bool:
    """Is this node a direct ``pytest.skip(...)`` call?"""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "skip"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "pytest"
    )


def _skipped_cases(source: str) -> set[str]:
    """The case names in ``source`` that a static skip takes out.

    ``source`` is a module's text.  The result carries the names of the
    functions the module's static skips take out:

    * a function carrying a skip marker (or sitting in a class that
      carries one);
    * a function whose own body calls ``pytest.skip()``;
    * every function in the module, when the module's ``pytestmark``
      skips the module.
    """
    tree = ast.parse(source)

    module_skipped = False
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            getattr(target, "id", "") == "pytestmark" for target in node.targets
        ):
            continue
        value = node.value
        elements = (
            value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]
        )
        if any(_is_skip_marker(element) for element in elements):
            module_skipped = True

    skipped: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            if any(_is_skip_marker(decorator) for decorator in node.decorator_list):
                skipped.update(
                    child.name
                    for child in node.body
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                )
            continue
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if module_skipped:
            skipped.add(node.name)
            continue
        if any(_is_skip_marker(decorator) for decorator in node.decorator_list):
            skipped.add(node.name)
            continue
        if any(_is_skip_call(child) for child in ast.walk(node)):
            skipped.add(node.name)
    return skipped


@pytest.fixture(scope="module")
def lane_collections() -> dict[str, set[str]]:
    """What pytest collects for the contract's modules, four ways.

    * ``full``  -- no marker expression: every case in those modules.
    * ``lane``  -- the lane's own expression: the cases the lane runs.
    * ``none``  -- an expression that selects nothing: the negative
      control for the marker branch.
    * ``other`` -- the OTHER lane's expression: the cases the other
      lane runs, which is a different subset of the contract.  It is
      the negative control that tells the two lanes apart.
    """
    targets = _target_files(LANE_CONTRACT_NODE_IDS) + [GATE_FILE]
    return {
        "full": _collect_node_ids(targets, None),
        "lane": _collect_node_ids(targets, LANE_MARKER_EXPRESSION),
        "none": _collect_node_ids(targets, SELECTS_NOTHING_EXPRESSION),
        "other": _collect_node_ids(targets, OTHER_LANE_EXPRESSION),
    }


def test_every_contract_case_still_resolves_to_a_real_case(
    lane_collections: dict[str, set[str]],
) -> None:
    """Every node id in the contract is still a case in this tree.

    A case that was renamed, moved or deleted leaves the contract
    pointing at nothing.  That is drift, and drift is red: the report's
    failure set is only meaningful while it still names cases.
    """
    missing = _missing(LANE_CONTRACT_NODE_IDS, lane_collections["full"])
    assert not missing, (
        "these vLoop lane-contract node ids do not resolve to a case in "
        "this tree (the manifest has drifted):\n"
        + "\n".join(f"  {node_id}" for node_id in missing)
    )


def test_every_contract_case_is_selected_by_the_lane(
    lane_collections: dict[str, set[str]],
) -> None:
    """Every node id in the contract is one the lane actually runs.

    This is the check the lane cannot make about itself.  A case that
    lost its ``e2e``/``integration`` marker is deselected: the lane
    still exits 0, the case is no longer covered by anything, and no
    other test in the tree notices.
    """
    missing = _missing(LANE_CONTRACT_NODE_IDS, lane_collections["lane"])
    assert not missing, (
        "these vLoop lane-contract cases are not selected by the lane's "
        f"own expression {LANE_MARKER_EXPRESSION!r} -- they resolve in "
        "the tree but the lane does not run them (a lost e2e/integration "
        "marker, or a time_sensitive one):\n"
        + "\n".join(f"  {node_id}" for node_id in missing)
    )


def test_this_gate_is_inside_the_lane_it_guards(
    lane_collections: dict[str, set[str]],
) -> None:
    """The gate runs in the lane it guards.

    A gate that sits outside the lane is a gate nobody runs: it would
    report a contract the lane does not enforce.  The cases are taken
    from what pytest collected, so this check does not have to be
    updated when this file grows a case.
    """
    own = sorted(
        node_id
        for node_id in lane_collections["full"]
        if node_id.startswith(f"{GATE_FILE}::")
    )
    assert own, (
        f"{GATE_FILE} defines no case that pytest collects -- this gate "
        "would never run."
    )
    missing = _missing(tuple(own), lane_collections["lane"])
    assert not missing, (
        "this gate is not selected by the lane's own expression "
        f"{LANE_MARKER_EXPRESSION!r}, so the contract it guards is not "
        "enforced by the lane:\n"
        + "\n".join(f"  {node_id}" for node_id in missing)
    )


def test_the_lane_expression_is_the_one_the_script_runs() -> None:
    """The expression this gate collects under is the lane's expression.

    The copy above is what the gate measures with.  If ``run_tests.sh``
    changes its phase-2 expression, this copy is stale and the gate
    would measure a lane that no longer exists -- so the two are
    compared, and a change in the script turns this red.
    """
    source = _LANE_SCRIPT.read_text(encoding="utf-8")
    match = _LANE_EXPRESSION_IN_SCRIPT.search(source)
    assert match is not None, (
        f"{_LANE_SCRIPT} does not carry a readable PHASE2_ARGS marker "
        "expression any more -- this gate can no longer tell which lane "
        "it is guarding."
    )
    assert match.group(1) == LANE_MARKER_EXPRESSION, (
        f"the lane runs {match.group(1)!r} but this gate measures "
        f"{LANE_MARKER_EXPRESSION!r}.  Update the gate's copy (and re-read "
        "the contract below it) when the lane's expression changes."
    )


def test_a_drifted_contract_entry_is_reported_as_missing(
    lane_collections: dict[str, set[str]],
) -> None:
    """Negative control: the resolution check is not vacuous.

    The same checker the contract test uses is handed a manifest with
    a node id that does not exist.  It has to report that one entry --
    otherwise "no case is missing" would be true for reasons that have
    nothing to do with the tree.
    """
    bogus = "tests/e2e/test_quota_park_auto_resume.py::test_case_that_does_not_exist"
    drifted = LANE_CONTRACT_NODE_IDS + (bogus,)
    missing = _missing(drifted, lane_collections["full"])
    assert missing == [bogus], (
        "the checker did not report a node id that is not in the tree; "
        f"it reported {missing!r} instead of {bogus!r}"
    )


def test_a_case_the_lane_would_not_select_is_reported_as_missing(
    lane_collections: dict[str, set[str]],
) -> None:
    """Negative control: the marker check is not vacuous.

    The contract cases are collected under an expression that selects
    nothing.  Every one of them has to be reported as not selected --
    otherwise "the lane selects them all" would hold for reasons that
    have nothing to do with the lane's expression.
    """
    assert not lane_collections["none"], (
        "the negative control collected something; it is supposed to "
        "select nothing"
    )
    missing = _missing(LANE_CONTRACT_NODE_IDS, lane_collections["none"])
    assert len(missing) == len(LANE_CONTRACT_NODE_IDS), (
        "the checker did not report the cases that the lane would not "
        f"select; it reported {len(missing)} of {len(LANE_CONTRACT_NODE_IDS)}"
    )


def test_the_selection_check_tells_the_two_lanes_apart(
    lane_collections: dict[str, set[str]],
) -> None:
    """Negative control: "selected by the lane" is not a constant.

    The contract's cases are collected a second time, under the OTHER
    lane's expression -- the integration cases only.  The contract is
    split across the two lanes, so the two collections have to differ:
    the e2e cases are selected by the lane and not by the other one,
    the integration cases the other way round.

    This is the control that makes the brief's "drop one case's marker
    and the gate must turn red" a standing property instead of a
    one-off experiment.  If the two collections came back identical,
    "the lane selects them all" would be true for reasons that have
    nothing to do with the markers, and the check that is supposed to
    catch a lost marker would catch nothing.
    """
    selected_by_other = _missing(LANE_CONTRACT_NODE_IDS, lane_collections["other"])
    still_selected = [
        node_id
        for node_id in LANE_CONTRACT_NODE_IDS
        if node_id not in selected_by_other
    ]
    assert still_selected, (
        f"the other lane's expression {OTHER_LANE_EXPRESSION!r} selected "
        "none of the contract's cases; the two lanes cannot be told "
        "apart, so the selection check proves nothing"
    )
    assert selected_by_other, (
        f"the other lane's expression {OTHER_LANE_EXPRESSION!r} selected "
        "every contract case; the selection check cannot tell a selected "
        "case from a deselected one"
    )
    e2e_cases = [
        node_id for node_id in selected_by_other if node_id.startswith("tests/e2e/")
    ]
    assert e2e_cases, (
        "the e2e contract cases were still selected by the other lane's "
        f"expression {OTHER_LANE_EXPRESSION!r}; the selection follows the "
        "case's own marker, and this control can no longer see it"
    )
    integration_cases = [
        node_id
        for node_id in still_selected
        if not node_id.startswith("tests/e2e/")
    ]
    assert integration_cases, (
        "none of the integration contract cases was selected by the other "
        f"lane's expression {OTHER_LANE_EXPRESSION!r}; the two lanes "
        "cannot be told apart"
    )


def test_no_contract_case_carries_a_static_skip(
) -> None:
    """No contract case is taken out of the lane by a static skip.

    Being selected by the lane is necessary but not sufficient: a case
    that carries a skip marker is selected, collected and then SKIPPED,
    and the lane still exits 0 without ever having run it.  The failing
    lane run this contract came from reported 24 skipped cases, so a
    skip is a real shape in this lane, not a hypothetical one.

    The forms caught here are the static ones: a ``pytest.mark.skip``
    or ``pytest.mark.skipif`` on the case or on its class, a module
    level ``pytestmark`` that skips the whole module, and a direct
    ``pytest.skip()`` call in the case's own body.

    It deliberately does NOT catch an environment-conditional skip
    inside a helper: the browser cases skip themselves when no browser
    can be driven, which is this repo's documented convention ("a
    browser that is not there is not a pass: the case says so and
    stops"), not a coverage hole.
    """
    offenders: list[str] = []
    for node_id in LANE_CONTRACT_NODE_IDS:
        module = node_id.split("::", 1)[0]
        case = node_id.split("::")[-1]
        source = (BACKEND_DIR / module).read_text(encoding="utf-8")
        if case in _skipped_cases(source):
            offenders.append(node_id)
    assert not offenders, (
        "these vLoop lane-contract cases are taken out of the lane by a "
        "static skip, so the lane selects them but never runs them:\n"
        + "\n".join(f"  {node_id}" for node_id in offenders)
    )


def test_the_skip_checker_reports_a_skipped_case() -> None:
    """Negative control: the skip check is not vacuous.

    The same checker the contract test uses is handed a module whose
    case carries a skip marker.  It has to report that case -- and it
    has to leave a module without a skip alone, so "no case is
    skipped" is not true for reasons that have nothing to do with the
    tree.
    """
    skipped = (
        "import pytest\n"
        "\n"
        "@pytest.mark.skip(reason='not on this machine')\n"
        "def test_contract_case():\n"
        "    pass\n"
    )
    assert "test_contract_case" in _skipped_cases(skipped), (
        "the checker did not report a case that carries a skip marker"
    )
    clean = (
        "import pytest\n"
        "\n"
        "def test_contract_case():\n"
        "    pass\n"
    )
    assert "test_contract_case" not in _skipped_cases(clean), (
        "the checker reported a case that carries no skip"
    )


def test_the_contract_manifest_is_the_frozen_one() -> None:
    """The manifest is still the contract, down to its last entry.

    The manifest above is a hand-maintained list of the cases the
    failing lane run reported.  A hand-maintained list can be edited by
    accident -- a line dropped in a merge, a case "moved out of scope"
    -- and every check above still passes: the dropped case is simply no
    longer checked, the lane covers one case less than it did, and
    everything stays green.  That is the hole this gate exists to
    close, one level up, so the manifest is pinned as well: its size
    and its content, both frozen.

    Changing the contract deliberately means changing this pin in the
    same commit -- the pin is what makes the change deliberate.
    """
    problems = _manifest_shortfall(LANE_CONTRACT_NODE_IDS)
    assert not problems, (
        "the vLoop lane-contract manifest has drifted:\n"
        + "\n".join(f"  {problem}" for problem in problems)
    )


def test_a_manifest_that_lost_a_case_is_reported_as_short() -> None:
    """Negative control: the manifest check is not vacuous.

    The same checker the contract test uses is handed a manifest that
    lost one of its cases.  It has to report that -- otherwise "the
    manifest is the frozen one" would hold for reasons that have
    nothing to do with the manifest.
    """
    shrunk = LANE_CONTRACT_NODE_IDS[:-1]
    problems = _manifest_shortfall(shrunk)
    assert problems, (
        "the checker did not report a manifest that lost a case; the "
        "contract could be narrowed silently"
    )
    assert any(
        f"names {len(shrunk)} cases" in problem for problem in problems
    ), (
        "the checker did not report the lost case by count; it reported "
        f"{problems!r}"
    )
