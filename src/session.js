import { api, ENGINES, engine, toolbar } from './browser.js';
import { createActions } from './actions.js';

let current;
let lastError = "";

export function status() {
  return { ok: true, engine: current?.engine ?? engine, phase: current?.phase ?? "idle", error: lastError };
}

export function publishStatus() {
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
    // Keep the status so a late reply can be discarded without tearing down a
    // healthy pairing (the bridge uses 409 for an already-finished request).
    throw Object.assign(new Error("本地桥拒绝了请求（HTTP " + response.status + "）。请在 Vanora 重新配对。"), {
      status: response.status,
    });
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

// These mirror the bridge's dispatch quotas. Control requests get their own
// slots so a group of long operations cannot prevent tabs/list from being
// polled. The bridge never exceeds these classes, so a command that arrives
// while its class is full is started rather than left with an expired deadline.
const MAX_WORK_PARALLEL = 6;
const MAX_CONTROL_PARALLEL = 2;
const MAX_TOTAL_PARALLEL = MAX_WORK_PARALLEL + MAX_CONTROL_PARALLEL;

async function dispatch(session, command) {
  let reply;
  try {
    reply = { id: command.id, result: await session.actions.execute(command.request) };
  } catch (error) {
    reply = { id: command.id, error: {
      code: typeof error?.code === "string" ? error.code : "protocol_error",
      message: String(error?.message ?? error).slice(0, 512),
      delivery: ["unknown", "delivered", "not_sent"].includes(error?.delivery) ? error.delivery : "unknown",
    } };
  }
  if (current !== session) return;
  try {
    await post(session, "/reply", reply);
  } catch (error) {
    // The caller may have cancelled or timed out while the browser was working.
    // Its late reply is harmless; only authentication/transport failures end the
    // session. In particular, do not disconnect other in-flight operations.
    if (error.status !== 409) throw error;
  }
}

async function poll(session) {
  const workInflight = new Set();
  const controlInflight = new Set();
  try {
    while (current === session) {
      // Check the loopback grant during idle polls as users can revoke site access
      // while paired. The extension API call also resets the background context's
      // idle timer, which keeps the asynchronous poll loop alive.
      if (!await api.permissions.contains({ origins: ["http://127.0.0.1/*"] })) {
        throw new Error("扩展已失去访问本地桥的权限。");
      }
      const total = workInflight.size + controlInflight.size;
      if (total >= MAX_TOTAL_PARALLEL ||
          (workInflight.size >= MAX_WORK_PARALLEL && controlInflight.size >= MAX_CONTROL_PARALLEL)) {
        await Promise.race([...workInflight, ...controlInflight]);
        continue;
      }
      // Commands are dispatched without blocking the loop so operations on
      // different tabs run at the same time; the bridge matches replies by id.
      const command = await post(session, "/poll", {});
      if (current !== session) return;
      if (command.id === undefined) continue;
      const control = command.request?.action === "tabs";
      const bucket = control ? controlInflight : workInflight;
      const task = dispatch(session, command)
        .catch(error => end(session, "与 Vanora 的连接已结束。" + error.message))
        .finally(() => bucket.delete(task));
      bucket.add(task);
    }
  } catch (error) {
    end(session, "与 Vanora 的连接已结束。" + error.message);
  }
}

export async function connect({ code, tabId, engine: reportedEngine }) {
  if (current) throw new Error("此浏览器已有配对。请先断开连接。");
  const match = /^(\d{1,5})-[0-9a-f]{32}$/.exec(code);
  const port = Number(match?.[1]);
  if (!(port > 0 && port <= 65535)) throw new Error("请输入 Vanora 显示的完整配对码。");
  if (!Number.isInteger(tabId)) throw new Error("请选择要共享的网页。");
  const sessionEngine = reportedEngine ?? engine;
  if (!ENGINES.includes(sessionEngine)) throw new Error("未知的浏览器类型。");

  const session = {
    phase: "connecting",
    engine: sessionEngine,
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
    session.actions = createActions(tab, sessionEngine);
    const registration = await post(session, "/pair", { code, engine: sessionEngine });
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

export function disconnect() {
  if (current) end(current);
}
