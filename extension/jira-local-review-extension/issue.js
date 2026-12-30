(function attachIssue(root) {
  "use strict";

  const BROWSE_PATH = "/browse/";
  const ISSUE_KEY = "[A-Z][A-Z0-9]+-[0-9]+";
  const ISSUE_RE = new RegExp("^" + ISSUE_KEY + "$");
  const ISSUE_PATH_RE = new RegExp("^" + BROWSE_PATH + "(" + ISSUE_KEY + ")/?$", "i");

  function parseIssueFromUrl(rawUrl) {
    let url;
    try {
      url = new URL(rawUrl);
    } catch (_error) {
      return { ok: false, detailStatus: "not_jira_issue", issueKey: null, projectKey: null };
    }
    const match = ISSUE_PATH_RE.exec(url.pathname);
    if (url.protocol !== "https:" || url.port === "0" || !match) {
      return { ok: false, detailStatus: "not_jira_issue", issueKey: null, projectKey: null };
    }
    const issueKey = match[1].toUpperCase();
    return {
      ok: true,
      detailStatus: "issue_detected",
      issueKey,
      projectKey: issueKey.split("-", 1)[0],
      url: url.href
    };
  }

  function isJiraIssueUrl(rawUrl) {
    return parseIssueFromUrl(rawUrl).ok;
  }

  function issueUrl(origin, issueKey) {
    if (!/^https:\/\/[^/?#@\\\s]+$/i.test(origin)) return null;
    const parsed = parseIssueFromUrl(origin + BROWSE_PATH + issueKey);
    return parsed.ok && parsed.issueKey === issueKey ? parsed.url : null;
  }

  const api = { ISSUE_RE, parseIssueFromUrl, isJiraIssueUrl, issueUrl };
  root.RdvIssue = api;
  if (typeof module !== "undefined") {
    module.exports = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : window);
