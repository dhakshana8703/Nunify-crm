"use strict";

if (!window.__nunifyWorkflowInit) {
  window.__nunifyWorkflowInit = true;

  const SCROLL_KEY = "nunify_scroll_restore";
  let pendingRestore = null;
  try {
    const savedRaw = sessionStorage.getItem(SCROLL_KEY);
    if (savedRaw) {
      sessionStorage.removeItem(SCROLL_KEY);
      const saved = JSON.parse(savedRaw);
      const currentUrl = window.location.pathname + window.location.search;
      if (saved && saved.url === currentUrl && !window.location.hash && typeof saved.y === "number") {
        pendingRestore = saved.y;
      }
    }
  } catch {
    // Ignore storage failures.
  }

  let toastTimer;
  function showWorkflowToast(message, isError = false) {
    if (!message) return;
    let toast = document.querySelector("[data-workflow-toast]");
    if (!toast) {
      toast = document.createElement("div");
      toast.className = "workflow-toast";
      toast.dataset.workflowToast = "1";
      toast.setAttribute("role", "status");
      toast.setAttribute("aria-live", "polite");
      toast.addEventListener("click", () => toast.remove());
      document.body.appendChild(toast);
    }
    toast.textContent = message;
    toast.classList.toggle("is-error", isError);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.remove(), isError ? 6500 : 4000);
  }

  if (pendingRestore !== null) {
    requestAnimationFrame(() => {
      window.scrollTo({ top: pendingRestore, behavior: "instant" });
      if (pendingRestore > 120) {
        const notices = [...document.querySelectorAll(".workflow-notice")].filter(
          (el) => !el.textContent.includes("Positive handoffs awaiting HubSpot"),
        );
        const notice = notices[notices.length - 1];
        if (notice) showWorkflowToast(notice.textContent.trim(), notice.classList.contains("is-error"));
      }
    });
  }

  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || event.defaultPrevented) return;
    const submitter = event.submitter;
    const method = (submitter?.getAttribute("formmethod") || form.getAttribute("method") || "get").toLowerCase();
    const action = submitter?.getAttribute("formaction") || form.action;
    if (method !== "post") return;

    const isAssignmentAction = form.hasAttribute("data-assignment-action") && !submitter?.hasAttribute("formaction");
    if (!isAssignmentAction) {
      if (!/\/(login|logout)(\?|$)/.test(action) && !submitter?.hasAttribute("formaction")) {
        try {
          sessionStorage.setItem(SCROLL_KEY, JSON.stringify({
            url: window.location.pathname + window.location.search,
            y: window.scrollY,
          }));
        } catch {
          // Ignore storage failures.
        }
      }
      return;
    }

    const results = document.querySelector("[data-assignment-results]");
    if (!results) return;
    event.preventDefault();

    const scrollY = window.scrollY;
    const targetAccountId = form.dataset.accountId || "";
    const originalText = submitter ? submitter.textContent : "";
    if (submitter) {
      submitter.disabled = true;
      submitter.textContent = "Saving…";
    }
    try {
      const data = new FormData(form);
      if (submitter && submitter.name) data.append(submitter.name, submitter.value);
      const response = await fetch(action, { method: "POST", body: data, credentials: "same-origin" });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const updatedResults = page.querySelector("[data-assignment-results]");
      const updatedCount = page.querySelector("[data-assignment-count]");
      const updatedHeading = page.getElementById("assignments-heading");
      if (!updatedResults || !updatedCount || !updatedHeading) {
        form.removeAttribute("data-assignment-action");
        form.submit();
        return;
      }

      const notices = [...page.querySelectorAll(".workflow-notice")].filter(
        (el) => !el.textContent.includes("Positive handoffs awaiting HubSpot"),
      );
      const notice = notices[notices.length - 1];
      const count = document.querySelector("[data-assignment-count]");
      const heading = document.getElementById("assignments-heading");
      const workload = document.querySelector("[data-assignment-workload]");
      const updatedWorkload = page.querySelector("[data-assignment-workload]");

      results.replaceChildren(...updatedResults.childNodes);
      if (count) count.textContent = updatedCount.textContent;
      if (heading) heading.textContent = updatedHeading.textContent;
      if (workload && updatedWorkload) workload.replaceChildren(...updatedWorkload.childNodes);

      window.scrollTo({ top: scrollY, behavior: "instant" });
      const focusTarget = (targetAccountId && results.querySelector(`[data-account-id="${CSS.escape(targetAccountId)}"] a`))
        || results.querySelector(".assignment-result a")
        || heading;
      focusTarget?.focus({ preventScroll: true });

      if (notice) {
        showWorkflowToast(notice.textContent.trim(), notice.classList.contains("is-error"));
      } else {
        showWorkflowToast("Assignment updated.");
      }
    } catch {
      if (submitter) {
        submitter.disabled = false;
        submitter.textContent = originalText;
      }
      showWorkflowToast("Could not save assignment. Please try again.", true);
    }
  });

function initializeActivityForm(form) {
  const channel = form.querySelector("[data-activity-channel]");
  const groups = form.querySelectorAll("[data-channel]");

  function showChannelOutcomes() {
    for (const group of groups) {
      const inactive = group.dataset.channel !== channel.value;
      group.disabled = group.hidden = inactive;
      if (inactive) {
        for (const option of group.querySelectorAll("[name=outcome]")) option.checked = false;
      }
    }
  }

  channel.addEventListener("change", showChannelOutcomes);
  showChannelOutcomes();

  const tomorrow = form.elements.namedItem("due_tomorrow");
  if (tomorrow) {
    const dueDate = form.elements.namedItem("due_on");
    function updateDueDate() {
      dueDate.disabled = tomorrow.checked;
    }
    tomorrow.addEventListener("change", updateDueDate);
    updateDueDate();
  }
}

for (const form of document.querySelectorAll("[data-activity-form]")) {
  initializeActivityForm(form);
}

const activityDialog = document.querySelector("[data-activity-dialog]");
if (activityDialog && typeof activityDialog.showModal === "function") {
  const content = activityDialog.querySelector("[data-activity-dialog-body]");
  const localForm = content.querySelector("[data-activity-form]");
  let pendingActivity;
  let activityTrigger;

  function revealActivity(trigger, form) {
    activityTrigger = trigger;
    activityDialog.showModal();
    const outcome = form.querySelector("[data-channel]:not([hidden]) input[name=outcome]");
    outcome?.focus();
  }

  activityDialog.querySelector("[data-activity-close]").addEventListener("click", () => activityDialog.close());
  activityDialog.addEventListener("close", () => activityTrigger?.focus());

  for (const trigger of document.querySelectorAll("[data-activity-open]")) {
    trigger.addEventListener("click", async (event) => {
      if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (localForm) {
        revealActivity(trigger, localForm);
        return;
      }
      pendingActivity?.abort();
      const load = new AbortController();
      pendingActivity = load;
      const url = new URL(trigger.href);
      url.searchParams.set("dialog", "1");
      try {
        const response = await fetch(url, { signal: load.signal, redirect: "error" });
        if (!response.ok) throw new Error("Could not load the activity form.");
        const fragment = new DOMParser().parseFromString(await response.text(), "text/html");
        const form = fragment.querySelector("[data-activity-form]");
        if (!form) throw new Error("Missing the activity form.");
        if (load.signal.aborted) return;
        content.replaceChildren(form);
        activityDialog.querySelector("[data-activity-company]").textContent = form.dataset.accountName;
        initializeActivityForm(form);
        revealActivity(trigger, form);
      } catch {
        if (!load.signal.aborted) window.location.assign(trigger.href);
      }
    });
  }

  if (localForm && window.location.hash === "#log-activity-heading") {
    revealActivity(document.querySelector("[data-activity-open]"), localForm);
  }
}

const assignmentFilters = document.querySelector("[data-assignment-filters]");
if (assignmentFilters) {
  const company = assignmentFilters.elements.namedItem("company");
  const results = document.querySelector("[data-assignment-results]");
  const count = document.querySelector("[data-assignment-count]");
  const heading = document.getElementById("assignments-heading");
  let pending;

  assignmentFilters.addEventListener("change", refreshResults);

  async function refreshResults() {
    pending?.abort();
    count.textContent = "Updating results…";
    results.inert = true;
    results.setAttribute("aria-busy", "true");
    const url = new URL(assignmentFilters.action);
    const filters = new FormData(assignmentFilters);
    for (const [name, value] of filters) {
      if (value !== "" && name !== "page") url.searchParams.append(name, value);
    }
    const request = new AbortController();
    pending = request;
    try {
      const response = await fetch(url, { signal: request.signal, redirect: "error" });
      if (!response.ok) throw new Error("Could not load assignments");
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const updatedFilters = page.querySelector("[data-assignment-filters]");
      const updatedResults = page.querySelector("[data-assignment-results]");
      const updatedCount = page.querySelector("[data-assignment-count]");
      const updatedHeading = page.getElementById("assignments-heading");
      if (!updatedFilters || !updatedResults || !updatedCount || !updatedHeading) throw new Error("Missing assignment results");
      if (request.signal.aborted) return;

      for (const select of assignmentFilters.querySelectorAll("select")) {
        const updatedSelect = updatedFilters.elements.namedItem(select.name);
        if (!updatedSelect) continue;
        const value = updatedSelect.value;
        if (select.innerHTML !== updatedSelect.innerHTML) {
          select.replaceChildren(...updatedSelect.childNodes);
        }
        select.value = value;
      }
      if (company.value) url.searchParams.set("company", company.value);
      else url.searchParams.delete("company");
      results.replaceChildren(...updatedResults.childNodes);
      results.hidden = false;
      heading.textContent = updatedHeading.textContent;
      count.textContent = updatedCount.textContent;
      window.history.replaceState(window.history.state, "", url);
    } catch {
      if (!request.signal.aborted) {
        results.hidden = true;
        count.textContent = "Could not update results. Use Apply to retry.";
      }
    } finally {
      if (!request.signal.aborted) {
        results.inert = false;
        results.removeAttribute("aria-busy");
      }
    }
  }
}

const sourceRun = document.querySelector("[data-source-run-status]");
if (sourceRun) {
  const notice = sourceRun.querySelector("[role=status]");
  const originalNotice = notice.innerHTML;

  async function checkSourceRun() {
    if (!document.hidden) {
      try {
        const response = await fetch(sourceRun.dataset.sourceRunStatus, {
          redirect: "error",
          signal: AbortSignal.timeout(8000),
        });
        if (!response.ok) throw new Error("Could not check the source run");
        const { state, attempts } = await response.json();
        const changed = state !== sourceRun.dataset.state || String(attempts) !== sourceRun.dataset.attempts;
        if (changed) {
          const readingRecords = document.querySelector("[data-source-run-records] details[open]");
          const editingFilters = document.querySelector("[data-source-run-filters]:focus-within");
          if (!readingRecords && !editingFilters) {
            window.location.reload();
            return;
          }
          notice.textContent = "Run status changed. Refresh status to see the update.";
        } else if (notice.innerHTML !== originalNotice) {
          notice.innerHTML = originalNotice;
        }
      } catch {
        notice.textContent = "Could not check the run automatically. Use Refresh status to try again.";
      }
    }
    setTimeout(checkSourceRun, 3000);
  }

  setTimeout(checkSourceRun, 3000);
}
}
