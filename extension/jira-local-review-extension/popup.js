/* global chrome */
(function popupMain(root) {
  "use strict";

  const changesAction = root.RdvChangesAction || (typeof require !== "undefined" ? require("./changes-action.js") : null);
  const { openAgentLog, openChanges } = changesAction;
  const { bindTabButton, buildTabCreateOptions } = root.RdvArtifactPageUtils || require("./artifact-page-utils.js");
  const commitSelection = root.RdvCommitSelection || (typeof require !== "undefined" ? require("./commit-selection-store.js") : null);

  function initialReviewState() {
    return {
      deploymentMode: null,
      canStartReview: null,
      canEditProjectConfig: false,
      canViewReasoning: false,
      config: null,
      configError: "",
      status: null,
      freshness: null,
      pendingStatus: null,
      submitPending: false,
      reviewRequestPending: false,
      draftId: null,
      selectionError: null,
      reviewSourceMode: "task",
      sourceModeTouched: false,
      selectedMrKey: null,
      sourceIssueKey: null,
      sessionSource: null,
      mrDiscoveryLoadedForIssue: null,
      mrDiscoveryPending: false
    };
  }

  const state = {
    ...initialReviewState(),
    windowId: null,
    tabId: null,
    context: null,
    api: null,
    settings: null,
    refreshRevision: 0,
    instructionIssueKey: null,
    instructionSet: false,
    instructionLoading: false,
    editorPending: false,
    instructionError: null,
    instructionRequestId: 0,
    sourceChoiceRevision: 0,
    mrDiscoveryRequestId: 0
  };

  const FORCE_REVIEW_DETAIL_STATUSES = new Set(["done", "done_with_warnings", "already_done", "summary_unavailable"]);
  const SEVERITY_COUNTS = ["criticalCount", "majorCount", "minorCount"];
  const STALE_DRAFT_MESSAGE = "Граница коммитов устарела. Заново выберите источник или откройте «Редактировать» и проверьте границу.";
  const REQUIRES_JIRA_ISSUE_MESSAGE =
    "Откройте страницу задачи Jira вида https://jira-my-company.ru/browse/ABC-123, чтобы начать ревью ИИ-агентом.";
  const MR_DISCOVERY_MESSAGES = {
    "mr-discovery-loading": "Ищем открытые MR в GitLab…",
    "mr-discovery-loading-with-issue": "Ищем открытые MR для {issueKey} в GitLab…",
    "mr-discovery-empty": "Открытых MR с ключом {issueKey} в заголовке не найдено.",
    "mr-discovery-empty-no-issue": "Открытых MR по этой задаче не найдено.",
    "mr-discovery-token-missing-single": "Не задан токен GitLab ({instanceId}). Установите переменную окружения {tokenEnv} и перезапустите локальный сервис.",
    "mr-discovery-token-missing-multiple": "Не заданы токены GitLab для: {instances}. Задайте переменные окружения и перезапустите локальный сервис.",
    "mr-discovery-service-unavailable": "{message}",
    "mr-discovery-partial-header": "Список может быть неполным: не все проекты удалось опросить в GitLab.",
    "mr-discovery-all-failed": "Не удалось получить список MR из GitLab. Проверьте токены, доступ к проектам и настройки в service.json.",
    "mr-discovery-no-gitlab-remotes": "В prefix config нет репозиториев с remote на настроенные GitLab-инстансы.",
    "mr-discovery-config-missing": "Заполните prefix config, чтобы искать MR в GitLab.",
    "mr-discovery-instances-not-configured": "В service.json не настроены GitLab-инстансы.",
    "mr-discovery-remote-diagnostics-header": "Не найдены репозитории с выбранным remote «{remote}» на настроенных GitLab-инстансах.",
    "mr-discovery-remote-diagnostics-instances": "Настроенные GitLab-инстансы: {instances}",
    "mr-discovery-remote-diagnostics-repository": "Репозиторий: {repoPath}",
    "mr-discovery-remote-diagnostics-selected": "Remote «{remote}»: {outcome}",
    "mr-discovery-remote-diagnostics-alternative": "Используйте remote «{remote}» ({instanceId}/{projectPath}): {remoteUrl}",
    "mr-discovery-remote-diagnostics-inspection-error": "Не удалось проверить репозиторий: {message}"
  };
  const MR_REMOTE_REJECTION_MESSAGES = {
    missing_remote: "не найден",
    empty_remote: "URL remote пуст",
    not_gitlab_remote: "не является URL GitLab",
    unconfigured_instance: "GitLab-хост {host} не настроен",
    ambiguous_instance: "GitLab-хост совпадает с несколькими настройками",
    invalid_port: "некорректный порт в URL remote"
  };
  const MR_DISCOVERY_WARNING_MESSAGES = {
    project_access_denied: "{instanceId}/{projectPath}: нет доступа (проверьте токен и права read_api)",
    project_not_found: "{instanceId}/{projectPath}: проект не найден в GitLab",
    project_timeout: "{instanceId}/{projectPath}: таймаут запроса",
    project_rate_limited: "{instanceId}/{projectPath}: превышен лимит запросов GitLab",
    instance_unreachable: "{instanceId}: GitLab недоступен ({baseUrl})",
    project_generic: "{instanceId}/{projectPath}: {message}"
  };

  function isSupportedJiraIssueContext(context) {
    return Boolean(context && context.ok && context.issueKey && context.projectKey);
  }

  function notJiraIssueStatus() {
    return {
      detailStatus: "not_jira_issue",
      availableActions: [],
      error: {
        code: "not_jira_issue",
        message: REQUIRES_JIRA_ISSUE_MESSAGE
      }
    };
  }

  const $ = (id) => document.getElementById(id);

  function hasText(value) {
    return typeof value === "string" && value.trim().length > 0;
  }

  function formatTemplate(template, params) {
    const values = params || {};
    return String(template || "").replace(/\{([A-Za-z0-9_]+)\}/g, (_match, key) => {
      const value = values[key];
      return value === undefined || value === null ? "" : String(value);
    });
  }

  function warningText(warning) {
    if (typeof warning === "string") {
      return warning.trim();
    }
    if (!warning || typeof warning !== "object") {
      return "";
    }
    return [warning.code, warning.message].filter(hasText).join(": ").trim();
  }

  function renderableWarnings(status) {
    const warnings = Array.isArray(status.warnings) ? status.warnings : [];
    return warnings.map(warningText).filter(hasText);
  }

  function resetInstructionState(issueKey) {
    state.instructionRequestId += 1;
    state.instructionIssueKey = issueKey || null;
    state.instructionSet = false;
    state.instructionLoading = Boolean(issueKey);
    state.instructionError = null;
  }

  function setInstructionReadError(issueKey, error) {
    if (!state.context || state.context.issueKey !== issueKey) {
      return;
    }
    state.instructionIssueKey = issueKey;
    state.instructionSet = false;
    state.instructionLoading = false;
    state.instructionError = error || new Error("instruction_storage_unavailable");
  }

  function renderInstructionControl(context) {
    const control = $("userInstructionControl");
    const editor = $("openInstructionEditor");
    editor.setAttribute("aria-busy", String(state.editorPending));
    const supported = isSupportedJiraIssueContext(context);
    control.hidden = !supported || state.canStartReview !== true || root.RdvLocalReviewApi.accessLost(state.status?.error || {});
    if (!supported) {
      return;
    }
    const current = state.instructionIssueKey === context.issueKey;
    const status = $("userInstructionState");
    const error = $("userInstructionError");
    if (!current || state.instructionLoading) {
      status.textContent = "Проверка сохранённой инструкции…";
    } else if (state.instructionError) {
      status.textContent = "Состояние не проверено";
    } else {
      status.textContent = state.instructionSet
        ? "Задана · будет использована при запуске"
        : "Не задана";
    }
    error.hidden = !state.instructionError;
    error.textContent = state.instructionError
      ? "Не удалось прочитать локальную инструкцию. Повторите попытку перед запуском ревью."
      : "";
    editor.disabled = !current || state.instructionLoading || state.editorPending;
  }

  async function refreshInstructionState(issueKey, storageArea = chrome.storage.local) {
    if (!root.RdvUserInstructionStore.isValidIssueKey(issueKey)) {
      resetInstructionState(null);
      renderInstructionControl(state.context || {});
      return false;
    }
    const requestId = ++state.instructionRequestId;
    state.instructionIssueKey = issueKey;
    state.instructionLoading = true;
    state.instructionError = null;
    renderInstructionControl(state.context || {});
    try {
      await root.RdvUserInstructionStore.ensureTrustedStorageAccess(storageArea);
      const value = await root.RdvUserInstructionStore.load(storageArea, issueKey);
      if (
        requestId !== state.instructionRequestId ||
        !state.context ||
        state.context.issueKey !== issueKey
      ) {
        return false;
      }
      state.instructionSet = value !== null;
      state.instructionLoading = false;
      state.instructionError = null;
      renderInstructionControl(state.context);
      return true;
    } catch (error) {
      if (requestId !== state.instructionRequestId) {
        return false;
      }
      setInstructionReadError(issueKey, error);
      renderInstructionControl(state.context || {});
      return false;
    }
  }

  async function getActiveIssueKey(chromeRef = chrome) {
    const [tab] = await chromeRef.tabs.query({ active: true, windowId: state.windowId });
    return tab && tab.id === state.tabId ? root.RdvIssue.parseIssueFromUrl(tab.url).issueKey : null;
  }

  async function readFreshInstructionForSubmit(issueKey, storageArea, currentIssueKeyFn) {
    if (await currentIssueKeyFn() !== issueKey) {
      const error = new Error("stale_issue_context");
      error.code = "stale_issue_context";
      throw error;
    }
    await root.RdvUserInstructionStore.ensureTrustedStorageAccess(storageArea);
    const value = await root.RdvUserInstructionStore.load(storageArea, issueKey);
    if (await currentIssueKeyFn() !== issueKey) {
      const error = new Error("stale_issue_context");
      error.code = "stale_issue_context";
      throw error;
    }
    return value;
  }

  function resetReview() {
    Object.assign(state, initialReviewState());
    $("brandLogo").classList.toggle("swift-flying", false);
    resetInstructionState(null);
    if (state.context) {
      delete state.context.mrDiscovery;
      delete state.context.mergeRequests;
    }
  }

  function setServiceConnection(settings) {
    state.deploymentMode = null;
    state.canStartReview = null;
    state.canEditProjectConfig = false;
    state.canViewReasoning = false;
    state.configError = "";
    setReviewStatus(null);
    state.settings = settings;
    state.api = settings ? new root.RdvLocalReviewApi.LocalReviewApi(settings, chrome.storage.local) : null;
    $("extensionUpdate").hidden = true;
    $("extensionDownloadStatus").hidden = true;
    $("openServiceSettings").textContent = settings?.token.trim() ? "Подключение" : "Подключить сервис";
    renderService();
    render();
  }

  function renderService(access, message = "") {
    const mode = access?.deploymentMode;
    $("serviceReadiness").classList.toggle("is-ready", Boolean(mode));
    $("serviceReadiness").textContent = mode ? "Подключён" : message ? "Не подключён" : "Проверяем связь…";
    const url = state.settings?.token.trim() ? state.settings.url : "";
    $("serviceAddress").textContent = mode ? `${mode === "remote" ? "Удалённый" : "Локальный"} · ${url}` : url;
    $("serviceTokenStatus").textContent = mode ? `Пользователь: ${access.userName}` : message;
    $("openUsers").hidden = !access?.canManageUsers;
    $("openServiceEvents").hidden = !access?.canViewServiceEvents;
    $("openAnalytics").hidden = !access?.canViewAnalytics;
  }

  function hasExtensionUpdate(installed, available) {
    if (typeof available !== "string" || !/^(?:0|[1-9]\d{0,4})(?:\.(?:0|[1-9]\d{0,4})){0,3}$/.test(available)) return false;
    const current = installed.split(".").map(Number);
    const next = available.split(".").map(Number);
    if (next.some((part) => part > 65535)) return false;
    for (let i = 0; i < 4; i += 1) {
      const difference = (next[i] || 0) - (current[i] || 0);
      if (difference) return difference > 0;
    }
    return false;
  }

  function showExtensionUpdate(available) {
    if (!available) return;
    const installed = chrome.runtime.getManifest().version;
    if (!hasExtensionUpdate(installed, available)) return;
    $("extensionVersions").textContent = `Доступно обновление расширения до ${available}. Установлена версия ${installed}.`;
    $("extensionUpdate").hidden = false;
  }

  async function downloadExtension() {
    const button = $("downloadExtension");
    const message = $("extensionDownloadStatus");
    const api = state.api;
    if (button.disabled || $("extensionUpdate").hidden) return;
    button.disabled = true;
    message.hidden = false;
    message.textContent = "Скачиваем архив…";
    try {
      const archive = await api.downloadExtension();
      if (api !== state.api) return;
      const link = document.createElement("a");
      link.href = URL.createObjectURL(archive);
      link.download = "rdv-air-extension.zip";
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 30000);
      message.textContent = "Архив передан браузеру.";
    } catch (error) {
      if (api !== state.api) return;
      if (root.RdvLocalReviewApi.accessLost(error)) return handleAccessLoss(error);
      message.textContent = `Не удалось скачать обновление. ${error.message}`;
    } finally {
      button.disabled = false;
    }
  }

  async function openServiceSettings({ background }) {
    try {
      await chrome.tabs.create(buildTabCreateOptions({
        url: chrome.runtime.getURL("service.html"), openerTabId: state.tabId, background
      }));
    } catch {
      $("serviceTokenStatus").textContent = "Не удалось открыть настройки сервиса.";
    }
  }

  function applyJiraDetails(context, details) {
    if (details && details.issueKey === context.issueKey) {
      const { title, description, descriptionDetected } = details;
      Object.assign(context, { title, description, descriptionDetected });
    }
  }

  function selectionSnapshot(draft) {
    return draft ? { draftId: draft.draftId, revision: draft.revision, issueKey: draft.context.issueKey } : null;
  }

  async function loadIssueDetails(parsed, connection) {
    if (!parsed.ok) return;
    const key = `issue:${parsed.issueKey}`;
    const stored = await chrome.storage.local.get(key);
    applyJiraDetails(parsed, stored[key]?.context);
    if (!connection) return;
    const mrKey = `mr:${root.RdvLocalReviewApi.reviewCacheKey(connection, parsed.issueKey)}`;
    const cached = await chrome.storage.session.get([mrKey, commitSelection.STORAGE_KEY]);
    return {
      cachedMr: cached[mrKey],
      snapshot: selectionSnapshot(cached[commitSelection.STORAGE_KEY])
    };
  }

  function renderIssueContext() {
    if (!state.context.ok) state.config = null;
    state.status = state.context.ok ? null : notJiraIssueStatus();
    render();
  }

  async function saveCurrentIssueState() {
    const issueKey = state.context?.issueKey;
    const connection = state.settings?.connection;
    if (!issueKey || !connection) return;
    const key = root.RdvLocalReviewApi.reviewCacheKey(connection, issueKey);
    await chrome.storage.session.set({ [key]: { issueKey, status: state.status } });
  }

  function isOlderStatus(next, previous) {
    if (!previous) return false;
    const updated = (status) => Date.parse(status.latestAttempt?.updatedAt || status.updatedAt);
    const nextTime = updated(next), previousTime = updated(previous);
    if (nextTime < previousTime) return true;
    // Сервис записывает время с точностью до секунды.
    if (next.jobId && next.jobId === previous.jobId && nextTime === previousTime &&
        root.RdvReviewStatus.isEarlierStage(next, previous)) return true;
    // У отменённого повтора материал принадлежит предыдущему завершённому заданию.
    return next.jobId && root.RdvReviewStatus.isActiveStatus(next) &&
      (next.jobId === previous.latestAttempt?.jobId ||
       (next.jobId === previous.jobId && !root.RdvReviewStatus.isActiveStatus(previous)));
  }

  function sameCompletedReview(next, previous) {
    return isCompletedReviewStatus(next) && next.jobId && next.jobId === previous?.jobId &&
      next.detailStatus === previous.detailStatus && next.updatedAt === previous.updatedAt &&
      next.latestAttempt?.jobId === previous.latestAttempt?.jobId;
  }

  function updateReviewFromCache(entry) {
    if (!entry) {
      if (state.status && !root.RdvLocalReviewApi.accessLost(state.status.error || {})) return refreshAll({ reset: true });
      return;
    }
    const { issueKey, status } = entry;
    if (issueKey !== state.context.issueKey || !status || (status.issueKey && status.issueKey !== issueKey)) return;
    if (!state.deploymentMode) {
      // Не показываем обновление до проверки доступа к самой задаче.
      if (!isOlderStatus(status, state.pendingStatus)) state.pendingStatus = status;
      return;
    }
    // The shared cache tracks job transitions. Card edits do not advance the job timestamp.
    if (isOlderStatus(status, state.status) || sameCompletedReview(status, state.status)) return;
    if (state.status?.jobId !== status.jobId) resetJobActions();
    if (shouldForceOnSubmitConfirm(state.status) !== shouldForceOnSubmitConfirm(status)) resetConfirmStates();
    setReviewStatus(status);
    render({ keepSource: true });
  }

  function setReviewStatus(status) {
    state.status = status;
    if (!isCompletedReviewStatus(status) || !status.jobId || !status.reportPath) {
      state.freshness = null;
      return;
    }
    if (state.freshness?.jobId === status.jobId) return;
    state.freshness = { jobId: status.jobId, result: null };
    void checkFreshness(state.freshness);
  }

  async function checkFreshness(check) {
    const sameJob = currentJob();
    const current = () => sameJob() && state.freshness === check;
    try {
      const result = await state.api.getReviewFreshness(check.jobId);
      if (!current() || !result?.ok || result.jobId !== check.jobId) return;
      check.result = result;
    } catch (error) {
      if (current() && root.RdvLocalReviewApi.accessLost(error)) return handleAccessLoss(error);
      return;
    }
    renderFreshness();
  }

  async function notifyIssueStatusChanged() {
    if (!state.context || !state.context.issueKey || !chrome.runtime || typeof chrome.runtime.sendMessage !== "function") {
      return;
    }
    await sendRuntimeMessage({ type: "issueStatusChanged" });
  }

  async function sendRuntimeMessage(message) {
    try {
      const result = chrome.runtime.sendMessage(message);
      if (result && typeof result.then === "function") {
        return await result.catch(() => null);
      }
    } catch {
      return null;
    }
    return null;
  }

  function isCompletedReviewStatus(status) {
    return FORCE_REVIEW_DETAIL_STATUSES.has(status && status.detailStatus);
  }

  function shouldForceOnSubmitConfirm(status) {
    const actions = (status && status.availableActions) || [];
    return actions.includes("retry") || isCompletedReviewStatus(status);
  }

  function mergeRequestKey(mr) {
    if (!mr || !mr.gitlabProjectPath || !mr.mrId) {
      return "";
    }
    return mr.gitlabInstanceId
      ? `${mr.gitlabInstanceId}:${mr.gitlabProjectPath}!${mr.mrId}`
      : `${mr.gitlabProjectPath}!${mr.mrId}`;
  }

  function normalizeMergeRequests(context) {
    if (!context || !context.mrDiscovery || !Array.isArray(context.mergeRequests)) {
      return [];
    }
    return context.mergeRequests
      .filter((mr) => {
        return (
          mr &&
          Number.isInteger(mr.mrId) &&
          mr.mrId > 0 &&
          hasText(mr.mrUrl) &&
          hasText(mr.gitlabProjectPath) &&
          hasText(mr.gitlabInstanceId)
        );
      })
      .map((mr) => ({
        gitlabInstanceId: mr.gitlabInstanceId,
        mrId: mr.mrId,
        mrUrl: mr.mrUrl,
        gitlabProjectPath: mr.gitlabProjectPath,
        label: mr.label || `${mr.gitlabProjectPath.split("/").pop()} !${mr.mrId}`,
        title: mr.title || ""
      }));
  }

  function normalizeMrSource(source) {
    if (!source || source.mode !== "mr") {
      return null;
    }
    if (!Number.isInteger(source.mrId) || source.mrId <= 0 || !hasText(source.mrUrl) || !hasText(source.gitlabProjectPath)) {
      return null;
    }
    return {
      gitlabInstanceId: source.gitlabInstanceId || "",
      mrId: source.mrId,
      mrUrl: source.mrUrl,
      gitlabProjectPath: source.gitlabProjectPath,
      label: `${source.gitlabProjectPath.split("/").pop()} !${source.mrId}`,
      title: source.title || ""
    };
  }

  function mergeRequestCandidates(context, status, sessionSource = null) {
    const mergeRequests = normalizeMergeRequests(context);
    for (const source of [status && status.source, sessionSource]) {
      const candidate = normalizeMrSource(source);
      if (candidate && !mergeRequests.some((mr) => mergeRequestKey(mr) === mergeRequestKey(candidate))) {
        mergeRequests.push(candidate);
      }
    }
    return mergeRequests;
  }

  function sourceKeyFromStatus(status) {
    const source = status && status.source;
    if (!source || source.mode !== "mr") {
      return "";
    }
    return mergeRequestKey(source);
  }

  function syncReviewSourceState(previous, context, status) {
    const mergeRequests = mergeRequestCandidates(context, status, previous.sessionSource);
    const keys = new Set(mergeRequests.map(mergeRequestKey));
    const statusKey = sourceKeyFromStatus(status);
    const issueKey = context && context.issueKey ? context.issueKey : "";
    const issueChanged = previous.sourceIssueKey !== issueKey;
    const next = {
      reviewSourceMode: issueChanged ? "task" : previous.reviewSourceMode || "task",
      sourceModeTouched: issueChanged ? false : Boolean(previous.sourceModeTouched),
      selectedMrKey: issueChanged ? null : previous.selectedMrKey || null,
      sourceIssueKey: issueKey
    };
    if (!next.sourceModeTouched && statusKey) {
      next.reviewSourceMode = "mr";
    }
    if (next.selectedMrKey && !keys.has(next.selectedMrKey)) {
      next.selectedMrKey = null;
    }
    if (!next.selectedMrKey && statusKey) {
      next.selectedMrKey = statusKey;
    }
    if (next.reviewSourceMode === "mr" && mergeRequests.length === 0 && !statusKey) {
      next.selectedMrKey = null;
    }
    return next;
  }

  function applyReviewSourceState(next) {
    state.reviewSourceMode = next.reviewSourceMode;
    state.sourceModeTouched = next.sourceModeTouched;
    state.selectedMrKey = next.selectedMrKey;
    state.sourceIssueKey = next.sourceIssueKey;
  }

  function syncSourceSelection() {
    const next = syncReviewSourceState(state, state.context, state.status);
    if (state.sourceIssueKey !== next.sourceIssueKey) {
      state.mrDiscoveryLoadedForIssue = null;
      state.mrDiscoveryPending = false;
    }
    applyReviewSourceState(next);
  }

  function selectedMergeRequest() {
    const key = state.selectedMrKey;
    return mergeRequestCandidates(state.context, state.status, state.sessionSource).find((mr) => mergeRequestKey(mr) === key) || null;
  }

  function buildSourceInit(mode, selectedMrKey, mergeRequests) {
    if (mode !== "mr") {
      return null;
    }
    const selected = (mergeRequests || []).find((mr) => mergeRequestKey(mr) === selectedMrKey);
    if (!selected) {
      return null;
    }
    const init = {
      mrId: selected.mrId,
      mrUrl: selected.mrUrl,
      gitlabProjectPath: selected.gitlabProjectPath
    };
    if (hasText(selected.gitlabInstanceId)) {
      init.gitlabInstanceId = selected.gitlabInstanceId;
    }
    if (hasText(selected.title)) {
      init.mrTitle = selected.title;
    }
    return init;
  }

  function buildCurrentSourceInit() {
    return buildSourceInit(
      state.reviewSourceMode,
      state.selectedMrKey,
      mergeRequestCandidates(state.context, state.status, state.sessionSource)
    );
  }

  function currentSelectionContext() {
    return { issueKey: state.context.issueKey, mode: state.reviewSourceMode, init: buildCurrentSourceInit() };
  }

  async function activateCommitSelection({ previousDraftId, restore } = {}) {
    const choiceRevision = state.sourceChoiceRevision;
    const connection = state.settings?.connection;
    const draft = await commitSelection.request(chrome.runtime, restore ? "restore" : "activate", {
      context: currentSelectionContext(), connection, draftId: previousDraftId, ...restore
    });
    if (choiceRevision !== state.sourceChoiceRevision) return null;
    if (restore && !restore.usePanelSource && draft.draftId === restore.snapshot?.draftId) {
      state.sessionSource = draft.context.mode === "mr" && draft.context.init
        ? { mode: "mr", ...draft.context.init } : null;
      state.reviewSourceMode = draft.context.mode;
      state.sourceModeTouched = true;
      state.selectedMrKey = state.sessionSource ? mergeRequestKey(state.sessionSource) : null;
    }
    state.draftId = draft.draftId;
    if (state.selectionError || state.status?.feedback?.code === "stale_draft") {
      state.selectionError = null;
      if (state.status?.feedback?.code === "stale_draft") state.status = { ...state.status, feedback: null };
      render({ keepSource: true });
    }
    return draft;
  }

  async function syncCommitSelection(options) {
    if (state.canStartReview !== true || !state.context?.issueKey || !state.config || projectConfigMissing()) return;
    const choiceRevision = state.sourceChoiceRevision;
    try {
      return await activateCommitSelection(options);
    } catch (error) {
      if (choiceRevision !== state.sourceChoiceRevision) return;
      if (root.RdvLocalReviewApi.accessLost(error)) return handleAccessLoss(error);
      const stale = error.code === "stale_draft";
      state.selectionError = {
        code: stale ? error.code : "commit_selection_unavailable", tone: "error",
        title: "Не удалось проверить границу", message: stale ? STALE_DRAFT_MESSAGE : error.message
      };
      render({ keepSource: true });
    }
  }

  function initWithBoundaries(init, boundaries) {
    return boundaries.length ? { ...(init || {}), afterCommits: boundaries } : init;
  }

  async function createReviewWithSelection(apiClient, payload, runtime, draftId, canSubmit) {
    const draft = await commitSelection.request(runtime, "read", { draftId });
    if (canSubmit && !canSubmit()) return null;
    const request = { ...payload, init: initWithBoundaries(payload.init, draft.boundaries) };
    if (!request.init) delete request.init;
    let response;
    try {
      response = await apiClient.createReview(request);
    } catch (error) {
      const failure = error.body && error.body.error;
      if (draft.boundaries.length && failure && failure.code === "unsupported_field" &&
          failure.details && Array.isArray(failure.details.fields) && failure.details.fields.includes("afterCommits")) {
        error.message = "Локальный сервис не поддерживает выбор границы. Обновите сервис и повторите запуск.";
      }
      throw error;
    }
    try {
      await commitSelection.request(runtime, "consume", { draftId });
      return response;
    } catch (error) {
      // Acceptance cannot be undone by a storage failure after HTTP 202.
      return { ...response, selectionResetError: error.message };
    }
  }

  function normalizeDiscoveryResponse(response, issueKey) {
    const candidates = Array.isArray(response && response.candidates)
      ? response.candidates
          .filter((mr) => {
            return (
              mr &&
              hasText(mr.gitlabInstanceId) &&
              Number.isInteger(mr.mrId) &&
              mr.mrId > 0 &&
              hasText(mr.mrUrl) &&
              hasText(mr.gitlabProjectPath)
            );
          })
          .map((mr) => ({
            gitlabInstanceId: mr.gitlabInstanceId,
            mrId: mr.mrId,
            mrUrl: mr.mrUrl,
            gitlabProjectPath: mr.gitlabProjectPath,
            title: mr.title || "",
            label: mr.label || `${mr.gitlabProjectPath.split("/").pop()} !${mr.mrId}`
          }))
      : [];
    return {
      ok: Boolean(response && response.ok),
      issueKey,
      state: ["ok", "empty", "error"].includes(response && response.state) ? response.state : "error",
      candidates,
      warnings: Array.isArray(response && response.warnings) ? response.warnings : [],
      error: response && response.error && typeof response.error === "object"
        ? Object.assign({}, response.error, {
            diagnostics: response.error.diagnostics && typeof response.error.diagnostics === "object" ? response.error.diagnostics : null
          })
        : null
    };
  }

  function setDiscoveryOnContext(discovery) {
    const previousKey = state.selectedMrKey;
    const previousUrl = selectedMergeRequest()?.mrUrl;
    state.context = Object.assign({}, state.context || {}, {
      mrDiscovery: discovery,
      mergeRequests: discovery.candidates
    });
    const keys = new Set(discovery.candidates.map(mergeRequestKey));
    if (state.selectedMrKey && !keys.has(state.selectedMrKey)) {
      state.selectedMrKey = null;
    }
    if (state.reviewSourceMode === "mr" && discovery.state === "ok" && discovery.candidates.length === 1) {
      state.selectedMrKey = mergeRequestKey(discovery.candidates[0]);
    }
    if (state.reviewSourceMode === "mr" &&
        (state.selectedMrKey !== previousKey || selectedMergeRequest()?.mrUrl !== previousUrl)) {
      state.draftId = null;
      resetConfirmStates();
    }
  }

  function beginMrDiscoveryRequest(activeState) {
    activeState.mrDiscoveryRequestId += 1;
    return {
      requestId: activeState.mrDiscoveryRequestId,
      issueKey: activeState.context.issueKey
    };
  }

  function isActiveMrDiscoveryRequest(activeState, requestId, issueKey) {
    return (
      activeState.mrDiscoveryRequestId === requestId &&
      Boolean(activeState.context && activeState.context.issueKey === issueKey)
    );
  }

  async function loadMrDiscoveryForCurrentIssue(restore) {
    if (state.canStartReview !== true || !state.context?.issueKey || !state.api || !state.deploymentMode || projectConfigMissing()) {
      return;
    }
    const { requestId, issueKey } = beginMrDiscoveryRequest(state);
    const choiceRevision = state.sourceChoiceRevision;
    const previousDraftId = state.draftId;
    state.mrDiscoveryPending = true;
    render();
    try {
      const response = await state.api.discoverMergeRequestsByIssue(issueKey);
      if (!isActiveMrDiscoveryRequest(state, requestId, issueKey)) {
        return;
      }
      const discovery = normalizeDiscoveryResponse(response, issueKey);
      setDiscoveryOnContext(discovery);
      state.mrDiscoveryLoadedForIssue = issueKey;
    } catch (error) {
      if (!isActiveMrDiscoveryRequest(state, requestId, issueKey)) {
        return;
      }
      if (root.RdvLocalReviewApi.accessLost(error)) return handleAccessLoss(error);
      setDiscoveryOnContext({
        ok: false,
        issueKey,
        state: "error",
        candidates: [],
        warnings: [],
        error: { code: error.code || "discovery_service_unavailable", params: { message: error.message } }
      });
      state.mrDiscoveryLoadedForIssue = issueKey;
    } finally {
      if (!isActiveMrDiscoveryRequest(state, requestId, issueKey)) {
        return;
      }
      state.mrDiscoveryPending = false;
      const { mrDiscovery, mergeRequests } = state.context;
      const key = root.RdvLocalReviewApi.reviewCacheKey(state.settings.connection, issueKey);
      await chrome.storage.session.set({ [`mr:${key}`]: { mrDiscovery, mergeRequests } });
      if (choiceRevision === state.sourceChoiceRevision && !state.draftId && !state.selectionError) {
        await syncCommitSelection({ previousDraftId, restore });
      }
      if (isActiveMrDiscoveryRequest(state, requestId, issueKey)) render();
    }
  }

  function canOpenAgentLog(status, mode) {
    return (mode === "local" || mode === "remote") && hasText(status?.jobId)
      && ["review_running", "done"].includes(status.detailStatus)
      && Array.isArray(status.availableActions) && status.availableActions.includes("view_agent_log");
  }

  function isCount(value) {
    return Number.isInteger(value) && value >= 0;
  }

  function computeUiState(status, options) {
    status = root.RdvReviewStatus.normalizeStatus(status);
    const actions = status.availableActions || [];
    const hasIssue = Boolean(options && options.hasIssue);
    const configReady = Boolean(options && options.configReady);
    const mode = options?.mode === undefined ? "local" : options.mode;
    const sourceReady = !options || options.sourceReady !== false;
    const canStartReview = options?.canStartReview !== false;
    const canRerun = shouldForceOnSubmitConfirm(status);
    const canSubmit = canStartReview && (canRerun || actions.includes("submit") || status.detailStatus === "config_ready");
    const warnings = renderableWarnings(status);
    const summaryHidden = !SEVERITY_COUNTS.every(key => isCount(status.summary?.[key]));
    return {
      submitHidden: !canSubmit,
      canRerun,
      submitText: canRerun ? "Повторить ревью" : "Отправить на ревью",
      submitDisabled: !canStartReview || !hasIssue || !configReady || !sourceReady,
      cancelHidden: !actions.includes("cancel"),
      openAgentLogHidden: !canOpenAgentLog(status, mode),
      openChangesHidden: !changesAction.canOpenChanges(status, mode),
      openReportHidden: !actions.includes("open_report") || !status.reportPath,
      openReasoningHidden: options?.canViewReasoning !== true || !actions.includes("open_reasoning") || !status.reasoningPath,
      summaryHidden,
      decisionsHidden: summaryHidden || !isCount(status.decisionCounts?.accepted) || !isCount(status.decisionCounts?.rejected),
      warningsHidden: warnings.length === 0,
      diagnosticsHidden: !status.feedback || (status.detailStatus === "project_access_denied" && !status.diagnostics.length)
    };
  }

  function renderIssueHeader(context) {
    $("issueKey").textContent = context.issueKey || "JIRA";
    $("issueTitle").textContent = context.title || (context.descriptionDetected === false ? "Описание не найдено" : "");
  }

  const commitPlural = new Intl.PluralRules("ru");
  const reviewDates = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "medium" });

  function freshnessDetails(result) {
    const formatDate = value => {
      const time = typeof value === "string" ? Date.parse(value) : NaN;
      return Number.isFinite(time) ? reviewDates.format(time) : "нет данных";
    };
    const repos = Array.isArray(result?.repositories) ? result.repositories : [];
    const commits = repos.map(repo => {
      const sha = /^[a-f0-9]{40}$/i.test(repo?.sha) ? repo.sha.slice(0, 8) : "нет данных";
      return `${repo?.name || "Репозиторий"} · ${sha}`;
    });
    return [
      `Ревью завершено · ${formatDate(result?.reviewedAt)}`,
      commits.length > 1 ? "Последние проверенные коммиты" : "Последний проверенный коммит",
      ...(commits.length ? commits : ["Нет данных"]),
      `Сверка с Git · ${formatDate(result?.checkedAt)}`
    ].join("\n");
  }

  function renderFreshness() {
    const result = state.freshness?.result;
    const count = result?.newCommitCount;
    const known = Number.isSafeInteger(count) && count >= 0;
    const label = $("freshness");
    label.hidden = !state.freshness;
    const kind = !known ? "unknown" : count ? "new" : "current";
    $("statusBand").dataset.freshness = label.hidden ? "" : kind;
    $("freshnessDetails").textContent = label.hidden ? "" : freshnessDetails(result);
    if (kind === "new") {
      const forms = { one: "новый коммит", few: "новых коммита", many: "новых коммитов" };
      label.textContent = `${count} ${forms[commitPlural.select(count)]}`;
    } else {
      label.textContent = kind === "current" ? "Актуально" : "Актуальность неизвестна";
    }
  }

  function renderStatus(status) {
    const completed = isCompletedReviewStatus(status);
    const defaultText = root.RdvReviewStatus.DETAIL_TEXT[status.detailStatus];
    const title = status.feedback?.code === status.detailStatus ? status.feedback.title : null;
    const heading = completed ? title || defaultText : status.displayStatus;
    let detail = title && status.detailText === defaultText ? title : status.detailText;
    if (status.ownerName && root.RdvReviewStatus.isActiveStatus(status)) {
      detail += ` · Инициатор — ${status.ownerName}`;
    }
    if (state.canStartReview === false && ["issue_detected", "config_ready", "config_missing"].includes(status.detailStatus)) {
      detail = "Отчёта пока нет. Обратитесь к участнику с правом запуска ревью.";
    } else if (status.detailStatus === "config_ready" || status.detailStatus === "config_missing") {
      detail = "";
    }
    $("statusBand").classList.toggle("is-done", completed);
    $("displayStatus").textContent = heading;
    $("detailStatus").textContent = detail === heading ? "" : detail;
    $("duration").textContent = root.RdvReviewStatus.formatDuration(status.durationSec);
    renderFreshness();
  }

  function render({ keepSource = false } = {}) {
    const context = state.context || {};
    const status = root.RdvReviewStatus.normalizeStatus(state.status);
    if (state.canStartReview && state.selectionError) status.feedback = state.selectionError;
    const ui = computeUiState(status, {
      hasIssue: Boolean(context.issueKey),
      mode: state.deploymentMode,
      canStartReview: state.canStartReview === true,
      canViewReasoning: state.canViewReasoning,
      configReady: Boolean(state.deploymentMode) && root.RdvLocalReviewApi.isConfigReady(state.config),
      sourceReady: !state.selectionError &&
        (state.reviewSourceMode !== "mr" || (!state.mrDiscoveryPending && Boolean(selectedMergeRequest())))
    });
    renderIssueHeader(context);
    $("statusBand").hidden = !state.status;
    renderStatus(status);
    if (ui.submitHidden) {
      state.submitPending = false;
    }
    $("submitSlot").hidden = ui.submitHidden;
    $("submitConfirmActions").hidden = !state.submitPending;
    const submit = $("submitReview");
    submit.hidden = state.submitPending;
    submit.textContent = ui.submitText;
    submit.className = `icon ${ui.openReportHidden ? "primary" : "secondary"} ${ui.canRerun ? "refresh" : "send"}`;
    submit.setAttribute("aria-busy", String(state.reviewRequestPending));
    submit.disabled = ui.submitDisabled || state.submitPending || state.reviewRequestPending;
    $("submitConfirmSend").disabled = ui.submitDisabled || state.reviewRequestPending;
    $("submitConfirmCancel").disabled = ui.submitDisabled || state.reviewRequestPending;
    $("cancelReview").hidden = ui.cancelHidden;
    $("openAgentLog").hidden = ui.openAgentLogHidden;
    $("openChanges").hidden = ui.openChangesHidden;
    $("openReport").hidden = ui.openReportHidden;
    $("openReasoning").hidden = ui.openReasoningHidden || state.submitPending;
    if (!keepSource) {
      renderSourceSelector(context);
      renderProjectConfig(context);
    }
    renderSummary(status, ui);
    renderWarnings(status, ui);
    renderDiagnostics(status, ui);
    renderInstructionControl(context);
  }

  function projectConfigMissing() {
    return Boolean(state.deploymentMode) && !root.RdvLocalReviewApi.isConfigReady(state.config);
  }

  function renderProjectConfig(context) {
    const visible = isSupportedJiraIssueContext(context) && (state.canStartReview || state.canEditProjectConfig);
    $("projectPanel").hidden = !visible;
    $("openProjectConfig").hidden = !visible || !state.canEditProjectConfig;
    if (!visible) return;

    $("projectHeading").textContent = `Проект ${context.projectKey}`;
    const missing = root.RdvLocalReviewApi.requiredConfigFields(state.config);
    $("projectReadiness").textContent = missing.length
      ? `${root.RdvLocalReviewApi.projectConfigMissingMessage(context.projectKey, state.canEditProjectConfig)} Агент: OpenCode.`
      : "Готов к ревью · OpenCode";
    $("missingConfigFields").textContent = state.configError || (missing.length ? `Не заполнено: ${missing.join(", ")}` : "");
  }

  function buildProjectConfigTabOptions(projectKey, runtime, openerTabId, connection, background) {
    const url = root.RdvPrefixConfig.buildEditorUrl(projectKey, runtime);
    if (!url) {
      return null;
    }
    return buildTabCreateOptions({
      url: connection ? `${url}&serviceConnection=${encodeURIComponent(connection)}` : url, openerTabId, background
    });
  }

  async function openProjectConfig({ background } = {}) {
    if (!state.canEditProjectConfig || !isSupportedJiraIssueContext(state.context)) {
      return false;
    }
    return createProjectConfigTab(state.context.projectKey, chrome, state.settings?.connection, background);
  }

  async function createProjectConfigTab(projectKey, chromeRef, connection, background) {
    const revision = state.refreshRevision;
    try {
      const [tab] = await chromeRef.tabs.query({ active: true, currentWindow: true });
      if (revision !== state.refreshRevision || root.RdvIssue.parseIssueFromUrl(tab?.url).projectKey !== projectKey) {
        return false;
      }
      const options = buildProjectConfigTabOptions(projectKey, chromeRef.runtime, tab.id, connection, background);
      if (!options) {
        return false;
      }
      await chromeRef.tabs.create(options);
      return true;
    } catch {
      return false;
    }
  }

  function buildInstructionEditorTabOptions(issueKey, runtime, openerTabId, draftId, selectionUnavailable, background) {
    let url = root.RdvUserInstructionStore.buildEditorUrl(issueKey, runtime);
    if (!url) {
      return null;
    }
    if (draftId) {
      const parsed = new URL(url);
      parsed.searchParams.set("draftId", draftId);
      url = parsed.href;
    } else if (selectionUnavailable) {
      const parsed = new URL(url);
      parsed.searchParams.set("selectionUnavailable", selectionUnavailable);
      url = parsed.href;
    }
    return buildTabCreateOptions({ url, openerTabId, background });
  }

  async function createInstructionEditorTab(issueKey, chromeRef, draftId, selectionUnavailable, background) {
    try {
      const [tab] = await chromeRef.tabs.query({ active: true, currentWindow: true });
      const options = buildInstructionEditorTabOptions(issueKey, chromeRef.runtime, tab?.id, draftId, selectionUnavailable, background);
      if (!options) {
        return false;
      }
      await chromeRef.tabs.create(options);
      return true;
    } catch (_error) {
      return false;
    }
  }

  async function openInstructionEditor({ background } = {}) {
    if (state.canStartReview !== true || !isSupportedJiraIssueContext(state.context) || $("openInstructionEditor").disabled) {
      return false;
    }
    const revision = state.refreshRevision;
    const openEditor = (draftId, reason) => createInstructionEditorTab(state.context.issueKey, chrome, draftId, reason, background);
    state.editorPending = true;
    renderInstructionControl(state.context);
    try {
      if (projectConfigMissing() || state.status?.detailStatus === "config_missing") {
        const reason = projectConfigMissing() && !state.canEditProjectConfig ? "remote_config_missing" : "config_missing";
        return await openEditor(null, reason);
      }
      if (state.selectionError || state.status?.feedback?.code === "stale_draft") {
        // Редактор сам проверит черновик через read. Не активируем источник устаревшей панели.
        const stored = await chrome.storage.session.get(commitSelection.STORAGE_KEY);
        if (revision !== state.refreshRevision) return false;
        const current = stored[commitSelection.STORAGE_KEY];
        const matches = current?.context.issueKey === state.context.issueKey && current.context.service === state.settings.connection;
        return await openEditor(matches ? current.draftId : null, "unavailable");
      }
      const draft = await activateCommitSelection({ previousDraftId: state.draftId });
      if (!draft || revision !== state.refreshRevision) return false;
      return await openEditor(draft.draftId);
    } catch (error) {
      if (revision !== state.refreshRevision) return false;
      if (root.RdvLocalReviewApi.accessLost(error)) return handleAccessLoss(error);
      state.status = Object.assign({}, state.status || {}, {
        feedback: { code: "commit_selection_unavailable", tone: "error", title: "Не удалось открыть выбор границы", message: error.message }
      });
      render();
      return await openEditor(null, "unavailable");
    } finally {
      if (revision === state.refreshRevision) {
        state.editorPending = false;
        renderInstructionControl(state.context);
      }
    }
  }

  function renderSourceSelector(context) {
    const mergeRequests = mergeRequestCandidates(context, state.status, state.sessionSource);
    const taskButton = $("sourceTask");
    const mrButton = $("sourceMr");
    const list = $("mrList");
    $("sourceSelector").hidden = !context.issueKey || state.canStartReview !== true;
    taskButton.setAttribute("aria-pressed", String(state.reviewSourceMode === "task"));
    mrButton.setAttribute("aria-pressed", String(state.reviewSourceMode === "mr"));
    taskButton.disabled = mrButton.disabled = state.reviewRequestPending;
    list.hidden = state.reviewSourceMode !== "mr";
    list.textContent = "";
    if ($("sourceSelector").hidden || state.reviewSourceMode !== "mr") {
      return;
    }
    const discovery = context.mrDiscovery;
    if (projectConfigMissing() || discovery?.error?.code === "prefix_config_missing") {
      appendMrDiscoveryMessage(list, "mr-discovery-service-unavailable", {
        message: root.RdvLocalReviewApi.projectConfigMissingMessage(context.projectKey, state.canEditProjectConfig)
      });
      return;
    }
    if (state.mrDiscoveryPending) {
      appendMrDiscoveryMessage(list, "mr-discovery-loading-with-issue", { issueKey: context.issueKey });
      return;
    }
    if (discovery && discovery.state === "error") {
      if (discovery.error && discovery.error.code === "no_gitlab_remotes" && hasRemoteDiscoveryDiagnostics(discovery.error.diagnostics)) {
        renderRemoteDiscoveryDiagnostics(list, discovery.error.diagnostics);
        return;
      }
      renderMrDiscoveryError(list, discovery);
      return;
    }
    if (mergeRequests.length === 0) {
      appendMrDiscoveryMessage(list, context.issueKey ? "mr-discovery-empty" : "mr-discovery-empty-no-issue", { issueKey: context.issueKey });
      return;
    }
    renderMrDiscoveryWarnings(list, discovery);
    for (const mr of mergeRequests) {
      const key = mergeRequestKey(mr);
      const button = document.createElement("button");
      button.type = "button";
      button.className = "secondary mr-option";
      button.setAttribute("aria-pressed", String(key === state.selectedMrKey));
      button.disabled = state.reviewRequestPending;
      button.dataset.mrKey = key;
      button.title = mr.mrUrl;
      button.textContent = mr.title && !/^#\d+$/.test(mr.title) ? `${mr.label} · ${mr.title}` : mr.label;
      list.appendChild(button);
    }
  }

  function appendMrDiscoveryMessage(list, key, params) {
    const message = document.createElement("div");
    message.className = "mr-empty";
    message.dataset.uiKey = key;
    message.textContent = formatTemplate(MR_DISCOVERY_MESSAGES[key] || key, params);
    list.appendChild(message);
  }

  function renderMrDiscoveryError(list, discovery) {
    appendMrDiscoveryMessage(list, mrDiscoveryErrorKey(discovery.error), mrDiscoveryErrorParams(discovery.error));
    if (discovery.error && discovery.error.code === "all_projects_failed") {
      renderMrDiscoveryWarnings(list, discovery, false);
    }
  }

  function hasRemoteDiscoveryDiagnostics(diagnostics) {
    return Boolean(
      diagnostics &&
        hasText(diagnostics.selectedRemote) &&
        Array.isArray(diagnostics.configuredInstances) &&
        Array.isArray(diagnostics.repositories)
    );
  }

  function remoteDiscoveryLines(diagnostics) {
    if (!hasRemoteDiscoveryDiagnostics(diagnostics)) {
      return [];
    }
    const instances = diagnostics.configuredInstances
      .filter((instance) => instance && hasText(instance.id) && hasText(instance.host))
      .map((instance) => `${instance.id} (${instance.host}${instance.port ? `:${instance.port}` : ""})`)
      .join(", ") || "не указаны";
    const lines = [
      formatTemplate(MR_DISCOVERY_MESSAGES["mr-discovery-remote-diagnostics-header"], { remote: diagnostics.selectedRemote }),
      formatTemplate(MR_DISCOVERY_MESSAGES["mr-discovery-remote-diagnostics-instances"], { instances })
    ];
    for (const repository of diagnostics.repositories) {
      if (!repository || typeof repository !== "object") {
        continue;
      }
      if (hasText(repository.repoPath)) {
        lines.push(formatTemplate(MR_DISCOVERY_MESSAGES["mr-discovery-remote-diagnostics-repository"], { repoPath: repository.repoPath }));
      }
      if (repository.inspectionError && hasText(repository.inspectionError.message)) {
        lines.push(formatTemplate(MR_DISCOVERY_MESSAGES["mr-discovery-remote-diagnostics-inspection-error"], repository.inspectionError));
        continue;
      }
      const selected = repository.selectedRemote;
      if (selected && hasText(selected.name)) {
        const reasonTemplate = MR_REMOTE_REJECTION_MESSAGES[selected.reason] || "не подходит для настроенных GitLab-инстансов";
        const reason = formatTemplate(reasonTemplate, selected);
        const url = hasText(selected.remoteUrl) ? ` (${selected.remoteUrl})` : "";
        lines.push(
          formatTemplate(MR_DISCOVERY_MESSAGES["mr-discovery-remote-diagnostics-selected"], {
            remote: selected.name,
            outcome: `${reason}${url}`
          })
        );
      }
      const alternatives = Array.isArray(repository.alternativeRemotes) ? repository.alternativeRemotes : [];
      for (const alternative of alternatives) {
        if (!alternative || !hasText(alternative.name) || !hasText(alternative.gitlabInstanceId) || !hasText(alternative.gitlabProjectPath)) {
          continue;
        }
        lines.push(
          formatTemplate(MR_DISCOVERY_MESSAGES["mr-discovery-remote-diagnostics-alternative"], {
            remote: alternative.name,
            instanceId: alternative.gitlabInstanceId,
            projectPath: alternative.gitlabProjectPath,
            remoteUrl: alternative.remoteUrl || "URL не указан"
          })
        );
      }
    }
    return lines;
  }

  function renderRemoteDiscoveryDiagnostics(list, diagnostics) {
    const message = document.createElement("div");
    message.className = "mr-empty diagnostics-scroll";
    message.dataset.uiKey = "mr-discovery-no-gitlab-remotes";
    message.textContent = remoteDiscoveryLines(diagnostics).join("\n");
    list.appendChild(message);
  }

  function mrDiscoveryErrorKey(error) {
    const code = error && error.code;
    if (code === "gitlab_instances_not_configured") {
      return "mr-discovery-instances-not-configured";
    }
    if (code === "prefix_config_missing") {
      return "mr-discovery-config-missing";
    }
    if (["discovery_service_unavailable", "service_unavailable", "service_access_denied"].includes(code)) {
      return "mr-discovery-service-unavailable";
    }
    if (code === "gitlab_token_missing") {
      const instances = error && error.params && Array.isArray(error.params.instances) ? error.params.instances : [];
      return instances.length > 1 ? "mr-discovery-token-missing-multiple" : "mr-discovery-token-missing-single";
    }
    if (code === "no_gitlab_remotes") {
      return "mr-discovery-no-gitlab-remotes";
    }
    if (code === "all_projects_failed") {
      return "mr-discovery-all-failed";
    }
    return "mr-discovery-all-failed";
  }

  function mrDiscoveryErrorParams(error) {
    const params = Object.assign({}, (error && error.params) || {});
    const instances = Array.isArray(params.instances) ? params.instances : [];
    if (instances.length === 1) {
      params.instanceId = instances[0].id;
      params.tokenEnv = instances[0].tokenEnv;
    }
    if (instances.length > 1) {
      params.instances = instances.map((item) => `${item.id} (${item.tokenEnv})`).join(", ");
    }
    return params;
  }

  function renderMrDiscoveryWarnings(list, discovery, showPartialHeader = true) {
    const warnings = discovery && Array.isArray(discovery.warnings) ? discovery.warnings : [];
    if (warnings.length === 0) {
      return;
    }
    if (showPartialHeader) {
      appendMrDiscoveryMessage(list, "mr-discovery-partial-header", {});
    }
    for (const warning of warnings) {
      const code = warning && warning.code;
      const template = MR_DISCOVERY_WARNING_MESSAGES[code] || code || "";
      const line = document.createElement("div");
      line.className = "mr-warning";
      line.dataset.warningCode = code || "";
      line.textContent = formatTemplate(template, (warning && warning.params) || {});
      list.appendChild(line);
    }
  }

  function renderSummary(status, ui) {
    $("summarySection").hidden = ui.summaryHidden;
    for (const id of SEVERITY_COUNTS) {
      $(id).textContent = ui.summaryHidden ? "" : String(status.summary[id]);
    }
    $("decisionRows").hidden = ui.decisionsHidden;
    $("acceptedCount").textContent = ui.decisionsHidden ? "" : String(status.decisionCounts.accepted);
    $("rejectedCount").textContent = ui.decisionsHidden ? "" : String(status.decisionCounts.rejected);
  }

  function renderDiagnostics(status, ui) {
    const container = $("diagnostics");
    container.hidden = ui.diagnosticsHidden;
    container.textContent = "";
    if (ui.diagnosticsHidden) {
      return;
    }
    const feedback = status.detailStatus === "not_jira_issue" ? { ...status.feedback, tone: "info" } : status.feedback;
    const titleVisible = [$("displayStatus").textContent, $("detailStatus").textContent].includes(feedback.title);
    renderFeedback(container, feedback, status.diagnostics, titleVisible);
  }

  function formatDiagnosticValue(value) {
    if (typeof value === "string") {
      return value;
    }
    if (value !== null && typeof value === "object") {
      return JSON.stringify(value, null, 2);
    }
    return String(value);
  }

  function normalizeDiagnosticEntries(entries) {
    if (!Array.isArray(entries)) {
      return [];
    }
    const seen = new Set();
    return entries.filter((entry) => {
      if (!entry || typeof entry !== "object" || !hasText(entry.id) || entry.id.startsWith("comparison.") || !hasText(entry.label) || seen.has(entry.id)) {
        return false;
      }
      const hasValue = entry.value !== null && entry.value !== undefined && (typeof entry.value !== "string" || hasText(entry.value));
      if (!hasValue) {
        return false;
      }
      seen.add(entry.id);
      return true;
    });
  }

  function renderFeedback(container, feedback, diagnostics, titleVisible = false) {
    container.className = `diagnostics feedback feedback-${feedback.tone || "error"}`;
    if (!titleVisible) {
      const title = document.createElement("div");
      title.className = "feedback-title";
      title.textContent = feedback.title || "Не удалось выполнить операцию";
      container.appendChild(title);
    }

    const message = document.createElement("div");
    message.className = "feedback-message";
    message.textContent = feedback.message || "";
    container.appendChild(message);

    const entries = feedback.tone === "error" ? normalizeDiagnosticEntries(diagnostics) : [];
    if (entries.length === 0) {
      return;
    }
    const details = document.createElement("details");
    details.className = "technical-details";
    const summary = document.createElement("summary");
    summary.textContent = "Технические детали";
    details.appendChild(summary);
    const body = document.createElement("div");
    body.className = "technical-details-body";
    for (const entry of entries) {
      const block = document.createElement("div");
      block.className = "diagnostic-entry";
      block.dataset.diagnosticId = entry.id;
      const label = document.createElement("div");
      label.className = "diagnostic-label";
      label.textContent = entry.label;
      block.appendChild(label);
      const value = document.createElement("pre");
      value.className = "diagnostic-value";
      value.textContent = formatDiagnosticValue(entry.value);
      block.appendChild(value);
      body.appendChild(block);
    }
    details.appendChild(body);
    container.appendChild(details);
  }

  function renderWarnings(status, ui) {
    $("warningsSection").hidden = ui.warningsHidden;
    $("warningsList").textContent = "";
    if (ui.warningsHidden) {
      return;
    }
    for (const text of renderableWarnings(status)) {
      const item = document.createElement("li");
      item.textContent = text;
      $("warningsList").appendChild(item);
    }
  }

  async function handleAccessLoss(error) {
    const issueKey = state.context?.issueKey;
    const connection = state.settings?.connection;
    resetReview();
    invalidateIssueRequests();
    setPanelLoading(false);
    if (error.code === "project_access_denied") {
      state.status = connectionFailure(error);
    } else {
      if (!issueKey) state.status = notJiraIssueStatus();
      $("extensionUpdate").hidden = true;
      renderService(null, error.message);
    }
    render();
    if (issueKey && connection) {
      await root.RdvLocalReviewApi.clearIssueCache(chrome.storage.session, connection, issueKey);
      await notifyIssueStatusChanged();
    }
  }

  function connectionFailure(error) {
    const code = error.code || "service_error";
    const title = {
      service_access_denied: "Доступ к сервису запрещён",
      project_access_denied: `Нет доступа к проекту ${state.context?.projectKey}. Обратитесь к администратору сервиса.`,
      incompatible_service: "Несовместимый сервис",
      invalid_token: "Проверьте персональный токен",
      users_unavailable: "Файл пользователей недоступен",
      invalid_service_url: "Некорректный адрес сервиса",
      service_unavailable: "Сервис недоступен"
    }[code] || "Не удалось получить данные сервиса";
    return { detailStatus: code, detailText: title, availableActions: ["refresh"], error: { code, message: error.message } };
  }

  function setPanelLoading(loading) {
    $("panelLoading").hidden = !loading;
    $("refreshButton").disabled = loading;
  }

  async function refreshAll(options = {}) {
    const revision = invalidateIssueRequests();
    const current = () => revision === state.refreshRevision;
    setPanelLoading(true);
    try {
      await loadPanel(options, current);
    } finally {
      if (current()) setPanelLoading(false);
    }
    if (current()) await notifyIssueStatusChanged();
  }

  async function loadPanel({ tab, reset = false, allowMrDiscovery = false }, current) {
    if (reset) {
      state.context = null;
      resetReview();
      setServiceConnection(null);
    }
    if (!tab) [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (!current()) return;
    const parsed = root.RdvIssue.parseIssueFromUrl(tab?.url);
    if (!reset && (state.tabId !== tab?.id || state.context?.issueKey !== parsed.issueKey)) {
      resetReview();
    }
    state.tabId = tab?.id;
    state.windowId = tab?.windowId;
    state.context = parsed;
    let settings, connectionError;
    try {
      settings = await root.RdvLocalReviewApi.getServiceSettings(chrome.storage.local);
    } catch (error) {
      connectionError = error;
    }
    if (!current()) return;
    if (!reset && state.settings?.connection !== settings?.connection) resetReview();
    setServiceConnection(settings || null);
    const api = state.api;
    const details = await loadIssueDetails(parsed, settings?.connection);
    if (!current()) return;
    renderIssueContext();
    const hasIssue = isSupportedJiraIssueContext(parsed);
    if (!hasIssue) $("panelLoading").hidden = true;
    await refreshInstructionState(parsed.issueKey);
    if (!current()) return;
    try {
      if (connectionError) throw connectionError;
      if (!settings.token.trim()) {
        renderService(null, "Укажите адрес сервиса и персональный токен.");
        return;
      }
      const access = await api.checkConnection();
      const { deploymentMode: mode, canStartReview } = access;
      if (!current()) return;
      renderService(access);
      showExtensionUpdate(access.extensionVersion);
      if (!hasIssue) return;
      state.pendingStatus = null;
      const [statusResult, configResult] = await Promise.allSettled([
        api.getReviewByIssue(parsed.issueKey),
        canStartReview ? api.getPrefixConfig(parsed.projectKey) : null
      ]);
      if (!current()) return;
      for (const result of [statusResult, configResult]) {
        if (result.status === "rejected" && root.RdvLocalReviewApi.accessLost(result.reason)) {
          return handleAccessLoss(result.reason);
        }
      }
      let configError = "";
      if (configResult.status === "rejected") {
        const error = configResult.reason;
        if (error.status === 400 && error.body?.error?.code === "invalid_prefix_config") {
          configError = error.message;
        } else if (!root.RdvLocalReviewApi.isConfigMissing(error)) {
          throw error;
        }
      }
      if (statusResult.status === "rejected") throw statusResult.reason;
      const statusResponse = statusResult.value;
      Object.assign(state.context, details.cachedMr);
      state.deploymentMode = mode;
      state.canStartReview = canStartReview;
      state.canEditProjectConfig = access.canEditProjectConfig;
      state.canViewReasoning = access.canViewReasoning;
      state.config = configResult.value?.config || null;
      state.configError = configError;
      const useCached = (state.pendingStatus?.jobId && !statusResponse.status.jobId) ||
        isOlderStatus(statusResponse.status, state.pendingStatus);
      setReviewStatus(useCached ? state.pendingStatus : statusResponse.status);
      state.pendingStatus = null;
      if (
        canStartReview && !root.RdvLocalReviewApi.isConfigReady(state.config) &&
        ["issue_detected", "config_ready"].includes(state.status.detailStatus)
      ) {
        state.status = {
          detailStatus: "config_missing",
          detailText: root.RdvLocalReviewApi.projectConfigMissingMessage(parsed.projectKey, state.canEditProjectConfig),
          availableActions: ["refresh"]
        };
      }
      if (state.status.detailStatus === "issue_detected" && root.RdvLocalReviewApi.isConfigReady(state.config)) {
        state.status = Object.assign({}, state.status, { detailStatus: "config_ready", detailText: "Готово к ревью", availableActions: ["submit", "refresh"] });
      }
      if (!state.draftId) syncSourceSelection();
      if (!useCached) await saveCurrentIssueState();
      if (!current()) return;
      let restore;
      if (canStartReview && root.RdvLocalReviewApi.isConfigReady(state.config)) {
        const { repoPath, branch, remote } = state.config;
        restore = { snapshot: details.snapshot, config: { repoPath, branch, remote } };
        if (!state.draftId) {
          const draft = await syncCommitSelection({
            restore: { ...restore, usePanelSource: state.sourceModeTouched && !state.selectionError }
          });
          if (draft && draft.draftId !== details.snapshot?.draftId) restore.snapshot = selectionSnapshot(draft);
        }
      }
      if (!current()) return;
      if (allowMrDiscovery &&
          (state.reviewSourceMode === "mr" || state.mrDiscoveryLoadedForIssue === parsed.issueKey)) {
        $("panelLoading").hidden = true;
        await loadMrDiscoveryForCurrentIssue({ ...restore, usePanelSource: true });
      }
    } catch (error) {
      if (!current()) return;
      if (root.RdvLocalReviewApi.accessLost(error)) return handleAccessLoss(error);
      renderService(null, error.message || "Сервис недоступен.");
      $("extensionUpdate").hidden = true;
      if (!hasIssue) return;
      setReviewStatus(null);
      state.config = null;
      state.configError = "";
      syncSourceSelection();
    }
    if (current()) render();
  }

  function playSwiftFlight() {
    const logo = $("brandLogo");
    if (!root.matchMedia?.("(prefers-reduced-motion: no-preference)").matches) return;
    logo.classList.remove("swift-flying");
    void logo.offsetWidth;
    logo.classList.add("swift-flying");
  }

  async function submitReview(options) {
    resetConfirmStates();
    const forceReview = Boolean(options && options.force);
    if (state.canStartReview !== true || state.selectionError) return false;
    const issueKey = state.context && state.context.issueKey;
    const api = state.api;
    const connection = state.settings?.connection;
    const revision = state.refreshRevision;
    const jobId = state.status?.jobId;
    const current = () => revision === state.refreshRevision;
    if (!root.RdvUserInstructionStore.isValidIssueKey(issueKey) || !root.RdvLocalReviewApi.isConfigReady(state.config)) {
      return false;
    }
    if (!beginReviewRequest()) {
      return false;
    }
    const selectionContext = currentSelectionContext();
    const canSubmit = () => current() && state.canStartReview === true && !$("submitSlot").hidden &&
      jobId === state.status?.jobId && shouldForceOnSubmitConfirm(state.status) === forceReview &&
      commitSelection.identity(selectionContext) === commitSelection.identity(currentSelectionContext());
    render();
    try {
      let userInstruction;
      try {
        userInstruction = await readFreshInstructionForSubmit(
          issueKey,
          chrome.storage.local,
          () => getActiveIssueKey(chrome)
        );
      } catch (error) {
        if (current()) setInstructionReadError(issueKey, error);
        return false;
      }
      if (!canSubmit()) return false;
      state.instructionIssueKey = issueKey;
      state.instructionSet = userInstruction !== null;
      state.instructionLoading = false;
      state.instructionError = null;
      if (selectionContext.mode === "mr" && !selectionContext.init) throw new Error("Сначала выберите MR.");
      // Не активируем старый источник поверх нового черновика другой панели.
      const draftId = state.draftId || (await activateCommitSelection())?.draftId;
      if (!draftId || !canSubmit()) return false;
      const payload = root.RdvLocalReviewApi.buildReviewRequest({
        context: state.context,
        force: forceReview,
        timeoutSec: Number(
          state.config && state.config.timeoutSec
            ? state.config.timeoutSec
            : root.RdvLocalReviewApi.DEFAULT_TIMEOUT_SEC
        ),
        init: selectionContext.init,
        userInstruction
      });
      const response = await createReviewWithSelection(api, payload, chrome.runtime, draftId, canSubmit);
      if (!response) return false;
      if (current()) {
        state.draftId = null;
        playSwiftFlight();
      }
      if (current() && !isOlderStatus(response.status, state.status)) {
        resetJobActions();
        setReviewStatus(response.status);
        if (response.selectionResetError) {
          state.status = Object.assign({}, state.status, {
            feedback: { code: "commit_selection_reset_failed", tone: "error", title: "Запуск принят; граница не сброшена", message: "Откройте «Инструкция агенту» и явно выберите «Все коммиты» перед следующим запуском." }
          });
        }
        await saveCurrentIssueState();
      }
      await sendRuntimeMessage({ type: "refreshIssueStatus", issueKey, connection });
      return true;
    } catch (error) {
      if (!current()) return false;
      if (root.RdvLocalReviewApi.accessLost(error)) { await handleAccessLoss(error); return false; }
      if (error.code === "review_start_forbidden") {
        state.canStartReview = false;
        endReviewRequest();
        render();
        await refreshAll();
        if (revision + 1 === state.refreshRevision) {
          state.status = Object.assign({}, state.status, {
            feedback: { code: error.code, tone: "error", title: "Запуск ревью запрещён", message: error.message }
          });
          render();
        }
        return false;
      }
      const activeReview = error.body?.status;
      if (error.status === 409 && activeReview?.detailStatus === "already_running" && activeReview.jobId) {
        setReviewStatus({ ...activeReview, error: null });
        syncSourceSelection();
        await saveCurrentIssueState();
        await notifyIssueStatusChanged();
        return false;
      }
      state.status = Object.assign({}, state.status || {}, {
        feedback: {
          code: error.code === "stale_draft" ? error.code : "review_create_failed",
          tone: "error",
          title: "Не удалось запустить ревью",
          message: error.code === "stale_draft"
            ? STALE_DRAFT_MESSAGE
            : error.message || "Повторите попытку."
        }
      });
      return false;
    } finally {
      if (current()) {
        endReviewRequest();
        render();
      }
    }
  }

  async function cancelThenRefreshProjection(api, issueKey, jobId) {
    let cancelResponse;
    try {
      cancelResponse = await api.cancel(jobId);
    } catch (error) {
      if (error.code !== "not_job_owner") throw error;
      const { status } = await api.refreshStatus(jobId);
      return { ...status, feedback: { code: error.code, tone: "info", title: error.message } };
    }
    try {
      const statusResponse = await api.getReviewByIssue(issueKey);
      return statusResponse.status;
    } catch (error) {
      if (root.RdvLocalReviewApi.accessLost(error)) throw error;
      if (cancelResponse && cancelResponse.status) {
        return cancelResponse.status;
      }
      throw error;
    }
  }

  function resetConfirmStates() {
    state.submitPending = false;
  }

  function invalidateIssueRequests() {
    resetJobActions();
    state.editorPending = false;
    state.sourceChoiceRevision += 1;
    state.mrDiscoveryRequestId += 1;
    state.mrDiscoveryPending = false;
    return ++state.refreshRevision;
  }

  function resetJobActions() {
    resetConfirmStates();
    $("cancelReview").disabled = false;
    for (const id of ["openAgentLog", "openChanges", "openReport", "openReasoning"]) {
      root.RdvUiFeedback.resetButtonFeedback($(id));
    }
  }

  function currentJob() {
    const revision = state.refreshRevision;
    const jobId = state.status?.jobId;
    return () => revision === state.refreshRevision && state.status?.jobId === jobId;
  }

  function beginReviewRequest(requestState = state) {
    if (requestState.reviewRequestPending) {
      return false;
    }
    requestState.reviewRequestPending = true;
    return true;
  }

  function endReviewRequest(requestState = state) {
    requestState.reviewRequestPending = false;
  }

  function beginSubmitConfirm() {
    state.submitPending = true;
  }

  function handleSubmitClick() {
    if (state.canStartReview !== true || $("submitSlot").hidden || $("submitReview").disabled) return;
    beginSubmitConfirm();
    render();
    $("submitConfirmSend").focus();
  }

  async function handleSubmitConfirmSend() {
    if (!state.submitPending || $("submitConfirmSend").disabled) return;
    await submitReview({ force: shouldForceOnSubmitConfirm(state.status) });
  }

  function handleSubmitConfirmCancel() {
    if (!state.submitPending) return;
    resetConfirmStates();
    render();
    $("submitReview").focus();
  }

  async function setSourceMode(mode) {
    if (state.canStartReview !== true || state.reviewRequestPending) return;
    const choiceRevision = ++state.sourceChoiceRevision;
    if (mode !== state.reviewSourceMode) state.draftId = null;
    state.reviewSourceMode = mode;
    state.sourceModeTouched = true;
    resetConfirmStates();
    render();
    await syncCommitSelection();
    if (choiceRevision !== state.sourceChoiceRevision) return;
    if (
      mode === "mr" &&
      state.context &&
      state.context.issueKey &&
      state.mrDiscoveryLoadedForIssue !== state.context.issueKey
    ) {
      await loadMrDiscoveryForCurrentIssue();
    }
  }

  function handleMrListClick(event) {
    if (state.canStartReview !== true || state.reviewRequestPending) return;
    const button = event.target && event.target.closest ? event.target.closest("[data-mr-key]") : null;
    if (!button) {
      return;
    }
    state.sourceChoiceRevision += 1;
    if (state.selectedMrKey !== button.dataset.mrKey) state.draftId = null;
    state.selectedMrKey = button.dataset.mrKey;
    state.reviewSourceMode = "mr";
    state.sourceModeTouched = true;
    resetConfirmStates();
    render();
    void syncCommitSelection();
  }

  async function cancelReview() {
    const button = $("cancelReview");
    if (button.disabled || !state.status?.jobId || !state.status.availableActions?.includes("cancel")) {
      return;
    }
    const issueKey = state.context.issueKey;
    const current = currentJob();
    button.disabled = true;
    try {
      const status = await cancelThenRefreshProjection(state.api, issueKey, state.status.jobId);
      if (!current() || isOlderStatus(status, state.status)) return;
      if (status.jobId !== state.status.jobId) resetJobActions();
      setReviewStatus(status);
      syncSourceSelection();
      await saveCurrentIssueState();
      await notifyIssueStatusChanged();
      render();
    } catch (error) {
      if (!current()) return;
      if (root.RdvLocalReviewApi.accessLost(error)) return handleAccessLoss(error);
      resetJobActions();
      setReviewStatus(issueKey ? connectionFailure(error) : notJiraIssueStatus());
      syncSourceSelection();
      await notifyIssueStatusChanged();
      render();
    } finally {
      if (current()) button.disabled = false;
    }
  }

  function handleOpenAgentLog({ button, background }) {
    if (!canOpenAgentLog(state.status, state.deploymentMode)) return;
    return openAgentLog(state.api, state.status.jobId, button, null, {
      issueKey: state.status.issueKey, current: currentJob(), openerTabId: state.tabId, background
    });
  }

  function handleOpenChanges({ button, background }) {
    if (!changesAction.canOpenChanges(state.status, state.deploymentMode)) return;
    return openChanges(state.api, state.status.jobId, button, null, {
      issueKey: state.status.issueKey, current: currentJob(), openerTabId: state.tabId, background
    });
  }

  function buildReportPageUrl(jobId, runtime, issueKey, connection) {
    return root.RdvArtifactPageUtils.buildReportPageUrl(jobId, runtime, issueKey, connection);
  }

  function buildReasoningPageUrl(jobId, runtime, issueKey, connection) {
    return root.RdvArtifactPageUtils.buildReasoningPageUrl(jobId, runtime, issueKey, connection);
  }

  async function openArtifactTab({ url, button, background }) {
    if (button.disabled || button.hidden) return;
    const current = currentJob();
    button.disabled = true;
    try {
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      if (!current()) return;
      if (button.hidden) {
        button.disabled = false;
        return;
      }
      const switched = state.context && followTab(tab);
      if (switched) return switched;
      await chrome.tabs.create(buildTabCreateOptions({ url, openerTabId: tab?.id, background }));
      if (current()) root.RdvUiFeedback.flashButtonFeedback(button, { success: true, successLabel: "Открыто" });
    } catch {
      if (current()) root.RdvUiFeedback.flashButtonFeedback(button, { success: false, failLabel: "Не удалось" });
    }
  }

  async function openReport({ button, background }) {
    if (!state.status?.jobId || !state.status.reportPath || !state.status.availableActions?.includes("open_report")) {
      root.RdvUiFeedback.flashButtonFeedback(button, { success: false, failLabel: "Не удалось" });
      return;
    }
    const url = buildReportPageUrl(state.status.jobId, chrome.runtime, state.status.issueKey, state.settings?.connection);
    await openArtifactTab({ url, button, background });
  }

  async function openReasoning({ button, background }) {
    if (!state.status?.jobId || !state.status.reasoningPath || !state.status.availableActions?.includes("open_reasoning")) {
      root.RdvUiFeedback.flashButtonFeedback(button, { success: false, failLabel: "Не удалось" });
      return;
    }
    const url = buildReasoningPageUrl(state.status.jobId, chrome.runtime, state.status.issueKey, state.settings?.connection);
    await openArtifactTab({ url, button, background });
  }

  function followTab(tab) {
    if (tab && tab.windowId === state.windowId &&
        (tab.id !== state.tabId || root.RdvIssue.parseIssueFromUrl(tab.url).issueKey !== state.context?.issueKey)) {
      return refreshAll({ tab, reset: true });
    }
  }

  async function resumePanel() {
    const revision = state.refreshRevision;
    const [tab] = await chrome.tabs.query({ active: true, windowId: state.windowId });
    if (revision !== state.refreshRevision) return;
    return followTab(tab) || (state.context?.issueKey && refreshInstructionState(state.context.issueKey));
  }

  async function openServicePage(page, { button, background }) {
    if (button.hidden || button.disabled || !state.settings) return;
    const revision = state.refreshRevision;
    button.disabled = true;
    try {
      const url = new URL(chrome.runtime.getURL(page));
      url.searchParams.set("serviceConnection", state.settings.connection);
      const existing = (await chrome.tabs.query({ currentWindow: true })).find(
        (tab) => tab.url === url.href && (!background || tab.id !== state.tabId)
      );
      if (revision !== state.refreshRevision) return;
      if (existing) {
        if (page !== "users.html") await chrome.tabs.reload(existing.id);
        if (revision !== state.refreshRevision || existing.id === state.tabId) return;
        const update = { openerTabId: state.tabId };
        if (!background) update.active = true;
        await chrome.tabs.update(existing.id, update);
      } else {
        await chrome.tabs.create(buildTabCreateOptions({ url: url.href, openerTabId: state.tabId, background }));
      }
    } finally {
      button.disabled = false;
    }
  }

  async function init() {
    $("brandLogo").addEventListener("animationend", (event) => event.currentTarget.classList.remove("swift-flying"));
    $("refreshButton").addEventListener("click", () => {
      if ($("refreshButton").disabled || state.reviewRequestPending || $("cancelReview").disabled) return;
      return refreshAll({ allowMrDiscovery: true });
    });
    bindTabButton($("openServiceSettings"), openServiceSettings);
    bindTabButton($("openUsers"), options => openServicePage("users.html", options));
    bindTabButton($("openServiceEvents"), options => openServicePage("events.html", options));
    bindTabButton($("openAnalytics"), options => openServicePage("analytics.html", options));
    $("downloadExtension").addEventListener("click", downloadExtension);
    bindTabButton($("openProjectConfig"), openProjectConfig);
    bindTabButton($("openInstructionEditor"), openInstructionEditor);
    $("submitReview").addEventListener("click", handleSubmitClick);
    $("submitConfirmSend").addEventListener("click", handleSubmitConfirmSend);
    $("submitConfirmCancel").addEventListener("click", handleSubmitConfirmCancel);
    $("cancelReview").addEventListener("click", cancelReview);
    bindTabButton($("openAgentLog"), handleOpenAgentLog);
    bindTabButton($("openChanges"), handleOpenChanges);
    bindTabButton($("openReport"), openReport);
    bindTabButton($("openReasoning"), openReasoning);
    $("sourceTask").addEventListener("click", () => setSourceMode("task"));
    $("sourceMr").addEventListener("click", () => setSourceMode("mr"));
    $("mrList").addEventListener("click", handleMrListClick);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden") {
        if (!state.submitPending) return;
        resetConfirmStates();
        render({ keepSource: true });
      } else {
        void resumePanel();
      }
    });
    window.addEventListener("focus", resumePanel);
    chrome.tabs.onActivated.addListener(({ windowId, tabId }) => {
      if (windowId === state.windowId && tabId !== state.tabId) {
        state.tabId = tabId;
        return refreshAll({ reset: true });
      }
    });
    chrome.tabs.onUpdated.addListener((_id, change, tab) => {
      if (change.url && tab.active) return followTab(tab);
    });
    chrome.storage.onChanged?.addListener((changes, area) => {
      if (root.RdvLocalReviewApi.serviceConnectionChanged(changes, area)) {
        return refreshAll({ reset: true });
      }
      if (area === "local" && state.context?.issueKey) {
        const details = changes[`issue:${state.context.issueKey}`]?.newValue?.context;
        if (details) {
          applyJiraDetails(state.context, details);
          renderIssueHeader(state.context);
        }
      }
      if (area === "session" && state.settings && state.context?.issueKey) {
        const key = root.RdvLocalReviewApi.reviewCacheKey(state.settings.connection, state.context.issueKey);
        if (changes[key]) return updateReviewFromCache(changes[key].newValue);
      }
    });
    await refreshAll();
  }

  if (typeof document !== "undefined") {
    document.addEventListener("DOMContentLoaded", init);
  }

  if (typeof module !== "undefined") {
    module.exports = {
      hasExtensionUpdate,
      beginReviewRequest,
      beginSubmitConfirm,
      openArtifactTab,
      buildArtifactTabCreateOptions: buildTabCreateOptions,
      buildReportPageUrl,
      buildReasoningPageUrl,
      buildSourceInit,
      cancelThenRefreshProjection,
      computeUiState,
      buildProjectConfigTabOptions,
      buildInstructionEditorTabOptions,
      createProjectConfigTab,
      createInstructionEditorTab,
      normalizeDiagnosticEntries,
      renderFeedback,
      openAgentLog,
      openChanges,
      openProjectConfig,
      openInstructionEditor,
      initWithBoundaries,
      createReviewWithSelection,
      isSupportedJiraIssueContext,
      mergeRequestCandidates,
      mergeRequestKey,
      normalizeMergeRequests,
      normalizeDiscoveryResponse,
      renderMrDiscoveryError,
      beginMrDiscoveryRequest,
      isActiveMrDiscoveryRequest,
      mrDiscoveryErrorKey,
      hasRemoteDiscoveryDiagnostics,
      normalizeMrSource,
      notJiraIssueStatus,
      render,
      readFreshInstructionForSubmit,
      refreshInstructionState,
      remoteDiscoveryLines,
      resetConfirmStates,
      endReviewRequest,
      REQUIRES_JIRA_ISSUE_MESSAGE,
      shouldForceOnSubmitConfirm,
      syncReviewSourceState
    };
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
