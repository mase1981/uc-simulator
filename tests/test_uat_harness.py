"""Offline tests of the UAT harness itself: static checks on fixture repos, plugins and reports."""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# pylint: disable=wrong-import-position
from uat import static_checks  # noqa: E402
from uat.common import (  # noqa: E402
    FAIL,
    PASS,
    SKIP,
    WARN,
    Report,
    detect_repo,
    normalise_name,
)
from uat.plugins import Plugin, load_plugin  # noqa: E402
from uat.run import execute, select_phases  # noqa: E402

BUILD_YML = """\
jobs:
  build:
    steps:
      - run: |
          pyinstaller --add-data driver.json:. --add-data uc_intg_demo/web:uc_intg_demo/web \\
            --hidden-import uc_intg_demo.driver --hidden-import uc_intg_demo.device uc_intg_demo/__init__.py
  docker:
    steps:
      - uses: docker/build-push-action@v7
        env:
          DOCKER_BUILD_RECORD_UPLOAD: false
  release:
    steps:
      - uses: actions/download-artifact@v8
        with:
          pattern: uc-intg-*
"""
REQUIREMENTS = "ucapi-framework>=1.10.0\nucapi>=0.8.0\naiohttp>=3.9.0\n"
PYPROJECT = """\
[project]
name = "uc-intg-demo"
dependencies = [
    "ucapi-framework>=1.10.0",
    "ucapi>=0.8.0",
    "aiohttp>=3.9.0",
]

[tool.setuptools.package-data]
uc_intg_demo = ["web/*"]
"""
GITIGNORE = "tests/\nsimulator/\n.claude/\nknowledge-base/\n*.knowledge.md\n"
FILES = {
    "driver.json": json.dumps({"driver_id": "intg_demo", "version": "1.2.0"}),
    "requirements.txt": REQUIREMENTS,
    "pyproject.toml": PYPROJECT,
    "README.md": "# demo\n",
    ".gitignore": GITIGNORE,
    ".github/workflows/build.yml": BUILD_YML,
    "uc_intg_demo/__init__.py": "",
    "uc_intg_demo/__main__.py": "",
    "uc_intg_demo/driver.py": "from uc_intg_demo import device\nfrom ucapi_framework import WebViewEntity\n",
    "uc_intg_demo/device.py": "",
    "uc_intg_demo/web/index.html": "<html></html>",
}


def git(repo: Path, *args: str) -> None:
    """Run git quietly in a fixture repo."""
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


def make_repo(root: Path, overrides: dict | None = None, commit: bool = True) -> Path:
    """Create a passing fixture integration repo; overrides map path -> text (None removes the file)."""
    files = dict(FILES)
    files.update(overrides or {})
    repo = root / "uc-intg-demo"
    for name, text in files.items():
        if text is None:
            continue
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(root, "init", str(repo))
    if commit:
        git(repo, "add", "-Af")
        git(repo, "commit", "-m", "init")
    return repo


def static_results(repo: Path, plugin: Plugin | None = None) -> dict[str, str]:
    """Run the static phase and return {check name: status}."""
    report = Report()
    with contextlib.redirect_stdout(io.StringIO()):
        static_checks.run(detect_repo(repo), plugin, report.phase("static"))
    return {c.name: c.status for c in report.checks}


class StaticChecksTest(unittest.TestCase):
    """Static phase on small fixture repositories."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def failures(self, overrides=None, plugin=None):
        """Names of the failing checks for a fixture variant."""
        self.count = getattr(self, "count", 0) + 1
        results = static_results(make_repo(self.root / f"r{self.count}", overrides), plugin)
        return [name for name, status in results.items() if status == FAIL]

    def test_clean_repo_passes(self):
        self.assertEqual(self.failures(), [])

    def test_port_field_fails(self):
        driver = json.dumps({"driver_id": "intg_demo", "version": "1.2.0", "port": 9090})
        self.assertIn("driver.json has no 'port' field", self.failures({"driver.json": driver}))

    def test_uc_prefix_fails_or_warns_with_plugin(self):
        driver = json.dumps({"driver_id": "uc_intg_demo", "version": "1.2.0"})
        self.assertIn("driver_id avoids the reserved 'uc_' prefix", self.failures({"driver.json": driver}))
        shipped = Plugin()
        shipped.shipped_driver_id = True
        results = static_results(make_repo(self.root / "p", {"driver.json": driver}), shipped)
        self.assertEqual(results["driver_id prefix"], WARN)

    def test_bad_version_fails(self):
        driver = json.dumps({"driver_id": "intg_demo", "version": "1.2"})
        self.assertIn("version '1.2' is semver", self.failures({"driver.json": driver}))

    def test_dependency_mismatch_fails(self):
        pyproject = PYPROJECT.replace('    "aiohttp>=3.9.0",\n', "")
        self.assertIn(
            "every requirements.txt package is in pyproject.toml", self.failures({"pyproject.toml": pyproject})
        )
        pinned = REQUIREMENTS.replace("aiohttp>=3.9.0", "aiohttp==3.8.0")
        self.assertIn("dependency versions are compatible", self.failures({"requirements.txt": pinned}))

    def test_old_framework_fails_when_webview_used(self):
        old = REQUIREMENTS.replace("ucapi-framework>=1.10.0", "ucapi-framework>=1.9.0")
        self.assertIn("requirements.txt requires ucapi-framework>=1.10", self.failures({"requirements.txt": old}))

    def test_build_workflow_rules(self):
        no_web = BUILD_YML.replace("--add-data uc_intg_demo/web:uc_intg_demo/web", "")
        self.assertIn(
            "build.yml bundles the web directory (--add-data uc_intg_demo/web:uc_intg_demo/web)",
            self.failures({".github/workflows/build.yml": no_web}),
        )
        no_record = BUILD_YML.replace("DOCKER_BUILD_RECORD_UPLOAD: false", "FOO: bar")
        self.assertIn(
            "build.yml disables the docker build record upload",
            self.failures({".github/workflows/build.yml": no_record}),
        )
        no_pattern = BUILD_YML.replace("pattern: uc-intg-*", "name: x")
        self.assertIn(
            "build.yml download-artifact uses pattern uc-intg-*",
            self.failures({".github/workflows/build.yml": no_pattern}),
        )

    def test_missing_hidden_import_fails(self):
        extra = {"uc_intg_demo/stream.py": ""}
        self.assertIn("every package module is a --hidden-import in build.yml", self.failures(extra))

    def test_package_data_without_web_fails(self):
        self.assertIn(
            "pyproject package-data includes web/*",
            self.failures({"pyproject.toml": PYPROJECT.replace("web/*", "x/*")}),
        )

    def test_relative_import_fails(self):
        self.assertIn(
            "package uses absolute imports only and parses",
            self.failures({"uc_intg_demo/device.py": "from . import driver\n"}),
        )

    def test_tracked_test_files_fail(self):
        for name in ("tests/test_x.py", "uc_intg_demo/test_helper.py", ".claude/notes.md", "simulator/run.py"):
            with self.subTest(name=name):
                repo = make_repo(self.root / name.replace("/", "_"), {name: "x = 1\n"})
                results = static_results(repo)
                self.assertEqual(results["no tests, simulator or knowledge files are tracked"], FAIL)

    def test_secret_detected_unless_allowlisted(self):
        leaked = {"uc_intg_demo/device.py": 'API_TOKEN = "abcd1234efgh5678"\n'}
        self.assertIn("no secret-looking strings in tracked files", self.failures(leaked))
        allow = Plugin()
        allow.secret_allowlist = ("uc_intg_demo/device.py",)
        self.assertEqual(self.failures(leaked, allow), [])

    def test_gitignore_and_readme_required(self):
        self.assertIn(".gitignore has the required entries", self.failures({".gitignore": "*.pyc\n"}))
        self.assertIn("README.md exists", self.failures({"README.md": None}))

    def test_version_must_exceed_latest_tag(self):
        repo = make_repo(self.root)
        git(repo, "tag", "-m", "release", "v1.2.0")
        git(repo, "commit", "--allow-empty", "-m", "next")
        results = static_results(repo)
        self.assertEqual(results["version 1.2.0 is newer than latest tag v1.2.0"], FAIL)
        driver = json.dumps({"driver_id": "intg_demo", "version": "1.3.0"})
        (repo / "driver.json").write_text(driver, encoding="utf-8")
        self.assertEqual(static_results(repo)["version 1.3.0 is newer than latest tag v1.2.0"], PASS)

    def test_head_at_release_tag_passes(self):
        repo = make_repo(self.root)
        git(repo, "tag", "-m", "release", "v1.2.0")
        self.assertEqual(static_results(repo)["HEAD is the tagged release v1.2.0"], PASS)

    def test_not_a_git_checkout_skips_git_checks(self):
        plain = self.root / "plain"
        plain.mkdir()
        (plain / "driver.json").write_text(FILES["driver.json"], encoding="utf-8")
        self.assertEqual(static_results(plain)["git hygiene checks"], SKIP)


class HelpersTest(unittest.TestCase):
    """Version and requirement parsing."""

    def test_spec_admits(self):
        self.assertTrue(static_checks.spec_admits(">=1.10.0", "1.10.0"))
        self.assertTrue(static_checks.spec_admits(">=3.9,<4", "3.13.3"))
        self.assertFalse(static_checks.spec_admits(">=1.10.0", "1.9.5"))
        self.assertTrue(static_checks.spec_admits("==14.1.0", "14.1.0"))
        self.assertTrue(static_checks.spec_admits("~=3.13.3", "3.13.9"))
        self.assertFalse(static_checks.spec_admits("~=3.13.3", "3.14.0"))
        self.assertTrue(static_checks.spec_admits("", "1.0.0"))

    def test_version_ordering(self):
        key = static_checks.version_key
        self.assertGreater(key("2.10.0"), key("2.9.9"))
        self.assertGreater(key("2.5.0"), key("2.5.0-beta.1"))
        self.assertEqual(key("2.5"), key("2.5.0"))

    def test_parse_requirement(self):
        self.assertEqual(static_checks.parse_requirement("Pillow>=10.0.0  # img"), ("pillow", ">=10.0.0"))
        self.assertEqual(
            static_checks.parse_requirement("zeroconf[x] >= 0.132 ; python_version>'3'"), ("zeroconf", ">=0.132")
        )
        self.assertIsNone(static_checks.parse_requirement("-r other.txt"))

    def test_name_detection(self):
        self.assertEqual(normalise_name("uc-intg-cctv"), "cctv")
        self.assertEqual(normalise_name("intg_epson_pjlink"), "epson_pjlink")
        self.assertEqual(normalise_name("uc_intg_hdfury"), "hdfury")


class PluginTest(unittest.TestCase):
    """Plugin discovery."""

    def test_cctv_plugin_loads(self):
        plugin = load_plugin("cctv")
        self.assertIsNotNone(plugin)
        self.assertEqual(plugin.name, "cctv")
        self.assertTrue(plugin.expected_entities(True, None) > plugin.expected_entities(False, None))

    def test_unknown_plugin_is_none(self):
        self.assertIsNone(load_plugin("does_not_exist"))
        self.assertIsNone(load_plugin("../evil"))

    def test_base_plugin_defaults(self):
        plugin = Plugin()
        self.assertEqual(plugin.expected_entities(True, None), set())
        self.assertIsNone(plugin.browser_fixture(None))


class ReportTest(unittest.TestCase):
    """Report writers and the CLI wrapper."""

    def sample(self) -> Report:
        report = Report(integration="demo")
        with contextlib.redirect_stdout(io.StringIO()):
            phase = report.phase("static")
            phase.check(True, "good")
            phase.check(False, "bad", "why")
            phase.warn("careful", "hmm")
            phase.skip("later")
        return report

    def test_markdown_and_junit(self):
        report = self.sample()
        self.assertFalse(report.passed)
        self.assertIn("FAILED", report.markdown())
        self.assertIn("- **FAIL** bad - why", report.markdown())
        suite = ET.fromstring(report.junit().split("?>", 1)[1]).find("testsuite")
        self.assertEqual((suite.get("tests"), suite.get("failures"), suite.get("skipped")), ("4", "1", "1"))

    def test_execute_static_only_writes_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = make_repo(root)
            out = root / "out"
            with contextlib.redirect_stdout(io.StringIO()):
                report = execute(repo, None, ["static"], out)
            self.assertTrue(report.passed)
            self.assertTrue((out / "report.md").exists())
            self.assertTrue((out / "junit.xml").exists())

    def test_select_phases(self):
        self.assertEqual(select_phases("browser,static", False), ["static", "browser"])
        self.assertEqual(select_phases("static,protocol,browser", True), ["static", "protocol"])
        with self.assertRaises(SystemExit):
            select_phases("bogus", False)


if __name__ == "__main__":
    unittest.main()
