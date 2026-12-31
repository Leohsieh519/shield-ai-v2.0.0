// 自己寫的最小 DOM：只管結構、屬性、事件、選擇器，不排版（#707 研究用原型）。
(() => {
'use strict';
const G = globalThis;
const VOID = new Set('area base br col embed hr img input link meta param source track wbr'.split(' '));
const RAW = new Set(['script', 'style', 'textarea', 'title', 'noscript', 'iframe', 'xmp', 'noembed']);
const SVG_NS = 'http://www.w3.org/2000/svg', HTML_NS = 'http://www.w3.org/1999/xhtml';
let version = 0, observers = 0;
const hooks = { connected() {}, resolve: (u) => u, base: () => 'about:blank' };

// ── 事件 ──
class Event {
  constructor(type, init = {}) {
    this.type = String(type); this.bubbles = !!init.bubbles; this.cancelable = !!init.cancelable;
    this.composed = !!init.composed; this.defaultPrevented = false; this.target = null;
    this.currentTarget = null; this.eventPhase = 0; this.timeStamp = G.performance ? performance.now() : 0;
    this.isTrusted = false; this._stop = this._now = false;
  }
  get srcElement() { return this.target; }
  get returnValue() { return !this.defaultPrevented; }
  get cancelBubble() { return this._stop; }
  set cancelBubble(v) { if (v) this._stop = true; }
  preventDefault() { if (this.cancelable) this.defaultPrevented = true; }
  stopPropagation() { this._stop = true; }
  stopImmediatePropagation() { this._stop = this._now = true; }
  composedPath() { const out = []; for (let n = this.target; n; n = n.parentNode || n.host) out.push(n); out.push(G); return out; }
  initEvent(t, b, c) { this.type = t; this.bubbles = !!b; this.cancelable = !!c; }
}
Object.assign(Event, { NONE: 0, CAPTURING_PHASE: 1, AT_TARGET: 2, BUBBLING_PHASE: 3 });
class CustomEvent extends Event {
  constructor(t, i = {}) { super(t, i); this.detail = i.detail ?? null; }
  initCustomEvent(t, b, c, d) { this.initEvent(t, b, c); this.detail = d; }
}
const eventClass = (...fields) => class extends Event {
  constructor(t, i = {}) { super(t, i); for (const f of fields) this[f] = i[f] ?? null; }
};
const report = (e) => { if (G.__host) __host.error(e); };
class EventTarget {
  addEventListener(type, fn, opt) {
    if (!fn) return;
    const capture = typeof opt === 'object' && opt ? !!opt.capture : !!opt;
    const map = this._on || (Object.defineProperty(this, '_on', { value: new Map(), configurable: true }), this._on);
    const list = map.get(type) || (map.set(type, []), map.get(type));
    if (list.some((l) => l.fn === fn && l.capture === capture)) return;
    const item = { fn, capture, once: !!(opt && opt.once) };
    list.push(item);
    if (opt && opt.signal) opt.signal.addEventListener('abort', () => this.removeEventListener(type, fn, capture));
  }
  removeEventListener(type, fn, opt) {
    const capture = typeof opt === 'object' && opt ? !!opt.capture : !!opt;
    const list = this._on && this._on.get(type);
    if (!list) return;
    const i = list.findIndex((l) => l.fn === fn && l.capture === capture);
    if (i >= 0) this._on.set(type, list.filter((_, j) => j !== i));
  }
  dispatchEvent(ev) {
    ev.target = this;
    const path = [];
    for (let n = this.parentNode || this.host; n; n = n.parentNode || n.host) path.push(n);
    if (this !== G && path.length && path[path.length - 1].nodeType === 9 && ev.type !== 'load') path.push(G);
    else if (this.nodeType === 9) path.push(G);
    for (let i = path.length - 1; i >= 0 && !ev._stop; i--) fire(path[i], ev, true, 1);
    if (!ev._stop) { fire(this, ev, true, 2); if (!ev._now) fire(this, ev, false, 2); }
    if (ev.bubbles) for (let i = 0; i < path.length && !ev._stop; i++) fire(path[i], ev, false, 3);
    ev.currentTarget = null; ev.eventPhase = 0;
    return !ev.defaultPrevented;
  }
}
function fire(node, ev, capture, phase) {
  ev.currentTarget = node; ev.eventPhase = phase;
  const list = node._on && node._on.get(ev.type);
  if (list) for (const l of list) {
    if (l.capture !== capture) continue;
    if (l.once) node.removeEventListener(ev.type, l.fn, l.capture);
    try { typeof l.fn === 'function' ? l.fn.call(node, ev) : l.fn.handleEvent(ev); } catch (e) { report(e); }
    if (ev._now) return;
  }
  if (!capture) {
    let h = node['on' + ev.type];
    if (h === null && node.getAttribute && node.getAttribute('on' + ev.type)) {
      try { h = node['on' + ev.type] = new Function('event', node.getAttribute('on' + ev.type)); } catch (e) { report(e); }
    }
    if (typeof h === 'function') try { if (h.call(node, ev) === false) ev.preventDefault(); } catch (e) { report(e); }
  }
}

// ── MutationObserver ──
const pending = new Set();
class MutationObserver {
  constructor(cb) { this._cb = cb; this._q = []; this._nodes = new Set(); }
  observe(node, opt) {
    if (!node._obs) Object.defineProperty(node, '_obs', { value: [], writable: true, configurable: true });
    node._obs = node._obs.filter((o) => o.mo !== this); node._obs.push({ mo: this, opt });
    this._nodes.add(node); observers++;
  }
  disconnect() { for (const n of this._nodes) { n._obs = n._obs.filter((o) => o.mo !== this); observers--; } this._nodes.clear(); this._q = []; }
  takeRecords() { const q = this._q; this._q = []; return q; }
}
function mutated(target, type, extra) {
  version++;
  if (!observers) return;
  const seen = new Set();
  for (let n = target; n; n = n.parentNode) for (const { mo, opt } of n._obs || []) {
    if (seen.has(mo) || (n !== target && !opt.subtree)) continue;
    const want = type === 'attributes' ? opt.attributes ?? !!(opt.attributeFilter || opt.attributeOldValue) : opt[type];
    if (!want || (type === 'attributes' && opt.attributeFilter && !opt.attributeFilter.includes(extra.attributeName))) continue;
    seen.add(mo);
    mo._q.push({ type, target, addedNodes: [], removedNodes: [], previousSibling: null, nextSibling: null, attributeName: null, attributeNamespace: null, oldValue: null, ...extra });
    if (!pending.size) queueMicrotask(() => { const all = [...pending]; pending.clear(); for (const m of all) { const q = m.takeRecords(); if (q.length) try { m._cb(q, m); } catch (e) { report(e); } } });
    pending.add(mo);
  }
}

// ── 節點 ──
class NodeList extends Array {
  item(i) { return this[i] ?? null; }
  namedItem(n) { return this.find((e) => e.id === n || e.getAttribute('name') === n) ?? null; }
  static get [Symbol.species]() { return Array; }
}
class HTMLCollection extends NodeList {}
class NamedNodeMap extends Array { static get [Symbol.species]() { return Array; } }
const listOf = (nodes, C = NodeList) => { const l = new C(); for (const n of nodes) l.push(n); return l; };
// 會跟著文件變動的清單：每次讀取時，文件有變才重算
function live(compute) {
  let at = -1, now;
  const fresh = () => { if (at !== version) { now = listOf(compute(), HTMLCollection); at = version; } return now; };
  return new Proxy(new HTMLCollection(), {
    get(_, k) { const l = fresh(); const v = l[k]; return typeof v === 'function' ? v.bind(l) : v === undefined && typeof k === 'string' ? l.namedItem(k) ?? undefined : v; },
    has(_, k) { return k in fresh(); }, ownKeys() { return Reflect.ownKeys(fresh()); },
    getOwnPropertyDescriptor(_, k) { const d = Object.getOwnPropertyDescriptor(fresh(), k); if (d && k !== 'length') d.configurable = true; return d; },
  });
}
class Node extends EventTarget {
  constructor() { super(); this.parentNode = this.firstChild = this.lastChild = this.nextSibling = this.previousSibling = null; }
  get nodeType() { return this._nt; } get nodeName() { return this._nn; }
  get ownerDocument() { return this._doc || G.document; }
  get parentElement() { const p = this.parentNode; return p && p.nodeType === 1 ? p : null; }
  get childNodes() {
    if (this._cnv !== version) { Object.defineProperty(this, '_cn', { value: listOf(kids(this)), configurable: true }); Object.defineProperty(this, '_cnv', { value: version, configurable: true }); }
    return this._cn;
  }
  get isConnected() { return this.getRootNode({ composed: true }).nodeType === 9; }
  get baseURI() { return hooks.base(); }
  get nodeValue() { return null; }
  set nodeValue(_) {}
  hasChildNodes() { return !!this.firstChild; }
  getRootNode(opt) { let n = this; for (;;) { if (n.parentNode) n = n.parentNode; else if (opt && opt.composed && n.host) n = n.host; else return n; } }
  contains(o) { for (; o; o = o.parentNode) if (o === this) return true; return false; }
  appendChild(n) { return this.insertBefore(n, null); }
  insertBefore(n, ref) {
    if (!n || !(n instanceof Node)) throw new TypeError('insertBefore：不是節點');
    if (n.contains(this)) throw new DOMException('不能放進自己裡面', 'HierarchyRequestError');
    if (ref && ref.parentNode !== this) throw new DOMException('參考的節點不在這裡', 'NotFoundError');
    const all = n.nodeType === 11 ? [...kids(n)] : [n];
    if (ref === n) ref = n.nextSibling;
    for (const c of all) { if (c.parentNode) c.parentNode.removeChild(c); link(this, c, ref || null); }
    if (all.length) mutated(this, 'childList', { addedNodes: listOf(all), nextSibling: ref || null, previousSibling: all[0].previousSibling });
    if (this.isConnected) for (const c of all) connect(c);
    return n;
  }
  removeChild(c) {
    if (!c || c.parentNode !== this) throw new DOMException('不是子節點', 'NotFoundError');
    const was = this.isConnected, next = c.nextSibling, prev = c.previousSibling;
    if (prev) prev.nextSibling = next; else this.firstChild = next;
    if (next) next.previousSibling = prev; else this.lastChild = prev;
    c.parentNode = c.nextSibling = c.previousSibling = null;
    mutated(this, 'childList', { removedNodes: listOf([c]), nextSibling: next, previousSibling: prev });
    if (was && registry.size) for (const e of walk(c)) if (e.disconnectedCallback && e._ce) tryCall(e, 'disconnectedCallback');
    return c;
  }
  replaceChild(n, old) { const next = old.nextSibling === n ? n.nextSibling : old.nextSibling; this.removeChild(old); this.insertBefore(n, next); return old; }
  cloneNode(deep) {
    const c = this._clone();
    if (deep) for (const k of kids(this)) link(c, k.cloneNode(true), null);
    if (deep && this._content) for (const k of kids(this._content)) link(c.content, k.cloneNode(true), null);
    return c;
  }
  get textContent() { let s = ''; for (const n of walk(this)) if (n.nodeType === 3) s += n.data; return s; }
  set textContent(v) { clear(this); if (v !== null && v !== undefined && v !== '') this.appendChild(new Text(v)); }
  normalize() {}
  isSameNode(o) { return o === this; }
  isEqualNode(o) { return !!o && toHtml(this) === toHtml(o); }
  lookupNamespaceURI() { return null; }
  compareDocumentPosition(o) {
    if (o === this) return 0;
    if (this.contains(o)) return 20;
    if (o.contains(this)) return 10;
    const path = (n) => { const p = []; for (; n; n = n.parentNode) p.unshift(n); return p; };
    const a = path(this), b = path(o);
    if (a[0] !== b[0]) return 35;
    let i = 0; while (a[i] === b[i]) i++;
    for (let n = a[i]; n; n = n.nextSibling) if (n === b[i]) return 4;
    return 2;
  }
}
const NODE_TYPES = { ELEMENT_NODE: 1, ATTRIBUTE_NODE: 2, TEXT_NODE: 3, CDATA_SECTION_NODE: 4, PROCESSING_INSTRUCTION_NODE: 7, COMMENT_NODE: 8, DOCUMENT_NODE: 9, DOCUMENT_TYPE_NODE: 10, DOCUMENT_FRAGMENT_NODE: 11, DOCUMENT_POSITION_DISCONNECTED: 1, DOCUMENT_POSITION_PRECEDING: 2, DOCUMENT_POSITION_FOLLOWING: 4, DOCUMENT_POSITION_CONTAINS: 8, DOCUMENT_POSITION_CONTAINED_BY: 16 };
// 網站的清理程式（DOMPurify）會直接從 Node.prototype 拿這些 getter，所以不能只是物件自己的欄位
for (const [k, f] of Object.entries({ parentNode: '_p', firstChild: '_f', lastChild: '_l', nextSibling: '_n', previousSibling: '_b' })) Object.defineProperty(Node.prototype, k, { configurable: true, enumerable: true, get() { return this[f]; }, set(v) { this[f] = v; } });
Object.assign(Node, NODE_TYPES); Object.assign(Node.prototype, NODE_TYPES);
function* kids(n) { for (let c = n.firstChild; c; ) { const next = c.nextSibling; yield c; c = next; } }
function* walk(root) {
  let n = root;
  for (;;) {
    yield n;
    if (n.firstChild) { n = n.firstChild; continue; }
    while (n !== root && !n.nextSibling) { n = n.parentNode; if (!n) return; }
    if (n === root) return;
    n = n.nextSibling;
  }
}
function link(p, c, ref) {
  c.parentNode = p; c.nextSibling = ref; c.previousSibling = ref ? ref.previousSibling : p.lastChild;
  if (c.previousSibling) c.previousSibling.nextSibling = c; else p.firstChild = c;
  if (ref) ref.previousSibling = c; else p.lastChild = c;
}
function clear(n) { const gone = [...kids(n)]; if (!gone.length) return; for (const c of gone) c.parentNode = c.nextSibling = c.previousSibling = null; n.firstChild = n.lastChild = null; mutated(n, 'childList', { removedNodes: listOf(gone) }); }
function tryCall(e, name, ...args) { try { e[name](...args); } catch (x) { report(x); } }
function connect(n) {
  for (const e of [...walk(n)]) if (e.nodeType === 1) {
    if (registry.size) { upgrade(e); if (e._ce && e.connectedCallback && e.isConnected) tryCall(e, 'connectedCallback'); if (e._shadow) connect(e._shadow); }
    if (e.localName === 'script' || e.localName === 'link' || e.localName === 'iframe') hooks.connected(e);
  }
}
class CharacterData extends Node {
  constructor(d) { super(); this._d = d === undefined ? '' : String(d); }
  get data() { return this._d; }
  set data(v) { this._d = v === null ? '' : String(v); mutated(this, 'characterData', {}); }
  get nodeValue() { return this._d; } set nodeValue(v) { this.data = v; }
  get textContent() { return this._d; } set textContent(v) { this.data = v; }
  get length() { return this._d.length; }
  appendData(s) { this.data += s; }
  substringData(a, n) { return this._d.substr(a, n); }
  deleteData(a, n) { this.data = this._d.slice(0, a) + this._d.slice(a + n); }
  insertData(a, s) { this.data = this._d.slice(0, a) + s + this._d.slice(a); }
  replaceData(a, n, s) { this.data = this._d.slice(0, a) + s + this._d.slice(a + n); }
  _clone() { return new this.constructor(this._d); }
}
class Text extends CharacterData {
  get _nt() { return 3; } get _nn() { return '#text'; } get wholeText() { return this._d; }
  splitText(i) { const t = new Text(this._d.slice(i)); this.data = this._d.slice(0, i); if (this.parentNode) this.parentNode.insertBefore(t, this.nextSibling); return t; }
}
class CDATASection extends Text {} class ProcessingInstruction extends CharacterData {}
class Comment extends CharacterData { get _nt() { return 8; } get _nn() { return '#comment'; } }
class DocumentType extends Node { constructor(n) { super(); this.name = n; this.publicId = this.systemId = ''; } get _nt() { return 10; } get _nn() { return this.name; } _clone() { return new DocumentType(this.name); } }

// Element、Document、DocumentFragment 共用
const parentMixin = {
  get children() { return live(() => [...kids(this)].filter((n) => n.nodeType === 1)); },
  get childElementCount() { let c = 0; for (const n of kids(this)) if (n.nodeType === 1) c++; return c; },
  get firstElementChild() { let n = this.firstChild; while (n && n.nodeType !== 1) n = n.nextSibling; return n; },
  get lastElementChild() { let n = this.lastChild; while (n && n.nodeType !== 1) n = n.previousSibling; return n; },
  append(...a) { for (const n of a) this.appendChild(toNode(n)); },
  prepend(...a) { const f = this.firstChild; for (const n of a) this.insertBefore(toNode(n), f); },
  replaceChildren(...a) { clear(this); this.append(...a); },
  querySelector(s) { const m = compile(s); for (const e of walk(this)) if (e !== this && e.nodeType === 1 && m(e, this)) return e; return null; },
  querySelectorAll(s) { const m = compile(s), out = new NodeList(); for (const e of walk(this)) if (e !== this && e.nodeType === 1 && m(e, this)) out.push(e); return out; },
  getElementsByTagName(t) { t = t.toLowerCase(); return live(() => { const o = []; for (const e of walk(this)) if (e !== this && e.nodeType === 1 && (t === '*' || e.localName.toLowerCase() === t)) o.push(e); return o; }); },
  getElementsByTagNameNS(_, t) { return this.getElementsByTagName(t); },
  getElementsByClassName(c) { const w = c.split(/\s+/).filter(Boolean); return live(() => { const o = []; for (const e of walk(this)) if (e !== this && e.nodeType === 1) { const h = (e.getAttribute('class') || '').split(/\s+/); if (w.every((x) => h.includes(x))) o.push(e); } return o; }); },
};
const childMixin = {
  remove() { if (this.parentNode) this.parentNode.removeChild(this); },
  before(...a) { for (const n of a) this.parentNode.insertBefore(toNode(n), this); },
  after(...a) { const r = this.nextSibling; for (const n of a) this.parentNode.insertBefore(toNode(n), r); },
  replaceWith(...a) { const p = this.parentNode, r = this.nextSibling; if (!p) return; p.removeChild(this); for (const n of a) p.insertBefore(toNode(n), r); },
  get nextElementSibling() { let n = this.nextSibling; while (n && n.nodeType !== 1) n = n.nextSibling; return n; },
  get previousElementSibling() { let n = this.previousSibling; while (n && n.nodeType !== 1) n = n.previousSibling; return n; },
};
const toNode = (n) => (n instanceof Node ? n : new Text(n));
const mix = (C, m) => Object.defineProperties(C.prototype, Object.getOwnPropertyDescriptors(m));
mix(CharacterData, childMixin); mix(DocumentType, childMixin);

class DocumentFragment extends Node { get _nt() { return 11; } get _nn() { return '#document-fragment'; } _clone() { return new DocumentFragment(); } getElementById(i) { return byId(this, i); } }
mix(DocumentFragment, parentMixin);
class ShadowRoot extends DocumentFragment {
  get innerHTML() { return inner(this); } set innerHTML(h) { clear(this); for (const n of parseFragment(h)) this.appendChild(n); }
  get activeElement() { return null; }
}
const byId = (root, id) => { id = String(id); for (const e of walk(root)) if (e.nodeType === 1 && e._a && e._a.get('id') === id) return e; return null; };

class DOMTokenList {
  constructor(el, attr = 'class') { this._e = el; this._n = attr; }
  get _l() { return (this._e.getAttribute(this._n) || '').split(/\s+/).filter(Boolean); }
  _s(l) { this._e.setAttribute(this._n, l.join(' ')); }
  get length() { return this._l.length; } get value() { return this._e.getAttribute(this._n) || ''; } set value(v) { this._e.setAttribute(this._n, v); }
  add(...c) { this._s([...new Set([...this._l, ...c.map(String)])]); }
  remove(...c) { if (this._e.hasAttribute(this._n)) this._s(this._l.filter((x) => !c.includes(x))); }
  toggle(c, f) { const has = this._l.includes(c), want = f === undefined ? !has : !!f; if (want !== has) want ? this.add(c) : this.remove(c); return want; }
  contains(c) { return this._l.includes(c); }
  replace(a, b) { if (!this.contains(a)) return false; this._s(this._l.map((x) => (x === a ? b : x))); return true; }
  item(i) { return this._l[i] ?? null; } forEach(f, t) { this._l.forEach(f, t); } supports() { return true; }
  entries() { return this._l.entries(); } toString() { return this.value; } [Symbol.iterator]() { return this._l[Symbol.iterator](); }
}
const kebab = (k) => (k.startsWith('--') ? k : k.replace(/^(webkit|moz|ms)(?=[A-Z])/, '-$1').replace(/[A-Z]/g, (c) => '-' + c.toLowerCase()));
class CSSStyleDeclaration {
  constructor(el) { Object.defineProperty(this, '_e', { value: el }); }
  _get() { const m = new Map(); for (const p of ((this._e && this._e.getAttribute('style')) || '').split(/;(?![^(]*\))/)) { const i = p.indexOf(':'); if (i > 0) m.set(p.slice(0, i).trim(), p.slice(i + 1).trim()); } return m; }
  _put(m) { if (this._e) this._e.setAttribute('style', [...m].map(([k, v]) => `${k}: ${v};`).join(' ')); }
  getPropertyValue(k) { return (this._get().get(k) || '').replace(/\s*!important$/, ''); }
  getPropertyPriority() { return ''; }
  setProperty(k, v, p) { const m = this._get(); if (v === '' || v === null || v === undefined) m.delete(k); else m.set(k, v + (p ? ' !important' : '')); this._put(m); }
  removeProperty(k) { const o = this.getPropertyValue(k); this.setProperty(k, ''); return o; }
  get cssText() { return (this._e && this._e.getAttribute('style')) || ''; } set cssText(v) { if (this._e) this._e.setAttribute('style', v); }
  [Symbol.iterator]() { return this._get().keys(); } get length() { return this._get().size; } item(i) { return [...this._get().keys()][i] || ''; }
}
const styleOf = (el, base = {}) => new Proxy(new CSSStyleDeclaration(el), {
  get(t, k) { if (typeof k !== 'string' || k in t) { const v = t[k]; return typeof v === 'function' ? v.bind(t) : v; } if (/^\d+$/.test(k)) return t.item(+k); k = k === 'cssFloat' ? 'float' : kebab(k); return t.getPropertyValue(k) || base[k] || ''; },
  set(t, k, v) { if (k === 'cssText') t.cssText = v; else t.setProperty(k === 'cssFloat' ? 'float' : kebab(k), v === null ? '' : String(v)); return true; },
  has(t, k) { return typeof k === 'string'; },
});
const camel = (k) => k.replace(/-([a-z])/g, (_, c) => c.toUpperCase());
const RECT = { x: 0, y: 0, top: 0, left: 0, right: 1280, bottom: 20, width: 1280, height: 20, toJSON() { return this; } };

class Element extends Node {
  constructor() { super(); if (new.target._tag) { this.localName = new.target._tag; this._ce = true; } if (building) { const e = building; building = null; return Object.setPrototypeOf(e, new.target.prototype); } }
  get _nt() { return 1; }
  get tagName() { return this.namespaceURI === HTML_NS ? this.localName.toUpperCase() : this.localName; }
  get _nn() { return this.tagName; }
  get namespaceURI() { return this._ns || HTML_NS; }
  get prefix() { return null; }
  _clone() { const e = make(this.localName, this._ns); if (this._a) e._a = new Map(this._a); return e; }
  getAttribute(n) { return (this._a && this._a.get(this._ns ? String(n) : String(n).toLowerCase())) ?? null; }
  setAttribute(n, v) {
    n = this._ns ? String(n) : String(n).toLowerCase(); v = String(v);
    if (!this._a) this._a = new Map();
    const old = this._a.get(n) ?? null; this._a.set(n, v);
    mutated(this, 'attributes', { attributeName: n, oldValue: old });
    if (this._ce && this.attributeChangedCallback && (this.constructor.observedAttributes || []).includes(n)) tryCall(this, 'attributeChangedCallback', n, old, v, null);
    if (n === 'src' && this.localName === 'script' && old === null && this.isConnected) hooks.connected(this);
  }
  removeAttribute(n) { n = String(n).toLowerCase(); if (!this._a || !this._a.has(n)) return; const old = this._a.get(n); this._a.delete(n); mutated(this, 'attributes', { attributeName: n, oldValue: old }); if (this._ce && this.attributeChangedCallback && (this.constructor.observedAttributes || []).includes(n)) tryCall(this, 'attributeChangedCallback', n, old, null, null); }
  hasAttribute(n) { return !!this._a && this._a.has(this._ns ? String(n) : String(n).toLowerCase()); }
  hasAttributes() { return !!this._a && this._a.size > 0; }
  toggleAttribute(n, f) { const want = f === undefined ? !this.hasAttribute(n) : f; want ? this.hasAttribute(n) || this.setAttribute(n, '') : this.removeAttribute(n); return want; }
  getAttributeNames() { return this._a ? [...this._a.keys()] : []; }
  getAttributeNS(_, n) { return this.getAttribute(n); } setAttributeNS(_, n, v) { this.setAttribute(n, v); }
  hasAttributeNS(_, n) { return this.hasAttribute(n); } removeAttributeNS(_, n) { this.removeAttribute(n); }
  getAttributeNode(n) { return this.hasAttribute(n) ? { name: n, nodeName: n, localName: n, value: this.getAttribute(n), nodeValue: this.getAttribute(n), specified: true, ownerElement: this } : null; }
  setAttributeNode(a) { this.setAttribute(a.name, a.value); } removeAttributeNode(a) { this.removeAttribute(a.name); return a; }
  // 清單要跟著變：React 會一直刪第一個屬性，直到長度變 0
  get attributes() {
    let at = -1, now; const el = this;
    const fresh = () => { if (at !== version) { now = new NamedNodeMap(); for (const n of el.getAttributeNames()) now.push(el.getAttributeNode(n)); at = version; } return now; };
    const extra = { getNamedItem: (n) => el.getAttributeNode(n), setNamedItem: (a) => el.setAttributeNode(a), removeNamedItem: (n) => el.removeAttribute(n), item: (i) => fresh()[i] ?? null };
    return new Proxy(new NamedNodeMap(), { get(_, k) { const l = fresh(); if (k in extra) return extra[k]; const v = l[k]; return typeof v === 'function' ? v.bind(l) : v === undefined && typeof k === 'string' ? el.getAttributeNode(k) ?? undefined : v; }, has: (_, k) => k in fresh(), ownKeys: () => Reflect.ownKeys(fresh()), getOwnPropertyDescriptor(_, k) { const d = Object.getOwnPropertyDescriptor(fresh(), k); if (d && k !== 'length') d.configurable = true; return d; } });
  }
  get id() { return this.getAttribute('id') || ''; } set id(v) { this.setAttribute('id', v); }
  get className() { return this._ns ? { baseVal: this.getAttribute('class') || '' } : this.getAttribute('class') || ''; } set className(v) { this.setAttribute('class', v); }
  get classList() { return new DOMTokenList(this); } set classList(v) { this.setAttribute('class', v); }
  get part() { return new DOMTokenList(this, 'part'); }
  get slot() { return this.getAttribute('slot') || ''; } set slot(v) { this.setAttribute('slot', v); }
  get innerHTML() { return inner(this); }
  set innerHTML(h) {
    const into = this.localName === 'template' ? this.content : this;
    clear(into);
    const f = new DocumentFragment(); for (const n of parseFragment(h, this.localName)) link(f, n, null);
    for (const s of walk(f)) if (s.localName === 'script') s._done = true; // innerHTML 放進來的程式不執行
    into.appendChild(f);
  }
  get outerHTML() { return toHtml(this); }
  set outerHTML(h) { this.replaceWith(...parseFragment(h)); }
  insertAdjacentHTML(w, h) { const n = parseFragment(h); for (const r of n) for (const s of walk(r)) if (s.localName === 'script') s._done = true; this._adj(w, n); }
  insertAdjacentElement(w, e) { this._adj(w, [e]); return e; } insertAdjacentText(w, t) { this._adj(w, [new Text(t)]); }
  _adj(w, n) { w = w.toLowerCase(); w === 'beforebegin' ? this.before(...n) : w === 'afterbegin' ? this.prepend(...n) : w === 'beforeend' ? this.append(...n) : this.after(...n); }
  matches(s) { return compile(s)(this, this); } webkitMatchesSelector(s) { return this.matches(s); } msMatchesSelector(s) { return this.matches(s); }
  closest(s) { const m = compile(s); for (let e = this; e && e.nodeType === 1; e = e.parentNode) if (m(e, this)) return e; return null; }
  attachShadow(o) { const s = new ShadowRoot(); s.host = this; s.mode = o.mode; Object.defineProperty(this, '_shadow', { value: s, configurable: true }); return s; }
  get shadowRoot() { return this._shadow && this._shadow.mode === 'open' ? this._shadow : null; }
  getBoundingClientRect() { return { ...RECT }; } getClientRects() { return [{ ...RECT }]; }
  get clientWidth() { return 1280; } get clientHeight() { return this.localName === 'html' ? 720 : 20; } get clientTop() { return 0; } get clientLeft() { return 0; }
  get scrollWidth() { return 1280; } get scrollHeight() { return this.localName === 'html' ? 720 : 20; }
  scrollIntoView() {} scrollTo() {} scrollBy() {} scroll() {} setPointerCapture() {} releasePointerCapture() {} hasPointerCapture() { return false; }
  animate() { return { play() {}, pause() {}, cancel() {}, finish() {}, addEventListener() {}, finished: Promise.resolve(), onfinish: null }; } getAnimations() { return []; }
  checkVisibility() { return true; }
}
Element.prototype.scrollTop = 0; Element.prototype.scrollLeft = 0;
mix(Element, parentMixin); mix(Element, childMixin);
class SVGElement extends Element { get style() { return styleOf(this); } get dataset() { return datasetOf(this); } get ownerSVGElement() { return this.closest('svg'); } getBBox() { return { ...RECT }; } createSVGRect() { return {}; } getTotalLength() { return 0; } getComputedTextLength() { return 0; } focus() {} blur() {} }
const datasetOf = (el) => new Proxy(Object.create(G.DOMStringMap ? G.DOMStringMap.prototype : null), {
  get: (_, k) => (typeof k === 'string' ? el.getAttribute('data-' + kebab(k)) ?? undefined : undefined), set: (_, k, v) => (el.setAttribute('data-' + kebab(k), v), true),
  has: (_, k) => typeof k === 'string' && el.hasAttribute('data-' + kebab(k)), deleteProperty: (_, k) => (el.removeAttribute('data-' + kebab(k)), true),
  ownKeys: () => el.getAttributeNames().filter((n) => n.startsWith('data-')).map((n) => camel(n.slice(5))),
  getOwnPropertyDescriptor: (_, k) => ({ value: el.getAttribute('data-' + kebab(k)) ?? undefined, enumerable: true, configurable: true, writable: true }),
});
class HTMLElement extends Element {
  get style() { return this._style || (Object.defineProperty(this, '_style', { value: styleOf(this), configurable: true }), this._style); } set style(v) { this.setAttribute('style', v); }
  get dataset() { return datasetOf(this); }
  get innerText() { return this.textContent; } set innerText(v) { this.textContent = v; } get outerText() { return this.textContent; }
  get offsetWidth() { return 1280; } get offsetHeight() { return 20; } get offsetTop() { return 0; } get offsetLeft() { return 0; } get offsetParent() { return this.isConnected ? G.document.body : null; }
  get hidden() { return this.hasAttribute('hidden'); } set hidden(v) { this.toggleAttribute('hidden', !!v); }
  get tabIndex() { return +(this.getAttribute('tabindex') ?? -1); } set tabIndex(v) { this.setAttribute('tabindex', v); }
  get isContentEditable() { return false; }
  focus() {} blur() {} click() { this.dispatchEvent(new Event('click', { bubbles: true, cancelable: true })); } attachInternals() { return { setFormValue() {}, setValidity() {}, states: new Set() }; }
}
for (const n of 'click dblclick mousedown mouseup mousemove mouseover mouseout mouseenter mouseleave wheel scroll scrollend input change submit reset focus blur focusin focusout keydown keyup keypress load error abort touchstart touchend touchmove touchcancel pointerdown pointerup pointermove pointercancel dragstart drag drop dragend dragover contextmenu animationstart animationend animationiteration transitionend transitionstart toggle select beforeinput readystatechange'.split(' ')) { HTMLElement.prototype['on' + n] = null; SVGElement.prototype['on' + n] = null; }

const reflect = (C, names, kind) => { for (const n of names.split(' ')) { const attr = { htmlFor: 'for', httpEquiv: 'http-equiv', noModule: 'nomodule', crossOrigin: 'crossorigin' }[n] || n.toLowerCase(); Object.defineProperty(C.prototype, n, { configurable: true, enumerable: true, get() { if (kind === 'bool') return this.hasAttribute(attr); const v = this.getAttribute(attr); return kind === 'url' ? (v === null ? '' : hooks.resolve(v)) : kind === 'num' ? +(v || 0) : v ?? ''; }, set(v) { if (kind === 'bool') this.toggleAttribute(attr, !!v); else this.setAttribute(attr, v); } }); } };
reflect(HTMLElement, 'title lang dir accessKey nonce');
const TAGS = { a: 'Anchor', div: 'Div', span: 'Span', p: 'Paragraph', img: 'Image', script: 'Script', link: 'Link', style: 'Style', meta: 'Meta', input: 'Input', textarea: 'TextArea', select: 'Select', option: 'Option', optgroup: 'OptGroup', button: 'Button', form: 'Form', label: 'Label', iframe: 'IFrame', template: 'Template', canvas: 'Canvas', video: 'Video', audio: 'Audio', source: 'Source', table: 'Table', tbody: 'TableSection', tr: 'TableRow', td: 'TableCell', ul: 'UList', ol: 'OList', li: 'LI', body: 'Body', head: 'Head', html: 'Html', title: 'Title', base: 'Base', slot: 'Slot', dialog: 'Dialog', br: 'BR', hr: 'HR', h1: 'Heading', pre: 'Pre', fieldset: 'FieldSet', object: 'Object', embed: 'Embed', details: 'Details', progress: 'Progress', picture: 'Picture', unknown: 'Unknown', media: 'Media', area: 'Area', map: 'Map', dl: 'DList', data: 'Data', time: 'Time', output: 'Output', legend: 'Legend', col: 'TableCol', caption: 'TableCaption', track: 'Track', menu: 'Menu', frame: 'Frame', frameset: 'FrameSet', quote: 'Quote', datalist: 'DataList', meter: 'Meter', param: 'Param', ins: 'Mod' };
const H = {}, byTag = {};
for (const [tag, name] of Object.entries(TAGS)) { const n = `HTML${name}Element`; H[n] = { [n]: class extends HTMLElement {} }[n]; byTag[tag] = H[n]; }
Object.assign(byTag, { h2: byTag.h1, h3: byTag.h1, h4: byTag.h1, h5: byTag.h1, h6: byTag.h1, thead: byTag.tbody, tfoot: byTag.tbody, th: byTag.td });
const C = (n) => H[`HTML${n}Element`];
for (const n of ['Anchor', 'Area', 'Link', 'Base']) reflect(C(n), 'href', 'url');
for (const n of ['Script', 'Image', 'IFrame', 'Source', 'Video', 'Audio', 'Embed', 'Input', 'Media', 'Track']) reflect(C(n), 'src', 'url');
reflect(C('Anchor'), 'target rel download type hreflang'); reflect(C('Link'), 'rel as type media crossOrigin integrity'); reflect(C('Script'), 'type charset crossOrigin integrity event'); reflect(C('Script'), 'async defer noModule', 'bool');
reflect(C('Style'), 'type media'); reflect(C('Meta'), 'name content httpEquiv'); reflect(C('Image'), 'alt srcset sizes loading decoding crossOrigin'); reflect(C('Image'), 'width height', 'num'); reflect(C('Canvas'), 'width height', 'num'); reflect(C('IFrame'), 'name width height allow'); reflect(C('Label'), 'htmlFor');
reflect(C('Input'), 'name type placeholder min max step pattern autocomplete accept'); reflect(C('Input'), 'disabled required readOnly multiple autofocus', 'bool'); reflect(C('TextArea'), 'name placeholder rows cols'); reflect(C('TextArea'), 'disabled', 'bool'); reflect(C('Select'), 'name'); reflect(C('Select'), 'disabled multiple', 'bool'); reflect(C('Button'), 'name type value'); reflect(C('Button'), 'disabled', 'bool'); reflect(C('Form'), 'name method target enctype'); reflect(C('Form'), 'action', 'url'); reflect(C('Option'), 'disabled', 'bool'); reflect(C('TableCell'), 'colSpan rowSpan', 'num'); reflect(C('Dialog'), 'open', 'bool'); reflect(C('Details'), 'open', 'bool');
const add = (n, m) => mix(C(n), m);
const textProp = { get text() { return this.textContent; }, set text(v) { this.textContent = v; } };
add('Anchor', { get relList() { return new DOMTokenList(this, 'rel'); } });
add('Script', textProp); add('Title', textProp); add('Anchor', textProp);
for (const k of ['protocol', 'host', 'hostname', 'port', 'pathname', 'search', 'hash', 'origin']) Object.defineProperty(C('Anchor').prototype, k, { configurable: true, get() { try { return new URL(this.href)[k]; } catch { return ''; } }, set(v) { const u = new URL(this.href); u[k] = v; this.href = u.href; } });
C('Anchor').prototype.toString = function () { return this.href; };
C('Script').supports = (t) => t === 'classic' || t === 'module';
const valued = { get value() { return this._v ?? this.getAttribute('value') ?? (this.type === 'checkbox' ? 'on' : ''); }, set value(v) { Object.defineProperty(this, '_v', { value: String(v ?? ''), configurable: true }); }, get defaultValue() { return this.getAttribute('value') || ''; }, set defaultValue(v) { this.setAttribute('value', v); }, get checked() { return this._c ?? this.hasAttribute('checked'); }, set checked(v) { Object.defineProperty(this, '_c', { value: !!v, configurable: true }); }, get defaultChecked() { return this.hasAttribute('checked'); }, set defaultChecked(v) { this.toggleAttribute('checked', !!v); }, get form() { return this.closest('form'); }, get files() { return []; }, select() {}, setSelectionRange() {}, checkValidity() { return true; }, setCustomValidity() {}, get labels() { return []; }, get validity() { return { valid: true }; } };
add('Input', valued);
add('TextArea', { get value() { return this._v ?? this.textContent; }, set value(v) { Object.defineProperty(this, '_v', { value: String(v ?? ''), configurable: true }); }, get defaultValue() { return this.textContent; }, set defaultValue(v) { this.textContent = v; }, get form() { return this.closest('form'); } });
add('Option', { get value() { return this.getAttribute('value') ?? this.textContent.trim(); }, set value(v) { this.setAttribute('value', v); }, get text() { return this.textContent.trim(); }, set text(v) { this.textContent = v; }, get selected() { return this._sel ?? this.hasAttribute('selected'); }, set selected(v) { const s = this.closest('select'); if (v && s && !s.multiple) for (const o of s.options) Object.defineProperty(o, '_sel', { value: false, configurable: true }); Object.defineProperty(this, '_sel', { value: !!v, configurable: true }); }, get index() { const s = this.closest('select'); return s ? [...s.options].indexOf(this) : 0; }, get label() { return this.getAttribute('label') ?? this.text; } });
add('Select', { get type() { return this.multiple ? 'select-multiple' : 'select-one'; }, get options() { const l = this.querySelectorAll('option'); l.add = (o) => this.appendChild(o); return l; }, get length() { return this.options.length; }, set length(n) { for (const o of [...this.options].slice(n)) o.remove(); }, get selectedIndex() { const o = [...this.options]; const i = o.findIndex((x) => x.selected); return i < 0 && o.length ? 0 : i; }, set selectedIndex(i) { [...this.options].forEach((o, j) => (o.selected = i === j)); }, get selectedOptions() { return [...this.options].filter((o) => o.selected); }, get value() { const o = this.options[this.selectedIndex]; return o ? o.value : ''; }, set value(v) { for (const o of this.options) if (o.value === String(v)) o.selected = true; }, add(o, b) { this.insertBefore(o, b instanceof Node ? b : null); }, get form() { return this.closest('form'); } });
add('Form', { get elements() { return this.querySelectorAll('input,select,textarea,button'); }, get length() { return this.elements.length; }, submit() {}, requestSubmit() {}, reset() {}, checkValidity() { return true; } });
add('Template', { get content() { return this._content || (Object.defineProperty(this, '_content', { value: new DocumentFragment(), configurable: true }), this._content); } });
add('Style', { get sheet() { return this._sheet || (Object.defineProperty(this, '_sheet', { value: { cssRules: [], insertRule(r, i = 0) { this.cssRules.splice(i, 0, { cssText: r, style: {} }); return i; }, deleteRule(i) { this.cssRules.splice(i, 1); }, ownerNode: this }, configurable: true }), this._sheet); } });
add('Link', { get relList() { return new DOMTokenList(this, 'rel'); }, get sheet() { return { cssRules: [] }; } });
const pen = (el) => new Proxy({ canvas: el }, { get: (t, k) => (k in t ? t[k] : k === 'measureText' ? (s) => ({ width: String(s).length * 8, actualBoundingBoxAscent: 8, actualBoundingBoxDescent: 2 }) : /^create(Linear|Radial|Conic)/.test(String(k)) ? () => ({ addColorStop() {} }) : /ImageData/.test(String(k)) ? () => ({ data: new Uint8ClampedArray(4), width: 1, height: 1 }) : typeof k === 'symbol' ? undefined : () => null), set: (t, k, v) => ((t[k] = v), true) });
add('Canvas', { getContext(k) { return k === '2d' ? pen(this) : null; }, toDataURL() { return 'data:,'; }, toBlob(f) { f(null); } });
add('Image', { get complete() { return true; }, get naturalWidth() { return 1; }, get naturalHeight() { return 1; }, get currentSrc() { return this.src; }, decode() { return Promise.resolve(); } });
add('IFrame', { get contentWindow() { return this.isConnected ? this._win || (Object.defineProperty(this, '_win', { value: { postMessage() {}, addEventListener() {}, removeEventListener() {}, document: hooks.blank(), location: { href: 'about:blank', replace() {} } } }), this._win) : null; }, get contentDocument() { return this.contentWindow && this.contentWindow.document; } });
for (const n of ['Video', 'Audio', 'Media']) add(n, { play() { return Promise.resolve(); }, pause() {}, load() {}, canPlayType() { return ''; }, get paused() { return true; }, get textTracks() { return []; }, get readyState() { return 0; } });
add('Slot', { assignedNodes() { return []; }, assignedElements() { return []; } }); add('Dialog', { show() { this.open = true; }, showModal() { this.open = true; }, close() { this.open = false; } });
add('Table', { get rows() { return this.querySelectorAll('tr'); }, get tBodies() { return this.querySelectorAll('tbody'); }, insertRow(i = -1) { const r = make('tr'), b = this.querySelector('tbody') || this.appendChild(make('tbody')); b.insertBefore(r, i < 0 ? null : b.children[i] || null); return r; } });
add('TableSection', { get rows() { return this.querySelectorAll('tr'); } }); add('TableRow', { get cells() { return this.querySelectorAll('td,th'); }, insertCell(i = -1) { const c = make('td'); this.insertBefore(c, i < 0 ? null : this.cells[i] || null); return c; } });

// ── 自訂元素 ──
const registry = new Map(), waiting = new Map();
let building = null;
function upgrade(e) {
  if (e._ce) return; const D = registry.get(e.localName) || (e._a && registry.get(e._a.get('is'))); if (!D) return;
  building = e; try { new D(); } catch (x) { report(x); } building = null; e._ce = true;
  if (e.attributeChangedCallback) for (const n of D.observedAttributes || []) if (e.hasAttribute(n)) tryCall(e, 'attributeChangedCallback', n, null, e.getAttribute(n), null);
}
const customElements = {
  define(n, D) { if (registry.has(n)) throw new DOMException('已經註冊過', 'NotSupportedError'); D._tag = n; registry.set(n, D); if (G.document) for (const e of [...walk(G.document)]) if (e.nodeType === 1 && e.localName === n) { upgrade(e); if (e.connectedCallback) tryCall(e, 'connectedCallback'); } if (waiting.has(n)) waiting.get(n).go(D); },
  get: (n) => registry.get(n), getName: (D) => D._tag ?? null, upgrade(r) { for (const e of [...walk(r)]) if (e.nodeType === 1) upgrade(e); },
  whenDefined(n) { if (registry.has(n)) return Promise.resolve(registry.get(n)); if (!waiting.has(n)) { let go; const p = new Promise((r) => (go = r)); waiting.set(n, { p, go }); } return waiting.get(n).p; },
};
function make(tag, ns) {
  if (ns && ns !== HTML_NS) { const e = new SVGElement(); e.localName = tag; e._ns = ns; return e; }
  if (registry.has(tag)) try { return new (registry.get(tag))(); } catch (x) { report(x); }
  const e = new (byTag[tag] || (tag.includes('-') ? HTMLElement : tag in EXTRA ? HTMLElement : H.HTMLUnknownElement))(); e.localName = tag; return e;
}
const EXTRA = Object.fromEntries('section article header footer main nav aside b i u s em strong small code sub sup cite dt dd figure figcaption address abbr kbd samp var mark noscript summary center font wbr bdi bdo'.split(' ').map((k) => [k, 1]));

// ── 文件 ──
class Document extends Node {
  constructor() { super(); this.readyState = 'loading'; this.currentScript = null; this.URL = 'about:blank'; this.referrer = ''; this.characterSet = this.charset = this.inputEncoding = 'UTF-8'; this.compatMode = 'CSS1Compat'; this.contentType = 'text/html'; this.hidden = false; this.visibilityState = 'visible'; this.adoptedStyleSheets = []; this.designMode = 'off'; this.fonts = { ready: Promise.resolve(), load: () => Promise.resolve([]), check: () => true, add() {}, addEventListener() {}, removeEventListener() {}, forEach() {} }; }
  get _nt() { return 9; } get _nn() { return '#document'; } get ownerDocument() { return null; }
  get defaultView() { return this === G.document ? G : null; } get location() { return G.location; } set location(v) { G.location.href = v; } get documentURI() { return this.URL; }
  get documentElement() { return this.firstElementChild; } get scrollingElement() { return this.documentElement; }
  get head() { return this._part('head'); } get body() { return this._part('body'); } set body(b) { this.documentElement.replaceChild(b, this.body); }
  _part(n) { const h = this.documentElement; if (h) for (const c of kids(h)) if (c.localName === n) return c; return null; }
  get title() { const t = this.querySelector('title'); return t ? t.textContent.trim() : ''; } set title(v) { let t = this.querySelector('title'); if (!t) t = this.head.appendChild(make('title')); t.textContent = v; }
  get doctype() { return this.firstChild && this.firstChild.nodeType === 10 ? this.firstChild : null; } get activeElement() { return this.body; } get styleSheets() { return []; } get dir() { return ''; }
  get scripts() { return this.getElementsByTagName('script'); } get images() { return this.getElementsByTagName('img'); } get links() { return this.querySelectorAll('a[href]'); } get forms() { return this.getElementsByTagName('form'); } get anchors() { return this.querySelectorAll('a[name]'); } get all() { return this.getElementsByTagName('*'); }
  createElement(t) { return make(String(t).toLowerCase()); } createElementNS(ns, t) { return make(String(t).replace(/^.*:/, ''), ns); } createTextNode(t) { return new Text(t); } createComment(t) { return new Comment(t); } createDocumentFragment() { return new DocumentFragment(); }
  createAttribute(n) { return { name: n, value: '' }; } createEvent() { return new CustomEvent(''); }
  createRange() { return new Range(); } createTreeWalker(r, w, f) { return new TreeWalker(r, w, f); } createNodeIterator(r, w, f) { return new TreeWalker(r, w, f, true); }
  importNode(n, d) { return n.cloneNode(d); } adoptNode(n) { n.remove && n.remove(); return n; }
  getElementById(i) { return byId(this, i); } getElementsByName(n) { return this.querySelectorAll(`[name="${n}"]`); }
  write(...h) { const at = this.currentScript, nodes = parseFragment(h.join('')); if (at && at.parentNode && at.isConnected) at.after(...nodes); else if (this.body) this.body.append(...nodes); } writeln(...h) { this.write(...h, '\n'); } open() { return this; } close() {}
  hasFocus() { return true; } execCommand() { return false; } queryCommandSupported() { return false; } getSelection() { return G.getSelection(); } elementFromPoint() { return this.body; } elementsFromPoint() { return []; }
  get implementation() { return { createHTMLDocument: (t = '') => parseDocument(`<!doctype html><html><head><title>${t}</title></head><body></body></html>`), createDocument: () => new Document(), createDocumentType: (n) => new DocumentType(n), hasFeature: () => true }; }
  _clone() { return new Document(); }
}
mix(Document, parentMixin);
class HTMLDocument extends Document {}
class Range { setStart(n, o) { this.startContainer = n; this.startOffset = o; } setEnd(n, o) { this.endContainer = n; this.endOffset = o; } selectNode(n) { this._n = n; } selectNodeContents(n) { this._n = n; } setStartBefore(n) { this._n = n; } setStartAfter() {} setEndAfter() {} setEndBefore() {} collapse() {} insertNode(n) { if (this._n && this._n.parentNode) this._n.parentNode.insertBefore(n, this._n); } deleteContents() {} cloneRange() { return new Range(); } createContextualFragment(h) { const f = new DocumentFragment(); f.append(...parseFragment(h)); return f; } getBoundingClientRect() { return { ...RECT }; } getClientRects() { return []; } get collapsed() { return true; } get commonAncestorContainer() { return this._n || G.document; } }
class TreeWalker {
  constructor(root, what = -1, filter = null, iter = false) { this.root = root; this.whatToShow = what >>> 0; this.filter = filter; this.currentNode = root; this._i = iter; this._first = iter; }
  _ok(n) { if (!((1 << (n.nodeType - 1)) & this.whatToShow)) return 3; if (!this.filter) return 1; return typeof this.filter === 'function' ? this.filter(n) : this.filter.acceptNode(n); }
  nextNode() {
    if (this._first) { this._first = false; if (this._ok(this.root) === 1) return this.root; }
    let n = this.currentNode, skip = false;
    for (;;) { if (n.firstChild && !skip) n = n.firstChild; else { while (n !== this.root && !n.nextSibling) n = n.parentNode; if (n === this.root || !n) return null; n = n.nextSibling; } const r = this._ok(n); if (r === 1) return (this.currentNode = n); skip = r === 2; }
  }
  parentNode() { let n = this.currentNode; while (n && n !== this.root) { n = n.parentNode; if (n && this._ok(n) === 1) return (this.currentNode = n); } return null; }
  _to(first, next) { for (let n = first; n; n = n[next]) if (this._ok(n) === 1) return (this.currentNode = n); return null; }
  firstChild() { return this._to(this.currentNode.firstChild, 'nextSibling'); } lastChild() { return this._to(this.currentNode.lastChild, 'previousSibling'); }
  nextSibling() { return this.currentNode === this.root ? null : this._to(this.currentNode.nextSibling, 'nextSibling'); } previousSibling() { return this._to(this.currentNode.previousSibling, 'previousSibling'); }
}

// ── HTML 讀寫 ──
const ENT = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0', copy: '©', reg: '®', trade: '™', hellip: '…', mdash: '—', ndash: '–', lsquo: '‘', rsquo: '’', ldquo: '“', rdquo: '”', bull: '•', middot: '·', raquo: '»', laquo: '«', times: '×', rarr: '→', larr: '←', deg: '°', yen: '¥', ensp: ' ', emsp: ' ', thinsp: ' ', zwj: '\u200d', zwnj: '\u200c' };
const decode = (s) => (s.includes('&') ? s.replace(/&(?:#x([\da-f]+)|#(\d+)|([a-z]\w*));?/gi, (m, h, d, n) => (n ? ENT[n] ?? m : String.fromCodePoint(Math.min(parseInt(h || d, h ? 16 : 10) || 0xfffd, 0x10ffff)))) : s);
const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'), escA = (s) => s.replace(/&/g, '&amp;').replace(/"/g, '&quot;');
function toHtml(n) { const out = []; write(n, out); return out.join(''); }
function inner(n) { const out = []; for (const c of kids(n.localName === 'template' ? n.content : n)) write(c, out); return out.join(''); }
function write(n, out) { // 全部寫進同一個陣列，最後才接一次；每層各接一次會多用好幾倍記憶體
  switch (n.nodeType) {
    case 3: out.push(n.parentNode && /^(script|style|noscript|xmp|iframe)$/.test(n.parentNode.localName) ? n.data : esc(n.data)); return;
    case 8: out.push(`<!--${n.data}-->`); return; case 10: out.push(`<!DOCTYPE ${n.name}>`); return;
    case 1: { let s = '<' + n.localName; if (n._a) for (const [k, v] of n._a) s += ` ${k}="${escA(v)}"`; out.push(s + '>'); if (!n._ns && VOID.has(n.localName)) return; }
  }
  for (const c of kids(n.localName === 'template' ? n.content : n)) write(c, out);
  if (n.nodeType === 1) out.push(`</${n.localName}>`);
}
const CLOSES = { li: ['li'], dt: ['dt', 'dd'], dd: ['dt', 'dd'], option: ['option'], optgroup: ['option', 'optgroup'], tr: ['tr', 'td', 'th'], td: ['td', 'th'], th: ['td', 'th'], tbody: ['tbody', 'thead', 'tfoot', 'tr', 'td', 'th'], tfoot: ['tbody', 'thead', 'tr', 'td', 'th'], thead: [] };
const STOP = { li: 'ul ol menu', dt: 'dl', dd: 'dl', option: 'select datalist', optgroup: 'select', tr: 'table', td: 'table', th: 'table', tbody: 'table', thead: 'table', tfoot: 'table' };
const BLOCK = new Set('address article aside blockquote div dl fieldset footer form h1 h2 h3 h4 h5 h6 header hr main nav ol p pre section table ul'.split(' '));
const ATTR = /([^\s=>"'\/]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
function build(html, top) {
  let cur = top, i = 0; const n = html.length, OPEN = /<(?:!--|[a-zA-Z\/!?])/g;
  const text = (s) => { if (s) link(cur, new Text(decode(s)), null); };
  while (i < n) {
    OPEN.lastIndex = i; const m = OPEN.exec(html); if (!m) { text(html.slice(i)); break; }
    const lt = m.index; if (lt > i) text(html.slice(i, lt));
    if (html.startsWith('<!--', lt)) { let e = html.indexOf('-->', lt + 4); if (e < 0) e = n; link(cur, new Comment(html.slice(lt + 4, e)), null); i = e + 3; continue; }
    if (html[lt + 1] === '!' || html[lt + 1] === '?') { let e = html.indexOf('>', lt); if (e < 0) e = n; if (/^<!doctype/i.test(html.slice(lt, lt + 9)) && top.nodeType === 9) link(top, new DocumentType('html'), null); i = e + 1; continue; }
    let e = lt + 1, q = ''; for (; e < n; e++) { const c = html[e]; if (q) { if (c === q) q = ''; } else if ((c === '"' || c === "'") && /[=\s]/.test(html[e - 1])) q = c; else if (c === '>') break; }
    const body = html.slice(lt + 1, e); i = e + 1;
    if (body[0] === '/') { const t = body.slice(1).trim().toLowerCase(); for (let p = cur; p !== top; p = p.parentNode || p._tpl) if (p.localName && p.localName.toLowerCase() === t) { cur = p.parentNode; break; } else if (p._tpl && t === 'template') { cur = p._tpl.parentNode; break; } else if (p._tpl) break; continue; }
    const nm = /^[^\s\/>]+/.exec(body)[0], low = nm.toLowerCase(), svg = low === 'svg' || (cur._ns && cur.localName !== 'foreignObject');
    if (!svg) {
      if (CLOSES[low]) { const stop = STOP[low].split(' '); for (let p = cur, hit = null; ; p = p.parentNode) { if (p === top || !p || stop.includes(p.localName)) { if (hit) cur = hit.parentNode; break; } if (CLOSES[low].includes(p.localName)) hit = p; } }
      else if (BLOCK.has(low)) { for (let p = cur; p && p !== top && !/^(button|td|th|li|div|section|table)$/.test(p.localName); p = p.parentNode) if (p.localName === 'p') { cur = p.parentNode; break; } }
      if (low === 'tr' && cur.localName === 'table') { const b = make('tbody'); link(cur, b, null); cur = b; }
    }
    const el = svg ? make(nm, SVG_NS) : make(low);
    if (body.length > nm.length) { ATTR.lastIndex = nm.length; let a; while ((a = ATTR.exec(body))) { if (!el._a) el._a = new Map(); const k = svg ? a[1] : a[1].toLowerCase(); if (!el._a.has(k)) el._a.set(k, decode(a[2] ?? a[3] ?? a[4] ?? '')); } }
    link(cur, el, null);
    if ((VOID.has(low) && !svg) || (svg && body.endsWith('/'))) continue;
    if (!svg && RAW.has(low)) { const re = new RegExp(`</${low}`, 'gi'); re.lastIndex = i; const c = re.exec(html), end = c ? c.index : n; if (end > i) link(el, new Text(low === 'textarea' || low === 'title' ? decode(html.slice(i, end)) : html.slice(i, end)), null); const g = html.indexOf('>', end); i = g < 0 ? n : g + 1; continue; }
    if (low === 'template') { cur = el.content; Object.defineProperty(cur, '_tpl', { value: el, configurable: true }); continue; }
    cur = el;
  }
  version++;
}
function parseFragment(h) { const f = new DocumentFragment(); build(String(h ?? ''), f); const out = [...kids(f)]; for (const c of out) c.parentNode = c.nextSibling = c.previousSibling = null; return out; }
const HEAD = new Set('title meta link script style base noscript template'.split(' '));
function parseDocument(html, doc = new HTMLDocument()) {
  build(html, doc);
  // 補上省略的 html / head / body
  let root = null; for (const c of kids(doc)) if (c.localName === 'html') root = c;
  if (!root) { root = make('html'); for (const c of [...kids(doc)]) if (c.nodeType !== 10) { unlink(c); link(root, c, null); } link(doc, root, null); }
  else for (const c of [...kids(doc)]) if (c !== root && c.nodeType !== 10) { unlink(c); if (c.nodeType === 1) link(root, c, null); }
  let head = null, body = null; for (const c of kids(root)) { if (c.localName === 'head' && !head) head = c; if (c.localName === 'body' && !body) body = c; }
  if (!head) { head = make('head'); link(root, head, root.firstChild); } if (!body) { body = make('body'); link(root, body, null); }
  let before = true; for (const c of [...kids(root)]) { if (c === head) continue; if (c === body) { before = false; continue; } unlink(c); if (before && (HEAD.has(c.localName) || c.nodeType !== 1)) link(head, c, null); else link(body, c, before ? body.firstChild : null); }
  return doc;
}
function unlink(c) { const p = c.parentNode; if (c.previousSibling) c.previousSibling.nextSibling = c.nextSibling; else p.firstChild = c.nextSibling; if (c.nextSibling) c.nextSibling.previousSibling = c.previousSibling; else p.lastChild = c.previousSibling; c.parentNode = c.nextSibling = c.previousSibling = null; }
hooks.blank = () => parseDocument('');

// ── 選擇器 ──
const cache = new Map();
function compile(sel) {
  sel = String(sel); let f = cache.get(sel); if (f) return f;
  let i = 0; const err = () => { throw new DOMException(`看不懂的選擇器：${sel}`, 'SyntaxError'); };
  const ws = () => { while (/\s/.test(sel[i] || '')) i++; }, ident = () => { const m = /^(?:\\.|[\w\-\u0080-\uffff])+/.exec(sel.slice(i)); if (!m) err(); i += m[0].length; return m[0].replace(/\\(?:([\da-f]{1,6})\s?|(.))/gi, (_, h, c) => (h ? String.fromCodePoint(parseInt(h, 16)) : c)); };
  const group = () => { let d = 1, s = i; while (i < sel.length && d) { if (sel[i] === '(') d++; if (sel[i] === ')') d--; i++; } return sel.slice(s, i - 1); };
  const compound = () => {
    const t = [];
    for (;;) {
      const c = sel[i];
      if (c === '*') i++; else if (c === '#') { i++; const v = ident(); t.push((e) => e.getAttribute('id') === v); }
      else if (c === '.') { i++; const v = ident(); t.push((e) => { const k = e._a && e._a.get('class'); return !!k && (k === v || k.split(/\s+/).includes(v)); }); }
      else if (c === '[') { i++; ws(); const k = ident(); ws(); const m = /^([~|^$*]?=)\s*(?:"((?:\\.|[^"])*)"|'((?:\\.|[^'])*)'|([^\]\s]+))\s*([is])?\s*\]/i.exec(sel.slice(i)); if (!m) { if (sel[i] !== ']') err(); i++; t.push((e) => e.hasAttribute(k)); continue; } i += m[0].length; const v = (m[2] ?? m[3] ?? m[4]).replace(/\\(.)/g, '$1'), op = m[1]; t.push((e) => { const a = e.getAttribute(k); if (a === null) return false; return op === '=' ? a === v : op === '^=' ? !!v && a.startsWith(v) : op === '$=' ? !!v && a.endsWith(v) : op === '*=' ? !!v && a.includes(v) : op === '~=' ? a.split(/\s+/).includes(v) : a === v || a.startsWith(v + '-'); }); }
      else if (c === ':') { i++; if (sel[i] === ':') { i++; ident(); t.push(() => false); continue; } const p = ident().toLowerCase(); let arg = null; if (sel[i] === '(') { i++; arg = group(); } t.push(pseudo(p, arg, err)); }
      else if (c && /[\w\\\-\u0080-\uffff]/.test(c)) { const v = ident().toLowerCase(); t.push((e) => e.localName === v || e.localName.toLowerCase() === v); }
      else break;
    }
    return (e, s) => t.every((x) => x(e, s));
  };
  const chain = () => {
    const parts = []; let comb = ' ';
    for (;;) { ws(); if (/[>+~]/.test(sel[i] || '')) { comb = sel[i++]; ws(); } if (i >= sel.length || sel[i] === ',') break; const at = i; parts.push([comb, compound()]); if (i === at) err(); comb = ' '; }
    if (!parts.length) err();
    const run = (e, k, s) => { if (!parts[k][1](e, s)) return false; if (!k) return true; const c = parts[k][0]; if (c === '>') return !!e.parentElement && run(e.parentElement, k - 1, s); if (c === '+') return !!e.previousElementSibling && run(e.previousElementSibling, k - 1, s); if (c === '~') { for (let p = e.previousElementSibling; p; p = p.previousElementSibling) if (run(p, k - 1, s)) return true; return false; } for (let p = e.parentElement; p; p = p.parentElement) if (run(p, k - 1, s)) return true; return false; };
    return (e, s) => run(e, parts.length - 1, s);
  };
  const alts = []; do { alts.push(chain()); } while (sel[i++] === ',');
  f = alts.length === 1 ? alts[0] : (e, s) => alts.some((a) => a(e, s)); cache.set(sel, f); return f;
}
const nth = (a) => { a = a.trim(); if (a === 'odd') a = '2n+1'; if (a === 'even') a = '2n'; const m = /^([+-]?\d*)n\s*([+-]\s*\d+)?$/.exec(a); if (!m) return (k) => k === +a; const s = m[1] === '' || m[1] === '+' ? 1 : m[1] === '-' ? -1 : +m[1], o = +(m[2] || '0').replace(/\s/g, ''); return (k) => (s ? (k - o) / s >= 0 && (k - o) % s === 0 : k === o); };
const place = (e, d, same) => { let k = 1; for (let p = e[d]; p; p = p[d]) if (!same || p.localName === e.localName) k++; return k; };
function pseudo(p, arg, err) {
  const P = 'previousElementSibling', N = 'nextElementSibling';
  switch (p) {
    case 'not': { const m = compile(arg); return (e, s) => !m(e, s); } case 'is': case 'where': case 'matches': { const m = compile(arg); return m; }
    case 'has': { const rel = /^\s*[>+~]/.test(arg) ? ':scope ' + arg : arg, m = compile(rel); return (e) => { for (const c of walk(e)) if (c !== e && c.nodeType === 1 && m(c, e)) return true; return false; }; }
    case 'first-child': return (e) => !e[P]; case 'last-child': return (e) => !e[N]; case 'only-child': return (e) => !e[P] && !e[N];
    case 'nth-child': { const t = nth(arg); return (e) => t(place(e, P)); } case 'nth-last-child': { const t = nth(arg); return (e) => t(place(e, N)); } case 'nth-of-type': { const t = nth(arg); return (e) => t(place(e, P, 1)); }
    case 'first-of-type': return (e) => place(e, P, 1) === 1; case 'last-of-type': return (e) => place(e, N, 1) === 1;
    case 'empty': return (e) => !e.firstChild; case 'root': return (e) => e.parentNode && e.parentNode.nodeType === 9; case 'scope': return (e, s) => (s && s.nodeType === 9 ? e === s.documentElement : e === s);
    case 'checked': return (e) => !!(e.checked || e.selected); case 'disabled': return (e) => e.hasAttribute('disabled'); case 'enabled': return (e) => !e.hasAttribute('disabled'); case 'link': case 'any-link': return (e) => e.localName === 'a' && e.hasAttribute('href');
    case 'defined': return () => true; case 'hover': case 'focus': case 'active': case 'visited': case 'focus-within': case 'focus-visible': case 'target': case 'modal': case 'autofill': case '-webkit-autofill': case 'fullscreen': case 'popover-open': return () => false;
  }
  err();
}
class DOMException extends Error { constructor(m = '', n = 'Error') { super(m); this._n = n; } get name() { return this._n; } get code() { return { NotFoundError: 8, HierarchyRequestError: 3, SyntaxError: 12, AbortError: 20 }[this._n] || 0; } }

// 只給 instanceof 用的空類別
for (const n of 'Attr RadioNodeList StyleSheet StyleSheetList MediaQueryList Navigator Location Screen XPathResult HTMLOptionsCollection HTMLFormControlsCollection DOMImplementation AbstractRange StaticRange CSSRuleList CSSStyleRule DataTransfer Touch TouchList BeforeUnloadEvent CompositionEvent SVGUseElement SVGPathElement ElementInternals DOMStringMap'.split(' ')) G[n] = { [n]: class {} }[n];
G.__dom = { hooks, walk, styleOf, parse: (html) => parseDocument(html), html: () => toHtml(G.document) };
Object.assign(G, H, { Event, CustomEvent, EventTarget, Node, NodeList, HTMLCollection, NamedNodeMap, CharacterData, Text, Comment, CDATASection, ProcessingInstruction, DocumentType, DocumentFragment, ShadowRoot, Element, HTMLElement, SVGElement, SVGSVGElement: SVGElement, SVGGraphicsElement: SVGElement, Document, HTMLDocument, Range, TreeWalker, MutationObserver, DOMTokenList, CSSStyleDeclaration, DOMException, customElements, CustomElementRegistry: Object,
  UIEvent: eventClass('view'), MouseEvent: eventClass('clientX', 'clientY', 'button'), KeyboardEvent: eventClass('key', 'code'), FocusEvent: eventClass('relatedTarget'), InputEvent: eventClass('data', 'inputType'), TouchEvent: eventClass('touches'), PointerEvent: eventClass('pointerId'), WheelEvent: eventClass('deltaY'), ErrorEvent: eventClass('message', 'error', 'filename'), MessageEvent: eventClass('data', 'origin', 'source', 'ports'), ProgressEvent: eventClass('loaded', 'total'), PopStateEvent: eventClass('state'), HashChangeEvent: eventClass('newURL', 'oldURL'), StorageEvent: eventClass('key'), PromiseRejectionEvent: eventClass('reason', 'promise'), TransitionEvent: eventClass('propertyName'), AnimationEvent: eventClass('animationName'), SubmitEvent: eventClass('submitter'), PageTransitionEvent: eventClass('persisted'), CloseEvent: eventClass('code'), ClipboardEvent: eventClass('clipboardData'), DragEvent: eventClass('dataTransfer'),
  NodeFilter: { FILTER_ACCEPT: 1, FILTER_REJECT: 2, FILTER_SKIP: 3, SHOW_ALL: 4294967295, SHOW_ELEMENT: 1, SHOW_TEXT: 4, SHOW_COMMENT: 128 },
  DOMParser: class { parseFromString(h, t) { return parseDocument(h); } }, XMLSerializer: class { serializeToString(n) { return toHtml(n); } } });
// 框架靠這個分辨「這是網頁元素，不是資料」；少了它，Vue 會去追蹤整棵 DOM
for (const k of Object.getOwnPropertyNames(G)) { const C = G[k]; if (typeof C === 'function' && C.prototype && (C.prototype instanceof EventTarget || C.prototype instanceof Event || [NodeList, HTMLCollection, DOMTokenList, CSSStyleDeclaration].includes(C)) && !Object.hasOwn(C.prototype, Symbol.toStringTag)) Object.defineProperty(C.prototype, Symbol.toStringTag, { value: k, configurable: true }); }
G.Image = function (w, h) { const e = make('img'); if (w) e.width = w; if (h) e.height = h; return e; }; G.Image.prototype = H.HTMLImageElement.prototype;
G.Option = function (t = '', v, d, s) { const o = make('option'); o.textContent = t; if (v !== undefined) o.value = v; if (s) o.selected = true; return o; };
G.Audio = function () { return make('audio'); };
})();
