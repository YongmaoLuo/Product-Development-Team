"""2026-12-05 — the repair-content reply observability must be behaviour-neutral.

The incident: plan ``20261202-perpetual-mock-1`` round 1 had four FAILED
verification points, the model answered with a well-formed envelope, and
``generate_repair_contents`` still raised ``RepairGenerationError``
("returned no usable task"). Nothing in the run recorded what the reply
actually was, so the drop could not be attributed.

The instrumentation added for that (``_repair_reply_fingerprint`` /
``_repair_reply_drop_counts`` / ``_persist_repair_raw_reply``, called
around the parse in ``generate_repair_contents``) is only worth having if
it cannot change a verdict. These cases pin that:

* the logged path returns / raises exactly what the unlogged pipeline
  (``_parse_repair_contents_response`` → ``one_row_per_defect``) does,
  byte for byte, for every reply shape that has a different outcome;
* the reply and the failed-VP list are not mutated by the instrumentation;
* the raw reply lands on disk verbatim, including on the raising path;
* retention keeps the five most recent rounds.

The reference rows are compared on the keys the parser owns and that no
downstream step rewrites (``files_to_modify`` / ``test_command`` are
filled in after the parse by ``_fill_missing_files_to_modify`` and the
bounded fill loop, so they are excluded from the byte comparison and
checked separately).
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import repair_generator  # noqa: E402
from repair_generator import (  # noqa: E402
    RepairGenerationError,
    RepairTaskGenerator,
    _parse_repair_contents_response,
    one_row_per_defect,
)

#: Parser-owned keys no downstream step rewrites.
_PARSER_OWNED_KEYS = (
    "failed_vp_id",
    "title",
    "description",
    "acceptance_criteria",
    "priority_hint",
    "execution_group_hint",
    "intent_check",
    "test_command_source",
)


def _failed_vp(vp_id: str) -> dict:
    return {
        "id": vp_id,
        "title": f"failure {vp_id}",
        "priority": "high",
        "actual_result": "assert 0 == 1",
        "evidence": "tests/test_x.py::test_y",
    }


class _ScriptedTool:
    """``coding_tool`` double: always answers with the same reply."""

    def __init__(self, reply):
        self.calls = 0
        self._reply = reply

    def query_json(self, **kwargs):
        self.calls += 1
        return copy.deepcopy(self._reply)


def _generator(tmp_path: Path, reply) -> RepairTaskGenerator:
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    return RepairTaskGenerator(_ScriptedTool(reply), plan_dir, project_dir)


def _reference(reply, failed_vps, round_number=1):
    """The pipeline WITHOUT any instrumentation."""
    contents = _parse_repair_contents_response(reply, failed_vps)
    return one_row_per_defect(contents, round_number)


def _projected(rows):
    return json.dumps(
        [{k: row.get(k) for k in _PARSER_OWNED_KEYS} for row in rows],
        ensure_ascii=False, sort_keys=True,
    )


_REPLIES = {
    "usable": {
        "tasks": [{
            "failed_vp_id": "VP-010",
            "title": "fix it",
            "description": "do the thing",
            "acceptance_criteria": "test_x passes",
            "files_to_modify": ["a.py"],
        }],
    },
    "two_rows_one_defect": {
        "tasks": [
            {"failed_vp_id": "VP-010", "title": "first",
             "description": "d1", "acceptance_criteria": "ac"},
            {"failed_vp_id": "VP-010", "title": "second",
             "description": "d2", "acceptance_criteria": "ac"},
        ],
    },
    "unknown_vp": {
        "tasks": [{"failed_vp_id": "VP-999", "title": "t",
                   "description": "d", "acceptance_criteria": "ac"}],
    },
    "empty_title": {
        "tasks": [{"failed_vp_id": "VP-010", "title": "  ",
                   "description": "d", "acceptance_criteria": "ac"}],
    },
    "empty_description": {
        "tasks": [{"failed_vp_id": "VP-010", "title": "t",
                   "description": "", "acceptance_criteria": "ac"}],
    },
    "positional_fallback": {
        "tasks": [{"title": "t", "description": "d",
                   "acceptance_criteria": "ac"}],
    },
    "no_tasks_key": {"escalations": []},
    "tasks_not_a_list": {"tasks": {"failed_vp_id": "VP-010"}},
    "empty_tasks": {"tasks": []},
    "non_dict_reply": ["not", "a", "dict"],
    "string_reply": '{"tasks": []}',
}


@pytest.mark.parametrize("reply_name", sorted(_REPLIES))
def test_logged_path_matches_unlogged_pipeline(tmp_path, reply_name):
    """Same reply in, same rows (or same raise) out — instrumentation is
    observation, not a second parser."""
    reply = _REPLIES[reply_name]
    failed_vps = [_failed_vp("VP-010"), _failed_vp("VP-014")]
    expected = _reference(reply, failed_vps)
    gen = _generator(tmp_path, reply)

    if not expected:
        with pytest.raises(RepairGenerationError) as excinfo:
            gen.generate_repair_contents(failed_vps, round_number=1)
        assert "no usable task" in str(excinfo.value)
        assert excinfo.value.failed_vp_ids == ["VP-010", "VP-014"]
        return

    got = gen.generate_repair_contents(failed_vps, round_number=1)
    assert _projected(got) == _projected(expected)


@pytest.mark.parametrize("reply_name", sorted(_REPLIES))
def test_instrumentation_does_not_mutate_its_inputs(tmp_path, reply_name):
    """A fingerprint that rewrote the reply would change what the parser
    sees — the one way "just logging" could alter a verdict."""
    reply = _REPLIES[reply_name]
    failed_vps = [_failed_vp("VP-010"), _failed_vp("VP-014")]
    reply_before = copy.deepcopy(reply)
    failed_before = copy.deepcopy(failed_vps)
    gen = _generator(tmp_path, reply)

    try:
        gen.generate_repair_contents(failed_vps, round_number=1)
    except RepairGenerationError:
        pass

    assert reply == reply_before
    assert failed_vps == failed_before


def test_raw_reply_file_content_equals_the_reply(tmp_path):
    """The dumped file IS the reply — a forensic copy that has been
    re-serialised is not evidence."""
    reply = _REPLIES["usable"]
    gen = _generator(tmp_path, reply)

    gen.generate_repair_contents([_failed_vp("VP-010")], round_number=1)

    dumped = gen.plan_dir / "verification_repair_raw_round1.json"
    assert dumped.exists()
    assert json.loads(dumped.read_text(encoding="utf-8")) == reply


def test_string_reply_is_dumped_verbatim(tmp_path):
    """A str reply is written byte-for-byte, not re-encoded as JSON."""
    reply = '{"tasks": []}  '
    gen = _generator(tmp_path, reply)

    with pytest.raises(RepairGenerationError):
        gen.generate_repair_contents([_failed_vp("VP-010")], round_number=1)

    dumped = gen.plan_dir / "verification_repair_raw_round1.json"
    assert dumped.read_text(encoding="utf-8") == reply


def test_raw_reply_is_dumped_on_the_raising_path(tmp_path):
    """The reply that produced "no usable task" is the one worth keeping:
    it must be on disk even though the round raised."""
    reply = {"tasks": [{"failed_vp_id": "VP-999", "title": "t",
                        "description": "d"}]}
    gen = _generator(tmp_path, reply)

    with pytest.raises(RepairGenerationError):
        gen.generate_repair_contents([_failed_vp("VP-010")], round_number=2)

    dumped = gen.plan_dir / "verification_repair_raw_round2.json"
    assert dumped.exists()
    assert json.loads(dumped.read_text(encoding="utf-8")) == reply


def test_retention_keeps_the_five_most_recent_rounds(tmp_path):
    plan_dir = tmp_path / "retention"
    plan_dir.mkdir()
    for round_number in range(1, 8):
        repair_generator._persist_repair_raw_reply(
            plan_dir, round_number, {"tasks": [], "round": round_number},
        )
    left = sorted(p.name for p in plan_dir.glob(
        "verification_repair_raw_round*.json"))
    assert left == [
        f"verification_repair_raw_round{r}.json" for r in (3, 4, 5, 6, 7)
    ]


def test_drop_counts_mirror_the_parser_without_changing_it():
    """The log's explanation must agree with what the parser actually did."""
    failed_vps = [_failed_vp("VP-010"), _failed_vp("VP-014")]
    reply = {"tasks": [
        {"failed_vp_id": "VP-010", "title": "t", "description": "d"},
        {"failed_vp_id": "VP-010", "title": "t2", "description": "d2"},
        {"failed_vp_id": "VP-999", "title": "t", "description": "d"},
        {"failed_vp_id": "VP-014", "title": " ", "description": "d"},
    ]}
    counts = repair_generator._repair_reply_drop_counts(reply, failed_vps)
    parsed = _parse_repair_contents_response(reply, failed_vps)
    kept = one_row_per_defect(parsed, 1)

    assert counts["raw_task_rows"] == 4
    assert counts["unknown_vp"] == 1
    assert counts["empty_title"] == 1
    assert counts["kept_by_parser"] == len(parsed) == 2
    assert len(kept) == 1
    # The mirror must not have touched the reply.
    assert reply["tasks"][0]["title"] == "t"


def test_fingerprint_reports_the_json_loads_failure_type():
    """The incident was undiagnosable because a parse failure was never
    recorded; the exception TYPE is the finding and must survive."""
    fingerprint = repair_generator._repair_reply_fingerprint("not json at all")
    assert fingerprint["type"] == "str"
    assert fingerprint["stripped_startswith_brace"] is False
    assert fingerprint["json_loads"] == "fail:JSONDecodeError"
    assert len(fingerprint["sha256"]) == 64

    ok = repair_generator._repair_reply_fingerprint('{"tasks": []}')
    assert ok["json_loads"] == "ok"
    assert ok["stripped_startswith_brace"] is True

    already_parsed = repair_generator._repair_reply_fingerprint({"tasks": []})
    assert already_parsed["type"] == "dict"
    assert already_parsed["stripped_startswith_brace"] is None
