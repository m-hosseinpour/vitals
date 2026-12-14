(() => {
  "use strict";

  const dashboard = document.getElementById("dashboard");
  if (!dashboard) {
    return;
  }

  const INTERVAL_MS = 30000;
  const CHECK_MS = 5000;
  // A warm-cache panel answers in milliseconds; dimming it for that long every
  // thirty seconds would be worse than showing nothing.
  const LOADING_DELAY_MS = 250;
  // Give up on a panel that never settles, or it would stay dimmed and swallow
  // the rest of the cycle without a trace.
  const REQUEST_TIMEOUT_MS = 30000;
  // Coming back after this long means the cache is older than the user's
  // patience, so the return refresh reads the providers instead of the cache.
  const LIVE_AFTER_AWAY_MS = 30000;

  const panelUrl = dashboard.dataset.panelUrl;
  const panels = Array.from(dashboard.querySelectorAll("[data-panel]"));
  const refreshButton = document.querySelector("[data-refresh]");
  const refreshLabel = refreshButton?.querySelector(".refresh-label");

  const LABELS = {
    idle: "به‌روزرسانی",
    loading: "به‌روزرسانی…",
    success: "به‌روزرسانی شد",
    error: "ناموفق",
  };

  const PANEL_NAMES = {
    go: "OpenCode Go",
    chatgpt: "ChatGPT",
    avalai: "AvalAI",
    credit: "کارت اعتبار",
    system: "وضعیت ماشین",
  };

  let busy = false;
  let pendingManual = false;
  let lastFetch = Date.now();
  let latestCredit = null;
  let resetTimer;

  function setButtonState(state, message = "") {
    if (!refreshButton || !refreshLabel) {
      return;
    }
    clearTimeout(resetTimer);
    refreshButton.classList.toggle("is-loading", state === "loading");
    refreshButton.classList.toggle("is-success", state === "success");
    refreshButton.classList.toggle("is-error", state === "error");
    refreshLabel.textContent = LABELS[state];
    if (state === "loading") {
      refreshButton.setAttribute("aria-busy", "true");
    } else {
      refreshButton.removeAttribute("aria-busy");
    }
    if (state === "error" && message) {
      refreshButton.title = message;
    } else {
      refreshButton.removeAttribute("title");
    }
    if (state === "success") {
      resetTimer = window.setTimeout(() => setButtonState("idle"), 2000);
    } else if (state === "error") {
      resetTimer = window.setTimeout(() => setButtonState("idle"), 4000);
    }
  }

  // The header reports the newest successful read among the panels that carry a
  // timestamp (the credit cards). Panels refresh independently, so every arrival
  // is compared with the newest one seen so far.
  function updateHeaderTimestamp(body) {
    const iso = body.dataset.updatedAt;
    if (!iso) {
      return;
    }
    if (latestCredit !== null && iso < latestCredit.iso) {
      return;
    }
    latestCredit = {
      iso,
      ago: body.dataset.updatedAgo || "—",
      clock: body.dataset.updatedClock || "—",
    };
    const target = document.querySelector("[data-updated-label]");
    if (!target) {
      return;
    }
    target.textContent =
      latestCredit.clock === "—"
        ? latestCredit.ago
        : `${latestCredit.ago} (${latestCredit.clock})`;
  }

  // A panel that has never loaded keeps its placeholders and says so; a panel
  // that already shows numbers gets an in-place notice, because the button's
  // message resets and an old number with no marker would look fresh.
  function markFailure(panel) {
    panel.removeAttribute("aria-busy");
    const body = panel.querySelector("[data-panel-body]");
    const skeleton = panel.querySelector(".panel-skeleton");
    if (skeleton) {
      skeleton.removeAttribute("aria-hidden");
      const error = skeleton.querySelector(".skeleton-error");
      if (error) {
        error.hidden = false;
      }
      return;
    }
    if (!body || body.querySelector(".panel-stale")) {
      return;
    }
    const notice = document.createElement("p");
    notice.className = "panel-stale";
    notice.setAttribute("role", "status");
    notice.textContent =
      "به‌روزرسانی این بخش ناموفق بود؛ اعداد قبلی نمایش داده می‌شوند.";
    body.append(notice);
  }

  async function loadPanel(panel, live) {
    const name = panel.dataset.panel;
    let dimmed = false;
    const dimTimer = window.setTimeout(() => {
      dimmed = true;
      panel.classList.add("is-working");
      panel.setAttribute("aria-busy", "true");
    }, LOADING_DELAY_MS);
    const controller = new AbortController();
    const timeoutTimer = window.setTimeout(
      () => controller.abort(),
      REQUEST_TIMEOUT_MS
    );
    try {
      const target = new URL(`${panelUrl}/${name}`, window.location.href);
      // A press and a return after a long absence ask the server to read the
      // provider now, past its cache and error backoff.
      if (live) {
        target.searchParams.set("live", "1");
      }
      const response = await fetch(target, {
        headers: { Accept: "text/html" },
        credentials: "same-origin",
        cache: "no-store",
        signal: controller.signal,
      });
      if (response.status === 401) {
        window.location.assign("/login");
        return { name, ok: false, liveFailed: false, unauthenticated: true };
      }
      if (!response.ok) {
        throw new Error("HTTP " + response.status);
      }
      const html = await response.text();
      const parsed = new DOMParser().parseFromString(html, "text/html");
      const next = parsed.querySelector("[data-panel-body]");
      if (!next) {
        throw new Error("missing panel body");
      }
      const imported = document.importNode(next, true);
      panel.replaceChildren(imported);
      updateHeaderTimestamp(imported);
      return {
        name,
        ok: true,
        liveFailed: imported.dataset.liveFailed === "1",
      };
    } catch (error) {
      markFailure(panel);
      return { name, ok: false, liveFailed: false };
    } finally {
      window.clearTimeout(dimTimer);
      window.clearTimeout(timeoutTimer);
      if (dimmed) {
        panel.classList.remove("is-working");
      }
      panel.removeAttribute("aria-busy");
    }
  }

  function failureMessage(failures) {
    const names = failures
      .map((failure) => PANEL_NAMES[failure.name] || failure.name)
      .join("، ");
    return `دریافت ${names} ممکن نشد؛ بخش‌های لودشده اعداد قبلی را نگه می‌دارند.`;
  }

  async function refresh(live, manual) {
    if (document.hidden) {
      return;
    }
    if (busy) {
      // A cycle is already in flight. Dropping the press would silently skip the
      // live provider read, so queue it to run as soon as the cycle finishes.
      if (manual) {
        pendingManual = true;
      }
      return;
    }
    busy = true;
    // Stamped at the start, not the end: otherwise every poll would push the
    // next one out by its own duration and the cadence would drift past 30s.
    lastFetch = Date.now();

    let loading = false;
    const showLoading = () => {
      if (loading) {
        return;
      }
      loading = true;
      setButtonState("loading");
    };
    let loadingTimer;
    if (manual) {
      showLoading();
    } else {
      loadingTimer = window.setTimeout(showLoading, LOADING_DELAY_MS);
    }

    const results = await Promise.all(
      panels.map((panel) => loadPanel(panel, live))
    );
    window.clearTimeout(loadingTimer);
    busy = false;

    if (results.some((result) => result.unauthenticated)) {
      pendingManual = false;
      return;
    }

    const failures = results.filter(
      (result) => !result.ok || result.liveFailed
    );
    if (failures.length) {
      // A 200 can still mean the provider read failed and the server kept the
      // last good numbers, so `liveFailed` counts as a failure here too.
      setButtonState("error", failureMessage(failures));
    } else if (manual) {
      setButtonState("success");
    } else if (loading) {
      setButtonState("idle");
    }

    if (pendingManual) {
      pendingManual = false;
      refresh(true, true);
    }
  }

  document.addEventListener("click", (event) => {
    const trigger = event.target.closest("[data-refresh]");
    if (!trigger) {
      return;
    }
    event.preventDefault();
    refresh(true, true);
  });

  window.setInterval(() => {
    if (document.hidden) {
      return;
    }
    if (Date.now() - lastFetch >= INTERVAL_MS) {
      refresh(false, false);
    }
  }, CHECK_MS);

  // A hidden tab neither polls nor receives updates; it may sit for hours.
  // Refresh the moment it comes back, rather than making the user wait for the
  // next interval tick, and skip that tick because lastFetch was just stamped.
  // After a long absence the cached numbers are what the user came back to
  // avoid, so that return reads the providers live instead.
  let hiddenAt = document.hidden ? Date.now() : null;
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      hiddenAt = Date.now();
      return;
    }
    const away = hiddenAt === null ? 0 : Date.now() - hiddenAt;
    hiddenAt = null;
    refresh(away >= LIVE_AFTER_AWAY_MS, false);
  });

  // The window can lose focus to another application while this tab stays
  // visible, and visibilitychange never fires for that. Require the blur so a
  // stray focus event — a new tab is focused on load, for instance — does not
  // fetch a page that was just loaded; a real return is always the pair.
  let blurredAt = null;
  window.addEventListener("blur", () => {
    blurredAt = Date.now();
  });
  window.addEventListener("focus", () => {
    if (blurredAt === null) {
      return;
    }
    const away = Date.now() - blurredAt;
    blurredAt = null;
    if (!document.hidden) {
      refresh(away >= LIVE_AFTER_AWAY_MS, false);
    }
  });

  refresh(false, false);
})();
