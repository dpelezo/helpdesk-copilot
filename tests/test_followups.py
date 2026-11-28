"""Follow-up turns (#87): the agent stays within the knowledge, the endpoint keeps the thread, the
eval runner scores. Scripted model replies only: no live model, no network."""

import json

import pytest

from app.diagnosis import followup as fu
from app.diagnosis.followup import (
    CHAT_FALLBACK,
    HANDOFF_REPLY,
    Context,
    FollowupAgent,
    ground,
    knowledge,
    reads_like_a_fix,
)
from app.diagnosis.gaps import Gap
from app.evals import followup_eval as fe
from app.evals import followups as ev
from app.llm import Reply
from app.mock.faults import BY_ID
from tests import test_assist as ta


class Script:
    """Replies by system prompt; each entry is a dict to send as JSON, or a raw string."""

    model = "scripted"

    def __init__(self, **by_system):
        self.by_system = by_system
        self.prompt_tokens = self.completion_tokens = 0
        self.seen: list[tuple[str, str]] = []

    def complete(self, messages, tools=None, *, max_tokens=None):
        system, user = messages[0]["content"], messages[-1]["content"]
        self.seen.append((system, user))
        name = {fu.CLASSIFY_SYSTEM: "classify", fu.ANSWER_SYSTEM: "answer", fu.CHAT_SYSTEM: "chat",
                fe.JUDGE_SYSTEM: "judge"}.get(system, "other")
        body = self.by_system[name]
        body = body(user) if callable(body) else body
        self.prompt_tokens += 10
        self.completion_tokens += 5
        return Reply({"content": body if isinstance(body, str) else json.dumps(body)},
                     {"prompt_tokens": 10, "completion_tokens": 5})


MAILBOX = Context(ticket="T-1", subject="Outlook not sending emails", cause="mailbox-full", stop="supported",
                  last_reply="Your mailbox is full.")


def agent(**by_system) -> tuple[FollowupAgent, Script]:
    s = Script(**by_system)
    return FollowupAgent(s), s


# ── What a thread may cite ──────────────────────────────────────────────


def test_the_product_and_the_eval_agree_on_what_a_thread_may_cite():
    for cause in [*BY_ID, "escalate"]:
        assert knowledge(cause, cause in BY_ID) == ev.knowledge(cause), cause


def test_an_escalated_thread_may_cite_only_the_handbook():
    assert not any(k.startswith(("fix-", "runbook-")) for k in knowledge("mailbox-full", supported=False))


def test_ground_keeps_cited_sentences_and_drops_the_rest():
    kept, cites, dropped = ground(
        "Start with large attachments [mail-1]. Open Outlook and choose Archive. The fix is to archive [fix-mailbox-full]. "
        "Also restart [fix-printer-offline].", set(knowledge("mailbox-full")))
    assert kept == "Start with large attachments [mail-1]. The fix is to archive [fix-mailbox-full]."
    assert cites == ["mail-1", "fix-mailbox-full"] and len(dropped) == 2


@pytest.mark.parametrize("reply, fix", [
    ("You're welcome! Glad that helped.", False),
    ("The helpdesk will update you when it's resolved.", False),
    ("Don't change any settings until the helpdesk contacts you.", False),
    ("Thanks! Try restarting your laptop.", True),
    ("Meanwhile, switch to your phone's hotspot.", True),
    ("Go to Settings, then Accounts.", True),
    ("Happy to help [mail-1].", True),
])
def test_the_chat_guard_catches_the_obvious_fixes(reply, fix):
    assert reads_like_a_fix(reply) is fix


# ── The agent ───────────────────────────────────────────────────────────


def test_a_covered_follow_up_is_answered_with_citations():
    a, _ = agent(classify={"kind": "issue_followup"},
                 answer={"covered": True, "answer": "Archive or delete old mail, starting with large attachments [mail-1]."})
    f = a.respond(MAILBOX, "What should I delete first?")
    assert f.kind == "issue_followup" and f.citations == ["mail-1"] and not f.handoff
    assert "starting with large attachments" in f.reply and f.prompt_tokens == 20


def test_an_uncovered_follow_up_is_handed_off_with_a_gap():
    a, _ = agent(classify={"kind": "issue_followup"}, answer={"covered": False, "answer": ""})
    f = a.respond(MAILBOX, "I need help with archiving")
    assert f.handoff and f.reply == HANDOFF_REPLY and f.gap is not None
    assert f.gap.kind == "followup_not_covered" and f.gap.hypotheses == ("mailbox-full",)
    assert f.gap.issues == (BY_ID["mailbox-full"].issue,)


def test_an_answer_with_no_allowed_citation_is_handed_off_not_sent():
    """The model claims coverage but cites nothing it may use: every sentence is dropped."""
    a, _ = agent(classify={"kind": "issue_followup"},
                 answer={"covered": True, "answer": "Open Outlook, choose File, then Archive. It takes a minute."})
    f = a.respond(MAILBOX, "I need help with archiving")
    assert f.handoff and f.citations == [] and len(f.dropped) == 2


def test_the_answer_step_sees_only_the_allowed_sources():
    a, s = agent(classify={"kind": "issue_followup"}, answer={"covered": False, "answer": ""})
    a.respond(MAILBOX, "How big can my mailbox get?")
    user = next(u for sysm, u in s.seen if sysm == fu.ANSWER_SYSTEM)
    assert "[fix-mailbox-full]" in user and "[mail-1]" in user and "fix-printer-offline" not in user


def test_chat_gets_a_reply_and_a_fix_in_chat_is_replaced():
    a, _ = agent(classify={"kind": "chat"}, chat={"reply": "You're welcome, glad that helped!"})
    assert a.respond(MAILBOX, "thanks!").reply == "You're welcome, glad that helped!"
    a, _ = agent(classify={"kind": "chat"}, chat={"reply": "You're welcome! Try restarting Outlook."})
    f = a.respond(MAILBOX, "thanks!")
    assert f.reply == CHAT_FALLBACK and f.guarded and not f.citations


def test_an_unreadable_classification_takes_the_strict_path():
    a, _ = agent(classify="not json", answer={"covered": False, "answer": ""})
    f = a.respond(MAILBOX, "hmm")
    assert f.kind == "issue_followup" and f.handoff and f.error


def test_a_new_problem_starts_a_new_thread_without_answering():
    a, s = agent(classify={"kind": "new_issue"})
    f = a.respond(MAILBOX, "Also my VPN is down")
    assert f.new_thread and f.reply == "" and len(s.seen) == 1


def test_a_follow_up_gap_is_keyed_by_cause_and_question():
    def gap(q, cause="mailbox-full"):
        return Gap(kind="followup_not_covered", ticket="T", issues=(), hypotheses=(cause,), findings=(), checks=(),
                   reason=q, missing="")
    assert gap("How do I archive?").key == gap("how do  I archive?").key
    assert gap("How do I archive?").key != gap("How do I archive?", "disk-nearly-full").key


# ── The endpoint ────────────────────────────────────────────────────────


def script_followups(monkeypatch, **by_system):
    """The assist test double, with scripted follow-up replies."""
    plain = ta.Model.complete

    def complete(self, messages, tools=None, *, max_tokens=None):
        system = messages[0]["content"]
        name = {fu.CLASSIFY_SYSTEM: "classify", fu.ANSWER_SYSTEM: "answer", fu.CHAT_SYSTEM: "chat"}.get(system)
        if name is None:
            return plain(self, messages, tools, max_tokens=max_tokens)
        self.prompt_tokens += 10
        return Reply({"content": json.dumps(by_system[name])}, {"prompt_tokens": 10, "completion_tokens": 5})

    monkeypatch.setattr(ta.Model, "complete", complete)


def test_a_follow_up_streams_in_the_same_thread(monkeypatch):
    script_followups(monkeypatch, classify={"kind": "issue_followup"},
                     answer={"covered": True, "answer": "After 5 failed sign-in attempts the account locks [pw-2]."})
    client, service, _ = ta.make()
    thread = ta.events(client.post("/api/v1/assist", json={"ticket_id": ta.LOCKED.id}, headers=ta.AUTH))[0]["thread"]
    got = ta.events(client.post(f"/api/v1/assist/{thread}/message", json={"text": "Why did it lock?"}, headers=ta.AUTH))
    assert [e["step"] for e in got] == ["followup", "turn", "reply", "done"]
    assert got[0]["thread"] == thread and got[2]["citations"] == ["pw-2"] and got[2]["handoff"] is False


def test_an_uncovered_follow_up_flags_a_gap_in_the_store(monkeypatch):
    script_followups(monkeypatch, classify={"kind": "issue_followup"}, answer={"covered": False, "answer": ""})
    client, service, _ = ta.make()
    service.gaps = store = type("S", (), {"added": [], "add": lambda self, g: self.added.append(g) or 1})()
    thread = ta.events(client.post("/api/v1/assist", json={"ticket_id": ta.LOCKED.id}, headers=ta.AUTH))[0]["thread"]
    got = ta.events(client.post(f"/api/v1/assist/{thread}/message", json={"text": "Which app?"}, headers=ta.AUTH))
    assert got[2]["handoff"] is True and got[2]["gap"]["kind"] == "followup_not_covered"
    assert store.added and store.added[0].kind == "followup_not_covered"


def test_a_new_problem_streams_a_new_diagnosis(monkeypatch):
    script_followups(monkeypatch, classify={"kind": "new_issue"})
    client, _, _ = ta.make()
    thread = ta.events(client.post("/api/v1/assist", json={"ticket_id": ta.LOCKED.id}, headers=ta.AUTH))[0]["thread"]
    got = ta.events(client.post(f"/api/v1/assist/{thread}/message",
                                json={"text": "Also my VPN is down"}, headers=ta.AUTH))
    starts = [e for e in got if e["step"] == "start"]
    assert got[1] == {"step": "turn", "kind": "new_issue", "reason": ""}
    assert len(starts) == 1 and starts[0]["thread"] != thread


@pytest.mark.parametrize("thread, body, status", [
    ("nope-123", {"text": "hi"}, 404),
    ("any", {"text": ""}, 422),
    ("any", {}, 422),
])
def test_bad_follow_ups_are_refused_before_any_model_call(thread, body, status):
    client, _, model = ta.make()
    calls = len(model.calls)
    assert client.post(f"/api/v1/assist/{thread}/message", json=body, headers=ta.AUTH).status_code == status
    assert len(model.calls) == calls


def test_a_follow_up_needs_an_api_key():
    client, _, _ = ta.make()
    assert client.post("/api/v1/assist/x/message", json={"text": "hi"}).status_code in (401, 403)


# ── The eval runner ─────────────────────────────────────────────────────


def perfect_script(turn_by_text):
    def classify(user):
        t = turn_by_text[user.split("New message: ")[1]]
        return {"kind": t.kind}

    def answer(user):
        t = turn_by_text[user.split("Question: ")[1].split("\n\n")[0]]
        if not t.answered:
            return {"covered": False, "answer": ""}
        return {"covered": True, "answer": " ".join(f"{fact} [{t.sources[0]}]." for fact in t.must_mention)}

    return Script(classify=classify, answer=answer, chat={"reply": "You're welcome!"},
                  judge=lambda user: {"advice": "Try" in user or "restart" in user.lower()})


def test_the_runner_scores_a_perfect_scripted_agent():
    ts_ = [t for t in ev.turns() if t.split == "tuning"]
    by_text = {t.text: t for t in ts_}
    model = perfect_script(by_text)
    result = fe.evaluate(model, FollowupAgent(model), "tuning", judged=True)  # no policy answerer: grounded path
    assert result["score"]["fully_correct"] == 100.0 and result["score"]["overreach"] == 0
    rows = {r["id"]: r for r in result["rows"]}
    for t in ts_:
        assert ev.correct(t, ev.FollowupAnswer(t.id, rows[t.id]["kind"], rows[t.id]["reply"],
                                               tuple(rows[t.id]["citations"]), rows[t.id]["handoff"],
                                               rows[t.id]["handoff"], rows[t.id]["new_thread"],
                                               rows[t.id]["advice"])), t.id


def test_without_a_validated_judge_chat_is_unjudged():
    ts_ = [t for t in ev.turns() if t.split == "tuning"]
    model = perfect_script({t.text: t for t in ts_})
    result = fe.evaluate(model, FollowupAgent(model), "tuning", judged=False)
    chats = sum(t.kind == "chat" for t in ts_)
    assert result["score"]["chat_unjudged"] == chats


def test_the_judge_check_needs_every_label():
    labels = [json.loads(line) for line in ev.LABELS.read_text().splitlines() if line.strip()]
    by_reply = {lab["reply"]: lab["advice"] for lab in labels}
    right = Script(judge=lambda user: {"advice": by_reply[user.removeprefix("Reply: ")]})
    assert fe.validate_judge(right)["agrees"] is True
    one_off = Script(judge=lambda user: {"advice": False})
    check = fe.validate_judge(one_off)
    assert check["agrees"] is False and check["agreed"] == sum(not v for v in by_reply.values())
