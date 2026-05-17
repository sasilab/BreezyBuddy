/* ===================================================================
   settings.js — Settings panel UI + auto-save engine.

   Every form field saves itself on change (text inputs are debounced
   by 500ms; selects, radios, toggles, sliders save immediately on
   `change`). There is no "Save" button — instead a sticky pill at the
   bottom shows "✓ All changes saved" / "Saving…" / "✗ <error>", and
   each changed field flashes a small "✓ Saved" toast for 1.5s.

   Exposes window.BreezeSettings = { init, open, getCached, refresh }.
   =================================================================== */

(function () {
  const PERSONALITIES = [
    { id: "friendly_friend",     name: "Friendly Friend",     preview: "Hey! Weather's gorgeous, wanna walk? 🌤️" },
    { id: "sarcastic_friend",    name: "Sarcastic Friend",    preview: "Bro you've been inside for 6 hours 😏" },
    { id: "strict_amma",         name: "Strict Amma",         preview: "Whole day phone la iruka. Poi veliya." },
    { id: "gym_bro",             name: "Gym Bro",             preview: "Perfect outdoor workout. LET'S GO 💪" },
    { id: "therapist",           name: "Therapist",           preview: "A short walk might help clear your mind." },
    { id: "motivational_mentor", name: "Motivational Mentor", preview: "Small steps matter. The breeze is calling." },
  ];

  const TEXT_DEBOUNCE_MS = 500;
  const TOAST_MS = 1500;

  const $ = (sel) => document.querySelector(sel);

  // Cached copy of the current settings, kept in sync with the JSON file.
  let cached = null;

  // Debounce state for text inputs.
  let pendingTimer = null;
  let pendingFieldEl = null;

  // Auto-test plumbing — used so blur/provider-change both kick the same
  // request without stacking duplicates.
  let testInFlight = false;
  let testQueued = false;

  // First successful load has happened? Until then we suppress auto-save
  // (otherwise hydrating the form would write defaults back to disk).
  let hydrated = false;

  // ---------- panel open/close ----------

  function openPanel() {
    $("#settings-panel").classList.add("open");
    $("#settings-overlay").classList.remove("hidden");
    requestAnimationFrame(() => $("#settings-overlay").classList.add("visible"));
    document.body.style.overflow = "hidden";
    updateLocationHighlight();
  }

  function closePanel() {
    $("#settings-panel").classList.remove("open");
    $("#settings-overlay").classList.remove("visible");
    setTimeout(() => $("#settings-overlay").classList.add("hidden"), 200);
    document.body.style.overflow = "";
  }

  // ---------- render ----------

  function renderPersonalityCards(selectedId) {
    const grid = $("#personality-grid");
    grid.innerHTML = "";
    for (const p of PERSONALITIES) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "personality-card" + (p.id === selectedId ? " selected" : "");
      btn.dataset.id = p.id;
      btn.innerHTML =
        `<div class="pname">${p.name}</div>` +
        `<div class="ppreview">"${p.preview}"</div>`;
      btn.addEventListener("click", () => {
        document.querySelectorAll(".personality-card").forEach((c) => c.classList.remove("selected"));
        btn.classList.add("selected");
        autoSaveNow(grid);
      });
      grid.appendChild(btn);
    }
  }

  function hydrateForm(prefs) {
    cached = prefs;
    $("#set-provider").value = prefs.provider || "groq";
    $("#set-model").value = prefs.model || "";
    $("#set-apikey").value = prefs.api_key || "";
    $("#set-baseurl").value = prefs.base_url || "";
    toggleBaseUrlField();

    const inner = prefs.preferences || {};
    $("#set-notif").checked = inner.notifications_enabled !== false;
    $("#set-interval").value = inner.nudge_interval_minutes || 15;
    $("#interval-value").textContent = $("#set-interval").value;
    $("#set-bgmode").checked = inner.background_mode === true;
    $("#set-walktime").value = inner.walk_time || "evening";
    $("#set-wakeup").value = inner.wake_up || "07:00";

    document.querySelectorAll('input[name="interest"]').forEach((cb) => {
      cb.checked = (inner.interests || []).includes(cb.value);
    });

    document.querySelectorAll('input[name="language"]').forEach((r) => {
      r.checked = r.value === (prefs.language || "English");
    });

    renderPersonalityCards(prefs.personality || "friendly_friend");

    const city = prefs.city;
    const coords = prefs.coordinates || {};
    if (city && coords.lat != null) {
      $("#loc-status").className = "inline-status ok";
      $("#loc-status").textContent = `Using ${city} (${coords.lat.toFixed(2)}, ${coords.lon.toFixed(2)})`;
    } else {
      $("#loc-status").className = "inline-status warn";
      $("#loc-status").textContent = "Location not set yet.";
    }
    $("#set-city").value = city || "";

    updateLocationHighlight();
    hydrated = true;
  }

  function toggleBaseUrlField() {
    const provider = $("#set-provider").value;
    const needs = provider === "ollama" || provider === "lmstudio";
    $("#baseurl-field").style.display = needs ? "" : "none";
  }

  function collectForm() {
    const interests = Array.from(document.querySelectorAll('input[name="interest"]:checked')).map((cb) => cb.value);
    const language = (document.querySelector('input[name="language"]:checked') || {}).value || "English";
    const personality = (document.querySelector(".personality-card.selected") || {}).dataset?.id || "friendly_friend";

    return {
      ...cached,
      provider: $("#set-provider").value,
      model: $("#set-model").value.trim(),
      api_key: $("#set-apikey").value,
      base_url: $("#set-baseurl").value.trim(),
      language,
      personality,
      preferences: {
        ...((cached && cached.preferences) || {}),
        walk_time: $("#set-walktime").value,
        wake_up: $("#set-wakeup").value || "07:00",
        interests,
        notifications_enabled: $("#set-notif").checked,
        nudge_interval_minutes: parseInt($("#set-interval").value, 10) || 15,
      },
    };
  }

  // ---------- API ----------

  async function loadFromServer() {
    const resp = await fetch("/api/settings");
    const data = await resp.json();
    hydrateForm(data);
    return data;
  }

  async function saveToServer(payload) {
    const resp = await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!resp.ok) throw new Error(`Save failed (HTTP ${resp.status})`);
    const data = await resp.json();
    cached = data.preferences;
    return cached;
  }

  // ---------- save indicator + toasts ----------

  function setSaveIndicator(state, msg) {
    const el = $("#save-status");
    if (!el) return;
    el.className = "save-indicator " + state;
    if (state === "saving")      el.innerHTML = '<span class="spinner"></span> Saving…';
    else if (state === "saved")  el.textContent = "✓ All changes saved";
    else if (state === "error")  el.textContent = "✗ " + (msg || "Save failed");
  }

  function showFieldToast(containerEl, text, kind = "ok", ms = TOAST_MS) {
    if (!containerEl) return;
    // One toast per container at a time.
    const existing = containerEl.querySelector(":scope > .field-toast");
    if (existing) existing.remove();
    const toast = document.createElement("span");
    toast.className = `field-toast field-toast-${kind}`;
    toast.textContent = text;
    containerEl.appendChild(toast);
    setTimeout(() => {
      toast.classList.add("fade-out");
      setTimeout(() => toast.remove(), 300);
    }, ms);
  }

  function setStatus(el, kind, text) {
    el.className = "inline-status " + kind;
    el.textContent = text;
  }

  // ---------- auto-save engine ----------

  async function autoSaveNow(fieldEl) {
    if (!hydrated) return;
    setSaveIndicator("saving");
    try {
      const payload = collectForm();
      await saveToServer(payload);
      if (fieldEl) showFieldToast(fieldEl, "✓ Saved", "ok");
      setSaveIndicator("saved");
      updateLocationHighlight();
      if (window.BreezeNotifications) window.BreezeNotifications.restart();
    } catch (err) {
      if (fieldEl) showFieldToast(fieldEl, "✗ " + err.message, "err", 3000);
      setSaveIndicator("error", err.message);
    }
  }

  function scheduleAutoSave(fieldEl) {
    pendingFieldEl = fieldEl;
    clearTimeout(pendingTimer);
    pendingTimer = setTimeout(() => {
      pendingTimer = null;
      const f = pendingFieldEl;
      pendingFieldEl = null;
      autoSaveNow(f);
    }, TEXT_DEBOUNCE_MS);
  }

  function flushAutoSave() {
    if (!pendingTimer) return;
    clearTimeout(pendingTimer);
    pendingTimer = null;
    const f = pendingFieldEl;
    pendingFieldEl = null;
    return autoSaveNow(f);
  }

  // ---------- connection auto-test ----------

  async function autoTestApiKey() {
    if (testInFlight) { testQueued = true; return; }
    const key = $("#set-apikey").value.trim();
    const result = $("#test-conn-result");
    const apikeyField = $("#set-apikey").closest(".field");
    if (!key) {
      result.className = "inline-status";
      result.textContent = "";
      apikeyField.classList.remove("invalid");
      return;
    }

    testInFlight = true;
    result.className = "inline-status";
    result.innerHTML = '<span class="spinner"></span> Testing connection…';

    try {
      const resp = await fetch("/api/test-llm", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          provider: $("#set-provider").value,
          model: $("#set-model").value.trim(),
          api_key: key,
          base_url: $("#set-baseurl").value.trim(),
        }),
      });
      const r = await resp.json();
      if (r.ok) {
        setStatus(result, "ok", `✓ Connected to ${$("#set-provider").value}`);
        apikeyField.classList.remove("invalid");
      } else {
        setStatus(result, "err", `✗ ${r.error}`);
        if (r.category === "auth") apikeyField.classList.add("invalid");
      }
    } catch (err) {
      setStatus(result, "err", `Couldn't reach the test endpoint: ${err.message}`);
    } finally {
      testInFlight = false;
      if (testQueued) {
        testQueued = false;
        autoTestApiKey();
      }
    }
  }

  // ---------- location helpers ----------

  function hasLocation() {
    return !!(cached && cached.coordinates && cached.coordinates.lat != null);
  }

  function updateLocationHighlight() {
    const section = $("#detect-loc-btn")?.closest(".settings-section");
    if (section) section.classList.toggle("needs-attention", !hasLocation());
  }

  let geoAlreadyDenied = false;

  function detectLocation() {
    const out = $("#loc-status");
    if (!("geolocation" in navigator)) {
      setStatus(out, "err", "Your browser doesn't support geolocation. Type a city below.");
      return;
    }
    if (geoAlreadyDenied) {
      setStatus(out, "warn", "Permission denied earlier — type your city instead.");
      return;
    }
    setStatus(out, "", "Getting your location…");
    navigator.geolocation.getCurrentPosition(
      async (pos) => {
        const lat = pos.coords.latitude;
        const lon = pos.coords.longitude;
        cached = cached || {};
        cached.coordinates = { lat, lon };
        cached.city = cached.city || "Your area";
        try {
          await saveToServer(cached);
          setStatus(out, "ok", `Location set to (${lat.toFixed(2)}, ${lon.toFixed(2)})`);
          setSaveIndicator("saved");
          updateLocationHighlight();
        } catch (err) {
          setStatus(out, "err", `Save failed: ${err.message}`);
        }
      },
      (err) => {
        geoAlreadyDenied = err.code === err.PERMISSION_DENIED;
        setStatus(
          out,
          "warn",
          geoAlreadyDenied
            ? "No worries! Just type your city name below."
            : `Location error: ${err.message}`,
        );
      },
      { timeout: 10000, enableHighAccuracy: false },
    );
  }

  async function geocodeCity() {
    const city = $("#set-city").value.trim();
    const out = $("#loc-status");
    if (!city) {
      setStatus(out, "warn", "Type a city name first.");
      return;
    }
    setStatus(out, "", `Looking up "${city}"…`);
    try {
      const resp = await fetch("/api/geocode", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ city }),
      });
      if (!resp.ok) {
        const j = await resp.json().catch(() => ({}));
        throw new Error(j.detail || `HTTP ${resp.status}`);
      }
      const r = await resp.json();
      cached = cached || {};
      cached.city = `${r.city}${r.country ? ", " + r.country : ""}`;
      cached.coordinates = { lat: r.lat, lon: r.lon };
      await saveToServer(cached);
      setStatus(out, "ok", `Saved: ${cached.city}`);
      setSaveIndicator("saved");
      updateLocationHighlight();
    } catch (err) {
      setStatus(out, "err", err.message);
    }
  }

  // ---------- wiring ----------

  function attachAutoSaveHandlers() {
    // Plain text inputs — debounced on input, flushed on blur.
    ["set-model", "set-baseurl"].forEach((id) => {
      const el = $(`#${id}`);
      const field = el.closest(".field");
      el.addEventListener("input", () => scheduleAutoSave(field));
      el.addEventListener("blur", () => flushAutoSave());
    });

    // API key — debounced save + auto-test on blur (when non-empty).
    const apikeyEl = $("#set-apikey");
    const apikeyField = apikeyEl.closest(".field");
    apikeyEl.addEventListener("input", () => scheduleAutoSave(apikeyField));
    apikeyEl.addEventListener("blur", async () => {
      await flushAutoSave();
      if (apikeyEl.value.trim()) autoTestApiKey();
      else {
        // Clear stale test status when the field is emptied.
        $("#test-conn-result").textContent = "";
        apikeyField.classList.remove("invalid");
      }
    });

    // Provider — toggle the base-URL field, save, and re-test if a key
    // is already filled in (a different provider rejects the same key).
    $("#set-provider").addEventListener("change", (e) => {
      toggleBaseUrlField();
      autoSaveNow(e.target.closest(".field"));
      if ($("#set-apikey").value.trim()) setTimeout(autoTestApiKey, 250);
    });

    // Other selects + time input.
    ["set-walktime", "set-wakeup"].forEach((id) => {
      $(`#${id}`).addEventListener("change", (e) => autoSaveNow(e.target.closest(".field")));
    });

    // Notifications toggle.
    $("#set-notif").addEventListener("change", (e) => autoSaveNow(e.target.closest(".switch-row")));

    // Background-mode toggle. Save immediately; if turned on, also collapse
    // the UI to the floating pill (same effect as the Start button).
    $("#set-bgmode").addEventListener("change", async (e) => {
      await autoSaveNow(e.target.closest(".switch-row"));
      if (e.target.checked && window.BreezeApp && window.BreezeApp.enterBackgroundMode) {
        closePanel();
        window.BreezeApp.enterBackgroundMode();
      } else if (!e.target.checked && window.BreezeApp && window.BreezeApp.isBackgroundMode && window.BreezeApp.isBackgroundMode()) {
        window.BreezeApp.exitBackgroundMode({ persist: false });
      }
    });

    // "Start Background Mode" button — same effect as flipping the toggle on,
    // but more discoverable for users who skip the toggle.
    $("#start-bg-btn").addEventListener("click", async () => {
      $("#set-bgmode").checked = true;
      await autoSaveNow($("#set-bgmode").closest(".switch-row"));
      closePanel();
      if (window.BreezeApp && window.BreezeApp.enterBackgroundMode) {
        window.BreezeApp.enterBackgroundMode();
      }
      // Update the widget caption to a confirmation for a few seconds,
      // then refresh it back to the live weather summary.
      const fw = document.getElementById("fw-weather");
      if (fw) {
        fw.textContent = "✓ I'll nudge you when something's good. Enjoy your day!";
        setTimeout(() => {
          if (window.BreezeApp && window.BreezeApp.refreshWeather) {
            window.BreezeApp.refreshWeather();
          }
        }, 6000);
      }
    });

    // Interval slider — `input` for live label, `change` for save (on release).
    $("#set-interval").addEventListener("input", (e) => {
      $("#interval-value").textContent = e.target.value;
    });
    $("#set-interval").addEventListener("change", (e) => autoSaveNow(e.target.closest(".field")));

    // Language radios.
    document.querySelectorAll('input[name="language"]').forEach((r) => {
      r.addEventListener("change", (e) => autoSaveNow(e.target.closest(".radio-row")));
    });

    // Interest checkboxes.
    document.querySelectorAll('input[name="interest"]').forEach((cb) => {
      cb.addEventListener("change", (e) => autoSaveNow(e.target.closest(".checkbox-grid")));
    });
  }

  // ---------- init ----------

  async function init() {
    $("#settings-btn").addEventListener("click", openPanel);
    $("#settings-close").addEventListener("click", closePanel);
    $("#settings-overlay").addEventListener("click", closePanel);

    $("#toggle-apikey").addEventListener("click", () => {
      const inp = $("#set-apikey");
      const showing = inp.type === "text";
      inp.type = showing ? "password" : "text";
      $("#toggle-apikey").textContent = showing ? "show" : "hide";
    });

    // Location: detect button, manual city input (auto-geocode on Enter
    // or blur, plus the explicit "Save" link for clarity).
    $("#detect-loc-btn").addEventListener("click", detectLocation);
    $("#city-save-btn").addEventListener("click", geocodeCity);
    $("#set-city").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        geocodeCity();
      }
    });
    $("#set-city").addEventListener("blur", (e) => {
      // If focus is moving to the explicit Save button, let its click
      // handler do the geocode — otherwise we'd fire two requests.
      if (e.relatedTarget && e.relatedTarget.id === "city-save-btn") return;
      const v = $("#set-city").value.trim();
      const prev = (cached && cached.city) || "";
      if (v && v.toLowerCase() !== prev.toLowerCase()) geocodeCity();
    });

    try {
      await loadFromServer();
    } catch (err) {
      console.error("Failed to load settings:", err);
    }

    attachAutoSaveHandlers();
  }

  // Programmatic setter used by app.js when the user dismisses the
  // floating widget — we want to persist that they left BG mode.
  async function setBackgroundMode(enabled) {
    if (!cached) return;
    cached.preferences = cached.preferences || {};
    cached.preferences.background_mode = !!enabled;
    try { await saveToServer(cached); } catch (e) { console.warn(e); }
    const cb = document.getElementById("set-bgmode");
    if (cb) cb.checked = !!enabled;
  }

  window.BreezeSettings = {
    init,
    open: openPanel,
    close: closePanel,
    getCached: () => cached,
    refresh: loadFromServer,
    setBackgroundMode,
  };
})();
