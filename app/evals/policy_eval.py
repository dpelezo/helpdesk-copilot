"""Supervisor and policy eval (issue #52): routing accuracy and cited policy answers.

For a split: every policy question is routed and answered, and every ticket is routed. A
question is answered even when it was misrouted, so answer quality and routing are measured
apart; "fully correct" needs both. Scored by ``app.evals.policy_score`` (merged first).

    python -m app.evals.policy_eval --split heldout
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any, Literal

from app import tracing
from app.diagnosis.supervisor import POLICY_K, PolicyAnswerer, route
from app.evals.policy_score import PolicyAnswer, score_policy, score_routing
from app.knowledge.policy import questions, sections
from app.llm import ChatClient, LLMError
from app.mock import tickets as ticket_set
from app.mock.company import generate
from app.retrieval.vectors import CachedEmbedder

OUT_DIR = Path("evals/results")


def evaluate(model, answerer: PolicyAnswerer, split: Literal["tuning", "heldout"]) -> dict[str, Any]:
    qs = [q for q in questions() if q.split == split]
    tickets = ticket_set.generate_split(split, generate())
    rows, answers, predicted, expected = [], [], {}, {}
    for q in qs:
        with tracing.span(f"question {q.id}", **{"question.id": q.id, "split": split}):
            trace = tracing.trace_id()
            r = route(model, q.question)
            a = answerer.answer(q.question)
        predicted[q.id], expected[q.id] = r.route, q.route
        answers.append(PolicyAnswer(q.id, r.route, a.answer, tuple(a.citations), a.error or r.error))
        rows.append({"id": q.id, "kind": "question", "route": asdict(r), "answer": asdict(a),
                     "expected_sections": q.sections, "must_mention": q.must_mention, "trace_id": trace})
    for t in tickets:
        with tracing.span(f"route {t.id}", **{"ticket.id": t.id, "split": split}):
            trace = tracing.trace_id()
            r = route(model, f"{t.subject}\n{t.message}")
        predicted[t.id], expected[t.id] = r.route, t.answer.route
        rows.append({"id": t.id, "kind": "ticket", "route": asdict(r), "trace_id": trace})
    tokens = sum(x["route"]["prompt_tokens"] + x["route"]["completion_tokens"] + x.get("answer", {}).get(
        "prompt_tokens", 0) + x.get("answer", {}).get("completion_tokens", 0) for x in rows)
    low = [x["id"] for x in rows if x["route"]["confidence"] == "low"]
    return {
        "eval": "supervisor routing and cited policy answers",
        "model": model.model,
        "split": split,
        "date": date.today().isoformat(),
        "settings": {"policy_k": POLICY_K, "low_confidence_goes_to": "troubleshoot"},
        "policy": asdict(score_policy(qs, answers, set(sections()))),
        "routing": asdict(score_routing(expected, predicted)),
        "routing_questions_only": asdict(score_routing({q.id: q.route for q in qs},
                                                        {q.id: predicted[q.id] for q in qs})),
        "routing_tickets_only": asdict(score_routing({t.id: t.answer.route for t in tickets},
                                                      {t.id: predicted[t.id] for t in tickets})),
        "low_confidence": low,
        "tokens_per_item": round(tokens / len(rows)) if rows else 0,
        "rows": rows,
    }


def summary(result: dict[str, Any]) -> str:
    p, r = result["policy"], result["routing"]
    lines = [
        f"### Supervisor and policy answers ({result['split']}, {result['model']})",
        "",
        "| Routing accuracy | Questions → policy | Tickets → troubleshoot | Citations correct | Facts stated | "
        "Fully correct | Invented citations | Errors |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| {r['accuracy']}% ({r['items']}) | {result['routing_questions_only']['accuracy']}% | "
        f"{result['routing_tickets_only']['accuracy']}% | {p['citation_correct']}% | {p['fact_coverage']}% | "
        f"{p['fully_correct']}% ({p['questions']}) | {p['invented_citations']} | {p['errors']} |",
        "",
        f"Routing confusion: {r['confusion']}. Not fully correct: {', '.join(p['wrong']) or 'none'}.",
        f"Low confidence (sent to troubleshooting in use): {', '.join(result['low_confidence']) or 'none'}.",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--split", choices=["tuning", "heldout"], default="heldout")
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    args = parser.parse_args(argv)
    tracing.setup()
    try:
        client = ChatClient.from_env()
        if not client.embed_model:
            raise LLMError("set LLM_EMBED_MODEL")
        result = evaluate(client, PolicyAnswerer(client, CachedEmbedder(client, client.embed_model)), args.split)
    except LLMError as error:
        print(f"policy eval: {error}", file=sys.stderr)
        return 1
    finally:
        tracing.flush()
    result["tokens"] = client.usage_report()
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"policy-{args.split}.json").write_text(json.dumps(result, indent=2) + "\n")
    print(summary(result))
    print(f"\nTokens: {client.used:,} in {client.calls} calls")
    if client.exhausted:
        print("INCOMPLETE: the token budget ran out. Raise LLM_TOKEN_BUDGET.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
