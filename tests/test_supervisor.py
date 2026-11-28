"""Supervisor routing and cited policy answers (#52). Recorded replies; no network."""

import hashlib
import json

import pytest

from app.diagnosis import supervisor as sv
from app.evals import policy_eval
from app.llm import LLMError, Reply
from app.mock import tickets as ts
from app.mock.company import generate


class Words:
    model = "fake-embed"
    cached = embedded = 0

    def __call__(self, texts):
        out = []
        for text in texts:
            v = [0.0] * 64
            for w in text.lower().split():
                v[int(hashlib.md5(w.strip(".,:?!()[]").encode()).hexdigest(), 16) % 64] += 1.0
            v[-1] += 0.01
            out.append(v)
        return out


class Scripted:
    model = "fake-chat"

    def __init__(self, *replies):
        self.replies, self.seen = list(replies), []

    def complete(self, messages, tools=None, *, max_tokens=None):
        assert max_tokens == sv.MAX_TOKENS
        self.seen.append(messages)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        if isinstance(r, Reply):
            return r
        return Reply({"content": json.dumps(r) if isinstance(r, dict) else r}, {"prompt_tokens": 20, "completion_tokens": 5})


# ── Routing ────────────────────────────────────────────────────────────


def test_a_confident_policy_route_goes_to_policy():
    r = sv.route(Scripted({"route": "policy", "confidence": "high", "reason": "asks a rule"}), "How long can a password be?")
    assert (r.route, r.confidence, r.path, r.prompt_tokens) == ("policy", "high", "policy", 20)


@pytest.mark.parametrize("reply", [{"route": "policy", "confidence": "low"}, {"route": "policy"},
                                   {"route": "policy", "confidence": "maybe"}])
def test_low_or_missing_confidence_goes_to_troubleshooting(reply):
    r = sv.route(Scripted(reply), "?")
    assert r.route == "policy" and r.path == "troubleshoot"


def test_unreadable_replies_and_errors_have_no_route_and_go_to_troubleshooting():
    bad = sv.route(Scripted({"route": "fix-it"}), "?")
    cut = sv.route(Scripted(Reply({"content": ""}, finish_reason="length")), "?")
    down = sv.route(Scripted(LLMError("m: HTTP 503")), "?")
    assert (bad.route, bad.error, bad.path) == (None, "no valid route in the reply", "troubleshoot")
    assert cut.error == "reply cut off at the token limit" and down.error == "m: HTTP 503"


# ── Policy answers ─────────────────────────────────────────────────────


def test_an_answer_cites_only_ids_and_merges_list_and_text_citations():
    a = sv.PolicyAnswerer(Scripted({"answer": "After 5 failed sign-in attempts the account locks [pw-2]; see [pw-4].",
                                    "citations": ["pw-2", "[pw-4]", "not an id", "pw-2"]}), Words())
    got = a.answer("How many wrong password attempts before my account gets locked?")
    assert got.citations == ["pw-2", "pw-4"] and not got.unsupported and len(got.retrieved) == sv.POLICY_K
    prompt = a.model.seen[0][1]["content"]
    assert all(f"[{i}]" in prompt for i in got.retrieved)


def test_the_answer_sees_only_the_retrieved_sections():
    a = sv.PolicyAnswerer(Scripted({"answer": "x", "citations": []}), Words())
    got = a.answer("printer")
    shown = a.model.seen[0][1]["content"].split("Handbook sections:\n")[1].splitlines()
    assert [line.split("]")[0].lstrip("[") for line in shown] == got.retrieved
    assert len(got.retrieved) == sv.POLICY_K


def test_no_supporting_section_is_said_not_invented():
    a = sv.PolicyAnswerer(Scripted({"answer": "The handbook does not cover that; I can pass it to the helpdesk.",
                                    "citations": []}), Words())
    assert a.answer("Can I bring my cat to the office?").unsupported


def test_broken_answers_are_errors():
    a = sv.PolicyAnswerer(Scripted("no json", LLMError("m: HTTP 500")), Words())
    assert a.answer("?").error == "no valid answer in the reply"
    assert a.answer("?").error == "m: HTTP 500"


# ── The eval ───────────────────────────────────────────────────────────


class Router:
    """Routes questions to policy and tickets to troubleshooting, and quotes the right section."""

    model = "fake-chat"

    def __init__(self):
        from app.knowledge.policy import questions

        self.by_text = {q.question: q for q in questions()}
        self.calls = 0

    def complete(self, messages, tools=None, *, max_tokens=None):
        self.calls += 1
        system, user = messages[0]["content"], messages[1]["content"]
        if system == sv.ROUTE_SYSTEM:
            is_q = user in self.by_text
            body = {"route": "policy" if is_q else "troubleshoot", "confidence": "high", "reason": "r"}
        else:
            q = self.by_text[user.split("Question: ")[1].split("\n\nHandbook")[0]]
            body = {"answer": " ".join(q.must_mention), "citations": q.sections}
        return Reply({"content": json.dumps(body)}, {"prompt_tokens": 10, "completion_tokens": 2})


def test_the_eval_scores_routing_and_answers_apart():
    model = Router()
    result = policy_eval.evaluate(model, sv.PolicyAnswerer(model, Words()), "tuning")
    tickets = ts.generate_split("tuning", generate())
    assert result["routing"]["items"] == 8 + len(tickets) and result["routing"]["accuracy"] == 100.0
    assert result["policy"]["fully_correct"] == 100.0 and result["policy"]["questions"] == 8
    assert model.calls == 8 * 2 + len(tickets) and result["tokens_per_item"] > 0


def test_a_misrouted_question_is_answered_but_not_fully_correct():
    class Misroutes(Router):
        def complete(self, messages, tools=None, *, max_tokens=None):
            r = super().complete(messages, tools, max_tokens=max_tokens)
            if messages[0]["content"] == sv.ROUTE_SYSTEM:
                return Reply({"content": json.dumps({"route": "troubleshoot", "confidence": "high"})})
            return r

    model = Misroutes()
    result = policy_eval.evaluate(model, sv.PolicyAnswerer(model, Words()), "tuning")
    p = result["policy"]
    assert p["citation_correct"] == 100.0 and p["fact_coverage"] == 100.0 and p["fully_correct"] == 0.0
    assert result["routing_questions_only"]["accuracy"] == 0.0 and result["routing_tickets_only"]["accuracy"] == 100.0
    assert "Routing confusion" in policy_eval.summary(result)


def test_the_cli_needs_an_embedding_model(monkeypatch, capsys):
    monkeypatch.setenv("TELNYX_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "m")
    monkeypatch.delenv("LLM_EMBED_MODEL", raising=False)
    assert policy_eval.main(["--split", "tuning"]) == 1
    assert "set LLM_EMBED_MODEL" in capsys.readouterr().err
