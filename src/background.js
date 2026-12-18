import { api } from "./browser.js";
import { connect, disconnect, publishStatus, status } from "./session.js";

api.runtime.onMessage.addListener((request, sender, respond) => {
  // Only this extension's popup can grant access to a tab.
  if (sender.id !== api.runtime.id || sender.url?.split(/[?#]/, 1)[0] !== api.runtime.getURL("popup.html")) {
    return false;
  }
  if (request?.type === "connect") {
    connect(request).then(respond, error => respond({ ok: false, error: error.message }));
    return true;
  }
  if (request?.type === "disconnect") disconnect();
  if (request?.type === "status" || request?.type === "disconnect") respond(status());
  return false;
});

publishStatus();
