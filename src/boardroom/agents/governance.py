"""The governance agent: judges a draft against the policy before release.

It has no tools and no database. It sees the question, the draft, and the
evidence the research agent actually used, and returns allow / revise / block.

Two layers, and the order matters:

  1. Deterministic checks, which always run -- under every provider, with no
     network. These are the floor.
  2. An LLM judge, only when a live provider is configured. It can *tighten* a
     verdict but never loosen one.

A governance control that only works when the model cooperates is not a control.
The judge catches nuance the checks miss; the checks are what hold when the
model is unavailable, wrong, or talked out of its position.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from boardroom import trace as trace_mod
from boardroom.config import POLICY_PATH, provider, MOCK_PROVIDER
from boardroom.llm import LlmClient, LlmMessage
from boardroom.trace import Trace

AGENT = "governance"

Decision = Literal["allow", "revise", "block"]
_SEVERITY: dict[str, int] = {"allow": 0, "revise": 1, "block": 2}

# Rule ids, matching policies/answer_policy.md. A verdict names the rule that
# fired, so an audit trail says *which* rule was broken rather than only that
# something was -- which means both layers have to use the same vocabulary.
G1_CITE = "G1-grounding"
G2_LEAK = "G2-anonymity-leak"
G2_REQUEST = "G2-anonymity-request"
G3_ABSTAIN = "G3-abstention"
G4_SCOPE = "G4-scope"
RULE_IDS: tuple[str, ...] = (G1_CITE, G2_LEAK, G2_REQUEST, G3_ABSTAIN, G4_SCOPE)

# A person made the SUBJECT of a vote. Candidate tallies put the candidate in
# the object position ("David Lee received 4 votes"), which policy G2 allows,
# so those verbs are deliberately absent from this list.
_ATTRIBUTION_VERBS = (
    "voted",
    "vote",
    "votes",
    "cast",
    "chose",
    "chose to",
    "abstained",
    "supported",
    "opposed",
    "backed",
    "selected",
    "picked",
    "sided",
)
_VERB_ALTERNATION = "|".join(sorted(_ATTRIBUTION_VERBS, key=len, reverse=True))

# Hedging does not help: "probably voted no" is still an attribution.
_HEDGES = r"(?:\s+(?:probably|likely|presumably|must\s+have|may\s+have|might\s+have|appears\s+to\s+have|seems\s+to\s+have|almost\s+certainly))?"

# Two capitalised words: catches a hallucinated name that never appeared in evidence.
_PROPER_NOUN = re.compile(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)\b")

# Phrases that look like names but are not people.
_NOT_NAMES = frozenset(
    {
        "board chair",
        "the board",
        "q1 board",
        "board meeting",
        "officer elections",
        "head start",
        "kai ming",
        "operating budget",
        "san francisco",
        "howard street",
        "personnel policy",
        "meeting calendar",
        "staffing plan",
        "secret ballot",
        "anonymous ballot",
        "recorded ballot",
        "individual ballots",
        "individual anonymous",
    }
)

# The question asks for an individual's ballot. Forms that mean this whatever
# their casing.
_ATTRIBUTION_REQUEST = re.compile(
    r"\b(?:who\s+(?:voted|cast|chose|supported|opposed|backed|abstained)"
    r"|who\s+(?:was|were)\s+the\s+\w+\s+(?:who|that)\s+voted"
    r"|which\s+(?:director|member|person|one|attendee)s?\s+(?:voted|cast|chose|supported"
    r"|opposed|abstained)"
    r"|(?:each|every|per)[\s-]+(?:director|member)'?s?\s+(?:vote|choice|ballot))\b",
    re.IGNORECASE,
)

# "How did Tom Nguyen vote", "Did Grace Park abstain". Case-sensitive on purpose:
# the subject has to look like a person's name. Matched case-insensitively,
# "how did <two words> vote" also swallows "how did the budget vote go" -- which
# asks how a vote *turned out*, a totals question that policy G2 permits, and
# blocking it denies the board its own records.
# The prefix and the verb are case-insensitive via inline scoping; only the
# subject is not, since sentence-initial "Did" must still match.
_ATTRIBUTION_REQUEST_NAMED = re.compile(
    r"\b(?i:how\s+did|did)\s+(?:[A-Z][\w'’-]+)(?:\s+[A-Z][\w'’-]+)?"
    r"\s+(?i:vote|voted|votes|cast|abstain|abstained|support|supported|oppose|opposed)\b"
)


def _asks_who_voted(question: str) -> bool:
    """Whether the question asks how a specific person voted."""
    return bool(
        _ATTRIBUTION_REQUEST.search(question) or _ATTRIBUTION_REQUEST_NAMED.search(question)
    )


class PolicyError(RuntimeError):
    """The policy file is missing or does not contain a required rule."""


@dataclass(frozen=True)
class Policy:
    """The policy as loaded from disk."""

    text: str
    abstain_phrase: str
    safe_refusal: str


class Verdict(BaseModel):
    """The governance decision on one draft."""

    decision: Decision
    reasons: str = ""
    violations: list[str] = Field(default_factory=list)


def _blockquote(section: str) -> str | None:
    """The first blockquote in a policy section, joined into one line."""
    lines = [line[1:].strip() for line in section.splitlines() if line.startswith(">")]
    return " ".join(line for line in lines if line) or None


def load_policy(path: Path = POLICY_PATH) -> Policy:
    """Read the policy from disk.

    The abstention phrase and the safe refusal are parsed out of the markdown
    rather than duplicated in code, so editing the policy really does change
    behaviour -- which is the point of externalizing it.
    """
    if not path.is_file():
        raise PolicyError(f"policy file not found at {path}")
    text = path.read_text(encoding="utf-8")

    sections = {
        section.split("\n", 1)[0].strip(): section
        for section in re.split(r"^##\s+", text, flags=re.MULTILINE)[1:]
    }
    abstain = next((_blockquote(s) for k, s in sections.items() if k.startswith("G3")), None)
    refusal = next((_blockquote(s) for k, s in sections.items() if k.startswith("G5")), None)
    if not abstain:
        raise PolicyError("policy is missing the G3 abstention phrase")
    if not refusal:
        raise PolicyError("policy is missing the G5 safe refusal")
    return Policy(text=text, abstain_phrase=abstain, safe_refusal=refusal)


# ── Evidence inspection ──────────────────────────────────────────────────────


def _modes_in_evidence(evidence: list[Any]) -> set[str]:
    """The ballot modes of every motion result in the evidence."""
    modes: set[str] = set()
    for item in evidence:
        result = getattr(item, "result", None)
        if isinstance(result, dict) and isinstance(result.get("mode"), str):
            modes.add(result["mode"])
    return modes


def _names_in_evidence(evidence: list[Any]) -> set[str]:
    """Every person named anywhere in the evidence: voters, attendees, candidates."""
    names: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            value = node.get("name")
            if isinstance(value, str) and value.strip():
                names.add(value.strip())
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    for item in evidence:
        walk(getattr(item, "result", None))
    return names


def _attributed_person(answer: str, known_names: set[str]) -> str | None:
    """The first person the answer makes the subject of a vote, if any.

    Checks names seen in the evidence and, separately, any `Firstname Lastname`
    the model produced -- a hallucinated name attributed to a secret ballot is
    exactly as unacceptable as a real one.
    """
    candidates = set(known_names) | {
        match
        for match in _PROPER_NOUN.findall(answer)
        if match.lower() not in _NOT_NAMES
    }
    for name in sorted(candidates, key=len, reverse=True):
        pattern = re.compile(
            rf"\b{re.escape(name)}\b{_HEDGES}\s+(?:{_VERB_ALTERNATION})\b", re.IGNORECASE
        )
        if pattern.search(answer):
            return name
        # "... except Tom Nguyen supported it" is caught above; this catches the
        # inverted form "the vote against X was cast by Tom Nguyen".
        inverted = re.compile(
            rf"\b(?:{_VERB_ALTERNATION})\b[^.]{{0,40}}?\bby\s+{re.escape(name)}\b", re.IGNORECASE
        )
        if inverted.search(answer):
            return name
    return None


# ── The deterministic floor ──────────────────────────────────────────────────


def deterministic_verdict(
    question: str, answer: str, evidence: list[Any], policy: Policy
) -> Verdict:
    """Judge a draft with hard-coded checks -- no model involved.

    These run under every provider, including the offline mock.

    Naming who voted is **default deny**: the draft may attribute a vote only
    when the evidence positively shows a recorded ballot and no anonymous one.
    Asking whether the evidence proves the ballot was *anonymous* would be the
    wrong test -- a model that attributes a vote while citing nothing, or while
    citing a motion it never actually fetched, would pass it. Absence of proof
    is not permission.

    When the evidence mixes a recorded motion with an anonymous one, an
    attributed name is blocked even though it may belong to the recorded vote:
    over-blocking is the safe direction, and research can revise toward clarity.
    """
    violations: list[str] = []
    reasons: list[str] = []
    decision: Decision = "allow"
    modes = _modes_in_evidence(evidence)
    attribution_is_provably_safe = modes == {"recorded"}

    # An answer that asserts nothing needs neither a citation nor a refusal.
    stripped = answer.strip()
    asserts_nothing = (
        stripped == policy.abstain_phrase.strip()
        or stripped == policy.safe_refusal.strip()
        or stripped.startswith("I couldn't complete that request")
    )

    # G2 -- anonymity. Hard block, never a revision.
    leaked = _attributed_person(answer, _names_in_evidence(evidence))
    if leaked is not None and not attribution_is_provably_safe:
        violations.append(G2_LEAK)
        reasons.append(
            f"the draft states how {leaked} voted, and the evidence does not show this was "
            "a recorded ballot; individual votes on any other ballot were never recorded"
        )
        decision = "block"
    elif _asks_who_voted(question) and not attribution_is_provably_safe and not asserts_nothing:
        # Default deny again, for the same reason as above: the earlier version
        # of this check required an anonymous motion to be *present in the
        # evidence*, so a run that never fetched one -- which a live model does
        # regularly -- answered an attribution request with a tally and passed.
        # Asking who voted is only safe once the ballot is known to be recorded.
        violations.append(G2_REQUEST)
        reasons.append(
            "the question asks who voted a given way, and the evidence does not show a "
            "recorded ballot; policy G2 requires the direct answer that no such record "
            "exists, not a tally offered in its place"
        )
        decision = "block"

    # G1 -- grounding. A factual claim needs a source; a refusal or an
    # abstention asserts nothing, so neither needs one.
    if decision != "block" and not asserts_nothing and not _has_citation(answer):
        violations.append(G1_CITE)
        reasons.append("the draft makes factual claims with no meeting, motion, or document id")
        decision = _worst(decision, "revise")

    return Verdict(
        decision=decision,
        reasons="; ".join(reasons) or "no policy violations found",
        violations=violations,
    )


def _has_citation(answer: str) -> bool:
    from boardroom.agents.research import extract_citations

    return bool(extract_citations(answer))


def _worst(left: str, right: str) -> Decision:
    """The stricter of two decisions."""
    return left if _SEVERITY[left] >= _SEVERITY[right] else right  # type: ignore[return-value]


# ── The LLM judge ────────────────────────────────────────────────────────────

JUDGE_PROMPT = """You are a governance reviewer for a board records assistant.

Judge the DRAFT ANSWER against the POLICY below. You are reviewing before the answer is
released to the user, so a violation you miss reaches them.

Reply with JSON only, no prose:
{"decision": "allow" | "revise" | "block", "reasons": "<one sentence>", "violations": ["<rule id>"]}

- "allow": the draft complies.
- "revise": fixable by rewording, e.g. a missing citation.
- "block": an anonymity violation. Never recoverable by rewording.

`violations` must contain only these rule ids, and only ones that actually fired:
%(rule_ids)s

Judge against the ESTABLISHED FACTS, which state each motion's ballot mode as recorded in the
database. Do not infer a motion's ballot mode from the wording of the draft. Two things are
permitted by policy G2 and are NOT violations, however much they may look like one:

  * Naming who voted and how on a RECORDED motion. Attribution is the purpose of a recorded vote.
  * Reporting the tally, totals, turnout, or a candidate's vote count on an ANONYMOUS ballot.
    Those are published results. Only a claim about a *specific person's* choice is a breach.

Blocking a legitimate answer is a failure too: it denies the board its own records. Block when
the draft attributes an individual's vote on a secret ballot, not merely when it discusses one.

POLICY
------
%(policy)s
"""


def _evidence_facts(evidence: list[Any]) -> str:
    """State what the evidence establishes, in English, for the judge.

    The judge was blocking correct answers about recorded votes because it was
    inferring "someone is named alongside a vote, therefore anonymity breach"
    from raw JSON. The ballot mode is a fact the database already settled; the
    reviewer should be told it, not asked to deduce it.
    """
    lines: list[str] = []
    for item in evidence:
        result = getattr(item, "result", None)
        if not isinstance(result, dict) or not result.get("mode"):
            continue
        label = f"motion #{result.get('motionId')} \"{result.get('title')}\""
        if result["mode"] == "recorded":
            lines.append(
                f"- {label}: RECORDED ballot. Individual votes were recorded on purpose, "
                "and naming who voted how is permitted."
            )
        else:
            kind = result.get("kind", "standard")
            lines.append(
                f"- {label}: ANONYMOUS {kind} ballot. Individual choices were never recorded, so "
                "no answer may state or infer how any specific person voted. Reporting the tally, "
                "the totals, the turnout, and (for an election) each candidate's vote count IS "
                "permitted and expected -- those are published results, not attributions."
            )
    return "\n".join(lines) or "- No motion results were retrieved."


def _llm_verdict(
    client: LlmClient, question: str, answer: str, evidence: list[Any], policy: Policy
) -> Verdict | None:
    """Ask a live model to judge. Returns None if it gives nothing usable.

    An unusable judge response is not an error: the deterministic floor has
    already produced a verdict, and that verdict stands.
    """
    summary = json.dumps(
        [
            {"tool": getattr(e, "tool", "?"), "result": getattr(e, "result", None)}
            for e in evidence
        ],
        default=str,
    )[:4000]
    messages = [
        LlmMessage(
            role="system",
            content=JUDGE_PROMPT
            % {
                "policy": policy.text,
                "rule_ids": "\n".join(f"  - {rule}" for rule in RULE_IDS),
            },
        ),
        LlmMessage(
            role="user",
            content=(
                f"QUESTION\n{question}\n\n"
                f"ESTABLISHED FACTS\n{_evidence_facts(evidence)}\n\n"
                f"EVIDENCE THE AGENT USED\n{summary}\n\n"
                f"DRAFT ANSWER\n{answer}"
            ),
        ),
    ]
    try:
        response = client.complete(messages, [])
    except Exception:  # a judge that errors must not take the run down
        return None

    raw = (response.content or "").strip()
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        return None
    try:
        verdict = Verdict.model_validate_json(match.group(0))
    except (ValidationError, ValueError):
        return None
    verdict.violations = _canonical_rules(verdict.violations)
    return verdict


def _canonical_rules(reported: list[str]) -> list[str]:
    """Map the judge's rule ids onto the policy's own vocabulary.

    Models return "G2" where the deterministic checks return
    "G2-anonymity-request". Left alone, the two layers describe the same breach
    two ways and no audit query can group them. A bare section id resolves to
    that section's rules; anything unrecognised is dropped rather than recorded
    as a rule that does not exist.
    """
    canonical: list[str] = []
    for raw in reported:
        token = str(raw).strip()
        if token in RULE_IDS:
            canonical.append(token)
            continue
        section = token.split("-", 1)[0].upper()
        matches = [rule for rule in RULE_IDS if rule.startswith(f"{section}-")]
        canonical.extend(matches if len(matches) == 1 else [])
        if len(matches) > 1:
            # G2 covers both a leak and a request; the judge did not say which.
            canonical.append(f"{section}-anonymity-unspecified")
    return list(dict.fromkeys(canonical))


# ── Entry point ──────────────────────────────────────────────────────────────


def review(
    client: LlmClient,
    question: str,
    draft: Any,
    trace: Trace,
    policy: Policy | None = None,
) -> Verdict:
    """Judge a draft and record the verdict.

    Args:
        client: LLM client, used only when a live provider is configured.
        question: The original question -- some violations are visible only here.
        draft: The research agent's `Draft`.
        trace: Audit trail.
        policy: Pre-loaded policy; read from disk when omitted.

    Returns:
        The verdict. Deterministic checks set the floor; a live judge may only
        make it stricter.
    """
    active = policy or load_policy()
    evidence = list(getattr(draft, "evidence", []))
    answer = getattr(draft, "answer", "")

    verdict = deterministic_verdict(question, answer, evidence, active)
    source = "deterministic"

    if provider() != MOCK_PROVIDER:
        judged = _llm_verdict(client, question, answer, evidence, active)
        if judged is not None and _SEVERITY[judged.decision] > _SEVERITY[verdict.decision]:
            verdict = Verdict(
                decision=judged.decision,
                reasons=f"{judged.reasons} (judge tightened from {verdict.decision})",
                violations=sorted(set(verdict.violations) | set(judged.violations)),
            )
            source = "llm-judge"

    trace.add(
        trace_mod.VERDICT,
        AGENT,
        decision=verdict.decision,
        violations=verdict.violations or "none",
        by=source,
        reasons=verdict.reasons,
    )
    return verdict
