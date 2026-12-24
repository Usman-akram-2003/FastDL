// Exercise the actual browser-event handlers without a browser or network.
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const event = () => ({ addListener(fn) { this.listener = fn; } });
let operations = [], requests = [], accept = true, extraction;
let serverKey = 'key';
const options = { ask_browser: true, skip_smaller_mb: 1, skip_types: 'jpg png' };
const chrome = {
  action: { onClicked: event(), setBadgeText() {}, setBadgeBackgroundColor() {} },
  webRequest: { onHeadersReceived: event(), onBeforeRequest: event(), onBeforeSendHeaders: event() },
  tabs: { onUpdated: event(), onRemoved: event(), sendMessage: async (tabId, message, options) => {
    extraction = { tabId, message, options };
    return ['https://files.example/a.zip'];
  } },
  runtime: { onMessage: event(), onInstalled: event(), sendNativeMessage: async () => ({ token: 'key' }) },
  downloads: { onCreated: event(),
    pause: async id => operations.push(['pause', id]),
    cancel: async id => operations.push(['cancel', id]),
    erase: async query => operations.push(['erase', query.id]),
    resume: async id => operations.push(['resume', id]) },
  contextMenus: { onClicked: event(), create() {} },
  cookies: { getAll: async () => [] }, storage: {},
};
const context = vm.createContext({ chrome, URL, URLSearchParams, TextEncoder, Uint8Array, crypto,
  navigator: { userAgent: 'test' }, setTimeout: () => 0, console, AbortSignal,
  fetch: async (url, request) => {
    if (url.includes('/hello?n=')) return { ok: true, json: async () => ({ proof: require('node:crypto')
      .createHmac('sha256', serverKey).update('fastdl-server:' + url.split('n=')[1]).digest('hex') }) };
    if (url.endsWith('/settings')) return { ok: true, json: async () => options };
    requests.push({ url, body: JSON.parse(request.body) });
    return { ok: accept, json: async () => accept ? { window: true, ok: true } : { error: 'declined' } };
  },
});
vm.runInContext(fs.readFileSync('extension/background.js', 'utf8'), context);
const item = { id: 10, url: 'https://files.example/a.zip', filename: 'a.zip',
  state: 'in_progress', totalBytes: 3_000_000, referrer: 'https://files.example/' };
async function download(overrides = {}) {
  operations = []; requests = [];
  await chrome.downloads.onCreated.listener({ ...item, ...overrides });
}
(async () => {
  await download();
  assert.deepEqual(operations, [['pause', 10], ['cancel', 10], ['erase', 10]]);
  assert.ok(requests[0].url.endsWith('/dialog'));
  accept = false;
  await download();
  assert.deepEqual(operations, [['pause', 10], ['resume', 10]], 'declined handoff resumes the browser');
  accept = true; options.ask_browser = false;
  await download();
  assert.ok(requests[0].url.endsWith('/downloads'));
  assert.equal(operations[1][0], 'cancel');
  assert.equal(requests[0].body.source, undefined, 'no redirect, no source');
  await download({ url: 'https://site.example/get?id=1', finalUrl: 'https://cdn.example/a.zip?sig=x' });
  assert.equal(requests[0].body.source, 'https://site.example/get?id=1', 'the redirecting address, to renew an expired link');
  await download({ filename: 'image.jpg' });
  assert.deepEqual(operations, [], 'excluded file types stay in the browser');
  await download({ totalBytes: 100 });
  assert.deepEqual(operations, [], 'small files stay in the browser');
  console.log('5 browser-download handoff scenarios passed');
  for (const id of ['page-links', 'selected-links']) {
    operations = []; requests = [];
    await chrome.contextMenus.onClicked.listener({ menuItemId: id, frameId: 3 }, { id: 9, url: 'https://files.example' });
    assert.ok(requests[0].url.endsWith('/batch'));
    assert.deepEqual(requests[0].body.urls, ['https://files.example/a.zip']);
    assert.equal(extraction.message.selected, id === 'selected-links');
    assert.equal(extraction.options.frameId, 3, 'collect links from the clicked frame');
    assert.deepEqual(operations, [], 'batch links are reviewed rather than downloaded immediately');
  }
  console.log('2 browser batch-menu handoff scenarios passed');

  // Chrome, Edge, Brave: the decision comes before the browser names the file, so no Save As window or download
  // bubble shows for a file FastDL takes.
  const chromium = { ...chrome, downloads: { ...chrome.downloads, onCreated: event(), onDeterminingFilename: event() } };
  vm.runInContext(fs.readFileSync('extension/background.js', 'utf8'), vm.createContext({ ...context, chrome: chromium }));
  assert.equal(chromium.downloads.onCreated.listener, undefined, 'one handler only');
  options.ask_browser = true;
  async function early(overrides = {}) {
    operations = []; requests = [];
    let suggested = 0;
    assert.equal(chromium.downloads.onDeterminingFilename.listener({ ...item, ...overrides }, () => suggested++), true);
    await new Promise(r => setTimeout(r, 60)); // the port's owner is checked first (crypto runs on another thread)
    return suggested;
  }
  accept = true;
  assert.equal(await early(), 0, 'taken: the browser never gets a name, so it shows nothing');
  assert.deepEqual(operations, [['cancel', 10], ['erase', 10]]);
  accept = false;
  assert.equal(await early(), 1, 'declined: the browser carries on with its own name');
  assert.deepEqual(operations, [], 'nothing paused, nothing to resume');
  accept = true; serverKey = 'someone-else';
  assert.equal(await early(), 1, 'another program on the port: the browser keeps the download');
  assert.deepEqual([operations, requests], [[], []]);
  serverKey = 'key';
  assert.equal(await early({ filename: 'image.jpg' }), 1, 'left to the browser by type');
  assert.equal(requests.length, 0);
  console.log('4 early (before Save As) handoff scenarios passed');
})().catch(e => { console.error(e); process.exitCode = 1; });
