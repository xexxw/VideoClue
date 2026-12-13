/* VideoClue Clipper Service Worker:
 * Owns persistent pairing, background fast import, and persistent tab audio capture across popup close/reopen. */
'use strict';

importScripts('media_select.js');

const DEFAULT_STATE = {
  phase: 'idle', // idle | downloading | recording | uploading | processing | cancelling | done | error | cancelled
  mode: '', // fast_import | tab_capture
  tabId: null,
  startedAt: 0,
  elapsedSec: 0,
  bytesBuffered: 0,
  title: '',
  sourceUrl: '',
  platform: 'web',
  expectedDuration: 0,
  clipStart: 0,
  jobId: '',
  endpoint: 'http://127.0.0.1:8765',
  message: '',
  error: '',
};

let runtimeState = { ...DEFAULT_STATE };
let pairingPollTimer = null;
let fastAbort = null;

async function saveState(patch) {
  runtimeState = { ...runtimeState, ...patch };
  try {
    await chrome.storage.session.set({ vcRuntimeState: runtimeState });
  } catch (_) { /* ignore if session storage unavailable */ }
  chrome.runtime.sendMessage({ type: 'STATE_UPDATED', state: runtimeState }).catch(() => {});
  return runtimeState;
}

async function loadState() {
  try {
    const stored = await chrome.storage.session.get('vcRuntimeState');
    if (stored && stored.vcRuntimeState) {
      runtimeState = { ...DEFAULT_STATE, ...stored.vcRuntimeState };
    }
  } catch (_) { /* ignore */ }
  return runtimeState;
}

/* ---- Persistent pairing lifecycle (survives Popup close and SW restart) ---- */

function stopPairingPoll() {
  if (pairingPollTimer) {
    clearInterval(pairingPollTimer);
    pairingPollTimer = null;
  }
}

async function getPairingSnapshot() {
  const stored = await chrome.storage.local.get(['vcToken', 'vcClientId', 'vcPendingPairing']);
  let pending = stored.vcPendingPairing || null;
  if (pending && Date.now() > Number(pending.expiresAt || 0)) {
    pending = null;
    await chrome.storage.local.remove('vcPendingPairing');
  }
  return {
    token: stored.vcToken || '',
    clientId: stored.vcClientId || '',
    pending,
  };
}

async function claimPendingOnce() {
  const snap = await getPairingSnapshot();
  if (snap.token || !snap.pending) {
    stopPairingPoll();
    return snap;
  }
  const pending = snap.pending;
  const ep = VideoClueSelect.normalizeLoopbackEndpoint(pending.endpoint);
  if (!ep) {
    await chrome.storage.local.remove('vcPendingPairing');
    stopPairingPoll();
    return { token: '', clientId: '', pending: null };
  }
  try {
    const res = await fetch(`${ep}/api/pairing/claim`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ challenge_id: pending.challengeId }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 404) {
      await chrome.storage.local.remove('vcPendingPairing');
      stopPairingPoll();
      const updated = { token: '', clientId: '', pending: null, expired: true };
      chrome.runtime.sendMessage({ type: 'PAIRING_UPDATED', pairing: updated }).catch(() => {});
      return updated;
    }
    if (data.status === 'approved' && data.token) {
      await chrome.storage.local.set({
        vcToken: data.token,
        vcClientId: data.client_id || '',
      });
      await chrome.storage.local.remove('vcPendingPairing');
      stopPairingPoll();
      const updated = { token: data.token, clientId: data.client_id || '', pending: null, justApproved: true };
      chrome.runtime.sendMessage({ type: 'PAIRING_UPDATED', pairing: updated }).catch(() => {});
      return updated;
    }
  } catch (_) { /* server temporarily unreachable; keep pending until expiry */ }
  return snap;
}

function ensurePairingPoll() {
  stopPairingPoll();
  pairingPollTimer = setInterval(() => {
    claimPendingOnce().catch(() => {});
  }, 1500);
}

async function handleStartPairing(msg) {
  const endpoint = VideoClueSelect.normalizeLoopbackEndpoint(msg.endpoint);
  if (!endpoint) throw new Error('仅允许连接本机地址（127.0.0.1 或 localhost）');
  const res = await fetch(`${endpoint}/api/pairing/request`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ client_name: msg.clientName || 'VideoClue Clipper' }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error?.message || `HTTP ${res.status}`);
  const ttlSec = Number(data.expires_in || data.expires_in_seconds || 180);
  const pending = {
    challengeId: data.challenge_id,
    code: data.code,
    endpoint,
    expiresAt: Date.now() + ttlSec * 1000,
  };
  await chrome.storage.local.set({ vcPendingPairing: pending });
  ensurePairingPoll();
  const snap = { token: '', clientId: '', pending };
  chrome.runtime.sendMessage({ type: 'PAIRING_UPDATED', pairing: snap }).catch(() => {});
  return snap;
}

async function handleCheckPairing() {
  const snap = await claimPendingOnce();
  if (!snap.token && snap.pending) ensurePairingPoll();
  return snap;
}

async function handleClearPairing() {
  stopPairingPoll();
  await chrome.storage.local.remove(['vcToken', 'vcClientId', 'vcPendingPairing']);
  const snap = { token: '', clientId: '', pending: null };
  chrome.runtime.sendMessage({ type: 'PAIRING_UPDATED', pairing: snap }).catch(() => {});
  return snap;
}

/* ---- Background Fast Import (survives Popup close, zero Base64, bounded stream) ---- */

function guessExtFromUrlAndType(url, contentType) {
  const ctype = (contentType || '').split(';')[0].trim().toLowerCase();
  const map = {
    'video/mp4': '.mp4', 'audio/mp4': '.m4a', 'audio/webm': '.webm', 'video/webm': '.webm',
    'audio/mpeg': '.mp3', 'audio/wav': '.wav', 'audio/x-wav': '.wav', 'audio/ogg': '.ogg',
    'audio/aac': '.aac', 'video/quicktime': '.mov',
  };
  if (map[ctype]) return map[ctype];
  const m = /\.(mp4|m4a|webm|mp3|wav|ogg|opus|aac|mov|mkv)(?:$|[?#])/i.exec(url || '');
  return m ? '.' + m[1].toLowerCase() : '.mp4';
}

async function runFastImport(msg) {
  const endpoint = VideoClueSelect.normalizeLoopbackEndpoint(msg.endpoint);
  if (!endpoint) throw new Error('仅允许连接本机地址（127.0.0.1 或 localhost）');
  if (!msg.token) throw new Error('请先完成与本机 VideoClue 的配对授权');
  if (!/^https?:\/\//i.test(msg.mediaSrc || '')) {
    throw new Error('当前视频无直接可拉取的 HTTP 媒体地址（如 blob/MSE），请改用「录制当前标签页音频（播完后转写）」');
  }

  const maxUploadMb = Math.max(10, Number(msg.maxUploadMb) || 200);
  const maxBytes = maxUploadMb * 1024 * 1024;
  if (fastAbort) {
    try { fastAbort.abort(); } catch (_) {}
  }
  const ctrl = new AbortController();
  fastAbort = ctrl;

  await saveState({
    ...DEFAULT_STATE,
    phase: 'downloading',
    mode: 'fast_import',
    endpoint,
    title: msg.title || '',
    sourceUrl: msg.sourceUrl || '',
    platform: msg.platform || 'web',
    expectedDuration: Number(msg.expectedDuration) || 0,
    message: '正在预检媒体大小…',
  });

  try {
    try {
      const headRes = await fetch(msg.mediaSrc, { method: 'HEAD', signal: ctrl.signal });
      const cl = Number(headRes.headers.get('Content-Length') || 0);
      if (cl > maxBytes) {
        throw new Error(`媒体大小 ${(cl / (1024 * 1024)).toFixed(1)} MB 超过上限 ${maxUploadMb} MB，建议改用音频录制`);
      }
    } catch (e) {
      if (e.name === 'AbortError' || /超过上限/.test(e.message)) throw e;
    }

    await saveState({ phase: 'downloading', message: '正在后台拉取直链媒体（可关闭弹窗）…' });
    const mediaRes = await fetch(msg.mediaSrc, { signal: ctrl.signal });
    if (!mediaRes.ok) {
      throw new Error(`直链拉取返回 HTTP ${mediaRes.status}（受平台防盗链保护），请改用「录制当前标签页音频（播完后转写）」`);
    }
    const contentType = mediaRes.headers.get('Content-Type') || 'video/mp4';
    const declaredLen = Number(mediaRes.headers.get('Content-Length') || 0);
    if (declaredLen > maxBytes) {
      throw new Error(`媒体大小 ${(declaredLen / (1024 * 1024)).toFixed(1)} MB 超过上限 ${maxUploadMb} MB`);
    }

    const parts = [];
    let received = 0;
    let lastReport = 0;
    if (mediaRes.body && mediaRes.body.getReader) {
      const reader = mediaRes.body.getReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        received += value.byteLength;
        if (received > maxBytes) {
          ctrl.abort();
          throw new Error(`媒体体积超过上限 ${maxUploadMb} MB，已中止下载`);
        }
        parts.push(value);
        const now = Date.now();
        if (now - lastReport > 400) {
          lastReport = now;
          await saveState({
            phase: 'downloading',
            bytesBuffered: received,
            message: `正在后台拉取直链媒体（${(received / (1024 * 1024)).toFixed(1)} MB）…`,
          });
        }
      }
    } else {
      const buf = await mediaRes.arrayBuffer();
      if (buf.byteLength > maxBytes) throw new Error(`媒体体积超过上限 ${maxUploadMb} MB`);
      parts.push(buf);
      received = buf.byteLength;
    }

    const blob = new Blob(parts, { type: contentType });
    parts.length = 0;
    await saveState({
      phase: 'uploading',
      bytesBuffered: received,
      message: `正在上传 ${(received / (1024 * 1024)).toFixed(2)} MB 到本机 VideoClue…`,
    });

    const uploadRes = await fetch(`${endpoint}/api/ingest/upload`, {
      method: 'POST',
      signal: ctrl.signal,
      headers: {
        'Content-Type': contentType,
        'X-VideoClue-Token': msg.token,
        'X-Video-Url': encodeURIComponent(msg.sourceUrl || ''),
        'X-Video-Title': encodeURIComponent(msg.title || ''),
        'X-Video-Author': encodeURIComponent(msg.author || ''),
        'X-Video-Platform': msg.platform || 'web',
        'X-Ingest-Method': 'browser_fast_import',
        'X-Media-Ext': guessExtFromUrlAndType(msg.mediaSrc, contentType),
        'X-Expected-Duration': String(Number(msg.expectedDuration) || 0),
        'X-Clip-Start': '0',
      },
      body: blob,
    });
    const data = await uploadRes.json().catch(() => ({}));
    if (uploadRes.status === 401) {
      await handleClearPairing();
      throw new Error('配对凭证已失效或被撤销，请重新配对');
    }
    if (!uploadRes.ok) throw new Error(data.error?.message || `HTTP ${uploadRes.status}`);

    await saveState({
      phase: 'processing',
      jobId: data.job_id || '',
      message: `已提交转写任务（${data.job_id || ''}），等待本机完成…`,
    });
  } catch (err) {
    if (err?.name === 'AbortError') {
      await saveState({ ...DEFAULT_STATE, phase: 'cancelled', message: '已取消快速导入' });
    } else if (err instanceof TypeError) {
      await saveState({
        ...DEFAULT_STATE,
        phase: 'error',
        error: '直链受页面跨域策略限制，请点击下方「录制当前标签页音频（播完后转写）」',
      });
    } else {
      await saveState({ ...DEFAULT_STATE, phase: 'error', error: err?.message || String(err) });
    }
  } finally {
    if (fastAbort === ctrl) fastAbort = null;
  }
}

/* ---- Offscreen Document management for persistent tab audio recording ---- */

async function hasOffscreenDocument() {
  if (chrome.runtime.getContexts) {
    const contexts = await chrome.runtime.getContexts({
      contextTypes: ['OFFSCREEN_DOCUMENT'],
      documentUrls: [chrome.runtime.getURL('offscreen.html')],
    });
    return contexts.length > 0;
  }
  const matched = await clients.matchAll();
  return matched.some((c) => c.url.endsWith('/offscreen.html'));
}

async function ensureOffscreenDocument() {
  if (await hasOffscreenDocument()) return;
  await chrome.offscreen.createDocument({
    url: 'offscreen.html',
    reasons: ['USER_MEDIA', 'AUDIO_PLAYBACK'],
    justification: 'Capture active tab audio for local VideoClue transcription while popup is closed.',
  });
}

async function closeOffscreenDocument() {
  if (await hasOffscreenDocument()) {
    await chrome.offscreen.closeDocument().catch(() => {});
  }
}

async function handleStartCapture(msg) {
  const endpoint = VideoClueSelect.normalizeLoopbackEndpoint(msg.endpoint);
  if (!endpoint) throw new Error('仅允许连接本机地址（127.0.0.1 或 localhost）');
  if (!msg.token) throw new Error('请先完成与本机 VideoClue 的配对授权');
  if (!msg.tabId) throw new Error('未找到当前标签页');

  const streamId = await new Promise((resolve, reject) => {
    chrome.tabCapture.getMediaStreamId({ targetTabId: msg.tabId }, (id) => {
      if (chrome.runtime.lastError || !id) {
        reject(new Error(chrome.runtime.lastError?.message || '无法获取标签页音频流授权'));
      } else {
        resolve(id);
      }
    });
  });

  await ensureOffscreenDocument();
  await saveState({
    ...DEFAULT_STATE,
    phase: 'recording',
    mode: 'tab_capture',
    tabId: msg.tabId,
    startedAt: Date.now(),
    elapsedSec: 0,
    bytesBuffered: 0,
    title: msg.title || '',
    sourceUrl: msg.sourceUrl || '',
    platform: msg.platform || 'web',
    expectedDuration: Number(msg.expectedDuration) || 0,
    clipStart: Number(msg.clipStart) || 0,
    endpoint,
    message: '正在后台录制标签页音频（可关闭弹窗继续播放）…',
  });

  const resp = await chrome.runtime.sendMessage({
    target: 'offscreen',
    type: 'OFFSCREEN_START_CAPTURE',
    streamId,
    endpoint,
    token: msg.token,
    sourceUrl: msg.sourceUrl || '',
    title: msg.title || '',
    author: msg.author || '',
    platform: msg.platform || 'web',
    expectedDuration: Number(msg.expectedDuration) || 0,
    clipStart: Number(msg.clipStart) || 0,
    maxUploadMb: Number(msg.maxUploadMb) || 200,
  });
  if (!resp || !resp.ok) {
    await saveState({ phase: 'error', error: resp?.error || '启动后台录音失败', message: '' });
    throw new Error(resp?.error || '启动后台录音失败');
  }
  return runtimeState;
}

async function handleStopCapture() {
  if (runtimeState.phase !== 'recording') return runtimeState;
  await saveState({ phase: 'uploading', message: '正在收尾并上传录制音频到本机服务…' });
  const resp = await chrome.runtime.sendMessage({
    target: 'offscreen',
    type: 'OFFSCREEN_STOP_CAPTURE',
  }).catch((e) => ({ ok: false, error: e.message }));
  if (!resp || !resp.ok) {
    await saveState({ phase: 'error', error: resp?.error || '停止录制失败', message: '' });
    throw new Error(resp?.error || '停止录制失败');
  }
  return runtimeState;
}

async function handleCancelCapture() {
  await chrome.runtime.sendMessage({
    target: 'offscreen',
    type: 'OFFSCREEN_CANCEL_CAPTURE',
  }).catch(() => {});
  await closeOffscreenDocument();
  return saveState({ ...DEFAULT_STATE, phase: 'cancelled', message: '已取消录制并清理缓冲音频' });
}

async function handleCancelJob(msg) {
  const endpoint = VideoClueSelect.normalizeLoopbackEndpoint(msg.endpoint || runtimeState.endpoint);
  const jobId = msg.jobId || runtimeState.jobId;
  if (!endpoint || !jobId) throw new Error('没有可取消的转写任务');
  const res = await fetch(`${endpoint}/api/job/cancel`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ job_id: jobId }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error?.message || `HTTP ${res.status}`);
  const finalStatus = data.status;
  if (finalStatus === 'CANCELLED') {
    return saveState({ phase: 'cancelled', jobId, message: `转写任务 ${jobId} 已取消` });
  }
  // Keep polling until the backend confirms terminal CANCELLED / READY.
  return saveState({ phase: 'cancelling', jobId, message: `正在取消转写任务 ${jobId}，等待本机确认…` });
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || msg.target === 'offscreen') return false;
  (async () => {
    await loadState();
    switch (msg.type) {
      case 'GET_STATE':
        sendResponse({ ok: true, state: runtimeState });
        return;
      case 'RESET_STATE':
        sendResponse({ ok: true, state: await saveState({ ...DEFAULT_STATE }) });
        return;
      case 'START_PAIRING':
        sendResponse({ ok: true, pairing: await handleStartPairing(msg) });
        return;
      case 'CHECK_PAIRING':
        sendResponse({ ok: true, pairing: await handleCheckPairing() });
        return;
      case 'CLEAR_PAIRING':
        sendResponse({ ok: true, pairing: await handleClearPairing() });
        return;
      case 'START_FAST_IMPORT':
        // Fire-and-forget async so it keeps running even if Popup closes immediately.
        runFastImport(msg).catch(() => {});
        sendResponse({ ok: true, state: runtimeState });
        return;
      case 'CANCEL_FAST_IMPORT':
        if (fastAbort) {
          try { fastAbort.abort(); } catch (_) {}
        }
        sendResponse({ ok: true, state: await saveState({ ...DEFAULT_STATE, phase: 'cancelled', message: '已取消快速导入' }) });
        return;
      case 'START_CAPTURE':
        sendResponse({ ok: true, state: await handleStartCapture(msg) });
        return;
      case 'STOP_CAPTURE':
        sendResponse({ ok: true, state: await handleStopCapture() });
        return;
      case 'CANCEL_CAPTURE':
        sendResponse({ ok: true, state: await handleCancelCapture() });
        return;
      case 'CANCEL_JOB':
        sendResponse({ ok: true, state: await handleCancelJob(msg) });
        return;
      case 'OFFSCREEN_PROGRESS':
        await saveState({
          phase: msg.phase || runtimeState.phase,
          elapsedSec: msg.elapsedSec ?? runtimeState.elapsedSec,
          bytesBuffered: msg.bytesBuffered ?? runtimeState.bytesBuffered,
          message: msg.message ?? runtimeState.message,
          jobId: msg.jobId ?? runtimeState.jobId,
          error: msg.error ?? '',
        });
        if (msg.closeOffscreen) await closeOffscreenDocument();
        sendResponse({ ok: true });
        return;
      default:
        sendResponse({ ok: false, error: 'unknown message' });
    }
  })().catch((err) => {
    sendResponse({ ok: false, error: err?.message || String(err) });
  });
  return true;
});
