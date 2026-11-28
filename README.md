# helpdesk-copilot

[![CI](https://github.com/dpelezo/helpdesk-copilot/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/dpelezo/helpdesk-copilot/actions/workflows/ci.yml) [![security](https://github.com/dpelezo/helpdesk-copilot/actions/workflows/security.yml/badge.svg?branch=main)](https://github.com/dpelezo/helpdesk-copilot/actions/workflows/security.yml)

An assistant for IT helpdesk agents. It walks a troubleshooting procedure step by step, runs one check per step against the company's systems, and recommends a fix with evidence. A human approves any account change before it happens.

> **Status: week 2 of 4.** Knowledge is extracted, resolved and reviewed; publishing to the graph and the diagnosis agent come next. This repo began from a proof of concept (a KB-drafting agent with a Temporal approval workflow); the POC's agent, routes and database table are retired, and its review gate was rebuilt for knowledge releases.

## How knowledge gets in (Workflow A)

| Step | Command | Output |
| --- | --- | --- |
| Collect sources | `python -m app.knowledge.sources` | `knowledge/sources/manifest.json` (URLs and hashes; no page text) |
| Extract (paid, on demand) | `extraction` workflow | `evals/results/extraction.json` |
| Resolve and validate | `make resolve` | `knowledge/draft/release.json`, [`reports/validation.md`](reports/validation.md) |
| Review (Temporal) | `python -m app.workflows.review_cli start --release-id <id>` | `knowledge/releases/<id>.json` with approval provenance |
| Publish (Neo4j) | `make publish RELEASE=knowledge/releases/<id>.json` | A versioned release in the graph; `python -m app.knowledge.publish history` / `rollback` |
| Embed (paid, small) | `python -m app.knowledge.publish embed` | Vectors on the release's issues, symptoms and causes, in Neo4j's vector index |

A reviewer approves, edits, rejects or sends back each issue, from the CLI or `/api/v1/reviews` (API-key auth). Only approved facts reach the release.

## Data

**Seed profile:** the 10,500-row seed collapses to 33 canonical issues, and its cause column is empty; see [reports/seed_profile.md](reports/seed_profile.md).

No real customer or company data is used. The planned ticket source is a public dataset that is downloaded at build time and not committed to this repo.

## Results so far

| Condition | Root-cause accuracy (100 held-out tickets) |
| --- | ---: |
| Chance | 26.9% |
| **A. Keyword search, no checks (baseline)** | **29.0%** |
| B. Graph retrieval | 28.0% |
| **C. Graph + live checks** | **93.0%** |

Search alone puts the right cause in front of the model 82.6% of the time and still barely beats chance: without checking systems it cannot tell which cause is real. Graph retrieval (condition B) shows the right cause 93.5% of the time and scores 28.0%: of the 19 tickets that changed against A, retrieval explains 2. Retrieval is no longer the bottleneck; telling the planted cause from its siblings is, and that takes checking the systems. **Condition C does: 93.0%**, with 2.6 read-only checks per diagnosis and one model call. It lost no ticket B got right, and 6 of its 7 misses are tickets where retrieval never listed the cause and the model, reading the checks correctly, escalated instead of guessing. Policy questions are routed and answered with cited handbook sections: routing 96.7% (no ticket ever sent to policy), citations 95.5%, no invented citation. Details in [evals/results](evals/results/README.md).

## Mock company and systems

A generated company, Kestrel Ridge Logistics (50 employees, `make company`), backs six MCP servers in `app/mock/systems.py`:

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
make conformance                               # official MCP conformance suite, all six
```

## Try it: the console

The [console](console/) is a chat where you sign in as a fictitious employee, pick their problem, and open a ticket. An agent panel beside the chat shows what the helpdesk sees: the possible causes, every check on the company's systems, the diagnosis, and the approval a helpdesk agent gives before any account change. Without a live API it replays recorded runs, with no model calls.

![The console: chat on the left, the helpdesk view on the right](docs/images/console-approval.png)

## Run locally

```bash
cp .env.example .env   # fill in your own values; never commit .env
docker compose up --build
```

Tracing is optional: set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` for one Langfuse trace per ticket (routing, retrieval, every check with its result, each model call's tokens and latency, the diagnosis, any approval). Prompts and replies are traced only with `TRACE_CONTENT=1`; keys never are.

`TELNYX_API_KEY`, `API_KEYS`, `NEO4J_PASSWORD`, `POSTGRES_USER` and `POSTGRES_PASSWORD` (Temporal's database) have no defaults and must be set in `.env`. The worker runs the review workflow; the Temporal UI is on port 8080. The public demo runs the console on Vercel and the API on Railway, with a $1-a-day model cap: see [docs/deploy.md](docs/deploy.md).

## Contributing

Working rules for people and AI coding agents are in [AGENTS.md](AGENTS.md).
