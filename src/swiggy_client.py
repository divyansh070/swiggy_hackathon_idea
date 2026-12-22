"""Swiggy Food MCP client: Streamable HTTP + OAuth 2.1 PKCE, behind a hard tool allowlist.

Tokens and the dynamically registered client live in .tokens/ (gitignored).
"""
import os
import time
import webbrowser
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import anyio
from mcp import ClientSession
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

SERVER_URL = "https://mcp.swiggy.com/food"
TOKENS_DIR = Path(__file__).resolve().parent.parent / ".tokens"
CALLBACK_PORT = 8765
REDIRECT_URI = f"http://localhost:{CALLBACK_PORT}/callback"
LOGIN_TIMEOUT_S = 300

# Read, search and cart tools only (coupons only change the cart). No payment, order or
# address-editing tools: anything else raises before any network call.
ALLOWED_TOOLS = frozenset({
    "get_addresses", "search_menu", "search_restaurants", "get_restaurant_menu",
    "update_food_cart", "get_food_cart", "flush_food_cart",
    "fetch_food_coupons", "apply_food_coupon",
})


class ToolNotAllowed(PermissionError):
    pass


def check_allowed(name: str) -> None:
    if name not in ALLOWED_TOOLS:
        raise ToolNotAllowed(f"{name!r} is not on the allowlist {sorted(ALLOWED_TOOLS)}")


class FileTokenStorage:
    """TokenStorage for the SDK: two JSON files in .tokens/, readable only by the owner."""

    def __init__(self, directory: Path = TOKENS_DIR):
        self.dir = Path(directory)

    def _read(self, name, model):
        p = self.dir / name
        return model.model_validate_json(p.read_text()) if p.exists() else None

    def _write(self, name, obj):
        self.dir.mkdir(mode=0o700, exist_ok=True)
        p = self.dir / name
        p.write_text(obj.model_dump_json(exclude_none=True))
        os.chmod(p, 0o600)

    async def get_tokens(self):
        return self._read("tokens.json", OAuthToken)

    async def set_tokens(self, tokens):
        self._write("tokens.json", tokens)

    async def get_client_info(self):
        return self._read("client.json", OAuthClientInformationFull)

    async def set_client_info(self, client_info):
        self._write("client.json", client_info)


def _wait_for_callback() -> AuthorizationCodeResult:
    """Serve one request on localhost and return the code from the redirect."""
    got = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            if url.path != "/callback":
                self.send_response(404)
                self.end_headers()
                return
            got.update({k: v[0] for k, v in parse_qs(url.query).items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = "Login failed" if "error" in got else "Signed in. You can close this tab."
            self.wfile.write(f"<p>{msg}</p>".encode())

        def log_message(self, *args):  # keep the code out of the terminal
            pass

    server = HTTPServer(("localhost", CALLBACK_PORT), Handler)
    deadline = time.monotonic() + LOGIN_TIMEOUT_S
    try:
        while "code" not in got and "error" not in got:  # skips stray hits like /favicon.ico
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"no OAuth callback within {LOGIN_TIMEOUT_S}s")
            server.timeout = left
            server.handle_request()
    finally:
        server.server_close()
    if "error" in got:
        raise RuntimeError(f"OAuth error: {got['error']} {got.get('error_description', '')}")
    return AuthorizationCodeResult(code=got["code"], state=got.get("state"), iss=got.get("iss"))


async def _redirect(url: str) -> None:
    print(f"Opening browser to sign in to Swiggy:\n  {url}")
    webbrowser.open(url)


async def _callback() -> AuthorizationCodeResult:
    return await anyio.to_thread.run_sync(_wait_for_callback)


class SwiggyFood:
    """async with SwiggyFood() as sw: data = await sw.call("get_addresses")"""

    def __init__(self, server_url: str = SERVER_URL, tokens_dir: Path = TOKENS_DIR):
        self.server_url = server_url
        self.tokens_dir = tokens_dir
        self.session = None
        self._stack = None

    async def __aenter__(self):
        auth = OAuthClientProvider(
            server_url=self.server_url,
            client_metadata=OAuthClientMetadata(
                client_name="Meal Credit (prototype)",  # registered name; kept so the stored OAuth client stays valid
                redirect_uris=[REDIRECT_URI],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                token_endpoint_auth_method="none",
            ),
            storage=FileTokenStorage(self.tokens_dir),
            redirect_handler=_redirect,
            callback_handler=_callback,
        )
        self._stack = AsyncExitStack()
        try:
            http = await self._stack.enter_async_context(create_mcp_http_client(auth=auth))
            read, write = await self._stack.enter_async_context(
                streamable_http_client(self.server_url, http_client=http))
            self.session = await self._stack.enter_async_context(ClientSession(read, write))
            await self.session.initialize()
        except BaseException:
            await self._stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc):
        await self._stack.aclose()
        self.session = None

    async def call(self, name: str, **arguments):
        """Call an allowlisted tool and return its structured content (a dict)."""
        check_allowed(name)  # before anything touches the network
        if self.session is None:
            raise RuntimeError("use `async with SwiggyFood() as sw`")
        result = await self.session.call_tool(name, arguments)
        if result.is_error:
            text = " ".join(getattr(c, "text", "") for c in result.content)
            raise RuntimeError(f"{name} failed: {text}")
        if result.structured_content is None:  # CLAUDE.md: structuredContent only
            raise RuntimeError(f"{name} returned no structuredContent")
        return result.structured_content
