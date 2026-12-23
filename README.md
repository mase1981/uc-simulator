# Simulator for UC integration drivers

This project simulates the Unfolded Circle Remote's WebSocket communication with integration drivers. It lets you:

- Launch the integration setup flow and enter configuration values.
- Inspect entities exposed by configured integrations, including media players, buttons, sensors, selects, switches, numbers and remotes.
- Observe real-time media-player, button, sensor, select, switch, number and remote updates.
- Send Button commands (push), Switch commands (on, off and advertised toggle), and Remote commands.
- Select between multiple exposed media players.
- Send media-player commands and Number commands (set value, increment and decrement).
- Test Number custom step values and transition durations.
- Test Remote simple commands, optional power commands, and command sequences.
- Browse and search media with pagination.

Button entity support follows the UC Button specification, including stateless `push` commands, initial discovery, dynamic availability, and common availability states.

Switch entity support follows the UC Switch specification, including:

- The default `on_off` feature and optional `toggle` feature.
- Readable and write-only switches, supported device classes and common unavailable/unknown states.
- Validated `on`, `off` and advertised `toggle` command payloads.
- Initial discovery, updated definitions and real-time state changes.

Number entity support follows the UC Number specification, including:

- Numeric bounds, step size and decimal precision.
- All documented Number device classes and default units.
- `auto`, `slider` and `stepper` display-mode behavior.
- A simulator-local display selector to switch between Auto, Slider and Stepper when bounds permit; slider release sends one `set_value` command.
- Readable and write-only values.
- Optional transition support and `set_value` duration.
- Validation of entity definitions, state updates and command parameters.
- Updated Number definitions through the `entity_available` event.

Remote entity support models the behavior needed to test real UC integrations, including:

- Default `send_cmd` support and optional `on_off` / `toggle` features.
- Definition-driven buttons for the advertised `simple_commands`.
- Exact preservation of integration-defined command strings, including spaces and names longer than 20 characters. This intentionally accommodates existing integrations accepted by the physical Remote, even where they exceed documented naming restrictions.
- Optional physical button mapping and default user-interface metadata.
- `send_cmd` and `send_cmd_sequence` payloads with optional repeat, delay and hold parameters.
- Initial discovery, dynamic `entity_available` updates, subscriptions and state changes.
- Validation of non-empty command values, reserved simple-command identifiers, duplicate names, parameter ranges, definitions and Remote states.

Run your integration driver first, then start the simulator:

```bash
python test_driver.py
```

Set `UC_INTEGRATION_INTERFACE` and `UC_INTEGRATION_HTTP_PORT` to the IP address and port of the running integration driver. For example:

```bash
export UC_INTEGRATION_INTERFACE=192.168.1.60
export UC_INTEGRATION_HTTP_PORT=9090
```

Install dependencies first if needed:

```bash
python -m pip install -r requirements.txt
```

## Versioning

We use [SemVer](http://semver.org/) for versioning. For the versions available, see the
[tags and releases in this repository](https://github.com/albaintor/integration-kodi/releases).

## Changelog

The major changes found in each new release are listed in the [changelog](CHANGELOG.md)
and under the GitHub [releases](https://github.com/albaintor/integration-kodi/releases).

## Contributions

Please read our [contribution guidelines](CONTRIBUTING.md) before opening a pull request.

## License

This project is licensed under the [**Mozilla Public License 2.0**](https://choosealicense.com/licenses/mpl-2.0/).
See the [LICENSE](LICENSE) file for details.

## Web View entity support

Web View entities follow the UC Web View Integration-API definition. The simulator validates the URL and supported options, displays the entity and its state, and handles updated definitions through `entity_available` and state updates through `entity_change`.

Use **Open Web View** to open the integration-provided URL in a separate embedded browser window owned by the simulator. The initial preview window is 480 × 800 pixels in portrait orientation to approximate the Remote's screen dimensions. Only one preview process is launched per entity; clicking the button again while that preview is open does not create duplicates. Closing the preview allows it to be opened again.

The embedded preview uses pywebview (Edge WebView2 on Windows where available) in a separate process so its native browser event loop does not interfere with the simulator's Tkinter interface. Install it with the other dependencies using `python -m pip install -r requirements.txt`. Windows systems need the Microsoft Edge WebView2 Runtime.

By default the preview emulates the Remote's Web View environment (the **Emulate Remote (proxy + deviceHost)** checkbox on the entity card; untick it to load the URL directly). The preview process starts `webview_shim.py`, a local reverse proxy on `127.0.0.1`, and loads the proxied page. The entity options reach the preview over stdin only. The proxy:

- Adds `options.auth` (basic, bearer or custom header) and `options.cookies` to every upstream request, and applies `options.tls` (`allow_invalid_certificate`, `certificate_sha256`).
- Sets the User-Agent (`mobile`, a custom string, or the browser's own with ` UCRemote/2.14.0` appended).
- Streams responses without buffering (MJPEG `multipart/x-mixed-replace` keeps flowing) and aborts the upstream request when the client disconnects. WebSockets are proxied.
- Injects `webview_shim.js` into HTML pages. It applies `background_color`, `zoom` and `reload_interval`, provides `window.deviceHost` (`screen`, `battery`, and `screenchange`/`suspend`/`resume` events) only when `device_api` is true, and drives `document.hidden`, `visibilitychange`, `freeze`/`resume` and `pagehide`/`pageshow` from the simulated screen state (dim and off hide the page; waking does not reload it).

Limitations: absolute URLs to the upstream origin inside pages bypass the proxy, and the page's Content-Security-Policy headers are removed so the shim can run.

A small **SIM** panel (closed shadow root, bottom right, collapsible) offers screen On / Dim / Off, an auto-dim toggle (dim after 15 s idle, off after 30 s), physical-button presses (D-pad, OK, Play, Prev, Next, Back, Vol+/-) executed from the entity's `buttons` mapping (`key` dispatches keydown/keyup on the focused element, `pass` does nothing, `function: close` shows a toast, unmapped buttons show a toast), and a log of the last 10 lifecycle events. The keyboard shortcuts F2, F3 and F4 set the screen to on, dim and off.

The proxy also runs on its own, which is handy with Playwright or any browser:

```bash
python webview_shim.py --url http://127.0.0.1:9421/view/x/1 --bearer TOKEN --device-api
python webview_shim.py --url http://host/page --auth-header X-Api-Key=VALUE --cookie sid=abc --buttons buttons.json --browser
```

It prints `Proxy ready: http://127.0.0.1:<port>/...`; open that URL in a 480 × 800 viewport. Other options: `--basic USER=PASSWORD`, `--user-agent`, `--zoom`, `--reload-interval`, `--background-color`, `--insecure`, `--port`, and `--options FILE` for a full entity options JSON. The emulation is a development aid; use a Remote check for final compatibility.

The simulator never displays or logs Web View passwords, bearer tokens, header values or cookie values. Supported Web View options are validated before an entity is displayed.

For pages that use the Web View `device_api` option, Unfolded Circle also publishes a separate [Device API simulator](https://github.com/unfoldedcircle/core-api/tree/main/tools/device-api-simulator). It provides the `window.deviceHost`, battery, display and standby APIs in a desktop browser. It requires Node.js 18 or newer and can be run with `npm install` followed by `npm run dev` in that tool's directory. The simulator's `window.deviceHost` emulation covers only screen state, battery and the lifecycle events; it does not launch that tool.

