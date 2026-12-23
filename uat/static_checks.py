"""Static repository checks that need no network and no running driver."""

from __future__ import annotations

import ast
import fnmatch
import re
import subprocess
import tomllib
from pathlib import Path

from uat.common import Phase, RepoInfo
from uat.plugins import Plugin

SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")
DRIVER_ID = re.compile(r"^[a-z][a-z0-9_-]{4,}$")
REQUIRED_IGNORES = ("tests/", "simulator/", ".claude/", "knowledge-base/", "*.knowledge.md")
FORBIDDEN_TRACKED = ("tests/*", "*/tests/*", "simulator/*", "*/simulator/*", "test_*.py", "*/test_*.py")
FORBIDDEN_DIRS = (".claude", "knowledge-base")
MIN_VERSIONS = {"ucapi-framework": (1, 10), "ucapi": (0, 8)}
NEW_ENTITY_USE = re.compile(r"\b(WebViewEntity|NumberEntity)\b|from ucapi import [^\n]*\b(webview|number)\b")
SECRET_PATTERNS = (
    re.compile(r"""(?i)(password|passwd|secret|token|api[_-]?key)\w*\s*[:=]\s*["'](?=[^"'\s]*\d)[^"'\s]{8,}["']"""),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)
PLACEHOLDER = re.compile(r"(?i)example|your|changeme|placeholder|xxx|\*\*\*|<[^>]+>|\$\{|%s|\{\w*\}|test|dummy|fake")
BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".svg", ".gz", ".zip", ".tar", ".woff", ".woff2", ".pdf"}


def normalise_package(name: str) -> str:
    """PEP 503 style normalisation of a distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_requirement(line: str) -> tuple[str, str] | None:
    """Split 'name[extra]>=1.0; marker' into (normalised name, spec without spaces)."""
    text = line.split("#", 1)[0].split(";", 1)[0].strip()
    if not text or text.startswith("-"):
        return None
    match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(.*)$", text)
    if not match:
        return None
    return normalise_package(match.group(1)), re.sub(r"\s+", "", match.group(2))


def version_key(version: str) -> tuple:
    """Sortable key for semver-ish version strings; releases sort after their pre-releases."""
    match = re.match(r"^v?(\d+(?:\.\d+)*)(?:[-.]?([A-Za-z][0-9A-Za-z.-]*))?", version.strip())
    if not match:
        return ((0,), 0, "")
    numbers = tuple(int(part) for part in match.group(1).split("."))
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers = numbers[:-1]
    return (numbers, 0 if match.group(2) else 1, match.group(2) or "")


def spec_admits(spec: str, version: str) -> bool:
    """True when every clause of a comma separated specifier admits the version."""
    target = version_key(version)
    for clause in filter(None, spec.split(",")):
        match = re.match(r"^(==|>=|<=|~=|!=|>|<)(.+)$", clause)
        if not match:
            return False
        op, bound = match.group(1), version_key(match.group(2))
        ok = {
            "==": target == bound,
            "!=": target != bound,
            ">=": target >= bound,
            "<=": target <= bound,
            ">": target > bound,
            "<": target < bound,
            "~=": target >= bound and target[0][: max(len(bound[0]) - 1, 1)] == bound[0][: max(len(bound[0]) - 1, 1)],
        }[op]
        if not ok:
            return False
    return True


def lower_bound(spec: str) -> tuple[int, ...] | None:
    """Smallest version a specifier allows, if it states one."""
    for clause in spec.split(","):
        match = re.match(r"^(==|>=|~=)(\d+(?:\.\d+)*)", clause)
        if match:
            return tuple(int(p) for p in match.group(2).split("."))
    return None


def git(repo: Path, *args: str) -> str | None:
    """Run git in the repo; None when git or the repository is unavailable."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30, check=False, encoding="utf-8"
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def tracked_files(repo: Path) -> list[str] | None:
    """Files tracked by git, or None when the checkout is not a git repository."""
    output = git(repo, "ls-files")
    return None if output is None else [line for line in output.splitlines() if line]


def package_sources(repo: Path, package: str | None) -> list[Path]:
    """Python modules of the integration package."""
    if not package:
        return []
    return sorted(p for p in (repo / package).rglob("*.py") if "__pycache__" not in p.parts)


def check_driver_json(info: RepoInfo, plugin: Plugin | None, phase: Phase) -> None:
    """driver.json shape, port field, driver_id and version rules."""
    if info.driver is None:
        phase.check(False, "driver.json is present and valid JSON")
        return
    phase.check(True, "driver.json is present and valid JSON")
    phase.check("port" not in info.driver, "driver.json has no 'port' field", "Remote assigns the port; remove it")
    driver_id = info.driver_id
    phase.check(bool(DRIVER_ID.match(driver_id)), f"driver_id '{driver_id}' is well formed")
    if driver_id.startswith("uc_"):
        message = f"driver_id '{driver_id}' uses the reserved 'uc_' prefix; use 'intg_<name>'"
        if plugin and plugin.shipped_driver_id:
            phase.warn("driver_id prefix", message + " (already shipped, changing it breaks upgrades)")
        else:
            phase.check(False, "driver_id avoids the reserved 'uc_' prefix", message)
    else:
        phase.check(True, "driver_id avoids the reserved 'uc_' prefix")
    phase.check(bool(SEMVER.match(info.version)), f"version '{info.version}' is semver")


def check_version_bump(info: RepoInfo, plugin: Plugin | None, phase: Phase) -> None:
    """Version must be above the latest v* tag unless HEAD is that very release."""
    tags = git(info.path, "tag", "--list", "v*")
    if tags is None:
        phase.skip("version is newer than the latest git tag", "git unavailable")
        return
    versions = [t[1:] for t in tags.split() if SEMVER.match(t[1:])]
    if not versions or not SEMVER.match(info.version):
        phase.skip("version is newer than the latest git tag", "no release tags")
        return
    latest = max(versions, key=version_key)
    if version_key(info.version) > version_key(latest):
        phase.check(True, f"version {info.version} is newer than latest tag v{latest}")
        return
    head = (git(info.path, "rev-parse", "HEAD") or "").strip()
    tagged = (git(info.path, "rev-parse", f"v{info.version}^{{commit}}") or "").strip()
    if info.version == latest and head and head == tagged:
        phase.check(True, f"HEAD is the tagged release v{latest}")
    elif plugin is not None and not plugin.require_version_bump:
        phase.warn("version bump", f"{info.version} is not newer than latest tag v{latest}")
    else:
        phase.check(False, f"version {info.version} is newer than latest tag v{latest}", "bump driver.json version")


def read_requirements(repo: Path) -> dict[str, str] | None:
    """requirements.txt as {package: spec}."""
    path = repo / "requirements.txt"
    if not path.exists():
        return None
    result = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        parsed = parse_requirement(line)
        if parsed:
            result[parsed[0]] = parsed[1]
    return result


def read_pyproject(repo: Path) -> dict | None:
    """Parsed pyproject.toml, or None when missing or invalid."""
    path = repo / "pyproject.toml"
    if not path.exists():
        return None
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError:
        return {}


def check_dependencies(info: RepoInfo, phase: Phase) -> tuple[dict[str, str], dict[str, str]]:
    """requirements.txt and pyproject.toml must list the same packages with compatible versions."""
    requirements = read_requirements(info.path)
    pyproject = read_pyproject(info.path)
    phase.check(requirements is not None, "requirements.txt exists")
    phase.check(bool(pyproject), "pyproject.toml exists and parses")
    if requirements is None or not pyproject:
        return requirements or {}, {}
    declared = {}
    for line in pyproject.get("project", {}).get("dependencies", []):
        parsed = parse_requirement(line)
        if parsed:
            declared[parsed[0]] = parsed[1]
    missing = sorted(set(requirements) - set(declared))
    extra = sorted(set(declared) - set(requirements))
    phase.check(not missing, "every requirements.txt package is in pyproject.toml", f"missing: {missing}")
    phase.check(not extra, "pyproject.toml lists no packages absent from requirements.txt", f"extra: {extra}")
    mismatched = []
    for name in sorted(set(requirements) & set(declared)):
        pinned = requirements[name]
        if pinned.startswith("==") and not spec_admits(declared[name], pinned[2:]):
            mismatched.append(f"{name}: requirements {pinned} vs pyproject {declared[name] or 'any'}")
        elif not pinned.startswith("==") and pinned != declared[name]:
            mismatched.append(f"{name}: requirements {pinned or 'any'} vs pyproject {declared[name] or 'any'}")
    phase.check(not mismatched, "dependency versions are compatible", "; ".join(mismatched))
    return requirements, declared


def check_minimum_versions(
    info: RepoInfo, requirements: dict[str, str], declared: dict[str, str], phase: Phase
) -> None:
    """Web view and number entities need ucapi-framework>=1.10 and ucapi>=0.8."""
    uses_new = any(
        NEW_ENTITY_USE.search(p.read_text(encoding="utf-8", errors="ignore"))
        for p in package_sources(info.path, info.package)
    )
    if not uses_new:
        phase.skip("web view/number entities need ucapi-framework>=1.10 and ucapi>=0.8", "not used")
        return
    for source, specs in (("requirements.txt", requirements), ("pyproject.toml", declared)):
        for package, minimum in MIN_VERSIONS.items():
            bound = lower_bound(specs.get(package, ""))
            label = f"{source} requires {package}>={'.'.join(map(str, minimum))}"
            phase.check(bound is not None and bound >= minimum, label, f"found '{specs.get(package, 'missing')}'")


def check_build_workflow(info: RepoInfo, phase: Phase) -> None:
    """build.yml rules for the release pipeline."""
    path = info.path / ".github" / "workflows" / "build.yml"
    if not path.exists():
        phase.check(False, ".github/workflows/build.yml exists")
        return
    text = path.read_text(encoding="utf-8")
    if "docker/build-push-action" in text:
        phase.check("DOCKER_BUILD_RECORD_UPLOAD: false" in text, "build.yml disables the docker build record upload")
    else:
        phase.skip("build.yml disables the docker build record upload", "no docker build step")
    if "actions/download-artifact" in text:
        phase.check(
            bool(re.search(r"pattern:\s*uc-intg-\*", text)), "build.yml download-artifact uses pattern uc-intg-*"
        )
    else:
        phase.skip("build.yml download-artifact pattern", "no download step")
    package = info.package
    if package and (info.path / package / "web").is_dir():
        add_data = f"--add-data {package}/web:{package}/web"
        phase.check(add_data in text, f"build.yml bundles the web directory ({add_data})")
        pyproject = read_pyproject(info.path) or {}
        data = pyproject.get("tool", {}).get("setuptools", {}).get("package-data", {}).get(package, [])
        phase.check(any(entry.startswith("web/") for entry in data), "pyproject package-data includes web/*")
    else:
        phase.skip("web directory is bundled", "package has no web/ directory")
    hidden = set(re.findall(r"--hidden-import\s+([\w.]+)", text))
    if hidden and package:
        modules = {p.stem for p in package_sources(info.path, package) if p.parent.name == package}
        modules -= {"__init__", "__main__"}
        absent = sorted(m for m in modules if f"{package}.{m}" not in hidden)
        phase.check(not absent, "every package module is a --hidden-import in build.yml", f"missing: {absent}")
    else:
        phase.skip("hidden imports cover every module", "build.yml lists no hidden imports")


def check_tracked_files(info: RepoInfo, plugin: Plugin | None, phase: Phase) -> None:
    """No test files or local knowledge files may be tracked; relative imports and secrets are rejected."""
    files = tracked_files(info.path)
    if files is None:
        phase.skip("git hygiene checks", "not a git checkout")
        return
    forbidden = [
        f
        for f in files
        if any(fnmatch.fnmatch(f, pattern) for pattern in FORBIDDEN_TRACKED)
        or any(part in FORBIDDEN_DIRS for part in f.split("/"))
        or f.endswith(".knowledge.md")
    ]
    phase.check(not forbidden, "no tests, simulator or knowledge files are tracked", ", ".join(forbidden[:8]))
    check_secrets(info, files, plugin, phase)


def check_secrets(info: RepoInfo, files: list[str], plugin: Plugin | None, phase: Phase) -> None:
    """Flag secret-looking strings in tracked text files."""
    allow = plugin.secret_allowlist if plugin else ()
    hits = []
    for name in files:
        path = info.path / name
        if path.suffix.lower() in BINARY_SUFFIXES or not path.is_file() or path.stat().st_size > 1_000_000:
            continue
        if any(fnmatch.fnmatch(name, pattern) for pattern in allow):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for pattern in SECRET_PATTERNS:
                match = pattern.search(line)
                if match and not PLACEHOLDER.search(line):
                    hits.append(f"{name}:{number}")
                    break
    phase.check(not hits, "no secret-looking strings in tracked files", ", ".join(hits[:8]))


def check_imports(info: RepoInfo, phase: Phase) -> None:
    """Package modules must use absolute imports."""
    offenders = []
    for path in package_sources(info.path, info.package):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as error:
            offenders.append(f"{path.name}: syntax error {error.msg}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level > 0:
                offenders.append(f"{path.relative_to(info.path).as_posix()}:{node.lineno}")
    phase.check(not offenders, "package uses absolute imports only and parses", ", ".join(offenders[:8]))


def check_repo_files(info: RepoInfo, phase: Phase) -> None:
    """Package presence, .gitignore entries and README."""
    phase.check(info.package is not None, "uc_intg_* package found")
    gitignore = info.path / ".gitignore"
    entries = set()
    if gitignore.exists():
        entries = {line.strip().lstrip("/") for line in gitignore.read_text(encoding="utf-8").splitlines()}
    missing = [e for e in REQUIRED_IGNORES if e not in entries and e.rstrip("/") not in entries]
    phase.check(gitignore.exists() and not missing, ".gitignore has the required entries", f"missing: {missing}")
    phase.check((info.path / "README.md").exists(), "README.md exists")


def run(info: RepoInfo, plugin: Plugin | None, phase: Phase) -> None:
    """Run every static check."""
    check_driver_json(info, plugin, phase)
    check_version_bump(info, plugin, phase)
    requirements, declared = check_dependencies(info, phase)
    check_minimum_versions(info, requirements, declared, phase)
    check_build_workflow(info, phase)
    check_imports(info, phase)
    check_tracked_files(info, plugin, phase)
    check_repo_files(info, phase)
