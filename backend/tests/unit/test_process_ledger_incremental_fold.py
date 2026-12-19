"""The live set is folded forward, not recomputed from the whole file.

Why these tests exist
---------------------
On 2026-12-19 the process ledger of the largest plans was 45MB, and
``live_records()`` read all of it — line by line, ``json.loads`` per
line — every time it was asked.  The scheduler's tick asks it for
every plan on its roster, several times a second, and the answer does
not change between two of the asks: so the cost was paid again and
again for the same answer, and the tick was the load on the machine.

The reader now carries the fold forward: the ledger is append-only, so
only the bytes that were appended since the last read are read, and the
fold is applied to them.  The answer must stay the answer — the same
events, folded in the same order — and a ledger that was *rewritten*
rather than appended to must not be folded onto the old answer.

What this file holds down:

1. **The same answer.**  The carried-forward fold is equal, item for
   item, to the fold of the whole file.
2. **The ledger is not read again.**  The bytes read are counted, so
   "the whole file is not read from the beginning any more" is a fact
   the test asserts rather than a claim the code makes.
3. **A torn tail is neither swallowed nor lost.**  A half-written line
   is left where it is and is read whole once the rest of it arrives.
4. **A rewrite is not an append.**  A truncated file, a file replaced
   by another one at the same path, and a file rewritten in place are
   all read again from the beginning.
5. **The legacy file still answers.**  A plan whose event log records
   no spawn is answered from the old whole-file ledger.
6. **Two threads may ask at once.**  The fold is shared safely.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import process_ledger as ledger  # noqa: E402


def _record(**overrides) -> ledger.ProcessRecord:
    """A record with every field spelled out, so overrides are explicit."""
    kwargs = dict(
        plan_id="p1",
        role="executor",
        pid=200,
        pgid=200,
        create_time=1700000000.0,
        cmdline=["python", "cli.py"],
        cwd="/tmp/p1",
        owner_pid=100,
        owner_role="backend",
    )
    kwargs.update(overrides)
    return ledger.ProcessRecord(**kwargs)


def _spawn_event(record: ledger.ProcessRecord) -> dict:
    """The event a spawn writes, in the shape the fold reads."""
    return {
        "event": ledger.EVENT_SPAWN,
        "ts": 1700000000.0,
        "terminal": False,
        "pid": record.pid,
        "role": record.role,
        "epoch": record.epoch,
        "token": record.token,
        "record": record.to_dict(),
    }


def _exit_event(pid: int) -> dict:
    """The event an exit writes."""
    return {
        "event": "exit",
        "ts": 1700000100.0,
        "terminal": True,
        "pid": pid,
    }


def _write_events(plan_dir: Path, events) -> Path:
    """Write events to the ledger, one JSON object per line."""
    path = plan_dir / ledger.LEDGER_FILENAME
    with path.open("w", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    return path


def _append_events(plan_dir: Path, events) -> Path:
    """Append events to the ledger, the way the writer does."""
    path = plan_dir / ledger.LEDGER_FILENAME
    with path.open("a", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return path


def _whole_file_fold(plan_dir: Path) -> dict:
    """The fold of the whole file — the answer the uncached reader gave."""
    live: dict = {}
    for event in ledger.read_events(plan_dir):
        if event.get("event") == ledger.EVENT_SPAWN:
            record = ledger._record_from_event(event)
            if record is None or record.pid <= 0:
                continue
            live[record.pid] = record
            continue
        if not ledger._is_terminal(event):
            continue
        pid = event.get("pid")
        if pid is None:
            nested = event.get("record")
            pid = nested.get("pid") if isinstance(nested, dict) else None
        if pid is None:
            continue
        live.pop(int(pid), None)
    return live


# ---------------------------------------------------------------------------
# 1 — the carried-forward fold is the whole-file fold
# ---------------------------------------------------------------------------


def test_the_carried_forward_fold_equals_the_whole_file_fold(tmp_path):
    """The answer is the answer: item for item, the same records."""
    _write_events(
        tmp_path,
        [
            _spawn_event(_record(pid=200)),
            _spawn_event(_record(pid=201, role="vp_service")),
            _exit_event(201),
            _spawn_event(_record(pid=202, role="tool")),
        ],
    )

    live = ledger.live_records(tmp_path)
    expected = _whole_file_fold(tmp_path)

    assert sorted(live) == sorted(expected), (
        "the carried-forward fold answered {0}, the whole file answers "
        "{1}".format(sorted(live), sorted(expected))
    )
    for pid, record in expected.items():
        assert live[pid].to_dict() == record.to_dict()


def test_an_appended_event_is_folded_onto_the_previous_answer(tmp_path):
    """A spawn that arrives after the first read is in the next answer."""
    _write_events(tmp_path, [_spawn_event(_record(pid=200))])
    assert sorted(ledger.live_records(tmp_path)) == [200]

    _append_events(tmp_path, [_spawn_event(_record(pid=201, role="vp_service"))])

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [200, 201]
    assert sorted(_whole_file_fold(tmp_path)) == [200, 201]


def test_an_appended_exit_takes_the_pid_out(tmp_path):
    """An exit that arrives after the first read takes the pid out."""
    _write_events(tmp_path, [_spawn_event(_record(pid=200))])
    assert 200 in ledger.live_records(tmp_path)

    _append_events(tmp_path, [_exit_event(200)])

    assert ledger.live_records(tmp_path) == {}


def test_a_later_spawn_of_the_same_pid_replaces_the_record(tmp_path):
    """A second spawn of a pid replaces the record, as the fold always did."""
    _write_events(tmp_path, [_spawn_event(_record(pid=200, role="executor"))])
    assert ledger.live_records(tmp_path)[200].role == "executor"

    _append_events(
        tmp_path, [_spawn_event(_record(pid=200, role="vp_service"))]
    )

    assert ledger.live_records(tmp_path)[200].role == "vp_service"


# ---------------------------------------------------------------------------
# 2 — the ledger is not read from the beginning again
# ---------------------------------------------------------------------------


def test_the_whole_ledger_is_not_read_again_when_nothing_changed(tmp_path):
    """A second read of an unchanged ledger reads no bytes of it at all."""
    _write_events(
        tmp_path,
        [_spawn_event(_record(pid=200)), _spawn_event(_record(pid=201))],
    )
    size = (tmp_path / ledger.LEDGER_FILENAME).stat().st_size

    before = ledger._LIVE_RECORDS_BYTES_READ
    ledger.live_records(tmp_path)          # the cold read
    cold = ledger._LIVE_RECORDS_BYTES_READ - before
    assert cold >= size, (
        "the cold read did not read the ledger: {0} bytes for a {1} byte "
        "file".format(cold, size)
    )

    for _ in range(5):
        ledger.live_records(tmp_path)      # nothing changed
    warm = ledger._LIVE_RECORDS_BYTES_READ - before - cold
    assert warm == 0, (
        "an unchanged ledger was read again: {0} bytes".format(warm)
    )


def test_only_the_appended_bytes_are_read(tmp_path):
    """After an append, only the new bytes are read — not the whole file."""
    path = _write_events(
        tmp_path,
        [_spawn_event(_record(pid=200)) for _ in range(50)],
    )
    ledger.live_records(tmp_path)          # the cold read
    before_size = path.stat().st_size

    _append_events(tmp_path, [_spawn_event(_record(pid=201))])
    appended = path.stat().st_size - before_size

    before = ledger._LIVE_RECORDS_BYTES_READ
    ledger.live_records(tmp_path)
    read = ledger._LIVE_RECORDS_BYTES_READ - before

    assert read == appended, (
        "the append was read as {0} bytes, but the file grew by {1}; the "
        "whole file was read again".format(read, appended)
    )


# ---------------------------------------------------------------------------
# 3 — a torn tail is neither swallowed nor lost
# ---------------------------------------------------------------------------


def test_a_torn_tail_is_neither_swallowed_nor_lost(tmp_path):
    """A half-written line is left, and read whole once it is complete.

    The writer appends one whole line per write, so a crash can leave
    the last line half written.  The reader must not throw that line
    away — it must keep it until the rest of it arrives.
    """
    path = _write_events(tmp_path, [_spawn_event(_record(pid=200))])
    assert 200 in ledger.live_records(tmp_path)

    # The tail of the next event, cut in half.
    whole = json.dumps(
        _spawn_event(_record(pid=201, role="vp_service")), ensure_ascii=False
    ) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(whole[: len(whole) // 2])
        handle.flush()
        os.fsync(handle.fileno())

    torn = ledger.live_records(tmp_path)
    assert sorted(torn) == [200], (
        "the torn line was folded in as if it were whole: {0}".format(
            sorted(torn)
        )
    )

    # The rest of the line arrives.
    with path.open("a", encoding="utf-8") as handle:
        handle.write(whole[len(whole) // 2 :])
        handle.flush()
        os.fsync(handle.fileno())

    complete = ledger.live_records(tmp_path)
    assert sorted(complete) == [200, 201], (
        "the completed line was lost: {0}".format(sorted(complete))
    )
    assert sorted(_whole_file_fold(tmp_path)) == [200, 201]


def test_a_torn_tail_that_never_completes_is_not_folded_in(tmp_path):
    """A line that stays torn contributes nothing — as it never did."""
    path = _write_events(tmp_path, [_spawn_event(_record(pid=200))])
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"event": "spawn", "pid": 201, "reco')
        handle.flush()
        os.fsync(handle.fileno())

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [200]
    assert sorted(_whole_file_fold(tmp_path)) == [200]


def test_a_torn_tail_does_not_cost_the_events_before_it(tmp_path):
    """The events before the torn line are still read."""
    path = _write_events(
        tmp_path,
        [_spawn_event(_record(pid=200)), _spawn_event(_record(pid=202))],
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"event": "spawn", "pid": 203')
        handle.flush()
        os.fsync(handle.fileno())

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [200, 202]


# ---------------------------------------------------------------------------
# 4 — a rewrite is not an append
# ---------------------------------------------------------------------------


def test_a_truncated_ledger_is_read_again_from_the_beginning(tmp_path):
    """A ledger that shrank is not folded onto the old answer."""
    path = _write_events(
        tmp_path,
        [_spawn_event(_record(pid=200)), _spawn_event(_record(pid=201))],
    )
    assert sorted(ledger.live_records(tmp_path)) == [200, 201]

    # The file is cut back to its first event.
    first = json.dumps(_spawn_event(_record(pid=200)), ensure_ascii=False) + "\n"
    path.write_text(first, encoding="utf-8")

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [200], (
        "the truncated ledger answered {0}".format(sorted(live))
    )
    assert sorted(_whole_file_fold(tmp_path)) == [200]


def test_a_ledger_replaced_by_another_one_at_the_same_path_is_read_again(
    tmp_path,
):
    """A new file at the same path is a different history."""
    path = _write_events(tmp_path, [_spawn_event(_record(pid=200))])
    assert sorted(ledger.live_records(tmp_path)) == [200]

    # The file is removed and another one is written in its place: the
    # path is the same, the inode is not.
    path.unlink()
    _write_events(tmp_path, [_spawn_event(_record(pid=301, role="tool"))])

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [301], (
        "the replaced ledger answered {0}".format(sorted(live))
    )


def test_a_ledger_rewritten_in_place_is_read_again(tmp_path):
    """A ledger rewritten in place — even to a longer file — is not an append."""
    path = _write_events(tmp_path, [_spawn_event(_record(pid=200))])
    assert sorted(ledger.live_records(tmp_path)) == [200]

    # The whole file is replaced by a longer history.
    _write_events(
        tmp_path,
        [
            _spawn_event(_record(pid=200)),
            _spawn_event(_record(pid=202, role="vp_service")),
            _spawn_event(_record(pid=203, role="tool")),
        ],
    )
    assert path.stat().st_size > 0

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [200, 202, 203], (
        "the rewritten ledger answered {0}".format(sorted(live))
    )


def test_a_ledger_rewritten_past_the_head_is_read_again(tmp_path):
    """A rewrite that only shows up past the head is still a rewrite.

    The head is 256 bytes, and a file rewritten in place can be byte
    for byte the same there and different further down.  The
    2026-12-19 incident: a regenerated spawn event whose ``created_at``
    float grew a digit 382 bytes into the file, so the head matched,
    the file looked like an append, the fold was carried forward from
    an offset that no longer fell on a line boundary — and one event
    was **silently dropped**.

    This case is built by hand: the difference is **placed** past the
    head, not left to a timestamp's repr to land there by luck.  The
    two assertions below say what the case is; if they ever stop being
    true, the case is no longer the case it claims to be.
    """
    old = _spawn_event(_record(pid=200))
    old["pad"] = "x" * 300
    old["tail"] = "BB"
    new = dict(old)
    new["tail"] = "A"

    old_line = json.dumps(old, ensure_ascii=False).encode("utf-8")
    new_line = json.dumps(new, ensure_ascii=False).encode("utf-8")
    assert old_line[: ledger._HEAD_BYTES] == new_line[: ledger._HEAD_BYTES], (
        "the two lines have to be identical over the head, or this is not "
        "the case it claims to be"
    )
    assert len(new_line) == len(old_line) - 1, (
        "the rewritten line has to be one byte shorter: that is what puts "
        "the old offset inside the next line and loses an event"
    )

    _write_events(tmp_path, [old])
    assert sorted(ledger.live_records(tmp_path)) == [200]

    # The whole file is replaced by a longer history whose first line is
    # the same over the head and one byte longer.
    _write_events(
        tmp_path,
        [
            new,
            _spawn_event(_record(pid=202, role="vp_service")),
            _spawn_event(_record(pid=203, role="tool")),
        ],
    )

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [200, 202, 203], (
        "the rewritten ledger answered {0}".format(sorted(live))
    )


def test_a_ledger_rewritten_in_place_to_the_same_size_is_read_again(tmp_path):
    """The same size is not proof of the same content."""
    path = _write_events(tmp_path, [_spawn_event(_record(pid=200))])
    assert sorted(ledger.live_records(tmp_path)) == [200]

    _write_events(tmp_path, [_spawn_event(_record(pid=202, role="tool"))])

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [202], (
        "the rewritten ledger answered {0}".format(sorted(live))
    )


# ---------------------------------------------------------------------------
# 5 — the legacy file still answers
# ---------------------------------------------------------------------------


def test_the_legacy_file_answers_while_the_log_records_no_spawn(tmp_path):
    """A plan from before the switch is answered from the old file."""
    (tmp_path / ledger.LEGACY_LEDGER_FILENAME).write_text(
        json.dumps(
            {
                "plan_id": "p1",
                "services": [
                    {
                        "name": "web",
                        "port": 3000,
                        "pid": 200,
                        "pgid": 200,
                        "start_epoch": 1700000000.0,
                        "start_cmd": ["python", "-m", "http.server"],
                        "cwd": "/tmp/p1",
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    live = ledger.live_records(tmp_path)
    assert 200 in live, (
        "the legacy file did not answer: {0}".format(sorted(live))
    )
    assert live[200].role == "vp_service"


def test_a_spawn_in_the_log_takes_the_answer_from_the_log(tmp_path):
    """Once the log records a spawn, the old file is no longer the truth."""
    (tmp_path / ledger.LEGACY_LEDGER_FILENAME).write_text(
        json.dumps(
            {
                "plan_id": "p1",
                "services": [
                    {"name": "web", "pid": 200, "pgid": 200, "cwd": "/tmp/p1"}
                ],
            }
        ),
        encoding="utf-8",
    )
    _write_events(tmp_path, [_spawn_event(_record(pid=300))])

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [300], (
        "the log did not take the answer from the legacy file: {0}".format(
            sorted(live)
        )
    )


def test_a_changed_legacy_file_is_read_again(tmp_path):
    """The legacy file is a whole-file dict, not a log: it is not folded."""
    legacy = tmp_path / ledger.LEGACY_LEDGER_FILENAME
    legacy.write_text(
        json.dumps(
            {"plan_id": "p1", "services": [{"name": "web", "pid": 200}]}
        ),
        encoding="utf-8",
    )
    assert 200 in ledger.live_records(tmp_path)

    legacy.write_text(
        json.dumps(
            {"plan_id": "p1", "services": [{"name": "web", "pid": 202}]}
        ),
        encoding="utf-8",
    )

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [202], (
        "the changed legacy file answered {0}".format(sorted(live))
    )


# ---------------------------------------------------------------------------
# 6 — two threads may ask at once
# ---------------------------------------------------------------------------


def test_two_threads_asking_at_once_get_the_same_answer(tmp_path):
    """The fold is shared safely: both readers see the same live set."""
    _write_events(
        tmp_path,
        [_spawn_event(_record(pid=200)), _spawn_event(_record(pid=201))],
    )

    answers = []
    errors = []
    barrier = threading.Barrier(4)

    def ask() -> None:
        try:
            barrier.wait(timeout=10)
            answers.append(ledger.live_records(tmp_path))
        except Exception as exc:  # noqa: BLE001 — the failure is the report
            errors.append(exc)

    threads = [threading.Thread(target=ask) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors, "a reader failed: {0}".format(errors)
    assert len(answers) == 4
    for answer in answers:
        assert sorted(answer) == [200, 201]


def test_a_thread_appending_while_another_reads_is_not_corrupted(tmp_path):
    """A write that lands between two reads is seen by the second one."""
    _write_events(tmp_path, [_spawn_event(_record(pid=200))])
    assert 200 in ledger.live_records(tmp_path)

    written = threading.Event()

    def append() -> None:
        _append_events(tmp_path, [_spawn_event(_record(pid=201))])
        written.set()

    thread = threading.Thread(target=append)
    thread.start()
    assert written.wait(timeout=10)
    thread.join(timeout=10)

    live = ledger.live_records(tmp_path)
    assert sorted(live) == [200, 201]


# ---------------------------------------------------------------------------
# 7 — the caller's copy is the caller's own
# ---------------------------------------------------------------------------


def test_the_caller_gets_its_own_dictionary(tmp_path):
    """A caller that changes the answer does not change it for the next one."""
    _write_events(tmp_path, [_spawn_event(_record(pid=200))])

    first = ledger.live_records(tmp_path)
    first.pop(200)
    first[999] = _record(pid=999)

    second = ledger.live_records(tmp_path)
    assert sorted(second) == [200], (
        "the caller changed the cache: {0}".format(sorted(second))
    )


def test_a_missing_ledger_answers_empty_and_keeps_working(tmp_path):
    """No ledger: no live set — and a ledger that appears later is read."""
    assert ledger.live_records(tmp_path) == {}

    _write_events(tmp_path, [_spawn_event(_record(pid=200))])
    assert sorted(ledger.live_records(tmp_path)) == [200]
