"""Condition C (issue #54): graph retrieval plus live checks.

Condition B's tickets, catalog graph, retrieval and settings, model, token limit and scorer;
the one difference is that the diagnosis loop (#50) runs read-only checks on each ticket's
employee, in the company with that ticket's fault planted, before naming a cause. The policy
gate is off: the eval scores diagnoses and never changes an account.

Besides accuracy it reports checks per diagnosis, how each diagnosis stopped, and whether a
check that reveals the planted cause ran, so a miss can be told apart: the right check never
ran, or it ran and the model misread it.

    NEO4J_URI=bolt://localhost:7687 python -m app.evals.condition_c --split heldout
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from collections import Counter
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any, Literal

from app import tracing
from app.diagnosis import agent as ag
from app.diagnosis.checks import CheckRunner
from app.evals.graph import ENTRY_K, MAX_ISSUES, POLICY_K, GraphRetriever, prepare
from app.evals.score import Prediction, chance_accuracy, score
from app.knowledge.corpus import CAUSE_PREFIX
from app.knowledge.publish import GraphStore, PublishError, connect
from app.llm import ChatClient, LLMError
from app.mock import tickets as ticket_set
from app.mock.company import generate
from app.mock.faults import BY_ID, ESCALATE
from app.retrieval.vectors import CachedEmbedder

OUT_DIR = Path("evals/results")


async def run_ticket(diagnoser: ag.Diagnoser, retriever: GraphRetriever, ticket: ticket_set.Ticket,
                     base) -> dict[str, Any]:
    started = time.perf_counter()
    with tracing.span(f"ticket {ticket.id}", **{"ticket.id": ticket.id, "condition": "C", "split": ticket.split,
                                                 "expected": ticket.answer.cause}) as root:
        trace = tracing.trace_id()
        got = await asyncio.to_thread(retriever.retrieve, f"{ticket.subject}\n{ticket.message}")
        runner = CheckRunner(ticket_set.world_for(ticket, base))
        d = await diagnoser.diagnose({"id": ticket.id, "subject": ticket.subject, "message": ticket.message,
                                      "employee_id": ticket.employee_id}, got.hypotheses, got.policy, runner,
                                     issues=got.issues)
        tracing.set_attrs(root, predicted=d.cause, correct=d.cause == ticket.answer.cause)
    expected = ticket.answer.cause
    ran = [c["tool"] for c in d.checks]
    return {
        "ticket": ticket.id, "expected": expected, "predicted": d.cause, "stop": d.stop, "error": d.error,
        "right_cause_shown": None if expected == ESCALATE else f"{CAUSE_PREFIX}{expected}" in got.shown,
        "revealing_check_ran": None if expected == ESCALATE else bool(set(BY_ID[expected].reveals) & set(ran)),
        "checks": d.checks, "decisions": d.decisions, "reason": d.reason, "reply": d.reply,
        "gap": {"kind": d.gap["kind"], "key": d.gap["key"], "findings": d.gap["findings"]} if d.gap else None,
        "entry": got.entry, "issues": got.issues, "hypotheses": d.hypotheses,
        "prompt_tokens": d.prompt_tokens, "completion_tokens": d.completion_tokens,
        "seconds": round(time.perf_counter() - started, 2),
        "trace_id": trace,
    }


async def evaluate(model, retriever: GraphRetriever, split: Literal["tuning", "heldout"],
                   limit: int | None = None) -> dict[str, Any]:
    base = generate()
    selected = ticket_set.generate_split(split, base)[:limit]
    diagnoser = ag.Diagnoser(model, gate=False)
    runs = [await run_ticket(diagnoser, retriever, t, base) for t in selected]
    result = score(selected, [Prediction(r["ticket"], r["predicted"], r["error"]) for r in runs])
    fault = [r for r in runs if r["expected"] != ESCALATE]
    misses = [r for r in fault if r["predicted"] != r["expected"]]
    return {
        "condition": "C: graph retrieval plus live checks",
        "model": model.model,
        "embedding_model": retriever.model,
        "split": split,
        "date": date.today().isoformat(),
        "settings": {"entry_k": ENTRY_K, "max_issues": MAX_ISSUES, "policy_k": POLICY_K,
                     "check_budget": ag.CHECK_BUDGET, "max_decisions": ag.MAX_DECISIONS},
        "score": asdict(result),
        "chance_accuracy": chance_accuracy(selected),
        "right_cause_shown": _pct(sum(r["right_cause_shown"] for r in fault), len(fault)),
        "revealing_check_ran": _pct(sum(r["revealing_check_ran"] for r in fault), len(fault)),
        "checks_per_diagnosis": round(statistics.fmean(len(r["checks"]) for r in runs), 2),
        "decisions_per_ticket": round(statistics.fmean(r["decisions"] for r in runs), 2),
        "stops": dict(Counter(r["stop"] for r in runs)),
        "misses": {
            "right_check_never_ran": sum(not r["revealing_check_ran"] for r in misses),
            "check_ran_but_misread": sum(bool(r["revealing_check_ran"]) for r in misses),
        },
        "seconds_per_ticket": round(statistics.fmean(r["seconds"] for r in runs), 2),
        "tokens_per_ticket": round(statistics.fmean(r["prompt_tokens"] + r["completion_tokens"] for r in runs)),
        "runs": runs,
    }


def _pct(part: int, whole: int) -> float | None:
    """None when there is nothing to measure (a short traced run of escalate tickets only)."""
    return round(100 * part / whole, 1) if whole else None


def summary(result: dict[str, Any]) -> str:
    s = result["score"]
    lines = [
        f"### {result['condition']} ({result['split']}, {result['model']})",
        "",
        "| Root-cause accuracy | Chance | Right cause shown | Revealing check ran | Checks/diagnosis | "
        "Escalation precision / recall | Invalid | s/ticket | tokens/ticket |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        f"| {s['root_cause_accuracy']}% | {result['chance_accuracy']}% | {result['right_cause_shown']}% | "
        f"{result['revealing_check_ran']}% | {result['checks_per_diagnosis']} | "
        f"{s['escalation_precision']}% / {s['escalation_recall']}% | {s['errors']} | "
        f"{result['seconds_per_ticket']} | {result['tokens_per_ticket']:,} |",
        "",
        f"Stops: {result['stops']}. Misses: {result['misses']}.",
        "",
        "| Issue | Accuracy |",
        "| --- | ---: |",
    ]
    lines += [f"| `{issue}` | {acc}% |" for issue, acc in s["per_issue"].items()]
    return "\n".join(lines)


def main(argv: list[str] | None = None, driver=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--split", choices=["tuning", "heldout"], default="heldout")
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    parser.add_argument("--limit", type=int, help="Only the first N tickets: a cheap traced run, not a score")
    args = parser.parse_args(argv)
    tracing.setup()
    owned = driver is None
    try:
        client = ChatClient.from_env()
        if not client.embed_model:
            raise LLMError("set LLM_EMBED_MODEL")
        embed = CachedEmbedder(client, client.embed_model)
        driver = driver or connect()
        store = GraphStore(driver)
        prepare(store, embed, client.embed_model)
        result = asyncio.run(evaluate(client, GraphRetriever(store, embed, client.embed_model), args.split,
                                      args.limit))
    except (LLMError, PublishError) as error:
        print(f"condition C: {error}", file=sys.stderr)
        return 1
    finally:
        if owned and driver is not None:
            driver.close()
        tracing.flush()
    result["tokens"] = client.usage_report()
    args.out.mkdir(parents=True, exist_ok=True)
    name = f"checks-{args.split}" + (f"-first{args.limit}" if args.limit else "")
    (args.out / f"{name}.json").write_text(json.dumps(result, indent=2, default=str) + "\n")
    print(summary(result))
    print(f"\nTokens: {client.used:,} in {client.calls} calls (chat and embeddings)")
    if client.exhausted:
        print("INCOMPLETE: the token budget ran out, so some tickets were not scored. Raise LLM_TOKEN_BUDGET.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
