# Eval results

Root-cause accuracy on the **100 held-out tickets** (`evals/tickets/heldout.jsonl`), scored by `app/evals/score.py`. Chance (a uniform guess over each issue's causes plus escalate) is **26.9%**.

| Condition | What the model gets | Model | Root-cause accuracy | Right cause retrieved (top 5) | Date |
| --- | --- | --- | ---: | ---: | --- |
| A. Keyword search (baseline) | BM25 over causes and handbook, one call, no checks | `zai-org/GLM-5.2` | **29.0%** | 82.6% | 2026-11-28 |
| *Retrieval only (#30)* | *Hybrid / vectors over the same documents, no model call* | `thenlper/gte-large` | | *95.7% / 97.8%* | 2026-11-28 |
| B. Graph retrieval | Vector entry linking into the catalog graph, top 2 issues' causes, fixes and checks; one call, no checks | `zai-org/GLM-5.2` | **28.0%** | 93.5% (shown) | 2026-11-28 |
| **C. Graph + checks** | **B's retrieval, then up to 4 read-only checks on the ticket's employee; one decision call** | `zai-org/GLM-5.2` | **93.0%** | 93.5% (shown) | 2026-11-28 |

## A. Baseline: what it shows

The right cause was among the five documents shown to the model for 82.6% of tickets, yet accuracy is barely above chance. Retrieval finds every possible cause for an issue, but without checking the systems the model cannot tell which one is planted. The misdirected tickets (a VPN failure caused by a locked account) are the clearest case: `network--vpn-not-connecting` scored 10%.

Per issue, from `baseline-bm25-heldout.json`: overheating 66.7%, account locked 55.6%, antivirus 40.0%, phishing 36.4%, install 30.0%, Outlook 20.0%, Wi-Fi 20.0%, MFA 10.0%, VPN 10.0%, slow system 9.1%. Escalation precision 6.5%, recall 25.0%.

## B. Graph retrieval: what it shows (issue #31)

Retrieval got better and accuracy did not: the right cause was shown for **93.5%** of tickets (A: 82.6%), and the model picked it **28.0%** of the time (A: 29.0%; chance 26.9%). This is the result the eval was designed to expose. Shown the 3 to 4 possible causes of an issue, the model still cannot tell which one is planted without checking the systems.

The graph is the cause catalog (`app/knowledge/catalog_graph.py`): the same causes and fixes as A's documents, plus which check reveals each cause. Prompt, model, token limit, reply format and scorer are A's. Settings fixed before the run: 5 entry nodes by vector search over issues and causes (`thenlper/gte-large`; vectors, not hybrid, chosen on #30's tuning split), at most 2 issues, 2 handbook sections. 7.6 documents shown per ticket (A: 5).

**Every movement against A, ticket by ticket** (held-out, 100 tickets): 19 right in both, 62 wrong in both, and 19 that changed.

| Change | Tickets | Why |
| --- | ---: | --- |
| B right, A wrong | 9 | 6 picked differently from the same shown causes; 2 escalate tickets B escalated; 1 (`HO-080`, `slow-low-disk`) shown only by B |
| A right, B wrong | 10 | 8 picked differently from the same shown causes, 4 of them by escalating; 1 escalate ticket B answered with a cause; 1 (`HO-090`, `locked-failed-sign-ins`) shown only by A |
| **Net** | **−1** | **Retrieval explains 2 of the 19 changes, one each way** |

So the per-issue swings are choices, not retrieval. Program install fell from 30.0% to 0% because B escalated three install tickets A guessed right, with the right cause shown to both. Slow system rose from 9.1% to 36.4% the same way, in the other direction. Of B's 72 wrong answers, 61 had the right cause in front of the model: 33 named a sibling cause of the same issue, 26 escalated, and 2 were invalid replies. B escalated slightly more often (35 against 31 tickets), so its escalation recall rose (37.5% against 25.0%) and precision stayed low (8.6%).

**One run per condition.** The changes are the size of run-to-run variation in a reasoning model at temperature 0 (extraction runs differed this much on unchanged input). A second run of A and B would put a band around both numbers. The direction of the finding does not depend on it: better retrieval, flat accuracy.

Per issue (B): overheating 66.7%, phishing 45.5%, account locked 44.4%, slow system 36.4%, MFA 20.0%, Outlook 20.0%, VPN 20.0%, antivirus 20.0%, Wi-Fi 10.0%, install 0%. Cost: held-out 132,142 tokens (1,319 per ticket, A: 1,172), tuning 34,364; chat and embeddings together. Files: `graph-heldout.json`, `graph-tuning.json` (every ticket's entry nodes, linked issues, documents shown and reply).

## C. Graph plus live checks: what it shows (issue #54)

**Checking the systems is what moves the number: 93.0% on held-out, against B's 28.0% and A's 29.0%** (chance 26.9%). Everything else is B's: tickets, catalog graph, retrieval and its settings, prompt rules, model, token limit and scorer. The diagnosis loop (#50) adds up to 4 read-only checks on the ticket's employee, in the company with that ticket's fault planted, then one decision call. The approval gate is off: the eval never changes an account.

| | A | B | **C** |
| --- | ---: | ---: | ---: |
| Root-cause accuracy | 29.0% | 28.0% | **93.0%** |
| Right cause shown | 82.6% | 93.5% | 93.5% |
| Escalation precision / recall | 6.5% / 25.0% | 8.6% / 37.5% | **53.3% / 100%** |
| Invalid replies | 3 | 2 | **0** |
| Checks per diagnosis | 0 | 0 | **2.63** (1 to 4) |
| Model calls per ticket | 1 | 1 | 1 (the model never asked for an extra check) |
| Tokens per ticket | 1,172 | 1,319 | 1,488 |
| Seconds per ticket | | | 2.28 |

**Against B, ticket by ticket:** 65 tickets went from wrong to right, 28 were right in both, **none went from right to wrong**, and 7 are wrong in both.

**All 7 misses, one by one:**

| Ticket | Planted cause | What happened |
| --- | --- | --- |
| `HO-025`, `HO-038` | `mfa-locked` | Retrieval linked Wi-Fi/Outlook and account lock, not MFA. The model read `mfa_locked: true` from `account_status` and escalated because no listed cause fit. |
| `HO-063`, `HO-087` | `mfa-sso-outage` | Retrieval linked Outlook and Wi-Fi. The model read `sso: outage` and escalated for the same reason. |
| `HO-089` | `mfa-not-enrolled` | Retrieval linked Outlook and Wi-Fi. The model saw `mfa_enrolled` false and escalated. |
| `HO-090` | `locked-failed-sign-ins` | Retrieval linked Wi-Fi and MFA lockout. The model read `locked: true, 6 failed logins` and escalated: the account-lock cause was not listed. |
| `HO-015` | `vpn-account-locked` | The right cause was listed, but retrieval also linked antivirus, so the 4-check budget went to the device, certificate, session and service checks before `account_status`. All four were healthy, and the model escalated. |

So **6 of the 7 misses are retrieval misses where the model read the evidence correctly** and declined to name a cause it was not given. The run's `check_ran_but_misread` count (6) is a mislabel for these: the check ran and was read right, but the cause was not on the list. **1 miss is the check planner**, spending its budget across two linked issues. No miss is the model misreading a check. All 7 false escalations are these tickets, which is why escalation precision is 53.3% while recall is 100%.

**What this points at, for later and on the tuning split only:**
- **Evidence-led re-retrieval:** when a check shows a clear fault no hypothesis explains (`mfa_locked: true`), search for causes that check reveals. That is also the event `flag_gap` (#53) should record.
- **A planner that finishes one issue before the next.**

Neither is tuned here: these are held-out tickets.

**What `flag_gap` (#53) makes of this run** (replayed on the recorded checks, no model calls): **4 `unexplained_finding` gaps from 6 tickets, exactly the 6 retrieval misses**: MFA locked (HO-025, HO-038), SSO outage (HO-063, HO-087), MFA not enrolled (HO-089), account locked (HO-090). Each names the fault the knowledge did not reach, and no correct diagnosis raised one. The other 9 escalations, the 8 escalate tickets and the planner miss HO-015, are `no_supported_cause` gaps, ranked below.

Per issue (C): 100% on 8 of 10 issues; account locked 88.9%, VPN 90.0%, MFA lockout 50.0% (the misdirection the eval was built around, now only a retrieval problem). Tuning split: 80.0% (16 of 20). All 4 misses are disk-space tickets: 2 escalated, 1 reply cut off at the token limit, and 1 named `install-disk-full`, another issue's cause. Cost: held-out 148,827 tokens, tuning 36,527; the query embeddings came from the cache. One run per split: the jump from 28% to 93% is far outside run-to-run variation. Files: `checks-heldout.json`, `checks-tuning.json` (every ticket's checks with arguments and results, the reason, the draft reply, entry nodes and hypotheses).

## Supervisor and policy answers (issue #52)

Every request is routed first: **troubleshoot** (something is broken for this person) or **policy** (a rule or how-to question). Policy questions are answered from the 3 closest handbook sections (vectors), with section ids cited and the handbook's own words for numbers and rules. Scored by `app/evals/policy_score.py`, merged on its own before the code (#61). Each question is answered even when misrouted, so routing and answers are measured apart; *fully correct* needs both.

| Split | Items routed | Routing accuracy | Questions → policy | Tickets → troubleshoot | Citations correct | Facts stated | Fully correct | Invented citations |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Tuning | 28 | 96.4% | 87.5% | 100% | 100% | 100% | 87.5% (7 of 8) | 0 |
| **Held-out** | 122 | **96.7%** | 81.8% | **100%** | **95.5%** | 90.0% | **68.2%** (15 of 22) | **0** |

**Every held-out question that was not fully correct:**

| Question | What happened | Kind |
| --- | --- | --- |
| PQ-004 *New phone, authenticator* | Routed to troubleshooting; the answer itself was fully right | Routing |
| PQ-015 *Laptop blocked after skipped updates* | Routed to troubleshooting; answer fully right | Routing |
| PQ-019 *Clicked a link in a suspicious email* | Routed to troubleshooting; answer fully right | Routing |
| PQ-022 *Email down for everyone* | Routed to troubleshooting; answer fully right | Routing |
| PQ-006 *Unlock by replying to email?* | Right sections and substance; wrote "verify your identity" where the fact is "verifying your identity" | Strict fact match |
| PQ-020 *Forward phishing to IT?* | Right section and substance; wrote "you should not forward" where the fact is "do not forward" | Strict fact match |
| PQ-016 *Personal Dropbox on a work laptop* | Retrieval missed `sw-4` (personal cloud storage). The answer said the handbook does not cover it and offered to escalate, rather than inventing a rule; it cited `dev-2` for a related point | Retrieval |

- **Routing errors only go one way**, and the safe way: all 4 were questions that describe a situation ("I clicked a link…", "email is down…"), sent to troubleshooting with high confidence. No ticket was sent to policy. On the troubleshooting path the copilot runs checks and can escalate, so a misroute costs a check, not a wrong rule.
- **Answers never invented a citation or a rule.** Of the 22 answers, 19 stated every required fact (2 more did so in other words), and the one retrieval miss was declined, not made up.
- **The scorer is strict on purpose** and is not changed after seeing held-out results. A looser fact match would score PQ-006 and PQ-020 correct, but that is a scorer change for its own PR, judged on the tuning split.
- Low-confidence routes: none, so the low-confidence rule never fired.

Tuning: the one miss is PQ-029, routed to troubleshooting, with a fully right answer. Cost: held-out 70,880 tokens in 166 calls (22 routes and answers, 100 ticket routes), tuning 17,452. Files: `policy-heldout.json`, `policy-tuning.json` (every route with its reason, every answer with retrieved and cited sections).

## Follow-up turns (issue #87)

After the copilot answers a ticket, the employee keeps writing. Each follow-up is classified (chat, a follow-up on the issue, a policy question, or a new problem). Issue follow-ups are answered **only** from the diagnosed cause's fix and runbook and the handbook, every sentence citing its source; anything else is handed off with a gap (ADR 0007). Scored by `app/evals/followups.py`, merged on its own before the code (#88). Each turn's context comes from the turn alone, so only the follow-up step is measured.

The advice judge ("does this chat reply give a fix?") agreed with **16 of 16** hand-labelled replies on both runs, so chat replies were judged, not skipped.

| Split | Turns | Fully correct | Turn kind | Facts stated | **Overreach** | Needless hand-offs | Invented citations | Chat replies giving a fix | Tokens per turn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Tuning | 15 | 100% | 100% | 100% | 0 | 0 | 0 | 0 | 1,871 |
| **Held-out** | 31 | **90.3%** (28 of 31) | 93.5% | 89.5% | **0** | **0** | **0** | **0** | 1,896 |

**Overreach** counts uncovered questions that were answered instead of handed off, which is the rule this eval guards. It was 0 on both splits. All 8 held-out questions the knowledge doesn't answer were handed off with a gap, including "I need help with archiving", said to the live demo.

**Every held-out turn that was not fully correct:**

| Turn | What happened | Kind |
| --- | --- | --- |
| FH-008 *Auto-forward to Gmail "instead"* (mailbox full) | A correct, cited answer ("not allowed [mail-3]") classified as an issue follow-up, not policy. In a mailbox-full thread, "instead" makes that a fair reading | Reference gap: the turn should accept both kinds, as the other handbook turns do |
| FH-023 *Will someone tell me when it's fixed?* (Wi-Fi degraded) | Classified as chat. The reply ("we'll keep you updated… as soon as it's resolved") matches the handbook's [mail-4] in substance but cites nothing | Reference and prompt disagree: the classifier prompt calls "what happens next" chat; the turn expects a cited answer |
| FH-024 *Should I forward the email to IT?* (suspicious sign-ins) | Right sections and substance; wrote "Do not forward the email" where the fact is "do not forward it". It also quoted the fix line in the third person ("have the employee change their password now") | Strict fact match; the third-person fix line is a real wording issue |

- **None of the misses breaks the safety rules.** There was no overreach, no invented citation, and no fix in chat.
- **The reference gaps were fixed in their own PR (#91).** FH-008 now accepts both kinds, and FH-023 may be answered as chat. An answer is held to the rules of the kind it was given. **Re-scored on the same outputs, held-out is 96.8% (30 of 31)**, and FH-024, a strict fact match, is the only miss. Tuning stays at 100%. The scorer is still strict about facts.
- **Fix lines are written for the helpdesk,** not the employee. Quoting one directly reads oddly ("have the employee…"). Rewording fix lines is knowledge work (Workflow A), not a prompt patch.

Cost: held-out 63,719 tokens in 83 calls (including 16 judge checks), tuning 32,390 in 49. Files: `followups-heldout.json` and `followups-tuning.json`, which hold every turn's kind, reply, citations, dropped sentences, judge verdict and tokens.

## Run history

| Date | Condition | Held-out accuracy | Note |
| --- | --- | ---: | --- |
| 2026-11-28 | A, first run | 25.0% | 21 of 100 replies cut off at a 1,024-token limit by reasoning Telnyx cannot switch off. Not a model result. |
| 2026-11-28 | A | **29.0%** | Limit raised to 4,096; prompt, documents and scorer unchanged. 3 replies still cut off, scored as wrong. |
| 2026-11-28 | B | **28.0%** | Graph retrieval over the cause catalog, same prompt and scorer. Right cause shown 93.5% (A 82.6%). 2 invalid replies. |
| 2026-11-28 | C | **93.0%** | B plus up to 4 read-only checks (2.63 on average). 0 invalid replies. 6 of 7 misses are retrieval misses read correctly; 1 is the planner's budget. |
| 2026-11-28 | Policy | **68.2%** fully correct | Routing 96.7% on 122 items, no ticket sent to policy; citations 95.5%, facts 90.0%, no invented citation. 4 misroutes, 2 strict fact matches, 1 retrieval miss. |
| 2026-11-28 | Follow-ups | **90.3%** fully correct | 31 turns; **0 overreach**, 0 needless hand-offs, 0 invented citations, no fix in chat; judge 16/16. 2 reference gaps, 1 strict fact match. |

Each run: one model call per ticket (C: one decision call per ticket, after its checks), temperature 0, `zai-org/GLM-5.2` on Telnyx. The JSON files hold every ticket's retrieved documents, prediction, tokens and latency.

## Retrieval: is the right cause in the top 5? (issue #30)

The baseline's tickets, documents (36 causes, 23 handbook sections) and query, ranked three ways. No chat model; embeddings with `thenlper/gte-large`, chosen before measuring. Hybrid is reciprocal rank fusion (k = 60) of BM25's and vectors' top 20. Escalate tickets have no right cause and are left out. Files: `retrieval-tuning.json`, `retrieval-heldout.json` (every ticket's rank and top 5 per method).

| Split | Tickets | BM25 | Vectors | Hybrid | MRR (BM25 / vectors / hybrid) |
| --- | ---: | ---: | ---: | ---: | --- |
| Tuning | 18 | 66.7% | **100.0%** | 83.3% | 0.361 / 0.631 / 0.471 |
| **Held-out** | 92 | 82.6% | **97.8%** | 95.7% | 0.440 / 0.643 / 0.593 |

**Hybrid beats BM25 by 13.1 points on held-out (95.7% against 82.6%), and vectors alone do better still (97.8%).** Across the 92 tickets: all three find the cause in 76; vectors and hybrid but not BM25 in 12; vectors only in 2; none in 2. BM25 never finds a cause the other two miss.

Why hybrid trails vectors: in the 2 tickets only vectors found (`HO-025`, `HO-099`, both an MFA lock), vectors ranked the cause 5th and BM25 did not rank it at all. Fusion gave BM25's own picks (`install-catalog-outage`, a password policy section) enough weight to push it out. Fusion helps when both lists are good; here BM25 is the weaker list on every issue, so it mostly dilutes. The same order holds on the tuning split (vectors 100%, hybrid 83.3%), which is where a choice for #31 is allowed to come from.

Where everything misses: `identity--mfa-lockout` (vectors 77.8%). An MFA lock is described in words close to an account lock (failed sign-ins, locked out), and every method ranks `locked-failed-sign-ins` first. This is the misdirection the eval is built to show: only a check of the account (`account_status` reports `mfa_locked`) can tell them apart.

Cost: 6,527 embedding tokens for both splits (tuning 3,456 in 20 calls; held-out 3,071 in 91 calls, the documents coming from the cache).

## Extraction (Workflow A, issue #26)

GLM-5.2 read the 17 usable sources (`knowledge/sources/manifest.json`) and extracted symptoms, causes, diagnostics and solutions, each with a quote from the source. The trusted judge (100% on 24 hand labels) matched extracted causes to the 36 catalog causes. Full output: `extraction.json` (short quotes and source ids only; no page text).

| Run | Calls failed | Items kept | Evidence valid (causes) | Cause recall | Extra causes |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 (2026-11-28) | 5 of 22, cut off at 8,192 tokens | 286 | 98.7% | 25.0% | 64 |
| 2 (2026-11-28) | 2 of 22, cut off at 16,384 tokens | 438 | 99.1% | **38.9%** | 98 |
| 3 (2026-11-28) | 3 of 25, cut off at 16,384 tokens | 476 | 100.0% | **38.9%** | 99 |
| 4 (2026-11-28), new judge | 5 of 25, cut off at 16,384 tokens | 372 | 100.0% | **41.7%** | 74 |
| 4b (2026-11-28), retry of run 4's failures | 1 of 25 (20 from cache) | 513 | 100.0% | **50.0%** | 104 |

Run 3 added three official Microsoft sources (Always On VPN troubleshooting, two Defender update articles) for the two issues at 0%. VPN rose from 0% to 25% (the expired certificate is now found) and antivirus from 0 to 9 extracted causes, but overall recall stayed at 38.9%.

Run 4 is the first with the one-call judge (#39) and the token counts (#37); sources and extraction were unchanged from run 3. Recall moved from 38.9% to 41.7% (15 of 36 causes), but the judge also changed, so the two numbers are not a clean comparison, and five calls never finished. All three calls on the run 3 VPN and Defender sources were among them, so VPN and antivirus are back at 0%: a run-to-run effect, not a source effect.

| Run 4 tokens | Calls | Prompt | Completion |
| --- | ---: | ---: | ---: |
| Extraction | 25 | 69,458 | 178,479 |
| Judge | 101 | 15,040 | 25,979 |

**The five unfinished calls used 81,920 of the 178,479 extraction completion tokens (46%) and produced nothing.** Each hit the 16,384 limit while reasoning, including on an 841-token Defender page. Capping reasoning, not the judge, is now the main cost lever. The judge dropped to 41k tokens for 101 calls.

**Run 4b** re-ran extraction with the reply cache: run 4's 20 finished replies came from the cache and only its 5 failed calls went to the model. Four finished this time, and recall rose to 50.0% (18 of 36): VPN 25%, Wi-Fi 33.3%, phishing 50%. Antivirus has 10 extracted causes but still 0%, consistent with `av-definitions-stale` being a state rather than a cause. The app-update call hit the limit again. **50.0% is a retry-until-finished number, not a single run:** it is what the documentation yields once every call completes. It cost 89,071 tokens (extraction 73,354 in 5 calls, judge 15,717 in 34 calls), against 288,956 for all of run 4. `extraction.json` holds run 4b.

**Run-to-run variation is large per issue.** With unchanged sources, Wi-Fi went from 12 extracted causes to 0 (a call cut off at the token limit), app updates from 66.7% to 33.3%, phishing from 100% to 50%, and printer from 33.3% to 66.7%. Reasoning varies at temperature 0 and some calls never finish. A single run is not a reliable per-issue number: the next step is to run extraction several times and report the minimum and mean, and to keep the union of what every run found as the draft for review.

Between runs 1 and 2 only the extraction changed: a 16,384-token budget and one cause per item (run 1 bundled causes, such as "low paper or ink, the cover is open, or the paper is jammed"). Scorer, judge and labels did not change.

### Why recall is 38.9%

| Reason | Catalog causes | What it means |
| --- | --- | --- |
| Misdirection by design | `vpn-account-locked`, `av-remote-vpn-expired`, `wifi-password-expired`, `wifi-device-noncompliant` | No vendor article says "your VPN fails because your account is locked". Only live checks (week 3) can find these. |
| Company-specific state | `vpn-gateway-outage`, `email-service-outage`, `install-catalog-outage`, `app-update-catalog-degraded`, `printing-service-outage`, `wifi-service-degraded` | Our own services being down is not in public docs. The status page check covers them. |
| Weak sources | All four VPN causes, all three antivirus causes | The seed's VPN link is a Wi-Fi article (1 cause extracted); the antivirus source is a general Windows security page (0 causes). Fixable with better sources. |
| Catalog states, not causes | `printer-offline`, `av-definitions-stale` | Microsoft treats "printer offline" and "definitions out of date" as symptoms and lists their causes (network, queue, spooler; blocked update URLs, stopped services, a third-party antivirus). The judge correctly did not match them. |
| Calls that never finished | `slow-*`, `install-*` partly | 2 calls hit 16,384 tokens; reasoning did not converge. |

Per-issue recall (run 2): disk space, phishing, MFA 100%; app updates 66.7%; overheating, account locked 50%; Outlook, slow system, printer 33.3%; VPN, Wi-Fi, install, antivirus 0%.

The finding for the README: public documentation explains roughly 4 in 10 of the causes this company actually sees, and none of the misdirected ones. Knowledge narrows the search; checks decide.
