"""Signing in to a remote MCP server (OAuth 2.1, as the MCP specification describes it).

The server answers 401 and says where its sign-in lives (RFC 9728, RFC 8414). KaroX
registers itself there (RFC 7591) unless the config names a client, opens the browser and
waits on a port of this computer for the answer (authorization code with PKCE). What it gets
is kept like an API key (``credentials.py``), under the server's URL: a token is never sent
to another address. It is renewed when it runs out.

A server that registers nobody needs a client of its own in the config::

    {"url": "https://host/mcp", "oauth": {"clientId": "...", "callbackPort": 8123,
                                          "clientSecret": "${HOST_SECRET}"}}
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import re
import secrets
import time
import webbrowser
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit

import httpx

from karox6.credentials import key_path, load_key, save_key

WAIT_S = 300.0
EARLY_S = 60.0  # renew this long before the token runs out
_LOCAL = ("localhost", "127.0.0.1", "::1")


class SignInError(Exception):
    pass


def _key(url: str) -> str:
    return "mcp-" + hashlib.sha256(url.rstrip("/").encode()).hexdigest()[:20]


def load_grant(home: Path, url: str) -> dict[str, Any] | None:
    try:
        grant = json.loads(load_key(home, _key(url)) or "null")
    except ValueError:
        return None
    needed = ("access_token", "token_endpoint", "client_id", "resource")
    whole = isinstance(grant, dict) and all(isinstance(grant.get(k), str) for k in needed)
    return grant if whole and grant["access_token"] else None


def forget_grant(home: Path, url: str) -> bool:
    path = key_path(home, _key(url))
    found = path.is_file()
    path.unlink(missing_ok=True)
    return found


def _save(home: Path, url: str, grant: dict[str, Any]) -> None:
    save_key(home, json.dumps(grant), _key(url))


class SignedIn(httpx.Auth):
    """Puts the saved token on each request and renews it when it ran out or is refused."""

    def __init__(
        self, home: Path, url: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.home, self.url, self.transport = home, url, transport
        self._lock = asyncio.Lock()

    async def async_auth_flow(
        self, request: httpx.Request
    ) -> AsyncGenerator[httpx.Request, httpx.Response]:
        grant = load_grant(self.home, self.url)
        if grant is None or not _safe(self.url):
            yield request
            return
        if 0 < grant.get("expires", 0) < time.time() + EARLY_S:
            grant = await self._renew(grant) or grant
        request.headers["Authorization"] = f"Bearer {grant['access_token']}"
        response = yield request
        if response.status_code == 401 and (fresh := await self._renew(grant)):
            request.headers["Authorization"] = f"Bearer {fresh['access_token']}"
            yield request

    async def _renew(self, used: dict[str, Any]) -> dict[str, Any] | None:
        async with self._lock:
            saved = load_grant(self.home, self.url)
            if saved and saved["access_token"] != used["access_token"]:
                return saved  # another call, or another KaroX, was faster
            if not used.get("refresh_token"):
                return None
            form = {"grant_type": "refresh_token", "refresh_token": used["refresh_token"]}
            try:
                async with httpx.AsyncClient(timeout=30, transport=self.transport) as client:
                    fresh = await _token(client, used, form)
            except (SignInError, httpx.HTTPError):
                return None
            grant = {**used, **fresh}
            now = load_grant(self.home, self.url)
            if now is None or now["access_token"] != used["access_token"]:
                return now  # signed out, or in again, while the server was answering
            _save(self.home, self.url, grant)
            return grant


async def _token(
    client: httpx.AsyncClient, party: dict[str, Any], form: dict[str, str]
) -> dict[str, Any]:
    """Ask the token endpoint; ``party`` holds its address and who we are to it."""
    data = {**form, "client_id": party["client_id"], "resource": party["resource"]}
    headers = {"Accept": "application/json"}
    if secret := party.get("client_secret"):
        if party.get("auth_method") == "client_secret_post":
            data["client_secret"] = secret
        else:
            pair = f"{quote(party['client_id'], safe='')}:{quote(secret, safe='')}"
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    endpoint = party["token_endpoint"]
    reply = await client.post(endpoint, data=data, headers=headers)
    found = _object(reply)
    token = found.get("access_token")
    if reply.status_code >= 400 or not isinstance(token, str) or not re.fullmatch("[!-~]+", token):
        why = found.get("error_description") or found.get("error") or f"HTTP {reply.status_code}"
        raise SignInError(f"the server gave no token: {str(why)[:200]}")
    lasts = found.get("expires_in")
    seconds = float(lasts) if isinstance(lasts, int | float | str) and _number(lasts) else 0.0
    grant = {"access_token": token, "expires": time.time() + seconds if seconds > 0 else 0}
    if isinstance(found.get("refresh_token"), str):
        grant["refresh_token"] = found["refresh_token"]
    return grant


def _number(value: Any) -> bool:
    return re.fullmatch(r"\d{1,12}(\.\d+)?", str(value)) is not None


def _object(reply: httpx.Response) -> dict[str, Any]:
    try:
        found = reply.json()
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _safe(url: Any) -> bool:
    """An address a browser or a secret may go to: https, or this computer."""
    if not isinstance(url, str) or not re.fullmatch(r"[!-~]+", url):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return bool(parts.hostname) and (
        parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOCAL)
    )


def _well_known(base: str, name: str) -> list[str]:
    """Where RFC 8414 / 9728 documents of ``base`` may be: before its path, or at the root."""
    parts = urlsplit(base)
    root, path = f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")
    return list(dict.fromkeys([f"{root}/.well-known/{name}{path}", f"{root}/.well-known/{name}"]))


async def _first(client: httpx.AsyncClient, urls: list[str], needed: str) -> dict[str, Any] | None:
    for url in urls:
        if not _safe(url):
            continue
        try:
            reply = await client.get(url, headers={"Accept": "application/json"})
            for _ in range(3):
                follow = reply.next_request
                if follow is None or not _safe(str(follow.url)):  # never on to plain http
                    break
                reply = await client.send(follow)
        except httpx.HTTPError:
            continue
        found = _object(reply) if reply.status_code == 200 else {}
        if found.get(needed):
            return found
    return None


async def discover(client: httpx.AsyncClient, url: str) -> dict[str, Any]:
    """The sign-in of the MCP server at ``url``: its endpoints, resource and scope."""
    probe = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    accept = {"Accept": "application/json, text/event-stream"}
    async with client.stream("POST", url, json=probe, headers=accept) as reply:
        said = reply.headers.get("www-authenticate", "")
        if reply.status_code not in (401, 403):
            raise SignInError(f"the server asks for no sign-in (HTTP {reply.status_code})")
    named = re.search(r'resource_metadata="?([^",\s]+)', said)
    scope = re.search(r'\bscope="([^"]+)"', said)
    places = _well_known(url, "oauth-protected-resource")
    about = await _first(
        client, [named.group(1), *places] if named else places, "authorization_servers"
    )
    parts = urlsplit(url)
    issuer = f"{parts.scheme}://{parts.netloc}"
    resource, scopes = url, None
    if about is not None:
        servers = about["authorization_servers"]
        issuer = servers[0] if isinstance(servers, list) else str(servers)
        resource = str(about.get("resource") or url)
        scopes = about.get("scopes_supported")
        if urlsplit(resource).netloc != parts.netloc:  # a page that speaks for another server
            raise SignInError(f"the server's sign-in is for another address: {resource[:200]}")
    if not _safe(issuer):
        raise SignInError(f"not an address to sign in at: {str(issuer)[:200]}")
    documents = [
        *_well_known(issuer, "oauth-authorization-server"),
        *_well_known(issuer, "openid-configuration"),
        issuer.rstrip("/") + "/.well-known/openid-configuration",
    ]
    server = await _first(client, documents, "authorization_endpoint")
    if server is None:
        if about is not None:
            raise SignInError(f"{issuer} does not describe its sign-in")
        server = {  # servers of the 2025-03 protocol without the document
            "authorization_endpoint": issuer + "/authorize",
            "token_endpoint": issuer + "/token",
            "registration_endpoint": issuer + "/register",
        }
    for name in ("authorization_endpoint", "token_endpoint"):
        if not _safe(server.get(name)):
            raise SignInError(f"the server names no usable {name}")
    wanted = scope.group(1) if scope else None
    if wanted is None and isinstance(scopes, list):
        wanted = " ".join(str(s) for s in scopes)
    # Some servers give a token that can be renewed only to those who ask for it.
    offers = server.get("scopes_supported")
    if wanted and isinstance(offers, list) and "offline_access" in offers:
        wanted = " ".join(dict.fromkeys([*wanted.split(), "offline_access"]))
    return {**server, "resource": resource, "scope": wanted or ""}


def _method(server: dict[str, Any]) -> str:
    """How we show the token endpoint who we are: without a secret where that is allowed."""
    takes = server.get("token_endpoint_auth_methods_supported")
    takes = takes if isinstance(takes, list) else ["none"]
    known = ("none", "client_secret_basic", "client_secret_post")
    return next((way for way in known if way in takes), "none")


async def _register(
    client: httpx.AsyncClient, server: dict[str, Any], redirect: str
) -> dict[str, Any]:
    endpoint = server.get("registration_endpoint")
    if not _safe(endpoint):
        raise SignInError(
            "the server registers no programs by itself: create a client there (redirect "
            f'address {redirect}) and put "oauth": {{"clientId": ..., "callbackPort": ...}} '
            "beside its url in the MCP config"
        )
    about = {
        "client_name": "KaroX",
        "redirect_uris": [redirect],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": (method := _method(server)),
    }
    if server["scope"]:
        about["scope"] = server["scope"]
    reply = await client.post(str(endpoint), json=about)
    found = _object(reply)
    if reply.status_code >= 400 or not isinstance(found.get("client_id"), str):
        why = found.get("error_description") or found.get("error") or f"HTTP {reply.status_code}"
        raise SignInError(f"the server did not register KaroX: {str(why)[:200]}")
    return {
        "client_id": found["client_id"],
        "client_secret": found.get("client_secret"),
        "auth_method": found.get("token_endpoint_auth_method")
        or (None if method == "none" else method),
    }


class _Callback:
    """A page of this computer the browser comes back to, with what it brings."""

    def __init__(self, state: str) -> None:
        self.state = state
        self.answer: asyncio.Future[dict[str, str]] = asyncio.get_running_loop().create_future()
        self.server: asyncio.Server | None = None

    async def start(self, port: int) -> str:
        self.server = await asyncio.start_server(self._page, "127.0.0.1", port)
        port = self.server.sockets[0].getsockname()[1]
        return f"http://localhost:{port}/callback"

    async def _page(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(10):
                line = (await reader.readline()).decode("latin-1").split(" ")
                while (await reader.readline()).strip():
                    pass
            target = urlsplit(line[1] if len(line) > 1 else "")
            given = {k: v[0] for k, v in parse_qs(target.query).items()}
            # Any page in the browser can call this address: only the one with our state counts.
            ours = secrets.compare_digest(given.get("state", "").encode(), self.state.encode())
            if target.path != "/callback" or not ours:
                status, text = "404 Not Found", "Nothing here."
            else:
                status = "200 OK"
                failed = given.get("error_description") or given.get("error")
                text = f"Not signed in: {failed}" if failed else "Signed in. Back to KaroX."
                if not self.answer.done():
                    self.answer.set_result(given)
            page = f"<!doctype html><meta charset=utf-8><title>KaroX</title><p>{html.escape(text)}"
            head = f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\n"
            body = page.encode()
            writer.write(f"{head}Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode())
            writer.write(body)
            await writer.drain()
        except (OSError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()

    def close(self) -> None:
        if self.server is not None:
            self.server.close()


async def sign_in(
    url: str,
    home: Path,
    *,
    client_spec: dict[str, Any] | None = None,
    say: Callable[[str], object] = lambda _line: None,
    open_url: Callable[[str], object] = webbrowser.open,
    transport: httpx.AsyncBaseTransport | None = None,
    wait_s: float = WAIT_S,
) -> None:
    """Sign in to the server at ``url`` in the browser and save the grant."""
    if not _safe(url):
        raise SignInError("a token would travel in the open: the server's url must be https")
    given = client_spec or {}
    state, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    callback = _Callback(state)
    try:
        async with httpx.AsyncClient(timeout=30, transport=transport) as client:
            server = await discover(client, url)
            redirect = await callback.start(int(given.get("callbackPort") or 0))
            if given.get("clientId"):
                party = {
                    "client_id": str(given["clientId"]),
                    "client_secret": given.get("clientSecret"),
                    "auth_method": _method(server),
                }
            else:
                party = await _register(client, server, redirect)
            party |= {"token_endpoint": server["token_endpoint"], "resource": server["resource"]}
            digest = hashlib.sha256(verifier.encode()).digest()
            ask = {
                "response_type": "code",
                "client_id": party["client_id"],
                "redirect_uri": redirect,
                "state": state,
                "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
                "code_challenge_method": "S256",
                "resource": server["resource"],
            }
            if server["scope"]:
                ask["scope"] = server["scope"]
            endpoint = server["authorization_endpoint"]
            link = endpoint + ("&" if "?" in endpoint else "?") + urlencode(ask)
            say(f"sign in here (the browser should open it): {link}")
            await asyncio.to_thread(open_url, link)
            try:
                answer = await asyncio.wait_for(callback.answer, wait_s)
            except TimeoutError:
                raise SignInError(f"nobody signed in within {wait_s:.0f} s") from None
            if "code" not in answer:
                why = answer.get("error_description") or answer.get("error") or "no code came"
                raise SignInError(f"not signed in: {why[:200]}")
            if "iss" in answer and server.get("issuer") not in (None, answer["iss"]):
                raise SignInError("the answer came from another sign-in server")
            form = {
                "grant_type": "authorization_code",
                "code": answer["code"],
                "redirect_uri": redirect,
                "code_verifier": verifier,
            }
            _save(home, url, {**party, **await _token(client, party, form)})
    except httpx.HTTPError as exc:
        raise SignInError(str(exc) or type(exc).__name__) from exc
    except OSError as exc:
        raise SignInError(f"cannot wait for the browser: {exc}") from exc
    finally:
        callback.close()
