"""Create or update the Telnyx voice assistant (issue #71) from ``voice/assistant.json``.

    COPILOT_API_KEY=... python -m app.voice_setup --api-url https://<api>.up.railway.app
    python -m app.voice_setup --api-url https://... --dry-run    # print the assistant, call nothing

- ``TELNYX_API_KEY``: your Telnyx key (the one the copilot already uses for the model).
- ``COPILOT_API_KEY``: one of the API's ``API_KEYS``. It is stored in Telnyx as the integration
  secret ``helpdesk_copilot_api_key``, which the tools' ``Authorization`` header references; it
  never appears in the assistant's configuration, in a prompt, or in this script's output.

Re-running is safe: the assistant is found by name and updated; an existing secret is kept
unless ``--rotate-secret``. Creating the assistant costs nothing; calls are billed per minute.
The script prints only ids and what it did.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

TELNYX = "https://api.telnyx.com/v2"
TEMPLATE = Path("voice/assistant.json")
SECRET_ID = "helpdesk_copilot_api_key"


class SetupError(Exception):
    pass


def render(api_url: str, template: Path = TEMPLATE) -> dict[str, Any]:
    """The assistant with the API's address filled in. Only https: the API key travels in a header."""
    url = api_url.rstrip("/")
    if not url.startswith("https://"):
        raise SetupError("--api-url must start with https://")
    return json.loads(template.read_text().replace("${COPILOT_API_URL}", url))


def _data(r: httpx.Response) -> Any:
    body = r.json()
    return body.get("data", body) if isinstance(body, dict) else body


def _check(r: httpx.Response, what: str) -> httpx.Response:
    if r.is_success:
        return r
    # Telnyx error bodies hold codes and titles, never our secret; still, show only the status and titles.
    try:
        titles = [e.get("title") or e.get("detail") for e in r.json().get("errors", [])]
    except ValueError:
        titles = []
    raise SetupError(f"{what}: HTTP {r.status_code} {'; '.join(t for t in titles if t)}".strip())


def ensure_secret(client: httpx.Client, token: str, rotate: bool = False) -> str:
    """Make sure the API key is stored as the integration secret. Returns what was done."""
    existing = [s for s in _data(_check(client.get("/integration_secrets"), "list secrets"))
                if s.get("identifier") == SECRET_ID]
    if existing and not rotate:
        return "kept"
    for s in existing:
        _check(client.delete(f"/integration_secrets/{s['id']}"), "delete the old secret")
    _check(client.post("/integration_secrets", json={"identifier": SECRET_ID, "type": "bearer", "token": token}),
           "create the secret")
    return "rotated" if existing else "created"


def upsert(client: httpx.Client, assistant: dict[str, Any]) -> tuple[str, str]:
    """Create the assistant, or update the one with the same name. Returns (id, what was done)."""
    found = [a for a in _data(_check(client.get("/ai/assistants"), "list assistants"))
             if a.get("name") == assistant["name"]]
    if len(found) > 1:
        raise SetupError(f"{len(found)} assistants are named {assistant['name']!r}; delete the extras first")
    if found:
        _check(client.post(f"/ai/assistants/{found[0]['id']}", json=assistant), "update the assistant")
        return found[0]["id"], "updated"
    made = _data(_check(client.post("/ai/assistants", json=assistant), "create the assistant"))
    return made["id"], "created"


def main(argv: list[str] | None = None, transport: httpx.BaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api-url", required=True, help="the copilot API's public https address")
    parser.add_argument("--rotate-secret", action="store_true", help="replace the stored API key")
    parser.add_argument("--dry-run", action="store_true", help="print the assistant and call nothing")
    args = parser.parse_args(argv)
    try:
        assistant = render(args.api_url)
        if args.dry_run:
            print(json.dumps(assistant, indent=2))
            return 0
        telnyx_key, api_key = os.environ.get("TELNYX_API_KEY"), os.environ.get("COPILOT_API_KEY")
        if not telnyx_key or not api_key:
            raise SetupError("set TELNYX_API_KEY and COPILOT_API_KEY in the environment")
        with httpx.Client(base_url=TELNYX, headers={"Authorization": f"Bearer {telnyx_key}"}, timeout=30,
                          transport=transport) as client:
            stored = ensure_secret(client, api_key, args.rotate_secret)  # kept, created or rotated
            assistant_id, done = upsert(client, assistant)
    except SetupError as error:  # our own messages: statuses and titles, never a key
        print(f"voice setup: {error}", file=sys.stderr)
        return 1
    except httpx.HTTPError as error:  # a transport error can quote the request: show its type only
        print(f"voice setup: could not reach Telnyx ({type(error).__name__})", file=sys.stderr)
        return 1
    # Fixed sentences, chosen by a test: nothing derived from the key reaches the output.
    if stored == "kept":
        print("API key in Telnyx: kept (pass --rotate-secret to replace it).")
    else:
        print("API key in Telnyx: stored.")
    print(f"Assistant {done}: {assistant_id}")
    print(f"Set NEXT_PUBLIC_TELNYX_ASSISTANT_ID={assistant_id} on Vercel, then redeploy the console.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
