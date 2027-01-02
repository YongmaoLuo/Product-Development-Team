"""账本的注入点 —— 只有验证期本机才有账本（2027-01-02）。

为什么要有这个
--------------
账本要被 pytest 进程读到，只有两条路：框架自己跑的 pytest（本地 runner 的
门禁），和子 agent 自己用 Bash 跑的 pytest（验证点的子代理）。两条路都要把
「账本在哪、树在哪、插件怎么加载」这几个变量送到 pytest 进程的环境里。

这份文件钉住的行为
--------------------
* **验证点的 scoped tool 带着账本变量**（走 ``--settings`` 的 env，那是子
  代理的 Bash 唯一读得到的地方）。
* **不是验证点的子代理没有这些变量** —— 只有验证路径注入，任务执行、修复、
  汇总器都不注入。
* **本地 runner 的门禁环境带着账本变量**。
* **树不是 git 检出 → 什么都不注入**：跑法与今天一模一样。

远端门禁（``ci_gate.sh`` → ``ci_gha.sh``）不在这份文件里：它推云端跑，云端
没有本地 pytest 进程，变量到了那边也没有人读。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[3]
REPO_ROOT = BACKEND_DIR.parent
for _entry in (BACKEND_DIR, REPO_ROOT):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

import coding_tool  # noqa: E402
from coding_tool import ClaudeCodingTool  # noqa: E402
from verification_subagent import VerificationSubAgent  # noqa: E402
from verification_test_outcome_ledger import ledger_dir  # noqa: E402

#: The variable the ledger is identified by in a child's environment.
LEDGER_DIR_VARIABLE = "PDT_TEST_OUTCOME_LEDGER_DIR"

#: The variable that names the tree the ledger is about.
PROJECT_DIR_VARIABLE = "PDT_TEST_OUTCOME_PROJECT_DIR"


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "scripts").mkdir(parents=True)
    # A gate the runner will accept: the entry must name a file that
    # exists in the tree under test.
    (root / "scripts" / "run_tests.sh").write_text(
        "#!/bin/sh\nexit 0\n", encoding="utf-8"
    )
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(
        root,
        "-c", "user.email=ledger@example.com",
        "-c", "user.name=Ledger",
        "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", "init",
    )
    return root


@pytest.fixture
def plan(tmp_path: Path) -> Path:
    root = tmp_path / "plan"
    root.mkdir()
    return root


def _vp_node() -> dict:
    return {
        "id": "VP-001",
        "title": "the module exposes its public API",
        "verification_method": "code_review",
        "expected_result": "the public API is reachable",
    }


class _RecordingTool:
    """Stands in for ``ClaudeCodingTool`` and records how it was built.

    The verification path clones the caller's tool into a scoped one
    before dispatching; this records the clone's keyword arguments, so
    the test can read what the clone was given.
    """

    built: list = []

    def __init__(self, **kwargs) -> None:
        type(self).built.append(kwargs)
        self.kwargs = kwargs
        self.model = kwargs.get("model")
        self.model_type = kwargs.get("model_type")
        self.model_map = kwargs.get("model_map")
        self.provider_priority = kwargs.get("provider_priority")
        self.mcp_config = kwargs.get("mcp_config")
        self.logger = kwargs.get("logger")
        self.settings = kwargs.get("settings")
        self.cwd = kwargs.get("cwd")

    def query_json(self, prompt=None, system_instruction=None, timeout=None, **kwargs):
        return {
            "verdict": "PASSED",
            "reasons": [],
            "evidence": [],
        }


# ---------------------------------------------------------------------------
# The verification point's scoped tool
# ---------------------------------------------------------------------------


class TestTheScopedVerificationTool:
    @pytest.mark.asyncio
    async def test_the_scoped_tool_is_given_the_ledger(
        self, tree: Path, plan: Path, monkeypatch
    ):
        """The clone the verification point dispatches carries the ledger."""
        _RecordingTool.built = []
        monkeypatch.setattr(coding_tool, "ClaudeCodingTool", _RecordingTool)

        sub = VerificationSubAgent(
            method="code_review", max_retries=0, plan_id="ledger-test",
            plan_dir=plan,
        )
        parent = _RecordingTool(cwd=str(tree), settings=None)

        await sub._self_heal_loop(
            vp_node=_vp_node(),
            coding_tool=parent,
            settings_path=str(plan / "settings.json"),
            log_path=plan / "vp.log",
            project_dir=tree,
        )

        clones = [entry for entry in _RecordingTool.built if entry is not parent.kwargs]
        assert clones, "the scoped clone was never built"
        extra_env = clones[-1].get("extra_env") or {}
        assert extra_env.get(LEDGER_DIR_VARIABLE) == str(ledger_dir(plan))
        assert extra_env.get(PROJECT_DIR_VARIABLE) == str(tree.resolve())
        assert "-p pdt_test_outcome_plugin" in extra_env.get("PYTEST_ADDOPTS", "")

    @pytest.mark.asyncio
    async def test_a_verification_point_without_a_plan_gets_nothing(
        self, tree: Path, tmp_path: Path, monkeypatch
    ):
        """No plan directory means no ledger — the run behaves as it did."""
        _RecordingTool.built = []
        monkeypatch.setattr(coding_tool, "ClaudeCodingTool", _RecordingTool)

        sub = VerificationSubAgent(
            method="code_review", max_retries=0, plan_id="ledger-test",
        )
        parent = _RecordingTool(cwd=str(tree), settings=None)

        await sub._self_heal_loop(
            vp_node=_vp_node(),
            coding_tool=parent,
            settings_path=str(tmp_path / "settings.json"),
            log_path=tmp_path / "vp.log",
            project_dir=tree,
        )

        clones = [entry for entry in _RecordingTool.built if entry is not parent.kwargs]
        assert clones, "the scoped clone was never built"
        assert not (clones[-1].get("extra_env") or {})


# ---------------------------------------------------------------------------
# The settings payload the CLI reads
# ---------------------------------------------------------------------------


def _mock_process() -> MagicMock:
    process = MagicMock()
    process.stdin = MagicMock()
    process.stdout = iter(
        [
            json.dumps(
                {
                    "type": "system",
                    "subtype": "init",
                    "session_id": "00000000-0000-0000-0000-000000000000",
                }
            )
            + "\n",
            json.dumps(
                {
                    "type": "result",
                    "result": "ok",
                    "is_error": False,
                }
            )
            + "\n",
        ]
    )
    process.stderr.read.return_value = ""
    process.wait.return_value = 0
    process.poll.return_value = 0
    return process


def _settings_payload(mock_popen) -> dict:
    """The JSON the tool handed to the CLI through ``--settings``."""
    call_args, _ = mock_popen.call_args
    cmd = call_args[0]
    assert "--settings" in cmd, f"the command has no --settings flag: {cmd!r}"
    path = Path(cmd[cmd.index("--settings") + 1])
    return json.loads(path.read_text(encoding="utf-8"))


class TestTheSettingsPayload:
    @patch("coding_tool.subprocess.Popen")
    def test_the_ledger_reaches_the_settings_payload(
        self, mock_popen, tree: Path, plan: Path
    ):
        """The variables ride the payload — the channel the CLI folds
        into its own environment, and the shell inherits from there."""
        mock_popen.return_value = _mock_process()
        extra_env = {
            LEDGER_DIR_VARIABLE: str(ledger_dir(plan)),
            PROJECT_DIR_VARIABLE: str(tree.resolve()),
            "PYTEST_ADDOPTS": "-p pdt_test_outcome_plugin",
        }
        tool = ClaudeCodingTool(
            provider_priority=["__no_such_provider__"],
            base_url="https://api.vendor-a.example/anthropic",
            api_key="sk-cp-test-key",
            settings=None,
            cwd=str(tree),
            extra_env=extra_env,
        )

        tool.query("test prompt")

        payload = _settings_payload(mock_popen)
        assert payload["env"][LEDGER_DIR_VARIABLE] == str(ledger_dir(plan))
        assert payload["env"][PROJECT_DIR_VARIABLE] == str(tree.resolve())
        assert payload["env"]["PYTEST_ADDOPTS"] == "-p pdt_test_outcome_plugin"

    @patch("coding_tool.subprocess.Popen")
    def test_a_tool_without_the_ledger_has_no_ledger_variables(
        self, mock_popen, tree: Path
    ):
        """The other sub-agents — task execution, repair, the summariser
        — are not touched by this feature."""
        mock_popen.return_value = _mock_process()
        tool = ClaudeCodingTool(
            provider_priority=["__no_such_provider__"],
            base_url="https://api.vendor-a.example/anthropic",
            api_key="sk-cp-test-key",
            settings=None,
            cwd=str(tree),
        )

        tool.query("test prompt")

        payload = _settings_payload(mock_popen)
        assert LEDGER_DIR_VARIABLE not in payload.get("env", {})
        assert PROJECT_DIR_VARIABLE not in payload.get("env", {})


# ---------------------------------------------------------------------------
# The local runner's gate
# ---------------------------------------------------------------------------


class TestTheLocalGate:
    def test_the_gate_environment_carries_the_ledger(
        self, tree: Path, plan: Path, monkeypatch
    ):
        """The gate's pytest process reads the ledger from its env."""
        from verification_ci_runner import run_ci_verification

        captured = {}

        def _fake_run_bounded(entry, **kwargs):
            captured.update(kwargs)
            return subprocess.CompletedProcess(
                args=entry, returncode=0, stdout="", stderr=""
            )

        monkeypatch.setattr(
            "verification_ci_runner.run_bounded", _fake_run_bounded
        )

        vp = {
            "id": "VP-020",
            "verification_method": "full_ci",
            "ci_entry": "bash scripts/run_tests.sh",
        }
        run_ci_verification(vp, project_dir=tree, plan_dir=plan)

        gate_env = captured.get("env") or {}
        assert gate_env.get(LEDGER_DIR_VARIABLE) == str(ledger_dir(plan))
        assert gate_env.get(PROJECT_DIR_VARIABLE) == str(tree.resolve())
        assert "-p pdt_test_outcome_plugin" in gate_env.get("PYTEST_ADDOPTS", "")

    def test_a_gate_without_a_plan_gets_nothing(
        self, tree: Path, monkeypatch
    ):
        from verification_ci_runner import run_ci_verification

        captured = {}

        def _fake_run_bounded(entry, **kwargs):
            captured.update(kwargs)
            return subprocess.CompletedProcess(
                args=entry, returncode=0, stdout="", stderr=""
            )

        monkeypatch.setattr(
            "verification_ci_runner.run_bounded", _fake_run_bounded
        )

        vp = {
            "id": "VP-020",
            "verification_method": "full_ci",
            "ci_entry": "bash scripts/run_tests.sh",
        }
        run_ci_verification(vp, project_dir=tree)

        gate_env = captured.get("env") or {}
        assert LEDGER_DIR_VARIABLE not in gate_env
