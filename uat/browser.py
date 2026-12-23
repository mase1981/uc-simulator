"""Browser phase: load every web view entity through the Remote emulation proxy in headless Chromium."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from uat.common import Phase, RepoInfo
from uat.plugins import BrowserContext, BrowserSetup, Plugin, RunContext, WebviewSpec
from uat.protocol import NEW_FIRMWARE_TYPES, running_driver

SHIM = Path(__file__).resolve().parent.parent / "webview_shim.py"
VIEWPORT = {"width": 480, "height": 800}
PRESET_COLLAPSED = "try{sessionStorage.setItem('uc-sim-collapsed','1')}catch(e){}"
RECORD_EVENTS = """
window.__uatEvents = [];
for (const type of ['visibilitychange', 'freeze', 'resume']) {
  document.addEventListener(type, () => window.__uatEvents.push('doc:' + type));
}
for (const type of ['pagehide', 'pageshow']) {
  window.addEventListener(type, () => window.__uatEvents.push('win:' + type));
}
if (window.deviceHost) {
  for (const type of ['screenchange', 'suspend', 'resume']) {
    window.deviceHost.addEventListener(type, () => window.__uatEvents.push('host:' + type));
  }
}
window.__uatKeys = [];
window.addEventListener('keydown', (e) => window.__uatKeys.push(e.key), true);
"""
BUTTON_RESULT = {"key": "key", "function": "close", "pass": "pass"}


class ProxyProcess:
    """The webview_shim.py Remote emulation proxy running as a subprocess."""

    def __init__(self, options: dict[str, Any], out: Path, name: str) -> None:
        self.options = options
        self.out = out
        self.name = name
        self.url = ""
        self._process: asyncio.subprocess.Process | None = None
        self._drain: asyncio.Task | None = None
        self.lines: list[str] = []

    async def start(self) -> str:
        """Launch the proxy and return the proxied entity URL."""
        options_file = Path(tempfile.mkdtemp(prefix="uat-options-")) / f"{self.name}.json"
        options_file.write_text(json.dumps(self.options), encoding="utf-8")
        self._process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            str(SHIM),
            "--options",
            str(options_file),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert self._process.stdout is not None
        while True:
            line = await asyncio.wait_for(self._process.stdout.readline(), 20)
            if not line:
                raise RuntimeError("webview_shim exited before it was ready: " + " | ".join(self.lines[-5:]))
            text = line.decode(errors="replace").rstrip()
            self.lines.append(text)
            match = re.search(r"Proxy ready: (\S+)", text)
            if match:
                self.url = match.group(1)
                break
        self._drain = asyncio.create_task(self._drain_output())
        return self.url

    async def _drain_output(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        while True:
            line = await self._process.stdout.readline()
            if not line:
                return
            self.lines.append(line.decode(errors="replace").rstrip())

    async def stop(self) -> None:
        """Terminate the proxy."""
        if self._process and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), 10)
            except asyncio.TimeoutError:
                self._process.kill()
        if self._drain:
            self._drain.cancel()


def relevant_errors(errors: list[str], plugin: Plugin) -> list[str]:
    """Console and page errors that the plugin does not whitelist."""
    return [e for e in errors if not any(token in e for token in plugin.console_whitelist)]


def attach_error_listeners(page: Any, errors: list[str]) -> None:
    """Collect console errors and uncaught exceptions of a page."""
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("pageerror", lambda exc: errors.append(str(exc)))


async def generic_entity_checks(browser: Any, spec: WebviewSpec, url: str, ctx: BrowserContext, plugin: Plugin) -> None:
    """Page load, auth, deviceHost, screen lifecycle and button mapping for one web view."""
    phase = ctx.phase
    label = spec.entity_id
    context = await browser.new_context(viewport=VIEWPORT, device_scale_factor=1, has_touch=True)
    await context.add_init_script(PRESET_COLLAPSED)
    page = await context.new_page()
    errors: list[str] = []
    attach_error_listeners(page, errors)
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        phase.check(
            response is not None and response.status == 200,
            f"{label}: page loads with HTTP 200 through auth",
            f"status {response and response.status}",
        )
        await page.wait_for_load_state("load", timeout=15000)
        await asyncio.sleep(1.5)
        if spec.options.get("device_api"):
            phase.check(await page.evaluate("!!window.deviceHost"), f"{label}: deviceHost is present")
        phase.check(await page.evaluate("!!window.__ucSim"), f"{label}: Remote emulation shim is active")
        await page.evaluate(RECORD_EVENTS)
        await check_screen_lifecycle(page, label, phase, bool(spec.options.get("device_api")))
        await check_buttons(page, spec, label, phase)
        await ctx.screenshot(page, re.sub(r"[^A-Za-z0-9_.-]", "_", label))
    except Exception as error:  # noqa: BLE001 - report instead of aborting the other entities
        phase.crash(f"{label}: generic browser checks", error)
    finally:
        await context.close()
    bad = relevant_errors(errors, plugin)
    phase.check(not bad, f"{label}: no console or page errors", "; ".join(bad[:3]))


async def check_screen_lifecycle(page: Any, label: str, phase: Phase, device_api: bool) -> None:
    """Screen off then on must fire the same events the Remote fires."""
    await page.evaluate("window.__uatEvents.length = 0; window.__ucSim.setScreen('off')")
    events = await page.evaluate("window.__uatEvents")
    hidden = await page.evaluate("document.hidden")
    expected_off = {"doc:visibilitychange", "doc:freeze", "win:pagehide"} | (
        {"host:suspend", "host:screenchange"} if device_api else set()
    )
    phase.check(
        hidden and expected_off <= set(events),
        f"{label}: screen off hides the page and fires lifecycle events",
        f"events {events}",
    )
    await page.evaluate("window.__uatEvents.length = 0; window.__ucSim.setScreen('on')")
    events = await page.evaluate("window.__uatEvents")
    hidden = await page.evaluate("document.hidden")
    expected_on = {"doc:visibilitychange", "doc:resume", "win:pageshow"} | (
        {"host:resume", "host:screenchange"} if device_api else set()
    )
    phase.check(
        not hidden and expected_on <= set(events),
        f"{label}: screen on resumes the page and fires lifecycle events",
        f"events {events}",
    )
    await asyncio.sleep(1.0)


async def check_buttons(page: Any, spec: WebviewSpec, label: str, phase: Phase) -> None:
    """Every mapped physical button must produce the configured key event or action."""
    buttons = spec.options.get("buttons") or {}
    if not buttons:
        phase.skip(f"{label}: button mapping", "entity maps no buttons")
        return
    problems = []
    for name, entry in buttons.items():
        await page.evaluate("window.__uatKeys.length = 0")
        result = await page.evaluate("(name) => window.__ucSim.pressButton(name)", name)
        keys = await page.evaluate("window.__uatKeys")
        action = entry.get("action")
        if result != BUTTON_RESULT.get(action, "unsupported"):
            problems.append(f"{name}: action {action} gave {result}")
        elif action == "key" and keys[:1] != [entry.get("key")]:
            problems.append(f"{name}: expected key {entry.get('key')} got {keys}")
    phase.check(
        not problems, f"{label}: {len(buttons)} button mappings produce their key events", "; ".join(problems[:4])
    )


async def driver_entities(ctx: RunContext, stack: AsyncExitStack) -> BrowserSetup:
    """Web view entities as announced by the real driver process."""
    session = await stack.enter_async_context(running_driver(ctx.repo, ctx.fixture, ctx.out))
    entities = await session.entities(NEW_FIRMWARE_TYPES) or []
    specs = [WebviewSpec(e["entity_id"], e.get("options") or {}) for e in entities if e.get("entity_type") == "webview"]
    return BrowserSetup(specs)


async def run(repo: RepoInfo, plugin: Plugin | None, phase: Phase, out: Path) -> None:
    """Run the browser phase."""
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        phase.check(False, "playwright is installed", "pip install playwright && playwright install chromium")
        return
    plugin = plugin or Plugin()
    ctx = RunContext(repo, out, phase)
    async with AsyncExitStack() as stack:
        ctx.fixture = await stack.enter_async_context(plugin.fixtures(ctx))
        custom = plugin.browser_fixture(ctx)
        setup = await stack.enter_async_context(custom) if custom is not None else await driver_entities(ctx, stack)
        if not setup.entities:
            phase.skip("web view entities", "the driver exposes no web view entities")
            return
        phase.check(True, f"{len(setup.entities)} web view entities to test")
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            try:
                scenario_errors: list[str] = []
                proxies: list[ProxyProcess] = []
                for index, spec in enumerate(setup.entities):
                    proxy = ProxyProcess(spec.options, out, f"entity{index}")
                    proxies.append(proxy)
                    try:
                        url = await proxy.start()
                    except Exception as error:  # noqa: BLE001
                        phase.crash(f"{spec.entity_id}: start Remote emulation proxy", error)
                        continue
                    bctx = BrowserContext(repo, out, phase, ctx.fixture, spec, url, setup.data)
                    await generic_entity_checks(browser, spec, url, bctx, plugin)
                    if plugin.scenario_entity is None or spec.entity_id.endswith(plugin.scenario_entity):
                        await run_scenarios(browser, plugin, bctx, scenario_errors)
                bad = relevant_errors(scenario_errors, plugin)
                phase.check(not bad, "plugin scenarios raise no console or page errors", "; ".join(bad[:3]))
            finally:
                await browser.close()
                for proxy in proxies:
                    await proxy.stop()
        try:
            await plugin.browser_finalize(ctx, setup.data)
        except Exception as error:  # noqa: BLE001
            phase.crash("plugin browser finalize", error)


async def run_scenarios(browser: Any, plugin: Plugin, bctx: BrowserContext, errors: list[str]) -> None:
    """Run the plugin's scenarios on a fresh page; the plugin navigates to ``ctx.url`` itself."""
    context = await browser.new_context(viewport=VIEWPORT, device_scale_factor=1, has_touch=True)
    await context.add_init_script(PRESET_COLLAPSED)
    page = await context.new_page()
    attach_error_listeners(page, errors)
    try:
        await plugin.browser_scenarios(page, bctx)
    except Exception as error:  # noqa: BLE001
        bctx.phase.crash(f"{bctx.entity.entity_id if bctx.entity else '?'}: plugin browser scenarios", error)
    finally:
        await context.close()
