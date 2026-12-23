"""Protocol phase: run the real driver and talk to it like a Remote over the integration WebSocket API."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from uat.common import Phase, RepoInfo, free_port
from uat.plugins import Fixture, Plugin, RunContext

ALL_TYPES = ["button", "climate", "cover", "light", "media_player", "remote", "select", "sensor", "switch"]
NEW_TYPES = ["number", "webview"]
NEW_FIRMWARE_TYPES = ALL_TYPES + NEW_TYPES
ID_PATTERN = re.compile(r"^[a-z_]+(\.[^.\s:/]+)+$")
STARTUP_TIMEOUT = 40.0


class DriverSession:
    """A running driver subprocess plus helpers to query it as a Remote would."""

    def __init__(self, port: int, process: subprocess.Popen, config_dir: Path, log_path: Path) -> None:
        self.port = port
        self.process = process
        self.config_dir = config_dir
        self.log_path = log_path
        self.new_entities: list[dict[str, Any]] = []
        self.old_entities: list[dict[str, Any]] = []

    @property
    def url(self) -> str:
        """WebSocket URL of the driver."""
        return f"ws://127.0.0.1:{self.port}/ws"

    def log_tail(self, lines: int = 25) -> str:
        """Last lines of the driver log, for failure details."""
        try:
            return "\n".join(self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:])
        except OSError:
            return ""

    async def request(self, msg: str, msg_data: Any = None, supported: list[str] | None = None, timeout: float = 25.0):
        """Send one request and return the response message (or None on timeout).

        The driver's own get_supported_entity_types query is answered with ``supported``;
        None leaves it unanswered like a firmware that predates the query.
        """
        import websockets

        async with websockets.connect(self.url, open_timeout=10) as ws:
            request = {"kind": "req", "id": 1, "msg": msg}
            if msg_data is not None:
                request["msg_data"] = msg_data
            await ws.send(json.dumps(request))
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                try:
                    raw = await asyncio.wait_for(ws.recv(), max(end - time.monotonic(), 0.1))
                except asyncio.TimeoutError:
                    return None
                message = json.loads(raw)
                if message.get("kind") == "req" and message.get("msg") == "get_supported_entity_types":
                    if supported is not None:
                        reply = {"kind": "resp", "req_id": message["id"], "code": 200}
                        reply.update({"msg": "supported_entity_types", "msg_data": supported})
                        await ws.send(json.dumps(reply))
                elif message.get("kind") == "resp" and message.get("req_id") == 1:
                    return message
        return None

    async def entities(self, supported: list[str] | None) -> list[dict[str, Any]] | None:
        """get_available_entities as seen by a Remote supporting the given entity types."""
        response = await self.request("get_available_entities", supported=supported)
        if response is None:
            return None
        data = response.get("msg_data") or []
        return data.get("available_entities", data) if isinstance(data, dict) else data


def driver_environment(port: int, config_dir: Path, repo: Path, fixture: Fixture) -> dict[str, str]:
    """Environment of the driver process."""
    env = dict(os.environ)
    env.update(
        UC_INTEGRATION_INTERFACE="127.0.0.1",
        UC_INTEGRATION_HTTP_PORT=str(port),
        UC_CONFIG_HOME=str(config_dir),
        UC_DISABLE_MDNS_PUBLISH="true",
        UC_LOG_LEVEL="INFO",
        PYTHONUNBUFFERED="1",
        PYTHONPATH=os.pathsep.join(filter(None, [str(repo), env.get("PYTHONPATH", "")])),
    )
    env.update(fixture.env)
    return env


@asynccontextmanager
async def running_driver(repo: RepoInfo, fixture: Fixture, out: Path) -> AsyncIterator[DriverSession]:
    """Start `python -m <package>` against a seeded config directory and wait until it answers."""
    config_dir = Path(tempfile.mkdtemp(prefix=f"uat-{repo.integration}-"))
    for name, text in fixture.config_files.items():
        (config_dir / name).write_text(text, encoding="utf-8")
    port = free_port()
    out.mkdir(parents=True, exist_ok=True)
    log_path = out / "driver.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [sys.executable, "-u", "-m", repo.package or ""],
            cwd=str(repo.path),
            env=driver_environment(port, config_dir, repo.path, fixture),
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    session = DriverSession(port, process, config_dir, log_path)
    try:
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while time.monotonic() < deadline and process.poll() is None:
            try:
                if await session.request("get_driver_version", timeout=3) is not None:
                    break
            except Exception:  # noqa: BLE001 - the driver is still starting
                pass
            await asyncio.sleep(0.5)
        yield session
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                await asyncio.get_running_loop().run_in_executor(None, process.wait, 10)
            except subprocess.TimeoutExpired:
                process.kill()


def check_entity_ids(entities: list[dict[str, Any]], phase: Phase) -> None:
    """Entity ids must be '<type>.<device>.<name>' with dot separators."""
    bad = [
        e.get("entity_id", "?")
        for e in entities
        if not ID_PATTERN.match(e.get("entity_id", "")) or e["entity_id"].split(".")[0] != e.get("entity_type")
    ]
    phase.check(not bad, "entity ids use '.' separators and start with their type", f"bad: {bad[:5]}")


async def run(repo: RepoInfo, plugin: Plugin | None, phase: Phase, out: Path) -> None:
    """Run the protocol phase."""
    if not repo.package:
        phase.check(False, "driver package found")
        return
    if not (repo.path / repo.package / "__main__.py").exists():
        phase.check(False, f"{repo.package} is runnable with python -m", "missing __main__.py")
        return
    plugin = plugin or Plugin()
    ctx = RunContext(repo, out, phase)
    async with plugin.fixtures(ctx) as fixture:
        ctx.fixture = fixture
        async with running_driver(repo, fixture, out) as session:
            if session.process.poll() is not None:
                phase.check(False, "driver process starts", session.log_tail())
                return
            await run_checks(session, repo, plugin, ctx)


async def run_checks(session: DriverSession, repo: RepoInfo, plugin: Plugin, ctx: RunContext) -> None:
    """Assertions against a running driver."""
    phase = ctx.phase
    version = await session.request("get_driver_version")
    phase.check(version is not None and version.get("code") == 200, "driver answers get_driver_version")
    if version:
        reported = ((version.get("msg_data") or {}).get("version") or {}).get("driver")
        phase.check(reported == repo.version, f"driver reports version {repo.version}", f"reported {reported}")
    state = await session.request("get_device_state")
    reported_state = (state or {}).get("msg_data", {})
    state_value = reported_state.get("state") if isinstance(reported_state, dict) else None
    phase.check(
        state_value in ("CONNECTED", "DISCONNECTED", "CONNECTING"), "driver reports a sane state", str(state_value)
    )

    new = await session.entities(NEW_FIRMWARE_TYPES)
    phase.check(new is not None, "driver answers get_available_entities (new firmware)")
    new = new or []
    check_entity_ids(new, phase)
    expected_new = plugin.expected_entities(True, ctx.fixture)
    found = {e["entity_id"] for e in new}
    phase.check(
        expected_new <= found, "new firmware receives every expected entity", f"missing {sorted(expected_new - found)}"
    )

    old = await session.entities(ALL_TYPES)
    phase.check(old is not None, "driver answers get_available_entities (old firmware)")
    old = old or []
    leaked = [e["entity_id"] for e in old if e.get("entity_type") in NEW_TYPES]
    phase.check(not leaked, "old firmware is never sent web view or number entities", f"leaked {leaked}")
    expected_old = plugin.expected_entities(False, ctx.fixture)
    found_old = {e["entity_id"] for e in old}
    phase.check(
        expected_old <= found_old,
        "old firmware still receives the other entities",
        f"missing {sorted(expected_old - found_old)}",
    )

    session.new_entities = new
    session.old_entities = old
    try:
        await plugin.protocol_scenarios(session, ctx)
    except Exception as error:  # noqa: BLE001 - a crashing scenario must fail the phase, not the run
        phase.crash("plugin protocol scenarios", error)
