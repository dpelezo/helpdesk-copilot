"""The supervisor and policy answers (issue #52): route each request, answer policy with citations.

Not every request is a fault. The supervisor sends each one down one path:

- ``troubleshoot``: something is not working for this employee, so the diagnosis loop runs
  checks (#50).
- ``policy``: a question about the rules or how to do something, answered from the handbook
  with its section ids cited.

**Low confidence goes to troubleshooting**: a check costs less than a wrong policy answer, and
diagnosis can still escalate. An unreadable reply also goes to troubleshooting in use; the eval
scores it as no route.

Policy answers use only the handbook sections retrieved for the question (vectors, as #30
chose), cite them by id, and use the handbook's own words for numbers and rules. With no
supporting section the answer says so and offers to escalate; it never answers from memory.

Settings were fixed before any run: ``POLICY_K = 3`` sections, the baseline's token limit.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Literal

from app import tracing
from app.knowledge.corpus import POLICY_PREFIX, documents
from app.llm import LLMError
from app.retrieval.vectors import VectorIndex

Route = Literal["troubleshoot", "policy"]
POLICY_K = 3
MAX_TOKENS = 4096

ROUTE_SYSTEM = (
    "You route requests that employees send to the IT helpdesk of Kestrel Ridge Logistics. "
    "Choose troubleshoot when something is not working for the person and needs diagnosing: an error, "
    "a lockout, a device or service that fails. Choose policy when they ask about a rule, what is "
    "allowed, or how a process works, and nothing is broken yet. Reply with JSON only: "
    '{"route": "troubleshoot" or "policy", "confidence": "high" or "low", "reason": "<one sentence>"}.'
)

ANSWER_SYSTEM = (
    "You answer an employee's question about the IT policy of Kestrel Ridge Logistics, using only the "
    "handbook sections given. Cite every section you use by its id, for example [pw-2]. Use the "
    "handbook's own words for numbers, limits and rules. If the sections do not answer the question, "
    "say that the handbook does not cover it and offer to pass it to the helpdesk; never answer from "
    "general knowledge. Reply with JSON only: "
    '{"answer": "<two to four sentences with the citations in brackets>", "citations": ["<section id>", ...]}.'
)

_JSON = re.compile(r"\{.*\}", re.DOTALL)
_ID = re.compile(r"^[a-z]+-\d+$")


def _json(text: str | None) -> dict | None:
    match = _JSON.search(text or "")
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


@dataclass
class Routed:
    route: Route | None  # None when the reply could not be read
    confidence: str | None = None
    reason: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str | None = None

    @property
    def path(self) -> Route:
        """Where the request actually goes: low confidence and unreadable replies go to troubleshooting."""
        return "policy" if self.route == "policy" and self.confidence == "high" else "troubleshoot"


def route(model, text: str) -> Routed:
    with tracing.span("route") as span:
        r = _route(model, text)
        tracing.set_attrs(span, route=r.route or "none", confidence=r.confidence, path=r.path, reason=r.reason,
                          error=r.error)
        return r


def _route(model, text: str) -> Routed:
    messages = [{"role": "system", "content": ROUTE_SYSTEM}, {"role": "user", "content": text}]
    try:
        reply = model.complete(messages, max_tokens=MAX_TOKENS)
    except LLMError as error:
        return Routed(None, error=str(error))
    usage = {"prompt_tokens": int(reply.usage.get("prompt_tokens") or 0),
             "completion_tokens": int(reply.usage.get("completion_tokens") or 0)}
    data = _json(reply.message.get("content"))
    chosen = data.get("route") if data else None
    if chosen not in ("troubleshoot", "policy"):
        error = "reply cut off at the token limit" if reply.truncated else "no valid route in the reply"
        return Routed(None, error=error, **usage)
    confidence = data.get("confidence") if data.get("confidence") in ("high", "low") else "low"
    return Routed(chosen, confidence, str(data.get("reason") or ""), **usage)


@dataclass
class Answer:
    answer: str
    citations: list[str]
    retrieved: list[str]  # section ids shown to the model
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error: str | None = None
    unsupported: bool = field(default=False)  # the model said the handbook does not cover it


class PolicyAnswerer:
    def __init__(self, model, embed) -> None:
        self.model = model
        self.index = VectorIndex([d for d in documents() if d.id.startswith(POLICY_PREFIX)], embed)
        self.text = {d.id: d.text for d in self.index.documents}

    def answer(self, question: str) -> Answer:
        with tracing.span("policy answer") as span:
            a = self._answer(question)
            tracing.set_attrs(span, retrieved=a.retrieved, citations=a.citations, unsupported=a.unsupported,
                              error=a.error)
            if tracing.content_enabled():
                tracing.set_attrs(span, question=question, answer=a.answer)
            return a

    def _answer(self, question: str) -> Answer:
        hits = self.index.search(question, POLICY_K)
        ids = [h.id.removeprefix(POLICY_PREFIX) for h in hits]
        sections = "\n".join(f"[{i}] {self.text[h.id]}" for i, h in zip(ids, hits, strict=True))
        messages = [{"role": "system", "content": ANSWER_SYSTEM},
                    {"role": "user", "content": f"Question: {question}\n\nHandbook sections:\n{sections}"}]
        try:
            reply = self.model.complete(messages, max_tokens=MAX_TOKENS)
        except LLMError as error:
            return Answer("", [], ids, error=str(error))
        usage = {"prompt_tokens": int(reply.usage.get("prompt_tokens") or 0),
                 "completion_tokens": int(reply.usage.get("completion_tokens") or 0)}
        data = _json(reply.message.get("content"))
        if not data or not isinstance(data.get("answer"), str):
            error = "reply cut off at the token limit" if reply.truncated else "no valid answer in the reply"
            return Answer("", [], ids, error=error, **usage)
        text = data["answer"]
        raw = data.get("citations") if isinstance(data.get("citations"), list) else []
        # Citations from the list, plus any written in the text as [pw-2]; ids only, in order, once.
        found = [str(c).strip().strip("[]") for c in raw] + re.findall(r"\[([a-z]+-\d+)\]", text)
        citations = list(dict.fromkeys(c for c in found if _ID.match(c)))
        unsupported = not citations and "does not cover" in text.lower()
        return Answer(text, citations, ids, unsupported=unsupported, **usage)
