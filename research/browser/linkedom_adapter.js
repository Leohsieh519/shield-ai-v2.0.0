// 把 linkedom 接到 env.js（比較用）。事件類別沿用 dom.js，節點改用 linkedom 的。
(() => {
const G = globalThis, L = G.__linkedom, own = G.__dom, hooks = own.hooks;
let win;
own.parse = (html) => {
  win = L.parseHTML(html);
  const doc = win.document;
  for (const k of ['Node', 'Element', 'HTMLElement', 'SVGElement', 'Text', 'Comment', 'DocumentFragment', 'Document', 'NodeList', 'HTMLCollection', 'ShadowRoot', 'customElements', 'DOMParser', 'MutationObserver', 'Range', 'TreeWalker', 'CharacterData', 'NodeFilter', ...Object.keys(L).filter((k) => /^HTML\w+Element$/.test(k))]) { let v; try { v = win[k]; } catch {} if (v === undefined) v = L[k]; if (v !== undefined) Object.defineProperty(G, k, { value: v, configurable: true, writable: true }); }
  const insert = G.Node.prototype.insertBefore, after = (n) => { for (const e of n.nodeType === 11 ? [] : [n, ...(n.querySelectorAll ? n.querySelectorAll('script,link') : [])]) if (e.isConnected && /^(script|link)$/i.test(e.localName || '')) hooks.connected(e); };
  for (const P of [G.Node.prototype, Object.getPrototypeOf(G.Element.prototype), Object.getPrototypeOf(G.DocumentFragment.prototype)]) for (const m of ['insertBefore', 'appendChild']) if (Object.hasOwn(P, m)) { const f = P[m]; P[m] = function (n, ...r) { const o = f.call(this, n, ...r); after(n); return o; }; }
  for (const [k, v] of Object.entries({ readyState: 'loading', currentScript: null, URL: 'about:blank', hidden: false, visibilityState: 'visible', referrer: '', fonts: { ready: Promise.resolve(), addEventListener() {} } })) try { Object.defineProperty(doc, k, { value: v, writable: true, configurable: true }); } catch {}
  if (!doc.implementation) Object.defineProperty(doc, 'implementation', { value: { createHTMLDocument: () => L.parseHTML('<!doctype html><html><head></head><body></body></html>').document, hasFeature: () => true } });
  G.Event = L.Event || win.Event; G.CustomEvent = L.CustomEvent || win.CustomEvent;
  const fireOwn = own.fire; void fireOwn;
  return doc;
};
own.html = () => G.document.toString();
own.styleOf = null;
own.walk = function* (root) { yield root; for (const c of root.childNodes || []) yield* own.walk(c); };
})();
