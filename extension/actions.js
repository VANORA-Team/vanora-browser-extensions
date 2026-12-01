globalThis.VanoraActions = (() => {
  const fields = {
    tabs: [], open: ['url'], navigate: ['tab_id','url'], close: ['tab_id'],
    snapshot: ['tab_id'], screenshot: ['tab_id'], click: ['tab_id','element_ref'],
    fill: ['tab_id','element_ref','text'], press: ['tab_id','key'], scroll: ['tab_id','delta_x','delta_y'],
  };
  function failure(code, message, delivery = 'not_sent') {
    return Object.assign(new Error(message), {code, delivery});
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
  function validate(request) {
    if (!request || typeof request.action !== 'string' || !Object.hasOwn(fields, request.action)) throw failure('unsupported_action','Unknown browser action.');
    const keys = ['action', ...fields[request.action]];
    if (Object.keys(request).length !== keys.length || keys.some(k => !Object.hasOwn(request,k))) {
      throw bad('Unexpected or missing action fields.');
    }
    if ('tab_id' in request && (typeof request.tab_id !== 'string' || !/^\d{1,10}$/.test(request.tab_id))) throw bad('Invalid tab ID.');
    if ('url' in request && !webUrl(request.url)) throw bad('Use an HTTP(S) URL without credentials (maximum 16384 characters).');
    if ('element_ref' in request && (typeof request.element_ref !== 'string' || request.element_ref.length > 128)) throw bad('Invalid element reference.');
    if ('text' in request && (typeof request.text !== 'string' || request.text.length > 16384 ||
        new TextEncoder().encode(request.text).length > 16384 || /[\u0000-\u0009\u000b\u000c\u000e-\u001f\u007f]/.test(request.text))) {
      throw bad('Fill accepts up to 16 KiB of text.');
    }
    if (request.action === 'scroll' && [request.delta_x,request.delta_y].some(n => !Number.isInteger(n) || n < -2147483648 || n > 2147483647)) {
      throw bad('Scroll offsets must be signed 32-bit integers.');
    }
  }

  function create(engine, initialTab) {
    const api = engine === 'firefox' ? globalThis.browser : globalThis.chrome;
    if (!['firefox','chromium'].includes(engine) || !api) throw bad('Unknown browser engine.');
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
        results = await api.scripting.executeScript({target: {tabId: id, frameIds: [0]},
          func: globalThis.vanoraPageAction, args: [pair, op, data]});
      } catch {
        throw failure('target_changed', 'The web page changed or disallows extension access.', mutating ? 'unknown' : 'not_sent');
      }
      const result = results?.find(frame => frame.frameId === 0)?.result;
      if (!result) throw failure('target_changed','The page did not acknowledge the operation.', mutating ? 'unknown' : 'not_sent');
      if (result.error) throw failure(result.error.code, result.error.message, result.error.delivery);
      ensureActive();
      return result;
    }
    async function withDebugger(id, run) {
      ensureActive();
      const target = {tabId: id};
      try { await api.debugger.attach(target, '1.3'); }
      catch { throw failure('permission_denied', 'The debugger could not attach to this tab. Close any other debugger and retry.'); }
      try {
        ensureActive();
        return await run((method, params) => {
          ensureActive();
          return api.debugger.sendCommand(target, method, params);
        });
      } finally {
        try { await api.debugger.detach(target); } catch { /* A closed target is already detached. */ }
      }
    }
    async function capture(id) {
      const before = await page(id, 'identity');
      let data;
      if (engine === 'firefox') {
        const image = await api.tabs.captureTab(id, {format: 'png'});
        if (image?.startsWith('data:image/png;base64,')) data = image.slice('data:image/png;base64,'.length);
      } else {
        const shot = await withDebugger(id, send => send('Page.captureScreenshot', {
          format: 'png', fromSurface: true, captureBeyondViewport: false,
        }));
        data = shot?.data;
      }
      const after = await page(id, 'identity');
      if (before.identity !== after.identity || before.url !== after.url) throw changed();
      if (typeof data !== 'string' || data.length === 0 || data.length > 8 * 1024 * 1024) {
        throw failure('capture_failed', 'The PNG is missing or exceeds 6 MiB.');
      }
      return {mimeType: 'image/png', data};
    }
    async function press(id, spec) {
      if (engine === 'firefox') return page(id, 'press', spec, true);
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
      while (Date.now() < deadline) {
        const tab = await readTab(id);
        if (tab.status === 'complete' && !tab.pendingUrl && tab.url !== 'about:blank') {
          const info = tabInfo(tab);
          const doc = await page(id, 'identity');
          const moved = !previous || doc.identity !== previous.identity || doc.url !== previous.url;
          // Updating a tab may acknowledge the navigation while its old document still reports complete.
          if (doc.url === info.url && (moved || (destination === previous.url && new URL(destination).hash))) return info;
        }
        await new Promise(resolve => setTimeout(resolve, 60));
      }
      throw failure('timed_out', 'Navigation did not finish. Inspect the tab before retrying.', 'unknown');
    }
    async function execute(request) {
      ensureActive();
      validate(request);
      const {action} = request;
      if (action === 'tabs') {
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
      let sent = false;
      try {
        if (action === 'open') {
          if (shared.size >= 64) throw bad('At most 64 tabs can be shared per pairing.');
          sent = true;
          const tab = await api.tabs.create({url: request.url, windowId: initialTab.windowId, active: false});
          ensureActive();
          if (tab.incognito || !Number.isInteger(tab.id)) throw failure('permission_denied', 'Could not create a regular tab.');
          shared.set(String(tab.id), {id: tab.id, snapshot: null});
          return {tab: await waitForLoad(tab.id), delivery: 'delivered'};
        }
        const entry = entryFor(request.tab_id);
        const id = entry.id;
        const tab = await readTab(id);
        tabInfo(tab);
        ensureActive();
        switch (action) {
          case 'navigate':
          case 'close': {
            const previous = await page(id, 'identity');
            sent = true;
            if (action === 'close') {
              await api.tabs.remove(id);
              removed(id);
              return {delivery: 'delivered'};
            }
            entry.snapshot = null;
            const destination = new URL(request.url);
            if (destination.href === previous.url && !destination.hash) await api.tabs.reload(id);
            else await api.tabs.update(id, {url: destination.href});
            return {tab: await waitForLoad(id, previous, destination.href), delivery: 'delivered'};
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
          if (sent && ['open','navigate','close'].includes(action)) err.delivery = 'unknown';
          throw err;
        }
        const code = action === 'screenshot' ? 'capture_failed' :
          ['open','navigate'].includes(action) ? 'navigation_failed' : 'input_failed';
        throw failure(code, 'The browser could not complete the ' + action + ' operation.', sent ? 'unknown' : 'not_sent');
      }
    }
    function dispose() {
      active = false;
      shared.clear();
      api.tabs.onRemoved.removeListener(removed);
      api.tabs.onUpdated.removeListener(updated);
    }
    return {execute, dispose};
  }
  return {create};
})();
