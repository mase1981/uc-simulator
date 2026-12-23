"""Tests for the Web View Remote-emulation proxy."""

import asyncio
import base64
import json
import unittest

import aiohttp
from aiohttp import web

import webview_shim
from webview_shim import (
    WebViewShim,
    build_auth_headers,
    build_shim_config,
    inject_shim,
    resolve_user_agent,
)

SECRET = "s3cr3t-value"


class ShimTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.upstream_closed = asyncio.Event()
        self.stream_finished = asyncio.Event()
        app = web.Application()
        app.router.add_get("/echo", self.echo)
        app.router.add_get("/page", self.page)
        app.router.add_get("/plain", self.plain)
        app.router.add_get("/stream", self.stream)
        app.router.add_get("/endless", self.endless)
        app.router.add_get("/redirect", self.redirect)
        app.router.add_get("/ws", self.ws)
        self.upstream_runner = web.AppRunner(app)
        await self.upstream_runner.setup()
        site = web.TCPSite(self.upstream_runner, "127.0.0.1", 0)
        await site.start()
        self.upstream_port = site._server.sockets[0].getsockname()[1]
        self.upstream_url = f"http://127.0.0.1:{self.upstream_port}"
        self.shims = []
        self.client = aiohttp.ClientSession()

    async def asyncTearDown(self):
        await self.client.close()
        for shim in self.shims:
            await shim.stop()
        await self.upstream_runner.cleanup()

    async def make_shim(self, **options):
        options.setdefault("url", self.upstream_url + "/echo?a=1")
        shim = WebViewShim(options)
        self.shims.append(shim)
        await shim.start()
        return shim

    async def echo(self, request):
        return web.json_response({"headers": dict(request.headers), "query": request.query_string})

    async def page(self, request):
        return web.Response(
            text="<!DOCTYPE html><html><head><title>t</title></head><body>hi</body></html>",
            content_type="text/html",
            headers={"Content-Security-Policy": "script-src 'none'"},
        )

    async def plain(self, request):
        return web.Response(text="<head></head>", content_type="text/plain")

    async def redirect(self, request):
        raise web.HTTPFound(f"{self.upstream_url}/page")

    async def stream(self, request):
        response = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace; boundary=frame"})
        await response.prepare(request)
        for index in range(3):
            await response.write(f"--frame\r\nContent-Type: text/plain\r\n\r\npart{index}\r\n".encode())
            await asyncio.sleep(0.4)
        self.stream_finished.set()
        await response.write_eof()
        return response

    async def endless(self, request):
        response = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace; boundary=frame"})
        await response.prepare(request)
        try:
            while True:
                await response.write(b"--frame\r\n\r\nx\r\n")
                await asyncio.sleep(0.05)
        finally:
            self.upstream_closed.set()

    async def ws(self, request):
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        async for message in socket:
            await socket.send_str("echo:" + message.data)
        return socket


class HeaderInjectionTests(ShimTestCase):
    async def fetch_echo(self, shim, **kwargs):
        async with self.client.get(shim.url, **kwargs) as response:
            return await response.json()

    async def test_query_and_path_preserved(self):
        shim = await self.make_shim()
        data = await self.fetch_echo(shim)
        self.assertEqual(data["query"], "a=1")

    async def test_bearer_header_basic_and_cookies_reach_upstream(self):
        shim = await self.make_shim(auth={"type": "bearer", "token": SECRET})
        self.assertEqual((await self.fetch_echo(shim))["headers"]["Authorization"], f"Bearer {SECRET}")

        shim = await self.make_shim(auth={"type": "header", "header_name": "X-Api-Key", "header_value": SECRET})
        self.assertEqual((await self.fetch_echo(shim))["headers"]["X-Api-Key"], SECRET)

        shim = await self.make_shim(auth={"type": "basic", "username": "user", "password": SECRET})
        expected = "Basic " + base64.b64encode(f"user:{SECRET}".encode()).decode()
        self.assertEqual((await self.fetch_echo(shim))["headers"]["Authorization"], expected)

        shim = await self.make_shim(cookies=[{"name": "sid", "value": SECRET}, {"name": "b", "value": "2"}])
        headers = (await self.fetch_echo(shim, headers={"Cookie": "sid=browser; other=1"}))["headers"]
        self.assertEqual(headers["Cookie"], f"other=1; sid={SECRET}; b=2")

    async def test_configured_auth_overrides_browser_header(self):
        shim = await self.make_shim(auth={"type": "bearer", "token": SECRET})
        data = await self.fetch_echo(shim, headers={"authorization": "Bearer browser"})
        self.assertEqual(data["headers"]["Authorization"], f"Bearer {SECRET}")

    async def test_user_agent_options(self):
        shim = await self.make_shim()
        ua = (await self.fetch_echo(shim, headers={"User-Agent": "TestBrowser/1"}))["headers"]["User-Agent"]
        self.assertEqual(ua, "TestBrowser/1 UCRemote/2.14.0")

        shim = await self.make_shim(user_agent="mobile")
        ua = (await self.fetch_echo(shim))["headers"]["User-Agent"]
        self.assertIn("Mobile", ua)
        self.assertTrue(ua.endswith(" UCRemote/2.14.0"))

        shim = await self.make_shim(user_agent="Custom/9")
        self.assertEqual((await self.fetch_echo(shim))["headers"]["User-Agent"], "Custom/9")

    async def test_origin_and_referer_rewritten_to_upstream(self):
        shim = await self.make_shim()
        origin = shim.url.split("/echo")[0]
        data = await self.fetch_echo(shim, headers={"Origin": origin, "Referer": origin + "/x"})
        self.assertEqual(data["headers"]["Origin"], self.upstream_url)
        self.assertEqual(data["headers"]["Referer"], self.upstream_url + "/x")

    async def test_redirect_location_points_back_to_proxy(self):
        shim = await self.make_shim(url=self.upstream_url + "/redirect")
        async with self.client.get(shim.url, allow_redirects=False) as response:
            self.assertEqual(response.status, 302)
            self.assertEqual(response.headers["Location"], shim.url.replace("/redirect", "/page"))

    async def test_upstream_failure_returns_bad_gateway(self):
        shim = await self.make_shim(url="http://127.0.0.1:9/")
        async with self.client.get(shim.url) as response:
            self.assertEqual(response.status, 502)


class HtmlInjectionTests(ShimTestCase):
    async def test_script_injected_first_in_head_for_html_only(self):
        shim = await self.make_shim(url=self.upstream_url + "/page", device_api=True)
        async with self.client.get(shim.url) as response:
            text = await response.text()
            self.assertNotIn("Content-Security-Policy", response.headers)
            self.assertEqual(int(response.headers["Content-Length"]), len(text.encode()))
        self.assertIn("<head><script>window.__UC_SIM_CONFIG__=", text)
        self.assertIn('"deviceApi": true', text)
        self.assertIn("<title>t</title>", text)

        async with self.client.get(shim.url.replace("/page", "/plain")) as response:
            self.assertEqual(await response.text(), "<head></head>")

    async def test_device_api_off_and_no_secrets_in_page(self):
        shim = await self.make_shim(
            url=self.upstream_url + "/page",
            auth={"type": "bearer", "token": SECRET},
            cookies=[{"name": "c", "value": SECRET}],
        )
        async with self.client.get(shim.url) as response:
            text = await response.text()
        self.assertIn('"deviceApi": false', text)
        self.assertNotIn(SECRET, text)

    def test_inject_shim_fallbacks(self):
        self.assertEqual(
            inject_shim(b"<html><body></body></html>", b"X"), b"<html><script>X</script><body></body></html>"
        )
        self.assertEqual(inject_shim(b"<!doctype html>hi", b"X"), b"<!doctype html><script>X</script>hi")
        self.assertEqual(inject_shim(b"hi", b"X"), b"<script>X</script>hi")
        self.assertEqual(inject_shim(b"<HEAD class=a>", b"X"), b"<HEAD class=a><script>X</script>")

    def test_shim_config_is_secret_free(self):
        config = build_shim_config(
            {
                "url": "http://x",
                "auth": {"type": "bearer", "token": SECRET},
                "device_api": True,
                "user_agent": "mobile",
                "buttons": {"BACK": {"action": "pass"}},
                "zoom": 80,
            }
        )
        self.assertNotIn(SECRET, json.dumps(config))
        self.assertTrue(config["deviceApi"])
        self.assertEqual(config["zoom"], 80)
        self.assertEqual(config["buttons"]["BACK"], {"action": "pass"})
        self.assertTrue(config["userAgent"].endswith("UCRemote/2.14.0"))


class StreamingTests(ShimTestCase):
    async def test_multipart_stream_arrives_incrementally(self):
        shim = await self.make_shim(url=self.upstream_url + "/stream")
        async with self.client.get(shim.url) as response:
            self.assertTrue(response.headers["Content-Type"].startswith("multipart/x-mixed-replace"))
            first = await response.content.readany()
            self.assertIn(b"part0", first)
            self.assertFalse(self.stream_finished.is_set())
            rest = await response.read()
        self.assertIn(b"part2", rest)
        self.assertTrue(self.stream_finished.is_set())

    async def test_client_disconnect_aborts_upstream(self):
        shim = await self.make_shim(url=self.upstream_url + "/endless")
        response = await self.client.get(shim.url)
        await response.content.readany()
        response.close()
        await asyncio.wait_for(self.upstream_closed.wait(), timeout=5)

    async def test_websocket_is_proxied(self):
        shim = await self.make_shim(url=self.upstream_url + "/ws")
        async with self.client.ws_connect(shim.url) as socket:
            await socket.send_str("hello")
            self.assertEqual((await socket.receive()).data, "echo:hello")


class LoggingTests(ShimTestCase):
    async def test_no_secrets_or_query_in_logs(self):
        shim = await self.make_shim(
            url=self.upstream_url + "/echo?token=" + SECRET,
            auth={"type": "bearer", "token": SECRET},
            cookies=[{"name": "sid", "value": SECRET}],
        )
        bad = await self.make_shim(url="http://127.0.0.1:9/?token=" + SECRET)
        with self.assertLogs("webview_shim", level="DEBUG") as logs:
            async with self.client.get(shim.url) as response:
                await response.read()
            async with self.client.get(bad.url) as response:
                await response.read()
        output = "\n".join(logs.output)
        self.assertIn("GET /echo -> 200", output)
        self.assertNotIn(SECRET, output)
        self.assertNotIn("token=", output)


class HelperTests(unittest.TestCase):
    def test_auth_headers(self):
        self.assertEqual(build_auth_headers(None), {})
        self.assertEqual(build_auth_headers({"type": "none"}), {})
        self.assertEqual(build_auth_headers({"type": "bearer", "token": "t"}), {"Authorization": "Bearer t"})

    def test_resolve_user_agent(self):
        self.assertIsNone(resolve_user_agent(None))
        self.assertIsNone(resolve_user_agent("default"))
        self.assertEqual(resolve_user_agent("mobile"), webview_shim.MOBILE_USER_AGENT)
        self.assertEqual(resolve_user_agent("X/1"), "X/1")

    def test_options_from_args(self):
        args = webview_shim.build_parser().parse_args(
            ["--url", "http://h/p?q=1", "--auth-header", "X-K=v=1", "--cookie", "a=b", "--device-api", "--insecure"]
        )
        options = webview_shim.options_from_args(args)
        self.assertEqual(options["auth"], {"type": "header", "header_name": "X-K", "header_value": "v=1"})
        self.assertEqual(options["cookies"], [{"name": "a", "value": "b"}])
        self.assertTrue(options["device_api"])
        self.assertTrue(options["tls"]["allow_invalid_certificate"])


if __name__ == "__main__":
    unittest.main()
