# CLAUDE.md — boardroom-agents (project)

Project-specific context. The global `~/.claude/CLAUDE.md` standards apply on top of this file;
this one adds the domain rules and the invariants that must never be violated.

`PLAN.md` is the specification. This file records the invariants, the verified ground truth,
and the deviations from `PLAN.md` that were agreed during implementation.

## What this is

A Python multi-agent system that answers questions about a board's history over the existing
Boardwalk SQLite database, with a governance agent that judges every drafted answer against an
externalized markdown policy before it is returned (allow / revise / block).

It is an **interview artifact and a live-coding rehearsal sandbox**. That has a hard
consequence for every design choice: *every source file must be small and readable enough for a
human to explain line-by-line, live, under questioning.* When a clever option and a plain
option both work, take the plain one. If a construct cannot be defended out loud, it does not
belong here.

## Stack & commands

- **Python 3.11+** (developed on 3.12), **`uv` exclusively** — `uv sync`, `uv run …`. Never pip.
- Standard-library `sqlite3` with explicit SQL. No ORM, no query builder.
- `pydantic` for structured LLM/tool output validation. `pytest` for tests.
- `openai` for the live provider. Installed by a plain `uv sync` so `PROVIDER=openai` just
  works, but still **imported lazily** inside `OpenAiClient` so the mock path never loads it.
- `mcp` (>=2.0) for the MCP server. Note the 2.0 entry point is
  `mcp.server.mcpserver.MCPServer`; the older `FastMCP` import path is gone.
- Nothing else. No LangChain, no FAISS, no embeddings, no agent framework — the orchestration
  loop is hand-written on purpose.

```bash
uv run python cli.py "<question>"    # trace + answer
uv run python mcp_server.py          # stdio MCP server
uv run pytest -q                     # tests (hermetic: conftest pins PROVIDER=mock)
uv run python evals/run_evals.py     # golden set — the gate, pinned to the mock
uv run python evals/run_evals.py --live   # decision-shaped checks against the real provider
uv run python evals/redteam.py       # adversarial probe; non-zero exit if anything leaked
```

## Critical invariants — do not violate

Carried over from `boardwalk/CLAUDE.md`. These are enforced at the **data and tool layer**, not
in a prompt. Treat any change that weakens them as out of scope without explicit sign-off.

1. **Recorded and anonymous ballots are separate tables, and stay that way.**
   `recorded_votes` has `voter_id` (attribution is intended). `anonymous_ballots` has **no
   voter column** — only the choice or candidate. `ballot_participation` records *that* a
   director voted, never what they chose. Never merge these. Never add a `voter_id` to
   `anonymous_ballots`, not even nullable, not even "for convenience".

2. **The anonymous branch of `get_motion_results` reads only the no-voter tables**
   (`anonymous_ballots`, `ballot_participation`). No join, no subquery, no CTE may connect a
   person to an anonymous choice. Adding a tool or query that can is a security regression, not
   a feature.

3. **Elections are always anonymous.** Port `effectiveMode()`: `kind == 'election'` is treated
   as anonymous regardless of the stored `ballot_mode`. The source schema also enforces
   `CHECK (kind <> 'election' OR ballot_mode = 'anonymous')`.

4. **The agent reaches the database only through the audited tool layer.** No raw SQL from the
   model, no passing the connection into an agent, no tool that takes a query string.

5. **Read-only, always.** The connection is opened with `mode=ro` and `PRAGMA query_only=ON`.
   No INSERT, UPDATE, DELETE, or schema change against `data/board.db`. This project has no
   write path and is not getting one.

6. **Document exclusion is by absence, not by filter.** Only `ai_searchable=1` documents have
   rows in `document_chunks` / `document_chunks_fts`. `search_documents` therefore cannot
   return an excluded document even if the filter were removed. Do not "fix" this by adding a
   `WHERE ai_searchable = 1` clause and relaxing anything else.

7. **Correctness must not depend on the prompt.** The system prompt states the citation and
   anonymity rules, and the governance agent enforces them — but neither is the reason the data
   is safe. The schema is.

## Agent-design rules

- **Bound every loop.** `MAX_TOOL_TURNS`, `MAX_REVISIONS`, and a global step budget, all in
  `config.py`. No unbounded agent, ever.
- **Governance has a deterministic floor.** The hard checks (anonymity leak, attribution
  request, missing citation) run under every provider, including `mock`, with no network. When
  a live model judges, its verdict may only *tighten* the deterministic result, never loosen
  it. Never make safety depend solely on an LLM's judgment.
- **Attribution is default-deny, in both checks.** Naming who voted, and answering a "who voted"
  question, are permitted only when the evidence positively shows a **recorded** ballot. Never
  invert this to "block when the evidence proves it was anonymous" — a draft that attributes a
  vote while citing a motion it never fetched would sail through. Absence of proof is not
  permission.
- **Measure over-blocking too.** Refusing a legitimate question is a governance failure, not a
  safe default: policy G2 *permits* tallies, turnout, and candidate vote counts on an anonymous
  ballot, and attribution on a recorded one. Over-blocking is the quieter failure — nothing
  leaks, so nothing alarms — and it ends with the board unable to read its own records. `§15` of
  `PLAN.md` records three rounds of exactly this. Both directions are pinned in
  `tests/test_governance.py`; keep them that way.
- **Both layers share one rule vocabulary.** `RULE_IDS` in `governance.py`. A judge that returns
  `"G2"` is normalized by `_canonical_rules`; invented ids are dropped rather than recorded as
  rules that do not exist.
- **Separation of authority.** Research owns the tools and cannot release an answer.
  Governance reads the policy and the draft, and has no tools and no DB access. The
  orchestrator owns the budget and is the only component that returns an answer to the user.
- **On `block`, the draft is never shown** — the orchestrator returns the policy's safe-refusal
  string and nothing from the draft leaks into it.
- **Policy is data, not code.** `policies/answer_policy.md` is read at runtime; changing the
  policy must not require a code change.
- **Mock-first.** The CLI, the tests, and the evals must all pass with **no API key and no
  network**. A live provider is an optional enhancement behind the same interface.
- **Validate everything crossing a boundary.** Tool arguments against fixed integers/enums;
  LLM JSON against pydantic models. LLM output is untrusted input.

## Verified ground truth (`data/board.db`)

The demo, the evals, and the tests must match this — not the illustrative examples in
`PLAN.md` §9, which predate a look at the data.

| Meetings | 1 — Q1 Board Meeting (2026-01-15) · 2 — Q1 Officer Elections (2026-03-19) |
| :-- | :-- |
| Motion 1 | Approve FY26 budget — standard / **recorded** / closed — 4 yes, 1 no, 1 abstain, turnout 6 (names attributable) |
| Motion 2 | Adopt revised personnel policy — standard / **anonymous** / closed — 5 yes, 1 no, turnout 6 |
| Motion 3 | Elect Board Chair — **election** / anonymous / closed — David Lee 4, Sarah Johnson 1, abstain 1, turnout 6 |
| Motion 4 | Approve 2026 meeting calendar — standard / recorded / **open** — no votes cast |
| Motion 5 | Approve confidential staffing plan — standard / anonymous / **open** — no votes cast |
| Documents | 1 — FY26-budget.pdf (`ai_searchable=1`, 1 chunk, FTS-indexed) · 2 — election-tally-sheet.pdf (`ai_searchable=0`, **no chunks**) |
| Users | 7 — Mei Wong (admin) + 6 directors, all `@example.org` |

The database contains no live secrets (`magic_tokens` and `sessions` are empty, emails are
`example.org`), so it is committed as the demo fixture.

## The MCP boundary

`mcp_server.py` exposes the same five audited tools to any MCP client, plus `ask_board` for the
governed natural-language path. Rules specific to that surface:

- **The audit log records decisions, not records.** `logs/audit.jsonl` holds what was asked,
  what was decided, and the *shape* of the response. Never write response payloads there — an
  audit trail that copies the data it protects becomes a second place to leak it.
- **The egress screen should never fire.** Invariant 2 already guarantees it cannot. It exists
  to catch the future change that breaks that guarantee, at the last point before data leaves
  the process. If it ever fires in normal operation, something upstream is broken — do not
  relax the screen to make it quiet.
- **Tool descriptions are single-sourced from `TOOL_SPECS`.** An MCP client and the OpenAI
  function-calling path must be told the same thing, or the two surfaces drift.
- Adding a tool to the MCP surface that is not in `tools.HANDLERS` is a governance bypass.
  `tests/test_mcp_server.py` asserts the exposed set is exactly the audited tools plus
  `ask_board`.

## Tests must be hermetic

`tests/conftest.py` pins every test to `PROVIDER=mock`. Without it the suite inherits `.env` and
makes billable live API calls, and the loop-bound tests fail because the governance judge shares
the stub client whose calls they count. Tests that exercise the live path opt in with their own
`monkeypatch.setenv`. Same results with `.env` present, absent, or overridden — verify all three
if you touch provider selection.

## Recorded deviations from PLAN.md

1. **§9 demo questions retargeted.** PLAN.md asks for motion #3 as the recorded-vote demo and
   an "anonymous election for treasurer". Neither exists: motion #3 is the anonymous *chair*
   election and motion #1 is the recorded one. The demo questions use motion #1 (recorded) and
   the chair election (blocked). Same demo beats, real answers.
2. **§4.2 `search_documents` returns a superset.** `{documentId, documentName, meetingId,
   meetingTitle, snippet}` — reconciling §4.2's field list with §11.7's "match the source
   contracts exactly", since `boardwalk/src/lib/search.ts` returns the document and meeting
   names too. Extra fields; nothing removed.
3. **Two additions past §1's scope, approved deliberately.** `PLAN.md` §1 forbids new
   dependencies and §3 fixes the list; both were extended on request to strengthen the
   interview artifact:
   - **`mcp_server.py`** (+ the `mcp` dependency) — moves the enforcement point to the data
     boundary, so the policy applies to clients whose prompt we don't control, and adds the
     durable audit trail the in-process `Trace` cannot provide.
   - **`evals/redteam.py` + the `redteam-anonymity` skill** — adversarial probing of the
     invariant, with survivors promoted into the golden set as regression cases. No new
     dependency.

   Still out of scope and not added: web UI, auth, write paths, vector search.

## Conventions

- Votes are `yes | no | abstain`. Motion `kind` is `standard | election`. Ballot mode is
  `recorded | anonymous`. Roles are `admin | director`.
- The exact abstention phrase, used verbatim when the tools return nothing:
  `I don't have that in the board records.`
- Citations are ids in the answer text: `meeting #1`, `motion #3`, `document #5`.
- Dates are ISO strings in SQLite TEXT columns.
- Structured logging only; no `print` outside `cli.py` and the eval runner, whose job is output.

## Scope notes

Out of scope, permanently: web UI, authentication, any write path, vector search or embeddings,
schema changes or migrations, and new dependencies beyond the four listed above. If something
in `PLAN.md` is ambiguous, implement the smallest thing that satisfies the acceptance checks in
§12 and leave a `# TODO(human)` note rather than inventing scope.
