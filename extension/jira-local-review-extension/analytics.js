/* global chrome, RdvLocalReviewApi, RdvIssue, RdvReviewStatus */
document.addEventListener("DOMContentLoaded", function init() {
  "use strict";
  const connection = RdvLocalReviewApi.pageConnection(location);
  const refresh = document.getElementById("refresh");
  const message = document.getElementById("message");
  const table = document.getElementById("history");
  const headers = document.getElementById("columns");
  const body = document.getElementById("runs");
  const dates = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "medium" });
  const numbers = new Intl.NumberFormat("ru-RU", { maximumSignificantDigits: 17 });
  const costs = new Intl.NumberFormat("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const text = new Intl.Collator("ru");
  const columns = [
    { label: "Дата запуска", value: run => Date.parse(run.startedAt), format: dates.format },
    { label: "Длительность", title: "Время выполнения без ожидания в очереди",
      value: run => run.executionDurationSec, format: RdvReviewStatus.formatDuration },
    { label: "Пользователь", value: run => run.ownerName },
    { label: "Проект", value: run => run.projectKey },
    { label: "Задача", value: run => run.issueKey, link: issueLink },
    { label: "Модель", value: run => run.model },
    { label: "Замечания", value: run => run.criticalCount + run.majorCount + run.minorCount, format: numbers.format },
    { label: "В памяти", title: "Текущее количество записей в памяти задачи",
      value: run => run.memoryCount, format: numbers.format },
    { label: "Токены", value: run => run.tokenUsage, format: numbers.format },
    { label: "Стоимость", value: run => run.opencodeCost, format: costs.format }
  ];
  let sort = columns[0];
  let descending = true;
  let runs = [];
  let api;
  let disconnected = false;

  function issueLink({ jiraOrigin, issueKey }) {
    const url = RdvIssue.issueUrl(jiraOrigin, issueKey);
    if (!url) return null;
    const link = document.createElement("a");
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  }

  function compare(left, right) {
    const a = sort.value(left);
    const b = sort.value(right);
    if (a == null || b == null) return Number(a == null) - Number(b == null);
    const order = typeof a === "number" ? a - b : text.compare(a, b);
    return descending ? -order : order;
  }

  function render() {
    for (const column of columns) {
      const active = sort === column;
      column.button.textContent = column.label + (active ? (descending ? " ▼" : " ▲") : "");
      if (active) column.header.setAttribute("aria-sort", descending ? "descending" : "ascending");
      else column.header.removeAttribute("aria-sort");
    }
    body.replaceChildren();
    for (const run of runs.sort(compare)) {
      const row = document.createElement("tr");
      for (const column of columns) {
        const cell = document.createElement("td");
        const value = column.value(run);
        const link = column.link?.(run);
        const target = link || cell;
        target.textContent = value == null ? "—" : column.format ? column.format(value) : value;
        if (link) cell.append(link);
        row.append(cell);
      }
      body.append(row);
    }
  }

  for (const column of columns) {
    const header = column.header = document.createElement("th");
    const button = column.button = document.createElement("button");
    header.scope = "col";
    button.type = "button";
    if (column.title) button.title = column.title;
    button.addEventListener("click", () => {
      descending = sort === column && !descending;
      sort = column;
      render();
    });
    header.append(button);
    headers.append(header);
  }

  function display(rows, notice) {
    runs = rows;
    render();
    table.hidden = !rows.length;
    message.textContent = notice;
    message.hidden = !notice;
  }

  function disconnect(notice) {
    disconnected = true;
    refresh.disabled = true;
    display([], notice);
  }

  chrome.storage.onChanged.addListener((changes, area) => {
    if (RdvLocalReviewApi.serviceConnectionChanged(changes, area)) {
      disconnect("Подключение изменилось. Откройте аналитику заново из расширения.");
    }
  });

  async function load() {
    if (disconnected) return;
    refresh.disabled = true;
    try {
      if (!api) {
        api = await RdvLocalReviewApi.LocalReviewApi.connectForServicePage(chrome.storage.local, connection, "canViewAnalytics");
        if (disconnected) return;
      }
      const result = await api.getReviewAnalytics();
      if (disconnected) return;
      if (!result?.ok || !Array.isArray(result.runs)) throw new Error("Некорректный ответ сервиса.");
      for (const run of result.runs) {
        run.memoryCount = result.memoryCountByIssue?.[run.issueKey] ?? null;
      }
      display(result.runs, result.runs.length ? "" : "Пока нет успешных ревью.");
    } catch (error) {
      if (disconnected) return;
      if (RdvLocalReviewApi.servicePageAccessLost(error)) {
        disconnect(error.message);
        return;
      }
      display([], error.status === 404
        ? "Этот сервис не поддерживает аналитику. Обновите сервис."
        : "Не удалось прочитать аналитику. Нажмите «Обновить».");
    } finally {
      refresh.disabled = disconnected;
    }
  }

  refresh.addEventListener("click", load);
  return load();
});
