"""The harness CI layers are declared — and declared the way the contract says.

Why this gate exists
--------------------
The harness refactor introduced a second backend behind one registry.
A backend that can be selected is not the same thing as a backend that
is *tested*, and the difference is entirely in the CI file: a suite that
lives in the repository but is not collected by any lane is a suite
nobody runs. The layers below are where the harness suites actually run,
and this file is what stops a layer from quietly disappearing.

The layering is explicit because the harness suites cannot all run
everywhere. The static gates, the unit suite and the contract suite are
hermetic and run on every commit. The integration suite needs a macOS
host. The real end-to-end suite needs a macOS host *and* a real
account, so it lives on a self-hosted runner and on the nightly /
release schedule rather than in the per-commit path. The perf suite
needs a macOS host for the same reason the rest of it does: two of its
cases are macOS-specific and its ceilings were taken there. A suite
that needs a capability the runner does not have must be in its own
layer; a suite that is folded into a layer it does not fit is a suite
whose failures are indistinguishable from an infrastructure outage.

What this pins
--------------
1. **All six jobs exist.** The names are the contract: a layer that is
   renamed without being updated here is a layer that stops being
   checked, and the failure is silent — the lane keeps running, it just
   stops being anybody's responsibility.
2. **The L3 jobs never carry ``continue-on-error``.** L3 is the release
   and nightly layer; a failure there that is allowed to be tolerated
   is a failure that is reported and then ignored, which is the same
   thing wearing a green badge. The rule is checked at both levels —
   the job and the step — because either one is enough to swallow it.
3. **The real end-to-end job runs on macOS.** A seatbelt profile and a
   keychain are macOS facilities; a Linux runner proves nothing about
   either, so a job that claims to cover them and runs on Linux is
   green by construction.
4. **The perf job runs on macOS as well.** Two of the perf cases are
   macOS-specific and the ceilings they check were taken on macOS; a
   Linux lane would skip the cases and publish a budget it never
   measured.
5. **The L1 static-gates lane runs exactly the five harness gates.**
   The lane's pytest list is a hand-written list of file paths, and
   nothing inside the lane checks that list — which makes it the one
   place in this file where a mistake is invisible from the inside.
   A gate dropped from the list is a gate that lives in the repository
   and is collected by nothing; the lane stays green, it simply checks
   one thing fewer. The list is pinned here so that "which gates does
   the L1 lane run" has exactly one answer, and that answer is the
   contract rather than a habit.

   The list is read out of the arguments pytest is actually handed, not
   out of the text of the run block. A path that only survives as a
   comment, or inside an ``echo`` elsewhere in the job, is not a gate
   the lane collects — and reading it as one is exactly what lets a
   dropped gate stay invisible: the path is still in the file, just not
   in the argv.

   The run block is read the way the shell reads it. A logical line is
   cut at every command separator (``;``, ``&&``, ``||``, ``|``), so a
   path named *after* a separator is an argument of the command after
   it and not of the pytest that ran before it; and a second pytest on
   the same logical line is a second invocation, not more arguments for
   the first one. A lane that runs five gates in one command and a
   sixth in another is a lane whose "gate list" has two answers.

   And a list that is *named* is not a list that is *collected*: a
   pytest option that rewrites the collection (``--ignore=``,
   ``--deselect=``, ``--collect-only``, ``-k``, a marker expression)
   leaves five names in the argv and fewer gates in the run, so the
   lane is not allowed to carry one.

The layering budgets
--------------------
Each layer declares a ceiling, and the ceiling is part of the contract:
L1 has to fit inside the per-commit budget, L2 inside the pre-merge
budget, L3 inside the release budget. A job that declares no ceiling
runs until the runner gives up, and the evidence of that is a cancelled
job with no log.

Scope, stated honestly: this reads the workflow file. It cannot prove a
runner was allocated, that a self-hosted machine with a real account
existed, or that the suites it names were the ones that ran. A green
run here means the layers are wired as declared, not that they passed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[3]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"

#: L1 — every commit. Hermetic: no platform, no account, no network.
L1_JOBS = ("harness-static-gates", "harness-unit", "harness-contract")

#: L2 — before the merge. Needs a macOS host.
L2_JOBS = ("harness-integration",)

#: L3 — release and nightly. Needs a macOS host; the real end-to-end
#: layer also needs an account on it.
L3_JOBS = ("harness-e2e-real", "harness-perf")

#: Every job this gate owns.
ALL_HARNESS_JOBS = L1_JOBS + L2_JOBS + L3_JOBS

#: The harness structural gates the L1 static-gates lane is responsible
#: for. The lane names them by path, and this list is what turns that
#: naming into a contract: a gate dropped from the lane, renamed, or
#: added without being named here is a gate nobody reads the failures
#: of. The list is pinned *exactly* — one fewer, one more and a rename
#: are all the same kind of mistake, because "the five gates" is the
#: contract and a superset of it is not a subset of it.
L1_STATIC_GATE_FILES = (
    "tests/static_gates/test_single_spawn_point.py",
    "tests/static_gates/test_coding_tool_has_no_harness_branching.py",
    "tests/static_gates/test_no_popen_mocking.py",
    "tests/static_gates/test_harness_fixtures_are_sanitized.py",
    "tests/static_gates/test_harness_ci_jobs_exist.py",
)

#: The ceiling each layer's jobs may declare, in minutes. A job that
#: declares more than this has moved itself into a longer layer, which
#: is a decision nobody made on purpose.
LAYER_BUDGET_MINUTES: dict[str, int] = {
    **{name: 10 for name in L1_JOBS},
    **{name: 20 for name in L2_JOBS},
    **{name: 60 for name in L3_JOBS},
}

#: Where the L3 layers archive their evidence. The run id is part of
#: the path so two runs of the same layer never overwrite each other's
#: evidence.
L3_ARCHIVE_TEMPLATE = "artifacts/harness-runs/${{ github.run_id }}"

#: The runner label fragment that means "a macOS host". Matched
#: case-insensitively against every label of the job's ``runs-on``,
#: because the self-hosted form is a list and the hosted form is a
#: string.
_MACOS_LABEL = "macos"


def _workflow() -> dict:
    return yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))


def _jobs() -> dict:
    workflow = _workflow()
    assert isinstance(workflow, dict) and "jobs" in workflow, (
        f"{_WORKFLOW} has no top-level `jobs:` block; the harness layers "
        f"have nothing to live in."
    )
    return workflow["jobs"]


def _job(name: str) -> dict:
    jobs = _jobs()
    assert name in jobs, (
        f"ci.yml has no job named {name!r}. The harness layers are the "
        f"only place the harness suites run — a layer that is renamed "
        f"without being renamed here is a layer nobody checks."
    )
    return jobs[name]


def _run_blocks(job: dict) -> list[str]:
    return [
        step["run"]
        for step in job.get("steps", [])
        if isinstance(step.get("run"), str)
    ]


def _runner_labels(job: dict) -> list[str]:
    """The runner labels of *job*, as a list.

    ``runs-on`` is either a string (a hosted image) or a list (the
    self-hosted form, where every label must match). Both shapes are
    normalised here so the caller does not have to branch on it.
    """
    runs_on = job.get("runs-on")
    if isinstance(runs_on, str):
        return [runs_on]
    if isinstance(runs_on, (list, tuple)):
        return [str(label) for label in runs_on]
    return []


#: Where the lane's gate files live, relative to the working directory
#: its pytest step runs in.
_GATE_DIR = "tests/static_gates/"

#: pytest options that rewrite *what* the lane collects. A gate list
#: that names five gates but hands pytest a filter is a list of five
#: names and a collection of fewer — the lane would be green without
#: having run the gates it says it runs.
_COLLECTION_OPTIONS = (
    "--ignore",
    "--ignore-glob",
    "--deselect",
    "--collect-only",
    "--co",
)

#: The short options that filter the collected tests. ``-k`` selects
#: by name and ``-m`` by marker; both collect less than the list of
#: paths says.
_COLLECTION_FILTER_OPTIONS = ("-k", "-m")


def _unquote(word: str) -> str:
    """*word* with one layer of surrounding quotes removed."""
    if len(word) >= 2 and word[0] == word[-1] and word[0] in ("'", '"'):
        return word[1:-1]
    return word


def _strip_comment(text: str) -> str:
    """The part of *text* the shell would execute.

    A ``#`` that starts a word begins a comment; a ``#`` inside quotes
    does not. The shell throws the rest of the line away, so a path
    that only survives inside a comment is a path pytest was never
    handed.
    """
    quote = None
    for index, char in enumerate(text):
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char == "#" and (index == 0 or text[index - 1].isspace()):
            return text[:index]
    return text


def _split_shell_commands(text: str) -> list[list[str]]:
    """The commands in *text*, as the shell would read them.

    A separator ends a command: the words after ``;``, ``&&``, ``||``,
    ``|`` or ``&`` belong to a *different* command and are not
    arguments of the one before it. Splitting on whitespace alone
    cannot see that boundary, and a path that sits after one is then
    handed to a pytest that never received it — which is how a gate
    ends up on the lane's list while the lane runs something else.

    Quotes are honoured: a separator or a space inside a quoted word is
    part of that word, not a boundary.
    """
    commands: list[list[str]] = []
    words: list[str] = []
    token: list[str] = []
    quote: str | None = None
    index = 0
    length = len(text)

    def _flush_token() -> None:
        if token:
            words.append(_unquote("".join(token)))
            token.clear()

    def _flush_command() -> None:
        _flush_token()
        if words:
            commands.append(words[:])
        words.clear()

    while index < length:
        char = text[index]
        if quote is not None:
            token.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            token.append(char)
            index += 1
            continue
        if char.isspace():
            _flush_token()
            index += 1
            continue
        if char == ";":
            _flush_command()
            index += 1
            continue
        if char == "|":
            _flush_command()
            index += 2 if text.startswith("||", index) else 1
            continue
        if char == "&":
            if text.startswith("&&", index):
                _flush_command()
                index += 2
                continue
            if text.startswith("&>", index):
                # A redirection, not a separator: ``cmd &>file``.
                token.append(char)
                index += 1
                continue
            _flush_command()
            index += 1
            continue
        token.append(char)
        index += 1
    _flush_command()
    return commands


def _shell_commands(run_text: str) -> list[list[str]]:
    """The commands of a run block, as the shell reads them.

    Backslash-newline is removed *before* the comment is recognised —
    the order the shell does it in, and the order that matters here: a
    comment on a continued line swallows the lines it continues into,
    exactly as it does in ``bash``. A gate named on such a line is a
    gate the shell never passed to pytest.
    """
    commands: list[list[str]] = []

    def _finish(buffer: str) -> None:
        commands.extend(_split_shell_commands(_strip_comment(buffer)))

    buffer = ""
    for raw in run_text.splitlines():
        continued = raw.endswith("\\")
        buffer += raw[:-1] if continued else raw
        if continued:
            buffer += "\n"
            continue
        _finish(buffer)
        buffer = ""
    if buffer:
        _finish(buffer)
    return commands


def _pytest_argvs(job: dict) -> list[list[str]]:
    """Every pytest invocation in *job*, as the arguments pytest is handed.

    The lane writes its gate list as a backslash-continued shell
    command, so the arguments are the words that follow the ``pytest``
    token once the continuations have been joined. A path that appears
    somewhere else in the run block — in a comment, in another step, in
    an ``echo`` — is not one of those arguments, and so is not a gate the
    lane collects.

    Each shell command contributes at most one invocation, and a second
    pytest elsewhere on the same logical line is a second invocation:
    the count is what makes "the lane runs one list of gates" a
    statement about the lane rather than about its first command.
    """
    invocations: list[list[str]] = []
    for block in _run_blocks(job):
        for words in _shell_commands(block):
            for index, word in enumerate(words):
                if word != "pytest" and not word.endswith("/pytest"):
                    continue
                if index and words[index - 1] != "-m":
                    continue
                invocations.append(words[index + 1 :])
                break
    return invocations


def _argv_collection_rewriters(argv: list[str]) -> list[str]:
    """The options in *argv* that rewrite what pytest collects.

    ``argv`` is the argument list of one pytest invocation, so a ``-m``
    found here is pytest's marker filter — the ``-m`` of
    ``python -m pytest`` sits *before* the ``pytest`` token and is not
    in this list.
    """
    offenders: list[str] = []
    for word in argv:
        if word in _COLLECTION_FILTER_OPTIONS or word in _COLLECTION_OPTIONS:
            offenders.append(word)
            continue
        if any(word.startswith(f"{option}=") for option in _COLLECTION_OPTIONS):
            offenders.append(word)
    return offenders


def _job_collection_rewriters(job: dict) -> list[str]:
    """Every option across *job*'s pytest invocations that rewrites the
    collection."""
    return [
        option
        for argv in _pytest_argvs(job)
        for option in _argv_collection_rewriters(argv)
    ]


def _gate_path(argument: str) -> str | None:
    """The static-gate file *argument* names, or ``None`` if it names none.

    A separator glued to the path (``tests/static_gates/x.py;``) is
    stripped before the comparison. The path is still that gate, and
    dropping it would turn a naming mistake into an invisible one.
    """
    path = argument.strip().rstrip(";&|")
    if path.startswith("./"):
        path = path[2:]
    if path.startswith(_GATE_DIR) and path.endswith(".py"):
        return path
    return None


def _lane_gate_files(job: dict) -> list[str]:
    """The static-gate files *job* hands to pytest, in the order it names them."""
    invocations = _pytest_argvs(job)
    assert len(invocations) == 1, (
        f"the job runs pytest {len(invocations)} times; it must run it "
        f"once. Two invocations make the gate list ambiguous: a gate that "
        f"moved from the first command to the second would leave the "
        f"collected set unchanged while changing what the lane runs."
    )
    paths = [_gate_path(argument) for argument in invocations[0]]
    return [path for path in paths if path is not None]


# ---------------------------------------------------------------------------
# The layers exist
# ---------------------------------------------------------------------------


def test_ci_has_all_harness_jobs() -> None:
    """Every harness layer is declared in ci.yml.

    The failure this catches is a suite that was written and never
    wired into CI. Such a suite is green forever — it is not run, and
    nothing about it is red — and the only evidence it exists is the
    directory it sits in.
    """
    names = set(_jobs())
    missing = [name for name in ALL_HARNESS_JOBS if name not in names]
    assert not missing, (
        f"ci.yml is missing the harness layer(s) {missing}. The harness "
        f"suites run nowhere else: a suite that no lane collects is a "
        f"suite nobody runs, and it is green for exactly that reason."
    )


# ---------------------------------------------------------------------------
# The L1 lane runs the gates it is responsible for
# ---------------------------------------------------------------------------


def test_the_static_gates_lane_runs_exactly_the_harness_gates() -> None:
    """The L1 static-gates lane runs exactly the five harness gates.

    The lane's pytest list is a hand-written list of file paths, and
    nothing inside the lane checks that list — which makes it the one
    spot in this file where a mistake is invisible from the inside.
    Drop a gate from the list and the lane keeps running and keeps
    being green; it just checks one thing fewer, and the gate it
    dropped is now a file in the repository that nothing collects.
    That is the failure mode this whole file exists to prevent, applied
    to the lane that carries it.

    The comparison is exact, in both directions. One fewer is a gate
    nobody runs; one more is a gate whose failures land in a lane that
    does not name it, and whose contract is therefore not the one this
    file pins; a rename is a gate that has been moved out from under
    both.

    The list is read out of the arguments pytest is actually handed —
    not out of the text of the run block. A path that merely appears in
    the block is not a gate the lane collects: a dropped gate that
    survives as a comment is still a gate the lane does not run, and
    reading it as one is exactly what makes the drop invisible.
    """
    listed = sorted(_lane_gate_files(_job("harness-static-gates")))
    expected = sorted(L1_STATIC_GATE_FILES)
    assert listed == expected, (
        f"the harness-static-gates lane runs {listed!r}, which is not "
        f"exactly the {expected!r} the harness contract names. A gate "
        f"that is dropped from the lane is a gate that lives in the "
        f"repository and is collected by nothing: the lane stays green, "
        f"it just checks one thing fewer, and the failure is silent. A "
        f"gate that is added without being named here is the same problem "
        f"pointed the other way — the lane's list *is* its contract, so "
        f"it has to say exactly what it runs."
    )


def test_the_static_gates_lane_calls_pytest_exactly_once() -> None:
    """The lane runs one pytest command, and one is what makes the list
    unambiguous.

    With two pytest commands in the lane, "which gates does the lane
    collect" stops having one answer: a gate that moved from the first
    command to the second would leave the *set* of collected paths
    unchanged while changing what the lane actually runs — and a gate
    that is dropped from the first command while a comment in the
    second still names it would look like nothing moved at all. The
    contract is about one list of gates, so the lane has to hand
    pytest that list in one place.
    """
    invocations = _pytest_argvs(_job("harness-static-gates"))
    assert len(invocations) == 1, (
        f"the harness-static-gates lane runs pytest {len(invocations)} "
        f"times; it must run it once. Two invocations make the gate list "
        f"ambiguous: a gate that moved from the first command to the "
        f"second would leave the collected set unchanged while changing "
        f"what the lane runs."
    )


def test_the_lane_list_is_read_out_of_the_pytest_arguments() -> None:
    """The gate list is the one pytest is handed, not the paths the run
    block happens to mention.

    This is the negative control for the test above, and it is what
    keeps that test honest. The synthetic job below *mentions* all five
    gates, but hands pytest four of them: the fifth is named in a
    comment. A gate that read the run block's text would see five and
    call the lane correct; a gate that reads the arguments sees four,
    and the fifth is a gate the lane does not run.

    The synthetic job is used rather than a mutated workflow because
    what is under test is the extraction, and the extraction is a pure
    function of the job's run text.
    """
    mentioned = L1_STATIC_GATE_FILES[-1]
    handed = [path for path in L1_STATIC_GATE_FILES if path != mentioned]
    run = (
        "\n".join(
            [
                f"# {mentioned}",
                "./.venv/bin/python3 -m pytest \\",
                *(f"  {path} \\" for path in handed),
                "  -p no:cacheprovider -q",
            ]
        )
        + "\n"
    )
    job = {"steps": [{"run": run}]}

    assert mentioned in run, (
        "the control job no longer mentions the fifth gate; without the "
        "mention there is nothing for the extraction to ignore, and the "
        "control would pass for the wrong reason."
    )
    listed = _lane_gate_files(job)
    assert listed == handed, (
        f"the extraction returned {listed!r} for a lane that hands pytest "
        f"exactly {handed!r}. A path that appears in the run block but "
        f"not among the pytest arguments is not a gate the lane "
        f"collects, and reading it as one is what lets a dropped gate "
        f"stay invisible."
    )
    assert listed != sorted(L1_STATIC_GATE_FILES), (
        f"the extraction still returns the full five-gate set for a job "
        f"that hands pytest {len(handed)}; the list is being read out of "
        f"the run text rather than out of the pytest arguments."
    )


def test_a_gate_named_after_a_separator_is_not_collected() -> None:
    """A path named after a shell separator belongs to the next command.

    The control job below names the fifth gate in the *second* command
    of one logical line: ``pytest <four gates> ; echo pytest <fifth>``.
    The shell runs both commands; pytest is handed the four gates and
    the fifth is a word in an ``echo``.

    An extraction that splits the line on whitespace alone hands the
    fifth gate to the first pytest and calls the lane correct. That is
    the whole failure mode this file exists to prevent, in its own
    mirror image: a gate that the lane does not collect, on a list
    that says it does. The gate is not *missing* — it is worse than
    missing, because the list claims it is there.
    """
    smuggled = L1_STATIC_GATE_FILES[-1]
    handed = [path for path in L1_STATIC_GATE_FILES if path != smuggled]
    run = (
        f"./.venv/bin/python3 -m pytest {' '.join(handed)} "
        f"; echo pytest {smuggled}\n"
    )
    job = {"steps": [{"run": run}]}

    assert smuggled in run, (
        "the control job no longer names the fifth gate; without the "
        "name there is nothing for the extraction to place, and the "
        "control would pass for the wrong reason."
    )
    listed = _lane_gate_files(job)
    assert listed == handed, (
        f"the extraction returned {listed!r} for a lane that hands pytest "
        f"exactly {handed!r}. The fifth gate is named after a shell "
        f"separator, so it belongs to the command after the separator — "
        f"it is a word in an `echo`, not an argument of pytest. Counting "
        f"it is what lets a lane keep a gate on its list that it never "
        f"collects."
    )
    assert smuggled not in listed, (
        f"the extraction counted {smuggled!r}, which the lane's pytest "
        f"is never handed. A gate that only survives past a separator is "
        f"a gate nobody runs."
    )


def test_two_pytest_calls_on_one_logical_line_are_two_invocations() -> None:
    """A second pytest on the same logical line is a second invocation.

    The control job below runs two pytest commands separated by ``&&``
    on one logical line. The first collects the five gates; the second
    is a bare re-run. Under a word-level reading of the line, the
    second pytest's tokens are swallowed as arguments of the first one
    and the lane looks like a single-invocation lane that happens to
    name an extra flag.

    They are two invocations, and the count is part of the contract:
    "which gates does the lane collect" has one answer only while the
    lane runs pytest once.
    """
    run = (
        f"./.venv/bin/python3 -m pytest {' '.join(L1_STATIC_GATE_FILES)} "
        "&& ./.venv/bin/python3 -m pytest -p no:cacheprovider -q\n"
    )
    job = {"steps": [{"run": run}]}

    invocations = _pytest_argvs(job)
    assert len(invocations) == 2, (
        f"the control job runs pytest twice on one logical line, but the "
        f"extraction counted {len(invocations)} invocation(s). The "
        f"separator between the two commands has to end the first "
        f"command, or the second pytest is read as arguments of the "
        f"first — and the 'the lane runs pytest exactly once' contract "
        f"stops being checkable."
    )
    with pytest.raises(AssertionError):
        _lane_gate_files(job)


def test_the_static_gates_lane_does_not_rewrite_the_collection() -> None:
    """The lane's pytest carries no option that shrinks the collection.

    Pinning the gate list is only half the contract: the list has to
    be what the lane *collects*, not merely what the lane *names*. A
    ``--ignore=``, a ``--deselect=``, a ``--collect-only``, a ``-k`` or
    a marker expression all leave the five paths in the argv while
    collecting fewer of them — the lane stays green without having run
    the gates it says it runs, and the failure is invisible in the run
    summary because the paths were all there.
    """
    offenders = _job_collection_rewriters(_job("harness-static-gates"))
    assert not offenders, (
        f"the harness-static-gates lane hands pytest {offenders!r}, which "
        f"rewrites what pytest collects. The lane's contract is that it "
        f"runs exactly the five harness gates: an option that filters or "
        f"deselects leaves the five paths in the argv and fewer gates in "
        f"the run, so the lane is green without having collected the "
        f"gates it names."
    )


@pytest.mark.parametrize(
    "argv",
    [
        ["--ignore=tests/static_gates/test_single_spawn_point.py"],
        ["--ignore", "tests/static_gates/test_single_spawn_point.py"],
        ["--ignore-glob=tests/static_gates/*"],
        ["--deselect=tests/static_gates/test_single_spawn_point.py"],
        ["--deselect", "tests/static_gates/test_single_spawn_point.py"],
        ["--collect-only"],
        ["--co"],
        ["-k", "not slow"],
        ["-m", "not slow"],
    ],
)
def test_a_collection_rewriting_option_is_reported(argv: list[str]) -> None:
    """Every collection-rewriting option is reported, not just some.

    The list above is the negative control for the check above: each
    entry is an option that leaves the gate paths in the argv while
    collecting fewer of them. If one of them were accepted silently,
    the lane could carry it and still pass the gate list test.
    """
    assert _argv_collection_rewriters(argv), (
        f"{argv!r} rewrites what pytest collects, but the check reports "
        f"nothing for it. An option that filters or deselects leaves the "
        f"gate paths in the argv and fewer gates in the run."
    )


def test_a_lane_carrying_a_collection_filter_is_reported() -> None:
    """The check is wired to the job, not only to a bare argument list.

    The control job below is a lane that names all five gates and
    hands pytest one of them as a deselection. Its argv still contains
    the five paths, so a check that only looked at the paths would
    call it correct.
    """
    run = (
        "./.venv/bin/python3 -m pytest \\\n"
        + "".join(f"  {path} \\\n" for path in L1_STATIC_GATE_FILES)
        + "  --deselect=tests/static_gates/test_single_spawn_point.py "
        "-p no:cacheprovider -q\n"
    )
    job = {"steps": [{"run": run}]}

    assert _job_collection_rewriters(job), (
        "the control job hands pytest a deselection and the check "
        "reports nothing for it; the check is not wired to the job's "
        "pytest arguments."
    )


# ---------------------------------------------------------------------------
# L3 cannot be tolerated away
# ---------------------------------------------------------------------------


def test_l3_not_continue_on_error() -> None:
    """An L3 job may not declare ``continue-on-error`` — at either level.

    L3 is the release and nightly layer. A failure there is either a
    real defect or a broken runner, and the point of the layer is that
    somebody reads the answer. ``continue-on-error`` on the job makes
    the badge green while the run is red; ``continue-on-error`` on a
    step does the same for the step that failed and lets the rest of
    the job carry on. Both are checked, because either one alone is
    enough to swallow the failure.
    """
    for name in L3_JOBS:
        job = _job(name)
        assert job.get("continue-on-error") is not True, (
            f"the {name!r} job declares `continue-on-error: true`. L3 is "
            f"the release layer: a failure there that is allowed to be "
            f"tolerated is a failure that gets ignored, which is the "
            f"same thing wearing a green badge."
        )
        for step in job.get("steps", []):
            assert step.get("continue-on-error") is not True, (
                f"a step of the {name!r} job declares `continue-on-error: "
                f"true` ({step.get('name')!r}). The job-level flag is not "
                f"the only way to swallow an L3 failure — a step that is "
                f"allowed to fail lets the rest of the job continue past "
                f"it."
            )


# ---------------------------------------------------------------------------
# The real end-to-end layer needs a macOS host
# ---------------------------------------------------------------------------


def test_e2e_job_is_macos() -> None:
    """``harness-e2e-real`` must be scheduled onto a macOS runner.

    A seatbelt profile, a keychain and ``sandbox-exec`` are macOS
    facilities. On a Linux runner the cases that need them *skip*, so
    the job is green without having checked the thing it exists to
    check — and a skip reads exactly like a pass in a run summary.
    """
    job = _job("harness-e2e-real")
    labels = _runner_labels(job)
    assert labels, (
        "the harness-e2e-real job declares no `runs-on`; GitHub would "
        "refuse to parse the workflow, so this fails here first, where "
        "the message names the mistake."
    )
    assert any(_MACOS_LABEL in label.lower() for label in labels), (
        f"the harness-e2e-real job runs on {labels!r}, which names no "
        f"macOS runner. The real end-to-end layer needs a macOS host — "
        f"the seatbelt and keychain cases skip everywhere else, so the "
        f"layer would be green without having run them."
    )


# ---------------------------------------------------------------------------
# The layering itself
# ---------------------------------------------------------------------------


def test_the_perf_layer_runs_on_macos() -> None:
    """``harness-perf`` must be scheduled onto a macOS runner.

    Two of the perf cases are macOS-specific, and one of them — the
    seatbelt wrapper contract — is the one the harness layer exists to
    keep. On a Linux runner it skips, so the lane would report a green
    budget it never measured. The ceilings are stated for macOS too:
    they were taken there, and a ceiling is a statement about a platform,
    not a free-standing number.
    """
    job = _job("harness-perf")
    labels = _runner_labels(job)
    assert labels, (
        "the harness-perf job declares no `runs-on`; GitHub would refuse "
        "to parse the workflow, so this fails here first, where the "
        "message names the mistake."
    )
    assert any(_MACOS_LABEL in label.lower() for label in labels), (
        f"the harness-perf job runs on {labels!r}, which names no macOS "
        f"runner. The macOS-only perf cases skip there, so the lane would "
        f"publish a budget it never measured."
    )


@pytest.mark.parametrize("job_name", ALL_HARNESS_JOBS)
def test_each_layer_declares_its_budget(job_name: str) -> None:
    """Every harness job declares a ceiling, and it is the layer's.

    A job with no ceiling runs until the runner gives up. What survives
    that is nothing: a cancelled job uploads no log, so the failure
    leaves behind a red cross and no evidence of what was running.
    """
    job = _job(job_name)
    budget = LAYER_BUDGET_MINUTES[job_name]
    declared = job.get("timeout-minutes")
    assert declared is not None, (
        f"the {job_name!r} job declares no `timeout-minutes`. A job with "
        f"no ceiling runs until the runner stops reporting, and a "
        f"cancelled job uploads no log — the failure would leave no "
        f"evidence at all."
    )
    assert declared <= budget, (
        f"the {job_name!r} job declares `timeout-minutes: {declared}`, "
        f"which is above the {budget}-minute ceiling of its layer. A job "
        f"that outruns its layer's budget has moved itself into a longer "
        f"layer, and the layer it was supposed to fit in now waits longer "
        f"than it was designed to."
    )


def test_l1_and_l2_run_on_a_pull_request() -> None:
    """L1 and L2 are per-commit and pre-merge layers.

    The repository's only per-commit trigger is the pull request — the
    workflow has no ``push:`` clause — so a layer that is not reachable
    from a pull request does not run before anything is merged.
    """
    for name in L1_JOBS + L2_JOBS:
        condition = str(_job(name).get("if", ""))
        assert "pull_request" in condition, (
            f"the {name!r} job is gated on {condition!r}, which excludes "
            f"pull_request. This workflow has no `push:` trigger, so the "
            f"pull request is the only path to main — a layer that is "
            f"not reachable from it runs after the merge, which is a "
            f"report rather than a gate."
        )


def test_l3_does_not_run_on_a_pull_request() -> None:
    """L3 is the release and nightly layer, not the per-commit one.

    It needs a self-hosted runner and a real account, so putting it in
    the pull-request path would make every pull request wait for a
    machine that may not exist. It also has to stay out of the merge
    gate: a job that is skipped on a pull request reports ``skipped``,
    and the merge gate treats a skip as a failure.
    """
    for name in L3_JOBS:
        condition = str(_job(name).get("if", ""))
        assert "pull_request" not in condition, (
            f"the {name!r} job is gated on {condition!r}, which admits a "
            f"pull request. L3 needs a self-hosted runner and a real "
            f"account; in the per-commit path every pull request would "
            f"wait for a machine that may not be there."
        )
        assert "schedule" in condition or "workflow_dispatch" in condition, (
            f"the {name!r} job is gated on {condition!r}, which reaches "
            f"neither the release schedule nor a manual dispatch. An L3 "
            f"layer with no release trigger never runs at all."
        )


@pytest.mark.parametrize("job_name", L3_JOBS)
def test_l3_archives_its_evidence(job_name: str) -> None:
    """An L3 job uploads its evidence under the run-scoped archive path.

    The path carries the run id, so two runs of the same layer never
    write over each other's evidence — and a layer that produces no
    artifact at all is a layer whose result nobody can inspect after
    the fact.
    """
    job = _job(job_name)
    upload_paths = [
        str((step.get("with") or {}).get("path", ""))
        for step in job.get("steps", [])
        if "upload-artifact" in str(step.get("uses", ""))
    ]
    assert upload_paths, (
        f"the {job_name!r} job uploads no artifact. L3 runs on a schedule "
        f"and on self-hosted runners, where the run summary is the only "
        f"record — an L3 failure with no artifact leaves nothing to read."
    )
    assert any(L3_ARCHIVE_TEMPLATE in path for path in upload_paths), (
        f"none of the {job_name!r} upload paths contains "
        f"{L3_ARCHIVE_TEMPLATE!r} (got {upload_paths!r}). The archive path "
        f"carries the run id so two runs of the same layer cannot "
        f"overwrite each other's evidence."
    )


def test_the_existing_claude_suite_still_has_its_own_lane() -> None:
    """The harness layers are added to the pipeline, not swapped for it.

    The default backend is ``claude`` — the registry resolves to it
    when nothing is configured — so the pre-existing suite runs the
    claude path unless something narrows it. The harness layers must
    not narrow it: the lanes that already collect the default suite
    stay, and no harness job pins ``PDT_HARNESS``, because the harness
    suite exercises both backends itself and a job-level pin would
    silently narrow one of them.
    """
    names = set(_jobs())
    for name in ("unit-tests", "integration-tests", "e2e-on-demand"):
        assert name in names, (
            f"ci.yml has no {name!r} job. The harness layers are added "
            f"alongside the existing ones; a lane that disappears takes "
            f"the default (claude) suite with it."
        )

    unit_lane = "\n".join(_run_blocks(_job("unit-tests")))
    assert 'LANE_PATHS="tests/unit"' in unit_lane, (
        "the unit-tests lane no longer collects `tests/unit`, so the "
        "default (claude) unit suite has no lane of its own. The harness "
        "layers were added next to it, not in place of it."
    )

    for name in ALL_HARNESS_JOBS:
        env = _job(name).get("env") or {}
        assert "PDT_HARNESS" not in env, (
            f"the {name!r} job pins PDT_HARNESS in its job environment. "
            f"The default backend is claude and the harness suite covers "
            f"both backends on its own, so a job-level pin narrows one of "
            f"them without saying so."
        )

    harness_unit = "\n".join(_run_blocks(_job("harness-unit")))
    assert "tests/unit/harness" in harness_unit, (
        "the harness-unit job does not collect `tests/unit/harness`; the "
        "harness unit suite is the one this lane exists to run."
    )
