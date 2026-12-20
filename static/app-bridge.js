/* JET desktop app bridge (pywebview) — just the quantum aura.
 *
 * Active only in app mode (?app=1, set by desktop_app.py) or when the
 * pywebview JS API is present. In a plain browser this file is a no-op.
 *
 * App mode = ONLY the orb/aura on a transparent background:
 *   - html.jet-app hides topbar, panels, controls, headers (styles.css)
 *   - boot: expanded orb for the greeting, then shrink to mini-orb overlay
 *   - wake / listening / thinking / speaking / confirm -> expand
 *   - back to idle -> shrink again after a short grace period
 *   - click mini-orb -> expand; drag mini-orb -> move it (position saved)
 *   - double-click expanded orb -> shrink; right-click orb -> shrink/quit hint
 * Window sizing/moving is done by desktop_app.py via window.pywebview.api.
 */
(() => {
  "use strict";

  const params = new URLSearchParams(window.location.search);
  const appMode = params.get("app") === "1" || Boolean(window.pywebview);
  if (!appMode) return; // plain browser (dev only): unchanged dashboard

  const root = document.documentElement;
  root.classList.add("jet-app");
  root.classList.add("jet-expanded");
  root.dataset.jetMode = "expanded";
  // No scrollbars ever in the aura (mini window + dashboard layout used to
  // overflow and show a scrollbar on the black box).
  root.style.overflow = "hidden";
  if (document.body) document.body.style.overflow = "hidden";
  window.addEventListener("scroll", () => window.scrollTo(0, 0),
                          { passive: true });

  const api = () =>
    (window.pywebview && window.pywebview.api) || null;
  const call = (name, ...args) => {
    const a = api();
    if (a && typeof a[name] === "function") {
      try {
        return a[name](...args);
      } catch (err) {
        console.warn("[JET app] api call failed:", name, err);
      }
    }
    return null;
  };

  let mini = false;
  let savedDensity = null;
  let shrinkTimer = null;
  let sawGreetingSpeech = false;
  const bootAt = Date.now();

  function applyMode(nextMini) {
    mini = Boolean(nextMini);
    root.classList.toggle("jet-mini", mini);
    root.classList.toggle("jet-expanded", !mini);
    root.dataset.jetMode = mini ? "mini" : "expanded";
    window.__JET_MINI_MODE__ = mini;
    if (typeof window.__JET_SET_ORB_DENSITY__ === "function") {
      const select = document.getElementById("orb-density-select");
      if (mini) {
        savedDensity = select ? select.value : savedDensity;
        window.__JET_SET_ORB_DENSITY__("low"); // fewer particles, mini aura
      } else if (savedDensity) {
        window.__JET_SET_ORB_DENSITY__(savedDensity);
        savedDensity = null;
      }
    }
  }

  // desktop_app.py calls this after resizing the native window.
  window.__JET_APP_SET_MODE__ = (mode) => applyMode(mode === "mini");

  function expand() {
    clearTimeout(shrinkTimer);
    if (mini) {
      applyMode(false);
      call("expand");
    }
  }

  function shrink() {
    if (!mini) {
      applyMode(true);
      call("shrink");
    }
  }

  function shrinkSoon(ms) {
    clearTimeout(shrinkTimer);
    shrinkTimer = setTimeout(shrink, ms);
  }

  // Boot greeting: expanded aura first, then mini-orb overlay by default.
  // If the greeting speaks, shrink shortly after it finishes; otherwise
  // shrink after 10s so JET never sits as a big window uninvited.
  shrinkSoon(10000);

  // Wake / activity expands; idle shrinks. Driven by the existing state pill
  // that app.js updates (idle/listening/thinking/speaking/executing/error).
  const pill = document.getElementById("state-pill");
  if (pill && typeof MutationObserver === "function") {
    let last = "idle";
    new MutationObserver(() => {
      const state = (pill.textContent || "idle").trim().toLowerCase();
      if (state === last) return;
      last = state;
      if (state === "speaking" && Date.now() - bootAt < 30000) {
        sawGreetingSpeech = true;
      }
      if (["listening", "thinking", "speaking", "executing", "error"]
          .includes(state)) {
        expand();
      } else if (state === "idle") {
        // Greeting just finished -> settle into mini-orb; after a command,
        // linger a little for follow-ups, then shrink.
        shrinkSoon(sawGreetingSpeech ? 2500 : 6000);
        sawGreetingSpeech = false;
      }
    }).observe(pill, { childList: true, characterData: true, subtree: true });
  }

  // A confirmation prompt must never hide inside the mini-orb.
  const confirmBanner = document.getElementById("confirm-banner");
  if (confirmBanner && typeof MutationObserver === "function") {
    new MutationObserver(() => {
      if (!confirmBanner.classList.contains("hidden")) expand();
    }).observe(confirmBanner, { attributes: true, attributeFilter: ["class"] });
  }

  // Click mini-orb = expand; drag mini-orb = move; double-click = shrink.
  let press = null;
  document.addEventListener("pointerdown", (ev) => {
    press = { x: ev.clientX, y: ev.clientY, t: Date.now(), dragging: false };
  });
  document.addEventListener("pointermove", (ev) => {
    if (!press) return;
    const dx = ev.clientX - press.x;
    const dy = ev.clientY - press.y;
    if (!press.dragging && Math.hypot(dx, dy) > 6) press.dragging = true;
    if (press.dragging && mini) {
      call("move_by", Math.round(dx), Math.round(dy));
      press.x = ev.clientX;
      press.y = ev.clientY;
    }
  });
  document.addEventListener("pointerup", (ev) => {
    if (!press) return;
    const wasClick = !press.dragging && Date.now() - press.t < 500;
    press = null;
    if (!wasClick) return;
    if (mini) {
      expand();
    } else if (ev.target.closest && ev.target.closest("#confirm-banner")) {
      shrinkSoon(6000); // let the user answer first
    }
  });
  document.addEventListener("dblclick", () => {
    if (!mini) shrink();
  });
  document.addEventListener("contextmenu", (ev) => {
    ev.preventDefault(); // no browser chrome / context menu in the aura
    if (!mini) shrink();
  });
})();
