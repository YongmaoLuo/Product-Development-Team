"""TDD spec — verification_round_scope 的轮次作用域判定纯函数。

背景
----
verdict 是一次复核的**结论**，它对"被复核的那份代码"负责，不对"某一次运行"
负责。执行器按 ``vp_id`` 查历史 verdict 时没有轮次作用域，于是上一轮 PASSED
的验证点在这一轮被当成"已经跑过"直接跳过（实测 27 个 VP 只跑了 7 个）。

复用不是不能做，但**必须说得出凭什么**。本文件钉住那套"凭什么"：三条判据
（上一轮 PASSED / 有范围 / 变更集与范围不相交）、范围前缀的归一化口径、目录
条目的缩小（``narrow_covers_paths``）、以及变更集的解析与合并。

全部是纯函数：不读环境变量、不发网络请求、不调模型、不读文件。

2027-01-02：**没有"共享面"了**。原来还有第四条判据（变更集碰到共享面就全量
重跑）与第三条并列 —— 两条判据各答一次"要不要重跑"，答案可能不一致；"共享
面"那一层与范围口径分叉。现在只剩范围这一份口径：改到的文件落在谁的范围内，
谁的结论就失效。

TDD contract — 主线 + 若干补充
------------------------------
1. ``test_may_reuse_requires_all_three`` — 三条判据全真才复用；任一条为假
   都必须重跑。
2. ``test_empty_covers_always_rerun`` — 没有 ``covers_paths`` 的 VP 每轮重跑。
3. ``test_a_change_outside_the_scope_still_reuses`` — 以前"共享面"命中就全量
   重跑；现在只按范围判：改到范围外 → 复用；改到范围里 → 重跑。
4. ``test_prefix_normalisation_and_dedup`` — 前缀归一化（尾斜杠、反斜杠）
   之后去重且保序。
5. ``test_file_entry_matches_only_that_exact_file`` — 范围条目是**具体文件**：
   精确命中那一个文件，不命中 ``.bak`` 或同名无后缀的路径。
6. ``test_effective_covers_paths_no_longer_absorbs_files_under_a_directory`` —
   「目录吸收文件条目」规则已拆；目录条目**重新合法**（2027-01-02）。
7. ``test_a_directory_entry_is_a_valid_scope`` — 目录条目是合法范围：变更落在
   目录里 → 不复用；落在目录外 → 复用。
8. ``test_narrow_covers_paths_*`` — 目录条目按验证点**点名**的文件缩小。
"""

from __future__ import annotations

import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[3]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from verification_round_scope import (  # noqa: E402
    covers_missing_reason,
    covers_paths_for_files,
    effective_covers_paths,
    may_reuse,
    merge_change_sets,
    narrow_covers_paths,
    normalise_prefix,
    parse_porcelain,
)


# ---------------------------------------------------------------------------
# 1. 三条复用判据
# ---------------------------------------------------------------------------


def test_may_reuse_requires_all_three():
    """三条件全真 → True；任一条件为假 → False。"""
    # 全真：上轮 PASSED、有范围、变更集与范围不相交。
    assert may_reuse("PASSED", ("backend/verification/",), ("backend/server.py",)) is True

    # 判据 1：上轮不是 PASSED。
    assert may_reuse("FAILED", ("backend/verification/",), ("backend/server.py",)) is False
    # 判据 2：没有范围。
    assert may_reuse("PASSED", (), ("backend/server.py",)) is False
    # 判据 3：变更集落在范围里。
    assert (
        may_reuse("PASSED", ("backend/verification/",), ("backend/verification/orchestrator.py",))
        is False
    )


def test_empty_covers_always_rerun():
    """``covers_paths`` 为空 → 恒 False（哪怕其它两条全真）。"""
    for covers in ((), [], None):
        assert may_reuse("PASSED", covers, ()) is False


def test_a_change_outside_the_scope_still_reuses():
    """2027-01-02：没有"共享面"了 —— 只按范围判。

    以前改到 ``backend/prompts.py``（共享面）会全量重跑；现在改到范围外就
    复用，改到范围里仍然重跑。
    """
    scope = ("backend/verification/",)

    # 范围之外 → 复用（以前这里因为"共享面"被拒）。
    assert may_reuse("PASSED", scope, ("backend/prompts.py",)) is True
    # 范围之内 → 重跑。
    assert (
        may_reuse("PASSED", scope, ("backend/verification/orchestrator.py",)) is False
    )


def test_prefix_normalisation_and_dedup():
    """前缀归一化：尾斜杠去掉、反斜杠转正斜杠，然后去重且保序。"""
    # 单个前缀
    assert normalise_prefix("backend/verification/") == "backend/verification"
    assert normalise_prefix("backend\\verification\\") == "backend/verification"

    # 一组前缀：混合写法归一化之后折叠成一个
    assert normalise_prefix(
        ["backend/verification/", "backend\\verification", "backend/verification"]
    ) == ("backend/verification",)

    # 去重保序：先出现的排前面
    assert normalise_prefix(["b/", "a/", "b"]) == ("b", "a")

    # 文件清单派生的范围同样归一化去重（2026-12-28：返回文件本身）
    assert covers_paths_for_files(
        [
            "backend/verification/a.py",
            "backend\\verification\\b.py",
            "backend/verification/c.py",
        ]
    ) == (
        "backend/verification/a.py",
        "backend/verification/b.py",
        "backend/verification/c.py",
    )


# ---------------------------------------------------------------------------
# 2. 补充用例（同一份文件）
# ---------------------------------------------------------------------------


def test_non_passed_previous_status_never_reuses():
    """上一轮不是 PASSED（SKIPPED 也不参与跨轮复用）→ 恒 False。"""
    for status in ("FAILED", "SKIPPED", "BLOCKED", "DEFERRED", "", None):
        assert may_reuse(status, ("backend/verification/",), ()) is False


def test_empty_change_set_reuses():
    """本轮没有变更 + 其余两条成立 → True。"""
    assert may_reuse("PASSED", ("backend/verification/",), ()) is True


def test_sibling_directory_is_not_covered():
    """``backend/verification_extra/`` 不在 ``backend/verification`` 范围内。"""
    assert (
        may_reuse("PASSED", ("backend/verification",), ("backend/verification_extra/x.py",))
        is True
    )


def test_covers_paths_for_files_derives_the_files_themselves():
    """范围由文件清单直接派生 —— 返回文件本身（2026-12-28 起不再取父目录）。"""
    assert covers_paths_for_files(
        ["backend/verification/orchestrator.py", "backend/tests/unit/x.py"]
    ) == ("backend/verification/orchestrator.py", "backend/tests/unit/x.py")

    # 同一目录下的多个文件各是一条（不再折叠成目录）
    assert covers_paths_for_files(["backend/verification/a.py", "backend/verification/b.py"]) == (
        "backend/verification/a.py",
        "backend/verification/b.py",
    )

    # 仓库根目录下的文件也是一条范围（旧口径会把它丢掉 —— 根文件没有父目录）
    assert covers_paths_for_files(["README.md"]) == ("README.md",)

    # 绝对路径 / 越界路径不是范围
    assert covers_paths_for_files(["/etc/passwd", "../outside.py"]) == ()

    # 哨兵不是文件路径
    assert covers_paths_for_files(["__NO_FILE_CHANGES__"]) == ()
    assert covers_paths_for_files(["__UNKNOWN_MODIFICATIONS__"]) == ()


def test_parse_porcelain_reads_status_output():
    """``git status --porcelain`` 的输出能解析出文件路径。"""
    text = (
        " M backend/server.py\n"
        "?? backend/new.py\n"
        "A  backend/added.py\n"
        "R  backend/old.py -> backend/renamed.py\n"
    )
    assert parse_porcelain(text) == (
        "backend/server.py",
        "backend/new.py",
        "backend/added.py",
        "backend/old.py",
        "backend/renamed.py",
    )

    # 空输入不抛
    assert parse_porcelain("") == ()


def test_merge_change_sets_dedups_preserving_order():
    """多组变更集合并 → 去重且保序。"""
    assert merge_change_sets(("a.py", "b.py"), ("b.py", "c.py")) == ("a.py", "b.py", "c.py")
    assert merge_change_sets((), ("b.py",)) == ("b.py",)
    assert merge_change_sets() == ()


# ---------------------------------------------------------------------------
# 3. 文件级范围条目：精确命中
# ---------------------------------------------------------------------------


def test_file_entry_matches_only_that_exact_file():
    """文件条目**精确命中**那一个文件；同名不同后缀 / 同名无后缀都不命中。

    ``backend/prompts.py`` 是文件条目 —— 它覆盖 ``backend/prompts.py``，
    但不覆盖 ``backend/prompts.py.bak``（备份文件是另一个文件），也不覆盖
    ``backend/prompts``（那是另一个路径）。
    """
    scope = ("backend/verification/scoped.py",)

    # 精确命中 → 变更集落在范围里 → 不复用。
    assert may_reuse("PASSED", scope, ("backend/verification/scoped.py",)) is False
    # 备份文件是另一个文件 → 不相交 → 可复用。
    assert may_reuse("PASSED", scope, ("backend/verification/scoped.py.bak",)) is True
    # 同名但没有那个后缀 → 另一个路径 → 可复用。
    assert may_reuse("PASSED", scope, ("backend/verification/scoped",)) is True
    # 同目录的另一个文件 → 可复用。
    assert may_reuse("PASSED", scope, ("backend/verification/other.py",)) is True


def test_may_reuse_with_file_entries_follows_the_three_criteria():
    """文件条目上，三条判据照样逐条成立。"""
    scope = ("backend/verification/scoped.py",)

    # 判据 1：上轮不是 PASSED。
    assert may_reuse("FAILED", scope, ()) is False
    # 判据 2：没有范围。
    assert may_reuse("PASSED", (), ("backend/verification/scoped.py",)) is False
    # 判据 3：变更集落在范围里。
    assert may_reuse("PASSED", scope, ("backend/verification/scoped.py",)) is False
    # 三条全真 → 复用。
    assert may_reuse("PASSED", scope, ("backend/other.py",)) is True


def test_effective_covers_paths_no_longer_absorbs_files_under_a_directory():
    """范围条目按原样保序留下 —— 「目录吸收文件条目」的规则已拆。

    以前（#372）目录条目会吸收落在它里面的文件条目。2027-01-02 起目录条目
    **重新合法**，但它与文件条目**互不吸收**：并集里的每一条各管各的。
    """
    assert effective_covers_paths(["backend/prompts.py", "backend/"]) == (
        "backend/prompts.py",
        "backend/",
    )
    assert effective_covers_paths(["backend/prompts.py", "backend/verification_agent.py"]) == (
        "backend/prompts.py",
        "backend/verification_agent.py",
    )


def test_effective_covers_paths_dedupes_and_keeps_order():
    """去重保序：同一条范围的两种写法折叠成一条，其余保留原来的先后。"""
    assert effective_covers_paths(["backend/", "backend", "backend/a.py"]) == (
        "backend/",
        "backend/a.py",
    )
    # 顺序保持：先出现的排前面。
    assert effective_covers_paths(["a/b.py", "c/d.py"]) == ("a/b.py", "c/d.py")
    # 形状认不出来 → 空范围（fail closed），不抛异常。
    assert effective_covers_paths({"backend": "verification"}) == ()
    assert effective_covers_paths(None) == ()
    assert effective_covers_paths([]) == ()


# ---------------------------------------------------------------------------
# 4. 目录条目：合法范围（2027-01-02）
# ---------------------------------------------------------------------------


def test_a_directory_entry_is_a_valid_scope(tmp_path):
    """目录条目**是**范围：变更落在目录里 → 不复用；落在目录外 → 复用。"""
    repo = tmp_path / "repo"
    (repo / "backend").mkdir(parents=True)
    (repo / "backend" / "a.py").write_text("a = 1\n", encoding="utf-8")

    # 目录条目 + 变更落在目录里 → 相交 → 不复用。
    assert (
        may_reuse(
            "PASSED", ("backend",), ("backend/a.py",),
            project_root=repo,
        )
        is False
    )
    # 目录条目 + 变更落在目录外 → 不相交 → 复用。
    assert (
        may_reuse(
            "PASSED", ("backend",), ("other/b.py",),
            project_root=repo,
        )
        is True
    )
    # 范围齐全 → 没有"缺范围"的理由（``covers_missing:not_a_file`` 不再产生）。
    assert covers_missing_reason(
        "PASSED", ("backend",), (), project_root=repo,
    ) is None


# ---------------------------------------------------------------------------
# 5. 缩小范围：narrow_covers_paths
# ---------------------------------------------------------------------------


def _repo(tmp_path):
    """一棵小树：``backend/routes/foo.py`` 与 ``backend/routes/bar.py``。"""
    repo = tmp_path / "repo"
    (repo / "backend" / "routes").mkdir(parents=True)
    (repo / "backend" / "other.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "backend" / "routes" / "foo.py").write_text("f = 1\n", encoding="utf-8")
    (repo / "backend" / "routes" / "bar.py").write_text("b = 1\n", encoding="utf-8")
    return repo


def test_narrow_covers_paths_replaces_a_directory_with_the_files_it_names(tmp_path):
    """文本点名了目录下的哪些文件 → 用那些文件替换目录条目。"""
    repo = _repo(tmp_path)
    narrowed = narrow_covers_paths(
        ["backend/routes"],
        "这条验证点检查 backend/routes/foo.py 的路由注册。",
        project_root=repo,
    )
    assert narrowed == ("backend/routes/foo.py",)


def test_narrow_covers_paths_keeps_a_directory_it_cannot_narrow(tmp_path):
    """文本没点名具体文件 → 它确实覆盖整个目录 → 目录条目原样保留。"""
    repo = _repo(tmp_path)
    narrowed = narrow_covers_paths(
        ["backend/routes"],
        "这条验证点检查整个路由层的行为。",
        project_root=repo,
    )
    assert narrowed == ("backend/routes",)


def test_narrow_covers_paths_does_not_mix_in_files_outside_the_directory(tmp_path):
    """点名了目录**外面**的文件 → 不混入这条目录的范围。"""
    repo = _repo(tmp_path)
    narrowed = narrow_covers_paths(
        ["backend/routes"],
        "它读 backend/other.py 与 backend/routes/foo.py。",
        project_root=repo,
    )
    assert narrowed == ("backend/routes/foo.py",)


def test_narrow_covers_paths_ignores_paths_that_are_not_in_the_tree(tmp_path):
    """树里不存在的路径不采（点不到 = 点不出 = 目录保留）。"""
    repo = _repo(tmp_path)
    narrowed = narrow_covers_paths(
        ["backend/routes"],
        "它读 backend/routes/does_not_exist.py。",
        project_root=repo,
    )
    assert narrowed == ("backend/routes",)


def test_narrow_covers_paths_keeps_non_directory_entries(tmp_path):
    """非目录条目原样保留。"""
    repo = _repo(tmp_path)
    narrowed = narrow_covers_paths(
        ["backend/other.py", "backend/routes"],
        "它读 backend/routes/foo.py。",
        project_root=repo,
    )
    assert narrowed == ("backend/other.py", "backend/routes/foo.py")


def test_narrow_covers_paths_without_a_project_root_changes_nothing(tmp_path):
    """没有项目根 → 答不出"这条是目录吗" → 条目原样保留。"""
    narrowed = narrow_covers_paths(
        ["backend/routes"],
        "它读 backend/routes/foo.py。",
    )
    assert narrowed == ("backend/routes",)
