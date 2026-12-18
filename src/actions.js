import { api, engine } from './browser.js';
import { pageAction } from './page-agent.js';

const fields = {
  tabs: [], open: ['url'], navigate: ['tab_id', 'url'], close: ['tab_id'],
  reload: ['tab_id'], back: ['tab_id'], forward: ['tab_id'], wait: ['tab_id', 'text'],
  snapshot: ['tab_id'], screenshot: ['tab_id'],
  select: ['tab_id', 'element_ref', 'value'],
  click: ['tab_id', 'element_ref'],
  fill: ['tab_id', 'element_ref', 'text'], press: ['tab_id', 'key'], scroll: ['tab_id', 'delta_x', 'delta_y'],
};
const WAIT_SECONDS = 20;
const DEBUGGER_MS = 10000;
const PAGE_MS = 20000;
const ACTIVE_MS = 2000;
const NAVIGATION_RETRY_MS = 2000;
// Leave headroom for the bridge's 30 second execution budget, including
// reporter/HTTP latency. The underlying browser call cannot be cancelled, so
// writes use unknown delivery if this outer budget wins the race.
const OPERATION_MS = 25000;

function failure(code, message, delivery = 'not_sent') {
  return Object.assign(new Error(message), {code, delivery});
}

// Browser API promises do not all have their own timeout. Bound the operations
// that can otherwise leave a per-tab queue pending forever. A late underlying
// promise is still observed by Promise.race, so it cannot become an unhandled
// rejection; writes retain conservative delivery semantics.
async function within(promise, milliseconds, message, delivery = 'unknown') {
  let timer;
  const watchdog = new Promise((_, reject) => {
    timer = setTimeout(() => reject(failure('timed_out', message, delivery)), milliseconds);
  });
  try {
    return await Promise.race([promise, watchdog]);
  } finally {
    clearTimeout(timer);
  }
}
const bad = message => failure('invalid_request', message);
const changed = () => failure('target_changed', 'The tab or document changed. Inspect it again.');

function webUrl(raw) {
  if (typeof raw !== 'string' || raw.length > 16384) return false;
  try {
    const parsed = new URL(raw);
    return ['http:','https:'].includes(parsed.protocol) && !parsed.username && !parsed.password;
  } catch { return false; }
}

function tabInfo(tab) {
  if (!tab || tab.incognito || !webUrl(tab.url) || (tab.pendingUrl && !webUrl(tab.pendingUrl))) {
    throw failure('permission_denied', 'Only shared, non-private HTTP(S) tabs can be used.');
  }
  return {id: String(tab.id), url: tab.url, title: (tab.title || '').slice(0, 512)};
}

function keySpec(value) {
  if (typeof value !== 'string' || value.length > 64) throw bad('Invalid key.');
  const parts = value === '+' ? ['+'] : value.split('+');
  const aliases = {Return: 'Enter', Esc: 'Escape', Space: ' '};
  let key = parts.pop();
  key = Object.hasOwn(aliases, key) ? aliases[key] : key;
  const spec = {key, code: '', shift: false, ctrl: false, alt: false, meta: false};
  const mods = {Shift:'shift', Ctrl:'ctrl', Control:'ctrl', Alt:'alt', Meta:'meta', Command:'meta', Cmd:'meta'};
  for (const part of parts) {
    if (!Object.hasOwn(mods, part) || spec[mods[part]]) throw bad('Unknown or repeated key modifier.');
    spec[mods[part]] = true;
  }
  const virtual = {Backspace:8, Tab:9, Enter:13, Escape:27, ' ':32, PageUp:33, PageDown:34,
    End:35, Home:36, ArrowLeft:37, ArrowUp:38, ArrowRight:39, ArrowDown:40, Insert:45, Delete:46};
  if (Object.hasOwn(virtual, key)) {
    spec.vk = virtual[key];
    spec.code = key === ' ' ? 'Space' : key;
  } else if (Array.from(key).length === 1 && !/[\p{C}]/u.test(key)) {
    if (spec.shift) spec.key = key.toUpperCase();
    if (/^[a-z]$/i.test(key)) spec.code = 'Key' + key.toUpperCase();
    if (/^[0-9]$/.test(key)) spec.code = 'Digit' + key;
    spec.vk = /^[a-z0-9]$/i.test(key) ? key.toUpperCase().charCodeAt(0) : 0;
  } else throw failure('unsupported_action', 'Unsupported key or chord.');
  return spec;
}

function textField(value, limit, message, allowLines) {
  if (typeof value !== 'string' || value.length > limit ||
      new TextEncoder().encode(value).length > limit ||
      (allowLines ? /[\u0000-\u0009\u000b\u000c\u000e-\u001f\u007f]/ : /[\u0000-\u001f\u007f]/).test(value)) {
    throw bad(message);
  }
}

function validate(request) {
  if (!request || typeof request.action !== 'string' || !Object.hasOwn(fields, request.action)) {
    throw failure('unsupported_action', 'Unknown browser action.');
  }
  const keys = ['action', ...fields[request.action]];
  if (Object.keys(request).length !== keys.length || keys.some(k => !Object.hasOwn(request, k))) {
    throw bad('Unexpected or missing action fields.');
  }
  if ('tab_id' in request && (typeof request.tab_id !== 'string' || !/^\d{1,10}$/.test(request.tab_id))) {
    throw bad('Invalid tab ID.');
  }
  if ('url' in request && !webUrl(request.url)) {
    throw bad('Use an HTTP(S) URL without credentials (maximum 16384 characters).');
  }
  if ('element_ref' in request && (typeof request.element_ref !== 'string' || request.element_ref.length > 128)) {
    throw bad('Invalid element reference.');
  }
  if ('text' in request) {
    const waiting = request.action === 'wait';
    if (waiting && request.text === '') throw bad('Wait requires text to look for.');
    textField(request.text, waiting ? 4096 : 16384,
      waiting ? 'Wait accepts up to 4 KiB of text.' : 'Fill accepts up to 16 KiB of text.', true);
  }
  if ('value' in request) textField(request.value, 4096, 'Select accepts up to 4 KiB of value.', false);
  if (request.action === 'scroll' &&
      [request.delta_x, request.delta_y].some(n => !Number.isInteger(n) || n < -2147483648 || n > 2147483647)) {
    throw bad('Scroll offsets must be signed 32-bit integers.');
  }
}

export function createActions(initialTab, browserEngine = engine) {
  const family = browserEngine === 'firefox' ? 'firefox' : 'chromium';
  tabInfo(initialTab);
  const pair = crypto.randomUUID();
  // Map keys are the only tabs this pairing is allowed to address.
  const shared = new Map([[String(initialTab.id), {id: initialTab.id, snapshot: null}]]);
  let active = true;
  const ensureActive = () => {
    if (!active) throw failure('cancelled', 'Browser sharing ended.');
  };
  const removed = id => { shared.delete(String(id)); };
  const updated = (id, change) => {
    const entry = shared.get(String(id));
    if (entry && (change.status === 'loading' || change.url !== undefined)) entry.snapshot = null;
  };
  api.tabs.onRemoved.addListener(removed);
  api.tabs.onUpdated.addListener(updated);

  function entryFor(id) {
    ensureActive();
    const entry = shared.get(id);
    if (!entry) throw failure('permission_denied', 'This tab was not shared with this pairing.');
    return entry;
  }
  async function readTab(id) {
    ensureActive();
    try { return await api.tabs.get(id); }
    catch { throw changed(); }
  }
  async function page(id, op, data = null, mutating = false) {
    ensureActive();
    let results;
    try {
      results = await within(api.scripting.executeScript({target: {tabId: id, frameIds: [0]},
        func: pageAction, args: [pair, op, data]}), PAGE_MS,
      'The page did not answer. Inspect the tab before retrying.', mutating ? 'unknown' : 'not_sent');
    } catch (error) {
      if (error?.code === 'timed_out' && error.delivery) throw error;
      // Injection can fail before or after the function runs. For a write we
      // deliberately keep unknown: replaying it could duplicate the input.
      throw failure('target_changed', 'The web page changed or disallows extension access.', mutating ? 'unknown' : 'not_sent');
    }
    const result = results?.find(frame => frame.frameId === 0)?.result;
    if (!result) throw failure('target_changed', 'The page did not acknowledge the operation.', mutating ? 'unknown' : 'not_sent');
    if (result.error) throw failure(result.error.code, result.error.message, result.error.delivery);
    ensureActive();
    return result;
  }
  // A CDP command can go silent, so every debugger operation is bounded: a
  // stuck command must not hold this tab's queue or the pairing open. Reads may
  // re-attach and try once more; writes keep the unknown-delivery answer.
  async function withDebugger(id, run, { retry = false, delivery = 'unknown' } = {}) {
    for (let attempt = 0; ; attempt += 1) {
      try {
        return await attachAndRun(id, run, delivery);
      } catch (error) {
        if (!retry || attempt > 0 || error?.code !== 'timed_out') throw error;
      }
    }
  }

  async function attachAndRun(id, run, delivery) {
    ensureActive();
    const target = {tabId: id};
    let attaching;
    try {
      attaching = api.debugger.attach(target, '1.3');
      await within(attaching, DEBUGGER_MS,
        'The debugger did not attach in time. Inspect the tab before retrying.', delivery);
    } catch (error) {
      if (error?.code === 'timed_out') {
        // attach cannot be cancelled. If it resolves after the watchdog, undo
        // that late attachment so it cannot poison the next operation.
        if (attaching) void attaching.then(() => api.debugger.detach(target)).catch(() => {});
        throw error;
      }
      throw failure('permission_denied', 'The debugger could not attach to this tab. Close any other debugger and retry.');
    }
    try {
      ensureActive();
      return await within(run((method, params) => {
        ensureActive();
        return api.debugger.sendCommand(target, method, params);
      }), DEBUGGER_MS, 'The debugger command did not answer. Inspect the tab before retrying.', delivery);
    } finally {
      // Detach is bounded too; a stuck detach must not hold the tab's queue.
      try {
        await within(api.debugger.detach(target), DEBUGGER_MS,
          'The debugger did not detach in time.', 'unknown');
      } catch { /* A closed target or a timed-out detach is already unusable. */ }
    }
  }

  const captureChains = new Map();

  async function capture(id) {
    const before = await page(id, 'identity');
    let data;
    if (family === 'firefox') {
      const image = await within(api.tabs.captureTab(id, {format: 'png'}), DEBUGGER_MS,
        'The screenshot did not answer. Inspect the tab before retrying.', 'not_sent');
      if (image?.startsWith('data:image/png;base64,')) data = image.slice('data:image/png;base64,'.length);
    } else {
      // Chromium only serves a compositor capture reliably for the active tab.
      // Serialize the whole activate/capture/restore sequence per window so two
      // background-tab screenshots cannot undo each other's activation.
      const tab = await readTab(id);
      data = await serialize(`window:${tab.windowId}`, () => captureChromium(tab), captureChains);
    }
    const after = await page(id, 'identity');
    if (before.identity !== after.identity || before.url !== after.url) throw changed();
    if (typeof data !== 'string' || data.length === 0 || data.length > 8 * 1024 * 1024) {
      throw failure('capture_failed', 'The PNG is missing or exceeds 6 MiB.');
    }
    return {mimeType: 'image/png', data};
  }

  async function captureChromium(tab) {
    const id = tab.id;
    const [previous] = await api.tabs.query({active: true, windowId: tab.windowId});
    const restore = !tab.active && previous && previous.id !== id ? previous.id : null;
    try {
      if (!tab.active) {
        await api.tabs.update(id, {active: true});
        await waitUntilActive(id);
      }
      const shot = await withDebugger(id, send => send('Page.captureScreenshot', {
        format: 'png', fromSurface: true, captureBeyondViewport: false,
      }), { retry: true, delivery: 'not_sent' });
      return shot?.data;
    } finally {
      if (restore !== null) {
        try {
          // If the user changed tabs while the capture was running, do not steal
          // focus back. Only undo our own activation when it is still current.
          const [currentTab] = await api.tabs.query({active: true, windowId: tab.windowId});
          if (currentTab?.id === id) await api.tabs.update(restore, {active: true});
        } catch { /* The tab or window may already be gone. */ }
      }
    }
  }

  async function waitUntilActive(id) {
    const deadline = Date.now() + ACTIVE_MS;
    for (;;) {
      if ((await readTab(id)).active) return;
      if (Date.now() >= deadline) {
        throw failure('timed_out', 'The tab did not become active for the screenshot.', 'not_sent');
      }
      await new Promise(resolve => setTimeout(resolve, 20));
    }
  }

  async function press(id, spec) {
    if (family === 'firefox') return page(id, 'press', spec, true);
    return withDebugger(id, async send => {
      await page(id, 'identity');
      const mods = Number(spec.alt) | (Number(spec.ctrl) << 1) | (Number(spec.meta) << 2) | (Number(spec.shift) << 3);
      const params = {key: spec.key, code: spec.code, modifiers: mods, windowsVirtualKeyCode: spec.vk};
      const text = spec.ctrl || spec.alt || spec.meta ? '' :
        spec.key === 'Enter' ? '\r' : Array.from(spec.key).length === 1 ? spec.key : '';
      await send('Input.dispatchKeyEvent', {...params, type: text ? 'keyDown' : 'rawKeyDown', text});
      await send('Input.dispatchKeyEvent', {...params, type: 'keyUp'});
      return {delivery: 'delivered'};
    });
  }
  async function waitForLoad(id, previous, destination) {
    const deadline = Date.now() + 12000;
    let transientSince = null;
    while (Date.now() < deadline) {
      const tab = await readTab(id);
      if (tab.status === 'complete' && !tab.pendingUrl && tab.url !== 'about:blank') {
        try {
          const info = tabInfo(tab);
          const doc = await page(id, 'identity');
          transientSince = null;
          const moved = !previous || doc.identity !== previous.identity || doc.url !== previous.url;
          // Updating a tab may acknowledge the navigation while its old document still reports complete.
          if (doc.url === info.url && (moved || (destination === previous.url && new URL(destination).hash))) return info;
        } catch (error) {
          if (!['target_changed', 'permission_denied'].includes(error?.code)) throw error;
          // A navigation destroys the old execution context before the new one
          // is ready. Retry that short window, but do not hide a stable permission
          // failure (notably when there is no HTTP destination to recover to).
          const canRecoverPermission = Boolean(destination) && webUrl(destination);
          if (error?.code === 'permission_denied' && !canRecoverPermission) throw error;
          const now = Date.now();
          if (transientSince === null) transientSince = now;
          if (now - transientSince >= NAVIGATION_RETRY_MS) throw error;
        }
      } else {
        transientSince = null;
      }
      await new Promise(resolve => setTimeout(resolve, 60));
    }
    throw failure('timed_out', 'Navigation did not finish. Inspect the tab before retrying.', 'unknown');
  }
  // Polling the document tolerates the transient failures a navigation produces
  // so a wait can span a page change instead of reporting target_changed.
  async function waitForText(id, text) {
    const deadline = Date.now() + WAIT_SECONDS * 1000;
    for (;;) {
      // A closed or no-longer-shared tab is a permanent failure, not a reason
      // to spin until the wait deadline. A navigation can still be transient.
      if (!shared.has(String(id))) {
        throw failure('permission_denied', 'This tab was not shared with this pairing.');
      }
      try {
        if ((await page(id, 'probe', {text})).found) return true;
      } catch (error) {
        if (!['target_changed', 'permission_denied'].includes(error?.code)) throw error;
        const tab = await readTab(id);
        const transitioning = tab.status !== 'complete' || Boolean(tab.pendingUrl);
        // A stable non-HTTP document is a real permission failure. During a
        // navigation, however, about:blank and a temporarily unavailable frame
        // are expected and the next probe may see the destination document.
        if (!transitioning && (error?.code === 'permission_denied' || !webUrl(tab.url))) {
          throw failure('permission_denied', 'Only shared, non-private HTTP(S) tabs can be used.');
        }
      }
      if (Date.now() >= deadline) {
        throw failure('timed_out', 'The text did not appear in time. Inspect the page before retrying.', 'not_sent');
      }
      await new Promise(resolve => setTimeout(resolve, 150));
    }
  }

  // One queue per tab: different tabs run in parallel, while operations on the
  // same tab keep their order so a snapshot still owns the references that a
  // later click, fill, or select uses.
  const chains = new Map();
  function serialize(key, run, queue = chains) {
    const previous = queue.get(key) ?? Promise.resolve();
    const result = previous.then(run, run);
    const tail = result.then(() => {}, () => {});
    queue.set(key, tail);
    void tail.then(() => {
      if (queue.get(key) === tail) queue.delete(key);
    });
    return result;
  }

  async function execute(request) {
    ensureActive();
    validate(request);
    const readOnly = ['tabs', 'wait', 'snapshot', 'screenshot'].includes(request.action);
    return within(executeRequest(request), OPERATION_MS,
      'The browser operation did not finish in time. Inspect the tab before retrying.',
      readOnly ? 'not_sent' : 'unknown');
  }

  async function executeRequest(request) {
    const {action} = request;
    if (action === 'tabs') return listTabs();
    if (action === 'open') return openTab(request);
    const entry = entryFor(request.tab_id);
    return serialize(String(entry.id), () => runTab(action, request, entry));
  }

  async function listTabs() {
    const tabs = [];
    for (const {id} of shared.values()) {
      try {
        const info = tabInfo(await readTab(id));
        const doc = await page(id, 'identity');
        if (doc.url === info.url) tabs.push(info);
      } catch (err) {
        ensureActive();
        if (!['target_changed','permission_denied'].includes(err.code)) throw err;
      }
    }
    return {tabs};
  }

  async function openTab(request) {
    if (shared.size >= 64) throw bad('At most 64 tabs can be shared per pairing.');
    let sent = false;
    try {
      sent = true;
      const tab = await api.tabs.create({url: request.url, windowId: initialTab.windowId, active: false});
      ensureActive();
      if (tab.incognito || !Number.isInteger(tab.id)) throw failure('permission_denied', 'Could not create a regular tab.');
      shared.set(String(tab.id), {id: tab.id, snapshot: null});
      return {tab: await waitForLoad(tab.id), delivery: 'delivered'};
    } catch (err) {
      if (err.code && err.delivery) {
        err.delivery = 'unknown';
        throw err;
      }
      throw failure('navigation_failed', 'The browser could not complete the open operation.', sent ? 'unknown' : 'not_sent');
    }
  }

  async function runTab(action, request, entry) {
    const id = entry.id;
    let sent = false;
    try {
      const tab = await readTab(id);
      ensureActive();

      // Closing a shared tab must remain possible even if the user navigated it
      // to about:blank, a file URL, or an error page. No page injection is needed.
      if (action === 'close') {
        sent = true;
        await api.tabs.remove(id);
        removed(id);
        return {delivery: 'delivered'};
      }

      if (action === 'navigate') {
        let previous = null;
        try {
          tabInfo(tab);
          previous = await page(id, 'identity');
        } catch (error) {
          // The destination is already validated as HTTP(S), so navigation can
          // recover a shared tab that has left the ordinary-web origin set.
          if (!['target_changed', 'permission_denied'].includes(error?.code)) throw error;
        }
        sent = true;
        entry.snapshot = null;
        const destination = new URL(request.url);
        if (previous && destination.href === previous.url && !destination.hash) await api.tabs.reload(id);
        else await api.tabs.update(id, {url: destination.href});
        return {tab: await waitForLoad(id, previous, destination.href), delivery: 'delivered'};
      }

      // Wait is allowed to span a navigation, including transient about:blank
      // documents. Other operations still require an ordinary HTTP(S) tab.
      if (action === 'wait') {
        return {found: await waitForText(id, request.text), delivery: 'delivered'};
      }

      tabInfo(tab);
      switch (action) {
        case 'reload': {
          const previous = await page(id, 'identity');
          sent = true;
          entry.snapshot = null;
          await api.tabs.reload(id);
          return {tab: await waitForLoad(id, previous, previous.url), delivery: 'delivered'};
        }
        case 'back':
        case 'forward': {
          const previous = await page(id, 'identity');
          sent = true;
          entry.snapshot = null;
          await page(id, action);
          return {tab: await waitForLoad(id, previous, null), delivery: 'delivered'};
        }
        case 'snapshot': {
          const snapshotId = crypto.randomUUID();
          entry.snapshot = snapshotId;
          const result = await page(id, 'snapshot', snapshotId);
          if (entry.snapshot !== snapshotId) throw changed();
          const {url, title, ...content} = result;
          return {snapshot: {tab: {id: String(id), url, title}, ...content}};
        }
        case 'screenshot':
          return await capture(id);
        case 'click':
        case 'fill':
        case 'select':
          if (!entry.snapshot || !request.element_ref.startsWith(entry.snapshot + ':')) throw changed();
          return await page(id, action, request, true);
        case 'scroll':
          return await page(id, 'scroll', request, true);
        case 'press': {
          const spec = keySpec(request.key);
          sent = true;
          return await press(id, spec);
        }
      }
    } catch (err) {
      if (err.code && err.delivery) {
        if (sent && ['navigate','close','reload','back','forward'].includes(action)) err.delivery = 'unknown';
        throw err;
      }
      const code = action === 'screenshot' ? 'capture_failed' :
        ['navigate','reload','back','forward'].includes(action) ? 'navigation_failed' : 'input_failed';
      throw failure(code, 'The browser could not complete the ' + action + ' operation.', sent ? 'unknown' : 'not_sent');
    }
  }

  function dispose() {
    active = false;
    shared.clear();
    chains.clear();
    captureChains.clear();
    api.tabs.onRemoved.removeListener(removed);
    api.tabs.onUpdated.removeListener(updated);
  }
  return {execute, dispose};
}
