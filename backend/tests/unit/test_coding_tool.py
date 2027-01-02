"""
Unit tests for ClaudeCodingTool subprocess invocation.

These tests verify that:
1. Subprocess is launched correctly with proper arguments
2. Environment variables are inherited by default, overridden only when explicitly passed
3. Stream-json output is parsed correctly
4. Error conditions (API errors, timeouts) are handled properly
"""

import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from coding_tool import ClaudeCodingTool, ApiError
import coding_tool as ct
import pdt_requirements

#: The checkout these tests run in.  Every coding tool built
#: in this file names it as its working root — the tool cannot be
#: born without one, and a root that is not named runs the child
#: in the backend server's directory instead.
_REPO_ROOT = Path(__file__).resolve().parents[3]

#: An endpoint of the caller's own, with the credential that goes with
#: it.  Since 2026-11-30 the provider layer fails CLOSED: a call that
#: resolves no provider and pins no endpoint of its own is REFUSED
#: rather than dispatched — the child would resolve the endpoint from
#: its own ``~/.claude/settings.json``, which is a different provider
#: from the one that was asked for.  A test whose subject is something
#: else (stream parsing, prompt writing, session ids) must therefore pin
#: an endpoint for the dispatch to happen at all.
_PINNED_BASE_URL = "https://pinned.example/anthropic"
_PINNED_AUTH_TOKEN = "sk-pinned"

#: The shared-layer block's tag.
#:
#: 2027-01-02: the repo shared layer
#: (``docs/development/agent-shared-rules.md``) is **checked into the
#: repo**, so it is prepended to the system prompt of *every* dispatch
#: — including calls that pass no system instruction of their own.
#: A test that asks "did the caller's own instruction reach the
#: child?" therefore has to look past the block.
_SHARED_BLOCK_TAG = "pdt_user_requirements"

#: The shared-layer block's closing tag.
_SHARED_BLOCK_END = "</{}>".format(_SHARED_BLOCK_TAG)


def _split_shared_block(system):
    """Split a system prompt into ``(shared block, own instruction)``.

    The block is **prepended** to the caller's own instruction, so the
    caller's own text is what follows the block's closing tag.

    The own instruction is taken **verbatim**: the separator (exactly
    ``"\\n\\n"``) is consumed and nothing else is stripped, so a caller
    that passes leading or trailing whitespace still gets compared
    against exactly what it passed.  Looking past the block must not
    weaken the question.

    Returns ``(None, system)`` when the prompt carries no shared block
    (a deployment without the file) and ``(block, own)`` otherwise.
    """
    if system is None:
        return None, ""
    if not system.startswith("<" + _SHARED_BLOCK_TAG):
        return None, system
    end = system.find(_SHARED_BLOCK_END)
    if end == -1:
        return None, system
    end += len(_SHARED_BLOCK_END)
    own = system[end:]
    if own.startswith("\n\n"):
        own = own[2:]
    return system[:end], own


class TestClaudeCodingToolSubprocessInvocation:
    """Tests for ClaudeCodingTool._run_claude_interactive() subprocess behavior.

    All LLM calls go through ``_run_claude_interactive`` (M1 interactive
    mode). The legacy ``_run_claude`` --print path was deleted when the
    M1 migration was consolidated across query() and query_json().
    """

    @pytest.fixture(autouse=True)
    def _no_providers(self, monkeypatch):
        """Block real provider detection for all tests in this class.

        _load_provider_from_db reads ~/.cc-switch/cc-switch.db and
        _check_*_availability may make HTTP requests — both cause side
        effects that break tests expecting no provider overrides. We
        stub the loader to return empty (all providers unavailable)
        so the only way a test sees a provider is when it explicitly
        patches _check_*_availability.
        """
        monkeypatch.setattr(
            ClaudeCodingTool, "_load_provider_from_db", staticmethod(lambda provider_name: {})
        )

    def _make_mock_process(self, stdout_lines, stderr="", returncode=0):
        """Build a MagicMock that satisfies ``_run_claude_interactive``.

        Interactive mode writes the prompt as plain text (NOT JSON)
        to stdin, then reads stream-json events from stdout. ``stdin``
        must accept arbitrary ``write`` / ``close`` calls so the
        subprocess shutdown phase can drain the pipe.
        """
        mock_proc = MagicMock()
        mock_proc.stdin = MagicMock()  # plain-text stdin (interactive mode)
        mock_proc.stdout = iter(stdout_lines)
        mock_proc.stderr.read.return_value = stderr
        mock_proc.wait.return_value = returncode
        mock_proc.poll.return_value = returncode
        return mock_proc

    def _init_event(self, session_id="00000000-0000-0000-0000-000000000000"):
        """Build the ``system init`` event that interactive mode emits
        before any assistant / result events. Including it keeps the
        ``resolved_session_id`` non-None; tests that don't care about
        the session id can ignore it.
        """
        return json.dumps({"type": "system", "subtype": "init", "session_id": session_id})

    @patch("coding_tool.subprocess.Popen")
    @patch(
        "coding_tool.ClaudeCodingTool._check_provider_availability",
        return_value=(False, {}),
    )
    def test_interactive_default_no_model_override(self, mock_check_provider, mock_popen):
        """Default: no --model flag, no env override. Parent env is inherited."""

        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({"type": "result", "result": "hello", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        with patch.dict(
            os.environ,
            {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")},
            clear=True,
        ):
            tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
            result, _sid, _meta = tool._run_claude_interactive("test prompt")

        assert result == "hello"

        assert mock_popen.call_count == 1
        call_args = mock_popen.call_args
        cmd = call_args[1]["args"] if "args" in call_args[1] else call_args[0][0]

        # Interactive mode does NOT pass --print / -p
        assert "-p" not in cmd
        assert "--print" not in cmd
        assert "--model" not in cmd

        env = call_args[1].get("env") or call_args[1].get("kwargs", {}).get("env")
        if env is None:
            _, kwargs = call_args
            env = kwargs.get("env")
        assert env is not None
        assert "ANTHROPIC_MODEL" not in env
        assert "ANTHROPIC_API_KEY" not in env

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_default_inherits_parent_env(self, mock_popen):
        """Default: subprocess inherits all env vars from parent."""
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({"type": "result", "result": "ok", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        tool._run_claude_interactive("test")

        _, kwargs = mock_popen.call_args
        env = kwargs["env"]
        assert set(env.keys()).issuperset(
            {"PATH", "HOME"}.intersection(os.environ)
        )

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_with_explicit_model(self, mock_popen):
        """When model is explicitly passed, --model flag and env var are set.

        2026-11-30 — the model now needs an endpoint of its own: a
        model without one is refused (see
        ``test_interactive_with_a_model_and_no_endpoint_is_refused``).
        The caller's ``base_url`` is that endpoint, so the assertions
        below are unchanged in substance — the model still reaches the
        child as a flag and as an env var.
        """
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({"type": "result", "result": "ok", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
            model="claude-opus-4-7",
            base_url="https://pinned.example/anthropic",
            auth_token="sk-pinned",
            cwd=_REPO_ROOT,
        )
        tool._run_claude_interactive("test")

        args, kwargs = mock_popen.call_args
        cmd = args[0] if args else kwargs["args"]
        env = kwargs["env"]

        assert "--model" in cmd
        model_idx = cmd.index("--model")
        assert cmd[model_idx + 1] == "claude-opus-4-7"
        assert env.get("ANTHROPIC_MODEL") == "claude-opus-4-7"
        assert env.get("ANTHROPIC_BASE_URL") == "https://pinned.example/anthropic"

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_with_a_model_and_no_endpoint_is_refused(self, mock_popen):
        """A model with no endpoint of its own must not reach a subprocess.

        This is the leak the 2026-11-30 change closes: the model would
        be written into the child's environment while the endpoint came
        from the child's own ``~/.claude/settings.json`` — the CC Switch
        proxy on this fleet — so the child would run one provider's
        model against another provider's endpoint.
        """
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({"type": "result", "result": "ok", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(model="claude-opus-4-7", cwd=_REPO_ROOT)
        with pytest.raises(RuntimeError):
            tool._run_claude_interactive("test")

        assert mock_popen.call_count == 0, (
            "a model without an endpoint must not spawn a subprocess: "
            f"{mock_popen.call_count} spawn(s) happened"
        )

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_with_explicit_api_key(self, mock_popen):
        """When api_key is explicitly passed, ANTHROPIC_API_KEY env var is set."""
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({"type": "result", "result": "ok", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                api_key="sk-ant-test-key",
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        tool._run_claude_interactive("test")

        _, kwargs = mock_popen.call_args
        env = kwargs["env"]
        assert env.get("ANTHROPIC_API_KEY") == "sk-ant-test-key"

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_with_both_model_and_api_key(self, mock_popen):
        """Both model and api_key explicitly passed.

        2026-11-30 — as above: the model needs an endpoint of its own,
        so the call pins one explicitly.  The model and the key still
        reach the child unchanged.
        """
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({"type": "result", "result": "ok", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
            model="claude-opus-4-7",
            api_key="sk-ant-test",
            base_url="https://pinned.example/anthropic",
            auth_token="sk-pinned",
            cwd=_REPO_ROOT,
        )
        tool._run_claude_interactive("test")

        args, kwargs = mock_popen.call_args
        cmd = args[0] if args else kwargs["args"]
        env = kwargs["env"]

        assert "--model" in cmd
        assert env.get("ANTHROPIC_MODEL") == "claude-opus-4-7"
        assert env.get("ANTHROPIC_API_KEY") == "sk-ant-test"

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_reads_assistant_text_blocks(self, mock_popen):
        """assistant events with text blocks are accumulated into result."""
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "text", "text": "Hello "},
                        {"type": "text", "text": "world"},
                    ]
                }
            }),
            json.dumps({"type": "result", "result": "", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        result, _sid, _meta = tool._run_claude_interactive("test")

        assert result == "Hello world"

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_reads_result_event(self, mock_popen):
        """result event provides the final output."""
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({"type": "result", "result": "final answer", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        result, _sid, _meta = tool._run_claude_interactive("test")

        assert result == "final answer"

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_session_id_captured_from_init(self, mock_popen):
        """system init event carries the session_id we should return."""
        target_sid = "11111111-2222-3333-4444-555555555555"
        mock_proc = self._make_mock_process([
            self._init_event(session_id=target_sid),
            json.dumps({"type": "result", "result": "ok", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        _result, sid, _meta = tool._run_claude_interactive("test")
        assert sid == target_sid

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_api_error_raises(self, mock_popen):
        """result event with is_error=True raises ApiError."""
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({
                "type": "result",
                "result": "Rate limit exceeded",
                "is_error": True,
                "api_error_status": "rate_limit",
            }),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        with pytest.raises(ApiError) as exc_info:
            tool._run_claude_interactive("test")

        assert exc_info.value.status == "rate_limit"
        assert "Rate limit exceeded" in str(exc_info.value)

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_writes_plain_prompt(self, mock_popen):
        """Interactive mode writes the prompt as plain text (not JSON)."""
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({"type": "result", "result": "ok", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        tool._run_claude_interactive("my prompt text")

        mock_proc.stdin.write.assert_called()
        written = mock_proc.stdin.write.call_args_list[0][0][0]
        assert "my prompt text" in written
        # The legacy --print JSON envelope must NOT appear.
        assert '"type": "user"' not in written

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_graceful_shutdown_called(self, mock_popen):
        """After reading, graceful shutdown is performed."""
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({"type": "result", "result": "ok", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        tool._run_claude_interactive("test")

        mock_proc.stdin.close.assert_called()
        mock_proc.wait.assert_called()

    @patch("coding_tool.subprocess.Popen")
    def test_query_uses_interactive(self, mock_popen):
        """query() delegates to _run_claude_interactive and returns the text."""
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({"type": "result", "result": "response text", "is_error": False}),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        result = tool.query("test prompt", system_instruction="be helpful")

        assert result == "response text"
        args, kwargs = mock_popen.call_args
        cmd = args[0] if args else kwargs["args"]
        assert "--append-system-prompt" in cmd
        sys_idx = cmd.index("--append-system-prompt")
        system = cmd[sys_idx + 1]

        # 2027-01-02: the repo shared layer is checked into the repo, so
        # it is on **every** dispatch's system prompt — the string the
        # child receives is the shared block followed by the caller's own
        # instruction.  What this test asks is "did the caller's own
        # instruction reach the child?", so compare against the part
        # that is the caller's own, not against the whole prompt.
        block, own = _split_shared_block(system)
        assert own == "be helpful", (
            "the caller's own system instruction must reach the child "
            f"verbatim; got {own!r}"
        )

        # ... and the shared layer really was on this call: the file is
        # checked into the repo, so a missing block means the layer
        # stopped reaching the child.
        assert block is not None, (
            "the repo shared layer must be part of the system prompt: "
            "it is checked into the repo, so it is always on"
        )
        assert pdt_requirements.REPO_SHARED_RELPATH in block, (
            "the shared layer on this call must be the repo shared layer; "
            f"got {block!r}"
        )

    @patch("coding_tool.subprocess.Popen")
    def test_query_json_extracts_json_from_response(self, mock_popen):
        """query_json() extracts JSON from the text response."""
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({
                "type": "result",
                "result": 'Some text before {\n  "key": "value",\n  "num": 42\n} after',
                "is_error": False,
            }),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        result = tool.query_json("return json")

        assert result == {"key": "value", "num": 42}

    @patch("coding_tool.subprocess.Popen")
    def test_query_json_pure_json_response(self, mock_popen):
        """query_json() handles response that is pure JSON."""
        mock_proc = self._make_mock_process([
            self._init_event(),
            json.dumps({
                "type": "result",
                "result": '{"tasks": [{"id": "1", "title": "test"}]}',
                "is_error": False,
            }),
        ])
        mock_popen.return_value = mock_proc

        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        result = tool.query_json("plan tasks")

        assert result == {"tasks": [{"id": "1", "title": "test"}]}


class TestClaudeCodingToolEnvLoading:
    """Tests for the static _load_api_key_from_env() utility."""

    def test_load_api_key_from_env_variable(self, monkeypatch):
        """Load key from ANTHROPIC_API_KEY environment variable."""
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env-key")
        key = ClaudeCodingTool._load_api_key_from_env()
        assert key == "sk-ant-env-key"

    def test_load_api_key_from_dotenv(self, tmp_path, monkeypatch):
        """Load key from .env file when env var is not set."""
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.chdir(tmp_path)

        dotenv = tmp_path / ".env"
        dotenv.write_text("ANTHROPIC_API_KEY=sk-ant-dotenv-key\n")

        key = ClaudeCodingTool._load_api_key_from_env()
        assert key == "sk-ant-dotenv-key"

    def test_load_api_key_prefers_env_over_dotenv(self, tmp_path, monkeypatch):
        """Environment variable takes precedence over .env file."""
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-env-key")
        monkeypatch.chdir(tmp_path)

        dotenv = tmp_path / ".env"
        dotenv.write_text("ANTHROPIC_API_KEY=sk-ant-dotenv-key\n")

        key = ClaudeCodingTool._load_api_key_from_env()
        assert key == "sk-ant-env-key"

    def test_load_api_key_returns_none_when_missing(self, tmp_path, monkeypatch):
        """Return None when neither env var nor .env file has the key."""
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        # 2026-09-13: chdir to a bare tmp dir — running from the
        # repository root would otherwise pick up the developer's real
        # .env (the loader deliberately reads the CWD's .env).
        monkeypatch.chdir(tmp_path)
        key = ClaudeCodingTool._load_api_key_from_env()
        assert key is None


class TestClaudeCodingToolInit:
    """Tests for constructor behavior."""

    def test_init_defaults_none(self):
        """Default: model and api_key are None (inherit from parent)."""
        tool = ClaudeCodingTool( cwd=_REPO_ROOT)
        assert tool.model is None
        assert tool.api_key is None

    def test_init_with_explicit_values(self):
        """Explicit values are stored."""
        tool = ClaudeCodingTool(model="claude-opus", api_key="sk-test", cwd="/tmp")
        assert tool.model == "claude-opus"
        assert tool.api_key == "sk-test"
        assert tool.cwd == "/tmp"

    def test_init_does_not_auto_set_default_model(self):
        """Constructor does NOT auto-set a model — not even a default one."""
        tool = ClaudeCodingTool( cwd=_REPO_ROOT)
        # The class used to carry a ``DEFAULT_MODEL`` constant and stamp it
        # here. That is exactly the shape this project avoids: naming a
        # model in source picks one for every deployment. The model now
        # comes from the caller or the local CLI config, so an unconfigured
        # tool is None.
        assert tool.model is None


class TestClaudeCodingToolProviderSelection:
    """Provider resolution keyed by the CC Switch name, and the dispatch walk.

    A provider's identity is the name CC Switch gives it — the same
    string ``provider_routing.yaml`` matches its regexes against, the
    same string ``provider-order.json`` carries, and the column the DB
    row is keyed by. There is no second vocabulary and no translation
    table, so these tests name providers the way CC Switch spells them
    and assert that the lookup uses the name verbatim.
    """

    @pytest.fixture(autouse=True)
    def _deterministic_routing(self, monkeypatch):
        """Pin the routing inputs the dispatch reads before the walk.

        Two ambient sources can answer "which provider?" ahead of the
        priority walk: the shell's ``ANTHROPIC_BASE_URL`` and CC
        Switch's own current-provider shortcut (which reads the real
        ``~/.cc-switch`` when a test does not redirect ``$HOME``). Both
        are cleared so a test's own arrangement is the only input.
        """
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        monkeypatch.delenv("PDT_PROVIDER_PRIORITY", raising=False)
        monkeypatch.setattr(
            ClaudeCodingTool,
            "_load_cc_switch_current_provider",
            staticmethod(lambda: None),
        )

    @pytest.fixture(autouse=True)
    def _clean_cooldown(self):
        """The cooldown list is process-global; leave it as it was found.

        A provider that answered "my budget is gone" is parked for its
        window, and the park outlives the test that caused it — the
        walk skips a parked provider, so a leftover park would take the
        NEXT test's provider out of the pool and make it look broken.
        """
        from dynamic_provider_concurrency import get_shared_cooldown

        cooldown = get_shared_cooldown()
        cooldown.clear()
        yield cooldown
        cooldown.clear()

    def _write_cc_switch_db(
        self,
        tmp_path: Path,
        providers: dict,
    ) -> None:
        """Write a fake cc-switch SQLite DB with the given provider rows.

        ``providers`` maps cc-switch ``name`` (e.g. ``"Vendor B Pro"``) to
        the env block that should land in the row's ``settings_config``.
        The schema mirrors the real cc-switch ``providers`` table.
        """
        import sqlite3
        db_dir = tmp_path / ".cc-switch"
        db_dir.mkdir(parents=True)
        db_path = db_dir / "cc-switch.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TABLE providers (
                    id TEXT NOT NULL,
                    app_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    settings_config TEXT NOT NULL,
                    website_url TEXT,
                    category TEXT,
                    created_at INTEGER,
                    sort_index INTEGER,
                    notes TEXT,
                    icon TEXT,
                    icon_color TEXT,
                    meta TEXT NOT NULL DEFAULT '{}',
                    is_current BOOLEAN NOT NULL DEFAULT 0,
                    in_failover_queue BOOLEAN NOT NULL DEFAULT 0,
                    cost_multiplier TEXT NOT NULL DEFAULT '1.0',
                    limit_daily_usd TEXT,
                    limit_monthly_usd TEXT,
                    provider_type TEXT,
                    PRIMARY KEY (id, app_type)
                )
                """
            )
            for i, (cc_name, env) in enumerate(providers.items()):
                settings_config = json.dumps({"env": env})
                conn.execute(
                    """
                    INSERT INTO providers
                        (id, app_type, name, settings_config, meta, is_current,
                         in_failover_queue, cost_multiplier)
                    VALUES (?, ?, ?, ?, '{}', 0, 0, '1.0')
                    """,
                    (f"id-{i}", "claude", cc_name, settings_config),
                )
            conn.commit()
        finally:
            conn.close()

    def _make_ok_proc(self):
        proc = MagicMock()
        proc.stdin = MagicMock()
        proc.stdout = iter([
            json.dumps({"type": "system", "subtype": "init", "session_id": "x"}),
            json.dumps({"type": "result", "result": "ok", "is_error": False}),
        ])
        proc.stderr.read.return_value = ""
        proc.wait.return_value = 0
        return proc

    # ------------------------------------------------------------------
    # 1. _load_provider_from_db(name) — the named lookup
    # ------------------------------------------------------------------

    def test_load_provider_from_db(self, tmp_path, monkeypatch):
        """Reads base_url and api_key from the cc-switch row of that name."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        self._write_cc_switch_db(
            tmp_path,
            {
                "Vendor B Pro": {
                    "ANTHROPIC_BASE_URL": "https://api.vendor-b.example/anthropic",
                    "ANTHROPIC_AUTH_TOKEN": "test-vendor-b-key",
                    "ANTHROPIC_MODEL": "b-pro-4.7",
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "b-pro-4.7",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "b-pro-5.1",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": "b-pro-5.1",
                }
            },
        )

        # The argument is the CC Switch name verbatim — no kebab-case
        # id, no cc_switch_name indirection left to translate through.
        cfg = ClaudeCodingTool._load_provider_from_db("Vendor B Pro")
        assert cfg["base_url"] == "https://api.vendor-b.example/anthropic"
        assert cfg["api_key"] == "test-vendor-b-key"
        # The models mapping should be parsed from the env block too.
        assert cfg["models"]["haiku"] == "b-pro-4.7"
        assert cfg["models"]["default"] == "b-pro-4.7"

    def test_db_fallback_when_missing(self, tmp_path, monkeypatch):
        """DB row missing → return empty dict (caller treats as unavailable)."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        # DB exists but the providers table has no Vendor B row.
        import sqlite3
        db_dir = tmp_path / ".cc-switch"
        db_dir.mkdir(parents=True)
        db_path = db_dir / "cc-switch.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TABLE providers (
                    id TEXT NOT NULL,
                    app_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    settings_config TEXT NOT NULL,
                    website_url TEXT,
                    category TEXT,
                    created_at INTEGER,
                    sort_index INTEGER,
                    notes TEXT,
                    icon TEXT,
                    icon_color TEXT,
                    meta TEXT NOT NULL DEFAULT '{}',
                    is_current BOOLEAN NOT NULL DEFAULT 0,
                    in_failover_queue BOOLEAN NOT NULL DEFAULT 0,
                    cost_multiplier TEXT NOT NULL DEFAULT '1.0',
                    limit_daily_usd TEXT,
                    limit_monthly_usd TEXT,
                    provider_type TEXT,
                    PRIMARY KEY (id, app_type)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO providers
                    (id, app_type, name, settings_config, meta, is_current,
                     in_failover_queue, cost_multiplier)
                VALUES (?, ?, ?, ?, '{}', 0, 0, '1.0')
                """,
                ("id-1", "claude", "Some Other Provider", json.dumps({"env": {}})),
            )
            conn.commit()
        finally:
            conn.close()

        # The only row is "Some Other Provider"; nothing matches "Vendor B Pro".
        cfg = ClaudeCodingTool._load_provider_from_db("Vendor B Pro")
        assert cfg == {}

    def test_load_provider_from_db_returns_empty_when_db_missing(self, tmp_path, monkeypatch):
        """cc-switch.db absent → return empty dict, never crash."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        # tmp_path/.cc-switch/ is empty (no DB file)
        cfg = ClaudeCodingTool._load_provider_from_db("Vendor B Pro")
        assert cfg == {}

    def test_load_provider_from_db_returns_empty_for_unknown_provider(self, tmp_path, monkeypatch):
        """Unknown provider name → empty dict."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        cfg = ClaudeCodingTool._load_provider_from_db("not-a-real-provider")
        assert cfg == {}

    def test_load_provider_from_db_returns_empty_on_invalid_json(self, tmp_path, monkeypatch):
        """Malformed settings_config JSON → empty dict, never crash."""
        import sqlite3
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        db_dir = tmp_path / ".cc-switch"
        db_dir.mkdir(parents=True)
        db_path = db_dir / "cc-switch.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                """
                CREATE TABLE providers (
                    id TEXT NOT NULL,
                    app_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    settings_config TEXT NOT NULL,
                    website_url TEXT,
                    category TEXT,
                    created_at INTEGER,
                    sort_index INTEGER,
                    notes TEXT,
                    icon TEXT,
                    icon_color TEXT,
                    meta TEXT NOT NULL DEFAULT '{}',
                    is_current BOOLEAN NOT NULL DEFAULT 0,
                    in_failover_queue BOOLEAN NOT NULL DEFAULT 0,
                    cost_multiplier TEXT NOT NULL DEFAULT '1.0',
                    limit_daily_usd TEXT,
                    limit_monthly_usd TEXT,
                    provider_type TEXT,
                    PRIMARY KEY (id, app_type)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO providers
                    (id, app_type, name, settings_config, meta, is_current,
                     in_failover_queue, cost_multiplier)
                VALUES (?, ?, ?, ?, '{}', 0, 0, '1.0')
                """,
                ("id-1", "claude", "Vendor B Pro", "not valid json"),
            )
            conn.commit()
        finally:
            conn.close()

        # Malformed JSON for the "Vendor B Pro" row → the JSON parse error is
        # caught and an empty dict comes back.
        cfg = ClaudeCodingTool._load_provider_from_db("Vendor B Pro")
        assert cfg == {}

    def test_provider_name_is_used_verbatim(self, tmp_path, monkeypatch):
        """The DB key is the CC Switch name, unmodified.

        The deleted indirection translated a kebab-case id
        (``vendor-a-pro``) into the row label through a hard-coded
        table. The name is now the key, so the lookup must match
        ``"Vendor A Pro"`` exactly — and a kebab approximation of it
        must NOT resolve, because no row is spelled that way.
        """
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        self._write_cc_switch_db(
            tmp_path,
            {
                "Vendor A Pro": {
                    "ANTHROPIC_BASE_URL": "https://api.vendor-a.example/anthropic",
                    "ANTHROPIC_AUTH_TOKEN": "vendor-a-pro-key",
                    "ANTHROPIC_MODEL": "Vendor A-M3",
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "Vendor A-M2.7",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "Vendor A-M3",
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": "Vendor A-M3",
                }
            },
        )

        cfg = ClaudeCodingTool._load_provider_from_db("Vendor A Pro")
        assert cfg["base_url"] == "https://api.vendor-a.example/anthropic"
        assert cfg["api_key"] == "vendor-a-pro-key"

        # Nothing normalizes the name on the way in.
        assert ClaudeCodingTool._load_provider_from_db("vendor-a-pro") == {}
        assert ClaudeCodingTool._load_provider_from_db("vendor-a-pro") == {}

    def test_named_lookup_never_answers_from_the_ambient_env(self, tmp_path, monkeypatch):
        """A named provider with no row is unavailable — not "use $ANTHROPIC_*".

        This is the property that keeps a log honest: the environment
        describes *an* endpoint and never says which provider it belongs
        to, so answering a named lookup from it would report one
        provider's name over another provider's endpoint. Measured
        2026-09-21: a call logged as ``vendor-a-pro`` with a hard-coded
        ``m2.7`` model was in fact billed by CC Switch to vendor-d-lite.
        """
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://ambient.example.com/v1")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-key")

        assert ClaudeCodingTool._load_provider_from_db("No Such Provider") == {}

    def test_unnamed_lookup_reads_the_ambient_env(self, tmp_path, monkeypatch):
        """With no name there is nothing to look up, so the env IS the config.

        This is the no-CC-Switch path: a machine with no rows still has
        a working Claude Code configuration in its environment.
        """
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://ambient.example.com/v1")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-key")

        cfg = ClaudeCodingTool._load_provider_from_db()
        assert cfg["base_url"] == "https://ambient.example.com/v1"
        assert cfg["api_key"] == "ambient-key"

    def test_unnamed_lookup_rejects_the_proxy_managed_sentinel(self, tmp_path, monkeypatch):
        """``PROXY MANAGED`` is not a credential — it names no endpoint."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://parent-proxy.invalid/anthropic")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "PROXY_MANAGED")

        assert ClaudeCodingTool._load_provider_from_db() == {}

    # ------------------------------------------------------------------
    # 2. _check_provider_availability(name)
    # ------------------------------------------------------------------

    def test_check_provider_availability_unknown_provider_returns_false(self, tmp_path, monkeypatch):
        """Unknown provider name → (False, {})."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        available, config = ClaudeCodingTool._check_provider_availability("not-a-real-provider")
        assert available is False
        assert config == {}

    def test_check_provider_availability_reads_the_named_row(self, tmp_path, monkeypatch):
        """A provider with a usable row is available, with its own credentials."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        self._write_cc_switch_db(
            tmp_path,
            {
                "Vendor A Pro": {
                    "ANTHROPIC_BASE_URL": "https://api.vendor-a.example/anthropic",
                    "ANTHROPIC_AUTH_TOKEN": "vendor-a-key",
                }
            },
        )

        available, config = ClaudeCodingTool._check_provider_availability("Vendor A Pro")
        assert available is True
        assert config["base_url"] == "https://api.vendor-a.example/anthropic"
        assert config["api_key"] == "vendor-a-key"

    def test_check_provider_availability_requires_both_url_and_key(self, tmp_path, monkeypatch):
        """A row missing the endpoint is unavailable, not half-configured."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        self._write_cc_switch_db(
            tmp_path,
            {
                "Vendor B Pro": {
                    "ANTHROPIC_AUTH_TOKEN": "test-key",
                    # ANTHROPIC_BASE_URL missing
                }
            },
        )

        available, config = ClaudeCodingTool._check_provider_availability("Vendor B Pro")
        assert available is False
        assert config == {}

    # ------------------------------------------------------------------
    # 3. _run_claude_interactive provider selection integration
    # ------------------------------------------------------------------

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_uses_the_routed_provider(self, mock_popen, monkeypatch, tmp_path):
        """The selected provider's own triple reaches the subprocess env."""
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        mock_popen.return_value = self._make_ok_proc()

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (
                True,
                {
                    "base_url": "https://api.vendor-b.example/anthropic",
                    "api_key": "vendor-b-api-key",
                    "models": {
                        "sonnet": "b-pro-5.1",
                        "haiku": "b-pro-4.7",
                        "opus": "b-pro-5.1",
                        "default": "b-pro-4.7",
                    },
                },
            )),
        ):
            tool = ClaudeCodingTool(provider_priority=["Vendor B Pro"], cwd=_REPO_ROOT)
            tool._run_claude_interactive("test")

        _, kwargs = mock_popen.call_args
        env = kwargs["env"]

        assert tool.current_call_provider == "Vendor B Pro"
        assert env["ANTHROPIC_BASE_URL"] == "https://api.vendor-b.example/anthropic"
        assert env["ANTHROPIC_API_KEY"] == "vendor-b-api-key"
        assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "b-pro-5.1"
        assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "b-pro-4.7"
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "b-pro-5.1"
        assert env["ANTHROPIC_MODEL"] == "b-pro-4.7"

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_refuses_when_no_provider_and_no_endpoint(
        self, mock_popen, monkeypatch
    ):
        """Nothing routable and nothing pinned → the call is REFUSED.

        2026-11-30 — this shape used to fall back to the parent process
        env.  That answer is not a provider: the parent carries a model
        but no endpoint, so the child would resolve the endpoint from
        its own ``~/.claude/settings.json`` — a different provider from
        the one that was asked for.  The call must fail instead of
        dispatching.
        """
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://parent-proxy.invalid/anthropic")
        monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "claude-sonnet-4-6")
        mock_popen.return_value = self._make_ok_proc()

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (False, {})),
        ):
            tool = ClaudeCodingTool(provider_priority=["Vendor B Pro"], cwd=_REPO_ROOT)
            with pytest.raises(RuntimeError) as excinfo:
                tool._run_claude_interactive("test")

        assert mock_popen.call_count == 0, (
            "a call with no provider and no endpoint must not spawn a "
            f"subprocess; {mock_popen.call_count} spawn(s) happened"
        )
        assert "Vendor B Pro" in str(excinfo.value), (
            "the failure must name the chain it could not use: "
            f"{excinfo.value!r}"
        )

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_uses_the_pinned_endpoint_when_no_provider_is_routable(
        self, mock_popen, monkeypatch
    ):
        """Nothing routable, but the caller pinned an endpoint → that is the provider.

        The pinned pair is what the child gets; the rest of the parent
        process env is inherited as before.
        """
        monkeypatch.setenv("ANTHROPIC_DEFAULT_SONNET_MODEL", "claude-sonnet-4-6")
        mock_popen.return_value = self._make_ok_proc()

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (False, {})),
        ):
            tool = ClaudeCodingTool(
                provider_priority=["Vendor B Pro"],
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT,
            )
            tool._run_claude_interactive("test")

        _, kwargs = mock_popen.call_args
        env = kwargs["env"]

        assert env["ANTHROPIC_BASE_URL"] == _PINNED_BASE_URL
        assert env["ANTHROPIC_AUTH_TOKEN"] == _PINNED_AUTH_TOKEN
        assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-sonnet-4-6"

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_routed_provider_wins_over_explicit_api_key(
        self, mock_popen, monkeypatch
    ):
        """The routed provider supplies the whole triple, not just the URL.

        2026-09-14: the provider mapping (scene → tier → chain) is the
        single source of truth, so an explicit ``api_key`` may no longer
        outrank it. The previous contract had it the other way round —
        the assertion was ``ANTHROPIC_BASE_URL`` == Vendor B's URL **and**
        ``ANTHROPIC_API_KEY`` == a foreign key, i.e. it pinned exactly
        the cross-provider triple that made every subagent dispatch die
        with ``API Error: 401`` (plan
        2026-09-04). No production caller
        passes ``api_key=``; the one real site (``agent.autonomous_coding``)
        passes a coherent ``base_url`` / ``auth_token`` pair.

        The fallback meaning of ``api_key`` — used only when nothing is
        routable — is covered by
        ``test_interactive_explicit_api_key_used_when_no_provider_routed``.
        """
        mock_popen.return_value = self._make_ok_proc()

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (
                True,
                {
                    "base_url": "https://api.vendor-b.example/anthropic",
                    "api_key": "vendor-b-key",
                    "models": {"sonnet": "b-pro-5.1"},
                },
            )),
        ):
            tool = ClaudeCodingTool(
                api_key="explicit-key", provider_priority=["Vendor B Pro"], cwd=_REPO_ROOT)
            tool._run_claude_interactive("test")

        _, kwargs = mock_popen.call_args
        env = kwargs["env"]

        assert env["ANTHROPIC_API_KEY"] == "vendor-b-key"
        assert env["ANTHROPIC_BASE_URL"] == "https://api.vendor-b.example/anthropic"

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_refuses_an_api_key_without_an_endpoint(
        self, mock_popen
    ):
        """A key on its own is not a provider — the call is REFUSED.

        2026-11-30 — the key used to survive as a "fallback" while the
        endpoint came from the child's own settings file.  That is the
        cross-provider shape this whole change removes.

        The sentinel priority list is non-empty on purpose — ``[]`` is
        falsy and the constructor would then read ``PDT_PROVIDER_PRIORITY``
        instead of using the list this test means to pin.
        """
        mock_popen.return_value = self._make_ok_proc()

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (False, {})),
        ):
            tool = ClaudeCodingTool(
                api_key="explicit-key",
                provider_priority=["__no_such_provider__"], cwd=_REPO_ROOT)
            with pytest.raises(RuntimeError):
                tool._run_claude_interactive("test")

        assert mock_popen.call_count == 0, (
            "a key without an endpoint must not spawn a subprocess; "
            f"{mock_popen.call_count} spawn(s) happened"
        )

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_explicit_api_key_used_when_no_provider_routed(
        self, mock_popen
    ):
        """With an endpoint of its own, the explicit key survives.

        The sentinel priority list is non-empty on purpose — ``[]`` is
        falsy and the constructor would then read ``PDT_PROVIDER_PRIORITY``
        instead of using the list this test means to pin.
        """
        mock_popen.return_value = self._make_ok_proc()

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (False, {})),
        ):
            tool = ClaudeCodingTool(
                api_key="explicit-key",
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                provider_priority=["__no_such_provider__"], cwd=_REPO_ROOT)
            tool._run_claude_interactive("test")

        _, kwargs = mock_popen.call_args
        assert kwargs["env"]["ANTHROPIC_API_KEY"] == "explicit-key"

    @patch("coding_tool.subprocess.Popen")
    def test_interactive_logs_provider_selection(self, mock_popen):
        """Logger receives provider selection info naming the chosen provider."""
        mock_popen.return_value = self._make_ok_proc()
        mock_logger = MagicMock()

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (
                True,
                {
                    "base_url": "https://api.vendor-b.example/anthropic",
                    "api_key": "vendor-b-key",
                    "models": {"sonnet": "b-pro-5.1"},
                },
            )),
        ):
            tool = ClaudeCodingTool(logger=mock_logger, provider_priority=["Vendor B Pro"], cwd=_REPO_ROOT)
            tool._run_claude_interactive("test")

        info_calls = [c for c in mock_logger.info.call_args_list]
        assert len(info_calls) >= 1
        assert info_calls[0][0][0] == "provider_selected"
        assert info_calls[0][1]["data"]["provider"] == "Vendor B Pro"

    # ------------------------------------------------------------------
    # 4. Fallback when the selected provider fails at runtime
    # ------------------------------------------------------------------

    @patch("coding_tool.subprocess.Popen")
    def test_rate_limit_retries_the_same_provider_before_switching(
        self, mock_popen, monkeypatch,
    ):
        """A rate limit is waited out on the SAME provider, not rotated away from.

        The refusal clears itself in seconds, so rotating away from the
        provider throws away a healthy one and re-sends the whole prompt
        to somebody else. The dispatch waits — and the wait is what the
        dispatch has to do before it asks again — and the second ask
        goes to the same provider, because it is still the one that can
        serve the work.
        """
        waits: list[float] = []
        monkeypatch.setattr(ct, "_rate_limit_sleep", waits.append)

        fail_proc = MagicMock()
        fail_proc.stdout = iter([
            json.dumps({
                "type": "result",
                "result": "Rate limit exceeded",
                "is_error": True,
                "api_error_status": "rate_limit",
            }),
        ])
        fail_proc.stderr.read.return_value = ""
        fail_proc.wait.return_value = 0

        ok_proc = MagicMock()
        ok_proc.stdout = iter([
            json.dumps({"type": "result", "result": "fallback-ok", "is_error": False}),
        ])
        ok_proc.stderr.read.return_value = ""
        ok_proc.wait.return_value = 0

        mock_popen.side_effect = [fail_proc, ok_proc]

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (
                True,
                {
                    "base_url": "https://api.vendor-b.example/anthropic",
                    "api_key": "vendor-b-key",
                    "models": {"sonnet": "b-pro-5.1"},
                },
            )),
        ):
            # Run with a clean parent env so the fallback is distinguishable.
            with patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")},
                clear=True,
            ):
                tool = ClaudeCodingTool(provider_priority=["Vendor B Pro"], cwd=_REPO_ROOT)
                result = tool.query("test")

        assert result == "fallback-ok"
        assert mock_popen.call_count == 2
        assert waits, (
            "a rate limit is waited out before the provider is asked "
            "again — the dispatch must not rotate away from a provider "
            "whose refusal clears itself in seconds"
        )

        # First call used the routed provider's endpoint.
        _, kwargs1 = mock_popen.call_args_list[0]
        assert kwargs1["env"]["ANTHROPIC_BASE_URL"] == "https://api.vendor-b.example/anthropic"

        # Second call asked the SAME provider again: the wait answered
        # the rate limit, so the provider never left the pool.
        _, kwargs2 = mock_popen.call_args_list[1]
        assert kwargs2["env"].get("ANTHROPIC_BASE_URL") == "https://api.vendor-b.example/anthropic"

    @patch("coding_tool.subprocess.Popen")
    def test_exhausted_chain_is_refused_not_a_parent_fallback(self, mock_popen):
        """A spent plan is not waited out — and the chain is not silently degraded.

        This is the contract the old test held: a provider that cannot
        serve the call must not be asked again.  What changed is the
        SECOND half: the answer is no longer the parent process config
        (2026-11-30 — that is not a provider; the child would resolve
        the endpoint from its own settings file), but a refusal.  The
        chain here has a single entry, so once it is spent there is
        nothing left to serve the call.

        What changed the REASON the provider is not asked again is
        unchanged: a spent plan is a window, so the provider is parked
        for that window rather than written into the permanent
        exclusion set — and the park is what keeps it out of the pool
        until the window rolls.
        """
        fail_proc = MagicMock()
        fail_proc.stdout = iter([
            json.dumps({
                "type": "result",
                "result": (
                    "已达到 Token Plan 用量上限："
                    "请升级 Token Plan 套餐或购买积分补充用量。(2056)"
                ),
                "is_error": True,
                "api_error_status": "429",
            }),
        ])
        fail_proc.stderr.read.return_value = ""
        fail_proc.wait.return_value = 0

        ok_proc = MagicMock()
        ok_proc.stdout = iter([
            json.dumps({"type": "result", "result": "fallback-ok", "is_error": False}),
        ])
        ok_proc.stderr.read.return_value = ""
        ok_proc.wait.return_value = 0

        mock_popen.side_effect = [fail_proc, ok_proc]

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (
                True,
                {
                    "base_url": "https://api.vendor-b.example/anthropic",
                    "api_key": "vendor-b-key",
                    "models": {"sonnet": "b-pro-5.1"},
                },
            )),
        ):
            # Run with a clean parent env so the fallback is distinguishable.
            with patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")},
                clear=True,
            ):
                tool = ClaudeCodingTool(provider_priority=["Vendor B Pro"], cwd=_REPO_ROOT)
                with pytest.raises(RuntimeError) as excinfo:
                    tool.query("test")

        assert mock_popen.call_count == 1, (
            "the spent provider must not be asked again, and the call must "
            f"not be re-dispatched against anything else; "
            f"{mock_popen.call_count} spawn(s) happened"
        )
        assert "Vendor B Pro" in str(excinfo.value), (
            "the failure must name the chain it could not use: "
            f"{excinfo.value!r}"
        )

        # The first call used the routed provider's endpoint.
        _, kwargs1 = mock_popen.call_args_list[0]
        assert kwargs1["env"]["ANTHROPIC_BASE_URL"] == "https://api.vendor-b.example/anthropic"

    @patch("coding_tool.subprocess.Popen")
    def test_query_json_fallback_to_parent_when_provider_api_error(self, mock_popen):
        """query_json also falls back to the parent config on ApiError."""
        fail_proc = MagicMock()
        fail_proc.stdout = iter([
            json.dumps({
                "type": "result",
                "result": "Rate limit exceeded",
                "is_error": True,
                "api_error_status": "rate_limit",
            }),
        ])
        fail_proc.stderr.read.return_value = ""
        fail_proc.wait.return_value = 0

        ok_proc = MagicMock()
        ok_proc.stdout = iter([
            json.dumps({"type": "result", "result": '{"key": "fallback-value"}', "is_error": False}),
        ])
        ok_proc.stderr.read.return_value = ""
        ok_proc.wait.return_value = 0

        mock_popen.side_effect = [fail_proc, ok_proc]

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (
                True,
                {
                    "base_url": "https://api.vendor-b.example/anthropic",
                    "api_key": "vendor-b-key",
                    "models": {"sonnet": "b-pro-5.1"},
                },
            )),
        ):
            with patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")},
                clear=True,
            ):
                tool = ClaudeCodingTool(provider_priority=["Vendor B Pro"], cwd=_REPO_ROOT)
                result = tool.query_json("return json")

        assert result == {"key": "fallback-value"}
        assert mock_popen.call_count == 2

    @patch("coding_tool.subprocess.Popen")
    def test_query_no_fallback_when_nothing_was_selected(self, mock_popen):
        """If no provider was selected, the call is refused before it runs.

        2026-11-30 — this used to reach the child, fail there, and
        surface as an ``ApiError``.  The provider layer now fails CLOSED
        before the dispatch: a call with no provider and no endpoint of
        its own is refused, so there is no child to fail.
        """
        mock_proc = MagicMock()
        mock_proc.stdout = iter([
            json.dumps({
                "type": "result",
                "result": "Some API error",
                "is_error": True,
                "api_error_status": "unknown",
            }),
        ])
        mock_proc.stderr.read.return_value = ""
        mock_proc.wait.return_value = 0
        mock_popen.return_value = mock_proc

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (False, {})),
        ):
            tool = ClaudeCodingTool(
                provider_priority=["__no_such_provider__"], cwd=_REPO_ROOT)
            with pytest.raises(RuntimeError) as exc_info:
                tool.query("test")

        assert "__no_such_provider__" in str(exc_info.value), (
            "the failure must name the chain it could not use: "
            f"{exc_info.value!r}"
        )
        # Nothing was dispatched — no fallback retry, and no child.
        assert mock_popen.call_count == 0

    @patch("coding_tool.subprocess.Popen")
    def test_query_no_infinite_fallback_loop(self, mock_popen):
        """The chain is exhausted once; there is no second round of asking.

        2026-11-30 — the retry used to fall back to the parent config
        and then fail there with an ``ApiError``.  The provider layer
        now fails CLOSED: once the only entry of the chain is out of
        the pool, the retry has no provider to dispatch to and is
        refused.  Either way the loop terminates after one round.
        """
        def _make_fail_proc():
            p = MagicMock()
            p.stdout = iter([
                json.dumps({
                    "type": "result",
                    "result": "Error",
                    "is_error": True,
                    "api_error_status": "rate_limit",
                }),
            ])
            p.stderr.read.return_value = ""
            p.wait.return_value = 0
            return p

        mock_popen.side_effect = [
            _make_fail_proc(), _make_fail_proc(), _make_fail_proc(),
        ]

        with patch.object(
            ClaudeCodingTool,
            "_check_provider_availability",
            staticmethod(lambda name: (
                True,
                {
                    "base_url": "https://api.vendor-b.example/anthropic",
                    "api_key": "vendor-b-key",
                    "models": {"sonnet": "b-pro-5.1"},
                },
            )),
        ):
            with patch.dict(
                os.environ,
                {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")},
                clear=True,
            ):
                tool = ClaudeCodingTool(provider_priority=["Vendor B Pro"], cwd=_REPO_ROOT)
                with pytest.raises(RuntimeError):
                    tool.query("test")

        # The provider was asked exactly once; the retry found nothing
        # left in the chain and refused, so there is no second round.
        assert mock_popen.call_count == 1, (
            "the exhausted chain must not be asked again; "
            f"{mock_popen.call_count} spawn(s) happened"
        )


def test_interactive_dispatch_has_no_hardcoded_provider_branches():
    """Static check: the dispatch selects providers by name, not by literal branch.

    The deleted per-provider wrappers were resolved by *deriving a method
    name from the provider key* (``vendor-b-pro`` →
    ``getattr(tool, "_check_vendor-b_glm_availability")``), which made a
    provider's existence depend on a Python method existing — the
    opposite of what a config file is for. The dispatch must stay
    branch-free: one loop over candidate names, one checker.
    """
    import inspect

    from coding_tool import ClaudeCodingTool

    source = inspect.getsource(ClaudeCodingTool._run_claude_interactive)
    assert 'prov_key == "vendor-b"' not in source, (
        "_run_claude_interactive still has a hardcoded 'if prov_key == \"vendor-b\"' branch"
    )
    assert 'prov_key == "vendor-a-pro"' not in source, (
        "_run_claude_interactive still has a hardcoded vendor-a-pro branch"
    )
    assert "PROVIDER_REGISTRY" not in source, (
        "_run_claude_interactive still dispatches through the deleted registry"
    )
    assert "_check_provider_availability(" in source, (
        "_run_claude_interactive must check candidates through the single "
        "name-keyed checker"
    )


# ---------------------------------------------------------------------------
# TDD: no hardcoded provider identifiers in coding_tool.py (task 11/12)
# ---------------------------------------------------------------------------


def test_no_bare_vendor_b_in_coding_tool():
    """Static scan reports no hardcoded provider identifiers in coding_tool.py."""
    project_root = Path(__file__).parent.parent.parent.parent
    result = subprocess.run(
        [
            sys.executable,
            "scripts/scanners/scan_hardcoded_provider_ids.py",
            "--file",
            "backend/coding_tool.py",
        ],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        # The only subprocess in this file that no ``@patch`` covers, so
        # the 28 ``Popen`` mocks do nothing for it. Without a timeout
        # ``communicate()`` waits for an EOF that a wedged child never
        # sends, and the whole shard goes with it — which is what a
        # 45-minute CI reap with no log and no artifact looks like from
        # the outside. The scan takes 0.05s; anything near the ceiling
        # means it is stuck, not slow.
        timeout=60,
    )
    assert result.returncode == 0, (
        f"scan_hardcoded_provider_ids found violations in coding_tool.py:\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


# ---------------------------------------------------------------------------
# M1 consolidation: query() must use _run_claude_interactive exclusively,
# and the legacy ``_run_claude`` / ``_query_with_retry`` paths must be gone.
# ---------------------------------------------------------------------------


@patch("coding_tool.subprocess.Popen")
def test_query_returns_str_from_interactive_tuple(mock_popen):
    """query() unwraps the (text, session_id) tuple returned by interactive.

    Confirms the M1 consolidation of query() onto the interactive path:
    the new method returns a tuple, but the public ``query`` API must
    still return a plain ``str`` (its 30 callers depend on it).
    """
    mock_proc = MagicMock()
    mock_proc.stdin = MagicMock()
    mock_proc.stdout = iter([
        json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}),
        json.dumps({"type": "result", "result": "the-answer", "is_error": False}),
    ])
    mock_proc.stderr.read.return_value = ""
    mock_proc.wait.return_value = 0
    mock_popen.return_value = mock_proc

    tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
    result = tool.query("hello")
    assert result == "the-answer"
    assert isinstance(result, str)


@patch("coding_tool.ClaudeCodingTool._check_provider_availability")
@patch("coding_tool.subprocess.Popen")
def test_query_interactive_pins_a_session_id_and_never_resumes(
    mock_popen, mock_check_provider
):
    """A first attempt pins its own session id, and does not resume one.

    The id has to be ours: a CLI-chosen id is never handed back on the
    failure path, so a provider switch would have nothing to resume. What
    must NOT appear is ``--resume`` — this is a new conversation, not a
    re-opened one.
    """
    mock_check_provider.return_value = (
        True,
        {
            "base_url": "https://example.com",
            "api_key": "k",
            "models": {"sonnet": "m", "haiku": "m", "opus": "m", "default": "m"},
        },
    )
    mock_proc = MagicMock()
    mock_proc.stdin = MagicMock()
    mock_proc.stdout = iter([
        json.dumps({"type": "system", "subtype": "init", "session_id": "x"}),
        json.dumps({"type": "result", "result": "ok", "is_error": False}),
    ])
    mock_proc.stderr.read.return_value = ""
    mock_proc.wait.return_value = 0
    mock_popen.return_value = mock_proc

    tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
    tool.query("hello")

    call_args = mock_popen.call_args
    cmd = call_args[1]["args"] if "args" in call_args[1] else call_args[0][0]
    assert "--resume" not in cmd
    assert "--session-id" in cmd, (
        "the dispatch pins the id of the session it opens so a provider "
        "switch has something to resume"
    )
    pinned = cmd[cmd.index("--session-id") + 1]
    # ``--session-id`` rejects the undashed uuid4().hex form
    # ("Invalid session ID"); only the 8-4-4-4-12 form is accepted.
    assert re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", pinned
    ), f"--session-id {pinned!r} is not the dashed uuid the CLI accepts"


@patch("coding_tool.subprocess.Popen")
def test_query_interactive_no_print_flag(mock_popen):
    """query() never launches ``claude -p`` / ``--print``.

    The legacy --print path was the entire motivation for deleting
    ``_run_claude``. This guards against future regressions that re-add
    the --print flag (which would strip the LLM's Read/Bash/Edit
    tool access).
    """
    mock_proc = MagicMock()
    mock_proc.stdin = MagicMock()
    mock_proc.stdout = iter([
        json.dumps({"type": "system", "subtype": "init", "session_id": "x"}),
        json.dumps({"type": "result", "result": "ok", "is_error": False}),
    ])
    mock_proc.stderr.read.return_value = ""
    mock_proc.wait.return_value = 0
    mock_popen.return_value = mock_proc

    tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
    tool.query("hello")

    call_args = mock_popen.call_args
    cmd = call_args[1]["args"] if "args" in call_args[1] else call_args[0][0]
    # ``-p`` is a Claude Code shortcut for ``--print``. In interactive
    # mode the launcher builds ``claude --verbose --output-format stream-json
    # --permission-mode bypassPermissions ...`` — ``-p`` / ``--print`` MUST
    # be absent as standalone argv elements.
    assert "-p" not in cmd, f"claude -p (legacy --print) detected in cmd: {cmd}"
    assert "--print" not in cmd


def test_run_claude_method_removed():
    """Static guard: the legacy ``_run_claude`` method has been deleted.

    After the M1 consolidation of query() onto ``_run_claude_interactive``,
    there is no longer a need for two parallel launchers. ``_run_claude``
    existed only as the --print implementation; its deletion is the
    whole point of the M1 cleanup.
    """
    assert not hasattr(ClaudeCodingTool, "_run_claude"), (
        "legacy _run_claude (--print mode) must be removed; "
        "query() / query_json() both use _run_claude_interactive"
    )


def test_query_with_retry_method_removed():
    """Static guard: the legacy ``_query_with_retry`` method has been deleted.

    ``_query_internal_m1`` (added with the M1 consolidation) owns the
    same retry / provider-fallback semantics as the old
    ``_query_with_retry``, but drives ``_run_claude_interactive``
    directly. Keeping both creates a maintenance trap where one path
    silently diverges from the other.
    """
    assert not hasattr(ClaudeCodingTool, "_query_with_retry"), (
        "legacy _query_with_retry (--print mode retry path) must be removed; "
        "_query_internal_m1 owns the equivalent M1 retry loop"
    )


@patch("coding_tool.ClaudeCodingTool._check_provider_availability")
@patch("coding_tool.subprocess.Popen")
def test_query_timeout_fallback_resumes_the_same_session(
    mock_popen, mock_check_provider
):
    """On timeout, query() retries by RESUMING the session that timed out.

    M1 path: the timeout-driven provider fallback used to spawn a new
    claude process with a brand-new session, which re-sent the whole
    prompt and paid for the sub-agent's work so far twice. It now re-opens
    the session the timed-out attempt was using, so the retry continues
    instead of restarting.

    The cost is deliberate and worth stating: the resumed conversation
    carries the previous provider's turns, so the next provider does read
    them. That is inherent to continuing a session across a provider
    switch, and it is what makes the work salvageable. Provider selection
    is still re-decided for the retry — only the conversation is shared.
    """
    mock_check_provider.return_value = (False, {})

    # First process hangs (no stdout → idle kill).
    hanging_proc = MagicMock()
    hanging_proc.stdin = MagicMock()
    hanging_proc.stdout = iter([])
    hanging_proc.stderr.read.return_value = ""
    hanging_proc.wait.return_value = 0
    hanging_proc.poll.return_value = None

    # Second process succeeds after fallback to parent env.
    ok_proc = MagicMock()
    ok_proc.stdin = MagicMock()
    ok_proc.stdout = iter([
        json.dumps({"type": "system", "subtype": "init", "session_id": "y"}),
        json.dumps({"type": "result", "result": "fallback-ok", "is_error": False}),
    ])
    ok_proc.stderr.read.return_value = ""
    ok_proc.wait.return_value = 0
    mock_popen.side_effect = [hanging_proc, ok_proc]

    with patch.dict(
        os.environ,
        {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")},
        clear=True,
    ):
        tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
        call_count = {"n": 0}

        def fake_interactive(prompt, *args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                tool.current_call_provider = "vendor-b-pro"
                raise TimeoutError("simulated timeout")
            return ("fallback-ok", "session-y", {})

        fake_mock = MagicMock(side_effect=fake_interactive)
        with patch.object(tool, "_run_claude_interactive", fake_mock):
            result = tool.query("hello", timeout=10)
        assert result == "fallback-ok"
        assert call_count["n"] == 2
        first_kwargs = fake_mock.call_args_list[0].kwargs
        second_kwargs = fake_mock.call_args_list[1].kwargs
        assert first_kwargs.get("resume") is False, (
            "the first attempt opens a session, it does not resume one"
        )
        assert second_kwargs.get("resume") is True, (
            "the provider switch must re-open the session the timed-out "
            "attempt was using, not start a new one"
        )
        assert second_kwargs.get("session_id") == first_kwargs.get("session_id"), (
            "it must resume THAT session — a new --session-id restarts the "
            "task from nothing and re-pays for the work already done"
        )


@patch("coding_tool.ClaudeCodingTool._check_provider_availability")
@patch("coding_tool.subprocess.Popen")
def test_query_api_error_fallback_resumes_the_same_session(
    mock_popen, mock_check_provider
):
    """On ApiError, query() switches provider by RESUMING the old session.

    2026-10-21: this used to assert the opposite — "a fresh subprocess
    (no session resume)" — on the reasoning that a provider which errored
    out never ran the turn, so there was no conversation to continue. That
    reasoning only holds for an error raised *before* the model produced
    anything. A capacity error (429/402/503/529) is raised *after* the
    sub-agent has been working: the observed one came 52 rounds and 38
    minutes into the task. Re-sending the prompt into a brand-new
    session paid for every one of those rounds twice.

    So the provider switch resumes now, the same way the timeout switch
    already did.
    """
    mock_check_provider.return_value = (
        True,
        {
            "base_url": "https://example.com",
            "api_key": "k",
            "models": {"sonnet": "m", "haiku": "m", "opus": "m", "default": "m"},
        },
    )

    ok_proc = MagicMock()
    ok_proc.stdin = MagicMock()
    ok_proc.stdout = iter([
        json.dumps({"type": "system", "subtype": "init", "session_id": "z"}),
        json.dumps({"type": "result", "result": "fallback-ok", "is_error": False}),
    ])
    ok_proc.stderr.read.return_value = ""
    ok_proc.wait.return_value = 0
    mock_popen.return_value = ok_proc

    call_count = {"n": 0}

    def fake_interactive(prompt, *args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 1:
            tool.current_call_provider = "vendor-b-pro"
            raise ApiError("rate_limit", status="rate_limit")
        return ("fallback-ok", "session-z", {})

    tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
    fake_mock = MagicMock(side_effect=fake_interactive)
    with patch.object(tool, "_run_claude_interactive", fake_mock):
        result = tool.query("hello")
    assert result == "fallback-ok"
    assert call_count["n"] == 2
    first_kwargs = fake_mock.call_args_list[0].kwargs
    second_kwargs = fake_mock.call_args_list[1].kwargs
    assert second_kwargs.get("resume") is True, (
        "the switch must resume the session the failed attempt was using — "
        "a fresh session re-sends the whole prompt and re-pays for every "
        "round the sub-agent already did"
    )
    assert second_kwargs.get("session_id") == first_kwargs.get("session_id"), (
        "it must resume THAT session; re-pinning a new id is not a resume"
    )
    assert "vendor-b-pro" in (second_kwargs.get("excluded_providers") or []), (
        "the switch must still exclude the provider that failed"
    )




def test_query_internal_m1_api_error_falls_back_instead_of_name_error(monkeypatch):
    """A provider ApiError must fall through to the next provider.

    2026-09-23: the ``except ApiError`` handler in ``_query_internal_m1``
    logged ``remaining_after_exclusion`` computed from ``scene_chain`` —
    a local variable of ``_run_claude_interactive``, not of that method.
    The ``NameError`` fired *inside* the handler, so ``return _call(
    excluded=new_excluded)`` never ran and a recoverable provider error
    (Vendor A 402 "insufficient balance") became a hard task failure
    reading ``name 'scene_chain' is not defined``. Tasks 9 and 14-3 of
    the 0921 plan died that way, and the executor stopped with
    "No schedulable micro-layer found".

    The fix reports ``excluded_after_failure`` (what this scope knows)
    instead of a chain it cannot see. This test drives the handler and
    asserts the retry actually happens.
    """
    monkeypatch.setattr(
        ClaudeCodingTool, "_load_provider_from_db",
        staticmethod(lambda provider_name: {}),
    )
    monkeypatch.setattr(
        ct, "_park_provider_after_error", lambda provider, exc: 60.0,
    )

    tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
    tool.logger = MagicMock()
    tool.current_call_provider = "Vendor A API"

    attempts = []

    def fake_resilient(self, prompt, system_instruction=None, session_id=None,
                       resume=False, excluded_providers=None,
                       total_timeout=None, allowed_tools=None, scene=None):
        attempts.append(list(excluded_providers or []))
        if len(attempts) == 1:
            self.current_call_provider = "Vendor A API"
            raise ApiError("402 insufficient balance", status="402")
        return ("RECOVERED", "session-x")

    monkeypatch.setattr(
        ClaudeCodingTool, "_run_interactive_resilient", fake_resilient,
    )

    out = tool._query_internal_m1(
        "prompt", None, None, start_time=0.0, prompt_len=6,
    )

    assert out == "RECOVERED", (
        "the ApiError handler must retry with the failed provider "
        "excluded and return the retry's result"
    )
    assert len(attempts) == 2, (
        f"expected exactly one retry; attempts={attempts}"
    )
    assert "Vendor A API" in attempts[1], (
        f"the failed provider must be excluded on the retry; got {attempts[1]}"
    )


# ---------------------------------------------------------------------------
# The prompt must reach the child BEFORE anything that can block (2026-11-09)
# ---------------------------------------------------------------------------
#
# 2026-11-09: a VP-010 code review came back FAILED with no review in it at
# all.  The coding-tool child had been spawned and its dispatch registered,
# but the prompt was written to the child's stdin only AFTER the
# registration — and the registration blocks (a process identity probe plus
# a write to the plan's process ledger).  When that took longer than the
# CLI's grace period for the first byte of stdin, the CLI gave up:
#
#   Warning: no stdin data received in 3s, proceeding without it
#   Error: Input must be provided either through stdin or as a prompt
#   argument when using --print
#
# The parent then wrote into a pipe whose reader was gone (BrokenPipeError,
# swallowed) and read nothing back: no review, empty details, exit code 1.
#
# Fifteen code-review dispatches were spawned inside a single second in that
# round, so the ledger writes they queued behind were exactly the kind of
# contention that pushes a registration past the CLI's grace period.

#: A stand-in for the Claude Code CLI.  The real CLI waits a short grace
#: period for the FIRST BYTE on stdin and gives up when it does not arrive;
#: this double reproduces that, with the grace period shortened so the test
#: stays fast.
_FAKE_CLAUDE_TEMPLATE = r'''#!@@PYTHON@@
"""Stand-in for the Claude Code CLI's piped-stdin behaviour."""
import json
import os
import select
import sys

GRACE = float(os.environ.get("FAKE_CLAUDE_GRACE", "1.0"))
ready, _, _ = select.select([sys.stdin], [], [], GRACE)
if not ready:
    sys.stderr.write(
        "Warning: no stdin data received in "
        + str(GRACE)
        + "s, proceeding without it\n"
    )
    sys.stderr.write(
        "Error: Input must be provided either through stdin or as a "
        "prompt argument when using --print\n"
    )
    sys.exit(1)
sys.stdin.read()
sys.stdout.write(
    json.dumps({
        "type": "system",
        "subtype": "init",
        "session_id": "11111111-2222-3333-4444-555555555555",
    }) + "\n"
)
sys.stdout.write(
    json.dumps({"type": "result", "result": "ok", "is_error": False}) + "\n"
)
sys.stdout.flush()
'''


def _install_fake_claude(tmp_path, monkeypatch, script: str) -> None:
    """Put an executable ``claude`` first on ``PATH``."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "claude"
    fake.write_text(script, encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv(
        "PATH", str(bindir) + os.pathsep + os.environ.get("PATH", "")
    )


def _plan_dir_for(tmp_path, monkeypatch, plan_id: str) -> Path:
    """Point the plan machinery at a throwaway plans root.

    The dispatch writes its process ledger under ``<plans>/<plan_id>/``,
    so the directory has to exist — a plan that has no directory on disk
    has no ledger to write to.
    """
    plans_dir = tmp_path / "plans"
    plan_dir = plans_dir / plan_id
    plan_dir.mkdir(parents=True)
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans_dir))
    monkeypatch.setenv("PDT_PLAN_ID", plan_id)
    return plan_dir


def test_a_blocking_registration_must_not_starve_the_child_of_its_prompt(
    tmp_path, monkeypatch,
):
    """The child must get its prompt even when the registration blocks.

    The registration is the part of the dispatch that can block (process
    identity probe + plan process ledger write).  The child is the part
    that can give up: the CLI waits a short grace period for the first
    byte of stdin and exits 1 when it does not arrive.  When the two
    overlap, the review comes back with no content at all — which is
    exactly what the failed VP-010 round looked like.
    """
    plan_id = "20260101-stdinorder"
    plan_dir = _plan_dir_for(tmp_path, monkeypatch, plan_id)
    monkeypatch.setenv("FAKE_CLAUDE_GRACE", "1.0")
    _install_fake_claude(
        tmp_path, monkeypatch,
        _FAKE_CLAUDE_TEMPLATE.replace("@@PYTHON@@", sys.executable),
    )
    monkeypatch.setattr(
        ClaudeCodingTool, "_load_provider_from_db",
        staticmethod(lambda provider_name: {}),
    )

    # Slow the blocking half of the registration down past the CLI's
    # grace period.  Everything else about the registration still runs.
    real_record = ct._record_dispatch_process

    def _slow_record(plan, handle, scoped_tool):
        time.sleep(2.0)
        return real_record(plan, handle, scoped_tool)

    monkeypatch.setattr(ct, "_record_dispatch_process", _slow_record)

    tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
    result, _session_id, _meta = tool._run_claude_interactive(
        "please review this", idle_timeout=30, total_timeout=30,
    )

    assert result == "ok", (
        "the prompt must be fed before the registration can block: a child "
        "that gave up waiting for stdin produces no output at all"
    )

    # The registration must still happen — the fix moves it later, it
    # does not skip it.
    ledger = plan_dir / "process_ledger.jsonl"
    assert ledger.exists(), "the dispatch must still write the plan ledger"
    events = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(e.get("event") == "spawn" for e in events), (
        "the dispatch must still be registered on the plan's ledger; got "
        f"{events!r}"
    )


def test_the_prompt_is_written_before_the_dispatch_registration(monkeypatch):
    """The exact order, pinned: spawn → live register → feed → register.

    ``register_live_dispatch`` stays ahead of the feed — it is a dict
    write, no I/O — and the registration, the part that blocks, goes
    after it.
    """
    order = []
    written = []

    mock_proc = MagicMock()
    mock_proc.stdin.write.side_effect = lambda data: (
        order.append("stdin_write"), written.append(data)
    )
    mock_proc.stdin.close.side_effect = lambda: order.append("stdin_close")
    mock_proc.stdout = iter([
        json.dumps({"type": "system", "subtype": "init", "session_id": "z"}),
        json.dumps({"type": "result", "result": "ok", "is_error": False}),
    ])
    mock_proc.stderr.read.return_value = ""
    mock_proc.wait.return_value = 0
    mock_proc.poll.return_value = 0

    def _fake_popen(*args, **kwargs):
        order.append("spawn")
        return mock_proc

    def _fake_live_register(tool):
        order.append("live_register")

    def _fake_register(scoped_tool, plan_id):
        order.append("dispatch_register")
        return None, None

    monkeypatch.setattr(ct.subprocess, "Popen", _fake_popen)
    monkeypatch.setattr(ct, "register_live_dispatch", _fake_live_register)
    monkeypatch.setattr(ct, "_register_dispatch", _fake_register)
    monkeypatch.setattr(
        ClaudeCodingTool, "_load_provider_from_db",
        staticmethod(lambda provider_name: {}),
    )

    tool = ClaudeCodingTool(
                base_url=_PINNED_BASE_URL,
                auth_token=_PINNED_AUTH_TOKEN,
                cwd=_REPO_ROOT)
    tool._run_claude_interactive("the prompt")

    assert order[0] == "spawn"
    assert any("the prompt" in chunk for chunk in written), (
        f"the prompt must reach the child's stdin; wrote {written!r}"
    )
    assert order.index("live_register") < order.index("stdin_write"), (
        "the child must be reachable for a cooperative stop before it is "
        f"fed; order={order!r}"
    )
    assert order.index("stdin_write") < order.index("stdin_close")
    assert order.index("stdin_close") < order.index("dispatch_register"), (
        "the registration blocks (identity probe + ledger write); feeding "
        "the prompt after it can starve the child of its prompt; "
        f"order={order!r}"
    )
