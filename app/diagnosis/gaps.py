"""flag_gap (issue #53, ADR 0001): diagnosis flags knowledge gaps; it never writes knowledge.

Two kinds, strongest first:

- ``unexplained_finding``: a check shows a clear fault, such as ``account_status.mfa_locked =
  true``, and no cause the diagnosis named explains it: it escalated, or named a cause that check
  does not test. The knowledge is missing a cause, or retrieval did not reach it. Keyed by the
  findings alone, so the same fault from tickets linked to different issues is one gap.
- ``no_supported_cause``: the diagnosis ended without a cause and no check showed a clear fault.
  Often a ticket that should escalate anyway; keyed by the issues it was linked to.
- ``followup_not_covered`` (#87): after the diagnosis, the employee asked something the published
  knowledge does not answer, so it was handed off. Keyed by the cause and the question.

A **finding** is a check result field in a clearly unhealthy state, read by fixed rules below,
with no model call. The rules name states, not causes: they do not know the catalog.

Gaps go to a ``GapStore`` that Workflow A reads: the review shows them next to the issues the
tickets were linked to. The same gap from several tickets is counted, not repeated. The store
can only add gaps and read them back; Workflow B has no other way to touch knowledge.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

GapKind = Literal["no_supported_cause", "unexplained_finding", "followup_not_covered"]

# A finding: (tool, field, test). Thresholds are states anyone would call unhealthy.
_RULES: dict[str, list[tuple[str, Any]]] = {
    "account_status": [
        ("locked", lambda v: v is True),
        ("password_expired", lambda v: v is True),
        ("mfa_locked", lambda v: v is True),
        ("mfa_enrolled", lambda v: v is False),
    ],
    "device_health": [
        ("compliant", lambda v: v is False),
        ("disk_free_percent", lambda v: isinstance(v, (int, float)) and v < 10),
        ("cpu_temp_c", lambda v: isinstance(v, (int, float)) and v >= 90),
        ("antivirus_definitions_age_days", lambda v: isinstance(v, int) and v > 7),
    ],
    "vpn_certificate_status": [("expired", lambda v: v is True)],
    "vpn_last_session": [("last_error", lambda v: bool(v))],
}
_LIST_RULES = {  # tools returning a list of records with a status
    "service_status": lambda row: row.get("status") not in (None, "operational"),
    "printer_status": lambda row: row.get("status") not in (None, "online"),
}


def findings(checks: list[dict[str, Any]]) -> list[str]:
    """Clear faults in the check results, as ``tool.field = value`` strings, in check order."""
    out: list[str] = []
    for check in checks:
        tool, result = check.get("tool"), check.get("result")
        if isinstance(result, dict) and "error" not in result:
            for name, test in _RULES.get(tool, []):
                if name in result and test(result[name]):
                    out.append(f"{tool}.{name} = {json.dumps(result[name])}")
        elif isinstance(result, list) and tool in _LIST_RULES:
            for row in result:
                if isinstance(row, dict) and _LIST_RULES[tool](row):
                    label = row.get("name") or row.get("id")
                    out.append(f"{tool}.{label} = {json.dumps(row.get('status'))}")
    return out


@dataclass(frozen=True)
class Gap:
    kind: GapKind
    ticket: str
    issues: tuple[str, ...]  # the issues retrieval linked the ticket to
    hypotheses: tuple[str, ...]
    findings: tuple[str, ...]  # for unexplained_finding: the findings no named cause explains
    checks: tuple[str, ...]  # the checks that ran
    reason: str  # the model's own words for why it stopped
    missing: str  # what was missing, in plain words

    @property
    def key(self) -> str:
        """The same gap from several tickets: the same findings, or with none, the same linked issues."""
        if self.kind == "followup_not_covered":  # the same question about the same cause
            basis = [*self.hypotheses, " ".join(self.reason.lower().split())]
        else:
            basis = sorted(self.findings) if self.kind == "unexplained_finding" else sorted(self.issues)
        return hashlib.sha256(json.dumps([self.kind, basis]).encode()).hexdigest()[:16]


def detect(ticket: str, issues: list[str], hypotheses: list[dict[str, Any]], checks: list[dict[str, Any]],
           outcome: dict[str, Any]) -> Gap | None:
    """The gap a finished diagnosis shows, if any. Invalid replies and model errors are not gaps."""
    stop, cause = outcome.get("stop"), outcome.get("cause")
    found = findings(checks)
    common = {"ticket": ticket, "issues": tuple(issues), "hypotheses": tuple(h["cause"] for h in hypotheses),
              "checks": tuple(c["tool"] for c in checks), "reason": outcome.get("reason") or ""}
    if stop in ("escalated", "budget", "no_hypotheses"):
        if found:
            return Gap(kind="unexplained_finding", findings=tuple(found),
                       missing=f"No listed cause explains {', '.join(found)}.", **common)
        return Gap(kind="no_supported_cause", findings=(), **common,
                   missing="No listed cause fits the ticket, and no check showed a clear fault.")
    if stop == "supported":
        tested = next((set(h["checks"]) for h in hypotheses if h["cause"] == cause), set())
        unexplained = [f for f in found if f.split(".", 1)[0] not in tested]
        if unexplained:
            return Gap(kind="unexplained_finding", findings=tuple(unexplained),
                       missing=f"{cause} was named, but it does not explain {', '.join(unexplained)}.", **common)
    return None


# ── Stores ─────────────────────────────────────────────────────────────


@dataclass
class GapSummary:
    """One gap as the reviewer sees it: what, how often, from which tickets."""

    key: str
    kind: GapKind
    findings: list[str]
    issues: list[str]
    missing: str
    count: int
    tickets: list[str] = field(default_factory=list)
    example_reason: str = ""


class GapStore(Protocol):
    def add(self, gap: Gap) -> int: ...  # returns how many tickets now show this gap
    def summaries(self) -> list[GapSummary]: ...


def summarise(gaps: list[Gap]) -> list[GapSummary]:
    by_key: dict[str, GapSummary] = {}
    for g in gaps:
        s = by_key.get(g.key)
        if s is None:
            by_key[g.key] = GapSummary(g.key, g.kind, list(g.findings), list(g.issues), g.missing, 1, [g.ticket],
                                       g.reason)
        elif g.ticket not in s.tickets:
            s.count += 1
            s.tickets.append(g.ticket)
            s.issues += [i for i in g.issues if i not in s.issues]
    strength = {"unexplained_finding": 0, "no_supported_cause": 1, "followup_not_covered": 2}
    return sorted(by_key.values(), key=lambda s: (strength[s.kind], -s.count, s.key))


def by_issue(summaries: list[GapSummary]) -> dict[str, list[GapSummary]]:
    """Gaps grouped under each issue the tickets were linked to, for the review."""
    out: dict[str, list[GapSummary]] = {}
    for s in summaries:
        for issue in s.issues or ["(no issue linked)"]:
            out.setdefault(issue, []).append(s)
    return out


class JsonGapStore:
    """Gaps in a JSON Lines file: the eval and local runs. One line per (gap, ticket)."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> list[Gap]:
        if not self.path.exists():
            return []
        rows = [json.loads(line) for line in self.path.read_text().splitlines() if line.strip()]
        return [Gap(**{k: tuple(v) if isinstance(v, list) else v for k, v in r.items()}) for r in rows]

    def add(self, gap: Gap) -> int:
        existing = self._load()
        if not any(g.key == gap.key and g.ticket == gap.ticket for g in existing):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps(asdict(gap)) + "\n")
            existing.append(gap)
        return sum(g.key == gap.key for g in existing)

    def summaries(self) -> list[GapSummary]:
        return summarise(self._load())


class PostgresGapStore:
    """Gaps in Postgres, beside the diagnosis checkpoints (``CHECKPOINT_DB_URL``)."""

    DDL = """
    CREATE TABLE IF NOT EXISTS knowledge_gaps (
        key TEXT NOT NULL, ticket TEXT NOT NULL, gap JSONB NOT NULL,
        flagged_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY (key, ticket)
    )"""

    def __init__(self, url: str):
        from app.db import pool

        self.pool = pool(url, max_size=2)  # a pool, not one connection: it survives idle drops (#68)
        with self.pool.connection() as conn:
            conn.execute(self.DDL)

    def add(self, gap: Gap) -> int:
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO knowledge_gaps (key, ticket, gap) VALUES (%s, %s, %s) "
                         "ON CONFLICT (key, ticket) DO NOTHING", (gap.key, gap.ticket, json.dumps(asdict(gap))))
            return conn.execute("SELECT count(*) FROM knowledge_gaps WHERE key = %s", (gap.key,)).fetchone()[0]

    def summaries(self) -> list[GapSummary]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT gap FROM knowledge_gaps ORDER BY flagged_at, ticket").fetchall()
        return summarise([Gap(**{k: tuple(v) if isinstance(v, list) else v for k, v in r[0].items()})
                          for r in rows])

    def close(self) -> None:
        self.pool.close()


DEFAULT_PATH = Path("data/gaps.jsonl")


def open_store(url: str | None = None, path: Path | None = None) -> GapStore:
    """Postgres when ``CHECKPOINT_DB_URL`` is set (beside the checkpoints), else a local JSON Lines file."""
    import os

    url = url or os.environ.get("CHECKPOINT_DB_URL")
    return PostgresGapStore(url) if url else JsonGapStore(path or DEFAULT_PATH)
