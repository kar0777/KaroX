"""Signing in to a remote MCP server, against KaroX's own OAuth server and against others'
ways of describing theirs. The browser is played by a function; only the callback page is a
real port of this computer."""

import asyncio
import json
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from karox6.mcp import signin
from karox6.mcp.connection import McpClientError
from karox6.mcp.http_connection import HttpConnection
from karox6.mcp.oauth import OAuth
from karox6.mcp.signin import SignedIn, SignInError, load_grant, sign_in

URL = "https://tools.test/mcp"


class Site:
    """An MCP server protected by KaroX's OAuth code; ``change`` may alter an answer."""

    def __init__(self, tmp_path, change=lambda request, reply: reply):
        self.oauth = OAuth(tmp_path / "server.json")
        self.change, self.paths, self.forms = change, [], []

    def __call__(self, request):
        self.paths.append(request.url.path)
        headers = {k.lower(): v for k, v in request.headers.items()}
        if self.oauth.handles(request.url.path):
            if request.url.path == "/oauth/token":
                self.forms.append(parse_qs(request.content.decode()))
            target = request.url.raw_path.decode()
            status, head, body = self.oauth.respond(
                request.method, target, headers, request.content
            )
            return self.change(request, httpx.Response(status, headers=head, content=body))
        token = headers.get("authorization", "").removeprefix("Bearer ")
        if not self.oauth.valid_access(token):
            return self.change(
                request, httpx.Response(401, headers=self.oauth.challenge_header(headers))
            )
        rid = json.loads(request.content).get("id")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": {"tools": []}})

    def browser(self, link):
        """Approve on the page, then follow the redirect to the callback."""
        query = urlsplit(link).query
        _, _, page = self.oauth.respond("GET", f"/oauth/authorize?{query}", {}, b"")
        request = re.search(r"name=request_id value='([^']+)'", page.decode())
        form = urlencode({"request_id": request.group(1), "code": self.oauth.pin}).encode()
        _, head, _ = self.oauth.respond("POST", "/oauth/authorize", {}, form)
        get(head["Location"])

    def run(self, home, **more):
        given = {"open_url": self.browser, "transport": httpx.MockTransport(self), **more}
        return asyncio.run(sign_in(URL, home, wait_s=given.pop("wait_s", 10), **given))


def get(url):
    return httpx.get(url.replace("localhost", "127.0.0.1"), timeout=5, trust_env=False)


async def ask(site, home):
    transport = httpx.MockTransport(site)
    auth = SignedIn(home, URL, transport=transport)
    connection = HttpConnection(URL, transport=transport, auth=auth)
    try:
        return await asyncio.gather(*(connection.request("tools/list", {}, 5) for _ in range(3)))
    finally:
        await connection.close()


def test_sign_in_then_requests_then_renewal(tmp_path):
    site, home = Site(tmp_path), tmp_path / "home"
    with pytest.raises(McpClientError, match="/mcp login"):
        asyncio.run(ask(site, home))
    said = []
    site.run(home, say=said.append)
    assert "https://tools.test/oauth/authorize?" in said[0]
    assert asyncio.run(ask(site, home)) == [{"tools": []}] * 3
    saved = b"".join(p.read_bytes() for p in home.iterdir())
    assert load_grant(home, URL)["access_token"].encode() not in saved  # not in plain sight

    first = load_grant(home, URL)
    site.oauth._data["access"].clear()  # the server forgot it, or it ran out
    assert asyncio.run(ask(site, home)) == [{"tools": []}] * 3
    second = load_grant(home, URL)
    assert second["access_token"] != first["access_token"]
    # three calls at once renewed it once: a refresh token works a single time
    assert [f["grant_type"] for f in site.forms] == [["authorization_code"], ["refresh_token"]]
    assert all(f["resource"] == [URL] for f in site.forms)

    signin._save(home, URL, {**second, "expires": time.time() + 5})  # about to run out
    asyncio.run(ask(site, home))
    assert len(site.forms) == 3
    assert load_grant(home, "https://tools.test/other") is None  # a token has one address
    assert signin.forget_grant(home, URL)
    assert load_grant(home, URL) is None


def test_a_server_without_documents_uses_the_usual_addresses(tmp_path):
    def change(request, reply):
        if ".well-known" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(401) if reply.status_code == 401 else reply

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(Site(tmp_path, change))) as c:
            return await signin.discover(c, URL)

    found = asyncio.run(go())
    assert found["token_endpoint"] == "https://tools.test/token"
    assert found["resource"] == URL


def test_documents_of_a_sign_in_server_with_a_path():
    asked = []

    def server(request):
        asked.append(str(request.url))
        if request.url.host == "tools.test":
            if "well-known" in request.url.path:
                about = {"authorization_servers": ["https://login.test/t1"], "resource": URL}
                return httpx.Response(200, json={**about, "scopes_supported": ["a", "b"]})
            return httpx.Response(401, headers={"www-authenticate": 'Bearer scope="read"'})
        if str(request.url) == "https://login.test/t1/.well-known/openid-configuration":
            ends = {f"{n}_endpoint": f"https://login.test/{n}" for n in ("authorization", "token")}
            return httpx.Response(200, json=ends)
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as c:
            return await signin.discover(c, URL)

    found = asyncio.run(go())
    assert found["scope"] == "read"  # what the server asked for, not all there is
    assert "https://login.test/.well-known/oauth-authorization-server/t1" in asked


def altered(**fields):
    """The documents of the site with some fields changed."""

    def change(request, reply):
        if ".well-known" not in request.url.path or reply.status_code != 200:
            return reply
        return httpx.Response(200, json={**reply.json(), **fields})

    return change


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"authorization_endpoint": "file:///C:/x"}, "authorization_endpoint"),
        ({"token_endpoint": "http://tools.test/token"}, "token_endpoint"),
        ({"resource": "https://bank.test/mcp"}, "another address"),
        ({"registration_endpoint": None}, "clientId"),
    ],
)
def test_a_description_that_is_not_to_be_followed(tmp_path, fields, error):
    opened = []
    with pytest.raises(SignInError, match=error):
        Site(tmp_path, altered(**fields)).run(tmp_path / "home", open_url=opened.append)
    assert opened == []


def test_a_client_of_the_config_needs_no_registration(tmp_path):
    site = Site(tmp_path, altered(registration_endpoint=None))
    site.oauth._data["clients"]["mine"] = {"redirect_uris": [], "name": "mine"}
    seen = []

    def browser(link):
        query = parse_qs(urlsplit(link).query)
        seen.append(query)
        site.oauth._data["clients"]["mine"]["redirect_uris"] = query["redirect_uri"]
        site.browser(link)

    site.run(tmp_path / "home", client_spec={"clientId": "mine"}, open_url=browser)
    assert seen[0]["client_id"] == ["mine"]
    assert load_grant(tmp_path / "home", URL)


def test_only_the_answer_with_our_state_counts(tmp_path):
    def browser(link):
        back = parse_qs(urlsplit(link).query)["redirect_uri"][0]
        assert get(f"{back}?code=evil&state=wrong").status_code == 404
        assert get(f"{back}?code=evil").status_code == 404
        assert get(back.replace("/callback", "/")).status_code == 404

    with pytest.raises(SignInError, match="nobody signed in"):
        Site(tmp_path).run(tmp_path / "home", open_url=browser, wait_s=0.5)
    assert load_grant(tmp_path / "home", URL) is None


def test_the_user_says_no(tmp_path):
    def browser(link):
        query = parse_qs(urlsplit(link).query)
        back = f"{query['redirect_uri'][0]}?state={query['state'][0]}"
        page = get(f"{back}&error=access_denied&error_description=<b>no</b>")
        assert "&lt;b&gt;no" in page.text

    with pytest.raises(SignInError, match="no"):
        Site(tmp_path).run(tmp_path / "home", open_url=browser)


@pytest.mark.parametrize(
    ("takes", "asked"),
    [
        (None, "none"),
        (["client_secret_basic", "none"], "none"),
        (["client_secret_basic", "client_secret_post"], "client_secret_basic"),  # Figma, Supabase
        (["private_key_jwt", "client_secret_post"], "client_secret_post"),
        (["private_key_jwt"], "none"),
    ],
)
def test_registers_the_way_the_server_takes(takes, asked):
    sent = []

    def answer(request):
        sent.append(json.loads(request.content))
        return httpx.Response(201, json={"client_id": "c", "client_secret": "s"})

    async def go():
        server = {"registration_endpoint": "https://tools.test/register", "scope": ""}
        if takes is not None:
            server["token_endpoint_auth_methods_supported"] = takes
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await signin._register(client, server, "http://localhost:1/callback")

    party = asyncio.run(go())
    assert sent[0]["token_endpoint_auth_method"] == asked
    assert party["auth_method"] == (None if asked == "none" else asked)


@pytest.mark.parametrize(
    ("wanted", "offers", "scope"),
    [
        (["openid"], ["openid", "offline_access"], "openid offline_access"),
        (["openid", "offline_access"], ["offline_access"], "openid offline_access"),
        (["openid"], None, "openid"),
        ([], ["offline_access"], ""),  # the server chooses the scope itself
    ],
)
def test_asks_for_a_token_that_can_be_renewed(wanted, offers, scope):
    def answer(request):
        if request.url.path == "/mcp":
            return httpx.Response(401)
        if "protected-resource" in request.url.path:
            about = {"resource": URL, "authorization_servers": ["https://tools.test"]}
            return httpx.Response(200, json={**about, "scopes_supported": wanted})
        ends = {f"{n}_endpoint": f"https://tools.test/{n}" for n in ("authorization", "token")}
        return httpx.Response(200, json={**ends, "scopes_supported": offers})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await signin.discover(client, URL)

    assert asyncio.run(go())["scope"] == scope


def test_a_description_is_not_taken_over_plain_http():
    asked = []

    def answer(request):
        asked.append(str(request.url))
        if request.url.path == "/old":
            return httpx.Response(302, headers={"location": "https://tools.test/new"})
        if request.url.path == "/bad":
            return httpx.Response(302, headers={"location": "http://tools.test/new"})
        return httpx.Response(200, json={"x": "y"})

    async def go(path):
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            return await signin._first(client, [f"https://tools.test{path}"], "x")

    assert asyncio.run(go("/old")) == {"x": "y"}
    assert asyncio.run(go("/bad")) is None
    assert "http://tools.test/new" not in asked


def test_no_sign_in_over_plain_http(tmp_path):
    with pytest.raises(SignInError, match="must be https"):
        asyncio.run(sign_in("http://tools.test/mcp", tmp_path))


def test_a_sign_out_during_the_renewal_holds(tmp_path):
    site, home = Site(tmp_path), tmp_path / "home"
    site.run(home)
    site.oauth._data["access"].clear()

    def change(request, reply):
        if request.url.path == "/oauth/token":
            signin.forget_grant(home, URL)
        return reply

    site.change = change
    with pytest.raises(McpClientError):
        asyncio.run(ask(site, home))
    assert load_grant(home, URL) is None


def test_a_token_saved_earlier_does_not_go_over_plain_http(tmp_path):
    url, sent = "http://tools.test/mcp", []

    def site(request):
        sent.append(request.headers.get("authorization"))
        rid = json.loads(request.content).get("id")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": {"tools": []}})

    names = ("access_token", "token_endpoint", "client_id", "resource")
    signin._save(tmp_path, url, dict.fromkeys(names, "secret"))
    assert load_grant(tmp_path, url)

    async def go():
        transport = httpx.MockTransport(site)
        auth = SignedIn(tmp_path, url, transport=transport)
        connection = HttpConnection(url, transport=transport, auth=auth)
        try:
            await connection.request("tools/list", {}, 5)
        finally:
            await connection.close()

    asyncio.run(go())
    assert sent == [None]


@pytest.mark.parametrize(
    ("lasts", "seconds"), [(3600, 3600), ("3600", 3600), ("soon", 0), (None, 0), ([3600], 0)]
)
def test_how_long_a_token_lasts(lasts, seconds):
    reply = httpx.Response(200, json={"access_token": "t", "expires_in": lasts})
    party = {"client_id": "c", "resource": URL, "token_endpoint": "https://tools.test/token"}

    async def grant():
        transport = httpx.MockTransport(lambda request: reply)
        async with httpx.AsyncClient(transport=transport) as client:
            return await signin._token(client, party, {})

    ends = asyncio.run(grant())["expires"]
    # 0: the server did not say, so the token is used until it is refused
    assert ends == 0 if not seconds else abs(ends - time.time() - seconds) < 60
