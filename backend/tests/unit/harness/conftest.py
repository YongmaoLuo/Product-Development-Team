"""Fixtures shared by the harness unit tests.

Two things have to be pinned before a harness test can mean the same
thing on every machine:

* the **environment**. ``PDT_HARNESS`` decides which backend runs, and a
  MiniMax Code profile contributes ``MCODE_PROFILE``, ``HOME`` and
  ``MINIMAX_DATA_DIR`` to the environment it runs in. A developer's own
  shell exports some of these, so a test that reads ``os.environ``
  without isolating it answers a different question on a different
  machine. :func:`frozen_env` removes ``PDT_HARNESS`` — "nothing
  configured" is one of the cases under test, and it is only observable
  when the variable is absent — and points the other three at a
  throwaway directory.

* the **cached configuration**. The registry resolves the process-wide
  configuration once and caches it, so a test that ran earlier would
  otherwise hand this one a configuration it never asked for.
"""

from __future__ import annotations

import pytest

from harness.registry import reset_runtime_config_for_tests

#: The environment variables the harness layer reads. ``PDT_HARNESS``
#: chooses the backend; the other three are what a profile contributes to
#: the environment its backend runs in.
HARNESS_ENV_VARS = ("PDT_HARNESS", "MCODE_PROFILE", "HOME", "MINIMAX_DATA_DIR")

#: The profile name the frozen environment carries. It is a value no real
#: profile has, so a test can tell the frozen environment from a real one.
FROZEN_PROFILE = "pdt-unit-test"


@pytest.fixture(autouse=True)
def _clean_runtime_config():
    """Every test starts and ends without a cached configuration."""
    reset_runtime_config_for_tests()
    yield
    reset_runtime_config_for_tests()


@pytest.fixture
def frozen_env(monkeypatch, tmp_path):
    """Freeze the harness-related environment for the duration of one test.

    Returns the mapping of the values that were pinned, so a test can
    assert against the environment it was given.
    """
    home = tmp_path / "home"
    data_dir = tmp_path / "minimax-data"
    home.mkdir()
    data_dir.mkdir()

    # Removed rather than set: the default path ("nothing configured")
    # is part of the contract, and it is only observable when the
    # variable is absent.
    monkeypatch.delenv("PDT_HARNESS", raising=False)
    monkeypatch.setenv("MCODE_PROFILE", FROZEN_PROFILE)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MINIMAX_DATA_DIR", str(data_dir))

    return {
        "MCODE_PROFILE": FROZEN_PROFILE,
        "HOME": str(home),
        "MINIMAX_DATA_DIR": str(data_dir),
    }