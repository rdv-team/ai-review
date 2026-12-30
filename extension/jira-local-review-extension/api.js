(function attachApi(root) {
  "use strict";

  const DEFAULT_PORT = 8765;
  const DEFAULT_TIMEOUT_SEC = 1800;
  const CONNECTION_TIMEOUT_MS = 10000;
  const CONNECTION_KEYS = ["serviceUrl", "servicePort", "serviceToken", "serviceConnectionId"];

  function serviceError(code, message) {
    return Object.assign(new Error(message), { code });
  }

  function parseServiceUrl(value) {
    const invalid = () => Object.assign(serviceError(
      "invalid_service_url", "Введите базовый адрес HTTP или HTTPS без логина, параметров и фрагмента. Можно указать порт и путь."
    ), { value });
    const input = typeof value === "string" ? value.trim() : "";
    const match = /^https?:\/\/([^\s/@?#\\]+)(\/[^\s?#\\]*)?$/i.exec(input);
    if (!match || match[1].endsWith(":")) throw invalid();
    try {
      // Check the raw path before URL can silently resolve dot segments.
      const path = (match[2] || "").replace(/\/$/, "");
      for (const part of path.split("/").slice(1)) {
        const segment = decodeURIComponent(part);
        if (!segment || segment === "." || segment === ".." || /[/\\%\x00-\x1f\x7f]/.test(segment)) throw invalid();
      }
      const url = new URL(input);
      const dnsName = /^[a-z\d](?:[a-z\d-]{0,61}[a-z\d])?(?:\.[a-z\d](?:[a-z\d-]{0,61}[a-z\d])?)*\.?$/i;
      if ((!dnsName.test(url.hostname) && !url.hostname.startsWith("[")) || url.port === "0") throw invalid();
      return { protocol: url.protocol, hostname: url.hostname, baseUrl: url.href.replace(/\/$/, "") };
    } catch {
      throw invalid();
    }
  }

  function hasLocalHostPermission(url) {
    return url.protocol === "http:" && ["localhost", "127.0.0.1"].includes(url.hostname);
  }

  async function getServiceSettings(storage, expectedConnection) {
    const stored = await storage.get([...CONNECTION_KEYS, "discussionDirectory"]);
    const url = parseServiceUrl(Object.hasOwn(stored, "serviceUrl")
      ? stored.serviceUrl : `http://127.0.0.1:${stored.servicePort || DEFAULT_PORT}`).baseUrl;
    const connection = JSON.stringify([url, stored.serviceConnectionId || ""]);
    if (expectedConnection === null ? Boolean(stored.serviceConnectionId)
      : expectedConnection !== undefined && connection !== expectedConnection) {
      throw serviceError("stale_connection", "Подключение к сервису изменилось. Откройте страницу заново из расширения.");
    }
    return { url, token: stored.serviceToken || "", connection, discussionDirectory: stored.discussionDirectory || "" };
  }

  async function saveServiceConnection(chromeRef, address, token, directory = "") {
    const url = parseServiceUrl(address);
    const discussionDirectory = directory.trim();
    if (discussionDirectory && (!/^(?:[a-z]:[\\/]|\/(?![\\/]))/i.test(discussionDirectory) || /[\x00-\x1f\x7f]/.test(discussionDirectory))) {
      throw serviceError("invalid_discussion_directory", "Укажите полный путь к локальному каталогу обсуждений.");
    }
    // Chrome требует вызвать request непосредственно из обработчика клика.
    if (!hasLocalHostPermission(url)) {
      const granted = await chromeRef.permissions.request({ origins: [`${url.protocol}//${url.hostname}/*`] })
        .catch(() => false);
      if (!granted) throw serviceError("permission_denied", "Разрешите Chrome доступ к адресу сервиса.");
    }
    const storage = chromeRef.storage.local;
    const previous = await getServiceSettings(storage).catch((error) => {
      if (error.code !== "invalid_service_url") throw error;
      return null;
    });
    const sameAddress = previous?.url === url.baseUrl;
    const settings = { serviceUrl: url.baseUrl, serviceToken: token.trim() || (sameAddress ? previous.token : ""), discussionDirectory };
    if (!sameAddress || previous.token.trim() !== settings.serviceToken.trim()) {
      settings.serviceConnectionId = root.crypto.randomUUID();
    }
    await storage.set(settings);
    return settings;
  }

  function reviewCacheKey(connection, issueKey) {
    return `review:${connection}:${issueKey}`;
  }

  function accessLost(error) {
    return ["incompatible_service", "invalid_token", "project_access_denied", "users_unavailable", "service_access_denied"].includes(error.code);
  }

  function serviceConnectionChanged(changes, area) {
    return area === "local" && CONNECTION_KEYS.some(key => changes[key]);
  }

  function servicePageAccessLost(error) {
    return error.status === 403 || accessLost(error) || ["stale_connection", "invalid_service_url"].includes(error.code);
  }

  async function clearIssueCache(storage, connection, issueKey) {
    const key = reviewCacheKey(connection, issueKey);
    await storage.remove([key, `mr:${key}`]);
  }

  function isConfigMissing(error) {
    return error.status === 404 && error.body?.error?.code === "config_missing";
  }

  function serviceUnavailable() {
    return serviceError("service_unavailable", "Сервис недоступен. Повторите попытку позже.");
  }

  function incompatibleService() {
    return serviceError("incompatible_service", "Несовместимый сервис. Обновите его до версии с персональным доступом.");
  }

  function projectConfigMissingMessage(prefix, canEdit = false) {
    return canEdit
      ? `Проект ${prefix} не настроен. Нажмите «Настроить» в разделе проекта.`
      : `Проект ${prefix} не настроен. Обратитесь к администратору сервиса.`;
  }

  function requiredConfigFields(config) {
    return ["repoPath", "reviewsRoot", "branch", "remote"].filter((field) => {
      return !config || typeof config[field] !== "string" || !config[field].trim();
    });
  }

  function isConfigReady(config) {
    return requiredConfigFields(config).length === 0;
  }

  function buildReviewRequest({ context, force, timeoutSec, init, userInstruction }) {
    const payload = {
      issueKey: context.issueKey,
      projectKey: context.projectKey || context.issueKey.split("-", 1)[0],
      ide: "opencode",
      force: Boolean(force),
      timeoutSec: Number(timeoutSec || DEFAULT_TIMEOUT_SEC),
      jira: {
        url: context.url,
        title: context.title || "",
        description: context.description || ""
      }
    };
    if (init && Object.keys(init).length > 0) {
      payload.init = init;
    }
    if (typeof userInstruction === "string" && userInstruction.length > 0) {
      payload.userInstruction = userInstruction;
    }
    return payload;
  }

  class LocalReviewApi {
    static async connect(storage, expectedConnection) {
      const settings = await getServiceSettings(storage, expectedConnection);
      const api = new this(settings, storage);
      const access = await api.checkConnection();
      return { api, access };
    }

    static async connectForServicePage(storage, expectedConnection, permission) {
      const { api, access } = await this.connect(storage, expectedConnection);
      if (access[permission] !== true) {
        throw serviceError("service_access_denied", "Недостаточно прав для просмотра этой страницы.");
      }
      return api;
    }

    constructor(options = {}, storage = null) {
      this.url = parseServiceUrl(options.url ?? `http://${options.host || "127.0.0.1"}:${options.port || DEFAULT_PORT}`);
      this.token = options.token || "";
      this.connection = options.connection;
      this.storage = storage;
    }

    baseUrl() {
      return this.url.baseUrl;
    }

    async assertCurrent() {
      if (!this.storage) return { token: this.token };
      const settings = await getServiceSettings(this.storage, this.connection);
      if (settings.token !== this.token) throw serviceError("stale_connection", "Токен подключения изменился.");
      return settings;
    }

    async request(path, options = {}, timeoutMs = 0, readBody = (response) => response.json()) {
      const { token } = await this.assertCurrent();
      const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
      if (token && path !== "/health") {
        headers["X-Review-Tasks-Token"] = token;
      }
      const controller = timeoutMs ? new AbortController() : null;
      const timer = controller && setTimeout(() => controller.abort(), timeoutMs);
      let response, body;
      try {
        response = await fetch(`${this.baseUrl()}${path}`, {
          ...options, headers, redirect: "error", signal: controller?.signal || options.signal
        });
        body = response.ok ? await readBody(response) : await response.json().catch(() => null);
      } catch (error) {
        if (response && !controller?.signal.aborted && path !== "/health" && path !== "/me") throw error;
        await this.assertCurrent();
        throw serviceUnavailable();
      } finally {
        clearTimeout(timer);
      }
      await this.assertCurrent();
      if (!response.ok) {
        const code = body?.error?.code;
        // /health is public. A proxy can also reject protected requests before they reach the service.
        if (path === "/health" || (!code && [401, 403, 502, 503, 504].includes(response.status))) {
          throw Object.assign(serviceUnavailable(), { status: response.status });
        }
        const messages = {
          invalid_token: "Сервис отклонил персональный токен. Проверьте его в настройках подключения.",
          project_config_read_only: "Проект настраивает администратор сервиса.",
          project_access_denied: "Нет доступа к проекту. Обратитесь к администратору сервиса.",
          users_unavailable: "Не удалось прочитать файл пользователей. Обратитесь к администратору сервиса.",
          not_job_owner: "Отменить запуск может только инициатор.",
          review_start_forbidden: "У вас нет права запускать ревью."
        };
        let error;
        if (Object.hasOwn(messages, code)) {
          error = serviceError(code, messages[code]);
        } else if (response.status === 403) {
          error = serviceError("service_access_denied", "Недостаточно прав для доступа к сервису.");
        } else {
          error = serviceError("service_error", body?.error?.message || response.statusText);
        }
        error.status = response.status;
        error.body = body;
        throw error;
      }
      return body;
    }

    async checkConnection() {
      const health = await this.request("/health", { method: "GET", cache: "no-store" }, CONNECTION_TIMEOUT_MS);
      if (health?.ok === false || !["local", "remote"].includes(health?.deploymentMode) ||
          health.personalAccess !== true || health.tokenRequired === false) {
        throw incompatibleService();
      }
      if (!(await this.assertCurrent()).token.trim()) {
        throw serviceError("invalid_token", "Введите персональный токен в настройках сервиса.");
      }
      const me = await this.request("/me", { method: "GET", cache: "no-store" }, CONNECTION_TIMEOUT_MS)
        .catch((error) => {
          if (error.status === 404 || error.status === 405) throw incompatibleService();
          throw error;
        });
      if (me?.ok !== true || typeof me.name !== "string" || !me.name.trim()) throw incompatibleService();
      return {
        ...health,
        userName: me.name,
        allProjects: me.allProjects,
        projects: me.projects,
        canEditProjectConfig: me.canEditProjectConfig === true,
        canManageUsers: me.canManageUsers === true,
        canViewServiceEvents: me.canViewServiceEvents === true,
        canViewAnalytics: me.canViewAnalytics === true,
        canViewReasoning: me.canViewReasoning === true,
        canStartReview: me.canStartReview === true
      };
    }

    getServiceEvents(archive = 0) {
      return this.request(`/admin/events?archive=${archive}`, { method: "GET", cache: "no-store" });
    }

    getReviewAnalytics() {
      return this.request("/admin/analytics", { method: "GET", cache: "no-store" });
    }

    listUsers() {
      return this.request("/admin/users", { method: "GET", cache: "no-store" }, CONNECTION_TIMEOUT_MS);
    }

    saveUser(profile) {
      return this.request("/admin/users", {
        method: Object.hasOwn(profile, "id") ? "PUT" : "POST", cache: "no-store", body: JSON.stringify(profile)
      }, CONNECTION_TIMEOUT_MS);
    }

    rotateUserToken(id) {
      return this.request("/admin/users/token", {
        method: "POST", cache: "no-store", body: JSON.stringify({ id })
      }, CONNECTION_TIMEOUT_MS);
    }

    downloadExtension() {
      return this.request("/extension/download", { method: "GET", cache: "no-store" }, 30000, async (response) => {
        const archive = await response.blob();
        if (archive.type.split(";")[0] !== "application/zip" || !archive.size) {
          throw serviceError("invalid_archive", "Сервис не вернул ZIP с обновлением.");
        }
        return archive;
      });
    }

    getPrefixConfig(prefix) {
      return this.request(`/prefix-config/${encodeURIComponent(prefix)}`, { method: "GET" }, CONNECTION_TIMEOUT_MS);
    }

    savePrefixConfig(prefix, config) {
      return this.request(`/prefix-config/${encodeURIComponent(prefix)}`, {
        method: "PUT",
        body: JSON.stringify(config)
      });
    }

    getReviewByIssue(issueKey) {
      return this.request(`/reviews/by-issue/${encodeURIComponent(issueKey)}`, { method: "GET" }, CONNECTION_TIMEOUT_MS);
    }

    discoverMergeRequestsByIssue(issueKey) {
      return this.request(`/gitlab/merge-requests/by-issue/${encodeURIComponent(issueKey)}`, { method: "GET" });
    }

    createReview(payload) {
      return this.request("/reviews", { method: "POST", body: JSON.stringify(payload) });
    }

    getCommitCandidates(issueKey, init, refresh = true) {
      return this.request("/reviews/commit-candidates", {
        method: "POST", body: JSON.stringify({ issueKey, refresh, ...(init ? { init } : {}) })
      });
    }

    refreshStatus(jobId) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/status`, { method: "GET" });
    }

    getReviewFreshness(jobId) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/freshness`, { method: "POST" }, CONNECTION_TIMEOUT_MS);
    }

    getReport(jobId) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/report`, { method: "GET" });
    }

    getReportVersions(jobId) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/report-versions`, { method: "GET" });
    }

    getReportVersion(jobId, versionId) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/report-versions/${encodeURIComponent(versionId)}`, { method: "GET" });
    }

    getReportState(jobId) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/report-state`, { method: "GET" });
    }

    saveReportState(jobId, reportState) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/report-state`, {
        method: "PUT", body: JSON.stringify(reportState)
      });
    }

    saveReportSuggestion(jobId, suggestion) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/report-suggestion`, {
        method: "PUT", body: JSON.stringify(suggestion)
      });
    }

    getReasoning(jobId) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/reasoning`, { method: "GET" });
    }

    getAgentLog(jobId) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/agent-log`, { method: "GET", cache: "no-store" });
    }

    getChanges(jobId, fileId, signal) {
      const suffix = fileId ? `/${encodeURIComponent(fileId)}` : "";
      return this.request(`/reviews/${encodeURIComponent(jobId)}/changes${suffix}`, { cache: "no-store", signal });
    }

    cancel(jobId) {
      return this.request(`/reviews/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
    }
  }

  function pageConnection(locationRef) {
    return new URL(locationRef.href).searchParams.get("serviceConnection");
  }

  const api = {
    DEFAULT_PORT, DEFAULT_TIMEOUT_SEC, LocalReviewApi, requiredConfigFields, isConfigReady, buildReviewRequest,
    parseServiceUrl, getServiceSettings, saveServiceConnection, reviewCacheKey, isConfigMissing, pageConnection,
    projectConfigMissingMessage, accessLost, serviceConnectionChanged, servicePageAccessLost, clearIssueCache
  };
  root.RdvLocalReviewApi = api;
  if (typeof module !== "undefined") {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
