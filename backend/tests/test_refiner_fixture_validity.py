"""The vendored ``refiner_15`` fixture is the artifact it claims to be.

What this pins
--------------
``backend/tests/fixtures/refiner_15/`` vendors one real product: the
refiner output a real plan produced when task ``15`` was broken up into
``15-1``..``15-4`` and the surviving tasks still pointed at the parent id
``15``. That accident is the reference case for the whole convergence
change — the parser has to expand a parent reference into its children
*and* keep rejecting references that are dangling for real.

The fixture is therefore a contract, not a sample. It is only worth
anything if it cannot be edited into agreeing with whatever the code
under test happens to do, so this file pins four things:

* the shape of the candidate list (49 tasks, the split children present,
  the parent absent, task ``18`` still naming both the parent and the
  children);
* the **bytes** of the vendored copy — a sha256 pin, so changing the
  fixture is a visible, reviewable act rather than a silent one;
* the provenance metadata — the eleven dangling edges and the
  serialization patch that produced them, both re-derivable from the
  fixture itself so the two cannot drift apart;
* the base commit the fixture was captured against, as a full 40
  character sha rather than an abbreviation.

The provenance file carries the sha256 of the **original** product as
well as of the vendored copy. The two differ by exactly one documented
substitution — the account segment of the operator's home-directory
prefix was replaced by the placeholder this repository already uses in
its own docstrings — because the repository's home-path gate
(``static_gates/test_no_local_home_path_in_first_party.py``) forbids a
first-party file from naming one developer's machine, and that gate
reads ``.json`` files under ``backend/``. Everything else in the copy is
byte-identical to the original: the task ids, the titles, the
descriptions, the ``depends_on`` edges, the statuses, the field order.
``provenance.json`` names the substitution and the count so a reviewer
can tell the two hashes apart without guessing.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

#: The vendored fixture directory, resolved from this file's own location
#: so the test does not depend on the working directory the runner
#: happens to use.
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "refiner_15"

#: The vendored candidate list.
FIXTURE_PATH = FIXTURE_DIR / "refiner_15.json"

#: The provenance metadata that travels with it.
PROVENANCE_PATH = FIXTURE_DIR / "provenance.json"

#: sha256 of the vendored copy of the product. Changing the fixture
#: without changing this constant fails ``test_fixture_sha_matches_pin``
#: -- that is the point of the pin.
FIXTURE_SHA256 = (
    "9f2d6466b81643c55f03311c5c8917db12caff46b26be63ad2636676aa7c15f8"
)

#: The commit the fixture was captured against, in full. The plan
#: context pins ``d5ab1972``; this file pins the resolved sha so an
#: abbreviated or truncated value cannot pass for it.
BASE_COMMIT = "d5ab1972bc665b5f1e5068e9e8bb62c217b58328"

#: The four children task ``15`` was split into. They are present in the
#: candidate list; the parent they replaced is not.
SPLIT_CHILDREN = ("15-1", "15-2", "15-3", "15-4")

#: The parent id the split removed. It survives only as a *reference*
#: from the tasks that used to depend on it.
SPLIT_PARENT = "15"

#: The task whose ``depends_on`` names both the parent and the children.
#: It is the reference case the whole convergence change turns on.
DOWNSTREAM_TASK = "18"


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.unit
def test_fixture_has_49_tasks() -> None:
    """The candidate list is the one the accident produced, unmodified.

    The shape below is what the reference case *is*: 49 candidates, the
    parent id gone, its four children present, and one downstream task
    that still names both. A fixture that lost any of these would stop
    being the reference case while still looking like a plausible task
    list, so each is asserted rather than assumed.
    """
    tasks = _load_json(FIXTURE_PATH)["updated_tasks"]

    assert len(tasks) == 49

    ids = [task["id"] for task in tasks]
    assert len(set(ids)) == 49, "task ids must be unique"
    assert SPLIT_PARENT not in ids, (
        f"task {SPLIT_PARENT} was split into {SPLIT_CHILDREN}; the parent "
        "id must not be back in the candidate list"
    )
    for child in SPLIT_CHILDREN:
        assert child in ids, f"split child {child} is missing from the fixture"

    by_id = {task["id"]: task for task in tasks}
    downstream = set(by_id[DOWNSTREAM_TASK]["depends_on"])
    assert SPLIT_PARENT in downstream, (
        f"task {DOWNSTREAM_TASK} must still name the removed parent "
        f"{SPLIT_PARENT} -- that dangling reference is the accident"
    )
    for child in SPLIT_CHILDREN:
        assert child in downstream, (
            f"task {DOWNSTREAM_TASK} must name split child {child}"
        )


@pytest.mark.unit
def test_fixture_sha_matches_pin() -> None:
    """The vendored bytes match the pin, and the pin is the provenance one.

    The fixture's sha256 is pinned twice on purpose: once here, where a
    reviewer reads the constant, and once in ``provenance.json``, where
    the capture is recorded. The two must agree, and the file on disk
    must match them -- a fixture edited without touching either shows up
    as a mismatch rather than as a quietly different test input.
    """
    digest = _sha256(FIXTURE_PATH)

    assert digest == FIXTURE_SHA256, (
        "the vendored fixture does not match its sha256 pin; changing the "
        "fixture is a reviewable act and the pin has to change with it"
    )

    provenance = _load_json(PROVENANCE_PATH)
    assert provenance["vendored_sha256"] == digest
    assert re.fullmatch(r"[0-9a-f]{64}", provenance["source_sha256"])


@pytest.mark.unit
def test_provenance_has_11_edges_and_patch() -> None:
    """The recorded dangling edges and patch are the ones in the fixture.

    Both are re-derived from the fixture and compared, so the metadata
    cannot drift away from the artifact it describes. The counts are
    pinned because they are what the accident report says: eleven
    dangling references, twelve direct dependents of the split subtree,
    and a serialization patch whose entry for task ``18`` names the
    removed parent.
    """
    provenance = _load_json(PROVENANCE_PATH)
    tasks = _load_json(FIXTURE_PATH)["updated_tasks"]
    by_id = {task["id"]: task for task in tasks}

    edges = [tuple(edge) for edge in provenance["dangling_edges"]]
    assert len(edges) == 11, "the accident produced eleven dangling edges"
    assert ("18", "15") in edges
    assert {source for source, _ in edges} == {
        "18", "21", "22", "23", "24", "25", "27", "28", "29", "30", "39",
    }
    assert {target for _, target in edges} == {"15"}

    recomputed = sorted(
        (task["id"], dependency)
        for task in tasks
        for dependency in (task.get("depends_on") or [])
        if dependency not in by_id
    )
    assert sorted(edges) == recomputed, (
        "the recorded dangling edges disagree with the edges the fixture "
        "itself carries"
    )

    patch = provenance["serialized_patch"]
    assert patch["18"] == ["1", "7", "8", "9", "14", "15"]
    assert len(patch) == 25

    dependents = provenance["direct_dependents"]
    assert len(dependents) == 12
    subtree = {SPLIT_PARENT, *SPLIT_CHILDREN}
    assert sorted(dependents) == sorted(
        task["id"]
        for task in tasks
        if subtree & set(task.get("depends_on") or [])
    )


@pytest.mark.unit
def test_provenance_base_commit_is_a_full_sha() -> None:
    """The provenance scalars are present, and the base commit is a full sha.

    ``base_commit`` is the one provenance field a reader cannot check by
    eye: a short sha looks plausible and cannot be resolved. It is
    therefore pinned to the full 40 character form, and the remaining
    scalars -- the source path, the plan id and the capture time -- are
    checked for presence and shape in the same place, because they are
    the metadata that makes the fixture traceable to its origin.
    """
    provenance = _load_json(PROVENANCE_PATH)

    base_commit = provenance["base_commit"]
    assert re.fullmatch(r"[0-9a-f]{40}", base_commit), (
        "base_commit must be the full 40 character sha, not an abbreviation"
    )
    assert base_commit == BASE_COMMIT

    assert provenance["source_path"].endswith(
        "plans/20261210-hitl-lifecycle-overhaul/agent_outputs/refiner_15.json"
    )
    assert re.fullmatch(r"\d{8}-[a-z0-9-]+", provenance["plan_id"])
    assert re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?", provenance["captured_at"]
    )
