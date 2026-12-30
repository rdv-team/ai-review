/* global chrome, RdvLocalReviewApi */
(function usersPage() {
  "use strict";

  const roles = { reviewer: "Ревьюер", viewer: "Аудитор", admin: "Администратор", superuser: "Суперпользователь" };

  function element(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
  }

  async function init() {
    const $ = document.getElementById.bind(document);
    const panel = $("usersPanel");
    const form = $("userForm");
    const dialog = $("tokenDialog");
    const controls = $("userControls");
    const status = $("userStatus");
    const message = $("pageMessage");
    let api;
    let directory = null;
    const unrestricted = (role) => directory.rolePermissions[role].allProjects === true;
    let selected = null;
    let disposed = false;

    function clearToken() {
      $("issuedToken").textContent = "";
      $("tokenOwner").textContent = "";
      $("copyStatus").textContent = "";
      $("ownTokenNotice").hidden = true;
    }

    function closeToken() {
      clearToken();
      if (dialog.open) dialog.close();
    }

    function resetForm() {
      selected = null;
      form.hidden = true;
      $("userName").value = "";
      $("userRole").replaceChildren();
      $("userProjects").replaceChildren();
      $("userActive").checked = false;
      $("rotateToken").hidden = true;
    }

    function dispose(notice) {
      disposed = true;
      panel.hidden = true;
      message.hidden = !notice;
      message.textContent = notice || "";
      message.className = "message error";
      directory = null;
      resetForm();
      $("userList").replaceChildren();
      status.textContent = "";
      closeToken();
    }

    function showToken(name, token, own) {
      $("tokenOwner").textContent = name;
      $("ownTokenNotice").hidden = !own;
      $("issuedToken").textContent = token;
      dialog.showModal();
    }

    async function run(operation, issuing = false) {
      if (disposed || controls.disabled || dialog.open) return;
      controls.disabled = true;
      status.textContent = "Подождите…";
      try {
        await operation();
      } catch (error) {
        if (disposed) return;
        if (RdvLocalReviewApi.servicePageAccessLost(error)) {
          dispose(error.message);
        } else if (error.body?.error?.code === "users_write_failed") {
          status.textContent = error.message;
        } else if (issuing && (!error.status || error.status >= 500)) {
          status.textContent = "Результат выпуска неизвестен. Обновите список и при необходимости сгенерируйте новый токен.";
        } else {
          status.textContent = error.status ? error.message : "Не удалось связаться с сервисом.";
        }
      } finally {
        if (!disposed) controls.disabled = false;
      }
    }

    function displayName(user) {
      return directory.users.some(other => other.id !== user.id && other.name === user.name)
        ? `${user.name} (${user.id})` : user.name;
    }

    function renderList() {
      $("userList").replaceChildren();
      for (const user of directory.users) {
        const row = document.createElement("div");
        const info = element("strong", displayName(user) + (user.id === directory.currentUserId ? " · Вы" : ""));
        const projects = unrestricted(user.role) ? "Все проекты" : user.projects.join(", ") || "Нет проектов";
        info.append(element("small", [roles[user.role], projects, user.active ? "Активен" : "Отключён"].join(" · ")));
        const edit = element("button", "Изменить");
        edit.type = "button";
        edit.className = "secondary";
        edit.onclick = () => editUser(user);
        row.append(info, edit);
        $("userList").append(row);
      }
    }

    function refresh() {
      return run(async () => {
        resetForm();
        const data = await api.listUsers();
        if (disposed) return;
        directory = data;
        renderList();
        $("addUser").disabled = false;
        status.textContent = "";
      });
    }

    function updateProjects() {
      const all = unrestricted($("userRole").value);
      $("allProjects").hidden = !all;
      $("projectChoices").hidden = all;
    }

    function editUser(user) {
      if (disposed || !directory || controls.disabled) return;
      resetForm();
      selected = user;
      $("userName").value = user?.name || "";
      $("userActive").checked = user?.active ?? true;
      $("rotateToken").hidden = !user;
      for (const [role, title] of Object.entries(roles)) {
        if (role === "superuser" && user?.role !== role) continue;
        const option = element("option", title);
        option.value = role;
        $("userRole").append(option);
      }
      $("userRole").value = user?.role || "reviewer";
      const assigned = user?.projects || [];
      for (const prefix of new Set([...directory.projectPrefixes, ...assigned])) {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.value = prefix;
        input.checked = assigned.includes(prefix);
        label.append(input, prefix);
        $("userProjects").append(label);
      }
      updateProjects();
      status.textContent = "";
      form.hidden = false;
      $("userName").focus();
    }

    form.onsubmit = (event) => {
      event.preventDefault();
      if (form.hidden) return;
      const profile = { name: $("userName").value.trim(), role: $("userRole").value, active: $("userActive").checked };
      if (!unrestricted(profile.role)) {
        profile.projects = Array.from($("userProjects").querySelectorAll("input:checked"), box => box.value);
      }
      if (selected) profile.id = selected.id;
      return run(async () => {
        const result = await api.saveUser(profile);
        if (disposed) return;
        if (!selected && (!result?.id || !result.token)) throw new Error();
        if (selected && selected.id === directory.currentUserId &&
            (!profile.active || directory.rolePermissions[profile.role].canManageUsers !== true)) {
          dispose("Права изменились. Откройте страницу заново из расширения.");
          return;
        }
        const user = { projects: [], ...profile };
        if (selected) {
          Object.assign(selected, user);
        } else {
          user.id = result.id;
          directory.users.push(user);
          showToken(displayName(user), result.token, false);
        }
        resetForm();
        renderList();
        status.textContent = "Пользователь сохранён.";
      }, !selected);
    };

    $("rotateToken").onclick = async () => {
      if (!selected || $("rotateToken").disabled || controls.disabled || dialog.open) return;
      const name = displayName(selected);
      const own = selected.id === directory.currentUserId;
      const warning = own ? " Вам потребуется подключиться заново." : "";
      if (!window.confirm(`Заменить токен пользователя «${name}»? Прежний токен сразу перестанет действовать.${warning}`)) return;
      return run(async () => {
        const result = await api.rotateUserToken(selected.id);
        if (disposed) return;
        if (!result?.token) throw new Error();
        status.textContent = "Токен заменён.";
        if (own) dispose("Сохраните новый токен в разделе «Сервис» → «Подключение».");
        showToken(name, result.token, own);
      }, true);
    };
    $("copyToken").onclick = async () => {
      if (!dialog.open) return;
      try {
        await navigator.clipboard.writeText($("issuedToken").textContent);
        if (dialog.open) $("copyStatus").textContent = "Скопировано";
      } catch {
        if (dialog.open) $("copyStatus").textContent = "Не удалось скопировать. Выделите токен вручную.";
      }
    };
    $("closeToken").onclick = closeToken;
    dialog.onclose = clearToken;
    dialog.oncancel = clearToken;
    $("userRole").onchange = updateProjects;
    $("addUser").onclick = () => editUser(null);
    $("cancelUser").onclick = resetForm;
    $("refreshUsers").onclick = refresh;
    window.addEventListener("pagehide", () => dispose());
    chrome.storage.onChanged.addListener((changes, area) => {
      if (RdvLocalReviewApi.serviceConnectionChanged(changes, area)) {
        dispose("Подключение изменилось. Откройте страницу заново из расширения.");
      }
    });

    try {
      const connection = RdvLocalReviewApi.pageConnection(window.location);
      const client = await RdvLocalReviewApi.LocalReviewApi.connect(chrome.storage.local, connection);
      if (disposed) return;
      if (!client.access.canManageUsers) {
        dispose("Для этого подключения управление пользователями недоступно.");
        return;
      }
      api = client.api;
      message.hidden = true;
      panel.hidden = false;
      return refresh();
    } catch (error) {
      if (!disposed) dispose(error.message);
    }
  }

  if (typeof document !== "undefined") document.addEventListener("DOMContentLoaded", init);
  if (typeof module !== "undefined") module.exports = { init };
})();
