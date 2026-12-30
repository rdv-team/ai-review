/* global chrome, RdvLocalReviewApi */
"use strict";

document.addEventListener("DOMContentLoaded", async () => {
  const form = document.getElementById("serviceForm");
  const address = document.getElementById("serviceUrl");
  const token = document.getElementById("serviceToken");
  const directory = document.getElementById("discussionDirectory");
  const savedTokenStatus = document.getElementById("savedTokenStatus");
  const save = document.getElementById("saveServiceSettings");
  const message = document.getElementById("serviceSettingsMessage");
  const storage = chrome.storage.local;
  let savedAddress = null;
  let revision = 0;

  function showMessage(kind, text) {
    message.className = `message ${kind}`;
    message.textContent = text;
  }

  function showAccess(access, saved) {
    let projects = "Сервис не передал список проектов.";
    if (access.allProjects === true) {
      projects = "Доступны все проекты.";
    } else if (Array.isArray(access.projects)) {
      projects = access.projects.length ? `Доступные проекты: ${access.projects.join(", ")}.` : "Нет доступных проектов.";
    }
    showMessage("success", `${saved ? "Настройки сохранены. " : ""}Вы подключены как ${access.userName}.\n${projects}`);
  }

  function markEdited() {
    revision += 1;
    showMessage("info", "Сохраните настройки, чтобы проверить подключение.");
  }

  function fill(url, hasToken, discussionDirectory) {
    address.value = url;
    token.value = "";
    directory.value = discussionDirectory;
    savedAddress = hasToken ? url : null;
    showTokenStatus();
  }

  function showTokenStatus() {
    try {
      savedTokenStatus.textContent = RdvLocalReviewApi.parseServiceUrl(address.value).baseUrl === savedAddress
        ? "Токен сохранён." : "Для этого адреса токен не сохранён.";
    } catch {
      savedTokenStatus.textContent = "";
    }
  }

  address.addEventListener("input", () => {
    showTokenStatus();
    markEdited();
  });
  token.addEventListener("input", markEdited);
  directory.addEventListener("input", markEdited);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    revision += 1;
    save.disabled = address.disabled = token.disabled = directory.disabled = true;
    let saved;
    try {
      saved = await RdvLocalReviewApi.saveServiceConnection(chrome, address.value, token.value, directory.value);
      fill(saved.serviceUrl, Boolean(saved.serviceToken), saved.discussionDirectory);
      showMessage("loading", "Настройки сохранены. Проверяем связь…");
      const { access } = await RdvLocalReviewApi.LocalReviewApi.connect(storage);
      showAccess(access, true);
    } catch (error) {
      showMessage("error", saved ? `Настройки сохранены. ${error.message}` : error.message);
    } finally {
      save.disabled = address.disabled = token.disabled = directory.disabled = false;
    }
  });

  let settings;
  try {
    settings = await RdvLocalReviewApi.getServiceSettings(storage);
    fill(settings.url, Boolean(settings.token), settings.discussionDirectory);
    showMessage("info", "Если Chrome запросит доступ к адресу сервиса, нажмите «Разрешить».");
  } catch (error) {
    showMessage("error", error.message);
    if (error.code !== "invalid_service_url") return;
    address.value = error.value || "";
  }
  form.hidden = false;
  if (!settings?.token) return;
  const current = revision;
  try {
    const access = await new RdvLocalReviewApi.LocalReviewApi(settings, storage).checkConnection();
    if (revision === current) showAccess(access, false);
  } catch (error) {
    if (revision === current) showMessage("error", error.message);
  }
});
