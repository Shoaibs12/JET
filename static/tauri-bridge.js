/* JET Brick 4 — Tauri shell bridge (the only JS addition for the desktop app).
 *
 * Loaded after app.js. In a plain browser (no window.__TAURI__) this file is
 * a no-op, so the web UI at http://127.0.0.1:8765 keeps working unchanged.
 * Inside the Tauri shell it:
 *   - applies mini-orb / expanded styling (transparent, orb only when mini)
 *   - asks for reduced orb particles in mini mode (event + optional hook)
 *   - drag-to-move + click-to-expand on the mini-orb
 *   - shows a MUTED / QUIET badge on the mini-orb
 *   - handles tray Settings / Diagnostics actions
 *   - reports orb state, user activity and greeting completion to Rust so
 *     the shell knows when to shrink after the boot greeting / wake command
 *   - adds a "Start JET with Windows" toggle to Settings
 */
(() => {
  "use strict";

  const tauri = window.__TAURI__;
  if (!tauri || !tauri.core || typeof tauri.core.invoke !== "function") {
    return; // Plain browser: nothing to bridge.
  }
  const invoke = (cmd, args) =>
    tauri.core.invoke(cmd, args).catch((err) => {
      console.warn("[JET bridge] invoke failed:", cmd, err);
      return null;
    });
  const listen =
    tauri.event && typeof tauri.event.listen === "function"
      ? (name, handler) => tauri.event.listen(name, handler).catch(() => {})
      : () => {};

  document.documentElement.classList.add("jet-tauri");

  // --- Injected styles (self-contained; styles.css is untouched) ----------
  const style = document.createElement("style");
  style.textContent = `
    html.jet-tauri .jet-window-controls {
      display: flex; gap: 6px; align-items: center;
    }
    html.jet-tauri .jet-window-controls button {
      background: rgba(16, 12, 6, 0.9); color: #fbbf24;
      border: 1px solid rgba(245, 158, 11, 0.45); border-radius: 6px;
      font: 600 11px "Segoe UI", system-ui, sans-serif;
      padding: 4px 9px; cursor: pointer;
    }
    html.jet-tauri .jet-window-controls button:hover { background: rgba(245, 158, 11, 0.2); }
    html.jet-tauri .brand { cursor: move; }
    #jet-mini-badge {
      position: fixed; left: 50%; bottom: 6px; transform: translateX(-50%);
      z-index: 9999; display: none; pointer-events: none;
      font: 700 10px Consolas, monospace; letter-spacing: 0.14em;
      padding: 2px 8px; border-radius: 999px;
      background: rgba(10, 8, 5, 0.82); color: #fca5a5;
      border: 1px solid rgba(239, 68, 68, 0.7);
    }
    #jet-mini-badge.quiet { color: #fcd34d; border-color: rgba(245, 158, 11, 0.7); }
    #jet-backend-banner {
      position: fixed; top: 10px; left: 50%; transform: translateX(-50%);
      z-index: 9999; display: none;
      font: 600 12px "Segoe UI", system-ui, sans-serif;
      padding: 6px 14px; border-radius: 999px;
      background: rgba(40, 10, 5, 0.92); color: #fca5a5;
      border: 1px solid rgba(239, 68, 68, 0.7);
    }
    #jet-diagnostics-overlay {
      position: fixed; inset: 0; z-index: 10000; display: none;
      background: rgba(4, 3, 2, 0.88);
      align-items: center; justify-content: center;
    }
    #jet-diagnostics-card {
      width: min(720px, 92vw); max-height: 86vh; overflow: auto;
      background: #100c06; color: #f5efe6;
      border: 1px solid rgba(251, 191, 36, 0.55); border-radius: 12px;
      padding: 18px 20px;
      font: 13px "Segoe UI", system-ui, sans-serif;
    }
    #jet-diagnostics-card h2 { color: #fbbf24; font-size: 15px; margin-bottom: 10px; }
    #jet-diagnostics-card pre {
      white-space: pre-wrap; word-break: break-word;
      font: 12px Consolas, monospace; color: #e7dcc8;
    }
    #jet-diagnostics-close {
      margin-top: 14px; background: rgba(245, 158, 11, 0.18); color: #fbbf24;
      border: 1px solid rgba(245, 158, 11, 0.55); border-radius: 6px;
      padding: 6px 16px; cursor: pointer; font-weight: 600;
    }
    /* Mini-orb: transparent window, orb only, everything else hidden. */
    html.jet-mini, html.jet-mini body { background: transparent !important; }
    html.jet-mini .app-shell { background: transparent !important; padding: 0; }
    html.jet-mini .topbar, html.jet-mini .panel-left, html.jet-mini .panel-right,
    html.jet-mini .orb-header, html.jet-mini .controls-bar,
    html.jet-mini .confirm-banner, html.jet-mini .audio-hint,
    html.jet-mini .jet-window-controls { display: none !important; }
    html.jet-mini .main-grid { display: block; }
    html.jet-mini .center-stage {
      background: transparent !important; border: none !important;
      display: flex; align-items: center; justify-content: center;
      height: 100vh;
    }
    html.jet-mini .orb-wrap { cursor: pointer; }
    html.jet-mini #jet-orb { width: 150px !important; height: 150px !important; }
    html.jet-mini #jet-mini-badge.has-state { display: block; }
  `;
  document.head.appendChild(style);

  // --- Injected DOM --------------------------------------------------------
  const badge = document.createElement("div");
  badge.id = "jet-mini-badge";
  document.body.appendChild(badge);

  const banner = document.createElement("div");
  banner.id = "jet-backend-banner";
  banner.textContent = "Backend offline, sir — JET is restarting it…";
  document.body.appendChild(banner);

  const controls = document.createElement("div");
  controls.className = "jet-window-controls";
  const shrinkBtn = document.createElement("button");
  shrinkBtn.type = "button";
  shrinkBtn.textContent = "Mini orb";
  shrinkBtn.title = "Shrink to mini-orb (Ctrl+Alt+J toggles)";
  shrinkBtn.addEventListener("click", () => invoke("jet_collapse"));
  controls.appendChild(shrinkBtn);
  // Sit beside the existing Settings button instead of covering it.
  const topbarActions = document.querySelector(".topbar-actions");
  (topbarActions || document.body).appendChild(controls);

  const overlay = document.createElement("div");
  overlay.id = "jet-diagnostics-overlay";
  overlay.innerHTML =
    '<div id="jet-diagnostics-card"><h2>JET Diagnostics (EDITH)</h2>' +
    '<pre id="jet-diagnostics-body">Running diagnostics, sir…</pre>' +
    '<button id="jet-diagnostics-close" type="button">Close</button></div>';
  document.body.appendChild(overlay);
  overlay.querySelector("#jet-diagnostics-close").addEventListener("click", () => {
    overlay.style.display = "none";
  });
  overlay.addEventListener("click", (ev) => {
    if (ev.target === overlay) overlay.style.display = "none";
  });

  // --- Mode handling -------------------------------------------------------
  let mini = false;
  let savedDensity = null;

  function applyMode(nextMini) {
    mini = Boolean(nextMini);
    document.documentElement.classList.toggle("jet-mini", mini);
    document.documentElement.dataset.jetMode = mini ? "mini" : "expanded";
    window.__JET_MINI_MODE__ = mini;
    // Reduced particles in mini mode: announce it for app.js (current or
    // future listener) and use the optional density hook if present.
    // Mini target ~600 particles vs 900/1700/2600 expanded densities.
    window.dispatchEvent(
      new CustomEvent("jet:mini-mode", {
        detail: { mini, particleScale: mini ? 0.35 : 1, targetParticles: mini ? 600 : null },
      })
    );
    if (typeof window.__JET_SET_ORB_DENSITY__ === "function") {
      const select = document.getElementById("orb-density-select");
      if (mini) {
        savedDensity = select ? select.value : null;
        window.__JET_SET_ORB_DENSITY__("low");
      } else if (savedDensity) {
        window.__JET_SET_ORB_DENSITY__(savedDensity);
        savedDensity = null;
      }
    }
  }

  function applyBackendStatus(status) {
    if (!status) return;
    if (status.muted) {
      badge.textContent = "MIC MUTED";
      badge.className = "has-state";
    } else if (status.quiet_paused) {
      badge.textContent = "QUIET HOURS";
      badge.className = "has-state quiet";
    } else {
      badge.textContent = "";
      badge.className = "";
    }
    banner.style.display = status.healthy === false ? "block" : "none";
  }

  // --- Tray actions: Settings / Diagnostics --------------------------------
  async function runDiagnostics() {
    overlay.style.display = "flex";
    const body = overlay.querySelector("#jet-diagnostics-body");
    body.textContent = "Running diagnostics, sir…";
    try {
      const resp = await fetch("/api/diagnostics");
      const data = await resp.json();
      const text =
        (data && (data.message || (data.data && data.data.message))) ||
        JSON.stringify(data, null, 2);
      body.textContent = String(text);
    } catch (err) {
      body.textContent = `Diagnostics failed, sir: ${err.message}`;
    }
  }

  function handleUiAction(action) {
    if (action === "settings") {
      const panel = document.getElementById("settings-panel");
      const btn = document.getElementById("toggle-settings-btn");
      if (panel && btn && panel.classList.contains("hidden")) btn.click();
    } else if (action === "diagnostics") {
      runDiagnostics();
    }
  }

  listen("jet://mode", (event) => {
    applyMode(event.payload && event.payload.mode === "mini");
  });
  listen("jet://backend-status", (event) => applyBackendStatus(event.payload));
  listen("jet://ui-action", (event) => {
    handleUiAction(event.payload && event.payload.action);
    invoke("jet_ui_action_done");
  });

  // --- Mini-orb drag (move) vs click (expand); expanded drag strip ---------
  function startDragging() {
    try {
      const win = tauri.window && tauri.window.getCurrentWindow();
      if (win && typeof win.startDragging === "function") {
        win.startDragging().catch(() => {});
      }
    } catch (_err) {
      /* dragging is best-effort */
    }
  }

  let press = null;
  document.addEventListener("pointerdown", (ev) => {
    if (!mini) {
      // Frameless expanded window: drag by the brand block in the topbar.
      if (ev.target.closest && ev.target.closest(".brand")) startDragging();
      return;
    }
    press = { x: ev.clientX, y: ev.clientY, t: Date.now(), dragging: false };
  });
  document.addEventListener("pointermove", (ev) => {
    if (!mini || !press || press.dragging) return;
    if (Math.hypot(ev.clientX - press.x, ev.clientY - press.y) > 6) {
      press.dragging = true;
      startDragging();
    }
  });
  document.addEventListener("pointerup", () => {
    if (!mini || !press) return;
    const wasClick = !press.dragging && Date.now() - press.t < 500;
    press = null;
    if (wasClick) invoke("jet_expand");
  });

  // --- Report orb state / greeting / activity to Rust ----------------------
  let lastOrbState = "idle";
  let sawSpeaking = false;
  const pill = document.getElementById("state-pill");
  if (pill && typeof MutationObserver === "function") {
    new MutationObserver(() => {
      const state = (pill.textContent || "idle").trim().toLowerCase();
      if (state === lastOrbState) return;
      lastOrbState = state;
      invoke("jet_orb_state", { state });
      if (state === "speaking") sawSpeaking = true;
      if (sawSpeaking && state === "idle") {
        sawSpeaking = false;
        invoke("jet_greeting_done");
      }
    }).observe(pill, { childList: true, characterData: true, subtree: true });
  }

  // A confirmation prompt must never hide inside the mini-orb.
  const confirmBanner = document.getElementById("confirm-banner");
  if (confirmBanner && typeof MutationObserver === "function") {
    new MutationObserver(() => {
      if (!confirmBanner.classList.contains("hidden")) invoke("jet_expand");
    }).observe(confirmBanner, { attributes: true, attributeFilter: ["class"] });
  }

  let lastActivitySent = 0;
  const reportActivity = () => {
    const now = Date.now();
    if (now - lastActivitySent < 2000) return;
    lastActivitySent = now;
    invoke("jet_user_activity");
  };
  document.addEventListener("pointerdown", reportActivity);
  document.addEventListener("keydown", reportActivity);

  // --- "Start JET with Windows" toggle inside Settings ---------------------
  function injectAutostartToggle() {
    const scroll = document.querySelector("#settings-panel .settings-scroll");
    if (!scroll || document.getElementById("jet-autostart-toggle")) return;
    const group = document.createElement("div");
    group.className = "setting-group";
    group.innerHTML =
      '<div class="setting-subtitle">Desktop App (Tauri)</div>' +
      '<label class="check-row">' +
      '<input type="checkbox" id="jet-autostart-toggle" />' +
      "<span>Start JET with Windows (boot orb, then mini-orb)</span></label>" +
      '<p class="setting-hint">Ctrl+Alt+J expands / shrinks the orb. ' +
      "Tray icon: Open, Mute Mic, Settings, Diagnostics, Quit.</p>";
    scroll.insertBefore(group, scroll.firstChild);
    const toggle = group.querySelector("#jet-autostart-toggle");
    invoke("jet_autostart_status").then((enabled) => {
      toggle.checked = Boolean(enabled);
    });
    toggle.addEventListener("change", () => {
      invoke("jet_autostart_set", { enabled: toggle.checked }).then((actual) => {
        if (actual !== null) toggle.checked = Boolean(actual);
      });
    });
  }
  injectAutostartToggle();

  // --- Handshake: current mode/status + any queued tray action ------------
  invoke("jet_bridge_ready").then((info) => {
    if (!info) return;
    applyMode(info.mode === "mini");
    applyBackendStatus(info);
    if (info.pending_action) handleUiAction(info.pending_action);
  });
})();
