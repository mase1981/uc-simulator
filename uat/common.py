"""Shared result model, report writers and repository detection for the UAT harness."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import socket
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

PASS, FAIL, WARN, SKIP = "pass", "fail", "warn", "skip"
PHASES = ("static", "protocol", "browser")
_LABELS = {PASS: "PASS", FAIL: "FAIL", WARN: "WARN", SKIP: "SKIP"}


@dataclass
class Check:
    """One recorded assertion."""

    phase: str
    name: str
    status: str
    detail: str = ""
    seconds: float = 0.0


class Phase:
    """Records and prints the checks of a single phase."""

    def __init__(self, report: "Report", name: str) -> None:
        self.report = report
        self.name = name
        self._last = time.monotonic()

    def add(self, status: str, name: str, detail: str = "") -> bool:
        """Record a check and print its PASS/FAIL/WARN/SKIP line."""
        now = time.monotonic()
        self.report.checks.append(Check(self.name, name, status, detail, now - self._last))
        self._last = now
        suffix = f" ({detail})" if detail and status != PASS else ""
        print(f"{_LABELS[status]} [{self.name}] {name}{suffix}", flush=True)
        return status != FAIL

    def check(self, condition: Any, name: str, detail: str = "") -> bool:
        """Record PASS when the condition is truthy, FAIL otherwise."""
        return self.add(PASS if condition else FAIL, name, detail)

    def warn(self, name: str, detail: str = "") -> bool:
        """Record a non-failing warning."""
        return self.add(WARN, name, detail)

    def skip(self, name: str, detail: str = "") -> bool:
        """Record a skipped check."""
        return self.add(SKIP, name, detail)

    def crash(self, name: str, error: BaseException) -> None:
        """Record an unexpected exception as a failure."""
        tail = "".join(traceback.format_exception_only(type(error), error)).strip()
        self.add(FAIL, name, tail)
        traceback.print_exception(error)


@dataclass
class Report:
    """All checks of one harness run."""

    integration: str = ""
    checks: list[Check] = field(default_factory=list)

    def phase(self, name: str) -> Phase:
        """Start recording a phase."""
        return Phase(self, name)

    @property
    def failures(self) -> list[Check]:
        """Checks with FAIL status."""
        return [c for c in self.checks if c.status == FAIL]

    @property
    def passed(self) -> bool:
        """True when nothing failed."""
        return not self.failures

    def counts(self, phase: str | None = None) -> dict[str, int]:
        """Number of checks per status, optionally for one phase."""
        result = {PASS: 0, FAIL: 0, WARN: 0, SKIP: 0}
        for check in self.checks:
            if phase is None or check.phase == phase:
                result[check.status] += 1
        return result

    def markdown(self) -> str:
        """Render the report as Markdown."""
        verdict = "PASSED" if self.passed else "FAILED"
        lines = [f"# UAT report: {self.integration or 'unknown'} - {verdict}", ""]
        phases = list(dict.fromkeys(c.phase for c in self.checks))
        lines += ["| Phase | Pass | Fail | Warn | Skip |", "|---|---|---|---|---|"]
        for phase in phases:
            c = self.counts(phase)
            lines.append(f"| {phase} | {c[PASS]} | {c[FAIL]} | {c[WARN]} | {c[SKIP]} |")
        for phase in phases:
            lines += ["", f"## {phase}", ""]
            for check in (c for c in self.checks if c.phase == phase):
                detail = f" - {check.detail}" if check.detail else ""
                lines.append(f"- **{_LABELS[check.status]}** {check.name}{detail}")
        return "\n".join(lines) + "\n"

    def junit(self) -> str:
        """Render the report as JUnit XML."""
        root = ET.Element("testsuites", name="uat")
        for phase in dict.fromkeys(c.phase for c in self.checks):
            counts = self.counts(phase)
            suite = ET.SubElement(
                root,
                "testsuite",
                name=f"uat.{phase}",
                tests=str(sum(counts.values())),
                failures=str(counts[FAIL]),
                skipped=str(counts[SKIP]),
            )
            for check in (c for c in self.checks if c.phase == phase):
                case = ET.SubElement(
                    suite, "testcase", classname=f"uat.{phase}", name=check.name, time=f"{check.seconds:.3f}"
                )
                if check.status == FAIL:
                    ET.SubElement(case, "failure", message=check.detail or check.name).text = check.detail
                elif check.status == SKIP:
                    ET.SubElement(case, "skipped", message=check.detail)
                elif check.status == WARN:
                    ET.SubElement(case, "system-out").text = f"WARN {check.detail}"
        return ET.tostring(root, encoding="unicode", xml_declaration=True)

    def write(self, out: Path) -> None:
        """Write report.md and junit.xml into the output directory."""
        out.mkdir(parents=True, exist_ok=True)
        (out / "report.md").write_text(self.markdown(), encoding="utf-8")
        (out / "junit.xml").write_text(self.junit(), encoding="utf-8")


_PREFIXES = ("uc-intg-", "uc_intg_", "intg_", "intg-")


def normalise_name(raw: str) -> str:
    """Reduce a driver id or package name to the short integration name."""
    name = raw
    for prefix in _PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    return name.replace("-", "_")


@dataclass
class RepoInfo:
    """What the harness knows about the integration checkout under test."""

    path: Path
    integration: str
    driver: dict[str, Any] | None
    package: str | None

    @property
    def driver_id(self) -> str:
        """The driver_id from driver.json."""
        return str((self.driver or {}).get("driver_id", ""))

    @property
    def version(self) -> str:
        """The version from driver.json."""
        return str((self.driver or {}).get("version", ""))


def find_package(repo: Path) -> str | None:
    """Locate the uc_intg_* package directory."""
    for candidate in sorted(repo.glob("uc_intg_*")):
        if candidate.is_dir() and (candidate / "__init__.py").exists():
            return candidate.name
    return None


def detect_repo(path: Path, integration: str | None = None) -> RepoInfo:
    """Inspect an integration checkout."""
    path = path.resolve()
    driver = None
    try:
        data = json.loads((path / "driver.json").read_text(encoding="utf-8"))
        driver = data if isinstance(data, dict) else None
    except (OSError, ValueError):
        pass
    package = find_package(path)
    name = integration
    if not name:
        if driver and driver.get("driver_id"):
            name = normalise_name(str(driver["driver_id"]))
        elif package:
            name = normalise_name(package)
        else:
            name = re.sub(r"[^a-z0-9_]", "_", path.name.lower())
    return RepoInfo(path, normalise_name(name), driver, package)


def free_port() -> int:
    """Return a currently free TCP port on localhost."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def until(predicate, timeout: float = 10.0, step: float = 0.2):
    """Poll a sync or async predicate until truthy; returns its value or None on timeout."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if inspect.isawaitable(value):
            value = await value
        if value:
            return value
        await asyncio.sleep(step)
    return None
