"""验证链路的临时产物回收 —— 轮次证据留几轮、worker 沙箱什么时候走。

背景
----
验证链路每跑一轮就在磁盘上留下两样东西，而它们**只进不出**：

* ``<tree>/.pdt/verify/round-<n>/`` —— 树护栏每量一次工具调用就拍一份
  快照（一整棵树的哈希清单）。判定层读的是**账本**
  （``.pdt/vp_write_scope/mutations/``），不是这些快照；一轮测完之后，它的
  快照对下一轮、对判定、对任何守护都没有价值 —— 但历史轮次永远不会被淘汰。
* ``<temp>/pdt-verification-worker-*/`` —— 验证 worker 写自己那份 state DB
  副本的沙箱。轮次结束之后副本一文不值（判决是以**事实**回传给父进程的），
  但目录自己不会消失，于是每一轮都在磁盘上留下一份完整的数据库副本。
* ``<temp>/pdt-vp-scratch-*/`` —— **VP 的临时探针根**。验证点
  子代理自己建的隔离拷贝、探针树、临时仓库原本落在临时目录的**根**下，名字
  和生命周期都不受框架约束 —— 框架里没有任何回收它们的代码，于是每一轮都在
  那堆上加一层。现在框架**拥有**一个根：一轮一个，父进程建、子代理往里建、
  轮次结束删。

这份测试钉八件事
----------------
  1. 某一轮的证据目录**第一次出现**时，比它更旧的轮次被删掉；
  2. 留几轮由 ``PDT_TREE_GUARD_KEEP_ROUNDS`` 决定，默认 2；非法值回退默认值；
  3. **当前轮**（和比它更新的轮次）永远不被回收；
  4. 静止了一天的 worker 沙箱在**下一次**建沙箱时被清掉，还在用的不动；
  5. worker 结束（收尸）时，它的沙箱目录被删掉；进程没起来时，沙箱也不留下。
  6. 派发出去的 worker 带着一个 **VP 探针根**，handle 上也带着它；
  7. 静止了一天的 VP 探针根在**下一次**建沙箱时被清掉，还在用的不动；
  8. 轮次收尸时，VP 探针根跟着 handle 一起走；prompt 里写的路径与清扫那
     一边认领的目录是**同一个**名字空间。

测的是**生产入口**：树护栏的钩子入口（``verification_tree_guard.main``）、
建沙箱的那条路（``routes.verification._worker_sandbox_db``）、收尸的那条路
（``routes.verification.reap_verification_round``）、派发的那条路
（``routes.verification.spawn_verification_worker``）、渲染 prompt 的那条路
（``verification_subagent.VerificationSubAgent._system_instruction``）——
不是直接摸内部函数。

不变量
------
一切都在 ``tmp_path`` 里：不碰操作员的 state.db，不往真实的临时目录里写，
不起任何子进程（收尸那条路的子进程是假的）。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

# ``server`` first: it and ``verification_loop`` import each other.
import server as server_mod  # noqa: E402
import executor_runtime  # noqa: E402
import verification_tree_guard  # noqa: E402
import verification_subagent as subagent_mod  # noqa: E402
import verification_worker as worker_mod  # noqa: E402
from routes import verification as routes_verification  # noqa: E402


#: 收尸那条路用的计划号。
PLAN_ID = "plan-temp-retention"


# ---------------------------------------------------------------------------
# Helpers —— 树护栏的钩子入口
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    """Run git inside ``repo``."""
    subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _init_repo(repo: Path) -> Path:
    """Create a throw-away git repository with one tracked file.

    树护栏量的必须是 git 工作树 —— ``tree_snapshot.snapshot`` 拒绝一棵
    不是工作树的目录。
    """
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "seed")
    return repo


def _round_dirs(repo: Path) -> List[str]:
    """The names of the round directories under ``.pdt/verify``."""
    verify = repo / ".pdt" / "verify"
    if not verify.is_dir():
        return []
    return sorted(p.name for p in verify.iterdir() if p.is_dir())


def _make_round(repo: Path, number: int) -> Path:
    """Create the evidence directory of one round, with one file in it."""
    directory = repo / ".pdt" / "verify" / f"round-{number}"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "snapshot-old.json").write_text("{}\n", encoding="utf-8")
    return directory


def _run_pre(monkeypatch, repo: Path, round_number: int) -> int:
    """Drive the tree guard the way its hook drives it.

    这是**生产入口**：钩子命令跑的就是这个脚本，phase 走环境变量，payload
    走 stdin。
    """
    monkeypatch.setenv("PDT_TREE_GUARD_PHASE", "pre")
    # 可写范围 = 护栏的开关。没设它，护栏完全不生效。
    monkeypatch.setenv("PDT_VP_WRITE_SCOPE", str(repo.parent / "plan"))
    # 被观察的树。
    monkeypatch.setenv("PDT_PROJECT_DIR", str(repo))
    monkeypatch.setenv("PDT_VP_ROUND", str(round_number))
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "echo x"},
        "tool_use_id": "tu_1",
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    return verification_tree_guard.main([])


# ---------------------------------------------------------------------------
# 第一刀之 —— 轮次证据留几轮
# ---------------------------------------------------------------------------


def test_a_new_round_prunes_the_rounds_older_than_the_last_two(
    tmp_path, monkeypatch,
):
    """新的一轮开始 → 只剩最近两轮（round-5、round-6）。"""
    repo = _init_repo(tmp_path / "repo")
    for number in range(1, 6):
        _make_round(repo, number)

    assert _run_pre(monkeypatch, repo, 6) == 0

    assert _round_dirs(repo) == ["round-5", "round-6"], (
        "历史轮次的证据只进不出：每一轮都把上一轮的全部快照留在磁盘上，"
        "而判定层读的是账本、不是这些快照"
    )


def test_keep_rounds_one_keeps_only_the_current_round(tmp_path, monkeypatch):
    """上限是 1 → 只剩当前这一轮。"""
    monkeypatch.setenv("PDT_TREE_GUARD_KEEP_ROUNDS", "1")
    repo = _init_repo(tmp_path / "repo")
    for number in range(1, 6):
        _make_round(repo, number)

    assert _run_pre(monkeypatch, repo, 6) == 0

    assert _round_dirs(repo) == ["round-6"]


def test_keep_rounds_two_keeps_the_current_and_the_previous_round(
    tmp_path, monkeypatch,
):
    """上限是 2 → 当前轮和紧邻它的上一轮。"""
    monkeypatch.setenv("PDT_TREE_GUARD_KEEP_ROUNDS", "2")
    repo = _init_repo(tmp_path / "repo")
    for number in range(1, 6):
        _make_round(repo, number)

    assert _run_pre(monkeypatch, repo, 6) == 0

    assert _round_dirs(repo) == ["round-5", "round-6"]


@pytest.mark.parametrize("value", ["not-a-number", "0", "-3", "2.5", " "])
def test_an_illegal_keep_rounds_falls_back_to_the_default(
    tmp_path, monkeypatch, value,
):
    """非法上限 → 回退到默认值（2 轮）。

    ``0`` 与负数也是非法的：一个"保留 0 轮"的上限会把**当前**轮一起删掉，
    而删掉自己正在写的那一轮不是回收，是自毁。
    """
    monkeypatch.setenv("PDT_TREE_GUARD_KEEP_ROUNDS", value)
    repo = _init_repo(tmp_path / "repo")
    for number in range(1, 6):
        _make_round(repo, number)

    assert _run_pre(monkeypatch, repo, 6) == 0

    assert _round_dirs(repo) == ["round-5", "round-6"], (
        "一个非法上限必须回退到默认值，而不是照着字面执行"
    )


def test_the_round_being_written_is_never_pruned(tmp_path, monkeypatch):
    """当前轮的证据目录和它里面的快照都在。"""
    repo = _init_repo(tmp_path / "repo")
    for number in range(1, 6):
        _make_round(repo, number)

    assert _run_pre(monkeypatch, repo, 6) == 0

    current = repo / ".pdt" / "verify" / "round-6"
    assert current.is_dir(), "当前轮的证据目录被回收了"
    assert (current / "snapshot-tu_1.json").exists(), (
        "当前轮的快照没有落盘"
    )


def test_a_round_newer_than_the_current_one_survives(tmp_path, monkeypatch):
    """比当前轮**更新**的轮次不动 —— 回收只往回看。"""
    repo = _init_repo(tmp_path / "repo")
    for number in range(1, 6):
        _make_round(repo, number)
    _make_round(repo, 7)

    assert _run_pre(monkeypatch, repo, 6) == 0

    assert _round_dirs(repo) == ["round-5", "round-6", "round-7"], (
        "回收只删比当前轮更旧的轮次；更新的那一轮有人在写"
    )


def test_a_round_that_already_exists_is_not_pruned_again(tmp_path, monkeypatch):
    """轮次目录已经存在 → 不再触发一次回收。"""
    repo = _init_repo(tmp_path / "repo")
    for number in range(1, 6):
        _make_round(repo, number)

    assert _run_pre(monkeypatch, repo, 6) == 0
    assert _run_pre(monkeypatch, repo, 6) == 0

    assert _round_dirs(repo) == ["round-5", "round-6"]


# ---------------------------------------------------------------------------
# 第二刀 —— worker 沙箱的回收
# ---------------------------------------------------------------------------


def _state_db(path: Path) -> Path:
    """A throw-away state database the sandbox may copy."""
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS probe (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()
    return path


def _temp_dir(monkeypatch, tmp_path: Path) -> Path:
    """Point the system temp directory at a throw-away one.

    ``tempfile.tempdir`` 是 ``gettempdir()`` 的缓存；把它指到测试目录上，
    建沙箱和清扫沙箱就都落在那里，而不是操作员的临时目录。
    """
    directory = tmp_path / "temp"
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(tempfile, "tempdir", str(directory))
    return directory


def _fake_sandbox(base: Path, name: str, age_seconds: float) -> Path:
    """A sandbox directory that looks ``age_seconds`` old.

    目录**和它里面的文件**都是那么老 —— 一个里面还有刚写过的文件的沙箱
    是在用的，不是遗留（那是另一条用例）。
    """
    directory = base / name
    directory.mkdir(parents=True, exist_ok=True)
    scratch = directory / "worker-scratch.db"
    scratch.write_text("scratch\n", encoding="utf-8")
    stamp = time.time() - age_seconds
    os.utime(scratch, (stamp, stamp))
    os.utime(directory, (stamp, stamp))
    return directory


def test_a_sandbox_that_has_been_idle_for_a_day_is_deleted(
    tmp_path, monkeypatch,
):
    """静止了一天的旧沙箱 → 下一次建沙箱时被清掉。"""
    temp = _temp_dir(monkeypatch, tmp_path)
    stale = _fake_sandbox(temp, "pdt-verification-worker-stale", 25 * 3600)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(_state_db(tmp_path / "s.db")))

    sandbox = routes_verification._worker_sandbox_db()

    assert sandbox is not None, "沙箱没有建起来，这条用例什么也没证明"
    try:
        assert not stale.exists(), (
            "一个静止了一天的沙箱没有在建下一个沙箱时被清掉 —— "
            "每一轮都留下一份完整的数据库副本"
        )
        assert Path(sandbox).parent.is_dir(), "新沙箱不在它该在的地方"
    finally:
        shutil.rmtree(str(Path(sandbox).parent), ignore_errors=True)


def test_a_sandbox_that_was_used_an_hour_ago_survives(tmp_path, monkeypatch):
    """一小时前用过的沙箱还在 → 它不算遗留。"""
    temp = _temp_dir(monkeypatch, tmp_path)
    recent = _fake_sandbox(temp, "pdt-verification-worker-recent", 3600)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(_state_db(tmp_path / "s.db")))

    sandbox = routes_verification._worker_sandbox_db()

    assert sandbox is not None
    try:
        assert recent.is_dir(), (
            "一个一小时前还在用的沙箱被清掉了 —— 清扫只该动真正静止的目录"
        )
    finally:
        shutil.rmtree(str(Path(sandbox).parent), ignore_errors=True)


def test_a_sandbox_that_is_still_being_written_survives(tmp_path, monkeypatch):
    """目录很旧、但里面的文件刚写过 → 它在用，不动它。

    目录自己的 mtime 只在**增删**条目时变，而 sqlite 写 ``-wal`` /
    ``-shm`` 是在写一个已经存在的文件 —— 目录的 mtime 于是会旧下去，尽管
    里面的文件刚刚被写过。
    """
    temp = _temp_dir(monkeypatch, tmp_path)
    busy = _fake_sandbox(temp, "pdt-verification-worker-busy", 25 * 3600)
    (busy / "worker-scratch.db-wal").write_text("wal\n", encoding="utf-8")
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(_state_db(tmp_path / "s.db")))

    sandbox = routes_verification._worker_sandbox_db()

    assert sandbox is not None
    try:
        assert busy.is_dir(), (
            "一个还在被写的沙箱被清掉了 —— 正在跑的轮次不是垃圾"
        )
    finally:
        shutil.rmtree(str(Path(sandbox).parent), ignore_errors=True)


def test_the_sandbox_just_built_survives_the_sweep(tmp_path, monkeypatch):
    """本进程刚建出来的沙箱留在原地。"""
    temp = _temp_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(_state_db(tmp_path / "s.db")))

    sandbox = routes_verification._worker_sandbox_db()

    assert sandbox is not None
    try:
        directory = Path(sandbox).parent
        assert directory.is_dir(), "刚建出来的沙箱不见了"
        assert directory.name.startswith("pdt-verification-worker-")
    finally:
        shutil.rmtree(str(Path(sandbox).parent), ignore_errors=True)


# ---------------------------------------------------------------------------
# 收尸 —— worker 结束时它的沙箱跟着走
# ---------------------------------------------------------------------------


class _FakeProcess:
    """A child that has already exited."""

    def poll(self) -> int:
        return 0


class _FakeHandle:
    """A handle that carries the worker's sandbox directory."""

    def __init__(self, sandbox_dir: str, scratch_dir: str = "") -> None:
        self.fact_seq_start = 0
        self.sandbox_dir = sandbox_dir
        self.scratch_dir = scratch_dir


def _reap(monkeypatch, tmp_path: Path, handle: Any) -> Optional[Dict[str, Any]]:
    """Reap a round with everything but the cursor faked out.

    走的是**生产入口**：``reap_verification_round`` —— 父进程发现子进程不在
    了以后收尸的那条路。
    """
    monkeypatch.setattr(server_mod, "_process_of", lambda state: _FakeProcess())
    monkeypatch.setattr(
        server_mod, "_plan_dir", lambda plan_id: tmp_path / "plan",
    )
    monkeypatch.setattr(
        server_mod, "_verification_worker_handle", lambda plan_id: handle,
    )
    monkeypatch.setattr(
        server_mod, "_round_is_invalidated", lambda plan_id, token: False,
    )
    monkeypatch.setattr(
        server_mod, "_persist_verification_terminal", lambda *a, **k: None,
    )
    monkeypatch.setattr(
        server_mod, "_clear_verification_handle", lambda plan_id: None,
    )
    monkeypatch.setattr(
        server_mod, "_release_verification_connection", lambda plan_id: None,
    )
    monkeypatch.setattr(
        routes_verification,
        "pump_verification_facts",
        lambda plan_id, plan_dir, *, after_seq=0: (0, 0, {"report": None}),
    )
    monkeypatch.setattr(
        routes_verification,
        "finish_verification_stage",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(executor_runtime, "wait_and_record", lambda handle: None)

    return routes_verification.reap_verification_round(
        PLAN_ID, {"epoch": 1, "token": "token-1"},
    )


def test_the_worker_sandbox_is_deleted_when_the_round_is_reaped(
    tmp_path, monkeypatch,
):
    """worker 结束 → 它的沙箱目录被删掉。"""
    sandbox = tmp_path / "pdt-verification-worker-done"
    sandbox.mkdir()
    (sandbox / "worker-scratch.db").write_text("scratch\n", encoding="utf-8")
    handle = _FakeHandle(str(sandbox))

    _reap(monkeypatch, tmp_path, handle)

    assert not sandbox.exists(), (
        "worker 结束之后它的沙箱还留在磁盘上 —— 每一轮都留下一份完整的"
        "数据库副本，而副本里的东西早就以事实的形式回传了"
    )


def test_the_spawn_failure_leaves_no_sandbox_behind(tmp_path, monkeypatch):
    """进程没起来 → 沙箱也不留下（没人会往里写）。"""
    sandbox = tmp_path / "pdt-verification-worker-aborted"
    sandbox.mkdir()
    (sandbox / "worker-scratch.db").write_text("scratch\n", encoding="utf-8")
    monkeypatch.setattr(
        routes_verification,
        "_worker_sandbox_db",
        lambda: str(sandbox / "worker-scratch.db"),
    )

    def _boom(spec: Any) -> Any:
        raise RuntimeError("the process could not be started")

    monkeypatch.setattr(executor_runtime, "spawn", _boom)

    with pytest.raises(RuntimeError):
        routes_verification.spawn_verification_worker(
            PLAN_ID,
            tmp_path / "plan",
            tmp_path / "project",
            epoch=1,
            token="token-1",
            round_number=1,
        )

    assert not sandbox.exists(), (
        "进程没起来，沙箱却留在磁盘上 —— 没有人会往里写，也没有人会读它"
    )


# ---------------------------------------------------------------------------
# 第三刀 —— VP 的临时探针根
# ---------------------------------------------------------------------------
#
# 验证点子代理自己建的隔离拷贝 / 探针树落在临时目录的**根**下，名字和生命
# 周期都不受框架约束 —— 框架源码里没有任何清理它们的代码，于是每一轮都在
# 那堆上加一层。
#
# 现在框架**拥有**一个根：一轮一个，父进程建 → 经 env 传给 worker / VP 子
# 代理 → prompt 里写死具体路径 → 轮次结束（handle 释放）删掉；建新根之前把
# 一天前就静止的旧根清掉。


def _fake_scratch_root(base: Path, name: str, age_seconds: float) -> Path:
    """A VP scratch root that looks ``age_seconds`` old.

    目录**和它里面的文件**都是那么老 —— 一个里面还有刚写过的文件的根是在
    用的，不是遗留（那是另一条用例）。
    """
    directory = base / name
    directory.mkdir(parents=True, exist_ok=True)
    probe = directory / "probe"
    probe.mkdir(parents=True, exist_ok=True)
    (probe / "copy.txt").write_text("copy\n", encoding="utf-8")
    stamp = time.time() - age_seconds
    os.utime(probe / "copy.txt", (stamp, stamp))
    os.utime(probe, (stamp, stamp))
    os.utime(directory, (stamp, stamp))
    return directory


def _spawn_capture(monkeypatch) -> Dict[str, Any]:
    """Fake the spawn so the test can look at what was handed to the child."""
    captured: Dict[str, Any] = {}

    class _Handle:
        pid = 424242

    def _fake_spawn(spec: Any) -> Any:
        captured["spec"] = spec
        return _Handle()

    monkeypatch.setattr(executor_runtime, "spawn", _fake_spawn)
    # 登记 handle 那一步要写库 —— 这条用例与库无关，让它变成空操作。
    monkeypatch.setattr(
        server_mod, "_register_verification_handle", lambda *a, **k: {},
    )
    return captured


def test_the_spawned_worker_gets_a_vp_scratch_root(tmp_path, monkeypatch):
    """派发出去的 worker 带着一个 VP 探针根，handle 上也带着它。

    这个根归这一轮所有：父进程建、子代理往里建、轮次结束删。没有它，子代
    理就在临时目录的根下自己建目录 —— 而那些目录没人认领，也就永远留在那里。
    """
    temp = _temp_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(_state_db(tmp_path / "s.db")))
    captured = _spawn_capture(monkeypatch)

    handle = routes_verification.spawn_verification_worker(
        PLAN_ID,
        tmp_path / "plan",
        tmp_path / "project",
        epoch=1,
        token="token-1",
        round_number=1,
    )

    env = captured["spec"].env
    root = env.get(subagent_mod.VP_SCRATCH_ROOT_ENV)
    try:
        assert root, (
            "派发出去的 worker 没有拿到 VP 探针根 —— 子代理只能自己找地方建"
            "隔离拷贝，于是那些目录谁也不收"
        )
        assert Path(root).name.startswith("pdt-vp-scratch-"), (
            "VP 探针根没有落在框架认领的名字空间里：%s" % (root,)
        )
        assert Path(root).parent == temp, (
            "VP 探针根不在系统临时目录下：%s" % (root,)
        )
        assert Path(root).is_dir(), "VP 探针根没有建起来"
        assert getattr(handle, "scratch_dir", "") == str(root), (
            "handle 上没有这个根 —— 父进程收尸时不知道该删哪个目录"
        )
    finally:
        shutil.rmtree(str(root), ignore_errors=True)
        sandbox = env.get("PDT_STATE_DB_PATH")
        if sandbox:
            shutil.rmtree(str(Path(sandbox).parent), ignore_errors=True)


def test_the_vp_scratch_root_is_deleted_when_the_round_is_reaped(
    tmp_path, monkeypatch,
):
    """worker 结束 → 它的 VP 探针根被删掉（与沙箱同理）。"""
    sandbox = tmp_path / "pdt-verification-worker-done"
    sandbox.mkdir()
    (sandbox / "worker-scratch.db").write_text("scratch\n", encoding="utf-8")
    scratch = tmp_path / "pdt-vp-scratch-done"
    scratch.mkdir()
    (scratch / "probe").mkdir()
    handle = _FakeHandle(str(sandbox), str(scratch))

    _reap(monkeypatch, tmp_path, handle)

    assert not scratch.exists(), (
        "worker 结束之后它的 VP 探针根还留在磁盘上 —— 根里的隔离拷贝是"
        "临时的，判定读的是证据目录里的东西"
    )


def test_the_spawn_failure_leaves_no_vp_scratch_root_behind(
    tmp_path, monkeypatch,
):
    """进程没起来 → 探针根也不留下（没人会往里建目录）。"""
    temp = _temp_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(_state_db(tmp_path / "s.db")))

    def _boom(spec: Any) -> Any:
        raise RuntimeError("the process could not be started")

    monkeypatch.setattr(executor_runtime, "spawn", _boom)

    with pytest.raises(RuntimeError):
        routes_verification.spawn_verification_worker(
            PLAN_ID,
            tmp_path / "plan",
            tmp_path / "project",
            epoch=1,
            token="token-1",
            round_number=1,
        )

    leftovers = sorted(p.name for p in temp.iterdir() if p.is_dir())
    assert leftovers == [], (
        "进程没起来，VP 探针根却留在磁盘上 —— 没有人会往里建目录：%s"
        % (leftovers,)
    )


def test_a_scratch_root_that_has_been_idle_for_a_day_is_deleted(
    tmp_path, monkeypatch,
):
    """静止了一天的旧探针根 → 下一次建沙箱时被清掉。"""
    temp = _temp_dir(monkeypatch, tmp_path)
    stale = _fake_scratch_root(temp, "pdt-vp-scratch-stale", 25 * 3600)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(_state_db(tmp_path / "s.db")))

    sandbox = routes_verification._worker_sandbox_db()

    assert sandbox is not None, "沙箱没有建起来，这条用例什么也没证明"
    try:
        assert not stale.exists(), (
            "一个静止了一天的 VP 探针根没有在建下一个沙箱时被清掉 —— "
            "每一轮都留下一整棵拷贝树"
        )
    finally:
        shutil.rmtree(str(Path(sandbox).parent), ignore_errors=True)


def test_a_scratch_root_that_was_used_an_hour_ago_survives(
    tmp_path, monkeypatch,
):
    """一小时前用过的探针根还在 → 它不算遗留。"""
    temp = _temp_dir(monkeypatch, tmp_path)
    recent = _fake_scratch_root(temp, "pdt-vp-scratch-recent", 3600)
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(_state_db(tmp_path / "s.db")))

    sandbox = routes_verification._worker_sandbox_db()

    assert sandbox is not None
    try:
        assert recent.is_dir(), (
            "一个一小时前还在用的探针根被清掉了 —— 清扫只该动真正静止的目录"
        )
    finally:
        shutil.rmtree(str(Path(sandbox).parent), ignore_errors=True)


def test_a_scratch_root_that_is_still_being_written_survives(
    tmp_path, monkeypatch,
):
    """目录很旧、但里面的文件刚写过 → 它在用，不动它。

    目录自己的 mtime 只在**增删**条目时变，而子代理往里写文件是在写一个
    **已经存在**的文件 —— 目录的 mtime 于是会旧下去，尽管里面的东西刚刚被
    写过。
    """
    temp = _temp_dir(monkeypatch, tmp_path)
    busy = _fake_scratch_root(temp, "pdt-vp-scratch-busy", 25 * 3600)
    (busy / "probe" / "fresh.txt").write_text("fresh\n", encoding="utf-8")
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(_state_db(tmp_path / "s.db")))

    sandbox = routes_verification._worker_sandbox_db()

    assert sandbox is not None
    try:
        assert busy.is_dir(), (
            "一个还在被写的探针根被清掉了 —— 正在跑的轮次不是垃圾"
        )
    finally:
        shutil.rmtree(str(Path(sandbox).parent), ignore_errors=True)


def test_the_writer_and_the_cleaner_agree_on_one_namespace():
    """写 prompt 的那一侧与清扫的那一侧认同**同一个**名字空间。

    两边的拼写一旦漂移，子代理写的东西就没有人收 —— VP-032 的进度日志漂移
    是同一类 bug。这里把两边的名字钉在一起：前缀、变量名、轮号变量。
    """
    assert (
        subagent_mod.VP_SCRATCH_ROOT_PREFIX == routes_verification._VP_SCRATCH_PREFIX
    ), (
        "写 prompt 的前缀与清扫的前缀不是同一个 —— 子代理建的目录清扫认领"
        "不到，那批目录又会留在磁盘上"
    )
    assert subagent_mod.VP_SCRATCH_ROOT_ENV == worker_mod.ENV_VP_SCRATCH_ROOT, (
        "父进程写的变量与子代理读的变量不是同一个 —— 子代理读到的环境变量"
        "永远是空的"
    )
    assert subagent_mod.VP_ROUND_ENV == worker_mod.ENV_ROUND, (
        "轮号变量的两个拼写不是同一个 —— 退回来的根名会指向另一轮"
    )


def test_the_prompt_names_the_concrete_scratch_root(monkeypatch):
    """prompt 里写的是 helper 算出来的那个根 —— 写者与读者不会漂移。"""
    monkeypatch.delenv(subagent_mod.VP_SCRATCH_ROOT_ENV, raising=False)
    agent = subagent_mod.VerificationSubAgent(
        method="code_review", max_retries=1, plan_id="plan-alpha",
    )
    vp = {"id": "VP-032", "title": "t", "verification_method": "code_review"}

    expected = subagent_mod._vp_scratch_root("plan-alpha", 0)

    assert expected in agent._system_instruction(vp), (
        "prompt 里没有那个根的具体路径 —— 子代理不知道该往哪里建隔离拷贝"
    )
    assert subagent_mod.VP_SCRATCH_ROOT_PLACEHOLDER not in agent._system_instruction(
        vp,
    ), "prompt 里还留着占位符 —— 子代理照着占位符建目录"

    # 环境变量设了 → 它说了算（父进程建的那个根）。
    monkeypatch.setenv(
        subagent_mod.VP_SCRATCH_ROOT_ENV, str(Path(tempfile.gettempdir()) / "pdt-vp-scratch-xyz"),
    )
    rendered = agent._system_instruction(vp)
    assert str(Path(tempfile.gettempdir()) / "pdt-vp-scratch-xyz") in rendered, (
        "环境变量里的根没有出现在 prompt 里 —— prompt 与父进程建的不是同一个"
    )


def test_the_fallback_scratch_root_is_deterministic(monkeypatch):
    """环境变量没设时，回退的根名是**确定的**，而且不建目录。"""
    monkeypatch.delenv(subagent_mod.VP_SCRATCH_ROOT_ENV, raising=False)

    first = subagent_mod._vp_scratch_root("plan-alpha", 3)
    second = subagent_mod._vp_scratch_root("plan-alpha", 3)

    assert first == second, (
        "同一个计划同一轮算出两个根名 —— prompt 里写的路径和清扫时认领的"
        "目录可能不是同一个"
    )
    assert Path(first).name.startswith(subagent_mod.VP_SCRATCH_ROOT_PREFIX), (
        "退回来的根不在框架认领的名字空间里：%s" % (first,)
    )
    assert not Path(first).exists(), (
        "算名字的那一步把目录建出来了 —— 建目录是父进程的事"
    )
