/* global chrome, RdvArtifactPageUtils, RdvLocalReviewApi */
document.addEventListener("DOMContentLoaded", function init() {
  "use strict";
  const jobId = RdvArtifactPageUtils.jobIdFromLocation(location);
  const connection = RdvLocalReviewApi.pageConnection(location);
  const storage = chrome.storage.local;
  const issue = document.getElementById("issue");
  const refresh = document.getElementById("refresh");
  const message = document.getElementById("message");
  const content = document.getElementById("content");

  function showIssue(key) {
    issue.textContent = key;
    issue.hidden = !key;
    document.title = `[${key || jobId}] Ход выполнения · RDV AIR`;
  }

  async function load() {
    refresh.disabled = true;
    try {
      const { api } = await RdvLocalReviewApi.LocalReviewApi.connect(storage, connection);
      const log = await api.getAgentLog(jobId);
      if (log.jobId !== jobId || typeof log.content !== "string") {
        throw new Error("Сервис вернул некорректный журнал.");
      }
      showIssue(log.issueKey);
      const position = content.scrollTop;
      content.textContent = log.content;
      content.hidden = !log.content;
      content.scrollTop = position;
      message.textContent = log.content ? "" : "В журнале пока нет записей.";
      message.hidden = Boolean(log.content);
    } catch (error) {
      if (RdvLocalReviewApi.accessLost(error) || error.code === "stale_connection") {
        content.textContent = "";
        content.hidden = true;
      }
      message.textContent = error.message || "Не удалось загрузить журнал.";
      message.hidden = false;
    } finally {
      refresh.disabled = false;
    }
  }

  if (!jobId) {
    message.textContent = "Не указано задание.";
    return;
  }
  showIssue(RdvArtifactPageUtils.issueKeyFromLocation(location));
  refresh.addEventListener("click", load);
  return load();
});
