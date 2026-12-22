// A small stand-in for the browser, enough to run a page module under Node.
//
// Not a DOM implementation: elements are plain objects with the properties
// and methods the page modules use, `getElementById` creates an element the
// first time an id is asked for (the markup is the template's business,
// checked by test_static_js), and selectors are the simple forms the pages
// write (`#id`, `.a.b`, `tag`, `[attr]`, `[attr="v"]`, and a descendant
// space). `install()` puts `document`, `window`, `fetch`, `localStorage`,
// `confirm`, `prompt` and `alert` on globalThis and returns handles to
// steer and inspect them.

class ClassList {
  constructor(node) { this.node = node; }
  _all() { return this.node.className.split(/\s+/).filter(Boolean); }
  _set(list) { this.node.className = list.join(" "); }
  contains(c) { return this._all().includes(c); }
  add(...cs) { const l = this._all(); cs.forEach(c => { if (!l.includes(c)) l.push(c); }); this._set(l); }
  remove(...cs) { this._set(this._all().filter(c => !cs.includes(c))); }
  toggle(c, force) {
    const on = force === undefined ? !this.contains(c) : Boolean(force);
    if (on) this.add(c); else this.remove(c);
    return on;
  }
}

class Style {
  setProperty(k, v) { this[k] = v; }
  getPropertyValue(k) { return this[k] || ""; }
}

export class FakeElement {
  constructor(tag, doc) {
    this.tagName = String(tag).toUpperCase();
    this.ownerDocument = doc;
    this.children = [];
    this.parentNode = null;
    this.className = "";
    this.classList = new ClassList(this);
    this.style = new Style();
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this._text = "";
    this._value = undefined;
    this.checked = false;
    this.disabled = false;
    this.required = false;
    this.readOnly = false;
    this.selected = false;
    this.title = "";
    this.id = "";
    this.files = [];
    this.scrollLeft = 0;
  }
  // An <option> with no value attribute is worth its text, as in a browser.
  get value() {
    if (this._value === undefined) return this.tagName === "OPTION" ? this.textContent : "";
    return this._value;
  }
  set value(v) { this._value = v === null || v === undefined ? "" : String(v); }
  get textContent() { return this._text + this.children.map(c => c.textContent).join(""); }
  set textContent(v) { this._text = v === null || v === undefined ? "" : String(v); this.children = []; }
  set innerHTML(v) { this._text = ""; this.children = []; }
  get innerHTML() { return this.textContent; }
  get parentElement() { return this.parentNode; }
  get offsetLeft() { return 0; }
  get clientWidth() { return 0; }
  get clientHeight() { return 0; }
  get scrollHeight() { return 0; }
  get lastChild() { return this.children[this.children.length - 1] || null; }
  get firstChild() { return this.children[0] || null; }
  get options() { return this.querySelectorAll("option"); }
  get selectedOptions() { return this.options.filter(o => o.selected); }
  appendChild(n) {
    if (n.parentNode) n.remove();
    n.parentNode = this;
    this.children.push(n);
    return n;
  }
  append(...ns) { ns.forEach(n => this.appendChild(n)); }
  replaceChildren(...ns) { this.children.forEach(c => { c.parentNode = null; }); this.children = []; this._text = ""; this.append(...ns); }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter(c => c !== this);
    this.parentNode = null;
  }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === "id") this.id = String(v); }
  getAttribute(k) { return k in this.attributes ? this.attributes[k] : null; }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter(f => f !== fn); }
  /** Run the handlers for `type` (and the `on<type>` property); resolves
   * when every async handler has. */
  async dispatch(type, extra = {}) {
    const ev = {type, target: this, currentTarget: this, defaultPrevented: false,
                preventDefault() { this.defaultPrevented = true; }, ...extra};
    const fns = [...(this.listeners[type] || [])];
    if (typeof this["on" + type] === "function") fns.push(this["on" + type]);
    for (const fn of fns) await fn(ev);
    return ev;
  }
  click() { return this.dispatch("click"); }
  reset() {
    this.querySelectorAll("input").forEach(i => { i.value = ""; i.checked = false; });
    this.querySelectorAll("select").forEach(s => { s.value = ""; });
  }
  scrollIntoView() {}
  focus() {}
  descendants() {
    const out = [];
    const walk = n => n.children.forEach(c => { out.push(c); walk(c); });
    walk(this);
    return out;
  }
  matches(sel) { return matchesCompound(this, sel); }
  querySelectorAll(selector) {
    return selector.split(",").flatMap(s => queryChain(this, s.trim().split(/\s+/)));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

function matchesCompound(node, sel) {
  const m = sel.match(/^([a-zA-Z0-9-]*)((?:[#.][\w-]+)*)((?:\[[^\]]+\])*)$/);
  if (!m) throw new Error("fake_dom: unsupported selector " + sel);
  const [, tag, idsClasses, attrs] = m;
  if (tag && node.tagName !== tag.toUpperCase()) return false;
  for (const part of idsClasses.match(/[#.][\w-]+/g) || []) {
    if (part[0] === "#" && node.id !== part.slice(1)) return false;
    if (part[0] === "." && !node.classList.contains(part.slice(1))) return false;
  }
  for (const a of attrs.match(/\[[^\]]+\]/g) || []) {
    const [, name, value] = a.match(/^\[([\w-]+)(?:="([^"]*)")?\]$/);
    let actual;
    if (name.startsWith("data-")) {
      const key = name.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase());
      actual = node.dataset[key];
    } else {
      actual = name in node.attributes ? node.attributes[name] : node[name];
    }
    if (actual === undefined || actual === null || actual === "") {
      if (value === undefined && name in node.attributes) continue;
      return false;
    }
    if (value !== undefined && String(actual) !== value) return false;
  }
  return true;
}

function queryChain(root, parts) {
  let scope = [root];
  parts.forEach((part, i) => {
    const found = [];
    scope.forEach(s => s.descendants().forEach(d => {
      if (matchesCompound(d, part) && !found.includes(d)) found.push(d);
    }));
    scope = found;
  });
  return scope;
}

/** Install the fakes. `routes` maps a URL prefix to a JSON body, a
 * `{status, body}` pair, or a function of (url, opts) returning either.
 * The longest matching prefix wins. */
export function install(routes = {}) {
  const doc = {
    hidden: false,
    listeners: {},
    createElement: tag => new FakeElement(tag, doc),
    createElementNS: (ns, tag) => {
      const n = new FakeElement(tag, doc);
      n.namespaceURI = ns;
      return n;
    },
    createTextNode: text => {
      const n = new FakeElement("#text", doc);
      n.textContent = text;
      return n;
    },
    title: "",
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    removeEventListener() {},
  };
  doc.body = new FakeElement("body", doc);
  const byId = {};
  doc.getElementById = id => {
    if (!byId[id]) {
      const found = doc.body.descendants().find(n => n.id === id);
      if (found) return found;
      byId[id] = new FakeElement("div", doc);
      byId[id].id = id;
      doc.body.appendChild(byId[id]);
    }
    return byId[id];
  };
  doc.querySelectorAll = sel => doc.body.querySelectorAll(sel);
  doc.querySelector = sel => (sel.startsWith("meta") ? null : doc.body.querySelector(sel));

  const requests = [];
  const fetchFn = async (url, opts = {}) => {
    const method = String(opts.method || "GET").toUpperCase();
    let body = opts.body;
    if (typeof body === "string") { try { body = JSON.parse(body); } catch (e) { /* as is */ } }
    requests.push({url: String(url), method, body});
    const key = Object.keys(routes).filter(k => String(url).startsWith(k))
      .sort((a, b) => b.length - a.length)[0];
    if (key === undefined) return {ok: false, status: 404, json: async () => ({})};
    let answer = routes[key];
    if (typeof answer === "function") answer = answer(String(url), {method, body});
    const pair = answer && answer.status !== undefined && "body" in answer
      ? answer : {status: 200, body: answer};
    return {ok: pair.status >= 200 && pair.status < 300, status: pair.status,
            json: async () => pair.body};
  };

  const store = {};
  const dialogs = {confirm: [], prompt: [], alert: []};
  const answers = {confirm: true, prompt: ""};
  const win = {
    scrollX: 0, scrollY: 0,
    scrollTo() {},
    print() {},
    listeners: {},
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    location: {hash: "", href: "", pathname: "/schedule", search: "", assign() {}},
    prompt: (msg, dflt) => { dialogs.prompt.push(msg); return answers.prompt; },
  };
  globalThis.document = doc;
  globalThis.window = win;
  globalThis.location = win.location;
  globalThis.history = {replaceState: (s, t, h) => { win.location.hash = h; }};
  globalThis.fetch = fetchFn;
  globalThis.localStorage = {
    getItem: k => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: k => { delete store[k]; },
  };
  globalThis.confirm = msg => { dialogs.confirm.push(msg); return answers.confirm; };
  globalThis.alert = msg => { dialogs.alert.push(msg); };
  return {doc, win, requests, routes, store, dialogs, answers,
          byId: id => doc.getElementById(id)};
}

/** Let pending promise chains run. */
export const settle = (n = 20) => new Promise(resolve => {
  let i = 0;
  const step = () => (++i >= n ? resolve() : setImmediate(step));
  setImmediate(step);
});

/** Add `<option>`s to a select. */
export function options(select, values) {
  values.forEach(v => {
    const o = document.createElement("option");
    o.value = String(v);
    o.textContent = String(v);
    select.appendChild(o);
  });
  return select;
}
