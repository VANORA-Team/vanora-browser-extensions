// The browser serializes this function into its isolated extension world.
// All page arguments are data. DOM references stay in the originating document.
globalThis.vanoraPageAction = function vanoraPageAction(pair, operation, argument) {
  const fail = (code, message, delivery = 'not_sent') => ({error: {code, message, delivery}});
  const stale = () => fail('target_changed', 'The document or element changed. Take a new snapshot.');
  const url = new URL(location.href);
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.href.length > 16384) {
    return fail('permission_denied', 'Only ordinary HTTP(S) documents can be shared.');
  }
  const slot = Symbol.for('vanora.browser.sharedDocument');
  let state = globalThis[slot];
  if (!state || state.pair !== pair || state.root !== document.documentElement) {
    const identity = Array.from(crypto.getRandomValues(new Uint32Array(4)), n => n.toString(16)).join('-');
    if (!state) {
      // A document restored from the back/forward cache must take a fresh snapshot.
      addEventListener('pagehide', () => globalThis[slot]?.refs.clear());
    }
    state = {pair, root: document.documentElement, identity, refs: new Map(), href: location.href};
    globalThis[slot] = state;
  }
  if (state.href !== location.href) {
    state.refs.clear();
    state.href = location.href;
  }
  if (operation === 'identity') return {identity: state.identity, url: location.href};
  if (operation === 'snapshot') {
    state.refs.clear();
    const elements = [];
    const text = (document.body?.innerText || '').slice(0, 16384);
    const title = document.title.slice(0, 512);
    // The stdio bridge uses ASCII JSON escapes and caps a text reply at 256 KiB.
    const byteLength = value => JSON.stringify(value).replace(/[^\x00-\x7F]/g, '000000').length;
    let remaining = 250 * 1024 - byteLength([location.href, title, text]);
    const candidates = document.querySelectorAll(
      'a[href],button,input:not([type=hidden]),select,textarea,summary,[contenteditable],[role],[tabindex]'
    );
    for (const node of candidates) {
      if (!isVisible(node)) continue;
      const reference = argument + ':' + (elements.length + 1);
      const role = node.getAttribute('role') || ({
        a: 'link', textarea: 'textbox', select: 'combobox', summary: 'button',
        input: ({checkbox: 'checkbox', radio: 'radio', button: 'button', submit: 'button',
          reset: 'button', range: 'slider', number: 'spinbutton'})[node.type] || 'textbox',
      })[node.localName] || (node.isContentEditable ? 'textbox' : node.localName);
      const labelled = (node.getAttribute('aria-labelledby') || '').trim().split(/\s+/).slice(0, 16)
        .map(id => document.getElementById(id)?.textContent?.slice(0, 512) || '').join(' ').trim();
      const name = labelled || node.getAttribute('aria-label') || node.labels?.[0]?.innerText ||
        node.innerText || node.getAttribute('placeholder') || node.getAttribute('alt') ||
        (['button', 'submit', 'reset'].includes(node.type) ? node.value : '') || node.title || '';
      const element = {reference, role: role.slice(0, 80), name: name.trim().slice(0, 512)};
      remaining -= byteLength(element) + 1;
      if (remaining < 0) break;
      elements.push(element);
      state.refs.set(reference, node);
      if (elements.length >= 256) break;
    }
    return {document: state.identity, url: location.href, title, text, elements};
  }
  if (operation === 'scroll') {
    window.scrollBy({left: argument.delta_x, top: argument.delta_y, behavior: 'instant'});
    return {delivery: 'delivered'};
  }
  if (operation === 'press') return press(argument);

  const node = state.refs.get(argument.element_ref);
  if (!node || !node.isConnected || node.ownerDocument !== document) return stale();
  if (!isVisible(node) || node.closest('[inert], [aria-disabled="true"]') || node.matches(':disabled')) {
    return fail('input_failed', 'The referenced element is hidden or disabled.');
  }
  if (operation === 'fill' && (!editable(node) || node.readOnly)) {
    return fail('input_failed', 'The referenced element is not editable.');
  }
  if (operation === 'fill' && node.localName === 'input' && /[\n\r]/.test(argument.text)) {
    return fail('invalid_request', 'The referenced input accepts one line of text.');
  }
  node.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
  const rect = node.getBoundingClientRect();
  const x = (Math.max(0, rect.left) + Math.min(innerWidth, rect.right)) / 2;
  const y = (Math.max(0, rect.top) + Math.min(innerHeight, rect.bottom)) / 2;
  const hit = document.elementFromPoint(x, y);
  if (!hit || (hit !== node && !node.contains(hit))) {
    return fail('input_failed', 'Another element covers the referenced control.');
  }
  node.focus({preventScroll: true});
  if (!node.isConnected || node.ownerDocument !== document) return stale();
  if (operation === 'click') {
    if (typeof node.click !== 'function') return fail('input_failed', 'This element cannot be clicked.');
    node.click();
    return {delivery: 'delivered'};
  }
  if (operation !== 'fill') return fail('unsupported_action', 'Unknown page operation.');
  if (document.activeElement !== node) return fail('input_failed', 'The control lost keyboard focus.');
  const value = argument.text.replace(/\r\n?/g, '\n');
  if (node.isContentEditable) {
    const range = document.createRange();
    range.selectNodeContents(node);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    if (!document.execCommand(value ? 'insertText' : 'delete', false, value)) {
      return fail('input_failed', 'The editor rejected the replacement text.', 'unknown');
    }
  } else {
    const proto = node.localName === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(node, value);
    node.dispatchEvent(new InputEvent('input', {bubbles: true, composed: true, inputType: 'insertReplacementText', data: value}));
    node.dispatchEvent(new Event('change', {bubbles: true}));
  }
  return {delivery: 'delivered'};

  function isVisible(element) {
    return element.getClientRects().length > 0 && element.checkVisibility({
      checkOpacity: true, checkVisibilityCSS: true, opacityProperty: true, visibilityProperty: true,
    });
  }

  function editable(element) {
    return element.isContentEditable || element.localName === 'textarea' ||
      (element.localName === 'input' && ['text','search','email','tel','url','password','number'].includes(element.type));
  }

  // Firefox WebExtensions have no trusted keyboard injection API. Dispatch page
  // events and implement supported editing, focus, and form defaults explicitly.
  function press(spec) {
    const target = document.activeElement || document.body;
    if (!target || target.localName === 'iframe') return fail('input_failed', 'Focus a control in the top-level document.');
    const init = {key: spec.key, code: spec.code, bubbles: true, cancelable: true, composed: true,
      shiftKey: spec.shift, ctrlKey: spec.ctrl, altKey: spec.alt, metaKey: spec.meta};
    const event = name => new KeyboardEvent(name, init);
    if (target.dispatchEvent(event('keydown'))) {
      const key = spec.key;
      const textControl = editable(target) && !target.readOnly;
      const modified = spec.ctrl || spec.alt || spec.meta;
      if (key === 'Tab' && !modified) {
        const selector = 'a[href],button,input,select,textarea,summary,[tabindex],[contenteditable="true"]';
        const visible = Array.from(document.querySelectorAll(selector)).filter(element =>
          element.tabIndex >= 0 && !element.matches(':disabled') && !element.closest('[inert]') && isVisible(element)
        );
        visible.sort((a,b) => (a.tabIndex || Infinity) - (b.tabIndex || Infinity));
        const index = visible.indexOf(target);
        const next = spec.shift ? (index <= 0 ? visible.length - 1 : index - 1) : (index + 1) % visible.length;
        visible[next]?.focus();
      } else if (!modified && key === 'Enter') {
        if (target.matches('button,a[href],summary,input[type=button],input[type=reset],input[type=submit]')) target.click();
        else if (target.localName === 'input' && target.form) {
          const submit = Array.from(target.form.elements).find(el => ['submit','image'].includes(el.type) && !el.disabled);
          if (submit) submit.click();
          else target.form.requestSubmit();
        } else if (textControl) document.execCommand('insertLineBreak');
      } else if (textControl && (spec.ctrl || spec.meta) && !spec.alt && key.toLowerCase() === 'a') {
        if (typeof target.select === 'function') target.select();
        else document.execCommand('selectAll');
      } else if (!modified && textControl && (key === 'Delete' || key === 'Backspace')) {
        document.execCommand(key === 'Delete' ? 'forwardDelete' : 'delete');
      } else if (!modified && textControl && Array.from(key).length === 1) {
        document.execCommand('insertText', false, key);
      } else if (!modified && key === ' ' && target.matches('button,input[type=checkbox],input[type=radio]')) {
        target.click();
      } else if (!modified && textControl && ['Home','End','ArrowLeft','ArrowRight'].includes(key) &&
          typeof target.selectionStart === 'number') {
        const start = target.selectionStart, end = target.selectionEnd;
        const forward = key === 'End' || key === 'ArrowRight';
        const next = key === 'Home' ? 0 : key === 'End' ? target.value.length :
          forward ? (end > start && !spec.shift ? end : Math.min(target.value.length,end+1)) :
          (end > start && !spec.shift ? start : Math.max(0,start-1));
        target.setSelectionRange(spec.shift ? Math.min(start,next) : next, spec.shift ? Math.max(end,next) : next);
      } else if (!modified && !textControl) {
        const dy = {PageDown: innerHeight, PageUp: -innerHeight, ArrowDown: 40, ArrowUp: -40,
          ' ': spec.shift ? -innerHeight : innerHeight, Home: -document.documentElement.scrollHeight, End: document.documentElement.scrollHeight}[key];
        if (dy !== undefined) window.scrollBy({top: dy, behavior: 'instant'});
      }
    }
    (document.activeElement || target).dispatchEvent(event('keyup'));
    return {delivery: 'delivered'};
  }
};
