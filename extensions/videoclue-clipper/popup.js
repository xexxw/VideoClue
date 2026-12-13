/* VideoClue Clipper Popup: pairing, smart video detection, bounded fast import, and persistent tab recording. */
'use strict';

const $ = (id) => document.getElementById(id);
const Select = window.VideoClueSelect;

const ui = {
  endpoint: 'http://127.0.0.1:8765',
  token: '',
  clientId: '',
  connected: false,
  maxUploadMb: 200,
  asrEngine: 'none',
  asrLocality: 'off',
  tab: null,
  pageInfo: null,
  selectedCandidateIdx: 0,
  fastAbort: null,
  pairingTimer: null,
  jobTimer: null,
  activeJobId: '',
  swState: null,
};

function fmtTime(sec) {
  const n = Math.max(0, Math.floor(Number(sec) || 0));
  const m = Math.floor(n / 60);
  const s = n % 60;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function setStatus(text, kind = '') {
  const box = $('statusBox');
  if (!text) {
    box.className = 'status hidden';
    box.textContent = '';
    return;
  }
  box.textContent = text;
  box.className = 'status' + (kind ? ' ' + kind : '');
}

function updateButtons() {
  const ready = ui.connected && Boolean(ui.token);
  const recActive = ui.swState && (ui.swState.phase === 'recording' || ui.swState.phase === 'uploading');
  const fastActive = Boolean(ui.fastAbort);
  const cand = currentCandidate();
  const hasDirectUrl = cand && /^https?:\/\//i.test(cand.src || '');

  $('fastImportBtn').disabled = !ready || recActive || fastActive || !hasDirectUrl;
  $('fastImportBtn').classList.toggle('hidden', fastActive);
  $('cancelFastBtn').classList.toggle('hidden', !fastActive);

  $('startCaptureBtn').disabled = !ready || recActive || fastActive || !ui.tab;
  $('startCaptureBtn').classList.toggle('hidden', recActive);
  $('captureControls').classList.toggle('hidden', !recActive);
  $('stopCaptureBtn').disabled = ui.swState?.phase === 'uploading';

  const hasJob = Boolean(ui.activeJobId);
  $('jobActions').classList.toggle('hidden', !hasJob);
}

function currentCandidate() {
  const cands = ui.pageInfo?.candidates || [];
  return cands[ui.selectedCandidateIdx] || cands[0] || null;
}

async function loadStorage() {
  const saved = await chrome.storage.local.get(['vcEndpoint', 'vcToken', 'vcClientId']);
  const ep = Select.normalizeLoopbackEndpoint(saved.vcEndpoint || 'http://127.0.0.1:8765');
  ui.endpoint = ep || 'http://127.0.0.1:8765';
  ui.token = saved.vcToken || '';
  ui.clientId = saved.vcClientId || '';
  $('endpoint').value = ui.endpoint;
}

async function saveStorage() {
  await chrome.storage.local.set({
    vcEndpoint: ui.endpoint,
    vcToken: ui.token,
    vcClientId: ui.clientId,
  });
}

function renderAsrBadge() {
  const badge = $('asrBadge');
  if (!ui.connected) {
    badge.className = 'pill';
    badge.textContent = 'ASR 未连接';
    return;
  }
  if (ui.asrLocality === 'cloud') {
    badge.className = 'pill cloud';
    badge.textContent = `⚠ 云端 ASR (${ui.asrEngine})`;
  } else if (ui.asrLocality === 'local') {
    badge.className = 'pill local';
    badge.textContent = `本地 ASR (${ui.asrEngine})`;
  } else {
    badge.className = 'pill';
    badge.textContent = '未配置 ASR';
  }
}

function renderPairingBox(pending = null) {
  const box = $('pairingBox');
  if (!ui.connected) {
    box.className = 'pairing-box hidden';
    box.innerHTML = '';
    return;
  }
  box.classList.remove('hidden');
  if (ui.token) {
    box.innerHTML = `
      <div class="row-between" style="margin:0">
        <span>已与本机 VideoClue 配对授权</span>
        <button id="unpairBtn" class="ghost small">重新配对</button>
      </div>
    `;
    $('unpairBtn').addEventListener('click', async () => {
      ui.token = '';
      ui.clientId = '';
      await saveStorage();
      renderPairingBox();
      updateButtons();
      setStatus('已清除本地配对凭证，请重新发起配对');
    });
    return;
  }
  if (pending) {
    box.innerHTML = `
      <div>配对码（请在本机 <a href="${ui.endpoint}" target="_blank">${ui.endpoint}</a> 网页顶部点击「批准配对」）：</div>
      <div class="pairing-code">${pending.code}</div>
      <div class="hint">等待本机用户批准中（${Math.max(0, Math.ceil((pending.expiresAt - Date.now()) / 1000))}s 内有效）…</div>
    `;
    return;
  }
  box.innerHTML = `
    <div class="row-between" style="margin:0">
      <span>首次使用需经本机用户批准配对</span>
      <button id="startPairBtn" class="primary small">发起配对</button>
    </div>
  `;
  $('startPairBtn').addEventListener('click', startPairing);
}

async function startPairing() {
  clearInterval(ui.pairingTimer);
  try {
    const res = await fetch(`${ui.endpoint}/api/pairing/request`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ client_name: 'VideoClue Clipper' }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error?.message || `HTTP ${res.status}`);
    const pending = {
      challengeId: data.challenge_id,
      code: data.code,
      expiresAt: Date.now() + (Number(data.expires_in) || 180) * 1000,
    };
    renderPairingBox(pending);
    ui.pairingTimer = setInterval(async () => {
      if (Date.now() > pending.expiresAt) {
        clearInterval(ui.pairingTimer);
        renderPairingBox();
        setStatus('配对码已过期，请重新发起配对', 'err');
        return;
      }
      renderPairingBox(pending);
      try {
        const claimRes = await fetch(`${ui.endpoint}/api/pairing/claim`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ challenge_id: pending.challengeId }),
        });
        const claim = await claimRes.json().catch(() => ({}));
        if (claim.status === 'approved' && claim.token) {
          clearInterval(ui.pairingTimer);
          ui.token = claim.token;
          ui.clientId = claim.client_id || '';
          await saveStorage();
          renderPairingBox();
          updateButtons();
          setStatus('配对成功！可以开始导入或录制', 'ok');
        }
      } catch (_) { /* keep polling */ }
    }, 1500);
  } catch (err) {
    setStatus(`发起配对失败：${err.message}`, 'err');
  }
}

async function checkServer() {
  const normalized = Select.normalizeLoopbackEndpoint($('endpoint').value);
  if (!normalized) {
    ui.connected = false;
    $('connBadge').className = 'badge bad';
    $('connBadge').textContent = '地址无效';
    setStatus('安全限制：仅允许连接本机 http://127.0.0.1 或 http://localhost', 'err');
    renderAsrBadge();
    renderPairingBox();
    updateButtons();
    return;
  }
  ui.endpoint = normalized;
  $('endpoint').value = normalized;
  await saveStorage();

  try {
    const res = await fetch(`${ui.endpoint}/api/pairing/status`);
    const info = await res.json();
    if (!res.ok) throw new Error(info.error?.message || `HTTP ${res.status}`);
    ui.connected = true;
    ui.maxUploadMb = Number(info.max_upload_mb) || 200;
    ui.asrEngine = info.asr_engine || 'none';
    ui.asrLocality = info.asr_locality || 'off';
    $('connBadge').className = 'badge ok';
    $('connBadge').textContent = '已连接本机';
    renderAsrBadge();
    renderPairingBox();
    updateButtons();
  } catch (err) {
    ui.connected = false;
    $('connBadge').className = 'badge bad';
    $('connBadge').textContent = '未连接';
    renderAsrBadge();
    renderPairingBox();
    updateButtons();
    setStatus('未检测到本机 VideoClue 服务，请先运行 videoclue serve', 'err');
  }
}

/* Injected into the active tab to collect real DOM media elements without using og:site_name as author. */
function collectPageMediaInTab() {
  const metaContent = (sel) => document.querySelector(sel)?.getAttribute('content')?.trim() || '';
  const title =
    metaContent('meta[property="og:title"]') ||
    metaContent('meta[name="title"]') ||
    document.title ||
    '';
  // Never use og:site_name as author (that is site name like "抖音", not the creator).
  const author =
    metaContent('meta[name="author"]') ||
    metaContent('meta[property="article:author"]') ||
    '';

  const els = Array.from(document.querySelectorAll('video, audio'));
  const candidates = els.map((el, idx) => {
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    const visible = style.display !== 'none' && style.visibility !== 'hidden' && Number(style.opacity || 1) > 0;
    const sourceEl = el.querySelector('source[src]');
    const src = el.currentSrc || el.src || sourceEl?.src || '';
    return {
      index: idx,
      tag: el.tagName.toLowerCase(),
      src,
      paused: Boolean(el.paused),
      ended: Boolean(el.ended),
      muted: Boolean(el.muted),
      volume: Number(el.volume ?? 1),
      readyState: Number(el.readyState || 0),
      duration: Number.isFinite(el.duration) ? el.duration : 0,
      currentTime: Number.isFinite(el.currentTime) ? el.currentTime : 0,
      visible,
      rect: { left: rect.left, top: rect.top, width: rect.width, height: rect.height },
    };
  });

  return {
    url: location.href,
    title,
    author,
    viewport: { width: window.innerWidth || 1280, height: window.innerHeight || 720 },
    candidates,
  };
}

async function probeActiveTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  ui.tab = tab || null;
  if (!tab || !tab.id || !/^https?:\/\//i.test(tab.url || '')) {
    ui.pageInfo = null;
    $('pageTitle').textContent = '当前标签页不是可采集网页';
    $('pageMeta').textContent = '';
    $('feedWarn').classList.add('hidden');
    $('candidateWrap').classList.add('hidden');
    updateButtons();
    return null;
  }

  let raw = { url: tab.url, title: tab.title || '', author: '', viewport: { width: 1280, height: 720 }, candidates: [] };
  try {
    const [{ result }] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: collectPageMediaInTab,
    });
    if (result) raw = result;
  } catch (_) {
    // Page script injection may be restricted on some origins; tabCapture still works.
  }

  const classified = Select.classifyPageUrl(raw.url || tab.url);
  const ranked = Select.rankCandidates(raw.candidates, raw.viewport);
  ui.pageInfo = {
    url: raw.url || tab.url,
    canonicalUrl: classified.canonicalUrl,
    platform: classified.platform,
    isFeedPage: classified.isFeedPage,
    title: raw.title || tab.title || '',
    author: raw.author || '',
    candidates: ranked.candidates,
    ambiguous: ranked.ambiguous,
  };
  ui.selectedCandidateIdx = 0;

  $('pageTitle').textContent = ui.pageInfo.title || '(无标题)';
  const best = currentCandidate();
  const bestLabel = best
    ? `${best.tag.toUpperCase()} · ${best.playing ? '播放中' : '已暂停'} · ${best.duration ? fmtTime(best.duration) : '未知时长'} · ${/^https?:\/\//i.test(best.src) ? '直链' : (best.src?.startsWith('blob:') ? 'blob 流媒体' : '无直链')}`
    : '未检测到媒体元素（仍可录制标签页音频）';
  $('pageMeta').textContent = `平台：${ui.pageInfo.platform} · ${bestLabel}`;

  const feedWarn = $('feedWarn');
  if (ui.pageInfo.isFeedPage) {
    feedWarn.textContent = '提示：当前是平台首页/信息流，不是单条视频详情页。为避免多条视频共用同一地址，导入时不会绑定首页链接；建议点进视频详情页再导入。';
    feedWarn.classList.remove('hidden');
  } else {
    feedWarn.classList.add('hidden');
  }

  const candWrap = $('candidateWrap');
  const sel = $('candidateSelect');
  if (ui.pageInfo.candidates.length > 1) {
    sel.innerHTML = ui.pageInfo.candidates.map((c, idx) => {
      const state = c.playing ? '播放中' : '暂停';
      const vis = c.visibleRatio > 0 ? `可见${Math.round(c.visibleRatio * 100)}%` : '不可见';
      const dur = c.duration ? fmtTime(c.duration) : '未知时长';
      const kind = /^https?:\/\//i.test(c.src) ? '直链' : '流媒体';
      return `<option value="${idx}">#${idx + 1} [${state} · ${vis}] ${dur} (${kind})</option>`;
    }).join('');
    sel.value = '0';
    candWrap.classList.remove('hidden');
  } else {
    candWrap.classList.add('hidden');
  }

  updateButtons();
  return ui.pageInfo;
}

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

/* Mode 1: Bounded direct-URL fetch (zero Base64 round-trip, HEAD pre-check, stream byte cap, AbortController). */
async function startFastImport() {
  const info = await probeActiveTab();
  const cand = currentCandidate();
  if (!info || !cand || !/^https?:\/\//i.test(cand.src || '')) {
    setStatus('当前视频无直接可拉取的 HTTP 媒体地址（如 blob/MSE），请使用下方「录制当前标签页音频（播完后转写）」', 'err');
    return;
  }

  const maxBytes = Math.max(10, ui.maxUploadMb) * 1024 * 1024;
  const ctrl = new AbortController();
  ui.fastAbort = ctrl;
  updateButtons();

  try {
    setStatus('正在预检媒体大小…');
    try {
      const headRes = await fetch(cand.src, { method: 'HEAD', signal: ctrl.signal });
      const cl = Number(headRes.headers.get('Content-Length') || 0);
      if (cl > maxBytes) {
        throw new Error(`媒体大小 ${(cl / (1024 * 1024)).toFixed(1)} MB 超过上限 ${ui.maxUploadMb} MB，建议改用音频录制`);
      }
    } catch (e) {
      if (e.name === 'AbortError' || /超过上限/.test(e.message)) throw e;
      // HEAD may be disallowed by CDN; continue with streaming byte guard.
    }

    setStatus('正在拉取直链媒体…');
    const mediaRes = await fetch(cand.src, { signal: ctrl.signal });
    if (!mediaRes.ok) {
      throw new Error(`直链拉取返回 HTTP ${mediaRes.status}（受平台防盗链保护），请改用「录制当前标签页音频（播完后转写）」`);
    }
    const contentType = mediaRes.headers.get('Content-Type') || 'video/mp4';
    const declaredLen = Number(mediaRes.headers.get('Content-Length') || 0);
    if (declaredLen > maxBytes) {
      throw new Error(`媒体大小 ${(declaredLen / (1024 * 1024)).toFixed(1)} MB 超过上限 ${ui.maxUploadMb} MB`);
    }

    const parts = [];
    let received = 0;
    if (mediaRes.body && mediaRes.body.getReader) {
      const reader = mediaRes.body.getReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        received += value.byteLength;
        if (received > maxBytes) {
          ctrl.abort();
          throw new Error(`媒体体积超过上限 ${ui.maxUploadMb} MB，已中止下载`);
        }
        parts.push(value);
        const mb = (received / (1024 * 1024)).toFixed(1);
        setStatus(`正在拉取直链媒体（${mb} MB）…`);
      }
    } else {
      const buf = await mediaRes.arrayBuffer();
      if (buf.byteLength > maxBytes) throw new Error(`媒体体积超过上限 ${ui.maxUploadMb} MB`);
      parts.push(buf);
      received = buf.byteLength;
    }

    const blob = new Blob(parts, { type: contentType });
    setStatus(`正在上传 ${(received / (1024 * 1024)).toFixed(2)} MB 到本机 VideoClue…`);
    const uploadRes = await fetch(`${ui.endpoint}/api/ingest/upload`, {
      method: 'POST',
      signal: ctrl.signal,
      headers: {
        'Content-Type': contentType,
        'X-VideoClue-Token': ui.token,
        'X-Video-Url': encodeURIComponent(info.canonicalUrl || ''),
        'X-Video-Title': encodeURIComponent(info.title || ''),
        'X-Video-Author': encodeURIComponent(info.author || ''),
        'X-Video-Platform': info.platform || 'web',
        'X-Ingest-Method': 'browser_fast_import',
        'X-Media-Ext': guessExtFromUrlAndType(cand.src, contentType),
        'X-Expected-Duration': String(cand.duration || 0),
        'X-Clip-Start': '0',
      },
      body: blob,
    });
    const data = await uploadRes.json().catch(() => ({}));
    if (uploadRes.status === 401) {
      ui.token = '';
      await saveStorage();
      renderPairingBox();
      throw new Error('配对凭证已失效或被撤销，请重新配对');
    }
    if (!uploadRes.ok) throw new Error(data.error?.message || `HTTP ${uploadRes.status}`);

    ui.activeJobId = data.job_id || '';
    setStatus(`已提交转写任务（${ui.activeJobId}），等待本机完成…`);
    startJobPoll(ui.activeJobId);
  } catch (err) {
    if (err.name === 'AbortError') {
      setStatus('已取消快速导入');
    } else if (err instanceof TypeError) {
      setStatus('直链受页面跨域策略限制，请点击下方「录制当前标签页音频（播完后转写）」', 'err');
    } else {
      setStatus(err.message, 'err');
    }
  } finally {
    ui.fastAbort = null;
    updateButtons();
  }
}

/* Mode 2: Persistent background tab audio recording via Service Worker + Offscreen Document. */
async function startTabCapture() {
  const info = await probeActiveTab();
  if (!ui.tab || !ui.tab.id) {
    setStatus('未找到当前标签页', 'err');
    return;
  }
  const cand = currentCandidate();
  const resp = await chrome.runtime.sendMessage({
    type: 'START_CAPTURE',
    tabId: ui.tab.id,
    endpoint: ui.endpoint,
    token: ui.token,
    sourceUrl: info?.canonicalUrl || '',
    title: info?.title || ui.tab.title || '',
    author: info?.author || '',
    platform: info?.platform || 'web',
    expectedDuration: cand?.duration || 0,
    clipStart: cand?.currentTime || 0,
    maxUploadMb: ui.maxUploadMb,
  });
  if (!resp || !resp.ok) {
    setStatus(`启动后台录制失败：${resp?.error || '未知错误'}`, 'err');
    return;
  }
  applySwState(resp.state);
}

async function stopTabCapture() {
  const resp = await chrome.runtime.sendMessage({ type: 'STOP_CAPTURE' });
  if (!resp || !resp.ok) {
    setStatus(`停止录制失败：${resp?.error || '未知错误'}`, 'err');
    return;
  }
  applySwState(resp.state);
}

async function cancelTabCapture() {
  const resp = await chrome.runtime.sendMessage({ type: 'CANCEL_CAPTURE' });
  if (resp?.state) applySwState(resp.state);
}

function startJobPoll(jobId) {
  clearInterval(ui.jobTimer);
  if (!jobId) return;
  ui.activeJobId = jobId;
  updateButtons();
  ui.jobTimer = setInterval(async () => {
    try {
      const res = await fetch(`${ui.endpoint}/api/job?id=${encodeURIComponent(jobId)}`);
      const job = await res.json();
      if (!res.ok) throw new Error(job.error?.message || `HTTP ${res.status}`);
      if (job.done) {
        clearInterval(ui.jobTimer);
        if (job.status === 'READY') {
          const segs = job.result?.segments ?? '';
          setStatus(`转写完成（${job.status}${segs ? ` · ${segs} 段字幕` : ''}），已加入本机知识库`, 'ok');
        } else if (job.status === 'CANCELLED') {
          setStatus('转写任务已取消');
        } else {
          setStatus(`转写结束：${job.status} · ${job.error || job.message || ''}`, 'err');
        }
        ui.activeJobId = '';
        updateButtons();
      } else {
        setStatus(`本机转写中：${job.stage || job.status}${job.message ? ' · ' + job.message : ''}`);
      }
    } catch (err) {
      clearInterval(ui.jobTimer);
      setStatus(`查询任务状态失败：${err.message}`, 'err');
    }
  }, 1500);
}

function applySwState(state) {
  ui.swState = state;
  if (!state || state.phase === 'idle') {
    updateButtons();
    return;
  }
  if (state.phase === 'recording' || state.phase === 'uploading') {
    setStatus(state.message || '后台录制中…');
  } else if (state.phase === 'processing' && state.jobId) {
    setStatus(state.message || '已提交转写，等待完成…');
    if (ui.activeJobId !== state.jobId) startJobPoll(state.jobId);
  } else if (state.phase === 'error') {
    setStatus(state.error || '录制或上传失败', 'err');
  } else if (state.phase === 'cancelled') {
    setStatus(state.message || '已取消');
  }
  updateButtons();
}

chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === 'STATE_UPDATED') {
    applySwState(msg.state);
  }
});

$('saveEndpoint').addEventListener('click', checkServer);
$('reprobeBtn').addEventListener('click', probeActiveTab);
$('candidateSelect').addEventListener('change', (e) => {
  ui.selectedCandidateIdx = Number(e.target.value) || 0;
  updateButtons();
});
$('fastImportBtn').addEventListener('click', startFastImport);
$('cancelFastBtn').addEventListener('click', () => ui.fastAbort?.abort());
$('startCaptureBtn').addEventListener('click', startTabCapture);
$('stopCaptureBtn').addEventListener('click', stopTabCapture);
$('cancelCaptureBtn').addEventListener('click', cancelTabCapture);
$('cancelJobBtn').addEventListener('click', async () => {
  if (!ui.activeJobId) return;
  const resp = await chrome.runtime.sendMessage({
    type: 'CANCEL_JOB',
    endpoint: ui.endpoint,
    jobId: ui.activeJobId,
  });
  if (resp?.ok) {
    clearInterval(ui.jobTimer);
    ui.activeJobId = '';
    setStatus('已发送取消信号');
    updateButtons();
  } else {
    setStatus(`取消失败：${resp?.error || '未知错误'}`, 'err');
  }
});
$('openWebBtn').addEventListener('click', () => {
  if (Select.normalizeLoopbackEndpoint(ui.endpoint)) {
    chrome.tabs.create({ url: ui.endpoint });
  }
});

(async function init() {
  await loadStorage();
  await checkServer();
  await probeActiveTab();
  const resp = await chrome.runtime.sendMessage({ type: 'GET_STATE' }).catch(() => null);
  if (resp?.ok && resp.state) applySwState(resp.state);
})();
