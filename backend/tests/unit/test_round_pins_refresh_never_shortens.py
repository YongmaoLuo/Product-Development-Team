"""Unit tests: a round's pin is never shortened by a refresh (2026-12-14).

Covers the two properties of ``.round_pins.json`` that the sweep in
another process depends on:

  * **A refresh never shortens the protection.**  The expiry of an
    entry that is already there is never pulled back, not even when
    this round asks for a **shorter** lifetime.  The entry is a promise
    made to another process -- "this process is protected until then" --
    and a refresh that shortened it would take protection back that was
    already granted, ending the protection of a service that is still
    in use.  A shorter lifetime is not a ceiling; it is only what the
    entry gets when it is written for the first time.

  * **A file that is not text holds no pins.**  "Damaged" is not only
    "not JSON": a truncated write, a file some other program put there,
    a byte order mark of the wrong kind -- none of them decode as
    UTF-8.  Reading the file must not raise: the reader is a **sweep**
    that runs in another process, and one damaged file must not take
    the whole sweep down.

Both are exercised without a real service: the runtime is a
:class:`service_manager.ServiceRuntime` with a made-up pid and a fixed
``start_epoch``, so nothing is spawned and no ``ps`` runs.
"""

from __future__ import annotations

import sys
from pathlib import Path


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import service_manager as sm  # noqa: E402


#: The pid the made-up service runs as.  It is never a real process:
#: nothing here starts one.
_FAKE_PID = 4242


def _runtime(pid: int = _FAKE_PID) -> "sm.ServiceRuntime":
    """A runtime as the round sees it: started by us, and ready.

    ``start_epoch`` is fixed, so the boot id is computed from it and no
    ``ps`` runs.
    """
    return sm.ServiceRuntime(
        name="api", port=3000, pid=pid, pgid=pid, start_epoch=1.0,
        origin="spawned", ready=True,
    )


def _plan_dir(tmp_path: Path) -> Path:
    """A plan directory of its own -- the rounds of one plan share one."""
    plan_dir = tmp_path / "plan-x"
    plan_dir.mkdir(parents=True, exist_ok=True)
    return plan_dir


def _expiry(plan_dir: Path) -> float:
    """The expiry the pin file carries right now."""
    pins = sm.read_round_pins(plan_dir)
    assert len(pins) == 1, (
        f"the file must hold exactly one entry -- one process, one "
        f"entry: {pins!r}"
    )
    return float(pins[0]["expires_at"])


def test_a_refresh_with_a_shorter_lifetime_does_not_shorten_it(
    tmp_path: Path,
) -> None:
    """A refresh moves the expiry forward -- never backward.

    The expiry is a promise made to **another process**: "this process
    is protected until then".  A round that pins the same process again
    with a **shorter** lifetime must not take part of that promise
    back -- the entry that is already there was written with a longer
    lifetime, and shortening it would end the protection of a service
    that is still in use.
    """
    plan_dir = _plan_dir(tmp_path)
    token = "run-shorten"

    path = sm.pin_services_for_round(
        plan_dir, token, [_runtime()], ttl_sec=3600.0,
    )
    assert path is not None, "the pin was not written"
    granted = _expiry(plan_dir)

    sm.pin_services_for_round(
        plan_dir, token, [_runtime()], ttl_sec=60.0,
    )

    kept = _expiry(plan_dir)
    assert kept == granted, (
        f"the refresh pulled the expiry backwards: {granted} -> {kept}; "
        f"a pin is a promise made to another process, and shortening it "
        f"takes protection back that was already granted"
    )


def test_a_refresh_with_a_longer_lifetime_moves_the_expiry_forward(
    tmp_path: Path,
) -> None:
    """The shorter lifetime is not a ceiling.

    The entry that is already there expires in a minute; the round asks
    for an hour now.  The expiry has to move **forward** to the new
    one -- the protection the round asks for is what the file carries.
    """
    plan_dir = _plan_dir(tmp_path)
    token = "run-lengthen"

    path = sm.pin_services_for_round(
        plan_dir, token, [_runtime()], ttl_sec=60.0,
    )
    assert path is not None, "the pin was not written"
    before = _expiry(plan_dir)

    sm.pin_services_for_round(
        plan_dir, token, [_runtime()], ttl_sec=3600.0,
    )

    after = _expiry(plan_dir)
    assert after > before, (
        f"the expiry did not move forward: {before} -> {after}; the "
        f"shorter lifetime became a ceiling instead of the lifetime "
        f"the round asked for"
    )


def test_a_pin_file_that_is_not_text_reads_as_no_pins(
    tmp_path: Path,
) -> None:
    """A file that is not even text holds no pins.

    "Damaged" is not only "not JSON": a truncated write, a file some
    other program put there, a byte order mark of the wrong kind --
    none of them decode as UTF-8.  Reading the file must not raise: the
    reader is a **sweep** that runs in another process, and one damaged
    file must not take the whole sweep down -- or, worse, leave one
    process protected for good because its entry could not be parsed
    and therefore could not be judged.
    """
    plan_dir = _plan_dir(tmp_path)
    sm.round_pins_path(plan_dir).write_bytes(
        b'{"pins": [{"name": "api", "pid": 1, "\xff\xfe',
    )

    assert sm.read_round_pins(plan_dir) == [], (
        "a pin file that is not text raised or read as pins; a file "
        "nobody can decode protects nothing and must read as nothing"
    )

    path = sm.pin_services_for_round(
        plan_dir, "run-damaged", [_runtime()],
    )
    assert path is not None, "the round lost its pin over a damaged file"
    assert len(sm.read_round_pins(plan_dir)) == 1, (
        "the damaged file must not stop the round from pinning"
    )
