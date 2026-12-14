(() => {
  "use strict";

  const dashboard = document.getElementById("dashboard");
  if (!dashboard) {
    return;
  }

  const INTERVAL_MS = 30000;
  const CHECK_MS = 5000;
  // A warm-cache poll answers in milliseconds; dimming the whole page for that
  // long every thirty seconds would be worse than showing nothing.
  const LOADING_DELAY_MS = 250;
  // Give up on a request that never settles, or it would keep `busy` set and
  // swallow every later refresh without a trace.
  const REQUEST_TIMEOUT_MS = 30000;
  // Coming back after this long means the cache is older than the user's
  // patience, so the return refresh reads the providers instead of the cache.
  const LIVE_AFTER_AWAY_MS = 30000;
  const refreshPath = dashboard.dataset.refreshUrl;
  const refreshButton = document.querySelector("[data-refresh]");
  const refreshLabel = refreshButton?.querySelector(".refresh-label");

  const LABELS = {
    idle: "به‌روزرسانی",
    loading: "به‌روزرسانی…",
    success: "به‌روزرسانی شد",
    error: "ناموفق",
  };

  let busy = false;
  let pendingManual = false;
  let lastFetch = Date.now();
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

  function updateHeaderTimestamp(container) {
    const target = document.querySelector("[data-updated-label]");
    if (!target) {
      return;
    }
    const ago = container?.dataset.updatedAgo || "—";
    const clock = container?.dataset.updatedClock || "—";
    target.textContent = clock === "—" ? ago : `${ago} (${clock})`;
  }

  async function refresh(manual, live = manual) {
    if (document.hidden) {
      return;
    }
    if (busy) {
      // A poll is already in flight. Dropping the press would silently skip the
      // live provider read, so queue it to run as soon as the poll finishes.
      if (manual) {
        pendingManual = true;
      }
      return;
    }
    busy = true;
    // Stamped at the start, not the end: otherwise every poll would push the
    // next one out by its own duration and the cadence would drift past 30s.
    lastFetch = Date.now();

    // The dim is the only sign that a refresh is running, so the automatic one
    // shows it too: the press is not the only path that changes the numbers.
    let loading = false;
    const showLoading = () => {
      if (loading) {
        return;
      }
      loading = true;
      setButtonState("loading");
      dashboard.classList.add("is-refreshing");
      dashboard.setAttribute("aria-busy", "true");
    };
    let loadingTimer;
    if (manual) {
      showLoading();
    } else {
      loadingTimer = window.setTimeout(showLoading, LOADING_DELAY_MS);
    }

    const controller = new AbortController();
    const timeoutTimer = window.setTimeout(
      () => controller.abort(),
      REQUEST_TIMEOUT_MS
    );
    let failed = false;
    try {
      const target = new URL(refreshPath, window.location.href);
      // The between-polls refresh can live with the server's cache. A press and
      // a return after a long absence ask the server to read the provider now,
      // past its cache and error backoff.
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
        pendingManual = false;
        window.location.assign("/login");
        return;
      }
      if (!response.ok) {
        throw new Error("HTTP " + response.status);
      }
      const html = await response.text();
      const parsed = new DOMParser().parseFromString(html, "text/html");
      const next = parsed.getElementById("dashboard-content");
      const current = document.getElementById("dashboard-content");
      if (!next || !current) {
        throw new Error("missing dashboard content");
      }
      const imported = document.importNode(next, true);
      current.replaceWith(imported);
      updateHeaderTimestamp(imported);
      if (manual) {
        if (imported.dataset.liveFailed === "1") {
          // A 200 can still mean the provider read failed and the server kept the
          // last good numbers. That is not a successful live refresh.
          setButtonState(
            "error",
            "دریافت زنده ممکن نشد؛ اعداد آخرین دریافت موفق نمایش داده می‌شوند."
          );
        } else {
          setButtonState("success");
        }
      }
    } catch (error) {
      failed = true;
      setButtonState("error", "به‌روزرسانی ممکن نشد؛ اعداد قبلی نمایش داده می‌شوند.");
    } finally {
      window.clearTimeout(loadingTimer);
      window.clearTimeout(timeoutTimer);
      busy = false;
      if (loading) {
        dashboard.classList.remove("is-refreshing");
        dashboard.removeAttribute("aria-busy");
        // The auto poll has no "updated" flash, but a failure keeps its colour
        // for a few seconds instead of vanishing the moment the summary ends.
        // A manual run keeps the success or error state it just set.
        if (!manual && !failed) {
          setButtonState("idle");
        }
      }
      if (pendingManual) {
        pendingManual = false;
        refresh(true);
      }
    }
  }

  document.addEventListener("click", (event) => {
    const trigger = event.target.closest("[data-refresh]");
    if (!trigger) {
      return;
    }
    event.preventDefault();
    refresh(true);
  });

  window.setInterval(() => {
    if (document.hidden) {
      return;
    }
    if (Date.now() - lastFetch >= INTERVAL_MS) {
      refresh(false);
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
    refresh(false, away >= LIVE_AFTER_AWAY_MS);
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
      refresh(false, away >= LIVE_AFTER_AWAY_MS);
    }
  });
})();
