# Voice: call the helpdesk

Issue #71. A visitor presses the call button on the demo, says the name on a card and what's wrong. A Telnyx voice assistant runs **the same copilot** as the chat through three webhook tools, and reads back the diagnosis and next step.

```
browser (call button) → Telnyx voice assistant → POST /api/v1/voice/{identify, ticket, followup} → copilot
                                                   (Authorization: Bearer <integration secret>)
```

| Tool | Endpoint | Speaks back |
| --- | --- | --- |
| `identify` | `/api/v1/voice/identify` | "Thanks, Doth. What's going wrong?", or the list of demo people |
| `open_ticket` | `/api/v1/voice/ticket` | The diagnosis and next step, written for speech |
| `follow_up` | `/api/v1/voice/followup` | Follow-ups (#87): chat, cited answers read without source ids, handoffs, or a new ticket |

**The voice bot never changes an account.** It can't verify who is calling (handbook pw-4). When the fix needs an account change, the caller hears that an agent will call back on the directory number, and the approval waits in the console's **[helpdesk inbox](../console/app/inbox/page.tsx)**. The assistant's instructions also forbid technical advice of its own: every fact it says comes from a tool.

The assistant is defined in [`voice/assistant.json`](../voice/assistant.json): instructions, greeting, tools with timeouts and filler lines, and the web-call setting. Change it there and re-run the setup, so the repo stays the source of truth.

## Set it up (once)

You need the API deployed (see [deploy.md](deploy.md)) and its public URL.

1. **Create the assistant from the repo.** On your Mac, from the repo folder:

   ```bash
   export TELNYX_API_KEY=$(pbpaste)        # copy your Telnyx key first; it isn't saved in your shell history
   export COPILOT_API_KEY=$(pbpaste)       # then copy one of the API's API_KEYS (from Railway)
   python -m app.voice_setup --api-url https://helpdesk-copilot-production.up.railway.app
   ```

   The script:
   - stores `COPILOT_API_KEY` as the Telnyx integration secret `helpdesk_copilot_api_key`;
   - creates the assistant, or updates the one with the same name;
   - prints its id, and never prints a key.

   Re-running is safe. `--rotate-secret` replaces the stored key, and `--dry-run` prints the assistant without calling Telnyx.
2. **Turn on the call button.** In Vercel, add `NEXT_PUBLIC_TELNYX_ASSISTANT_ID` with the printed id, then redeploy the console.
   The widget's button reads **Call assistant** (`widget_settings.start_call_text` in `voice/assistant.json`). Change it there and re-run the setup to update it.
3. **Check it in the Telnyx portal** (AI Assistants → *Kestrel Ridge helpdesk*):
   - the three webhook tools show the Railway URL;
   - **Telephony settings → Supports unauthenticated web calls** is on, or the widget can't connect.

   Each tool's play button sends a test request.

**Without the script:** create the assistant in the portal and copy the instructions, greeting and tools from `voice/assistant.json`. Store the API key under **Integration secrets** as `helpdesk_copilot_api_key` (type bearer). Put `Bearer {{#integration_secret}}helpdesk_copilot_api_key{{/integration_secret}}` in each tool's `Authorization` header. Set each tool's timeout as in the file (60 s for `open_ticket`), and turn on unauthenticated web calls.

## Costs

Creating the assistant is free. Each call is billed by Telnyx per minute (the call, speech-to-text and text-to-speech), plus the assistant's own conversation model. The copilot's model calls behind the tools count against the API's **$1-a-day cap**. Over the cap, the tools tell the caller the demo is resting until tomorrow.

## Try a call

1. Open the demo and press the call button. Allow the microphone.
2. Say a name from a card ("Doth Debith") and the problem in your own words ("My password stopped working and now I'm locked out").
3. You should hear the diagnosis and that an agent will call you back. Open **Helpdesk inbox**: the ticket is there, tagged *Phone*. Verify identity and approve.
4. Back on the call, ask a follow-up ("How long does my new password need to be?"). It's answered from the handbook.

## Measured

Scripted transcripts run in CI against the voice API with recorded model replies (`tests/test_voice.py`). They cover:
- name matching, including a misheard name;
- a locked-account call ending with the approval in the inbox;
- spoken follow-ups;
- over budget, an unknown ticket and errors, each spoken rather than a 500.

Real calls through the widget, recorded by the owner:

| Date | Caller (card) | What was said | Heard back | Inbox | Notes |
| --- | --- | --- | --- | --- | --- |
| 2026-11-28 | Doth Debith | A locked account, in the caller's own words | The diagnosis, and that an agent would call back to verify before the unlock | The unlock waited, tagged *Phone*; approved after the call | "The call was smooth." The approval came after hanging up, which is the intended flow: the agent verifies identity by calling back, then approves |
