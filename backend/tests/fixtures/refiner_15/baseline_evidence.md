# Baseline evidence: the pre-fix rejection of the `refiner_15` fixture

## What this report is

The `refiner_15` fixture is the contract artifact of the dependency-graph
convergence change: 49 candidate tasks in which the parent id `15` was split
into `15-1`..`15-4` while eleven downstream tasks kept naming the removed
parent.  The fix makes a dependency edge that names a split parent resolve
to that parent's children.

Before the fix, the same input was refused.  This report is the recorded
proof of that refusal: the fixture replayed against the pre-fix commit in a
detached worktree, with the pre-fix code's own verdict quoted in full.  It
is the negative control the acceptance report cites -- the fixture is only
worth something if the code it is replayed against refuses it for the reason
the accident recorded.

The report is produced by `tests/fixtures/refiner_15/baseline_runner.py` and is re-derived by `tests/e2e/test_refiner_baseline_evidence.py`,
which requires the runner's output to match this file byte for byte.

## How to reproduce

Every path below is relative to `backend/`.

```bash
git worktree add --detach "$BASELINE_ROOT" d5ab1972bc665b5f1e5068e9e8bb62c217b58328
cd backend && .venv/bin/python tests/fixtures/refiner_15/baseline_runner.py \
  --fixture tests/fixtures/refiner_15/refiner_15.json \
  --baseline-root "$BASELINE_ROOT" \
  --out "$OUT"
git worktree remove --force "$BASELINE_ROOT"
```

`$BASELINE_ROOT` is a fresh directory for the detached worktree and `$OUT` is
where the report is written -- `tests/fixtures/refiner_15/baseline_evidence.md` for the committed copy.

## The replay

- fixture: `tests/fixtures/refiner_15/refiner_15.json`
- fixture sha256: `9f2d6466b81643c55f03311c5c8917db12caff46b26be63ad2636676aa7c15f8`
- base_commit: `d5ab1972bc665b5f1e5068e9e8bb62c217b58328`
- baseline checkout HEAD: `d5ab1972bc665b5f1e5068e9e8bb62c217b58328`
- baseline matches the captured commit: yes
- baseline module under test: `backend/task_manager.py`
- tasks replayed: 49
- exception: `DanglingTaskDependency` (raised in `framework.task_graph`)
- exception message: `Task 18 depends on missing task 15; also: 18 -> 15, 21 -> 15, 22 -> 15, 23 -> 15, 24 -> 15 (+6 more)`
- pairs: 18 -> 15, 21 -> 15, 22 -> 15, 23 -> 15, 24 -> 15, 25 -> 15, 27 -> 15, 28 -> 15, 29 -> 15, 30 -> 15, 39 -> 15 (11 pairs)
- runner exit code: 0

## The dangling edges

1. `18 -> 15`
2. `21 -> 15`
3. `22 -> 15`
4. `23 -> 15`
5. `24 -> 15`
6. `25 -> 15`
7. `27 -> 15`
8. `28 -> 15`
9. `29 -> 15`
10. `30 -> 15`
11. `39 -> 15`

## What the runner checks

The runner exits `0` only when the pre-fix code raised `DanglingTaskDependency`
with exactly 11 pairs and `18 -> 15` among them.  Any other
outcome -- a different exception, a different number of edges, no exception at
all -- exits `1`.
