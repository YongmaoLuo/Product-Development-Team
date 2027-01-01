"""python 解释器的 ``-c`` 载荷是**代码**，不是仓库路径。

为什么要有这条规则
------------------
PDT 自己项目的一条 e2e 验证点（``e2e_kind: "command"``）把入口写成：

    python3 -c "exec('import subprocess, sys\\ncmd = [\\"/opt/homebrew/bin/blender\\",
    \\"--python\\", \\"qa/shell_check.py\\"]')"

``-c`` 后面那一整段是**代码**。旧读法只按 token 判"像不像路径"（有 ``/``
就算），于是把这段代码当成一条"仓库相对路径"，在 ``project_dir`` 下找，
找不到，报一条**假的**「引用的路径不存在」—— 而这条验证点于是在
schema 阶段就被判 FAILED，**命令一行都没跑**。

对照：shell 的 ``bash -c '…'`` 载荷是**命令串**，要再切一次才能读出里面的
路径；python 的 ``-c`` 载荷是代码，**没有**要读的仓库路径，所以整段跳过。
载荷**之后**的参数（``python3 -c "…" -- rounds/round36``）照旧要读。

本模块钉住：

1. 载荷不被当成路径（核心用例，含 ``validate_vp`` 走 e2e 分支）；
2. 载荷里**不存在**的路径也不报（代码不是路径）；
3. 载荷之后的真实参数仍然被读到；
4. **负控** —— 存在性检查没有被放宽：脚本参数、shell 载荷里的路径、
   以及**解释器自己**的路径仍然要报；
5. 回归 —— ``python3 -m pytest …`` 的 ``-m`` 仍然属于解释器，不是载荷。
"""

from __future__ import annotations

import sys
from pathlib import Path


_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

import verification_ci_runner as ci_runner  # noqa: E402
from verification_ci_runner import (  # noqa: E402
    _missing_referenced_paths,
    _referenced_paths,
    _split_command_text,
    looks_narrowed,
    validate_vp,
)


try:
    from verification_ci_runner import _python_command_payload  # noqa: E402
except ImportError:  # pragma: no cover
    # The helper is part of this change.  The import is guarded so that
    # the file still **collects** against a tree without it — the negative
    # control then shows the behavioural failures instead of one
    # collection error that says nothing about which contract broke.
    _python_command_payload = None


def _payload_index(tokens, index=0):
    """Index of the code payload a python invocation carries."""
    assert _python_command_payload is not None, (
        "verification_ci_runner must expose _python_command_payload()"
    )
    return _python_command_payload(tokens, index)


#: 一条真实的 e2e 入口 —— ``-c`` 后面是一段**代码**。
BLENDER_ENTRY = (
    'python3 -c "exec(\'import subprocess, sys\\ncmd = '
    '[\\"/opt/homebrew/bin/blender\\", \\"--python\\", \\"qa/shell_check.py\\"]\')"'
)

#: 载荷里点名到一个**仓库里不存在**的路径 —— 代码里的字符串不是仓库的路径。
MISSING_IN_PAYLOAD_ENTRY = (
    'python3 -c "exec(\'import subprocess, sys\\ncmd = '
    '[\\"/opt/homebrew/bin/blender\\", \\"--python\\", \\"nosuch/missing.py\\"]\')"'
)


def _e2e_vp(entry):
    """一条 ``e2e_kind: "command"`` 的验证点（框架直接执行，按退出码判定）。"""
    return {
        "id": "VP-011",
        "verification_method": "e2e",
        "e2e_kind": "command",
        "entry_command": entry,
        "cost": "none",
    }


class TestPythonCPayloadIsCode:
    """载荷是代码：整段跳过，不当路径查。"""

    def test_the_code_payload_is_not_read_as_a_path(self):
        paths = _referenced_paths(BLENDER_ENTRY)

        assert paths == [], paths
        # 具体说：载荷那一整个 token 不在里面。
        payload = _split_command_text(BLENDER_ENTRY)[2]
        assert payload not in paths, paths

    def test_the_e2e_command_vp_with_a_code_payload_has_no_issue(self, tmp_path):
        # 核心用例：这条验证点以前在 schema 阶段就被判死（命令没跑）。
        assert validate_vp(_e2e_vp(BLENDER_ENTRY), project_dir=tmp_path) == []

    def test_a_path_inside_the_payload_is_not_an_issue(self, tmp_path):
        # 载荷里点名到一个仓库里**不存在**的路径 —— 代码不是路径，
        # 所以它不该被拿去做存在性检查。
        issues = validate_vp(
            _e2e_vp(MISSING_IN_PAYLOAD_ENTRY), project_dir=tmp_path,
        )

        assert issues == [], [i.detail for i in issues]

    def test_the_arguments_after_the_payload_are_still_read(self):
        paths = _referenced_paths('python3 -c "print(1)" -- rounds/round36')

        assert "rounds/round36" in paths, paths

    def test_a_python_payload_in_a_chain_is_skipped(self):
        paths = _referenced_paths(
            'bash scripts/run.sh && python3 -c "exec(open(\'qa/shell_check.py\').read())"',
        )

        assert paths == ["scripts/run.sh"], paths

    def test_a_flag_with_a_value_before_the_payload_is_skipped(self):
        # ``-W ignore`` 自带一个值：那个值不能被当成下一个 flag 读。
        tokens = _split_command_text('python3 -W ignore -c "print(1)"')

        assert _payload_index(tokens, 0) == 4, tokens

    def test_a_bundled_dash_c_flag_is_not_a_payload(self):
        # 合写形式（``-uc``）**不**被当成载荷 —— 只认独立的 ``-c``。
        # 这是本改动明确留下的边界，不是漏掉的。
        tokens = _split_command_text('python3 -uc "print(1)"')

        assert _payload_index(tokens, 0) is None, tokens


class TestExistenceCheckIsNotRelaxed:
    """负控：这次改动不许放宽存在性检查。"""

    def test_a_missing_script_argument_is_still_reported(self, tmp_path):
        issues = validate_vp(
            _e2e_vp("python3 qa/missing_script.py"), project_dir=tmp_path,
        )

        assert len(issues) == 1, [i.detail for i in issues]
        assert "qa/missing_script.py" in issues[0].detail
        assert issues[0].code == "e2e_command_path_missing"

    def test_a_missing_path_inside_a_shell_payload_is_still_reported(self, tmp_path):
        # shell 的 ``-c`` 载荷是**命令串**：它里面的路径照旧要查。
        issues = validate_vp(
            _e2e_vp("bash -c 'bash nosuch_dir/run.sh'"), project_dir=tmp_path,
        )

        assert len(issues) == 1, [i.detail for i in issues]
        assert "nosuch_dir/run.sh" in issues[0].detail

    def test_a_missing_interpreter_path_is_still_reported(self, tmp_path):
        # 解释器自己可以是一条路径（``backend/.venv/bin/python3``）——
        # 跳过载荷时**不能**顺手把解释器也跳了：那条路径也得存在。
        missing = _missing_referenced_paths(
            'backend/.venv/bin/python3 -c "print(1)"', tmp_path,
        )

        assert missing == ["backend/.venv/bin/python3"], missing

    def test_a_missing_path_after_the_payload_is_still_reported(self, tmp_path):
        issues = validate_vp(
            _e2e_vp('python3 -c "print(1)" -- rounds/round36'),
            project_dir=tmp_path,
        )

        assert len(issues) == 1, [i.detail for i in issues]
        assert "rounds/round36" in issues[0].detail


class TestInterpreterDashMIsStillTheInterpreters:
    """回归：``-m`` 是解释器的 flag，不是载荷，也不是 pytest 的收窄。"""

    def test_the_interpreter_dash_m_is_not_a_payload(self):
        tokens = _split_command_text("python3 -m pytest backend/tests")

        assert _payload_index(tokens, 0) is None, tokens
        assert _referenced_paths("python3 -m pytest backend/tests") == [
            "backend/tests",
        ]

    def test_the_interpreter_dash_m_entry_is_not_narrowed(self):
        assert looks_narrowed("python3 -m pytest backend/tests") is None

    def test_an_absolute_interpreter_is_recognised(self):
        tokens = _split_command_text('/opt/venv/bin/python3 -c "print(1)"')

        assert _payload_index(tokens, 0) == 2, tokens
