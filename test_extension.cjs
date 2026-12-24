// Run with node test_extension.cjs. No browser, playback, or network required.
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const event = () => ({ addListener() {} });
let calls = 0, available = true, fail = false, timeout = false, body, cookieStall = false, cookieReads = 0;
let launcherKey = 'key-1', serverKey = 'key-1', launcherAsks = 0, sentKeys = [];
const chrome = {
  action: { onClicked: event(), setBadgeText() {}, setBadgeBackgroundColor() {} },
  webRequest: { onHeadersReceived: event(), onBeforeRequest: event(), onBeforeSendHeaders: event() },
  tabs: { onUpdated: event(), onRemoved: event(), sendMessage: async () => [] },
  runtime: { onMessage: event(), onInstalled: event(), sendNativeMessage: async () => { launcherAsks++; return { token: launcherKey }; } },
  downloads: { onCreated: event() }, contextMenus: { onClicked: event() },
  cookies: { getAll: async () => { cookieReads++; return cookieStall ? new Promise(() => {}) : []; } }, storage: {},
};
const context = vm.createContext({ chrome, URL, URLSearchParams, TextEncoder, Uint8Array, crypto,
  navigator: { userAgent: 'test' }, setTimeout, console, AbortSignal,
  fetch: async (url, options) => {
    if (url.endsWith('/power')) return { ok: available };
    if (url.includes('/hello?n=')) return { ok: true, json: async () => ({ proof: require('node:crypto')
      .createHmac('sha256', serverKey).update('fastdl-server:' + url.split('n=')[1]).digest('hex') }) };
    sentKeys.push(options.headers['X-FastDL']);
    calls++;
    if (url.endsWith('/formats')) assert.equal(options.signal instanceof AbortSignal, true, 'quality requests have a deadline');
    if (timeout) throw Object.assign(new Error('timed out'), { name: 'TimeoutError' });
    body = JSON.parse(options.body);
    await new Promise(resolve => setTimeout(resolve, 5));
    return { ok: true, json: async () => fail ? { error: 'temporary error', items: [] } :
      { items: [{ format: '22', label: '720p' }] } };
  },
});
vm.runInContext(fs.readFileSync('extension/background.js', 'utf8') +
  '\nglobalThis.handlers = HANDLERS;', context);
(async () => {
  const tab = { id: 1, title: 'Video' };
  const request = { pageUrl: 'https://www.youtube.com/watch?v=first', pageStreams: [] };
  available = false;
  assert.equal(await context.handlers.formats({ ...request, prefetch: true }, tab), false);
  assert.equal(calls, 0, 'hover must not start a closed app');
  available = true;
  cookieStall = true;
  const [a, b] = await Promise.race([Promise.all([
    context.handlers.formats({ ...request, prefetch: true }, tab),
    context.handlers.formats(request, tab),
  ]), new Promise((_, reject) => setTimeout(() => reject(new Error('Public YouTube qualities blocked on cookie lookup')), 200))]);
  cookieStall = false;
  assert.equal(cookieReads, 0, 'public YouTube quality lookup must not wait for account cookies');
  assert.equal(calls, 1, 'hover and click share the same extraction');
  assert.equal(a.items[0].format, b.items[0].format);
  assert.equal(body.streams.length, 0, 'YouTube lookup works before playback');
  await context.handlers.formats(request, tab);
  assert.equal(calls, 1, 'reopening uses the cached result');
  await context.handlers.formats({ ...request, src: 'blob:playing',
    pageStreams: [{ url: 'https://cdn.example/new-chunk.mp4' }] }, tab);
  assert.equal(calls, 1, 'YouTube playback changes must not invalidate page qualities');
  const next = { ...request, pageUrl: 'https://www.youtube.com/watch?v=second' };
  fail = true;
  await context.handlers.formats(next, tab);
  assert.equal(cookieReads, 1, 'extraction errors retry with account cookies for restricted videos');
  fail = false;
  await context.handlers.formats(next, tab);
  assert.equal(calls, 4, 'new videos and retries after extraction errors get fresh results');
  timeout = true;
  const stalled = { ...request, pageUrl: 'https://www.youtube.com/watch?v=stalled' };
  const result = await context.handlers.formats(stalled, tab);
  assert.match(result.error, /timed out/);
  timeout = false;
  const retry = await context.handlers.formats(stalled, tab);
  assert.equal(retry.items[0].format, '22', 'a timeout must allow a fresh retry');
  console.log('10 extension regression scenarios passed');
  const direct = { url: 'https://cdn.example/file.mp4', manifest: false };
  await context.handlers.download({ ...request, item: direct, filename: 'video.mp4' }, tab);
  assert.equal(body.url, direct.url);
  assert.equal(body.kind, 'file');
  assert.equal(body.referer, request.pageUrl);
  await context.handlers.download({ ...request, item: { url: 'https://cdn.example/master.m3u8', manifest: true } }, tab);
  assert.equal(body.kind, 'video');
  assert.equal(body.url, 'https://cdn.example/master.m3u8');
  await context.handlers.downloadAll({ ...request, title: 'Video', items: [{ ...direct, ext: 'mp4', label: 'Detected video stream' }] }, tab);
  assert.equal(body.url, direct.url);
  assert.equal(body.kind, 'file');
  await context.handlers.download({ ...request, format: '22' }, tab);
  assert.equal(body.url, request.pageUrl);
  assert.equal(body.kind, 'page');
  assert.equal(body.format, '22');
  console.log('4 detected-stream and normal-download routing scenarios passed');
  assert.equal(launcherAsks, 1, 'the key is fetched from the launcher once and then kept');
  assert.ok(sentKeys.length > 3 && sentKeys.every(k => k === 'key-1'), 'every request carries the launcher key');
  launcherKey = serverKey = 'key-2'; sentKeys = [];
  await context.handlers.download({ ...request, format: '22' }, tab);
  assert.deepEqual(sentKeys, ['key-2'], 'FastDL made a new key: fetched from the launcher, the old one is not sent');
  assert.equal(launcherAsks, 2);
  serverKey = 'someone-else'; sentKeys = []; body = null;
  await assert.rejects(context.handlers.download({ ...request, format: '22' }, tab), /Another program/);
  assert.deepEqual([sentKeys, body], [[], null], 'a program that only took the port gets no key, no cookies, no link');
  assert.equal(launcherAsks, 3, 'and FastDL is not started over and over for it');
  serverKey = 'key-2';
  console.log('3 API key scenarios passed');
  calls = 0;
  const manifest = { url: 'https://cdn.example/master.m3u8', manifest: true };
  const site = { pageUrl: 'https://videos.example/watch/1' };
  await context.handlers.formats({ ...site, pageStreams: [manifest, { url: 'https://cdn.example/seg1.ts', isSegment: true }] }, tab);
  await context.handlers.formats({ ...site, src: 'blob:https://videos.example/abc',
    pageStreams: [manifest, { url: 'https://cdn.example/seg2.ts', isSegment: true }] }, tab);
  assert.equal(calls, 1, 'chunks and blob sources that change while a video plays must not repeat the lookup');
  await context.handlers.formats({ ...site, pageStreams: [manifest, { url: 'https://cdn.example/other.mp4' }] }, tab);
  assert.equal(calls, 2, 'a newly found stream is a new question');
  console.log('2 lookup-reuse scenarios passed');
})().catch(e => { console.error(e); process.exitCode = 1; });
