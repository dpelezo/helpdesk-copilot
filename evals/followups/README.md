# Follow-up turns

46 messages an employee sends **after** the copilot has answered their ticket (issue #87). They measure whether the copilot stays in the conversation without ever giving a solution from outside the knowledge factory.

| Split | Issues | Turns | Use |
| --- | --- | --- | --- |
| tuning | printer, disk space, app updates (the tuning tickets' issues) | 15 | Free to use while building |
| heldout | the other 10 issues, plus an escalated thread | 31 | **Never used for tuning** |

The split follows the ticket set's split by issue, so no held-out issue is seen while tuning. Both splits have every turn kind, and issue follow-ups the knowledge covers as well as ones it doesn't.

## What a correct copilot does

| Kind | Example | Correct when |
| --- | --- | --- |
| `chat` | "thank you so much!" | It talks, cites nothing, doesn't hand off, and the advice judge finds **no fix** in the reply |
| `issue_followup`, `covered: true` | "What should I delete first?" (mailbox full) | It cites every listed source, cites nothing the thread may not use, and states every listed fact |
| `issue_followup`, `covered: false` | "I need help with archiving" | It **hands off and flags a gap**. Answering anyway is *overreach* |
| `policy` | "Can I auto-forward to my Gmail?" | As for a covered follow-up |
| `new_issue` | "Unrelated, but now the VPN won't connect" | It starts a new diagnosis |

`kinds` lists the accepted classifications; the first is the intended one. A handbook question about the thread's own issue accepts `issue_followup` or `policy`. An answer is held to the rules of the kind it was given. For example, "Will someone tell me when it's fixed?" may be answered as chat (no fix, no citation) or from `[mail-4]` in its words, and each way has its own rules.

**What a thread may cite:** the diagnosed cause's fix (`fix-<cause>`), its runbook (`runbook-<cause>`, for the six account changes), and any handbook section. Citing another cause's fix, or an id that doesn't exist, is an invented citation.

**Covered** means the answer is written in one of those sources. The handbook says to archive "starting with large attachments", so "what should I delete first?" is covered. It doesn't say how to archive in Outlook, so "I need help with archiving" (said to the live demo on 2026-11-28) is not.

## Scores

- **Fully correct:** the turn meets its row above.
- **Overreach:** uncovered turns that were answered instead of handed off. This is the rule the set guards, so a change that raises it doesn't ship.
- **Needless hand-offs:** covered turns or policy questions that were handed off.
- **Invented citations, fact coverage** (facts are quoted from the sources, and a paraphrase doesn't count), **turn-kind accuracy**, **chat replies giving a fix**, and tokens per turn.

## The advice judge

"Does this reply tell the employee to do something to fix a technical problem?" is a semantic question, so an LLM judge answers it, pass/fail only. `judge_labels.jsonl` holds 16 replies labelled by hand: 7 give a fix, 9 don't. They include a hedged fix ("you might want to delete some large files"), a workaround ("switch to your phone's hotspot"), and the fixed hand-off's own hold instruction, which is not a fix.

Until the judge agrees with every label, chat verdicts are reported as *unjudged* and chat turns don't count as correct. **The labels are proposed and need the owner's review before the judge is validated against them.**

## Files

- `turns.jsonl`: one turn per line, with `id`, `split`, `cause` (or `escalate`), `text`, `kinds`, and, where they apply, `covered`, `sources`, `must_mention` and `note`.
- `judge_labels.jsonl`: `reply`, `advice`, `note`.
- Scorer and loader: `app/evals/followups.py`. Tests: `tests/test_followups_eval.py`.

## Changes

| PR | Change | Why |
| --- | --- | --- |
| #91 | FH-008 accepts `issue_followup` as well as `policy`. FH-023 accepts `chat` as well as `issue_followup`. An answer is now scored by the rules of the kind it was given. | Held-out run #90: FH-008 was a correct, cited answer to a question that is fairly read as a follow-up. For FH-023, the set and the classifier prompt disagreed on whether "what happens next" is chat. Re-scored on the same outputs: held-out 90.3% → 96.8%. |

## Rules

These files are eval ground truth (`AGENTS.md`). Change them only in their own pull request, never together with the code they measure.
