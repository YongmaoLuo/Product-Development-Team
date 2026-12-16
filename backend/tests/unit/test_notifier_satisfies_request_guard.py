"""The notifier no longer calls its own API over HTTP.

Why this file exists
--------------------
This file used to pin the opposite contract: that the notifier, reading
plan state over HTTP, had to satisfy the request guard — it had to send
``X-PDT-Request``, because the guard answers **403** to a request
without it.  The symptom of getting that wrong was silence: the fetch
turned the 403 into ``None``, every caller read ``None`` as "no state
yet, retry next tick", and the push path never refreshed a card.

That contract is **gone**, on purpose.  On 2026-12-16 the four fetches
were changed from ``GET http://127.0.0.1:8000/...`` to a direct call of
the handler that serves the same body.  The reason was not the guard:

* the request was this process calling **itself**;
* the request queued behind the very work the notifier was reporting on;
* and on 2026-12-16 a :8000 restart left uvicorn waiting on
  ``Waiting for connections to close.`` for requests the notifier had
  opened against the daemon it was running inside.

So the notifier is no longer a *client* of the guarded ``/api/*``
surface: it no longer sends a request, so it needs no request header,
and it no longer opens a socket at all.

What replaced the old contract
------------------------------
Three things, and each of them has to fail loudly if it stops holding:

1. **No socket.**  ``urllib.request.urlopen`` is stood in for and the
   fetches are called; it must never be reached.
2. **No HTTP client in the module.**  The module must not import an HTTP
   client at all, so the hop cannot come back by accident — in any
   spelling.
3. **No guard header.**  The module must not name the request-guard
   header any more, because there is no request left to put it on.

Why the first one is asserted on the *call count* and not on the
absence of an exception
------------------------
The old HTTP helper caught every exception and answered ``None``, so a
test that only asserted "the fetch did not raise" would still be
**green** against the HTTP implementation — the helper would swallow
the failure and the fetch would answer ``None`` like it always does.
The assertion that can tell the two implementations apart is that the
socket stand-in is never reached at all.
"""

from __future__ import annotations

import ast
import sys
import urllib.request
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from notifications.plan_dir_resolver import (  # noqa: E402
    fetch_execution_progress,
    fetch_plan_status,
    fetch_summary,
    fetch_verification_progress,
)

#: The module this contract is about.  Resolved from this file, never
#: from the working directory: the gate may run with cwd=backend/.
_RESOLVER_MODULE = _BACKEND_DIR / "notifications" / "plan_dir_resolver.py"

#: HTTP clients the module may not import.  ``urllib.request`` is
#: spelled separately because it is the stdlib way of making the same
#: mistake; ``urllib.parse`` is harmless (it only formats strings).
_FORBIDDEN_HTTP_MODULES = frozenset({
    "httpx", "requests", "aiohttp", "http.client", "urllib.request",
})

#: The request-guard header.  The notifier does not send requests any
#: more, so it must not name them.
_GUARD_NAMES = frozenset({"REQUEST_HEADER", "REQUEST_HEADER_VALUE"})

#: The four fetches, and the names the failure message uses.
_FETCHES = (
    ("fetch_plan_status", fetch_plan_status),
    ("fetch_summary", fetch_summary),
    ("fetch_execution_progress", fetch_execution_progress),
    ("fetch_verification_progress", fetch_verification_progress),
)


def _imported_modules(tree: ast.AST) -> list[tuple[str, str | None]]:
    """Every import in the tree as ``(module, imported_name)``.

    ``import urllib.request`` gives ``("urllib.request", None)``;
    ``from urllib import request`` gives ``("urllib", "request")`` — the
    two spellings of the same import have to be told apart.
    """
    found: list[tuple[str, str | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append((alias.name, None))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                found.append((module, alias.name))
    return found


def _guard_name_lines(tree: ast.AST) -> list[int]:
    """Lines where the guard header is named in code.

    Docstrings and comments are invisible here — they are not AST nodes
    — which is the point: prose about the header may survive, a name
    written in the code may not.
    """
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in _GUARD_NAMES:
            lines.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr in _GUARD_NAMES:
            lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _GUARD_NAMES:
                    lines.append(node.lineno)
    return lines


def test_the_fetches_never_open_a_socket(monkeypatch):
    """The four fetches must not reach the network at all.

    The stand-in raises, so an implementation that *did* open a socket
    would be caught twice over: the call is recorded (and the assertion
    below fails) and the fetch cannot get an answer from it.
    """
    opened: list[str] = []

    def _no_socket(*args, **kwargs):
        opened.append(str(args[:1]))
        raise AssertionError(
            "the notifier opened a socket against its own API — the "
            "in-process read is the whole point of the 2026-12-16 change"
        )

    monkeypatch.setattr(urllib.request, "urlopen", _no_socket)

    for name, fetch in _FETCHES:
        # The answer is ``None`` for a plan that does not exist, and
        # that is fine — what must not happen is a socket, and what
        # must not happen either is an exception escaping the fetch.
        assert fetch("no-such-plan-for-the-socket-check") is None, (
            f"{name} answered something other than None for a plan that "
            "does not exist"
        )

    assert opened == [], (
        "the notifier reached urllib.request.urlopen: "
        + ", ".join(opened)
    )


def test_the_module_imports_no_http_client():
    """The hop cannot come back by accident, in any spelling."""
    source = _RESOLVER_MODULE.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_RESOLVER_MODULE))

    offenders: list[str] = []
    for module, imported_name in _imported_modules(tree):
        if module in _FORBIDDEN_HTTP_MODULES:
            offenders.append(f"import {module}")
        elif module == "urllib" and imported_name == "request":
            offenders.append("from urllib import request")
        elif imported_name in _FORBIDDEN_HTTP_MODULES:
            offenders.append(f"from {module} import {imported_name}")

    assert not offenders, (
        "notifications/plan_dir_resolver.py must not import an HTTP "
        "client — it reads plan state in process, from the route "
        "handlers:\n  " + "\n  ".join(offenders)
    )


def test_the_module_sends_no_request_guard_header():
    """There is no request left to put the guard header on."""
    source = _RESOLVER_MODULE.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(_RESOLVER_MODULE))

    lines = _guard_name_lines(tree)
    assert not lines, (
        "notifications/plan_dir_resolver.py still names the request-guard "
        "header on line(s) "
        + ", ".join(str(line) for line in lines)
        + " — the notifier does not call the guarded /api/* surface any "
        "more, it calls the handlers in process"
    )


def test_the_fetch_signatures_are_unchanged():
    """The callers pass ``base_url``; the signature keeps taking it.

    The argument is ignored now — there is nothing to point it at — but
    removing it from the signature would mean rewriting every call site
    in ``feishu_notifier.py`` for no gain, and a caller that still
    passes it must not crash.
    """
    import inspect

    for name, fetch in _FETCHES:
        parameters = list(inspect.signature(fetch).parameters)
        assert parameters[:2] == ["plan_id", "base_url"], (
            f"{name} changed its signature: {parameters}"
        )
        assert fetch(
            "no-such-plan-for-the-signature-check",
            base_url="http://127.0.0.1:8000",
        ) is None


@pytest.mark.parametrize("name", [name for name, _ in _FETCHES])
def test_each_fetch_is_still_importable_by_its_name(name):
    """The four names the notifier imports still exist and are callable.

    ``feishu_notifier.py`` imports all four by name; a rename would
    break it at import time, in the server, where nothing is watching.
    """
    import notifications.plan_dir_resolver as resolver

    assert callable(getattr(resolver, name)), f"{name} is gone"
