"""Launch a standalone embedded Web View preview for the UC simulator.

This helper runs in its own process because pywebview owns a native GUI event loop,
which must not share the simulator's Tkinter event loop. When ``emulate`` is set the
entity options (including secrets) are read from stdin and served through the local
Remote-emulation proxy from ``webview_shim``.
"""

from __future__ import annotations

import json
import sys
import tkinter as tk
from tkinter import messagebox


def main() -> int:
    if len(sys.argv) < 3:
        return 2

    width, height = sys.argv[1:3]
    try:
        config = json.load(sys.stdin)
        url = config["url"]
        title = config.get("title") or "UC Web View"
        zoom = int(config.get("zoom", 100))
        options = config.get("options") if config.get("emulate") else None
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as ex:
        return 2

    try:
        import webview
    except Exception as ex:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "Web View preview unavailable",
            "The embedded browser dependency could not be loaded.\n\n"
            "Install the project requirements and ensure the Microsoft Edge "
            "WebView2 Runtime is installed.\n\n"
            f"Details: {ex}",
        )
        root.destroy()
        return 1

    shim = None
    if options:
        from webview_shim import BackgroundShim

        try:
            shim = BackgroundShim(options)
            url = shim.start()
        except Exception as ex:
            print(f"Could not start the Remote emulation proxy: {type(ex).__name__}", file=sys.stderr)
            return 1

    window = webview.create_window(
        title,
        url,
        width=int(width),
        height=int(height),
        min_size=(360, 480),
        resizable=True,
    )

    def apply_zoom() -> None:
        if shim is None and zoom != 100:
            window.evaluate_js("document.documentElement.style.zoom = " + repr(f"{zoom}%"))

    try:
        webview.start(apply_zoom)
    finally:
        if shim is not None:
            shim.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
