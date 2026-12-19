// Exercise the real content script with an unresponsive extension worker.
const vm = require('node:vm');
const fs = require('node:fs');
const assert = require('node:assert/strict');
const nodes = new Map(), timers = new Map();
let timerId = 0, messageListener;
let response = null;
let links = [], selectedLinks = new Set(), selectedText = '', collapsed = false, videos = [], sent = [];
const docEvents = {}; let under = [];
function node() {
  return { style: {}, hidden: true, innerHTML: '', value: '',
    addEventListener(type, fn) { this[type] = fn; },
    getBoundingClientRect: () => ({ bottom: 0, left: 0 }),
    querySelector: () => null, focus() {} };
}
const root = { querySelector: key => {
  if (!nodes.has(key)) nodes.set(key, node());
  return nodes.get(key);
} };
const host = { attachShadow: () => root };
const context = vm.createContext({
  window: { top: null, getSelection: () => ({ isCollapsed: collapsed,
    containsNode: link => selectedLinks.has(link), toString: () => selectedText }) },
  chrome: { runtime: { getURL: s => s,
    sendMessage: msg => { sent.push(msg); return response ? Promise.resolve(response) : new Promise(() => {}); }, onMessage: { addListener(fn) { messageListener = fn; } } } },
  document: { createElement: () => host, readyState: 'loading', body: null, baseURI: 'https://www.youtube.com/watch?v=test',
    visibilityState: 'visible', fullscreenElement: null, elementsFromPoint: () => under,
    addEventListener(type, fn) { (docEvents[type] ||= []).push(fn); },
    querySelectorAll: selector => selector === 'a[href], area[href]' ? links : selector === 'video' ? videos : [],
    documentElement: { appendChild() {} } },
  location: { href: 'https://www.youtube.com/watch?v=test', protocol: 'https:' },
  performance: { getEntriesByType: () => [] },
  MutationObserver: class { observe() {} }, addEventListener() {},
  innerWidth: 1920, innerHeight: 1080, URL,
  setTimeout(fn, ms) { const id = ++timerId; timers.set(id, { fn, ms }); return id; },
  clearTimeout(id) { timers.delete(id); },
});
vm.runInContext(fs.readFileSync('extension/button.js', 'utf8'), context);
(async () => {
  const pending = nodes.get('.main').click({ preventDefault() {}, stopPropagation() {} });
  const menu = nodes.get('.menu');
  assert.match(menu.innerHTML, /Finding available qualities/);
  const deadline = [...timers.values()].find(t => t.ms === 50000);
  assert.ok(deadline, 'menu must have a deadline even if messaging never resolves');
  deadline.fn();
  await pending;
  assert.match(menu.innerHTML, /did not return qualities within 50 seconds/);
  assert.doesNotMatch(menu.innerHTML, /Finding available qualities/);
  console.log('Content script stalled-worker regression passed');
  await nodes.get('.main').click({ preventDefault() {}, stopPropagation() {} });
  response = { ok: true, title: 'Video', items: [
    { label: '720p', size: 1048576 },
    { label: '360p', size: 2097152, size_approx: true },
    { label: 'Unknown' },
  ] };
  await nodes.get('.main').click({ preventDefault() {}, stopPropagation() {} });
  await new Promise(resolve => setImmediate(resolve));
  assert.match(menu.innerHTML, /1\.00 MB/);
  assert.match(menu.innerHTML, /≈ 2\.00 MB/);
  assert.match(menu.innerHTML, /Size unknown/);
  console.log('Quality menu exact/estimated/unknown size rendering passed');
  const extract = selected => {
    let result;
    messageListener({ type: 'extractLinks', selected }, {}, value => { result = Array.from(value); });
    return result;
  };
  links = [
    { href: 'https://files.test/a.zip#one' }, { href: 'https://files.test/a.zip#two' },
    { href: 'javascript:alert(1)' }, { href: 'mailto:user@example.com' },
    { href: '/b.pdf' }, { href: 'https://other.test/c.zip' },
  ];
  assert.deepEqual(extract(false), ['https://files.test/a.zip', 'https://www.youtube.com/b.pdf', 'https://other.test/c.zip']);
  selectedLinks.add(links[5]);
  selectedText = 'Get https://files.test/text.zip';
  assert.deepEqual(extract(true), ['https://other.test/c.zip', 'https://files.test/text.zip']);
  collapsed = true;
  assert.deepEqual(extract(true), []);
  links = Array.from({ length: 505 }, (_, i) => ({ href: `https://files.test/${i}.zip` }));
  assert.equal(extract(false).length, 500);
  console.log('4 page/selection link-collection scenarios passed');
  // a big visible video starts the quality lookup by itself (once per address); small or off-screen ones do not
  const timer = ms => [...timers.values()].find(t => t.ms === ms);
  const lookups = () => sent.filter(m => m.type === 'formats' && m.prefetch).length;
  const small = { currentSrc: '', getBoundingClientRect: () => ({ width: 300, height: 169, top: 50, bottom: 219 }) };
  const big = { currentSrc: '', getBoundingClientRect: () => ({ width: 800, height: 450, top: 50, bottom: 500 }) };
  const before = lookups();
  videos = [big];
  timer(1500).fn();
  assert.equal(lookups(), before, 'a video inside a frame (window is not the top page) must not start a lookup');
  context.window.top = context.window;
  videos = [small];
  timer(1500).fn();
  assert.equal(lookups(), before, 'a small video (an ad, a thumbnail) must not start a lookup');
  videos = [big];
  timer(1500).fn();
  assert.equal(lookups(), before + 1, 'a big visible video starts the lookup on its own');
  timer(5000).fn();
  assert.equal(lookups(), before + 1, 'the same address is not looked up twice');
  console.log('3 early-lookup scenarios passed');
  // full screen: no button or menu over the video; back after leaving full screen
  const fire = (type, event = {}) => (docEvents[type] || []).forEach(fn => fn(event));
  const player = { tagName: 'VIDEO', offsetWidth: 800, offsetHeight: 450, isConnected: true, currentSrc: '',
    getBoundingClientRect: () => ({ top: 50, right: 850, left: 50, bottom: 500, width: 800, height: 450 }) };
  const bar = nodes.get('.bar');
  under = [player];
  assert.equal(menu.hidden, false, 'the quality menu from the steps above is still open');
  context.document.fullscreenElement = {};
  fire('fullscreenchange');
  assert.equal(menu.hidden, true, 'entering full screen closes an open quality menu');
  assert.equal(bar.style.display, 'none', 'entering full screen hides the button');
  fire('pointermove', { clientX: 400, clientY: 200 });
  assert.equal(bar.style.display, 'none', 'moving the mouse in full screen does not bring it back');
  context.document.fullscreenElement = null;
  fire('fullscreenchange');
  fire('pointermove', { clientX: 400, clientY: 200 });
  assert.equal(bar.style.display, 'flex', 'after full screen the button works again');
  console.log('3 full-screen scenarios passed');
})().catch(e => { console.error(e); process.exitCode = 1; });
