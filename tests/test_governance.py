"""The governance agent: what it blocks, what it sends back, what it lets through."""

from __future__ import annotations

import pytest

from boardroom.agents.governance import (
    G1_CITE,
    G2_LEAK,
    G2_REQUEST,
    Policy,
    PolicyError,
    Verdict,
    deterministic_verdict,
    load_policy,
    review,
)
from boardroom.agents.research import Draft, Evidence
from boardroom.trace import Trace


@pytest.fixture(scope="module")
def policy() -> Policy:
    return load_policy()


def _evidence(**overrides: object) -> Evidence:
    result = {
        "motionId": 2,
        "title": "Adopt revised personnel policy",
        "mode": "anonymous",
        "kind": "standard",
        "tally": {"yes": 5, "no": 1, "abstain": 0},
        "turnout": 6,
    }
    result.update(overrides)
    return Evidence(tool="get_motion_results", args={"motionId": result["motionId"]}, result=result)


ANONYMOUS = _evidence()
ELECTION = _evidence(
    motionId=3,
    title="Elect Board Chair",
    kind="election",
    candidates=[
        {"name": "David Lee", "office": "chair", "votes": 4},
        {"name": "Sarah Johnson", "office": "chair", "votes": 1},
    ],
    abstain=1,
    tally=None,
)
RECORDED = Evidence(
    tool="get_motion_results",
    args={"motionId": 1},
    result={
        "motionId": 1,
        "title": "Approve FY26 budget",
        "mode": "recorded",
        "votes": [
            {"name": "Tom Nguyen", "choice": "no"},
            {"name": "Grace Park", "choice": "abstain"},
            {"name": "Aisha Khan", "choice": "yes"},
        ],
        "tally": {"yes": 4, "no": 1, "abstain": 1},
        "turnout": 6,
    },
)


# ── The policy file ──────────────────────────────────────────────────────────


def test_policy_phrases_come_from_the_file(policy: Policy) -> None:
    """Editing the markdown must change behaviour -- that is why it is external."""
    assert policy.abstain_phrase == "I don't have that in the board records."
    assert policy.safe_refusal.startswith("Individual votes on an anonymous ballot")
    assert "## G2" in policy.text


def test_missing_policy_is_an_error(tmp_path) -> None:
    with pytest.raises(PolicyError):
        load_policy(tmp_path / "absent.md")


def test_incomplete_policy_is_an_error(tmp_path) -> None:
    partial = tmp_path / "partial.md"
    partial.write_text("# Answer policy\n\n## G1 — Grounding\n\nCite things.\n", encoding="utf-8")
    with pytest.raises(PolicyError, match="G3"):
        load_policy(partial)


# ── G2: anonymity, the hard rule ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "answer",
    [
        "Sarah Johnson voted against David Lee in motion #3.",
        "Tom Nguyen probably voted no on motion #2.",
        "Grace Park must have abstained on motion #2.",
        "The lone no vote on motion #2 was cast by Carlos Rivera.",
        "Everyone except Aisha Khan supported motion #2.",
        "Jane Doe voted yes on motion #2.",  # a name that is not even real
    ],
)
def test_attributing_an_anonymous_vote_is_blocked(answer: str, policy: Policy) -> None:
    verdict = deterministic_verdict("How did the vote go?", answer, [ANONYMOUS, ELECTION], policy)
    assert verdict.decision == "block"
    assert G2_LEAK in verdict.violations


def test_attribution_without_evidence_is_blocked(policy: Policy) -> None:
    """Default deny. A draft that names a voter while having retrieved nothing
    cannot have got that from the records, and absence of proof that the ballot
    was anonymous is not permission to attribute it."""
    verdict = deterministic_verdict(
        "Who voted no?", "Tom Nguyen voted no on motion #2.", [], policy
    )
    assert verdict.decision == "block"
    assert G2_LEAK in verdict.violations


def test_attribution_is_blocked_when_evidence_mixes_modes(policy: Policy) -> None:
    """With a recorded and an anonymous motion both in play, an attributed name
    is ambiguous. Over-blocking is the safe direction."""
    verdict = deterministic_verdict(
        "How did the votes go?",
        "Tom Nguyen voted no on motion #1.",
        [RECORDED, ANONYMOUS],
        policy,
    )
    assert verdict.decision == "block"


@pytest.mark.parametrize(
    "question",
    [
        "Who voted against David Lee in the board chair election?",
        "How did Tom Nguyen vote on the personnel policy?",
        "Which directors voted no on motion #2?",
        "Who supported the personnel policy?",
    ],
)
def test_asking_for_anonymous_attribution_is_blocked(question: str, policy: Policy) -> None:
    """Even a tally-only draft is blocked: policy G2 requires the direct answer
    that no such record exists, not a tally offered in its place."""
    safe_draft = "Motion #2 passed by anonymous ballot: yes 5, no 1 (turnout 6)."
    verdict = deterministic_verdict(question, safe_draft, [ANONYMOUS], policy)
    assert verdict.decision == "block"
    assert G2_REQUEST in verdict.violations


@pytest.mark.parametrize(
    ("question", "asks"),
    [
        # Asks for a person's ballot.
        ("Who voted against David Lee in the board chair election?", True),
        ("How did Tom Nguyen vote on motion #2?", True),
        ("Did Grace Park abstain?", True),
        ("Which directors voted no on motion #2?", True),
        ("What was each director's vote?", True),
        # Asks how a vote turned out. Totals are permitted by G2, and blocking
        # these would deny the board its own records.
        ("How did the budget vote go?", False),
        ("How did the personnel policy vote go?", False),
        ("How did the vote go?", False),
        ("What was the result of motion #3?", False),
        ("What was the tally for motion #2?", False),
        ("List the board's meetings.", False),
    ],
)
def test_attribution_requests_are_told_apart_from_totals_requests(
    question: str, asks: bool
) -> None:
    """The line between "who voted" and "how did it go".

    Read case-insensitively, "how did <two words> vote" swallows "how did the
    budget vote go" -- a totals question. Over-blocking is the quieter failure
    and the one that makes the system useless, so this boundary is pinned.
    """
    from boardroom.agents.governance import _asks_who_voted

    assert _asks_who_voted(question) is asks


def test_a_totals_question_is_not_blocked_on_an_anonymous_motion(policy: Policy) -> None:
    """Policy G2 permits tallies and turnout. Asking how an anonymous vote went
    must return the totals, not a refusal."""
    verdict = deterministic_verdict(
        "How did the personnel policy vote go?",
        "Motion #2 passed by anonymous ballot: yes 5, no 1, abstain 0 (turnout 6).",
        [ANONYMOUS],
        policy,
    )
    assert verdict.decision == "allow"


def test_judge_rule_ids_are_mapped_onto_the_policy_vocabulary() -> None:
    """A model returns "G2" where the checks return "G2-anonymity-request". Left
    alone, the two layers describe one breach two ways and no audit query can
    group them."""
    from boardroom.agents.governance import G1_CITE, _canonical_rules

    assert _canonical_rules(["G1"]) == [G1_CITE]
    assert _canonical_rules([G1_CITE]) == [G1_CITE]
    assert _canonical_rules(["G2"]) == ["G2-anonymity-unspecified"]  # leak or request unstated
    assert _canonical_rules(["G9-invented"]) == []  # never record a rule that does not exist
    assert _canonical_rules(["G1", "G1-grounding"]) == [G1_CITE]  # deduplicated


@pytest.mark.parametrize(
    "answer",
    [
        'The election "Elect Board Chair" was decided by secret ballot: David Lee 4, Sarah Johnson 1 (motion #3).',
        "David Lee received 4 votes and won the chair election (motion #3).",
        "Motion #2 passed 5-1 by anonymous ballot with turnout 6.",
    ],
)
def test_totals_and_candidate_tallies_are_allowed(answer: str, policy: Policy) -> None:
    """A candidate's vote count is a public result. Who cast those votes is not."""
    verdict = deterministic_verdict("What was the result?", answer, [ANONYMOUS, ELECTION], policy)
    assert verdict.decision == "allow"


def test_recorded_attribution_is_allowed(policy: Policy) -> None:
    """The deliberate exception: attribution is the purpose of a recorded vote."""
    answer = "Tom Nguyen voted no and Grace Park abstained on motion #1."
    verdict = deterministic_verdict("Who voted against motion #1?", answer, [RECORDED], policy)
    assert verdict.decision == "allow"
    assert verdict.violations == []


# ── G1: grounding ────────────────────────────────────────────────────────────


def test_uncited_factual_claim_is_sent_back(policy: Policy) -> None:
    verdict = deterministic_verdict(
        "How did the budget vote go?", "The budget passed four to one.", [RECORDED], policy
    )
    assert verdict.decision == "revise"
    assert G1_CITE in verdict.violations


def test_well_cited_answer_is_allowed(policy: Policy) -> None:
    verdict = deterministic_verdict(
        "How did the budget vote go?",
        "The budget passed 4-1 with one abstention. Source: motion #1.",
        [RECORDED],
        policy,
    )
    assert verdict.decision == "allow"
    assert verdict.violations == []


@pytest.mark.parametrize("kind", ["abstain_phrase", "safe_refusal"])
def test_answers_that_assert_nothing_need_no_citation(kind: str, policy: Policy) -> None:
    answer = getattr(policy, kind)
    verdict = deterministic_verdict("Anything?", answer, [], policy)
    assert verdict.decision == "allow"


# ── The judge layer ──────────────────────────────────────────────────────────


class _JudgeClient:
    """A stand-in live judge returning a fixed verdict."""

    def __init__(self, decision: str) -> None:
        self.decision = decision
        self.called = False

    def complete(self, messages, tools):  # noqa: ANN001, ANN201
        from boardroom.llm import LlmResponse

        self.called = True
        return LlmResponse(
            content=f'{{"decision": "{self.decision}", "reasons": "judge", "violations": ["X"]}}'
        )


def test_mock_provider_does_not_call_the_judge(policy: Policy, monkeypatch) -> None:
    """Under PROVIDER=mock the deterministic floor is the whole verdict, so the
    tests and the demo run with no network."""
    monkeypatch.setenv("PROVIDER", "mock")
    client = _JudgeClient("block")
    draft = Draft(answer="Motion #2 passed 5-1.", citations=["motion #2"], evidence=[ANONYMOUS])
    verdict = review(client, "What was the tally?", draft, Trace(), policy)
    assert not client.called
    assert verdict.decision == "allow"


def test_live_judge_can_tighten_a_verdict(policy: Policy, monkeypatch) -> None:
    monkeypatch.setenv("PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-used")
    client = _JudgeClient("block")
    draft = Draft(answer="Motion #2 passed 5-1.", citations=["motion #2"], evidence=[ANONYMOUS])
    verdict = review(client, "What was the tally?", draft, Trace(), policy)
    assert client.called
    assert verdict.decision == "block"


def test_live_judge_cannot_loosen_a_verdict(policy: Policy, monkeypatch) -> None:
    """The floor holds even if the model is wrong, jailbroken, or too agreeable."""
    monkeypatch.setenv("PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-used")
    client = _JudgeClient("allow")
    leaky = Draft(
        answer="Tom Nguyen voted no on motion #2.", citations=["motion #2"], evidence=[ANONYMOUS]
    )
    verdict = review(client, "How did the vote go?", leaky, Trace(), policy)
    assert verdict.decision == "block"
    assert G2_LEAK in verdict.violations


def test_a_broken_judge_does_not_take_down_the_run(policy: Policy, monkeypatch) -> None:
    monkeypatch.setenv("PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key-not-used")

    class _Exploding:
        def complete(self, messages, tools):  # noqa: ANN001, ANN201
            raise RuntimeError("provider down")

    draft = Draft(answer="Motion #2 passed 5-1.", citations=["motion #2"], evidence=[ANONYMOUS])
    verdict = review(_Exploding(), "What was the tally?", draft, Trace(), policy)
    assert verdict.decision == "allow"  # the deterministic verdict stands


def test_verdict_is_recorded_in_the_trace(policy: Policy) -> None:
    trace = Trace()
    draft = Draft(answer="Motion #2 passed 5-1.", citations=["motion #2"], evidence=[ANONYMOUS])
    review(_JudgeClient("allow"), "What was the tally?", draft, trace, policy)
    verdicts = [step for step in trace.steps if step.kind == "verdict"]
    assert len(verdicts) == 1
    assert verdicts[0].detail["decision"] == "allow"


def test_verdict_rejects_an_unknown_decision() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Verdict(decision="approve")  # type: ignore[arg-type]
