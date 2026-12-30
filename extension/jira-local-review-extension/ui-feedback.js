(function uiFeedbackMain(root) {
  "use strict";

  const ACTION_FEEDBACK_MS = 1500;

  function resetButtonFeedback(button) {
    if (button._actionFeedbackTimer) {
      clearTimeout(button._actionFeedbackTimer);
      button._actionFeedbackTimer = null;
      button.textContent = button.dataset.defaultLabel;
      button.classList.remove("action-done", "action-failed");
    }
    button.disabled = false;
  }

  function flashButtonFeedback(button, options) {
    const success = Boolean(options && options.success);
    const successLabel = (options && options.successLabel) || "Готово";
    const failLabel = (options && options.failLabel) || "Не удалось";
    const ms = (options && options.ms) || ACTION_FEEDBACK_MS;

    if (!button._actionFeedbackTimer) {
      button.dataset.defaultLabel = button.textContent;
    } else {
      clearTimeout(button._actionFeedbackTimer);
    }
    button.disabled = true;
    button.classList.remove("action-done", "action-failed");
    button.classList.add(success ? "action-done" : "action-failed");
    button.textContent = success ? successLabel : failLabel;
    button._actionFeedbackTimer = setTimeout(() => resetButtonFeedback(button), ms);
  }

  const api = { flashButtonFeedback, resetButtonFeedback, ACTION_FEEDBACK_MS };
  root.RdvUiFeedback = api;

  if (typeof module !== "undefined") {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
