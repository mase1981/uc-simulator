(function () {
  "use strict";
  if (window.__ucSimLoaded) return;
  Object.defineProperty(window, "__ucSimLoaded", { value: true });

  const cfg = window.__UC_SIM_CONFIG__ || {};
  const buttons = cfg.buttons || {};
  const DIM_AFTER_MS = 15000;
  const OFF_AFTER_MS = 30000;
  const LOG_LIMIT = 10;
  const PANEL_BUTTONS = [
    ["DPAD_UP", "▲"], ["DPAD_MIDDLE", "OK"], ["DPAD_DOWN", "▼"],
    ["DPAD_LEFT", "◀"], ["BACK", "Back"], ["DPAD_RIGHT", "▶"],
    ["PREV", "⏮"], ["PLAY", "▶❙❙"], ["NEXT", "⏭"],
    ["VOLUME_DOWN", "Vol−"], ["VOLUME_UP", "Vol+"],
  ];
  const KEY_CODES = {
    ArrowLeft: 37, ArrowUp: 38, ArrowRight: 39, ArrowDown: 40, Enter: 13, Escape: 27,
    Backspace: 8, Tab: 9, " ": 32, MediaPlayPause: 179, MediaTrackNext: 176,
    MediaTrackPrevious: 177, AudioVolumeUp: 175, AudioVolumeDown: 174,
  };

  let screen = "on";
  const state = { hidden: false, frozen: false };
  let idleTimers = [];
  let autoDim = false;
  let collapsed = false;
  try {
    autoDim = sessionStorage.getItem("uc-sim-autodim") === "1";
    collapsed = sessionStorage.getItem("uc-sim-collapsed") === "1";
  } catch (e) { /* storage unavailable */ }

  const rootStyle = document.documentElement.style;
  if (cfg.backgroundColor) rootStyle.backgroundColor = cfg.backgroundColor;
  if (cfg.zoom && cfg.zoom !== 100) rootStyle.zoom = String(cfg.zoom / 100);

  const userAgent = cfg.userAgent || (/UCRemote\//.test(navigator.userAgent)
    ? navigator.userAgent
    : navigator.userAgent + " UCRemote/" + (cfg.remoteVersion || "2.14.0"));
  try {
    Object.defineProperty(Navigator.prototype, "userAgent", { configurable: true, get: () => userAgent });
  } catch (e) { /* not overridable */ }

  const define = (target, name, getter) => {
    try { Object.defineProperty(target, name, { configurable: true, get: getter }); } catch (e) { /* ignore */ }
  };
  define(document, "hidden", () => state.hidden);
  define(document, "visibilityState", () => (state.hidden ? "hidden" : "visible"));

  let deviceHost = null;
  if (cfg.deviceApi) {
    class DeviceHost extends EventTarget {
      constructor() {
        super();
        this.battery = { level: 100, charging: false, powerSupply: false };
        for (const type of ["screenchange", "suspend", "resume"]) {
          let handler = null;
          Object.defineProperty(this, "on" + type, {
            get: () => handler,
            set: (fn) => {
              if (handler) this.removeEventListener(type, handler);
              handler = typeof fn === "function" ? fn : null;
              if (handler) this.addEventListener(type, handler);
            },
          });
        }
      }
      get screen() { return screen; }
    }
    deviceHost = new DeviceHost();
    Object.defineProperty(window, "deviceHost", { configurable: true, value: deviceHost });
  }

  const logEntries = [];
  let renderLog = () => {};
  const log = (text) => {
    const t = new Date().toTimeString().slice(0, 8);
    logEntries.push(t + " " + text);
    if (logEntries.length > LOG_LIMIT) logEntries.shift();
    renderLog();
  };

  const watch = (target, label, types) => {
    for (const type of types) {
      target.addEventListener(type, (event) => {
        let extra = "";
        if (type === "screenchange") extra = " " + screen;
        else if (type === "visibilitychange") extra = " " + document.visibilityState;
        else if (type === "pagehide" || type === "pageshow") extra = " persisted=" + event.persisted;
        log(label + type + extra);
      }, true);
    }
  };
  watch(document, "doc:", ["visibilitychange", "freeze", "resume"]);
  watch(window, "win:", ["pagehide", "pageshow"]);
  if (deviceHost) watch(deviceHost, "host:", ["screenchange", "suspend", "resume"]);

  const emit = (target, type, init) => {
    let event;
    if (init && init.persisted !== undefined) event = new PageTransitionEvent(type, init);
    else event = new Event(type, init);
    target.dispatchEvent(event);
  };

  function setScreen(next) {
    if (!["on", "dim", "off"].includes(next) || next === screen) return;
    const prev = screen;
    screen = next;
    const wasHidden = state.hidden;
    const wasFrozen = state.frozen;
    state.hidden = next !== "on";
    state.frozen = next === "off";

    if (state.frozen && !wasFrozen) {
      if (state.hidden !== wasHidden) emit(document, "visibilitychange");
      emit(window, "pagehide", { persisted: true });
      emit(document, "freeze");
      if (deviceHost) emit(deviceHost, "suspend");
    } else if (!state.frozen && wasFrozen) {
      emit(document, "resume");
      emit(window, "pageshow", { persisted: true });
      if (deviceHost) emit(deviceHost, "resume");
      if (state.hidden !== wasHidden) emit(document, "visibilitychange");
    } else if (state.hidden !== wasHidden) {
      emit(document, "visibilitychange");
    }
    if (deviceHost) emit(deviceHost, "screenchange");
    scheduleIdle();
    renderState();
  }

  function clearIdle() {
    idleTimers.forEach(clearTimeout);
    idleTimers = [];
  }

  function scheduleIdle() {
    clearIdle();
    if (!autoDim || screen === "off") return;
    if (screen === "on") idleTimers.push(setTimeout(() => setScreen("dim"), DIM_AFTER_MS));
    idleTimers.push(setTimeout(() => setScreen("off"), OFF_AFTER_MS));
  }

  function activity() {
    if (!autoDim) return;
    if (screen !== "on") setScreen("on");
    else scheduleIdle();
  }

  if (cfg.reloadInterval > 0) {
    setInterval(() => { if (screen !== "off") location.reload(); }, cfg.reloadInterval * 1000);
  }

  let toast = () => {};
  function keyEventInit(key, entry) {
    let code = entry.code;
    if (!code) {
      if (/^[a-z]$/i.test(key)) code = "Key" + key.toUpperCase();
      else if (/^[0-9]$/.test(key)) code = "Digit" + key;
      else code = key === " " ? "Space" : key;
    }
    const keyCode = KEY_CODES[key] || (key.length === 1 ? key.toUpperCase().charCodeAt(0) : 0);
    return { key, code, keyCode, which: keyCode, bubbles: true, cancelable: true, composed: true };
  }

  function pressButton(name) {
    activity();
    const entry = buttons[name];
    if (!entry || typeof entry !== "object") {
      log("button " + name + " unmapped");
      toast(name + ": not mapped");
      return "unmapped";
    }
    if (entry.action === "key" && typeof entry.key === "string" && entry.key) {
      const target = document.activeElement || document.body;
      const init = keyEventInit(entry.key, entry);
      target.dispatchEvent(new KeyboardEvent("keydown", init));
      target.dispatchEvent(new KeyboardEvent("keyup", init));
      log("button " + name + " -> key " + entry.key);
      return "key";
    }
    if (entry.action === "function" && entry.function === "close") {
      log("button " + name + " -> close");
      toast("close requested");
      return "close";
    }
    if (entry.action === "pass") {
      log("button " + name + " -> pass");
      return "pass";
    }
    log("button " + name + " unsupported action");
    toast(name + ": unsupported action");
    return "unsupported";
  }

  Object.defineProperty(window, "__ucSim", {
    value: Object.freeze({
      setScreen, pressButton,
      get screen() { return screen; },
      get log() { return logEntries.slice(); },
    }),
  });

  window.addEventListener("keydown", (event) => {
    const next = { F2: "on", F3: "dim", F4: "off" }[event.key];
    if (!next || !event.isTrusted) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    setScreen(next);
  }, true);
  for (const type of ["pointerdown", "keydown", "wheel", "touchstart"]) {
    window.addEventListener(type, (event) => { if (event.isTrusted) activity(); }, true);
  }

  let renderState = () => {};
  function buildPanel() {
    const host = document.createElement("div");
    host.style.cssText = "all:initial;position:fixed;right:4px;bottom:4px;z-index:2147483647;";
    const root = host.attachShadow({ mode: "closed" });
    root.innerHTML = `
      <style>
        :host { all: initial; }
        * { box-sizing: border-box; font: 11px/1.3 system-ui, sans-serif; }
        .box { background: rgba(20,24,28,.94); color: #e6e9ec; border: 1px solid #4a5560;
               border-radius: 8px; padding: 6px; width: 190px; position: relative; box-shadow: 0 2px 10px rgba(0,0,0,.5); }
        .bar { display: flex; justify-content: space-between; align-items: center; gap: 6px; }
        .bar b { letter-spacing: .08em; }
        button { background: #2d363e; color: inherit; border: 1px solid #55616d; border-radius: 4px;
                 padding: 3px 4px; cursor: pointer; min-width: 0; }
        button:hover { background: #3b4752; }
        button.active { background: #1f6feb; border-color: #5b9bff; }
        .row { display: flex; gap: 4px; margin-top: 5px; }
        .row button { flex: 1; }
        .grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 3px; margin-top: 5px; }
        label { display: flex; gap: 4px; align-items: center; margin-top: 5px; }
        pre { margin: 5px 0 0; height: 108px; overflow: auto; white-space: pre-wrap; font: 10px/1.3 ui-monospace, monospace;
              background: #11151a; padding: 4px; border-radius: 4px; }
        .toast { position: absolute; left: 0; right: 0; bottom: 100%; margin-bottom: 4px; padding: 3px 5px; background: #8a5a00; border-radius: 4px; display: none; }
        .collapsed .body { display: none; }
        .collapsed { width: auto; }
      </style>
      <div class="box">
        <div class="bar"><b>SIM</b><span class="scr"></span><button class="tog"></button></div>
        <div class="body">
          <div class="row scrbtns"></div>
          <label><input type="checkbox" class="auto"> auto-dim after 15 s</label>
          <div class="grid btns"></div>
          <div class="toast"></div>
          <pre class="log"></pre>
        </div>
      </div>`;
    const box = root.querySelector(".box");
    const scr = root.querySelector(".scr");
    const tog = root.querySelector(".tog");
    const auto = root.querySelector(".auto");
    const toastEl = root.querySelector(".toast");
    const logEl = root.querySelector(".log");
    const screenButtons = {};

    for (const name of ["on", "dim", "off"]) {
      const b = document.createElement("button");
      b.textContent = name[0].toUpperCase() + name.slice(1);
      b.addEventListener("click", () => setScreen(name));
      root.querySelector(".scrbtns").appendChild(b);
      screenButtons[name] = b;
    }
    for (const [name, label] of PANEL_BUTTONS) {
      const b = document.createElement("button");
      b.textContent = label;
      b.title = name;
      b.addEventListener("mousedown", (e) => e.preventDefault());
      b.addEventListener("click", () => pressButton(name));
      root.querySelector(".btns").appendChild(b);
    }

    const applyCollapsed = () => {
      box.classList.toggle("collapsed", collapsed);
      tog.textContent = collapsed ? "+" : "−";
      try { sessionStorage.setItem("uc-sim-collapsed", collapsed ? "1" : "0"); } catch (e) { /* ignore */ }
    };
    tog.addEventListener("click", () => { collapsed = !collapsed; applyCollapsed(); });
    auto.checked = autoDim;
    auto.addEventListener("change", () => {
      autoDim = auto.checked;
      try { sessionStorage.setItem("uc-sim-autodim", autoDim ? "1" : "0"); } catch (e) { /* ignore */ }
      scheduleIdle();
    });

    let toastTimer = null;
    toast = (text) => {
      toastEl.textContent = text;
      toastEl.style.display = "block";
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => { toastEl.style.display = "none"; }, 2500);
    };
    renderLog = () => {
      logEl.textContent = logEntries.join("\n");
      logEl.scrollTop = logEl.scrollHeight;
    };
    renderState = () => {
      scr.textContent = screen;
      for (const [name, b] of Object.entries(screenButtons)) b.classList.toggle("active", name === screen);
    };
    applyCollapsed();
    renderState();
    renderLog();
    return host;
  }

  const mountPanel = () => {
    if (!document.documentElement) return;
    document.documentElement.appendChild(buildPanel());
    scheduleIdle();
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", mountPanel, { once: true });
  else mountPanel();
})();
