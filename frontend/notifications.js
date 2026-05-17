/* ===================================================================
   notifications.js — Browser notifications + background poll loop.

   The agent's "voice". We:
     1. Register the service worker (for off-tab notifications).
     2. Poll /api/nudge on the user's chosen interval. In-chat nudges
        always render; system notifications only fire if permission has
        been granted AND the tab is hidden.
     3. The permission prompt is NOT requested at page load — it's
        offered as a one-time in-chat banner *after* the user has had
        their first successful agent reply. App.js calls
        `BreezeNotifications.maybeOfferPermission()` to trigger it.
        Dismissal is remembered in sessionStorage so we don't nag.
   =================================================================== */

(function () {
  const DISMISS_KEY = "breeze-notif-banner-dismissed";

  // First-poll delay (so the page doesn't hit the LLM on the very first
  // paint). After that, polls run at the user's configured interval.
  const INITIAL_POLL_DELAY_MS = 30 * 1000;

  let pollTimer = null;
  let swReady = false;
  let lastPollMs = 0;
  let nextPollAtMs = 0;

  // ---------- service worker ----------

  async function registerSW() {
    if (!("serviceWorker" in navigator)) {
      console.info("[BreezeBuddy] Service workers not supported — falling back to in-tab polling.");
      const status = document.getElementById("notif-status");
      if (status) {
        status.className = "inline-status warn";
        status.textContent = "Background notifications aren't supported. Keep the tab open for nudges.";
      }
      return null;
    }
    try {
      const reg = await navigator.serviceWorker.register("/sw.js");
      swReady = true;
      return reg;
    } catch (err) {
      console.warn("[BreezeBuddy] SW registration failed:", err);
      return null;
    }
  }

  // ---------- permission ----------

  function permissionState() {
    if (!("Notification" in window)) return "unsupported";
    return Notification.permission; // "default" | "granted" | "denied"
  }

  function isBannerDismissed() {
    try { return sessionStorage.getItem(DISMISS_KEY) === "1"; }
    catch { return false; }
  }

  function markBannerDismissed() {
    try { sessionStorage.setItem(DISMISS_KEY, "1"); } catch {}
  }

  function setSettingsStatus(text, kind) {
    const status = document.getElementById("notif-status");
    if (!status) return;
    status.className = "inline-status " + (kind || "");
    status.textContent = text;
  }

  // Show the one-time in-chat permission banner. Returns true if shown.
  function showPermissionBanner() {
    const chat = document.getElementById("chat");
    if (!chat || document.getElementById("perm-banner-row")) return false;

    const row = document.createElement("div");
    row.className = "message-row bot";
    row.id = "perm-banner-row";

    const banner = document.createElement("div");
    banner.className = "bubble bot permission-banner";
    banner.innerHTML =
      '<span class="banner-text">💡 Want me to nudge you even when this tab is in the background?</span>' +
      '<div class="banner-actions">' +
      '  <button type="button" class="banner-btn banner-btn-primary" data-action="enable">Enable Notifications</button>' +
      '  <button type="button" class="banner-btn banner-btn-dismiss" data-action="dismiss">Not now</button>' +
      "</div>";

    const replaceWithMessage = (text, kind) => {
      banner.classList.add("permission-banner-resolved");
      banner.innerHTML = "";
      banner.textContent = text;
      if (kind === "ok") {
        setSettingsStatus("✓ Notifications enabled.", "ok");
      } else {
        setSettingsStatus(
          "Notifications off. You'll still see nudges in chat while the tab is open.",
          "warn",
        );
      }
    };

    banner.querySelector('[data-action="enable"]').addEventListener("click", async () => {
      markBannerDismissed();
      try {
        const result = await Notification.requestPermission();
        if (result === "granted") {
          replaceWithMessage("✓ Got it — I'll nudge you in the background.", "ok");
        } else {
          replaceWithMessage("No worries — nudges will stay in the chat.", "warn");
        }
      } catch {
        replaceWithMessage("Couldn't request permission. Try again later.", "warn");
      }
    });

    banner.querySelector('[data-action="dismiss"]').addEventListener("click", () => {
      markBannerDismissed();
      row.remove();
    });

    row.appendChild(banner);
    chat.appendChild(row);
    chat.scrollTop = chat.scrollHeight;
    return true;
  }

  // Called from app.js after the first successful agent chat reply.
  function maybeOfferPermission() {
    if (permissionState() !== "default") return; // granted, denied, or unsupported
    if (isBannerDismissed()) return;
    showPermissionBanner();
  }

  // ---------- send a notification ----------

  function sendBrowserNotification(title, body) {
    if (!("Notification" in window) || Notification.permission !== "granted") return;
    // Prefer the SW (works when tab is hidden), fall back to direct.
    if (swReady && navigator.serviceWorker.controller) {
      navigator.serviceWorker.ready.then((reg) => {
        reg.showNotification(title, {
          body,
          icon: "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Ctext y='.9em' font-size='90'%3E%F0%9F%8C%A4%EF%B8%8F%3C/text%3E%3C/svg%3E",
          badge: "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Ctext y='.9em' font-size='90'%3E%F0%9F%8C%A4%EF%B8%8F%3C/text%3E%3C/svg%3E",
          tag: "breeze-nudge",
          renotify: true,
        });
      });
    } else {
      try {
        new Notification(title, { body });
      } catch (e) {
        console.warn("[BreezeBuddy] Failed to show notification:", e);
      }
    }
  }

  // ---------- poll ----------

  async function pollOnce() {
    lastPollMs = Date.now();
    try {
      const resp = await fetch("/api/nudge", { method: "POST" });
      if (!resp.ok) return;
      const data = await resp.json();
      // Always refresh the BG-mode widget's weather caption so it doesn't
      // drift, even if this poll was a SKIP.
      if (window.BreezeApp && window.BreezeApp.refreshWeather) {
        window.BreezeApp.refreshWeather();
      }
      if (data.skipped || !data.message) return;
      if (window.handleIncomingNudge) window.handleIncomingNudge(data);
      // Fire a system notification when:
      //   - the tab is hidden (user switched away), OR
      //   - Background Mode is on (chat is collapsed; user expects notif-only)
      const inBgMode = !!(window.BreezeApp && window.BreezeApp.isBackgroundMode && window.BreezeApp.isBackgroundMode());
      if (document.hidden || inBgMode) {
        sendBrowserNotification("🌤️ BreezyBuddy", data.message);
      }
      // In BG mode, also show an in-page toast (visible even if OS-level
      // notifications are blocked) and briefly pulse the card.
      if (inBgMode) {
        if (window.BreezeApp && window.BreezeApp.showNudgeToast) {
          window.BreezeApp.showNudgeToast(data.message);
        }
        if (window.BreezeApp && window.BreezeApp.flashWidget) {
          window.BreezeApp.flashWidget();
        }
      }
    } catch (err) {
      // Network glitches are silent — we'll try again next interval.
      console.debug("[BreezeBuddy] /api/nudge failed:", err.message);
    }
  }

  function getNextPollAt() {
    return nextPollAtMs;
  }

  // Dev shortcut: run a poll immediately and reset the schedule so the
  // countdown reflects "fresh start". Wired to Ctrl+Alt+N in app.js.
  async function forcePollNow() {
    console.info("[BreezeBuddy] Manual nudge check triggered.");
    await pollOnce();
    if (enabled()) schedulePoll(intervalMs());
  }

  function intervalMs() {
    const prefs = (window.BreezeSettings && window.BreezeSettings.getCached()) || {};
    const inner = prefs.preferences || {};
    const min = inner.nudge_interval_minutes;
    return Math.max(5, parseInt(min, 10) || 15) * 60 * 1000;
  }

  function enabled() {
    const prefs = (window.BreezeSettings && window.BreezeSettings.getCached()) || {};
    return (prefs.preferences || {}).notifications_enabled !== false;
  }

  // Self-chaining setTimeout so `nextPollAtMs` is always exactly when the
  // next poll will fire. Using setInterval made the countdown unreliable
  // because the interval is fixed at start time even if the user changes
  // the interval mid-session.
  function schedulePoll(delayMs) {
    stopLoop();
    if (!enabled()) {
      nextPollAtMs = 0;
      return;
    }
    nextPollAtMs = Date.now() + delayMs;
    pollTimer = setTimeout(async () => {
      pollTimer = null;
      await pollOnce();
      schedulePoll(intervalMs());
    }, delayMs);
  }

  function startLoop() {
    schedulePoll(INITIAL_POLL_DELAY_MS);
  }

  function stopLoop() {
    if (pollTimer) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
    nextPollAtMs = 0;
  }

  function restart() {
    startLoop();
  }

  // ---------- init ----------

  async function init() {
    await registerSW();
    // Reflect current permission in Settings without ever requesting it.
    const status = document.getElementById("notif-status");
    if (status && !status.textContent) {
      const perm = permissionState();
      if (perm === "granted") {
        status.className = "inline-status ok";
        status.textContent = "✓ Notifications enabled.";
      } else if (perm === "denied") {
        status.className = "inline-status warn";
        status.textContent = "Notifications blocked in your browser. You'll still see nudges in chat while the tab is open.";
      } else if (perm === "default") {
        status.className = "inline-status";
        status.textContent = "Notifications haven't been requested yet — say hi to BreezyBuddy and you'll get the offer.";
      }
    }
    startLoop();

    // If the user comes back after a long pause, do a fresh check.
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && enabled() && Date.now() - lastPollMs > intervalMs()) {
        pollOnce();
      }
    });
  }

  window.BreezeNotifications = {
    init,
    restart,
    sendBrowserNotification,
    maybeOfferPermission,
    getNextPollAt,
    forcePollNow,
  };
})();
