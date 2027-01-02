"""repo 共享层的契约测试：``docs/development/agent-shared-rules.md`` 那一层。

被测对象
--------
``backend/pdt_requirements.py`` 的**repo 共享层** —— 一份**入库**的仓库级声明，
被当作最低优先级的一层读进来。

契约
----
* repo 共享层排在 ``PDT.md`` **之前**：它是最低优先级，后者在冲突时覆盖前者；
* 文件**存在**时它进入 layers / 渲染块 / ``describe()``；
* 文件**不存在**时一切**逐字节 no-op** —— 与没有这一层时完全一致；
* 8 KB 单文件上限对它一视同仁；
* 它指向的是仓库里那份**入库**文件（跟着仓库走，不是某台机器上的本机配置）。

渲染层与注入层的其余契约在 ``test_pdt_requirements_redlines.py`` /
``test_pdt_requirements_injection.py`` 里，本文件不重复。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

import pdt_requirements
from pdt_requirements import candidate_files, describe, inject, load_layers, render_block


#: 仓库根：``backend/tests/unit/x.py`` → ``parents[3]``。
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def root(tmp_path, monkeypatch):
    """把加载器的部署根目录指到一个空的临时目录。"""
    monkeypatch.setattr(pdt_requirements, "_deployment_root", lambda: tmp_path)
    return tmp_path


def _write_shared_layer(root: Path, text: str = "共享声明正文") -> Path:
    """在部署根下写出 repo 共享层文件，返回它的路径。"""
    path = root / pdt_requirements.REPO_SHARED_RELPATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. 层序：repo 共享层排最前
# ---------------------------------------------------------------------------


def test_candidate_files_puts_the_repo_shared_layer_first(root):
    """候选顺序：repo 共享层 → base → stage → scene。"""
    names = [p.name for p in candidate_files("verification_plan_delta")]

    assert names[0] == Path(pdt_requirements.REPO_SHARED_RELPATH).name
    assert names[1:] == [
        "PDT.md",
        "PDT.verification.md",
        "PDT.verification_plan_delta.md",
    ], "repo 共享层必须排在 PDT.md 之前 —— 它是最低优先级的一层"


def test_candidate_files_puts_the_repo_shared_layer_first_for_unknown_scenes(root):
    """未知 scene 也吃 repo 共享层与 base（安全回落，不报错）。"""
    names = [p.name for p in candidate_files("no_such_scene")]

    assert names == [
        Path(pdt_requirements.REPO_SHARED_RELPATH).name,
        "PDT.md",
    ]


def test_the_repo_shared_layer_is_the_lowest_priority(root):
    """优先级声明写明四层的顺序，repo 共享层在最前（最低优先级）。"""
    _write_shared_layer(root)
    (root / "PDT.md").write_text("base", encoding="utf-8")

    block = render_block("planning")

    assert block is not None
    assert "repo 共享层 → base → stage → scene" in block, (
        "优先级声明必须写明四层的拼接顺序"
    )
    # 块里各层按拼接顺序出现：repo 共享层的**小节**排在部署三层之前。
    assert block.index("--- docs/development/agent-shared-rules.md ---") < block.index(
        "--- PDT.md ---"
    )
    assert block.index("共享声明正文") < block.index("--- PDT.md ---")


# ---------------------------------------------------------------------------
# 2. 存在时进入 layers / 块 / describe
# ---------------------------------------------------------------------------


def test_the_repo_shared_layer_is_loaded_when_present(root):
    """文件存在 → 进入 layers，且排在部署三层之前。"""
    _write_shared_layer(root, "共享声明正文")
    (root / "PDT.md").write_text("base", encoding="utf-8")
    (root / "PDT.verification.md").write_text("stage", encoding="utf-8")

    layers = load_layers("verification")

    assert [p.name for p, _ in layers] == [
        Path(pdt_requirements.REPO_SHARED_RELPATH).name,
        "PDT.md",
        "PDT.verification.md",
    ]
    assert layers[0][1] == "共享声明正文"


def test_the_repo_shared_layer_reaches_the_injected_block(root):
    """声明正文真的进了 system 提示（不是只出现在候选列表里）。"""
    _write_shared_layer(root, "共享声明正文")

    out = inject("SYS", "planning")

    assert out is not None
    assert "共享声明正文" in out
    assert out.startswith("<pdt_user_requirements")


def test_describe_lists_the_repo_shared_layer_first(root):
    """``describe()`` 的 files 按层序列出，repo 共享层在最前。"""
    _write_shared_layer(root)
    (root / "PDT.md").write_text("base", encoding="utf-8")

    info = describe("planning")

    assert info["files"][0] == pdt_requirements.REPO_SHARED_RELPATH
    assert info["files"][1] == "PDT.md"


def test_the_repo_shared_layer_is_rendered_under_its_own_heading(root):
    """块里这一层有自己的小节标题，读者能看出它来自哪份文件。"""
    _write_shared_layer(root)

    block = render_block("planning")

    assert block is not None
    assert f"--- {pdt_requirements.REPO_SHARED_RELPATH} ---" in block


# ---------------------------------------------------------------------------
# 3. 不存在时逐字节 no-op
# ---------------------------------------------------------------------------


def test_a_missing_repo_shared_layer_is_a_byte_identical_noop(root):
    """这一层不在 → 注入逐字节原样返回输入。"""
    assert inject("SYS", "planning") == "SYS"
    assert inject("SYS", "planning").encode("utf-8") == b"SYS"
    assert inject(None, "planning") is None
    assert render_block("planning") is None
    assert describe("planning") == {}


def test_a_missing_repo_shared_layer_does_not_change_the_deployment_layers(root):
    """这一层不在 → 部署三层的层序与内容与从前完全一致。"""
    (root / "PDT.md").write_text("base", encoding="utf-8")
    (root / "PDT.verification.md").write_text("stage", encoding="utf-8")
    (root / "PDT.verification_plan_delta.md").write_text("scene", encoding="utf-8")

    layers = load_layers("verification_plan_delta")

    assert [p.name for p, _ in layers] == [
        "PDT.md",
        "PDT.verification.md",
        "PDT.verification_plan_delta.md",
    ]
    assert [text for _, text in layers] == ["base", "stage", "scene"]


# ---------------------------------------------------------------------------
# 4. 上限与"入库"这两件事
# ---------------------------------------------------------------------------


def test_the_repo_shared_layer_obeys_the_same_size_cap(root, caplog):
    """8 KB 上限对它一视同仁：超限截断 + 记一条 WARNING，不抛异常。"""
    _write_shared_layer(root, "x" * 9000)

    layers = load_layers("planning")

    assert len(layers) == 1
    assert len(layers[0][1].encode("utf-8")) <= pdt_requirements.MAX_FILE_BYTES


def test_the_repo_shared_layer_points_at_the_committed_file():
    """它指的是仓库里那份**入库**文件（跟着仓库走，不是本机配置）。"""
    assert pdt_requirements.REPO_SHARED_RELPATH == (
        "docs/development/agent-shared-rules.md"
    )
    assert (ROOT / pdt_requirements.REPO_SHARED_RELPATH).is_file(), (
        "repo 共享层指向的文件必须入库存在 —— 它是这一层的全部意义"
    )
