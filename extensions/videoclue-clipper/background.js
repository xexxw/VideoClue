/* VideoClue Clipper Service Worker: coordinates persistent tab recording & upload via Offscreen Document. */
'use strict';

importScripts('media_select.js');

const DEFAULT_STATE = {
  phase: 'idle', // idle | recording | uploading | processing | done | error | cancelled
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
  return saveState({ phase: 'cancelled', jobId, message: `已请求取消转写任务 ${jobId}` });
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
