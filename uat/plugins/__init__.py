"""Plugin API: per-integration fixtures, expected entities and scenarios."""

from __future__ import annotations

import importlib
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from uat.common import Phase, RepoInfo


@dataclass
class Fixture:
    """What a plugin seeds before the driver starts.

    ``config_files`` are written into UC_CONFIG_HOME, ``env`` is added to the driver environment and
    ``data`` is free-form state handed back to the plugin's scenarios.
    """

    config_files: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    data: Any = None


@dataclass
class WebviewSpec:
    """A web view entity as the Remote would receive it."""

    entity_id: str
    options: dict[str, Any]


@dataclass
class BrowserSetup:
    """Web view entities supplied by the plugin instead of the real driver process."""

    entities: list[WebviewSpec]
    data: Any = None


@dataclass
class RunContext:
    """Run-wide state shared with plugin hooks."""

    repo: RepoInfo
    out: Path
    phase: Phase
    fixture: Fixture = field(default_factory=Fixture)


@dataclass
class BrowserContext(RunContext):
    """Per-entity state handed to browser scenarios."""

    entity: WebviewSpec | None = None
    url: str = ""
    setup_data: Any = None
    errors: list[str] = field(default_factory=list)

    async def screenshot(self, page: Any, name: str) -> None:
        """Save a screenshot below the output directory."""
        shots = self.out / "screenshots"
        shots.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(shots / f"{name}.png"))


class Plugin:
    """Base class for integration plugins; every hook has a safe default."""

    name = ""
    shipped_driver_id = False
    require_version_bump = True
    secret_allowlist: tuple[str, ...] = ()
    console_whitelist: tuple[str, ...] = ()
    scenario_entity: str | None = None

    @asynccontextmanager
    async def fixtures(self, ctx: RunContext) -> AsyncIterator[Fixture]:
        """Start fake devices and yield the config seed for the driver."""
        yield Fixture()

    def expected_entities(self, new_firmware: bool, fixture: Fixture) -> set[str]:
        """Entity ids the driver must offer to a Remote with (new) or without web view/number support."""
        return set()

    async def protocol_scenarios(self, session: Any, ctx: RunContext) -> None:
        """Extra protocol assertions against a running driver."""

    def browser_fixture(self, ctx: RunContext) -> Any:
        """Return an async context manager yielding BrowserSetup, or None to use the real driver's entities."""
        return None

    async def browser_scenarios(self, page: Any, ctx: BrowserContext) -> None:
        """Scenarios for the entity matching ``scenario_entity``; the page is blank, navigate to ``ctx.url``."""

    async def browser_finalize(self, ctx: RunContext, setup_data: Any) -> None:
        """Assertions after every browser has been closed."""


def load_plugin(integration: str) -> Plugin | None:
    """Return the plugin registered for an integration, or None."""
    module_name = integration.replace("-", "_")
    if not module_name.isidentifier() or module_name.startswith("_"):
        return None
    try:
        module = importlib.import_module(f"uat.plugins.{module_name}")
    except ModuleNotFoundError as error:
        if error.name == f"uat.plugins.{module_name}":
            return None
        raise
    plugin = getattr(module, "PLUGIN", None)
    return plugin if isinstance(plugin, Plugin) else None
