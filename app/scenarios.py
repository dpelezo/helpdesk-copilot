"""Demo scenarios for the console (issue #67): fictitious employees, each with a real problem planted.

A visitor signs in as one of these employees and describes the problem in their own words. The
mock systems hold the planted fault of the held-out ticket the scenario comes from, so the
checks find real evidence. A card shows the person and a hint in their words; it never names the
cause, which is revealed only after the diagnosis.

Chosen from tickets condition C diagnosed correctly **for the right reason**: in the recorded run,
a check showed the fault (only the mailbox scenario's fault is too subtle for the finding rules).
HO-093, a "VPN error" that is a locked account, was right by elimination in that run (the check
budget went to the VPN checks before ``account_status``, the planner issue #72 targets), so it is
not a scenario until that is fixed. Each uses a different employee; together they cover every
held-out issue, and the misdirection cases (an MFA prompt failing because SSO is down).
"""

from __future__ import annotations

from dataclasses import dataclass

from app.mock.company import Company
from app.mock.tickets import Ticket


@dataclass(frozen=True)
class Scenario:
    ticket: str  # the held-out ticket whose fault is planted
    hint: str  # what the employee would say, never the cause
    approval: bool = False  # the fix changes an account, so the agent panel asks for approval


SCENARIOS: tuple[Scenario, ...] = (
    Scenario("HO-022", "My password stopped working and now I'm locked out.", approval=True),
    Scenario("HO-039", "I can't sign in to anything this morning.", approval=True),
    Scenario("HO-099", "My authenticator keeps rejecting the code.", approval=True),
    Scenario("HO-046", "I think I clicked a bad link, and now I can't sign in.", approval=True),
    Scenario("HO-085", "The MFA prompt isn't working for me."),
    Scenario("HO-027", "The VPN shows an error when I connect."),
    Scenario("HO-002", "My emails are stuck and won't send."),
    Scenario("HO-032", "My laptop has become really slow."),
    Scenario("HO-019", "I can't install the software I need."),
    Scenario("HO-014", "The Wi-Fi keeps dropping out."),
    Scenario("HO-016", "My laptop is getting really hot."),
    Scenario("HO-011", "My antivirus says it's out of date."),
)
BY_TICKET = {s.ticket: s for s in SCENARIOS}


def cards(company: Company, tickets: dict[str, Ticket]) -> list[dict[str, object]]:
    """What the sign-in screen shows: the person, their hint, nothing about the cause."""
    people = {e.id: e for e in company.employees}
    out = []
    for s in SCENARIOS:
        e = people[tickets[s.ticket].employee_id]
        out.append({"scenario": s.ticket, "hint": s.hint, "approval": s.approval,
                    "employee": {"id": e.id, "name": e.name, "title": e.title, "department": e.department,
                                 "site": e.site}})
    return out
