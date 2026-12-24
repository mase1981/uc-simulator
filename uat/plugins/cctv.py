"""UAT plugin for uc-intg-cctv: fake cameras, protocol assertions and the camera viewer scenarios."""

from __future__ import annotations

import importlib
import io
import json
import sys
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from aiohttp import ClientSession, web
from PIL import Image, ImageDraw, ImageFont

from uat.common import Phase, free_port, until
from uat.plugins import (
    BrowserContext,
    BrowserSetup,
    Fixture,
    Plugin,
    RunContext,
    WebviewSpec,
)

IDENTIFIER = "cctv_uat"
TOKEN = "uat-token-0123456789"
NAMES = ["Front Door", "Driveway", "Back Yard", "Garage"]
COLORS = [(36, 110, 180), (40, 140, 90), (150, 90, 40), (110, 60, 150)]
LIVE = "document.getElementById('live-label').textContent.startsWith('LIVE')"


@dataclass
class FakeCameras:
    """Fake snapshot server: an animated JPEG per camera, switchable to HTTP 500."""

    port: int
    broken: set[int] = field(default_factory=set)
    runner: web.AppRunner | None = None
    device: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def frame(number: int) -> bytes:
        """JPEG with the camera name, the clock and a moving block."""
        image = Image.new("RGB", (1280, 720), COLORS[(number - 1) % len(COLORS)])
        draw = ImageDraw.Draw(image)
        big = ImageFont.load_default(size=72)
        draw.text((60, 60), NAMES[(number - 1) % len(NAMES)], fill="white", font=big)
        draw.text((60, 160), time.strftime("%H:%M:%S"), fill="white", font=big)
        x = int(time.time() * 300) % 1100
        draw.rectangle((x, 420, x + 140, 640), fill=(255, 255, 255))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=85)
        return buffer.getvalue()

    async def start(self) -> None:
        """Listen on the fake camera port."""

        async def snapshot(request: web.Request) -> web.Response:
            number = int(request.match_info["n"])
            if number in self.broken:
                return web.Response(status=500)
            return web.Response(body=self.frame(number), content_type="image/jpeg")

        app = web.Application()
        app.router.add_get("/cam/{n}.jpg", snapshot)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.port).start()

    async def stop(self) -> None:
        """Stop the server."""
        if self.runner:
            await self.runner.cleanup()


def viewers(server: Any) -> int:
    """Streams currently open on the integration's stream server."""
    return sum(hub.viewers for hub in server._hubs.values())  # pylint: disable=protected-access


async def expect(page: Any, phase: Phase, script: str, message: str, timeout: int = 15000) -> bool:
    """Wait for a page condition and record the outcome instead of raising."""
    from playwright.async_api import TimeoutError as PlaywrightTimeout

    try:
        await page.wait_for_function(script, timeout=timeout)
    except PlaywrightTimeout:
        return phase.check(False, message, f"timed out after {timeout} ms")
    return phase.check(True, message)


class CCTVPlugin(Plugin):
    """Scenarios for the Security Camera integration."""

    name = "cctv"
    shipped_driver_id = True
    console_whitelist = ("status of 503",)
    scenario_entity = ".cameras"

    @asynccontextmanager
    async def fixtures(self, ctx: RunContext) -> AsyncIterator[Fixture]:
        """Fake cameras plus a seeded manual-source config with live views enabled."""
        cameras = FakeCameras(free_port())
        await cameras.start()
        cameras.device = {
            "identifier": IDENTIFIER,
            "name": "Home",
            "source_type": "manual",
            "use_webview": True,
            "webview_token": TOKEN,
            "webview_host": "127.0.0.1",
            "webview_port": free_port(),
            "cameras": [
                {"name": name, "url": f"http://127.0.0.1:{cameras.port}/cam/{i}.jpg"} for i, name in enumerate(NAMES, 1)
            ],
        }
        try:
            yield Fixture(config_files={"config.json": json.dumps([cameras.device])}, data=cameras)
        finally:
            await cameras.stop()

    def expected_entities(self, new_firmware: bool, fixture: Fixture) -> set[str]:
        """Media player always; the cameras viewer and one view per camera on new firmware."""
        ids = {f"media_player.{IDENTIFIER}"}
        if new_firmware:
            ids |= {f"webview.{IDENTIFIER}.cameras"}
            ids |= {f"webview.{IDENTIFIER}.camera_{i}" for i in range(1, len(NAMES) + 1)}
        return ids

    async def protocol_scenarios(self, session: Any, ctx: RunContext) -> None:
        """Web view options, old firmware filtering and the viewer HTTP endpoint."""
        phase = ctx.phase
        device = ctx.fixture.data.device
        by_type: dict[str, list[dict[str, Any]]] = {}
        for entity in session.new_entities:
            by_type.setdefault(entity["entity_type"], []).append(entity)
        ids = sorted(e["entity_id"] for e in by_type.get("webview", []))
        phase.check(
            ids == sorted(self.expected_entities(True, ctx.fixture) - {f"media_player.{IDENTIFIER}"}),
            f"cameras and per-camera web views exactly {ids}",
        )
        cameras = next((e for e in by_type.get("webview", []) if e["entity_id"].endswith(".cameras")), {})
        options = cameras.get("options", {})
        phase.check(options.get("url", "").endswith(f"/app/{IDENTIFIER}"), f"viewer url {options.get('url')}")
        auth = options.get("auth", {})
        phase.check(auth.get("type") == "header" and auth.get("header_value") == TOKEN, "auth header carries the token")
        phase.check(TOKEN not in options.get("url", ""), "token is not in the url")
        phase.check(options.get("buttons", {}).get("DPAD_RIGHT", {}).get("key") == "ArrowRight", "button map delivered")
        phase.check(
            options.get("device_api") is True and options.get("show_navigation") is False,
            "device_api on, navigation off",
        )
        phase.check(bool(by_type.get("media_player")) and bool(by_type.get("select")), "classic entities untouched")
        phase.check(
            bool([e for e in session.old_entities if e["entity_type"] == "media_player"]),
            "old firmware still gets the media player",
        )

        base = f"http://127.0.0.1:{device['webview_port']}"
        header = {"X-CCTV-Token": TOKEN}
        async with ClientSession() as http:
            response = await http.get(f"{base}/app/{IDENTIFIER}", headers=header)
            phase.check(response.status == 200, "viewer reachable on the advertised port with the header token")
            response = await http.get(f"{base}/app/{IDENTIFIER}")
            phase.check(response.status == 403, "viewer refuses requests without the token")
            for asset in ("app.js", "style.css"):
                response = await http.get(f"{base}/app/assets/{asset}")
                phase.check(response.status == 200, f"asset {asset} served")
            response = await http.get(f"{base}/app/assets/../../driver.json")
            phase.check(response.status in (403, 404), f"no path traversal ({response.status})")

    def browser_fixture(self, ctx: RunContext) -> Any:
        """Build the entities in-process so scenarios can read the stream server's viewer counts."""
        return self._in_process(ctx)

    @asynccontextmanager
    async def _in_process(self, ctx: RunContext) -> AsyncIterator[BrowserSetup]:
        sys.path.insert(0, str(ctx.repo.path))
        from uc_intg_cctv.config import CCTVConfig
        from uc_intg_cctv.device import CCTVDevice
        from uc_intg_cctv.stream import StreamServer
        from uc_intg_cctv.webview import create_webviews

        seed = dict(ctx.fixture.data.device, webview_port=0)
        config = CCTVConfig(**seed)
        device = CCTVDevice(config)
        entities = create_webviews(config, device)
        server = StreamServer.instance()
        await device.establish_connection()
        specs = [WebviewSpec(e.id, json.loads(json.dumps(dict(e.options)))) for e in entities]
        try:
            yield BrowserSetup(specs, {"server": server, "device": device})
        finally:
            await server.stop()

    async def browser_scenarios(self, page: Any, ctx: BrowserContext) -> None:
        """Cameras viewer: focus, grid, navigation keys, full screen, screen lifecycle, pause, offline tile, tour."""
        phase = ctx.phase
        server = ctx.setup_data["server"]
        broken = ctx.fixture.data.broken
        drained = await until(lambda: viewers(server) == 0, 20)
        phase.check(bool(drained), "no streams left open by the previous page")
        await page.goto(ctx.url)
        await expect(page, phase, LIVE, "viewer authenticated through the header token and went LIVE", 20000)
        phase.check(await page.evaluate("navigator.userAgent.includes('UCRemote')"), "mobile UCRemote user agent")
        phase.check(await page.evaluate("!!window.deviceHost"), "deviceHost present (device_api)")
        phase.check(await page.locator(".tile").count() == len(NAMES), f"{len(NAMES)} camera tiles")
        phase.check(await page.inner_text("#cam-name") == NAMES[0], "starts on first camera")
        await expect(page, phase, "document.querySelectorAll('.tile img.ok').length >= 3", "thumbnails loaded")
        await page.wait_for_timeout(2500)
        await ctx.screenshot(page, "cameras-1-focus")

        await page.keyboard.press("ArrowRight")
        await expect(
            page,
            phase,
            "document.getElementById('cam-name').textContent==='Driveway'",
            "ArrowRight (D-pad) switches to camera 2",
        )
        await expect(page, phase, LIVE, "camera 2 goes live")
        await page.wait_for_timeout(1500)
        phase.check(viewers(server) == 1, f"old stream released on switch (viewers={viewers(server)})")

        await page.locator(".tile").nth(3).click()
        await expect(
            page, phase, "document.getElementById('cam-name').textContent==='Garage'", "tapping a tile selects camera 4"
        )
        await expect(page, phase, LIVE, "camera 4 goes live")
        await page.wait_for_timeout(1500)
        phase.check(viewers(server) == 1, f"one stream while cycling (viewers={viewers(server)})")
        await ctx.screenshot(page, "cameras-2-garage")

        await page.keyboard.press("MediaTrackPrevious")
        await expect(
            page,
            phase,
            "document.getElementById('cam-name').textContent==='Back Yard'",
            "media prev key goes back one camera",
        )

        await page.keyboard.press("Enter")
        await expect(
            page, phase, "document.getElementById('app').classList.contains('mode-full')", "Enter opens full screen"
        )
        await page.wait_for_timeout(1200)
        await ctx.screenshot(page, "cameras-3-full")
        await page.click("#btn-rotate")
        await page.wait_for_timeout(800)
        await ctx.screenshot(page, "cameras-4-full-rotated")
        phase.check(
            await page.evaluate("document.getElementById('stage').classList.contains('rotated')"),
            "rotate toggles in full screen",
        )
        await page.click("#btn-rotate")
        await page.keyboard.press("Escape")
        await expect(
            page, phase, "document.getElementById('app').classList.contains('mode-focus')", "Escape leaves full screen"
        )

        await page.evaluate("window.__ucSim.setScreen('off')")
        phase.check(
            bool(await until(lambda: viewers(server) == 0, 8)), "screen off stops the stream (no viewers on server)"
        )
        phase.check(await page.inner_text("#live-label") == "PAUSED", "pill shows PAUSED while hidden")
        await page.evaluate("window.__ucSim.setScreen('on')")
        await expect(page, phase, LIVE, "screen on resumes the stream", 20000)

        await page.keyboard.press("ArrowDown")
        await expect(page, phase, "document.getElementById('app').classList.contains('paused')", "ArrowDown pauses")
        phase.check(bool(await until(lambda: viewers(server) == 0, 8)), "pause stops the stream")
        await ctx.screenshot(page, "cameras-5-paused")
        phase.check(
            await page.evaluate("document.querySelectorAll('.tile.live').length === 0"), "no live dot while paused"
        )
        phase.check(
            await page.evaluate(
                "!document.getElementById('veil').classList.contains('show')"
                " || document.getElementById('veil-title').textContent === 'Paused'"
            ),
            "paused shows frozen frame or the Paused card, never a Connecting card",
        )
        await page.keyboard.press("ArrowDown")
        await expect(page, phase, LIVE, "resume restarts the stream")

        importlib.import_module("uc_intg_cctv.stream").WEBVIEW_THUMB_TTL = 2
        broken.add(2)
        await expect(
            page,
            phase,
            "document.querySelectorAll('.tile.off').length >= 1",
            "broken camera is marked offline within 30 s",
            30000,
        )
        await ctx.screenshot(page, "cameras-6-offline-tile")
        broken.discard(2)

        before = await page.inner_text("#cam-name")
        await page.keyboard.press("ArrowUp")
        phase.check(
            await page.evaluate("document.getElementById('app').classList.contains('touring')"), "tour enabled with Up"
        )
        await expect(
            page,
            phase,
            f"document.getElementById('cam-name').textContent!=={json.dumps(before)}",
            "tour advances to the next camera",
            12000,
        )
        for _ in range(3):
            await page.keyboard.press("ArrowUp")

        await page.keyboard.press("ArrowRight")
        await page.wait_for_timeout(500)
        await page.reload()
        await expect(page, phase, LIVE, "reload comes back live (stored camera restored)", 20000)

    async def browser_finalize(self, ctx: RunContext, setup_data: Any) -> None:
        """Closing every browser must release all streams."""
        drained = await until(lambda: viewers(setup_data["server"]) == 0, 20)
        ctx.phase.check(bool(drained), "no viewers left after the browser closed")


PLUGIN = CCTVPlugin()
