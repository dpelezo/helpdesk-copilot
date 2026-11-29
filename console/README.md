# Helpdesk console

A chat front end for the copilot. A visitor signs in as a fictitious employee of Kestrel Ridge Logistics, picks the problem that employee has, and chats with the helpdesk. Beside the chat, an agent panel shows what the helpdesk sees: the route, the cited runbooks, the possible causes (kept or struck out), every check on the company's systems with its result, the diagnosis, any knowledge gap, and the approval for an account change.

![Sign-in: people as cards](../docs/images/console-signin.png)

![The approval step, with the check that found the fault open](../docs/images/console-approval.png)

![The helpdesk inbox: a phone ticket waiting for an unlock](../docs/images/console-inbox.png)

## Two modes

- **Live** streams the real copilot through the assist API (`/api/v1/assist`, server-sent events). Account changes stop for a helpdesk agent's approval: the agent confirms identity, then approves, runs a different action, or rejects with a reason.
- **Follow-ups (live):** once a ticket is open, each further message continues the same thread (`/api/v1/assist/{thread}/message`, #87). The copilot chats, answers only from the published fix, runbook and handbook with each source cited, or hands off and flags a gap. A different problem opens a new ticket. The panel lists each follow-up: its kind, the sources it used, any sentences removed for citing nothing, and any handoff.
- **Helpdesk inbox** (`/inbox`, #71): tickets waiting for an agent's approval, from chat or a phone call. Each shows who, what they said, the diagnosis, the evidence (healthy checks collapsed, findings lit), and the approval form. The voice assistant can't verify who is calling, so its account changes always end here. The list refreshes every 5 seconds.
- **Replay** plays a recorded condition C run with no model calls. It is the fallback when the API is not configured, the daily budget is spent, or the API is down. Approving in replay plays the recorded change and sends nothing.

The 12 scenarios are held-out tickets condition C diagnosed correctly, where a check showed the fault (see `app/scenarios.py`). The replay files in `public/replay/` are generated, never hand-edited:

```bash
python -m app.replay   # from the repo root; tests/test_replay.py fails if they are stale
```

## Run locally

```bash
cd console
npm ci
npm run dev            # http://localhost:3000, replay only
```

For live mode, set these in `console/.env.local` (git-ignored) and start the API (`docker compose up`):

| Variable | Purpose |
|---|---|
| `COPILOT_API_URL` | The API's base URL, such as `http://localhost:8000` |
| `COPILOT_API_KEY` | One of the API's `API_KEYS` |
| `NEXT_PUBLIC_TELNYX_ASSISTANT_ID` | Optional (#71): the Telnyx voice assistant's id. When set, the sign-in page offers a call button. It's public by design: the page carries only the id, and Telnyx brokers the call. The assistant needs **Support Unauthenticated Web Calls** turned on |

Both are read only by the server-side route handlers in `app/api/`, which proxy to the API, so the key never reaches the browser.

## Design

- One typeface, Atkinson Hyperlegible, self-hosted from `app/fonts/` (SIL Open Font License, `app/fonts/OFL.txt`), so the build needs no network.
- After dark: a purple-tinged black (`#0C0A12`), violet (`#9B7BFF`, filled `#6A4BEA`) for the helpdesk, the employee's voice and every action, and citrus (`#C6F23A`) spent in one place: a check that found the fault, and the live signal. Coral (`#FF8A7A`) marks reject and errors.
- People are cards: initials, role and site, what they'd say, their department, and whether the fix needs an approval.
- A status dot says whether the live copilot is ready, starting after a deploy, or unavailable.
- Healthy checks stay collapsed; a check that found a problem opens with the fields that show it highlighted (`lib/findings.ts` ports the rules in `app/diagnosis/gaps.py`).
- On narrow screens, the chat and the helpdesk view are tabs.

## Checks

`npm run typecheck` and `npm run build` run in CI (the `console` job in `.github/workflows/ci.yml`).
