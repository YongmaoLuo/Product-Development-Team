"""The framework map must cite code that the running program actually reaches.

``docs/framework-map/graph.json`` is generated from
``docs/framework-map/annotations.json`` and the backend's sources.  The
generator refuses to build a document whose citation has drifted -- the
file must exist, the line must be in range, the anchor must sit on that
line (:func:`citation`).  That proves the *pointer* still holds.  It
does not prove the module is part of the running program: a module can
still be on disk, still have the right line, and still be dead code that
nothing imports any more.

The map described exactly that once.  ``structural_nodes['ver-round']``
pointed at ``backend/verification_orchestrator.py`` -- a module no
production entry point can reach -- and described a two-phase round
(first pass + one recheck) that the backend stopped doing.  The pointer
was valid; the claim was about code the product does not run.

So the generator grows a second, independent check: it reads the
``backend/`` import graph with :mod:`ast` (it parses the sources, it
never imports them) and asks whether the module a citation names is
reachable from a production entry point.  An entry that is *meant* to
describe something the program no longer does says so explicitly --
``"status": "historical"`` plus a note saying why -- and is exempt.

Every case below is a case where the gate must fail loudly:

* a citation whose file is gone,
* a citation whose line has moved out of range,
* a citation whose anchor has moved off its line,
* a citation at a module nothing can reach,
* the same citation once the entry says it is historical,
* the same citation once the entry stops reaching the module,
* the generator's own two modes disagreeing about the failure.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

#: The repository root, three parents up from ``backend/tests/unit/``.
REPO_ROOT = Path(__file__).resolve().parents[3]
GENERATOR = REPO_ROOT / "scripts" / "generate_framework_map.py"
GRAPH_JSON = REPO_ROOT / "docs" / "framework-map" / "graph.json"
ANNOTATIONS_JSON = REPO_ROOT / "docs" / "framework-map" / "annotations.json"

#: The script is loaded by path because ``scripts/`` is not a package on
#: ``sys.path``.  The registered name is unique to this file, so nothing
#: else can collide with it.
_MODULE_NAME = "generate_framework_map_reachability_under_test"

_spec = importlib.util.spec_from_file_location(_MODULE_NAME, GENERATOR)
assert _spec and _spec.loader
gen = importlib.util.module_from_spec(_spec)
sys.modules[_MODULE_NAME] = gen
_spec.loader.exec_module(gen)


# ---------------------------------------------------------------------------
# The four cases a citation can be in
# ---------------------------------------------------------------------------


def _module(tmp_path: Path, name: str = "module.py", text: str = "VALUE = 1\n") -> Path:
    """A throw-away module the citation check can point at."""
    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return target


def test_a_citation_that_still_holds_is_accepted(tmp_path, monkeypatch):
    """The happy path: a file, a line and an anchor that all still agree.

    Without this the three rejections below would prove nothing -- they
    could all be passing because every citation is rejected.
    """
    _module(tmp_path, text="def anchor():\n    return 1\n")
    monkeypatch.setattr(gen, "REPO_ROOT", tmp_path)
    assert gen.citation("module.py", 1, "def anchor(") == {
        "file": "module.py",
        "line": 1,
        "anchor": "def anchor(",
    }


def test_a_citation_at_a_missing_file_is_rejected(tmp_path, monkeypatch):
    """A file that is gone means the map cites a program that is not there."""
    monkeypatch.setattr(gen, "REPO_ROOT", tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        gen.citation("gone.py", 1)
    assert "missing file" in str(excinfo.value)


def test_a_citation_whose_line_is_out_of_range_is_rejected(tmp_path, monkeypatch):
    """A line past the end of the file means the code moved under the map."""
    _module(tmp_path, text="VALUE = 1\n")
    monkeypatch.setattr(gen, "REPO_ROOT", tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        gen.citation("module.py", 99)
    assert "out of range" in str(excinfo.value)


def test_a_citation_whose_anchor_has_moved_is_rejected(tmp_path, monkeypatch):
    """An anchor that is no longer on its line means the code was renamed.

    The line still exists, so only the anchor can catch this -- and the
    anchor is what a reader uses to find the code in the first place.
    """
    _module(tmp_path, text="def moved():\n    return 1\n")
    monkeypatch.setattr(gen, "REPO_ROOT", tmp_path)
    with pytest.raises(SystemExit) as excinfo:
        gen.citation("module.py", 1, "def anchor(")
    assert "no longer contains" in str(excinfo.value)


# ---------------------------------------------------------------------------
# The reachability check, on a synthetic module graph
# ---------------------------------------------------------------------------


def _synthetic_backend(tmp_path: Path) -> Path:
    """A minimal backend tree: an entry that imports A, A that imports B,
    and C that nothing imports.

    The tree is deliberately tiny: it must not depend on how the real
    ``backend/`` happens to be wired today, or the test would be a
    change-detector for the wrong thing.
    """
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "entry.py").write_text("import a\n", encoding="utf-8")
    (backend / "a.py").write_text("import b\n", encoding="utf-8")
    (backend / "b.py").write_text("VALUE = 1\n", encoding="utf-8")
    (backend / "c.py").write_text("VALUE = 2\n", encoding="utf-8")
    return backend


def _annotation(file: str, historical: bool = False) -> dict:
    """One annotation entry pointing at ``file``."""
    entry = {
        "label": "验证轮次",
        "stage": "verification",
        "desc": "",
        "file": file,
        "line": 1,
    }
    if historical:
        entry["status"] = "historical"
        entry["historical_note"] = "kept on purpose"
    return {"structural_nodes": {"probe": entry}}


def test_a_module_the_entry_reaches_is_accepted(tmp_path):
    """The reachable case: the entry imports A, A imports B, so B is live."""
    backend = _synthetic_backend(tmp_path)
    problems = gen.check_annotation_reachability(
        _annotation("backend/b.py"), backend, ["backend/entry.py"]
    )
    assert problems == []


def test_a_module_nothing_reaches_is_rejected(tmp_path):
    """The dead case: C has no incoming edge, so nothing can reach it.

    The failure has to name *which* reference failed and *which* module
    is unreachable -- a bare "the map is wrong" would leave the author
    guessing.
    """
    backend = _synthetic_backend(tmp_path)
    problems = gen.check_annotation_reachability(
        _annotation("backend/c.py"), backend, ["backend/entry.py"]
    )
    assert len(problems) == 1, problems
    assert "backend/c.py" in problems[0]
    assert "structural_nodes.probe" in problems[0]


def test_an_explicitly_historical_entry_is_accepted(tmp_path):
    """A historical entry may describe what the program no longer does.

    The exemption has to be explicit -- a status field plus a note
    saying why -- so that "this citation is dead" is a decision somebody
    made, not an accident the generator tolerates.
    """
    backend = _synthetic_backend(tmp_path)
    problems = gen.check_annotation_reachability(
        _annotation("backend/c.py", historical=True), backend, ["backend/entry.py"]
    )
    assert problems == []


def test_dropping_the_import_makes_the_target_unreachable(tmp_path):
    """The judgment is about the graph, not about a hard-coded file list.

    Removing the edge from the entry to A makes A unreachable, and A
    must then be rejected -- if it were not, the check would be reading a
    list of filenames rather than the import graph.
    """
    backend = _synthetic_backend(tmp_path)
    (backend / "entry.py").write_text("pass\n", encoding="utf-8")
    problems = gen.check_annotation_reachability(
        _annotation("backend/a.py"), backend, ["backend/entry.py"]
    )
    assert problems, "A became unreachable but the check accepted it"
    assert "backend/a.py" in problems[0]


def test_the_graph_is_read_without_executing_the_modules(tmp_path):
    """The modules are parsed, never imported.

    A module whose top level raises proves it: if the generator
    imported it to build the graph, this test would blow up instead of
    reporting that the module is reachable.
    """
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "entry.py").write_text("import exploding\n", encoding="utf-8")
    (backend / "exploding.py").write_text(
        "raise RuntimeError('the generator imported a module')\n", encoding="utf-8"
    )
    problems = gen.check_annotation_reachability(
        _annotation("backend/exploding.py"), backend, ["backend/entry.py"]
    )
    assert problems == []


def test_an_unknown_status_is_refused(tmp_path):
    """A status the generator does not know is a mistake, not a bypass.

    If any status other than ``historical`` were accepted, the mark
    would stop meaning "this is deliberately about the past" and would
    become a way to silence the gate.
    """
    backend = _synthetic_backend(tmp_path)
    annotations = _annotation("backend/b.py")
    annotations["structural_nodes"]["probe"]["status"] = "deprecated"
    problems = gen.check_annotation_reachability(
        annotations, backend, ["backend/entry.py"]
    )
    assert problems, "an unknown status must be refused"
    assert "unknown status" in problems[0]


def test_a_historical_entry_must_say_why(tmp_path):
    """A historical entry without a note is a bypass with no explanation."""
    backend = _synthetic_backend(tmp_path)
    annotations = _annotation("backend/b.py")
    annotations["structural_nodes"]["probe"]["status"] = "historical"
    problems = gen.check_annotation_reachability(
        annotations, backend, ["backend/entry.py"]
    )
    assert problems, "a historical entry without a note must be refused"
    assert "historical_note" in problems[0]


# ---------------------------------------------------------------------------
# The two modes of the generator
# ---------------------------------------------------------------------------


def _run_generator(args, cwd=REPO_ROOT) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(GENERATOR)] + list(args),
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )


def test_check_passes_on_the_current_tree():
    """The committed map is in step with the sources it was read from."""
    result = _run_generator(["--check"])
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_one_byte_drift_is_caught(tmp_path):
    """``--check`` compares the regenerated map with the committed one.

    The comparison is what makes the map a build artefact: a byte of
    drift has to be an exit code, not a difference nobody reads.
    """
    out = tmp_path / "graph.json"
    written = _run_generator(["--out", str(out)])
    assert written.returncode == 0, written.stdout + written.stderr
    payload = out.read_text(encoding="utf-8")
    drifted = payload.replace('"schema": 2', '"schema": 3', 1)
    assert drifted != payload, "the test did not actually change a byte"
    out.write_text(drifted, encoding="utf-8")
    checked = _run_generator(["--check", "--out", str(out)])
    assert checked.returncode == 1
    assert "stale" in checked.stderr


def _generator_tree(tmp_path: Path, annotations: dict) -> Path:
    """A tree the generator can be run in.

    The script is **copied**, never symlinked: the generator resolves its
    own path to find the repository root, and a symlink would resolve
    back to the real tree.  ``backend/`` is symlinked, because the whole
    point is to run against the real sources.
    """
    root = tmp_path / "tree"
    (root / "scripts").mkdir(parents=True)
    (root / "docs" / "framework-map").mkdir(parents=True)
    shutil.copy2(GENERATOR, root / "scripts" / "generate_framework_map.py")
    (root / "backend").symlink_to(REPO_ROOT / "backend")
    (root / "docs" / "framework-map" / "annotations.json").write_text(
        json.dumps(annotations, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    shutil.copy2(GRAPH_JSON, root / "docs" / "framework-map" / "graph.json")
    return root


def _annotations_naming_the_dead_module() -> dict:
    """The real annotations, with ``ver-round`` pointed back at the dead module.

    The citation stays *valid* -- the file is there, the line is there,
    the anchor is there -- so the reachability check is the only thing
    that can reject it.  That is what isolates the gate.
    """
    annotations = json.loads(ANNOTATIONS_JSON.read_text(encoding="utf-8"))
    entry = annotations["structural_nodes"]["ver-round"]
    entry["file"] = "backend/verification_orchestrator.py"
    entry["line"] = 163
    entry["anchor"] = "def run_two_phase_round"
    entry["desc"] = "一轮 = first_pass + 至多一次 recheck（backend/verification_orchestrator.py:163）。"
    return annotations


def test_the_dead_reference_fails_both_modes_the_same_way(tmp_path):
    """The generate path and ``--check`` must fail identically.

    Two modes that disagree about a failure are worse than one mode
    that fails: a developer would regenerate the map, see it succeed,
    and never learn that the map is wrong.
    """
    root = _generator_tree(tmp_path, _annotations_naming_the_dead_module())
    script = root / "scripts" / "generate_framework_map.py"
    checked_out = root / "docs" / "framework-map" / "graph.json"

    generated = subprocess.run(
        [sys.executable, str(script), "--out", str(tmp_path / "written.json")],
        capture_output=True,
        text=True,
    )
    checked = subprocess.run(
        [sys.executable, str(script), "--check", "--out", str(checked_out)],
        capture_output=True,
        text=True,
    )
    assert generated.returncode != 0, "the generate path accepted a dead citation"
    assert checked.returncode != 0, "--check accepted a dead citation"
    assert generated.stderr == checked.stderr, (
        "the two modes disagree about the failure:\n"
        "generate: {0}\ncheck:    {1}".format(generated.stderr, checked.stderr)
    )
    assert "verification_orchestrator.py" in generated.stderr


# ---------------------------------------------------------------------------
# The published map
# ---------------------------------------------------------------------------


def _ver_round_node() -> dict:
    payload = json.loads(GRAPH_JSON.read_text(encoding="utf-8"))
    return next(node for node in payload["structural_nodes"] if node["id"] == "ver-round")


def test_the_published_ver_round_does_not_name_the_dead_module():
    """The published map must not describe the module that is not run.

    This is the defect the gate exists for: the map used to say a round
    was "first pass + one recheck" and cite the module that implements
    it -- a module the backend stopped importing.
    """
    node = _ver_round_node()
    serialized = json.dumps(node, ensure_ascii=False)
    assert "verification_orchestrator" not in serialized, serialized


def test_the_ver_round_citation_still_holds():
    """The published pointer must survive the generator's own check.

    The map is regenerated from the annotations, so the annotation is
    the source of truth -- but if the two ever disagree, the map is
    showing something the source does not say.
    """
    node = _ver_round_node()
    entry = json.loads(ANNOTATIONS_JSON.read_text(encoding="utf-8"))[
        "structural_nodes"
    ]["ver-round"]
    assert (node["file"], node["line"]) == (entry["file"], entry["line"])
    cited = gen.citation(entry["file"], entry["line"], entry.get("anchor"))
    assert cited["file"] == entry["file"]
    assert cited["line"] == entry["line"]


def test_the_ver_round_names_a_module_the_product_can_reach():
    """The module the round description points at is live.

    The reachability set is computed from the real sources, so this
    fails the moment the round moves into a module nothing imports.
    """
    entry = json.loads(ANNOTATIONS_JSON.read_text(encoding="utf-8"))[
        "structural_nodes"
    ]["ver-round"]
    reachable = gen.reachable_backend_modules(
        REPO_ROOT / "backend", gen.PRODUCTION_ENTRIES
    )
    assert entry["file"].startswith("backend/")
    assert entry["file"][len("backend/") :] in reachable, entry["file"]


def test_the_whole_annotation_file_passes_the_reachability_gate():
    """Every annotation in the file points at live code.

    One entry at a time would hide a second stale reference; the gate
    is meant to hold for the file as a whole.
    """
    annotations = json.loads(ANNOTATIONS_JSON.read_text(encoding="utf-8"))
    problems = gen.check_annotation_reachability(
        annotations, REPO_ROOT / "backend", gen.PRODUCTION_ENTRIES
    )
    assert problems == [], problems
