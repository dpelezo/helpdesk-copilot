"""Follow-up turns (issue #87): stay in the conversation, never beyond the knowledge factory.

After the copilot answers a ticket, the employee may keep writing. Each message is one of:

- ``chat``: thanks, greetings, "what happens next". A short conversational reply with no fix.
- ``issue_followup``: a question about the diagnosed issue. Answered **only** from the cause's
  published fix and runbook and the IT handbook, every sentence citing its source; else handed
  off with a ``followup_not_covered`` gap.
- ``policy``: a handbook question unrelated to the issue, answered by the policy answerer.
- ``new_issue``: a different problem: a new diagnosis starts.

The model only picks the kind and drafts text. Code decides what the reply may stand on:

- **Grounding.** Every sentence of a follow-up answer must cite a source the thread may use.
  Sentences that don't are dropped; if none remain (or the model says the knowledge doesn't
  cover it), the turn is handed off and a gap flagged. The model cannot widen its sources.
- **Chat guard.** A chat reply that cites anything or reads like a fix (a fix verb, a settings
  path, a workaround) is replaced by a fixed offer to help with the issue.
- **Unreadable replies** are treated as issue follow-ups: grounded or handed off, never guessed.

Settings were fixed before any eval run: the whole handbook and the cause's fix and runbook are
given to the answer step (about 1,500 tokens); the token limit is the policy answerer's.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

from app import tracing
from app.diagnosis.gaps import Gap
from app.diagnosis.supervisor import MAX_TOKENS, PolicyAnswerer, _json
from app.knowledge.catalog_graph import ACTIONS
from app.knowledge.policy import sections
from app.llm import LLMError
from app.mock.faults import BY_ID

Kind = Literal["chat", "issue_followup", "policy", "new_issue"]
KINDS: tuple[str, ...] = ("chat", "issue_followup", "policy", "new_issue")

HANDOFF_REPLY = ("I don't have published guidance on that, so I've passed your question to a helpdesk agent, "
                 "who will contact you.")
CHAT_FALLBACK = ("I'm here to help with your ticket. If you have a question about the fix, ask me and I'll answer "
                 "from our IT guidance.")

CLASSIFY_SYSTEM = (
    "An employee of Kestrel Ridge Logistics already has an IT ticket with the helpdesk copilot, and has sent "
    "another message. Classify it. chat: thanks, a greeting, frustration, or asking what happens next, with "
    "no question about how to fix something. issue_followup: a question or request about the same problem or "
    "its fix. policy: a question about an IT rule that is not about this problem. new_issue: a different "
    "problem from the ticket. Reply with JSON only: "
    '{"kind": "chat" or "issue_followup" or "policy" or "new_issue", "reason": "<one sentence>"}.'
)

ANSWER_SYSTEM = (
    "You answer an employee's follow-up question about their IT ticket, using only the sources given. "
    "End every sentence with the id of the source it comes from, in brackets, for example [mail-1]. Use the "
    "sources' own words for numbers, limits and rules. Do not add steps, settings, product names or advice "
    "that the sources do not state. If the sources do not answer the question, set covered to false and "
    "leave the answer empty. Reply with JSON only: "
    '{"covered": true or false, "answer": "<one to three sentences, each ending with its [source id]>"}.'
)

CHAT_SYSTEM = (
    "You are the IT helpdesk chat of Kestrel Ridge Logistics, talking with an employee about their open "
    "ticket. Reply warmly in one or two short sentences. Never tell them to do anything to fix a technical "
    "problem, never suggest a workaround, and never name settings, files or tools. If they seem to want "
    "help with the fix, offer to answer their question about it. Reply with JSON only: "
    '{"reply": "<one or two sentences>"}.'
)

_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")
_CITE = re.compile(r"\[([a-z0-9-]+)\]")
# Words that make a chat reply read like a fix. Defense in depth behind the prompt: the eval's
# advice judge is the measure, this guard only catches the obvious.
_FIX = re.compile(
    r"\b(restart|reboot|power[- ]cycle|unplug|plug (it|in)|clear (the|your)|delete|remove|install|reinstall|"
    r"update (your|the|it)|upgrade|reset (your|the|it)|archive|disable|enable|reconnect|connect (to|your)|"
    r"sign out|log out|switch to|hotspot|cache|go to|click|tap on|open (the|your) settings|settings,|"
    r"hold the|press the|try (restarting|turning|clearing|deleting|updating|again|to))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Context:
    """What a follow-up knows about its thread."""

    ticket: str  # ticket id
    subject: str
    cause: str | None  # the diagnosed cause id, "escalate", or None
    stop: str  # the diagnosis's stop: supported, escalated, ...
    last_reply: str = ""  # what the copilot last told the employee

    @property
    def supported(self) -> bool:
        return self.stop == "supported" and self.cause in BY_ID


def knowledge(cause: str | None, supported: bool = True) -> dict[str, str]:
    """The sources a follow-up may cite, with their text: the handbook, and for a supported
    diagnosis its cause's own fix and runbook. Matches the eval's ``knowledge`` (a test checks)."""
    texts = {sid: s.text for sid, s in sections().items()}
    if supported and cause in BY_ID:
        texts[f"fix-{cause}"] = BY_ID[cause].fix
        if cause in ACTIONS:
            texts[f"runbook-{cause}"] = (f"{BY_ID[cause].fix} 1. Verify the employee's identity (handbook pw-4). "
                                         f"2. Run {ACTIONS[cause]} for the employee, after the agent approves.")
    return texts


@dataclass
class Followup:
    kind: str
    reply: str
    citations: list[str] = field(default_factory=list)
    handoff: bool = False
    gap: Gap | None = None
    new_thread: bool = False
    dropped: list[str] = field(default_factory=list)  # draft sentences removed for citing nothing allowed
    guarded: bool = False  # a chat draft replaced for reading like a fix
    reason: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str | None = None


def ground(draft: str, allowed: set[str]) -> tuple[str, list[str], list[str]]:
    """Keep the sentences that cite only allowed sources (at least one). Returns the kept text,
    their citations in order, and the dropped sentences."""
    kept, cites, dropped = [], [], []
    for sentence in (s.strip() for s in _SENTENCE.split(draft or "") if s.strip()):
        ids = _CITE.findall(sentence)
        if ids and all(i in allowed for i in ids):
            kept.append(sentence)
            cites += [i for i in ids if i not in cites]
        else:
            dropped.append(sentence)
    return " ".join(kept), cites, dropped


def reads_like_a_fix(reply: str) -> bool:
    return bool(_CITE.search(reply) or _FIX.search(reply))


class FollowupAgent:
    def __init__(self, model, answerer: PolicyAnswerer | None = None) -> None:
        self.model = model
        self.answerer = answerer

    def _call(self, system: str, user: str) -> tuple[dict[str, Any] | None, dict[str, int], str | None]:
        try:
            reply = self.model.complete([{"role": "system", "content": system}, {"role": "user", "content": user}],
                                        max_tokens=MAX_TOKENS)
        except LLMError as error:
            return None, {"prompt_tokens": 0, "completion_tokens": 0}, str(error)
        usage = {"prompt_tokens": int(reply.usage.get("prompt_tokens") or 0),
                 "completion_tokens": int(reply.usage.get("completion_tokens") or 0)}
        data = _json(reply.message.get("content"))
        error = None if data else ("reply cut off at the token limit" if reply.truncated else "no valid JSON")
        return data, usage, error

    def classify(self, ctx: Context, text: str) -> tuple[str, str, dict[str, int], str | None]:
        user = (f"Ticket: {ctx.subject}\nWhat the copilot last said: {ctx.last_reply or '(nothing yet)'}\n\n"
                f"New message: {text}")
        data, usage, error = self._call(CLASSIFY_SYSTEM, user)
        kind = data.get("kind") if data else None
        if kind not in KINDS:  # unreadable: the strictest path, grounded or handed off
            return "issue_followup", "", usage, error or f"no valid kind: {kind!r}"
        return kind, str(data.get("reason") or ""), usage, None

    def respond(self, ctx: Context, text: str) -> Followup:
        with tracing.span("followup", **{"ticket.id": ctx.ticket, "cause": ctx.cause, "stop": ctx.stop}) as span:
            f = self._respond(ctx, text)
            tracing.set_attrs(span, kind=f.kind, handoff=f.handoff, citations=f.citations, dropped=len(f.dropped),
                              guarded=f.guarded, error=f.error, prompt_tokens=f.prompt_tokens,
                              completion_tokens=f.completion_tokens)
            if tracing.content_enabled():
                tracing.set_attrs(span, message=text, reply=f.reply)
            return f

    def _respond(self, ctx: Context, text: str) -> Followup:
        kind, reason, usage, error = self.classify(ctx, text)
        if kind == "new_issue":
            return Followup(kind, "", new_thread=True, reason=reason, error=error, **usage)
        if kind == "chat":
            return self._chat(ctx, text, reason, usage)
        if kind == "policy" and self.answerer is not None:
            a = self.answerer.answer(text)
            tokens = {"prompt_tokens": usage["prompt_tokens"] + a.prompt_tokens,
                      "completion_tokens": usage["completion_tokens"] + a.completion_tokens}
            if a.error or a.unsupported or not a.citations:
                return self._handoff(ctx, text, kind, reason, tokens, a.error)
            return Followup(kind, a.answer, list(a.citations), reason=reason, **tokens)
        return self._answer(ctx, text, kind, reason, usage, error)

    def _chat(self, ctx: Context, text: str, reason: str, usage: dict[str, int]) -> Followup:
        data, more, error = self._call(CHAT_SYSTEM, f"Ticket: {ctx.subject}\n\nEmployee: {text}")
        tokens = {k: usage[k] + more[k] for k in usage}
        draft = str(data.get("reply") or "").strip() if data else ""
        if not draft or reads_like_a_fix(draft):
            return Followup("chat", CHAT_FALLBACK, guarded=bool(draft), reason=reason, error=error, **tokens)
        return Followup("chat", draft, reason=reason, **tokens)

    def _answer(self, ctx: Context, text: str, kind: str, reason: str, usage: dict[str, int],
                error: str | None) -> Followup:
        sources = knowledge(ctx.cause, ctx.supported)
        listing = "\n".join(f"[{sid}] {body}" for sid, body in sources.items())
        diagnosis = (f"{BY_ID[ctx.cause].summary} Fix: {BY_ID[ctx.cause].fix}" if ctx.supported
                     else "Not diagnosed: the ticket was passed to a helpdesk agent.")
        user = (f"Ticket: {ctx.subject}\nDiagnosis: {diagnosis}\n\nQuestion: {text}\n\nSources:\n{listing}")
        data, more, call_error = self._call(ANSWER_SYSTEM, user)
        tokens = {k: usage[k] + more[k] for k in usage}
        draft = str(data.get("answer") or "") if data else ""
        if not data or data.get("covered") is not True or not draft.strip():
            return self._handoff(ctx, text, kind, reason, tokens, call_error or error)
        kept, cites, dropped = ground(draft, set(sources))
        if not kept:
            f = self._handoff(ctx, text, kind, reason, tokens, error)
            f.dropped = dropped
            return f
        return Followup(kind, kept, cites, dropped=dropped, reason=reason, error=error, **tokens)

    @staticmethod
    def _handoff(ctx: Context, text: str, kind: str, reason: str, tokens: dict[str, int],
                 error: str | None) -> Followup:
        issue = BY_ID[ctx.cause].issue if ctx.cause in BY_ID else ""
        gap = Gap(kind="followup_not_covered", ticket=ctx.ticket, issues=(issue,) if issue else (),
                  hypotheses=(ctx.cause,) if ctx.cause else (), findings=(), checks=(), reason=text.strip()[:500],
                  missing=f"No published knowledge answers this follow-up: {text.strip()[:200]}")
        return Followup(kind, HANDOFF_REPLY, handoff=True, gap=gap, reason=reason, error=error, **tokens)
