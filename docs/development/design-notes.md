# Design notes

Decisions that are load-bearing but easy to mistake for incidental
plumbing. Each of these has been the cause of a real failure, which is why
it is written down.

## Two independent completion signals

A task counts as done only when **the agent's own report and its declared
`test_command` exit code agree**. Either alone is insufficient; the
cross-verify step takes the majority verdict.

The temptation is to trust the report, because it reads well and the agent
is the only thing that knows what it was trying to do. The counter-example
is the whole reason the rule exists: a confident summary over a command that
exits non-zero is not done, and a command that exits zero because it was the
*wrong* command is not done either. Neither signal is sufficient alone
because they fail in different directions.

## Empty diff is a warning, not a failure

An earlier gate hard-failed any task that produced no diff. That is wrong
for a whole class of legitimate work: audit-style tasks whose deliverable is
a **finding** — a line number, an import-shape verification, a performance
baseline — rather than a change.

The failure mode was concrete: those tasks were retried until the plan
stranded. They are now detected (declared `verification_only`, or by keyword)
and verified by a **second-pass audit** that compares the specification's
acceptance criteria against the reported answer, instead of relying on the
runtime proof a code change would have given.

The complementary rule: a non-audit task with an empty diff is a **warning**
that operators can grep for, not a silent pass. Removing the hard failure
did not mean removing the signal.

## Bounded loops everywhere

Every retry loop in this system is capped, and each cap has an early exit
that is more interesting than the cap itself:

- **Verification rounds** stop early when two consecutive rounds fail with
  the *identical* set of verification points — repairing is not working, so
  continuing only burns budget to arrive at the same place.
- **Task retries** decompose the task instead of repeating an identical
  attempt after repeated failure, and a loop detector stops a task that
  keeps failing the same way.
- **Subprocess timeouts** kill the whole process group, not just the direct
  child. `subprocess.run(..., timeout=N)` does not do this when the command
  runs through a shell: the direct child is the shell, and the real work
  survives it.

A loop without an early exit is not "more thorough", it is a budget with no
owner.

## Merges happen between rounds, not inside them

A verification round measures **one tree**. Bringing the base into the plan
branch is therefore a boundary event, never something that happens while a
round is running.

Where that boundary sits is fixed:

- A **fresh** round syncs once, at its start. Everything that reached the
  base before that moment comes in with a single merge.
- A **resumed** round — the one that continues an existing round instance —
  does not sync again. It finishes on the tree it started on.
- When the base has moved by the time a round ends, the closing gate merges
  it and starts the next round. That next round reuses the previous round's
  verdicts whose scope the change cannot have touched (`may_reuse`), and
  re-runs the rest. The scope is the **only** criterion: a conclusion is
  about the slice of the repository it declared *or* named in its evidence,
  and a change outside that slice does not touch it. There is no second
  criterion beside the scope ("a shared surface") — two criteria can answer
  "does this conclusion still hold?" differently.

The alternative reads like diligence and is not. Every restart is triggered
by the base having moved, so syncing on restart merges a fresh tree into a
round that is already half measured: the verdicts already earned are
reused as if they belonged to the new tree, while the verification points
that have not run yet run on it. The round then reports on two trees, and
the merge it performed has to be audited on top of that.

Interrupting the other way costs as much. Stopping the round as soon as the
base moves, merging, and re-verifying from scratch throws away verdicts
that were still true and re-runs verification points that had already
passed.

The three places that carry this: the round-start preflight in
`backend/verification_agent.py` (the sync a resumed round skips), the
closing gate in `backend/verification_loop.py` (the merge between rounds),
and the reuse decision in `backend/verification_round_scope.py`, which the
executor applies when it seeds the carried-over verdicts. See
[Verification](../architecture/verification.md).

*Failure it prevents (2026-12-27):* a resumed round synced the base again
at its start, so a single round measured two trees; the merge it brought in
then had to be audited, one pull request at a time, before the round could
finish.

## A round's budget is derived from its points, in one place

How many rounds a verification gets is derived from how many verification
points the plan has. The formula lives in one leaf module
(`backend/verification_round_budget.py`) that reads the plan's own
`verification_plan.json` and computes without writing anything.

The flat budget it replaced was a guess, and a flat guess is wrong in both
directions — generous to a small plan, starvation for a large one. The task
count explained less of the observed round count than the point count did,
and the code-line count explained almost nothing and is not even knowable
when a plan starts.

"Derived" is not the interesting half; **one control point** is. A formula
that lives in the route, in the automatic entry and in the reset handler is
three formulas that will drift. So every derivation goes through the one leaf
function: the automatic loop derives it when the caller names no budget, the
reset derives it from the work that is *left* — only `PASSED` counts as
resolved — and an explicit budget already on the plan keeps standing, because
an explicit number is the plan's own contract. A budget that cannot be
derived is not a budget of zero.

*Failure it prevents (2027-01-01):* a flat budget cut off plans that had not
converged, while handing the plans that needed the fewest rounds the most
rounds to waste.

## A round the preflight refuses costs nothing

The preflight is the check that says whether the tree under verification is a
tree anybody meant to verify. It used to run inside the worker: the loop had
already written the round number, already started the worker, already
recorded that the round started — before anybody asked the question. A round
the preflight refused had therefore produced a round number, a worker and a
"this round started" fact: noise about a round that measured nothing.

The check now runs at the loop's **decision point** — after the lease, before
the round is initialised, before the worker is dispatched. The lease still
comes first: two rounds doing the preflight at once is the shape of a real
accident. And the check runs **once** per round: the decision point leaves a
marker on the round's scope record, and the executor's entry — in the child
process — reads that marker rather than running the check again, because a
check that ran in both would merge the base twice. The marker is *claimed*
before the check runs, so a round with no instance — or a marker that cannot
be written — falls back to the executor's own entry, which runs it once.

The second half looks like tidiness and is not: **a round that never ran must
not leave a round instance behind.** The instance is the round's identity —
the monotonic number in the scope record, not the round number, which is
reset — and it has to be handed out before the round starts, because the
preflight's marker lives on the instance's own record. A refused round used
to keep a number, and the record left on disk carried a round number and
nothing else. The write side fell back past that placeholder to the round
that really ran; the read side asked for "the instance right below this one"
and got the placeholder — so the reuse judgement answered "there is no
previous round", and a whole set of verdicts was re-run behind a placeholder
that had never measured anything. Both sides now ask the same question.

*Failure it prevents (2026-12-29):* a refused round left a placeholder
instance behind, the reuse judgement read "no previous round" out of it, and
verdicts were re-run behind a round that had measured nothing.

## A conclusion is about a tree, and a moved tree invalidates it

"This round already answered it" was answered by two facts only: the verdict
sits in this round's instance bucket, and its definition fingerprint still
matches. Neither of them says whether the **tree** moved — so a verdict about
an older tree kept posing as this round's answer. A production plan repaired
the file that the failing points were responsible for, and the round still
reused the old red verdicts verbatim: the points never ran again, so the
repair was never verified.

Every conclusion now carries the **HEAD of the tree it was judged on** and the
**files its evidence names**, stamped by the write side and persisted with
the verdict. The scope of a conclusion is its declared `covers_paths` plus
the repository files its evidence names. A conclusion is **invalid** when the
change set between its tree and the tree as it stands now touches that scope;
an invalid conclusion is not "this round already answered it", it is re-run.

Two asymmetries are deliberate. A conclusion that is **still in scope keeps
standing, even a red one** — the repair did not touch the code that point is
about, so running it again buys no new information. And **cannot tell is not
"nothing changed"**: no HEAD, no change set, or a conclusion with no
`head_sha` all mean *invalid*, because re-running is the safe side. The same
predicate decides what runs and what is counted, so the dispatch side and the
judgement side cannot disagree about which set is being worked.

*Failure it prevents (2026-12-30):* a plan repaired the file that the failing
points were responsible for, and the round reused the old red verdicts, so the
repair was never verified.

## The verdict history is a table of rows, not a JSON column

`plan_verification.verdicts` was one JSON array per plan, only ever appended
to. Every append read the whole column, decoded it, appended one dict and
re-encoded the whole thing inside SQLite's write lock — and every read paid
that decode again. The column grew with every verdict the plan ever
recorded, so the cost of one verdict grew with the number already stored.

**The ledger (`plan_verdict_ledger`) holds the same facts one row per
verdict.** The verdict dict is kept whole in `verdict_json`, and the fields a
reader filters on are lifted out for the index. Schema v8 moves every legacy
column into the ledger once — the list shape and the older map shape alike —
and the move is idempotent.

What it buys is not elegance. An append becomes one INSERT instead of a
re-encode of the whole history, and "every point's latest verdict" becomes an
index scan instead of a decode of everything; the response shape did not
change. The general form is worth naming: **an append-only collection stored
as one document is a write lock wearing a disguise.** It looks like a single
value, so every writer holds the lock for the length of the whole thing.

*Failure it prevents (2026-12-31):* every verdict append re-encoded the whole
history under the write lock, so the cost of recording one verdict grew with
the number of verdicts already recorded.

## `running` is a claim, not evidence

Status fields are written by a thread that may itself have died. A field
saying `running` means "the last writer said so", which is exactly the state
you are in when something has gone wrong.

The system therefore cross-checks the claim against the filesystem: the
modification time of the newest verification log, of the execution results
file, and of the round report. A process that has produced no output for far
longer than any single step should take is reported as stuck rather than
left looking healthy. The same reasoning applies to `/health` (is the
process serving HTTP?) versus `/health/data` (can it actually read its
database?) — a server can be perfectly healthy by the first and dead by the
second.

## Ask the world, not the record, about whether a round is alive

Four places read a stored value and treated it as a fact about the world.

The **watchdog** measured "how long has this round been silent?" against the
newest file in the plan directory — and a plan directory is shared by every
round the plan ever ran. A round that had only just started was written off
as stale, and the death sequence killed the points it had dispatched: all of
it was read from the *previous* round's log. Only files written at or after
the round's own start count as this round's output.

The **auto-verification entry** asked the record instead of the world: a round
row whose status still said `running` was taken to mean that a round was
running. That string is a copy of an earlier moment — nothing rewrites it
when the thread ends. Two readers of one row then disagreed: the entry said
"a round is running, do not touch it" and skipped the round, while the
watchdog, reading the thread, said "the thread is dead" and wrote the plan
failed.

The **death sweep** asked "is this process ours?" by asking whether one of
the candidate's ancestors was the process that owns the plan — the backend.
One backend runs many plans at once, and every one of their executors is a
direct child of it, so "an ancestor is the owner" was true of every other
plan's processes as well. The owner is not the plan: a candidate is ours only
when its ancestry passes through one of the plan's own processes. And a round
that was **written off** used to start anyway, with the very token that had
been invalidated.

The general form: **a stored value is a copy of an earlier moment, and the
question "is this still happening?" is answered by the world, not by the
copy.** Where the world is not available, the copy has to be anchored to an
identity — the round's own start, the round's own token, the plan's own
processes — and "cannot tell" has to fail closed.

*Failure it prevents (2026-12-30):* the watchdog measured this round's
silence against an earlier round's log, wrote off a round that had just
started, and killed the verification points it had dispatched.

## The status/reason contract

Several stop conditions are recognised by a **status value**, not by a
reason string. That is deliberate: reason strings are prose, they get
renamed, and a guard comparing them breaks silently on the day someone
improves the wording. This has happened — the convergence check stopped
matching after a rename and stayed broken for as long as that version
shipped, with every round burning the full budget.

When a condition needs to be machine-recognised, give it a value that is
part of a contract and pinned by a test.

## "Already done" is keyed by the identity of the thing

A plan's merge audit asked the auditor about **every** merge on the branch, on
**every** new head, and the preflight did not finish. Several of the
non-baseline merges had already been found right on an earlier head, and the
new head changed their flagged set — the classification reads the current
HEAD's tree — so their digest stopped matching and the model was asked about
them again.

A merge commit is immutable, and the question this audit asks — *did this
merge keep both sides' intent?* — does not change when something else is
merged on top of it. A `review_passed` entry is therefore skipped: not
re-classified, not re-asked. What happened to the tree afterwards belongs to
the **verification points**, which run on the tree as it is. A merge that
**failed** is still audited again against the current head, so a repair commit
that changed the flagged files can come back green.

That is one instance of a rule the executor prompt now states in full,
because three defects of the same family reached the framework shortly before
it: an audit that recorded "reviewed at HEAD=<sha>" re-audited every
historical merge whenever HEAD moved; a verdict persisted without its instance
field re-ran everything after a restart; and a gate that could not tell passed
instead of blocking. Each one is a line that reads correctly — the defect
lives in what the code does over time, not in what any single line says.

The rules are: the "already done" mark is keyed by the **immutable identity**
of the thing checked — a commit SHA, a record id, a content hash — never by
ambient state that moves for unrelated reasons; the same input is not paid
for twice; every event, round and plan gets an **explicit call cap**; a new
field on a persisted record is copied by **every** write path; and a check
that cannot tell **fails closed**.

*Failure it prevents (2026-12-28):* a merge audit recorded "reviewed at
HEAD=<sha>" and re-audited every historical merge on every new head, because
the mark was keyed by a value that moves for unrelated reasons.

## Runtime state is one directory

The state database, its WAL siblings, the boot counter and the shutdown
backups live together under one gitignored directory. They are one unit, and
the reason is not tidiness: the boot counter and the backup directory derive
their location from the database's parent, so a partial move produces
processes reading one file and writing another.

The general form of that bug is **a path re-derived from `__file__` in
several places**. The state-database path was re-derived in nine, two of
which had already drifted — each correctly, on the day it was written. It is
now declared once and enforced by a static gate. See
[Configuration](../operations/configuration.md).

## A task attempt works in its own copy of the tree

Several tasks of one micro-layer used to run in the same worktree at the same
time: one task's uncommitted edits were visible to another, a rollback patch
reverted files a sibling task had already written, and the pre-flight
`test_command` could pass on a dirty tree and skip a task that was never done.

Each attempt now gets a private copy of the project tree. The agent's working
directory, the undeclared-write check, the attempt baseline, the pre-flight
and the attempt rollback all run inside that copy. On success the change is
committed from the copy back into the project tree — serially — with the
checkpoint commit and the `commit_sha` writeback kept; on failure or timeout
the copy is removed and the project tree is untouched. Where the copy cannot
be made the attempt runs in the project tree exactly as it did before, with a
warning: a missing optimisation does not fail a run.

The copy is made by **cloning** the files rather than writing them out again,
where the filesystem supports it. That is an optimisation, and it brings its
own obligations: the copy is made from a **clean** source, because a worktree
carrying somebody's uncommitted work is not the tree the review approved — so
the tracked changes are put aside and put back afterwards, and a stash that
cannot be put back is a **failure**, not a success.

One deliverable cannot live in a copy. A **base-merge repair task**'s
deliverable is not a set of edited files: it is a **merge commit** — a commit
with two parents, the second one the base — and the round's probe asks
whether the base is an ancestor of HEAD. The copy's change set came back as a
patch, and a patch applied to the project tree produces an ordinary one-parent
commit, so the ancestry the probe asks about was gone. A base-merge task
therefore runs in the project directory, where its own merge produces a real
merge commit, and the skip is said out loud. The general form: **isolation by
copy is only safe while the deliverable is a set of edits.**

*Failure it prevents (2026-12-31):* a base merge landed as an ordinary
one-parent commit, so the round's ancestry probe never went green and the
plan was reported as failed.

## A gate that reads a file it does not own

The macOS-keychain merge gate decides whether the CI lane runs the
whole-delivery E2E in its strict position by reading two module-level
constants out of that E2E file — the switch's name and the values it accepts
as "on" — instead of keeping its own copy of either spelling. That is the
right call: the E2E file is the definition of what the switch means, and a
gate with a private copy would report the lane strict while the file read
something else entirely.

The cost is that the gate has an input it does not control, and the shape of
that input is worth writing down. The file it parses is reached from the
gate's **own location** — `Path(__file__).resolve().parents[3]` plus a fixed
suffix — not from the working directory and not from an absolute path. So
it is the E2E file in the same tree as the collected gate module. In CI that
means the checkout of the job running the gates, while the lane that actually
collects the E2E checks out the same commit in a different runner: same path,
same commit, two workspaces. A green gate is therefore evidence about the
file *at that commit*, not a byte-for-byte comparison of the two jobs'
checkouts.

What each way of failing looks like, since the distinction is the whole
point of asking:

- **The constant is renamed or removed.** A clean `AssertionError` naming the
  file and the constant. The gate is doing its job.
- **The constant is present but not statically readable** — spelled as an
  expression rather than a literal or a set wrapper. Also a clean
  `AssertionError`, raised by the value reader rather than the finder.
- **The file cannot be parsed at all.** The standard library's `SyntaxError`
  escapes. The report names the E2E file and the offending line, but the top
  frame is the parser inside the standard library, and nothing in it says
  *which* gate was reading the file or *which constant* it was after. A
  reader who has not touched the E2E file sees a syntax error in a file they
  believe nothing parses. The gate passes the path to `ast.parse` as its
  filename, so the name is right — but rendering that exception reduces it to
  a base name and a line number, which is the whole of what a reader gets.
- **The file is gone.** A `FileNotFoundError` from reading it, not the
  existence assertion the gates have for it: three tests read that file and
  only one checks it is there first.

The general form is the one above, stated once: **a reader with an input it
did not write needs its failure messages to name the reader, not just the
input.** The two clean cases do; the two that escape do not, and both escapes
read at first like a defect in the gate's own logic rather than like a
corrupt input to it.

## A contract can be pinned by the file that would break it

The gates above verify the switch's *name* by cross-reference — a rename on
one side only turns them red — and they verify the workflow's value by asking
whether it is **in** the set the E2E file declares. They do not pin the
accepted set itself. A one-sided change to either file is caught; a
coordinated change to both, whether a wholesale rename or a set widened to
admit a loose spelling, stays green.

The accepted values are pinned cell by cell elsewhere: the E2E file's own
truth table asserts what each spelling must decide. So the guarantee exists,
and it sits in the same file that a clobber takes out. The gate's guarantee
and the value's guarantee share a single point of failure by construction —
which is the price of the design, not a defect in it, and worth naming
before someone reads the cross-reference as more than it is.

## The map may not cite a module the product does not run

The framework map's round node described a verification round as a shape the
backend had stopped using, and pointed at a module that is still on disk,
still has the right line on it, and that nothing imports any more. The
pointer was *valid*, so every check the generator made passed; the map was
describing a program that does not exist.

**A citation is now checked twice over.** The first check still proves that
the file, the line and the anchor agree — that is the drift check. The second
step reads the import graph with `ast` — it parses the sources, it never
imports them — and asks whether the module a citation names is reachable from
a production entry point. An unreachable module without an explicit mark is a
failure that names the reference and the module. An entry that is *meant* to
describe something the program no longer does says so explicitly, with a
status and a note saying why; the mark is greppable and statically checked.

The general form is one this file has met before: **a reference that resolves
is not a reference that is true.** The check that proves the pointer still
lands is a different check from the one that proves the pointer still means
something.

*Failure it prevents (2026-12-29):* the framework map described a
verification round by a module nothing imports any more, and every check the
generator made passed.

## The card is one card, and it draws one state

Four separate times the card said something the truth did not support.

A **collapsed section** carried no arrow, so the card looked like a line of
text and a fold nobody discovers is not a fold. Every panel's header now
carries a fold icon, and the card itself now folds: the body holds exactly
one element — a collapsible panel whose header is the status line — so the
status line is on the card once, and it is the one thing a folded card shows
without a click.

The two **windows disagreed about what a plan was doing**. The verification
window carried the execution side; the execution window carried nothing about
the last round. The execution window now carries the last verification round's
verdict under a folded panel, and the historical block never says a round is
running.

The **colour** came from the wrong column. The scheduler page groups a plan
by its status, and the round's own status is the authority — but what the
page used was a column's age, and that column is written when a verdict lands
and when the progress state changes, and nothing refreshes it while the round
works. A round that took a while to answer one point therefore left an old
row behind while it was very much alive, and the card turned red in the middle
of the work.

A **failed round is not a stopped loop.** The verification loop does not stop
when a round fails: it generates the repair tasks and hands the plan on to
the execution phase. But a stopped loop and a failed round are both terminal
statuses, so the status alone cannot tell them apart; a new fact says the
loop was **stopped**, and the phases the loop repairs in by itself are let
through when it was not stopped. The Feishu card reads the same thing the
same way, so card and page no longer disagree about a plan's colour. The
general form: **one card, one state, one colour.**

*Failure it prevents (2027-01-01):* a plan the verification loop was still
repairing was drawn as a plan that needed a decision, and the Feishu card
flashed red once per round while the same plan was blue on the page.

## Relocation is a literal substitution, so the declaration must carry the port

Relocating a service works by **substituting the port literal inside the
command**. A declaration whose command does not spell its port is unchanged
by it, so there is nothing to substitute and the relocation is a no-op.

The first half of the fix asks the question before anything is spawned: when
the command does not move, nothing is started, the runtime says unusable, and
the detail names the cause and the fix. The second half asks it at generation
time: a service that hides its port becomes a generation-time violation, so
the planner is asked again and is handed the service name, the missing port
and a copyable fix. It is the generation path only — a plan already on disk is
not rejected by it.

The other half of the same change is about **who owns the port**. A server
framework may rename the process it runs, so neither the whole declaration nor
the program tokens matched it, and the holder of the declared port was counted
as "in use" by a stranger. The round then relocated around a process it had
started itself. The ledger already knows: it recorded the pid and the process
group of the process this round started, and a member of that group is a
descendant of ours whatever it calls itself. Nothing that cannot be positively
identified is signalled or adopted.

The general form: **a substitution is only a relocation if the thing being
substituted is actually in the text**, and an identity that has to be guessed
is not an identity.

*Failure it prevents (2026-12-30):* a service that hid its port in its own
configuration was relocated again and again with the same command, and each
attempt died on the port it had just been told to leave.

## A failure says what the attempt hit; a transport failure buys no repair task

The failure history recorded **that** a point failed and **whose** failure it
was, but never **what the attempt ran into**: the error's own text and the
kind of error were dropped at the attempt boundary, so a request that never
reached the service looked exactly like a broken deliverable — and bought a
repair task against a product nobody had asked for.

Each failure record now carries three attempt-level fields: a controlled
vocabulary class (`transport`, `timeout`, `api_error`, `empty_response`), the
error's own text — redacted before it lands, and capped — and where the facts
were observed. A class outside the vocabulary reads as **missing**: nobody
observed which kind of failure this was, and an invented one would be a claim
without evidence.

**The rule reads the class and nothing else.** The excerpt is upstream prose;
a rule that matched on prose would re-decide itself every time the upstream
reworded its error message. A failure whose class is `transport` reads as
`infra` — the request never arrived, so the attempt established nothing about
the deliverable. A timeout is **not** a transport failure: the service may be
up and merely slow, and that can be a real defect.

Two things are deliberately not done. **Old history is not rewritten**: a
record written before the fields existed reads exactly as it did. And **the
facts are the executor's observations, and only the executor's** — anything
that arrives under those keys is dropped, because a forged class turns a real
defect into an environment problem, and an environment problem buys no repair
task: the product stays broken.

*Failure it prevents (2026-12-29):* a request that never reached the service
was recorded as a broken deliverable, and the repair path bought a task
against a product nobody had asked for.

## The generation door asks the operational questions

Every gate at generation time asked a **structural** question: is the shape
right, is the workspace declared, is the task runnable. Nobody asked the
operational ones, so they surfaced at the executor, one retry at a time.

A task's `test_command` is a statement about what the task **writes**: a
command that runs a render or build step rewrites the files it produces, and
a command that names a path the checkout does not have yet is asking for that
path to exist. The executor checks every write against `files_to_modify`, so
a task whose command produced files the declaration never mentioned was going
to be judged an undeclared write and rolled back — and the finding came after
all the work. The prompt now says what the declaration has to carry, and **a
new gate checks it**: every path a task's commands name that is absent from
the checkout has to be covered by that task's `files_to_modify`, by the same
coverage rule the executor applies. A path already on disk is an **input** and
is never reported.

The second question is whether the command can **run** at all. A task's
completion verdict is the cross-verification of the sub-agent's claim and the
exit code of its `test_command`, so that second signal only means something
when the command can run. The probe answers it before the executor does: each
command runs once, in the executor's own environment, in the task's own
project directory. The verdict is about the **environment**, not the work — at
generation time the feature does not exist yet, so a plain non-zero exit, a
timeout and an artefact the plan has not written yet are all normal. And a
signature is a runtime error **line**, not a phrase in the output: the failing
test of an unimplemented feature quotes the environment's own words, and a
probe that read those words as an environment defect would refuse the very
plans it exists to let through.

*Failure it prevents (2026-12-30):* a task's command re-ran a pipeline that
rewrote rendered artefacts into a directory the declaration never mentioned,
and the finding came only after the work was done.

## The prompts carry rules the model is not left to infer

A prompt is a contract, and a rule that lives only in the author's head is
not a contract.

The generators are now told to **sweep the class before drafting**: one
problem is one class of problems, so the plan has to say what the whole class
is and what the sweep covers, not just what one instance looks like. Every
generator that drafts something — the PRD, the architecture, the test design,
the tasks, the repair tasks — carries the same rule, because a rule that one
generator has and its neighbours do not is a rule that comes back with the
next change.

The sweep has to respect the scope it runs in, and that is where the rule
gets its teeth. A task's declaration has to carry **every** occurrence of
the class that falls inside the task's own scope, and the occurrence
listings have to name each one. An occurrence that falls **outside** the
scope goes into the description with the reason it is out of scope — and it
is not silently dropped. A sweep that ignored the scope would propose
rewriting files the task must not touch; a sweep that dropped the
out-of-scope occurrences would reintroduce exactly "one place was fixed, the
rest of the class was left alone". The refiner carries the same rule: when
a decision point is rewritten, the occurrence list it already holds is
preserved and updated, because dropping it on a rewrite brings the defect
back.

The verification-plan prompts now carry rules about how a criterion is
written, each of which came from a criterion that produced a false defect:
write only the currently effective ruling, and cite it; criteria must not
contradict each other; gating and informational items are written separately;
no drifting anchors, because a line number moves as soon as the file changes;
and "consistent with X" must name the authoritative source X and the expected
value.

The general form: **a writing rule that is not in the prompt is a rule the
model re-derives, differently each time.** The failures it produces do not
look like failures — they look like a wrong criterion, which is
indistinguishable from a genuinely wrong implementation.

*Failure it prevents (2027-01-01):* a fix that covered only the reported
instance left the rest of the class in the product, and criteria that
repeated a metric in its pre-ruling wording, contradicted a sibling point or
anchored on a line number that had already moved each read as a defect in the
product.

## The 429 breaker counts the status the CLI actually emits

The coding tool's 429 stream breaker counted **`api_error`** events and
tripped on a streak of them. The CLI does not emit `api_error` for an
upstream 429: it emits a retry event with a 429 status. The breaker therefore
counted a status the CLI never sends, and the stream pause it exists to
insert never happened.

So the breaker counts a retry event carrying a 429 as well as an error event,
and the other statuses of a retry neither count nor clear the streak — a
retry for something other than a rate limit is not evidence that the provider
is rate-limiting us, and it is not evidence that it has stopped either. The
breaker is also **armed in every scene by default**, with the environment
variable still able to narrow it to named scenes.

The general form is the same one the project keeps meeting: **a guard counts
the events it was told to count, and the producer emits a different one.** A
breaker that has never fired looks exactly like a breaker that is working.

*Failure it prevents (2027-01-01):* the 429 breaker counted an event kind the
CLI never emits for a rate limit, so the stream pause it exists to insert
never happened.

## The diagnostic hooks run in one process

The diagnostic hooks that log every tool invocation were shell scripts. Each
invocation forked several interpreters plus utility binaries — the shell
itself, a Python process to parse the payload, another to format a row — and
that fan-out dominated the hook's wall-clock cost in the subagent sandbox,
where the hook runs on every tool call.

They are now Python scripts that run as **one process and start no child
processes**: the payload is parsed in-process, the timestamp is formatted
in-process, the row is written in-process. The output is the same; the cost
is not.

The post-tool hook had a second defect, and it is the reason the heartbeat
was worth keeping. It rejected a payload whose required fields were missing
and **exited before writing its activity-log line** — so the heartbeat that
says "this subagent is still alive" was never written from that side at all,
while the hook still paid for its whole path on every call. A component that
pays for its whole path and then produces nothing is worse than a slow one:
the watchdog that reads that log had no signal to read. The heartbeat is now
appended even when the rest of the hook rejects the payload.

The general form: **a hook runs on every event, so its constant factor is the
system's constant factor.** An event-path component that forks is not a small
detail; it is a multiplier applied to everything the system does. And a
component that runs on every event has to leave a trace on every event, even
on the ones it rejects.

*Failure it prevents (2026-12-31):* the per-call fan-out of the diagnostic
hooks dominated the hook's wall-clock cost on the subagent's event path, and
the post-tool hook left no heartbeat behind at all, so the liveness signal
the watchdog reads was never written.

## A startup crash is routed by the frames it fell through

An executor process died two seconds into its run, on a transient timeout
while asking for the provider chain, and the plan sat in a human-decision
state for days, because the terminal-state audit blamed a task that had
finished long before. The crash was a **framework** fault, but nothing in the
pipeline could say so, and nothing could route it to the lane that owns
framework faults.

The attribution is now made from the **traceback's frames**. A frame whose
file lives under the framework checkout is framework code; a frame under the
plan's own project directory is plan code; anything else belongs to neither
and is ignored. The frames are walked innermost first — the last frame in a
traceback is where the exception was raised — and the first frame that
belongs to somebody decides. A crash with no active task is a **startup**
crash, and the code that starts up is what has to answer for it.

The module keeps the two halves apart, because the first half has to be right
even when the second half is unavailable: **analysing a crash is pure** — it
reads a crash report and says where the crash came from, and changes nothing
— while **routing a crash** runs that analysis, writes it down, and hands a
startup crash in framework code to the framework-fix lane. A verdict that
cannot be recomputed is not a verdict; and when the traceback says nothing
about either side, the verdict is `unknown` — a real answer, not a failure.

The other half of the change stops the crash happening: the provider-chain
read asks its **unreachable** path more than once, because that is the failure
that is transient. Only that path is retried. A status line, a bad body and a
list with no usable name are **answers**, and an answer does not become a
different answer by being asked for again.

*Failure it prevents (2026-12-27):* an executor died at startup on a
transient provider-chain timeout, and because no one could say the crash was
the framework's, the plan waited for a human for days.

## Comments explain; they do not narrate

A comment may say what the code does and why. It may not quote a person,
name a sibling checkout, or narrate what happened on one machine — the last
of those reads like evidence while being the one kind of statement a reader
cannot check.

The tests carry the failure history instead, and that is the right place for
it: a gate's docstring is read by exactly the person about to change the
behaviour it protects.
