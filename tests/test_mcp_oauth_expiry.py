"""What KaroX's OAuth server gave out ends on time: codes, access and refresh tokens."""

import json
import re
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from tests.mcp_kit import REDIRECT, pkce

from karox6.mcp import oauth as oauth_mod
from karox6.mcp.oauth import ACCESS_TTL_S, CODE_TTL_S, REFRESH_TTL_S, OAuth


class Client:
    """An OAuth client whose server lives by a clock the test sets."""

    def __init__(self, tmp_path, monkeypatch):
        self.now = 1_800_000_000.0
        monkeypatch.setattr(oauth_mod.time, "time", lambda: self.now)
        self.server = OAuth(tmp_path / "oauth.json")
        body = json.dumps({"redirect_uris": [REDIRECT]}).encode()
        _, _, reply = self.server.respond("POST", "/oauth/register", {}, body)
        self.id = json.loads(reply)["client_id"]
        self.verifier, self.challenge = pkce()

    def code(self):
        query = {
            "response_type": "code",
            "client_id": self.id,
            "redirect_uri": REDIRECT,
            "code_challenge": self.challenge,
            "code_challenge_method": "S256",
        }
        _, _, page = self.server.respond("GET", f"/oauth/authorize?{urlencode(query)}", {}, b"")
        request = re.search(r"name=request_id value='([^']+)'", page.decode()).group(1)
        form = urlencode({"request_id": request, "code": self.server.pin}).encode()
        _, head, _ = self.server.respond("POST", "/oauth/authorize", {}, form)
        return parse_qs(urlsplit(head["Location"]).query)["code"][0]

    def token(self, **form):
        body = urlencode({"client_id": self.id, **form}).encode()
        return json.loads(self.server.respond("POST", "/oauth/token", {}, body)[2])

    def redeem(self, code):
        return self.token(grant_type="authorization_code", code=code, code_verifier=self.verifier)


@pytest.fixture
def client(tmp_path, monkeypatch):
    return Client(tmp_path, monkeypatch)


def test_a_code_ends(client):
    used, late = client.code(), client.code()
    client.now += CODE_TTL_S - 1
    assert "access_token" in client.redeem(used)
    client.now += 2
    assert client.redeem(late)["error"] == "invalid_grant"


def test_an_access_token_ends(client):
    token = client.redeem(client.code())["access_token"]
    client.now += ACCESS_TTL_S - 1
    assert client.server.valid_access(token)
    client.now += 2
    assert not client.server.valid_access(token)


def test_a_refresh_token_ends(client):
    first = client.redeem(client.code())["refresh_token"]
    client.now += REFRESH_TTL_S - 1
    second = client.token(grant_type="refresh_token", refresh_token=first)["refresh_token"]
    client.now += REFRESH_TTL_S + 1
    late = client.token(grant_type="refresh_token", refresh_token=second)
    assert late["error"] == "invalid_grant"


def test_what_ended_is_not_kept(client):
    client.redeem(client.code())
    client.now += REFRESH_TTL_S + 1
    client.redeem(client.code())
    saved = json.loads(client.server.state_path.read_text(encoding="utf-8"))
    assert (len(saved["access"]), len(saved["refresh"])) == (1, 1)
