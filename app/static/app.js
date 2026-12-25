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
  // Leave headroom over the server's provider timeout so the browser does not
  // abort a panel before the backend answers.
  const REQUEST_TIMEOUT_MS = 65000;
  // Coming back after this long means the cache is older than the user's
  // patience, so the return refresh reads the providers instead of the cache.
  const LIVE_AFTER_AWAY_MS = 30000;

  const panelUrl = dashboard.dataset.panelUrl;
  const panelGroups = [];
  for (const element of dashboard.querySelectorAll("[data-panel]")) {
    const name = element.dataset.panel;
    let group = panelGroups.find((candidate) => candidate.name === name);
    if (!group) {
      group = { name, elements: [] };
      panelGroups.push(group);
    }
    group.elements.push(element);
  }
  const creditGroup = panelGroups.find((group) => group.name === "credit");
  const creditPanel = creditGroup?.elements[0];
  const refreshButton = document.querySelector("[data-refresh]");
  const refreshLabel = refreshButton?.querySelector(".refresh-label");

  const CREDIT_STORAGE_KEY = "vitals.credit-provider";
  const creditOptions = (dashboard.dataset.creditProviders || "")
    .split(",")
    .map((value) => value.trim())
    .filter(Boolean);
  const defaultCreditProvider = creditOptions.includes(
    dashboard.dataset.creditProviderDefault
  )
    ? dashboard.dataset.creditProviderDefault
    : creditOptions[0] || "";
  let creditProvider = defaultCreditProvider;
  let creditTargetProvider = defaultCreditProvider;
  let creditRequestSeq = 0;
  let creditSwitchSeq = 0;
  let creditSwitching = false;

  const LABELS = {
    idle: "به‌روزرسانی",
    loading: "به‌روزرسانی…",
    success: "به‌روزرسانی شد",
    error: "ناموفق",
  };

  const PANEL_NAMES = {
    go: "OpenCode Go",
    chatgpt: "ChatGPT",
    farsirouter: "فارسی روتر",
    credit: "کارت اعتبار",
    system: "تاریخ و وضعیت ماشین",
  };

  let busy = false;
  let pendingManual = false;
  let lastFetch = Date.now();
  let latestCredit = null;
  let resetTimer;

  function setCreditProvider(value) {
    if (!creditOptions.includes(value)) {
      return false;
    }
    creditProvider = value;
    creditTargetProvider = value;
    const select = dashboard.querySelector("[data-credit-provider]");
    if (select && select.value !== value) {
      select.value = value;
    }
    return true;
  }

  function readSavedCreditProvider() {
    try {
      const saved = window.localStorage.getItem(CREDIT_STORAGE_KEY);
      if (saved && creditOptions.includes(saved)) {
        return saved;
      }
    } catch (error) {
      // Storage can be unavailable; the server default still works.
    }
    return defaultCreditProvider;
  }

  function saveCreditProvider(value) {
    try {
      window.localStorage.setItem(CREDIT_STORAGE_KEY, value);
    } catch (error) {
      // Keep the selection for this visit even when storage is unavailable.
    }
  }

  function resetHeaderTimestamp() {
    latestCredit = null;
    const target = document.querySelector("[data-updated-label]");
    if (target) {
      target.textContent = "—";
    }
  }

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

  async function loadGroup(group, live, force = false) {
    const { name, elements } = group;
    const isCredit = group === creditGroup;
    if (isCredit && !force && creditSwitching) {
      return {
        name,
        ok: true,
        liveFailed: false,
        deferred: true,
        applied: false,
      };
    }
    const requestSeq = isCredit ? ++creditRequestSeq : 0;
    const requestedProvider = isCredit ? creditTargetProvider : null;
    let dimmed = false;
    const dimTimer = window.setTimeout(() => {
      dimmed = true;
      for (const panel of elements) {
        panel.classList.add("is-working");
        panel.setAttribute("aria-busy", "true");
      }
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
      if (isCredit && requestedProvider) {
        target.searchParams.set("provider", requestedProvider);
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
      // A group can hold more than one panel slot (the date strip and the
      // system cards), each matched to its own body in the single response.
      const bodies = Array.from(parsed.querySelectorAll("[data-panel-body]"));
      const targets = elements.map((panel) => {
        const part = panel.dataset.panelPart || "";
        const body = bodies.find(
          (candidate) => (candidate.dataset.panelPart || "") === part
        );
        return body ? { panel, body } : null;
      });
      if (targets.some((entry) => entry === null)) {
        throw new Error("missing panel body");
      }
      if (
        isCredit &&
        (requestSeq !== creditRequestSeq ||
          requestedProvider !== creditTargetProvider)
      ) {
        return {
          name,
          ok: true,
          liveFailed: false,
          superseded: true,
          applied: false,
        };
      }
      // Do not close the provider dropdown if an automatic poll lands while it
      // is open; a user's provider switch passes force and swaps immediately.
      if (
        isCredit &&
        !force &&
        document.activeElement?.closest?.("[data-credit-provider]")
      ) {
        return { name, ok: true, liveFailed: false, deferred: true, applied: false };
      }
      const focusedSelect = isCredit
        ? document.activeElement?.closest?.("[data-credit-provider]")
        : null;
      let liveFailed = false;
      for (const { panel, body } of targets) {
        const imported = document.importNode(body, true);
        const currentBody = panel.querySelector("[data-panel-body]");
        if (currentBody) {
          currentBody.replaceWith(imported);
        } else {
          panel.replaceChildren(imported);
        }
        if (imported.dataset.liveFailed === "1") {
          liveFailed = true;
        }
        updateHeaderTimestamp(imported);
      }
      if (focusedSelect) {
        dashboard
          .querySelector("[data-credit-provider]")
          ?.focus({ preventScroll: true });
      }
      return {
        name,
        ok: true,
        liveFailed,
        applied: true,
      };
    } catch (error) {
      if (
        isCredit &&
        (requestSeq !== creditRequestSeq ||
          requestedProvider !== creditTargetProvider)
      ) {
        return {
          name,
          ok: true,
          liveFailed: false,
          superseded: true,
          applied: false,
        };
      }
      for (const panel of elements) {
        markFailure(panel);
      }
      return { name, ok: false, liveFailed: false, applied: false };
    } finally {
      window.clearTimeout(dimTimer);
      window.clearTimeout(timeoutTimer);
      if (dimmed) {
        for (const panel of elements) {
          panel.classList.remove("is-working");
        }
      }
      for (const panel of elements) {
        panel.removeAttribute("aria-busy");
      }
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
      panelGroups.map((group) => loadGroup(group, live))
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

  async function switchCreditProvider(next, previous) {
    const switchId = ++creditSwitchSeq;
    creditSwitching = true;
    creditPanel.classList.add("is-switching");
    creditPanel.setAttribute("aria-busy", "true");
    const result = await loadGroup(creditGroup, false, true);
    if (switchId !== creditSwitchSeq) {
      return;
    }
    creditSwitching = false;
    creditPanel.classList.remove("is-switching");
    creditPanel.removeAttribute("aria-busy");
    if (creditTargetProvider !== next) {
      return;
    }
    if (result.applied) {
      creditProvider = next;
      saveCreditProvider(next);
      return;
    }
    creditTargetProvider = previous;
    const select = dashboard.querySelector("[data-credit-provider]");
    if (select) {
      select.value = previous;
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

  if (creditOptions.length) {
    setCreditProvider(readSavedCreditProvider());
  }

  dashboard.addEventListener("change", (event) => {
    const select = event.target.closest?.("[data-credit-provider]");
    if (!select) {
      return;
    }
    const next = select.value;
    const previous = creditProvider;
    if (!creditOptions.includes(next)) {
      select.value = creditTargetProvider;
      return;
    }
    if (next === creditProvider && !creditSwitching) {
      return;
    }
    if (creditSwitching && next === creditTargetProvider) {
      return;
    }
    creditTargetProvider = next;
    resetHeaderTimestamp();
    void switchCreditProvider(next, previous);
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
