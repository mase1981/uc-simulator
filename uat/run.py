"""Command line entry point of the UAT harness.

python uat/run.py --repo <integration checkout> [--integration name] [--phases static,protocol,browser]
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from uat.common import PHASES, Report, detect_repo  # noqa: E402
from uat.plugins import load_plugin  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    """Command line arguments."""
    parser = argparse.ArgumentParser(description="UAT harness for Unfolded Circle integrations")
    parser.add_argument("--repo", required=True, type=Path, help="path to the integration checkout")
    parser.add_argument("--integration", help="integration name (default: detected from driver.json)")
    parser.add_argument("--phases", default=",".join(PHASES), help="comma separated: static,protocol,browser")
    parser.add_argument("--out", type=Path, default=Path.cwd() / "uat-out", help="output directory")
    parser.add_argument("--no-browser", action="store_true", help="skip the browser phase")
    return parser


def select_phases(raw: str, no_browser: bool) -> list[str]:
    """Validate the phase list, keeping the canonical order."""
    wanted = [p.strip() for p in raw.split(",") if p.strip()]
    unknown = [p for p in wanted if p not in PHASES]
    if unknown:
        raise SystemExit(f"unknown phase(s): {', '.join(unknown)} (choose from {', '.join(PHASES)})")
    return [p for p in PHASES if p in wanted and not (no_browser and p == "browser")]


def execute(repo: Path, integration: str | None, phases: list[str], out: Path) -> Report:
    """Run the selected phases and write the report files."""
    info = detect_repo(repo, integration)
    plugin = load_plugin(info.integration)
    report = Report(integration=info.integration)
    out.mkdir(parents=True, exist_ok=True)
    print(f"UAT {info.integration} ({info.path}) plugin={'yes' if plugin else 'none'} phases={','.join(phases)}")
    for name in phases:
        phase = report.phase(name)
        try:
            if name == "static":
                from uat import static_checks

                static_checks.run(info, plugin, phase)
            elif name == "protocol":
                from uat import protocol

                asyncio.run(protocol.run(info, plugin, phase, out))
            else:
                from uat import browser

                asyncio.run(browser.run(info, plugin, phase, out))
        except Exception as error:  # noqa: BLE001 - a crashing phase is a failure, not a harness crash
            phase.crash(f"{name} phase crashed", error)
    report.write(out)
    return report


def main(argv: list[str] | None = None) -> int:
    """Run the harness and return the process exit code."""
    args = build_parser().parse_args(argv)
    if not args.repo.is_dir():
        raise SystemExit(f"repo not found: {args.repo}")
    report = execute(args.repo, args.integration, select_phases(args.phases, args.no_browser), args.out)
    counts = report.counts()
    verdict = "PASSED" if report.passed else "FAILED"
    print(f"\n{verdict}:{counts['pass']} pass, {counts['fail']} fail, {counts['warn']} warn, {counts['skip']} skip")
    print(f"report: {args.out / 'report.md'}")
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
