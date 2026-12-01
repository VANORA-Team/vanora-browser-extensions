"use strict";

const api = globalThis.browser ?? chrome;
const byId = id => document.getElementById(id);
let selectedTabId;

function showStatus(state) {
  if (!state?.ok) throw new Error(state?.error || "无法读取扩展状态。");
  byId("connection").textContent = state.phase === "connecting" ? "正在配对…" : "已连接到本地 Vanora 会话。";
  byId("online").hidden = state.phase === "idle";
  byId("offline").hidden = state.phase !== "idle";
  byId("indicator").classList.toggle("active", state.phase === "active");
  byId("message").textContent = state.error;
}

async function refresh() {
  const [tab] = await api.tabs.query({ active: true, currentWindow: true });
  selectedTabId = undefined;
  if (tab?.url && !tab.incognito) {
    const url = new URL(tab.url);
    if (["http:", "https:"].includes(url.protocol) && !url.username && !url.password) {
      selectedTabId = tab.id;
      byId("tab").textContent = (tab.title ? tab.title + " · " : "") + url.host;
    }
  }
  if (selectedTabId === undefined) byId("tab").textContent = "请在普通 HTTP 或 HTTPS 网页中打开扩展。";
  byId("share").disabled = selectedTabId === undefined;
  showStatus(await api.runtime.sendMessage({ type: "status" }));
}

function showError(error) {
  byId("message").textContent = error.message;
}

document.querySelector("form").addEventListener("submit", async event => {
  event.preventDefault();
  byId("share").disabled = true;
  try {
    showStatus(await api.runtime.sendMessage({
      type: "connect", code: byId("code").value.trim(), tabId: selectedTabId,
    }));
    byId("code").value = "";
  } catch (error) {
    showError(error);
  } finally {
    byId("share").disabled = selectedTabId === undefined;
  }
});

byId("disconnect").addEventListener("click", async () => {
  try {
    await api.runtime.sendMessage({ type: "disconnect" });
    await refresh();
  } catch (error) {
    showError(error);
  }
});

api.runtime.onMessage.addListener(message => {
  if (message?.type === "state") showStatus(message.state);
});

refresh().catch(showError);
