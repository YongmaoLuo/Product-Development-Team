---
name: frontend-feature-map
description: |
  Use when a decision about a visible surface (the sidebar, the scheduler
  cards, the plan detail card, the progress strip) has to be written down
  and kept true, AND the map of those decisions does not exist or has
  fallen behind. Triggers on "register this decision", "feature map",
  "which test enforces this", "add a renderer", or when a surface is
  renamed, split or added. Skips for one-off UI tweaks that carry no
  decision, or when the behaviour is already pinned by a contract test
  and nobody needs the registry.
license: Apache-2.0
compatibility: opencode
metadata:
  author: "Autonomous Coding System"
  version: "1.0.0"
  category: "development"
  workflow: "multi-turn"
  global: false
---

# Frontend Feature Map Skill

## Overview

This skill keeps `docs/feature-map.yaml` — the registry of the decisions
behind the visible surfaces — honest. It explains how to write a decision
down, and what the meta-test demands of one.

The registry exists because four surfaces answer one question — *is this
plan still in play?* — and they used to answer it in four places. Each
answer was defensible on its own; together they were wrong in ways a
reader could not see. A decision that lives only in a commit message, or
only in the head of the person who made it, cannot be checked by anybody
else.

## When to Use

- A new renderer is added to `frontend/app.js`, or an existing one is
  renamed, split or deleted
- A visible behaviour is decided (what is listed, what is drawn, what a
  card says) and the decision has to outlive the commit
- A decision is registered and its enforcement moved, skipped or dropped
- Somebody asks which test enforces a given behaviour

## When to Skip

- A styling change, a copy change, anything that carries no decision
- A behaviour that is already pinned by a contract test and needs no
  registry entry
- Work on a surface the registry does not cover and will not cover

## The registry

`docs/feature-map.yaml` holds two kinds of entry.

A **feature** is a surface: an `id`, the `surface` (the name of the
function in `frontend/app.js` that draws it), and its `decisions`.

A **decision** is one rule about that surface. It carries seven fields,
and the meta-test rejects a decision that is missing any of them:

| Field | What it is |
|-------|------------|
| `id` | The decision's own name, stable across edits |
| `statement` | What the surface does, in one sentence |
| `rationale` | Why it does it that way — the reason a reviewer appeals to |
| `surface` | The function in `frontend/app.js` this decision is about |
| `enforced_by` | The test files that check it |
| `golden` | The golden snapshots that pin its structure |
| `critical` | Whether the product can afford to get it wrong |

`critical: true` obliges the decision to name at least one enforcement.
A critical decision with an empty `enforced_by` is a decision nobody
checks, and it is the failure the meta-test was written for.

## What the meta-test checks

`backend/tests/static_gates/test_feature_map_integrity.py` reads the
registry and asks five questions:

1. **Every critical decision names an enforcement.** A critical decision
   with an empty `enforced_by` is refused.
2. **Every path named here is real and live.** The file has to exist,
   it has to be in this repository, and it must not be skipped — a
   `.py` that mentions `mark.skip`, `skipif` or `pytest.skip`, or an
   `.mjs` that mentions `.skip(`, is a test that agrees with everything.
3. **Every enforcement is run by a CI lane.** The workflow is read as
   text: the test file, or a directory that contains it, has to be
   named in `.github/workflows/ci.yml`. The DOM contracts are covered by
   the `frontend-dom-tests` lane, which has to name `frontend-dom/tests/dom`
   *and* run `npm test`.
4. **Every surface named here exists.** The symbol has to be a function
   in `frontend/app.js` — the map describes the program, and a renamed
   renderer leaves the map describing yesterday's.
5. **Every surface the frontend is required to have is covered.** A
   renderer nobody registered has no decision behind it, and therefore
   nothing that says what it may disagree with the others about.

## How to register a decision

1. **Name the surface.** Take the function name out of
   `frontend/app.js` — the map's `surface` is that name, verbatim.
2. **Write the statement and the rationale.** The statement says what
   the surface does; the rationale says why. The rationale is the part
   that answers "why is it done that way?" a year later — write it for
   that reader, not for the diff.
3. **Find the enforcement.** Name the test file that would fail if the
   behaviour changed. It has to be a file that runs in CI; a test that
   only runs on one machine is not an enforcement.
4. **Register the golden, if there is one.** A golden pins a structure;
   it is not an enforcement on its own, and the two are registered
   separately.
5. **Decide whether it is critical.** Critical means the product cannot
   afford to get it wrong — the answer to the question, not the size of
   the change.
6. **Run the meta-test.**

```bash
python3.11 -m pytest backend/tests/static_gates/test_feature_map_integrity.py -v
```

## When a decision changes

A change to the behaviour of a registered surface is a change to the
decision behind it. Two things follow:

- the **map** is updated: the statement, the rationale, or the
  enforcement that no longer holds;
- the **golden** snapshots under `backend/tests/golden/` are protected
  paths — a change to one of them has to carry a `decision-change:
  <id>` marker naming the decision it answers, or CI is red. The
  marker gate is `scripts/check_decision_change_marker.py`.

## Integration with System

1. Read the decision out of the code and the tests — the map records
   what is already true, it does not invent a new truth
2. Edit `docs/feature-map.yaml`
3. Run the meta-test
4. If the surface itself changed, add the `decision-change: <id>`
   marker to the commit

## Anti-patterns

- **A decision with no enforcement.** It reads like coverage and checks
  nothing.
- **A skipped enforcement.** The meta-test refuses it — a skipped test
  agrees with everything.
- **A test that no CI lane runs.** It is a claim, not a check.
- **A surface that is not in `frontend/app.js`.** The map then describes
  a program that no longer exists.
- **A rationale that repeats the statement.** The statement says what;
  the rationale says why.
