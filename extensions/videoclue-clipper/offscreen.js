/* Offscreen Document: runs persistent tab audio MediaRecorder & direct upload to localhost. */
'use strict';

let activeStream = null;
let audioCtx = null;
let recorder = null;
let chunks = [];
let bufferedBytes = 0;
let timerId = null;
let startedAt = 0;
let uploadAbort = null;
let currentMeta = null;
let cancelled = false;

function notify(payload) {
  chrome.runtime.sendMessage({ type: 'OFFSCREEN_PROGRESS', ...payload }).catch(() => {});
}

function cleanupAudio() {
  if (timerId) {
    clearInterval(timerId);
    timerId = null;
  }
  if (activeStream) {
    activeStream.getTracks().forEach((t) => { try { t.stop(); } catch (_) {} });
    activeStream = null;
  }
  if (audioCtx) {
    audioCtx.close().catch(() => {});
    audioCtx = null;
  }
  recorder = null;
}

async function uploadRecording(blob, meta) {
  uploadAbort = new AbortController();
  const headers = {
    'Content-Type': blob.type || 'audio/webm',
    'X-VideoClue-Token': meta.token,
    'X-Video-Url': encodeURIComponent(meta.sourceUrl || ''),
    'X-Video-Title': encodeURIComponent(meta.title || ''),
    'X-Video-Author': encodeURIComponent(meta.author || ''),
    'X-Video-Platform': meta.platform || 'web',
    'X-Ingest-Method': 'browser_audio',
    'X-Media-Ext': '.webm',
    'X-Expected-Duration': String(meta.expectedDuration || 0),
    'X-Clip-Start': String(meta.clipStart || 0),
  };
  const res = await fetch(`${meta.endpoint}/api/ingest/upload`, {
    method: 'POST',
    headers,
    body: blob,
    signal: uploadAbort.signal,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.error?.message || `HTTP ${res.status}`);
  }
  return data;
}

async function startCapture(msg) {
  cleanupAudio();
  chunks = [];
  bufferedBytes = 0;
  cancelled = false;
  currentMeta = msg;

  const stream = await navigator.mediaDevices.getUserMedia({
    audio: {
      mandatory: {
        chromeMediaSource: 'tab',
        chromeMediaSourceId: msg.streamId,
      },
    },
    video: false,
  });
  activeStream = stream;

  // Keep audio audible to the user while capturing.
  audioCtx = new AudioContext();
  const source = audioCtx.createMediaStreamSource(stream);
  source.connect(audioCtx.destination);

  const mimeType = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
    ? 'audio/webm;codecs=opus'
    : 'audio/webm';
  const maxBytes = Math.max(10, Number(msg.maxUploadMb) || 200) * 1024 * 1024;
  recorder = new MediaRecorder(stream, { mimeType, audioBitsPerSecond: 96000 });
  startedAt = Date.now();

  recorder.ondataavailable = (ev) => {
    if (!ev.data || !ev.data.size || cancelled) return;
    bufferedBytes += ev.data.size;
    chunks.push(ev.data);
    if (bufferedBytes >= maxBytes * 0.95 && recorder && recorder.state === 'recording') {
      notify({
        phase: 'uploading',
        elapsedSec: Math.floor((Date.now() - startedAt) / 1000),
        bytesBuffered: bufferedBytes,
        message: '录制体积接近上限，正在自动停止并上传…',
      });
      try { recorder.stop(); } catch (_) {}
    }
  };

  recorder.onstop = async () => {
    const meta = currentMeta;
    const recordedChunks = chunks;
    chunks = [];
    cleanupAudio();
    if (cancelled) {
      notify({ phase: 'cancelled', message: '已取消录制', closeOffscreen: true });
      return;
    }
    const blob = new Blob(recordedChunks, { type: mimeType });
    if (!blob.size) {
      notify({ phase: 'error', error: '未采集到有效音频，请确认标签页有声音播放', closeOffscreen: true });
      return;
    }
    try {
      notify({ phase: 'uploading', bytesBuffered: blob.size, message: `正在上传 ${(blob.size / (1024 * 1024)).toFixed(2)} MB 音频到本机服务…` });
      const data = await uploadRecording(blob, meta);
      notify({
        phase: 'processing',
        jobId: data.job_id || '',
        message: '已提交本机转写，等待完成…',
        closeOffscreen: true,
      });
    } catch (err) {
      if (cancelled || err?.name === 'AbortError') {
        notify({ phase: 'cancelled', message: '已取消上传', closeOffscreen: true });
      } else {
        notify({ phase: 'error', error: err?.message || String(err), closeOffscreen: true });
      }
    } finally {
      uploadAbort = null;
    }
  };

  recorder.start(1000);
  timerId = setInterval(() => {
    const sec = Math.floor((Date.now() - startedAt) / 1000);
    notify({
      phase: 'recording',
      elapsedSec: sec,
      bytesBuffered: bufferedBytes,
      message: `正在后台录制（${sec}s · ${(bufferedBytes / (1024 * 1024)).toFixed(2)} MB），可关闭弹窗去播放视频`,
    });
  }, 1000);
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || msg.target !== 'offscreen') return false;
  (async () => {
    if (msg.type === 'OFFSCREEN_START_CAPTURE') {
      await startCapture(msg);
      sendResponse({ ok: true });
    } else if (msg.type === 'OFFSCREEN_STOP_CAPTURE') {
      if (recorder && recorder.state === 'recording') {
        recorder.stop();
      }
      sendResponse({ ok: true });
    } else if (msg.type === 'OFFSCREEN_CANCEL_CAPTURE') {
      cancelled = true;
      if (uploadAbort) {
        try { uploadAbort.abort(); } catch (_) {}
      }
      if (recorder && recorder.state === 'recording') {
        try { recorder.stop(); } catch (_) {}
      }
      chunks = [];
      cleanupAudio();
      sendResponse({ ok: true });
    } else {
      sendResponse({ ok: false, error: 'unknown offscreen message' });
    }
  })().catch((err) => {
    cleanupAudio();
    sendResponse({ ok: false, error: err?.message || String(err) });
  });
  return true;
});
