"use strict";
// P1.16 regression harness (see tests/test_dashboard.py).
//
// Runs a rendered dashboard <script> body inside Node vm against a stub DOM,
// fetch and timers, then prints the observed state as JSON on stdout. The
// suite could not see the client-side failure (HTTP 200 + HTML assertions
// passed while the page stayed on "Loading..."), so this harness exercises
// the actual emitted JavaScript: first render, empty state, Details/Overview
// controls, removal of the selected server, failed fetch + recovery, session
// redirect and the public page.
//
//   node dashboard_harness.js <scenario> <script-file>
//
// Scenarios:
//   admin-happy        initial render with one server
//   admin-quoted       server name containing quotes, angle brackets, &
//   admin-empty        empty inventory
//   admin-drilldown    Details click renders detail; Overview clears it
//   admin-removal      selected server removed -> selection + detail cleared
//   admin-flaky        first tick fails (visible error, not "Loading"); retry recovers
//   admin-unauthorized 401 -> window.location.replace("/admin/unlock")
//   admin-vram         raw byte readings convert to binary GB (VRAM/RAM)
//   admin-isolation    one broken component fails alone; siblings keep updating
//   admin-poll-kinds   HTTP/JSON/network failures are classified per endpoint
//   admin-reading      a reading (prefill) worker matches native's Monitor
//   admin-speed-parity native Speed-portlet telemetry beats gateway estimates;
//                      mandated 122-vs-286 prefill regression + extremes
//                      outside the visible 12 rows
//   admin-req-status   native finish-reason badges, precision, in-place update
//   admin-nav-restore  seeded sessionStorage restores selection/tab/disclosures
//   admin-nav-persist  Details/tab/disclosure/Overview interactions persist;
//                      Sign out clears the tab's state
//   admin-nav-removed  saved server permanently removed -> Overview + cleared
//   admin-nav-replaced saved server replaced (same label, new revision) -> cleared
//   admin-nav-replaced-live live replacement during polling: same-revision tick
//                      keeps the selection; a revision change under the same
//                      label drops it back to Overview
//   admin-nav-offline  saved server temporarily offline -> selection kept
//   admin-nav-transient failed first poll keeps the seed; retry restores
//   admin-nav-expired  confirmed session expiry clears the saved state
//   public-happy       public page renders the sanitized snapshot
//   public-fail        public page shows "reconnecting..." and keeps polling
//   admin-modal        fleet rates modal: open, live update while open,
//                      backdrop/X close, focus restoration, scroll lock
//   admin-theme-change theme segmented control ([System][Light][Dark] in the
//                      Gateway Settings dialog): saved preference reflected
//                      as the pressed segment; picking one persists under
//                      strata-gateway.theme and applies it live
//   admin-settings-modal gateway settings dialog: open, backdrop/X close,
//                      focus restoration, scroll lock, persisted open state
//   admin-settings-toggle "Allow public monitoring" checkbox: mirrors the
//                      polled server value; POSTs /admin/state; a failed
//                      save reverts and says so privately
//   admin-settings-restore the saved open state restores on the first tick
//   public-settings      public visitor opens the same dialog: theme control
//                      present, admin section not server-rendered (absent),
//                      never persists
//   public-disabled-modal owner disables monitoring while the public modal
//                      is open: close, clear, remove controls, say so
//   admin-offline      unreachable worker over stale telemetry: the exact red
//                      "OFFLINE" label (decorative dot before the text,
//                      aria-label naming the status), no frozen rate
//                      (security review, 24 December 2026)
//   admin-offline-recovery the worker becomes reachable again: the live phase
//                      and rate return and the aria-label is dropped
//   public-offline     the same OFFLINE verdict on the anonymous snapshot
//   admin-skeleton     first cycle in flight: placeholders cover the fleet
//                      and detail zones; the first fully successful tick
//                      replaces them atomically with real content
//   public-skeleton    the same placeholder behaviour on the anonymous page
//   admin-settings-writes Apply/Save write path (owner-approved fix): the
//                      complete vocabulary renders with metadata-typed
//                      controls from an empty defaults object; an untouched
//                      form submits nothing; a changed value opens the
//                      NATIVE confirmation dialog (exact title, focus on
//                      Confirm, background locked) and Cancel, Escape and
//                      the backdrop all close without writing while keeping
//                      the draft and restoring focus; Confirm then sends
//                      ONLY the changed, coerced key with the buttons
//                      disabled in flight; 422/401/409/network outcomes
//                      report honestly and never replay; the config scope
//                      opens its own exact title and stays isolated
//   admin-settings-controls typed controls from kind/choices metadata:
//                      number (step any) / integer (step 1) inputs, enum
//                      and bool selects, a native-choices select, a names
//                      text input; coerced payload types (number, explicit
//                      0, enum word, real boolean), untouched inherited
//                      fields omitted, invalid numbers rejected locally
//                      with zero requests, explicit Reset sent as null,
//                      config payload carries only its edited keys
//
// P1.5 nav scenarios read SG_NAV_SEED (the raw sessionStorage value for the
// nav key — seed a refresh) and SG_NAV_NO_STORAGE=1 (unavailable storage).
// P1.5 theme scenarios read SG_THEME_SEED (the saved strata-gateway.theme
// value) and SG_SYSTEM_DARK=1 (a dark OS colour scheme the "system" theme
// follows).

const fs = require("fs");
const vm = require("vm");

const scenario = process.argv[2];
const latency = Number(process.env.SG_LATENCY || 1200);
const scriptText = fs.readFileSync(process.argv[3], "utf8");

// Security review (23 December 2026): the rendered script carries the
// server-side mode flag. The owner-only "Allow public monitoring" section
// is server-rendered ONLY on the authenticated dashboard, so the harness
// pre-builds it only when the script is NOT in public mode — the public
// page's dialog carries the theme control alone, exactly like production.
const PUBLIC_MODE = /var\s+PUBLIC_MODE\s*=\s*true\b/.test(scriptText);

// ---- mini DOM (P1.5) ------------------------------------------------------
// The dashboard now patches mounted nodes in place, so the harness needs a
// real (small) DOM: element identity across polls, parent/child wiring,
// attribute and class handling, an HTML parser for innerHTML, a selector
// engine for querySelector/querySelectorAll/closest, and focus tracking.
// The ids the page expects pre-exist like the static markup; dynamically
// created ids (fleet-cards, settings-shared, ...) are found by walking the
// mounted trees.

const VOID_TAGS = { input: 1, br: 1, img: 1, hr: 1, meta: 1, link: 1 };
// Real browsers expose SVGElement.className as a getter-only
// SVGAnimatedString: assigning to it throws a TypeError (P1.5 review defect:
// "Cannot set property className of #<SVGElement> which has only a getter").
// The harness reproduces that fidelity so the dashboard's SVG-safe class
// updates are actually exercised.
const SVG_TAGS = {
  svg: 1, g: 1, path: 1, circle: 1, polyline: 1, rect: 1, line: 1,
  text: 1, tspan: 1, ellipse: 1, polygon: 1, image: 1, use: 1,
  animate: 1, stop: 1, marker: 1, pattern: 1, defs: 1, symbol: 1,
};
const ENTITIES = {
  amp: "&", lt: "<", gt: ">", quot: '"', apos: "'",
  middot: "\u00b7", mdash: "\u2014", ndash: "\u2013", hellip: "\u2026",
  times: "\u00d7",
};

function decodeEntities(s) {
  return String(s).replace(/&(#?[a-zA-Z0-9]+);/g, function (whole, ent) {
    if (ent.charAt(0) === "#") {
      const n = ent.charAt(1) === "x"
        ? parseInt(ent.slice(2), 16) : parseInt(ent.slice(1), 10);
      return isNaN(n) ? whole : String.fromCharCode(n);
    }
    return Object.prototype.hasOwnProperty.call(ENTITIES, ent)
      ? ENTITIES[ent] : whole;
  });
}

function encodeText(s) {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function encodeAttr(s) {
  return encodeText(s).replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function findTagEnd(html, start) {
  let quote = null;
  for (let j = start + 1; j < html.length; j++) {
    const c = html[j];
    if (quote) { if (c === quote) { quote = null; } continue; }
    if (c === '"' || c === "'") { quote = c; continue; }
    if (c === ">") { return j; }
  }
  return html.length;
}

function parseAttributes(body) {
  const attrs = [];
  const re = /([a-zA-Z_:][\w:.-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g;
  let m;
  while ((m = re.exec(body))) {
    const raw = m[2] !== undefined ? m[2]
      : m[3] !== undefined ? m[3] : m[4] !== undefined ? m[4] : "";
    attrs.push({ name: m[1].toLowerCase(), value: decodeEntities(raw) });
  }
  return attrs;
}

function parseHtml(html, parent) {
  let i = 0;
  const stack = [parent];
  while (i < html.length) {
    const lt = html.indexOf("<", i);
    if (lt < 0) {
      const text = decodeEntities(html.slice(i));
      if (text) { stack[stack.length - 1].appendChild(new TextNode(text)); }
      break;
    }
    if (lt > i) {
      const text = decodeEntities(html.slice(i, lt));
      if (text) { stack[stack.length - 1].appendChild(new TextNode(text)); }
    }
    const gt = findTagEnd(html, lt);
    const raw = html.slice(lt + 1, gt);
    i = gt + 1;
    if (raw.charAt(0) === "/") {
      if (stack.length > 1) { stack.pop(); }   // well-formed emitted markup
      continue;
    }
    const selfClose = raw.endsWith("/");
    const body = (selfClose ? raw.slice(0, -1) : raw).trim();
    const m = body.match(/^([a-zA-Z][a-zA-Z0-9]*)/);
    if (!m) { continue; }
    const node = new Element(m[1].toLowerCase());
    for (const a of parseAttributes(body.slice(m[1].length))) {
      node.attributes.push(a);
      if (a.name === "value") { node._value = a.value; }
    }
    stack[stack.length - 1].appendChild(node);
    if (!selfClose && !VOID_TAGS[node.tagName.toLowerCase()]) {
      stack.push(node);
    }
  }
}

class TextNode {
  constructor(data) { this.data = data; this.parentNode = null; }
  get textContent() { return this.data; }
  set textContent(v) { this.data = String(v); }
}

function* walkElements(root) {
  for (const c of root.childNodes) {
    if (c instanceof Element) { yield c; yield* walkElements(c); }
  }
}

class Element {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.childNodes = [];
    this.parentNode = null;
    this.attributes = [];
    this.style = {};
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this.checked = false;
    this.disabled = false;
    this._value = undefined;
    this._listeners = {};
  }
  get id() { const a = this.getAttribute("id"); return a === null ? "" : a; }
  set id(v) { this.setAttribute("id", v); }
  getAttribute(name) {
    for (const a of this.attributes) { if (a.name === name) { return a.value; } }
    return null;
  }
  setAttribute(name, value) {
    for (const a of this.attributes) {
      if (a.name === name) { a.value = String(value); return; }
    }
    this.attributes.push({ name, value: String(value) });
  }
  hasAttribute(name) {
    return this.attributes.some((a) => a.name === name);
  }
  removeAttribute(name) {
    this.attributes = this.attributes.filter((a) => a.name !== name);
  }
  get className() { return this.getAttribute("class") || ""; }
  set className(v) {
    // SVG elements: getter-only className in real browsers — assignment
    // throws, exactly like the browser defect that broke the hardware cards.
    if (SVG_TAGS[this.tagName.toLowerCase()]) {
      throw new TypeError("Cannot set property className of #"
        + this.tagName.toLowerCase() + " which has only a getter");
    }
    this.setAttribute("class", v);
  }
  get classList() {
    const el = this;
    return {
      contains(name) {
        return (" " + el.className + " ").indexOf(" " + name + " ") >= 0;
      },
      // P1.5 layout: the fleet rates modal locks background scrolling via
      // body.classList.add/remove("modal-open").
      add(name) {
        if (!this.contains(name)) {
          el.className = el.className ? el.className + " " + name : name;
        }
      },
      remove(name) {
        el.className = (" " + el.className + " ")
          .split(" " + name + " ").join(" ").trim();
      },
    };
  }
  get hidden() { return this.hasAttribute("hidden"); }
  set hidden(v) {
    if (v) { this.setAttribute("hidden", ""); }
    else { this.removeAttribute("hidden"); }
  }
  get value() {
    if (this._value !== undefined) { return this._value; }
    // <select> mirrors the browser: the picked option's value (the option
    // carrying `selected` after a render, else the first option), so an
    // untouched select reads as its rendered selection — never as "". The
    // scenario overrides it with `select.value = ...` exactly like a user
    // picking an option.
    if (this.tagName === "SELECT") {
      const opts = this.childNodes.filter(
        (c) => c instanceof Element && c.tagName === "OPTION");
      let picked = null;
      for (const o of opts) {
        if (o.hasAttribute("selected")) { picked = o; break; }
      }
      if (!picked && opts.length) { picked = opts[0]; }
      if (picked) {
        const v = picked.getAttribute("value");
        return v === null ? picked.textContent : v;
      }
      return "";
    }
    const a = this.getAttribute("value");
    return a === null ? "" : a;
  }
  set value(v) { this._value = String(v); }
  get textContent() {
    let out = "";
    for (const c of this.childNodes) {
      out += c instanceof TextNode ? c.data : c.textContent;
    }
    return out;
  }
  set textContent(v) {
    this.childNodes = [];
    if (v !== "") { this.appendChild(new TextNode(String(v))); }
  }
  get innerHTML() {
    let out = "";
    for (const c of this.childNodes) {
      if (c instanceof TextNode) { out += encodeText(c.data); continue; }
      const lower = c.tagName.toLowerCase();
      const attrs = c.attributes
        .map((a) => " " + a.name + '="' + encodeAttr(a.value) + '"').join("");
      if (VOID_TAGS[lower]) { out += "<" + lower + attrs + ">"; continue; }
      out += "<" + lower + attrs + ">" + c.innerHTML + "</" + lower + ">";
    }
    return out;
  }
  set innerHTML(html) {
    this.childNodes = [];
    parseHtml(String(html), this);
  }
  appendChild(node) {
    if (node.parentNode) { node.parentNode.removeChild(node); }
    node.parentNode = this;
    this.childNodes.push(node);
    return node;
  }
  removeChild(node) {
    const i = this.childNodes.indexOf(node);
    if (i >= 0) { this.childNodes.splice(i, 1); node.parentNode = null; }
    return node;
  }
  get firstElementChild() {
    for (const c of this.childNodes) { if (c instanceof Element) { return c; } }
    return null;
  }
  get previousElementSibling() {
    if (!this.parentNode) { return null; }
    const sibs = this.parentNode.childNodes.filter((c) => c instanceof Element);
    const i = sibs.indexOf(this);
    return i > 0 ? sibs[i - 1] : null;
  }
  focus() { documentStub.activeElement = this; }
  blur() {
    if (documentStub.activeElement === this) { documentStub.activeElement = null; }
  }
  // Native <dialog> subset (P1.5 fleet rates modal): showModal/close and the
  // close event. `open` is a plain property, mirroring how the harness
  // already tracks <details> disclosure state. showModal mirrors the WHATWG
  // connectivity rule — a dialog whose tree is not attached to the page
  // throws InvalidStateError, so a restore that runs before renderDetail
  // mounts the skeleton fails the console_errors assertions instead of
  // passing silently behind this stub.
  showModal() {
    if (!inDocument(this)) {
      const err = new Error("showModal: dialog is not connected");
      err.name = "InvalidStateError";
      throw err;
    }
    this.open = true;
  }
  close() {
    if (this.open) { this.open = false; this.dispatch("close", {}); }
  }
  addEventListener(type, fn) {
    (this._listeners[type] = this._listeners[type] || []).push(fn);
  }
  dispatch(type, event) {
    (this._listeners[type] || []).forEach((fn) => fn(event));
  }
  matches(selector) { return matchSelector(this, selector); }
  closest(selector) {
    let node = this;
    while (node instanceof Element) {
      if (node.matches(selector)) { return node; }
      node = node.parentNode;
    }
    return null;
  }
  querySelectorAll(selector) {
    const out = [];
    for (const n of walkElements(this)) {
      if (n.matches(selector)) { out.push(n); }
    }
    return out;
  }
  querySelector(selector) {
    for (const n of walkElements(this)) {
      if (n.matches(selector)) { return n; }
    }
    return null;
  }
}

// ---- selector engine -------------------------------------------------------
function parseCompound(part) {
  const comp = { tag: null, id: null, classes: [], attrs: [] };
  const re = /([a-zA-Z][a-zA-Z0-9]*)|\.([\w-]+)|#([\w-]+)|\[([\w:.-]+)(?:=\s*(?:"([^"]*)"|'([^']*)'|[^\]]*))?\]/g;
  let m;
  while ((m = re.exec(part))) {
    if (m[1]) { comp.tag = m[1].toLowerCase(); }
    else if (m[2]) { comp.classes.push(m[2]); }
    else if (m[3]) { comp.id = m[3]; }
    else if (m[4]) {
      const value = m[5] !== undefined ? m[5]
        : m[6] !== undefined ? m[6] : null;
      comp.attrs.push({ name: m[4].toLowerCase(), value });
    }
  }
  return comp;
}

function matchCompound(el, comp) {
  if (comp.tag && el.tagName !== comp.tag.toUpperCase()) { return false; }
  if (comp.id !== null && el.id !== comp.id) { return false; }
  for (const c of comp.classes) {
    if (!(" " + el.className + " ").includes(" " + c + " ")) { return false; }
  }
  for (const a of comp.attrs) {
    const v = el.getAttribute(a.name);
    if (v === null) { return false; }
    if (a.value !== null && v !== a.value) { return false; }
  }
  return true;
}

function matchDesc(el, parts, idx) {
  if (!matchCompound(el, parts[idx])) { return false; }
  if (idx === 0) { return true; }
  let node = el.parentNode;
  while (node instanceof Element) {
    if (matchDesc(node, parts, idx - 1)) { return true; }
    node = node.parentNode;
  }
  return false;
}

function matchSelector(el, selector) {
  const parts = String(selector).trim().split(/\s+/).map(parseCompound);
  if (!parts.length) { return false; }
  return matchDesc(el, parts, parts.length - 1);
}

// WHATWG connectivity for the dialog subset: showModal() only works on a
// connected element (InvalidStateError otherwise). The harness models "the
// document" as the `elements` registry — every static page node lives there
// and getElementById registers on demand — so a detached createElement tree
// (a detail skeleton before renderDetail mounts it) is NOT connected, exactly
// like a real browser. Only called at page runtime, after both registries
// above/below are initialized.
function inDocument(node) {
  let n = node;
  while (n) {
    if (n === documentStub.body || n === documentStub.documentElement) {
      return true;
    }
    const id = n.getAttribute ? n.getAttribute("id") : null;
    if (id && elements[id] === n) { return true; }
    n = n.parentNode;
  }
  return false;
}

const elements = Object.create(null);
function el(id) {
  if (!elements[id]) {
    const node = new Element("div");
    node.setAttribute("id", id);
    elements[id] = node;
  }
  return elements[id];
}

// Mirror the rendered markup (P1.5 layout, 22 December 2026): the
// configuration bubble starts on "Loading..." in the reloading state (the
// bubble replaces the old banner), the status-row bubbles start empty and
// the diagnostics panel starts hidden. Every other static id (statusrow,
// theme-select, fleet-rates-btn, rates-modal, rates-close, rates-body) is
// created on demand by getElementById exactly as before.
el("banner").textContent = "Loading\u2026";
el("banner").className = "bubble bubble-config reloading";
el("cfg-details").hidden = true;
el("meta").className = "bubble bubble-meta";
el("streams").className = "bubble bubble-streams";
// P1.5 nav persistence: mirror the docked action group with the Sign out
// control so the harness can drive it and prove logout clears the persisted
// navigation state. Sign out is a POST form (security review, 24 December
// 2026): the page clears on the form's submit event before the native form
// navigation, so the harness dispatches "submit" on the form exactly like a
// browser click on the submit button.
const sessionBar = new Element("span");
sessionBar.setAttribute("class", "topbar-actions");
const signOutForm = new Element("form");
signOutForm.setAttribute("method", "post");
signOutForm.setAttribute("action", "/admin/logout");
signOutForm.setAttribute("class", "signout-form");
const signOutButton = new Element("button");
signOutButton.setAttribute("type", "submit");
signOutButton.setAttribute("class", "btn btn-signout");
signOutButton.appendChild(new TextNode("Sign out"));
signOutForm.appendChild(signOutButton);
sessionBar.appendChild(signOutForm);
elements["session"] = sessionBar;

// Owner directive (23 December 2026): mirror the Gateway Settings dialog's
// segmented theme control — the three segment buttons the page's theme
// adapter reflects (aria-pressed + active class) and picks from via a
// delegated click. Pre-built like the static markup so every scenario
// carries the real control.
const themeGroup = new Element("div");
themeGroup.setAttribute("id", "theme-segmented");
themeGroup.setAttribute("class", "theme-segmented");
themeGroup.setAttribute("role", "radiogroup");
const SEG_LABELS = { system: "System", light: "Light", dark: "Dark" };
["system", "light", "dark"].forEach(function (pref) {
  const seg = new Element("button");
  seg.setAttribute("type", "button");
  seg.setAttribute("class", "seg");
  seg.setAttribute("data-theme-pref", pref);
  seg.setAttribute("aria-pressed", "false");
  seg.appendChild(new TextNode(SEG_LABELS[pref]));
  themeGroup.appendChild(seg);
});
elements["theme-segmented"] = themeGroup;

// Owner directive (23 December 2026) + security review (23 December 2026):
// the admin-only "Allow public monitoring" section inside the Gateway
// Settings dialog is server-rendered ONLY on the authenticated dashboard.
// In admin mode it starts hidden exactly like the rendered markup —
// renderGatewayToggle reveals it. In public mode the section is NOT
// rendered at all (the public dialog carries the theme control alone), so
// the harness pre-builds it only when the script is not in public mode.
if (!PUBLIC_MODE) {
  const gwSection = new Element("section");
  gwSection.setAttribute("id", "gateway-settings");
  gwSection.setAttribute("class", "settings-group");
  gwSection.hidden = true;
  const gwLabel = new Element("label");
  gwLabel.setAttribute("class", "toggle-row");
  const gwBox = new Element("input");
  gwBox.setAttribute("type", "checkbox");
  gwBox.setAttribute("id", "allow-public-monitoring");
  gwLabel.appendChild(gwBox);
  const gwSpan = new Element("span");
  gwSpan.appendChild(new TextNode("Allow public monitoring"));
  gwLabel.appendChild(gwSpan);
  gwSection.appendChild(gwLabel);
  elements["gateway-settings"] = gwSection;
  elements["allow-public-monitoring"] = gwBox;
}

// P1.5 nav persistence: one in-memory sessionStorage per harness process —
// each process mirrors one browser tab, so every run has an independent
// store. SG_NAV_SEED (raw string) pre-populates the nav key to simulate a
// refresh whose state carried over from the previous page load;
// SG_NAV_NO_STORAGE=1 removes storage entirely to exercise the graceful
// fallback (unavailable storage degrades to in-memory-only navigation).
const NAV_KEY = "strata-gateway.nav.v1";
function makeStorageStub(initialValue) {
  const map = Object.create(null);
  if (initialValue !== undefined && initialValue !== null) {
    map[NAV_KEY] = String(initialValue);
  }
  return {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null),
    setItem: (k, v) => { map[k] = String(v); },
    removeItem: (k) => { delete map[k]; },
    dump: () => Object.assign(Object.create(null), map),
  };
}
const sessionStorageStub =
  makeStorageStub(process.env.SG_NAV_SEED === undefined ? null
    : process.env.SG_NAV_SEED);
const storageAvailable = !process.env.SG_NAV_NO_STORAGE;

// P1.5 theme: the browser-local theme preference ("strata-gateway.theme",
// values system/light/dark). SG_THEME_SEED pre-populates it (simulates a
// saved choice); SG_SYSTEM_DARK=1 makes matchMedia report a dark OS, which
// the "system" theme follows. The same storage-availability switch applies.
function makeKvStorage(entries) {
  const map = Object.create(null);
  for (const k in (entries || {})) { map[k] = String(entries[k]); }
  return {
    getItem: (k) => (Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null),
    setItem: (k, v) => { map[k] = String(v); },
    removeItem: (k) => { delete map[k]; },
    dump: () => Object.assign(Object.create(null), map),
  };
}
const localStorageStub = makeKvStorage(
  process.env.SG_THEME_SEED
    ? { "strata-gateway.theme": process.env.SG_THEME_SEED } : null);
const SYSTEM_DARK = process.env.SG_SYSTEM_DARK === "1";

const documentStub = {
  activeElement: null,
  // P1.5 layout/theme: the modal locks background scrolling on body and
  // the theme scripts set data-theme on the document element.
  body: new Element("body"),
  documentElement: new Element("html"),
  createElement(tag) { return new Element(tag); },
  getElementById(id) {
    for (const key in elements) {
      if (elements[key].getAttribute("id") === id) { return elements[key]; }
    }
    for (const key in elements) {
      for (const n of walkElements(elements[key])) {
        if (n.getAttribute("id") === id) { return n; }
      }
    }
    // The static page markup supplies every container id; anything else is
    // created on demand exactly as the old stub did.
    return el(id);
  },
  querySelector(selector) {
    for (const key in elements) {
      for (const n of walkElements(elements[key])) {
        if (n.matches(selector)) { return n; }
      }
    }
    return null;
  },
};

// ---- fetch plan ---------------------------------------------------------
const redirects = [];
const clipboardWrites = [];
const fetchCalls = [];
// Owner-approved fix coverage: the exact method + body of every request the
// page made, so a test can prove a save sent ONLY the changed keys (and never
// a null for an untouched field) and never crossed scopes.
const fetchPayloads = [];
const consoleErrors = [];
let plan = Object.create(null);   // url -> array of steps
const planIndex = Object.create(null);

function ok(body) { return { status: 200, body }; }
function fail() { return { reject: true }; }
function httpFail(status, headers) { return { status, body: {}, headers }; }
function badJson() { return { status: 200, badJson: true }; }
// R3: a slow response (resolves after ``delay`` virtual ms) and a hung
// response (never settles on its own; rejected when the request's
// AbortSignal aborts — exactly like a real fetch).
function delayed(delay, body) { return Object.assign({ delay }, ok(body)); }
function hung() { return { hang: true }; }

function makeHeaders(headers) {
  const map = Object.create(null);
  for (const k in (headers || {})) { map[k.toLowerCase()] = String(headers[k]); }
  return {
    get: (n) => {
      const key = String(n).toLowerCase();
      return Object.prototype.hasOwnProperty.call(map, key) ? map[key] : null;
    },
  };
}

function settleResponse(resolve, step) {
  resolve({
    ok: step.status >= 200 && step.status < 300,
    status: step.status,
    headers: makeHeaders(step.headers),
    json: async () => {
      if (step.badJson) { throw new SyntaxError("Unexpected token < in JSON"); }
      return step.body;
    },
  });
}

// R3: every AbortSignal the page passes to fetch, so a scenario can prove
// page exit cancels the in-flight request (signal.aborted).
const allSignals = [];

function fetchStub(url, init) {
  const method = String((init && init.method) || "GET").toUpperCase();
  fetchCalls.push(url);
  fetchPayloads.push({ url: url, method: method,
                       body: (init && init.body) || null });
  const signal = init && init.signal;
  if (signal) { allSignals.push(signal); }
  // A plan may be keyed by METHOD ("POST /admin/worker/config?...") so a GET
  // and a POST to the same URL consume independent step sequences — a settings
  // GET, its POST and the resync GET after it each get their own fixture.
  // Plain URL keys keep working for every existing scenario.
  const pkey = method + " " + url;
  const steps = plan[pkey] || plan[url] || [{ status: 500, body: {} }];
  const i = planIndex[pkey] || 0;
  planIndex[pkey] = i + 1;
  const step = steps[Math.min(i, steps.length - 1)];
  if (step.reject) {
    return Promise.reject(new Error("network failure"));
  }
  if (step.hang) {
    return new Promise((resolve, reject) => {
      if (signal && signal.addEventListener) {
        signal.addEventListener("abort", () => reject(new Error("AbortError")));
      }
    });
  }
  if (step.delay) {
    return new Promise((resolve) => {
      setTimeoutStub(() => settleResponse(resolve, step), step.delay);
    });
  }
  return new Promise((resolve) => settleResponse(resolve, step));
}

// ---- timers -------------------------------------------------------------
// R3 (P1, 23 December 2026): the dashboard self-paces its poll loop with
// setTimeout/clearTimeout (no setInterval, exactly one active cycle). The
// harness replaces real time with a virtual clock: timers fire only when the
// scenario advances the clock, so slow responses and hung requests are fully
// deterministic. ``fireTick`` fires the ONE pending cycle timer; a cycle
// already in flight (a slow response) is simply let to settle.
const timers = new Map();          // id -> { fn, at } (virtual deadline)
let timerSeq = 0;
let virtualNow = 0;
let intervalFn = null;
let intervalCalls = 0;

function setTimeoutStub(fn, delay) {
  const id = ++timerSeq;
  timers.set(id, { fn, at: virtualNow + (delay || 0) });
  return id;
}
function clearTimeoutStub(id) { timers.delete(id); }
function setIntervalStub(fn) { intervalFn = fn; intervalCalls++; return 1; }

// Fire every timer due at or before ``target`` in deadline order; a callback
// may schedule more timers, which are evaluated against the same target.
async function advanceTo(target) {
  target = Math.max(target, virtualNow);
  for (;;) {
    let nextId = null;
    for (const [id, t] of timers) {
      if (t.at <= target
          && (nextId === null || t.at < timers.get(nextId).at)) {
        nextId = id;
      }
    }
    if (nextId === null) { break; }
    const t = timers.get(nextId);
    timers.delete(nextId);
    virtualNow = t.at;
    t.fn();
    await drain();               // let the callback's microtasks settle
  }
  virtualNow = target;
  await drain();
}

async function advance(ms) { await advanceTo(virtualNow + ms); }

async function fireTick() {
  let earliest = null;
  for (const [, t] of timers) {
    if (earliest === null || t.at < earliest) { earliest = t.at; }
  }
  if (earliest !== null) { await advanceTo(earliest); }
  await drain();
}

// R3: the pending timers' remaining delays (ms, ascending) — proves exactly
// one scheduled cycle and the requested backoff, never a duplicate loop.
function pendingTimers() {
  const out = [];
  for (const [, t] of timers) { out.push(t.at - virtualNow); }
  return out.sort((a, b) => a - b);
}

// ---- payloads -----------------------------------------------------------
const CFG_OK = {
  status: "valid", config_path: "gateway.json", reloads: 3, failures: 0,
  apply_failures: 0, last_success: 1734500000, last_failure: null,
  last_apply_failure: null, restart_required: [], problems: [],
};

// P1.5: the real /admin/servers payload carries the opaque public label
// (s_ token), the opaque worker revision (w_ token, derived from name+origin
// exactly as the gateway does) and the origin per worker — the nav
// persistence keys on the label and the revision, never the raw origin.
const NAV_LABELS = { alpha: "s_alphaopaque0001", beta: "s_betaopaque0002" };
function revFor(name, origin) {
  let h = 0;
  const s = name + "|" + origin;
  for (let i = 0; i < s.length; i++) { h = (h * 31 + s.charCodeAt(i)) >>> 0; }
  return "w_" + h.toString(36);
}
function serversWith(name, models, origin) {
  const o = origin || ("http://" + name + ".example:8080");
  return {
    servers: [{
      name, state: "ready", models, last_error: null,
      label: NAV_LABELS[name] || null,
      rev: revFor(name, o),
      origin: o,
    }],
    active_streams: 0,
  };
}
const MODELS = [{ public_id: "m_alpha", context: 4096, output_limit: 1024 }];

function metricsWith(name) {
  return {
    servers: [{
      server: name, state: "idle",
      live_decode_tok_s: 10.5, live_prefill_tok_s: 220.0,
      engine_version: "mock-0.1", metrics_missing: false, restarts: 0,
      live: { phase: "idle", queued: 0, prompt_tokens: 0, generated: 0,
              max_tokens: 0, elapsed_s: 0 },
      last_request: null, history: [],
      last_updated: Math.floor(Date.now() / 1000),
    }],
  };
}

// A worker actively reading (prefilling) a prompt. The native engine reports
// live.state "reading" (fixtures/ally/metrics_after.json); the state card must
// light Reading and show the prompt-read progress, never collapse to idle.
// prompt_read / prompt_total mirror the owner's screenshot (40,192/54,338).
function readingMetrics(name) {
  return {
    servers: [{
      server: name, state: "reading",
      live_decode_tok_s: null, live_prefill_tok_s: 287.0,
      engine_version: "mock-0.1", metrics_missing: false, restarts: 0,
      live: { state: "reading", phase: "reading the prompt", queued: 0,
              prompt_tokens: 54338, prompt_read: 40192, prompt_total: 54338,
              generated: 0, max_tokens: 32768, elapsed_s: 5.2,
              tok_s: null, tok_s_mean: null, prefill_tok_s_mean: 287.0,
              reused: 0, tok_s_window_s: null },
      last_request: null, history: [],
      last_updated: Math.floor(Date.now() / 1000),
    }],
  };
}

const PUB_OVERVIEW = {
  servers: [{
    server: "s_abcdefghijklmnop", health: "ready",
    models: [{ id: "m_abcdefghijklmnop" }],
    decode_tok_s: 10.0, prefill_tok_s: 200.0,
  }],
  uptime_s: 120, active_streams: 0,
};

// Security review (24 December 2026): an unreachable worker with retained
// stale telemetry. The registry state ("unreachable" on the fleet payload)
// is the source of truth for the red "OFFLINE" label (a decorative CSS dot
// precedes the exact uppercase text); the stale generating telemetry must
// NOT read as live (no frozen rate, marked stale beside it).
function offlineMetrics(name) {
  return {
    servers: [{
      server: name, state: "generating",
      live_decode_tok_s: 25.0, live_prefill_tok_s: null,
      engine_version: "mock-0.1", metrics_missing: false, restarts: 0,
      live: { phase: "generating", queued: 0, prompt_tokens: 100,
              generated: 500, max_tokens: 1024, elapsed_s: 12.0 },
      last_request: null, history: [],
      last_updated: Math.floor(Date.now() / 1000) - 45,   // > 10 s: stale
    }],
  };
}

function unreachableServers(name, models) {
  const payload = serversWith(name, models);
  payload.servers[0].state = "unreachable";
  return payload;
}

function adminPlan(cfg, servers, metrics) {
  return {
    "/admin/config": [ok(cfg)],
    "/admin/servers": [ok(servers)],
    "/admin/metrics": [ok(metrics)],
  };
}

// ---- P1.5 silent-update scenario -----------------------------------------
// The settings endpoints carry ?server=NAME; the plan keys must match the
// full URL the page fetches. The shared payload mirrors the gateway's own
// shape (P1.5 follow-up): the reviewed vocabulary is ALWAYS published — the
// defaults object holds only temperature and top_p, and the remaining
// reviewed fields must still render (tagged "inherited") so a save has a
// complete form to diff. The config payload mirrors the gateway's sanitized
// _shape: {key, value, help, kind} plus native `choices` where the worker
// publishes them (the attention select), a `names` field (aliases) and an
// untyped text field (model_path).
function settingsPlan() {
  const p = Object.create(null);
  ["alpha", "beta"].forEach((name) => {
    p["/admin/worker/settings?server=" + name] = [ok({
      revision: 1, undo: true,
      fields: {
        defaults: { temperature: 0.7, top_p: 0.9 },
        vocabulary: [
          { key: "temperature", kind: "number" },
          { key: "top_p", kind: "number" },
          { key: "seed", kind: "integer" },
          { key: "reasoning_effort", kind: ["low", "medium", "high"] },
          { key: "experimental_speed_projection", kind: "bool" },
        ],
      },
    })];
    p["/admin/worker/config?server=" + name] = [ok({
      revision: 2,
      fields: { keys: [
        { key: "model_path", value: "/models/" + name + ".gguf",
          help: "Model file path" },
        { key: "aliases", value: ["llama", "qwen"], help: "Model aliases",
          kind: "names" },
        { key: "attention", value: "auto", help: "Attention backend",
          kind: "", choices: ["auto", "sdpa", "flash"] },
      ], note: "" },
    })];
  });
  return p;
}

function silentPlan() {
  return Object.assign(
    adminPlan(CFG_OK, serversWith("alpha", MODELS), metricsWith("alpha")),
    settingsPlan());
}

function twoWorkerPlan() {
  return Object.assign(adminPlan(CFG_OK, {
    servers: [
      { name: "alpha", state: "ready", models: MODELS, last_error: null },
      { name: "beta", state: "ready", models: MODELS, last_error: null },
    ],
    active_streams: 0,
  }, {
    servers: [metricsWith("alpha").servers[0], metricsWith("beta").servers[0]],
  }), settingsPlan());
}

// Changed telemetry: a richer sample exercising every updater — live rates,
// engine facts, totals, hardware, series, cache, a request row and history.
function changedMetrics(name) {
  const now = Math.floor(Date.now() / 1000);
  return {
    servers: [{
      server: name, state: "idle",
      live_decode_tok_s: 25.5, live_prefill_tok_s: 310.0,
      engine_version: "mock-0.2", metrics_missing: false, restarts: 0,
      live: { phase: "idle", queued: 0, prompt_tokens: 1200, generated: 300,
              max_tokens: 0, elapsed_s: 0 },
      engine: { version: "mock-0.2", model: "qwen4-iq3-s", max_context: 4096,
                kv: "q8", kv_resident: true, expert_cache_mib: 2048,
                expert_slots: 4, spec: "mtp", drafting: true, mtp_max: 2,
                lookup: 0, images: true, gen: false, cvec: false },
      totals: { since: now - 600, requests: 3, prompt_tokens: 3000,
                reused: 500, output_tokens: 900, prompt_ms: 12000,
                decode_ms: 36000 },
      hardware: { gpu_util: 42, gpu_mem_used: 6979321856, gpu_mem_total: 8589934592,
                  gpu_temp: 63, gpu_power: 120, gpu_power_limit: 200,
                  gpu_pcie_gen: 4, gpu_pcie_width: 16, gpu_pcie_rx_mb: 2.5,
                  cpu: 18, ram_used: 13099650253, ram_total: 34359738368,
                  disk_read_mb: 0.5 },
      hardware_static: { gpu_name: "RX 780M", gpu_count: 1, cpu_name: "Ryzen",
                         cores: 8, threads: 16, psutil: true },
      series: { tok_s: [10, 20, 15], prefill_tok_s_mean: [100, 200],
                gpu_util: [30, 40], gpu_mem_used: [4294967296, 6442450944],
                gpu_temp: [60, 63], gpu_power: [100, 120],
                gpu_pcie_rx_mb: [1, 2], cpu: [15, 18],
                ram_used: [10737418240, 12884901888], disk_read_mb: [0, 1] },
      conversation_cache: { enabled: true, last_at: now - 30,
                            reused_tokens: 500, requests_reused: 2,
                            requests: 3, restores: 2, evictions: 1 },
      last_request: { id: "req-9", finish: "stop", time: now - 10,
                      prompt_tokens: 1000, reused: 200, output_tokens: 300,
                      prompt_ms: 2000, decode_ms: 12000, decode_tok_s: 25.0,
                      first_token_s: 0.4, drafts_offered: 30,
                      drafts_accepted: 18 },
      requests: [{ id: "req-9", finish: "stop", time: now - 10,
                  prompt_tokens: 1000, reused: 200, output_tokens: 300,
                  prompt_ms: 2000, decode_ms: 12000, decode_tok_s: 25.0 }],
      requests_kept: 1,
      history: [{ wall: now - 100, state: "idle", prompt_tokens: 10,
                 generated: 5 }],
      last_updated: now,
    }],
  };
}

// P1.5 review fixtures: the gateway stores raw byte readings (metrics.py
// keeps gpu_mem_used / ram_used as _int), so the fixtures carry bytes —
// 21.5 GiB VRAM used of 24 GiB, 14 GiB RAM of 32 GiB — and the page must
// convert them to binary GB before display. brokenGpuUtil makes the gpu_util
// series a non-list, so the GPU-load card's updater throws (component
// failure isolation check).
const GB = 1073741824;
function hwMetrics(name, brokenGpuUtil) {
  const now = Math.floor(Date.now() / 1000);
  return {
    servers: [{
      server: name, state: "idle",
      live_decode_tok_s: 10.5, live_prefill_tok_s: 220.0,
      engine_version: "mock-0.1", metrics_missing: false, restarts: 0,
      live: { phase: "idle", queued: 0, prompt_tokens: 0, generated: 0,
              max_tokens: 0, elapsed_s: 0 },
      engine: { expert_slots: 0 },
      hardware: {
        gpu_util: 12, gpu_temp: 63, gpu_power: 120, gpu_power_limit: 200,
        gpu_mem_used: Math.round(21.5 * GB), gpu_mem_total: 24 * GB,
        gpu_pcie_gen: 4, gpu_pcie_width: 16, gpu_pcie_rx_mb: 3.2,
        cpu: 25, ram_used: 14 * GB, ram_total: 32 * GB,
        disk_read_mb: 1.5,
      },
      hardware_static: { gpu_name: "RX 780M", gpu_count: 1, cpu_name: "Ryzen",
                         cores: 8, threads: 16, psutil: true },
      series: {
        gpu_util: brokenGpuUtil ? { 0: 12 } : [10, 12, 11],
        gpu_mem_used: [20 * GB, Math.round(21.5 * GB)],
        gpu_temp: [60, 63], gpu_power: [100, 120],
        gpu_pcie_rx_mb: [2, 3.2], cpu: [20, 25],
        ram_used: [13 * GB, 14 * GB], disk_read_mb: [1, 1.5],
      },
      totals: {}, conversation_cache: {},
      last_request: null, requests: [], requests_kept: 0, history: [],
      last_updated: now,
    }],
  };
}

// ---- P1.5 telemetry parity fixtures (owner directive, 20 December) ---------
// Native Strata's Speed portlet (terminal/serve/web/app.js:641-657) reads the
// worker's OWN live measurements: live.tok_s for decode while generating,
// live.prefill_tok_s_mean for prefill on every non-idle state, and the
// token-weighted run averages from totals as the idle fallback. The mandated
// regression: current-request prefill 122 t/s against a session average of
// 286 t/s — the Speed portlet must show 122 while generating and the Model
// portlet must show 286 as its run average. Totals below: prompt 28,600 over
// 100 s -> avgPrefill 286 t/s; output 3,000 over 100 s -> avgDecode 30 t/s
// (3,000 > max(1, 10) requests, so the #8545 guard passes).
function parityTotals(now) {
  return { since: now - 600, requests: 10, prompt_tokens: 28600, reused: 0,
           output_tokens: 3000, prompt_ms: 100000, decode_ms: 100000 };
}

// Fifteen retained requests; the decode extremes (min 5.0 and max 60.0 t/s)
// sit in the two OLDEST rows, outside the newest 12 the table shows, so the
// min/max window is proven to read the retained history, not the visible rows.
function parityRequests(now) {
  const rows = [];
  for (let i = 0; i < 15; i++) {
    rows.push({
      id: "pr-" + i, time: now - 300 + i * 20, finish: "stop",
      prompt_tokens: 1000, reused: 0, output_tokens: 100,
      prompt_ms: 1000, decode_ms: 2000, decode_tok_s: 10 + i,
    });
  }
  rows[0].decode_tok_s = 5.0;     // min, oldest
  rows[1].decode_tok_s = 60.0;    // max, second-oldest
  return rows;
}

function speedParityMetrics(name, variant) {
  const now = Math.floor(Date.now() / 1000);
  const base = {
    server: name, state: "idle", engine_version: "mock-0.1",
    metrics_missing: false, restarts: 0,
    engine: { model: "qwen4-iq3-s", max_context: 4096 },
    totals: parityTotals(now),
    hardware: {}, hardware_static: {}, conversation_cache: {},
    last_request: { id: "pr-14", finish: "stop", time: now - 20,
                    prompt_tokens: 1000, reused: 0, output_tokens: 100,
                    prompt_ms: 1000, decode_ms: 2000, decode_tok_s: 24.0 },
    requests: parityRequests(now), requests_kept: 15, history: [],
    last_updated: now,
    live_decode_tok_s: null, live_prefill_tok_s: null,
    live: { state: "idle", phase: "idle", queued: 0, prompt_tokens: 0,
            generated: 0, max_tokens: 0, elapsed_s: 0, tok_s: null,
            tok_s_mean: null, prefill_tok_s_mean: null, reused: 0,
            tok_s_window_s: null },
  };
  if (variant === "gen-native") {
    // Worker reports its own measurements; the gateway estimates must lose.
    base.state = "generating";
    base.live.state = "generating";
    base.live.phase = "generating";
    base.live.tok_s = 41.5;
    base.live.prefill_tok_s_mean = 122.0;
    base.live_decode_tok_s = 39.0;
    base.live_prefill_tok_s = 130.0;
  } else if (variant === "gen-gateway") {
    // Worker silent: the gateway estimates fill in, clearly labelled.
    base.state = "generating";
    base.live.state = "generating";
    base.live.phase = "generating";
    base.live_decode_tok_s = 39.0;
    base.live_prefill_tok_s = 130.0;
  } else if (variant === "gen-bare") {
    // Neither source: en dash under the live labels — never a session
    // average dressed as a live measurement.
    base.state = "generating";
    base.live.state = "generating";
    base.live.phase = "generating";
  } else if (variant === "idle") {
    // Native idle fallback: token-weighted run averages (30 / 286).
    base.state = "idle";
  } else if (variant === "reading") {
    // Prompt reading: native prefill drives "Prefill now"; the decode
    // gateway estimate must NOT apply (native keys it on "generating").
    base.state = "reading";
    base.live.state = "reading";
    base.live.phase = "reading the prompt";
    base.live.prefill_tok_s_mean = 122.0;
    base.live_decode_tok_s = 31.0;
  }
  return { servers: [base] };
}

// ---- P1.5 request-status fixture (owner directive) ------------------------
// Native Strata maps finish reasons to human-readable badges
// (terminal/serve/web/app.js:767-771). One row per reason, plus a missing
// reason and an unknown one. Prefill renders as an integer (1,000+) and
// decode with one decimal (25.5+), matching fmt()'s native precision.
function reqStatusMetrics(name) {
  const now = Math.floor(Date.now() / 1000);
  const finishes = ["stop", "length", "cancel", "disconnect", "error",
                    "timeout", null, "weird"];
  const requests = finishes.map((finish, i) => ({
    id: "rs-" + i, time: now - 200 + i * 25, finish,
    prompt_tokens: 1000 + i, reused: 0, output_tokens: 100,
    prompt_ms: 1000, decode_ms: 2000, decode_tok_s: 25.5 + i,
    // One row carries the safe logical caller projection (with a raw ip
    // beside it to prove the renderer reads client/thread ONLY); the other
    // rows carry none, so the test pins both the rendered label and the
    // en-dash fallback — never a raw address or identifier.
    caller: i === 0
      ? { client: "OpenCode", thread: "#5c4284", ip: "100.78.86.28" }
      : undefined,
  }));
  return {
    servers: [{
      server: name, state: "idle",
      live_decode_tok_s: null, live_prefill_tok_s: null,
      engine_version: "mock-0.1", metrics_missing: false, restarts: 0,
      live: { state: "idle", phase: "idle", queued: 0, prompt_tokens: 0,
              generated: 0, max_tokens: 0, elapsed_s: 0 },
      totals: {}, hardware: {}, hardware_static: {}, conversation_cache: {},
      last_request: null, history: [],
      requests, requests_kept: requests.length,
      last_updated: now,
    }],
  };
}

// ---- interaction helpers ------------------------------------------------
// Clicks go through the real rendered nodes: the harness finds the actual
// button element and dispatches a click event carrying it as the target, so
// the page's delegated handlers receive a real element with a working
// closest()/getAttribute() — proving the markup binds the exact names.
function clickIn(containerId, selector) {
  const container = elements[containerId];
  const btn = container.querySelector(selector);
  if (!btn) {
    throw new Error("no " + selector + " rendered in #" + containerId);
  }
  container.dispatch("click", { target: btn });
  return btn;
}

function clickDetails() {
  const btn = clickIn("servers", '[data-action="details"]');
  return btn.getAttribute("data-server");
}

function clickOverview() {
  clickIn("detail", '[data-action="overview"]');
}

function clickTab(name) {
  clickIn("detail", '[data-tab="' + name + '"]');
}

function typeInDetail(input, value) {
  input.value = value;
  elements["detail"].dispatch("input", { target: input });
}

function snapshot() {
  const banner = elements["banner"];
  const servers = elements["servers"];
  const ratesBody = elements["rates-body"];
  const detail = elements["detail"];
  const meta = elements["meta"];
  const streams = elements["streams"];
  const modal = elements["rates-modal"];
  const cfgDetails = elements["cfg-details"];
  const actions = elements["session"];
  return {
    banner: banner ? { class: banner.className, text: banner.textContent } : null,
    servers: servers ? servers.innerHTML : "",
    // P1.5 layout: the fleet rates table moved into the modal dialog; the
    // snapshot keeps the historical "metrics" key pointing at its rows so
    // existing rate assertions stay meaningful.
    metrics: ratesBody ? ratesBody.innerHTML : "",
    rates_open: modal ? !!modal.open : null,
    streams: streams
      ? { class: streams.className, text: streams.textContent } : null,
    statusrow_hidden: !!el("statusrow").hidden,
    rates_btn_hidden: !!el("fleet-rates-btn").hidden,
    cfg_details: cfgDetails
      ? { hidden: !!cfgDetails.hidden, text: cfgDetails.textContent } : null,
    theme: documentStub.documentElement.getAttribute("data-theme"),
    theme_storage: storageAvailable ? localStorageStub.dump() : null,
    actions: actions ? actions.innerHTML : "",
    detail: detail ? detail.innerHTML : "",
    meta: meta ? meta.textContent : "",
    redirects: redirects.slice(),
    fetch_calls: fetchCalls.slice(),
    console_errors: consoleErrors.slice(),
  };
}

const drain = () => new Promise((resolve) => setTimeout(resolve, 0));

// P1.5 nav persistence: read the navigation-restore state after the page's
// own first render — which worker skeleton is mounted (a truthy value proves
// the selection was restored BEFORE any render, i.e. no Overview flash),
// which tab pane is hidden, the disclosure states, and what this tab's
// sessionStorage holds.
function navRestoreSnapshot() {
  const detail = elements["detail"];
  const worker = detail.querySelector(".detail-worker");
  const panes = {};
  const paneEls = detail.querySelectorAll("[data-pane]");
  for (let i = 0; i < paneEls.length; i++) {
    panes[paneEls[i].getAttribute("data-pane")] = paneEls[i].hidden;
  }
  const diag = detail.querySelector('[data-ref="diag-dialog"]');
  const hist = detail.querySelector('[data-ref="hist-dialog"]');
  const modal = elements["rates-modal"];
  return {
    restored: !!worker,
    who: worker ? worker.querySelector(".detail-who").textContent : null,
    panes_hidden: panes,
    diag_open: diag ? !!diag.open : null,
    hist_open: hist ? !!hist.open : null,
    rates_open: modal ? !!modal.open : null,
    session_storage: sessionStorageStub.dump(),
    console_errors: consoleErrors.slice(),
  };
}

// P1.5: silent-update regression. Select alpha, open Settings, type a draft,
// then poll repeatedly with changed telemetry. Mounted nodes must be patched
// in place — DOM identity, focus, selection, scroll, the active tab and the
// per-worker draft all survive; only values, classes, attributes and chart
// paths change. admin-silent-fail interleaves a failed poll and a recovery.
async function runSilentScenario() {
  clickDetails();
  await drain();
  // P1.5 follow-up: Monitor is the default detail tab, so this poll renders
  // the native "Experts in VRAM" row — changedMetrics reports expert_slots: 4
  // with expert_cache_mib: 512 and NO gpu_vram_total_mib (the real servers'
  // shape), so the row must read "4 · 0.5 GB" and never be gated on the GPU
  // total. Capture it here: the Settings tab below detaches monitor updates
  // by design, so the row would stay frozen after the switch.
  plan = Object.assign(adminPlan(CFG_OK, serversWith("alpha", MODELS),
    changedMetrics("alpha")), settingsPlan());
  fireTick(); await drain();
  const barRow = (key) => {
    const bar = elements["detail"].querySelector('[data-bar="' + key + '"]');
    if (!bar) { return null; }
    const fill = bar.querySelector(".bar-fill");
    return {
      hidden: bar.hidden,
      name: bar.querySelector(".bar-name").textContent,
      val: bar.querySelector(".bar-val").textContent,
      tone: fill.getAttribute("data-tone"),
      width: fill.style.width,
    };
  };
  const expertsRow = barRow("experts");
  const ramRow = barRow("ram");
  clickTab("settings");
  await drain();
  await drain();
  const tempInput = elements["detail"]
    .querySelector('[data-field="temperature"]');
  if (!tempInput) { throw new Error("settings group did not render"); }
  tempInput.focus();
  typeInDetail(tempInput, "0.9");
  const reqScroll = elements["detail"].querySelector('[data-ref="req-scroll"]');
  reqScroll.scrollTop = 42;
  const cardBefore = elements["servers"].querySelector('[data-server="alpha"]');
  const detailsBtn = cardBefore.querySelector('[data-action="details"]');
  const detailRoot = elements["detail"].firstElementChild;
  const settingsGroup = elements["detail"]
    .querySelector('[data-scope="settings"]');

  // Changed telemetry, polled four times (the fail variant interleaves one
  // failed poll between polls two and three, then recovers).
  plan = Object.assign(adminPlan(CFG_OK, serversWith("alpha", MODELS),
    changedMetrics("alpha")), settingsPlan());
  fireTick(); await drain();
  if (scenario === "admin-silent-fail") {
    plan = { "/admin/config": [fail()], "/admin/servers": [fail()],
             "/admin/metrics": [fail()] };
    fireTick(); await drain();
    pre = snapshot();                      // failed poll: everything intact
    plan = Object.assign(adminPlan(CFG_OK, serversWith("alpha", MODELS),
      changedMetrics("alpha")), settingsPlan());
  }
  fireTick(); await drain();
  fireTick(); await drain();

  const cardAfter = elements["servers"].querySelector('[data-server="alpha"]');
  const inputAfter = elements["detail"]
    .querySelector('[data-field="temperature"]');
  const scrollAfter = elements["detail"].querySelector('[data-ref="req-scroll"]');
  const settingsTabBtn = elements["detail"].querySelector('[data-tab="settings"]');
  const settingsPane = elements["detail"].querySelector('[data-pane="settings"]');
  const monitorPane = elements["detail"].querySelector('[data-pane="monitor"]');
  silentOut = {
    cycles: 4,
    card_identity: cardAfter === cardBefore,
    details_identity: !!cardAfter
      && cardAfter.querySelector('[data-action="details"]') === detailsBtn,
    detail_identity: elements["detail"].firstElementChild === detailRoot,
    group_identity: elements["detail"]
      .querySelector('[data-scope="settings"]') === settingsGroup,
    input_identity: inputAfter === tempInput,
    input_value: inputAfter ? inputAfter.value : null,
    focus_preserved: documentStub.activeElement === tempInput,
    scroll_preserved: scrollAfter === reqScroll && scrollAfter.scrollTop === 42,
    tab_preserved: !!settingsTabBtn && settingsTabBtn.classList.contains("active")
      && !!settingsPane && !settingsPane.hidden
      && !!monitorPane && monitorPane.hidden,
    selection_preserved:
      elements["detail"].textContent.indexOf("Server: alpha") >= 0,
    values_updated: elements["rates-body"]
      && elements["rates-body"].innerHTML.indexOf("25.5") >= 0,
    experts_row: expertsRow,
    ram_row: ramRow,
  };

  // Worker switch round trip: beta appears and is selected, then alpha again.
  // Alpha's draft, tab and pane identity survive the round trip; beta keeps
  // its own independent draft.
  plan = twoWorkerPlan();
  fireTick(); await drain();
  clickIn("servers", '[data-server="beta"] [data-action="details"]');
  await drain();
  const betaInput = elements["detail"]
    .querySelector('[data-field="temperature"]');
  if (betaInput) { betaInput.focus(); typeInDetail(betaInput, "0.4"); }
  fireTick(); await drain();
  clickIn("servers", '[data-server="alpha"] [data-action="details"]');
  await drain();
  const alphaInputBack = elements["detail"]
    .querySelector('[data-field="temperature"]');
  silentOut.worker_switch = {
    alpha_draft_survived: !!alphaInputBack && alphaInputBack.value === "0.9",
    beta_draft_kept: !!betaInput && betaInput.value === "0.4",
    alpha_selection:
      elements["detail"].textContent.indexOf("Server: alpha") >= 0,
  };
}

// Owner-approved fix: the Apply/Save write path. Open the worker's settings,
// prove the complete vocabulary renders with metadata-typed controls from an
// almost-empty defaults object, then drive the full dialog lifecycle and
// every write outcome: an untouched form submits NOTHING; a changed numeric
// string opens the NATIVE confirmation dialog (exact title, focus on
// Confirm, background locked) and sends NOTHING yet; Cancel, Escape and the
// backdrop all close without writing, keep the draft and restore focus to
// the Save button (and a stale Confirm after Escape sends nothing); then
// exactly ONE request carries only the changed, coerced key while the
// buttons disable in flight; a 422 states its per-key problems and keeps
// the draft; a 401 redirects to the unlock page; a 409 resyncs instead of
// wedging; a network failure is reported as uncertain and never replayed;
// and the config scope ("Save for next start") opens with its own exact
// title and sends only its own changed persisted key — the two scopes
// never mix.
async function runSettingsWritesScenario() {
  const detail = elements["detail"];
  const msgBox = () => detail.querySelector("#settings-msg");
  const confirmBox = () => detail.querySelector("#settings-confirm");
  const titleOf = () => detail.querySelector("#settings-confirm-title");
  const bodyCancel = () => detail.querySelector(
    '#settings-confirm-body [data-action="cancel-write"]');
  const field = (key) => detail.querySelector('input[data-field="' + key + '"]');
  const sel = (key) => detail.querySelector('select[data-field="' + key + '"]');
  const saveBtn = (scope) => detail.querySelector(
    '[data-action="save"][data-scope="' + scope + '"]');
  const confirmBtn = () => detail.querySelector('[data-action="confirm-write"]');
  const postsTo = (url) => fetchPayloads.filter(
    (p) => p.method === "POST" && p.url === url);
  const applyUrl = "/admin/worker/settings?server=alpha";
  const configUrl = "/admin/worker/config?server=alpha";

  clickDetails();
  await drain();
  clickTab("settings");
  await drain();
  await drain();                       // both settings GETs land and render

  const tempInput = field("temperature");
  const effSelect = sel("reasoning_effort");
  const seedInput = field("seed");
  const boolSelect = sel("experimental_speed_projection");
  const pathInput = field("model_path");
  const aliasInput = field("aliases");
  const attnSelect = sel("attention");
  if (!tempInput || !effSelect || !seedInput || !boolSelect || !pathInput
      || !aliasInput || !attnSelect) {
    throw new Error("settings groups did not render the vocabulary");
  }

  writesOut = {
    // Controls follow the declared metadata: number/integer inputs, an enum
    // <select> with every allowed choice (tagged inherited while unset), a
    // bool <select>, a names text input and a native-choices <select>.
    controls: {
      dialog_tag: confirmBox().tagName,
      dialog_labelledby: confirmBox().getAttribute("aria-labelledby"),
      temperature_type: tempInput.getAttribute("type"),
      temperature_step: tempInput.getAttribute("step"),
      temperature_kind: tempInput.getAttribute("data-kind"),
      seed_type: seedInput.getAttribute("type"),
      seed_step: seedInput.getAttribute("step"),
      seed_placeholder: seedInput.getAttribute("placeholder"),
      effort_tag: effSelect.tagName,
      effort_choices: effSelect.getAttribute("data-choices"),
      effort_options: effSelect.querySelectorAll("option").length,
      effort_blank: effSelect.querySelectorAll("option")[0].textContent,
      bool_tag: boolSelect.tagName,
      bool_options: boolSelect.querySelectorAll("option").length,
      path_type: pathInput.getAttribute("type"),
      alias_type: aliasInput.getAttribute("type"),
      alias_value: aliasInput.value,
      attn_tag: attnSelect.tagName,
      attn_options: attnSelect.querySelectorAll("option").length,
      attn_value: attnSelect.value,
    },
  };

  // 1. An untouched form submits NOTHING: no dialog, no request.
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  writesOut.untouched = {
    msg: msgBox().textContent,
    msg_class: msgBox().className,
    dialog_open: !!confirmBox().open,
    posts: postsTo(applyUrl).length,
  };

  // 2. A changed numeric STRING opens the dialog and sends NOTHING yet:
  //    exact title, focus on Confirm, background scroll locked.
  saveBtn("settings").focus();
  typeInDetail(field("temperature"), "0.5");
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  writesOut.confirm = {
    shown: !!confirmBox().open,
    title: titleOf().textContent,
    text: confirmBox().textContent,
    focus_on_confirm: documentStub.activeElement === confirmBtn(),
    body_locked: documentStub.body.classList.contains("modal-open"),
    posts: postsTo(applyUrl).length,   // still zero: confirm comes first
  };

  // 3. Cancel: closes with no write, the draft survives and focus returns
  //    to the Save button that opened the dialog.
  detail.dispatch("click", { target: bodyCancel() });
  await drain();
  writesOut.cancel = {
    open: !!confirmBox().open,
    posts: postsTo(applyUrl).length,
    draft_kept: field("temperature").value === "0.5",
    focus_restored: documentStub.activeElement === saveBtn("settings"),
    body_unlocked: !documentStub.body.classList.contains("modal-open"),
  };

  // 4. Escape (the dialog's native cancel event): closes without writing,
  //    clears the pending write — so the stale Confirm button that is still
  //    in the closed dialog sends NOTHING — and restores focus.
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  confirmBox().dispatch("cancel", {});
  await drain();
  const postsBeforeStale = postsTo(applyUrl).length;
  detail.dispatch("click", { target: confirmBtn() });
  await drain();
  writesOut.escape = {
    open: !!confirmBox().open,
    posts: postsTo(applyUrl).length,
    stale_confirm_sent: postsTo(applyUrl).length - postsBeforeStale,
    draft_kept: field("temperature").value === "0.5",
    focus_restored: documentStub.activeElement === saveBtn("settings"),
  };

  // 5. A backdrop click (target === dialog) cancels exactly like Cancel.
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  confirmBox().dispatch("click", { target: confirmBox() });
  await drain();
  writesOut.backdrop = {
    open: !!confirmBox().open,
    posts: postsTo(applyUrl).length,
    draft_kept: field("temperature").value === "0.5",
    focus_restored: documentStub.activeElement === saveBtn("settings"),
  };

  // 6. Confirm: buttons disable while the (delayed) write is in flight, the
  //    dialog closes, and exactly ONE request carries ONLY the changed key
  //    coerced to its declared type.
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  detail.dispatch("click", { target: confirmBtn() });
  writesOut.inflight = {
    save_disabled: saveBtn("settings").hasAttribute("disabled"),
    dialog_open: !!confirmBox().open,
  };
  await advance(latency);
  await drain();
  const applyPosts = postsTo(applyUrl);
  writesOut.apply = {
    posts: applyPosts.length,
    body: applyPosts.length ? JSON.parse(applyPosts[0].body) : null,
    msg: msgBox().textContent,
    msg_class: msgBox().className,
    save_reenabled: !saveBtn("settings").hasAttribute("disabled"),
  };

  // 7. A refused write (422) states its per-key problems, keeps the draft
  //    (the reloaded field still shows the typed value) and resyncs.
  typeInDetail(field("temperature"), "0.6");
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  detail.dispatch("click", { target: confirmBtn() });
  await drain();
  await drain();
  writesOut.rejected = {
    posts: postsTo(applyUrl).length,
    msg: msgBox().textContent,
    msg_class: msgBox().className,
    draft_kept: !!field("temperature") && field("temperature").value === "0.6",
    dialog_open: !!confirmBox().open,
  };

  // 8. An expired session (401) redirects to the unlock page — never "saved".
  typeInDetail(field("temperature"), "0.8");
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  detail.dispatch("click", { target: confirmBtn() });
  await drain();
  await drain();
  writesOut.unauthorized = {
    posts: postsTo(applyUrl).length,
    redirected: redirects.indexOf("/admin/unlock") >= 0,
    msg: msgBox().textContent,
    msg_class: msgBox().className,
  };

  // 9. A stale revision (409) reports the conflict and resyncs; the browser
  //    never wedges and never auto-retries the refused write.
  typeInDetail(field("temperature"), "0.9");
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  detail.dispatch("click", { target: confirmBtn() });
  await drain();
  await drain();
  writesOut.stale = {
    posts: postsTo(applyUrl).length,
    msg: msgBox().textContent,
    msg_class: msgBox().className,
  };

  // 10. A network failure is reported as UNCERTAIN (never success) and is
  //     never replayed automatically.
  typeInDetail(field("temperature"), "1.0");
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  detail.dispatch("click", { target: confirmBtn() });
  await drain();
  await drain();
  const netPosts = postsTo(applyUrl).length;
  await drain();
  writesOut.network = {
    posts: netPosts,
    replayed: postsTo(applyUrl).length - netPosts,
    msg: msgBox().textContent,
    msg_class: msgBox().className,
  };

  // 11. The config scope opens its OWN dialog (exact title + next-model-start
  //     lifetime) and sends ONLY its changed persisted key — no shared key,
  //     no untouched field, no nulls.
  typeInDetail(field("model_path"), "/models/new.gguf");
  detail.dispatch("click", { target: saveBtn("config") });
  await drain();
  writesOut.config_confirm = {
    shown: !!confirmBox().open,
    title: titleOf().textContent,
    text: confirmBox().textContent,
    posts: postsTo(configUrl).length,
  };
  detail.dispatch("click", { target: confirmBtn() });
  await drain();
  await drain();
  const configPosts = postsTo(configUrl);
  writesOut.config = {
    posts: configPosts.length,
    body: configPosts.length ? JSON.parse(configPosts[0].body) : null,
    msg: msgBox().textContent,
    msg_class: msgBox().className,
  };
  writesOut.console_errors = consoleErrors.slice();
}

// Metadata-driven controls: every declared kind renders its control —
// number/integer inputs (step any / step 1), enum and bool <select>s, a
// native-choices <select>, a names text input — and a save submits ONLY
// the edited keys with their COERCED types: numbers as numbers (an
// explicit 0 survives), the bool select as a real boolean, enum/native
// choices as their words, while untouched inherited fields are omitted.
// An invalid numeric value is rejected LOCALLY (per-key message, zero
// requests); an explicit Reset on a held persisted value is sent as null;
// untouched persisted keys stay out of the config payload.
async function runSettingsControlsScenario() {
  const detail = elements["detail"];
  const msgBox = () => detail.querySelector("#settings-msg");
  const dialog = () => detail.querySelector("#settings-confirm");
  const field = (key) => detail.querySelector('input[data-field="' + key + '"]');
  const sel = (key) => detail.querySelector('select[data-field="' + key + '"]');
  const saveBtn = (scope) => detail.querySelector(
    '[data-action="save"][data-scope="' + scope + '"]');
  const confirmBtn = () => detail.querySelector('[data-action="confirm-write"]');
  const postsTo = (url) => fetchPayloads.filter(
    (p) => p.method === "POST" && p.url === url);
  const applyUrl = "/admin/worker/settings?server=alpha";
  const configUrl = "/admin/worker/config?server=alpha";
  const optionValues = (s) => s.querySelectorAll("option").map(
    (o) => o.getAttribute("value"));

  clickDetails();
  await drain();
  clickTab("settings");
  await drain();
  await drain();                       // both settings GETs land and render

  const temp = field("temperature");
  const topP = field("top_p");
  const seed = field("seed");
  const eff = sel("reasoning_effort");
  const boolF = sel("experimental_speed_projection");
  const path = field("model_path");
  const aliases = field("aliases");
  const attn = sel("attention");
  if (!temp || !topP || !seed || !eff || !boolF || !path || !aliases || !attn) {
    throw new Error("typed controls did not render");
  }
  controlsOut = {
    rendered: {
      temperature: { tag: temp.tagName, type: temp.getAttribute("type"),
                     step: temp.getAttribute("step") },
      top_p: { tag: topP.tagName, type: topP.getAttribute("type"),
               value: topP.value,
               placeholder: topP.getAttribute("placeholder") },
      seed: { tag: seed.tagName, type: seed.getAttribute("type"),
              step: seed.getAttribute("step"),
              placeholder: seed.getAttribute("placeholder") },
      effort: { tag: eff.tagName, options: optionValues(eff),
                blank_label: eff.querySelectorAll("option")[0].textContent,
                value: eff.value,
                selected: eff.querySelectorAll("option")[1]
                  .hasAttribute("selected") },
      bool: { tag: boolF.tagName, options: optionValues(boolF),
              value: boolF.value },
      aliases: { tag: aliases.tagName, type: aliases.getAttribute("type"),
                 value: aliases.value },
      attention: { tag: attn.tagName, options: optionValues(attn),
                   value: attn.value },
    },
  };

  // Edit: numeric string -> number, EXPLICIT ZERO preserved (never null,
  // never omitted), enum select -> its word, bool select -> a real boolean.
  // Untouched top_p (0.9) must stay out of the payload.
  typeInDetail(temp, "0.5");
  typeInDetail(seed, "0");
  eff.value = "high";
  boolF.value = "false";
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  controlsOut.settings_confirm = {
    open: !!dialog().open,
    text: dialog().textContent,
    posts: postsTo(applyUrl).length,   // nothing sent before Confirm
  };
  detail.dispatch("click", { target: confirmBtn() });
  await drain();
  await drain();
  const applyPosts = postsTo(applyUrl);
  controlsOut.settings_write = {
    posts: applyPosts.length,
    body: applyPosts.length ? JSON.parse(applyPosts[0].body) : null,
    msg: msgBox().textContent,
    msg_class: msgBox().className,
  };

  // An invalid numeric value is rejected LOCALLY: a per-key message, NO
  // request at all, the dialog never opens and the typed text stays (the
  // harness has no browser value-sanitization, so this exercises the
  // coerceField path; a real browser's badInput path is the same branch
  // with value ""). Re-query the field: the successful write above
  // resynced and re-rendered the group.
  typeInDetail(field("temperature"), "hot");
  detail.dispatch("click", { target: saveBtn("settings") });
  await drain();
  controlsOut.invalid = {
    posts: postsTo(applyUrl).length,   // unchanged: nothing was sent
    msg: msgBox().textContent,
    msg_class: msgBox().className,
    dialog_open: !!dialog().open,
    field_kept: field("temperature").value === "hot",
  };

  // Config scope: a native-choices select changes to another PUBLISHED
  // option, and an explicit Reset on a held persisted value (aliases) is
  // sent as null. The nodes were re-created by the resync after the
  // successful write above, so both controls are re-queried here; the
  // untouched model_path stays out of the payload.
  const attnNow = sel("attention");
  const aliasesNow = field("aliases");
  const pathNow = field("model_path");
  if (!attnNow || !aliasesNow || !pathNow) {
    throw new Error("config controls missing after resync");
  }
  attnNow.value = "flash";
  const resetBtn = detail.querySelector(
    '[data-scope="config"] [data-action="reset-field"][data-field="aliases"]');
  if (!resetBtn) { throw new Error("Reset button for aliases not found"); }
  detail.dispatch("click", { target: resetBtn });
  await drain();
  controlsOut.reset = {
    aliases_tag: aliasesNow.tagName,
    aliases_value: aliasesNow.value,   // cleared in place by Reset
    aliases_draft_cleared: true,
  };
  detail.dispatch("click", { target: saveBtn("config") });
  await drain();
  controlsOut.config_confirm = {
    open: !!dialog().open,
    text: dialog().textContent,
    posts: postsTo(configUrl).length,
  };
  detail.dispatch("click", { target: confirmBtn() });
  await drain();
  await drain();
  const configPosts = postsTo(configUrl);
  controlsOut.config_write = {
    posts: configPosts.length,
    body: configPosts.length ? JSON.parse(configPosts[0].body) : null,
    msg: msgBox().textContent,
    msg_class: msgBox().className,
  };
  controlsOut.console_errors = consoleErrors.slice();
}

// ---- run ----------------------------------------------------------------
let pre = null;
let silentOut = null;
let isoOut = null;
let kindsOut = null;
let readOut = null;
let parityOut = null;
let reqOut = null;
let navOut = null;
let modalOut = null;
let themeOut = null;
let settingsOut = null;     // owner directive: the Gateway Settings dialog
let toggleOut = null;       // owner directive: the monitoring checkbox save
let pubSettings = null;     // owner directive: public-mode settings dialog
let offlineOut = null;      // security review: the unreachable-worker label
let paceOut = null;         // R3: self-paced slow-cycle rendering
let retryOut = null;        // R3: Retry-After backoff and recovery
let hungOut = null;         // R3: hung-request bound and recovery
let pageOut = null;         // R3: page-exit cleanup and bfcache resume
let skelOut = null;         // skeleton initiative: placeholders during load,
let writesOut = null;       // owner-approved fix: settings writes (apply/save)
let controlsOut = null;     // metadata-driven typed controls + dialog content
                            // atomic replacement on the first success

(async function main() {
  let quotedName = null;

  if (scenario === "admin-happy" || scenario === "admin-quoted"
      || scenario === "admin-empty" || scenario === "admin-drilldown"
      || scenario === "admin-removal" || scenario === "admin-theme-change") {
    if (scenario === "admin-quoted") {
      quotedName = 'bob\'s "lab" <x>&y';
      plan = adminPlan(CFG_OK,
        serversWith(quotedName, MODELS), metricsWith(quotedName));
    } else if (scenario === "admin-empty") {
      plan = adminPlan(CFG_OK, { servers: [], active_streams: 0 },
        { servers: [] });
    } else {
      plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
        metricsWith("alpha"));
    }
  } else if (scenario === "admin-cfg-invalid" || scenario === "admin-cfg-restart") {
    // P1.5 layout: the configuration bubble's invalid and restart-required
    // states. The fleet stays live (last known good / unchanged listener).
    const cfg = Object.assign({}, CFG_OK,
      scenario === "admin-cfg-invalid"
        ? { status: "invalid", last_failure: 1734500001, failures: 1,
            previous_active: true,
            problems: [{ message: "servers[0]: unknown keys bogus_key",
                         path: "servers[0]", line: null, column: null }] }
        : { restart_required: ["listen", "port"] });
    plan = adminPlan(cfg, serversWith("alpha", MODELS), metricsWith("alpha"));
  } else if (scenario === "admin-flaky") {
    plan = {
      "/admin/config": [fail()],
      "/admin/servers": [fail()],
      "/admin/metrics": [fail()],
    };
  } else if (scenario === "admin-skeleton") {
    // Skeleton initiative (owner directive, 26 December 2026): the first
    // cycle is slow — the placeholders must cover both zones while it is
    // in flight and be replaced atomically by the first fully successful
    // tick.
    plan = {
      "/admin/config": [delayed(latency, CFG_OK)],
      "/admin/servers": [delayed(latency, serversWith("alpha", MODELS))],
      "/admin/metrics": [delayed(latency, metricsWith("alpha"))],
    };
  } else if (scenario === "public-skeleton") {
    plan = { "/public/overview": [delayed(latency, PUB_OVERVIEW)] };
  } else if (scenario === "admin-unauthorized") {
    plan = {
      "/admin/config": [{ status: 401, body: {} }],
      "/admin/servers": [{ status: 401, body: {} }],
      "/admin/metrics": [{ status: 401, body: {} }],
    };
  } else if (scenario === "admin-silent" || scenario === "admin-silent-fail") {
    plan = silentPlan();
  } else if (scenario === "admin-settings-writes") {
    // Owner-approved fix: the Apply/Save buttons transmit only the changed,
    // coerced keys behind an explicit confirmation. The POST fixtures drive
    // every outcome in order — a successful delayed write (so the in-flight
    // state is observable), a per-key 422, an expired session (401), a stale
    // revision (409) and a network failure whose outcome stays uncertain.
    plan = silentPlan();
    plan["POST /admin/worker/settings?server=alpha"] = [
      // delayed() takes the raw body and wraps it as an ok response itself.
      delayed(latency, { revision: 2, scope: "settings",
                         changed: ["temperature"] }),
      { status: 422, body: { error: { code: "invalid_value",
          message: "value rejected",
          problems: [{ key: "temperature",
                      message: "expected a number" }] } } },
      { status: 401, body: {} },
      { status: 409, body: { error: { code: "stale_revision",
          message: "revision moved on" } } },
      { reject: true },                 // network: uncertain, never replayed
    ];
    plan["POST /admin/worker/config?server=alpha"] = [
      ok({ revision: 3, scope: "config", changed: ["model_path"] }),
    ];
  } else if (scenario === "admin-settings-controls") {
    // Metadata-driven controls: one successful settings write carrying the
    // coerced types (number, explicit 0, enum word, real boolean) and one
    // config write carrying a native-choice change plus an explicit clear.
    plan = silentPlan();
    plan["POST /admin/worker/settings?server=alpha"] = [
      ok({ revision: 2, scope: "settings",
           changed: ["temperature", "seed", "reasoning_effort",
                     "experimental_speed_projection"] }),
    ];
    plan["POST /admin/worker/config?server=alpha"] = [
      ok({ revision: 3, scope: "config", changed: ["attention", "aliases"] }),
    ];
  } else if (scenario === "admin-reading") {
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
      readingMetrics("alpha"));
  } else if (scenario === "admin-speed-parity") {
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
      speedParityMetrics("alpha", "gen-native"));
  } else if (scenario === "admin-req-status") {
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
      reqStatusMetrics("alpha"));
  } else if (scenario === "admin-vram" || scenario === "admin-isolation") {
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
      hwMetrics("alpha", false));
  } else if (scenario === "admin-poll-kinds") {
    plan = {
      "/admin/config": [httpFail(503)],
      "/admin/servers": [badJson()],
      "/admin/metrics": [fail()],
    };
  } else if (scenario === "admin-nav-restore" || scenario === "admin-nav-persist"
              || scenario === "admin-nav-removed" || scenario === "admin-nav-replaced"
              || scenario === "admin-nav-replaced-live"
              || scenario === "admin-nav-offline" || scenario === "admin-nav-transient"
              || scenario === "admin-nav-expired") {
    // P1.5 navigation-state persistence scenarios. sessionStorage arrives
    // seeded (or empty) via SG_NAV_SEED / SG_NAV_NO_STORAGE; each run is an
    // independent tab. The restore scenarios let the page's own first tick
    // render — the post-run flow then reads the already-restored DOM.
    if (scenario === "admin-nav-removed") {
      // The saved label names alpha; the fleet now only has beta.
      plan = adminPlan(CFG_OK, serversWith("beta", MODELS), metricsWith("beta"));
    } else if (scenario === "admin-nav-replaced") {
      // Same label as alpha, but the worker revision differs (the seeded
      // record carries the old origin's revision) -> replaced worker.
      plan = adminPlan(CFG_OK, serversWith("alpha", MODELS), metricsWith("alpha"));
    } else if (scenario === "admin-nav-replaced-live") {
      // Live replacement: first tick renders alpha at its original origin;
      // the post-run flow selects it, then the test swaps the plan to a
      // different origin (a different worker revision under the SAME opaque
      // label) and re-polls, proving the revision token catches a replaced
      // worker that keeps its label.
      plan = adminPlan(CFG_OK, serversWith("alpha", MODELS), metricsWith("alpha"));
    } else if (scenario === "admin-nav-offline") {
      const payload = serversWith("alpha", MODELS);
      payload.servers[0].state = "offline";
      plan = adminPlan(CFG_OK, payload, metricsWith("alpha"));
    } else if (scenario === "admin-nav-transient") {
      // The first poll fails entirely (transient API failure); the post-run
      // flow re-plans and fires the retry tick.
      plan = {
        "/admin/config": [fail()],
        "/admin/servers": [fail()],
        "/admin/metrics": [fail()],
      };
    } else if (scenario === "admin-nav-expired") {
      plan = {
        "/admin/config": [{ status: 401, body: {} }],
        "/admin/servers": [{ status: 401, body: {} }],
        "/admin/metrics": [{ status: 401, body: {} }],
      };
    } else if (scenario === "admin-nav-persist") {
      plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
        metricsWith("alpha"));
    } else {
      // admin-nav-restore: a two-server fleet so two independent tabs can
      // each restore a DIFFERENT server (per-tab independence).
      const both = serversWith("alpha", MODELS).servers
        .concat(serversWith("beta", MODELS).servers);
      const bothMetrics = metricsWith("alpha").servers
        .concat(metricsWith("beta").servers);
      plan = adminPlan(CFG_OK, { servers: both, active_streams: 0 },
        { servers: bothMetrics });
    }
  } else if (scenario === "admin-modal" || scenario === "admin-settings-modal"
              || scenario === "admin-settings-restore") {
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
      metricsWith("alpha"));
  } else if (scenario === "admin-settings-toggle") {
    // Owner directive (23 December 2026): the "Allow public monitoring"
    // checkbox inside the Gateway Settings dialog. The fleet payload carries
    // the server-reported value (as the real /admin/servers does); the POST
    // responses cover a successful disable, a failed enable (revert) and the
    // successful retry.
    const srv = serversWith("alpha", MODELS);
    srv.allow_public_monitoring = true;
    plan = adminPlan(CFG_OK, srv, metricsWith("alpha"));
    plan["/admin/state"] = [
      ok({ allow_public_monitoring: false, saved: true }),
      { status: 500, body: { error: { code: "internal", message: "disk full" } } },
      ok({ allow_public_monitoring: true, saved: true }),
    ];
  } else if (scenario === "public-settings") {
    plan = { "/public/overview": [ok(PUB_OVERVIEW)] };
  } else if (scenario === "admin-offline" || scenario === "admin-offline-recovery") {
    // Security review (24 December 2026): an unreachable worker with stale
    // retained telemetry — the registry state is the source of truth for the
    // red "OFFLINE" label (decorative dot before the exact uppercase text).
    // The recovery scenario swaps the plan back to a reachable worker
    // mid-run and re-polls.
    plan = adminPlan(CFG_OK, unreachableServers("alpha", MODELS),
                     offlineMetrics("alpha"));
  } else if (scenario === "public-offline") {
    // The same verdict on the anonymous snapshot: "health" carries the
    // registry state, so the public card shows the exact "OFFLINE" too.
    const overview = JSON.parse(JSON.stringify(PUB_OVERVIEW));
    overview.servers[0].health = "unreachable";
    plan = { "/public/overview": [ok(overview)] };
  } else if (scenario === "public-happy" || scenario === "public-fail"
      || scenario === "public-disabled-modal") {
    plan = { "/public/overview": scenario === "public-happy"
      ? [ok(PUB_OVERVIEW)]
      : scenario === "public-fail"
        ? [fail()]
        : [ok(PUB_OVERVIEW), httpFail(401)] };
  } else if (scenario === "admin-self-paced" || scenario === "public-self-paced") {
    // R3 (P1, 23 December 2026): the reviewer reproduction — five slow
    // cycles, every response slower than the 1s cadence, each with a
    // different decode rate. With the old fixed setInterval + seq guard the
    // page dropped every slow response (five delayed cycles never
    // rendered); the self-paced loop renders each one.
    const rates = [11.5, 12.5, 13.5, 14.5, 15.5];
    if (scenario === "admin-self-paced") {
      plan = {
        "/admin/config": rates.map(() => delayed(latency, CFG_OK)),
        "/admin/servers": rates.map(() => delayed(latency, serversWith("alpha", MODELS))),
        "/admin/metrics": rates.map((r) => {
          const m = metricsWith("alpha");
          m.servers[0].live_decode_tok_s = r;
          return delayed(latency, m);
        }),
      };
    } else {
      plan = {
        "/public/overview": rates.map((r) => {
          const pub = JSON.parse(JSON.stringify(PUB_OVERVIEW));
          // The real public overview publishes the safe name alongside the
          // opaque label; the rate row matches on it (as in production).
          pub.servers[0].name = "alpha";
          pub.servers[0].decode_tok_s = r;
          pub.servers[0].live_decode_tok_s = r;
          return delayed(latency, pub);
        }),
      };
    }
  } else if (scenario === "admin-retry-after" || scenario === "public-retry-after") {
    // R3: a 429 carrying Retry-After backs the loop off as long as the
    // server asked, then the next cycle recovers.
    if (scenario === "admin-retry-after") {
      plan = adminPlan(CFG_OK, serversWith("alpha", MODELS), metricsWith("alpha"));
      plan["/admin/servers"] = [
        ok(serversWith("alpha", MODELS)),
        { status: 429, body: {}, headers: { "Retry-After": "2" } },
        ok(serversWith("alpha", MODELS)),
      ];
    } else {
      const recovered = JSON.parse(JSON.stringify(PUB_OVERVIEW));
      recovered.servers[0].name = "alpha";
      recovered.servers[0].decode_tok_s = 99.5;
      recovered.servers[0].live_decode_tok_s = 99.5;
      plan = {
        "/public/overview": [
          ok(PUB_OVERVIEW),
          { status: 429, body: {}, headers: { "Retry-After": "3" } },
          ok(recovered),
        ],
      };
    }
  } else if (scenario === "admin-hung") {
    // R3: the first cycle's requests hang forever; the deadline bounds the
    // cycle (classified "timed out"), the loop keeps running and recovers.
    plan = {
      "/admin/config": [hung(), ok(CFG_OK), ok(CFG_OK)],
      "/admin/servers": [hung(), ok(serversWith("alpha", MODELS)),
                        ok(serversWith("alpha", MODELS))],
      "/admin/metrics": [hung(), ok(metricsWith("alpha")), ok(metricsWith("alpha"))],
    };
  } else if (scenario === "admin-page-exit") {
    // R3: the first cycle hangs; page exit must clear every timer and
    // cancel the in-flight request, and a bfcache restore resumes one loop.
    plan = {
      "/admin/config": [hung()],
      "/admin/servers": [hung()],
      "/admin/metrics": [hung()],
    };
  } else {
    throw new Error("unknown scenario: " + scenario);
  }

  // R3: the in-flight request cancellation (AbortController) the page uses.
  class AbortSignalStub {
    constructor() { this.aborted = false; this._listeners = []; }
    addEventListener(type, fn) { if (type === "abort") { this._listeners.push(fn); } }
    removeEventListener() {}
    dispatchAbort() {
      this.aborted = true;
      this._listeners.forEach((fn) => fn({}));
    }
  }
  class AbortControllerStub {
    constructor() {
      const signal = new AbortSignalStub();
      this.signal = signal;
      this.abort = () => signal.dispatchAbort();
    }
  }

  // R3: window-level listeners (pagehide/pageshow cleanup on page exit).
  const windowListeners = Object.create(null);
  const windowStub = {
    location: {
      replace: (u) => redirects.push(u),
      origin: "http://gw.example",
      pathname: "/admin/dashboard",
    },
    // P1.5 nav persistence: per-tab sessionStorage, unless the scenario
    // simulates an unavailable store.
    ...(storageAvailable ? { sessionStorage: sessionStorageStub } : {}),
    // P1.5 theme: the browser-local preference store and the OS colour
    // scheme the "system" theme follows.
    ...(storageAvailable ? { localStorage: localStorageStub } : {}),
    matchMedia: (q) => ({
      matches: SYSTEM_DARK && /dark/.test(String(q)),
      addEventListener: function () {},
      addListener: function () {},
    }),
    addEventListener: (type, fn) => {
      (windowListeners[type] = windowListeners[type] || []).push(fn);
    },
    dispatchWindow: (type, event) => {
      (windowListeners[type] || []).forEach((fn) => fn(event));
    },
  };

  const sandbox = {
    document: documentStub,
    fetch: fetchStub,
    setInterval: setIntervalStub,
    setTimeout: setTimeoutStub,
    clearTimeout: clearTimeoutStub,
    AbortController: AbortControllerStub,
    window: windowStub,
    navigator: { clipboard: { writeText: (t) => {
      clipboardWrites.push(t);
      return Promise.resolve();
    } } },
    console: {
      // P1.5 review: capture what the page logs so tests can prove a render
      // failure is reported once per distinct error and a poll failure is
      // reported once per distinct signature.
      error: function () {
        consoleErrors.push(Array.prototype.slice.call(arguments).join(" "));
      },
      warn: function () {},
      log: function () {},
    },
  };
  vm.createContext(sandbox);
  vm.runInContext(scriptText, sandbox);
  await drain();

  if (scenario === "admin-quoted") {
    clickDetails();
    await drain();
  } else if (scenario === "public-happy" || scenario === "public-fail") {
    // P1.7 follow-up: the anonymous public view ships the same Monitor
    // script, so prove the public branch never persists navigation state —
    // the tab's sessionStorage must stay untouched by the public render.
    navOut = { session_storage: sessionStorageStub.dump(),
               console_errors: consoleErrors.slice() };
  } else if (scenario === "admin-theme-change") {
    // P1.5 theme + owner directive (23 December 2026): the segmented control
    // in the Gateway Settings dialog mirrors the saved preference (the
    // pressed segment); picking a segment persists it under
    // strata-gateway.theme and applies it live. Cross-tab storage events and
    // the bfcache pageshow path keep syncing the pressed segment.
    const group = elements["theme-segmented"];
    const segFor = function (pref) {
      const segs = group.querySelectorAll("button[data-theme-pref]");
      for (let i = 0; i < segs.length; i++) {
        if (segs[i].getAttribute("data-theme-pref") === pref) { return segs[i]; }
      }
      return null;
    };
    const pressed = function () {
      const segs = group.querySelectorAll("button[data-theme-pref]");
      for (let i = 0; i < segs.length; i++) {
        if (segs[i].getAttribute("aria-pressed") === "true") {
          return segs[i].getAttribute("data-theme-pref");
        }
      }
      return null;
    };
    const pick = function (pref) {
      // A real click on the segment bubbles to the group; the harness
      // dispatch carries the button as the target (delegated handler).
      group.dispatch("click", { target: segFor(pref) });
    };
    themeOut = {
      initial_theme: documentStub.documentElement.getAttribute("data-theme"),
      pressed: pressed(),
      pressed_class: segFor(pressed() || "system").className,
      idle_class: segFor(pressed() === "system" ? "light" : "system").className,
      storage: storageAvailable ? localStorageStub.dump() : null,
    };
    pick("light");
    themeOut.theme_after_change =
      documentStub.documentElement.getAttribute("data-theme");
    themeOut.pressed_after_change = pressed();
    themeOut.storage_after_change =
      storageAvailable ? localStorageStub.dump() : null;
    const key = "strata-gateway.theme";
    themeOut.sync = ["dark","invalid","light","system","dark",null,"dark","clear"].map(value=>{
      if (!value || value === "clear") localStorageStub.removeItem(key);
      else localStorageStub.setItem(key,value);
      windowStub.dispatchWindow("storage",{key:value==="clear"?null:key});
      return [pressed(),documentStub.documentElement.getAttribute("data-theme")];
    });
  } else if (scenario === "admin-settings-modal") {
    // Owner directive (23 December 2026): the Gateway Settings dialog follows
    // the fleet rates modal pattern — the header button opens it; the
    // backdrop and the X close it; focus returns to the button; the
    // background-scroll lock is released; polls never open, close or rebuild
    // it; and the open state persists like every other disclosure.
    const modal = elements["settings-modal"];
    const btn = elements["gateway-settings-btn"];
    const closeBtn = elements["settings-close"];
    settingsOut = { open_initial: !!modal.open };
    btn.dispatch("click", { target: btn });
    settingsOut.open_after_click = !!modal.open;
    settingsOut.body_locked = documentStub.body.classList.contains("modal-open");
    settingsOut.nav_after_open = sessionStorageStub.dump();
    // A poll while open: the dialog stays open and no extra request appears.
    const callsBefore = fetchCalls.length;
    fireTick();
    await drain();
    settingsOut.open_after_poll = !!modal.open;
    settingsOut.extra_requests = fetchCalls.length - callsBefore;
    // Backdrop click (target === dialog element) closes it.
    modal.dispatch("click", { target: modal });
    settingsOut.open_after_backdrop = !!modal.open;
    settingsOut.body_unlocked =
      !documentStub.body.classList.contains("modal-open");
    // Reopen; the X button closes it and restores focus.
    btn.dispatch("click", { target: btn });
    closeBtn.dispatch("click", { target: closeBtn });
    settingsOut.open_after_close = !!modal.open;
    settingsOut.focus_restored = documentStub.activeElement === btn;
    settingsOut.nav_after_close = sessionStorageStub.dump();
    settingsOut.console_errors = consoleErrors.slice();
  } else if (scenario === "admin-settings-toggle") {
    // Owner directive (23 December 2026): open the Gateway Settings dialog,
    // prove the checkbox mirrors the polled server value, then drive the
    // three save outcomes — a successful disable, a failed enable that
    // reverts to the server value, and the successful retry — each with its
    // private message. No extra monitoring request is introduced.
    const btn = elements["gateway-settings-btn"];
    btn.dispatch("click", { target: btn });
    await drain();
    const box = elements["allow-public-monitoring"];
    const msgEl = el("gateway-msg");   // created on demand; the page finds the
                                       // same node through getElementById
    const callsBefore = fetchCalls.length;
    toggleOut = {
      dialog_open: !!elements["settings-modal"].open,
      section_hidden: !!el("gateway-settings").hidden,
      mirrored: box.checked,                 // the server reported true
      steps: [],
    };
    // 1. Disable succeeds.
    box.checked = false;
    box.dispatch("change", { target: box });
    await drain();
    toggleOut.steps.push({
      checked: box.checked, msg: msgEl.textContent,
      msg_class: msgEl.className, msg_hidden: !!msgEl.hidden,
    });
    // 2. Enable fails (500): the checkbox reverts to the server value and
    //    the error is stated privately.
    box.checked = true;
    box.dispatch("change", { target: box });
    await drain();
    toggleOut.steps.push({
      checked: box.checked, msg: msgEl.textContent,
      msg_class: msgEl.className, msg_hidden: !!msgEl.hidden,
    });
    // 3. The retry succeeds.
    box.checked = true;
    box.dispatch("change", { target: box });
    await drain();
    toggleOut.steps.push({
      checked: box.checked, msg: msgEl.textContent,
      msg_class: msgEl.className, msg_hidden: !!msgEl.hidden,
    });
    toggleOut.state_posts = fetchCalls.length - callsBefore;  // exactly three
    toggleOut.console_errors = consoleErrors.slice();
  } else if (scenario === "admin-settings-restore") {
    // The page's own first tick already restored the saved open state during
    // the initial drain above; read the restored state.
    settingsOut = {
      open_after_restore: !!elements["settings-modal"].open,
      body_locked: documentStub.body.classList.contains("modal-open"),
      nav: sessionStorageStub.dump(),
      console_errors: consoleErrors.slice(),
    };
  } else if (scenario === "public-settings") {
    // Owner directive (23 December 2026) + security review (23 December
    // 2026): the public visitor opens the same Gateway Settings dialog —
    // the theme control is present, the owner-only admin section is NOT
    // server-rendered in public mode at all (never exposed, not even
    // hidden), closing works like any mode and the public page never
    // writes the tab's navigation state. Read the raw element map so the
    // on-demand getElementById fallback cannot mask the absence.
    const btn = elements["gateway-settings-btn"];
    const modal = elements["settings-modal"];
    const closeBtn = elements["settings-close"];
    btn.dispatch("click", { target: btn });
    await drain();
    const gwEl = elements["gateway-settings"];
    pubSettings = {
      open: !!modal.open,
      body_locked: documentStub.body.classList.contains("modal-open"),
      section_present: !!gwEl,
      section_hidden: gwEl ? !!gwEl.hidden : true,
      theme_present: !!elements["theme-segmented"],
      console_errors: consoleErrors.slice(),
    };
    closeBtn.dispatch("click", { target: closeBtn });
    pubSettings.closed = !modal.open;
    pubSettings.body_unlocked =
      !documentStub.body.classList.contains("modal-open");
    pubSettings.focus_restored = documentStub.activeElement === btn;
    pubSettings.nav_storage = sessionStorageStub.dump();
    pubSettings.console_errors = consoleErrors.slice();
  } else if (scenario === "admin-modal") {
    // P1.5 layout: the header button opens the native dialog; telemetry
    // updates patch the rows in place while it stays open; the backdrop and
    // the X button close it and focus returns to the button.
    const modal = elements["rates-modal"];
    const btn = elements["fleet-rates-btn"];
    const closeBtn = elements["rates-close"];
    modalOut = { open_initial: !!modal.open };
    btn.dispatch("click", { target: btn });
    modalOut.open_after_click = !!modal.open;
    modalOut.body_locked = documentStub.body.classList.contains("modal-open");
    modalOut.nav_after_open = sessionStorageStub.dump();
    // A poll with a changed stream count while open: rows patch, the modal
    // stays open, and no extra monitoring request is introduced.
    const callsBefore = fetchCalls.length;
    plan = adminPlan(CFG_OK,
      { servers: serversWith("alpha", MODELS).servers, active_streams: 2 },
      metricsWith("alpha"));
    fireTick();
    await drain();
    modalOut.rows_after_poll = elements["rates-body"].innerHTML;
    modalOut.streams_after_poll = elements["streams"].textContent;
    modalOut.streams_class_after_poll = elements["streams"].className;
    modalOut.open_after_poll = !!modal.open;
    modalOut.extra_requests = fetchCalls.length - callsBefore;
    // Backdrop click (target === dialog element) closes it.
    modal.dispatch("click", { target: modal });
    modalOut.open_after_backdrop = !!modal.open;
    modalOut.body_unlocked =
      !documentStub.body.classList.contains("modal-open");
    // Reopen; the X button closes it and restores focus.
    btn.dispatch("click", { target: btn });
    closeBtn.dispatch("click", { target: closeBtn });
    modalOut.open_after_close = !!modal.open;
    modalOut.focus_restored = documentStub.activeElement === btn;
    modalOut.nav_after_close = sessionStorageStub.dump();
    modalOut.console_errors = consoleErrors.slice();
  } else if (scenario === "public-disabled-modal") {
    // P1.5 layout: the owner disables monitoring while the public visitor
    // has the modal open — the 401 tick closes the modal, clears the data,
    // removes the monitoring status containers and controls, releases the
    // scroll lock and says so on the bubble.
    const btn = elements["fleet-rates-btn"];
    const modal = elements["rates-modal"];
    btn.dispatch("click", { target: btn });
    await drain();
    pre = snapshot();                       // public page with the modal open
    modalOut = {
      open_before: !!modal.open,
      body_locked: documentStub.body.classList.contains("modal-open"),
    };
    fireTick();                             // 401 -> publicDisabled
    await drain();
    modalOut.open_after = !!modal.open;
    modalOut.body_unlocked =
      !documentStub.body.classList.contains("modal-open");
    modalOut.focus_restored = documentStub.activeElement === btn;
    modalOut.console_errors = consoleErrors.slice();
  } else if (scenario === "admin-drilldown") {
    clickDetails();
    await drain();
    pre = snapshot();                      // detail visible after Details click
    clickOverview();
    await drain();
  } else if (scenario === "admin-removal") {
    clickDetails();
    await drain();
    pre = snapshot();
    // The selected server is removed and a different one appears.
    plan = adminPlan(CFG_OK, serversWith("beta", MODELS), metricsWith("beta"));
    fireTick();
    await drain();
  } else if (scenario === "admin-flaky") {
    pre = snapshot();                      // failed initial fetch state
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS), metricsWith("alpha"));
    fireTick();                            // the retry tick
    await drain();
  } else if (scenario === "admin-skeleton" || scenario === "public-skeleton") {
    // The first cycle is still in flight (delayed response): both zones
    // show their placeholders and no real content has rendered yet. Let
    // the cycle land, then prove the placeholders were replaced atomically.
    const probe = () => ({
      fleet_skeleton: !!elements["servers"].querySelector("#fleet-skeleton"),
      detail_skeleton: !!elements["detail"].querySelector("#detail-skeleton"),
      real_content: elements["servers"].innerHTML
        .indexOf(scenario === "public-skeleton"
          ? "s_abcdefghijklmnop" : "alpha") >= 0,
      console_errors: consoleErrors.slice(),
    });
    const inFlight = probe();
    await advance(latency); await drain();   // the first cycle lands
    skelOut = { in_flight: inFlight, after_success: probe() };
  } else if (scenario === "admin-silent" || scenario === "admin-silent-fail") {
    await runSilentScenario();
  } else if (scenario === "admin-settings-writes") {
    await runSettingsWritesScenario();
  } else if (scenario === "admin-settings-controls") {
    await runSettingsControlsScenario();
  } else if (scenario === "admin-reading") {
    // The reading worker's state card must match native Strata's Monitor: the
    // Reading badge lit, "Reading prompt" label, prompt-read progress, info tone.
    clickDetails();
    await drain();
    const card = elements["detail"].querySelector('[data-ref="state-card"]');
    const lit = [];
    const badges = card.querySelectorAll(".st-badge");
    for (let bi = 0; bi < badges.length; bi++) {
      const cls = badges[bi].getAttribute("class") || "";
      if ((" " + cls + " ").indexOf(" on ") >= 0) {
        lit.push(badges[bi].getAttribute("data-state"));
      }
    }
    readOut = {
      label: card.querySelector(".state-label").textContent,
      detail: card.querySelector(".state-detail").textContent,
      lit: lit,
      barWidth: card.querySelector(".st-progress__bar").style.width,
      barTone: card.querySelector(".st-progress").getAttribute("data-tone"),
      queuedHidden: card.querySelector(".queue-count").hidden,
    };
  } else if (scenario === "admin-speed-parity") {
    // P1.5 telemetry parity: the same worker, model and totals across five
    // ticks; only the reported measurements change. Deterministic replay —
    // no polling-time differences — of generating with native measurements,
    // generating with only gateway estimates, generating with neither, idle,
    // and reading.
    clickDetails();
    await drain();
    const capture = () => {
      const detail = elements["detail"];
      const text = (selector) => {
        const node = detail.querySelector(selector);
        return node ? node.textContent : null;
      };
      let modelPrefill = null;
      const rows = detail.querySelectorAll(".mf-row");
      for (let i = 0; i < rows.length; i++) {
        const k = rows[i].querySelector(".mf-k");
        if (k && k.textContent === "Prefill avg") {
          const v = rows[i].querySelector(".mf-v");
          modelPrefill = v ? v.textContent : null;
        }
      }
      return {
        decode: text('[data-speed="decode"]'),
        decodeSub: text('[data-speed-sub="decode"]'),
        prefill: text('[data-speed="prefill"]'),
        prefillSub: text('[data-speed-sub="prefill"]'),
        decodeRange: text('[data-speed-range="decode"]'),
        prefillRange: text('[data-speed-range="prefill"]'),
        modelPrefill,
      };
    };
    parityOut = {};
    const variants = ["gen-native", "gen-gateway", "gen-bare", "idle",
                      "reading"];
    for (let vi = 0; vi < variants.length; vi++) {
      plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
        speedParityMetrics("alpha", variants[vi]));
      fireTick(); await drain();
      parityOut[variants[vi]] = capture();
    }
  } else if (scenario === "admin-req-status") {
    // P1.5 status parity: every native finish reason, a missing reason and an
    // unknown one; then the same request changes finish between polls so the
    // badge is proven to update in place without a stale colour.
    clickDetails();
    await drain();
    const readRows = () => {
      const body = elements["detail"].querySelector('[data-ref="req-body"]');
      const trs = body.querySelectorAll("tr");
      const out = [];
      for (let i = 0; i < trs.length; i++) {
        const tds = trs[i].querySelectorAll("td");
        if (tds.length < 10) { continue; }        // the empty-state row
        const badge = tds[2].querySelector(".req-status");
        out.push({
          tr: trs[i],
          row: {
            status: badge ? badge.textContent : tds[2].textContent,
            badgeClass: badge ? badge.getAttribute("class") : null,
            caller: tds[1].textContent,
            prompt: tds[3].textContent,
            prefill: tds[6].textContent,
            decode: tds[7].textContent,
            hitRate: tds[8].textContent,
          },
        });
      }
      return out;
    };
    const first = readRows();
    const payload = reqStatusMetrics("alpha");
    // The oldest request (rs-0, "stop", decode 25.5) turns into an error on
    // the next poll: the row element is reused and its badge rewritten.
    for (let i = 0; i < payload.servers[0].requests.length; i++) {
      if (payload.servers[0].requests[i].id === "rs-0") {
        payload.servers[0].requests[i].finish = "error";
      }
    }
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS), payload);
    fireTick(); await drain();
    const second = readRows();
    let doneTr = null;
    for (let i = 0; i < first.length; i++) {
      if (first[i].row.status === "Done") { doneTr = first[i].tr; }
    }
    let errorRow = null;
    for (let i = 0; i < second.length; i++) {
      if (second[i].row.decode === "25.5") { errorRow = second[i]; }
    }
    reqOut = {
      rows: first.map((entry) => entry.row),
      reused_tr: !!doneTr && !!errorRow && errorRow.tr === doneTr,
      after_change: errorRow ? errorRow.row : null,
      console_errors: consoleErrors.slice(),
    };
  } else if (scenario === "admin-vram") {
    clickDetails();
    await drain();
  } else if (scenario === "admin-isolation") {
    clickDetails();
    await drain();
    // A non-list gpu_util series makes the GPU-load updater throw: the guard
    // marks that card, logs once, and every sibling keeps updating. The
    // retrieval itself succeeded, so the meta line must NOT say "poll failed".
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
      hwMetrics("alpha", true));
    fireTick(); await drain();
    const brokenHtml = elements["detail"].innerHTML;
    isoOut = {
      marker: brokenHtml.indexOf('data-render-failed="gpu-load"') >= 0,
      meta: elements["meta"].textContent,
      console_errors: consoleErrors.slice(),
      sibling_updated: brokenHtml.indexOf("21.5") >= 0
        && brokenHtml.indexOf("Gen4") >= 0,
      poll_not_failed:
        elements["meta"].textContent.indexOf("poll failed") < 0,
    };
    // Recovery: the next good sample clears the marker automatically.
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
      hwMetrics("alpha", false));
    fireTick(); await drain();
    isoOut.recovered = {
      marker_cleared:
        elements["detail"].innerHTML.indexOf("data-render-failed") < 0,
      meta: elements["meta"].textContent,
    };
  } else if (scenario === "admin-poll-kinds") {
    kindsOut = {
      meta: elements["meta"].textContent,
      banner: { class: elements["banner"].className,
                text: elements["banner"].textContent },
      console_errors: consoleErrors.slice(),
    };
    // Recovery: one good tick clears the classification.
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
      metricsWith("alpha"));
    fireTick(); await drain();
    kindsOut.recovered_meta = elements["meta"].textContent;
    kindsOut.recovered_banner_class = elements["banner"].className;
  } else if (scenario === "admin-offline" || scenario === "admin-offline-recovery") {
    // Security review (24 December 2026): the unreachable worker carries the
    // exact red "OFFLINE" label over its card (a decorative CSS ::before dot
    // precedes the text — never in the accessibility tree — and the card
    // carries an explicit aria-label naming the status); the stale generating
    // telemetry never reads as live (en-dash rate, stale marker beside the
    // OFFLINE label); the fleet rates row agrees. Recovery restores the live
    // phase, the frozen rate and drops the aria-label.
    const cardText = function () {
      const card = elements["servers"].querySelector(".worker-card");
      if (!card) { return null; }
      const phase = card.querySelector(".wc-phase");
      return {
        phase: phase.textContent,
        phase_class: phase.className,
        phase_aria: phase.getAttribute("aria-label"),
        rate: card.querySelector(".wc-rate").textContent,
        rate_class: card.querySelector(".wc-rate").className,
        health: card.querySelector(".wc-health").textContent,
      };
    };
    const ratesCell = elements["rates-body"].querySelector("td.wc-offline");
    offlineOut = {
      offline: cardText(),
      rates: elements["rates-body"].innerHTML,
      rates_offline_cell: ratesCell ? ratesCell.textContent : null,
      console_errors: consoleErrors.slice(),
    };
    if (scenario === "admin-offline-recovery") {
      plan = adminPlan(CFG_OK, serversWith("alpha", MODELS),
                       metricsWith("alpha"));
      fireTick(); await drain();
      offlineOut.recovered = cardText();
      offlineOut.recovered_rates = elements["rates-body"].innerHTML;
      const gone = elements["rates-body"].querySelector("td.wc-offline");
      offlineOut.recovered_rates_offline_cell = gone ? gone.textContent : null;
    }
  } else if (scenario === "public-offline") {
    // The anonymous card carries the same exact "OFFLINE" verdict from the
    // snapshot's health field, with the same red styling and aria-label.
    const card = elements["servers"].querySelector(".worker-card");
    const phase = card ? card.querySelector(".wc-phase") : null;
    offlineOut = {
      phase: phase ? phase.textContent : null,
      phase_class: phase ? phase.className : null,
      phase_aria: phase ? phase.getAttribute("aria-label") : null,
      console_errors: consoleErrors.slice(),
    };
  } else if (scenario === "admin-nav-restore" || scenario === "admin-nav-removed"
             || scenario === "admin-nav-replaced" || scenario === "admin-nav-offline") {
    // The page's own first tick already rendered (and restored) during the
    // initial drain above; read the restored state. The restore scenario then
    // switches to the Monitor tab: dialogs persisted while their pane was
    // hidden (never showModal into a hidden pane — whatwg/html #12287: an
    // invisible modal leaves the page inert) must open once visible.
    const initial = navRestoreSnapshot();
    if (scenario === "admin-nav-restore" && initial.restored) {
      clickTab("monitor");
      await drain();
      navOut = Object.assign(initial, { after_monitor_tab: navRestoreSnapshot() });
    } else {
      navOut = initial;             // Overview (corrupted/absent seed): no tabs
    }
  } else if (scenario === "admin-nav-replaced-live") {
    // Live replacement during polling (no seed): select alpha at its
    // original revision, prove a same-revision tick keeps the selection,
    // then swap the fleet entry to a different revision under the SAME
    // opaque label and re-poll — the revision token must drop the selection
    // back to Overview and clear the saved state.
    clickDetails();
    await drain();
    const afterSelect = navRestoreSnapshot();
    fireTick(); await drain();                    // same origin: selection kept
    const afterSameOrigin = navRestoreSnapshot();
    plan = adminPlan(CFG_OK,
                     serversWith("alpha", MODELS, "http://alpha.example:9999"),
                     metricsWith("alpha"));
    fireTick(); await drain();                    // replaced: selection dropped
    const afterReplaced = navRestoreSnapshot();
    navOut = { after_select: afterSelect,
               after_same_origin_tick: afterSameOrigin,
               after_replaced_tick: afterReplaced };
  } else if (scenario === "admin-nav-transient") {
    // The seeded selection must survive the failed first poll (kept, not
    // cleared), then restore on the retry tick.
    const before = sessionStorageStub.dump();
    plan = adminPlan(CFG_OK, serversWith("alpha", MODELS), metricsWith("alpha"));
    fireTick(); await drain();
    navOut = { seed_kept_after_failed_poll: before, recovered: navRestoreSnapshot() };
  } else if (scenario === "admin-nav-expired") {
    // A confirmed session expiry (401 on every endpoint) clears the saved
    // navigation state and redirects to the unlock page.
    navOut = {
      session_storage: sessionStorageStub.dump(),
      redirects: redirects.slice(),
      console_errors: consoleErrors.slice(),
    };
  } else if (scenario === "admin-nav-persist") {
    // No seed: drive the real interactions and prove each one persists.
    const steps = {};
    clickDetails();
    await drain();
    steps.after_details = sessionStorageStub.dump();
    clickTab("settings");
    await drain();
    steps.after_tab = sessionStorageStub.dump();
    // Open the diagnostics dialogs exactly like a user click.
    const detail = elements["detail"];
    const diagButtons = detail.querySelectorAll("[data-dialog-open]");
    for (let i = 0; i < diagButtons.length; i++) {
      diagButtons[i].dispatch("click", { target: diagButtons[i] });
    }
    // P1.5 layout: fleet rates is a modal dialog — clicking the header
    // button opens it and persists the open state like any disclosure.
    const ratesBtn = elements["fleet-rates-btn"];
    ratesBtn.dispatch("click", { target: ratesBtn });
    steps.after_disclosures = sessionStorageStub.dump();
    clickOverview();
    await drain();
    steps.after_overview = sessionStorageStub.dump();
    // Sign out clears the tab's navigation state (P1.5 layout: Sign out is
    // a POST form — security review, 24 December 2026 — and the page clears
    // on the form's submit event before the native navigation).
    const signOut = documentStub.querySelector('form[action="/admin/logout"]');
    if (signOut) { signOut.dispatch("submit", {}); }
    steps.after_signout = sessionStorageStub.dump();
    navOut = { steps: steps, console_errors: consoleErrors.slice() };
  } else if (scenario === "admin-self-paced" || scenario === "public-self-paced") {
    // R3: the page's own first tick is already in flight (slow). Let it
    // settle, then fire four more slow cycles — every one must render.
    const rates = [11.5, 12.5, 13.5, 14.5, 15.5];
    await advance(latency); await drain();
    const rendered =
      [snapshot().metrics.indexOf(String(rates[0])) >= 0];
    for (let i = 1; i < 5; i++) {
      await fireTick();               // fires the ONE pending cycle timer
      await advance(latency);         // the response arrives
      await drain();
      rendered.push(snapshot().metrics.indexOf(String(rates[i])) >= 0);
    }
    paceOut = {
      rendered_each_cycle: rendered,
      set_interval_calls: intervalCalls,      // self-paced: none registered
      pending_timers: pendingTimers(),        // exactly one scheduled cycle
      console_errors: consoleErrors.slice(),
    };
  } else if (scenario === "admin-retry-after" || scenario === "public-retry-after") {
    // R3: cycle 1 rendered; cycle 2 gets a 429 with Retry-After — the loop
    // must wait the requested backoff before the next cycle.
    await drain();
    await fireTick(); await drain();
    retryOut = {
      backoff_pending: pendingTimers(),       // [2000] / [3000] — as asked
      meta: elements["meta"].textContent,
    };
    await advance(retryOut.backoff_pending[0] || 0); await drain();
    retryOut.recovered_meta = elements["meta"].textContent;
    if (scenario === "public-retry-after") {
      retryOut.recovered_rates =
        elements["rates-body"].innerHTML.indexOf("99.5") >= 0;
    }
    retryOut.console_errors = consoleErrors.slice();
  } else if (scenario === "admin-hung") {
    // R3: cycle 1 hangs; the deadline bounds it (classified "timed out"),
    // the loop keeps running (one scheduled cycle) and then recovers.
    await advance(10000); await drain();
    hungOut = {
      timed_out_meta: elements["meta"].textContent,
      pending_timers: pendingTimers(),        // [1000] — loop never stalls
      console_errors: consoleErrors.slice(),
    };
    await advance(1000); await drain();       // the next cycle recovers
    hungOut.recovered_meta = elements["meta"].textContent;
    hungOut.console_errors_after = consoleErrors.slice();
  } else if (scenario === "admin-page-exit") {
    // R3: cycle 1 hangs; page exit clears every timer and cancels the
    // in-flight request; a bfcache restore resumes exactly one loop.
    await drain();
    const signals = allSignals.slice();
    windowStub.dispatchWindow("pagehide", {});
    await drain();
    pageOut = {
      pending_timers_after_hide: pendingTimers(),   // [] — every timer cleared
      in_flight_aborted: signals.some((s) => s.aborted),
      console_errors: consoleErrors.slice(),
    };
    windowStub.dispatchWindow("pageshow", { persisted: true });
    await drain();
    pageOut.resumed_pending = pendingTimers();      // [1000] — one loop resumes
    pageOut.console_errors_after_resume = consoleErrors.slice();
  }

  const out = snapshot();
  if (pre !== null) { out.pre = pre; }
  if (quotedName !== null) { out.queried = quotedName; }
  if (silentOut !== null) { out.silent = silentOut; }
  if (isoOut !== null) { out.iso = isoOut; }
  if (kindsOut !== null) { out.kinds = kindsOut; }
  if (readOut !== null) { out.reading = readOut; }
  if (parityOut !== null) { out.parity = parityOut; }
  if (reqOut !== null) { out.req = reqOut; }
  if (navOut !== null) { out.nav = navOut; }
  if (modalOut !== null) { out.modal = modalOut; }
  if (themeOut !== null) { out.theme_out = themeOut; }
  if (settingsOut !== null) { out.settings_modal = settingsOut; }
  if (toggleOut !== null) { out.toggle = toggleOut; }
  if (pubSettings !== null) { out.pub_settings = pubSettings; }
  if (offlineOut !== null) { out.offline = offlineOut; }
  if (paceOut !== null) { out.pace = paceOut; }
  if (retryOut !== null) { out.retry = retryOut; }
  if (hungOut !== null) { out.hung = hungOut; }
  if (pageOut !== null) { out.page = pageOut; }
  if (skelOut !== null) { out.skeleton = skelOut; }
  if (writesOut !== null) { out.writes = writesOut; }
  if (controlsOut !== null) { out.controls = controlsOut; }
  // R3: the self-paced loop registers NO setInterval and always leaves
  // exactly one scheduled cycle (no duplicate loops).
  out.set_interval_calls = intervalCalls;
  out.pending_timers = pendingTimers();
  process.stdout.write(JSON.stringify(out));
})().catch((err) => {
  console.error(String(err && err.stack || err));
  process.exitCode = 1;
});
