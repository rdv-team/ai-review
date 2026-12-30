(function changesActionMain(root) {
  "use strict";

  function canOpenChanges(status, mode = "local") {
    return Boolean((mode === "local" || mode === "remote") && status && typeof status.jobId === "string" && status.jobId.trim()
      && Array.isArray(status.availableActions) && status.availableActions.includes("view_changes"));
  }

  async function openJobPage(page, apiClient, jobId, button, feedbackFn, options = {}) {
    if (!apiClient || !jobId || !button || button.disabled) {
      return false;
    }
    const showFeedback = feedbackFn || root.RdvUiFeedback.flashButtonFeedback;
    button.disabled = true;
    try {
      await apiClient.assertCurrent();
      if (options.current && !options.current()) return false;
      if (options.current && button.hidden) {
        button.disabled = false;
        return false;
      }
      const path = root.RdvArtifactPageUtils.buildArtifactPagePath(
        page, jobId, options.issueKey, apiClient.connection
      );
      await root.chrome.tabs.create(root.RdvArtifactPageUtils.buildTabCreateOptions({
        url: root.chrome.runtime.getURL(path), openerTabId: options.openerTabId, background: options.background
      }));
      if (options.current && !options.current()) return true;
      showFeedback(button, { success: true, successLabel: options.successLabel || "✓" });
      if (options.onSuccess) options.onSuccess();
      return true;
    } catch (error) {
      if (options.current && !options.current()) return false;
      showFeedback(button, { success: false, failLabel: options.failLabel || "×" });
      if (options.onError) options.onError(error);
      return false;
    }
  }

  const openChanges = (...args) => openJobPage("changes.html", ...args);
  const openAgentLog = (...args) => openJobPage("agent-log.html", ...args);
  const api = { canOpenChanges, openChanges, openAgentLog };
  root.RdvChangesAction = api;
  if (typeof module !== "undefined") module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : window);
