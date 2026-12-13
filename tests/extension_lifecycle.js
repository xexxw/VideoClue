/* Automated lifecycle & adversarial test for extensions/videoclue-clipper (run via Node / unittest). */
'use strict';

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const extDir = path.resolve(__dirname, '..', 'extensions', 'videoclue-clipper');
const mediaSelectSrc = fs.readFileSync(path.join(extDir, 'media_select.js'), 'utf8');
const bgSrc = fs.readFileSync(path.join(extDir, 'background.js'), 'utf8');
const popupSrc = fs.readFileSync(path.join(extDir, 'popup.js'), 'utf8');
const select = require(path.join(extDir, 'media_select.js'));

// 1. Pure selection, loopback security, and feed-page classification assertions
const ranked = select.rankCandidates([
  { index: 0, tag: 'video', src: 'https://cdn.example/preload120.mp4', paused: true, ended: false, readyState: 4, duration: 120, visible: false, rect: { left: 0, top: 2000, width: 400, height: 700 } },
  { index: 1, tag: 'video', src: 'https://cdn.example/playing30.mp4', paused: false, ended: false, readyState: 4, duration: 30, visible: true, rect: { left: 300, top: 40, width: 400, height: 640 } },
], { width: 1280, height: 720 });
assert.strictEqual(ranked.best.src, 'https://cdn.example/playing30.mp4');
assert.strictEqual(select.normalizeLoopbackEndpoint('http://127.0.0.1:8765/'), 'http://127.0.0.1:8765');
assert.strictEqual(select.normalizeLoopbackEndpoint('https://evil.example:8765'), '');
assert.strictEqual(select.normalizeLoopbackEndpoint('http://127.0.0.1.evil.com:8765'), '');
assert.strictEqual(select.classifyPageUrl('https://www.douyin.com/').isFeedPage, true);
assert.strictEqual(select.classifyPageUrl('https://www.douyin.com/').canonicalUrl, '');
assert.strictEqual(select.classifyPageUrl('https://www.douyin.com/?modal_id=7412345').canonicalUrl, 'https://www.douyin.com/video/7412345');

// 2. Real Service Worker + Popup lifecycle simulation (open -> start pair -> close -> approve -> reopen -> claim)
const localStore = {};
const sessionStore = {};
function makeStorage(backing) {
  return {
    async get(keys) {
      const list = Array.isArray(keys) ? keys : [keys];
      const out = {};
      for (const k of list) if (k in backing) out[k] = backing[k];
      return out;
    },
    async set(obj) { Object.assign(backing, obj); },
    async remove(keys) {
      const list = Array.isArray(keys) ? keys : [keys];
      for (const k of list) delete backing[k];
    },
  };
}

let serverApproved = false;
const mockFetch = async (url, opts = {}) => {
  if (url.endsWith('/api/pairing/status')) {
    return {
      ok: true, status: 200,
      async json() { return { max_upload_mb: 200, asr_engine: 'qwen-mlx', asr_locality: 'local', paired_clients: serverApproved ? 1 : 0 }; },
    };
  }
  if (url.endsWith('/api/pairing/request')) {
    return { ok: true, status: 201, async json() { return { challenge_id: 'ch-123', code: '654321', expires_in: 180 }; } };
  }
  if (url.endsWith('/api/pairing/claim')) {
    const body = JSON.parse(opts.body || '{}');
    assert.strictEqual(body.challenge_id, 'ch-123');
    if (serverApproved) {
      return { ok: true, status: 200, async json() { return { status: 'approved', token: 'tok-live-999', client_id: 'ext-1' }; } };
    }
    return { ok: true, status: 200, async json() { return { status: 'pending' }; } };
  }
  throw new Error('unexpected fetch: ' + url);
};

let bgOnMessage = null;
const bgCtx = vm.createContext({
  console, URL, Date, Math, Number, String, Boolean, Object, Array, Promise, JSON, Error, TypeError,
  setInterval: () => 1, clearInterval: () => {},
  fetch: mockFetch,
  AbortController,
  Blob,
  importScripts: (file) => vm.runInContext(fs.readFileSync(path.join(extDir, file), 'utf8'), bgCtx),
  chrome: {
    storage: { local: makeStorage(localStore), session: makeStorage(sessionStore) },
    runtime: {
      onMessage: { addListener: (fn) => { bgOnMessage = fn; } },
      sendMessage: async () => ({ ok: true }),
      getURL: (p) => 'chrome-extension://test/' + p,
    },
  },
});
vm.runInContext(bgSrc, bgCtx);

function sendToSw(msg) {
  return new Promise((resolve) => { bgOnMessage(msg, {}, resolve); });
}

function createPopupInstance(getCandidates) {
  const els = {};
  const makeEl = (id) => {
    const listeners = {};
    const el = {
      id, value: id === 'endpoint' ? 'http://127.0.0.1:8765' : '', textContent: '', innerHTML: '',
      disabled: false, className: '',
      classList: { add() {}, remove() {}, toggle() {} },
      addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
      async trigger(ev, arg) { for (const fn of (listeners[ev] || [])) await fn(arg || { target: el }); },
    };
    return el;
  };
  for (const id of [
    'endpoint', 'saveEndpoint', 'connBadge', 'asrBadge', 'pairingBox', 'reprobeBtn', 'pageTitle', 'pageMeta',
    'feedWarn', 'candidateWrap', 'candidateSelect', 'fastImportBtn', 'cancelFastBtn', 'startCaptureBtn',
    'captureControls', 'stopCaptureBtn', 'cancelCaptureBtn', 'statusBox', 'jobActions', 'cancelJobBtn', 'openWebBtn',
    'startPairBtn', 'unpairBtn', 'openPairWebBtn', 'checkPairNowBtn', 'pairCountdown',
  ]) els[id] = makeEl(id);

  const sentFastImports = [];
  const pCtx = vm.createContext({
    console, URL, Date, Math, Number, String, Boolean, Object, Array, Promise, JSON, Error, TypeError,
    setInterval: () => 1, clearInterval: () => {},
    fetch: mockFetch,
    encodeURIComponent,
    document: { getElementById: (id) => els[id] },
    window: {},
    chrome: {
      storage: { local: makeStorage(localStore), session: makeStorage(sessionStore) },
      tabs: {
        query: async () => [{ id: 1, url: 'https://www.douyin.com/video/7412345', title: '测试视频' }],
        create: () => {},
      },
      scripting: {
        executeScript: async () => [{
          result: {
            url: 'https://www.douyin.com/video/7412345',
            title: '测试视频',
            author: '',
            viewport: { width: 1280, height: 720 },
            candidates: getCandidates(),
          },
        }],
      },
      runtime: {
        onMessage: { addListener: () => {} },
        sendMessage: async (msg) => {
          if (msg.type === 'START_FAST_IMPORT') {
            sentFastImports.push(msg);
            return { ok: true, state: { phase: 'downloading', mode: 'fast_import', message: 'started' } };
          }
          return sendToSw(msg);
        },
      },
    },
  });
  pCtx.window = pCtx;
  vm.runInContext(mediaSelectSrc, pCtx);
  vm.runInContext(popupSrc, pCtx);
  return { els, sentFastImports };
}

(async () => {
  let currentCandidates = [
    { index: 0, tag: 'video', src: 'https://cdn.example/playing30.mp4', paused: false, ended: false, readyState: 4, duration: 30, visible: true, rect: { left: 300, top: 40, width: 400, height: 640 } },
    { index: 1, tag: 'video', src: 'https://cdn.example/preload120.mp4', paused: true, ended: false, readyState: 4, duration: 120, visible: true, rect: { left: 0, top: 0, width: 100, height: 100 } },
  ];

  // Start pairing in Popup #1, destroy Popup #1, approve on server, reopen Popup #2 -> claims token
  let p1 = createPopupInstance(() => currentCandidates);
  await new Promise((r) => setTimeout(r, 30));
  await p1.els.startPairBtn.trigger('click');
  assert.strictEqual(localStore.vcPendingPairing.code, '654321');
  p1 = null;
  serverApproved = true;

  const p2 = createPopupInstance(() => currentCandidates);
  await new Promise((r) => setTimeout(r, 30));
  assert.strictEqual(localStore.vcToken, 'tok-live-999');
  assert.strictEqual(localStore.vcPendingPairing, undefined);

  // Manual selection of 120s video survives re-probe on Fast Import
  p2.els.candidateSelect.value = '1';
  await p2.els.candidateSelect.trigger('change', { target: p2.els.candidateSelect });
  await p2.els.fastImportBtn.trigger('click');
  assert.strictEqual(p2.sentFastImports.length, 1);
  assert.strictEqual(p2.sentFastImports[0].mediaSrc, 'https://cdn.example/preload120.mp4');

  // If manually chosen video disappears, abort rather than silently falling back to 30s video
  currentCandidates = [currentCandidates[0]];
  await p2.els.fastImportBtn.trigger('click');
  assert.strictEqual(p2.sentFastImports.length, 1);
  assert.ok(p2.els.statusBox.textContent.includes('已不在当前页面'));
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
