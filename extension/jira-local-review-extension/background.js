/* global chrome, importScripts */
if (typeof importScripts === "function") {
  importScripts("issue.js", "status.js", "api.js", "commit-selection-store.js");
} else if (typeof require !== "undefined") {
  globalThis.RdvIssue = require("./issue.js");
  globalThis.RdvReviewStatus = require("./status.js");
  globalThis.RdvLocalReviewApi = require("./api.js");
  globalThis.RdvCommitSelection = require("./commit-selection-store.js");
}

const ACTIVE_ALARM = "rdv-local-review-poll";
const TRUSTED_STORAGE_ACCESS = "TRUSTED_CONTEXTS";
let selectionStore;
let selectionQueue = Promise.resolve();

function selectionSource(context, config, connection) {
  const init = context.init ? { ...context.init } : null;
  if (init) delete init.mrTitle;
  return {
    issueKey: context.issueKey,
    mode: context.mode === "mr" ? "mr" : "task",
    init,
    config: { repoPath: config.repoPath, branch: config.branch, remote: config.remote },
    service: connection
  };
}

async function selectionContext(context, settings) {
  const api = new globalThis.RdvLocalReviewApi.LocalReviewApi(settings, chrome.storage.local);
  await api.checkConnection();
  const response = await api.getPrefixConfig(context.issueKey.split("-", 1)[0]);
  return selectionSource(context, response.config || {}, settings.connection);
}

async function executeSelectionCommand(message) {
  if (!selectionStore) selectionStore = globalThis.RdvCommitSelection.createStore(chrome.storage.session);
  if (message.command === "issue" || message.command === "consume") return selectionStore(message.command, message);
  const settings = await getSettings(message.connection);
  if (message.command === "restore") {
    if (message.connection !== settings.connection) throw new Error("stale_connection");
    return selectionStore("restore", {
      context: selectionSource(message.context, message.config, settings.connection),
      snapshot: message.snapshot, draftId: message.draftId, usePanelSource: message.usePanelSource
    });
  }
  if (message.command === "activate") {
    return selectionStore("activate", { context: await selectionContext(message.context, settings), draftId: message.draftId });
  }
  if (message.command !== "read" && message.command !== "apply") throw new Error("invalid_command");
  const draft = await selectionStore("read", message);
  if (draft.context.service !== settings.connection) throw new Error("stale_draft");
  const currentContext = await selectionContext(draft.context, settings);
  if (globalThis.RdvCommitSelection.identity(currentContext) !== globalThis.RdvCommitSelection.identity(draft.context)) {
    await selectionStore("activate", { context: currentContext });
    throw new Error("stale_draft");
  }
  return message.command === "read" ? draft : selectionStore("apply", message);
}

function handleSelectionCommand(message) {
  const result = selectionQueue.then(() => executeSelectionCommand(message));
  selectionQueue = result.catch(() => undefined);
  return result;
}
const ACTION_ICON_PATHS = {
  default: {
    "16": "icons/review-default-16.png",
    "32": "icons/review-default-32.png",
    "48": "icons/review-default-48.png",
    "128": "icons/review-default-128.png"
  },
  error: {
    "16": "icons/review-error-16.png",
    "32": "icons/review-error-32.png",
    "48": "icons/review-error-48.png",
    "128": "icons/review-error-128.png"
  },
  done: {
    "16": "icons/review-done-16.png",
    "32": "icons/review-done-32.png",
    "48": "icons/review-done-48.png",
    "128": "icons/review-done-128.png"
  },
  running: {
    "16": "icons/review-running-16.png",
    "32": "icons/review-running-32.png",
    "48": "icons/review-running-48.png",
    "128": "icons/review-running-128.png"
  }
};

function shouldPollStatus(status) {
  return Boolean(status && globalThis.RdvReviewStatus.isActiveStatus(status));
}

function actionIconPath(status) {
  const iconState = globalThis.RdvReviewStatus.iconState(status);
  return ACTION_ICON_PATHS[iconState] || ACTION_ICON_PATHS.default;
}

async function setActionIcon(status) {
  if (!chrome.action || typeof chrome.action.setIcon !== "function") {
    return;
  }
  await chrome.action.setIcon({ path: actionIconPath(status) });
}

async function restrictLocalStorageAccess(storageArea) {
  if (!storageArea || typeof storageArea.setAccessLevel !== "function") {
    return false;
  }
  await storageArea.setAccessLevel({ accessLevel: TRUSTED_STORAGE_ACCESS });
  return true;
}

function reportStorageAccessFailure(error, logger = console) {
  logger.error("Не удалось ограничить доступ к chrome.storage.local.", error);
  return false;
}

async function getActiveIssueStatus(changedTabId) {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const parsed = globalThis.RdvIssue.parseIssueFromUrl(tab && tab.url ? tab.url : "");
  if (!parsed.ok) {
    return null;
  }
  if (tab.id === changedTabId) {
    await handleSelectionCommand({ command: "issue", issueKey: parsed.issueKey });
  }
  const settings = await getSettings().catch(() => null);
  if (!settings) return null;
  const key = globalThis.RdvLocalReviewApi.reviewCacheKey(settings.connection, parsed.issueKey);
  const stored = await chrome.storage.session.get(key);
  return stored[key] && stored[key].status ? stored[key].status : { detailStatus: "issue_detected" };
}

async function updateActiveActionIcon(changedTabId) {
  const status = await getActiveIssueStatus(changedTabId);
  await setActionIcon(status);
}

function getSettings(expectedConnection) {
  return globalThis.RdvLocalReviewApi.getServiceSettings(chrome.storage.local, expectedConnection);
}

async function saveJiraContext(context) {
  if (!context?.issueKey) return;
  await chrome.storage.local.set({ [`issue:${context.issueKey}`]: { context } });
  await updateActiveActionIcon().catch(() => null);
}

function statusClient(settings) {
  const api = new globalThis.RdvLocalReviewApi.LocalReviewApi(settings, chrome.storage.local);
  return { api, ready: api.checkConnection() };
}

async function refreshIssueStatus(issueKey, { api, ready }) {
  let response;
  try {
    await ready;
    response = await api.getReviewByIssue(issueKey);
  } catch (error) {
    if (globalThis.RdvLocalReviewApi.accessLost(error)) {
      await globalThis.RdvLocalReviewApi.clearIssueCache(chrome.storage.session, api.connection, issueKey);
    }
    throw error;
  }
  // Keep the MR cache separate so polling cannot overwrite a discovery result.
  const key = globalThis.RdvLocalReviewApi.reviewCacheKey(api.connection, issueKey);
  await chrome.storage.session.set({ [key]: { issueKey, status: response.status } });
  return response.status;
}

if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
  void restrictLocalStorageAccess(chrome.storage.local).catch(reportStorageAccessFailure);
}

if (typeof chrome !== "undefined" && chrome.runtime && chrome.alarms) {
  chrome.runtime.onInstalled.addListener(() => {
    chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(console.error);
  });

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message && message.type === "commitSelection") {
      if (!_sender || typeof _sender.url !== "string" || !_sender.url.startsWith(chrome.runtime.getURL(""))) {
        sendResponse({ ok: false, error: "untrusted_context" });
        return false;
      }
      handleSelectionCommand(message)
        .then((draft) => sendResponse({ ok: true, draft }))
        .catch((error) => sendResponse({
          ok: false, error: error.code || error.message || "storage_unavailable", message: error.message
        }));
      return true;
    }
    if (message && message.type === "jiraContext") {
      saveJiraContext(message.context)
        .then(() => sendResponse({ ok: true }))
        .catch(() => sendResponse({ ok: false }));
      return true;
    }
    if (message && message.type === "issueStatusChanged") {
      updateActiveActionIcon().then(() => sendResponse({ ok: true })).catch(() => sendResponse({ ok: false }));
      return true;
    }
    if (message && message.type === "refreshIssueStatus") {
      getSettings(message.connection)
        .then((settings) => refreshIssueStatus(message.issueKey, statusClient(settings)))
        .finally(() => updateActiveActionIcon().catch(() => null))
        .then((status) => sendResponse({ ok: true, status }))
        .catch((error) => sendResponse({ ok: false, error: String(error.message || error) }));
      return true;
    }
    return false;
  });

  chrome.alarms.create(ACTIVE_ALARM, { periodInMinutes: 0.25 });
  chrome.alarms.onAlarm.addListener(async (alarm) => {
    if (alarm.name !== ACTIVE_ALARM) {
      return;
    }
    const settings = await getSettings().catch(() => null);
    if (!settings) return;
    const stored = await chrome.storage.session.get(null);
    const prefix = globalThis.RdvLocalReviewApi.reviewCacheKey(settings.connection, "");
    const activeIssues = Object.entries(stored)
      .filter(([key, item]) => key.startsWith(prefix) && item.issueKey && shouldPollStatus(item.status))
      .map(([, item]) => item.issueKey);
    if (activeIssues.length) {
      const client = statusClient(settings);
      await Promise.allSettled(activeIssues.map((issueKey) => refreshIssueStatus(issueKey, client)));
    }
    await updateActiveActionIcon().catch(() => null);
  });
  chrome.storage.onChanged?.addListener((changes, area) => {
    if (area === "local" && (changes.serviceUrl || changes.servicePort || changes.serviceConnectionId)) {
      void updateActiveActionIcon().catch(() => null);
    }
  });
  if (chrome.tabs) {
    chrome.tabs.onActivated.addListener(({ tabId }) => {
      updateActiveActionIcon(tabId).catch(() => null);
    });
    chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
      if (changeInfo.status === "complete" || changeInfo.url) {
        updateActiveActionIcon(changeInfo.url ? tabId : undefined).catch(() => null);
      }
    });
  }
}

if (typeof module !== "undefined") {
  module.exports = {
    ACTION_ICON_PATHS,
    TRUSTED_STORAGE_ACCESS,
    actionIconPath,
    reportStorageAccessFailure,
    restrictLocalStorageAccess,
    shouldPollStatus
  };
}
