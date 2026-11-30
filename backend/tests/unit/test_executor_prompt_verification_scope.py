"""The executor prompt must bound the verification scope.

A task sub-agent during PDT execution once ran the repository-wide test
suite (``pytest tests/``, the ``tests/ci`` meta-tests, band/sharded
full-suite runs) on its own. The task ran far longer than its own test
command needs, and the whole plan queue stalled behind it. The
repository-wide gate belongs to the plan-level ``full_ci`` verification
point, which runs it once after every task has finished.

This test pins the two places that carry the executor's system prompt:

1. ``backend/configs/coding.yaml`` — the domain config's ``executor_intro``;
2. ``backend/config_registry.py`` — ``DEFAULT_CODING_CONFIG``, the fallback
   used when no domain config is loaded.

It also pins that the *planner* prompt was not polluted by the rule: the
planner is not the actor that would run the gate, and the rule only makes
sense for the executor.
"""

from __future__ import annotations

import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from config_loader import load_config_by_name  # noqa: E402
from config_registry import DEFAULT_CODING_CONFIG  # noqa: E402


def test_coding_config_prompt_contains_scope_rule():
    """The coding domain's executor prompt forbids the repo-wide gate."""
    cfg = load_config_by_name("coding")
    assert cfg is not None
    assert "DO NOT run the repository-wide gate" in cfg.executor_system_prompt
    assert "test_command" in cfg.executor_system_prompt


def test_registry_fallback_prompt_contains_scope_rule():
    """The registry fallback's executor prompt forbids the repo-wide gate."""
    assert "Verification scope" in DEFAULT_CODING_CONFIG.executor_system_prompt


def test_planner_prompt_not_polluted():
    """The planner prompt must not carry the executor's scope rule."""
    cfg = load_config_by_name("coding")
    assert "repository-wide gate" not in cfg.planner_system_prompt
    assert "Verification scope" not in cfg.planner_system_prompt
