// 瀏覽器環境：網址、計時器、網路、儲存。網路請求只排進佇列，由外面的 Python 決定要不要送（#707 研究用原型）。
(() => {
'use strict';
const G = globalThis, D = G.__dom;
const errors = [], logs = [];
const note = (e) => { if (errors.length < 200) { let s; try { s = e && e.stack && e.message !== undefined ? `${e.name}: ${e.message} @ ${String(e.stack).split('\n').slice(0, 7).map((x) => x.trim()).join(' < ')}` : String(e); } catch { s = '?'; } errors.push(s.slice(0, 700)); } };

// ── 網址 ──
const SPECIAL = { 'http:': '80', 'https:': '443', 'ws:': '80', 'wss:': '443', 'ftp:': '21' };
const encPath = (s) => s.replace(/[^\x21-\x7e]|["<>`{}]/gu, (c) => (c === '\ud800' ? '' : encodeURIComponent(c.isWellFormed && !c.isWellFormed() ? '\ufffd' : c)));
class URLSearchParams {
  constructor(i = '', u = null) { this._l = []; Object.defineProperty(this, '_u', { value: u, writable: true }); if (typeof i === 'string') this._p(i); else if (i && typeof i[Symbol.iterator] === 'function') for (const [k, v] of i) this._l.push([String(k), String(v)]); else if (i) for (const k of Object.keys(i)) this._l.push([k, String(i[k])]); }
  _p(s) { const d = (x) => { try { return decodeURIComponent(x.replace(/\+/g, ' ')); } catch { return x; } }; this._l = s.replace(/^\?/, '').split('&').filter(Boolean).map((p) => { const i = p.indexOf('='); return i < 0 ? [d(p), ''] : [d(p.slice(0, i)), d(p.slice(i + 1))]; }); }
  _s() { if (this._u) { const s = this.toString(); this._u._q = s ? '?' + s : ''; } }
  get(k) { const f = this._l.find((p) => p[0] === k); return f ? f[1] : null; } getAll(k) { return this._l.filter((p) => p[0] === k).map((p) => p[1]); } has(k) { return this._l.some((p) => p[0] === k); }
  set(k, v) { const f = this._l.find((p) => p[0] === k); if (f) { f[1] = String(v); this._l = this._l.filter((p) => p === f || p[0] !== k); } else this._l.push([String(k), String(v)]); this._s(); }
  append(k, v) { this._l.push([String(k), String(v)]); this._s(); } delete(k) { this._l = this._l.filter((p) => p[0] !== k); this._s(); } sort() { this._l.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0)); this._s(); } get size() { return this._l.length; }
  forEach(f, t) { for (const [k, v] of this._l) f.call(t, v, k, this); } keys() { return this._l.map((p) => p[0])[Symbol.iterator](); } values() { return this._l.map((p) => p[1])[Symbol.iterator](); } entries() { return this._l.map((p) => [...p])[Symbol.iterator](); } [Symbol.iterator]() { return this.entries(); }
  toString() { const e = (s) => encodeURIComponent(s).replace(/%20/g, '+').replace(/[!'()~]/g, (c) => '%' + c.charCodeAt(0).toString(16).toUpperCase()); return this._l.map(([k, v]) => `${e(k)}=${e(v)}`).join('&'); }
}
class URL {
  constructor(u, base) {
    u = String(u).trim().replace(/[\t\n\r]/g, ''); let m = /^([a-z][a-z\d+.\-]*:)(.*)$/is.exec(u);
    if (!m) { if (base === undefined) throw new TypeError(`Invalid URL: ${u.slice(0, 80)}`); const b = base instanceof URL ? base : new URL(base); this._from(b); if (!(b.protocol in SPECIAL) && u && u[0] !== '#') throw new TypeError('Invalid URL'); const r = u.replace(/\\/g, '/');
      if (r.startsWith('//')) { this._auth(r.slice(2)); } else if (r[0] === '/') this._path(r); else if (r[0] === '?') { this._tail(r); } else if (r[0] === '#') this._h = r === '#' ? '' : encPath(r); else if (r) this._path(b._p.replace(/[^/]*$/, '') + r); else this._h = ''; return; }
    this.protocol = m[1].toLowerCase(); this._user = this._pw = this._host = this._port = this._q = this._h = '';
    if (this.protocol in SPECIAL) this._auth(m[2].replace(/^[\/\\]+/, '')); else { const [, p, q = '', h = ''] = /^([^?#]*)(\?[^#]*)?(#.*)?$/s.exec(m[2]); this._p = p; this._q = q; this._h = h; }
  }
  _from(b) { for (const k of ['protocol', '_user', '_pw', '_host', '_port', '_p', '_q', '_h']) this[k] = b[k]; }
  _auth(s) { const [, a, rest] = /^([^/?#\\]*)(.*)$/s.exec(s); const at = a.lastIndexOf('@'), cred = at >= 0 ? a.slice(0, at) : ''; [this._user, this._pw] = [cred.split(':')[0], cred.split(':').slice(1).join(':')]; const h = /^(\[[^\]]*\]|[^:]*)(?::(\d*))?$/.exec(a.slice(at + 1)); if (!h || !h[1] || /[\s<>^|%]/.test(h[1])) throw new TypeError(`Invalid URL: ${s.slice(0, 80)}`); this._host = h[1].toLowerCase(); this._port = h[2] && h[2] !== SPECIAL[this.protocol] ? String(+h[2]) : ''; this._path(rest || '/'); }
  _path(s) { const [, p, t] = /^([^?#]*)(.*)$/s.exec(s); const out = []; const seg = p.replace(/\\/g, '/').split('/'); seg.shift(); seg.forEach((x, i) => { const last = i === seg.length - 1; if (x === '..') { out.pop(); if (last) out.push(''); } else if (x === '.') { if (last) out.push(''); } else out.push(x); }); this._p = '/' + encPath(out.join('/')); this._tail(t); }
  _tail(t) { const [, q = '', h = ''] = /^(\?[^#]*)?(#.*)?$/s.exec(t); this._q = q === '?' ? '' : encPath(q); this._h = h === '#' ? '' : encPath(h); }
  get username() { return this._user; } get password() { return this._pw; } get hostname() { return this._host; } set hostname(v) { this._host = v; } get port() { return this._port; } set port(v) { this._port = String(v); } get host() { return this._host + (this._port ? ':' + this._port : ''); } set host(v) { [this._host, this._port = ''] = v.split(':'); }
  get pathname() { return this._p; } set pathname(v) { const q = this._q, h = this._h; this._path(v[0] === '/' ? v : '/' + v); this._q = q; this._h = h; } get search() { return this._q; } set search(v) { v = String(v); this._q = !v || v === '?' ? '' : encPath(v[0] === '?' ? v : '?' + v); if (this._sp) this._sp._p(this._q); } get hash() { return this._h; } set hash(v) { this._h = !v || v === '#' ? '' : encPath(v[0] === '#' ? v : '#' + v); }
  get searchParams() { return this._sp || (Object.defineProperty(this, '_sp', { value: new URLSearchParams(this._q, this) }), this._sp); }
  get origin() { return this.protocol in SPECIAL ? `${this.protocol}//${this.host}` : 'null'; }
  get href() { return this.protocol in SPECIAL ? `${this.protocol}//${this._user ? this._user + (this._pw ? ':' + this._pw : '') + '@' : ''}${this.host}${this._p}${this._q}${this._h}` : this.protocol + this._p + this._q + this._h; } set href(v) { this._from(new URL(v)); }
  toString() { return this.href; } toJSON() { return this.href; }
  static canParse(u, b) { try { new URL(u, b); return true; } catch { return false; } } static parse(u, b) { try { return new URL(u, b); } catch { return null; } } static createObjectURL() { return 'blob:null/0'; } static revokeObjectURL() {}
}
let here, baseUrl;
D.hooks.base = () => baseUrl;
D.hooks.resolve = (u) => { try { return new URL(u, baseUrl).href; } catch { return String(u); } };

// ── 計時器：虛擬時間。沒有網路在等時直接快轉，不用真的等 ──
let clock = 0, seq = 0; const timers = new Map(), t0 = Date.now();
const RealDate = Date;
const addTimer = (fn, ms, args, every) => { if (typeof fn !== 'function') { const c = String(fn); fn = () => (0, eval)(c); } const id = ++seq; timers.set(id, { at: clock + Math.max(0, +ms || 0), fn, args, every: every ? Math.max(10, +ms || 0) : 0, n: 0 }); return id; };
const frames = (cb) => addTimer(() => cb(performance.now()), 16, []);
G.setTimeout = (f, ms, ...a) => addTimer(f, ms, a, false); G.setInterval = (f, ms, ...a) => addTimer(f, ms, a, true); G.clearTimeout = G.clearInterval = G.cancelAnimationFrame = G.cancelIdleCallback = (id) => { timers.delete(id); };
G.setImmediate = (f, ...a) => addTimer(f, 0, a, false); G.requestAnimationFrame = frames; G.requestIdleCallback = (f) => addTimer(() => f({ didTimeout: false, timeRemaining: () => 10 }), 1, []);
const marks = { mark() { return {}; }, measure() { return {}; }, clearMarks() {}, clearMeasures() {}, getEntries: () => [], getEntriesByName: () => [], getEntriesByType: () => [], setResourceTimingBufferSize() {}, addEventListener() {} };
G.performance = Object.assign({ now: () => RealDate.now() - t0 + clock, timeOrigin: t0, timing: { navigationStart: t0, fetchStart: t0, responseStart: t0, domInteractive: t0, domLoading: t0, domComplete: t0, loadEventEnd: t0, domContentLoadedEventEnd: t0 }, navigation: { type: 0 }, toJSON() { return {}; } }, marks);
G.queueMicrotask ||= (f) => { Promise.resolve().then(f).catch(note); };

// ── 網路 ──
let reqs = 0; const outbox = [], inflight = new Map();
function send(kind, url, opt, done) { const id = ++reqs; inflight.set(id, done); outbox.push({ id, kind, url, method: opt.method || 'GET', headers: opt.headers || {}, body: opt.body ?? null }); return id; }
class Headers {
  constructor(i) { this._m = new Map(); if (i instanceof Headers) i.forEach((v, k) => this.set(k, v)); else if (i && typeof i[Symbol.iterator] === 'function') for (const [k, v] of i) this.append(k, v); else if (i) for (const k of Object.keys(i)) this.set(k, i[k]); }
  get(k) { return this._m.get(String(k).toLowerCase()) ?? null; } set(k, v) { this._m.set(String(k).toLowerCase(), String(v)); } append(k, v) { const o = this.get(k); this.set(k, o === null ? v : `${o}, ${v}`); } has(k) { return this._m.has(String(k).toLowerCase()); } delete(k) { this._m.delete(String(k).toLowerCase()); }
  forEach(f, t) { for (const [k, v] of this._m) f.call(t, v, k, this); } entries() { return this._m.entries(); } keys() { return this._m.keys(); } values() { return this._m.values(); } getSetCookie() { return []; } [Symbol.iterator]() { return this._m.entries(); }
}
const utf8 = (s) => { const o = []; for (const ch of String(s)) { const c = ch.codePointAt(0); if (c < 128) o.push(c); else if (c < 2048) o.push(192 | (c >> 6), 128 | (c & 63)); else if (c < 65536) o.push(224 | (c >> 12), 128 | ((c >> 6) & 63), 128 | (c & 63)); else o.push(240 | (c >> 18), 128 | ((c >> 12) & 63), 128 | ((c >> 6) & 63), 128 | (c & 63)); } return new Uint8Array(o); };
const bytesOf = (b) => (b instanceof ArrayBuffer ? new Uint8Array(b) : ArrayBuffer.isView(b) ? new Uint8Array(b.buffer, b.byteOffset, b.byteLength) : new Uint8Array());
const unutf8 = (b) => { let s = '', part = []; for (let i = 0; i < b.length; ) { const c = b[i++]; let p = c; if (c >= 240) p = ((c & 7) << 18) | ((b[i++] & 63) << 12) | ((b[i++] & 63) << 6) | (b[i++] & 63); else if (c >= 224) p = ((c & 15) << 12) | ((b[i++] & 63) << 6) | (b[i++] & 63); else if (c >= 192) p = ((c & 31) << 6) | (b[i++] & 63); part.push(p > 0x10ffff ? 0xfffd : p); if (part.length > 4096) { s += String.fromCodePoint(...part); part = []; } } return s + String.fromCodePoint(...part); };
class Blob { constructor(p = [], o = {}) { this._t = p.map((x) => (typeof x === 'string' ? x : x instanceof Blob ? x._t : unutf8(bytesOf(x)))).join(''); this.type = o.type || ''; } get size() { return utf8(this._t).length; } text() { return Promise.resolve(this._t); } arrayBuffer() { return Promise.resolve(utf8(this._t).buffer); } slice(a, b, t) { return new Blob([this._t.slice(a, b)], { type: t }); } }
class FormData { constructor(f) { this._l = []; if (f && f.elements) for (const e of f.elements) if (e.name) this._l.push([e.name, e.value]); } append(k, v) { this._l.push([k, v]); } set(k, v) { this.delete(k); this._l.push([k, v]); } get(k) { const f = this._l.find((p) => p[0] === k); return f ? f[1] : null; } getAll(k) { return this._l.filter((p) => p[0] === k).map((p) => p[1]); } has(k) { return this._l.some((p) => p[0] === k); } delete(k) { this._l = this._l.filter((p) => p[0] !== k); } entries() { return this._l[Symbol.iterator](); } forEach(f) { for (const [k, v] of this._l) f(v, k, this); } [Symbol.iterator]() { return this.entries(); } }
const bodyOf = (b, h) => { if (b === null || b === undefined) return null; const type = (t) => { if (!('content-type' in h)) h['content-type'] = t; }; if (typeof b === 'string') { type('text/plain;charset=UTF-8'); return b; } if (b instanceof URLSearchParams || b instanceof FormData) { type('application/x-www-form-urlencoded;charset=UTF-8'); return b instanceof FormData ? new URLSearchParams(b._l).toString() : b.toString(); } if (b instanceof Blob) { if (b.type) type(b.type); return b._t; } return unutf8(bytesOf(b)); };
class Body {
  text() { this.bodyUsed = true; return Promise.resolve(this._b ?? ''); } json() { return this.text().then(JSON.parse); } arrayBuffer() { return this.text().then((t) => utf8(t).buffer); } blob() { return this.text().then((t) => new Blob([t])); } formData() { return Promise.resolve(new FormData()); } bytes() { return this.text().then(utf8); }
  get body() { if (this._b === null || this._b === undefined) return null; return new ReadableStream({ start: (c) => { c.enqueue(utf8(this._b)); c.close(); } }); }
}
class ReadableStream { constructor(s = {}) { this._q = []; this._w = []; this._end = false; this.locked = false; const c = { enqueue: (v) => { const w = this._w.shift(); w ? w({ done: false, value: v }) : this._q.push(v); }, close: () => { this._end = true; for (const w of this._w) w({ done: true, value: undefined }); }, error: () => { this._end = true; }, desiredSize: 1 }; this._s = s; this._c = c; if (s.start) s.start(c); } getReader() { this.locked = true; return { read: async () => { if (!this._q.length && !this._end && this._s.pull) await this._s.pull(this._c); if (this._q.length) return { done: false, value: this._q.shift() }; if (this._end) return { done: true, value: undefined }; return new Promise((r) => this._w.push(r)); }, releaseLock: () => { this.locked = false; }, cancel: async () => {}, closed: Promise.resolve() }; } cancel() { return Promise.resolve(); } pipeThrough(t) { const r = this.getReader(); (async () => { for (;;) { const { done, value } = await r.read(); if (done) break; await t._w(value); } await t._f(); })().catch(note); return t.readable; } tee() { return [this, this]; } async *[Symbol.asyncIterator]() { const r = this.getReader(); for (;;) { const { done, value } = await r.read(); if (done) return; yield value; } } }
class TransformStream { constructor(t = {}) { let c; this.readable = new ReadableStream({ start: (x) => (c = x) }); this._w = async (v) => (t.transform ? t.transform(v, c) : c.enqueue(v)); this._f = async () => { if (t.flush) await t.flush(c); c.close(); }; this.writable = { getWriter: () => ({ write: this._w, close: this._f, releaseLock() {}, ready: Promise.resolve() }) }; } }
class Request extends Body { constructor(u, o = {}) { super(); const r = u instanceof Request ? u : null; this.url = r ? r.url : D.hooks.resolve(u); this.method = (o.method || (r && r.method) || 'GET').toUpperCase(); this.headers = new Headers(o.headers || (r && r.headers)); this._b = o.body ?? (r ? r._b : null); this.signal = o.signal || (r && r.signal) || new AbortController().signal; this.credentials = o.credentials || 'same-origin'; this.mode = o.mode || 'cors'; this.cache = 'default'; this.redirect = 'follow'; } clone() { return new Request(this); } }
class Response extends Body { constructor(b = null, o = {}) { super(); this._b = b === null ? null : typeof b === 'string' ? b : bodyOf(b, {}); this.status = o.status ?? 200; this.statusText = o.statusText || ''; this.headers = new Headers(o.headers); this.url = o.url || ''; this.type = 'basic'; this.redirected = false; this.bodyUsed = false; } get ok() { return this.status >= 200 && this.status < 300; } clone() { const r = new Response(this._b, { status: this.status, headers: this.headers }); r.url = this.url; return r; } static json(d, o) { return new Response(JSON.stringify(d), o); } static error() { return new Response(null, { status: 0 }); } }
class AbortSignal extends EventTarget { constructor() { super(); this.aborted = false; this.reason = undefined; this.onabort = null; } throwIfAborted() { if (this.aborted) throw this.reason; } static timeout() { return new AbortSignal(); } static abort() { const s = new AbortSignal(); s.aborted = true; return s; } static any() { return new AbortSignal(); } }
class AbortController { constructor() { this.signal = new AbortSignal(); } abort(r) { const s = this.signal; if (s.aborted) return; s.aborted = true; s.reason = r ?? new DOMException('aborted', 'AbortError'); s.dispatchEvent(new Event('abort')); } }
G.fetch = (u, o = {}) => new Promise((ok, bad) => {
  const r = new Request(u, o); if (r.signal.aborted) return bad(r.signal.reason);
  const h = Object.fromEntries(r.headers); r.signal.addEventListener('abort', () => bad(r.signal.reason));
  send('fetch', r.url, { method: r.method, headers: h, body: bodyOf(r._b, h) }, (a) => (a.error ? bad(new TypeError('Failed to fetch')) : ok(new Response(a.body, { status: a.status, headers: a.headers, url: a.url }))));
});
class XMLHttpRequest extends EventTarget {
  constructor() { super(); this.readyState = 0; this.status = 0; this.statusText = ''; this.responseText = ''; this.responseType = ''; this.response = ''; this.responseURL = ''; this.timeout = 0; this.withCredentials = false; this.upload = new EventTarget(); this._h = {}; for (const n of ['readystatechange', 'load', 'loadend', 'loadstart', 'error', 'abort', 'progress', 'timeout']) this['on' + n] = null; }
  open(m, u, a = true) { this._m = String(m).toUpperCase(); this._u = D.hooks.resolve(u); this._async = a; this._st(1); } _st(s) { this.readyState = s; this.dispatchEvent(new Event('readystatechange')); }
  setRequestHeader(k, v) { this._h[String(k).toLowerCase()] = String(v); } overrideMimeType() {} abort() { this._gone = true; }
  getResponseHeader(k) { return (this._rh && this._rh.get(k)) ?? null; } getAllResponseHeaders() { return this._rh ? [...this._rh].map(([k, v]) => `${k}: ${v}`).join('\r\n') : ''; }
  get responseXML() { return null; }
  send(b = null) {
    if (!this._async) note(`同步 XHR 沒有支援：${this._u}`);
    send('xhr', this._u, { method: this._m, headers: this._h, body: bodyOf(b, this._h) }, (a) => {
      if (this._gone) return; const end = (t) => { this.dispatchEvent(new ProgressEvent(t)); this.dispatchEvent(new ProgressEvent('loadend')); };
      if (a.error) { this._st(4); return end('error'); }
      this._rh = new Headers(a.headers); this.status = a.status; this.statusText = a.status === 200 ? 'OK' : ''; this.responseURL = a.url;
      const t = this.responseType; if (!t || t === 'text') this.responseText = a.body; try { this.response = t === 'json' ? JSON.parse(a.body) : t === 'arraybuffer' ? utf8(a.body).buffer : t === 'blob' ? new Blob([a.body]) : a.body; } catch { this.response = null; }
      this._st(2); this._st(3); this._st(4); end('load');
    });
  }
}
['UNSENT', 'OPENED', 'HEADERS_RECEIVED', 'LOADING', 'DONE'].forEach((n, i) => { XMLHttpRequest[n] = XMLHttpRequest.prototype[n] = i; });

// ── 儲存（只在這一次有效）──
const storage = () => { const m = new Map(), s = { getItem: (k) => m.get(String(k)) ?? null, setItem: (k, v) => void m.set(String(k), String(v)), removeItem: (k) => void m.delete(String(k)), clear: () => m.clear(), key: (i) => [...m.keys()][i] ?? null }; return new Proxy(s, { get: (t, k) => (k === 'length' ? m.size : k in t ? t[k] : m.get(k)), set: (t, k, v) => (m.set(k, String(v)), true), has: (t, k) => m.has(k), deleteProperty: (t, k) => (m.delete(k), true), ownKeys: () => [...m.keys()], getOwnPropertyDescriptor: (t, k) => (m.has(k) ? { value: m.get(k), enumerable: true, configurable: true, writable: true } : undefined) }); };

// ── Intl：小引擎沒有內建，只做常用的 ──
if (typeof Intl === 'undefined') {
  const group = (s) => s.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  class NumberFormat { constructor(l, o = {}) { this._o = o; } format(n) { const o = this._o; n = Number(n); if (o.style === 'percent') n *= 100; const max = o.maximumFractionDigits ?? Math.max(o.minimumFractionDigits ?? 0, o.style === 'currency' && o.currency !== 'TWD' ? 2 : o.style === 'percent' || o.style === 'currency' ? 0 : 3); let [a, b = ''] = Math.abs(n).toFixed(max).split('.'); while (b.length > (o.minimumFractionDigits ?? 0) && b.endsWith('0')) b = b.slice(0, -1); return (n < 0 ? '-' : '') + (o.style === 'currency' ? '$' : '') + (o.useGrouping === false ? a : group(a)) + (b ? '.' + b : '') + (o.style === 'percent' ? '%' : ''); } formatToParts(n) { return [{ type: 'integer', value: this.format(n) }]; } resolvedOptions() { return { locale: 'zh-TW', numberingSystem: 'latn', ...this._o }; } static supportedLocalesOf(l) { return [].concat(l); } }
  class DateTimeFormat { constructor(l, o = {}) { this._o = o || {}; } formatToParts(d) { d = d === undefined ? new Date() : new Date(d); const o = this._o, two = (n, k) => (k === '2-digit' ? String(n).padStart(2, '0') : String(n)), p = [], lit = (v) => p.length && p.push({ type: 'literal', value: v }), none = !Object.keys(o).some((k) => /year|month|day|hour|minute|second|Style/.test(k)); if (o.year || none || o.dateStyle) p.push({ type: 'year', value: String(d.getFullYear()) }); if (o.month || none || o.dateStyle) { lit('/'); p.push({ type: 'month', value: two(d.getMonth() + 1, o.month) }); } if (o.day || none || o.dateStyle) { lit('/'); p.push({ type: 'day', value: two(d.getDate(), o.day) }); } if (o.weekday) { lit(' '); p.push({ type: 'weekday', value: '週' + '日一二三四五六'[d.getDay()] }); } if (o.hour || o.timeStyle) { lit(' '); p.push({ type: 'hour', value: String(d.getHours()).padStart(2, '0') }); } if (o.minute || o.timeStyle) { lit(':'); p.push({ type: 'minute', value: String(d.getMinutes()).padStart(2, '0') }); } if (o.second) { lit(':'); p.push({ type: 'second', value: String(d.getSeconds()).padStart(2, '0') }); } return p; } format(d) { return this.formatToParts(d).map((x) => x.value).join(''); } formatRange(a, b) { return `${this.format(a)} – ${this.format(b)}`; } resolvedOptions() { return { locale: 'zh-TW', timeZone: 'Asia/Taipei', calendar: 'gregory', numberingSystem: 'latn' }; } static supportedLocalesOf(l) { return [].concat(l); } }
  G.Intl = { NumberFormat, DateTimeFormat, Collator: class { compare(a, b) { return a < b ? -1 : a > b ? 1 : 0; } resolvedOptions() { return { locale: 'zh-TW' }; } }, PluralRules: class { select() { return 'other'; } resolvedOptions() { return { locale: 'zh-TW' }; } static supportedLocalesOf(l) { return [].concat(l); } }, RelativeTimeFormat: class { format(n, u) { const w = { second: '秒', minute: '分鐘', hour: '小時', day: '天', week: '週', month: '個月', year: '年' }[u.replace(/s$/, '')]; return `${Math.abs(n)} ${w}${n < 0 ? '前' : '後'}`; } static supportedLocalesOf(l) { return [].concat(l); } }, ListFormat: class { format(l) { return [...l].join('、'); } }, DisplayNames: class { of(c) { return c; } }, Locale: class { constructor(l) { this.language = l.split('-')[0]; this.baseName = l; } toString() { return this.baseName; } maximize() { return this; } minimize() { return this; } }, Segmenter: class { segment(s) { return [...s].map((c, i) => ({ segment: c, index: i })); } }, getCanonicalLocales: (l) => [].concat(l || []), supportedValuesOf: () => [] };
  Number.prototype.toLocaleString = function (l, o) { return new NumberFormat(l, o).format(this); };
  Date.prototype.toLocaleDateString = function (l, o) { return new DateTimeFormat(l, o).format(this); };
  Date.prototype.toLocaleTimeString = function (l, o) { return new DateTimeFormat(l, { hour: '2-digit', minute: '2-digit', second: '2-digit', ...o }).format(this); };
  Date.prototype.toLocaleString = function (l, o) { return new DateTimeFormat(l, o && Object.keys(o).length ? o : { year: 'numeric', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' }).format(this); };
}

// ── 其他常用的 ──
const say = (level) => (...a) => { if (level === 'error' && logs.length < 60) logs.push(a.map((x) => { try { return x && x.stack ? `${x.name}: ${x.message}` : String(x); } catch { return '?'; } }).join(' ').slice(0, 300)); };
G.console = Object.fromEntries('log info warn debug trace table group groupEnd groupCollapsed time timeEnd timeLog count assert dir'.split(' ').map((n) => [n, () => {}])); G.console.error = say('error');
const watcher = (hit, skip) => class { constructor(cb) { this._cb = cb; this._on = true; } observe(t) { if (skip && skip(t)) return; addTimer(() => { if (this._on) try { this._cb([hit(t)], this); } catch (e) { note(e); } }, 1, []); } unobserve() {} disconnect() { this._on = false; } takeRecords() { return []; } };
const box = () => ({ x: 0, y: 0, top: 0, left: 0, right: 1280, bottom: 20, width: 1280, height: 20 });
// 沒有排版，就當作前面一部分元素看得到；全部都算的話，購物網站會一次載入上千個商品
const MAX_SEEN = 25; let seenCount = 0;
G.IntersectionObserver = watcher((t) => ({ target: t, isIntersecting: true, intersectionRatio: 1, boundingClientRect: box(), intersectionRect: box(), rootBounds: box(), time: 0 }), (t) => t.localName === 'a' || ++seenCount > MAX_SEEN); // 連結不算，否則會一直預先載入別頁
 G.IntersectionObserverEntry = class { get intersectionRatio() { return 1; } get isIntersecting() { return true; } };
G.ResizeObserver = watcher((t) => ({ target: t, contentRect: box(), borderBoxSize: [{ inlineSize: 1280, blockSize: 20 }], contentBoxSize: [{ inlineSize: 1280, blockSize: 20 }] })); G.PerformanceObserver = class { observe() {} disconnect() {} takeRecords() { return []; } static supportedEntryTypes = []; }; G.ReportingObserver = class { observe() {} disconnect() {} };
const channel = () => { const a = new EventTarget(), b = new EventTarget(); const wire = (x, y) => { x.onmessage = null; x.start = x.close = () => {}; x.postMessage = (d) => addTimer(() => y.dispatchEvent(new MessageEvent('message', { data: d })), 0, []); }; wire(a, b); wire(b, a); return [a, b]; };
const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
const btoa = (s) => { s = String(s); let o = ''; for (let i = 0; i < s.length; i += 3) { const a = s.charCodeAt(i), b = s.charCodeAt(i + 1), c = s.charCodeAt(i + 2); o += B64[a >> 2] + B64[((a & 3) << 4) | (b >> 4)] + (i + 1 < s.length ? B64[((b & 15) << 2) | (c >> 6)] : '=') + (i + 2 < s.length ? B64[c & 63] : '='); } return o; };
const atob = (s) => { s = String(s).replace(/[\s=]/g, ''); let o = '', bits = 0, n = 0; for (const c of s) { const v = B64.indexOf(c); if (v < 0) throw new DOMException('不是 base64', 'InvalidCharacterError'); bits = (bits << 6) | v; n += 6; if (n >= 8) { n -= 8; o += String.fromCharCode((bits >> n) & 255); } } return o; };
const clone = (v, seen = new Map()) => { if (v === null || typeof v !== 'object') return v; if (seen.has(v)) return seen.get(v); if (v instanceof Date) return new Date(v); if (v instanceof Map) { const m = new Map(); seen.set(v, m); for (const [k, x] of v) m.set(clone(k, seen), clone(x, seen)); return m; } if (v instanceof Set) return new Set([...v].map((x) => clone(x, seen))); if (Array.isArray(v)) { const a = []; seen.set(v, a); v.forEach((x, i) => (a[i] = clone(x, seen))); return a; } if (ArrayBuffer.isView(v)) return v.slice ? v.slice() : v; const o = {}; seen.set(v, o); for (const k of Object.keys(v)) o[k] = clone(v[k], seen); return o; };
const plain = (o) => Object.assign(new EventTarget(), o);
const store = {};
Object.assign(G, { URL, URLSearchParams, Headers, Request, Response, Blob, FormData, ReadableStream, TransformStream, WritableStream: class {}, AbortController, AbortSignal, XMLHttpRequest, XMLHttpRequestEventTarget: EventTarget, atob, btoa, structuredClone: (v) => clone(v),
  File: class extends Blob { constructor(p, n, o) { super(p, o); this.name = n; } }, FileReader: class extends EventTarget { readAsText(b) { b.text().then((t) => { this.result = t; this.onload && this.onload({ target: this }); }); } readAsDataURL(b) { this.result = 'data:,'; } },
  TextEncoder: class { get encoding() { return 'utf-8'; } encode(s = '') { return utf8(s); } encodeInto(s, a) { const b = utf8(s); a.set(b); return { read: s.length, written: b.length }; } }, TextDecoder: class { constructor(l = 'utf-8') { this.encoding = l; } decode(b) { return b ? unutf8(bytesOf(b)) : ''; } }, TextDecoderStream: class extends TransformStream { constructor() { super({ transform: (v, c) => c.enqueue(unutf8(v)) }); } }, TextEncoderStream: class extends TransformStream { constructor() { super({ transform: (v, c) => c.enqueue(utf8(v)) }); } },
  MessageChannel: class { constructor() { [this.port1, this.port2] = channel(); } }, MessagePort: EventTarget, BroadcastChannel: class extends EventTarget { postMessage() {} close() {} }, WebSocket: class extends EventTarget { constructor(u) { super(); this.url = u; this.readyState = 3; note(`WebSocket 沒有支援：${u}`); } send() {} close() {} }, EventSource: class extends EventTarget { close() {} }, Worker: class extends EventTarget { constructor(u) { super(); note(`Worker 沒有支援：${String(u).slice(0, 100)}`); } postMessage() {} terminate() {} },
  localStorage: storage(), sessionStorage: storage(), Storage: class {}, screen: { width: 1280, height: 720, availWidth: 1280, availHeight: 720, colorDepth: 24, orientation: plain({ type: 'landscape-primary', angle: 0 }) }, innerWidth: 1280, innerHeight: 720, outerWidth: 1280, outerHeight: 720, devicePixelRatio: 1, scrollX: 0, scrollY: 0, pageXOffset: 0, pageYOffset: 0, screenX: 0, screenY: 0, origin: '', name: '', closed: false, opener: null, isSecureContext: true, crossOriginIsolated: false, length: 0, frameElement: null, visualViewport: plain({ width: 1280, height: 720, scale: 1, offsetTop: 0, offsetLeft: 0 }),
  scrollTo() {}, scrollBy() {}, scroll() {}, focus() {}, blur() {}, print() {}, stop() {}, close() {}, alert() {}, confirm: () => false, prompt: () => null, open: () => null, getSelection: () => ({ rangeCount: 0, removeAllRanges() {}, addRange() {}, toString: () => '', anchorNode: null, isCollapsed: true }),
  matchMedia: (q) => plain({ matches: /min-width/.test(q) ? !/min-width:\s*(1[3-9]|[2-9]\d)\d\d/.test(q) : false, media: q, onchange: null, addListener() {}, removeListener() {} }), getComputedStyle: (e) => D.styleOf ? D.styleOf(e, { display: 'block', visibility: 'visible', opacity: '1', position: 'static', overflow: 'visible' }) : e.style,
  postMessage(d) { addTimer(() => { const e = new MessageEvent('message', { data: d, origin: location.origin, source: G }); G.dispatchEvent(e); }, 0, []); }, reportError: note,
  CSS: { supports: () => true, escape: (s) => String(s).replace(/[^\w\-\u0080-\uffff]/g, '\\$&') }, CSSStyleSheet: class { constructor() { this.cssRules = []; } replaceSync() {} replace() { return Promise.resolve(this); } insertRule() { return 0; } deleteRule() {} }, CSSRule: class {}, DOMRect: class { constructor(x = 0, y = 0, w = 0, h = 0) { Object.assign(this, { x, y, width: w, height: h, top: y, left: x, right: x + w, bottom: y + h }); } }, DOMRectReadOnly: class {}, DOMMatrix: class {}, Selection: class {}, Notification: class { static permission = 'denied'; static requestPermission() { return Promise.resolve('denied'); } }, FontFace: class { load() { return Promise.resolve(this); } },
  crypto: { getRandomValues: (a) => { for (let i = 0; i < a.length; i++) a[i] = Math.floor(Math.random() * 4294967296); return a; }, randomUUID: () => 'xxxxxxxx-xxxx-4xxx-8xxx-xxxxxxxxxxxx'.replace(/x/g, () => ((Math.random() * 16) | 0).toString(16)), subtle: undefined }, caches: { open: () => Promise.reject(new Error('沒有支援')), match: () => Promise.resolve(undefined) } });
for (const n of ['load', 'error', 'unhandledrejection', 'message', 'popstate', 'hashchange', 'resize', 'scroll', 'beforeunload', 'pagehide', 'pageshow', 'online', 'offline', 'focus', 'blur', 'storage']) G['on' + n] = null;

// ── 開始一頁 ──
const TRACKERS = /(^|\.)(googletagmanager\.com|google-analytics\.com|googleadservices\.com|googlesyndication\.com|doubleclick\.net|adtrafficquality\.google|connect\.facebook\.net|facebook\.com|hotjar\.com|clarity\.ms|mixpanel\.com|segment\.(io|com)|amplitude\.com|sentry\.io|sentry-cdn\.com|criteo\.(com|net)|scorecardresearch\.com|appier\.net|tenmax\.io|newrelic\.com|nr-data\.net|bugsnag\.com|line-scdn\.net|cloudflareinsights\.com|onead\.com\.tw|intercom\.io)$/;
const queue = []; let phase = 'parse', loadSent = false, uid = 0; const elements = new Map();
const isJs = (t) => !t || /^(text|application)\/(x-)?(java|ecma)script$/i.test(t.split(';')[0].trim());
function schedule(el, dynamic) {
  if (el._done) return; const type = el.getAttribute('type') || '', module = type === 'module';
  if (!module && !isJs(type)) return; if (el.hasAttribute('nomodule')) { el._done = true; return; }
  const src = el.getAttribute('src'); if (!src && !el.textContent) return; el._done = true;
  const id = ++uid; elements.set(id, el); const url = src ? D.hooks.resolve(src) : ''; let host = ''; try { host = new URL(url).hostname; } catch {}
  if (host && TRACKERS.test(host)) { addTimer(() => el.dispatchEvent(new Event('error')), 0, []); return; }
  const job = { id, url, module, code: src ? null : el.textContent };
  const data = /^data:[^,]*?(;base64)?,(.*)$/s.exec(url); if (data) { job.code = data[1] ? unutf8(Uint8Array.from(atob(data[2]), (c) => c.charCodeAt(0))) : decodeURIComponent(data[2]); }
  if (dynamic && !src && !module) { D.current(el); try { (0, eval)(job.code); } catch (e) { note(e); } D.current(null); return; }
  if (!dynamic && (module || (src && el.hasAttribute('defer') && !el.hasAttribute('async')))) deferred.push(job); else queue.push(job);
}
const deferred = [];
D.hooks.connected = (el) => {
  if (phase === 'parse') return;
  if (el.localName === 'script') schedule(el, true);
  else if (el.localName === 'link' && /stylesheet|preload|modulepreload|prefetch/.test(el.getAttribute('rel') || '')) addTimer(() => el.dispatchEvent(new Event('load')), 0, []);
};
G.window = G.self = G.top = G.parent = G.frames = G;
G.__host = {
  error: note,
  boot(html, url, agent, cookies) {
    here = new URL(url); baseUrl = url; G.origin = here.origin;
    const go = (u) => note(`網頁想換到別頁：${String(u).slice(0, 120)}`);
    const loc = { assign: go, replace: go, reload() {}, toString: () => here.href, ancestorOrigins: [] }; for (const k of ['href', 'protocol', 'host', 'hostname', 'port', 'pathname', 'search', 'hash', 'origin']) Object.defineProperty(loc, k, { enumerable: true, get: () => here[k], set: (v) => { if (k === 'hash') here.hash = v; else go(v); } });
    Object.defineProperty(G, 'location', { configurable: true, get: () => loc, set: go });
    const move = (s, t, u) => { history.state = s; if (u !== undefined && u !== null) { here = new URL(u, here.href); G.document.URL = here.href; } };
    G.history = { state: null, length: 1, scrollRestoration: 'auto', pushState: move, replaceState: move, back() {}, forward() {}, go() {} }; G.History = class {};
    G.navigator = { userAgent: agent, appVersion: agent, appName: 'Netscape', appCodeName: 'Mozilla', product: 'Gecko', vendor: '', platform: '', language: 'zh-TW', languages: ['zh-TW', 'zh', 'en'], onLine: true, cookieEnabled: true, webdriver: true, hardwareConcurrency: 1, maxTouchPoints: 0, doNotTrack: '1', plugins: [], mimeTypes: [], sendBeacon: () => true, javaEnabled: () => false, permissions: { query: () => Promise.resolve(plain({ state: 'denied' })) }, clipboard: {}, mediaDevices: undefined, connection: undefined, geolocation: { getCurrentPosition(ok, bad) { if (bad) bad({ code: 1, message: 'denied' }); }, watchPosition() {}, clearWatch() {} } };
    const doc = (G.document = D.parse(html)); D.doc = doc; try { doc.URL = url; } catch {}
    D.current ||= (e) => { doc.currentScript = e; };
    const jar = new Map(cookies.map(([k, v]) => [k, v])); Object.defineProperty(doc, 'cookie', { configurable: true, get: () => [...jar].map(([k, v]) => `${k}=${v}`).join('; '), set: (c) => { const p = String(c).split(';')[0], i = p.indexOf('='); if (i > 0) { const k = p.slice(0, i).trim(); if (/max-age=(0|-)|expires=[^;]*19[67]\d/i.test(c)) jar.delete(k); else jar.set(k, p.slice(i + 1).trim()); } } });
    Object.defineProperty(doc, 'domain', { configurable: true, get: () => here.hostname, set() {} });
    const b = doc.querySelector('base[href]'); if (b) baseUrl = new URL(b.getAttribute('href'), url).href;
    for (const s of [...doc.querySelectorAll('script')]) schedule(s, false);
    phase = 'run';
  },
  begin(id) { const el = elements.get(id); D.current(el || null); },
  end(id, failed) { D.current(null); const el = elements.get(id); elements.delete(id); if (el && el.getAttribute('src')) el.dispatchEvent(new Event(failed ? 'error' : 'load')); },
  // 下一步要做什麼：跑程式、送請求、快轉計時器，或已經沒事了
  next(limit) {
    const out = { scripts: queue.splice(0), requests: outbox.splice(0), waiting: inflight.size };
    if (out.scripts.length || out.requests.length) return JSON.stringify(out);
    if (deferred.length) { out.scripts = deferred.splice(0); G.document.readyState = 'interactive'; return JSON.stringify(out); }
    if (!loadSent) { loadSent = true; const doc = G.document; doc.readyState = 'interactive'; doc.dispatchEvent(new Event('readystatechange')); doc.dispatchEvent(new Event('DOMContentLoaded', { bubbles: true })); doc.readyState = 'complete'; doc.dispatchEvent(new Event('readystatechange')); addTimer(() => { G.dispatchEvent(new Event('load')); G.dispatchEvent(new Event('pageshow')); }, 0, []); out.more = true; return JSON.stringify(out); }
    let due = null, key; for (const [k, t] of timers) if (!due || t.at < due.at) { due = t; key = k; }
    if (due && due.at <= limit && !(inflight.size && due.at > clock + 50)) {
      clock = Math.max(clock, due.at); if (due.every && ++due.n < 20) due.at = clock + due.every; else timers.delete(key);
      try { due.fn.apply(G, due.args); } catch (e) { note(e); } out.more = true;
    }
    return JSON.stringify(out);
  },
  reply(id, a) { const f = inflight.get(id); inflight.delete(id); if (f) try { f(a); } catch (e) { note(e); } },
  html() { return D.html(); },
  size() { const b = G.document.body; let n = 0; if (b) for (const e of D.walk(b)) if (e.nodeType === 3 && !/^(script|style|noscript|template)$/.test(e.parentNode.localName)) n += e.data.trim().length; return n; },
  report() { return JSON.stringify({ errors, logs, clock, timers: timers.size, requests: reqs, title: G.document.title }); },
};
for (const m of ['addEventListener', 'removeEventListener', 'dispatchEvent']) { const f = EventTarget.prototype[m]; Object.defineProperty(G, m, { value(...a) { return f.apply(G, a); }, configurable: true, writable: true }); }
Object.defineProperty(G, Symbol.toStringTag, { value: 'Window', configurable: true });
Object.setPrototypeOf(G, (G.Window = class Window extends EventTarget {}).prototype);
})();
globalThis.__host_boot = (html, url, agent, cookies) => { __host.boot(html, url, agent, JSON.parse(cookies)); return 0; };
globalThis.__host_reply = (id, a) => { __host.reply(id, JSON.parse(a)); return 0; };
// 老式的 RegExp.$1：小引擎沒有，網頁的程式有用到時才裝（會讓正規表示式變慢）
globalThis.__legacy_regexp = () => {
  if ('$1' in RegExp) return 0;
  let last = []; const exec = RegExp.prototype.exec;
  RegExp.prototype.exec = function (s) { const m = exec.call(this, s); if (m) last = m; return m; };
  for (let i = 1; i < 10; i++) Object.defineProperty(RegExp, '$' + i, { configurable: true, get: () => last[i] ?? '' });
  return 0;
};
