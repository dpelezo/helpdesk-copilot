# helpdesk-copilot

[![CI](https://github.com/dpelezo/helpdesk-copilot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/dpelezo/helpdesk-copilot/actions/workflows/ci.yml) [![security](https://github.com/dpelezo/helpdesk-copilot/actions/workflows/security.yml/badge.svg?branch=main)](https://github.com/dpelezo/helpdesk-copilot/actions/workflows/security.yml)

An IT helpdesk copilot that **checks the company's systems before it answers**. It finds the possible causes of a ticket in a reviewed knowledge graph. It confirms one with read-only checks, replies to the employee, and asks a human to approve any account change.

**[Try the live demo →](https://console-chi-swart.vercel.app)** Sign in as a fictitious employee with a real fault planted in mock systems, and watch the helpdesk's view beside the chat.

![The console: a locked account, the check that found it, and the agent's approval](docs/images/console-demo.gif)

## Results

Root-cause accuracy on 100 held-out tickets that were never used for tuning. Same model (`zai-org/GLM-5.2`), same tickets, same scorer:

| Condition | What the model gets | Root-cause accuracy |
| --- | --- | ---: |
| Chance | | 26.9% |
| A. Keyword search (baseline) | Search over causes and handbook, one call | 29.0% |
| B. Graph retrieval | The right cause is listed 93.5% of the time, one call | 28.0% |
| **C. Graph + live checks** | **B, then 2.6 read-only checks per ticket on average, one decision call** | **93.0%** |

**Why:** retrieval finds the cause, but only checking the systems tells it apart from its siblings. B lists the right cause more often than A and scores no better. C reads the checks, and 6 of its 7 misses are tickets where retrieval never listed the cause, so it escalated instead of guessing.

| Also measured (held-out) | Result |
| --- | ---: |
| Routing: broken thing or policy question (122 items) | **96.7%**, no ticket ever sent to policy |
| Policy answers citing the right handbook sections | **95.5%**, no invented citation |
| Follow-up turns answered correctly (31) | **96.8%** |
| Follow-ups answered beyond the published knowledge | **0** |

Every run, every miss, and its cost: [evals/results](evals/results/README.md).

## How it works

Two workflows with one boundary between them (ADR 0001): **A writes knowledge and never touches a system; B uses knowledge and never writes it.**

**Workflow A: knowledge factory** (Temporal). Vendor documentation becomes a reviewed, versioned graph.

```mermaid
graph LR
    S[Sources<br/>URLs and hashes] --> X[Extract<br/>causes and fixes, with evidence spans]
    X --> R[Resolve and validate<br/>dedupe, map to tools]
    R --> V{Human review<br/>Temporal workflow}
    V -->|approved facts only| P[Publish<br/>versioned release in Neo4j]
    P --> E[Embed<br/>vector index]
    G[(Gaps from B)] -.-> V
```

**Workflow B: diagnosis** (LangGraph, checkpointed in Postgres). This diagram is drawn from the compiled graph (`graph.get_graph().draw_mermaid()`):

```mermaid
graph TD;
    start([start]) -.-> plan;
    start -.-> flag_gap;
    plan -.-> check;
    plan -.-> decide;
    check -.-> plan;
    check -.-> decide;
    decide -.-> check;
    decide -.-> flag_gap;
    flag_gap -.-> approve;
    flag_gap -.-> done([end]);
    approve -.-> act;
    approve -.-> done;
    act --> done;
```

A request is routed first: something broken goes to diagnosis, a rules question goes to cited handbook answers. Diagnosis retrieves possible causes from the graph. It plans read-only checks (at most 4) through six MCP servers, decides, and flags a knowledge gap when nothing fits. It stops for a human before `act` changes an account. Callers can also phone in: a Telnyx voice assistant runs the same copilot through three webhook tools, and account changes wait in the console's helpdesk inbox ([docs/voice.md](docs/voice.md)). After the answer, follow-up messages stay in the same thread. They're answered only from the published fix, runbook and handbook, and anything those don't cover is handed off as a gap (ADR 0007).

## How it is measured

- **Three conditions, one variable each.** A, B and C share the model, prompt style, tickets and scorer, so only retrieval (A→B) or checks (B→C) differ.
- **Held-out discipline.** Tickets are split by issue: the 10 held-out issues are never seen while tuning. Eval tasks and scorers land in their own PR, before the code they measure. Held-out results are never tuned against, and a reference fix is re-scored on the same outputs.
- **Every miss is explained.** Each results section lists every held-out miss and classifies it: the change, run-to-run variation, retrieval, strict scoring, or a reference gap.
- **Paid runs are on demand only** (`workflow_dispatch`), with a token budget, and the results are read from the job log. The rules are in [AGENTS.md](AGENTS.md).

## Guardrails

- **Checks are read-only.** Only `ActionRunner`, reached only from the graph's `approve` step, can change an account, and only after a human approves it with identity verified.
- **Answers stay inside the knowledge.** Every sentence of a follow-up answer must cite an allowed source, or it's dropped. Uncovered questions are handed off, never answered.
- **An escalated diagnosis never names a cause** in its reply.
- **No secrets or personal data in traces.** Langfuse spans drop personal fields, and a redacting exporter strips keys. Prompts and replies are traced only with `TRACE_CONTENT=1`. The company and its employees are generated.
- **Cost cap.** The live API stops at $1 a day of model spend, kept in Postgres, then falls back to replaying recorded runs.

## Run it

```bash
cp .env.example .env   # fill in your own values; never commit .env
docker compose up --build
cd console && npm ci && npm run dev   # http://localhost:3000; replay mode needs no API
```

`TELNYX_API_KEY`, `API_KEYS`, `NEO4J_PASSWORD`, `POSTGRES_USER` and `POSTGRES_PASSWORD` have no defaults. Tracing is optional: set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` for one trace per ticket. The public demo runs the console on Vercel and the API on Railway, with AuraDB Free: see [docs/deploy.md](docs/deploy.md).

**Workflow A, step by step:**

| Step | Command | Output |
| --- | --- | --- |
| Collect sources | `python -m app.knowledge.sources` | `knowledge/sources/manifest.json` (URLs and hashes; no page text) |
| Extract (paid, on demand) | `extraction` workflow | `evals/results/extraction.json` |
| Resolve and validate | `make resolve` | `knowledge/draft/release.json`, [`reports/validation.md`](reports/validation.md) |
| Review (Temporal) | `python -m app.workflows.review_cli start --release-id <id>` | `knowledge/releases/<id>.json` with approval provenance |
| Publish (Neo4j) | `make publish RELEASE=knowledge/releases/<id>.json` | A versioned release; `python -m app.knowledge.publish history` / `rollback` |
| Embed (paid, small) | `python -m app.knowledge.publish embed` | Vectors in Neo4j's vector index |

**Evals** (on demand from the Actions tab; token use per item from the last run):

| Workflow | Measures | Tokens |
| --- | --- | ---: |
| `baseline`, `graph`, `checks` | Conditions A, B and C on the tickets | 1,172 / 1,319 / 1,488 per ticket |
| `retrieval` | Right cause in the top 5 (no model call) | embeddings only |
| `policy` | Routing and cited policy answers | 70,880 for the held-out run |
| `followups` | Follow-up turns, overreach and the advice judge | about 1,900 per turn |
| `extraction`, `judge-check` | Workflow A recall, and the judge's agreement with labels | see results |

**Mock company and systems.** A generated company, Kestrel Ridge Logistics (50 employees, `make company`), backs six MCP servers in `app/mock/systems.py`. Each eval ticket plants one fault in a copy of it.

| Server | Tools |
| --- | --- |
| identity | `account_status` |
| devices | `device_health`, `installed_software` |
| vpn | `vpn_certificate_status`, `vpn_last_session` |
| status | `service_status`, `printer_status` |
| tickets | `recent_tickets` |
| actions | `unlock_account`, `reset_mfa` (change an account; approval required) |

```bash
python -m app.mock.systems identity            # stdio
python -m app.mock.systems vpn --http --port 8003
make conformance                               # the official MCP conformance suite, all six servers
```

## Decisions

| ADR | Decision |
| --- | --- |
| [0001](docs/adr/0001-two-workflows.md) | Two workflows: knowledge and diagnosis |
| [0002](docs/adr/0002-neo4j.md) | Neo4j as the knowledge store |
| [0003](docs/adr/0003-serverless-model-provider.md) | Telnyx Inference behind an OpenAI-compatible client |
| [0004](docs/adr/0004-temporal-and-langgraph.md) | Temporal for Workflow A, LangGraph for Workflow B |
| [0005](docs/adr/0005-seed-dataset.md) | The seed dataset is raw material, not ground truth |
| [0006](docs/adr/0006-versioned-releases-in-the-graph.md) | Every release is its own subgraph |
| [0007](docs/adr/0007-follow-ups-answer-only-from-published-knowledge.md) | Follow-ups answer only from published knowledge |

## Honest limits

- **The company is a mock.** Faults are planted one at a time in generated systems. Real tickets are messier, and a real fault can have two causes.
- **One run per condition.** Results come from a single run at temperature 0, but reasoning still varies from run to run (see extraction). The A/B/C gaps are far larger than that variation; the small per-issue numbers are not.
- **Extraction recall is 50%.** Public documentation explains about half the causes this company sees, and none of the misdirected ones (a VPN error caused by a locked account). The knowledge factory narrows the search; checks decide.
- **C's misses are retrieval misses.** Vague wording ("unable to login") can link the wrong issues. The model then escalates correctly instead of guessing, but the employee waits for a person. That's issue #72.
- **The knowledge is thin.** One fix line per cause plus the handbook, so many reasonable follow-ups are handed off. Those handoffs are the gaps the next release should cover.

## About

Built by Domingos Pelezo with AI coding agents, under the rules in [AGENTS.md](AGENTS.md). [LinkedIn](https://linkedin.com/in/dpelezo) · dopelezo@gmail.com
