"""Provider fallback must fail closed, and the endpoint must be pinned.

What this pins
--------------
1. A call that resolves NO provider and pins NO endpoint of its own
   must NOT dispatch — whether or not it names a model.  The endpoint
   would come from the child's own ``~/.claude/settings.json`` — which
   on this fleet points at the CC Switch proxy — so the child would run
   one provider's model against another provider's endpoint, or silently
   bypass the routed provider.  There is no degraded form of that: the
   call must fail.

2. A call that DID resolve a provider must pin that endpoint in a
   ``--settings`` payload.  Claude Code's precedence is ``--settings`` >
   ``~/.claude/settings.json`` > the process environment, so without the
   payload the user's own settings file decides the endpoint and the
   routed provider is silently bypassed.

3. The two repair-generator LLM calls must name their scene, so the
   scene's tier table decides which provider serves them.

The tests drive the production entry point — ``_run_claude_interactive``
— with the subprocess launcher mocked, and they read the artifact that
ships (the settings file the child would receive), not an internal
helper's return value.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from coding_tool import ClaudeCodingTool  # noqa: E402

#: The checkout these tests run in.  Every coding tool built here names
#: it as its working root — the tool cannot be born without one.
_REPO_ROOT = Path(__file__).resolve().parents[2]

_INIT_EVENT = json.dumps(
    {
        "type": "system",
        "subtype": "init",
        "session_id": "00000000-0000-0000-0000-000000000000",
    }
)
_RESULT_EVENT = json.dumps({"type": "result", "result": "ok", "is_error": False})


def _mock_process():
    proc = MagicMock()
    proc.stdin = MagicMock()
    proc.stdout = iter([_INIT_EVENT, _RESULT_EVENT])
    proc.stderr.read.return_value = ""
    proc.wait.return_value = 0
    proc.poll.return_value = 0
    return proc


def _dispatch(tool, prompt: str = "hi"):
    """Run one dispatch; return ``(cmd, written_settings_or_None)``."""
    with patch("coding_tool.subprocess.Popen") as popen:
        popen.return_value = _mock_process()
        tool._run_claude_interactive(prompt)
        cmd = list(popen.call_args[1].get("args") or popen.call_args[0][0])

    if "--settings" not in cmd:
        return cmd, None
    path = Path(cmd[cmd.index("--settings") + 1])
    written = json.loads(path.read_text(encoding="utf-8"))
    try:
        path.unlink()
    except OSError:
        pass
    return cmd, written


def _no_provider_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing names an endpoint: no chain, no CC Switch, no ambient env."""
    monkeypatch.setattr(
        ClaudeCodingTool, "_get_live_provider_priority",
        staticmethod(lambda *a, **k: []),
    )
    monkeypatch.setattr(
        ClaudeCodingTool, "_load_cc_switch_current_provider",
        staticmethod(lambda *a, **k: None),
    )
    monkeypatch.setattr(
        ClaudeCodingTool, "_load_provider_from_env",
        staticmethod(lambda *a, **k: {}),
    )


class TestNoProviderFailsClosed:
    """A model without an endpoint must not reach a subprocess."""

    @pytest.mark.parametrize("model", ["m2.7", None])
    def test_a_model_with_no_provider_and_no_endpoint_raises(
        self, monkeypatch: pytest.MonkeyPatch, model
    ) -> None:
        """No provider and no endpoint of its own: the call must fail.

        Nothing names an endpoint — no priority chain, no CC Switch
        current provider, no ambient provider config — so the child
        would resolve the endpoint from its own settings file while the
        model comes from here.  The call must fail instead.

        The contract is UNCONDITIONAL: it does not depend on whether
        the call names a model.  With ``model="m2.7"`` the child would
        run this provider's model against a different provider's
        endpoint; with ``model=None`` the endpoint would still come
        from the child's own settings file, silently bypassing the
        routed provider.  Both are refusals.
        """
        _no_provider_at_all(monkeypatch)

        tool = ClaudeCodingTool(model=model, cwd=_REPO_ROOT)

        with patch("coding_tool.subprocess.Popen") as popen:
            popen.return_value = _mock_process()
            with pytest.raises(RuntimeError) as excinfo:
                tool._run_claude_interactive("hi")

        assert popen.call_count == 0, (
            "a call with no provider must not spawn a subprocess: "
            f"{popen.call_count} spawn(s) happened"
        )
        message = str(excinfo.value)
        assert "provider_priority" in message, (
            f"the failure must name the chain it could not use: {message!r}"
        )
        assert "excluded" in message, (
            f"the failure must name the excluded providers: {message!r}"
        )
        assert "scene" in message, (
            f"the failure must name the scene in effect: {message!r}"
        )

    def test_an_explicit_base_url_is_still_allowed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The caller's own endpoint is an answer — it must not be refused.

        ``SubagentConfig`` passes ``base_url`` / ``auth_token``; that
        pair IS the provider for the call, and the dispatch writes it
        into the child's environment (and, from here on, into the
        ``--settings`` payload).
        """
        _no_provider_at_all(monkeypatch)

        tool = ClaudeCodingTool(
            model="m2.7",
            base_url="https://pinned.example/anthropic",
            auth_token="sk-pinned",
            cwd=_REPO_ROOT,
        )

        cmd, written = _dispatch(tool)
        assert "--settings" in cmd, (
            f"an explicitly pinned endpoint must be pinned in --settings: {cmd!r}"
        )
        assert written["env"]["ANTHROPIC_BASE_URL"] == "https://pinned.example/anthropic"


class TestProviderSelectedPinsTheEndpoint:
    """A routed provider must be pinned where the CLI reads it."""

    def test_the_endpoint_rides_in_the_settings_payload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--settings`` outranks ``~/.claude/settings.json``.

        Without the payload the user's own settings file decides the
        endpoint, and the routed provider is bypassed — the symptom
        this whole change exists to remove.
        """
        monkeypatch.setattr(
            ClaudeCodingTool, "_get_live_provider_priority",
            staticmethod(lambda *a, **k: ["Vendor A Pro"]),
        )
        monkeypatch.setattr(
            ClaudeCodingTool, "_load_cc_switch_current_provider",
            staticmethod(lambda *a, **k: None),
        )
        monkeypatch.setattr(
            ClaudeCodingTool, "_load_provider_from_db",
            staticmethod(lambda provider_name=None: {
                "base_url": "https://api.example/anthropic",
                "api_key": "k",
                "models": {"default": "m"},
            }),
        )

        tool = ClaudeCodingTool(cwd=_REPO_ROOT)  # no settings template

        cmd, written = _dispatch(tool)

        assert "--settings" in cmd, (
            f"a provider-selected call must pass --settings: {cmd!r}"
        )
        assert written is not None
        assert written["env"]["ANTHROPIC_BASE_URL"] == "https://api.example/anthropic", (
            "the settings payload must carry the routed endpoint: "
            f"{written.get('env')!r}"
        )


class TestRepairGeneratorNamesItsScene:
    """Both repair-generator calls must name the scene they run under."""

    def test_the_test_command_fill_call_names_its_scene(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import repair_generator

        recorded = []

        def _fake_query_json_in_session(tool, session, **kwargs):
            recorded.append(kwargs)
            raise RuntimeError("stop here — the scene is what this test reads")

        monkeypatch.setattr(
            repair_generator, "query_json_in_session", _fake_query_json_in_session
        )

        generator = repair_generator.RepairTaskGenerator.__new__(
            repair_generator.RepairTaskGenerator
        )
        generator.coding_tool = MagicMock()
        generator.plan_dir = tmp_path
        generator.project_dir = tmp_path
        generator._verification_plan_points = lambda: {}
        generator._resolve_repair_test_command = lambda *a, **k: ("", "missing")

        generator._fill_missing_test_commands(
            [{"failed_vp_id": "VP-1"}],
            [{"id": "VP-1", "actual_result": "boom", "evidence": []}],
            1,
        )

        assert recorded, "the fill loop must have called the model"
        assert recorded[0].get("scene") == "verification_command_audit", (
            f"the test_command fill must name its scene: {recorded[0]!r}"
        )

    def test_the_repair_generation_call_names_its_scene(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import repair_generator

        recorded = []

        def _fake_query_json_in_session(tool, session, **kwargs):
            recorded.append(kwargs)
            raise RuntimeError("stop here — the scene is what this test reads")

        monkeypatch.setattr(
            repair_generator, "query_json_in_session", _fake_query_json_in_session
        )

        generator = repair_generator.RepairTaskGenerator.__new__(
            repair_generator.RepairTaskGenerator
        )
        generator.coding_tool = MagicMock()
        generator.plan_dir = tmp_path
        generator.project_dir = tmp_path
        generator._guard_failures = lambda plan_id, records, fp, round_number: [
            {
                "id": "VP-1",
                "title": "broken",
                "priority": "high",
                "actual_result": "boom",
                "evidence": [],
            }
        ]
        generator._failure_records = lambda *a, **k: []
        generator._held_fingerprint = lambda *a, **k: None

        with pytest.raises(Exception):
            generator.generate_repair_contents(
                failed_vps=[{
                    "id": "VP-1",
                    "title": "broken",
                    "priority": "high",
                    "actual_result": "boom",
                    "evidence": [],
                }],
                round_number=1,
                plan_intent=[],
            )

        assert recorded, "the content call must have reached the model"
        assert recorded[0].get("scene") == "repair_generation", (
            f"the repair generation call must name its scene: {recorded[0]!r}"
        )
