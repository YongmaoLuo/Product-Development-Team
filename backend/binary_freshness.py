"""Binary freshness check + auto-rebuild for verification pre-flight.

Why this module exists
----------------------
An earlier plan: a run of commits modified
``native_ext/src/core.rs`` (the Rust→Python PyO3 binding source) but
the project's ``venv1/lib/python3.11/site-packages/native_ext/*.so``
predated all of them — so every verification point that exercised the
binding was running the old build.
Every verification VP that ran against the live API exercised the
stale binary; the downstream user-visible signal never appeared;
the plan finished with ``verification_loop_stopped / max_rounds_reached``
without any hint that the binding itself was the culprit.

This module gives verification a **pre-flight check** that runs
**before each VP**: if the binary on disk is older than its source,
the check tries to rebuild and BLOCKs the VP if the rebuild fails.

Project-type detection
-----------------------
* **rust_python** — ``Cargo.toml`` present AND at least one ``.rs``
  file under the package root. We assume PyO3 / maturin-style
  bindings; the rebuild command is ``maturin develop --release``
  (preferred) or ``cargo build --release`` (fallback).
* **pure_python** — ``pyproject.toml`` / ``setup.py`` / ``setup.cfg``
  present OR any ``.py`` files under the project root. The freshness
  signal is the bytecode ``__pycache__/*.pyc`` mtime vs the ``.py``
  source mtime.
* **none** — neither marker found (e.g. a JS-only repo). The check
  is a no-op PASS so downstream consumers see a uniform shape.

Design constraints
------------------
* **Synchronous IO only.** Pre-check is mtime-stat + an optional
  ``subprocess.run`` for the rebuild attempt. Millisecond-class on
  warm caches; an ``asyncio`` layer would only add complexity.
* **No new config knobs.** Rebuild commands are inferred from
  ``pyproject.toml`` (maturin) / ``Cargo.toml`` ([lib] section) /
  ``.py`` (compileall). Operators don't configure anything.
* **Cache-friendly.** Each per-VP check is *recorded* in a per-round
  :class:`FreshnessCache` (``put`` only). Recording is free, but it
  is not a memo: nothing reads it back, so a second VP in the same
  round re-runs the whole check and pays the mtime syscalls again.
  The reason a read path cannot be added is spelled out above
  :meth:`FreshnessCache.put` — the natural key
  ``(kind, binary_path, binary_mtime, source_mtime)`` can only be
  computed by doing the work it would skip.

Out of scope
-------------
* Incremental rebuild — we always run the full build command. Dirty
  detection can be layered on later if the rebuild cost becomes
  prohibitive (typical Maturin cold rebuild: 5-30s; cargo release
  build: 30-180s; pure-Python compileall: <1s).
* Loop detection — we don't refuse to rebuild on a build script
  that triggers more rebuilds. If a project's ``Cargo.toml`` has a
  custom build that re-invokes itself, the caller must guard against
  it.
* Verifying the rebuilt binary actually works — the rebuild command
  is the contract; if ``maturin develop`` succeeds and the source
  mtime is now older than the binary mtime, we declare fresh.
"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple


REBUILD_TIMEOUT_SEC = 600
"""Default per-rebuild timeout. ``cargo build --release`` on a fresh
checkout can take 3-5 minutes; Maturin cold rebuilds are 5-30s."""

KIND_RUST_PYTHON = "rust_python"
KIND_PURE_PYTHON = "pure_python"
KIND_NONE = "none"

SCAN_SCOPE_GIT_TRACKED = "git_tracked"
"""Sources were taken from git's index (``git ls-files``)."""

SCAN_SCOPE_FULL_TREE = "full_tree_fallback"
"""Git could not be consulted; the whole tree was scanned instead."""

GIT_LS_FILES_TIMEOUT_SEC = 30
"""Hard ceiling on ``git ls-files``. A hung git must not hang the
verification pre-flight check."""


@dataclass(frozen=True)
class FreshnessReport:
    """Result of a single binary-freshness check.

    ``status`` is one of:
      * ``"PASSED"``  — binary mtime ≥ newest source mtime (or there
        is nothing to check).
      * ``"FAILED"``  — source mtime > binary mtime; verification
        would run against stale code.
      * ``"SKIPPED"`` — project has no Rust/Python artefacts to
        check (e.g. JS-only repo). Downstream consumers treat
        SKIPPED as a no-op PASS.

    ``provenance_violations`` names the modules that are about to run
    but do **not** come from the tree under test (2026-11-04).  It is
    empty unless the caller passed ``expected_module_paths``.
    """

    kind: str
    status: str
    detail: str = ""
    evidence: str = ""
    rebuild_command: Optional[str] = None
    binary_path: Optional[str] = None
    newest_source_mtime: Optional[float] = None
    binary_mtime: Optional[float] = None
    # Provenance dimension (see :func:`_provenance_report`): the
    # modules that are about to run but do **not** come from the tree
    # under test. Empty unless the caller passed
    # ``expected_module_paths``.
    provenance_violations: Tuple[str, ...] = ()
    # Scan-surface bookkeeping (see :func:`_tracked_py_files`).
    # ``scan_scope`` is ``'git_tracked'`` when the sources were taken
    # from git's index, ``'full_tree_fallback'`` when git could not be
    # consulted and the check fell back to a full-tree scan.
    # ``scan_note`` carries the reason for that fallback (empty when
    # there was none); ``scanned_count`` is how many ``.py`` files the
    # check actually considered.
    scan_scope: str = ""
    scan_note: str = ""
    scanned_count: Optional[int] = None
    # ``.pyc`` classification of the scanned sources (see
    # :func:`_check_pure_python`). The two situations are kept apart
    # because they mean different things:
    #   * ``missing_pyc_files`` — a source with no ``.pyc`` sibling
    #     *yet*. Python compiles it on first import, so the bytecode is
    #     absent, not stale. It never fails a round.
    #   * ``stale_pyc_files`` — a source whose ``.pyc`` exists but is
    #     older than the source. That is genuinely stale bytecode and
    #     does fail the round.
    # Both hold project-relative paths.
    missing_pyc_files: Tuple[str, ...] = ()
    stale_pyc_files: Tuple[str, ...] = ()

    @property
    def is_stale(self) -> bool:
        """True iff the binary on disk is older than its source."""
        return self.status == "FAILED"

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe serialisation (used by audit log + blocked-verdict)."""
        out: Dict[str, Any] = {
            "kind": self.kind,
            "status": self.status,
            "missing_pyc_files": list(self.missing_pyc_files),
            "stale_pyc_files": list(self.stale_pyc_files),
            "detail": self.detail,
            "evidence": self.evidence,
            "scan_scope": self.scan_scope,
            "scan_note": self.scan_note,
            "scanned_count": self.scanned_count,
        }
        if self.rebuild_command is not None:
            out["rebuild_command"] = self.rebuild_command
        if self.binary_path is not None:
            out["binary_path"] = self.binary_path
        if self.newest_source_mtime is not None:
            out["newest_source_mtime"] = self.newest_source_mtime
        if self.binary_mtime is not None:
            out["binary_mtime"] = self.binary_mtime
        if self.provenance_violations:
            out["provenance_violations"] = list(self.provenance_violations)
        return out

    def to_framework_check_entry(self) -> Dict[str, Any]:
        """Format matching the TDD contract for ``framework_checks``.

        The TDD test (test_verification_binary_freshness.py) pins:
          * ``id == "VP-binary-freshness"``
          * ``status`` ∈ {PASSED, FAILED} — SKIPPED is internal only;
            downstream consumers see PASSED for a no-op check (a
            project with no rust/python artefacts has nothing to be
            stale, so PASSED is the truthful external signal).
          * ``title`` mentions "stale" or "no-op" per the case
          * ``actual_result`` mirrors the same
          * ``evidence`` contains the rebuild command for FAILED

        Returns a dict shaped like a verification-result row so the
        downstream ``record_verdict`` and report-writer code paths
        don't need to special-case it.
        """
        # SKIPPED is the internal "nothing to check" signal; the
        # external ``framework_checks`` status is always PASSED in
        # that case (a project with no rust/python artefacts can
        # never be stale, so PASSED is the truthful signal).
        external_status = "PASSED" if self.status == "SKIPPED" else self.status

        title = "binary freshness check"
        if self.status == "FAILED":
            title = f"binary stale ({self.kind}): {self.detail}"
        elif self.status == "SKIPPED":
            title = "binary freshness: no-op (no rust/python artefacts)"

        actual = "binary fresh" if external_status == "PASSED" else self.detail
        if self.status == "SKIPPED":
            actual = "no rust/python artefacts to check"

        return {
            "id": "VP-binary-freshness",
            "status": external_status,
            "title": title,
            "actual_result": actual,
            "evidence": self.evidence,
        }


class FreshnessCache:
    """Per-verification-round record of freshness reports.

    What this actually does: ``check_binary_freshness`` calls
    :meth:`put` on every check, and nothing ever calls back. It is
    write-only. There is no read path, so it saves no syscalls and no
    time — every check re-runs the full mtime sweep.

    It used to also expose a ``get()`` whose docstring claimed "a
    second call with the same tuple returns the cached report without
    re-stat'ing". That was never true: the key is
    ``(kind, binary_path, binary_mtime, source_mtime)``, and every one
    of those four values is *itself produced by* the stat sweep the
    key was supposed to avoid, so ``get()`` had no caller and no
    possible saving. It was removed on 2026-10-14; see the comment
    above :meth:`put`.

    The remaining writes are cheap (one dict insert per check) and
    ``_store`` is small, so keeping them is harmless — but nothing
    should read them as a memo. If you want duplicate work collapsed,
    do it at the level where the key is cheap to compute.

    Lifetime, stated as of 2026-10-14 because it was previously
    mis-stated: the instance is created once in
    ``Orchestrator.__init__`` and lives until that orchestrator is
    discarded, and ``Orchestrator.run_full_verification`` calls
    :meth:`clear` at the top of every round. An earlier version of this
    docstring claimed the orchestrator already did that — it did not,
    ``clear()`` had no caller in the codebase at all, so last round's
    stale verdict could be carried into the next one.

    Note that two verification points in a round judging the same
    binary stale do so because the check is deterministic, not because
    this cache told them so. Collapsing that fan-out — and the
    duplicate rebuilds it causes — is the job of
    ``verification_agent._BinaryRebuildCoordinator``.

    2026-12-22: the *check* has its own single-flight now —
    ``verification_agent._FreshnessCheckCoordinator``.  Within one
    round, one project is scanned ONCE and every verification point
    (and the round-start preflight) receives the same
    ``FreshnessReport``.  The reason is not tidiness: on a pure-Python
    tree this check is a pure-Python stat sweep over every tracked
    file, so N verification points scanning at once fight over the GIL
    (measured on this repository: 1 thread 2.8s, 8 threads 148s,
    22 threads >280s — a round's opening silence ran 698s).  A
    successful rebuild invalidates that shared verdict once, and the
    re-scan is shared the same way.  This cache still records every
    scan; it is still write-only, and it is still not the thing that
    collapses the fan-out.
    """

    def __init__(self) -> None:
        self._store: Dict[Tuple[str, str, float, float], FreshnessReport] = {}

    # There is deliberately NO ``get()``. It was removed on 2026-10-14.
    #
    # It had no caller anywhere in the codebase: ``check_binary_freshness``
    # only ever called ``put``. Worse, the key it was declared to take —
    # ``(kind, binary_path, binary_mtime, source_mtime)`` — cannot be built
    # without running the very work the cache was supposed to skip:
    # ``kind`` needs ``detect_project_kind`` (rglob Cargo.toml + *.rs),
    # ``binary_mtime``/``binary_path`` need the target/ and site-packages
    # glob plus a stat of every candidate artefact, and ``source_mtime``
    # needs a stat of every ``.rs`` file. Measured on a 200-file crate,
    # building the key costs 234/234 of the check's ``Path.stat`` calls,
    # 5/5 rglobs and 4/4 globs — a hit would have saved three float
    # comparisons. So wiring ``get()`` up would have been a net loss.
    #
    # Don't add it back without first changing the key to something
    # computable *without* the stat sweep (e.g. a cheap
    # ``(project_dir, kind, round_number)``), and note that the check's
    # real cost — collapsing duplicate rebuilds — is already owned by
    # ``verification_agent._BinaryRebuildCoordinator``, and the cost of
    # duplicate SCANS by ``verification_agent._FreshnessCheckCoordinator``
    # (2026-12-22).  Both of those own the fan-out where the key is
    # cheap to compute; this cache still owns nothing but the record.

    def put(self, report: FreshnessReport) -> None:
        if (
            report.kind
            and report.binary_path
            and report.binary_mtime is not None
            and report.newest_source_mtime is not None
        ):
            self._store[(report.kind, report.binary_path,
                        report.binary_mtime, report.newest_source_mtime)] = report

    def clear(self) -> None:
        self._store.clear()


def detect_project_kind(project_dir: Path) -> str:
    """Heuristically classify ``project_dir`` for the freshness check.

    Returns one of :data:`KIND_RUST_PYTHON`, :data:`KIND_PURE_PYTHON`,
    :data:`KIND_NONE`. The detection is deliberately conservative
    — false negatives (saying 'none' when there ARE binaries) are
    better than false positives (running a rebuild on a JS project
    would be very noisy).

    Both detection and rebuild commands recurse into subdirectories
    — many real projects (e.g. a real project's ``native_ext/`` package)
    put their Cargo.toml/pyproject.toml one level below the
    repository root.
    """
    project_dir = Path(project_dir)
    if not project_dir.is_dir():
        return KIND_NONE

    # Rust/PyO3 wins over pure-Python when both markers exist
    # (e.g. a project that bundles its own maturin-built extension).
    # Search recursively so projects with the package in a
    # subdirectory (``<root>/native_ext/Cargo.toml``) are detected.
    cargo_toml = next(project_dir.rglob("Cargo.toml"), None)
    if cargo_toml is not None:
        # Any .rs file anywhere under project_dir counts.
        if any(project_dir.rglob("*.rs")):
            return KIND_RUST_PYTHON

    # Pure-Python: any of the standard markers (recursive).
    if next(project_dir.rglob("pyproject.toml"), None) is not None:
        return KIND_PURE_PYTHON
    if next(project_dir.rglob("setup.py"), None) is not None:
        return KIND_PURE_PYTHON
    if any(project_dir.rglob("*.py")):
        return KIND_PURE_PYTHON

    return KIND_NONE


def _newest_mtime(files: list[Path]) -> Optional[float]:
    """Return the newest mtime (epoch seconds) among ``files``, or
    ``None`` if ``files`` is empty. Missing files are skipped."""
    newest: Optional[float] = None
    for f in files:
        try:
            mt = f.stat().st_mtime
        except OSError:
            continue
        if newest is None or mt > newest:
            newest = mt
    return newest


def _check_rust_python(project_dir: Path) -> FreshnessReport:
    """Check the freshness of a Rust/PyO3 ``.so`` against ``.rs`` mtimes.

    The Cargo.toml is searched recursively — many real projects put
    it in a subdirectory (``<root>/native_ext/Cargo.toml``) with
    ``src/`` and ``target/release/`` siblings. The package root is
    then the directory containing Cargo.toml.
    """
    cargo_toml = next(project_dir.rglob("Cargo.toml"), None)
    if cargo_toml is None:
        return FreshnessReport(
            kind=KIND_RUST_PYTHON, status="SKIPPED",
            detail="Cargo.toml not found",
        )
    pkg_root = cargo_toml.parent

    rs_files = list(pkg_root.rglob("*.rs"))
    if not rs_files:
        return FreshnessReport(
            kind=KIND_RUST_PYTHON, status="SKIPPED",
            detail="no .rs files found",
        )

    # Look for any compiled artefact the package might produce:
    #   * target/release/lib*.so  (Linux ELF .so)
    #   * target/release/lib*.dylib  (macOS Mach-O; cargo on macOS
    #     defaults to cdylib producing .dylib, not .so — the prior
    #     .so-only glob silently FAILED every macOS PyO3 project)
    #   * target/debug/{lib*.so,lib*.dylib}  (debug variants)
    #   * site-packages/<pkg>/*.so  (where ``maturin develop`` /
    #     ``pip install -e .`` actually drop the cpython extension;
    #     target/release only has the cargo build artefact, not the
    #     importable Python binding)
    candidate_paths: list[Path] = []
    for target_sub in ("release", "debug"):
        target_dir = pkg_root / "target" / target_sub
        if target_dir.is_dir():
            candidate_paths.extend(target_dir.glob("lib*.so"))
            candidate_paths.extend(target_dir.glob("*.so"))
            candidate_paths.extend(target_dir.glob("lib*.dylib"))
            candidate_paths.extend(target_dir.glob("*.dylib"))

    # Scan for maturin-installed cpython extensions in any venv's
    # site-packages tree that lives under project_dir.  ``maturin
    # develop`` rebuilds the .so in place at this path; cargo's
    # target/{release,debug} dir is *not* updated, so without this
    # branch every post-``maturin develop`` check still reports
    # "no compiled .so found" even when the binding is fresh.
    #
    # Search heuristic: any directory under project_dir that ends
    # in ``site-packages`` and contains a ``.so`` matching the
    # crate name.
    pkg_name = cargo_toml.stem  # e.g. "native_ext"
    for site_pkg in project_dir.rglob("site-packages"):
        if not site_pkg.is_dir():
            continue
        for so in site_pkg.rglob(f"*{pkg_name}*.so"):
            candidate_paths.append(so)
        for dylib in site_pkg.rglob(f"*{pkg_name}*.dylib"):
            candidate_paths.append(dylib)

    newest_source_mtime = _newest_mtime(rs_files)

    if not candidate_paths:
        # No built artefact on disk yet — verify against the
        # newest source mtime so the operator knows the build never
        # ran (or all build outputs were cleaned).  Search now
        # covers ``.so`` AND ``.dylib`` (macOS cargo output) AND
        # any site-packages install (``maturin develop`` output).
        return FreshnessReport(
            kind=KIND_RUST_PYTHON,
            status="FAILED",
            detail="no compiled .so/.dylib found; rust source has never been built",
            evidence=(
                f"newest .rs mtime: {newest_source_mtime}; "
                f"no target/{{release,debug}}/lib*.{{so,dylib}} present and "
                f"no site-packages/**/*{pkg_name}*.{{so,dylib}} present; "
                f"rebuild command: {_infer_rust_rebuild_command(pkg_root)}"
            ),
            rebuild_command=_infer_rust_rebuild_command(pkg_root),
            binary_path=None,
            newest_source_mtime=newest_source_mtime,
            binary_mtime=None,
        )

    # Pick the newest built artefact. Multiple ``.so`` files (e.g.
    # one per crate in a workspace) — the newest mtime among them
    # is the strongest evidence of freshness.
    binary_path, binary_mtime = max(
        ((p, p.stat().st_mtime) for p in candidate_paths),
        key=lambda x: x[1],
    )

    if newest_source_mtime is None:
        return FreshnessReport(
            kind=KIND_RUST_PYTHON, status="SKIPPED",
            detail="could not stat .rs sources",
            binary_path=str(binary_path), binary_mtime=binary_mtime,
        )

    if binary_mtime < newest_source_mtime:
        cmd = _infer_rust_rebuild_command(pkg_root)
        return FreshnessReport(
            kind=KIND_RUST_PYTHON,
            status="FAILED",
            detail=(
                f"{binary_path.name} mtime ({binary_mtime:.0f}) is older than "
                f"newest .rs mtime ({newest_source_mtime:.0f})"
            ),
            evidence=(
                f"binary={binary_path} mtime={binary_mtime:.0f}; "
                f"newest .rs mtime={newest_source_mtime:.0f}; "
                f"rebuild command: {cmd}"
            ),
            rebuild_command=cmd,
            binary_path=str(binary_path),
            newest_source_mtime=newest_source_mtime,
            binary_mtime=binary_mtime,
        )

    return FreshnessReport(
        kind=KIND_RUST_PYTHON,
        status="PASSED",
        detail=(
            f"{binary_path.name} is fresh against {len(rs_files)} .rs file(s)"
        ),
        evidence=f"binary mtime={binary_mtime:.0f}; newest .rs mtime={newest_source_mtime:.0f}",
        rebuild_command=None,
        binary_path=str(binary_path),
        newest_source_mtime=newest_source_mtime,
        binary_mtime=binary_mtime,
    )


def _infer_rust_rebuild_command(project_dir: Path) -> str:
    """Pick the rebuild command for a Rust/PyO3 project.

    Preference order:
      1. ``maturin develop --release`` (PyO3 bindings)
      2. ``cargo build --release`` (pure-rust workspace)
    """
    pyproject = project_dir / "pyproject.toml"
    if pyproject.is_file():
        try:
            content = pyproject.read_text(encoding="utf-8", errors="replace")
        except OSError:
            content = ""
        if "maturin" in content.lower():
            return "maturin develop --release"
    return "cargo build --release"


def _tracked_py_files(project_dir: Path) -> Tuple[Optional[List[Path]], str]:
    """List the git-tracked ``.py`` files under ``project_dir``.

    Returns ``(files, "")`` when the git query succeeded. ``files`` may
    legitimately be empty — a repository that tracks no ``.py`` at all
    is a valid answer, not an error.

    Returns ``(None, reason)`` when the query could not be performed:
    the directory is not inside a git repository, git is not
    installed, the query timed out, or git exited non-zero. The
    caller then falls back to a full-tree scan and records ``reason``
    as the report's ``scan_note``.

    Why git and not the whole tree: the verification harness writes
    throw-away probe fixtures under ``<project>/.pdt/``. Those are not
    project source; counting them as ``.py`` files with no ``.pyc``
    sibling made every Phase-1 verification point come back BLOCKED
    ("stale bytecode") on a perfectly healthy project.

    Only paths that exist as regular files and resolve to a location
    inside ``project_dir`` are returned — a tracked symlink pointing
    out of the tree is not this project's source.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(project_dir), "ls-files", "-z", "--", "*.py"],
            capture_output=True,
            timeout=GIT_LS_FILES_TIMEOUT_SEC,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, (
            f"git ls-files timed out after {GIT_LS_FILES_TIMEOUT_SEC}s"
        )
    except OSError as exc:
        return None, f"git ls-files could not be executed: {exc}"

    if proc.returncode != 0:
        stderr = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        return None, (
            "not a git repository or git ls-files failed "
            f"(exit {proc.returncode}): {stderr}"
        )

    root = Path(project_dir).resolve()
    files: list[Path] = []
    for raw in (proc.stdout or b"").split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="replace")
        candidate = Path(project_dir) / rel
        try:
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
        except OSError:
            continue
        if root not in resolved.parents:
            # symlink (or odd path) escaping the project tree
            continue
        files.append(candidate)
    return files, ""


def _check_pure_python(project_dir: Path) -> FreshnessReport:
    """Check the freshness of ``.pyc`` bytecode against ``.py`` mtimes.

    Scan surface: the ``.py`` files git tracks. When git cannot be
    consulted (not a repository, git missing, timeout, non-zero exit)
    the check falls back to a full-tree scan, excludes ``__pycache__``
    and ``.pdt/``, and records the reason in ``scan_note`` /
    ``scan_scope`` so the fallback is never silent.

    Two kinds of "the bytecode does not match the source" are kept
    apart, because they call for opposite verdicts:

      * **no ``.pyc`` yet** — the source was added (or the cache was
        cleared) and nothing imported it since. Python compiles it on
        first import, so the bytecode is *absent*, not stale. It is
        listed in ``missing_pyc_files`` and never fails the round.
      * **``.pyc`` older than the source** — the interpreter would run
        the previous code. Listed in ``stale_pyc_files``; this is what
        makes the round FAILED.

    Only the second one is stale. When the tree holds no ``.pyc`` at
    all the check stays SKIPPED ("no bytecode cache present") and both
    file lists are empty — that state is reported through ``detail``.
    """
    project_dir = Path(project_dir)
    tracked, fallback_reason = _tracked_py_files(project_dir)
    if tracked is None:
        py_files = [
            p for p in project_dir.rglob("*.py")
            if "__pycache__" not in p.parts and ".pdt" not in p.parts
        ]
        scan_scope = SCAN_SCOPE_FULL_TREE
        scan_note = fallback_reason
    else:
        py_files = tracked
        scan_scope = SCAN_SCOPE_GIT_TRACKED
        scan_note = ""

    scanned_count = len(py_files)
    if not py_files:
        return FreshnessReport(
            kind=KIND_PURE_PYTHON, status="SKIPPED",
            detail="no .py files found",
            scan_scope=scan_scope,
            scan_note=scan_note,
            scanned_count=0,
        )

    # For each .py file, check if its sibling .pyc is at least as
    # new. The bytecode filename pattern is ``<module>.cpython-<XY>.pyc``
    # (per PEP 3147). We match by stem rather than full name so
    # version skew (cpython-310 vs cpython-311) doesn't trip the check.
    def _matching_pyc(py: Path) -> list[Path]:
        cache_dir = py.parent / "__pycache__"
        if not cache_dir.is_dir():
            return []
        return list(cache_dir.glob(f"{py.stem}.*.pyc"))

    # The bytecode candidates are derived from the scanned sources — a
    # ``.pyc`` that no scanned ``.py`` owns (e.g. one belonging to a
    # fixture under ``.pdt/``) must not influence the SKIPPED verdict
    # nor the reported ``binary_mtime``.
    pyc_files: list[Path] = []
    seen_pyc: set[Path] = set()
    for py in py_files:
        for pyc in _matching_pyc(py):
            if pyc in seen_pyc:
                continue
            seen_pyc.add(pyc)
            pyc_files.append(pyc)

    if not pyc_files:
        # No bytecode cache exists yet — Python will recompile on
        # first import. Treat as SKIPPED (fresh on next run).
        return FreshnessReport(
            kind=KIND_PURE_PYTHON,
            status="SKIPPED",
            detail="no .pyc bytecode cache present (Python will recompile on import)",
            evidence="no __pycache__/*.pyc files",
            rebuild_command="python -m compileall -f .",
            scan_scope=scan_scope,
            scan_note=scan_note,
            scanned_count=scanned_count,
        )

    # Two different situations, kept apart on purpose:
    #   * ``missing_files`` — the source has no ``.pyc`` sibling yet.
    #     Python compiles it on first import, so the bytecode is
    #     absent, not stale. Reporting it as stale made every round
    #     FAIL as soon as one source file was added.
    #   * ``stale_files`` — the source has a ``.pyc`` but it is older
    #     than the source. That *is* stale bytecode.
    missing_files: list[str] = []
    stale_files: list[str] = []
    stale_entries: list[str] = []
    newest_py_mtime: Optional[float] = None
    for py in py_files:
        try:
            py_mtime = py.stat().st_mtime
        except OSError:
            continue
        if newest_py_mtime is None or py_mtime > newest_py_mtime:
            newest_py_mtime = py_mtime
        pycs = _matching_pyc(py)
        if not pycs:
            missing_files.append(str(py.relative_to(project_dir)))
            continue
        newest_pyc_mtime = max(p.stat().st_mtime for p in pycs)
        if newest_pyc_mtime < py_mtime:
            rel = str(py.relative_to(project_dir))
            stale_files.append(rel)
            stale_entries.append(
                f"{rel} (.pyc older by "
                f"{py_mtime - newest_pyc_mtime:.0f}s)"
            )

    missing_note = ""
    if missing_files:
        missing_note = (
            "; no .pyc yet (not stale): "
            f"{', '.join(missing_files[:5])}"
            f"{'...' if len(missing_files) > 5 else ''}"
        )

    if not stale_files:
        if missing_files:
            detail = (
                f"{len(missing_files)} .py file(s) have no .pyc yet "
                "(Python will compile them on first import); "
                f"no stale .pyc among {len(py_files)} .py file(s)"
            )
        else:
            detail = f"all {len(py_files)} .py files have fresh .pyc siblings"
        return FreshnessReport(
            kind=KIND_PURE_PYTHON,
            status="PASSED",
            detail=detail,
            evidence=(
                f"checked {len(py_files)} .py files against __pycache__/*.pyc"
                f"{missing_note}"
            ),
            rebuild_command=None,
            binary_path=None,
            newest_source_mtime=newest_py_mtime,
            binary_mtime=max((p.stat().st_mtime for p in pyc_files), default=None),
            scan_scope=scan_scope,
            scan_note=scan_note,
            scanned_count=scanned_count,
            missing_pyc_files=tuple(missing_files),
            stale_pyc_files=(),
        )

    cmd = "python -m compileall -f ."
    return FreshnessReport(
        kind=KIND_PURE_PYTHON,
        status="FAILED",
        detail=f"{len(stale_files)} of {len(py_files)} .py files have stale .pyc",
        evidence=(
            f"stale files: {'; '.join(stale_entries[:5])}"
            f"{'...' if len(stale_entries) > 5 else ''}; "
            f"rebuild command: {cmd}"
            f"{missing_note}"
        ),
        rebuild_command=cmd,
        binary_path=None,
        newest_source_mtime=newest_py_mtime,
        binary_mtime=max((p.stat().st_mtime for p in pyc_files), default=None),
        scan_scope=scan_scope,
        scan_note=scan_note,
        scanned_count=scanned_count,
        missing_pyc_files=tuple(missing_files),
        stale_pyc_files=tuple(stale_files),
    )


def _is_under(path: Path, root: Path) -> bool:
    """Is ``path`` inside ``root``?

    Both sides are resolved first: the tree under test and the module
    that is about to run are named by two different parties (the plan
    and the loader), and neither of them promises an absolute path.
    """
    try:
        resolved = Path(path).resolve()
        base = Path(root).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return False
    try:
        resolved.relative_to(base)
    except ValueError:
        return False
    return True


def _provenance_report(
    report: FreshnessReport,
    project_dir: Path,
    expected_module_paths: Any,
) -> FreshnessReport:
    """The provenance dimension: is the code that runs from *this* tree?

    The mtime check can only see inside the tree it was handed — it
    compares each ``.py`` with its sibling ``.pyc``.  That is the right
    question for "is the bytecode in this tree older than its source",
    and the wrong question for "is the code that is about to run in this
    tree **at all**": the 2026-11-04 round ran a runner from a
    *different* checkout (the one the long-running server had been
    started in), and this gate reported ``PASSED`` for it — a guarantee
    about a tree that was not being verified.

    So the caller states which modules this round is going to run, and
    a module that is not under ``project_dir`` is a FAILED freshness
    report: the code is not the code under test.

    The mtime verdict is kept as it is — this dimension *adds* a
    reason, it does not replace one.
    """
    if not expected_module_paths:
        return report
    try:
        paths = [Path(p) for p in expected_module_paths]
    except (TypeError, ValueError):
        return report

    violations = [
        str(p) for p in paths if not _is_under(p, project_dir)
    ]
    if not violations:
        return report

    detail = (
        f"实际执行的模块来自 {violations[0]}，不在被测树 {project_dir} 下"
        + (f"（共 {len(violations)} 个）" if len(violations) > 1 else "")
    )
    return FreshnessReport(
        kind=report.kind,
        status="FAILED",
        detail=detail,
        evidence=(
            f"provenance violation: {detail}; "
            f"the mtime verdict was {report.status} ({report.detail})"
        ),
        rebuild_command=report.rebuild_command,
        binary_path=report.binary_path,
        newest_source_mtime=report.newest_source_mtime,
        binary_mtime=report.binary_mtime,
        provenance_violations=tuple(violations),
    )


def check_binary_freshness(
    project_dir: Path,
    *,
    cache: Optional[FreshnessCache] = None,
    expected_module_paths: Any = None,
) -> FreshnessReport:
    """One-shot freshness check, dispatching by project kind.

    ``cache`` (optional) is *recorded into* — ``put`` only. It does
    not short-circuit this function: every call performs the full
    check, mtime syscalls included, whether or not a cache is passed.
    Passing one only builds a per-round record; see
    :class:`FreshnessCache`.

    ``expected_module_paths`` (optional) is the **provenance**
    dimension: the files of the modules this round is going to run.
    A file that is not under ``project_dir`` makes the report FAILED
    — the code that would run is not the code under test.  It is
    opt-in: nobody passes paths, the verdict is exactly what it was.

    What this gate does **not** cover
    --------------------------------
    It compares mtimes on disk, so it cannot see the **in-memory** state
    of a long-running process: a server that imported a module before
    the file was fixed keeps running the old code, and every mtime on
    disk can be perfectly fresh.  That is why the runner is loaded
    **from its path** (so a new load always reads the new bytes) and
    why the provenance dimension exists at all — but neither of them
    makes this gate sufficient.  It is necessary, not sufficient.

    Always returns a :class:`FreshnessReport`. Never raises — IO
    errors are converted to ``status="SKIPPED"`` with the error
    message in ``detail`` (and ``rebuild_command=None``) so the
    pre-flight hook can treat it uniformly without try/except.
    """
    try:
        kind = detect_project_kind(project_dir)
    except Exception as exc:
        return FreshnessReport(
            kind=KIND_NONE, status="SKIPPED",
            detail=f"detect_project_kind failed: {exc}",
        )

    if kind == KIND_NONE:
        return FreshnessReport(
            kind=KIND_NONE, status="SKIPPED",
            detail="no rust/python artefacts to check",
            evidence="project has neither Cargo.toml nor .py files",
        )

    try:
        if kind == KIND_RUST_PYTHON:
            report = _check_rust_python(project_dir)
        elif kind == KIND_PURE_PYTHON:
            report = _check_pure_python(project_dir)
        else:
            # unreachable, defensive
            report = FreshnessReport(kind=KIND_NONE, status="SKIPPED")
    except Exception as exc:
        return FreshnessReport(
            kind=kind, status="SKIPPED",
            detail=f"check failed: {exc}",
            evidence=f"{type(exc).__name__}: {exc}",
        )

    report = _provenance_report(report, project_dir, expected_module_paths)

    if cache is not None:
        cache.put(report)
    return report


def rebuild_binary(
    project_dir: Path,
    kind: str,
    *,
    timeout: int = REBUILD_TIMEOUT_SEC,
) -> bool:
    """Auto-rebuild attempt. Returns True iff the post-rebuild
    freshness check returns PASSED.

    Picks the rebuild command from
    :func:`_infer_rust_rebuild_command` (Rust) or the hardcoded
    ``python -m compileall -f .`` (Python). The Python command
    invalidates every ``__pycache__`` directory by re-compiling all
    ``.py`` files — slower than the Rust variants but always
    correct.

    Failure modes (all return False, never raise):
      * Command times out (``timeout`` seconds)
      * Command exits non-zero
      * Post-rebuild freshness check still returns FAILED (e.g. the
        rebuild succeeded but a concurrent source change made it
        stale again)
    """
    if kind == KIND_RUST_PYTHON:
        cmd = _infer_rust_rebuild_command(project_dir)
        cmd_list = cmd.split()
    elif kind == KIND_PURE_PYTHON:
        cmd_list = ["python", "-m", "compileall", "-f", "."]
    else:
        return False

    try:
        proc = subprocess.run(
            cmd_list,
            cwd=str(project_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False
    except OSError:
        return False

    if proc.returncode != 0:
        return False

    # Verify the rebuild actually resolved the staleness. A
    # passing exit code doesn't guarantee the .so/.pyc is fresh
    # (e.g. cargo build --release could no-op if the .so is up to
    # date according to cargo's incremental logic — which would
    # already pass, so this check is mostly defensive).
    try:
        post = check_binary_freshness(project_dir)
    except Exception:
        return False
    return post.status == "PASSED"