/* global chrome, RdvLocalReviewApi */
document.addEventListener("DOMContentLoaded", async function init() {
  "use strict";
  const storage = chrome.storage.local;
  const connection = RdvLocalReviewApi.pageConnection(location);
  const archive = document.getElementById("archive");
  const refresh = document.getElementById("refresh");
  const download = document.getElementById("download");
  const message = document.getElementById("message");
  const content = document.getElementById("content");
  let api;
  let revision = 0;
  let disconnected = false;

  function display(text, notice) {
    const position = content.scrollTop;
    content.textContent = text;
    content.hidden = !text;
    content.scrollTop = position;
    message.textContent = notice;
    message.hidden = !notice;
  }

  function disconnect(notice) {
    disconnected = true;
    revision++;
    display("", notice);
    archive.replaceChildren();
    archive.disabled = refresh.disabled = download.disabled = true;
  }

  chrome.storage.onChanged.addListener((changes, area) => {
    if (RdvLocalReviewApi.serviceConnectionChanged(changes, area)) {
      disconnect("Подключение изменилось. Откройте журнал заново из расширения.");
    }
  });

  function choices(selected, available) {
    const numbers = new Set([selected, ...(Array.isArray(available) ? available : [])]);
    const options = [];
    for (let n = 0; n <= 5; n++) {
      if (numbers.has(n)) options.push(new Option(n ? `Архив № ${n}` : "Текущий журнал", String(n)));
    }
    archive.replaceChildren(...options);
    archive.value = String(selected);
  }

  function save(number, text) {
    const link = document.createElement("a");
    link.download = number ? `events.jsonl.${number}` : "events.jsonl";
    link.href = URL.createObjectURL(new Blob([text], { type: "application/x-ndjson;charset=utf-8" }));
    try {
      link.click();
    } finally {
      setTimeout(() => URL.revokeObjectURL(link.href), 0);
    }
  }

  async function load(downloadFile = false) {
    if (disconnected) return;
    const request = ++revision;
    const number = Number(archive.value);
    refresh.disabled = download.disabled = archive.disabled = true;
    try {
      if (!api) {
        const client = await RdvLocalReviewApi.LocalReviewApi.connectForServicePage(storage, connection, "canViewServiceEvents");
        if (request !== revision) return;
        api = client;
      }
      const result = await api.getServiceEvents(number);
      if (request !== revision) return;
      if (result?.archive !== number || typeof result.content !== "string" || !Array.isArray(result.availableArchives)) {
        throw new Error("Сервис вернул некорректный журнал.");
      }
      choices(number, result.availableArchives);
      display(result.content, result.content ? "" : "В журнале пока нет записей.");
      if (downloadFile) save(number, result.content);
    } catch (error) {
      if (request !== revision) return;
      if (RdvLocalReviewApi.servicePageAccessLost(error)) {
        disconnect(error.message);
        return;
      }
      const problem = error.body?.error;
      if (problem?.details) choices(number, problem.details.availableArchives);
      display("", problem?.code === "event_log_not_found"
        ? "Архив больше не доступен. Выберите другой файл."
        : "Не удалось прочитать журнал. Нажмите «Обновить» или выберите другой файл.");
    } finally {
      if (request === revision) refresh.disabled = download.disabled = archive.disabled = false;
    }
  }

  choices(0, []);
  archive.addEventListener("change", () => load());
  refresh.addEventListener("click", () => load());
  download.addEventListener("click", () => load(true));
  return load();
});
