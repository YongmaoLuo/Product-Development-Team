"""The ledger of test outcomes a verification plan already knows.

What this is for
----------------
A verification plan runs the same tests more than once.  One
verification point checks a slice of the tree, another checks the whole
module, and the whole-module run contains the slice.  Every one of
those runs pays again for a test that has already passed.

This module is the ledger's **framework half**: it owns where the
ledger lives, what a tree key is, and how a run is told to use it.
The other half — the half that runs inside the tree under test, and
therefore has to stand on its own — is
:mod:`pdt_test_outcome_plugin`.

Where the ledger lives
----------------------
Under the **plan** directory, in ``verification_test_outcomes/``:
one append-only JSONL file, and a ``hooks/`` directory that holds the
plugin's copy.

The plan directory is the right place and the only place.  The tree
being verified is the thing whose state the verification is a statement
about, so a ledger written into it would be a change to the very thing
being measured — and it would also be a change to the tree key, which
would invalidate the ledger it was written to.  The plan directory is
outside the tree, so writing there changes nothing that is measured.

The file is append-only: one record per line, appended with a single
``O_APPEND`` write, so two runs writing at the same time cannot
interleave inside a line.  Records are never rewritten and never
removed; what a record *means* is decided by the reader, which keeps the
last record for each node.

The tree key
------------
A record is only reusable on the tree it was made on, so every record
carries a **tree key**: the HEAD commit plus a digest of everything
that is not committed.  A new commit, an edited file, or a new
untracked file all produce a different key, and a different key means
no reuse.

A tree that cannot be keyed — not a git tree, no commit yet, a git
command that failed — has no key, and a run on such a tree reuses
nothing.  Failing closed is the only safe direction: a key that could
not be computed is not a key that can be compared.

The key is computed by :func:`pdt_test_outcome_plugin.compute_tree_key`
and re-exported here.  The plugin is the party that runs inside the
tree, and it recomputes the key when it collects the tests rather than
trusting the one the framework computed when it armed the ledger — the
tree can change in between.  One implementation means the two can never
disagree about what a key means.

What is recorded
----------------
Only a passing ``call`` phase.  A test that failed in setup, was
skipped, or failed in teardown has not shown that it works, so it is
never written as a pass.  A failure or a skip **removes** an earlier
pass, because a test that used to pass and now does not is not evidence
that it passes.

Tests marked ``time_sensitive``, ``perf``, ``observational``,
``needs_real_process`` or ``real_model`` are never recorded and never
reused: their conclusion is about the host they ran on, not about the
tree.

Reuse never crosses a plan and never crosses a tree.  The ledger
directory belongs to one plan, and every record names one tree key.

Arming a run
------------
:func:`ledger_env` returns the environment a pytest run needs in order
to use the ledger.  It is the whole contract with the tree:

* ``PDT_TEST_OUTCOME_LEDGER_DIR`` — where the ledger file is;
* ``PDT_TEST_OUTCOME_PROJECT_DIR`` — the tree under test;
* ``PDT_TEST_OUTCOME_TREE_KEY`` — the key the framework computed when
  it armed the ledger;
* ``PDT_TEST_OUTCOME_SOURCE`` — who armed it;
* ``PYTHONPATH`` — the hooks directory, **prepended** to whatever was
  already there, so the plugin can be imported;
* ``PYTEST_ADDOPTS`` — ``-p pdt_test_outcome_plugin``, **appended** to
  whatever was already there.

Nothing is overwritten and nothing is installed into the tree: the
plugin's copy lives in the plan directory and is reached through
``PYTHONPATH``.  An empty environment means the run is not using the
ledger, and a run without the ledger behaves exactly as it always did.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional, Set

from pdt_test_outcome_plugin import (
    EXCLUDED_MARKERS,
    LEDGER_DIR_ENV,
    OUTCOME_INVALIDATED,
    OUTCOME_PASSED,
    PROJECT_DIR_ENV,
    RECORD_FILE,
    SOURCE_ENV,
    TREE_KEY_ENV,
    append_record,
    compute_tree_key,
    read_passed_nodes,
    record_row,
)

__all__ = [
    "EXCLUDED_MARKERS",
    "HOOKS_DIR_NAME",
    "LEDGER_DIR_ENV",
    "LEDGER_DIR_NAME",
    "OUTCOME_INVALIDATED",
    "OUTCOME_PASSED",
    "PLUGIN_MODULE_NAME",
    "PROJECT_DIR_ENV",
    "RECORD_FILE",
    "SOURCE_ENV",
    "TREE_KEY_ENV",
    "install_plugin",
    "ledger_dir",
    "ledger_env",
    "passed_nodes",
    "record_invalidated",
    "record_passed",
    "tree_key",
]


#: The directory the ledger of a plan lives in.
LEDGER_DIR_NAME = "verification_test_outcomes"

#: The directory inside it that holds the plugin's copy.
HOOKS_DIR_NAME = "hooks"

#: The name the plugin is imported under, in the tree and in the copy.
PLUGIN_MODULE_NAME = "pdt_test_outcome_plugin"


# ---------------------------------------------------------------------------
# Where things live
# ---------------------------------------------------------------------------


def ledger_dir(plan_dir: Any) -> Path:
    """The ledger directory of ``plan_dir``."""
    return Path(str(plan_dir)) / LEDGER_DIR_NAME


def _plugin_source() -> Path:
    """The plugin's source file, next to this module."""
    return Path(__file__).resolve().with_name(PLUGIN_MODULE_NAME + ".py")


def install_plugin(plan_dir: Any) -> Optional[Path]:
    """Put the plugin's copy where a pytest run can import it.

    The copy lands in the plan directory's ``hooks/`` directory — never
    in the tree under test.  ``None`` means the copy could not be made,
    and the caller arms nothing: a run without the plugin is a run that
    behaves exactly as it always did.
    """
    hooks = ledger_dir(plan_dir) / HOOKS_DIR_NAME
    target = hooks / (PLUGIN_MODULE_NAME + ".py")
    try:
        text = _plugin_source().read_text(encoding="utf-8")
        hooks.mkdir(parents=True, exist_ok=True)
        if not target.exists() or target.read_text(encoding="utf-8") != text:
            temporary = hooks / (PLUGIN_MODULE_NAME + ".py.tmp")
            temporary.write_text(text, encoding="utf-8")
            os.replace(temporary, target)
    except (OSError, UnicodeDecodeError):
        return None
    return hooks


# ---------------------------------------------------------------------------
# The tree key
# ---------------------------------------------------------------------------


def tree_key(project_dir: Any) -> Optional[str]:
    """The key that identifies the content of ``project_dir``.

    ``None`` when the tree cannot be keyed — not a git tree, no commit
    yet, or a git command that failed.  A caller that gets ``None``
    reuses nothing.
    """
    try:
        return compute_tree_key(project_dir)
    except Exception:  # noqa: BLE001 - a key that cannot be read is no key
        return None


# ---------------------------------------------------------------------------
# Reading and writing the ledger
# ---------------------------------------------------------------------------


def passed_nodes(plan_dir: Any, tree_key_value: str) -> Set[str]:
    """The nodes that passed on ``tree_key_value``, according to the ledger.

    The last record for a node is the one that counts.  A ledger that
    cannot be read is an empty ledger, and an empty ledger reuses
    nothing.
    """
    try:
        return read_passed_nodes(ledger_dir(plan_dir), tree_key_value)
    except Exception:  # noqa: BLE001 - a ledger that cannot be read is empty
        return set()


def record_passed(
    plan_dir: Any,
    tree_key_value: str,
    nodeid: str,
    *,
    source: Optional[str] = None,
    duration: Optional[float] = None,
) -> bool:
    """Write down that ``nodeid`` passed on ``tree_key_value``.

    ``False`` when the record could not be written: a ledger is a record
    of what happened, and a record that could not be made must not fail
    the run that was being measured.
    """
    return record_row(
        ledger_dir(plan_dir),
        tree_key_value,
        nodeid,
        OUTCOME_PASSED,
        duration=duration,
        source=source,
    )


def record_invalidated(
    plan_dir: Any,
    tree_key_value: str,
    nodeid: str,
    *,
    source: Optional[str] = None,
) -> bool:
    """Write down that ``nodeid`` no longer counts as passing.

    The reader keeps the last record for a node, so this record undoes
    an earlier pass.  A test that used to pass and now does not is not
    evidence that it passes.
    """
    return record_row(
        ledger_dir(plan_dir),
        tree_key_value,
        nodeid,
        OUTCOME_INVALIDATED,
        source=source,
    )


# ---------------------------------------------------------------------------
# Arming a run
# ---------------------------------------------------------------------------


def ledger_env(
    plan_dir: Any,
    project_dir: Any,
    *,
    source: Optional[str] = None,
) -> Dict[str, str]:
    """The environment a pytest run needs in order to use the ledger.

    Empty when the ledger cannot be armed: no plan directory, no tree,
    a tree that cannot be keyed, or a plugin copy that could not be
    written.  An empty environment means the run keeps behaving exactly
    as it did before the ledger existed.
    """
    if plan_dir is None or project_dir is None:
        return {}
    key = tree_key(project_dir)
    if not key:
        return {}
    hooks = install_plugin(plan_dir)
    if hooks is None:
        return {}

    env: Dict[str, str] = {
        LEDGER_DIR_ENV: str(ledger_dir(plan_dir)),
        PROJECT_DIR_ENV: str(Path(str(project_dir)).resolve()),
        TREE_KEY_ENV: key,
    }
    if source:
        env[SOURCE_ENV] = str(source)

    existing_path = os.environ.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(
        [str(hooks)] + ([existing_path] if existing_path else [])
    )
    existing_options = os.environ.get("PYTEST_ADDOPTS", "")
    plugin_flag = "-p " + PLUGIN_MODULE_NAME
    env["PYTEST_ADDOPTS"] = (
        f"{existing_options} {plugin_flag}" if existing_options else plugin_flag
    )
    return env
