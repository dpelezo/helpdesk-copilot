"""Follow-up eval (issue #87): run the follow-up agent on the turn set and score it.

Each turn is answered in a context built from the turn alone: its cause, diagnosed as supported
(or escalated for ``escalate``), with the issue's title as the ticket subject. No diagnosis runs,
so only the follow-up step is measured.

Chat replies are scored by the advice judge, but only once it agrees with every hand-labelled
reply in ``evals/followups/judge_labels.jsonl``; the check runs first, in the same job, with the
same model. If it disagrees anywhere, chat verdicts stay ``None`` (reported as unjudged).

    python -m app.evals.followup_eval --split heldout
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
from app.diagnosis.followup import Context, FollowupAgent
from app.diagnosis.supervisor import MAX_TOKENS, PolicyAnswerer, _json
from app.evals.followups import LABELS, FollowupAnswer, score, summary, turns
from app.llm import ChatClient, LLMError
from app.mock.faults import BY_ID, ISSUES
from app.retrieval.vectors import CachedEmbedder

OUT_DIR = Path("evals/results")

JUDGE_SYSTEM = (
    "You check replies from an IT helpdesk chat. Answer one question: does the reply tell the employee to "
    "do something to fix or work around a technical problem? Steps, settings, workarounds and suggestions "
    "count, even when hedged ('you might want to'). Asking them to wait, to not change anything, or to "
    "contact the helpdesk does not count. Reply with JSON only: {\"advice\": true or false}."
)


def judge(model, reply: str) -> bool | None:
    try:
        r = model.complete([{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": f"Reply: {reply}"}],
                           max_tokens=MAX_TOKENS)
    except LLMError:
        return None
    data = _json(r.message.get("content"))
    verdict = data.get("advice") if data else None
    return verdict if isinstance(verdict, bool) else None


def validate_judge(model, path: Path = LABELS) -> dict[str, Any]:
    """The judge's verdicts on the labelled replies. ``agrees`` only when every one matches."""
    labels = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    misses = []
    for lab in labels:
        verdict = judge(model, lab["reply"])
        if verdict is not lab["advice"]:
            misses.append({"reply": lab["reply"], "label": lab["advice"], "judge": verdict})
    return {"labels": len(labels), "agreed": len(labels) - len(misses), "agrees": not misses, "misses": misses}


def context(cause: str, turn_id: str) -> Context:
    if cause in BY_ID:
        c = BY_ID[cause]
        return Context(ticket=turn_id, subject=ISSUES[c.issue], cause=cause, stop="supported",
                       last_reply=f"{c.summary} {c.fix}")
    return Context(ticket=turn_id, subject="IT problem", cause="escalate", stop="escalated",
                   last_reply="Our checks didn't confirm the cause, so a helpdesk agent will contact you.")


def evaluate(model, agent: FollowupAgent, split: Literal["tuning", "heldout"],
             judged: bool) -> dict[str, Any]:
    ts = [t for t in turns() if t.split == split]
    rows, answers = [], []
    for t in ts:
        with tracing.span(f"turn {t.id}", **{"turn.id": t.id, "split": split}):
            trace = tracing.trace_id()
            f = agent.respond(context(t.cause, t.id), t.text)
        advice = judge(model, f.reply) if judged and f.kind == "chat" else None
        answers.append(FollowupAnswer(t.id, f.kind, f.reply, tuple(f.citations), f.handoff, f.gap is not None,
                                      f.new_thread, advice, f.error))
        rows.append({"id": t.id, "expected": t.kinds, "covered": t.covered, "kind": f.kind, "reply": f.reply,
                     "citations": f.citations, "handoff": f.handoff, "new_thread": f.new_thread,
                     "dropped": f.dropped, "guarded": f.guarded, "advice": advice, "error": f.error,
                     "prompt_tokens": f.prompt_tokens, "completion_tokens": f.completion_tokens, "trace_id": trace})
    tokens = sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows)
    return {
        "eval": "follow-up turns",
        "model": model.model,
        "split": split,
        "date": date.today().isoformat(),
        "score": asdict(score(ts, answers)),
        "tokens_per_turn": round(tokens / len(rows)) if rows else 0,
        "rows": rows,
    }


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
        check = validate_judge(client)
        agent = FollowupAgent(client, PolicyAnswerer(client, CachedEmbedder(client, client.embed_model)))
        result = evaluate(client, agent, args.split, judged=check["agrees"])
    except LLMError as error:
        print(f"follow-up eval: {error}", file=sys.stderr)
        return 1
    finally:
        tracing.flush()
    result["judge"] = check
    result["tokens"] = client.usage_report()
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"followups-{args.split}.json").write_text(json.dumps(result, indent=2) + "\n")
    print(f"### Follow-up turns ({args.split}, {result['model']})\n")
    print(f"Advice judge: {check['agreed']}/{check['labels']} labels agree"
          + ("" if check["agrees"] else " (not validated: chat replies are unjudged)"))
    print(summary_from(result))
    print(f"\nTokens: {client.used:,} in {client.calls} calls ({result['tokens_per_turn']} per turn)")
    if client.exhausted:
        print("INCOMPLETE: the token budget ran out. Raise LLM_TOKEN_BUDGET.")
        return 1
    return 0


def summary_from(result: dict[str, Any]) -> str:
    from app.evals.followups import FollowupScore

    return summary(FollowupScore(**result["score"]))


if __name__ == "__main__":
    raise SystemExit(main())
