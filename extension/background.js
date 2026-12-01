"use strict";

if (typeof importScripts === "function") {
  importScripts("page.js", "actions.js");
}

const api = globalThis.browser ?? chrome;
const toolbar = api.action ?? api.browserAction;
const engine = api.runtime.getURL("").startsWith("moz-extension:") ? "firefox" : "chromium";
let current;
let lastError = "";

function status() {
  return { ok: true, engine, phase: current?.phase ?? "idle", error: lastError };
}

function publishStatus() {
  const text = current?.phase === "active" ? "ON" : "";
  void toolbar.setBadgeText({ text }).catch(() => {});
  void api.runtime.sendMessage({ type: "state", state: status() }).catch(() => {});
}

async function post(session, path, body, options = {}) {
  const headers = { "Content-Type": "application/json" };
  if (session.token) headers.Authorization = "Bearer " + session.token;
  const response = await fetch(session.base + path, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
    credentials: "omit",
    redirect: "error",
    cache: "no-store",
    signal: options.signal ?? AbortSignal.any([session.controller.signal, AbortSignal.timeout(20000)]),
  });
  if (!response.ok) {
    throw new Error("本地桥拒绝了请求（HTTP " + response.status + "）。请在 Vanora 重新配对。");
  }
  return response.json();
}

function end(session, error = "") {
  if (current !== session) return;
  current = undefined;
  lastError = error;
  session.controller.abort();
  session.actions?.dispose();
  publishStatus();
  if (session.token) {
    // Revocation is local and immediate even when the bridge has already exited.
    void post(session, "/disconnect", {}, { signal: AbortSignal.timeout(2500) }).catch(() => {});
  }
}

async function poll(session) {
  try {
    while (current === session) {
      // Check the loopback grant during idle polls as users can revoke site access
      // while paired. The extension API call also resets Chromium's worker idle timer.
      if (!await api.permissions.contains({ origins: ["http://127.0.0.1/*"] })) {
        throw new Error("扩展已失去访问本地桥的权限。");
      }
      const command = await post(session, "/poll", {});
      if (current !== session) return;
      if (command.id === undefined) continue;

      let reply;
      try {
        const result = await session.actions.execute(command.request);
        reply = { id: command.id, result };
      } catch (error) {
        reply = { id: command.id, error: {
          code: error.code ?? "protocol_error",
          message: String(error.message ?? error).slice(0, 512),
          delivery: error.delivery ?? "unknown",
        } };
      }
      if (current === session) await post(session, "/reply", reply);
    }
  } catch (error) {
    end(session, "与 Vanora 的连接已结束。" + error.message);
  }
}

async function connect({ code, tabId }) {
  if (current) throw new Error("此浏览器已有配对。请先断开连接。");
  const match = /^(\d{1,5})-[0-9a-f]{32}$/.exec(code);
  const port = Number(match?.[1]);
  if (!(port > 0 && port <= 65535)) throw new Error("请输入 Vanora 显示的完整配对码。");
  if (!Number.isInteger(tabId)) throw new Error("请选择要共享的网页。");

  const session = {
    phase: "connecting",
    base: "http://127.0.0.1:" + port,
    controller: new AbortController(),
  };
  current = session;
  lastError = "";
  try {
    const tab = await api.tabs.get(tabId);
    if (current !== session) throw new Error("配对已取消。");
    const url = new URL(tab.url);
    if (tab.incognito || !["https:", "http:"].includes(url.protocol) || url.username || url.password) {
      throw new Error("请在普通窗口中打开要共享的 HTTP 或 HTTPS 网页。");
    }
    session.actions = VanoraActions.create(engine, tab);
    const registration = await post(session, "/pair", { code, engine });
    if (typeof registration.token !== "string" || !registration.token) {
      throw new Error("本地桥未返回连接凭据。");
    }
    session.token = registration.token;
    if (current !== session) throw new Error("配对已取消。");
    session.phase = "active";
    publishStatus();
    void poll(session);
    return status();
  } catch (error) {
    end(session, error.message);
    throw error;
  }
}

api.runtime.onMessage.addListener((request, sender, respond) => {
  // Only this extension's popup can grant access to a tab.
  if (sender.id !== api.runtime.id || sender.url?.split(/[?#]/, 1)[0] !== api.runtime.getURL("popup.html")) {
    return false;
  }
  if (request?.type === "connect") {
    connect(request).then(respond, error => respond({ ok: false, error: error.message }));
    return true;
  }
  if (request?.type === "disconnect" && current) end(current);
  if (request?.type === "status" || request?.type === "disconnect") respond(status());
  return false;
});

publishStatus();
