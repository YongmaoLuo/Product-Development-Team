# Framework map

The interactive map of the plan lifecycle: thirteen stages laid out as a
**Z-shaped journey** from **Start** to **Terminal** — the preparation run
(interview → PRD → architecture → test design → task list → verification
task list) reads left to right on the first row and right to left on the
second, and the iteration loop sits below them as a ring.

<a href="../framework-map/index.html" target="_blank" rel="noopener">Open the standalone map in a new tab →</a>

<div style="margin: -0.5rem -0.75rem -1rem; padding: 0;">
<iframe src="../framework-map/index.html" title="Framework map" loading="lazy" style="display: block; width: 100%; height: 78vh; min-height: 520px; border: 1px solid rgba(148,163,184,0.25); border-radius: 10px; background: #05070f;"></iframe>
</div>

## One view

The map has **one view**.  It draws the automatic flow of the thirteen
stages as solid lines; the moves an operator makes by hand — stopping,
archiving, re-running, re-queueing, sending a document back to review —
are drawn as dashed lines and **stay hidden until you ask for them**.  Press
the **「手动操作」** (Manual moves) switch in the top bar to bring the 13
dashed lines back (22 solid lines ↔ 35 lines in total).

Click a stage to open its detail card **next to it**: the phases it runs
through, the facts the code states about it, the workflows that belong to
it and the concurrency rows it owns.  Click the same stage again to fold
the card away, click another stage to move the card over, and click the
background to dismiss it.  The card's **「展开阶段：相位与结构节点」** (Open
stage) button drills into that stage itself, where its phases and its
parallel structural nodes live.  There is exactly **one** way back:
a prominent **「← 返回上一级」** (Back one level) button next to the
breadcrumb.  It returns to the level you came from -- the whole map
today, another stage once the map grows a third level -- and the same
button keeps working there, because every level pushes its own view onto
a navigation stack when it is entered.  The breadcrumb itself
(**「全局 / 阶段名」**, Global / stage name) is only context: it says
where you are and it is not clickable.  The legend's **「全局概况」**
(Global overview) button lists the nine
workflows and the parallel-agent ledger, whose numbers are read from the
code's own facts.  Hover a stage to bring back every transition into and
out of it (click it to keep that focus), and press <kbd>/</kbd> to search.

A workflow is listed by its name and by the **place it lands in**: the
stage, the phase or the structural node is shown by its label (the fast
lane and the scheduler's queue both read 「排队中」), and the raw id stays in
the tooltip for the reader who wants to look it up.

Two things are deliberately **not** on the map.  The historical phase
alias **「ready」** is not drawn: the read path normalises it to
**「queued」** (`backend/phase_vocabulary.py`), so only old rows on disk
still carry the old spelling.  And the concurrency ledger has no
**「修复」** (repair) row of its own, because the repair tasks run in the
execution agent pool -- 修复 is not a stage of the journey.

## Drawing rules

These are the rules the map obeys when it lays the edges out.  They are
implemented in the router of `docs/framework-map/app.js` and checked by the
static gate `backend/tests/static_gates/test_framework_map_is_fresh.py`.

1. **A line is never hidden by a node, and its arrow enters or leaves at a
   visible point of the node's border.**  Every edge is anchored on the
   border of the card it starts from and the border of the card it ends at,
   and the curve between them is routed around every other card.  The arrow
   head lands exactly on that border point, never half-buried under a card.
2. **Lines do not tangle.**  Edges that share a source or a target travel
   in separate lanes (each lane has its own anchor point on the border), so
   two lines into the same stage never run on top of each other and never
   cross each other on the way there.
3. **Solid = automatic flow, dashed = manual operation.**  A solid line is
   a transition the machine makes on its own (the steps of the journey, the
   jumps ahead, the ring of the iteration loop).  A dashed line is a
   transition an operator makes by hand (stopping, archiving, re-running,
   re-queueing, sending a document back to review).  There is no third
   line style.
4. **The macro map draws the flow of the stages only.**  Transitions that
   are not executable in the plan lifecycle — PRD, architecture, test design
   and task list straight to execution — are not drawn at all.
5. **The default view is routed to stay clean.**  A line never runs
   through a card, and a crossing costs more than any detour: an edge that
   jumps over a stage takes the outer lane around the stage instead of
   cutting through the middle of the map.  Every arrow head is visible —
   it lands on a point of the target card's border, and the landing points
   of different edges are spread along that border, so two arrows never
   pile up on the same spot.  Measured on today's layout: 22 lines, none
   of them running through a card, and two pairs still meeting where the
   cards leave no lane around them — `prd → test` with `arch → tasks`, and
   `execution → terminal` with `verification → blocked`.  The 13 dashed
   lines are laid down last, after the solid ones, so they are the busiest
   part of the picture: on today's layout they meet the solid lines and
   each other twelve times.
6. **A default is not a fixed value.**  Every number the map shows is
   either a value the code has deliberately frozen, or a value with a way
   to change it -- and a value with a way to change it says so: the
   number is marked **「默认」** (default) and the map names where the
   override comes from (the configuration file, the environment variable,
   the runtime setting).  The scheduler's global capacity, the
   framework-fix lane's three ceilings and the verification round budget
   are all defaults; only a value the code has written down as final is
   shown as a fixed one.

The data behind it is generated from the repository's own source of truth —
`backend/plan_state.py` and friends — by
`scripts/generate_framework_map.py`.  `docs/framework-map/graph.json` is
regenerated by `python3 scripts/generate_framework_map.py` and a CI gate
fails the build when it drifts from the source files.

A citation on the map is checked twice over.  The first check is drift:
the file the map points at has to exist, the line has to be in range and
the anchor has to sit on that very line.  The second check is deadness:
the generator reads the `backend/` import graph with `ast` — it parses
the sources, it never imports them — and asks whether the module a
citation names can still be reached from a production entry point.  A map
that cites a module nothing runs any more describes a program that does
not exist, so the generator refuses to build one.  An entry that is
*meant* to describe something the program no longer does says so
explicitly (`"status": "historical"` plus a note saying why) and is let
through; nothing is excused silently.
