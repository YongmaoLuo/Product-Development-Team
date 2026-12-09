"""The HITL binding of a new plan falls back to the deployment's default.

What this file pins
-------------------
``bind_hook_for_plan`` is the one place both plan-creation doors hand
their origin to, and that origin decides *who is asked* about a plan's
decisions.  Two rules decide the answer, and they are the two halves
of one contract:

1. **A caller that names a target keeps it — verbatim.**  The value is
   not completed from the configuration, not overridden and not
   interpreted.  A half-named target (a destination with no session, or
   a session with no destination) stays exactly as incomplete as it was
   given, and a plan whose target is incomplete asks nobody.
2. **A caller that names no target gets the deployment's default.**
   The default lives in ``backend/config.yaml``'s ``hitl`` section, so
   it is a deployment setting rather than a constant in the code.  It
   exists because the alternative is that the questions scatter across
   whichever sessions happened to create plans — a question nobody
   notices is a question that is never answered.

And one degradation that has to hold in every direction: a default
that cannot be read — a missing section, an empty section, a value that
is not a string, a configuration file that is not valid YAML, a
configuration file that is not there at all — leaves the plan asking
nobody.  It never raises, because a plan whose target cannot be
decided is still a plan, and a plan with no hooks is a state a plan
already knows how to be in.

The default is a **creation-time** default: it is consulted while the
plan's own ``hitl_config.json`` is being written, and the plan reads
that file and nothing else afterwards.  So the assertions below read
the file back through ``hooks.config.load_for_plan`` — the reader of
record — rather than trusting the value the writer handed back, and one
of them changes the configuration afterwards to prove the plan's own
answer did not move with it.

The configuration is injected, never inherited from the machine: each
test points ``backend/config.py``'s ``DEFAULT_CONFIG_PATH`` at a file
the test owns.  The suite therefore asserts the same thing on every
machine, and the deployment's real ``config.yaml`` is never consulted
by a test.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import config  # noqa: E402
from hooks.config import HITL_CONFIG_FILENAME, load_for_plan  # noqa: E402

# ``server`` is imported before ``routes.fast_lane`` on purpose.  The
# lane late-binds into ``server``, and ``server`` imports the lane at
# the bottom of its own file, so the two modules import each other:
# starting from the lane would find the server halfway through its own
# import, and the lane's request model would not exist yet.  Starting
# from the server, the cycle closes in the order both halves expect.
import server  # noqa: E402,F401
from routes.fast_lane import bind_hook_for_plan  # noqa: E402


#: A configuration that names a default target, written the way an
#: operator writes one.
DEFAULT_CONFIG = (
    "hitl:\n"
    "  default_destination: grp-default\n"
    "  default_session_id: sess-default\n"
)


@pytest.fixture
def deployment_config(tmp_path, monkeypatch):
    """Point the backend's own configuration at a file this test owns.

    The configuration is read through ``backend.config.load_config``,
    which resolves its default path from ``DEFAULT_CONFIG_PATH`` at call
    time — so redirecting that one constant redirects every read, and
    the machine's real ``config.yaml`` is never the thing under test.
    """
    path = tmp_path / "deployment-config.yaml"

    def _install(text: str) -> Path:
        path.write_text(text, encoding="utf-8")
        monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", path)
        return path

    return _install


def _plan_dir(tmp_path, name: str = "plan-1") -> Path:
    """A plan directory of its own, so the test writes nothing shared."""
    plan_dir = tmp_path / name
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _on_disk(plan_dir: Path) -> Dict[str, Any]:
    """The stored document, read straight off the disk."""
    return json.loads(
        (plan_dir / HITL_CONFIG_FILENAME).read_text(encoding="utf-8")
    )


def _argv(plan_dir: Path) -> List[str]:
    """The argv the dispatcher will run, read back from the plan's file.

    The hook is the delivery command itself, so what is asserted is the
    argv: the delivery module, and the project and session the plan was
    bound to.  The argv is read back with ``shlex.split`` rather than by
    re-implementing the quoting.
    """
    hooks = load_for_plan(plan_dir)["hooks"]
    assert len(hooks) == 1, (
        f"the plan was not bound to anybody: {hooks!r}"
    )
    assert hooks[0]["kind"] == "cmd"
    return shlex.split(hooks[0]["command"])[3:]


# ---------------------------------------------------------------------------
# A caller that names a target keeps it
# ---------------------------------------------------------------------------


def test_the_callers_target_is_used_verbatim(deployment_config, tmp_path):
    """A caller that names a target is bound to exactly that target.

    The configuration names a default as well, and it must not win: the
    caller's answer is the answer, and the default only answers for a
    caller that asks nothing.
    """
    deployment_config(DEFAULT_CONFIG)
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir, "grp-caller", "sess-caller")

    assert _argv(plan_dir) == [
        "--project",
        "grp-caller",
        "--session",
        "sess-caller",
    ]


def test_a_destination_without_a_session_is_not_completed(deployment_config, tmp_path):
    """A half-named target stays half-named.

    The caller named a destination, so the caller has answered — and the
    answer it gave is incomplete.  The configuration's session is not
    spliced into it: a project and a session key are two halves of one
    address, and half of an address from one place and half from
    another is an address to nowhere.
    """
    deployment_config(DEFAULT_CONFIG)
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir, "grp-caller", None)

    on_disk = _on_disk(plan_dir)
    assert on_disk["source"] == "", (
        f"the configuration's session was spliced into the caller's "
        f"half-named target: {on_disk!r}"
    )
    assert load_for_plan(plan_dir)["hooks"] == [], (
        "a plan with a destination and no session has nobody to ask, and "
        "the configuration must not make it deliverable"
    )


def test_a_session_without_a_destination_is_not_completed(deployment_config, tmp_path):
    """The other half of the same rule, and for the same reason.

    A session key without a project names no place, so the plan asks
    nobody — and the configuration's project is not spliced in.
    """
    deployment_config(DEFAULT_CONFIG)
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir, None, "sess-caller")

    on_disk = _on_disk(plan_dir)
    assert on_disk["source"] == "plan_creation", (
        f"the caller's session was overwritten: {on_disk!r}"
    )
    assert load_for_plan(plan_dir)["hooks"] == []


# ---------------------------------------------------------------------------
# A caller that names no target gets the deployment's default
# ---------------------------------------------------------------------------


def test_a_creation_without_a_target_uses_the_configured_default(
    deployment_config, tmp_path
):
    """The default is the answer for a request that names no target.

    This is the case the default exists for: a plan created outside any
    session still has one place to ask, so the questions land in one
    place instead of scattering across the sessions that happened to
    create plans.  The assertion reads the file back through the reader
    of record, and then reads the file off the disk as well — the argv
    the dispatcher will run is the thing that has to be right.
    """
    deployment_config(DEFAULT_CONFIG)
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir)

    assert _argv(plan_dir) == [
        "--project",
        "grp-default",
        "--session",
        "sess-default",
    ]
    on_disk = _on_disk(plan_dir)
    assert "grp-default" in on_disk["hooks"][0]["command"], (
        f"the stored command does not carry the default destination: "
        f"{on_disk!r}"
    )
    assert "sess-default" in on_disk["hooks"][0]["command"], (
        f"the stored command does not carry the default session: {on_disk!r}"
    )
    assert on_disk["source"] == "plan_creation", (
        f"a plan bound to a session records that it came from one: "
        f"{on_disk!r}"
    )


def test_the_default_is_consulted_once_at_creation(deployment_config, tmp_path):
    """The default is a creation-time default, not a read-time inheritance.

    The plan's answer is written into the plan's own file and read from
    there afterwards.  So an operator who moves the deployment's default
    changes where *new* plans ask, and leaves every plan that already
    exists asking exactly where it was told to.
    """
    deployment_config(DEFAULT_CONFIG)
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir)

    # The deployment's default moves.
    deployment_config(
        "hitl:\n"
        "  default_destination: grp-moved\n"
        "  default_session_id: sess-moved\n"
    )

    assert _argv(plan_dir) == [
        "--project",
        "grp-default",
        "--session",
        "sess-default",
    ], (
        "the plan's own answer moved with the deployment's default; the "
        "default is consulted at creation and written down, not inherited"
    )


# ---------------------------------------------------------------------------
# A default that cannot be read leaves the plan asking nobody
# ---------------------------------------------------------------------------


def test_a_missing_section_leaves_the_plan_asking_nobody(deployment_config, tmp_path):
    """A configuration with no ``hitl`` section is the old behaviour.

    The section is optional, exactly like ``framework_fix``: a file
    without it is a deployment that has not said anything, and the
    answer is the degradation this subsystem already knows — the plan
    asks nobody, and the creation still succeeds.
    """
    deployment_config("subsidiary_processes: []\n")
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir)

    assert load_for_plan(plan_dir)["hooks"] == []


def test_an_empty_section_leaves_the_plan_asking_nobody(deployment_config, tmp_path):
    """An ``hitl:`` section with no keys under it is the same answer."""
    deployment_config("hitl:\n")
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir)

    assert load_for_plan(plan_dir)["hooks"] == []


def test_a_half_named_default_leaves_the_plan_asking_nobody(
    deployment_config, tmp_path
):
    """A default that names only half an address is not an address.

    The project's default and the session's default are two halves of
    one address.  A section that names one of them and not the other
    does not name a place, and a plan bound to half an address asks
    nobody.
    """
    deployment_config("hitl:\n  default_destination: grp-default\n")
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir)

    assert load_for_plan(plan_dir)["hooks"] == []


def test_a_value_that_is_not_a_string_is_not_a_target(deployment_config, tmp_path):
    """A number in the configuration is a mistake, not a destination.

    A destination that silently became ``"123"`` would deliver the
    question somewhere nobody is listening, and the mistake would be
    invisible until a question was lost.
    """
    deployment_config(
        "hitl:\n"
        "  default_destination: 12345\n"
        "  default_session_id: sess-default\n"
    )
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir)

    assert load_for_plan(plan_dir)["hooks"] == []


def test_an_unreadable_configuration_leaves_the_plan_asking_nobody(
    deployment_config, tmp_path
):
    """A configuration that is not valid YAML degrades instead of raising.

    The plan is created either way: a plan whose target cannot be
    decided is still a plan, and a plan with no hooks is a state a plan
    already knows how to be in.
    """
    deployment_config("hitl:\n  default_destination: [unclosed\n")
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir)

    assert load_for_plan(plan_dir)["hooks"] == []


def test_a_missing_configuration_file_leaves_the_plan_asking_nobody(
    deployment_config, tmp_path
):
    """A deployment with no configuration file at all asks nobody."""
    deployment_config(DEFAULT_CONFIG)
    # The file the fixture wrote is removed: the deployment has no
    # configuration, which is a state the backend already tolerates.
    config.DEFAULT_CONFIG_PATH.unlink()
    plan_dir = _plan_dir(tmp_path)

    bind_hook_for_plan(plan_dir)

    assert load_for_plan(plan_dir)["hooks"] == []
