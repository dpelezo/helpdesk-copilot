"""The voice assistant as code (#71): the definition matches the voice API, and the setup script
creates or updates it without ever showing the key. Telnyx is mocked: no network."""

import json

import httpx
import pytest

from app import voice_setup as vs
from app.api import voice

KEY = "sk-test-not-a-real-key-123"
URL = "https://helpdesk.example.up.railway.app"


def test_the_tools_match_the_voice_api_and_carry_no_key():
    a = vs.render(URL)
    hooks = {t["webhook"]["name"]: t for t in a["tools"] if t["type"] == "webhook"}
    assert set(hooks) == {"identify", "open_ticket", "follow_up"}
    bodies = {"identify": voice.Identify, "open_ticket": voice.Ticket, "follow_up": voice.Followup}
    for name, t in hooks.items():
        w = t["webhook"]
        assert w["url"].startswith(f"{URL}/api/v1/voice/") and w["method"] == "POST"
        assert set(w["body_parameters"]["required"]) == set(bodies[name].model_json_schema()["required"])
        assert w["headers"] == [{"name": "Authorization",
                                 "value": "Bearer {{#integration_secret}}" + vs.SECRET_ID + "{{/integration_secret}}"}]
        assert 1000 <= t["timeout_ms"] <= 60000  # beside "type", where Telnyx applies it
    assert hooks["open_ticket"]["timeout_ms"] == 60000  # a diagnosis can take a while
    assert a["telephony_settings"]["supports_unauthenticated_web_calls"] is True
    assert KEY not in json.dumps(a) and "${" not in json.dumps(a)


def test_the_instructions_keep_the_voice_rules():
    text = vs.render(URL)["instructions"].lower()
    assert "never add technical advice" in text and "can't change accounts" in text
    assert "never ask for a password" in text


def test_only_https_is_accepted():
    with pytest.raises(vs.SetupError):
        vs.render("http://insecure.example")


class Telnyx:
    """A mocked Telnyx API recording every request."""

    def __init__(self, assistants=(), secrets=()):
        self.assistants, self.secrets, self.calls = list(assistants), list(secrets), []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body, request.headers.get("authorization")))
        path = request.url.path.removeprefix("/v2")
        if path == "/integration_secrets" and request.method == "GET":
            return httpx.Response(200, json={"data": self.secrets})
        if path == "/integration_secrets" and request.method == "POST":
            self.secrets.append({"id": "sec-new", "identifier": body["identifier"]})
            return httpx.Response(201, json={"data": {"id": "sec-new"}})
        if path.startswith("/integration_secrets/") and request.method == "DELETE":
            return httpx.Response(204)
        if path == "/ai/assistants" and request.method == "GET":
            return httpx.Response(200, json={"data": self.assistants})
        if path == "/ai/assistants" and request.method == "POST":
            return httpx.Response(200, json={"id": "assistant-new", **body})
        if path.startswith("/ai/assistants/") and request.method == "POST":
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[1]})
        return httpx.Response(404, json={"errors": [{"title": "not found"}]})


def run(monkeypatch, capsys, api, *args):
    monkeypatch.setenv("TELNYX_API_KEY", "telnyx-test-not-a-real-key")
    monkeypatch.setenv("COPILOT_API_KEY", KEY)
    code = vs.main(["--api-url", URL, *args], transport=httpx.MockTransport(api))
    out = capsys.readouterr()
    return code, out.out + out.err


def test_a_first_run_creates_the_secret_and_the_assistant(monkeypatch, capsys):
    api = Telnyx()
    code, out = run(monkeypatch, capsys, api)
    assert code == 0 and "Assistant created: assistant-new" in out and "NEXT_PUBLIC_TELNYX_ASSISTANT_ID=assistant-new" in out
    secret = next(b for m, p, b, _ in api.calls if p == "/v2/integration_secrets" and m == "POST")
    assert secret == {"identifier": vs.SECRET_ID, "type": "bearer", "token": KEY}
    created = next(b for m, p, b, _ in api.calls if p == "/v2/ai/assistants" and m == "POST")
    assert KEY not in json.dumps(created)  # the assistant references the secret, never holds the key
    assert KEY not in out


def test_a_second_run_updates_and_keeps_the_secret(monkeypatch, capsys):
    name = vs.render(URL)["name"]
    api = Telnyx(assistants=[{"id": "assistant-1", "name": name}], secrets=[{"id": "s1", "identifier": vs.SECRET_ID}])
    code, out = run(monkeypatch, capsys, api)
    assert code == 0 and "Assistant updated: assistant-1" in out and "API key in Telnyx: kept" in out
    assert not any(m == "POST" and p == "/v2/integration_secrets" for m, p, _, _ in api.calls)


def test_rotate_replaces_the_secret(monkeypatch, capsys):
    api = Telnyx(secrets=[{"id": "s1", "identifier": vs.SECRET_ID}])
    code, out = run(monkeypatch, capsys, api, "--rotate-secret")
    assert code == 0 and "API key in Telnyx: stored." in out
    assert ("DELETE", "/v2/integration_secrets/s1", None, "Bearer telnyx-test-not-a-real-key") in api.calls


def test_two_assistants_with_the_name_is_an_error(monkeypatch, capsys):
    name = vs.render(URL)["name"]
    api = Telnyx(assistants=[{"id": "a", "name": name}, {"id": "b", "name": name}])
    code, out = run(monkeypatch, capsys, api)
    assert code == 1 and "delete the extras" in out


def test_missing_keys_stop_before_any_call(monkeypatch, capsys):
    monkeypatch.delenv("COPILOT_API_KEY", raising=False)
    monkeypatch.setenv("TELNYX_API_KEY", "x")
    api = Telnyx()
    assert vs.main(["--api-url", URL], transport=httpx.MockTransport(api)) == 1 and api.calls == []


def test_a_telnyx_error_shows_status_and_title_only(monkeypatch, capsys):
    def denied(request):
        return httpx.Response(401, json={"errors": [{"title": "Authentication failed"}]})
    code, out = run(monkeypatch, capsys, denied)
    assert code == 1 and "HTTP 401 Authentication failed" in out and KEY not in out


def test_dry_run_prints_the_assistant_and_calls_nothing(capsys):
    assert vs.main(["--api-url", URL, "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["name"].startswith("Kestrel Ridge helpdesk")


def test_a_transport_error_shows_its_type_only(monkeypatch, capsys):
    def down(request):
        raise httpx.ConnectError(f"cannot reach {request.url} with {request.headers.get('authorization')}")
    code, out = run(monkeypatch, capsys, down)
    assert code == 1 and "could not reach Telnyx (ConnectError)" in out
    assert "telnyx-test-not-a-real-key" not in out and KEY not in out


def test_the_widget_button_says_what_it_does():
    assert vs.render(URL)["widget_settings"]["start_call_text"] == "Call assistant"
