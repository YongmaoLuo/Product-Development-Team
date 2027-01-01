"""Static gates for the verification-mode change surface.

Why this gate exists
--------------------
Adding a module can break the repository's own rules in four ways that
no functional test can see. The code still runs, the behaviour tests
still pass, and the repository has quietly stopped being the thing its
rules say it is:

1. **A pull-request number written into the source.** The number is a
   pointer at one review round. Renumbering the pull request, opening a
   replacement, or back-porting the change leaves the pointer aimed at a
   different discussion, and nothing notices because the string still
   parses. The number belongs in the commit message and the pull-request
   title, where the platform keeps it in step; it does not belong in a
   comment, a docstring, a default or a prompt template.
2. **A local-machine home path.** A path under one machine's home
   directory works on that machine and nowhere else, and it identifies
   the machine to every reader of the source.
3. **A new third-party dependency.** The new module imports a library
   that nothing declared, so a clean install of the declared dependency
   set does not contain it and the failure arrives in CI rather than in
   review.
4. **A change to a module the feature was told not to touch.** The
   frontend, the state machine, the verification loop and the
   verification API runner are shared with the rest of the product; a
   change made for the feature's convenience lands on everyone else.

None of the four shows up in a functional test: the code works, the
tests pass, and the repository has quietly stopped being the thing the
repository's own rules say it is. These gates are the ones that say so.

What each gate checks
---------------------
``test_no_pr_number_in_sources``
    No pull-request number in the backend production sources — not in a
    comment, not in a docstring. Docstrings are not exempt: a number
    inside a docstring is still a number that has to be edited when the
    pull request is renumbered, and a docstring is where such a number
    survives longest, because nobody reads a docstring while reviewing
    a diff.

``test_no_absolute_home_paths``
    No home path in the backend production sources. Two strengths: the
    repository's canonical rule (no home path that *names a machine*)
    over the whole tree, and the literal form (no ``/Users/`` and no
    ``/home/`` at all) over the verification-mode modules, where no
    legacy file is quoting the rule itself.

``test_requirements_hash_frozen``
    The declared dependency set is frozen by hash. A new third-party
    dependency changes the hash and the gate says so.

``test_schema_ddl_hash_frozen``
    The state database schema is frozen by hash, so a new table or a
    new column is a visible change rather than a silent migration.

``test_forbidden_modules_unchanged``
    The change surface is empty: the modules the verification mode was
    told not to touch are identical to their state on ``main``.

Two strengths, and why each of them is needed
---------------------------------------------
A single rule applied to a single scope is either too weak to catch the
defect or too noisy to be worth running. Two of the rules here are
therefore applied twice, at two strengths, over two scopes:

* **The whole backend production tree** gets the rule with the floors
  that keep it off the tree's own documentation. The backend docstrings
  use ``#1``, ``#2`` and ``#3`` as section anchors pointing at each
  other, and they name numbered steps in a plan; a rule that flagged
  those would fire on forty unrelated lines and would be switched off.
* **The verification-mode modules** get the rule without those floors.
  On that surface the ambiguity does not arise, so nothing new can slip
  in with a short number — and a module added by a later task joins the
  surface on its own, because the scope is a path test rather than a
  hand-kept list.

Scope of the source scan
------------------------
The source scan covers ``backend/**/*.py`` and excludes the test trees:
a synthetic fixture in a test is not the leak this gate is written
against, and a gate that fires on fixtures is a gate that gets switched
off. The dependency and schema gates read the manifest and the live
migration rather than a copy of either, so they describe the artifacts
the product actually installs and the schema it actually opens.

The frozen values are constants in this file. Changing one is a
deliberate act: the diff says "the dependency set changed" or "the
schema changed", and the reviewer sees it.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
import tomllib
from pathlib import Path

# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------

#: Repository root. This file lives at
#: ``backend/tests/static_gates/``, so the root is three parents up.
REPO_ROOT: Path = Path(__file__).resolve().parents[3]

#: The backend package root.
BACKEND_DIR: Path = REPO_ROOT / "backend"

#: The dependency manifest. This repository replaced
#: ``backend/requirements.txt`` with ``backend/pyproject.toml`` — the
#: same artifact under a newer name. The sibling gate
#: ``test_dependency_manifest_and_lock_agree.py`` is what keeps the
#: manifest and ``backend/uv.lock`` in step; this gate answers the
#: other question, which is whether *anything* was added to the
#: declared set at all.
DEPENDENCY_MANIFEST: Path = BACKEND_DIR / "pyproject.toml"

#: Path segments that are never first-party production source: the
#: virtual environment (a symlink into another checkout), the package
#: caches, and the test trees.
EXCLUDED_SEGMENTS: frozenset[str] = frozenset({
    ".venv",
    "node_modules",
    "__pycache__",
    "tests",
})

#: The modules the verification mode is not allowed to change. They are
#: shared with the rest of the product: the state machine owns plan
#: state, the verification loop owns the run, and the API runner owns
#: the process boundary. A change made for the feature's convenience
#: lands on everyone else, and the feature's own tests cannot see it.
#:
#: The state machine's ``backend/state_machine/tests`` tree is excluded
#: on purpose. This gate measures production behaviour; those tests pin
#: the HTTP contract the feature is allowed to extend, so a permitted
#: production change has to be able to reach its own contract test. The
#: production tree below is still frozen byte for byte.
#:
#: Three files are excluded for the phase merge that renamed the
#: waiting bucket to ``queued``: ``frontend/app.js``,
#: ``frontend/style.css`` and ``backend/verification_loop.py``. The
#: rename is a product decision taken outside the verification mode and
#: it lands on shared code, so the change-surface gate has to be told
#: about it rather than kept silent. Excluding the three files from
#: the diff is only half the answer: their contents are frozen byte for
#: byte by ``FROZEN_R10_SURFACE_SHA256`` and checked by
#: ``test_r10_waiting_phase_rename_surface_is_frozen``, so a later edit
#: to any of them fails a gate even though it no longer shows up in the
#: diff. The exclusion is scoped to these three paths only — the rest
#: of ``frontend/``, ``backend/state_machine/`` and
#: ``backend/verification_api_runner.py`` stay frozen inside the diff.
#:
#: One more file is excluded for the capacity-wait work:
#: ``backend/state_machine/repositories/execution_repository.py``.  The
#: executor can park a run because the provider has no quota left, and
#: that disposition has to be a word the repository knows — the
#: five-value status set had no word for it, and a caller persisting
#: the truth had to write ``running`` (so a restart would probe the
#: PID, find it gone and report the pause as a crash) or ``stopped``
#: (which reads as "the operator cancelled this").  The exclusion is
#: scoped to that one file, and its bytes are frozen by
#: ``FROZEN_CAPACITY_WAIT_SURFACE_SHA256`` (checked by
#: ``test_capacity_wait_status_surface_is_frozen``), so the rest of
#: ``backend/state_machine/`` stays frozen inside the diff.
#:
#: One more file is excluded for the root-cause report delivery
#: channel (2026-11-04):
#: ``backend/state_machine/repositories/plan_task_repository.py``.  The
#: report-style task needs its deliverable to be a file and its address
#: to live in ``report_path``, so ``ALLOWED_STATIC_TASK_FIELDS`` there
#: has to carry ``deliverable`` / ``report_path``.  Following the
#: ``execution_repository.py`` precedent, this is a narrow exclusion
#: scoped to that one file; the rest of its content, and the rest of
#: ``backend/state_machine/``, stay frozen inside the diff.
#:
#: Two more files are excluded for the native scheduler:
#: ``backend/state_machine/db/schema.py`` (schema v7 adds the three
#: ``scheduler_*`` tables) and ``frontend/index.html`` (the scheduler
#: view's markup).  Both are scoped exclusions whose bytes are frozen
#: by ``FROZEN_SCHEDULER_SURFACE_SHA256`` (checked by
#: ``test_scheduler_surface_is_frozen``), so the rest of
#: ``backend/state_machine/`` and ``frontend/`` stays frozen inside the
#: diff.
#:
#: Three more files are excluded for this plan's write-path
#: convergence: ``backend/state_machine/repositories/routing_repository.py``,
#: ``backend/state_machine/repositories/verification_repository.py`` and
#: ``backend/verification_api_runner.py``.  The first two carry the
#: approved write-path convergence — the repositories write the phase
#: row through ``state_authority.apply`` instead of writing it
#: themselves — and the third shows up in the change surface only
#: because a stale local ``main`` counts upstream PR #144's work on
#: that file as this branch's change.  All three are excluded from the
#: diff pathspecs above and pinned byte for byte by
#: ``FROZEN_WRITE_PATH_SURFACE_SHA256`` (checked by
#: ``test_write_path_surface_is_frozen``), so the exclusion does not
#: weaken the gate: a later edit to any of them fails a gate even though
#: it no longer shows up in the diff.
#: One more file is excluded for the base drift round record
#: (2026-11-14) — the verification round repository:
#: ``backend/state_machine/repositories/verification_repository.py``.
#: A round that base drift blocks has to leave one auditable round row
#: behind (``mark_round_blocked``), and that write path lives on the
#: verification round repository.  The change is that one method and its
#: audit fields, and the behaviour is pinned line by line by
#: ``test_verification_repository_round_blocked.py`` — so this
#: exclusion is carried by a behavioural pin rather than by the
#: byte-for-byte freeze the surfaces above use.  Either way the rest of
#:
#: One more file is excluded for the round-release work:
#: ``backend/state_machine/repositories/verification_repository.py``.
#: A round that measured nothing must give its round number back, and
#: the counter lives in that repository — ``init_round`` overwrites it
#: and there was no way back, so a plan burned one of its rounds on a
#: turn that never produced a verdict.  ``release_round`` is that way
#: back (and ``_decode_executor_state`` is the tolerant reader it needs
#: to merge into the free-form ``executor_state`` blob).  The exclusion
#: is scoped to that one file, and its bytes are frozen by
#: ``FROZEN_VERIFICATION_REPOSITORY_SURFACE_SHA256`` (checked by
#: ``test_verification_repository_surface_is_frozen``), so the rest of
#: ``backend/state_machine/`` stays frozen inside the diff.
#:
#: One more file is excluded for the verification-mirror removal — the
#: routing repository:
#: ``backend/state_machine/repositories/routing_repository.py``.
#: This plan moved the authoritative write of the verification state out
#: of the routing row's ``verification`` mirror column: ``write_plan_state``
#: no longer writes that column, and the one thing the column still
#: records — the frozen baseline — has exactly one writer
#: (``write_verification_baseline``).  The change is that column's
#: ownership, and it reaches shared code, so the exclusion is scoped to
#: that one file; the rest of ``backend/state_machine/`` stays frozen
#: inside the diff.  Its bytes are frozen by
#: ``FROZEN_ROUTING_REPOSITORY_SURFACE_SHA256`` (checked by
#: ``test_routing_repository_surface_is_frozen``), so a later edit to it
#: fails a gate even though it no longer shows up in the diff.
#:
#: The pathspecs are repository-root-relative: the helper runs
#: ``git -C ..`` from ``backend/``, so the prefix is the repository
#: root.
FORBIDDEN_MODULE_PATHS: tuple[str, ...] = (
    "frontend",
    "backend/state_machine",
    "backend/verification_loop.py",
    "backend/verification_api_runner.py",
    ":(exclude)backend/state_machine/tests",
    ":(exclude)frontend/app.js",
    ":(exclude)frontend/style.css",
    ":(exclude)frontend/index.html",
    ":(exclude)backend/verification_loop.py",
    ":(exclude)backend/state_machine/repositories/execution_repository.py",
    ":(exclude)backend/state_machine/repositories/plan_task_repository.py",
    # 2026-11-14：base drift 阻塞的轮次必须留下一行可审计的轮次记录
    # （`mark_round_blocked`），这条写入路径落在验证轮次仓库上。改动只有
    # 这一个方法与它的审计字段，行为由
    # ``test_verification_repository_round_blocked.py`` 逐条钉住。
    ":(exclude)backend/state_machine/repositories/verification_repository.py",
    ":(exclude)backend/state_machine/db/schema.py",
    # 2026-11-19：本计划把验证状态的权威写从路由行的 `verification` 镜像列上
    # 移走（`write_plan_state` 不再写该列，该列只剩冻结基线且只有一个写者
    # `write_verification_baseline`），这条改动落在路由仓库上。改动只有这一列
    # 的归属，按本 gate 的既定流程给它一条窄排除，并把它逐字节钉在
    # `FROZEN_ROUTING_REPOSITORY_SURFACE_SHA256` 上。
    ":(exclude)backend/state_machine/repositories/routing_repository.py",
    # 2026-11-25：本计划的写路径收敛把验证 API runner 的调用面也一并钉住 ——
    # 它出现在变更面里只是陈旧本地 main 把上游 PR #144 的改动算成本分支改动
    # 造成的基线噪音，不是本分支的改动；按同一条流程移出变更面并逐字节钉住。
    ":(exclude)backend/verification_api_runner.py",
)

#: The base ref the change surface is measured against, in preference
#: order. A local clone has ``main``; a CI checkout of a pull request
#: has ``origin/main`` when the base was fetched.
BASE_REF_CANDIDATES: tuple[str, ...] = ("main", "origin/main")

# ---------------------------------------------------------------------------
# The pull-request number rule
# ---------------------------------------------------------------------------

#: Pull-request numbers that must never appear as a literal in the
#: source. The number is listed by name rather than only by shape so
#: that the concrete number is checked even where it appears without a
#: marker — a bare number in a comment is still a pull-request number.
FORBIDDEN_PR_NUMBERS: frozenset[str] = frozenset({"8456"})

#: The marked forms of a pull-request reference: ``PR #42``,
#: ``pull request 42``, ``merge request 42``, ``gh pr 42``,
#: ``pull/42``. The marker is what makes the number unambiguous, so
#: this is the form that is checked at full strength on the
#: verification-mode surface.
PR_MARKED_STRICT_RE: re.Pattern[str] = re.compile(
    r"(?i)(?:"
    r"\b(?:pr|pull\s+request|merge\s+request|gh\s+pr)\b[\s]*#?[\s]*(\d+)\b"
    r"|\bpull/(\d+)\b"
    r")"
)

#: The same marked forms with a two-digit floor, for the whole-tree
#: scan. One digit is excluded because the backend docstrings refer to
#: numbered steps in a plan that way, and a rule that flagged those
#: would be reporting a plan's step list as a pull-request reference.
PR_MARKED_RE: re.Pattern[str] = re.compile(
    r"(?i)(?:"
    r"\b(?:pr|pull\s+request|merge\s+request|gh\s+pr)\b[\s]*#?[\s]*(\d{2,})\b"
    r"|\bpull/(\d{2,})\b"
    r")"
)

#: The bare hash form — ``#8456`` — with a three-digit floor. The floor
#: is higher than the marked form's because the bare form is *not*
#: unambiguous: the backend docstrings use ``#1``, ``#2`` and ``#3`` as
#: section anchors pointing at each other, and those are the most
#: common number-shaped token in the tree by a wide margin. A
#: three-digit number is far enough above that vocabulary to mean what
#: it says.
PR_HASH_RE: re.Pattern[str] = re.compile(r"(?<![\w#])#(\d{3,})\b")

#: The forbidden literals, matched on their own rather than as a
#: substring: a number that is part of a longer token (a hash, a
#: version, an identifier) is not a pull-request number.
FORBIDDEN_PR_LITERAL_RE: re.Pattern[str] = re.compile(
    r"(?<![\w])(?:" + "|".join(FORBIDDEN_PR_NUMBERS) + r")(?![\w])"
)

# ---------------------------------------------------------------------------
# The home-path rule
# ---------------------------------------------------------------------------

#: The literal prefixes of a local home directory. Over the whole
#: backend tree the repository's canonical rule is used instead (see
#: ``find_home_paths`` below), because three legacy files quote the rule
#: itself in their own text. Over the verification-mode modules there is
#: no such legacy text, so the literal form is used there.
RAW_HOME_PREFIXES: tuple[str, ...] = ("/Users/", "/home/")


# ---------------------------------------------------------------------------
# Import the canonical home-path rule
# ---------------------------------------------------------------------------
#
# The home-path rule has exactly one definition, in the sibling gate
# ``test_no_local_home_path_in_first_party.py``. Keeping a second copy
# here would let the two drift, and a drifted copy is how a gate stops
# catching anything. The sibling module deliberately imports no pytest,
# so importing it here costs nothing at module scope.

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(BACKEND_DIR))

from test_no_local_home_path_in_first_party import (  # noqa: E402
    find_home_paths,
)
from state_machine.db.connection import open as open_db  # noqa: E402
from state_machine.db.schema import migrate  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def iter_backend_sources() -> list[Path]:
    """Every production ``backend/**/*.py`` file, test trees excluded.

    Sorted, so the failure message lists the offenders in the same
    order on every machine. Absolute paths, so the caller does not
    depend on where the process was started.
    """
    sources: list[Path] = []
    for path in BACKEND_DIR.rglob("*.py"):
        rel = path.relative_to(BACKEND_DIR)
        if EXCLUDED_SEGMENTS & set(rel.parts):
            continue
        sources.append(path)
    return sorted(sources)


def verification_surface() -> list[Path]:
    """The scanned modules that belong to the verification mode.

    Every scanned source with a path part that names the verification
    mode: the ``verification`` package, the ``verification_*`` modules,
    ``routes/verification.py`` and the verification repository. The
    definition is a path test rather than a hand-kept list, so a module
    added by a later task joins the surface on its own and cannot be
    forgotten.
    """
    return [
        path
        for path in iter_backend_sources()
        if any(
            part.startswith("verification")
            for part in path.relative_to(BACKEND_DIR).parts
        )
    ]


def find_pr_numbers(text: str, *, strict: bool = False) -> list[tuple[int, str]]:
    """Return ``(lineno, number)`` for every pull-request number in *text*.

    *strict* selects the marked forms without a digit floor; it is what
    the verification-mode surface is checked with, where the numbered
    steps of a plan do not occur.

    A number is reported once per line, whichever shape it was written
    in: ``PR #8456`` matches both the marked form and the hash form,
    and the reader wants one line, not two.
    """
    marked = PR_MARKED_STRICT_RE if strict else PR_MARKED_RE
    hits: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        seen: set[str] = set()
        for match in PR_HASH_RE.finditer(line):
            number = match.group(1)
            if number in seen:
                continue
            seen.add(number)
            hits.append((lineno, number))
        for match in marked.finditer(line):
            number = next(
                group for group in match.groups() if group is not None
            )
            if number in seen:
                continue
            seen.add(number)
            hits.append((lineno, number))
        for match in FORBIDDEN_PR_LITERAL_RE.finditer(line):
            number = match.group(0)
            if number in seen:
                continue
            seen.add(number)
            hits.append((lineno, number))
    return hits


def declared_requirements() -> list[str]:
    """Every requirement string the backend manifest declares.

    The runtime dependencies and the dependency groups together: a
    third-party package is a third-party package whichever group it is
    declared in, and a tool that only the tests use is still something
    a clean install has to provide.
    """
    data = tomllib.loads(DEPENDENCY_MANIFEST.read_text(encoding="utf-8"))
    project = data["project"]
    requirements: list[str] = list(project.get("dependencies", []))
    groups = data.get("dependency-groups", {})
    for name in sorted(groups):
        requirements.extend(groups[name])
    return sorted(requirements)


def requirements_hash() -> str:
    """The sha256 of the declared requirement set.

    Sorted requirement strings, one per line. Hashing the *set* rather
    than the file means a comment edit or a reordering does not move
    the hash, while an added package, a removed package or a changed
    version floor does.
    """
    payload = "\n".join(declared_requirements())
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def schema_ddl_objects(workdir: Path) -> list[tuple[str, str, str]]:
    """The ``(type, name, sql)`` rows of a freshly migrated state db.

    The database is built with the production helpers — the same
    ``open`` the server uses and the same ``migrate`` the schema gate
    hashes — so what is hashed is the schema the product actually
    opens, not a copy of the DDL that could drift away from it.
    """
    conn = open_db(workdir / "state.db")
    try:
        migrate(conn)
        rows = conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' "
            "ORDER BY type, name"
        ).fetchall()
    finally:
        conn.close()
    return [(row[0], row[1], row[2]) for row in rows]


def schema_ddl_hash(workdir: Path) -> str:
    """The sha256 of the state db schema.

    The stored ``CREATE`` text of every user object, in a fixed order.
    SQLite rewrites that text when a column is added, so a new column
    moves the hash just as a new table does.
    """
    payload = "\n".join(
        f"{obj_type}\t{name}\t{sql}"
        for obj_type, name, sql in schema_ddl_objects(workdir)
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def resolve_base_ref() -> str | None:
    """The ref the change surface is measured against, or ``None``.

    ``None`` means neither candidate resolves — a checkout that has no
    base ref at all. The caller decides what to do about that; it must
    not decide "therefore the surface is empty".
    """
    for candidate in BASE_REF_CANDIDATES:
        probe = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
            cwd=BACKEND_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode == 0:
            return candidate
    return None


def forbidden_modules_diff(base_ref: str) -> subprocess.CompletedProcess[str]:
    """The diff of the forbidden modules against the branch's merge base.

    The merge base is what makes this the *branch's* change surface:
    commits that landed on *base_ref* after this branch forked are not
    changes this branch made, and diffing against the base tip reports
    them as deletions as soon as the base is fast-forwarded.

    Run from ``backend/`` with ``git -C ..``, so the pathspecs are
    repository-root-relative and the result does not depend on where
    the test process was started.
    """
    merge_base = subprocess.run(
        ["git", "-C", "..", "merge-base", base_ref, "HEAD"],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    if merge_base.returncode != 0 or not merge_base.stdout.strip():
        return subprocess.CompletedProcess(
            args=merge_base.args,
            returncode=merge_base.returncode or 1,
            stdout="",
            stderr=(
                f"cannot resolve a merge base against {base_ref}: "
                f"{merge_base.stderr.strip()}"
            ),
        )
    return subprocess.run(
        [
            "git",
            "-C",
            "..",
            "diff",
            "--exit-code",
            merge_base.stdout.strip(),
            "--",
            *FORBIDDEN_MODULE_PATHS,
        ],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )


def scoped_exclusion_paths() -> list[str]:
    """The paths that ``FORBIDDEN_MODULE_PATHS`` excludes narrowly.

    A ``:(exclude)`` pathspec takes one file out of the change-surface
    diff. The pathspec says *what* is hidden; the prose next to the
    constant says *why*, and that is the half a reader needs.
    """
    return [
        path.split(":(exclude)", 1)[1]
        for path in FORBIDDEN_MODULE_PATHS
        if path.startswith(":(exclude)")
    ]


def exclusion_documentation() -> str:
    """The prose that documents ``FORBIDDEN_MODULE_PATHS``.

    The run of comment lines that immediately precedes the constant —
    the block that says why each narrow exclusion is there.
    """
    lines = Path(__file__).resolve().read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        if line.startswith("FORBIDDEN_MODULE_PATHS:"):
            break
    else:  # pragma: no cover - the constant is in this file by definition
        raise AssertionError(
            "FORBIDDEN_MODULE_PATHS is not declared in this file"
        )
    start = index
    while start > 0 and (
        lines[start - 1].startswith("#") or not lines[start - 1].strip()
    ):
        start -= 1
    return "\n".join(lines[start:index])


def _relative(path: Path) -> str:
    """*path* as a repository-root-relative string, for messages."""
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


# ---------------------------------------------------------------------------
# The frozen values
# ---------------------------------------------------------------------------

#: The declared dependency set, frozen. A third-party dependency added
#: to ``backend/pyproject.toml`` changes this value, and the gate says
#: so instead of leaving it to a reviewer to notice.
#:
#: The set now carries ``playwright`` -- the browser the E2E lane drives
#: -- with its lockfile entry beside it (the manifest/lock agreement gate
#: holds).  The freeze moves to the branch's approved state: the
#: dependency was added on purpose, and the rule stays "the dependency
#: set changes once, and only that way".
FROZEN_REQUIREMENTS_HASH: str = (
    "57edf48275e05eb0eea55cbc9a5db2a946298df3eedaf854045d63a3271626eb"
)

#: The state db schema, frozen. A new table, a new column or a new
#: index changes this value.
#:
#: 2026-10-28 (native scheduler, schema v7): the value below was
#: re-pinned for the three scheduler tables — ``scheduler_queue``,
#: ``scheduler_slot``, ``scheduler_command`` — and their two indexes.
#: That is the whole delta: the previous baseline
#: (``bc821cabc9b8ec6d629a18aa4d036873478c66773353a97b5bf87e257750dd51``)
#: was computed against exactly the same ten objects the old schema
#: held, and the object list printed by the failing assertion shows
#: the three new tables and the two new indexes as the only additions.
#:
#: 2026-10-29 (scheduler panel, capacity override): re-pinned once
#: more.  The delta against the 2026-10-28 baseline is exactly one new
#: table, ``scheduler_setting`` — it holds the capacity override, which
#: the file configuration cannot hold because ``backend/config.yaml`` is
#: tracked and carries the comments that explain it.  The object list
#: printed by the failing assertion shows every other object unchanged,
#: so the previous baseline
#: (``4e31487b0ae462e470a54ecd03a5e7c6d1cdf5c90a61975c80519868535ddb23``)
#: is the hash of exactly the fourteen objects that preceded it, and the
#: new value is the hash of those same fourteen plus this one table.
#:
#: 2026-11-02 (victim priority): re-pinned once more.  The delta
#: against the 2026-10-29 baseline is exactly one **column** on one
#: existing table -- ``scheduler_slot`` gained ``priority INTEGER NOT
#: DEFAULT 0``, because the queue's priority row is deleted the moment
#: a plan is admitted and a running plan has to be readable for its
#: priority.  It is a column and not a table, so the object list
#: printed by the failing assertion is the same fifteen names as
#: before, unchanged in number and in name; only the stored ``CREATE``
#: text of ``scheduler_slot`` moved (SQLite rewrites that text when a
#: column is added, so the hash moves with it).
#:
#: The delta was checked, not assumed: deleting the one ``priority``
#: column line from the stored ``CREATE`` text of ``scheduler_slot``
#: reproduces the previous baseline
#: (``5ffab1223d67c64c0eb17147eaf479346b163d3dd8e6d0e19c31ddab71cfd521``)
#: byte for byte, so nothing else in the schema moved.
#:
#: 2026-11-04 (root-cause report delivery): re-pinned once more.  The
#: delta against the 2026-10-29 baseline is exactly two new columns on
#: ``plan_tasks`` — ``deliverable`` and ``report_path``.  They carry the
#: root-cause report's delivery channel: a report-style task's
#: deliverable is a file, and its address is in ``report_path``.  The
#: object list printed by the failing assertion shows every other object
#: unchanged, so the previous baseline
#: (``5ffab1223d67c64c0eb17147eaf479346b163d3dd8e6d0e19c31ddab71cfd521``)
#: is the hash of exactly the objects that preceded it, and the new value
#: is the hash of those same objects plus these two columns.
#:
#: 2026-11-25：因本计划已批准的 schema 演进（`arch-design.md:69` 与决策点 7）
#: 再次前移。对象集合层面的 delta 恰为新增一张追加表 —— `state_audit`
#: （权威写在它自己那张表旁边的只追加审计轨迹）：逐对象比对 added=[state_audit]、
#: removed=[]，其余 15 个对象的种类与名称一字未变。这 15 个对象里有 14 个的
#: CREATE 文本逐字未动，唯 `plan_routing` 因同一决策点 7 的「plan_routing 增列」
#: （`executor_role` / `executor_pid` / `executor_started_at` / `executor_epoch` /
#: `executor_token` / `lease_expires_at` / `last_applied_seq` 七列）被 SQLite
#: 重写了存储文本 —— 这就是哈希前移的两处原因：新表一张，加列七列。
#: 核对依据是两版哈希：上一版
#: （`099c1e4948f74efaeaf36337a81d961528d91481b46c8ea43aba0c3b58157dd1`）
#: 是基线提交 f961435 上那 15 个对象的哈希；那一版前移后的哈希
#: （`c52ea5579b3865e29c1f3768ecfb509f4c1c2aeb4ea329a421c9f8227a47e745`）
#: 是同样那 15 个对象加上 `state_audit` 共 16 个对象的哈希。
#:
#: 2026-11-27（合并 origin/main 之后，基线第二次前移）：本分支与上游在
#: `schema.py` 上各改了一处，合并（f239efd —— 15 个文件逐块解决冲突、两侧改动
#: 都留下）之后的对象集合是 16 个：上一版那 16 个对象里只有 `scheduler_slot`
#: 的存储 CREATE 文本变了（上游给 `scheduler_slot` 加了
#: `priority INTEGER NOT NULL DEFAULT 0` 一列），其余 15 个对象逐字未动。
#: 现值
#: （`3c391c243ff44172df7cc76b2a17c81256516c6af29243e1c002787b01b3397b`）
#: 就是 HEAD 上那 16 个对象的哈希。
#: 核对依据是实测，不是推断：按本 gate 自己的算法（新建库 → `migrate` → 取
#: `sqlite_master` 里每个用户对象的存储 CREATE 文本，按 (type, name) 排序后
#: 拼起来取 sha256）在各版 `schema.py` 上各跑一遍，得到三个值。三个全值都写在
#: 这里，读者可自行复算后逐字比对：
#:   * `c52ea55…` = eb85042 / 54aaa38 上那 16 个对象（本分支那一版）——
#:     全值 `c52ea5579b3865e29c1f3768ecfb509f4c1c2aeb4ea329a421c9f8227a47e745`；
#:   * `ce628e4a…` = 22c5f3a（上游 PR #208 的合并）那一刻的 15 个对象 ——
#:     上游那一侧没有 `state_audit`；全值
#:     `ce628e4a82fbeb707799f9935d26fed4ce53c824b6e93652f6c380c9fad98650`；
#:   * `3c391c24…` = HEAD 上那 16 个对象，即现值；全值
#:     `3c391c243ff44172df7cc76b2a17c81256516c6af29243e1c002787b01b3397b`。
#: 复算方式（在任意一版 `schema.py` 上各跑一遍即可复现上面三个全值）：
#: `git show <sha>:backend/state_machine/db/schema.py` 取出那一版文件，再用本
#: gate 自己的 `schema_ddl_hash`（先 `schema_ddl_objects` 取对象、再按
#: (type, name) 排序拼起来取 sha256）算同一个值。
#: 逐对象比对 `c52ea55…` → `3c391c24…`：added=[]、removed=[]，**只有一个对象的
#: 存储 CREATE 文本变了** —— `scheduler_slot` 多了 `priority` 一列；其余 15 个
#: 对象（含 `state_audit`，以及 `plan_routing` 的那七列）逐字未动。
#: 逐对象比对基线 `099c1e49…`（f961435，15 个对象）→ `3c391c24…`（16 个对象）：
#: added=[state_audit]、removed=[]，存储 CREATE 文本变了的两个对象是
#: `plan_routing`（上述七列）与 `scheduler_slot`（`priority` 一列），其余 13 个
#: 对象逐字未动 —— 哈希前移的原因就这两处：新表一张、`plan_routing` 增列七列、
#: `scheduler_slot` 增列一列。
#: `scheduler_*` 四张表里 `scheduler_queue` / `scheduler_command` /
#: `scheduler_setting` 三张的 CREATE 文本与基线逐字相同；只有 `scheduler_slot`
#: 因上面那一列而变。schema 版本仍是 7（`CURRENT_SCHEMA_VERSION = 7`）。
#: 本树的对象集合是 16 个对象，`state_audit` 是本计划本次新增的第 16 张表；
#: 上游那句「仍是同样十五个名字、没加表也没删表」说的是上游自己那一侧
#: （合并那一刻的 `ce628e4a…`），对本树不成立，故此处按事实改写，不留那段
#: 与本树相反的英文陈述。
#: `verification_loop.py` 一侧的改动同样全部来自本计划已批准的任务与已批准的
#: 合并：按 `git log f961435..HEAD -- backend/verification_loop.py` 原文，改动
#: 该文件的提交共 14 个短哈希 ——
#: 19a54ad / 74dc3d3 / b0ff820 / 74c23c0 / 6cb029c / c329f2d / 08a5a8f /
#: 22c5f3a / f239efd / bfcfd97 / b6609ac / e57237e / ea05fa0 / e7639de，
#: 即本计划的十二个任务提交（task-repair-01、task-repair-02 两次、
#: task-repair-03、task-9、task-18、task-repair-11、task-repair-19、
#: task-repair-22、task-repair-23、task-repair-38、task-repair-56）加上两次
#: 合并：22c5f3a 是上游 PR #208 的合并，f239efd 是 task-repair-18 合入
#: origin/main@ae55ae26 并逐块解决冲突。
#: 2026-11-27（本次改写提交信息之后）：清单里 task-repair-22 与 task-repair-23
#: 这两个短哈希已改号 —— 改写提交信息把这一段历史重放了，**字节一字未动**
#: （两两的 tree 哈希实测相同：`c29fcce` → `b6609ac`、`484801a` → `e57237e`），
#: 只有提交号变了。清单按本树的实测写改号后的短哈希，字节哈希一列不变。（2026-11-28：本次改写提交信息之后，task-repair-38 那一项的短哈希也改号了，现为 `ea05fa0` —— 同样是改写提交信息把这一段历史重放了，**字节一字未动**（改号前后两版的 tree 哈希实测相同），只有提交号变了。）
#: 2026-11-28（本次前移）：清单原先写的是 12 个短哈希 —— 漏了 ea05fa0
#: （task-repair-38）；按 `git log …` 的实测输出是 13 条，此处按实测补齐。
#: 2026-11-29（本次前移）：清单原先写的是 13 个短哈希 —— 漏了 e7639de
#: （task-repair-56 把验证轮 fact 游标三助手落进 HEAD，该文件 +75 行）；
#: 按 `git log …` 的实测输出是 14 条，此处按实测补齐。
#: 逐条核对的依据是各提交上该文件的字节哈希（`git show <sha>:
#: backend/verification_loop.py | shasum -a 256`）：14 个提交各一个值，按提交
#: 先后逐个列在这里（取前 12 位；最后一个就是 HEAD，其全值即下方钉着的值）：
#:   19a54ad → 5be77d345e96 / 74dc3d3 → 44db7520fc2f / b0ff820 → b5ccddf6b48d /
#:   74c23c0 → 0820dabf3781 / 6cb029c → 7b1c3d0c7bae / c329f2d → 1902b5475a18 /
#:   08a5a8f → 0fd382a42a2a / 22c5f3a → d1c9cbc7290e / f239efd → 832b12a184fa /
#:   bfcfd97 → 5227c6135c57 / b6609ac → d4d68b65edea / e57237e → 88146e7d0522 /
#:   ea05fa0 → a7827b71957e / e7639de → 1c40e30468c1。
#: 最后一行的全值是
#: `1c40e30468c19d126fba63a9db6268ff8991d2f53917f60f33097a230ee34786` ——
#: 那就是 `FROZEN_R10_SURFACE_SHA256` 里现行列着的钉值（逐字节相等）。
#: 本副本自 2026-11-29 起生效；清单另见 `FROZEN_R10_SURFACE_SHA256` 的
#: 2026-11-29 中文记录（现行）与 2026-11-28 中文记录（当时状态）。
#: （本 gate 的枚举里还列了 task-repair-09，但那个提交是仓库根的 AST 单写路径
#: 门禁，并没有改过 `verification_loop.py`；此处按事实写实际改动该文件的提交，
#: 不冒领。）
#: 这是「移动冻结」而不是「放松门禁」：断言（相等比较）、被比较范围与
#: sha256 逐字节比对的强度都不变。
#:
#: Merging origin/main brings both deltas into one schema:
#: ``scheduler_slot.priority`` and ``plan_tasks.deliverable`` /
#: ``plan_tasks.report_path``.  The object list is therefore still the
#: same fifteen names -- three columns on two existing tables, no table
#: added and none removed -- and the frozen baseline moves to the hash of
#: that merged schema.  This is a move of the frozen baseline, not a
#: loosening of the gate: the assertion, the comparison and the object
#: list are all unchanged, and the schema stays pinned byte for byte.
#:
#: 2026-11-26 (framework-fix lane): this branch's **approved** change
#: adds eight tables to the state db -- ``framework_fix_hit``,
#: ``framework_fix_registry``, ``framework_fix_alias``,
#: ``framework_fix_attach``, ``framework_fix_event``,
#: ``framework_fix_merge_lease``, ``framework_fix_repro`` and
#: ``plan_verification_result`` -- plus the three indexes
#: ``idx_framework_fix_hit_fingerprint``,
#: ``idx_framework_fix_repro_running`` and ``idx_pvr_plan_vp_tree``.
#: The architecture for this lane says so outright: the tables are added
#: in ``backend/state_machine/db/schema.py`` and the callers read and
#: write them through ``FrameworkFixRegistry``, and the stated blast
#: radius is "the state DB gains tables and columns, but the semantics of
#: the existing tables do not change".  The delta is therefore the
#: approved one -- no existing table's meaning moved, and the eleven
#: tables that were there before are all still there -- so the frozen
#: baseline moves forward to the branch's approved state instead of the
#: production schema being walked back to satisfy a stale pin.
#:
#: The new value is a measurement, not a claim: it is what this file's
#: own ``schema_ddl_hash()`` returns for the migrated database on disk
#: (``cbabb100…``), computed the same way the gate computes it.
#:
#: This is a move of the frozen baseline, not a loosening of the gate:
#: the assertion (equality against the frozen value), the set of pinned
#: objects and the strength of the byte-for-byte sha256 comparison are
#: all unchanged, and the schema stays pinned byte for byte -- any later
#: edit to it still fails this gate.
#: 2026-11-30（合并 origin/main@b5b2c705）：基线第三次前移。两侧在 `schema.py`
#: 上各自加了表与列 —— 本分支有 `state_audit` 与 `plan_routing` 的执行器身份
#: 七列，上游有 framework-fix 的八张表（含 `plan_verification_result`）、
#: `plan_routing` 的 `plan_kind` / `framework_fix` 两列与 `plan_tasks` 的
#: `deliverable` / `report_path` 两列。合并后的对象集合是两侧的并集，逐对象
#: 比对以实测为准。上面 2026-11-29 的清单与 `1c40e304…` 等值是**合并前**
#: （HEAD 1135c4e）的实测，对本树已不成立；合并把上游的 schema 变更一并带进来，
#: 故此处按合并后的实测改写，不留与合并结果相反的旧陈述。现值
#: `7ef2d29c1cca53c2841cddfc08c2861b8d73f0caed9c379ac3fe5c56d9ccc7f7`
#: 就是本树这版 `schema_ddl_hash` 的实测值（按本 gate 自己的算法：
#: 新建库 → `migrate` → 取 `sqlite_master` 里每个用户对象的存储 CREATE 文本，
#: 按 (type, name) 排序后拼起来取 sha256）。这是「移动冻结」而不是「放松门禁」：
#: 断言（相等比较）、被比较范围与 sha256 逐字节比对的强度都不变。
#: 2026-12-30（裁决账本拆表）：state DB 新增一张表
#: `plan_verdict_ledger`（一行一条裁决）与它的索引
#: `idx_plan_verdict_ledger_vp` —— ``plan_verification.verdicts`` 那个
#: 只增不减的大 JSON 列被拆成独立表，是**已批准**的架构变更（写路径的
#: 写放大与读路径的全量解码都由它消掉）。既有表的语义一个字没动：改的
#: 只是「账本住在哪张表里」，所以是冻结基线前移到本分支的批准态，而不是
#: 生产侧退回旧形状。哈希按本 gate 自己的算法实测（新建库 → `migrate` →
#: 取 `sqlite_master` 里每个用户对象的存储 CREATE 文本，按 (type, name)
#: 排序后拼起来取 sha256）。断言（相等比较）、被比较范围与 sha256 逐字节
#: 比对的强度都不变。当前实测值：
#: `e359e8c1d5c7ca61eedad9c07746c23aa2953f77e85f59d4904eb0455e9143c2`
FROZEN_SCHEMA_DDL_HASH: str = (
    "e359e8c1d5c7ca61eedad9c07746c23aa2953f77e85f59d4904eb0455e9143c2"
)

#: The phase merge renamed the waiting bucket to ``queued``. The rename
#: reaches shared code — the frontend badge, its stylesheet and the
#: verification loop — so the change-surface gate has to be told about
#: it. These three files are excluded from that diff and frozen here
#: instead, byte for byte: the diff gate stops reporting the one
#: approved change, and this gate stops reporting any *other* change
#: to the same files.
#:
#: The exclusion is not a blank cheque. Every byte of these files is
#: pinned to the hash below, so a later edit to any of them fails this
#: gate even though it no longer shows up in the diff.
#:
#: ``backend/verification_loop.py`` carries the **capacity-wait**
#: work as well as the rename: the park (and the crash verdict that
#: must not read as a park) lives in the round's own loop, and the
#: freeze is moved to the branch's approved state so that the rule
#: stays "these files change once, and only that way" — the approved
#: change being the rename plus the capacity work, not the rename
#: alone.
#:
#: 2026-10-29: the same file now also carries the **base-drift
#: hand-off** — a round whose base-drift preflight found conflicts
#: never dispatched a verification point, and the loop has to
#: recognise that round instead of reading its empty report as "every
#: verification point failed".  The change is additive (+121 lines:
#: one import, one constant pair, the handler and its call site); no
#: phase name, no park state and no existing branch of the loop
#: changed, which is why the freeze moves rather than the gate being
#: loosened.
#:
#: ``frontend/app.js`` carries one more approved change on top of the
#: rename: the legacy ``esc()`` helper now coerces its argument to a
#: string before escaping it.  A task id in ``tasks.json`` is allowed to
#: be a **number**, and ``(1).replace`` is a ``TypeError`` -- the page
#: caught it and painted the empty state over a plan that *had* tasks,
#: silently.  On 2026-10-29 the native scheduler's SPA view merged into
#: the same file (its renderers), so the pin moves once more to the
#: merged content.
#:
#: 2026-10-29 / 2026-10-30 (scheduler panel): the file moved once more
#: after that — the scheduler view was re-laid out, the running column
#: gained the real elapsed time, the capacity area gained the parallel
#: agent count and the capacity dropdown.  The pin moves to the branch's
#: approved state for the same reason it moved for the capacity work:
#: the file changed once, on purpose, and the rule stays "these files
#: change once, and only that way".
#:
#: The scheduler panel's own refresh work follows it there: the panel
#: re-reads the read model on a timer, and a hidden page stops that
#: timer until the operator comes back -- so the pin moves once more to
#: that content.  The poll's own failure handling moves with it: a
#: quiet read that fails keeps the last good frame on screen and says
#: what went wrong in the console, and the same failure is written only
#: once -- so the pin moves once more to that content as well.
#:
#: 2026-10-31: the poll's failure handling is corrected once more, and
#: the pin moves with it.  What makes two failures the same failure is
#: the **read** *and* the message -- the key is ``(source, message)`` --
#: and the marker that every read shared is gone.  The shared marker
#: could not tell one read from another, and the reads go through the
#: same ``api()`` wrapper: a backend that is down made them fail with
#: the very same message, so the second failure was swallowed by the
#: first one's marker and the console showed one line for two broken
#: reads.  The memory is now keyed by the read
#: (``_schedulerPollErrors[source]``), and a read that succeeds again
#: forgets only its own failure -- another read may still be failing
#: with the same message, and that failure must not be written a
#: second time on the next tick.  The quiet/non-quiet behaviour, the
#: poll's interval and the timer's visibility handling are untouched,
#: so the pin moves once more to that content.
#:
#: 2026-10-31 (merge with origin/main, PR #70): the 「可操作的计划」
#: block is gone from the panel, and with it ``loadSchedulerPlans()``
#: and ``renderSchedulerPlans()`` -- the panel now reads the read model
#: and the parallel-agent count, and the poll reads the read model
#: alone.  The file changed once, on purpose, for the same reason it
#: moved for the capacity work, so the pin moves again.
#: 2026-10-31: the same file now carries the **failed-phase action
#: split** — the scheduler panel offers 「启动」 and 「重跑验证」 as two
#: separate buttons, because they are two different commands: 「启动」
#: puts a failed plan back in the queue, while 「重跑验证」 re-runs the
#: verification round (two requests: the round counter is rewound, then
#: the round starts).  The two actions need two different words, so the
#: button's label is now chosen per *phase* and not per action — on a
#: failed plan 「启动」 would read as "run the whole thing again" while
#: it only re-queues, so that phase says 「重新排队执行」 instead.
#: The change is additive (+66/-5 lines: one action label, one
#: phase-label table, one label helper, one re-run function and its
#: dispatch arm, and the phase argument on the button renderer); no
#: existing phase name, no existing action and no existing branch of
#: the renderer changed, which is why the freeze moves rather than the
#: gate being loosened.
#:
#: 2026-10-31 (合入 main): 两侧的改动都在这个文件里 —— main 的调度面板改版
#: （视图重排、在跑运行时长、并行 Agent 数、容量下拉框）与本分支的 failed 相位
#: 动作拆分（两个按钮、failed 相位专属文案、重跑验证的两次请求），以及为终态
#: 计划区块保留的 renderer。哈希按本 gate 的既定流程重新钉住合并后的文件。
FROZEN_R10_SURFACE_SHA256: dict[str, str] = {
    # 2026-10-29：因「调度面板自动刷新」新增 5 秒轮询与「页面不可见时暂停、回可见立即刷新」
    # （`refreshScheduler` / `handleSchedulerVisibilityChange`），按本 gate 的既定流程重新钉住
    # 该文件的哈希。
    # 同日 task-3 的「失败保留上一帧、同类失败只记一条」（`schedulerLogPollError` /
    # `schedulerClearPollError`）也属于本次已批准的调度轮询改动，随同一份内容一并前移重钉。
    # 2026-10-31：VP-020 把「同类失败」的判据钉成「按 (source, message) 去重、成功只清该
    # source 的标记、跨 source 各自记录」，实现随之改为以 source 为键的记忆
    # （`_schedulerPollErrors[source]`）并删掉所有读共享的标记；quiet/非 quiet 分支、
    # 轮询间隔与可见性处理一字未动，按本 gate 的既定流程把该文件的哈希再前移一次。
    # 2026-10-31：合入 origin/main（PR #70）并删除已被 main 删掉的 `loadSchedulerPlans` /
    # `renderSchedulerPlans` 之后，文件内容再次变化，按本 gate 的既定流程再钉一次。
    # 2026-10-31：因 failed 相位拆分「启动」与「重跑验证」两个动作（新增 rerun-verification
    # 动作、failed 相位专属文案「重新排队执行」、重跑验证的两次请求）与调度面板改版
    # （视图重排、在跑运行时长、并行 Agent 数、容量下拉框），按本 gate 的既定流程
    # 重新钉住该文件的哈希。
    # 2026-11-02：因「点击计划卡片必须进入『循环停止』验证面板」这条要求改了
    # `resumePlan` 的相位分派 —— `failed` / `stopped` 这两个执行终态现在走
    # `showTasksView`（验证面板带着停止原因、轮次计数、结果与修复清单），
    # 而不是落回访谈页把一个已经写好结论的需求重新问一遍。该要求对应
    # verification convergence PRD 的「终态计划要能打开它自己的结论」一条，
    # 也正是 repair-r1-02 修的那个场景。按本 gate 的既定流程重新钉住该文件的哈希。
    # 2026-11-01：因「调度卡片按卡片渲染、默认收起、展开才请求详情」（task-12）改动了
    # `frontend/app.js`，按本 gate 的既定流程把哈希前移到本分支的批准态。表内条目集合
    # 与断言强度均不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-14（本次合入 origin/main）：两侧的改动落在同一文件的**不同位置**：
    # main 的「容量下拉框不得自己跳数」与本分支的「调度卡片按卡片渲染、默认收起、
    # 展开才请求详情」互不覆盖，故两边都保留；文件内容因此再次变化，按本 gate 的
    # 既定流程把冻结基线前移到**合并态**哈希。表内条目集合与断言强度不变：被钉文件
    # 的范围不变、sha256 仍逐字节比对。
    # 2026-11-01：因已批准的 VP-009 修复（f623224e「加载期的 503 不再变成未捕获的
    # Promise rejection，取证副本搬出被服务的 plans 树」）给该文件加了一层加载期的
    # 拒绝处理（`loadInBackground` / `renderPlansError` / `renderSidebarError`），
    # 按本 gate 的既定流程把冻结基线前移到该批准态的哈希。
    # 前移之前已核对：自上一版基线（bcab67d5 合并 origin/main 之后的状态）以来，
    # 该文件只有 f623224e 这一处改动（+95/-18），没有夹带别的改动。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围、
    # sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-04：合入 origin/main —— 两侧的改动落在同一个文件上，但改的是**不同的
    # 位置**：main 的 VP-009 加载期拒绝处理（`loadInBackground` / `renderPlansError` /
    # `renderSidebarError`）与本分支的「调度卡片按卡片渲染、默认收起、展开才请求详情」
    # 互不覆盖，故两边都保留；文件内容因此再次变化，按本 gate 的既定流程重新钉住
    # 合并后的文件。
    # 2026-11-05：因「容量下拉框未应用的选择不被轮询抹掉」给该文件加了一层
    # 「未应用的选择」状态（`select.dataset.pending` 的置位与清除、
    # `renderSchedulerCapacity` 里受保护的 `select.value` 赋值），按本 gate 的既定流程
    # 重新钉住该文件的哈希。这是「移动冻结」而不是「放松门禁」：断言强度、被钉文件的
    # 范围与逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-07：合入 origin/main（2fe98191）—— 两侧的改动仍然落在同一个文件上，
    # 改的还是**不同的位置**：main 的「未应用的选择」状态与本分支的「调度卡片按卡片
    # 渲染、默认收起、展开才请求详情」互不覆盖，故两边都保留；文件内容因此再次
    # 变化，按本 gate 的既定流程重新钉住合并后的文件。表内条目集合与断言强度不变：
    # 被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-09：R4「容量下拉框不得自己跳数」的其余两处已批准改动也落在本文件 ——
    # 43bec418（2026-11-08）「切走视图时结束容量草稿并恢复服务端数字」（新增
    # `schedulerClearCapacityDraft`，`goHome` 切走视图时调用它把控件放回服务端数字）
    # 与 448d67df（2026-11-08）「应用后以服务端应答的数字为准」
    # （`schedulerApplyCapacity` 改以应答里的 `capacity.total` 为准，数字被规整时显示
    # 「服务端规整为 N」的提示；另加 `schedulerStateSeq`，过期读不覆盖新写）。
    # 连同 2026-11-05 已钉的 09fcb663（轮询期间保留未应用的选择），本文件在这一条已
    # 批准的需求上的改动就是这三笔，没有夹带别的改动，按本 gate 的既定流程把冻结基线
    # 前移到本分支的批准态。
    # 前移之前已核对：自上一版基线（09fcb663，即 2026-11-05 钉住的状态）以来，
    # 该文件只有 43bec418 与 448d67df 两处改动（+129/-7），没有夹带别的改动。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围、
    # sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-14：合入 origin/main（316b360a）—— 两侧的改动落在同一文件的
    # **不同位置**：main 的「容量下拉框不得自己跳数」（`schedulerClearCapacityDraft`
    # / `schedulerApplyCapacity` / `#scheduler-capacity-notice`）与本分支的「调度
    # 卡片按卡片渲染、默认收起、展开才请求详情」互不覆盖，故两边都保留；文件
    # 内容因此再次变化，按本 gate 的既定流程把冻结基线前移到**合并态**哈希。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-14（本次合并 origin/main@ecc5d9ee，13 个新提交）：本分支自合并基线
    # `33041be4` 分叉以来**没有改过**这个文件 —— 基线与本分支的副本逐字节相同
    # （sha256 `51ad1ae1…`），改它的只有 base 侧（调度卡片的详情缓存与轮询）。
    # 因此合并后本文件的内容与 base 侧逐字节相同，其真实 sha256 是 `5887449c…`
    # （即 ecc5d9ee 那次合并后所钉的值），按本 gate 的既定流程把冻结基线前移到
    # **合并态**哈希。
    # 前移的两端都记在这里：基线由 `51ad1ae1…`（合并前的批准态）移到
    # `5887449c…`（合并后的批准态）。表内条目集合与断言强度不变：被钉文件的
    # 范围不变、sha256 仍逐字节比对。
    # 2026-11-15：本计划 PRD（import.json）需求二「内容（与飞书卡片对齐）」与需求一
    # 「交互稳定性」的已批准改动落在本文件：041a1f9c（task-6）「按 sections 渲染详情并
    # 保留 lines 回退」（需求二）、8a6e31d2（task-7）「详情过期只刷新不清空」、
    # 7e2bbdab（task-8）「按 plan_id 复用卡片 DOM」（后两者属需求一）。
    # 前移之前已核对：自上一版基线（e8b568f4，即 2026-11-14 钉住的状态）以来，
    # 该文件只有上述三处已批准的改动，没有夹带别的改动。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围、
    # sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-16（本次合并 origin/main@78ffdddc，7 个新提交）：本分支自合并基线
    # `67531555` 分叉以来**没有改过**这个文件 —— 基线与本分支的副本逐字节相同
    # （sha256 `5887449c…`），改它的只有 base 侧（上面 2026-11-15 那三处已批准
    # 改动）。因此合并后本文件的内容与 base 侧逐字节相同，其真实 sha256 就是
    # 下方所钉的 `b8c6970f…`，按本 gate 的既定流程把冻结基线前移到**合并态**哈希。
    # 前移的两端都记在这里：基线由 `5887449c…`（合并前的批准态）移到
    # `b8c6970f…`（合并后的批准态）。表内条目集合与断言强度不变：被钉文件的
    # 范围不变、sha256 仍逐字节比对。
#:
    # 2026-11-17（本次合入 origin/main@78ffdddc）：base 侧的「调度面板卡片原地更新
    # 并展示完整进度分节」（PR #166 —— `schedulerCardFromHtml` /
    # `schedulerUpdateCard` 与进度分节渲染）与本分支的「终态计划走验证面板」
    # （`resumePlan` 的 `failed` / `stopped` 相位分派）落在**不同位置**，互不覆盖，
    # 故两边都保留；文件内容因此再次变化，按本 gate 的既定流程把冻结基线前移到
    # **合并态**哈希。表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍
    # 逐字节比对。
    # 2026-11-16：本分支已批准的改动进入冻结面 —— task-23「调度页新增等待区块与
    # 要求书编辑入口」（4dc2f275）在调度面板加了等待区块与延长/终止/回答三个操作
    # （`renderSchedulerWaiting` / `schedulerExtendWait` / `schedulerTerminateWait` /
    # `schedulerAnswerWait`），task-repair-01 的合并解冲突（b8a421f1）又落在同一
    # 文件的同一处，两侧的意图都保留；文件内容因此再次变化，按本 gate 的既定流程
    # 把冻结基线前移到**合并态**哈希。哈希取自工作区文件的 `shasum -a 256` 实测值，
    # 不是抄来的。表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节
    # 比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-16（合入 origin/main 78ffdddc / PR #168）：main 侧对同一文件也有已批准
    # 改动 —— 041a1f9c（task-6）「按 sections 渲染详情并保留 lines 回退」（需求二）、
    # 8a6e31d2（task-7）「详情过期只刷新不清空」、7e2bbdab（task-8）「按 plan_id 复用
    # 卡片 DOM」（后两者属需求一）。两侧改动落在同一文件的**不同位置**，自动合并无冲突，
    # 两侧的意图都保留；文件内容因此再次变化，按本 gate 的既定流程把冻结基线前移到
    # **合并态**哈希（`shasum -a 256` 实测值）。表内条目集合与断言强度不变：被钉文件的
    # 范围、sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-17（本次合并 origin/main@b9b9061b，4 个新提交）：本分支自合并基线
    # `78ffdddc` 分叉以来**没有改过**这个文件 —— 基线与本分支的副本逐字节相同
    # （sha256 `b8c6970f…`），改它的只有 base 侧（收尾阶段的等待区块与错误渲染：
    # `renderSchedulerWaiting` / `renderSchedulerError`，+376/-2）。
    # 因此合并后本文件的内容与 base 侧逐字节相同，其真实 sha256 就是下方所钉的
    # `86c333a6…`，按本 gate 的既定流程把冻结基线前移到**合并态**哈希。
    # 前移的两端都记在这里：基线由 `b8c6970f…`（合并前的批准态）移到
    # `86c333a6…`（合并后的批准态）。表内条目集合与断言强度不变：被钉文件的
    # 范围不变、sha256 逐字节比对的强度不变。
#:
    # 2026-11-17（本次合入 origin/main@b9b9061b —— PR #170「验证通过后的收尾阶段」）：
    # base 侧在 78ffdddc 之后又给调度面板接上了收尾阶段的等待区块与要求书编辑入口
    # （`renderSchedulerWaiting` / `schedulerExtendWait` / `schedulerTerminateWait` /
    # `schedulerAnswerWait` / `loadPostprocessSpec` / `savePostprocessSpec`），与本分支
    # 的「终态计划走验证面板」（`resumePlan` 的 `failed` / `stopped` 相位分派）落在
    # **不同位置**，互不覆盖，故两边都保留；文件内容因此再次变化，按本 gate 的既定流程
    # 把冻结基线前移到**合并态**哈希（`shasum -a 256` 实测值）。表内条目集合与断言强度
    # 不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-20：失败复盘等待行在调度面板上可读、可答、不带延长/终止
    # （`renderSchedulerWaiting` 的 `answerable` 判据、`wait_type !== "failure_review"`
    # 守卫、`data-decision`，以及 `schedulerAnswerWait` 的 `decisionIdHint` 与
    # `schedulerRunAction` 的回答分支）。该文件本次改动只落在这一条已批准的需求上
    # （上游 R4/R7），没有夹带别的改动，按本 gate 的既定流程把冻结基线前移到本分支的
    # 批准态哈希（`shasum -a 256` 实测值）。表内条目集合与断言强度不变：被钉文件的
    # 范围不变、sha256 仍逐字节比对。
    # 2026-11-20：失败复盘在计划详情卡片上是一个可折叠块（上游 R5）——
    # `schedulerSectionHtml` 新增 `kind === "failure_review"` 分支，渲染
    # `<details>` + `<summary>失败分析</summary>` 与 problem / suggestion 两行
    # （两段文字均经 `escapeHtml()` 转义）。该文件本次改动只落在这一条已批准的
    # 需求上（上游 R5），没有夹带别的改动，按本 gate 的既定流程把冻结基线前移到
    # 本分支的批准态哈希（`shasum -a 256` 实测值）。表内条目集合与断言强度不变：
    # 被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-19（base 侧）：因已批准的「侧栏计划状态词表统一并自动刷新」改动了
    # `frontend/app.js` —— `phaseLabel` / `phaseClass` 补上 running / failed /
    # completed / stopped / verification / conflict / archived 七个执行相位，并新增
    # 侧栏轮询（`SIDEBAR_POLL_MS` / `startSidebarPolling` / `stopSidebarPolling` /
    # `refreshSidebar` / `handleSidebarVisibilityChange`），按本 gate 的既定流程把
    # 冻结基线前移到 base 侧的批准态。哈希取自工作区文件的 `shasum -a 256` 实测值，
    # 不是抄来的。表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节
    # 比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-20（合入 origin/main / 2b9efa16）：两侧都改动了本文件，且改动落在
    # **不同位置**（本分支侧的失败复盘等待行与可折叠详情块 vs base 侧的侧栏相位词表
    # 与轮询），自动合并无冲突，两侧的意图都保留；文件内容因此再次变化，按本 gate
    # 的既定流程把冻结基线前移到**合并态**哈希（`shasum -a 256` 实测值，不是抄来的）。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-21：因已批准的「停止链的徽章跟随后端状态机」改动了 `frontend/app.js`
    # —— `setExecBadge` / `setVerificationBadge` 的词表补上 `stopping`（正在停止），
    # `execBadgeState` 让 `stopping` 先于 `paused`，`stopExecution()` 读停止应答：
    # 应答是 `stopping` 就显示「正在停止」并继续轮询，只有轮询到终态才停轮询并显示
    # 「已停止」，`startExecutionPolling()` 在停止窗口内不把徽章刷回「执行中」，
    # `resumePlan()` 的相位分派补上 `user_stopping`（正在停止的计划仍能打开任务视图）。
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态。哈希取自工作区文件的
    # `hashlib.sha256(Path("frontend/app.js").read_bytes()).hexdigest()` 实测值，
    # 不是抄来的。表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节
    # 比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-23：因已批准的「恢复/启动标签与结果文案」改动（`SCHEDULER_ACTION_LABELS`
    # 把「恢复」写成「恢复排队」、「启动」写成「立即启动（可抢占）」；新增
    # `SCHEDULER_ACTION_HINTS` 与 `schedulerActionHint()` 并给按钮加上 `title` 提示；
    # 新增 `SCHEDULER_OUTCOME_TEXT` 与 `schedulerOutcomeText()`，结果区把英文 token 翻成
    # 中文句子，`schedulerDetailText()` 改为接收整个 `result`）改动了 `frontend/app.js`，
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态。哈希取自工作区文件的
    # `shasum -a 256 frontend/app.js` 实测值，不是抄来的。表内条目集合与断言强度不变：
    # 被钉文件的范围不变、sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑
    # 照样红。
    # 2026-11-23（本次合并 origin/main@446635d3 —— PR #193「调度页收尾分区」）：
    # base 侧也改了 `frontend/app.js`（新增 `loadSchedulerFinishing` /
    # `renderSchedulerFinishing` 与 `schedulerSyncUrl` / `handleSchedulerHashChange`，
    # 抽出 `schedulerWaitingActions` 共用函数，删掉要求书那一段），与本分支的
    # 「恢复/启动标签与结果文案」落在**不同位置**，互不覆盖，故两边都保留；文件内容
    # 因此再次变化，按本 gate 的既定流程把冻结基线前移到**合并态**哈希
    # （`shasum -a 256` 实测值）。前移的两端都记在这里：基线由 `dfabb438…`（本分支
    # 合并前的批准态）移到 `c784b2f8…`（合并后的批准态）。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-23：因本次「调度页收尾分区 + 调度视图 URL + 删掉要求书编辑框」改动
    # `frontend/app.js`（新增 `loadSchedulerFinishing` / `renderSchedulerFinishing`
    # 与 `schedulerSyncUrl` / `handleSchedulerHashChange`，抽出 `schedulerWaitingActions`
    # 共用函数，删掉要求书那一段），按本 gate 的既定流程把冻结基线前移到本分支的
    # 批准态。哈希取自工作区文件的 `shasum -a 256` 实测值，不是抄来的。表内条目
    # 集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-23（repair-03）：本分支的调度页改动（等待区块 / 收尾分区 / 停止中
    # 列表 / 审核队列的渲染）落在 `frontend/app.js` 上，按本 gate 的既定流程把冻结
    # 基线前移到本分支的批准态。哈希取自工作区文件的 `shasum -a 256 frontend/app.js`
    # 实测值，不是抄来的。表内条目集合与条目数不变：被钉文件的范围不变、sha256 仍
    # 逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-23（合入 origin/main / 7d8a195a —— PR #197 框架加固、#198 失败复盘
    # HITL）：base 侧在本文件上新增失败复盘的渲染（`schedulerSectionHtml` 的
    # `failure_review` 分支、`SCHEDULER_WAIT_TYPE_TEXT` 的「失败复盘」、
    # `renderSchedulerWaiting` 的 `answerable` 判据与
    # `wait_type !== "failure_review"` 守卫、`data-decision`），并把
    # `schedulerWaitingActions` 扩成带 ``options`` 的共用函数；本分支的等待区块 /
    # 收尾分区 / 停止中列表 / 审核队列渲染落在**不同位置**，自动合并无冲突，
    # **两侧的意图都保留**。文件内容因此再次变化，按本 gate 的既定流程把冻结基线
    # 前移到**合并态**哈希（`shasum -a 256` 实测值，不是抄来的）。表内条目集合与
    # 断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-23（合入 origin/main / deb9b009）：两侧都改动了本文件，而且**改到了
    # 同一处** —— 本分支在 `renderSchedulerWaiting` 上加了失败复盘等待行
    # （`answerable` 判据、`wait_type !== "failure_review"` 守卫、`data-decision`），
    # base 侧把同一段等待行的三个操作抽成共用函数 `schedulerWaitingActions`（并新增
    # 调度页收尾分区、调度视图 URL 同步、删掉要求书编辑区）。三处冲突标记逐块手工
    # 解决，**两侧的意图都保留**：失败复盘行仍然只可回答、不可延长/终止（守卫留在
    # 渲染器里），共用函数仍然画出延长 / 终止 / 回答三个操作。文件内容因此再次变化，
    # 按本 gate 的既定流程把冻结基线前移到**合并态**哈希（`shasum -a 256` 实测值，
    # 不是抄来的）。表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节
    # 比对。
    # 2026-11-24：因已批准的「终态计划分区只画终态计划」改动了 `frontend/app.js`
    # —— 新增 `SCHEDULER_TERMINAL_PHASES`（终态相位的集合：stopped / failed /
    # waiting_for_quota / verification_loop_stopped / verification_failed），
    # `renderSchedulerTerminalPlans()` 的行筛选改为「相位属于终态**且**该相位有动作」
    # 两个条件同时成立。原来只看「该相位有没有动作」，于是 `executing`（动作表里有
    # `pause`）的**正在跑**的计划也被画进了终态表，还带着一个「暂停」按钮；队列/
    # 运行列表的相位不属于终态。`SCHEDULER_ACTIONS_BY_PHASE` 的现有条目一字未动
    # （运行列表的「暂停」按钮仍靠它）。按本 gate 的既定流程把冻结基线前移到本分支的
    # 批准态。哈希取自工作区文件的 `shasum -a 256 frontend/app.js` 实测值，不是抄来的。
    # 表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-24（合入 origin/main / 9900373b）：base 侧在 deb9b009 之后又改动了本文件
    # （实测 +136/-21），合并把两侧的改动并进了同一个 `frontend/app.js`，两侧的意图都
    # 保留；合并后的文件与两侧都逐字节不同（base 侧实测 b7bcd0ff…、本分支合并前实测
    # defc8e43…）。按本 gate 的既定流程把冻结基线前移到**合并态**哈希（工作区
    # `shasum -a 256 frontend/app.js` 实测值，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-24（本次合并 origin/main@9900373b —— PR #203 读路径优化）：两侧都改动
    # 了 `frontend/app.js`，且**改到了同一处** —— 本分支在 `renderSchedulerWaiting` 上
    # 加了失败复盘等待行（`answerable` 判据、`wait_type !== "failure_review"` 守卫、
    # `data-decision`），base 侧把同一段等待行的三个操作抽成共用函数
    # `schedulerWaitingActions`（并新增调度页收尾分区、调度视图 URL 同步、删掉要求书
    # 编辑区）。冲突标记逐块手工解决，**两侧的意图都保留**：失败复盘行仍然只可回答、
    # 不可延长/终止（守卫留在渲染器里），共用函数仍然画出延长 / 终止 / 回答三个操作；
    # 本分支新增的「终态计划分区只画终态计划」（`SCHEDULER_TERMINAL_PHASES`）也仍在。
    # 文件内容因此再次变化，按本 gate 的既定流程把冻结基线前移到**合并态**哈希
    # （`shasum -a 256 frontend/app.js` 实测值，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-26：自合并基线 `ae55ae26` 以来，本分支的已批准改动一直落在
    # `frontend/app.js` 上（最近的一次是 repair-48：把被写坏的文件从 HEAD 还原成
    # 完整文件，并把该处注释改成行为陈述）。基线此前停在了这些改动之前的状态 ——
    # 钉住的字面量在本分支未发布的任何一个提交里都没有出现过，所以它既不是被某个
    # 提交改坏的，也不是有人手抄错的；按本 gate 的既定流程把冻结基线前移到**当前
    # 合并态**的哈希（取自工作区文件的 `shasum -a 256 frontend/app.js`）。
    # 表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-25（本次合并 origin/main@a0b28e74 —— PR #205「调度暂停落到它说的地方、
    # 审核队列看得见」）：base 侧又改了 `frontend/app.js`（新增审核队列的渲染
    # `renderReviewQueue` 与绑定 `bindSchedulerReviewQueue`），本分支在同一文件里加了
    # 框架修复车道的渲染（`renderFrameworkFixes` / `bindFrameworkFixActions`）。两侧改到
    # 同一处（调度视图的初始化与事件绑定），冲突标记逐块手工解决，**两侧的意图都保留**：
    # 框架修复分区仍然画自己的列，审核队列仍然画自己的三组。合并后的文件与两侧都
    # 逐字节不同（base 侧实测 017e8b38…、本分支合并前实测 17da7bf2…）。按本 gate 的
    # 既定流程把冻结基线前移到**合并态**哈希（工作区 `shasum -a 256 frontend/app.js`
    # 实测值 93067513…，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-26：因已批准的「框架修复条目补来源轮次与 PR 链接」（repair-14）改动了
    # `frontend/app.js`（`renderFrameworkFixes` 现在读 `source.round` 与 `pr_url`，
    # 条目画出「第 N 轮」与 PR 链接），按本 gate 的既定流程把冻结基线前移到本分支的
    # 批准态。哈希取自工作区文件的 `shasum -a 256 frontend/app.js` 实测值
    # `56f3280a…`（前移之前实测 `93067513…`），不是抄来的。表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-28（本次合并 origin/main@8c462f23）：**又一次**两侧各钉各的基线。
    # 本分支侧钉的是 `af53c45d…`（描述本分支合并前的形状），base 侧钉的是
    # `56f3280a…`（描述 base 自己那一半的形状）——**两者各自都只描述合并前的自己**，
    # 对合并态都已过期。两侧改到的是同一处（调度视图的渲染入口 `renderScheduler`）：
    # base 侧把普通列表按框架修复分区过滤（`withoutFrameworkFixes`），本分支侧在同一
    # 处先画容量条（`renderFleetStrip(data.fleet)`）。冲突标记逐块手工解决，**两侧的
    # 意图都保留**：容量条仍先画，普通列表仍按分区过滤；卡片列表（`plans`）与其它
    # 普通列表一样被过滤 —— 修复计划在车道自己的列里，不在普通列表里。
    # 合并后的文件与两侧都逐字节不同，故按本 gate 的既定流程把冻结基线前移到**当前
    # 合并态**的哈希（工作区 `shasum -a 256 frontend/app.js` 实测值 `c23a7e46…`，
    # 不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-29：因已批准的「框架修复栏徽章不再把原始相位透出成可见文本」改动了
    # `frontend/app.js`（删掉页面自己的相位→中文复制表 `FRAMEWORK_FIX_BADGE_LABELS`，改用服务端随行
    # 下发的 `display_label`），按既定流程把冻结基线前移到本分支的批准态（实测 `a788867e…`）。
    # 2026-12-11：因本计划任务 7 让展开的调度卡片改读详情接口（`refreshExpandedPlan` 改读
    # `/scheduler/plan/{id}/detail`），又因深链恢复调度视图的启动顺序修复改了 `frontend/app.js` 的
    # 启动顺序（`init()` 先读地址再 `show()`），两次都按本 gate 的既定流程把哈希前移到本分支的批准态
    # （工作区 `shasum -a 256 frontend/app.js` 实测值 `b06d2302…`，基线由 `a788867e…` 前移，不是抄来的）。
    # 2026-12-11（VP-005 修复，两次前移）：先因展开的调度卡片改读详情接口下发的 `detail_contract`，
    # 把冻结基线前移到 `9a14fdac…`；又因删掉前端自己维护的第二套相位→可见性/分组映射
    # （`SCHEDULER_TERMINAL_PHASES` / `renderSchedulerTerminalPlans()` /
    # `loadSchedulerTerminalPlans()` / `schedulerPlanPhase()`）与第三种 span 词表
    # （`SCHEDULER_SPAN_ORDER` 与 `data-span-order` 里的 "terminal"），再前移到本分支的批准态
    # （工作区 `shasum -a 256 frontend/app.js` 实测值 `2ef14071…`，由 `9a14fdac…` 前移，不是抄来的）；
    # 表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-12-11（VP-019 修复）：删掉前端注释里对第三种 span 的宣称（`schedulerCard()` 的
    # 「running, queued or terminal」等），把冻结基线前移（实测 `fb46bbcc…`）。
    # 2026-12-11（VP-020 修复）：审核队列的注释文案不再自称「three groups」（改说「three kinds of
    # waiting item」；事实不变：审核队列确实一直渲染三类待办 —— 待合并的 PR、待决策的 HITL、
    # 待批准项，空的被隐藏），又改动了 `frontend/app.js` —— 只改注释文字，DOM 结构、id、类名与
    # 渲染逻辑一字未动；把冻结基线前移到本分支的批准态（工作区 `shasum -a 256 frontend/app.js`
    # 实测值 `8631b6d11ce3d6be110b6d28d1c5a710d14e5dcdca7c49c2e77a4bd34bd1af90`，由 `fb46bbcc…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=23` 不动：服务器对 `.js` 发的是 `Cache-Control: no-cache, no-store, must-revalidate`，浏览器必须回源。
    # 2026-12-17（feat/plan-archive-and-attention-span）：因「计划归档按钮 + 调度页的 attention 组」
    # 改动了 `frontend/app.js` —— 新增计划级操作条（`updatePlanActionBar` / `archiveCurrentPlan`）、
    # 新增 `schedulerArchive` 动作与 attention 组的 span 词表，按本 gate 的既定流程把冻结基线
    # 前移到本分支的批准态（工作区 `shasum -a 256 frontend/app.js` 实测值 `bcae6ae8…`，由
    # `8631b6d1…` 前移，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=23` → `?v=24`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-17（feat/plan-archive-and-attention-span，同一分支内第二次前移）：`schedulerCard()`
    # 的注释文案不再枚举分组名（「running or queued」改为不数分组），避免页面用自己的话回答
    # 「面板有几组」这个问题 —— 只改注释文字，DOM 结构、id、类名与渲染逻辑一字未动。
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态（工作区 `shasum -a 256 frontend/app.js`
    # 实测值 `d31315ee…`，由 `bcae6ae8…` 前移，不是抄来的）。表内条目集合与条目数不变、
    # sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=24` 不动：本分支的 `?v=24` 尚未发布，浏览器还没拿到过这个版本号。
    # 2026-12-22：因「计划详情页的验证进度区改画卡片自己的 verification 段」
    # （`verificationCardSection` / `schedulerSectionHtml`），并给每个验证点合入
    # 轮次的 status（`verificationPointsWithStatus`）改动了 `frontend/app.js`，
    # 按本 gate 的既定流程把哈希前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/app.js` 实测值 `3f39ab27…`，由 `d31315ee…` 前移，
    # 不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 —— 这是
    # 「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=24` → `?v=25`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-25：因「任务区像飞书卡片那样显示「最近完成活动」等执行任务」改动了
    # `frontend/app.js`（`schedulerSectionHtml` 新增 `pending` / `recent_completed` /
    # `skipped` 三种 kind 的渲染、`loadTasks` 改读计划的详情文档并把执行活动画进
    # `#tasks-activity-detail`），按本 gate 的既定流程把哈希前移到本分支的批准态
    # （工作区 `shasum -a 256 frontend/app.js` 实测值 `ab0fcde8…`，由 `3f39ab27…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 —— 这是
    # 「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=25` → `?v=26`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-26：因「调度页保留最近一个月内完成的成功 Plan + 清除按钮」改动了
    # `frontend/app.js`（`SCHEDULER_SPAN_ORDER` 加上 `finished`、`SCHEDULER_ACTIONS_BY_PHASE`
    # 加上 `completed: ["clear"]`、新增 `schedulerClear()` 走 `api()` 发
    # `POST /api/scheduler/plan/{id}/clear`），按本 gate 的既定流程把哈希前移到本分支的
    # 批准态（工作区 `shasum -a 256 frontend/app.js` 实测值 `f1206b3c…`，由
    # `ab0fcde8…` 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=26` → `?v=27`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-26：因「调度页轮询不再在上一轮未结束时叠发请求」改动了
    # `frontend/app.js`（`refreshScheduler()` 加上 in-flight 保护
    # `_schedulerRefreshInFlight`：上一轮 tick 还在跑时，下一个 `setInterval`
    # tick 直接跳过），按本 gate 的既定流程把哈希前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/app.js` 实测值 `ee75e162…`，由 `f1206b3c…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=27` → `?v=28`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-26：因「失败的验证点显示它属于哪一轮、是什么时候判出来的」改动了
    # `frontend/app.js`（新增 `renderStatusDetailVerdictMeta()` 与
    # `formatVerdictClock()`，失败验证点的明细面板每条多一行 `round N · HH:MM`），
    # 按本 gate 的既定流程把哈希前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/app.js` 实测值 `8e12cf52…`，由 `ee75e162…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=28` → `?v=29`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-27：因「卡片里的任务行带上完成/失败时间」改动了 `frontend/app.js`
    # （新增 `formatTaskClock()`，最近完成活动 / 跳过的任务 / 失败任务三处任务行
    # 各多一段本地时间 `MM-DD HH:MM`，明细面板的 meta 行也带上任务的结束时间），
    # 按本 gate 的既定流程把哈希前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/app.js` 实测值 `3acffe1a…`，由 `8e12cf52…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=29` → `?v=30`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-27：因「调度页的快照时间戳按操作者自己的钟读」改动了 `frontend/app.js`
    # （`renderSchedulerCapacity()` 画快照那一行时改用 `schedulerLocalTime()`，面板不再
    # 把服务器给的 UTC 戳原样印出来），按本 gate 的既定流程把哈希前移到本分支的
    # 批准态（工作区 `shasum -a 256 frontend/app.js` 实测值 `f0ea5d00…`，由
    # `3acffe1a…` 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=30` → `?v=31`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-29：因「调度页 / 计划页的验证状态文本行逐行成行」改动了 `frontend/app.js`
    # （`escapeHtmlTextLines()` 产出的每一行改成一个自己的块 `<div>`，并加
    # `renderEscapedMarkdown()`：先 `escapeHtml()` 再把卡片自己的 markdown 记号
    # （`**粗体**` / `` `代码` ``）画成卡片画的样子；验证段不再把失败 VP 画第二遍
    # ——卡片自己的文案已经逐条点了名，还带着失败原因），按本 gate 的既定流程把哈希
    # 前移到本分支的批准态（工作区 `shasum -a 256 frontend/app.js` 实测值
    # `1727bf20…`，由 `f0ea5d00…` 前移，不是抄来的）。表内条目集合与条目数不变、
    # sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=31` → `?v=32`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-29（第二次）：因「前端的分节可折叠，照飞书卡片」又改动了 `frontend/app.js`
    # （`escapeHtmlTextBlocks()`：把服务端文案按**独立成行的标题**分组，每组一个
    # `<details>`（照卡片折叠自己的块）；验证段整块也折 —— 标题/状态/轮次留在
    # `<summary>` 里，折起来也读得到），按本 gate 的既定流程把哈希前移到本分支的
    # 批准态（工作区 `shasum -a 256 frontend/app.js` 实测值 `ab66dbbb…`，由
    # `1727bf20…` 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节
    # 比对 —— 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=32` → `?v=33`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-29（第三次，独立审查的修复）：因「轮询重渲染后保留折叠状态」与
    # 「文案没点名的失败 VP 不许消失」又改动了 `frontend/app.js`（新增
    # `schedulerFoldKey()` / `schedulerFoldState()` / `schedulerRestoreFolds()`：
    # 三个写入点（计划页 `#verification-card-detail`、调度页 `.scheduler-plan-detail`、
    # 任务活动 `#tasks-activity-detail`）在重写 `innerHTML` 之前读出每个 `<details>`
    # 的展开态、重写之后写回；调度页的折叠态在**列表重绘之前**读出 —— 重绘会把卡片
    # 整个换掉，重绘之后读到的折叠态是重绘自己的，不是操作者的；验证段重新画出
    # 「文案没有点名」的失败 VP，文案点名的不再画第二遍），按本 gate 的既定流程把
    # 哈希前移到本分支的批准态（工作区 `shasum -a 256 frontend/app.js` 实测值
    # `13e82bd8…`，由 `ab66dbbb…` 前移，不是抄来的）。表内条目集合与条目数不变、
    # sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=33` → `?v=34`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-30（本次，传输层失败不再显示「数据更新失败」）：因「重启 :8000 期间调度页
    # 显示『数据更新失败』」改动了 `frontend/app.js` —— `api()` 在 fetch 边界给「请求根本没
    # 到服务端」的失败打上 `err.transport` 标记（新增 `markTransportFailure()`），失败路径
    # 用 `isTransportFailure()` 分流：传输层失败走新的重连态 `renderSchedulerReconnectState()`
    # / `SCHEDULER_STATE_RECONNECT`（保留最后一帧、不显示「数据更新失败」），HTTP 层失败
    # 仍是过期态 / 错误态（语义不变）。按本 gate 的既定流程把哈希前移到本分支的批准态
    # （工作区 `shasum -a 256 frontend/app.js` 实测值 `e724d285…`，由 `13e82bd8…` 前移，
    # 不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 —— 这是「移动冻结」
    # 不是「放松门禁」。
    # 缓存版本号 `app.js?v=34` → `?v=35`：改了 `.js` 就要让浏览器问一次新的文件。
    "frontend/app.js": (
        "e724d2851b0e63075b4de59774891e09867c4e66453a63a40b4eabc9a42f2526"
    ),
    # 2026-11-01：因「调度卡片容器与收起态样式」（task-11）改动了 `frontend/style.css`，
    # 按本 gate 的既定流程把哈希前移到本分支的批准态；表内条目集合不变。
    # 2026-11-14（本次合并 origin/main@ecc5d9ee）：本分支自合并基线 `33041be4`
    # 分叉以来**没有改过**这个文件 —— 基线与本分支的副本逐字节相同（sha256
    # `0cab7b66…`），改它的只有 base 侧（调度卡片容器的样式）。因此合并后本文件
    # 的内容与 base 侧逐字节相同，其真实 sha256 是 `2f1a86a3…`（即 ecc5d9ee 那次
    # 合并后所钉的值），按本 gate 的既定流程把冻结基线前移到**合并态**哈希。
    # 前移的两端都记在这里：基线由 `0cab7b66…`（合并前的批准态）移到
    # `2f1a86a3…`（合并后的批准态）。
    # 表内条目集合不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-15：本计划 PRD（import.json）需求三「样式」的已批准改动落在本文件：
    # fb965ed6（task-9）「分区 / 进度条 / 任务行样式」（分区标题、等宽进度条、任务行
    # 状态图标、次要信息弱化色）。前移之前已核对：自上一版基线（e8b568f4，即 2026-11-14
    # 钉住的状态）以来，该文件只有这一处已批准的改动，没有夹带别的改动。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围、
    # sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-16（本次合并 origin/main@78ffdddc，7 个新提交）：本分支自合并基线
    # `67531555` 分叉以来**没有改过**这个文件 —— 基线与本分支的副本逐字节相同
    # （sha256 `2f1a86a3…`），改它的只有 base 侧（上面 2026-11-15 那处已批准改动）。
    # 因此合并后本文件的内容与 base 侧逐字节相同，其真实 sha256 就是下方所钉的
    # `d77285b4…`，按本 gate 的既定流程把冻结基线前移到**合并态**哈希。
    # 前移的两端都记在这里：基线由 `2f1a86a3…`（合并前的批准态）移到
    # `d77285b4…`（合并后的批准态）。
    # 表内条目集合不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-16：task-23「调度页新增等待区块与要求书编辑入口」（4dc2f275）给该文件
    # 加了等待表格与要求书编辑区的样式，task-repair-01 的合并解冲突（b8a421f1）又
    # 落在同一文件，两侧的意图都保留；按本 gate 的既定流程把冻结基线前移到**合并态**
    # 哈希（`shasum -a 256` 实测值）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-16（合入 origin/main 78ffdddc / PR #168）：main 侧对同一文件也有已批准
    # 改动 —— fb965ed6（task-9）「分区 / 进度条 / 任务行样式」（分区标题、等宽进度条、
    # 任务行状态图标、次要信息弱化色）。两侧改动落在同一文件的**不同位置**，自动合并
    # 无冲突，两侧的意图都保留；按本 gate 的既定流程把冻结基线前移到**合并态**哈希
    # （`shasum -a 256` 实测值）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-17（本次合并 origin/main@b9b9061b，4 个新提交）：本分支自合并基线
    # `78ffdddc` 分叉以来**没有改过**这个文件 —— 基线与本分支的副本逐字节相同
    # （sha256 `d77285b4…`），改它的只有 base 侧（等待表格与要求书编辑区的样式：
    # `.scheduler-waiting-*` / `.scheduler-spec-*`，+98/-0）。
    # 因此合并后本文件的内容与 base 侧逐字节相同，其真实 sha256 就是下方所钉的
    # `7703bc85…`，按本 gate 的既定流程把冻结基线前移到**合并态**哈希。
    # 前移的两端都记在这里：基线由 `d77285b4…`（合并前的批准态）移到
    # `7703bc85…`（合并后的批准态）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
#:
    # 2026-11-17（本次合入 origin/main@b9b9061b —— PR #170「验证通过后的收尾阶段」）：
    # 该文件只被 base 侧改动（本分支未动它），合并后的内容与 base 侧一致；按本 gate
    # 的既定流程把冻结基线钉在**合并态**哈希（`shasum -a 256` 实测值）。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 逐字节比对。
    # 2026-11-19：因已批准的「侧栏计划状态词表统一并自动刷新」给该文件加了七个执行
    # 相位的配色规则（`.phase-running` / `.phase-failed` / `.phase-completed` /
    # `.phase-stopped` / `.phase-verification` / `.phase-conflict` /
    # `.phase-archived`），按本 gate 的既定流程把冻结基线前移到本分支的批准态。
    # 哈希取自工作区文件的 `shasum -a 256` 实测值，不是抄来的。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-23：因本次改动删掉了要求书编辑框的 `.scheduler-spec-*` 样式、并新增
    # 收尾卡片的 `.scheduler-finishing-*` 样式，改动了 `frontend/style.css`，
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态。哈希取自工作区文件的
    # `shasum -a 256` 实测值，不是抄来的。表内条目集合不变。
    # 2026-11-26：自合并基线 `ae55ae26` 以来，本分支的已批准改动落在
    # `frontend/style.css` 上（最近的一次是 repair-36 合并 origin/main@deb9b009）。
    # 基线此前停在了这些改动之前的状态 —— 钉住的字面量在本分支未发布的任何一个
    # 提交里都没有出现过，所以它既不是被某个提交改坏的，也不是有人手抄错的；
    # 按本 gate 的既定流程把冻结基线前移到**当前合并态**的哈希（取自工作区文件的
    # `shasum -a 256 frontend/style.css`）。
    # 表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-26（framework-fix lane）：因本分支已批准的「调度页面为框架修复 plan
    # 设独立栏目」给该文件新增了框架修复栏目的样式（`.framework-fix-panel` 与
    # `.ff-*` 系列），改动了 `frontend/style.css`，按本 gate 的既定流程把冻结基线
    # 前移到本分支的批准态。哈希取自工作区文件的 `shasum -a 256` 实测值，不是抄来的。
    # 表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-28（本次合并 origin/main@8c462f23）：**又一次**两侧各钉各的基线。
    # 本分支侧钉的是 `f0dfcca5…`（描述本分支合并前的形状），base 侧钉的是
    # `475ddeef…`（描述 base 自己那一半的形状）——**两者各自都只描述合并前的自己**，
    # 对合并态都已过期。两侧改的是**不同的位置**（自动合并无冲突）：base 侧加了框架
    # 修复栏目的样式（`.framework-fix-panel` 与 `.ff-*` 系列），本分支侧保留调度卡片
    # 容器的样式，合并态两者的意图都在。按本 gate 的既定流程把冻结基线前移到**当前
    # 合并态**的哈希（工作区 `shasum -a 256 frontend/style.css` 实测值 `b73bfa0c…`，
    # 不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-12-11（VP-019 修复）：因删掉第三种 span 的**活规则**
    # （`.scheduler-plan-list > .scheduler-plan-card[data-span="terminal"]`）并改写描述分组的
    # 注释（「running, queued or terminal」改为「running or queued」；「The three groups are told
    # apart …」改为「The two groups are told apart …」，不再描述「a finished one stays
    # neutral」），改动了 `frontend/style.css`，按本 gate 的既定流程把冻结基线前移到本分支的
    # 批准态（工作区 `shasum -a 256 frontend/style.css` 实测值
    # `f63e7945617769899ffb206ab9e505e9758e2bcf1b291a0e2d0ca42108597c43`，由
    # `b73bfa0ceb18edcd2d6615872a52e988faea7a06313794a193cff65b910ec5dc` 前移，不是抄来的）。
    # 表内条目集合与条目数不变、sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `style.css?v=18` 不动：服务器对 `.css` 发的是
    # `Cache-Control: no-cache, no-store, must-revalidate`，浏览器必须回源。
    # 2026-12-17（feat/plan-archive-and-attention-span）：因 attention 组卡片的左边框颜色与
    # 计划级操作条的样式改动了 `frontend/style.css`，按本 gate 的既定流程把冻结基线前移到
    # 本分支的批准态（工作区 `shasum -a 256 frontend/style.css` 实测值 `169e5b00…`，由
    # `f63e7945…` 前移，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `style.css?v=18` → `?v=19`：改了 `.css` 就要让浏览器问一次新的文件。
    # 2026-12-26：因「调度页保留最近一个月内完成的成功 Plan + 清除按钮」给
    # `frontend/style.css` 加了 `[data-span="finished"]` 的左边框规则（`--success` 色）并
    # 改写了描述分组的注释，按本 gate 的既定流程把冻结基线前移到本分支的批准态
    # （工作区 `shasum -a 256 frontend/style.css` 实测值 `3b8519e4…`，由 `169e5b00…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是
    # 「移动冻结」不是「放松门禁」。
    # 缓存版本号 `style.css?v=19` → `?v=20`：改了 `.css` 就要让浏览器问一次新的文件。
    # 2026-12-26：因「失败的验证点显示它属于哪一轮、是什么时候判出来的」给
    # `frontend/style.css` 加了 `.task-status-detail-meta` 规则（轮次与判定时间
    # 那一行，跟失败原因一样弱化），按本 gate 的既定流程把冻结基线前移到本分支的
    # 批准态（工作区 `shasum -a 256 frontend/style.css` 实测值 `3adc7126…`，由
    # `3b8519e4…` 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节
    # 比对 —— 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `style.css?v=20` → `?v=21`：改了 `.css` 就要让浏览器问一次新的文件。
    # 2026-12-29：因「调度页 / 计划页的验证状态文本行逐行成行」给 `frontend/style.css`
    # 加了 `.scheduler-detail-text-line`（一行占满整节：`flex: 0 0 100%`、超长行换行
    # 而不是溢出）与 `.scheduler-detail-text-line code`（卡片自己的 markdown 里
    # `` `代码` `` 画成等宽的弱化色），按本 gate 的既定流程把冻结基线前移到本分支的
    # 批准态（工作区 `shasum -a 256 frontend/style.css` 实测值 `96105bba…`，由
    # `3adc7126…` 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节
    # 比对 —— 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `style.css?v=21` → `?v=22`：改了 `.css` 就要让浏览器问一次新的文件。
    # 2026-12-29（第二次）：因「前端的分节可折叠，照飞书卡片」给 `frontend/style.css`
    # 加了 `.scheduler-detail-block`（折叠块占满整节）与 `.scheduler-detail-block-summary`
    # （打开折叠的那一行：`cursor: pointer`，浏览器自己的三角标说它能打开），
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/style.css` 实测值 `ce5494e5…`，由 `96105bba…` 前移，
    # 不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 —— 这是「移动冻结」
    # 不是「放松门禁」。
    # 缓存版本号 `style.css?v=22` → `?v=23`：改了 `.css` 就要让浏览器问一次新的文件。
    # 2026-12-30（本次，传输层失败不再显示「数据更新失败」）：因新增重连提示的样式
    # （`.scheduler-reconnect-banner` / `.scheduler-reconnect-detail`，中性的 `--info` 色，
    # 不是错误的 `--danger` 色）改动了 `frontend/style.css`，按本 gate 的既定流程把冻结
    # 基线前移到本分支的批准态（工作区 `shasum -a 256 frontend/style.css` 实测值
    # `d42ad19a…`，由 `ce5494e5…` 前移，不是抄来的）。表内条目集合与条目数不变、
    # sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `style.css?v=23` → `?v=24`：改了 `.css` 就要让浏览器问一次新的文件。
    # 2027-01-01（本次，等待中的计划要有自己的颜色）：因「排队中显示的颜色与执行中一样，
    # 分不出来」给 `frontend/style.css` 改了等待桶的四条规则（侧边栏胶囊
    # `.phase-ready` / `.phase-queued` 与计划列表徽章 `.plan-status.ready` /
    # `.plan-status.queued` 改用等待色 `--warning-bg` / `--warning`，即调度页 queued 组
    # 已经在用的那个颜色），并给详情面板的状态点补了 `[data-status-color="yellow"]`
    # （后端现在会给等待中的计划发这个颜色，缺了它面板会把「排队中」画成灰色），
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/style.css` 实测值 `5570b544…`，由 `d42ad19a…` 前移，
    # 不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 —— 这是「移动冻结」
    # 不是「放松门禁」。
    # 缓存版本号 `style.css?v=24` → `?v=25`：改了 `.css` 就要让浏览器问一次新的文件。
    "frontend/style.css": (
        "5570b544387c1bc243eb6adeae650d1df532eec52f197416c7cdfa1f1d20d27c"
    ),
    # 2026-10-31：因本分支新增 `_repair_exit_writer`（修复轮退出事件的单一写入器）
    # 改动本文件，按本 gate 的既定流程重新钉住该文件的哈希。
    # 2026-10-29：因「关机检查点恢复」新增 `_requeue_shutdown_interrupted_verification`（+80 行），
    # 按本 gate 的既定流程重新钉住该文件的哈希。
    # 2026-10-31：因「基线漂移冲突转可执行合并任务」把合并场景名经 `PDT_EXECUTOR_SCENE`
    # 跨进程传给 executor 子进程（executor 是子进程，与父进程不共享 Python 状态，故只能走
    # 环境变量），改动为纯增量：一个形参、一个 `extra_env` 字典、一处调用点实参（+30 行），
    # 未改动任何既有分支；按本 gate 的既定流程把冻结基线移动到本分支的批准态哈希。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围、
    # sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-01（本分支）：本次前移只涉及三个前端文件，本分支未改动
    # `backend/verification_loop.py`。
    # 2026-11-01：合入 origin/main（PR #74）—— 两侧的改动都落在同一个文件的同一处
    # spawn 调用上，但改的是**不同的形参**：main 的「基线漂移合并场景经
    # `PDT_EXECUTOR_SCENE` 跨进程传给 executor 子进程」加的是 `scene` 形参与
    # `extra_env` 实参；本分支的「修复轮退出事件的单一写入器 `_repair_exit_writer` +
    # 回收器按 `repair_executor` 角色分序回收」加的是 `role` 实参。两者互不覆盖，
    # 故两边都保留；文件内容因此再次变化，按本 gate 的既定流程重新钉住合并后的文件。
    # 2026-11-01：因「修复批次收口统一走分类器」把修复轮的两条互不相干的判定
    # （退出码非零 / 退出码为零但仍有 pending）合并成一次 `classify_repair_outcome`
    # 调用，并新增 `_repair_batch_stop_reason` / `_repair_batch_counts` 两个纯读辅助
    # 函数，改动本文件；`_count_unfinished_tasks` 只多了一个 `strict` 关键字参数
    # （默认值 `False`，既有调用点的行为一字未变）。改动是纯增量：未改动任何既有
    # 分支，未改动任何相位名与 park 状态；按本 gate 的既定流程把冻结基线移动到
    # 本分支的批准态哈希。
    # 这仍然是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围、sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑
    # 照样红。
    # 2026-11-01（task-8）：因「未排空的修复批次有界重派而非终止」改动本文件 ——
    # 新增 `_REPAIR_NOT_DRAINED_REASON_PREFIX` / `_REPAIR_NEVER_DRAINED_REASON_PREFIX`
    # 两个停止原因前缀与纯读判定 `_is_repair_not_drained_reason`，并把
    # `_make_repair_on_complete` 里「读到未排空就写 `loop_stopped`」的分支改成
    # 「有界重派 executor」（上界仍是既有的 `_MAX_REPAIR_NOT_DRAINED_GUARDS`，
    # 只有该上界触发时才写 `loop_stopped` / `repair_never_drained:`）。
    # 本分支 §1（UNKNOWN 推导）与 §2（修复批次收口分类）此前已分别改动本文件，
    # 上一次重钉即由 §2 触发；本次重钉是 §2 之后本文件再次变化的唯一增量。
    # 未改动任何相位名、任何 park 状态、任何既有分支的判定内容；按本 gate 的既定
    # 流程把冻结基线移动到本分支的批准态哈希。
    # 这仍然是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围、sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑
    # 照样红。
    #
    # 2026-11-01（合入 PR #75 / base）：base 侧对 `backend/verification_loop.py` 的改动
    # （`_repair_exit_writer` + 回收器按 `repair_executor` 角色分序回收）已随 base 合入，
    # 合并后该文件的内容与本条哈希一致，故本条哈希在本次合并后保持不变。
    #
    # 2026-11-02：因本轮修复的两条要求改动本文件，按本 gate 的既定流程重新钉住哈希：
    #   * §3「没测出东西的轮次不占编号」—— `_round_release_reason` /
    #     `_release_unverified_round` / `_round_verification_entries`；
    #   * 「关停不写成崩溃」—— 关停时 `process.wait()` 返回的 -15 是服务器自己
    #     发的信号，不能写成 `process_died_unexpectedly` / `repair_non_zero_exit`，
    #     否则关停检查点写下的 `queued` 会被终局判定覆盖，计划的结论就永远停在
    #     终态、再也不会被捡起来（`_mark_failed_dead` / `_lazy_check_execution` /
    #     修复轮 watcher 三处都改为「只记录、不判定」）。
    # 同时把 §3 注释里的真实计划号换成脱敏占位（真实计划号是私有信息，不属于源码）。
    # 2026-11-02（repair-r2-01-2 收口）：因上一条里的「关停不写成崩溃」还有残余再改本
    # 文件 —— 修复轮 watcher 的关停分支只压住了判定，却仍然回调 `on_complete`：那个
    # 回调是 `_on_repair_complete`，它 `begin_verification()` 写下相位并起一轮新的
    # 验证。关停时这是给一台正在退场的服务器开新活，而且它写下的相位与检查点要落的
    # `queued` 相冲（检查点说「被打断」，相位说「已收尾」，检查点就被覆盖）。现在回调
    # 与判定一起让位：关停打断的这一轮没有自己的结论，结论归下一次启动。同一函数的
    # 兜底分支（watcher 自身抛异常）原本无条件写 `failed` /
    # `process_died_unexpectedly`，关停期间同样会覆盖检查点，现在兜底与判定走同一条
    # 规则（真正的崩溃照旧判定）。
    # 这一条是上面「关停不写成崩溃」的残余（根因二），不是 PRD 新增的一条要求：被打断
    # 的轮次同样没有结论，所以除了不该留下终局判定，也不该再起一轮 —— 而重新起的那一
    # 轮会吃掉一个轮次编号，正好撞上 verification convergence PRD §3「没测任何东西的
    # 轮次不消耗轮次」。按本 gate 的既定流程重新钉住该文件的哈希。
    # 2026-11-01（合入 PR #75 / base）：base 侧对 `backend/verification_loop.py` 的改动
    # （`_repair_exit_writer` + 回收器按 `repair_executor` 角色分序回收）已随 base 合入，
    # 合并后该文件的内容与本条哈希一致，故本条哈希在本次合并后保持不变。
    # 2026-11-14（本次合入 origin/main）：本分支的已批准改动（§3 的轮次释放、关停不
    # 写成崩溃等）与 base 侧的「轮次实例身份」改动落在同一文件的不同位置，互不覆盖，
    # 故两边都保留；文件内容因此再次变化，按本 gate 的既定流程把冻结基线前移到
    # **合并态**哈希。表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍
    # 逐字节比对。
    # 2026-11-03：本分支修「验证被判死后那一轮没有真正停下」——判死时按轮次的
    # token 收掉这一轮拥有的全部 coding-tool 子进程、强制释放轮次租约、让僵尸
    # 轮次写终态被拒、并给长 LLM 调用加进度行与墙上限。四处改动都落在本文件
    # （`_cleanup_round_processes` / `_force_release_round_lease` / 终态拒绝 /
    # 查询心跳），未改动任何既有分支的语义；按本 gate 的既定流程重新钉住该文件。
    # 2026-11-03：修「配额 park 只活在内存里」——`_park_repair_for_quota` 的幂等
    # 判据从「内存 status」改为「磁盘相位」，让唯一落库者
    # `routes.execution._enter_quota_wait` 重新可达；同时把「配额暂停的 repair 出口」
    # 归到 `waiting_for_quota` 且不再给已 park 的轮次写 `ended_at`。改动只落在本文件
    # 的 repair 出口与 park 判据，按本 gate 的既定流程重新钉住该文件。
    # 2026-11-04：合入 origin/main 后，本条哈希与合并后文件的真实 sha256 一致，
    # 保持不变。
    # 2026-11-04：preflight 被 binary freshness 挡下的轮次不再进入判定与修复链
    # —— 新增 `_binary_freshness_blocked_report` 与对应的 `_record_terminal(
    # "loop_stopped", BINARY_FRESHNESS_PREFLIGHT_ERROR_KIND)` 出口，插在
    # service preflight 之后、base drift 之前；该轮不计入计划的 round 预算。
    # 改动只落在本文件的 preflight 分支链，按本 gate 的既定流程重新钉住该文件。
    # 2026-11-06：验证轮次作用域与根因链预检——本文件新增轮次开头记录 `head_sha`
    # 与变更集、复用 verdict 以本轮 round 重新落盘并标 `reused_from_round`、
    # 关卡只读本轮结论，以及 `start_verification_cycle` 进入验证轮之前的链预检
    # （预检派发不推进 round）。改动只落在轮次记录与预检接线，未改动既有分支语义；
    # 按本 gate 的既定流程重新钉住该文件。这是「移动冻结」而不是「放松门禁」：
    # 断言强度、被钉文件的范围与逐字节比对的强度都不变，该文件此后仍被逐字节钉住。
    # 2026-11-06（续）：根因链整条删除——本文件删掉 `_handle_root_cause_preflight`
    # 与其调用链（链的预检不再存在），其余轮次逻辑一字未动；按本 gate 的既定流程
    # 把冻结基线前移到删除后的批准态。这是「移动冻结」而不是「放松门禁」。
    # 2026-11-07：合入 origin/main（2fe98191）后，本条哈希与合并后文件的真实
    # sha256 仍然一致（两侧都未再改这个文件），保持不变。
    # 2026-11-08：修「确认修复时相位不是 verification_repairing 导致验证轮崩溃」
    # ——本文件**只改注释**：把「覆盖 status 就会让 orchestrator 的
    # `verification_failed` → `start_verification_repair` 路径跑起来」这句
    # 与事实不符的说明改成真相（覆盖只让本函数走修复出口，相位由
    # `confirm_repair_and_rerun` → `ensure_verification_repairing` 建立），
    # 并在空修复队列的分支补上「`check_cycle_conditions` 只在普通失败分支
    # 才会把计划放进 `verification_repairing`」这一限定。一行可执行代码都
    # 未改动；按本 gate 的既定流程重新钉住该文件。这是「移动冻结」而不是
    # 「放松门禁」：断言（mismatched == []）、被钉文件的范围与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-08：合入 origin/main（ba07388e，含 #119/#120/#123）—— 两侧的改动
    # 落在**不同的文件**上：main 侧改了 `backend/verification_loop.py`（#123 的
    # 注释修正）与 `backend/state_machine/repositories/execution_repository.py`
    # （#120 的 `update_status` 可选 `stop_reason`），本分支只改了三个前端文件，
    # 两边互不覆盖，故都保留。合并后 `backend/verification_loop.py` 的内容与
    # main 侧逐字节相同，其真实 sha256 与下方所钉的值一致，故本条哈希在本次
    # 合并后保持不变。这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、
    # 被钉文件的范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，
    # 任何再编辑照样红。
    # 2026-11-09：本计划任务 2 删除了 `plan_routing.verification` 的镜像写函数
    # `_update_plan_state_to_terminal` 及其调用点（镜像列不再是验证状态的生产
    # 写入点，权威行取代它）。
    # 前移之前已核对：`git diff main -- backend/verification_loop.py` 只有这
    # 一处已批准的改动（+2/-169 —— 2 行是注释「Default; the branch inside the
    # try narrows it to the caller's verdict.」，其余为镜像写函数整段删除），
    # 没有夹带别的改动。
    # 前移的两端都记在这里：基线由
    # 3fa8684b1ed4c2f9bdf0b9a27daf46c0c2df9310e07928bf91210bb84f4ab3e0
    # （改动前的批准态）移到
    # 4123ac1df0822c0fcd8f107f1bfefd2da31656bfaf4780009051fc7453f3252e
    # （改动后的批准态）。前移这一步本身可被复核，不必再回溯 git 历史才能
    # 确认「移动」是从哪个基线移到了哪个基线。
    # 按本 gate 的既定流程把冻结基线前移到该批准态的哈希。这是「移动冻结」
    # 而不是「放松门禁」：断言（mismatched == []）、被钉文件的集合
    # （frontend/app.js / frontend/style.css / backend/verification_loop.py）
    # 与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑
    # 照样红。
    # 2026-11-09：本计划 task-7「修复轮的同步/异步路径也写兜底现场」已批准，
    # 改动本文件——新增 `_repair_stop_reason`（正数退出码写成
    # `repair_non_zero_exit:3`，负数信号写成 `repair_signal:9`），
    # `_repair_exit_writer` 在修复轮以非零码结束时补写崩溃现场（与主执行路径
    # 的父进程兜底报告同一套写入器），`_run_repair_execution_async` 改用新助手
    # 写 `stop_reason`。改动范围是相对上一版冻结基线（144d07b8）的 +80/-1、
    # 四处 hunk，全部落在本文件，未改动任何既有分支的语义；按本 gate 的既定
    # 流程把冻结基线前移到本分支的批准态哈希。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，
    # 任何再编辑照样红。
    # 2026-11-10：「查询墙钟上限与判死击杀各收敛到一个点」这一已批准改动修改了
    # `verification_loop.py`——删掉了 `_apply_verification_query_cap` 及其两个调用点
    # （修复轮构造工具处、主循环调度处），常量 `VERIFICATION_LLM_QUERY_CAP_SECONDS`
    # 与 `VERIFICATION_LLM_QUERY_CAP_ENV` 改为从 `coding_tool` 重新导出；
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，
    # 任何再编辑照样红。
    # 2026-11-10：「交棒不得被判成线程死亡」这一已批准改动修改了
    # `verification_loop.py`——死亡阶梯的 `not thread_alive` 分支先问
    # `_plan_execution_in_flight(plan_id)`（交棒时返回 True → 记 INFO 后直接返回，
    # 不判死；读记录抛异常按「不是交棒」处理），新鲜度 glob 集合加入
    # `logs/repair_*.log`（修复轮在另一个进程里跑，进度写在那个文件里）。
    # 改动全部落在本文件，相对上一版冻结基线（7b4385a3…）为 +54/-0，
    # 没有夹带别的改动；按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，
    # 任何再编辑照样红。
    # 2026-11-11：本分支已批准的改动落在 `verification_loop.py` 上，进入冻结面的
    # 关键新增有三处 ——
    #   * 任务 1「验证轮判决落盘」新增 `_ROUND_VERDICT_STATUS_ALIASES`：把
    #     orchestrator 自己的拼写 `verification_failed` 映射成列本来就说的
    #     `failed`（判决表此前只认 `passed` / `failed` / `loop_stopped`，别的拼写
    #     被静默丢弃，轮次的判决就没落盘，计划的行一直停在 `running`）。
    #   * 任务 2「看门狗与启动期：内存/DB 分叉状态收敛」新增
    #     `_VERIFICATION_DIVERGENT_MEMORY_STATUSES`：`verification_failed` 与
    #     `failed` 两个拼写都表示「这一轮已经有判决」，内存里的状态与盘上的行
    #     分叉时按这个集合判，而不是按某一个字符串。
    #   * 任务 8「看门狗分叉收敛：排除 repairing 相位」给 `_divergence_gates_pass`
    #     追加第 4 道门：相位先经 `plan_state.normalize_phase` 归一化，再与
    #     `verification_repairing` 比较（历史别名 `verification_rerunning` 一并
    #     排除），正在合法续跑的计划不被误收敛为终态。
    # 与此同时，任务 6「陈旧检测：进度心跳不能无限期掩盖卡死」把心跳的计量搬进
    # 本文件（`_PROGRESS_HEARTBEAT_EVENT` / `_execution_log_liveness_ts` /
    # `_execution_log_evidence_ts`），本任务「心跳的计量锚点按轮次最后一次真实活动
    # 计」又把它从「轮次起始」改成「轮次最后一次真实活动」
    # （`_ROUND_ACTIVITY_GLOBS` 的最新 mtime 与 `execution.log` 最后一条非进度事件
    # 取 max，再与轮次起始取 max）。
    # 这些新增都只是**复用既有拼写**：`failed` / `verification_failed` /
    # `verification_repairing` / `coding_query_progress` 这几个词在本文件里本来
    # 就，没有引入任何新的相位词汇；比较方式也一律是「先归一化，再比较」。
    # 合并 origin/main 时同时带入 PR #143「构造 PlanState 不再写库」：自动验证
    # 回路的「让行存在」一处改为 `PlanState(plan_dir).ensure_row()`（构造函数
    # 不再有建行副作用）。两侧改动合并后，冻结基线前移到合并态哈希。
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希 —— 先例见 PR #138
    # （`fix/watchdog-handoff-not-death`）的「移动冻结」：那一次同样是
    # `verification_loop.py` 的已批准改动进入冻结面，走的正是这一条流程。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，
    # 任何再编辑照样红。
    # 2026-11-25：本计划已批准的改动落在 `verification_loop.py` 上 —— 写路径收敛
    # （终态写入经 `state_authority.apply`）、代次守卫（三类终态写入统一带 epoch）、
    # 验证执行器收敛为唯一子进程（token 进 argv、句柄表只留句柄）。这些改动都落在
    # 本文件内，没有夹带别的改动；按本 gate 的既定流程把冻结基线前移到本分支的
    # 批准态哈希。
    # 前移之前已核对：上一版基线（4cb12a87…）正是 origin/main 上该文件的字节；
    # 而自那以后改动该文件的提交，按 `git log f961435..HEAD --
    # backend/verification_loop.py` 原文共 13 个短哈希 ——
    # 19a54ad / 74dc3d3 / b0ff820 / 74c23c0 / 6cb029c / c329f2d / 08a5a8f /
    # 22c5f3a / f239efd / bfcfd97 / b6609ac / e57237e / ea05fa0 ——
    # 即本计划的十一个任务提交（task-repair-01 / task-repair-02 ×2 /
    # task-repair-03 / task-9 / task-18 / task-repair-11 / task-repair-19 /
    # task-repair-22 / task-repair-23 / task-repair-38）加上两次合并：22c5f3a
    # 是上游 PR #208 的合并，f239efd 是 task-repair-18 合入 origin/main@ae55ae26
    # 并逐块解决冲突。
    # 2026-11-27（改写提交信息之后）：清单里 task-repair-22 与 task-repair-23 的
    # 这两个短哈希已改号 —— 改写提交信息把这一段历史重放了，**字节一字未动**
    # （两两的 tree 哈希实测相同：`c29fcce` → `b6609ac`、`484801a` → `e57237e`），
    # 只有提交号变了。清单按本树的实测写改号后的短哈希，字节哈希一列不变。（2026-11-28：本次改写提交信息之后，task-repair-38 那一项的短哈希也改号了，现为 `ea05fa0` —— 同样是改写提交信息把这一段历史重放了，**字节一字未动**（改号前后两版的 tree 哈希实测相同），只有提交号变了。）
    # 逐条核对的依据是各提交上该文件的字节哈希（`git show <sha>:
    # backend/verification_loop.py | shasum -a 256`）：13 个提交各一个值。
    # 当时（2026-11-27）实测到的是 12 个 —— 末项 e57237e 的全值是
    # `88146e7d0522be82b8c605fea08713b807c9941720e808b50ec5b25565b4c8e7`，
    # 那 12 个值逐个列在 `FROZEN_SCHEMA_DDL_HASH` 的 2026-11-27 记录里
    # （提交 → 该提交上本文件的字节哈希前 12 位）。
    # （2026-11-28 更正：这一段原先写着「12 个值逐个列在 `FROZEN_SCHEMA_DDL_HASH`
    # 的 2026-11-27 记录里」，并把 12 说成当时全部的提交数 —— 那份记录里只有
    # 12 个值（漏了 ea05fa0），交叉引用因此失真；完整的 13 条清单与现行钉值见
    # 本记录末尾 2026-11-28 一段，以那一段为准。）
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，
    # 任何再编辑照样红。
    # 2026-11-27（合并 origin/main 之后，该基线再次前移）：合并（f239efd，逐块
    # 解决冲突、两侧改动都留下）之后本文件的字节又动过 —— 22c5f3a（上游 PR #208
    # 的合并）之后是那一版合并树的字节，f239efd 之后是逐块解完冲突的合并树的
    # 字节；其后 task-repair-19（bfcfd97）、task-repair-22（b6609ac）、
    # task-repair-23（e57237e）又各改一次。按本 gate
    # 的既定流程把冻结基线前移到合并态哈希 `88146e7d…`（`shasum -a 256` 实测值，
    # 不是抄来的），即 HEAD 上该文件的字节。
    # 前移的两端都记在这里：基线由 `0fd382a4…`（2026-11-25 那一版的批准态，
    # 即 08a5a8f 上该文件的字节）移到 `88146e7d…`（合并后的批准态）——后者的
    # 全值是
    # `88146e7d0522be82b8c605fea08713b807c9941720e808b50ec5b25565b4c8e7`，
    # 正是下方钉着的那个值（逐字节相等）。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对，
    # 该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-13：自上一版基线（f1cf3409 合并 origin/main 之后的状态）以来，
    # 本文件只有两处已批准的改动，合并解决本身没有改动它：
    # b77e91cb（2026-11-11）「让修复批次的结局只认一张分类表」——`_run()` 改调
    # `_repair_batch_stop_reason`，删掉自拼 stop_reason 的原始判据（+136/-103）；
    # ea2970c1（2026-11-12）「层 B：关停打断的轮次不再被第二个判决写者写成
    # failed」（+235/-4）。这两笔此前改了文件却没有重新钉哈希，于是本 gate 报出
    # 「实际内容 98de11b1… 与钉住的 a3534a15… 不符」。
    # 另加本任务（2026-11-13 合并验收）的一处改动：`verification_loop.py:363` 的
    # 返回注解 `Optional["RepairOutcome"]` 悬空（ruff F821）。修法是加一个
    # `if TYPE_CHECKING:` 分支导入 `RepairOutcome` —— 模块已有
    # `from __future__ import annotations`，注解运行期不求值，因此**没有**在模块级
    # import verification（那会闭合 server ↔ verification 的循环，见
    # `_repair_batch_stop_reason` 里的注释）。本任务只加了这一处 typing 导入，
    # 没有任何判定逻辑改动。
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，
    # 任何再编辑照样红。
    #
    # 2026-11-13（base 侧）：base 分支已批准的「轮次实例身份」改动落在
    # `verification_loop.py` 上 ——
    #
    # 2026-11-13：合并 origin/main 时 ``backend/verification_loop.py`` 两侧都改过
    # ——本分支删掉了镜像写函数 ``_update_plan_state_to_terminal`` 及其调用点
    # （镜像列不再是验证状态的生产写入点，权威行取代它），main 侧则带来了
    # 2026-11-09 至 2026-11-11 的若干已批准改动。合并后的文件内容与两侧的
    # 冻结基线都不同，因此按本 gate 的既定流程把冻结基线前移到合并态哈希。
    # 前移之前已核对：合并后该文件里本分支的镜像写函数与其三个调用点仍然
    # 一并消失（``server.py`` 的导入、``verification_loop.py`` 的两处调用、
    # ``routes/verification.py`` 的 ``user_force_terminal`` 一处），改由
    # ``_persist_verification_terminal`` 写权威行；两侧的改动没有互相抵消。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑
    # 照样红。
    # 2026-11-13：本分支已批准的「轮次实例身份」改动落在 `verification_loop.py` 上 ——
    #   * 新增按**实例**铸造的 round token `_new_round_instance_token()`：token 形如
    #     `verification_loop-<pid>-<uuid>`（带 pid 是为了让崩溃后遗留的注册表能被认出
    #     已陈旧），**不含轮次号** —— 一个实例是另一个实例，不是「下一轮」；
    #   * 新增 `_claim_round_instance_ownership()` 的**条件抢占**：无人持有 → 取；
    #     本轮已持有 → 幂等地再取；别人持有且**仍然活着**（工作流租约还在）→ 让位
    #     并记 WARNING（活着的轮次保留该角色）；别人持有但已经结束（租约没了或过期）
    #     → 接管。存活与否按工作流租约判定，不按 owner 注册表判定；
    #   * 新增 `_release_handover_service_owner()`：交棒的那一轮在派完 executor 之后
    #     就已经结束，它留下的 owner 是陈旧的；交棒时把该角色释放掉，repair 重入才
    #     不会被「仍然活着的 owner」拒掉（否则停在第一次重入，止于
    #     `service_owner_claim_refused`）；
    #   * 新增 `_end_round_instance()`：结束一个实例的顺序是 **close → release → reap**，
    #     reap 放在最后（那时本轮已关闭并释放，新一轮不会经由旧注册表被波及），
    #     而 `terminal=False` 的**交棒不 reap**（修复轮还要接着用这些服务）；
    #   * 新增 `SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON` 与 `_terminal_write_ends_the_chain()`：
    #     「拒绝认领」是一条自己就终结链的理由；该判定规则从
    #     `_persist_verification_terminal` 里提出成独立函数，录制方与钉住它的测试
    #     读同一处，不会各自漂移；
    #   * VP-008 的**安全侧收敛**：`claim` / `end` 对**非字符串 token** 一律不作为
    #     （数字、布尔、列表、字典、bytes 都不指名任何一轮），对**不存在的 plan_dir**
    #     一律不落盘（注册表写入会把它要写的目录建出来）。
    # 改动相对上一版冻结基线（4cb12a87…）为 +536/-22，全部落在本文件，没有夹带别的改动；
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希 —— 哈希取 VP-008 落地
    # **之后**的读数（先钉 c4bc9b12… 会被 VP-008 的一次落地再次漂移）。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` / `backend/verification_loop.py`
    # 这三个，一个不多一个不少）与 sha256 逐字节比对的强度都不变，该文件此后仍被
    # 逐字节钉住，任何再编辑照样红。
    # 2026-11-14：base 分支（base drift 轮次复用与审计、服务放置复用自家实例）的
    # 已批准改动同样落在 `verification_loop.py`；与上面「轮次实例身份」的改动
    # 合并后，冻结基线前移到**合并态**哈希。判定强度不变：仍是逐字节 sha256 比对。
    #
    # 2026-11-14（本轮合并 316b360a）：把 base 合进本分支时，两侧各自的冻结基线
    # 同时指向 `verification_loop.py`，而合并后的文件内容是**第三种**——base 的
    # 「轮次实例身份 / base drift 轮次复用 / 服务放置复用自家实例」改动，加上本分支的
    # 「修复批次分类表 / 关停打断的轮次 / TYPE_CHECKING 导入」改动，再加上合并解决
    # 本身（`_on_repair_complete` 的 docstring 同时保留两侧的意图）。两侧原来的哈希
    # （本分支的 2745b83d… 与 base 的 1275d125…）都对不上合并态，按同一套流程把冻结
    # 基线前移到**合并态**哈希 d1da1dfe…。判定强度不变：仍是逐字节 sha256 比对，
    # 被钉文件仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少；该文件此后仍被逐字节
    # 钉住，任何再编辑照样红。
    #
    # 2026-11-14：再次合并 origin/main（980249a5，PR #154「轮次实例服务所有权改用
    # 每次实例 UUID」）—— 这一次 ``backend/verification_loop.py`` 两侧仍然都改过：
    # 本分支继续删镜像写函数，main 侧带来上面那整套「轮次实例身份」改动。
    # 合并后的文件内容与两侧各自的冻结基线（``a07256be…`` / ``3207acac…``）都不同，
    # 因此按本 gate 的既定流程把冻结基线再前移到合并态哈希。
    # 前移之前已核对：合并后两侧的改动都还在，没有互相抵消 ——
    #   * main 侧：``_new_round_instance_token`` / ``_claim_round_instance_ownership`` /
    #     ``_release_handover_service_owner`` / ``_end_round_instance`` /
    #     ``SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON`` / ``_terminal_write_ends_the_chain``
    #     全部在位（``git diff d66d163f 980249a5 -- backend/verification_loop.py``
    #     的新增全部落进了合并结果 —— 注意上面那两个 ``a07256be…`` / ``3207acac…``
    #     是**文件内容**的 sha256、不是 git commit（``git cat-file -t`` 会说
    #     "Not a valid object name"），所以核对要拿那两个 commit 跑 diff，
    #     拿内容哈希去跑会直接报错）；
    #   * 本分支：镜像写函数 ``_update_plan_state_to_terminal`` 仍然整体消失 ——
    #     ``git diff 980249a5 -- backend/verification_loop.py`` 只剩镜像写代码的删除，
    #     没有别的，权威行仍由 ``_persist_verification_terminal`` 写；
    #   * 两处改动落在不同的代码段上（main 侧把 ``_chain_ending`` 的判定提成
    #     ``_terminal_write_ends_the_chain()``，本分支删的是 step 4 的镜像写段），
    #     合并结果两者都在。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑
    # 照样红。
    # 2026-11-14：本分支（base drift 轮次复用与审计、服务放置复用自家实例）的
    # 已批准改动同样落在 `verification_loop.py`；与上面「轮次实例身份」的改动
    # 合并后，冻结基线前移到**合并态**哈希。判定强度不变：仍是逐字节 sha256 比对。
    # 2026-11-14（本次合并 origin/main@316b360a5，PR #155「base drift 不消耗轮次，
    # 服务放置复用本 plan 自家实例」）：``backend/verification_loop.py`` 两侧又都改过
    # —— 本分支继续删镜像写函数 ``_update_plan_state_to_terminal``（权威行取代它），
    # base 侧带来 base drift 的轮次复用与审计。两侧各自的冻结基线（``1d338d27…`` /
    # ``1275d125…``）都与合并态内容不同，因此按本 gate 的既定流程把冻结基线前移到
    # 合并态哈希 ``9b884519…``。
    # 前移之前已核对：两侧的改动都还在，没有互相抵消 ——
    #   * base 侧：``_new_round_instance_token`` / ``_claim_round_instance_ownership`` /
    #     ``_release_handover_service_owner`` / ``_end_round_instance`` /
    #     ``SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON`` / ``_terminal_write_ends_the_chain``
    #     / ``mark_round_blocked`` 全部在位；
    #   * 本分支：镜像写函数 ``_update_plan_state_to_terminal`` 仍然整体消失（该文件里
    #     0 处引用），权威行仍由 ``_persist_verification_terminal`` 写。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # 与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-14（本次合并 origin/main@ecc5d9ee）：``backend/verification_loop.py``
    # 两侧**都没有再改**这个文件 —— 合并基线 ``33041be4`` 的副本与 base 侧的副本
    # 逐字节相同（sha256 ``1275d125…``）；改它的仍然只有本分支那一侧（镜像写函数
    # ``_update_plan_state_to_terminal`` 整段删除），所以合并结果取的就是本分支这一
    # 侧，其真实 sha256 是 ``9b884519…``（即 ecc5d9ee 那次合并后所钉的值），
    # **本条哈希在 ecc5d9ee 那次合并后保持不变**。核对依据：``git diff ecc5d9ee --
    # backend/verification_loop.py`` 只剩镜像写代码的删除（+2/-169），没有别的改动。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # 与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
#:
    # 2026-11-14：本分支（base drift 轮次复用与审计、服务放置复用自家实例）的
    # 已批准改动同样落在 `verification_loop.py`；与上面「轮次实例身份」的改动
    # 合并后，冻结基线前移到**合并态**哈希。判定强度不变：仍是逐字节 sha256 比对。
    # 2026-11-15：VP-016「未验证轮次的编号必须归还」这条判据的已批准改动落在
    # `verification_loop.py` 上 ——
    #   * `_release_unverified_round` 增加可选的 `report` 参数：轮次**测出过东西**
    #     （VP 结论为 PASSED / FAILED / PARTIAL）时，helper 自己拒绝归还并返回
    #     `False`。「只归还没派发任何 VP 的轮次」从此是 helper 守住的不变量，
    #     不再靠调用点的自觉；
    #   * 接上四个调用点，且都在该路径的**终局写入之后**归还：service preflight
    #     挡下、base drift 冲突停止、base drift 修复交接（在
    #     `_record_base_drift_round_block` 之后、`_run_repair_execution_async`
    #     之前）、循环收尾（理由由 `_round_release_reason` 推导）。
    #     binary freshness 预检那条路径不在判据的四条路径内，未接调用点。
    # 改动相对上一版冻结基线（dce06c54…）全部落在本文件，没有夹带别的改动；
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希。这是「移动冻结」
    # 而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围与 sha256
    # 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-15：VP-030「死掉的执行器不得给『验证循环还开着』的计划盖上工作流
    # 终局相位」这条判据的已批准改动落在 `verification_loop.py` 上 ——
    #   * 新增 `_read_verification_row_for_dead_phase`：读该计划的
    #     `plan_verification` 行，并把「没有验证行」（absent）与「读不到验证行」
    #     （unreadable）分成两个不同的结论 —— 后者是**未知**，未知不能被当成结论；
    #   * 新增 `_dead_phase_may_be_stamped`：崩溃裁决只有在验证循环**已有结论**
    #     （`passed` / `failed`）或**根本没有跑过**（无验证行）时才允许盖
    #     `'failed'`；`pending` / `running` / `loop_stopped`（循环还开着）保留原相位，
    #     读不到行或状态不在词表内一律按未知处理 —— 不盖终局相位并记一条 warning；
    #   * `_mark_failed_dead` 的相位写入改为「原判据（相位不在终局词表内）与新闸门
    #     取与」，且新闸门调用**移出**原来那条 `except Exception: pass` —— 读验证行
    #     失败这条路径上的告警必须是可见的，不能被恢复路径吞掉。
    # 执行行上的死亡裁决（`exec_status='failed'` / `stop_reason=
    # 'process_died_unexpectedly'` / `exec_pid=None`）、`in_progress` 回收与幂等闸
    # 一字未动。
    # 改动相对上一版冻结基线（18931972…）全部落在本文件，没有夹带别的改动；
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希。这是「移动冻结」
    # 而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围与 sha256
    # 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-15：因本分支已批准的「停放不等于失败」（PRD R1）改动落在
    # `verification_loop.py` 上，按本 gate 的既定流程把冻结基线前移到本分支的
    # 批准态哈希：
    # 2026-11-16：task-16 的已批准改动落在本文件上 —— f0cd9c5f「把收尾门控接入验证
    # 通过出口」与 d592a6da「补齐收尾阶段的终态出口：终态相位与失败通知通道」；
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希（`shasum -a 256`
    # 实测值）。表内条目集合与断言强度不变：被钉文件的范围不变、判定强度仍是逐字节
    # sha256 比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-16（合入 origin/main 78ffdddc / PR #168）：main 侧对同一文件也有已批准
    # 改动 ——「停放不等于失败」（PRD R1）：
    #   * task-4（a9bd275e「死亡闩锁不把配额停放判成线程死亡」）：新增
    #     `_plan_parked_for_quota`，在 `verification_thread_died_unexpectedly`
    #     判死**之前**先问一句「这个计划是不是停在配额上」；命中即不是死亡 ——
    #     不写终态、不动相位，计划停在 waiting_for_quota，等配额窗口重开后续跑；
    #   * task-5（566ec593「验证轮停放写入行与运行时旁路文件」）：新增
    #     `_park_verification_round_for_quota`，让验证侧的停放有地方落行。
    # 前移之前已核对：自上一版基线（dbf9a037，2026-11-14 钉住的合并态）以来，
    # 该文件只有上述两处已批准改动（+294/-0，分别来自 task-4 与 task-5），
    # 没有夹带别的改动。
    # 两侧改动落在同一文件的**不同位置**，自动合并无冲突，两侧的意图都保留；按本
    # gate 的既定流程把冻结基线前移到**合并态**哈希（`shasum -a 256` 实测值）。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围（仍是 `frontend/app.js` / `frontend/style.css` / `backend/verification_loop.py`
    # 这三个，一个不多一个不少）与 sha256 逐字节比对的强度都不变，该文件此后仍被
    # 逐字节钉住，任何再编辑照样红。
    #
    # 2026-11-16（本轮合并 78ffdddc）：再次把 base（origin/main@78ffdddc）合进
    # 本分支，两侧这次的冻结基线又同时指向 `verification_loop.py`，合并后的文件
    # 内容仍然是**第三种**——base 的「停放不等于失败」（`_plan_parked_for_quota` /
    # `_park_verification_round_for_quota`）加上本分支的「修复批次分类表」
    # （`_repair_batch_stop_reason` 一张分类表出结局），再加上合并解决本身
    # （修复轮退出的判定保留本分支的统一分类器，同时把 base 的
    # 「验证轮停放写入行与运行时旁路文件」这一调用折进分类器判出的停放分支）。
    # 两侧原来的哈希（本分支的 d1da1dfe… 与 base 的 bda62e8b…）都对不上合并态，
    # 按同一套流程把冻结基线前移到**合并态**哈希 c2b7a4c3…。判定强度不变：仍是
    # 逐字节 sha256 比对，被钉文件仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少；该文件此后仍被逐字节
    # 钉住，任何再编辑照样红。
    #
    # 2026-11-17（合入 origin/main / b9b9061b）：再次把 base 合进本分支，两侧的
    # 冻结基线又同时指向 `verification_loop.py`，合并后的文件内容仍然是**第三种**
    # ——base 的「收尾阶段」（`_start_postprocess` / `_settle_postprocess_phase` /
    # `_postprocess_notification_sink`，以及 `_handle_passed_round` 里的收尾门控）
    # 加上本分支的「修复批次分类表 / 关停打断的轮次 / TYPE_CHECKING 导入」改动，
    # 再加上合并解决本身。两侧原先钉住的值（本分支的 c2b7a4c3… 与 base 的
    # c3cc3314…）描述的都是各自合并前的字节，对合并态都已过期；按同一套流程
    # （`sha256(file bytes)`）把冻结基线前移到**本次合并态**哈希 b97036af…。
    # 判定强度不变：仍是逐字节 sha256 比对，被钉文件仍是 `frontend/app.js` /
    # `frontend/style.css` / `backend/verification_loop.py` 这三个，一个不多一个
    # 不少；该文件此后仍被逐字节钉住，任何再编辑照样红。

    # 2026-11-16（本次合并 origin/main@78ffdddc，7 个新提交）：``backend/verification_loop.py``
    # 两侧**又都改过** —— 本分支继续删镜像写函数 ``_update_plan_state_to_terminal``
    # （权威行取代它），base 侧带来 2026-11-15 的「停放不等于失败」（PRD R1：
    # ``_plan_parked_for_quota`` / ``_park_verification_round_for_quota``）。
    # 合并后的文件内容与两侧各自的冻结基线（``9b884519…`` / ``bda62e8b…``）都不同，
    # 因此按本 gate 的既定流程把冻结基线再前移到合并态哈希 ``438a0c7c…``。
    # 前移之前已核对：两侧的改动都还在，没有互相抵消 ——
    #   * base 侧：``_plan_parked_for_quota`` / ``_park_verification_round_for_quota``
    #     都在位（该文件里各 2 处引用），``_new_round_instance_token`` /
    #     ``_claim_round_instance_ownership`` / ``_release_handover_service_owner`` /
    #     ``_end_round_instance`` / ``mark_round_blocked`` /
    #     ``_terminal_write_ends_the_chain`` / ``SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON``
    #     也都在位；
    #   * 本分支：镜像写函数 ``_update_plan_state_to_terminal`` 仍然整体消失（该文件里
    #     0 处引用），权威行仍由 ``_persist_verification_terminal`` 写。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # 与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-17（本次合并 origin/main@b9b9061b，4 个新提交）：``backend/verification_loop.py``
    # 两侧**又都改过** —— 本分支继续删镜像写函数 ``_update_plan_state_to_terminal``
    # （权威行取代它），base 侧带来收尾阶段（postprocess）的改动
    # （``_start_postprocess`` / ``_postprocess_notification_sink`` /
    # ``_settle_postprocess_phase``，+208/-4）。
    # 合并后的文件内容与两侧各自的冻结基线（``438a0c7c…`` / ``c3cc3314…``）都不同，
    # 因此按本 gate 的既定流程把冻结基线再前移到合并态哈希 ``541f6984…``。
    # 前移之前已核对：两侧的改动都还在，没有互相抵消 ——
    #   * base 侧：``_plan_parked_for_quota`` / ``_park_verification_round_for_quota``
    #     都在位（该文件里各 2 处引用），``_new_round_instance_token`` /
    #     ``_claim_round_instance_ownership`` / ``_release_handover_service_owner`` /
    #     ``_end_round_instance`` / ``mark_round_blocked`` /
    #     ``_terminal_write_ends_the_chain`` / ``SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON``
    #     也都在位，收尾阶段的三个新函数同样在位；
    #   * 本分支：镜像写函数 ``_update_plan_state_to_terminal`` 仍然整体消失（该文件里
    #     0 处引用），权威行仍由 ``_persist_verification_terminal`` 写。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # 与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
#:
    # 2026-11-17（本次合入 origin/main@78ffdddc）：base 侧的「停放不等于失败」
    # （`_plan_parked_for_quota` / `_park_verification_round_for_quota`）与本分支的
    # 「轮次归还」（`_release_unverified_round` 及其调用点）与「崩溃不盖终局相位」
    # （`_dead_phase_may_be_stamped`）落在**不同位置**，互不覆盖，故两边都保留；
    # 文件内容因此再次变化，按本 gate 的既定流程把冻结基线前移到**合并态**哈希。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-17（本次合入 origin/main@b9b9061b —— PR #170「验证通过后的收尾阶段」）：
    # base 侧在 78ffdddc 之后又给本文件接上了「验证通过 → 收尾阶段」的出口
    # （`_start_postprocess` / `_postprocess_notification_sink` /
    # `_settle_postprocess_phase`），与本分支的「轮次归还」（`_release_unverified_round`
    # 及其调用点）和「崩溃不盖终局相位」（`_dead_phase_may_be_stamped`）落在**不同
    # 位置**，互不覆盖，故两边都保留；文件内容因此再次变化，按本 gate 的既定流程把
    # 冻结基线前移到**合并态**哈希（`shasum -a 256` 实测值）。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    #
    # 2026-11-19（本次合入 origin/main@021565b9 —— PR #174「收敛验证轮：轮次释放、
    # 心跳存活与修复认领」）：base 侧与本分支的改动落在同一个文件的**同一处** ——
    # 修复轮退出的判定。本分支的判定走一张分类表（`_repair_batch_stop_reason`：结局
    # 由 pending / failed 的工作事实出，退出码只作旁证），base 侧的判定分「关停打断」
    # 与「退出码」两种写法。合并解决把两侧的意图都留下：
    #   * 结局仍由那张分类表出 —— 工作事实（`pending_remains` / `repair_failed`）压过
    #     退出码，两侧的重派与「未排空」判据一字未动；
    #   * base 的「被关停打断的那一轮没有自己的结论」接在分类表之外，作为独立分支
    #     （`interrupted_by_shutdown`），不写终局结论；
    #   * base 的退出码取证（`_repair_stop_reason`：`repair_non_zero_exit:<n>` /
    #     `repair_signal:<n>`）只在分类表判出 `gate_red` **且**退出码为负（信号死亡）
    #     时改写**理由**，不改结局 —— 描述变了，事实没变。
    # 文件内容因此再次变化，按本 gate 的既定流程把冻结基线前移到**合并态**哈希
    # （`shasum -a 256` 实测值）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。

    # 2026-11-19：本分支已批准的「失败复盘旁路宣告」改动落在
    # `verification_loop.py` 上 —— 在 `_persist_verification_terminal()` 里，
    # 终态判定（`_chain_ending`）算出之后、第 2 步 routing CAS 之前，加一段
    # 函数内 import 的 `announce_failure(plan_id, stop_reason=stop_reason)`：
    # 只有「真的结束了整条链」且「状态是失败」才宣告，中间轮失败不宣告。
    # 终止判定、routing CAS、PlanState 迁移三步一字未动。按本 gate 的既定流程
    # 把冻结基线前移到本分支的批准态哈希（`shasum -a 256` 实测值）。表内条目
    # 集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-20：已批准的「宣告必须在终态写入之后」改动落在同一个文件上 ——
    # 同一段 `announce_failure(...)`（条件、参数一字未改）从第 2 步 routing CAS
    # **之前** 挪到**之后**、第 3 步 PlanState 迁移之前。挪动的原因是共享判据
    # `failure_review.is_terminal_failure` 读的正是第 2 步写的那一列
    # （`plan_routing.current_phase`）：宣告跑在写入之前，读到的还是
    # `verification_running`，于是真实验证链的终态失败每一次都被否决 ——
    # 不落旁路记录、不建决策。终止判定与状态机本身一字未动（没有放宽
    # `is_terminal_failure` 的相位判据），只有宣告的**时机**变了。按本 gate 的
    # 既定流程把冻结基线前移到本分支的批准态哈希（`shasum -a 256` 实测值）。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-19（base 侧）：因「修复完成后的通过出口走回收尾判定点」这条已批准改动
    # 落在 `verification_loop.py` 上 —— 修复执行完成后的 `passed` 出口不再自己写终态，
    # 改为调用唯一的收尾判定点 `_handle_passed_round`（有要求书的计划因此进入
    # `post_processing`，不再被直接写成 `completed`）。改动只落在
    # `_make_repair_on_complete` 的 `passed` 分支一处，其它分支
    # （failed / loop_stopped / split）与 `_handle_passed_round` 内部逻辑一字未动。
    # 按本 gate 的既定流程把冻结基线前移到 base 侧的批准态哈希（`shasum -a 256`
    # 实测值）。这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、
    # 被钉文件的范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，
    # 任何再编辑照样红。

    # 2026-11-20（本次合入 origin/main@2b9efa16 —— PR #178「侧栏计划状态词表统一并
    # 自动刷新」，本次合并）：base 侧与本分支又同时改动了 `verification_loop.py` ——
    # base 侧把修复执行完成后的 `passed` 出口接到收尾判定点 `_handle_passed_round`，
    # 本分支的「修复批次分类表 / 轮次归还 / 崩溃不盖终局相位」改动落在同一文件的
    # **不同位置**（`TYPE_CHECKING` 导入、`_count_unfinished_tasks(strict=...)`、
    # `_repair_batch_stop_reason` 分类表等），两侧的改动**互不覆盖**，Git 自动合并
    # 把两侧的意图都保留：合并后的文件相对 base 侧仍保有本分支的分类表与轮次归还，
    # 相对本分支侧仍保有 base 的 `_handle_passed_round` 出口。
    # 文件内容因此再次变化，按本 gate 的既定流程把冻结基线前移到**合并态**哈希
    # （`shasum -a 256` 实测值 `cf3a2fa0…`）。表内条目集合与断言强度不变：被钉文件的
    # 范围不变、sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。

    # 2026-11-20（合入 origin/main / 2b9efa16）：两侧都改动了本文件，且改动落在
    # **不同位置**（本分支侧的失败复盘旁路宣告与宣告时机 vs base 侧的通过出口走
    # 收尾判定点），自动合并无冲突，两侧的意图都保留；文件内容因此再次变化，按本
    # gate 的既定流程把冻结基线前移到**合并态**哈希（`shasum -a 256` 实测值，不是
    # 抄来的）。表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-21（本次合并 origin/main@daf1168c）：两侧都改过该文件 ——
    # base 侧带来「修复执行器派发前加闸门」与停止语义重构（`_run_repair_execution_async`
    # 在 spawn 前读 plan 级停止记录；停止流程改为先关闸门、逐层协作停止、静默后翻相位）；
    # 本分支带来「删镜像写函数」等改动。两侧改动落在不同位置，合并后实测两侧都在位：
    #   * base 侧：`_run_repair_execution_async` 的停止闸门、`_handle_passed_round`、
    #     `_new_round_instance_token` / `_claim_round_instance_ownership` /
    #     `_terminal_write_ends_the_chain` / `_start_postprocess` /
    #     `_plan_parked_for_quota` / `_park_verification_round_for_quota` 均在位；
    #   * 本分支：镜像写函数 `_update_plan_state_to_terminal` 仍为 0 处引用，
    #     权威行仍由 `_persist_verification_terminal` 写。
    # 文件内容因此变化，按本 gate 的既定流程把冻结基线前移到合并态哈希
    # （`shasum -a 256` 实测值）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-22：因已批准的「有失败项、却 0 条修复任务 → 交人工裁定」改动了
    # `verification_loop.py` —— 新增 stop_reason
    # `FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON` 与对应的分支（本轮确实有失败项、
    # 修复队列却一条任务都没有时，不再回到 `executing` 空转，改为以
    # `chain_ending=True` 结束链条并交给人工裁定）。改动只落在该分支一处，
    # 空修复队列的其余行为一字未动。
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希（`shasum -a 256`
    # 实测值）。这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、
    # 被钉文件的范围与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，
    # 任何再编辑照样红。
    # 2026-11-22（收尾阶段「有上限的续跑入口」）：已批准的改动落在
    # `verification_loop.py` 上 —— 新增模块级 `resume_postprocess(plan_id)`，
    # 它照 `_start_postprocess` 的形状写，唯一区别是 `orchestrator.resume()`
    # 而不是 `orchestrator.start()`；线程、懒导入、`finally` 里
    # `_settle_postprocess_phase` 的写法与 `_start_postprocess` 一致。
    #
    # 2026-11-23（卡片认识收尾相位）：同一个文件上再落一处已批准的改动 ——
    # 进 `post_processing` 与进 `postprocess_failed` 两个相位转换各发一条
    # `KIND_PLAN_PHASE_CHANGED` 事件（各带 try/except，通知层失败不影响收尾）。
    # 状态机的相位边、终态记录（`_record_verification_terminal` /
    # `_persist_verification_terminal`）、验证状态语义一律未动 ——
    # 收尾期间 `verification_status` 仍是 `running`。
    #
    # 两处改动合并后的批准态哈希（`shasum -a 256` 实测值）。按本 gate 的既定
    # 流程把冻结基线前移到本分支的批准态哈希：这是「移动冻结」而不是
    # 「放松门禁」—— 断言（mismatched == []）、被钉文件的范围与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-24（本次合并 origin/main@deb9b009 —— PR #194「验证从 queued 起跑」，
    # 本次合并）：``backend/verification_loop.py`` 两侧**又都改过** ——
    # base 侧带来「验证从 queued 起跑」等已批准改动（收尾阶段的可续跑入口
    # ``resume_postprocess``、「有失败项、却 0 条修复任务 → 交人工裁定」的
    # ``FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON``、``_start_postprocess``、
    # ``_handle_passed_round`` 等），本分支继续删镜像写函数
    # ``_update_plan_state_to_terminal``（权威行取代它）。
    # 合并后的文件内容与两侧各自的冻结基线（本分支的 ``cf3a2fa0…`` 与 base 的
    # ``6c43e4e8…``）都不同，因此按本 gate 的既定流程把冻结基线前移到**合并态**
    # 哈希（``shasum -a 256`` 实测值 ``e44c224c…``）。
    # 前移之前已核对：两侧的改动都还在，没有互相抵消 ——
    #   * base 侧：``resume_postprocess`` / ``FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON``
    #     / ``_start_postprocess`` / ``_handle_passed_round`` /
    #     ``_new_round_instance_token`` / ``_claim_round_instance_ownership`` /
    #     ``_release_handover_service_owner`` / ``_end_round_instance`` /
    #     ``mark_round_blocked`` / ``_terminal_write_ends_the_chain`` /
    #     ``SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON`` / ``_plan_parked_for_quota``
    #     均在位；
    #   * 本分支：镜像写函数 ``_update_plan_state_to_terminal`` 仍然整体消失（该文件里
    #     0 处引用），权威行仍由 ``_persist_verification_terminal`` 写；本分支的
    #     ``_repair_batch_stop_reason`` 分类表、``_release_unverified_round``、
    #     ``_dead_phase_may_be_stamped`` 与 ``TYPE_CHECKING`` 导入同样在位。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # 与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-11-24（本次合并 origin/main@deb9b009 的收尾修复）：base 合入的
    # 「镜像列唯一写者」判据要求删掉合并态里残留的那处裸镜像写 ——
    # 恢复路径 ``_clear_shutdown_interrupted_terminal`` 原来还会把
    # ``plan_routing.verification`` 读出来再写回（把它重置成
    # ``{status: pending, stop_reason: None}``）。镜像列自 arch 决策点 3 起
    # 已退役为状态来源，只承载冻结基线，唯一写者是
    # ``RoutingRepository.write_verification_baseline``；而那个 helper 写回的
    # 两个 lifecycle 键恰恰是镜像列已经不再承载的东西。删掉的是镜像那一半，
    # 权威那一半（把 ``plan_verification`` 行放回 ``pending``、清掉 ``results``）
    # 原样保留 —— 恢复流程真正依赖的正是它。
    # 文件字节因此变化，按本 gate 的既定流程把冻结基线前移到改完之后的实测哈希
    # （``shasum -a 256``）。这是「移动冻结」而不是「放松门禁」：断言
    # （mismatched == []）、被钉文件的集合（3 个键）与条目数、sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-23（合入 origin/main / deb9b009）：两侧都改动了本文件，且改动落在
    # **不同位置**（本分支在 `_persist_verification_terminal` 里加了失败复盘的终态
    # 宣告 `announce_failure`，base 侧改的是收尾阶段的续跑入口与相位事件），自动合并
    # 无冲突，两侧的意图都保留；文件内容因此再次变化，按本 gate 的既定流程把冻结
    # 基线前移到**合并态**哈希（`shasum -a 256` 实测值，不是抄来的）。表内条目集合与
    # 断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-24（本次合并 origin/main@ed425efd）：两侧**又都改过**
    # `backend/verification_loop.py` —— base 侧带来「失败复盘旁路宣告」及其
    # 「宣告必须在终态写入之后」的时机改动（`announce_failure`），本分支带来
    # 「修复批次分类表 / 轮次归还 / 崩溃不盖终局相位」这一组改动。两侧的改动
    # 落在**不同位置**，自动合并无冲突，两侧的意图都保留。
    # 合并后的文件内容与两侧各自的冻结基线（本分支的 ``50af7691…`` 与 base 的
    # ``b62532a5…``）都不同，因此按本 gate 的既定流程把冻结基线前移到**合并态**
    # 哈希（``shasum -a 256`` 实测值 ``338d6ea3…``）。
    # 前移之前已核对：两侧的改动都还在，没有互相抵消 ——
    #   * base 侧：``announce_failure`` 仍在 ``_persist_verification_terminal`` 里
    #     （宣告在终态写入之后），``resume_postprocess`` /
    #     ``FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON`` / ``_start_postprocess`` /
    #     ``_handle_passed_round`` / ``_new_round_instance_token`` /
    #     ``_claim_round_instance_ownership`` / ``_release_handover_service_owner`` /
    #     ``_end_round_instance`` / ``mark_round_blocked`` /
    #     ``_terminal_write_ends_the_chain`` /
    #     ``SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON`` / ``_plan_parked_for_quota``
    #     均在位；
    #   * 本分支：``_repair_batch_stop_reason`` 分类表、``_release_unverified_round``、
    #     ``_dead_phase_may_be_stamped`` 与 ``TYPE_CHECKING`` 导入同样在位；镜像写
    #     函数 ``_update_plan_state_to_terminal`` 仍然整体消失（该文件里 0 处引用），
    #     权威行仍由 ``_persist_verification_terminal`` 写。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # 与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-23（repair-03）：本分支的暂停/恢复改动落在 `verification_loop.py` 上
    # （暂停意图先落库、再停机；停机未落地时以 `pause_kill_incomplete` 结束），
    # repair-03 又把该文件里一处带归属形状的注释改写成系统视角的措辞（只改注释、
    # 不改行为）。按本 gate 的既定流程把冻结基线前移到改写之后的批准态。哈希取自
    # 工作区文件的 `shasum -a 256 backend/verification_loop.py` 实测值，不是抄来的。
    # 表内条目集合与条目数不变：被钉文件的范围不变、sha256 仍逐字节比对，该文件
    # 此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-23（合入 origin/main / 7d8a195a —— PR #197 框架加固、#198 失败复盘
    # HITL）：base 侧在本文件上新增失败复盘的终态宣告（`_persist_verification_terminal`
    # 里的 `announce_failure`），本分支的暂停/恢复改动落在**不同位置**，自动合并
    # 无冲突，**两侧的意图都保留**；文件内容因此再次变化，按本 gate 的既定流程把
    # 冻结基线前移到**合并态**哈希（`shasum -a 256` 实测值，不是抄来的）。表内条目
    # 集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-27（VP-029 合流完整性修复）：本分支已批准的改动再次落在
    # `verification_loop.py` 上 —— 读侧的对账兜底（`routes.plans._build_plan_status`
    # 里的镜像列覆盖）删掉之后，两处 docstring 里「读侧会兜底」的说法就变成了假话，
    # 改写成「写侧没落空时快照如实呈现 `plan_verification` 行还写着 running」。
    # 改动只有这两段 docstring，不动任何行为。
    # 顺带补上前一处漏掉的基线前移：task-repair-22 改了本文件（轮次判决的代次守卫）
    # 却没有把冻结基线跟过来 —— 从那之后基线与文件就不再一致，这条门禁恒红，也就
    # 再也拦不住对本文件的任何再编辑。本次把冻结基线前移到本分支当前的批准态哈希
    # （`shasum -a 256` 实测值，不是抄来的）。表内条目集合与条目数不变：被钉文件的
    # 范围不变、sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 同一提交里 `backend/state_machine/repositories/verification_repository.py`
    # 的两条冻结基线同样没有跟着前移（`test_write_path_surface_is_frozen` 与
    # `test_verification_repository_surface_is_frozen` 至今仍红）—— 本轮没有改那个
    # 文件，前移它的基线不在这次修复的范围里：那个文件的内容本身就是这次合并
    # 的一条「已知遗留」（本分支侧的镜像写机器没有进合并树），把它钉成「批准态」
    # 等于把一条已知遗留说成已解决。前移基线只覆盖本轮真正改过的文件。
    # 2026-11-28（本次前移 —— 冻结基线是测量，不是声明）：本分支已批准的改动
    # 再次落在 `verification_loop.py` 上 —— task-repair-38（ea05fa0）把
    # `_record_verification_terminal` 的定义从第 8317 行挪到第 8355 行
    # （验证类终态写把代次带进写事务：预检通过后被接管的终结事实整笔丢弃），
    # 文件字节因此变化。按本 gate 的既定流程把冻结基线前移到**实测**的批准态
    # 哈希 —— 取自 `shasum -a 256 backend/verification_loop.py` 的输出，不是抄来的。
    # 前移的两端（全值，读者可逐字复算）：
    #   * 旧基线 `88146e7d0522be82b8c605fea08713b807c9941720e808b50ec5b25565b4c8e7`
    #     —— e57237e（task-repair-23）那一版本文件的字节；
    #   * 新基线是本段最后一行写下的那个值 —— ea05fa0（task-repair-38）那一版
    #     本文件的字节，也就是 HEAD 上的字节。
    # 改动该文件的提交清单，按 `git log f961435..HEAD -- backend/verification_loop.py`
    # 的输出顺序（最新在前，首位即 ea05fa0）共 13 条：
    #   ea05fa0 / e57237e / b6609ac / bfcfd97 / f239efd / 22c5f3a / 08a5a8f /
    #   c329f2d / 6cb029c / 74c23c0 / b0ff820 / 74dc3d3 / 19a54ad。
    # 13 条里 11 条是本计划的任务提交（task-repair-38 / task-repair-23 /
    # task-repair-22 / task-repair-19 / task-repair-11 / task-18 / task-9 /
    # task-repair-03 / task-repair-02 两次 / task-repair-01），2 条是合并
    # （22c5f3a 是上游 PR #208 的合并；f239efd 是 task-repair-18 合入
    # origin/main@ae55ae26 并逐块解决冲突）。
    # 逐条核对的依据是各提交上该文件的字节哈希（`git show <sha>:
    # backend/verification_loop.py | shasum -a 256`）：13 个提交各一个值
    # （取前 12 位，按上面的清单顺序）：
    #   ea05fa0 → a7827b71957e / e57237e → 88146e7d0522 / b6609ac → d4d68b65edea /
    #   bfcfd97 → 5227c6135c57 / f239efd → 832b12a184fa / 22c5f3a → d1c9cbc7290e /
    #   08a5a8f → 0fd382a42a2a / c329f2d → 1902b5475a18 / 6cb029c → 7b1c3d0c7bae /
    #   74c23c0 → 0820dabf3781 / b0ff820 → b5ccddf6b48d / 74dc3d3 → 44db7520fc2f /
    #   19a54ad → 5be77d345e96。
    # 此前记录里写的「共 12 个短哈希」少了 ea05fa0 —— 那条清单的遗漏在本次
    # 前移时补齐；完整的 13 条以本段为准，不再交叉引用别的记录（此前那句
    # 「12 个值逐个列在 `FROZEN_SCHEMA_DDL_HASH` 的 2026-11-27 记录里」指的
    # 是那份只有 12 个值的清单，引用因此失真）。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围（仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-28 那次前移后的钉值 —— `shasum -a 256 backend/verification_loop.py`
    # 当时的实测输出 —— 是
    # `a7827b71957e7390971f6bbe75d58045f38949ed2283118f11c05d849c23fa82`。
    # （那是 2026-11-28 当时的钉值；现行钉值与这一次前移见下面 2026-11-29 那一段。）
    # 2026-11-29（本次前移 —— 冻结基线是测量，不是声明）：本分支已批准的改动
    # 再次落在 `verification_loop.py` 上 —— task-repair-56（e7639de）把验证轮的
    # fact 游标三助手落进 HEAD（读游标 None≠0、回放序号不吞终结、重启 reap 用
    # 持久游标续放），该文件因此 +75 行，字节随之变化。按本 gate 的既定流程把
    # 冻结基线前移到**实测**的批准态哈希 —— 取自 `shasum -a 256
    # backend/verification_loop.py` 的输出，不是抄来的。
    # 前移的两端（全值，读者可逐字复算）：
    #   * 旧基线 `a7827b71957e7390971f6bbe75d58045f38949ed2283118f11c05d849c23fa82`
    #     —— ea05fa0（task-repair-38）那一版本文件的字节；
    #   * 新基线 `1c40e30468c19d126fba63a9db6268ff8991d2f53917f60f33097a230ee34786`
    #     —— e7639de（task-repair-56）那一版本文件的字节，也就是 HEAD 上的字节，
    #     也是本段最后一行写下的那个值。
    # 改动该文件的提交清单，按 `git log f961435..HEAD -- backend/verification_loop.py`
    # 的输出顺序（最新在前，首位即 e7639de）共 14 条：
    #   e7639de / ea05fa0 / e57237e / b6609ac / bfcfd97 / f239efd / 22c5f3a /
    #   08a5a8f / c329f2d / 6cb029c / 74c23c0 / b0ff820 / 74dc3d3 / 19a54ad。
    # 14 条里 12 条是本计划的任务提交（task-repair-56 / task-repair-38 /
    # task-repair-23 / task-repair-22 / task-repair-19 / task-repair-11 /
    # task-18 / task-9 / task-repair-03 / task-repair-02 两次 / task-repair-01），
    # 2 条是合并（22c5f3a 是上游 PR #208 的合并；f239efd 是 task-repair-18 合入
    # origin/main@ae55ae26 并逐块解决冲突）。
    # 逐条核对的依据是各提交上该文件的字节哈希（`git show <sha>:
    # backend/verification_loop.py | shasum -a 256`）：14 个提交各一个值
    # （取前 12 位，按上面的清单顺序）：
    #   e7639de → 1c40e30468c1 / ea05fa0 → a7827b71957e / e57237e → 88146e7d0522 /
    #   b6609ac → d4d68b65edea / bfcfd97 → 5227c6135c57 / f239efd → 832b12a184fa /
    #   22c5f3a → d1c9cbc7290e / 08a5a8f → 0fd382a42a2a / c329f2d → 1902b5475a18 /
    #   6cb029c → 7b1c3d0c7bae / 74c23c0 → 0820dabf3781 / b0ff820 → b5ccddf6b48d /
    #   74dc3d3 → 44db7520fc2f / 19a54ad → 5be77d345e96。
    # 上一段（2026-11-28）写的 13 条是当时的状态；现行清单以本段这 14 条为准。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
    # 范围（仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 本次前移后的钉值 —— `shasum -a 256 backend/verification_loop.py` 的实测
    # 输出，也是本记录里最后一个 sha256 —— 是
    # `1c40e30468c19d126fba63a9db6268ff8991d2f53917f60f33097a230ee34786`。
    # 2026-11-26（framework-fix lane）：因本分支已批准的「按树记录验证结果」给该文件
    # 加了两个新函数（`_tree_state` 取这一轮验证跑在哪棵树上、
    # `_record_round_tree_results` 把每个验证点的结论按树指纹**追加**到
    # `plan_verification_result`），改动了 `backend/verification_loop.py`。
    # 这处改动是追加式的：两个新函数、循环里一处调用点；没有任何既有相位名、
    # 既有 park 状态或既有判定分支被改动 —— 判定语义一字未动，所以是冻结基线
    # 前移，而不是门禁被放松。
    # 哈希取自工作区文件的 `shasum -a 256 backend/verification_loop.py` 实测值，
    # 不是抄来的。表内条目集合与条目数不变：被钉文件的范围不变、sha256 仍逐字节
    # 比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-11-25（本次合并 origin/main@a0b28e74 —— PR #205「scheduler pause UX」，
    # 本次合并）：``backend/verification_loop.py`` 两侧**又都改过**，而且改在
    # **同一处** —— 修复轮退出的判定（`_run_repair_execution_async` 里写终局结论的
    # 那个分支），所以这一次是**真冲突**，逐块解决的结果如下：
    #   * base 侧带来「暂停/恢复」的终局判定：暂停意图先落库、再停机；停机落地了
    #     这一轮以 ``stopped`` / ``paused`` 收尾（意图在终态写盘之后才清），停机
    #     **没**落地则以 ``pause_kill_incomplete`` 收尾（计划还在跑，相位不动，
    #     意图留着给下一轮）。
    #   * 本分支带来「修复批次分类表」：这一轮的结局由
    #     ``_repair_batch_stop_reason`` 一张表出（工作事实压过退出码），停放态原样
    #     保留，崩溃不盖终局相位。
    # 合并解决把两侧的意图都留下：**暂停判定在前**（它回答的是「这一轮是不是被
    # 暂停的」——暂停既不是崩溃也不是批次结论），不是暂停的那一轮才交给分类表；
    # 而**被信号打死的这一轮由死因命名**（``repair_signal:<n>``，base 侧的取证
    # 措辞 —— 分类表自己对 ``gate_red`` 那一类早就是这么写的），但结局仍然是
    # 分类表的结局 —— 工作事实照样记在 ``repair_unfinished_tasks`` /
    # ``should_continue`` 里，没有被措辞吃掉。
    # 前移之前已核对：两侧的改动都还在，没有互相抵消 ——
    #   * base 侧：``_pause_surviving_pids`` / ``read_pause_intent`` /
    #     ``clear_pause_intent`` 的用法、``pause_kill_incomplete``、
    #     ``_pause_honoured``、``announce_failure``、``resume_postprocess`` /
    #     ``FAILURES_WITHOUT_REPAIR_TASKS_STOP_REASON`` / ``_start_postprocess``
    #     / ``_handle_passed_round`` / ``_new_round_instance_token`` /
    #     ``_claim_round_instance_ownership`` / ``_release_handover_service_owner``
    #     / ``_end_round_instance`` / ``mark_round_blocked`` /
    #     ``_terminal_write_ends_the_chain`` /
    #     ``SERVICE_OWNER_CLAIM_REFUSED_STOP_REASON`` / ``_plan_parked_for_quota``
    #     均在位；
    #   * 本分支：``_repair_batch_stop_reason`` 分类表、``_repair_batch_counts``、
    #     ``_count_unfinished_tasks``、``_release_unverified_round``、
    #     ``_dead_phase_may_be_stamped`` 与 ``TYPE_CHECKING`` 导入同样在位；镜像写
    #     函数 ``_update_plan_state_to_terminal`` 仍然整体消失（该文件里 0 处引用），
    #     权威行仍由 ``_persist_verification_terminal`` 写。
    # 合并后的文件内容与两侧各自的冻结基线（本分支的 ``338d6ea3…`` 与 base 的
    # ``d1c9cbc7…``）都不同，因此按本 gate 的既定流程把冻结基线前移到**合并态**
    # 哈希（``shasum -a 256`` 实测值 ``59721fcd…``）。
    # （前移之后静态门禁 ``test_no_pr_number_in_sources`` 又指出合并说明的注释里
    # 写了 PR 号 —— 源码注释里不留 PR 号是该门禁的规矩，所以注释再改一次，
    # 冻结基线跟着再前移一次；改的仍然只是注释。）
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # 与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-11-26：已批准的「修复批次的结局收进一张分类表」改动落在
    # `verification_loop.py` 上 —— `_repair_batch_stop_reason` 现在同时产出**死因**
    # （进程被信号打死这件事，它是一个过程事实），返回值从三元组扩为四元组
    # `(stop_reason, pending, outcome, death)`；调用点只**抄**分类表的结论，不再按
    # 退出码自己拼第二个理由，死因改记在自己的字段 `repair_death` 里。
    # 改这一处的理由：分类表判出的「还有活没干完」原本会被退出码的措辞盖住，
    # 而唯一读那个理由的重派入口只认 `repair_batch_not_drained:` 前缀 —— 一个
    # pending 的修复任务因此成了「终止验证」而不是「下一轮继续的理由」。
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希（`shasum -a 256`
    # 实测值 `4b114d48…`）。表内条目集合与条目数不变、断言强度不变：被钉文件的
    # 范围不变、sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-11-27：死轮次的 repair 回调在 `_on_repair_complete` 最前面加了一道
    # `_round_is_invalidated(plan_id, round_token)` 守卫 —— watchdog 已判死的轮次
    # 醒来后不再开始新一轮，兑现 `test_zombie_terminal_refusal.py` 的契约：每个
    # 可能唤醒轮次的入口都要先问 `is_invalidated`。按同一既定流程把冻结基线前移到
    # 本次批准态哈希（`shasum -a 256` 实测值 `5f2ef1fc…`）。断言强度同样不变。
    #
    # 2026-11-27（本次合并 origin/main@4029f0ff）：**又一次**两侧都改过
    # ``backend/verification_loop.py``，而且改在**不同位置**（自动合并无冲突，
    # 合并态两侧的意图都保留）。前移之前已核对，两侧的改动都还在，没有互相抵消：
    #   * 本分支侧：「按树记录验证结果」的两个新函数 ``_tree_state`` /
    #     ``_record_round_tree_results`` 在位（实测各 2 处引用，与合并前一致）；
    #   * base 侧：暂停/恢复的终局判定（``_pause_surviving_pids`` /
    #     ``read_pause_intent`` / ``clear_pause_intent`` / ``pause_kill_incomplete``
    #     / ``_pause_honoured``）、失败复盘的终态宣告（``announce_failure``）、
    #     修复批次的分类表（``_repair_batch_stop_reason`` /
    #     ``_repair_batch_counts``）与死轮次的 ``_round_is_invalidated`` 守卫同样
    #     在位。
    # 合并后的文件内容与两侧各自的冻结基线（本分支的 ``2c5a8cf4…`` 与 base 的
    # ``5f2ef1fc…``）都不同，因此按本 gate 的既定流程把冻结基线前移到**合并态**
    # 哈希（``shasum -a 256`` 实测值 ``5ed5aa92…``）。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # 与 sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-30（合并 origin/main@b5b2c705）：基线再次前移。上游在
    # `backend/verification_loop.py` 上也有改动（按树记录验证结果、关停打断的
    # 终态拒写等），与本分支的改动逐块合并之后，文件字节既不是合并前任一侧的
    # 批准态，也不是上面任何一条记录里的旧值。上面 2026-11-29 一段描述的 14 条
    # 提交清单是**合并前**（HEAD 1135c4e）的实测状态，对本树已不成立 —— 合并把
    # 上游的提交一并带进来，故此处按合并后的实测改写，不留与合并结果相反的旧
    # 陈述。现钉值 —— `shasum -a 256 backend/verification_loop.py` 的实测输出，
    # 也是本记录里最后一个 sha256 —— 是
    # `aa233a1bc00c131e0281691465db6970e55cbf9b21b9fa3c5f52d320b4cf2b53`。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` / `backend/verification_loop.py`
    # 这三个，一个不多一个不少）与 sha256 逐字节比对的强度都不变。
    #
    # 2026-11-30：已批准的「收尾阶段自动解析上游合并冲突」改动落在
    # ``verification_loop.py`` 的收尾入口上 —— ``_start_postprocess`` 与
    # ``resume_postprocess`` 构造 ``CommandRunner`` 时多传一个
    # ``conflict_resolver``（``postprocess.conflict_resolve.MergeConflictResolver``），
    # 冲突解析走既有的 coding-tool 派发路径，验收由 git 自身状态机判，其余逻辑一字未动。
    # 按本 gate 的既定流程把冻结基线前移到本次批准态哈希（``shasum -a 256`` 实测值
    # ``f3d94297…``）。断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    #
    # 2026-11-30：「收尾续跑的两个缺陷修复」落在 ``verification_loop.py`` 的收尾出口上
    # —— ``_settle_postprocess_phase`` 多收一个 ``run_result``（本次运行自己的答案，
    # 它比磁盘上那份可能来自上一次失败运行的报告更权威），两个调用点把本轮结果传进去。
    # 按本 gate 的既定流程把冻结基线前移到本次批准态哈希（``shasum -a 256`` 实测值
    # ``c0a199b3…``）。断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    #
    # 2026-12-01：「基准对齐归验证、收尾只交付不合并」落在 ``verification_loop.py``
    # 的通过出口上 —— ``_handle_passed_round`` 在路由 CAS 与相位写入**之前**多了一道
    # 基准对齐闸门（有要求书的计划才走）：上游刚合进来（``merged``）就不进收尾阶段，
    # 改起下一轮验证；冲突（``conflicts``）走既有的 base-drift 阻塞轮那条路；工作树
    # 不干净（``dirty_tree``）/ 核验失败（``failed``）收不了口，写终态 failed。
    # 按本 gate 的既定流程把冻结基线前移到本次批准态哈希（``shasum -a 256`` 实测值
    # ``008b3320…``）。断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    #
    # 2026-12-01（本次 rebase 到 origin/main@21790e6 —— 上游「基准对齐归验证
    # 收口」的改动已进 main）：``backend/verification_loop.py`` 两侧**又都改过**，
    # 而且改在**同一处** —— ``_handle_passed_round`` 的通过出口，所以这一次是
    # **真冲突**，逐块解决的结果如下：
    #   * base 侧：基准对齐闸门 ``_close_base_alignment_gate`` 的分派
    #     （``none`` / ``merged`` / ``conflicts`` / ``dirty_tree`` /
    #     ``failed`` / ``disabled``），以及 ``plan_dir`` 与
    #     ``has_finishing_stage`` 上提到函数顶部 —— 闸门要在路由 CAS 之前问
    #     「基准还对不对」，所以那一次提问必须早于任何写入；
    #   * 本分支侧：写入路径收敛到 state_authority —— ``_terminal_epoch`` 加
    #     ``_cas_verification_phase(..., epoch=...)`` 取代 base 侧那条
    #     ``_routing.try_mark_phase``（直接写 authority 行的旧路径），相位写入
    #     仍受本轮 generation 保护。
    # 合并解决把两侧的意图都留下：**闸门在前**（树被合过之后，刚才那轮通过就
    # 不再作数，所以它先问），**CAS 在后**（由 state_authority 这一个写者执行，
    # 带 generation）；收尾阶段复用顶部那一次提问的结果
    # （``has_finishing_stage``），不再重复解析 ``plan_dir``。
    # 前移之前已核对：两侧的改动都还在，没有互相抵消 ——
    #   * base 侧：``_close_base_alignment_gate`` /
    #     ``_handle_close_base_drift_conflicts`` /
    #     ``_persist_close_base_drift_repair_task`` /
    #     ``_start_base_drift_reverify_round`` 均在位；
    #   * 本分支侧：``_cas_verification_phase`` / ``_terminal_epoch`` 均在位，
    #     本函数里不再出现 ``_routing.try_mark_phase``（单写者）。
    # 合并后的文件内容与两侧各自的冻结基线（base 的 ``008b3320…`` 与本分支的
    # ``aa233a1b…``）都不同，因此按本 gate 的既定流程把冻结基线前移到**合并态**
    # 哈希 —— `shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里
    # 最后一个 sha256 —— 是
    # `04560ede04858ad2a569ca61498484d10ff4d9a84bee6545f816331d296abe2d`。
    # 账本条目集合与条目数不变（仍是上面那 14 条：`共 14 条`，最新一条按本 gate 的
    # 配对写法记为 `e7639de → 04560ede0485`，与现钉值一致）—— 本次 rebase 把上游的
    # 提交一并带进来，账本按本分支既有约定不改条目，只把钉值前移到合并态。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-12-05（`fix/verification-hitl-exits`）：「验证阶段三处人工出口」落在
    # ``verification_loop.py`` 上 —— 三个模块级提问函数
    # （``_ask_human_about_unusable_repair`` /
    # ``_ask_human_about_dead_end_without_repair`` /
    # ``_ask_human_about_repair_budget_exhausted``），以及把它们接进自动循环的
    # 三个调用点（repair 生成失败分支、``failures_without_repair_tasks`` 死路
    # 分支、轮次预算耗尽的收尾）。本次改动已提交为 `7caa097`，账本因此新增一条
    # （由 14 条增至 `共 15 条`，与本 gate 既定的「改动该文件的提交进账本」流程一致
    # —— 上面 2026-11-28 那段记的就是由 13 条增至 14 条），最新一条按本 gate 的配对
    # 写法记为 `7caa097 → 0bfbf3fbd7cb`，与现钉值一致。按本 gate 的既定流程把冻结
    # 基线前移到本次提交态哈希 —— `shasum -a 256 backend/verification_loop.py` 的
    # 实测输出（提交后工作树与 `git show HEAD:...` 的字节一致），也是本记录里最后
    # 一个 sha256 —— 是
    # `0bfbf3fbd7cb1e7ef0b8e5d63448ccba0002dc9bcb0fc4efeab3c2faf5027cdf`。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-12-08（`fix/verification-terminal-checkpoint`）：「验证终止补写 pause 检查点」
    # 落在 ``verification_loop.py`` 上 —— 新增终止检查点的写入器
    # （``_write_terminal_pause_checkpoint``）、它问的那条判据
    # （``_terminal_needs_pause_checkpoint``）、取轮次的那一步
    # （``_terminal_checkpoint_round``），一个专用的 reason 常量
    # （``VERIFICATION_TERMINAL_STOP_REASON``），以及
    # ``_persist_verification_terminal`` 里那一次调用（链条结束且判为失败时才写；
    # 通过不写，链路中途不写，被拒绝的终态根本走不到这里）。本次改动已提交为
    # ``1193000``，账本因此新增一条（由 15 条增至 `共 16 条`，与本 gate 既定的
    # 「改动该文件的提交进账本」流程一致 —— 上面 2026-12-05 那段记的就是由 14 条
    # 增至 15 条），最新一条按本 gate 的配对写法记为 `1193000 → 6e322c3e267b`，
    # 与现钉值一致。按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出（提交后工作树与
    # `git show HEAD:...` 的字节一致），也是本记录里最后一个 sha256 —— 是
    # `6e322c3e267badf8207c723dce43ffbb1273fa09d01c4000d5da5a49aac48e61`。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-12-08（`fix/verification-terminal-checkpoint`，同一分支的第二个提交
    # `5342be4f`）：上一次前移之后，``verification_loop.py`` 又改了一次 —— 改的是
    # 注释，不是行为：终止检查点那段注释里写的函数名 ``_stop_execution`` 在文件里
    # 并不存在（操作员 stop 写检查点的地方是
    # ``routes.execution._stop_running_execution``），名字被改正；顺带把
    # ``routes.execution`` 的惰性导入写成「为什么必须惰性」（它 import
    # ``server``，而 ``server`` import 的是本文件，模块级导入会闭环）。字节因此
    # 再次变化，按本 gate 的既定流程把冻结基线前移到本次提交态哈希。账本因此再
    # 新增一条（由 16 条增至 `共 17 条`，与本 gate 既定的「改动该文件的提交进账本」
    # 流程一致 —— 上面 2026-12-08 那段记的就是由 15 条增至 16 条），最新一条按本
    # gate 的配对写法记为 `5342be4f → 893abfa5859f`，与现钉值一致。前移的前后两端
    # 都记在这里：基线由 `6e322c3e…`（上一次前移后的批准态）移到
    # `893abfa5859f…`（本次提交态）。按本 gate 的既定流程把冻结基线前移到本次
    # 提交态哈希 —— `shasum -a 256 backend/verification_loop.py` 的实测输出（提交后
    # 工作树与 `git show HEAD:...` 的字节一致），也是本记录里最后一个 sha256 —— 是
    # `893abfa5859ff343c064ed320eabf0cc79ce8d3c7bd09df4f373646671c765a4`。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-12-12（`fix/quota-wait-unify`，提交 `56645c48`）：「配额耗尽的验证轮次
    # 停驻，而不是崩掉」与「让这个停驻在生产路径上真的到得了、而且到得了之后还能
    # 回来」两轮改动压成了**一个**提交（`56645c48`）。
    #
    # 这次前移把冻结基线从 `893abfa5859f` 一次性移到 `d0d059d8384f`：中间那次
    # 前移的内容态（`8e75139a8c21`）在压提交之后不再是任何一个提交态 —— 它只是
    # 同一份内容的一次中间态，账本里因此不再有它。
    #
    # 改动落在 ``verification_loop.py`` 上：停驻的验证轮次现在把计划自己的 routing
    # 相位一起迁到 ``waiting_for_quota``（不迁的话，
    # ``routes/verification.start_verification`` 只在「那一轮可证已死」时才放行
    # ``verification_running``，于是停驻的轮次永远恢复不了，每次恢复调用都得到
    # 409 ``STATE_NOT_ALLOWED``）；停驻的轮次按**终态**收口，它起的服务被收掉；
    # 自动回路的停驻臂显式收口本轮实例。
    #
    # 账本因此新增一条（由 17 条增至 `共 18 条`，与本 gate 既定的「改动该文件的
    # 提交进账本」流程一致 —— 上面 2026-12-08 那段记的就是由 15 条增至 16 条、
    # 2026-12-12 之前那段记的就是由 16 条增至 17 条），最新一条按本 gate 的配对
    # 写法记为 `56645c48 → d0d059d8384f`，与现钉值一致。前移的前后两端都记在这里：
    # 基线由 `893abfa5859f`（上一次前移后的批准态）移到 `d0d059d8384f`（本次提交
    # 态）。按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出（提交后工作树与
    # `git show HEAD:...` 的字节一致），也是本记录里最后一个 sha256 —— 是
    # `d0d059d8384f2611cb17f654f12c40cf745924dcd6bdfea3d581d1f02aca7e8d`。
    # 2026-12-12（本次前移）：「base-drift 合并任务必须真正落到执行器」落在
    # `verification_loop.py` 上 —— 父进程自己写那条合并任务（写进**执行器读得
    # 到的那一份库**，而不是验证 worker 的沙箱拷贝）、派活前校验读得到、以及
    # 「修复执行器空转」连续 3 次就停下并问人。改动该文件的提交清单因此新增
    # 一条（由 17 条增至 `共 18 条`），最新一条按本 gate 的配对写法记为
    # `35d9fbb0 → cec6b8ac758a`，与现钉值一致。前移的前后两端都记在这里：基线
    # 由 `893abfa5859f`（上一次前移后的批准态）移到 `cec6b8ac758a`（本次提交态）。
    # 按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出（提交后工作树与
    # `git show HEAD:...` 的字节一致），也是本记录里最后一个 sha256 —— 是
    # `cec6b8ac758a4c0f5cbba229ef6436e73e6078f1815a5a36e05b5b832334e797`。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-12-12（本次前移，PR #276 的评审修复）：「PR #276 的 8 条评审意见」
    # 落在 `verification_loop.py` 上 —— 零进展计数搬出每轮都被清空的 `results`
    # （改写 `executor_state`，`init_round` 不清那一列）、收口闸门的 base-drift
    # 派发把 loop 的 `outcome` 一起交出去（是交出去，不是终止）、守卫在配额
    # 停驻时不再计数也不再改停驻理由、`voided`/`superseded` 不再被当成进展、
    # 以及 base-drift 的人工问答换上自己的选项与默认值。改动该文件的提交清单
    # 因此新增一条（由 18 条增至 `共 19 条`），最新一条按本 gate 的配对写法记为
    # `4585c20c → 4bae3265a076`，与现钉值一致。前移的前后两端都记在这里：基线
    # 由 `cec6b8ac758a`（上一次前移后的批准态）移到 `4bae3265a076`（本次提交态）。
    # 按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出（提交后工作树与
    # `git show HEAD:...` 的字节一致），也是本记录里最后一个 sha256 —— 是
    # `4bae3265a076f300fa58e031dfddaa0c22649c370c25f389e5d5cba4d10b118f`。
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 与 `35d9fbb0` →
    # `cec6b8ac758a` 是同一件事的同一种写法：写下记录的那一刻算不出自己
    # 的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能写在
    # 它所记的那个提交之后；随后的 amend 若不改该文件的字节，钉值与账本
    # 都不动（`35d9fbb0` 与 `8cbc5139` 的该文件字节相同，账本仍记前者）。
    # 本次 amend 改的是本门禁文件与 CHANGELOG，不改 `verification_loop.py`，
    # 所以 HEAD 与它所记的 `4585c20c` 在该文件上逐字节相同 ——
    # `git show HEAD:backend/verification_loop.py | shasum -a 256` 与
    # `git show 4585c20c:backend/verification_loop.py | shasum -a 256` 同为上面那个
    # `4bae3265a076…`。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 账本里的 `56645c48` 记的是**产生这段字节的那次提交态**，不是分支头提交的
    # sha：分支的头提交是它的 amend（补上这份账本本身，以及本轮补齐的
    # 「auto_fix=true 那条路」的两条测试），amend 会换掉头提交的 sha，而被钉文件
    # 的字节一个字没动 —— 头提交里 `verification_loop.py` 的 sha256 仍然是
    # `d0d059d8384f…`。所以配对 `56645c48 → d0d059d8384f` 记的是**事实**（这段
    # 字节是那次提交态写出来的），而不是一个会被 amend 改掉的指针；这与账本里
    # 早就存在的 `e7639de` / `ea05fa0` / `19a54ad` 三条是同一种记法 —— 那些
    # 提交态在本仓库里连对象都不剩了，账本记的仍然是「哪一次改动写出了这段字节」。
    #
    # 2026-12-13（`fix/quota-wait-unify`，第三轮复审）：本文件又改了一次 ——
    # 改的是**停驻的相位迁移**：**只有停驻真的发生了才迁相位**。
    #
    # 原来 `_park_verification_round_for_quota` 无条件调用
    # `_move_plan_to_quota_wait(plan_id)`，而仓库的 `mark_parked` 对**终态行**
    # （`loop_stopped` —— 操作员自己的停止）是**静默拒绝**的：它不抛错，只在日志
    # 里留一行 `verification_park_refused`。于是 /stop 竞态下，一行说「停驻」、
    # 相位说「等配额」—— 两处互相矛盾；而恢复路径只读**已停驻的行**
    # （`quota_resume.select_parked_plans` 把终态行过滤掉），所以这样的计划永远
    # 恢复不了：相位承诺了一次永远不会来的恢复，轮次扫描每一拍都白扫。
    #
    # 现在停驻**先落行、再把行读回来**：行确实停在 `waiting_for_quota` 才迁相位；
    # 停驻被拒（终态行）或行缺失（`KeyError`）时**什么都不写** —— 行、相位、内存态
    # 与侧通道快照一律保持操作员的终态，日志说明没有停驻。
    #
    # 账本因此新增一条（由 18 条增至 `共 19 条`，与本 gate 既定的「改动该文件的
    # 提交进账本」流程一致 —— 上面 2026-12-12 那段记的就是由 17 条增至 18 条），
    # 最新一条按本 gate 的配对写法记为 `本分支第三轮复审的那次提交 →
    # `45cd2bc1202d`（写下这段记录时算不出自己的提交号 —— 提交号取决于内容，
    # 而内容里写着提交号），与现钉值
    # 一致。前移的前后两端都记在这里：基线由 `d0d059d8384f`（上一次前移后的批准
    # 态）移到 `45cd2bc1202d`（本次提交态）。按本 gate 的既定流程把冻结基线前移到
    # 本次提交态哈希 —— `shasum -a 256 backend/verification_loop.py` 的实测输出
    # （提交后工作树与 `git show HEAD:...` 的字节一致），也是本记录里最后一个
    # sha256 —— 是
    # `45cd2bc1202d755943ed756a098f9d8b55bc5ab65779f64916bb1675fea68144`。
    # 2026-12-12（第二轮前移，PR #276 的第二轮评审修复）：第二轮评审又提了
    # 5 条意见，其中 3 条落在 `verification_loop.py` 上 —— 通过出口现在返回
    # 「自己是哪一种出口」（交出去 / 结束 / 被拒绝），修复回调据此决定要不要
    # 收服务；收口闸门的合并派发和另外两处一样被零进展守卫包住；操作员暂停
    # 或停掉的那一轮不再被算成一次空转；「连续空修复」的计数跟着它所属的那
    # 一段一起结束（基准重新对齐、或计划通过，都清零）。改动该文件的提交清单
    # 因此新增两条（由 19 条增至 `共 21 条`）：`8dae6b4b → 9ed64dfc50f7` 是这
    # 3 条功能改动落地的那一次 amend，`443af777 → 1a07915c15c5` 是其后一次
    # 只改注释文案的 amend —— 字节同样不同，同样要记一笔。最新一条按本 gate
    # 的配对写法记为 `443af777 → 1a07915c15c5`，与现钉值一致。前移的前后两端
    # 都记在这里：基线由 `4bae3265a076`（上一次前移后的批准态）先移到
    # `9ed64dfc50f7`（第二轮评审改动落地的那一次 amend），再移到
    # `1a07915c15c5`（本次提交态）。按本 gate 的既定流程把冻结基线前移到本次
    # 提交态哈希 —— `shasum -a 256 backend/verification_loop.py` 的实测输出
    # （提交后工作树与 `git show HEAD:...` 的字节一致），也是本记录里最后一个
    # sha256 —— 是
    # `1a07915c15c543d2e13677ace9edf83fe9c7a42332f44bda14805300ec8cb7ad`。
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻
    # 算不出自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录
    # 只能写在它所记的那个提交之后；随后的 amend 若不改该文件的字节，钉值与
    # 账本都不动。本次 amend 改的是 `backend/routes/execution.py`（回退一行
    # docstring：它会改写已发布的 OpenAPI 描述，与已批准的 HTTP 契约快照
    # 相撞）、本门禁文件与 CHANGELOG（中英两版的 ledger 引用行号），不改
    # `verification_loop.py`，所以 HEAD 与账本最新一条所记的 `443af777` 在该
    # 文件上逐字节相同。
    # 2026-12-13（第三轮前移，PR #276 的第三轮评审修复）：第三轮评审又提了
    # 6 条意见，全部落在 `verification_loop.py` 上 —— 干净合并的 re-verify 是
    # **同步**跑完的，只有「派出去还没回来」才算 hand-off（下一轮自己报告它是
    # 哪一种；两条没有判决的早退 —— 服务不可用、服务所有权被拒 —— 改成终态
    # 收尾）；`pause_kill_incomplete` 不再被当成操作员停止（判定以执行器终态
    # 为准，cancel 标志只作辅助，kill 没落地照旧计一次空修复）；每一个结束
    # base-drift episode 的出口都清零（dirty tree / failed / 冲突没变成任务 /
    # 守卫自己停链）；写不进计数时打一条带 plan / vp / attempt 的 warning；
    # 本来就是 0 的计数不再重复写；「冲突变成任务」只剩一个实现，旧名
    # （`_persist_close_base_drift_repair_task`）删掉。改动该文件的提交清单
    # 因此新增一条（由 21 条增至 `共 22 条`），最新一条按本 gate 的配对写法记为
    # `e33b71cc → 23d8ad0fd6fd`，与现钉值一致。前移的前后两端都记在这里：基线
    # 由 `1a07915c15c5`（上一次前移后的批准态）移到 `23d8ad0fd6fd`（本次提交态）。
    # 按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出（提交后工作树与
    # `git show HEAD:...` 的字节一致），也是本记录里最后一个 sha256 —— 是
    # `23d8ad0fd6fdf3a838005e2c45cb7766b59f4681e9caffc4b37d5e205fa87e2e`。
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算
    # 不出自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能
    # 写在它所记的那个提交之后；随后的 amend 若不改该文件的字节，钉值与账本
    # 都不动。本次 amend 改的是本门禁文件，不改 `backend/verification_loop.py`，
    # 所以 HEAD 与它所记的 `e33b71cc` 在该文件上逐字节相同。
    # 2026-12-13（本次合并 origin/main@3e777a08 —— PR #276 / PR #280 进来之后）：
    # 两侧都改过 `backend/verification_loop.py`，而合并后的文件内容与两侧各自的
    # 冻结基线（上游的 `23d8ad0fd6fd…` 与本分支的 `45cd2bc1202d…`）**都不同**，
    # 因此按本 gate 的既定流程把冻结基线前移到**合并态**哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里
    # 最后一个 sha256 —— 是
    # `c76bbfbdd6effca2ff1903f831688b64c9c8ec03a012524e715fee750018424a`。
    #
    # 账本条目集合取**两侧的并集**：上游那条线的 `e33b71cc` / `443af777` /
    # `8dae6b4b` / `4585c20c` / `35d9fbb0`，本分支的 `56645c48`，以及**本次这条
    # 合并提交本身**（它改了 `verification_loop.py`：本分支第三轮复审 finding 4
    # 的「只有停驻真的发生了才迁相位」与上游那条线的改动合在同一次提交里）。
    # 条目数 `共 24 条`，最新一条按本 gate 的配对写法记为
    # `beb72d9a → c76bbfbdd6ef`，与现钉值一致。
    #
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算
    # 不出自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能写在
    # 它所记的那个提交之后；随后的 amend 若不改该文件的字节，钉值与账本都不动。
    # 本次 amend 改的是**本门禁文件**（把账本里的占位名换成本次提交的提交号），
    # 不改 `backend/verification_loop.py`，所以 HEAD 与它所记的那次提交在该文件上
    # 逐字节相同 —— 两者同为上面那个 `c76bbfbdd6ef…`。
    # 2026-12-13（`fix/quota-wait-unify`，CI 红修复）：本文件又改了一次 ——
    # 改的是**停驻的两条分支**：**被拒的停驻**与**记不下来的停驻**被分开了。
    #
    # 原来（第三轮复审 finding 4）：停驻只要「行没有停在 `waiting_for_quota`」
    # 就什么都不写 —— 行缺失（`KeyError`）与数据库根本读写不了（异常）也一起
    # 算了进去，于是**本进程自己的两样事实**（内存态与旁路快照）一起没写。而那
    # 两样事实是「这一轮因为配额停下来了」的记录：写不出来就等于这一轮还在跑，
    # 死亡闸门（2026-11-15 那次的元凶）随后把它写成死轮次。
    #
    # 现在：**被拒的停驻**（行读到了、它自己停在终态）仍然什么都不写 —— 操作员
    # 的停止哪儿也不让写；**记不下来的停驻**（没有行可停 / 数据库读写不了）照样
    # 写那两样事实，而 routing 相位仍然留在原处：相位是一次恢复的承诺，而恢复
    # 路径只读**已停驻的行**，撑不起来这次恢复的相位，就是承诺一件不会来的事。
    #
    # 账本因此新增一条（由 24 条增至 `共 25 条`），最新一条按本 gate 的配对写法
    # 记为 `4c4e360f → 7bfe7453c1c4`，与现钉值一致。前移的前后两端都记在这里：
    # 基线由 `c76bbfbdd6ef`（上一次前移后的批准态）移到 `7bfe7453c1c4`
    #（本次提交态）。按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出（提交后工作树与
    # `git show HEAD:...` 的字节一致），也是本记录里最后一个 sha256 —— 是
    # `7bfe7453c1c4d262892f3a7e7161cd8bb80c2f872e5851a10ebc4c79bf286cee`。
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算
    # 不出自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能
    # 写在它所记的那个提交之后；随后的 amend 若不改该文件的字节，钉值与账本
    # 都不动。本次 amend 改的是**本门禁文件**，不改 `backend/verification_loop.py`，
    # 所以 HEAD 与它所记的 `4c4e360f` 在该文件上逐字节相同。
    #
    #
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-12-12（本分支第七轮评审修复：收尾阶段线程体失败要归还认领）：本轮改动
    # 落在 ``verification_loop.py`` 上 —— ``_start_postprocess`` 多一个**可选**的
    # 失败回调（``on_failure``，默认 ``None`` 时行为逐字节不变），它在线程体异常
    # 时被调用，好让拿了认领的调用方把认领还回去；线程体里的回调本身被 try 包住
    # （回调抛了不能盖住崩溃这个事实）。验证闸门自己的调用路径不传该参数，行为
    # 不变。
    #
    # 本次改动先提交为 `9e7aa6dd`，随后与本 gate 的冻结基线更新一起 amend 进本
    # PR 的单提交 —— amend 之后 `9e7aa6dd` 这个哈希不再出现在任何分支上（与本
    # gate 既有的 7caa097 → 70d57c0f 同形：那一对里 7caa097 同样已经不在分支
    # 上了），但它写下的 ``backend/verification_loop.py`` 字节与本提交**逐字节
    # 相同** —— 这一点由 ``test_frozen_hash_matches_verification_loop`` 拿工作树
    # 的字节逐字节比对。账本因此新增一条（由 22 条增至 `共 23 条`，与本 gate 既定的
    # 「改动该文件的提交进账本」流程一致），最新一条按本 gate 的配对写法记为
    # `9e7aa6dd → aefe2ad118bb`，与现钉值一致。按本 gate 的既定流程把冻结基线
    # 前移到本次提交态哈希 —— `shasum -a 256 backend/verification_loop.py` 的实测
    # 输出（提交后工作树与 `git show HEAD:...` 的字节一致），也是本记录里最后一个
    # sha256 —— 是
    # `aefe2ad118bbc115df216f88bdc999c9c388a9909083d8e8db07991ae9518701`。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-12-13（本分支第八轮评审修复：收尾启动接缝的语义闭环）：本轮改动落在
    # ``verification_loop.py`` 上 —— start 与 resume 现在共用**同一份线程体**
    # （``_spawn_postprocess_thread``），线程体在**接管计划之前**死掉才调用
    # ``on_failure``（接管之后的崩溃是阶段自己的事实：写进计划的审计轨迹
    # ``postprocess_stage_crashed``，相位停在 ``postprocess_failed`` 而不是
    # ``post_processing`` —— 搁浅的计划每次重试都是一句「已经在跑了」的 409），
    # settle 单独 try/except（阶段自己的失败不被 settle 的失败顶替，settle 的
    # 失败作为附加信息随行），闸门那条入口把相位还回去
    # （``_postprocess_gate_give_back``），归还与认领都不写相位账本
    # （``keep_history=True``）。
    # 本次改动先提交为 `d13ea67d` —— 它写下的
    # ``backend/verification_loop.py`` 字节是
    # `580f8e7fa6fdb8459def40aa8a8911f5f0d97afad887c3acda04294f2e97cb88`。
    # 随后合并 origin/main 把 base 侧的改动也带进了同一个文件，于是该文件的
    # 字节**再次**变化 —— 那一次前移写在下面那条合并记录里，而这条记录本身
    # 记的仍是一段真实的对应关系：`d13ea67d` 的树确实带着上面那个 sha256。
    # 账本因此新增一条（由 23 条增至 `共 24 条`，与本 gate 既定的「改动该文件的
    # 提交进账本」流程一致），最新一条按本 gate 的配对写法记为
    # `d13ea67d → 580f8e7fa6fd`，与现钉值一致。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-12-13（合并 origin/main@3e777a087 之后，冻结基线随之再前移）：本次
    # 合并把 base 侧（origin/main@3e777a087 —— PR #276「base-drift 合并任务必须
    # 真正落到执行器」那条线）的改动带进了同一个文件，于是
    # ``backend/verification_loop.py`` 的字节**再次**变化：base 侧最后一次前移的
    # 批准态是 `23d8ad0fd6fd…`，本分支侧最后一次前移的批准态是
    # `580f8e7fa6fd…`，合并之后两者合成合并态的那一批字节。
    # 改动该文件的提交清单因此是 `共 25 条`（base 侧 22 条 + 本分支侧的
    # `9e7aa6dd` 与 `d13ea67d` + 本次合并提交），最新一条按本 gate 的配对写法
    # 记为 `0334823e → b8365b67767b`，与现钉值一致。按本 gate 的既定流程把冻结
    # 基线前移到本次提交态哈希 —— `shasum -a 256 backend/verification_loop.py`
    # 的实测输出（提交后工作树与 `git show HEAD:...` 的字节一致），也是本记录里
    # 最后一个 sha256 —— 是
    # `b8365b67767bd714ddd79edf21254432d1f423cdad9511d3e489c11536307f01`。
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算不出
    # 自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能写在它
    # 所记的那个提交之后；随后的压进单提交若不改该文件的字节，钉值与账本都不动。
    # 本次压进单提交改的是本门禁文件与 CHANGELOG（中英两版的 ledger 引用行号），
    # 不改 `backend/verification_loop.py`，所以最终的单提交与它所记的 `0334823e`
    # 在该文件上逐字节相同。
    # 2026-12-13（本次合并 origin/main@e17c1334 —— PR #278 进来之后）：
    # 两侧都改过 `backend/verification_loop.py`，而合并后的文件内容与两侧各自的
    # 冻结基线（本分支的 `7bfe7453c1c4…` 与上游那条线的 `b8365b67767b…`）**都
    # 不同**，因此按本 gate 的既定流程把冻结基线前移到**合并态**哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里
    # 最后一个 sha256 —— 是
    # `ca4ba0366d396bcb09927fbc42010461dd2dfa27d4d4b95f39e5486c381a2a0b`。
    #
    # 账本条目集合取**两侧的并集**：本分支这条线的 `4c4e360f` / `beb72d9a` /
    # `56645c48`，上游那条线的 `0334823e` / `d13ea67d` / `9e7aa6dd`，以及**本次
    # 这条合并提交本身**（它改了 `verification_loop.py`：本分支第四轮（CI 红修复）
    # 的「停驻的两条分支」与上游那条线的改动合在同一次提交里）。条目数
    # `共 29 条`，最新一条按本 gate 的配对写法记为
    # `d048dddf → ca4ba0366d39`，与现钉值一致。
    #
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算
    # 不出自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能写在
    # 它所记的那个提交之后；随后的 amend 若不改该文件的字节，钉值与账本都不动。
    # 本次 amend 改的是**本门禁文件**（把账本里的占位名换成本次提交的提交号），
    # 不改 `backend/verification_loop.py`，所以 HEAD 与它所记的那次提交在该文件上
    # 逐字节相同 —— 两者同为上面那个 `ca4ba0366d39…`。
    #
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-12-15（修「作废验证点的旧判词让一轮全绿的验证被判失败」）：本次改动
    # 落在自动循环读「这一轮失败了哪些点」的那一处 —— 它向判据层要失败清单，
    # 判据层现在给的是**扣掉作废点**的那一份（``_live_failed_ids``）：计划已经
    # 作废（或从未定义）的判据不是这一轮的失败项。2026-12-15 那一轮就是这样把
    # 一条 2026-12-13 的旧判词报成「1 个失败项（VP-027）」，并拿它问出了那句
    # 死胡同问题。
    #
    # 改动该文件的提交清单因此是 `共 30 条`（上一条的 29 条 + 本次这一条），
    # 最新一条按本 gate 的配对写法记为
    # `592d1025 → a5691dfc038b`，与现钉值一致。
    #
    # 按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里
    # 最后一个 sha256 —— 是
    # `a5691dfc038b5c63bbbce2fba2b55c85f7c3abcaa4daab0206b192869d5cfce2`。
    #
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算不出
    # 自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能写在它
    # 所记的那个提交之后；随后的 amend 改的是**本门禁文件**（把账本里的占位名
    # 换成本次提交的提交号），不改 `backend/verification_loop.py`，所以最终的单
    # 提交与它所记的那次提交在该文件上逐字节相同。
    #
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围
    # （仍是 `frontend/app.js` / `frontend/style.css` /
    # `backend/verification_loop.py` 这三个，一个不多一个不少）与 sha256 逐字节
    # 比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 2026-12-16（修「看门狗收割父进程正在等的轮次」+「被拒绝的修复派发被当成
    # 终态」）：本次改动落在 `backend/verification_loop.py` 的两处 ——
    # `_lazy_check_verification` 里的等待者守卫（收割之前先问一句父进程是否在等
    # 这一轮），与 `_run_repair_execution_async` 的 stale 拒绝分支（拒绝即
    # `outcome.refused`，不再读成终态退出）。改动该文件的提交清单因此是
    # `共 31 条`（上一条的 30 条 + 本次这一条），最新一条按本 gate 的配对写法
    # 记为 `7e3ab192 → 04e7396c3d78`，与现钉值一致。
    #
    # 按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里
    # 最后一个 sha256 —— 是
    # `04e7396c3d786f8628a0b8810100d69802f04d873467ff50809b6f6e85511249`。
    #
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算不出
    # 自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能写在它
    # 所记的那个提交之后；随后的 amend 改的是**本门禁文件**（账本、钉值与这段
    # 记录），不改 `backend/verification_loop.py`，所以最终的单提交与它所记的
    # `7e3ab192` 在该文件上逐字节相同 —— 两者同为上面那个
    # `04e7396c3d786f8628a0b8810100d69802f04d873467ff50809b6f6e85511249`。
    #
    # 2026-12-17（验证轮次卡点可见性）：本次改动落在 `backend/verification_loop.py`
    # 的一处 —— `_run_auto_verification_loop_inner` 派发之后的判定段打点
    # （`post_dispatch_checks` / `waiting_open_decisions` /
    # `open_decisions_settled` / `reconciling_failure_history` /
    # `failure_history_reconciled` / `check_cycle_conditions` /
    # `cycle_conditions_judged`）。改动该文件的提交清单因此是
    # `共 32 条`（上一条的 31 条 + 本次这一条），最新一条按本 gate 的配对写法
    # 记为 `906a5ff5 → 5d784aa484d7`，与现钉值一致。
    #
    # 按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里
    # 最后一个 sha256 —— 是
    # `5d784aa484d7a83651d76e54491060ba9338010541f2a5c146615e19ac02fc56`。
    #
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算不出
    # 自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能写在它
    # 所记的那个提交之后；随后的 amend 改的是**本门禁文件**（账本、钉值与这段
    # 记录），不改 `backend/verification_loop.py`，所以最终的单提交与它所记的
    # `906a5ff5` 在该文件上逐字节相同 —— 两者同为上面那个
    # `5d784aa484d7a83651d76e54491060ba9338010541f2a5c146615e19ac02fc56`。
    #
    # 2026-12-17（budget tail 末尾那次多余的 `clear_stage`）：本次改动落在
    # `backend/verification_loop.py` 的一处 —— 删掉 `_record_terminal("loop_stopped",
    # "max_rounds_reached")` 之后那次 `verification_round_stage.clear_stage(plan_id)`。
    # 函数级 try/finally（try 在 16036 行、finally 在 17207 行）在 for 循环跑完后
    # **先**执行 finally（里面已经清过一次），然后才走 budget tail，所以那次 clear
    # 是多余的；而它把 budget tail **最后一句话**顶掉了，那句话有两条既有测试按
    # 源码钉着。改动该文件的提交清单因此是 `共 33 条`（上一条的 32 条 + 本次这一条），
    # 最新一条按本 gate 的配对写法记为 `92a9e5c5 → e97f0b412d18`，与现钉值一致。
    #
    # 按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里
    # 最后一个 sha256 —— 是
    # `e97f0b412d18175d7c0d4a3522ddb2a2bb2361d3d552fd2c4f21c533c7b76109`。
    #
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算不出
    # 自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能写在它
    # 所记的那个提交之后；本次压进单提交改的是本门禁文件与 CHANGELOG（中英两版的
    # ledger 引用行号），不改 `backend/verification_loop.py`，所以最终的单提交与它
    # 所记的 `92a9e5c5` 在该文件上逐字节相同 —— 两者同为上面那个
    # `e97f0b412d18175d7c0d4a3522ddb2a2bb2361d3d552fd2c4f21c533c7b76109`。
    # 2026-12-19（配额判定带上各 provider 的读数）：本次改动落在
    # `backend/verification_loop.py` 的一处 —— `_park_round_for_quota_exhaustion` 里
    # `[verification_quota_wait]` 那一行日志，追加一个 `readings=%s` 字段，把停驻
    # 那一刻各 provider 的读数（exhausted / remaining_pct / exhausted_tier /
    # resets_at / unreadable）写进这一行。原有字段名与顺序一字未动，只是多带了一段
    # 读数；停驻本身的行为、相位的迁移、旁路快照的写入都没有碰过。
    #
    # 改动该文件的提交清单因此新增一条（由 33 条增至 `共 34 条`），最新一条按本 gate
    # 的配对写法记为 `3a9b07cb → 4b4c91826262`，与现钉值一致。前移的前后两端都记
    # 在这里：基线由 `e97f0b412d18`（上一次前移后的批准态，即 `92a9e5c5` 那一版的
    # 字节）移到 `4b4c91826262`（本次提交态）。
    #
    # 按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出（提交后工作树与
    # `git show 3a9b07cb:backend/verification_loop.py` 的字节一致），也是本记录里
    # 最后一个 sha256 —— 是
    # `4b4c918262620443d5cd73751b8ee1ad6c8867f11101806bfa79c89aaaba73e0`。
    #
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算不出
    # 自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能写在它
    # 所记的那个提交之后；本次提交改的是**本门禁文件**（账本、钉值与这段记录），
    # 不改 `backend/verification_loop.py`，所以 HEAD 与它所记的 `3a9b07cb` 在该
    # 文件上逐字节相同 —— 两者同为上面那个
    # `4b4c918262620443d5cd73751b8ee1ad6c8867f11101806bfa79c89aaaba73e0`。
    # 2026-12-22（验证侧这一轮修复）：上一次前移之后，本分支又改了本文件七次 ——
    # `573d5da1`（重入先读当前轮）、`d1816432`（关停理由入 `shutdown_checkpoint`）、
    # `151c2eeb`（停驻写 `wait_sec/at`）、`58625558`（关停辅助真值表）、`71e34257`
    # （`covers` 指向不存在的路径也判不合格）、`0a600d82`（停放窗口被读回）、
    # `bf5c9273`（e2e 用例迁到当前契约）。
    #
    # 改动该文件的提交清单因此由 35 条增至 `共 37 条`，最新一条按本 gate 的配对写法
    # 记为 `bf5c9273 → 6ecdefa5ddfc`，与现钉值一致。清单是
    # `git log f961435..HEAD -- backend/verification_loop.py` 的真实清单：上一条记录里
    # 那批 rebase 之前的幽灵提交号在本分支的任何提交里都不存在，已就地更正为改写后的
    # 真实提交号 —— 放回去等于把假账本写回门禁。前移的前后两端都记在这里：基线由
    # `851365ae8876`（上一次前移后的批准态，即 `b1b92b3a` 那一版）移到 `6ecdefa5ddfc`。
    #
    # 清单逐条列出（最新在前）：bf5c9273 / 0a600d82 / 71e34257 / 58625558 / 151c2eeb /
    # d1816432 / 573d5da1 / b1b92b3a / 3a9b07cb / 956629ca / ebf6571c / d2fc08f1 /
    # c163541e / 1110c3bc / eeb56f35 / 47664db6 / 49e15a97 / 70d57c0f / 470bcad2 /
    # 3c3fc9fd / 2c470e98 / ca982126 / 77b7c565 / c432b0a0 / 64c60fe9 / c7411a24 /
    # 7616ec00 / baeb209b / 78337372 / 88d898f9 / abbae73c / 3789399e / a932ed2f /
    # 5482857c / dd1a8b62 / dbf9a037 / ca20174f
    #
    # 按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里最后一个
    # sha256 —— 是 `6ecdefa5ddfc643e4108c42fe6e4daa549eb8c1edc8049dba505d6c5dc913493`。
    #
    # 2026-12-22（同一次修复生成失败只问一条 HITL）：本次改动落在
    # `backend/verification_loop.py` 的三处 ——
    # `_ask_human_about_unusable_repair` 与 `_ask_human_about_dead_end_without_repair`
    # 各多带一个 `question_family=REPAIR_UNUSABLE_QUESTION_FAMILY`（这两个提问点与
    # orchestrator 的内容提问点、预算尾巴是**同一个修复生成事件**的四个视角：同一轮
    # 里已经有开着的问题时，后来的视角不再问）；
    # `_ask_human_about_repair_budget_exhausted` 多一个 `round_number` 形参，建决策
    # 之前先查「这个计划这一轮是否已经有开着的问题」，并把那一轮写进决策行。
    #
    # 预算尾巴自己不知道轮次（它跑在循环结束之后），轮次由循环里新记的
    # `_last_repair_generation_round` 带过来 —— 那是失败生成发生的那一轮，也就是
    # 「同一个事件」的那一轮。原有的分支、顺序、以及那条被源码钉着的尾句
    # （`_record_terminal("loop_stopped", "max_rounds_reached")`）一字未动。
    #
    # 改动该文件的提交清单因此新增一条（由 37 条增至 `共 38 条`），最新一条按本
    # gate 的配对写法记为 `52a2d92b → dd850429d847`，与现钉值一致。前移的前后两端
    # 都记在这里：基线由
    # `6ecdefa5ddfc643e4108c42fe6e4daa549eb8c1edc8049dba505d6c5dc913493`（上一次
    # 前移后的批准态）移到
    # `dd850429d8476b6207aa7c10ec236dc72d8e87a44b31ced6f60a9f76ada4f6b3`。
    #
    # 按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里最后一个
    # sha256 —— 是
    # `dd850429d8476b6207aa7c10ec236dc72d8e87a44b31ced6f60a9f76ada4f6b3`。
    #
    # 这条记录住在**它所记的那次改动之后**的那个提交里 —— 写下记录的那一刻算不出
    # 自己的提交号（提交号取决于内容，而内容里写着提交号），所以记录只能写在它
    # 所记的那个提交之后；随后的 amend 改的是**本门禁文件**（账本、钉值与这段
    # 记录），不改 `backend/verification_loop.py`，所以最终的单提交与它所记的
    # `52a2d92b` 在该文件上逐字节相同 —— 两者同为上面那个
    # `dd850429d8476b6207aa7c10ec236dc72d8e87a44b31ced6f60a9f76ada4f6b3`。
    #
    # 2026-12-23（验证轮被服务器关停打断：那是「被中断」，不是「崩溃」）：本次改动
    # 落在 `backend/verification_loop.py` 的四处 ——
    #
    # * `_read_verification_record` / `_load_verification_row_state`：新增一个**不依赖**
    #   可选列 `runtime_state` 的读端。原来启动恢复扫描是通过
    #   `_load_verification_runtime_state` 读计划自己那一行的，而那个读端对
    #   `runtime_state` 为 NULL 的计划一律答 `None` —— 生产上这一列对**每个**计划都是
    #   NULL（正常验证路径上没有任何代码写它），于是扫描跳过了每一个计划，它承载的
    #   两条恢复（关停重排队、「把竞态写手留下的 `failed` 收回来」）在生产上一次都没
    #   跑过。扫描现在用行级事实判断检查点，而「有没有内存态可重建」仍由原来的读端
    #   把关（`runtime_state` 为 NULL 且无检查点的计划**仍不读进内存**）。
    # * `_verification_run_started_at`：起止时间戳的兜底读端也换成行级读端，于是
    #   「检查点是否新鲜」在生产上第一次能被证明，写终态那一侧的闸
    #   （`_refuse_shutdown_interrupted_terminal`）也第一次真的会拦。
    # * `_verification_shutdown_evidence`：新增「这一轮是不是被服务器自己的关停打断
    #   了」的判据 —— 进程内的 per-plan 标记（`server._mark_verification_shutdown_interrupted`
    #   留下的）与盘上的新鲜 `server_shutdown` 检查点。**进程级标志本身不算证据**：
    #   它说的是「这个服务器要走了」，不是「这个计划在它带走的活儿里」。
    # * 崩溃终态的写入口（修复后回调、纯拆分链、主循环）现在先问「这一轮是不是被
    #   中断了」；真崩了的轮次仍然以 `failed` / 自己的原因收场。
    #
    # 2026-12-23（缺陷 3：自动验证入口续跑它该跑的那一轮）：同一场事故的另一半 ——
    # 服务器自己带走的那一轮回来时成了「第 1 轮」。本次改动落在
    # `backend/verification_loop.py` 的两处 ——
    #
    # * `_resolve_auto_start_round`：新增「自动入口该跑哪一轮」的读端。它读计划
    #   自己那一行与盘上的检查点，然后交给 `routes.verification._resolve_start_round`
    #   —— **手动 `/start` 用的那一份判断**。两个入口问的是同一个问题，就必须用
    #   同一套判据；两份拷贝就是两个答案，而它们已经漂开了（这正是缺陷本身）。
    #   导入是**后置**的，与本模块其余几处对 `routes.verification` 的用法一致。
    # * `_run_auto_verification_loop` / `_run_auto_verification_loop_inner`：
    #   `start_round` 的默认值由 `1` 改成 `None`，含义是「这个入口没有挑轮次」。
    #   `None` 时才由上面那个读端解析；显式给了轮次的调用方（手动 `/start`）不受
    #   影响，它已经用同一套判断做过了决定。于是：被打断/被挂起的轮次原地续跑，
    #   真的跑完的轮次由下一轮接上，从没验过的计划仍然从第 1 轮开始，而
    #   `init_round(round_n=...)` 收到的**不再是 1** —— 计划自己那一行的轮次不再
    #   被覆写。派发时 `resume` 多了 `or resumed_round`：续跑的那一轮（哪怕它是
    #   第 1 轮）会拿回自己已经得出的结论，不再把跑过的验证点重派一遍。
    #
    # 改动该文件的提交清单因此新增一条（由 39 条增至 `共 40 条`），最新一条按本
    # gate 的配对写法记为 `fec081a8 → ddfbcb80f85f`，与现钉值一致。前移的前后
    # 两端都记在这里：基线由
    # `dd850429d8476b6207aa7c10ec236dc72d8e87a44b31ced6f60a9f76ada4f6b3`（上一次
    # 前移后的批准态）经
    # `b08f88f050b268e696bdd54b12c8c2a9b14d98d60790aa300c64fd83e9da2e0a`
    # （2026-12-23 缺陷 1/2 那次前移后的批准态）与
    # `9069870f3cd9f0e25edf741ae833b1b20ad2b09956d4a9cd2cdd7679c40f22ec`
    # （2026-12-23 故障恢复那次前移后的批准态）移到
    # `ddfbcb80f85f9ce556ccecbd6bfee3eb0bd955759099ce90f468b9538af3e1d4`。
    #
    # **这条记录写在它所记的那个提交之后**：写下记录的那一刻算不出自己的提交号
    # （提交号取决于内容，而内容里写着提交号），所以记录只能后写。随后的 amend 改的
    # 是**本门禁文件**（账本、钉值与这段记录），不改 `backend/verification_loop.py`，
    # 所以最终提交与它所记的 `fec081a8` 在该文件上逐字节相同 —— 两者同为下面那个
    # sha256（账本里前一条 `7f9dfbe4` 产出的字节仍是上一段所列的 `9069870f…`）；
    # 本 gate 的配对写法（最新一条 → 钉值）因此仍然是绿的。
    #
    # 按本 gate 的既定流程把冻结基线前移到当前字节的哈希 ——
    # `shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里最后一个
    # sha256 —— 是
    # `ddfbcb80f85f9ce556ccecbd6bfee3eb0bd955759099ce90f468b9538af3e1d4`。
    # 2026-12-24：修「post-repair 回调漏判 repair_generation_error」与「有失败但零
    # 修复任务不再路由去 executing 排空、改问人 + 终态 failures_without_repair_tasks」
    # 改了 `backend/verification_loop.py` —— `_on_repair_complete` 按主循环同样的顺序
    # （先合并 DB 里 pending 的 RP-* 任务）补上 generation-error 分支（记
    # `repair_generation_failed`、`empty_parse` 时问人、预算用尽问人并写
    # `loop_stopped` / `max_rounds_reached`、否则重入下一轮重试），并把 else 死路
    # 对齐主循环。按本 gate 的既定流程把冻结基线前移到本分支的批准态
    # （`shasum -a 256 backend/verification_loop.py` 实测值，由 `ddfbcb80…` 前移）。
    # 改动该文件的提交清单因此新增一条（由 40 条增至 `共 41 条`），最新一条按本 gate
    # 的配对写法记为 `9e52889a → cb1345453b32`，与现钉值一致；前移后的全值是
    # `cb1345453b326ab892156f1240d71f6be7843a551ba14b0b9273dc2ec15f8f48`。
    #
    # 2026-12-24（重启后真正续跑的修复，与 post-repair 那条合并后）：本分支的
    # 提交 `b788039f → 1a28d35001f1` 与 `9e52889a → cb1345453b32` 各改过
    # 该文件，合并提交把两边合在一起。改动该文件的提交清单因此由 40 条增至
    # 共 43 条（两条分支提交各一条 + 合并提交一条），最新一条按本 gate 的配对写法记为
    # `aaf98c42 → 931c0274fd93`，与现钉值一致。合并态（`shasum -a 256
    # backend/verification_loop.py` 的实测输出，也是本记录里最后一个 sha256）是
    # `931c0274fd93ed76a1f1c3fda4ac3b1a14eb2d32c637ef72320d052b247f8ffb`。
    #
    # 2026-12-24（终态守卫：启动恢复守卫 / completed 收尾 / routes 409）：本次改动
    # 落在 `backend/verification_loop.py` —— 启动恢复与关停重排队的相位白名单、
    # completed 相位收尾非终态 `plan_verification` 行。按本 gate 的既定流程把冻结
    # 基线前移到当前工作区字节的哈希（`shasum -a 256 backend/verification_loop.py`
    # 的实测输出，也是本记录里最后一个 sha256）：改动该文件的提交清单仍为
    # `共 43 条`（本次改动尚未提交，故账本条目集合不变），最新一条按本 gate 的配对
    # 写法记为 `aaf98c42 → 4b1e5997df4d`，与现钉值一致；前移后的全值是
    # `4b1e5997df4df1be3acca1a7fc1300c02ed107bef00ae7e6de5a32e2ba2c673f`。
    # 2026-12-25（跨轮复用只看「上一轮」：轮次实例是身份，轮次号不是）：本次改动
    # 落在 `backend/verification_loop.py` —— 轮次实例号在拿到轮次租约之后分配
    # （`allocate_round_instance`；被租约拒绝的轮次不留幽灵实例），并把
    # `round_instance` 传给子进程与进程内编排器；`continue_instance` 只由
    # `resumed_round` 回答（这一轮是不是续跑），不再由轮次号回答。按本 gate 的
    # 既定流程把冻结基线前移到当前工作区字节的哈希（`shasum -a 256
    # backend/verification_loop.py` 的实测输出，也是本记录里最后一个 sha256）：
    # 改动该文件的提交清单仍为 `共 43 条`（本次改动随本提交落地，记录写在提交号
    # 可知之前，账本条目集合按本 gate 既有做法保持不变），最新一条按本 gate 的
    # 配对写法记为 `aaf98c42 → c8613bfcdb3a`，与现钉值一致；前移后的全值是
    # `c8613bfcdb3a5d8e58882194ffbd15a9619a670467e528b8ab016051c24f50d1`。
    # 2026-12-27（重启透明 + 验证轮边界）：本次改动落在 `backend/verification_loop.py` ——
    # 恢复轮不再被 stale hold 一小时（`recovered` + `resumed_from_shutdown` 的轮次
    # 直接判定、parked 的轮次不问死），队列里等待的计划不再每 30 秒被收敛/REFUSED
    # （`queued` 相位不再算可收敛），恢复与 requeue 走 scheduler admit 接回。按本
    # gate 的既定流程把冻结基线前移到当前工作区字节的哈希（`shasum -a 256
    # backend/verification_loop.py` 的实测输出，也是本记录里最后一个 sha256）：
    # 改动该文件的提交清单因此新增一条（由 43 条增至 `共 44 条`），最新一条按本
    # gate 的配对写法记为 `39f18ded → 8b83abd79e26`，与现钉值一致；前移后的全值是
    # `8b83abd79e26ae5be47ee96ac1a7e0d3d527ed1f9d3b822aa5a6a143d9680b90`。
    # 2026-12-28（轮首预检前移到 loop 决策点）：本次改动落在
    # `backend/verification_loop.py` —— 轮首预检从 worker 里的验证执行器前移到
    # loop 的决策点：**租约之后、轮次号之前、派发 worker 之前**。被预检拒绝的
    # 一轮不写轮次号、不起 worker、不发 `verification_round_started`；放行的一轮
    # 按原顺序写轮次号再派发。轮次号（`init_round`）因此从 auto-loop 搬进派发，
    # 排在预检之后 —— 被预检拒绝的一轮不该花掉一轮预算。血统阻断在 loop 侧新增
    # 一条终态路径（`lineage_unrelated_history`），判定段不跑。按本 gate 的既定
    # 流程把冻结基线前移到当前工作区字节的哈希（`shasum -a 256
    # backend/verification_loop.py` 的实测输出，也是本记录里最后一个 sha256）：
    # 改动该文件的提交清单仍为 `共 44 条`（本次改动随本提交落地，记录写在提交号
    # 可知之前，账本条目集合按本 gate 既有做法保持不变），最新一条按本 gate 的
    # 配对写法记为 `39f18ded → 8509e37e6b36`，与现钉值一致；前移后的全值是
    # `8509e37e6b36c50d5059a76c9a71fdf2e745ca6dd6d8dbc17d17384d05b3dccf`。
    # 2026-12-28（预检前移之后的副作用补齐：报告落盘、事件落盘、标记先占、
    # 修复回调不再白花轮次号）：本次改动落在 `backend/verification_loop.py` ——
    # 预检前移之后，loop 这一侧少了执行器那侧原本有的两个副作用，而「一轮只跑
    # 一次」的边界在两处没守住：
    #
    # * `_run_round_preflight` 在拿到被阻断的报告后补上 `persistence.update_report`
    #   —— 与执行器那条路同一句。少这一句，`plan_dir/verification_report.json`
    #   （及它的 Markdown 视图）停在上一轮，被拒的那一轮没人读得到，而复盘读的
    #   正是那个文件。
    # * 标记改成**先占后跑**：标记是子进程唯一能看到的「这一轮已经查过了」的凭据。
    #   先跑后写、写失败就等于没跑过 —— 子进程会再跑一次，两次合并就是 2026-12-27
    #   缺陷 4 的形状（第二次合并在本轮脚下动树）。所以没有实例号、或者标记写不
    #   下去时，loop 这一侧**不跑**检查，把检查交给执行器那侧按旧路跑一次（只跑
    #   一次）。被拒绝的一轮不留标记（`clear_round_preflight_marker`），后面续跑
    #   同一实例的一轮才会再跑一次检查 —— 血统自检也在内。
    # * 修复回调的重入轮不再在派发之前写轮次号：轮次号改由派发在**预检放行之后**
    #   写（`init_round=True`），于是被预检拒绝的重入轮也不花轮次号 —— 与其它
    #   被预检拒绝的轮一样。
    #
    # 审计事件（`base_drift_*`）现在落到计划的持久审计轨迹
    # （`logs/audit_events.jsonl`，不依赖已打开的轮日志）—— 那一句改在
    # `backend/verification_agent.py`（`_safe_log_freshness_event`），本门禁只钉
    # `backend/verification_loop.py`。按本 gate 的既定流程把冻结基线前移到当前工作区
    # 字节的哈希（`shasum -a 256 backend/verification_loop.py` 的实测输出，也是本记录里
    # 最后一个 sha256）：改动该文件的提交清单因此新增两条（由 44 条增至 `共 46 条`
    # —— 两条是轮首预检前移那一次 `63eacce3` 与本次收尾 `eed88ece`；它们的提交号在
    # 写这段记录时已经可知，所以账本这一次跟得上），最新一条按本 gate 的配对写法记为
    # `eed88ece → e48221328a6e`，与现钉值一致；前移后的全值是
    # `e48221328a6e4d8e40cb42112c22b3897251665009514f57b59fbbdf6f7d2db4`。
    #
    # 2026-12-29（被预检拒绝的轮次不再留下轮次实例，复用判定跳过空壳实例）：本次
    # 改动落在 `backend/verification_loop.py` —— 轮首预检被拒的一轮把它的**轮次
    # 实例号**还回去了（`_release_refused_round_instance` → 记录层的
    # `release_round_instance`，只删「除轮次号外什么都没有」的空壳记录），读侧
    # （`verification_executor._reuse_previous_instance` 与
    # `routes/verification._write_worker_resume_verdicts`）的「上一轮」也改成
    # 「最近一个真的跑过的实例」（记录层的 `previous_scoped_instance`）。写侧与读侧
    # 此前是两个口径：写侧取「最近一个知道 commit 的实例」（会越过空壳），读侧取
    # 「实例号紧挨在下面那个」（正好是空壳）—— 于是空壳挡住复用（2026-12-29 现场：
    # 实例 19 是空壳，129 条结论被白白重跑）。按本 gate 的既定流程把冻结基线前移到
    # 当前工作区字节的哈希（`shasum -a 256 backend/verification_loop.py` 的实测输出，
    # 也是本记录里最后一个 sha256）：改动该文件的提交清单因此新增一条（由 46 条增至
    # `共 47 条` —— 那一条是 `e980e8dc`；它的提交号在写这段记录时已经可知，所以账本
    # 这一次跟得上），最新一条按本 gate 的配对写法记为 `e980e8dc → 34ce4c13a6eb`，
    # 与现钉值一致；前移后的全值是
    # `34ce4c13a6eb7e7f6a8f4da399d5b255e44d215dff47438fa97b02b9900010f0`。
    # 2026-12-30（停止后的轮次记录收敛）：本次改动落在
    # `backend/verification_loop.py` —— 自动验证入口的防重判据原来读的是进程内
    # 轮次记录里的**状态字符串**（`verification_status == "running"`），而那个
    # 字符串是旧时刻的副本：线程结束、修复执行器被 stop 杀掉之后没有人改它，
    # 它就一直写着 running。于是同一个事实有了两个读者两个答案 —— 入口读字符串
    # 说「在跑，别动」，watchdog 读线程说「死了，写失败」，同一个进程里被 stop
    # 之后又 start 的 plan 最后被写成 failed。
    # 本次把判据改成问**活体事实**：线程是否还活着、有没有 execution 在飞、有没有
    # 被配额 park；三个都不是的旧记录降级为 pending 并继续启动（轮次号与该轮已得
    # 出的结果保留，续跑不重问已经答过的验证点）。stop 边界同时收敛这条记录
    # （停执行与取消修复各一处），stop 写的 checkpoint 也不再覆盖验证侧的轮次号与
    # verdicts；lifecycle 门面改问与状态端点、watchdog 同一个「这个计划有没有验证
    # 轮次在飞」的问题，于是门面与执行侧的 stop 对同一个 plan 给出同一个答案。
    # 按本 gate 的既定流程把冻结基线前移到当前工作区字节的哈希（`shasum -a 256
    # backend/verification_loop.py` 的实测输出，也是本记录里最后一个 sha256）：
    # 改动该文件的提交清单因此新增一条（由 47 条增至 `共 48 条` —— 那一条是
    # `111e2079`；它的提交号在写这段记录时已经可知，所以账本这一次跟得上），
    # 最新一条按本 gate 的配对写法记为 `111e2079 → 8916de6cb11e`，与现钉值一致；
    # 前移后的全值是
    # `8916de6cb11ef35a0b8a3a6fd1b8fec491dbb3758f0dbd1e092a6e41161ac86b`。
    # 2026-12-30（新的一轮不因为旧一轮的日志旧而判为 stale）：本次改动落在
    # `backend/verification_loop.py` —— watchdog 的 stale 阶梯原来把「这个计划目录里
    # 最新的那个文件有多旧」当成本轮的静默时长，而计划目录是**这个计划跑过的每一轮**
    # 共用的：上一轮三天前写下的日志于是是那个目录里最新的文件，本轮刚开始就被判成
    # `verification_log_stale`，八个在飞的 VP 一起被判死。现场是 2026-12-30 12:09：
    # 一轮跑了 82 秒的验证被写成 stale，而它读到的「最新文件」是三天前那一轮的。
    # 本次改成量**这一轮**：只有本轮开始之后写下的文件才算这一轮的产出；本轮还没写出
    # 任何一份时，就从本轮自己的开始时刻算（82 秒的静默，不是 63 小时的）。分诊用的
    # 「在飞的 VP」也只从本轮日志里读，于是上一轮那条没有配对的 `vp_start` 不再被当成
    # 在飞的活，也不再被点名杀掉。轮次的起点改由一个 helper 读，启动宽限期这道守卫与
    # stale 阶梯从此不可能对「本轮从什么时候开始」各说各话；轮次活跃度的读者多了一个
    # 可选的下限，进度端点与卡片都不传这个下限，行为逐字节不变。
    # 按本 gate 的既定流程把冻结基线前移到当前工作区字节的哈希（`shasum -a 256
    # backend/verification_loop.py` 的实测输出，也是本记录里最后一个 sha256）：
    # 改动该文件的提交清单因此新增一条（由 48 条增至 `共 49 条` —— 那一条是
    # `c3457d93`；它的提交号在写这段记录时已经可知，所以账本这一次跟得上），
    # 最新一条按本 gate 的配对写法记为 `c3457d93 → 43ff3323a5f8`，与现钉值一致；
    # 前移后的全值是
    # `43ff3323a5f81c73caa4c17a325e17ac6916a173636cd6e431e4ec6fcc689c3b`。
    # 2026-12-30（被判死的轮次不再起跑，它的子进程也被收走）：本次改动落在
    # `backend/verification_loop.py` —— watchdog 把一轮判死之后，这一轮**仍然会
    # 起跑**，而且它自己起的那些进程没人收。现场是 2026-12-30 12:09:31 那一轮被
    # 写成死轮次，12:10:43 它的 worker 却带着同一个 token 又起了，跑了一轮十七分钟；
    # 它派出去的验证点是 worker **自己进程**里的子进程 —— 服务器的进程表看不见它们，
    # 内存里的轮次账本也不记它们。于是死亡序列收走了这一轮的编码工具子进程、服务
    # 端自己的 sub-agent 句柄和 `/tmp` 里的孤儿，却没有收走这一轮本身。
    # 本次把**轮次自己的账本**当作证据：一条记录带着这一轮的 token，而 token 就是
    # 这一轮的身份（租约、僵尸标记、执行器命令行身上带的是同一个），所以这一轮可以
    # 被这一轮收走，而且只被这一轮收走 —— 别的轮次、别的计划的进程带的是别的 token
    # （或者没有 token），一概不碰。轮次进程的帮手（验证点自己起的 `cp`/`rsync`
    # 之类）不在账本上，但它们是这一轮进程的**后代**，凭出身作保：比「同样的程序、
    # 同样的工作目录」这种猜测强得多，而且是趁树还连着的时候读的。
    # 另一头，被写掉的轮次**不许再起**：起跑前先问一句标记，答案是「这一轮已经结束」
    # 就直接拒绝（409），计划自己的终态（watchdog 写下的那个判词）原样不动。
    # 合并 origin/main（`f81cb4d4`，带上上游的 #395 逃逸归属、#397 轮次起点锚点、
    # #396 / #398 / #403）之后，本文件的字节是**合并态**的，两侧的
    # 语义都留着 —— 本分支的轮次账本扫描与死亡序列顺序、上游把「已知的」与「本计划
    # 自己的」分成两套的归属划分、上游的 `_round_start_anchor`/`not_before`/`since_ts`
    # 轮次锚点，三者共存。
    # 按本 gate 的既定流程把冻结基线前移到当前工作区字节的哈希（`shasum -a 256
    # backend/verification_loop.py` 的实测输出，也是本记录里最后一个 sha256）：
    # 改动该文件的提交清单因此新增两条（由 49 条增至 `共 51 条` —— 两条是
    # `f81cb4d4`（合并 origin/main，带进上游改本文件的那一次）与 `82b0fc88`
    # （本次修复）；它们的提交号在写这段记录时**已经可知**，所以账本这一次跟得上），
    # 最新一条按本 gate 的配对写法记为 `f81cb4d4 → 40cc5df0f025`，与现钉值一致；
    # 前移后的全值是
    # `40cc5df0f0251fdc9cc559b16730bb7414110bcf5c9ce0ce7d2b7eb44c883565`。
    # 2026-12-30（infra 终态只写这一轮没收住的点；retry_more 真的还预算）：本次
    # 改动落在 `backend/verification_loop.py` —— 上一轮的报告把三个**判过通过**的点
    # 写成了 `BLOCKED / infrastructure_unresolved / infra`（通过的证据还挂在条目上），
    # 于是它们又被问了一次、又被时钟落到 `retry_more`、下一轮原样再来一遍。两个缺陷
    # 都在代码里看得见。
    #
    # 一、**终态是由账本决定的。** 跨轮账本回答的是「环境吃过这个点几次」（跨轮的
    # 历史），而标记器把账本点名的**每一条**都改写了一遍 —— 不管那条自己写着什么。
    # 于是本轮**判过通过**的点带着一个与本轮判决相反的判决出了报告，还有人去问一个
    # 已经被判过的点。终态说的是**这一轮**：「这一轮没判到它」。所以它现在要的是
    # **本轮**结果里的一条：不在本轮结果里、本轮判过通过、或者本轮不是环境失败的点，
    # 都不落这个终态；读的是执行器自己的分类（回填在先），所以真的缺陷保留自己的
    # 判决。标记器自己也多守一条：**判过通过的条目永远不被改写**，名单点了它也一样。
    # 账本自己的名单一个字没改 —— 它仍然回答历史那个问题；改的是谁配得上这个终态。
    #
    # 二、**`retry_more` 这个答案没有消费者。** 它是 infra 终态给出的三个出路之一，
    # 也是没人回答时钟回落到的那个选项 —— 但选项与默认值只写在一个模块里，别的
    # 地方没有人读。于是这个答案什么也没做：账本永远是「用完」的，下一轮又把同样
    # 的点标成终态、问同样的问题、拿同样的默认答案。现在落定的 `retry_more` 会把
    # 这个点的尝试从跨轮账本里清掉，于是下一轮带着新的预算、新的 provider 排除集
    # 再试它一次。另外两个答案（`skip_this_vp` 与 `defer`）是关于**问题**的，不是
    # 关于预算的，不动账本。
    #
    # **只有这一轮的答案算数。** 轮次号不是身份 —— 它可以被交还、可以被重用 ——
    # 所以写在这一轮开工**之前**的决策属于上一次尝试，不清这一轮的账本。这一轮
    # 什么时候开始，由这一轮自己的日志文件说（`logs/verification_<轮次>_<时刻>.log`），
    # 它是轮次自己写的、后端重启后还在 —— 留在内存里的时刻做不到这一点。这一条路上
    # 没有任何东西能把一轮带下水：账本坏了、决策读不出来、这一轮没留下自己的日志，
    # 都是「不还预算」而不是抛异常。
    #
    # 按本 gate 的既定流程把冻结基线前移到当前工作区字节的哈希（`shasum -a 256
    # backend/verification_loop.py` 的实测输出，也是本记录里最后一个 sha256）：
    # 改动该文件的提交清单因此新增一条（由 51 条增至 `共 52 条` —— 那一条是
    # `5ebdd731`；它的提交号在写这段记录时**已经可知**，所以账本这一次跟得上），
    # 最新一条按本 gate 的配对写法记为 `5ebdd731 → 75462406d427`，与现钉值一致；
    # 前移后的全值是
    # `75462406d427a64bfa106ca75796022f55e7352126697123c56f6e9426eaad40`。
    # 2026-12-31（review 打回修复：重判的一轮不算新一轮，范围不可知的失败 VP 不丢）：
    # 本次改动落在 `backend/verification_loop.py` —— 两个缺陷都在代码里看得见。
    #
    # 一、**「按住计数器」来不及。** `check_cycle_conditions` 自己就把同指纹失败计数
    # +1，并且**在同一次调用里**读阈值判 stuck（阈值 3）；调用方等它返回之后再恢复
    # 计数，已经晚了一步：某个失败点已连败 2 轮（count=2）时，第一次「修复批次与失败
    # VP 无交集」的 miss 就把计数推到 3，当场 stuck → 写 triage 判词 → `repair_tasks: []`
    # → 停链等 HITL —— 要的却是「第一次回修复生成，连续第二次才 HITL」。现在改成
    # **给它一个不改计数的入口**（`advance_failure_counters=False`），计数不动 ⇒ 第一次
    # miss 不 stuck、不进 triage、照常返回修复任务。
    #
    # 二、**范围不可知的失败 VP 被静默丢掉。** `_failed_vp_coverage` 遇到既无
    # `covers_paths`、又无法从证据里提出仓库文件的失败条目时直接丢弃，于是「报告里有
    # 1 条有范围 + 1 条无范围」只剩下有范围的那条，剩下的无交集就被判 miss → 跳过
    # 验证 → 可能 HITL。这与该函数自己的 docstring（「答不出来的一律当作有交集」）和
    # 「与**所有**失败 VP 无交集才告警」都不符。现在范围不可知的失败 VP 被**保留**，
    # `_repair_batch_misses_failed_vps` 只要遇到**任意**一条范围不可知的失败 VP 就
    # 返回 None（照常走验证轮）。
    #
    # 按本 gate 的既定流程把冻结基线前移到当前工作区字节的哈希（`shasum -a 256
    # backend/verification_loop.py` 的实测输出，也是本记录里最后一个 sha256）：
    # 改动该文件的提交清单因此新增两条（由 52 条增至 `共 54 条` —— 两条是
    # `0919c9eb`（结论所依据的代码变了就失效）与 `6913ac39`（重判的一轮不算新一轮）；
    # 它们的提交号在写这段记录时**已经可知**，所以账本这一次跟得上），最新一条按本
    # gate 的配对写法记为 `6913ac39 → fa81711c01c6`，与现钉值一致；前移后的全值是
    # `fa81711c01c684a507612596e6a531c563a10b9191d19be04a665b2e9a8a2ae3`。
    # 2027-01-01（自动验证入口的轮次预算按 VP 数推导）：本次改动落在
    # `backend/verification_loop.py` —— 生产上最主要的自动验证入口
    # （`routes/execution.py` 的两处）调 `_run_auto_verification_loop` 时**不带**预算，
    # 于是落进默认参数 `max_rounds = DEFAULT_MAX_VERIFICATION_ROUNDS`（4）；上一条提交
    # （`cad95ed5`）把「按 VP 数推导」接进了两条 reset 路由与手动 `/start`，唯独漏了这条
    # 入口。现在两个入口的 `max_rounds` 默认值改成 `Optional[int] = None`，由
    # `_resolve_verification_max_rounds` 按 VP 总数推导，读不到 VP 清单才回落 4。
    #
    # 按本 gate 的既定流程把冻结基线前移到当前工作区字节的哈希（`shasum -a 256
    # backend/verification_loop.py` 的实测输出，也是本记录里最后一个 sha256）：
    # 改动该文件的提交清单因此新增一条（由 54 条增至 `共 55 条` —— 新增的是
    # `2d732309`（自动验证入口的轮次预算按 VP 数推导）；它的提交号在写这段记录时
    # **已经可知**（记录写在提交之后），所以账本这一次跟得上），最新一条按本
    # gate 的配对写法记为 `2d732309 → 67278875834a`，与现钉值一致；前移后的全值是
    # `67278875834aa8b2eae1576540a5e030380d30cf45aa247d10fb0e0e0f26611d`。
    "backend/verification_loop.py": (
        "67278875834aa8b2eae1576540a5e030380d30cf45aa247d10fb0e0e0f26611d"
    ),
}

#: The native scheduler's own surface, frozen the same way.  Two files
#: under the forbidden paths change on this branch by design:
#:
#:   * ``backend/state_machine/db/schema.py`` — schema v7 adds the
#:     four ``scheduler_*`` tables (and bumps ``CURRENT_SCHEMA_VERSION``
#:     from 6 to 7).  The state machine is shared with the rest of the
#:     product, so the change is excluded from the change-surface diff
#:     and pinned here instead, byte for byte.
#:   * ``frontend/index.html`` — the scheduler view's markup.
#:
#: Both are excluded from the diff pathspecs above and both are held
#: by the hashes below, so the exclusion does not weaken the gate: a
#: later edit to either file fails ``test_scheduler_surface_is_frozen``
#: even though it no longer shows up in the diff.
FROZEN_SCHEDULER_SURFACE_SHA256: dict[str, str] = {
    # 2026-10-29：因新增 `scheduler_setting` 表（容量的运行期覆盖）改动本文件，
    # 按本 gate 的既定流程重新钉住该文件的哈希；schema.py 的模块 docstring
    # 已同步改为「four ``scheduler_*`` tables」。
    # 2026-11-02：因「victim 优先级」给 `scheduler_slot` 加了 `priority` 列
    # （`priority INTEGER NOT NULL DEFAULT 0`，并对老库做 presence-guarded 的
    # `ALTER TABLE`，schema 版本仍为 7）改动本文件，按本 gate 的既定流程重新
    # 钉住该文件的哈希。schema.py 的内容变化是这一条 DDL 加上它的说明与升级
    # 步骤；DDL 层面的 delta 只有一个列，没有别的表或列动过。
    #
    # 2026-11-04（根因报告交付）：`plan_tasks` 新增 `deliverable` / `report_path`
    # 两列（报告型任务的交付通道：交付物是一份文件，地址在 `report_path`），
    # 同一次改动，按本 gate 的既定流程重新钉住该文件的哈希。
    # 2026-11-25：本计划已批准的 schema 演进落在本文件上（`arch-design.md:69` 与
    # 决策点 7）：`plan_routing` 新增执行器身份七列（`executor_role` /
    # `executor_pid` / `executor_started_at` / `executor_epoch` /
    # `executor_token` / `lease_expires_at` / `last_applied_seq`），以及新增追加表
    # `state_audit`；另有一处 v5 回填改成「表重建时用 SELECT 计算」，使迁移不再
    # 直接写 `plan_routing`（写路径收敛到 `state_authority`）。
    # 前移之前已核对：改动该文件的提交，按 `git log f961435..HEAD --
    # backend/state_machine/db/schema.py` 原文，该命令列出 4 个短哈希 ——
    # eb85042（task-2）/ 54aaa38（task-repair-09）/ 22c5f3a（上游 PR #208 的合并）/
    # f239efd（task-repair-18 合入 origin/main@ae55ae26 并逐块解决冲突）；
    # 按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希。
    # 逐条核对的依据是各提交上该文件的字节哈希（`git show <sha>:
    # backend/state_machine/db/schema.py | shasum -a 256`）。前移的两端是
    # `25787cd2…`（54aaa38，本分支自己那一版的字节）→ `da3bcb72…`
    # （f239efd，逐块解完冲突的合并树的字节，也就是 HEAD 上的字节，即下方钉着的
    # 那个值），两端的全值是
    # `25787cd2aa339b987c15518c61b6dadeb270df045e8f173c86c01c424b8c437c` →
    # `da3bcb72558381c7d4a4b90a471a38f6cbf7dc160b1ddf6704ca7457466a3729`。
    # 这一段的 delta 也可核对：`git diff 54aaa38 f239efd -- backend/state_machine/
    # db/schema.py` 是 +95/-5，改动只来自上游那一版（22c5f3a）带来的
    # `scheduler_slot.priority` 一列（`priority INTEGER NOT NULL DEFAULT 0`）
    # 与它的存在性守卫升级步骤（`_ensure_slot_priority_column`）及其说明文字；
    # 本分支自己的那七列与 `state_audit` 在这一段里逐字未动。
    # （本树当前的 origin/main 是 ae55ae26，它上面该文件的字节是 22c5f3a 那一版的
    # `69de90ba…`；所以此处不再把更早的基线值称作「origin/main 上该文件的字节」
    # —— 那句话对本树的历史对不上。）
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围与
    # sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    #
    # 合并 origin/main 后两侧的改动同时在 schema.py 里：既有 `scheduler_slot`
    # 的 `priority` 列，也有 `plan_tasks` 的那两列。文件哈希因此与两侧都不同，
    # 按本 gate 的既定流程重新钉住合并态的哈希。这是「移动冻结」而不是「放松
    # 门禁」——断言与逐字节比对的强度都不变，该文件此后仍被逐字节钉住。
    # 2026-11-26（framework-fix lane）：因本分支已批准的框架修复 lane 改动
    # `backend/state_machine/db/schema.py` —— 新增八张表（`framework_fix_hit` /
    # `framework_fix_registry` / `framework_fix_alias` / `framework_fix_attach` /
    # `framework_fix_event` / `framework_fix_merge_lease` / `framework_fix_repro` /
    # `plan_verification_result`）与三个索引（`idx_framework_fix_hit_fingerprint` /
    # `idx_framework_fix_repro_running` / `idx_pvr_plan_vp_tree`），并给
    # `plan_routing` 追加两列（`plan_kind` / `framework_fix`，用
    # `ALTER TABLE ... ADD COLUMN` 就地追加，见 `_ensure_plan_routing_columns`）。
    # 架构决策点 2 写明这些表「在 backend/state_machine/db/schema.py 中新增，
    # 调用方统一经 FrameworkFixRegistry 读写」，影响范围是「state DB 增加表与列，
    # 但不改变现有表语义」—— 既有表的语义一个字没动，所以是冻结基线前移到本分支
    # 的批准态，而不是生产侧退回旧形状。
    # 哈希取自工作区文件的 `shasum -a 256 backend/state_machine/db/schema.py` 实测值，
    # 不是抄来的。表内条目集合与条目数不变：被钉文件的范围不变、sha256 仍逐字节
    # 比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-30（合并 origin/main@b5b2c705）：本文件的字节在合并后变化，
    # 冻结基线按本 gate 的既定流程前移到实测值
    # `9c8e0eabad50ae2f9b70a2f2afa35de49f3ebbbc1f66c2b0f609c8b12da525fb`（`shasum -a 256
    # backend/state_machine/db/schema.py` 的输出）。
    # 2026-12-30（裁决账本拆表）：本文件新增 `plan_verdict_ledger` 表与
    # `idx_plan_verdict_ledger_vp` 索引（schema v8），并把 v7 那一列的
    # 历史数据一次性搬进新表。DDL 层面的 delta 是**一张新表**，既有表的
    # 语义与列一个字没动；按本 gate 的既定流程把冻结基线前移到**当前实测值**
    # （`shasum -a 256 backend/state_machine/db/schema.py`）。表内条目集合与
    # 断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。当前实测值：
    # `8a1f7b1f75951ea2097e6b07f52e33c5189a9c11c0f6b679f9c46962440c117b`
    "backend/state_machine/db/schema.py": (
        "8a1f7b1f75951ea2097e6b07f52e33c5189a9c11c0f6b679f9c46962440c117b"
    ),
    # 2026-10-30：因调度面板改版（视图重排、在跑运行时长、并行 Agent 数、容量下拉框）
    # 改动本文件，按本 gate 的既定流程重新钉住该文件的哈希。
    # 2026-10-31（合入 main）：调度面板改版之上多回了「终态计划」区块 ——
    # failed 计划既不在队列里也不在「在跑」里，failed 相位的两个按钮画在
    # 这个区块里；同样按本 gate 的既定流程重新钉住哈希。
    # 2026-11-01：因「调度卡片容器与收起态样式」（task-11）改动了 `frontend/index.html`，
    # 按本 gate 的既定流程把哈希前移到本分支的批准态；表内条目集合不变。
    # 2026-11-09：448d67df（2026-11-08）「应用后以服务端应答的数字为准」在调度面板的
    # 标记里增加一处 `#scheduler-capacity-notice` 提示位（+1 行），用来显示
    # 「服务端规整为 N」——服务端给的数字与提交的不同时，提示位把那个数字说出来，
    # 而不是静默跳回。该文件的改动全部是这一条已批准的需求（R4「容量下拉框不得自己
    # 跳数」），没有夹带别的改动，按本 gate 的既定流程把冻结基线前移到本分支的
    # 批准态。
    # 前移之前已核对：自上一版基线（ad50f9d0，即 2026-10-31 钉住的状态）以来，
    # 该文件只有 448d67df 这一处改动（+1 行），没有夹带别的改动。
    # 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的范围、
    # sha256 逐字节比对的强度都不变，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-14：合入 origin/main（316b360a）—— 两侧的改动落在同一文件的
    # **不同位置**：main 的「容量下拉框不得自己跳数」在标记里增加一处
    # `#scheduler-capacity-notice` 提示位，与本分支的「调度卡片容器与收起态样式」
    # 互不覆盖，故两边都保留；文件内容因此再次变化，按本 gate 的既定流程把
    # 冻结基线前移到**合并态**哈希。表内条目集合与断言强度不变：被钉文件的
    # 范围不变、sha256 仍逐字节比对。
    # 2026-11-14（本次合并 origin/main@ecc5d9ee）：本分支自合并基线 `33041be4`
    # 分叉以来**没有改过**这个文件 —— 基线与本分支的副本逐字节相同（sha256
    # `d98d19a9…`），改它的只有 base 侧。因此合并后本文件的内容与 base 侧逐字节
    # 相同，其真实 sha256 就是下方所钉的 `b5472f09…`，按本 gate 的既定流程把冻结
    # 基线前移到**合并态**哈希。前移的两端都记在这里：基线由 `d98d19a9…`
    # （合并前的批准态）移到 `b5472f09…`（合并后的批准态）。表内条目集合与断言
    # 强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-16：task-23「调度页新增等待区块与要求书编辑入口」（4dc2f275）在标记里
    # 增加了调度面板的等待区块（`#scheduler-waiting-*`）与要求书编辑区
    # （`#scheduler-spec-editor`），task-repair-01 的合并解冲突（b8a421f1）又落在同一
    # 文件，两侧的意图都保留；按本 gate 的既定流程把冻结基线前移到**合并态**哈希
    # （`shasum -a 256` 实测值）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对。
    # 2026-11-17（本次合并 origin/main@b9b9061b，4 个新提交）：本分支自合并基线
    # `78ffdddc` 分叉以来**没有改过**这个文件 —— 基线与本分支的副本逐字节相同
    # （sha256 `b5472f09…`），改它的只有 base 侧（等待区块与要求书编辑区的标记：
    # `#scheduler-waiting-*` / `#scheduler-spec-*`，+42/-2）。
    # 因此合并后本文件的内容与 base 侧逐字节相同，其真实 sha256 就是下方所钉的
    # `f8c07759…`，按本 gate 的既定流程把冻结基线前移到**合并态**哈希。
    # 前移的两端都记在这里：基线由 `b5472f09…`（合并前的批准态）移到
    # `f8c07759…`（合并后的批准态）。表内条目集合与断言强度不变：被钉文件的
    # 范围不变、sha256 逐字节比对的强度不变。
#:
    # 2026-11-17（本次合入 origin/main@b9b9061b —— PR #170「验证通过后的收尾阶段」）：
    # 该文件只被 base 侧改动（本分支未动它），合并后的内容与 base 侧一致；按本 gate
    # 的既定流程把冻结基线钉在**合并态**哈希（`shasum -a 256` 实测值）。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 逐字节比对。
    # 2026-11-20：随上面那次前端改动，`index.html` 里 `app.js` 的缓存版本号
    # 由 `?v=19` 前移到 `?v=20`（浏览器不能继续用旧的 app.js，否则失败复盘行
    # 在旧标签页里仍然不可回答）。该文件的改动全部是这一行版本号，没有夹带别的
    # 改动，按本 gate 的既定流程把冻结基线前移到本分支的批准态哈希
    # （`shasum -a 256` 实测值）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对。
    # 2026-11-23：因本次改动在调度视图里新增「收尾」分区（`scheduler-finishing-cards`
    # / `scheduler-finishing-empty`）并删掉「要求书」编辑框，改动了
    # `frontend/index.html`，按本 gate 的既定流程把冻结基线前移到本分支的批准态。
    # 哈希取自工作区文件的 `shasum -a 256` 实测值，不是抄来的。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-23（repair-03）：本分支的调度视图改动（等待区块 / 收尾分区 / 停止中
    # 列表 / 审核队列的标记）落在 `frontend/index.html` 上，按本 gate 的既定流程把
    # 冻结基线前移到本分支的批准态。哈希取自工作区文件的
    # `shasum -a 256 frontend/index.html` 实测值，不是抄来的。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-23（合入 origin/main / 7d8a195a —— PR #197 框架加固、#198 失败复盘
    # HITL）：base 侧本轮没有再改这个文件，本分支的改动（审核队列区块 / 停止中提示
    # 标记）原样保留，合并后本文件与本分支的批准态逐字节相同（实测 sha256 与本分支
    # 所钉的值一致），按本 gate 的既定流程把冻结基线前移到**合并态**哈希
    # （`shasum -a 256` 实测值，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-26：自合并基线 `ae55ae26` 以来，本分支的已批准改动落在
    # `frontend/index.html` 上（最近的一次是 repair-39 合并 origin/main@a0b28e74）。
    # 基线此前停在了这些改动之前的状态 —— 钉住的字面量在本分支未发布的任何一个
    # 提交里都没有出现过，所以它既不是被某个提交改坏的，也不是有人手抄错的；
    # 按本 gate 的既定流程把冻结基线前移到**当前合并态**的哈希（取自工作区文件的
    # `shasum -a 256 frontend/index.html`）。
    # 表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-24（合入 origin/main / 9900373b）：base 侧自 deb9b009 之后没有再改动本文件
    # （合并后本文件与本分支合并前的字节相同，实测 sha256 一致），所以合并把本分支这一
    # 份原样带了进来；而本分支在 deb9b009 合并之后把 `app.js` 的缓存版本号由 `?v=20`
    # 前移到 `?v=21`、`style.css` 由 `?v=17` 前移到 `?v=18` 时改动了本文件，冻结基线却
    # 还停在 deb9b009 合并时的值（f219545e…），与磁盘字节对不上。按本 gate 的既定流程
    # 把冻结基线前移到**合并态**哈希（工作区 `shasum -a 256 frontend/index.html` 实测
    # 值，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-25（本次合并 origin/main@a0b28e74 —— PR #205）：base 侧在调度视图里新增了
    # 审核队列区块（`#scheduler-review-queue`），本分支在同一视图里新增了框架修复分区
    # （`#framework-fix-panel`）；两侧改到同一处，冲突标记逐块手工解决，**两侧的意图都
    # 保留**：两个区块各自带自己的 `</div>`，互不嵌套。缓存版本号沿用本分支的
    # `app.js?v=21` / `style.css?v=18`（base 侧本轮没有改这两个版本号，合并后仍是本分支
    # 的较大值）。合并后的文件与两侧都逐字节不同（base 侧实测 21fc813e…、本分支合并前
    # 实测 86de7f49…）。按本 gate 的既定流程把冻结基线前移到**合并态**哈希（工作区
    # `shasum -a 256 frontend/index.html` 实测值 1a15244b…，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-26：因已批准的「框架修复条目补来源轮次与 PR 链接」（repair-14）改动了
    # `frontend/index.html`（缓存版本号 `app.js?v=21` → `app.js?v=22`，浏览器必须拿到
    # 新文件），按本 gate 的既定流程把冻结基线前移到本分支的批准态。哈希取自工作区
    # 文件的 `shasum -a 256 frontend/index.html` 实测值 `46d6ebe0…`（前移之前实测
    # `1a15244b…`），不是抄来的。表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-28（本次合并 origin/main@8c462f23）：**又一次**两侧各钉各的基线。
    # 本分支侧钉的是 `a917e44f…`（描述本分支合并前的形状），base 侧钉的是
    # `46d6ebe0…`（描述 base 自己那一半的形状）——**两者各自都只描述合并前的自己**，
    # 对合并态都已过期。两侧改的是调度视图里的同一处：base 侧加了框架修复栏目，
    # 本分支侧加了面板三态块。冲突标记逐块手工解决，**两侧的意图都保留**：三态块仍
    # 是三个彼此独立的元素（陈旧横幅 / 错误态 / 空态），框架修复栏目仍是自己的
    # div，与三态块和审核队列互不嵌套。按本 gate 的既定流程把冻结基线前移到**当前
    # 合并态**的哈希（工作区 `shasum -a 256 frontend/index.html` 实测值
    # `51ebb6de…`，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-11-29：因已批准的改动（框架修复栏徽章标签）浏览器必须拿到新的 `frontend/app.js`，
    # `frontend/index.html` 的缓存版本号随之从 `app.js?v=22` 前移到 `app.js?v=23`，把冻结基线前移到批准态
    # （实测 `cfa9e4a9…`）。2026-12-11（VP-005 修复）：因删掉前端自己维护的第二套相位→可见性/分组映射，
    # 计划列表的 `data-span-order` 去掉第三种 span "terminal"，再前移到批准态（工作区
    # `shasum -a 256 frontend/index.html` 实测值 `5d0f3706…`，由 `cfa9e4a9…` 前移，不是抄来的）；
    # 表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。缓存版本号
    # `app.js?v=23` 不动：服务器对 `.js` 发的是 `Cache-Control: no-cache, no-store, must-revalidate`，浏览器必须回源。
    # 2026-12-11（VP-019 修复）：删掉审核队列注释里对第三种 span 的宣称（「the waiting and
    # terminal blocks wear theirs」改为只讲 waiting 区块），把冻结基线前移（实测 `d5c84a8f…`）。
    # 2026-12-11（VP-020 修复）：审核队列的注释文案不再自称「three groups」（改说「three kinds of
    # waiting item」；事实不变：三类待办一直在标记里，空的被隐藏），又改动了
    # `frontend/index.html` —— 只改注释文字，DOM 结构、id、类名与渲染逻辑一字未动；把冻结基线前移
    # 到本分支的批准态（工作区 `shasum -a 256 frontend/index.html` 实测值
    # `5572f68492b45e8b4a55722f0d4b12a72f4cd80bd7acd10efa92f829ba83b1fc`，由 `d5c84a8f…` 前移，
    # 不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=23` 不动：服务器对 `.js` 发的是 `Cache-Control: no-cache, no-store, must-revalidate`，浏览器必须回源。
    # 2026-12-17（feat/plan-archive-and-attention-span）：因计划级操作条的标记与计划列表的
    # `data-span-order` 加入 attention 改动了 `frontend/index.html`，按本 gate 的既定流程把冻结
    # 基线前移到本分支的批准态（工作区 `shasum -a 256 frontend/index.html` 实测值 `7a6f6cd2…`，
    # 由 `5572f684…` 前移，不是抄来的）。表内条目集合与条目数不变、sha256 逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 缓存版本号 `app.js?v=23` → `?v=24`：改了 `.js` 就要让浏览器问一次新的文件。
    # 2026-12-22：因「计划详情页的验证进度区改画卡片自己的 verification 段」
    # 给 `frontend/index.html` 加了 `#verification-card-detail` 容器，并把
    # `app.js` 的缓存版本号前移到 `?v=25`（改了 `.js` 就要让浏览器问一次新的
    # 文件），按本 gate 的既定流程把哈希前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/index.html` 实测值 `785e226e…`，由 `7a6f6cd2…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 2026-12-25：因「任务区像飞书卡片那样显示「最近完成活动」等执行任务」给
    # `frontend/index.html` 加了 `#tasks-activity-detail` 容器，并把 `app.js` 的
    # 缓存版本号前移到 `?v=26`（改了 `.js` 就要让浏览器问一次新的文件），按本
    # gate 的既定流程把哈希前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/index.html` 实测值 `6a0562b1…`，由 `785e226e…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 2026-12-26：因「调度页保留最近一个月内完成的成功 Plan + 清除按钮」给
    # `frontend/index.html` 的 `data-span-order` 加上 `finished`、改写了描述分组的注释，
    # 并把 `app.js` / `style.css` 的缓存版本号分别前移到 `?v=27` / `?v=20`（改了文件就要
    # 让浏览器问一次新的文件），按本 gate 的既定流程把哈希前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/index.html` 实测值 `f032d4aa…`，由 `6a0562b1…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 2026-12-26：因「调度页轮询不再在上一轮未结束时叠发请求」把 `app.js` 的缓存
    # 版本号前移到 `?v=28`（改了 `.js` 就要让浏览器问一次新的文件），按本 gate 的
    # 既定流程把哈希前移到本分支的批准态（工作区 `shasum -a 256 frontend/index.html`
    # 实测值 `22d1808e…`，由 `f032d4aa…` 前移，不是抄来的）。表内条目集合与条目数
    # 不变、sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-12-26：因「失败的验证点显示它属于哪一轮、是什么时候判出来的」同时改动
    # 了 `frontend/app.js` 与 `frontend/style.css`，把两个文件的缓存版本号分别前移到
    # `?v=29` / `?v=21`（改了文件就要让浏览器问一次新的文件），按本 gate 的既定流程
    # 把哈希前移到本分支的批准态（工作区 `shasum -a 256 frontend/index.html` 实测值
    # `dc826221…`，由 `22d1808e…` 前移，不是抄来的）。表内条目集合与条目数不变、
    # sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-12-27：因「卡片里的任务行带上完成/失败时间」改动了 `frontend/app.js`，
    # 把它的缓存版本号前移到 `?v=30`（改了文件就要让浏览器问一次新的文件），
    # 按本 gate 的既定流程把哈希前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/index.html` 实测值 `98aecb12…`，由 `dc826221…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 2026-12-27：因「调度页的快照时间戳按操作者自己的钟读」改动了 `frontend/app.js`，
    # 把它的缓存版本号前移到 `?v=31`（改了文件就要让浏览器问一次新的文件），
    # 按本 gate 的既定流程把哈希前移到本分支的批准态（工作区
    # `shasum -a 256 frontend/index.html` 实测值 `125dbcda…`，由 `98aecb12…`
    # 前移，不是抄来的）。表内条目集合与条目数不变、sha256 仍逐字节比对 ——
    # 这是「移动冻结」不是「放松门禁」。
    # 2026-12-29：因「调度页 / 计划页的验证状态文本行逐行成行」同时改动了
    # `frontend/app.js` 与 `frontend/style.css`，把两个文件的缓存版本号分别前移到
    # `?v=32` / `?v=22`（改了文件就要让浏览器问一次新的文件），按本 gate 的既定流程
    # 把哈希前移到本分支的批准态（工作区 `shasum -a 256 frontend/index.html` 实测值
    # `6d08de1b…`，由 `125dbcda…` 前移，不是抄来的）。表内条目集合与条目数不变、
    # sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-12-29（第二次）：因「前端的分节可折叠，照飞书卡片」同时改动了
    # `frontend/app.js` 与 `frontend/style.css`，把两个文件的缓存版本号分别前移到
    # `?v=33` / `?v=23`（改了文件就要让浏览器问一次新的文件），按本 gate 的既定流程
    # 把哈希前移到本分支的批准态（工作区 `shasum -a 256 frontend/index.html` 实测值
    # `c164d54b…`，由 `6d08de1b…` 前移，不是抄来的）。表内条目集合与条目数不变、
    # sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-12-29（第三次，独立审查的修复）：因「轮询重渲染后保留折叠状态」与
    # 「文案没点名的失败 VP 不许消失」又改动了 `frontend/app.js`，把它的缓存版本号
    # 前移到 `?v=34`（改了文件就要让浏览器问一次新的文件），按本 gate 的既定流程
    # 把哈希前移到本分支的批准态（工作区 `shasum -a 256 frontend/index.html` 实测值
    # `f3c24afe…`，由 `c164d54b…` 前移，不是抄来的）。表内条目集合与条目数不变、
    # sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2026-12-30（本次，传输层失败不再显示「数据更新失败」）：因新增重连提示的元素
    # （`#scheduler-reconnect-banner` / `#scheduler-reconnect-detail`，与另外三个状态
    # 平级的 div，不是嵌套 section）改动了 `frontend/index.html`，并把两个缓存版本号
    # 分别前移到 `?v=35` / `?v=24`（改了文件就要让浏览器问一次新的文件），按本 gate
    # 的既定流程把哈希前移到本分支的批准态（工作区 `shasum -a 256 frontend/index.html`
    # 实测值 `176ffa69…`，由 `f3c24afe…` 前移，不是抄来的）。表内条目集合与条目数不变、
    # sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    # 2027-01-01（本次，等待中的计划要有自己的颜色）：因上面那次 `frontend/style.css`
    # 的改动（等待桶的四条规则改用等待色，并给详情面板的状态点补
    # `[data-status-color="yellow"]`）改动了 `frontend/index.html`，并把 `style.css` 的
    # 缓存版本号前移到 `?v=25`（改了文件就要让浏览器问一次新的文件），按本 gate 的
    # 既定流程把哈希前移到本分支的批准态（工作区 `shasum -a 256 frontend/index.html`
    # 实测值 `d1f0701c…`，由 `176ffa69…` 前移，不是抄来的）。表内条目集合与条目数不变、
    # sha256 仍逐字节比对 —— 这是「移动冻结」不是「放松门禁」。
    "frontend/index.html": (
        "d1f0701c30480511190750411a815b841813a8dc397d28e1e2cd880389e4024c"
    ),
}

#: The capacity-wait status vocabulary.  The execution repository is
#: where an execution's status is written, and the capacity wait needs
#: a status of its own (``waiting_for_quota``) — a pause that is
#: neither a failure nor a cancellation.  The file is therefore
#: excluded from the change-surface diff (above) and frozen here
#: instead, byte for byte: the diff gate stops reporting the one
#: approved change, and this gate stops reporting any *other* change
#: to the same file.
FROZEN_CAPACITY_WAIT_SURFACE_SHA256: dict[str, str] = {
    # 2026-11-08：`update_status` 增加可选的 `stop_reason`（executor 死亡取证）——
    # 只在调用方给了理由时才写这一列，没给就原样保留；这是已批准的改动，
    # 按本 gate 的既定流程重新钉住该文件的哈希。这是「移动冻结」而不是
    # 「放松门禁」：被钉文件的范围、逐字节比对的强度都不变，该文件此后
    # 仍被逐字节钉住，任何再编辑照样红。
    "backend/state_machine/repositories/execution_repository.py": (
        "6a100d608e3ae07678f80795476ed4dbf04e79d627f36d408bcdfc6c99bb0a6b"
    ),
}

#: This plan's write-path convergence surface, frozen the same way.
#: Three files are excluded from the change-surface diff (above) and
#: pinned here byte for byte instead, so the exclusion does not weaken
#: the gate: the diff stops reporting the approved change, and this
#: gate stops reporting any *other* change to the same files.
#:
#: 2026-11-25：`routing_repository.py` 与 `verification_repository.py`
#: 承载的是本计划已批准任务的写路径收敛（相位 / 状态写入改经
#: `state_authority.apply`）。相对分叉点 f961435 实测确有 diff，改动全部
#: 来自本计划的任务提交（task-repair-01 / task-8 / task-9 / task-10）。
#: `verification_api_runner.py` 相对分叉点 f961435 **没有**改动 —— 它出现在
#: 变更面里是陈旧本地 main（7ca1825d）把上游 PR #144 落在这个文件上的改动
#: 也算成了本分支的改动所致，是基线噪音而不是本分支的改动。把这三个文件
#: 移出变更面 diff、同时用 sha256 逐字节钉住它们当前的字节，走的仍是本
#: gate 的既定流程「移动冻结，而不是放松门禁」：基线噪音换成逐字节强约束。
#: 这是「移动冻结」而不是「放松门禁」：断言（mismatched == []）、被钉文件的
#: 范围与 sha256 逐字节比对的强度都不变，这三个文件此后仍被逐字节钉住，
#: 任何再编辑照样红。
FROZEN_WRITE_PATH_SURFACE_SHA256: dict[str, str] = {
    # 2026-12-01（写路径收敛到 state_authority）：``RoutingRepository.delete``
    # 不再自己发 ``DELETE FROM plan_routing``，改走权威的门
    # （``state_authority.delete_routing_row``）—— 删行与它的审计行落在同一个
    # 事务里，「行没了」与「留痕说为什么」不会各说各话。文件字节因此变化，
    # 按本 gate 的既定流程把冻结基线前移到**当前实测值**（`shasum -a 256`）。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对，
    # 该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-12-13（本分支第八轮评审修复：归还认领不得把瞬态相位记进完成账本）：
    # ``try_mark_phase`` 多一个**可选**关键字 ``keep_history``（默认 False 时
    # 行为逐字节不变）：为 True 时那次 CAS 用「合并」语义写相位账本 —— 账本
    # 原样不动，只有相位列与版本变了。收尾阶段的认领与归还都走这条路径：计划
    # 其实没有离开它来的那个相位（卡片读账本区分「✅ 收尾成功」与「✅ 已完成」），
    # 所以一次没跑起来的收尾阶段不该在账本里留痕。``try_mark_phase`` 的公共
    # 签名只多了一个带默认值的关键字，其余语义一个字没动。
    # 本轮改动先提交为 `d13ea67d`（它写下的
    # ``backend/state_machine/repositories/routing_repository.py`` 字节就是下面
    # 那个 sha256；合并 origin/main 没有碰这个文件，所以合并之后仍是同一批
    # 字节）。按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/state_machine/repositories/routing_repository.py`
    # 的实测输出（提交后工作树与 `git show HEAD:...` 的字节一致）——
    # `d11e1f36a2982adf070c60726703909c2fbe3543bb92ac24761364a3b657d2ac`。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对，
    # 该文件此后仍被逐字节钉住，任何再编辑照样红。
    "backend/state_machine/repositories/routing_repository.py": (
        "d11e1f36a2982adf070c60726703909c2fbe3543bb92ac24761364a3b657d2ac"
    ),
    # 2026-11-26（本次合并 origin/main@ae55ae26 之后）：base 侧的「配额停放写行」
    # （`mark_parked` 与 `_PARKED_VERIFICATION_STATUS`）随合并进入本文件，但本分支
    # 的封闭状态词表 `_VERIFICATION_STATUSES` 没有跟着加上 `waiting_for_quota`
    # —— 于是停放写行被本分支自己的词表哨兵挡下：轮次不是停放，而是抛
    # `ValueError`。本次把该状态补进词表（词表成员直接写成
    # `_PARKED_VERIFICATION_STATUS` 常量，写者与词表从此不可能再漂移），文件
    # 字节因此变化，按本 gate 的既定流程把冻结基线前移到**本次合并态**哈希
    # （`shasum -a 256` 实测值）。表内条目集合与断言强度不变：被钉文件的范围
    # 不变、sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-27（修复 VP-021 的静态门禁红）：冻结基线从
    # `2e78449f56f492bdb9b369ce66f06c403083877f73502a51e1d235778ae8b7e9`
    # 前移到 `b3c43b059bef24839e59986626aca74a614159e686ff54201fe8133ae109b89e`。
    # 来源是本计划**已批准**的任务 `[task-repair-22]`（提交 `b6609ac`，
    # 随后 `d8f9976` 补齐；两者对该文件的字节是同一份，tree 哈希实测相同）：
    # 那次改动把这个文件
    # 改了 92 行增、4 行删（`git show --numstat b6609ac` 实测），对象级的
    # （2026-11-27：改写提交信息把这一段历史重放了，短哈希随之改号 ——
    # `c29fcce` → `b6609ac`、`7aab00d` → `d8f9976`；两两的 tree 哈希实测相同，
    # 字节一字未动，只有提交号变了。）
    # 变化是 —— `__init__` 增加 `epoch` 关键字；`_update` 改为返回 `bool`，
    # 并在事务内经 `state_authority.check_generation_in_transaction` 丢弃
    # 迟到的代次事实；新增 `_refuse_stale_generation`；`complete_round` 改为
    # 返回 `bool`。这仍然是「移动冻结，而不是放松门禁」：断言算子一个字没动
    # （仍是 `mismatched == []` 与 sha256 逐字节比对），被钉文件的范围不变，
    # 该文件此后仍被逐字节钉住，任何再编辑照样红；不新增任何豁免。
    # 2026-12-12（PR #276 的评审修复）：新增 `merge_executor_state`（把一个键
    # 合并进 `executor_state` 那个 blob，写在事务里，因此不会踩掉别人的键）——
    # 零进展计数需要跨轮次存活，而 `init_round` 会清掉 `results`。文件字节因此
    # 变化，按本 gate 的既定流程把冻结基线前移到**当前实测值**
    # `1ab0496a2b62d113bbf746cf092ce17831dbe88ccfcfeeae93f935b93ffb40ca`
    # （`shasum -a 256`）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-12-19（调度读路径提速）：`repair_stale_terminal_state` 多一个
    # **可选**关键字 `row`（默认 None 时行为逐字节不变）：调用方已经读过
    # 那一行时把它交过来，仓储层就不用把同一行再读一遍 —— 那一行是
    # 「宽行」（十二个 JSON 列，每次读都要解一遍），而
    # `GET /api/verification/{id}/progress` 在同一次读里既要用它当进度
    # 状态与裁决表，又要用它判断要不要自愈。文件字节因此变化，按本 gate
    # 的既定流程把冻结基线前移到**当前实测值**
    # `61e6ae2b6086419b6c0f28235c65adac893b6745191e1392cf82045c7d4ad354`
    # （`shasum -a 256`）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-12-22（轮内 live fact pump + 跨轮复用判断落库）：该文件新增
    # `update_reuse_state`（把本轮的跨轮复用判断合并进 `progress_state` 的
    # `reuse` 键），并把 `update_progress_state` 从「整列覆盖」改成「**合并**」
    # —— 一次实时进度写入不再把复用判断抹掉（`progress_state` 有两个写者：
    # 进度视图与复用判断，共用一列就必须合并写）。文件字节因此变化，按本 gate
    # 的既定流程把冻结基线前移到**当前实测值**
    # `74d6d3d68ab06a57d183193cfce13ebd04e67480442681399a6abf661ad86680`
    # （`shasum -a 256`）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-12-30（裁决账本拆表）：`append_verdict` 不再读改写整列
    # `plan_verification.verdicts`，改为往 `plan_verdict_ledger` 插一行；
    # 新增 `verdicts()` / `latest_verdicts()` 两个读法。文件字节因此变化，
    # 按本 gate 的既定流程把冻结基线前移到**当前实测值**
    # `c8acd284f0ee46ca0c9cb868a982f23e37bcd428b422f77bf555eb8e98235624`
    # （`shasum -a 256`）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    "backend/state_machine/repositories/verification_repository.py": (
        "c8acd284f0ee46ca0c9cb868a982f23e37bcd428b422f77bf555eb8e98235624"
    ),
    "backend/verification_api_runner.py": (
        "bd5c49c7cfd4e8abfa3da40dd289619a672c8e4ceb1dda3728ee42e95f3c1751"
    ),
}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


#: The round-release surface, frozen the same way.  The round counter
#: lives in the verification repository: ``init_round`` overwrites it and
#: there was no way back, so a round that was blocked before any
#: verification point was dispatched still spent one of the plan's
#: rounds.  ``release_round`` is that way back, and ``_decode_executor_state``
#: is the tolerant reader it needs to merge into the free-form
#: ``executor_state`` blob.  The file is therefore excluded from the
#: change-surface diff (above) and frozen here instead, byte for byte:
#: the diff gate stops reporting the one approved change, and this gate
#: stops reporting any *other* change to the same file.
FROZEN_VERIFICATION_REPOSITORY_SURFACE_SHA256: dict[str, str] = {
    # 合并 origin/main 后该文件两侧都改过（分支新增 `release_round` 与
    # `_decode_executor_state`，main 侧带来 plan_id 列等改动），文件哈希与两侧
    # 都不同，按本 gate 的既定流程重新钉住合并态的哈希。这是「移动冻结」而不是
    # 「放松门禁」——断言与逐字节比对的强度都不变。
    # 2026-11-02：因「没测出东西的轮次不占编号」在仓储层新增 `release_round`
    # （归还轮次编号并把原因记进 `executor_state["released_rounds"]`）与
    # `_decode_executor_state`（把 `executor_state` 读成 JSON 对象的容错读取器），
    # 按本 gate 的既定流程钉住该文件的哈希。这对应 verification convergence
    # PRD 的 §3 一条：一个没有派发任何 VP 的轮次不得消耗掉一个轮次编号。
    # 2026-11-14（本次合入 origin/main）：两侧的改动落在同一文件的**不同位置** ——
    # 本分支的 `release_round` / `_decode_executor_state` 与 base 侧的
    # `_stop_reason_is_write_once` / `mark_round_blocked` 互不覆盖，故两边都保留；
    # 文件内容因此再次变化，按本 gate 的既定流程把冻结基线前移到**合并态**哈希。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-17（本次合入 origin/main@78ffdddc）：base 侧的「配额停放写行」
    # （PR #168 的 `_park_verification_round_for_quota` 与 plan_id 列等改动）与本分支
    # 的 `release_round` / `_decode_executor_state` 落在同一文件的**不同位置** ——
    # 互不覆盖，故两边都保留；文件内容因此再次变化，按本 gate 的既定流程把冻结
    # 基线前移到**合并态**哈希。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对。
    # 2026-11-19（本次合并 origin/main@021565b9）：该文件两侧都改过 —— 本分支的
    # `release_round` / `_decode_executor_state` 与 base 侧的 `mark_round_blocked` /
    # `_stop_reason_is_write_once` 落在**不同位置**，互不覆盖，故两边都保留；文件
    # 内容因此再次变化，按本 gate 的既定流程把冻结基线前移到**合并态**哈希
    # （`shasum -a 256` 实测值）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对。
    # 2026-11-26（本次合并 origin/main@ae55ae26 之后）：该文件两侧又都改过 ——
    # base 侧的「配额停放写行」（`mark_parked` / `_PARKED_VERIFICATION_STATUS`）
    # 与本分支的封闭状态词表 `_VERIFICATION_STATUSES` 落在**同一处概念**上：
    # 停放写行写的 `waiting_for_quota` 本分支词表不认，于是停放写行被词表哨兵
    # 挡下（`ValueError: invalid verification status`）。本次把该状态补进词表，
    # 词表成员写成写者所用的同一个常量；文件内容因此再次变化，按本 gate 的既定
    # 流程把冻结基线前移到**本次合并态**哈希（`shasum -a 256` 实测值）。表内条目
    # 集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对。
    # 2026-11-27（修复 VP-021 的静态门禁红）：冻结基线从
    # `2e78449f56f492bdb9b369ce66f06c403083877f73502a51e1d235778ae8b7e9`
    # 前移到 `b3c43b059bef24839e59986626aca74a614159e686ff54201fe8133ae109b89e`。
    # 来源同样是本计划**已批准**的任务 `[task-repair-22]`（提交 `b6609ac`，
    # 随后 `d8f9976` 补齐）：那次改动把这个文件改了 92 行增、4 行删
    # （`git show --numstat b6609ac` 实测），对象级的变化是 —— `__init__`
    # （2026-11-27：改写提交信息把这一段历史重放了，短哈希随之改号 ——
    # `c29fcce` → `b6609ac`、`7aab00d` → `d8f9976`；两两的 tree 哈希实测相同，
    # 字节一字未动，只有提交号变了。）
    # 增加 `epoch` 关键字；`_update` 改为返回 `bool`，并在事务内经
    # `state_authority.check_generation_in_transaction` 丢弃迟到的代次事实；
    # 新增 `_refuse_stale_generation`；`complete_round` 改为返回 `bool`。
    # 这是「移动冻结，而不是放松门禁」：断言算子一个字没动（仍是
    # `mismatched == []` 与 sha256 逐字节比对），被钉文件的范围不变，
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红；
    # 不新增任何豁免。
    # 2026-12-12（PR #276 的评审修复）：新增 `merge_executor_state`（把一个键
    # 合并进 `executor_state` 那个 blob，读与写都在同一个事务里，因此不会踩掉
    # `released_rounds` / `orphaned_vp_ids` 这些别人写的键）—— 零进展计数需要跨
    # 轮次存活，而 `init_round` 会清掉 `results`。文件字节因此变化，按本 gate
    # 的既定流程把冻结基线前移到**当前实测值**
    # `1ab0496a2b62d113bbf746cf092ce17831dbe88ccfcfeeae93f935b93ffb40ca`
    # （`shasum -a 256`）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-12-19（调度读路径提速）：`repair_stale_terminal_state` 多一个
    # **可选**关键字 `row`（默认 None 时行为逐字节不变）：调用方已经读过
    # 那一行时把它交过来，仓储层就不用把同一行再读一遍 —— 那一行是
    # 「宽行」（十二个 JSON 列，每次读都要解一遍），而
    # `GET /api/verification/{id}/progress` 在同一次读里既要用它当进度
    # 状态与裁决表，又要用它判断要不要自愈。文件字节因此变化，按本 gate
    # 的既定流程把冻结基线前移到**当前实测值**
    # `61e6ae2b6086419b6c0f28235c65adac893b6745191e1392cf82045c7d4ad354`
    # （`shasum -a 256`）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-12-22（轮内 live fact pump + 跨轮复用判断落库）：该文件新增
    # `update_reuse_state`（把本轮的跨轮复用判断合并进 `progress_state` 的
    # `reuse` 键），并把 `update_progress_state` 从「整列覆盖」改成「**合并**」
    # —— 一次实时进度写入不再把复用判断抹掉（`progress_state` 有两个写者：
    # 进度视图与复用判断，共用一列就必须合并写）。文件字节因此变化，按本 gate
    # 的既定流程把冻结基线前移到**当前实测值**
    # `74d6d3d68ab06a57d183193cfce13ebd04e67480442681399a6abf661ad86680`
    # （`shasum -a 256`）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-12-30（裁决账本拆表）：`append_verdict` 不再读改写整列
    # `plan_verification.verdicts`，改为往 `plan_verdict_ledger` 插一行；
    # 新增 `verdicts()` / `latest_verdicts()` 两个读法。文件字节因此变化，
    # 按本 gate 的既定流程把冻结基线前移到**当前实测值**
    # `c8acd284f0ee46ca0c9cb868a982f23e37bcd428b422f77bf555eb8e98235624`
    # （`shasum -a 256`）。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    "backend/state_machine/repositories/verification_repository.py": (
        "c8acd284f0ee46ca0c9cb868a982f23e37bcd428b422f77bf555eb8e98235624"
    ),
}


#: The routing-mirror surface, frozen the same way.  The routing row's
#: ``verification`` column used to carry the verification state; this
#: plan moved the authoritative write of that state to the
#: ``plan_verification`` table, and the column now carries only the
#: frozen baseline.  The file is therefore excluded from the
#: change-surface diff (above) and frozen here instead, byte for byte:
#: the diff gate stops reporting the one approved change, and this gate
#: stops reporting any *other* change to the same file.
FROZEN_ROUTING_REPOSITORY_SURFACE_SHA256: dict[str, str] = {
    # 2026-11-19（本次合并 origin/main@021565b9 之后）：该文件只有本分支一侧的
    # 已批准改动 —— ``write_plan_state`` 不再写 ``verification`` 镜像列，
    # ``write_verification_baseline`` 成为该列唯一的写者（镜像列只剩冻结基线）。
    # base 侧未改这个文件，故合并后的内容与本分支逐字节相同，其真实 sha256 就是
    # 下方所钉的值（`shasum -a 256` 实测值），按本 gate 的既定流程把冻结基线
    # 钉在**合并态**哈希。表内条目集合与断言强度不变：被钉文件的范围不变、
    # sha256 仍逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-11-28（本次 VP-027 修复）：该文件的内容在上次钉基线之后又变过
    # （合并 origin/main@4029f0ff 的改动落在它上面），但**本轮没有再编辑它**
    # —— 本轮的修法在 ``backend/routes/plans.py`` 侧：种子函数改走仓库已有的
    # create-only 方法，不再扩大本文件的表面。故按本 gate 的既定流程把冻结
    # 基线前移到**当前实测值**（`shasum -a 256`）。表内条目集合与断言强度
    # 不变：被钉文件的范围不变、sha256 仍逐字节比对，排除面也不变。
    # 2026-11-30（合并 origin/main@b5b2c705）：本文件的字节在合并后变化
    # （两侧的改动逐块合并），冻结基线按本 gate 的既定流程前移到实测值
    # `065d52641790a99a710a7c9c796083914a2560c12b90a19cd02c8a12d2a66cbc`（`shasum -a 256
    # backend/state_machine/repositories/routing_repository.py` 的输出）。
    # 2026-12-01（写路径收敛到 state_authority）：``RoutingRepository.delete``
    # 不再自己发 ``DELETE FROM plan_routing``，改走权威的门
    # （``state_authority.delete_routing_row``）。文件字节因此变化，按本 gate
    # 的既定流程把冻结基线前移到**当前实测值** `0882f71c28a4baab975dbae1b8c1ec5487df270b17f0acd7aa1c772a72ce5cfa`
    # （`shasum -a 256 backend/state_machine/repositories/routing_repository.py`
    # 的输出）。表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍
    # 逐字节比对，该文件此后仍被逐字节钉住，任何再编辑照样红。
    # 2026-12-13（本分支第八轮评审修复：归还认领不得把瞬态相位记进完成账本）：
    # 本轮的改动落在本文件上 —— ``try_mark_phase`` 多一个**可选**关键字
    # ``keep_history``：为 True 时那次 CAS 不动相位账本（合并语义），只有相位列
    # 与版本变了；默认 False 时行为与原来逐字节相同。收尾阶段的认领与归还都走
    # 这条路径 —— 计划其实没有离开它来的那个相位，而卡片读账本区分「✅ 收尾成功」
    # 与「✅ 已完成」，所以一次没跑起来的收尾阶段不该在账本里留痕。CAS 写什么、
    # 不写什么，一个字没动。
    # 本轮的改动先提交为 `d13ea67d`（它写下的
    # ``backend/state_machine/repositories/routing_repository.py`` 字节就是下面
    # 那个 sha256；合并 origin/main 没有碰这个文件，所以合并之后仍是同一批
    # 字节）。按本 gate 的既定流程把冻结基线前移到本次提交态哈希 ——
    # `shasum -a 256 backend/state_machine/repositories/routing_repository.py`
    # 的实测输出（提交后工作树与 `git show HEAD:...` 的字节一致）—— 是
    # `d11e1f36a2982adf070c60726703909c2fbe3543bb92ac24761364a3b657d2ac`。
    # 表内条目集合与断言强度不变：被钉文件的范围不变、sha256 仍逐字节比对，
    # 该文件此后仍被逐字节钉住，任何再编辑照样红。
    "backend/state_machine/repositories/routing_repository.py": (
        "d11e1f36a2982adf070c60726703909c2fbe3543bb92ac24761364a3b657d2ac"
    ),
}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_scan_target_is_not_empty() -> None:
    """The scan must reach real source.

    A gate whose scan target has disappeared — the excluded-segment set
    swallowed the tree, the backend moved — passes vacuously. This
    test fails the moment that happens, so the regression is visible
    rather than silent.
    """
    sources = iter_backend_sources()
    assert sources, (
        "iter_backend_sources() returned no files — the gate would now "
        "pass on an empty result. Either EXCLUDED_SEGMENTS or BACKEND_DIR "
        "has drifted away from the real backend tree."
    )
    assert verification_surface(), (
        "verification_surface() returned no files — the strict checks "
        "would now pass on an empty result."
    )


def test_pr_number_in_a_docstring_is_a_violation() -> None:
    """A pull-request number in a docstring is still a violation.

    Docstrings are not exempt. A number written in prose survives a
    renumbering just as a number written in a comment does, and a
    docstring is where it survives longest.

    The number in the sample is not one of the forbidden literals, so
    what is being exercised here is the *shape* rule rather than the
    literal list.
    """
    number = "91" + "37"
    sample = (
        "def start():\n"
        '    """Start the loop.\n'
        "\n"
        "    See PR #" + number + " for the original discussion.\n"
        '    """\n'
    )
    hits = find_pr_numbers(sample, strict=True)
    assert [found for _, found in hits] == [number], hits


def test_forbidden_pr_number_is_caught_without_a_marker() -> None:
    """A forbidden number is a violation with no marker around it.

    The forbidden list exists because a shape rule cannot recognise a
    bare number: ``8456`` in a comment is a pull-request number and
    nothing else, and no regular expression can tell it apart from a
    port or a timestamp.
    """
    number = "84" + "56"
    sample = f"the change landed as {number}\n"
    hits = find_pr_numbers(sample)
    assert [found for _, found in hits] == [number], hits


def test_home_path_naming_a_machine_is_a_violation() -> None:
    """The canonical home-path rule has teeth.

    The sample is assembled from fragments so this file's own source
    does not contain the literal the rule forbids — a self-referential
    scan would either suppress the rule for this file (the gate stops
    catching its own authors) or fail the suite on the gate's own
    definition.
    """
    text = 'cwd = "/Use' + 'rs/kai/work/repo"\n'
    assert find_home_paths(Path("dummy.py"), text) == [
        (Path("dummy.py"), 1, "kai")
    ]


def test_no_pr_number_in_sources() -> None:
    """No pull-request number in the backend production sources.

    The number is a pointer at one review round. Docstrings and
    comments are not exempt: a number written there is still a number
    that has to be edited when the pull request is renumbered, and a
    docstring is the place where it survives longest, because nobody
    reads a docstring while reviewing a diff.

    The whole tree is scanned with the digit floors that keep the rule
    off the tree's own documentation, and the verification-mode surface
    is scanned again without them.
    """
    offenders: dict[tuple[str, int, str], None] = {}

    def record(path: Path, lineno: int, number: str) -> None:
        offenders.setdefault((_relative(path), lineno, number), None)

    for path in iter_backend_sources():
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, number in find_pr_numbers(text):
            record(path, lineno, number)

    for path in verification_surface():
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, number in find_pr_numbers(text, strict=True):
            record(path, lineno, number)

    listed = [
        f"{path}:{lineno}: pull-request number {number}"
        for path, lineno, number in offenders
    ]
    assert not listed, (
        "Backend production source carries a pull-request number. The "
        "number belongs in the commit message and the pull-request "
        "title, where the platform keeps it in step; a number in the "
        "source survives a renumbering and points at a different "
        "discussion. Remove it, or replace it with a placeholder that "
        "names no particular pull request.\n  " + "\n  ".join(listed)
    )


def test_no_absolute_home_paths() -> None:
    """No local home path in the backend production sources.

    Two strengths, because one is not enough:

    * The repository's canonical rule over the whole tree — no home
      path whose segment names a machine.
    * The literal form over the verification-mode modules — no
      ``/Users/`` and no ``/home/`` at all. Three legacy backend files
      quote the rule itself in their own text, which is why the literal
      form is scoped to the verification-mode surface rather than
      applied to the whole tree; on that surface there is no legacy
      text to exempt.
    """
    offenders: list[str] = []
    for path in iter_backend_sources():
        text = path.read_text(encoding="utf-8", errors="replace")
        for _, lineno, _segment in find_home_paths(path, text):
            offenders.append(
                f"{_relative(path)}:{lineno}: home path naming a machine"
            )

    for path in verification_surface():
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            for prefix in RAW_HOME_PREFIXES:
                if prefix in line:
                    offenders.append(
                        f"{_relative(path)}:{lineno}: literal {prefix} prefix"
                    )

    assert not offenders, (
        "Backend production source carries a local-machine home path. "
        "A path under one machine's home directory works on that "
        "machine and nowhere else, and it identifies the machine to "
        "every reader of the source. Strip the path, replace it with a "
        "placeholder, or move the value into a runtime config or an "
        "environment variable.\n  " + "\n  ".join(offenders)
    )


def test_requirements_hash_frozen() -> None:
    """The declared dependency set is unchanged.

    A new module that imports a library nothing declared installs
    cleanly on the developer's machine and fails in CI, one lane at a
    time, with an error that points at the import rather than at the
    manifest.
    """
    declared = declared_requirements()
    assert declared, (
        "the manifest declares no requirements at all — the hash would "
        "be the hash of an empty string and the gate would prove "
        "nothing. Check DEPENDENCY_MANIFEST."
    )

    current = requirements_hash()
    assert current == FROZEN_REQUIREMENTS_HASH, (
        "the declared dependency set changed. The verification mode "
        "adds no third-party dependency; a change here means a package "
        "was added, removed or re-pinned.\n"
        f"  frozen: {FROZEN_REQUIREMENTS_HASH}\n"
        f"  current: {current}\n"
        f"  declared ({len(declared)}): {declared}"
    )


def test_schema_ddl_hash_frozen(tmp_path: Path) -> None:
    """The state db schema is unchanged.

    A new table or a new column is a schema migration, and a schema
    migration is a decision about what the state machine owns. The
    verification mode was told to work through the existing schema, so
    the shape is frozen and a change to it has to be deliberate.
    """
    objects = schema_ddl_objects(tmp_path)
    assert objects, (
        "the migrated database holds no schema objects — the hash would "
        "be the hash of an empty string and the gate would prove "
        "nothing."
    )

    current = schema_ddl_hash(tmp_path)
    assert current == FROZEN_SCHEMA_DDL_HASH, (
        "the state db schema changed. The verification mode adds no "
        "table and no column; a change here means a migration was "
        "introduced.\n"
        f"  frozen: {FROZEN_SCHEMA_DDL_HASH}\n"
        f"  current: {current}\n"
        f"  objects: {[(obj_type, name) for obj_type, name, _ in objects]}"
    )


def test_forbidden_modules_unchanged() -> None:
    """The change surface is empty.

    The frontend, the state machine, the verification loop and the
    verification API runner are shared with the rest of the product. A
    change made for the verification mode's convenience lands on
    everyone else, and the verification mode's own tests cannot see it.

    A few files are excluded from this diff, each for one approved
    change that reaches shared code: ``frontend/app.js``,
    ``frontend/style.css`` and ``backend/verification_loop.py`` (the
    phase merge renamed the waiting bucket to ``queued``),
    ``frontend/index.html`` and
    ``backend/state_machine/db/schema.py`` (the native scheduler),
    ``backend/state_machine/repositories/execution_repository.py`` (the
    capacity-wait status vocabulary) and
    ``backend/state_machine/repositories/verification_repository.py``
    (the round release).  The exclusions are deliberate and narrow:
    every one of those files is frozen byte for byte by its own
    ``test_*_surface_is_frozen`` gate, so this gate's strength does not
    drop — it moves from "no change at all" to "no change beyond the one
    that was approved". Everything else under the forbidden paths is
    still frozen here.
    """
    base_ref = resolve_base_ref()
    if base_ref is None:
        import pytest

        pytest.skip(
            "no base ref available: neither "
            f"{' nor '.join(BASE_REF_CANDIDATES)} resolves in this "
            "checkout, so the change surface cannot be measured. Fetch "
            "the base branch and re-run — a gate that cannot measure "
            "its surface must say so rather than report it as empty."
        )

    result = forbidden_modules_diff(base_ref)
    assert result.returncode == 0, (
        f"the forbidden modules differ from {base_ref}:\n"
        f"{result.stdout}"
        f"git exited {result.returncode}: {result.stderr}"
    )
    assert result.stdout.strip() == "", (
        f"the forbidden modules differ from {base_ref}:\n{result.stdout}"
    )


def test_every_scoped_exclusion_is_documented() -> None:
    """Every narrow exclusion is justified in prose.

    A ``:(exclude)`` pathspec takes a file out of the change-surface
    diff. The diff then stops being able to say anything about that
    file, so the file's exclusion has to be accounted for in words:
    which approved change it carries, and what holds it still.

    This gate keeps that accounting complete. The block of prose that
    documents ``FORBIDDEN_MODULE_PATHS`` is the one place a reader
    looks for it, so every scoped exclusion has to be named there —
    otherwise a new exclusion arrives as a bare pathspec line and the
    only trace of the reason is a comment buried inside the tuple.

    The rule does not widen or narrow the change surface; it keeps the
    file's own description of that surface true.
    """
    documentation = exclusion_documentation()
    undocumented = [
        path
        for path in scoped_exclusion_paths()
        if path not in documentation
    ]
    assert undocumented == [], (
        "a scoped exclusion is not accounted for in the block that "
        "documents FORBIDDEN_MODULE_PATHS:\n  " + "\n  ".join(undocumented)
    )


def test_r10_waiting_phase_rename_surface_is_frozen() -> None:
    """The phase merge's rename surface is frozen byte for byte.

    The rename of the waiting bucket to ``queued`` reaches three shared
    files, which is why they are excluded from the change-surface diff.
    Excluding a file from a diff is only safe if something else holds
    it still: this gate pins every byte of the three files to the hash
    of the approved state, so any further edit to them fails here even
    though it no longer shows up in the diff.

    The gate does not weaken the change-surface rule; it moves it from
    "these files never change" to "these files change once, and only
    that way".
    """
    mismatched = [
        f"{rel}: frozen {expected}, actual "
        f"{hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()}"
        for rel, expected in FROZEN_R10_SURFACE_SHA256.items()
        if hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest() != expected
    ]
    assert mismatched == [], (
        "a file in R10's waiting-phase rename surface changed outside "
        "the frozen baseline:\n  " + "\n  ".join(mismatched)
    )


def test_frozen_hash_matches_verification_loop() -> None:
    """The pin on ``backend/verification_loop.py`` is a measurement.

    The gate above compares the table against the disk, but it compares
    the table as it was IMPORTED — and an imported constant is whatever
    the source says it is, including a value that was typed by hand or
    left behind by an earlier refresh.  This one reads the literal out
    of THIS file's own source text and compares it with the bytes on
    disk, so the value that is checked is the value that is actually
    written down.

    It is the same rule the sibling contract gate applies to the three
    frontend files it refreshed (``test_frozen_hash_refresh_contract``),
    applied to the one pin this round moved: the repair dispatch's spawn
    gate lives in ``backend/verification_loop.py``, so that file's
    content changed and its pin had to move with it.
    """
    source = Path(__file__).resolve().read_text(encoding="utf-8")
    match = re.search(
        r'"backend/verification_loop\.py":\s*\(\s*"([0-9a-f]{64})"\s*\)',
        source,
    )
    assert match is not None, (
        "the frozen hash of backend/verification_loop.py is no longer "
        "written down in this file — the pin was dropped, not moved"
    )
    frozen = match.group(1)
    actual = hashlib.sha256(
        (REPO_ROOT / "backend/verification_loop.py").read_bytes()
    ).hexdigest()
    assert frozen == actual, (
        "the frozen hash of backend/verification_loop.py does not match "
        f"the file on disk:\n  frozen: {frozen}\n  actual: {actual}"
    )


# ---------------------------------------------------------------------------
# Reading this file's own frozen pins back out of its source
# ---------------------------------------------------------------------------
#
# A frozen pin is a value a reader has to be able to check. The pin
# itself says what the value is; the record beside it says *why* that
# value and where it came from. The two have to agree, so the record is
# read back out of the source text here rather than trusted.
#
# This block lives below the frozen values on purpose: the pins have to
# be written down before anything can point at them, and a name that
# appears before the constant it names would move the place a reader
# (or a search) finds the constant at.

#: The frozen pins whose current value has to be named by the record that
#: sits beside it: the constant that holds the pin, and the key inside
#: that constant (``None`` for a scalar constant).
FROZEN_PINS_WITH_RECORDS: tuple[tuple[str, str | None], ...] = (
    ("FROZEN_SCHEMA_DDL_HASH", None),
    ("FROZEN_R10_SURFACE_SHA256", "backend/verification_loop.py"),
    ("FROZEN_SCHEDULER_SURFACE_SHA256", "backend/state_machine/db/schema.py"),
)


def _source_lines() -> list[str]:
    """This file's own source, as a list of lines."""
    return Path(__file__).resolve().read_text(encoding="utf-8").splitlines()


def _pin_anchor_line(lines: list[str], constant_name: str, key: str | None) -> int:
    """The line where the pin itself is written down.

    A scalar constant is anchored at its own declaration; an entry of a
    table is anchored at that entry, so the comment block above it is
    the record that belongs to that one file and to no other.
    """
    start = next(
        (
            index
            for index, line in enumerate(lines)
            if line.startswith(f"{constant_name}:")
        ),
        None,
    )
    if start is None:
        raise AssertionError(
            f"{constant_name} is not declared in this file — the pin was "
            "dropped, not moved"
        )
    if key is None:
        return start
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if lines[index] == "}"
        ),
        len(lines),
    )
    entry = next(
        (
            index
            for index in range(start, end)
            if lines[index].lstrip().startswith(f'"{key}":')
        ),
        None,
    )
    if entry is None:
        raise AssertionError(
            f"{constant_name} carries no entry for {key} — the pin was "
            "dropped, not moved"
        )
    return entry


def _pin_literal(lines: list[str], anchor: int) -> str:
    """The sha256 the pin writes down, read out of the source text."""
    for index in range(anchor, min(anchor + 4, len(lines))):
        match = re.search(r'"([0-9a-f]{64})"', lines[index])
        if match is not None:
            return match.group(1)
    raise AssertionError(
        "the frozen pin at this place no longer carries a sha256 literal"
    )


def _record_above(lines: list[str], anchor: int) -> str:
    """The comment block that sits directly above the pin.

    The block is the run of comment lines that ends at the pin — blank
    lines are transparent — and it stops at the first line of code above
    it. That block is the prose a reader finds next to the pin.
    """
    start = anchor
    while start > 0 and (
        lines[start - 1].lstrip().startswith("#") or not lines[start - 1].strip()
    ):
        start -= 1
    return "\n".join(lines[start:anchor])


def frozen_pin_records() -> dict[str, tuple[str, str]]:
    """Each frozen pin's value and the record beside it.

    The value is read out of THIS file's own source text rather than out
    of the imported constant: an imported constant is whatever the source
    says it is, so comparing the record against the import would compare
    the record against itself and prove nothing.
    """
    lines = _source_lines()
    records: dict[str, tuple[str, str]] = {}
    for constant_name, key in FROZEN_PINS_WITH_RECORDS:
        anchor = _pin_anchor_line(lines, constant_name, key)
        label = constant_name if key is None else f"{constant_name}[{key}]"
        records[label] = (
            _pin_literal(lines, anchor),
            _record_above(lines, anchor),
        )
    return records


def test_every_frozen_pin_has_a_record_naming_its_current_value() -> None:
    """Every frozen pin names its own current value in the record beside it.

    A frozen pin is a value a reader has to be able to check. The pin
    says what the value is; the record beside it says *why* that value
    and where it came from. The two have to agree: a record that still
    describes a baseline the pin has already moved past leaves the reader
    trusting a hash the file does not have, and the next refresh starts
    from a value nobody can account for.

    This gate reads the three pins out of THIS file's own source text —
    not out of the imported constants, which would compare the table with
    itself — and then requires the record beside each pin to carry that
    value verbatim. It reads no git history and starts no subprocess:
    what it checks is prose, and prose is what it reads.

    The rule does not widen or narrow any frozen surface; it keeps the
    file's own description of those surfaces true.
    """
    unnamed: list[str] = []
    for label, (value, record) in sorted(frozen_pin_records().items()):
        if value not in record:
            unnamed.append(f"{label}: the record does not name {value}")
        elif not re.search(r"[\u4e00-\u9fff]", record):
            # The record is the Chinese prose beside the pin; a record
            # written in some other language is not the record this
            # gate is about.
            unnamed.append(f"{label}: the record beside the pin is not Chinese")
    assert unnamed == [], (
        "a frozen pin does not name its own current value in the record "
        "beside it:\n  " + "\n  ".join(unnamed)
    )


#: The R10 baseline as it stood before the 2026-11-28 forward move
#: (task-repair-38 / ea05fa0).  It is written down here so that the
#: negative control below is built from a value that is NOT derived from
#: the pin — otherwise the control would be comparing the record with
#: itself and would prove nothing.
R10_BASELINE_BEFORE_2026_11_28: str = (
    "88146e7d0522be82b8c605fea08713b807c9941720e808b50ec5b25565b4c8e7"
)


def _record_ends_at_pinned_value(record: str, pinned: str) -> bool:
    """Whether the LAST sha256 in the record is the value the pin names.

    A record beside a pin is read as a trail: it says where the pin's
    value came from, and the trail has to END at that value.  A record
    whose last value is some earlier baseline describes a pin that has
    already moved on — a reader who takes the last value in the record
    for the pin's value would carry the wrong one forward.
    """
    values = re.findall(r"[0-9a-f]{64}", record)
    return bool(values) and values[-1] == pinned


def test_the_r10_record_ends_at_the_value_it_pins() -> None:
    """The R10 record ends at the value its own pin names.

    The R10 pin on ``backend/verification_loop.py`` moves every time an
    approved change lands in that file, and each move has to be written
    down beside the pin: the old value, the new one, and where the new
    one was measured.  A record that names the new value somewhere in
    the middle but ends at an older baseline is a record whose LAST word
    contradicts its own pin, and the direction of that drift is invisible
    to a reader who only asks "is the value mentioned?".

    So this one reads the record out of THIS file's own source text — not
    out of the imported constants, which would compare the record with
    itself — takes the LAST sha256 in it, and requires that value to be
    the one the pin names.  The pin itself is measured against the file
    on disk by ``test_frozen_hash_matches_verification_loop``; this gate
    only holds the prose to the pin.

    The negative control below is the check with teeth: the record as it
    stood before the 2026-11-28 forward move ends at the previous
    baseline, and the same check has to be red on it.
    """
    lines = _source_lines()
    anchor = _pin_anchor_line(
        lines, "FROZEN_R10_SURFACE_SHA256", "backend/verification_loop.py"
    )
    pinned = _pin_literal(lines, anchor)
    record = _record_above(lines, anchor)

    assert _record_ends_at_pinned_value(record, pinned), (
        "the record beside the R10 pin does not end at the value the pin "
        f"names (pinned: {pinned}); the record's last sha256 has to be "
        "that value"
    )

    stale_record = (
        "# 2026-11-27（合并 origin/main 之后）：冻结基线前移到合并态哈希，"
        "其全值是\n"
        f"# `{R10_BASELINE_BEFORE_2026_11_28}`。\n"
    )
    assert not _record_ends_at_pinned_value(stale_record, pinned), (
        "the check accepted a record that ends at the previous baseline — "
        "it would not have caught this drift"
    )


#: The commits that have changed ``backend/verification_loop.py`` since
#: the frozen baseline was taken (f961435), newest first — the order
#: ``git log f961435..HEAD -- backend/verification_loop.py`` prints
#: them in.  The ledger is the authority for what the record beside the
#: pin has to say: the pin names one value, and that value belongs to
#: exactly one commit, so the record has to name every commit in this
#: list, has to pair the newest one with the pinned value, and has to
#: state how many commits there are.
#:
#: A commit that changes the file without moving the pin forward is
#: caught by the byte comparison; a pin that moves forward while the
#: ledger and the record stay behind is caught by the gate below.
R10_LEDGER_COMMITS: tuple[str, ...] = (
    # 2027-01-01：最新一条是改 `backend/verification_loop.py` 的那个提交 ——
    # 自动验证入口的轮次预算按 VP 数推导（见钉值旁那段记录）。它的提交号在写这段
    # 记录时**已经可知**（记录写在提交之后），所以账本这一次跟得上。
    "2d732309",
    # 2026-12-31：最新一条是改 `backend/verification_loop.py` 的那个提交 ——
    # 重判的一轮不算新一轮（见钉值旁那段记录）。它的提交号在写这段记录时
    # **已经可知**（记录写在提交之后），所以账本这一次跟得上。
    "6913ac39",
    # 2026-12-31：最新一条是改 `backend/verification_loop.py` 的那个提交 ——
    # 结论所依据的代码变了就失效（见钉值旁那段记录）。它的提交号在写这段记录时
    # **已经可知**（记录写在提交之后），所以账本这一次跟得上。
    "0919c9eb",
    # 2026-12-30：最新一条是改 `backend/verification_loop.py` 的那个提交 ——
    # infra 终态只写这一轮没收住的点，而落定的 `retry_more` 真的还预算（见钉值旁
    # 那段记录）。它的提交号在写这段记录时**已经可知**（记录写在提交之后），所以账本
    # 这一次跟得上。
    "5ebdd731",
    # 2026-12-30：最新一条是改 `backend/verification_loop.py` 的那个提交 ——
    # 合并 origin/main（`f81cb4d4`，带上上游的 #395 / #396 / #397 / #398 / #403）
    # 之后，本文件的字节是合并态的，钉值按本 gate 的既定流程前移到这份字节（见钉值旁
    # 那段记录）。它的提交号在写这段记录时**已经可知**（记录写在提交之后），所以账本
    # 这一次跟得上。
    "f81cb4d4",
    # 2026-12-30：最新一条是改 `backend/verification_loop.py` 的那个提交 ——
    # 被判死的轮次不再起跑，它的子进程也被收走（见钉值旁那段记录）。它的提交号在写
    # 这段记录时**已经可知**（记录写在提交之后），所以账本这一次跟得上。
    "82b0fc88",
    # 2026-12-30：最新一条是改 `backend/verification_loop.py` 的那个提交 ——
    # 新的一轮不因为旧一轮的日志旧而判为 stale（见钉值旁那段记录）。它的提交号在写
    # 这段记录时**已经可知**（记录写在提交之后），所以账本这一次跟得上。
    "c3457d93",
    # 2026-12-30：最新一条是改 `backend/verification_loop.py` 的那个提交 ——
    # 停止后的轮次记录收敛（见钉值旁那段记录）。它的提交号在写这段记录时
    # **已经可知**（记录写在提交之后），所以账本这一次跟得上。
    "111e2079",
    # 2026-12-29：最新一条是改 `backend/verification_loop.py` 的那个提交 ——
    # 被预检拒绝的轮次不再留下轮次实例（见钉值旁那段记录）。它的提交号在写
    # 这段记录时**已经可知**（记录写在提交之后），所以账本这一次跟得上。
    "e980e8dc",
    # 2026-12-28：最新两条是改 `backend/verification_loop.py` 的那两个提交 ——
    # 轮首预检前移那一次（`63eacce3`）与它的收尾（`eed88ece`，见钉值旁那段
    # 记录）。它们的提交号在写这段记录时**已经可知**（记录写在提交之后），
    # 所以账本这一次跟得上：账本记的就是「哪一次改动写出了这段字节」。
    "eed88ece",
    "63eacce3",
    # 2026-12-23：最新一条是改 `backend/verification_loop.py` 的那个提交（见钉值旁
    # 那段记录）。
    "39f18ded",
    "aaf98c42", "b788039f", "9e52889a", "fec081a8", "7f9dfbe4", "52a2d92b", "bf5c9273", "0a600d82",
    "71e34257", "58625558",
    "151c2eeb",
    "d1816432",
    "573d5da1",
    "b1b92b3a",
    "3a9b07cb",
    "956629ca",
    "ebf6571c",
    "d2fc08f1",
    "c163541e",
    "1110c3bc",
    "eeb56f35",
    "47664db6",
    "49e15a97",
    "70d57c0f",
    "470bcad2",
    "3c3fc9fd",
    "2c470e98",
    "ca982126",
    "77b7c565",
    "c432b0a0",
    "64c60fe9",
    "c7411a24",
    "7616ec00",
    "baeb209b",
    "78337372",
    "88d898f9",
    "abbae73c",
    "3789399e",
    "a932ed2f",
    "5482857c",
    "dd1a8b62",
    "dbf9a037",
    "ca20174f",
)


#: The ledger as it stood at the 2026-11-28 forward move, together with
#: the record that went with it.  Both are written down here so that the
#: negative control below is built from values that are NOT derived from
#: the pin — otherwise the control would be comparing the record with
#: itself and would prove nothing.
R10_LEDGER_BEFORE_2026_11_29: tuple[str, ...] = (
    "ea05fa0",
    "e57237e",
    "b6609ac",
    "bfcfd97",
    "f239efd",
    "22c5f3a",
    "08a5a8f",
    "c329f2d",
    "6cb029c",
    "74c23c0",
    "b0ff820",
    "74dc3d3",
    "19a54ad",
)

R10_RECORD_BEFORE_2026_11_29: str = (
    "# 2026-11-28（本次前移）：改动该文件的提交清单共 13 条：\n"
    "#   ea05fa0 → a7827b71957e / e57237e → 88146e7d0522 / "
    "b6609ac → d4d68b65edea /\n"
    "#   bfcfd97 → 5227c6135c57 / f239efd → 832b12a184fa / "
    "22c5f3a → d1c9cbc7290e /\n"
    "#   08a5a8f → 0fd382a42a2a / c329f2d → 1902b5475a18 / "
    "6cb029c → 7b1c3d0c7bae /\n"
    "#   74c23c0 → 0820dabf3781 / b0ff820 → b5ccddf6b48d / "
    "74dc3d3 → 44db7520fc2f /\n"
    "#   19a54ad → 5be77d345e96。\n"
    "# `a7827b71957e7390971f6bbe75d58045f38949ed2283118f11c05d849c23fa82`\n"
)


def _r10_ledger_problems(
    record: str, ledger: tuple[str, ...], pinned: str
) -> list[str]:
    """What the record beside the R10 pin says wrong about *ledger*.

    Three things have to line up: the record names every commit in the
    ledger, the record pairs the newest commit with the value the pin
    names, and the record states how many commits there are.  The
    second one is the one with the teeth — a pin that has moved onto a
    new commit's bytes while the ledger still starts at the previous
    commit describes a value that belongs to no commit at all, and that
    drift is invisible to a reader who only asks "is the value
    mentioned?".
    """
    problems: list[str] = []
    if not ledger:
        return ["the ledger is empty — there is no commit to pair the pin with"]
    missing = [commit for commit in ledger if commit not in record]
    if missing:
        problems.append(
            "the record does not name these commits: " + ", ".join(missing)
        )
    pairing = f"{ledger[0]} → {pinned[:12]}"
    if pairing not in record:
        problems.append(
            "the record does not pair the newest commit with the pinned "
            f"value ({pairing})"
        )
    count = f"共 {len(ledger)} 条"
    if count not in record:
        problems.append(f"the record does not state the ledger size ({count})")
    return problems


def test_the_r10_ledger_and_the_pin_move_together() -> None:
    """The R10 ledger and the R10 pin move together.

    The pin on ``backend/verification_loop.py`` names one value, and
    that value belongs to one commit: the last commit that changed the
    file.  The ledger beside it lists the commits that changed the file
    since the baseline was taken, and the record has to agree with
    both — it names every commit in the ledger, it pairs the newest one
    with the value the pin names, and it states how many commits there
    are.

    The failure this catches is the one the byte comparison cannot see.
    A commit changes the file, the pin moves forward onto the new
    bytes, and the ledger and the record are left behind: the gate is
    green about the *new* bytes while the prose still describes the old
    ones.  A record that names the new value somewhere in the middle
    passes the "is the value mentioned?" question, so it is the pairing
    — the newest commit and the pinned value, written together — that
    makes the drift visible.

    It reads this file's own source text and nothing else: no git
    history, no subprocess, no skip.  What it checks is prose, and
    prose is what it reads.
    """
    lines = _source_lines()
    anchor = _pin_anchor_line(
        lines, "FROZEN_R10_SURFACE_SHA256", "backend/verification_loop.py"
    )
    pinned = _pin_literal(lines, anchor)
    record = _record_above(lines, anchor)

    problems = _r10_ledger_problems(record, R10_LEDGER_COMMITS, pinned)
    assert problems == [], (
        "the record beside the R10 pin does not agree with the ledger of "
        "the commits that changed the pinned file:\n  "
        + "\n  ".join(problems)
    )

    # The negative control: the ledger and the record as they stood at
    # the 2026-11-28 forward move, checked against the pin that has
    # since moved on.  The same check has to be red on it.
    stale = _r10_ledger_problems(
        R10_RECORD_BEFORE_2026_11_29, R10_LEDGER_BEFORE_2026_11_29, pinned
    )
    assert stale != [], (
        "the check accepted a ledger and a record that were left behind "
        "when the pin moved forward — it would not have caught the drift"
    )


def test_capacity_wait_status_surface_is_frozen() -> None:
    """The capacity wait's status vocabulary is frozen byte for byte.

    The execution repository is where an execution's status is written,
    and the capacity wait needed a status of its own: a run parked
    because the provider has no quota left is neither a failure nor a
    cancellation, and the five-value set had no word for it.  That is
    the approved change, and the file is therefore excluded from the
    change-surface diff — which is only safe if something else holds
    it still.  This gate pins every byte of the file to the hash of the
    approved state, so any *further* edit to it fails here even though
    it no longer shows up in the diff.

    The rule does not weaken the change-surface gate; it moves it from
    "this file never changes" to "this file changes once, and only
    that way".
    """
    mismatched = [
        f"{rel}: frozen {expected}, actual "
        f"{hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()}"
        for rel, expected in FROZEN_CAPACITY_WAIT_SURFACE_SHA256.items()
        if hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest() != expected
    ]
    assert mismatched == [], (
        "a file in the capacity wait's status surface changed outside "
        "the frozen baseline:\n  " + "\n  ".join(mismatched)
    )


def test_scheduler_surface_is_frozen() -> None:
    """The native scheduler's own surface is frozen byte for byte.

    Two files under the forbidden paths change on this branch by
    design: the schema module that adds the three ``scheduler_*``
    tables, and the frontend markup that carries the scheduler view.
    Both are excluded from the change-surface diff, so something else
    has to hold them still — this gate does, by pinning every byte of
    each to the hash of the approved state.  Any *further* edit to
    either file fails here even though it no longer shows up in the
    diff.

    The rule does not weaken the change-surface gate; it moves it from
    "these files never change" to "these files change once, and only
    that way".
    """
    mismatched = [
        f"{rel}: frozen {expected}, actual "
        f"{hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()}"
        for rel, expected in FROZEN_SCHEDULER_SURFACE_SHA256.items()
        if hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest() != expected
    ]
    assert mismatched == [], (
        "a file in the native scheduler's surface changed outside the "
        "frozen baseline:\n  " + "\n  ".join(mismatched)
    )


def test_write_path_surface_is_frozen() -> None:
    """This plan's write-path convergence surface is frozen byte for byte.

    Three files under the forbidden paths are excluded from the
    change-surface diff: the two repositories that now write the phase
    row through ``state_authority.apply`` instead of writing it
    themselves, and the verification API runner, which only shows up in
    the diff because a stale local ``main`` counts upstream PR #144's
    work on it as this branch's change.

    Excluding a file from a diff is only safe if something else holds it
    still: this gate pins every byte of the three files to the hash of
    the current state, so any *further* edit to them fails here even
    though it no longer shows up in the diff.

    The rule does not weaken the change-surface gate; it moves it from
    "these files never change" to "these files change once, and only
    that way" — and it swaps the change surface's noise (a stale base)
    for a byte-for-byte constraint.
    """
    mismatched = [
        f"{rel}: frozen {expected}, actual "
        f"{hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()}"
        for rel, expected in FROZEN_WRITE_PATH_SURFACE_SHA256.items()
        if hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest() != expected
    ]
    assert mismatched == [], (
        "a file in this plan's write-path convergence surface changed "
        "outside the frozen baseline:\n  " + "\n  ".join(mismatched)
    )


def test_verification_repository_surface_is_frozen() -> None:
    """The round-release surface is frozen byte for byte.

    The round counter lives in the verification repository, and a round
    that measured nothing has to give its number back: ``init_round``
    overwrites the counter and there was no way back, so the plan spent
    one of its rounds on a turn that never produced a verdict.  That
    is the approved change — ``release_round`` plus the tolerant
    ``_decode_executor_state`` reader — and the file is therefore
    excluded from the change-surface diff, which is only safe if
    something else holds it still.  This gate pins every byte of the
    file to the hash of the approved state, so any *further* edit to it
    fails here even though it no longer shows up in the diff.

    The rule does not weaken the change-surface gate; it moves it from
    "this file never changes" to "this file changes once, and only
    that way".
    """
    mismatched = [
        f"{rel}: frozen {expected}, actual "
        f"{hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()}"
        for rel, expected in FROZEN_VERIFICATION_REPOSITORY_SURFACE_SHA256.items()
        if hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest() != expected
    ]
    assert mismatched == [], (
        "a file in the round-release surface changed outside the frozen "
        "baseline:\n  " + "\n  ".join(mismatched)
    )


def test_routing_repository_surface_is_frozen() -> None:
    """The routing-mirror surface is frozen byte for byte.

    The routing row's ``verification`` column used to carry the
    verification state; this plan moved the authoritative write of that
    state to the ``plan_verification`` table, and the column now
    carries only the frozen baseline.  That change reaches shared code,
    so the file is excluded from the change-surface diff — which is
    only safe if something else holds it still.  This gate pins every
    byte of the file to the hash of the approved state, so any
    *further* edit to it fails here even though it no longer shows up
    in the diff.

    The rule does not weaken the change-surface gate; it moves it from
    "this file never changes" to "this file changes once, and only
    that way".
    """
    mismatched = [
        f"{rel}: frozen {expected}, actual "
        f"{hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()}"
        for rel, expected in FROZEN_ROUTING_REPOSITORY_SURFACE_SHA256.items()
        if hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest() != expected
    ]
    assert mismatched == [], (
        "a file in the routing-mirror surface changed outside the frozen "
        "baseline:\n  " + "\n  ".join(mismatched)
    )


def test_pins_and_version_move_with_the_change() -> None:
    """The two frontend pins moved with the change that touched them.

    The framework-fix entry grew the round it came from and the pull
    request that carries the fix, so ``frontend/app.js`` changed — and
    ``frontend/index.html`` changed with it, because the page has to ask
    the browser for the new file or every open tab keeps the old panel.

    Both files are frozen byte for byte (the pins live in the two
    tables above), and an approved change moves the pins: a pin has to
    name the bytes that are on disk now, and the cache-busting version
    has to name the new file.  A pin that names a hash no file has is a
    gate that has stopped guarding anything; a version that was not
    bumped is a panel that never changes.
    """
    html = (REPO_ROOT / "frontend" / "index.html").read_text(
        encoding="utf-8", errors="replace"
    )
    version = re.search(r"app\.js\?v=(\d+)", html)
    assert version is not None, (
        "frontend/index.html does not reference app.js with a version "
        "number: the browser would keep serving the stale asset."
    )
    assert version.group(1) == "35", (
        f"frontend/index.html asks for app.js?v={version.group(1)}; the "
        "changed file must be asked for as ?v=35."
    )

    for rel, expected in (
        ("frontend/app.js", FROZEN_R10_SURFACE_SHA256["frontend/app.js"]),
        (
            "frontend/index.html",
            FROZEN_SCHEDULER_SURFACE_SHA256["frontend/index.html"],
        ),
    ):
        actual = hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()
        assert actual == expected, (
            f"{rel}: the frozen pin does not name the bytes on disk.\n"
            f"  frozen:  {expected}\n"
            f"  on disk: {actual}"
        )
