"""The incremental fact reader — read what is new, never lose a fact.

``read_facts`` reads the whole file and parses every line.  That is the
right thing once, at the end of a round; it is the wrong thing every few
seconds **while** the round is running, because the fact file of a long
plan grows past tens of megabytes.

``read_facts_from`` is the reader that keeps a **byte offset**: where the
last read stopped, so the next read only sees what arrived since.

What this file pins:

* **only the new lines come back** — the rows before the offset are not
  re-read;
* **a partial line is not consumed** — the writer appends a fact with one
  write, and a reader that lands mid-write must not throw the fact away.
  The offset stops at the last newline, so the half-written tail is read
  again once the writer finishes it;
* **the offset counts bytes, not characters** — the emitter writes with
  ``ensure_ascii=False``, so a Chinese payload is several bytes long.  A
  character offset would drift and the reader would lose its place;
* **a damaged line is skipped, not fatal** — the same rule the full
  reader follows;
* **a file that is not there is not an error** — a plan that has produced
  no fact yet simply has no rows.

The tests run against real files in a real temporary directory, because
the properties under test are properties of a file — of its bytes and
its line boundaries — and not of a mock.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Tuple

from executor_facts import FACTS_FILENAME, read_facts_from


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write(path: Path, payload: Dict[str, Any]) -> None:
    """Append one fact row as a whole line."""
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _write_raw(path: Path, text: str) -> None:
    """Append raw bytes (a half-written line, a damaged line, …)."""
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text)


def _fact(path: Path, seq: int, **extra: Any) -> None:
    _write(path, {"epoch": 1, "seq": seq, "kind": "task_completed", **extra})


def _read(path: Path, byte_offset: int = 0) -> Tuple[List[Dict[str, Any]], int]:
    return read_facts_from(path, byte_offset=byte_offset)


# ---------------------------------------------------------------------------
# Only the new lines come back
# ---------------------------------------------------------------------------


def test_the_first_read_returns_every_row(tmp_path: Path) -> None:
    """From the beginning, the reader sees the whole file."""
    path = tmp_path / FACTS_FILENAME
    _fact(path, 1)
    _fact(path, 2)

    rows, new_offset = _read(path)

    assert [row["seq"] for row in rows] == [1, 2]
    assert new_offset == path.stat().st_size


def test_a_second_read_returns_only_what_arrived(tmp_path: Path) -> None:
    """The offset is where the next read starts — the old rows stay put."""
    path = tmp_path / FACTS_FILENAME
    _fact(path, 1)
    rows, offset = _read(path)
    assert [row["seq"] for row in rows] == [1]

    _fact(path, 2)
    _fact(path, 3)
    rows, new_offset = _read(path, byte_offset=offset)

    assert [row["seq"] for row in rows] == [2, 3], (
        "the reader must not re-read the rows it has already seen"
    )
    assert new_offset > offset
    assert new_offset == path.stat().st_size


def test_nothing_new_means_no_rows_and_no_movement(tmp_path: Path) -> None:
    """No new bytes → no rows, and the offset stays where it was."""
    path = tmp_path / FACTS_FILENAME
    _fact(path, 1)
    _rows, offset = _read(path)

    rows, new_offset = _read(path, byte_offset=offset)

    assert rows == []
    assert new_offset == offset


# ---------------------------------------------------------------------------
# A partial line is not consumed
# ---------------------------------------------------------------------------


def test_a_partial_line_is_not_consumed(tmp_path: Path) -> None:
    """A half-written fact stays for the next read."""
    path = tmp_path / FACTS_FILENAME
    _fact(path, 1)
    _rows, offset = _read(path)

    # The writer is mid-fact: the line has no newline yet.
    _write_raw(path, '{"epoch": 1, "seq": 2, "kind": "tas')

    rows, new_offset = _read(path, byte_offset=offset)

    assert rows == [], (
        "a fact that is still being written must not be handed to the "
        "applier — half a JSON object is not a fact"
    )
    assert new_offset == offset, (
        "the offset must not move past a partial line: the rest of the "
        "fact is still coming, and consuming the head of it would lose "
        "the fact"
    )


def test_the_partial_line_arrives_once_it_is_complete(tmp_path: Path) -> None:
    """The writer finishes the line; the next read hands it over whole."""
    path = tmp_path / FACTS_FILENAME
    _fact(path, 1)
    _rows, offset = _read(path)

    _write_raw(path, '{"epoch": 1, "seq": 2, "kind": "tas')
    _rows, offset = _read(path, byte_offset=offset)
    _write_raw(path, 'k_completed"}\n')

    rows, new_offset = _read(path, byte_offset=offset)

    assert [row["seq"] for row in rows] == [2]
    assert rows[0]["kind"] == "task_completed"
    assert new_offset == path.stat().st_size


def test_a_file_that_is_only_a_partial_line_yields_nothing(tmp_path: Path) -> None:
    """Nothing complete yet → no rows, and the offset does not move."""
    path = tmp_path / FACTS_FILENAME
    _write_raw(path, '{"epoch": 1, "seq": 1')

    rows, new_offset = _read(path)

    assert rows == []
    assert new_offset == 0


def test_a_complete_line_beside_a_partial_one_stops_at_the_newline(
    tmp_path: Path,
) -> None:
    """A batch that ends in a half-written fact stops at the last newline.

    This is the shape the reader meets in production: the worker wrote
    one fact and is halfway through the next.  The complete fact comes
    back; the half-written one stays for the next read — consuming it
    would lose the fact, because the rest of it has not been written
    yet.
    """
    path = tmp_path / FACTS_FILENAME
    _fact(path, 1)
    _write_raw(path, '{"epoch": 1, "seq": 2, "kind": "tas')

    rows, new_offset = _read(path)

    assert [row["seq"] for row in rows] == [1], (
        "the complete fact comes back — and only it"
    )
    assert new_offset == len(
        json.dumps(
            {"epoch": 1, "seq": 1, "kind": "task_completed"},
            ensure_ascii=False,
        ).encode("utf-8")
    ) + 1, (
        "the offset must stop at the last newline — the half-written fact "
        "has to be read again once the writer finishes it"
    )


def test_the_half_written_fact_arrives_after_the_writer_finishes_it(
    tmp_path: Path,
) -> None:
    """The batch's half-written fact is not lost when the writer finishes it."""
    path = tmp_path / FACTS_FILENAME
    _fact(path, 1)
    _write_raw(path, '{"epoch": 1, "seq": 2, "kind": "tas')

    rows, offset = _read(path)
    assert [row["seq"] for row in rows] == [1]

    _write_raw(path, 'k_completed"}\n')
    rows, _new_offset = _read(path, byte_offset=offset)

    assert [row["seq"] for row in rows] == [2], (
        "the fact must arrive once the writer has finished it — a reader "
        "that consumed the half-written line would never see it"
    )


# ---------------------------------------------------------------------------
# Bytes, not characters
# ---------------------------------------------------------------------------


def test_the_offset_counts_bytes_not_characters(tmp_path: Path) -> None:
    """A non-ASCII payload must not shift the reader's place.

    The emitter writes with ``ensure_ascii=False``, so a Chinese payload
    is several bytes long.  A character offset would land in the middle
    of a line and the next read would hand back a broken row.
    """
    path = tmp_path / FACTS_FILENAME
    _write(path, {"epoch": 1, "seq": 1, "kind": "note", "text": "验证轮"})
    _fact(path, 2)

    rows, offset = _read(path)
    assert len(rows) == 2

    _fact(path, 3)
    rows, _new_offset = _read(path, byte_offset=offset)

    assert [row["seq"] for row in rows] == [3], (
        "the reader must resume at a byte boundary — a character offset "
        "would have landed inside the previous line"
    )
    assert offset == path.stat().st_size - len(
        json.dumps(
            {"epoch": 1, "seq": 3, "kind": "task_completed"},
            ensure_ascii=False,
        ).encode("utf-8")
    ) - 1


# ---------------------------------------------------------------------------
# A damaged line is skipped, not fatal
# ---------------------------------------------------------------------------


def test_a_damaged_line_is_skipped_and_the_offset_moves_on(tmp_path: Path) -> None:
    """One broken line must not stop the reader."""
    path = tmp_path / FACTS_FILENAME
    _fact(path, 1)
    _write_raw(path, "this is not json\n")
    _fact(path, 2)

    rows, new_offset = _read(path)

    assert [row["seq"] for row in rows] == [1, 2]
    assert new_offset == path.stat().st_size, (
        "a damaged line is passed over, not left in place — the reader "
        "would meet it again on every read"
    )


def test_a_line_that_is_not_an_object_is_skipped(tmp_path: Path) -> None:
    """A JSON array is not a fact row."""
    path = tmp_path / FACTS_FILENAME
    _write_raw(path, "[1, 2, 3]\n")
    _fact(path, 1)

    rows, _new_offset = _read(path)

    assert [row["seq"] for row in rows] == [1]


# ---------------------------------------------------------------------------
# Missing and empty files
# ---------------------------------------------------------------------------


def test_a_file_that_is_not_there_yields_nothing(tmp_path: Path) -> None:
    """A plan that has produced no fact yet is not an error."""
    rows, new_offset = _read(tmp_path / "absent.jsonl")

    assert rows == []
    assert new_offset == 0


def test_a_missing_file_keeps_the_offset_it_was_given(tmp_path: Path) -> None:
    """The caller's cursor survives a file that is not there."""
    rows, new_offset = _read(tmp_path / "absent.jsonl", byte_offset=17)

    assert rows == []
    assert new_offset == 17


def test_an_empty_file_yields_nothing(tmp_path: Path) -> None:
    """An empty file is a plan that has not spoken yet."""
    path = tmp_path / FACTS_FILENAME
    path.write_text("", encoding="utf-8")

    rows, new_offset = _read(path)

    assert rows == []
    assert new_offset == 0


def test_a_plan_directory_is_accepted(tmp_path: Path) -> None:
    """The directory is read the same way the full reader reads it."""
    plan_dir = tmp_path / "plans" / "a-plan"
    plan_dir.mkdir(parents=True)
    _fact(plan_dir / FACTS_FILENAME, 1)

    rows, _new_offset = read_facts_from(plan_dir)

    assert [row["seq"] for row in rows] == [1]


# ---------------------------------------------------------------------------
# A file that shrank
# ---------------------------------------------------------------------------


def test_an_offset_past_the_end_starts_over(tmp_path: Path) -> None:
    """The file was replaced: the old offset does not describe it."""
    path = tmp_path / FACTS_FILENAME
    _fact(path, 1)
    _fact(path, 2)
    _rows, offset = _read(path)

    # A new file, shorter than the old one.
    path.write_text("", encoding="utf-8")
    _fact(path, 1)

    rows, new_offset = _read(path, byte_offset=offset)

    assert [row["seq"] for row in rows] == [1], (
        "an offset that is past the end of the file describes a file that "
        "is no longer there — the read has to start over"
    )
    assert new_offset == path.stat().st_size
