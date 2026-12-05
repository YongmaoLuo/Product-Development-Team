"""The verification worker's own bootstrap must make ``backend.*`` importable.

Why this file exists
--------------------
The parent starts the verification round as a **child process**::

    <sys.executable> -m verification_worker --plan-id … --epoch … --token …

with ``cwd`` set to ``backend/`` (``backend/routes/verification.py`` builds
the :class:`executor_runtime.ExecutorSpec` with ``cwd=str(_backend_dir())``
and ``argv=verification_worker.cli_argv(...)``).

With ``cwd=backend/`` and ``-m``, only ``backend/`` lands on ``sys.path``.
Fifteen modules under ``backend/`` import their siblings with the
**absolute** ``backend.`` prefix — ``backend/prompts.py`` does it at module
level, the rest lazily inside functions — so the worker's chain

    verification_worker → verification.orchestrator → prompts

raised ``ModuleNotFoundError: No module named 'backend'`` and the child
exited 1 in its first second, before the round started.  The parent only
ever saw the exit code, and ``verification_worker.log`` stayed at zero
lines.

What these cases prove
----------------------
They run **real subprocesses** with ``cwd=backend/`` and ``PYTHONPATH``
removed, and they really import ``verification.orchestrator``.  Asserting
that some string is present on ``sys.path`` would pass even when the
import it is supposed to enable still raises, so the central case does not
do that.

The negative control is a case of its own rather than a comment: it
executes this module's bootstrap with the repository-root line stripped and
requires the import to fail.  If a future edit drops that line, the
positive case goes red and this one goes red too.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

#: ``backend/`` — this file lives at ``backend/tests/unit/<this file>``.
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: The repository root — ``backend/``'s parent.
REPO_ROOT = BACKEND_DIR.parent

#: The bootstrap statement the fix added.  The negative control removes
#: exactly this pair of lines from the module source.
_REPO_ROOT_BOOTSTRAP = re.compile(
    r"\nif str\(_REPO_ROOT\) not in sys\.path:\n"
    r"    sys\.path\.append\(str\(_REPO_ROOT\)\)\n"
)


def _child_env() -> dict:
    """The child's environment, with ``PYTHONPATH`` removed.

    ``PYTHONPATH`` is the leak this suite has to close: pytest's own
    configuration puts both the repository root and ``backend/`` on the
    path of the *test* process, and a child that inherited it would pass
    for the wrong reason.
    """
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return env


def _run_child(code: str, cwd: Path) -> subprocess.CompletedProcess:
    """Run ``code`` in a fresh interpreter whose ``cwd`` is ``cwd``."""
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        cwd=str(cwd),
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_worker_bootstrap_imports_the_orchestrator_from_backend_cwd():
    """``cwd=backend/`` + the worker's own bootstrap ⇒ the import works.

    This is the parent's real command line, minus the round: import the
    worker (whose module-level bootstrap is the only thing that touches
    ``sys.path``), then import the module the worker reaches first.
    """
    result = _run_child(
        """
        import verification_worker
        import verification.orchestrator as orchestrator
        import prompts

        print("ORCHESTRATOR_OK " + orchestrator.__file__)
        print("PROMPTS_OK " + prompts.__file__)
        """,
        cwd=BACKEND_DIR,
    )

    assert result.returncode == 0, (
        "the worker could not import its own engine from cwd=backend/\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    assert "ORCHESTRATOR_OK" in result.stdout
    # The modules that answered must be this tree's, not something the
    # repository-root entry pulled in ahead of ``backend/``.
    assert f"ORCHESTRATOR_OK {BACKEND_DIR}" in result.stdout
    assert f"PROMPTS_OK {BACKEND_DIR}" in result.stdout


def test_worker_bootstrap_does_not_let_the_repo_root_shadow_backend_modules():
    """``backend/`` still wins every top-level name.

    The repository root is appended at the **lowest** precedence on
    purpose: ``executor_facts``, ``config_paths``, ``prompts`` and
    ``verification`` are imported as flat top-level names by the worker,
    and a same-named file at the repository root must never answer first.
    """
    result = _run_child(
        """
        import sys
        import verification_worker

        backend_dir = str(verification_worker._BACKEND_DIR)
        repo_root = str(verification_worker._REPO_ROOT)

        assert backend_dir in sys.path, "backend/ is not on sys.path"
        assert repo_root in sys.path, "the repository root is not on sys.path"
        assert sys.path.index(backend_dir) < sys.path.index(repo_root), (
            "the repository root precedes backend/ and can shadow it"
        )
        assert sys.path.count(backend_dir) == 1
        assert sys.path.count(repo_root) == 1

        import prompts
        assert prompts.__file__.startswith(backend_dir), prompts.__file__

        print("ORDER_OK")
        """,
        cwd=BACKEND_DIR,
    )

    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "ORDER_OK" in result.stdout


def test_worker_still_imports_as_a_package_from_the_repository_root():
    """The other startup form keeps working.

    ``python -m backend.verification_worker`` from the repository root is
    how an operator drives a round by hand; there the root is already
    ``sys.path[0]`` and the bootstrap must not disturb it.
    """
    result = _run_child(
        """
        import backend.verification_worker as worker
        import backend.verification.orchestrator as orchestrator

        print("PACKAGE_OK " + orchestrator.__file__)
        """,
        cwd=REPO_ROOT,
    )

    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert f"PACKAGE_OK {BACKEND_DIR}" in result.stdout


def test_without_the_repo_root_line_the_import_still_fails():
    """The negative control: strip the fix, and the same import must die.

    The module source is read, the two bootstrap lines that append the
    repository root are removed, and the result is executed under the real
    ``__file__`` so ``_BACKEND_DIR`` / ``_REPO_ROOT`` resolve exactly as
    they do in production.  The import of ``verification.orchestrator``
    must then raise ``ModuleNotFoundError``.

    This case fails loudly if the removal stops matching (a rename of the
    variable, a reformatted statement) — otherwise it would quietly
    become a no-op that always passes.
    """
    worker_source = (BACKEND_DIR / "verification_worker.py").read_text()
    _stripped, count = _REPO_ROOT_BOOTSTRAP.subn("\n", worker_source)
    assert count == 1, (
        "the negative control could not find the repository-root bootstrap "
        f"in {BACKEND_DIR / 'verification_worker.py'} (matched {count} times) "
        "— update _REPO_ROOT_BOOTSTRAP or this case proves nothing"
    )

    result = _run_child(
        f"""
        import re
        import sys
        import types
        from pathlib import Path

        source = Path({str(BACKEND_DIR / "verification_worker.py")!r}).read_text()
        source = re.sub({_REPO_ROOT_BOOTSTRAP.pattern!r}, "\\n", source)

        module = types.ModuleType("verification_worker_without_repo_root")
        module.__file__ = {str(BACKEND_DIR / "verification_worker.py")!r}
        sys.modules[module.__name__] = module
        exec(compile(source, module.__file__, "exec"), module.__dict__)

        try:
            import verification.orchestrator
        except ModuleNotFoundError as exc:
            print("NEGATIVE_CONTROL_OK " + str(exc))
        else:
            raise SystemExit(
                "the import succeeded without the repository root on sys.path"
            )
        """,
        cwd=BACKEND_DIR,
    )

    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "NEGATIVE_CONTROL_OK No module named 'backend'" in result.stdout


def test_the_child_environment_really_lacks_the_repository_root():
    """The harness is honest: with no bootstrap at all the import fails.

    If this ever stops failing, the child is inheriting the repository
    root from somewhere else (an installed ``backend`` package, a ``.pth``
    file, a stray ``PYTHONPATH``) and the positive case above would be
    passing for the wrong reason.
    """
    result = _run_child("import verification.orchestrator", cwd=BACKEND_DIR)

    assert result.returncode != 0, (
        "the flat import succeeded with no bootstrap at all — the child is "
        "getting the repository root from somewhere other than "
        "verification_worker.py"
    )
    assert "No module named 'backend'" in result.stderr
