import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { JSDOM } from 'jsdom';

const source = await readFile(new URL('../src/page-agent.js', import.meta.url), 'utf8');

function page() {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', {
    url: 'https://example.test/form', runScripts: 'outside-only',
  });
  const { window } = dom;
  window.crypto.getRandomValues = array => array.fill(7);
  window.HTMLElement.prototype.checkVisibility = () => true;
  window.HTMLElement.prototype.getClientRects = () => [{}];
  window.HTMLElement.prototype.scrollIntoView = () => {};
  Object.defineProperty(window.HTMLElement.prototype, 'innerText', {
    configurable: true,
    get() { return this.textContent; },
    set(value) { this.textContent = value; },
  });
  window.document.elementFromPoint = () => null;
  window.eval(source.replace('export function pageAction', 'function pageAction'));
  return { dom, window, action: window.eval('pageAction') };
}

function snapshot(window, pair = 'pair') {
  return window.eval('pageAction')(pair, 'snapshot', 'snapshot');
}

test('snapshot redacts passwords, OTP, and payment values without losing ordinary values', () => {
  const { window } = page();
  window.document.body.innerHTML = `
    <label>Search<input id="search" aria-label="Search" value="visible"></label>
    <label>Password<input id="password" type="password" aria-label="Password" value="password-secret"></label>
    <label>OTP<input id="otp" aria-label="OTP" autocomplete="one-time-code" value="123456"></label>
    <label>Card<input id="card" aria-label="Card" autocomplete="cc-number" value="4111111111111111"></label>`;
  const result = snapshot(window);
  const serialized = JSON.stringify(result);
  assert.equal(serialized.includes('password-secret'), false);
  assert.equal(serialized.includes('123456'), false);
  assert.equal(serialized.includes('4111111111111111'), false);
  const elements = Object.fromEntries(result.elements.map(element => [element.name, element]));
  assert.equal(elements.Search.value, 'visible');
  for (const name of ['Password', 'OTP', 'Card']) {
    assert.equal(elements[name].redacted, true);
    assert.equal('value' in elements[name], false);
  }
});

test('snapshot bounds candidate traversal and preserves reference order', () => {
  const { window } = page();
  const fragment = window.document.createDocumentFragment();
  for (let index = 0; index < 5000; index += 1) {
    const button = window.document.createElement('button');
    button.textContent = `Button ${index}`;
    fragment.appendChild(button);
  }
  window.document.body.appendChild(fragment);
  const result = snapshot(window);
  assert.equal(result.elements.length, 256);
  assert.equal(result.elements[0].name, 'Button 0');
  assert.equal(result.elements.at(-1).name, 'Button 255');
  assert.match(result.elements[0].reference, /^snapshot:1$/);
});

test('probe is case-sensitive and select uses exact option values', () => {
  const { window } = page();
  window.document.body.innerHTML = '<p>Case Sensitive</p><select id="choice"><option value="a">A</option><option value="b">B</option></select>';
  assert.equal(window.eval('pageAction')('pair', 'probe', { text: 'case sensitive' }).found, false);
  assert.equal(window.eval('pageAction')('pair', 'probe', { text: 'Case Sensitive' }).found, true);
  const first = snapshot(window);
  const reference = first.elements.find(element => element.role === 'combobox').reference;
  const selected = window.eval('pageAction')('pair', 'select', { element_ref: reference, value: 'b' });
  assert.equal(selected.delivery, 'delivered');
  assert.equal(window.document.querySelector('select').value, 'b');
  const missing = window.eval('pageAction')('pair', 'select', { element_ref: reference, value: 'a b' });
  assert.equal(missing.error.code, 'invalid_request');
});

test('page exceptions become structured errors and do not leak exception text', () => {
  const { window } = page();
  window.document.body.innerHTML = '<input id="secret" aria-label="Secret">';
  const result = window.eval('pageAction')('pair', 'fill', {
    element_ref: 'missing:1', text: 'do-not-leak-this',
  });
  assert.equal(result.error.code, 'target_changed');
  assert.equal(JSON.stringify(result).includes('do-not-leak-this'), false);
});
