"""Replay files for the console (issue #67): the scenarios, as condition C actually ran them.

Replay mode plays a scenario with **no model calls**, for when the daily cap is spent or the
API is down. Each file is built from the recorded held-out run (``evals/results/checks-
heldout.json``): the ticket's own message, the hypotheses retrieval found, every check with its
recorded result, the decision and its reason, the flagged gap, and the draft reply. The events
have the same shape as the live stream (#66), so the console draws both the same way.

Approval in replay is simulated: the console shows the proposal, and approving plays the
account change as recorded in the catalog, marked as a replay.

    python -m app.replay            # writes console/public/replay/<scenario>.json and cards.json
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from app.diagnosis.gaps import detect
from app.knowledge.catalog_graph import ACTIONS
from app.mock import tickets as ticket_set
from app.mock.company import generate
from app.mock.faults import BY_ID, ISSUES
from app.scenarios import SCENARIOS
from app.tracing import clean

RUN = Path("evals/results/checks-heldout.json")
OUT = Path("console/public/replay")


def events(row: dict[str, Any], ticket: ticket_set.Ticket, run: dict[str, Any]) -> list[dict[str, Any]]:
    hyps = [{"cause": c, "issue": ISSUES[BY_ID[c].issue], "summary": BY_ID[c].summary, "fix": BY_ID[c].fix,
             "checks": sorted(BY_ID[c].reveals), "action": ACTIONS.get(c)} for c in row["hypotheses"]]
    out: list[dict[str, Any]] = [
        {"step": "start", "thread": f"replay-{ticket.id}", "trace_id": row.get("trace_id"), "replay": True,
         "ticket": {"id": ticket.id, "subject": ticket.subject, "message": ticket.message,
                    "employee_id": ticket.employee_id},
         "recorded": {"run": run.get("date"), "model": run.get("model")}},
        {"step": "route", "route": "troubleshoot", "path": "troubleshoot", "confidence": "high",
         "reason": "Recorded condition C runs route every ticket to troubleshooting."},
        {"step": "retrieve", "entry": row["entry"], "issues": row["issues"], "hypotheses": hyps},
    ]
    for check in row["checks"]:
        out.append({"step": "plan", "next_check": check["tool"]})
        out.append({"step": "check", "tool": check["tool"], "arguments": check["arguments"], "ok": check["ok"],
                    "result": clean(check["result"])})
    out.append({"step": "plan", "next_check": None})
    out.append({"step": "decide", "cause": row["predicted"], "stop": row["stop"], "reason": row["reason"],
                "requested_check": None})
    gap = detect(ticket.id, row["issues"], hyps, row["checks"],
                 {"stop": row["stop"], "cause": row["predicted"], "reason": row["reason"]})
    if gap:
        out.append({"step": "gap", "kind": gap.kind, "findings": list(gap.findings), "missing": gap.missing,
                    "count": 1})
    action = ACTIONS.get(row["predicted"]) if row["stop"] == "supported" else None
    proposal = None
    if action:
        proposal = {"tool": action, "employee_id": ticket.employee_id, "cause": row["predicted"],
                    "reason": row["reason"], "evidence": [{"tool": c["tool"], "result": clean(c["result"])}
                                                          for c in row["checks"]],
                    "identity_check": "Verify the employee's identity before approving (handbook pw-4)."}
        out.append({"step": "approval_needed", "proposal": proposal})
    out.append({"step": "done", "kind": "diagnosis", "cause": row["predicted"], "stop": row["stop"],
                "reason": row["reason"], "reply": row["reply"], "fix": BY_ID[row["predicted"]].fix
                if row["predicted"] in BY_ID else None, "sources": [], "checks": len(row["checks"]),
                "awaiting_approval": bool(action), "proposal": proposal, "action": None,
                "gap": {"kind": gap.kind} if gap else None,
                "tokens": row["prompt_tokens"] + row["completion_tokens"],
                "planted": row["expected"], "correct": row["predicted"] == row["expected"]})
    return out


def build(run_path: Path = RUN) -> dict[str, list[dict[str, Any]]]:
    run = json.loads(run_path.read_text())
    rows = {r["ticket"]: r for r in run["runs"]}
    tickets = {t.id: t for t in ticket_set.generate_split("heldout", generate())}
    return {s.ticket: events(rows[s.ticket], tickets[s.ticket], run) for s in SCENARIOS}


def write(out: Path = OUT) -> list[Path]:
    from app.scenarios import cards

    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("HO-*.json"):  # a scenario that was dropped leaves no file behind
        old.unlink()
    company = generate()
    tickets = {t.id: t for t in ticket_set.generate_split("heldout", company)}
    cards_path = out / "cards.json"  # the sign-in screen, when the live API is not connected
    cards_path.write_text(json.dumps(cards(company, tickets), indent=1) + "\n")
    paths = [cards_path]
    for ticket, evs in build().items():
        path = out / f"{ticket}.json"
        path.write_text(json.dumps(evs, indent=1, default=str) + "\n")
        paths.append(path)
    return paths


if __name__ == "__main__":
    print(f"wrote {len(write())} replay files to {OUT}", file=sys.stderr)
