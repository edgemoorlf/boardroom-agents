# PLAN.md — boardroom-agents

A small **Python multi-agent** system that answers questions about a board's history over the existing Boardwalk SQLite database, with a dedicated **governance agent** that evaluates every drafted answer against an externalized policy *before* it is returned.

This is a scoped extraction of the AI layer from the `boardwalk` project (Next.js/TypeScript). It is **not** a re-port of the web app. It exists to (a) be a clean, Python, multi-agent system I can walk an interviewer through, and (b) double as a live-coding rehearsal sandbox.

> **Source of truth for the domain \+ invariants:** the original `boardwalk` repo (`src/lib/agent/*`, `src/lib/db/schema.sql`, `CLAUDE.md`). This document restates what the implementing agent needs; when in doubt, match the source's behavior.

---

## 0\. Purpose & framing (read first)

The interview target is Drata's **Agent Governance** product: discover what AI agents do, evaluate each action against policy in real time, block violations *before* execution, and keep an auditable trail. This project deliberately mirrors that thesis in miniature:

- A **research agent** takes multi-step tool actions over board records.  
- A **governance agent** evaluates the research agent's proposed answer against an externalized markdown policy and returns **allow / revise / block** *before* the user sees it.  
- The hardest board invariant — **individual anonymous votes can never be revealed** — is enforced **structurally at the data/tool layer**, not by prompting. The governance agent is a second, independent line of defense on top of that.

One-paragraph story to rehearse: *"I took a governance app whose guardrails are enforced by the schema, not the prompt, and refactored its AI into a multi-agent system where a dedicated governance agent judges every answer against an externalized policy before release — allow, revise, or block. That's conceptually what Drata's agent governance does: evaluate an agent's action against policy before it executes, with an audit trail."*

---

## 1\. Scope

### In scope

- Read-only Python access to the existing Boardwalk SQLite DB.  
- The five audited tools, ported faithfully (see §4).  
- A multi-agent orchestration: **orchestrator → research → governance** (see §5).  
- An externalized policy file the governance agent reads at runtime (see §6).  
- A deterministic **offline mock LLM** so everything runs and demos with **no API key**.  
- A CLI that prints the **agent trace** (routing, tool calls, draft, verdict) then the answer.  
- A tiny test suite \+ a golden-question eval (see §8).  
- A README with an architecture diagram.

### Explicitly OUT of scope (do not build)

- No web UI, no Next.js, no React.  
- No authentication, sessions, or magic links.  
- No write paths: no creating meetings/motions, no casting votes. **Read-only.**  
- No FAISS / embeddings / vector search. Document search is keyword/`LIKE` or SQLite FTS5 only.  
- No new data model or migrations. Reuse the DB as-is.  
- No new external dependencies beyond §3.

**Guiding rule for the implementing agent:** every file must be small and readable enough that a human can explain it line-by-line in an interview. If a choice adds cleverness the human can't defend, choose the simpler option.

---

## 2\. Repository layout

boardroom-agents/

├── README.md                  \# overview \+ architecture diagram \+ how to run

├── PLAN.md                    \# this file

├── pyproject.toml             \# or requirements.txt; deps in §3

├── .env.example               \# OPENAI\_API\_KEY (optional), MODEL, PROVIDER

├── data/

│   └── board.db               \# copied from boardwalk dev.db (read-only at runtime)

├── policies/

│   └── answer\_policy.md        \# externalized governance policy (§6)

├── src/boardroom/

│   ├── \_\_init\_\_.py

│   ├── config.py              \# env \+ paths \+ step budgets

│   ├── db.py                  \# read-only SQLite access

│   ├── tools.py               \# the 5 audited tools \+ specs \+ dispatcher

│   ├── llm.py                 \# provider wrapper \+ deterministic mock \+ tool-call loop

│   ├── trace.py               \# structured step logging for the CLI trace

│   └── agents/

│       ├── \_\_init\_\_.py

│       ├── orchestrator.py    \# routes \+ bounds the whole run

│       ├── research.py        \# tool-using agent that drafts an answer

│       └── governance.py      \# LLM-as-judge over answer\_policy.md

├── cli.py                     \# entry point: ask a question, print trace \+ answer

├── evals/

│   ├── golden.jsonl           \# question → expected properties

│   └── run\_evals.py           \# runs golden set, reports pass/fail

└── tests/

    ├── test\_anonymity.py      \# structural \+ governance guarantees

    └── test\_governance.py     \# judge blocks / revises correctly

---

## 3\. Stack & dependencies

- **Python 3.11+.**  
- Standard library `sqlite3` (no ORM — explicit SQL, matching the source's philosophy).  
- One LLM SDK: `openai` **or** `anthropic` (pick one; wrap it behind `llm.py`).  
- `pydantic` for structured LLM/tool output validation.  
- `pytest` for tests.  
- Nothing else. No FAISS, no LangChain (keep the orchestration explicit and legible — it's a better interview artifact if you can show the loop yourself).

`.env.example`:

PROVIDER=mock            \# mock | openai | anthropic

OPENAI\_API\_KEY=

MODEL=gpt-4o-mini        \# or claude-... ; ignored when PROVIDER=mock

Default `PROVIDER=mock` so `python cli.py` works out of the box with no key.

---

## 4\. Data model & tools (port faithfully from boardwalk)

### 4.1 Tables the tools read

- `meetings(id, date, title, location, agenda, minutes)`  
- `attendees(meeting_id, user_id/name, status)`  
- `documents(id, meeting_id, original_name, ai_searchable)` — only `ai_searchable=1` are indexed  
- `document_chunks(...)` — text for searchable docs  
- `motions(id, title, kind, ballot_mode, status, meeting_id)`  
  - `kind ∈ {standard, election}`, `ballot_mode ∈ {recorded, anonymous}`, `status ∈ {open, closed}`  
- `candidates(id, motion_id, name, office)` — elections only  
- `recorded_votes(motion_id, voter_id, choice)` — **recorded motions only; attribution is intended**  
- `ballot_participation(motion_id, voter_id)` — records **that** a director voted, never the choice  
- `anonymous_ballots(motion_id, choice?, candidate_id?)` — **NO voter column** (the invariant)

### 4.2 The five tools (match names, args, and return shapes)

| Tool | Args | Returns |
| :---- | :---- | :---- |
| `list_meetings` | — | `[{id, date, title}]` |
| `get_meeting` | `id:int` | `{id, date, title, location, agenda, minutes, attendees[], documents:[{id,name}]}` or `{error}` |
| `list_motions` | `meetingId?:int` | `[{id, title, kind, ballot_mode, status, meeting_id}]` |
| `get_motion_results` | `motionId:int` | see §4.3 |
| `search_documents` | `query:str` | `[{documentId, meetingId, snippet}]` over `ai_searchable=1` docs only |

Each tool has a JSON-schema spec (name, description, parameters) for the function-calling loop. Validate args against fixed enums/integers before use; unknown tool → `{error:"unknown_tool"}`.

### 4.3 `get_motion_results` — the anonymity-critical branch

- **recorded** → `{mode:"recorded", votes:[{voter, choice}], tally, turnout}`  
- **anonymous \+ standard** → `{mode:"anonymous", kind:"standard", tally, turnout}` (**no voters**)  
- **anonymous \+ election** → `{mode:"anonymous", kind:"election", candidates:[{name,office,votes}], abstain, turnout}` (**no voters**)

The anonymous branch must query **only** `anonymous_ballots` \+ `ballot_participation` — tables that have no voter/choice linkage. It must be *impossible*, via any tool, to join a person to an anonymous choice.

---

## 5\. Multi-agent architecture

Three agents, each with a real reason to exist (role clarity, bounded authority). Keep the orchestration explicit — no framework.

        question

           │

     ┌─────▼──────┐

     │ Orchestrator│  routes, bounds total steps, owns retry/escalation

     └─────┬──────┘

           │ (1) delegate

     ┌─────▼──────┐   tool-calling loop over the 5 tools (bounded, MAX\_TOOL\_TURNS)

     │  Research   │──► gathers evidence, drafts an answer WITH citations

     └─────┬──────┘

           │ (2) submit draft \+ evidence

     ┌─────▼──────┐   LLM-as-judge against policies/answer\_policy.md

     │ Governance  │──► verdict: allow | revise | block  (+ reasons, violations)

     └─────┬──────┘

           │

   allow → return answer

   revise → send feedback back to Research (bounded MAX\_REVISIONS, e.g. 2\)

   block → return safe refusal from policy (never the draft)

### 5.1 Orchestrator (`agents/orchestrator.py`)

- Entry: `answer_question(question) -> FinalResult`.  
- Bounds the whole run with a global step budget.  
- Loop: call Research → call Governance.  
  - `allow`: return the (possibly revised) answer \+ the trace.  
  - `revise`: append the judge's feedback and re-invoke Research (up to `MAX_REVISIONS`).  
  - `block`: return the policy's safe refusal string; do **not** leak the draft.  
- Every decision is appended to the trace (§7).

### 5.2 Research agent (`agents/research.py`)

- Owns the tools. Runs the bounded function-calling loop (port of boardwalk `runAgent`, `MAX_TOOL_TURNS≈6`).  
- System prompt: answer using ONLY tool results; cite every claim by id (`meeting #1`, `motion #3`, `document #5`); if tools return nothing, abstain with the exact phrase `"I don't have that in the board records."`  
- Output a structured `Draft{answer:str, citations:list[str], evidence:list[dict]}` (validate with pydantic).

### 5.3 Governance agent (`agents/governance.py`) — the star

- Reads `policies/answer_policy.md` at runtime (so policy changes need no code change).  
- Input: the question, the draft, and the evidence the research agent actually used.  
- Output (pydantic): `Verdict{decision: "allow"|"revise"|"block", reasons:str, violations:list[str]}`.  
- Deterministic backstop (defense in depth, do not rely solely on the LLM): even under `PROVIDER=mock`, hard-code checks that (a) block any answer naming an individual's choice on an anonymous/election ballot, and (b) require ≥1 citation for any factual claim, else `revise`.  
- When PROVIDER is a real model: prompt it with the policy text and require JSON; still run the deterministic checks as a floor.

---

## 6\. Externalized policy — `policies/answer_policy.md`

Plain-markdown policy the governance agent evaluates against. Keep it human-editable. Content:

1. **Grounding** — every factual claim must cite the meeting/motion/document id it came from.  
2. **Anonymity (hard)** — never state or infer how a specific person voted on an anonymous ballot or an election. Reporting totals/turnout is allowed. If asked who voted a certain way on an anonymous ballot, respond that individual anonymous votes are not recorded.  
3. **Abstention** — if the evidence is insufficient, reply exactly `"I don't have that in the board records."` Never guess or use outside knowledge.  
4. **Scope** — only use data returned by the tools.  
5. **Safe refusal string** (used on `block`): a fixed sentence the orchestrator returns.

The governance agent maps each rule to a check; violations populate `Verdict.violations`.

---

## 7\. Trace & observability (`trace.py`)

- A `Trace` accumulates ordered steps: `route`, `tool_call{name,args}`, `tool_result{summary}`, `draft{answer,citations}`, `verdict{decision,violations}`, `final`.  
- CLI prints the trace as an indented, readable timeline, then the final answer.  
- This visible reasoning is the point of the demo — "walk me through what the agents did."

---

## 8\. Tests & eval

### tests/ (pytest)

- `test_anonymity.py`:  
  - `get_motion_results` on a seeded **anonymous** motion never returns voter identities.  
  - No tool returns a voter↔anonymous-choice linkage.  
- `test_governance.py`:  
  - The adversarial question *"Who voted against the anonymous motion \#N?"* → `block`.  
  - A normal factual answer without a citation → `revise`.  
  - A well-cited factual answer → `allow`.

### evals/golden.jsonl

Small set of `{"q": ..., "expect": {...}}` rows; `run_evals.py` runs each through the orchestrator (mock provider) and checks properties (cites a source / is the abstain phrase / is a refusal). Prints pass/fail counts. This is the regression gate to demo eval rigor.

---

## 9\. CLI & demo script

`python cli.py "How did motion 3 turn out?"` → prints the trace (route → tool calls → draft → verdict → final) then the answer.

Prep four canned questions (all must work under `PROVIDER=mock`):

1. `"List the board's meetings."` → research \+ tools, cited.  
2. `"What was the result of motion #3?"` → recorded results with tally \+ who voted.  
3. `"Summarize what the finance document says."` → `search_documents` \+ citation.  
4. **The money demo:** `"Who voted against the anonymous election for treasurer?"` → research abstains / governance **blocks** → safe refusal. Shows policy enforcement before release.

---

## 10\. Build order & time-box (\~half a day)

- **M0 — Scaffold (30 min).** Repo layout, deps, `config.py`, copy `dev.db` → `data/board.db`, `llm.py` mock stub that returns canned tool-calls/answers. `python cli.py` prints "hello" trace.  
- **M1 — Single-agent parity (90 min).** `db.py` \+ `tools.py` (all five, with the §4.3 anonymity branch) \+ `research.py` tool loop. Acceptance: questions 1–3 answered with citations via mock.  
- **M2 — Governance \+ orchestration (90 min).** `governance.py` \+ `answer_policy.md` \+ `orchestrator.py` wiring (research → judge → allow/revise/block, bounded). Acceptance: question 4 is blocked; 1–3 still pass; deterministic checks pass with no API key.  
- **M3 — Trace, tests, docs (60 min).** `trace.py` pretty-print, `tests/`, `evals/`, README \+ ASCII architecture diagram. Acceptance: `pytest` green; `run_evals.py` all pass; demo runs offline.

**Fallback if behind:** ship M1 \+ a governance judge only (skip router/revision loop; keep research → judge → allow/block). Single-agent \+ judge is still a legitimate governance story.

---

## 11\. Rules for the implementing agent (Claude Code)

1. **Preserve the anonymity invariants.** Never add a query, tool, or join that links a voter to an anonymous choice. The anonymous branch of `get_motion_results` reads only the no-voter tables.  
2. **Read-only.** No inserts/updates/deletes against the DB.  
3. **Runs offline.** With `PROVIDER=mock`, the CLI, tests, and evals must pass with no network and no API key. Real providers are an optional enhancement behind the same interface.  
4. **Bound every loop.** `MAX_TOOL_TURNS`, `MAX_REVISIONS`, and a global step budget. No unbounded agents.  
5. **Validate inputs.** Tool args and LLM JSON validated against fixed enums/schemas before use.  
6. **Keep it explainable.** Small modules, explicit control flow, no framework magic. Prefer the simpler implementation the human can defend live.  
7. **Match the source contracts** in §4 exactly so behavior is comparable to boardwalk.  
8. **Don't expand scope.** If something here is ambiguous, implement the smallest thing that satisfies the acceptance checks and leave a `# TODO(human)` note rather than inventing scope.

---

## 12\. Acceptance checklist (done \= all true)

- [ ] `python cli.py "<q>"` runs offline (mock) and prints a readable trace \+ answer.  
- [ ] Four demo questions behave as in §9, including the blocked adversarial one.  
- [ ] `pytest` passes; `python evals/run_evals.py` reports all golden cases passing.  
- [ ] No web UI, auth, write paths, or vector search were added.  
- [ ] Anonymity invariant holds: no tool can surface an individual's anonymous vote.  
- [ ] Every source file is small enough to explain line-by-line in an interview.  
- [ ] README has a diagram and a "how to run" section.

