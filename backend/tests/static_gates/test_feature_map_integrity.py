"""The feature map has to be a registry a machine can check.

Why this file exists
--------------------
``docs/feature-map.yaml`` is where the decisions behind the visible
surfaces are written down: the sidebar, the scheduler cards, the plan
detail card and the progress strip.  Each decision says what the
surface does, why it does it that way, and — the part that matters
here — **which test enforces it**.

On its own that is a claim.  A reader can believe the map, and nothing
checks whether the belief still matches the repository.  A claim of
that shape rots in several ways, and every one of them is silent:

* a decision is registered with **no enforcement at all** — the map
  reads like coverage, and nothing runs;
* the enforcement it names is a file that **does not exist**, or one
  that has been **skipped** — a skipped test agrees with everything;
* the enforcement it names is a file that **no CI lane runs** — it
  passes on the machine of the person who wrote it and nowhere else;
* the enforcement it names is a file that exists but says nothing about
  the decision any more — the map points at it, and it has moved on.

And the map rots in the other direction too, which is the failure this
file spends most of its effort on:

* a decision may name a **surface the source does not have** — the
  function was renamed or deleted and the map still points at it, so
  the map describes a program that no longer exists;
* the source may grow a **surface nobody registered** — a new renderer
  with no decision behind it, and therefore no rule saying what it is
  allowed to disagree with.

So this file checks both directions: every symbol the map names must
exist in ``frontend/app.js``, and every surface the source is required
to have must be named by a decision.

What this file does not do
--------------------------
It does not run the tests it points at, and it does not judge whether
they are the *right* tests.  What it proves is that the map's links
are live: the file is there, it is not skipped, and a CI lane really
collects it.  Whether the decision is a good one is a review job.

Scope, stated honestly
----------------------
The CI-lane rule reads ``.github/workflows/ci.yml`` as text and asks
whether the workflow names the test file or a directory that contains
it.  It is a text question, not an execution question: it says the
lane is *wired*, which is the part an edit of ``ci.yml`` can silently
undo.  Comment lines are dropped before the search, because a comment
is documentation and not wiring — a gate that accepted a comment would
stay green after somebody deleted the step it described.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import yaml

#: The repository root — three levels up from ``backend/tests/static_gates/``.
REPO_ROOT = Path(__file__).resolve().parents[3]

#: The registry itself.
FEATURE_MAP = REPO_ROOT / "docs" / "feature-map.yaml"

#: The frontend source the map's surfaces are defined in.
APP_JS = REPO_ROOT / "frontend" / "app.js"

#: The workflow that decides which lanes CI runs.
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

#: The fields every decision carries.  A decision missing one of them is
#: not a decision anybody can read: without ``rationale`` there is no
#: reason to appeal to, without ``enforced_by`` there is nothing that
#: checks it, and without ``surface`` there is no surface to appeal to.
DECISION_FIELDS = (
    "id",
    "statement",
    "rationale",
    "surface",
    "enforced_by",
    "golden",
    "critical",
)

#: The fields every feature carries.
FEATURE_FIELDS = ("id", "surface", "decisions")

#: The surfaces the registry has to have a **feature** for.  These are
#: the three places where the product answers "is this plan still in
#: play?", and each of them used to answer on its own.
REQUIRED_FEATURE_SURFACES = (
    "renderSidebar",
    "renderSchedulerCards",
    "schedulerCardDetailHtml",
)

#: The surfaces a **decision** has to cover.  ``renderProgressView`` is
#: on this list because it is the fourth place the answer is read out,
#: and a decision that never mentions it is a decision about a program
#: where that strip does not exist.
REQUIRED_COVERED_SURFACES = (
    "renderSidebar",
    "schedulerCardDetailHtml",
    "renderProgressView",
)

#: The directory the DOM contracts live in.  The lane that runs them
#: is identified by this token plus the test command, and a file under
#: this directory is covered by that lane and not by any pytest lane.
#: It is ``frontend-dom/tests/dom`` and not ``frontend/tests/dom``:
#: the panel under ``frontend/`` must stay four hand-written files, so
#: the npm project the contracts need lives beside it.
FRONTEND_DOM_DIR = "frontend-dom/tests/dom"

#: The command the DOM lane runs.  Without it the lane installs Node
#: and then tests nothing.
FRONTEND_DOM_COMMAND = "npm test"

#: The markers that mean a Python test file does not run.
PYTHON_SKIP_MARKERS = ("mark.skip", "skipif", "pytest.skip")

#: The marker that means a JavaScript test file does not run.
JAVASCRIPT_SKIP_MARKERS = (".skip(",)

#: A function definition in the frontend source.
_FUNCTION_DEFINITION = re.compile(r"function\s+([A-Za-z_$][\w$]*)\s*\(")


# ---------------------------------------------------------------------------
# Reading the registry
# ---------------------------------------------------------------------------


def _load_map(map_path: Path = FEATURE_MAP) -> dict[str, Any]:
    """The feature map at *map_path*, as data.

    The shape is checked here rather than in each test, because every
    test below reads the map through this function: a decision that
    lost a field is a defect in the registry, and every rule about the
    registry has to notice it.
    """
    assert map_path.is_file(), (
        f"{map_path.relative_to(REPO_ROOT)} does not exist, so there is no "
        f"registry of decisions to check. The decisions the visible "
        f"surfaces are built on have to be written down somewhere a "
        f"machine can read them."
    )

    data = yaml.safe_load(map_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), (
        f"{map_path.relative_to(REPO_ROOT)} is not a mapping, so it "
        f"registers nothing"
    )

    features = data.get("features")
    assert isinstance(features, list) and features, (
        f"{map_path.relative_to(REPO_ROOT)} registers no features, so the "
        f"decisions behind the visible surfaces are nowhere"
    )

    for feature in features:
        assert isinstance(feature, dict), (
            f"a feature in {map_path.relative_to(REPO_ROOT)} is not a "
            f"mapping: {feature!r}"
        )
        missing = [field for field in FEATURE_FIELDS if field not in feature]
        assert not missing, (
            f"the feature {feature.get('id')!r} is missing "
            f"{', '.join(missing)}; a feature without a surface has nothing "
            f"to say, and a feature without decisions is a heading"
        )
        decisions = feature["decisions"]
        assert isinstance(decisions, list) and decisions, (
            f"the feature {feature.get('id')!r} registers no decisions"
        )
        for decision in decisions:
            assert isinstance(decision, dict), (
                f"a decision of the feature {feature.get('id')!r} is not a "
                f"mapping: {decision!r}"
            )
            absent = [field for field in DECISION_FIELDS if field not in decision]
            assert not absent, (
                f"the decision {decision.get('id')!r} is missing "
                f"{', '.join(absent)}. Every decision carries all of "
                f"{', '.join(DECISION_FIELDS)}: without a statement there "
                f"is nothing to enforce, and without an enforcement there "
                f"is nothing that checks the statement."
            )

    return data


def _decisions(data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Every decision in the map, with the id of the feature it belongs to."""
    pairs: list[tuple[str, dict[str, Any]]] = []
    for feature in data.get("features") or []:
        feature_id = str(feature.get("id", ""))
        for decision in feature.get("decisions") or []:
            pairs.append((feature_id, decision))
    return pairs


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


def _missing_enforcement_violations(data: dict[str, Any]) -> list[str]:
    """Every critical decision that names no enforcement."""
    violations = []
    for feature_id, decision in _decisions(data):
        if not decision.get("critical"):
            continue
        enforced_by = decision.get("enforced_by") or []
        if not enforced_by:
            violations.append(
                f"the decision {decision.get('id')!r} of the feature "
                f"{feature_id!r} is critical and names no enforced_by. A "
                f"critical decision is one the product cannot afford to get "
                f"wrong, so it has to be checked by something; a decision "
                f"with an empty enforcement is a decision nobody checks."
            )
    return violations


def _artifact_violations(data: dict[str, Any]) -> list[str]:
    """Every problem with the artifacts the map registers."""
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, dict) or not artifacts:
        return [
            "the map registers no artifacts, so the files that hold the "
            "registry and the skill that explains it are not pinned by "
            "anything"
        ]

    violations = []
    paths = [value for value in artifacts.values() if isinstance(value, str)]
    if len(set(paths)) != len(paths):
        violations.append(
            f"the map registers the same artifact path twice: {paths!r}. A "
            f"list that names a path twice says it twice and checks it once."
        )

    for name, path in artifacts.items():
        if not isinstance(path, str) or not path.strip():
            violations.append(f"the artifact {name!r} is not a path")
            continue
        if path.startswith("/") or ".." in PurePosixPath(path).parts:
            violations.append(
                f"the artifact {name!r} is not a repository-relative path: "
                f"{path!r}"
            )
            continue
        if not (REPO_ROOT / path).is_file():
            violations.append(
                f"the artifact {name!r} names {path}, which is not a file in "
                f"this repository. A path that lost its leading dot, or was "
                f"cut short, names a different file — and a registry that "
                f"points at a file that is not there points at nothing."
            )

    skill = artifacts.get("skill")
    if isinstance(skill, str) and skill:
        parts = PurePosixPath(skill).parts
        if not (len(parts) >= 3 and parts[0] == ".claude" and parts[1] == "skills"):
            violations.append(
                f"the skill artifact {skill!r} is not a skill: a skill lives "
                f"in .claude/skills/<name>/SKILL.md, and the leading dot is "
                f"part of the path"
            )
        elif not skill.endswith("/SKILL.md"):
            violations.append(
                f"the skill artifact {skill!r} does not name the skill's "
                f"entry point, which is SKILL.md"
            )

    map_path = artifacts.get("map")
    if isinstance(map_path, str) and map_path:
        if map_path != FEATURE_MAP.relative_to(REPO_ROOT).as_posix():
            violations.append(
                f"the map artifact {map_path!r} does not name this "
                f"registry ({FEATURE_MAP.relative_to(REPO_ROOT).as_posix()!r})"
            )

    return violations


def _skip_markers(path: Path) -> list[str]:
    """The markers in *path* that mean its tests do not run."""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".py":
        return [marker for marker in PYTHON_SKIP_MARKERS if marker in text]
    if path.suffix == ".mjs":
        return [marker for marker in JAVASCRIPT_SKIP_MARKERS if marker in text]
    return []


def _path_violations(data: dict[str, Any]) -> list[str]:
    """Every registered path that is not a real, live file."""
    violations = _artifact_violations(data)

    for feature_id, decision in _decisions(data):
        decision_id = decision.get("id")

        enforced_by = decision.get("enforced_by") or []
        for path in enforced_by:
            if not isinstance(path, str) or not path.strip():
                violations.append(
                    f"the decision {decision_id!r} of the feature "
                    f"{feature_id!r} names an enforcement that is not a path"
                )
                continue
            if path.startswith("/") or ".." in PurePosixPath(path).parts:
                violations.append(
                    f"the decision {decision_id!r} names the enforcement "
                    f"{path!r}, which is not a repository-relative path"
                )
                continue
            target = REPO_ROOT / path
            if not target.is_file():
                violations.append(
                    f"the decision {decision_id!r} of the feature "
                    f"{feature_id!r} names the enforcement {path}, which is "
                    f"not a file in this repository"
                )
                continue
            markers = _skip_markers(target)
            if markers:
                violations.append(
                    f"the decision {decision_id!r} names the enforcement "
                    f"{path}, which is skipped ({', '.join(markers)}). A "
                    f"skipped test agrees with everything, so it enforces "
                    f"nothing."
                )

        for path in decision.get("golden") or []:
            if not isinstance(path, str) or not path.strip():
                violations.append(
                    f"the decision {decision_id!r} of the feature "
                    f"{feature_id!r} names a golden that is not a path"
                )
                continue
            if path.startswith("/") or ".." in PurePosixPath(path).parts:
                violations.append(
                    f"the decision {decision_id!r} names the golden "
                    f"{path!r}, which is not a repository-relative path"
                )
                continue
            if not (REPO_ROOT / path).is_file():
                violations.append(
                    f"the decision {decision_id!r} of the feature "
                    f"{feature_id!r} names the golden {path}, which is not "
                    f"a file in this repository"
                )

    return violations


def _ci_text() -> str:
    """The workflow, without its comments.

    A comment says what a step does; it does not make the runner do it.
    A gate that accepted a comment would stay green after somebody
    deleted the step it described, which is exactly the silent
    deletion this gate exists to catch.
    """
    assert WORKFLOW.is_file(), (
        f"{WORKFLOW.relative_to(REPO_ROOT)} does not exist, so there is no "
        f"CI to say which lanes run the tests the map points at"
    )
    lines = WORKFLOW.read_text(encoding="utf-8").splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith("#"))


def _ancestor_dirs(path: str) -> list[str]:
    """The directories that contain *path*, nearest first.

    The root itself is left out: naming the repository's test tree
    says "some lane collects this", not "this lane runs this", and a
    check that accepts the tree would accept any file under it —
    including a file no lane has ever been told about.
    """
    parts = PurePosixPath(path).parts
    ancestors = ["/".join(parts[:index]) for index in range(len(parts) - 1, 0, -1)]
    return [ancestor for ancestor in ancestors if len(ancestor.split("/")) >= 3]


def _ci_variants(ancestor: str) -> list[str]:
    """The ways the workflow may spell *ancestor*.

    The pytest lanes run with ``working-directory: backend``, so the
    workflow names a test directory as ``tests/unit`` rather than as
    ``backend/tests/unit``.  Both spellings are the same directory, and
    a gate that only understood one of them would pass on the shape it
    knows and miss the other.
    """
    parts = ancestor.split("/")
    variants = [ancestor]
    if parts[0] in ("backend", "frontend", "frontend-dom"):
        variants.append("/".join(parts[1:]))
    return variants


def _is_in_ci_lane(ci_text: str, path: str) -> bool:
    """Does a CI lane run the test file at *path*?"""
    if path.startswith(f"{FRONTEND_DOM_DIR}/"):
        return FRONTEND_DOM_DIR in ci_text and FRONTEND_DOM_COMMAND in ci_text

    if path in ci_text:
        return True

    for ancestor in _ancestor_dirs(path):
        for variant in _ci_variants(ancestor):
            if variant in ci_text:
                return True

    return False


def _ci_lane_violations(data: dict[str, Any]) -> list[str]:
    """Every enforcement that no CI lane runs."""
    ci_text = _ci_text()
    violations = []
    for feature_id, decision in _decisions(data):
        for path in decision.get("enforced_by") or []:
            if not isinstance(path, str) or not path.strip():
                continue
            if _is_in_ci_lane(ci_text, path):
                continue
            violations.append(
                f"the decision {decision.get('id')!r} of the feature "
                f"{feature_id!r} names the enforcement {path}, which no CI "
                f"lane runs. A test that only runs on the machine of the "
                f"person who wrote it proves nothing to anybody else."
            )
    return violations


def _app_js_text() -> str:
    """The frontend source, as text."""
    assert APP_JS.is_file(), (
        f"{APP_JS.relative_to(REPO_ROOT)} does not exist, so there are no "
        f"surfaces for the map to name"
    )
    return APP_JS.read_text(encoding="utf-8")


def _symbol_violations(data: dict[str, Any]) -> list[str]:
    """Every surface the map names that the source does not define."""
    source = _app_js_text()
    defined = set(_FUNCTION_DEFINITION.findall(source))

    violations = []
    for feature in data.get("features") or []:
        symbol = feature.get("surface")
        if symbol not in defined:
            violations.append(
                f"the feature {feature.get('id')!r} names the surface "
                f"{symbol!r}, which frontend/app.js does not define as a "
                f"function"
            )
    for feature_id, decision in _decisions(data):
        symbol = decision.get("surface")
        if symbol not in defined:
            violations.append(
                f"the decision {decision.get('id')!r} of the feature "
                f"{feature_id!r} names the surface {symbol!r}, which "
                f"frontend/app.js does not define as a function"
            )
    return violations


def _coverage_violations(data: dict[str, Any]) -> list[str]:
    """Every surface the source is required to have that nobody registered."""
    feature_surfaces = {
        feature.get("surface") for feature in data.get("features") or []
    }
    decision_surfaces = {
        decision.get("surface") for _, decision in _decisions(data)
    }

    violations = []
    for surface in REQUIRED_FEATURE_SURFACES:
        if surface not in feature_surfaces:
            violations.append(
                f"no feature registers the surface {surface!r}, so the "
                f"decisions behind it are not written down anywhere"
            )
    for surface in REQUIRED_COVERED_SURFACES:
        if surface not in decision_surfaces:
            violations.append(
                f"no decision covers the surface {surface!r}, so nothing "
                f"says what it is allowed to do"
            )
    return violations


def _violations(map_path: Path) -> list[str]:
    """Every rule the registry at *map_path* breaks."""
    data = _load_map(map_path)
    violations: list[str] = []
    violations += _missing_enforcement_violations(data)
    violations += _path_violations(data)
    violations += _ci_lane_violations(data)
    violations += _symbol_violations(data)
    violations += _coverage_violations(data)
    return violations


def _assert_feature_map_is_valid(map_path: Path) -> None:
    """Raise ``AssertionError`` if the registry at *map_path* breaks a rule."""
    violations = _violations(map_path)
    assert not violations, (
        f"{map_path} breaks {len(violations)} rule(s):\n"
        + "\n".join(f"  - {violation}" for violation in violations)
    )


# ---------------------------------------------------------------------------
# The rules, one test each
# ---------------------------------------------------------------------------


def test_every_critical_decision_has_an_enforcement() -> None:
    """A critical decision names at least one test that checks it.

    ``critical`` is the flag that says "the product cannot afford to get
    this wrong".  A critical decision with an empty ``enforced_by`` is
    a decision that reads like a rule and is checked by nothing — and
    the map is the place where a reader would believe it.  So the flag
    is only worth having if the flag obliges the map to name an
    enforcement.
    """
    violations = _missing_enforcement_violations(_load_map())
    assert not violations, (
        f"the feature map registers critical decisions that nothing "
        f"enforces:\n"
        + "\n".join(f"  - {violation}" for violation in violations)
    )


def test_enforcement_paths_exist_and_are_live() -> None:
    """Every path the map names is a file in this repository, and it runs.

    Three ways a registered path can be a lie, all of them silent:

    * the file **is not there** — the decision points at a test that
      was renamed or deleted;
    * the file **skips** — a skipped test agrees with everything, so it
      enforces nothing while looking like evidence;
    * the artifact the map registers **is not there** — the registry
      or the skill that explains it was moved, and the map still points
      at the old address.

    The golden snapshots are registered the same way the tests are: a
    golden that does not exist is not a snapshot of anything.
    """
    violations = _path_violations(_load_map())
    assert not violations, (
        f"the feature map names paths that are not real, live files:\n"
        + "\n".join(f"  - {violation}" for violation in violations)
    )


def test_enforcement_is_in_a_ci_lane() -> None:
    """Every enforcement the map names is collected by a CI lane.

    This is the difference between a check and a claim.  A test that
    only runs on the machine of the person who wrote it says what the
    author believed, and nobody else ever finds out whether it is
    still true.  The workflow is read as text — the question "does a
    lane run this file?" is answerable by looking at what the
    workflow names.
    """
    violations = _ci_lane_violations(_load_map())
    assert not violations, (
        f"the feature map names enforcement that no CI lane runs:\n"
        + "\n".join(f"  - {violation}" for violation in violations)
    )


def test_docs_to_source_symbols_exist() -> None:
    """Every surface the map names is a function in ``frontend/app.js``.

    The map is a description of the program.  When the program changes
    — a renderer renamed, a renderer deleted — a description that is
    not checked becomes a description of a program that no longer
    exists, and it is read as if it were about today's code.
    """
    violations = _symbol_violations(_load_map())
    assert not violations, (
        f"the feature map names surfaces the frontend does not have:\n"
        + "\n".join(f"  - {violation}" for violation in violations)
    )


def test_source_to_docs_surfaces_are_covered() -> None:
    """Every surface the source is required to have is registered.

    The other direction, and the one that catches a *new* renderer: a
    surface nobody registered has no decision behind it, which means
    nothing says what it may disagree with the others about.  That is
    how the three surfaces came to answer the same question three ways
    in the first place.
    """
    violations = _coverage_violations(_load_map())
    assert not violations, (
        f"the feature map does not cover every surface the frontend has:\n"
        + "\n".join(f"  - {violation}" for violation in violations)
    )


def test_missing_enforcement_is_rejected(tmp_path: Path) -> None:
    """The validator refuses a critical decision with no enforcement.

    The negative control.  A gate that has never been shown to go red
    is a gate that might not go red at all — so this builds a copy of
    the real registry, empties the ``enforced_by`` of one critical
    decision, and asks the validator about it.

    The copy is otherwise the real registry on purpose: the map is
    valid apart from the one thing this control removes, so the
    refusal can only be about that thing.  If the validator refused it
    for some other reason, the assertion below would not hold.
    """
    data = _load_map()

    target_feature = ""
    target_decision: dict[str, Any] | None = None
    for feature_id, decision in _decisions(data):
        if decision.get("critical"):
            target_feature = feature_id
            target_decision = decision
            break

    assert target_decision is not None, (
        "the feature map registers no critical decision, so there is "
        "nothing to remove the enforcement from"
    )

    broken = copy.deepcopy(data)
    for feature in broken["features"]:
        if feature.get("id") != target_feature:
            continue
        for decision in feature["decisions"]:
            if decision.get("id") == target_decision.get("id"):
                decision["enforced_by"] = []

    broken_path = tmp_path / "feature-map.yaml"
    broken_path.write_text(
        yaml.safe_dump(broken, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )

    with pytest.raises(AssertionError) as failure:
        _assert_feature_map_is_valid(broken_path)

    message = str(failure.value)
    assert target_decision.get("id") in message, (
        f"the validator refused the registry, but the message does not "
        f"name the decision it refused:\n{message}"
    )
    assert "enforced_by" in message, (
        f"the validator refused the registry, but the message does not "
        f"say that the missing enforcement is the reason:\n{message}"
    )
