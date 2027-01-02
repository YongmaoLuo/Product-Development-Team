# Repository-Wide Declaration (for every LLM sub-agent)

This file is the **committed** shared declaration: every LLM sub-agent reads it.
The Chinese mirror is `agent-shared-rules.zh.md`.

## How it reaches the prompt

`backend/pdt_requirements.py` reads it as the **repo shared layer** — the lowest
priority of the layers — renders it into a prompt block, and injects that block
at the **front** of the system prompt on every LLM call.

Layer order (later layers override earlier ones on a conflict):

    framework defaults < repo shared layer < deployment PDT.md < PDT.<stage>.md < PDT.<scene>.md

The repo shared layer sits **before** the deployment layers because it is the
lowest priority: it states the general rules that apply to *every* sub-agent,
while a deployment's `PDT.md` family may override them for that deployment.

When the file is missing, the layer simply does not exist — the injection falls
back to the deployment's three layers only, a byte-for-byte no-op, behaving
exactly as if this layer had never been there.

## What the declaration contains

The section below is the **declared form** of the "efficiency requirements".
The code-side guarantee is the constant of the same name in
`backend/agent_efficiency_rules.py`: even when the deployment root is not this
repository and this file is absent, the requirement still shows up at the end of
every sub-agent's system prompt. The Chinese mirror
(`agent-shared-rules.zh.md`) states the same four rules in the same words as the
code-side text, and the two are pinned by
`backend/tests/unit/test_agent_efficiency_rules.py` — so they cannot silently
drift apart.

## Efficiency requirements

Give the most precise result with the least time and the fewest tokens.

1. **Deterministic checks first**: whatever a command or a script can verify
   deterministically (pytest, grep, git, the compiler, the static gates) — run
   that deterministic check first, instead of spending tokens reading
   everything through or guessing.
2. **No unrelated reading, no full test suite**: read only the files and the
   code that bear on the current criterion or task; run only the tests or gates
   that bear on it, not the whole suite.
3. **Precision outranks thrift**: saving tokens must never come at the cost of
   a missed verdict — every piece of evidence the criterion needs stays in;
   where you are not sure, go and verify it instead of guessing.
4. **No wasted words**: the output gives the verdict and the evidence directly
   (file:line / the raw command / its output), without restating the prompt
   and without preamble.
