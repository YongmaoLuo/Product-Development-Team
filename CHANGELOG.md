# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

[中文版](CHANGELOG.zh.md)

## [Unreleased]

### Added

- **A ledger of the test outcomes a verification plan already knows
  (`backend/verification_test_outcome_ledger.py`,
  `backend/pdt_test_outcome_plugin.py`).**
  A verification plan runs the same tests more than once: one verification
  point checks a slice, another checks the whole module, and the whole-module
  run contains the slice. Every one of those runs paid again for a test that
  had already passed.
  **The ledger remembers, and the next run reuses.** It lives under the plan
  directory (`<plan>/verification_test_outcomes/`) — never inside the tree
  under test, because the tree is the thing whose state the verification is a
  statement about. One append-only JSONL file; each record names the node, the
  tree it passed on, the outcome and the moment. The pytest plugin that reads
  and writes it is copied into the same plan directory and reached through
  `PYTHONPATH`; **nothing is installed into the tree**, and the command is
  never rewritten — the tests that are left are exactly the tests that had not
  been run yet.
  **The tree is part of the key.** A record counts only for the tree it was
  made on: the key is the HEAD commit plus a digest of everything uncommitted
  (the status, the diff against HEAD, and the content of every untracked
  file). A new commit, an edited file, or a new untracked file all produce a
  different key, and a different key means no reuse. A tree that cannot be
  keyed — not a git checkout, no commit yet, a git command that failed — has
  no key at all, and a run on such a tree reuses nothing.
  **Only a passing `call` is a pass.** A test that failed in setup, was
  skipped, or failed in teardown never counts as passing, and a failure or a
  skip removes an earlier pass. Tests marked `time_sensitive`, `perf`,
  `observational`, `needs_real_process` or `real_model` are never recorded
  and never reused: their conclusion is about the host they ran on, not about
  the tree.
  **It is local only.** The two places a local pytest run happens — the
  verification sub-agent's own shell, and the gate the local runner starts —
  are the two places that receive the ledger's variables. The remote gate
  (`scripts/ci_gate.sh` → `scripts/ci_gha.sh`) is untouched: it pushes to the
  cloud, where there is no local pytest process and no ledger to read.

||||||| 3ccf7c87
- **The deterministic part of the execution-time audit, written down as rules
  (`backend/execution_audit_gates.py`).**
  The execution-time audit chain has exactly two steps that spend a model — the
  inline spec/code review and the second-pass adversarial review — and **both are
  fail-open by design**: a network error, an empty reply or an unparsable verdict
  lets the task through. What those two steps keep catching, though, is a narrow
  and repetitive class of defect, and none of it needs a model to see.
  **Nine rules now state that class as code.** Over the change set: a changed
  `.py` file must parse, and a changed test file must also collect; a changed
  test file must not have lost test functions against the attempt's baseline; a
  changed source file must not have gained unified-diff markers; a changed binary
  artefact must keep its magic bytes and must not have shrunk into a text stub; a
  commit sha the answer claims must exist in the repository. Over the answer: a
  task with no runnable `test_command` (or a report task) must carry terminal
  output; the answer must name a real file or a `path:line`; the answer must not
  hand the verification back to the user; and the claimed commit must exist.
  **The rules run before the model is asked, and they fail open.** A rule that
  cannot be evaluated — no git, no baseline, a timeout, an unreadable file — says
  nothing and lets the task through; only a rule that positively fires blocks. A
  blocked task goes back to `pending` and is not committed, exactly the way a
  blocked inline review is disposed of, and the event is
  `mechanical_audit_gate_blocked` carrying the rule that fired, its reason and
  the paths it fired on.
||||||| 37d7de7f
- **A task's work is kept until the run proves it worthless
  (`backend/agent.py`, `backend/task_workspace.py`).**
  PR #431 gave the executor one work-in-progress mechanism: a hard
  timeout committed the attempt's private copy, and the next attempt
  of the same task continued in it. Every other exit threw the copy
  away — and one of those exits was a test failure with another
  attempt still to come, which is the case where the work is worth
  the most.
  **The judgement is now the owner's.** Work is kept unless the run
  has PROVEN it worthless. A test failure with another attempt to
  make keeps the copy; a test failure with no attempt left discards
  it — the next step is a repair task, and the context of an answer
  that failed its own tests is worth nothing to anybody. A quota
  wait, a crash, a timeout, an API error and an inline-review block
  prove nothing at all: they say the attempt was INTERRUPTED, not
  that the work was wrong. Those copies are committed and kept.
  **A continued copy stays continuable.** The old code cleared the
  `resumable` flag when it continued a copy, so a copy could be
  continued exactly once. The attempt that found it continued and
  produced nothing new had no commit of its own to re-establish the
  flag, so the next attempt started from the project's HEAD again and
  the first attempt's hour of work was gone. A retry chain is a chain.
  **The plan's sidecar names the copy, so a restart can find it.** The
  handle that knows about a copy lives in the process, and the
  process is what a stop or a crash takes away. The sidecar —
  `<plan>/.pdt-workspaces.json`, beside the plan's other runtime
  state, never in the plan's database — records where the copy is,
  which commit it started from and which attempt made it, so the next
  process claims it (`task_workspace_reclaimed`) instead of leaving
  it behind and starting over. The record is written when the copy is
  made, so a process killed mid-attempt still leaves a pointer to the
  work it was doing.
  **A split child inherits its parent's copy.** When the refiner
  splits a task, the first child to be dispatched continues in the
  copy the parent left behind — the same directory, the same
  baseline — and is told what the parent last said. The record is
  MOVED to the child, not copied: two tasks working in one directory
  would be two attempts writing into the same tree.
  **The cleanup follows the judgement.** A copy whose work was landed
  is debris and is deleted; a copy the run could not disprove is
  committed, recorded and kept; and the plan's sidecar is swept for
  the copies of tasks that can never run again.
||||||| 7fa24825
- **Fixed rules decide first: the command audit and the merge audit now
  answer by code before the model is asked (P1-1, P1-2).**
  The rule of thumb (2027-01-02): *"写死固定的东西应该能解决 80% 甚至 90%
  的问题……最后再用 Agent 去做固定代码解决不了的审计问题"*. Two auditing
  steps now run a **deterministic layer first** and hand the model only the
  remainder. In both cases the LLM channel stays as the fallback, and every
  new rule **falls back silently** when it breaks — a broken rule may never
  become a new source of blocks.

  **P1-1 — the command audit (`backend/verification_agent.py`).**
  Two shapes are now judged by code before the semantic audit is asked:
  *`exit_status_always_zero`* — the command's exit status is 0 whatever
  happens, because the chain ends in a program that always succeeds
  (`|| echo`, `|| true`), so it can never report a failure; and
  *`scan_target_missing`* — a `grep` scans a path that does not exist in the
  tree, so it scans nothing. The field case is VP-017's
  `grep … frontend/ || echo CLEAN`: the directory does not exist and the
  `||` swallows the exit code. A hit lands on the **existing**
  `command_guard` shape and does **not** reach the LLM. The shell wrapper
  (`bash -c "…"`) is unwrapped first, because the wrapper's exit status is
  the script's.

  **P1-2 — the merge audit (`backend/merge_audit.py`,
  `backend/verification_agent.py`).**
  The three-way comparison already produced four blobs per path; now they
  also **decide** the paths they can: *`dropped_to_base`* (the result is
  byte-for-byte the base while one side changed it — the edit is
  byte-for-byte absent) and *`dropped_by_deletion`* (the path is gone from
  the tree while both sides still had it) are **failures**, and
  *`explained_by_merge`* (the result is exactly what `git merge-file`
  produces out of the two sides — both sides' changes are in it, and there
  is no third content) is a **pass**. The model is asked only about the
  paths the blobs do not explain, and its answer is merged with the fixed
  findings into the **same** structure. The record carries the source
  (`verdict_source`, `mechanical_findings`) and the round log gets a
  `merge_audit_agent_skipped_mechanical` event, so a merge that cost no
  model time does not look like one that did. **The direction did not
  change**: a proven failure is the failure the model would have called a
  failure, and an audit that cannot settle the question still blocks.

- **The failure triage asks the model only for the failures tier A
  cannot name (P1-3).**
  The tier that reads it is `backend/verification/failure_triage.py`; the
  judge is `backend/verification/triage_agent.py`.
  Tier A gained a batch of **pure rules** over the recorded failure text —
  the provider's own quota/billing wording (402 / `insufficient_quota` /
  `exceeded your current quota`), a timeout that names itself
  (`deadline exceeded`, `ETIMEDOUT`, `timed out after 3600s`), the
  machine's own words (`No space left on device`, the shell's
  `<tool>: command not found` for a **binary**), a check that collected
  nothing, and the framework's own "outside the agreed scope" wording.
  The judge asks the model only when no decisive rule fires. The decisive
  rules are a table of their own on purpose: the general text table
  matches **words** (`timeout`, `429`, `invalid json`) and a test's own
  output is full of them — a case named `test_timeout`, a test asserting on
  `invalid json`. A decisive rule has to be **anchored to a line the
  environment wrote**, so a test's wording is never read as the failure's
  nature. `criterion_defect` deliberately still goes to the model: the
  replacement criterion that keeps the loop moving is something only the
  model can propose.
||||||| 461dcfad
- **A converter from stored `code_review` criteria to `repo_check` criteria
  (`backend/verification_mechanical_conversion.py`), plus a read-only dry-run
  report over the stored plans
  (`scripts/verification_mechanical_conversion_report.py`).**
  `repo_check` (2027-01-01) made mechanical criteria **declarations** the
  framework runs itself — no LLM, the verdict is a pure function of (tree,
  declaration). It never reached the plans already on disk: 48h after it
  landed, all 144 stored plans still held **0** `repo_check` points, and the 8
  plans that ran a verification round in that window generated their plan
  **0** times (244 entries, every one of them `Reusing on-disk plan`) — the
  generation-side prompt cannot reach a plan that already exists. The
  repository's own ruler measures the gap: of **2523** stored `code_review`
  points, **251** are "mechanically decidable but written as prose" (255
  violations across all methods — 251 `code_review`, 3 `e2e`, 1
  `ui_validation`).
  **The converter reads that prose and writes declarations — or it refuses.**
  `convert_vp_to_repo_check()` returns a `repo_check` point when the
  criterion's claims can be extracted whole, and `None` when they cannot: an
  anchor whose line content the criterion never states, a digest that belongs
  to no file, a merge claim with fewer than three revisions. It refuses rather
  than guesses, because a check that asserts the wrong thing answers
  "FAILED" for a tree that is fine — worse than no check at all.
  **It also refuses to drop half a criterion.** Every mechanical word family
  the ruler found has to be answered by a check; a family with no check means
  the conversion would quietly stop checking that part, and the verdict would
  still be PASSED. That rule is what the dry run measures: of the 251 flagged
  points, **1** converts as a whole, **84** are blocked by the
  merge-preservation family alone (its machine-checkable form needs
  `base` / `ours` / `theirs`, which the prose rarely states), and **82** have
  a mechanical half that the repository's existing mixed-criterion channel
  (`mechanical_checks` on a `code_review` point, run before the sub-agent
  starts) could take.

- **One shared `pkill` / `killall` guard, wired into every agent surface that
  can run Bash (`backend/coding_tool_hooks/shell_guard.py`,
  `backend/shell_guard.py`).**
  `pkill` and `killall` select processes **by pattern or by name**. They do
  not ask who started the process, so every matching process on the host
  receives the signal. The sharp edge is the trailing flag: `pkill` takes
  several patterns, so `pkill -f "<pattern>" -f` reads the second `-f` as a
  **second pattern**, and the pattern `-f` matches every command line that
  contains "-f" — the browser helpers, the media tools and the CLI workers
  of every other job on the machine.
  **The rule now exists once.** `backend/coding_tool_hooks/shell_guard.py`
  holds the only copy of the refusal: a standard-library script that reads
  the hook payload from stdin, matches `pkill` / `killall` as a word, exits
  **2** with a readable reason on stderr, and exits **0** otherwise.
  `backend/shell_guard.py` is the one place that says where that script
  lives and what command runs it.
  **Four surfaces point at it.** The execution sub-agent
  (`backend/agent.py`) — which had **no** guard at all, because its two hook
  scripts only record what the sub-agent did and refuse nothing. The
  verification sub-agent (`backend/verification_subagent.py`) — whose inline
  copy of the rule is gone, and whose behaviour is unchanged. The coding
  tool's interactive sessions (`backend/coding_tool.py`): the planner, the
  refiner and the generators, which carried an `Edit|Write` guard and no
  `Bash` guard. And the user-level `~/.claude/settings.json`, which covers
  the Claude Code sessions that run outside this repository.
  **The execution sub-agent's hooks now resolve from anywhere.** Its two hook
  scripts were named by **relative** path, and that sub-agent runs with the
  task's private workspace as its working directory — so the paths resolved
  against a directory that has no `backend/` in it. The hooks died with exit
  127, which Claude Code reports as a *non-blocking* error: the sub-agent
  carried on with no hook at all, and nothing said so. Both scripts are now
  named by absolute path, resolved from the module's own directory, and the
  guard refuses `pkill` from that workspace like anywhere else.
  The refusal says what to do instead: discover the PID first, then
  `kill <pid>`.

- **Every LLM sub-agent now carries the same 「效率要求」, and the repository
  can declare rules of its own on top of it
  (`backend/agent_efficiency_rules.py`, `backend/pdt_requirements.py`,
  `docs/development/agent-shared-rules.md`).**
  The rules were written into each sub-agent's system prompt separately: the
  verification sub-agent (`backend/verification_subagent.py`), the plan
  translator (`backend/verification_plan_translator.py`), the split planner
  (`backend/verification_split_llm.py`), the PRD / architecture / test-design
  generators, the repair generator, the merge audit, the preflight review, the
  interviewer, and the coding tool's planner / executor / refiner prompts.
  Written N times they drift — a rule changed in one place leaves the others
  saying something else, and a model that reads two versions of a rule behaves
  in two ways.
  **The text now exists once, and one place assembles it.**
  `backend/agent_efficiency_rules.py` holds the only copy
  (`EFFICIENCY_REQUIREMENTS`) and the only assembly point (`apply`); the
  fourteen modules call the assembly point and write no text of their own —
  25 call sites in all. The requirement is appended at the **end** of the
  system prompt, because the instructions a model reads last weigh more (the
  same reason the JSON output contract sits last in `backend/llm_prompts.py`),
  and the assembly is idempotent: a prompt that already carries the heading
  comes back unchanged, so assembling twice does not carry the rules twice.
  An empty prompt stays empty — the rule has nowhere to hang, and the assembly
  point does not invent a system prompt to hold it.
  **The repository can now declare its own rules, and they sit at the bottom
  of the ladder.** `backend/pdt_requirements.py` grew a fourth file layer —
  the **repo shared layer**, the in-repo
  `docs/development/agent-shared-rules.md`, read from the deployment root and
  injected at the **front of the system prompt** — the same place the
  deployment's three layers are injected, one layer earlier in the block. The
  order is now

      framework defaults < repo shared layer < deployment PDT.md <
      PDT.<stage>.md < PDT.<scene>.md

  The shared layer is the **lowest** priority: it holds the rules that apply to
  every sub-agent, while the deployment's three layers can override them for
  one deployment. **A missing file is a byte-for-byte no-op** — the layer
  simply does not exist, and the injection falls back to the deployment's
  three layers. The declaration and the constant cannot drift apart:
  `backend/tests/unit/test_agent_efficiency_rules.py` pins the two texts
  together.

- **The report says its own reuse rate
  (`backend/verification_reuse_preflight.py`,
  `backend/verification_persistence.py`, `backend/verification_report_md.py`).**
  The reuse preflight judges, at the start of every round, which of the
  previous round's conclusions this round takes and which ones it runs
  again. The judgement landed in the ledger
  (`plan_verification.progress_state["reuse"]`) and in the round log — but
  the **report itself said nothing**, so a report could not tell whether
  reuse had worked: a round that reused nothing and a round that reused
  everything looked the same on paper.
  **Every report now carries a top-level `reuse_preflight` block** — the
  round's own counts, the reuse rate
  (`reused / (total - already_concluded)`, three decimals), the top five
  reasons, and a `low_reuse` flag for a rate below one half. The derived
  Markdown view grows a 「复用预检」 section with the same numbers, and says
  so in words when the rate is low.
  **Nothing is invented.** The block is the ledger's judgement, copied: the
  counts are copied as they are, the rate is `null` when its denominator is
  zero, and a round with no judgement carries no block at all — a made-up
  zero reads as "this round reused nothing" when the truth is "nobody
  knows". A judgement that belongs to another round is not this round's, so
  it is not reported either.
  The reuse **semantics** are untouched: the judgement is still the
  executor's, and only the already-made result is copied into the report.

- **The card shows the other half's state in both card windows
  (`backend/notifications/cards.py`, `backend/notifications/feishu_notifier.py`).**
  The verification window carried the execution side — the task bar, the
  recently finished tasks, the failed tasks — and the execution window
  carried nothing at all about the last verification round, so each window
  was half a story.
  **The execution window now carries the last round's verdict**, under a
  folded 「🔍 上一次验证」 panel: the verification-point progress, the
  recently judged, failed and skipped points, and the reuse judgement.
  Live-only blocks stay in the verification window, and the historical
  block never says a round is running — it is history.

- **The generators sweep the whole class of a problem before drafting
  (`backend/prompts.py`, `backend/prd_generator.py`,
  `backend/arch_generator.py`, `backend/test_design_generator.py`,
  `backend/tasks_generator.py`, `backend/repair_generator.py`,
  `backend/prd_refiner.py`).**
  One problem is one class of problems: a fix that only covers the instance
  that was reported leaves the rest of the class in the product.
  **The prompts now require the class-wide sweep before the draft** — the
  plan has to say what the whole class is and what the sweep covers, not
  just what one instance looks like.
  Every generator that drafts something carries the same rule — the PRD, the
  architecture, the test design, the tasks, the repair tasks and the
  refiner — because a rule that one generator has and its neighbours do not
  is a rule that comes back with the next change.
  **The sweep respects the scope it runs in.** A task's declaration has to
  carry every occurrence of the class that falls inside the task's own scope,
  and the occurrence listings have to name each one; an occurrence that falls
  outside the scope goes into the description with the reason it is out of
  scope, and is not silently dropped. A sweep that ignored the scope would
  propose rewriting files the task must not touch; a sweep that dropped the
  out-of-scope occurrences would reintroduce exactly "one place was fixed,
  the rest of the class was left alone". The refiner keeps the occurrence
  list it already holds when a decision point is rewritten, and updates it.
- **A scope is a list of files, and a directory scope is expanded into one
  (`backend/verification_round_scope.py`,
  `backend/verification_executor.py`, `backend/verification_agent.py`,
  `backend/verification_plan_delta.py`).**
  `covers_paths` has only ever accepted concrete files (2026-12-28), but the
  **stored** plans kept writing directories — 44 of the 53 points in one
  production plan (2027-01-01). The reader treated a directory as "no usable
  scope" (`covers_missing:not_a_file`) and refused to reuse it, so that
  round re-ran everything: 52 reruns, 1 reuse.
  A directory scope is now **expanded into the files it holds**, at exactly
  one place — `expand_covers_to_files` in
  `backend/verification_round_scope.py` — so a scope is a file list on the
  reading side too. The expansion is bounded (a directory holding more than
  500 files is **not** expanded: a scope that covers part of an area while
  looking complete is worse than no scope at all) and skips build artefacts
  and dependency directories.
  **The generation side still refuses a directory** — a new plan must list
  files (`verification_agent._authored_covers_paths`); the expansion exists
  for the plans that are already on disk.

- **`repo_check`: a verification method whose criteria the framework runs
  itself, with no LLM in the loop (`backend/verification_repo_check_runner.py`,
  `backend/verification_subagent.py`, `backend/verification_agent.py`,
  `backend/prompts.py`, `backend/verification_mechanical_criteria.py`).**
  A whole class of verification points asks a question that git and the file
  system answer exactly: "is there a conflict marker left in the tree?",
  "does the merge keep both sides?", "does this file still hash to the pinned
  digest?", "is the anchor still on that line?", "does the ledger still hold
  every entry from both sides?". Until now the system answered each of those
  by spawning a full Claude Code sub-agent and trusting its self-report.
  **The production cost of that answer (2027-01-01, the read-efficiency
  plan, 17:23–18:26):** 37 concurrent
  `code_review` points, 12 of them killed at the 3600-second wall-clock cap.
  One of them had spent 295 rounds, 704k output tokens and 137 Bash calls to
  establish that a file had no `<<<<<<<` in it.
  **The criteria are now declared data and the framework runs them**, exactly
  like `api_test` runs a declared request against declared assertions: the
  verdict is a pure function of (tree, declared checks) and is reproducible
  across rounds. Five check kinds are supported — `no_conflict_markers`,
  `merge_keeps_both_sides`, `sha256_pin_equals`, `line_anchor_exists`,
  `ledger_union`. Every kind that cannot answer (a missing file, an unknown
  revision, a tree that is not a repository) produces a **FAILED** verdict
  naming what could not be judged; it never produces a PASSED.
  **Generation is taught the vocabulary and checked against it.** The plan
  prompt names the method, the check kinds and their fields; a plan guard
  reports a merge-preservation criterion that was left as prose (its text
  mentions two or more mechanical word families) without either a
  `repo_check` point or a `mechanical_checks` half, feeds the list back to
  the generator on every regeneration attempt, and — when the retries run
  out — annotates the gap onto the plan as `mechanical_criteria_gap`.
  The criterion is **annotated, not rejected**: it is still runnable (a
  `code_review` answers it, just expensively), so blocking the plan would
  trade a slow round for a failed one — the same rule the `ci_entry` shape
  guard follows. What the annotation buys is that a slow round says
  **why**.
  **A mixed criterion runs its mechanical half first.** A point that carries
  `mechanical_checks` has that half executed by the framework before any
  session is opened: if it fails the point is FAILED with a machine-written
  reason and no model is asked; if it passes, the result is handed to the
  sub-agent, which then judges only the remaining fuzzy criteria.

- **Base-merge repair tasks run in the project tree, so the merge commit
  survives (`backend/agent.py`, `backend/base_drift.py`).**
  A base-merge repair task's deliverable is not a set of edited files: it is a
  **merge commit** — a commit with two parents, the second one the base — and
  the round's probe asks whether the base is an **ancestor** of HEAD
  (`git merge-base --is-ancestor <base> HEAD`). The per-attempt private copy of
  the project tree could not carry that: the copy's change set came back as a
  patch, and a patch applied to the project tree produces an ordinary
  one-parent commit, so the ancestry the probe asks about was gone. The probe
  never went green, the round wrote the same repair task again, and the run
  walked into the repeated-failure guard and reported the plan as failed
  (production: a base merge landed as `ff1f898d` — a one-parent commit whose
  ancestry check came back false).
  **A base-merge task now runs in the project directory**, where its own
  `git merge --no-ff` produces a real merge commit — the way it ran before the
  per-attempt copy existed. The task is recognised by the marker line its
  description already carries (`任务类型: base 合并`), and the skip is said out
  loud as `task_workspace_skipped_base_merge`. Every other task keeps its
  private copy.

- **A task list is refused when a task's own test command names a file the
  declaration does not cover (`backend/task_declared_coverage.py`,
  `backend/tasks_generator.py`).**
  A task's `test_command` is a statement about what the task WRITES: a
  command that runs a render / build / export step rewrites the files it
  produces, and a command that names a path the checkout does not have yet
  is asking for that path to exist. The executor checks every write
  against `files_to_modify` — so a task that declared five files while its
  command produced eleven was going to be judged `undeclared_write` and
  rolled back, and the finding came AFTER all the work (2026-12-30: a
  task's command re-ran a pipeline that rewrote three rendered PNGs into a
  directory the declaration never mentioned).
  **The prompt now says what the declaration has to carry** — the
  artefacts a command produces, or the directory they live in, declared
  with a trailing slash (`dir/`) — and **the new gate checks it**: every
  path a task's commands name that is absent from the checkout has to be
  covered by that task's `files_to_modify`, by the same coverage rule the
  executor applies (a file claim, or a directory claim that covers the
  subtree). A gap fails the generation with
  `error_type="declared_coverage_gap"`, which both doors surface as HTTP
  422 — the generated lane and the fast lane.
  The rule is deliberately quiet: a path that is already on disk is an
  INPUT and is never reported; a token that is not a project-relative
  path (a flag, a URL, an absolute path, a variable, the program text of a
  `python -c`) is not a candidate at all; and a glob is judged by the
  directory it names.

- **The card shows a fold arrow, and the WHOLE card folds
  (`backend/notifications/cards.py`).**
  A collapsed section carried no arrow, so the card looked like a line
  of text: there was nothing on it that said the title opened
  something, and a fold nobody discovers is not a fold. Every panel's
  header now carries the icon Feishu's own Card JSON 2.0 example uses
  (`down-small-ccm_outlined`), with `icon_position: "right"` and
  `icon_expanded_angle: -180`, and the panel draws the visible border
  (`{"color": "grey", "corner_radius": "5px"}`) that says there is
  something behind the title.
  **The card itself now folds.** `body.elements` holds exactly ONE
  element — a `collapsible_panel` with `expanded: false`, whose header
  is the status line (「📍 当前状态：…」). The progress bar, the detail
  panels and the footer live inside it, one click away; the status line
  IS the header, so it is on the card exactly once and is the one thing
  a folded card shows without a click. A card with no status line (a
  plan that never wrote a phase row) still folds, under a fixed title,
  and loses no element.
  The inner sections keep their own folds: each is still its own
  `collapsible_panel`, now nested one level down — Feishu allows five
  container levels and the card uses two. The card's text is unchanged:
  every run is still on the card once, in reading order, so the Telegram
  mirror (which cannot fold) still shows everything.

- **The framework map may no longer cite a module the product does not run
  (`scripts/generate_framework_map.py`,
  `docs/framework-map/annotations.json`).**
  The map's `ver-round` node described a verification round as "first pass
  + one recheck" and pointed at `backend/verification_orchestrator.py` — a
  module that is still on disk, still has the right line on it, and that
  nothing imports any more. The pointer was *valid*, so every check the
  generator made passed; the map was describing a program that does not
  exist.
  **A citation is now checked twice over.** `citation` still proves that
  the file, the line and the anchor still agree — that is the drift check.
  A second, independent step (`check_annotation_reachability`) reads the
  `backend/` import graph with `ast` — it parses the sources, it never
  imports them — and asks whether the module a citation names is
  reachable from a production entry point (`PRODUCTION_ENTRIES`:
  `backend/server.py`, `backend/verification/__init__.py`,
  `backend/cli.py`, `backend/file_lock_cli.py`,
  `backend/secret_launcher.py`, `backend/verification_api_runner.py`).
  An unreachable module without an explicit mark is a failure that names
  the reference and the module.
  **The generate path and `--check` fail identically**, because both run
  the same check inside `build_graph`.
  An entry that is *meant* to describe something the program no longer
  does says so explicitly: `"status": "historical"` plus a
  `historical_note` saying why. The mark is greppable and statically
  checked — the generator refuses any other `status`, and refuses a
  historical entry that does not say why — and there is no filename
  whitelist hiding in the generator.
  **No annotation is marked historical today.** The one dead reference
  was corrected rather than excused: `ver-round` now points at
  `backend/verification_loop.py`, at the loop that really runs a round
  (lease → preflight → round number → dispatch), and says what a round
  is now instead of repeating a shape the backend stopped using.

- **The round now says how long it took — one command at a time and one
  verification point at a time (`backend/verification_agent.py`,
  `backend/verification_worker.py`, `backend/executor_facts.py`).**
  A round said **that** it ran and **what** it concluded, but never **how
  long** anything took: the fact channel carried verdicts, progress and a
  round report, and the cost of a round could not be attributed to the
  command inside it that was slow. Two new fact kinds close that gap on
  the channel that already exists — `command_timed` (one verification
  command finished: its elapsed time, the exit code it produced, whether
  it ran out of budget, which attempt of the budget ladder it was, and
  the tree it ran against) and `vp_timed` (one verification point
  concluded: its elapsed time, the status it concluded with, and how many
  commands it ran).
  **The facts observe; they do not decide.** No verdict changes, no
  comparison standard moves, and the cross-round metric names stay
  exactly as they were — the parent tolerates the two new kinds the way
  it tolerates every unknown kind: the sequence number advances and no
  state is written back.
  The clock is the standard library's monotonic clock, read through
  `executor_facts` so that one place turns two samples into a duration;
  no new runtime dependency and no process-resource statistics. The
  emitter still owns `epoch` and `seq` — a fact that carried its own
  would be a second source of truth for the two fields a replay compares.
  Writing a fact is **best effort**: a disk that cannot take one is a
  fact about the disk, and the verification point's conclusion does not
  move because of it.

- **The progress card folds its long sections away — and speaks Card JSON
  2.0 (`backend/notifications/cards.py`,
  `backend/notifications/feishu_notifier.py`).**
  The card was one long unfoldable block, so scrolling back through
  the chat's history was work:
  *"卡片太长了，其实不太方便往回去翻历史，能不能够做到可折叠的卡片"*.
  The card now says the same things in a shape the reader can open
  only where they need to.
  **The glance stays a glance:** the status line, the ONE progress bar
  and the refresh stamp stay open, at the top of the card, exactly
  where they were.  Everything below them — the running tasks, the
  waiting tasks, the recently finished ones, the failure detail, the
  blocked tasks, the skipped ones, the verification lists — is folded
  into a `collapsible_panel` that is **collapsed by default** and
  carries the section's own name as its header, so a folded card still
  says what is folded away.
  A panel's header is the section's **own** heading — the very string
  the scheduler page's plan-detail panel shows — so the two surfaces
  of one plan cannot drift apart, and the count in a header is the
  count the card itself names.  The Telegram mirror, which has no
  folding at all, still shows every word, folded sections included.
  **The card speaks Card JSON 2.0** (`backend/notifications/cards.py`,
  `backend/notifications/feishu_notifier.py`): the body moved under
  `body.elements`, and the `note` component — gone in 2.0 — is
  replaced by the docs' own prescription, a plain-text component with
  notation font size and a grey font colour.  The footer's words are
  unchanged; only its component is new.
  Two things the 2.0 rules make load-bearing rather than cosmetic:
  **2.0 ERRORS on a property it does not know** (1.0 ignored them), so
  the notifier now sends only the four top-level keys a 2.0 card may
  carry — the card's own `_heartbeat` marker stays in memory and never
  reaches the API — and **2.0 has no `note`**, so the footer is a real
  component again.

- **A task row on the card says when the task ended — the finished ones and
  the failed ones alike (`backend/notifications/cards.py`,
  `frontend/app.js`).**
  On 2026-12-27 the operator confirmed the failed-verification-point change
  (the one that shows `round N · HH:MM 判`) and asked for the same thing on
  task rows: *"不管是失败任务还是成功任务，都在后面加一下具体的时间吧，
  这样也可以辅助用户去判断效率的问题"*.
  A task row without a time says nothing about how long the work took, and
  the **failed** row is the one that needs it most.
  The card's three task blocks now print the task's end time after the
  title — 「📜 最近完成活动」, 「❌ 失败任务详情」 and 「⏭ 跳过的任务」 —
  as `· MM-DD HH:MM` in the **operator's own local time** (the stamp on the
  wire is UTC; the card shows the reader's clock). The date is part of it
  because a run often crosses midnight and `HH:MM` alone cannot tell
  yesterday from today.
  The 「📜 最近完成的 VP」 row carries the same suffix the failed
  verification-point row carries (`round N · HH:MM 判`), computed by the
  **same** helper, so the two rows are visibly the same kind of fact: how
  new is this conclusion.
  The scheduler page's plan-detail panel draws the same clock from the same
  field, and the task page's failed/skipped task panel says when the task
  ended too.
  **Old data has no end time, and it degrades gracefully:** a task without
  `end_ts` keeps its line **character for character** — no time is invented
  for it — and a stamp that cannot be parsed is shown as it came in rather
  than as a **wrong** time.

- **A failed verification point says which round produced it and when it
  was judged (`backend/verification_executor.py`,
  `backend/routes/verification.py`, `backend/verification_persistence.py`,
  `backend/notifications/cards.py`, `frontend/app.js`).**
  On 2026-12-26 the operator looked at the mcode plan's verification card:
  it lists five failed verification points, while the round that is running
  right now is on points 27, 56 and 76 — so are those five failures
  **stale** information or the real thing?
  **The round number cannot answer that.** The round was interrupted by the
  18:30 :8000 restart and then resumed, so the failures and the work in
  flight carry the *same* round number (round 1). What separates them is
  the **judgement time**: a failure judged before the interruption is older
  than the round it is displayed under.
  A verdict now records when it was judged (`recorded_at`, a UTC ISO-8601
  stamp), on **both** write paths — the API path (`record_verdict`) and the
  production path (`_record_result`, the one `BaseExecutor.run` takes).
  Stamping only the API path would have left every real verdict without a
  time, and the card would never have shown one. A **reused** verdict keeps
  the time of the verdict it came from: a reused conclusion was judged in an
  earlier segment, and re-stamping it with "now" would hide exactly what the
  field is for.
  The card's failed-VP line now reads
  `🔴 **VP-075** · <title> · round 1 · 16:48 判` (the clock is the
  operator's own local time),
  `/api/verification/{id}/progress` carries `verdict_round` /
  `verdict_recorded_at` per verification point, and
  `/api/verification/{id}/status` carries `recorded_at` per `vp_results`
  entry. The scheduler page's verification-point detail panel shows the same
  `round N · HH:MM`.
  **Old verdicts have no judgement time, and they degrade gracefully:** the
  fields are absent rather than `None` (an absent key means "unknown", a
  `None` would mean "no time"), and the line reads exactly as it did
  before.

- **An interrupted verification attempt continues its own conversation
  (`backend/verification_subagent.py`, `backend/plan_sessions.py`).**
  A verification point's attempt now records the session it runs in in the
  plan's own sidecar (`.pdt-sessions.json`), under the key
  `vp:{round}:{vp_id}`, and the record is written **before** the dispatch
  goes out — a dispatch that is cut off never returns, so a write-back after
  it would never run.
  On 2026-12-24 the backend was SIGTERM'd with three verification
  sub-agents in flight. After the boot the round was re-entered
  (`resumed=True`): the verification points that had already answered were
  reused (`already_concluded_this_round`), and the ones that were cut off
  were dispatched **again** — as a new attempt in a new session, so
  everything the interrupted sub-agent had read and run was paid for twice.
  The next dispatch now **re-opens** that conversation (`stage="resumed"`)
  instead of asking the same question from nothing.
  The record is **cleared when the attempt ends** — a verdict, a parse
  failure that exhausted the budget, a transport failure — so the retry of
  an answer that was no good still starts a **new** session, exactly as it
  always did. A missing or corrupt sidecar costs the record, never the
  verification point: a fresh session, no error.

- **The task page shows what the plan finished lately, the way the Feishu
  card does (`backend/notifications/cards.py`, `frontend/app.js`,
  `frontend/index.html`).**
  On 2026-12-25 the operator reported that the task area of the PDT
  frontend still could not show the recently finished execution tasks
  the way the Feishu card does: the card listed what the plan had
  finished and what was waiting for the executor, and the task list
  listed neither.
  The card's execution area carries three blocks the page did not have
  at all — 📋 等待中的任务, 📜 最近完成活动 and ⏭ 跳过的任务 — and the task
  list showed none of them.
  **The three blocks are now shared, not copied.** The card's own wording
  for them moved into three builders (`_pending_tasks_block` /
  `_recent_completed_tasks_block` / `_skipped_tasks_block`), and the plan's
  detail document carries them as three more sections (`pending` /
  `recent_completed` / `skipped`) together with the rows behind them. The
  card's own rendering does not move — the same lines, character for
  character.
  **The task list page now draws those sections** — 「最近完成活动」 and
  「等待中的任务」, in the card's own words, read out of the plan's detail
  document — instead of writing a list of its own. The page picks no task
  of its own: the document says which tasks they are, so the page and the
  card cannot show two different lists.
  The skipped tasks stay out of the task page: it already draws a panel of
  its own for them, and the same tasks twice on one screen would read as a
  bug rather than as a faithful copy. The scheduler card's detail panel
  draws all three, as it draws every section the document carries.

- **A verification point's criterion can be corrected over REST
  (`backend/routes/phases.py`).**
  `POST /api/verification-plan/{plan_id}/delta` lets an operator **void one
  verification point and add its replacement** on the machine verification plan
  (`verification_plan.json`) — the same two actions the round's automatic delta
  evaluation already performs, but with the operator saying *which* point is
  wrong and *what* the correct criterion is, instead of waiting for the model
  to work that out.
  The semantics are **not** re-implemented here: parsing and application both
  go through `verification_plan_delta`'s existing `parse_delta_payload` /
  `apply_delta_persisted` — the same contract, the same guardrails and the
  same id ledger as the automatic path. So only `add` / `obsolete` are
  accepted, **modifying an existing verification point is refused** and
  recorded (`rejected_modifications`), an addition without a `reason` is
  refused, voiding **marks** a point (`obsolete` / `obsolete_reason` /
  `obsoleted_round`) instead of deleting it, and the write is atomic — a plan
  changed underneath the delta aborts it rather than overwriting the other
  party's edit.
  A new point still passes the **definition** guardrail, so a `code_review`
  whose criterion does not name a repository file is refused
  (`rejected_definitionless`) and does not even take an id.
  **A running verification round refuses the change** (409
  `verification_round_running`): the plan on disk is that round's subject, and
  replacing it mid-round would make this round and the next verify two
  different sets of things.
  A missing working tree **fails open** (the shape check only): refusing the
  whole request over a checkout the operator has not configured would turn
  "the criterion is incomplete" into "nothing can be done at all".

- **The verification plan can be generated ahead of the round
  (`backend/routes/phases.py`, `backend/verification_agent.py`).**
  `POST /api/tasks/{plan_id}/verification-plan/generate` generates the machine
  verification plan (`verification_plan.json`) for a **development-branch** plan
  — the very file the verification round used to generate at round start, every
  time. It goes through **exactly** the round's own path
  (`VerificationAgent.generate_verification_plan()` → `_persist_verification_plan`):
  the shape of the plan, the guardrails and the scope (`covers_paths`) are all
  decided there, so there is no second copy of "what a machine plan looks like"
  that could drift away from the first. The scope is derived the way the round
  derives it — a verification point's own declaration wins, otherwise it comes
  from the `files_to_modify` of the tasks in its `source_task_ids`; no path is
  ever invented.
  **The round now reuses the prefetched plan instead of generating one again.**
  With the plan already on disk, the round's `generate_verification_plan()`
  takes the `MACHINE_ONLY` reuse path and **does not ask the model again** —
  that is the whole point of generating it early.
  The entry has gates, and each of them refuses a request that only looks
  runnable: no `tasks.json` → 409 `artifact_conflict` (this entry serves the
  development branch; a pure verification branch's machine plan is the plan
  document's translation, not the model's product); a plan document on disk →
  409 `verification_plan_reviewed` (there the plan document is the truth and
  the machine plan is its translation); an unresolved PRD review → 409
  `prd_review_incomplete`; a machine plan already on disk → 409
  `verification_plan_exists` — **it is never overwritten silently**
  (`force=true` asks for a new one explicitly, and even that is refused while a
  round is running); no checkout → 400 `missing_project_dir`.
  The provider-side failures each get their own answer instead of a bare 500:
  no room on the provider side → 503 "come back later", the provider refused →
  502 "this call produced nothing", and a generated `api_test` verification
  point the runner cannot grade → 422 "that plan cannot be verified". None of
  them leaves anything on disk.
  **It does not move the phase.** Generating the verification plan is an
  additional action: whether it happens or not, the plan stays where it is in
  the development flow.

- **The prefetch entry can be told which checkout to read
  (`backend/routes/phases.py`).**
  `POST /api/tasks/{plan_id}/verification-plan/generate` now accepts an optional
  `project_dir` in its body — the same field, with the same meaning, as
  `GenerateArchRequest` / `GenerateTestDesignRequest` / `GenerateTasksRequest`
  carry. An explicit `project_dir` **wins over** the one recorded in
  `plan_execution.project_dir`, and it must be an **absolute** path: a relative
  one would resolve against the server process's working directory (the main
  checkout) and name a different — yet perfectly valid — tree.
  Why this matters: that column is only written by `/api/execution/{id}/start`,
  so a plan whose tasks were just generated but that has never been started has
  no recorded checkout at all — and that is exactly the plan that gains most
  from generating its verification plan early (the worktree is already
  prepared, the run has not started).
  An unusable `project_dir` — relative, or an absolute path that does not exist
  — is refused with 400 `invalid_project_dir`; a plan with neither an explicit
  nor a recorded checkout still answers 400 `missing_project_dir`.

- **The scheduler page keeps the plans that just finished, and the operator can
  clear them (`backend/plan_visibility.py`, `backend/plan_scheduler/facts.py`,
  `backend/plan_scheduler/snapshot.py`, `backend/scheduler_finished.py`,
  `backend/routes/scheduler.py`, `frontend/app.js`, `frontend/index.html`,
  `frontend/style.css`).**
  A plan that finished successfully used to leave the scheduler page the moment
  it finished. That is the right answer for a work queue and the wrong answer
  for a page whose job is also to answer 「what just worked?」 — an operator
  running several plans at once loses track of the ones that already finished,
  and has to go looking for them somewhere else.
  **The page now draws the plans that finished successfully and recently**, in a
  group of its own (`finished`), drawn after the attention group: what runs,
  what waits, what needs a decision, and then what just worked.
  **The window is thirty days and it is inclusive** — a plan that finished
  exactly thirty days ago is still on the page, one that finished a second
  later is not, and a plan whose completion time nobody knows is not drawn at
  all. That last one is the conservative direction: the plans this group must
  not dig out are the ones that finished long ago.
  The completion time comes from the routing row's own last-save stamp, which
  for a plan that finished is the moment it finished — every production path
  into `completed` is a plan-state save.
  **The clear is a UI dismissal, and the smallest one this backend can write**:
  the phase is not stamped, nothing is deleted, and the plan does not leave the
  sidebar or the plan listing — only the scheduler page forgets it. The record
  is one JSON file in the plan's own directory (`scheduler_cleared.json`),
  written atomically, so it survives a refresh and a restart of the backend;
  the database schema is not touched, because a UI dismissal is not a change to
  the workflow's state. `archived` is **not** used for it: the workflow forbids
  rewriting a completed plan as `archived`, because that would erase the fact
  that it completed.
  `POST /api/scheduler/plan/{plan_id}/clear` answers 200 — clearing a plan
  that already was is the same answer — 404 for a plan that is not there, 409
  for a plan that did not finish successfully (clearing a running plan would be
  a way of losing it), and 403 for a request that arrives without the
  `X-PDT-Request` header. The clear is one way: there is no restore button.

### Fixed

- **A VP attempt that did not ANSWER keeps its conversation, and the
  summarizer inherits it (`backend/verification_subagent.py`).**
  The session record that lets an attempt continue its own conversation
  was cleared for every attempt that did not produce a verdict — a
  verdict-parse garble, a watchdog kill, a transport error, a stuck
  agent. The reason was "the last answer was no good, so the retry must
  not re-read it". But those four events are not "the answer is no
  good": they are "**this attempt never answered**". There is no answer
  to re-read, and there is half a conversation worth keeping — the tests
  it already ran, the files it already read.
  **Only a proven-unusable answer clears the record now.** An attempt
  that produced a verdict still clears it; every attempt that did not
  answer keeps it, and the next attempt continues the same conversation
  (the same session id, `stage="resumed"`).
  **A stuck attempt is retried before it is summarized.** The work
  clock / wall cap killing a sub-agent (`StuckAgentError`) used to go
  straight to the summarizer; it now costs one retry on the same
  conversation first, and the kill is written to the attempt log under
  its own event (`attempt_interrupted_by_work_clock`), carrying the
  attempt number, the elapsed time, the threshold and whether the
  in-flight dispatch was actually ended. The summarizer still takes over
  when the budget is spent, and the routing event is only written when
  it really runs.
  **The summarizer now inherits that attempt's own conversation**
  (`query_json_in_session`) instead of starting a fresh tool-less LLM
  that re-reads the tail of the progress log. The owner: 「汇总器是用于
  汇总结论，而不是审核。如果是审核，上下文肯定是要独立而干净的。但汇总器
  如果只是汇总结论的话，那你继承上下文不也是应该的吗，还省去了读的步骤啊。」
  The prompt is one sentence: the conversation is the answer's source,
  and rebuilding it would throw it away. When there is no resumable
  session, or the inherited call fails, the old route is unchanged —
  read the log tail, ask a fresh LLM, keep the `failure_class=infra`
  classification. The stale-input guard (VP-045) stays with the old
  route only: the inherited route reads no progress log, so it has no
  stale input to judge and is never degraded to UNKNOWN because of one.

- **A VP attempt killed by the wall cap continues its own conversation
  (`backend/verification_subagent.py`).**
  A verification point whose dispatch was killed by the wall cap (5400s
  of wall clock, SIGKILLed from the outside) left this trail in one
  production plan: attempt 0 was `pinned` to a fresh session, the cap
  killed it, and attempt 1 was `pinned` to **another** fresh session —
  the same verification point, paid for twice. In that plan, 48 of the
  segment's 176 VP conversations re-ran the same verification point:
  33.2% of that segment's VP execution tokens.
  The cause was the session record. It is cleared when an attempt
  **ends**, because a retry exists to replace an answer that is no good,
  and continuing that conversation would re-read the answer that is no
  good. A dispatch the cap killed never produced an answer, so that
  reason does not apply — it is the same class of event as the service
  being killed (`asyncio.CancelledError`), which has always left the
  record behind.
  **A cap kill is now an interruption.** The record survives, the next
  attempt resumes the same conversation (the same session id,
  `stage="resumed"`), and the kill is written to the attempt log under
  its own event (`attempt_interrupted_by_cap`) next to the
  `attempt_exception` that was always written.
  **The retry itself is unchanged** — same budget, same self-heal, same
  verdict synthesis; only the session the next attempt uses is
  different. An ordinary transport failure still clears the record and
  still starts a fresh conversation, exactly as before.

- **The startup terminal-state audit reads the plan's history once instead of
  once per task (`backend/agent.py`, `backend/retry_ledger.py`,
  `backend/execution_logger.py`, `backend/notifications/cards.py`).**
  The audit runs at the start of every run, before the first task is
  dispatched, and it asks every task the plan claims is `completed` the same
  question: *did this task really produce what it claims to have produced?*
  For most of them the answer comes out of the plan's own fact file, and the
  audit used to walk that file **once per task** — so a plan whose history is
  a few hundred megabytes spent minutes of every run re-reading the same
  bytes, and the card said 「executing」 and named nothing while it did.
  **The fact file is now read once and indexed by task id**
  (`build_facts_index`), the crash reports are read once, and the repository
  is asked **once per project directory** for the whole plan
  (`task_commits_present`) instead of once per task.
  **The answers do not change.** The index holds the same facts the file
  holds, and the single-task readers (`task_commit_exists`,
  `death_class_for_task`) still answer exactly what they answered before for
  every other caller.
  **The audit now says that it is running.** It emits
  `task_terminal_state_audit_started` before it starts, the activity table
  (`backend/execution_logger.py`) gives that event a kind of its own, and the
  card (`backend/notifications/cards.py`) renders it as 「🔎 正在审计历史任务」
  with the elapsed time. The status line no longer says 「正在跑 tasks」 while
  nothing is running, and it no longer names a task row left `in_progress` by
  an executor that died.

- **The 429 stream breaker counts the retry event the CLI actually emits,
  and it is armed in every scene by default (`backend/coding_tool.py`).**
  The breaker counted **`api_error`** events and tripped on a streak of
  them. The CLI does not emit `api_error` for an upstream 429: it emits
  `system/api_retry` with `error_status=429`. The breaker was therefore
  counting a status the CLI never sends, and the stream pause it exists to
  insert never happened — a breaker that has never fired looks exactly like
  a breaker that is working.
  **A retry carrying a 429 now counts like an error does**, and the other
  statuses of a retry neither count nor clear the streak: a retry for
  something other than a rate limit is not evidence that the provider is
  rate-limiting us, and it is not evidence that it has stopped either.
  **The breaker is armed in every scene by default** (`PDT_429_BREAKER_SCENES`
  set to `None` means all of them); the environment variable still narrows
  it to named scenes.

- **The live fact pump no longer swallows the round report
  (`backend/routes/verification.py`).**
  A round runs in a child process, the child writes its conclusion as a
  fact, and the parent applies facts to the state database. The parent has
  two pumps: a **live** pump, which reads the facts every few seconds, and
  a final pump after the child exits.
  The live pump took the round report and threw it away, advancing only the
  cursor. If its tick landed in the window between the child writing the
  report and the child exiting, the report was consumed there and the final
  pump read nothing — so the round was reported as having measured nothing,
  and the post-repair round crashed the plan into `failed` while the
  verification worker had logged every verdict.
  **The live pump keeps the report** (a tick with no report does not erase
  one that is already held), **the final pump falls back to it**, and when
  neither has it, the last `verification_round_report` fact for this round
  is read from the fact file — which covers a parent that restarted and
  lost its handle. A cursor says which facts were **applied**; it does not
  say which facts were **written**.
  Unchanged on purpose: each fact is still applied exactly once, and a round
  that genuinely measured nothing is still refused.

- **The diagnostic hooks run in one process, and the post-tool hook now
  leaves a heartbeat behind (`backend/coding_tool_hooks/pre_tool_use.sh`,
  `backend/coding_tool_hooks/post_tool_use.sh`).**
  The two hooks that log every tool invocation were shell scripts. Each
  invocation forked several interpreters plus utility binaries — the shell
  itself, a Python process to parse the payload, another to format a row —
  and that fan-out dominated the hook's wall-clock cost in the subagent
  sandbox, where the hooks run on every tool call.
  **They are now Python scripts that run as one process and start no child
  processes.** The payload is parsed in-process, the timestamp is formatted
  in-process, the row is written in-process; the output is the same.
  The post-tool hook had a second defect: it rejected a payload whose
  required fields were missing and **exited before writing its activity-log
  line**, so the heartbeat that says "this subagent is still alive" was
  never written from that side at all — while the hook still paid for its
  whole path on every call. **The heartbeat is now appended even when the
  rest of the hook rejects the payload**, so the liveness signal the
  watchdog reads is always written.

- **A pure-Python project is no longer downgraded to failure when its
  rebuild succeeded (`backend/binary_rebuild_agent.py`).**
  The agent's output parser had an unconditional guard: the agent said
  success but gave no `binary_path`, so the rebuild was downgraded to a
  failure. That guard belongs to the kinds whose deliverable is a single
  binary. A **pure-Python** project has no such path — its artefacts are
  the compiled modules under `__pycache__`, and the freshness check reports
  no binary path for it by design, in both the passing and the failing
  branch.
  So for a pure-Python plan a successful rebuild was downgraded to a
  failure, the freshness check's verdict was discarded, the round's second
  freshness check hit the cached stale verdict, and the whole round was
  blocked with `binary_freshness_preflight_failed` — the plan failed
  although the rebuild had worked and the freshness check had passed.
  **The guard now applies only to the kinds that have a single binary
  path.** The kind is handed to the parser, and when it is not known the
  behaviour is exactly what it was before.

- **A relocation that cannot move the port fails before anything is
  started, and the round's own renamed child is recognised as ours
  (`backend/service_manager.py`).**
  Relocation works by rewriting the port literal inside the start command.
  A declaration whose command does not spell its port is unchanged by the
  rewrite, so every attempt started a copy that could only bind the
  declared port again — and the error said nothing about the cause.
  **The question is now asked before anything is spawned**: when the
  command does not move, nothing is started, the runtime says unusable, and
  the detail names the cause and the fix.
  The other half is about ownership. A server framework may rename the
  process it runs, so neither the whole declaration nor the program tokens
  matched it, and the holder of the declared port was counted as a stranger
  — the round then relocated around a process it had started itself. **The
  ledger already knows**: it recorded the pid and the process group of the
  process this round started, and a member of that group is a descendant of
  ours whatever it calls itself. An instance of ours that is serving is
  left alone, and nothing that cannot be positively identified is signalled
  or adopted.

- **A crash is attributed by the frames it fell through, and a startup
  crash in framework code is routed to the framework-fix lane
  (`backend/crash_analysis.py`, `backend/crash_forensics.py`,
  `backend/provider_order.py`).**
  An executor process died two seconds into its run, on a transient
  timeout while asking for the provider chain, and the plan sat in a
  human-decision state for days, because the terminal-state audit blamed a
  task that had finished long before. The crash was a **framework** fault,
  but nothing in the pipeline could say so and nothing could route it.
  **The verdict comes from the traceback's frames**: a frame under the
  framework checkout is framework code, a frame under the plan's own project
  directory is plan code, anything else is ignored; the frames are walked
  innermost first and the first one that belongs to somebody decides. A
  crash with no active task is a **startup** crash.
  **Analysis and routing are kept apart**: analysing a crash is pure — it
  reads a report and changes nothing — while routing writes the analysis
  down and hands a startup crash in framework code to the framework-fix
  lane. A traceback that says nothing about either side yields `unknown`,
  which is an answer, not a failure.
  The other half stops the crash happening: **the provider-chain read asks
  its unreachable path more than once**, because that is the failure that
  is transient. Only that path is retried — a status line, a bad body and a
  list with no usable name are answers, and an answer does not become a
  different answer by being asked again.

- **An escapee of this plan is no longer another plan's executor
  (`backend/process_reaper.py`).**
  The escape scan attributed a candidate process to a plan when one of the
  candidate's ancestors was the process that owns the plan — the backend.
  One backend runs many plans at once, and every one of their executors,
  verification workers and repair executors is a direct child of it, so
  "an ancestor is the owner" was true of every other plan's processes too.
  Combined with the rest of the shape, a sibling plan's executor was
  reported as this plan's escapee.
  The stop of one plan then always answered `kill_incomplete` whenever
  another plan happened to be running: the execution row was restored to
  running, the verification round was not converged and the pause
  checkpoint was not written.
  **The owner is not the plan.** The attribution set is the plan's own
  processes — the ones its ledger holds and the ones the sweep dealt with —
  so a candidate is ours only when its ancestry passes through one of them.
  A real escapee (a descendant of one of this plan's own processes that
  left its group, or an orphan of it) is still reported.

- **The conversational interview's `continue` now advances the plan's
  phase (`backend/routes/phases.py`).**
  `POST /api/interview/{id}/continue` let the interview finish — the
  interview file said complete — but never moved the plan's phase, so the
  very next call died on an illegal transition. The direct-answer path
  already moved the plan; both now go through one helper, guarded by the
  current phase so a plan that has already moved on is left alone instead
  of being pushed backwards.
  The docs now say which door is the default: `/continue` for the
  conversational clarification, and `/answer` only when the task is already
  clear and a PRD was explicitly asked for.

- **The Feishu card's header colour now agrees with the group the scheduler
  page draws the plan in (`backend/notifications/cards.py`).**
  The page draws a card per plan and the group it is drawn in is its colour:
  running (blue), queued (yellow), attention (red), finished (green). The
  Feishu progress card colours its header the same way — but the two had
  drifted apart on the one plan that sits in the verification loop's repair
  half.
  **The repair half of the loop does not stop at a failed round.** The loop
  goes back to work by itself: it generates the repair tasks and hands the
  plan on to `executing` to run them, and the plan stays in
  `verification_repairing` for the whole of that window — with the
  verification column still reading `failed`. The page learned this first
  (the entry below): a repairing plan whose loop was not stopped is drawn in
  the working group. The card's header still asked the verification column,
  and the terminal-verdict branch sat **above** the phase branch — so the
  card said 「❌ 验证失败」 in red while the very same plan was blue on the
  page, and the card went red → blue → red once per round (production: four
  rounds of one plan, four red flashes).
  **The card now reads the phase.** `verification_repairing` with a loop that
  was not stopped is drawn blue — 「🔧 正在生成修复任务」, the working
  colour; a loop that was stopped (`loop_stopped`) stays red, with the
  loop-stop wording it always had. The two phases that wait for the operator
  — `stopped` and `postprocess_failed` — are red too: the page draws both in
  the attention group, and orange said "waiting" about plans that are not
  going to run again. Nothing else moved: `queued` is still green, the
  verification chain and `executing` are still blue, a failed plan is still
  red, and a completed plan is still green.

- **A plan the verification loop is repairing is no longer drawn as a plan
  that needs the operator
  (`backend/plan_visibility.py`, `backend/plan_scheduler/facts.py`,
  `backend/plan_scheduler/snapshot.py`).**
  The scheduler page draws a card per plan, and the group the card is drawn in
  is its colour: running (blue), queued (yellow), attention (red), finished
  (green). A plan in the verification stage whose round was over went to the
  attention group — and a round that has just failed **is** over, because
  `failed` is a terminal status.
  **But the verification loop does not stop when a round fails.** It goes back
  to work by itself: it generates the repair tasks and hands the plan on to
  `executing` to run them. The plan sits in `verification_repairing` for the
  whole of that window, and the card was drawn in the attention group — red —
  while the loop was still working on the plan (2027-01-01: a repair window of
  nine minutes and twenty-one seconds was drawn as a plan that needed a
  decision).
  **The card now asks whether the loop was stopped.** `scheduler_span`'s rule 4
  reads the round's own state, and a stopped loop and a failed round are both
  terminal statuses — so the status alone cannot tell them apart. A new fact,
  `verification_stopped`, says the loop was stopped (the verification row's
  status is `loop_stopped`: the operator stopped it, or the loop gave up on
  its own); `failed`, `passed`, `running` and a plan with no verification row
  are not stopped. The phases the loop repairs in by itself
  (`AUTO_REPAIR_PHASES`: `verification_repairing`) are therefore let through
  when the loop was not stopped, and the plan is drawn in the working group —
  blue — while the loop carries on. A repair the operator stopped is still
  drawn in the attention group, because a stopped loop will not carry on by
  itself.
  The rest of the rule is unchanged: a round that is over in `verification`,
  `verify_first_pass`, `verify_recheck` or `verification_failed` still needs
  the operator, and `verification_failed` is still hidden from the listing.
- **A verification round that is still working is no longer drawn as a plan
  that needs the operator
  (`backend/plan_scheduler/facts.py`, `backend/plan_visibility.py`).**
  The scheduler page draws a card per plan, and the group the card is drawn in
  is its colour: running (blue), queued (yellow), attention (red), finished
  (green). A plan in the verification stage whose round was over went to the
  attention group — and the round was judged "over" by `plan_verification`'s
  `updated_at` being older than fifteen minutes.
  **That column is not a heartbeat.** It is written when a verdict lands and
  when the round's progress state changes, and nothing refreshes it while the
  round works. A round that took twenty minutes to answer one verification
  point therefore left an old row behind while it was very much alive, and the
  card turned red in the middle of the work (2026-12-31: a round that had been
  running for eighteen minutes was drawn as a plan that needed a decision).
  **The card now follows the status, and nothing else.** The round's own
  `verification_status` is the authority: `running` is running, a terminal
  status is over, anything else says nothing. A round that really died is
  declared dead by the watchdog, which writes the terminal status — so the
  card hears about a dead round from the status, the same way it hears about a
  round that finished.
  **The freshness rule is not gone; it moved.** The capacity ledger asks a
  different question — "does this plan still hold a slot?" — and a slot that
  nobody can release is worse than a slot given back one tick early, so
  `_verification_is_running` keeps the rule and keeps it to itself. The
  scheduler's rule for grouping a card did not change: a round that is over
  still needs the operator, and the card still says so.

- **A conclusion this round already reached is dropped when the tree moved
  under it, so a fix actually gets verified
  (`backend/verification_executor.py`, `backend/verification_round_scope.py`).**
  On 2026-12-30 a production plan repaired `backend/verification_checkpoint.py`
  — the file VP-015, VP-025 and VP-077 are responsible for — and the round
  still reused the **old** `FAILED` verdicts verbatim
  (`reuse_preflight_judged`: `already_concluded=132` / `dispatched=0`). The
  three points were never run again, so the repair was never verified.
  **Why.** "This round already answered it" was answered by two facts only:
  the verdict sits in this round's instance bucket, and its definition
  fingerprint still matches. Neither of them says whether the **tree** moved —
  so a verdict about an older tree kept posing as this round's answer.
  **The fix.** Every conclusion now carries the **HEAD of the tree it was
  judged on** (`head_sha`) and the **files its evidence names**
  (`touched_paths`), stamped by the write side
  (`record_verdict` / `_record_result`) and persisted with the verdict.
  The scope of a conclusion is its declared `covers_paths` **plus** the
  repository files its evidence names — read side extracts the
  path-looking strings and checks them against the real tree
  (`verification_round_scope.evidence_paths`).
  A conclusion is **invalid** when the change set between its tree and the
  tree as it stands now touches that scope. An invalid conclusion is not
  "this round already answered it": it is re-run, and the preflight says so
  with the new reason word `scope_invalidated`. The four mouths that answer
  "has this round answered it already" — `_current_round_entries`,
  `_current_round_conclusions`, `_dispatch_skip_ids` and `_reuse_decision` —
  share one judgement, so the predicted dispatch set and the real one stay
  the same set.
  **A conclusion that is still in scope keeps standing, even a `FAILED`
  one**: the repair did not touch the code that point is about, so running
  it again buys no new information. **Cannot tell is not "nothing
  changed"**: no HEAD, no change set, or a conclusion with no `head_sha`
  (old data) all mean *invalid* — re-running is the safe side.

- **A repair batch that changed nothing the failing points are responsible
  for no longer burns a whole verification round
  (`backend/verification_loop.py`).**
  The loop ran the next verification round even when the batch had not
  touched a single file the failing verification points are about — so the
  round measured the very same failures again, at full price.
  **The check.** The change set between the previous verification round's
  HEAD and the tree as it stands now is compared with the scope of every
  `FAILED` point in the previous report (its declared `covers_paths` plus
  the files its report entry names). When the two do not meet, the
  verification round is **not** started: the loop writes an alert (a
  `logger.error` line and a `repair_misses_failed_vps` round event) and
  goes **back to repair generation** — the existing entry
  (`VerificationOrchestrator.check_cycle_conditions`), which regenerates the
  tasks for the same failed points and this time sees what the previous
  batch did.
  **Twice in a row is a human's call.** The consecutive count rides on the
  plan's `executor_state`, so it survives a round boundary and a restart.
  On the second miss the loop asks (`hitl.service.create_decision` — the
  one writer of `plan_decisions`) and stops with the reason
  `repair_misses_failed_vps`; it does not generate a third batch on its
  own. A change set that cannot be computed is treated as "no news" — the
  round runs, because "cannot tell" is not "nothing changed".
  **A re-judged round is not a new miss.** The re-judgement does not advance
  that counter: a round that goes back to repair generation because the batch
  missed the failing points does not, by itself, count as the second miss.
  The first miss goes back to repair generation; only the second consecutive
  one asks a human.
  **A failing point whose scope cannot be determined counts as in scope.** A
  point that declares no `covers_paths` and whose evidence names no repository
  file cannot be judged "untouched", so it stays in the comparison: the round
  runs instead of the loop claiming the batch missed it.


- **A generated command must carry the port it is tunable on, and a check over
  a large collection must be splittable
  (`backend/verification_agent.py`, `backend/verification_subagent.py`,
  `backend/prompts.py`, `backend/tasks_generator.py`,
  `backend/repair_generator.py`).**
  Two incidents, one gap: the framework generated verification commands as
  opaque text, so it never required the tunable parameter (the port) to be
  visible in the command, and never required a check over a large collection
  to be split into shards that run concurrently.
  **A service whose `start_cmd` hid its own port made the port relocation a
  no-op.** On 2026-12-30 a plan declared a service as
  `{"name": "web", "port": 3000, "start_cmd": "npm run dev"}` — the port
  literal lived in the frontend project's `package.json`, not in the command.
  Relocation works by substituting the port literal inside the command; with
  no literal there is nothing to substitute, so a busy port still started the
  original command, `EADDRINUSE` took the preflight down and the round
  failed. The plan prompt now states the rule (and its own example carries a
  port literal), and `VerificationAgent._service_port_literal_report` turns a
  service that hides its port into a **generation-time violation** on the
  existing regeneration loop: the planner is asked again and is handed the
  service name, the missing port and a copyable fix (`-p 3000` /
  `--port 3000`). It is the generation path only — a plan already on disk is
  not rejected by it.
  **A check over a large collection must be splittable.** Three tasks of one
  plan carried `bash scripts/scan_commit_range.sh --range origin/main..HEAD`
  as their criterion: a serial sweep over ~400 commits, measured at 39m54s on
  a single process. The plan prompt, the task prompt and the repair criterion
  rule now require such a check to state its shard boundaries and its
  concurrency (and to aggregate every shard's exit code), or to be split into
  several bounded ones; the verification sub-agent's time-budget block gained
  a fourth rule — shard the collection, run the shards concurrently, aggregate
  the exit codes. A serial sweep that needs 15+ minutes is a design that was
  never split, not a long command.

- **The verdict history lives in its own table now, so an append no longer
  rewrites the whole thing under the write lock
  (`backend/state_machine/db/schema.py`,
  `backend/state_machine/repositories/verification_repository.py`).**
  `plan_verification.verdicts` was one JSON array per plan, only ever appended
  to: the busiest production plan carried 24.35 MB in that single column (2 705
  verdicts for 133 verification points). Every append read the whole column,
  decoded it, appended one dict and re-encoded the whole thing inside
  SQLite's write lock — and every read paid that decode again.
  **The ledger (`plan_verdict_ledger`) holds the same facts one row per
  verdict.** The verdict dict is kept whole in `verdict_json`, and the fields a
  reader filters on (`vp_id` / `status` / `round` / `recorded_at`) are lifted
  out for the index. Schema v8 moves every legacy column into the ledger once
  — the list shape and the older `{vp_id: verdict}` map shape alike — and the
  move is idempotent; `updated_at` is left alone.
  **What it buys.** `append_verdict` is one INSERT instead of a 24 MB
  re-encode, and "every VP's latest verdict" is an index scan instead of a
  decode of the whole history. Measured on a copy of the production snapshot,
  the append drops from 0.59–1.31 s to 0.005 s, and
  `GET /api/verification/{id}/progress` from 0.40 s to 0.26 s.
  **Nothing in the response changed** — same fields, same published OpenAPI
  shape.

- **A re-ensure that adopted a listener that does not answer now takes the
  port back and starts the service once more
  (`backend/verification_agent.py`).**
  On 2026-12-30 a production plan (the one dated 2026-12-14) failed four
  verification rounds in a row with
  `verification_stop_reason=service_preflight_failed`. The round log said,
  every single time: *the re-ensure of service 'api' was not adopted: the
  health URL http://127.0.0.1:8651/api/selection/strategies did not answer
  200*. What was on port 8651 was a **wedged orphan** uvicorn — `ppid=1`,
  started 2026-12-27, 49 threads blocked in a Python `RLock` wait and an
  event loop parked in `select`. It accepted TCP and never answered
  anything.
  **Why the framework kept it.** `service_manager.ensure_services` decides
  "stale" by mtime alone, and the project's newest source file was *older*
  than the listener — so `stale` was `False` and the manager took the
  **adopt** branch: `origin="adopted"`, `ready=True`, detail "adopted a
  live, fresh, matching listener". Adoption asks "is it our program" and
  "is it fresh"; it never asks "does it answer".
  **The loop.** The round asked the health URL, was refused, re-ensured,
  **adopted the same process again**, was refused again, and blocked the
  round. A re-ensure that only re-ensures can never recover from a listener
  that is there but does not answer.
  **The fix.** When the first re-ensure is rejected **and** the runtime it
  rejected came from an **adoption**, the round now reclaims that listener
  once and starts the service once more:
  - it fires only for `origin="adopted"` — a runtime the round itself
    started is the round's own business, and a failed runtime is nothing
    anybody can reclaim;
  - it never signals a listener a **live** round owns: the plan's ledger
    says which round started which pid, and the owner registry says which
    of those rounds is still running;
  - it signals through the one sanctioned path, `service_manager.kill_service`,
    with `caller="verification_agent.reensure_preflight_service"` and a
    reason on the record — SIGTERM, a short grace, then SIGKILL, because
    a wedged service can ignore SIGTERM (this one did);
  - it starts the service **once** more and puts the result through the
    **same** gates, so the round is restored only when the new instance
    really answers; and
  - it writes the kill decision to the round's own freshness event stream
    as `service_reensure_reclaimed_adopted`, with the service, the port,
    the pid and the signal.
  A re-ensure that ends in failure still says what the first attempt said
  **and** what the second one said.
- **A fast-lane import now estimates its file scope, and Python's own
  caches stop counting as undeclared writes (`backend/tasks_generator.py`,
  `backend/agent.py`).**
  `POST /api/plan/import` skipped the file-scope estimate the generated
  lane runs first, so a fast-lane task list was written under no scope
  map at all: its `files_to_modify` was never checked against one, and
  the model was never told that the files a task *produces* (renders,
  exported models, reports, new test files) belong in `files_to_modify`.
  The import door now asks the same estimate and carries the same rules;
  `scopes=None` keeps the prompt byte-for-byte what it was. The estimate
  and the constraint now say that runtime-created outputs belong in
  `files_to_modify` (a directory claim is allowed). And the
  undeclared-write gate now counts `__pycache__/`, `.pytest_cache/`,
  `.benchmarks/`, `.mypy_cache/`, `.ruff_cache/` path segments and
  `.pyc`/`.pyo` suffixes as runtime artifacts — running the test suite
  is not a task writing files.

- **The scheduler panel no longer contradicts itself
  (`backend/server.py`, `backend/routes/scheduler.py`,
  `backend/routes/verification.py`, `backend/notifications/cards.py`,
  `backend/plan_scheduler/fleet.py`).**
  Four things on one card disagreed with each other:
  - **「并行 Agent 0」 while the judge was working.** The load counted
    tasks and verification points, and the round's own model steps (the
    judgment, the merge audit, the plan generation) are neither — so the
    one sub-agent that was really busy was the one the number could not
    see. A round in a model step now carries one point of load, and
    only while no verification point is in flight (the points in flight
    are counted already — counting them twice is how a panel invents
    agents). The label the number travels with says so too.
  - **Two clocks for one plan.** The status header showed the
    execution block's own duration (「2m 4s」) while the phase row
    beside it showed the plan clock (「已运行 1 小时 19 分」). Both now
    read the plan clock the status payload already carries
    (`progress_view.runtime`) — one measurement, two places, and no
    second clock to drift.
  - **「⚖️ 正在复核验证结论 `[-]`」.** The judgment heartbeat belongs to
    the round, and the round log writes `"-"` for it; `"-"` is not a
    verification point's id, so the label named a point that does not
    exist and the operator went looking for a `VP-`. It reads as "no
    point" now, and the label says only what it can stand behind.
  - **「📜 最近完成的 VP」 listed the last three, not the three most
    recent.** The completed list carries the verdict table's write
    order — a contract other consumers own — so "the last three" is not
    "the three most recently judged" (a live round showed 07:00, 07:08
    and 07:19 while its newest verdicts were 08:26, 08:31 and 09:45).
    The three rows are now the three most recent **verdicts**
    (`verdict_recorded_at`), and an entry with no timestamp goes last,
    in the order it came in.

- **A plan that has ended is not still verifying, and its clock stops
  (`backend/plan_state.py`, `backend/state_authority.py`,
  `backend/plan_status.py`, `backend/routes/verification.py`,
  `backend/routes/plans.py`).**
  On 2026-12-27 two live plans carried one shape: the phase said
  `failed` — the executor's provider chain had failed at 18:52 — and
  the `plan_verification` row still said `running`, from a round that
  was long gone. Every reader that repeated that row reported a
  verification that was not there, and the plan's duration kept
  growing for as long as anybody polled it, so the number on the card
  stopped meaning anything.
  **The write side closes the row, in the same transaction as the
  phase.** Every path that writes a terminal phase goes through one
  door — the state authority — and that door now closes a verification
  row that still claims a live round: the verdict and the phase land
  together or not at all, which is what the ending of a stage has
  always promised. A plan that ended in failure closes its round as
  `failed`; a plan that was stopped or put away closes it as
  `loop_stopped`; the reason says which (`plan_failed`, `plan_stopped`,
  `plan_archived`). The rule is closed in three places on purpose: a
  transition that is not an ending (a re-queue, a move into the
  verification sub-machine) closes nothing, a row that already carries
  a verdict is left exactly as it is (the verification's own writers
  own that verdict), and a round that is still in flight is never
  closed by somebody else.
  **The read side fixes the rows that are already stale on disk,**
  without writing to the database: a plan in a terminal phase reports
  the verdict its row should have carried — in the status endpoint's
  top-level fields, in the nested `verification` section and in the
  summary's `state.verification` block. The two sides use one rule, so
  a read and a write cannot answer differently about one plan.
  **And the clock stops.** `progress_view.runtime.elapsed_sec` is
  measured against the moment the plan ended — the routing row's own
  last-write stamp, carried by the snapshot as `terminal_at` — so a
  plan that died two days ago reports the duration it took instead of
  the time since the operator last looked at it. A plan that is still
  in play keeps counting, exactly as before.
- **A plan that stops or finishes edits the card it already has; only a
  plan that is started AGAIN gets a new card
  (`backend/notifications/feishu_notifier.py`).**
  On 2026-12-27 the operator, looking at the chat: *"如果说某个plan停止了，
  它也会弹个新卡片。但是我不太希望它弹个新卡片。但如果它重新启动了，我倒
  希望它弹个新卡片。这样的话就可以保证我在最下面就可以刷到正在运行的plan"*
  — a plan that stops popped a NEW card, and the operator did not want
  that; but a plan that is started again should pop one, so that the
  plan that is RUNNING is the one at the bottom of the chat.
  A terminal phase used to **rotate** the card: the persisted message
  ids were cleared, so the next push took the "no message id yet"
  branch and sent a fresh message at the bottom of the chat.
  **A terminal phase no longer rotates anything.** It records the
  ending (`last_terminal_phase`), and the card that is already in the
  chat is edited in place with the terminal state (`update_message`,
  and the Telegram mirror edits the message it already has). The card
  keeps the place it has, and the chat gets no second card.
  **Only a restart earns a new card.** The record of the ending is
  what tells the two apart: the exec watch sees a changed
  `started_at` and rotates the card only when the previous run really
  ENDED (`completed` / `failed` / `stopped` / `postprocess_failed` /
  `archived`) — a repair round after `verification_failed` is the same
  work continuing, so it keeps the card.
  **A terminal card is no longer swallowed by the throttle.** The
  rotation used to be a bypass, and it is not any more, so a terminal
  update that lands inside the min-interval window is **deferred**
  (`pending_kinds` / `pending_phase`) and delivered on a later tick —
  it is never dropped, and what is delivered is an edit of the card
  that is already there, not a second card.

- **The card names the merge audit while the merge audit is running
  (`backend/verification_agent.py`, `backend/routes/verification.py`).**
  On 2026-12-27 a HITL plan's verification round sat in the merge audit
  for fifteen minutes — twelve merges handed to the model, one at a
  time, two minutes to forty minutes each — and the card said
  「📋 正在编排本轮验证点」 for the whole of it. The operator asked
  whether the plan was stuck. It was not: it was doing the most
  expensive thing a round does, and the card could not say so.
  The round log recorded that the merge audit had PASSED but never that
  it had STARTED, so the reader had nothing to name. The card fell back
  to the only label it had, and that label says the round is planning
  its verification points.
  **The audit now says it started** (`merge_audit_started`), and it
  says it *before* it asks the model — the asking is the slow part, so
  an event written afterwards would name a window that is already over.
  The event carries the merge (`merge_sha`) and how much of it is under
  review (`flagged_count`), and not the file list: the round log is
  rotated and polled, and a list of every path would be read by every
  reader.
  The progress endpoint reads that event out of the **same single pass**
  over the same round log it already makes — no second parse of a log
  that reaches tens of megabytes — and names the step:
  「🔎 正在合并审计」, with the merge's short sha and the number of
  files under review.
  **Only the merges that cost model time are announced.** A merge whose
  result is one of its two sides, a merge already reviewed at this head,
  and a merge whose files have not changed since the last verdict write
  no event at all — there is no audit running, so the card must not
  claim one is.

- **An execution that ended is not an executor that is temporarily idle
  (`backend/execution_logger.py`, `backend/notifications/cards.py`).**
  A card that reads 「⏸ 执行器暂时空闲（刚完成上一单元）」 is describing the
  gap BETWEEN two units of work — the refiner rewrote the task list, the
  executor has not picked up the next unit yet, and the next unit will
  come. A run's terminal event is not that gap: nothing follows it until
  a new run starts. The two were reported under one kind, so a finished
  run rendered the handoff wording, and the clock that goes with it
  started at the terminal event and was never stopped — the card claimed
  an executor that had been waiting for its next unit for as long as the
  card had been up.
  **The terminal events have their own kind now** (`ended`), and a
  finished run renders no activity line at all: there is no current task
  to name, and the execution progress bar already says the run finished.
  The handoff is untouched — the gap between two units of ONE run is
  still a real gap, and the card still says "temporarily idle", with the
  clock that tells the operator how long it has been waiting.
  `current_activity` keeps its shape (`kind`, `started_at`, `task_id`,
  `event`, `detail`), so the status endpoint reads it as it always did;
  the notifier's watch fingerprint moves when a run ends, which is what
  replaces the card that carried the wrong wording.
- **A verification point reads as "running" only while it runs in the
  current round (`backend/routes/verification.py`).**
  On 2026-12-27 the operator found a card whose "current verification
  points" list named a point that had not run for days — and another
  card naming twenty-one of them, while the round that was running at
  that moment had not started a single verification point.  The running
  set was built from a scan of **every** round log the plan ever wrote:
  a point that had ever produced a `vp_start` and whose current verdict
  was not PASSED / FAILED / SKIPPED read as running for the rest of the
  plan's life.  A DEFERRED verdict lands in no terminal bucket, so a
  point deferred after an earlier round was a point that showed as
  running forever.
  The running set is now the **current round's**: the points that have a
  `vp_start` and no `vp_complete` in the newest round's log — what
  `_read_latest_round_state` already reads.  A point that started in an
  earlier round is pending again, and `counts.in_progress` counts only
  what is really in flight.
  The stale set had a second effect: `_verification_round_activity`
  answers "nothing" when it is handed a running set, so one stale id
  blanked the round's sub-step and the card fell back to a bare
  "verification in progress" that named nothing at all.  With the stale
  ids gone the sub-step is nameable again — it is the `activity` field
  of the same payload.
  The rotation is still read: a `vp_start` the log rotation moved into
  the round's copy is still a running verification point.
- **The scheduler panel's snapshot stamp reads on the operator's clock
  (`frontend/app.js`,
  `frontend-dom/tests/dom/scheduler-snapshot-clock.test.mjs`).**
  On 2026-12-27 the operator pointed at the 「快照」 stamp in the
  scheduler view's corner: it read `2026-12-27T09:48:55Z` — the
  server's UTC stamp, verbatim — eight hours behind the wall clock of
  every reader east of Greenwich. The server writes UTC (the wire
  format is UTC everywhere), but the person reading the panel reads
  **their own** clock, and a raw stamp makes them do the arithmetic
  themselves before they can believe it.
  The stamp is now drawn by `schedulerLocalTime()` — the **same** helper
  that draws the finishing row's time — so the two corners of the panel
  say the same kind of fact in the same way. The value on the wire does
  not change: `generated_at` is still UTC ISO-8601, and only the
  display is converted.
  **An unreadable stamp is a dash, never the raw string.** The raw
  string of a stamp that cannot be parsed is a time in no timezone at
  all, and a dash says 「the server did not say」 without pretending
  otherwise.
  The contract is pinned twice.
  `frontend-dom/tests/dom/scheduler-snapshot-clock.test.mjs` reads the
  stamp the panel draws, with the reader's timezone pinned, so the test
  proves the conversion on a runner whose own clock is UTC.
  `backend/tests/e2e/plan_scheduler/test_scheduler_operator_e2e.py` took
  the panel's moment off the panel's own text, which is a local reading
  now and not a stamp it could parse; it takes the moment from the
  model the panel was fed instead — the very stamp the panel drew, in
  UTC.

- **The scheduler's read model and the plan's detail are no longer
  rebuilt by every poll that arrives while the state moves on
  (`backend/routes/scheduler.py`, `frontend/app.js`,
  `frontend/index.html`).**
  On 2026-12-26 the operator opened the detail page of a running plan and
  it took tens of seconds to come up. The read model's cache used to throw
  its document away whenever the fingerprint of the state database had
  moved on — and that fingerprint moves **every second** while a
  verification round is running, because the database is one for the whole
  installation and the round writes to it for *every* plan. So every poll
  found a "changed" state and rebuilt the whole read model **in its own
  request thread**: six tabs polling every five seconds were six rebuilds
  at once (30-70 seconds each on a loaded machine), the 40-token thread
  pool filled up with requests that were all computing the same document,
  and the plan's status, the plan's detail and even `/health` queued
  behind them.
  **Freshness is now the age of the document alone.** Inside the TTL the
  document goes out as it is; past the TTL it goes out **at once** and one
  background thread rebuilds it — the stale-while-revalidate answer the
  cache already had. The write-after-read guarantee does not depend on the
  fingerprint: every write path drops the cached document, so the read
  after a write finds nothing to hand out and rebuilds it — the write is
  visible in the very next read.
  The plan's detail follows the same rule: an answer whose plan moved on
  is handed out on the strength of its **age**, and is rebuilt behind the
  request once it has gone stale.
  **The panel's poll does not pile up either.** `refreshScheduler()` now
  skips a tick that arrives while the last one is still running: the tick
  that is running paints when it lands, and a second read on top of it
  only adds a request that lands after the one in flight.

- **A provider that refuses a continued session no longer throws the
  session away (`backend/coding_tool.py`).**
  On 2026-12-24 a repair round was continuing its session, the provider
  answered `429` (the plan's usage cap), the machinery **did** switch
  provider — and opened a **brand-new session** on the way. The context
  was dropped on the way to the provider that could have served it.
  The cause was one catch-all: `_resume_or_fresh_session` turned *every*
  failed resume into "the resume did not work" and answered it with a
  fresh session and the whole prompt re-sent. The provider-fallback
  handlers one level up already knew the right answer — they exclude the
  provider that refused and re-dispatch with the **same session id** —
  but the catch-all got there first.
  A failure that is about the **provider** (a capacity refusal, a quota
  refusal, a rate limit, a 5xx) is no longer answered with a new
  session: it is raised, and the next provider in the chain is asked to
  `--resume` the id the failed attempt was using. The chain keeps going
  while providers refuse, still on that one session, and the refusal
  reaches the caller only when the chain has no provider left.
  A failure that is about the **session** (the transcript is gone, the id
  is one the CLI has never heard of, the session was pruned) still
  degrades to a fresh session with the task book — no other provider has
  that conversation either. The judgement is the repository's own
  classification (`is_capacity_error`, `_classify_provider_failure`, in
  the new `_resume_failure_is_provider_side`), so "is this the
  provider's fault?" has one answer and not two.

- **A finished plan no longer gets a second card that says it failed
  (`backend/routes/plans.py`, `backend/plan_status.py`,
  `backend/notifications/cards.py`).**
  On 2026-12-24 a plan that had just passed its verification round was
  announced twice: 「✅ 验证通过」 and, seconds later, 「❌ 失败」 — while
  the plan was finished and its verdict was PASSED. The counts the card
  reads were the cause. `GET /api/plan/{id}/summary` counted tasks into
  five buckets — `completed` / `failed` / `pending` / `in_progress` — and
  `skipped` was **not** one of them, so a task that was deliberately NOT
  run entered no bucket at all while still being counted in `total`. The
  card's terminal branch asks "is `completed + failed + skipped` at least
  `total`?", and the answer was "no" — which is the failure label.
  **`skipped` is a bucket of its own now**, and `total` is the number of
  tasks that were counted.
  The same endpoint also counted rows the plan will never run
  (`superseded` — the work was handed to other tasks; `voided` — the
  premise was revoked) as if they were work: no bucket, but still part of
  `total`, which is how a plan read as "149/150 done". They are out of
  `total` now — the rule the status endpoint has always applied — so the
  two endpoints cannot answer differently about the same plan again. The
  counting is one function (`plan_status.count_task_statuses`) that both
  endpoints call.
  The card's own drop of dead ledger rows
  (`cards.drop_terminal_db_orphans`) was corrected with it: a row the
  counts never carried is not subtracted from `total` a second time,
  which had put the total below the number of rows the counts described.

- **One ending now costs one card
  (`backend/notifications/feishu_notifier.py`).**
  A plan that passes its verification round and has no finishing stage is
  written `verification_passed` and then `completed` — and both are
  terminal phases, so the card rotated twice and the operator got two
  fresh cards for one ending. `verification_passed` is a **stage** of the
  run ending (the same reason it is deliberately absent from
  `RUN_ENDED_PHASES`); `completed` is the run ending. When a plan goes
  straight from one to the other they are ONE ending: the message ids are
  kept and the card at the bottom of the chat is edited in place instead
  of a second card being posted. A plan **with** a finishing stage is
  unaffected — it passes through `post_processing`, which is not a
  terminal phase and clears the recorded ending, so its `completed` is a
  new ending and still gets its own card.

- **A finished plan can no longer be requeued by recovery or re-opened by
  accident (`backend/verification_loop.py`, `backend/routes/verification.py`,
  `backend/server.py`).**
  Startup recovery now reads the plan phase before requeueing a shutdown
  checkpoint and fails closed when the phase is unreadable; only
  `verification_running` / `verification_repairing` / `verification_rerunning`
  / `queued` may be requeued, and terminal plans are no longer loaded back as
  recovered running rows. When a phase lands on `completed`, a still-running
  `plan_verification` row is settled to its terminal verdict instead of
  remaining live. `reset_rounds` and `start` now answer 409 `plan_completed`
  for `completed` and `archived` plans unless the request explicitly sends
  `reopen_completed=true`; the unconditional `completed` source phase is gone
  from both admission and the routing CAS.

- **The cross-round handover no longer throws away the rounds it needs
  (`backend/routes/verification.py`).**
  The Feishu card read 「复用判断：复用 0 条」 on every round, and every
  verification point was dispatched again. The cause was in the **handover**,
  not in the reuse judgement: `routes.verification._write_worker_resume_verdicts`
  dropped every verdict whose round number was **greater** than the current
  round's, on the assumption that a later round cannot be an earlier
  conclusion.
  That assumption breaks once the round counter is reset. `reset_rounds` sends
  the counter back to 1 while rounds 2, 3 and 4 are still on disk — so their
  conclusions *are* earlier conclusions, and their round numbers being
  larger only says the counter was reset. On 2026-12-24 the content-hub plan
  ran exactly that shape: `reuse_preflight_judged` reported
  `round=1, prev_round=0, counts={total: 50, reused: 0, rerun: 50}`, every
  point judged `no_previous_round`, while `plan_verification.verdicts` held
  243 verdicts across rounds 1–4 (42 PASSED in each of rounds 3 and 4). The
  handover had dropped rounds 2, 3 and 4 on the way to the worker, so the
  worker's cross-round history was empty and the executor's round-scoped
  table held only the current round.
  The executor's own candidate list has been "**every round other than the
  current one**, highest round first" since the 2026-12-23 fix — the
  handover now matches it. A verdict whose round cannot be read is still
  skipped (it cannot be attributed to a round), the current round's own
  verdicts are still withheld from a fresh round and still handed over on a
  resume, and every other round — smaller **or** larger — is handed over with
  its original round stamp and the latest verdict per verification point
  within that round.

- **The plan page's verification progress says what the card says
  (`frontend/app.js`, `frontend/index.html`).**
  On 2026-12-22 the operator reported that the page's progress was less
  complete than the Feishu card's: the page showed a three-badge strip
  and ninety-one verification points whose icon was the same dot for
  every one of them, while the card showed the round, the VP in flight,
  the progress bar with its counts, the parallel verification list, the
  recently finished VPs and the reuse judgement.
  **The page now draws the card's own block** — the `verification`
  section of the plan's detail document, which the same builder
  produces for the Feishu card — instead of writing a progress bar of
  its own. One wording for 「总进度」, and it is the card's.
  **Every verification point now draws the icon its round gave it**
  (completed → ✅, running → 🔄, failed → ❌, skipped → ⏭, pending → ⏳):
  the point list is the plan's own definition and the status belongs to
  the round, so the two are joined by id.

- **A count that ends in a zero digit is a count, not a zero
  (`backend/notifications/cards.py`).**
  On 2026-12-22 the operator reported that the Feishu card and the
  scheduler page disagreed about a running verification round: the page
  said how many verification points had passed, and the card said
  nothing about it. The card's progress bars dropped every chip whose
  last character was "0" — so a count of 70 rendered **no** completed
  count at all, and a count of 30 in flight rendered no in-flight count
  either. The filter now asks the COUNT: a real zero is still hidden
  (`⏭0` and `📋0` never appear), and a count that merely ends in a zero
  digit (10, 20, 30, 70, 80 …) is shown. **The card and the page read
  the same builder**, so this is one same-source fix: the two surfaces
  cannot disagree about a count any more.

- **The card follows a verification round instead of waiting five
  minutes for it (`backend/notifications/feishu_notifier.py`).**
  On 2026-12-22 the same round showed the other half of the gap: the
  page counted the verification points as they passed, and the card
  caught up minutes later. The notifier's only progress watch watched
  the EXECUTOR's state, so while a verification round ran — executor
  idle, round judging verdicts and running verification points — that
  state did not move, no refresh was scheduled, and the card kept
  whatever the round last painted until the stale watchdog repainted it
  five minutes later. **A new watch polls the round's own progress**
  (`/api/verification/{id}/progress` — the payload the card is built
  from) and schedules a refresh when it moves, so the card's latency is
  bounded by the notifier's min-interval (60 s) instead of the stale
  watchdog's five minutes. Same-source fix again: the watch reads the
  endpoint the card renders, so the card cannot show a round the
  endpoint has already moved past.

- **The scheduler's read path stopped reading the same state again and again
  (`backend/process_ledger.py`, `backend/plan_scheduler/engine.py`,
  `backend/plan_scheduler/capacity.py`, `backend/routes/scheduler.py`,
  `backend/routes/verification.py`,
  `backend/state_machine/repositories/verification_repository.py`,
  `backend/server.py`).**
  On 2026-12-19 the panel's poll outran the answer it was waiting for: the
  process ledger of the largest plans was 45MB and every read of it parsed
  the whole file, one snapshot read the plan facts three times (and once more
  per waiting plan), `/api/scheduler/state` rebuilt its document in the
  request that found it stale (12–57s), and `/api/plans` was cached for two
  seconds while the sidebar polls every thirty — so the sidebar never saw a
  hit.
  **The ledger's fold is now carried forward** instead of recomputed: only
  the bytes appended since the last read are read, and a ledger that was
  rewritten rather than appended to is read again from the beginning. **One
  snapshot reads the plan facts once** and hands the answer to the count, the
  running view and the line. **A stale read model is handed out at once** and
  a thread of its own rebuilds it, while a state that has *moved on* is
  still rebuilt by the request that found it — so a write is visible in the
  very next read. **`/api/plans` is cached for the sidebar's own poll
  period**, and `/api/scheduler/plan/{id}/detail` is cached too. **The
  verification progress reads its row once** and carries the round-log scan
  forward as long as the logs have not moved.
  Measured on a 48MB ledger: the whole-file fold took 1.22s per read; the
  carried-forward fold takes 1.5ms, and 2.4ms after an append (490 bytes
  read instead of 48MB).

- **The quota resume only listens to the providers the routing table
  names, and a quota verdict now says what each provider's meter said
  (`backend/provider_routing.py`, `backend/quota_resume.py`,
  `backend/provider_order.py`, `backend/capacity_wait.py`,
  `backend/coding_tool.py`, `backend/verification_worker.py`,
  `backend/verification_loop.py`, `backend/routes/verification.py`,
  `backend/agent.py`, `backend/quota_watchdog.py`).**
  On 2026-12-19 the MiniMax verification plan spent the night parked
  for quota → revived → hitting the wall again, roughly every twenty-five
  seconds, until the window finally closed for real.
  **The resume was asking the whole machine.** The sweep's question is
  "is the quota window open again?", and it judged that against the
  **entire** quota map — which is what CC Switch's `/api/usage` returns,
  and which covers every provider on the box, not this product's fleet.
  DeepSeek, Kimi and Zhipu are in that payload and are in **no** tier of
  `provider_routing.yaml`, so they are never exhausted, so the window
  always reads as open, so a parked plan is revived straight back into
  the wall it had just hit. The routing table is an allowlist, so a
  provider it does not name is not evidence about our quota either way.
  `provider_routing.routed_provider_names()` now answers "who does the
  table name?" — the union over **every** tier, not only the tiers a
  scene happens to reference — and `quota_resume.quota_recovered()`
  counts only those providers' readings. A deployment with **no**
  routing table dispatches without tier limits, so the whole map really
  is its fleet: there the old whole-map answer stands, and the sweep
  says out loud that it fell back. An empty answer never means "never
  recover" — that would strand every parked plan forever.
  **The verdict could not be explained afterwards.** A quota exhaustion
  carried the provider **names** and the length of the wait, and nothing
  else: whether the second provider was empty too was a question nobody
  could answer once the fact was written. `provider_order.quota_reading_snapshot()`
  now builds one JSON-safe row per provider — exhausted, remaining
  percentage, the tier that tripped the gate, the reset moment, whether
  there was a meter at all — and those rows travel with the verdict: on
  the typed signal, on the `verification_round_quota_exhausted` fact,
  on the verification park line, on the agent's `waiting_for_quota`
  marker, and on the quota watchdog's own probe event, where the raw
  readings are still legible before a verdict narrows them down. They
  also **cross the process boundary**: the child cannot raise an
  exception in the parent, so it says so with a fact and the parent
  rebuilds the typed signal from that fact — and a rebuild that dropped
  the readings would park the round with the evidence gone, which is
  the gap the incident actually left open.
- **The liveness probes answer while the workers are busy, and the
  scheduler's read model is built once
  (`backend/server.py`, `backend/routes/scheduler.py`).**
  On 2026-12-18 the backend on `:8000` stopped answering for an hour and
  three quarters. The operator's panel polls `GET /api/scheduler/state`
  every five seconds, and every poll rebuilt the whole read model from
  scratch — the engine's snapshot walks the plan table, reads every live
  plan's verification progress and parses the process ledger. One
  snapshot took longer than the poll period, so the polls piled up: 37
  worker threads were inside the read model at the same moment, each
  computing **the same** document, and the 40 tokens of the thread pool
  Starlette hands to a synchronous handler were all taken. `/health` is a
  synchronous handler, so it was queued behind them — the one endpoint
  that says whether the process is alive could not be answered while the
  process was demonstrably alive.
  Two changes end that. `/health` and `/api/health` are `async def` now,
  so they need no thread at all and answer even while every worker is
  busy; the answer they give is unchanged. And `GET /api/scheduler/state`
  keeps its read model for five seconds — the panel's own poll period —
  and only **one** request rebuilds it when it has gone stale: the
  others are handed the document that is already there and are not made
  to wait for the new one, while a request that arrives while the
  rebuild is running waits for it and is handed **its** result rather
  than starting a second one. The read model is a function of the state,
  and the state lives in the state database, so the database is part of
  the cache key: a write that changes the state is visible to the next
  read at once, and the write paths themselves (a promotion, a phase
  that moved, a decision that was asked or answered) drop the cached
  read model. The answer is the same document, with the same keys and
  the same values; only the number of times it is computed changes. The
  new `backend/tests/api/test_health_endpoint_async.py` and
  `backend/tests/api/plan_scheduler/test_scheduler_state_cache.py` pin
  all of it: the probes answering with every thread token taken, twelve
  concurrent requests building one read model, a stale document handed
  out without waiting for the new one, and a write visible to the next
  read.
- **A stuck verification round now says where it is stuck
  (`backend/verification_round_stage.py`, `backend/verification_loop.py`).**
  A round's parent holds a waiter claim for as long as it waits for the
  round, and the watchdog's delegated branch reads that claim as "the
  parent is judging this round" and stays quiet — by design, because the
  ending belongs to the parent. The consequence is that a parent parked
  inside the round is invisible: nothing says which step it is on, and
  nothing says where its threads are. The new module records the round's
  current step as it goes — a stage name, the moment the step was
  entered, the owning pid — in a sidecar next to the plan
  (`.verification_round_stage.json`, written atomically) and in an
  in-memory registry. The round's steps are marked in
  `backend/routes/verification.py` (spawn → wait for the worker → record
  its exit → pump the facts → apply the verdicts → apply the progress →
  apply the results → release the sandbox → release the claim) and the
  loop's post-dispatch segment is marked in `backend/verification_loop.py`
  (the blocked-round checks → the wait for an open decision → the failure
  history reconciliation → the cycle-condition judgment). Each applied
  verdict is marked on its own, so a stall on the third verdict of ten is
  a stall on that verdict rather than on the loop. The heartbeat tick
  (`backend/server.py`) now asks the registry whether a stage has gone
  unmoved for longer than the threshold (900 seconds by default,
  `PDT_VERIFICATION_STAGE_STALL_SECONDS` to override); when one has, it
  warns and dumps **every** thread's stack to
  `<plan_dir>/logs/verification_stage_stuck_<timestamp>.txt` beside the
  plan. The waiting-for-a-human stage is exempt — that wait is supposed
  to last. Nothing here judges anything: the watchdog's ladder, the
  waiter claim and the round's own verdict are untouched, and the stage
  marks never raise — a sidecar that cannot be written does not stop the
  round it describes. The new
  `backend/tests/unit/test_verification_round_stage.py` pins the stage
  order, the per-verdict clock, the once-only stall report and the
  thread dump.
- **A SIGTERM now ends the backend in a bounded, ordered way: the drain
  is bounded, the shutdown checkpoint is written before the drain, and
  the in-flight handler threads are waited for (`backend/server.py`).**
  On 2026-12-16 a restart of the backend on `:8000` parked in uvicorn's
  `INFO: Waiting for connections to close. (CTRL+C to force quit)` and
  never reached `[server_lifecycle] shutdown begin` — so the lifespan's
  `finally` never ran, no shutdown checkpoint was written, and the
  supervisor's SIGKILL was what ended the process. Three facts held that
  hang together: `uvicorn.Config` was built without
  `timeout_graceful_shutdown`, so uvicorn waited for the open connections
  for ever (the Feishu notifier's HTTP self-call holds one); the
  checkpoint was written by the lifespan's `finally`, which uvicorn only
  reaches *after* the drain — so the drain was exactly the artefact the
  checkpoint cost; and every route handler is a synchronous `def`, so
  FastAPI runs it in a worker thread, and uvicorn's timeout cancels the
  request task while the handler keeps running — the `CancelledError` is
  raised in the awaiting task, not in the thread, so the cleanup used to
  run next to a handler that was still writing. The drain is now bounded
  (`GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS`), the checkpoint pass runs **first**
  from the new `_PdtServer` subclass — the resume points are on disk
  before the first byte of the drain — and the in-flight handler threads
  are counted *in the worker thread* and waited for (bounded by
  `HANDLER_SETTLE_TIMEOUT_SECONDS`) before the shutdown tears anything
  down. The new `backend/tests/unit/test_shutdown_ordering.py` pins all
  three, including that a cancelled request task does not count its
  handler out.
- **The notifier no longer calls this backend's own API over HTTP
  (`backend/notifications/plan_dir_resolver.py`).** The four fetches the
  notification worker uses to read plan state — `fetch_plan_status`,
  `fetch_summary`, `fetch_execution_progress` and
  `fetch_verification_progress` — asked `http://127.0.0.1:8000` for the
  answer and got it back over a socket: one daemon calling itself, on a
  request that queued behind the very work the notifier was reporting on.
  On 2026-12-16 a :8000 restart left uvicorn waiting on `Waiting for
  connections to close.` for requests the notifier had opened against the
  process it was running inside. The four now call the handler that
  serves the same body **in this process** — no socket, no queue, nothing
  for a shutdown to wait on. The contract the callers see is unchanged (a
  readable plan gives the handler's dict; "no such plan", "not started
  yet", any non-200 and any failure give `None`, and nothing is ever
  raised), and the `base_url` argument is still accepted, so no call site
  had to change. `backend/tests/unit/notifications/test_plan_dir_resolver_in_process.py`
  pins the answers against the real handlers, and
  `backend/tests/unit/test_notifier_satisfies_request_guard.py` — which
  used to pin the opposite contract (the notifier had to satisfy the
  request guard, because it was a client of the guarded `/api/*` surface)
  — now pins that the notifier opens no socket at all.

- **A verification attempt no longer hangs when a worker thread's
  result is lost on its way back to the event loop
  (`backend/verification_subagent.py`).** `asyncio.to_thread` hands a
  worker's outcome back through `call_soon_threadsafe`; when that
  wake-up is lost, the awaiting task sits on the work clock (~13
  minutes) instead of failing — which is the shape the 2026-12-14 CI
  run showed as a 60-second pytest timeout in `Unit tests (root-4)`.
  The outcome is now parked in a plain future the event loop polls on
  its own timer, so a lost wake-up costs one poll interval instead of
  the whole budget; `StopIteration` / `GeneratorExit` are normalised to
  `RuntimeError`, and a worker that dies without leaving an outcome
  also resolves with an error rather than polling for ever. The new
  `backend/tests/unit/test_worker_result_delivery.py` pins all three,
  with `asyncio.to_thread` as the control that must still time out
  under the same broken wake-up.

- **The watchdog no longer concludes a verification round the parent is
  waiting for, and a refused repair dispatch is no longer read as a
  terminal exit (`backend/verification_loop.py`).** On 2026-12-16 a plan
  ended with `phase=completed` while its verification status was `failed`
  and two repair tasks were still pending. The chain had two links: the
  watchdog's legacy pass reaped a delegated round the parent had claimed
  and was still asleep on — writing an ending that came from a report
  nobody had judged — and the repair dispatch that was then refused as
  stale left its outcome TERMINAL, so the caller read that refusal as a
  verdict and promoted the plan's `executing` phase to `completed`.
  `_lazy_check_verification` now asks the waiter claim before it reaps
  (the same rule the watcher tick already applied), and a stale-generation
  refusal marks its outcome `refused` — a refusal dispatched nothing and
  concluded nothing, so it must not read as a verdict. The new
  `backend/tests/unit/test_verification_reap_respects_waiter.py` drives
  both decisions through the watcher's own tick and the dispatcher's
  refusal.

- **One repair-generation failure asks one question, and a failed plan's
  review is no longer a decision anybody has to acknowledge
  (`backend/verification_loop.py`, `backend/verification/orchestrator.py`,
  `backend/failure_review.py`).**
  On 2026-12-22 a round whose repair-task generation came back
  unparseable asked **four** questions about that one reply: the
  orchestrator's content question (split by attribution, so a reply that
  named one point and also said something unattributable produced two),
  the loop's unusable-repair question, the loop's dead-end question and
  the loop's budget-exhausted question. All four offered the same four
  answers, and the operator was handed the same question four times in
  the same second. The four ask points are four **views of one event** —
  repair-task generation left content nobody could turn into a repair
  task — so the event now asks **once**: while that question is still
  open (`pending` / `paused`), the other views create no decision and
  send no message. The one question keeps what the four had between
  them: the model's own words (every fragment, attributed or not —
  nothing is dropped), the failed verification points that are pending
  repair, and the same four answers. The budget tail now carries the
  round the failing generation happened in, so "the same round" is a
  fact rather than a guess.
  **A failed plan's review is no longer a decision at all.** It used to
  be a pending `strict` decision with a single `ack` option and no
  deadline: it asked nobody to do anything, yet it put a
  「⏳ HITL 决策待处理 … 选项 1) ack」 on the panel, held the plan's
  schedule behind it, and — because answering a decision that is not a
  terminal record resumes the plan — restarted a plan that had already
  failed. The announcement now writes a **record** and nothing else: the
  `failure_review.json` sidecar still carries the problem and the
  suggestion, the plan's detail view and the read-only endpoint still
  show them, and there is no row in `plan_decisions`, no message, and
  nothing to answer.

### 判定语义变更
- **A gate in which every selected test had already passed is now a success,
  not a failure (`backend/pdt_test_outcome_plugin.py`,
  `backend/verification_ci_runner.py`).**
  pytest reports "no tests collected" with exit code 5 when a run collects
  nothing. That is still the right answer when the run really collected
  nothing — a selection that matches no test is a mistake, and it keeps
  being a mistake. **But a run in which every selected test had already
  passed on this tree did decide something**: the tests passed, on this tree,
  earlier, and the plan's ledger says so. Such a run now exits 0 and reads as
  PASSED instead of failing on a code that means "the gate decided nothing".
  **Only that code is rewritten.** A run that failed keeps its failure, a
  collection error keeps its error, and a run that selected nothing at all
  still exits 5 — so a gate cannot go green by selecting less, and a red gate
  stays red.
||||||| 3ccf7c87

- **The execution-time audit now judges the mechanical part itself
  (`backend/execution_audit_gates.py`, `backend/agent.py`).**
  Two audit steps used to be the only ones that spent a model, and both were
  fail-open — so a defect the model could not see was a defect that reached the
  repository. The rules that now run before the model are **judgement, not
  advice**: a file that does not parse, a test file that lost its tests, a binary
  artefact replaced by a text stub, a commit the answer claims and the repository
  does not have, and an answer that shows no work and hands the verification back
  to the user are refused **without the model being asked at all**.
  **What did not change:** the model still judges what only a model can judge —
  whether the change does what the spec asked, and whether the answer satisfies
  the spec. The rules judge the form (does it parse, does it collect, is the
  artefact intact, does the claim exist); the model judges the meaning.
  **The failure direction is stated, not implied.** A rule that fires blocks —
  the task goes back to `pending` and no checkpoint commit is written. A rule
  that cannot be evaluated does not block: no git, no baseline, a timeout, an
  unreadable file, and the task goes on exactly as it did before. The audit does
  not become a wall; it becomes the same answer, asked the same way, every time.
||||||| 307b493a
- **The cross-round reuse judgement no longer has a "shared surface"
  (`backend/verification_round_scope.py`, `backend/verification_executor.py`).**
  A change to `backend/prompts.py`, `backend/state_machine/`, the CI workflows
  or the test scripts used to refuse **every** conclusion in the round, no
  matter what that conclusion was about. That was a second criterion beside
  the scope criterion, and two criteria can answer "does this conclusion
  still hold?" differently. A verification point that judged something
  unrelated to `prompts.py` had no reason to be invalidated by it.
  **The judgement is now the scope, and only the scope**: reuse when the
  previous round's conclusion was `PASSED`, its scope is non-empty, and the
  changed files do not intersect that scope. The shared-surface list, the
  `shared_surface` reason word is gone, and so is the argument that carried
  the shared-surface hit; `may_reuse` and `covers_missing_reason` lost it.
- **A verification point's scope is the union of what it declared and what its
  evidence names (`backend/verification_executor.py`).**
  The reuse judgement read the **declared** scope (`covers_paths`) while the
  "is this conclusion still valid?" judgement read the **union** (declared ∪
  the paths the evidence names). One conclusion, two readings. Both now read
  `_verdict_scope_paths`, so the two answers cannot drift apart.
- **A directory is a valid scope again, and it is narrowed to the files the
  point actually names (`backend/verification_round_scope.py`,
  `backend/verification_agent.py`).**
  Since 2026-12-28 `covers_paths` accepted concrete files only: a directory
  entry was refused outright by the read side (`covers_missing:not_a_file`)
  and by the generation side. That made a directory scope **unusable** — and
  a directory scope is what a plan has when the point covers a slice of a
  directory rather than one file. A directory is legal now: it matches itself
  plus everything below it, and the new `narrow_covers_paths` replaces it
  with the concrete files the point's own text (`expected_result` / `title` /
  `description` / `evidence` / `reasons`) names, when it names any. When it
  names none, the point really does cover the whole directory and the
  directory entry stays. The generation side applies that narrowing before
  the plan is persisted.
- **The verification sub-agent now judges from a narrower reading of the tree
  (`backend/verification_subagent.py`, `backend/verification_split_llm.py`,
  `backend/verification_plan_translator.py`).**
  The verification sub-agent's five method templates, the plan translator's
  prompt and the split planner's prompt now carry the same 「效率要求」 as every
  other sub-agent: read only what the criterion needs, run only the tests the
  criterion needs, and prefer a deterministic check over a token-burning
  guess. The rule reaches the modules that produce the **evidence** a verdict
  rests on, so a verdict can now rest on a narrower slice of the tree than
  before.
  **What is judged does not change**: the criteria, the verdict shape, and the
  functions that decide PASS/FAIL are untouched, and the requirement itself
  says precision beats saving — the judge still decides.
- **A hard timeout no longer throws the attempt's work away
  (`backend/agent.py`, `backend/task_workspace.py`).**
  Every attempt works in a **private copy** of the project tree, and that copy was
  destroyed when the attempt ended. A task that hit the executor's one-hour hard
  wall-clock timeout therefore lost the whole hour: the next attempt of the same
  task started from the project's HEAD again and did the same work a second time.
  Two days of production runs hit that timeout 35 times, and not one of them had
  landed anything before it fired.
  **The copy is now committed before the retry, and the next attempt CONTINUES
  from it.** The commit lands in the copy — an independent repository of its own —
  so the project's history is never touched, and the copy is still destroyed when
  the task ends. The copy's baseline stays the one the *first* attempt started
  from, so the change set the continued attempt exports covers the first attempt's
  work and the second's: the hour the timed-out attempt spent reaches the project
  tree instead of being thrown away.
  A copy with nothing in it is not committed — an empty commit carries nothing —
  and it is not continued either: the next attempt gets a fresh copy of the
  project as it is NOW, which is a better baseline than a stale one. A copy that
  could not be committed but still holds the attempt's changes IS continued, and
  the run says so.
- **The executor no longer writes a line-numbered excerpt `FILE:` block back
  as if it were the whole file (`backend/agent.py`).**
  `parse_files_from_response`'s regex treats any `FILE: <path>` fenced block
  in a subagent's final reply as the file's complete contents, with no
  content check before the write. A repair subagent first edited the files
  correctly with its edit tool, then followed the executor prompt and emitted
  `FILE:` blocks whose bodies were not the file but the tool's own
  `(line N) …` line-numbered view (4 lines / 1 line). The executor wrote
  those bodies over the files: `STATE.md` went from 278 lines to 1,
  `critique.md` from 490 lines to 4, and the truncation rode along in the
  delivery commit.
  **A block whose every non-blank line starts with `(line N)` is now skipped**
  (`file_write_content_rejected`); ordinary full-file blocks and the existing
  path guard are untouched.
- **The verification-plan prompts now carry five criteria-writing rules
  (`backend/prompts.py`, `backend/verification_plan_delta.py`).**
  A verification point's criteria are the lines in `expected_result` that the
  executor and the judge check one by one. Three writing habits kept
  producing false defects: a criterion repeating a metric in its pre-ruling
  wording while a sibling VP already carries the post-ruling one
  (top/left/right gating, bottom arc report-only) — two criteria in one plan
  contradicting each other; a criterion anchored on a line number
  (`STATE.md:80`) that drifts to 75-76 as soon as the file changes; and
  "consistent with the implementation" with neither an authoritative source
  nor an expected value. Five of the six human-in-the-loop decisions on one
  plan between 2026-12-31 and 2027-01-01 came from stale or
  self-contradictory criteria.
  **The prompts now spell out five rules**: write only the currently
  effective ruling (new ruling first, cite it; one wording for every VP),
  criteria must not contradict each other, gating and informational items are
  written separately, no drifting anchors (line numbers, docstring wording),
  and "consistent with X" must name the authoritative source X and the
  expected value. Both the plan generator (`VERIFICATION_PLAN_SYSTEM_PROMPT`)
  and the delta prompt that adds new criteria (`DELTA_SYSTEM_PROMPT`) carry
  them.

- **A cross-round reuse is now backed by the content of the files it covers,
  not only by the commit range (`backend/verification_scope_fingerprint.py`,
  `backend/verification_executor.py`).**
  "It was all verified before; this round only confirms that nothing
  changed" — the old criterion answered that with the **commit range** (the
  diff between two commits plus the dirty files). That says *which files were
  touched*, not *whether the bytes are the same*.
  A conclusion now carries the **content fingerprint** of the files it
  covers (`scope_digests`: one sha256 per file), stamped when the verdict is
  recorded, and the reuse judgement compares the tree as it stands now
  against that fingerprint. The file is gone → not reused; the bytes differ
  → not reused; the scope changed → not comparable. Every refusal carries a
  **named reason** (`scope_fingerprint_missing` /
  `scope_fingerprint_not_comparable` /
  `scope_fingerprint_file_missing:<path>` /
  `scope_fingerprint_changed:<path>`), readable from
  `VerificationExecutor.scope_fingerprint_reasons()`.
  **The definition is checked too.** A cross-round reuse used to ignore the
  definition fingerprint: a plan that rewrote a criterion kept the id and
  inherited the old conclusion. It does not any more (`definition_changed`).
  **Old conclusions are checked, not waved through.** A conclusion written
  before this field existed carries no fingerprint — but it carries the
  `head_sha` of the tree it was judged on, and that tree's content can
  still be read, so the fingerprint is **rebuilt** from it. A conclusion
  with neither is not comparable and is not reused.

- **A criterion the framework can decide is no longer judged by a model
  (`backend/verification_repo_check_runner.py`,
  `backend/verification_subagent.py`, `backend/verification_agent.py`,
  `backend/prompts.py`, `backend/verification_mechanical_criteria.py`).**
  The verdict of a verification point used to be "whatever the sub-agent
  said about the tree". For a criterion whose answer is in the tree — a
  conflict marker, a dropped side of a merge, a pinned digest, a line
  anchor, a ledger entry — that answer was being re-derived by a model,
  round after round, with a 3600-second budget and a 295-round worst case
  (2027-01-01, the read-efficiency plan).
  **The verdict is now the framework's.** A `repo_check` point declares its
  criteria as data; the framework runs them and grades the result. No
  session is opened, no self-report is trusted, and the verdict is
  reproducible across rounds because it is a pure function of (tree,
  declared checks).
  **The change is visible in what a plan may contain.** A
  merge-preservation criterion written as prose — its text mentions two or
  more of the mechanical word families (conflict marker / both sides /
  preserved / sha256 pin / line anchor / ledger) — is now reported at plan
  generation, fed back to the generator, and annotated onto the plan as
  `mechanical_criteria_gap`, unless the plan expresses it as a
  `repo_check` point or as a `mechanical_checks` half. It is annotated
  rather than rejected: the criterion is still runnable, so blocking the
  plan would trade a slow round for a failed one. A point that mixes
  the two has its mechanical half executed **before** any session opens: a
  failure is FAILED with a machine-written reason, and a pass hands the
  result to the model, which then judges only the remaining criteria.
  **What did not change:** every existing method keeps its semantics, and
  the retired `automated_test` / `manual_check` stay retired. The new
  method is additive — a plan that declares no `repo_check` point and no
  `mechanical_checks` half is judged exactly as before, except that a
  criterion matching the mechanical word families is sent back to the
  generator instead of being dispatched to a sub-agent.

- **A plan's verification round budget is derived from how many verification
  points it has (`backend/verification_round_budget.py`,
  `backend/verification_loop.py`, `backend/routes/verification.py`,
  `backend/server.py`).**
  How many rounds a verification needs is strongly correlated with how many
  verification points (VPs) the plan has: over 147 historical plans the
  cumulative round count fits `cum = 0.537 × n_vps − 5.2` (R² = 0.67), while
  the task count explains much less (R² = 0.53) and the code-line count
  almost nothing (R² = 0.19) — and the line count is not even knowable when
  a plan starts. A flat budget of 4 rounds covered only 44% of those plans;
  the rest were cut off before they converged.
  **The budget is derived now, and the formula has one control point.**
  `max(4, ceil(0.75 × n_vps))` lives in `rounds_for_vp_count` in
  `backend/verification_round_budget.py` — a leaf module (json / pathlib /
  typing only) that reads the plan's own `verification_plan.json` and
  computes without writing anything.
  **Starting derives from the whole plan.** A plan that has never been
  budgeted gets its budget from its VP **total** when it starts: the manual
  `/start` route (`backend/routes/verification.py`) derives it there, and the
  automatic entry `_run_auto_verification_loop` (`backend/verification_loop.py`)
  derives it through `_resolve_verification_max_rounds` whenever the caller
  names no budget — that automatic entry is the one that matters in
  production. A plan that already carries a budget keeps it: an explicit
  `max_rounds` is the plan's own contract and is used as given.
  **Resetting derives from the work that is left.** `/reset` and
  `/reset_rounds` (`backend/routes/verification.py`) re-derive the budget
  from the number of verification points that have **not** passed yet — only
  `status == "PASSED"` counts as resolved, and the unresolved set is the
  union of the plan's VP list and the report's results. A plan with 33 VPs
  of which 31 have passed gets 4 rounds, not another 25 rounds of work it
  does not need. The re-derivation reads the report **before** the hard
  reset deletes it. What stays immutable is the request's own
  `new_max_rounds`: it is accepted only when it equals the plan's current
  budget.
  **Nothing to derive from means the old default stands.** If the VP list
  cannot be read (no `verification_plan.json` yet, a malformed file), a start
  falls back to `DEFAULT_MAX_VERIFICATION_ROUNDS` (`backend/server.py`) and
  a reset keeps the budget the plan already had.
- **A python interpreter's `-c` payload is code, not a repo path
  (`backend/verification_ci_runner.py`).**
  An `e2e_kind: "command"` verification point whose `entry_command` reads
  `python3 -c "<code>"` was refused before it ran a single line: the path
  reader (`_collect_referenced_paths`) saw one token holding the whole code
  string, judged it path-shaped because it carries a `/`, and looked it up
  under the repository root — where it cannot exist. The result was a false
  `e2e_command_path_missing`, so the point was judged FAILED at the schema
  stage and the command never ran.
  **The payload is now stepped over.** A new `_python_command_payload()`
  recognises the interpreter's standalone `-c` flag, and the reader skips
  the code instead of looking for it: the arguments that follow the payload
  are still read as paths, the interpreter's own path is still checked for
  existence, and the existence check itself is not relaxed. A shell's `-c`
  payload (a command *string*, split again) and `_looks_like_path` are
  untouched.
  Covered by `backend/tests/unit/test_ci_runner_python_c_payload.py`
  (14 cases, negative controls included).
- **Every task attempt now runs in its own copy of the project tree
  (`backend/agent.py`).**
  Several tasks of one micro-layer used to run in the same worktree at the
  same time: one task's uncommitted edits were visible to another, a
  rollback patch reverted files a sibling task had already written, and the
  pre-flight `test_command` could pass on a dirty tree and skip a task that
  was never done. Each attempt now gets a private copy of the project tree
  (`backend/task_workspace.py`, a copy-on-write clone when git-cow is
  available); the agent's cwd, the
  undeclared-write check, the attempt baseline, the pre-flight and the
  attempt rollback all run inside that copy (`backend/coding_tool.py`,
  `backend/file_lock_cli.py`, `backend/git_manager.py`). On success the
  change is committed from the copy back into the project tree (serially)
  with the `[task-<id>]` checkpoint commit and the `commit_sha` writeback
  kept; on failure or timeout the copy is removed, the project tree is
  untouched, and the attempt's processes are stopped. The pre-flight always
  runs on a clean copy, so a dirty tree can no longer make it skip a task
  that was never done. Where the copy cannot be made — git-cow is not
  installed, the copy fails, or the tree is not a repository — the attempt
  runs in the project tree exactly as it did before, with a warning; a
  missing optimisation does not fail a run.
- **A task's `commit_sha` names its own commit again
  (`backend/agent.py`).**
  The project tree's HEAD is shared state: two attempts of one layer
  commit into the same tree, so reading HEAD after the lock was released
  could name a sibling's commit — and that sibling's SHA was written
  into this task's row. The SHA is now read under the same lock as the
  commit that produced it. A checkpoint commit the repository's own
  commit-message rule refuses no longer leaves its change set behind in
  the tree either: the landing is undone, so the project tree goes back
  to what it was before the attempt. Such an attempt now reports failure
  instead of completion — the row is not left saying `completed`, no
  completion fact is written for it, and the attempt returns failure —
  so no row claims a delivery that no commit records.
- **A task list whose test command cannot run in the executor's
  environment is refused at generation time
  (`backend/task_command_probe.py`, `backend/tasks_generator.py`).**
  A task's completion verdict is the cross-verification of the
  subagent's `TEST_RESULT` claim and the exit code of its
  `test_command`, so that second signal only means something when the
  command can run at all. A plan whose command needs a module the
  executor's interpreter does not carry was structurally perfect and
  environmentally impossible — and every gate at generation time asked
  a *structural* question (is the shape right, is the workspace
  declared, is the task runnable), so nobody asked the operational one
  until the executor did, one retry at a time.
  **The probe answers it before the executor does.** Each command runs
  once, in the executor's own environment, in the task's own
  `project_dir`. The verdict is about the ENVIRONMENT, not about the
  work: at generation time the feature does not exist yet, so a plain
  non-zero exit, a timeout and an artifact the plan has not written yet
  are all normal, and none of them refuses the list. Only a signature
  that names the environment refuses it — a module the interpreter
  cannot find that this plan does not create itself, a binary the shell
  cannot find, a file that cannot be executed — and the reasons travel
  in the error payload the routes already hand out (`error_type`:
  `task_probe_env_failure`).
  **A signature is a runtime error line, not a phrase in the output.**
  The failing test of an unimplemented feature quotes the
  environment's own words — "Permission denied", "command not found" —
  and a probe that read those words as an environment defect would
  refuse the very plans it exists to let through. So the module error
  has to be the line the interpreter wrote it on — its traceback line,
  or the line it writes for a module `-m` could not find
  (`/usr/bin/python3: No module named x`) — `command not found` has to
  come on a shell's line, `Permission denied` has to come in the
  operating system's shape, and a command that **succeeded** is never a
  finding whatever it printed. A missing path is the environment's only
  when it is an absolute path or a bare program name the shell was
  asked to execute: a data file the plan has not produced, a script it
  has not written, a relative path inside the repository (the
  repository is the plan's) and a file the command only hands to
  another program are the plan's own business. A wrapper does not
  change that — `env`, `nohup`, `timeout` and `xargs` run a program,
  so a program they could not run is the environment's.
  **All three doors get it.** The probe sits at the end of the shared
  pipeline, so the generated lane, the fast lane's import and the fast
  lane's revise are all covered; a hook in one route would have left
  the other two able to ship a plan whose commands cannot run.
  The probe is on by default and can be turned off with
  `PDT_TASK_GEN_PROBE=0`; `PDT_TASK_GEN_PROBE_TIMEOUT` (60s per
  command) and `PDT_TASK_GEN_PROBE_BUDGET` (180s for the whole probe)
  bound it, and a budget that runs out is a warning, never a refusal.
- **A task that committed its own deliverable is no longer read as a task
  that produced nothing (`backend/agent.py`).**
  A sub-agent that commits its own deliverable leaves the working tree
  clean, so the executor skips its own checkpoint commit — and with it the
  `commit_sha` writeback that commit used to carry. The SHA is then read
  back from the history by the one criterion the writeback and the
  empty-diff gate share: the commit subject has to START with
  `[task-<id>]`. A sub-agent does not always write that subject —
  `implement the feature` is a perfectly good subject and it carries no
  task tag — so the history held no commit the task could name, the row
  kept an empty `commit_sha`, and the restart audit read a delivered task
  as `completed_empty`: a task that produced nothing, dispatched again,
  once per restart.
  **The completion path now writes one checkpoint commit of its own.**
  When the attempt did commit something and no `[task-<id>]` commit is in
  the history, the executor writes ONE commit that carries the tag, is
  tree-equal to HEAD (it RECORDS the work, it changes nothing), and names
  the commit it stands for. The sub-agent's own commit is still not this
  task's commit: its SHA is never written back as the task's `commit_sha`,
  and the criterion itself — prefix, case-insensitive, subject only — is
  unchanged.
  **And the commit it names has to be THIS task's work.** The task's
  baseline is recorded once and reused across attempts and restarts, so
  the range it names holds every commit made in the repository since the
  task's first attempt — including a sibling task's commits, because
  tasks in one micro-layer run concurrently. A commit tagged for another
  task is that task's commit, a commit that touches no path of this
  task's own change set is not this task's work, and an untagged commit
  from an earlier attempt counts only when it touched a path the task
  DECLARES. A task that committed nothing of its own therefore records
  nothing — the checkpoint commit never stands for somebody else's work.
  **Nothing is written when the attempt committed nothing.** A task that
  produced no work keeps an empty `commit_sha` and gets no invented
  commit: a checkpoint commit that records nothing would put output
  evidence on a row that has no deliverable.
- **A plan's verification worktree is now a copy-on-write clone, and a
  stash that cannot be put back is a failure rather than a success
  (`backend/verification_workspace.py`).**
  Every new plan wrote out a full checkout of the repository under
  verification: `git worktree add` writes every file of the tree again,
  and a verification workspace of a large repository costs hundreds of
  gigabytes per plan. Where the filesystem supports it — APFS on macOS,
  reflinks on Linux — the same linked worktree is now made by *cloning*
  the files with `git-cow`, so the blocks are shared with the source
  until somebody writes.
  **The result is the same worktree.** The same branch, at the same
  commit, registered the same way, so the reuse and stale-registration
  rules cannot tell the two apart. `git-cow` is a third-party tool and
  stays optional: when it is not installed, when it cannot clone, or
  when it declines the job, plain `git worktree add` does the work and
  the flow is exactly as it was.
  **A dirty source is put aside for the clone.** `git-cow` clones the
  files of the checkout it runs in, so it refuses a checkout with
  uncommitted changes to tracked files — and the repository under
  verification is the operator's own checkout, which is dirty whenever
  the operator is working. The tracked changes are stashed, the clone is
  made from the clean source, and the stash is put back afterwards; the
  new worktree keeps the clean checkout of the baseline commit, because
  a worktree carrying somebody's uncommitted work is not the tree the
  review approved.
  **And a failure to put it back is now a failure.** The stash is
  identified by a token in its message rather than by where it sits in
  the list, so a stash somebody else pushed is never the one that is
  popped. A stash that cannot be put back, and a clone that timed out,
  are raised as a new `WorkspaceMaterialisationError` — deliberately not
  a `WorkspaceConflictError`, which the caller recovers from by
  reusing whatever worktree is registered. Reporting a workspace over a
  checkout that still holds the operator's uncommitted work was a
  success that was not one.

- **The infra terminal belongs to the round that wrote it, and a settled
  `retry_more` gives the point its budget back
  (`backend/verification_agent.py`, `backend/verification_loop.py`,
  `backend/verification/infra_retry.py`).**
  The 2026-12-30 round report (17:59 CST) listed VP-007, VP-027 and
  VP-028 as `status=BLOCKED`, `failure_class=infra`,
  `infrastructure_unresolved=true` — with the **passing** `actual_result`
  and `evidence` text still attached. The judgment layer had passed all
  three; the report said the environment never let them be judged. Three
  questions followed (the same three points had been asked on 2026-12-25),
  each fell back to `retry_more` after thirty minutes, and the next round
  did it again.
  **What decided the terminal was the ledger.** The cross-round ledger
  answers "how many times has the environment eaten this point", and the
  marker rewrote **every** entry the ledger named — whatever that entry
  said. A point this round had *passed* came out of the report carrying a
  verdict that contradicts the round's own, and a question was asked about
  a point that had been judged.
  **The terminal is a claim about this round.** It now requires an entry
  of *this* round's results that is not `PASSED` and is classified
  `infra`; the executor's own classification is what is read, so a real
  defect keeps its own verdict. A `PASSED` entry is never rewritten, even
  when the list names it. The ledger's own list is unchanged — it still
  answers the history question; what changed is who qualifies for the
  terminal.
  **And the answer now reaches the ledger.** `retry_more` is one of the
  three ways out the infra terminal question offers, and it is also the
  option the clock falls back to when nobody answers — but the options
  and the default were written down in one module and read in no other.
  So the answer did nothing: the ledger stayed exhausted, the next round
  marked the same points again and asked the same questions again. A
  settled `retry_more` now removes that point's attempts from the
  cross-round ledger, so the next round tries it with a fresh budget and
  a fresh set of providers to avoid. The other two answers
  (`skip_this_vp` and `defer`) are about the question, not about the
  budget, and leave the ledger alone.
  **Only this round's answer counts.** A round number is not an identity
  — it can be handed back and reused — so a decision written *before* this
  round started belongs to an earlier attempt and does not clear a fresh
  ledger. The round's own log file says when the round started.

- **A cancelled round no longer refuses the dispatch of a task list it never
  started (`backend/coding_tool.py`).**
  The operator stopped a plan, and the stop left the round-level cancel flag up.
  That flag is only cleared by `/start` — and the fast lane has no `/start` — so
  every later `POST /api/plan/{id}/revise` on the stopped plan was answered
  **422** (`verification cancelled for plan '…' while vp_dispatch`) for as long as
  the server process lived. The only way to revise a stopped plan was to restart
  the server, and that restart tore down every other plan's executor on the way.
  The flag says "the operator stopped this plan's **verification round**"; the
  spawn gate read it as "this plan may not dispatch anything", and a task-list
  generation is not part of any round. So the flag's reach is narrowed to the
  dispatches of the round it cancelled: the fast lane's `tasks_generation` scene
  is no longer refused by it, and **every other scene is refused exactly as
  before** — the verification points, the repair-task generation and the command
  audit are untouched, and the plan-level stop record (`stop_state`) still
  refuses **every** dispatch of that plan while a stop is in progress.
- **The progress endpoint answers with the round's final judgement, not with
  the executor's raw verdicts (`backend/verification_judged_results.py`,
  `backend/verification_agent.py`, `backend/routes/verification.py`).**
  The three terminal buckets of `GET /api/verification/{plan_id}/progress`
  were derived from `plan_verification.verdicts` — the **Phase 2 executor's**
  verdicts — while the operator reads the **Phase 3 judgement** built on top
  of them: the judgement flips a FAILED into a PASSED, demotes a PASSED into
  a PARTIAL, and calls a DEFERRED point a SKIPPED. The two drifted apart: a
  round whose judgement said "5 failed and 3 partial" still reported 12
  failures, and the number on the card contradicted the judgement it was
  built on.
  **The judgement's conclusion now has a home of its own.** It is written to
  `plans/{plan_id}/verification_judged_results.json`
  (`backend/verification_judged_results.py`) the moment the judgement lands,
  because the report is **not** that home: a round blocked by base drift
  rewrites the report as `BLOCKED` with an empty result list, and the next
  round's start clears the top-level results — either of which used to make
  the judgement disappear while the verdict table kept answering.
  **The buckets follow the judgement.** PASSED is completed; FAILED, PARTIAL
  and BLOCKED are failed (PARTIAL counts as failed — the orchestrator seeds a
  repair task for it); SKIPPED is skipped; UNKNOWN and DEFERRED enter no
  terminal bucket at all and stay pending. The shared rule
  `verification_buckets.bucket_for_status` is **not** changed: PARTIAL is
  mapped in this layer alone, so the write side keeps the meaning it had.
  **The gate is the round.** The judgement applies only while its round is
  the row's current round: a new round goes back to the verdict table, and a
  round that was blocked without measuring anything does not spend a round
  number, so the last judgement stays the last judgement.
  **Only a real judgement is written.** A degraded report and a judgement
  merge that came back short are not conclusions, and they write nothing.

- **A re-ensure that adopted a listener that does not answer now reclaims it
  and starts the service once more (`backend/verification_agent.py`,
  `reensure_preflight_service`, `_reclaim_adopted_listener`,
  `service_manager.kill_service`, `origin="adopted"`,
  `service_reensure_reclaimed_adopted`).**
  A production plan (the one dated 2026-12-14) failed four verification
  rounds in a row on 2026-12-30, every one of them with
  `verification_stop_reason=service_preflight_failed` and the same line in
  the round log: the re-ensure of service 'api' was not adopted, because the
  health URL did not answer 200.
  **What was on the port** was a wedged orphan of our own program: it ran the
  declared command, it was **fresh** (older than the newest source file), and
  it answered nothing. `service_manager.ensure_services` classifies staleness
  by mtime alone, so a listener that is fresh but wedged is **adopted** —
  `origin="adopted"`, `ready=True` — and adoption asks no health question at
  all. The round then asked the health URL, was refused, re-ensured, adopted
  the **same** process again, and was refused again.
  **The judgment that changes** is the round's answer to "the service is not
  answering": before, that answer was always "re-ensure once more and adopt
  whatever comes back"; now, when the thing that came back was **adopted** and
  does not answer, the answer is "take the port back, start the service once
  more, and accept it only if it answers".
  **What did not change.** The adoption gates are the same three gates, the
  stale/fresh classification is the same one, the round still spends **one**
  re-ensure per service, the BLOCKED reason code is still
  `service_unreachable`, and no other caller of the re-ensure changed.
  **What is never signalled.** A runtime the round itself started, and a
  listener a **live** round owns — the plan's ledger says which round started
  which pid, and the owner registry says which of those rounds is still
  running. The signal itself goes out through `service_manager.kill_service`
  alone, so the request is on the record before the signal is, and it
  escalates SIGTERM to SIGKILL because a wedged service can ignore SIGTERM.
  The kill decision is on the round's own event stream as
  `service_reensure_reclaimed_adopted`.

- **Every sub-agent dispatch records its session before it goes out, and a
  restart continues it instead of starting over (`backend/dispatch_sessions.py`,
  `backend/restart_scan.py`, `backend/verification_agent.py`,
  `backend/plan_sessions.py`, `backend/repair_generator.py`,
  `backend/postprocess/conflict_resolve.py`).**
  A planning call or audit cut off mid-answer left nothing on disk: the next
  attempt asked the whole question again from nothing. The verification
  planning and merge-audit dispatches now pin a session and write it down
  **before** the dispatch, keep an in-flight record until the answer is
  consumed, and clear it once the work reaches its end — a restart finds the
  interrupted agent in the restart scan and continues the same conversation,
  while a finished one leaves no record. The conflict resolver keys its
  session per merge, and the repair command-fill sub-dispatch has a key of
  its own.

- **A resumed round does not re-run its own conclusive verdicts
  (`backend/verification_executor.py`, `backend/notifications/cards.py`).**
  A verification round was interrupted by a `:8000` restart and the loop
  resumed **the same round** — the same round instance, the same tree
  (`head_sha` unchanged). The resumed round dispatched the five points it
  had **already judged**: four `FAILED` and one `UNKNOWN`. Nothing about
  those points had changed — the code and the acceptance criteria were
  identical — so the re-run produced the same verdicts and cost a full
  re-verification for nothing.
  The rule that sent them there was written for the **next** round ("skip
  the green ones, re-run the red ones") and was applied to the **resumed**
  round as well: the dispatch filter skipped only the points this round
  **finished** (`PASSED` / `SKIPPED` / `SPLIT`), so a point this round had
  already judged — a red one — was dispatched again.
  **A conclusion this round already has is this round's verdict.** The
  dispatch side and the judgement side now read the **same** predicate
  (`VerificationExecutor._current_round_conclusions`): the points this
  round already concluded — green, red, `UNKNOWN`, `BLOCKED` alike — are
  not dispatched again. `DEFERRED` still is (it says "this round has not
  run it yet"), and so does a point whose **definition** changed (that
  conclusion is about another question). A **brand new** round is
  unchanged: it still re-runs the previous round's red ones — those live
  in the **previous instance's** bucket, so they are not this round's
  verdicts, and another cycle's verdicts never masquerade as this
  round's.
  **"This round" is the instance *and* the round number.** An instance
  number alone is not an identity: it is monotonic **per plan directory**,
  so a lost scope record restarts it at 1 and the new round's number
  collides with the previous round's — the post-repair re-entry then
  dispatched **nothing** at all. A verdict whose round number contradicts
  this round's is therefore not this round's verdict, and that point runs
  again.
  **"This round" is also anchored on the tree it measured.** The current
  instance must carry a round-scope record with its own `head_sha` (the
  same rule the agent layer applies when it asks "does this round
  continue an existing instance?"). A record that is missing — or that has
  no `head_sha` — means the instance number was handed out again: this
  round's bucket is then treated as empty and every point runs again,
  which is the safe side. Two more answers follow the same principle: a
  conclusion whose **acceptance command** changed is stale (it answers
  another question), and a conclusion that carries **no definition
  fingerprint** cannot prove which definition it was earned under — both
  are re-run, the same rule the base executor applies to its cache.
  **The judgement's numbers follow the same predicate**, so 「本轮派发 N 条」
  is again the number of points the round really dispatches. The card's
  cell for that number reads 「本轮已判」 now: it counts the points this
  round already concluded (it read 「本轮已做成」 — the *finished* ones —
  while the count was the *concluded* ones). The reason words are
  unchanged: a point this round failed still carries
  `not_passed_this_round` — that word describes the **verdict**, not
  whether the point runs again.
- **The judgment asks its chunks at the same time now, instead of one
  after the other (`backend/verification_agent.py`).**
  The judgment layer cuts a round's results into **chunks** (a few
  verification points each, one answer per chunk) — and then asked those
  chunks **one after the other**: a chunk was answered before the next
  one was asked.
  **The chunks never depended on each other** to begin with: each one is
  its own question, its own session, its own answer, its own cache
  entry, and a chunk that comes back broken costs that chunk and nothing
  else — the other chunks keep their verdicts.
  The field on 2026-12-29: a round of 129 verification points was cut
  into 129 chunks (a chunk carries at most 6000 characters of result
  text, and one verification point's result is usually bigger than that,
  so a chunk carried one point), about two minutes a chunk — three and a
  half hours to review a conclusion that was already computed.
  **Those chunks are now asked together.** The width is bounded
  (four by default; `PDT_JUDGMENT_CHUNK_CONCURRENCY` moves it, and one
  puts the judgment back where it was), and the provider pool
  (`dynamic_provider_concurrency`) is still what decides how many
  dispatches reach a provider at once — it hands out slots against the
  remaining quota, so this number is the ceiling on the framework's own
  fan-out and not a claim about the provider's capacity.
  **Each chunk dispatches on its own copy of the coding tool.** A
  dispatch writes the subprocess handle, the provider name and the
  heartbeat reporter on the **instance**, so one instance can only
  describe one dispatch at a time: two chunks on one instance overwrite
  each other's process handle, and the timeout path then kills the wrong
  child while the other one is orphaned. So each chunk gets a copy: the
  dispatch state is its own, and the **provider pool is shared** — the
  pool has to keep counting every dispatch this phase makes.
  **Not one word of the judgement semantics changed.** The same questions
  go out about the same verification points; the answer's contract
  check, the re-ask of a bad chunk only, the cached chunk that is not
  asked again, and the round's own derivation of its verdict are all
  exactly what they were. What changed is **when** those chunks are
  asked.

- **A round that never ran leaves no round instance behind — and the reuse
  judgement reads the round that really ran (`backend/verification_loop.py`,
  `backend/verification_round_scope.py`, `backend/verification_executor.py`,
  `backend/routes/verification.py`, `backend/verification_agent.py`).**
  A round's identity is its **round instance** — the monotonic number in
  `verification_round_scope.json`'s `instances`, not the round number (the
  counter is reset, so the same number names two different rounds). The
  instance is handed out **before** the round starts, because the round-start
  preflight has to write its marker on the instance's own record; the number
  therefore cannot be allocated after the check.
  **A round the preflight refused used to keep that number.** The record left
  on disk carried nothing but a round number — no `head_sha`, no
  `prev_head_sha`, no `changed`, no `lineage`, no conclusion — a
  **placeholder**. The 2026-12-29 incident is exactly that: instance 19 was
  a placeholder, and every later round asked "which round ran before this
  one?" and got it wrong.
  **Two calibres, two answers.** The write side (`record_round_scope`) asks
  for "the nearest instance that knows its own commit" and falls back past the
  placeholder to the round that really ran (instance 18). The read side — the
  reuse judgement and the handover to the worker — asked for "the instance
  right below this one" and got the placeholder. Reading an empty bucket out
  of it, the judgement answered "there is no previous round": 129 verdicts
  were re-run behind a placeholder that had never measured anything, and a
  change set that touched no shared surface could not have been reused at all.
  **Both sides now agree.** The write side gives the number back when the
  round did not start (`release_round_instance`), and it gives back **only a
  placeholder**: an instance that carries a commit, a change set, a lineage
  status or a preflight marker is left alone — a resumed round keeps the
  interrupted round's own instance and everything it reached. The number is
  not wasted and no id is skipped: the allocator hands out `max + 1`, so a
  released number is handed out again. The read side asks for "the nearest
  instance that **really ran**" (`previous_scoped_instance`): it must know its
  own commit and must not be `foreign` — the same calibre the baseline
  reader uses. The handover to the worker uses that same reader, so the
  worker's "previous round" bucket is the round that really ran.
  **The same reclaim runs on the other three allocation points.** A worker
  that could not be spawned and a cycle that raised before it began
  (`backend/routes/verification.py`) each hold an instance they never used,
  and so does a round the lineage check refuses inside the agent
  (`backend/verification_agent.py`) — a round that never began, refused on
  a different ground than the preflight.
  **The reuse criteria did not move.** The four conditions
  (`may_reuse`), the shared surface, the scopes and the "re-run by default"
  default are exactly as they were, and a round that ran without landing a
  verdict still reads as `prev_verdict_missing` — the question "which round
  ran before this one" no longer answers for it. A placeholder is not a
  source either: it has no commit and no conclusion, so it can neither
  provide a baseline nor a verdict.
- **The reuse judgement now counts what the round will really dispatch
  (`backend/verification_executor.py`, `backend/notifications/cards.py`).**
  `counts.dispatched` and `counts.already_concluded` were read off "does
  this round have a **conclusion** for that point" — and a `FAILED`,
  `UNKNOWN` or `BLOCKED` verdict *is* a conclusion. The dispatch side
  skips only what this round **finished** (`PASSED` / `SKIPPED` /
  `SPLIT`): `BaseExecutor._resumable_completed_ids` says it in its own
  words — "skip the green ones, re-run the red ones". Two answers to
  one question, so the prediction and the round disagreed: a live round
  predicted "4 to dispatch" and ran 5 *other* points instead — the two
  sets did not even overlap.
  **The counts now use the dispatch side's own predicate**
  (`is_terminal_success`): `dispatched` is the set the executor will
  really dispatch, `already_concluded` is the set it will really skip.
  **A point that failed this round is no longer named "already
  concluded".** `decisions[].reason` said `already_concluded_this_round`
  for every conclusion, which told the reader the point was done while
  it was about to run again. A point whose verdict is not a terminal
  success now carries `not_passed_this_round` — the reason words are a
  cross-module contract, so this one has a word of its own.
  **A point deferred this round is neither.** `DEFERRED` says "this
  round it did not run" (a gate upstream is holding it back until its
  precondition clears), so it is now a number of its own —
  `counts.deferred` — and `reused + dispatched + already_concluded + deferred`
  still equals `total`. The card's line says all four
  (「复用 0 条 · 本轮派发 5 条 · 本轮已做成 120 条 · 本轮延后 4 条」),
  and the one that counted *conclusions* now says 「本轮已做成」 — the
  points that finished, not the points that merely have a verdict.
  **The dispatch itself did not change.** Which points run is still the
  executor's own resume filter's business, and the queue and the reuse
  judgement are untouched: only the count and the explanation now
  describe the same set the executor works from.

- **The verification's budget ladder no longer spends the same seconds twice —
  and an upgrade chain resumes instead of starting over
  (`backend/verify_budget.py`, `backend/agent.py`,
  `backend/verification_checkpoint.py`).**
  `budget_ladder` returned three rungs — the tier's own budget, the heavy
  budget, and twice the heavy budget — and the full-suite lane's own budget
  *is* the heavy budget, so that lane's ladder was 1800 → 1800 → 3600: the
  second rung asked for exactly the seconds the first one had already spent
  and been killed at. Adjacent rungs that ask for the same number of seconds
  are now folded into one, so the lane escalates 1800 → 3600 and every rung
  is a budget that has not already been spent. A lane whose own budget
  differs from the heavy one keeps every rung it had. **The budgets did not
  move**: the first rung and the last rung are the ones the ladder always
  had, and what is gone is the rung that repeated one of them.
  **The upgrade chain now resumes.** The next rung used to start from zero —
  every command ran again, and every test node that had already passed ran
  again. A checkpoint now remembers what an earlier rung finished, keyed by
  `(command, tree_sha)`: a command that already passed is not run again, and
  the pytest nodes that already passed are skipped so that only the rest of
  the suite runs. The checkpoint is written by `VerificationCheckpoint`, and
  the per-node results arrive through `record_pytest_report`, which a pytest
  run only produces when `PDT_VERIFICATION_CHECKPOINT_NODE_LOG` names a
  file — with no file named, the hook writes nothing at all.
  **Nothing about the verdict changes.** The result is the union of what the
  checkpoint holds and what this chain added, computed by the same rules a
  full run would use: a partial pass never covers a failure, and a timeout
  is still inconclusive. A tree sha that changed, a command that changed, or
  a checkpoint that cannot be read makes the whole checkpoint be dropped and
  every command run again — the reuse fails closed. The checkpoint lives in
  the plan directory for the length of one chain and is removed when that
  chain ends, so the next chain and the next round instance never read it.
  **The command is never narrowed.** The flags that skip the finished nodes
  are appended to the run; the command the checkpoint is keyed by, and the
  command it records, stay the original — and the numbering of the attempt
  (1 for the first rung) is the numbering the `command_timed` fact carries.
  This path records that attempt in the checkpoint's `progress.jsonl` rather
  than emitting the fact itself.
  **A checkpoint never fails a verification.** Everything it writes is best
  effort: a disk that refuses it leaves the verification running exactly as
  it ran before, and a plan directory that is empty or relative names no
  place for a checkpoint — so none is written.

- **A failure now says what the attempt hit — and a transport failure stops
  buying a repair task (`backend/verification/failure_history.py`,
  `backend/verification_agent.py`,
  `backend/verification/orchestrator.py`).**
  The failure history recorded **that** a point failed and **whose** failure
  it was, but never **what the attempt ran into**: the error's own text and
  the kind of error were dropped at the attempt boundary, so a request that
  never reached the service looked exactly like a broken deliverable — and
  bought a repair task against a product nobody had asked.
  Each failure record now carries three attempt-level fields:
  `failure_error_class` (a controlled vocabulary — `transport` / `timeout` /
  `api_error` / `empty_response`), `failure_error_excerpt` (the error's own
  text, **redacted before it lands** and capped at 2000 characters) and
  `failure_error_source` (where the facts were observed — the executor's own
  verdict). A class outside the vocabulary reads as **missing**: nobody
  observed which kind of failure this was, and an invented one would be a
  claim without evidence.
  **The rule reads the class and nothing else.** The excerpt is upstream
  prose; a rule that matched on prose would re-decide itself every time the
  upstream reworded its error message. One new deterministic rule follows
  the two existing ones: a failure whose `failure_error_class` is
  `transport` reads as `infra` — the request never arrived, so the attempt
  established nothing about the deliverable, and the remedy is another
  attempt rather than a rework. A timeout is **not** a transport failure:
  the service may be up and merely slow, and that can be a real defect.
  **Old history is not rewritten.** A v1 record that carries none of the
  three fields reads exactly as it did — `classify_failure` returns the same
  answer for every one of them, and settling a record adds no new key to it.
  The schema version stays `1`: the new fields are a backward-compatible
  extension, and a file written before they existed is read as a file that
  lacks them. The historical `defaulted` records stay `defaulted` — they are
  not re-judged in bulk, because 206 defaulted records and 123 repair tasks
  were never a 1:1 pair to begin with.
  **The repair gate is unchanged.** Only `deliverable_defect` buys a repair
  task, and the three new fields take part in no pass/fail decision: the
  other three attempt-level classes are evidence, not verdicts.

- **The attempt-level error facts survive every route into the history file —
  and the redaction that protects them is now linear
  (`backend/verification/failure_history.py`, `backend/verification_agent.py`).**
  The three attempt-level fields shipped, but two routes into the file were
  still open, and one of them was slow enough to stop a round:
  * **The write throat did not reach the nested verdict.** A record that is
    replaced keeps the verdict it replaced under `superseded_verdict`, and that
    nested dict carries its own `failure_error_excerpt` — so a credential that
    came in with an older file sat in the file, unredacted, one level down. The
    throat now recurses, so every excerpt that reaches the disk was redacted
    first, whichever route it took.
  * **The redaction was quadratic on unbounded input.** The contract is *redact
    first, then cut*, so the redaction ran on the **untruncated** original — and
    upstream error text is not bounded by this repository. The credential rule
    was one regex with an unbounded name, so every start position backtracked
    the whole span: 20KB took 13 seconds, and the verification worker stood
    still for it. The rule is now a **linear scan** — the same spans redacted,
    checked against the previous regex over a corpus of inputs — and
    `Authorization: Bearer <short value>` is now redacted whole: the header
    context says the value is a credential however short it is.
  **The facts are the executor's observations, and only the executor's.** The
  judgment LLM is never asked for `failure_error_*`, but nothing stopped it from
  answering with one — and `transport` is exactly the value the history's rule
  reads, so a forged one turned a `deliverable_defect` into an `infra`, and an
  `infra` buys no repair task: the product stays broken. Whatever an entry
  arrives with under those three keys is now dropped before the derived facts
  are written, and a point with no observation gets no field at all.
  **The degraded round now records what it hit.** A round whose judgment failed
  (the LLM unreachable, a chunk that never came back whole, a refused merge)
  falls back to a report built from the executor's own entries — and that path
  wrote no attempt-level facts, so the one path most likely to be
  infrastructural was the one that recorded nothing about it. The fallback now
  derives them from the same executor entries, with the same rule.
  **One controlled vocabulary.** The agent takes the four attempt-level class
  names from `verification.failure_history` instead of keeping its own copy:
  two copies drift, and a drifted class is dropped **silently** — no error and
  no log. The verdict's own `reasons` are read as the error text too, so a
  verdict the executor rejected for a malformed schema still says what went
  wrong.
  **The statistics read the plan.** `failure_class_stats` now judges a record
  against the plan's defined points, the same way the write throat does, so a
  point the plan does not define reads as `criterion_defect` in the count as
  well as on disk. It remains a diagnostic entry point with no production
  caller, and it reports **no** repair count — a defaulted record is not a
  repair task.

- **The round-start preflight now runs at the loop's decision point: a round
  the preflight refuses costs no round number, no worker and no "this round
  started" fact (`backend/verification_loop.py`,
  `backend/verification_agent.py`).**
  The preflight — the check that says whether the tree under verification is
  a tree anybody meant to verify — used to run inside the worker: the loop
  had already written the round number, already started the worker and
  already said that the round started before anybody asked the question. A
  round the preflight refused had therefore already produced a round number,
  a worker and a `verification_round_started` fact — noise about a round
  that measured nothing. The check now runs at the loop's decision point —
  after the round lease, before `init_round`, before the worker is
  dispatched — so a refused round spends nothing. The lease still comes
  first: two rounds doing the preflight at once (one merging the base, one
  writing the repair task) is the shape of the 2026-10-24 accident. The
  check is now one shared entry (`run_base_drift_preflight`) and it runs
  **once** per round: the loop's decision point leaves a marker on the
  round's scope record, and the executor's entry — in the child process —
  reads that marker instead of running the check a second time, because a
  check that ran in both would merge the base twice, and the second merge
  would move the tree under the round's own feet. The blocked report is the
  one the preflight already wrote, unchanged: `stop_reason`
  `base_drift_conflicts`, overall status BLOCKED, execution profile mode
  `base_drift_blocked`.
  **A round the lineage check refuses now stops the plan** instead of
  falling through to the judgment phase: the tree under verification does
  not descend from the reviewed base, so the round has no conclusion, and a
  round with no conclusion must not be judged a failure and sent to repair.
  The check's side effects came with it. The report a refused round writes
  now reaches `plan_dir/verification_report.json` (and its Markdown view)
  from the loop's side too — a BLOCKED round nobody can read is a round that
  looks like it never happened — and the check's `base_drift_*` events reach
  the plan's **durable audit trail** (`logs/audit_events.jsonl`), which needs
  no open round log: the check runs at the loop's decision point, where the
  round's own log does not exist yet. The "once per round" rule holds even
  when the marker cannot be written: the marker is **claimed before** the
  check runs, so a round with no instance — or a marker that cannot be
  written — leaves the check to the executor's own entry, which runs it once,
  the way it ran before the check moved. A round the check refuses leaves no
  marker behind, so a later round that continues the same instance runs the
  check again, the lineage check included. The repair callback's re-entry
  now spends no round number when the preflight refuses it, like every other
  round the preflight refuses.

- **The executor and the inline self-check now judge a change by its
  lifecycle, not only by its lines (`backend/agent.py`,
  `backend/framework/prompts.py`, `backend/config_registry.py`,
  `backend/configs/coding.yaml`).**
  Three defects of the "every line is right, the whole thing is wrong"
  family reached the framework in the days before this change: a merge
  audit that recorded "reviewed at HEAD=<sha>" re-audited every
  historical merge whenever HEAD moved; a verdict persisted without its
  `instance` field re-ran everything after a restart; and a gate that
  could not tell passed instead of blocking. Each one is a line that
  reads correctly — the defect lives in what the code does over time,
  not in what any single line says.
  **The executor prompt now carries four rules for any change that adds
  or modifies a gate / audit / check / loop / cache / persisted record**
  (`backend/configs/coding.yaml`, `backend/config_registry.py`): the
  "already done" mark must be keyed by the immutable identity of the
  thing being checked (commit SHA, record id, content hash) and never by
  ambient state that moves for unrelated reasons (current HEAD,
  timestamp, run id, mtime, "the latest row"); the same input must not
  be paid for twice (no second model call, network call or full scan),
  every event / round / plan needs an explicit call cap, and a removed
  cap needs a named replacement stop condition; a new field added to a
  persisted record must be copied by **every** write path (each sibling
  serializer's field whitelist), with the test going through the real
  writer entry point; and a check that cannot tell must fail **closed**.
  The report has to state the trigger condition and the re-trigger
  condition of such a change.
  **The inline adversarial self-check asks the same four questions**
  (`backend/framework/prompts.py`) whenever the diff adds or changes
  such a record, and a hit is recorded as `code_quality = "high"` — the
  value the prompt's own rule 3 lets `should_block` act on — with the
  `reason` naming the check that hit. The JSON envelope is unchanged:
  the four fields and the high/medium/low scale are exactly what
  `agent._inline_spec_code_review` parses.
  **A task with no `test_command` is asked for the evidence** that
  either the same input does not repeat the expensive work or the new
  field really lands in the store (`backend/agent.py`).

- **A verification point's scope is a list of concrete files — a directory
  entry is no longer a scope, and a verdict's evidence widens the scope it
  actually used (`backend/verification_round_scope.py`,
  `backend/verification_agent.py`, `backend/verification_covers_selfheal.py`,
  `backend/verification_scope_backfill.py`, `backend/prompts.py`,
  `backend/verification_plan_delta.py`).**
  `covers_paths` is the estimate made when the plan is written; the files a
  verdict cites are what it actually checked. The two are now combined:
  after a round, the repository files named by each verdict's evidence /
  citations are appended to its scope (PASSED as well as FAILED — the widen
  used to run on FAILED only), so a later change to a file the verdict
  relied on re-runs the point instead of reusing the old conclusion. And a
  scope may only name a concrete file: a directory entry is rejected at
  generation (`CoversPathsContractError`), refused on the reuse side
  (`covers_missing:not_a_file`), the task-derived scope returns the
  `files_to_modify` entries themselves instead of their parent directories,
  text inference no longer writes a directory it saw named in the VP text,
  and the "widen a missing path to its nearest ancestor directory" fallback
  is gone. The old "a directory absorbs the files inside it" rule (#372) is
  removed with it.
- **A merge that passed the audit is never audited again
  (`backend/verification_agent.py`).**
  A plan's merge audit asked the auditor about **every** merge on the
  branch, on **every** new head, and the preflight ran for 2.5 hours
  without finishing: four of the twenty non-baseline merges had already
  been found right on an earlier head, and the new head changed their
  flagged set — the classification reads the **current HEAD's tree** —
  so their digest stopped matching and the model was asked about them
  again.
  A merge commit is immutable, and the question this audit asks — *did
  this merge keep both sides' intent?* — does not change when something
  else is merged on top of it.  A `review_passed` entry is therefore
  skipped: not re-classified, not re-asked.  What happened to the tree
  afterwards belongs to the **verification points**, which run on the
  tree as it is.
  The other statuses keep their behaviour: a merge that **failed** is
  audited again against the current head — so a repair commit that
  changed the flagged files can still come back green — a merge that
  resolved to one of its two sides is re-classified on each new head
  (git plumbing, no model call), and a merge the record says nothing
  about is audited.

- **A verification point's scope is no longer allowed to fall back to a
  directory, and a FAILED verdict widens a scope that was too narrow
  (`backend/verification_covers_selfheal.py`,
  `backend/verification_agent.py`, `backend/prompts.py`,
  `backend/verification_plan_delta.py`).**
  Both prompts used to say "prefer files; fall back to a directory when you
  cannot tell". The fallback is what a model reaches for when it has not
  thought the scope through, so both prompts now ask for the concrete files
  the point is responsible for and accept a directory entry only when the
  point is itself a whole-directory gate. Because a prompt cannot be perfect,
  the mechanism now has a backstop: when a point is judged FAILED, the
  repository files its failure evidence names (the verdict evidence text, the
  code_review citations artifact, and the repair tasks' `files_to_modify`)
  are compared with its declared `covers_paths`; any such file the scope does
  not cover is appended as a file-level entry. Only additions, the plan file
  is rewritten atomically, and the report records `covers_paths_widened`.
  A scope that is wide only re-runs a little; a scope that is narrow reuses a
  verdict that no longer holds.

- **A verification point's scope may name a file, not just a directory, and
  a directory absorbs the files inside it
  (`backend/verification_round_scope.py`, `backend/verification_agent.py`,
  `backend/verification_executor.py`, `backend/verification_plan_delta.py`,
  `backend/verification_scope_backfill.py`, `backend/prompts.py`,
  `backend/verification/terminal_analysis.py`).**
  A verification point declares the slice of the repository it is
  responsible for in `covers_paths`. Until now every entry had to be a
  directory: the prompt said so, the text inference degraded a named file
  to its parent directory, and the scope a verification point carried could
  therefore never be narrower than "a folder".
  **An entry may now be a file** (`backend/prompts.py`) or a directory
  (`backend/verification/`) — no new field and no new object, the list
  entry itself is both. A file entry covers exactly that file; a directory
  entry covers that directory and everything below it.
  **A directory absorbs the files inside it.** When one verification point
  lists both, the file entry no longer takes effect on its own, because the
  directory already contains every file in it. Only a file entry that no
  directory entry covers stays in effect. The judgement is a plain string
  comparison (`f == d` or `f.startswith(d + "/")`) and reads no disk, so
  the same rule sits on both sides of the decision — the scope a report
  shows and the scope the reuse decision reads.
  **The prompt teaches two steps:** list the files it can be sure of first,
  then fill in the rest with directories — prefer a file, fall back to a
  directory only when the file cannot be determined. A file path has to be
  copied verbatim from the material the prompt hands over, and the old
  wording ("find no scope and write `[]`") contradicted the persist-time
  gate, which refuses a verification point that carries no scope.
  **A named file that does not exist is widened, not refused.** The
  generation side used to reject the whole plan when an authored path
  pointed at a file the tree does not have. It now widens that entry to the
  nearest existing ancestor directory and records a warning: a wide scope
  only re-runs more, while a wrong one lets conclusions that should not be
  reused be reused. The path-notation and out-of-tree checks stay
  fail-closed.
  **A file named in the text keeps its file.** The text inference used to
  degrade a file named in a verification point's text to its parent
  directory; a named file is now kept as a file entry, because evidence
  points at a narrower scope. The delta prompt gained the same rules, and
  the scope of an added verification point is normalised and shrunk on the
  way in instead of being carried over verbatim.

- **Every verdict in the ledger carries the instance of the round it
  belongs to — the identity, not the number
  (`backend/verification_executor.py`, `backend/verification_agent.py`,
  `backend/verification_round_scope.py`).**
  The round counter can be reset, so the same round *number* names two
  different rounds; the **instance** is what says which round a
  conclusion belongs to.  Both sides of the handover bucket by it: the
  executor's instance buckets answer "this round already concluded it"
  and "what may be reused".
  Two writers stamped the instance onto the verdict and then dropped it
  when they copied the fields into the ledger payload by hand — the
  executor's production path (`_record_result`) and the re-run's verdict
  (`_record_rerun_verdict`).  Both stamped it through `_stamp_round`.
  The parent's `SPLIT` verdict
  (`backend/vp_split.py`) carried neither the round nor the instance.
  A verdict without an instance **cannot be placed**: the round number
  alone cannot say which round it belongs to once two rounds share it,
  and an unplaceable verdict is neither a reuse source nor a
  current-round conclusion.  The safe side is "re-run" — so a resumed
  round was handed **zero** verdicts and ran every verification point
  again, from the first one.

- **A plan in a terminal phase reports the verdict its verification row
  should have carried, and a duration that has stopped
  (`backend/plan_state.py`, `backend/state_authority.py`,
  `backend/plan_status.py`, `backend/routes/verification.py`,
  `backend/routes/plans.py`).**
  Two judgments change here, and both are about what a reader is told
  about a plan that has ended.
  The first is the **verification verdict**. A plan whose phase is
  terminal has ended, so a `plan_verification` row that still says
  `running` is the half that is wrong. The vocabulary is one table
  (`plan_state.TERMINAL_VERIFICATION_CLOSURES`): `completed` earns
  `passed` (the plan reached it — that is what a passed round earns,
  and the repository already settles it that way), `failed`,
  `import_failed` and `postprocess_failed` earn `failed`, and
  `stopped` and `archived` earn `loop_stopped` (the round was cut
  short; it did not fail on its own merits). The reason says which:
  `plan_completed`, `plan_failed`, `plan_import_failed`,
  `plan_postprocess_failed`, `plan_stopped`, `plan_archived`. The
  phases that are the verification's OWN endings (`verification_passed`,
  `verification_loop_stopped`) and the phases that are not an ending at
  all (`verification_failed`, `executing`, the re-queue) are not in
  that table: the first two write their own verdict, and the others
  close nothing.
  The second is the **duration**. `progress_view.runtime.elapsed_sec`
  used to be `now` minus `started_at` for every plan, forever, so the
  duration of a plan that died two days ago kept growing and stopped
  meaning anything. A plan in a terminal phase is now measured against
  the moment it ended — `plan_status._frozen_now` reads the routing
  row's last-write stamp (`terminal_at`) and measures against it — and
  a plan that is still in play is measured against `now`, as before.
  A terminal plan whose end cannot be read keeps the old behaviour: a
  frozen duration is a claim about when the plan ended, and a claim
  nobody can back is worse than a clock that ticks.
- **Two commits with no common ancestor are an error state, not "unknown"
  (`backend/verification_round_scope.py`, `backend/verification_lineage.py`).**
  A round's change set answers "what changed since the previous round", and
  it only means that when both trees descend from a common ancestor.
  `git diff A B` does **not** fail when A and B are unrelated — it compares
  the two whole trees, so the change set becomes "every file changed", every
  reuse decision is refused, and **nothing says why**.  The round ledger
  follows the plan directory while the worktree can be replaced, so a ledger
  written against another repository or another history kept naming a commit
  that had no common ancestor with the tree under test — and the defect
  stayed invisible, because the outcome looked like an ordinary full re-run.
  The change set is now measured from the **merge base** of the two commits,
  and a pair with **no** common ancestor raises `UnrelatedHistoryError`
  instead of answering with an empty change set: an empty change set reads
  as "unknown what changed", and that reading is what let the defect sit
  unnoticed.  A git that cannot answer at all (not installed, timed out,
  broken repository) keeps the "unknown" reading, in that one place, and is
  never confused with "known to be wrong".
  A baseline is now only taken from an instance on the **same lineage**; the
  ledger records the lineage status of every baseline (`verified` /
  `unverified` / `foreign`); only a `verified` baseline survives a rewrite,
  so a baseline migrated from the round-numbered ledger can no longer be
  pinned down for every later round; the round-start check refuses to start
  a round whose tree is not on the base's history; and a round whose ledger
  names another tree is **blocked and reported** rather than quietly re-run
  in full.

- **The merge repair's probe now asks the audit's verdict, not "is the merge
  in?" (`backend/base_drift.py`).**
  A merge whose *result* the merge-result audit rejected became a repair task
  through the same channel as an ordinary conflict repair — and it was given
  the same probe: `git merge-base --is-ancestor <base> HEAD && test -z
  "$(git ls-files -u)"`.  That probe answers "is the merge done?", and for an
  **audit** repair the merge was already done when the task was born: the base
  was in and nothing was left unmerged.  So the probe was green on the very
  tree the task had to fix, the pre-flight read green as "already done",
  skipped the subagent, and the next round built the very same repair task
  again — 123 rounds of it on 2026-12-27, from 00:29 to 00:47.
  The audit repair now carries `_merge_audit_probe_command`: the two facts
  above **and** the audit's own verdict on the current HEAD.  The verdict is
  read from the plan's `merge_audit.json` — an entry whose `head` is the
  current HEAD and whose `status` is `review_passed` or `auto_passed`.  It is
  fail-closed: no record, an unreadable record, no entry for this HEAD, or a
  `review_failed` / `inconclusive` entry all mean "not done", so the
  pre-flight cannot skip the work.  A conflict repair keeps its own probe
  (its criterion really is "the merge is in and nothing is unmerged"), and an
  audit repair with no plan directory carries **no** probe at all — a task
  without a `test_command` is never skipped.

- **The merge audit's record is written when a merge passes, not when the
  loop ends (`backend/verification_agent.py`).**
  The record used to be written only at the end of the audit loop, so a
  server that went down between one merge and the next threw the conclusion
  away: the next boot found no record of the pass and audited every merge
  again.  On 2026-12-27 five merges were audited and passed between 02:29
  and 02:45, the server restarted at 03:23, and the record was gone — the
  next boot re-audited all fourteen merges, about 115 minutes of LLM calls,
  for a conclusion that had already been reached.  Every pass is now written
  down where it is reached (`review_passed`, and the `auto_passed` case), so
  an interrupted audit resumes where it stopped.

- **A restart leaves a plan where the shutdown found it
  (`backend/shutdown_checkpoint.py`, `backend/pause_state.py`,
  `backend/verification_loop.py`).**
  There is one checkpoint file per plan and it carries a single `kind`.  A
  plan whose shutdown took down an execution **and** a verification round has
  room for one of them there, and the sweep used to write the first and skip
  the second — so the verification's own recovery was blind, and the plan
  waited for an operator to promote it by hand (2026-12-27: the round was
  taken down at 00:47 and the plan sat there until 02:27).  The file now
  lists the kinds it covers, and the recovery reads that list.  And a
  **recovered** entry is a ghost — the process that ran the round is gone —
  so the watchdog no longer treats it as a live round: it used to hold such
  a plan for the whole hard cap ("stale hold", every 30 seconds, for an
  hour) instead of letting the round go back to the queue.

- **A resumed round keeps the tree it picked; a fresh round still syncs
  (`backend/verification_agent.py`).**
  Every time the upstream merged a pull request, `origin/main` moved on,
  and a round resumed after a restart synced the base into the tree it was
  verifying — so one round ran over two trees: the scope record named the
  pre-merge HEAD, the verdicts the round had already reached were read as
  its own conclusions, the verification points that had not run yet ran on
  the post-merge tree, and every merge brought a round of merge audit with
  it.  A round that continues an interrupted one now finishes on the tree it
  picked — the drift is left to the close gate, which merges the base in
  once and lets the next round re-run only the verification points the merge
  touched.  "Resumed" is decided by the **round instance** (an instance that
  already ran is one a round is continuing), not by `resume` and not by the
  round number.  A fresh round still syncs, and the round's scope record is
  written **after** the merge, so it names the tree the round actually
  verified.

- **A shutdown-killed read-only task is not an unexpected kill
  (`backend/server.py`, `backend/retry_ledger.py`, `backend/agent.py`).**
  On 2026-12-26 the 18:30 :8000 restart SIGKILLed an execution
  subprocess.  The crash report it left on disk said `killed_unexpected`
  — a signal nobody declared — and the read-only repair task that was
  running was re-launched, once per audit, until the brake tripped and
  a human was asked about a task the server had taken down on its way
  out.  Two framework defects produced that, and both are fixed here.
  **The shutdown did not declare the stop it was about to perform.**
  `stop_intent` is the ledger that tells a crash report whether anybody
  *meant* the death, and every other kill path writes to it before the
  signal goes out; the shutdown did not.  `_shutdown_all_executions`
  now calls `declare_stop_batch` for the pid it is about to signal, and
  for the executors the ledger sweep is about to reap, with the reason
  `server_shutdown` — never `stalled`, which would read as a stall and
  re-launch the task with a shorter timeout.  A declared death is
  `stopped_expected`: the task waits for the resume.
  **A crash record that the task's own completion overtook was still
  read as the task's death.**  `death_class_for_task` returned the
  newest crash record naming the task whatever happened afterwards, so
  the 10:30 crash record judged the task that completed at 10:48, 13:19
  and 14:10.  It now answers `None` when the record's `crashed_at` is
  older than a `task_completed` fact for the same task in
  `executor_facts.jsonl`; a stamp that cannot be read leaves the old
  behaviour in place.
  **A read-only task had no output evidence, so it could never be
  completed.**  `TaskEvidence` now carries `no_file_changes`, filled
  from `files_to_modify` when it is exactly the `__NO_FILE_CHANGES__`
  sentinel, and `has_output_evidence` counts it: such a task hands
  back an answer, not a diff, so "there is no commit" says nothing
  about whether it did its work.  The empty diff was already accepted
  for it at the gate that reads the same sentinel.  A task that names
  real files, or that declares the unknown-modifications sentinel,
  keeps the old verdict.

- **The merge repair prompt now says what "the affected tests" means — and what
  it does not (`backend/base_drift.py`).**
  The repair descriptions used to end with one sentence telling the fixer to run
  only the affected tests and not the whole repository.  The agents that ran
  these tasks read that as "run the directory": one of them ran the whole
  `backend/tests/static_gates` tree twice (177 files, 1500+ cases, 10–25
  minutes each), hit the 60-minute hard timeout and spent 130 minutes on a
  five-file conflict; another ran `backend/tests/static_gates` (1504 passed)
  *and* the whole `backend/tests/unit` (14756 passed) in its first attempt.
  A fixer cannot enumerate "affected" from a slogan, so the criterion now
  lives in one list — `_AFFECTED_TEST_SCOPE_LINES` — that both
  `_conflict_repair_description` and `_merge_audit_repair_description` extend.
  The sentence the two used to share was duplicated by hand, which is how two
  step-lists drift apart.
  The list says: **three classes count** — the conflict files themselves (a
  test file is run directly, a generated file through its generator's
  `--check`, a document or ledger through the gate that cites it); the tests
  that cover those files, found with
  `grep -rl <path> backend/tests/static_gates/`; and the task's own
  `test_command`.  It names the **forbidden commands** —
  `backend/tests/static_gates`, `backend/tests/unit`,
  `backend/tests/integration`, `backend/tests`, bare `pytest`,
  `scripts/run_tests.sh`, the full CI — and says why: 1500+ / 14000+ cases
  with no correspondence to one merge, 10–25 minutes a run, a 60-minute hard
  timeout.  It sets a **ceiling on a single run**: 5 minutes or 50 collected
  cases, then stop and narrow to specific test files.  It forbids the polling
  loop that turns "run the tests" into "wait for the suite".  And it says what
  to do with a red light from somebody else's merge: report it as out of
  scope, and baseline one single file if it has to be proven — never sweep a
  directory to prove it.

- **A plan-delta round that adds without obsoleting anything now has to name the
  verification point it checked (`backend/verification_plan_delta.py`).**
  Replacing a criterion — obsoleting the old verification point and adding the
  corrected one — stays allowed.  A plain addition is the case that needed
  tightening, and the two used to be indistinguishable: `parse_delta_payload`
  checked that a new point carried a non-empty `reason`, and that was the whole
  of it.
  A delta that obsoletes nothing is now a **pure addition**, and every addition
  in it must name the existing verification point it checked: a `VP-0NN` id in
  its `reason` that is still live in the plan.  An addition that names nothing,
  names an id that is not in the plan, or names only an already obsoleted point
  is refused and recorded in `rejected_additions`.  A delta that obsoletes at
  least one point is a **replacement** and is not subject to this threshold —
  the replacement says which old criterion it replaces by doing it.
  The prompt draws the same line: `DELTA_SYSTEM_PROMPT` and
  `build_delta_prompt` now say that replacing an old criterion and adding a new
  one is allowed, while a plain addition has to name the point it checked and
  say why that point does not cover it.  They also say not to start a second
  verification point for a failure the plan already has a point for — that
  failure is verified by the point that failed.
  One case is the prompt's explicit exception to that rule: a defect that a
  whole-repository gate (`full_ci`) surfaced.  When such a gate fails and its
  failure points at one concrete, separately checkable defect, a targeted
  point for that defect is allowed even when the round obsoletes nothing —
  re-running the whole gate is expensive, while a targeted point answers
  immediately.  Its `reason` must name that gate's id and spell out the defect.
  `apply_delta`'s summary carries a `pure_additions` list, so the
  `plan_delta_evaluated` event shows at a glance whether a round added without
  replacing anything.
- **A task whose deliverable the sub-agent committed itself now gets its
  `commit_sha` written back (`backend/agent.py`).**
  The SHA writeback lived at the tail of `_commit_task_changes` and nowhere
  else in the codebase: `rev_parse("HEAD")` →
  `update_task_commit_sha(task.id, sha)`.  A sub-agent that runs `git commit`
  itself never reaches it — the working tree is clean, so the completion path
  deliberately skips the checkpoint commit (an empty commit would only add a
  tree-equal entry to the history), and skipping the commit skipped the
  writeback that came with it.
  On 2026-12-26 one plan's 27 repair tasks showed it: 24 rows in
  `plan_tasks` carried a NULL `commit_sha` while the history held a
  one-to-one `[task-<id>]` commit for every one of them (`repair-24` →
  `72bd2702`).  The commits were there; the rows said nothing.
  The SHA is now read from the **history** when the checkpoint commit is
  skipped: the newest commit whose subject **starts with** `[task-<id>]` —
  the same criterion the empty-diff gate uses, so the two answers about one
  commit cannot disagree.  The tag has to START the first line: a tag that
  appears only in the body, or as the beginning of a longer id, does not
  count.  When there is no such commit nothing is written — HEAD is not a
  guess, it is somebody else's commit.  A repository that cannot be read, a
  `git log` that fails or times out, and a subject that is not valid UTF-8
  all mean "no such commit": the writeback is best effort, and it never
  turns a delivered task into a failed one.  `_commit_task_changes` itself,
  and the condition that skips the checkpoint commit, are unchanged.

- **Reading a task's commit SHA no longer spawns git for a directory that is
  not a repository (`backend/agent.py`).**
  Taking the task's commit SHA out of the history means running `git log` — and
  the lookup used to run it in every directory it was handed, including one that
  is not a repository at all.  `git log` there answers "fatal: not a git
  repository", the answer is discarded, and the only lasting effect is a
  process started for nothing.
  On 2026-12-26 that showed up where it matters: the capacity-wait
  integration test counts every process the retry loop starts, to prove that a
  provider coming back costs a wait and a re-ask and nothing else.  The
  `git log` appeared in that count and broke the assertion.
  The lookup now asks the file system first — `(project_dir / ".git").exists()`
  — and answers "no commit" for a directory that is not a repository root
  without starting anything.  A worktree's `.git` is a file rather than a
  directory, so the check accepts both, and a real PDT `project_dir` is always
  a repository or a worktree root.  The answer is the same as before; only the
  process is gone.

- **A base-drift merge repair task is no longer capped: while the conflict or
  the merge audit is unresolved, the round writes the next repair task
  (`backend/verification_agent.py`, `backend/merge_audit.py`,
  `backend/failure_review.py`).**
  The cap was ten merge tasks per plan.  A plan whose merge tasks kept
  failing stopped there: the round wrote **no** repair task, the verification
  loop was handed no task id, and the plan sat in `base_drift_conflicts` with
  nobody asked to resolve the conflict — the round stopped because the *count*
  was spent, not because the conflict was.  On 2026-12-26 a plan died exactly
  that way: the merge audit failed, the budget was 10/10, and the round
  stopped with `base_drift_conflicts`.
  The cap is gone on both paths.  A merge task that **failed** gets a new task
  under a new id; a merge the audit **rejected** gets a new audit-repair task,
  numbered "第 K 次" so the dispatcher does not read it as a repeat of an
  earlier one.  The number of merge tasks the plan already has is still read —
  it is what numbers that title — but it no longer decides anything.
  `attempts_exhausted` is therefore no longer produced.  Reports written
  before this change still carry it, and `backend/failure_review.py` still
  reads them: an old plan's report has to stay readable.

- **The empty-diff gate now honours a task that declared, in advance, that it
  changes nothing (`backend/agent.py`).**
  Before the gate reads an empty diff as a failure it asks "is this task
  audit-style?", and until now that question had two answers only:
  `verification_only` — stamped by the task generator's post-processing, and
  only for a task that also carries a non-empty `test_command` — and
  `_looks_like_audit_task`, which short-circuits to `False` for **every** repair
  task: a repair that changes nothing leaves the failure set byte-identical,
  and the loop then reports false convergence.
  Neither of them can carry the one signal that says "this task owes no diff":
  the author wrote it down. `files_to_modify` = `__NO_FILE_CHANGES__` is the
  framework's own read-only sentinel — the generator's prompt asks a read-only
  task to declare it, and the write guard already refuses every write for such
  a task.
  On 2026-12-25 a read-only repair task that declared exactly that sentinel,
  with no `test_command` and no `verification_only` flag, was failed by the
  empty-diff gate as `empty_diff_no_changes`; every task that depended on it
  was then held, and the plan loop stopped with nothing dispatchable.
  The gate's `is_audit` now reads the sentinel as well — **at the gate**, not
  by widening the classifier. The repair short-circuit inside
  `_looks_like_audit_task` is untouched, and so are the other two places that
  compute `is_audit` (the pre-flight skip and the audit second pass). A repair
  task whose `files_to_modify` is **not** the sentinel keeps its non-audit
  verdict, and still fails on an empty diff.

- **Cross-round reuse now takes its conclusions from the previous round only,
  and "this round's own conclusion" is answered by the round's identity rather
  than by its number (`backend/verification_executor.py`,
  `backend/verification_round_scope.py`, `backend/verification_worker.py`,
  `backend/verification_loop.py`, `backend/verification_agent.py`).**
  The round **number** is not an identity: `reset_rounds` puts the counter back
  to 1, so after a reset the same number names **two** different rounds — the
  old cycle's round 3 and the new cycle's round 3. Everything that used the
  number as the identity broke on that: the reuse candidate list was "every
  round whose number differs from the current one", the "already concluded in
  this round" judgement read the bucket of the current **number**, and the
  hand-over to the worker filtered the verdicts by their **number**. On
  2026-12-24 that produced a silent skip: a verification point that had
  **FAILED** in the new cycle's round 2 was covered by the old cycle's round 3
  **PASSED**, so the round never dispatched it, reported it as this round's own
  conclusion, and the round passed.
  A round now carries an **instance** — a monotonic number that survives
  `reset_rounds`. The scope record is written per instance
  (`verification_round_scope.json` → `instances`), every verdict is stamped
  with the instance it belongs to, and the worker receives it in its
  environment (`PDT_VERIFICATION_ROUND_INSTANCE`). "The previous round" is
  therefore the instance that ran immediately before this one — **one**
  candidate, found by execution order, not by round number.
  The reuse judgement itself is unchanged: `may_reuse`, `covers_missing_reason`,
  the shared-surface check and the change set are the same four criteria, word
  for word. Only the question "which round do I look at" changed.
  A round that continues an interrupted one keeps the instance it already had,
  so the conclusions it reached before the interruption stay **its own** — and
  the worker hand-over gives it exactly two things: the previous instance's
  verdicts (the reuse input) and, only when it is genuinely continuing, the
  current instance's own.
  Verdicts written before instances existed carry only a round number. They
  are placed in an instance through the legacy mapping, and only when that
  placement is **unambiguous** (the number names exactly one recorded
  instance); an ambiguous or unplaceable verdict belongs to no instance at all,
  so it is neither a reuse source nor "this round's own conclusion" — it is
  re-run.

- **A merge whose result is neither of its two sides is now audited by an
  independent agent before the round verifies it (`backend/verification_agent.py`,
  `backend/merge_audit.py`, `backend/base_drift.py`).**
  The base-drift check answers "is the branch behind its base?"; it does not
  answer "is the merge result what the two sides meant?". Its acceptance
  condition (`git merge-base --is-ancestor <target> HEAD && test -z "$(git
  ls-files -u)"`) is satisfied by **any** merge that happened — including one
  whose conflict was resolved into content neither side wrote. On 2026-12-24 a
  plan merged `origin/main` and resolved `docs/judgment_points.json` into a
  **third** version: neither the base's 985 entries, nor ours' 985, nor
  theirs' 986, but a 1261-entry machine-generated census, over two
  hand-curated lists. The tree was green and thirteen verification points blew
  up in the next round.
  The verification round now runs a **merge-result audit** in its preflight,
  right after the base-drift check and before the binary-freshness check. The
  classification is **deterministic** (git plumbing, no model): for every path
  the two sides changed, the base / ours / theirs / result blobs are compared,
  and the result is trivial when it is one of the two sides. A result that is
  **neither** side (`synthesized`) — or one where a side's edit was dropped
  back to the base (`dropped_change`) — is judged by an **independent agent**
  that is given the merge, the four blobs, the three diffs and the repository
  to look at. Its answer is checked against a contract, and an answer that
  does not satisfy it is asked again once, with the reason attached.
  **Fail-closed**: an auditor that cannot be reached, or that never answers in
  shape, blocks the round (`reason: "auditor_unavailable"`) instead of letting
  it pass.
  A failure blocks the round and becomes a **repair task** through the existing
  base-drift repair channel, with a title of its own
  (`合并结果审计未通过 <base>：修正 N 个文件的合并结果（第 K 次）`) so the
  dispatcher does not read it as a repeat of the plain conflict repair for the
  same base, and with a description that names the audit's findings and says
  what the fix is: re-resolve the merge against base/ours/theirs, keep **both**
  sides' intent, and do not replace curated content with generated content.
  Only **first-parent** merges are in scope: `git rev-list --first-parent --merges HEAD`
  — the base repository's own pull-request history is not this plan's business. The
  merges a plan already carried when the audit started
  looking are recorded as a **baseline** and never reviewed
  (`backend/merge_audit.json` in the plan directory), and a merge whose
  reviewed files have not changed is not reviewed again: a pass is not paid
  for twice, and a failure blocks again with the same findings.

- **A verification round interrupted by a restart is resumed by the automatic
  entry, and the verification points it already answered in that round are not
  asked again (`backend/verification_loop.py`, `backend/verification_executor.py`,
  `backend/routes/verification.py`).**
  After the shutdown checkpoint began covering delegated rounds (the previous
  change), the restart recovery still did not resume the round: the recovered
  record is a **ghost** (`verification_status=running`, `recovered=True`,
  no live thread) and the automatic entry's duplicate-start guard read only the
  status, skipped the round, and left it owned by nobody while an empty executor
  exit stamped the plan `completed`. The manual `/start` route had demoted
  exactly this ghost to `pending` since 2026-10-20; the automatic route now
  does the same, and a **refusal** (a genuinely live round already owning the
  plan) sets `outcome.refused` so the plan is not promoted to `completed`
  underneath the round that owns it. The `resumed` answer the manual route
  made is carried across the hand-over instead of being dropped, so an
  interrupted **round 1** is not dispatched as a fresh round. And a conclusion
  already recorded in this round now says `already_concluded_this_round`
  before any earlier round is consulted (gated by the definition fingerprint,
  so a rewritten point is still asked again), instead of being reported as
  `prev_verdict_missing` / `changed_intersect` and re-dispatched.

- **A delegated verification round now gets a shutdown checkpoint, and a
  judgment chunk's conclusion is kept on disk (`backend/verification_agent.py`,
  `backend/server.py`).**
  Two places where an interrupted verification round lost what it had
  already paid for.
  **The shutdown checkpoint did not cover the delegated round.** The writer
  was handed only the legacy in-process round table and picked plans by a
  `verification_status` of `running`; a delegated round's record is the
  worker handle (process / role / epoch / token / plan_dir, no status
  field), so it was skipped, got no `pause_state.json`, and the next boot's
  recovery scan had nothing to requeue — the round had to be started by
  hand. `_shutdown_checkpoint_pass` now passes a view that adds the
  in-flight delegated rounds (their handle's process still running,
  synthesised `verification_status=running` and the round number read from
  the record or the row), so a round the server takes down is written down
  and resumed at the next boot.
  **The judgment phase's chunk conclusions lived in memory only.** They are
  written down as each chunk passes `_validate_judgment_chunk`:
  `judgment_chunk_cache/<sha256(prompt)>.json` under the plan directory, an
  atomic write carrying the version, the round and the chunk ids. A
  judgment that is entered again in the same round reads the entry back,
  re-validates it against the chunk contract, and uses it instead of asking
  the model again; a changed result changes the prompt hash and therefore
  does not hit, and another round's entry is not used.

- **A judgment chunk's question is now asked in a session that survives the
  process that asked it (`backend/verification_agent.py`).**
  The chunk cache above saves a chunk that came back **whole**; it cannot
  save one that was still being asked, so a chunk interrupted mid-question
  had to be asked from nothing again — and on 2026-12-23 one chunk was
  still running when the SIGTERM arrived.
  The chunk's question now goes out inside a session whose id is kept in the
  plan's own sidecar (`.pdt-sessions.json`), through the last two of the
  stages the executor uses for a task (`agent._make_task_session`): a
  recorded id names a session that exists and is re-opened (`--resume`),
  and with nothing recorded the id is **pinned** (derived from the plan,
  the round and the chunk's prompt hash) and written down **before** the
  dispatch, so the process that comes next finds it. The key is
  `judgment:<round>:<sha256(prompt)[:16]>`, so two chunks of one round get
  two sessions, another round gets its own, and a chunk whose results
  changed gets a new one. The verdict set is unchanged: a chunk that comes
  back whole is still checked against the chunk contract by
  `_validate_judgment_chunk` before it is used.

- **A failed repair-task generation on the post-repair path is retried, not drained (`backend/verification_loop.py`).** When the repair generator broke (a provider call timed out or returned nothing usable) while failures were pending, the orchestrator reported `repair_generation_error` with an empty task list. The main loop had always told that apart from "nothing to repair" — record `repair_generation_failed`, ask a human on `empty_parse`, retry in the next round — but the post-repair callback `_on_repair_complete` read only `repair_tasks`, so a generation failure took the "no repair tasks — routing to executing to drain" dead end: the executor found nothing, the chain looped back, and the round budget ran out under `max_rounds_reached`. The callback now makes the same distinction, in the main loop's own order (pending RP-* repair tasks from the DB are merged first): it records the failure, asks on `empty_parse`, asks before a budget-exhausted terminal, and otherwise re-enters the next round to retry the generation. The same callback's dead end is aligned too: a round that really has failed points but zero repair tasks (and no generation error) now asks a human and closes as `failures_without_repair_tasks` instead of routing to `executing` to drain.

- **A `code_review` verification point must name the file it reviews, and
  the judgment chunk's answer is normalized before it is checked
  (`backend/verification_plan_delta.py`, `backend/verification_agent.py`).**
  Two contract holes on the judgment surface, closed by the same shape of
  fix — the thing has to say what it is about, and a wrong answer is
  refused **before** it can be sealed.
  **The review target belongs to the criterion.** The subject check reads
  the review target from `expected_result` — the only repository file the
  criterion names and that really exists — so a `code_review` point whose
  criterion names nothing but a function name, a `<fake>/...` placeholder,
  or a tool script mentioned in passing had the *tool script* taken for the
  review target, and a verdict that did not mention it was re-judged
  FAILED. `covers_paths` is the point's **scope**, not the authority on
  what was reviewed, so the fix is on the generating side: when a
  `code_review` point is **added**, `vp_definition_gaps()` now refuses
  one whose `expected_result` names no repository path at all
  (`vp_definition_gap_code_code_review_no_review_target`), and — when the
  round's changed files are known — refuses one that names a file this
  round did not touch. The refusal is scoped to **generation**: the
  dispatch guard keeps its old behaviour for the points already in a
  plan, so a criterion written before this rule is not retroactively
  refused. The delta prompt and the initial plan prompt both
  teach the shape ("review target: `tests/security/example.py` — …"), and the
  delta
  prompt's task list now carries each new task's `files_to_modify`, so the
  model can name the file it is supposed to be reviewing. A point that
  cannot name its review target never gets an id: it is refused **before**
  the id is handed out, like a `full_ci` point without a `ci_entry`.
  **An answer in another shape is the same answer.** A chunk document was
  asked for, but a model can answer with a bare verdict
  (`{"id": ..., "status": ...}`) or with the verdicts as a top-level
  array. Both are normalized into the document shape and then checked by
  the ordinary rules; a bare verdict is accepted only for a chunk that
  asked about **exactly one** id and is about **that** id, so the
  truncated-answer shape (one verdict standing in for several ids) is
  still refused. **A chunk that never came back whole leaves its last
  answer behind**: the failure carries a truncated excerpt of the raw
  answer (at most 800 characters), so the log says *what came back*, not
  just that something did not.

- **The in-flight and requeue status vocabularies lose the two words the
  persisted column never carried (`backend/verification_loop.py`,
  `backend/server.py`, `backend/shutdown_checkpoint.py`).**
  `repairing` and `rerunning` were the legacy in-flight words of an
  earlier design. Nothing writes them into `verification_status` any
  more — the repair phase keeps the round's own verdict and the next
  round says `running` — and the closed vocabulary the repository
  enforces on the persisted column (`_VERIFICATION_STATUSES`) does not
  contain them either. So at boot, where the status is read off the row,
  those two members of the requeue set could never match: they were dead
  words in a live set. The in-flight set is now `running` alone and the
  requeue set is `running` / `failed`, and **no reachable state changes
  its answer**: a row that says `running` and a row that says `failed`
  are requeued exactly as before.
  **The formal protocol model now states the rules the code actually
  applies.** The model speaks the product's closed status vocabulary word
  for word. The startup scan restores a round's in-memory record only
  from what there is to restore it from — the plan's runtime state, or
  the shutdown checkpoint that proves the round was interrupted — and a
  `running` row with neither is left alone on purpose, because a row
  that says `running` while the plan is doing something else is not a
  live round. The terminal writer reads the **durable** evidence — the
  fresh verification shutdown checkpoint on disk — and not the
  in-process mark, which dies with the process while the write it guards
  outlives it. The conformance test now asserts that the two sides
  **agree**, on the recovery and on the crash writer alike, instead of
  pinning a difference between them.

- **A verification round the server takes down with it is INTERRUPTED, not
  crashed — and the startup recovery that requeues it now actually runs
  (`backend/verification_loop.py`, `backend/routes/verification.py`,
  `backend/server.py`).**
  A round that is in flight when the backend is SIGTERM'd is **put down**,
  not broken: it said nothing about the product, and a crash verdict
  (`failed` / `post_repair_verification_crashed`) is a terminal answer
  about the product. That verdict used to be written anyway, because the
  worker's exit was read as "failed" whenever the *operator* had not
  stopped the plan — the server's own kill was not one of the answers the
  writer knew about.
  **The worker's exit is now classified against the shutdown.** A non-zero
  exit while the server is going down (or while the plan carries a fresh
  `server_shutdown` verification checkpoint) is an **interruption**, and the
  round ends without a terminal verdict. The operator's stop keeps its own
  word and the shutdown's has its own, so the two are still told apart on
  the way up.
  **The crash verdict is now refused while the interruption is unaccounted
  for.** The post-repair callback's catch-all, the pure-split chain's
  catch-all and the main loop's catch-all ask the question before they
  write: was this round interrupted? A round that really crashed still ends
  as `failed` with its own reason — the guard is one-sided, and it may only
  excuse a shutdown it can **prove**.
  **The verification side now carries the same shutdown evidence the
  execution side has carried since 2026-09-23.** `server._begin_shutdown()`
  marks every verification round that was in flight, and the plan's own
  record answers "did the server go down under this round?" for the writer
  that judges the dead worker. Across a restart, the checkpoint on disk is
  the evidence.
  **The startup recovery reads the plan's own row.** It used to read it
  through a reader that answers `None` for every plan whose optional
  `runtime_state` column is NULL — and in production that column is NULL
  for **every** plan, because nothing on the normal verification path
  writes it. So the scan skipped every plan, and both recoveries it
  carries (the shutdown requeue and the "a `failed` the racing writer left
  behind" recovery) had never run once in production. The row's own status
  and start stamp now come from a reader that does not depend on that
  column, so a fresh `server_shutdown` checkpoint requeues the plan and
  takes the erroneous crash terminal with it. A plan with no runtime state
  and no checkpoint is still **not** loaded into memory — that behaviour is
  unchanged.

- **The automatic verification entry resumes the round it was given, and
  the reuse judgement reaches every earlier round — not only the one above
  it (`backend/verification_loop.py`, `backend/verification_executor.py`,
  `backend/verification_round_scope.py`, `backend/verification_agent.py`).**
  The automatic entry (the "execution finished → verify" hand-off) started at
  **round 1**, always: only the manual `POST /api/verification/{id}/start`
  endpoint ever asked which round to run. So a plan whose verification round
  3 had been interrupted by the server's own shutdown came back as "round 1":
  `init_round(round_n=1)` overwrote `plan_verification.round` (3 → 1), the
  reuse judgement then looked for "round 0" and found nothing to reuse, and
  all 42 verification points were dispatched again against a tree that had
  already been verified three times.
  **Both entries now ask the same question the same way.** The automatic
  entry resolves its round through `routes.verification._resolve_start_round`
  — the manual entry's judgment — so an interrupted or parked round
  (`running` / `loop_stopped` / `waiting_for_quota`) is resumed **in place**,
  a genuine checkpoint resumes the round it names, and a round that really
  finished is followed by the next one. A plan that has never been verified
  still starts at round 1, and the plan's own round number is no longer
  overwritten.
  **A resumed round gets its own conclusions back.** The handover that
  carries the parent's verdicts to the worker includes the resumed round's
  own verdicts, so a verification point that already has a conclusion in
  that round is not dispatched again.
  **The reuse source is every round other than this one — not only
  `current - 1`.** The candidates are scanned from the highest round number
  down, and each is judged against **its own** commit (that round's recorded
  `head_sha`) up to the current HEAD; the first candidate that passes the
  criteria is the source, and the ledger names it (`reused_from_round`). A
  candidate with no known commit is skipped — the safe side is a re-run.
  The criteria themselves did not change: PASSED, a usable `covers_paths`,
  disjoint from the change set, no shared surface.
  **A round's baseline falls back to the nearest round below that knows its
  commit.** The baseline used to come from round N-1 only, so a missing N-1
  record left the change set unknown ("nothing changed" is not "unknown")
  and every later reader fell back to a full re-run. A baseline that is
  already on record survives a rewrite, and the change set is computed from
  it again.

- **A verification round is judged in small blocks, and the framework
  assembles the report (`backend/verification_agent.py`,
  `backend/prompts.py`).**
  The round's 98 results used to go out as three batches (48 / 39 / 11),
  and each batch asked the model for **one whole report**. One answer of
  37-59KB of characters is past the output token limit: two of the three
  runs hit it, the CLI resumed, and the resumed half was concatenated onto
  the truncated first half. The parser then cut the first *inner* object it
  could pair up out of that broken document, so the round received a single
  verdict (`{"id", "status", "actual_result", "evidence"}`) where it expected
  a report — and three rounds in a row died on
  `Missing required field: overall_status` and fell back to a deterministic
  report.
  **The model is now asked for one small block at a time, and the framework
  assembles the JSON.** The round's results are cut into chunks of at most
  four verification points (`JUDGMENT_CHUNK_MAX_ITEMS`, with a character
  budget and a retry budget beside it — all three are named constants), each
  chunk is asked on its own, and each chunk's answer is checked on its own:
  its top level must be the chunk document, its ids must be exactly the
  chunk's ids, and each verdict's status must be one the framework knows.
  The report's outer layer — `overall_status`, `summary` and the roll-up of
  the requirement deviations — is now **computed by the framework** from the
  entries (the same derivation the accounting layer uses, so the entries
  stay the evidence); the model is asked for verdicts, not for a verdict
  about the verdicts.
  **A bad block costs that block.** A chunk that comes back truncated,
  malformed, short of the ids it was asked about, or carrying a made-up
  status is asked again **by itself**, with the reason in the second ask;
  the chunks that already came back whole keep their verdicts, and the
  round is not started over. Only when that chunk's own retries are
  exhausted does the round fall back to the deterministic report built from
  the executor's own results — whole, and with the evidence of what never
  came back travelling with it. A truncated-and-resumed answer (the
  concatenation the CLI produces) is no longer mistaken for a valid one: it
  fails the chunk's shape check, and the chunk is asked again.
  **The existing guardrails keep their semantics**: `_drop_unasked_verdicts`
  still drops a criterion the round never asked about (the chunk is asked
  again first, and an id that keeps coming back is dropped rather than
  thrown away with the round), the verdict-set completeness check still
  refuses a short set, and `_seal_single_batch_judgment` /
  `_merge_judgment_parts` / `_derive_overall_status` /
  `_attach_failed_assertions` / `_persist_fallback_report` are unchanged.
  The judgment prompt's **rules and evidence rules are unchanged**; only its
  output format is rewritten for the new protocol.

- **A verification round's progress reaches the database while the round is
  still running, and the cross-round reuse judgement is a stage of its own
  (`backend/routes/verification.py`, `backend/executor_facts.py`,
  `backend/verification_worker.py`, `backend/verification_executor.py`,
  `backend/verification_agent.py`,
  `backend/state_machine/repositories/verification_repository.py`,
  `backend/notifications/cards.py`).**
  A verification round runs in a child process. The child writes its
  verdicts and its progress as **facts**; the parent applies them to
  `state.db`. Until now the parent applied them **once, after the child
  exited** — so a round that ran for ninety minutes showed an empty
  `plan_verification` row for ninety minutes, `/api/verification/{id}/progress`
  answered `404 verification not started`, and the Feishu card showed
  nothing at all. A running round and a dead round looked the same.
  **The parent now pumps while the round runs.** Every few seconds it reads
  the facts that arrived and applies them, so the round's verdicts and
  progress are in the database, on the endpoint and on the card while the
  round is still going. The read is **incremental** — the parent keeps the
  byte offset it stopped at, so the fact file of a long plan (tens of
  megabytes) is not re-parsed on a timer; a half-written fact is left for
  the next read rather than lost. The cursor is written to a small sidecar
  next to the plan, so a parent that lost its handle (a restart) resumes
  where it stopped instead of appending the same verdict twice.
  **The live pump judges nothing and moves nothing.** It does not mark the
  round's stage (the round is still *waiting for the worker* while it runs),
  and a pump that fails is logged and forgotten — the child's exit status is
  the fact, and the pump must neither interrupt nor delay it.
  **The cross-round reuse judgement is now a normalised round-level stage**
  (`backend/verification_executor.py`, `backend/verification_worker.py`).
  It runs before anything is dispatched and produces one record per
  verification point — reused or re-run, with a fixed reason
  (`reused_from_round`, `already_concluded_this_round`, `no_previous_round`,
  `prev_verdict_missing`, `prev_not_passed`, `no_round_scope`,
  `shared_surface`, `changed_intersect`, and the missing-scope reason
  verbatim) and the round the conclusion came from. The framework computes
  it — no model is asked — and it says out loud what used to be invisible:
  how many verification points actually ran and how many were taken from the
  previous round. **Which points are reused does not change** — the reuse
  criteria and the `reused_from_round` bookkeeping are untouched; only the
  judgement is now said out loud.
  **The judgement reaches the plan's state through the same channel as
  everything else** (`backend/state_machine/repositories/verification_repository.py`):
  it lands in `progress_state` under a `reuse` key, and the live progress
  view **merges** into that column instead of replacing it — a progress
  write no longer erases the judgement (and vice versa). `/progress` serves
  the judgement, and the card shows one line: how many points were reused
  and how many run again.
- **The base-drift merge budget is ten, and a round that refuses to write a
  repair task says why (`backend/verification_agent.py`,
  `backend/failure_review.py`).**
  On 2026-12-22 a long-running plan was stopped
  by a base-drift conflict with eight conflicting files, and the guard refused
  to write a repair task because the plan had already had five base-drift merge
  tasks — the budget was three. The round blocked, the plan failed, and the
  failure review's suggestion was the fallback sentence ("re-run the
  verification or look at it by hand"), so nobody could see that the budget was
  the reason. `MAX_BASE_DRIFT_MERGE_ATTEMPTS` is now **10**: the bound stays
  (an unbounded retry is the endless stream the guard exists to stop), but a
  plan that meets the same drift over several rounds no longer runs out of
  budget in three rounds. The counting rule is unchanged — a completed merge
  still counts, because it is a merge this plan had.
  **A refusal is now a fact the report carries.** When no repair task is
  written, the reason travels with the blocked report
  (`base_drift_conflicts.base_drift_repair_task_declined`): the attempt budget
  is spent (`attempts_exhausted`, with the attempts and the limit), the task
  could not be built, or it could not be stored. The blocked report's summary
  is rewritten to fit the 300 characters the failure review reads its first
  paragraph in — it used to list the conflicting paths and be cut mid-path, so
  the operator read half a file name instead of the reason.
  **The failure review now says what really happened**
  (`backend/failure_review.py`): a `base_drift_conflicts` stop gets its own
  suggestion — the repair task that exists, or the attempt budget that ran
  out, or the plain "resolve the conflict by hand and re-run" — instead of the
  fallback sentence, which asks for a re-run that cannot pass. The review also
  reads the round from the report's `_metadata.current_round` when
  `_metadata.round` is absent (the verification writes the former), so a
  review is no longer filed against round 0.
- **The binary-freshness check is single-flighted per verification round
  (`backend/verification_agent.py`, `backend/binary_freshness.py`).**
  Until now every verification point of a round ran its OWN freshness
  scan over the whole tree — on a pure-Python tree that is a pure-Python
  `stat` sweep over every tracked file, so N verification points
  scanning at once fight over the GIL instead of running N times faster
  (measured on this repository: 1 thread 2.8s, 2 threads 5.8s, 4 threads
  15.6s, 8 threads 148s, 22 threads over 280s; a round with 61
  verification points sat silent for 698 seconds before its first
  `binary_freshness_pass`).
  **Within one round the tree is now scanned ONCE** and every caller —
  the round-start preflight and every verification point — receives the
  SAME `FreshnessReport` object, through the new
  `_FreshnessCheckCoordinator`. A successful rebuild invalidates that
  shared verdict once, and the re-scan that follows is shared the same
  way, so a round costs at most two real scans (first look, post-rebuild
  re-scan) instead of one per verification point.
  **What does not change: the evidence.** Every verification point still
  logs its own `binary_stale_detected` / `binary_stale_blocked` /
  `binary_freshness_pass` audit line, and still gets its own verdict:
  the shared object is the computation, not the record. A stale binary
  still BLOCKs every point that judges it, and a fresh one still lets
  every point through.
  One consequence worth naming: after a rebuild that FAILED, the round's
  second look reuses the first verdict instead of sweeping the tree
  again — the tree did not change, and the verdict (stale) is the same
  either way.
- **The empty-diff gate now counts a deliverable the sub-agent COMMITTED, and
  a task that already committed may re-run with an empty diff
  (`backend/agent.py`).**
  `git_manager.get_changed_files()` reports the *working tree*
  (`index.diff(None)` plus `untracked_files`), so a sub-agent that ran
  `git commit` itself left the tree clean and the executor concluded "this
  task produced nothing" — while the deliverable sat in the history all
  along. The change set is therefore counted a second time, from the
  attempt's baseline, so a commit counts as the change it is. The exclusions
  stay the ones the gate already owned: the runtime's own bookkeeping
  (`plans/`, `tmp/`, `.pdt/`, `*.lock`, `*.log`) and the plan's `tasks.json` /
  `tasks.lock` are never a deliverable.
  Separately, a task that already has a `[task-id]` checkpoint commit may
  re-run with an empty diff — that is a legitimate no-op re-run, because the
  commit IS the durable record that the work was done, and that record stays
  true after a reset and a fresh baseline. Without a prior commit nothing
  changes: an empty diff on a first-run task is still a failure.
  **A refused-write marker now belongs to the attempt that made it.** The
  Edit/Write guard records every refused path in a per-TASK file and the
  executor reads that file back when it classifies a failure, so a marker
  left by attempt 1 was read back as attempt 2's own fact and the task was
  reported as an undeclared write it never made — with the retry hint
  pointing at the wrong mistake. The marker is dropped at the start of every
  attempt, before the sub-agent runs, so the only refusal a classification can
  see is the current attempt's.
  New tests: `backend/tests/unit/test_empty_diff_sees_committed_work.py`.
  `docs/framework-map/annotations.json` and `docs/framework-map/graph.json`
  are updated for the line references this change moved.
  **The change set is now this task's own.** A path another task
  demonstrably owns — a sibling in the same micro-layer that committed
  it under its own `[task-<id>]` tag — is excluded, exactly as the
  undeclared-write gate excludes it; counted, such a commit made a task
  that produced nothing look productive, and the gate waved it through.
  **A committed deliverable no longer buys an empty checkpoint commit.**
  The completion path asked for a checkpoint commit unconditionally, and
  `git add -A` + `index.commit` on a clean tree does not fail — it writes
  a commit whose tree equals its parent's, and the executor wrote that
  commit's SHA back as the task's `commit_sha`. The commit is now
  written only when the tree holds something to record.
  **And the `[task-<id>]` tag has to START the commit message.**
  `git log --grep` matches anywhere in the message — the body included —
  so a commit that merely mentioned the tag used to satisfy the "this
  task already delivered" check; the subject is now matched by hand,
  from the start of the message.

- **The verification/repair loop's seven framework defects are fixed
  (`backend/verification_loop.py`, `backend/verification_agent.py`,
  `backend/verification_executor.py`, `backend/verification_worker.py`,
  `backend/verification_round_scope.py`, `backend/agent.py`,
  `backend/quota_resume.py`, `backend/routes/verification.py`).**
  A repair re-entry resumes the persisted authoritative round instead of
  resetting to round 1, and a quota recovery resumes the interrupted or
  parked round instead of skipping it; `released_rounds` is an audit trail
  only. A repair run writes its `stop_reason` on exit (`server_shutdown`
  on a graceful shutdown) and clears a stale one on start, and the boot
  reconcile recognises a shutdown-parked repair/verification run, puts the
  plan back into a phase that can be started automatically and releases
  the scheduler slot. Quota recovery treats an `unreadable` reading as
  unavailable, honours `wait_sec` as the earliest resume time, and parks
  with `quota_unreadable` while every routed provider stays unreadable.
  FAILED/DEFERRED results always enter the judgment — when the input
  exceeds the budget it is split into separately judged batches and
  merged — and the merge gate rejects a missing, duplicated or unknown id.
  Verification plan generation declares `covers_paths` on every new point
  (fail-closed), and the worker's reuse seeding reads the previous round's
  verdicts so `reused_from_round` can be counted.

- **A `files_to_modify` entry may name a directory, and it is read as a
  claim on that subtree (`backend/agent.py`, `backend/file_claims.py`,
  `backend/coding_tool.py`, `backend/file_lock_broker.py`,
  `backend/verification_rules.py`).**
  Until now every entry was read as one file name and a directory entry was
  refused, so a task building a greenfield tree (`backend/app/db/`) had no
  legal way to declare it and was failed as an undeclared write after doing
  the work. A directory claim (an entry ending in `/`, or naming an existing
  directory) now covers every path below it at a path-separator boundary —
  `backend/app/db/` covers `backend/app/db/schema.py` and not
  `backend/app/db2/x.py`. The write guard, the undeclared-write gate, the
  micro-layer conflict planner, the lock broker and the VP-006 audit all use
  the same coverage/overlap rule from `backend/file_claims.py`; two claims
  conflict when one covers the other, so a directory claim serialises with a
  task touching a file under it while two different files in one directory
  still run in parallel. A degenerate directory claim (project root, empty,
  absolute, or containing `..`) is refused before any lock is taken.

- **The terminal judge now says what happens to the round's failed
  verification points, and the framework carries that out
  (`backend/verification/terminal_analysis.py`,
  `backend/hitl/terminal_decision_port.py`,
  `backend/verification_plan_delta.py`, commit `bec57b75`).**
  The judge's answer used to be able to say only "the criterion has to be
  rewritten", and the rewriting was left to somebody else — the one
  conclusion nobody in the loop can act on, because the party that has to
  write the new criterion is the party that read the failure. The answer now
  carries a `disposition`: `obsolete` (the criterion does not hold and is
  retired), `keep` (it still holds) and `add` (the replacement verification
  points, written as complete definitions rather than titles). The
  disposition is a **partition** of the round's failed points — every one of
  them is decided exactly once, by exactly one of the two lists — and a
  `revise_criterion` answer that does not carry one is **refused**: the
  analysis is dropped and the round falls back to the factual question, so
  the criterion is never left for somebody else to rewrite.
  The execution side reads the disposition out of the decision's sidecar
  record and turns it into a **plan delta**: the `obsolete` points are marked
  obsolete, the `add` points are added with their own definitions (and with
  their own `covers_paths`, which `backend/verification_plan_delta.py` now
  carries through instead of dropping it on the way to the plan file), and
  the `keep` points are left exactly as they were — still standing on the
  root-cause chain, because they are still standing between the plan and the
  human. **No verification point is ever edited in place**: a criterion that
  does not hold is retired and replaced, never rewritten. A decision
  recorded before the disposition existed falls back to the old behaviour
  (every failed point obsoleted), and a delta that changes nothing is
  reported as a failure rather than as an empty success.

- **A verification sub-agent now judges one verification point by that
  point's own criteria, and by nothing else
  (`backend/verification_subagent.py`, commit `bec57b75`).**
  The verdict answers exactly one question: does **each** criterion in THIS
  VP's `Expected result` hold in this tree? A `FAILED` has to name which
  criterion does not hold, quoting it; when every criterion holds, the
  verdict is `PASSED` — even when the sub-agent saw other problems, which go
  into `reasons` as observations instead. The whole-tree gate being red,
  other tests being red, another VP failing, PRD-level global acceptance
  criteria (e.g. "the whole-tree gate has zero failures", "PR CI is green")
  and repository-level rules (`AGENTS.md`) are **not** grounds for this point
  to fail: a local Phase 1 point judged by the whole tree reports a failure
  that is not the one it verifies. Whole-tree acceptance belongs to the
  Phase 2 `full_ci` / `e2e` points, or to the point that owns that
  criterion.

- **Verification points generated, reused, or added by a plan delta now get
  `covers_paths` inferred from the repository paths their text names explicitly
  (`backend/verification_agent.py`, `backend/verification_scope_backfill.py`).**
  `may_reuse` requires a non-empty scope, so a VP that neither declared one nor
  derived it from its `source_task_ids` re-ran every round — the generation
  path's `create_empty=True` gave every VP the key, often as `[]`, and nothing
  ever filled it. After `_attach_covers_paths`, the generation path, the
  on-disk reuse path, and the plan-delta guard (`_plan_delta_guard`, before the
  delta is persisted) now run the deterministic text inference from
  `verification_scope_backfill` for VPs whose `covers_paths` is missing **or
  empty**. Existing non-empty scopes are never overwritten. The new
  `fill_empty=True` switch keeps the stock-backfill semantics
  (`fill_empty=False`, existing keys including empty lists untouched) intact.
  The repository root is the plan's `tasks.json` `project_dir`, the nearest
  `.git` ancestor of the plan directory, or the agent's `project_dir` as the
  last fallback; when no layout can be discovered
  nothing is written — an empty scope means "rerun every round", the safe side.

- **Existing verification plans can now be backfilled with `covers_paths` so
  cross-round verdict reuse applies to them
  (`backend/verification_scope_backfill.py`).**
  Verification points generated before `covers_paths` existed have no scope,
  and `may_reuse` requires a non-empty scope, so those plans re-ran every
  verification point on every round — one plan's round 1 had 49 PASSED
  verdicts and not one was reused. The new module derives directory prefixes
  only from paths the VP text names explicitly (resolved against the
  repository layout plus the plan's `tasks.json`), in the same
  `covers_paths_for_files` / `normalise_prefix` shape the reuse predicate
  reads. Ambiguous, unresolved or placeholder mentions are left out: an empty
  scope means "rerun every round", the safe side. Existing `covers_paths`
  are never touched, the fill is idempotent and writes no other field, and
  every inferred scope carries an auditable `basis` string in the CLI's JSON
  output (`--covers-out`; `--apply` writes the plan).

- **A resumed verification round keeps the verdicts it already has, instead of
  re-running every verification point (`backend/verification_worker.py`,
  `backend/routes/verification.py`).**
  On 2026-12-19 a plan's verification round was interrupted by a quota window
  and resumed in a new worker process. The worker's in-memory verdict table
  started empty, so the executor's hydration saw no verdicts, `completed_vps`
  stayed empty, and `BaseExecutor.run` dispatched every verification point of
  the round again — including the ones the interrupted process had already
  marked PASSED. On a resume the parent now reads this round's persisted
  verdicts out of the worker's sandbox copy of the state database (latest
  verdict per VP, filtered to this round) and hands them to the worker as a
  JSON sidecar beside the sandbox database; `FactVerifRepo` loads that sidecar
  on `resume=True` and returns those verdicts from `summary()` without
  emitting them as facts. A fresh round (`resume=False`) still starts from an
  empty table and runs every point.

- **A verdict that arrives wrapped in a one-element array, or carrying one
  escape sequence JSON does not define, is read as the verdict it is
  (`backend/verification_subagent.py`, `backend/utils/json_repair.py`).**
  On 2026-12-16 the VP-076 round of one plan was judged "verdict
  unparseable" twice and then `UNKNOWN` — not because the model had said
  anything unclear, but because its final message carried a backslash in
  front of a backtick inside a JSON string (the model was quoting a
  Markdown sample), and because the reply the parser settled on was an
  array rather than the object. `parse_llm_json` now drops the backslash
  of an escape sequence JSON does not define — the character it escaped
  stays, and every legal escape unit, an escaped backslash included, is
  kept verbatim — so the verdict object decodes instead of the reply's
  prose array standing in for the payload. `parse_verdict_to_dataclass`
  now unwraps a top-level array that holds exactly one object and reads
  that object; every other array shape (empty, several objects, an
  element that is not an object) is still refused, with the same "top-level
  JSON must be an object, got list" reason as before. The field contract
  is not relaxed either way: the `verdict` vocabulary and the required
  `evidence` are as strict for the wrapped object as for the bare one.

- **A point the executor could not judge is no longer re-judged by the
  judgment layer (`backend/verification_agent.py`, `backend/prompts.py`).**
  On 2026-12-16 two verification rounds each carried one point whose
  executor verdict could not be parsed, so the ledger recorded it as
  `UNKNOWN`. The Phase-3 judgment layer has no `UNKNOWN` in its
  vocabulary — it only has PASSED / FAILED / SKIPPED / PARTIAL — so it
  guessed: one point became `FAILED` (with a requirement deviation
  registered on top of it) and one became `PARTIAL`. Both rounds then
  took the failure path, raising a repair task and asking the operator
  about a deliverable nobody had found anything wrong with. The ledger
  is the authority and it now speaks first: an entry whose ledger status
  is `UNKNOWN` is restored to `UNKNOWN` / `infra` / `deterministic`
  whatever the judgment layer wrote, and its requirement deviation is
  dropped — a deviation is a verdict about the deliverable, and this
  point carries none. The five-step restore that reads the entry's own
  words is unchanged for every point the ledger did not mark `UNKNOWN`.
  The judgment prompt now says the same to the model: a point marked
  `UNKNOWN` must be written as `UNKNOWN` — never as a deliverable
  defect, never as a requirement deviation.

- **A round in which every criterion the plan still asks for passed is no
  longer failed by a retired criterion's stale verdict
  (`backend/verification_agent.py`, `backend/verification/orchestrator.py`,
  `backend/verification_loop.py`).** On 2026-12-15 a verification round 3
  judged 56 points and all 56 passed — yet the report said `FAILED`, because
  it carried three entries the round never judged: three criteria the plan
  had retired in round 1, one of them holding the *old* verdict from three
  days earlier. They came from the Phase-3 judgment layer, which has the
  tool access to read the plan file and the previous round's report off disk
  and wrote entries for criteria it was never given — the round's own
  ledger held exactly 56, and the round log has no execution event for any
  of the three. Three layers now hold the line. The judgment layer may
  judge the round's results but may not add criteria: entries about points
  the round never asked about are taken out of the report, and the round's
  verdict is re-derived from what is left (the entries are the evidence).
  The criteria layer decides the round by its own void-aware counts: a
  report whose `FAILED` verdict is *entirely* about retired (or never
  defined) criteria is a report about nothing the plan asks for, so the
  round passes — while a live failure, a requirement deviation, and a
  report that says `FAILED` without a single failed entry all keep their
  previous behaviour. The auto-loop asks the orchestrator for the same
  void-aware failure set, so a retired criterion is no longer reported as
  a failure item and no longer opens a dead-end question to the operator.

- **A `full_ci` criterion is no longer judged by matching script names
  (`backend/verification_plan_delta.py`, `backend/verification_agent.py`,
  `backend/vp_definition_audit.py`, `backend/prompts.py`).** The rule that
  required every script named in `expected_result` to appear in `ci_entry` is
  gone, and its gap code `VP_DEFINITION_GAP_CODE_CI_ENTRY_SCRIPT_MISMATCH`
  with it; the replacement carries `VP_DEFINITION_GAP_CODE_CI_ENTRY_SEMANTIC_MISMATCH`.
  That rule was a proxy metric — it compared names, not what the entry
  actually does — so it reported a criterion whose entry hands over to
  another script as missing that script (the hand-over is real: it is the
  entry script's own body that makes it), and it let a criterion through
  when the named script was empty, unnamed, or merely mentioned in a
  comment. The replacement reads the entry script's body and the scripts it
  delegates to (`exec` / `source`), asks the model whether the entry really
  executes what the criterion claims, and accepts a negative answer only
  with a `file:line` citation — a comment is not evidence. The audit fails
  open: a provider failure, a timeout, an inconclusive answer and a verdict
  without a citation all leave the criterion dispatchable; only an explicit
  `consistent: false` with a citation blocks it, through the same
  `criterion_defect` path a formal gap takes. The rule applies to every
  `full_ci` criterion rather than to one plan, and the audit runs on the
  `low` tier (`vp_definition_audit`).
  `backend/tests/unit/test_vp_definition_semantic_audit.py` pins the
  delegation walk, the verdict handling and the dispatch wiring.
- **The finishing stage now re-verifies after a merge: the tree it delivers
  must be the tree that was verified.** (`backend/postprocess/reverify.py`,
  `backend/postprocess/orchestrator.py`, `backend/postprocess/executor.py`)
  After a merge item and before the push item, the finishing stage compares
  the current head with the head the last verification round recorded
  (`verification_round_scope.json`, the last round's `head_sha`). Same head →
  **the re-verify is skipped** and the evidence records why (the tree did not
  change); different, or the verified head is simply unknown → the whole-repo
  gate the plan declares runs once (`verification_plan.json`, the `ci_entry`
  of the `verification_method == "full_ci"` point, run through the
  verification round's own runner and budget). A gate that does not come out
  green → the item fails and the finishing stage stops there, so the squash /
  commit / push / PR items after it do not run at all. A plan that declares no
  gate entry → the re-verify is skipped with the reason recorded — **not a
  failure**. **The judgment really changed**: the finishing stage used to
  check nothing but the base alignment (`git merge origin/main` had long been
  replaced by that check), and a merge item whose book names another base is
  a **real** merge — the tree it produced was never verified again before it
  was pushed.

- **The quota park now survives the last six branches between the
  provider and the park arm (`backend/verification_agent.py`,
  `backend/verification_subagent.py`, `backend/verification_executor.py`,
  `backend/verification_loop.py`, `backend/verification_plan_translator.py`,
  `backend/coding_tool.py`, `backend/routes/verification.py`).** The park
  above is reached only if the provider's refusal survives every layer
  between it and the round's park arm AS ITSELF. Six branches did not let
  it, and each turned "come back later" into a verdict about the product:

  * the re-dispatch of a blocked verification point caught every exception
    and built a `FAILED` envelope from it — the typed signal included. That
    envelope travelled into the round's results table
    (`_merge_rerun_results` / `_record_rerun_verdict`), so the round read
    as CONCLUDED and the park arm never fired. The signal now leaves the
    re-run as itself, and the re-run produces no verdict for a point it
    never reached (`_dispatch_vps_again`);
  * the scene gate's refusal (`SceneProviderUnavailable` — no HTTP request
    ever answered it, so it is not an `ApiError`) was not classified at
    all: the plan generation turned it into a minimal plan, the report
    generation into a fallback report, and the verification point's own
    dispatch into a `FAILED` verdict. The two capacity reasons
    (`all_candidates_skipped` / `no_capacity`) now join the typed signal
    everywhere the verification side asks the one shared classifier
    (`quota_exhaustion_signal`); the configuration reasons
    (`no_tier_match` / `chain_unresolved`) are not waits and keep their
    old handling. The classifier's context resolution (which providers
    the scene routes to, and what the live reading says about them) moved
    next to the classifier itself (`quota_exhaustion_signal_for_tool`), so
    it is no longer written out again per caller;
  * the re-dispatch of a deferred gate layer gathered with
    `return_exceptions=True` and never looked at the result list, so the
    quota was dropped there and the layer was still recorded as dispatched
    — a `DEFERRED` layer in the report that had never run. The signal now
    leaves the dispatch, and the layer stays "not run"
    (`rerun_deferred_gate_layers`);
  * the park moved the plan's routing phase into `waiting_for_quota` even
    when the repository REFUSED the park — `mark_parked` refuses a
    terminal row (the operator's own `loop_stopped`) silently, logging
    only `verification_park_refused`. The row then said "stopped" while
    the phase said "waiting for quota", and the resume path only reads
    rows that are parked (`select_parked_plans` filters the terminal ones
    out), so such a plan could never be resumed. The park now writes the
    row, READS IT BACK, and moves the phase only when the row really
    stopped there; a REFUSED park writes nothing at all and says so
    (`_park_verification_round_for_quota`, `_move_plan_to_quota_wait`);
  * a park that could not be RECORDED — no verification row to park, or a
    database that could not be read or written — used to write nothing
    either, so the round's own facts went on saying "running": the
    in-memory record and the side-channel snapshot were parked only after
    the row had stopped there. A round that had really stopped for quota
    was then read as a live one, and the death latch wrote it off as a
    dead round (the 2026-11-15 failure). Those two facts are this
    process's own files, not the database's, so a park that could not be
    recorded parks them anyway; the routing phase still stays where it
    is, because a phase that promises a resume the row cannot back
    promises one that cannot come (`_park_verification_round_for_quota`);
  * the hard-timeout split caught every exception and answered "do not
    split", which the caller records as a `timeout` verdict — a statement
    about the verification point, made by a provider that had no room to
    say anything (`_llm_split_vp_on_hard_timeout`);
  * the plan translation wrapped the refusal in `TranslationError`, and
    the route answered `422 verification_plan_translation_failed` — a
    permanent judgement about a human-reviewed document, for a provider
    that was merely out of room. The refusal now leaves the translator as
    itself (`_call_tool`) and the route answers "wait": the plan is
    parked in `waiting_for_quota` and the caller is told to come back
    (`verification_waiting_for_quota`).

- **A parked verification round can be resumed again, and a quota
  exhaustion in Phase 2 is no longer turned into a failed verdict
  (`backend/verification_loop.py`, `backend/verification_agent.py`,
  `backend/routes/verification.py`, `backend/coding_tool.py`,
  `backend/verification_executor.py`).** The quota park described above
  left the closed loop open in seven places; two of them made the park
  unreachable in the first place:

  * the park wrote the `plan_verification` row and the side-channel
    snapshot, but the plan's OWN routing phase stayed
    `verification_running` — and `routes/verification.start_verification`
    admits a plan whose routing phase is `waiting_for_quota` and refuses
    everything else (`verification_running` is admitted only when the
    round that owned it is provably dead). So every resume answered
    `409 STATE_NOT_ALLOWED`, before the window was even consulted, and a
    restart did not help because the phase is on disk. The park now moves
    the routing phase too, through the state machine and on the same path
    the executor's own park takes (`routes/execution._enter_quota_wait`:
    `PlanState.transition_to` first, the forced write when the phase has
    no declared edge into the wait phase);
  * `run_full_verification` caught the typed quota signal
    (`capacity_wait.QuotaWaitExhausted`) and turned it into a FAILED
    envelope — every verification point written FAILED and the envelope
    persisted as `plan_verification.execution_results`. The round then
    carried on into Phase 3 and reported `overall_status = FAILED`, a
    statement about the product that the providers never had room to make;
    and because the round looked CONCLUDED, the orchestrator's park arm
    never fired. The signal now leaves the round as itself, so the round
    above parks on it.

  The other five: the reap's quota branch left the round's handle and its
  long-lived SQLite connection behind, so the watchdog reaped the same
  round every 30 seconds and replayed its verdicts from the start;
  `_chain_quota_wait` answered `manual_topup` for a chain with one member
  whose reading is missing, while the executor's own rule requires EVERY
  member to be a hard cap — the two sides now agree about the same chain;
  `verification_executor._run_single_vp`'s quota arm was dead code (the
  production dispatch goes through the `_item_runner` closure), so it is
  gone and the comment that pointed at it now names the arms that actually
  carry the signal (`verification_agent._run_single_vp_async` and
  `base_executor`'s item layer and gather); and a parked round now ends
  TERMINAL, so the services it started are reaped instead of staying
  resident for the whole quota window.

- **A verification round that runs out of provider quota is now parked, not
  failed (`backend/verification_agent.py`, `backend/verification_loop.py`,
  `backend/coding_tool.py`, `backend/capacity_wait.py`,
  `backend/agent.py`).** The executor has always had a complete answer for
  "the provider ran out of budget": it waits the window out, writes a
  `waiting_for_quota` marker, does **not** fail the task, and the plan is
  resumed later under the same round (`backend/agent.py`'s
  `_stop_reason_for_quota_wait`). The verification side had no such answer:
  its two LLM error paths retried three times and then raised a plain
  `coding_tool.ApiError`, which the verification loop's catch-all recorded as
  `post_repair_verification_crashed` — a TERMINAL failure. A five-hour quota
  window therefore read to the operator as "your plan is broken". The
  verification side now raises the **same typed signal** the executor waits
  on (`capacity_wait.QuotaWaitExhausted`, built by the one shared classifier
  `coding_tool.quota_exhaustion_signal`), and the verification loop parks
  the round under the same word the execution side parks under
  (`plan_status.QUOTA_WAIT_PHASE`): the round number and the verdicts it
  already collected are kept, and the resume
  (`quota_resume.resume_verification`) continues that round in place. The
  KIND of the wait is read from the **live quota reading** and never from
  the vendor's wording — a refusal that says "402 insufficient balance" is
  a five-hour window when the reading says `exhausted_tier='five_hour'` with
  a `resets_at`, and the wait length is the time left on that window; a
  reading that cannot be read gets the conservative default cooldown
  (`PDT_QUOTA_UNREADABLE_COOLDOWN_SEC`, defaulting to the capacity
  machinery's own default) and never claims that a person has to top
  anything up. The scene gate that decides whether a fleet at a hard cap may
  escalate now names the verification scene as well
  (`coding_tool.QUOTA_PARK_SCENES`) — that scene has a reader that can pick
  the work up again, which is what makes parking it safe; PRD, architecture
  and refine still have no such reader and keep their old behaviour. The
  set of refusal reasons that count as capacity refusals now lives in one
  place (`coding_tool.CAPACITY_WAIT_REASONS`) and both the executor and the
  verification side read it.

- **The quota park is now REACHABLE in production
  (`backend/verification/orchestrator.py`, `backend/verification_worker.py`,
  `backend/verification_subagent.py`, `backend/verification_executor.py`,
  `backend/base_executor.py`, `backend/routes/verification.py`,
  `backend/provider_routing.py`).** The entry above made a quota-starved
  verification round park — and five places turned the typed signal into
  something else BEFORE the layer that parks ever saw it, so on the
  production paths the park was unreachable and the round still read as
  a failure:

  * the orchestrator's catch arm wrote the round's TERMINAL status
    (`verification_status='failed'`) first, and the repository's
    non-terminal write refuses a row that already reached a terminal
    status ("the first ending wins") — so the park that followed was a
    no-op, `quota_resume.select_parked_plans` filtered the row out, and
    the round was never resumed;
  * the default production executor is a CHILD PROCESS, and the signal
    died in it: the worker reported `FACT_ROUND_FAILED` and exited `1`,
    the parent read that as `status='failed'` and raised a plain
    `RuntimeError`, and the arms that park the round never matched. The
    ending now crosses the boundary as its own exit code
    (`verification_worker.EXIT_QUOTA_WAIT`) and its own fact
    (`verification_worker.FACT_ROUND_QUOTA_EXHAUSTED`), carrying the kind
    of the wait and how long the window says is coming, so the parent
    parks with the child's own answer;
  * the per-VP sub-agent turned the signal into `Verdict(FAILED, infra)`
    — a statement about the DELIVERABLE, made by a provider that had no
    room to say anything about it — and the executor's own layers turned
    it into a failed item. The signal now travels up through the VP
    layer, the executor layer and the layer gather, unchanged;
  * the manual single-round start (`POST /api/verification/{id}/start`
    with `auto_fix=false`) wrote `failed` instead of parking, and now
    parks through the SAME helper the auto-loop parks with;
  * the classification read ONE provider's reading —
    `current_call_provider`, which is `None` when the refusal came from
    the scene gate and a label nobody meters when it named a plan — so
    the answer was the conservative `WAIT_UNKNOWN` while the executor's
    chain resolution could say `manual_topup` or name the real window.
    The wait is now classified from the WHOLE scene chain, resolved by
    the ONE shared resolver (`provider_routing.provider_chain_for_scene`)
    the executor uses, so the two sides answer the same refusal the same
    way.

  Nothing about the round's own judgement changed: a round that ran out
  of budget still produces no statement about the product, and the
  verdicts it already collected are still kept.

- **The failure review is retired by the authority's own phase write, and by a
  rewind (`backend/routes/execution.py`, `backend/plan_state.py`).** The
  authority writes the phase inside its own transaction
  (`state_authority.start_stage`) and the legacy mirror reads it back, so the
  mirror's transition is a no-op (`current == phase`) and the retirement that
  rides on a transition never ran: a plan started again from a failure phase
  (`POST /api/execution/{id}/start`, `POST /api/plan/{id}/lifecycle/start`)
  kept its review pending — and a pending review is what the scheduler's
  admission reads, so the plan stayed at `hitl_pending`.
  `PlanState.reset_to` — the regenerate paths (`POST /api/prd/{id}/regenerate`
  and its arch / test siblings) — is a phase write too, and did not retire
  either. Both now call the one shared rule
  (`failure_review.retire_failure_reviews_on_phase_change`) **after** the
  write landed.
- **The two panels show one set of failure reviews, and a sidecar that names
  another plan's decision is not a row at all
  (`backend/routes/scheduler.py`, `backend/failure_review.py`,
  `backend/routes/failure_review.py`).** 「等待中」 listed the decisions the
  sidecars named (one per plan) while 「待你审核」 listed every open
  failure-review decision: a plan with two pending reviews therefore had one
  row on one panel and two on the other, and the orphan — the older question
  that still holds the plan's schedule shut — was only on one of them. The
  selection is now computed once per request and both panels take it. A
  decision that belongs to **another** plan is a fact, not a doubt, so it
  answers `foreign` instead of `unknown`: a copied sidecar no longer puts a
  row on the other plan's panel, where it could never be answered and never
  go stale.
- **The four readers agree about a review that is not a question any more
  (`backend/failure_review.py`, `backend/routes/failure_review.py`,
  `backend/routes/scheduler.py`).** A sidecar that named a row the store does
  not hold (`missing`) was hidden by the two panels and handed out — with its
  `decision_id` — by the detail view and the read-only endpoint, so the
  operator held a button that answered with a 404. All four now say the same
  thing, and the vocabulary they judge by is exported
  (`failure_review.__all__`), while the scheduler route no longer imports
  names it does not use.
- **The answer to a terminal-state question settles the other questions about
  the same task, and the state is part of the question's identity
  (`backend/agent.py`).** The duplicates were settled only on the `hitl`
  branch of the audit — but an answer that has landed makes the brake hold
  the task for resume, so that branch is never taken: the operator answered,
  the two remaining questions stayed pending, and the task stayed blocked
  (`hitl.service.blocked_task_ids`) for good. The settlement now lives in the
  **answer's** path. And the question is identified by the state it is about:
  a pending `agent_aborted` question is no longer reused for a `crashed`
  event — the answer is filed against the state, and the brake reads the
  answer by state, so reusing one would file the answer against the wrong
  state and the same evidence would be asked about again and again.

- **The failure review is retired by one rule, on every phase write, and only
  once the write landed (`backend/failure_review.py`,
  `backend/plan_state.py`,
  `backend/routes/verification.py`,
  `backend/plan_scheduler/engine.py`).** The retirement used to hang on the
  plan state's transition machinery alone, so a plan that left a failure
  phase by a **forced** write (`PlanState.force_set_phase` — the crash
  recovery and the repair dispatch) or by the routing repository's
  compare-and-set (`POST /api/verification/{id}/start`, the scheduler's
  re-adoption) kept a pending review — and a pending review is what the
  scheduler's admission reads, so the plan stayed at `hitl_pending` until
  somebody happened to poll the panel. The rule now lives in one place
  (`failure_review.retire_failure_reviews_on_phase_change`) and every
  phase write calls it, **after** the write landed: a write that was
  swallowed — the database was busy, the CAS was refused — leaves the row
  on the old phase, and a review retired anyway would hide a question
  about a failure the plan is still in. The rule also judges both sides
  of the comparison by `is_failure_terminal_phase`, so a phase carrying
  stray whitespace counts as the failure phase it is, and the plan's
  identity is its **directory** rather than the `plan_id` a legacy
  `plan_state.json` may name — retiring by that id retired another
  plan's question.
- **A retired failure review is settled, not paused: it cannot be answered
  and it is not shown any more (`backend/failure_review.py`,
  `backend/routes/scheduler.py`, `backend/routes/failure_review.py`,
  `backend/routes/hitl.py`).** A retired review was settled as `paused`,
  which is an **open** state: it holds the scheduling gate shut
  (`hitl.service.BLOCKING_STATUSES`) and `answer_decision` accepts an
  answer to it — and that answer resumed the plan through
  `_submit_resume`, so an old notification or an old tab could queue a
  plan that had already left the failure phases. It is now settled as
  `unroutable`: the question is not asked, it does not hold the schedule
  shut, answering it is a `409`, and it is no longer listed by
  `GET /api/hitl/{plan}/decisions`, rendered in the detail view or handed
  out by `GET /api/plan/{id}/failure-review`. A review whose plan left
  the failure phases is also **only hidden once it has been settled**: a
  settlement that failed (the database was busy, the disk was full)
  leaves the question pending, and a pending question is still a
  question — hiding it would hide the problem the operator still has to
  see, and the plan would not be held behind it any more either.
- **The answer to a terminal-state question is consumed
  (`backend/retry_ledger.py`, `backend/agent.py`).** The question the
  framework asks about a task that died is *"what should happen to it?"*
  — and nothing read the answer: it sat in the decision table, `skip`
  and `relaunch` had exactly the same effect (none), and the same crash
  evidence was asked again and again. The answer is now recorded in the
  task's retry-ledger entry, against the state it was given for, and the
  brake reads it from there (`retry_ledger.apply_retry_brake`): `skip`
  (and `abort_plan`) settles the task — it is not re-launched and nobody
  is asked about it again — while `relaunch` grants exactly one more
  attempt, and when that attempt has been given the answer is spent and
  the task is settled the same way. The same crash evidence is therefore
  asked about once.
- **A failure review is asked, shown and retired by one rule
  (`backend/failure_review.py`, `backend/routes/scheduler.py`,
  `backend/plan_state.py`).** The announcement gate and the read side used
  two different vocabularies: the announcement fired in every terminal
  phase (`completed` and `archived` among them) while the read side only
  kept a review in the failure-shaped ones — so a failure could be
  announced and then retired by the first poll that read it, and the
  operator was told about a failure and could find nothing to read. The
  two sides now share one named set (`FAILURE_TERMINAL_PHASES`), and the
  phase is normalized before it is judged (`plan_state.normalize_phase`
  plus the `plan_lifecycle` stage aliases), so a row that still carries
  `terminal_failed` is judged as the phase it stood for. A retired
  (`unroutable`) review is no longer reused by a later announcement of the
  same round — the new failure gets a new question — and it is no longer
  listed in the 「待你审核」 queue, so the two panels show one set. The
  retirement now also happens on the **phase write**
  (`backend/plan_state.py`): a plan that leaves the failure phase retires
  its review there instead of only when somebody polls the panel, so a
  plan is no longer kept out of the schedule by a question nobody has
  answered yet. A decision that does not belong to the plan is never
  retired, and a settled one is never written a second time.
- **The historical duplicates of a terminal-state question are settled, and
  the audit reads the decision table once (`backend/agent.py`).** The
  de-duplication stopped a *new* duplicate from being asked, but the rows
  an earlier version left behind were still there: three pending questions
  about the same task, all of them holding the task out of the schedule, so
  answering one of them changed nothing. The audit now settles the other
  pending questions about the same task as `unroutable` — the question was
  never put to anybody, and a settled question does not hold the schedule
  shut (`paused` would: a paused question still blocks). The audit reads
  the plan's decisions once and hands them down, instead of reading the
  whole table once per task, and the vocabulary of the open decisions is
  the service's (`hitl.service.OPEN_STATUSES`) rather than a second copy
  of it.
- **A failure review waits only while the plan is still in a failure, and one
  task is asked about only once (`backend/agent.py`).** A failure review is a
  question about a plan that **failed**, but the read model listed every
  announced failure whose decision was still `pending` without ever asking
  where the plan had got to — so a plan that had since been restarted, had
  finished, or had entered the finishing stage kept a row on the panel and a
  question in the 「待你审核」 queue about a state it was no longer in. The
  phases that count are now one named set (`backend/failure_review.py`:
  `FAILURE_TERMINAL_PHASES` — `failed`, `stopped`,
  `verification_loop_stopped`), and both panels filter by it through the same
  call, so they cannot disagree about one question; a review whose plan has
  left those phases is retired as `unroutable` — the question is no longer
  asked, it no longer holds the schedule shut, and it can no longer be
  answered. Separately, the terminal-state audit asked its question
  unconditionally, so a task that crashed repeatedly put an identical
  question on the panel once per crash; it now reuses an open question about
  the same task, and the answer to a question is consumed rather than
  ignored — see the entry on the terminal-state answer below.
- **A clean merge's re-verify runs synchronously, and only a dispatch that
  has not come back yet is a hand-off (`backend/verification_loop.py`).**
  The close gate starts the next round *inline* — the tree changed, so the
  round that just passed says nothing about the tree that is about to be
  delivered — and the gate used to call every one of those "a hand-off". So
  a round that had already ended left the plan's services running for ever
  and its phase stuck at `executing`: nothing reaped them, and the phase
  was never settled. The re-entered round now reports which kind of ending
  it had — it dispatched work of its own, or it ended — and the two early
  exits that end it without a verdict (the round's services were not
  usable; the service-owner claim was refused) now end their round as
  terminal instead of leaving the services to nobody. A pause whose kill
  did not land is no longer read as "the operator stopped this round": the
  executor went back to running, the round ran, and its empty repair is
  counted again. The consecutive-empty-repair streak now ends with EVERY
  exit that ends the base-drift episode — a dirty tree, a failed merge, a
  conflict that became no task, and the guard's own "three in a row" — so
  the next episode starts with its first chances instead of inheriting the
  old count. A counter that could not be written now says so (with the
  plan, the verification point and the attempt) instead of failing
  silently, a streak that is already zero is not written again, and "the
  conflict became a task" has one implementation instead of two names.

- **The passed exit now says which kind of exit it was, the close gate's
  dispatch is counted like the other two, and a round the operator stopped
  is not counted as an empty repair (`backend/verification_loop.py`,
  `backend/task_status.py`, `backend/server.py`,
  `backend/routes/execution.py`, `backend/routes/plans.py`).** A round that
  passed leaves the verification loop in one of three ways — it ended, it
  was refused, or it handed the work over — and from the outside they used
  to look the same. So the repair callback ended its round as terminal even
  when the close gate had just dispatched a merge executor, and its
  `finally` reaped the plan's services: the merge was about to use the very
  services the reap took away from underneath it — the same defect this
  PR fixed on the auto-loop path. The passed exit now returns which kind of
  exit it was, and the callback derives its terminal flag from it. The close
  gate's base-drift dispatch is now wrapped in the zero-progress guard like
  the other two dispatch sites, so "three empty dispatches in a row stop the
  plan" holds on that entry point too. A round the operator **paused or
  stopped** is no longer counted as an empty repair: the pause writes no
  verification status, so the guard read the round as running, and three
  pauses were enough to stop the plan and ask a human about a merge the
  operator had killed on purpose. The consecutive-empty-repair counter counts
  *consecutive* repairs, so it now ends with the episode it belongs to — a
  base that is aligned again, or a plan that passed, clears the streak;
  otherwise the next episode's first empty repair landed on three and
  stopped the plan. And the "will this row ever run again?" vocabulary has
  one source: the terminal task statuses now come from
  `backend/task_status.py` everywhere they were spelled out a second time,
  and the extra `obsolete` one copy carried is gone — `obsolete` is the
  operator's delta action, not a status a row can carry.

- **The base-drift zero-progress guard now counts what it can actually read,
  and the close gate's merge dispatch is a hand-off (`backend/verification_loop.py`,
  `backend/verification_agent.py`, `backend/agent.py`, `backend/task_status.py`,
  `backend/state_machine/repositories/verification_repository.py`,
  `backend/state_machine/repositories/plan_task_repository.py`).** The
  consecutive-empty-repair counter used to live in the round's
  `plan_verification.results` envelope, and `init_round` clears that
  envelope on every round — so every round read the counter back as zero,
  the bound of three empty repairs was never reached, and the guard was a
  guard in name only. The counter now lives in the plan's `executor_state`
  blob, the one column a round boundary does not clear, written through a
  single merge-inside-one-transaction writer (`merge_executor_state`) so
  another writer's key is never dropped. A round that **parked** for quota
  is no longer counted as an empty repair and its park reason is no longer
  rewritten into `base_drift_conflicts`; a `voided` or `superseded` merge
  task — which the executor will never run — no longer counts as progress.
  The close gate's base-drift dispatch now hands the loop's `outcome` over, so
  it is a hand-off rather than a terminal exit: the services the merge is
  about to use are no longer reaped underneath it, and the plan's phase is
  no longer stamped `completed` while the merge executor is still running.
  The write-back check for a merge task now reads the **executor's** own
  terminal-status set (one truth, in `backend/task_status.py`), so a row the
  executor will never run again (`failed`, `superseded`) is not handed out
  as a task. The base-drift human question offers its own answers, and the
  default is the one the code really performs when nobody replies — the plan
  stays stopped and waits for a human — instead of "retry the generation",
  which the code stopped doing three rounds earlier. And the terminal
  verdict is now written even when the question could not be created or the
  asker raised: a plan that stopped without a verdict is a plan nobody
  picks up.

- **The base-drift merge task is now written by the parent process, and a
  repair round that made no progress is now counted
  (`backend/verification_loop.py`).** The verification worker is a child
  process: it was handed a temporary copy of the state database, so the
  base-drift merge task it wrote landed in that sandbox and never in the
  database the repair executor reads — the executor found no open task,
  exited 0, and the plan looped. The parent process now writes the merge
  task itself, through the same "a conflict becomes a task" implementation
  (`backend/verification_agent.py`), and reads the row back before it hands
  out a task id: `persist_conflict_repair_task` returns `False` when the
  row cannot be read back or is already terminal, and
  `_persist_base_drift_repair_task` hands back no id at all in that case, so
  "the task was written" and "the executor will pick it up" can no longer
  look alike. A repair round whose merge task is still `pending` when the
  executor returns has made no progress — the executor picked up nothing —
  and is now counted as such; three consecutive empty repair rounds stop the
  plan (`base_drift_never_progressed`) and open a human exit instead of
  starting another round.
- **A requirement deviation now means the same thing on EVERY exit
  (`backend/verification/orchestrator.py`,
  `backend/verification/verification_report_reader.py`,
  `backend/verification_agent.py`,
  `backend/hitl/terminal_decision_port.py`).** The previous entry gave the
  deviation one definition on the reader and the judgement path, but a
  dozen exits still asked their own question — "did this round fail?" —
  and each of them read the FAILED entries only. One report therefore had
  a different answer per exit, and the exits that swallow a deviation
  swallow it **silently**: the round stops, no repair task is built, and
  the requirement is still unmet with nobody told. Thirteen consequences
  are fixed here:

  * **A round with a deviation is never a round that "judged nothing".**
    `DEFERRED` / `INCONCLUSIVE` / `UNKNOWN` / environment-blocked entries
    say "this point was not asked"; a deviation says the opposite — the
    round **did** reach a verdict about the deliverable, and the verdict
    is "this point does not do what the requirement asked". The
    judged-nothing exit (`loop_stopped`, `environment_blocked`) and the
    all-infra exit (`infrastructure_unresolved`) now count the
    **counted** deviations, so a deviation keeps its repair path. The
    infra terminals are still put to a human — the environment ate some
    points, and that is the operator's business either way.
  * **The terminal fallback card and the CPEA archive show the
    deviation, not the point's own `PASSED` / `ok`.** A deviating point
    is in the failed list, so the card that names it must not say it
    passed. The deviation's own type, description and severity are
    written instead, from the same source the terminal analysis reads.
  * **The HITL terminal path keeps the deviation marker.** The
    conversion from the terminal record to failed-VP records copied only
    the id, the title, the priority, the verdict and the class, so the
    assembler could not tell a deviating point from an ordinary one,
    fell back to the point's **own** command — the check the point
    **passed**, which is what a deviation is — and the executor's
    pre-flight read that green command and skipped the sub-agent. That
    path writes `plan_tasks` directly, so no negative control stood
    between it and the executor.
  * **An environment-blocked point's deviation is not a verdict about the
    deliverable.** The point was never asked; the other two restore paths
    (INCONCLUSIVE / UNKNOWN) already dropped such deviations, this one
    did not, and a round with nothing but a blocked point was upgraded
    from `SKIPPED` to `PARTIAL` — a partial verdict about a point nobody
    looked at.
  * **A deviation that says the CRITERION is broken is a
    `criterion_defect`, and buys no repair task.** The rule is
    deterministic and reads the deviation's own description: it names one
    of the plan's fields (`ci_entry` / `evidence_command` /
    `test_command` / `expected_result` / `verification_method`) or says
    the criterion itself is wrong → `criterion_defect` → the repair gate
    refuses it (as it refuses the same point's FAILED verdict) and the
    operator is asked instead. Otherwise it stays a
    `deliverable_defect` and keeps its repair task. The rule is
    deliberately **narrow**: a deviation the rule cannot place is still
    a deliverable defect, because silently dropping a deviation costs
    the whole requirement while a mis-classified one costs one repair
    round. The real report `plans/20261101-80` says exactly this about
    its VP-022 ("`ci_entry` is an absolute path outside the repository …
    this one is a criterion/command defect").
  * **The deviation's label is not empty.** The label read a `type` key
    the export's records do not carry (they carry `deviation_type`), so
    the evidence line the repair prompt reads said nothing at all.
  * **The terminal failed list drops a deviation about a point the plan
    never defined.** The FAILED side of that list subtracted the voided
    points; the deviation side did not, so `VP-999` came back into the
    list of what a human has to decide about.
  * **Both readers say the same thing.** The inlining reader stamped the
    point's green command onto a deviation record while the path-based
    sibling never carried a runnable command for one — the hole the
    negative control needs reopened the moment the framework went back
    to the inlining reader.
  * **The triage payload carries EVERY deviation of a point**, not the
    first one. A point can carry several deviations, each naming a
    different thing the deliverable got wrong, and the judge was asked
    to classify a failure it could only read half of.
  * **The verification plan is parsed once per round.** It was re-read
    on every question — the triage asks once per point, the failure-set
    builders ask again, the deviation export asks once more.
  * **`confirmed_defects` and `failure_class_counts` count the
    deviations.** A report whose failures were all deviations wrote
    `confirmed_defects: []` and a table of zeros, so a reader could not
    tell it apart from a report with no failures at all.
  * The orchestrator no longer imports `SOURCE_DETERMINISTIC` — the
    failure class is decided by the reader's one export, and an unused
    import made it look as if the orchestrator decided it too.

- **There is now ONE definition of "this round failed"
  (`backend/verification/verification_report_reader.py`,
  `backend/verification/orchestrator.py`,
  `backend/verification_agent.py`,
  `backend/repair_generator.py`).** The previous entry made a requirement
  deviation reach the **repair candidates**; the judgement, the terminal
  list, the fingerprint, the negative-control gate and the triage payload
  each still had a failure set of their own, and one report therefore had
  five answers. Five consequences are fixed here:

  * **A round with deviations is not a passed round.** `_derive_overall_status`
    now reads the report's `requirement_deviations`: a round whose points
    all passed but which deviates from the requirement is `PARTIAL`, not
    `PASSED`. Before, the report said `PASSED`, the orchestrator's
    `PASSED` branch short-circuited on it, and the repair path never ran.
    The report's own `overall_status` is re-derived from the same
    function, so the file cannot claim a round was fine while the same
    file lists the deviations.
  * **The negative control no longer refuses a deviation's repair.** The
    point's own check **passed** — that is what a deviation is — so its
    command is green on the pre-repair tree by construction. The gate read
    that green as "this task does not verify the defect", refused the task
    (`rejected_unverifiable`), and handed it back to a generator that could
    only produce the same green command again: the deviation bought **no**
    repair task and the round parked on `failures_without_repair_tasks`.
    A deviation's failure is proved by the verification report, so the
    gate now **skips** such a task and records
    `negative_control_skipped_requirement_deviation` — neither green nor
    red. The repair task for a deviation no longer carries the point's own
    (green) command, so the executor's pre-flight cannot skip the repair
    either. A point that **FAILED** *and* deviated keeps its command and
    its gate unchanged.
  * **A deviation about a point the plan never defines is not a repair
    candidate.** `definition_missing` is computed by the same rule the
    FAILED path uses, so the deviation is judged `criterion_defect` and
    refused by the repair gate, exactly like the same point's FAILED
    verdict.
  * **The terminal list and the triage payload see the deviation.** A
    point whose own check passed but which deviates is named in the
    terminal "failed points" list (it used to be filtered out because its
    newest entry said `PASSED`), with the deviation's description
    attached; and the triage payload carries the deviation's description,
    type and severity as this round's failure evidence instead of
    `status: PASSED, actual_result: ok`.
  * **A deviation has a fingerprint, so the same-fingerprint cap reaches
    it.** A deviation repeated across rounds now hits
    `_MAX_SAME_FINGERPRINT_REPAIRS` and is escalated to a human, instead of
    being repaired for ever.

  All of them read the deviations through one export —
  `verification.verification_report_reader.requirement_deviation_entries` —
  so the reader, the failure history, the fingerprint builder, the terminal
  list and the triage payload cannot disagree about which points failed.

- **A requirement deviation now enters the repair path like a failure
  (`backend/verification/verification_report_reader.py`,
  `backend/verification/orchestrator.py`).** The verdict surface has
  counted `requirement_deviations` as failures for a long time —
  `_extract_failed_ids` reads them — but the **repair candidates** were
  collected only from `verification_results`, so a round whose failures
  were all deviations produced **no** candidate at all. The round then
  reported that there was nothing to repair, and the auto-loop wrote the
  terminal `failures_without_repair_tasks` verdict: the plan was handed
  to a human over failures the framework could see but would not act on.
  `extract_failed_vps_with_paths` and its inlining sibling
  `extract_failed_vps_from_report` now read the deviations as failure
  candidates — a deviation is a `deliverable_defect`, it carries its
  description as the failure text and its report pointer as the evidence
  path — and `_extract_failed_vps_with_evidence` carries the deviation
  into the failure history that the next round's repair prompt reads. A
  point that is both FAILED and deviant stays **one** failure, not two.
  `_judge_and_split` no longer splits a deviation: splitting asks "is
  this point too big to check in one piece", while a deviation says "the
  point checks out, but the deliverable does not do what the requirement
  asked" — the criterion is fine and the product is wrong, so the point
  is reworked whole. The round now says out loud which deviations it
  treated as failures.
- **A parent task that depends on its own sibling subtask no longer spins the
  scheduler (`backend/agent.py`).** `_build_layers` holds a sibling subtask back
  until its parent has been scheduled, while the parent's in-degree only
  reaches zero once the sibling has been emitted — so a parent that declared
  its own sibling in `depends_on` made both conditions unsatisfiable and the
  builder spun at 100% CPU forever: the executor came up, emitted no
  `task_started` event and never advanced. Such a sibling is now scheduled as
  an ordinary task, and a zero-progress guard makes the builder converge on a
  cycle among siblings instead of spinning. Task graphs without that shape
  keep byte-identical layers.
- **The DOM contract layer and the decision-change marker now run on every
  pull request (`.github/workflows/ci.yml`).** The three frontend renderers
  whose contract is the markup they produce — the sidebar, the plan detail
  card and the progress strip — were only ever checked by hand, so a change
  that broke "render exactly the rows you are given" could land green. A new
  `frontend-dom-tests` job runs `frontend-dom/tests/dom/*.test.mjs` through
  `npm ci && npm test` on Node 22; it is a job of its own because the
  frontend's toolchain (npm, its own lockfile) has no business in the Python
  lanes. A second job, `decision-change-marker`, runs
  `scripts/check_decision_change_marker.py` over the pull request's diff: a
  change to a golden snapshot or to `backend/plan_visibility.py` without a
  `decision-change: <id>` marker in the commit range or the pull request
  body now fails CI, where before the requirement existed only as a sentence
  in a document. Both jobs are in the merge gate's `needs`, so the merge gate
  cannot go green while either of them is red.
- **The e2e layer is split: the pull request runs a four-file smoke subset and
  the full layer moved to a nightly job (`.github/workflows/ci.yml`).** The PR
  lane (`e2e-on-demand`) selected every file marked `e2e` over the whole tree,
  and the figure that put it on the merge gate — "17 tests in 28 seconds" —
  belonged to the four files that existed when it was taken. The lane selects
  by MARKER, so every new file marked `e2e` joined it, and when it was next
  measured it collected 342 tests and took 17m18s — paid by every pull
  request, because the lane is in the merge gate's `needs`. The PR lane now
  names the four files that walk the pipeline end to end (one of them drives
  a real Chromium, so Chromium is still installed and a missing browser still
  fails the lane instead of skipping), and the full layer runs in a new
  nightly job (`nightly-e2e`) that is deliberately not in the merge gate and
  never runs on a pull request. A split like that is only safe if the two
  halves together still cover the whole layer, so
  `tests/static_gates/test_ci_lanes_match_marker_contracts.py` now asserts
  that every file carrying `pytest.mark.e2e` is claimed by a lane that owns
  the layer — the smoke subset, the nightly full sweep, the verification
  shard that owns its own directory, or the serial lane for the
  `time_sensitive` cases. Deleting the nightly job now turns a test red
  instead of quietly dropping the coverage.
- **The verification worker's LLM usage now reaches the plan's ledger
  (`backend/verification_worker.py`).** A verification round runs in a
  child process, and that process named its plan in the environment under
  `PDT_VERIFICATION_PLAN_ID` / `PDT_EXECUTOR_PLAN_ID` — while the usage
  registry resolves a plan only from the context variable or from
  `PDT_PLAN_ID`. So inside the worker `current_plan_id()` resolved
  nothing, and every dispatch the round made took `record_llm_call()`'s
  `return False` path before a row was written: the tokens were spent and
  the plan's `llm_sessions.jsonl` said nothing about it, which is
  indistinguishable from a round that spent nothing. The plan is now
  bound at the worker's own entry, with
  `plan_usage_context(plan_id=config.plan_id)`, and the environment the
  parent writes for the child carries `PDT_PLAN_ID` too, so the plan
  still resolves where the context does not reach. A write that remains
  unattributable is counted in `sink_failure_count()` rather than
  disappearing: the dispatch is never affected, but a blind ledger now
  leaves a trace.
- **A verdict the production path wrote now survives a reload, and a deferral
  reason can no longer name a verdict the round has already superseded
  (`backend/verification_executor.py`).** `VerificationExecutor._record_result`
  is the path every verification point goes through when `BaseExecutor.run`
  records it, and it stamped the definition fingerprint, the round and the
  covered paths — but not the command fingerprint, which only the API path
  (`record_verdict`) did. `is_stale` treats a verdict without a fingerprint as
  invalid ("it cannot prove where it came from"), and
  `_backfill_index_lists_from_verdicts` drops every invalid verdict from both
  the verdict table and the round table — so a verdict the production path had
  just written was dropped again the moment the executor was rebuilt. The
  executor could then no longer see the conclusion it had just produced, and
  the gate recheck could no longer see the blocker: the layer the gate had
  deferred was neither dispatched nor given an honest reason.
  `_record_result` now stamps the command fingerprint through the same entry
  point `record_verdict` uses and carries it into the stored row, so a
  verdict whose command has not changed stays valid across a reload. The
  staleness rule itself did not move: a verdict without a fingerprint, or one
  whose command has changed, is still invalid. Separately,
  `rerun_deferred_gate_layers` used to keep the ledger's old reason whenever
  the recomputed reason could not name a verdict — that reason names the
  blocker as it was then, and the blocker may long since have turned green,
  so the report said the round was blocked by a conclusion the same report
  lists as passed. The reason is now always rewritten to the current fact,
  and a dispatch that does not get there in time says the premise is gone
  rather than naming a verdict that no longer holds. The gate did not move: a
  layer whose blocker still fails is still deferred and still not dispatched.

- **The zero-progress detector now sees a layer that really completed a
  task (`backend/agent.py`).** The detector compares two snapshots of the
  *schedulable* view, and that view used to be the subset of tasks that
  were non-terminal when the plan was loaded — a list frozen at load time
  by `_filter_terminal_tasks` and never re-derived afterwards. Two paths
  put a finished task back into a schedulable state: the terminal-state
  audit, which resets a task whose "completed" claim the evidence does
  not support back to `pending`, and the inline-review block path, which
  reverts a task the reviewer rejected back to `pending`. Both write to
  the same task object the scheduler reads, so the task really ran and
  really reached `completed` — but it was in neither the "before" nor
  the "after" snapshot, the two snapshots compared equal, and a layer
  that did real work was counted as a quiet layer. The run then stopped
  with the named reason `zero_progress`, which named the wrong thing: the
  work had been done and recorded. The view is now derived on every read
  — `_get_active_tasks_for_scheduling` re-derives `_active_tasks` from the
  task list the status writes actually touch — so a task that is
  non-terminal now is in the view whichever path brought it back. The gate
  itself did not move: it still asks whether the task list changed across
  a layer, a layer that changes nothing still compares equal and still
  counts towards the limit, and a run that really changed nothing is
  still stopped with `zero_progress`. Which tasks run did not change
  either: the dispatcher builds its layers from the full task list, not
  from this view.

- **"Start this plan" is dispatched by the live state and the current phase,
  not by a checkpoint's `kind` (`backend/plan_lifecycle_service.py`).** The
  facade's stop side has always dispatched by what is running right now; the
  start side still dispatched by the `kind` of a checkpoint on disk, so a stale
  file decided where a brand-new start went. The start side now uses the same
  dispatch: the verification side while a verification round is in flight, the
  execution side while an execution is, and otherwise the plan's current phase
  — the verification sub-machine's phases go to the verification side, the rest
  to the execution side; a plan in the shared `failed` phase (verification
  failures and execution failures land on the same one) is asked which side's
  own record says it ended with work unfinished. The checkpoint now decides
  only **what** is resumed (which round, which tasks), not **who** is
  dispatched.

- **A terminated verification round is not a resume point
  (`backend/pause_state.py`, `backend/routes/verification.py`).** A checkpoint
  exists because the work was interrupted, and its `reason` says which
  interruption it was. A verification loop that *ends* with the plan's work
  unfinished leaves a checkpoint too, and says so in a word of its own
  (`verification_terminal`) — but the reader only looked at `kind`, so the
  next start picked up a round that had already ended, the round number never
  advanced, and the plan sat on a round that was over.
  `pause_state.is_resume_point` is now the single answer to "is this
  checkpoint a resume point?", and the facade and the verification start read
  that one function.

- **The four side-specific start/stop endpoints are deprecated, and the
  facade is the door for callers who mean "this plan"
  (`backend/deprecation.py`, `backend/routes/execution.py`,
  `backend/routes/verification.py`).** `/api/execution/{id}/start|stop`
  and `/api/verification/{id}/start|stop` put the branch in the URL, so every
  caller had to know the answer before it could pick an endpoint. They keep
  working — external callers still use them — and each now carries a
  `Deprecation: true` header, an OpenAPI `deprecated` flag, and a warning in
  the log naming its successor: `/api/plan/{id}/lifecycle/start|stop`.
  **The UI's per-side buttons keep calling the per-side endpoints**: a
  button that says 「开始验证」 means *the verification round*, not "whatever
  the phase says" — pointing it at the facade silently turned it into
  「开始执行」 on a plan whose phase was `executing`. The facade is the door
  for a caller who genuinely means "this plan".

- **A green pre-flight is now a terminal state, not a reason to go
  looking for a commit (`backend/agent.py`, `backend/retry_ledger.py`).**
  The executor runs a task's own `test_command` against the current
  tree before it spawns a sub-agent. When that command exits 0 the work
  the task was supposed to do is already on disk in a passing state, so
  the task is completed **without** a sub-agent and **without** a commit
  — there was nothing left to change. The terminal-state audit read that
  shape the way it reads every other completed task: "completed, no
  `commit_sha`, no `[task-<id>]` commit, no deliverable", which is
  exactly the shape of an attempt that was cut off, so it re-dispatched
  the task. The task was dispatched again, the pre-flight was green
  again, the task was completed again with no commit again, and the
  audit re-dispatched it again: a closed loop that never drained, and a
  plan that ended `failed` with its tasks still pending. The pre-flight
  now says **how** it completed the task, on the same fact row as the
  completion itself (one atomic append, so the decision and its reason
  can never come apart), and the audit reads that fact back as output
  evidence: a task whose own acceptance gate passed against the tree it
  was going to work in is `completed` and is **not** re-dispatched. The
  flag is read from the record and never inferred from the shape of the
  history, because the shape has two possible causes — the pre-flight
  skip, and a `task_started` fact that failed to be written — and only
  the first one is evidence that the work is on disk. Nothing else
  moved: `completed_empty` still re-dispatches a task that ran and left
  nothing behind, records that cannot be read are still
  `completed_unverified` rather than a re-dispatch, and the pre-flight's
  four gates (no `test_command`, an audit-shaped task, no `project_dir`,
  a command that cannot report failure) still answer "not applicable"
  instead of "already done".

- **A verification loop that ENDED now leaves a pause checkpoint behind
  (`backend/verification_loop.py`).** Three of the four ways a plan
  stops left one — the operator's `stop`, the server going down
  (`backend/shutdown_checkpoint.py`), a strict HITL question running
  out of time — and the fourth, the verification loop terminating with
  the plan routed to `failed`, left nothing at all: a plan that stopped
  with work unfinished had a directory that said nothing about where it
  stopped, which tasks were in flight, or which ones never ran (a plan
  that walked that path on 2026-12-08 had no `pause_state.json` at
  all). The terminal path now
  writes the same document the other three write, with the same two
  interruption lists (`routes.execution._stop_interruption` — the helper
  the operator's stop uses), the round the terminal belongs to, and a
  reason of its own: `verification_terminal`. The reason is a NEW word
  on purpose — `shutdown_checkpoint.is_shutdown_interrupted` tells
  "the server went down under this plan" from "the work died" BY THE
  REASON, so a terminal that borrowed the shutdown word would make a
  failed plan look like a crash, and the two want different
  recoveries. A plan that PASSED gets no checkpoint (there is no round
  left to resume), a mid-loop terminal gets none (the chain is still
  going, so the plan has not stopped), the write can never break the
  terminal it rides on (a failed write costs the record and nothing
  else), and one plan is stamped once per process.

- **A gate that the late round-close really dispatched, really ran and
  really failed is no longer written back to `DEFERRED` by a stale
  deferred list (`backend/verification_agent.py`).** The execution
  envelope is built *before* the late close dispatches anything, so its
  `deferred_vp_ids` is the answer from before the dispatch. Merging the
  dispatch layer's real verdicts back in used to touch only the entries:
  a gate that had really been dispatched and run stayed on the deferred
  list, the report layer then rewrote its `status` to `DEFERRED` (and
  dropped its requirement deviation along with it), and the negative
  control written for exactly this case skipped it — because it read that
  same list as evidence the gate had not run. With no `FAILED` entry
  left, `_derive_overall_status` came out `SKIPPED`, the orchestrator
  judged the round "nothing was judged" → `loop_stopped` with zero
  repair tasks, so the next rounds were never attempted. The merge now
  refreshes `deferred_vp_ids` in the same step — an id is dropped only
  when it was dispatched **and** the merged entry carries a real
  conclusion (a dispatched gate that produced no verdict, or one whose
  status is `DEFERRED`, stays on the list) — and the negative control
  `_restore_ran_gate_failures` now decides on whether the gate really
  ran this round (a ledger `FAILED` that is not `reused_from_round`
  another round) instead of on that list.

- **A round's confirmed defects are now written into the report's
  `confirmed_defects` (`backend/verification_agent.py`).** The write
  boundary reads that list — `VerificationPersistenceManager._build_repair_records`
  joins its `vp_id` and `repair_task_id` against the plan tasks' commits
  — but the judgment layer never wrote it, so the boundary filled it in
  as `[]`. A report carrying real failures and a report carrying none
  looked identical to that reader. The list is now derived from the
  entries themselves, after every verdict correction: an entry whose
  final `status` is `FAILED` and whose `failure_class` is not one of
  `verification.failure_history.SUPERSEDED_FAILURE_CLASSES` (`infra` and
  `criterion_defect` — the two classes that buy no repair task). The
  `repair_task_id` is left empty: this round's repair tasks do not exist
  yet, and the reader already supports a defect whose repair task has not
  been written by falling back to the `vp_id` join.

- **A re-run that turns a verification point green now reaches the
  verdict stream and the progress view, not only the report
  (`backend/verification_agent.py`).** The round re-runs, once, the
  points the environment blocked, and the re-dispatch goes through the
  very closure the executor used — so it is graded by the same rules as
  the first attempt. What the first attempt does with a verdict is
  **two** things: fold it into the execution envelope the report is
  built from, and record it — one entry in the verdict stream
  (`verif_repo.append_verdict`) plus a refreshed progress view
  (`verif_repo.update_progress_state`). The re-run did only the first
  half, so a point that was blocked and then passed had a report saying
  PASSED while its last recorded verdict still said BLOCKED, and the
  progress view kept listing it as failed. `_merge_rerun_results` now
  records the verdict of every point whose entry it actually replaced
  and moves that point to the bucket its new status belongs to; which
  bucket that is comes from `verification_buckets.bucket_for_status`,
  the one rule the write side and the read side share, so a DEFERRED or
  UNKNOWN re-run leaves the point out of all three terminal lists
  exactly as the read side derives it. A point the re-run could not
  reach keeps its original entry and records nothing at all, and the
  envelope the report is built from is untouched — the recording is a
  second write beside the merge, never a change to it. The recorded
  entry also carries the provenance the first attempt's entry carries:
  the verdict is stamped by the round's own executor through its own
  stamping entry points, so the next round can tell which command,
  which definition and which scope earned it. Without those stamps the
  next round hydrates the entry, finds no fingerprint, calls it stale
  and runs the point again — the very thing `command_fingerprint` was
  introduced to prevent.

- **A task's terminal state is now read from the evidence, and a
  `completed` row with nothing behind it is re-dispatched instead of
  believed (`backend/agent.py`, `backend/retry_ledger.py`).** The
  executor writes a completed status on its way out of an attempt, so an
  executor killed half way through a task has already written it — with
  `commit_sha` empty and no `[task-<id>]` commit anywhere. Every later
  reader then takes the row at its word, and a plan whose repair task was
  killed before it committed concludes that its own repair made no
  progress. The dispatcher now audits the tasks a plan claims are done,
  once per run, before the first layer is dispatched, and reads the
  evidence instead of the status: `death_class` on the crash record is
  **read, never re-derived**, and output evidence — a `[task-<id>]`
  commit, a non-empty `commit_sha`, or the deliverable of a task that
  produces no commit — is the only thing that makes a task `completed`.
  Eight states follow, each with one action: `completed` carries on;
  `completed_empty` and `never_started` are re-dispatched;
  `stopped_expected` is held silently for a resume, with no re-launch and
  no alert; `killed_unexpected` and `stalled` re-launch once, a stall
  with a shorter timeout; `crashed` and `agent_aborted` do not re-launch
  and ask a human. The absence of a `task_started` fact is never evidence
  against completion — a task the pre-flight `test_command` check skipped
  never had one, and that skip is legitimate — so `never_started` is never
  decided from a missing `task_started`. Re-launching is governed by a
  brake that lives on disk, because every executor is a new process: the
  window is measured from the **first** kill of a run rather than from
  the re-launch (measured from the re-launch, a kill followed by a
  re-launch that ran for 40 minutes and was killed again would reset the
  count every time), the count is per task id and consecutive (a success
  in between clears it), and an absolute cap of three consecutive kills
  stops a task that dies just outside the window every time. A brake that
  trips logs an alert and asks a human through
  `hitl.models.DecisionRequest` and `hitl.service.create_decision` — no
  new notification channel — and an answered question clears the count. A
  re-launch is a continuation, not a redo: it never stashes, checks out
  or resets, and the only git command it runs against the working tree is
  `git status --porcelain`, to record how many uncommitted changes the
  re-launch inherited.

- **A repair round now has to prove its own evidence before it is
  believed (`backend/verification_persistence.py`,
  `backend/verification/orchestrator.py`,
  `backend/verification/evidence_gates.py`).** A repair task's
  `test_command` passed and its target verification point stayed FAILED
  in the next two rounds: the executor's pre-flight ran the command,
  found it green, skipped the subagent, and wrote `status='completed'`
  with no `commit_sha` and no commit anywhere in history — the repair
  never ran. Three gates now close that shape of lie. **The negative
  control**: a repair task's `test_command` is run on the pre-repair
  tree before the task is dispatched; green means the command does not
  cover the defect, so the task is marked `rejected_unverifiable`, not
  dispatched, and handed back to the repair generator with the reason;
  red dispatches as before; inconclusive (no command, no tree, a
  timeout, an environment that could not start it) is neither and
  dispatches anyway carrying `negative_control_inconclusive`, because an
  environment problem is not a statement about the task. The pre-repair
  tree is never stashed or cleaned — uncommitted work is recorded as a
  count, not tidied away. **The termination gate's self-proof**: before
  stopping on `same_failure_repeated_after_max_attempts` the round lists
  the raw evidence behind the count (`round` / `vp_id` /
  `repair_task_id` / `task_status` / `commit_sha` / `end_reason`) into
  the terminal record and the return value, and refuses the stop when
  any counted round was not a genuine repair — empty `commit_sha`, no
  matching `[task-<id>]` commit, a pre-flight skip, or a crash record
  naming it — re-judging it as "the repair never ran" and continuing the
  normal repair loop. The stop's `repair_tasks: []` whole-round clear
  is narrowed: only the points that reached the cap are frozen, every
  other failure in the round gets repair tasks as usual. **The report's
  contradiction label**: a repair record mirroring `status=completed`
  next to an empty `commit_sha` gains `contradiction:
  "completed_without_commit"` (the mirrored status is not rewritten),
  and the contradiction is surfaced in the report's `summary` and its
  `failure_class_counts` so it cannot be read past.

- **A verification round that produced no usable repair task now asks a
  human instead of ending the plan silently
  (`backend/verification_loop.py`, `backend/verification/orchestrator.py`,
  `backend/repair_generator.py`).** A round whose failures had no repair
  task could reach its terminal stop, its round budget, or its
  generation failure with **no human decision ever created**: the
  generation raised, the loop retried, the plan failed, and nobody was
  told. Three exits now reach the operator through the existing
  decision channel: a generation that **answered** with nothing usable
  is told apart from a generation whose **call** broke (the first is
  structural and asks immediately, the second stays transient and keeps
  today's retry behaviour); the dead end that has failures and no
  repair tasks asks before it writes the terminal stop; and model
  content that never became a repair task — an unknown top-level key, a
  `tasks` row the parser refuses, an escalation-shaped entry, a reply
  that is not JSON at all — is put to a human instead of being logged
  and dropped. Content attributable to one failed verification point
  becomes that point's question; content that names none becomes one
  plan-level question that says so. Every question quotes the model's
  own words, truncated past 2000 characters with a note, and names the
  raw-response file only when that file really exists. The reply schema
  is unchanged (exactly `{"tasks": [...]}` — no key is added for what
  models actually answer), the human-decision options are the existing
  ones rather than a second vocabulary, and a decision that cannot be
  created keeps the existing fail-open behaviour. The repair reply is
  also recorded before and after the parse (type, length, sha256, the
  raw text on disk) so the next occurrence is answerable; that part is
  behaviour-neutral, and the parse and its raise fire on exactly the
  same condition as before.

- **The verification worker now puts the repository root on `sys.path`
  as well as `backend/` (`backend/verification_worker.py`).** The parent
  starts a round as a child process with `cwd=backend/` and
  `python -m verification_worker`, so only `backend/` was on the path,
  while fifteen modules under `backend/` import their siblings with the
  absolute `backend.` prefix — `backend/prompts.py` does it at module
  level. The chain `verification_worker` → `verification.orchestrator` →
  `prompts` therefore raised
  `ModuleNotFoundError: No module named 'backend'`,
  and the child exited before the round began: the parent saw
  an exit code and `verification_worker.log` stayed empty. The repository
  root is appended at the lowest precedence, so `backend/` still wins
  every flat top-level name and nothing already on the path can be
  shadowed; the `python -m backend.verification_worker` form started
  from the repository root is unchanged. The child could not reach a
  verdict in this configuration at all, so this changes which rounds
  produce one.

- **Temporary probe workflows added to isolate the `pull_request_target`
  startup failure (`.github/workflows/prt-v1-min.yml`,
  `.github/workflows/prt-v2-types.yml`,
  `.github/workflows/prt-v3-closed.yml`,
  `.github/workflows/prt-v4-perms.yml`,
  `.github/workflows/prt-v5-original-shape.yml`).** `pull_request_target`
  loads its workflow from the repository's default branch, so the previous
  claim that "every `pull_request_target` workflow fails to start" was never
  actually tested — only the original `cla.yml` was. These five minimal
  variants vary the activity types, the `permissions` block and the
  `issue_comment` pairing one at a time so the offending element can be
  identified. They are diagnostics and are removed by the follow-up change
  that restores the correct trigger. No runtime or judgment behaviour
  changes.

- **The five temporary `pull_request_target` probe workflows are removed
  (`.github/workflows/prt-v1-min.yml`, `.github/workflows/prt-v2-types.yml`,
  `.github/workflows/prt-v3-closed.yml`, `.github/workflows/prt-v4-perms.yml`,
  `.github/workflows/prt-v5-original-shape.yml`).** They were diagnostic
  scaffolding for exactly one question — why does no `pull_request_target`
  workflow in this repository start? The question is answered: five
  variants, 26 runs across three branches, and every single run ended in
  `startup_failure`, including the smallest one (`run: echo`, no activity
  types, no `permissions` block). So "no `pull_request_target` workflow in
  this repository can start" is now a demonstrated fact rather than an
  inference from one workflow, and the probes have no question left to
  answer, so they are deleted. `.github/workflows/cla.yml` is not touched:
  its trigger stays `pull_request` and its comment about the trigger stays
  as it is. No runtime or judgment behaviour changes.

- **The CLA Assistant workflow now triggers on `pull_request` instead of
  `pull_request_target` (`.github/workflows/cla.yml`).** Every
  `pull_request_target` workflow in this repository failed to start
  (`startup_failure`, even a minimal `run: echo` one), so the required
  `cla-assistant` status check was never reported and blocked every pull
  request — including the maintainer's own. `pull_request` and
  `issue_comment` both start normally. The action version, the allowlist
  and the signature branch are unchanged, so allowlisted accounts still
  pass without signing. No runtime or judgment behaviour changes.

- **CI asks external contributors to sign a CLA before merge
  (`.github/workflows/cla.yml`).** A new workflow runs the CLA
  Assistant action on every pull request: an unsigned contributor gets
  a failing status check and a comment with instructions, and signs by
  posting the declaration
  `I have read the CLA Document and I hereby sign the CLA`.
  Signatures are committed to the `cla-signatures` branch at
  `signatures/version1/cla.json`; the maintainer account and bots are
  allowlisted. The agreement text lives in `CLA.md`, with a bilingual
  signing guide in `CONTRIBUTING.md`. No runtime or judgment
  behaviour changes.

- **The refiner can stop and ask a human instead of splitting again
  (`backend/agent.py`).** When the refiner concludes that decomposing
  cannot fix the failure — the problem is in the test standard, in a
  layer the task may not touch, or the requirement contradicts itself
  — it now answers `{"verdict": "ESCALATE_TO_HUMAN", ...}` instead of a
  task list. The executor turns that into a HITL decision bound to the
  task (`source="executor_refiner"`), does **not** mark the task
  failed, and the open decision holds the task and everything
  downstream of it out of the schedule until a human answers;
  answering releases them. An escalation that gives no reason (empty
  `why_split_wont_help`), or whose decision cannot be created, falls
  back to the old behaviour — the task fails — so the outcome is never
  silent. Normal splitting is unchanged: if the task can be split, it
  is split.

- **The execution-phase split gate stops asking for two identical
  failures (`backend/agent.py`, `backend/failure_classification.py`).**
  A task that failed three *different* ways — a hard timeout, a failing
  test, a subagent that edited the tests — refined three times and was
  never allowed to split, because the gate demanded the same
  fingerprint twice; the task then died and blocked everything
  downstream. The gate is now "this KIND may be split (its remedy says
  `retry_then_split`) AND the task has already spent its one extra
  attempt"; the fingerprint still counts occurrences and de-duplicates
  the history, but it no longer decides. The refiner is also handed the
  lineage's whole failure history (`[FAILURE HISTORY]`, de-duplicated
  by fingerprint and kind, newest five) instead of only the last
  failure, so it can see that one subagent was not enough. `UNKNOWN` is
  tightened from `retry_then_split` to `never_split` — with no error
  text there is no evidence to decompose on; the first occurrence still
  buys its extra attempt.

- **Standing backfill: the `88d898f9` command exemption
  (`backend/verification_evidence.py`).** The `_ran_the_declared_entry`
  command exemption — which stops `verdict_subject_mismatch` from
  comparing a command point's output file names — is published in the
  0.2.1 section below; it is named here as well, so this release's
  unreleased record still points at the commit it backfills.

- **The comment above the `pull_request` trigger said something false and now
  says what is true (`.github/workflows/cla.yml`).** The old sentence claimed
  the repository was private and had no external forks. It is public and
  allows forking, and the fork pull request approval policy is set to
  `all_external_contributors`, so an external contributor's workflow run waits
  for a maintainer's approval, and the diff is visible before that approval.
  The trigger itself is unchanged: `pull_request_target` cannot start any
  workflow in this repository — every attempt, the minimal variant included,
  ends in `startup_failure` — so the trigger stays `pull_request`. The cost of
  that choice is now stated as it is: `pull_request` runs the workflow from
  the pull request's head branch, so a contributor could in principle put a
  job with the same name in their own branch and turn the required check
  green. The trigger, the permissions, the jobs and the action parameters are
  untouched; only the comment text changes.

- **A task can no longer roll back a sibling task's committed work
  (`backend/agent.py`).** The undeclared-write gate decides "is this
  path another task's work?" by comparing *lineages*, and the lineage of
  a task was the first segment of its id. Two independent repair tasks
  — `repair-20` and `repair-21` — are named by the repair generator and
  share that first segment, so a sibling's committed path was read as
  this task's own write: the change set kept it, and the rollback that
  followed undid work that had already been committed. The gate now
  compares the *task family* instead, resolved against the plan's task
  rows — a prefix joins the family only while a task with that id
  exists. `repair-20` and `repair-21` are therefore two families, while
  `3` and `3-2` (a refiner breakdown, whose children the refiner names
  after the failed task) are still one. The new rule lives in
  `_ownership_lineage_id`; the failure-counting lineage is untouched, so
  `_note_failure` still counts repeats per family through `_lineage_id`,
  which is the question it was written to answer.

- **A plan whose verification already passed can now start the finishing
  stage once its requirement book is written
  (`backend/routes/verification.py`).** The finishing stage was entered
  from exactly one place — the verification gate in
  `verification_loop._handle_passed_round` — and that gate asked whether
  the plan declares a requirement book *at the moment the round passed*.
  A plan that had no book then went straight to `completed`, the
  finishing stage never ran, and nothing would run it later. A plan
  whose book is written after the verdict was therefore stranded: it
  passed, the workflow considered it over, and the book nobody ever read.
  The new `POST /api/verification/{plan_id}/postprocess/start` is the
  missing exit for that case, and it **re-runs nothing** — no
  verification round, no verification report, no repair queue, no round
  budget; the verdict is read, not produced. It refuses anything it
  cannot vouch for, before anything is written or started: the phase
  must be `completed` or `verification_passed` (`postprocess_failed`
  has its own door, `/postprocess/resume`, and the answer points there),
  `plan_verification.verification_status` must be exactly `passed` — so
  a legacy `completed` plan with no verification row is refused, since
  `completed` is also where a plan lands when its *execution* finished —
  and `plans/{id}/postprocess.json` must exist and be a legal
  requirement book.

  The claim that the plan enters the finishing stage is **one atomic
  compare-and-set** (`RoutingRepository.try_mark_phase`): of two calls
  arriving at the same time exactly one wins and the other is refused
  with a 409 — the phase write *is* the gate, so there is no window in
  which two calls both pass it. The phase the route answers with is the
  phase the compare-and-set actually wrote: the loser of that race is
  refused with a 409 `phase_mismatch` naming the phase that is on the
  row now, never a `post_processing` that does not exist; a claim that
  could not be written at all — the write threw, or the give-back
  failed too — is a 500. If the stage cannot be started after the claim
  was taken, the claim is given back — the phase returns to where it
  came from and the route answers 5xx — so a plan is never parked at
  `post_processing` with nothing running behind it and no way back.
  Two more gates were added, and both of them are refusals: a branch
  that is **behind its base** is refused with a 409, and that check is
  **read-only** (`git merge-base --is-ancestor`) — it neither merges
  the base nor verifies again, because this route
  re-runs nothing by contract; and a plan that already carries a
  terminal `postprocess_report.json` is refused with a 409, because
  `start()` recomputes the whole book from scratch and would repeat the
  outward actions (a push, a pull request) of items that already ran.

  A second review round closed five holes in that same route
  (`backend/routes/verification.py`). The base-alignment gate used to
  treat **every** git failure as "there is no tree here" and let the
  start through — a `detected dubious ownership` repository, a missing
  git, a timeout, a gone directory all silently switched the gate off.
  Only git's own "not a git repository" answer means that now; every
  other failure is a question that could not be answered, and a
  question that could not be answered is refused (409
  `base_alignment_unknown`) rather than allowed. The two read-only git
  calls also carry their own short budget (10 s): this is a synchronous
  request handler, not the background verification thread, and a hung
  directory may not hold a request thread for two minutes. A plan with
  a directory but **no routing row** is now answered 404 — the workflow
  does not know that plan — instead of a 409 about a phase that does
  not exist either. The import of `verification_loop` moved inside the
  `try` that starts the stage, so an import that fails takes the same
  road as a start that fails and gives the claim back. And the phase
  change is announced **once**: the compare-and-set that took the claim
  already publishes it, so the route's own second announcement — which
  fired the same event twice for one phase change — is gone.

  A third review round closed four more holes in the same route
  (`backend/routes/verification.py`, `backend/postprocess/report.py`).
  The base-alignment gate still failed open twice: a directory whose
  repository metadata is **broken** (a deleted `.git/HEAD`, a `.git`
  that points at a gitdir which is not there) gets git's "not a git
  repository" answer just like a directory that never was a repository,
  and a **bare** repository — or the `.git` directory itself — answers
  `rev-parse --is-inside-work-tree` with `false` and a zero exit code.
  Both were let through. Now only a directory that has **no** `.git` in
  it at all may pass as "there is no tree here"; a broken repository and
  a repository without a work tree are refused (409
  `base_alignment_unknown`), and the answer says which of the two it
  was. A plan whose project directory cannot be read out of the state
  database is no longer treated as a plan that has no project directory:
  the first is a question that could not be answered (refused), the
  second is a plan with no tree (the stage goes on). A terminal report
  that is **not UTF-8** used to escape the reader as an unclassified
  crash and answer 500 — `UnicodeDecodeError` is a `ValueError`, not an
  `OSError` — so it is now reported the same way a report that is not
  JSON has always been reported: 409 `postprocess_report_unreadable`.
  And the claim that takes the plan into the finishing stage is now a
  **version** compare-and-set: the version the gates read travels with
  the write, and every write to the routing row moves it, so a claim
  that lands proves that nothing was written since the read — which is
  what makes the give-back exact, putting the phase back where the
  claim came from rather than where a concurrent writer left it. A plan
  that was written between the read and the claim is refused (409
  `phase_mismatch`) instead of being claimed from a phase nobody read.

  A fourth review round closed three more holes in the same route
  (`backend/routes/verification.py`). The base-alignment gate asked
  "is there a `.git` **here**?" and read the absence of one as "there
  is no repository here" — but a clone's metadata may live in an
  **ancestor** of the tree, and git answers "not a git repository" for
  a subdirectory of a broken clone exactly as it does for a directory
  that never was one. The gate now asks the base-drift module's own
  predicate (`base_drift._belongs_to_repository`, the one the normal
  entry into the stage uses): it walks up the ancestors and asks
  whether any of them carries the markers of a repository, so a broken
  clone is refused (409 `base_alignment_unknown`) instead of being
  mistaken for the absence of one. The "the project directory could
  not be read" refusal was, in production, **unreachable**: the
  shared helper it used swallows the state database's failures and
  answers `None` for them, which is the same answer it gives for "this
  plan has no project directory". The route therefore resolves the
  project directory itself and keeps the two apart — an execution row
  that cannot be read, or a state database that cannot be opened, is
  now refused (409 `base_alignment_unknown`), while a plan that
  really has no project directory still goes on. And the audit trail
  now says **who** forced the phase: the authority's own audit row
  records that a forced phase move happened and what it moved, but
  its actor is the compare-and-set, so it cannot say that an
  *operator* forced a terminal plan into the finishing stage through
  this endpoint — the route writes its own record into the plan's
  durable audit trail (`plans/{id}/logs/audit_events.jsonl`), one per
  start and one per give-back, naming the endpoint, the phase the
  plan came from and the phase it went to.

  A fifth review round — the last one — closed four more holes in the
  same route (`backend/routes/verification.py`). An **archived** plan
  (a directory name at or before the archive cutoff) is read-only:
  every write endpoint that targets one answers 410 and leaves the
  four `plan_*` tables untouched. This endpoint was not in that set,
  so an archived plan could be started — the phase moved and a stage
  whose requirement book may carry a push or a pull request began to
  run. It now answers 410 before anything is written (and before the
  phase gate, so an archived plan does not read as an ordinary phase
  error), and it joins the parametrised VP-020 matrix in
  `backend/tests/integration/api/test_archived_plan_write_returns_410.py`.
  The base-alignment gate no longer reads git's **wording**: it said
  "not a git repository" in English, and a git that speaks another
  language would make the gate refuse the very case it is supposed to
  let through — a directory that belongs to no repository at all,
  where there is no branch and no base. The decision is now made from
  git's exit code and from the filesystem (the base-drift module's own
  predicate), so the language git speaks does not change the answer.
  The endpoint's docstring now says what the code does, and the audit
  trail names a give-back that was **refused** as such: an event that
  called a refused give-back a give-back contradicted the 500 the
  operator was reading.

  A seventh review round closed three more holes in the same route
  (`backend/routes/verification.py`, `backend/verification_loop.py`,
  `backend/state_machine/repositories/routing_repository.py`). A failure
  **inside the stage's own thread** — a lazy import that fails, a
  requirement book that cannot be loaded, an orchestrator that cannot
  be built — happened long after the request had answered 200, so the
  request's own `try`/`except` around the call could not see it and the
  claim was never given back: the plan stayed at `post_processing` with
  nothing running behind it, no report was ever written, every retry was
  refused with a 409, and `/postprocess/resume` refused it too. The stage
  now takes an **optional** failure callback
  (`_start_postprocess(plan_id, on_failure=...)`) and the route passes
  one that gives the claim back, audits it under the same two names as
  the synchronous give-back, and logs it; the verification gate's own
  call path passes no callback and behaves exactly as before. A conflict
  about the **write** is no longer answered as a conflict about the
  **row**: `ConflictError` now carries the authority's own reason code,
  so a claim that could not be written — a lock that was not taken in
  time, a refused move — is a 500 `postprocess_claim_failed` whose
  detail says that the write did not land, instead of a 409
  `phase_mismatch` that claimed the phase had been changed. And the tree
  classification has a budget of its own: it is a **filesystem**
  question (the base-drift module walks up from the directory), a hung
  mount answers `stat` never, and the route's git budget did not cover
  that walk — so the classification now runs on a worker thread with the
  same short budget, and a classification that did not finish inside it
  is refused (409 `base_alignment_unknown`) rather than holding the
  request thread for as long as the mount hangs.

  An eighth review round closed fourteen more holes in the same route
  (`backend/routes/verification.py`, `backend/verification_loop.py`,
  `backend/postprocess/retry_budget.py`,
  `backend/state_machine/repositories/routing_repository.py`). The
  give-back wrote the phase history on its way back: the history is
  "every phase the plan has LEFT", and the card reads it to tell
  「✅ 收尾成功」 (the finishing stage closed this plan) from 「✅ 已完成」
  (the plan went straight from verification to done) — so a plan whose
  stage never ran was reported as one whose stage did. Neither the
  claim nor the give-back touches the history any more
  (`keep_history=True`): the plan did not really leave the phase it
  came from. The "already finished" gate only looked at the report, so
  a plan with a **progress file** and no report — the stage ran and
  stopped half way — could be started again, and a start recomputes the
  first round from scratch: an edited book matches no settled verdict,
  so every item ran again, the outward ones (a push, a pull request)
  included. It is now refused (409 `postprocess_unfinished`) with the
  door to use instead. The failure callback was **too wide**: it fired
  for every exception, so a stage that had already settled its own
  phase was given back and wrote a false audit record, and a stage that
  had crashed mid-round was reported as one that never started. It now
  fires only while the stage has **not** taken the plan over; a stage
  that had taken over keeps its own verdict, and the crash is written
  into the plan's own audit trail (`postprocess_stage_crashed`) with the
  stage's own failure as the error — the settle runs in its own
  `try`/`except`, so a settle that fails in turn can no longer replace
  the crash it was settling after. A stage that crashed with nothing to
  say parks the plan instead of leaving it at `post_processing`, where
  it has no way back. The verification gate and the resume route had
  **no** failure seam at all, so a stage that died before it took the
  plan over stranded it at `post_processing`; both now use the same
  thread body and the same seam — the gate gives the phase back to the
  terminal state the round earned, the resume parks the plan again and
  records the failed attempt in the retry budget. The audit trail is
  written **before** the stage starts, so it reads in the order the
  things happened. A 500 that reports the phase now reports the phase
  that is on the row now, not the one this request read. A project
  directory that is **gone** was classified as "belongs to no
  repository" and let through, while the tree the stage would deliver
  is missing — it is now a 409 `base_alignment_unknown`. The number of
  tree classifications in flight is **bounded**, so a retry against a
  hung mount no longer leaves another thread behind. A routing conflict
  is now classified by the code it **carries** (`ConflictError.code`),
  not by the shape of its message: a conflict about the write (the lock
  was not taken in time) is a 500 with that code, a conflict about the
  row is a 409. A requirement book that is **there but illegal** is no
  longer answered as "there is no requirement book — write the file":
  the loader names the entry that is wrong, and the answer carries it
  (409 `postprocess_spec_invalid`). The route opens the state database
  **once** — the project directory is read through the same
  connection — and the rule that draws the line in the base-alignment
  gate is written down once, in the helper that implements it.

- **A merge from another branch no longer counts as the task's undeclared
  write (`backend/agent.py`).**
  A task that merges another branch into its own does not write every file
  the merge changes: the other branch's own commits, since the two
  branches diverged, come along with it. The undeclared-write gate
  compared "everything that differs from the attempt's baseline" with
  "what the task declared", so the upstream's files were judged as the
  task's overstep — the base-drift conflict repair task was failed for a
  merge it was asked to make, and the rollback then checked the upstream's
  files back to the baseline content while `HEAD` stayed on the merge
  commit, leaving the working tree out of step with its own history.
  **Only content that is still what the merge commit produced is excused.**
  A path leaves the change set only when the upstream side of the merge
  really changed it since the branch point — the two sides are told apart
  with `git merge-base --is-ancestor`, and the upstream's own changes are
  collected with the merge base as the other end — *and* its content in
  the working tree is exactly what the merge commit produced
  (`git diff --quiet`). The task's own edit on top of the merge differs
  from the merge commit, so it stays in the change set and is judged
  exactly as before.

- **A file both sides changed is the merge's own work, not the task's
  undeclared write (`backend/agent.py`).**
  The merge-inheritance filter measured a path against the **upstream
  parent**, so it excused the upstream's own content and nothing else. A
  file that *both* sides changed is neither the upstream parent's nor
  this branch's: `git merge` blends the two changes into content that is
  the merge's own work. Measured against the upstream parent, that blend
  looked like the task's overstep — the task was failed for a merge it
  was asked to make, and the rollback put the file back to its pre-merge
  content while `HEAD` stayed on the merge commit, leaving the working
  tree out of step with its own history.
  `_paths_inherited_from_merge` now measures the working tree against the
  **merge commit** itself (`git diff --quiet`), so everything the merge
  produced is inherited: the upstream's own change, the blend of a file
  both sides changed, and a conflict the merge resolved.
  `_undeclared_writes_this_attempt` therefore no longer reports a
  both-sides-changed file as the task's write. What the task wrote
  **after** the merge — in the working tree or committed — still differs
  from the merge commit, so it stays in the change set and is judged
  exactly as before.

- **The reuse judgement counts what is actually dispatched
  (`backend/verification_executor.py`, `backend/notifications/cards.py`).**
  The judgement's `rerun` count answers a **different** question than the one
  the operator was asking: "how many points were **not** reused".  It counts
  the points this round has **already concluded** and will not run again too
  — they are "not reused" as well.  The Feishu card printed that number as
  「本轮待派发 N 条」 ("N to be dispatched this round"), so the operator saw a
  number that did not match the round it described: the card said 63 while the
  round dispatched 25.
  The judgement now carries `dispatched` — the points that really will be
  dispatched, counted by the same `vps_requiring_dispatch` the dispatch side
  uses, so there is **one** answer and not two — and `already_concluded`
  (`total - reused - dispatched`).
  The four numbers describe **one set**: the dispatch working set
  (`_build_items_from_plan`).  The points the plan retired itself
  (`obsolete` / `superseded_by`) and the ones removed from the plan are never
  dispatched, so they are neither judged nor counted.  The judgement used to
  walk the whole plan — a retired point was judged, it was counted in `total`,
  and it made `dispatched` one higher than the round really dispatched.
  `total` counts the working set now.
  `reused` keeps its old meaning, and so does `rerun`: it is still
  `total - reused`, i.e. "not reused", and never "to be dispatched".
  The card now reads 「本轮派发 N 条 · 本轮已判 M 条」.  A judgement recorded
  before this change carries no `dispatched` and keeps the old sentence, so an
  old row in the ledger still renders.
  `_reuse_decision` also stops calling a deferred point
  `already_concluded_this_round`: `DEFERRED` is not a conclusion
  (`is_round_conclusion`), so the point is dispatched anyway — it is now
  `deferred_this_round`, a reason of its own.

- **The progress payload reports the round it is about
  (`backend/routes/verification.py`, `backend/verification_buckets.py`,
  `backend/notifications/cards.py`).**
  Two of the facts the card prints were not about the round the card was
  printing them for.
  The **reuse judgement** is written by the executor's pre-flight, i.e.
  *after* the round has started — until then `progress_state.reuse` still
  holds the **previous** round's numbers.  A round that had just begun
  (or a round reset to 1) therefore printed 「♻️ 复用判断：复用 1 条 …」 under
  「🔄 当前轮次：round 1」: two different rounds on one card, and the
  operator had no way to tell which one the numbers belonged to.  The
  payload now serves the judgement only when `reuse.round` is the
  `verification_round` it reports, and answers `None` otherwise — the
  card already renders no reuse line for a missing judgement, so a
  round that has not judged yet looks exactly as it did before.
  The **retired points** are the second fact.  An `obsolete` point is
  never dispatched and never produces a verdict, yet it stayed in
  `pending_vps`, in `counts.pending` and in `counts.total` for ever — the
  progress bar could never reach 100%, and the total contradicted the
  reuse judgement's own work-set count on the very same card.  A
  `PASSED` verdict on an `obsolete` point was counted as *completed* as
  well (`bucket_for_status` only knows the `FAILED` rule), so the same
  point was done and outstanding at the same time.  The `obsolete`
  points now leave the whole display set: `vps`, `counts`, `pending_vps`,
  `completed_vps`, `failed_vps` and `skipped_vps` all describe the same
  set, and `counts.total` is the reuse judgement's own `counts.total`.
  A `superseded_by` parent is untouched — it carries a verdict of its own
  and its `FAILED` still belongs in the skipped bucket, so it keeps
  behaving exactly as it did.

- **The card names one state, shows one window and one progress bar, and
  is shorter (`backend/notifications/cards.py`).**
  The header and the body used to answer two different questions. The
  verification columns decided the header for **any** phase, so a plan
  whose phase was `failed` — and whose `verification_status` column still
  read `running` from a round that had already ended — wore a blue
  「🔄 验证中 · … round 1/4」 header above a body that said
  「📍 当前状态：失败（failed）」. A plan whose tasks were all finished but
  whose phase was `failed` wore a **green** 「⚠️ 已完成（N 个失败）」.
  The phase is the plan's own verdict, and it decides the header now: a
  terminal non-verification phase (`failed` / `stopped`) is never renamed
  by a stale `verification_status` — `phase=failed` says 「❌ 失败」 in red,
  `phase=stopped` says 「⏸ 已停止」, never green. A terminal verification
  verdict still speaks where the phase has not (the pinned 2026-09-19
  labels 「❌ 验证失败」 / 「⏹ 循环停止(round 已达上限)」), and the
  「📍 当前状态」 line under the header carries the same verdict, so the
  two lines name one state. A 「🔄 验证中」 header now needs a phase in
  the verification chain — a cached `verification_status=running` alone
  may not put a plan there — and when `verification_in_flight` is false
  the card shows **no** live-verification section at all: no VP being
  verified, no recently finished VPs, no failed VPs as if a round were
  running.
  The card also stopped saying the same thing several times over. The
  standalone 「🔍 verification 状态」 heading and the 「🔄 当前轮次：round N/M
  (status = …)」 line are gone — the header carries the verdict, the bar
  carries the counts. A card shows **one** window (the verification window
  shows the verification lists, the execution window shows the task lists)
  and **one** progress bar (「📊 验证进度」 in the verification window,
  「📋 任务执行状态」 in the execution window); the reuse judgement stays
  with the verification window, and the parallel-VP list shows at most five
  entries plus 「… 另有 N 个」.
  The lists are capped now — recent activity, recent VPs, failed tasks,
  failed VPs and skipped tasks show at most three rows each, reasons are
  cut to 120 characters and titles to 60 — so the worst card (196 tasks
  and a stale verification round) went from 63 lines and 6387 characters
  to 18 lines and 1185 characters.

- **A failed or stopped plan says 「❌ 失败」, and a round that is not
  running shows none of its evidence (`backend/notifications/cards.py`).**
  After the state layer's terminal-verdict normalisation landed, the live
  plans changed shape, and the card was wrong for the new ones.  A plan
  whose phase is `failed` and whose verification column says `failed`
  wore 「❌ 验证失败」 — the operator read "the verification failed" where
  the plan had actually stopped executing — and a plan whose loop had
  stopped (`loop_stopped`, no round running) wore 「📜 最近完成的 VP」 and
  「❌ 失败 VP (3)」 about a round nobody was running.

  The **phase** decides the header, and the verdict's nuance rides along
  on the 「📍 当前状态」 line: `phase=failed` says 「❌ 失败」 in red,
  `phase=stopped` says 「⏸ 已停止」 in orange, and neither is renamed by
  the verification columns any more — stale or terminal.  A loop that
  **stopped** is not a loop that failed, so it says 「⏹ 循环停止」 rather
  than 「❌ 验证失败」.

  A verification round that is **not running** shows none of its evidence:
  no VP being verified, no recently finished VPs, no failed VPs, no
  skipped ones, no splits.  What the card keeps is the round's verdict —
  the header, the progress bar, the ♻️ reuse judgement — and, for a plan
  that is stuck, the way out: the stop reason and the two commands.  The
  guidance block lost its narration along the way (the 「📍 当前轮次 round
  N/M 已结束」 line, the failed-VP titles and the queued repair-task ids
  — one live card carried 150 of those ids on a single line): the round is
  the header's business, the VPs are the round's, and the task list is the
  execution window's.

  The live cards are back inside their budget: 665 characters for the
  failed plan, 974 for the other one, 149 for the stopped one, and 1317
  characters / 20 lines for the busiest (a running round with 21
  parallel verification points).

- **The auto-verification entry asks whether a round is really alive, and the
  stop boundary settles the record of a round it interrupted
  (`backend/verification_loop.py`, `backend/routes/execution.py`,
  `backend/server.py`, `backend/plan_lifecycle_service.py`).**
  The duplicate guard asked the record instead of the world: a round record
  whose `verification_status` still said `running` was taken to mean that a
  round was running. That string is a copy of an earlier moment — nothing
  rewrites it when the thread ends or the repair executor is killed — so
  after a stop it went on saying `running` while nothing was running. Two
  readers of one record then disagreed: the entry said 「a round is running,
  do not touch it」 and skipped the round, while the watchdog, reading the
  thread, said 「the thread is dead」 and wrote the plan `failed`. A plan that
  was stopped and started again in the same process ended up failed, and the
  round that should have run never ran.

  **A record is not evidence; the world is.** The guard now asks about the
  world. A thread that is still alive, an execution still in flight (a
  hand-off) and a round parked for quota still own the plan and still refuse
  the second start, and the recovered ghost is still demoted and resumed
  exactly as before. A record whose thread is gone, with no execution in
  flight and no park, is demoted to `pending` and the round starts — keeping
  its round number and the results it had already produced, so the resumed
  round continues the work it had already done instead of asking again what
  it had already answered. The plan's own row is left alone: that row is the
  durable truth about which round was interrupted and what it had concluded.

  The stop boundary settles that record where the stop happens. Stopping an
  execution (`backend/routes/execution.py`) and cancelling a repair
  (`_on_repair_complete` in `backend/verification_loop.py`) each converge the
  round they interrupted, and the checkpoint the stop writes keeps the
  verification side's round number and verdicts instead of overwriting them
  — the verdicts are the work this round had already finished, and losing
  them made the resume ask for them again. The lifecycle facade now asks the
  same in-flight question the status endpoint and the watchdog ask
  (`_plan_verification_in_flight`), so `lifecycle/stop` and the execution
  stop route no longer answer differently about one plan. The tool name the
  round runs with is read and written through the same ladder the round
  record itself lives in, so a round no longer runs with a default tool that
  is not the one it was following.

- **The file-conflict graph is built over the tasks that can still be scheduled,
  so a finished task no longer serialises the tasks around it
  (`backend/agent.py`).**
  The micro-layer split answers one question: which of these tasks may run at
  the same time? The outer dependency topology answers a different one, and it
  needs the whole task list — that is what keeps a `depends_on` edge pointing
  at an already-finished task from dangling. The conflict graph was being built
  over the same whole list, and a finished task in a graph is not an inert
  node: a conflict edge is an undirected link, so a finished task's
  `files_to_modify` declaration **connected** the tasks around it. One
  finished task with a broad declaration therefore turned a whole outer layer
  into a single connected component, and a component is serialised into one
  single-task micro layer per task.
  The shape this had in a real plan: one completed task with a broad
  declaration connected the whole first outer layer into one component,
  so every repair task was emitted as a single-task micro layer and ran
  one after another — even the ones that touched disjoint files.
  **A task that will never run again cannot conflict with anything.** The
  conflict graph is now built over the schedulable tasks of the layer only
  (`_build_micro_layers`), and the outer topology keeps resolving over the
  full list, so both halves of the planner keep their own answer. Two active
  tasks that really share a file are still serialised; two tasks that declare
  different files are still batched into one micro layer; the unknown-file
  sentinel still conflicts with nothing; a directory claim still covers the
  subtree it names.

- **A fresh round is no longer written off as stale because an older round's logs
  are old (`backend/verification_loop.py`, `backend/routes/verification.py`,
  `backend/server.py`).**
  The watchdog measured 「how long has this round been silent?」 against the
  newest file in the plan directory — and a plan directory is shared by every
  round the plan ever ran. On 2026-12-30 a round that had been running for 82
  seconds was written off with `verification_log_stale`, and the death sequence
  killed eight verification points with it: all of it was read from the
  *previous* round's log, three days old.

  **The ladder measures this round, not the plan's directory.** Only files
  written at or after the round's own start count as this round's output, and
  a round that has written none of them yet is measured from its own start (82
  seconds of silence, not 63 hours of it). The triage's 「verification points in
  flight」 come from this round's log only, so an earlier round's unpaired
  `vp_start` is no longer read as work in flight — nor killed by name. The
  round's start is read through one helper, so the startup-grace guard and the
  staleness ladder cannot disagree about it; the round-activity readers take an
  optional floor, and the progress endpoint and the cards pass nothing and
  keep their behaviour byte for byte.

- **A round that was written off no longer starts, and the processes it started
  are taken with it (`backend/verification_loop.py`,
  `backend/routes/verification.py`, `backend/process_reaper.py`,
  `backend/sub_agent_registry.py`, `backend/verification_worker.py`).**
  The watchdog writes a durable mark when it judges a round dead, and the death
  sequence then kills what it can reach: the round's coding-tool children, the
  server's own sub-agent handles, the `/tmp` orphans. Two things were still
  left. On 2026-12-30 a round judged dead at 12:09:31 started anyway at
  12:10:43 with the very token that had been invalidated, and ran for another
  seventeen minutes; and the verification points that round had dispatched are
  children of the **worker**, registered in the worker's own memory — the
  server's process table cannot see them and the in-memory round ledger does
  not hold them, so they outlived even that.

  **A written-off round refuses to start.** The start asks the mark first, and
  a round that was written off is refused with a 409 (`round_invalidated`); the
  plan's terminal state — the watchdog's own verdict — is left exactly as it
  was, and a round that never began measured nothing, so nothing writes an
  ending for it either.

  **The round is swept by the round.** A ledger record carries the round's
  token, and the token is the round's identity — the same one the lease, the
  zombie mark and the executor's command line carry. The sweep is aimed at
  that token and at nothing else: another round's processes and another plan's
  processes name other tokens (or no token at all) and are not touched, and a
  record with no token belongs to nobody's round. The helpers a verification
  point started (`cp`, `rsync`) are not on the ledger, but they are
  **descendants** of the round's own processes — vouched for by descent, which
  is a stronger claim than the escape scan's 「same program, same working
  directory」, and one read while the tree is still attached.

### Temporary-artefact reclamation

- **The verification chain no longer piles temporary artefacts up forever
  (`backend/verification_tree_guard.py`, `backend/routes/verification.py`).**
  Two things were written on every round and never taken away: the tree
  guard's snapshots (`<tree>/.pdt/verify/round-<n>/`) and the worker's
  scratch copy of the state database
  (`<temp>/pdt-verification-worker-*/`). The judgment layer reads the
  **ledger** (`.pdt/vp_write_scope/mutations/`), not those snapshots, so a
  finished round's evidence is worth nothing to anyone — and yet it stayed
  on disk forever, so every round added one more full-size copy to the
  pile.

  * The evidence directory keeps the **newest rounds only** — two by
    default, `PDT_TREE_GUARD_KEEP_ROUNDS` overrides that, and an unusable
    value falls back to the default. The cleanup runs when a round's
    evidence directory **first appears**: the round being written and any
    round newer than it are never touched, and a delete that loses a race
    with another process is tolerated.
  * The worker's sandbox is deleted when the worker ends — the round's
    ending, the parked round and the operator's stop each release it — and
    a process that never started leaves no sandbox behind.
  * Before a new sandbox is built, the sandboxes that have been **idle**
    for a day are swept away. A sandbox whose files were written recently
    belongs to a round that is still running, and a running round is not
    garbage.

- **The verification points' own scratch space now belongs to the framework
  (`backend/verification_subagent.py`, `backend/routes/verification.py`,
  `backend/verification_worker.py`).** A verification sub-agent builds its
  own isolated copies, probe trees and throw-away repositories, and nothing
  about those directories was under the framework's control: the agent named
  them, they lived in the **root** of the system's temporary directory, and
  they stayed there for ever. The framework had no code that reclaimed them
  at all, so every round that ran added another pile to a directory nothing
  ever emptied.

  * The parent creates **one scratch root per round** before the worker is
    spawned and hands it over through the environment
    (`PDT_VP_SCRATCH_ROOT`). The name is given by `mkdtemp`, so a round
    number that runs backwards cannot make two rounds share one directory.
  * Every template tells the sub-agent to build its isolated work **under**
    that root (`<VP_SCRATCH_ROOT>/<vp-id>-XXXX`), and not to create
    directories in the root of `/tmp` or `/private/tmp` at all. The root is
    deleted with the round, so it is not long-term storage: whatever a
    verdict depends on has to be copied to the evidence path the framework
    names.
  * The root is deleted when the worker's handle is released — the round's
    ending, the parked round and the operator's stop each release it — and
    a process that never started leaves no root behind.
  * Before a new sandbox is built, the scratch roots that have been **idle**
    for a day are swept away by the same rule as the worker's sandboxes: a
    root whose files were written recently belongs to a round that is still
    running, and a running round is not garbage.

## [0.2.1] - 2026-12-02

**PDT 0.2.1 — one writer for the state, a queue in front of the verification
round, and a map of the framework.** This patch release covers the **36
commits** between 2026-11-30 (0.2.0) and 2026-12-02, PR #230 through #242.
It changes no schema and no deployment shape. What it does is converge the
writes of a plan's state onto one authority, put the scheduler's queue in
front of a pure-verification round, close the provider selection instead of
falling back on whatever the child process resolves for itself, and publish an
interactive map of the thirteen-stage framework journey.

`docs/releases/v0.2.1.md` is the same account organized by mechanism — each
mechanism with its own problem, approach and cost. This file stays the
one-line-per-change index.

### 判定语义变更

- **A round that was written off no longer locks the plan out of its own
  recovery (`backend/server.py`).** The verification `/start` asked
  "is a round running?" and answered it from the round's handle — a live
  thread means a live round. But a thread cannot be killed: when the
  watchdog declared the round dead, the coding tool read the kill as an
  empty reply and started a retry, and the thread was still there. The
  death sequence had handed the plan back all the same (the round's
  processes were killed, the plan's workflow lease was released, and the
  round was written off), so every later `/start` was refused with
  `EXECUTOR_RUNNING` — for a round that no longer owned the plan, and
  the death that opened the recovery closed it again. The liveness
  answer now asks the **round**, not the thread: a round the watchdog
  wrote off (`backend/zombie_rounds.py`) does not own the plan, so the
  leftover thread it leaves behind does not refuse the start. The
  write-off is a durable fact on disk — it names the round, says who
  wrote it and why, and says the round may not take the plan back — not
  a status string. `backend/server.py` also keeps the recent state
  events (bounded, fed by the bus as a subscriber) and
  `backend/routes/debug.py` exposes them, so "the terminal was
  published exactly once" is a question the bus can answer and an
  end-to-end test can ask.

- **`_ran_the_declared_entry` command exemption (`88d898f9`).** A
  command-kind verification point asks one question — does *this* command
  exit 0 — and a verdict that records that same command together with the
  exit code the framework read has answered it by construction. The file
  names in its output are the log of what ran, not the subject of the
  question, so `verdict_subject_mismatch` stopped comparing them
  (`backend/verification_evidence.py`). Before this change, a command
  point whose declared entry had just exited 0 was downgraded to FAILED
  for "answering another question" — a false red produced by the
  framework's own bookkeeping. The exemption landed inside an unrelated
  pull request and was recorded nowhere; this entry is the backfill.

- **Fail-closed provider selection (`backend/coding_tool.py`,
  `backend/verification_agent.py`).** A dispatch that selected no
  provider and pinned no endpoint of its own used to be handed to the
  child process, which resolved the endpoint from its own
  `~/.claude/settings.json` — the CC Switch proxy this fleet runs. The
  model carried in the parent environment belonged to one provider and
  the endpoint the child answered on belonged to another, so a round
  could be judged by a model nobody asked for. The dispatch is now
  refused instead: no provider and no `base_url` is an error, not a
  fallback. Callers that own a scene — `backend/verification_agent.py`,
  `backend/pipeline.py`, `backend/verification/orchestrator.py` — name
  it, so the scene's provider chain decides the endpoint; a caller that
  owns a settings template but no chain gets a synthesized `--settings`
  file rather than the child's own configuration.

- **Two finishing-stage resume defects fixed (`backend/verification_loop.py`,
  `backend/postprocess/orchestrator.py`).** (1) On resume, an item the
  earlier terminal report records as `WAITING` — which only means "that
  run never reached it" — was read as a live human wait and skipped for
  ever; the report no longer supplies a waiting status, and a real wait is
  recorded in the progress file, which already wins where it speaks. (2)
  `_settle_postprocess_phase` now follows this run's own result: a
  suspended run (`terminal_status: None`) writes nothing, instead of
  parking a merely suspended plan as `postprocess_failed` by reading a
  stale failed report left on disk.

- **Base alignment moved to the verification close (`backend/verification_loop.py`,
  `backend/postprocess/executor.py`, `backend/postprocess/orchestrator.py`).**
  A round that passed is asked one more question before it may enter the
  finishing stage: is the branch still in sync with its base? If it is
  behind, the base is merged in here — and the tree that is about to be
  delivered has changed, so the verdict of the round that just passed says
  nothing about it and does not carry the plan any further: the gate
  starts the next round instead (round + 1, reason `base_drift_reverify`).
  That round spends the plan's normal round budget; when the budget is
  spent the plan ends as failed, with a stop reason that names the base
  alignment. A conflict goes down the existing blocked-round path — the
  conflict becomes a repair task, the round is blocked, the executor
  repairs, and verification runs again. A dirty working tree or a failed
  check cannot be closed over at all: the verification ends `failed`
  (`base_drift_dirty_tree` / `base_drift_failed`). When the check is
  switched off or cannot be run, a WARNING is recorded and the flow goes
  on. The finishing stage no longer runs `git merge origin/main` at all:
  that entry is now a read-only check (`git fetch origin` plus
  `git merge-base --is-ancestor origin/main HEAD`), an aligned base is a
  PASS, and a branch that is behind is a FAIL that stops the stage before
  the later squash / commit / push / PR entries run.

- **One writer for the plan's routing row, and a snapshot that refuses
  before it reads (`backend/state_machine/repositories/routing_repository.py`).**
  Every writer of a `plan_routing` row — the framework-fix lane, the
  spawner, the scheduler engine, the phase rules — now goes through
  `state_authority.apply(...)` (`backend/state_authority.py`), which is
  where the generation guard and the phase-transition rule live. The
  routing repository's own write methods are that authority's thin
  callers (`backend/state_machine/repositories/routing_repository.py`),
  so a stale write has exactly one place that can refuse it. The
  plan-status snapshot (`backend/plan_status.py`) judges the directory's
  artefacts **before** it reads a row: a directory that holds both
  branches' artefacts is refused with `409 artifact_conflict` instead of
  being answered with `PlanDataMissing`, because the question such a
  plan raises is "which branch is this?", not "which phase is it?". The
  one caller that owns the rule (`backend/routes/plans.py`) resolves
  coexistence by the task-first rule and says so when it asks for the
  snapshot; the assembly point itself still refuses, because an
  assembly does not adjudicate.

- **The execution and verification state machine writes through one path,
  reads one snapshot, and answers liveness from process facts
  (`backend/state_authority.py`, `backend/plan_state.py`,
  `backend/plan_status.py`, `backend/executor_facts.py`,
  `backend/executor_runtime.py`).** A plan's phase used to be written by
  several lanes that each carried their own idea of what a legal move is,
  and read back through several readers that each rebuilt a status out of
  whatever they happened to find; "is somebody working on this plan?" was
  answered from the routing row, from the process table and from a thread
  handle, so two of them could disagree about the same plan at the same
  moment. The write path is now one door — `state_authority.apply(...)` —
  and the read path is one snapshot: the execution and verification state
  machine lives in `backend/plan_state.py`, the facts about the executor's
  own processes live in `backend/executor_facts.py` and
  `backend/executor_runtime.py`, and the readers build their answer from
  the routing row plus those process facts. A stopped plan keeps its slot
  while the stop is still running — `stop_state` is the one answer, written
  when the stop starts and cleared when it ends — and the verification
  entry gate asks one named question, `_verification_branch_ready`, instead
  of two names for the same question (`_verification_branch and
  _review_ready` versus `_review_ready`), so the admission chain and the
  routing CAS can no longer disagree about which phases may start a
  verification round.

- **A pure-verification plan whose plan review is complete waits in the
  scheduler's queue instead of starting its round on the spot
  (`backend/plan_state.py`, `backend/routes/phases.py`,
  `backend/routes/verification.py`, `backend/plan_lifecycle_service.py`).**
  The review of a verification plan used to end in the verification round
  starting right there: the plan left the review phase and a round began
  immediately, so the scheduler's capacity rules — the slot a plan holds,
  the number of plans the fleet may run at once — were decided after the
  round was already running. The review now ends in `queued`: the
  transition table carries a `verification_plan_review → queued` edge, the
  route that completes the review pushes a verification-only plan to
  `queued`, and the scheduler admits it when a slot is free and starts the
  round then. The admission dispatches by branch — a plan on a development
  branch is dispatched exactly as before, word for word — and the
  verification round's source-phase set now includes `queued` for the
  verification branch. What the queue calls is the explicit
  `start_verification` entry in `backend/plan_lifecycle_service.py`, which
  does not depend on the pause checkpoint's dispatch.

### Added

- **The framework map: thirteen stages, one view, and the facts the code
  states (`scripts/generate_framework_map.py`, `docs/framework-map/`,
  `docs/map.md`).** The plan lifecycle was written down in prose and in
  the transition table, and the two drifted apart: the map of the stages
  a plan actually walks through existed only in the head of whoever was
  debugging it. The map is now a generated artefact.
  `scripts/generate_framework_map.py` reads the phase vocabulary and the
  transition tables out of `backend/plan_state.py` and its neighbours with
  `ast` — it reads the source of truth, it does not copy a hand-written
  list — and writes `docs/framework-map/graph.json`; a constant it cannot
  find, or cannot recognise the shape of, is skipped with a printed reason
  rather than guessed at. `--check` regenerates into memory and compares
  against the committed file, so "the map is stale" becomes a difference
  and an exit code. The Chinese one-line semantics of each phase are
  maintained by hand in `docs/framework-map/annotations.json` and merged
  by id; a phase with no annotation keeps an empty line.
  `backend/tests/static_gates/test_framework_map_is_fresh.py` runs the
  `--check` and pins the shape of the graph (13 stages, 37 phases, 35
  stage edges, 9 workflows), which turns "the map drifted" into a failed
  test instead of a reminder. The page itself
  (`docs/framework-map/index.html`) is a standalone static page: a dark
  star map, thirteen stages laid out as a Z-shaped journey from **Start**
  to **Terminal**, one single view that draws the automatic flow as solid
  lines and the operator's manual moves as dashed lines that stay hidden
  until asked for; clicking a stage opens its detail card beside it,
  with the phases it runs through, the facts the code states about it, the
  workflows that belong to it and the concurrency rows it owns. The
  frontend dependencies (cytoscape 3.35.0, cytoscape-fcose 2.2.0 and
  their externals) are vendored into the repository, with their exact
  versions, source URLs and sha256 recorded in
  `docs/framework-map/vendor/README.md` — no CDN is fetched at runtime.
  `docs/map.md` embeds the page and `mkdocs.yml` carries it in the nav.

- **The map draws the finishing gate as an explicit override, not as a row
  of the transition table (`scripts/generate_framework_map.py`,
  `docs/map.zh.md`).** The transition table deliberately gives
  `verification_passed` no outgoing edge — that is a safety boundary, not
  an oversight — while the production path does move a plan from a passed
  verification into the finishing stage, by an explicit override in the
  finishing gate. The map left that move out, so the drawn journey broke
  exactly where the code is explicit: the reader saw verification and
  terminal with nothing in between. The edge is drawn now, and it is
  drawn as what it is — an explicit override by the finishing gate, in the
  same class as `queue → verification`, not a line of the transition
  table.

- **The docs site, the map and the repository link to each other in both
  directions (`README.md`, `docs/index.md`, `docs/map.md`,
  `docs/framework-map/index.html`).** The framework map was reachable
  from the site and the site was reachable from the repository, but the
  map itself pointed nowhere: a reader who opened it in a new tab had no
  way back to the page that explains it, and a reader who arrived at the
  repository had to guess that the map existed. The three now link to each
  other in both directions — the repository's README and the site's front
  page point at the map, and the map points back at the page that embeds
  it.

### Changed

- **The conflict-resolution agent no longer receives a stdlib logger
  (`backend/postprocess/conflict_resolve.py`).** The finishing stage's
  merge-conflict agent crashed the moment it started: `create_coding_tool`
  calls the event-log interface `logger.info(event, msg, data=...)`, and a
  stdlib `logging.Logger._log()` does not accept a `data=` keyword — the
  exception was raised inside the child, before the agent did any work
  (observed on a production run). The factory no longer passes a logger,
  which is what every other caller (`backend/routes/phases.py` among them)
  does; a regression test in
  `backend/tests/unit/postprocess/test_merge_conflict_resolution.py` pins
  the convention.

- **A running sub-agent may not run the whole-repository gate on its own
  (`backend/config_registry.py`, `backend/configs/coding.yaml`).** The
  executor's prompt bounded nothing about the repository-wide suite: a task
  sub-agent once ran `pytest tests/`, the `tests/ci` meta-tests and a
  band/sharded full-suite run on its own, the task ran far longer than its
  own test command needs, and the whole plan queue stalled behind it —
  while the repository-wide gate belongs to the plan-level `full_ci`
  verification point, which runs it once after every task has finished. The
  prompt now says the opposite of what it used to leave open: the scope is
  this task's `test_command` and the test files it touches; the
  repository-wide suite, the CI entry and the `tests/ci` meta-tests belong
  to the plan-level gate. A sub-agent that genuinely needs a wider run
  stops and reports `DONE_WITH_CONCERNS` instead of running it, and the
  orchestrator decides. The planner's prompt is deliberately left without
  the rule: the planner is not the actor that would run the gate.

### Removed

- **The token-convergence acceptance ledger is retired
  (`docs/development/token-convergence-acceptance.md`,
  `backend/tests/static_gates/test_token_convergence_acceptance_doc.py`).**
  The six token-convergence acceptance conditions were accompanied by an
  internal acceptance ledger: a document of operator-run cells whose local
  re-runs were still pending, and a static gate that held that document in
  place. The ledger was a snapshot of an unfinished re-run, kept alive by a
  gate that read like a completed audit — and the 0.2.0 release notes
  already said so: it is not release content. It is deleted here, in both
  languages, together with the gate that required it to exist. The
  scan-consistency criterion moves with it: the commit scan and the tree
  scan now compare against the tree the pending commit writes
  (`git write-tree`) rather than against `HEAD`, so a deletion commit no
  longer makes the two sides disagree by construction — `HEAD` is the
  previous commit, and a staged deletion is exactly the case that made
  this test fail for the ordinary reason "you have uncommitted work".

## [0.2.0] - 2026-11-30

**PDT 0.2 — an auditable round, and a first-class finishing stage.** This
release turns the verification round into a ledger you can audit: the
round's close re-decides the gates it deferred by the round's own final
conclusions, a gate that could not answer says so instead of borrowing
an older round's junit, and a verdict whose output does not conform is
no longer filed as a code defect. The finishing (收尾) stage became a
lifecycle of its own — 收尾中 / 收尾失败 / 收尾成功 — visible in the
scheduler panel and on the notification card, with a bounded,
human-triggered resume for a plan that failed to finish. The scheduler
view gained a finishing section and an address of its own
(`#/scheduler`). On the security side, the keychain read left the
process that serves requests: a launcher resolves the notification
secrets once and `exec`s the server, and an opt-in signed reader
narrows each item's access list to a binary you built yourself. The CI
gate set grew with it: a judgment-surface entry point, a five-commit
cap per pull request, a changelog gate for judgment changes, and a red
gate that names the lane that failed. The full version of these notes is
docs/releases/v0.2.0.md.

### Added

- **A pre-generated verification plan coexists with the task list, and is
  consumed as written.** A plan directory that carried
  `verification_plan.json` beside `tasks.json` lost one of the two along
  the way. `backend/plan_artifacts.py` now keeps both artifacts, the plan
  routes serve both, and the verification round consumes the
  pre-generated plan instead of generating its own.

- **The scheduler panel has a 「收尾」 section of its own.** A plan that is
  being finished holds no slot and waits for no capacity, so it was in
  neither the queue nor the running list, and an operator could not see
  that a plan had reached the finishing stage at all. The scheduler
  snapshot document carries `finishing_plans`
  (`backend/routes/scheduler.py`) — the phase each plan is in, 收尾中 or
  收尾失败 — and the questions they wait on, with the same 延长 / 终止 /
  回答 operations the waiting table offers; it comes from the same read
  as the queue, and the panel makes no second request for it. The panel
  draws it in `frontend/index.html` and `frontend/app.js`.

- **The scheduler view has an address of its own.** Clicking the panel
  writes `#/scheduler` into the URL (`frontend/app.js`), so a refresh
  comes back to the panel instead of losing it; a `hashchange` to
  anything else goes back to the plan list.

- **`backend.secret_launcher` reads the keychain once, then becomes the
  server.** It resolves each notification secret, writes the values onto
  anonymous pipes, names the descriptors in the environment, and `exec`s
  `backend.server` — the same PID, so a supervisor's view of the service
  does not change. The server then reads the descriptors it inherited, so
  `credentials.read_secret` reports `"inherited_fd"` and has no keychain
  branch left to take. A deployment that leaves the keychain switched off
  is unaffected and still starts with `python -m backend.server`. See
  [Keychain migration](docs/operations/keychain-migration.md).

- **`tools/pdt-secret-reader/` — a reader you sign, and the rewrite that
  trusts it.** An item filed by `security` names `/usr/bin/security` as
  its trusted application, and that is an Apple-signed binary every
  process on the machine may execute; the default list therefore hands the
  secret to anything that can run one command, and does it silently.
  `setup.sh build` issues a self-signed certificate and a signed reader,
  `adopt --widen` adds that reader to each item's list while keeping what
  is already trusted there, and `adopt --narrow` rewrites those lists with
  the reader alone. Reads go through `PDT_SECRET_READER_PATH` when it is
  set, with the same argv `security` was given, so nothing else about the
  read changes. The procedure, its exit codes, and what it does **not**
  protect against are in its README.

### Changed

- **`secrets verify` now asks the machine, not the process.** The command
  reads the keychain directly, because that is the question an operator
  can act on: a server started without the launcher would report `missing`
  for everything and explain nothing. It still prints `source=keychain`,
  which now means "this machine's keychain holds it" rather than "the
  server will resolve it".

- **A Feishu card gets a new message only after a run has truly ended.**
  A repair round re-dispatching the executor keeps the same card (the old
  rule rotated whenever `started_at` moved, so one smoothly running plan
  popped two extra cards in a day); the restart sweep for stranded cards
  covers only plans the state machine wrote within the last 24 hours
  (`PDT_STRANDED_CARD_MAX_AGE_HOURS`, `0` disables it); and a historical
  plan's card self-heal (its old message was deleted) no longer sends a
  new card — it only clears the dead message id.

- **The status readers adjudicate coexistence instead of degrading.** A plan
  directory that holds both a task list and a plan document is a legal plan —
  the task list owns it, the plan document is an extra artefact — so the
  readers that describe it now say so. The assembly
  (`backend/plan_status.py`) still refuses a directory it cannot adjudicate;
  the readers carry the rule and ask again under it, and they all come in
  through one door (`plan_status.build_plan_status_for_reader`), so no two
  outlets can answer differently about the same plan. Before this,
  `GET /api/plan/{id}/state`, `GET /api/verification/{id}/status` and
  `GET /api/execution/{id}/status` degraded such a plan to an empty snapshot
  — no phase, no version — while `GET /api/plan/{id}/status` answered it.
  Routes: `backend/routes/plans.py`, `backend/routes/phases.py`,
  `backend/routes/verification.py`, `backend/routes/execution.py`.

### 判定语义变更

*Judgment semantics changed. The heading is spelled the same in both
languages on purpose: the CI gate reads one string out of both
changelogs, and a section that exists in only one of them is a section
half the readers never see.*

- **The status snapshot's four verification fields have exactly one source,
  and the mirror column is not it.** `GET /api/plan/{id}/status` answers with
  `verification_status` / `verification_round` / `verification_max_rounds` /
  `verification_stop_reason`, and the card header is a pure function of them.
  They used to have TWO sources: `plan_verification` (the authoritative table)
  and the `plan_routing.verification` mirror column, which the read path
  reconciled — a TERMINAL mirror verdict overrode a stale `plan_verification`
  value, and said so in a rate-limited warning.

  The overlay is gone, because the mirror no longer carries a verdict. Its one
  remaining writer, `RoutingRepository.write_verification_baseline` in
  `backend/state_machine/repositories/routing_repository.py`, freezes the
  reviewed baseline — and the hash of the document it was frozen from — into
  it; a column that holds a frozen baseline cannot answer "what is this
  plan's verdict", so there is nothing in it to reconcile against, and letting
  it override the authoritative row published a verdict no write path
  supported. The column itself was NOT deleted: the baseline lives there and
  nowhere else. The reconciliation and its rate-limit table are removed from
  `backend/plan_status.py` and `backend/routes/plans.py`; the four fields now
  come from the `plan_verification` row and from nothing else.

  A stop also stopped writing a status string into a delegated round's handle
  record. `backend/routes/verification.py` restores the 2026-11-13
  "process facts first" condition: only a record with no process behind it —
  a legacy round's record — receives `verification_status` / `stop_reason` /
  `updated_at`. The durable `plan_verification` write is unchanged.

  **Known leftovers of this merge. Each one is a hunk that survived on one
  side only; each is named here, and none of them is treated as resolved.
  Two statuses are kept apart below, because on this branch they moved apart:
  the *element* — what the losing side carried and this tree still does not
  carry — is unrestored in every single entry below; the *gate* that sits
  beside an entry may have turned green, or had its frozen baseline moved
  forward, because this branch's contract won the merge. A green gate there
  is not the element coming back.**

  - *This branch's side —* `backend/verification_loop.py:2212`
    (`_update_plan_state_to_terminal`) is not in the merged tree. It wrote the
    round's terminal verdict into `plan_routing.verification` outside the state
    authority. **Not restored**: restoring it would write
    `plan_routing.verification` outside `state_authority.apply` /
    `bootstrap_plan`, which is mutually exclusive with the single-write-path
    gate (`backend/tests/static_gates/test_authority_write_path_is_single.py`)
    and with the undeclared-write guard — an undeclared write must fail, not be
    loosened — and it would turn
    `backend/tests/static_gates/test_verification_mirror_write_removed.py`
    red, since that gate pins the machine's disappearance. **The element is
    still unrestored**: the function is absent from this tree — the branch-side
    mirror test still gets `AttributeError: module 'verification_loop' has no attribute '_update_plan_state_to_terminal'` — and the gate
    `backend/tests/static_gates/test_verification_mirror_write_removed.py`,
    which pins its disappearance, is green today precisely because the
    machine is gone. The other side's semantics live in the round-close
    write to the authoritative `plan_verification` row:
    `_persist_verification_terminal` (in `backend/verification_loop.py`)
    hands that verdict to
    `backend/state_machine/repositories/verification_repository.py:619`
    (`complete_round`) — the round's terminal state is recorded on that
    row there, and that file's bytes are the ones the pin table below
    freezes (`backend/tests/static_gates/test_verification_mode_scope_gates.py`),
    so this anchor cannot drift under a rewrite of the loop.
  - *This branch's side —* `_mirror_verification_to_routing` in
    `backend/state_machine/repositories/verification_repository.py` is not in
    the merged tree either: the same mirror write machine one layer down, in
    the repository itself. **Not restored**, for the same reason as the entry
    above. **The element is still unrestored**: the name has no definition in
    the tree — its only mention is a comment at
    `backend/tests/unit/test_single_write_path.py:79` — and the file's frozen
    bytes are the ones without it (see the frozen-baseline entry below). The
    column's only remaining writer is
    `RoutingRepository.write_verification_baseline`
    (`backend/state_machine/repositories/routing_repository.py:862`), and the
    write it issues goes through the authority path
    (`backend/state_machine/repositories/routing_repository.py:909`).
  - *The upstream side —* the direct `INSERT` / `UPDATE plan_routing ... verification`
    SQL in `backend/state_machine/repositories/routing_repository.py`
    is not in the merged tree. **Not restored**: on this branch every
    `plan_routing` write goes through the state authority, so a direct SQL
    write inside the repository is exactly what the single-write-path gate
    forbids. **The element is still unrestored**: that file carries no
    hand-written routing SQL today. The semantics are carried by the authority
    path — `backend/state_machine/repositories/routing_repository.py:862` and
    `:909`.
  - *The upstream side —* the 2026-11-04 ten-line rationale in
    `backend/routes/verification.py`, which explains why a phase reset must not
    clear the `verification` column, is not in the merged tree in its original
    wording. **Not restored verbatim**: the merged note
    (`backend/routes/verification.py:578-582`) states the same rule — the
    column holds the frozen baseline, and a phase reset does not invalidate it
    — but a reader looking for the upstream sentence will not find it.
    **The element is still unrestored**: the upstream wording is not in the
    tree, only the merged note that carries the same rule.
  - *The base side —* `test_only_baseline_writer_touches_the_column` in
    `backend/tests/static_gates/test_plan_routing_verification_is_not_a_source.py`
    scans the tree for a writer of `plan_routing.verification` and asserts
    there is exactly one. The base's expectation (a direct `UPDATE plan_routing`
    inside the repository) and this branch's single-write-path gate are
    mutually exclusive — no implementation satisfies both. **Not restored**:
    that expectation is not in this tree, and the column still has no
    hand-written SQL writer in
    `backend/state_machine/repositories/routing_repository.py`. The semantics
    are carried by the authority path —
    `backend/state_machine/repositories/routing_repository.py:862` (the owner)
    and `:909` (the write it issues). **The gate next to it has turned green,
    and that is not the element coming back**: the scanner now counts the
    authority payload `{"plan_routing": {"verification": …}}` as the write it
    is, so the base's "exactly one writer" assertion holds on the authority's
    terms — the test in
    `backend/tests/static_gates/test_plan_routing_verification_is_not_a_source.py`
    passes on this tree, where it used to fail on "the scanner found no
    writer … 'no violation' means nothing here".
  - *The base side —* test files that write `plan_routing` rows directly
    conflict with this branch's rule that only the authority harness writes in
    the test tree (`backend/tests/static_gates/test_authority_write_path_is_single.py`).
    **Not restored**: base's hand-written routing-row writes are not in this
    tree — the merge brought in 19 upstream test modules that wrote
    `INSERT INTO plan_routing (...)` with their own SQL, and those call sites
    were migrated to reach the harness instead
    (`authority_harness.insert_plan_routing_row`,
    `backend/tests/fixtures/authority_harness.py:357`), so base's direct-write
    style was not brought back. **The gate next to it has turned green, and
    that is not the element coming back**: `test_the_write_path_is_single`
    asserts that the test tree has exactly one writer of an authority row, and
    the scan reports the harness
    (`backend/tests/fixtures/authority_harness.py`) as the only one — and the
    gate that keeps it that way,
    `backend/tests/static_gates/test_authority_write_path_is_single.py`, is
    green on this tree.
  - *This branch —* five cases in
    `backend/tests/unit/test_single_write_verification_repo.py` were written
    against the mirror machinery, and they were red: the round reset and the
    repair each wanted a mirror write that went through the authority,
    another wanted one that reached it exactly once, a fourth wanted the
    loop's own mirror writer, and the fifth wanted a mirror write that a
    replay left alone. **Not restored**: the mirror semantics took the
    upstream side, so the mirror write machine these five look for is gone —
    making them green the way they were written would mean restoring the very
    element the first two entries above name. **The element is still
    unrestored**: the machine is still absent from this tree — the surviving
    contract asserts that absence at
    `backend/tests/unit/test_single_write_verification_repo.py:255`, and the
    tree-wide gate that pins the machine's disappearance is
    `backend/tests/static_gates/test_verification_mirror_write_removed.py:17`.
    Those five cases have since been rewritten against the surviving contract
    (`bc1e786`), and the semantics they looked for now live in the surviving
    cases — `test_the_round_reset_writes_only_the_authoritative_row`
    (`backend/tests/unit/test_single_write_verification_repo.py:142`),
    `test_the_repair_writes_only_the_authoritative_row` (`:174`),
    `test_the_verification_loop_holds_no_mirror_writer` (`:255`),
    `test_the_baseline_write_is_the_only_writer_and_it_goes_through_the_authority`
    (`:284`) and `test_a_replayed_reset_writes_no_routing_row` (`:425`) — and
    the file `backend/tests/unit/test_single_write_verification_repo.py`,
    where they now live, is green today: a rewritten test, not a restored
    mirror machine.
    The five sibling tests in `backend/tests/unit/test_single_write_routes.py`
    — `test_the_reset_goes_through_the_authority`,
    `test_the_reset_carries_the_phase_and_version_it_read`,
    `test_a_reset_that_cannot_be_applied_does_not_happen`,
    `test_route_roll_uses_apply` and `test_a_refused_phase_roll_is_logged` —
    all went through one shared helper that called
    `RoutingRepository.write_plan_state(..., verification=...)` — a parameter
    upstream had already taken off the signature — so all five failed with
    `TypeError: ... got an unexpected keyword argument 'verification'`. That
    helper has since been rewritten against the surviving contract (the plan
    is made through the harness —
    `backend/tests/fixtures/authority_harness.py:639` — and the mirror column
    is not written at all), and the file
    `backend/tests/unit/test_single_write_routes.py` is green today — a
    rewritten test, not a restored mirror machine.
  - *This merge also left two frozen baselines behind.*
    `backend/tests/static_gates/test_verification_mode_scope_gates.py` pins the
    bytes of `backend/state_machine/repositories/verification_repository.py`
    in two separate tables — `FROZEN_WRITE_PATH_SURFACE_SHA256` and
    `FROZEN_VERIFICATION_REPOSITORY_SURFACE_SHA256`. **The element is still
    unrestored**: that file's content is itself the known leftover named
    above — the branch's mirror write machine is not in the merged tree — and
    the bytes now pinned are the ones without it. **The baselines have moved
    forward, and that is not the element coming back**: both pins hold the
    file's sha256 as it stands today
    (`c8acd284f0ee46ca0c9cb868a982f23e37bcd428b422f77bf555eb8e98235624`;
    the value the branch's approved state carried when this merge landed was
    `1ab0496a2b62d113bbf746cf092ce17831dbe88ccfcfeeae93f935b93ffb40ca`) at
    `backend/tests/static_gates/test_verification_mode_scope_gates.py:3709`
    — the `FROZEN_WRITE_PATH_SURFACE_SHA256` entry for
    `backend/state_machine/repositories/verification_repository.py` — and at
    `backend/tests/static_gates/test_verification_mode_scope_gates.py:3818`
    — the `FROZEN_VERIFICATION_REPOSITORY_SURFACE_SHA256` entry for the same
    file — so `test_write_path_surface_is_frozen` and
    `test_verification_repository_surface_is_frozen` are green today — the
    gate that holds those two pins,
    `backend/tests/static_gates/test_verification_mode_scope_gates.py`, runs
    on every change.
    Moving a freeze is not declaring a leftover resolved: the pinned bytes
    still contain no mirror write machine.

- **The frozen baselines of the static gates moved with the approved
  design.** The state-authority work changes what the schema looks like
  and what the write path does, so three frozen baselines in
  `backend/tests/static_gates/test_verification_mode_scope_gates.py` and
  one expected set in
  `backend/tests/static_gates/test_sqlite_schema_tables_exactly_four_plus_version.py`
  were re-pinned to the branch's approved state: the schema DDL hash,
  the byte-for-byte hash of `backend/verification_loop.py`, the
  byte-for-byte hash of `backend/state_machine/db/schema.py`, and the
  expected `sqlite_master` table set, which grows by exactly one name —
  `state_audit`, the append-only audit table the authority writes beside
  the tables it owns. The delta behind the DDL hash is that same table
  plus the executor-identity columns added to `plan_routing`. **Moving a
  freeze is not loosening a gate**: the compared scope, the asserted set
  and the byte-for-byte strength of every comparison are unchanged, so
  the next unapproved edit to any of those files still turns the gate
  red.

- **The card's title now follows the finishing (收尾) lifecycle, and a
  finished plan never says 「验证通过」 again.**
  `backend/notifications/cards.py` decides the header in the finishing
  lifecycle's order: a plan in `post_processing` says
  「🧹 收尾中 · <plan_id>」 (the old title carried a 「✅ 验证通过 · 」
  prefix), a plan parked at `postprocess_failed` keeps saying
  「⚠️ 收尾失败（待决定是否续跑）· <plan_id>」, a plan the finishing stage
  closed says 「✅ 收尾成功 · <plan_id>」, and a plan that never entered
  the finishing stage keeps 「✅ 已完成 · <plan_id>」. **The judgment did
  change**: 「✅ 验证通过」 is now the header of a plan that has neither
  entered the finishing stage nor completed — a plan whose phase is
  `completed` says what it is done with, not what it was verified as.
  That is what the operator asked for: a plan that reached 收尾中 can end
  as 收尾失败 or as 收尾成功, and it cannot go back to 验证通过. The fact
  "this plan ran the finishing stage" travels in the snapshot
  (`plan_status.PlanStatus.post_processing_seen`, read off the routing
  row's phase ledger by `backend/routes/plans.py`), because the notifier
  builds the card of a finished plan without the plan's summary — a
  summary-only signal would be missing on exactly the cards that need
  it. **No verification verdict changed**: a round still reports what it
  reported; only the card's headline changed.

- **The Feishu card no longer loses the 收尾失败, and an update the
  throttle held back is no longer lost with it.**
  `backend/notifications/feishu_notifier.py` takes `postprocess_failed`
  into the terminal phase set (`backend/routes/plans.py` takes it too —
  the two sets are pinned equal by an existing test): a finishing
  failure now rotates the card and sends a fresh one, and the rotation
  is a bypass, so the 收尾失败 card goes out **immediately** instead of
  being held behind the min_interval (60 s). That is how the finishing
  failure of 2026-11-29 23:25 was lost: the phase event arrived seven
  seconds later, was skipped by the throttle, and the skip branch of
  the time wrote no pending state at all, so that card was never
  pushed again. The same change turns that branch from *dropping* into
  *deferring*: the held update and its phase are recorded on the
  plan's card state, and every worker tick delivers them once the
  window closes — no new event needed. **The judgment did change**: the
  terminal phase set carries one more phase, and the 收尾失败 card now
  reaches the chat. The plans listing is unaffected — a plan parked at
  `postprocess_failed` necessarily carries a verification row, is judged
  by the workflow terminal phases, and stays in the listing. **No
  verification verdict changed**: a round still reports what it
  reported.

- **A merged integration is reverted whole.** The merge that wired the
  code-execution backend into the tree is undone by one revert commit;
  the judgment modules it carried, such as
  `backend/verification_ci_runner.py`, return to their pre-merge
  versions.

- **A round's close judges the deferred gates by the round's own final
  conclusions.** `backend/verification_executor.py` takes the round's
  execution envelope from `backend/verification_agent.py` at the close
  and reads the current round's ledger before the cross-round verdict
  table, so a stale `BLOCKED` left by an earlier round no longer keeps
  a deferred full gate from being dispatched; when neither ledger holds
  a terminal success the previous behaviour is kept word for word.

- **A deferred full gate runs at the round's close once its blocker is
  green.** `backend/verification_executor.py` re-reads the round's own
  ledger before the close rerun, so a gate layer the process-local table
  forgot (a rebuilt executor, a resumed round) is still dispatched; the
  ledger's reason is kept when the executor cannot see the blocking
  verdict. A gate that was never asked is no longer reported as a skip.

- **A gate that could not answer no longer cites the previous round's
  junit.** `backend/verification_ci_runner.py` decides freshness from the
  report's own timestamp and fails the gate INCONCLUSIVE when this round
  wrote none, instead of attaching a stale report from an earlier round as
  its evidence; stale reports are cleared first, and a cleanup failure is
  recorded rather than swallowed. `backend/verification_plan_delta.py`
  recognises the script names inside a command (including Chinese
  punctuation and absolute paths), so a command that only moved to another
  script is no longer read as "no change". **No verdict changed**: a gate
  that really passed still passes, and one that really failed still fails.

- **A paused plan is only stopped when its processes really are.** The
  repair-round pause in `backend/verification_loop.py` reads the plan's
  process ledger after the stop and reports `pause_kill_incomplete` when
  anything of the plan is still alive, instead of treating the executor's
  exit as proof that the work stopped — a plan never says "stopped" while
  part of it still runs. **No verdict changed**: what a round reports
  about its verification points is unchanged.

- **A red CI gate names the lane that failed.** `scripts/ci_gha.sh`
  prints the failing job(s) of the run before it emits the FAILED
  verdict — the job list is already in hand — so a red whole-repo gate
  carries locatable evidence instead of an exit code alone. **No verdict
  changed**: the gate's pass/fail decision is the same.

- **A terminal failure announces its own review once.** When execution or
  verification settles on a terminal failure, `backend/verification_loop.py`
  announces a failure review after the terminal phase is written — once per
  plan and round, and a failed announcement never raises. The decision it
  creates has no deadline and is not settled by the timeout window. **No
  verdict changed**: the status the round reports is the one it always
  reported.

- **A round reclaims the services it declared from its own ledger.**
  `backend/verification_agent.py` hands the round's plan directory and
  service ledger to the declared-service reclamation, so a listener left
  behind by an earlier round is recognised as the service it is instead of
  turning the whole round into environment-blocked. **No verdict changed**:
  a service that really is foreign is still refused.

- **The scheduler card tells the finishing stage apart from a running
  verification.** While the finishing stage ran, the card said 「验证中」
  the whole time; a plan parked at a failed finishing stage stopped
  pushing entirely, so the card froze on its last pre-failure content and
  nobody was told the plan was waiting for a human. The card now has a
  label and a header for each of the two phases (「收尾中」 /
  「收尾失败（待决定是否续跑）」), and each transition publishes a state
  event so the card is refreshed when it happens. **No verdict changed**:
  verification still reports whatever it reported, `verification_status`
  still reads `running` throughout the stage, and the plan keeps its
  scheduler slot.

- **`scripts/ci_judgment_surface.sh` is the one entry point for the three
  judgment-surface checks, and `.github/workflows/ci.yml` runs it as a
  gate.** The judgment surface is described by three artifacts that are
  allowed to drift apart: the manifest of the functions that decide
  PASS/FAIL, the decision tables that manifest names, and the behavioural
  goldens frozen from what those functions return today. Each of the three
  had its own checker, and three separate entry points are three ways for
  the chain to rot — one link can stop running while the other two keep
  reporting green, and the reader of a CI log has to know which of the three
  to believe. The script now runs all three in order and answers with one
  number: the census check is advisory, because a manifest that no longer
  matches the code warns; the static gate that says the named tables are
  really there and the behavioural goldens are the ones that block. The
  workflow runs the script as its own `judgment-surface-consistency` job,
  and the merge gate lists that job among the ones it waits for — so the
  three checks are no longer a step inside a lane whose name says nothing
  about the judgment surface.

- **`backend/verification_loop.py` gains a bounded resume entry for the
  finishing stage.** A plan parked in `postprocess_failed` used to have no
  way out: the phase existed, but nothing could trigger it. A human can now
  call the resume endpoint, which continues only the items the progress file
  records as unfinished or failed — an item whose outward action already
  succeeded is not performed again. Nothing resumes on its own, and the
  number of resumes is capped by a fixed retry budget
  (`backend/postprocess/retry_budget.py`): a resume repeats an outward
  action (open a PR, push), and an unbounded loop of those is exactly what
  this human-gated stage exists to prevent.

- **`.github/workflows/ci.yml` now caps a pull request at five commits.**
  The cap turns "squash before opening" into a check instead of a habit:
  past five commits the branch's history stops reading as one decision,
  and the per-commit CI record that makes a merge auditable is the first
  thing to go. The job reads `pull_request.commits` — the number the pull
  request itself shows — and joins the merge gate's `needs`.

- **A failure point blocks only under the dual condition.** `decide()` in
  `backend/framework_fix/classifier.py` is the whole of the new rule: a
  failure blocks when it is acceptance-critical **and** either the failure
  was reproduced as a framework defect (`framework_deterministic`,
  `framework_timeout`) or the change went out of scope. Both halves have
  to hold — the first one alone, or the second one alone, is not a
  framework defect. A failure that is not acceptance-critical never
  blocks, whatever else is true of it. A reproduction that came back
  `flake` or `not_reproducible` does not block either, and it outranks
  the out-of-scope half: a run that has just been shown to be flaky is
  not held on the strength of a change that also wandered. The
  out-of-scope half stands on its own — a change that reached outside the
  plan's scope blocks without anyone having to reproduce anything first.
  A failure that was reproduced but cannot be classified is `unclassified`
  and is registered as evidence; two such rounds in a row are `exhausted`
  and go to a human; a failure that has not been reproduced yet is
  `needs_repro` and does not block yet. What comes out is a
  `FailureDecision`, whose `blocking` flag is true exactly when the
  disposition is `blocking` — and never `not_blocking`, which is what a
  non-critical failure and a flaky reproduction both produce.

- **A plan now has a kind, and the executor reads it in exactly one
  place.** `plan_kind` (`backend/plan_state.py`) says what a plan is:
  `normal` for an ordinary business plan, `framework_fix` for a plan that
  exists to repair the framework itself. The executor (`backend/agent.py`)
  carries exactly one judgment seam, `plan_start_decision()`: a
  `framework_fix` plan skips the wait for a scheduled batch and starts its
  current task directly, because the point of such a plan is to reach that
  task now. Nothing else about execution changed — no second execution
  path, no new scheduling mechanism, no second judgment. A plan that says
  nothing about its kind is treated as `normal` and behaves exactly as
  before, and a plan whose kind cannot be read raises instead of being
  guessed at: guessing `normal` would silently change what that plan is
  doing, and the plan itself would never know.

- **Verification results are appended per tree, and the status endpoint
  now says which tree a verdict came from.** A result row is written once
  and never updated: the same verification point run again on another tree
  appends another row to the append-only table `plan_verification_result`
  (`backend/state_machine/db/schema.py`), so what was tried on which code
  is kept rather than overwritten — a failure that overwrote its own
  earlier row would leave the ledger one row short. Reading those rows
  back is `read_vp_results()` (`backend/verification_persistence.py`),
  and the status response (`backend/routes/verification.py`) now carries
  `vp_results`: one row per verification point, the row from the most
  recent tree, with that point's `tree_fingerprint` and the number of
  rows it has accumulated as `history_count`. No conclusions yet is an
  empty list rather than a missing field, because "no verdict yet" is
  itself an answer. A plan held for a framework defect may not start or
  reset a verification round — that round is waiting for the framework to
  be repaired, not for another attempt — and the refusal is `409` with
  `blocked_on_framework_fix` and the fingerprint of the defect it is held
  on. A guard that cannot read the hold state refuses with `500` instead
  of letting the round through: a guard that reads "could not tell" as
  "not held" is not a guard.

- **The base-drift check now names its base per plan
  (`backend/verification_agent.py`).** The base a branch is measured
  against is a property of the **repository**, not of the deployment:
  the remote may be called `origin` or `github`, the default branch may
  be `main` or `master`. One environment variable cannot carry that,
  and the default `origin/main` did not resolve in every repository —
  where it did not, the check reported a failure every round and
  measured no drift at all, which reads in the log exactly like a
  branch that was never behind anything.

  Each plan now states its own base in
  `plans/<plan_id>/base_drift.json`, and the environment stays the
  fallback for every plan that says nothing. The layering is plan file
  over environment over default, so **a plan without that file behaves
  exactly as it did before** — same base, same mode, same result. The
  file never raises: a missing file, a broken one and a key of the
  wrong type each fall back to the layer underneath, key by key,
  because a typo in the configuration must not disable the check nor
  break the round that reads it. The alternative — guessing a list of
  candidate remote names — is what this replaces: it would have
  measured the wrong thing, or nothing, while looking as though it had
  worked.

- **A coding tool now has to be told which checkout it is about, and the
  failure fingerprint is decided by the payload.** `ClaudeCodingTool`
  (`backend/coding_tool.py`) takes its working root as a required
  keyword-only argument and refuses to be built without one — an unnamed
  root would run the child in the backend server's own directory, a
  different tree than the one the call is about. Every construction site
  names a root now: the verification orchestrator passes the plan's
  project directory into the tool it builds
  (`backend/verification_agent.py`), and the summarizer that decides a
  stuck attempt's verdict is handed the same root
  (`backend/verification_subagent.py`). The terminal-decision judge and
  the HITL port resolve that root instead of guessing one: the judge
  investigates in the tree it was told about and gets no tool at all
  when it cannot name one (`backend/verification/terminal_analysis.py`),
  while the port resolves the plan's registered project directory first
  and the plan's own directory second
  (`backend/hitl/terminal_decision_port.py`). The failure fingerprint
  follows the same one-authority-per-question rule: when the grader's own
  `failed_assertions` payload is present, the payload decides the
  fingerprint and the report's prose is not hashed around it, so one
  defect fingerprints the same way however the prose is reworded; the
  prose (`first_error_line`) takes part only when there is no payload to
  hash (`backend/verification/failure_fingerprint.py`).

- **A declared squash step may stage the product diff.**
  `backend/postprocess/executor.py` recognises the declared squash entry
  (`git reset --soft origin/main`, matched verbatim, and the entry's own
  `target` has to agree with it) and lets that one entry skip the
  porcelain criterion of the product-code guard: staging the branch diff
  is exactly what the entry is for, and the entry that follows it
  commits the result. **The content criterion is unchanged** —
  `reset --soft` does not touch file contents, so the sha256 comparison over
  the product-code paths still catches a real content change, and a
  rewrite during that entry is still red. **No verdict changed for any
  other entry**: a squash onto another base, a `git reset --mixed` or
  `--hard`, and any entry that writes product code are judged as
  before.

- **A Phase-2 gate layer that was deferred over a Phase-1 conclusion is
  re-decided against that conclusion's final state, and it runs in the same
  round once its blocker turns green.** `backend/verification_executor.py`
  keeps the deferred gate layer in the round's verdict ledger — the ledger
  is the truth about "this round a gate layer was deferred and has not run
  yet" — so a layer deferred while its blocker was still `BLOCKED` is found
  again even when the executor is rebuilt or the process is replaced, and
  the deferral reason is re-worded to name the blocker that blocks *now*:
  a reason never keeps naming a blocker that has already turned green.
  `backend/verification_agent.py` re-decides and dispatches those layers at
  the round's close — after the last thing that can still change a
  conclusion, and before the report is built — so a blocker that turns green
  later in the round still lets the gate layer run in that same round. A
  blocker that is still `FAILED` or `BLOCKED`, or has no conclusion at all,
  keeps the layer deferred exactly as before. **A verdict did change**: a
  round whose gate layer stayed deferred over a stale Phase-1 conclusion
  used to be reported as `SKIPPED`, and now carries the gate's own
  conclusion.

- **The whole-repo gate judges the current tree, not the branch
  history.** `scripts/ci_gha.sh` used to push HEAD itself to its
  throw-away probe branch, and pushing a ref runs the repository's
  pre-push hook, which scans every commit of the pushed ref that is not
  on a remote yet — so an old commit in the branch history that the
  current tree no longer contains could keep the gate from pushing its
  probe branch at all, and the gate went red without a lane ever
  having run. The probe branch now points at a single commit built from
  the tree of HEAD and parented on `origin/main`, so the hook scans the
  net change of the current tree against the base, and the branch
  history never enters the scan range. The history checks are not lost:
  the pre-push hook guards the real pushes of a branch, and ci.yml's
  `commit-range-privacy` job runs on pull requests — the gate dispatches
  `workflow_dispatch`, which never runs that job. **No verdict
  changed**: the gate still answers 0 / 1 / 3 exactly as before; what it
  pushes is what changed.

- **A verdict output that does not conform is no longer filed as a code
  failure.** A sub-agent answer that does not satisfy the verdict
  contract established nothing about the deliverable, so it is carried as
  `UNKNOWN` with the `infra` failure class instead of `FAILED`
  (`backend/verification_subagent.py`); a report entry that came back
  failed without ever claiming a deliverable defect is restored to
  `UNKNOWN` instead of buying a repair task for something nobody verified
  (`backend/verification_agent.py`); and the "no conclusion" status has a
  bucket of its own rather than being folded into the failure counts
  (`backend/verification_buckets.py`). The repair batch's ending is
  decided by one classifier, and a death of the executor is recorded
  beside that verdict instead of being written over it — so "the code is
  still wrong" and "there is still work to run" no longer collapse into
  one another (`backend/verification_loop.py`). The convergence summary
  reads the same ledger and sorts every plan into `passed`,
  `user_stopped`, `env_blocked`, `infra_flake`, `code_defect` or
  `unclassified` (`backend/verification/convergence_metrics.py`,
  `backend/routes/verification.py`). **A verdict did change**: a round
  that produced no conclusion used to be reported as a failure of the
  deliverable, and it is now reported as the absence of one.

- **A round's close re-decides the deferred gates one last time, after
  the environment re-run.** `backend/verification_agent.py` hands the
  executor the round's **final** execution envelope once more once the
  environment-blocked points have been re-run, and then re-decides the
  deferred gate layers: a blocker that only turned green in that re-run
  now lets its layer run in the same round, instead of the layer being
  reported deferred on a reason that stopped being true. **This changes
  the verdict**: a layer whose blocking point was flipped by the re-run
  is no longer reported as deferred — it carries its own conclusion.

- **The scheduler panel's projection module is held to a coverage floor,
  and a browser that cannot be driven fails the E2E lane instead of
  skipping it.** `.github/workflows/ci.yml` pins
  `plan_scheduler/fleet.py` — the module that decides what the panel
  shows — at 95% in the new-kernel coverage gate, turns on
  `PDT_REQUIRE_PLAYWRIGHT` so the shared browser gate fails a case it
  cannot drive rather than skipping it, leaves a junit report and the
  screenshots next to the logs so a red run says which case failed, and
  runs the two scheduler negative controls beside the existing ones.
  **This changes what CI judges**: a browser case that cannot run is
  now a red lane instead of a skip.

- **When finishing meets an upstream merge conflict, the framework
  resolves it instead of leaving a half-merged worktree behind.**
  Both finishing entries in `backend/verification_loop.py` (start and
  resume) install a conflict resolver: when `git merge origin/main`
  leaves unmerged paths, it collects the conflict manifest (files and
  conflict-block counts), then runs a scope-limited resolution agent
  (only the listed files, both sides' intent preserved, the narrowest
  test, `git commit --no-edit`), and verifies three machine facts
  (`MERGE_HEAD` gone, no unmerged paths, HEAD is a new merge commit).
  If verification fails it runs `git merge --abort` back to the
  pre-merge state and records the manifest and the agent's receipt as
  the item's evidence. Resume and the retry round abort a leftover
  `MERGE_HEAD` before running any item. **The judgment did change**:
  a conflict used to mean a failed finishing stage plus a stranded
  worktree; it now means one bounded, auditable resolution, and a
  clean rollback when that resolution does not hold.

## [0.1.2] - 2026-10-07

**What a run may touch, and what a green report proves.** Three capabilities
are new in this release: notification secrets that can be read from the
macOS keychain instead of the environment, coding sub-agents that can be
confined to an OS sandbox, and a verification step that can no longer pass
while an acceptance criterion has no verification point. The rest are fixes
to what you see while a plan runs, plus the repository's own checks, which
now block a merge rather than merely report on it.

### Added

- **Notification secrets can come from the macOS keychain instead of the
  environment.** The Feishu app secret and the Telegram bot token can live in
  a keychain of this project's own — not the login keychain, which holds
  every credential the account has ever saved — and reach the process that
  needs them over a file descriptor, so the value is in no environment and in
  no `ps eew` output. Off by default and macOS-only: a deployment that
  changes nothing keeps reading `backend/.env` exactly as before, and on
  Linux the keychain is not consulted at all. Enabled, it does not fall back:
  a missing item is reported missing rather than quietly read from a
  plaintext variable, because a silent downgrade to a value any process on
  the machine can read is worse than a clear failure.
  `backend/.venv/bin/python3 -m backend.cli secrets verify` reports which
  source each secret actually came from — until it says `source=keychain`,
  the migration is not done. See
  [Keychain migration](docs/operations/keychain-migration.md).
  ([#34](https://github.com/YongmaoLuo/Product-Development-Team/pull/34))

- **Coding sub-agents can run inside an OS sandbox.** Sub-agents are spawned
  with their confirmation prompts off, which is exactly when the filesystem
  needs a boundary that is not a prompt: point `PDT_SANDBOX_PROFILE` at a
  Seatbelt profile (a template ships as
  `example/sandbox_profile.sb.example`) and every sub-agent runs inside it.
  Nothing configured means nothing changes — the identical command line as
  before. A profile that is configured but cannot be applied stops the run
  instead of spawning anyway: a sandbox that quietly turns itself off is
  worse than none, because the configuration still says it is on. See
  [Configuration](docs/operations/configuration.md).
  ([#34](https://github.com/YongmaoLuo/Product-Development-Team/pull/34))

- **Verification can no longer pass while an acceptance criterion has no
  verification point.** A criterion could be dropped during test design and
  nothing would notice: no verification point judged it, and the report still
  said PASSED, so the omission was invisible from the outside. The plan is
  now cross-checked against the PRD's acceptance criteria; an uncovered one
  sends the planner back to add a point for it, and a gap that survives the
  retry is recorded on the plan rather than lost inside a green report. The
  match is deliberately narrow — only criteria carrying an explicit
  `【label】` are checked, and an unlabelled sentence is skipped rather than
  guessed at — because a false accusation against a healthy plan costs more
  than a miss.
  ([#34](https://github.com/YongmaoLuo/Product-Development-Team/pull/34))

### Changed

- **A merge is blocked by the checks that ran, not by the ones that were
  skipped.** GitHub treats a skipped check as a pass, so marking the checks
  *after* the tests as mandatory never made the tests mandatory; one check
  now reads the result of every check on the pull request and fails unless
  all of them succeeded. The repository's static contract checks run as their
  own step ahead of the test suites, so a broken contract costs one machine
  instead of twenty, and the check that guards merging no longer runs on
  manual runs — where it was red by construction. `main` also stopped
  re-running the whole suite after a merge: the pull request already ran it,
  on the tree that lands.
  ([#23](https://github.com/YongmaoLuo/Product-Development-Team/pull/23),
  [#24](https://github.com/YongmaoLuo/Product-Development-Team/pull/24),
  [#30](https://github.com/YongmaoLuo/Product-Development-Team/pull/30),
  [#31](https://github.com/YongmaoLuo/Product-Development-Team/pull/31))

- **The privacy and secret scans now cover history, and what a merge copies
  into it.** A check that reads only the working tree cannot see a commit
  that added a private identifier and a later commit that removed it: the
  tree is clean while the commit stays fetchable by its SHA. The scans now
  walk every commit in a range, and they cover the three fields GitHub copies
  verbatim into `main`'s history — the branch name, the pull-request title
  and its body. A pre-push hook ships alongside
  (`scripts/install_git_hooks.sh`) so a failure lands before the push, when
  fixing it is a rewrite rather than a history problem.
  ([#2](https://github.com/YongmaoLuo/Product-Development-Team/pull/2),
  [#30](https://github.com/YongmaoLuo/Product-Development-Team/pull/30))

- **Installing the backend goes through one locked dependency set.**
  `uv sync --project backend` replaces the pip steps, and
  `backend/pyproject.toml` with `backend/uv.lock` pins the whole transitive
  tree — a fresh clone installs what CI tested. CI installs with `--locked`,
  so a manifest and a lock that have drifted apart fail instead of being
  silently re-resolved into whatever the index offers that day. Python 3.11
  is now a structural requirement (`>=3.11,<3.12`): uv refuses to build the
  environment on an interpreter this tree has never been tested on.
  ([#35](https://github.com/YongmaoLuo/Product-Development-Team/pull/35),
  [#36](https://github.com/YongmaoLuo/Product-Development-Team/pull/36))

- **Credential-bearing scratch files have a home of their own.** The
  sub-agent settings file carries the routed provider's key; it was already
  written private and redacted once the process that needed it exited, but it
  landed in the system temp directory — a different path on every machine,
  and collected by nothing. It now lives under `~/.pdt-scratch`: one
  predictable location per user, private by mode, with each dispatch's
  directory removed once it is 30 days old — long enough for the post-mortem
  the redacted copy is kept for.
  ([#11](https://github.com/YongmaoLuo/Product-Development-Team/pull/11))

### Fixed

- **A plan's progress cards say what is running at every moment.** The Feishu
  cards, and the Telegram messages beside them, could go silent — a bare
  "verifying" with no name while the round was planning or judging — freeze
  on a stale body, contradict themselves after a repair round, or compute an
  elapsed time in the wrong timezone, so a ten-minute window could read as
  eight hours; Telegram also opened a new message for a state that had not
  changed. Current activity is now derived from the execution log whenever no
  task or verification point can name it, header and body are reconciled
  against the same source, and an unchanged card is updated in place.
  ([#33](https://github.com/YongmaoLuo/Product-Development-Team/pull/33))

- **A task that was split no longer comes back as an empty row.** When the
  executor split a task into its sub-tasks, a later bookkeeping write could
  re-create the removed parent with nothing in it — no status, no title — and
  the scheduler would stop with "No schedulable micro-layer found" while
  every real sub-task sat pending. The guard that keeps removed tasks out now
  covers every write path, and a write it skips is logged rather than dropped
  in silence.
  ([#29](https://github.com/YongmaoLuo/Product-Development-Team/pull/29))

- **Three ways a task could fail for reasons that were not its own.** Prose
  in a sub-agent's report could be parsed as a file path and written to disk
  — one run died on `File name too long` — and a captured target that is not
  a usable in-project path is now skipped as prose instead. A task whose
  declared test command demands a clean tree (a restore or revert task, whose
  success condition is an empty diff) was failed by the empty-diff check for
  producing exactly the tree it was asked to produce; it is recognised now.
  And a task the executor split into children could survive as a failed
  parent beside children that had all completed.
  ([#34](https://github.com/YongmaoLuo/Product-Development-Team/pull/34))

- **Stopping a service can no longer be misreported, and a start is only a
  start if it is ours.** The check for "is anything on this port" asked which
  process *mentioned* the port instead of which process was *listening* on
  it: a client connection that had already closed could make an empty port
  look occupied, and a clean stop could be reported as a failure. A service
  was also recorded as started whenever anything answered on its port — even
  a process this tool had not spawned. The check now asks for the listener,
  and a start counts only when the listener is the process that was started.
  ([#21](https://github.com/YongmaoLuo/Product-Development-Team/pull/21))

- **A cleanup can no longer become a broadcast.** The code that stops a
  subprocess and everything it spawned accepted ids that were not real
  processes; the value 1 does not mean "the first group" to the kernel — it
  means the signal goes to every process of the same user, which on your
  machine is everything you own. The id is now checked before the call: 0 and
  1 are refused, along with the placeholder values that used to slip past a
  type check.
  ([#14](https://github.com/YongmaoLuo/Product-Development-Team/pull/14),
  [#21](https://github.com/YongmaoLuo/Product-Development-Team/pull/21))

- **A green test run is evidence about the code, not about where or in what
  order it happened to run.** Tests used to leave runtime state behind for
  whichever test came next, so an assertion could pass because of its
  position in the run; every test now starts from empty state, and each
  parallel suite executes its files in a shuffled order whose seed is logged,
  so the next run is reproducible. Those suites were also cut to a size that
  finishes inside the time budget of the machine running them. And the
  concurrency stress test can no longer report two tasks holding one file:
  its overlap window was measured slightly past the moment the lock was
  released, so the violation it printed was an artifact of the measurement
  rather than of the lock.
  ([#7](https://github.com/YongmaoLuo/Product-Development-Team/pull/7),
  [#24](https://github.com/YongmaoLuo/Product-Development-Team/pull/24),
  [#32](https://github.com/YongmaoLuo/Product-Development-Team/pull/32))

## [0.1.0] - 2026-09-29

The first release, and the repository's initial commit: there is no earlier
state to compare against, and everything in this section is new.

### Added

- **A spec-driven agent harness: one operator, one idea, to a verified
  delivery.** It does the work the dozens of people on a product development
  team would do, and it runs as a loop rather than a pipeline — each round is
  judged against the artifacts the earlier rounds produced, and every step
  advances on the decision points the previous step made. That is what keeps
  the work converging on the right answer instead of drifting to a plausible
  one, and it is what makes the result auditable: you can read *why*, not just
  *what*.

- **Nothing is built before you have reviewed it.** Seven phases: requirement
  clarification, PRD, optional architecture, optional test design, task
  generation, execution, verification. The PRD, the architecture document and
  the test design share one review loop, and every decision point is a
  **CPEA** record (Context, Problem, Evaluation, Action) — the evidence behind
  a choice is on the page with the choice. Each point can be accepted,
  rejected (which rewrites only that point), questioned or deferred, and
  execution does not start until the points are accepted or deferred.

- **Execution runs tasks concurrently, bounded by what is actually safe.**
  Declared dependencies decide what may run together; within a layer, a
  conflict graph over the files each task declares serialises the tasks that
  share a file and runs the rest in parallel. A per-provider cap decides how
  many sub-agents are in flight, and OS-level file locks cover the task that
  turns out to touch a file it did not declare.

- **Verification runs concurrently too, and a failure generates work instead
  of ending the run.** Acceptance criteria become verification points checked
  against the running code — a test command, an HTTP call, a real browser, a
  code review — partitioned by method, with the groups and the points inside
  them running in parallel under one plan-wide ceiling. Failures become repair
  tasks that re-enter execution under the same concurrency rules and the same
  completion check, with no second, weaker path; a task counts as done only
  when the agent's report and its declared test command agree. The loop stops
  on pass, on an exhausted round budget, on the same failure set repeating, or
  on an operator stop.

- **Progress is a state machine in the database, not in the artifacts.** A
  plan's phase is a fact about the schema, and the legal moves between phases
  are transitions rather than assignments. Runtime state lives in one SQLite
  database; the JSON artifacts are the seed and the record, and the task list
  is derived and never rewritten — so a repair round leaves no second copy of
  the task graph behind, and an interrupted run resumes instead of restarting.
  A server refuses to start on a database whose write path is broken, and a
  clean shutdown leaves a restorable copy behind.

- **The boundaries are stated, not implied.** This is a single-user local
  tool: no accounts, no authentication, no per-user separation, and
  sub-agents run with the operator's own privileges — the machine is the
  boundary, not the application. Within that scope, a web page you merely have
  open cannot drive the instance, a hostname resolving to loopback is
  rejected, and files carrying provider credentials are written private and
  redacted once the process that needed them exits. What the repository
  carries is equally deliberate: provider capacity and routing ship as
  templates under `example/` that you copy into a gitignored directory, so no
  deployment's concrete provider names are compiled into anyone else's
  install. See [Security](docs/security.md).

[0.1.2]: https://github.com/YongmaoLuo/Product-Development-Team/compare/v0.1.0...v0.1.2
[0.1.0]: https://github.com/YongmaoLuo/Product-Development-Team/releases/tag/v0.1.0
