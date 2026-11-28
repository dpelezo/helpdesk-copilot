# 0007. Follow-ups answer only from published knowledge

- Status: accepted
- Date: 2026-11-28

## Context

Issue #87. On the live demo, employees kept writing after their answer: "I need help with archiving", "thanks", "also my VPN is down". Each message started a new ticket. Voice (#71) will make this more common.

The owner's rule: the copilot may talk, but it must never give a solution from outside the knowledge factory. A question the knowledge doesn't answer is a gap, handed to a person.

A prompt alone can't hold that rule. On 2026-11-28 an escalated diagnosis drafted a reply that named a cause its checks hadn't shown (#86).

## Decision

Each follow-up is classified as `chat`, `issue_followup`, `policy` or `new_issue`. The model picks the kind and drafts text. **Code decides what the reply may stand on**, as the policy gate does for account changes (ADR 0001):

- **Sources:** a thread may cite its diagnosed cause's fix and runbook (only when the diagnosis was supported), and the handbook. The answer step is shown only these.
- **Grounding:** every sentence of a follow-up answer must cite an allowed source. Sentences that don't are dropped. If none remain, or the model says the sources don't cover the question, the turn is handed off with a fixed reply and a `followup_not_covered` gap goes to the store Workflow A reads.
- **Chat:** a chat reply that cites a source or reads like a fix is replaced by a fixed offer to help. This is a guard behind the prompt. The eval's advice judge, validated against hand labels, is the measure.
- **Unreadable classification** takes the strict path: grounded answer or handoff, never a guess.
- **A new problem** starts a new diagnosis for the same employee.

The eval came first (#88): 46 turns split by issue like the tickets. Its guard metric is **overreach**, meaning uncovered turns that were answered anyway.

## Consequences

- Answers are narrow: the knowledge is one line per fix plus the handbook. Many reasonable questions will be handed off. Those handoffs are the gaps that tell the knowledge factory what to write next.
- Grounding is per sentence and literal. A correct sentence the model forgot to cite is dropped. That's a needless handoff, and the eval counts it.
- No conversation memory beyond the ticket, its diagnosis and the last reply. Multi-turn context is a later change, measured on the same set.
