"""The shutdown happens in an order: drain bounded, checkpoint first, threads waited for.

Background
----------
2026-12-16, a restart of the backend on :8000 parked in uvicorn's
``INFO: Waiting for connections to close. (CTRL+C to force quit)`` and
never reached ``[server_lifecycle] shutdown begin``.  The lifespan's
``finally`` never ran, so no shutdown checkpoint was written, and the
supervisor's SIGKILL was what ended the process.

Three facts made that hang possible:

* ``uvicorn.Config`` was built **without** ``timeout_graceful_shutdown``,
  so uvicorn waited for the open connections for ever.  The Feishu
  notifier's HTTP self-call holds one;
* the shutdown checkpoint was written by the lifespan's ``finally`` --
  which uvicorn only reaches **after** the drain, so the drain was
  exactly the artefact the checkpoint cost;
* every route handler in this backend is a synchronous ``def``, so
  FastAPI runs it in a worker thread.  When uvicorn's timeout cancels
  the request task, the ``CancelledError`` is raised in the *awaiting*
  task and the worker thread keeps running -- so the cleanup ran next
  to a handler that was still writing.

What these tests pin
--------------------
* the **drain is bounded** -- ``uvicorn.Config`` really carries
  ``timeout_graceful_shutdown``, and it carries the module constant;
* the **checkpoint pass runs before the drain** -- :class:`server._PdtServer`
  writes the checkpoints before it calls ``super().shutdown()``;
* the **checkpoint pass is still part of the shutdown sweep** -- the
  extraction into :func:`server._shutdown_checkpoint_pass` did not
  change what ``_shutdown_all_executions`` does;
* the **in-flight count is taken in the worker thread** -- a cancelled
  request task does not count its handler out, and the count returns to
  zero only when the handler itself returns;
* the **wait is bounded and never raises** -- it returns at once when
  nothing is in flight, it waits for a handler that finishes, and it
  gives up (without raising) on a handler that never returns;
* the **wait happens before the shutdown begin line** -- so the log
  still tells the truth about when the shutdown started.

The count is deliberately *not* read from ``anyio``'s thread limiter:
its borrowed tokens drop back to zero the moment the task is
cancelled, while the thread is still running -- so the limiter cannot
tell "the handler is still working".
"""

import ast
import asyncio
import math
import threading
import time
from pathlib import Path

import fastapi.routing
import pytest
import uvicorn

import server
import shutdown_checkpoint
from shutdown_checkpoint import reset_shutdown_checkpoint_state


# ---------------------------------------------------------------------------
# The source of the module, read once: the ``__main__`` block is not a
# function, so ``inspect.getsource`` cannot reach it.
# ---------------------------------------------------------------------------

_SERVER_SOURCE = Path(server.__file__).read_text(encoding="utf-8")
_SERVER_TREE = ast.parse(_SERVER_SOURCE, filename=str(server.__file__))


def _is_main_test(test: ast.expr) -> bool:
    """``__name__ == "__main__"``, spelled out."""
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _main_block() -> ast.If:
    """The ``if __name__ == "__main__":`` block."""
    for node in _SERVER_TREE.body:
        if isinstance(node, ast.If) and _is_main_test(node.test):
            return node
    raise AssertionError("server.py has no __main__ block")


def _calls_in_main(predicate) -> list:
    """Every call in the ``__main__`` block that ``predicate`` accepts."""
    return [
        node
        for node in ast.walk(_main_block())
        if isinstance(node, ast.Call) and predicate(node)
    ]


def _is_uvicorn_config_call(node: ast.Call) -> bool:
    """``uvicorn.Config(...)``."""
    return (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "Config"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "uvicorn"
    )


def _class_node(name: str) -> ast.ClassDef:
    """The class definition of ``name``."""
    for node in _SERVER_TREE.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"server.py has no class {name!r}")


def _method_node(class_name: str, method_name: str) -> ast.FunctionDef:
    """The method definition of ``class_name.method_name``."""
    for node in _class_node(class_name).body:
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == method_name
        ):
            return node
    raise AssertionError(
        f"server.py has no method {class_name}.{method_name}"
    )


def _function_node(name: str) -> ast.FunctionDef:
    """The module-level function definition of ``name``."""
    for node in _SERVER_TREE.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"server.py has no function {name!r}")


def _call_label(node: ast.Call) -> str:
    """A readable name for the function a call calls.

    ``super().shutdown(...)`` reads as ``super.shutdown``; a call on a
    name reads as ``name.attr``.
    """
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        base = func.value
        if (
            isinstance(base, ast.Call)
            and isinstance(base.func, ast.Name)
            and base.func.id == "super"
        ):
            return f"super.{func.attr}"
        if isinstance(base, ast.Name):
            return f"{base.id}.{func.attr}"
    return ast.dump(func)


def _lifespan_finally_body() -> list:
    """The statements of the lifespan's ``finally`` block, in order."""
    function = _function_node("_lifespan")
    for node in function.body:
        if isinstance(node, ast.Try) and node.finalbody:
            return node.finalbody
    raise AssertionError("the lifespan has no finally block")


# ---------------------------------------------------------------------------
# 1. The drain is bounded
# ---------------------------------------------------------------------------


def test_the_config_carries_a_bounded_graceful_shutdown():
    """``uvicorn.Config`` must be built with a finite drain timeout.

    uvicorn's own default is ``None``, which means *wait for ever*:
    ``await asyncio.wait_for(self._wait_tasks_to_complete(), timeout=None)``
    never returns on its own.  A connection that never closes -- the
    Feishu notifier's HTTP self-call holds one -- then keeps the
    process alive until the supervisor's SIGKILL, and the lifespan's
    ``finally`` (which writes the shutdown checkpoint) never runs.

    So the keyword has to be there, it has to name the module constant
    (so the number is one fact and not two), and the constant has to be
    a finite positive number.
    """
    config_calls = _calls_in_main(_is_uvicorn_config_call)
    assert len(config_calls) == 1, (
        "server.py must build exactly one uvicorn.Config; found "
        f"{len(config_calls)}"
    )
    keywords = {kw.arg: kw.value for kw in config_calls[0].keywords}

    assert "timeout_graceful_shutdown" in keywords, (
        "the drain must be bounded: uvicorn.Config needs "
        "timeout_graceful_shutdown"
    )
    value = keywords["timeout_graceful_shutdown"]
    assert isinstance(value, ast.Name), (
        "the timeout must be the module constant, not a literal: "
        f"{ast.dump(value)}"
    )
    assert value.id == "GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS", value.id

    timeout = server.GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS
    assert isinstance(timeout, (int, float)) and not isinstance(timeout, bool), (
        f"the timeout must be a number, got {timeout!r}"
    )
    assert math.isfinite(timeout) and timeout > 0, (
        f"the timeout must be finite and positive, got {timeout!r}"
    )


def test_the_timeout_is_a_real_uvicorn_option():
    """The constant has to be one uvicorn accepts.

    A constant that uvicorn's ``Config`` rejects would raise at boot,
    which is a worse failure than the hang it replaces.
    """
    config = uvicorn.Config(
        server.app,
        host="127.0.0.1",
        port=0,
        lifespan="off",
        timeout_graceful_shutdown=server.GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS,
    )
    assert config.timeout_graceful_shutdown == (
        server.GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS
    )


# ---------------------------------------------------------------------------
# 2. The checkpoint pass runs before the drain
# ---------------------------------------------------------------------------


def _make_server() -> "server._PdtServer":
    """A ``_PdtServer`` that has never served a request."""
    config = uvicorn.Config(
        server.app, host="127.0.0.1", port=0, lifespan="off",
    )
    return server._PdtServer(config=config)


def test_the_checkpoint_pass_runs_before_the_uvicorn_drain(monkeypatch):
    """The checkpoints have to be on disk *before* uvicorn waits.

    The drain is the thing that hangs, so a checkpoint written after it
    is a checkpoint the hang costs.  The subclass therefore runs the
    pass first and only then calls ``super().shutdown()``.
    """
    order = []

    monkeypatch.setattr(
        server, "_shutdown_checkpoint_pass", lambda: order.append("checkpoint")
    )

    async def _fake_super_shutdown(self, sockets=None):
        order.append("drain")

    monkeypatch.setattr(uvicorn.Server, "shutdown", _fake_super_shutdown)

    instance = _make_server()
    asyncio.run(instance.shutdown())

    assert order == ["checkpoint", "drain"], (
        "the checkpoint pass must precede uvicorn's drain"
    )


def test_the_checkpoint_call_precedes_the_super_call_in_the_source():
    """The same order, read out of the source.

    The behavioural test above proves the order for the instance it
    drives; this one proves it for the class as it is written, so a
    reordering that keeps the behaviour would still have to be argued
    for rather than slipped in.

    It reads the *parsed* method rather than its text: a call that was
    commented out is still text, so a text search would keep finding it
    and the check would go green over a method that does not do the
    thing.
    """
    method = _method_node("_PdtServer", "shutdown")
    labels = []
    for statement in method.body:
        call = None
        if isinstance(statement, ast.Expr):
            call = statement.value
        elif isinstance(statement, ast.Await):
            call = statement.value
        if isinstance(call, ast.Await):
            # ``await super().shutdown(...)`` -- the await wraps the call.
            call = call.value
        if isinstance(call, ast.Call):
            labels.append(_call_label(call))

    assert labels == ["_shutdown_checkpoint_pass", "super.shutdown"], labels


def test_the_server_that_runs_is_the_one_that_writes_the_checkpoint():
    """The ``__main__`` block must build the subclass, not the base class.

    A ``_PdtServer`` that nothing instantiates is a class that never
    runs, and the whole ordering would be a decoration.
    """
    calls = _calls_in_main(
        lambda node: isinstance(node.func, ast.Name)
        and node.func.id == "_PdtServer"
    )
    assert len(calls) == 1, (
        "the __main__ block must build exactly one _PdtServer; found "
        f"{len(calls)}"
    )
    assert not _calls_in_main(
        lambda node: isinstance(node.func, ast.Attribute)
        and node.func.attr == "Server"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "uvicorn"
    ), "the base class must not be instantiated in __main__"


# ---------------------------------------------------------------------------
# 3. The checkpoint pass is still part of the shutdown sweep
# ---------------------------------------------------------------------------


class _FakeProc:
    """The two attributes the shutdown path asks a process for."""

    def __init__(self, pid: int = 4242) -> None:
        self.pid = pid

    def poll(self):
        """``None`` means "still running"."""
        return None


@pytest.fixture
def shutdown_env(tmp_path, monkeypatch):
    """A server whose shutdown path is observable, and harmless."""
    reset_shutdown_checkpoint_state()
    server._reset_shutdown_flag()

    monkeypatch.setattr(server, "PLANS_DIR", tmp_path)
    monkeypatch.setattr(server, "_execution_state", {})
    monkeypatch.setattr(server, "_verification_state", {})
    monkeypatch.setattr(server, "_verification_legacy_state", {})
    monkeypatch.setattr(server, "_kill_process_tree", lambda proc: None)
    monkeypatch.setattr(server, "_sweep_process_ledgers", lambda *a, **k: [])
    monkeypatch.setattr(
        shutdown_checkpoint,
        "_default_interruption_for",
        lambda plan_id, plan_dir: ([], []),
    )
    yield tmp_path
    reset_shutdown_checkpoint_state()
    server._reset_shutdown_flag()


def test_the_sweep_still_runs_the_checkpoint_pass(monkeypatch, shutdown_env):
    """``_shutdown_all_executions`` must still write the checkpoints.

    The pass was extracted into its own function so that
    :class:`server._PdtServer` could run it before the drain.  The
    extraction must not have taken it out of the sweep.
    """
    calls = []
    monkeypatch.setattr(
        server, "_shutdown_checkpoint_pass", lambda: calls.append("pass")
    )

    server._shutdown_all_executions()

    assert calls == ["pass"], "the sweep must still run the checkpoint pass"


def test_the_sweep_still_writes_a_checkpoint_on_disk(shutdown_env):
    """And the behaviour behind the call is unchanged.

    The wiring test above could be satisfied by a call that writes
    nothing.  This one is the end-to-end claim: an in-flight plan gets
    a checkpoint file, and the kill happens after it is there.
    """
    plan_dir = shutdown_env / "p1"
    plan_dir.mkdir(parents=True, exist_ok=True)
    server._execution_state["p1"] = {"status": "running", "process": _FakeProc()}

    server._shutdown_all_executions()

    checkpoint = shutdown_env / "p1" / "pause_state.json"
    assert checkpoint.exists(), "the sweep must still write the checkpoint"


def test_the_checkpoint_pass_twice_changes_nothing(shutdown_env):
    """The pass is idempotent, so running it early costs nothing.

    :class:`server._PdtServer` runs the pass before the drain and the
    lifespan's ``finally`` runs it again before the first SIGTERM.  The
    second run has to be a no-op: the flag is a set-flag, the writer
    remembers the plans it stamped, and the stand-down only touches a
    plan that is still ``running``.
    """
    plan_dir = shutdown_env / "p1"
    plan_dir.mkdir(parents=True, exist_ok=True)
    server._execution_state["p1"] = {"status": "running", "process": _FakeProc()}

    server._shutdown_checkpoint_pass()
    first = (plan_dir / "pause_state.json").read_text(encoding="utf-8")

    server._shutdown_checkpoint_pass()
    second = (plan_dir / "pause_state.json").read_text(encoding="utf-8")

    assert first == second, "the second pass must not restamp the checkpoint"
    assert server._shutdown_interrupted("p1") is True
    assert server._execution_state["p1"]["status"] == "stopped"


# ---------------------------------------------------------------------------
# 4. The in-flight count is taken in the worker thread
# ---------------------------------------------------------------------------


def test_a_cancelled_request_task_does_not_count_its_handler_out():
    """Cancelling the task is not the same as stopping the handler.

    uvicorn's timeout cancels the request task and moves on.  The
    ``CancelledError`` is raised in the awaiting task; the synchronous
    handler keeps running in its worker thread until it returns.  A
    count taken around the ``await`` would therefore read zero exactly
    when the thread is still working -- which is the moment the
    shutdown has to know about.
    """

    async def _scenario():
        started = threading.Event()
        release = threading.Event()
        handler_threads = []

        def _slow():
            handler_threads.append(threading.current_thread())
            started.set()
            release.wait(5.0)
            return "done"

        task = asyncio.create_task(fastapi.routing.run_in_threadpool(_slow))
        await asyncio.sleep(0.1)
        assert started.is_set(), "the handler must have started"
        assert server._inflight_handler_threads == 1

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # The task is gone; the thread is not.
        assert server._inflight_handler_threads == 1, (
            "a cancelled task must not count its handler out"
        )

        release.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if server._inflight_handler_threads == 0:
                break
            await asyncio.sleep(0.01)

        assert server._inflight_handler_threads == 0, (
            "the count must return to zero when the handler returns"
        )
        assert handler_threads[0] is not threading.main_thread(), (
            "the count must be taken in the worker thread"
        )

    asyncio.run(_scenario())


def test_a_handler_that_raises_is_still_counted_out():
    """The decrement is on every path out of the handler."""
    with pytest.raises(ValueError):
        server._counted_handler_call(_boom)()
    assert server._inflight_handler_threads == 0


def _boom():
    raise ValueError("the handler failed")


def test_the_counter_is_installed_on_the_fastapi_routing_module():
    """The count only covers the handlers if the seam is in place."""
    assert fastapi.routing.run_in_threadpool is server._counting_run_in_threadpool
    server._install_handler_thread_counter()
    assert fastapi.routing.run_in_threadpool is server._counting_run_in_threadpool, (
        "installing the counter twice must not wrap it twice"
    )


# ---------------------------------------------------------------------------
# 5. The wait is bounded and never raises
# ---------------------------------------------------------------------------


def test_the_wait_returns_at_once_when_nothing_is_in_flight():
    """Nothing in flight, nothing to wait for."""
    assert server._inflight_handler_threads == 0

    started = time.monotonic()
    asyncio.run(server._wait_for_inflight_handler_threads(timeout=5.0))
    elapsed = time.monotonic() - started

    assert elapsed < 0.5, f"the wait must return at once, took {elapsed:.3f}s"


def test_the_wait_waits_for_a_handler_that_finishes():
    """A handler that ends is waited for -- and then the count is zero."""
    release = threading.Event()
    finished = threading.Event()

    def _holder():
        try:
            release.wait(5.0)
        finally:
            finished.set()

    counted = server._counted_handler_call(_holder)
    thread = threading.Thread(target=counted, daemon=True)
    thread.start()

    deadline = time.monotonic() + 5.0
    while server._inflight_handler_threads == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server._inflight_handler_threads == 1

    started = time.monotonic()
    release.set()

    async def _wait():
        await server._wait_for_inflight_handler_threads(timeout=5.0)

    asyncio.run(_wait())
    elapsed = time.monotonic() - started

    assert server._inflight_handler_threads == 0
    assert finished.is_set()
    assert elapsed < 4.0, f"the wait must end with the handler, took {elapsed:.3f}s"


def test_the_wait_is_bounded_when_a_handler_never_returns():
    """A handler that never returns must not keep the process alive.

    The wait gives up at the bound, logs it, and returns -- it does not
    raise, because an exception here would cost the shutdown every
    step that comes after it.
    """
    release = threading.Event()

    def _holder():
        release.wait(30.0)

    counted = server._counted_handler_call(_holder)
    thread = threading.Thread(target=counted, daemon=True)
    thread.start()

    deadline = time.monotonic() + 5.0
    while server._inflight_handler_threads == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server._inflight_handler_threads == 1

    started = time.monotonic()
    asyncio.run(server._wait_for_inflight_handler_threads(timeout=0.3))
    elapsed = time.monotonic() - started

    try:
        assert 0.2 <= elapsed < 3.0, (
            f"the wait must give up at the bound, took {elapsed:.3f}s"
        )
        assert server._inflight_handler_threads == 1, (
            "the handler really is still running"
        )
    finally:
        release.set()
        thread.join(timeout=5.0)
        deadline = time.monotonic() + 5.0
        while server._inflight_handler_threads and time.monotonic() < deadline:
            time.sleep(0.01)
    assert server._inflight_handler_threads == 0


def test_the_wait_never_raises():
    """The wait is on the shutdown path: it must not raise."""
    asyncio.run(server._wait_for_inflight_handler_threads(timeout=0.0))


# ---------------------------------------------------------------------------
# 6. The wait happens before the shutdown begin line
# ---------------------------------------------------------------------------


def test_the_lifespan_waits_for_the_threads_before_it_logs_the_shutdown():
    """The wait has to come first in the lifespan's ``finally``.

    Everything the shutdown does after this point tears state down, and
    a handler thread that is still running is writing into it.  So the
    wait is the first thing the ``finally`` does -- before the
    "shutdown begin" line, which is the log that says when the shutdown
    started.

    The check reads the *parsed* ``finally`` block: a wait that was
    commented out is still text, and a text search would keep finding
    it.
    """
    finally_body = _lifespan_finally_body()

    first = finally_body[0]
    # ``await foo()`` is an expression statement wrapping the await.
    if isinstance(first, ast.Expr):
        first = first.value
    assert isinstance(first, ast.Await), (
        "the first statement of the finally block must be the wait: "
        f"{ast.dump(first)}"
    )
    assert isinstance(first.value, ast.Call), ast.dump(first.value)
    assert isinstance(first.value.func, ast.Name), ast.dump(first.value.func)
    assert first.value.func.id == "_wait_for_inflight_handler_threads", (
        first.value.func.id
    )

    # And the "shutdown begin" line has to come after it.
    begin_at = None
    for index, statement in enumerate(finally_body):
        if "[server_lifecycle] shutdown begin" in ast.dump(statement):
            begin_at = index
            break
    assert begin_at is not None, "the finally block does not log the shutdown"
    assert begin_at > 0, (
        "the wait must come before the shutdown begin line, not after it"
    )
