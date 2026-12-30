/* global chrome, hljs */
(function changesPage(root) {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const kinds = { added: "Добавлен", deleted: "Удалён", modified: "Изменён" };

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function matchesPath(path, query) {
    const mask = query.trim().toLowerCase().replaceAll("\\", "/");
    const full = path.toLowerCase();
    if (!mask.includes("*")) return full.includes(mask);
    // Match literal fragments in order. Never interpret a user's mask as a regexp.
    const fragments = mask.split("*");
    const first = fragments.shift(), last = fragments.pop();
    const target = mask.includes("/") ? full : full.split("/").pop();
    if (!target.startsWith(first) || !target.endsWith(last)) return false;
    let offset = first.length;
    for (const fragment of fragments) {
      const index = target.indexOf(fragment, offset);
      if (index < 0) return false;
      offset = index + fragment.length;
    }
    return offset <= target.length - last.length;
  }

  function fileTree(files) {
    const branch = () => ({ folders: new Map(), files: [] });
    const tree = branch();
    for (const file of files) {
      const parts = file.path.split("/");
      const name = parts.pop();
      let parent = tree;
      for (const part of parts) {
        if (!parent.folders.has(part)) parent.folders.set(part, branch());
        parent = parent.folders.get(part);
      }
      parent.files.push({ name, file });
    }
    return tree;
  }

  function stats({ added, removed }) {
    const group = element("span", "stats");
    if (added != null) {
      group.append(element("span", "plus", "+" + added), element("span", "minus", "−" + removed));
    }
    return group;
  }

  function drawTree(parent, tree, select) {
    for (let [name, folder] of tree.folders) {
      while (!folder.files.length && folder.folders.size === 1) {
        const [part, next] = folder.folders.entries().next().value;
        name += "/" + part;
        folder = next;
      }
      const details = element("details");
      details.open = true;
      const summary = element("summary");
      summary.append(element("span", "folder", name));
      details.append(summary);
      drawTree(details, folder, select);
      parent.append(details);
    }
    for (const { name, file } of tree.files) {
      const button = element("button", "entry " + file.kind);
      button.title = file.path + " · " + kinds[file.kind];
      button.dataset.id = file.id;
      button.append(element("span", "name", name), stats(file));
      button.addEventListener("click", () => select(file, button));
      parent.append(button);
    }
  }

  function diffRows(lines) {
    let old = 0, current = 0;
    return lines.map((line) => {
      const sign = line[0];
      if (sign === "\\") return { sign, text: "Нет перевода строки в конце файла" };
      return {
        sign, text: line.slice(1),
        before: sign === "+" ? "" : ++old,
        after: sign === "-" ? "" : ++current
      };
    });
  }

  // Group adjacent unchanged lines, leaving context only on edges next to edits.
  function visibleRows(rows) {
    const result = [];
    let i = 0;
    while (i < rows.length) {
      if (rows[i].sign !== " ") {
        result.push(rows[i++]);
        continue;
      }
      const start = i;
      while (i < rows.length && rows[i].sign === " ") i++;
      const from = start === 0 ? start : start + 3;
      const to = i === rows.length ? i : i - 3;
      if (from >= to) result.push(...rows.slice(start, i));
      else result.push(...rows.slice(start, from), { hidden: rows.slice(from, to) }, ...rows.slice(to, i));
    }
    return result;
  }

  function registerBsl() {
    hljs.registerLanguage("bsl", () => ({
      case_insensitive: true,
      keywords: {
        $pattern: /[a-zA-Zа-яА-ЯёЁ_][\wа-яА-ЯёЁ]*/,
        keyword: "Если Тогда Иначе ИначеЕсли КонецЕсли Процедура КонецПроцедуры Функция КонецФункции " +
          "Возврат Экспорт Перем Знач Для Каждого Из По Пока Цикл КонецЦикла Прервать Продолжить " +
          "Попытка Исключение КонецПопытки ВызватьИсключение Новый И Или Не В Перейти Асинх Ждать " +
          "If Then Else ElsIf EndIf Procedure EndProcedure Function EndFunction Export Return Var " +
          "For Each In To While Do EndDo Break Continue Try Except EndTry Raise New And Or Not",
        literal: "Истина Ложь Неопределено Null True False Undefined"
      },
      contains: [
        { scope: "comment", begin: /\/\//, end: /$/ },
        { scope: "string", begin: /"/, end: /"/, contains: [{ match: /""/ }] },
        { scope: "meta", begin: /^\s*[&#]/, end: /$/ },
        { scope: "number", match: /\b\d+(\.\d+)?\b/ }
      ]
    }));
  }

  function drawLine(row, language) {
    if (row.sign === "\\") return element("div", "note", row.text);
    const line = element("div", "line " + (row.sign === "+" ? "insert" : row.sign === "-" ? "delete" : ""));
    const code = element("span", "code");
    if (language && row.text.length < 4096) {
      code.innerHTML = hljs.highlight(row.text, { language }).value;
    } else {
      code.textContent = row.text;
    }
    line.append(element("span", "number", row.before), element("span", "number", row.after),
      element("span", "sign", row.sign), code);
    return line;
  }

  async function drawDiff(lines, path, signal) {
    const extension = path.split(".").pop().toLowerCase();
    const language = ["bsl", "xml"].includes(extension) ? extension : null;
    const diff = $("diff");
    const rows = visibleRows(diffRows(lines));
    for (const [index, row] of rows.entries()) {
      // Yield during large additions so another file can be selected immediately.
      if (index && index % 250 === 0) {
        await new Promise(requestAnimationFrame);
        if (signal.aborted) return;
      }
      if (!row.hidden) {
        diff.append(drawLine(row, language));
        continue;
      }
      const expand = element("button", "expand");
      function updateLabel() {
        const last = row.hidden[Math.min(row.hidden.length, 200) - 1];
        expand.textContent = "↕   Показать строки " + row.hidden[0].after + "–" + last.after;
      }
      updateLabel();
      expand.addEventListener("click", () => {
        const block = document.createDocumentFragment();
        for (const item of row.hidden.splice(0, 200)) block.append(drawLine(item, language));
        if (row.hidden.length) {
          expand.before(block);
          updateLabel();
        } else expand.replaceWith(block);
      });
      diff.append(expand);
    }
  }

  function message(text) {
    $("diff").replaceChildren();
    $("message").textContent = text;
    $("message").hidden = !text;
    $("viewport").scrollTo(0, 0);
  }

  function showFiles(api, jobId, files) {
    const tree = $("tree"), filter = $("filter"), header = $("file");
    const totals = { added: 0, removed: 0 };
    for (const file of files) {
      totals.added += file.added || 0;
      totals.removed += file.removed || 0;
    }
    $("totals").append(stats(totals));
    let selected, pending;
    async function select(file, button) {
      tree.querySelector("[aria-current]")?.removeAttribute("aria-current");
      button.setAttribute("aria-current", "true");
      if (selected === file) return;
      selected = file;
      pending?.abort();
      pending = new AbortController();
      const { signal } = pending;
      header.hidden = false;
      header.replaceChildren(element("span", "path", file.path), element("span", "kind " + file.kind, kinds[file.kind]), stats(file));
      message("Загружаем файл…");
      try {
        const data = await api.getChanges(jobId, file.id, signal);
        if (signal.aborted) return;
        message(data.notice || (data.lines.length ? "" : "Нет текстовых изменений."));
        if (data.lines?.length) await drawDiff(data.lines, file.path, signal);
      } catch (error) {
        if (signal.aborted) return;
        selected = null;
        if (root.RdvLocalReviewApi.accessLost(error) || error.code === "stale_connection"
            || error.body?.error?.code === "changes_updated") {
          tree.replaceChildren();
          $("totals").replaceChildren();
          $("count").textContent = "";
          filter.value = "";
          filter.disabled = true;
          header.replaceChildren();
          header.hidden = true;
        }
        message(error.message);
      }
    }

    function filterTree() {
      const matches = files.filter((file) => matchesPath(file.path, filter.value));
      $("count").textContent = matches.length === files.length ? files.length : matches.length + " из " + files.length;
      tree.replaceChildren();
      if (!matches.length) {
        pending?.abort();
        selected = null;
        header.hidden = true;
        message(files.length ? "Нет файлов по этому запросу." : "В комплекте нет изменений.");
        return;
      }
      drawTree(tree, fileTree(matches), select);
      const current = selected && tree.querySelector('[data-id="' + CSS.escape(selected.id) + '"]');
      (current || tree.querySelector(".entry")).click();
    }
    filter.disabled = !files.length;
    filter.addEventListener("input", filterTree);
    filterTree();
  }

  async function init() {
    try {
      const utils = root.RdvArtifactPageUtils, client = root.RdvLocalReviewApi;
      utils.attachPanelResizer($("workspace"), $("panelResizer"), window, {
        minimum: 220, maximum: Infinity, minRight: 420,
        defaultWidth: () => Math.min(460, Math.max(300, window.innerWidth * 0.28))
      });
      const jobId = utils.jobIdFromLocation(location);
      if (!jobId) throw new Error("Не указано задание.");
      const { api } = await client.LocalReviewApi.connect(chrome.storage.local, client.pageConnection(location));
      const { issueKey, files } = await api.getChanges(jobId);
      $("issue").textContent = issueKey;
      $("issue").hidden = !issueKey;
      document.title = "[" + (issueKey || jobId) + "] Изменения · RDV AIR";
      registerBsl();
      showFiles(api, jobId, files);
    } catch (error) {
      message(error.message);
    }
  }

  if (typeof document !== "undefined") document.addEventListener("DOMContentLoaded", init);
  if (typeof module !== "undefined") module.exports = { matchesPath, diffRows, visibleRows };
})(typeof globalThis !== "undefined" ? globalThis : window);
