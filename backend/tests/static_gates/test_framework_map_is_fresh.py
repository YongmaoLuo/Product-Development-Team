"""The framework map must match the source it is generated from.

``docs/framework-map/graph.json`` is produced by
``scripts/generate_framework_map.py``, which reads the phase vocabulary and
the transition tables out of ``backend/plan_state.py`` (and a few sibling
modules) with :mod:`ast`.  If those tables change and the map is not
regenerated, the published documentation silently describes a workflow that
no longer exists -- so the map is a build artefact, and a stale one is a
failure, not a warning.

The check runs the generator's own ``--check`` mode as a subprocess: it uses
the repository's Python (not the test runner's interpreter) and exercises
exactly the command a developer would run.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
GENERATOR = REPO_ROOT / "scripts" / "generate_framework_map.py"
GRAPH_JSON = REPO_ROOT / "docs" / "framework-map" / "graph.json"


def test_generator_check_passes():
    """``--check`` must agree with the committed graph.json."""
    result = subprocess.run(
        [sys.executable, str(GENERATOR), "--check"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        "docs/framework-map/graph.json is stale; run "
        "`python3 scripts/generate_framework_map.py` and commit the result.\n"
        "stdout:\n{0}\nstderr:\n{1}".format(result.stdout, result.stderr)
    )


def test_graph_json_shape():
    """The map is seven groups over thirty-eight phases."""
    payload = json.loads(GRAPH_JSON.read_text(encoding="utf-8"))
    assert payload["schema"] == 1
    assert payload["stats"]["phase_count"] == 38
    assert len(payload["groups"]) == 7
    assert len(payload["phases"]) == 38
