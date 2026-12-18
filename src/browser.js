export const api = globalThis.browser ?? globalThis.chrome;
export const toolbar = api.action ?? api.browserAction;
export const engine = api.runtime.getURL("").startsWith("moz-extension:") ? "firefox" : "chromium";
