"""Reverse proxy that emulates the Unfolded Circle Remote's Web View environment.

The proxy forwards requests to the origin of a Web View entity URL, adds the entity's
authentication headers and cookies, sets the User-Agent, streams responses without
buffering and injects ``webview_shim.js`` (``window.deviceHost``, page visibility,
physical-button mapping and a SIM control panel) into HTML pages.

Run standalone::

    python webview_shim.py --url http://127.0.0.1:9421/view/x/1 --bearer TOKEN --device-api
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import logging
import re
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

_LOG = logging.getLogger("webview_shim")

REMOTE_VERSION = "2.14.0"
REMOTE_UA_SUFFIX = f"UCRemote/{REMOTE_VERSION}"
MOBILE_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; UCRemote) AppleWebKit/537.36 (KHTML, like Gecko) "
    f"Chrome/120.0.0.0 Mobile Safari/537.36 {REMOTE_UA_SUFFIX}"
)
SHIM_PATH = Path(__file__).resolve().parent / "webview_shim.js"

_HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_STRIPPED_REQUEST = _HOP_BY_HOP | {"host", "content-length", "accept-encoding"}
_STRIPPED_RESPONSE = _HOP_BY_HOP | {"content-security-policy", "content-security-policy-report-only"}
_HEAD_PATTERN = re.compile(rb"<head(?:\s[^>]*)?>", re.IGNORECASE)
_HTML_PATTERN = re.compile(rb"<html(?:\s[^>]*)?>", re.IGNORECASE)
_DOCTYPE_PATTERN = re.compile(rb"<!doctype[^>]*>", re.IGNORECASE)


def resolve_user_agent(option: str | None) -> str | None:
    """Return the full User-Agent to send, or None to keep the browser's with the Remote suffix added."""
    if not option or option == "default":
        return None
    if option == "mobile":
        return MOBILE_USER_AGENT
    return option


def build_auth_headers(auth: dict[str, Any] | None) -> dict[str, str]:
    """Translate the Web View ``auth`` option into request headers."""
    if not auth:
        return {}
    kind = auth.get("type", "none")
    if kind == "basic":
        raw = f"{auth.get('username', '')}:{auth.get('password', '')}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
    if kind == "bearer":
        return {"Authorization": "Bearer " + auth.get("token", "")}
    if kind == "header":
        return {auth["header_name"]: auth.get("header_value", "")}
    return {}


def build_shim_config(options: dict[str, Any]) -> dict[str, Any]:
    """Return the secret-free configuration handed to the in-page shim."""
    return {
        "deviceApi": bool(options.get("device_api", False)),
        "zoom": options.get("zoom", 100),
        "reloadInterval": options.get("reload_interval", 0),
        "backgroundColor": options.get("background_color"),
        "userAgent": resolve_user_agent(options.get("user_agent")),
        "remoteVersion": REMOTE_VERSION,
        "buttons": options.get("buttons") or {},
    }


def inject_shim(body: bytes, script: bytes) -> bytes:
    """Insert the shim script as early as possible in an HTML document."""
    tag = b"<script>" + script + b"</script>"
    match = _HEAD_PATTERN.search(body)
    if match:
        return body[: match.end()] + tag + body[match.end() :]
    match = _HTML_PATTERN.search(body)
    if match:
        return body[: match.end()] + tag + body[match.end() :]
    match = _DOCTYPE_PATTERN.match(body.lstrip())
    if match:
        offset = len(body) - len(body.lstrip()) + match.end()
        return body[:offset] + tag + body[offset:]
    return tag + body


class WebViewShim:
    """Proxy one Web View entity's origin on a local port."""

    def __init__(self, options: dict[str, Any]) -> None:
        self._options = options
        parts = urlsplit(options["url"])
        self._origin = f"{parts.scheme}://{parts.netloc}"
        self._start_path = parts.path or "/"
        if parts.query:
            self._start_path += "?" + parts.query
        self._auth_headers = build_auth_headers(options.get("auth"))
        self._cookies = {c["name"]: c["value"] for c in options.get("cookies") or []}
        self._user_agent = resolve_user_agent(options.get("user_agent"))
        tls = options.get("tls") or {}
        fingerprint = tls.get("certificate_sha256")
        if fingerprint:
            self._ssl: Any = aiohttp.Fingerprint(bytes.fromhex(fingerprint.replace(":", "")))
        elif tls.get("allow_invalid_certificate"):
            self._ssl = False
        else:
            self._ssl = None
        self._script: bytes | None = None
        self._session: aiohttp.ClientSession | None = None
        self._runner: web.AppRunner | None = None
        self._port = 0

    @property
    def url(self) -> str:
        """URL of the proxied entity page."""
        return f"http://127.0.0.1:{self._port}{self._start_path}"

    def _shim_script(self) -> bytes:
        if self._script is None:
            config = json.dumps(build_shim_config(self._options)).replace("</", "<\\/")
            source = SHIM_PATH.read_text(encoding="utf-8").replace("</script", "<\\/script")
            self._script = f"window.__UC_SIM_CONFIG__={config};\n{source}".encode()
        return self._script

    async def start(self, port: int = 0) -> str:
        """Start listening on 127.0.0.1 and return the proxied entity URL."""
        self._session = aiohttp.ClientSession(
            auto_decompress=True,
            connector=aiohttp.TCPConnector(ssl=self._ssl),
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=15),
        )
        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None, handler_cancellation=True)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", port)
        await site.start()
        self._port = site._server.sockets[0].getsockname()[1]
        return self.url

    async def stop(self) -> None:
        """Stop the proxy and release upstream connections."""
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _upstream_headers(self, request: web.Request) -> dict[str, str]:
        proxy_origin = f"http://127.0.0.1:{self._port}"
        headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() not in _STRIPPED_REQUEST and name.lower() != "cookie"
        }
        headers["Accept-Encoding"] = "identity"
        for name in ("Origin", "Referer"):
            if name in headers:
                headers[name] = headers[name].replace(proxy_origin, self._origin)
        browser_cookies = request.headers.get("Cookie", "")
        configured = {k: v for k, v in self._cookies.items()}
        kept = [
            part.strip()
            for part in browser_cookies.split(";")
            if part.strip() and part.strip().split("=", 1)[0] not in configured
        ]
        kept += [f"{k}={v}" for k, v in configured.items()]
        if kept:
            headers["Cookie"] = "; ".join(kept)
        if self._user_agent:
            headers["User-Agent"] = self._user_agent
        elif REMOTE_UA_SUFFIX not in headers.get("User-Agent", ""):
            headers["User-Agent"] = f"{headers.get('User-Agent', 'Mozilla/5.0')} {REMOTE_UA_SUFFIX}".strip()
        for name in list(headers):
            if name.lower() in {key.lower() for key in self._auth_headers}:
                del headers[name]
        headers.update(self._auth_headers)
        return headers

    def _response_headers(self, upstream: aiohttp.ClientResponse, drop_length: bool) -> list[tuple[str, str]]:
        proxy_origin = f"http://127.0.0.1:{self._port}"
        drop = set(_STRIPPED_RESPONSE)
        if drop_length or upstream.headers.get("Content-Encoding"):
            drop |= {"content-length"}
        drop.add("content-encoding")
        result = []
        for name, value in upstream.headers.items():
            lowered = name.lower()
            if lowered in drop:
                continue
            if lowered == "location":
                value = value.replace(self._origin, proxy_origin)
            elif lowered == "set-cookie":
                value = re.sub(r";\s*(?:Secure|Domain=[^;]*)", "", value, flags=re.IGNORECASE)
            result.append((name, value))
        return result

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        assert self._session is not None
        target = self._origin + request.path_qs
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self._handle_websocket(request, target)
        body = await request.read() if request.can_read_body else None
        try:
            async with self._session.request(
                request.method,
                target,
                headers=self._upstream_headers(request),
                data=body,
                allow_redirects=False,
            ) as upstream:
                is_html = upstream.headers.get("Content-Type", "").lower().startswith("text/html")
                if is_html and upstream.status not in (204, 304) and request.method != "HEAD":
                    page = inject_shim(await upstream.read(), self._shim_script())
                    response = web.Response(status=upstream.status, body=page)
                    for name, value in self._response_headers(upstream, drop_length=True):
                        if name.lower() != "content-type":
                            response.headers.add(name, value)
                    response.headers["Content-Type"] = upstream.headers["Content-Type"]
                    _LOG.info("%s %s -> %s (shim injected)", request.method, request.path, upstream.status)
                    return response

                response = web.StreamResponse(status=upstream.status)
                for name, value in self._response_headers(upstream, drop_length=False):
                    response.headers.add(name, value)
                await response.prepare(request)
                async for chunk in upstream.content.iter_any():
                    await response.write(chunk)
                await response.write_eof()
                _LOG.info("%s %s -> %s", request.method, request.path, upstream.status)
                return response
        except (aiohttp.ClientError, asyncio.TimeoutError) as ex:
            _LOG.warning("%s %s -> upstream error %s", request.method, request.path, type(ex).__name__)
            return web.Response(status=502, text="Web View shim: upstream request failed")

    async def _handle_websocket(self, request: web.Request, target: str) -> web.StreamResponse:
        assert self._session is not None
        headers = self._upstream_headers(request)
        for name in list(headers):
            if name.lower().startswith("sec-websocket-") or name.lower() == "accept":
                del headers[name]
        protocols = [p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
        try:
            upstream = await self._session.ws_connect(target, headers=headers, protocols=protocols)
        except (aiohttp.ClientError, asyncio.TimeoutError) as ex:
            _LOG.warning("WS %s -> upstream error %s", request.path, type(ex).__name__)
            return web.Response(status=502, text="Web View shim: upstream websocket failed")
        client = web.WebSocketResponse(protocols=[upstream.protocol] if upstream.protocol else ())
        await client.prepare(request)
        _LOG.info("WS %s -> open", request.path)

        async def pump(source: Any, sink: Any) -> None:
            async for message in source:
                if message.type == aiohttp.WSMsgType.TEXT:
                    await sink.send_str(message.data)
                elif message.type == aiohttp.WSMsgType.BINARY:
                    await sink.send_bytes(message.data)
                else:
                    break

        tasks = [asyncio.ensure_future(pump(client, upstream)), asyncio.ensure_future(pump(upstream, client))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await upstream.close()
            await client.close()
        return client


class BackgroundShim:
    """Run a WebViewShim on its own event-loop thread for blocking GUI hosts."""

    def __init__(self, options: dict[str, Any]) -> None:
        self._shim = WebViewShim(options)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="webview-shim", daemon=True)

    def start(self, port: int = 0) -> str:
        """Start the proxy and return the proxied entity URL."""
        self._thread.start()
        return asyncio.run_coroutine_threadsafe(self._shim.start(port), self._loop).result(timeout=15)

    def stop(self) -> None:
        """Stop the proxy and its event-loop thread."""
        if self._thread.is_alive():
            asyncio.run_coroutine_threadsafe(self._shim.stop(), self._loop).result(timeout=15)
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)


def _pair(value: str, what: str) -> tuple[str, str]:
    if "=" not in value:
        raise argparse.ArgumentTypeError(f"{what} must be NAME=VALUE")
    name, _, rest = value.partition("=")
    return name, rest


def options_from_args(args: argparse.Namespace) -> dict[str, Any]:
    """Build Web View entity options from command line arguments."""
    if args.options:
        text = sys.stdin.read() if args.options == "-" else Path(args.options).read_text(encoding="utf-8")
        options = json.loads(text)
    else:
        options = {"url": args.url}
    if not options.get("url"):
        raise SystemExit("--url (or options with a url) is required")
    if args.auth_header:
        name, value = args.auth_header
        options["auth"] = {"type": "header", "header_name": name, "header_value": value}
    elif args.bearer:
        options["auth"] = {"type": "bearer", "token": args.bearer}
    elif args.basic:
        user, password = args.basic
        options["auth"] = {"type": "basic", "username": user, "password": password}
    if args.cookie:
        options["cookies"] = [{"name": n, "value": v} for n, v in args.cookie]
    if args.buttons:
        options["buttons"] = json.loads(Path(args.buttons).read_text(encoding="utf-8"))
    if args.device_api:
        options["device_api"] = True
    if args.insecure:
        options["tls"] = {**options.get("tls", {}), "allow_invalid_certificate": True}
    for flag, key in (
        (args.user_agent, "user_agent"),
        (args.zoom, "zoom"),
        (args.reload_interval, "reload_interval"),
        (args.background_color, "background_color"),
    ):
        if flag is not None:
            options[key] = flag
    return options


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Emulate the UC Remote Web View environment for a URL.")
    parser.add_argument("--url", help="Web View entity URL")
    parser.add_argument("--options", help="JSON file with full Web View entity options ('-' for stdin)")
    parser.add_argument("--auth-header", type=lambda v: _pair(v, "--auth-header"), metavar="NAME=VALUE")
    parser.add_argument("--bearer", metavar="TOKEN")
    parser.add_argument("--basic", type=lambda v: _pair(v, "--basic"), metavar="USER=PASSWORD")
    parser.add_argument("--cookie", action="append", type=lambda v: _pair(v, "--cookie"), metavar="NAME=VALUE")
    parser.add_argument("--buttons", metavar="FILE", help="JSON file with the entity 'buttons' mapping")
    parser.add_argument("--device-api", action="store_true", help="provide window.deviceHost")
    parser.add_argument("--user-agent", help="default, mobile or a custom string")
    parser.add_argument("--zoom", type=int)
    parser.add_argument("--reload-interval", type=int)
    parser.add_argument("--background-color", metavar="#RRGGBB")
    parser.add_argument("--insecure", action="store_true", help="accept invalid upstream TLS certificates")
    parser.add_argument("--port", type=int, default=0, help="local port (default: free port)")
    parser.add_argument("--browser", action="store_true", help="open the proxied page in the system browser")
    return parser


async def _serve(options: dict[str, Any], port: int, open_browser: bool) -> None:
    shim = WebViewShim(options)
    url = await shim.start(port)
    print(f"Proxy ready: {url}", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        await asyncio.Event().wait()
    finally:
        await shim.stop()


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.url and not args.options:
        build_parser().error("--url or --options is required")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    try:
        asyncio.run(_serve(options_from_args(args), args.port, args.browser))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
