"""Reuse the test outcomes this plan already knows, from inside the tree.

What this is
------------
A verification plan runs the same tests more than once: one
verification point checks a slice, another checks the whole module, and
the whole-module run contains the slice.  Every one of those runs pays
for the same passing test again.

This plugin is the ledger's **read and write half** inside the tree that
is being tested.  It is loaded with ``-p pdt_test_outcome_plugin`` and it
does three things:

1. **Deselect** the tests that already passed on this tree, so they are
   not run again (see :func:`pytest_collection_modifyitems`).
2. **Record** the outcome of every test that does run, so the next run
   can reuse it (see :func:`pytest_runtest_logreport`).
3. **Report** what happened, and turn "nothing ran because everything was
   reused" into a success rather than pytest's "no tests collected"
   failure (see :func:`pytest_sessionfinish`).

It is a **standalone** module on purpose.  It runs inside the tree under
test, which is the very thing being measured, so it may not depend on
the framework's package, and the framework may not install anything into
that tree.  Everything it needs comes from the standard library, from
its own copy of the ledger file, and from four environment variables.

The contract
------------
**Only a passing ``call`` is a pass.**  A test that failed in setup, was
skipped, or failed in teardown has not demonstrated that it works, so
neither its pass nor its failure is written as a pass.  A failure or a
skip *does* remove an earlier pass, because a test that used to pass and
now does not is not evidence that it passes.

**The tree is part of the key.**  A record only counts for the tree it
was made on.  The key is the HEAD commit plus a digest of everything
that is not committed, so a new commit, an edited file, or a new
untracked file all produce a different key and therefore no reuse.

**The tree key is computed here, not taken from the environment.**  The
framework computes the key when it arms the ledger, but the tree can
change between that moment and the moment the tests are collected.  A
key read from the environment would then describe a tree that is no
longer the one under test, and the reuse decision would be made about
the wrong code.  The environment variable
:data:`PDT_TEST_OUTCOME_TREE_KEY` is therefore **not** what this plugin
reuses on: it records what the framework saw, and the plugin recomputes
the key itself.  :func:`compute_tree_key` is the single implementation of
that computation — the framework's ledger module imports it from here,
so the two can never disagree about what a key means.

**Some tests are about the machine, not about the code.**  A test marked
``time_sensitive``, ``perf``, ``observational``, ``needs_real_process``
or ``real_model`` concludes something about the host it ran on, not about
the tree.  Such a test is never recorded and never reused, however
green it was.

**Nothing here can fail a run.**  Every hook catches everything it can
raise and gives up quietly: a ledger that cannot be read, a tree that
cannot be keyed, a file that cannot be written — all of them degrade to
"run the tests normally".  A ledger is a record of what happened; it is
never the reason a verification fails.

The ledger file
---------------
One append-only JSONL file, one record per line, written with a single
``O_APPEND`` write so a record is never half-written by two processes at
once.  A record names the node, the tree key, the outcome and the
moment.  The reader keeps the **last** record for each node: a pass
followed by an invalidation leaves the node invalid, and an invalidation
followed by a pass leaves it passing.

A line that cannot be parsed is dropped and the rest of the file is
still read.  A ledger that cannot be read at all — a missing file, a
directory, a permission error — is an empty ledger, and an empty ledger
reuses nothing.

One kind of row is not about a node at all: a **deselection marker**,
which says how many tests a session reused and under which session id.
It is there for the controller of a parallel run, which never collects
the tests itself and can only learn that the run reused something from
what the workers wrote.  The reader ignores it, because it names no
node.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

__all__ = [
    "EXCLUDED_MARKERS",
    "LEDGER_DIR_ENV",
    "OUTCOME_INVALIDATED",
    "OUTCOME_PASSED",
    "PROJECT_DIR_ENV",
    "RECORD_FILE",
    "SOURCE_ENV",
    "TREE_KEY_ENV",
    "append_record",
    "compute_tree_key",
    "read_passed_nodes",
    "record_row",
]


#: Where the ledger lives.  Set by the framework when it arms the ledger.
LEDGER_DIR_ENV = "PDT_TEST_OUTCOME_LEDGER_DIR"

#: The tree the run is testing.  Set by the framework when it arms the
#: ledger.  It is a variable of this plugin's own rather than the
#: framework's shared ``PDT_PROJECT_DIR`` because that one names
#: whatever tree the calling process happened to be in, which is not
#: necessarily the tree under test.
PROJECT_DIR_ENV = "PDT_TEST_OUTCOME_PROJECT_DIR"

#: The tree key the framework computed when it armed the ledger.  It is
#: **not** what the plugin reuses on — see the module docstring — but it
#: is written into every record so a reader can see which tree the
#: framework thought it was running.
TREE_KEY_ENV = "PDT_TEST_OUTCOME_TREE_KEY"

#: An optional label for who armed the ledger (a verification point id,
#: a runner name).  It is written into every record.
SOURCE_ENV = "PDT_TEST_OUTCOME_SOURCE"

#: The name of the ledger file inside the ledger directory.
RECORD_FILE = "outcomes.jsonl"

#: The two outcomes a node can have in the ledger.
OUTCOME_PASSED = "passed"
OUTCOME_INVALIDATED = "invalidated"

#: Markers whose tests say something about the host, not about the tree.
#: They are never recorded and never reused.
EXCLUDED_MARKERS = frozenset(
    {
        "time_sensitive",
        "perf",
        "observational",
        "needs_real_process",
        "real_model",
    }
)

#: How many untracked files the tree key will digest.  A tree with more
#: untracked files than this is not keyed at all: hashing them all
#: would be slow, and a key that only covers some of them would be a key
#: that can be wrong.  A tree without a key reuses nothing.
MAX_UNTRACKED_FILES = 512

#: pytest's "no tests collected" exit code.  A run in which every
#: selected test was reused is not that — it is a success — so the code
#: is rewritten in :func:`pytest_sessionfinish`.
_NO_TESTS_COLLECTED = 5


# ---------------------------------------------------------------------------
# The tree key
# ---------------------------------------------------------------------------


def _git_output(root: Path, args: List[str]) -> Optional[bytes]:
    """The output of one git command in ``root``, or ``None`` when it failed."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, ValueError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def _git_digest_into(root: Path, args: List[str], digest: Any) -> bool:
    """Feed one git command's output into ``digest``; ``False`` when it failed.

    The diff of a large tree is streamed rather than held in memory: it
    is hashed on the way through, so its size does not matter.
    """
    try:
        process = subprocess.Popen(
            ["git", "-C", str(root), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError):
        return False
    try:
        stream = process.stdout
        if stream is None:
            return False
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    finally:
        if process.stdout is not None:
            process.stdout.close()
    return process.wait() == 0


def compute_tree_key(project_dir: Any) -> Optional[str]:
    """The key that identifies the content of ``project_dir``, or ``None``.

    The key is the HEAD commit plus a digest of everything that is not
    committed: the status, the diff against HEAD, and the content of
    every untracked file.  All three are needed — the status alone
    names the changed files but not what is in them, and the diff alone
    says nothing about a file that git does not track.

    ``None`` means the tree could not be keyed: it is not a git tree, it
    has no commit yet, or a git command failed.  A caller that gets
    ``None`` reuses nothing, because a key it cannot compute is not a
    key it can compare.
    """
    root = Path(str(project_dir))
    head = _git_output(root, ["rev-parse", "HEAD"])
    if not head:
        return None
    status = _git_output(root, ["status", "--porcelain", "-z"])
    if status is None:
        return None
    untracked = _git_output(root, ["ls-files", "--others", "--exclude-standard", "-z"])
    if untracked is None:
        return None

    digest = hashlib.sha256()
    digest.update(head.strip() + b"\0")
    digest.update(status + b"\0")
    if not _git_digest_into(root, ["diff", "HEAD", "--no-ext-diff", "--binary"], digest):
        return None
    digest.update(b"\0")

    names = sorted(name for name in untracked.split(b"\0") if name)
    if len(names) > MAX_UNTRACKED_FILES:
        return None
    for name in names:
        try:
            content = (root / name.decode("utf-8", "surrogateescape")).read_bytes()
        except OSError:
            return None
        digest.update(name + b"\0")
        digest.update(hashlib.sha256(content).digest())
    return "sha256:" + digest.hexdigest()


# ---------------------------------------------------------------------------
# The ledger file
# ---------------------------------------------------------------------------


def _record_path(ledger_dir: Any) -> Path:
    return Path(str(ledger_dir)) / RECORD_FILE


def append_record(ledger_dir: Any, row: Dict[str, Any]) -> bool:
    """Append one record to the ledger; ``False`` when it could not be written.

    The write is a single ``O_APPEND`` write of a single line, so two
    processes appending at the same time cannot interleave inside a
    line.  A record that cannot be written is skipped: the run that was
    being measured goes on, and the next run simply runs that test
    again.
    """
    try:
        payload = (json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        directory = Path(str(ledger_dir))
        directory.mkdir(parents=True, exist_ok=True)
        handle = os.open(
            str(_record_path(directory)),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        try:
            written = os.write(handle, payload)
            if written != len(payload):
                os.write(handle, payload[written:])
        finally:
            os.close(handle)
        return True
    except (OSError, TypeError, ValueError):
        return False


def record_row(
    ledger_dir: Any,
    tree_key: str,
    nodeid: str,
    outcome: str,
    *,
    duration: Optional[float] = None,
    source: Optional[str] = None,
) -> bool:
    """Append one node record to the ledger."""
    row: Dict[str, Any] = {
        "nodeid": str(nodeid),
        "outcome": str(outcome),
        "tree_key": str(tree_key),
        "recorded_at": time.time(),
    }
    if duration is not None:
        try:
            row["duration"] = float(duration)
        except (TypeError, ValueError):
            row["duration"] = None
    if source:
        row["source"] = str(source)
    return append_record(ledger_dir, row)


def read_passed_nodes(ledger_dir: Any, tree_key: str) -> Set[str]:
    """The nodes that passed on ``tree_key``, according to the ledger.

    The **last** record for a node is the one that counts: a pass
    followed by an invalidation leaves the node invalid, an invalidation
    followed by a pass leaves it passing.

    A line that cannot be parsed is dropped and the rest of the file is
    still read.  A ledger that cannot be read at all is an empty ledger.
    """
    try:
        text = _record_path(ledger_dir).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return set()
    latest: Dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (TypeError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        if row.get("tree_key") != tree_key:
            continue
        nodeid = row.get("nodeid")
        if not isinstance(nodeid, str) or not nodeid:
            continue
        outcome = row.get("outcome")
        if outcome not in (OUTCOME_PASSED, OUTCOME_INVALIDATED):
            continue
        latest[nodeid] = outcome
    return {nodeid for nodeid, outcome in latest.items() if outcome == OUTCOME_PASSED}


# ---------------------------------------------------------------------------
# The plugin
# ---------------------------------------------------------------------------


#: What the plugin knows about the run it is part of.  It is module
#: state because pytest loads a plugin module once per process and the
#: hooks of one run share it.
_STATE: Dict[str, Any] = {
    "enabled": False,
    "ledger_dir": None,
    "tree_key": None,
    "passed": frozenset(),
    "excluded": frozenset(),
    "reused": 0,
    "ran": set(),
}


def _setup() -> bool:
    """Arm the plugin; ``False`` when it must stay out of the way.

    The plugin arms itself only when it has a ledger directory, a tree
    to key, and a key it could compute.  Anything missing leaves the
    run exactly as it would have been without the plugin.
    """
    if _STATE["enabled"]:
        return True
    ledger_dir = os.environ.get(LEDGER_DIR_ENV)
    project_dir = os.environ.get(PROJECT_DIR_ENV)
    if not ledger_dir or not project_dir:
        return False
    try:
        tree_key = compute_tree_key(project_dir)
    except Exception:  # noqa: BLE001 - a ledger never fails a run
        return False
    if not tree_key:
        return False
    try:
        passed = read_passed_nodes(ledger_dir, tree_key)
    except Exception:  # noqa: BLE001 - a ledger never fails a run
        return False
    _STATE.update(
        enabled=True,
        ledger_dir=ledger_dir,
        tree_key=tree_key,
        passed=passed,
        excluded=frozenset(),
        reused=0,
        ran=set(),
    )
    return True


def _has_excluded_marker(item: Any) -> bool:
    """Whether ``item`` carries one of the host-dependent markers."""
    try:
        for marker in item.iter_markers():
            if getattr(marker, "name", "") in EXCLUDED_MARKERS:
                return True
    except Exception:  # noqa: BLE001 - a marker that cannot be read is not a marker
        return False
    return False


def pytest_collection_modifyitems(session: Any, config: Any, items: List[Any]) -> None:
    """Take the tests this tree already passed out of the run.

    A test is taken out when the ledger says it passed on **this** tree
    and it does not carry one of the host-dependent markers.  The
    command itself is never rewritten — the tests that are left are
    exactly the tests that had not been run yet.
    """
    try:
        if not _setup():
            return
        # The host-dependent tests are found **first** and on their own:
        # they are never recorded and never reused, and that has to hold
        # even on a run that reused nothing at all — otherwise the first
        # run of a marked test would write down a pass that the second
        # run then reused.
        excluded = set()
        for item in items:
            if _has_excluded_marker(item):
                excluded.add(getattr(item, "nodeid", ""))
        _STATE["excluded"] = frozenset(excluded)
        passed = _STATE["passed"]
        if not passed:
            return
        keep: List[Any] = []
        drop: List[Any] = []
        for item in items:
            nodeid = getattr(item, "nodeid", "")
            if nodeid in excluded:
                keep.append(item)
                continue
            if nodeid in passed:
                drop.append(item)
            else:
                keep.append(item)
        if not drop:
            return
        _STATE["reused"] = len(drop)
        config.hook.pytest_deselected(items=drop)
        items[:] = keep
        _write_deselection_marker()
    except Exception:  # noqa: BLE001 - a ledger never fails a run
        _STATE["enabled"] = False


def _write_deselection_marker() -> None:
    """Record how many tests this run reused.

    The marker is what lets a process that did not collect the tests
    itself — the controller of a parallel run — know that the run it
    is finishing reused tests rather than collected none.
    """
    ledger_dir = _STATE.get("ledger_dir")
    tree_key = _STATE.get("tree_key")
    if not ledger_dir or not tree_key:
        return
    append_record(
        ledger_dir,
        {
            "outcome": "deselected",
            "count": int(_STATE.get("reused") or 0),
            "session": _session_id(),
            "tree_key": tree_key,
            "recorded_at": time.time(),
        },
    )


def _session_id() -> str:
    """The id of the pytest session this process belongs to.

    A parallel run collects the tests in its workers and finishes in its
    controller, and the two are separate processes.  They share one id
    because the controller publishes it into the environment before the
    workers are started, and the workers inherit it.
    """
    session_id = os.environ.get("PDT_TEST_OUTCOME_SESSION")
    if session_id:
        return session_id
    import uuid

    session_id = uuid.uuid4().hex
    os.environ["PDT_TEST_OUTCOME_SESSION"] = session_id
    return session_id


def pytest_configure(config: Any) -> None:
    """Publish the session id before the workers of a parallel run start.

    A parallel run collects the tests in its workers and finishes in its
    controller: the controller is the one that has to know whether the
    run reused anything, and it can only know that from what the workers
    wrote.  They have to write under one id, and the id has to exist
    before they are started — so it is published here, which happens
    before the workers are spawned.

    Nothing is computed here: the ledger's own state is read when the
    tests are collected, so the tree key still describes the tree as it
    was when the tests were chosen.
    """
    try:
        if os.environ.get(LEDGER_DIR_ENV) and os.environ.get(PROJECT_DIR_ENV):
            _session_id()
    except Exception:  # noqa: BLE001 - a ledger never fails a run
        pass


def _deselected_in_session(ledger_dir: Any, tree_key: str, session_id: str) -> int:
    """How many tests the session marked as reused, as the ledger records it.

    A parallel run has one worker per node writing the same marker, so
    the largest marker is the count of tests that were reused, not the
    sum of what every worker said about them.
    """
    try:
        text = _record_path(ledger_dir).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return 0
    largest = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except (TypeError, ValueError):
            continue
        if not isinstance(row, dict):
            continue
        if row.get("outcome") != "deselected":
            continue
        if row.get("tree_key") != tree_key or row.get("session") != session_id:
            continue
        try:
            largest = max(largest, int(row.get("count") or 0))
        except (TypeError, ValueError):
            continue
    return largest


def pytest_runtest_logreport(report: Any) -> None:
    """Record what one test did.

    A ``call`` that passed is a pass and is written down.  A failure, an
    error, or a skip removes an earlier pass: a test that used to pass
    and now does not is not evidence that it passes.
    """
    try:
        if not _setup():
            return
        nodeid = getattr(report, "nodeid", "") or ""
        if not nodeid:
            return
        if nodeid in _STATE["excluded"]:
            return
        when = str(getattr(report, "when", "") or "")
        outcome = str(getattr(report, "outcome", "") or "")
        if when == "call":
            if outcome == "passed":
                _STATE["ran"].add(nodeid)
                record_row(
                    _STATE["ledger_dir"],
                    _STATE["tree_key"],
                    nodeid,
                    OUTCOME_PASSED,
                    duration=getattr(report, "duration", None),
                    source=os.environ.get(SOURCE_ENV),
                )
                return
            if outcome in ("failed", "skipped"):
                _STATE["ran"].add(nodeid)
                record_row(
                    _STATE["ledger_dir"],
                    _STATE["tree_key"],
                    nodeid,
                    OUTCOME_INVALIDATED,
                    duration=getattr(report, "duration", None),
                    source=os.environ.get(SOURCE_ENV),
                )
                return
            return
        if when in ("setup", "teardown"):
            if outcome in ("failed", "error", "skipped"):
                record_row(
                    _STATE["ledger_dir"],
                    _STATE["tree_key"],
                    nodeid,
                    OUTCOME_INVALIDATED,
                    duration=getattr(report, "duration", None),
                    source=os.environ.get(SOURCE_ENV),
                )
    except Exception:  # noqa: BLE001 - a ledger never fails a run
        _STATE["enabled"] = False


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    """Say what was reused, and do not fail a run that reused everything.

    A run in which every selected test was reused collected no tests,
    which pytest reports as exit code 5.  That is not a failure — the
    tests passed, on this tree, earlier — so the code is rewritten to
    success.  A run that **failed** keeps its failure: only the "no
    tests collected" code is rewritten, and only when this run really
    did reuse tests.
    """
    try:
        # The controller of a parallel run never collects the tests, so it
        # has not armed itself yet — and it is the one that has to decide
        # the exit code.
        if not _setup():
            return
        reused = int(_STATE.get("reused") or 0)
        if reused <= 0 and _STATE.get("ledger_dir") and _STATE.get("tree_key"):
            reused = _deselected_in_session(
                _STATE["ledger_dir"], _STATE["tree_key"], _session_id()
            )
        if reused <= 0:
            return
        ran = len(_STATE.get("ran") or ())
        print(
            "pdt_test_outcome_ledger: %d tests already passed on this tree "
            "(reused), %d run" % (reused, ran)
        )
        if int(exitstatus) == _NO_TESTS_COLLECTED:
            session.exitstatus = 0
    except Exception:  # noqa: BLE001 - a ledger never fails a run
        _STATE["enabled"] = False
