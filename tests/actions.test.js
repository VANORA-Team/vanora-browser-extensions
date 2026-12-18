import assert from 'node:assert/strict';
import test from 'node:test';

function listener() {
  const listeners = new Set();
  return {
    addListener(fn) { listeners.add(fn); },
    removeListener(fn) { listeners.delete(fn); },
    emit(...args) { for (const fn of listeners) fn(...args); },
  };
}

function makeBrowser() {
  const state = {
    tabs: new Map(),
    nextId: 2,
    identityCalls: 0,
    identityFailures: 0,
    identityError: null,
    identityVersion: 1,
    failOnUpdate: false,
    probeHandler: null,
    probeCalls: [],
    removed: listener(),
    updated: listener(),
  };
  const copy = tab => ({ ...tab });
  const api = {
    runtime: {
      getURL: path => `chrome-extension://test/${path}`,
    },
    tabs: {
      onRemoved: state.removed,
      onUpdated: state.updated,
      async get(id) {
        const tab = state.tabs.get(Number(id));
        if (!tab) throw new Error('No such tab');
        return copy(tab);
      },
      async create({ url, windowId, active }) {
        const tab = {
          id: state.nextId++, windowId, url, title: '', status: 'complete',
          active: Boolean(active), incognito: false,
        };
        state.tabs.set(tab.id, tab);
        return copy(tab);
      },
      async update(id, properties) {
        const tab = state.tabs.get(Number(id));
        if (!tab) throw new Error('No such tab');
        if (properties.active) {
          for (const other of state.tabs.values()) {
            if (other.windowId === tab.windowId) other.active = false;
          }
        }
        Object.assign(tab, properties);
        if (properties.url) {
          tab.status = 'complete';
          tab.pendingUrl = undefined;
          state.identityVersion += 1;
          if (state.failOnUpdate) state.identityFailures = 2;
        }
        state.updated.emit(tab.id, properties, copy(tab));
        return copy(tab);
      },
      async remove(id) {
        const numericId = Number(id);
        state.tabs.delete(numericId);
        state.removed.emit(numericId);
      },
      async reload(id) {
        const tab = state.tabs.get(Number(id));
        if (!tab) throw new Error('No such tab');
        tab.status = 'complete';
        state.identityVersion += 1;
        return copy(tab);
      },
      async query({ active, windowId }) {
        return [...state.tabs.values()]
          .filter(tab => (active === undefined || tab.active === active) &&
            (windowId === undefined || tab.windowId === windowId))
          .map(copy);
      },
      async captureTab() { return 'data:image/png;base64,AAAA'; },
    },
    scripting: {
      async executeScript({ target, args }) {
        const tab = state.tabs.get(Number(target.tabId));
        if (!tab) throw new Error('No such tab');
        const operation = args[1];
        if (operation === 'identity') {
          state.identityCalls += 1;
          if (state.identityFailures > 0) {
            state.identityFailures -= 1;
            throw new Error('Execution context was destroyed');
          }
          if (state.identityError) {
            return [{ frameId: 0, result: { error: state.identityError } }];
          }
          return [{ frameId: 0, result: {
            identity: `document-${tab.id}-${state.identityVersion}`, url: tab.url,
          } }];
        }
        if (operation === 'probe') {
          const text = args[2].text;
          state.probeCalls.push(text);
          const found = state.probeHandler ? await state.probeHandler(text) : false;
          return [{ frameId: 0, result: { found } }];
        }
        return [{ frameId: 0, result: { delivery: 'delivered' } }];
      },
    },
    debugger: {
      async attach() {},
      async detach() {},
      async sendCommand() { return { data: 'AAAA' }; },
    },
  };
  return { api, state };
}

const { api, state } = makeBrowser();
globalThis.chrome = api;
Object.defineProperty(globalThis, 'navigator', {
  configurable: true,
  value: { userAgent: 'Mozilla/5.0 Chrome/122.0.0.0 Safari/537.36' },
});
const { createActions } = await import('../src/actions.js');
const { detectEngine } = await import('../src/browser.js');

function initialTab() {
  const tab = {
    id: 1, windowId: 1, url: 'https://example.test/start', title: 'Start',
    status: 'complete', active: true, incognito: false,
  };
  state.tabs.set(tab.id, tab);
  return tab;
}

function tick() {
  return new Promise(resolve => setImmediate(resolve));
}

test('navigate retries a destroyed execution context during the transition', async () => {
  state.tabs.clear();
  state.identityFailures = 0;
  state.identityError = null;
  state.failOnUpdate = true;
  const actions = createActions(initialTab());
  const result = await actions.execute({
    action: 'navigate', tab_id: '1', url: 'https://example.test/next',
  });
  assert.equal(result.delivery, 'delivered');
  assert.equal(result.tab.url, 'https://example.test/next');
  assert.ok(state.identityCalls >= 3, 'the post-navigation identity probe was not retried');
  actions.dispose();
  state.failOnUpdate = false;
});

test('wait tolerates a navigation transition and probes the destination', async t => {
  state.tabs.clear();
  state.identityFailures = 0;
  state.identityError = null;
  state.probeCalls = [];
  const actions = createActions(initialTab());
  let probes = 0;
  state.probeHandler = async () => {
    probes += 1;
    const tab = state.tabs.get(1);
    if (probes === 1) {
      tab.status = 'loading';
      tab.pendingUrl = 'https://example.test/next';
      throw new Error('Execution context was destroyed');
    }
    tab.status = 'complete';
    tab.pendingUrl = undefined;
    tab.url = 'https://example.test/next';
    return true;
  };
  t.after(() => {
    actions.dispose();
    state.probeHandler = null;
  });
  const result = await actions.execute({ action: 'wait', tab_id: '1', text: 'destination ready' });
  assert.equal(result.found, true);
  assert.equal(probes, 2, 'wait did not retry the transient navigation failure');
});

test('wait operations on one tab are serialized', async () => {
  state.tabs.clear();
  state.identityFailures = 0;
  state.identityError = null;
  state.probeCalls = [];
  const firstTab = initialTab();
  const actions = createActions(firstTab);
  // Add the second tab to this pairing through the public open action.
  await actions.execute({ action: 'open', url: 'https://example.test/two' });
  const pending = new Map();
  state.probeHandler = text => new Promise(resolve => pending.set(text, resolve));
  const first = actions.execute({ action: 'wait', tab_id: '1', text: 'first' });
  const second = actions.execute({ action: 'wait', tab_id: '1', text: 'second' });
  await tick();
  assert.deepEqual(state.probeCalls, ['first']);
  pending.get('first')(true);
  assert.equal((await first).found, true);
  await tick();
  assert.deepEqual(state.probeCalls, ['first', 'second']);
  pending.get('second')(true);
  assert.equal((await second).found, true);
  actions.dispose();
  state.probeHandler = null;
});

test('invalid requests and unshared tabs fail before browser injection', async () => {
  state.tabs.clear();
  const actions = createActions(initialTab());
  await assert.rejects(
    actions.execute({ action: 'wait', tab_id: '1', text: '' }),
    error => error.code === 'invalid_request',
  );
  await assert.rejects(
    actions.execute({ action: 'snapshot', tab_id: '999' }),
    error => error.code === 'permission_denied',
  );
  actions.dispose();
});

test('engine detection covers Chromium-family UA markers and Firefox origin', () => {
  const originalURL = api.runtime.getURL;
  const originalNavigator = globalThis.navigator;
  try {
    api.runtime.getURL = () => 'chrome-extension://test/';
    for (const [userAgent, expected] of [
      ['Mozilla/5.0 Chrome/122.0.0.0 Safari/537.36 Edg/122.0.0.0', 'edge'],
      ['Mozilla/5.0 Chrome/122.0.0.0 Safari/537.36 OPR/108.0.0.0', 'opera'],
      ['Mozilla/5.0 Chrome/122.0.0.0 Safari/537.36 Vivaldi/6.5.0', 'vivaldi'],
      ['Mozilla/5.0 Chrome/122.0.0.0 Safari/537.36', 'chromium'],
    ]) {
      Object.defineProperty(globalThis, 'navigator', {
        configurable: true, value: { userAgent },
      });
      assert.equal(detectEngine(), expected);
    }
    Object.defineProperty(globalThis, 'navigator', {
      configurable: true, value: { userAgent: 'Mozilla/5.0 Chrome/122.0.0.0', brave: {} },
    });
    assert.equal(detectEngine(), 'brave');
    api.runtime.getURL = () => 'moz-extension://test/';
    assert.equal(detectEngine(), 'firefox');
  } finally {
    api.runtime.getURL = originalURL;
    Object.defineProperty(globalThis, 'navigator', {
      configurable: true, value: originalNavigator,
    });
  }
});
