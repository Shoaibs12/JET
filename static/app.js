/* JET Phase 1A Orb Canvas 2D UI + WebSocket + WebAudio STT/TTS */

(() => {
  "use strict";

  const state = {
    ws: null,
    orbState: "idle",
    stepText: "",
    progress: 0,
    config: null,
    activeConfirmId: null,
    isRecording: false,
    recordingStartedAt: 0,
    mediaRecorder: null,
    micStream: null,
    micChunks: [],
    audioCtx: null,
    micAnalyser: null,
    ttsAnalyser: null,
    ttsQueue: [],
    ttsPlaying: false,
    ttsServerDone: true,
    currentTtsSource: null,
    animId: null,
    lastFrameTs: 0,
    phase: 0,
    orbDensity: "medium",
    particles: [],
    filaments: [],
    sparks: [],
    projX: new Float32Array(0),
    projY: new Float32Array(0),
    projZ: new Float32Array(0),
    projR: new Float32Array(0),
    fpsFrames: 0,
    fpsLastSampleTs: 0,
    fps: 0,
    micLevel: 0,
    ttsLevel: 0,
    micWave: new Uint8Array(64),
    ttsFreq: new Uint8Array(64),
    micMuted: false,
    wakeMode: "wake",
    wakeActive: false,
    conversationActive: false,
    wakeQuietPaused: false,
    ttsPlaybackReported: false,
    lastUsage: null,
    providerOrder: ["groq", "gemini", "openrouter", "ollama"],
    lastTelemetrySentAt: 0,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);

  const canvas = $("jet-orb");
  const ctx = canvas.getContext("2d");

  // --- Clock ---
  function updateClock() {
    const now = new Date();
    $("clock-time").textContent = now.toLocaleTimeString([], { hour12: true });
    $("clock-date").textContent = now.toLocaleDateString([], {
      weekday: "short",
      year: "numeric",
      month: "short",
      day: "numeric",
    });
  }
  updateClock();
  setInterval(updateClock, 1000);

  // --- WebAudio Helpers ---
  function ensureAudioCtx() {
    if (!state.audioCtx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (AC) {
        state.audioCtx = new AC();
        state.ttsAnalyser = state.audioCtx.createAnalyser();
        state.ttsAnalyser.fftSize = 128;
        state.ttsAnalyser.smoothingTimeConstant = 0.75;
        state.ttsAnalyser.connect(state.audioCtx.destination);
      }
    }
    if (state.audioCtx && state.audioCtx.state === "suspended") {
      state.audioCtx.resume().then(() => {
        $("audio-hint").classList.add("hidden");
      }).catch(() => {
        $("audio-hint").classList.remove("hidden");
      });
    }
    return state.audioCtx;
  }

  window.addEventListener("pointerdown", () => {
    const ac = ensureAudioCtx();
    if (ac && ac.state === "running") {
      $("audio-hint").classList.add("hidden");
      if (!state.ttsPlaying && state.ttsQueue.length > 0) {
        if (state.ttsQueue.length === 0 && state.ttsServerDone && state.orbState === "speaking") {
          setOrbState("idle", "");
        }
        playNextTtsChunk();
      }
    }
  });

  function base64ToArrayBuffer(b64) {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i += 1) {
      bytes[i] = bin.charCodeAt(i);
    }
    return bytes.buffer;
  }

  function reportTtsPlayback(active) {
    const flag = Boolean(active);
    if (state.ttsPlaybackReported === flag) return;
    state.ttsPlaybackReported = flag;
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: "tts_playback", active: flag }));
    }
  }

  function playWakeChime() {
    const ac = ensureAudioCtx();
    if (!ac || ac.state !== "running") return;
    try {
      const now = ac.currentTime;
      const osc = ac.createOscillator();
      const gain = ac.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(660, now);
      osc.frequency.exponentialRampToValueAtTime(990, now + 0.14);
      gain.gain.setValueAtTime(0.001, now);
      gain.gain.linearRampToValueAtTime(0.075, now + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.18);
      osc.connect(gain);
      gain.connect(ac.destination);
      osc.start(now);
      osc.stop(now + 0.19);
    } catch (_) {}
  }

  function stopAllTtsAudio() {
    state.ttsQueue = [];
    if (state.currentTtsSource) {
      try {
        state.currentTtsSource.onended = null;
        state.currentTtsSource.stop();
      } catch (_) {}
      state.currentTtsSource = null;
    }
    state.ttsPlaying = false;
    state.ttsLevel = 0;
    reportTtsPlayback(false);
  }

  async function playNextTtsChunk() {
    if (state.ttsPlaying || state.ttsQueue.length === 0) return;
    const ac = ensureAudioCtx();
    if (!ac) return;
    if (ac.state === "suspended") {
      $("audio-hint").classList.remove("hidden");
      reportTtsPlayback(false);
      return;
    }

    state.ttsPlaying = true;
    reportTtsPlayback(true);
    const item = state.ttsQueue.shift();
    try {
      const buffer = await ac.decodeAudioData(item.arrayBuffer);
      const src = ac.createBufferSource();
      src.buffer = buffer;
      src.connect(state.ttsAnalyser);
      state.currentTtsSource = src;
      src.onended = () => {
        if (state.currentTtsSource === src) {
          state.currentTtsSource = null;
        }
        state.ttsPlaying = false;
        if (state.ttsQueue.length === 0 && state.ttsServerDone) {
          reportTtsPlayback(false);
          if (state.orbState === "speaking") {
            setOrbState("idle", "");
          }
        }
        playNextTtsChunk();
      };
      src.start(0);
    } catch (_) {
      state.ttsPlaying = false;
      if (state.ttsQueue.length === 0 && state.ttsServerDone) {
        reportTtsPlayback(false);
      }
      playNextTtsChunk();
    }
  }

  function enqueueTtsMp3Buffer(arrayBuffer) {
    state.ttsQueue.push({ arrayBuffer });
    playNextTtsChunk();
  }

  function renderHandsFreeStatus(hf) {
    if (!hf) return;
    state.micMuted = Boolean(hf.muted);
    state.wakeMode = hf.mode || "wake";
    state.wakeActive = Boolean(hf.stream_open);
    state.conversationActive = Boolean(hf.conversation_active);
    state.wakeQuietPaused = Boolean(hf.quiet_paused);

    const wakePill = $("wake-pill");
    if (wakePill) {
      wakePill.className = "wake-pill";
      if (state.micMuted) {
        wakePill.textContent = "MIC MUTED";
        wakePill.classList.add("wake-muted");
      } else if (state.wakeQuietPaused) {
        wakePill.textContent = "QUIET PAUSED";
        wakePill.classList.add("wake-paused");
      } else if (state.conversationActive) {
        wakePill.textContent = "CONVERSATION";
        wakePill.classList.add("wake-convo");
      } else if (state.wakeMode === "wait_command" || state.wakeMode === "recording") {
        wakePill.textContent = "MIC CAPTURE";
        wakePill.classList.add("wake-capture");
      } else if (state.wakeActive) {
        wakePill.textContent = "MIC LIVE";
        wakePill.classList.add("wake-live");
      } else {
        wakePill.textContent = "WAKE OFF";
        wakePill.classList.add("wake-paused");
      }
    }

    const muteBtn = $("mute-mic-btn");
    const muteLabel = $("mute-mic-label");
    if (muteBtn && muteLabel) {
      muteBtn.classList.toggle("muted", state.micMuted);
      muteLabel.textContent = state.micMuted ? "Unmute Mic" : "Mute Mic";
    }
    if ($("hf-muted-toggle")) {
      $("hf-muted-toggle").checked = state.micMuted;
    }
  }

  async function setHandsFreeMuted(muted) {
    try {
      const resp = await fetch("/api/handsfree/mute", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ muted: Boolean(muted) }),
      });
      if (resp.ok) {
        const data = await resp.json();
        renderHandsFreeStatus(data.hands_free || data);
        if (state.orbState === "idle") {
          setOrbState("idle", "");
        }
        return;
      }
    } catch (_) {}
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: "set_mute", muted: Boolean(muted) }));
    }
  }

  // --- UI Updaters ---
  function setOrbState(newState, stepText = "", progress = 0) {
    const allowed = ["idle", "listening", "thinking", "speaking", "executing", "error"];
    const validState = allowed.includes(newState) ? newState : "idle";
    state.orbState = validState;
    state.stepText = stepText || "";
    if (typeof progress === "number") {
      state.progress = Math.max(0, Math.min(1, progress));
    }

    const pill = $("state-pill");
    pill.textContent = validState.toUpperCase();
    pill.className = `state-pill state-${validState}`;
    if (state.micMuted && validState === "idle") {
      $("step-caption").textContent = "Microphone muted (hands-free paused)";
    } else if (state.conversationActive && validState === "idle") {
      $("step-caption").textContent = "Conversation active — speak a follow-up (or say 'that's all')";
    } else {
      $("step-caption").textContent = state.stepText || (validState === "idle" ? "All systems standby" : "");
    }
  }

  function renderStats(stats) {
    if (!stats) return;
    $("stat-cpu").textContent = `${stats.cpu_percent ?? "--"}%`;
    $("stat-ram").textContent = `${stats.ram_percent ?? "--"}%`;
    $("stat-ram-detail").textContent = `${stats.ram_used_mb ?? "--"} / ${stats.ram_total_mb ?? "--"} MB`;
    if (stats.battery) {
      $("stat-battery").textContent = `${stats.battery.percent}%`;
      $("stat-battery-sub").textContent = stats.battery.plugged_in ? "Charging" : "On battery";
    } else {
      $("stat-battery").textContent = "AC";
      $("stat-battery-sub").textContent = "No battery reported";
    }
    $("stat-jet-ram").textContent = `${stats.jet_ram_mb ?? "--"} MB`;
    $("stat-vol").textContent = stats.muted
      ? "Muted"
      : `Vol: ${stats.volume_percent ?? "--"}%`;
  }

  function renderUsage(usage) {
    if (!usage) return;
    const used = usage.cloud_used ?? 0;
    const budget = usage.cloud_budget ?? 200;
    $("stat-cloud-budget").textContent = `Cloud today: ${used}/${budget}`;
    const box = $("budget-box");
    if (box) {
      box.classList.toggle("warn", used >= Math.floor(0.8 * budget));
    }

    const byModel = usage.by_model || {};
    const m20 = byModel["openai/gpt-oss-20b"] || {};
    const m120 = byModel["openai/gpt-oss-120b"] || {};
    const r20 = m20.cooling_down
      ? `cool ${m20.cooldown_remaining_sec}s`
      : (m20.remaining_requests !== null && m20.remaining_requests !== undefined ? m20.remaining_requests : "--");
    const r120 = m120.cooling_down
      ? `cool ${m120.cooldown_remaining_sec}s`
      : (m120.remaining_requests !== null && m120.remaining_requests !== undefined ? m120.remaining_requests : "--");
    const sttUsed = usage.whisper_used ?? 0;
    const sttBudget = usage.whisper_budget ?? 100;
    $("stat-cloud-models").textContent = `20b rem: ${r20} | 120b rem: ${r120} | STT: ${sttUsed}/${sttBudget}`;
  }

  function appendTranscriptMessage(msg) {
    if (!msg) return;
    const feed = $("transcript-feed");
    const div = document.createElement("div");
    div.className = `msg-bubble ${msg.role === "user" ? "user" : "assistant"}`;
    const timeStr = (msg.created_at || "").slice(11, 19) || new Date().toLocaleTimeString([], { hour12: false });
    const roleLabel = msg.role === "user" ? "YOU" : `JET (${msg.source || "core"})`;
    div.innerHTML = `<div class="msg-meta"><span></span><span></span></div><div class="msg-body"></div>`;
    div.querySelector(".msg-meta").children[0].textContent = roleLabel;
    div.querySelector(".msg-meta").children[1].textContent = timeStr;
    div.querySelector(".msg-body").textContent = msg.content || "";
    feed.appendChild(div);
    feed.scrollTop = feed.scrollHeight;
  }

  function renderTranscriptHistory(history) {
    const feed = $("transcript-feed");
    feed.innerHTML = "";
    (history || []).forEach(appendTranscriptMessage);
  }

  function upsertTaskStep(ev) {
    const list = $("steps-list");
    const empty = list.querySelector(".step-empty");
    if (empty) empty.remove();

    const stepId = `step-${ev.step_num}-${ev.tool}`;
    let li = document.getElementById(stepId);
    if (!li) {
      li = document.createElement("li");
      li.id = stepId;
      list.appendChild(li);
    }
    li.className = `step-item ${ev.status || "running"}`;
    li.innerHTML = `<div class="step-top"><span></span><span></span></div><div class="step-detail"></div>`;
    li.querySelector(".step-top").children[0].textContent = `${ev.step_num}/${ev.max_steps} • ${ev.tool}`;
    li.querySelector(".step-top").children[1].textContent = (ev.status || "").toUpperCase();
    li.querySelector(".step-detail").textContent = ev.detail || "";
    $("steps-badge").textContent = `${ev.step_num}/${ev.max_steps}`;
    list.scrollTop = list.scrollHeight;
  }

  function clearStepsForNewTask() {
    $("steps-list").innerHTML = `<li class="step-empty">Awaiting tool steps...</li>`;
    $("steps-badge").textContent = "Active";
  }

  function showConfirmPrompt(ev) {
    state.activeConfirmId = ev.confirm_id;
    $("confirm-text").textContent = ev.prompt || "Confirm action?";
    $("confirm-banner").classList.remove("hidden");
  }

  function sendConfirm(approved) {
    if (!state.activeConfirmId || !state.ws) return;
    state.ws.send(
      JSON.stringify({
        type: "confirm_response",
        confirm_id: state.activeConfirmId,
        approved,
      })
    );
    state.activeConfirmId = null;
    $("confirm-banner").classList.add("hidden");
  }

  $("confirm-yes-btn").addEventListener("click", () => sendConfirm(true));
  $("confirm-no-btn").addEventListener("click", () => sendConfirm(false));

  // --- Settings UI ---
  function parseIntFromStr(val, fallback = 0) {
    const m = String(val ?? "").match(/([+-]?\d+)/);
    return m ? parseInt(m[1], 10) : fallback;
  }

  function populateSettings(cfg) {
    if (!cfg) return;
    state.config = cfg;

    const voiceSelect = $("voice-select");
    voiceSelect.innerHTML = "";
    const voices = (cfg.voice && cfg.voice.available_voices) || [];
    voices.forEach((v) => {
      const opt = document.createElement("option");
      opt.value = v.id;
      opt.textContent = v.label || v.id;
      voiceSelect.appendChild(opt);
    });
    if (cfg.voice && cfg.voice.name) {
      voiceSelect.value = cfg.voice.name;
      $("voice-active-badge").textContent = cfg.voice.name;
    }

    const speedNum = parseIntFromStr(cfg.voice?.speed, 0);
    $("speed-slider").value = speedNum;
    $("speed-val").textContent = `${speedNum >= 0 ? "+" : ""}${speedNum}%`;

    const pitchNum = parseIntFromStr(cfg.voice?.pitch, 0);
    $("pitch-slider").value = pitchNum;
    $("pitch-val").textContent = `${pitchNum >= 0 ? "+" : ""}${pitchNum}Hz`;

    $("personality-select").value = cfg.personality || "formal";
    if ($("stt-mode-select")) {
      $("stt-mode-select").value = cfg.models?.stt_mode || "auto";
    }
    if ($("orb-density-select")) {
      const dens = cfg.orb_density || "medium";
      $("orb-density-select").value = dens;
      setOrbDensity(dens);
    }

    const g = cfg.greeting || {};
    $("greeting-enabled").checked = g.enabled !== false;
    $("briefing-enabled").checked = g.briefing_enabled !== false;
    $("address-style").value = g.address_style || "sir";
    $("quiet-start").value = g.quiet_hours_start || "23:00";
    $("quiet-end").value = g.quiet_hours_end || "07:00";

    const w = cfg.weather || {};
    if ($("weather-city")) {
      $("weather-city").value = w.city || "Nagpur, Maharashtra";
    }
    if ($("weather-coords-badge")) {
      const lat = Number(w.latitude ?? 21.1458).toFixed(2);
      const lon = Number(w.longitude ?? 79.0882).toFixed(2);
      $("weather-coords-badge").textContent = `${lat}, ${lon}`;
    }

    const newsList = $("news-feeds-list");
    if (newsList) {
      newsList.innerHTML = "";
      (cfg.news?.feeds || []).forEach((feed) => {
        const row = document.createElement("label");
        row.className = "check-row news-item";
        row.dataset.id = feed.id;
        row.innerHTML = `
          <input type="checkbox" class="news-feed-toggle" />
          <span class="news-feed-name"></span>
          <span class="badge news-cat"></span>
        `;
        row.querySelector(".news-feed-toggle").checked = Boolean(feed.enabled);
        row.querySelector(".news-feed-name").textContent = feed.name || feed.id;
        row.querySelector(".news-cat").textContent = String(feed.category || "news").toUpperCase();
        newsList.appendChild(row);
      });
    }

    const hf = cfg.hands_free || {};
    if ($("hf-muted-toggle")) {
      $("hf-muted-toggle").checked = Boolean(hf.muted);
    }
    if ($("hf-chime-toggle")) {
      $("hf-chime-toggle").checked = hf.chime_enabled !== false;
    }
    if ($("hf-quiet-toggle")) {
      $("hf-quiet-toggle").checked = hf.pause_in_quiet_hours !== false;
    }
    if ($("hf-natural-toggle")) {
      $("hf-natural-toggle").checked = hf.natural_interruption !== false;
    }
    if ($("hf-natural-sens")) {
      const ns = Number(hf.natural_interruption_sensitivity ?? 0.55);
      $("hf-natural-sens").value = ns;
      if ($("hf-natural-sens-val")) $("hf-natural-sens-val").textContent = ns.toFixed(2);
    }
    state.micMuted = Boolean(hf.muted);

    const sv = cfg.speaker_verification || {};
    if ($("sv-mode-select")) {
      $("sv-mode-select").value = sv.mode === "anyone" ? "anyone" : "owner_only";
    }
    if ($("sv-threshold-slider")) {
      const t = Number(sv.threshold ?? 0.62);
      $("sv-threshold-slider").value = t;
      if ($("sv-threshold-val")) $("sv-threshold-val").textContent = t.toFixed(2);
    }

    // Wake phrases registry
    const wakeList = $("wake-list");
    wakeList.innerHTML = "";
    (cfg.wake_phrases || []).forEach((item, idx) => {
      const row = document.createElement("div");
      row.className = "wake-item";
      row.innerHTML = `
        <label class="check-row">
          <input type="checkbox" class="wake-toggle" data-idx="${idx}" />
          <span class="wake-name"></span>
        </label>
        <span class="wake-sens-val"></span>
        <div class="wake-sens">
          <span>Sensitivity</span>
          <input type="range" class="wake-range" min="0.1" max="1.0" step="0.05" data-idx="${idx}" />
        </div>
      `;
      row.querySelector(".wake-name").textContent = item.phrase;
      row.querySelector(".wake-toggle").checked = Boolean(item.enabled);
      const sens = Number(item.sensitivity ?? 0.55);
      row.querySelector(".wake-range").value = sens;
      row.querySelector(".wake-sens-val").textContent = sens.toFixed(2);
      row.querySelector(".wake-range").addEventListener("input", (e) => {
        row.querySelector(".wake-sens-val").textContent = Number(e.target.value).toFixed(2);
      });
      wakeList.appendChild(row);
    });

    if (typeof syncPersonalitySettingsUI === "function") {
      syncPersonalitySettingsUI(cfg);
    }
    if (typeof renderProvidersSettings === "function") {
      renderProvidersSettings(cfg, state.lastUsage);
    }
  }

  function syncPersonalitySettingsUI(cfg) {
    const ps = (cfg && cfg.personality_settings) || {};
    if ($("personality-select")) {
      const m = ps.mode || "auto";
      $("personality-select").value = ["auto", "jarvis", "friday", "edith"].includes(m) ? m : "auto";
    }
    if ($("humour-slider")) {
      const hv = ps.humour ?? 55;
      $("humour-slider").value = hv;
      if ($("humour-val")) $("humour-val").textContent = String(hv);
    }
    if ($("formality-slider")) {
      const fv = ps.formality ?? 70;
      $("formality-slider").value = fv;
      if ($("formality-val")) $("formality-val").textContent = String(fv);
    }
    if ($("proactive-suggestions-toggle")) {
      $("proactive-suggestions-toggle").checked = ps.proactive_suggestions !== false;
    }
  }

  function renderProvidersSettings(cfg, usageSnap) {
    const container = $("providers-list");
    if (!container || !cfg) return;
    const pCfg = cfg.providers || {};
    const order = Array.isArray(pCfg.order) && pCfg.order.length ? [...pCfg.order] : ["groq", "gemini", "openrouter", "ollama"];
    state.providerOrder = order;
    if ($("or-privacy-toggle")) {
      $("or-privacy-toggle").checked = pCfg.openrouter_privacy_filter !== false;
    }

    const uProviders = (usageSnap && usageSnap.providers) || {};
    const labels = {
      groq: "Groq (Primary Tool Brain)",
      gemini: "Gemini Flash (Privacy-Locked Public Chat)",
      openrouter: "OpenRouter (:free Models)",
      ollama: "Ollama (Offline Local Fallback)",
    };

    container.innerHTML = "";
    order.forEach((pname, idx) => {
      const sub = pCfg[pname] || {};
      const u = uProviders[pname] || {};
      const modelsStr = Array.isArray(sub.models) ? sub.models.join(", ") : "";
      const used = u.used ?? 0;
      const limitStr = u.limit ? `${used}/${u.limit} req` : `${used} req`;
      const tokStr = `${u.tokens ?? 0} tok`;
      const privacyTag = pname === "gemini"
        ? "Privacy locked (non-personal only)"
        : (pname === "openrouter" ? (pCfg.openrouter_privacy_filter !== false ? "Non-personal only" : "All prompts allowed") : "Private + Tools OK");

      const card = document.createElement("div");
      card.className = "provider-card";
      card.dataset.provider = pname;
      card.innerHTML = `
        <div class="provider-head">
          <label class="check-row">
            <input type="checkbox" class="provider-enable" ${sub.enabled !== false ? "checked" : ""} />
            <strong>${idx + 1}. ${labels[pname] || pname}</strong>
          </label>
          <div class="provider-controls">
            <button type="button" class="btn btn-sm provider-up" ${idx === 0 ? "disabled" : ""}>Up</button>
            <button type="button" class="btn btn-sm provider-down" ${idx === order.length - 1 ? "disabled" : ""}>Down</button>
            <button type="button" class="btn btn-sm provider-test">Test</button>
          </div>
        </div>
        <div class="provider-meta">
          <span>Today: ${limitStr} · ${tokStr}</span>
          <span>${privacyTag}</span>
          ${u.cooling_down ? "<span style='color:#fca5a5;'>Cooling down</span>" : ""}
        </div>
        <input type="text" class="input-field provider-models-input" value="${modelsStr.replace(/"/g, "&quot;")}" ${pname === "ollama" ? "placeholder='phi4-mini'" : "placeholder='Comma-separated models'"} />
        <div class="provider-test-out"></div>
      `;

      card.querySelector(".provider-up").addEventListener("click", () => {
        if (idx <= 0) return;
        const nextOrder = [...state.providerOrder];
        [nextOrder[idx - 1], nextOrder[idx]] = [nextOrder[idx], nextOrder[idx - 1]];
        state.config.providers.order = nextOrder;
        renderProvidersSettings(state.config, state.lastUsage);
      });
      card.querySelector(".provider-down").addEventListener("click", () => {
        if (idx >= state.providerOrder.length - 1) return;
        const nextOrder = [...state.providerOrder];
        [nextOrder[idx], nextOrder[idx + 1]] = [nextOrder[idx + 1], nextOrder[idx]];
        state.config.providers.order = nextOrder;
        renderProvidersSettings(state.config, state.lastUsage);
      });
      card.querySelector(".provider-test").addEventListener("click", async () => {
        const outEl = card.querySelector(".provider-test-out");
        outEl.textContent = "Testing live call...";
        try {
          const resp = await fetch("/api/providers/test", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ provider: pname }),
          });
          const data = await resp.json();
          if (data.ok) {
            const hdr = data.remaining_requests != null ? ` · rem ${data.remaining_requests}` : "";
            outEl.style.color = "#6ee7b7";
            outEl.textContent = `OK (${data.model}) · ${data.latency_ms}ms${hdr}`;
          } else {
            outEl.style.color = "#fca5a5";
            outEl.textContent = `FAIL: ${data.error || "unavailable"}`;
          }
          const uResp = await fetch("/api/usage");
          if (uResp.ok) state.lastUsage = await uResp.json();
        } catch (err) {
          outEl.style.color = "#fca5a5";
          outEl.textContent = `ERR: ${err.message}`;
        }
      });

      container.appendChild(card);
    });
  }

  function collectProvidersPayloadFromUI() {
    const cards = Array.from(document.querySelectorAll("#providers-list .provider-card"));
    const order = cards.map((c) => c.dataset.provider).filter(Boolean);
    const out = {
      order: order.length ? order : state.providerOrder,
      openrouter_privacy_filter: $("or-privacy-toggle") ? $("or-privacy-toggle").checked : true,
    };
    cards.forEach((c) => {
      const p = c.dataset.provider;
      if (!p) return;
      const enabled = Boolean(c.querySelector(".provider-enable")?.checked);
      const rawModels = String(c.querySelector(".provider-models-input")?.value || "");
      const models = rawModels.split(",").map((s) => s.trim()).filter(Boolean);
      out[p] = { enabled };
      if (models.length) out[p].models = models;
    });
    return out;
  }

  // --- Owner Voice Enrollment & Controls ---
  const svState = {
    phrases: [
      "Hey Jet, open my daily briefing",
      "Okay Jet, what's the weather today",
      "Read me the latest document in Downloads",
      "Close the current browser tab",
      "Good morning Jet, all systems online",
    ],
    stepIndex: 0,
    sessionId: "ui_" + Math.random().toString(36).slice(2, 10),
    recording: false,
    mediaRecorder: null,
    mediaStream: null,
    chunks: [],
  };

  function renderSpeakerStatus(svStatus) {
    if (!svStatus) return;
    if (Array.isArray(svStatus.enrollment_phrases) && svStatus.enrollment_phrases.length >= 5) {
      svState.phrases = svStatus.enrollment_phrases;
    }
    const badge = $("sv-status-badge");
    const statusHint = $("sv-enroll-status");
    if (badge) {
      if (!svStatus.model_ready) {
        badge.textContent = "Model Pending";
        badge.className = "badge";
      } else if (svStatus.enrolled) {
        badge.textContent = svStatus.effective_owner_gate_active ? "Owner Gate Active" : "Enrolled (Anyone Mode)";
        badge.className = "badge";
      } else {
        badge.textContent = "Not Enrolled";
        badge.className = "badge";
      }
    }
    if (statusHint && !svState.recording) {
      if (svStatus.enrolled) {
        const lat = svStatus.last_latency_ms ? `, last check ${svStatus.last_latency_ms}ms` : "";
        const rss = svStatus.load_rss_delta_mb ? `, +${svStatus.load_rss_delta_mb} MB RAM` : "";
        statusHint.textContent = `Voiceprint ready (${svStatus.embedding_dim || 0}-d vector${lat}${rss}).`;
      } else if (!svStatus.model_ready) {
        statusHint.textContent = "Waiting for sherpa-onnx speaker model to finish installing/downloading.";
      } else {
        statusHint.textContent = "Not enrolled yet — record all 5 phrases below to lock hands-free mode to your voice.";
      }
    }
    updateEnrollPromptUI();
  }

  function updateEnrollPromptUI() {
    const idx = Math.max(0, Math.min(svState.stepIndex, svState.phrases.length - 1));
    if ($("sv-enroll-progress")) {
      $("sv-enroll-progress").textContent = `Phrase ${idx + 1} / ${svState.phrases.length}`;
    }
    if ($("sv-enroll-phrase-text")) {
      $("sv-enroll-phrase-text").textContent = `"${svState.phrases[idx]}"`;
    }
  }

  if ($("sv-threshold-slider")) {
    $("sv-threshold-slider").addEventListener("input", (e) => {
      if ($("sv-threshold-val")) $("sv-threshold-val").textContent = Number(e.target.value).toFixed(2);
    });
  }

  async function finishEnrollRecording() {
    const mr = svState.mediaRecorder;
    svState.recording = false;
    if ($("sv-record-phrase-btn")) {
      $("sv-record-phrase-btn").textContent = "Encoding...";
      $("sv-record-phrase-btn").disabled = true;
      $("sv-record-phrase-btn").classList.remove("recording-live");
    }
    const blob = new Blob(svState.chunks, { type: (mr && mr.mimeType) || "audio/webm" });
    svState.chunks = [];
    if (svState.mediaStream) {
      svState.mediaStream.getTracks().forEach((t) => t.stop());
      svState.mediaStream = null;
    }

    try {
      const fd = new FormData();
      fd.append("audio", blob, `enroll_${svState.stepIndex}.webm`);
      fd.append("phrase_index", String(svState.stepIndex));
      fd.append("session_id", svState.sessionId);
      const resp = await fetch("/api/speaker/enroll-phrase", { method: "POST", body: fd });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        throw new Error(data.message || `HTTP ${resp.status}`);
      }
      if (data.completed) {
        svState.stepIndex = 0;
        if ($("sv-enroll-status")) {
          $("sv-enroll-status").textContent = `Enrollment complete (${data.latency_ms}ms). Owner gate is active.`;
        }
        if (data.status) renderSpeakerStatus(data.status);
      } else {
        svState.stepIndex = Math.min(svState.phrases.length - 1, svState.stepIndex + 1);
        if ($("sv-enroll-status")) {
          $("sv-enroll-status").textContent = `Saved phrase ${data.completed_count}/${data.total_required} (${data.latency_ms}ms). Read the next phrase.`;
        }
      }
    } catch (err) {
      if ($("sv-enroll-status")) {
        $("sv-enroll-status").textContent = `Enrollment error: ${err.message}`;
      }
    } finally {
      if ($("sv-record-phrase-btn")) {
        $("sv-record-phrase-btn").textContent = "Record Phrase";
        $("sv-record-phrase-btn").disabled = false;
      }
      updateEnrollPromptUI();
    }
  }

  if ($("sv-record-phrase-btn")) {
    $("sv-record-phrase-btn").addEventListener("click", async () => {
      if (svState.recording && svState.mediaRecorder) {
        svState.mediaRecorder.stop();
        return;
      }
      try {
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        svState.mediaStream = stream;
        svState.chunks = [];
        const mr = new MediaRecorder(stream);
        svState.mediaRecorder = mr;
        svState.recording = true;
        mr.addEventListener("dataavailable", (e) => {
          if (e.data && e.data.size > 0) svState.chunks.push(e.data);
        });
        mr.addEventListener("stop", finishEnrollRecording);
        mr.start();
        $("sv-record-phrase-btn").textContent = "Stop Recording";
        $("sv-record-phrase-btn").classList.add("recording-live");
        if ($("sv-enroll-status")) {
          $("sv-enroll-status").textContent = "Speak clearly now, then click Stop Recording...";
        }
      } catch (err) {
        if ($("sv-enroll-status")) {
          $("sv-enroll-status").textContent = `Microphone error: ${err.message}`;
        }
      }
    });
  }

  if ($("sv-reenroll-btn")) {
    $("sv-reenroll-btn").addEventListener("click", async () => {
      svState.stepIndex = 0;
      await fetch("/api/speaker/enroll-reset", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: svState.sessionId }),
      }).catch(() => {});
      updateEnrollPromptUI();
      if ($("sv-enroll-status")) {
        $("sv-enroll-status").textContent = "Ready to re-enroll from Phrase 1 / 5.";
      }
    });
  }

  if ($("sv-delete-btn")) {
    $("sv-delete-btn").addEventListener("click", async () => {
      try {
        const resp = await fetch("/api/speaker", { method: "DELETE" });
        const data = await resp.json();
        svState.stepIndex = 0;
        if (data.status) renderSpeakerStatus(data.status);
      } catch (err) {
        if ($("sv-enroll-status")) {
          $("sv-enroll-status").textContent = `Delete failed: ${err.message}`;
        }
      }
    });
  }

  $("speed-slider").addEventListener("input", (e) => {
    const v = parseInt(e.target.value, 10);
    $("speed-val").textContent = `${v >= 0 ? "+" : ""}${v}%`;
  });

  $("pitch-slider").addEventListener("input", (e) => {
    const v = parseInt(e.target.value, 10);
    $("pitch-val").textContent = `${v >= 0 ? "+" : ""}${v}Hz`;
  });

  if ($("humour-slider")) {
    $("humour-slider").addEventListener("input", (e) => {
      if ($("humour-val")) $("humour-val").textContent = String(parseInt(e.target.value, 10));
    });
  }

  if ($("formality-slider")) {
    $("formality-slider").addEventListener("input", (e) => {
      if ($("formality-val")) $("formality-val").textContent = String(parseInt(e.target.value, 10));
    });
  }

  $("toggle-settings-btn").addEventListener("click", async () => {
    $("transcript-panel").classList.toggle("hidden");
    $("settings-panel").classList.toggle("hidden");
    if (!$("settings-panel").classList.contains("hidden")) {
      try {
        const uResp = await fetch("/api/usage");
        if (uResp.ok) {
          state.lastUsage = await uResp.json();
          if (state.config) renderProvidersSettings(state.config, state.lastUsage);
        }
      } catch (_err) {
        // ignore
      }
    }
  });

  $("close-settings-btn").addEventListener("click", () => {
    $("settings-panel").classList.add("hidden");
    $("transcript-panel").classList.remove("hidden");
  });

  $("preview-voice-btn").addEventListener("click", async () => {
    ensureAudioCtx();
    stopAllTtsAudio();
    const voice = $("voice-select").value;
    const speed = parseInt($("speed-slider").value, 10);
    const pitch = parseInt($("pitch-slider").value, 10);
    state.ttsServerDone = true;
    setOrbState("speaking", `Previewing ${voice}...`);
    try {
      const resp = await fetch("/api/tts/preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          voice,
          speed,
          pitch,
          text: "All systems online. This is a voice preview for JET.",
        }),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const buf = await resp.arrayBuffer();
      enqueueTtsMp3Buffer(buf);
    } catch (err) {
      setOrbState("error", `Preview failed: ${err.message}`);
      setTimeout(() => setOrbState("idle", ""), 1800);
    }
  });

  $("save-settings-btn").addEventListener("click", async () => {
    const wakeRows = Array.from($("wake-list").querySelectorAll(".wake-item"));
    const wakePhrases = wakeRows.map((row) => ({
      phrase: row.querySelector(".wake-name").textContent,
      enabled: row.querySelector(".wake-toggle").checked,
      sensitivity: parseFloat(row.querySelector(".wake-range").value),
    }));

    const payload = {
      voice: {
        name: $("voice-select").value,
        speed: parseInt($("speed-slider").value, 10),
        pitch: parseInt($("pitch-slider").value, 10),
      },
      personality: parseInt($("formality-slider")?.value || "70", 10) >= 50 ? "formal" : "casual",
      personality_settings: {
        mode: $("personality-select").value,
        humour: parseInt($("humour-slider")?.value || "55", 10),
        formality: parseInt($("formality-slider")?.value || "70", 10),
        proactive_suggestions: $("proactive-suggestions-toggle") ? $("proactive-suggestions-toggle").checked : true,
      },
      providers: collectProvidersPayloadFromUI(),
      orb_density: $("orb-density-select") ? $("orb-density-select").value : "medium",
      stt_mode: $("stt-mode-select") ? $("stt-mode-select").value : "auto",
      greeting: {
        enabled: $("greeting-enabled").checked,
        briefing_enabled: $("briefing-enabled").checked,
        address_style: $("address-style").value.trim() || "sir",
        quiet_hours_start: $("quiet-start").value || "23:00",
        quiet_hours_end: $("quiet-end").value || "07:00",
      },
      hands_free: {
        muted: $("hf-muted-toggle") ? $("hf-muted-toggle").checked : false,
        chime_enabled: $("hf-chime-toggle") ? $("hf-chime-toggle").checked : true,
        pause_in_quiet_hours: $("hf-quiet-toggle") ? $("hf-quiet-toggle").checked : true,
        natural_interruption: $("hf-natural-toggle") ? $("hf-natural-toggle").checked : true,
        natural_interruption_sensitivity: parseFloat($("hf-natural-sens") ? $("hf-natural-sens").value : "0.55"),
      },
      speaker_verification: $("sv-mode-select")
        ? {
            mode: $("sv-mode-select").value,
            threshold: parseFloat($("sv-threshold-slider") ? $("sv-threshold-slider").value : "0.62"),
          }
        : undefined,
      weather: $("weather-city")
        ? { city: $("weather-city").value.trim() || "Nagpur, Maharashtra" }
        : undefined,
      news: $("news-feeds-list")
        ? {
            feeds: Array.from($("news-feeds-list").querySelectorAll(".news-item")).map((row) => ({
              id: row.dataset.id,
              enabled: row.querySelector(".news-feed-toggle").checked,
            })),
          }
        : undefined,
      wake_phrases: wakePhrases,
    };

    try {
      const resp = await fetch("/api/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const updated = await resp.json();
      populateSettings(updated);
      $("save-status").textContent = "Saved";
      setTimeout(() => {
        $("save-status").textContent = "";
      }, 2200);
    } catch (err) {
      $("save-status").textContent = `Error: ${err.message}`;
    }
  });

  // --- Health Pill ---
  async function refreshHealth() {
    try {
      const resp = await fetch("/health");
      if (!resp.ok) return;
      const data = await resp.json();
      const groqInfo = data.providers?.groq || {};
      let groqLabel = "No Key";
      if (groqInfo.groq_validated) {
        groqLabel = "Ready";
      } else if (groqInfo.groq_key_present) {
        groqLabel = groqInfo.status === "invalid_api_key" ? "Invalid Key" : "Unvalidated";
      }
      const oOk = data.providers?.ollama?.available;
      $("provider-pill").textContent = `Groq: ${groqLabel} | Ollama: ${oOk ? "Online" : "Offline"}`;
      renderStats(data.stats);
      renderUsage(data.usage);
      renderHandsFreeStatus(data.hands_free);
      renderSpeakerStatus(data.speaker);
    } catch (_) {}
  }
  refreshHealth();

  // --- WebSocket Connection ---
  function connectWebSocket() {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}/ws`);
    state.ws = ws;

    ws.addEventListener("open", () => {
      $("conn-dot").classList.add("connected");
      refreshHealth();
    });

    ws.addEventListener("close", () => {
      $("conn-dot").classList.remove("connected");
      $("provider-pill").textContent = "Backend offline (run run_jet.bat)";
      if (state.orbState === "idle") {
        $("step-caption").textContent = "Backend disconnected — waiting to reconnect...";
      }
      setTimeout(connectWebSocket, 2000);
    });

    ws.addEventListener("message", (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch (_) {
        return;
      }

      switch (msg.type) {
        case "init":
          renderHandsFreeStatus(msg.hands_free);
          setOrbState(msg.state || "idle", msg.step || "");
          renderTranscriptHistory(msg.history || []);
          renderStats(msg.stats);
          renderUsage(msg.usage);
          populateSettings(msg.config);
          renderHandsFreeStatus(msg.hands_free);
          renderSpeakerStatus(msg.speaker);
          break;
        case "speaker_updated":
          renderSpeakerStatus(msg.speaker);
          break;
        case "state":
          if (msg.state === "idle" && (state.ttsPlaying || state.ttsQueue.length > 0)) {
            break;
          }
          setOrbState(msg.state, msg.step, msg.progress);
          break;
        case "handsfree_status":
          renderHandsFreeStatus(msg.hands_free || msg);
          if (state.orbState === "idle") {
            setOrbState("idle", "");
          }
          break;
        case "wake_detected":
          if (msg.play_chime) {
            playWakeChime();
          }
          setOrbState("listening", `Wake: ${msg.phrase || "Listening"}...`);
          break;
        case "transcript":
          appendTranscriptMessage(msg.message);
          break;
        case "step":
          upsertTaskStep(msg);
          break;
        case "stats":
          renderStats(msg.stats);
          break;
        case "usage_updated":
          renderUsage(msg.usage);
          break;
        case "config_updated":
          populateSettings(msg.config);
          break;
        case "confirm_request":
          showConfirmPrompt(msg);
          break;
        case "tts_start":
          state.ttsServerDone = false;
          setOrbState("speaking", "Speaking...");
          break;
        case "tts_chunk":
          if (msg.audio_b64) {
            enqueueTtsMp3Buffer(base64ToArrayBuffer(msg.audio_b64));
          }
          break;
        case "tts_end":
          state.ttsServerDone = true;
          if (!state.ttsPlaying && state.ttsQueue.length === 0) {
            reportTtsPlayback(false);
            if (state.orbState === "speaking") {
              setOrbState("idle", "");
            }
          }
          break;
        case "stop_audio":
          stopAllTtsAudio();
          $("confirm-banner").classList.add("hidden");
          break;
        case "reminder_due":
          break;
      }
    });
  }
  connectWebSocket();

  // --- Chat Input & Stop Button ---
  $("chat-form").addEventListener("submit", (e) => {
    e.preventDefault();
    ensureAudioCtx();
    const input = $("chat-input");
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    clearStepsForNewTask();
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: "text_input", text }));
    } else {
      fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
    }
  });

  function triggerStop() {
    stopAllTtsAudio();
    if (state.isRecording) {
      stopPushToTalk(true);
    }
    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ type: "stop" }));
    }
    fetch("/api/stop", { method: "POST" }).catch(() => {});
  }
  $("stop-btn").addEventListener("click", triggerStop);

  if ($("mute-mic-btn")) {
    $("mute-mic-btn").addEventListener("click", () => {
      ensureAudioCtx();
      setHandsFreeMuted(!state.micMuted);
    });
  }
  if ($("hf-muted-toggle")) {
    $("hf-muted-toggle").addEventListener("change", (e) => {
      setHandsFreeMuted(e.target.checked);
    });
  }

  // --- Push-to-Talk (Mic + MediaRecorder + WebAudio Waveform) ---
  async function startPushToTalk() {
    if (state.isRecording) return;
    const ac = ensureAudioCtx();
    stopAllTtsAudio();

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      state.micStream = stream;
      state.micChunks = [];

      if (ac) {
        const src = ac.createMediaStreamSource(stream);
        const analyser = ac.createAnalyser();
        analyser.fftSize = 128;
        src.connect(analyser);
        state.micAnalyser = analyser;
      }

      const recorder = new MediaRecorder(stream);
      state.mediaRecorder = recorder;
      recorder.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) {
          state.micChunks.push(ev.data);
        }
      };
      recorder.start(250);
      state.isRecording = true;
      state.recordingStartedAt = Date.now();

      $("ptt-btn").classList.add("recording");
      $("ptt-label").textContent = "Listening... Click to Send";
      setOrbState("listening", "Listening to microphone...");
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({ type: "client_state", state: "listening" }));
      }
    } catch (err) {
      setOrbState("error", `Mic denied: ${err.message}`);
      setTimeout(() => setOrbState("idle", ""), 2000);
    }
  }

  async function stopPushToTalk(discard = false) {
    if (!state.isRecording) return;
    state.isRecording = false;
    $("ptt-btn").classList.remove("recording");
    $("ptt-label").textContent = "PTT Fallback";

    const recorder = state.mediaRecorder;
    const stream = state.micStream;
    state.micAnalyser = null;
    state.micLevel = 0;

    if (!recorder) return;

    await new Promise((resolve) => {
      recorder.onstop = resolve;
      try {
        recorder.stop();
      } catch (_) {
        resolve();
      }
    });

    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
      state.micStream = null;
    }

    if (discard || state.micChunks.length === 0) {
      setOrbState("idle", "");
      return;
    }

    clearStepsForNewTask();
    setOrbState("thinking", "Transcribing voice...");
    const durationSec = state.recordingStartedAt
      ? Math.max(0.1, (Date.now() - state.recordingStartedAt) / 1000)
      : 0;
    const blob = new Blob(state.micChunks, { type: recorder.mimeType || "audio/webm" });
    const form = new FormData();
    form.append("audio", blob, "ptt.webm");
    if (durationSec > 0) {
      form.append("duration_sec", durationSec.toFixed(2));
    }

    try {
      const resp = await fetch("/api/voice", { method: "POST", body: form });
      const ctype = resp.headers.get("content-type") || "";
      const data = ctype.includes("application/json") ? await resp.json() : { ok: false, stt: { error: `HTTP ${resp.status}` } };
      if (!resp.ok || !data.ok) {
        setOrbState("error", data.stt?.error || `Voice error (HTTP ${resp.status})`);
        setTimeout(() => setOrbState("idle", ""), 2000);
      }
    } catch (err) {
      setOrbState("error", `Voice upload error: ${err.message}`);
      setTimeout(() => setOrbState("idle", ""), 2000);
    }
  }

  $("ptt-btn").addEventListener("click", () => {
    if (state.isRecording) {
      stopPushToTalk(false);
    } else {
      startPushToTalk();
    }
  });

  // --- Canvas 2D Quantum-Core Amber/Gold Particle Sphere ---
  const LOGICAL_SIZE = 420;
  const DPR = Math.min(window.devicePixelRatio || 1, 1.25);
  canvas.width = Math.round(LOGICAL_SIZE * DPR);
  canvas.height = Math.round(LOGICAL_SIZE * DPR);

  const DENSITY_COUNTS = { low: 900, medium: 1700, high: 2600 };

  function buildParticles(density) {
    const count = DENSITY_COUNTS[density] || DENSITY_COUNTS.medium;
    const outerCount = Math.round(count * 0.72);
    const innerCount = count - outerCount;
    const pts = [];
    const goldenAngle = Math.PI * (3 - Math.sqrt(5));

    for (let i = 0; i < outerCount; i += 1) {
      const y = 1 - (i / Math.max(1, outerCount - 1)) * 2;
      const rAtY = Math.sqrt(Math.max(0, 1 - y * y));
      const theta = goldenAngle * i;
      pts.push({
        x: Math.cos(theta) * rAtY,
        y,
        z: Math.sin(theta) * rAtY,
        shell: 0.94 + (i % 5) * 0.025,
        seed: (i * 0.6180339887) % (Math.PI * 2),
        size: i % 11 === 0 ? 1.85 : i % 3 === 0 ? 1.35 : 0.95,
        bright: i % 13 === 0,
      });
    }

    for (let j = 0; j < innerCount; j += 1) {
      const y = 1 - (j / Math.max(1, innerCount - 1)) * 2;
      const rAtY = Math.sqrt(Math.max(0, 1 - y * y));
      const theta = goldenAngle * j + 1.1;
      pts.push({
        x: Math.cos(theta) * rAtY,
        y,
        z: Math.sin(theta) * rAtY,
        shell: 0.34 + ((j * 7) % 11) * 0.04,
        seed: ((j + outerCount) * 0.6180339887) % (Math.PI * 2),
        size: j % 7 === 0 ? 1.7 : 1.05,
        bright: j % 8 === 0,
      });
    }

    const filaments = [];
    const stride = Math.max(1, Math.floor(outerCount / 220));
    const anchors = [];
    for (let i = 0; i < outerCount; i += stride) {
      anchors.push(i);
    }
    for (let a = 0; a < anchors.length; a += 1) {
      const idxA = anchors[a];
      const pa = pts[idxA];
      let best1 = -1;
      let best2 = -1;
      let d1 = 999;
      let d2 = 999;
      for (let b = 0; b < anchors.length; b += 1) {
        if (a === b) continue;
        const idxB = anchors[b];
        const pb = pts[idxB];
        const dx = pa.x - pb.x;
        const dy = pa.y - pb.y;
        const dz = pa.z - pb.z;
        const distSq = dx * dx + dy * dy + dz * dz;
        if (distSq < d1) {
          d2 = d1;
          best2 = best1;
          d1 = distSq;
          best1 = idxB;
        } else if (distSq < d2) {
          d2 = distSq;
          best2 = idxB;
        }
      }
      if (best1 !== -1 && idxA < best1 && d1 < 0.18) filaments.push([idxA, best1]);
      if (best2 !== -1 && idxA < best2 && d2 < 0.18) filaments.push([idxA, best2]);
    }

    const sparks = [];
    const sparkCount = 76;
    for (let s = 0; s < sparkCount; s += 1) {
      sparks.push({
        orbitR: 1.12 + ((s * 17) % 10) * 0.042,
        tiltX: ((s * 0.37) % 1.4) - 0.7,
        tiltZ: ((s * 0.53) % 1.6) - 0.8,
        speed: (s % 2 === 0 ? 1 : -1) * (0.45 + (s % 5) * 0.14),
        phase0: (s / sparkCount) * Math.PI * 2,
        size: s % 4 === 0 ? 1.65 : 1.05,
        seed: s * 0.73,
      });
    }

    state.particles = pts;
    state.filaments = filaments;
    state.sparks = sparks;
    state.projX = new Float32Array(count);
    state.projY = new Float32Array(count);
    state.projZ = new Float32Array(count);
    state.projR = new Float32Array(count);
  }

  function setOrbDensity(density) {
    const valid = DENSITY_COUNTS[density] ? density : "medium";
    if (state.orbDensity !== valid || state.particles.length === 0) {
      state.orbDensity = valid;
      buildParticles(valid);
      const label = valid.charAt(0).toUpperCase() + valid.slice(1);
      if ($("orb-fps")) {
        $("orb-fps").textContent = `${state.fps || "--"} fps · ${label}`;
      }
    }
  }

  setOrbDensity("medium");

  // Tauri mini-orb hook (Brick 4): bridge sets "low" in mini mode and
  // restores the density this returns on expand.
  window.__JET_SET_ORB_DENSITY__ = function (density) {
    const previous = state.orbDensity || "medium";
    if (density) setOrbDensity(density);
    return previous;
  };

  function sampleAudioLevels() {
    if (state.micAnalyser && state.orbState === "listening") {
      state.micAnalyser.getByteTimeDomainData(state.micWave);
      let sum = 0;
      for (let i = 0; i < state.micWave.length; i += 1) {
        const v = (state.micWave[i] - 128) / 128;
        sum += v * v;
      }
      state.micLevel = Math.min(1, Math.sqrt(sum / state.micWave.length) * 3.5);
    } else {
      state.micLevel *= 0.85;
    }

    if (state.ttsAnalyser && (state.ttsPlaying || state.orbState === "speaking")) {
      state.ttsAnalyser.getByteFrequencyData(state.ttsFreq);
      let sum = 0;
      for (let i = 0; i < 24; i += 1) {
        sum += state.ttsFreq[i];
      }
      state.ttsLevel = Math.min(1, sum / (24 * 165));
    } else {
      state.ttsLevel *= 0.85;
    }
  }

  function drawOrb(ts) {
    if (document.hidden) {
      state.animId = null;
      return;
    }

    const dt = state.lastFrameTs ? Math.min(0.05, (ts - state.lastFrameTs) / 1000) : 0.016;
    state.lastFrameTs = ts;

    // Live FPS measurement
    state.fpsFrames += 1;
    if (!state.fpsLastSampleTs) {
      state.fpsLastSampleTs = ts;
    } else if (ts - state.fpsLastSampleTs >= 500) {
      const measured = Math.round((state.fpsFrames * 1000) / (ts - state.fpsLastSampleTs));
      state.fps = measured;
      window.__JET_ORB_FPS__ = measured;
      state.fpsFrames = 0;
      state.fpsLastSampleTs = ts;
      const dLabel = state.orbDensity.charAt(0).toUpperCase() + state.orbDensity.slice(1);
      if ($("orb-fps")) {
        $("orb-fps").textContent = `${measured} fps · ${dLabel}`;
      }
      if (ts - state.lastTelemetrySentAt >= 3000) {
        state.lastTelemetrySentAt = ts;
        fetch("/api/telemetry", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ fps: measured }),
        }).catch(() => {});
      }
    }

    sampleAudioLevels();

    const mode = state.orbState;
    const isMuted = state.micMuted;
    const isErr = mode === "error";
    const isListen = mode === "listening" && !isMuted;
    const isThink = mode === "thinking";
    const isSpeak = mode === "speaking";
    const isExec = mode === "executing";

    const speedMult =
      isMuted ? 0.14 :
      isThink ? 2.55 :
      isExec ? 1.8 :
      isListen ? 1.3 :
      isSpeak ? 1.55 :
      isErr ? 1.5 : 0.58;
    state.phase += dt * speedMult;

    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
    ctx.globalCompositeOperation = "source-over";
    // Desktop aura app: paint EXACT pure black. desktop_app.py color-keys
    // #000 to transparent (Win32 layered window), so only the aura shows.
    const jetAppMode = document.documentElement.classList.contains("jet-app");
    if (jetAppMode) {
      ctx.fillStyle = "#000";
      ctx.fillRect(0, 0, LOGICAL_SIZE, LOGICAL_SIZE);
    } else {
      ctx.clearRect(0, 0, LOGICAL_SIZE, LOGICAL_SIZE);
    }

    const cx = LOGICAL_SIZE / 2;
    const cy = LOGICAL_SIZE / 2;
    const breathe = 0.5 + 0.5 * Math.sin(state.phase * 1.65);
    const energy =
      isMuted ? 0.04 :
      isListen ? state.micLevel :
      isSpeak ? state.ttsLevel :
      breathe * 0.22;

    const sphereR = 116 + (isListen ? 8 + state.micLevel * 20 : 0) + (isSpeak ? state.ttsLevel * 18 : 0);

    // 1. Subtle Top & Bottom Thin HUD Bars — dashboard only. In aura app
    // mode they read as box edges floating on the desktop, so skip them.
    if (!jetAppMode) {
    const hudStroke = isErr
      ? "rgba(239, 68, 68, 0.38)"
      : isMuted
        ? "rgba(248, 113, 113, 0.28)"
        : "rgba(245, 158, 11, 0.34)";
    const hudAccent = isErr
      ? "rgba(248, 113, 113, 0.72)"
      : isMuted
        ? "rgba(248, 113, 113, 0.62)"
        : "rgba(251, 191, 36, 0.72)";
    ctx.strokeStyle = hudStroke;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(46, 18);
    ctx.lineTo(156, 18);
    ctx.moveTo(164, 18);
    ctx.lineTo(256, 18);
    ctx.moveTo(264, 18);
    ctx.lineTo(374, 18);
    ctx.moveTo(46, LOGICAL_SIZE - 18);
    ctx.lineTo(156, LOGICAL_SIZE - 18);
    ctx.moveTo(264, LOGICAL_SIZE - 18);
    ctx.lineTo(374, LOGICAL_SIZE - 18);
    ctx.stroke();

    ctx.fillStyle = hudAccent;
    ctx.fillRect(46, 16, 16, 4);
    ctx.fillRect(LOGICAL_SIZE - 62, 16, 16, 4);
    ctx.fillRect(46, LOGICAL_SIZE - 20, 16, 4);
    ctx.fillRect(LOGICAL_SIZE - 62, LOGICAL_SIZE - 20, 16, 4);
    }

    // 2. Faint Dashed HUD Orbital Rings
    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate(state.phase * 0.18);
    ctx.strokeStyle = isErr ? "rgba(239, 68, 68, 0.24)" : "rgba(245, 158, 11, 0.22)";
    ctx.lineWidth = 1;
    ctx.setLineDash([5, 9]);
    ctx.beginPath();
    ctx.arc(0, 0, sphereR + 36, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();

    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate(-state.phase * 0.14);
    ctx.strokeStyle = isErr ? "rgba(239, 68, 68, 0.16)" : "rgba(251, 191, 36, 0.16)";
    ctx.lineWidth = 1;
    ctx.setLineDash([2, 12]);
    ctx.beginPath();
    ctx.arc(0, 0, sphereR + 54, 0, Math.PI * 2);
    ctx.stroke();
    ctx.restore();
    ctx.setLineDash([]);

    // 3. Additive Blending for Core, Filaments, Particles & Sparks
    ctx.globalCompositeOperation = "lighter";

    const auraGrad = ctx.createRadialGradient(cx, cy, 4, cx, cy, sphereR + 62);
    if (isErr) {
      auraGrad.addColorStop(0, `rgba(254, 202, 202, ${0.42 + energy * 0.35})`);
      auraGrad.addColorStop(0.28, `rgba(239, 68, 68, ${0.26 + energy * 0.22})`);
      auraGrad.addColorStop(0.68, "rgba(185, 28, 28, 0.08)");
      auraGrad.addColorStop(1, "rgba(0, 0, 0, 0)");
    } else if (isMuted) {
      auraGrad.addColorStop(0, "rgba(148, 163, 184, 0.18)");
      auraGrad.addColorStop(0.28, "rgba(180, 83, 9, 0.10)");
      auraGrad.addColorStop(0.65, "rgba(127, 29, 29, 0.05)");
      auraGrad.addColorStop(1, "rgba(0, 0, 0, 0)");
    } else {
      auraGrad.addColorStop(0, `rgba(255, 251, 235, ${0.44 + energy * 0.38})`);
      auraGrad.addColorStop(0.26, `rgba(251, 191, 36, ${0.26 + energy * 0.22})`);
      auraGrad.addColorStop(0.65, "rgba(234, 88, 12, 0.08)");
      auraGrad.addColorStop(1, "rgba(0, 0, 0, 0)");
    }
    ctx.fillStyle = auraGrad;
    ctx.beginPath();
    ctx.arc(cx, cy, sphereR + 62, 0, Math.PI * 2);
    ctx.fill();

    // 4. Project 3D Fibonacci + Inner Shell Particles
    const yaw = state.phase * 0.52;
    const pitch = Math.sin(state.phase * 0.31) * 0.26 + 0.16;
    const cosY = Math.cos(yaw);
    const sinY = Math.sin(yaw);
    const cosP = Math.cos(pitch);
    const sinP = Math.sin(pitch);
    const fov = 360;

    const particles = state.particles;
    const n = particles.length;
    const projX = state.projX;
    const projY = state.projY;
    const projZ = state.projZ;
    const projR = state.projR;

    const bucketPath = [[], [], [], [], []];
    const bucketColors = isErr
      ? [
          "rgba(153, 27, 27, 0.28)",
          "rgba(220, 38, 38, 0.48)",
          "rgba(239, 68, 68, 0.68)",
          "rgba(248, 113, 113, 0.85)",
          "rgba(254, 226, 226, 0.95)",
        ]
      : isMuted
        ? [
            "rgba(100, 116, 139, 0.14)",
            "rgba(120, 113, 108, 0.22)",
            "rgba(146, 64, 14, 0.28)",
            "rgba(180, 83, 9, 0.34)",
            "rgba(226, 232, 240, 0.42)",
          ]
        : [
            "rgba(180, 83, 9, 0.26)",
            "rgba(234, 88, 12, 0.44)",
            "rgba(245, 158, 11, 0.66)",
            "rgba(251, 191, 36, 0.84)",
            "rgba(255, 248, 220, 0.95)",
          ];

    const turbAmp = isThink ? 0.11 : isListen ? 0.04 + state.micLevel * 0.11 : 0.028 + energy * 0.06;
    for (let i = 0; i < n; i += 1) {
      const p = particles[i];
      let wobble = Math.sin(state.phase * 2.2 + p.seed) * turbAmp;
      if (isThink) {
        wobble += Math.cos(p.y * 5.0 + state.phase * 3.6) * 0.065;
      }
      const rad = sphereR * p.shell * (1 + wobble);
      const px = p.x * rad;
      const py = p.y * rad;
      const pz = p.z * rad;

      const rx = px * cosY - pz * sinY;
      const rz1 = px * sinY + pz * cosY;
      const ry = py * cosP - rz1 * sinP;
      const rz = py * sinP + rz1 * cosP;

      const persp = fov / (fov + rz + 125);
      const sx = cx + rx * persp;
      const sy = cy + ry * persp;
      const depthNorm = Math.max(0, Math.min(1, (sphereR - rz) / (sphereR * 2)));
      const dotR = p.size * (0.55 + depthNorm * 0.88) * (1 + energy * 0.22);

      projX[i] = sx;
      projY[i] = sy;
      projZ[i] = rz;
      projR[i] = dotR;

      let bIdx = 0;
      if (p.bright && depthNorm > 0.45) bIdx = 4;
      else if (depthNorm > 0.72) bIdx = 3;
      else if (depthNorm > 0.48) bIdx = 2;
      else if (depthNorm > 0.25) bIdx = 1;
      bucketPath[bIdx].push(i);
    }

    // 5. Thin Filament Lines Between Nearby Projected Particles
    const filaments = state.filaments;
    ctx.lineWidth = 0.65;
    ctx.strokeStyle = isErr ? "rgba(239, 68, 68, 0.14)" : "rgba(245, 158, 11, 0.14)";
    ctx.beginPath();
    for (let f = 0; f < filaments.length; f += 1) {
      const iA = filaments[f][0];
      const iB = filaments[f][1];
      if (projZ[iA] < 28 && projZ[iB] < 28) {
        ctx.moveTo(projX[iA], projY[iA]);
        ctx.lineTo(projX[iB], projY[iB]);
      }
    }
    ctx.stroke();

    ctx.strokeStyle = isErr ? "rgba(252, 165, 165, 0.26)" : "rgba(251, 191, 36, 0.26)";
    ctx.beginPath();
    for (let f = 0; f < filaments.length; f += 1) {
      const iA = filaments[f][0];
      const iB = filaments[f][1];
      if (projZ[iA] < -35 && projZ[iB] < -35) {
        ctx.moveTo(projX[iA], projY[iA]);
        ctx.lineTo(projX[iB], projY[iB]);
      }
    }
    ctx.stroke();

    // 6. Batched Particle Rendering (5 fill calls total)
    for (let b = 0; b < 5; b += 1) {
      const list = bucketPath[b];
      if (list.length === 0) continue;
      ctx.fillStyle = bucketColors[b];
      ctx.beginPath();
      for (let k = 0; k < list.length; k += 1) {
        const idx = list[k];
        const sx = projX[idx];
        const sy = projY[idx];
        const r = projR[idx];
        ctx.moveTo(sx + r, sy);
        ctx.arc(sx, sy, r, 0, Math.PI * 2);
      }
      ctx.fill();
    }

    // 7. Orbiting Sparks / Debris
    const sparks = state.sparks;
    ctx.fillStyle = isErr ? "rgba(252, 165, 165, 0.72)" : "rgba(253, 224, 71, 0.75)";
    ctx.beginPath();
    for (let s = 0; s < sparks.length; s += 1) {
      const sp = sparks[s];
      const ang = sp.phase0 + state.phase * sp.speed;
      const sr = sphereR * sp.orbitR;
      const sx0 = Math.cos(ang) * sr;
      const sy0 = Math.sin(ang) * sr * Math.sin(sp.tiltX);
      const sz0 = Math.sin(ang) * sr * Math.cos(sp.tiltX);
      const rx = sx0 * Math.cos(sp.tiltZ) - sy0 * Math.sin(sp.tiltZ);
      const ry = sx0 * Math.sin(sp.tiltZ) + sy0 * Math.cos(sp.tiltZ);
      const persp = fov / (fov + sz0 + 125);
      const sx = cx + rx * persp;
      const sy = cy + ry * persp;
      const flick = 0.65 + 0.35 * Math.sin(state.phase * 4.5 + sp.seed);
      const r = sp.size * flick;
      ctx.moveTo(sx + r, sy);
      ctx.arc(sx, sy, r, 0, Math.PI * 2);
    }
    ctx.fill();

    // 8. State-Specific Energy Overlays (conversation ring, mic wave, exec arc)
    if (state.conversationActive && !isMuted) {
      const convoPulse = 0.48 + 0.32 * Math.sin(state.phase * 2.6);
      ctx.strokeStyle = `rgba(253, 224, 71, ${convoPulse.toFixed(2)})`;
      ctx.lineWidth = 2.0;
      ctx.beginPath();
      ctx.arc(cx, cy, sphereR + 22, 0, Math.PI * 2);
      ctx.stroke();
    }

    if (isListen) {
      ctx.strokeStyle = "rgba(251, 191, 36, 0.72)";
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      const pts = state.micWave.length;
      for (let i = 0; i <= pts; i += 1) {
        const idx = i % pts;
        const amp = ((state.micWave[idx] - 128) / 128) * 20;
        const r = sphereR + 28 + amp;
        const a = (i / pts) * Math.PI * 2;
        const x = cx + Math.cos(a) * r;
        const y = cy + Math.sin(a) * r;
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.closePath();
      ctx.stroke();
    } else if (isExec) {
      ctx.fillStyle = "rgba(253, 224, 71, 0.85)";
      ctx.beginPath();
      const streamCount = 36;
      for (let st = 0; st < streamCount; st += 1) {
        const t = ((state.phase * 0.95 + st / streamCount) % 1);
        const a = (st / streamCount) * Math.PI * 2 + state.phase * 0.35;
        const r = 24 + t * (sphereR + 46);
        const sx = cx + Math.cos(a) * r;
        const sy = cy + Math.sin(a) * r;
        const dot = (1 - t) * 2.2 + 0.6;
        ctx.moveTo(sx + dot, sy);
        ctx.arc(sx, sy, dot, 0, Math.PI * 2);
      }
      ctx.fill();

      ctx.strokeStyle = "rgba(251, 191, 36, 0.88)";
      ctx.lineWidth = 3.5;
      const prog = Math.max(0.12, state.progress || 0.25);
      ctx.beginPath();
      ctx.arc(cx, cy, sphereR + 44, -Math.PI / 2, -Math.PI / 2 + prog * Math.PI * 2);
      ctx.stroke();
    }

    // 9. Bright Quantum Nucleus (additive)
    const coreR = isMuted ? 16 : (26 + energy * 14 + breathe * 3.5);
    const coreGrad = ctx.createRadialGradient(cx, cy, 1, cx, cy, coreR);
    coreGrad.addColorStop(0, isMuted ? "rgba(226, 232, 240, 0.55)" : "#ffffff");
    coreGrad.addColorStop(0.32, isErr ? "rgba(254, 202, 202, 0.96)" : isMuted ? "rgba(148, 163, 184, 0.35)" : "rgba(254, 240, 138, 0.98)");
    coreGrad.addColorStop(0.7, isErr ? "rgba(239, 68, 68, 0.45)" : isMuted ? "rgba(185, 28, 28, 0.18)" : "rgba(245, 158, 11, 0.42)");
    coreGrad.addColorStop(1, "rgba(0, 0, 0, 0)");
    ctx.fillStyle = coreGrad;
    ctx.beginPath();
    ctx.arc(cx, cy, coreR, 0, Math.PI * 2);
    ctx.fill();

    // Reset composite mode for HUD caption text & obvious Mute overlay
    ctx.globalCompositeOperation = "source-over";
    if (isMuted) {
      const slashR = sphereR + 14;
      const offset = slashR * 0.7071;
      ctx.save();
      ctx.strokeStyle = "rgba(239, 68, 68, 0.78)";
      ctx.lineWidth = 3.2;
      ctx.beginPath();
      ctx.arc(cx, cy, slashR, 0, Math.PI * 2);
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(cx - offset, cy + offset);
      ctx.lineTo(cx + offset, cy - offset);
      ctx.stroke();
      ctx.fillStyle = "rgba(10, 8, 5, 0.78)";
      ctx.fillRect(cx - 56, cy - 13, 112, 26);
      ctx.strokeStyle = "rgba(239, 68, 68, 0.75)";
      ctx.lineWidth = 1;
      ctx.strokeRect(cx - 56, cy - 13, 112, 26);
      ctx.fillStyle = "#fca5a5";
      ctx.font = "700 12px Consolas, monospace";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText("MIC MUTED", cx, cy + 1);
      ctx.restore();
    }
    if (isExec && state.stepText) {
      ctx.fillStyle = "#fde68a";
      ctx.font = "600 12px Segoe UI, sans-serif";
      ctx.textAlign = "center";
      const label = state.stepText.length > 34 ? `${state.stepText.slice(0, 31)}...` : state.stepText;
      ctx.fillText(label, cx, LOGICAL_SIZE - 26);
    }

    state.animId = requestAnimationFrame(drawOrb);
  }

  function startAnimation() {
    if (!state.animId && !document.hidden) {
      state.lastFrameTs = 0;
      state.animId = requestAnimationFrame(drawOrb);
    }
  }

  function stopAnimation() {
    if (state.animId) {
      cancelAnimationFrame(state.animId);
      state.animId = null;
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      stopAnimation();
    } else {
      startAnimation();
    }
  });

  startAnimation();
})();
