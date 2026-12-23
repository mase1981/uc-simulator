# UAT harness for Unfolded Circle integrations

Acceptance tests for every `uc-intg-*` integration live here, never in the integration repos. An integration repo only
carries a small workflow that calls `.github/workflows/uat-reusable.yml`. Per-integration plugins live in `uat/plugins/`.

## Run locally (Windows PowerShell)

```powershell
cd C:\Documents\GitHub\uc-simulator
python -m pip install -r uat\requirements.txt
python -m pip install -r C:\Documents\GitHub\uc-intg-cctv\requirements.txt
python -m playwright install chromium
python uat\run.py --repo C:\Documents\GitHub\uc-intg-cctv --integration cctv
```

Options: `--phases static,protocol,browser`, `--no-browser`, `--out <dir>` (default `.\uat-out`).
Output: `report.md`, `junit.xml`, `driver.log`, `screenshots/`. Exit code is non-zero on any FAIL.

## Phases

| Phase | Needs | Proves |
|---|---|---|
| `static` | git, no network | `driver.json` has no `port`, `driver_id` has no `uc_` prefix, semver version above the latest `v*` tag; `requirements.txt` and `pyproject.toml` agree; `ucapi-framework>=1.10` and `ucapi>=0.8` when web view/number entities are used; `build.yml` has `DOCKER_BUILD_RECORD_UPLOAD: false`, `pattern: uc-intg-*`, `--add-data` for a `web/` directory, a `--hidden-import` per module; package-data covers `web/*`; no relative imports; no tests/simulator/`test_*.py`/`.claude`/`knowledge-base` tracked; no secret-looking strings; required `.gitignore` entries; README present |
| `protocol` | integration deps | The real driver (`python -m uc_intg_<name>`) starts with a seeded config, reports its `driver.json` version and a sane state, offers the plugin's entities with `.` separated ids to new firmware, and never offers `webview`/`number` entities to a Remote that does not list those types |
| `browser` | Playwright Chromium | Each web view entity loads through the Remote emulation proxy (`webview_shim.py`) with its auth: HTTP 200, no console/page errors, `deviceHost` when `device_api`, screen off/on lifecycle events, every mapped button produces its key event; screenshot saved. Plugin scenarios then drive the integration's own UI |

Without a plugin, `static` and a generic `protocol` smoke (no expected entities) run; `browser` runs on whatever web views
the driver offers from its default config, and is skipped when there are none.

## Wire an integration repo

1. Copy `uat/templates/uat-caller.yml` to `.github/workflows/uat.yml` in the integration repo.
2. Gate releases: follow `uat/templates/build-gate.md` (`uat` job, `needs: [uat]`).
3. The reusable workflow checks out this repo, installs `uat/requirements.txt` plus the integration's `requirements.txt`,
   runs all phases, uploads the report, and writes it to the job summary. Inputs: `integration`, `python-version`,
   `phases`, `harness-ref`.

## Add a plugin

Create `uat/plugins/<integration>.py` (integration name as detected from `driver_id`, `uc-intg-` / `intg_` removed,
`-` to `_`) exposing `PLUGIN = MyPlugin()` that subclasses `uat.plugins.Plugin`:

- `fixtures(ctx)`: async context manager that starts fake devices and yields `Fixture(config_files, env, data)`;
  `config_files` are written to `UC_CONFIG_HOME` before the driver starts.
- `expected_entities(new_firmware, fixture)`: entity ids the driver must offer.
- `protocol_scenarios(session, ctx)`: extra assertions; `session.new_entities` / `session.old_entities` hold the
  entity lists, `session.request(...)` sends raw requests, `ctx.phase.check(cond, message)` records results.
- `browser_fixture(ctx)`: optional async context manager yielding `BrowserSetup(entities, data)` to build web view
  options in-process (to read internal state); otherwise the real driver's entities are used.
- `browser_scenarios(page, ctx)` runs for entities ending in `scenario_entity`; navigate with `page.goto(ctx.url)`.
  `browser_finalize(ctx, data)` runs after all browsers closed.
- Class attributes: `shipped_driver_id` (downgrade the `uc_` prefix failure to a warning), `require_version_bump`,
  `secret_allowlist` (globs), `console_whitelist` (substrings of tolerated console errors), `scenario_entity`.

Add a unit test in `tests/` when the plugin has logic worth covering offline.

## Known limits

- The browser phase emulates the Remote (user agent, `deviceHost`, visibility, buttons) in Chromium; it cannot prove
  behaviour of the real firmware WebView.
- `protocol` drives a real driver process but only against fake devices; real hardware protocols are out of scope.
- Plugins that import the integration package (like `cctv`) need its requirements installed in the harness interpreter.
- The version-above-latest-tag rule needs tags in the checkout (the reusable workflow fetches them).
- The reusable workflow can only be exercised from a calling repository.
