"use strict";

const positiveForm = document.querySelector("[data-positive-form]");
const positiveDialog = document.querySelector("#positive-dialog");
if (positiveForm && typeof positiveDialog?.showModal === "function") {
  const fallback = positiveForm.closest("details");
  const trigger = fallback.querySelector("summary");
  const outcome = positiveForm.elements.namedItem("outcome");
  const meeting = positiveForm.elements.namedItem("meeting_at");

  function updateMeetingRequirement() {
    meeting.required = outcome.value === "meeting_booked";
  }

  function openPositive() {
    fallback.open = false;
    positiveDialog.append(positiveForm);
    updateMeetingRequirement();
    positiveDialog.showModal();
    const contact = positiveForm.elements.namedItem("person_id");
    (contact.value ? outcome : contact).focus();
  }

  trigger.setAttribute("aria-haspopup", "dialog");
  trigger.setAttribute("aria-controls", positiveDialog.id);
  trigger.addEventListener("click", (event) => {
    event.preventDefault();
    openPositive();
  });
  positiveDialog.querySelector("[data-positive-close]").addEventListener("click", () => positiveDialog.close());
  positiveDialog.addEventListener("close", () => {
    fallback.append(positiveForm);
    trigger.focus();
  });
  outcome.addEventListener("change", updateMeetingRequirement);
  if (fallback.open) {
    // Let the link's #handoff-heading navigation finish before focusing the dialog.
    window.addEventListener("pageshow", () => requestAnimationFrame(() => {
      if (fallback.open) openPositive();
    }), { once: true });
  }
}
