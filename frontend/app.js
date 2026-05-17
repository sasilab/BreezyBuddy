/* ===================================================================
   app.js — Main chat UI logic.

   Responsibilities:
     - render messages into the chat area
     - send messages to /api/chat
     - show typing indicator / loading states
     - keep the header weather pill updated
     - kick off notifications and settings on startup
   =================================================================== */

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

// Pieces of state we keep in memory only (everything important lives in
// the backend's JSON file). Held here for UI convenience.
const state = {
  sending: false,
  weather: null,
  firstAgentReplyDone: false,
};

// ---------- helpers ----------

// Safety net (mirror of the backend's _strip_tool_call_artifacts): walk the
// message and remove every balanced {...} block whose content contains a
// "tool": key (in either quote style). Preserves any natural-language
// prose around the tool call instead of dropping the whole message.
function stripToolCallBlocks(text) {
  const out = [];
  let cursor = 0;
  let i = 0;
  while (i < text.length) {
    if (text[i] !== "{") { i++; continue; }
    let depth = 0, inStr = false, quoteCh = "", escape = false, end = -1;
    for (let j = i; j < text.length; j++) {
      const ch = text[j];
      if (escape) { escape = false; continue; }
      if (inStr) {
        if (ch === "\\") escape = true;
        else if (ch === quoteCh) inStr = false;
        continue;
      }
      if (ch === '"' || ch === "'") { inStr = true; quoteCh = ch; continue; }
      if (ch === "{") depth++;
      else if (ch === "}") {
        depth--;
        if (depth === 0) { end = j; break; }
      }
    }
    if (end === -1) { i++; continue; }
    const blob = text.slice(i, end + 1);
    if (/['"]tool['"]\s*:/.test(blob)) {
      out.push(text.slice(cursor, i));
      cursor = end + 1;
    }
    i = end + 1;
  }
  out.push(text.slice(cursor));
  return out.join("");
}

function sanitizeForChat(text) {
  if (typeof text !== "string" || !text) return "";
  let s = stripToolCallBlocks(text);
  s = s.replace(/```(?:json)?\s*```/g, "");
  s = s.replace(/""|''/g, "");
  s = s.replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").replace(/[ \t]{2,}/g, " ");
  return s.trim();
}

function nowStamp() {
  const d = new Date();
  let h = d.getHours();
  const m = String(d.getMinutes()).padStart(2, "0");
  const ampm = h >= 12 ? "PM" : "AM";
  h = h % 12 || 12;
  return `${h}:${m} ${ampm}`;
}

function scrollChatToBottom() {
  const chat = $("#chat");
  requestAnimationFrame(() => {
    chat.scrollTop = chat.scrollHeight;
  });
}

// Render a single chat message. `kind` is "bot" | "user" | "safety" | "error".
// Optional `onRetry` adds a retry button to the bubble.
function appendMessage(kind, text, { onRetry } = {}) {
  if (!text) return;
  const row = document.createElement("div");
  row.className = `message-row ${kind === "user" ? "user" : "bot"}`;

  const bubble = document.createElement("div");
  let bubbleClass = "bubble ";
  if (kind === "user") bubbleClass += "user";
  else if (kind === "safety") bubbleClass += "bot safety";
  else if (kind === "error") bubbleClass += "bot error";
  else bubbleClass += "bot";
  bubble.className = bubbleClass;

  const textNode = document.createElement("span");
  textNode.textContent = text;
  bubble.appendChild(textNode);

  if (onRetry) {
    const btn = document.createElement("button");
    btn.className = "retry-btn";
    btn.textContent = "↻ Retry";
    btn.onclick = onRetry;
    bubble.appendChild(document.createElement("br"));
    bubble.appendChild(btn);
  }

  const meta = document.createElement("span");
  meta.className = "meta";
  meta.textContent = nowStamp();
  bubble.appendChild(meta);

  row.appendChild(bubble);
  $("#chat").appendChild(row);
  scrollChatToBottom();
}

function showTyping(show) {
  $("#typing").classList.toggle("hidden", !show);
  if (show) scrollChatToBottom();
}

// ---------- API ----------

async function api(method, path, body) {
  const opts = { method, headers: { "Content-Type": "application/json" } };
  if (body !== undefined) opts.body = JSON.stringify(body);
  const resp = await fetch(path, opts);
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const j = await resp.json();
      detail = j.detail || JSON.stringify(j);
    } catch {}
    throw new Error(detail);
  }
  return resp.json();
}

async function sendChat(message) {
  if (!message.trim() || state.sending) return;
  state.sending = true;
  appendMessage("user", message);
  showTyping(true);

  try {
    const result = await api("POST", "/api/chat", { message });
    showTyping(false);
    renderAgentReply(result, () => sendChat(message));
    await refreshWeatherPill();
  } catch (err) {
    showTyping(false);
    appendMessage("error", `Couldn't reach the agent: ${err.message}`, {
      onRetry: () => sendChat(message),
    });
  } finally {
    state.sending = false;
  }
}

function renderAgentReply(result, retryFn) {
  if (!result || !result.message) return;
  const clean = sanitizeForChat(result.message);
  if (!clean) {
    console.debug("[BreezeBuddy] Message was entirely tool-call content; dropping");
    return;
  }
  const kind =
    result.kind === "safety" ? "safety" :
    result.kind === "error"  ? "error"  : "bot";
  appendMessage(kind, clean, {
    onRetry: kind === "error" ? retryFn : undefined,
  });

  // After the first successful normal agent reply, offer to enable browser
  // notifications via an in-chat banner. (Skip on safety/error replies so we
  // don't pop the banner during a bad first interaction.)
  if (!state.firstAgentReplyDone && kind === "bot") {
    state.firstAgentReplyDone = true;
    if (window.BreezeNotifications && window.BreezeNotifications.maybeOfferPermission) {
      window.BreezeNotifications.maybeOfferPermission();
    }
  }
}

// Pushes an agent message that arrived from /api/nudge (background poll).
window.handleIncomingNudge = function (result) {
  if (!result || !result.message || result.skipped) return;
  const clean = sanitizeForChat(result.message);
  if (!clean) {
    console.debug("[BreezeBuddy] Nudge was entirely tool-call content; dropping");
    return;
  }
  const kind = result.kind === "safety" ? "safety" : "bot";
  appendMessage(kind, clean);
};

// ---------- weather pill + Background Mode card ----------

function _titleCase(s) {
  if (!s) return "";
  return s.charAt(0).toUpperCase() + s.slice(1);
}

async function refreshWeatherPill() {
  const pill = $("#weather-pill");
  const fwWeather = $("#fw-weather");
  const fwSunset = $("#fw-sunset");
  try {
    const data = await api("GET", "/api/weather");
    state.weather = data;
    const d = data.data || {};
    const temp = d.temperature_c != null ? `${Math.round(d.temperature_c)}°C` : "—";
    const condStr = _titleCase(d.condition || "");
    const windStr = d.wind_kmh != null ? ` · Wind ${Math.round(d.wind_kmh)} km/h` : "";

    pill.textContent = `${temp} · ${d.condition || "weather"}`;
    pill.title = data.summary || "";

    if (fwWeather) fwWeather.textContent = `${temp} · ${condStr || "Weather"}${windStr}`;
    if (fwSunset)  fwSunset.textContent = d.sunset ? `Sunset at ${d.sunset}` : "";
  } catch (err) {
    pill.textContent = "📍 set location";
    pill.title = err.message;
    if (fwWeather) fwWeather.textContent = "Set your location in Settings →";
    if (fwSunset)  fwSunset.textContent = "";
  }
}

// ---------- Background Mode ----------

let countdownTimer = null;

function isBackgroundMode() {
  return document.body.classList.contains("bg-mode");
}

// Path to the BG-mode artwork. Setting body.style.backgroundImage is the
// lazy-load mechanism: the browser only fetches the (~9 MB) GIF the moment
// this line runs, never on initial page load. Clearing the inline style
// on exit lets the asset be evicted from the foreground image cache.
const BG_MODE_IMAGE_URL = "./assets/bg-mode.gif";

function enterBackgroundMode() {
  document.body.style.backgroundImage = `url('${BG_MODE_IMAGE_URL}')`;
  document.body.classList.add("bg-mode");
  refreshWeatherPill();
  startCountdownTicker();
}

function exitBackgroundMode({ persist = true } = {}) {
  document.body.classList.remove("bg-mode");
  document.body.style.backgroundImage = "";
  stopCountdownTicker();
  if (persist && window.BreezeSettings && window.BreezeSettings.setBackgroundMode) {
    // Persist the change so reloading doesn't drop us back into BG mode.
    window.BreezeSettings.setBackgroundMode(false);
  }
}

// Brief visual ping on the card — used when a nudge fires in BG mode.
function flashWidget() {
  const fw = $("#floating-widget");
  if (!fw) return;
  fw.classList.remove("flash");
  // Force reflow so the animation restarts even if it just played.
  // eslint-disable-next-line no-unused-expressions
  fw.offsetHeight;
  fw.classList.add("flash");
}

// ----- live countdown to next /api/nudge poll -----

function _notificationsEnabledPref() {
  const prefs = (window.BreezeSettings && window.BreezeSettings.getCached()) || {};
  return (prefs.preferences || {}).notifications_enabled !== false;
}

function _formatCountdown(ms) {
  const totalSec = Math.max(0, Math.ceil(ms / 1000));
  const min = Math.floor(totalSec / 60);
  const sec = totalSec % 60;
  if (min > 0) return `${min} min ${sec} sec`;
  return `${sec} sec`;
}

function _updateCountdownDisplay() {
  const el = $("#fw-countdown");
  if (!el) return;
  if (!_notificationsEnabledPref()) {
    el.textContent = "Nudges paused — enable in Settings";
    return;
  }
  const nextAt = (window.BreezeNotifications && window.BreezeNotifications.getNextPollAt
    && window.BreezeNotifications.getNextPollAt()) || 0;
  if (!nextAt) {
    el.textContent = "Next check in: —";
    return;
  }
  const remaining = nextAt - Date.now();
  if (remaining <= 0) {
    el.textContent = "Checking now…";
    return;
  }
  el.textContent = `Next check in: ${_formatCountdown(remaining)}`;
}

function startCountdownTicker() {
  if (countdownTimer) return;
  _updateCountdownDisplay();
  countdownTimer = setInterval(_updateCountdownDisplay, 1000);
}

function stopCountdownTicker() {
  if (countdownTimer) {
    clearInterval(countdownTimer);
    countdownTimer = null;
  }
}

// ----- in-page nudge toast (BG mode) -----

function showNudgeToast(message) {
  if (!message) return;
  // Replace any existing toast so they don't stack.
  const existing = document.querySelector(".notif-toast");
  if (existing) existing.remove();

  const toast = document.createElement("div");
  toast.className = "notif-toast";
  toast.setAttribute("role", "alert");
  toast.innerHTML =
    '<div class="toast-icon" aria-hidden="true">🌤️</div>' +
    '<div class="toast-content">' +
    '  <div class="toast-title">BREEZEBUDDY</div>' +
    '  <div class="toast-text"></div>' +
    "</div>";
  toast.querySelector(".toast-text").textContent = message;

  const dismiss = () => {
    if (!toast.isConnected) return;
    toast.classList.remove("visible");
    toast.classList.add("fade-out");
    setTimeout(() => toast.remove(), 400);
  };

  toast.addEventListener("click", () => {
    dismiss();
    exitBackgroundMode();
  });

  document.body.appendChild(toast);
  // Force reflow so the slide-in transition actually animates.
  // eslint-disable-next-line no-unused-expressions
  toast.offsetHeight;
  toast.classList.add("visible");

  setTimeout(dismiss, 8000);
}

window.BreezeApp = {
  enterBackgroundMode,
  exitBackgroundMode,
  isBackgroundMode,
  flashWidget,
  refreshWeather: refreshWeatherPill,
  showNudgeToast,
};

// ---------- welcome ----------

function openSettingsPanel() {
  if (window.BreezeSettings && window.BreezeSettings.open) {
    window.BreezeSettings.open();
  }
}

// Build the welcome bubble. The static text is fully controlled by us so
// it's safe to use innerHTML — that guarantees the <button> element actually
// renders as a real DOM button rather than getting escaped or skipped by the
// browser's whitespace handling. After insertion we look the button up by
// data-attribute and attach the click handler.
function showWelcome() {
  const chat = $("#chat");

  const row = document.createElement("div");
  row.className = "message-row bot";

  const bubble = document.createElement("div");
  bubble.className = "bubble bot";
  bubble.innerHTML =
    "Hey! I'm BreezyBuddy 🌤️\n\n" +
    "I watch your local weather and nudge you when it's a good time to step outside — " +
    "for a walk, a sunset, fresh air, whatever fits your vibe.\n\n" +
    "First time? Tap the " +
    '<button type="button" class="inline-link" data-open-settings>⚙️ gear</button>' +
    " up top to:\n" +
    "  1) drop in an LLM API key\n" +
    "  2) set your location\n" +
    "  3) pick a personality\n\n" +
    "Then just chat with me like a friend." +
    '<span class="meta">' + nowStamp() + "</span>";

  // Wire up the inline gear button.
  const gearBtn = bubble.querySelector("[data-open-settings]");
  if (gearBtn) gearBtn.addEventListener("click", openSettingsPanel);

  row.appendChild(bubble);
  chat.appendChild(row);

  // Big pill action button on its own row, aligned with bot bubbles.
  const actionRow = document.createElement("div");
  actionRow.className = "chat-action-row";

  const actionBtn = document.createElement("button");
  actionBtn.type = "button";
  actionBtn.className = "chat-action-btn";
  actionBtn.textContent = "⚙️ Open Settings";
  actionBtn.addEventListener("click", openSettingsPanel);
  actionRow.appendChild(actionBtn);

  chat.appendChild(actionRow);
  scrollChatToBottom();
}

// ---------- boot ----------

async function boot() {
  // Compose & send wiring
  const input = $("#composer-input");
  const sendBtn = $("#send-btn");
  const submit = () => {
    const v = input.value;
    input.value = "";
    sendChat(v);
  };
  sendBtn.addEventListener("click", submit);
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submit();
    }
  });

  // Settings panel wiring (provided by settings.js)
  if (window.BreezeSettings) await window.BreezeSettings.init();

  // Notifications (provided by notifications.js)
  if (window.BreezeNotifications) window.BreezeNotifications.init();

  // Weather pill click → ask for a fresh agent message about now
  $("#weather-pill").addEventListener("click", () => {
    if (!state.sending) sendChat("What's the vibe right now?");
  });

  // Background-mode card: two explicit buttons. (The card itself is no
  // longer clickable as a unit — accessibility-friendly + clearer intent.)
  const openChatBtn = $("#fw-open-chat");
  if (openChatBtn) openChatBtn.addEventListener("click", () => exitBackgroundMode());
  const openSettingsBtn = $("#fw-open-settings");
  if (openSettingsBtn) {
    openSettingsBtn.addEventListener("click", () => {
      if (window.BreezeSettings && window.BreezeSettings.open) {
        window.BreezeSettings.open();
      }
    });
  }

  // If the user clicks a system notification, the service worker posts
  // {type: "focus-chat"} to us — surface the chat UI.
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.addEventListener("message", (e) => {
      if (e.data && e.data.type === "focus-chat") {
        if (isBackgroundMode()) exitBackgroundMode();
        window.focus();
      }
    });
  }

  // Dev shortcut: Ctrl + Alt + N forces an immediate /api/nudge check.
  // Handy while iterating on personalities / nudge logic without waiting
  // out the configured interval.
  window.addEventListener("keydown", (e) => {
    if (e.ctrlKey && e.altKey && (e.key === "n" || e.key === "N")) {
      e.preventDefault();
      if (window.BreezeNotifications && window.BreezeNotifications.forcePollNow) {
        window.BreezeNotifications.forcePollNow();
      }
    }
  });

  // Apply persisted Background Mode after settings have loaded.
  const prefs = window.BreezeSettings && window.BreezeSettings.getCached();
  if (prefs && (prefs.preferences || {}).background_mode) {
    enterBackgroundMode();
  } else {
    showWelcome();
  }

  refreshWeatherPill();
  // Keep the pill warm.
  setInterval(refreshWeatherPill, 10 * 60 * 1000);
}

document.addEventListener("DOMContentLoaded", boot);
