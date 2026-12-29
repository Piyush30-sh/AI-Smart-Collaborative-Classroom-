/**
 * Dynamic Daily Streak UI Controller (Pending / Active / Broken One-Time Overlay)
 */
(function () {
  "use strict";

  function readStreakConfig() {
    const cfgEl = document.getElementById("streakStateConfig");
    if (!cfgEl) return null;
    try {
      return JSON.parse(cfgEl.textContent || "null");
    } catch (err) {
      console.warn("Invalid streakStateConfig JSON:", err);
      return null;
    }
  }

  function applyIncrementPopIfNeeded(cfg) {
    if (!cfg || !cfg.userId) return;
    const storageKey = `smartclass_streak_ui_${cfg.userId}`;
    let prev = null;
    try {
      prev = JSON.parse(localStorage.getItem(storageKey) || "null");
    } catch (e) {
      prev = null;
    }

    const incrementedSinceLastVisit =
      prev &&
      prev.status === "pending" &&
      cfg.status === "active" &&
      Number(cfg.displayStreak) > Number(prev.displayStreak || 0);

    if (cfg.justIncremented || incrementedSinceLastVisit) {
      const countEl = document.getElementById("streakCountValue");
      const badgeEl = document.getElementById("streakIconBadge");
      if (countEl) {
        countEl.classList.remove("streak-pop-animate");
        void countEl.offsetWidth;
        countEl.classList.add("streak-pop-animate");
      }
      if (badgeEl) {
        badgeEl.classList.remove("streak-pop-animate");
        void badgeEl.offsetWidth;
        badgeEl.classList.add("streak-pop-animate");
      }
    }

    try {
      localStorage.setItem(
        storageKey,
        JSON.stringify({
          status: cfg.status,
          displayStreak: cfg.displayStreak,
          lastActivityDate: cfg.lastActivityDate || "",
        }),
      );
    } catch (e) {
      // Ignore storage quota errors
    }
  }

  function animateDropCounter(el, startVal, endVal) {
    if (!el) return;
    let current = Number(startVal) || 0;
    const target = Number(endVal) || 0;
    if (current <= target) {
      el.textContent = String(target);
      return;
    }
    el.textContent = String(current);
    const stepMs = Math.max(90, Math.min(240, Math.floor(850 / Math.max(1, current - target))));
    const timer = setInterval(() => {
      current -= 1;
      el.textContent = String(Math.max(target, current));
      if (current <= target) {
        clearInterval(timer);
      }
    }, stepMs);
  }

  async function dismissBrokenOverlay(overlayEl, sessionKey) {
    if (sessionKey) {
      try {
        sessionStorage.setItem(sessionKey, "1");
      } catch (e) {}
    }

    if (overlayEl) {
      overlayEl.classList.add("is-closing");
      setTimeout(() => {
        overlayEl.classList.add("d-none");
        overlayEl.classList.remove("is-closing");
      }, 220);
    }

    try {
      await fetch("/api/streak/dismiss-broken", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
    } catch (err) {
      console.warn("Failed to persist streak_broken_alert dismissal:", err);
    }
  }

  function initBrokenOverlay(cfg) {
    if (!cfg || !cfg.streakBroken || !cfg.previousStreak) return;

    const overlayEl = document.getElementById("streakBrokenOverlay");
    const dropNumEl = document.getElementById("streakBrokenDropNumber");
    const dismissBtn = document.getElementById("startFreshTodayBtn");
    if (!overlayEl) return;

    const sessionKey = `smartclass_broken_shown_${cfg.userId}_${cfg.lastActivityDate || "reset"}`;
    let alreadyPlayedInTab = false;
    try {
      alreadyPlayedInTab = sessionStorage.getItem(sessionKey) === "1";
    } catch (e) {
      alreadyPlayedInTab = false;
    }

    if (alreadyPlayedInTab) {
      dismissBrokenOverlay(null, null);
      return;
    }

    overlayEl.classList.remove("d-none");
    setTimeout(() => {
      animateDropCounter(dropNumEl, cfg.previousStreak, cfg.displayStreak || 0);
    }, 350);

    try {
      sessionStorage.setItem(sessionKey, "1");
    } catch (e) {}

    if (dismissBtn) {
      dismissBtn.addEventListener("click", function () {
        dismissBrokenOverlay(overlayEl, sessionKey);
      });
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    const cfg = readStreakConfig();
    if (!cfg) return;
    applyIncrementPopIfNeeded(cfg);
    initBrokenOverlay(cfg);
  });
})();
