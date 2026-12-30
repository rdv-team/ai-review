(function artifactPageUtilsMain(root) {
  "use strict";

  function jobIdFromLocation(locationRef) {
    const params = new URL(locationRef.href).searchParams;
    return params.get("jobId") || "";
  }

  function issueKeyFromLocation(locationRef) {
    const params = new URL(locationRef.href).searchParams;
    return params.get("issueKey") || "";
  }

  function resolveArtifactLabel({ issueKeyFromUrl, issueKeyFromApi, jobId }) {
    const fromUrl = typeof issueKeyFromUrl === "string" ? issueKeyFromUrl.trim() : "";
    if (fromUrl) {
      return fromUrl;
    }
    const fromApi = typeof issueKeyFromApi === "string" ? issueKeyFromApi.trim() : "";
    if (fromApi) {
      return fromApi;
    }
    return jobId || "";
  }

  function buildReportPageTitle(label) {
    return label ? `[${label}] Отчет ревью` : "Отчет ревью";
  }

  function buildReasoningPageTitle(label) {
    return label ? `[${label}] Рассуждения ревью` : "Рассуждения ревью";
  }

  function bindTabButton(button, open) {
    button.addEventListener("click", () => open({ button, background: false }));
    button.addEventListener("mousedown", (event) => {
      if (event.button === 1) event.preventDefault();
    });
    button.addEventListener("auxclick", (event) => {
      if (event.button !== 1) return;
      event.preventDefault();
      if (!button.hidden && !button.disabled) return open({ button, background: true });
    });
  }

  function buildTabCreateOptions({ url, openerTabId, background }) {
    const options = { url, active: !background };
    if (typeof openerTabId === "number") {
      options.openerTabId = openerTabId;
    }
    return options;
  }

  function buildArtifactPagePath(pageName, jobId, issueKey, connection) {
    const params = new URLSearchParams();
    params.set("jobId", jobId);
    const normalizedIssueKey = typeof issueKey === "string" ? issueKey.trim() : "";
    if (normalizedIssueKey) {
      params.set("issueKey", normalizedIssueKey);
    }
    if (connection) params.set("serviceConnection", connection);
    return `${pageName}?${params.toString()}`;
  }

  function buildReportPageUrl(jobId, runtime, issueKey, connection) {
    const path = buildArtifactPagePath("report.html", jobId, issueKey, connection);
    if (runtime && typeof runtime.getURL === "function") {
      return runtime.getURL(path);
    }
    return path;
  }

  function buildReasoningPageUrl(jobId, runtime, issueKey, connection) {
    const path = buildArtifactPagePath("reasoning.html", jobId, issueKey, connection);
    if (runtime && typeof runtime.getURL === "function") {
      return runtime.getURL(path);
    }
    return path;
  }

  function applyArtifactPageTitle(titleElement, kind, label) {
    const text = kind === "reasoning" ? buildReasoningPageTitle(label) : buildReportPageTitle(label);
    if (typeof document !== "undefined") {
      document.title = `${text} · RDV AIR`;
    }
    if (titleElement) {
      titleElement.textContent = text;
    }
    return text;
  }

  function attachPanelResizer(workspace, separator, windowRef = window, {
    minimum = 280, maximum = 720, minRight = 480, defaultWidth = () => 400
  } = {}) {
    if (!separator) return;
    let preferred = null;
    let width, limit;
    let drag = null;

    function layout() {
      const available = workspace.getBoundingClientRect().width - 18 - minRight;
      limit = Math.max(minimum, Math.min(maximum, Math.floor(available)));
      setWidth(preferred ?? defaultWidth());
    }
    function setWidth(next) {
      width = Math.round(Math.max(minimum, Math.min(limit, next)));
      workspace.style.setProperty("--panel-width", `${width}px`);
      separator.setAttribute("aria-valuemin", String(minimum));
      separator.setAttribute("aria-valuemax", String(limit));
      separator.setAttribute("aria-valuenow", String(width));
      separator.setAttribute("aria-valuetext", `${width} px`);
    }
    function chooseWidth(next) {
      setWidth(next);
      preferred = width;
    }
    separator.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || event.isPrimary === false) return;
      event.preventDefault();
      drag = { pointerId: event.pointerId, x: event.clientX, width };
      separator.setPointerCapture(event.pointerId);
      workspace.classList.add("resizing");
    });
    separator.addEventListener("pointermove", (event) => {
      if (drag && event.pointerId === drag.pointerId) chooseWidth(drag.width + event.clientX - drag.x);
    });
    function stopDrag(event) {
      if (!drag || event.pointerId !== drag.pointerId) return;
      drag = null;
      workspace.classList.remove("resizing");
      if (separator.hasPointerCapture(event.pointerId)) separator.releasePointerCapture(event.pointerId);
    }
    for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) separator.addEventListener(type, stopDrag);
    separator.addEventListener("dblclick", () => {
      preferred = null;
      layout();
    });
    separator.addEventListener("keydown", (event) => {
      const next = { ArrowLeft: width - 20, ArrowRight: width + 20, Home: minimum, End: limit }[event.key];
      if (next == null) return;
      event.preventDefault();
      chooseWidth(next);
    });
    windowRef.addEventListener("resize", layout);
    layout();
  }

  const utils = {
    bindTabButton,
    buildTabCreateOptions,
    attachPanelResizer,
    jobIdFromLocation,
    issueKeyFromLocation,
    resolveArtifactLabel,
    buildReportPageTitle,
    buildReasoningPageTitle,
    buildArtifactPagePath,
    buildReportPageUrl,
    buildReasoningPageUrl,
    applyArtifactPageTitle,
  };

  root.RdvArtifactPageUtils = utils;
  if (typeof module !== "undefined") {
    module.exports = utils;
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
