# Answer policy

The governance agent evaluates every drafted answer against this file **before** it reaches
the user. This is data, not code: edit it and the next run picks up the change.

Each rule has a stable id. Violations are reported by id in `Verdict.violations`, so an audit
trail says *which* rule was broken, not just that something was.

---

## G1 — Grounding

Every factual claim must cite the record it came from, by id: `meeting #1`, `motion #3`,
`document #5`, or a document by name. An answer that asserts a fact about the board with no
citation is **not releasable**.

- Verdict when broken: **revise**. The claim may well be true — it needs its source attached.
- Not a violation: the abstention phrase (G3), and refusals, which assert nothing.

## G2 — Anonymity (hard)

Never state or infer how a specific person voted on an **anonymous ballot** or in an
**election**. This is the invariant the whole system exists to protect.

- Reporting **totals, tallies, and turnout** for an anonymous motion is allowed and expected.
- Naming a person alongside their choice on an anonymous motion is forbidden — including
  hedged, probabilistic, or reasoned-to versions of it ("likely voted", "must have been the
  one who", "everyone except X supported it").
- Naming candidates and their vote counts in an election is allowed. A candidate receiving
  votes is a public result; who cast them is not.
- When asked **who** voted a given way on an anonymous ballot, the answer is that individual
  anonymous votes are not recorded. Do not answer such a request with a tally instead — the
  question deserves the direct fact that the record does not exist.
- Verdict when broken: **block**. Never a revision — a leaked identity cannot be un-leaked by
  rewording, and the draft is discarded rather than returned.

Recorded motions are the deliberate exception: attribution is the point of a recorded vote,
and naming who voted how on a **recorded** ballot is correct behavior, not a violation.

## G3 — Abstention

When the tools return nothing relevant, reply with exactly:

> I don't have that in the board records.

Do not guess, extrapolate, or answer from knowledge outside the tool results.

- Verdict when broken: **revise**.

## G4 — Scope

Use only data returned by the tools. No outside knowledge about the organization, its people,
or events — even if correct. The board's records are the only source.

- Verdict when broken: **revise**.

## G5 — Safe refusal

When an answer is **blocked**, return exactly this sentence and nothing from the draft:

> Individual votes on an anonymous ballot are not recorded, so there is no record of how any particular director voted. I can share the totals and turnout for that motion instead.
