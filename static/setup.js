"use strict";
/* JET first-run setup wizard. Keys go straight to the local backend (.env),
   are cleared from the inputs immediately after saving, and are never stored
   in browser storage or rendered back. */
(function () {
  const $ = (id) => document.getElementById(id);

  function setStatus(el, text, ok) {
    el.textContent = text || "";
    el.className = "setup-status" + (text ? (ok ? " ok" : " err") : "");
  }

  async function loadStatus() {
    try {
      const res = await fetch("/api/setup/status");
      if (!res.ok) throw new Error("status " + res.status);
      const data = await res.json();
      Object.entries(data.keys_present || {}).forEach(([name, present]) => {
        const el = $("state-" + name);
        if (el) {
          el.textContent = present ? "— saved" : "— not saved";
          el.classList.toggle("present", Boolean(present));
        }
      });
      const loc = data.location || {};
      if (loc.city && !$("loc-city").value) $("loc-city").value = loc.city;
      if (loc.timezone && !$("loc-tz").value) $("loc-tz").value = loc.timezone;
    } catch (err) {
      setStatus($("setup-status"), "Could not load setup status: " + err.message, false);
    }
  }

  function collectPayload() {
    const keys = {};
    const groq = $("key-groq").value.trim();
    const gemini = $("key-gemini").value.trim();
    const openrouter = $("key-openrouter").value.trim();
    if (groq) keys.GROQ_API_KEY = groq;
    if (gemini) keys.GEMINI_API_KEY = gemini;
    if (openrouter) keys.OPENROUTER_API_KEY = openrouter;

    const location = {};
    const city = $("loc-city").value.trim();
    if (city) location.city = city;
    const lat = $("loc-lat").value.trim();
    const lon = $("loc-lon").value.trim();
    if (lat && lon) {
      location.latitude = Number(lat);
      location.longitude = Number(lon);
    }
    const tz = $("loc-tz").value.trim();
    if (tz) location.timezone = tz;
    return { keys, location };
  }

  function clearKeyInputs() {
    ["key-groq", "key-gemini", "key-openrouter"].forEach((id) => { $(id).value = ""; });
  }

  async function saveSetup() {
    const btn = $("save-setup-btn");
    btn.disabled = true;
    try {
      const res = await fetch("/api/setup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(collectPayload()),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || ("save failed (" + res.status + ")"));
      clearKeyInputs();
      const saved = (data.saved_keys || []).join(", ");
      setStatus($("setup-status"),
        "Saved locally" + (saved ? " (" + saved + ")" : "") +
        (data.location_saved ? " + location" : "") +
        ". Keys are stored only in .env on this PC.", true);
      await loadStatus();
    } catch (err) {
      setStatus($("setup-status"), err.message, false);
    } finally {
      btn.disabled = false;
    }
  }

  async function testProvider(provider) {
    const statusEl = $("provider-test-status");
    setStatus(statusEl, "Testing " + provider + "…", true);
    try {
      const res = await fetch("/api/providers/test", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ provider }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || ("test failed (" + res.status + ")"));
      const ok = Boolean(data.ok);
      setStatus(statusEl,
        provider + ": " + (ok ? "OK" : "not ready") +
        (data.model ? " (" + data.model + ")" : "") +
        (data.latency_ms != null ? " · " + data.latency_ms + "ms" : "") +
        (!ok && data.error ? " — " + data.error : ""), ok);
    } catch (err) {
      setStatus(statusEl, provider + ": " + err.message, false);
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    loadStatus();
    $("save-setup-btn").addEventListener("click", saveSetup);
    document.querySelectorAll("[data-test-provider]").forEach((btn) => {
      btn.addEventListener("click", () => testProvider(btn.dataset.testProvider));
    });
  });
})();
