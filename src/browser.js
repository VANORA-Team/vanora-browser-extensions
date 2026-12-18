// Extension API access and browser identity.
//
// Every Chromium-family browser exposes the same extension APIs and reports a
// chrome-extension: origin, so the engine name is a label: the popup shows it
// and the bridge uses it as the connection slot. Firefox keeps the moz-extension
// origin and the promise-based browser namespace.
export const api = globalThis.browser ?? globalThis.chrome;
export const toolbar = api.action ?? api.browserAction;

export const ENGINES = Object.freeze(["chromium", "edge", "brave", "opera", "vivaldi", "firefox"]);

export function detectEngine() {
  if (api.runtime.getURL("").startsWith("moz-extension:")) return "firefox";
  const agent = globalThis.navigator?.userAgent ?? "";
  if (agent.includes("Edg/")) return "edge";
  if (agent.includes("OPR/")) return "opera";
  if (agent.includes("Vivaldi/")) return "vivaldi";
  // Brave keeps Chrome's user agent. Check both window and worker globals: the
  // popup can report the window-only marker to the background page as well.
  if ("brave" in (globalThis.navigator ?? {}) || "brave" in globalThis) return "brave";
  return "chromium";
}

export const engine = detectEngine();
