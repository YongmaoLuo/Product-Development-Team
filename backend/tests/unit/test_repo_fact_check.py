"""TDD tests for ``backend.repo_fact_check`` (plan R1.3 / R1.4 / R1.5).

The module under test is the *deterministic* half of the
generation-grounding guarantee: the arch / test-design / tasks
generators must not invent repository facts, and this checker proves it
without ever calling a model.

Scenarios pinned by the plan's R1.5 spec:

1. ``test_existing_path_with_line_passes`` — a real ``path:line`` resolves
   to no finding.
2. ``test_missing_path_with_line_is_high`` — a ``path:line`` pointing at a
   file that does not exist is one ``high`` finding.
3. ``test_line_beyond_eof_is_high`` — a line number past EOF is ``high``.
4. ``test_range_end_is_checked`` — ``path:26-59`` parses as a range and
   the *end* of the range is checked against EOF too.
5. ``test_registered_marker_passes`` — a marker registered in the
   ``markers`` section of ``pytest.ini`` passes.
6. ``test_builtin_marker_passes`` — a pytest built-in marker passes.
7. ``test_unregistered_marker_is_high`` — an unregistered marker is
   ``high``.
8. ``test_bare_path_is_not_checked`` — a path without a line number is
   never judged (documents legitimately cite files a plan will create).
9. ``test_missing_pytest_ini_checks_paths_only`` — without ``pytest.ini``
   only path references are checked.
10. ``test_write_report_merges_doc_types`` — writing the ``arch`` report
    and then the ``test`` report keeps both doc types in the artefact.

The remaining cases cover the rest of the published interface:
``fact_check_root``, ``format_findings_for_review``, the URL / absolute
path skips and the atomic replace of the report artefact.

One group deserves its own note: a **dot-prefixed path**
(``.github/workflows/ci.yml``) is a real tracked path in this
repository, and the leading dot belongs to the path.  When the dot was
dropped from the match, the checker resolved ``github/workflows/
ci.yml`` — a file that does not exist — and reported a true reference
as a high-severity finding.

A second group covers **extensionless paths** (``Makefile:12``,
``LICENSE:1``).  Those carry a line number but no file extension, so a
matcher that requires an extension never saw them and R1.3(a) went
unexecuted for that whole class of reference.  A colon-carrying token
cannot be told apart from prose by shape alone (``TODO:12``), so the
checker only judges one when the repository itself provides evidence
for it — the path resolves to a real file, or its first segment is a
real directory.
"""

import json
from pathlib import Path

import pytest

from repo_fact_check import (
    REPO_FACT_REPORT_FILENAME,
    REPO_FACT_VERIFICATION_REQUIREMENT,
    Finding,
    check_doc_facts,
    fact_check_root,
    format_findings_for_review,
    write_repo_fact_report,
)


# The checkout this test file lives in — used by the "real repository"
# acceptance case at the bottom of the file.
REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def fake_repo(tmp_path):
    """A minimal repository: one 100-line source file + a pytest.ini.

    ``backend/server.py`` holds exactly 100 lines, so line 100 is the
    last valid line and line 101 is past EOF.

    ``.github/workflows/ci.yml`` holds exactly 3 lines, so line 3 is
    the last valid line and line 4 is past EOF.  It is a *dot-prefixed*
    path — the shape that used to be mis-parsed (the leading dot was
    dropped from the match, so the checker looked for
    ``github/workflows/ci.yml``, a file that does not exist).
    """
    repo = tmp_path / "repo"
    (repo / "backend").mkdir(parents=True)
    (repo / "backend" / "server.py").write_text(
        "\n".join("line %d" % i for i in range(1, 101)) + "\n",
        encoding="utf-8",
    )
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text(
        "name: ci\non: push\njobs: {}\n",
        encoding="utf-8",
    )
    # ``Makefile`` holds exactly 3 lines and carries no file extension —
    # the shape of reference the extensionless channel has to judge.
    (repo / "Makefile").write_text(
        "build:\n\tpytest\n# end of file\n",
        encoding="utf-8",
    )
    # ``.gitignore`` is a dot-file: the leading dot belongs to the name,
    # it is not a file extension.
    (repo / ".gitignore").write_text("*.pyc\n__pycache__/\n", encoding="utf-8")
    (repo / "pytest.ini").write_text(
        "[pytest]\n"
        "markers =\n"
        "    unit: Pure unit tests.\n"
        "    slow_marker: Slow tests, excluded from the PR gate.\n",
        encoding="utf-8",
    )
    return repo


# ---------------------------------------------------------------------------
# (a) path references carrying a line number
# ---------------------------------------------------------------------------


def test_existing_path_with_line_passes(fake_repo):
    """A real ``path:line`` resolves — no finding."""
    findings = check_doc_facts(
        "见 backend/server.py:42 与 backend/server.py:100",
        fake_repo,
    )
    assert findings == []


def test_missing_path_with_line_is_high(fake_repo):
    """A ``path:line`` naming a missing file is exactly one high finding."""
    findings = check_doc_facts("引用 backend/nonexistent.py:12", fake_repo)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.severity == "high"
    assert finding.kind == "path_reference"
    assert finding.reference == "backend/nonexistent.py:12"
    assert "backend/nonexistent.py" in finding.message


def test_line_beyond_eof_is_high(fake_repo):
    """A line number past EOF is a high finding."""
    findings = check_doc_facts("见 backend/server.py:101", fake_repo)
    assert len(findings) == 1
    assert findings[0].severity == "high"
    assert findings[0].kind == "path_reference"


def test_range_end_is_checked(fake_repo):
    """``path:26-59`` parses as a range; the range end is checked too."""
    assert check_doc_facts("见 backend/server.py:26-59", fake_repo) == []

    findings = check_doc_facts("见 backend/server.py:26-159", fake_repo)
    assert len(findings) == 1
    assert findings[0].severity == "high"
    assert findings[0].kind == "path_reference"


def test_bare_path_is_not_checked(fake_repo):
    """A path without a line number is never judged.

    Architecture / test documents legitimately cite files the plan is
    about to create, so a bare path must not be reported.
    """
    assert check_doc_facts("新建 backend/brand_new_module.py 文件", fake_repo) == []
    assert check_doc_facts("修改 backend/nonexistent.py", fake_repo) == []


def test_urls_and_absolute_paths_are_skipped(fake_repo):
    """URLs and absolute paths are not repository-relative — skipped."""
    assert check_doc_facts(
        "见 https://example.com/backend/server.py:42", fake_repo
    ) == []
    assert check_doc_facts("见 /tmp/backend/server.py:42", fake_repo) == []


def test_relative_prefix_is_resolved_against_the_root(fake_repo):
    """``./backend/server.py:42`` resolves like ``backend/server.py:42``."""
    assert check_doc_facts("见 ./backend/server.py:42", fake_repo) == []


def test_path_escaping_the_repository_is_high(fake_repo):
    """A reference pointing outside the repository cannot resolve."""
    findings = check_doc_facts("见 ../outside.py:12", fake_repo)
    assert len(findings) == 1
    assert findings[0].severity == "high"
    assert findings[0].kind == "path_reference"


def test_prose_abbreviations_are_not_path_references(fake_repo):
    """``e.g.:12`` is prose, not a file reference — no false positive."""
    assert check_doc_facts("例如 e.g.:12 的写法", fake_repo) == []
    assert check_doc_facts("版本 3.11:2 不检查", fake_repo) == []


# ---------------------------------------------------------------------------
# (a′) dot-prefixed paths
#
# A leading dot is part of the path, not decoration: ``.github/workflows/
# ci.yml`` is a real tracked file in this repository and the shape that
# architecture / test-design documents cite with a line number.  When the
# leading dot was dropped from the match, the checker resolved
# ``github/workflows/ci.yml`` — a file that does not exist — and reported
# the citation as a high-severity finding, i.e. it demanded the rewrite
# of a true reference.
# ---------------------------------------------------------------------------


def test_dot_prefixed_existing_path_with_line_passes(fake_repo):
    """A real dot-prefixed ``path:line`` resolves — no finding."""
    assert check_doc_facts("见 .github/workflows/ci.yml:1", fake_repo) == []


def test_dot_prefixed_path_is_resolved_with_its_leading_dot(fake_repo):
    """The leading dot is part of the path.

    A file that exists only *without* the dot does not satisfy a
    reference to the dotted path — so the whole path is what gets
    resolved, not a truncated one.
    """
    (fake_repo / "github").mkdir()
    (fake_repo / "github" / "nope.yml").write_text("x\n", encoding="utf-8")

    findings = check_doc_facts("见 .github/nope.yml:1", fake_repo)
    assert len(findings) == 1
    assert findings[0].severity == "high"
    assert findings[0].kind == "path_reference"
    assert findings[0].reference == ".github/nope.yml:1"


def test_dot_prefixed_missing_path_with_line_is_high(fake_repo):
    """A dot-prefixed path naming a missing file is one high finding.

    The leading dot must not become a blanket skip, and the report must
    carry the *whole* dotted path — never the truncated one.
    """
    findings = check_doc_facts("引用 .github/nope.yml:12", fake_repo)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.severity == "high"
    assert finding.kind == "path_reference"
    assert finding.reference == ".github/nope.yml:12"
    assert ".github/nope.yml" in finding.message


def test_dot_prefixed_line_beyond_eof_is_high(fake_repo):
    """A line number past EOF is a high finding for a dotted path too."""
    findings = check_doc_facts("见 .github/workflows/ci.yml:4", fake_repo)
    assert len(findings) == 1
    assert findings[0].severity == "high"
    assert findings[0].kind == "path_reference"
    assert findings[0].reference == ".github/workflows/ci.yml:4"
    assert ".github/workflows/ci.yml" in findings[0].message


def test_dot_prefixed_range_end_is_checked(fake_repo):
    """``path:1-3`` parses as a range; the range end is checked too."""
    assert check_doc_facts("见 .github/workflows/ci.yml:1-3", fake_repo) == []

    findings = check_doc_facts("见 .github/workflows/ci.yml:1-9", fake_repo)
    assert len(findings) == 1
    assert findings[0].severity == "high"
    assert findings[0].kind == "path_reference"


def test_dot_prefixed_bare_path_is_not_checked(fake_repo):
    """A dotted path without a line number is still never judged."""
    assert check_doc_facts("新建 .github/workflows/new.yml 文件", fake_repo) == []


# ---------------------------------------------------------------------------
# (a″) extensionless path references
#
# ``Makefile:12`` / ``Dockerfile:3`` / ``LICENSE:1`` carry a line number
# but no file extension, so the extension-requiring matcher never saw
# them and R1.3(a) went unexecuted for that whole class of reference.
#
# The checker cannot simply judge every token that carries a colon —
# ``TODO:12`` and ``e.g.:12`` are prose.  The line between the two is
# *repository evidence*: a token is only treated as a path reference when
# the repository itself shows it is one (the path resolves to a real
# file, or its first segment is a real directory).  Without that
# evidence the token is left alone, because a checker that only reports
# what it can prove is the contract.
# ---------------------------------------------------------------------------


def test_extensionless_existing_file_with_line_passes(fake_repo):
    """A real extensionless ``path:line`` resolves — no finding."""
    assert check_doc_facts("见 Makefile:1", fake_repo) == []
    assert check_doc_facts("见 Makefile:3", fake_repo) == []


def test_extensionless_line_beyond_eof_is_high(fake_repo):
    """A line number past EOF is a high finding for an extensionless path."""
    findings = check_doc_facts("见 Makefile:4", fake_repo)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == "path_reference"
    assert finding.severity == "high"
    assert finding.reference == "Makefile:4"
    assert "Makefile" in finding.message


def test_extensionless_range_end_is_checked(fake_repo):
    """``path:1-3`` parses as a range; the range end is checked too."""
    assert check_doc_facts("见 Makefile:1-3", fake_repo) == []

    findings = check_doc_facts("见 Makefile:1-9", fake_repo)
    assert len(findings) == 1
    assert findings[0].severity == "high"
    assert findings[0].kind == "path_reference"


def test_extensionless_missing_file_with_line_is_high(fake_repo):
    """A missing file under a real directory is one high finding.

    The repository proves the citation talks about a file inside a
    directory that exists, so the missing file is a provable error.
    """
    findings = check_doc_facts("引用 backend/Makefile:12", fake_repo)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == "path_reference"
    assert finding.severity == "high"
    assert finding.reference == "backend/Makefile:12"
    assert "backend/Makefile" in finding.message


def test_extensionless_reference_without_repository_evidence_is_ignored(fake_repo):
    """A colon-carrying token the repository knows nothing about is prose.

    ``TODO:12``, ``e.g.:12`` and ``3.11:2`` cannot be told apart from a
    file reference by their shape alone, so they are never judged.
    """
    assert check_doc_facts("见 TODO:12", fake_repo) == []
    assert check_doc_facts("例如 e.g.:12 的写法", fake_repo) == []
    assert check_doc_facts("版本 3.11:2 不检查", fake_repo) == []
    assert check_doc_facts("第 1/2 步:12 不检查", fake_repo) == []


def test_extensionless_bare_path_is_not_checked(fake_repo):
    """An extensionless path without a line number is still never judged."""
    assert check_doc_facts("新建 Makefile 文件", fake_repo) == []
    assert check_doc_facts("修改 backend/Makefile", fake_repo) == []


def test_extensionless_dot_file_is_judged(fake_repo):
    """A dot-file has no extension — the leading dot is part of the name."""
    assert check_doc_facts("见 .gitignore:1", fake_repo) == []

    findings = check_doc_facts("见 .gitignore:9", fake_repo)
    assert len(findings) == 1
    assert findings[0].kind == "path_reference"
    assert findings[0].severity == "high"
    assert findings[0].reference == ".gitignore:9"


def test_extensionless_reference_is_reported_once(fake_repo):
    """The same extensionless citation is reported once, like any other."""
    findings = check_doc_facts("见 Makefile:9 与 Makefile:9", fake_repo)
    assert len(findings) == 1
    assert findings[0].reference == "Makefile:9"


# ---------------------------------------------------------------------------
# (b) pytest markers
# ---------------------------------------------------------------------------


def test_registered_marker_passes(fake_repo):
    """A marker registered in the ``markers`` section passes."""
    assert check_doc_facts("用 pytest.mark.slow_marker 标记", fake_repo) == []
    assert check_doc_facts("用 pytest.mark.unit 标记", fake_repo) == []


def test_builtin_marker_passes(fake_repo):
    """A pytest built-in marker passes without being registered."""
    for name in ("parametrize", "skip", "skipif", "xfail", "usefixtures",
                 "filterwarnings"):
        assert check_doc_facts("用 pytest.mark.%s 标记" % name, fake_repo) == []


def test_unregistered_marker_is_high(fake_repo):
    """A marker that is neither registered nor built-in is a high finding."""
    findings = check_doc_facts("用 pytest.mark.nightly_cloud 标记", fake_repo)
    assert len(findings) == 1
    finding = findings[0]
    assert finding.kind == "pytest_marker"
    assert finding.reference == "pytest.mark.nightly_cloud"
    assert finding.severity == "high"
    assert "pytest.mark.nightly_cloud" in finding.message


def test_missing_pytest_ini_checks_paths_only(tmp_path):
    """Without ``pytest.ini`` only path references are checked.

    The marker registry cannot be read, so no marker is judged — a
    checker that invented a verdict there would be guessing.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

    # No marker verdict without the registry.
    assert check_doc_facts("用 pytest.mark.whatever 标记", repo) == []

    # Path references are still checked.
    findings = check_doc_facts("引用 backend/missing.py:3", repo)
    assert len(findings) == 1
    assert findings[0].severity == "high"
    assert findings[0].kind == "path_reference"


def test_marker_name_may_contain_dash_and_underscore(fake_repo):
    """``pytest.mark.X`` where X contains ``-`` and ``_`` is supported."""
    (fake_repo / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    my-cool_marker: A dashed marker.\n",
        encoding="utf-8",
    )
    assert check_doc_facts("用 pytest.mark.my-cool_marker 标记", fake_repo) == []

    findings = check_doc_facts("用 pytest.mark.my-other_marker 标记", fake_repo)
    assert len(findings) == 1
    assert findings[0].kind == "pytest_marker"


def test_marker_section_splits_on_first_colon(fake_repo):
    """The marker name is the text before the *first* colon of an entry."""
    (fake_repo / "pytest.ini").write_text(
        "[pytest]\n"
        "markers =\n"
        "    weird_marker: a description: with a second colon\n",
        encoding="utf-8",
    )
    assert check_doc_facts("用 pytest.mark.weird_marker 标记", fake_repo) == []


# ---------------------------------------------------------------------------
# fact_check_root
# ---------------------------------------------------------------------------


def test_fact_check_root_returns_the_repository_root(fake_repo, tmp_path):
    """A usable repository root is returned as-is."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    assert fact_check_root(fake_repo, plan_dir) == fake_repo


def test_fact_check_root_is_none_without_a_repository(tmp_path):
    """No repository root → no usable root."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    assert fact_check_root(None, plan_dir) is None
    assert fact_check_root(tmp_path / "missing", plan_dir) is None


def test_fact_check_root_is_none_when_it_is_the_plan_dir(tmp_path):
    """The plan directory is not a repository — it is unusable."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()
    assert fact_check_root(plan_dir, plan_dir) is None


# ---------------------------------------------------------------------------
# format_findings_for_review
# ---------------------------------------------------------------------------


def test_format_findings_for_review_is_empty_for_no_findings():
    """Nothing to inject into a prompt → an empty string."""
    assert format_findings_for_review([]) == ""


def test_format_findings_for_review_names_every_finding():
    """The block injected into the self-review prompt names each finding."""
    findings = [
        Finding(
            kind="pytest_marker",
            reference="pytest.mark.nightly_cloud",
            severity="high",
            message="标记未注册",
        ),
        Finding(
            kind="path_reference",
            reference="backend/nonexistent.py:12",
            severity="high",
            message="文件不存在",
        ),
    ]
    text = format_findings_for_review(findings)
    assert "pytest.mark.nightly_cloud" in text
    assert "backend/nonexistent.py:12" in text
    assert "high" in text


# ---------------------------------------------------------------------------
# write_repo_fact_report
# ---------------------------------------------------------------------------


def test_write_report_merges_doc_types(tmp_path):
    """Writing ``arch`` then ``test`` keeps both doc types in the artefact."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    write_repo_fact_report(
        plan_dir,
        "arch",
        [
            Finding(
                kind="pytest_marker",
                reference="pytest.mark.nightly_cloud",
                severity="high",
                message="标记未注册",
            )
        ],
    )
    write_repo_fact_report(plan_dir, "test", [])

    report_path = plan_dir / REPO_FACT_REPORT_FILENAME
    assert report_path.exists()
    document = json.loads(report_path.read_text(encoding="utf-8"))

    assert set(document) == {"arch", "test"}
    assert len(document["arch"]["findings"]) == 1
    assert document["arch"]["findings"][0]["reference"] == "pytest.mark.nightly_cloud"
    assert document["arch"]["findings"][0]["severity"] == "high"
    assert document["test"]["findings"] == []


def test_write_report_does_not_clobber_other_doc_types(tmp_path):
    """A second write replaces only its own doc_type."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    write_repo_fact_report(plan_dir, "arch", [])
    write_repo_fact_report(
        plan_dir,
        "test",
        [
            Finding(
                kind="path_reference",
                reference="backend/nonexistent.py:12",
                severity="high",
                message="文件不存在",
            )
        ],
    )

    document = json.loads(
        (plan_dir / REPO_FACT_REPORT_FILENAME).read_text(encoding="utf-8")
    )
    assert document["arch"]["findings"] == []
    assert len(document["test"]["findings"]) == 1


def test_write_report_records_the_skip_reason(tmp_path):
    """A skipped check is recorded with its reason."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    write_repo_fact_report(
        plan_dir, "arch", [], skipped_reason="no_repo_root"
    )

    document = json.loads(
        (plan_dir / REPO_FACT_REPORT_FILENAME).read_text(encoding="utf-8")
    )
    assert document["arch"]["skipped"] is True
    assert document["arch"]["skipped_reason"] == "no_repo_root"
    assert document["arch"]["findings"] == []


def test_write_report_leaves_no_temporary_file_behind(tmp_path):
    """The report is replaced atomically — no half-written file survives."""
    plan_dir = tmp_path / "plan"
    plan_dir.mkdir()

    write_repo_fact_report(plan_dir, "arch", [])
    leftovers = [p.name for p in plan_dir.iterdir() if p.name != REPO_FACT_REPORT_FILENAME]
    assert leftovers == []


# ---------------------------------------------------------------------------
# the published requirement constant
# ---------------------------------------------------------------------------


def test_verification_requirement_constant_is_populated():
    """The requirement injected into the generator prompts is not empty."""
    assert isinstance(REPO_FACT_VERIFICATION_REQUIREMENT, str)
    assert REPO_FACT_VERIFICATION_REQUIREMENT.strip()


# ---------------------------------------------------------------------------
# the plan's own acceptance case, against this repository
# ---------------------------------------------------------------------------


def test_real_repository_sample_document():
    """Acceptance: this repo as ``repo_root``.

    A sample document citing ``pytest.mark.nightly_cloud`` and
    ``backend/nonexistent.py:12`` must yield exactly two high findings;
    a document citing only real files at real line numbers must yield
    none.
    """
    findings = check_doc_facts(
        "引用 pytest.mark.nightly_cloud 与 backend/nonexistent.py:12",
        REPO_ROOT,
    )
    assert len(findings) == 2
    assert {f.kind for f in findings} == {"pytest_marker", "path_reference"}
    assert all(f.severity == "high" for f in findings)

    clean = check_doc_facts(
        "见 backend/server.py:5774 与 backend/routes/phases.py:144",
        REPO_ROOT,
    )
    assert clean == []


def test_real_repository_dot_prefixed_path():
    """Acceptance: a tracked dot-prefixed path with a line number.

    ``.github/workflows/ci.yml`` is tracked in this repository, so a
    citation of it is a true reference and must yield no finding — while
    a sibling that does not exist must still be reported.
    """
    assert (REPO_ROOT / ".github" / "workflows" / "ci.yml").is_file()

    assert check_doc_facts("见 .github/workflows/ci.yml:1", REPO_ROOT) == []

    findings = check_doc_facts("见 .github/workflows/nope.yml:12", REPO_ROOT)
    assert len(findings) == 1
    assert findings[0].kind == "path_reference"
    assert findings[0].severity == "high"
    assert findings[0].reference == ".github/workflows/nope.yml:12"
    assert ".github/workflows/nope.yml" in findings[0].message


def test_real_repository_extensionless_path():
    """Acceptance: tracked extensionless files with a line number.

    ``LICENSE`` and ``backend/tests/fixtures/postprocess/bin/gh`` are
    tracked files without a file extension, so a citation of them is a
    true reference and must yield no finding — while a line number past
    their last line must still be reported.
    """
    for relative in ("LICENSE", "backend/tests/fixtures/postprocess/bin/gh"):
        target = REPO_ROOT / relative
        assert target.is_file(), relative
        total = len(
            target.read_text(encoding="utf-8", errors="replace").splitlines()
        )

        assert check_doc_facts("见 %s:%d" % (relative, total), REPO_ROOT) == []

        findings = check_doc_facts(
            "见 %s:%d" % (relative, total + 1000), REPO_ROOT
        )
        assert len(findings) == 1, (relative, findings)
        assert findings[0].kind == "path_reference"
        assert findings[0].severity == "high"
        assert findings[0].reference == "%s:%d" % (relative, total + 1000)
