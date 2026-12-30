/* global chrome */
(function configEditorMain(root) {
  "use strict";

  const INVALID_PREFIX_MESSAGE =
    "Не указан корректный префикс проекта. Откройте редактор со страницы поддерживаемой задачи Jira вида /browse/ABC-123.";

  const state = { projectKey: "", api: null };
  const $ = (id) => document.getElementById(id);

  function fields() {
    return {
      repoPath: $("repoPath"),
      reviewsRoot: $("reviewsRoot"),
      branch: $("branch"),
      remote: $("remote"),
      opencodeModel: $("opencodeModel"),
      useMcp: $("useMcp"),
      timeoutSec: $("timeoutSec")
    };
  }

  function fillForm(config) {
    const normalized = root.RdvPrefixConfig.normalizeConfig(config);
    const formFields = fields();
    for (const key of Object.keys(formFields)) {
      if (key === "useMcp") {
        formFields[key].checked = normalized[key];
      } else {
        formFields[key].value = String(normalized[key]);
      }
    }
  }

  function showMessage(kind, text) {
    const message = $("pageMessage");
    message.className = `message ${kind}`;
    message.textContent = text;
  }

  function showSaveStatus(kind, text) {
    const status = $("saveStatus");
    status.className = `save-status ${kind || ""}`.trim();
    status.textContent = text || "";
  }

  function setDirty(dirty) {
    $("unsavedMarker").hidden = !dirty;
    if (state.projectKey) {
      document.title = `${state.projectKey}${dirty ? " *" : ""} · Конфигурация проекта · RDV AIR`;
    }
  }

  function setPending(pending) {
    $("saveConfig").disabled = pending || $("configForm").hidden;
    $("retryLoad").disabled = pending;
  }

  async function loadPrefixConfig(apiClient, projectKey) {
    try {
      const response = await apiClient.getPrefixConfig(projectKey);
      return { config: response.config, isNew: false };
    } catch (error) {
      if (root.RdvLocalReviewApi.isConfigMissing(error)) {
        return { config: root.RdvPrefixConfig.DEFAULT_CONFIG, isNew: true };
      }
      throw error;
    }
  }

  async function persistPrefixConfig(apiClient, projectKey, config, requiredConfigFieldsFn) {
    const validation = validateConfig(config, requiredConfigFieldsFn);
    if (!validation.valid) {
      return { saved: false, missing: validation.missing };
    }
    const request = { ...config, ide: "opencode" };
    const response = await apiClient.savePrefixConfig(projectKey, request);
    return { saved: true, config: response.config || request };
  }

  async function loadConfig() {
    $("configForm").hidden = true;
    setPending(true);
    $("retryLoad").hidden = true;
    showMessage("loading", `Загрузка конфигурации проекта ${state.projectKey}…`);
    try {
      const api = root.RdvLocalReviewApi;
      if (!state.api) {
        const storage = chrome.storage.local;
        const settings = await api.getServiceSettings(storage, api.pageConnection(window.location));
        state.api = new api.LocalReviewApi(settings, storage);
      }
      const access = await state.api.checkConnection();
      if (!access.canEditProjectConfig) {
        showMessage("info", `Проект ${state.projectKey} настраивает администратор сервиса.`);
        return;
      }
      const result = await loadPrefixConfig(state.api, state.projectKey);
      fillForm(result.config);
      $("configForm").hidden = false;
      showMessage(
        "success",
        result.isNew
          ? "Конфигурация ещё не создана. Заполните поля и сохраните её."
          : "Сохранённая конфигурация загружена."
      );
    } catch (error) {
      $("retryLoad").hidden = false;
      showMessage("error", error.message);
    } finally {
      setPending(false);
    }
  }

  function validateConfig(config, requiredConfigFieldsFn) {
    const missing = requiredConfigFieldsFn(config);
    return { valid: missing.length === 0, missing };
  }

  async function saveConfig(event) {
    if (event && typeof event.preventDefault === "function") {
      event.preventDefault();
    }
    if ($("configForm").hidden || $("saveConfig").disabled) return false;
    const config = root.RdvPrefixConfig.configFromFields(fields());
    const validation = validateConfig(config, root.RdvLocalReviewApi.requiredConfigFields);
    if (!validation.valid) {
      showMessage("validation", `Заполните обязательные поля: ${validation.missing.join(", ")}.`);
      showSaveStatus("validation", "Конфигурация не сохранена.");
      return false;
    }
    setPending(true);
    showMessage("loading", `Сохранение конфигурации проекта ${state.projectKey}…`);
    showSaveStatus("loading", "Сохранение…");
    try {
      const result = await persistPrefixConfig(
        state.api,
        state.projectKey,
        config,
        root.RdvLocalReviewApi.requiredConfigFields
      );
      fillForm(result.config);
      showMessage("success", `Конфигурация проекта ${state.projectKey} сохранена.`);
      showSaveStatus("success", "Сохранено.");
      setDirty(false);
      return true;
    } catch (error) {
      showMessage("error", error.message);
      if (["project_config_read_only", "stale_connection"].includes(error.code) ||
          root.RdvLocalReviewApi.accessLost(error)) {
        $("configForm").hidden = true;
      } else {
        showSaveStatus("error", "Не удалось сохранить. Повторите попытку.");
      }
      return false;
    } finally {
      setPending(false);
    }
  }

  async function init() {
    state.projectKey = root.RdvPrefixConfig.projectKeyFromLocation(window.location);
    if (!state.projectKey) {
      showMessage("error", INVALID_PREFIX_MESSAGE);
      return;
    }
    $("projectKey").textContent = state.projectKey;
    setDirty(false);
    state.api = null;
    $("configForm").addEventListener("submit", saveConfig);
    const markDirty = () => {
      setDirty(true);
      showSaveStatus("", "");
    };
    $("configForm").addEventListener("input", markDirty);
    $("configForm").addEventListener("change", markDirty);
    $("retryLoad").addEventListener("click", loadConfig);
    chrome.storage.onChanged?.addListener((changes, area) => {
      if (area !== "local" || !["serviceUrl", "servicePort", "serviceToken", "serviceConnectionId"]
        .some(key => changes[key] && changes[key].oldValue !== changes[key].newValue)) return;
      $("configForm").hidden = true;
      showMessage("info", "Подключение изменилось. Откройте редактор заново из расширения.");
    });
    await loadConfig();
  }

  if (typeof document !== "undefined") {
    document.addEventListener("DOMContentLoaded", init);
  }

  if (typeof module !== "undefined") {
    module.exports = {
      INVALID_PREFIX_MESSAGE,
      fillForm,
      init,
      loadConfig,
      loadPrefixConfig,
      persistPrefixConfig,
      saveConfig,
      setDirty,
      showSaveStatus,
      validateConfig
    };
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
