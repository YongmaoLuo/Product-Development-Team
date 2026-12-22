"""验证执行器的命令行契约 —— worker 这个 CLI 自己。

被测的是 ``python -m verification_worker``：父进程把「这一轮属于哪个
plan、哪一代、哪个 token」写进环境，子进程读回来、跑一轮、把结果写成
**事实**，然后用退出码告诉父进程这一轮怎么结束的。

为什么这些用例必须起真进程
--------------------------
这一轮验证的是**依赖方向**，而依赖方向只有在真进程里才看得见：

* 子进程**加载了哪些模块** —— 这就是它的依赖集合。父进程里 import 一次
  验证不了这件事：父进程早就把整个后端装进 ``sys.modules`` 了。
* 子进程**动了哪些文件** —— 这是它的写路径。父进程里跑同一个函数，
  库和状态早就被父进程握在手里，「它没动库」就成了一句自述。

四条不变量
----------
1. **退出码说了算。** 跑完一轮是 ``0``；这一轮抛了是 ``1``；连配置都
   不够（没有 plan id、没有 plan 目录）是 ``2``。三件事必须分得开 ——
   「没跑」和「跑了但失败了」不是一回事。
2. **子进程只写事实文件。** 这一轮在 plan 目录里留下的东西只有
   ``executor_facts.jsonl``；状态库一个字节都不动（连 SQLite 的
   ``-wal`` / ``-shm`` 边车文件都不出现 —— 出现过就说明库被打开过）。
3. **失败也是事实。** 这一轮抛异常时，异常写进事实文件（父进程拿得
   到），退出码是 ``1``；配置错误时**什么都没写**，退出码是 ``2``。
4. **子进程没有状态栈。** 把 worker 装进一个干净的解释器，``sys.modules``
   里只有标准库和事实通道 —— 没有 ``plan_state``、没有 ``state_authority``、
   没有任何 ``state_machine.*``。这一条是「写路径不可绕过」的运行时证据：
   孩子根本没有写库的门。

命令行参数覆盖环境
------------------
环境是主通道（父进程 spawn 时写的），命令行是给人手动开一扇门用的。
两处都能说同一件事时，**更具体的那个赢** —— 命令行。
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set

import pytest

import verification_worker


pytestmark = pytest.mark.integration


#: 后端包根目录 —— ``backend/``。
BACKEND_DIR = Path(__file__).resolve().parents[2]

#: 仓库根目录 —— ``backend/`` 的上一级。
#:
#: ``python -m backend.verification_worker`` 是从**仓库根**跑的：那个形态下
#: ``sys.path[0]`` 是仓库根，``backend`` 才是一个包。
REPO_ROOT = BACKEND_DIR.parent

#: 跑子进程的解释器 —— 就是跑这个套件的解释器。
PYTHON = sys.executable

#: 一个子进程该在多久之内结束（秒）。
EXIT_BUDGET_SECONDS = 60.0

#: 这一轮的 plan id / 代次 / token。
PLAN_ID = "plan-cli"
EPOCH = 3
TOKEN = "token-cli"

#: 子进程里**不许**出现的模块 —— 状态栈。
#:
#: ``state_machine`` 整个包都在里面：``connection`` 开库、``schema`` 迁库、
#: repositories 写库。孩子身上只要有其中一个，就等于有了一扇写库的门。
FORBIDDEN_MODULES = (
    "plan_state",
    "state_authority",
    "routing_repository",
    "verification_repository",
    "state_machine",
)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _write_runner(directory: Path, name: str, body: List[str]) -> str:
    """写一个"一轮验证"的替身，返回它的 ``模块:函数`` 名字。

    替身通过 ``package.module:callable`` 这道门被 worker 解析到 ——
    这是 worker 文档里写明的第三种 runner 形状，也是测试用的那种。
    """
    directory.mkdir(parents=True, exist_ok=True)
    module = directory / ("%s.py" % (name,))
    module.write_text("\n".join(body) + "\n", encoding="utf-8")
    return "%s:run" % (name,)


def _passing_runner(directory: Path) -> str:
    """一个报 ``passed`` 的替身，并把这一轮的结论作为事实发出来。"""
    return _write_runner(
        directory,
        "pdt_cli_round_runner",
        [
            "def run(context):",
            "    context.emit(",
            "        'verification_round_report',",
            "        plan_id=context.config.plan_id,",
            "        round=context.config.round,",
            "        report={'report': {}, 'judgment': {'status': 'passed'}},",
            "    )",
            "    return {",
            "        'status': 'passed',",
            "        'stop_reason': None,",
            "        'repair_tasks': [],",
            "    }",
        ],
    )


def _raising_runner(directory: Path) -> str:
    """一个抛异常的替身 —— 用来测「这一轮失败了」这一条路。"""
    return _write_runner(
        directory,
        "pdt_cli_raising_runner",
        [
            "def run(context):",
            "    raise RuntimeError('the round exploded')",
        ],
    )


#: worker 的环境变量都在这个前缀下（``verification_worker`` 的 ``ENV_*``）。
_WORKER_ENV_PREFIX = "PDT_VERIFICATION_"


def _worker_env_keys() -> Set[str]:
    """worker 自己认的环境变量名（**从模块里读**，不抄名单）。

    抄名单追不上新增的那一项：今天多了一个 ``ENV_SEQ_START``，名单上还
    没有它，于是它就顺着环境流进了子进程 —— 事实的编号从那儿起（259、
    260、261……），而单跑时永远是 1。两条用例都绿，线上那条编号是错的。

    Args:
        无。

    Returns:
        worker 认的环境变量名集合。
    """
    return {
        value
        for name, value in vars(verification_worker).items()
        if name.startswith("ENV_") and isinstance(value, str)
    }


def _without_inherited_worker_env(env: Dict[str, str]) -> Dict[str, str]:
    """把环境里**继承来的** worker 变量全部去掉。

    「事实编号从 1 起」这条契约不能依赖「lane 里恰好没人碰过环境」：
    环境里残留一个 ``PDT_VERIFICATION_FACT_SEQ_START``，事实就从那儿起。

    清的是**整个命名空间**（加上模块里登记的每一个 ``ENV_*``），不是
    名单上的几项 —— 名单永远追不上新增的那一项。

    Args:
        env: 父进程的环境（通常是一份 ``os.environ`` 的拷贝）。

    Returns:
        去掉继承来的 worker 变量之后的环境。
    """
    known = _worker_env_keys()
    return {
        key: value
        for key, value in env.items()
        if not key.startswith(_WORKER_ENV_PREFIX) and key not in known
    }


def _environment(
    plan_dir: Path,
    runner_dir: Path,
    state_db: Path,
    **overrides: object,
) -> Dict[str, str]:
    """子进程的环境。

    ``PDT_STATE_DB_PATH`` 指向一个**不存在**的文件：worker 不该碰它，
    碰了就会留下痕迹（文件本身，或者 SQLite 的 ``-wal`` / ``-shm`` 边车）。

    继承来的 worker 变量**全部**清掉（见
    :func:`_without_inherited_worker_env`）：这一节要证明的是「环境里
    写了什么，这一轮就做什么」，环境里残留的变量会替它把话说了。
    """
    env = _without_inherited_worker_env(dict(os.environ))
    env["PYTHONPATH"] = os.pathsep.join([str(runner_dir), str(BACKEND_DIR)])
    env["PDT_STATE_DB_PATH"] = str(state_db)
    env[verification_worker.ENV_PLAN_ID] = PLAN_ID
    env[verification_worker.ENV_EPOCH] = str(EPOCH)
    env[verification_worker.ENV_TOKEN] = TOKEN
    env[verification_worker.ENV_PLAN_DIR] = str(plan_dir)
    for key, value in overrides.items():
        env[key] = "" if value is None else str(value)
    return env


def _run_cli(env: Dict[str, str], args: Optional[List[str]] = None):
    """跑一次 worker 的命令行，返回子进程。"""
    return subprocess.run(
        [PYTHON, "-m", "verification_worker"] + list(args or []),
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=EXIT_BUDGET_SECONDS,
    )


def _facts(plan_dir: Path) -> List[Dict]:
    """plan 目录里的事实行，按写入顺序。"""
    path = plan_dir / "executor_facts.jsonl"
    if not path.is_file():
        return []
    rows: List[Dict] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if raw:
            rows.append(json.loads(raw))
    return rows


def _kinds(plan_dir: Path) -> List[str]:
    """事实的种类，按写入顺序。"""
    return [str(row.get("kind")) for row in _facts(plan_dir)]


def _state_db_traces(state_db: Path) -> List[str]:
    """状态库留下的任何痕迹（库文件本身，或者 SQLite 的边车文件）。"""
    traces = []
    for candidate in (
        state_db,
        Path(str(state_db) + "-wal"),
        Path(str(state_db) + "-shm"),
        Path(str(state_db) + "-journal"),
    ):
        if candidate.exists():
            traces.append(candidate.name)
    return traces


# ---------------------------------------------------------------------------
# 退出码说了算
# ---------------------------------------------------------------------------


def test_cli_runs_a_round_and_reports_it_with_the_finished_code(
    tmp_path: Path,
) -> None:
    """跑完一轮是退出码 0，事实文件里有这一轮的开始和结束。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _environment(
        plan_dir,
        runner_dir,
        state_db,
        **{
            verification_worker.ENV_RUNNER: _passing_runner(runner_dir),
        },
    )

    result = _run_cli(env)

    assert result.returncode == verification_worker.EXIT_ROUND_FINISHED, (
        "the worker exited with %d instead of %d; stderr:\n%s"
        % (
            result.returncode,
            verification_worker.EXIT_ROUND_FINISHED,
            result.stderr,
        )
    )
    assert _kinds(plan_dir) == [
        verification_worker.FACT_ROUND_STARTED,
        verification_worker.FACT_ROUND_REPORT,
        verification_worker.FACT_ROUND_FINISHED,
    ]
    rows = _facts(plan_dir)
    assert [row["seq"] for row in rows] == [1, 2, 3]
    assert [row["epoch"] for row in rows] == [EPOCH, EPOCH, EPOCH]
    assert rows[-1]["status"] == "passed"


def test_cli_reports_a_missing_configuration_without_writing_anything(
    tmp_path: Path,
) -> None:
    """配置不够是退出码 2，而且**什么都没写**。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _environment(
        plan_dir,
        runner_dir,
        state_db,
        **{verification_worker.ENV_PLAN_ID: ""},
    )

    result = _run_cli(env)

    assert result.returncode == verification_worker.EXIT_CONFIG_ERROR, (
        "the worker exited with %d instead of %d; stderr:\n%s"
        % (
            result.returncode,
            verification_worker.EXIT_CONFIG_ERROR,
            result.stderr,
        )
    )
    # 没跑过，就不能有事实。
    assert _facts(plan_dir) == []
    assert list(plan_dir.iterdir()) == []


def test_cli_reports_a_missing_plan_directory_as_a_configuration_error(
    tmp_path: Path,
) -> None:
    """plan 目录不在，是配置错误（2），不是这一轮失败（1）。"""
    plan_dir = tmp_path / "not-there"
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _environment(
        plan_dir,
        runner_dir,
        state_db,
        **{verification_worker.ENV_RUNNER: _passing_runner(runner_dir)},
    )

    result = _run_cli(env)

    assert result.returncode == verification_worker.EXIT_CONFIG_ERROR
    assert not plan_dir.exists()


def test_cli_records_a_failed_round_as_a_fact(tmp_path: Path) -> None:
    """这一轮抛了异常：退出码 1，异常在事实文件里。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _environment(
        plan_dir,
        runner_dir,
        state_db,
        **{verification_worker.ENV_RUNNER: _raising_runner(runner_dir)},
    )

    result = _run_cli(env)

    assert result.returncode == verification_worker.EXIT_ROUND_ERROR, (
        "the worker exited with %d instead of %d; stderr:\n%s"
        % (
            result.returncode,
            verification_worker.EXIT_ROUND_ERROR,
            result.stderr,
        )
    )
    assert _kinds(plan_dir) == [
        verification_worker.FACT_ROUND_STARTED,
        verification_worker.FACT_ROUND_FAILED,
    ]
    failure = _facts(plan_dir)[-1]
    assert failure["error_type"] == "RuntimeError"
    assert "the round exploded" in str(failure["error"])


# ---------------------------------------------------------------------------
# 子进程只写事实文件
# ---------------------------------------------------------------------------


def test_cli_leaves_only_the_fact_file_behind(tmp_path: Path) -> None:
    """这一轮在 plan 目录里留下的东西只有事实文件。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _environment(
        plan_dir,
        runner_dir,
        state_db,
        **{verification_worker.ENV_RUNNER: _passing_runner(runner_dir)},
    )

    result = _run_cli(env)

    assert result.returncode == verification_worker.EXIT_ROUND_FINISHED
    assert [path.name for path in sorted(plan_dir.iterdir())] == [
        "executor_facts.jsonl",
    ]


def test_cli_never_opens_the_state_database(tmp_path: Path) -> None:
    """状态库一个字节都不动 —— 连 SQLite 的边车文件都不出现。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _environment(
        plan_dir,
        runner_dir,
        state_db,
        **{verification_worker.ENV_RUNNER: _passing_runner(runner_dir)},
    )

    result = _run_cli(env)

    assert result.returncode == verification_worker.EXIT_ROUND_FINISHED
    assert _state_db_traces(state_db) == [], (
        "the worker touched the state database: %s. The child speaks "
        "facts; the parent applies them."
        % (", ".join(_state_db_traces(state_db)),)
    )


# ---------------------------------------------------------------------------
# 子进程没有状态栈
# ---------------------------------------------------------------------------


def _loaded_modules(env: Dict[str, str]) -> List[str]:
    """子进程里被装进 ``sys.modules`` 的模块名。"""
    script = (
        "import json, sys; import verification_worker; "
        "print(json.dumps(sorted(sys.modules)))"
    )
    result = subprocess.run(
        [PYTHON, "-c", script],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=EXIT_BUDGET_SECONDS,
    )
    assert result.returncode == 0, (
        "the child process failed to import the worker; stderr:\n%s"
        % (result.stderr,)
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_the_child_loads_no_state_stack(tmp_path: Path) -> None:
    """worker 装进一个干净的解释器时，身上没有状态栈。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _environment(plan_dir, runner_dir, state_db)

    loaded = _loaded_modules(env)

    offenders = [
        name
        for name in loaded
        if any(
            name == forbidden or name.startswith(forbidden + ".")
            for forbidden in FORBIDDEN_MODULES
        )
    ]
    assert not offenders, (
        "the worker loaded the state stack: %s. The child has no state "
        "library, so it has no way to write the plan's state except the "
        "fact channel." % (", ".join(offenders),)
    )


def test_the_fact_channel_is_the_childs_only_route_to_the_authority(
    tmp_path: Path,
) -> None:
    """孩子身上唯一的仓库模块就是事实通道 —— 没有第二扇门。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _environment(plan_dir, runner_dir, state_db)

    loaded = _loaded_modules(env)

    assert "executor_facts" in loaded, (
        "the worker did not load the fact channel, so it has no route to "
        "the authority at all: %s" % (sorted(loaded),)
    )


# ---------------------------------------------------------------------------
# 命令行覆盖环境
# ---------------------------------------------------------------------------


def test_cli_arguments_win_over_the_environment(tmp_path: Path) -> None:
    """命令行比环境更具体：更具体的那个赢。"""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _environment(
        plan_dir,
        runner_dir,
        state_db,
        **{verification_worker.ENV_RUNNER: _passing_runner(runner_dir)},
    )

    result = _run_cli(
        env,
        ["--plan-id", "plan-from-argv", "--epoch", "9", "--token", "tok-argv"],
    )

    assert result.returncode == verification_worker.EXIT_ROUND_FINISHED, (
        "the worker exited with %d; stderr:\n%s"
        % (result.returncode, result.stderr)
    )
    rows = _facts(plan_dir)
    assert {row["plan_id"] for row in rows} == {"plan-from-argv"}
    assert {row["epoch"] for row in rows} == {9}
    started = rows[0]
    assert started["token"] == "tok-argv"


# ---------------------------------------------------------------------------
# 入口本身：``python -m backend.verification_worker --plan-id … --epoch … --token …``
# ---------------------------------------------------------------------------
#
# 这一节测的是**入口**：模块形态（``-m backend.verification_worker``）、
# 参数形态（那三个参数）、退出码、以及「事实落在哪」。
#
# 为什么必须起真进程
# ------------------
# 入口的契约有一半是「这个进程**加载了什么**、**动了什么**」。这两件事
# 在父进程里测不出来：父进程早就把整个后端装进 ``sys.modules`` 了，而且
# 库和状态已经在父进程手里，「它没动库」就成了一句自述。真进程里才是
# 真话。


def _run_entry_point(env: Dict[str, str], args: Optional[List[str]] = None):
    """跑一次入口：``python -m backend.verification_worker``，从仓库根。"""
    return subprocess.run(
        [PYTHON, "-m", "backend.verification_worker"] + list(args or []),
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=EXIT_BUDGET_SECONDS,
    )


def _entry_point_env(
    plans_dir: Path,
    runner_dir: Path,
    state_db: Path,
    **overrides: object,
) -> Dict[str, str]:
    """入口子进程的环境：**清空** worker 的整个命名空间，只留 plans 根。

    清空是故意的：这一节要证明「那三个参数**自己**就够了」，所以环境
    不得替它们把话说了。``PDT_PLANS_DIR`` 留着 —— 它是 plans 根，不是
    这一轮的形状。

    这里是**删掉**而不是「置空」：留着 ``PDT_VERIFICATION_FACT_SEQ_START``
    这种空壳也还是「环境替这一轮把话说了」—— 空串在 worker 里读出来
    是 0，可它证明不了「这条事实的编号从 1 起」是自己定的。

    Args:
        plans_dir: plans 根目录。
        runner_dir: runner 脚本目录。
        state_db: 状态库路径（指向一个不存在的文件）。
        **overrides: 逐个覆盖/追加的环境变量。

    Returns:
        入口子进程的环境。
    """
    env = _without_inherited_worker_env(dict(os.environ))
    env["PYTHONPATH"] = os.pathsep.join([str(runner_dir), str(BACKEND_DIR)])
    env["PDT_STATE_DB_PATH"] = str(state_db)
    env["PDT_PLANS_DIR"] = str(plans_dir)
    for key, value in overrides.items():
        env[key] = "" if value is None else str(value)
    return env


#: 父进程里可能残留的 worker 变量（每一项都会改掉这一轮的行为）。
_INHERITED_WORKER_ENV = {
    "PDT_VERIFICATION_FACT_SEQ_START": "258",
    "PDT_VERIFICATION_ROUND": "7",
    "PDT_VERIFICATION_TOKEN": "inherited-token",
    "PDT_VERIFICATION_MAX_ROUNDS": "99",
    "PDT_VERIFICATION_AUTO_FIX": "0",
    "PDT_VERIFICATION_FORCE": "1",
}


def test_the_worker_environment_drops_every_inherited_verification_variable(
    monkeypatch,
    tmp_path: Path,
) -> None:
    """负控：环境里继承来的 worker 变量，一个都不许进到子进程。

    「事实的编号从 1 起」这条契约**不能**依赖「lane 里恰好没人碰过
    环境」：父进程里残留一个 ``PDT_VERIFICATION_FACT_SEQ_START``，事实
    就从 258 起编号 —— 而那条用例单跑时永远是 1，绿得毫无意义。

    所以这里做两件事：

    1. 清空的动作**按命名空间**做：``PDT_VERIFICATION_`` 开头的变量全部
       去掉，再加上 worker 模块里登记的每一个 ``ENV_*``（抄名单追不上
       新增的那一项）。
    2. 清空之后**一个都不许残留** —— 不是「残留的都恰好无害」，是零。

    Args:
        monkeypatch: 用来往父进程的环境里塞进继承来的变量。
        tmp_path: 本次测试的临时目录。

    Returns:
        无。
    """
    for key, value in _INHERITED_WORKER_ENV.items():
        monkeypatch.setenv(key, value)

    plans_dir = tmp_path / "plans"
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    # 1. 入口的环境：一个 PDT_VERIFICATION_* 变量都不许有。
    entry_env = _entry_point_env(plans_dir, runner_dir, state_db)
    leaked = {
        key: value
        for key, value in entry_env.items()
        if key.startswith("PDT_VERIFICATION_")
    }
    assert leaked == {}, (
        "the entry point's environment still carries inherited worker "
        "variables: %r" % (sorted(leaked.items()),)
    )

    # 2. runner 的环境：继承来的值一个都不许活下来（被这一节自己写的
    #    值替掉是可以的 —— 那是「这一轮自己说的话」）。
    runner_env = _environment(plans_dir, runner_dir, state_db)
    for key, value in _INHERITED_WORKER_ENV.items():
        assert runner_env.get(key) != value, (
            "the inherited %s=%r survived into the worker's environment"
            % (key, value)
        )


def test_cli_emits_facts_and_exits_zero(tmp_path: Path) -> None:
    """那三个参数就够了：跑一轮，事实落在 ``<plans>/p1/``，退出码 0。

    这就是入口被命名的那条命令：

    ``python -m backend.verification_worker --plan-id p1 --epoch 2 --token tok``

    plan 的目录没有出现在参数里 —— 它**从 plan id 推出来**：事实属于哪个
    plan，就落在哪个 plan 的目录里（``<plans>/p1/executor_facts.jsonl``）。
    """
    plans_dir = tmp_path / "plans"
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _entry_point_env(
        plans_dir,
        runner_dir,
        state_db,
        **{verification_worker.ENV_RUNNER: _passing_runner(runner_dir)},
    )

    result = _run_entry_point(
        env, ["--plan-id", "p1", "--epoch", "2", "--token", "tok"],
    )

    assert result.returncode == verification_worker.EXIT_ROUND_FINISHED, (
        "the entry point exited with %d instead of %d; stderr:\n%s"
        % (
            result.returncode,
            verification_worker.EXIT_ROUND_FINISHED,
            result.stderr,
        )
    )

    facts = plans_dir / "p1" / "executor_facts.jsonl"
    assert facts.is_file(), (
        "the round left no fact file behind at %s; the plan's facts belong "
        "in the plan's own directory." % (facts,)
    )
    rows = [
        json.loads(line)
        for line in facts.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert rows, "the round left an empty fact file behind"
    assert {row["epoch"] for row in rows} == {2}, (
        "the facts carry the generation the command line named: %r"
        % (sorted({row["epoch"] for row in rows}),)
    )
    assert [row["seq"] for row in rows] == list(range(1, len(rows) + 1)), (
        "the facts are numbered 1..n without a gap: %r"
        % ([row["seq"] for row in rows],)
    )

    # 子进程只写事实文件：状态库一个字节都不动。
    assert _state_db_traces(state_db) == [], (
        "the entry point touched the state database: %s. The child speaks "
        "facts; the parent applies them."
        % (", ".join(_state_db_traces(state_db)),)
    )


def test_missing_args_exits_two(tmp_path: Path) -> None:
    """缺 plan id 或缺 epoch，退出码 2，而且**什么都没开始**。

    「没跑」和「跑了但失败了」不是一回事：没配置好是 2，这一轮抛了是 1。
    分不开，父进程就只能靠猜。
    """
    plans_dir = tmp_path / "plans"
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _entry_point_env(
        plans_dir,
        runner_dir,
        state_db,
        **{verification_worker.ENV_RUNNER: _passing_runner(runner_dir)},
    )

    result = _run_entry_point(env)

    assert result.returncode == verification_worker.EXIT_CONFIG_ERROR, (
        "the entry point exited with %d instead of %d; stderr:\n%s"
        % (
            result.returncode,
            verification_worker.EXIT_CONFIG_ERROR,
            result.stderr,
        )
    )
    # 没跑过，就不能有事实，也不能有 plan 的目录。
    assert not plans_dir.exists() or list(plans_dir.iterdir()) == [], (
        "the entry point created %s even though it was never configured"
        % (sorted(str(path) for path in plans_dir.iterdir()),)
    )


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["--epoch", "2", "--token", "tok"], id="no-plan-id"),
        pytest.param(["--plan-id", "p1", "--token", "tok"], id="no-epoch"),
    ],
)
def test_a_half_stated_generation_exits_two(
    tmp_path: Path,
    argv: List[str],
) -> None:
    """只说一半身份（没有 plan id，或没有 epoch）也是 2。

    事实是**一代**的事：没有 plan，它无处可归；没有 epoch，它分不出是
    哪一代。少一样就不是「这一轮」，是「说不清这是哪一轮」。
    """
    plans_dir = tmp_path / "plans"
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    env = _entry_point_env(
        plans_dir,
        runner_dir,
        state_db,
        **{verification_worker.ENV_RUNNER: _passing_runner(runner_dir)},
    )

    result = _run_entry_point(env, argv)

    assert result.returncode == verification_worker.EXIT_CONFIG_ERROR, (
        "the entry point exited with %d instead of %d for %r; stderr:\n%s"
        % (
            result.returncode,
            verification_worker.EXIT_CONFIG_ERROR,
            argv,
            result.stderr,
        )
    )
    assert not plans_dir.exists() or list(plans_dir.iterdir()) == []


def test_worker_reuses_orchestrator() -> None:
    """worker 复用已经存在的那套状态机，不另造一个。

    这条是**静态**的，所以看的是源码，不是运行结果：worker 的源码里必须
    有一句把 ``VerificationOrchestrator`` 引进来的 import，而且引的是
    ``verification.orchestrator`` —— 仓库里已经有的那一个。

    为什么 import 可以是**延迟**的
    ----------------------------
    worker 的外壳刻意不 import 状态库（见
    ``backend/tests/static_gates/test_module_dependency_direction.py``）：
    孩子身上没有写库的门，事实通道才是它唯一的路。引擎是在
    :func:`engine_runner` 里才绑上的，所以这一句 import 是**延迟边**。
    静态门禁把这道缝写死在白名单里 —— 新增一条延迟边必须是决定，不是
    顺手。
    """
    source = (BACKEND_DIR / "verification_worker.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)

    bound = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound.append((node.module, alias.asname or alias.name))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                bound.append((None, alias.asname or alias.name))

    orchestrator = [
        entry for entry in bound if entry[1] == "VerificationOrchestrator"
    ]
    assert orchestrator, (
        "the worker never imports VerificationOrchestrator, so it does not "
        "reuse the state machine that already exists — it must drive the "
        "orchestrator, not grow a second one. The worker's imports are: %r"
        % (sorted(name for _, name in bound),)
    )
    assert orchestrator[0][0] == "verification.orchestrator", (
        "the worker imports VerificationOrchestrator from %r, but the "
        "orchestrator that already exists is verification.orchestrator."
        % (orchestrator[0][0],)
    )

    # 另造一套状态机 —— worker 自己不许有。
    classes = [
        node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)
    ]
    assert not [name for name in classes if "Orchestrator" in name], (
        "the worker defines its own orchestrator (%r), so the round would "
        "run on a second state machine."
        % ([name for name in classes if "Orchestrator" in name],)
    )

    # 子进程不开状态库：worker 自己不 import sqlite3。
    assert "sqlite3" not in {name for _, name in bound}, (
        "the worker imports sqlite3 itself, so the child could open the "
        "state database instead of speaking facts."
    )


# ---------------------------------------------------------------------------
# 同一扇门，进进程也进得去
# ---------------------------------------------------------------------------
#
# 入口有两种用法，走的是**同一套**状态机、**同一个**事实文件：
#
# * ``main(argv)`` —— 命令行那一扇门；
# * ``run(plan_id, epoch, token)`` —— 进程内那一扇门，**不 fork**。
#
# 「不 fork」不是一句承诺，是一个可以量的事实：跑这一轮的那个进程的 pid，
# 必须就是调用 :func:`run` 的这个进程的 pid。


def _pid_runner(directory: Path, name: str) -> str:
    """一个把自己的 pid 写进事实里的替身 —— 用来证明「没有 fork」。

    ``name`` 是这个替身的模块名：每个用例给自己的名字，因为进程内的
    import 会被 ``sys.modules`` 缓存 —— 两个用例共用一个名字，第二个
    拿到的就是第一个的模块对象。
    """
    return _write_runner(
        directory,
        name,
        [
            "import os",
            "",
            "def run(context):",
            "    context.emit(",
            "        'verification_round_report',",
            "        plan_id=context.config.plan_id,",
            "        pid=os.getpid(),",
            "    )",
            "    return {",
            "        'status': 'passed',",
            "        'stop_reason': None,",
            "        'repair_tasks': [],",
            "    }",
        ],
    )


def _in_process_env(
    monkeypatch: pytest.MonkeyPatch,
    plans_dir: Path,
    runner_dir: Path,
    state_db: Path,
    runner_name: str,
) -> None:
    """把这一轮的环境摆好（进程内，不 spawn）。"""
    monkeypatch.setenv("PDT_PLANS_DIR", str(plans_dir))
    monkeypatch.setenv("PDT_STATE_DB_PATH", str(state_db))
    monkeypatch.setenv(verification_worker.ENV_PLAN_DIR, "")
    monkeypatch.setenv(
        verification_worker.ENV_RUNNER, _pid_runner(runner_dir, runner_name),
    )
    monkeypatch.syspath_prepend(str(runner_dir))


def _fact_rows(path: Path) -> List[Dict]:
    """事实文件里的行，按写入顺序。"""
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_run_is_callable_in_process_without_forking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run(plan_id, epoch, token)`` 在**本进程**里跑这一轮。

    跑这一轮的 pid 必须就是调用者的 pid —— 差一个数，就说明中间 fork 过，
    也就说明「同一状态机」这句话是假的。
    """
    plans_dir = tmp_path / "plans"
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    _in_process_env(
        monkeypatch, plans_dir, runner_dir, state_db, "pdt_cli_pid_run",
    )

    exit_code = verification_worker.run("p1", 2, "tok")

    assert exit_code == verification_worker.EXIT_ROUND_FINISHED, (
        "run() returned %d instead of %d" % (
            exit_code, verification_worker.EXIT_ROUND_FINISHED,
        )
    )
    rows = _fact_rows(plans_dir / "p1" / "executor_facts.jsonl")
    assert rows, "run() left no fact behind"
    pids = {row["pid"] for row in rows if "pid" in row}
    assert pids == {os.getpid()}, (
        "the round ran in a different process (%r instead of %d), so run() "
        "forked instead of running the round in process."
        % (sorted(pids), os.getpid())
    )
    assert {row["epoch"] for row in rows} == {2}
    assert {row["plan_id"] for row in rows} == {"p1"}


def test_main_returns_the_exit_code_in_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``main(argv)`` 收一个参数表，返回一个退出码。

    和 :func:`run` 一样，这是**同一扇门**的另一个用法 —— 同一套状态机，
    同一个事实文件。
    """
    plans_dir = tmp_path / "plans"
    runner_dir = tmp_path / "runners"
    state_db = tmp_path / "state.db"

    _in_process_env(
        monkeypatch, plans_dir, runner_dir, state_db, "pdt_cli_pid_main",
    )

    exit_code = verification_worker.main(
        ["--plan-id", "p1", "--epoch", "2", "--token", "tok"],
    )

    assert exit_code == verification_worker.EXIT_ROUND_FINISHED, (
        "main() returned %d instead of %d" % (
            exit_code, verification_worker.EXIT_ROUND_FINISHED,
        )
    )
    rows = _fact_rows(plans_dir / "p1" / "executor_facts.jsonl")
    assert rows, "main() left no fact behind"
    assert {row["epoch"] for row in rows} == {2}
    assert {row["plan_id"] for row in rows} == {"p1"}
